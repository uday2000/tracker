"""Bonus stripping (s.94(8) / s.175(9)-(10), issue #62).

Every expected figure below is worked out by hand from docs/tax-rules.md#bonus-stripping.
All PANs, names, accounts and prices are made up.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from chavanni.core.analytics.returns import portfolio_totals, twr_and_series
from chavanni.core.db.connect import write_tx
from chavanni.core.ledger.engine import compute_holdings, load_ledger, replay_lots
from chavanni.core.ledger.quality import (
    gains_report_quality,
    holding_quality,
    incomplete_row_quality,
    lot_quality,
    realized_row_quality,
)
from chavanni.core.tax.bonus_stripping import harvest_loss_ignored_note
from chavanni.core.tax.gains import (
    export_schedule_112a_csv,
    realized_gains,
    tax_harvesting,
)
from tests.support.corporate_action_world import PAN_A, World

D = Decimal

@pytest.fixture
def world(tmp_path: Path):
    w = World(tmp_path)
    yield w
    w.conn.close()

def _action(
    w: World,
    inst: int,
    *,
    ex: str,
    record: str | None = None,
    allotment: str | None = None,
    kind: str = "BONUS",
    num: str = "1",
    den: str = "1",
) -> int:
    with write_tx(w.conn):
        return int(
            w.conn.execute(
                """
                INSERT INTO corporate_actions (
                    instrument_id, action_kind, ex_date, record_date, allotment_date,
                    ratio_num, ratio_den, source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', '2026-01-01')
                """,
                (inst, kind, ex, record, allotment, num, den),
            ).lastrowid
        )

def _gains(w: World, fy: str, as_of: date) -> Any:
    return realized_gains(load_ledger(w.conn, as_of=as_of), fy, PAN_A)

def _price(w: World, inst: int, px: str, on: str) -> None:
    w.price(inst, px, on=on)

# ---------------------------------------------------------------------------------------
# 1. The issue's example: loss ignored, bonus cost becomes 10,000; a later sale uses it
# ---------------------------------------------------------------------------------------

def test_example_ignores_the_loss_and_moves_it_to_the_bonus_shares(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")

    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    rep = replay_lots(ledger)
    (bonus,) = [lot for lot in rep.open_lots if lot.instrument_id == inst]
    assert bonus.event_type == "BONUS" and bonus.remaining_units == D(100)
    # Paid cost is nil; the ignored loss of 10,000 becomes the bonus lot's tax cost.
    assert bonus.remaining_cost == D("10000")
    assert bonus.unit_cost == D("100")
    assert bonus.bonus_stripping_adjustment == D("10000")

    gains = realized_gains(ledger, "2025-26", PAN_A)
    assert len(gains.rows) == 1
    row = gains.rows[0]
    assert row.actual_cost == D("20000.00")
    assert row.sale_consideration == D("10000.00")
    assert row.gain == D("0.00")
    assert row.bonus_stripping_loss_ignored == D("10000.00")
    assert row.bonus_stripping_cost_adjustment == D("0.00")
    assert row.rule_note is not None and row.rule_note.startswith("Not verified")
    assert "10,000" in row.rule_note or "10000" in row.rule_note
    assert gains.stcg_111a_gain == D("0.00")
    assert gains.ltcg_112a_gain == D("0.00")

def test_a_later_sale_of_the_bonus_shares_uses_the_10000_cost(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    world.sell(world.acc_a, inst, "2025-08-01", "100", "15000")

    gains = _gains(world, "2025-26", date(2025, 8, 2))
    assert [(r.sell_date, r.gain) for r in gains.rows] == [
        (date(2025, 7, 1), D("0.00")),
        (date(2025, 8, 1), D("5000.00")),
    ]
    bonus_sale = gains.rows[1]
    assert bonus_sale.actual_cost == D("10000.00")
    assert bonus_sale.bonus_stripping_cost_adjustment == D("10000.00")
    assert bonus_sale.bonus_stripping_loss_ignored == D("0.00")
    assert bonus_sale.rule_note is not None and bonus_sale.rule_note.startswith("Not verified")
    assert gains.stcg_111a_gain == D("5000.00")

# ---------------------------------------------------------------------------------------
# 2-4. Applicability by year and asset kind (Done when)
# ---------------------------------------------------------------------------------------

def test_share_sale_in_fy_2021_22_is_not_stripped(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2021-05-10", "100", "20000")
    _action(world, inst, ex="2021-06-01", record="2021-06-01")
    world.sell(world.acc_a, inst, "2021-07-01", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2021, 7, 2))
    gains = realized_gains(ledger, "2021-22", PAN_A)
    (row,) = gains.rows
    assert row.gain == D("-10000.00")
    assert row.bonus_stripping_loss_ignored == D("0.00")
    (bonus,) = [lot for lot in replay_lots(ledger).open_lots if lot.instrument_id == inst]
    assert bonus.remaining_cost == D(0) and bonus.bonus_stripping_adjustment == D(0)
    assert row.rule_note is None

def test_share_sale_in_fy_2022_23_is_stripped(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2022-05-10", "100", "20000")
    _action(world, inst, ex="2022-06-01", record="2022-06-01")
    world.sell(world.acc_a, inst, "2022-07-01", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2022, 7, 2))
    gains = realized_gains(ledger, "2022-23", PAN_A)
    (row,) = gains.rows
    assert row.gain == D("0.00")
    assert row.bonus_stripping_loss_ignored == D("10000.00")
    (bonus,) = [lot for lot in replay_lots(ledger).open_lots if lot.instrument_id == inst]
    assert bonus.remaining_cost == D("10000") and bonus.bonus_stripping_adjustment == D("10000")

def test_unit_sale_in_fy_2021_22_is_stripped(world: World) -> None:
    inst = world.instrument("mutual_fund", "Beta Fund", "INF000B01012")
    world.buy(world.acc_a, inst, "2021-05-10", "100", "20000")
    _action(world, inst, ex="2021-06-01", record="2021-06-01")
    world.sell(world.acc_a, inst, "2021-07-01", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2021, 7, 2))
    gains = realized_gains(ledger, "2021-22", PAN_A)
    (row,) = gains.rows
    assert row.gain == D("0.00") and row.bonus_stripping_loss_ignored == D("10000.00")
    (bonus,) = [lot for lot in replay_lots(ledger).open_lots if lot.instrument_id == inst]
    assert bonus.remaining_units == D(100) and bonus.remaining_cost == D("10000")

# ---------------------------------------------------------------------------------------
# 5-6. Both sides of the 9-month and 3-month limits (inclusive boundary chosen)
# ---------------------------------------------------------------------------------------

def test_sale_exactly_nine_months_after_record_date_is_stripped(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2026-03-01", "100", "10000")
    gains = _gains(world, "2025-26", date(2026, 3, 2))
    (row,) = gains.rows
    assert row.gain == D("0.00") and row.bonus_stripping_loss_ignored == D("10000.00")

def test_sale_one_day_after_nine_months_is_not_stripped(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2026-03-02", "100", "10000")
    gains = _gains(world, "2025-26", date(2026, 3, 3))
    (row,) = gains.rows
    assert row.gain == D("-10000.00") and row.bonus_stripping_loss_ignored == D("0.00")
    (bonus,) = [lot for lot in replay_lots(load_ledger(world.conn, as_of=date(2026, 3, 3))).open_lots if lot.instrument_id == inst]
    assert bonus.remaining_cost == D(0)

def test_buy_exactly_three_months_before_record_date_is_stripped(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-03-01", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    gains = _gains(world, "2025-26", date(2025, 7, 2))
    (row,) = gains.rows
    assert row.gain == D("0.00") and row.bonus_stripping_loss_ignored == D("10000.00")

def test_buy_one_day_before_the_three_month_window_is_not_stripped(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-02-28", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    gains = _gains(world, "2025-26", date(2025, 7, 2))
    (row,) = gains.rows
    assert row.gain == D("-10000.00") and row.bonus_stripping_loss_ignored == D("0.00")
    (bonus,) = [lot for lot in replay_lots(load_ledger(world.conn, as_of=date(2025, 7, 2))).open_lots if lot.instrument_id == inst]
    assert bonus.remaining_cost == D(0)

def test_record_date_not_ex_date_drives_the_three_month_window(world: World) -> None:
    inst = world.instrument()
    # 5 Mar is within 3 months before record date 1 Jun, but not before ex-date 10 Jun (10 Mar).
    world.buy(world.acc_a, inst, "2025-03-05", "100", "20000")
    _action(world, inst, ex="2025-06-10", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    gains = _gains(world, "2025-26", date(2025, 7, 2))
    (row,) = gains.rows
    assert row.gain == D("0.00") and row.bonus_stripping_loss_ignored == D("10000.00")
    assert row.rule_note is not None and "2025-06-01" in row.rule_note

def test_without_a_record_date_the_row_says_the_ex_date_was_used(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    gains = _gains(world, "2025-26", date(2025, 7, 2))
    (row,) = gains.rows
    assert row.gain == D("0.00") and row.bonus_stripping_loss_ignored == D("10000.00")
    assert row.rule_note is not None
    lower = row.rule_note.lower()
    assert "ex-date" in lower and "no record date" in lower

# ---------------------------------------------------------------------------------------
# 7. Intraday (speculative) loss is not a lot loss and is not stripped
# ---------------------------------------------------------------------------------------

def test_an_intraday_loss_is_not_stripped_or_added_to_the_bonus_cost(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.buy(world.acc_a, inst, "2025-07-01", "100", "20000")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")

    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    rep = replay_lots(ledger)
    assert rep.closed_matches == []
    (spec,) = rep.speculative_matches
    assert spec.units == D(100)
    gains = realized_gains(ledger, "2025-26", PAN_A)
    assert gains.rows == []
    assert len(gains.speculative_rows) == 1
    assert gains.speculative_rows[0].gain == D("-10000.00")
    bonus_lots = [
        lot for lot in rep.open_lots
        if lot.instrument_id == inst and lot.event_type == "BONUS"
    ]
    (bonus,) = bonus_lots
    assert bonus.remaining_cost == D(0) and bonus.bonus_stripping_adjustment == D(0)

# ---------------------------------------------------------------------------------------
# 8. Unknown cost or purchase date stays unknown: no invented loss or adjustment
# ---------------------------------------------------------------------------------------

def test_unknown_cost_sale_stays_unknown_and_does_not_adjust_the_bonus(world: World) -> None:
    inst = world.instrument()
    world.event(
        world.acc_a,
        inst,
        "OPENING_LOT",
        "2025-05-10",
        "100",
        "20000",
        detail={"cost_known": False, "acquired_known": False},
    )
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    assert gains.rows == []
    (incomplete,) = gains.incomplete_rows
    assert incomplete.status == "needs_cost_and_purchase_date"
    (bonus,) = [lot for lot in replay_lots(ledger).open_lots if lot.instrument_id == inst]
    assert bonus.remaining_cost == D(0) and bonus.bonus_stripping_adjustment == D(0)

def test_unknown_purchase_date_sale_stays_unknown_and_does_not_adjust_the_bonus(
    world: World,
) -> None:
    inst = world.instrument()
    world.event(
        world.acc_a,
        inst,
        "OPENING_LOT",
        "2025-05-10",
        "100",
        "20000",
        detail={"acquired_known": False},
    )
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    assert gains.rows == []
    (incomplete,) = gains.incomplete_rows
    assert incomplete.status == "needs_purchase_date"
    (bonus,) = [lot for lot in replay_lots(ledger).open_lots if lot.instrument_id == inst]
    assert bonus.remaining_cost == D(0) and bonus.bonus_stripping_adjustment == D(0)

# ---------------------------------------------------------------------------------------
# 9. Split or consolidation between the dates: scales both sides, still Not verified
# ---------------------------------------------------------------------------------------

def test_a_split_between_record_date_and_sale_scales_original_and_bonus_units(
    world: World,
) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    _action(world, inst, ex="2025-06-15", kind="SPLIT", num="5", den="1")
    world.sell(world.acc_a, inst, "2025-07-01", "500", "10000")

    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    (row,) = gains.rows
    assert row.units == D("500.0000")
    assert row.actual_cost == D("20000.00")
    assert row.sale_consideration == D("10000.00")
    assert row.gain == D("0.00") and row.bonus_stripping_loss_ignored == D("10000.00")
    assert row.rule_note is not None and "Not verified" in row.rule_note
    (bonus,) = [lot for lot in replay_lots(ledger).open_lots if lot.instrument_id == inst]
    assert bonus.remaining_units == D(500)
    assert bonus.remaining_cost == D("10000")
    assert bonus.unit_cost == D("20")
    assert bonus.bonus_stripping_adjustment == D("10000")

def test_a_consolidation_between_record_date_and_sale_scales_both_sides(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    _action(world, inst, ex="2025-06-15", kind="SPLIT", num="1", den="2")
    world.sell(world.acc_a, inst, "2025-07-01", "50", "5000")

    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    (row,) = gains.rows
    assert row.actual_cost == D("20000.00")
    assert row.sale_consideration == D("5000.00")
    assert row.gain == D("0.00") and row.bonus_stripping_loss_ignored == D("15000.00")
    (bonus,) = [lot for lot in replay_lots(ledger).open_lots if lot.instrument_id == inst]
    assert bonus.remaining_units == D(50)
    assert bonus.remaining_cost == D("15000")
    assert bonus.unit_cost == D("300")

# ---------------------------------------------------------------------------------------
# 10. Partial sale: only the sold slice's loss is ignored; adjustment goes to all bonus units
# ---------------------------------------------------------------------------------------

def test_partial_sale_ignores_only_its_loss_and_spreads_it_over_all_bonus_units(
    world: World,
) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "200", "40000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    (row,) = gains.rows
    assert row.units == D("100.0000")
    assert row.gain == D("0.00") and row.bonus_stripping_loss_ignored == D("10000.00")
    lots = sorted(replay_lots(ledger).open_lots, key=lambda lot: lot.event_type)
    (bonus,) = [lot for lot in lots if lot.event_type == "BONUS"]
    (original,) = [lot for lot in lots if lot.event_type == "BUY"]
    assert bonus.remaining_units == D(200) and bonus.remaining_cost == D("10000")
    assert bonus.unit_cost == D(50) and bonus.bonus_stripping_adjustment == D("10000")
    assert original.remaining_units == D(100) and original.remaining_cost == D("20000")
    assert original.bonus_stripping_adjustment == D(0)

# ---------------------------------------------------------------------------------------
# 11. Two bonuses close together: the ignored loss is added once, to the earliest action
# ---------------------------------------------------------------------------------------

def test_two_bonuses_close_together_add_the_ignored_loss_once_to_the_earliest_bonus(
    world: World,
) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    _action(world, inst, ex="2025-07-01", record="2025-07-01")
    world.sell(world.acc_a, inst, "2025-07-15", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2025, 8, 1))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    (row,) = gains.rows
    assert row.gain == D("0.00") and row.bonus_stripping_loss_ignored == D("10000.00")
    bonus_lots = sorted(
        [lot for lot in replay_lots(ledger).open_lots if lot.instrument_id == inst],
        key=lambda lot: lot.acq_date,
    )
    assert [(lot.acq_date, lot.remaining_units, lot.remaining_cost) for lot in bonus_lots] == [
        (date(2025, 6, 1), D(100), D("10000")),
        (date(2025, 7, 1), D(200), D(0)),
    ]

# ---------------------------------------------------------------------------------------
# 12. A bonus on bonus units: the earlier adjustment reaches the later sale and the later bonus
# ---------------------------------------------------------------------------------------

def test_bonus_on_bonus_units_carries_the_adjustment_and_can_itself_be_stripped(
    world: World,
) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")  # bonus A: 100 units
    _action(world, inst, ex="2025-06-15", record="2025-06-15")  # bonus B: 200 units (orig + A)
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")  # original: loss 10,000 -> A
    world.sell(world.acc_a, inst, "2025-07-10", "100", "5000")  # bonus A: cost 10,000 -> loss 5,000 -> B

    ledger = load_ledger(world.conn, as_of=date(2025, 8, 1))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    assert len(gains.rows) == 2
    first, second = gains.rows
    assert first.gain == D("0.00") and first.bonus_stripping_loss_ignored == D("10000.00")
    assert second.actual_cost == D("10000.00")
    assert second.sale_consideration == D("5000.00")
    assert second.gain == D("0.00") and second.bonus_stripping_loss_ignored == D("5000.00")
    assert second.bonus_stripping_cost_adjustment == D("10000.00")
    (bonus_b,) = [lot for lot in replay_lots(ledger).open_lots if lot.instrument_id == inst]
    assert bonus_b.event_type == "BONUS" and bonus_b.acq_date == date(2025, 6, 15)
    assert bonus_b.remaining_units == D(200)
    assert bonus_b.remaining_cost == D("5000") and bonus_b.unit_cost == D("25")
    assert bonus_b.bonus_stripping_adjustment == D("5000")

# ---------------------------------------------------------------------------------------
# 13. Sale between record date and allotment date counts as still holding the due bonus units
# ---------------------------------------------------------------------------------------

def test_sale_between_record_and_allotment_counts_the_due_bonus_as_held(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01", allotment="2025-06-10")
    world.sell(world.acc_a, inst, "2025-06-05", "100", "10000")

    before = load_ledger(world.conn, as_of=date(2025, 6, 6))
    gains_before = realized_gains(before, "2025-26", PAN_A)
    (row_before,) = gains_before.rows
    assert row_before.gain == D("0.00") and row_before.bonus_stripping_loss_ignored == D("10000.00")
    assert row_before.rule_note is not None and "Not verified" in row_before.rule_note
    (pending,) = replay_lots(before).pending_bonus_credits
    assert pending.credited_units == D(100)
    assert pending.bonus_stripping_adjustment == D("10000")

    after = load_ledger(world.conn, as_of=date(2025, 6, 15))
    (bonus,) = [lot for lot in replay_lots(after).open_lots if lot.instrument_id == inst]
    assert bonus.acq_date == date(2025, 6, 10)
    assert bonus.remaining_units == D(100)
    assert bonus.remaining_cost == D("10000")
    assert bonus.bonus_stripping_adjustment == D("10000")

# ---------------------------------------------------------------------------------------
# 14. Harvesting must not suggest a loss this rule would ignore
# ---------------------------------------------------------------------------------------

def test_harvesting_does_not_suggest_a_loss_the_rule_would_ignore(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    _price(world, inst, "100", "2025-07-15")
    gainer = world.instrument(name="Gainer", isin="INE000A01012")
    world.buy(world.acc_a, gainer, "2024-01-01", "100", "100000")
    world.sell(world.acc_a, gainer, "2025-06-15", "100", "300000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 15))
    monkeypatch.setattr(
        "chavanni.core.clock.now_utc",
        lambda: datetime(2025, 7, 15, 6, 0, tzinfo=UTC),
    )
    harvest = tax_harvesting(ledger, "2025-26", PAN_A)
    assert harvest.loss_suggestions == []
    (entry,) = [e for e in harvest.left_out if e.instrument_id == inst]
    assert any(
        r.code == "bonus_stripping"
        and "ignored under s.94(8)" in r.message
        and "record date 2025-06-01" in r.message
        for r in entry.reasons
    ), entry.reasons

    # One day after the 9-month limit the same loss would no longer be ignored.
    _price(world, inst, "100", "2026-03-02")
    later = load_ledger(world.conn, as_of=date(2026, 3, 2))
    monkeypatch.setattr(
        "chavanni.core.clock.now_utc",
        lambda: datetime(2026, 3, 2, 6, 0, tzinfo=UTC),
    )
    harvest_later = tax_harvesting(later, "2025-26", PAN_A)
    (suggestion,) = harvest_later.loss_suggestions
    assert suggestion.instrument_id == inst
    assert suggestion.units == D(100)
    assert suggestion.total_gain == D("-10000.00")

# ---------------------------------------------------------------------------------------
# 15. The tax adjustment does not change XIRR, TWR, net worth, invested or paid cost basis
# ---------------------------------------------------------------------------------------

def _metric_world(tmp_path: Path, name: str, record: str) -> World:
    sub = tmp_path / name
    sub.mkdir()
    w = World(sub)
    inst = w.instrument()
    w.buy(w.acc_a, inst, "2025-05-10", "100", "20000")
    _action(w, inst, ex="2025-06-01", record=record)
    w.sell(w.acc_a, inst, "2025-07-01", "100", "10000")
    _price(w, inst, "120", "2025-12-09")
    return w
def test_record_date_flows_through_preview_save_edit_and_history(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    monkeypatch.setattr("chavanni.core.clock.now_utc", lambda: fixed)
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    origin = {"Origin": "https://localhost"}
    with world.client() as client:
        body = {
            "instrument_id": inst,
            "action_kind": "BONUS",
            "ex_date": "2025-06-01",
            "record_date": "2025-06-01",
            "ratio_num": "1",
            "ratio_den": "1",
        }
        preview = client.post("/api/corporate-actions/preview", json=body, headers=origin)
        assert preview.status_code == 200, preview.text
        p = preview.json()
        assert p["record_date"] == "2025-06-01"
        assert "record date" in p["record_date_note"].lower()

        saved = client.post("/api/corporate-actions", json=body, headers=origin)
        assert saved.status_code == 200, saved.text
        new_id = saved.json()["id"]
        detail = client.get(f"/api/holdings/{inst}").json()
        (ca,) = detail["corporate_actions"]
        assert ca["record_date"] == "2025-06-01"
        assert "record date" in ca["record_date_note"].lower()

        edited = client.put(
            f"/api/corporate-actions/{new_id}",
            json={
                "ex_date": "2025-06-01",
                "record_date": "2025-06-02",
                "allotment_date": None,
                "ratio_num": "1",
                "ratio_den": "1",
            },
            headers=origin,
        )
        assert edited.status_code == 200, edited.text
        history = client.get(
            f"/api/corporate-actions?instrument_id={inst}&include_history=true"
        ).json()
        assert [(a["status"], a["record_date"]) for a in history] == [
            ("live", "2025-06-02"),
            ("edited", "2025-06-01"),
        ]
def test_ignored_loss_is_spread_over_bonus_lots_across_accounts_in_proportion(world: World) -> None:
    inst = world.instrument()
    other = world.account(PAN_A, "A2")
    # Both accounts hold 100 on the record date, so each gets 100 bonus shares.
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    world.buy(other, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    (row,) = gains.rows
    assert row.gain == D("0.00") and row.bonus_stripping_loss_ignored == D("10000.00")
    bonus = sorted(
        [lot for lot in replay_lots(ledger).open_lots if lot.event_type == "BONUS"],
        key=lambda lot: lot.account_id,
    )
    assert [(lot.account_id, lot.remaining_units, lot.remaining_cost) for lot in bonus] == [
        (world.acc_a, D(100), D("5000")),
        (other, D(100), D("5000")),
    ]
    assert sum((lot.bonus_stripping_adjustment for lot in bonus), D(0)) == D("10000")

# ---------------------------------------------------------------------------------------
# 19. Per person across all accounts: the bonus may sit in another account of the PAN
# ---------------------------------------------------------------------------------------

def test_the_bonus_held_in_another_account_of_the_same_pan_is_looked_at(world: World) -> None:
    inst = world.instrument()
    other = world.account(PAN_A, "A2")
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    # Move the original shares to the second account after the record date, leaving the bonus in
    # the first account; selling the originals in the second account still triggers the rule.
    world.event(world.acc_a, inst, "TRANSFER_OUT", "2025-06-10", "100", "20000")
    world.event(
        other,
        inst,
        "TRANSFER_IN",
        "2025-06-11",
        "100",
        "20000",
        detail={"original_acq_date": "2025-05-10"},
    )
    world.sell(other, inst, "2025-07-01", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    (row,) = gains.rows
    assert row.gain == D("0.00") and row.bonus_stripping_loss_ignored == D("10000.00")
    (bonus,) = [lot for lot in replay_lots(ledger).open_lots if lot.event_type == "BONUS"]
    assert bonus.account_id == world.acc_a
    assert bonus.remaining_cost == D("10000")
    assert bonus.bonus_stripping_adjustment == D("10000")

def test_an_invalid_record_date_is_refused_and_writes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    monkeypatch.setattr("chavanni.core.clock.now_utc", lambda: fixed)
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    origin = {"Origin": "https://localhost"}
    body = {
        "instrument_id": inst,
        "action_kind": "BONUS",
        "ex_date": "2025-06-10",
        "record_date": "nonsense",
        "ratio_num": "1",
        "ratio_den": "1",
    }
    before = [dict(r) for r in world.conn.execute("SELECT * FROM corporate_actions ORDER BY id")]
    with world.client() as client:
        assert client.post("/api/corporate-actions", json=body, headers=origin).status_code == 400
        assert client.post("/api/corporate-actions/preview", json=body, headers=origin).status_code == 400
    after = [dict(r) for r in world.conn.execute("SELECT * FROM corporate_actions ORDER BY id")]
    assert after == before

# ---------------------------------------------------------------------------------------
# Fix round: Review A and Review B findings (PR #123)
# ---------------------------------------------------------------------------------------

def test_a_demerger_after_the_sale_scales_the_bonus_cost_and_added_loss(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    _action(
        world,
        inst,
        ex="2025-08-01",
        kind="DEMERGER",
        num="1",
        den="1",
    )
    with write_tx(world.conn):
        world.conn.execute(
            "UPDATE corporate_actions SET detail = ? WHERE action_kind = 'DEMERGER'",
            ('{"retained_cost_pct": "60"}',),
        )
    world.sell(world.acc_a, inst, "2026-07-01", "100", "15000")
    ledger = load_ledger(world.conn, as_of=date(2026, 7, 2))
    gains = realized_gains(ledger, "2026-27", PAN_A)
    (row,) = gains.rows
    assert row.cost_of_acquisition == D("6000.00")
    assert row.gain == D("9000.00")
    assert row.section == "112A" and row.term == "LTCG"
    assert row.bonus_stripping_cost_adjustment == D("6000.00")

def test_a_demerger_after_the_sale_reduces_the_lot_to_6000(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    with write_tx(world.conn):
        cid = world.conn.execute(
            "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, ratio_den, detail, source, created_at) "
            "VALUES (?, 'DEMERGER', '2025-08-01', '1', '1', '{\"retained_cost_pct\": \"60\"}', 'manual', '2026-01-01')",
            (inst,),
        ).lastrowid
    ledger = load_ledger(world.conn, as_of=date(2025, 9, 2))
    (lot,) = replay_lots(ledger).open_lots
    assert lot.remaining_cost == D("6000")
    assert lot.bonus_stripping_adjustment == D("6000")
    assert lot.bonus_stripping_note is not None
    assert "6,000.00" in lot.bonus_stripping_note
    assert "10,000.00" not in lot.bonus_stripping_note
    world.sell(world.acc_a, inst, "2025-09-01", "100", "6000")
    gains = realized_gains(load_ledger(world.conn, as_of=date(2025, 9, 2)), "2025-26", PAN_A)
    rows = [r for r in gains.rows if r.sell_date == date(2025, 9, 1)]
    (bonus_row,) = rows
    assert bonus_row.cost_of_acquisition == D("6000.00")
    assert bonus_row.gain == D("0.00")
    assert cid > 0

def test_one_sale_of_150_only_gives_the_loss_to_the_50_bonus_units_still_held(
    world: World,
) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "150", "15000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    assert len(gains.rows) == 2
    original = next(r for r in gains.rows if r.actual_cost == D("20000.00"))
    bonus = next(r for r in gains.rows if r.actual_cost == D("0.00"))
    assert original.gain == D("0.00")
    assert original.bonus_stripping_loss_ignored == D("10000.00")
    assert bonus.gain == D("5000.00")
    assert bonus.bonus_stripping_loss_ignored == D("0.00")
    assert gains.stcg_111a_gain == D("5000.00")
    (open_bonus,) = [lot for lot in replay_lots(ledger).open_lots if lot.event_type == "BONUS"]
    assert open_bonus.remaining_units == D(50)
    assert open_bonus.remaining_cost == D("10000")
    assert open_bonus.unit_cost == D("200")

def test_selling_all_200_at_once_has_no_bonus_unit_held_so_the_rule_is_off(
    world: World,
) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "200", "20000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    assert len(gains.rows) == 2
    assert sum((r.gain for r in gains.rows), D(0)) == D("0.00")
    assert all(r.bonus_stripping_loss_ignored == D(0) for r in gains.rows)
    assert replay_lots(ledger).open_lots == []

def _two_account_same_day_order_world(tmp_path: Path, name: str, order: list[str]) -> World:
    sub = tmp_path / name
    sub.mkdir()
    w = World(sub)
    other = w.account(PAN_A, "A2")
    inst = w.instrument()
    w.buy(w.acc_a, inst, "2025-05-10", "100", "20000")
    w.buy(other, inst, "2020-01-10", "100", "5000")
    _action(w, inst, ex="2025-06-01", record="2025-06-01")
    # A2 sells its old 100 units (gain 0), leaving its 100 bonus units for the July sale.
    w.sell(other, inst, "2025-06-10", "100", "5000")
    for which in order:
        if which == "a1":
            w.sell(w.acc_a, inst, "2025-07-01", "100", "10000")
        else:
            w.sell(other, inst, "2025-07-01", "50", "5000")
    return w

def test_same_day_sales_across_accounts_do_not_depend_on_entry_order(tmp_path: Path) -> None:
    results = []
    for i, order in enumerate((["a1", "a2"], ["a2", "a1"])):
        w = _two_account_same_day_order_world(tmp_path, f"order{i}", order)
        try:
            gains = realized_gains(load_ledger(w.conn, as_of=date(2025, 7, 3)), "2025-26", PAN_A)
            rows = sorted(
                (r.sell_date, r.units, r.actual_cost, r.sale_consideration, r.gain, r.bonus_stripping_loss_ignored)
                for r in gains.rows
            )
            results.append(
                (
                    rows,
                    gains.stcg_111a_gain,
                    gains.estimated_stcg_111a_tax,
                    # Tax is the same for both entry orders.
                )
            )
        finally:
            w.conn.close()
    assert results[0] == results[1]
    assert results[0][1] == D("5000.00")
    assert results[0][2] == D("1000.00")

def test_bonus_moved_between_own_accounts_with_incoming_transfer_is_ignored_unallocated(
    world: World,
) -> None:
    inst = world.instrument()
    other = world.account(PAN_A, "A2")
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.event(world.acc_a, inst, "TRANSFER_OUT", "2025-06-20", "200", "1")
    world.event(
        other,
        inst,
        "TRANSFER_IN",
        "2025-06-20",
        "100",
        "20000",
        detail={"original_acq_date": "2025-05-10", "acquired_known": True},
    )
    world.event(
        other,
        inst,
        "TRANSFER_IN",
        "2025-06-20",
        "100",
        "0.01",
        detail={"original_acq_date": "2025-06-01", "acquired_known": True},
    )
    world.sell(other, inst, "2025-07-01", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    (row,) = gains.rows
    assert row.gain == D("0.00")
    assert row.bonus_stripping_loss_ignored == D("10000.00")
    assert row.bonus_stripping_unallocated_loss == D("10000.00")
    assert row.bonus_stripping_cost_adjustment == D("0.00")
    assert row.rule_note is not None
    lower = row.rule_note.lower()
    assert "not added to any lot" in lower and "check" in lower and "hand" in lower
    # The moved-in bonus lot did not secretly receive the cost.
    assert all(lot.bonus_stripping_adjustment == D(0) for lot in replay_lots(ledger).open_lots)

def test_bonus_units_transferred_out_with_no_incoming_transfer_are_gone_with_a_note(
    world: World,
) -> None:
    inst = world.instrument()
    other = world.account(PAN_A, "A2")
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    # Move the originals to A2 (incoming), then transfer the bonus units out with no incoming.
    world.event(world.acc_a, inst, "TRANSFER_OUT", "2025-06-05", "100", "20000")
    world.event(
        other,
        inst,
        "TRANSFER_IN",
        "2025-06-05",
        "100",
        "20000",
        detail={"original_acq_date": "2025-05-10"},
    )
    world.event(world.acc_a, inst, "TRANSFER_OUT", "2025-06-20", "100", "1")
    world.sell(other, inst, "2025-07-01", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    (row,) = gains.rows
    assert row.gain == D("-10000.00")
    assert row.bonus_stripping_loss_ignored == D("0.00")
    assert row.rule_note is not None
    assert "left by a transfer" in row.rule_note.lower()
    assert "no incoming transfer" not in row.rule_note.lower()
def test_unknown_cost_original_marks_bonus_cost_unknown_and_later_sale_incomplete(
    world: World,
) -> None:
    inst = world.instrument()
    world.event(
        world.acc_a,
        inst,
        "OPENING_LOT",
        "2025-05-10",
        "100",
        "20000",
        detail={"cost_known": False},
    )
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2026-02-01", "100", "10000")
    first = realized_gains(load_ledger(world.conn, as_of=date(2026, 2, 2)), "2025-26", PAN_A)
    assert first.rows == []
    (incomplete,) = first.incomplete_rows
    assert incomplete.status == "needs_cost"
    assert incomplete.note is not None
    assert "bonus-stripping" in incomplete.note.lower()
    (bonus,) = [lot for lot in replay_lots(load_ledger(world.conn, as_of=date(2026, 2, 2))).open_lots if lot.event_type == "BONUS"]
    assert bonus.cost_known is False
    assert bonus.bonus_stripping_note is not None
    assert "unknown, never zero" in bonus.bonus_stripping_note.lower()

    world.sell(world.acc_a, inst, "2026-04-10", "100", "15150")
    second = realized_gains(load_ledger(world.conn, as_of=date(2026, 4, 11)), "2026-27", PAN_A)
    assert second.rows == []
    (bonus_incomplete,) = second.incomplete_rows
    assert bonus_incomplete.status == "needs_cost"
    assert bonus_incomplete.actual_cost is None
    assert bonus_incomplete.note is not None and "bonus-stripping" in bonus_incomplete.note.lower()
    assert second.excluded_sales_count == 1 and not second.totals_complete

def test_unknown_cost_sale_outside_the_window_does_not_mark_the_bonus_cost_unknown(
    world: World,
) -> None:
    inst = world.instrument()
    world.event(
        world.acc_a,
        inst,
        "OPENING_LOT",
        "2025-05-10",
        "100",
        "20000",
        detail={"cost_known": False},
    )
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    # Outside nine months after the record date (ends 1 Mar 2026).
    world.sell(world.acc_a, inst, "2026-03-02", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2026, 3, 3))
    (bonus,) = [lot for lot in replay_lots(ledger).open_lots if lot.event_type == "BONUS"]
    assert bonus.cost_known is True
    assert bonus.remaining_cost == D(0)
    assert bonus.bonus_stripping_note is None

def test_record_date_far_from_ex_date_is_refused_or_warned(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    monkeypatch.setattr("chavanni.core.clock.now_utc", lambda: fixed)
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    origin = {"Origin": "https://localhost"}
    base = {
        "instrument_id": inst,
        "action_kind": "BONUS",
        "ex_date": "2025-06-01",
        "ratio_num": "1",
        "ratio_den": "1",
    }
    with world.client() as client:
        far = client.post(
            "/api/corporate-actions/preview",
            json={**base, "record_date": "2026-06-02"},
            headers=origin,
        )
        assert far.status_code == 400
        assert "more than a year" in far.json()["detail"]
        exactly_year = client.post(
            "/api/corporate-actions/preview",
            json={**base, "record_date": "2026-06-01"},
            headers=origin,
        )
        assert exactly_year.status_code == 200, exactly_year.text
        warnings = exactly_year.json()["warnings"]
        assert any("more than 30 days apart" in w for w in warnings)
        close = client.post(
            "/api/corporate-actions/preview",
            json={**base, "record_date": "2025-06-20"},
            headers=origin,
        )
        assert close.status_code == 200
        assert not any("more than 30 days apart" in w for w in close.json()["warnings"])

def test_moved_bonus_lot_with_an_existing_adjustment_mentions_it_on_the_sale_row(
    world: World,
) -> None:
    inst = world.instrument()
    other = world.account(PAN_A, "A2")
    world.buy(world.acc_a, inst, "2025-05-10", "200", "40000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")  # ignores 10,000 onto the 200 bonus
    world.event(world.acc_a, inst, "TRANSFER_OUT", "2025-07-10", "300", "1")
    world.event(
        other,
        inst,
        "TRANSFER_IN",
        "2025-07-10",
        "100",
        "20000",
        detail={"original_acq_date": "2025-05-10", "acquired_known": True},
    )
    world.event(
        other,
        inst,
        "TRANSFER_IN",
        "2025-07-10",
        "200",
        "0.01",
        detail={"original_acq_date": "2025-06-01", "acquired_known": True},
    )
    world.sell(other, inst, "2025-07-20", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 21))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    rows = [r for r in gains.rows if r.sell_date == date(2025, 7, 20)]
    (row,) = rows
    assert row.gain == D("0.00") and row.bonus_stripping_loss_ignored == D("10000.00")
    assert row.bonus_stripping_unallocated_loss == D("10000.00")
    assert row.rule_note is not None
    assert "10,000.00" in row.rule_note
    assert "not carried across the transfer" in row.rule_note

def test_frontend_holdings_totals_use_the_same_cost_for_the_percentage() -> None:
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    assert node is not None
    script = r"""
import { holdingTotals } from "./frontend/src/lib/holdingsTotals.ts";
const out = holdingTotals([
  { cost_basis: "12000.00", tax_cost_basis: "16000.00", market_value: "16800.00", unrealized_gain: "800.00" },
]);
console.log(JSON.stringify(out));
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        check=True,
    )
    got = json.loads(result.stdout)
    assert got["gain"] == 800
    assert got["gainPct"] == 5

