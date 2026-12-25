# Svior — 个人智能体中枢（Personal Agent Hub）

面向个人长期协作场景的轻量、高可靠 AI Agent 中枢。采用 **Python（FastAPI + 官方 OpenAI SDK 原生 ReAct 运行时 + SQLite WAL）+ React 19 / TypeScript / Vite** 架构，仅依赖 6 个核心 Python 包（零 LangChain / LangGraph 重框架负担），可配合独立桌面端通过 **Tailscale 私网 HTTPS/WSS** 直连个人电脑作为边缘节点。

核心聚焦：**KV-Cache 友好的长上下文与压缩引擎、`SOUL.md` 灵魂人格、四层作用域隔离记忆、三层解耦工具生态（内置 / DeepSeek 联网 / 云端 MCP / 本机边缘节点）、飞书官方长连接与跨端本地桥接、细粒度权限治理及轻量异步任务编排**。

> **当前工程基线**
> - **极简运行时栈**：Phase 40 移除 Deep Agents / LangChain 依赖，以官方 `openai` Python SDK（`AsyncOpenAI`）手写透明、顺序执行的 `ReActRunner`，核心依赖仅 `openai`、`fastapi`、`uvicorn`、`httpx`、`websockets`、`lark-oapi`。
> - **测试与诊断**：核心回归与安全套件 `uv run pytest -q`（**20 passed**，覆盖运行时、上下文隔离、Prefix-Preserving 压缩、凭据脱敏、边缘节点断连恢复、DeepSeek 联网超时容错及飞书跨端本地桥接）；离线诊断 `uv run svior --diagnose` 与全链路烟测 `uv run svior --framework-smoke` 均通过；支持行为评测基线（`scripts/run_eval.py --mode mock|live`）。
> - **前端工作台**：`webui/`（React 19 + TypeScript + Vite）纯黑白桌面/移动端自适应界面（浅/深双色），`npm run check` 零类型错误，构建产物直出 `svior/web/static/`；叠加 GZip 与 `/assets/*` 长期缓存后，冷启动传输量下降 **72.4%**、二次启动下降 **91.3%**。

---

## 核心能力一览

- **原生 OpenAI SDK ReAct 运行时与 KV-Cache 保护**
  - 紧凑分层 XML System Prompt（`<identity>` / `<soul>` / `<instructions>` / `<tools>` / `<user_context>`），静态前缀逐字节稳定；易变运行态（节点上下线等）通过 `env_fingerprint` 检测并仅在变更时以 `<system-reminder>` 附着于最新用户消息尾部，防止历史拒绝锚定且不破坏前缀缓存。
  - SQLite WAL 写穿 `context_entries` 上下文日志、128K/100K 原子块 **Prefix-Preserving** 自动压缩（永不拆散 `assistant(tool_calls)` 与对应 `tool` 消息）、同轮 `reasoning_content` 续传与跨轮自动剥离，以及 `CircuitBreaker` 熔断与备用模型降级梯队。
- **`SOUL.md` 灵魂人格引擎**
  - 支持在 `<data_dir>/SOUL.md` 与 WebUI「设置 → 身份与灵魂」中热编辑助手名称与人格设定（日常自然陪伴、写代码排障自动切换严谨工程模式），启动加载后驻留内存（零磁盘 I/O）并自动执行防提示词注入清洗。
- **四层记忆与统一多端对话中枢**
  - `MemoryStore` 管理「常驻偏好 / 任务摘要 / 会话 / 语义事实」四层记忆，基于 SQLite FTS5 + 可选向量检索降级，模型自主按需调用 `memory_search` / `memory_save` / `memory_revoke`。
  - `ConversationService` 统一管理 Web/桌面端与飞书会话：长期个人记忆跨端共享，会话历史与 Context Window 调试快照按 session 严格隔离；飞书支持 `/new`・`/now` 多会话指令与桌面端双向服务端实时推送同步。
- **三层解耦工具生态与本机边缘节点**
  - `ToolRegistry` 统一编排云端内置工具（工作区文件/Shell、记忆、后台任务）、**DeepSeek 官方联网工具**（当 `llm.base_url` 指向 `*.deepseek.com` 时自动启用 `web_search` / `web_fetch`，内置 SSRF 拦截、注入净化与短摘要预算控制）、云端 **MCP 池**（Streamable HTTP / stdio，超阈值自动按需懒加载）与本机边缘节点工具（`node:*`）。
  - `NodeRegistry` 提供 `/api/nodes/ws` 反向 WSS 网关：支持 Tailscale Serve 零 Token 鉴权、跨机产物 SHA-256 验真、顶号立即 fail-fast、以及 8 秒瞬断重连宽限与同 `action_id` 幂等重试。
