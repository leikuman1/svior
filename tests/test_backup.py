"""Real SQLite snapshots and destructive-operation failure paths, on temp data only."""
from __future__ import annotations

from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from svior.instance import InstanceLock

SPEC = importlib.util.spec_from_file_location(
    "svior_backup", Path(__file__).resolve().parents[1] / "scripts" / "backup.py")
backup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(backup)


@pytest.fixture
def state(tmp_path):
    data, config = tmp_path / "data", tmp_path / "config"
    data.mkdir()
    config.mkdir()
    for name in backup.DATABASES:
        with closing(sqlite3.connect(data / name)) as conn, conn:
            conn.execute("CREATE TABLE evidence (id INTEGER PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO evidence VALUES (1, ?)", (name + " initial",))
    (data / "workspaces" / "task-1").mkdir(parents=True)
    (data / "workspaces" / "task-1" / "note.txt").write_text("workspace initial", "utf-8")
    (config / "svior.json").write_text(json.dumps({"data_dir": str(data)}), "utf-8")
    (config / "optional.env").write_text("MOCK_SETTING=test\n", "utf-8")
    os.chmod(data, 0o700)
    os.chmod(config, 0o700)
    os.chmod(config / "svior.json", 0o600)
    return SimpleNamespace(data=data, config=config, snapshot=tmp_path / "snapshot",
                           previous=tmp_path / "previous", base=tmp_path)


def create(state, **kwargs):
    return backup.create_snapshot(state.data, state.config, state.snapshot,
                                  offline=True, **kwargs)


def restore(state, **kwargs):
    return backup.restore_snapshot(state.snapshot, state.data, state.config,
                                   state.previous, confirm_restore=True, offline=True,
                                   **kwargs)


def value(data, name):
    with closing(sqlite3.connect(data / name)) as conn, conn:
        return conn.execute("SELECT value FROM evidence WHERE id = 1").fetchone()[0]


def change(state):
    for name in backup.DATABASES:
        with closing(sqlite3.connect(state.data / name)) as conn, conn:
            conn.execute("UPDATE evidence SET value = 'current'")
    (state.data / "workspaces" / "task-1" / "note.txt").write_text("current", "utf-8")
    (state.config / "svior.json").write_text('{"marker": "current"}', "utf-8")
    (state.data / "new-file").write_text("preserve me", "utf-8")


def assert_current(state):
    assert all(value(state.data, name) == "current" for name in backup.DATABASES)
    assert (state.data / "workspaces" / "task-1" / "note.txt").read_text() == "current"
    assert (state.config / "svior.json").read_text() == '{"marker": "current"}'
    assert (state.data / "new-file").read_text() == "preserve me"


def edit_manifest(state, edit):
    path = state.snapshot / "manifest.json"
    manifest = json.loads(path.read_text("utf-8"))
    edit(manifest)
    path.write_text(json.dumps(manifest), "utf-8")


def test_real_two_database_roundtrip_and_manifest(state):
    manifest = create(state)
    lock = state.data / backup.LOCK
    inode = lock.stat().st_ino
    assert manifest["version"] == 1
    assert manifest["sqlite_validated"] is True
    assert manifest["source"] == {"data_dir": str(state.data), "config_dir": str(state.config)}
    assert manifest["platform"] == sys.platform
    assert manifest["application"]["version"]
    assert manifest["created_at"]
    assert not (state.snapshot / "data" / backup.LOCK).exists()
    assert not any("initial" in str(entry) for entry in manifest["entries"])
    assert backup.verify_snapshot(state.snapshot) == manifest
    change(state)
    result = restore(state)
    assert result["restored"]
    assert lock.stat().st_ino == inode
    assert (state.data / "workspaces" / "task-1" / "note.txt").read_text() == "workspace initial"
    assert not (state.data / "new-file").exists()
    for name in backup.DATABASES:
        assert value(state.data, name) == name + " initial"
        assert value(state.previous / "data", name) == "current"
    assert (state.previous / "data" / "new-file").read_text() == "preserve me"
    assert json.loads((state.config / "svior.json").read_text())["data_dir"] == str(state.data)
    if os.name == "posix":
        assert (state.config.stat().st_mode & 0o777) == 0o700
        assert ((state.config / "svior.json").stat().st_mode & 0o777) == 0o600
        entry = next(e for e in manifest["entries"] if e["path"] == "config/svior.json")
        assert (state.config / "svior.json").stat().st_uid == entry["uid"]
    assert not list(state.base.glob(".svior-*"))


