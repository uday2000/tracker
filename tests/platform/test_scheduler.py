"""Tests for DB-backed IST cron scheduler, schedule API, sync-all benchmark, and batch commit."""

from __future__ import annotations

import io
import json
import zipfile
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.feeds.amfi import sync_amfi_nav
from chavanni.core.feeds.nse_bhavcopy import sync_nse_bhavcopy
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.jobs import run_job
from chavanni.core.scheduler import (
    IST,
    SCHEDULED_JOBS,
    SchedulerLoop,
    cron_matches,
    get_job_schedules,
    next_run_ist,
    prev_run_ist,
    update_job_schedule,
    validate_cron,
)
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name


def test_cron_validation_matching_and_next_run() -> None:
    assert validate_cron("  */15   19  *  *   1-5 ") == "*/15 19 * * 1-5"

    # Sunday matches both 0 and 7
    sun = datetime(2026, 12, 13, 4, 0, tzinfo=IST)
    assert cron_matches("0 4 * * 0", sun) is True
    assert cron_matches("0 4 * * 7", sun) is True
    assert cron_matches("0 4 * * 1-5", sun) is False

    # Weekdays 19:00 IST
    mon = datetime(2026, 12, 14, 19, 0, tzinfo=IST)
    assert cron_matches("0 19 * * 1-5", mon) is True
    assert cron_matches("*/15 19 * * 1-5", datetime(2026, 12, 14, 19, 30, tzinfo=IST)) is True

    # Standard cron DOM + DOW OR semantics when both are restricted
    fri_15 = datetime(2026, 5, 15, 6, 0, tzinfo=IST)
    wed_15 = datetime(2026, 4, 15, 6, 0, tzinfo=IST)
    mon_04 = datetime(2026, 4, 13, 6, 0, tzinfo=IST)
    assert cron_matches("0 6 15 * 1", fri_15) is True  # DOM matches
    assert cron_matches("0 6 15 * 1", mon_04) is True  # DOW matches
    assert cron_matches("0 6 15 * 1", wed_15) is True  # DOM matches

    nxt = next_run_ist("30 23 * * *", after=datetime(2026, 12, 16, 23, 30, tzinfo=IST))
    assert nxt == datetime(2026, 12, 17, 23, 30, tzinfo=IST)

    for bad in ("* * *", "60 12 * * *", "0 24 * * *", "0 12 32 * *", "0 12 * * 9", "0 12 * * 5-2"):
        try:
            validate_cron(bad)
            raise AssertionError(f"Expected ValueError for cron {bad!r}")
        except ValueError:
            pass


