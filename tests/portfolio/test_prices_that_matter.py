"""Prices and instruments are stored and loaded only for instruments that matter (#29)."""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
import zipfile
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.clock import today_ist
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.feeds import immediate
from chavanni.core.feeds.amfi import sync_amfi_nav
from chavanni.core.feeds.benchmark import MFAPI_NIFTY50_URL, sync_nifty_benchmark
from chavanni.core.feeds.nse_bhavcopy import sync_nse_bhavcopy
from chavanni.core.ledger.cache import LedgerCache
from chavanni.core.ledger.engine import latest_price, load_ledger
from chavanni.core.ledger.scope import instruments_that_matter
from chavanni.core.seed_demo import seed_demo_data
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name


def _cfg(tmp_path: Path) -> Config:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg


def _add_account_and_event(
    conn: sqlite3.Connection,
    *,
    pan: str,
    instrument_id: int,
    account_id: int | None = None,
    event_type: str = "BUY",
    quantity: str = "10",
    price: str = "100",
    trade_date: str = "2026-04-10",
    key: str = "k1",
) -> int:
    if account_id is None:
        account_id = conn.execute(
            "SELECT id FROM accounts WHERE owner_pan = ? LIMIT 1", (pan,)
        ).fetchone()[0]
    conn.execute(
        "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
        "price, amount, fees, source_kind, dedup_key, occurrence_index, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, '0', 'manual', ?, 0, '2026-01-01')",
        (event_type, account_id, instrument_id, trade_date, quantity, price,
         str(Decimal(quantity) * Decimal(price)), f"{key}-{instrument_id}-{trade_date}-{event_type}"),
    )
    return account_id


def _seed_base(conn: sqlite3.Connection) -> None:
    now = "2026-01-01T00:00:00+00:00"
    conn.execute("INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ABCDE1234F', 'Me', 1, ?)", (now,))
    conn.execute(
        "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
        "VALUES ('mf_folio', 'AMC', 'F1', 'ABCDE1234F', ?)",
        (now,),
    )


def test_mattering_instruments_covers_sold_out_bought_again_benchmark_and_lookthrough(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        _seed_base(conn)
        acc = conn.execute("SELECT id FROM accounts LIMIT 1").fetchone()["id"]
        held = conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('mutual_fund', 'INFHELD00001', 'Held')"
        ).lastrowid
        sold_out = conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('equity', 'INEHELD00001', 'Sold Out')"
        ).lastrowid
        bought_again = conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('equity', 'INEHELD00002', 'Bought Again')"
        ).lastrowid
        unheld = conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('mutual_fund', 'INFUNHELD001', 'Unheld')"
        ).lastrowid
        benchmark = conn.execute(
            "INSERT INTO instruments (kind, ticker, name) VALUES ('benchmark', 'NIFTY50', 'Nifty')"
        ).lastrowid
        underlying = conn.execute(
            "INSERT INTO instruments (kind, isin, name, sector) VALUES ('equity', 'INEUNDER0001', 'Underlying', 'IT')"
        ).lastrowid
        _add_account_and_event(conn, pan="ABCDE1234F", instrument_id=held, account_id=acc, key="h")
        _add_account_and_event(conn, pan="ABCDE1234F", instrument_id=sold_out, account_id=acc, key="s1")
        _add_account_and_event(conn, pan="ABCDE1234F", instrument_id=sold_out, account_id=acc,
                               event_type="SELL", quantity="-10", key="s2")
        _add_account_and_event(conn, pan="ABCDE1234F", instrument_id=bought_again, account_id=acc, key="b1")
        conn.execute(
            "INSERT INTO mf_portfolio_holdings (scheme_id, month, holding_isin, holding_name, weight, source) "
            "VALUES (?, '2026-11', 'INEUNDER0001', 'Underlying', '10', 'feed')",
            (held,),
        )
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price) VALUES (?, '2026-12-15', 'nse_bhavcopy', '10')",
            (unheld,),
        )
    matters = instruments_that_matter(conn)
    assert {held, sold_out, bought_again, benchmark}.issubset(matters.priced)
    assert underlying not in matters.priced
    assert underlying in matters.loaded
    assert unheld not in matters.priced and unheld not in matters.loaded
    conn.close()


