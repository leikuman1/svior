"""Native Qt interaction tests. No model, network or desktop session required."""
from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPlainTextEdit, QPushButton

from svior.config import SviorConfig
from svior.desktop.bridge import DesktopBridge
from svior.desktop.window import SviorWindow


@pytest.fixture(scope="module")
def qt():
    instance = QApplication.instance() or QApplication([])
    instance.setQuitOnLastWindowClosed(False)
    return instance


def until(qt, condition, timeout=3000):
    deadline = time.monotonic() + timeout / 1000
    while not condition() and time.monotonic() < deadline:
        qt.processEvents()
        QTest.qWait(10)
    assert condition(), "Qt operation timed out"


class FakeApp:
    def __init__(self):
        self.config = SviorConfig()
        self.config.llm.api_key = "private-existing-key"
        self.data_dir = Path(".")
        self.running = False
        self.calls = []
        self.tasks = []
        self.memories = []
        self.messages = []
        self.thread = threading.get_ident()
        self.polls = 0
        self.bindings = []
        self.proposals = []
        self.config.embedding.api_key = "private-embedding-key"
        self.config.planner.api_key = "private-planner-key"

    async def start(self):
        await asyncio.sleep(0.02)
        self.running = True

    async def stop(self):
        await asyncio.sleep(0.02)
        self.running = False
        self.calls.append(("stop",))

    async def snapshot(self):
        self.polls += 1
        return {"status": {"running": self.running, "components": {}}, "tasks": list(self.tasks), "events": [], "messages": list(self.messages), "memories": list(self.memories), "approvals": [], "napcat_status": "disabled", "identity": {"id": "persistent-test-agent", "name": "svior", "owner_id": "owner", "bindings": list(self.bindings)}, "context": {"history_turns": 4, "preferences": [{"content": "中文", "meta": {"source": "local"}}]}, "exploration": {"enabled": False, "proposals": list(self.proposals), "budget": {}}, "embedding": {"state": "ready", "model": "test-embed"}}

    async def create_task(self, goal, title="", acceptance=None):
        await asyncio.sleep(0.04)
        self.calls.append(("create_task", goal, title, acceptance, threading.get_ident()))
        self.tasks.append({"id": "task-test", "goal": goal, "title": title, "acceptance": acceptance, "state": "queued"})

    async def chat(self, text):
        self.calls.append(("chat", text))
        self.messages.append({"ts": 1, "direction": "in", "text": text})

    async def add_memory(self, content, layer="preference"):
        self.calls.append(("add_memory", content, layer))
        self.memories.append({"id": "mem-test", "content": content, "layer": layer})

    async def revoke_memory(self, memory_id):
        self.calls.append(("revoke_memory", memory_id))
        self.memories = []

    async def task_details(self, task_id):
        await asyncio.sleep(0.04)
        self.calls.append(("task_details", task_id, threading.get_ident()))
        return {"phase": "reviewer", "stages": [{"role": "planner", "output": "规划证据 private-embedding-key"}], "task": {"id": task_id}}

    async def bind_identity(self, channel, external_id, principal):
        self.calls.append(("bind_identity", channel, external_id, principal, threading.get_ident()))
        self.bindings.append({"channel": channel, "external_id": external_id, "principal": principal})

    async def unbind_identity(self, channel, external_id):
        self.calls.append(("unbind_identity", channel, external_id))
        self.bindings = []

    async def propose_exploration(self):
        await asyncio.sleep(0.04)
        self.calls.append(("propose_exploration", threading.get_ident()))
        self.proposals.append({"id": "explore-test", "status": "pending", "proposal": {"question": "如何改善本地检索？", "hypothesis": "独立向量模型有帮助", "experiment": "离线比较", "acceptance": ["有可核验依据"]}})

    async def approve_exploration(self, proposal_id):
        self.calls.append(("approve_exploration", proposal_id))
        self.proposals[0]["status"] = "running"

    async def reject_exploration(self, proposal_id):
        self.calls.append(("reject_exploration", proposal_id))
        self.proposals[0]["status"] = "rejected"

    async def save_settings(self, settings):
        self.calls.append(("save_settings", settings))
        return {"ok": True, "restart_required": True}


@pytest.fixture
def window(qt):
    created = []
    def factory():
        app = FakeApp()
        created.append(app)
        return app
    bridge = DesktopBridge(factory)
    view = SviorWindow(bridge, SviorConfig())
    view.show()
    until(qt, lambda: bridge.worker.accepting.is_set())
    bridge.poll()
    until(qt, lambda: view._ready)
    yield view, created[0]
    view.close()
    until(qt, lambda: not bridge.worker.isRunning())
    qt.processEvents()
    assert not view.isVisible()
    view.deleteLater()
    qt.processEvents()