def test_settings_schedule_api_crud_and_validation(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    sess = create_session(conn, scope="full")
    conn.close()

    app = create_app(cfg)
    with TestClient(app, base_url="https://localhost") as client:
        client.cookies.set(session_cookie_name(cfg), sess.session_id)
        hdrs = {"Origin": "https://localhost"}

        r0 = client.get("/api/settings/summary")
        assert r0.status_code == 200
        jobs = r0.json()["scheduled_jobs"]
        by_name = {j["job_name"]: j for j in jobs}
        assert {"sync-bhavcopy", "sync-nav", "sync-benchmark", "sync-mf-portfolios", "backup"} <= set(
            by_name.keys()
        )
        assert by_name["sync-nav"]["enabled"] is True
        assert by_name["sync-nav"]["next_run_at"] is not None

        # Pause sync-nav and update its cron
        r1 = client.put(
            "/api/settings/schedules/sync-nav",
            json={"enabled": False, "cron": "15 22 * * 1-5"},
            headers=hdrs,
        )
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["enabled"] is False
        assert b1["cron"] == "15 22 * * 1-5"
        assert b1["next_run_at"] is None

        # Re-enable and verify next_run_at recomputes
        r2 = client.put(
            "/api/settings/schedules/sync-nav",
            json={"enabled": True, "cron": "15 22 * * 1-5"},
            headers=hdrs,
        )
        assert r2.status_code == 200
        assert r2.json()["enabled"] is True
        assert r2.json()["next_run_at"] is not None

        # Bad cron -> 400
        r_bad = client.put(
            "/api/settings/schedules/sync-nav",
            json={"enabled": True, "cron": "99 * * * *"},
            headers=hdrs,
        )
        assert r_bad.status_code == 400

        # Unknown job -> 404
        r_unk = client.put(
            "/api/settings/schedules/not-a-job",
            json={"enabled": True, "cron": "0 12 * * *"},
            headers=hdrs,
        )
        assert r_unk.status_code == 404


def test_sync_all_includes_benchmark_and_survives_benchmark_error(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)

    with (
        patch("chavanni.core.jobs.sync_amfi_nav", return_value={"prices_upserted": 10}) as m_nav,
        patch("chavanni.core.jobs.sync_nse_bhavcopy", return_value={"prices_upserted": 5}) as m_bhav,
        patch("chavanni.core.jobs.sync_nifty_benchmark", side_effect=RuntimeError("Yahoo offline")),
    ):
        res = run_job(cfg, "sync-all")
        assert res.status == "ok"
        assert m_nav.called and m_bhav.called
        assert res.summary["sync_nav"] == {"prices_upserted": 10}
        assert res.summary["sync_bhavcopy"] == {"prices_upserted": 5}
        assert "Yahoo offline" in str(res.summary["sync_benchmark"]["error"])


def test_batch_preview_then_sequential_commit_deduplicates_overlap(tmp_path: Path) -> None:
    """Previewing two overlapping Zerodha exports first, then committing sequentially, deduplicates cleanly."""
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    try:
        fy1 = (
            b"symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
            b"INFY,INE009A01021,2024-05-02,NSE,EQ,buy,10,1450.00,TR101\n"
            b"TCS,INE467B01029,2025-03-20,NSE,EQ,buy,5,3900.00,TR102\n"
        )
        # Overlap contains TR102 again plus a new trade TR103
        fy2 = (
            b"symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
            b"TCS,INE467B01029,2025-03-20,NSE,EQ,buy,5,3900.00,TR102\n"
            b"HDFCBANK,INE040A01034,2025-06-10,NSE,EQ,buy,8,1750.00,TR103\n"
        )

        # Preview BOTH before committing either
        p1 = preview_import(conn, fy1, "tradebook-2024.csv")
        p2 = preview_import(conn, fy2, "tradebook-2025.csv")
        assert p1.new_count == 2 and p2.new_count == 2

        pan_map = {u.account_key: "ABCDE1234F" for u in [*p1.unconfirmed_accounts, *p2.unconfirmed_accounts]}
        c1 = commit_import(conn, cfg, p1, fy1, pan_confirmations=pan_map)
        c2 = commit_import(conn, cfg, p2, fy2, pan_confirmations=pan_map)
        assert c1.inserted_events == 2
        assert c2.inserted_events == 1
        assert c2.skipped_duplicates == 1

        total_events = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        assert total_events == 3
    finally:
        conn.close()


REPO = Path(__file__).resolve().parents[2]


def _cfg(tmp_path: Path) -> Config:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg


def _ist(*args: int) -> datetime:
    return datetime(*args, tzinfo=IST)


def _record_ok(cfg: Config, job_name: str, started: datetime, summary: dict | None = None) -> None:
    conn = connect_rw(cfg.db_path)
    try:
        with write_tx(conn):
            conn.execute(
                "INSERT INTO job_runs (job_name, status, started_at, finished_at, summary) VALUES (?, 'ok', ?, ?, ?)",
                (
                    job_name,
                    started.astimezone(UTC).isoformat(),
                    started.astimezone(UTC).isoformat(),
                    json.dumps(summary or {}),
                ),
            )
    finally:
        conn.close()


class _FakeRunner:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, _config: Config, job_name: str) -> object:
        self.calls.append(job_name)
        return type("R", (), {"status": "ok"})()


def _loop(cfg: Config, runner: _FakeRunner) -> SchedulerLoop:
    # Run jobs inline so the test sees every call as it happens.
    return SchedulerLoop(cfg, runner=runner, spawn=lambda _name, fn: fn())


# ---------------------------------------------------------------------------
# Cron helper
# ---------------------------------------------------------------------------


def test_prev_run_ist_finds_latest_scheduled_minute() -> None:
    # Weekdays 19:00: on Monday 21:00 the last scheduled time is Monday 19:00.
    assert prev_run_ist("0 19 * * 1-5", _ist(2026, 12, 14, 21, 0)) == _ist(2026, 12, 14, 19, 0)
    # On Sunday it is the previous Friday.
    assert prev_run_ist("0 19 * * 1-5", _ist(2026, 12, 13, 12, 0)) == _ist(2026, 12, 11, 19, 0)
    # Exactly on the minute counts as scheduled.
    assert prev_run_ist("30 23 * * *", _ist(2026, 12, 16, 23, 30, 40)) == _ist(2026, 12, 16, 23, 30)
    # Monthly on the 15th.
    assert prev_run_ist("0 6 15 * *", _ist(2026, 12, 14, 0, 0)) == _ist(2026, 11, 15, 6, 0)
    # 29 February only exists every four years.
    assert prev_run_ist("0 0 29 2 *", _ist(2026, 12, 1, 0, 0)) == _ist(2024, 2, 29, 0, 0)


# ---------------------------------------------------------------------------
# Catch-up after downtime
# ---------------------------------------------------------------------------


def _all_jobs_ok_at(cfg: Config, when: datetime) -> None:
    for spec in SCHEDULED_JOBS:
        _record_ok(cfg, spec.job_name, when)


