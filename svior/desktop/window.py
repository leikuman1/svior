"""Responsive QWidget shell for svior's local application facade."""
from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
import re
from collections import deque
from datetime import datetime
from typing import Any

from shiboken6 import isValid
from PySide6.QtCore import Qt, QTimer, Slot
from PySide6.QtGui import QCloseEvent, QFontDatabase
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QFileDialog,
    QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMainWindow, QPlainTextEdit, QPushButton, QScrollArea,
    QSizePolicy, QSplitter, QStackedWidget, QVBoxLayout, QWidget,
)

from .bridge import DesktopBridge
from .hub import HubPages, sync_rows

STYLES = """
QWidget { font-family: 'Microsoft YaHei UI', 'Microsoft YaHei', 'Segoe UI';
    font-size: 13px; color: #243934; }
QMainWindow, QWidget#shell { background: #f4f6f1; }
QFrame#sidebar { background: #e7eee7; border-right: 1px solid #d7e1d9; }
QLabel#brand { font-size: 29px; font-weight: 700; letter-spacing: 2px; color: #285b4a; }
QLabel#pageTitle { font-size: 26px; font-weight: 700; }
QLabel#sectionTitle { font-size: 15px; font-weight: 600; }
QLabel#muted { color: #657970; }
QLabel#notice { background: #e6eee6; border: 1px solid #cddcce; border-radius: 7px;
    padding: 9px 12px; color: #355e48; }
QLabel#notice[error='true'] { color: #924631; background: #fff0e9; border-color: #edcdbf; }
QFrame#card { background: #ffffff; border: 1px solid #dce4db; border-radius: 10px; }
QPushButton { background: #fff; border: 1px solid #cbd9cf; border-radius: 6px;
    padding: 8px 14px; min-height: 19px; }
QPushButton:hover { background: #ecf3ec; border-color: #7c9f89; }
QPushButton:pressed { background: #d9e8db; }
QPushButton:disabled { color: #8f9b94; background: #f0f2ef; border-color: #e1e6df; }
QPushButton#primary { background: #31694f; color: white; border-color: #31694f; font-weight: 600; }
QPushButton#primary:hover { background: #275940; }
QPushButton#primary:disabled { background: #a5b8aa; border-color: #a5b8aa; }
QPushButton#nav { text-align: left; padding: 12px 16px; border: none; background: transparent; }
QPushButton#nav:checked { background: #d2e2d3; color: #235a40; font-weight: 600; }
QPushButton#nav:hover { background: #dce8dc; }
QLineEdit, QPlainTextEdit, QListWidget, QComboBox { background: #fff;
    border: 1px solid #d2ded3; border-radius: 6px; padding: 7px; selection-background-color: #d5e7d7;
    selection-color: #204a37; }
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus { border-color: #4c8661; }
QListWidget { padding: 3px; }
QListWidget::item { padding: 9px; border-bottom: 1px solid #edf1eb; }
QListWidget::item:selected { background: #e1eee0; color: #244a35; border-radius: 5px; }
QListWidget::item:hover { background: #f0f5ed; }
QScrollArea { border: none; background: transparent; }
QScrollBar:vertical { width: 10px; background: transparent; margin: 3px 0; }
QScrollBar::handle:vertical { background: #c4d1c5; border-radius: 4px; min-height: 28px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QSplitter::handle { background: transparent; }
QCheckBox { spacing: 8px; padding: 5px 0; }
QToolTip { background: #fff; color: #243934; border: 1px solid #cbd9cf; padding: 5px; }
"""
STATE_NAMES = {
    "created": "已创建", "planned": "已规划", "queued": "排队中", "leased": "已认领",
    "executing": "执行中", "reviewing": "验收中", "delivered": "已交付", "accepted": "已验收",
    "rework": "返工中", "failed": "失败", "cancelled": "已取消", "takeover": "人工接管",
}
LAYER_NAMES = {"preference": "常驻偏好", "task_summary": "任务摘要", "session_text": "会话全文", "semantic_fact": "语义事实"}
TERMINAL = {"accepted", "failed", "cancelled", "takeover"}


def label(text: str, name: str = "", wrap: bool = False) -> QLabel:
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(wrap)
    if name:
        widget.setObjectName(name)
    return widget


def button(text: str, callback=None, primary: bool = False) -> QPushButton:
    widget = QPushButton(text)
    if primary:
        widget.setObjectName("primary")
    if callback:
        widget.clicked.connect(callback)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    return widget


