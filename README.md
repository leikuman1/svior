# Svior — 个人智能体中枢

面向个人长期协作场景的轻量 AI Agent 中枢，采用 **Python（FastAPI / Deep Agents / SQLite WAL）+ React / TypeScript / Vite** 架构，配套原生 Rust/Tauri 桌面端（`svior-desktop`），聚焦 **KV-Cache 友好的长上下文引擎、Tailscale 私网直连边缘节点、四层作用域隔离记忆、细粒度权限治理与轻量异步任务编排**（支持飞书官方长连接通道与云端 MCP 扩展）。

> **工程验证现状**（详见 [Phase 36 顶层 Prompt 与 SOUL.md 验收记录](docs/backend/phase-36-system-prompt-and-soul.md)）：
> - 后端全量回归：**`304 passed, 9 skipped`**（`uv run pytest -q`，覆盖运行时中间件、WAL 上下文压缩、顶层 Prompt & `SOUL.md`、边缘节点 RPC、飞书渠道、MCP、轻量编排与 Worktree 隔离）；
> - 前端构建：`npm run check` 零类型错误，`npm run build` 产出至 `svior/web/static/`，桌面（`1440×900` 浅/深双色）与移动（`390×844`）双视口实机验收通过；
> - 支持离线全链路烟测（`--diagnose` / `--framework-smoke`）、Tailscale 私网 HTTPS/WSS 免 Token 直连与 Debian 12 `systemd` 单机部署。

---

## 核心架构

```mermaid
flowchart TB
    subgraph Client["客户端与接入层"]
        WebUI["React + TS 原生桌面 WebUI\n思考链流式 / 上下文调试器 / SWR 缓存"]
        Desktop["svior-desktop (Tauri + Rust)\nTailscale HTTPS/WSS 直连 · 本机边缘节点"]
        Feishu["飞书自建应用通道\n官方长连接 · 防抖合批 · 交互审批卡片"]
    end

    subgraph Control["服务、总线与权限治理"]
        API["FastAPI 服务\nREST + /api/events + /api/nodes/ws"]
        Router["ChatRouter & SettingsService\n消息路由 · 飞书防抖 · 配置热重载 · 脱敏轮换"]
        Bus["EventBus\n事件先落库后分发 · 瞬时流式通道 · 跨分片脱敏"]
        Gov["Governance 治理引擎\nask / auto / full_auto · 命名空间通配 · Shell 审批"]
    end

    subgraph Runtime["高韧性运行时与轻量编排"]
        MW["Deep Agents + RuntimeMiddleware\n128K/100K 前缀保留压缩 · 预算预扣 · 上下文快照"]
        Prompts["prompts.py + context_guard.py\n静态 System 前缀 · env_fingerprint 事件提醒"]
        Tools["ToolRegistry\nCloud / Memory / Task / MCP(按需) / Edge Node"]
        Orch["轻量单执行器 Orchestrator\nSQLite 租约栅栏 · Git Worktree 隔离 · waiting_node 自动唤醒"]
        LLM["LLMClient + CircuitBreaker\n熔断探测 · 备用模型降级 · KV-Cache 统计"]
    end

    subgraph Store["SQLite WAL 持久化 (svior/storage/)"]
        DB[("svior.db\ncontext_entries / sessions / tasks / runs / events")]
        Mem["四层记忆 MemoryStore\n偏好 / 任务摘要 / 会话 / 语义\nSQLite FTS5 + 可选向量检索"]
    end

    WebUI <-->|HTTPS / WSS| API
    Desktop <-->|Tailscale Serve WSS| API
    Feishu <-->|长连接 WS| Router
    API --> Router
    Router --> Gov
    Router <--> Bus
    Gov --> MW
    Gov --> Orch
    Orch --> MW
    MW --> Prompts
    MW --> Tools
    MW --> LLM
    MW <--> Mem
    Bus --> DB
```

---

## 核心工程亮点与代码导航

