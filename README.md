# Svior — 本地多角色 AI Agent 工作台

面向本地工程化场景的个人多角色 AI Agent 工作台，采用 **Python（FastAPI / Deep Agents / LangGraph）+ React / TypeScript / Vite + SQLite** 架构，聚焦 **高韧性 Agent 运行时治理、持久化多角色编排与断点恢复、四层作用域隔离记忆与细粒度权限审批**（可选接入 QQ / OneBot 11 远程通道）。

> **工程验证现状**（详见 [Phase 23 最终验收记录](docs/front/phase-23-polish-responsive-release.md)）：
> - 后端全量回归：**`383 passed`**（`uv run pytest -q`，覆盖运行时中间件、编排恢复、记忆隔离、权限治理、事件总线与 Web API）；
> - 前端构建：`npm run check` 零类型错误，`npm run build` 产出至 `svior/web/static/`，桌面（`1440×900`）与移动（`390×844`）双视口验收通过；
> - 支持离线全链路烟测、Windows `PyInstaller` 单文件打包（`dist/svior.exe`）与 Debian `systemd` 单机部署脚本。

---

## 核心架构

```mermaid
flowchart TB
    subgraph Client["客户端与接入层"]
        WebUI["React + TS 纯黑白桌面 WebUI\n分屏检视 / 命令面板 / SSE 流式"]
        QQ["可选 QQ 通道\nNapCat / OneBot 11"]
    end

    subgraph Control["服务、总线与权限治理"]
        API["FastAPI 服务\nREST + WebSocket /api/events"]
        Bus["EventBus\n事件先落库后分发 · 有界队列 · 跨分片脱敏"]
        Gov["Governance 治理引擎\n会话 > 用户 > 群聊 · 9 列规则矩阵 · Shell 强制审批"]
    end

    subgraph Runtime["多角色编排与高韧性运行时"]
        Graph["LangGraph StateGraph\n规划 → 执行 → 产物校验(SHA-256) → 验收 → 有限返工"]
        Ckpt["AsyncSqliteSaver + 阶段记录\n崩溃复用已完成阶段 · 中断转人工接管"]
        MW["Deep Agents + RuntimeMiddleware\n轮数/Token 预算预扣 · 摘要压缩 · finish_reason 判错 · 工具串行化"]
        LLM["LLMClient + CircuitBreaker\n半开探测熔断 · 配额异常备用模型降级"]
    end

    subgraph Store["SQLite 本地持久化"]
        DB[("svior.db\n任务 / 轨迹 / 审批 / 投递回执")]
        Mem["四层记忆 MemoryStore\n偏好 / 任务摘要 / 会话 / 语义\nSQLite FTS5 + 向量检索(降级词法)"]
    end

    WebUI <-->|HTTP / WS| API
    QQ <-->|OneBot WS| API
    API --> Gov
    API <--> Bus
    Gov --> Graph
    Graph <--> Ckpt
    Graph --> MW
    MW --> LLM
    MW <--> Mem
    Bus --> DB
    Ckpt --> DB
```

---

## 核心工程亮点与代码导航

| 模块 | 解决的工程问题 | 核心实现与源码入口 |
| --- | --- | --- |
| **高韧性 Agent 运行时** | 长链路工具循环失控、Token 爆表、响应截断被误判为成功 | 自研 `RuntimeMiddleware` 实现轮数/Token 预算预扣、上下文摘要压缩、`finish_reason` 截断判错与工具串行化（[`svior/runtime/middleware.py`](svior/runtime/middleware.py)、[`svior/runtime/engine.py`](svior/runtime/engine.py)） |
| **模型熔断与降级** | 上游模型接口抖动、429 配额耗尽导致整条任务雪崩 | 封装 `CircuitBreaker`（关闭/开启/半开探测）与配额异常自动切换备用模型（[`svior/runtime/llm.py`](svior/runtime/llm.py)） |
| **多角色编排与断点恢复** | 复杂任务中途崩溃重跑产生重复副作用、产物真伪难校验 | 基于 LangGraph `StateGraph` 编排「规划 → 执行 → 产物校验 → 验收 → 返工」，分角色配置模型并校验产物新鲜度与 SHA-256；结合 `AsyncSqliteSaver` 与持久阶段记录复用已完成阶段、中断转人工接管（[`svior/orchestration/graph.py`](svior/orchestration/graph.py)、[`svior/orchestration/artifacts.py`](svior/orchestration/artifacts.py)、[`svior/orchestration/orchestrator.py`](svior/orchestration/orchestrator.py)） |
| **四层分层记忆** | 记忆串话、向量服务不可用时检索整体瘫痪 | 偏好 / 任务摘要 / 会话 / 语义四层记忆，融合 SQLite FTS5 与向量检索（无凭据或异常时自动降级词法检索），按会话/身份作用域严格隔离（[`svior/memory.py`](svior/memory.py)、[`svior/context.py`](svior/context.py)） |
| **细粒度治理与安全审批** | 高危 Shell 执行失控、多通道权限越界、敏感凭据外泄 | 实现「会话 > 用户 > 群聊」优先级策略、9 列权限规则矩阵、Shell 子进程强制人工审批及 Auto 只读自动权限开关；事件总线与流式推送全局跨分片脱敏（[`svior/governance.py`](svior/governance.py)、[`svior/autoperm.py`](svior/autoperm.py)、[`svior/bus.py`](svior/bus.py)） |
| **实时工作台与可靠投递** | 慢消费者拖垮服务端、异步任务完成通知丢失 | 有界队列 WebSocket 实时推送任务流水线与审批卡片，事件先落库再分发，支持投递回执对账与失败重试（[`svior/web/server.py`](svior/web/server.py)、[`svior/storage.py`](svior/storage.py)） |

