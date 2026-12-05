"""Local desktop/web and Feishu long-connection channel adapters."""
from .feishu import FeishuChannel
from .local import LocalChannel

__all__ = ["FeishuChannel", "LocalChannel"]
