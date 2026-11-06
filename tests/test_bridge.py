"""Run with: uv run python -m unittest discover -s tests -v"""

import json
import unittest

from PySide6.QtCore import QCoreApplication, QModelIndex, QObject, Qt
from PySide6.QtTest import QAbstractItemModelTester, QSignalSpy
from PySide6.QtGui import QGuiApplication

from backend import DemoBridge
from backend.bridge import ACTIVITY_ROLES, TASK_ROLES


class BridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QGuiApplication.instance() or QGuiApplication([])

    def setUp(self):
        self.bridge = DemoBridge()

    def tearDown(self):
        self.bridge._elapsed_timer.stop()
        self.bridge._toast_timer.stop()
        self.bridge.deleteLater()
        QCoreApplication.sendPostedEvents(None, 0)

    def test_initial_state_and_qt_properties(self):
        bridge = self.bridge
        self.assertEqual(bridge.runState, "running")
        self.assertEqual(bridge.elapsedText, "02:36:00")
        self.assertEqual((bridge.completedCount, bridge.runningCount, bridge.pendingCount,
                          bridge.failedCount, bridge.totalCount), (4, 1, 2, 0, 7))
        self.assertAlmostEqual(bridge.progress, 4 / 7)
        self.assertEqual(bridge.selectedTask["title"], "修复代码")
        self.assertFalse(bridge.approvalPending)
        self.assertEqual(bridge.humanCount, 0)
        self.assertEqual(bridge.sessionId, "demo-cc-20261106-001")
        self.assertEqual(bridge.workDirectory, r"D:\Projects\Cartograph")
        self.assertEqual((bridge.tokensText, bridge.totalTokensText, bridge.costText),
                         ("1,240,893", "8,731,205", "$2.34"))
        for name in ("tasks", "activities", "sessionId", "workDirectory", "tokensText", "totalTokensText", "costText"):
            meta_property = bridge.metaObject().property(bridge.metaObject().indexOfProperty(name))
            self.assertTrue(meta_property.isConstant(), name)
        for name in ("goalTitle", "goalDescription", "runState", "runStateLabel", "elapsedText",
                     "completedCount", "runningCount", "pendingCount", "failedCount", "totalCount",
                     "progress", "approvalPending", "approvalTool", "approvalArguments", "approvalDescription",
                     "humanCount", "selectedTask", "toast", "maxHours", "retries", "budget", "autoFinish"):
            meta_property = bridge.metaObject().property(bridge.metaObject().indexOfProperty(name))
            self.assertTrue(meta_property.hasNotifySignal(), name)

    def test_task_roles_and_selection(self):
        model = self.bridge.tasks
        self.assertEqual(set(model.roleNames().values()), {role.encode() for role in TASK_ROLES})
        self.assertEqual([model.get(i)["status"] for i in range(model.count)],
                         ["completed"] * 4 + ["running", "pending", "pending"])
        self.assertIn("失败", model.get(3)["detail"])
        self.assertIn("已发现并分析", model.get(3)["detail"])
        self.assertEqual(model.rowCount(model.index(0, 0)), 0)
        self.assertIsNone(model.data(QModelIndex()))
        self.assertIsNone(model.data(model.index(0, 0), 9999))
        selected = QSignalSpy(self.bridge.selectedTaskChanged)
        self.bridge.selectTask(0)
        self.assertEqual(self.bridge.selectedTask["taskId"], 1)
        self.bridge.selectTask(0)
        self.bridge.selectTask(-1)
        self.bridge.selectTask(99)
        self.assertEqual(selected.count(), 1)
        copy = model.get(0)
        copy["title"] = "changed"
        self.assertNotEqual(model.get(0)["title"], "changed")

    def test_state_transitions_are_idempotent_and_ended_is_terminal(self):
        bridge = self.bridge
        paused, resumed, ended = (QSignalSpy(signal) for signal in
                                  (bridge.pauseRequested, bridge.resumeRequested, bridge.endRequested))
        initial_tasks = [bridge.tasks.get(i) for i in range(bridge.totalCount)]
        bridge.pause()
        bridge.pause()
        bridge._tick()
        self.assertEqual(bridge.runState, "paused")
        self.assertEqual(bridge.elapsedText, "02:36:00")
        self.assertFalse(bridge._elapsed_timer.isActive())
        bridge.resume()
        bridge.resume()
        bridge._tick()
        self.assertEqual(bridge.elapsedText, "02:36:01")
        self.assertTrue(bridge._elapsed_timer.isActive())
        bridge.endGoal()
        bridge.endGoal()
        bridge.resume()
        bridge.pause()
        bridge._tick()
        self.assertEqual(bridge.runState, "ended")
        self.assertEqual(bridge.elapsedText, "02:36:01")
        self.assertFalse(bridge._elapsed_timer.isActive())
        self.assertEqual((paused.count(), resumed.count(), ended.count()), (1, 1, 1))
        self.assertEqual([bridge.tasks.get(i) for i in range(bridge.totalCount)], initial_tasks)

    def test_elapsed_timer_and_restartable_toast_timer(self):
        elapsed = QSignalSpy(self.bridge.elapsedChanged)
        self.assertEqual(self.bridge._elapsed_timer.interval(), 1000)
        self.assertTrue(elapsed.wait(1500))
        self.assertEqual(self.bridge.elapsedText, "02:36:01")
        self.bridge.pause()
        self.assertEqual(self.bridge._toast_timer.parent(), self.bridge)
        self.assertTrue(self.bridge._toast_timer.isSingleShot())
        self.assertEqual(self.bridge._toast_timer.interval(), 4000)
        self.bridge._toast_timer.setInterval(20)
        self.bridge._show_toast("first")
        self.bridge._show_toast("second")
        cleared = QSignalSpy(self.bridge.toastChanged)
        self.assertTrue(cleared.wait(500))
        self.assertEqual(self.bridge.toast, "")

    def test_approval_allow_deny_and_unique_request_ids(self):
        bridge = self.bridge
        decisions = QSignalSpy(bridge.approvalResolved)
        self.assertTrue(bridge.triggerApproval())
        self.assertTrue(bridge.approvalPending)
        self.assertEqual(bridge.humanCount, 1)
        self.assertEqual(bridge.approvalTool, "Bash")
        self.assertEqual(json.loads(bridge.approvalArguments), {"command": "npm install"})
        self.assertIn("\n", bridge.approvalArguments)
        self.assertFalse(bridge.triggerApproval())
        bridge.resolveApproval(True)
        self.assertFalse(bridge.approvalPending)
        self.assertEqual(bridge.humanCount, 0)
        self.assertTrue(decisions.at(0)[1])
        self.assertIn("未执行命令", bridge.toast)
        bridge.pause()
        self.assertTrue(bridge.triggerApproval())
        bridge.resolveApproval(False)
        self.assertEqual(bridge.runState, "paused")
        self.assertFalse(decisions.at(1)[1])
        self.assertNotEqual(decisions.at(0)[0], decisions.at(1)[0])
        bridge.resolveApproval(True)
        self.assertEqual(decisions.count(), 2)

    def test_end_clears_pending_approval_and_rejects_new_actions(self):
        bridge = self.bridge
        decisions = QSignalSpy(bridge.approvalResolved)
        bridge.triggerApproval()
        bridge.endGoal()
        self.assertFalse(bridge.approvalPending)
        self.assertEqual(bridge.humanCount, 0)
        self.assertTrue(any("已取消" in bridge.activities.get(i)["summary"]
                            for i in range(bridge.activities.count)))
        count = bridge.activities.count
        self.assertFalse(bridge.triggerApproval())
        self.assertFalse(bridge.sendInstruction("继续执行"))
        bridge.resolveApproval(True)
        bridge.resume()
        self.assertEqual(bridge.activities.count, count)
        self.assertEqual(decisions.count(), 0)
        self.assertEqual(bridge.runState, "ended")

    def test_goal_and_instruction_validation(self):
        bridge = self.bridge
        edits, instructions = QSignalSpy(bridge.goalEdited), QSignalSpy(bridge.instructionSubmitted)
        original = bridge.goalTitle
        for title, description in (("   ", "x"), ("x" * 121, ""), ("valid", "x" * 1001)):
            self.assertFalse(bridge.updateGoal(title, description))
            self.assertEqual(bridge.goalTitle, original)
        self.assertTrue(bridge.updateGoal("  New goal  ", "  New description \n"))
        self.assertEqual(edits.at(0), ["New goal", "New description"])
        self.assertTrue(bridge.updateGoal("x" * 120, "x" * 1000))
        self.assertFalse(bridge.sendInstruction(" \n "))
        self.assertFalse(bridge.sendInstruction("x" * 2001))
        count = bridge.activities.count
        self.assertTrue(bridge.sendInstruction("  请优先验证缓存隔离  "))
        self.assertEqual(instructions.at(0), ["请优先验证缓存隔离"])
        self.assertEqual(bridge.activities.count, count + 2)
        self.assertEqual(bridge.activities.get(count)["source"], "用户")
        self.assertEqual(bridge.activities.get(count + 1)["source"], "Bot")
        bridge.pause()
        self.assertTrue(bridge.sendInstruction("x" * 2000))

    def test_activity_roles_append_notifications_and_cap(self):
        model = self.bridge.activities
        self.assertEqual(set(model.roleNames().values()), {role.encode() for role in ACTIVITY_ROLES})
        tester = QAbstractItemModelTester(model, QAbstractItemModelTester.FailureReportingMode.Warning)
        inserted, removed, reset = (QSignalSpy(signal) for signal in
                                    (model.rowsInserted, model.rowsRemoved, model.modelReset))
        initial = model.count
        for i in range(205):
            self.bridge._log("系统", "info", f"event {i}")
        self.assertEqual(model.count, 200)
        self.assertEqual(inserted.count(), 205)
        self.assertEqual(removed.count(), initial + 5)
        self.assertEqual(reset.count(), 0)
        self.assertEqual(model.get(0)["eventId"], initial + 6)
        self.assertEqual(model.get(199)["eventId"], initial + 205)
        for role, name in model.roleNames().items():
            self.assertEqual(model.data(model.index(0, 0), role), model.get(0)[name.decode()])
        self.assertTrue(all(model.get(i)["summary"].startswith("[Demo]") for i in range(model.count)))
        self.assertIsNotNone(tester)

    def test_policy_bounds_and_reset_restore_original_fixture(self):
        bridge = self.bridge
        tasks, activities = bridge.tasks, bridge.activities
        original_tasks = [tasks.get(i) for i in range(tasks.count)]
        original_events = [activities.get(i) for i in range(activities.count)]
        changed = QSignalSpy(bridge.policyChanged)
        for policy in ((0, 3, 10, True), (25, 3, 10, True), (8, -1, 10, True),
                       (8, 11, 10, True), (8, 3, 0, True), (8, 3, 101, True)):
            self.assertFalse(bridge.setPolicy(*policy))
            self.assertEqual((bridge.maxHours, bridge.retries, bridge.budget, bridge.autoFinish), (8, 3, 10, True))
        self.assertEqual(changed.count(), 0)
        self.assertTrue(bridge.setPolicy(1, 0, 1, False))
        self.assertTrue(bridge.setPolicy(24, 10, 100, True))
        self.assertEqual(changed.count(), 2)
        bridge.updateGoal("Different", "Changed")
        bridge.selectTask(1)
        bridge.triggerApproval()
        bridge._tick()
        bridge.endGoal()
        notifications = [QSignalSpy(signal) for signal in (bridge.goalChanged, bridge.stateChanged,
                         bridge.elapsedChanged, bridge.taskCountsChanged, bridge.approvalChanged,
                         bridge.selectedTaskChanged, bridge.policyChanged, bridge.toastChanged)]
        bridge.resetDemo()
        self.assertIs(bridge.tasks, tasks)
        self.assertIs(bridge.activities, activities)
        self.assertEqual([tasks.get(i) for i in range(tasks.count)], original_tasks)
        self.assertEqual([activities.get(i) for i in range(activities.count)], original_events)
        self.assertEqual(bridge.runState, "running")
        self.assertEqual(bridge.elapsedText, "02:36:00")
        self.assertEqual(bridge.selectedTask["taskId"], 5)
        self.assertFalse(bridge.approvalPending)
        self.assertEqual(bridge.toast, "")
        self.assertEqual(bridge.goalTitle, "完善 Cartograph 项目并通过所有测试")
        self.assertEqual((bridge.maxHours, bridge.retries, bridge.budget, bridge.autoFinish), (8, 3, 10, True))
        self.assertTrue(all(spy.count() == 1 for spy in notifications))
        self.assertTrue(bridge._elapsed_timer.isActive())
        self.assertFalse(bridge._toast_timer.isActive())

    def test_parent_ownership(self):
        parent = QObject()
        bridge = DemoBridge(parent)
        self.assertIs(bridge.parent(), parent)
        self.assertIs(bridge.tasks.parent(), bridge)
        self.assertIs(bridge.activities.parent(), bridge)
        bridge._elapsed_timer.stop()
        bridge.deleteLater()
        parent.deleteLater()


if __name__ == "__main__":
    unittest.main()