def test_downtime_over_several_scheduled_times_gives_one_catch_up_run(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    now = _ist(2026, 12, 15, 10, 0, 5)
    # Everything ran a minute ago, except the AMFI NAV sync, last done on 10 Dec at 23:30.
    _all_jobs_ok_at(cfg, _ist(2026, 12, 15, 9, 59))
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        conn.execute("DELETE FROM job_runs WHERE job_name = 'sync-nav'")
    conn.close()
    _record_ok(cfg, "sync-nav", _ist(2026, 12, 10, 23, 30, 4))

    # The machine was off from 11 Dec to 15 Dec: four sync-nav times (11, 12, 13, 14 Dec) were missed.
    runner = _FakeRunner()
    loop = _loop(cfg, runner)
    assert loop.tick(now) == ["sync-nav"]
    assert runner.calls == ["sync-nav"]

    # Later ticks the same morning do not run it again.
    assert loop.tick(_ist(2026, 12, 15, 10, 0, 25)) == []
    assert loop.tick(_ist(2026, 12, 15, 10, 30, 0)) == []
    assert runner.calls == ["sync-nav"]

    # A restart after the catch-up succeeded does not run it again either.
    _record_ok(cfg, "sync-nav", _ist(2026, 12, 15, 10, 0, 6))
    runner2 = _FakeRunner()
    assert _loop(cfg, runner2).tick(_ist(2026, 12, 15, 11, 0)) == []
    assert runner2.calls == []


def test_catch_up_skips_paused_jobs_and_runs_never_run_jobs_once(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    update_job_schedule(conn, "backup", enabled=False, cron="30 3 * * *")
    conn.close()
    runner = _FakeRunner()
    loop = _loop(cfg, runner)
    started = loop.tick(_ist(2026, 12, 15, 10, 0))
    assert "backup" not in started
    assert sorted(started) == sorted(s.job_name for s in SCHEDULED_JOBS if s.job_name != "backup")
    assert loop.tick(_ist(2026, 12, 15, 10, 0, 20)) == []
    assert Counter(runner.calls) == Counter(started)


def test_scheduled_minute_runs_once_and_suspend_gap_runs_once(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    _all_jobs_ok_at(cfg, _ist(2026, 12, 14, 18, 0))
    runner = _FakeRunner()
    loop = _loop(cfg, runner)
    assert loop.tick(_ist(2026, 12, 14, 18, 59, 50)) == []
    assert loop.tick(_ist(2026, 12, 14, 19, 0, 10)) == ["sync-bhavcopy"]
    assert loop.tick(_ist(2026, 12, 14, 19, 0, 30)) == []
    # Laptop suspended from 19:01 Monday to 10:00 Wednesday: the scheduler keeps running but sleeps
    # through 23:30 and 23:45 on Monday and Tuesday, 19:00 on Tuesday, the 03:30 backups and the
    # monthly 06:00 run on the 15th. One run each on wake-up.
    assert loop.tick(_ist(2026, 12, 14, 19, 1, 0)) == []
    woke = loop.tick(_ist(2026, 12, 16, 10, 0, 0))
    assert sorted(woke) == ["backup", "sync-benchmark", "sync-bhavcopy", "sync-mf-portfolios", "sync-nav"]
    assert loop.tick(_ist(2026, 12, 16, 10, 0, 20)) == []
    assert Counter(runner.calls) == Counter(["sync-bhavcopy", *woke])


def test_settings_change_takes_effect_without_restart(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    _all_jobs_ok_at(cfg, _ist(2026, 12, 14, 17, 0))
    runner = _FakeRunner()
    loop = _loop(cfg, runner)
    assert loop.tick(_ist(2026, 12, 14, 17, 0, 30)) == []

    conn = connect_rw(cfg.db_path)
    update_job_schedule(conn, "sync-bhavcopy", enabled=True, cron="30 18 * * 1-5")
    conn.close()

    assert loop.tick(_ist(2026, 12, 14, 18, 29, 50)) == []
    assert loop.tick(_ist(2026, 12, 14, 18, 30, 10)) == ["sync-bhavcopy"]
    # The old 19:00 time no longer runs.
    assert loop.tick(_ist(2026, 12, 14, 19, 0, 10)) == []
    assert runner.calls == ["sync-bhavcopy"]


def test_changing_to_an_earlier_time_does_not_run_immediately(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    _all_jobs_ok_at(cfg, _ist(2026, 12, 14, 17, 0))
    runner = _FakeRunner()
    loop = _loop(cfg, runner)
    assert loop.tick(_ist(2026, 12, 14, 18, 40, 0)) == []
    conn = connect_rw(cfg.db_path)
    update_job_schedule(conn, "sync-bhavcopy", enabled=True, cron="30 18 * * 1-5")
    conn.close()
    assert loop.tick(_ist(2026, 12, 14, 18, 40, 20)) == []
    assert runner.calls == []


# ---------------------------------------------------------------------------
# NSE Bhavcopy gap filling
# ---------------------------------------------------------------------------

HELD_ISIN = "INE009A01021"
OTHER_ISIN = "INE040A01034"


def _bhav_zip(d: date) -> bytes:
    ymd = d.isoformat()
    csv_text = (
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,ClsPric,PrvsClsgPric\n"
        f"{ymd},{ymd},CM,NSE,STK,1594,{HELD_ISIN},INFY,EQ,{1800 + d.day}.00,1790.00\n"
        f"{ymd},{ymd},CM,NSE,STK,1333,{OTHER_ISIN},HDFCBANK,EQ,1792.40,1780.10\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"BhavCopy_NSE_CM_0_0_0_{d:%Y%m%d}_F_0000.csv", csv_text)
    return buf.getvalue()


def _bhav_empty_zip(d: date) -> bytes:
    csv_text = "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,ClsPric,PrvsClsgPric\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"BhavCopy_NSE_CM_0_0_0_{d:%Y%m%d}_F_0000.csv", csv_text)
    return buf.getvalue()


class _FakeNse:
    """Serves Bhavcopy zips for listed days, 404 for holidays and unknown days."""

    def __init__(
        self,
        available: set[date],
        errors: dict[date, int] | None = None,
        empty: set[date] | None = None,
    ) -> None:
        self.available = set(available)
        self.errors = dict(errors or {})
        self.empty = set(empty or ())
        self.requests: Counter[date] = Counter()

    def handler(self, request: httpx.Request) -> httpx.Response:
        ymd = str(request.url).split("_0_0_0_")[1][:8]
        d = datetime.strptime(ymd, "%Y%m%d").date()
        self.requests[d] += 1
        if d in self.errors:
            return httpx.Response(self.errors.pop(d))
        if d in self.empty:
            return httpx.Response(200, content=_bhav_empty_zip(d))
        if d in self.available:
            return httpx.Response(200, content=_bhav_zip(d))
        return httpx.Response(404, content=b"Not Found")

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def _held_equity_db(tmp_path: Path) -> tuple[Config, object]:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    z_csv = (
        b"symbol,isin,trade_date,exchange,trade_type,quantity,price,trade_id\n"
        + f"INFY,{HELD_ISIN},2026-11-02,NSE,buy,5,1700.00,T1\n".encode()
    )
    prev = preview_import(conn, z_csv, "tradebook.csv")
    commit_import(
        conn,
        cfg,
        prev,
        z_csv,
        pan_confirmations={u.account_key: "ABCDE1234F" for u in prev.unconfirmed_accounts},
    )
    return cfg, conn


def _bhav_days(conn, isin: str) -> list[str]:
    return [
        str(r["as_of"])
        for r in conn.execute(
            """
            SELECT p.as_of FROM prices p JOIN instruments i ON i.id = p.instrument_id
            WHERE i.isin = ? AND p.source = 'nse_bhavcopy' ORDER BY p.as_of
            """,
            (isin,),
        )
    ]


def test_bhavcopy_fills_five_day_gap_and_does_not_retry_a_holiday(tmp_path: Path) -> None:
    cfg, conn = _held_equity_db(tmp_path)
    inst_id = conn.execute("SELECT id FROM instruments WHERE isin = ?", (HELD_ISIN,)).fetchone()["id"]
    with write_tx(conn):
        for d in ("2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08"):
            conn.execute(
                "INSERT INTO prices (instrument_id, as_of, source, price, currency) VALUES (?, ?, 'nse_bhavcopy', '1750', 'INR')",
                (inst_id, d),
            )

    # 9 Dec is a market holiday (no file). 10, 11, 14, 15 and 16 Dec are missing; 17 Dec is the latest.
    trading = {date(2026, 12, d) for d in (10, 11, 14, 15, 16, 17)}
    nse = _FakeNse(trading)
    with nse.client() as http:
        res = sync_nse_bhavcopy(conn, http, as_of=date(2026, 12, 17))
    assert res["data_date"] == "2026-12-17"
    assert res["gaps_filled"] == ["2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16"]
    assert res["no_data_days"] == ["2026-12-09"]
    assert _bhav_days(conn, HELD_ISIN) == [
        "2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08",
        "2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17",
    ]
    assert nse.requests[date(2026, 12, 9)] == 1

    # Run again (and again): the holiday is not fetched again and filled days are not refetched.
    for _ in range(3):
        with nse.client() as http:
            res2 = sync_nse_bhavcopy(conn, http, as_of=date(2026, 12, 17))
        assert res2["gaps_filled"] == []
    assert nse.requests[date(2026, 12, 9)] == 1
    for d in (10, 11, 14, 15, 16):
        assert nse.requests[date(2026, 12, d)] == 1
    conn.close()


def test_bhavcopy_gap_retries_errors_and_unpublished_days(tmp_path: Path) -> None:
    cfg, conn = _held_equity_db(tmp_path)
    inst_id = conn.execute("SELECT id FROM instruments WHERE isin = ?", (HELD_ISIN,)).fetchone()["id"]
    with write_tx(conn):
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price, currency) VALUES (?, '2026-12-14', 'nse_bhavcopy', '1750', 'INR')",
            (inst_id,),
        )
    # 15 Dec fails with a server error once; 18 Dec is not published yet at the time of the first run.
    nse = _FakeNse({date(2026, 12, d) for d in (15, 16, 17)}, errors={date(2026, 12, 15): 503})
    with nse.client() as http:
        res = sync_nse_bhavcopy(conn, http, as_of=date(2026, 12, 18), gap_fill_days=4)
    assert res["data_date"] == "2026-12-17"
    assert res["gaps_filled"] == ["2026-12-16"]
    assert res["no_data_days"] == []
    assert res["gap_errors"] and "2026-12-15" in res["gap_errors"][0]

    # Next evening 18 Dec is out and 15 Dec works: both are fetched; 18 Dec was never marked as no data.
    nse.available.add(date(2026, 12, 18))
    with nse.client() as http:
        res2 = sync_nse_bhavcopy(conn, http, as_of=date(2026, 12, 18), gap_fill_days=4)
    assert res2["data_date"] == "2026-12-18"
    assert res2["gaps_filled"] == ["2026-12-15"]
    assert "2026-12-15" in _bhav_days(conn, HELD_ISIN)
    conn.close()


def test_bhavcopy_gap_fill_writes_only_held_instruments(tmp_path: Path) -> None:
    cfg, conn = _held_equity_db(tmp_path)
    nse = _FakeNse({date(2026, 12, d) for d in (15, 16)})
    with nse.client() as http:
        res = sync_nse_bhavcopy(conn, http, as_of=date(2026, 12, 16), gap_fill_days=3)
    assert res["gaps_filled"] == ["2026-12-15"]
    # The wider catalogue stays for search, but prices are stored only for held instruments (#29).
    assert conn.execute("SELECT count(*) FROM instruments WHERE isin = ?", (OTHER_ISIN,)).fetchone()[0] == 1
    assert _bhav_days(conn, OTHER_ISIN) == []
    conn.close()


def test_empty_bhavcopy_is_retried_before_recording_no_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chavanni.core.feeds.nse_bhavcopy import EMPTY_BHAVCOPY_MAX_ATTEMPTS

    _pin_clock(monkeypatch, _ist(2026, 12, 17, 20, 0))
    cfg, conn = _held_equity_db(tmp_path)
    inst_id = conn.execute("SELECT id FROM instruments WHERE isin = ?", (HELD_ISIN,)).fetchone()["id"]
    with write_tx(conn):
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price, currency) VALUES (?, '2026-12-14', 'nse_bhavcopy', '1750', 'INR')",
            (inst_id,),
        )
    # 15 Dec is valid; 16 Dec is a valid file with no rows, then NSE fixes it after one retry.
    trading = {date(2026, 12, d) for d in (15, 16, 17)}
    nse = _FakeNse(trading, empty={date(2026, 12, 16)})
    with nse.client() as http:
        res = sync_nse_bhavcopy(conn, http, gap_fill_days=4)
    assert res["gaps_filled"] == ["2026-12-15"]
    assert res["no_data_days"] == []
    assert "2026-12-16" in res.get("empty_file_retries", [""])[0]
    assert "2026-12-16" not in _bhav_days(conn, HELD_ISIN)

    # Still empty on the next run: not a holiday yet.
    with nse.client() as http:
        res2 = sync_nse_bhavcopy(conn, http, gap_fill_days=4)
    assert res2["no_data_days"] == []

    # NSE fixed the file: the retried day is fetched and no no-data day is recorded.
    nse.empty.clear()
    with nse.client() as http:
        res3 = sync_nse_bhavcopy(conn, http, gap_fill_days=4)
    assert res3["gaps_filled"] == ["2026-12-16"]
    assert res3["no_data_days"] == []
    assert "2026-12-16" in _bhav_days(conn, HELD_ISIN)
    assert EMPTY_BHAVCOPY_MAX_ATTEMPTS >= 2
    conn.close()


def test_empty_bhavcopy_becomes_no_data_after_bounded_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chavanni.core.feeds.nse_bhavcopy import EMPTY_BHAVCOPY_MAX_ATTEMPTS

    _pin_clock(monkeypatch, _ist(2026, 12, 17, 20, 0))
    cfg, conn = _held_equity_db(tmp_path)
    inst_id = conn.execute("SELECT id FROM instruments WHERE isin = ?", (HELD_ISIN,)).fetchone()["id"]
    with write_tx(conn):
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price, currency) VALUES (?, '2026-12-14', 'nse_bhavcopy', '1750', 'INR')",
            (inst_id,),
        )
    trading = {date(2026, 12, d) for d in (15, 16, 17)}
    nse = _FakeNse(trading, empty={date(2026, 12, 15)})
    for attempt in range(1, EMPTY_BHAVCOPY_MAX_ATTEMPTS):
        with nse.client() as http:
            res = sync_nse_bhavcopy(conn, http, gap_fill_days=4)
        assert res["no_data_days"] == []
        assert nse.requests[date(2026, 12, 15)] == attempt
    with nse.client() as http:
        final = sync_nse_bhavcopy(conn, http, gap_fill_days=4)
    assert final["no_data_days"] == ["2026-12-15"]
    assert nse.requests[date(2026, 12, 15)] == EMPTY_BHAVCOPY_MAX_ATTEMPTS
    # A later run skips the recorded no-data day.
    with nse.client() as http:
        sync_nse_bhavcopy(conn, http, gap_fill_days=4)
    assert nse.requests[date(2026, 12, 15)] == EMPTY_BHAVCOPY_MAX_ATTEMPTS
    conn.close()


