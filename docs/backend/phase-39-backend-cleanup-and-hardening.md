# Phase 39 — 服务端冗余清理、隐患加固与热点函数拆解

## 背景与目标

在完成 Phase 34–38 连续演进后，对 `svior/` 服务端（48 文件、1.23 万行）进行定向代码审计与轻量化重构，在 **100% 保持公共 API 与旧配置/测试兼容** 的前提下，解决四类问题：
1. **凭据收集三处重复且口径漂移**：`engine.py`、`web/server.py`、`settings_service.py` 各自维护一套密钥提取逻辑，导致 `RuntimeEngine._redact` 漏掉 `embedding.api_key` 与 `SVIOR_EMBED_API_KEY`；
2. **潜在运行隐患**：`StdioMcpSession` 未消费子进程 `stderr` 管道存在缓冲满死锁风险；`nodes.py` 离线写入只写不读的 `nodes:outbox:` KV 且未在 WS 循环落实 `heartbeat_timeout`；`/api/memories` 与 `/api/identity/bindings` 未统一使用 `object_body()` 校验；
3. **跨文件重复样板与死代码残影**：MCP 会话协议方法、内置 `ToolProvider`、编排器中断收尾重复，以及零引用类型/常量/垫片残留；
4. **热点函数圈复杂度偏高**：`RuntimeEngine.run()`（337 行 / CC 101）与 `RuntimeMiddleware.awrap_tool_call()`（185 行 / CC 62）可读性与扩展性受限。

---

## 核心改动

### 1. 统一凭据收集与脱敏（`svior/secrets.py`）
- 新增共享模块 `svior/secrets.py`（`is_sensitive_key`、`collect_config_secrets`、`redact_secrets`），按长度降序统一收集 LLM / Embedding（含 `SVIOR_EMBED_API_KEY`）/ Executor / Feishu / Nodes / MCP（`auth_token`、敏感请求头、环境变量）凭据；
- `svior/runtime/engine.py`、`svior/web/server.py`、`svior/settings_service.py` 全部收敛至单一来源（`mcp_client.py` 保留 `is_sensitive_key` 重导出以保持向后兼容），补齐流式与引擎侧对 Embedding Key 的脱敏缺口。

### 2. 隐患修复与查询优化
- **`svior/runtime/mcp_client.py`**：`StdioMcpSession` 启动子进程改为 `stderr=asyncio.subprocess.DEVNULL`，消除高日志量 MCP Server 写满管道缓冲导致的死锁；
- **`svior/nodes.py`**：
  - 移除只写不读的 `nodes:outbox:<action_id>` SQLite KV 写入；
  - `handle_websocket()` 接收循环正式套用 `config.nodes.heartbeat_timeout`，超时以 `1001 Heartbeat timeout` 主动断开并回收半开连接；
- **`svior/web/server.py`**：`/api/memories` 与 `/api/identity/bindings` 改用 `object_body(request)`，非法 JSON 或非对象载荷稳定返回 `400` 而非 `500`；
- **`svior/storage/memory.py`**：`search_fts()` 将逐条循环查询改为单次 `WHERE id IN (...)` 批量读取并保持 FTS 排序。

### 3. 重复合并与死代码清理
- **重复合并**：
  - `svior/runtime/mcp_client.py`：抽取 `_BaseMcpSession` 基类，合并 `HttpMcpSession` 与 `StdioMcpSession` 完全重复的 `connect()` / `list_tools()` / `call_tool()`；
  - `svior/runtime/registry.py`：抽取 `_BuiltinToolProvider` 基类，统一 `WorkspaceToolProvider` / `MemoryToolProvider` / `TaskToolProvider` / `WebToolProvider` 样板；
  - `svior/orchestration/orchestrator.py`：抽取 `_interrupt_running_stages()` 供 `_interrupt` 与 `_mark_uncertain` 复用。
- **死代码清理**：
  - `svior/types.py`：移除零引用的 `ToolSpec`、`ToolResultData`、`QuotaSnapshot`、`RuntimeStatus`、`ChannelMessage.sender_name`；
  - `svior/config.py`：移除零引用的 `LLMConfig.embed_model`、`ContextConfig.consolidate`、`SviorConfig.local_channel_enabled`（旧 `svior.json` 中未知键由 `_merge` 自动静默忽略，零破坏）；
  - `svior/app.py`：移除 Phase 35 遗留的零引用垫片（`_RESTART_FIELDS`、`_SETTINGS_SECTIONS`、`_chat_runs`、`_validate_patch`、`_validate_settings`、`_send`、`_session_output`）并合并 `_execute` / `_raw_execute`；
  - `svior/runtime/engine.py`、`llm.py`、`bus.py`、`context.py`、`__main__.py`：清理未用常量（`WORKSPACE_TOOLS`/`ALL_TOOLS`/`READ_TOOLS`）、死变量 `is_first_chunk`、零引用方法（`dropped_counts`、`bindings`）及多余导入。

### 4. 热点函数拆解（复杂度实测对比）

| 目标函数 | 重构前 | 重构后 | 拆出子方法 |
| --- | --- | --- | --- |
| `RuntimeEngine.run()` / `work()` | 337 行 (CC 101) / 270 行 (CC 88) | 243 行 (CC 43) / 176 行 (CC 30) | `_resolve_run_config`、`_build_registry`、`_context_budgets`、`_prepare_context`、`_maybe_compact_history`、`_build_stream_callback`、`_record_turn` |
| `RuntimeMiddleware.awrap_tool_call()` | 185 行 (CC 62) | **62 行 (CC 14)**（-77% CC） | `_display_name_for`、`_resolve_tool_policy`、`_try_auto_query`、`_ensure_approval`、`_apply_error_tracking` |

---

## 验收结果

- **新增专项回归**：`tests/test_phase39_cleanup_and_hardening.py`（6 项：统一密钥脱敏含 Embedding Key、Stdio MCP 150KB stderr 防死锁、离线节点零 `nodes:outbox:` 写入、边缘节点心跳超时断连、API 非法 JSON 返回 400、FTS 批量检索）；
- **后端全量回归**：`uv run pytest -q` — **`318 passed, 9 skipped`**（45.80s）；
- **离线诊断与烟测**：`uv run svior --diagnose` 与 `uv run svior --framework-smoke` 均返回退出码 `0`（`model_calls: 2`, `artifact_verified: true`, `delivery_receipt: true`）。