def test_create_form_navigation_and_worker_thread(qt, window):
    view, facade = window
    assert not view.create_button.isEnabled()
    view.goal_input.setPlainText("整理项目的交付说明")
    view.task_title.setText("交付说明")
    view.acceptance_input.setText("包含验证结果；列出未完成项")
    assert view.create_button.isEnabled()
    QTest.mouseClick(view.create_button, Qt.MouseButton.LeftButton)
    assert not view.create_button.isEnabled()
    # Switching pages remains immediate while a facade call is in flight.
    QTest.mouseClick(view.nav_buttons[1], Qt.MouseButton.LeftButton)
    assert view.pages.currentIndex() == 1
    until(qt, lambda: view.task_list.count() == 1)
    assert facade.calls[0][:4] == ("create_task", "整理项目的交付说明", "交付说明", ["包含验证结果", "列出未完成项"])
    assert facade.calls[0][4] == facade.thread != threading.get_ident()
    assert not view.goal_input.toPlainText()
    QTest.mouseClick(view.nav_buttons[0], Qt.MouseButton.LeftButton)
    assert "整理项目的交付说明" in view.task_detail.toPlainText()
    assert view.cancel_button.isEnabled()


def test_chat_memory_search_revoke_and_settings(qt, window):
    view, facade = window
    view.switch_page(1)
    view.chat_input.setPlainText("你好")
    QTest.mouseClick(view.send_button, Qt.MouseButton.LeftButton)
    until(qt, lambda: view.message_list.count() == 1)
    assert not view.chat_input.toPlainText()
    view.switch_page(2)
    view.memory_input.setPlainText("偏好中文回复")
    QTest.mouseClick(view.add_memory_button, Qt.MouseButton.LeftButton)
    until(qt, lambda: view.memory_list.count() == 1)
    view.memory_search.setText("不存在的词")
    assert view.memory_list.count() == 0
    view.memory_search.clear()
    view.memory_list.setCurrentRow(0)
    QTest.mouseClick(view.revoke_button, Qt.MouseButton.LeftButton)
    until(qt, lambda: view.memory_list.count() == 0)
    view.switch_page(3)
    assert view.api_key.text() == ""
    view.api_key.setText("new-typed-secret")
    QTest.mouseClick(view.save_button, Qt.MouseButton.LeftButton)
    until(qt, lambda: "重启" in view.notice.text())
    assert view.api_key.text() == ""
    assert facade.calls[-1][1]["llm"]["api_key"] == "new-typed-secret"
    QTest.mouseClick(view.save_button, Qt.MouseButton.LeftButton)
    until(qt, lambda: len([c for c in facade.calls if c[0] == "save_settings"]) == 2)
    assert "api_key" not in facade.calls[-1][1]["llm"]


def test_snapshot_lists_bounded_deduplicated_and_credentials_redacted(qt, window):
    view, facade = window
    snapshot = {"status": {"running": True}, "events": [
        {"id": i, "ts": i, "kind": "log", "payload": {"text": "private-existing-key"}} for i in range(900)
    ], "messages": [{"ts": i, "direction": "out", "text": str(i)} for i in range(650)]}
    view.apply_snapshot(snapshot)
    view.apply_snapshot(snapshot)
    assert view.event_list.count() == 500
    assert view.message_list.count() == 500
    assert "private-existing-key" not in view.event_list.item(0).text()
    view.event_list.verticalScrollBar().setValue(0)
    view.apply_snapshot({"status": {"running": True}, "events": [{"id": 901, "kind": "log", "ts": 901, "payload": {}}]})
    assert view.event_list.count() == 500
    assert view.event_list.verticalScrollBar().value() == 0


def test_full_approval_inspection_and_resolution(qt, window):
    view, facade = window
    decisions = []
    async def resolve(request_id, allow):
        await asyncio.sleep(0.04)
        decisions.append((request_id, allow))
        return True
    facade.resolve_approval = resolve
    full_command = "python -c '" + ("print(1);" * 1500) + "' # END-COMMAND"
    view.apply_snapshot({"status": {"running": True}, "approvals": [{"id": "approval-test", "summary": "执行命令", "detail": full_command}]})
    request = view.approval_container.findChild(QPlainTextEdit)
    assert request.toPlainText() == full_command
    inspect = next(b for b in view.approval_container.findChildren(QPushButton) if b.text() == "查看完整请求")
    QTest.mouseClick(inspect, Qt.MouseButton.LeftButton)
    assert not request.isHidden()
    allow = next(b for b in view.approval_container.findChildren(QPushButton) if b.text() == "允许")
    QTest.mouseClick(allow, Qt.MouseButton.LeftButton)
    # A periodic snapshot can remove a resolved request before its completion
    # acknowledgement reaches the GUI. The acknowledgement must remain safe.
    view.apply_snapshot({"status": {"running": True}, "approvals": []})
    qt.processEvents()
    until(qt, lambda: bool(decisions) and not view._pending)
    assert decisions == [("approval-test", True)]


