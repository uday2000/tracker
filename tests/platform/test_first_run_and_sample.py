"""Issue #36: first run, sample data isolation, wording and empty states."""

from __future__ import annotations

import hashlib
import io
import sqlite3
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.cli.main import main as cli_main
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.feeds.amfi import sync_amfi_nav
from chavanni.core.feeds.nse_bhavcopy import sync_nse_bhavcopy
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.ledger_export import export_ledger_archive
from chavanni.core.scheduler import SchedulerLoop
from chavanni.core.seed_demo import seed_demo_data
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name
from tests.storage.test_archive_validation import _demo
from tests.tax.test_fund_class_import_orders import AMFI_TEXT

ORIGIN = {"Origin": "https://localhost"}


def _cfg(tmp_path: Path, name: str = "t") -> Config:
    cfg = Config.load(data_dir=tmp_path / name / "data", config_dir=tmp_path / name / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg


def _real_snapshot(cfg: Config) -> tuple[object, ...]:
    """Every business row in the real database, plus the real derived folders."""
    conn = sqlite3.connect(str(cfg.db_path))
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        rows = tuple(
            (
                table,
                tuple(
                    tuple(r)
                    for r in conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
                ),
            )
            for table in tables
        )
    finally:
        conn.close()

    def tree(root: Path) -> tuple[object, ...]:
        if not root.exists():
            return ()
        out = []
        for p in sorted(root.rglob("*")):
            rel = p.relative_to(root).as_posix()
            if p.is_dir():
                out.append((rel, "dir"))
            elif p.is_file():
                out.append((rel, "file", hashlib.sha256(p.read_bytes()).hexdigest()))
        return tuple(out)

    return (
        rows,
        tree(cfg.imports_dir),
        tree(cfg.backups_dir),
        tuple(sorted(p.name for p in cfg.config_dir.iterdir())) if cfg.config_dir.exists() else (),
    )


def _session(cfg: Config) -> str:
    conn = connect_rw(cfg.db_path)
    try:
        return create_session(conn, scope="full").session_id
    finally:
        conn.close()


def _client(cfg: Config, session: str) -> TestClient:
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), session)
    return client


def _sample_csv(pan: str = "ABCDE1234F") -> bytes:
    return (
        "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
        f"SAMPLE-NEW,{pan},equity,INE0NEW00001,NEWSAMPLE,New Sample Ltd,BUY,2025-05-05,10,100.00,1000.00,0\n"
    ).encode()


