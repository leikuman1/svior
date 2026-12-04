# Phase 28 — 本机边缘节点（`svior-node`）、跨机 SHA-256 验真与离线 `waiting_node` 挂起续跑

## 1. 背景与目标

Phase 24–27 已使 Debian 云端 Svior 拥有 7×24 独立运转、KV-Cache 保护、飞书官方长连接与云端 MCP 能力。为了优雅承接最后 10%～20% 不可上云的本机隐私文件与本地工程工具，同时避免全盘双向同步与笔记本合盖失败，Phase 28 落地轻量边缘节点体系：

1. **云端节点网关 `NodeRegistry` + `/api/nodes/ws`（`svior/nodes.py`、`svior/web/server.py`）**：
   - 失败关闭（Fail-Closed）鉴权：必须携带匹配 `nodes.token`（或 `SVIOR_NODE_TOKEN`）的 `Authorization: Bearer` 请求头，未配置 Token 或关闭开关一律拒绝；
   - 实现 `ToolProvider` 协议，将在线节点上报的能力动态注册为 `node:<node_id>.<tool>`（标记 `availability="device_bound"`），完全融入 Phase 27 `ToolRegistry` 与 `Governance` 命名空间权限和飞书审批流；
   - 持久化已知节点 Manifest（`nodes:known_manifests`），确保笔记本合盖离线时云端依然知道该节点工具的存在并可优雅挂起。
2. **极简独立本机客户端 `svior-node`（`svior/node_agent.py`）**：
   - 零 LLM 依赖、零 SQLite、零界面，通过 `uv run svior-node` 一键在 Windows / macOS / Linux 启动，支持断线指数退避重连与心跳保活；
   - 严格目录白名单（`--workspace alias=path`）+ 符号链接逃逸硬拦截；默认只暴露文件工具，本地 Shell 执行（`exec`）需显式传 `--allow-exec` 且强制标记 `high_risk=True`（在 `ask`/`auto` 模式下必经人工审批）；
   - 内置轻量本地幂等账本（`~/.svior-node/ledger.json`，按 `action_id` 缓存最近 500 条变更回执），断网重连绝不重复写盘或重复执行副作用。
3. **跨机 SHA-256 产物验真 `FileProbe`（`svior/orchestration/artifacts.py`）**：
   - 抽象 `FileProbe` 接口：`LocalFileProbe` 走云端本地磁盘，`NodeFileProbe` 通过 WebSocket 向 `svior-node` 发起 `probe_artifact` RPC，由本机算完 `{exists, size, sha256}` 回传几十字节 JSON，**绝不上传隐私大文件原件**。
4. **笔记本合盖挂起与开盖自醒（`TaskState.waiting_node`）**：
   - 后台任务调用离线 `device_bound` 工具时，写持久化 Outbox 记录并干净挂起为 `TaskState.waiting_node`（不判失败、不误报人工接管、跨服务重启保持挂起）；
   - 本机开盖重连 `/api/nodes/ws` 后，在线回调自动触发 `Orchestrator.wake_waiting_node(node_id)`，将挂起任务重新入队从断点续跑，完成后经飞书/WebUI 安静推送结果。

---

## 2. 核心变更清单

| 模块 | 文件 | 变更内容 |
| --- | --- | --- |
| 契约与配置 | `svior/types.py`, `svior/config.py`, `pyproject.toml` | 新增 `TaskState.waiting_node`、`EventKind.node_state`、`NodesConfig`（支持 `SVIOR_NODE_TOKEN`），默认放行 `node:*` 并无感迁移 Phase 27 旧清单，注册 `svior-node` 入口命令 |
| 云端节点网关 | `svior/nodes.py`, `svior/web/server.py`, `svior/app.py` | `NodeRegistry`（`ToolProvider`）、`NodeOfflineError`、`/api/nodes/ws` 鉴权长连接、`DELETE /api/nodes/{node_id}`、全链路 Token 脱敏与 `nodes_status` 快照 |
| 边缘客户端 | `svior/node_agent.py` | `IdempotencyLedger`、`NodeExecutor`、`NodeAgentClient` 与 `svior-node` CLI |
| 编排与验真 | `svior/orchestration/artifacts.py`, `orchestrator.py`, `svior/runtime/engine.py`, `middleware.py` | `FileProbe` / `LocalFileProbe` / `NodeFileProbe`、`waiting_node` 挂起与 `wake_waiting_node` 自动唤醒、对话态优雅提示离线 |
| WebUI | `webui/src/features/secondary/SettingsView.tsx`, `App.tsx`, `types/api.ts`, `api/endpoints.ts`, `utils/format.ts` | 设置页新增纯黑白「本机边缘节点（`svior-node`）」配对与状态面板，任务状态新增 `等待本机上线` 标签，构建输出至 `svior/web/static/` |
| 测试 | `tests/test_phase28_edge_node.py` | 覆盖白名单/防穿越/幂等账本/SHA-256 探针、真实 Uvicorn WebSocket 双向鉴权与 RPC、离线挂起 `waiting_node` 到上线自动续跑全链路 |

---

## 3. Windows 本机接入指南

1. 在 Svior WebUI「设置 → 本机边缘节点（`svior-node`）」填入自定义配对 Token 并保存（即时生效）。
2. 如云端仅监听 `127.0.0.1:8000`，先保持本地 SSH 端口转发（例如 `ssh -N -L 8000:127.0.0.1:8000 svior-agent`）；如已配置域名 HTTPS 反代，直接填 `wss://你的域名/api/nodes/ws`。
3. 在 Windows 终端运行：
   ```powershell
   uv run svior-node --url ws://127.0.0.1:8000/api/nodes/ws --token <配对Token> --node-id win_pc --workspace antilog=D:\antilog
   ```
   （如需允许在本机白名单目录执行受审批的命令，可附加 `--allow-exec`。）
4. 刷新 Svior 设置页即可看到 `win_pc` 在线状态与 `node:win_pc.*` 挂载工具；笔记本合盖离线时后台任务会自动挂起为「等待本机上线」，开盖连回后自动完成。

---

## 4. 验证记录

- 前端检查与构建：`cd webui && npm run check && npm run build` 零错误，产物输出至 `svior/web/static/`。
- 本地后端测试：`uv run pytest -q tests/test_phase28_edge_node.py` 与全量回归全通过；`uv run python scripts/run_eval.py --mode mock` 6/6 通过。
- 云端 Debian 12 部署：推送 `main` 并经 `~/deploy.sh` 自动同步重启，服务端 Phase 25–28 回归、飞书长连接、Context7 MCP 与 `/api/config` 脱敏验收通过。
