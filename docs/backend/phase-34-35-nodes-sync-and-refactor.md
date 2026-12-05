# Phase 34 & 35 — 本机设备设置同步、上下文快照 SWR 优化与架构重构

## 背景与目标

在完成 Phase 33（Tailscale 私网 HTTPS/WSS 免 Token 直连）后，项目进入“还技术债 + 轻量重构”阶段，解决四个核心痛点：
1. **设置页与连接现状脱节**：WebUI「本机设备」设置页仍围绕旧 SSH 隧道 + 手动配对码组织，缺少 Tailscale Serve 免 Token 私网模式开关；
2. **上下文快照切页偏慢**：右侧 Context Window 调试面板每次切页或切会话都全量拉取重复的 `system_prompt` 与 `tools` 列表，且冷启动读取 KV 后未回填内存缓存；
3. **历史死代码与重型编排冗余**：遗留的 NapCat/QQ 通道（`svior/channels/napcat.py`）、已被 Rust `node_engine.rs` 替代的 Python 节点客户端（`svior/node_agent.py`），以及重型三角色规划/验收 LangGraph 状态机（`graph.py` / `reviewer.py` / `artifacts.py` 及独立的 `graph-checkpoints.db`）持续抬高维护成本；
4. **巨型单文件耦合**：`svior/storage.py`（1,234 行）、`svior/orchestration/orchestrator.py`（1,204 行）、`svior/app.py`（935 行）和 `svior/runtime/engine.py`（577 行）职责高度混杂，不利于后续 System Prompt 重构与人格扩展。

---

## 核心改动

### 1. 本机设备设置同步 & 上下文快照提速（Phase 34）

- **Tailscale Serve 设置同步**（`webui/src/features/settings/NodesPanel.tsx`）：
  - 主区默认展示 `Tailscale 免 Token 就绪` 状态与 `信任 Tailscale Serve 私网身份头`（`nodes.trust_tailscale_serve`）热重载开关；
  - 将旧版 SSH 隧道配对码与手动 `SVIOR_NODE_TOKEN` 折叠收入 `<details>` 备用区。
- **后端快照去重与冷读回填**（`svior/context_debug.py`）：
  - `ContextDebugStore._compact_wire_payload` 将多步快照中相同的 `system_prompt` 与 `tools` 按哈希抽取至顶层 `shared_systems` / `shared_tools` 共享池，历史步骤仅携带引用标记，显著降低单次响应体积；
  - 首次冷启动从 SQLite KV 读取后自动回填进程内 `_recent` 与 `_stats` 缓存，后续读取零磁盘 I/O；
  - 修复 `context_debug.py` 与 `runtime/engine.py` 的延迟循环导入问题。
- **前端按会话 SWR 缓存与防抖**（`webui/src/state/contextDebugStore.ts`、`webui/src/features/workspace/ContextWindowPanel.tsx`）：
  - 引入最多缓存 24 个会话的 Stale-While-Revalidate 内存 Store（含 in-flight 请求去重与 140ms 事件触发防抖），客户端自动按 `shared_systems` / `shared_tools` 还原历史步骤；
  - 切换右侧 `上下文` ↔ `总览` 标签页时零白屏、零加载闪烁。

### 2. 死代码清理与轻量单执行器编排（Phase 35）

- **彻底移除 NapCat/QQ 与 Python `node_agent.py`**：
  - 删除 `svior/channels/napcat.py`（358 行）、`svior/node_agent.py`（490 行），移除 `pyproject.toml` 中的 `svior-node` 入口；
  - 清理 `config.py`、`context.py`、`types.py`、`web/server.py`、`__main__.py` 及 `IdentityPanel.tsx` 中所有 QQ / NapCat 分支（仅保留本地与飞书通道；现有 `svior.json` 中的旧字段在加载时自动静默忽略，确保向后兼容）。
- **编排层轻量瘦身（保留 Git Worktree）**：
  - 删除 `svior/orchestration/graph.py`、`reviewer.py`、`artifacts.py` 及独立检查点数据库 `graph-checkpoints.db` / `AsyncSqliteSaver`；
  - 重写 `svior/orchestration/orchestrator.py` 为轻量单执行器异步任务引擎：保留 owner/generation 租约栅栏、幂等 `dedupe_key`、并发取消/接管、重启中断转 `takeover`、离线边缘节点 `waiting_node` 挂起与重连自动唤醒，以及 `svior/orchestration/worktree.py`（含 `keep_worktrees=False` 时任务完成后自动清理无修改 worktree、保留有产出改动的安全策略）；
  - 移除 `SviorConfig` 中冗余的 `planner` / `reviewer` 配置段及 `spawn_task` 中冗余的 `direct/verified` 双模式切换。

### 3. 核心巨型文件模块化拆分

| 原模块 | 拆分 / 瘦身前 | 重构后结构 |
| --- | --- | --- |
| `svior/storage.py` | 1,234 行单文件 | `svior/storage/` 包：`base.py`（连接/迁移/事件/回执/KV）、`sessions.py`（会话/聊天请求/消息）、`tasks.py`（任务/租约/Run）、`memory.py`（记忆/FTS5/向量）、`context_log.py`（WAL 上下文日志），`__init__.py` 完整向后兼容导出 `Storage` |
| `svior/app.py` | 935 行上帝类 | 拆出 `svior/settings_service.py`（配置校验、敏感词轮换与热重载）与 `svior/chat_router.py`（消息路由、飞书防抖、审批卡片与任务投递），`app.py` 降至 538 行清晰门面 |
| `svior/orchestration/` | 1,575 行（4 文件 + 独立 DB） | 删除 `graph.py` / `reviewer.py` / `artifacts.py`，仅留轻量 `orchestrator.py` + `worktree.py`（零额外 SQLite 库） |
| `svior/runtime/engine.py` | 577 行（混杂 Prompt 拼接） | 抽离 `svior/runtime/prompts.py`（`build_system_prompt`），为 Phase 36 顶层 System Prompt 与 `SOUL.md` 重设计打好独立入口 |

---

## 验收结果

- **后端全量回归**：`uv run pytest -q` — **301 passed, 9 skipped**（31.25s，较重构前提速近 3 倍），新增 `tests/test_phase34_35_context_cache_and_refactor.py` 覆盖快照去重/冷读回填、模块化 Prompt 构建、Storage 包导出及 Tailscale 设置热重载；
- **CLI 诊断与离线烟测**：`uv run svior --diagnose` 与 `uv run svior --framework-smoke` 均返回退出码 `0`（`model_calls: 2`, `stages: 1`, `artifact_verified: true`, `delivery_receipt: true`）；
- **前端构建**：`npm run check` 0 TS 错误，`npm run build` 正常产出至 `svior/web/static/`；
- **真实浏览器全链路验收**（独立临时服务端 `127.0.0.1:18770`，`1440×900` 浅/深双色 + `390×844` 移动端）：
  - `0` JS Console 错误、`0` 失败网络请求、`0` 横向溢出；
  - 右侧 `上下文` 面板历史步骤 `-1` / `-2` 均完整还原 `System Prompt` 与 `Tools`，`总览 ↔ 上下文` 切页零加载闪烁；
  - `#/settings/nodes` 正确展示 `Tailscale 免 Token 就绪` 与折叠备用配对区，`#/settings/identity` 与设置侧栏已彻底清除 QQ / NapCat 残留。
