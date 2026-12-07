# Svior 重点 Bug 与排查记录

> 仅记录具有架构价值、跨端/并发/性能影响的非琐碎缺陷；每条保持精简，写清「现象 → 根因 → 修复 → 回归点」。

| 编号 | 阶段 | 问题简述 | 根因 | 修复方案 |
| :--- | :--- | :--- | :--- | :--- |
| **BUG-01** | Phase 29 | 边缘节点上线后，模型仍沿用历史轮次答复「无法连接 Windows 电脑」（拒绝锚定） | `context:history` 中多轮否定回答压过工具列表，且运行时未向模型同步环境变化 | `svior/context_guard.py` 引入 `env_fingerprint` 变化检测，仅在环境变化时于最新 user 消息尾部一次性附带 `system-reminder`（不破坏静态 System 前缀 KV-Cache） |
| **BUG-02** | Phase 32 | 桌面端约 70 秒出现重复连接或双实例互踢 | 客户端未强制单实例锁，重启或异常唤醒时并发启动多个 `svior-desktop` 进程 | 桌面端加单实例互斥锁；云端 `NodeRegistry` 顶替旧 WS 时立即 fail-fast 旧连接挂起 RPC |
| **BUG-03** | Phase 33 | 桌面端直连/隧道约 33 秒静默断连 | 中间链路对无流量 WebSocket 提前超时回收，客户端未发送定时保活心跳 | 升级 Tailscale Serve 私网 HTTPS/WSS 免 Token 直连，并在节点 WS 客户端加上定期 ping/pong 保活与指数退避重连 |
| **BUG-04** | Phase 34 | 切换会话或右侧 Context Window Tab 时明显卡顿闪烁 | 前端切 Tab 清空 `useState` 重拉；后端每次重复打包最近 8 轮完整 `system_prompt` 与全量 `tools`（~110KB+）；且首次冷读未回填进程内存 | 后端 `ContextDebugStore._compact_wire_payload` 按 `system_hash`/`tools_hash` 顶层共享池去重 + 冷读回填内存；前端 `contextDebugStore.ts` 加 SWR 内存缓存、inflight 去重与 140ms 防抖 |
| **BUG-05** | Phase 35 | 拆分模块后出现 `context_debug` 循环导入 | `svior/context_debug.py` 顶层导入 `svior.runtime.llm.estimate_tokens`，在 `runtime.engine` 之前导入时触发环依赖 | 将 `estimate_tokens` 延迟到 `build_context_debug_snapshot` 函数内部导入 |
| **BUG-06** | Phase 37 | 飞书对话串台进桌面端新对话的 Context Window | 1) 飞书管理员私聊直接落到 `scope="local"`，与桌面端 `legacy` 共享同一上下文和 Debug 快照；2) `useEventSync.ts` 在 WS 事件无 `web_session_id` 时回退 `?? activeSessionRef.current`，把外部事件错挂到当前激活会话 | 抽出统一 `ConversationService`（`svior/conversations.py`），飞书主账号会话独立使用 `web_sessions`（`local:web:<sid>`，仅个人记忆共享 `local`，上下文严格隔离）；移除前端 `?? activeSessionRef.current` 兜底 |
| **BUG-07** | Phase 37 | 客户端首次启动加载对话耗时明显偏长 | 1) FastAPI 未开启 GZip，399KB JS 与 114KB `/api/snapshot` 明文传输；2) `/assets/*` 缺 `immutable` 缓存头；3) `/api/snapshot` 携带 250 条事件 + 100 条旧消息；4) `App.tsx` 等 `/api/sessions` 返回后才重定向到上次会话，形成 3 步串行瀑布流 | 后端启用 `GZipMiddleware(minimum_size=1024)` + `/assets/*` 一年 `immutable` 缓存 + `/api/snapshot` 瘦身（60 事件 / 20 旧消息）；前端启动第 1 帧直接跳转 `localStorage` 上次会话并行拉取消息，404 时平滑回退 |
| **BUG-08** | Phase 40 | 联网查询时单次 `web_fetch` 超时（`ReadTimeout`）直接导致整轮对话失败 | `WebToolRunner` 底层 `httpx.AsyncClient(timeout=20.0)` 抛出 `httpx.ReadTimeout`（继承自 `httpx.HTTPError`，非 Python 内置 `TimeoutError`/`OSError`），`WebToolProvider` 未兜底且 `ReActRunner.execute_tool_call` 漏捕 `httpx.HTTPError`，异常直穿 `RuntimeEngine.run` 中止整轮会话（详见 [bug-08-web-fetch-read-timeout.md](./bug-08-web-fetch-read-timeout.md)） | `WebToolProvider.execute` 捕获 `httpx.TimeoutException`/`httpx.HTTPError`/`RuntimeError` 转为 `(False, 降级提示)`；`ReActRunner.execute_tool_call` 兜底 `httpx.HTTPError`；`classify_tool_error` 识别 `*Timeout` 异常类名 |
