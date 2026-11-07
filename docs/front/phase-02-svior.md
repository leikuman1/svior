# Phase 02 · svior 原生桌面界面

## 范围与实现

本次实现 `svior/desktop/` 的 PySide6 原生 QWidget 桌面，不启动 Web 服务，不依赖前端图表，也不包含动画效果。界面使用中文，默认启动窗口 1280×840；Windows 正常工作尺寸不低于 1100×720 的布局要求，设置最小尺寸 850×620，以原生滚动区域和分栏适配更窄窗口。水彩背景未启用，优先保证文字对比度。

四个页面：

- **工作台**：目标、任务名称、验收标准输入；创建任务；任务列表、任务详情、取消、人工接管；待确认事项（完整命令可展开查看、允许/拒绝）；最近运行记录；导出完整运行记录。
- **对话**：本地聊天输入与消息列表，消息仅来自 facade 快照。
- **记忆**：添加记忆、记忆层级、全文搜索、选中撤销；空状态和未匹配状态明确区分。
- **设置**：API 地址、模型、API 密钥；NapCat 启用、WebSocket、Token、管理员用户、允许群组、允许私聊。密钥和 Token 使用密码输入框，仅本地输入、不回填已有值、不写入日志或快照文字。NapCat 使用现有 `admin_users` / `allowed_groups` / `allow_private` 字段。设置保存后明确提示"重启 svior 后生效"。

页面上不生成冒充真实运行时的样例任务、消息、记忆或状态：空数据展示空状态文案。事件和消息由快照增量追加，各自最多保留 500 条；单条 payload 经脱敏和长度限制，完整运行记录通过 `export_events` 导出。审批详情不截断，使用可展开、可滚动的原生只读文本区域显示完整脱敏命令。

## 线程与接口约定

`DesktopBridge` 使用专用 `QThread` 拥有一个 asyncio 事件循环。facade 在工作线程构造和启动；GUI 线程只做控件更新，不等待 LLM、SQLite、配置加载或运行时启动。所有按钮通过 `submit(method, *args)` 异步派发，Qt signal 返回结果、快照和错误。每 700ms 批量轮询 `snapshot()` 且同时只保留一个在途轮询，快照字段按约定读取：`status`、`tasks`、`events`、`approvals`、`memories`、`messages`、`napcat_status`、`error`。

`run_desktop(config_path=None)` 延迟导入 PySide6 与 `SviorApp`，以 `SviorApp(config_path=...)` 构造 facade。关闭窗口时阻止本次 close，停止轮询，取消在途 facade 操作并调用 `app.stop()`，线程结束后自动完成关闭。启动中关闭不必等待 `app.start()` 自然结束（测试中模拟 30 秒启动，点击关闭的 GUI 调用低于 100ms）。

设置提交只发送 `llm` / `napcat` 白名单字段；密钥或 Token 为空时表示保留已保存值。保存结果中的 `restart_required` 会转换为明确的重启提示。所有操作结果只向 GUI 传递必要的确认信息，不把 config 对象、provider 响应或运行时数据对象直接交给控件。

## 已验证

在 `QT_QPA_PLATFORM=offscreen` 环境完成以下检查，均不访问模型 API、NapCat 或宿主桌面：

- `uv run pytest tests/test_desktop.py -q`：**6 passed, 1.52s**。覆盖创建表单启用/提交/清空、页面切换、工作线程归属、对话、记忆添加/搜索/撤销、设置密钥只提交本次输入、重启提示、事件与消息 500 条上限及去重、密钥脱敏、完整审批命令展开与授权、快照移除审批按钮后的完成回调、失败保留表单、启动中关闭的优雅退出。
- `uv run python scripts/smoke_desktop.py`：使用真实 `SviorApp`、隔离临时配置和 SQLite，真实完成记忆添加、搜索、撤销；渲染四个页面及 850×620 小窗口；无网络/无模型请求；窗口安全关闭。
- 离屏控件切换计时：本机同次运行最大 7.8ms、平均 2.59ms（24 次页面切换）。这是 Qt offscreen 本机合成耗时，**不代表宿主窗口、真实显示器、低配设备或 Core Web Vitals / INP 性能保证**；未做宿主浏览器或宿主机图形分析。
- 使用 `QWidget.grab()` 实际渲染并人工检查截图：中文清晰、文字背景对比充足，普通尺寸及 850×620 窄窗口均无横向溢出；较窄窗口使用原生纵向滚动条访问下方控件。Windows Qt offscreen 平台不自动发现系统字体，本实现仅在 Qt 字体列表为空时载入 `%WINDIR%/Fonts/msyh.ttc`，普通 Windows 会话跳过该回退。
- 完整预览图：`assets/image/svior-preview.png`。可复用离屏驱动：`scripts/smoke_desktop.py`。

## 未验证 / 交接说明

- 宿主 GUI 会话、显示器刷新率、真实拖拽、触摸输入和打包后的冻结可执行文件窗口不在本次验证范围；按项目要求未尝试绕过宿主授权。
- 模型调用、长时任务状态机和 NapCat 重连由应用 facade 负责，桌面端只展示真实快照并通过指定方法提交操作。
- 设置变更由 facade 持久化并在重启后生效；桌面端不擅自重启或修改活跃运行时。
