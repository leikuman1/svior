# Phase 32 — SQLite WAL 写穿上下文日志、128K/100K Prefix-Preserving 压缩与桌面端单实例止血

## 1. 背景与根因诊断

Phase 31 的 Context Window 可视化调试面板上线后，第一时间在生产实测中暴露出 4 个隐蔽已久的架构与体验问题：

1. **多开 `svior-desktop.exe` 互踢导致 60 秒 RPC 假卡顿**：桌面端关闭窗口收缩至托盘后，再次启动会产生多个进程共用同一 `node_id` 反复顶号重连；服务端 `svior/nodes.py` 在旧 WS 被替换时未主动取消该连接上挂起中的 RPC，导致工具调用干等 60s 超时。
2. **前端思考时长误把工具等待算入**：`streamStore.ts` 原按首尾时间差 `now - reasoningStartTs` 计算，将多步工具执行与压缩等待全部计入 `思考过程`，出现“70 秒思考”的误导展示。
3. **远古 32K/6K 低天花板 + 冷重建压缩**：默认 `max_context_chars = 48,000`、`SummarizationMiddleware` 触发线为 `budget // 8 = 6,000 tokens`、`PolicyRule.max_tokens = 32,000`，导致正常对话刚 6K tokens 即触发中途压缩；且旧版 `summarize()` 替换了全新 System Prompt（0 工具 + JSON 打包历史），自身完全吃不到 KV-Cache、还让调试面板连续误报两次 `system_changed`，压缩结果也未落盘。
4. **头部滑窗砍缓存与整块 JSON 覆写**：旧版 `ContextHub._trim()` 默认超过 12 轮或 12,000 字即从头部硬删旧对话，持续破坏 KV-Cache；且每轮全量读写整块 `kv` JSON，并在设置页暴露了 4 个无意义的字符/轮数预算输入框。

---

## 2. 核心改造内容

### 2.1 内存常驻缓存 + SQLite WAL 追加表（`svior/storage.py` & `svior/context.py`）
- **新增 `context_entries` 追加表**：SQLite 已开启 `PRAGMA journal_mode=WAL` + `synchronous=NORMAL`。每完成一轮仅顺序 `INSERT` 1 行 `kind='turn'`（同事务原子更新 `context:env:<scope>`），触发压缩仅 `INSERT` 1 行 `kind='compaction'`（携带结构化摘要 + 最近 4 轮原文）。
- **Write-Through 内存缓存与崩溃恢复**：`ContextHub` 先提交 WAL 再更新内存缓存，并用 `Storage.context_version(scope)` 做 O(1) 内存版本校验——常态读 **0 磁盘 IO**，进程崩溃/重启后 SQLite 自动回放 `-wal` 完整恢复至最新检查点；首次读取自动无缝迁移旧版 `kv` 历史 `context:history:<scope>`。
- **取消头部滑窗截断**：默认 `recent_turns=10_000`、`history_chars=2_000_000`（真正 Append-Only）；旧版 `svior.json` 中未手动改过的默认低阈值（`48000` / `12` / `12000` / `32000`）在 `SviorConfig.load` 时自动平滑升级。

### 2.2 128K 窗口 / 100K 阈值与 Cache-Safe Prefix-Preserving 压缩（`svior/config.py`, `svior/runtime/`, `svior/context_debug.py`）
- **128K 窗口对齐与放开硬限**：`LLMConfig` 新增 `context_window = 128_000`（支持最高 2M）与 `compact_trigger_tokens = 100_000`，同步放宽 `max_context_chars = 512_000`（随 `context_window` 动态缩放）及默认 `PolicyRule.max_tokens = 500_000`。
- **Prefix-Preserving Compaction（参考 Claude Code / Manus 最佳实践）**：
  - `RuntimeMiddleware.compact_messages()` 完整保留当前主对话的 **`SystemMessage` + `bound_tools` + 既有消息前缀**，仅在尾部追加一条结构化 `user` 摘要指令（禁止调工具），确保**压缩调用本身也能复用 95%+ KV-Cache**；
  - **跨轮压缩自动落盘检查点**：当持久历史达到 `compact_trigger_tokens` 时执行一次前缀复用压缩，将摘要与最近 4 轮原文写入 `context_entries`（UI 的 `messages` 表永不改动，用户仍可翻看完整聊天记录），下一轮直接命中新前缀而不再重复压缩；
  - **单轮内工具循环压缩**：`SummarizationMiddleware` 同步改用 `compact_trigger`、保留最近 4 轮（8 条消息）、关闭 `trim_tokens_to_summarize`（避免从头部截断破坏前缀缓存）并复用 `guard.summarize`。
