# Phase 20 — 纯黑白无彩色原生桌面重构与实时流式输出

## 目标与架构决策

本阶段对 `webui/` 进行了从零重构（替代原有的单文件原生 TypeScript + `esbuild` 实现），并打通了后端到前端的实时流式输出链路：

1. **视觉与空间架构（方向 3 · 纯黑白无彩色原生桌面）**
   - 取消旧版「固定宽侧栏 + 彩色强调色」的模板布局，重构为三段式桌面工作台：
     - **48px 极窄图标导轨**（`IconRail`）：会话、全部任务与审批（带待审角标）、记忆、身份与上下文、自主探索、工具与权限、设置、服务状态灯。
     - **可折叠会话列表栏**（`SessionListPanel`）：桌面端可随时收起/展开，移动端自动切换为抽屉层，支持新建会话、未读红点/圆点、处理中/待审批状态标签、重命名与分页加载。
     - **顶部控制栏 + 可切换专注/分屏工作区**（`TopBar` + `ConversationWorkspace` + `SplitInspector`）：支持在「专注单栏」与「左右分屏（左对话流，右独立任务与审批检视栏）」之间即时切换；顶栏实时显示当前模型、`Auto` 状态，并支持浅色 / 深色 / 跟随系统手动切换。
   - **纯黑白灰 Design Tokens**（`webui/src/styles/tokens.css`）：去掉花哨品牌色与渐变，主操作采用高对比黑白反转（浅色黑底白字、深色白底黑字），仅在状态指示保留极克制的语义色；严格遵循 `prefers-reduced-motion` 与 GPU 合成动画约束（仅使用 `opacity` / `transform`）。

2. **高可读性前端工程结构（React 19 + TypeScript + Vite）**
   - 按单一职责拆分目录，避免逻辑耦合与嵌套三元：
     - `webui/src/types/api.ts`：前后端 REST/WS 强类型契约。
     - `webui/src/api/`：`client.ts`（统一错误处理）、`endpoints.ts`（类型化接口）、`events.ts`（带自动重连的 WebSocket 客户端）。
     - `webui/src/utils/`：`format.ts`、`storage.ts`、`sessionMatching.ts`。
     - `webui/src/state/`：`useTheme.ts`、`useRouter.ts`、`useSessionWorkspace.ts`（含会话缓存、草稿持久化、失败重试与流式文本缓冲）。
     - `webui/src/components/`：`Icons.tsx`（纯线条 SVG）、`Badge.tsx`、`MarkdownView.tsx`（基于 `marked.lexer` 的安全节点渲染，无 `dangerouslySetInnerHTML`，支持代码块复制）、`RenameDialog.tsx`、`Toast.tsx`。
     - `webui/src/features/`：`shell/`、`sessions/`、`workspace/`、`secondary/`（完整保留全部任务与审批、记忆、设置、身份与上下文、自主探索、工具与权限六大管理页）。
   - 构建链路保持兼容：`webui/vite.config.ts` 直接将生产产物输出至 `svior/web/static/`，`npm run check`、`npm run build` 以及 `scripts/build.ps1` / `svior.spec` 均可无缝衔接。

3. **端到端实时流式输出（Backend → EventBus → WebSocket → UI）**
   - `svior/types.py`：新增 `EventKind.llm_delta` 事件类型。
   - `svior/bus.py`：新增 `EventBus.publish_ephemeral(event)`，流式 token 仅推送给在线订阅者（如 `/api/events` WebSocket），**不写入 SQLite 事件日志、不挤占历史环形缓冲**。
   - `svior/runtime/llm.py`：升级 `SviorChatOpenAI._astream`，对接 OpenAI 兼容 SSE（`text/event-stream`）实时推送 chunk；若上游代理或测试桩返回非流式 `application/json`，自动优雅回退为单 chunk 完成解析，100% 兼容原有测试与非流式网关。
   - `svior/runtime/middleware.py` & `svior/runtime/engine.py`：新增 `StreamDeltaCallback`，在 `stream_output=True` 时实时脱敏（含跨分片密钥脱敏）并发布 `llm_delta` 事件，多轮工具调用切换时通过 `reset: true` 干净切换输出。
   - `svior/app.py`：本地 Web 会话对话自动开启 `stream_output=True`，并携带 `request_id` 与 `web_session_id` 实现多会话并发隔离。
   - 前端在收到 `llm_delta` 时即时渲染带轻微闪烁光标的流式 Markdown，待最终落库消息同步后无缝衔接、零重复消息。

## 验证记录

- **后端单元测试**：新增 `tests/test_streaming.py`（覆盖 SSE 增量流式推送、不污染 SQLite 日志、跨 chunk 密钥脱敏、非流式 JSON 回退）；全量回归 `uv run pytest -q` 通过 **383 passed, 9 skipped**。
- **前端类型与构建**：`npm run check`（`tsc --noEmit`）零报错；`npm run build`（Vite）904ms–1.2s 内完成输出至 `svior/web/static/`（JS ~106 kB gzip，CSS ~5 kB gzip）。
- **实机浏览器验收（真实本地 Magpie `codex/gpt-6.2-sol`）**：
  - 使用独立临时数据目录启动 `uv run svior --no-browser --port 8018`，在 `1440×900` 桌面视口实机验收：
  - 首轮验收捕获并修复了 `App.tsx` 中 `useEffect` 回调依赖不稳定导致的请求风暴、发送后输入框未即时清空以及 Toast 遮挡右下角发送按钮三个问题。
  - 二次复验确认：零控制台/页面异常、零网络失败、状态灯稳定「已连接」、点击「+ 新对话」并发送消息后输入框即时清空、本地 Magpie `codex/gpt-6.2-sol` 回复实时流式渲染且无重复消息、浅色/深色主题与分屏/专注模式以及全部次级管理页均正常。

## 后续阶段规划

- **Phase 21**：任务编排流水线与审批检视深化（分阶段进度条、结构化产物与验收证据视图、全局任务筛选）。
- **Phase 22**：原生桌面偏好设置体验升级、权限规则矩阵与全局命令面板（`⌘K` / `Ctrl+K` 快速切换会话与页面）。
- **Phase 23**：移动端交互打磨、性能 Profiling 复核与完整可执行包构建验收。