- **飞书官方长连接与跨端本地桥接（Phase 41）**
  - 飞书自建应用官方长连接，内置入站防抖合批、交互式审批卡片与安静模式结果投递。
  - 独立 `LocalBridgeService` 打通「手机飞书 ↔ 个人电脑本机工具链」：支持 `/gem`（EgoLite Gemini 网页版对话与 60s 看门狗截图）、`/shot`（独立图片回传）、`/agy`（白名单工作区编码与命令执行、高危/越界操作飞书审批续跑）、`/quota`（额度查询）、`/cancel` 与引用回复无前缀续聊，全程与 Svior 主对话上下文及 KV-Cache 完全隔离。
- **轻量异步编排与细粒度权限治理**
  - 单执行器 `Orchestrator` 支持 SQLite owner/generation 租约栅栏、可选 detached Git Worktree 隔离、崩溃后人工 `takeover`、以及边缘节点离线 `waiting_node` 挂起与上线自动续跑。
  - `ask / auto / full_auto` 三档权限模式 + `fnmatch` 命名空间规则矩阵 + 全链路跨分片凭据脱敏（覆盖 REST、WebSocket、流式分片、日志与外部工具输出）。

---

## 核心架构

```mermaid
flowchart TB
    subgraph Client["客户端与接入层"]
        WebUI["React 19 + TS WebUI\n思考链流式 · 上下文调试器 · SWR 缓存"]
        Desktop["配套桌面端 / 边缘节点\nTailscale HTTPS/WSS 直连 · 本机工具与工作区"]
        Feishu["飞书自建应用通道\n官方长连接 · 防抖合批 · 交互审批卡片"]
    end

    subgraph Control["服务、对话、桥接与权限治理"]
        API["FastAPI 服务\nREST + GZip + /api/events + /api/nodes/ws"]
        Router["ChatRouter & ConversationService\n多端统一会话 · 双向推送 · 飞书防抖"]
        Bridge["LocalBridgeService\n/gem · /agy · /shot · /quota（主上下文隔离）"]
        Settings["SettingsService & Secrets\n配置热重载 · 统一跨分片脱敏"]
        Bus["EventBus\n先落库后分发 · 瞬时流式通道"]
        Gov["Governance 治理引擎\nask / auto / full_auto · 命名空间规则矩阵"]
    end

    subgraph Runtime["原生 OpenAI SDK 运行时与轻量编排"]
        Loop["ReActRunner (runtime/loop.py)\n顺序执行 · 同轮思考续传 · 128K/100K 原子压缩"]
        Prompts["prompts.py + SOUL.md + context_guard.py\n静态 XML 前缀 · env_fingerprint 变更提醒"]
        Tools["ToolRegistry\nCloud / Memory / Task / DeepSeek Web / MCP(按需) / Edge Node"]
        Orch["单执行器 Orchestrator\nSQLite 租约栅栏 · Git Worktree · waiting_node 唤醒"]
        LLM["LLMClient + CircuitBreaker\nAsyncOpenAI · 熔断降级 · KV-Cache 统计"]
    end

    subgraph Store["SQLite WAL 持久化 (svior/storage/)"]
        DB[("svior.db\ncontext_entries / web_sessions / tasks / runs / events")]
        Mem["四层记忆 MemoryStore\n偏好 / 任务摘要 / 会话 / 语义\nSQLite FTS5 + 可选向量检索"]
    end

    WebUI <-->|HTTPS / WSS| API
    Desktop <-->|Tailscale Serve WSS| API
    Feishu <-->|官方长连接 WS| Router
    API --> Router
    API --> Settings
    Router --> Bridge
    Bridge <-->|/api/nodes/ws| Desktop
    Router --> Gov
    Router <--> Bus
    Gov --> Loop
    Gov --> Orch
    Orch --> Loop
    Loop --> Prompts
    Loop --> Tools
    Loop --> LLM
    Loop <--> Mem
    Bus --> DB
```

---

## 核心模块与源码导航