def test_backup_and_restore_conflicting_lock_even_offline(state):
    create(state)
    lock = InstanceLock(state.data / backup.LOCK)
    lock.acquire()
    try:
        with pytest.raises(RuntimeError):
            backup.create_snapshot(state.data, state.config, state.base / "other", offline=True)
        with pytest.raises(RuntimeError):
            restore(state)
        assert not state.previous.exists()
    finally:
        lock.release()
    assert (state.data / backup.LOCK).exists()


def test_maintenance_lock_remains_held_during_restore_replacement(state, monkeypatch):
    create(state)
    change(state)
    rename = backup.os.rename
    calls = []

    def guarded(source, target):
        contender = InstanceLock(state.data / backup.LOCK)
        with pytest.raises(RuntimeError):
            contender.acquire()
        calls.append(str(source))
        return rename(source, target)

    monkeypatch.setattr(backup.os, "rename", guarded)
    restore(state)
    assert calls


@pytest.mark.parametrize("target", ["existing", "nested_data", "nested_config", "ancestor"])
def test_backup_refuses_existing_or_nested_targets(state, target):
    path = {"existing": state.base / "existing", "nested_data": state.data / "snapshot",
            "nested_config": state.config / "snapshot", "ancestor": state.base}[target]
    if target == "existing":
        path.mkdir()
        (path / "keep").write_text("untouched")
    with pytest.raises(backup.BackupError):
        backup.create_snapshot(state.data, state.config, path, offline=True)
    assert all(value(state.data, name).endswith(" initial") for name in backup.DATABASES)
    if target == "existing":
        assert (path / "keep").read_text() == "untouched"


