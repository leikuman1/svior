# Phase 30 — 前端架构重构、原生桌面侧边栏与主从式设置工作台

## 1. 背景与目标

在进入“思考链实时流 + Context Window 调试侧边栏 + 实时缓存命中率”之前，前端已累积较重的结构债与交互割裂：

- 主界面 `webui/src/App.tsx` 膨胀至 961 行、`SettingsView.tsx` 1015 行、`layout.css` 1375 行，桌面外壳 `svior-desktop/src/App.tsx` 达 780 行；
- 左侧 48px `IconRail` 与 248px 会话栏形成四栏拥挤布局，且「身份与上下文」「权限模式」既占一级入口又在设置页重复出现；
- 高频流式 token（`llm_delta`）挂在顶层 React state 中，面对 200–300 tokens/s 的突发输出会触发整棵对话树重渲染；
- 主题切换因 `background-color` 120ms 过渡不同步造成深色切换瞬态白闪，且默认“跟随系统”首次点击无视觉变化。

本阶段在**零后端 API 破坏**的前提下完成前后端 UI 架构大扫除，为 Phase 31 流式思考与上下文可视化打好低耦合底座。

---

## 2. 核心改造内容

### 2.1 状态层与 rAF 隔离流式 Store（`svior/webui/src/state/`）
- **`streamStore.ts` + `LiveStreamBubble.tsx`**：将高频 `llm_delta` 从顶层 React state 彻底剥离为独立外部 Store，按 `requestAnimationFrame`（最高 60 FPS）批量合并刷入，仅由叶子组件 `LiveStreamBubble` 经 `useSyncExternalStore` 订阅，流式输出期间历史消息、侧边栏与检视栏保持 **0 次重渲染**；数据结构同步预留 `reasoning` / `reasoningDone` 字段，直接承接 Phase 31。
- **职责拆分**：将原 961 行 `App.tsx` 拆解为 `useAppBootstrap.ts`（快照/配置/全局任务/操作）、`useSessionList.ts`（会话分页/新建/重命名/未读）、`useEventSync.ts`（`/api/events` WS 分流 + 15s 低噪兜底轮询）、`useToast.ts` 与声明式 `App.tsx`（391 行）。
- **原子无闪烁主题切换（`useTheme.ts` + `tokens.css`）**：切换主题时瞬时禁用过渡完成同步重绘，单次点击直接完成浅/深色切换。

### 2.2 桌面级三段式布局与 Master-Detail 设置页
- **统一可折叠侧边栏（`features/shell/Sidebar.tsx`）**：移除冗余的 48px `IconRail`（删除 `IconRail.tsx` 与 `SessionListPanel.tsx`），合并为 248px 统一侧边栏（品牌 + `+ 新对话` → 会话检索与列表 → 底部固定「任务与审批（含角标）」「记忆」「设置」→ 服务连接状态）；移动端自动折叠为抽屉并支持 `Esc` / 遮罩关闭。
- **主从式设置工作台（`features/settings/`）**：移除 1015 行 `SettingsView.tsx` 及重复的 `IdentityView.tsx`、`GovernanceView.tsx`，重构为左侧 6 分类导航 + 右侧聚焦单页（`ModelPanel` / `McpPanel` / `NodesPanel` / `FeishuPanel` / `GovernancePanel` / `IdentityPanel`），每页独立管理脏状态与非遮挡底部保存条，并向后兼容 `#/page/settings`、`#/page/governance`、`#/page/identity` 旧哈希路由。
- **样式按领域拆分（`webui/src/styles/`）**：将 1375 行 `layout.css` 拆分为 `shell.css`、`workspace.css`、`inspector.css`、`settings.css`，严格沿用 `tokens.css` 纯黑白原生桌面规范。

### 2.3 桌面外壳模块化（`svior-desktop/src/`）
- 将 780 行 `svior-desktop/src/App.tsx` 拆分为 `types.ts`、`TitleStatusBar.tsx`、`WorkspaceMountsList.tsx`、`WelcomeConnectView.tsx`、`BridgeDrawer.tsx` 与 249 行精简 `App.tsx`，消除欢迎页与设置抽屉间重复的目录列表代码。

---

## 3. 验证记录

- **静态检查与构建**：
  - `svior/webui`：`npm run check`（`tsc --noEmit`）零错误，`npm run build` 产出至 `svior/web/static/`（`31.41 kB` CSS / `379.17 kB` JS）。
  - `svior-desktop`：`npx tsc --noEmit && npm run build` 零错误。
- **真实浏览器双视口验收**（隔离临时实例 `127.0.0.1:18765`，零污染生产库）：
  - **桌面 `1440×900`**：统一侧边栏（无旧 `IconRail`）、顶栏、对话区、右侧检视栏及 Master-Detail 设置 6 个标签页、`#/tasks`、`#/memory` 全部渲染正常，`scrollWidth = 1440px`（0 横向溢出）；单次点击切深色模式高对比无白闪。
  - **移动 `390×844`**：对话页与设置页（含展开 Embedding 表单）均为 `scrollWidth = 390px`（0 横向溢出），设置分类自动收折为横向顶部导航条，保存条零遮挡输入框，抽屉支持 `Escape` 与遮罩关闭。
  - **控制台与网络**：JS Console 错误 `0`，失败请求 `0`（HTTP >= 400 为 0），空闲轮询由 2.2s 降至 15s。
