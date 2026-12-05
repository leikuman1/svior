"""Settings validation, secret redaction rotation, atomic save and hot-reload."""
from __future__ import annotations

import asyncio
import base64
import json
import math
import secrets as _secrets
from copy import deepcopy
from dataclasses import asdict
from urllib.parse import urlsplit

from .config import McpServerConfig, PolicyRule, SviorConfig, _merge, dataclass_like
from .types import Event, EventKind

SETTINGS_SECTIONS = {
    "llm",
    "feishu",
    "mcp",
    "nodes",
    "embedding",
    "context",
    "identity",
    "executor",
    "governance",
}
RESTART_FIELDS = {
    "embedding": {"enabled", "base_url", "api_key", "model", "concurrency", "request_timeout"},
    "feishu": {"enabled", "app_id", "app_secret"},
}


def validate_patch(target, patch: dict) -> None:
    for key, value in patch.items():
        if key not in target.__dataclass_fields__:
            raise ValueError("未知设置字段")
        sample = getattr(target, key)
        if dataclass_like(sample) and isinstance(value, dict):
            validate_patch(sample, value)
        elif isinstance(sample, list) and isinstance(value, list) and len(value) <= 100:
            if key == "rules":
                for rule in value:
                    if not isinstance(rule, dict):
                        raise ValueError("权限规则须为对象")
                    validate_patch(PolicyRule(), rule)
            elif key == "servers":
                for server in value:
                    if not isinstance(server, dict):
                        raise ValueError("MCP 服务配置须为对象")
                    validate_patch(McpServerConfig(), server)
            elif any(type(item) is not str or len(item) > 4000 for item in value):
                raise ValueError("设置列表需要有界文本")
        elif isinstance(sample, dict) and isinstance(value, dict) and len(value) <= 50:
            if any(
                type(k) is not str or len(k) > 200 or type(v) is not str or len(v) > 4000
                for k, v in value.items()
            ):
                raise ValueError("映射配置需要有界键值文本")
        elif type(sample) is float and type(value) in (float, int) and abs(value) <= 10_000_000:
            continue
        elif type(sample) is int and type(value) is int and abs(value) <= 10_000_000:
            continue
        elif type(sample) is str and type(value) is str and len(value) <= 24000:
            continue
        elif type(sample) is bool and type(value) is bool:
            continue
        else:
            raise ValueError("设置字段类型不正确或超出范围")


def validate_settings(cfg: SviorConfig) -> None:
    for endpoint in [cfg.llm.base_url, cfg.embedding.base_url, cfg.executor.base_url]:
        if endpoint:
            parsed = urlsplit(endpoint)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("模型接口需要有效的 http/https 地址")
    if not math.isfinite(cfg.feishu.debounce_seconds) or not (0 <= cfg.feishu.debounce_seconds <= 30):
        raise ValueError("飞书连发防抖间隔须在 0 到 30 秒之间")
    for value in [cfg.llm.request_timeout, cfg.embedding.request_timeout]:
        if not math.isfinite(value) or value <= 0:
            raise ValueError("时限和间隔必须为正有限数")
    for value in [cfg.llm.max_turns, cfg.embedding.concurrency, cfg.embedding.max_input_chars]:
        if value <= 0:
            raise ValueError("预算和循环上限必须大于零")
    if not (2048 <= cfg.llm.context_window <= 2_000_000):
        raise ValueError("模型上下文窗口须在 2,048 到 2,000,000 tokens 之间")
    if not (512 <= cfg.llm.compact_trigger_tokens < cfg.llm.context_window):
        raise ValueError("自动压缩阈值须大于等于 512 且小于上下文窗口上限")
    for value in asdict(cfg.context).values():
        if not isinstance(value, bool) and value < 0:
            raise ValueError("上下文预算不能为负")
    from .governance import PERMISSION_MODES, is_valid_tool_pattern

    if cfg.governance.mode not in PERMISSION_MODES:
        raise ValueError("权限模式仅支持 ask、auto 或 full_auto")
    for rule in cfg.governance.rules:
        if not (rule.match == "default" or rule.match.startswith(("session:", "user:", "group:"))):
            raise ValueError("权限规则需要 default/session:/user:/group: 选择器")
        for pattern in rule.allowed_tools + rule.denied_tools + rule.approval_tools:
            if not is_valid_tool_pattern(pattern):
                raise ValueError("权限规则包含无效工具匹配模式")
        if rule.max_tokens <= 0 or rule.max_turns <= 0 or rule.max_reply_chars <= 0 or rule.rate_per_minute < 0:
            raise ValueError("权限预算无效")
    from .runtime.mcp_client import is_valid_server_name

    if not (0 <= cfg.mcp.lazy_schema_threshold <= 200):
        raise ValueError("MCP 按需加载阈值须在 0 到 200 之间")
    seen_servers: set[str] = set()
    for srv in cfg.mcp.servers:
        if not is_valid_server_name(srv.name):
            raise ValueError("MCP 服务名称仅允许字母、数字、下划线或连字符（1-32 字符）")
        if srv.name in seen_servers:
            raise ValueError("MCP 服务名称不能重复")
        seen_servers.add(srv.name)
        if srv.transport not in {"http", "stdio"}:
            raise ValueError("MCP 传输模式仅支持 http 或 stdio")
        if not math.isfinite(srv.timeout) or not (1 <= srv.timeout <= 120):
            raise ValueError("MCP 超时时间须在 1 到 120 秒之间")
        if srv.transport == "http":
            if srv.url:
                parsed = urlsplit(srv.url)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                    raise ValueError("MCP HTTP 服务需要有效的 http/https 地址")
            elif srv.enabled:
                raise ValueError("启用的 MCP HTTP 服务必须填写接口地址")
        elif srv.enabled and not srv.command.strip():
            raise ValueError("启用的 MCP Stdio 服务必须填写启动命令")
    if not math.isfinite(cfg.nodes.rpc_timeout) or not (2 <= cfg.nodes.rpc_timeout <= 300):
        raise ValueError("边缘节点 RPC 超时须在 2 到 300 秒之间")
    if not math.isfinite(cfg.nodes.heartbeat_timeout) or not (10 <= cfg.nodes.heartbeat_timeout <= 600):
        raise ValueError("边缘节点心跳超时须在 10 到 600 秒之间")
    auto = cfg.governance.auto_policy
    if auto.max_auto_per_run <= 0 or auto.max_auto_per_minute <= 0:
        raise ValueError("自动权限次数上限必须大于零")