def card(title: str) -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(16, 15, 16, 15)
    layout.setSpacing(10)
    layout.addWidget(label(title, "sectionTitle"))
    return frame, layout


def editor(placeholder: str, height: int = 80) -> QPlainTextEdit:
    widget = QPlainTextEdit()
    widget.setPlaceholderText(placeholder)
    widget.setMinimumHeight(height)
    widget.setMaximumHeight(height + 35)
    return widget


def scroll(widget: QWidget) -> QScrollArea:
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setWidget(widget)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    return area


def timestamp(value: Any) -> str:
    try:
        return datetime.fromtimestamp(float(value)).strftime("%H:%M:%S")
    except (ValueError, TypeError, OverflowError, OSError):
        return str(value or "")[:20]


class SviorWindow(HubPages, QMainWindow):
    def __init__(self, bridge: DesktopBridge, config: Any, *, autostart: bool = True):
        super().__init__()
        # The offscreen Qt platform on Windows does not discover OS fonts.
        # Native Windows sessions discover them normally and skip this branch.
        if os.name == "nt" and not QFontDatabase.families():
            font_path = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "msyh.ttc"
            if font_path.is_file():
                QFontDatabase.addApplicationFont(str(font_path))
        self.bridge = bridge
        self.setWindowTitle("svior · 个人智能体中枢")
        self.resize(1280, 840)
        # The initial desktop size exceeds 1100×720; the smaller minimum lets
        # Windows display scaling and narrow screens retain a usable layout.
        self.setMinimumSize(850, 620)
        self.setStyleSheet(STYLES)
        self._closing = False
        self._stopped = False
        self._ready = False
        self._tasks: list[dict] = []
        self._task_details: dict = {}
        self._details_request: tuple[str, str] | None = None
        self._details_selected: str | None = None
        self._details_versions: dict[str, tuple] = {}
        self._agents: dict = {}
        self._config_loaded = False
        self._proposals: list[dict] = []
        self._bindings: list[dict] = []
        self._memories: list[dict] = []
        self._approval_cache: list[dict] | None = None
        self._event_keys: deque = deque(maxlen=1000)
        self._event_seen: set = set()
        self._message_keys: deque = deque(maxlen=1000)
        self._message_seen: set = set()
        self._pending: dict[str, tuple[QPushButton, str, Any]] = {}
        self._build()
        self._load_config(dataclasses.asdict(config) if dataclasses.is_dataclass(config) else config)
        self._update_enabled()
        bridge.ready.connect(self._load_config)
        bridge.snapshot.connect(self.apply_snapshot)
        bridge.completed.connect(self._completed)
        bridge.failed.connect(self._failed)
        bridge.stopped.connect(self._on_stopped)
        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(700)
        self.poll_timer.timeout.connect(bridge.poll)
        self.poll_timer.start()
        self.details_timer = QTimer(self)
        self.details_timer.setInterval(1400)
        self.details_timer.timeout.connect(self._refresh_task_details)
        self.details_timer.start()
        if autostart:
            bridge.start()

    def _build(self) -> None:
        shell = QWidget()
        shell.setObjectName("shell")
        self.setCentralWidget(shell)
        root = QHBoxLayout(shell)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(172)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(18, 26, 18, 20)
        side.setSpacing(9)
        side.addWidget(label("svior", "brand"))
        side.addWidget(label("个人智能体中枢", "muted"))
        side.addSpacing(27)
        self.nav_buttons = []
        self.pages = QStackedWidget()
        for index, text in enumerate(("工作台", "对话", "记忆", "设置", "身份与上下文", "自主探索", "工具与权限")):
            nav = button(text, lambda checked=False, i=index: self.switch_page(i))
            nav.setObjectName("nav")
            nav.setCheckable(True)
            nav.setAccessibleName(f"打开{text}")
            self.nav_buttons.append(nav)
            side.addWidget(nav)
        side.addStretch()
        self.runtime_status = label("正在启动…", "muted", True)
        self.channel_status = label("QQ · 等待状态", "muted", True)
        side.addWidget(self.runtime_status)
        side.addWidget(self.channel_status)
        side.addSpacing(10)
        side.addWidget(label("任务有边界\n每一步都有记录", "muted", True))
        root.addWidget(sidebar)
        main = QVBoxLayout()
        main.setContentsMargins(24, 23, 24, 20)
        main.setSpacing(14)
        header = QHBoxLayout()
        self.page_title = label("工作台", "pageTitle")
        header.addWidget(self.page_title)
        header.addStretch()
        self.export_button = button("导出运行记录", self._export)
        header.addWidget(self.export_button)
        main.addLayout(header)
        self.notice = label("正在连接本地运行时，启动期间仍可浏览页面。", "notice", True)
        self.notice.setAccessibleName("操作状态")
        main.addWidget(self.notice)
        self.pages.addWidget(self._workbench())
        self.pages.addWidget(self._chat_page())
        self.pages.addWidget(self._memory_page())
        self.pages.addWidget(self._settings_page())
        self.pages.addWidget(self._identity_page())
        self.pages.addWidget(self._exploration_page())
        self.pages.addWidget(self._governance_page())
        main.addWidget(self.pages, 1)
        root.addLayout(main, 1)
        self.switch_page(0)

    def _workbench(self) -> QWidget:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)
        create, create_layout = card("交给 svior 一个目标")
        self.task_title = QLineEdit()
        self.task_title.setPlaceholderText("任务名称（选填）")
        self.task_title.setAccessibleName("任务名称")
        self.goal_input = editor("描述要完成的目标、上下文和期望交付…", 72)
        self.goal_input.setAccessibleName("任务目标")
        self.acceptance_input = QLineEdit()
        self.acceptance_input.setPlaceholderText("验收标准（选填，多条请用分号分隔）")
        self.acceptance_input.setAccessibleName("验收标准")
        create_layout.addWidget(self.task_title)
        create_layout.addWidget(self.goal_input)
        row = QHBoxLayout()
        row.addWidget(self.acceptance_input, 1)
        self.create_button = button("创建任务", self._create_task, True)
        self.create_button.setEnabled(False)
        row.addWidget(self.create_button)
        create_layout.addLayout(row)
        self.goal_input.textChanged.connect(self._update_enabled)
        layout.addWidget(create)
        middle = QSplitter(Qt.Orientation.Horizontal)
        middle.setChildrenCollapsible(False)
        tasks, tasks_layout = card("任务")
        self.task_list = QListWidget()
        self.task_list.setAccessibleName("任务列表")
        self.task_list.currentItemChanged.connect(self._select_task)
        tasks_layout.addWidget(self.task_list)
        self.task_empty = label("暂无任务。从上方目标开始。", "muted", True)
        tasks_layout.addWidget(self.task_empty)
        detail, detail_layout = card("任务详情")
        self.task_detail = QPlainTextEdit()
        self.task_detail.setReadOnly(True)
        self.task_detail.setPlaceholderText("选择任务查看目标、验收标准和交付结果。")
        self.task_detail.setAccessibleName("任务详情")
        detail_layout.addWidget(self.task_detail)
        actions = QHBoxLayout()
        self.cancel_button = button("取消任务", lambda: self._task_action("cancel_task", self.cancel_button))
        self.takeover_button = button("人工接管", lambda: self._task_action("takeover_task", self.takeover_button))
        self.cancel_button.setEnabled(False)
        self.takeover_button.setEnabled(False)
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.takeover_button)
        actions.addStretch()
        detail_layout.addLayout(actions)
        middle.addWidget(tasks)
        middle.addWidget(detail)
        middle.setSizes([300, 520])
        middle.setMinimumHeight(220)
        layout.addWidget(middle)
        approvals, approvals_layout = card("待确认事项")
        self.approval_empty = label("暂无待确认事项。需要授权时会在这里出现。", "muted", True)
        approvals_layout.addWidget(self.approval_empty)
        self.approval_container = QWidget()
        self.approval_layout = QVBoxLayout(self.approval_container)
        self.approval_layout.setContentsMargins(0, 0, 0, 0)
        approvals_layout.addWidget(self.approval_container)
        layout.addWidget(approvals)
        events, events_layout = card("运行记录")
        self.event_list = QListWidget()
        self.event_list.setAccessibleName("运行记录")
        self.event_list.setMinimumHeight(160)
        self.event_list.setMaximumHeight(260)
        self.event_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.event_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        events_layout.addWidget(label("最近 500 条 · 自动更新 · 可导出完整记录", "muted"))
        events_layout.addWidget(self.event_list)
        layout.addWidget(events)
        layout.addStretch()
        return scroll(content)

    def _chat_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(label("在本地继续对话。长时工作可在工作台中创建任务。", "muted", True))
        self.message_list = QListWidget()
        self.message_list.setWordWrap(True)
        self.message_list.setAccessibleName("本地对话记录")
        self.message_list.setSpacing(5)
        layout.addWidget(self.message_list, 1)
        self.chat_empty = label("还没有对话，写下你的第一条消息。", "muted", True)
        layout.addWidget(self.chat_empty)
        self.chat_input = editor("输入消息…", 95)
        self.chat_input.setAccessibleName("对话消息")
        layout.addWidget(self.chat_input)
        row = QHBoxLayout()
        row.addWidget(label("消息保存在本地运行时中", "muted"))
        row.addStretch()
        self.send_button = button("发送消息", self._send_chat, True)
        self.send_button.setEnabled(False)
        self.chat_input.textChanged.connect(self._update_enabled)
        row.addWidget(self.send_button)
        layout.addLayout(row)
        return page

    def _memory_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(label("保存值得长期记住的信息，也可以随时撤销。", "muted", True))
        add, add_layout = card("添加记忆")
        self.memory_input = editor("例如：我偏好简洁的中文回复，并保留关键依据。", 90)
        self.memory_input.setAccessibleName("记忆内容")
        add_layout.addWidget(self.memory_input)
        row = QHBoxLayout()
        self.memory_layer = QComboBox()
        for key, name in LAYER_NAMES.items():
            self.memory_layer.addItem(name, key)
        self.memory_layer.setAccessibleName("记忆层级")
        row.addWidget(self.memory_layer)
        row.addStretch()
        self.add_memory_button = button("保存记忆", self._add_memory, True)
        self.add_memory_button.setEnabled(False)
        self.memory_input.textChanged.connect(self._update_enabled)
        row.addWidget(self.add_memory_button)
        add_layout.addLayout(row)
        layout.addWidget(add)
        self.memory_search = QLineEdit()
        self.memory_search.setPlaceholderText("搜索记忆内容或层级…")
        self.memory_search.setClearButtonEnabled(True)
        self.memory_search.setAccessibleName("搜索记忆")
        self.memory_search.textChanged.connect(self._render_memories)
        layout.addWidget(self.memory_search)
        self.memory_list = QListWidget()
        self.memory_list.setWordWrap(True)
        self.memory_list.setAccessibleName("记忆列表")
        self.memory_list.currentItemChanged.connect(self._update_enabled)
        layout.addWidget(self.memory_list, 1)
        self.memory_empty = label("暂无记忆。", "muted", True)
        layout.addWidget(self.memory_empty)
        self.revoke_button = button("撤销选中记忆", self._revoke_memory)
        self.revoke_button.setEnabled(False)
        layout.addWidget(self.revoke_button, 0, Qt.AlignmentFlag.AlignRight)
        return page

    def _settings_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(15)
        model, model_layout = card("模型连接")
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.api_base = QLineEdit()
        self.api_model = QLineEdit()
        self.api_key = QLineEdit()
        self.api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key.setPlaceholderText("留空保留已有密钥；仅显示本次输入")
        form.addRow("API 地址", self.api_base)
        form.addRow("模型名称", self.api_model)
        form.addRow("API 密钥", self.api_key)
        model_layout.addLayout(form)
        model_layout.addWidget(label("密钥以密码模式输入，不会回填已有值。配置保存在本机，请妥善保护配置文件。", "muted", True))
        layout.addWidget(model)
        self._hub_settings(layout)
        napcat, nap_layout = card("可选外部渠道 · QQ / NapCat")
        self.napcat_enabled = QCheckBox("启用 QQ 连接")
        nap_layout.addWidget(self.napcat_enabled)
        nap_form = QFormLayout()
        nap_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.napcat_ws = QLineEdit()
        self.napcat_token = QLineEdit()
        self.napcat_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.napcat_token.setPlaceholderText("留空保留已有 Token")
        self.napcat_admins = QLineEdit()
        self.napcat_admins.setPlaceholderText("管理员 QQ 号，多个用逗号分隔")
        self.napcat_groups = QLineEdit()
        self.napcat_groups.setPlaceholderText("群号，多个用逗号分隔；留空拒绝所有群")
        self.napcat_private = QCheckBox("允许私聊用户发送消息")
        nap_form.addRow("WebSocket", self.napcat_ws)
        nap_form.addRow("连接 Token", self.napcat_token)
        nap_form.addRow("管理员用户", self.napcat_admins)
        nap_form.addRow("允许群组", self.napcat_groups)
        nap_form.addRow("私聊用户", self.napcat_private)
        nap_layout.addLayout(nap_form)
        self.napcat_enabled.toggled.connect(lambda enabled: [w.setEnabled(enabled) for w in (self.napcat_ws, self.napcat_token, self.napcat_admins, self.napcat_groups, self.napcat_private)])
        layout.addWidget(napcat)
        row = QHBoxLayout()
        row.addWidget(label("保存后重启 svior 生效", "muted"))
        row.addStretch()
        self.save_button = button("保存设置", self._save_settings, True)
        row.addWidget(self.save_button)
        layout.addLayout(row)
        layout.addStretch()
        return scroll(page)

    @Slot(int)
    def switch_page(self, index: int) -> None:
        self.pages.setCurrentIndex(index)
        names = ("工作台", "对话", "记忆", "设置", "身份与上下文", "自主探索", "工具与权限")
        self.page_title.setText(names[index])
        for i, nav in enumerate(self.nav_buttons):
            nav.setChecked(i == index)

    @Slot(dict)
    def _load_config(self, config: dict) -> None:
        # A late worker-ready signal must never replace text already being edited.
        if self._config_loaded:
            return
        self._config_loaded = True
        self._load_hub_config(config)
        llm, nap = config.get("llm", {}), config.get("napcat", {})
        self.api_base.setText(llm.get("base_url", ""))
        self.api_model.setText(llm.get("model", ""))
        self.napcat_ws.setText(nap.get("ws_url", ""))
        self.napcat_admins.setText(", ".join(nap.get("admin_users", [])))
        self.napcat_groups.setText(", ".join(nap.get("allowed_groups", [])))
        self.napcat_private.setChecked(nap.get("allow_private", True))
        enabled = bool(nap.get("enabled", False))
        self.napcat_enabled.setChecked(enabled)
        for field in (self.napcat_ws, self.napcat_token, self.napcat_admins, self.napcat_groups, self.napcat_private):
            field.setEnabled(enabled)

    def _notify(self, text: str, error: bool = False) -> None:
        self.notice.setText(text)
        self.notice.setProperty("error", error)
        self.notice.style().unpolish(self.notice)
        self.notice.style().polish(self.notice)

    def _update_enabled(self, *_args) -> None:
        if not hasattr(self, "revoke_button"):
            return
        pending_buttons = {entry[0] for entry in self._pending.values()}
        for control, has_input in (
            (self.create_button, self.goal_input.toPlainText().strip()),
            (self.send_button, self.chat_input.toPlainText().strip()),
            (self.add_memory_button, self.memory_input.toPlainText().strip()),
            (self.revoke_button, self.memory_list.currentItem()),
        ):
            control.setEnabled(self._ready and bool(has_input) and control not in pending_buttons)
        self.save_button.setEnabled(self._ready and self.save_button not in pending_buttons)
        self.export_button.setEnabled(self._ready and self.export_button not in pending_buttons)
        self._hub_enabled(pending_buttons)
        selected = self._selected_task()
        enabled = self._ready and selected is not None and selected.get("state") not in TERMINAL
        for control in (self.cancel_button, self.takeover_button):
            control.setEnabled(enabled and control not in pending_buttons)

    def _invoke(self, method: str, control: QPushButton, *args, clear=None) -> None:
        original = control.text()
        control.setEnabled(False)
        control.setText("处理中…")
        self._notify("正在处理，请稍候…")
        token = self.bridge.submit(method, *args)
        self._pending[token] = (control, original, clear)
        self._update_enabled()

    def _create_task(self) -> None:
        goal = self.goal_input.toPlainText().strip()
        if goal:
            acceptance = [s.strip() for s in re.split(r"[;；\n]", self.acceptance_input.text()) if s.strip()]
            entered = (self.goal_input.toPlainText(), self.task_title.text(), self.acceptance_input.text())
            def clear():
                for widget, value in zip((self.goal_input, self.task_title, self.acceptance_input), entered):
                    current = widget.toPlainText() if isinstance(widget, QPlainTextEdit) else widget.text()
                    if current == value:
                        widget.clear()
            self._invoke("create_task", self.create_button, goal, self.task_title.text().strip(), acceptance, clear=clear)

    def _send_chat(self) -> None:
        entered = self.chat_input.toPlainText()
        if entered.strip():
            self._invoke("chat", self.send_button, entered.strip(), clear=lambda: self.chat_input.clear() if self.chat_input.toPlainText() == entered else None)

    def _add_memory(self) -> None:
        entered = self.memory_input.toPlainText()
        if entered.strip():
            self._invoke("add_memory", self.add_memory_button, entered.strip(), self.memory_layer.currentData(), clear=lambda: self.memory_input.clear() if self.memory_input.toPlainText() == entered else None)

    def _revoke_memory(self) -> None:
        item = self.memory_list.currentItem()
        if item:
            self._invoke("revoke_memory", self.revoke_button, item.data(Qt.ItemDataRole.UserRole))

    def _selected_task(self) -> dict | None:
        item = self.task_list.currentItem()
        task_id = item.data(Qt.ItemDataRole.UserRole) if item else None
        return next((task for task in self._tasks if task.get("id") == task_id), None)

    def _task_action(self, method: str, control: QPushButton) -> None:
        task = self._selected_task()
        if task:
            self._invoke(method, control, task["id"])

    def _refresh_task_details(self) -> None:
        task = self._selected_task()
        if not self._ready or self._closing or self._details_request or not task:
            return
        task_id = task["id"]
        version = (task.get("state"), task.get("updated_at"), task.get("attempts"))
        if task.get("state") in TERMINAL and self._details_versions.get(task_id) == version:
            return
        token = self.bridge.submit("task_details", task_id)
        self._details_request = (token, task_id)
        self._details_versions[task_id] = version

    def _select_task(self, *_args) -> None:
        task = self._selected_task()
        selected_id = task.get("id") if task else None
        if selected_id != self._details_selected:
            self._details_selected = selected_id
            self._refresh_task_details()
        if not task:
            self.task_detail.clear()
        else:
            lines = [task.get("title") or "未命名任务", f"状态：{STATE_NAMES.get(task.get('state'), task.get('state', ''))}", f"编号：{task.get('id', '')}", "", task.get("goal", "")]
            if task.get("acceptance"):
                lines.extend(["", "验收标准", *[f"· {value}" for value in task["acceptance"]]])
            role = task.get("role") or task.get("active_role")
            details = self._task_details.get(task.get("id"), {}) if isinstance(self._task_details, dict) else {}
            if isinstance(details, dict):
                role = details.get("active_role", details.get("phase", details.get("role", role)))
            if role:
                lines.extend(["", f"当前智能体：{role}"])
            if self._agents:
                lines.extend(["", "协作角色", self._display(self._agents, 5000)])
            if details:
                lines.extend(["", "规划 → 执行 → 验收 · 工作流与轨迹", self._display(details, 18000)])
            if task.get("result"):
                lines.extend(["", "交付结果 / 智能体阶段轨迹", self._display(task["result"], 18000)])
            text = "\n".join(lines)
            if self.task_detail.toPlainText() != text:
                self.task_detail.setPlainText(text)
        self._update_enabled()

    def _save_settings(self) -> None:
        if not self.api_base.text().strip().startswith(("https://", "http://")) or not self.api_model.text().strip():
            self._notify("请输入有效的 API 地址与模型名称。", True)
            return
        if self.napcat_enabled.isChecked() and not self.napcat_ws.text().strip().startswith(("ws://", "wss://")):
            self._notify("NapCat 地址应以 ws:// 或 wss:// 开头。", True)
            return
        embedding_base = self.embedding_base.text().strip()
        if embedding_base and not embedding_base.startswith(("http://", "https://")):
            self._notify("向量模型 API 地址应以 http:// 或 https:// 开头，或留空继承。", True)
            return
        if self.embedding_enabled.isChecked() and not self.embedding_model.text().strip():
            self._notify("启用向量检索时请填写向量模型名称。", True)
            return
        split = lambda text: [s for s in re.split(r"[,，\s]+", text.strip()) if s]
        settings = {
            "llm": {"base_url": self.api_base.text().strip(), "model": self.api_model.text().strip()},
            "napcat": {"enabled": self.napcat_enabled.isChecked(), "ws_url": self.napcat_ws.text().strip(), "admin_users": split(self.napcat_admins.text()), "allowed_groups": split(self.napcat_groups.text()), "allow_private": self.napcat_private.isChecked()},
        }
        settings.update(self._hub_patch())
        embedding_key = self.embedding_key.text()
        key, token = self.api_key.text(), self.napcat_token.text()
        if key:
            settings["llm"]["api_key"] = key
        if token:
            settings["napcat"]["token"] = token
        def clear():
            if self.api_key.text() == key:
                self.api_key.clear()
            if self.napcat_token.text() == token:
                self.napcat_token.clear()
            if self.embedding_key.text() == embedding_key:
                self.embedding_key.clear()
        self._invoke("save_settings", self.save_button, settings, clear=clear)

    def _export(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "导出运行记录", "svior-events.jsonl", "JSON Lines (*.jsonl);;所有文件 (*)")
        if path:
            self._invoke("export_events", self.export_button, path)

    @Slot(str, str, object)
    def _completed(self, token: str, method: str, _result: Any) -> None:
        if method == "task_details":
            if self._details_request and token == self._details_request[0]:
                _, task_id = self._details_request
                self._details_request = None
                if isinstance(_result, dict):
                    self._task_details[task_id] = _result
                    # Retain only details associated with the bounded task list.
                    current_ids = {t.get("id") for t in self._tasks}
                    self._task_details = {k: v for k, v in self._task_details.items() if k in current_ids}
                    self._details_versions = {k: v for k, v in self._details_versions.items() if k in current_ids}
                self._select_task()
                if task_id != self._details_selected:
                    self._refresh_task_details()
            return
        entry = self._pending.pop(token, None)
        if entry:
            control, original, clear = entry
            if isValid(control):
                control.setText(original)
            if clear:
                clear()
        self._notify({"chat": "消息已处理。", "create_task": "任务已创建，可在任务列表中跟进。", "add_memory": "记忆已保存。", "revoke_memory": "记忆已撤销。", "save_settings": "设置已保存。", "export_events": "运行记录已导出。", "cancel_task": "任务已取消。", "takeover_task": "已切换为人工接管。", "resolve_approval": "授权决定已提交。"}.get(method, "操作已完成。"))
        if method == "save_settings" and isinstance(_result, dict) and _result.get("restart_required"):
            self._notify("设置已保存，重启 svior 后生效。")
        self._update_enabled()
        self.bridge.poll()

    @Slot(str, str, str)
    def _failed(self, token: str, method: str, error: str) -> None:
        if method == "task_details":
            if self._details_request and token == self._details_request[0]:
                _, task_id = self._details_request
                self._details_request = None
                self._details_versions.pop(task_id, None)
            return
        entry = self._pending.pop(token, None)
        if entry and isValid(entry[0]):
            entry[0].setText(entry[1])
        self._notify(f"操作未完成：{error}", True)
        if method == "start":
            self.runtime_status.setText("运行时启动失败")
        self._update_enabled()

    def _display(self, value: Any, limit: int | None = 1400) -> str:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        for secret in (self.api_key.text(), self.napcat_token.text(), self.embedding_key.text(), *getattr(self.bridge.worker, "secrets", [])):
            if secret:
                text = text.replace(secret, "[已隐藏]")
        text = re.sub(r'(?i)(api[_-]?key|authorization|access[_-]?token|bearer)([\s"\x27:=]+)[^\s,"\x27}]+', r'\1\2[已隐藏]', text)
        return text if limit is None else text[:limit] + ("…" if len(text) > limit else "")

    def _append_unique(self, target: QListWidget, entries: list[dict], keys: deque, seen: set, *, messages: bool = False) -> None:
        scrollbar = target.verticalScrollBar()
        at_bottom = scrollbar.value() >= scrollbar.maximum() - 10
        target.setUpdatesEnabled(False)
        try:
            for entry in entries[-500:]:
                identity = (entry.get("ts"), entry.get("direction"), entry.get("text")) if messages else entry.get("id")
                if identity is None:
                    identity = (entry.get("ts"), entry.get("kind"), self._display(entry.get("payload")))
                if identity in seen:
                    continue
                if len(keys) == keys.maxlen:
                    seen.discard(keys[0])
                keys.append(identity)
                seen.add(identity)
                if messages:
                    who = "你" if entry.get("direction") in ("in", "inbound", "user") else "svior"
                    text = f"{who}  ·  {timestamp(entry.get('ts'))}\n{self._display(entry.get('text', ''), 14000)}"
                else:
                    text = f"{timestamp(entry.get('ts'))}  {entry.get('kind', '')}  {self._display(entry.get('payload', {}))}"
                    if entry.get("task_id"):
                        text += f"  [{entry['task_id']}]"
                item = QListWidgetItem(text)
                item.setToolTip(text[:4000])
                target.addItem(item)
                while target.count() > 500:
                    target.takeItem(0)
        finally:
            target.setUpdatesEnabled(True)
        if at_bottom:
            target.scrollToBottom()

    @Slot(dict)
    def apply_snapshot(self, snapshot: dict) -> None:
        if self._closing:
            return
        status = snapshot.get("status", {})
        first = not self._ready
        self._ready = bool(status.get("running", False))
        components = status.get("components", {})
        self.runtime_status.setText("本地运行中" if self._ready else "运行时未就绪")
        self.runtime_status.setToolTip(self._display(components))
        channel = snapshot.get("napcat_status", "未启用")
        channel = {"disabled": "未启用", "connecting": "连接中", "connected": "已连接", "disconnected": "已断开", "stopped": "已停止", "reconnecting": "重连中"}.get(channel, channel)
        self.channel_status.setText(f"QQ · {self._display(channel, 80)}")
        if first and self._ready:
            self._notify("本地运行时已就绪。开始一个目标，或继续对话。")
        if snapshot.get("error"):
            self._notify(self._display(snapshot["error"], 350), True)
        self._apply_hub_snapshot(snapshot)
        tasks = snapshot.get("tasks", [])[:500]
        if tasks != self._tasks:
            self._tasks = tasks
            sync_rows(self.task_list, [(task.get("id"), self._display(f"{task.get('title') or task.get('goal', '')[:50] or '未命名任务'}\n{STATE_NAMES.get(task.get('state'), task.get('state', ''))}")) for task in tasks])
            self.task_empty.setVisible(not tasks)
        self._select_task()
        self._append_unique(self.event_list, snapshot.get("events", []), self._event_keys, self._event_seen)
        self._append_unique(self.message_list, snapshot.get("messages", []), self._message_keys, self._message_seen, messages=True)
        self.chat_empty.setVisible(self.message_list.count() == 0)
        memories = snapshot.get("memories", [])[:500]
        if memories != self._memories:
            self._memories = memories
            self._render_memories()
        approvals = [a for a in snapshot.get("approvals", []) if not a.get("resolved")][:100]
        if approvals != self._approval_cache:
            self._approval_cache = approvals
            self._render_approvals(approvals)
        self._update_enabled()

    def _render_memories(self, *_args) -> None:
        query = self.memory_search.text().strip().casefold()
        rows = []
        for memory in self._memories:
            layer = LAYER_NAMES.get(memory.get("layer"), memory.get("layer", ""))
            text = f"{layer}  ·  {memory.get('scope', 'global')}\n{self._display(memory.get('content', ''), 4000)}"
            if query and query not in text.casefold():
                continue
            rows.append((memory.get("id"), text))
        sync_rows(self.memory_list, rows)
        self.memory_empty.setText("没有找到匹配的记忆。" if query else "暂无记忆。")
        self.memory_empty.setVisible(self.memory_list.count() == 0)
        self._update_enabled()

    def _render_approvals(self, approvals: list[dict]) -> None:
        while self.approval_layout.count():
            item = self.approval_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.approval_empty.setVisible(not approvals)
        for approval in approvals:
            row_widget = QWidget()
            block = QVBoxLayout(row_widget)
            block.setContentsMargins(0, 5, 0, 5)
            row = QHBoxLayout()
            summary = label(self._display(approval.get("summary") or approval.get("kind", "待授权"), 500), wrap=True)
            row.addWidget(summary, 1)
            inspect = button("查看完整请求")
            detail = QPlainTextEdit()
            detail.setReadOnly(True)
            detail.setAccessibleName("完整审批请求")
            detail.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
            raw_detail = approval.get("detail", "")
            detail.setPlainText(self._display(raw_detail, None))
            detail.setMinimumHeight(130)
            detail.setMaximumHeight(230)
            detail.hide()
            inspect.setCheckable(True)
            inspect.toggled.connect(detail.setVisible)
            row.addWidget(inspect)
            allow = button("允许")
            deny = button("拒绝")
            for control, decision in ((allow, True), (deny, False)):
                control.clicked.connect(lambda checked=False, a=approval["id"], d=decision, c=control, sibling=(deny if decision else allow): self._resolve(a, d, c, sibling))
                row.addWidget(control)
            block.addLayout(row)
            block.addWidget(detail)
            self.approval_layout.addWidget(row_widget)

    def _resolve(self, approval_id: str, allow: bool, control: QPushButton, sibling: QPushButton) -> None:
        sibling.setEnabled(False)
        self._invoke("resolve_approval", control, approval_id, allow)
        # Refresh the row after a failed/expired decision as well as success.
        self._approval_cache = None

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._stopped or not self.bridge.worker.isRunning():
            event.accept()
            return
        event.ignore()
        if not self._closing:
            self._closing = True
            self.poll_timer.stop()
            self.details_timer.stop()
            self.pages.setEnabled(False)
            self._notify("正在停止任务与连接，窗口会在安全退出后关闭…")
            self.bridge.shutdown()

    @Slot()
    def _on_stopped(self) -> None:
        self._stopped = True
        if self._closing:
            self.close()
        else:
            self._ready = False
            self._update_enabled()