def test_backup_copy_error_preserves_source_and_never_publishes(state, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("disk full injected")
    monkeypatch.setattr(backup.shutil, "copy2", fail)
    with pytest.raises(OSError, match="disk full"):
        create(state)
    assert not state.snapshot.exists()
    assert not list(state.base.glob(".svior-*"))
    assert all(value(state.data, name).endswith(" initial") for name in backup.DATABASES)
    # The failed attempt released, but did not unlink, the lock.
    lock = InstanceLock(state.data / backup.LOCK)
    lock.acquire()
    lock.release()


@pytest.mark.parametrize("name", backup.DATABASES)
def test_corrupt_database_rejected_without_publication(state, name):
    (state.data / name).write_bytes(b"not a database")
    with pytest.raises(backup.BackupError, match="SQLite"):
        create(state)
    assert not state.snapshot.exists()
    assert (state.data / name).read_bytes() == b"not a database"


def test_missing_second_database_rejected(state):
    (state.data / backup.DATABASES[1]).unlink()
    with pytest.raises(backup.BackupError, match="Missing required"):
        create(state)
    assert not state.snapshot.exists()


@pytest.mark.parametrize("damage", ["hash", "extra", "missing", "type"])
def test_verify_rejects_payload_tampering(state, damage):
    create(state)
    target = state.snapshot / "data" / "workspaces" / "task-1" / "note.txt"
    if damage == "hash":
        target.write_text("evil")
    elif damage == "extra":
        (target.parent / "extra").write_text("extra")
    elif damage == "missing":
        target.unlink()
    else:
        target.unlink()
        target.mkdir()
    with pytest.raises(backup.BackupError):
        backup.verify_snapshot(state.snapshot)
    with pytest.raises(backup.BackupError):
        restore(state)
    assert not state.previous.exists()


@pytest.mark.parametrize("bad_path", ["../outside", "/outside", "data/../../outside", "data\\file",
                                      "data/C:drive", "data//file", "data/./file", "data/svior.lock"])
def test_manifest_path_traversal_and_lock_payload_rejected(state, bad_path):
    create(state)
    edit_manifest(state, lambda m: m["entries"].append(
        {"path": bad_path, "type": "file", "size": 0, "sha256": "0" * 64, "mode": 0o600}))
    with pytest.raises(backup.BackupError):
        backup.verify_snapshot(state.snapshot)


@pytest.mark.parametrize("field", ["version", "platform", "data_dir", "config_dir"])
def test_restore_refuses_incompatible_format_os_and_source_paths(state, field):
    create(state)
    def alter(manifest):
        if field == "version":
            manifest[field] = 999
        elif field == "platform":
            manifest[field] = "some-other-os"
        else:
            manifest["source"][field] = str(state.base / "elsewhere")
    edit_manifest(state, alter)
    change(state)
    with pytest.raises(backup.BackupError):
        restore(state)
    assert_current(state)
    assert not state.previous.exists()


def test_restore_requires_confirmation(state):
    create(state)
    with pytest.raises(backup.BackupError, match="confirm-restore"):
        backup.restore_snapshot(state.snapshot, state.data, state.config, state.previous,
                                offline=True)
    assert not state.previous.exists()


def test_restore_preservation_target_cannot_exist_or_be_nested(state):
    create(state)
    state.previous.mkdir()
    with pytest.raises(backup.BackupError, match="overwrite"):
        restore(state)
    with pytest.raises(backup.BackupError, match="nested"):
        backup.restore_snapshot(state.snapshot, state.data, state.config, state.data / "old",
                                confirm_restore=True, offline=True)


def test_restore_failure_rolls_back_both_roots_and_preserves_lock(state, monkeypatch):
    create(state)
    change(state)
    inode = (state.data / backup.LOCK).stat().st_ino
    rename = backup.os.rename
    failed = False

    def fail_once(source, target):
        nonlocal failed
        if (not failed and Path(target).parent == state.config
                and Path(source).parent.name == "new"):
            failed = True
            raise OSError("injected config install failure")
        return rename(source, target)

    monkeypatch.setattr(backup.os, "rename", fail_once)
    with pytest.raises(backup.BackupError, match="rollback completed"):
        restore(state)
    assert failed
    assert_current(state)
    assert (state.data / backup.LOCK).stat().st_ino == inode
    assert value(state.previous / "data", backup.DATABASES[0]) == "current"
    assert not list(state.base.glob(".svior-*"))


def test_failed_rollback_reports_retained_staging_and_previous_snapshot(state, monkeypatch):
    create(state)
    change(state)
    rename = backup.os.rename
    broken = False

    def fail(source, target):
        nonlocal broken
        if Path(target).parent == state.config and Path(source).parent.name == "new":
            broken = True
            raise OSError("install broken")
        if broken and Path(source).parent.name == "old":
            raise OSError("rollback broken")
        return rename(source, target)

    monkeypatch.setattr(backup.os, "rename", fail)
    with pytest.raises(backup.BackupError, match="ROLLBACK INCOMPLETE.*retain staging.*previous state"):
        restore(state)
    assert state.previous.exists()
    assert value(state.previous / "data", backup.DATABASES[0]) == "current"
    assert list(state.base.glob(".svior-restore-*"))
    assert (state.data / backup.LOCK).exists()


def test_current_corruption_is_preserved_but_does_not_block_recovery(state):
    create(state)
    (state.data / backup.DATABASES[0]).write_bytes(b"corrupt current state")
    restore(state)
    assert value(state.data, backup.DATABASES[0]).endswith(" initial")
    assert (state.previous / "data" / backup.DATABASES[0]).read_bytes() == b"corrupt current state"
    manifest = json.loads((state.previous / "manifest.json").read_text())
    assert manifest["sqlite_validated"] is False
    with pytest.raises(backup.BackupError, match="SQLite"):
        backup.verify_snapshot(state.previous)


def test_restore_staging_corruption_rejected_before_current_replacement(state, monkeypatch):
    create(state)
    change(state)
    copy = backup._copy_tree

    def corrupt(source, target, prefix, **kwargs):
        result = copy(source, target, prefix, **kwargs)
        if target.name == "new" and prefix == "data":
            (target / "workspaces" / "task-1" / "note.txt").write_text("damaged staging")
        return result

    monkeypatch.setattr(backup, "_copy_tree", corrupt)
    with pytest.raises(backup.BackupError, match="hash/size mismatch"):
        restore(state)
    assert_current(state)
    assert not state.previous.exists()


def _symlink(link, target, *, directory=False):
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError:
        pytest.skip("Creating symlinks requires Windows Developer Mode or privilege")


@pytest.mark.parametrize("where", ["data", "config", "lock", "ancestor", "snapshot"])
def test_links_rejected(state, where):
    outside = state.base / "outside"
    outside.mkdir()
    (outside / "file").write_text("outside")
    if where == "ancestor":
        link = state.base / "linked"
        _symlink(link, state.data, directory=True)
        with pytest.raises(backup.BackupError, match="links/reparse"):
            backup.create_snapshot(link, state.config, state.snapshot, offline=True)
        return
    if where == "snapshot":
        create(state)
        path = state.snapshot / "data" / "link"
        _symlink(path, outside, directory=True)
        with pytest.raises(backup.BackupError, match="links/reparse"):
            backup.verify_snapshot(state.snapshot)
        return
    path = (state.data / backup.LOCK if where == "lock"
            else getattr(state, where) / "link")
    _symlink(path, outside / "file")
    with pytest.raises(backup.BackupError, match="links/reparse"):
        create(state)
    assert not state.snapshot.exists()
    assert (outside / "file").read_text() == "outside"


def test_live_wal_bytes_are_preserved_and_read_for_validation_and_restore(state):
    # Connections model a stopped/crashed instance's retained WAL. They are idle:
    # all writes are committed before the maintenance lock is acquired.
    connections = []
    try:
        for name in backup.DATABASES:
            conn = sqlite3.connect(state.data / name)
            connections.append(conn)
            assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute("INSERT INTO evidence VALUES (2, 'committed only in WAL')")
            conn.commit()
        raw = {name + suffix: (state.data / (name + suffix)).read_bytes()
               for name in backup.DATABASES for suffix in ("", "-wal", "-shm")}
        create(state)
        for filename, content in raw.items():
            assert (state.snapshot / "data" / filename).read_bytes() == content
        backup.verify_snapshot(state.snapshot)
        for filename, content in raw.items():
            assert (state.snapshot / "data" / filename).read_bytes() == content
    finally:
        for conn in connections:
            conn.close()
    change(state)
    restore(state)
    for name in backup.DATABASES:
        with closing(sqlite3.connect(state.data / name)) as conn, conn:
            assert conn.execute("SELECT value FROM evidence WHERE id = 2").fetchone() == (
                "committed only in WAL",)


def test_reused_wal_with_valid_stale_tail_is_accepted_and_restores_committed_row(state):
    name = backup.DATABASES[0]
    conn = sqlite3.connect(state.data / name)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.executemany("INSERT INTO evidence (value) VALUES (?)",
                         [("large old WAL " * 1000,) for _ in range(20)])
        conn.commit()
        wal = state.data / (name + "-wal")
        original_size = wal.stat().st_size
        assert conn.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()[0] == 0
        conn.execute("UPDATE evidence SET value = 'new committed WAL generation' WHERE id = 1")
        conn.commit()
        assert wal.stat().st_size == original_size  # old frames remain after the new prefix
        create(state)
        assert (state.snapshot / "data" / wal.name).read_bytes() == wal.read_bytes()
        backup.verify_snapshot(state.snapshot)
    finally:
        conn.close()
    change(state)
    restore(state)
    assert value(state.data, name) == "new committed WAL generation"


def test_archived_wal_tampering_is_caught_by_manifest(state):
    name = backup.DATABASES[0]
    conn = sqlite3.connect(state.data / name)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("INSERT INTO evidence VALUES (2, 'committed WAL row')")
        conn.commit()
        create(state)
    finally:
        conn.close()
    wal = state.snapshot / "data" / (name + "-wal")
    content = bytearray(wal.read_bytes())
    content[-1] ^= 1
    wal.write_bytes(content)
    with pytest.raises(backup.BackupError, match="hash/size mismatch"):
        backup.verify_snapshot(state.snapshot)


def test_sqlite_integrity_detects_damage_even_with_matching_manifest_hash(state):
    create(state)
    db = state.snapshot / "data" / backup.DATABASES[0]
    content = bytearray(db.read_bytes())
    content[100] = 0xFF  # corrupt the first btree page but retain SQLite's file header
    db.write_bytes(content)
    def rehash(manifest):
        for entry in manifest["entries"]:
            if entry["path"] == "data/" + backup.DATABASES[0]:
                entry["sha256"] = backup._hash(db)
    edit_manifest(state, rehash)
    with pytest.raises(backup.BackupError, match="integrity_check"):
        backup.verify_snapshot(state.snapshot)


@pytest.mark.parametrize("active,pid,group", [("active", "22", ""), ("deactivating", "0", ""),
                                             ("inactive", "4", ""), ("inactive", "0", "/fake")])
def test_systemd_rejects_running_or_unverifiable_service(state, monkeypatch, active, pid, group):
    calls = []
    def show(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(stdout=f"LoadState=loaded\nActiveState={active}\n"
                               f"MainPID={pid}\nControlGroup={group}\nJob=0\n")
    monkeypatch.setattr(backup.subprocess, "run", show)
    if group:
        original = Path.read_text
        def events(path, *args, **kwargs):
            if path.name == "cgroup.events":
                return "populated 1\nfrozen 0\n"
            return original(path, *args, **kwargs)
        monkeypatch.setattr(Path, "read_text", events)
    with pytest.raises(backup.BackupError):
        backup.create_snapshot(state.data, state.config, state.snapshot)
    assert calls and all(command[:2] == ["systemctl", "show"] for command in calls)
    assert not state.snapshot.exists()


@pytest.mark.parametrize("properties", ["LoadState=not-found\nActiveState=inactive\nMainPID=0\nJob=0\n",
                                        "LoadState=loaded\nActiveState=inactive\nMainPID=0\nJob=42\n"])
def test_systemd_unknown_unit_or_pending_start_job_rejected(state, monkeypatch, properties):
    monkeypatch.setattr(backup.subprocess, "run",
                        lambda *args, **kwargs: SimpleNamespace(stdout=properties))
    with pytest.raises(backup.BackupError, match="Service must be stopped"):
        backup.create_snapshot(state.data, state.config, state.snapshot)
    assert not state.snapshot.exists()


def test_systemd_unavailable_requires_explicit_offline(state, monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("systemctl")
    monkeypatch.setattr(backup.subprocess, "run", missing)
    with pytest.raises(backup.BackupError, match="--offline"):
        backup.create_snapshot(state.data, state.config, state.snapshot)
    create(state)
    assert state.snapshot.exists()


def test_atomic_publication_never_overwrites_racing_empty_target(state, monkeypatch):
    publish = backup._rename_new
    def race(source, target):
        target.mkdir()
        return publish(source, target)
    monkeypatch.setattr(backup, "_rename_new", race)
    with pytest.raises(OSError):
        create(state)
    assert state.snapshot.is_dir()
    assert not list(state.snapshot.iterdir())
    assert not list(state.base.glob(".svior-backup-*"))


def test_corrupt_copy_is_rejected_even_when_sqlite_is_unaffected(state, monkeypatch):
    copy = backup.shutil.copy2

    def corrupt(source, target, *args, **kwargs):
        result = copy(source, target, *args, **kwargs)
        if Path(source).name == "note.txt":
            Path(target).write_text("silently damaged copy")
        return result

    monkeypatch.setattr(backup.shutil, "copy2", corrupt)
    with pytest.raises(backup.BackupError, match="copy verification failed"):
        create(state)
    assert not state.snapshot.exists()
    assert (state.data / "workspaces" / "task-1" / "note.txt").read_text() == "workspace initial"


def test_restore_refuses_replacement_if_current_preservation_fails(state, monkeypatch):
    create(state)
    change(state)
    def full(*args, **kwargs):
        raise OSError("preservation disk full")
    monkeypatch.setattr(backup, "_write_snapshot", full)
    with pytest.raises(backup.BackupError, match="preservation disk full.*rollback completed"):
        restore(state)
    assert_current(state)
    assert not state.previous.exists()
    assert not list(state.base.glob(".svior-restore-*"))


def test_systemd_stopped_no_processes_allows_maintenance(state, monkeypatch):
    real_run = backup.subprocess.run
    calls = []
    def show(command, **kwargs):
        if command[0] != "systemctl":
            return real_run(command, **kwargs)
        calls.append(command)
        return SimpleNamespace(stdout="LoadState=loaded\nActiveState=inactive\n"
                               "MainPID=0\nControlGroup=\nJob=0\n")
    monkeypatch.setattr(backup.subprocess, "run", show)
    backup.create_snapshot(state.data, state.config, state.snapshot)
    assert len(calls) == 1
    assert calls[0][:2] == ["systemctl", "show"]
    backup.verify_snapshot(state.snapshot)


@pytest.mark.skipif(os.name != "posix", reason="POSIX numeric uid/gid semantics")
def test_ownership_failure_is_detected_before_replacement(state, monkeypatch):
    create(state)
    change(state)
    edit_manifest(state, lambda m: m["entries"][0].update(uid=os.getuid() + 1234))
    def denied(*args, **kwargs):
        raise PermissionError("chown denied")
    monkeypatch.setattr(backup.os, "chown", denied)
    with pytest.raises(backup.BackupError, match="chown denied"):
        restore(state)
    assert_current(state)
    assert not state.previous.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX numeric uid/gid semantics")
def test_new_lock_owned_like_data_directory(state):
    create(state)
    info = (state.data / backup.LOCK).stat()
    owner = state.data.stat()
    assert (info.st_uid, info.st_gid) == (owner.st_uid, owner.st_gid)
    assert info.st_mode & 0o777 == 0o600


def test_cli_direct_script_from_unrelated_directory_without_pythonpath(state):
    script = Path(backup.__file__)
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    command = [sys.executable, str(script), "backup", "--data-dir", str(state.data),
               "--config-dir", str(state.config), "--output", str(state.snapshot), "--offline"]
    result = subprocess.run(command, cwd=state.base, env=env, capture_output=True,
                            text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["ok"] is True
    result = subprocess.run([sys.executable, str(script), "verify", "--snapshot", str(state.snapshot)],
                            cwd=state.base, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    change(state)
    command = [sys.executable, str(script), "restore", "--snapshot", str(state.snapshot),
               "--data-dir", str(state.data), "--config-dir", str(state.config),
               "--save-current", str(state.previous), "--offline"]
    result = subprocess.run(command, cwd=state.base, env=env, capture_output=True,
                            text=True, timeout=30)
    assert result.returncode == 1
    assert "confirm-restore" in result.stderr
    assert_current(state)
    result = subprocess.run(command + ["--confirm-restore"], cwd=state.base, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["ok"] is True
