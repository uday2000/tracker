"""The 112A headroom, tax estimate and harvest room cover all of a PAN's assets.

Issue #54. The asset-type filter (All / Stocks / MFs ...) only chooses which rows are listed; the
₹1.25 L exemption and loss set-off apply across all of the PAN's assets. All PANs and names are made up.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import count
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ledger.engine import load_ledger
from chavanni.core.tax.gains import realized_gains, tax_harvesting
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "AAAPZ5454Q"
FY = "2025-26"
AS_OF = date(2026, 3, 31)
FILTERS = ["all", "stocks", "etfs", "mutual_funds", "equity", "nps", "fixed_gold"]

_dedup = count(1)

@pytest.fixture(autouse=True)
def _pin_today(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(2026, 3, 31, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)

def _db(path: Path) -> tuple[sqlite3.Connection, int]:
    migrate(path)
    conn = connect_rw(path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test Person', 1, '2025-01-01')",
            (PAN,),
        )
        acc = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at)"
            " VALUES ('demat', 'TestBroker', 'TB1', ?, '2025-01-01')",
            (PAN,),
        ).lastrowid
    return conn, int(acc)

def _instrument(conn: sqlite3.Connection, *, name: str, kind: str) -> int:
    if kind == "mutual_fund":
        inst = conn.execute(
            "INSERT INTO instruments (kind, name, category, sub_category) VALUES (?, ?, 'Equity Scheme', 'Flexi Cap Fund')",
            (kind, name),
        ).lastrowid
    else:
        inst = conn.execute("INSERT INTO instruments (kind, name) VALUES (?, ?)", (kind, name)).lastrowid
    conn.execute(
        "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source)"
        " VALUES (?, '1990-01-01', 'equity_oriented', 'user')",
        (inst,),
    )
    return int(inst)

def _event(conn: sqlite3.Connection, acc: int, inst: int, etype: str, d: date, amount: str) -> None:
    conn.execute(
        """
        INSERT INTO ledger_events (
            event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees,
            source_kind, dedup_key, created_at
        ) VALUES (?, ?, ?, ?, '100', ?, ?, '0', 'manual', ?, '2025-01-01')
        """,
        (etype, acc, inst, d.isoformat(), str(Decimal(amount) / 100), amount, f"k{next(_dedup)}"),
    )

def _ltcg_112a(conn: sqlite3.Connection, acc: int, *, kind: str, name: str, gain: str) -> None:
    """A long-term Section 112A disposal: buy 100 units for ₹2,00,000, sell them for ₹2,00,000 + gain."""
    inst = _instrument(conn, name=name, kind=kind)
    _event(conn, acc, inst, "BUY", date(2023, 4, 3), "200000")
    _event(conn, acc, inst, "SELL", date(2025, 6, 2), str(Decimal("200000") + Decimal(gain)))

def _open_lot(conn: sqlite3.Connection, acc: int, *, kind: str, name: str, cost: str, price: str) -> None:
    """A long-term open lot of 100 units with a price on the evaluation date."""
    inst = _instrument(conn, name=name, kind=kind)
    _event(conn, acc, inst, "BUY", date(2023, 4, 3), cost)
    conn.execute(
        "INSERT INTO prices (instrument_id, as_of, source, price) VALUES (?, ?, 'manual', ?)",
        (inst, AS_OF.isoformat(), price),
    )

def _example_setup(conn: sqlite3.Connection, acc: int) -> None:
    """The issue's example: stock 112A loss of ₹50,000 and equity MF 112A gain of ₹1,00,000."""
    with write_tx(conn):
        _ltcg_112a(conn, acc, kind="equity", name="Test Steel Ltd", gain="-50000")
        _ltcg_112a(conn, acc, kind="mutual_fund", name="Test Flexi Cap Fund", gain="100000")

SUMMARY_FIELDS = (
    "stcg_111a_gain",
    "stcg_slab_gain",
    "ltcg_112a_gain",
    "ltcg_112_gain",
    "exempt_gain",
    "ltcg_112a_exemption_limit",
    "ltcg_112a_exemption_used",
    "ltcg_112a_taxable",
    "ltcg_112a_headroom",
    "estimated_stcg_111a_tax",
    "estimated_ltcg_112a_tax",
    "estimated_ltcg_112_tax",
)

# --- Core ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("bucket", FILTERS)
def test_headroom_and_estimate_are_the_same_for_every_filter(tmp_path: Path, bucket: str) -> None:
    conn, acc = _db(tmp_path / "t.db")
    _example_setup(conn, acc)
    ledger = load_ledger(conn, as_of=AS_OF)

    everything = realized_gains(ledger, FY, PAN)
    filtered = realized_gains(ledger, FY, PAN, bucket=bucket)

    # Net 112A gain is ₹50,000, so ₹75,000 of the ₹1,25,000 exemption is left.
    assert everything.ltcg_112a_headroom == Decimal("75000.00")
    assert everything.ltcg_112a_gain == Decimal("50000.00")
    for field in SUMMARY_FIELDS:
        assert getattr(filtered, field) == getattr(everything, field), field