---

## 目录结构

```text
svior/
├─ svior/
│  ├─ runtime/        # Deep Agents 引擎、RuntimeMiddleware、LLM 熔断降级、工具与审批
│  ├─ orchestration/  # LangGraph StateGraph 多角色编排、SHA-256 产物校验、验收与 worktree
│  ├─ channels/       # 本地会话通道与可选 QQ（NapCat / OneBot 11）远程通道
│  ├─ web/            # FastAPI 路由、WebSocket 事件流与构建后的前端静态资源
│  ├─ memory.py       # 四层记忆存储与 FTS5 / 向量降级检索
│  ├─ governance.py   # 会话 > 用户 > 群聊权限规则矩阵与速率限制
│  ├─ bus.py          # 先落库后分发的有界队列 EventBus 与凭据脱敏
│  └─ storage.py      # SQLite 持久化（任务、轨迹、聊天、记忆、投递回执）
├─ webui/             # React + TypeScript + Vite 纯黑白桌面/移动端自适应工作台
├─ tests/             # 383+ pytest 单元测试、集成测试与离线全链路烟测
├─ deploy/            # Debian systemd 单机托管配置与运维脚本
├─ scripts/           # Windows 前端构建 + 全量测试 + PyInstaller 打包脚本
└─ docs/              # Phase 01–23 前后端设计方案与阶段验收记录
```

---

## 快速启动

```powershell
uv sync --all-extras
uv run svior
```

启动后自动打开浏览器进入 `http://127.0.0.1:8000`（可用 `--port` 换端口，`--no-browser` 不自动打开）。服务默认仅绑定本机回环地址，请勿直接暴露到公网。

- 第一次启动无需 API Key，可在「设置」页管理 OpenAI 兼容接口地址（不含 `/chat/completions`）、模型、API Key、记忆与权限策略；也支持通过 `SVIOR_API_KEY`、`ZHIPU_API_KEY`、`OPENAI_API_KEY` 环境变量注入。
- 源码运行数据默认写入 `data/`，单文件 `exe` 默认使用 `%LOCALAPPDATA%\svior`（`svior.json` 保存本地设置，`svior.db` 保存任务、轨迹、会话、记忆与投递回执）。日志、接口与流式输出均自动脱敏。

---

## 核心能力说明

- **持续身份与个性化上下文**：启动即分配持久 UUID 与人格设定；常驻偏好始终注入，显式说出的偏好/事实自动带出处沉淀为记忆并支持「忘记/更正」；QQ 私聊可显式绑定主人身份（群聊永不绑定，且绑定只共享记忆作用域、不提升工具权限）。
- **多模型角色与事件驱动编排**：规划 / 执行 / 验收可各自独立配置模型与端点；LangGraph 持久化工作流崩溃后按持久阶段记录恢复而非重放副作用；验收后产物保留，worktree 不再误删输出。
- **实时流式输出与桌面工作台**：本地 Web 会话通过 `EventBus.publish_ephemeral` + `/api/events` WebSocket 增量推送 SSE 流式响应（不污染 SQLite 事件日志），遇非流式网关自动回退；纯黑白原生桌面界面支持三段式布局、浅/深色切换、`Ctrl+K / ⌘K` 命令面板、右侧 `总览 / 任务 / 审计` 三标签检视栏及移动端响应式内联回流。
- **有界自主探索（默认关闭）**：开启章程后按间隔生成提案（问题/假设/实验/验收标准），经人工批准才执行；受每日任务数、Token 预留、只读规划与限时多重约束。
- **可观测与审计**：完整记录事件流、Token 用量、审批历史、Auto 决策审计，并支持 JSONL 导出。

---

## 开发、验证与构建

### 后端测试与诊断

```powershell
uv run pytest -q
uv run svior --diagnose
```

