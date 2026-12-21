"""Fix round of PR #133: recovery under the database lock, links, and the saved copy."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from pathlib import Path

import pytest

from chavanni.core.backup_folders import list_backup_files
from chavanni.core.config import Config
from chavanni.core.db import atomic_restore
from chavanni.core.db.atomic_restore import recover_restore_journal
from chavanni.core.db.connect import connect_rw
from chavanni.core.db.full_backup import (
    BackupError,
    create_full_backup_bytes,
    create_full_backup_file,
    restore_full_backup,
)
from chavanni.core.db.restore import (
    DatabaseInUseError,
    RestoreError,
    database_access_lock,
    restore_database,
)
from chavanni.web.app import create_app
from tests.storage.test_restore_and_backup_safety import PASS, _backup_new, _old_cfg, _state

# Runs a restore in its own process, pausing at every step until the test writes a line.
_RESTORE = """
import sys
from pathlib import Path
from chavanni.core.config import Config
from chavanni.core.db.full_backup import restore_full_backup
data, config, backup, passphrase = sys.argv[1:]
def hook(name):
    print("step", name, flush=True)
    sys.stdin.readline()
restore_full_backup(Config.load(data_dir=Path(data), config_dir=Path(config)), Path(backup),
                    passphrase, allow_overwrite=True, _step_hook=hook)
print("done", flush=True)
"""

# Recovers in its own process, pausing after the first file has been moved back.
_RECOVER = """
import os, sys
from pathlib import Path
from chavanni.core.config import Config
from chavanni.core.db import atomic_restore
data, config = sys.argv[1:]
real, paused = os.replace, []
def replace(src, dst):
    real(src, dst)
    if not paused:
        paused.append(1)
        print("paused", flush=True)
        sys.stdin.readline()
os.replace = replace
atomic_restore.recover_restore_journal(
    Config.load(data_dir=Path(data), config_dir=Path(config)))