def test_load_ledger_skips_unheld_prices_and_instruments_but_keeps_search(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        _seed_base(conn)
        acc = conn.execute("SELECT id FROM accounts LIMIT 1").fetchone()["id"]
        held = conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('mutual_fund', 'INFHELD00001', 'Held Fund')"
        ).lastrowid
        unheld = conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('mutual_fund', 'INFUNHELD001', 'Searchable Unheld Fund')"
        ).lastrowid
        _add_account_and_event(conn, pan="ABCDE1234F", instrument_id=held, account_id=acc, key="h")
        for iid, px in ((held, "11"), (unheld, "22")):
            for d in ("2026-12-14", "2026-12-15"):
                conn.execute(
                    "INSERT INTO prices (instrument_id, as_of, source, price) VALUES (?, ?, 'nse_bhavcopy', ?)",
                    (iid, d, px),
                )
    ledger = load_ledger(conn)
    assert held in ledger.instruments and unheld not in ledger.instruments
    assert held in ledger.prices_by_inst and unheld not in ledger.prices_by_inst
    assert len(ledger.prices_by_inst[held]) == 2
    sess = create_session(conn, scope="full")
    conn.close()
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    with client:
        res = client.get("/api/instruments/search", params={"q": "Searchable Unheld"})
    assert res.status_code == 200
    assert [r["id"] for r in res.json()] == [unheld]


def _amfi_text(rows: list[tuple[str, str, str, str]]) -> str:
    lines = ["Open Ended Schemes(Equity Scheme - Flexi Cap Fund)", "Test Mutual Fund"]
    for code, isin, name, nav in rows:
        lines.append(f"{code};{isin};-;{name};{nav};15-Dec-2026")
    return "\n".join(lines)