- **上下文调试器准确识别压缩与真实窗口占比**：`ContextDebugStore` 为压缩调用标记 `call_kind="compaction"` / `cache_status="compaction_cached"`，彻底消除 `system_changed` 误报；`budget` 新增 `context_window` 与 `compact_trigger_tokens`，前端「窗口占比」升级为真实 `prompt_tokens / context_window`。

### 2.3 边缘节点立即 fail-fast、前端分段思考计时与设置精简
- **`svior/nodes.py`**：按具体 WebSocket 连接对象追踪挂起 RPC（`_pending_conn`），一旦旧连接被顶号替换或断开，立即对其在途 RPC 抛出 `NodeOfflineError`（毫秒级 fail-fast，不再苦等 60s），同时修复 `nodes.py` 模块导入顺序彻底消除循环引用风险。
- **`svior-desktop`（Tauri v2）**：引入 `tauri-plugin-single-instance = "2"`，二次启动直接唤起/取消最小化已有主窗口并退出新进程，根治托盘多开互踢；重新编译产出单文件与 NSIS 安装包（`Svior Desktop_0.1.0_x64-setup.exe`）。
- **WebUI（`webui/src/`）**：
  - `streamStore.ts` + `useEventSync.ts`：改为分段累加纯思考耗时，进入 `tool_call`、`llm_result` 或正文输出时立即暂停计时，并在多步思考间自动插入段落换行；
  - `IdentityPanel.tsx`：删除「最近对话轮数 / 历史字符预算 / 常驻偏好字符预算 / 记忆检索字符预算」4 个冗余输入框，仅保留身份、人格与外部账号绑定；
  - `ModelPanel.tsx`：新增「上下文窗口（tokens）」与「自动压缩阈值（tokens）」热更新配置项；
  - `ContextWindowPanel.tsx`：升级窗口占比为真实 `prompt_tokens / context_window`，步骤胶囊标识 `压缩 · XX%` 与 `前缀复用压缩` 徽标。

---

## 3. 验证记录

- **后端单元测试与全量回归**：
  - 新增 [`tests/test_phase32_wal_compaction_and_failfast.py`](../../tests/test_phase32_wal_compaction_and_failfast.py) 覆盖：SQLite WAL 写穿缓存（热读 0 磁盘 IO）与进程重启恢复、压缩检查点持久化与重启恢复、旧配置自动升级、跨轮 Prefix-Preserving 压缩（验证 `system` 与 `tools` 逐字节一致且无 `system_changed` 误报、下一轮不重复压缩）、以及边缘节点顶号 `< 2s` 立即 fail-fast；
  - 全量 `uv run pytest -q`：**`378 passed, 9 skipped`**（零失败）。
- **桌面端与前端构建**：
  - `svior/webui`：`npm run check && npm run build` 零错误；
  - `svior-desktop`：`cargo test` **`4 passed`**，`npm run tauri build` 成功产出 `Svior Desktop_0.1.0_x64-setup.exe`（`3.34 MiB`）。
- **真实浏览器双视口验收**（隔离临时实例 `127.0.0.1:18768`，含模拟 400ms 步间停顿）：
  - `TurnTraceBar` 显示纯思考时长 `129ms`（精准剔除 400ms 工具停顿）并分段展示两段思考；
  - 右侧「上下文」窗口占比显示 `5%`（`6.8k/128k`）；
  - `#/settings/model` 的 `128000` / `100000` 配置修改保存为 `96000` 后热更新生效且刷新持久化；
  - `#/settings/identity` 确认 4 个旧预算框为 `0` 匹配；
  - 桌面 `1440×900` 与移动 `390×844`（深/浅双色）均为 **0 JS 报错、0 失败请求、0 横向溢出**。
