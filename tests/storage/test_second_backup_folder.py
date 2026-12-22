"""Issue #33: second backup folder, warnings, marker/drive check, Data Health, Settings listing."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core.analytics.data_health import build_data_health
from chavanni.core.backup_folders import marker_path, read_marker
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw
from chavanni.core.db.migrate import migrate
from chavanni.core.jobs import run_job
from chavanni.core.ledger.engine import load_ledger
from chavanni.core.seed_demo import seed_demo_data
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name


def _cfg(tmp_path: Path, name: str = "a") -> Config:
    cfg = Config.load(data_dir=tmp_path / name / "data", config_dir=tmp_path / name / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    try:
        seed_demo_data(conn)
    finally:
        conn.close()
    return cfg


def _client(cfg: Config) -> TestClient:
    conn = connect_rw(cfg.db_path)
    try:
        sess = create_session(conn, scope="full")
    finally:
        conn.close()
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client


def _health(cfg: Config) -> dict:
    conn = connect_rw(cfg.db_path)
    try:
        ledger = load_ledger(conn)
        return build_data_health(ledger, conn, cfg)
    finally:
        conn.close()


def test_second_folder_gets_copy_and_last_good_copy_shows_in_health_and_settings(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    second = tmp_path / "mounted-drive"
    second.mkdir()
    client = _client(cfg)
    hdrs = {"Origin": "https://localhost"}
    r = client.patch(
        "/api/settings/preferences",
        json={
            "preferences": {"backup_second_dir": str(second)},
            "confirm_backup_second_dir": True,
        },
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    # Saving the setting while the folder is present and confirmed writes the marker.
    assert marker_path(second).is_file()
    assert read_marker(second) is not None

    with TestClient(create_app(cfg), base_url="https://localhost") as _:
        pass  # no-op, just keep app construction isolated
    res = run_job(cfg, "backup")
    assert res.status == "ok"
    assert res.summary["second_backup"]["status"] == "ok"
    local_daily = Path(str(res.summary["backup_path"]))
    assert local_daily.is_file()
    second_daily = second / "daily" / local_daily.name
    assert second_daily.is_file()
    assert stat.S_IMODE(second_daily.stat().st_mode) == 0o600
    assert stat.S_IMODE((second / "daily").stat().st_mode) == 0o700
    assert list((second / "monthly").glob("chavanni-*.db"))

    health = _health(cfg)
    second_status = health["backup"]["second"]
    assert second_status["configured_path"] == str(second)
    assert second_status["status"] == "ok"
    assert second_status["available"] is True
    assert second_status["last_good_date"] == local_daily.name.removeprefix("chavanni-").removesuffix(".db")
    assert second_status["file"] in {
        local_daily.name,
        f"chavanni-{local_daily.name.removeprefix('chavanni-')[:7]}.db",
    }
    assert second_status["kind"] in {"daily", "monthly"}
    assert "backup_second_failed" not in {i["code"] for i in health["items"]}

    summary = client.get("/api/settings/summary").json()
    sb = summary["second_backup"]
    assert sb["configured_path"] == str(second)
    assert sb["status"] == "ok"
    assert sb["last_good_date"] == second_status["last_good_date"]
    assert summary["imports_path"] == str(cfg.imports_dir)


def test_unavailable_readonly_and_full_second_folder_warn_while_local_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    hdrs = {"Origin": "https://localhost"}

    # Missing folder: the setting can be saved, the next backup warns, the local copy succeeds.
    missing = tmp_path / "not-mounted"
    assert (
        client.patch(
            "/api/settings/preferences",
            json={"preferences": {"backup_second_dir": str(missing)}},
            headers=hdrs,
        ).status_code
        == 200
    )
    res = run_job(cfg, "backup")
    assert res.status == "ok"
    assert Path(str(res.summary["backup_path"])).is_file()
    assert res.summary["second_backup"]["status"] == "failed"
    assert "does not exist" in res.summary["second_backup"]["error"]
    health = _health(cfg)
    assert health["backup"]["second"]["status"] == "unavailable"
    assert health["backup"]["second"]["available"] is False
    item = next(i for i in health["items"] if i["code"] == "backup_second_failed")
    assert "second backup folder" in item["label"].lower()
    summary = client.get("/api/settings/summary").json()
    assert summary["second_backup"]["status"] == "unavailable"
    assert summary["second_backup"]["error"]

    # Read-only folder: same warning, local backup still succeeds.
    ro = tmp_path / "read-only"
    ro.mkdir()
    assert (
        client.patch(
            "/api/settings/preferences",
            json={
                "preferences": {"backup_second_dir": str(ro)},
                "confirm_backup_second_dir": True,
            },
            headers=hdrs,
        ).status_code
        == 200
    )
    ro.chmod(0o500)
    try:
        res2 = run_job(cfg, "backup")
        assert res2.status == "ok"
        assert Path(str(res2.summary["backup_path"])).is_file()
        assert res2.summary["second_backup"]["status"] == "failed"
        assert res2.summary["second_backup"]["error"]
        health2 = _health(cfg)
        assert "backup_second_failed" in {i["code"] for i in health2["items"]}
    finally:
        ro.chmod(0o700)

    # Full disk during the second copy: monkeypatch the second write to fail with ENOSPC.
    full = tmp_path / "full-disk"
    full.mkdir()
    assert (
        client.patch(
            "/api/settings/preferences",
            json={
                "preferences": {"backup_second_dir": str(full)},
                "confirm_backup_second_dir": True,
            },
            headers=hdrs,
        ).status_code
        == 200
    )
    import chavanni.core.jobs as jobs_mod

    real_write = jobs_mod.write_checked_backup
    calls = {"n": 0}

    def flaky_write(src, dest, **kwargs):  # noqa: ANN001
        calls["n"] += 1
        if calls["n"] >= 3:  # local daily, local monthly, then second folder
            raise OSError(28, "No space left on device")
        return real_write(src, dest, **kwargs)

    monkeypatch.setattr(jobs_mod, "write_checked_backup", flaky_write)
    res3 = run_job(cfg, "backup")
    assert res3.status == "ok"
    assert Path(str(res3.summary["backup_path"])).is_file()
    assert res3.summary["second_backup"]["status"] == "failed"
    assert "No space left" in res3.summary["second_backup"]["error"]
    assert "backup_second_failed" in {i["code"] for i in _health(cfg)["items"]}


def test_unmounted_drive_marker_prevents_silent_same_disk_folder(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    second = tmp_path / "mountpoint"
    second.mkdir()
    client = _client(cfg)
    hdrs = {"Origin": "https://localhost"}
    assert (
        client.patch(
            "/api/settings/preferences",
            json={
                "preferences": {"backup_second_dir": str(second)},
                "confirm_backup_second_dir": True,
            },
            headers=hdrs,
        ).status_code
        == 200
    )
    assert marker_path(second).is_file()
    # Simulate the drive being unmounted: the mount point is now an empty directory on this disk.
    marker_path(second).unlink()
    before = list(second.iterdir())
    res = run_job(cfg, "backup")
    assert res.status == "ok"
    assert Path(str(res.summary["backup_path"])).is_file()
    assert res.summary["second_backup"]["status"] == "failed"
    assert "marker" in res.summary["second_backup"]["error"].lower()
    assert list(second.iterdir()) == before  # nothing was created there
    assert not list(second.glob("daily"))


def test_old_second_copies_pruned_only_when_this_app_made_them(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    second = tmp_path / "second"
    (second / "daily").mkdir(parents=True)
    (second / "monthly").mkdir(parents=True)
    # Files not named like this app's copies must never be removed.
    foreign = [
        second / "daily" / "holiday-photos.db",
        second / "daily" / "notes.txt",
        second / "monthly" / "manual-backup.db",
        second / "other.txt",
    ]
    for path in foreign:
        path.write_text("keep me")
    from chavanni.core.installation import installation_id

    install_id = installation_id(cfg)
    for i in range(20):
        p = second / "daily" / f"chavanni-2025-01-{i + 1:02d}.db"
        p.write_text("old")
        from chavanni.core.backup_folders import write_second_copy_metadata

        write_second_copy_metadata(p, install_id, "daily")
    for i in range(1, 15):
        p = second / "monthly" / f"chavanni-2024-{i:02d}.db"
        p.write_text("old")
        from chavanni.core.backup_folders import write_second_copy_metadata

        write_second_copy_metadata(p, install_id, "monthly")
    client = _client(cfg)
    hdrs = {"Origin": "https://localhost"}
    assert (
        client.patch(
            "/api/settings/preferences",
            json={
                "preferences": {"backup_second_dir": str(second)},
                "confirm_backup_second_dir": True,
            },
            headers=hdrs,
        ).status_code
        == 200
    )
    res = run_job(cfg, "backup")
    assert res.summary["second_backup"]["status"] == "ok"
    for path in foreign:
        assert path.exists(), path
    daily = sorted(p.name for p in (second / "daily").glob("chavanni-*.db"))
    monthly = sorted(p.name for p in (second / "monthly").glob("chavanni-*.db"))
    assert len(daily) <= 14
    assert len(monthly) <= 12
    assert any("holiday-photos.db" in n for n in [p.name for p in (second / "daily").iterdir()])


def test_settings_lists_pre_migration_and_pre_restore_with_restore_commands(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    pre_m = cfg.backups_dir / "pre-migration" / "chavanni-v4-to-v5-20261201T030000.db"
    pre_r = cfg.backups_dir / "pre-restore" / "chavanni-pre-restore-20261202T030000.db"
    unverified_bundle = (
        cfg.backups_dir
        / "pre-restore"
        / "chavanni-pre-restore-20261203T030000-unverified"
    )
    unverified = unverified_bundle / "chavanni.db"
    for path in (pre_m, pre_r, unverified):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    (cfg.imports_dir / ("b" * 64)).write_bytes(b"raw statement")
    summary = client.get("/api/settings/summary").json()
    by_path = {b["path"]: b for b in summary["backups"] if b.get("path")}
    assert str(pre_m) in by_path
    assert by_path[str(pre_m)]["kind"] == "pre-migration"
    assert "chavanni restore" in by_path[str(pre_m)]["restore_command"]
    assert str(pre_r) in by_path
    assert by_path[str(pre_r)]["kind"] == "pre-restore"
    assert by_path[str(pre_r)]["verified"] is True
    assert str(unverified_bundle) in by_path
    assert by_path[str(unverified_bundle)]["verified"] is False
    assert by_path[str(unverified_bundle)]["restore_command"] is None
    assert summary["raw_statements_count"] == 1
    assert summary["raw_statements_size_bytes"] == len(b"raw statement")

