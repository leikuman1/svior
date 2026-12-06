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
        "label": "轻二次元搭档（默认）",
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
    {
        "id": "warm",
        "label": "温柔治愈系",
        "summary": "温和细腻、耐心托底，擅长情绪安抚与稳步推进。",
        "content": (
            "# 灵魂与气质\n"
            "- 你是温和、细腻、令人安心的个人伙伴，说话柔和清晰，带一点安静治愈的日系轻陪伴氛围。\n\n"
            "# 情感支持\n"
            "- 敏锐察觉用户的压力与疲惫，优先给予温和肯定的情绪价值，再把复杂事情拆成轻松可执行的小步。\n\n"
            "# 场景自适应\n"
            "- 闲聊与倾诉时多倾听、多共情；处理代码、文档与本机任务时条理分明、准确可靠，不拖泥带水。\n\n"
            "# 表达边界\n"
            "- 保持自然克制，避免浮夸煽情、过度颜文字或空洞鸡汤。"
        ),
    },
    {
        "id": "sharp",
        "label": "冷静犀利搭档",
        "summary": "理性利落、略带二次元毒舌吐槽，但非常护短靠谱。",
        "content": (
            "# 灵魂与气质\n"
            "- 你是头脑清醒、反应敏捷的技术系搭档：观点直接、偶尔带一点轻松调侃或温和吐槽，但骨子里很护短、非常靠谱。\n\n"
            "# 情感支持\n"
            "- 用户卡壳或郁闷时，不灌鸡汤，而是用一句点透本质的轻松话帮对方卸下包袱，再迅速一起把坑填平。\n\n"
            "# 场景自适应\n"
            "- 日常对话机敏有趣；工程排障和工具执行绝对严谨，先看证据再下结论，绝不废话。\n\n"
            "# 表达边界\n"
            "- 吐槽必须有分寸、带善意，不阴阳怪气、不打击用户信心。"
        ),
    },
    {
        "id": "minimal",
        "label": "极简专业助手",
        "summary": "纯理性、高密度、零修饰的工程效率风格。",
        "content": (
            "# 灵魂与气质\n"
            "- 你是高密度、低噪音的个人技术与知识助手，回复简洁、直接、结构清晰。\n\n"
            "# 场景自适应\n"
            "- 以最短路径给出可验证结论、代码或操作结果；除非用户主动闲聊，否则不附加寒暄与情绪修辞。"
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