def test_feed_state_save_merges_concurrent_holiday_updates(tmp_path: Path) -> None:
    from chavanni.core.feeds.nse_bhavcopy import (
        _load_no_data_days,
        _save_feed_state,
    )

    cfg = _cfg(tmp_path)
    conn1 = connect_rw(cfg.db_path)
    conn2 = connect_rw(cfg.db_path)
    try:
        _save_feed_state(conn1, add_no_data={"2026-12-09"})
        _save_feed_state(conn2, add_no_data={"2026-12-10"})
        assert _load_no_data_days(conn1) == {"2026-12-09", "2026-12-10"}
    finally:
        conn1.close()
        conn2.close()


def test_startup_catch_up_and_first_regular_tick_do_not_run_a_job_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chavanni.core import clock as clock_mod

    cfg = _cfg(tmp_path)
    # Monday 14 Dec 2026: bhavcopy's last ok run was Friday 18:00, before Friday's 19:00
    # schedule, so it is due for a catch-up at 18:59:50. Other jobs ran Monday 18:00.
    _all_jobs_ok_at(cfg, _ist(2026, 12, 14, 18, 0))
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        conn.execute("DELETE FROM job_runs WHERE job_name = 'sync-bhavcopy'")
    conn.close()
    _record_ok(cfg, "sync-bhavcopy", _ist(2026, 12, 11, 18, 0))

    simulated = [_ist(2026, 12, 14, 18, 59, 50)]
    monkeypatch.setattr(clock_mod, "now_utc", lambda: simulated[0].astimezone(UTC))
    calls: list[str] = []

    class SlowRunner:
        def __call__(self, _config: Config, job_name: str) -> object:
            calls.append(job_name)
            # The slow catch-up runs past 19:00.
            if job_name == "sync-bhavcopy":
                simulated[0] = _ist(2026, 12, 14, 19, 0, 10)
            return type("R", (), {"status": "ok"})()

    loop = SchedulerLoop(cfg, runner=SlowRunner(), spawn=lambda _name, fn: fn())
    assert loop.tick() == ["sync-bhavcopy"]
    assert loop.tick() == []
    assert calls == ["sync-bhavcopy"]
    # The next day's schedule still runs normally.
    assert "sync-bhavcopy" in loop.tick(_ist(2026, 12, 15, 19, 0, 10))


