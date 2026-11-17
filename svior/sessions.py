"""Web conversation identifiers and bounded, stable pagination contracts."""
from __future__ import annotations

import base64
import json
import math
import re


ACTIVE_CHAT_STATES = ("queued", "running", "waiting_approval")
CHAT_STATES = (*ACTIVE_CHAT_STATES, "completed", "failed", "interrupted")


def session_route(session_id: str = "legacy") -> tuple[str, str]:
    """Return (local chat_id, runtime scope); existence is checked in storage."""
    if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", session_id):
        raise ValueError("无效的会话 ID")
    return ("desktop", "local") if session_id == "legacy" else ("web:" + session_id, "local:web:" + session_id)


def web_session_id(runtime_id: str | None) -> str | None:
    if runtime_id == "local":
        return "legacy"
    if runtime_id and runtime_id.startswith("local:web:"):
        return runtime_id.removeprefix("local:web:")
    return None


def page_limit(limit: int, maximum: int = 100) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= maximum:
        raise ValueError(f"分页大小必须在 1 到 {maximum} 之间")
    return limit


def decode_cursor(cursor: str) -> tuple[float, str] | None:
    if not isinstance(cursor, str) or len(cursor) > 512:
        raise ValueError("无效的分页游标")
    if not cursor:
        return None
    try:
        values = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii") + b"=" * (-len(cursor) % 4)))
        if (not isinstance(values, list) or len(values) != 2
                or isinstance(values[0], bool) or not isinstance(values[0], (float, int))
                or not math.isfinite(values[0]) or not isinstance(values[1], str)
                or not 1 <= len(values[1]) <= 100):
            raise ValueError
        return float(values[0]), values[1]
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ValueError("无效的分页游标") from exc


def encode_cursor(ts: float, item_id: str) -> str:
    return base64.urlsafe_b64encode(json.dumps([ts, item_id], separators=(",", ":")).encode()).decode().rstrip("=")


def title_text(title: str) -> str:
    if not isinstance(title, str) or not title.strip() or len(title) > 120 or any(ord(c) < 32 for c in title):
        raise ValueError("标题须为 1 到 120 个字符，不能包含控制字符")
    return title.strip()


def first_title(text: str) -> str:
    return " ".join(text.split())[:60] or "新对话"