### 前端开发与构建（`webui/` → `svior/web/static/`）

```powershell
cd webui
npm ci
npm run check   # TypeScript 静态类型检查
npm run build   # Vite 生产构建至 svior/web/static/
npm run dev     # 本地热重载开发服务器（代理 /api 与 /health 至 127.0.0.1:8000）
```

### Windows 单文件打包与无头运行

```powershell
powershell -ExecutionPolicy Bypass -File scripts/build.ps1
```

构建脚本会依次完成前端构建、全量 `pytest` 与 PyInstaller 打包，产出 `dist/svior.exe`（同一数据目录仅允许单实例运行）。无头服务模式：

```powershell
uv run svior --headless --config path/to/svior.json
```

### Debian 单机部署

参见 [Debian 安装与维护手册](docs/deployment/debian.md)：提供单实例 `systemd` 托管、回环监听 + SSH 隧道访问、停机备份恢复与回滚脚本；提供 `GET /health/live` 与 `GET /health/ready` 探针（Debian 实机验收待完成）。

---

## 可选接入：QQ（NapCat / OneBot 11）

1. 在 NapCatQQ 的 OneBot 11 网络配置中启用 **正向 WebSocket 服务端**（例如 `127.0.0.1:3001` 并配置 Token）。
2. 在 Svior「设置」页启用 QQ，填入 `ws://127.0.0.1:3001`、Token 及允许响应的群号/私聊开关，保存并重启。
3. 群内仅响应 `@机器人` 或 `/svior ...`；QQ 默认仅开放工作区只读权限，创建后台任务（`/task`）与写工具需在治理规则中显式授权，Shell 子进程始终强制人工审批（管理员私聊使用 `/approve <id>` / `/deny <id>`）。

```json
{
  "governance": {
    "rules": [
      {"match": "default"},
      {
        "match": "user:<your_qq>",
        "allowed_tools": ["read", "glob", "grep", "write", "edit", "bash"],
        "approval_tools": ["bash"],
        "allow_task_spawn": true
      }
    ]
  }
}
```

---

## 阶段演进与验收文档

<details>
<summary>展开查看 Phase 01 – Phase 33 完整设计与验收记录</summary>

- [Phase 01 工程地基](docs/phases/phase-01-foundation.md)
- [Phase 02 模型与工具运行时](docs/backend/phase-02-runtime.md)
- [Phase 03 持久任务编排](docs/backend/phase-03-orchestration.md)
- [Phase 04 记忆与权限治理](docs/backend/phase-04-memory-governance.md)
- [Phase 05 NapCat QQ 通道](docs/backend/phase-05-napcat.md)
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
- [Phase 28 本机边缘节点（svior-node）、跨机 SHA-256 验真与离线 waiting_node 挂起续跑](docs/backend/phase-28-edge-node.md)
- [Phase 29 env_fingerprint 变更同步、抗历史锚定与报错限流（Context Guard）](docs/backend/phase-29-context-guard-anchoring.md)
- [Phase 30 前端架构重构、原生桌面侧边栏与主从式设置工作台](docs/front/phase-30-frontend-refactor-desktop-ux.md)
- [Phase 31 实时思考链与工具步骤胶囊、Context Window 调试侧边栏及实时缓存命中率](docs/front/phase-31-reasoning-stream-context-inspector.md)
- [Phase 32 SQLite WAL 写穿上下文日志、128K/100K Prefix-Preserving 压缩与桌面端单实例止血](docs/backend/phase-32-wal-compaction-128k-single-instance.md)
- [Phase 33 Tailscale 私网 HTTPS / WSS 免 Token 直连与桌面端保活修复](docs/deployment/phase-33-tailscale-https-wss.md)

</details>

## 当前范围说明

本项目已完成 Svior v2（Phase 24–32）全阶段演进：包含静态 `system` 前缀 KV-Cache 保护与模型自主记忆工具、`evals/` 行为评测基线、直通/验收双模式编排与三档权限体系、飞书官方长连接机器人与交互式卡片审批、`ToolRegistry` / `fnmatch` 命名空间治理与零依赖云端 MCP Client（含按需加载 Schema）、可选本机边缘节点 `svior-node`（反向 WebSocket 挂载、跨机 SHA-256 产物验真、顶号断连立即 fail-fast 与 `waiting_node` 离线挂起续跑）、基于 `env_fingerprint` 的事件驱动 `<system-reminder>` 抗历史锚定同步与 C.2 报错限流、rAF 隔离流式 Store 与主从式设置工作台重构、仅前端展示的实时思考链（分段纯思考计时）与工具步骤胶囊、右侧 Context Window 可视化调试器与顶栏实时 KV-Cache 命中率监测，以及基于 SQLite WAL 写穿缓存与 128K/100K Prefix-Preserving 摘要检查点的长上下文引擎。
