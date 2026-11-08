"""Personal hub pages and bounded, keyed list updates for the native shell."""
from __future__ import annotations

import copy
import json
import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFormLayout, QHBoxLayout, QLineEdit, QListWidget,
    QListWidgetItem, QPlainTextEdit, QSpinBox, QVBoxLayout, QWidget,
)


def sync_rows(widget: QListWidget, rows: list[tuple[str, str]]) -> None:
    """Update only changed rows, keeping selection, scroll and existing items."""
    rows = rows[:500]
    role = Qt.ItemDataRole.UserRole
    selected = widget.currentItem()
    selected_id = selected.data(role) if selected else None
    position = widget.verticalScrollBar().value()
    widget.blockSignals(True)
    widget.setUpdatesEnabled(False)
    try:
        wanted = {key for key, _ in rows}
        for index in range(widget.count() - 1, -1, -1):
            if widget.item(index).data(role) not in wanted:
                widget.takeItem(index)
        existing = {widget.item(i).data(role): widget.item(i) for i in range(widget.count())}
        for index, (key, text) in enumerate(rows):
            item = existing.get(key)
            if item is None:
                item = QListWidgetItem()
                item.setData(role, key)
                widget.insertItem(index, item)
            elif widget.row(item) != index:
                widget.takeItem(widget.row(item))
                widget.insertItem(index, item)
            if item.text() != text:
                item.setText(text)
            if key == selected_id:
                widget.setCurrentItem(item)
        if widget.currentRow() < 0 and rows:
            widget.setCurrentRow(0)
        widget.verticalScrollBar().setValue(position)
    finally:
        widget.setUpdatesEnabled(True)
        widget.blockSignals(False)


def number(value=1, maximum=10000000):
    field = QSpinBox()
    field.setRange(0, maximum)
    field.setValue(value)
    return field


