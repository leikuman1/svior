"""Offline whole-instance snapshots. Run with this release's Python interpreter.

Snapshots contain secrets: keep the output parent private. This tool never starts
or stops services. --offline is an explicit assertion that all writers are stopped;
it bypasses systemd inspection, never the application's instance lock.
"""
from __future__ import annotations

import argparse
import ctypes
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
import tomllib

# Direct execution puts scripts/, rather than the release root, on sys.path.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from svior.instance import InstanceLock

FORMAT = "svior-offline-snapshot"
VERSION = 1
LOCK = "svior.lock"
DATABASES = ("svior.db", "graph-checkpoints.db")


class BackupError(RuntimeError):
    """A maintenance precondition or verification failed."""


def _plain(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise BackupError(f"Symbolic links/reparse points are forbidden: {path}")
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise BackupError(f"Special files are forbidden: {path}")
    return info


def _absolute(path: Path, *, exists: bool = True) -> Path:
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise BackupError(f"Use an absolute path without '..': {path}")
    for part in reversed((path, *path.parents)):
        if os.path.lexists(part):
            _plain(part)
        elif part != path or exists:
            raise BackupError(f"Missing path: {part}")
    if exists and not path.is_dir():
        raise BackupError(f"Expected a directory: {path}")
    return path


def _separate(*paths: Path) -> None:
    for index, first in enumerate(paths):
        for second in paths[index + 1:]:
            if first == second or first in second.parents or second in first.parents:
                raise BackupError(f"Paths must be disjoint, never nested: {first}, {second}")


def _new_target(path: Path) -> Path:
    path = _absolute(path, exists=False)
    if os.path.lexists(path):
        raise BackupError(f"Refusing to overwrite existing target: {path}")
    return path


def _rename_new(source: Path, target: Path) -> None:
    """Atomic directory publication without POSIX rename's empty-dir overwrite."""
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        try:
            rename = libc.renameat2
        except AttributeError as exc:
            raise BackupError("Atomic no-replace publication requires Linux renameat2") from exc
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
                           ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1) != 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(target))
    elif os.name == "nt":
        os.rename(source, target)  # Windows refuses an existing destination.
    else:
        raise BackupError("Atomic snapshot publication is supported on Linux and Windows")


