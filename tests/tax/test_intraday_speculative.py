"""Issue #16: same-day buys and sells in one account are speculative, not capital gains.

All PANs, names, accounts and statements here are made up.
"""

from __future__ import annotations

import asyncio
import json
import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.analytics.returns import (
    portfolio_cashflows,
    portfolio_totals,
    returns_left_out,
    twr_and_series,
    xirr_for_instrument,
)
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.ledger.engine import (
    compute_holdings,
    load_ledger,
    replay_checkpoints,
    replay_lots,
)
from chavanni.core.ledger.models import (
    ZERO,
    Account,
    Instrument,
    Ledger,
    LedgerEvent,
    OpenLot,
)
from chavanni.core.pans import pan_ids
from chavanni.core.seed_demo import seed_demo_data
from chavanni.core.tax.gains import export_schedule_112a_csv, realized_gains, tax_harvesting
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "QQQQQ1111Q"
OTHER_PAN = "WWWWW1234W"
FY = "2026-27"
MONEY = Decimal("0.01")

_dedup = 0

def _key() -> str:
    global _dedup
    _dedup += 1
    return f"intraday-{_dedup}"

def _db(tmp_path: Path, pan: str = PAN) -> tuple[Any, int]:
    path = tmp_path / "intraday.db"
    migrate(path)
    conn = connect_rw(path)
    with write_tx(conn):
        conn.execute(
            "INSERT OR IGNORE INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test Person', 1, '2025-01-01')",
            (pan,),
        )
        acc = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) VALUES ('demat', 'TestBroker', 'TB-1', ?, '2025-01-01')",
            (pan,),
        ).lastrowid
    return conn, int(acc)

def _account(conn: Any, pan: str = PAN, external_id: str = "TB-2", kind: str = "demat", institution: str = "TestBroker") -> int:
    with write_tx(conn):
        conn.execute(
            "INSERT OR IGNORE INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test Person', 1, '2025-01-01')",
            (pan,),
        )
        return int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) VALUES (?, ?, ?, ?, '2025-01-01')",
                (kind, institution, external_id, pan),
            ).lastrowid
        )

def _instrument(
    conn: Any,
    *,
    kind: str = "equity",
    name: str = "Test Equity Ltd",
    isin: str | None = None,
    basis: str = "equity_oriented",
    category: str | None = None,
) -> int:
    with write_tx(conn):
        inst = conn.execute(
            "INSERT INTO instruments (kind, isin, name, category) VALUES (?, ?, ?, ?)",
            (kind, isin, name, category),
        ).lastrowid
        conn.execute(
            "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source) VALUES (?, '1990-01-01', ?, 'user')",
            (inst, basis),
        )
    return int(inst)

def add_event(
    conn: Any,
    acc: int,
    inst: int,
    event_type: str,
    day: date,
    qty: str,
    price: str,
    amount: str,
    *,
    fees: str = "0",
    stt: str = "0",
    exec_time: str | None = None,
    detail: dict[str, Any] | None = None,
) -> int:
    d = dict(detail or {})
    if stt != "0":
        d["stt"] = stt
    if exec_time is not None:
        d["order_execution_time"] = exec_time
    with write_tx(conn):
        return int(
            conn.execute(
                """
                INSERT INTO ledger_events (
                    event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees,
                    source_kind, dedup_key, occurrence_index, detail, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'manual', ?, 0, ?, '2026-01-01')
                """,
                (
                    event_type,
                    acc,
                    inst,
                    day.isoformat(),
                    qty,
                    price,
                    amount,
                    fees,
                    _key(),
                    json.dumps(d),
                ),
            ).lastrowid
        )

def _gain_by_id(conn: Any, pan: str = PAN, fy: str = "2025-26"):
    return realized_gains(load_ledger(conn, as_of=date(2026, 3, 31)), fy, pan)

def _spec(row):
    return (
        row.buy_event_id,
        row.sell_event_id,
        row.account_label,
        row.units,
        row.buy_amount,
        row.buy_fees,
        row.buy_stt,
        row.sale_amount,
        row.sale_fees,
        row.sale_stt,
        row.gain,
    )

# --------------------------------------------------------------------------------------
# The issue example and basic buy/sell ordering
# --------------------------------------------------------------------------------------

