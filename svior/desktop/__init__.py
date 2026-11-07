"""Native desktop entry point; importing this module does not load Qt."""
from __future__ import annotations


def run_desktop(config_path: str | None = None) -> int:
    """Start the native UI, creating the runtime on its dedicated loop thread."""
    import sys

    from PySide6.QtWidgets import QApplication

    from ..config import SviorConfig
    from .bridge import DesktopBridge
    from .window import SviorWindow

    # Reading config here would be wrong when config_path points to a custom
    # file. The worker emits its sanitised defaults once construction finishes.
    def factory():
        from ..app import SviorApp
        return SviorApp(config_path=config_path)

    qt = QApplication.instance() or QApplication(sys.argv)
    qt.setApplicationName("svior")
    qt.setOrganizationName("svior")
    window = SviorWindow(DesktopBridge(factory), SviorConfig())
    window.show()
    return qt.exec()


__all__ = ["run_desktop"]