| 模块 | 解决的工程问题 | 核心实现与源码入口 |
| --- | --- | --- |
| **原生 ReAct 循环与可观测** | 重框架黑盒与升级风险、思考过程泄漏进历史、上下文难排查 | 官方 `AsyncOpenAI` 驱动顺序 `ReActRunner`、同轮 `reasoning_content` 续传与跨轮剥离、共享池去重压缩的 Context Window 调试快照与前端 SWR 缓存（[`svior/runtime/loop.py`](svior/runtime/loop.py)、[`svior/runtime/llm.py`](svior/runtime/llm.py)、[`svior/context_debug.py`](svior/context_debug.py)） |
| **长上下文、SOUL 与 KV-Cache 保护** | 滑窗截断破坏缓存命中、长对话溢出、历史拒绝锚定误判离线 | SQLite WAL 写穿 `context_entries` 日志 + 128K/100K Prefix-Preserving 压缩 + `SOUL.md` 内存缓存 + `env_fingerprint` 事件驱动 `<system-reminder>`（[`svior/context.py`](svior/context.py)、[`svior/soul.py`](svior/soul.py)、[`svior/context_guard.py`](svior/context_guard.py)、[`svior/runtime/prompts.py`](svior/runtime/prompts.py)） |
| **统一工具层、联网与边缘节点** | 多源 Schema 撑爆上下文、外部超时击穿主循环、跨机访问安全 | `ToolRegistry` 统一管理内置 / DeepSeek `web_search`・`web_fetch` / MCP 按需加载 / `node:*`；`NodeRegistry` 支持 Tailscale Serve 零 Token 鉴权、顶号 fail-fast 与 8 秒瞬断幂等重发（[`svior/runtime/registry.py`](svior/runtime/registry.py)、[`svior/runtime/web_tools.py`](svior/runtime/web_tools.py)、[`svior/runtime/mcp_client.py`](svior/runtime/mcp_client.py)、[`svior/nodes.py`](svior/nodes.py)） |
| **统一多端会话与飞书本地桥接** | 飞书与桌面端上下文串台、移动端直连本机编码/浏览器工具 | `ConversationService` 隔离多端上下文并支持双向推送同步；`LocalBridgeService` 实现 `/gem`・`/agy`・`/shot`・`/quota`・`/cancel`、流式刷卡、引用续聊与审批续跑（[`svior/conversations.py`](svior/conversations.py)、[`svior/local_bridge.py`](svior/local_bridge.py)、[`svior/channels/feishu.py`](svior/channels/feishu.py)） |
| **轻量异步编排与权限脱敏** | 后台任务冲突、误改主工作区、高危命令失控、凭据泄漏 | 单执行器 `Orchestrator`（租约栅栏 / Git Worktree / `waiting_node` 续跑）；三档权限模式与命名空间矩阵；全链路跨分片凭据脱敏（[`svior/orchestration/orchestrator.py`](svior/orchestration/orchestrator.py)、[`svior/governance.py`](svior/governance.py)、[`svior/secrets.py`](svior/secrets.py)） |
| **分层存储与服务解耦** | 单文件膨胀难维护、配置热重载与消息投递耦合 | `svior/storage/` 按领域拆分为 5 个 WAL 存储子模块；`app.py` 拆分为 `settings_service.py`、`chat_router.py` 与 `conversations.py` |

---

## 目录结构

```text
svior/
├─ svior/
│  ├─ storage/             # SQLite WAL 分层存储（base / sessions / tasks / memory / context_log）
│  ├─ runtime/             # 原生 OpenAI SDK 运行时（engine / loop / llm / prompts / registry /
│  │                       #   tools / memory_tools / task_tools / web_tools / mcp_client / approvals）
│  ├─ orchestration/       # 单执行器异步编排器（orchestrator.py）与 Git Worktree 隔离（worktree.py）
│  ├─ channels/            # 本地通道（local.py）与飞书官方长连接通道（feishu.py）
│  ├─ web/                 # FastAPI 路由、GZip/缓存中间件、WebSocket 事件流与前端静态产物
│  ├─ app.py               # 应用装配与对外门面
│  ├─ conversations.py     # 统一多端会话服务、飞书 /new・/now 与双端实时推送同步
│  ├─ local_bridge.py      # 飞书跨端本地桥接（/gem / /agy / /shot / /quota / /cancel）
│  ├─ chat_router.py       # 入站路由、飞书防抖、审批卡片与任务结果投递对账
│  ├─ settings_service.py  # 配置校验、凭据脱敏轮换与运行时热重载
│  ├─ soul.py              # SOUL.md 人格文件存储、默认模板与防注入净化
│  ├─ secrets.py           # 统一凭据收集与跨分片通用脱敏
│  ├─ context.py           # 持续身份、WAL 上下文日志与 Prefix-Preserving 压缩
│  ├─ context_debug.py     # Context Window 调试快照（共享池哈希去重 + 内存回填）
│  ├─ context_guard.py     # env_fingerprint 变更提醒与连续错误限流
│  ├─ nodes.py             # 边缘节点反向 WSS 网关（Tailscale 零 Token / 瞬断宽限重试）
│  ├─ memory.py            # 四层记忆存储与 FTS5 / 向量降级检索
│  ├─ governance.py        # 三档权限模式、命名空间规则矩阵与速率限制
│  ├─ autoperm.py          # L0 自动只读权限判定策略
│  └─ bus.py               # 先落库后分发的有界队列 EventBus 与瞬时流式通道
├─ webui/                  # React 19 + TypeScript + Vite 纯黑白桌面/移动端自适应工作台
├─ evals/                  # 离线 Mock / 实模行为评测基线（cases.jsonl / runner.py）
├─ tests/                  # 20 项核心回归与安全测试套件
├─ scripts/                # 构建、备份恢复、评测运行与离线烟测脚本
├─ deploy/                 # Debian systemd 单机托管配置模板
└─ docs/                   # Phase 24–41 架构设计、性能优化、评测报告、部署与 Bug 排查记录
```