def require_stopped(service: str, offline: bool) -> None:
    if offline:
        return
    if (not service or service.startswith("-")
            or any(char.isspace() for char in service) or any(char in service for char in "*/?[]")):
        raise BackupError("Use one explicit systemd service name, without globs")
    try:
        result = subprocess.run(
            ["systemctl", "show", service, "--no-pager",
             "--property=LoadState,ActiveState,MainPID,ControlGroup,Job"],
            capture_output=True, text=True, timeout=15, check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BackupError("Cannot inspect systemd; stop all writers and explicitly use --offline "
                          "only for a non-systemd/test installation") from exc
    values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if (values.get("LoadState") != "loaded"
            or values.get("ActiveState") not in {"inactive", "failed"}
            or values.get("MainPID") != "0" or values.get("Job", "0") not in {"", "0"}):
        raise BackupError("Service must be stopped with no pending job or main process")
    group = values.get("ControlGroup", "")
    if group:
        parts = PurePosixPath(group)
        if not parts.is_absolute() or ".." in parts.parts:
            raise BackupError("Invalid systemd cgroup path")
        events = Path("/sys/fs/cgroup").joinpath(*parts.parts[1:]) / "cgroup.events"
        try:
            state = dict(line.split() for line in events.read_text().splitlines())
        except FileNotFoundError:
            if not Path("/sys/fs/cgroup/cgroup.controllers").is_file() or events.parent.exists():
                raise BackupError("Cannot establish that the service cgroup is empty (cgroup v2 required)")
        except (OSError, ValueError) as exc:
            raise BackupError("Cannot inspect the service cgroup") from exc
        else:
            if state.get("populated") != "0":
                raise BackupError("The service cgroup still contains processes")


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _metadata(info: os.stat_result) -> dict:
    result = {"mode": stat.S_IMODE(info.st_mode)}
    if os.name == "posix":
        result.update(uid=info.st_uid, gid=info.st_gid)
    return result


def _walk(root: Path, prefix: str, *, skip_lock: bool = False):
    def visit(path: Path, relative: str):
        info = _plain(path)
        yield path, relative, info
        if stat.S_ISDIR(info.st_mode):
            for child in sorted(path.iterdir()):
                if skip_lock and path == root and child.name == LOCK:
                    if not stat.S_ISREG(_plain(child).st_mode):
                        raise BackupError("Instance lock must be a regular file")
                    continue
                yield from visit(child, relative + "/" + child.name)
    yield from visit(root, prefix)


def _copy_tree(source: Path, target: Path, prefix: str, *, skip_lock=False) -> list[dict]:
    entries = []
    directories = []
    for path, relative, info in _walk(source, prefix, skip_lock=skip_lock):
        suffix = PurePosixPath(relative).parts[1:]
        destination = target.joinpath(*suffix)
        _entry_path(relative)
        entry = {"path": relative, **_metadata(info)}
        if stat.S_ISDIR(info.st_mode):
            destination.mkdir(mode=0o700)
            directories.append((destination, entry["mode"]))
            entry["type"] = "directory"
        else:
            digest = _hash(path)
            shutil.copy2(path, destination)
            after = _plain(path)
            if (info.st_size != after.st_size or info.st_mtime_ns != after.st_mtime_ns
                    or _hash(path) != digest or _hash(destination) != digest
                    or destination.stat().st_size != info.st_size):
                raise BackupError(f"Source changed or copy verification failed: {path}")
            entry.update(type="file", size=info.st_size, sha256=digest)
        entries.append(entry)
    for path, mode in reversed(directories):
        os.chmod(path, mode)
    return entries


def _check_databases(data: Path) -> None:
    # Checking only disposable copies preserves the exact archived DB/WAL/SHM.
    # SQLite decides the valid committed WAL prefix, including legal reused tails.
    # integrity_check cannot prove that a pre-existing damaged WAL lost no commits;
    # hashes prove byte preservation, not recovery of already-corrupt source data.
    with tempfile.TemporaryDirectory(prefix="svior-sqlite-check-") as temp:
        scratch = Path(temp)
        for name in DATABASES:
            source = data / name
            if not source.is_file():
                raise BackupError(f"Missing required SQLite database: {source}")
            with source.open("rb") as stream:
                if stream.read(16) != b"SQLite format 3\x00":
                    raise BackupError(f"Invalid SQLite database header: {source}")
            destination = scratch / name
            shutil.copy2(source, destination)
            wal = data / (name + "-wal")
            if wal.exists():
                shutil.copy2(wal, scratch / wal.name)
            # SHM is preserved in the archive, but rebuilt here; stale crash-time
            # shared-memory state must not decide which committed WAL pages we read.
            try:
                with closing(sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True)) as conn:
                    rows = conn.execute("PRAGMA integrity_check").fetchall()
                if rows != [("ok",)]:
                    raise BackupError(f"SQLite integrity_check failed: {source}")
            except sqlite3.Error as exc:
                raise BackupError(f"SQLite integrity_check failed: {source}: {exc}") from exc


def _application() -> dict:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    try:
        result = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                                capture_output=True, text=True, timeout=5, check=True)
        revision = result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        revision = None
    return {"version": version, "revision": revision}


def _manifest(data: Path, config: Path, entries: list, validated: bool) -> dict:
    return {"format": FORMAT, "version": VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "platform": sys.platform, "application": _application(),
            "source": {"data_dir": str(data), "config_dir": str(config)},
            "sqlite_validated": validated, "entries": entries}


def _entry_path(value: str) -> tuple[str, ...]:
    if not isinstance(value, str) or "\\" in value or ":" in value or "\x00" in value:
        raise BackupError("Invalid manifest path")
    path = PurePosixPath(value)
    if (path.is_absolute() or path.as_posix() != value or ".." in path.parts
            or not path.parts or path.parts[0] not in {"data", "config"}
            or path.parts == ("data", LOCK)):
        raise BackupError(f"Unsafe manifest path: {value}")
    return path.parts