class SettingsService:
    """Owns configuration revisioning, validation, secret rotation and hot-reload."""

    def __init__(self, app):
        self._app = app
        self.revision = 0
        self.saved_config = deepcopy(app.config)
        self.restart_required: list[str] = []
        self._embedding_start_base = (app.config.embedding.base_url or app.config.llm.base_url).rstrip("/")
        self.secrets: set[str] = set()
        self._lock = asyncio.Lock()

    def view(self):
        return self.saved_config, self.revision, self.restart_required

    async def save(self, patch: dict) -> dict:
        if not isinstance(patch, dict):
            raise ValueError("设置载荷须为 JSON 对象")
        operation = asyncio.create_task(self._commit(patch))
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            await operation
            raise

    async def generate_node_pairing(self, *, host_hint: str = "") -> dict:
        token = "svnode_" + _secrets.token_urlsafe(24)
        async with self._lock:
            revision = self.revision
        await self.save({"_revision": revision, "nodes": {"enabled": True, "token": token}})
        payload: dict[str, object] = {"v": 1, "token": token}
        clean_host = (host_hint or "").strip()
        if clean_host.startswith(("http://", "https://")):
            payload["mode"] = "direct"
            payload["url"] = clean_host.rstrip("/")
        elif clean_host:
            payload["mode"] = "ssh"
            payload["ssh_host"] = clean_host
        encoded = (
            base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
            .decode("ascii")
            .rstrip("=")
        )
        return {
            "ok": True,
            "token": token,
            "pair_code": f"svior-pair:{encoded}",
            "revision": self.revision,
        }

    async def _commit(self, patch: dict) -> dict:
        app = self._app
        async with self._lock:
            revision = patch.get("_revision", self.revision)
            if type(revision) is not int or revision != self.revision:
                raise ValueError("配置已更新，请重新载入后再保存")
            patch = {key: value for key, value in patch.items() if key != "_revision"}
            if patch.keys() - SETTINGS_SECTIONS:
                raise ValueError("包含未知设置或仅能在启动时修改的字段")
            candidate = deepcopy(self.saved_config)
            validate_patch(candidate, patch)
            if "owner_id" in patch.get("identity", {}):
                raise ValueError("所有者不能在运行时修改")
            mcp_patch = patch.get("mcp")
            if isinstance(mcp_patch, dict) and isinstance(mcp_patch.get("servers"), list):
                existing_servers = {srv.name: srv for srv in self.saved_config.mcp.servers}
                merged_servers = []
                for item in mcp_patch["servers"]:
                    entry = dict(item)
                    prev = existing_servers.get(str(entry.get("name", "")))
                    if prev is not None:
                        if "auth_token" not in entry:
                            entry["auth_token"] = prev.auth_token
                        if "headers" not in entry:
                            entry["headers"] = dict(prev.headers)
                        if "env" not in entry:
                            entry["env"] = dict(prev.env)
                    merged_servers.append(entry)
                patch = {**patch, "mcp": {**mcp_patch, "servers": merged_servers}}
            _merge(candidate, patch)
            gov_patch = patch.get("governance") if isinstance(patch.get("governance"), dict) else {}
            if "mode" in gov_patch and "auto_mode" not in gov_patch:
                candidate.governance.auto_mode = candidate.governance.mode != "ask"
            validate_settings(candidate)
            old, new = self.saved_config.to_dict(), candidate.to_dict()
            changed = {
                section: {key: value for key, value in new[section].items() if old[section][key] != value}
                for section in patch
            }
            effective = {
                section: {
                    key: value
                    for key, value in values.items()
                    if key not in RESTART_FIELDS.get(section, ())
                }
                for section, values in changed.items()
            }
            effective = {section: values for section, values in effective.items() if values}
            reloaded: list[str] = []
            if any(changed.values()):
                await asyncio.to_thread(candidate.save, app.config_path)
                self._collect_secrets(self.saved_config, candidate, app.config)
                _merge(app.config, effective)
                self.saved_config = candidate
                self.revision += 1
                governance = getattr(app, "governance", None)
                if governance:
                    governance.feishu_admins = app.config.feishu.admin_users
                    if "rules" in effective.get("governance", {}) or "mode" in effective.get("governance", {}):
                        governance.rules_revision += 1
                        app.engine.approvals.reject_pending()
                    if effective.get("governance"):
                        governance.auto_revision += 1
                if "feishu" in effective and "admin_users" in effective["feishu"] and hasattr(app, "engine"):
                    app.engine.approvals.reject_pending()
                if "mcp" in effective and hasattr(app, "mcp"):
                    await app.mcp.reload(app.config.mcp)
                    reloaded.append("mcp")
                if "nodes" in effective and hasattr(app, "nodes"):
                    app.nodes.config = app.config.nodes
                    reloaded.append("nodes")
            current = app.config.to_dict()
            pending = [
                f"{section}.{key}"
                for section, fields in RESTART_FIELDS.items()
                for key in fields
                if current[section][key] != new[section][key]
            ]
            embedding = current["embedding"]
            inherited_endpoint_changed = (
                embedding["enabled"]
                and not embedding["base_url"]
                and current["llm"]["base_url"].rstrip("/") != self._embedding_start_base
            )
            if inherited_endpoint_changed:
                pending.append("embedding.base_url (继承主模型)")
            if hasattr(app, "embedding"):
                app.embedding.waiting_for_restart = inherited_endpoint_changed
            self.restart_required = sorted(pending)
            result = {
                "ok": True,
                "revision": self.revision,
                "applied": sorted(effective),
                "reloaded": reloaded,
                "restart_required": self.restart_required,
                "message": (
                    "设置已保存，标注的字段将在服务重启后生效。"
                    if self.restart_required
                    else "设置已保存，后续操作立即使用新设置。"
                ),
            }
            if any(changed.values()):
                await app.bus.publish(
                    Event(
                        EventKind.config_updated,
                        {key: result[key] for key in ("revision", "applied", "restart_required")},
                    )
                )
            return result

    def _collect_secrets(self, *configs: SviorConfig) -> None:
        from .runtime.mcp_client import is_sensitive_key

        for cfg in configs:
            self.secrets.update(
                filter(
                    None,
                    [
                        cfg.llm.resolve_key(),
                        cfg.embedding.api_key,
                        cfg.feishu.resolve_secret(),
                        cfg.nodes.resolve_token(),
                        cfg.executor.api_key,
                    ],
                )
            )
            for srv in getattr(cfg.mcp, "servers", []) or []:
                if srv.auth_token:
                    self.secrets.add(srv.auth_token)
                for h_key, h_val in (srv.headers or {}).items():
                    if h_val and is_sensitive_key(h_key):
                        self.secrets.add(h_val)
                for e_val in (srv.env or {}).values():
                    if e_val and len(e_val) >= 6 and not e_val.startswith("${"):
                        self.secrets.add(e_val)
