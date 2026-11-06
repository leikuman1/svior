"""Goal Bot desktop prototype. No SDK is imported by this entry point."""

import argparse
import sys
from pathlib import Path

from PySide6.QtCore import QTimer, QUrl
from PySide6.QtGui import QFont, QFontDatabase, QGuiApplication, QIcon
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle

from backend.bridge import DemoBridge

ROOT = Path(__file__).resolve().parent


def background_url(root: Path = ROOT) -> QUrl:
    """Prefer the public asset path, then the supplied original artwork."""
    for path in (root / "assets/background.png", root / "assets/image/background.png"):
        if path.is_file():
            return QUrl.fromLocalFile(str(path))
    return QUrl()


def create_app(argv: list[str] | None = None):
    QQuickStyle.setStyle("Basic")
    app = QGuiApplication.instance() or QGuiApplication(argv if argv is not None else sys.argv)
    app.setApplicationName("Goal Bot")
    app.setOrganizationName("Goal Bot")
    app.setWindowIcon(QIcon(str(ROOT / "assets/icons/goal-bot.svg")))
    available = set(QFontDatabase.families())
    family = next((name for name in ("Microsoft YaHei UI", "Microsoft YaHei", "Noto Sans CJK SC", "PingFang SC", "Segoe UI") if name in available), app.font().family())
    font = QFont(family)
    font.setPixelSize(13)
    app.setFont(font)

    bridge = DemoBridge()
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty("demo", bridge)
    engine.rootContext().setContextProperty("appFont", family)
    engine.rootContext().setContextProperty("backgroundUrl", background_url())
    screen = app.primaryScreen().availableGeometry()
    engine.setInitialProperties({"width": min(1440, screen.width()), "height": min(900, screen.height())})
    engine.load(QUrl.fromLocalFile(str(ROOT / "qml/Main.qml")))
    return app, engine, bridge


def main() -> int:
    parser = argparse.ArgumentParser(description="Goal Bot · Qt Quick desktop demo")
    parser.add_argument("--smoke-test", action="store_true", help="Open the native window, then exit after rendering")
    parser.add_argument("--screenshot", type=Path, help="Save the rendered window as a PNG")
    args = parser.parse_args()
    app, engine, bridge = create_app([sys.argv[0]])
    if not engine.rootObjects():
        return 1
    result = 0

    def capture():
        nonlocal result
        if args.screenshot:
            args.screenshot.parent.mkdir(parents=True, exist_ok=True)
            if not engine.rootObjects()[0].grabWindow().save(str(args.screenshot)):
                print("Could not save window screenshot", file=sys.stderr)
                result = 1
        if args.smoke_test:
            app.quit()

    if args.smoke_test or args.screenshot:
        QTimer.singleShot(1000, capture)
    app.exec()
    # Keep context objects alive until QML has been torn down.
    del engine
    del bridge
    return result


if __name__ == "__main__":
    raise SystemExit(main())