def _load_manifest(snapshot: Path) -> dict:
    _plain(snapshot / "manifest.json")
    try:
        manifest = json.loads((snapshot / "manifest.json").read_text("utf-8"))
        if (manifest["format"] != FORMAT or type(manifest["version"]) is not int
                or manifest["version"] != VERSION):
            raise BackupError("Unsupported snapshot format/version")
        if not isinstance(manifest["platform"], str):
            raise ValueError("platform")
        if (not isinstance(manifest["application"], dict)
                or not isinstance(manifest["application"]["version"], str)):
            raise ValueError("application version")
        for key in ("data_dir", "config_dir"):
            if not isinstance(manifest["source"][key], str):
                raise ValueError("source path")
        entries = manifest["entries"]
        if not isinstance(entries, list):
            raise ValueError("entries")
        seen = {}
        for entry in entries:
            parts = _entry_path(entry["path"])
            if entry["path"] in seen:
                raise BackupError("Duplicate manifest path")
            if entry["type"] not in {"file", "directory"}:
                raise ValueError("entry type")
            if type(entry["mode"]) is not int or not 0 <= entry["mode"] <= 0o7777:
                raise ValueError("mode")
            for key in ("uid", "gid"):
                if key in entry and (type(entry[key]) is not int or entry[key] < 0):
                    raise ValueError("ownership")
            if entry["type"] == "file":
                if (type(entry["size"]) is not int or entry["size"] < 0
                        or not isinstance(entry["sha256"], str)
                        or len(entry["sha256"]) != 64
                        or any(char not in "0123456789abcdef" for char in entry["sha256"])):
                    raise ValueError("file digest/size")
            if len(parts) > 1:
                parent = "/".join(parts[:-1])
                if seen.get(parent, {}).get("type") != "directory":
                    raise BackupError("Manifest must list directories before their children")
            seen[entry["path"]] = entry
        if any(seen.get(root, {}).get("type") != "directory" for root in ("data", "config")):
            raise BackupError("Missing manifest payload roots")
    except (ValueError, TypeError, KeyError) as exc:
        raise BackupError("Malformed manifest") from exc
    return manifest


def _verify_payload(roots: dict[str, Path], manifest: dict, *, databases=True) -> None:
    actual = {}
    for name, root in roots.items():
        for path, relative, info in _walk(root, name):
            actual[relative] = (path, info)
    expected = {entry["path"]: entry for entry in manifest["entries"]}
    if actual.keys() != expected.keys():
        raise BackupError("Snapshot file/directory inventory differs from manifest")
    for relative, entry in expected.items():
        path, info = actual[relative]
        if stat.S_ISDIR(info.st_mode) != (entry["type"] == "directory"):
            raise BackupError(f"Snapshot entry type mismatch: {relative}")
        if entry["type"] == "file":
            if info.st_size != entry["size"] or _hash(path) != entry["sha256"]:
                raise BackupError(f"Snapshot hash/size mismatch: {relative}")
    if databases:
        _check_databases(roots["data"])


def verify_snapshot(snapshot: Path) -> dict:
    snapshot = _absolute(snapshot)
    if {item.name for item in snapshot.iterdir()} != {"manifest.json", "data", "config"}:
        raise BackupError("Unexpected or missing snapshot root entries")
    manifest = _load_manifest(snapshot)
    _verify_payload({name: snapshot / name for name in ("data", "config")}, manifest)
    return manifest


