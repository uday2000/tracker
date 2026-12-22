"""Portable lock smoke tests used by Windows CI."""

from pathlib import Path

from chavanni.core.config import Config
from chavanni.core.db import atomic_restore
from chavanni.core.db.restore import database_access_lock
from chavanni.core.jobs import _lock_job_file, _unlock_job_file


def test_database_access_lock_can_be_acquired_and_released(tmp_path: Path):
    config = Config.load_paths(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    config.ensure_dirs()
    with database_access_lock(config):
        assert (config.locks_dir / "database.lock").exists()


def test_job_lock_can_be_acquired_and_released(tmp_path: Path):
    path = tmp_path / "job.lock"
    with path.open("a+") as fh:
        _lock_job_file(fh)
        _unlock_job_file(fh)


def test_windows_recovery_ignores_lock_file_without_restore_journal(tmp_path: Path, monkeypatch):
    config = Config.load_paths(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    config.ensure_dirs()
    lock_path = config.locks_dir / "database.lock"
    lock_path.touch()

    # Windows cannot tell a normal database lock from a restore lock: both are exclusive.
    # A lock file left by an earlier command must not be mistaken for an active restore.
    monkeypatch.setattr(atomic_restore.os, "name", "nt")
    assert atomic_restore.recover_restore_journal(config) is False