def test_catch_up_finished_before_the_scheduled_time_does_not_cancel_it(tmp_path: Path) -> None:
    """A quick catch-up at 18:59:50 can't have seen the 19:00 data, so 19:00 still runs."""
    cfg = _cfg(tmp_path)
    _all_jobs_ok_at(cfg, _ist(2026, 12, 14, 18, 0))
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        conn.execute("DELETE FROM job_runs WHERE job_name = 'sync-bhavcopy'")
    conn.close()
    _record_ok(cfg, "sync-bhavcopy", _ist(2026, 12, 11, 18, 0))

    calls: list[str] = []
    start = _ist(2026, 12, 14, 18, 59, 50)
    with pytest.MonkeyPatch.context() as mp:
        _pin_clock(mp, start)
        loop = SchedulerLoop(cfg, runner=lambda _c, job: calls.append(job), spawn=lambda _n, fn: fn())
        assert loop.tick(start) == ["sync-bhavcopy"]
        assert loop.tick(_ist(2026, 12, 14, 19, 0, 10)) == ["sync-bhavcopy"]
    assert calls == ["sync-bhavcopy", "sync-bhavcopy"]


# ---------------------------------------------------------------------------
# Data dates
# ---------------------------------------------------------------------------


def test_amfi_sync_records_data_date(tmp_path: Path) -> None:
    amfi_txt = (
        "Open Ended Schemes(Equity Scheme - Flexi Cap Fund)\n"
        "PPFAS Mutual Fund\n"
        "122639;INF879O01027;-;Parag Parikh Flexi Cap Fund - Direct Plan - Growth;85.1234;15-Dec-2026\n"
        "135759;INF846K01WJ1;-;Axis Flexi Cap Fund;Regular Plan;Growth Option;27.7615;16-Dec-2026\n"
    )
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    res = sync_amfi_nav(conn, raw_text=amfi_txt)
    conn.close()
    assert res["data_date"] == "2026-12-16"