class HubPages:
    # Widget factories are imported lazily to keep window.py's shared primitives.
    def _identity_page(self):
        from .window import button, card, label, scroll
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        identity, box = card("持续协作的个人身份")
        self.identity_summary = label("正在读取持久身份…", wrap=True)
        self.context_summary = label("正在读取上下文…", wrap=True)
        self.embedding_status = label("向量检索 · 等待状态", wrap=True)
        box.addWidget(self.identity_summary)
        box.addWidget(self.context_summary)
        box.addWidget(self.embedding_status)
        box.addWidget(label("身份名称与角色设定可在设置中编辑。最近对话、常驻偏好和来源信息由运行时提供。", "muted", True))
        layout.addWidget(identity)
        binding, box = card("绑定所有者的 QQ 私聊账号（可选）")
        box.addWidget(label("仅将明确填写的个人 QQ 账号绑定为 owner；群聊不作为所有者身份。", "muted", True))
        row = QHBoxLayout()
        self.qq_owner_input = QLineEdit()
        self.qq_owner_input.setPlaceholderText("所有者个人 QQ 号")
        self.qq_owner_input.setAccessibleName("所有者个人 QQ 号")
        row.addWidget(self.qq_owner_input)
        self.bind_owner_button = button("绑定个人账号", self._bind_owner, True)
        row.addWidget(self.bind_owner_button)
        box.addLayout(row)
        self.binding_list = QListWidget()
        self.binding_list.setAccessibleName("身份绑定列表")
        self.binding_list.setMaximumHeight(220)
        self.binding_list.currentItemChanged.connect(self._update_enabled)
        box.addWidget(self.binding_list)
        self.unbind_owner_button = button("解除选中绑定", self._unbind_owner)
        box.addWidget(self.unbind_owner_button)
        self.qq_owner_input.textChanged.connect(self._update_enabled)
        layout.addWidget(binding)
        layout.addStretch()
        return scroll(page)

    def _exploration_page(self):
        from .window import button, card, editor, label, scroll
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        charter, box = card("自主探索章程")
        self.exploration_enabled = QCheckBox("启用自主探索（默认关闭）")
        box.addWidget(self.exploration_enabled)
        self.exploration_goal = editor("探索目标、问题边界和预期证据…", 85)
        self.exploration_goal.setAccessibleName("自主探索目标")
        box.addWidget(self.exploration_goal)
        form = QFormLayout()
        self.exploration_tasks = number(3, 1000)
        self.exploration_tokens = number(20000)
        self.exploration_seconds = number(600, 86400)
        form.addRow("每日任务上限", self.exploration_tasks)
        form.addRow("每日 token 上限", self.exploration_tokens)
        form.addRow("单任务时限（秒）", self.exploration_seconds)
        box.addLayout(form)
        box.addWidget(label("保存章程后重启生效。提案需审核后执行，执行中的任务可在工作台取消。", "muted", True))
        row = QHBoxLayout()
        self.save_exploration_button = button("保存探索设置", self._save_exploration)
        self.propose_button = button("现在提出探索提案", lambda: self._invoke("propose_exploration", self.propose_button), True)
        row.addWidget(self.save_exploration_button)
        row.addWidget(self.propose_button)
        box.addLayout(row)
        self.exploration_runtime = label("运行状态 · 等待快照", wrap=True)
        box.addWidget(self.exploration_runtime)
        layout.addWidget(charter)
        proposals, box = card("待审阅与历史提案")
        self.proposal_list = QListWidget()
        self.proposal_list.setAccessibleName("探索提案列表")
        self.proposal_list.currentItemChanged.connect(self._select_proposal)
        box.addWidget(self.proposal_list)
        self.proposal_detail = QPlainTextEdit()
        self.proposal_detail.setReadOnly(True)
        self.proposal_detail.setMinimumHeight(180)
        self.proposal_detail.setAccessibleName("探索提案详情")
        box.addWidget(self.proposal_detail)
        row = QHBoxLayout()
        self.approve_proposal_button = button("审核并执行", lambda: self._proposal_action("approve_exploration", self.approve_proposal_button), True)
        self.reject_proposal_button = button("拒绝提案", lambda: self._proposal_action("reject_exploration", self.reject_proposal_button))
        row.addWidget(self.approve_proposal_button)
        row.addWidget(self.reject_proposal_button)
        box.addLayout(row)
        layout.addWidget(proposals)
        return scroll(page)

    def _governance_page(self):
        from .window import button, card, label, scroll
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        frame, box = card("工具与权限规则")
        box.addWidget(label("本地设置属于管理员操作。规则保存后重启生效；shell 命令始终要求审批。", "muted", True))
        self.rule_list = QListWidget()
        self.rule_list.setMaximumHeight(180)
        self.rule_list.setAccessibleName("权限规则列表")
        self.rule_list.currentRowChanged.connect(self._load_rule)
        box.addWidget(self.rule_list)
        form = QFormLayout()
        self.rule_scope = QComboBox()
        for title, key in (("默认", "default"), ("本地", "session:local"), ("用户", "user"), ("群聊", "group"), ("会话", "session")):
            self.rule_scope.addItem(title, key)
        self.rule_match = QLineEdit()
        self.rule_match.setPlaceholderText("用户 / 群 / 会话标识；默认与本地留空")
        form.addRow("匹配范围", self.rule_scope)
        form.addRow("匹配标识", self.rule_match)
        box.addLayout(form)
        row = QHBoxLayout()
        self.rule_tools = {}
        for tool in ("read", "glob", "grep", "write", "edit", "bash"):
            control = QCheckBox(tool)
            self.rule_tools[tool] = control
            row.addWidget(control)
        box.addLayout(row)
        form = QFormLayout()
        self.rule_turns = number(24, 1000)
        self.rule_tokens = number(32000)
        self.rule_rate = number(12, 10000)
        self.rule_spawn = QCheckBox("允许创建任务")
        self.rule_knowledge = QLineEdit()
        self.rule_knowledge.setPlaceholderText("管理员显式授权的知识域，逗号分隔；留空不额外授权")
        form.addRow("最大轮数", self.rule_turns)
        form.addRow("最大 token", self.rule_tokens)
        form.addRow("每分钟消息数", self.rule_rate)
        form.addRow("任务派生", self.rule_spawn)
        form.addRow("知识域（管理员）", self.rule_knowledge)
        box.addLayout(form)
        row = QHBoxLayout()
        self.new_rule_button = button("新增规则", self._new_rule)
        self.remove_rule_button = button("删除选中规则", self._remove_rule)
        self.save_rule_button = button("保存规则并重启生效", self._save_rules, True)
        row.addWidget(self.new_rule_button)
        row.addWidget(self.remove_rule_button)
        row.addWidget(self.save_rule_button)
        box.addLayout(row)
        layout.addWidget(frame)
        layout.addStretch()
        return scroll(page)

    def _hub_settings(self, layout):
        from .window import card, editor
        identity, box = card("身份与上下文")
        form = QFormLayout()
        self.identity_name = QLineEdit()
        self.identity_persona = editor("角色设定与协作方式", 80)
        self.context_recent = number(12, 500)
        self.context_history = number(12000)
        self.context_resident = number(4000)
        self.context_recall = number(6000)
        for title, field in (("智能体名称", self.identity_name), ("角色设定", self.identity_persona), ("最近对话轮数", self.context_recent), ("历史字符预算", self.context_history), ("常驻偏好字符预算", self.context_resident), ("召回字符预算", self.context_recall)):
            form.addRow(title, field)
        box.addLayout(form)
        layout.addWidget(identity)
        frame, box = card("独立向量模型连接")
        self.embedding_enabled = QCheckBox("启用向量检索")
        box.addWidget(self.embedding_enabled)
        form = QFormLayout()
        self.embedding_base = QLineEdit()
        self.embedding_base.setPlaceholderText("留空继承主模型地址")
        self.embedding_model = QLineEdit()
        self.embedding_key = QLineEdit()
        self.embedding_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.embedding_key.setPlaceholderText("留空保留已有密钥；未配置时继承主模型")
        form.addRow("API 地址", self.embedding_base)
        form.addRow("向量模型", self.embedding_model)
        form.addRow("API 密钥", self.embedding_key)
        box.addLayout(form)
        layout.addWidget(frame)
        frame, box = card("协作智能体模型")
        form = QFormLayout()
        self.role_models = {}
        for role, title in (("planner", "规划者"), ("executor", "执行者"), ("reviewer", "验收者")):
            field = QLineEdit()
            field.setPlaceholderText("留空继承主模型")
            self.role_models[role] = field
            form.addRow(f"{title} · {role}", field)
        box.addLayout(form)
        layout.addWidget(frame)

    def _load_hub_config(self, config):
        self._rules = copy.deepcopy(config.get("governance", {}).get("rules", []))
        self._rule_index = -1
        self._refresh_rules()
        identity = config.get("identity", {})
        self.identity_name.setText(identity.get("name", "svior"))
        self.identity_persona.setPlainText(identity.get("persona", ""))
        context = config.get("context", {})
        for field, key, default in ((self.context_recent, "recent_turns", 12), (self.context_history, "history_chars", 12000), (self.context_resident, "resident_chars", 4000), (self.context_recall, "recall_chars", 6000)):
            field.setValue(context.get(key, default))
        embedding = config.get("embedding", {})
        self.embedding_enabled.setChecked(embedding.get("enabled", True))
        self.embedding_base.setText(embedding.get("base_url", ""))
        self.embedding_model.setText(embedding.get("model", "embedding-3"))
        for role, field in self.role_models.items():
            field.setText(config.get(role, {}).get("model", ""))
        exploration = config.get("exploration", {})
        self.exploration_enabled.setChecked(exploration.get("enabled", False))
        self.exploration_goal.setPlainText(exploration.get("goal", ""))
        self.exploration_tasks.setValue(exploration.get("max_tasks_per_day", 3))
        self.exploration_tokens.setValue(exploration.get("max_tokens_per_day", 20000))
        self.exploration_seconds.setValue(int(exploration.get("max_task_seconds", 600)))
        self._proposals = []
        self._bindings = []

    def _hub_patch(self):
        patch = {
            "identity": {"name": self.identity_name.text().strip(), "persona": self.identity_persona.toPlainText().strip()},
            "context": {"recent_turns": self.context_recent.value(), "history_chars": self.context_history.value(), "resident_chars": self.context_resident.value(), "recall_chars": self.context_recall.value()},
            "embedding": {"enabled": self.embedding_enabled.isChecked(), "base_url": self.embedding_base.text().strip(), "model": self.embedding_model.text().strip()},
        }
        if self.embedding_key.text():
            patch["embedding"]["api_key"] = self.embedding_key.text()
        patch.update({role: {"model": field.text().strip()} for role, field in self.role_models.items()})
        return patch

    def _bind_owner(self):
        external_id = self.qq_owner_input.text().strip()
        if not re.fullmatch(r"[0-9]{5,20}", external_id):
            self._notify("请输入个人 QQ 号（5 至 20 位数字），不支持群聊绑定。", True)
            return
        self._invoke("bind_identity", self.bind_owner_button, "qq", external_id, "owner", clear=lambda: self.qq_owner_input.clear() if self.qq_owner_input.text().strip() == external_id else None)

    def _unbind_owner(self):
        item = self.binding_list.currentItem()
        if item:
            binding = next((b for b in self._bindings if self._binding_key(b) == item.data(Qt.ItemDataRole.UserRole)), None)
            if binding:
                self._invoke("unbind_identity", self.unbind_owner_button, binding.get("channel", "qq"), str(binding.get("external_id", "")))

    @staticmethod
    def _binding_key(binding):
        return f"{binding.get('channel', '')}:{binding.get('external_id', '')}"

    def _save_exploration(self):
        patch = {"exploration": {"enabled": self.exploration_enabled.isChecked(), "goal": self.exploration_goal.toPlainText().strip(), "max_tasks_per_day": self.exploration_tasks.value(), "max_tokens_per_day": self.exploration_tokens.value(), "max_task_seconds": self.exploration_seconds.value()}}
        if patch["exploration"]["enabled"] and not patch["exploration"]["goal"]:
            self._notify("启用自主探索前请填写探索目标。", True)
            return
        self._invoke("save_settings", self.save_exploration_button, patch)

    def _selected_proposal(self):
        item = self.proposal_list.currentItem()
        return next((p for p in self._proposals if str(p.get("id")) == item.data(Qt.ItemDataRole.UserRole)), None) if item else None

    def _select_proposal(self, *_):
        proposal = self._selected_proposal()
        text = "暂无提案。保存探索章程后，可请求生成提案。"
        if proposal:
            data = {**proposal, **(proposal.get("proposal") or {})}
            text = "\n\n".join(f"{title}\n{self._display(data.get(key, ''), 12000)}" for key, title in (("id", "编号"), ("status", "状态"), ("question", "问题"), ("hypothesis", "假设"), ("experiment", "实验"), ("acceptance", "验收标准"), ("task_id", "执行任务"), ("error", "说明")))
        if self.proposal_detail.toPlainText() != text:
            self.proposal_detail.setPlainText(text)
        self._update_enabled()

    def _proposal_action(self, method, control):
        proposal = self._selected_proposal()
        if proposal:
            proposal_id = proposal["id"]
            def acknowledged():
                self._proposals = [dict(p, status="approved" if method == "approve_exploration" else "rejected") if p.get("id") == proposal_id else p for p in self._proposals]
                self._select_proposal()
            self._invoke(method, control, proposal_id, clear=acknowledged)

    def _refresh_rules(self):
        self.rule_list.blockSignals(True)
        self.rule_list.clear()
        for rule in self._rules:
            self.rule_list.addItem(str(rule.get("match", "default")))
        self.rule_list.blockSignals(False)
        if self._rules:
            self.rule_list.setCurrentRow(0)
        else:
            self._new_rule()

    def _store_rule(self):
        index = getattr(self, "_rule_index", -1)
        if index < 0 or index >= len(self._rules):
            return
        scope = self.rule_scope.currentData()
        match = scope if scope in ("default", "session:local") else f"{scope}:{self.rule_match.text().strip()}"
        rule = self._rules[index]
        rule.update({"match": match, "allowed_tools": [tool for tool, field in self.rule_tools.items() if field.isChecked()], "approval_tools": sorted(set(rule.get("approval_tools", [])) | {"bash"}), "max_turns": self.rule_turns.value(), "max_tokens": self.rule_tokens.value(), "rate_per_minute": self.rule_rate.value(), "allow_task_spawn": self.rule_spawn.isChecked(), "knowledge_scopes": [s for s in re.split(r"[,，\s]+", self.rule_knowledge.text().strip()) if s]})
        self.rule_list.item(index).setText(match)

    def _load_rule(self, index):
        self._store_rule()
        self._rule_index = index
        if index < 0 or index >= len(self._rules):
            return
        rule = self._rules[index]
        raw_match = rule.get("match", "default")
        scope, _, match = raw_match.partition(":")
        if raw_match == "session:local":
            scope, match = raw_match, ""
        self.rule_scope.setCurrentIndex(max(0, self.rule_scope.findData(scope)))
        self.rule_match.setText(match)
        for tool, field in self.rule_tools.items():
            field.setChecked(tool in rule.get("allowed_tools", []))
        self.rule_turns.setValue(rule.get("max_turns", 24))
        self.rule_tokens.setValue(rule.get("max_tokens", 32000))
        self.rule_rate.setValue(rule.get("rate_per_minute", 12))
        self.rule_spawn.setChecked(rule.get("allow_task_spawn", True))
        self.rule_knowledge.setText(", ".join(rule.get("knowledge_scopes", [])))

    def _new_rule(self):
        self._store_rule()
        self._rules.append({"match": "default", "allowed_tools": ["read", "glob", "grep"], "approval_tools": ["bash"]})
        self.rule_list.addItem("default")
        self.rule_list.setCurrentRow(len(self._rules) - 1)

    def _remove_rule(self):
        index = self.rule_list.currentRow()
        if index < 0:
            return
        self._rule_index = -1
        self._rules.pop(index)
        self._refresh_rules()

    def _save_rules(self):
        self._store_rule()
        matches = [rule.get("match", "default") for rule in self._rules]
        if len(matches) != len(set(matches)) or any(match.endswith(":") for match in matches):
            self._notify("规则匹配标识不能为空或重复。", True)
            return
        self._invoke("save_settings", self.save_rule_button, {"governance": {"rules": copy.deepcopy(self._rules)}})

    def _apply_hub_snapshot(self, snapshot):
        identity = snapshot.get("identity", {})
        context = snapshot.get("context", {})
        if identity:
            self.identity_summary.setText(self._display(f"智能体：{identity.get('name', '')}\n持久编号：{identity.get('id', '')}\n所有者：{identity.get('owner_id', '')}\n角色设定：{identity.get('persona', '')}", 6000))
            self._bindings = identity.get("bindings", [])[:500]
            sync_rows(self.binding_list, [(self._binding_key(b), self._display(f"{b.get('channel', '')} · {b.get('external_id', '')} → {b.get('principal', b.get('principal_id', 'owner'))}")) for b in self._bindings])
        if context:
            preferences = context.get("preferences", [])
            count = len(preferences) if isinstance(preferences, list) else preferences
            sources = {key: value for key, value in context.items() if key not in ("preferences", "identity", "history_turns")}
            self.context_summary.setText(f"最近对话：{context.get('history_turns', 0)} 轮\n常驻偏好：{count} 条\n来源与预算：{self._display(sources, 5000)}\n偏好内容与来源：{self._display(preferences, 6000)}")
        embedding = snapshot.get("embedding", {})
        if embedding:
            self.embedding_status.setText(f"向量检索 · {self._display(embedding.get('status', embedding.get('state', '未知')))} · {self._display(embedding.get('model', ''))}")
        exploration = snapshot.get("exploration", {})
        if exploration:
            self.exploration_runtime.setText(f"当前运行：{'已启用' if exploration.get('enabled') else '关闭'}\n目标：{self._display(exploration.get('goal', ''))}\n预算：{self._display(exploration.get('budget', {}))}")
            self._proposals = exploration.get("proposals", [])[:500]
            sync_rows(self.proposal_list, [(str(p.get("id")), self._display(f"{(p.get('proposal') or p).get('question', '')}\n状态：{p.get('status', '')}")) for p in self._proposals])
            self._select_proposal()
        self._task_details = snapshot.get("task_details", self._task_details)
        self._agents = snapshot.get("agents", self._agents)

    def _hub_enabled(self, pending):
        for control in (self.propose_button, self.save_exploration_button, self.save_rule_button, self.bind_owner_button):
            control.setEnabled(self._ready and control not in pending)
        self.unbind_owner_button.setEnabled(self._ready and self.binding_list.currentItem() is not None and self.unbind_owner_button not in pending)
        proposal = self._selected_proposal()
        eligible = self._ready and proposal is not None and proposal.get("status") in ("proposed", "pending", "pending_review", "draft")
        decision_pending = any(control in pending for control in (self.approve_proposal_button, self.reject_proposal_button))
        for control in (self.approve_proposal_button, self.reject_proposal_button):
            control.setEnabled(eligible and not decision_pending)
