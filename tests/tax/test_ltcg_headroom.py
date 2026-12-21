"""Section 112A headroom with losses, and one holding-term definition across Holdings, Lots, Tax and API.

Issue #10. All PANs and names are made up.
"""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from itertools import count, product
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.analytics.risk_notes import compute_risk_notes
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ledger.engine import indian_fy, load_ledger
from chavanni.core.pans import pan_ids
from chavanni.core.tax.gains import (
    RealizedGainRow,
    estimate_capital_gains_tax,
    ltcg_112a_headroom,
    realized_gains,
    set_off_losses,
)
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "AAAPZ9999Q"
FY = "2025-26"
LIMIT = Decimal("125000")

_dedup = count(1)

def _db(tmp_path: Path) -> tuple[sqlite3.Connection, int]:
    db_path = tmp_path / "headroom.db"
    migrate(db_path)
    conn = connect_rw(db_path)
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

def _instrument(conn: sqlite3.Connection, *, name: str, kind: str, basis: str) -> int:
    inst = conn.execute("INSERT INTO instruments (kind, name) VALUES (?, ?)", (kind, name)).lastrowid
    conn.execute(
        "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source)"
        " VALUES (?, '1990-01-01', ?, 'user')",
        (inst, basis),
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

def _round_trip(
    conn: sqlite3.Connection, acc: int, *, kind: str, basis: str, buy: date, sell: date, gain: str
) -> None:
    """Buy 100 units for ₹2,00,000 and sell them for ₹2,00,000 + gain."""
    inst = _instrument(conn, name=f"Test {kind} {next(_dedup)}", kind=kind, basis=basis)
    _event(conn, acc, inst, "BUY", buy, "200000")
    _event(conn, acc, inst, "SELL", sell, str(Decimal("200000") + Decimal(gain)))

def _ltcg_112a(conn: sqlite3.Connection, acc: int, gain: str) -> None:
    _round_trip(conn, acc, kind="equity", basis="equity_oriented", buy=date(2023, 4, 3), sell=date(2025, 6, 2), gain=gain)

def _stcg_111a(conn: sqlite3.Connection, acc: int, gain: str) -> None:
    _round_trip(conn, acc, kind="equity", basis="equity_oriented", buy=date(2025, 5, 2), sell=date(2025, 8, 1), gain=gain)

def _ltcg_112(conn: sqlite3.Connection, acc: int, gain: str) -> None:
    _round_trip(conn, acc, kind="mutual_fund", basis="other", buy=date(2021, 4, 5), sell=date(2025, 6, 2), gain=gain)

def _headroom(conn: sqlite3.Connection) -> Decimal:
    rep = realized_gains(load_ledger(conn, as_of=date(2026, 3, 31)), FY, PAN)
    return rep.ltcg_112a_headroom

# --- Headroom: the four cases the issue asks for -------------------------------------------------

def test_headroom_with_net_112a_gain(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    with write_tx(conn):
        _ltcg_112a(conn, acc, "50000")
    assert _headroom(conn) == Decimal("75000.00")

def test_headroom_with_zero_112a_gain(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    assert _headroom(conn) == Decimal("125000.00")
    # Gains and losses inside 112A that net to exactly zero leave the full exemption.
    with write_tx(conn):
        _ltcg_112a(conn, acc, "40000")
        _ltcg_112a(conn, acc, "-40000")
    assert _headroom(conn) == Decimal("125000.00")

def test_headroom_with_net_112a_loss(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    with write_tx(conn):
        _ltcg_112a(conn, acc, "-50000")
    # New 112A gains first set off the ₹50,000 loss, then the ₹1,25,000 exemption.
    assert _headroom(conn) == Decimal("175000.00")

def test_headroom_with_short_term_loss_and_no_long_term_gain(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    with write_tx(conn):
        _stcg_111a(conn, acc, "-30000")
    # The tax estimate sets an unused net short-term loss off against 112A gains.
    assert _headroom(conn) == Decimal("155000.00")

def test_headroom_with_section_112_loss(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    with write_tx(conn):
        _ltcg_112(conn, acc, "-20000")
        _ltcg_112a(conn, acc, "10000")
    assert _headroom(conn) == Decimal("135000.00")

def test_headroom_counts_only_losses_not_used_by_section_112_gains(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    with write_tx(conn):
        _ltcg_112a(conn, acc, "-50000")
        _ltcg_112(conn, acc, "30000")
    # ₹30,000 of the 112A loss already covers the 112 gain. A new 112A gain above ₹20,000 would
    # take that loss away from the 112 gain and raise the estimated tax, so only ₹20,000 is tax-free.
    assert _headroom(conn) == Decimal("20000.00")

def test_headroom_is_zero_when_exemption_used_up(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    with write_tx(conn):
        _ltcg_112a(conn, acc, "200000")
    assert _headroom(conn) == Decimal("0.00")

def test_headroom_note_reads_correctly_above_the_exemption(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    with write_tx(conn):
        _ltcg_112a(conn, acc, "-50000")
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    ids = pan_ids(conn)
    notes = compute_risk_notes(load_ledger(conn, as_of=date(2026, 3, 31)), cfg, dismissed={}, pan_ids=ids)
    note = next(n for n in notes if n.note_key.startswith(f"tax:headroom:{ids[PAN]}:{FY}:"))
    assert "₹1.75 L" in note.body
    assert "of ₹1.25 L" not in note.body

# --- Headroom agrees with the tax estimate ------------------------------------------------------

def _row(section: str, gain: Decimal) -> RealizedGainRow:
    term = {"112A": "LTCG", "112": "LTCG", "111A": "STCG", "SLAB": "STCG"}[section]
    rate = {"112A": Decimal("12.5"), "112": Decimal("12.5"), "111A": Decimal("20"), "SLAB": None}[section]
    return RealizedGainRow(
        sell_event_id=1,
        lot_id=1,
        account_id=1,
        account_label="TestBroker · TB1",
        instrument_id=1,
        instrument_name="Test",
        isin=None,
        kind="equity",
        scheme_basis="equity_oriented",
        acq_date=date(2023, 4, 3),
        sell_date=date(2025, 6, 2),
        holding_days=791,
        holding_from=date(2023, 4, 3),
        units=Decimal("1"),
        actual_cost=Decimal("0"),
        fmv_2018_total=None,
        grandfathered=False,
        cost_of_acquisition=Decimal("0"),
        sale_consideration=gain,
        transfer_expenses=Decimal("0"),
        stt=Decimal("0"),
        gain=gain,
        term=term,
        section=section,
        tax_rate_pct=rate,
        rule_version="test",
    )

def _cost(rows: list[RealizedGainRow]) -> Decimal:
    """The estimate, plus the slab-rate gain no loss covers at an assumed 30% (it isn't in the estimate)."""
    return sum(estimate_capital_gains_tax(rows, LIMIT), set_off_losses(rows, LIMIT).slab_left * 30 / 100)

AMOUNTS = [Decimal(v) for v in ("-80000", "-30000", "0", "20000", "90000", "200000")]
def _pin_today(monkeypatch: pytest.MonkeyPatch, d: date) -> None:
    instant = datetime.combine(d, time(12, 0), tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: instant)
def _payload(res: object) -> list[dict]:
    sc = getattr(res, "structured_content", None)
    assert isinstance(sc, dict) and "result" in sc
    return sc["result"]