def test_close_during_start_does_not_block_gui(qt):
    apps = []
    class SlowApp(FakeApp):
        async def start(self):
            await asyncio.sleep(30)
    def factory():
        app = SlowApp()
        apps.append(app)
        return app
    bridge = DesktopBridge(factory)
    view = SviorWindow(bridge, SviorConfig())
    view.show()
    until(qt, lambda: bool(apps))
    started = time.monotonic()
    view.close()
    assert time.monotonic() - started < 0.1
    until(qt, lambda: not bridge.worker.isRunning())
    until(qt, lambda: not view.isVisible())
    assert ("stop",) in apps[0].calls
    view.deleteLater()


def test_failed_submission_restores_form(qt, window):
    view, facade = window
    async def failing(*args):
        raise ValueError("失败 private-existing-key")
    facade.create_task = failing
    view.goal_input.setPlainText("保留这个目标")
    QTest.mouseClick(view.create_button, Qt.MouseButton.LeftButton)
    until(qt, lambda: "操作未完成" in view.notice.text())
    assert view.create_button.isEnabled()
    assert view.goal_input.toPlainText() == "保留这个目标"
    assert "private-existing-key" not in view.notice.text()


def test_identity_explicit_private_binding_and_context(qt, window):
    view, facade = window
    view.switch_page(4)
    assert "persistent-test-agent" in view.identity_summary.text()
    assert "常驻偏好：1 条" in view.context_summary.text()
    assert "ready" in view.embedding_status.text()
    view.qq_owner_input.setText("g:123456")
    QTest.mouseClick(view.bind_owner_button, Qt.MouseButton.LeftButton)
    assert "不支持群聊" in view.notice.text()
    assert not facade.bindings
    view.qq_owner_input.setText("123456789")
    QTest.mouseClick(view.bind_owner_button, Qt.MouseButton.LeftButton)
    until(qt, lambda: view.binding_list.count() == 1)
    call = next(c for c in facade.calls if c[0] == "bind_identity")
    assert call[1:4] == ("qq", "123456789", "owner")
    assert call[4] != threading.get_ident()
    QTest.mouseClick(view.unbind_owner_button, Qt.MouseButton.LeftButton)
    until(qt, lambda: view.binding_list.count() == 0)


def test_exploration_review_and_nonblocking_navigation(qt, window):
    view, facade = window
    view.switch_page(5)
    assert not view.exploration_enabled.isChecked()
    assert not view.approve_proposal_button.isEnabled()
    view.exploration_goal.setPlainText("保留正在编辑的探索目标")
    QTest.mouseClick(view.propose_button, Qt.MouseButton.LeftButton)
    QTest.mouseClick(view.nav_buttons[4], Qt.MouseButton.LeftButton)
    assert view.pages.currentIndex() == 4
    until(qt, lambda: view.proposal_list.count() == 1)
    assert view.exploration_goal.toPlainText() == "保留正在编辑的探索目标"
    view.switch_page(5)
    assert "独立向量模型有帮助" in view.proposal_detail.toPlainText()
    QTest.mouseClick(view.approve_proposal_button, Qt.MouseButton.LeftButton)
    until(qt, lambda: any(c[0] == "approve_exploration" for c in facade.calls) and not view._pending)
    assert not view.approve_proposal_button.isEnabled()
    facade.proposals[0]["status"] = "pending"
    view.bridge.poll()
    until(qt, lambda: view.reject_proposal_button.isEnabled())
    QTest.mouseClick(view.reject_proposal_button, Qt.MouseButton.LeftButton)
    until(qt, lambda: any(c[0] == "reject_exploration" for c in facade.calls))