| 模块 | 解决的工程问题 | 核心实现与源码入口 |
| --- | --- | --- |
| **长上下文与 KV-Cache 保护** | 滑窗截断破坏缓存命中、长对话溢出、历史锚定导致误判离线 | SQLite WAL 写穿 `context_entries` 日志 + 128K/100K Prefix-Preserving 摘要检查点 + `env_fingerprint` 事件驱动 `<system-reminder>`（[`svior/context.py`](svior/context.py)、[`svior/context_guard.py`](svior/context_guard.py)、[`svior/runtime/prompts.py`](svior/runtime/prompts.py)） |
| **高韧性运行时与实时可观测** | 工具循环失控、推理过程泄漏进历史、上下文黑盒难排查 | `RuntimeMiddleware` 预算预扣与串行化、仅前端流式 `reasoning` 思考链、去重压缩的 Context Window 调试快照与前端 SWR 缓存（[`svior/runtime/middleware.py`](svior/runtime/middleware.py)、[`svior/context_debug.py`](svior/context_debug.py)） |
| **统一工具层与边缘节点** | 多源工具 Schema 撑爆上下文、跨机访问本机文件难保安全 | `ToolRegistry` 统一管理内置/MCP/边缘节点工具与按需加载；`NodeRegistry` 支持 Tailscale Serve 零 Token 鉴权、反向 WSS 挂载与顶号立即 fail-fast（[`svior/runtime/registry.py`](svior/runtime/registry.py)、[`svior/runtime/mcp_client.py`](svior/runtime/mcp_client.py)、[`svior/nodes.py`](svior/nodes.py)） |
| **轻量任务编排与 Worktree 隔离** | 后台任务冲突、误改主工作区、设备离线任务直接失败 | 轻量单执行器 `Orchestrator` 支持 SQLite owner/generation 租约栅栏、可选 detached Git Worktree 隔离、崩溃转 `takeover` 与 `waiting_node` 离线挂起自动续跑（[`svior/orchestration/orchestrator.py`](svior/orchestration/orchestrator.py)、[`svior/orchestration/worktree.py`](svior/orchestration/worktree.py)） |
| **模块化存储与服务分层** | 单文件膨胀难以维护、热重载配置与消息投递耦合 | `svior/storage/` 按领域拆分 5 个子模块；`app.py` 拆分为 `settings_service.py`（校验/热重载/脱敏）与 `chat_router.py`（消息路由/飞书防抖/投递对账） |
| **飞书通道与三档权限治理** | 移动端随时协作审批、高危 Shell 命令失控 | 飞书官方长连接机器人 + 交互式卡片审批；`ask / auto / full_auto` 三档权限模式与 `fnmatch` 命名空间规则矩阵（[`svior/channels/feishu.py`](svior/channels/feishu.py)、[`svior/governance.py`](svior/governance.py)） |

---

## 目录结构

```text
svior/
├─ svior/
│  ├─ storage/          # SQLite WAL 分层存储（base / sessions / tasks / memory / context_log）
│  ├─ runtime/          # Deep Agents 引擎、prompts.py、middleware、LLM 熔断、ToolRegistry、MCP Client
│  ├─ orchestration/    # 轻量单执行器异步编排器与 Git Worktree 隔离
│  ├─ channels/         # 本地会话通道（LocalChannel）与飞书长连接通道（FeishuChannel）
│  ├─ web/              # FastAPI 路由、WebSocket 事件流与构建后的前端静态资源
│  ├─ app.py            # 服务组装与对外门面
│  ├─ soul.py           # SOUL.md 人格文件管理、内置预设与防注入净化
│  ├─ settings_service.py # 配置校验、凭据脱敏轮换与运行时热重载
│  ├─ chat_router.py    # 入站消息调度、飞书防抖、审批卡片与任务结果投递
│  ├─ context.py        # 持续身份、WAL 上下文日志与 Prefix-Preserving 压缩
│  ├─ context_debug.py  # Context Window 调试快照（哈希去重 + 内存回填）
│  ├─ context_guard.py  # env_fingerprint 变更提醒与重复错误限流
│  ├─ nodes.py          # 边缘节点反向 WSS 网关（支持 Tailscale Serve 零 Token 鉴权）
│  ├─ memory.py         # 四层记忆存储与 FTS5 / 向量降级检索
│  ├─ governance.py     # 三档权限模式、命名空间规则矩阵与速率限制
│  └─ bus.py            # 先落库后分发的有界队列 EventBus 与瞬时流式通道
├─ webui/               # React + TypeScript + Vite 纯黑白桌面/移动端自适应工作台
├─ evals/               # 离线 / 实模行为评测基线
├─ tests/               # 300+ pytest 单元测试、集成测试与离线全链路烟测
├─ deploy/              # Debian 12 systemd 单机托管配置与运维脚本
└─ docs/                # Phase 01–35 前后端设计、部署与阶段验收记录
```

