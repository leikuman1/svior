"""Shared credential discovery and redaction helpers.

Single source of truth used by RuntimeEngine, SettingsService, and the FastAPI
web surface so every secret (LLM, embedding, executor, Feishu, edge nodes, and
MCP credentials) is redacted consistently across REST, WebSocket, logs, and
streamed deltas.
"""
from __future__ import annotations

import os
from typing import Iterable

_SENSITIVE_KEY_HINTS = ("auth", "key", "token", "secret", "pass", "cookie", "cred")


def is_sensitive_key(key: str) -> bool:
    """Return True when a header/config key name likely carries credentials."""
    lowered = key.lower()
    return any(hint in lowered for hint in _SENSITIVE_KEY_HINTS)


def collect_config_secrets(*configs: object, include_env: bool = True) -> list[str]:
    """Collect non-empty secret strings from one or more SviorConfig instances,
    ordered longest-first to avoid partial replacement artifacts."""
    found: set[str] = set()
    for config in configs:
        if config is None:
            continue
        for section in ("llm", "embedding", "executor"):
            value = getattr(config, section, None)
            if value is not None:
                raw_key = getattr(value, "api_key", None)
                if raw_key:
                    found.add(raw_key)
        llm_cfg = getattr(config, "llm", None)
        if llm_cfg is not None and hasattr(llm_cfg, "resolve_key"):
            resolved = llm_cfg.resolve_key()
            if resolved:
                found.add(resolved)
        feishu_cfg = getattr(config, "feishu", None)
        if feishu_cfg is not None and hasattr(feishu_cfg, "resolve_secret"):
            resolved = feishu_cfg.resolve_secret()
            if resolved:
                found.add(resolved)
        nodes_cfg = getattr(config, "nodes", None)
        if nodes_cfg is not None and hasattr(nodes_cfg, "resolve_token"):
            resolved = nodes_cfg.resolve_token()
            if resolved:
                found.add(resolved)
        mcp_cfg = getattr(config, "mcp", None)
        if mcp_cfg is not None:
            for srv in getattr(mcp_cfg, "servers", []) or []:
                auth_token = getattr(srv, "auth_token", None)
                if auth_token:
                    found.add(auth_token)
                for h_key, h_val in (getattr(srv, "headers", None) or {}).items():
                    if h_val and is_sensitive_key(h_key):
                        found.add(h_val)
                for e_val in (getattr(srv, "env", None) or {}).values():
                    if e_val and len(e_val) >= 6 and not e_val.startswith("${"):
                        found.add(e_val)
    if include_env:
        embed_env = os.environ.get("SVIOR_EMBED_API_KEY", "").strip()
        if embed_env:
            found.add(embed_env)
    return sorted(found, key=len, reverse=True)


def redact_secrets(text: str, secrets: Iterable[str], placeholder: str = "[REDACTED]") -> str:
    """Replace all configured secret strings inside ``text``."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, placeholder)
    return text
