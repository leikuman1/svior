"""Exercise the real Qt Quick window using native mouse and keyboard events."""

import tempfile
import unittest
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, Qt
from PySide6.QtGui import QInputMethodEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtQuick import QQuickItem

from main import background_url, create_app


class DemoUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls.engine, cls.bridge = create_app(["goal-bot-tests"])
        cls.warnings = []
        cls.engine.warnings.connect(lambda warnings: cls.warnings.extend(str(w) for w in warnings))
        cls.window = cls.engine.rootObjects()[0]
        cls.window.resize(1440, 900)
        QTest.qWaitForWindowExposed(cls.window)
        QTest.qWait(100)

    @classmethod
    def tearDownClass(cls):
        cls.window.close()
        cls.engine.deleteLater()
        cls.app.sendPostedEvents(None, QEvent.DeferredDelete)
        if cls.warnings:
            raise AssertionError("QML runtime warnings: " + "\n".join(cls.warnings))

    def setUp(self):
        self.bridge.resetDemo()
        self.window.setProperty("page", 0)
        self.window.resize(1440, 900)
        QTest.qWait(60)

    def find(self, name):
        pending = [self.window]
        seen = set()
        matches = []
        while pending:
            item = pending.pop()
            if item in seen:
                continue
            seen.add(item)
            if item.objectName() == name:
                matches.append(item)
            pending.extend(item.children())
            if isinstance(item, QQuickItem):
                pending.extend(item.childItems())
        self.assertTrue(matches, f"missing QML objectName={name}")
        return next((item for item in matches if item.property("visible")), matches[0])

    def click_item(self, item):
        self.assertTrue(item.isVisible(), f"{item.objectName()} is not visible")
        point = item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()
        QTest.mouseClick(self.window, Qt.LeftButton, pos=point)
        QTest.qWait(40)

    def click(self, name):
        self.click_item(self.find(name))

    def input_text(self, item, text):
        item.forceActiveFocus()
        event = QInputMethodEvent()
        event.setCommitString(text)
        self.app.sendEvent(item, event)
        self.app.processEvents()

    def capture(self, name):
        destination = Path(".artifacts")
        destination.mkdir(exist_ok=True)
        self.assertTrue(self.window.grabWindow().save(str(destination / name)))

    def test_window_and_core_panels(self):
        self.assertTrue(self.find("taskList").isVisible())
        self.assertTrue(self.find("activityList").isVisible())
        self.capture("goal-bot-desktop.png")

    def test_pause_and_resume(self):
        self.click("pauseButton")
        self.assertEqual(self.bridge.runState, "paused")
        self.click("resumeButton")
        self.assertEqual(self.bridge.runState, "running")

    def test_approval_allow_and_deny(self):
        self.click("triggerApprovalButton")
        self.assertTrue(self.bridge.approvalPending)
        self.capture("goal-bot-approval.png")
        self.click("denyApprovalButton")
        self.assertFalse(self.bridge.approvalPending)
        self.click("triggerApprovalButton")
        self.click("allowApprovalButton")
        self.assertFalse(self.bridge.approvalPending)

    def test_goal_edit_dialog(self):
        self.click("editGoalButton")
        self.assertTrue(self.find("editGoalDialog").property("visible"))
        title = self.find("goalTitleInput")
        title.setProperty("text", "验证演示目标")
        self.capture("goal-bot-edit.png")
        self.click("saveGoalButton")
        self.assertEqual(self.bridge.goalTitle, "验证演示目标")

    def test_resize_navigation_and_runtime(self):
        for width, height in [(1220, 800), (1100, 720), (900, 680), (840, 640)]:
            self.window.resize(width, height)
            QTest.qWait(60)
            self.assertTrue(self.find("pauseButton").isVisible())
            self.capture(f"goal-bot-{width}.png")
        dashboard = self.find("dashboardViewport")
        before = dashboard.property("contentY")
        point = dashboard.mapToScene(QPointF(50, 50)).toPoint()
        event = QWheelEvent(point, self.window.mapToGlobal(point), QPoint(), QPoint(0, -1200),
                            Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        self.app.sendEvent(self.window, event)
        QTest.qWait(80)
        self.assertGreater(dashboard.property("contentY"), before)
        self.capture("goal-bot-840-scrolled.png")
        self.click("openRuntimeButton")
        self.assertTrue(self.find("triggerApprovalButton").isVisible())
        QTest.keyClick(self.window, Qt.Key_Escape)
        QTest.qWait(200)
        for index in (1, 2, 3, 0):
            self.click(f"nav{index}")
            self.assertEqual(self.window.property("page"), index)

    def test_log_expand_scroll_and_task_details(self):
        activities = self.find("activityList")
        tasks = self.find("taskList")
        task_delegates = [item for item in tasks.property("contentItem").childItems()
                          if item.property("taskId") is not None]
        visible_task = next(item for item in task_delegates
                            if 0 <= item.y() - tasks.property("contentY") < tasks.height() - 56)
        self.click_item(visible_task)
        self.assertTrue(self.find("taskDialog").property("visible"))
        QTest.keyClick(self.window, Qt.Key_Escape)
        QTest.qWait(200)
        content = activities.property("contentItem")
        delegates = [item for item in content.childItems() if item.property("eventId") is not None]
        delegate = next(item for item in delegates if 0 <= item.y() - activities.property("contentY") < activities.height() - 100)
        self.click_item(delegate)
        self.assertTrue(delegate.property("expanded"))
        self.assertGreater(activities.property("contentHeight"), activities.height())
        before = activities.property("contentY")
        point = activities.mapToScene(QPointF(50, 60)).toPoint()
        # QTest.wheelEvent rescales coordinates again on high-DPI Windows.
        event = QWheelEvent(point, self.window.mapToGlobal(point), QPoint(), QPoint(0, 1200),
                            Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        self.app.sendEvent(self.window, event)
        QTest.qWait(200)
        self.assertNotEqual(activities.property("contentY"), before)
        before = tasks.property("contentY")
        point = tasks.mapToScene(QPointF(50, 60)).toPoint()
        event = QWheelEvent(point, self.window.mapToGlobal(point), QPoint(), QPoint(0, 1200),
                            Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        self.app.sendEvent(self.window, event)
        QTest.qWait(200)
        self.assertNotEqual(tasks.property("contentY"), before)

    def test_keyboard_and_chinese_input(self):
        field = self.find("instructionInput")
        self.input_text(field, "检查测试失败原因")
        self.assertEqual(field.property("text"), "检查测试失败原因")
        QTest.keyClick(self.window, Qt.Key_Return)
        QTest.qWait(50)
        self.assertEqual(field.property("text"), "")
        QTest.keyClick(self.window, Qt.Key_Tab)
        self.assertIsNotNone(self.window.activeFocusItem())

    def test_end_and_reset(self):
        self.click("endGoalButton")
        self.click("confirmEndGoalButton")
        self.assertEqual(self.bridge.runState, "ended")
        self.assertFalse(self.find("instructionInput").property("enabled"))
        self.click("nav3")
        self.click("resetDemoButton")
        self.assertEqual(self.bridge.runState, "running")
        self.assertEqual(self.window.property("page"), 0)

    def test_missing_background_falls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertTrue(background_url(Path(directory)).isEmpty())

    def test_no_qml_runtime_warnings(self):
        self.assertEqual(self.warnings, [])


if __name__ == "__main__":
    unittest.main()
