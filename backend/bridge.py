"""Local demo state for the QML prototype; no executor or SDK is connected."""

import json
from datetime import datetime
from uuid import uuid4

from PySide6.QtCore import QAbstractListModel, QModelIndex, QObject, Property, Qt, QTimer, Signal, Slot


TASK_ROLES = ("taskId", "title", "description", "status", "statusLabel", "detail", "duration")
ACTIVITY_ROLES = ("eventId", "time", "source", "kind", "summary", "detail")
STATUS_LABELS = {"completed": "已完成", "running": "执行中", "pending": "待执行", "failed": "失败"}


class RowModel(QAbstractListModel):
    """Small role-based model. Only an explicit demo reset replaces all rows."""

    countChanged = Signal()

    def __init__(self, roles, parent=None, limit=None):
        super().__init__(parent)
        self._roles = {int(Qt.ItemDataRole.UserRole) + i + 1: name.encode() for i, name in enumerate(roles)}
        self._rows = []
        self._limit = limit

    def roleNames(self):
        return self._roles.copy()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or index.column() != 0 or not 0 <= index.row() < len(self._rows):
            return None
        row = self._rows[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return row.get("title", row.get("summary", ""))
        name = self._roles.get(role)
        return row.get(name.decode()) if name else None

    count = Property(int, rowCount, notify=countChanged)

    @Slot(int, result="QVariantMap")
    def get(self, row):
        return self._rows[row].copy() if 0 <= row < len(self._rows) else {}

    def append(self, row):
        previous_count = len(self._rows)
        if self._limit is not None and previous_count >= self._limit:
            self.beginRemoveRows(QModelIndex(), 0, 0)
            del self._rows[0]
            self.endRemoveRows()
        position = len(self._rows)
        self.beginInsertRows(QModelIndex(), position, position)
        self._rows.append(dict(row))
        self.endInsertRows()
        if len(self._rows) != previous_count:
            self.countChanged.emit()

    def replace(self, rows):
        rows = [dict(row) for row in rows]
        if self._limit is not None:
            rows = rows[-self._limit:]
        previous_count = len(self._rows)
        self.beginResetModel()
        self._rows = rows
        self.endResetModel()
        if previous_count != len(rows):
            self.countChanged.emit()


class DemoBridge(QObject):
    """UI-owned mock state. Outbound signals describe intent for a future adapter."""

    goalChanged = Signal()
    stateChanged = Signal()
    elapsedChanged = Signal()
    taskCountsChanged = Signal()
    approvalChanged = Signal()
    selectedTaskChanged = Signal()
    toastChanged = Signal()
    policyChanged = Signal()
    pauseRequested = Signal()
    resumeRequested = Signal()
    endRequested = Signal()
    instructionSubmitted = Signal(str)
    goalEdited = Signal(str, str)
    approvalResolved = Signal(str, bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._tasks = RowModel(TASK_ROLES, self)
        self._activities = RowModel(ACTIVITY_ROLES, self, limit=200)
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._tick)
        self._toast_timer = QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.setInterval(4000)
        self._toast_timer.timeout.connect(self._clear_toast)
        self._toast = ""
        self.resetDemo()

    tasks = Property(QObject, lambda self: self._tasks, constant=True)
    activities = Property(QObject, lambda self: self._activities, constant=True)
    goalTitle = Property(str, lambda self: self._goal_title, notify=goalChanged)
    goalDescription = Property(str, lambda self: self._goal_description, notify=goalChanged)
    runState = Property(str, lambda self: self._run_state, notify=stateChanged)
    runStateLabel = Property(str, lambda self: {"running": "运行中", "paused": "已暂停", "ended": "已结束"}[self._run_state], notify=stateChanged)
    elapsedText = Property(str, lambda self: f"{self._elapsed_seconds // 3600:02d}:{self._elapsed_seconds // 60 % 60:02d}:{self._elapsed_seconds % 60:02d}", notify=elapsedChanged)
    completedCount = Property(int, lambda self: self._count("completed"), notify=taskCountsChanged)
    runningCount = Property(int, lambda self: self._count("running"), notify=taskCountsChanged)
    pendingCount = Property(int, lambda self: self._count("pending"), notify=taskCountsChanged)
    failedCount = Property(int, lambda self: self._count("failed"), notify=taskCountsChanged)
    totalCount = Property(int, lambda self: self._tasks.rowCount(), notify=taskCountsChanged)
    progress = Property(float, lambda self: self.completedCount / self.totalCount if self.totalCount else 0.0, notify=taskCountsChanged)
    approvalPending = Property(bool, lambda self: bool(self._approval_id), notify=approvalChanged)
    approvalTool = Property(str, lambda self: "Bash", notify=approvalChanged)
    approvalArguments = Property(str, lambda self: json.dumps({"command": "npm install"}, indent=2), notify=approvalChanged)
    approvalDescription = Property(str, lambda self: "Demo：模拟安装项目依赖以准备后续验证。审批只更新本地状态，不会执行命令。", notify=approvalChanged)
    humanCount = Property(int, lambda self: int(self.approvalPending), notify=approvalChanged)
    selectedTask = Property("QVariantMap", lambda self: self._tasks.get(self._selected_row), notify=selectedTaskChanged)
    toast = Property(str, lambda self: self._toast, notify=toastChanged)
    maxHours = Property(int, lambda self: self._max_hours, notify=policyChanged)
    retries = Property(int, lambda self: self._retries, notify=policyChanged)
    budget = Property(int, lambda self: self._budget, notify=policyChanged)
    autoFinish = Property(bool, lambda self: self._auto_finish, notify=policyChanged)
    sessionId = Property(str, lambda self: "demo-cc-20261106-001", constant=True)
    workDirectory = Property(str, lambda self: r"D:\Projects\Cartograph", constant=True)
    tokensText = Property(str, lambda self: "1,240,893", constant=True)
    totalTokensText = Property(str, lambda self: "8,731,205", constant=True)
    costText = Property(str, lambda self: "$2.34", constant=True)

    def _count(self, status):
        return sum(row["status"] == status for row in self._tasks._rows)

    def _log(self, source, kind, summary, detail="", time=None):
        self._activities.append({
            "eventId": self._next_event_id,
            "time": time or datetime.now().strftime("%H:%M:%S"),
            "source": source, "kind": kind, "summary": f"[Demo] {summary}",
            "detail": f"Demo 模拟事件；未连接执行器。\n{detail}",
        })
        self._next_event_id += 1

    def _show_toast(self, message):
        if self._toast != message:
            self._toast = message
            self.toastChanged.emit()
        self._toast_timer.start()

    def _clear_toast(self):
        if self._toast:
            self._toast = ""
            self.toastChanged.emit()

    def _tick(self):
        if self._run_state == "running":
            self._elapsed_seconds += 1
            self.elapsedChanged.emit()

    @Slot()
    def pause(self):
        if self._run_state != "running":
            return
        self._run_state = "paused"
        self._elapsed_timer.stop()
        self.stateChanged.emit()
        self._log("系统", "info", "目标已暂停", "模拟运行计时已暂停，任务计划保持当前快照。")
        self._show_toast("Demo：目标已暂停")
        self.pauseRequested.emit()

    @Slot()
    def resume(self):
        if self._run_state != "paused":
            return
        self._run_state = "running"
        self._elapsed_timer.start()
        self.stateChanged.emit()
        self._log("系统", "info", "目标已继续", "仅恢复模拟计时，不启动真实执行任务。")
        self._show_toast("Demo：目标已继续")
        self.resumeRequested.emit()

    @Slot()
    def endGoal(self):
        if self._run_state == "ended":
            return
        self._run_state = "ended"
        self._elapsed_timer.stop()
        self.stateChanged.emit()
        if self._approval_id:
            request_id, self._approval_id = self._approval_id, ""
            self.approvalChanged.emit()
            self._log("系统", "info", "目标结束，待审批请求已取消", request_id)
        self._log("系统", "info", "目标已结束", "模拟状态已冻结；可重置 Demo 开始新的演示。")
        self._show_toast("Demo：目标已结束")
        self.endRequested.emit()

    @Slot(int)
    def selectTask(self, row):
        if 0 <= row < self._tasks.rowCount() and row != self._selected_row:
            self._selected_row = row
            self.selectedTaskChanged.emit()

    @Slot(str, str, result=bool)
    def updateGoal(self, title, description):
        title, description = title.strip(), description.strip()
        if not title or len(title) > 120 or len(description) > 1000:
            self._show_toast("标题需为 1–120 字，描述最多 1000 字")
            return False
        if (title, description) == (self._goal_title, self._goal_description):
            return True
        self._goal_title, self._goal_description = title, description
        self.goalChanged.emit()
        self._log("用户", "info", "目标内容已更新", f"{title}\n{description}")
        self._show_toast("Demo：目标已更新")
        self.goalEdited.emit(title, description)
        return True

    @Slot(str, result=bool)
    def sendInstruction(self, text):
        text = text.strip()
        if self._run_state == "ended" or not text or len(text) > 2000:
            self._show_toast("目标已结束或指令无效（需为 1–2000 字）")
            return False
        self._log("用户", "info", "收到补充指令", text)
        self._log("Bot", "info", "已记录补充指令", "模拟确认：后续演示将参考此指令；未调用模型或执行任何操作。")
        self._show_toast("Demo：补充指令已记录")
        self.instructionSubmitted.emit(text)
        return True

    @Slot(result=bool)
    def triggerApproval(self):
        if self._run_state == "ended" or self.approvalPending:
            return False
        self._approval_id = f"demo-approval-{uuid4().hex}"
        self.approvalChanged.emit()
        self._log("Claude Code", "tool", "请求模拟工具审批 · Bash", f"{self._approval_id}\n{self.approvalArguments}")
        self._show_toast("Demo：有一项工具操作等待审批")
        return True

    @Slot(bool)
    def resolveApproval(self, allowed):
        if not self.approvalPending or self._run_state == "ended":
            return
        request_id, self._approval_id = self._approval_id, ""
        self.approvalChanged.emit()
        outcome = "允许" if allowed else "拒绝"
        self._log("用户", "success" if allowed else "info", f"已{outcome}模拟 Bash 请求", f"{request_id}\n命令未执行：npm install")
        self._show_toast(f"Demo：已{outcome}请求，未执行命令")
        self.approvalResolved.emit(request_id, allowed)

    @Slot(int, int, int, bool, result=bool)
    def setPolicy(self, hours, retries, budget, autoFinish):
        if not 1 <= hours <= 24 or not 0 <= retries <= 10 or not 1 <= budget <= 100:
            self._show_toast("策略范围：时长 1–24 小时，重试 0–10 次，预算 1–100")
            return False
        values = (hours, retries, budget, autoFinish)
        if values != (self._max_hours, self._retries, self._budget, self._auto_finish):
            self._max_hours, self._retries, self._budget, self._auto_finish = values
            self.policyChanged.emit()
            self._show_toast("Demo：运行策略已保存，仅用于展示")
        return True

    @Slot()
    def resetDemo(self):
        self._elapsed_timer.stop()
        self._toast_timer.stop()
        self._goal_title = "完善 Cartograph 项目并通过所有测试"
        self._goal_description = "Demo · 梳理项目结构，定位并修复测试失败，重新验证后整理报告。所有执行数据均为本地模拟。"
        self._run_state, self._elapsed_seconds = "running", 2 * 3600 + 36 * 60
        self._approval_id, self._selected_row, self._next_event_id = "", 4, 1
        self._max_hours, self._retries, self._budget, self._auto_finish = 8, 3, 10, True
        self._tasks.replace(_demo_tasks())
        self._activities.replace([])
        for time, source, kind, summary, detail in _demo_events():
            self._log(source, kind, summary, detail, time)
        self._clear_toast()
        for signal in (self.goalChanged, self.stateChanged, self.elapsedChanged,
                       self.taskCountsChanged, self.approvalChanged,
                       self.selectedTaskChanged, self.policyChanged):
            signal.emit()
        self._elapsed_timer.start()


def _demo_tasks():
    entries = [
        ("分析项目结构", "梳理模块与数据流", "已模拟检查 src、tests 与 package.json，整理核心模块依赖。", "18m"),
        ("检查测试配置", "确认测试入口与运行环境", "已模拟检查 Vitest 配置、测试脚本与缓存相关测试。", "12m"),
        ("执行测试", "运行测试并收集结果", "模拟 npm test -- --run 完成：47 项通过，1 项失败；失败已交给后续分析任务。", "46m"),
        ("分析失败原因", "定位已发现的失败测试", "已发现并分析 tests/cache.test.ts 的跨项目缓存隔离失败：缓存键缺少工作目录，导致不同项目命中旧数据。", "32m"),
        ("修复代码", "调整缓存键与回归用例", "正在演示修复 src/cache.ts：将工作目录加入缓存键，并补充隔离场景。未修改真实文件。", "48m"),
        ("重新验证", "重新执行完整测试集", "待模拟修复完成后，演示回归验证；不会自动调度任务。", "—"),
        ("整理最终报告", "汇总改动和验证结果", "待验证后，演示整理修改摘要、测试结果与剩余限制。", "—"),
    ]
    rows = []
    for i, (title, description, detail, duration) in enumerate(entries):
        status = "completed" if i < 4 else "running" if i == 4 else "pending"
        rows.append({"taskId": i + 1, "title": title, "description": f"Demo · {description}",
                     "status": status, "statusLabel": STATUS_LABELS[status],
                     "detail": f"Demo · {detail}", "duration": duration})
    return rows


def _demo_events():
    return [
        ("09:00", "Bot", "info", "建立目标计划", "将目标拆分为分析、测试、修复、验证和报告七个任务。"),
        ("09:18", "Claude Code", "tool", "Read · package.json / vitest.config.ts", "模拟读取项目脚本和测试配置，确认 npm test 使用 Vitest。"),
        ("09:30", "Claude Code", "tool", "Bash · npm test -- --run", '{"command": "npm test -- --run"}\n模拟工具调用，不执行命令。'),
        ("10:16", "工具", "error", "测试结果：47 通过 / 1 失败", "FAIL tests/cache.test.ts > isolates projects\nExpected: project-b fresh result\nReceived: project-a cached result\nExit code: 1（模拟）"),
        ("10:20", "Claude Code", "tool", "Read · src/cache.ts / tests/cache.test.ts", "模拟检查缓存键生成逻辑与跨项目隔离用例。"),
        ("10:48", "Bot", "success", "失败原因分析完成", "缓存键仅包含相对路径，缺少工作目录，导致不同项目复用错误结果。测试尚未全部通过。"),
        ("11:12", "Claude Code", "tool", "Edit · src/cache.ts", "模拟修改计划：将规范化工作目录加入缓存键；尚未重新验证。"),
        ("11:36", "Bot", "info", "正在修复代码", "当前停留在修复任务；请使用操作栏体验暂停、补充指令和模拟审批。"),
    ]
