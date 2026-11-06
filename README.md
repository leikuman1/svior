# Goal Bot

Goal Bot 的第一阶段 Windows 桌面原型，以长期目标为中心，使用 **Python 3.11+、PySide6、Qt Quick / QML 和 uv**。本阶段只展示本地模拟数据，未连接 Claude Code，也不会执行工具命令或产生 API 费用。

## 启动

在仓库根目录执行：

```powershell
uv sync
uv run python main.py
```

首次运行会下载 PySide6。默认窗口为 1440 × 900，启动时根据当前屏幕的可用逻辑尺寸调整，最小支持 840 × 640。Windows 的显示缩放由 Qt 处理。

## 已实现的交互

- 工作台、目标、历史任务占位页、设置页之间切换。
- 目标编辑和快捷目标模板；模板会先打开编辑框，不会直接覆盖目标。
- 七个示例任务、状态与进度统计，点击任务查看详情。
- 暂停、继续和带确认的结束操作；结束后可在设置中重置 Demo。
- Bot、Claude Code、工具、用户和系统事件的滚动日志；点击展开详情，可切换跟随最新事件。
- 监督指令输入框，支持中文和 Enter 发送，收到本地模拟确认。
- 点击右侧“模拟一次审批请求”显示审批卡片；允许或拒绝后隐藏并写入模拟日志。**不会运行 `npm install`。**
- 时长、重试、预算与自动结束设置；只更新展示值，不实现调度。
- 小于 1220px 时，右侧状态栏转为“运行状态”抽屉；更窄时使用图标导航，任务与日志上下排列。

运行状态和任务列表是模拟快照。计时器只推进运行时长，不会自动完成任务；暂停不会改写任务快照。Session、Token 与成本都是固定示例值。

## 素材与界面

背景按以下顺序查找：

1. `assets/background.png`：替换背景时推荐使用此路径。
2. `assets/image/background.png`：仓库已有的水彩素材。
3. 两者都不存在时使用浅蓝灰纯色背景，程序照常启动。

背景图片仅解码一次，不使用动态模糊、Shader 或装饰性动画。`qml/Theme.qml` 统一颜色、间距、圆角与字号；状态同时提供图标和文字。系统字体优先选择微软雅黑 UI / 微软雅黑，然后回退到其他已安装字体。界面使用浅色主题。

## 模块

| 文件或目录 | 职责 |
| --- | --- |
| `main.py` | Qt 应用入口、字体与背景选择、加载 QML |
| `backend/bridge.py` | `DemoBridge` 的 Properties / Signals / Slots、本地模拟状态、任务与日志模型 |
| `qml/Main.qml` | 自适应工作台、页面导航、底部操作栏和对话框 |
| `qml/components/` | 导航、目标卡、任务列表、日志、运行状态与复用控件 |
| `qml/Theme.qml` | 设计 Token |
| `assets/image/` | 原始原型图和水彩背景 |
| `tests/` | 状态逻辑与原生 Qt 窗口交互测试 |
| `examples/sdk_cli.py` | 保留的原始 SDK 命令行示例，桌面入口不导入它 |

## 验证

```powershell
# 原生窗口自动操作；测试会打开并调整窗口
uv run python -m unittest tests.test_ui -v

# 后台状态与列表模型
uv run python -m unittest tests.test_bridge -v

# 启动、渲染并自动退出；可选保存截图
uv run python main.py --smoke-test --screenshot .artifacts/goal-bot-desktop.png
```

无桌面环境时可为测试设置 `QT_QPA_PLATFORM=offscreen`；离屏测试不能替代真实显示设备上的视觉和性能检查。

本地验证覆盖原生点击、中文输入、键盘、任务与日志滚轮、日志展开、审批允许/拒绝、结束/重置，以及 1220、1100、900、840px 窗口宽度。16ms 精确定时器的事件循环采样中，静置与连续状态操作的间隔 P95 分别约 16.65ms 和 16.75ms。短时 60 次鼠标交互采样的事件分发 P95 约 32ms；连续缩放期间事件循环采样仍出现超过一帧的间隔。这只是当前 Windows 设备的合成采样，不是帧率测量，也不是 60 FPS 或跨设备流畅性的保证。

## 后续接入 Claude Agent SDK

QML 只依赖 `DemoBridge` 的属性、模型和槽函数。当前桌面入口不导入 SDK。未来应新增独立的执行器适配层，将以下意图信号连接到 asyncio / SDK：

- `pauseRequested`、`resumeRequested`、`endRequested`
- `instructionSubmitted(text)`、`goalEdited(title, description)`
- `approvalResolved(request_id, allowed)`

将 SDK 事件转换成任务和活动模型更新，并通过 Qt 排队信号回到 UI 线程。当前 `triggerApproval()` 仅供演示；真实审批应由 SDK 的 `can_use_tool` 回调生成请求，等待匹配 request ID 的 UI 响应，不在 QML 中增加另一套权限判断。不要在 Qt 主线程运行网络请求、SDK 循环或阻塞式等待；后续可在专用线程中运行 asyncio，或选择与 Qt 兼容的事件循环集成方式。

正式接入时应由执行器决定真实状态，替换当前本地模拟状态变更，避免同时维护两份状态。结束时需取消未完成审批等待，并关闭 SDK 会话。

## 当前限制

- 无真实 Agent、Supervisor、任务规划或自主循环。
- 无数据库、持久化历史、多目标运行或多 Agent。
- 设置和修改只存在于本次进程中，重启恢复示例。
- 日志保留最近 200 条；Demo 重置会恢复原始记录。
- 未进行 EXE 打包；不支持小于 840 × 640 的窗口。
- 原生交互和截图用于验证本地行为，不代表已经验证所有 DPI、显卡、屏幕阅读器或低性能设备的表现。

原始 SDK 命令行示例可独立执行 `uv run python examples/sdk_cli.py`；该示例会真实连接 SDK，和默认桌面 Demo 的行为不同。
