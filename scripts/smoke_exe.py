"""One-command frozen-exe Windows desktop smoke.

Runs the PyInstaller bundle offscreen with an isolated config:
- verifies the frozen Python bundle has the desktop/runtime modules
- launches the real QWidget UI for 8 seconds
- forcibly stops the PyInstaller process tree and checks database creation
This verifies frozen startup only; it does not verify graceful GUI shutdown.
No model key, LLM request, or QQ connection is required.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXE = ROOT / "dist" / "svior.exe"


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
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", SVIOR_HOME=str(home))
        for name in list(env):
            if name.upper().endswith(("_API_KEY", "_API_TOKEN")):
                env.pop(name, None)
        diagnose = subprocess.run([str(EXE), "--diagnose", "--config", str(path)],
                                  capture_output=True, text=True, env=env, timeout=90)
        if diagnose.returncode != 0:
            print(json.dumps({"ok": False, "stage": "diagnose",
                              "stdout": diagnose.stdout[-1000:], "stderr": diagnose.stderr[-1000:]}))
            return 1
        proc = subprocess.Popen([str(EXE), "--config", str(path)], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(8)
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=10)
                print(json.dumps({"ok": False, "stage": "startup", "code": proc.returncode,
                                  "stdout": out[-1000:], "stderr": err[-1000:]}))
                return 1
            # PyInstaller onefile runs a bootloader parent + GUI child; a
            # plain terminate kills only the parent and leaves the child
            # holding the pipes. Kill the whole tree instead.
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, timeout=15)
            out, err = proc.communicate(timeout=30)
            db = home / "data" / "svior.db"
            ok = db.is_file() and db.stat().st_size > 0
            print(json.dumps({"ok": ok, "diagnose": json.loads(diagnose.stdout),
                              "gui_launched": True, "database": str(db),
                              "exit_code": proc.returncode,
                              "stderr": err[-600:]}, ensure_ascii=False))
            return 0 if ok else 1
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=10)


if __name__ == "__main__":
    raise SystemExit(main())
