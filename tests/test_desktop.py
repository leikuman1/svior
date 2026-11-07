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

    async def start(self):
        await asyncio.sleep(0.02)
        self.running = True

    async def stop(self):
        await asyncio.sleep(0.02)
        self.running = False
        self.calls.append(("stop",))

    async def snapshot(self):
        self.polls += 1
        return {"status": {"running": self.running, "components": {}}, "tasks": list(self.tasks), "events": [], "messages": list(self.messages), "memories": list(self.memories), "approvals": [], "napcat_status": "disabled"}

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
