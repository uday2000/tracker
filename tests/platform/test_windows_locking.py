"""Portable lock smoke tests used by Windows CI."""

from pathlib import Path

from chavanni.core.config import Config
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
