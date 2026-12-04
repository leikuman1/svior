# Phase 27 — `ToolRegistry` 统一工具层、命名空间权限治理与云端 MCP 接入

## 1. 背景与目标

Phase 24–26 已完成 KV-Cache 静态前缀保护、稀疏主 Agent + 直通/验收双模式编排及飞书官方长连接通道，但工具层仍写死在 12 个内置工具集合中，云端 Svior 尚无法独立连接外部能力（联网搜索、GitHub、Notion、邮件等）。

Phase 27 彻底打破工具硬编码，在**零额外第三方依赖**的前提下落地四大升级：

1. **统一 `ToolRegistry` + `ToolProvider` 协议（`svior/runtime/registry.py`）**：
   - 将内置工作区工具（`cloud:*`）、记忆工具（`memory:*`）、后台任务工具（`task:*`）与外部 MCP 工具（`mcp:<server>.<tool>`）全部统一为 `ToolDescriptor`（自带 `availability: "always_on" | "device_bound"`、`node_id`、`read_only`、`high_risk` 元数据，直接为 Phase 28 本机边缘节点铺平道路）。
   - 自动将外部工具名转换为 OpenAI/DeepSeek 严格兼容的 `wire_name`（`^[a-zA-Z0-9_-]{1,64}$`），避免网关因冒号/点号返回 HTTP 400。
2. **命名空间 `fnmatch` 权限治理（`svior/governance.py`、`svior/app.py`）**：
   - 移除 `svior/app.py` 对静态内置工具名的校验锁，支持通配符模式（如 `cloud:*`、`memory:*`、`mcp:github.*`、`node:win_pc.*`、`*:bash`）。
   - 保持 **`deny > approval > allow`** 铁律；MCP 工具的 `readOnlyHint` 与 `destructiveHint` 注解自动联动 `ask` / `auto` / `full_auto` 三档模式。
3. **零依赖标准 JSON-RPC 2.0 MCP Client（`svior/runtime/mcp_client.py`）**：
   - 原生支持 **Streamable HTTP / SSE**（云端远程 MCP，支持 `Mcp-Session-Id`、Bearer Token、`${ENV_VAR}` 展开与 `nextCursor` 分页）与 **Stdio 本地子进程**（禁用 `shell=True`、隔离宿主敏感环境变量、安全进程树回收）。
   - 单服务连接故障严格隔离，不阻塞主服务启动；保存设置或调用 `POST /api/mcp/reload` 即可**即时热重载**，无需重启 `svior.service`。
4. **按需加载工具 Schema（保护上下文与 KV-Cache）**：
   - 当外部工具数 ≤ `lazy_schema_threshold`（默认 `12`）时直接绑定为一级工具；
   - 超过阈值时自动切换为「按字母序排列的紧凑静态工具索引 + `describe_tool` / `call_tool` 元工具」，保持静态 `system` 前缀可缓存，同时 `RuntimeMiddleware` 在执行 `call_tool` 前按**真实目标工具**执行权限与人工审批校验，杜绝借元工具绕过治理。

---

## 2. 核心变更清单

| 模块 | 文件 | 变更内容 |
| --- | --- | --- |
| 配置与热重载 | `svior/config.py`, `svior/app.py`, `svior/web/server.py` | 新增 `McpConfig` / `McpServerConfig`，默认 `allowed_tools` 放行 `mcp:*`；支持保存 MCP 配置实时热重载、`POST /api/mcp/reload`，`/api/config` 与日志全链路脱敏 `auth_token` 及敏感 `headers`/`env` |
| 命名空间治理 | `svior/governance.py` | `Governance.decide()` 升级为双名 `fnmatch` 匹配（`wire_name` + `canonical_name`），联动 `read_only`/`high_risk` 与三档权限模式 |
| 工具注册表 | `svior/runtime/registry.py` | `ToolDescriptor`、`ToolProvider`、`WorkspaceToolProvider`、`MemoryToolProvider`、`TaskToolProvider`、`ToolRegistry` 与按需加载 `describe_tool`/`call_tool` |
| MCP 客户端 | `svior/runtime/mcp_client.py` | `HttpMcpSession`（JSON + SSE）、`StdioMcpSession` 与 `McpManager` |
| 运行时接入 | `svior/runtime/engine.py`, `svior/runtime/middleware.py` | `RuntimeEngine` 统一通过 `ToolRegistry` 组装工具；`RuntimeMiddleware` 解析目标工具描述符并拦截 `call_tool` 做完整治理与审批 |
| WebUI | `webui/src/features/secondary/SettingsView.tsx`, `App.tsx`, `types/api.ts`, `api/endpoints.ts` | 设置页新增纯黑白「外部工具（MCP 服务）」管理区块，支持增删 HTTP/Stdio 服务、调整按需加载阈值、一键重连与查看已发现工具 |
| 测试 | `tests/test_phase27_tools_mcp.py` | 覆盖 `fnmatch` 治理与 `deny` 优先、HTTP/SSE 分页与会话头、真实 Stdio 子进程往返、按需加载 Schema + `call_tool` 审批拦截、热重载与密钥脱敏 |

---

## 3. 验证记录

- 前端检查与构建：`cd webui && npm run check && npm run build` 零错误，产物输出至 `svior/web/static/`。
- 本地后端测试：`uv run pytest -q tests/test_phase27_tools_mcp.py` 与全量回归全通过；`uv run python scripts/run_eval.py --mode mock` 6/6 通过。
- 云端 Debian 12 部署：推送 `main` 并经 `~/deploy.sh` 自动同步重启，服务端 Phase 27 测试、`/api/config` 脱敏与 `/api/mcp/reload` 验收通过。