def test_filter_only_chooses_the_rows_listed(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path / "t.db")
    _example_setup(conn, acc)
    ledger = load_ledger(conn, as_of=AS_OF)

    assert {r.instrument_name for r in realized_gains(ledger, FY, PAN).rows} == {
        "Test Steel Ltd",
        "Test Flexi Cap Fund",
    }
    assert [r.instrument_name for r in realized_gains(ledger, FY, PAN, bucket="stocks").rows] == ["Test Steel Ltd"]
    assert [r.instrument_name for r in realized_gains(ledger, FY, PAN, bucket="mutual_funds").rows] == [
        "Test Flexi Cap Fund"
    ]
    assert realized_gains(ledger, FY, PAN, bucket="etfs").rows == []

@pytest.mark.parametrize("bucket", FILTERS)
def test_harvest_room_is_the_same_for_every_filter(tmp_path: Path, bucket: str) -> None:
    conn, acc = _db(tmp_path / "t.db")
    _example_setup(conn, acc)
    ledger = load_ledger(conn, as_of=AS_OF)

    everything = tax_harvesting(ledger, FY, PAN)
    filtered = tax_harvesting(ledger, FY, PAN, bucket=bucket)

    assert everything.ltcg_112a_headroom == Decimal("75000.00")
    assert filtered.ltcg_112a_headroom == everything.ltcg_112a_headroom
    assert filtered.ltcg_112a_realized == everything.ltcg_112a_realized
    assert filtered.ltcg_112a_limit == everything.ltcg_112a_limit
    assert filtered.stcg_realized == everything.stcg_realized

def test_harvest_candidates_under_a_filter_use_the_pan_wide_headroom(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path / "t.db")
    with write_tx(conn):
        # An MF 112A gain of ₹2,00,000 uses up the whole exemption for the PAN.
        _ltcg_112a(conn, acc, kind="mutual_fund", name="Test Flexi Cap Fund", gain="200000")
        # An open long-term stock lot with a ₹40,000 unrealized gain.
        _open_lot(conn, acc, kind="equity", name="Test Cement Ltd", cost="100000", price="1400")
    ledger = load_ledger(conn, as_of=AS_OF)

    for bucket in ("all", "stocks", "equity"):
        res = tax_harvesting(ledger, FY, PAN, bucket=bucket)
        assert res.ltcg_112a_headroom == Decimal("0.00"), bucket
        # No tax-free room is left, so selling the stock lot would add tax: it is not a candidate.
        assert res.gain_suggestions == [], bucket

def test_harvest_candidates_are_listed_only_for_the_selected_filter(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path / "t.db")
    with write_tx(conn):
        _open_lot(conn, acc, kind="equity", name="Test Cement Ltd", cost="100000", price="1400")
        _open_lot(conn, acc, kind="mutual_fund", name="Test Midcap Fund", cost="100000", price="1300")
        _open_lot(conn, acc, kind="equity", name="Test Paper Ltd", cost="100000", price="800")
    ledger = load_ledger(conn, as_of=AS_OF)

    def names(bucket: str) -> tuple[list[str], list[str]]:
        res = tax_harvesting(ledger, FY, PAN, bucket=bucket)
        assert res.ltcg_112a_headroom == Decimal("125000.00")
        return (
            [c.instrument_name for c in res.gain_suggestions],
            [c.instrument_name for c in res.loss_suggestions],
        )

    # The loss has nothing realised to offset, so no loss suggestion is made; the reason says so.
    assert names("all") == (["Test Cement Ltd", "Test Midcap Fund"], [])
    assert names("stocks") == (["Test Cement Ltd"], [])
    assert names("mutual_funds") == (["Test Midcap Fund"], [])
    all_res = tax_harvesting(ledger, FY, PAN)
    assert any(
        any(r.code == "no_offsettable_gains" for r in e.reasons)
        for e in all_res.left_out
    )
    assert all_res.loss_offset_note is not None

# --- Web API ------------------------------------------------------------------------------------

@pytest.fixture
def client_with_example(tmp_path: Path) -> TestClient:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    conn, acc = _db(cfg.db_path)
    _example_setup(conn, acc)
    sess = create_session(conn, scope="full")
    conn.close()
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client

@pytest.mark.parametrize("bucket", FILTERS)
def test_gains_and_harvest_endpoints_report_pan_wide_figures(client_with_example: TestClient, bucket: str) -> None:
    client = client_with_example
    pid = client.get("/api/meta").json()["pans"][0]["pan_id"]
    everything = client.get(f"/api/gains?fy={FY}&pan_id={pid}").json()
    filtered = client.get(f"/api/gains?fy={FY}&pan_id={pid}&bucket={bucket}").json()
    assert everything["ltcg_112a_headroom"] == "75000.00"
    for field in SUMMARY_FIELDS:
        assert filtered[field] == everything[field], field
    assert everything["rows_filter"] == "all"
    assert filtered["rows_filter"] == bucket

    h_all = client.get(f"/api/gains/harvest?fy={FY}&pan_id={pid}").json()
    h_filtered = client.get(f"/api/gains/harvest?fy={FY}&pan_id={pid}&bucket={bucket}").json()
    assert h_all["ltcg_112a_headroom"] == "75000.00"
    for field in ("ltcg_112a_realized", "ltcg_112a_limit", "ltcg_112a_headroom", "stcg_realized"):
        assert h_filtered[field] == h_all[field], field
    assert h_filtered["rows_filter"] == bucket
def _payload(res: object) -> dict:
    sc = getattr(res, "structured_content", None)
    assert isinstance(sc, dict)
    return sc.get("result", sc)