def test_first_run_meta_and_sample_isolation(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    conn.close()
    session = _session(cfg)
    before = _real_snapshot(cfg)

    with _client(cfg, session) as client:
        status = client.get("/api/auth/status").json()
        assert status["authenticated"] is True
        assert status["data_mode"] == "real"

        # Entering sample data never writes a row to the real database or its derived folders.
        entered = client.post("/api/sample-data/enter", headers=ORIGIN)
        assert entered.status_code == 200, entered.text
        assert entered.json()["data_mode"] == "sample"
        sample_headers = {**ORIGIN, "X-Chavanni-Data-Mode": "sample"}
        assert (cfg.data_dir / "sample" / "chavanni.db").is_file()
        assert _real_snapshot(cfg) == before

        # The username/password session and session management stay on the real installation.
        assert client.get("/api/auth/status").json()["authenticated"] is True
        assert client.get("/api/settings/sessions").status_code == 200
        assert client.get("/api/settings/passkeys").status_code == 404
        assert client.get("/api/settings/recovery-key").status_code == 404
        assert client.get("/api/meta").json()["data_mode"] == "sample"
        assert client.get("/api/overview").json()["holdings_count"] > 0

        # Imports in sample mode write only to the sample database and sample imports folder.
        prev = client.post(
            "/api/imports/preview",
            files={"file": ("sample_new.csv", _sample_csv(), "text/csv")},
            headers=sample_headers,
        )
        assert prev.status_code == 200, prev.text
        token = prev.json()["preview_token"]
        acc_key = prev.json()["unconfirmed_accounts"][0]["account_key"]
        committed = client.post(
            "/api/imports/commit",
            json={"preview_token": token, "pan_confirmations": {acc_key: "ABCDE1234F"}},
            headers=sample_headers,
        )
        assert committed.status_code == 200, committed.text
        assert list((cfg.data_dir / "sample" / "imports").iterdir())
        assert not cfg.imports_dir.exists() or not any(cfg.imports_dir.iterdir())
        assert any(h["name"] == "New Sample Ltd" for h in client.get("/api/holdings").json())
        assert _real_snapshot(cfg) == before

        # Manual edits in sample mode stay in sample.
        manual = client.post(
            "/api/manual-events",
            json={
                "pan": "ABCDE1234F",
                "kind": "ppf",
                "name": "Sample PPF",
                "event_type": "CONTRIBUTION",
                "trade_date": "2025-06-01",
                "quantity": "1",
                "price": "1",
                "amount": "1000",
            },
            headers=sample_headers,
        )
        assert manual.status_code == 200, manual.text

        # Secrets in sample mode use the sample database and sample master key.
        secret = client.post(
            "/api/settings/secrets",
            json={"name": "cas_password_sample", "value": "made-up-sample-password"},
            headers=sample_headers,
        )
        assert secret.status_code == 200, secret.text
        assert (cfg.data_dir / "sample" / "config" / "master.key").is_file()
        assert not (cfg.config_dir / "master.key").exists()

        # Backup job runs against sample backups only.
        backup = client.post("/api/jobs/backup/run", headers=sample_headers)
        assert backup.status_code == 200, backup.text
        assert list((cfg.data_dir / "sample" / "backups" / "daily").glob("*.db"))
        assert not (cfg.backups_dir / "daily").exists()

        # Feeds never run for sample data and make no network request.
        for job in ("sync-nav", "sync-bhavcopy", "sync-all"):
            refused = client.post(f"/api/jobs/{job}/run", headers=sample_headers)
            assert refused.status_code == 400, refused.text

        # Exports read sample data only.
        exported = client.get("/api/export/ledger.csv")
        assert exported.status_code == 200
        assert "NEWSAMPLE" in exported.text
        assert _real_snapshot(cfg) == before

    # A restart while sample mode is active still serves sample data and real sign-in.
    with _client(cfg, session) as restarted:
        assert restarted.get("/api/auth/status").json()["data_mode"] == "sample"
        assert restarted.get("/api/auth/status").json()["authenticated"] is True
        assert any(h["name"] == "New Sample Ltd" for h in restarted.get("/api/holdings").json())
        assert _real_snapshot(cfg) == before

        left = restarted.post("/api/sample-data/leave", headers=ORIGIN)
        assert left.status_code == 200, left.text
        assert left.json()["data_mode"] == "real"
        assert not (cfg.data_dir / "sample").exists()
        assert restarted.get("/api/meta").json()["data_mode"] == "real"
        assert all(h["name"] != "New Sample Ltd" for h in restarted.get("/api/holdings").json())
        assert _real_snapshot(cfg) == before


def test_import_preview_tokens_cannot_cross_data_sets(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    conn.close()
    session = _session(cfg)
    before = _real_snapshot(cfg)
    with _client(cfg, session) as client:
        prev = client.post(
            "/api/imports/preview",
            files={"file": ("sample_new.csv", _sample_csv(), "text/csv")},
            headers=ORIGIN,
        )
        assert prev.status_code == 200, prev.text
        token = prev.json()["preview_token"]
        acc_key = prev.json()["unconfirmed_accounts"][0]["account_key"]
        assert client.post("/api/sample-data/enter", headers=ORIGIN).status_code == 200
        refused = client.post(
            "/api/imports/commit",
            json={"preview_token": token, "pan_confirmations": {acc_key: "ABCDE1234F"}},
            headers={**ORIGIN, "X-Chavanni-Data-Mode": "sample"},
        )
        assert refused.status_code == 400, refused.text
        assert all(h["name"] != "New Sample Ltd" for h in client.get("/api/holdings").json())
        assert client.post("/api/sample-data/leave", headers=ORIGIN).status_code == 200
        assert _real_snapshot(cfg) == before


def test_stale_browser_tab_cannot_write_after_mode_switch(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    conn.close()
    session = _session(cfg)
    before = _real_snapshot(cfg)
    with _client(cfg, session) as client:
        entered = client.post("/api/sample-data/enter", headers=ORIGIN)
        assert entered.status_code == 200
        # A request from a tab that still believes it is on real data is refused.
        stale = client.post(
            "/api/manual-events",
            json={
                "pan": "ABCDE1234F",
                "kind": "ppf",
                "name": "Stale tab PPF",
                "event_type": "CONTRIBUTION",
                "trade_date": "2025-06-01",
                "quantity": "1",
                "price": "1",
                "amount": "1000",
            },
            headers={**ORIGIN, "X-Chavanni-Data-Mode": "real"},
        )
        assert stale.status_code == 409, stale.text
        assert client.post("/api/sample-data/leave", headers=ORIGIN).status_code == 200
        assert _real_snapshot(cfg) == before


def test_scheduler_and_feeds_do_not_run_in_sample_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    conn.close()
    from chavanni.core.data_mode import sample_config, write_active_mode

    write_active_mode(cfg, "sample")
    calls: list[str] = []
    loop = SchedulerLoop(
        cfg,
        runner=lambda _cfg, job: calls.append(job) or {"status": "ok"},
    )
    assert loop.tick() == []
    assert calls == []

    # A sample database never runs feed jobs through the core runner either.
    from chavanni.core.jobs import run_job

    scfg = sample_config(cfg)
    scfg.ensure_dirs()
    migrate(scfg.db_path)
    with pytest.raises(RuntimeError, match="sample"):
        run_job(scfg, "sync-nav")
    assert calls == []
    write_active_mode(cfg, "real")


def test_cli_and_mcp_say_which_data_they_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(cfg.data_dir))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(cfg.config_dir))
    cli_main(["pans"])
    out = capsys.readouterr().out
    assert "real data" in out.lower()
    assert "sample data" not in out.lower()

    # Told otherwise, the CLI uses the sample data and says so (once sample data exists).
    from chavanni.core.data_mode import ensure_sample_database

    ensure_sample_database(cfg, fresh=True)
    cli_main(["--sample", "pans"])
    out = capsys.readouterr().out
    assert "sample data" in out.lower()
    assert (cfg.data_dir / "sample" / "chavanni.db").is_file()

    # Auth and MCP tokens always belong to the real installation.
    with pytest.raises(SystemExit):
        cli_main(["--sample", "auth", "create-session"])


def test_cli_sample_backup_and_restore_never_touch_real_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    conn.close()
    before = _real_snapshot(cfg)
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(cfg.data_dir))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(cfg.config_dir))

    cli_main(["--sample", "run", "backup"])
    out = capsys.readouterr().out
    assert "sample data" in out.lower()
    sample_daily = cfg.data_dir / "sample" / "backups" / "daily"
    backups = list(sample_daily.glob("*.db"))
    assert backups
    assert not (cfg.backups_dir / "daily").exists()
    assert _real_snapshot(cfg) == before

    # Restoring a sample backup with --sample replaces only the sample database.
    sample_db = cfg.data_dir / "sample" / "chavanni.db"
    sample_conn = connect_rw(sample_db)
    sample_conn.execute("UPDATE pans SET label = 'Changed in sample'")
    sample_conn.close()
    cli_main(["--sample", "restore", str(backups[0])])
    out = capsys.readouterr().out
    assert "Restored" in out and "real data is not used" in out.lower()
    sample_conn = connect_rw(sample_db)
    assert sample_conn.execute("SELECT count(*) FROM pans WHERE label = 'Changed in sample'").fetchone()[0] == 0
    sample_conn.close()
    assert _real_snapshot(cfg) == before


