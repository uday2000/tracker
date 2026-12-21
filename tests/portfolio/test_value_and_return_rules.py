"""Returns, valuation and affected-value rules across web, API and tax views.

All PANs, accounts, instruments and statements here are made up.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.analytics.returns import returns_left_out, twr_and_series
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ledger.engine import latest_price, load_ledger, price_on, replay_lots
from chavanni.core.pans import pan_ids
from chavanni.core.settings import set_app_settings
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN_A = "QQQQQ1111Q"
PAN_B = "WWWWW1234W"
TODAY = date(2026, 12, 18)
FY = "2026-27"
ORIGIN = {"Origin": "https://localhost"}
ACCEPT = {"Accept": "application/json, text/event-stream"}

@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime.combine(TODAY, datetime.min.time(), tzinfo=UTC).replace(hour=6)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)

def _setup(tmp_path: Path) -> tuple[Config, sqlite3.Connection]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg, connect_rw(cfg.db_path)

def _client(cfg: Config, conn: sqlite3.Connection) -> TestClient:
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client
def _call_http(client: TestClient, token: str, tool: str, args: dict | None = None) -> Any:
    r = _rpc(client, token, "tools/call", {"name": tool, "arguments": args or {}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "error" not in body, body
    res = body["result"]
    payload = res.get("structuredContent")
    if isinstance(payload, dict) and "result" in payload:
        payload = payload["result"]
    if payload is None and res.get("content"):
        payload = json.loads(res["content"][0]["text"])
    return payload

def _pid(conn: sqlite3.Connection, pan: str = PAN_A) -> str:
    return pan_ids(conn)[pan]

def _pan(conn: sqlite3.Connection, pan: str, label: str = "Sample", primary: bool = False) -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, ?, ?, ?)",
            (pan, label, 1 if primary else 0, TODAY.isoformat()),
        )

def _account(
    conn: sqlite3.Connection,
    pan: str,
    external_id: str = "ACC-1",
    *,
    kind: str = "broker",
    institution: str = "Sample Broker",
) -> int:
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, holding_pattern, status, created_at) "
                "VALUES (?, ?, ?, ?, 'single', 'active', ?)",
                (kind, institution, external_id, pan, TODAY.isoformat()),
            ).lastrowid
        )

def _inst(
    conn: sqlite3.Connection,
    *,
    kind: str = "equity",
    isin: str = "INE000A01001",
    name: str = "Sample Share",
    ticker: str = "SMPL",
    amfi_code: str | None = None,
    category: str | None = None,
    sub_category: str | None = None,
) -> int:
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, amfi_code, ticker, name, category, sub_category, currency) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'INR')",
                (kind, isin, amfi_code, ticker, name, category, sub_category),
            ).lastrowid
        )

def _event(
    conn: sqlite3.Connection,
    acc: int,
    inst: int,
    event_type: str,
    trade_date: str,
    qty: str,
    price: str,
    amount: str,
    *,
    detail: dict[str, object] | None = None,
    source_kind: str = "manual",
    import_file_id: int | None = None,
) -> int:
    dedup = f"{event_type}:{inst}:{trade_date}:{qty}:{price}:{amount}:{len(detail or {})}"
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, currency, source_kind, import_file_id, dedup_key, occurrence_index, detail, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, '0', 'INR', ?, ?, ?, 0, ?, ?)",
                (
                    event_type,
                    acc,
                    inst,
                    trade_date,
                    qty,
                    price,
                    amount,
                    source_kind,
                    import_file_id,
                    dedup,
                    json.dumps(detail or {}),
                    f"{TODAY.isoformat()}T00:00:00+00:00",
                ),
            ).lastrowid
        )

def _price(
    conn: sqlite3.Connection,
    inst: int,
    on: str,
    px: str,
    *,
    source: str = "nse_bhavcopy",
    prev_close: str | None = None,
) -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT OR REPLACE INTO prices (instrument_id, as_of, source, price, prev_close, currency) VALUES (?, ?, ?, ?, ?, 'INR')",
            (inst, on, source, px, prev_close),
        )

def _ca(
    conn: sqlite3.Connection,
    inst: int,
    action_kind: str,
    ex_date: str,
    ratio_num: str,
    ratio_den: str,
    *,
    allotment_date: str | None = None,
    detail: dict[str, object] | None = None,
) -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, allotment_date, ratio_num, ratio_den, detail, source, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', ?)",
            (inst, action_kind, ex_date, allotment_date, ratio_num, ratio_den, json.dumps(detail or {}), TODAY.isoformat()),
        )

def _snapshot(
    conn: sqlite3.Connection,
    acc: int,
    inst: int,
    *,
    as_of: str,
    reported_units: str,
    reported_value: str | None,
    source_kind: str = "cdsl_dpc9",
    imported_at: str = "2026-12-17T10:00:00+00:00",
    coverage_end: str | None = None,
    sha: str | None = None,
) -> int:
    sha = sha or f"sha-{acc}-{inst}-{as_of}-{reported_units}"
    with write_tx(conn):
        cur = conn.execute(
            "INSERT INTO import_files (sha256, filename, parser_version, source_kind, imported_at, status) "
            "VALUES (?, ?, '1', ?, ?, 'committed')",
            (sha, f"{source_kind}.dat", source_kind, imported_at),
        )
        imp_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO import_file_coverage (import_file_id, account_id, coverage_start, coverage_end) VALUES (?, ?, ?, ?)",
            (imp_id, acc, as_of, coverage_end or as_of),
        )
        conn.execute(
            "INSERT INTO statement_snapshots (import_file_id, account_id, instrument_id, as_of, reported_units, reported_value, source_kind) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (imp_id, acc, inst, as_of, reported_units, reported_value, source_kind),
        )
    return imp_id

def _reason_codes(q: dict[str, Any]) -> set[str]:
    return {r["code"] for r in q["reasons"]}

def _reason(q: dict[str, Any], code: str) -> dict[str, Any]:
    return next(r for r in q["reasons"] if r["code"] == code)

# --------------------------------------------------------------------------------------
# 1. Price on a past date (TWR and wealth chart)
# --------------------------------------------------------------------------------------

def _twr_case_1(tmp_path: Path) -> tuple[Decimal | None, dict[str, Any]]:
    """P flat at 100; U sold 12 Jan at 100 (last price 10 Jan), bought back 1 Jun at 200, priced 200."""
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    p = _inst(conn, isin="INE000A01001", ticker="P", name="Flat P")
    u = _inst(conn, isin="INE000A01002", ticker="U", name="Round Trip U")
    _event(conn, acc, p, "BUY", "2026-01-01", "100", "100", "10000.00")
    _event(conn, acc, u, "BUY", "2026-01-01", "100", "100", "10000.00")
    _price(conn, p, "2026-01-10", "100")
    _price(conn, p, "2026-12-09", "100")
    _price(conn, u, "2026-01-10", "100")
    _event(conn, acc, u, "SELL", "2026-01-12", "100", "100", "10000.00")
    _event(conn, acc, u, "BUY", "2026-06-01", "100", "200", "20000.00")
    _price(conn, u, "2026-07-01", "200")
    _price(conn, u, "2026-12-09", "200")
    ledger = load_ledger(conn)
    res = twr_and_series(ledger, date(2026, 1, 1), date(2026, 12, 9), replay=replay_lots(ledger))
    conn.close()
    return res.twr_pct, {"points": [{"as_of": p.as_of.isoformat(), "value": str(p.portfolio_value)} for p in res.points]}

def test_twr_price_uses_newer_trade_price_and_is_zero(tmp_path: Path) -> None:
    pct, _ = _twr_case_1(tmp_path)
    assert pct == Decimal("0.0")

def test_twr_price_buy_at_new_trade_price_is_100_percent(tmp_path: Path) -> None:
    """100 units, last stored 100 on 5 Jan; buy 10 at 200 on 1 Jun; price 200 in December."""
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    inst = _inst(conn, isin="INE000A01001", ticker="X", name="Share X")
    _event(conn, acc, inst, "BUY", "2026-01-01", "100", "100", "10000.00")
    _price(conn, inst, "2026-01-05", "100")
    _event(conn, acc, inst, "BUY", "2026-06-01", "10", "200", "2000.00")
    _price(conn, inst, "2026-12-09", "200")
    ledger = load_ledger(conn)
    res = twr_and_series(ledger, date(2026, 1, 1), date(2026, 12, 9), replay=replay_lots(ledger))
    conn.close()
    assert res.twr_pct == Decimal("100.0")

def test_twr_split_price_is_adjusted_and_chart_has_no_jump(tmp_path: Path) -> None:
    """Last price 100 on 1 Mar; 1:10 split 1 Jun; buy 100 at 10 on 3 Aug; price 10 in December."""
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    inst = _inst(conn, isin="INE000A01001", ticker="SPL", name="Split Share")
    _event(conn, acc, inst, "BUY", "2026-01-01", "100", "100", "10000.00")
    _price(conn, inst, "2026-03-01", "100")
    _ca(conn, inst, "SPLIT", "2026-06-01", "10", "1")
    _event(conn, acc, inst, "BUY", "2026-08-03", "100", "10", "1000.00")
    _price(conn, inst, "2026-12-09", "10")
    ledger = load_ledger(conn)
    res = twr_and_series(ledger, date(2026, 1, 1), date(2026, 12, 9), replay=replay_lots(ledger))
    conn.close()
    assert res.twr_pct == Decimal("0.0")
    after_split = [p for p in res.points if date(2026, 6, 1) <= p.as_of < date(2026, 8, 3)]
    assert after_split, res.points
    assert all(p.portfolio_value <= Decimal("11000.00") for p in after_split), res.points
    assert all(p.portfolio_value >= Decimal("10000.00") for p in after_split), res.points

# --------------------------------------------------------------------------------------
# 2/3/5. States, reason mapping and figures
# --------------------------------------------------------------------------------------
def test_everything_sold_returns_state_comes_from_the_flows(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    inst = _inst(conn, isin="INE000A01001")
    _event(conn, acc, inst, "BUY", "2025-12-18", "10", "100", "1000.00")
    _event(conn, acc, inst, "SELL", "2026-12-18", "10", "120", "1200.00")
    with _client(cfg, conn) as client:
        ov = client.get(f"/api/overview?pan_id={_pid(conn)}&period=ALL").json()
        assert ov["xirr_pct"] == "20.0"
        assert ov["twr_pct"] == "20.0"
        assert ov["xirr_quality"]["state"] == "exact"
        assert ov["twr_quality"]["state"] == "exact"
        assert "No holdings yet" not in (ov["xirr_quality"]["note"] or "")
    conn.close()
def test_net_worth_figure_mapping_does_not_take_tax_or_cost_only_reasons(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    # Split share: holding_period_unverified only affects tax, not net worth/invested/gain/returns.
    split = _inst(conn, isin="INE000A01001", ticker="SPL", name="Split Share")
    _event(conn, acc, split, "BUY", "2020-01-10", "10", "100", "1000.00")
    _ca(conn, split, "SPLIT", "2026-06-01", "2", "1")
    _price(conn, split, "2026-12-17", "60")
    # Pre-2018 lot without FMV: only tax carries fmv_2018_missing.
    old = _inst(conn, isin="INE000A01002", ticker="OLD", name="Old Share")
    _event(conn, acc, old, "BUY", "2016-01-10", "10", "50", "500.00")
    _price(conn, old, "2026-12-17", "70")
    with _client(cfg, conn) as client:
        ov = client.get(f"/api/overview?pan_id={_pid(conn)}&period=ALL").json()
        for key in ("net_worth_quality", "invested_quality", "gain_quality", "xirr_quality", "twr_quality"):
            codes = _reason_codes(ov[key])
            assert "holding_period_unverified" not in codes, (key, ov[key])
            assert "fmv_2018_missing" not in codes, (key, ov[key])
            assert ov[key]["state"] == "exact", (key, ov[key])
        hs = {h["ticker"]: h for h in client.get(f"/api/holdings?pan_id={_pid(conn)}").json()}
        assert "holding_period_unverified" in _reason_codes(hs["SPL"]["quality"])
        assert "fmv_2018_missing" in _reason_codes(hs["OLD"]["quality"])
        lots = client.get(f"/api/lots?pan_id={_pid(conn)}").json()
        assert any("fmv_2018_missing" in _reason_codes(lot["quality"]) for lot in lots)
    conn.close()

def test_unknown_cost_affects_invested_gain_returns_not_net_worth(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    known = _inst(conn, isin="INE000A01001", ticker="KN", name="Known")
    unknown = _inst(conn, isin="INE000A01002", ticker="UK", name="Unknown")
    _event(conn, acc, known, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, known, "2026-12-17", "120")
    _price(conn, unknown, "2025-01-09", "50")
    _event(
        conn,
        acc,
        unknown,
        "BUY",
        "2025-01-10",
        "10",
        "50",
        "500.00",
        detail={"cost_known": False, "acquired_known": True},
    )
    _price(conn, unknown, "2026-12-17", "60")
    with _client(cfg, conn) as client:
        ov = client.get(f"/api/overview?pan_id={_pid(conn)}&period=ALL").json()
        assert "cost_unknown" not in _reason_codes(ov["net_worth_quality"])
        assert ov["net_worth_quality"]["state"] == "exact"
        assert "cost_unknown" in _reason_codes(ov["invested_quality"])
        assert ov["invested_quality"]["state"] == "incomplete"
        assert _reason(ov["invested_quality"], "cost_unknown")["value"] == "600.00"
        assert "cost_unknown" in _reason_codes(ov["gain_quality"])
        assert "cost_unknown" in _reason_codes(ov["xirr_quality"])
    conn.close()

def test_old_price_affects_net_worth_and_gain_and_returns_not_invested(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    inst = _inst(conn, isin="INE000A01001")
    _event(conn, acc, inst, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, inst, "2026-12-01", "120")  # 17 days old (nse limit 4)
    with _client(cfg, conn) as client:
        ov = client.get(f"/api/overview?pan_id={_pid(conn)}&period=ALL").json()
        assert ov["invested_quality"]["state"] == "exact"
        assert "price_stale" not in _reason_codes(ov["invested_quality"])
        for key in ("net_worth_quality", "gain_quality", "xirr_quality", "twr_quality"):
            assert "price_stale" in _reason_codes(ov[key]), (key, ov[key])
            assert ov[key]["state"] == "estimated", (key, ov[key])
        assert _reason(ov["net_worth_quality"], "price_stale")["value"] == "1200.00"
    conn.close()
def test_affected_values_are_scoped_per_person_and_units(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, "Person A", primary=True)
    _pan(conn, PAN_B, "Person B")
    acc_a = _account(conn, PAN_A, "A-1")
    acc_b = _account(conn, PAN_B, "B-1")
    u = _inst(conn, isin="INE000A01001", ticker="U", name="Share U")
    # A: 10 units with unknown cost and date; B: 10 fully known units; price 120.
    _event(
        conn,
        acc_a,
        u,
        "BUY",
        "2025-01-10",
        "10",
        "100",
        "1000.00",
        detail={"cost_known": False, "acquired_known": False},
    )
    _event(conn, acc_b, u, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, u, "2026-12-17", "120")
    with _client(cfg, conn) as client:
        ov = client.get("/api/overview?period=ALL").json()
        assert _reason(ov["invested_quality"], "cost_unknown")["value"] == "1200.00"
        assert _reason(ov["xirr_quality"], "cost_unknown")["value"] == "1200.00"
        assert "purchase_date_unknown" not in _reason_codes(ov["net_worth_quality"])
        # Person A's holding row: only that person's units count, not the whole instrument.
        h_a = client.get(f"/api/holdings?pan_id={_pid(conn, PAN_A)}").json()[0]
        assert _reason(h_a["quality"], "purchase_date_unknown")["value"] == "1200.00"
        assert _reason(h_a["quality"], "cost_unknown")["value"] == "1200.00"
    conn.close()

def test_units_mismatch_affected_value_is_the_difference_for_that_person(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, "Person A", primary=True)
    _pan(conn, PAN_B, "Person B")
    acc_a = _account(conn, PAN_A, "A-1")
    acc_b = _account(conn, PAN_B, "B-1")
    u = _inst(conn, isin="INE000A01001", ticker="U", name="Share U")
    _event(conn, acc_a, u, "BUY", "2025-01-10", "100", "100", "10000.00")
    _event(conn, acc_b, u, "BUY", "2025-01-10", "50", "100", "5000.00")
    _price(conn, u, "2026-12-17", "110")
    _snapshot(conn, acc_a, u, as_of="2026-12-17", reported_units="0", reported_value="0.00", sha="a-mismatch")
    _snapshot(conn, acc_b, u, as_of="2026-12-17", reported_units="50", reported_value="5500.00", sha="b-match")
    with _client(cfg, conn) as client:
        fam = client.get("/api/overview?period=ALL").json()
        assert fam["net_worth"] == "16500.00"
        assert _reason(fam["net_worth_quality"], "units_mismatch")["value"] == "11000.00"
        a = client.get(f"/api/overview?period=ALL&pan_id={_pid(conn, PAN_A)}").json()
        assert _reason(a["net_worth_quality"], "units_mismatch")["value"] == "11000.00"
        b = client.get(f"/api/overview?period=ALL&pan_id={_pid(conn, PAN_B)}").json()
        assert "units_mismatch" not in _reason_codes(b["net_worth_quality"])
        assert b["net_worth_quality"]["state"] == "exact"
    conn.close()
def test_sold_out_statement_holding_missing_from_ledger_counts_in_net_worth_mismatch(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    other = _inst(conn, isin="INE000A01001", ticker="HAVE", name="Hold")
    sold = _inst(conn, isin="INE000A01002", ticker="SOLD", name="Sold Out")
    _event(conn, acc, other, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, other, "2026-12-17", "120")
    _event(conn, acc, sold, "BUY", "2025-01-10", "50", "100", "5000.00")
    _event(conn, acc, sold, "SELL", "2026-01-10", "50", "120", "6000.00")
    _price(conn, sold, "2026-12-17", "120")
    _snapshot(
        conn,
        acc,
        sold,
        as_of="2026-12-17",
        reported_units="50",
        reported_value="6000.00",
        sha="sold-missing",
    )
    with _client(cfg, conn) as client:
        ov = client.get(f"/api/overview?pan_id={_pid(conn)}&period=ALL").json()
        assert _reason(ov["net_worth_quality"], "units_mismatch")["value"] == "6000.00"
        assert ov["net_worth_quality"]["state"] == "incomplete"
    conn.close()

# --------------------------------------------------------------------------------------
# 6. One source per rule
# --------------------------------------------------------------------------------------

def test_unpriced_market_sale_is_only_sale_price_unknown(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    inst = _inst(conn, isin="INE000A01001")
    _event(conn, acc, inst, "BUY", "2025-01-10", "10", "100", "1000.00")
    _event(
        conn,
        acc,
        inst,
        "TRANSFER_OUT",
        "2026-01-10",
        "5",
        "0",
        "0.00",
        detail={"cdsl_depository_txn": True, "description": "Market Sale"},
    )
    _price(conn, inst, "2026-12-17", "120")
    with _client(cfg, conn) as client:
        ov = client.get(f"/api/overview?pan_id={_pid(conn)}").json()
        h = client.get(f"/api/holdings?pan_id={_pid(conn)}").json()[0]
        ledger = load_ledger(conn)
        left = returns_left_out(ledger, replay_lots(ledger), pan=PAN_A)
        for q in (h["quality"], ov["xirr_quality"], ov["twr_quality"]):
            codes = _reason_codes(q)
            assert "sale_price_unknown" in codes, q
            assert "disposal_value_unknown" not in codes, q
        assert set(left.reasons[inst]) == {"sale_price_unknown"}
    conn.close()

# --------------------------------------------------------------------------------------
# 8. Statement dates and limited tokens
# --------------------------------------------------------------------------------------
def test_no_events_net_worth_says_no_holdings_without_warning(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    with _client(cfg, conn) as client:
        ov = client.get("/api/overview").json()
        q = ov["net_worth_quality"]
        assert q["state"] == "unknown"
        assert "No holdings yet" in (q["note"] or "")
        assert q["reasons"] == []
        assert "warning" not in (q["label"] or "").lower()
    conn.close()

def test_fix_links_only_where_the_app_can_fix_and_split_gets_no_2018_reason(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    noprice = _inst(conn, isin="INE000A01001", ticker="NOP", name="No Price")
    _event(conn, acc, noprice, "BUY", "2025-01-10", "10", "100", "1000.00")
    old = _inst(conn, isin="INE000A01002", ticker="OLD", name="Old Share")
    _event(conn, acc, old, "BUY", "2016-01-10", "10", "50", "500.00")
    _price(conn, old, "2026-12-17", "70")
    split = _inst(conn, isin="INE000A01003", ticker="SPL", name="Old Split")
    _event(conn, acc, split, "BUY", "2016-01-10", "10", "50", "500.00")
    _ca(conn, split, "SPLIT", "2025-06-01", "2", "1")
    _price(conn, split, "2026-12-17", "35")
    unknown = _inst(conn, isin="INE000A01004", ticker="UK", name="Unknown Cost")
    _event(
        conn,
        acc,
        unknown,
        "BUY",
        "2025-01-10",
        "10",
        "100",
        "1000.00",
        detail={"cost_known": False, "acquired_known": False},
    )
    _price(conn, unknown, "2026-12-17", "120")
    with _client(cfg, conn) as client:
        hs = {h["ticker"]: h for h in client.get(f"/api/holdings?pan_id={_pid(conn)}").json()}
        p_reason = _reason(hs["NOP"]["quality"], "price_missing")
        assert p_reason["link_path"] == "/inbox?tab=jobs"
        assert p_reason["link_label"]
        assert p_reason["note"]
        fmv = _reason(hs["OLD"]["quality"], "fmv_2018_missing")
        assert fmv["link_path"] == f"/holdings?instrument={old}&fmv=1"
        assert fmv["link_label"] == "Enter 31 Jan 2018 value"
        assert fmv["note"]
        assert "fmv_2018_missing" not in _reason_codes(hs["SPL"]["quality"])
        assert "holding_period_unverified" in _reason_codes(hs["SPL"]["quality"])
        cost = _reason(hs["UK"]["quality"], "cost_unknown")
        assert cost["link_path"] == "/holdings"
        assert cost["link_label"]
        # Tax row / tax total have the model's sentences for what to do.
        rows = client.get(f"/api/gains?fy={FY}&pan_id={_pid(conn)}").json()
        assert rows["gains_quality"]["state"] == "exact"
        assert rows["tax_quality"]["state"] == "exact"
    conn.close()
def test_twr_unknown_cost_arrival_with_a_price_on_the_day_is_counted_at_value(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    p = _inst(conn, isin="INE000A01001", ticker="P", name="Priced P")
    h = _inst(conn, isin="INE000A01002", ticker="H", name="Valued Arrival")
    _event(conn, acc, p, "BUY", "2025-12-18", "10", "100", "1000.00")
    _price(conn, p, "2026-12-17", "110")
    _price(conn, h, "2026-05-20", "50")
    _event(
        conn,
        acc,
        h,
        "TRANSFER_IN",
        "2026-06-01",
        "10",
        "0",
        "0.00",
        detail={"cost_known": False, "acquired_known": True},
    )
    _price(conn, h, "2026-12-17", "60")
    ledger = load_ledger(conn)
    left = returns_left_out(ledger, replay_lots(ledger), pan=PAN_A)
    assert h not in left.twr_reasons
    with _client(cfg, conn) as client:
        ov = client.get(f"/api/overview?pan_id={_pid(conn)}&period=ALL").json()
        assert "cost_unknown" not in _reason_codes(ov["twr_quality"])
        assert "cost_unknown" in _reason_codes(ov["xirr_quality"])
    conn.close()

# --------------------------------------------------------------------------------------
# Random invariant test (decision 12)
# --------------------------------------------------------------------------------------

def _assert_quality_within(q: dict[str, Any], total: Any, label: str) -> None:
    if total is None:
        return
    cap = abs(Decimal(str(total)))
    for r in q["reasons"]:
        if r["value"] is not None:
            assert Decimal(r["value"]) <= cap + Decimal("0.01"), (label, total, r)
def test_a_dividend_or_a_typed_cost_is_never_a_share_price(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    inst = _inst(conn)
    _event(conn, acc, inst, "BUY", "2025-12-18", "100", "100", "10000")
    _price(conn, inst, "2026-12-17", "150")
    _event(conn, acc, inst, "DIVIDEND", "2026-12-18", "100", "5", "500")
    ov, _ = _overview(cfg, conn)
    assert (ov["net_worth"], ov["twr_pct"]) == ("15000.00", "55.0")
    ledger = load_ledger(conn, as_of=TODAY)
    point = price_on(ledger, inst, TODAY)
    assert point is not None and (point.price, point.source) == (Decimal("150"), "nse_bhavcopy")
    # The cost in an opening balance or a transfer is what the user paid, not a price of that day.
    for n, kind in enumerate(("OPENING_LOT", "TRANSFER_IN")):
        other = _inst(conn, isin=f"INE000B0100{n}", name=f"Other {n}", ticker=f"OTH{n}")
        _event(conn, acc, other, kind, "2026-06-01", "10", "7", "70", detail={"cost_known": True})
        assert price_on(load_ledger(conn, as_of=TODAY), other, TODAY) is None
    conn.close()

@pytest.mark.parametrize(
    ("kind", "num", "den", "price_now"), [("SPLIT", "10", "1", "10"), ("BONUS", "1", "1", "50")]
)
def test_a_fund_split_is_not_a_day_change(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A, kind="mf_folio", institution="Sample Mutual Fund")
    inst = _inst(conn, kind="mutual_fund", isin="INF000A01001", name="Sample Equity Fund")
    _event(conn, acc, inst, "BUY", "2026-01-05", "100", "100", "10000")
    _price(conn, inst, "2026-12-16", "100", source="amfi_nav")
    _price(conn, inst, "2026-12-17", "11", source="amfi_nav")
    _ca(conn, inst, "SPLIT", "2026-12-17", "10", "1")
    ov, _ = _overview(cfg, conn)
    assert (Decimal(ov["net_worth"]), Decimal(ov["day_change"])) == (Decimal("11000"), Decimal("1000"))
    conn.close()
def test_a_guessed_class_does_not_say_that_sales_are_left_out(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A, kind="mf_folio", institution="Sample Mutual Fund")
    inst = _inst(conn, kind="mutual_fund", isin="INF000A01001", name="Sample Opportunities Fund")
    _event(conn, acc, inst, "BUY", "2025-01-05", "100", "100", "10000")
    _event(conn, acc, inst, "SELL", "2026-06-05", "100", "110", "11000")
    with _client(cfg, conn) as client:
        tax = client.get(f"/api/gains?fy={FY}&pan_id={_pid(conn)}").json()["tax_quality"]
    assert (tax["state"], [r["code"] for r in tax["reasons"]]) == ("estimated", ["classification_guessed"])
    assert tax["note"]
    conn.close()