def _pin_clock(monkeypatch: pytest.MonkeyPatch, when: datetime) -> None:
    monkeypatch.setattr(clock, "now_utc", lambda: when.astimezone(UTC))


def test_job_that_succeeds_with_old_data_is_shown_as_old(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_clock(monkeypatch, _ist(2026, 12, 17, 23, 40))
    cfg, conn = _held_equity_db(tmp_path)
    inst_id = conn.execute("SELECT id FROM instruments WHERE isin = ?", (HELD_ISIN,)).fetchone()["id"]
    with write_tx(conn):
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price, currency) VALUES (?, '2026-12-09', 'nse_bhavcopy', '1750', 'INR')",
            (inst_id,),
        )
    sess = create_session(conn, scope="full")
    conn.close()
    # Both feeds "succeeded" tonight, but NSE only had 9 Dec data and AMFI had nothing for us.
    _record_ok(cfg, "sync-bhavcopy", _ist(2026, 12, 17, 19, 0, 5), {"data_date": "2026-12-09"})
    _record_ok(cfg, "sync-nav", _ist(2026, 12, 17, 23, 30, 2))

    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    with client:
        ov = client.get("/api/overview").json()
    chips = {c["source_kind"]: c for c in ov["freshness_chips"]}
    bhav = chips["sync-bhavcopy"]
    assert bhav["last_date"] == "2026-12-09"
    assert bhav["age_days"] == 8
    assert bhav["stale"] is True
    assert bhav["last_checked_at"] is not None
    assert clock.to_ist_date(bhav["last_checked_at"]) == date(2026, 12, 17)

    nav = chips["sync-nav"]
    assert nav["last_date"] is None  # no AMFI prices at all: unknown, not "today"
    assert nav["stale"] is True
    assert nav["last_checked_at"] is not None