def test_sample_mode_checks_session_read_only_and_switch_waits_for_sample_requests(
    tmp_path: Path,
) -> None:
    import threading
    import time

    from chavanni.core.data_mode import DataModeController
    from chavanni.core.ledger.cache import LedgerCache

    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    conn.close()
    session = _session(cfg)
    # Make the real session look stale: a sample request must still not update last_seen_at.
    conn = connect_rw(cfg.db_path)
    conn.execute("UPDATE sessions SET last_seen_at = '2000-01-01T00:00:00+00:00'")
    conn.close()
    before = _real_snapshot(cfg)
    with _client(cfg, session) as client:
        assert client.post("/api/sample-data/enter", headers=ORIGIN).status_code == 200
        assert client.get("/api/holdings").status_code == 200
        assert _real_snapshot(cfg) == before

    # A switch waits for an in-flight sample request before dropping the sample database.
    cache = LedgerCache(cfg.db_path)
    try:
        ctrl = DataModeController(cfg, cache)
        ctx = ctrl.pin()
        assert ctx.mode == "sample"
        done = threading.Event()

        def leave() -> None:
            ctrl.leave_sample()
            done.set()

        thread = threading.Thread(target=leave)
        thread.start()
        time.sleep(0.2)
        assert not done.is_set()
        assert (cfg.data_dir / "sample" / "chavanni.db").is_file()
        ctrl.unpin(ctx)
        thread.join(timeout=5)
        assert done.is_set()
        assert not (cfg.data_dir / "sample").exists()
        assert ctrl.current_mode() == "real"
    finally:
        cache.close()


