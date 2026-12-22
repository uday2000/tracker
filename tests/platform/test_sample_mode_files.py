"""Sample mode files, markers and active mode errors."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core.config import Config
from chavanni.core.data_mode import (
    SAMPLE_MARKER_CONTENT,
    SAMPLE_MARKER_FILENAME,
    DataModeController,
    DataModeError,
    ensure_sample_database,
    write_active_mode,
)
from chavanni.core.db.connect import connect_rw
from chavanni.core.db.migrate import migrate
from chavanni.core.ledger.cache import LedgerCache
from chavanni.core.seed_demo import seed_demo_data
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

ORIGIN = {"Origin": "https://localhost"}


def _cfg(tmp_path: Path) -> Config:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg


def _seed(cfg: Config) -> str:
    conn = connect_rw(cfg.db_path)
    try:
        seed_demo_data(conn)
        return create_session(conn, scope="full").session_id
    finally:
        conn.close()


def _client(cfg: Config, session: str) -> TestClient:
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), session)
    return client


def test_active_mode_as_folder_gives_clear_400_without_leaving_sample_folder(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _seed(cfg)
    mode_path = cfg.data_dir / "active-mode"
    mode_path.mkdir()
    note = mode_path / "keep.txt"
    note.write_text("not ours", encoding="utf-8")
    sample_dir = cfg.data_dir / "sample"
    with _client(cfg, session) as client:
        refused = client.post("/api/sample-data/enter", headers=ORIGIN)
        assert refused.status_code == 400, refused.text
        detail = refused.json()["detail"]
        assert "active data mode" in detail or "in the way" in detail
        assert str(mode_path) in detail
        assert not sample_dir.exists()
        assert mode_path.is_dir() and note.read_text(encoding="utf-8") == "not ours"
        assert client.get("/api/data-mode").json()["data_mode"] == "real"
        # Once the stray folder is moved aside, Explore works.
        note.unlink()
        mode_path.rmdir()
        entered = client.post("/api/sample-data/enter", headers=ORIGIN)
        assert entered.status_code == 200, entered.text
        assert entered.json()["data_mode"] == "sample"
        left = client.post(
            "/api/sample-data/leave", headers={**ORIGIN, "X-Chavanni-Data-Mode": "sample"}
        )
        assert left.status_code == 200, left.text
        assert not sample_dir.exists()


def test_explore_cleans_up_sample_folder_if_saving_the_mode_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    _seed(cfg)
    cache = LedgerCache(cfg.db_path)
    controller = DataModeController(cfg, cache)

    def fail(_cfg: Config, _mode: str) -> None:
        raise DataModeError("Could not save the active data mode.")

    monkeypatch.setattr("chavanni.core.data_mode.write_active_mode", fail)
    with pytest.raises(DataModeError):
        controller.enter_sample()
    assert controller.current_mode() == "real"
    assert not (cfg.data_dir / "sample").exists()
    cache.close()


def test_sample_marker_is_written_before_subfolders_and_marker_folder_is_rebuilt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    original_ensure_dirs = Config.ensure_dirs
    calls = {"count": 0}

    def spy(self: Config) -> None:
        calls["count"] += 1
        marker = cfg.data_dir / "sample" / SAMPLE_MARKER_FILENAME
        assert marker.is_file()
        assert marker.read_bytes() == SAMPLE_MARKER_CONTENT.encode("ascii")
        return original_ensure_dirs(self)

    monkeypatch.setattr(Config, "ensure_dirs", spy)
    ensure_sample_database(cfg, fresh=True)
    assert calls["count"] >= 1
    monkeypatch.setattr(Config, "ensure_dirs", original_ensure_dirs)

    # A crash right after the marker (before subfolders/database) leaves a folder the app
    # recognises as its own, so Explore rebuilds it instead of refusing it.
    sample_dir = cfg.data_dir / "sample"
    assert sample_dir.exists()
    for child in list(sample_dir.iterdir()):
        if child.name != SAMPLE_MARKER_FILENAME:
            if child.is_dir():
                import shutil

                shutil.rmtree(child)
            else:
                child.unlink()
    rebuilt = ensure_sample_database(cfg, fresh=True)
    assert rebuilt.db_path.is_file()


def test_write_active_mode_refuses_folder_and_leaves_it_alone(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    path = cfg.data_dir / "active-mode"
    path.mkdir()
    with pytest.raises(DataModeError, match="in the way"):
        write_active_mode(cfg, "sample")
    assert path.is_dir()


