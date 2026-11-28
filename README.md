# svior

个人智能体中枢，支持 Windows 本地运行，并提供 Debian 单机部署脚本（实机验收状态见部署文档）。采用 Python 后端（Deep Agents / LangGraph 运行时）+ FastAPI Web 服务 + React / TypeScript / Vite 纯黑白无彩色原生桌面前端；SQLite 本地持久化；QQ（NapCat / OneBot 11）是可选的远程操作与信息入口，不是主要功能。

## 启动

```powershell
uv sync --all-extras
uv run svior
```

启动后自动打开浏览器进入 `http://127.0.0.1:8000`（可用 `--port` 换端口，`--no-browser` 不自动打开）。服务只绑定本机回环地址，请勿直接暴露到公网。

第一次启动无需 API Key，可以在「设置」页管理连接、记忆和权限。实际对话与规划执行需要配置可用的模型接口。

在「设置」页填写 OpenAI 兼容接口地址（不含 `/chat/completions`）、模型和 API Key。保存后，新对话使用新配置，刷新页面也能看到已保存的值。QQ 连接和部分向量检索设置需要重启，设置页会标注「即时生效 / 需重启生效」并列出待重启字段。当前默认接口为智谱 GLM，也可使用本地 OpenAI 兼容网关或 `SVIOR_API_KEY`、`ZHIPU_API_KEY`、`OPENAI_API_KEY` 环境变量。

源码运行的数据默认写入当前目录 `data/`；exe 默认使用 `%LOCALAPPDATA%\svior`。其中 `svior.json` 保存本地设置，`svior.db` 保存任务、执行轨迹、聊天、记忆、投递回执。API Key / NapCat Token 如在设置输入，将保存在该本地 JSON 文件，请妥善管理。日志、接口与流式输出均自动脱敏，避免泄露凭据。

## 中枢能力

- **持续身份**：启动即分配持久 UUID 与人格设定，跨重启稳定；可在本地管理界面将 QQ 私聊显式绑定为主人身份（群聊永不绑定），绑定只共享记忆作用域，不提升工具权限。
- **个性化上下文**：对话按会话持久保存，后续请求自动恢复最近历史；常驻偏好始终注入，不依赖查询相似度；用户显式说出的偏好/事实会自动沉淀为记忆（带出处），支持"忘记/更正"指令。
- **语义记忆**：默认启用 OpenAI 兼容 embedding 接口（可配独立地址与 `SVIOR_EMBED_API_KEY`），无凭据时自动回退词法检索；向量维度稳定校验、超时与并发有界。
- **多模型角色**：规划 / 执行 / 验收各自可配模型与端点；会话/身份规则可覆盖模型、轮数、Token 预算与知识来源范围；截断或被过滤的模型输出按失败处理。
- **事件驱动编排**：基于 Deep Agents 与 LangGraph 真实框架执行——Deep Agents 承接模型→工具→模型循环与摘要压缩，LangGraph 表达规划→执行→验收→有限返工的持久化工作流；崩溃后按持久阶段记录恢复而非重放副作用；任务明细（三阶段流水线、计划、证据、产出物、用量）可实时查询；验收后产物保留，worktree 不再删除输出。
- **实时流式输出**：本地 Web 会话支持 OpenAI 兼容 SSE 流式生成，通过 `EventBus.publish_ephemeral` + `/api/events` WebSocket 实时增量推送至前端（含跨分片密钥脱敏且不污染 SQLite 事件日志），遇非流式网关自动平滑回退。
- **有界自主探索**：默认关闭。本地开启章程后按间隔生成提案（问题/假设/实验/验收标准），经人工批准才执行；每日任务数限制、Token 预留及请求预算限制，探索角色只读规划、受限工具、限时。
- **细粒度治理**：工具允许 / 拒绝 / 审批、群 / 用户 / 会话规则、速率限制、模型与知识范围策略；提供 9 列权限规则矩阵与 Auto 只读自动权限开关；QQ 审批只允许管理员私聊处理本会话请求，且不再被正在执行的同会话任务阻塞。
- **可靠投递**：任务完成通知持久化对账，发送失败自动重试；事件先落库再分发，订阅者溢出不再影响持久化与关停。
- **纯黑白原生桌面 Web 界面**：
  - 三段式桌面结构：48px 极窄图标导轨、可折叠且支持即时搜索的会话列表栏、顶部控制栏与可切换「专注单栏 / 左右分屏」工作区；支持浅色 / 深色 / 跟随系统手动切换。
  - 右侧分屏检视栏集成 `总览 / 任务 / 审计` 三标签页，内嵌 `01 规划 → 02 执行 → 03 验收` 三阶段任务流水线与待审批卡片；平板与移动端自动将任务与审批内联回流至时间线并提供移动会话抽屉。
  - 全局 `⌘K / Ctrl+K` 命令面板支持键盘快速切换会话、次级页面与桌面操作；全部任务与审批页提供统计条与状态/来源/关键词多维筛选；设置页采用分组标签、吸顶保存条与未保存更改提示。
- **观测**：事件记录、Token 用量、审批列表、Auto 决策审计、JSONL 导出。

## Debian 部署

参见 [Debian 安装与维护手册](docs/deployment/debian.md)：单实例 systemd 托管、回环监听与 SSH 隧道访问，包含 Linux 构建、双库/工作区停机备份恢复及更新回滚步骤。`GET /health/live` 检查存活，`GET /health/ready` 检查启动恢复完成及存储可查询；`--diagnose` 会初始化数据库，不作为运行中探针。