---

## 快速启动

### 环境要求

- **Python 3.11+** 与 **[uv](https://docs.astral.sh/uv/)**（后端运行与开发）
- **Node.js 20+** 与 `npm`（仅在修改 `webui/` 前端代码时需要）

### 本地运行

```bash
uv sync --all-extras
uv run svior
```

启动后默认监听 `http://127.0.0.1:8000` 并自动打开浏览器（支持 `--port <PORT>`、`--no-browser`、`--headless`、`--config <PATH>`）。

> **安全边界**：Svior 默认仅绑定本机回环地址且无公网登录鉴权，**请勿直接暴露至公网**。远程访问推荐使用 **Tailscale Serve**（`tailscale serve --bg http://127.0.0.1:8000`）提供私网 HTTPS/WSS 加密直连，或通过 SSH 端口转发访问。

### 配置与凭据

- 首次启动无需预先准备 API Key，可直接打开 WebUI「设置」页配置 OpenAI 兼容端点（不含 `/chat/completions`）、模型、上下文窗口、`SOUL.md` 人格、飞书、MCP 与边缘节点。
- 当 `llm.base_url` 指向 `*.deepseek.com` 时，自动复用同一 API Key 启用内置 `web_search` 与 `web_fetch` 联网工具。
- 支持通过环境变量注入凭据：`SVIOR_API_KEY`、`DEEPSEEK_API_KEY`、`ZHIPU_API_KEY`、`OPENAI_API_KEY`、`SVIOR_EMBED_API_KEY`、`SVIOR_FEISHU_APP_SECRET`、`SVIOR_NODE_TOKEN`。
- 运行数据默认写入 `data/`（`svior.json` 保存配置，`SOUL.md` 保存人格，`svior.db` 保存会话、上下文日志、任务、记忆与事件）；该目录已被 `.gitignore` 忽略，切勿提交到版本库。

---

## 开发、验证与部署

### 后端测试、诊断与行为评测

```bash
# 核心回归与安全测试（20 项，全程临时目录隔离，不触碰 data/）
uv run pytest -q

# 离线安装与存储自检
uv run svior --diagnose

# 离线全链路烟测（Mock LLM + 任务编排 + 产物校验 + 投递回执）
uv run svior --framework-smoke

# 行为评测基线（离线 mock / 真实模型 live）
uv run python scripts/run_eval.py --mode mock
uv run python scripts/run_eval.py --mode live --config data/svior.json --save
```

### 前端开发与构建（`webui/` → `svior/web/static/`）

```bash
cd webui
npm ci
npm run check   # TypeScript 静态类型检查
npm run build   # Vite 生产构建至 svior/web/static/
npm run dev     # 本地热重载开发服务器（代理 /api 与 /health 至 127.0.0.1:8000）
```

### Linux 单机部署与 Tailscale 私网直连

参见 [Debian 单机部署与维护手册](docs/deployment/debian.md) 与 [Phase 33 Tailscale 私网 HTTPS/WSS 直连](docs/deployment/phase-33-tailscale-https-wss.md)：支持 `systemd` 单实例托管、`tailscale serve --bg http://127.0.0.1:8000` 免 Token 私网直连、停机备份校验（`scripts/backup.py`）以及 `GET /health/live` / `GET /health/ready` 探针。

---

## 阶段演进与技术文档

<details>
<summary>展开查看架构演进文档（Phase 24 – Phase 41）与专题沉淀</summary>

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
- [Phase 38 接入 DeepSeek 官方联网搜索与网页抓取工具（web_search / web_fetch）](docs/backend/phase-38-deepseek-web-tools.md)
- [Phase 39 服务端冗余清理、隐患加固与热点函数拆解](docs/backend/phase-39-backend-cleanup-and-hardening.md)
- [Phase 40 移除 Deep Agents / LangChain，切换为官方 OpenAI SDK 原生 ReAct 循环](docs/backend/phase-40-native-openai-react-loop.md)
- [Phase 41 飞书跨端本地桥接：EgoLite Gemini 对话与 AGY CLI 工作区控制](docs/backend/phase-41-feishu-local-bridges.md)
- [重点 Bug 与排查记录](docs/bugs/README.md)（含 [BUG-08 `web_fetch` 读超时排查实录](docs/bugs/bug-08-web-fetch-read-timeout.md)）
- [性能优化报告：上下文窗口切换与首屏冷启动](docs/performance/context-debug-and-startup-optimization.md)
- [评测报告：System Prompt vs Tool Schema 消融实验](docs/evals/phase-37-prompt-vs-schema-ablation.md)

</details>
