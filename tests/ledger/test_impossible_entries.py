"""Issue #15: reject impossible entries and show sales with no matching purchase.

All PANs, names, accounts and statements here are made up.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.analytics.returns import portfolio_totals
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.parsers.chavanni_csv import parse_chavanni_csv
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.ledger.engine import compute_holdings, load_ledger
from chavanni.core.pans import pan_ids
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "QQQQQ1111Q"  # allow-listed made-up sample PAN
FY = "2026-27"
TODAY = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)  # 11:30 IST
ORIGIN = {"Origin": "https://localhost"}
HEADER = "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"

@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "now_utc", lambda: TODAY)

@pytest.fixture
def env(tmp_path: Path):
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    with client:
        yield cfg, conn, client
    conn.close()

def _manual(client: TestClient, **overrides: object):
    body: dict[str, object] = {
        "pan": PAN,
        "account_institution": "Manual",
        "account_external_id": "MANUAL-1",
        "kind": "equity",
        "isin": "INE009A01021",
        "ticker": "INFY",
        "name": "Infosys Ltd",
        "event_type": "BUY",
        "trade_date": "2026-01-10",
        "quantity": "10",
        "price": "100",
        "amount": "1000.00",
        "fees": "0",
    }
    body.update(overrides)
    return client.post("/api/manual-events", json=body, headers=ORIGIN)

def _add_manual(client: TestClient, **overrides: object) -> int:
    r = _manual(client, **overrides)
    assert r.status_code == 200, r.text
    return int(r.json()["event_id"])

def _csv(*rows: str) -> bytes:
    return (HEADER + "".join(rows)).encode()

def _import_csv(cfg: Config, conn: sqlite3.Connection, raw: bytes, name: str = "entries.csv"):
    prev = preview_import(conn, raw, name)
    return commit_import(
        conn,
        cfg,
        prev,
        raw,
        pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
    )

def _pid(conn: sqlite3.Connection) -> str:
    return pan_ids(conn)[PAN]

def _event_rows(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM ledger_events").fetchone()[0])
@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"trade_date": "2026-12-11"}, "after today"),
        ({"trade_date": "10-01-2026"}, "YYYY-MM-DD"),
        ({"quantity": "0"}, "greater than zero"),
        ({"quantity": "-5"}, "negative"),
        ({"quantity": "1e2"}, "plain decimal"),
        ({"quantity": "1_000"}, "underscores"),
        ({"quantity": "१२३"}, "ASCII"),
        ({"price": "1,000"}, "without commas"),
        ({"amount": "NaN"}, "finite"),
        ({"quantity": "10", "price": "100", "amount": "900"}, "match quantity"),
        ({"event_type": "OPENING_LOT", "quantity": "0"}, "greater than zero"),
    ],
)
def test_manual_add_rejects_impossible_entries(env, overrides: dict[str, object], needle: str) -> None:
    _cfg, conn, client = env
    before = _event_rows(conn)
    r = _manual(client, **overrides)
    assert r.status_code == 400, (overrides, r.status_code, r.text)
    assert needle.lower() in r.json()["detail"].lower(), (overrides, r.json()["detail"])
    assert _event_rows(conn) == before

def test_manual_add_requires_after_today_ist_and_qty_where_needed(env) -> None:
    _cfg, conn, client = env
    # DIVIDEND is an amount-only event: zero quantity is fine.
    r = _manual(
        client,
        event_type="DIVIDEND",
        quantity="0",
        price="0",
        amount="500.00",
        trade_date="2026-12-10",
    )
    assert r.status_code == 200, r.text
    # OPENING_LOT is unit-based: zero is refused with a message telling what to fix.
    r = _manual(client, event_type="OPENING_LOT", quantity="0.00")
    assert r.status_code == 400, r.text
    assert "greater than zero" in r.json()["detail"]
    assert _event_rows(conn) == 1  # only the accepted dividend event

def test_event_edit_rejects_zero_quantity_where_a_quantity_is_needed(env) -> None:
    _cfg, _conn, client = env
    opening = _add_manual(client, event_type="OPENING_LOT", quantity="10", price="100", amount="1000")
    r = client.patch(f"/api/events/{opening}", json={"quantity": "0"}, headers=ORIGIN)
    assert r.status_code == 400, r.text
    assert "greater than zero" in r.json()["detail"]

    dividend = _add_manual(
        client,
        event_type="DIVIDEND",
        quantity="0",
        price="0",
        amount="250.00",
        trade_date="2026-02-01",
    )
    r = client.patch(f"/api/events/{dividend}", json={"amount": "300.00"}, headers=ORIGIN)
    assert r.status_code == 200, r.text

# --------------------------------------------------------------------------------------
# Done when: CSV rejections at preview name the row and what to fix
# --------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("row", "needle"),
    [
        ("A1,QQQQQ1111Q,equity,INE009A01021,INFY,Infosys,BUY,2026-12-11,1,100,100,0\n", "after today"),
        ("A1,QQQQQ1111Q,equity,INE009A01021,INFY,Infosys,BUY,2026-06-01,0,100,0,0\n", "greater than zero"),
        ("A1,QQQQQ1111Q,equity,INE009A01021,INFY,Infosys,BUY,2026-06-01,1e2,100,10000,0\n", "plain decimal"),
        ('A1,QQQQQ1111Q,equity,INE009A01021,INFY,Infosys,BUY,2026-06-01,"1,000",100,100000,0\n', "without commas"),
        ("A1,QQQQQ1111Q,equity,INE009A01021,INFY,Infosys,BUY,2026-06-01,10,100,900,0\n", "match quantity"),
    ],
)
def test_chavanni_csv_rejects_bad_row_at_preview(
    env, row: str, needle: str, tmp_path: Path
) -> None:
    cfg, conn, client = env
    raw = _csv(
        "A1,QQQQQ1111Q,equity,INE009A01021,INFY,Infosys,BUY,2026-06-01,10,100,1000,0\n",
        row,
    )
    with pytest.raises(IngestionError) as exc:
        parse_chavanni_csv(raw)
    msg = str(exc.value)
    assert "line 3" in msg.lower(), msg
    assert needle in msg.lower(), msg

    r = client.post(
        "/api/imports/preview",
        files={"file": ("bad.csv", raw, "text/csv")},
        headers=ORIGIN,
    )
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "line 3" in detail.lower() and needle in detail.lower(), detail
    # Preview left nothing behind.
    assert _event_rows(conn) == 0
    assert conn.execute("SELECT count(*) FROM import_files").fetchone()[0] == 0

def test_chavanni_csv_accepts_valid_rows_at_the_tolerance(env) -> None:
    cfg, conn, _client = env
    raw = _csv(
        # quantity x price = 1000.04, within 1000 x 0.00005 + 1.00004 x 0.0005 + 0.01.
        "A1,QQQQQ1111Q,equity,INE009A01021,INFY,Infosys,BUY,2026-06-01,1000.0000,1.00004,1000.04,0\n"
    )
    res = _import_csv(cfg, conn, raw)
    assert res.inserted_events == 1

# --------------------------------------------------------------------------------------
# Done when: refused and confirmed oversell, and back-dated entries making a later sale short
# --------------------------------------------------------------------------------------

def _shortfalls(r) -> list[dict[str, object]]:
    body = r.json()
    detail = body["detail"]
    assert isinstance(detail, dict), body
    assert detail["message"]
    return detail["shortfalls"]

def test_manual_oversell_refused_then_confirmed_and_stored_as_entered(env) -> None:
    _cfg, conn, client = env
    r = _manual(client, event_type="SELL", quantity="5", price="120", amount="600")
    assert r.status_code == 409, r.text
    (short,) = _shortfalls(r)
    assert short["instrument_name"] == "Infosys Ltd"
    assert short["account_label"] == "Manual · MANUAL-1"
    assert short["trade_date"] == "2026-01-10"
    assert Decimal(str(short["units_short"])) == Decimal("5")
    assert "confirm" in r.json()["detail"]["message"].lower()
    assert _event_rows(conn) == 0

    r = _manual(
        client,
        event_type="SELL",
        quantity="5",
        price="120",
        amount="600",
        confirm_shortfall=True,
    )
    assert r.status_code == 200, r.text
    ev = conn.execute("SELECT quantity, event_type FROM ledger_events WHERE id = ?", (r.json()["event_id"],)).fetchone()
    assert ev["quantity"] == "5" and ev["event_type"] == "SELL"

    # A later purchase does not hide the confirmed shortfall: the tax year is still incomplete.
    g = client.get(f"/api/gains?fy=2025-26&pan_id={_pid(conn)}").json()
    assert g["totals_complete"] is False
    assert g["excluded_sales_count"] == 1
    assert g["incomplete_rows"][0]["status"] == "needs_earlier_purchase"

def test_manual_sell_within_holding_needs_no_confirmation(env) -> None:
    _cfg, _conn, client = env
    _add_manual(client, event_type="BUY", quantity="10", price="100", amount="1000")
    r = _manual(client, event_type="SELL", quantity="10", price="120", amount="1200")
    assert r.status_code == 200, r.text

def test_edit_sell_quantity_over_holding_needs_confirmation(env) -> None:
    _cfg, conn, client = env
    _add_manual(client, event_type="BUY", quantity="10", price="100", amount="1000")
    sell = _add_manual(
        client, event_type="SELL", quantity="8", price="120", amount="960", trade_date="2026-03-01"
    )
    before = _event_rows(conn)
    r = client.patch(f"/api/events/{sell}", json={"quantity": "15"}, headers=ORIGIN)
    assert r.status_code == 409, r.text
    (short,) = _shortfalls(r)
    assert short["trade_date"] == "2026-03-01"
    assert Decimal(str(short["units_short"])) == Decimal("5")
    assert _event_rows(conn) == before

    r = client.patch(
        f"/api/events/{sell}",
        json={"quantity": "15", "confirm_shortfall": True},
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    assert Decimal(r.json()["quantity"]) == Decimal("15")
    assert _event_rows(conn) == before + 2

def test_backdated_buy_edit_making_later_sale_short_is_refused_then_confirmed(env) -> None:
    _cfg, conn, client = env
    buy = _add_manual(client, event_type="BUY", quantity="10", price="100", amount="1000", trade_date="2026-01-10")
    _add_manual(client, event_type="SELL", quantity="10", price="120", amount="1200", trade_date="2026-03-10")
    before = _event_rows(conn)

    # Move the buy after the sale: the existing sale is now short by 10 units.
    r = client.patch(f"/api/events/{buy}", json={"trade_date": "2026-04-10"}, headers=ORIGIN)
    assert r.status_code == 409, r.text
    (short,) = _shortfalls(r)
    assert short["trade_date"] == "2026-03-10"
    assert Decimal(str(short["units_short"])) == Decimal("10")
    assert _event_rows(conn) == before
    assert conn.execute("SELECT trade_date FROM ledger_events WHERE id = ?", (buy,)).fetchone()[0] == "2026-01-10"

    r = client.patch(
        f"/api/events/{buy}",
        json={"trade_date": "2026-04-10", "confirm_shortfall": True},
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    assert _event_rows(conn) == before + 2
    g = client.get(f"/api/gains?fy=2025-26&pan_id={_pid(conn)}").json()
    assert g["totals_complete"] is False
    assert any(r["status"] == "needs_earlier_purchase" for r in g["incomplete_rows"])

def test_backdated_sell_insert_making_later_sale_short_is_refused_then_confirmed(env) -> None:
    _cfg, conn, client = env
    _add_manual(client, event_type="BUY", quantity="10", price="100", amount="1000", trade_date="2026-01-10")
    _add_manual(client, event_type="SELL", quantity="10", price="120", amount="1200", trade_date="2026-03-10")
    before = _event_rows(conn)

    r = _manual(
        client,
        event_type="SELL",
        quantity="5",
        price="110",
        amount="550",
        trade_date="2026-02-10",
    )
    assert r.status_code == 409, r.text
    (short,) = _shortfalls(r)
    assert short["trade_date"] == "2026-03-10"
    assert Decimal(str(short["units_short"])) == Decimal("5")
    assert _event_rows(conn) == before

    r = _manual(
        client,
        event_type="SELL",
        quantity="5",
        price="110",
        amount="550",
        trade_date="2026-02-10",
        confirm_shortfall=True,
    )
    assert r.status_code == 200, r.text
    assert _event_rows(conn) == before + 1
def test_unmatched_non_taxable_transfer_does_not_mark_tax_incomplete(env) -> None:
    cfg, conn, client = env
    raw = _csv(
        "CDSL-1,QQQQQ1111Q,equity,INE009A01021,INFY,Infosys Ltd,TRANSFER_OUT,2026-06-10,5,0,0,0\n"
    )
    _import_csv(cfg, conn, raw)
    g = client.get(f"/api/gains?fy={FY}&pan_id={_pid(conn)}").json()
    assert g["totals_complete"] is True
    assert g["excluded_sales_count"] == 0
    assert g["incomplete_rows"] == []
    assert g["ltcg_112a_headroom"] is not None
def _instrument_id(conn: sqlite3.Connection, isin: str = "INE009A01021") -> int:
    return int(conn.execute("SELECT id FROM instruments WHERE isin = ?", (isin,)).fetchone()["id"])
@pytest.mark.parametrize(
    "ev_type",
    [
        "REDEMPTION",
        "SWITCH_IN",
        "SWITCH_OUT",
        "DIVIDEND_REINVEST",
        "SGB_ISSUE",
        "RSU_VEST",
        "OPENING_LOT",
        "TRANSFER_IN",
    ],
)
def test_priced_non_buy_sell_events_reject_mismatched_amount(env, ev_type: str) -> None:
    _cfg, conn, client = env
    before = _event_rows(conn)
    r = _manual(client, event_type=ev_type, quantity="10", price="100", amount="50000")
    assert r.status_code == 400, (ev_type, r.status_code, r.text)
    detail = r.json()["detail"]
    assert "quantity" in detail.lower() and "price" in detail.lower(), detail
    assert "2%" in detail, detail
    assert _event_rows(conn) == before

def test_priced_non_buy_sell_event_accepts_stamp_duty_and_exit_load_difference(env) -> None:
    _cfg, _conn, client = env
    # 0.5% exit load folded into the amount passes the looser 2% tolerance.
    r = _manual(
        client,
        event_type="REDEMPTION",
        quantity="10",
        price="100",
        amount="1005",
        confirm_shortfall=True,
    )
    assert r.status_code == 200, r.text

def test_chavanni_csv_rejects_mismatched_priced_non_buy_sell_row(env) -> None:
    cfg, conn, client = env
    bad = _csv(
        "A1,QQQQQ1111Q,mutual_fund,INF999Z01AB9,FUND,Example Fund,REDEMPTION,2026-06-01,10,100,50000,0\n"
    )
    with pytest.raises(IngestionError) as exc:
        parse_chavanni_csv(bad)
    msg = str(exc.value)
    assert "line 2" in msg.lower() and "2%" in msg and "quantity" in msg.lower(), msg
    r = client.post(
        "/api/imports/preview",
        files={"file": ("bad.csv", bad, "text/csv")},
        headers=ORIGIN,
    )
    assert r.status_code == 400, r.text
    assert "line 2" in r.json()["detail"].lower() and "2%" in r.json()["detail"]
    assert _event_rows(conn) == 0

    good = _csv(
        "A1,QQQQQ1111Q,mutual_fund,INF999Z01AB9,FUND,Example Fund,REDEMPTION,2026-06-01,10,100,1005,0\n"
    )
    parsed = parse_chavanni_csv(good)
    assert len(parsed.events) == 1

def test_patch_priced_other_event_checks_mismatch_only_when_numbers_sent(env) -> None:
    _cfg, conn, client = env
    buy = _manual(client, event_type="BUY", quantity="10", price="100", amount="1000")
    assert buy.status_code == 200
    inst_id = int(buy.json()["instrument_id"])
    acc_id = int(buy.json()["account_id"])
    cur = conn.execute(
        """
        INSERT INTO ledger_events (
            event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees,
            currency, source_kind, dedup_key, occurrence_index, detail, created_at
        ) VALUES ('REDEMPTION', ?, ?, '2026-02-01', '10', '100', '50000', '0', 'INR',
                  'chavanni_csv', 'legacy-mismatch-1', 0, '{}', '2026-02-01T00:00:00+00:00')
        """,
        (acc_id, inst_id),
    )
    conn.commit()
    ev_id = int(cur.lastrowid)

    # Date-only edit of a stored imported row is not refused.
    r = client.patch(f"/api/events/{ev_id}", json={"trade_date": "2026-02-02"}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    new_id = int(r.json()["id"])

    # Re-sending values numerically equal to the stored ones is still a no-op.
    r = client.patch(
        f"/api/events/{new_id}",
        json={"quantity": "10", "price": "100", "amount": "50000"},
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    assert r.json()["id"] == new_id

    # A price-only change on a priced cash-value event derives amount = quantity x price.
    r = client.patch(f"/api/events/{new_id}", json={"price": "200"}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    assert Decimal(r.json()["amount"]) == Decimal("2000")
    derived_id = int(r.json()["id"])
    # Sending a changed price and amount that disagree re-checks the mismatch.
    r = client.patch(
        f"/api/events/{derived_id}",
        json={"price": "1000", "amount": "50000"},
        headers=ORIGIN,
    )
    assert r.status_code == 400, r.text
    assert "2%" in r.json()["detail"]

@pytest.mark.parametrize(
    "row",
    [
        "A1,QQQQQ1111Q,equity,INE009A01021,INFY,Infosys,BUY,2026-06-01,,100,1000,0\n",
        "A1,QQQQQ1111Q,equity,INE009A01021,INFY,Infosys,BUY,2026-06-01,,100,,0\n",
        "A1,QQQQQ1111Q,equity,INE009A01021,INFY,Infosys,BUY,2026-06-01,,,1000,0\n",
    ],
)
def test_chavanni_csv_refuses_blank_quantity_on_unit_events(env, row: str) -> None:
    _cfg, conn, client = env
    raw = _csv(row)
    with pytest.raises(IngestionError) as exc:
        parse_chavanni_csv(raw)
    msg = str(exc.value)
    assert "line 2" in msg.lower(), msg
    assert "quantity" in msg.lower() and "fill" in msg.lower(), msg
    r = client.post(
        "/api/imports/preview",
        files={"file": ("bad.csv", raw, "text/csv")},
        headers=ORIGIN,
    )
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "line 2" in detail.lower() and "quantity" in detail.lower(), detail
    assert _event_rows(conn) == 0

def test_chavanni_csv_refuses_derived_zero_amount(env) -> None:
    _cfg, conn, client = env
    raw = _csv(
        "A1,QQQQQ1111Q,equity,INE009A01021,INFY,Infosys,BUY,2026-06-01,0.0001,0.01,,0\n"
    )
    with pytest.raises(IngestionError) as exc:
        parse_chavanni_csv(raw)
    msg = str(exc.value)
    assert "line 2" in msg.lower() and "round to zero" in msg.lower(), msg
    r = client.post(
        "/api/imports/preview",
        files={"file": ("bad.csv", raw, "text/csv")},
        headers=ORIGIN,
    )
    assert r.status_code == 400, r.text
    assert "round to zero" in r.json()["detail"].lower()
    assert _event_rows(conn) == 0

def test_confirm_shortfall_requires_json_boolean(env) -> None:
    _cfg, conn, client = env
    sell = {
        "event_type": "SELL",
        "quantity": "5",
        "price": "120",
        "amount": "600",
    }
    for bad in ("true", "1", "yes", 1):
        r = _manual(client, **sell, confirm_shortfall=bad)
        assert r.status_code == 422, (bad, r.status_code, r.text)
        assert _event_rows(conn) == 0

    r = _manual(client, **sell)
    assert r.status_code == 409, r.text
    assert _event_rows(conn) == 0
    r = _manual(client, **sell, confirm_shortfall=True)
    assert r.status_code == 200, r.text

    buy = _add_manual(
        client, event_type="BUY", quantity="10", price="100", amount="1000", trade_date="2026-02-01"
    )
    sold = _add_manual(
        client,
        event_type="SELL",
        quantity="8",
        price="120",
        amount="960",
        trade_date="2026-03-01",
    )
    before = _event_rows(conn)
    r = client.patch(
        f"/api/events/{sold}",
        json={"quantity": "15", "confirm_shortfall": "true"},
        headers=ORIGIN,
    )
    assert r.status_code == 422, r.text
    assert _event_rows(conn) == before
    r = client.patch(f"/api/events/{sold}", json={"quantity": "15"}, headers=ORIGIN)
    assert r.status_code == 409, r.text
    assert _event_rows(conn) == before
    # Put the buy before the sale after all (the sell above was 2026-03-01 and buy 2026-02-01).
    assert buy != sold
    r = client.patch(
        f"/api/events/{sold}",
        json={"quantity": "15", "confirm_shortfall": True},
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text

def test_manual_add_stores_plain_decimal_text(env) -> None:
    _cfg, conn, client = env
    r = _manual(
        client,
        event_type="BUY",
        quantity="1",
        price="0.00000001",
        amount="0.00000001",
        fees="0.00000001",
    )
    assert r.status_code == 200, r.text
    row = conn.execute(
        "SELECT quantity, price, amount, fees FROM ledger_events WHERE id = ?",
        (r.json()["event_id"],),
    ).fetchone()
    assert row["quantity"] == "1"
    assert row["price"] == "0.00000001"
    assert row["amount"] == "0.00000001"
    assert row["fees"] == "0.00000001"

    r = _manual(
        client,
        event_type="BUY",
        quantity="0.00000001",
        price="100000000",
        amount="1.00",
        trade_date="2026-01-11",
    )
    assert r.status_code == 200, r.text
    row2 = conn.execute(
        "SELECT quantity, price, amount, fees FROM ledger_events WHERE id = ?",
        (r.json()["event_id"],),
    ).fetchone()
    assert row2["quantity"] == "0.00000001"
    for k in ("quantity", "price", "amount", "fees"):
        assert "e" not in str(row2[k]).lower(), (k, row2[k])
@pytest.mark.parametrize("ev_type", PRICED_CASH_VALUE_TYPES)
def test_manual_add_refuses_priced_cash_value_event_with_zero_amount(env, ev_type: str) -> None:
    _cfg, conn, client = env
    before = _event_rows(conn)
    r = _manual(client, event_type=ev_type, quantity="10", price="100", amount="0")
    assert r.status_code == 400, (ev_type, r.status_code, r.text)
    assert "Enter the amount, or leave the price empty" in r.json()["detail"]
    assert _event_rows(conn) == before

@pytest.mark.parametrize("ev_type", PRICED_CASH_VALUE_TYPES)
def test_chavanni_csv_refuses_priced_cash_value_event_with_zero_amount(env, ev_type: str) -> None:
    _cfg, _conn, _client = env
    raw = _csv(
        f"A1,QQQQQ1111Q,equity,INE009A01021,INFY,Infosys,{ev_type},2026-06-01,10,100,0,0\n"
    )
    with pytest.raises(IngestionError) as exc:
        parse_chavanni_csv(raw)
    msg = str(exc.value)
    assert "line 2" in msg.lower(), msg
    assert "Enter the amount, or leave the price empty" in msg

def test_manual_add_allows_zero_amount_for_opening_and_transfers(env) -> None:
    _cfg, conn, client = env
    r = _manual(client, event_type="OPENING_LOT", quantity="10", price="100", amount="0")
    assert r.status_code == 200, r.text
    r = _manual(
        client,
        event_type="TRANSFER_IN",
        quantity="5",
        price="100",
        amount="0",
        trade_date="2026-01-11",
    )
    assert r.status_code == 200, r.text
    r = _manual(
        client,
        event_type="TRANSFER_OUT",
        quantity="2",
        price="100",
        amount="0",
        trade_date="2026-01-12",
    )
    assert r.status_code == 200, r.text
    assert _event_rows(conn) == 3

def test_patch_refuses_zero_amount_on_priced_cash_value_event_fields(env) -> None:
    _cfg, conn, client = env
    _add_manual(client, event_type="OPENING_LOT", quantity="20", price="100", amount="2000")
    inst_id = _instrument_id(conn)
    acc_id = int(
        conn.execute(
            "SELECT account_id FROM ledger_events WHERE instrument_id = ? LIMIT 1", (inst_id,)
        ).fetchone()["account_id"]
    )
    with write_tx(conn):
        ev_id = int(
            conn.execute(
                """
                INSERT INTO ledger_events (
                    event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees,
                    currency, source_kind, dedup_key, occurrence_index, detail, created_at
                ) VALUES ('REDEMPTION', ?, ?, '2026-02-01', '10', '100', '0', '0', 'INR',
                          'chavanni_csv', 'zero-amount-redemption', 0, '{}', '2026-02-01T00:00:00+00:00')
                """,
                (acc_id, inst_id),
            ).lastrowid
        )
    before = _event_rows(conn)
    # Re-sending the stored values is a no-op, even on a stored row with amount=0.
    for body in (
        {},
        {"quantity": "10"},
        {"price": "100"},
        {"amount": "0"},
        {"event_type": "REDEMPTION"},
    ):
        r = client.patch(f"/api/events/{ev_id}", json=body, headers=ORIGIN)
        assert r.status_code == 200, (body, r.status_code, r.text)
        assert r.json()["id"] == ev_id
        assert _event_rows(conn) == before
    # A changed quantity on the zero-amount row still refuses the positive price.
    r = client.patch(f"/api/events/{ev_id}", json={"quantity": "11"}, headers=ORIGIN)
    assert r.status_code == 400, r.text
    assert "Enter the amount, or leave the price empty" in r.json()["detail"]
    assert _event_rows(conn) == before
    # Date/fees-only edits do not send quantity, price, amount or event_type.
    r = client.patch(f"/api/events/{ev_id}", json={"trade_date": "2026-02-02"}, headers=ORIGIN)
    assert r.status_code == 200, r.text

def test_patch_changing_event_type_to_priced_non_buy_sell_runs_2pct_check(env) -> None:
    _cfg, conn, client = env
    _add_manual(client, event_type="OPENING_LOT", quantity="20", price="100", amount="2000")
    inst_id = _instrument_id(conn)
    acc_id = int(
        conn.execute(
            "SELECT account_id FROM ledger_events WHERE instrument_id = ? LIMIT 1", (inst_id,)
        ).fetchone()["account_id"]
    )
    with write_tx(conn):
        ev_id = int(
            conn.execute(
                """
                INSERT INTO ledger_events (
                    event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees,
                    currency, source_kind, dedup_key, occurrence_index, detail, created_at
                ) VALUES ('TRANSFER_IN', ?, ?, '2025-01-10', '10', '100', '50000', '0', 'INR',
                          'manual', 'mismatched-transfer-in', 0, '{}', '2025-01-10T00:00:00+00:00')
                """,
                (acc_id, inst_id),
            ).lastrowid
        )
    before = _event_rows(conn)
    r = client.patch(f"/api/events/{ev_id}", json={"event_type": "REDEMPTION"}, headers=ORIGIN)
    assert r.status_code == 400, r.text
    assert "2%" in r.json()["detail"]
    assert _event_rows(conn) == before
    r = client.patch(
        f"/api/events/{ev_id}",
        json={"event_type": "REDEMPTION", "amount": "1000", "confirm_shortfall": True},
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    assert r.json()["event_type"] == "REDEMPTION" and Decimal(r.json()["amount"]) == Decimal("1000")
@pytest.mark.parametrize("ev_type", PRICED_CASH_VALUE_TYPES)
def test_price_only_patch_on_priced_cash_value_event_derives_amount(env, ev_type: str) -> None:
    _cfg, _conn, client = env
    _add_manual(client, event_type="BUY", quantity="10", price="100", amount="1000")
    ev_id = _add_manual(
        client,
        event_type=ev_type,
        quantity="10",
        price="100",
        amount="1000",
        trade_date="2026-01-11",
        confirm_shortfall=True,
    )
    r = client.patch(f"/api/events/{ev_id}", json={"price": "120"}, headers=ORIGIN)
    assert r.status_code == 200, (ev_type, r.text)
    body = r.json()
    assert Decimal(body["price"]) == Decimal("120")
    assert Decimal(body["amount"]) == Decimal("1200")

@pytest.mark.parametrize("ev_type", PRICED_CASH_VALUE_TYPES)
def test_patch_stored_price_with_zero_amount_is_refused(env, ev_type: str) -> None:
    _cfg, conn, client = env
    _add_manual(client, event_type="BUY", quantity="10", price="100", amount="1000")
    ev_id = _add_manual(
        client,
        event_type=ev_type,
        quantity="10",
        price="100",
        amount="1000",
        trade_date="2026-01-11",
        confirm_shortfall=True,
    )
    before = _event_rows(conn)
    for body in ({"price": "100", "amount": "0"}, {"amount": "0"}):
        r = client.patch(f"/api/events/{ev_id}", json=body, headers=ORIGIN)
        assert r.status_code == 400, (ev_type, body, r.text)
        assert "Enter the amount, or leave the price empty" in r.json()["detail"]
        assert _event_rows(conn) == before
    row = conn.execute(
        "SELECT price, amount FROM ledger_events WHERE id = ?", (ev_id,)
    ).fetchone()
    assert row["price"] == "100" and row["amount"] == "1000"

def test_deleting_purchase_that_leaves_later_sale_short_requires_confirmation(env) -> None:
    _cfg, conn, client = env
    buy = _add_manual(
        client, event_type="BUY", quantity="10", price="100", amount="1000", trade_date="2026-01-10"
    )
    _add_manual(
        client,
        event_type="SELL",
        quantity="10",
        price="120",
        amount="1200",
        trade_date="2026-03-10",
    )
    before = _event_rows(conn)
    r = client.delete(f"/api/events/{buy}", headers=ORIGIN)
    assert r.status_code == 409, r.text
    (short,) = _shortfalls(r)
    assert short["trade_date"] == "2026-03-10"
    assert Decimal(str(short["units_short"])) == Decimal("10")
    assert "deleting" in r.json()["detail"]["message"].lower()
    assert _event_rows(conn) == before

    r = client.request(
        "DELETE", f"/api/events/{buy}", json={"confirm_shortfall": "true"}, headers=ORIGIN
    )
    assert r.status_code == 422, r.text
    assert _event_rows(conn) == before

    r = client.request(
        "DELETE", f"/api/events/{buy}", json={"confirm_shortfall": True}, headers=ORIGIN
    )
    assert r.status_code == 200, r.text
    assert r.json()["reversed_events"] == 1
    assert _event_rows(conn) == before + 1
    g = client.get(f"/api/gains?fy=2025-26&pan_id={_pid(conn)}").json()
    assert any(row["status"] == "needs_earlier_purchase" for row in g["incomplete_rows"])

    # Deleting a sale never creates a shortfall.
    sell = _add_manual(
        client,
        event_type="SELL",
        quantity="1",
        price="120",
        amount="120",
        trade_date="2026-03-11",
        confirm_shortfall=True,
    )
    r = client.delete(f"/api/events/{sell}", headers=ORIGIN)
    assert r.status_code == 200, r.text

    # The query form of confirm_shortfall works too.
    buy2 = _add_manual(
        client, event_type="BUY", quantity="5", price="100", amount="500", trade_date="2026-04-01"
    )
    _add_manual(
        client,
        event_type="SELL",
        quantity="5",
        price="120",
        amount="600",
        trade_date="2026-04-02",
    )
    r = client.delete(f"/api/events/{buy2}?confirm_shortfall=true", headers=ORIGIN)
    assert r.status_code == 200, r.text

def test_bulk_delete_requires_shortfall_confirmation(env) -> None:
    _cfg, conn, client = env
    buy = _add_manual(
        client, event_type="BUY", quantity="10", price="100", amount="1000", trade_date="2026-01-10"
    )
    _add_manual(
        client,
        event_type="SELL",
        quantity="10",
        price="120",
        amount="1200",
        trade_date="2026-03-10",
    )
    before = _event_rows(conn)
    r = client.post(
        "/api/events/bulk-delete", json={"event_ids": [buy]}, headers=ORIGIN
    )
    assert r.status_code == 409, r.text
    (short,) = _shortfalls(r)
    assert Decimal(str(short["units_short"])) == Decimal("10")
    assert _event_rows(conn) == before

    r = client.post(
        "/api/events/bulk-delete",
        json={"event_ids": [buy], "confirm_shortfall": True},
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    assert r.json()["reversed_events"] == 1
    assert _event_rows(conn) == before + 1