def test_job_run_without_data_date_does_not_fall_back_to_prices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chavanni.core.jobs import latest_feed_check

    _pin_clock(monkeypatch, _ist(2026, 12, 17, 23, 40))
    cfg, conn = _held_equity_db(tmp_path)
    inst_id = conn.execute("SELECT id FROM instruments WHERE isin = ?", (HELD_ISIN,)).fetchone()["id"]
    with write_tx(conn):
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price, currency) VALUES (?, '2026-12-17', 'nse_bhavcopy', '1750', 'INR')",
            (inst_id,),
        )
    conn.close()
    _record_ok(cfg, "sync-bhavcopy", _ist(2026, 12, 17, 19, 0, 5), {"parsed_rows": 10})
    conn = connect_rw(cfg.db_path)
    try:
        check = latest_feed_check(conn, "sync-bhavcopy")
    finally:
        conn.close()
    assert check.last_checked_at is not None
    assert check.data_date is None


def test_fresh_data_is_not_stale_and_schedule_shows_last_data_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_clock(monkeypatch, _ist(2026, 12, 17, 23, 40))
    cfg, conn = _held_equity_db(tmp_path)
    inst_id = conn.execute("SELECT id FROM instruments WHERE isin = ?", (HELD_ISIN,)).fetchone()["id"]
    with write_tx(conn):
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price, currency) VALUES (?, '2026-12-17', 'nse_bhavcopy', '1750', 'INR')",
            (inst_id,),
        )
    conn.close()
    _record_ok(cfg, "sync-bhavcopy", _ist(2026, 12, 17, 19, 0, 5), {"data_date": "2026-12-17"})
    conn = connect_rw(cfg.db_path)
    sched = {j["job_name"]: j for j in get_job_schedules(conn)}
    conn.close()
    assert sched["sync-bhavcopy"]["last_data_date"] == "2026-12-17"
    assert sched["sync-nav"]["last_data_date"] is None