---

## 快速启动

```powershell
uv sync --all-extras
uv run svior
```

启动后自动打开浏览器进入 `http://127.0.0.1:8000`（可用 `--port` 换端口，`--no-browser` 不自动打开）。服务默认仅绑定本机回环地址，推荐通过 **Tailscale Serve** 提供私网 HTTPS / WSS 加密访问，请勿直接暴露至公网。

- 第一次启动无需 API Key，可在「设置」页管理 OpenAI 兼容接口地址（不含 `/chat/completions`）、模型、API Key、上下文窗口、飞书、MCP 与本机边缘节点设置；也支持通过 `SVIOR_API_KEY`、`ZHIPU_API_KEY`、`OPENAI_API_KEY` 环境变量注入。
- 源码运行数据默认写入 `data/`（`svior.json` 保存配置，`svior.db` 保存会话、上下文日志、任务、记忆与投递回执）。日志、接口与流式输出均自动脱敏。

---

## 开发、验证与部署

### 后端测试与诊断

```powershell
uv run pytest -q
uv run svior --diagnose
uv run svior --framework-smoke
```

### 前端开发与构建（`webui/` → `svior/web/static/`）

```powershell
cd webui
npm ci
npm run check   # TypeScript 静态类型检查
npm run build   # Vite 生产构建至 svior/web/static/
npm run dev     # 本地热重载开发服务器（代理 /api 与 /health 至 127.0.0.1:8000）
```

### Debian 12 单机部署与 Tailscale 直连

参见 [Debian 安装与维护手册](docs/deployment/debian.md) 与 [Phase 33 Tailscale 私网 HTTPS/WSS 直连](docs/deployment/phase-33-tailscale-https-wss.md)：支持 `systemd` 单实例托管、`tailscale serve --bg http://127.0.0.1:8000` 私网零 Token 直连以及 `GET /health/live` / `GET /health/ready` 探针。

---

## 阶段演进与验收文档

<details>
<summary>展开查看 Phase 01 – Phase 37 完整设计与验收记录</summary>

