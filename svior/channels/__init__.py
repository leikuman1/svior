"""Local desktop, Feishu long-connection, and legacy Napcat channel adapters."""

from .feishu import FeishuChannel
from .local import LocalChannel
from .napcat import NapcatChannel

__all__ = ["FeishuChannel", "LocalChannel", "NapcatChannel"]