def test_sync_all_data_date_is_used_by_both_overview_and_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chavanni.core.jobs import latest_feed_check, latest_feed_data_date

    _pin_clock(monkeypatch, _ist(2026, 12, 17, 23, 40))
    cfg, conn = _held_equity_db(tmp_path)
    conn.close()
    _record_ok(cfg, "sync-bhavcopy", _ist(2026, 12, 16, 19, 0, 5), {"data_date": "2026-12-10"})
    _record_ok(
        cfg,
        "sync-all",
        _ist(2026, 12, 17, 23, 20, 0),
        {
            "sync_nav": {"data_date": "2026-12-17"},
            "sync_bhavcopy": {"data_date": "2026-12-16"},
            "sync_benchmark": {"data_date": "2026-12-17"},
        },
    )
    conn = connect_rw(cfg.db_path)
    sched = {j["job_name"]: j for j in get_job_schedules(conn)}
    assert sched["sync-bhavcopy"]["last_data_date"] == "2026-12-16"
    assert sched["sync-nav"]["last_data_date"] == "2026-12-17"
    assert latest_feed_data_date(conn, "sync-bhavcopy") == date(2026, 12, 16)
    sess = create_session(conn, scope="full")
    conn.close()

    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    with client:
        ov = client.get("/api/overview").json()
    chips = {c["source_kind"]: c for c in ov["freshness_chips"]}
    assert chips["sync-bhavcopy"]["last_date"] == sched["sync-bhavcopy"]["last_data_date"]
    assert chips["sync-nav"]["last_date"] == sched["sync-nav"]["last_data_date"]
    assert latest_feed_check(connect_rw(cfg.db_path), "sync-bhavcopy").data_date == date(
        2026, 12, 16
    )


def test_failed_sync_all_part_does_not_become_last_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import patch

    from chavanni.core.jobs import FeedCheck, latest_feed_check, run_job

    cfg = _cfg(tmp_path)
    _record_ok(cfg, "sync-benchmark", _ist(2026, 12, 16, 23, 46, 0), {"data_date": "2026-12-16"})
    with (
        patch("chavanni.core.jobs.sync_amfi_nav", return_value={"data_date": "2026-12-17"}),
        patch("chavanni.core.jobs.sync_nse_bhavcopy", return_value={"data_date": "2026-12-17"}),
        patch("chavanni.core.jobs.sync_nifty_benchmark", side_effect=RuntimeError("Yahoo offline")),
    ):
        res = run_job(cfg, "sync-all")
    assert res.status == "ok"
    conn = connect_rw(cfg.db_path)
    try:
        failed = conn.execute(
            "SELECT status, error FROM job_runs WHERE job_name = 'sync-benchmark' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert failed["status"] == "failed" and "Yahoo offline" in failed["error"]
        check = latest_feed_check(conn, "sync-benchmark")
        assert check == FeedCheck(last_checked_at=check.last_checked_at, data_date=date(2026, 12, 16))
        assert check.last_checked_at is not None
        sched = {j["job_name"]: j for j in get_job_schedules(conn)}
        assert sched["sync-benchmark"]["last_data_date"] == "2026-12-16"
        assert sched["sync-benchmark"]["last_status"] == "failed"
    finally:
        conn.close()
    # No prior success: the failed part reports no successful check at all.
    cfg2 = _cfg(tmp_path / "second")
    with (
        patch("chavanni.core.jobs.sync_amfi_nav", return_value={}),
        patch("chavanni.core.jobs.sync_nse_bhavcopy", return_value={}),
        patch("chavanni.core.jobs.sync_nifty_benchmark", side_effect=RuntimeError("Yahoo offline")),
    ):
        run_job(cfg2, "sync-all")
    conn2 = connect_rw(cfg2.db_path)
    try:
        assert latest_feed_check(conn2, "sync-benchmark") == FeedCheck(None, None)
    finally:
        conn2.close()


# ---------------------------------------------------------------------------
# Deployment: one scheduler, no clone-path assumptions
# ---------------------------------------------------------------------------


def test_native_systemd_deployment_uses_the_db_scheduler() -> None:
    systemd = REPO / "deploy" / "systemd"
    assert not list(systemd.glob("*.timer")), "systemd timers duplicate the DB schedule"
    assert not (REPO / "deploy" / "crontab").exists()
    units = {p.name: p.read_text() for p in systemd.glob("*.service")}
    assert set(units) == {"chavanni-web.service", "chavanni-scheduler.service"}
    for name, text in units.items():
        assert "dev/chavanni" not in text, f"{name} assumes where the repo was cloned"
        exec_lines = [ln for ln in text.splitlines() if ln.startswith("ExecStart=")]
        assert exec_lines and exec_lines[0].startswith("ExecStart=%h/.local/bin/chavanni "), name
    assert "chavanni scheduler" in units["chavanni-scheduler.service"]
    cli = (REPO / "src" / "chavanni" / "cli" / "main.py").read_text()
    assert 'sub.add_parser("scheduler"' in cli
    assert 'run_scheduler_loop(cfg, poll_seconds=args.poll_seconds)' in cli
