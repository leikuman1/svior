"""One-command frozen-exe Windows smoke.

Runs the PyInstaller bundle offscreen with an isolated config:
- verifies the frozen bundle imports the frameworks at their locked versions
- drives a mocked planner/executor/reviewer cycle through --framework-smoke
- launches the web service and polls /api/snapshot until it answers
- forcibly stops the PyInstaller process tree and checks database creation
This verifies frozen startup, framework wiring and web serving only. No real
model key, LLM endpoint, or QQ connection is used.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXE = ROOT / "dist" / "hub" / "svior.exe"
FRAMEWORKS = ("deepagents", "langchain", "langchain-openai", "langgraph",
              "langgraph-checkpoint-sqlite")


def main() -> int:
    global EXE
    parser = argparse.ArgumentParser()
    parser.add_argument("--exe", type=Path, default=EXE)
    EXE = parser.parse_args().exe.resolve()
    if not EXE.is_file():
        print(json.dumps({"ok": False, "error": f"missing {EXE}"}))
        return 1
    with tempfile.TemporaryDirectory(prefix="svior-exe-smoke-",
                                     ignore_cleanup_errors=True) as temp:
        home = Path(temp)
        config = {"llm": {"api_key": "", "fallback_models": []},
                  "napcat": {"enabled": False}, "data_dir": str(home / "data")}
        path = home / "svior.json"
        path.write_text(json.dumps(config), "utf-8")
        env = dict(os.environ)
        for name in list(env):
            if name.upper().endswith(("_API_KEY", "_API_TOKEN")):
                env.pop(name, None)
        # Prevent inherited tracing configuration from making the smoke contact a service.
        env.update(LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false")
        diagnose = subprocess.run([str(EXE), "--diagnose", "--config", str(path)],
                                  capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", env=env, timeout=90)
        if diagnose.returncode != 0:
            print(json.dumps({"ok": False, "stage": "diagnose",
                              "stdout": diagnose.stdout[-1000:], "stderr": diagnose.stderr[-1000:]}))
            return 1
        try:
            report = json.loads(diagnose.stdout)
            locked = tomllib.loads((ROOT / "uv.lock").read_text("utf-8"))
            expected = {p["name"]: p["version"] for p in locked["package"]
                        if p["name"] in FRAMEWORKS}
            actual = report["frameworks"]
            if (set(expected) != set(FRAMEWORKS)
                    or any(actual.get(name) != version for name, version in expected.items())
                    or report.get("storage") != "ok"):
                print(json.dumps({"ok": False, "stage": "frameworks",
                                  "expected": expected, "actual": actual,
                                  "storage": report.get("storage")}))
                return 1
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            print(json.dumps({"ok": False, "stage": "diagnose-output", "error": str(exc),
                              "stdout": diagnose.stdout[-1000:]}))
            return 1
        framework = subprocess.run([str(EXE), "--framework-smoke"], capture_output=True,
                                   text=True, encoding="utf-8", errors="replace",
                                   env=env, timeout=90)
        try:
            framework_report = json.loads(framework.stdout)
            framework_ok = (framework.returncode == 0
                            and framework_report.get("ok") is True
                            and framework_report.get("framework_task") == "accepted"
                            and framework_report.get("artifact_verified") is True)
        except (AttributeError, ValueError):
            framework_report = None
            framework_ok = False
        if not framework_ok:
            print(json.dumps({"ok": False, "stage": "framework-runtime",
                              "report": framework_report, "code": framework.returncode,
                              "stdout": framework.stdout[-1000:],
                              "stderr": framework.stderr[-1000:]}))
            return 1
        port = 18790
        proc = subprocess.Popen([str(EXE), "--config", str(path), "--port", str(port),
                                 "--no-browser"], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", errors="replace")
        try:
            served = False
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/api/snapshot", timeout=2) as r:
                        served = r.status == 200 and json.loads(r.read()).get("status") is not None
                        if served:
                            break
                except Exception:
                    time.sleep(0.5)
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=10)
                print(json.dumps({"ok": False, "stage": "startup", "code": proc.returncode,
                                  "stdout": out[-1000:], "stderr": err[-1000:]}))
                return 1
            # PyInstaller onefile runs a bootloader parent + server child; a
            # plain terminate kills only the parent and leaves the child
            # holding the pipes. Kill the whole tree instead.
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, timeout=15)
            out, err = proc.communicate(timeout=30)
            db = home / "data" / "svior.db"
            ok = served and db.is_file() and db.stat().st_size > 0
            print(json.dumps({"ok": ok, "diagnose": report,
                              "framework_runtime": framework_report,
                              "web_served": served, "port": port,
                              "database": str(db),
                              "exit_code": proc.returncode,
                              "stderr": err[-600:]}, ensure_ascii=False))
            return 0 if ok else 1
        finally:
            if proc.poll() is None:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True, timeout=15)
                proc.communicate(timeout=10)


if __name__ == "__main__":
    raise SystemExit(main())