def test_example_same_day_trades_are_speculative_and_old_lot_is_untouched(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    inst = _instrument(conn, isin="INE111A01011", name="Old Lot Ltd")
    add_event(conn, acc, inst, "BUY", date(2020, 5, 1), "100", "400", "40000")
    add_event(conn, acc, inst, "BUY", date(2025, 6, 10), "50", "500", "25000", exec_time="09:15:00")
    add_event(conn, acc, inst, "SELL", date(2025, 6, 10), "50", "505", "25250", exec_time="15:20:00")

    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    rep = realized_gains(ledger, "2025-26", PAN)
    assert rep.rows == []
    assert rep.stcg_111a_gain == ZERO and rep.ltcg_112a_gain == ZERO
    assert rep.stcg_slab_gain == ZERO and rep.ltcg_112_gain == ZERO
    assert rep.estimated_stcg_111a_tax == ZERO
    assert rep.estimated_ltcg_112a_tax == ZERO
    assert rep.estimated_ltcg_112_tax == ZERO
    assert rep.ltcg_112a_headroom == rep.ltcg_112a_exemption_limit == Decimal("125000.00")
    assert len(rep.speculative_rows) == 1
    sr = rep.speculative_rows[0]
    assert sr.units == Decimal("50")
    assert sr.buy_amount == Decimal("25000.00") and sr.sale_amount == Decimal("25250.00")
    assert sr.gain == Decimal("250.00")
    assert rep.speculative_gain == Decimal("250.00")
    assert "Test Equity" not in export_schedule_112a_csv(rep)
    assert "Old Lot Ltd" not in export_schedule_112a_csv(rep)

    replay = replay_lots(ledger)
    lots = [lot for lot in replay.open_lots if lot.instrument_id == inst]
    assert len(lots) == 1
    lot = lots[0]
    assert lot.acq_date == date(2020, 5, 1)
    assert lot.remaining_units == Decimal("100")
    assert lot.remaining_cost == Decimal("40000")

    conn.close()

@pytest.mark.parametrize("sell_first", [False, True])
def test_buy_then_sell_and_sell_then_buy_match_the_same(tmp_path: Path, sell_first: bool) -> None:
    conn, acc = _db(tmp_path)
    inst = _instrument(conn, isin="INE111A01012")
    add_event(conn, acc, inst, "BUY", date(2020, 5, 1), "100", "400", "40000")
    buy_time, sell_time = ("14:00:00", "09:15:00") if sell_first else ("09:15:00", "14:00:00")
    add_event(conn, acc, inst, "BUY", date(2025, 6, 10), "20", "500", "10000", exec_time=buy_time)
    add_event(conn, acc, inst, "SELL", date(2025, 6, 10), "20", "510", "10200", exec_time=sell_time)

    rep = _gain_by_id(conn)
    assert rep.rows == []
    assert len(rep.speculative_rows) == 1
    assert rep.speculative_rows[0].units == Decimal("20")
    assert rep.speculative_gain == Decimal("200.00")
    replay = replay_lots(load_ledger(conn, as_of=date(2026, 3, 31)))
    (lot,) = [lot for lot in replay.open_lots if lot.instrument_id == inst]
    assert lot.remaining_units == Decimal("100") and lot.remaining_cost == Decimal("40000")
    conn.close()

@pytest.mark.parametrize(
    ("day_buy", "day_sell"),
    [("80", "30"), ("30", "80")],
)
@pytest.mark.parametrize("sell_first", [False, True])
def test_unequal_quantities_net_remainder_goes_through_fifo(
    tmp_path: Path, day_buy: str, day_sell: str, sell_first: bool
) -> None:
    conn, acc = _db(tmp_path)
    inst = _instrument(conn, isin="INE111A01013")
    add_event(conn, acc, inst, "BUY", date(2020, 5, 1), "100", "400", "40000")
    buy_time, sell_time = ("14:00:00", "09:15:00") if sell_first else ("09:15:00", "14:00:00")
    add_event(conn, acc, inst, "BUY", date(2025, 6, 10), day_buy, "500", str(Decimal(day_buy) * 500), exec_time=buy_time)
    add_event(conn, acc, inst, "SELL", date(2025, 6, 10), day_sell, "510", str(Decimal(day_sell) * 510), exec_time=sell_time)

    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    rep = realized_gains(ledger, "2025-26", PAN)
    matched = min(Decimal(day_buy), Decimal(day_sell))
    assert len(rep.speculative_rows) == 1
    assert rep.speculative_rows[0].units == matched
    assert rep.speculative_gain == matched * Decimal("10")

    replay = replay_lots(ledger)
    lots = sorted((lot for lot in replay.open_lots if lot.instrument_id == inst), key=lambda lot: lot.acq_date)
    if Decimal(day_buy) > Decimal(day_sell):
        # Net buy: the old 2020 lot is untouched and a new lot dated that day is created.
        net = Decimal(day_buy) - Decimal(day_sell)
        assert rep.rows == []
        assert len(lots) == 2
        assert lots[0].acq_date == date(2020, 5, 1) and lots[0].remaining_units == Decimal("100")
        assert lots[1].acq_date == date(2025, 6, 10) and lots[1].remaining_units == net
        assert lots[1].remaining_cost == net * Decimal("500")
    else:
        # Net sell: all buys matched, and the remaining sell consumes the oldest lot.
        net = Decimal(day_sell) - Decimal(day_buy)
        assert len(replay.closed_matches) == 1
        assert replay.closed_matches[0].units == net
        assert replay.closed_matches[0].acq_date == date(2020, 5, 1)
        assert len(lots) == 1 and lots[0].acq_date == date(2020, 5, 1)
        assert lots[0].remaining_units == Decimal("100") - net
        assert rep.rows[0].units == net and rep.rows[0].section == "112A"
    conn.close()

def test_several_fills_each_side_use_execution_time_then_position(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    inst = _instrument(conn, isin="INE111A01014")
    # Buys: 10 @09:15, 20 @10:00. Sells: 15 @11:00, 10 @14:00. Total buy 30, sell 25.
    b1 = add_event(conn, acc, inst, "BUY", date(2025, 6, 10), "10", "100", "1000", fees="1", exec_time="09:15:00")
    b2 = add_event(conn, acc, inst, "BUY", date(2025, 6, 10), "20", "110", "2200", fees="2", exec_time="10:00:00")
    s1 = add_event(conn, acc, inst, "SELL", date(2025, 6, 10), "15", "120", "1800", fees="3", exec_time="11:00:00")
    s2 = add_event(conn, acc, inst, "SELL", date(2025, 6, 10), "10", "130", "1300", fees="4", exec_time="14:00:00")

    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    rep = realized_gains(ledger, "2025-26", PAN)
    assert rep.rows == []
    # Buy fills are matched earliest first: b1 (10) fully, b2 15 units. Net 5 from b2 becomes the lot.
    assert [(r.buy_event_id, r.sell_event_id, r.units) for r in rep.speculative_rows] == [
        (b1, s1, Decimal("10")),
        (b2, s1, Decimal("5")),
        (b2, s2, Decimal("10")),
    ]
    assert rep.speculative_gain == Decimal("440.50")
    (new_lot,) = [lot for lot in replay_lots(ledger).open_lots if lot.instrument_id == inst]
    assert new_lot.lot_id == b2
    assert new_lot.remaining_units == Decimal("5")
    # b2 fees 2.00 split over 20 units into slices 5, 10, 5 (intraday 5, intraday 10, delivered 5).
    # The first slices are rounded and the last (delivered) slice takes the remainder.
    assert new_lot.remaining_fees == Decimal("0.50")
    # All sell proceeds/fees/stt are in the speculative rows.
    assert sum(r.sale_amount for r in rep.speculative_rows) == Decimal("3100.00")
    assert sum(r.sale_fees for r in rep.speculative_rows) == Decimal("7.00")
    conn.close()

# --------------------------------------------------------------------------------------
# Accounts, instrument kinds, fees and STT
# --------------------------------------------------------------------------------------

def test_same_stock_in_two_accounts_is_never_netted(tmp_path: Path) -> None:
    conn, acc_a = _db(tmp_path)
    acc_b = _account(conn, external_id="TB-2")
    inst = _instrument(conn, isin="INE111A01015")
    add_event(conn, acc_a, inst, "BUY", date(2020, 5, 1), "100", "400", "40000")
    # Same day: account A sells 50, account B buys 50. No cross-account intraday match.
    add_event(conn, acc_a, inst, "SELL", date(2025, 6, 10), "50", "510", "25500", exec_time="09:15:00")
    add_event(conn, acc_b, inst, "BUY", date(2025, 6, 10), "50", "500", "25000", exec_time="09:20:00")

    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    rep = realized_gains(ledger, "2025-26", PAN)
    assert rep.speculative_rows == [] and rep.speculative_gain == ZERO
    assert len(rep.rows) == 1 and rep.rows[0].units == Decimal("50")
    assert rep.rows[0].sale_consideration == Decimal("25500.00")
    lots = sorted(
        (lot for lot in replay_lots(ledger).open_lots if lot.instrument_id == inst),
        key=lambda lot: lot.acq_date,
    )
    assert [(lot.account_id, lot.acq_date, lot.remaining_units) for lot in lots] == [
        (acc_a, date(2020, 5, 1), Decimal("50")),
        (acc_b, date(2025, 6, 10), Decimal("50")),
    ]

    # Both accounts having their own same-day round trip gives one speculative row per account,
    # still without netting across accounts.
    a_buy = add_event(conn, acc_a, inst, "BUY", date(2025, 6, 11), "5", "600", "3000", exec_time="09:15:00")
    a_sell = add_event(conn, acc_a, inst, "SELL", date(2025, 6, 11), "5", "610", "3050", exec_time="10:15:00")
    b_buy = add_event(conn, acc_b, inst, "BUY", date(2025, 6, 11), "7", "600", "4200", exec_time="09:15:00")
    b_sell = add_event(conn, acc_b, inst, "SELL", date(2025, 6, 11), "7", "610", "4270", exec_time="10:15:00")
    rep2 = _gain_by_id(conn)
    assert sorted((r.buy_event_id, r.sell_event_id, r.units) for r in rep2.speculative_rows) == sorted([
        (a_buy, a_sell, Decimal("5")),
        (b_buy, b_sell, Decimal("7")),
    ])
    assert rep2.speculative_gain == Decimal("120.00")
    conn.close()

def test_mutual_fund_and_sgb_same_day_trades_stay_on_plain_fifo(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    mf = _instrument(conn, kind="mutual_fund", isin="INF111A01016", name="Test Equity Fund")
    sgb = _instrument(conn, kind="sgb", isin="IN00202501016", name="Test SGB", basis="other")
    for inst, old_amount in ((mf, "100000"), (sgb, "10000")):
        add_event(conn, acc, inst, "BUY", date(2020, 5, 1), "100", str(Decimal(old_amount) / 100), old_amount)
        add_event(conn, acc, inst, "BUY", date(2025, 6, 10), "50", "1000", "50000", exec_time="09:15:00")
        add_event(conn, acc, inst, "SELL", date(2025, 6, 10), "50", "1200", "60000", exec_time="14:00:00")

    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    rep = realized_gains(ledger, "2025-26", PAN)
    assert rep.speculative_rows == [] and rep.speculative_gain == ZERO
    assert len(rep.rows) == 2
    assert all(row.acq_date == date(2020, 5, 1) and row.units == Decimal("50") for row in rep.rows)
    replay = replay_lots(ledger)
    for inst in (mf, sgb):
        lots = sorted((lot for lot in replay.open_lots if lot.instrument_id == inst), key=lambda lot: lot.acq_date)
        assert [(lot.acq_date, lot.remaining_units) for lot in lots] == [
            (date(2020, 5, 1), Decimal("50")),
            (date(2025, 6, 10), Decimal("50")),
        ]
    conn.close()

def test_etf_by_effective_kind_matches_same_day(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    etf = _instrument(conn, kind="etf", isin="INF204KB1799", name="Test Nifty ETF")
    add_event(conn, acc, etf, "BUY", date(2025, 6, 10), "10", "200", "2000", exec_time="09:15:00")
    add_event(conn, acc, etf, "SELL", date(2025, 6, 10), "10", "210", "2100", exec_time="14:00:00")
    rep = _gain_by_id(conn)
    assert rep.rows == []
    assert len(rep.speculative_rows) == 1 and rep.speculative_gain == Decimal("100.00")
    conn.close()

def test_etf_under_mutual_fund_kind_matches_by_effective_kind(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    etf = _instrument(conn, kind="mutual_fund", isin="INF204KB1798", name="Test Gold ETF", basis="other")
    add_event(conn, acc, etf, "BUY", date(2025, 6, 10), "10", "200", "2000", exec_time="09:15:00")
    add_event(conn, acc, etf, "SELL", date(2025, 6, 10), "10", "210", "2100", exec_time="14:00:00")
    rep = _gain_by_id(conn)
    assert rep.rows == []
    assert len(rep.speculative_rows) == 1 and rep.speculative_gain == Decimal("100.00")
    conn.close()

def test_fees_and_stt_split_without_losing_a_paise(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    inst = _instrument(conn, isin="INE111A01017")
    add_event(conn, acc, inst, "BUY", date(2020, 5, 1), "100", "400", "40000")
    # Buy 3 units split 1 intraday / 2 delivered with fees 10.00 and STT 3.00.
    buy_id = add_event(
        conn, acc, inst, "BUY", date(2025, 6, 10), "3", "100", "300",
        fees="10.00", stt="3.00", exec_time="09:15:00",
    )
    sell_id = add_event(
        conn, acc, inst, "SELL", date(2025, 6, 10), "1", "150", "150",
        fees="10.00", stt="3.00", exec_time="14:00:00",
    )
    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    rep = realized_gains(ledger, "2025-26", PAN)
    (sr,) = rep.speculative_rows
    assert (sr.buy_event_id, sr.sell_event_id, sr.units) == (buy_id, sell_id, Decimal("1"))
    # First 1/3 slice is rounded to paise; the delivered remainder (last slice) gets the rest.
    assert sr.buy_amount == Decimal("100.00")
    assert sr.buy_fees == Decimal("3.33")
    assert sr.buy_stt == Decimal("1.00")
    assert sr.gain == Decimal("150.00") - Decimal("10.00") - Decimal("100.00") - Decimal("3.33")
    lot = next(lot for lot in replay_lots(ledger).open_lots if lot.instrument_id == inst and lot.acq_date == date(2025, 6, 10))
    assert lot.remaining_units == Decimal("2")
    assert lot.remaining_cost == Decimal("200.00")
    assert lot.remaining_fees == Decimal("6.67")
    assert sr.buy_amount + lot.remaining_cost == Decimal("300.00")
    assert sr.buy_fees + lot.remaining_fees == Decimal("10.00")

    # Now split a SELL fill 1 intraday / 2 delivered. The delivered FIFO slice must get the last
    # (remainder) portion of proceeds, fees and STT, and the sums must match the fill exactly.
    inst2 = _instrument(conn, isin="INE111A01018")
    add_event(conn, acc, inst2, "BUY", date(2020, 5, 1), "100", "400", "40000")
    add_event(conn, acc, inst2, "BUY", date(2025, 6, 10), "1", "500", "500", exec_time="09:15:00")
    add_event(
        conn, acc, inst2, "SELL", date(2025, 6, 10), "3", "300", "900",
        fees="10.00", stt="3.00", exec_time="14:00:00",
    )
    ledger2 = load_ledger(conn, as_of=date(2026, 3, 31))
    rep2 = realized_gains(ledger2, "2025-26", PAN)
    spec2 = [r for r in rep2.speculative_rows if r.instrument_id == inst2]
    assert len(spec2) == 1
    assert spec2[0].sale_amount == Decimal("300.00")
    assert spec2[0].sale_fees == Decimal("3.33")
    assert spec2[0].sale_stt == Decimal("1.00")
    (fifo,) = [r for r in rep2.rows if r.instrument_id == inst2]
    assert fifo.sale_consideration == Decimal("600.00")
    assert fifo.transfer_expenses == Decimal("6.67")
    assert fifo.stt == Decimal("2.00")
    assert spec2[0].sale_amount + fifo.sale_consideration == Decimal("900.00")
    assert spec2[0].sale_fees + fifo.transfer_expenses == Decimal("10.00")
    assert spec2[0].sale_stt + fifo.stt == Decimal("3.00")

    # A fill split into three intraday slices: 10.00 fees -> 3.33, 3.33, 3.34 (remainder last).
    inst3 = _instrument(conn, isin="INE111A01019")
    add_event(
        conn, acc, inst3, "BUY", date(2025, 6, 10), "3", "100", "300",
        fees="10.00", exec_time="09:15:00",
    )
    add_event(conn, acc, inst3, "SELL", date(2025, 6, 10), "1", "110", "110", exec_time="10:00:00")
    add_event(conn, acc, inst3, "SELL", date(2025, 6, 10), "1", "120", "120", exec_time="11:00:00")
    add_event(conn, acc, inst3, "SELL", date(2025, 6, 10), "1", "130", "130", exec_time="12:00:00")
    ledger3 = load_ledger(conn, as_of=date(2026, 3, 31))
    rep3 = realized_gains(ledger3, "2025-26", PAN)
    fees3 = [r.buy_fees for r in rep3.speculative_rows if r.instrument_id == inst3]
    assert fees3 == [Decimal("3.33"), Decimal("3.33"), Decimal("3.34")]
    assert sum(fees3) == Decimal("10.00")
    conn.close()

def _add_monthly_prices(conn: Any, inst: int, start: date, end: date, price: Decimal) -> None:
    days: list[date] = []
    cur = date(start.year, start.month, 1)
    while cur <= end:
        days.append(max(cur, start))
        cur = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
    days.append(end)
    with write_tx(conn):
        for day in sorted(set(days)):
            conn.execute(
                "INSERT INTO prices (instrument_id, as_of, source, price) VALUES (?, ?, 'test', ?)",
                (inst, day.isoformat(), str(price)),
            )

_A_BASE_DATES = [
    "2024-04-01",
    "2024-04-30",
    "2024-05-31",
    "2024-06-30",
    "2024-07-31",
    "2024-08-31",
    "2024-09-30",
    "2024-10-31",
    "2024-11-30",
    "2024-12-31",
    "2025-01-31",
    "2025-02-28",
    "2025-03-31",
    "2025-04-01",
]
_A_FLOW_DATES = sorted({*_A_BASE_DATES, "2024-10-01"})
_B_BASE_DATES = [
    "2024-01-01",
    "2024-01-31",
    "2024-02-29",
    "2024-03-31",
    "2024-04-30",
    "2024-05-31",
    "2024-06-30",
    "2024-07-31",
    "2024-08-31",
    "2024-09-30",
    "2024-10-31",
    "2024-11-30",
    "2024-12-31",
    "2025-01-31",
    "2025-02-28",
    "2025-03-31",
    "2025-04-30",
    "2025-05-31",
    "2025-06-30",
    "2025-07-31",
    "2025-08-31",
    "2025-09-30",
    "2025-10-31",
    "2025-11-30",
    "2025-12-31",
    "2026-01-01",
]
_B_FLOW_DATES = sorted({*_B_BASE_DATES, "2025-01-01"})

def _flat_twr_points(
    dates: list[str],
    value: Decimal,
    *,
    switch_date: str | None = None,
    before: Decimal = Decimal("0.0"),
    after: Decimal = Decimal("0.0"),
) -> list[tuple[str, Decimal, Decimal, Decimal, None]]:
    return [
        (d, value, value, after if switch_date and d >= switch_date else before, None)
        for d in dates
    ]

def _assert_return_scenario(
    tmp_path: Path,
    events: list[tuple[str, date, str, str, str, str, str]],
    *,
    as_of: date,
    start: date,
    price: Decimal,
    expected_holding_xirr: tuple[Decimal, bool],
    expected_portfolio_xirr: tuple[Decimal, bool],
    expected_twr: tuple[Decimal, bool],
    expected_points: list[tuple[str, Decimal, Decimal, Decimal, None]],
    isin: str,
) -> Any:
    conn, acc = _db(tmp_path)
    inst = _instrument(conn, isin=isin)
    for event_type, day, qty, px, amount, fees, stt in events:
        add_event(
            conn,
            acc,
            inst,
            event_type,
            day,
            qty,
            px,
            amount,
            fees=fees,
            stt=stt,
            exec_time="09:15:00" if event_type == "BUY" else "14:00:00",
        )
    _add_monthly_prices(conn, inst, start, as_of, price)
    ledger = load_ledger(conn, as_of=as_of)
    holdings = compute_holdings(ledger, pan=PAN)
    (holding,) = [h for h in holdings if h.instrument_id == inst]
    totals = portfolio_totals(ledger, holdings, pan=PAN)
    twr = twr_and_series(ledger, start, as_of, pan=PAN)
    assert (holding.xirr_pct, holding.xirr_annualised) == expected_holding_xirr
    assert (totals.xirr.rate_pct, totals.xirr.annualised) == expected_portfolio_xirr
    assert (twr.twr_pct, twr.annualised) == expected_twr
    assert [
        (p.as_of.isoformat(), p.portfolio_value, p.invested, p.twr_pct, p.benchmark_pct)
        for p in twr.points
    ] == expected_points
    return ledger

@pytest.mark.parametrize(
    ("events", "expected_holding", "expected_portfolio", "expected_twr", "points"),
    [
        (
            [("BUY", date(2024, 4, 1), "100", "1000", "100000", "0", "0")],
            (Decimal("0.0"), True),
            (Decimal("0.0"), True),
            (Decimal("0.0"), True),
            _flat_twr_points(_A_BASE_DATES, Decimal("100000.00")),
        ),
        (
            [
                ("BUY", date(2024, 4, 1), "100", "1000", "100000", "0", "0"),
                ("BUY", date(2024, 10, 1), "100", "1000", "100000", "0", "0"),
                ("SELL", date(2024, 10, 1), "100", "1200", "120000", "0", "0"),
            ],
            (Decimal("22.1"), True),
            (Decimal("22.1"), True),
            (Decimal("20.0"), True),
            _flat_twr_points(
                _A_FLOW_DATES,
                Decimal("100000.00"),
                switch_date="2024-10-01",
                after=Decimal("20.0"),
            ),
        ),
        (
            [
                ("BUY", date(2024, 4, 1), "100", "1000", "100000", "0", "0"),
                ("BUY", date(2024, 10, 1), "100", "1000", "100000", "0", "0"),
                ("SELL", date(2024, 10, 1), "100", "800", "80000", "0", "0"),
            ],
            (Decimal("-18.1"), True),
            (Decimal("-18.1"), True),
            (Decimal("-20.0"), True),
            _flat_twr_points(
                _A_FLOW_DATES,
                Decimal("100000.00"),
                switch_date="2024-10-01",
                after=Decimal("-20.0"),
            ),
        ),
    ],
)
def test_intraday_return_scenarios_match_main_first_year(
    tmp_path: Path,
    events: list[tuple[str, date, str, str, str, str, str]],
    expected_holding: tuple[Decimal, bool],
    expected_portfolio: tuple[Decimal, bool],
    expected_twr: tuple[Decimal, bool],
    points: list[tuple[str, Decimal, Decimal, Decimal, None]],
) -> None:
    ledger = _assert_return_scenario(
        tmp_path,
        events,
        as_of=date(2025, 4, 1),
        start=date(2024, 4, 1),
        price=Decimal("1000"),
        expected_holding_xirr=expected_holding,
        expected_portfolio_xirr=expected_portfolio,
        expected_twr=expected_twr,
        expected_points=points,
        isin="INE111A01031",
    )
    if len(events) == 3 and events[2][4] == "120000":
        holdings = compute_holdings(ledger, pan=PAN)
        totals = portfolio_totals(ledger, holdings, pan=PAN)
        assert portfolio_cashflows(ledger, pan=PAN, current_value=totals.net_worth) == [
            (date(2024, 4, 1), Decimal("-100000")),
            (date(2024, 10, 1), Decimal("-100000")),
            (date(2024, 10, 1), Decimal("120000")),
            (date(2025, 4, 1), Decimal("100000")),
        ]

@pytest.mark.parametrize(
    ("events", "expected_holding", "expected_portfolio", "expected_twr", "points"),
    [
        (
            [("BUY", date(2024, 1, 1), "100", "1000", "100000", "0", "0")],
            (Decimal("0.0"), True),
            (Decimal("0.0"), True),
            (Decimal("0.0"), True),
            _flat_twr_points(_B_BASE_DATES, Decimal("100000.00")),
        ),
        (
            [
                ("BUY", date(2024, 1, 1), "100", "1000", "100000", "0", "0"),
                ("BUY", date(2025, 1, 1), "50", "1000", "50000", "0", "0"),
                ("SELL", date(2025, 1, 1), "50", "1400", "70000", "0", "0"),
            ],
            (Decimal("10.5"), True),
            (Decimal("10.5"), True),
            (Decimal("9.5"), True),
            _flat_twr_points(
                _B_FLOW_DATES,
                Decimal("100000.00"),
                switch_date="2025-01-01",
                after=Decimal("20.0"),
            ),
        ),
        (
            [
                ("BUY", date(2024, 1, 1), "100", "1000", "100000", "0", "0"),
                ("BUY", date(2025, 1, 1), "50", "1400", "70000", "0", "0"),
                ("SELL", date(2025, 1, 1), "50", "1000", "50000", "0", "0"),
            ],
            (Decimal("-9.5"), True),
            (Decimal("-9.5"), True),
            (Decimal("-10.5"), True),
            _flat_twr_points(
                _B_FLOW_DATES,
                Decimal("100000.00"),
                switch_date="2025-01-01",
                after=Decimal("-20.0"),
            ),
        ),
        (
            [
                ("BUY", date(2024, 1, 1), "80", "100", "8000", "0", "0"),
                ("SELL", date(2024, 1, 1), "50", "140", "7000", "0", "0"),
            ],
            (Decimal("73.1"), True),
            (Decimal("73.1"), True),
            (Decimal("0.0"), True),
            _flat_twr_points(_B_BASE_DATES, Decimal("3000.00")),
        ),
    ],
)
def test_intraday_return_scenarios_match_main_second_year(
    tmp_path: Path,
    events: list[tuple[str, date, str, str, str, str, str]],
    expected_holding: tuple[Decimal, bool],
    expected_portfolio: tuple[Decimal, bool],
    expected_twr: tuple[Decimal, bool],
    points: list[tuple[str, Decimal, Decimal, Decimal, None]],
) -> None:
    _assert_return_scenario(
        tmp_path,
        events,
        as_of=date(2026, 1, 1),
        start=date(2024, 1, 1),
        price=Decimal("100") if len(events) == 2 else Decimal("1000"),
        expected_holding_xirr=expected_holding,
        expected_portfolio_xirr=expected_portfolio,
        expected_twr=expected_twr,
        expected_points=points,
        isin="INE111A01032",
    )

def test_oversell_same_account_returns_match_main(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    infy = _instrument(conn, isin="INE111A01033", name="Infy Ltd")
    reliance = _instrument(conn, isin="INE111A01034", name="Reliance Ltd")
    add_event(conn, acc, infy, "BUY", date(2024, 4, 1), "100", "100", "10000")
    add_event(conn, acc, reliance, "BUY", date(2024, 10, 1), "100", "100", "10000", exec_time="09:15:00")
    add_event(conn, acc, reliance, "SELL", date(2024, 10, 1), "150", "66.66666667", "10000", exec_time="14:00:00")
    _add_monthly_prices(conn, infy, date(2024, 4, 1), date(2025, 4, 1), Decimal("100"))
    _add_monthly_prices(conn, reliance, date(2024, 4, 1), date(2025, 4, 1), Decimal("100"))
    ledger = load_ledger(conn, as_of=date(2025, 4, 1))
    holdings = compute_holdings(ledger, pan=PAN)
    assert [h.instrument_id for h in holdings] == [infy]
    holding = holdings[0]
    totals = portfolio_totals(ledger, holdings, pan=PAN)
    twr = twr_and_series(ledger, date(2024, 4, 1), date(2025, 4, 1), pan=PAN)
    assert (holding.xirr_pct, holding.xirr_annualised) == (Decimal("0.0"), True)
    assert (totals.xirr.rate_pct, totals.xirr.annualised) == (Decimal("0.0"), True)
    assert (twr.twr_pct, twr.annualised) == (Decimal("0.0"), True)
    # Reliance has a sale with no matching purchase (50 of the 150 units, #15), so returns leave it
    # out (#84): its 2024-10-01 flows no longer start a TWR sub-period, and only Infosys is counted.
    assert totals.xirr_excluded_count == 1 and totals.twr_excluded_count == 1
    assert [
        (p.as_of.isoformat(), p.portfolio_value, p.invested, p.twr_pct, p.benchmark_pct)
        for p in twr.points
    ] == _flat_twr_points(_A_BASE_DATES, Decimal("10000.00"))
    left_out = returns_left_out(ledger, pan=PAN)
    assert left_out.xirr_ids == {reliance}
    assert portfolio_cashflows(
        ledger, pan=PAN, current_value=totals.net_worth, exclude_instruments=left_out.xirr_ids
    ) == [
        (date(2024, 4, 1), Decimal("-10000")),
        (date(2025, 4, 1), Decimal("10000")),
    ]
    conn.close()

def test_twr_series_keeps_zero_flow_date_on_cdsl_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 12, 18, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    raw = (Path(__file__).resolve().parents[1] / "fixtures" / "cdsl_udiff_sot_soh.csv").read_bytes()
    # Only the credit: the fixture's market sale has no price, and returns leave that instrument out (#84).
    raw = b"\n".join(line for line in raw.split(b"\n") if b'"DR"' not in line)
    prev = preview_import(conn, raw, "cdsl_udiff_sot_soh.csv")
    commit_import(
        conn,
        cfg,
        prev,
        raw,
        pan_confirmations={u.account_key: "ABCDE1234F" for u in prev.unconfirmed_accounts},
    )
    ledger = load_ledger(conn)
    series = twr_and_series(ledger, date(2026, 4, 1), date(2026, 12, 18))
    # No price, so the credited units have no value and nothing was held: no return (not 0 %).
    assert (series.twr_pct, series.annualised) == (None, False)
    assert [
        (p.as_of.isoformat(), p.portfolio_value, p.invested, p.twr_pct, p.benchmark_pct)
        for p in series.points
    ] == [
        ("2026-11-23", Decimal("0.00"), Decimal("0.00"), None, None),
        ("2026-11-30", Decimal("0.00"), Decimal("0.00"), None, None),
        ("2026-12-18", Decimal("0.00"), Decimal("0.00"), None, None),
    ]
    conn.close()

def test_speculative_loss_does_not_reduce_capital_gains_or_headroom(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    inst = _instrument(conn, isin="INE111A01020")
    # Long-term gain of 500 from the 2020 lot (sold on a different day).
    add_event(conn, acc, inst, "BUY", date(2020, 5, 1), "10", "100", "1000")
    add_event(conn, acc, inst, "SELL", date(2025, 6, 9), "10", "150", "1500")
    # Same-day round trip at a loss of 250.
    add_event(conn, acc, inst, "BUY", date(2025, 6, 10), "5", "200", "1000", exec_time="09:15:00")
    add_event(conn, acc, inst, "SELL", date(2025, 6, 10), "5", "150", "750", exec_time="14:00:00")

    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    rep = realized_gains(ledger, "2025-26", PAN)
    assert rep.ltcg_112a_gain == Decimal("500.00")
    assert rep.speculative_gain == Decimal("-250.00")
    assert rep.ltcg_112a_headroom == Decimal("124500.00")
    harvest = tax_harvesting(ledger, "2025-26", PAN)
    assert harvest.ltcg_112a_realized == Decimal("500.00")
    assert harvest.ltcg_112a_headroom == Decimal("124500.00")
    conn.close()

def test_intraday_with_depository_settlement_and_pooling(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    inst = _instrument(conn, isin="INE111A01024")
    add_event(conn, acc, inst, "BUY", date(2020, 5, 1), "100", "400", "40000")
    # Same day broker buy 100 (fees 10) / sell 40 (fees 4): 40 speculative, net buy 60 becomes a lot.
    add_event(
        conn, acc, inst, "BUY", date(2025, 6, 10), "100", "500", "50000",
        fees="10.00", exec_time="09:15:00",
    )
    add_event(
        conn, acc, inst, "SELL", date(2025, 6, 10), "40", "510", "20400",
        fees="4.00", exec_time="14:00:00",
    )
    # The CDSL credit next day is the delivery of the net 60 bought shares; settlement hides it.
    add_event(
        conn, acc, inst, "TRANSFER_IN", date(2025, 6, 11), "60", "500", "30000",
        detail={
            "cdsl_depository_txn": True,
            "narration": "Market Purchase",
            "cost_known": False,
            "acquired_known": False,
        },
    )
    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    rep = replay_lots(ledger)
    # Matched speculative 40, delivered net buy lot 60, old lot untouched, CDSL row settled/hidden.
    assert len(rep.speculative_matches) == 1 and rep.speculative_matches[0].units == Decimal("40")
    assert not any(ev.event_type == "TRANSFER_IN" for ev in ledger.events)
    lots = sorted(
        (lot for lot in rep.open_lots if lot.instrument_id == inst),
        key=lambda lot: lot.acq_date,
    )
    assert [(lot.acq_date, lot.remaining_units) for lot in lots] == [
        (date(2020, 5, 1), Decimal("100")),
        (date(2025, 6, 10), Decimal("60")),
    ]
    assert lots[1].remaining_cost == Decimal("30000.00")
    assert lots[1].remaining_fees == Decimal("6.00")
    assert lots[0].remaining_cost == Decimal("40000")
    holdings = {h.instrument_id: h for h in compute_holdings(ledger, rep, pan=PAN)}
    assert holdings[inst].units == Decimal("160")
    assert holdings[inst].cost_known is True
    gains = realized_gains(ledger, "2025-26", PAN)
    assert gains.rows == []
    assert len(gains.speculative_rows) == 1 and gains.speculative_rows[0].units == Decimal("40")
    conn.close()

def test_intraday_net_sell_beyond_lots_leaves_unmatched_units(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    inst = _instrument(conn, isin="INE111A01025")
    add_event(conn, acc, inst, "BUY", date(2025, 6, 10), "2", "100", "200", exec_time="09:15:00")
    add_event(conn, acc, inst, "SELL", date(2025, 6, 10), "5", "110", "550", exec_time="14:00:00")
    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    rep = replay_lots(ledger)
    assert [m.units for m in rep.speculative_matches] == [Decimal("2")]
    assert [(u.date, u.units, u.event_type) for u in rep.unmatched_disposals] == [
        (date(2025, 6, 10), Decimal("3"), "SELL")
    ]
    gains = realized_gains(ledger, "2025-26", PAN)
    assert gains.rows == []
    assert len(gains.speculative_rows) == 1 and gains.speculative_rows[0].units == Decimal("2")
    (ir,) = gains.incomplete_rows
    assert ir.status == "needs_earlier_purchase" and ir.units == Decimal("3")
    conn.close()

def test_same_account_oversell_buy_50_sell_80_is_50_intraday_and_30_unmatched(
    tmp_path: Path,
) -> None:
    conn, acc = _db(tmp_path)
    inst = _instrument(conn, isin="INE111A01035")
    add_event(
        conn, acc, inst, "BUY", date(2025, 6, 10), "50", "200", "10000",
        fees="5.00", exec_time="09:15:00",
    )
    add_event(
        conn, acc, inst, "SELL", date(2025, 6, 10), "80", "150", "12000",
        fees="8.00", stt="4.00", exec_time="14:00:00",
    )
    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    rep = replay_lots(ledger)
    assert [(m.account_id, m.units) for m in rep.speculative_matches] == [(acc, Decimal("50"))]
    assert [(u.account_id, u.date, u.units, u.event_type) for u in rep.unmatched_disposals] == [
        (acc, date(2025, 6, 10), Decimal("30"), "SELL")
    ]
    gains = realized_gains(ledger, "2025-26", PAN)
    assert gains.rows == []
    (sr,) = gains.speculative_rows
    assert sr.units == Decimal("50")
    assert sr.sale_amount == Decimal("7500.00")
    assert sr.sale_fees == Decimal("5.00")
    assert sr.sale_stt == Decimal("2.50")
    (ir,) = gains.incomplete_rows
    assert ir.status == "needs_earlier_purchase" and ir.units == Decimal("30")
    assert ir.sale_consideration == Decimal("4500.00")
    assert ir.transfer_expenses == Decimal("3.00")
    assert ir.stt == Decimal("1.50")
    assert sr.sale_amount + ir.sale_consideration == Decimal("12000.00")
    assert sr.sale_fees + ir.transfer_expenses == Decimal("8.00")
    assert sr.sale_stt + ir.stt == Decimal("4.00")
    conn.close()

def _assert_gains_slices_sum(report: Any, amount: Decimal, fees: Decimal, stt: Decimal) -> None:
    sale = (
        sum((r.sale_amount for r in report.speculative_rows), ZERO)
        + sum((r.sale_consideration for r in report.rows), ZERO)
        + sum((r.sale_consideration or ZERO for r in report.incomplete_rows), ZERO)
    )
    fee_sum = (
        sum((r.sale_fees for r in report.speculative_rows), ZERO)
        + sum((r.transfer_expenses for r in report.rows), ZERO)
        + sum((r.transfer_expenses for r in report.incomplete_rows), ZERO)
    )
    stt_sum = (
        sum((r.sale_stt for r in report.speculative_rows), ZERO)
        + sum((r.stt for r in report.rows), ZERO)
        + sum((r.stt for r in report.incomplete_rows), ZERO)
    )
    assert sale == amount
    assert fee_sum == fees
    assert stt_sum == stt

def test_unmatched_same_day_sell_remainder_conserves_paise_two_buys(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    inst = _instrument(conn, isin="INE111A01036")
    add_event(conn, acc, inst, "BUY", date(2025, 6, 11), "1", "30", "30", exec_time="09:15:00")
    add_event(conn, acc, inst, "BUY", date(2025, 6, 11), "1", "30", "30", exec_time="09:20:00")
    add_event(
        conn, acc, inst, "SELL", date(2025, 6, 11), "3", "33.33333333", "100.00",
        fees="10.00", stt="10.00", exec_time="14:00:00",
    )
    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    report = realized_gains(ledger, "2025-26", PAN)
    assert len(report.speculative_rows) == 2
    assert report.rows == []
    (ir,) = report.incomplete_rows
    assert ir.sale_consideration == Decimal("33.34")
    assert ir.transfer_expenses == Decimal("3.34")
    assert ir.stt == Decimal("3.34")
    _assert_gains_slices_sum(report, Decimal("100.00"), Decimal("10.00"), Decimal("10.00"))
    conn.close()

def test_unmatched_same_day_sell_remainder_conserves_paise_six_buys(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    inst = _instrument(conn, isin="INE111A01037")
    for i in range(6):
        add_event(
            conn, acc, inst, "BUY", date(2025, 6, 12), "1", "30", "30",
            exec_time=f"09:{15 + i:02d}:00",
        )
    add_event(
        conn, acc, inst, "SELL", date(2025, 6, 12), "7", "14.28571429", "100.00",
        fees="10.00", stt="10.00", exec_time="14:00:00",
    )
    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    report = realized_gains(ledger, "2025-26", PAN)
    assert len(report.speculative_rows) == 6
    assert report.rows == []
    (ir,) = report.incomplete_rows
    assert ir.sale_consideration == Decimal("14.26")
    assert ir.transfer_expenses == Decimal("1.42")
    assert ir.stt == Decimal("1.42")
    _assert_gains_slices_sum(report, Decimal("100.00"), Decimal("10.00"), Decimal("10.00"))
    conn.close()

def test_unmatched_same_day_sell_conserves_across_spec_cg_and_incomplete(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    inst = _instrument(conn, isin="INE111A01038")
    add_event(conn, acc, inst, "BUY", date(2020, 5, 1), "1", "100", "100")
    add_event(conn, acc, inst, "BUY", date(2025, 6, 13), "1", "30", "30", exec_time="09:15:00")
    add_event(conn, acc, inst, "BUY", date(2025, 6, 13), "1", "30", "30", exec_time="09:20:00")
    add_event(
        conn, acc, inst, "SELL", date(2025, 6, 13), "4", "25", "100.00",
        fees="10.00", stt="10.00", exec_time="14:00:00",
    )
    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    report = realized_gains(ledger, "2025-26", PAN)
    assert len(report.speculative_rows) == 2
    assert len(report.rows) == 1
    assert len(report.incomplete_rows) == 1
    _assert_gains_slices_sum(report, Decimal("100.00"), Decimal("10.00"), Decimal("10.00"))
    conn.close()

def test_null_and_empty_stt_metadata_are_zero(tmp_path: Path) -> None:
    conn, acc = _db(tmp_path)
    inst = _instrument(conn, isin="INE111A01039")
    add_event(
        conn, acc, inst, "BUY", date(2025, 6, 10), "1", "100", "100",
        exec_time="09:15:00", detail={"stt": None},
    )
    add_event(
        conn, acc, inst, "SELL", date(2025, 6, 10), "1", "110", "110",
        exec_time="14:00:00", detail={"stt": ""},
    )
    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    report = realized_gains(ledger, "2025-26", PAN)
    (sr,) = report.speculative_rows
    assert sr.buy_stt == ZERO and sr.sale_stt == ZERO
    conn.close()

@pytest.mark.parametrize("seed", range(30))
def test_randomized_sell_slices_conserve_amount_fees_and_stt(seed: int) -> None:
    rng = random.Random(seed)
    pan = "QQQQQ1111Q"
    accounts = [
        Account(i + 1, "demat", "TestBroker", f"TB-{i + 1}", pan, "single", None, "active", None)
        for i in range(rng.randint(1, 3))
    ]
    inst = Instrument(
        1, "equity", "INE111A01040", None, "TEST", "NSE", "Test Equity", None,
        "Equity", None, None, None, None, None, None, "INR", {},
    )
    events: list[LedgerEvent] = []
    next_id = 1

    def add(
        event_type: str,
        account_id: int,
        day: date,
        qty: Decimal,
        amount: Decimal,
        fees: Decimal,
        stt: Decimal,
        exec_time: str | None,
    ) -> None:
        nonlocal next_id
        detail: dict[str, Any] = {}
        if exec_time is not None:
            detail["order_execution_time"] = exec_time
        if stt != ZERO:
            detail["stt"] = str(stt)
        events.append(
            LedgerEvent(
                id=next_id, event_type=event_type, account_id=account_id,
                instrument_id=1, trade_date=day, settle_date=None, quantity=qty,
                price=amount / qty, amount=amount, fees=fees, currency="INR",
                related_event_id=None, source_kind="manual", import_file_id=None,
                dedup_key=f"k{next_id}", occurrence_index=0, detail=detail,
            )
        )
        next_id += 1

    old_day = date(2025, 6, 2)
    trade_day = date(2025, 6, 3)
    for acc in accounts:
        if rng.random() < 0.5:
            # One large old lot so any delivered remainder closes in one FIFO slice; accounts
            # without it exercise the unmatched remainder path.
            add(
                "BUY", acc.id, old_day, Decimal("100"), Decimal("10000"),
                Decimal(rng.randint(0, 500)) / Decimal("100"), ZERO, None,
            )
    for acc in accounts:
        for _ in range(rng.randint(0, 6)):
            qty = Decimal(rng.randint(1, 5))
            amount = (qty * Decimal(rng.randint(50, 300))).quantize(MONEY)
            add(
                "BUY", acc.id, trade_day, qty, amount,
                Decimal(rng.randint(0, 999)) / Decimal("100"), ZERO,
                rng.choice(("09:15:00", "10:00:00", "11:30:00")),
            )
        for _ in range(rng.randint(0, 6)):
            qty = Decimal(rng.randint(1, 7))
            amount = (Decimal(rng.randint(100, 99999)) / Decimal("100")).quantize(MONEY)
            add(
                "SELL", acc.id, trade_day, qty, amount,
                Decimal(rng.randint(0, 999)) / Decimal("100"),
                Decimal(rng.randint(0, 999)) / Decimal("100"),
                rng.choice(("12:00:00", "14:00:00", "15:20:00")),
            )
    rng.shuffle(events)
    ledger = Ledger(
        as_of=date(2026, 3, 31),
        pans={},
        accounts={a.id: a for a in accounts},
        instruments={1: inst},
        events=events,
        corporate_actions={},
        prices_by_inst={},
        scheme_classes={},
        nav_2018={},
        snapshots=[],
        mf_holdings={},
        import_latest_dates={},
    )
    rep = replay_lots(ledger)
    report = realized_gains(ledger, "2025-26", pan, replay=rep)
    for ev in events:
        if ev.event_type != "SELL":
            continue
        sale = (
            sum((r.sale_amount for r in report.speculative_rows if r.sell_event_id == ev.id), ZERO)
            + sum((r.sale_consideration for r in report.rows if r.sell_event_id == ev.id), ZERO)
            + sum(
                (r.sale_consideration or ZERO for r in report.incomplete_rows if r.sell_event_id == ev.id),
                ZERO,
            )
        )
        fee_sum = (
            sum((r.sale_fees for r in report.speculative_rows if r.sell_event_id == ev.id), ZERO)
            + sum((r.transfer_expenses for r in report.rows if r.sell_event_id == ev.id), ZERO)
            + sum((r.transfer_expenses for r in report.incomplete_rows if r.sell_event_id == ev.id), ZERO)
        )
        stt = Decimal(str(ev.detail.get("stt") or "0"))
        stt_sum = (
            sum((r.sale_stt for r in report.speculative_rows if r.sell_event_id == ev.id), ZERO)
            + sum((r.stt for r in report.rows if r.sell_event_id == ev.id), ZERO)
            + sum((r.stt for r in report.incomplete_rows if r.sell_event_id == ev.id), ZERO)
        )
        assert sale == ev.amount
        assert fee_sum == ev.fees
        assert stt_sum == stt

        raw_sale = (
            sum((m.sale_amount for m in rep.speculative_matches if m.sell_event_id == ev.id), ZERO)
            + sum((m.sale_amount for m in rep.closed_matches if m.sell_event_id == ev.id), ZERO)
            + sum((u.sale_amount for u in rep.unmatched_disposals if u.event_id == ev.id), ZERO)
        )
        raw_fees = (
            sum((m.sale_fees for m in rep.speculative_matches if m.sell_event_id == ev.id), ZERO)
            + sum((m.allocated_sell_fees for m in rep.closed_matches if m.sell_event_id == ev.id), ZERO)
            + sum((u.sell_fees for u in rep.unmatched_disposals if u.event_id == ev.id), ZERO)
        )
        raw_stt = (
            sum((m.sale_stt for m in rep.speculative_matches if m.sell_event_id == ev.id), ZERO)
            + sum((m.stt for m in rep.closed_matches if m.sell_event_id == ev.id), ZERO)
            + sum((u.stt for u in rep.unmatched_disposals if u.event_id == ev.id), ZERO)
        )
        assert raw_sale == ev.amount
        assert raw_fees == ev.fees
        assert raw_stt == stt
@pytest.fixture
def api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixed = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test Person', 1, '2025-01-01')",
            (PAN,),
        )
        acc = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) VALUES ('demat', 'TestBroker', 'TB-1', ?, '2025-01-01')",
            (PAN,),
        ).lastrowid
    inst = _instrument(conn, isin="INE111A01023")
    add_event(conn, int(acc), inst, "BUY", date(2020, 5, 1), "100", "400", "40000")
    add_event(conn, int(acc), inst, "BUY", date(2026, 6, 10), "50", "500", "25000", fees="5", exec_time="09:15:00")
    add_event(conn, int(acc), inst, "SELL", date(2026, 6, 10), "50", "510", "25500", fees="6", stt="2", exec_time="14:00:00")
    with client:
        yield cfg, conn, client
    conn.close()
def test_seed_demo_has_no_speculative_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    ledger = load_ledger(conn)
    rep = replay_lots(ledger)
    assert rep.speculative_matches == []
    pans = sorted(ledger.pans)
    for p in pans:
        assert realized_gains(ledger, "2026-27", p, replay=rep).speculative_rows == []
    conn.close()

# --------------------------------------------------------------------------------------
# Randomized property test against an independent simple model
# --------------------------------------------------------------------------------------

def _split_value(total: Decimal, slice_units: list[Decimal]) -> list[Decimal]:
    total_qty = sum(slice_units, ZERO)
    out: list[Decimal] = []
    allocated = ZERO
    for q in slice_units[:-1]:
        part = (total * q / total_qty).quantize(MONEY)
        out.append(part)
        allocated += part
    out.append(total - allocated)
    return out

def _model_side_allocations(
    pairs: list[tuple[LedgerEvent, LedgerEvent, Decimal]],
    fills: list[LedgerEvent],
    side: str,
) -> tuple[
    dict[int, tuple[Decimal, Decimal, Decimal, Decimal]],
    dict[int, tuple[Decimal, Decimal, Decimal, Decimal]],
]:
    per_event: dict[int, list[tuple[int, Decimal]]] = {}
    for idx, (b_ev, s_ev, q) in enumerate(pairs):
        eid = b_ev.id if side == "buy" else s_ev.id
        per_event.setdefault(eid, []).append((idx, q))
    all_alloc: dict[int, tuple[Decimal, Decimal, Decimal, Decimal]] = {}
    remainder: dict[int, tuple[Decimal, Decimal, Decimal, Decimal]] = {}
    for fill in fills:
        if fill.id not in per_event:
            continue
        items = per_event[fill.id]
        qlist = [q for _, q in items]
        delivered = abs(fill.quantity) - sum(qlist, ZERO)
        if delivered > ZERO:
            qlist = qlist + [delivered]
        amounts = _split_value(fill.amount, qlist)
        fees = _split_value(fill.fees, qlist)
        stts = _split_value(Decimal(str(fill.detail.get("stt", "0"))), qlist)
        for i, (idx, q) in enumerate(items):
            all_alloc[idx] = (q, amounts[i], fees[i], stts[i])
        if delivered > ZERO:
            remainder[fill.id] = (delivered, amounts[-1], fees[-1], stts[-1])
        else:
            remainder[fill.id] = (ZERO, ZERO, ZERO, ZERO)
    return all_alloc, remainder

def _model_replay(ledger: Ledger, as_of: date | None = None):
    """A small independent model of the same-day matching and FIFO rules (issue #16)."""
    cutoff = as_of or ledger.as_of
    events = [
        ev
        for ev in ledger.events
        if ev.trade_date <= cutoff
        and ledger.accounts[ev.account_id].status != "superseded"
        and ledger.accounts[ev.account_id].superseded_by is None
    ]
    by_key: dict[tuple[int, int], list[LedgerEvent]] = {}
    for ev in events:
        by_key.setdefault((ev.account_id, ev.instrument_id), []).append(ev)
    all_dates = sorted({ev.trade_date for ev in events})

    def fill_sort_key(ev: LedgerEvent) -> tuple[Any, ...]:
        from chavanni.core.ledger.settlement import event_source_natural_key

        return event_source_natural_key(ev, ledger.accounts.get(ev.account_id))

    spec: list[tuple[Any, ...]] = []
    closed: list[tuple[Any, ...]] = []
    unmatched: list[tuple[Any, ...]] = []
    open_lots: list[OpenLot] = []
    units_by_key: dict[tuple[int, int], Decimal] = {}
    cp_out: dict[tuple[int, int], list[tuple[Decimal, Decimal, None, Decimal, Decimal]]] = {}

    for key, evs in sorted(by_key.items()):
        aid, iid = key
        inst = ledger.instruments[iid]
        eligible = inst.effective_kind in ("equity", "etf")
        by_day: dict[date, list[LedgerEvent]] = {}
        for ev in evs:
            by_day.setdefault(ev.trade_date, []).append(ev)

        lots: list[OpenLot] = []
        cp_list: list[tuple[Decimal, Decimal, None, Decimal, Decimal]] = []
        for day in all_dates:
            day_evs = by_day.get(day, [])
            buys = sorted((e for e in day_evs if e.event_type == "BUY"), key=fill_sort_key)
            sells = sorted((e for e in day_evs if e.event_type == "SELL"), key=fill_sort_key)
            buy_remainder: dict[int, tuple[Decimal, Decimal, Decimal, Decimal]] = {}
            sell_remainder: dict[int, tuple[Decimal, Decimal, Decimal, Decimal]] = {}

            if eligible and buys and sells:
                total_b = sum((abs(e.quantity) for e in buys), ZERO)
                total_s = sum((abs(e.quantity) for e in sells), ZERO)
                match_qty = min(total_b, total_s)
                if match_qty > ZERO:
                    b_match: dict[int, Decimal] = {}
                    rem = match_qty
                    for e in buys:
                        take = min(abs(e.quantity), rem)
                        if take > ZERO:
                            b_match[e.id] = take
                        rem -= take
                        if rem <= ZERO:
                            break
                    s_match: dict[int, Decimal] = {}
                    rem = match_qty
                    for e in sells:
                        take = min(abs(e.quantity), rem)
                        if take > ZERO:
                            s_match[e.id] = take
                        rem -= take
                        if rem <= ZERO:
                            break
                    b_ids = [e.id for e in buys if e.id in b_match]
                    s_ids = [e.id for e in sells if e.id in s_match]
                    b_by_id = {e.id: e for e in buys}
                    s_by_id = {e.id: e for e in sells}
                    pairs: list[tuple[LedgerEvent, LedgerEvent, Decimal]] = []
                    bi = si = 0
                    b_left = b_match[b_ids[0]]
                    s_left = s_match[s_ids[0]]
                    while bi < len(b_ids) and si < len(s_ids):
                        q = min(b_left, s_left)
                        pairs.append((b_by_id[b_ids[bi]], s_by_id[s_ids[si]], q))
                        b_left -= q
                        s_left -= q
                        if b_left == ZERO:
                            bi += 1
                            if bi < len(b_ids):
                                b_left = b_match[b_ids[bi]]
                        if s_left == ZERO:
                            si += 1
                            if si < len(s_ids):
                                s_left = s_match[s_ids[si]]

                    b_alloc, buy_remainder = _model_side_allocations(pairs, buys, "buy")
                    s_alloc, sell_remainder = _model_side_allocations(pairs, sells, "sell")
                    for idx, (b_ev, s_ev, q) in enumerate(pairs):
                        bq, ba, bf, bstt = b_alloc[idx]
                        sq, sa, sf, sstt = s_alloc[idx]
                        assert bq == sq == q
                        spec.append((
                            b_ev.id, s_ev.id, aid, iid, day, q,
                            ba, bf, bstt, sa, sf, sstt,
                        ))

            for ev in buys:
                if ev.id in buy_remainder:
                    qty, amount, fees, _stt = buy_remainder[ev.id]
                else:
                    qty, amount, fees = abs(ev.quantity), ev.amount, ev.fees
                if qty <= ZERO:
                    continue
                lots.append(
                    OpenLot(
                        lot_id=ev.id,
                        account_id=aid,
                        instrument_id=iid,
                        owner_pan=ledger.accounts[aid].owner_pan,
                        acq_date=day,
                        event_type=ev.event_type,
                        original_units=qty,
                        remaining_units=qty,
                        unit_cost=amount / qty,
                        remaining_cost=amount,
                        remaining_fees=fees,
                    )
                )
            for ev in sells:
                if ev.id in sell_remainder:
                    qty, amount, fees, stt = sell_remainder[ev.id]
                else:
                    qty = abs(ev.quantity)
                    amount = ev.amount
                    fees = ev.fees
                    stt = Decimal(str(ev.detail.get("stt", "0")))
                if qty <= ZERO:
                    continue
                total_qty = qty
                sale_rem = amount
                fee_rem = fees
                stt_rem = stt
                while qty > ZERO and lots:
                    lot = lots[0]
                    take = min(qty, lot.remaining_units)
                    if take == lot.remaining_units:
                        cost = lot.remaining_cost
                        acq_fee = lot.remaining_fees
                        lots.pop(0)
                    else:
                        frac = take / lot.remaining_units
                        cost = lot.remaining_cost * frac
                        acq_fee = lot.remaining_fees * frac
                        lot.remaining_units -= take
                        lot.remaining_cost -= cost
                        lot.remaining_fees -= acq_fee
                    if take == qty:
                        slice_sale, slice_fee, slice_stt = sale_rem, fee_rem, stt_rem
                    else:
                        frac = take / total_qty
                        slice_sale = amount * frac
                        slice_fee = fees * frac
                        slice_stt = stt * frac
                        sale_rem -= slice_sale
                        fee_rem -= slice_fee
                        stt_rem -= slice_stt
                    closed.append((
                        ev.id, ev.event_type, lot.lot_id, aid, iid,
                        lot.acq_date, day, take, cost, acq_fee,
                        slice_sale, slice_fee, slice_stt,
                    ))
                    qty -= take
                if qty > ZERO:
                    unmatched.append((aid, iid, day, qty, ev.id, ev.event_type, True, True))

            units = sum((lot.remaining_units for lot in lots), ZERO)
            cost = sum((lot.remaining_cost + lot.remaining_fees for lot in lots), ZERO)
            known = sum((lot.remaining_cost + lot.remaining_fees for lot in lots if lot.cost_known), ZERO)
            cp_list.append((units, cost, None, known, ZERO))

        open_lots.extend(lot for lot in lots if lot.remaining_units > ZERO)
        units_by_key[key] = sum((lot.remaining_units for lot in lots), ZERO)
        cp_out[key] = cp_list

    return spec, closed, unmatched, open_lots, units_by_key, cp_out

@pytest.mark.parametrize("seed", range(40))
def test_randomized_portfolios_match_independent_model(seed: int) -> None:
    rng = random.Random(seed)
    pans = ["ABCDE1234F", "FGHIJ5678K", "PQRST6789K", "ZZZZZ9999Z"]
    accounts = [
        Account(i + 1, "demat", "TestBroker", f"TB-{i + 1}", pans[i], "single", None, "active", None)
        for i in range(4)
    ]
    instruments = [
        Instrument(1, "equity", "INE900A01011", None, "EQ1", "NSE", "Equity One", None, "Equity", None, None, None, None, None, None, "INR", {}),
        Instrument(2, "etf", "INF900A01012", None, "ETF1", "NSE", "ETF One", None, "Equity", None, None, None, None, None, None, "INR", {}),
        Instrument(3, "mutual_fund", "INF900A01013", None, None, None, "Fund One", None, "Equity", None, None, None, None, None, None, "INR", {}),
        Instrument(4, "sgb", "IN0020250114", None, None, None, "SGB One", None, None, None, None, None, None, None, None, "INR", {}),
    ]
    days = [date(2025, 4, 1) + timedelta(days=k * 3) for k in range(7)]
    events: list[LedgerEvent] = []
    next_id = 1

    def add(ev_type: str, aid: int, iid: int, day: date, qty: Decimal, price: Decimal, fees: Decimal, stt: Decimal, exec_time: str | None) -> None:
        nonlocal next_id
        amount = (qty * price).quantize(MONEY)
        detail: dict[str, Any] = {}
        if exec_time:
            detail["order_execution_time"] = exec_time
        if stt:
            detail["stt"] = str(stt)
        events.append(
            LedgerEvent(
                id=next_id, event_type=ev_type, account_id=aid, instrument_id=iid,
                trade_date=day, settle_date=None, quantity=qty, price=price, amount=amount,
                fees=fees, currency="INR", related_event_id=None, source_kind="manual",
                import_file_id=None, dedup_key=f"k{next_id}", occurrence_index=0, detail=detail,
            )
        )
        next_id += 1

    # Initial inventory for each account/instrument.
    for aid in range(1, 5):
        for iid in range(1, 5):
            if rng.random() < 0.7:
                qty = Decimal(rng.randint(5, 40))
                add("BUY", aid, iid, days[0], qty, Decimal(rng.randint(50, 300)), Decimal(rng.randint(0, 20)) / 10, ZERO, None)
    # Random same-day and cross-day fills.
    for day in days[1:]:
        for aid in range(1, 5):
            for iid in range(1, 5):
                for _ in range(rng.randint(0, 4)):
                    ev_type = rng.choice(("BUY", "SELL"))
                    qty = Decimal(rng.randint(1, 15))
                    price = Decimal(rng.randint(40, 350))
                    fees = Decimal(rng.randint(0, 30)) / 10
                    stt = Decimal(rng.randint(0, 12)) / 10 if ev_type == "SELL" else ZERO
                    exec_time = rng.choice(("09:15:00", "10:00:00", "09:15:00", "14:30:00"))
                    add(ev_type, aid, iid, day, qty, price, fees, stt, exec_time)
    rng.shuffle(events)
    ledger = Ledger(
        as_of=days[-1],
        pans={},
        accounts={a.id: a for a in accounts},
        instruments={i.id: i for i in instruments},
        events=events,
        corporate_actions={},
        prices_by_inst={},
        scheme_classes={},
        nav_2018={},
        snapshots=[],
        mf_holdings={},
        import_latest_dates={},
    )

    spec_expected, closed_expected, unmatched_expected, lots_expected, units_expected, cp_expected = _model_replay(ledger)
    rep = replay_lots(ledger)
    got_spec = sorted(
        (
            m.buy_event_id, m.sell_event_id, m.account_id, m.instrument_id, m.trade_date,
            m.units, m.buy_amount, m.buy_fees, m.buy_stt, m.sale_amount, m.sale_fees, m.sale_stt,
        )
        for m in rep.speculative_matches
    )
    assert got_spec == sorted(spec_expected)
    got_closed = sorted(
        (
            m.sell_event_id, m.sell_event_type, m.lot_id, m.account_id, m.instrument_id,
            m.acq_date, m.sell_date, m.units, m.cost_amount, m.allocated_acq_fees,
            m.sale_amount, m.allocated_sell_fees, m.stt,
        )
        for m in rep.closed_matches
    )
    assert got_closed == sorted(closed_expected)
    got_unmatched = sorted(
        (u.account_id, u.instrument_id, u.date, u.units, u.event_id, u.event_type, u.taxable, u.sale_price_known)
        for u in rep.unmatched_disposals
    )
    assert got_unmatched == sorted(unmatched_expected)
    got_units = {k: v for k, v in rep.units_by_acc_inst.items() if v != ZERO}
    exp_units = {k: v for k, v in units_expected.items() if v != ZERO}
    assert got_units == exp_units

    got_lots = sorted(
        (
            lot.lot_id, lot.account_id, lot.instrument_id, lot.acq_date, lot.original_units,
            lot.remaining_units, lot.remaining_cost, lot.remaining_fees,
        )
        for lot in rep.open_lots
        if lot.remaining_units > ZERO
    )
    expected_lots = sorted(
        (
            lot.lot_id, lot.account_id, lot.instrument_id, lot.acq_date, lot.original_units,
            lot.remaining_units, lot.remaining_cost, lot.remaining_fees,
        )
        for lot in lots_expected
    )
    assert got_lots == expected_lots

    # Checkpoints equal the independent model's state at every event date.
    dates = sorted({ev.trade_date for ev in events})
    cps = replay_checkpoints(ledger, dates)
    assert set(cps) == set(cp_expected)
    for key, expected_list in cp_expected.items():
        assert cps[key] == expected_list
    for i, d in enumerate(dates):
        rep_d = replay_lots(ledger, as_of=d)
        for key, expected_list in cp_expected.items():
            lots_d = [
                lot
                for lot in rep_d.open_lots
                if (lot.account_id, lot.instrument_id) == key and lot.remaining_units > ZERO
            ]
            assert expected_list[i][0] == sum((lot.remaining_units for lot in lots_d), ZERO)
            assert expected_list[i][1] == sum(
                (lot.remaining_cost + lot.remaining_fees for lot in lots_d), ZERO
            )
    assert rep.units_by_acc_inst.keys() == units_expected.keys()
