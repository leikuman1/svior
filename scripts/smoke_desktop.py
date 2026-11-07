"""Run real svior QWidget interactions offscreen and capture rendered pages.

Usage: uv run python scripts/smoke_desktop.py [--output DIRECTORY]
Uses an isolated temporary config/database; no model calls or QQ connections.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from svior.app import SviorApp
from svior.config import SviorConfig
from svior.desktop.bridge import DesktopBridge
from svior.desktop.window import SviorWindow


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="svior-native-data-") as temp:
        data = Path(temp)
        output = args.output or Path(tempfile.mkdtemp(prefix="svior-native-preview-"))
        output.mkdir(parents=True, exist_ok=True)
        config = SviorConfig(data_dir=str(data / "data"))
        config_path = data / "svior.json"
        config.save(config_path)
        qt = QApplication.instance() or QApplication([])
        qt.setQuitOnLastWindowClosed(False)
        bridge = DesktopBridge(lambda: SviorApp(config_path=str(config_path)))
        view = SviorWindow(bridge, config)
        view.show()

        def until(condition):
            deadline = time.monotonic() + 25
            while not condition() and time.monotonic() < deadline:
                qt.processEvents()
                # qWait in a very tight Windows loop can starve Python's
                # executor threads; release the GIL between GUI event batches.
                time.sleep(0.01)
            if not condition():
                raise AssertionError(view.notice.text())

        try:
            until(lambda: view._ready)
            for index, name in enumerate(("workbench", "chat", "memory", "settings")):
                QTest.mouseClick(view.nav_buttons[index], Qt.MouseButton.LeftButton)
                qt.processEvents()
                assert view.pages.currentIndex() == index
                assert view.grab().save(str(output / f"{name}.png"))
            view.switch_page(2)
            view.memory_input.setPlainText("原生界面验证临时记忆")
            QTest.mouseClick(view.add_memory_button, Qt.MouseButton.LeftButton)
            until(lambda: view.memory_list.count() == 1)
            view.memory_search.setText("原生界面")
            assert view.memory_list.count() == 1
            view.memory_list.setCurrentRow(0)
            QTest.mouseClick(view.revoke_button, Qt.MouseButton.LeftButton)
            until(lambda: view.memory_list.count() == 0)
            view.resize(850, 620)
            for index, name in ((0, "workbench-small"), (3, "settings-small")):
                view.switch_page(index)
                qt.processEvents()
                assert view.grab().save(str(output / f"{name}.png"))
            view.resize(1280, 840)
            latencies = []
            for index in range(24):
                start = time.perf_counter()
                QTest.mouseClick(view.nav_buttons[index % 4], Qt.MouseButton.LeftButton)
                qt.processEvents()
                latencies.append((time.perf_counter() - start) * 1000)
            view.switch_page(0)
            qt.processEvents()
            view.grab().save(str(output / "svior-preview.png"))
            print(json.dumps({"screenshots": str(output.resolve()), "navigation_max_ms": round(max(latencies), 2), "navigation_mean_ms": round(sum(latencies) / len(latencies), 2), "real_memory_add_search_revoke": True}, ensure_ascii=False))
        finally:
            view.close()
            until(lambda: not bridge.worker.isRunning())
            until(lambda: not view.isVisible())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
