"""Follow-up fixes for #29: immediate price refresh triggers, CLI foreground fetch, API cache safety."""

from __future__ import annotations

import json
import threading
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
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.seed_demo import seed_demo_data

from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

def _cfg(tmp_path: Path) -> Config:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg

def _seed_base(conn) -> None:
    now = "2026-01-01T00:00:00+00:00"
    conn.execute(
        "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ABCDE1234F', 'Me', 1, ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
        "VALUES ('mf_folio', 'AMC', 'F1', 'ABCDE1234F', ?)",
        (now,),
    )

def _event(conn, acc: int, inst: int, key: str, *, qty: str = "10", price: str = "100") -> None:
    conn.execute(
        "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
        "price, amount, fees, source_kind, dedup_key, occurrence_index, created_at) "
        "VALUES ('BUY', ?, ?, '2026-04-10', ?, ?, ?, '0', 'manual', ?, 0, '2026-01-01')",
        (acc, inst, qty, price, str(Decimal(qty) * Decimal(price)), key),
    )

def test_instruments_needing_prices_are_event_instruments_without_any_price(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        _seed_base(conn)
        acc = conn.execute("SELECT id FROM accounts LIMIT 1").fetchone()["id"]
        missing = conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('mutual_fund', 'INFMISS00001', 'Missing')"
        ).lastrowid
        priced = conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('mutual_fund', 'INFPRIC00001', 'Priced')"
        ).lastrowid
        unheld = conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('mutual_fund', 'INFUNHELD001', 'Unheld')"
        ).lastrowid
        sold_out = conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('equity', 'INESOLD00001', 'Sold Out')"
        ).lastrowid
        _event(conn, acc, missing, "m1")
        _event(conn, acc, priced, "p1")
        _event(conn, acc, sold_out, "s1")
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
            "price, amount, fees, source_kind, dedup_key, occurrence_index, created_at) "
            "VALUES ('SELL', ?, ?, '2026-05-10', '-10', '100', '-1000', '0', 'manual', 's2', 0, '2026-01-01')",
            (acc, sold_out),
        )
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price) VALUES (?, '2026-12-15', 'nse_bhavcopy', '10')",
            (priced,),
        )
    assert immediate.instruments_needing_prices(conn) == sorted([missing, sold_out])
    assert unheld not in immediate.instruments_needing_prices(conn)
    conn.close()

