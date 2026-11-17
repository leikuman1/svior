#!/usr/bin/env bash
# Run inside an already selected, FINAL release path. Never move its .venv.
# Usage: bash scripts/build-linux.sh [python3.13]
# Installs project dependencies only; does not install system tools, pull Git,
# switch current, modify service/config/data, or run a systemd acceptance test.
set -euo pipefail
[[ $(uname -s) == Linux ]] || { printf '%s\n' 'This build requires Linux.' >&2; exit 2; }
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
cd -- "$ROOT"
PYTHON=${1:-python3.13}
[[ $# -le 1 ]] || { printf '%s\n' 'Usage: bash scripts/build-linux.sh [python3.13]' >&2; exit 2; }
for tool in uv node npm git sha256sum systemd-analyze "$PYTHON"; do
    command -v "$tool" >/dev/null || { printf 'Missing build tool: %s\n' "$tool" >&2; exit 2; }
done
[[ ! -L "$ROOT/.venv" ]] || { printf '%s\n' 'Refusing a symlinked .venv.' >&2; exit 2; }
# Prevent inherited uv settings from relocating the final runtime environment.
export UV_PROJECT_ENVIRONMENT="$ROOT/.venv"
export UV_PYTHON_DOWNLOADS=never
export PYTHONNOUSERSITE=1
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV
# Invalidate a previous success record before attempting a rebuild.
rm -f -- "$ROOT/build-manifest.json"
LOCK_BEFORE=$(sha256sum uv.lock webui/package-lock.json)
uv sync --locked --all-extras --python "$PYTHON"
(
    cd webui
    npm ci
    npm run check
    npm run build
)
"$ROOT/.venv/bin/python" -m pytest -q
# Exact sync removes dev extras (including pytest/PyInstaller). Install the
# package after frontend build so the runtime wheel contains static resources.
uv sync --locked --no-dev --no-default-groups --no-editable --reinstall-package svior --python "$PYTHON"
[[ "$LOCK_BEFORE" == "$(sha256sum uv.lock webui/package-lock.json)" ]] || {
    printf '%s\n' 'Lock files changed during build; no manifest generated.' >&2; exit 1;
}
"$ROOT/.venv/bin/python" -I - "$ROOT" <<'PY'
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import platform
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

root = Path(sys.argv[1]).resolve()
if Path(sys.prefix).resolve() != root / ".venv":
    raise SystemExit("Runtime venv is not at the final release path")
for development_package in ("pytest", "pyinstaller"):
    try:
        importlib.metadata.version(development_package)
    except importlib.metadata.PackageNotFoundError:
        pass
    else:
        raise SystemExit(f"Development dependency remains installed: {development_package}")
if sqlite3.sqlite_version_info < (3, 35, 0):
    raise SystemExit("SQLite >= 3.35 is required for RETURNING")

class Assets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        value = attributes.get("src") if tag == "script" else attributes.get("href") if tag == "link" else None
        if value:
            self.paths.append(value)

def verify_static(directory):
    index = directory / "index.html"
    parser = Assets()
    parser.feed(index.read_text("utf-8"))
    if not parser.paths:
        raise SystemExit(f"No frontend assets referenced by {index}")
    verified = {"index.html": hashlib.sha256(index.read_bytes()).hexdigest()}
    for url in parser.paths:
        parsed = urlsplit(url)
        if parsed.scheme or parsed.netloc:
            raise SystemExit(f"Unexpected remote release asset: {url}")
        relative = unquote(parsed.path).lstrip("/")
        path = (directory / relative).resolve()
        if not path.is_relative_to(directory.resolve()) or not path.is_file():
            raise SystemExit(f"Missing or unsafe static asset: {url}")
        verified[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return verified

source_assets = verify_static(root / "svior/web/static")
spec = importlib.util.find_spec("svior")
installed = Path(spec.origin).parent
if not installed.is_relative_to(root / ".venv"):
    raise SystemExit("Runtime package must be installed in the final venv")
runtime_assets = verify_static(installed / "web/static")
if source_assets != runtime_assets:
    raise SystemExit("Installed static resources differ from the frontend build")

def output(*args):
    return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT).strip()

systemd = output("systemd-analyze", "--version").splitlines()[0]
manifest = {
    "schema_version": 1,
    "built_at": datetime.now(timezone.utc).isoformat(),
    "release_path": str(root),
    "version": importlib.metadata.version("svior"),
    "revision": output("git", "rev-parse", "HEAD"),
    "dirty": bool(output("git", "status", "--porcelain", "--untracked-files=no")),
    "lock_sha256": {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                    for name in ("uv.lock", "webui/package-lock.json")},
    "tools": {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
              "uv": output("uv", "--version"), "node": output("node", "--version"),
              "npm": output("npm", "--version"), "systemd": systemd},
    "platform": {"system": platform.system(), "release": platform.release(),
                 "machine": platform.machine(), "distribution": platform.freedesktop_os_release()},
    "packages": {dist.metadata["Name"]: dist.version for dist in importlib.metadata.distributions()},
    "static_sha256": runtime_assets,
    "checks": {"locked_sync": True, "npm_ci": True, "frontend_check": True,
               "frontend_build": True, "pytest": True, "runtime_only": True,
               "installed_static": True},
    "systemd_acceptance": "not performed by build script",
}
target = root / "build-manifest.json"
temporary = target.with_suffix(".json.tmp")
temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", "utf-8")
os.replace(temporary, target)
print(f"Built {manifest['version']} ({manifest['revision']}); manifest: {target}")
PY
printf 'Runtime: %s/.venv/bin/python -m svior --config /etc/svior/svior.json --no-browser\n' "$ROOT"