def test_amfi_stores_catalogue_for_search_but_prices_only_mattering(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        _seed_base(conn)
        acc = conn.execute("SELECT id FROM accounts LIMIT 1").fetchone()["id"]
        held = conn.execute(
            "INSERT INTO instruments (kind, isin, amfi_code, name) "
            "VALUES ('mutual_fund', 'INFHELD00001', '111111', 'Held Fund')"
        ).lastrowid
        _add_account_and_event(conn, pan="ABCDE1234F", instrument_id=held, account_id=acc, key="h")
    text = _amfi_text([
        ("111111", "INFHELD00001", "Held Fund", "12.5"),
        ("222222", "INFUNHELD001", "Unheld Fund", "99.0"),
    ])
    res = sync_amfi_nav(conn, raw_text=text)
    assert res["prices_upserted"] == 1
    ids = {r["isin"]: r["id"] for r in conn.execute("SELECT id, isin FROM instruments")}
    assert "INFUNHELD001" in ids  # full catalogue for search
    assert conn.execute("SELECT count(*) FROM prices WHERE instrument_id = ?", (ids["INFUNHELD001"],)).fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM prices WHERE instrument_id = ?", (ids["INFHELD00001"],)).fetchone()[0] == 1
    conn.close()


def test_bhavcopy_stores_catalogue_but_prices_only_mattering(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        _seed_base(conn)
        acc = conn.execute("SELECT id FROM accounts LIMIT 1").fetchone()["id"]
        held = conn.execute(
            "INSERT INTO instruments (kind, isin, ticker, name) "
            "VALUES ('equity', 'INEHELD00001', 'HELD', 'Held Stock')"
        ).lastrowid
        unheld = conn.execute(
            "INSERT INTO instruments (kind, isin, ticker, name) "
            "VALUES ('equity', 'INEUNHELD001', 'UNHELD', 'Unheld Stock')"
        ).lastrowid
        _add_account_and_event(conn, pan="ABCDE1234F", instrument_id=held, account_id=acc, key="h")
    csv_text = (
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,ClsPric,PrvsClsgPric\n"
        "2026-12-15,2026-12-15,CM,NSE,STK,1,INEHELD00001,HELD,EQ,101.00,99.00\n"
        "2026-12-15,2026-12-15,CM,NSE,STK,2,INEUNHELD001,UNHELD,EQ,202.00,199.00\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("bhav.csv", csv_text)
    res = sync_nse_bhavcopy(conn, zip_bytes=buf.getvalue())
    assert res["prices_upserted"] == 1
    assert conn.execute("SELECT count(*) FROM prices WHERE instrument_id = ?", (held,)).fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM prices WHERE instrument_id = ?", (unheld,)).fetchone()[0] == 0
    # Catalogue row still exists for search.
    assert conn.execute("SELECT count(*) FROM instruments WHERE id = ?", (unheld,)).fetchone()[0] == 1
    conn.close()


def test_benchmark_prices_are_always_kept(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        _seed_base(conn)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == MFAPI_NIFTY50_URL:
            return httpx.Response(200, json={"data": [{"date": "15-12-2026", "nav": "12345.6789"}]})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        res = sync_nifty_benchmark(conn, http=http)
    assert res["prices_upserted"] == 1
    assert conn.execute("SELECT count(*) FROM prices p JOIN instruments i ON i.id = p.instrument_id WHERE i.kind='benchmark'").fetchone()[0] == 1
    ledger = load_ledger(conn)
    assert any(i.kind == "benchmark" for i in ledger.instruments.values())
    conn.close()


def test_import_fetches_price_and_history_without_blocking_or_failing_on_network_down(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Pin a weekday so the bhavcopy lookback always requests the date the mock answers.
    monkeypatch.setattr(clock, "now_utc", lambda: datetime(2026, 12, 18, 6, 0, tzinfo=UTC))
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    now = "2026-01-01T00:00:00+00:00"
    with write_tx(conn):
        _seed_base(conn)
        acc = conn.execute("SELECT id FROM accounts LIMIT 1").fetchone()["id"]
        inst = conn.execute(
            "INSERT INTO instruments (kind, isin, ticker, exchange, name) "
            "VALUES ('equity', 'INEHELD00001', 'HELD', 'NSE', 'Held Stock')"
        ).lastrowid
        _add_account_and_event(conn, pan="ABCDE1234F", instrument_id=inst, account_id=acc, key="h")
        # Simulate the import file row that the pipeline would have written.
        imp = conn.execute(
            "INSERT INTO import_files (sha256, filename, parser_version, source_kind, imported_at) "
            "VALUES ('abc', 'x.csv', 'v1', 'zerodha_tradebook', ?)",
            (now,),
        ).lastrowid
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
            "price, amount, fees, source_kind, import_file_id, dedup_key, occurrence_index, created_at) "
            "VALUES ('BUY', ?, ?, '2026-04-10', '10', '100', '1000', '0', 'zerodha_tradebook', ?, 'imp', 0, '2026-01-01')",
            (acc, inst, imp),
        )

    today = today_ist()
    ymd = today.strftime("%Y%m%d")
    csv_text = (
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,ClsPric,PrvsClsgPric\n"
        f"{today.isoformat()},{today.isoformat()},CM,NSE,STK,1,INEHELD00001,HELD,EQ,101.00,99.00\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("bhav.csv", csv_text)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "nsearchives.nseindia.com" in url and ymd in url:
            return httpx.Response(200, content=buf.getvalue())
        if "finance.yahoo.com" in url:
            return httpx.Response(
                200,
                json={"chart": {"result": [{"timestamp": [1767600000], "indicators": {"quote": [{"close": [101.5]}]}}]}},
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        res = immediate.refresh_missing_prices(conn, cfg, http=http)
    assert res["errors"] == {}
    rows = conn.execute("SELECT source, price FROM prices WHERE instrument_id = ?", (inst,)).fetchall()
    assert {r["source"] for r in rows} >= {"nse_bhavcopy", "yahoo_historical"}

    with write_tx(conn):
        conn.execute("DELETE FROM prices WHERE instrument_id = ?", (inst,))
    monkeypatch.setattr(immediate, "today_ist", lambda: today_ist() + timedelta(days=1))

    # Network failure is recorded, never raised into the import path.
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    with httpx.Client(transport=httpx.MockTransport(down)) as http:
        res2 = immediate.refresh_missing_prices(conn, cfg, http=http)
    assert res2["errors"]
    conn.close()


def test_ledger_cache_ignores_session_and_job_log_writes_but_not_scheduler_price_writes(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    conn.close()
    cache = LedgerCache(cfg.db_path)
    try:
        a = cache.get()
        conn = connect_rw(cfg.db_path)
        with write_tx(conn):
            conn.execute(
                "INSERT INTO sessions (token_hash, scope, created_at, expires_at, last_seen_at) "
                "VALUES ('x', 'full', '2026-01-01', '2099-01-01', '2026-01-01')"
            )
            conn.execute(
                "INSERT INTO job_runs (job_name, status, started_at, finished_at, summary) "
                "VALUES ('sync-nav', 'ok', '2026-01-01', '2026-01-01', '{}')"
            )
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES ('x', 'y', '2026-01-01') "
                "ON CONFLICT(key) DO UPDATE SET value='z'"
            )
        conn.close()
        assert cache.get() is a

        # Another process (here another connection) writes a price: must be seen.
        conn = connect_rw(cfg.db_path)
        inst = conn.execute(
            "SELECT p.instrument_id FROM prices p JOIN instruments i ON i.id = p.instrument_id "
            "WHERE p.source = 'amfi_nav' LIMIT 1"
        ).fetchone()["instrument_id"]
        with write_tx(conn):
            conn.execute("UPDATE prices SET price = '1.23' WHERE instrument_id = ?", (inst,))
        conn.close()
        b = cache.get()
        assert b is not a
        assert latest_price(b, inst).price == Decimal("1.23")
    finally:
        cache.close()


def test_ledger_cache_other_process_write_is_seen(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    conn.close()
    cache = LedgerCache(cfg.db_path)
    try:
        before = cache.get()
        # Touch only a session from a real separate process.
        script = (
            "import sqlite3\n"
            f"c=sqlite3.connect({str(cfg.db_path)!r})\n"
            "c.execute(\"INSERT INTO sessions (token_hash, scope, created_at, expires_at, last_seen_at) VALUES ('sp','full','2026-01-01','2099-01-01','2026-01-01')\")\n"
            "c.commit(); c.close()\n"
        )
        subprocess.run([sys.executable, "-c", script], check=True)
        assert cache.get() is before
        script2 = (
            "import sqlite3\n"
            f"c=sqlite3.connect({str(cfg.db_path)!r})\n"
            "c.execute(\"UPDATE pans SET label='Other Process' WHERE is_primary=1\")\n"
            "c.commit(); c.close()\n"
        )
        subprocess.run([sys.executable, "-c", script2], check=True)
        after = cache.get()
        assert after is not before
        assert any(p.label == "Other Process" for p in after.pans.values())
    finally:
        cache.close()



def test_sync_all_failed_part_with_empty_error_message_counts_as_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import patch

    from chavanni.core.jobs import FeedCheck, latest_feed_check, run_job

    cfg = _cfg(tmp_path)
    with (
        patch("chavanni.core.jobs.sync_amfi_nav", return_value={"data_date": "2026-12-17"}),
        patch("chavanni.core.jobs.sync_nse_bhavcopy", return_value={"data_date": "2026-12-17"}),
        patch("chavanni.core.jobs.sync_nifty_benchmark", side_effect=TimeoutError()),
    ):
        res = run_job(cfg, "sync-all")
    assert res.summary["sync_benchmark"] == {"error": "TimeoutError"}
    conn = connect_rw(cfg.db_path)
    try:
        assert latest_feed_check(conn, "sync-benchmark") == FeedCheck(None, None)
        # Even a stored summary with a bare empty error string is skipped by latest_feed_check.
        with write_tx(conn):
            conn.execute(
                "INSERT INTO job_runs (job_name, status, started_at, finished_at, summary) "
                "VALUES ('sync-all', 'ok', '2026-12-17T19:00:00+00:00', '2026-12-17T19:00:00+00:00', "
                "'{\"sync_benchmark\": {\"error\": \"\"}}')"
            )
        assert latest_feed_check(conn, "sync-benchmark") == FeedCheck(None, None)
    finally:
        conn.close()


def _write_sql(cfg: Config, sql: str, params: tuple[object, ...] = ()) -> None:
    conn = connect_rw(cfg.db_path)
    try:
        with write_tx(conn):
            conn.execute(sql, params)
    finally:
        conn.close()


def test_every_table_that_can_change_a_result_invalidates_the_cache(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    conn.close()
    cache = LedgerCache(cfg.db_path)
    try:
        changes: list[tuple[str, str, tuple[object, ...]]] = [
            ("pans", "UPDATE pans SET label = label || 'x' WHERE pan = 'ABCDE1234F'", ()),
            ("accounts", "UPDATE accounts SET institution = institution || 'x' WHERE id = (SELECT MIN(id) FROM accounts)", ()),
            ("instruments", "UPDATE instruments SET name = name || 'x' WHERE id = (SELECT MIN(id) FROM instruments WHERE kind = 'mutual_fund')", ()),
            (
                "ledger_events",
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
                "price, amount, fees, source_kind, dedup_key, occurrence_index, created_at) "
                "SELECT 'BUY', a.id, i.id, '2024-01-01', '1', '10', '10', '0', 'manual', 'cache-test', 0, "
                "'2026-01-01' FROM accounts a JOIN instruments i ON i.kind = 'equity' LIMIT 1",
                (),
            ),
            (
                "corporate_actions",
                "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, ratio_den, source, created_at) "
                "SELECT id, 'SPLIT', '2024-01-01', '1', '1', 'manual', '2026-01-01' FROM instruments WHERE kind = 'equity' LIMIT 1",
                (),
            ),
            (
                "prices",
                "UPDATE prices SET price = '1.23' WHERE rowid = (SELECT MIN(p.rowid) FROM prices p JOIN instruments i ON i.id = p.instrument_id WHERE i.kind = 'mutual_fund')",
                (),
            ),
            (
                "scheme_classification",
                "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source) "
                "SELECT id, '2026-01-01', 'other', 'test' FROM instruments WHERE kind = 'mutual_fund' LIMIT 1 "
                "ON CONFLICT(instrument_id, effective_from) DO UPDATE SET source = 'test2'",
                (),
            ),
            (
                "nav_2018_01_31",
                "INSERT INTO nav_2018_01_31 (instrument_id, fmv, source) "
                "SELECT id, '99.00', 'test' FROM instruments WHERE kind = 'equity' LIMIT 1 "
                "ON CONFLICT(instrument_id, source) DO UPDATE SET fmv = '99.00'",
                (),
            ),
            (
                "statement_snapshots",
                "INSERT INTO statement_snapshots (import_file_id, account_id, instrument_id, as_of, reported_units, source_kind) "
                "SELECT f.id, a.id, i.id, '2026-01-01', '1', 'cas_cams' FROM import_files f, accounts a, instruments i "
                "WHERE f.status = 'committed' AND i.kind = 'equity' LIMIT 1",
                (),
            ),
            (
                "import_files",
                "UPDATE import_files SET imported_at = '2026-12-18T00:00:00+00:00' WHERE id = (SELECT MIN(id) FROM import_files WHERE status = 'committed')",
                (),
            ),
            (
                "mf_portfolio_holdings",
                "UPDATE mf_portfolio_holdings SET weight = weight || '0' WHERE rowid = (SELECT MIN(rowid) FROM mf_portfolio_holdings)",
                (),
            ),
        ]
        previous = cache.get()
        for name, sql, params in changes:
            _write_sql(cfg, sql, params)
            current = cache.get()
            assert current is not previous, f"write to {name} did not invalidate the cache"
            previous = current
    finally:
        cache.close()


def test_import_refresh_fetches_mutual_fund_latest_and_history(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    now = "2026-01-01T00:00:00+00:00"
    with write_tx(conn):
        _seed_base(conn)
        acc = conn.execute("SELECT id FROM accounts LIMIT 1").fetchone()["id"]
        inst = conn.execute(
            "INSERT INTO instruments (kind, isin, amfi_code, name) "
            "VALUES ('mutual_fund', 'INFHELD00001', '555555', 'Held Fund')"
        ).lastrowid
        imp = conn.execute(
            "INSERT INTO import_files (sha256, filename, parser_version, source_kind, imported_at) "
            "VALUES ('mf', 'x.csv', 'v1', 'cas_cams', ?)",
            (now,),
        ).lastrowid
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
            "price, amount, fees, source_kind, import_file_id, dedup_key, created_at) "
            "VALUES ('BUY', ?, ?, '2026-04-10', '10', '100', '1000', '0', 'cas_cams', ?, 'mf', ?)",
            (acc, inst, imp, now),
        )
    today = today_ist()
    older = today - timedelta(days=1)
    nav_text = (
        "Open Ended Schemes(Equity Scheme - Flexi Cap Fund)\nAMC\n"
        f"555555;INFHELD00001;-;Held Fund;12.5000;{today.strftime('%d-%b-%Y')}\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "portal.amfiindia.com" in url:
            return httpx.Response(200, text=nav_text)
        if "api.mfapi.in/mf/555555" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"date": today.strftime("%d-%m-%Y"), "nav": "12.5000"},
                        {"date": older.strftime("%d-%m-%Y"), "nav": "11.0000"},
                    ]
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        res = immediate.refresh_missing_prices(conn, cfg, http=http)
    assert res["errors"] == {}
    sources = {r["source"] for r in conn.execute("SELECT source FROM prices WHERE instrument_id = ?", (inst,))}
    assert "amfi_nav" in sources and "mfapi_historical" in sources
    conn.close()