def test_web_manual_add_edit_and_undo_schedule_refresh_only_for_unpriced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    sess = create_session(conn, scope="full")
    conn.close()
    app = create_app(cfg)
    client = TestClient(app, base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    hdrs = {"Origin": "https://localhost"}
    calls: list[Config] = []

    def fake_schedule(config):  # noqa: ANN001
        calls.append(config)
        return None

    monkeypatch.setattr(immediate, "schedule_price_refresh", fake_schedule)
    with client:
        # Existing priced holding: no download needed.
        r = client.post(
            "/api/manual-events",
            json={
                "pan": "ABCDE1234F",
                "kind": "equity",
                "isin": "INE467B01029",
                "name": "Tata Consultancy Services Ltd",
                "event_type": "BUY",
                "trade_date": "2026-04-10",
                "quantity": "1",
                "price": "100",
                "amount": "100",
            },
            headers=hdrs,
        )
        assert r.status_code == 200, r.text
        assert calls == []

        # Commit an older import for an unpriced instrument, then check how later actions react.
        conn2 = connect_rw(cfg.db_path)
        csv = b"""symbol,isin,trade_date,exchange,trade_type,quantity,price,trade_id
UNDOCO,INEUNDO00029,2026-10-05,NSE,buy,5,100.00,U29
"""
        prev = preview_import(conn2, csv, "undo.csv")
        imp = commit_import(
            conn2,
            cfg,
            prev,
            csv,
            pan_confirmations={u.account_key: "ABCDE1234F" for u in prev.unconfirmed_accounts},
        )
        conn2.close()

        r = client.post(
            "/api/manual-events",
            json={
                "pan": "ABCDE1234F",
                "kind": "equity",
                "ticker": "MANUAL29",
                "name": "Manual Co",
                "event_type": "BUY",
                "trade_date": "2026-04-10",
                "quantity": "10",
                "price": "100",
                "amount": "1000",
            },
            headers=hdrs,
        )
        assert r.status_code == 200, r.text
        assert len(calls) == 1
        event_id = int(r.json()["event_id"])

        calls.clear()
        r = client.patch(f"/api/events/{event_id}", json={"fees": "5"}, headers=hdrs)
        assert r.status_code == 200, r.text
        assert len(calls) == 1

        calls.clear()
        r = client.post(f"/api/imports/{imp.import_file_id}/reverse", headers=hdrs)
        assert r.status_code == 200, r.text
        assert len(calls) == 1

def test_web_import_schedules_refresh_only_for_new_unpriced_holding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    sess = create_session(conn, scope="full")
    conn.close()
    app = create_app(cfg)
    client = TestClient(app, base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    hdrs = {"Origin": "https://localhost"}
    calls: list[Config] = []

    def fake_schedule(config):  # noqa: ANN001
        calls.append(config)
        return None

    monkeypatch.setattr(immediate, "schedule_price_refresh", fake_schedule)

    def commit_csv(body: bytes, name: str) -> None:
        prev = client.post("/api/imports/preview", files={"file": (name, body, "text/csv")}, headers=hdrs)
        data = prev.json()
        commit = client.post(
            "/api/imports/commit",
            json={
                "preview_token": data["preview_token"],
                "pan_confirmations": {u["account_key"]: "ABCDE1234F" for u in data["unconfirmed_accounts"]},
            },
            headers=hdrs,
        )
        assert commit.status_code == 200, commit.text

    with client:
        commit_csv(
            b"""symbol,isin,trade_date,exchange,trade_type,quantity,price,trade_id
TCS,INE467B01029,2026-10-05,NSE,buy,5,4100.00,Z29A
""",
            "existing.csv",
        )
        assert calls == []
        commit_csv(
            b"""symbol,isin,trade_date,exchange,trade_type,quantity,price,trade_id
NEWCO,INENEW00029,2026-10-05,NSE,buy,5,100.00,Z29B
""",
            "new.csv",
        )
        assert len(calls) == 1

def test_refresh_missing_prices_fetches_latest_and_history_and_records_network_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pin a weekday so the bhavcopy lookback always requests the date the mock answers.
    monkeypatch.setattr(clock, "now_utc", lambda: datetime(2026, 12, 18, 6, 0, tzinfo=UTC))
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        _seed_base(conn)
        acc = conn.execute("SELECT id FROM accounts LIMIT 1").fetchone()["id"]
        inst = conn.execute(
            "INSERT INTO instruments (kind, isin, ticker, exchange, name) "
            "VALUES ('equity', 'INEHELD00001', 'HELD', 'NSE', 'Held Stock')"
        ).lastrowid
        _event(conn, acc, inst, "h")

    today = today_ist()
    ymd = today.strftime("%Y%m%d")
    csv_text = (
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,ClsPric,PrvsClsgPric\n"
        f"{today.isoformat()},{today.isoformat()},CM,NSE,STK,1,INEHELD00001,HELD,EQ,101.00,99.00\n"
    )
    import io
    import zipfile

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

    assert immediate.instruments_needing_prices(conn) == [inst]
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        res = immediate.refresh_missing_prices(conn, cfg, http=http)
    assert res["errors"] == {}
    rows = conn.execute("SELECT source, price FROM prices WHERE instrument_id = ?", (inst,)).fetchall()
    assert {r["source"] for r in rows} >= {"nse_bhavcopy", "yahoo_historical"}
    assert immediate.instruments_needing_prices(conn) == []

    with write_tx(conn):
        conn.execute("DELETE FROM prices WHERE instrument_id = ?", (inst,))
    monkeypatch.setattr(immediate, "today_ist", lambda: today + timedelta(days=1))
    assert immediate.instruments_needing_prices(conn) == [inst]

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    with httpx.Client(transport=httpx.MockTransport(down)) as http:
        res2 = immediate.refresh_missing_prices(conn, cfg, http=http)
    assert res2["errors"]
    conn.close()

def test_cli_import_commits_then_fetches_prices_in_foreground(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from chavanni.cli.main import main as cli_entry

    cfg = _cfg(tmp_path)
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(cfg.data_dir))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(cfg.config_dir))
    csv = tmp_path / "cli.csv"
    csv.write_text(
        "symbol,isin,trade_date,exchange,trade_type,quantity,price,trade_id\n"
        "TCS,INE467B01029,2026-10-06,NSE,buy,1,4100.00,CLI29\n"
    )
    calls: list[str] = []

    def fake_refresh(conn, config, *, http=None):  # noqa: ANN001, ANN002
        calls.append(threading.current_thread().name)
        return {"instruments": [1], "results": {}, "errors": {}}

    monkeypatch.setattr(immediate, "refresh_missing_prices", fake_refresh)
    cli_entry(["import", str(csv), "--commit", "--pan", "ABCDE1234F"])
    out = capsys.readouterr().out
    assert calls
    assert "Committed import" in out and "Fetching prices" in out
    assert out.index("Committed import") < out.index("Fetching prices")

    csv2 = tmp_path / "cli2.csv"
    csv2.write_text(
        "symbol,isin,trade_date,exchange,trade_type,quantity,price,trade_id\n"
        "NEWCO,INENEW00029,2026-10-06,NSE,buy,1,100.00,CLI29B\n"
    )
    monkeypatch.setattr(
        immediate,
        "refresh_missing_prices",
        lambda conn, config, *, http=None: {
            "instruments": [2],
            "results": {},
            "errors": {"sync_bhavcopy": "ConnectError: offline" + chr(10) + "second line"},
        },
    )
    cli_entry(["import", str(csv2), "--commit", "--pan", "ABCDE1234F"])
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "Committed import" in combined
    assert "Fetching prices" in combined
    failure_lines = [ln for ln in captured.err.splitlines() if "Price fetch failed" in ln]
    assert len(failure_lines) == 1
    assert chr(10) not in failure_lines[0]

def test_refresh_scheduler_is_single_flight_and_reruns_once_for_new_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        _seed_base(conn)
        acc = conn.execute("SELECT id FROM accounts LIMIT 1").fetchone()["id"]
        inst = conn.execute(
            "INSERT INTO instruments (kind, isin, ticker, name) "
            "VALUES ('equity', 'INESCHED0001', 'SCHED', 'Scheduled')"
        ).lastrowid
        _event(conn, acc, inst, "sched")
    conn.close()
    calls: list[int] = []
    active = 0
    max_active = 0
    started = threading.Event()
    release = threading.Event()
    done_second = threading.Event()
    lock = threading.Lock()

    def fake_refresh(_conn, _config):  # noqa: ANN001
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            calls.append(len(calls))
            n = len(calls)
        try:
            if n == 1:
                started.set()
                release.wait(5)
            else:
                done_second.set()
        finally:
            with lock:
                active -= 1
        return {"instruments": [], "results": {}, "errors": {}}

    monkeypatch.setattr(immediate, "refresh_missing_prices", fake_refresh)
    first = immediate.schedule_price_refresh(cfg)
    assert first is not None
    assert started.wait(2)
    second = immediate.schedule_price_refresh(cfg)
    assert second is first
    release.set()
    first.join(timeout=5)
    assert not first.is_alive()
    assert done_second.is_set()
    assert len(calls) == 2
    assert max_active == 1