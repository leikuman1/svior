# Phase 31 — 实时思考链与工具步骤胶囊、Context Window 调试侧边栏及实时缓存命中率

## 1. 背景与目标

在完成 Phase 30 的 rAF 隔离流式 Store 与三段式桌面架构重构后，生产实测（DeepSeek `deepseek-flash`）定位到一个关键体感问题：模型在首字到达后的前 0.8s 内高速输出 200+ 个 `reasoning_content` 分片，随后在 ~0.1s 内突发吐出正文 `content`。由于旧版后端未透传 `reasoning_content`，前端会呈现数秒空白后“一大段瞬间弹出”的假卡顿现象；同时调试上下文构成、`<system-reminder>` 注入效果与 KV-Cache 命中率也缺乏直观的可视化工具。

本阶段完成三项高杠杆体验与可观测能力：
1. **流式思考链与工具步骤胶囊**：实时透传模型思考过程与工具调用步骤（状态 + 耗时），**思考链仅推送到前端展示，严禁写入模型对话历史或回传给大模型**；
2. **侧边栏 Context Window 调试面板**：在右侧分屏检视栏新增「上下文」主标签，可视化真实发给模型的 `System Prompt`、绑定工具、消息窗口序列（高亮模型专享 `<system-reminder>` 块）、Token 构成堆叠条与前缀变更诊断；
3. **顶栏实时缓存命中率胶囊**：独立订阅外部 Store，每次 `llm_result` 到达即刻刷新命中率，点击直达上下文调试面板。

---

## 2. 核心设计实现

### 2.1 后端思考链零回传透传与上下文快照（`svior/`）
- **`svior/runtime/llm.py`（`SviorChatOpenAI._astream`）**：提取 OpenAI/DeepSeek 兼容流式块中的 `delta.reasoning_content`（兼容 `delta.reasoning`），挂载至 `ChatGenerationChunk.generation_info["reasoning_content"]`（不拼入 `AIMessage.content`），天然确保 LangGraph/LangChain 历史状态与 SQLite `context:history:<scope>` 永不包含推理正文。
- **`svior/runtime/engine.py`（`StreamDeltaCallback`）**：在 `on_llm_new_token` 中读取 `chunk.generation_info["reasoning_content"]`，通过 `EventBus.publish_ephemeral`（经凭据脱敏）按 `channel: "reasoning"` 与 `channel: "content"` 分路推送 `llm_delta`，零写入 SQLite 事件日志。
- **`svior/context_debug.py`（`ContextDebugStore` & `build_context_debug_snapshot`）**：
  - 按会话维护有界内存环形缓冲（最近多步 LLM 调用）与 SQLite KV 持久化最新快照（`debug:context:<scope>`），支持页面刷新后保留最新诊断态；
  - 每次 `RuntimeMiddleware.model_call` 记录脱敏后的 `System Prompt`、绑定工具清单、消息序列（自动识别并拆分 `<system-reminder>` 块）、Token 分项估算（`System / Tools / History / User / Reminder / Tool Msg`）、`env_fingerprint / system_hash / tools_hash` 与前缀变化诊断（`first_turn` / `prefix_stable` / `system_changed` / `tools_changed` / `history_trimmed`）；
  - 累计会话级 `cache_stats`（`calls` / `prompt_tokens` / `cached_tokens` / `cache_hit_ratio` / `recent_ratios`）并随 `llm_result` 实时广播。
- **`svior/runtime/middleware.py`**：`awrap_tool_call` 在 `tool_call` / `tool_result` 事件附带 `display_name`、`duration_ms`、`request_id`、`web_session_id`（事件总线不暴露原始入参或大段输出）。
- **`svior/app.py` & `svior/web/server.py`**：暴露 `GET /api/sessions/{session_id}/context-debug` 只读接口（复用 `_wire_body` 凭据脱敏）。