BHAVCOPY = (
    "TradDt,TckrSymb,SctySrs,ISIN,ClsPric,PrvsClsgPric,FinInstrmNm\n"
    "2026-12-17,HDFCBANK,EQ,INE040A01034,1765.50,1750.00,HDFC BANK LTD\n"
)


def _archive(tmp_path: Path) -> bytes:
    conn = connect_rw(_demo(tmp_path, "src").db_path)
    try:
        return export_ledger_archive(conn)
    finally:
        conn.close()


def _after_the_first_feeds(tmp_path: Path) -> Config:
    cfg = _cfg(tmp_path, "fresh")
    conn = connect_rw(cfg.db_path)
    try:
        sync_amfi_nav(conn, raw_text=AMFI_TEXT)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("bhav.csv", BHAVCOPY)
        sync_nse_bhavcopy(conn, zip_bytes=buf.getvalue())
        kinds = dict(conn.execute("SELECT kind, count(*) FROM instruments GROUP BY kind"))
        assert kinds["mutual_fund"] and kinds["equity"]
        assert conn.execute(
            "SELECT count(*) FROM instruments WHERE metadata LIKE '%amfi_name%'"
        ).fetchone()[0]
    finally:
        conn.close()
    return cfg


def test_an_archive_is_accepted_after_the_first_feed_syncs(tmp_path: Path) -> None:
    archive = _archive(tmp_path)
    cfg = _after_the_first_feeds(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        assert commit_import(conn, cfg, preview_import(conn, archive, "l.zip"), archive).inserted_events
    finally:
        conn.close()


@pytest.mark.parametrize(
    "entered",
    [
        "INSERT INTO nav_2018_01_31 (instrument_id, fmv, source) "
        "SELECT id, '100', 'user' FROM instruments WHERE kind = 'equity' LIMIT 1",
        "UPDATE instruments SET metadata = '{\"amfi_name\": \"X\", \"face_value\": \"5000\"}' "
        "WHERE kind = 'equity'",
    ],
)
def test_values_the_user_entered_are_never_replaced(tmp_path: Path, entered: str) -> None:
    archive = _archive(tmp_path)
    cfg = _after_the_first_feeds(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        with write_tx(conn):
            assert conn.execute(entered).rowcount >= 1
        before = list(conn.iterdump())
        preview = preview_import(conn, archive, "l.zip")
        with pytest.raises(IngestionError, match="no user-entered or imported data"):
            commit_import(conn, cfg, preview, archive)
        assert list(conn.iterdump()) == before
    finally:
        conn.close()