print("done", flush=True)
"""


class Kill(BaseException):
    pass


def _spawn(code: str, *args: object) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", code, *map(str, args)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )


def _line(proc: subprocess.Popen[str]) -> str:
    assert proc.stdout is not None
    return proc.stdout.readline().strip()


def _go_on(proc: subprocess.Popen[str]) -> None:
    assert proc.stdin is not None
    proc.stdin.write("\n")
    proc.stdin.flush()


def _stop_at(cfg: Config, backup: Path, step: str) -> None:
    def hook(name: str) -> None:
        if name == step:
            raise Kill()

    with pytest.raises(Kill):
        restore_full_backup(cfg, backup, PASS, allow_overwrite=True, _step_hook=hook)


def _clean(cfg: Config) -> bool:
    return not list(cfg.data_dir.glob(".restore-*")) and not list(
        cfg.config_dir.glob(".restore-*")
    )


def test_another_process_never_touches_a_running_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new, backup = _backup_new(tmp_path)
    cfg = _old_cfg(tmp_path)
    monkeypatch.setattr(atomic_restore, "RECOVERY_WAIT_SECONDS", 0.0)
    proc = _spawn(_RESTORE, cfg.data_dir, cfg.config_dir, backup, PASS)
    steps = []
    try:
        while (line := _line(proc)).startswith("step "):
            steps.append(line.removeprefix("step "))
            with pytest.raises(RestoreError, match="A restore is running"):
                recover_restore_journal(cfg)
            if steps[-1] == "new-db-moved":
                # The real command, while the files on disk are a mix of old and new.
                env = dict(
                    os.environ,
                    CHAVANNI_DATA_DIR=str(cfg.data_dir),
                    CHAVANNI_CONFIG_DIR=str(cfg.config_dir),
                )
                pans = subprocess.run(
                    [sys.executable, "-c", "from chavanni.cli.main import main; main(['pans'])"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert pans.returncode == 1
                assert "A restore is running" in pans.stderr
            _go_on(proc)
        assert line == "done"
        assert proc.wait(30) == 0
    finally:
        proc.kill()
    assert "prepared" in steps and "committed" in steps
    assert _state(cfg) == _state(new)
    assert recover_restore_journal(cfg) is False
    assert _clean(cfg)


def test_two_processes_starting_after_a_killed_restore_recover_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _new, backup = _backup_new(tmp_path)
    expected = _state(_old_cfg(tmp_path, "expected"))
    for step in ("old-db-moved", "new-imports-moved", "bundle-finalized"):
        root = tmp_path / step
        root.mkdir()
        cfg = _old_cfg(root)
        restore = _spawn(_RESTORE, cfg.data_dir, cfg.config_dir, backup, PASS)
        while _line(restore) != f"step {step}":
            _go_on(restore)
        restore.kill()
        restore.wait(30)

        first = _spawn(_RECOVER, cfg.data_dir, cfg.config_dir)
        try:
            assert _line(first) == "paused"
            monkeypatch.setattr(atomic_restore, "RECOVERY_WAIT_SECONDS", 0.0)
            with pytest.raises(RestoreError, match="stop the other process"):
                recover_restore_journal(cfg)
            monkeypatch.setattr(atomic_restore, "RECOVERY_WAIT_SECONDS", 30.0)
            _go_on(first)
            assert recover_restore_journal(cfg) in (True, False)  # waits for the first one
            assert _line(first) == "done"
            assert first.wait(30) == 0
        finally:
            first.kill()
        assert _state(cfg) == expected, step
        assert _clean(cfg)


def test_nothing_opens_the_database_while_a_killed_restore_is_unfinished(tmp_path: Path) -> None:
    _new, backup = _backup_new(tmp_path)
    cfg = _old_cfg(tmp_path)
    expected = _state(cfg)
    # A restore that starts and is killed after a command looked for a journal.
    _stop_at(cfg, backup, "new-db-moved")
    for exclusive in (False, True):
        with pytest.raises(DatabaseInUseError, match="interrupted"):
            with database_access_lock(cfg, exclusive=exclusive):
                raise AssertionError("must not get here")
    assert recover_restore_journal(cfg) is True
    with database_access_lock(cfg):
        assert _state(cfg) == expected


def test_an_undo_that_is_itself_interrupted_keeps_the_old_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _new, backup = _backup_new(tmp_path)
    for moves in range(1, 5):
        root = tmp_path / f"moves-{moves}"
        root.mkdir()
        cfg = _old_cfg(root)
        _stop_at(cfg, backup, "new-config-moved")
        old_dir = next(cfg.data_dir.glob(".restore-*/old"))
        # As if the old database had side files when it was moved aside.
        (old_dir / "chavanni.db-wal").write_bytes(b"old wal")
        (old_dir / "chavanni.db-journal").write_bytes(b"old journal")
        real, count = os.replace, []

        def replace(src, dst, _count=count, _moves=moves, _real=real):  # noqa: ANN001, ANN202
            _real(src, dst)
            if ".restore-" in str(src) and "old" in str(src):
                _count.append(src)
                if len(_count) == _moves + 2:  # after the config files
                    raise Kill()

        with monkeypatch.context() as patch:
            patch.setattr(atomic_restore.os, "replace", replace)
            try:
                recover_restore_journal(cfg)
            except Kill:
                pass
        recover_restore_journal(cfg)
        wal = cfg.db_path.with_name("chavanni.db-wal")
        journal = cfg.db_path.with_name("chavanni.db-journal")
        assert wal.read_bytes() == b"old wal", moves
        assert journal.read_bytes() == b"old journal", moves
        wal.unlink()
        journal.unlink()
        assert _state(cfg)["db"] == "old"


@pytest.mark.parametrize(
    "name", ["chavanni.db", "imports", "master.key", "config.toml", "installation_id"]
)
@pytest.mark.parametrize("relative", [True, False])
def test_a_linked_file_is_refused_before_anything_changes(
    tmp_path: Path, name: str, relative: bool
) -> None:
    _new, backup = _backup_new(tmp_path)
    cfg = _old_cfg(tmp_path)
    folder = cfg.data_dir if name in ("chavanni.db", "imports") else cfg.config_dir
    path, real = folder / name, folder / f"real-{name}"
    if path.exists():
        path.rename(real)
    else:
        real.write_text("0" * 32)
    path.symlink_to(real.name if relative else real)
    expected = _state(cfg)
    with pytest.raises(RestoreError, match="is a symbolic link.*Nothing was changed"):
        restore_full_backup(cfg, backup, PASS, allow_overwrite=True)
    assert path.is_symlink() and real.exists()
    assert _state(cfg) == expected
    assert _clean(cfg)
    assert not (cfg.backups_dir / "pre-restore").exists()


def test_a_linked_data_folder_still_restores(tmp_path: Path) -> None:
    new, backup = _backup_new(tmp_path)
    old = _old_cfg(tmp_path)
    link = tmp_path / "linked-data"
    link.symlink_to(old.data_dir, target_is_directory=True)
    cfg = Config.load(data_dir=link, config_dir=old.config_dir)
    expected = _state(old)
    saved = restore_full_backup(cfg, backup, PASS, allow_overwrite=True).saved_current
    assert _state(old) == _state(new)
    assert saved is not None
    restore_database(cfg, saved)
    assert _state(old) == expected


def test_statements_the_saved_copy_could_not_hold_are_refused_first(tmp_path: Path) -> None:
    _new, backup = _backup_new(tmp_path)
    cfg = _old_cfg(tmp_path)
    bad = cfg.imports_dir / "link.pdf"
    bad.symlink_to("old_statement.pdf")
    with pytest.raises(RestoreError, match="link.pdf.*Nothing was changed"):
        restore_full_backup(cfg, backup, PASS, allow_overwrite=True)
    bad.unlink()
    bad = cfg.imports_dir / "a\\b.pdf"
    bad.write_bytes(b"x")
    with pytest.raises(RestoreError, match="Rename it"):
        restore_full_backup(cfg, backup, PASS, allow_overwrite=True)
    conn = connect_rw(cfg.db_path)
    try:
        with pytest.raises(BackupError, match="a.*b.pdf.*Rename it"):
            create_full_backup_bytes(cfg, conn, PASS)
    finally:
        conn.close()


def test_backups_on_another_drive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    new, backup = _backup_new(tmp_path)
    cfg = _old_cfg(tmp_path)
    expected = _state(cfg)
    real = os.replace

    def replace(src, dst):  # noqa: ANN001, ANN202
        if (cfg.backups_dir in Path(src).parents) != (cfg.backups_dir in Path(dst).parents):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real(src, dst)

    monkeypatch.setattr(atomic_restore.os, "replace", replace)
    saved = restore_full_backup(cfg, backup, PASS, allow_overwrite=True).saved_current
    assert _state(cfg) == _state(new)
    assert saved is not None
    restore_database(cfg, saved)
    assert _state(cfg) == expected


def test_a_job_running_during_the_backup_is_not_running_after_the_restore(tmp_path: Path) -> None:
    new, _backup = _backup_new(tmp_path)
    conn = connect_rw(new.db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO job_runs (job_name, started_at, status) "
                "VALUES ('backup_db', '2026-01-01T00:00:00+00:00', 'running')"
            )
        backup = tmp_path / "running.chavanni-backup"
        create_full_backup_file(new, conn, PASS, backup)
    finally:
        conn.close()
    cfg = _old_cfg(tmp_path)
    restore_full_backup(cfg, backup, PASS, allow_overwrite=True)
    conn = connect_rw(cfg.db_path)
    try:
        rows = conn.execute("SELECT status, error, finished_at FROM job_runs").fetchall()
    finally:
        conn.close()
    assert [(r[0], r[1]) for r in rows] == [("failed", "Interrupted by restore")]
    assert rows[0][2]


def test_a_left_over_temporary_journal_does_not_block_a_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new, backup = _backup_new(tmp_path)
    cfg = _old_cfg(tmp_path)
    expected = _state(cfg)
    real = atomic_restore._write_private_file

    def full(path: Path, data: bytes) -> None:
        real(path, data[: len(data) // 2])
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(atomic_restore, "_write_private_file", full)
        with pytest.raises(RestoreError, match="Nothing was changed"):
            restore_full_backup(cfg, backup, PASS, allow_overwrite=True)
    assert _state(cfg) == expected
    assert _clean(cfg)
    (cfg.data_dir / ".restore-journal.json.tmp").write_text("cut o")
    restore_full_backup(cfg, backup, PASS, allow_overwrite=True)
    assert _state(cfg) == _state(new)


def test_the_web_app_uses_the_config_the_recovery_put_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CHAVANNI_HOSTNAME", raising=False)
    _new, backup = _backup_new(tmp_path)
    cfg = _old_cfg(tmp_path)
    _stop_at(cfg, backup, "new-config-moved")
    mixed = Config.load(data_dir=cfg.data_dir, config_dir=cfg.config_dir)
    assert mixed.hostname == "new.test"
    app = create_app(mixed)
    assert app.state.config.hostname == "old.test"


def test_the_old_key_is_listed_when_there_was_no_old_database(tmp_path: Path) -> None:
    _new, backup = _backup_new(tmp_path)
    cfg = _old_cfg(tmp_path)
    for path in cfg.data_dir.glob("chavanni.db*"):
        path.unlink()
    saved = restore_full_backup(cfg, backup, PASS, allow_overwrite=True).saved_current
    entry = next(e for e in list_backup_files(cfg) if e["kind"] == "pre-restore")
    assert entry["path"] == str(saved)
    assert entry["restore_command"] is None
