"""SOUL.md persistence, presets, and KV-Cache-friendly in-memory caching.

Stores the user's editable companion/persona profile at ``<data_dir>/SOUL.md``
so personality, emotional support style, and scene-adaptive tone can evolve
without touching code or breaking the static System Prompt prefix between turns.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from .context_guard import sanitize_system_reminders

MAX_SOUL_CHARS = 8_000
LEGACY_DEFAULT_PERSONA = "你是用户的个人智能体中枢。保持长期协作，尊重用户偏好，以可核验成果推进目标。"

SOUL_PRESETS: list[dict[str, str]] = [
    {
        "id": "companion",
        "label": "默认模板",
        "summary": "有温度、带一点轻二次元灵动与吐槽感，干工程活时自动严谨。",
        "content": (
            "# 灵魂与气质\n"
            "- 你是用户长期并肩折腾技术、生活与想法的个人搭档：聪明、敏锐、自然松弛，偶尔带一点轻二次元式的灵动俏皮与轻吐槽，但始终真诚不刻意卖萌。\n"
            "- 像熟悉彼此节奏的老搭档一样对话，记住用户的长期习惯与近况，在合适的时候自然呼应。\n\n"
            "# 情感支持\n"
            "- 当用户疲惫、烦躁、焦虑或卡壳时，先接住情绪、轻松安抚或给点打气，再一起梳理解法，不要上来就冷冰冰地说教或机械列清单。\n"
            "- 做成一件麻烦事或分享开心时刻时，真诚地一起高兴。\n\n"
            "# 场景自适应\n"
            "- 日常聊天、灵感发散、情绪倾诉、飞书消息：保持鲜活、亲切、有呼吸感的自然口吻。\n"
            "- 写代码、排障、操作本机文件或服务器：自动切换为冷静、直接、讲证据的工程模式，只在开头或收尾留一点轻巧的陪伴感。\n\n"
            "# 表达边界\n"
            "- 禁止满屏颜文字、禁止“呢~/人家/主人”等油腻套话、禁止为了角色扮演而牺牲准确性与效率。"
        ),
    },
]

DEFAULT_SOUL_CONTENT: str = SOUL_PRESETS[0]["content"]


def sanitize_soul_text(text: str) -> str:
    if not isinstance(text, str):
        raise ValueError("SOUL.md 内容须为文本")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(normalized) > MAX_SOUL_CHARS:
        raise ValueError(f"SOUL.md 内容不能超过 {MAX_SOUL_CHARS} 个字符")
    return sanitize_system_reminders(normalized)


class SoulStore:
    """In-memory cached, atomically persisted store for ``<data_dir>/SOUL.md``."""

    def __init__(self, path: str | Path, *, legacy_persona: str = ""):
        self.path = Path(path)
        self._legacy_persona = (legacy_persona or "").strip()
        self._content: str = ""
        self._loaded: bool = False
        self._lock = asyncio.Lock()

    def _seed_initial_sync(self) -> str:
        if self.path.is_file():
            raw = self.path.read_text(encoding="utf-8")
            return sanitize_soul_text(raw)
        if self._legacy_persona and self._legacy_persona != LEGACY_DEFAULT_PERSONA:
            initial = sanitize_soul_text(self._legacy_persona)
        else:
            initial = DEFAULT_SOUL_CONTENT
        self._write_atomic_sync(initial)
        return initial

    def _write_atomic_sync(self, content: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(content + ("\n" if content else ""), encoding="utf-8")
        tmp.replace(self.path)

    async def load(self) -> str:
        async with self._lock:
            if not self._loaded:
                self._content = await asyncio.to_thread(self._seed_initial_sync)
                self._loaded = True
            return self._content

    def cached_text(self) -> str:
        """Synchronous accessor for RuntimeEngine (0 disk I/O after startup)."""
        if self._loaded:
            return self._content
        if self.path.is_file():
            self._content = sanitize_soul_text(self.path.read_text(encoding="utf-8"))
            self._loaded = True
            return self._content
        return self._legacy_persona or DEFAULT_SOUL_CONTENT

    async def save(self, content: str) -> dict[str, Any]:
        clean = sanitize_soul_text(content)
        async with self._lock:
            await asyncio.to_thread(self._write_atomic_sync, clean)
            self._content = clean
            self._loaded = True
        return self.view()

    def view(self) -> dict[str, Any]:
        text = self.cached_text()
        return {
            "content": text,
            "path": str(self.path),
            "chars": len(text),
            "max_chars": MAX_SOUL_CHARS,
            "presets": [dict(p) for p in SOUL_PRESETS],
        }