def test_hub_settings_and_governance_preserve_sensitive_defaults(qt, window):
    view, facade = window
    view.switch_page(3)
    assert not view.embedding_key.text()
    view.embedding_base.setText("https://embed.example.test/v1")
    view.embedding_model.setText("embed-independent")
    view.embedding_key.setText("new-embedding-secret")
    view.identity_name.setText("小司")
    view.context_recent.setValue(20)
    view.role_models["reviewer"].setText("review-model")
    QTest.mouseClick(view.save_button, Qt.MouseButton.LeftButton)
    until(qt, lambda: any(c[0] == "save_settings" for c in facade.calls) and not view._pending)
    patch = facade.calls[-1][1]
    assert patch["embedding"]["api_key"] == "new-embedding-secret"
    assert patch["context"]["recent_turns"] == 20
    assert patch["identity"]["name"] == "小司"
    assert patch["reviewer"] == {"model": "review-model"}
    assert not view.embedding_key.text()
    assert "重启" in view.notice.text()
    view.switch_page(6)
    view.rule_scope.setCurrentIndex(view.rule_scope.findData("session:local"))
    view.rule_tools["bash"].setChecked(False)
    view.rule_knowledge.setText("project-docs, explicit-owner-notes")
    QTest.mouseClick(view.save_rule_button, Qt.MouseButton.LeftButton)
    until(qt, lambda: len([c for c in facade.calls if c[0] == "save_settings"]) == 2)
    rule = facade.calls[-1][1]["governance"]["rules"][0]
    assert rule["match"] == "session:local"
    assert "bash" in rule["approval_tools"]
    assert "bash" not in rule["allowed_tools"]
    assert rule["knowledge_scopes"] == ["project-docs", "explicit-owner-notes"]


def test_snapshot_diff_keeps_row_identity_and_drafts(qt, window):
    view, facade = window
    view.identity_name.setText("未保存名称")
    view.exploration_goal.setPlainText("未保存章程")
    first = {"status": {"running": True}, "tasks": [{"id": "one", "goal": "目标", "state": "queued"}], "task_details": {"one": {"active_role": "reviewer", "stages": [{"role": "planner", "result": "计划依据"}]}}, "agents": {"reviewer": {"model": "check-model"}}}
    view.apply_snapshot(first)
    original = view.task_list.item(0)
    first["tasks"] = [{"id": "one", "goal": "目标", "state": "reviewing"}]
    view.apply_snapshot(first)
    assert view.task_list.item(0) is original
    assert "reviewer" in view.task_detail.toPlainText()
    assert "计划依据" in view.task_detail.toPlainText()
    assert view.identity_name.text() == "未保存名称"
    assert view.exploration_goal.toPlainText() == "未保存章程"
    assert view.poll_timer.interval() <= 700


def test_exploration_facade_rejection_restores_controls(qt, window):
    view, facade = window
    async def denied():
        return {"ok": False, "error": "探索预算不足 private-embedding-key"}
    facade.propose_exploration = denied
    QTest.mouseClick(view.propose_button, Qt.MouseButton.LeftButton)
    until(qt, lambda: "操作未完成" in view.notice.text())
    assert "探索预算不足" in view.notice.text()
    assert "private-embedding-key" not in view.notice.text()
    assert view.propose_button.isEnabled()
    assert view.proposal_list.count() == 0


def test_selected_task_details_async_one_inflight_and_terminal_cache(qt, window):
    view, facade = window
    facade.tasks = [{"id": "active-detail", "goal": "查看协作阶段", "state": "executing"}]
    view.bridge.poll()
    until(qt, lambda: view._details_request is not None)
    request = view._details_request
    for _ in range(5):
        view._refresh_task_details()
    assert view._details_request == request
    view.switch_page(4)
    assert view.pages.currentIndex() == 4
    until(qt, lambda: any(c[0] == "task_details" for c in facade.calls) and view._details_request is None)
    assert "reviewer" in view.task_detail.toPlainText()
    assert "规划证据" in view.task_detail.toPlainText()
    assert "private-embedding-key" not in view.task_detail.toPlainText()
    assert next(c for c in facade.calls if c[0] == "task_details")[2] != threading.get_ident()
    facade.tasks = [dict(facade.tasks[0], state="accepted")]
    view.bridge.poll()
    until(qt, lambda: view._tasks[0]["state"] == "accepted")
    view._refresh_task_details()
    until(qt, lambda: view._details_request is None)
    count = len([c for c in facade.calls if c[0] == "task_details"])
    view._refresh_task_details()
    qt.processEvents()
    assert len([c for c in facade.calls if c[0] == "task_details"]) == count


def test_worker_config_redacts_all_role_and_embedding_keys(qt):
    received = []
    bridge = DesktopBridge(FakeApp)
    bridge.ready.connect(received.append)
    bridge.start()
    try:
        until(qt, lambda: bool(received))
        config = received[0]
        assert "api_key" not in config["embedding"]
        assert "api_key" not in config["planner"]
        assert config["embedding"]["api_key_configured"]
        assert config["planner"]["api_key_configured"]
        assert "private-embedding-key" in bridge.worker.secrets
        assert "private-planner-key" in bridge.worker.secrets
    finally:
        bridge.shutdown()
        until(qt, lambda: not bridge.worker.isRunning())
