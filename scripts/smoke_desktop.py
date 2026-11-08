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
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Config.load and EmbeddingClient can inherit credentials independently. Clear
# them before importing/starting the app; this script runs in its own process.
for name in tuple(os.environ):
    if name.upper().endswith(("API_KEY", "API_TOKEN")) or name.upper() in {
        "NAPCAT_TOKEN", "SVIOR_NAPCAT_TOKEN",
    }:
        os.environ.pop(name, None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QScrollArea

from svior.app import SviorApp
from svior.config import SviorConfig
from svior.desktop.bridge import DesktopBridge
from svior.desktop.window import SviorWindow


PAGES = ("workbench", "chat", "memory", "settings", "identity", "exploration", "governance")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="svior-native-data-") as temp, patch.object(
        httpx.AsyncClient, "send", side_effect=AssertionError("Smoke must not send HTTP requests")
    ) as http_send:
        data = Path(temp)
        output = args.output or Path(tempfile.mkdtemp(prefix="svior-native-preview-"))
        output.mkdir(parents=True, exist_ok=True)
        config = SviorConfig(data_dir=str(data / "data"))
        config.llm.api_key = ""
        config.llm.base_url = "http://127.0.0.1:9/v1"
        config.embedding.enabled = False
        config.embedding.api_key = ""
        config.embedding.base_url = "http://127.0.0.1:9/embedding-v1"
        config.napcat.enabled = False
        config.napcat.token = ""
        config.exploration.enabled = False
        config_path = data / "svior.json"
        config.save(config_path)
        qt = QApplication.instance() or QApplication([])
        qt.setQuitOnLastWindowClosed(False)
        failures: list[tuple[str, str]] = []
        completed: list[str] = []

        def open_window():
            failures.clear()
            completed.clear()
            current = SviorConfig.load(config_path)
            assert not current.llm.resolve_key(), "Smoke inherited a model API key"
            assert not current.embedding.api_key
            assert not current.napcat.enabled and not current.exploration.enabled
            bridge = DesktopBridge(lambda: SviorApp(config_path=str(config_path)))
            bridge.failed.connect(lambda _token, method, error: failures.append((method, error)))
            bridge.completed.connect(lambda _token, method, _result: completed.append(method))
            view = SviorWindow(bridge, current)
            view.show()
            return bridge, view

        bridge, view = open_window()

        def until(condition, description: str, *, check_failures: bool = True):
            deadline = time.monotonic() + 25
            while not condition() and time.monotonic() < deadline:
                qt.processEvents()
                if check_failures and failures:
                    raise AssertionError(f"{description}: {failures}")
                # Release the GIL between event batches so executor work can run.
                time.sleep(0.01)
            if check_failures and failures:
                raise AssertionError(f"{description}: {failures}")
            assert condition(), f"Timed out waiting for {description}: {view.notice.text()}"

        def click(control):
            assert control.isEnabled(), f"Disabled control: {control.text()}"
            ancestor = control.parentWidget()
            while ancestor is not None:
                if isinstance(ancestor, QScrollArea):
                    ancestor.ensureWidgetVisible(control)
                    break
                ancestor = ancestor.parentWidget()
            qt.processEvents()
            QTest.mouseClick(control, Qt.MouseButton.LeftButton)
            qt.processEvents()

        def capture(name: str):
            qt.processEvents()
            assert view.grab().save(str(output / f"{name}.png")), name

        def close_window():
            view.close()
            until(lambda: not bridge.worker.isRunning(), "runtime shutdown", check_failures=False)
            until(lambda: not view.isVisible(), "window close", check_failures=False)

        try:
            until(lambda: view._ready, "initial runtime readiness")
            assert len(view.nav_buttons) == view.pages.count() == len(PAGES)
            for index, name in enumerate(PAGES):
                click(view.nav_buttons[index])
                assert view.pages.currentIndex() == index
                capture(name)

            view.switch_page(2)
            view.memory_input.setPlainText("原生界面验证临时记忆")
            click(view.add_memory_button)
            until(lambda: view.memory_list.count() == 1, "real memory addition")
            view.memory_search.setText("不存在的冒烟搜索词")
            assert view.memory_list.count() == 0
            view.memory_search.setText("原生界面")
            assert view.memory_list.count() == 1
            view.memory_list.setCurrentRow(0)
            click(view.revoke_button)
            until(lambda: view.memory_list.count() == 0, "real memory revocation")

            view.switch_page(4)
            assert view.binding_list.count() == 0
            view.qq_owner_input.setText("1000000001")
            click(view.bind_owner_button)
            until(lambda: view.binding_list.count() == 1, "real async owner binding")
            assert "1000000001" in view.binding_list.item(0).text()
            capture("identity-bound")
            view.binding_list.setCurrentRow(0)
            click(view.unbind_owner_button)
            until(lambda: view.binding_list.count() == 0, "real async owner unbinding")

            # Widget names below follow the desktop's public smoke-test surface.
            # Every credential remains blank; a distinct embedding endpoint and
            # independent role model names must survive the settings round trip.
            view.switch_page(3)
            view.api_base.setText("http://127.0.0.1:9/smoke-primary")
            view.api_model.setText("smoke-primary-model")
            assert not view.api_key.text() and not view.napcat_token.text()
            view.embedding_enabled.setChecked(False)
            view.embedding_base.setText("http://127.0.0.1:9/smoke-embedding")
            view.embedding_model.setText("smoke-embedding-model")
            assert not view.embedding_key.text()
            for role in ("planner", "executor", "reviewer"):
                view.role_models[role].setText(f"smoke-{role}-model")
            view.napcat_enabled.setChecked(False)
            before = completed.count("save_settings")
            click(view.save_button)
            until(lambda: completed.count("save_settings") == before + 1, "settings save acknowledgement")
            assert "重启" in view.notice.text(), view.notice.text()
            saved = json.loads(config_path.read_text("utf-8"))
            expected = {
                "llm": ("http://127.0.0.1:9/smoke-primary", "smoke-primary-model"),
                "embedding": ("http://127.0.0.1:9/smoke-embedding", "smoke-embedding-model"),
                **{role: ("", f"smoke-{role}-model")
                   for role in ("planner", "executor", "reviewer")},
            }
            for section, (base_url, model) in expected.items():
                assert saved[section]["base_url"] == base_url, section
                assert saved[section]["model"] == model, section
                assert not saved[section]["api_key"], section
            assert not saved["embedding"]["enabled"]
            assert not saved["napcat"]["enabled"] and not saved["napcat"]["token"]
            assert not saved["exploration"]["enabled"]
            capture("settings-saved")

            view.resize(850, 620)
            for index, name in enumerate(PAGES):
                view.switch_page(index)
                capture(f"{name}-small")
            view.resize(1280, 840)
            latencies = []
            for index in range(28):
                start = time.perf_counter()
                click(view.nav_buttons[index % len(PAGES)])
                latencies.append((time.perf_counter() - start) * 1000)
            view.switch_page(0)
            capture("svior-preview")
        finally:
            close_window()

        # A second real app/window loads the saved file after the first worker
        # and SQLite connection have stopped, rather than merely reloading JSON.
        bridge, view = open_window()
        try:
            until(lambda: view._ready, "restarted runtime readiness")
            view.switch_page(3)
            assert view.api_base.text() == expected["llm"][0]
            assert view.api_model.text() == expected["llm"][1]
            assert not view.api_key.text() and not view.napcat_token.text()
            assert not view.embedding_enabled.isChecked()
            assert view.embedding_base.text() == expected["embedding"][0]
            assert view.embedding_model.text() == expected["embedding"][1]
            assert not view.embedding_key.text()
            for role in ("planner", "executor", "reviewer"):
                assert view.role_models[role].text() == expected[role][1], role
            assert not view.napcat_enabled.isChecked()
            assert view.binding_list.count() == 0
            capture("settings-restarted")
            assert not failures, failures
        finally:
            close_window()
        assert not http_send.called, "Smoke attempted an HTTP request"
        print(json.dumps({
            "screenshots": str(output.resolve()), "pages": list(PAGES),
            "navigation_samples": len(latencies),
            "navigation_max_ms": round(max(latencies), 2),
            "navigation_mean_ms": round(sum(latencies) / len(latencies), 2),
            "real_memory_add_search_revoke": True,
            "real_async_identity_bind_unbind": True,
            "settings_saved_without_keys": True,
            "settings_verified_after_restart": True,
            "embedding_and_roles_distinct": True,
            "http_requests": http_send.call_count,
            "worker_shutdown_verified": True,
        }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