当前提供部署代码与验证工具，Debian/systemd 实机验收未完成；真实模型与 QQ 接入需另行验证。

## 接入 NapCat

1. 自行安装并登录 NapCatQQ，在 OneBot 11 网络配置中启用 **正向 WebSocket 服务端**。
2. 例如配置监听 `127.0.0.1:3001`，设置 Token。
3. 在 svior 的设置页启用 QQ，填写 `ws://127.0.0.1:3001` 和相同 Token。
4. 填写允许响应的 QQ 群号；空列表不会响应群消息。私聊可单独开关。
5. 保存并重启。连接状态在界面中显示。

群内仅响应 `@机器人` 或 `/svior ...`。私聊可直接发文字。`/task 目标` 创建后台任务，但 QQ 默认只有工作区只读工具权限，不能创建任务；需要在配置中添加明确授权规则。示例：

```json
{
  "governance": {
    "rules": [
      {"match": "default"},
      {
        "match": "user:你的QQ号",
        "allowed_tools": ["read", "glob", "grep", "write", "edit", "bash"],
        "approval_tools": ["bash"],
        "allow_task_spawn": true
      }
    ]
  }
}
```

`group:群号` 或 `session:qq:g:群号` 可配置群规则；优先级为会话 > 用户 > 群。授予群权限会让该群成员共同使用相应工作区，请按实际用途配置。记忆按群或私聊身份隔离，不自动继承本地私人记忆。

启动 shell 子进程始终需要人工批准。可在「工具与权限」开启 Auto，由内置只读工具处理本地工作区的 `pwd`、`ls` 和 `dir` 查询。QQ 的 `/approve 审批ID` 和 `/deny 审批ID` 仅供配置中的管理员在私聊处理本会话请求。shell 以服务进程权限运行，审批前请阅读命令内容。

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

### Windows 打包与无头运行

```powershell
powershell -ExecutionPolicy Bypass -File scripts/build.ps1
```

常规构建结果为 `dist/svior.exe`。构建脚本会先安装并构建 `webui/` 前端、运行全量 `pytest`，再由 PyInstaller 打包。这是未签名的本地应用，单文件模式会在首次启动解压依赖；同一个数据目录只允许一个实例运行，启动新版前请关闭使用该目录的旧版。

```powershell
uv run svior --headless --config path/to/svior.json
```

## 阶段记录

- [Phase 01 工程地基](docs/phases/phase-01-foundation.md)
- [Phase 02 模型与工具运行时](docs/backend/phase-02-runtime.md)
- [Phase 03 持久任务编排](docs/backend/phase-03-orchestration.md)
- [Phase 04 记忆与权限治理](docs/backend/phase-04-memory-governance.md)
- [Phase 05 NapCat QQ 通道](docs/backend/phase-05-napcat.md)
- [桌面实现记录](docs/front/phase-02-svior.md)
- [Phase 06 集成、验证与发行](docs/phases/phase-06-integration.md)
- [Phase 07 持续身份与上下文工程](docs/backend/phase-07-context-identity.md)
- [Phase 08 多角色运行时](docs/backend/phase-08-runtime-agents.md)
- [Phase 09 事件驱动编排](docs/backend/phase-09-event-orchestration.md)
- [Phase 10 有界自主探索](docs/backend/phase-10-exploration.md)
- [桌面中枢界面记录](docs/front/phase-03-personal-hub.md)
- [Phase 11 中枢集成验证](docs/phases/phase-11-hub-integration.md)
- [Phase 12 Deep Agents / LangGraph 框架重构](docs/phases/phase-12-framework-refactor.md)
- [Phase 13 Web 服务重构（去 PySide6）](docs/phases/phase-13-web-service.md)
- [Phase 14 持久消息队列（方案）](docs/backend/phase-14-msgqueue.md)
- [Phase 15 Agent Memory 重设计（方案）](docs/backend/phase-15-agent-memory.md)
- [Phase 16 SQLite 持久任务调度](docs/backend/phase-16-durabletask.md)
- [Phase 17 Debian 单机部署与运行维护（已实现，实机验收待完成）](docs/backend/phase-17-debian-deployment.md)
- [Phase 18 会话式工作区：合并对话与工作台（已实现，验收范围见文档）](docs/front/phase-18-conversation-workspace.md)
- [Phase 19 设置即时生效与 Auto 自动权限模式](docs/front/phase-19-settings-auto-mode.md)
- [Phase 20 纯黑白无彩色原生桌面重构与实时流式输出](docs/front/phase-20-monochrome-shell-streaming.md)
- [Phase 21 任务编排流水线与审批检视深化](docs/front/phase-21-task-pipeline-inspector.md)
- [Phase 22 命令面板、原生分组偏好与权限规则矩阵](docs/front/phase-22-command-palette-preferences.md)
- [Phase 23 移动端响应式打磨、无障碍与性能复核及最终验收](docs/front/phase-23-polish-responsive-release.md)

## 当前范围

这是可继续演进的本地实现。参考材料中的 Pi SDK、Herdr、mem0、Turso、外部邮箱身份、MCP 与原生 Computer Use、线上评测采集等完整能力尚未全部接入。上下文沉淀使用确定性规则抽取（不伪造模型语义学习）；探索执行依赖与任务相同的模型验收，不能替代项目专属的可执行验收。真实模型、embedding 与 QQ 的连通性取决于用户账户、服务与 NapCat 配置；测试使用模拟服务时会明确注明。