def _write_snapshot(data: Path, config: Path, target: Path, *, validate=True) -> dict:
    staging = Path(tempfile.mkdtemp(prefix=".svior-backup-", dir=target.parent))
    try:
        entries = _copy_tree(data, staging / "data", "data", skip_lock=True)
        entries += _copy_tree(config, staging / "config", "config")
        manifest = _manifest(data, config, entries, validate)
        _verify_payload({name: staging / name for name in ("data", "config")},
                        manifest, databases=validate)
        with (staging / "manifest.json").open("x", encoding="utf-8") as stream:
            json.dump(manifest, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(staging / "manifest.json", 0o600)
        _rename_new(staging, target)
        return manifest
    finally:
        if staging.exists():
            _cleanup(staging)


def _cleanup(path: Path) -> None:
    # Archived/staged read-only directories must remain removable on Windows too.
    for directory, _, files in os.walk(path):
        os.chmod(directory, 0o700)
        for name in files:
            os.chmod(Path(directory) / name, 0o600)
    shutil.rmtree(path)


def _roots(data: Path, config: Path) -> tuple[Path, Path]:
    data, config = _absolute(data), _absolute(config)
    _separate(data, config)
    lock = data / LOCK
    if os.path.lexists(lock) and not stat.S_ISREG(_plain(lock).st_mode):
        raise BackupError("Instance lock must be a regular file")
    return data, config


@contextmanager
def _maintenance(data: Path, service: str, offline: bool):
    # If maintenance creates the first lock as root, leave it writable by the
    # data directory's service user. Never replace/unlink an existing lock inode.
    path = data / LOCK
    created = not path.exists()
    lock = InstanceLock(path)
    lock.acquire()
    try:
        if created and os.name == "posix":
            owner = data.stat()
            os.chown(path, owner.st_uid, owner.st_gid)
            os.chmod(path, 0o600)
        require_stopped(service, offline)
        yield
    finally:
        lock.release()


def create_snapshot(data: Path, config: Path, target: Path, *, service="svior.service",
                    offline=False) -> dict:
    data, config = _roots(data, config)
    target = _new_target(target)
    _separate(data, config, target)
    with _maintenance(data, service, offline):
        return _write_snapshot(data, config, target)


def _apply_metadata(path: Path, entry: dict) -> None:
    if os.name == "posix":
        if "uid" not in entry or "gid" not in entry:
            raise BackupError("POSIX restore requires recorded numeric ownership")
        info = path.stat()
        if (info.st_uid, info.st_gid) != (entry["uid"], entry["gid"]):
            os.chown(path, entry["uid"], entry["gid"])
    os.chmod(path, entry["mode"])


def restore_snapshot(snapshot: Path, data: Path, config: Path, save_current: Path, *,
                     confirm_restore=False, service="svior.service", offline=False) -> dict:
    if not confirm_restore:
        raise BackupError("Restoring replaces current state; --confirm-restore is required")
    data, config = _roots(data, config)
    snapshot = _absolute(snapshot)
    save_current = _new_target(save_current)
    _separate(data, config, snapshot, save_current)
    with _maintenance(data, service, offline):
        manifest = verify_snapshot(snapshot)
        if manifest["platform"] != sys.platform:
            raise BackupError("Cross-OS restore is unsupported; explicit migration is required")
        if manifest["source"] != {"data_dir": str(data), "config_dir": str(config)}:
            raise BackupError("Restore requires the original absolute data/config paths")
        return _restore_locked(snapshot, data, config, save_current, manifest)


def _restore_locked(snapshot: Path, data: Path, config: Path, save_current: Path,
                    manifest: dict) -> dict:
    roots = {"data": data, "config": config}
    original = {name: _metadata(path.stat()) for name, path in roots.items()}
    original_lock = _metadata((data / LOCK).stat())
    containers = {}
    staged = {}
    moved_old = {name: [] for name in roots}
    installed = {name: [] for name in roots}
    keep_stages = False
    protected = False
    try:
        # Each root's staging/rollback lives on its own filesystem, so /etc and
        # /var/lib and the archive may be separate mounts.
        for name, root in roots.items():
            container = Path(tempfile.mkdtemp(prefix=".svior-restore-", dir=root.parent))
            containers[name] = container
            staged[name] = container / "new"
            _copy_tree(snapshot / name, staged[name], name)
            (container / "old").mkdir(mode=0o700)
        _verify_payload(staged, manifest)
        entries = {entry["path"]: entry for entry in manifest["entries"]}
        # Fail on impossible ownership before touching current data. Applying to
        # staging also restores files' numeric uid/gid when invoked as Linux root.
        for entry in reversed(manifest["entries"]):
            parts = _entry_path(entry["path"])
            _apply_metadata(staged[parts[0]].joinpath(*parts[1:]), entry)
        for name in roots:
            os.chmod(staged[name], entries[name]["mode"] | 0o700)
        # Preserve even corrupt current databases: recovering corruption must not
        # require current SQLite integrity. Hashes/inventory are still verified.
        _write_snapshot(data, config, save_current, validate=False)
        protected = True
        for name, root in roots.items():
            # Scan immediately before mutation, refusing links in current state.
            list(_walk(root, name, skip_lock=(name == "data")))
            os.chmod(root, original[name]["mode"] | 0o700)
            for child in sorted(root.iterdir()):
                if name == "data" and child.name == LOCK:
                    continue
                os.rename(child, containers[name] / "old" / child.name)
                moved_old[name].append(child.name)
            for child in sorted(staged[name].iterdir()):
                os.rename(child, root / child.name)
                installed[name].append(child.name)
        for name, root in roots.items():
            _apply_metadata(root, entries[name])
        if os.name == "posix":
            _apply_metadata(data / LOCK, {"uid": entries["data"]["uid"],
                                          "gid": entries["data"]["gid"], "mode": 0o600})
        return {"save_current": str(save_current), "application": manifest["application"],
                "restored": True}
    except (Exception, KeyboardInterrupt) as exc:
        failures = []
        for name, root in reversed(list(roots.items())):
            try:
                os.chmod(root, original[name]["mode"] | 0o700)
                for child in reversed(installed[name]):
                    os.rename(root / child, staged[name] / child)
                for child in reversed(moved_old[name]):
                    os.rename(containers[name] / "old" / child, root / child)
                _apply_metadata(root, original[name])
            except Exception as rollback_exc:
                failures.append(f"{root}: {rollback_exc}")
        try:
            _apply_metadata(data / LOCK, original_lock)
        except Exception as rollback_exc:
            failures.append(f"lock metadata: {rollback_exc}")
        if failures:
            keep_stages = True
            status = "ROLLBACK INCOMPLETE: " + "; ".join(failures)
            status += "; retain staging: " + ", ".join(map(str, containers.values()))
        else:
            status = "rollback completed (current state preserved)"
        if protected:
            status += f"; previous state snapshot: {save_current}"
        raise BackupError(f"Restore failed: {exc}; {status}") from exc
    finally:
        if not keep_stages:
            for container in containers.values():
                _cleanup(container)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    backup = commands.add_parser("backup", help="Publish a new offline whole-instance snapshot")
    backup.add_argument("--output", type=Path, required=True)
    verify = commands.add_parser("verify", help="Check manifest, hashes and both SQLite databases")
    verify.add_argument("--snapshot", type=Path, required=True)
    restore = commands.add_parser("restore", help="Restore to the original absolute paths")
    restore.add_argument("--snapshot", type=Path, required=True)
    restore.add_argument("--save-current", type=Path, required=True,
                         help="New path preserving current state, including corrupt databases")
    restore.add_argument("--confirm-restore", action="store_true")
    for command in (backup, restore):
        command.add_argument("--data-dir", type=Path, required=True)
        command.add_argument("--config-dir", type=Path, required=True)
        command.add_argument("--service", default="svior.service")
        command.add_argument("--offline", action="store_true",
                             help="Assert all writers stopped without systemd inspection; still locks")
    args = parser.parse_args(argv)
    try:
        if args.command == "verify":
            result = verify_snapshot(args.snapshot)
        elif args.command == "backup":
            result = create_snapshot(args.data_dir, args.config_dir, args.output,
                                     service=args.service, offline=args.offline)
        else:
            result = restore_snapshot(args.snapshot, args.data_dir, args.config_dir,
                                      args.save_current, confirm_restore=args.confirm_restore,
                                      service=args.service, offline=args.offline)
        # Never print settings, environment values, or file contents.
        print(json.dumps({"ok": True, "command": args.command,
                          "application": result.get("application"),
                          "save_current": result.get("save_current")}, ensure_ascii=False))
        return 0
    except (BackupError, OSError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
