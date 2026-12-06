# Phase 37：统一对话模块、飞书多会话与双端推送同步及首屏启动加速

## 1. 背景与目标

基于 Phase 36 线上真实模型（`deepseek-flash`）的 System Prompt vs Tool Schema A/B/C 实测结论与实际使用痛点，本阶段集中落地 4 项核心改进：

1. **Prompt & SOUL 收敛**：维持实测表现最优、总 Token 最低的精简 `<tools>` System Prompt 策略，同时补齐 `spawn_task` Tool Schema 的 inline/background 边界说明；将 `SOUL.md` 预设精简为仅 1 个默认模板（支持用户自由编辑与一键恢复默认）。
2. **统一对话模块 `ConversationService`（根治飞书上下文串台）**：将「对话会话」抽离为独立领域服务 `svior/conversations.py`，Web/桌面端与飞书作为通道适配器接入同一套 `web_sessions` 体系——个人长期记忆跨端共享（`personal_scope="local"`），会话上下文历史与 Context Window 调试快照按 session 严格隔离。
3. **飞书 `\new` / `\now` 命令与双端服务端实时推送**：飞书支持正反斜杠（`\new`、`/new`、`\now`、`/now`），不引入复杂编号切换；双端处于同一会话时由服务端主动推送同步（飞书 → 桌面经 `/api/events` WS 实时推送，桌面 → 飞书经飞书卡片主动推送，无轮询、无回环），并移除前端 WS 事件错挂兜底。
4. **首屏冷启动加速与 Bug 归档规范**：启用 HTTP GZip 与 Vite 静态资源长期缓存，瘦身 `/api/snapshot`，消除前端启动 3 步串行瀑布流；建立 `docs/bugs/README.md` 与 `AGENTS.md` 精简 Bug 记录规范。

## 2. 核心变更

- **统一会话与双端同步**
  - `svior/storage/base.py` & `svior/storage/sessions.py`：为 `web_sessions` 幂等迁移 `source` 字段（`'web' | 'feishu'`），新增 `record_session_message()` 写入统一消息时间线。
  - `svior/conversations.py`（新增）：封装统一会话 CRUD、`parse_feishu_command()`（同时支持 `\` 与 `/`）、飞书活跃会话指针持久化（`conversations:feishu_active_sessions`）、飞书入站/出站统一入库与 WS 广播，以及 `push_desktop_turn_to_feishu()` 桌面端 → 飞书主动推送。
  - `svior/chat_router.py` & `svior/app.py`：接入 `ConversationService`，保持飞书权限治理仍按 `policy_session` 判定（确保已绑定非管理员不发生提权），命令消息自动跳过防抖；飞书主账号对话实时推流至桌面端。
  - `webui/src/state/useEventSync.ts` & `webui/src/state/useSessionWorkspace.ts`：移除 `?? activeSessionRef.current` 兜底，防止无归属事件污染当前激活会话的流式缓冲与 Context Window；非当前会话事件仅刷新侧边栏会话列表。
  - `webui/src/features/shell/Sidebar.tsx`：为飞书来源会话显示克制的黑白 `飞书` 标签。
- **首屏启动加速**
  - `svior/web/server.py`：注册 `GZipMiddleware(minimum_size=1024)` 与静态缓存中间件（`/assets/*` 返回 `public, max-age=31536000, immutable`，`/` 返回 `no-cache`）。
  - `svior/app.py`：`/api/snapshot` 默认载入收紧为 60 条事件、20 条旧消息、50 条任务。
  - `webui/src/App.tsx`：访问 `#/` 时第 1 帧直接跳转 `localStorage` 记录的上次会话，使消息/请求/任务与 `/api/sessions` 并行拉取；若旧会话不存在则平滑回退到最新会话。
- **Prompt / SOUL 与规范**
  - `svior/runtime/task_tools.py`：补齐 `spawn_task` Schema 的 inline/background 边界说明。
  - `svior/soul.py` & `webui/src/features/settings/IdentityPanel.tsx`：精简为仅 1 个默认模板与「恢复默认模板」按钮。
  - `docs/bugs/README.md` & `AGENTS.md`：建立精简 Bug 记录归档与持续维护规范。