# ---------------------------------------------------------------------------------------
# Fix check of PR #123 at 691e2e4: moves between accounts, certainty, unknown price, order
# ---------------------------------------------------------------------------------------

def test_all_units_moved_then_all_sold_has_no_bonus_held_so_rule_is_off(world: World) -> None:
    inst = world.instrument()
    other = world.account(PAN_A, "A2")
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.event(world.acc_a, inst, "TRANSFER_OUT", "2025-06-10", "200", "1")
    world.event(
        other,
        inst,
        "TRANSFER_IN",
        "2025-06-10",
        "100",
        "20000",
        detail={"original_acq_date": "2025-05-10", "acquired_known": True},
    )
    world.event(
        other,
        inst,
        "TRANSFER_IN",
        "2025-06-10",
        "100",
        "1",
        detail={"original_acq_date": "2025-06-01", "acquired_known": True},
    )
    world.sell(other, inst, "2025-07-01", "200", "20000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    assert len(gains.rows) == 2
    assert sum((r.gain for r in gains.rows), D(0)) == D("-1.00")
    assert all(r.bonus_stripping_loss_ignored == D(0) for r in gains.rows)
    assert all(r.bonus_stripping_unallocated_loss == D(0) for r in gains.rows)

@pytest.mark.parametrize(("num", "den"), [("1", "1"), ("10", "1"), ("1", "5")])
def test_partial_move_spreads_the_loss_between_tracked_and_moved_bonus_units(
    world: World, num: str, den: str
) -> None:
    """A split or consolidation after the move changes the units, never the money."""
    inst = world.instrument()
    other = world.account(PAN_A, "A2")
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    # Move 150 (100 originals + 50 bonus) to A2; 50 bonus remain in A1.
    world.event(world.acc_a, inst, "TRANSFER_OUT", "2025-06-10", "150", "1")
    world.event(
        other,
        inst,
        "TRANSFER_IN",
        "2025-06-10",
        "100",
        "20000",
        detail={"original_acq_date": "2025-05-10", "acquired_known": True},
    )
    world.event(
        other,
        inst,
        "TRANSFER_IN",
        "2025-06-10",
        "50",
        "1",
        detail={"original_acq_date": "2025-06-01", "acquired_known": True},
    )
    if num != den:
        _action(world, inst, kind="SPLIT", ex="2025-06-15", num=num, den=den)
    scale = D(num) / D(den)
    world.sell(other, inst, "2025-07-01", str(100 * scale), "10000")
    world.sell(world.acc_a, inst, "2025-07-05", str(50 * scale), "5000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 6))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    first = next(r for r in gains.rows if r.sell_date == date(2025, 7, 1))
    second = next(r for r in gains.rows if r.sell_date == date(2025, 7, 5))
    assert first.gain == D("0.00")
    assert first.bonus_stripping_loss_ignored == D("10000.00")
    assert first.bonus_stripping_unallocated_loss == D("5000.00")
    assert first.rule_note is not None
    assert "5,000.00" in first.rule_note and "checked by hand" in first.rule_note
    assert second.cost_of_acquisition == D("5000.00")
    assert second.gain == D("0.00")
    # The moved bonus lot in A2 did not receive any adjustment.
    moved_bonus = [
        lot
        for lot in replay_lots(ledger).open_lots
        if lot.instrument_id == inst and lot.account_id == other
    ]
    assert moved_bonus and all(lot.bonus_stripping_adjustment == D(0) for lot in moved_bonus)

def test_harvesting_does_not_count_the_lot_to_be_sold_as_still_held(world: World) -> None:
    inst = world.instrument()
    other = world.account(PAN_A, "A2")
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    # The originals move to A2; the bonus units are given away later.
    world.event(world.acc_a, inst, "TRANSFER_OUT", "2025-06-10", "100", "1")
    detail = {"original_acq_date": "2025-05-10", "acquired_known": True}
    world.event(other, inst, "TRANSFER_IN", "2025-06-10", "100", "20000", detail=detail)
    world.event(world.acc_a, inst, "TRANSFER_OUT", "2025-06-20", "100", "1")
    on = date(2025, 7, 1)
    ledger = load_ledger(world.conn, as_of=on)
    rep = replay_lots(ledger)
    (lot,) = rep.open_lots
    assert (
        harvest_loss_ignored_note(
            ledger, rep, lot, on_date=on, market_value=D("10000"), cost=lot.remaining_cost
        )
        is None
    )
    world.sell(other, inst, "2025-07-01", "100", "10000")
    (row,) = _gains(world, "2025-26", on).rows
    assert (row.gain, row.bonus_stripping_loss_ignored) == (D("-10000.00"), D("0.00"))

def test_a_later_gift_of_remaining_bonus_does_not_turn_off_moved_bonus_units(
    world: World,
) -> None:
    inst = world.instrument()
    other = world.account(PAN_A, "A2")
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    # Move 190 (100 originals + 90 bonus) to A2; gift the last 10 bonus units from A1.
    world.event(world.acc_a, inst, "TRANSFER_OUT", "2025-06-10", "190", "1")
    world.event(
        other,
        inst,
        "TRANSFER_IN",
        "2025-06-10",
        "100",
        "20000",
        detail={"original_acq_date": "2025-05-10", "acquired_known": True},
    )
    world.event(
        other,
        inst,
        "TRANSFER_IN",
        "2025-06-10",
        "90",
        "1",
        detail={"original_acq_date": "2025-06-01", "acquired_known": True},
    )
    world.event(world.acc_a, inst, "TRANSFER_OUT", "2025-06-20", "10", "1")
    world.sell(other, inst, "2025-07-01", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    (row,) = gains.rows
    assert row.gain == D("0.00")
    assert row.bonus_stripping_loss_ignored == D("10000.00")
    assert row.bonus_stripping_unallocated_loss == D("10000.00")
    assert row.rule_note is not None
    assert "no incoming transfer" not in row.rule_note.lower()
    assert "90 moved bonus units" in row.rule_note
    assert "checked by hand" in row.rule_note

def test_transfer_in_fy_2021_22_is_recorded_and_share_sale_in_fy_2022_23_is_stripped(
    world: World,
) -> None:
    inst = world.instrument()
    other = world.account(PAN_A, "A2")
    world.buy(world.acc_a, inst, "2021-12-10", "100", "20000")
    _action(world, inst, ex="2022-01-01", record="2022-01-01")
    world.event(world.acc_a, inst, "TRANSFER_OUT", "2022-03-15", "200", "1")
    world.event(
        other,
        inst,
        "TRANSFER_IN",
        "2022-03-15",
        "100",
        "20000",
        detail={"original_acq_date": "2021-12-10", "acquired_known": True},
    )
    world.event(
        other,
        inst,
        "TRANSFER_IN",
        "2022-03-15",
        "100",
        "1",
        detail={"original_acq_date": "2022-01-01", "acquired_known": True},
    )
    world.sell(other, inst, "2022-04-05", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2022, 4, 6))
    gains = realized_gains(ledger, "2022-23", PAN_A)
    (row,) = gains.rows
    assert row.gain == D("0.00")
    assert row.bonus_stripping_loss_ignored == D("10000.00")
    assert row.bonus_stripping_unallocated_loss == D("10000.00")
    assert row.rule_note is not None and "checked by hand" in row.rule_note

def test_units_recorded_before_the_three_month_window_do_not_make_bonus_cost_unknown(
    world: World,
) -> None:
    inst = world.instrument()
    # CDSL credit of units with unknown cost and date, recorded on 2020-05-10.
    world.event(
        world.acc_a,
        inst,
        "TRANSFER_IN",
        "2020-05-10",
        "100",
        "0",
        detail={"cdsl_depository_txn": True, "narration": "Off Market Credit"},
    )
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    (bonus,) = [lot for lot in replay_lots(ledger).open_lots if lot.event_type == "BONUS"]
    assert bonus.cost_known is True
    assert bonus.remaining_cost == D(0)
    world.sell(world.acc_a, inst, "2026-05-01", "100", "15000")
    later = realized_gains(load_ledger(world.conn, as_of=date(2026, 5, 2)), "2026-27", PAN_A)
    assert len(later.rows) == 1
    assert later.rows[0].actual_cost == D("0.00")
    assert later.rows[0].gain == D("15000.00")
    assert later.totals_complete

def test_known_cost_unknown_date_sold_at_a_gain_does_not_mark_bonus_cost_unknown(
    world: World,
) -> None:
    inst = world.instrument()
    world.event(
        world.acc_a,
        inst,
        "OPENING_LOT",
        "2025-05-10",
        "100",
        "20000",
        detail={"acquired_known": False},
    )
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "30000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    (bonus,) = [lot for lot in replay_lots(ledger).open_lots if lot.event_type == "BONUS"]
    assert bonus.cost_known is True
    assert bonus.remaining_cost == D(0)
    world.sell(world.acc_a, inst, "2026-04-10", "100", "15000")
    later = realized_gains(load_ledger(world.conn, as_of=date(2026, 4, 11)), "2026-27", PAN_A)
    assert len(later.rows) == 1
    assert later.rows[0].actual_cost == D("0.00")
    assert later.rows[0].gain == D("15000.00")
    assert later.totals_complete

def test_market_sale_with_unknown_price_marks_bonus_cost_unknown(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.event(
        world.acc_a,
        inst,
        "TRANSFER_OUT",
        "2025-07-01",
        "100",
        "0",
        detail={"cdsl_depository_txn": True, "narration": "Market Sale"},
    )
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    (bonus,) = [lot for lot in replay_lots(ledger).open_lots if lot.event_type == "BONUS"]
    assert bonus.cost_known is False
    assert bonus.bonus_stripping_note is not None
    assert "price is unknown" in bonus.bonus_stripping_note.lower()
    first = realized_gains(ledger, "2025-26", PAN_A)
    assert first.rows == []
    (inc,) = first.incomplete_rows
    assert inc.status == "needs_sale_price"
    assert inc.note is not None and "bonus-stripping" in inc.note.lower()
    world.sell(world.acc_a, inst, "2026-05-01", "100", "15000")
    second = realized_gains(load_ledger(world.conn, as_of=date(2026, 5, 2)), "2026-27", PAN_A)
    assert second.rows == []
    (bonus_inc,) = second.incomplete_rows
    assert bonus_inc.status == "needs_cost"
    assert bonus_inc.actual_cost is None
    assert not second.totals_complete

def test_cdsl_row_in_demat_account_does_not_change_fund_folio_same_day_order(
    world: World,
) -> None:
    with write_tx(world.conn):
        folio = int(
            world.conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
                "VALUES ('mf_folio', 'Test AMC', 'F1', ?, '2026-01-01')",
                (PAN_A,),
            ).lastrowid
        )
    inst = world.instrument("mutual_fund", "Mystery Fund", "INF000Z01011")
    world.event(
        folio,
        inst,
        "TRANSFER_IN",
        "2023-05-10",
        "100",
        "5000",
        detail={"original_acq_date": "2023-05-10", "acquired_known": True, "cost_known": True},
    )
    world.buy(folio, inst, "2023-05-10", "100", "9000")
    world.sell(folio, inst, "2023-09-01", "100", "10000")
    # Same PAN's demat account has a CDSL credit of the same fund on the same day.
    world.event(
        world.acc_a,
        inst,
        "TRANSFER_IN",
        "2023-05-10",
        "50",
        "0",
        detail={"cdsl_depository_txn": True, "narration": "Market Purchase"},
    )
    ledger = load_ledger(world.conn, as_of=date(2023, 9, 2))
    gains = realized_gains(ledger, "2023-24", PAN_A)
    folio_rows = [r for r in gains.rows if r.account_id == folio]
    assert len(folio_rows) == 1
    assert folio_rows[0].actual_cost == D("5000.00")
    assert folio_rows[0].gain == D("5000.00")

def test_holding_quality_note_is_not_repeated_for_each_unknown_lot(world: World) -> None:
    inst = world.instrument()
    for day in ("2025-05-10", "2025-05-11", "2025-05-12"):
        world.event(world.acc_a, inst, "TRANSFER_IN", day, "10", "0")
    ledger = load_ledger(world.conn, as_of=date(2025, 5, 13))
    (h,) = compute_holdings(ledger)
    assert h.quality_note is not None
    assert h.quality_note.count("Units transferred in") == 1

def test_estimate_note_counts_a_sale_in_both_split_and_bonus_groups(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    _action(world, inst, ex="2025-06-15", kind="SPLIT", num="5", den="1")
    world.sell(world.acc_a, inst, "2025-07-01", "500", "10000")
    gains = _gains(world, "2025-26", date(2025, 7, 2))
    note = gains.estimate_note
    assert note is not None
    assert "split shares" in note
    assert "bonus stripping" in note
    assert "counts 1 sale whose holding period" in note
    assert "counts 1 sale affected by bonus stripping" in note

def test_estimate_note_counts_a_sale_in_both_guessed_fund_and_bonus_groups(
    world: World,
) -> None:
    inst = world.instrument("mutual_fund", "Mystery Fund", "INF000Z01012")
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    gains = _gains(world, "2025-26", date(2025, 7, 2))
    note = gains.estimate_note
    assert note is not None
    assert "fund class is a guess" in note
    assert "bonus stripping" in note

# ---------------------------------------------------------------------------------------
# The shared quality label (#17) names bonus stripping on every figure it changes
# ---------------------------------------------------------------------------------------

def _reason(quality: dict[str, Any], code: str = "bonus_stripping") -> dict[str, Any]:
    (found,) = [r for r in quality["reasons"] if r["code"] == code]
    return found

def _codes(quality: dict[str, Any]) -> list[str]:
    return [r["code"] for r in quality["reasons"]]
def test_quality_keeps_split_and_bonus_stripping_as_two_reasons(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    _action(world, inst, ex="2025-06-15", kind="SPLIT", num="5", den="1")
    world.sell(world.acc_a, inst, "2025-07-01", "500", "10000")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    gains = realized_gains(ledger, "2025-26", PAN_A)
    (row,) = gains.rows
    quality = realized_row_quality(ledger, row)
    details = {r.code: r.detail for r in quality.reasons}
    assert set(details) == {"holding_period_unverified", "bonus_stripping"}
    assert details["bonus_stripping"] == row.bonus_stripping_note
    assert row.bonus_stripping_note not in (details["holding_period_unverified"] or "")

    totals = gains_report_quality(ledger, gains, tax=True)
    assert {r.code for r in totals.reasons} == set(details)
    assert totals.note is not None and gains.estimate_note is not None
    assert totals.note.count(gains.estimate_note) == 1

def test_quality_of_a_due_bonus_says_bonus_stripping_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 12, 12, 6, 0, tzinfo=UTC)
    monkeypatch.setattr("chavanni.core.clock.now_utc", lambda: fixed)
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2026-09-10", "100", "20000")
    _action(world, inst, ex="2026-12-10", record="2026-12-10", allotment="2026-12-28")
    world.sell(world.acc_a, inst, "2026-12-12", "60", "6000")
    _price(world, inst, "100", "2026-12-12")
    with world.client() as client:
        (holding,) = client.get("/api/holdings").json()
    assert _reason(holding["quality"])["value"] == "10000.00"

def test_quality_of_a_bonus_lot_with_an_unknown_adjustment_explains_it_once(world: World) -> None:
    inst = world.instrument()
    world.event(world.acc_a, inst, "TRANSFER_IN", "2025-05-10", "100", "0")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    _price(world, inst, "120", "2025-07-02")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 2))
    (lot,) = [x for x in replay_lots(ledger).open_lots if x.instrument_id == inst]
    assert not lot.cost_known and lot.bonus_stripping_note
    quality = lot_quality(ledger, lot)
    assert quality.state == "unknown"
    assert quality.note is not None and quality.note.count(lot.bonus_stripping_note) == 1
def test_a_partly_sold_bonus_lot_quotes_only_the_adjustment_left_on_it(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "100", "20000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    world.sell(world.acc_a, inst, "2025-08-01", "20", "3000")
    ledger = load_ledger(world.conn, as_of=date(2025, 8, 2))
    (lot,) = [x for x in replay_lots(ledger).open_lots if x.instrument_id == inst]
    assert lot.bonus_stripping_adjustment == D("8000")
    assert lot.bonus_stripping_note is not None
    assert "8,000.00" in lot.bonus_stripping_note
    assert "10,000" not in lot.bonus_stripping_note

def test_affected_value_covers_credited_and_due_bonus_units(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 12, 12, 6, 0, tzinfo=UTC)
    monkeypatch.setattr("chavanni.core.clock.now_utc", lambda: fixed)
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2026-07-01", "100", "20000")
    _action(world, inst, ex="2026-08-01", record="2026-08-01")
    world.sell(world.acc_a, inst, "2026-08-10", "100", "8000")
    other = world.account(PAN_A, "A2")
    world.buy(other, inst, "2026-10-10", "100", "30000")
    _action(world, inst, ex="2026-12-05", record="2026-12-05", allotment="2026-12-28")
    world.sell(other, inst, "2026-12-08", "100", "9000")
    _price(world, inst, "120", "2026-12-11")
    ledger = load_ledger(world.conn, as_of=date(2026, 12, 12))
    rep = replay_lots(ledger)
    (h,) = compute_holdings(ledger, rep)
    lots = [x for x in rep.open_lots if x.bonus_stripping_note]
    due = [e for e in rep.pending_bonus_credits if e.bonus_stripping_note]
    # 100 credited in August; due in December: 100 on those and 100 on the second account's.
    assert [x.remaining_units for x in lots] == [D(100)]
    assert sum((e.credited_units for e in due), D(0)) == h.pending_bonus_units == D(200)
    quality = holding_quality(ledger, h, replay=rep)
    (reason,) = [r for r in quality.reasons if r.code == "bonus_stripping"]
    assert reason.count == 3
    assert reason.value == D(36000)