- [Phase 01 工程地基](docs/phases/phase-01-foundation.md)
- [Phase 02 模型与工具运行时](docs/backend/phase-02-runtime.md)
- [Phase 03 持久任务编排](docs/backend/phase-03-orchestration.md)
- [Phase 04 记忆与权限治理](docs/backend/phase-04-memory-governance.md)
- [Phase 05 NapCat QQ 通道（已于 Phase 35 退役）](docs/backend/phase-05-napcat.md)
- [Phase 06 集成、验证与发行](docs/phases/phase-06-integration.md)
- [Phase 07 持续身份与上下文工程](docs/backend/phase-07-context-identity.md)
- [Phase 08 多角色运行时](docs/backend/phase-08-runtime-agents.md)
- [Phase 09 事件驱动编排](docs/backend/phase-09-event-orchestration.md)
- [Phase 10 有界自主探索](docs/backend/phase-10-exploration.md)
- [Phase 11 中枢集成验证](docs/phases/phase-11-hub-integration.md)
- [Phase 12 Deep Agents / LangGraph 框架重构](docs/phases/phase-12-framework-refactor.md)
- [Phase 13 Web 服务重构（去 PySide6）](docs/phases/phase-13-web-service.md)
- [Phase 14 持久消息队列（方案）](docs/backend/phase-14-msgqueue.md)
- [Phase 15 Agent Memory 重设计（方案）](docs/backend/phase-15-agent-memory.md)
- [Phase 16 SQLite 持久任务调度](docs/backend/phase-16-durabletask.md)
- [Phase 17 Debian 单机部署与运行维护](docs/backend/phase-17-debian-deployment.md)
- [Phase 18 会话式工作区：合并对话与工作台](docs/front/phase-18-conversation-workspace.md)
- [Phase 19 设置即时生效与 Auto 自动权限模式](docs/front/phase-19-settings-auto-mode.md)
- [Phase 20 纯黑白无彩色原生桌面重构与实时流式输出](docs/front/phase-20-monochrome-shell-streaming.md)
- [Phase 21 任务编排流水线与审批检视深化](docs/front/phase-21-task-pipeline-inspector.md)
- [Phase 22 命令面板、原生分组偏好与权限规则矩阵](docs/front/phase-22-command-palette-preferences.md)
- [Phase 23 移动端响应式打磨、无障碍与性能复核及最终验收](docs/front/phase-23-polish-responsive-release.md)
- [Phase 24 静态 System 前缀、模型自主记忆工具与 Eval 基线](docs/backend/phase-24-cache-memory-evals.md)（[实模评测报告](docs/evals/phase-24-live-eval.md)）
- [Phase 25 编排松绑、产品大瘦身、三档权限与 Lucide 图标升级](docs/backend/phase-25-slim-orchestration-permissions.md)
- [Phase 26 飞书自建应用长连接通道、交互式审批卡片与设置页清晰化](docs/backend/phase-26-feishu-channel.md)
- [Phase 27 ToolRegistry 统一工具层、命名空间权限治理与云端 MCP 接入](docs/backend/phase-27-tools-mcp.md)
- [Phase 28 本机边缘节点、跨机 SHA-256 验真与离线 waiting_node 挂起续跑](docs/backend/phase-28-edge-node.md)
- [Phase 29 env_fingerprint 变更同步、抗历史锚定与报错限流（Context Guard）](docs/backend/phase-29-context-guard-anchoring.md)
- [Phase 30 前端架构重构、原生桌面侧边栏与主从式设置工作台](docs/front/phase-30-frontend-refactor-desktop-ux.md)
- [Phase 31 实时思考链与工具步骤胶囊、Context Window 调试侧边栏及实时缓存命中率](docs/front/phase-31-reasoning-stream-context-inspector.md)
- [Phase 32 SQLite WAL 写穿上下文日志、128K/100K Prefix-Preserving 压缩与桌面端单实例止血](docs/backend/phase-32-wal-compaction-128k-single-instance.md)
- [Phase 33 Tailscale 私网 HTTPS / WSS 免 Token 直连与桌面端保活修复](docs/deployment/phase-33-tailscale-https-wss.md)
- [Phase 34 & 35 本机设备设置同步、上下文快照 SWR 优化与架构重构](docs/backend/phase-34-35-nodes-sync-and-refactor.md)
- [Phase 36 顶层 System Prompt 重设计与 SOUL.md 灵魂人格引擎](docs/backend/phase-36-system-prompt-and-soul.md)
- [Phase 37 统一对话模块、飞书多会话与双端推送同步及首屏启动加速](docs/backend/phase-37-conversations-sync-and-perf.md)
- [重点 Bug 与排查记录](docs/bugs/README.md)
- [性能优化报告：上下文窗口切换与首屏冷启动](docs/performance/context-debug-and-startup-optimization.md)
- [评测报告：System Prompt vs Tool Schema 消融实验](docs/evals/phase-37-prompt-vs-schema-ablation.md)

</details>