### 2.2 前端零重渲染流式渲染、工具胶囊与上下文调试器（`webui/src/`）
- **高频流隔离 Store（`state/streamStore.ts` & `state/cacheMetricsStore.ts`）**：
  - `streamStore` 扩展支持 `reasoning`、`reasoningMs`、`tools`（`running` / `ok` / `error` + `duration_ms`），以 `requestAnimationFrame`（上限 60 FPS）合并批量通知，仅叶子组件 `LiveStreamBubble` 订阅；回合结束后保留内存态 `completedTraces[requestId]` 供 `MessageItem` 展示已折叠的思考与工具轨迹（刷新后自然释放，不污染持久历史）。
  - `cacheMetricsStore` 独立存储每会话实时缓存指标，由 `useEventSync.ts` 在收到 `llm_result` 时即时更新，避免触发主会话列表或消息区重渲染。
- **工具步骤胶囊与折叠思考链（`features/workspace/TurnTraceBar.tsx`）**：纯黑白原生风格；思考进行中自动展开纯文本流，正文首字到达后自动折叠为 `思考过程 · Xms`，点击可随时展开回看；每个工具调用以紧凑状态胶囊呈现执行中/完成与耗时。
- **顶栏缓存胶囊（`components/CacheHitPill.tsx` + `features/shell/TopBar.tsx`）**：实时显示 `Cache XX%` 及三档语义圆点（>=70% 绿 / >=30% 琥珀 / <30% 灰），宽屏点击直达右侧「上下文」标签，窄屏点击弹出清晰提示。
- **侧边栏 Context Window 面板（`features/workspace/ContextWindowPanel.tsx` + `SplitInspector.tsx`）**：将右侧分屏升级为 `上下文 | 总览 | 任务 | 审计` 四标签，集中呈现：
  - 3 列 KV-Cache 诊断 KPI（本轮命中 / 会话累计 / 窗口占比）+ 前缀诊断徽标 + 近期命中率柱状趋势图 + `env / sys / tools` 指纹摘要；
  - 多步调用切换胶囊（如 `最新 · 92%` / `-1 · 92%`），逐次对比单回合内工具循环前后的上下文变化；
  - Token 构成堆叠条与分项图例；
  - 可折叠 `System Prompt`（支持一键复制）、按命名空间分组的已绑定工具清单、以及带 `<system-reminder>`（仅模型可见）高亮标识的真实发送消息序列。

---

## 3. 验证记录

- **后端单元测试与全量回归**：
  - 新增 [`tests/test_phase31_stream_and_context_debug.py`](../../tests/test_phase31_stream_and_context_debug.py) 覆盖 `reasoning_content` 瞬态流推送且零写入模型历史、工具步骤事件字段与时长记录、`ContextDebugStore` 前缀稳定性与工具变化诊断、凭据脱敏与 `GET /api/sessions/{id}/context-debug` 接口；
  - `uv run pytest -q` 全量回归：**`374 passed, 9 skipped`**（零失败、零挂起）。
- **前端类型检查与构建**：
  - `cd webui && npm run check && npm run build`：`tsc --noEmit` 零错误，生产产物输出至 `svior/web/static/`（`37.53 kB` CSS / `395.58 kB` JS）。
- **真实浏览器全链路验收**（隔离临时实例 `127.0.0.1:18766` + 本地模拟 OpenAI SSE 流式服务，含 `reasoning_content` + `memory_search` 工具调用 + Phase 29 `<system-reminder>` 注入）：
  - **桌面 `1440×900`（浅色 & 深色）**：`TurnTraceBar` 工具胶囊（`memory_search 1ms`）与可展开思考链、顶栏 `Cache 92%` 胶囊点击联动、右侧「上下文」KPI（`1.3k/1.5k` / `2次·省2.4k` / `8k/48k` 零截断）、趋势柱图、多步切换（`最新` / `-1`）、Token 堆叠条、`<system-reminder>` 视觉高亮及零密钥泄漏（`sk-qa-dummy-secret-9999` 确认未出现在 DOM/源码）全部通过，横向零溢出。
  - **移动 `390×844`（深色）**：顶栏、消息与思考链/工具胶囊排版紧凑无裁切、横向零溢出，点击顶栏 `Cache` 胶囊正确弹出窄屏提示 Toast。
  - **控制台与网络**：JS Console 错误 `0`，失败网络请求 `0`（HTTP >= 400 为 `0`）。
