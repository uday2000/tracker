"""Issue #138 batch 7: figures (bonus stripping, SGB demat and returns).

All PANs, names and figures here are made up and worked out by hand from
docs/tax-rules.md.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from chavanni.core import clock
from chavanni.core.db.connect import write_tx
from chavanni.core.ledger.engine import (
    load_ledger,
    replay_lots,
)
from chavanni.core.tax.bonus_stripping import unlinked_statement_bonus_credits
from chavanni.core.tax.gains import realized_gains, tax_harvesting
from chavanni.core.tax.rules import SGB_LISTED_NOTE, classify_disposal
from tests.support.corporate_action_world import PAN_A, World

PAN = PAN_A
D = Decimal
FY = "2025-26"
TODAY = date(2026, 12, 18)


@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(2026, 12, 18, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)


def _bonus(w, inst: int, *, ex: str, allotted: str | None = None, num: str = "1", den: str = "1") -> int:
    with write_tx(w.conn):
        return int(
            w.conn.execute(
                "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, record_date, "
                "allotment_date, ratio_num, ratio_den, source, created_at) "
                "VALUES (?, 'BONUS', ?, ?, ?, ?, ?, 'manual', '2026-01-01')",
                (inst, ex, ex, allotted, num, den),
            ).lastrowid
        )


def _bonus_credit(w, acc: int, inst: int, on: str, qty: str) -> int:
    return w.event(
        acc,
        inst,
        "TRANSFER_IN",
        on,
        qty,
        "0",
        detail={
            "cdsl_depository_txn": True,
            "narration": "Bonus Issue",
            "description": "Bonus Issue",
            "cost_known": True,
            "acquired_known": True,
        },
    )


@pytest.fixture
def world(tmp_path: Path):
    w = World(tmp_path)
    yield w
    w.conn.close()


# ----------------------------------------------------------------------------------------------
# 1. A sale whose cost or date becomes unknown after a later statement is not used for stripping
# ----------------------------------------------------------------------------------------------


def test_bonus_stripping_does_not_use_the_loss_of_a_sale_marked_unknown_by_a_later_statement(
    world: World,
) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-01", "100", "20000")
    _bonus(world, inst, ex="2025-06-01")
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    # The statement shows 100 extra units not in the records: the sale above could have used
    # undated units instead of the known May lot, so its cost and date become unknown.
    world.event(
        world.acc_a,
        inst,
        "OPENING_LOT",
        "2025-08-31",
        "200",
        "0",
        detail={
            "opening_balance_only": True,
            "demat_opening_balance": True,
            "cost_known": False,
            "acquired_known": False,
        },
    )
    ledger = load_ledger(world.conn, as_of=date(2025, 9, 1))
    rep = replay_lots(ledger)
    (sale,) = rep.closed_matches
    assert sale.cost_known is False and sale.acquired_known is False
    assert sale.bonus_stripping_loss_ignored == D("0")
    assert sale.bonus_stripping_note is not None
    assert "unknown" in sale.bonus_stripping_note.lower()
    (bonus_lot,) = [lot for lot in rep.open_lots if lot.event_type == "BONUS"]
    assert bonus_lot.cost_known is False
    assert bonus_lot.remaining_cost == D("0")
    assert bonus_lot.bonus_stripping_adjustment == D("0")
    assert bonus_lot.bonus_stripping_note is not None
    gains = realized_gains(ledger, FY, PAN)
    assert gains.rows == []
    (incomplete,) = gains.incomplete_rows
    assert "bonus-stripping" in (incomplete.note or "").lower()


# ----------------------------------------------------------------------------------------------
# 2. Statement bonus credit survives a merger/demerger for the warning and harvesting
# ----------------------------------------------------------------------------------------------


def test_statement_bonus_credit_warning_survives_a_merger_within_nine_months(world: World) -> None:
    old = world.instrument(name="Old Company", isin="INE000A01011")
    new = world.instrument(name="New Company", isin="INE000A01012")
    world.buy(world.acc_a, old, "2026-04-01", "200", "40000")
    credit_id = _bonus_credit(world, world.acc_a, old, "2026-05-01", "100")
    with write_tx(world.conn):
        world.conn.execute(
            "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, "
            "ratio_den, new_instrument_id, source, created_at) "
            "VALUES (?, 'MERGER', '2026-06-01', '1', '1', ?, 'manual', '2026-01-01')",
            (old, new),
        )
    world.price(new, "100", on="2026-12-18")
    world.sell(world.acc_a, new, "2026-08-01", "100", "10000")
    ledger = load_ledger(world.conn, as_of=TODAY)
    rep = replay_lots(ledger)
    row = next(
        r for r in realized_gains(ledger, "2026-27", PAN, replay=rep).rows
        if r.sell_date == date(2026, 8, 1)
    )
    assert row.bonus_stripping_pending is True
    assert row.bonus_stripping_note and "may apply" in row.bonus_stripping_note
    credits = unlinked_statement_bonus_credits(ledger, rep, instrument_id=new)
    assert [(c.event_id, c.instrument_id) for c in credits] == [(credit_id, old)]
    harvest = tax_harvesting(ledger, "2026-27", PAN, replay=rep)
    assert any(
        x.code == "bonus_stripping" and "credited by a statement" in x.message
        for entry in harvest.left_out
        for x in entry.reasons
    )


def test_statement_bonus_credit_warning_survives_an_isin_change_within_nine_months(
    world: World,
) -> None:
    old = world.instrument(name="Alpha Ltd", isin="INE000A01011")
    new = world.instrument(name="Alpha Ltd", isin="INE000A01012")
    world.buy(world.acc_a, old, "2026-04-01", "200", "40000")
    credit_id = _bonus_credit(world, world.acc_a, old, "2026-05-01", "100")
    with world.client() as client:
        r = client.post(
            "/api/corporate-actions",
            json={
                "instrument_id": old,
                "action_kind": "ISIN_CHANGE",
                "ex_date": "2026-06-01",
                "new_isin": "INE000A01012",
                "new_instrument_id": new,
            },
            headers={"Origin": "https://localhost"},
        )
        assert r.status_code == 200, r.text
    world.price(new, "100", on="2026-12-18")
    world.sell(world.acc_a, new, "2026-08-01", "100", "10000")
    ledger = load_ledger(world.conn, as_of=TODAY)
    rep = replay_lots(ledger)
    row = next(
        r for r in realized_gains(ledger, "2026-27", PAN, replay=rep).rows
        if r.sell_date == date(2026, 8, 1)
    )
    assert row.bonus_stripping_pending is True
    credits = unlinked_statement_bonus_credits(ledger, rep, instrument_id=new)
    assert [c.event_id for c in credits] == [credit_id]
    harvest = tax_harvesting(ledger, "2026-27", PAN, replay=rep)
    assert any(
        x.code == "bonus_stripping" and "credited by a statement" in x.message
        for entry in harvest.left_out
        for x in entry.reasons
    )


# ----------------------------------------------------------------------------------------------
# 3. Statement bonus credits match saved bonuses by units, then oldest still open
# ----------------------------------------------------------------------------------------------


def _total_units(w: World, inst: int) -> Decimal:
    return sum(
        (lot.remaining_units for lot in replay_lots(load_ledger(w.conn, as_of=date(2025, 12, 31))).open_lots if lot.instrument_id == inst),
        D("0"),
    )


def test_two_bonuses_where_first_credited_after_second_ex_date_count_units_once(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-01-01", "100", "20000")
    _bonus(world, inst, ex="2025-02-01", allotted="2025-03-01")
    _bonus(world, inst, ex="2025-02-10", allotted="2025-02-20")
    # Statement credits: the second bonus on 20 Feb and the first on 1 Mar, 100 each.
    _bonus_credit(world, world.acc_a, inst, "2025-02-20", "100")
    _bonus_credit(world, world.acc_a, inst, "2025-03-01", "100")
    ledger = load_ledger(world.conn, as_of=date(2025, 3, 2))
    rep = replay_lots(ledger)
    assert _total_units(world, inst) == D("300")
    assert len(rep.matched_statement_bonus_credits) == 2
    assert rep.statement_bonus_credit_remaining_units == {
        eid: D("0") for eid in rep.matched_statement_bonus_credits
    }
    assert unlinked_statement_bonus_credits(ledger, rep, instrument_id=inst) == []


def test_three_bonuses_and_two_demats_match_credits_by_units_then_oldest_open(world: World) -> None:
    inst = world.instrument()
    other = world.account(PAN, "A2")
    _bonus(world, inst, ex="2025-02-01", allotted="2025-03-01")
    _bonus(world, inst, ex="2025-02-10", allotted="2025-02-20")
    _bonus(world, inst, ex="2025-02-15", allotted="2025-02-25")
    for acc in (world.acc_a, other):
        world.buy(acc, inst, "2025-01-01", "100", "20000")
        _bonus_credit(world, acc, inst, "2025-02-20", "100")
        _bonus_credit(world, acc, inst, "2025-02-25", "100")
        _bonus_credit(world, acc, inst, "2025-03-01", "100")
    ledger = load_ledger(world.conn, as_of=date(2025, 3, 2))
    rep = replay_lots(ledger)
    # Each account: 100 bought + 300 bonus units (3 bonuses of 100), never the statement credits
    # added on top. Both accounts together = 800 units.
    assert _total_units(world, inst) == D("800")
    assert len(rep.matched_statement_bonus_credits) == 6
    assert rep.statement_bonus_credit_remaining_units == {
        eid: D("0") for eid in rep.matched_statement_bonus_credits
    }
    assert unlinked_statement_bonus_credits(ledger, rep, instrument_id=inst) == []


@pytest.mark.parametrize("reverse", [False, True])
def test_bonus_credit_matching_is_the_same_in_both_import_orders(tmp_path: Path, reverse: bool) -> None:
    w = World(tmp_path)
    try:
        inst = w.instrument()
        other = w.account(PAN, "A2")
        _bonus(w, inst, ex="2025-02-01", allotted="2025-03-01")
        _bonus(w, inst, ex="2025-02-10", allotted="2025-02-20")
        _bonus(w, inst, ex="2025-02-15", allotted="2025-02-25")
        rows = []
        for acc in (w.acc_a, other):
            rows.append((acc, "2025-01-01", "100", "20000"))
            rows.append((acc, "2025-02-20", "100", None))
            rows.append((acc, "2025-02-25", "100", None))
            rows.append((acc, "2025-03-01", "100", None))
        if reverse:
            rows.reverse()
        for acc, day, qty, price in rows:
            if price is not None:
                w.buy(acc, inst, day, qty, price)
            else:
                _bonus_credit(w, acc, inst, day, qty)
        ledger = load_ledger(w.conn, as_of=date(2025, 3, 2))
        rep = replay_lots(ledger)
        assert _total_units(w, inst) == D("800")
        assert len(rep.matched_statement_bonus_credits) == 6
        assert unlinked_statement_bonus_credits(ledger, rep, instrument_id=inst) == []
    finally:
        w.conn.close()


def test_bonus_and_split_between_them_matches_credit_units_after_split(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-01-01", "100", "20000")
    _bonus(world, inst, ex="2025-01-10", allotted="2025-03-01")
    with write_tx(world.conn):
        world.conn.execute(
            "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, "
            "ratio_den, source, created_at) VALUES (?, 'SPLIT', '2025-02-01', '2', '1', 'manual', '2026-01-01')",
            (inst,),
        )
    _bonus(world, inst, ex="2025-02-15", allotted="2025-02-20")
    _bonus_credit(world, world.acc_a, inst, "2025-02-20", "200")
    _bonus_credit(world, world.acc_a, inst, "2025-03-01", "200")
    ledger = load_ledger(world.conn, as_of=date(2025, 3, 2))
    rep = replay_lots(ledger)
    # 100 original -> split 200; bonus A pending 100 -> split 200; bonus B on 200 -> 200.
    assert _total_units(world, inst) == D("600")
    assert len(rep.matched_statement_bonus_credits) == 2
    assert unlinked_statement_bonus_credits(ledger, rep, instrument_id=inst) == []


def test_bonus_credit_non_exact_9_and_109_keep_220_units(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-01-01", "100", "20000")
    _bonus(world, inst, ex="2025-03-05", allotted="2025-03-07", num="1", den="10")
    _bonus(world, inst, ex="2025-03-20", allotted="2025-03-25", num="1", den="1")
    _bonus_credit(world, world.acc_a, inst, "2025-03-10", "9")
    _bonus_credit(world, world.acc_a, inst, "2025-03-27", "109")
    ledger = load_ledger(world.conn, as_of=date(2025, 3, 28))
    rep = replay_lots(ledger)
    lots = [lot for lot in rep.open_lots if lot.instrument_id == inst]
    assert sum((lot.remaining_units for lot in lots), D("0")) == D("220")


@pytest.mark.parametrize("first_credit_on_record", [True, False])
def test_bonus_credit_split_60_and_50_matches_second_bonus_without_double_count(
    world: World, first_credit_on_record: bool
) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-01-01", "100", "20000")
    _bonus(world, inst, ex="2025-03-05", allotted="2025-03-07", num="1", den="10")
    _bonus(world, inst, ex="2025-03-20", allotted="2025-03-25", num="1", den="1")
    _bonus_credit(world, world.acc_a, inst, "2025-03-26", "60")
    _bonus_credit(world, world.acc_a, inst, "2025-03-27", "50")
    if first_credit_on_record:
        _bonus_credit(world, world.acc_a, inst, "2025-03-28", "10")
    ledger = load_ledger(world.conn, as_of=date(2025, 3, 29))
    rep = replay_lots(ledger)
    lots = [lot for lot in rep.open_lots if lot.instrument_id == inst]
    assert sum((lot.remaining_units for lot in lots), D("0")) == D("220")


# ----------------------------------------------------------------------------------------------
# 4. Opening balance with an entered date before a bonus split into bought and bonus units
# ----------------------------------------------------------------------------------------------


def test_entered_opening_balance_splits_bought_and_bonus_units(world: World) -> None:
    inst = world.instrument()
    world.event(
        world.acc_a,
        inst,
        "OPENING_LOT",
        "2025-06-30",
        "200",
        "10000",
        detail={
            "opening_balance_only": True,
            "demat_opening_balance": True,
            "cost_known": True,
            "acquired_known": True,
            "original_acq_date": "2025-01-01",
            "cost_entered_by_user": True,
            "entered_for_units": "200",
        },
    )
    action_id = _bonus(world, inst, ex="2025-03-01", allotted="2025-03-05")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 1))
    rep = replay_lots(ledger)
    lots = sorted(rep.open_lots, key=lambda lot: (lot.acq_date, lot.event_type))
    assert [(lot.event_type, lot.remaining_units, lot.remaining_cost, lot.acq_date) for lot in lots] == [
        ("OPENING_LOT", D("100"), D("10000"), date(2025, 1, 1)),
        ("BONUS", D("100"), D("0"), date(2025, 3, 5)),
    ]
    assert lots[1].bonus_action_id == action_id
    assert all(lot.cost_known and lot.acquired_known for lot in lots)


def test_entered_opening_balance_marks_impossible_bonus_split_not_verified(world: World) -> None:
    inst = world.instrument()
    world.event(
        world.acc_a,
        inst,
        "OPENING_LOT",
        "2025-06-30",
        "151",
        "10000",
        detail={
            "opening_balance_only": True,
            "demat_opening_balance": True,
            "cost_known": True,
            "acquired_known": True,
            "original_acq_date": "2025-01-01",
            "cost_entered_by_user": True,
            "entered_for_units": "151",
        },
    )
    _bonus(world, inst, ex="2025-03-01", allotted="2025-03-05")
    ledger = load_ledger(world.conn, as_of=date(2025, 7, 1))
    rep = replay_lots(ledger)
    (lot,) = rep.open_lots
    assert lot.remaining_units == D("151")
    assert lot.cost_known is True and lot.acquired_known is True
    assert lot.remaining_cost == D("10000")
    assert lot.acq_date == date(2025, 1, 1)
    assert lot.quality_note == (
        "A bonus falls between the purchase date and the statement, so some of these units "
        "may be bonus units."
    )


def _enter_opening_cost(world: World, event_id: int) -> None:
    with world.client() as client:
        r = client.patch(
            f"/api/events/{event_id}",
            json={"amount": "10000", "cost_known": True, "acquired_on": "2025-01-01"},
            headers={"Origin": "https://localhost"},
        )
        assert r.status_code == 200, r.text


OPENING_BONUS_NOTE = (
    "A bonus falls between the purchase date and the statement, so some of these units "
    "may be bonus units."
)


def _open_lots_and_units(world: World, inst: int, as_of: str):
    ledger = load_ledger(world.conn, as_of=date.fromisoformat(as_of))
    rep = replay_lots(ledger)
    lots = [lot for lot in rep.open_lots if lot.instrument_id == inst and lot.remaining_units > 0]
    return ledger, rep, lots


def test_entering_cost_keeps_units_when_bonus_credit_is_after_statement(world: World) -> None:
    inst = world.instrument()
    statement_id = world.event(
        world.acc_a,
        inst,
        "OPENING_LOT",
        "2025-06-30",
        "100",
        "0",
        detail={
            "opening_balance_only": True,
            "demat_opening_balance": True,
            "cost_known": False,
            "acquired_known": False,
        },
    )
    _bonus(world, inst, ex="2025-06-25")
    _bonus_credit(world, world.acc_a, inst, "2025-07-05", "100")
    _enter_opening_cost(world, statement_id)
    _ledger, _rep, lots = _open_lots_and_units(world, inst, "2025-07-10")
    assert sum((lot.remaining_units for lot in lots), D("0")) == D("200")
    opening = [lot for lot in lots if lot.cost_known and lot.cost_known and lot.remaining_cost > 0]
    assert len(opening) == 1
    assert opening[0].remaining_units == D("100")
    assert opening[0].remaining_cost == D("10000")
    assert opening[0].acq_date == date(2025, 1, 1)
    assert OPENING_BONUS_NOTE in (opening[0].quality_note or "")


def test_entered_cost_with_bonus_credit_on_record_stays_with_all_statement_units(
    world: World,
) -> None:
    inst = world.instrument()
    _bonus(world, inst, ex="2025-03-05", allotted="2025-03-05")
    _bonus_credit(world, world.acc_a, inst, "2025-03-07", "100")
    statement_id = world.event(
        world.acc_a,
        inst,
        "OPENING_LOT",
        "2025-06-30",
        "200",
        "0",
        detail={
            "opening_balance_only": True,
            "demat_opening_balance": True,
            "cost_known": False,
            "acquired_known": False,
        },
    )
    _enter_opening_cost(world, statement_id)
    _ledger, _rep, lots = _open_lots_and_units(world, inst, "2025-07-01")
    assert sum((lot.remaining_units for lot in lots), D("0")) == D("200")
    bought = [lot for lot in lots if lot.remaining_cost == D("10000")]
    assert len(bought) == 1
    assert bought[0].remaining_units == D("100")
    assert bought[0].acq_date == date(2025, 1, 1)
    assert OPENING_BONUS_NOTE in (bought[0].quality_note or "")
    assert sum((lot.remaining_units for lot in lots if lot.remaining_cost == D("0")), D("0")) == D("100")
    world.price(inst, "100", on=TODAY.isoformat())
    with world.client() as client:
        holding = next(h for h in client.get("/api/holdings").json() if h["instrument_id"] == inst)
        assert holding["quality"]["state"] == "estimated"
        assert any(
            OPENING_BONUS_NOTE in r["note"] for r in holding["quality"]["reasons"]
        )


def test_entered_cost_does_not_split_when_holding_changed_before_statement(
    world: World,
) -> None:
    inst = world.instrument()
    world.event(world.acc_a, inst, "SELL", "2025-04-10", "50", "5000")
    _bonus(world, inst, ex="2025-03-05", allotted="2025-03-05")
    statement_id = world.event(
        world.acc_a,
        inst,
        "OPENING_LOT",
        "2025-06-30",
        "150",
        "0",
        detail={
            "opening_balance_only": True,
            "demat_opening_balance": True,
            "cost_known": False,
            "acquired_known": False,
        },
    )
    _enter_opening_cost(world, statement_id)
    _ledger, _rep, lots = _open_lots_and_units(world, inst, "2025-07-01")
    assert sum((lot.remaining_units for lot in lots), D("0")) == D("150")
    assert len(lots) == 1
    assert lots[0].event_type == "OPENING_LOT"
    assert lots[0].remaining_units == D("150")
    assert lots[0].remaining_cost == D("10000")
    assert lots[0].acq_date == date(2025, 1, 1)
    assert OPENING_BONUS_NOTE in (lots[0].quality_note or "")


# ----------------------------------------------------------------------------------------------
# 5. SGB bought at issue and held in demat is listed
# ----------------------------------------------------------------------------------------------


def test_sgb_bought_at_issue_in_a_demat_account_is_listed(world: World) -> None:
    inst = world.instrument("sgb", "Sovereign Gold Bond", "IN0020999999")
    demat = world.account(PAN, "1208160012345678")
    world.event(demat, inst, "SGB_ISSUE", "2021-01-10", "10", "50000")
    world.event(demat, inst, "REDEMPTION", "2023-06-01", "10", "60000")
    ledger = load_ledger(world.conn, as_of=date(2023, 7, 1))
    report = realized_gains(ledger, "2023-24", PAN)
    (row,) = report.rows
    assert (row.term, row.section) == ("LTCG", "112")
    assert row.rule_note is not None and SGB_LISTED_NOTE in row.rule_note
    # The same bond whose form of holding is unknown (not a demat account) stays not listed.
    d = classify_disposal(
        kind="sgb",
        scheme_basis="other",
        acq_date=date(2021, 1, 10),
        sell_date=date(2023, 6, 1),
        sell_event_type="REDEMPTION",
        lot_event_type="SGB_ISSUE",
    )
    assert (d.term, d.section) == ("STCG", "SLAB")


def test_sgb_at_issue_without_a_real_depository_number_is_not_listed(world: World) -> None:
    from chavanni.core.ingest.pipeline import commit_import, preview_import

    raw = (
        "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
        f"RBI certificate,{PAN},sgb,IN0020200062,SGBAPR28I,Sovereign Gold Bond 2.50% Apr 2028,"
        "SGB_ISSUE,2020-04-28,10,4639,46390,0\n"
        f"RBI certificate,{PAN},sgb,IN0020200062,SGBAPR28I,Sovereign Gold Bond 2.50% Apr 2028,"
        "REDEMPTION,2026-04-28,10,14000,140000,0\n"
    ).encode()
    prev = preview_import(world.conn, raw, "sgb-certificate.csv")
    commit_import(world.conn, world.cfg, prev, raw)
    ledger = load_ledger(world.conn, as_of=TODAY)
    report = realized_gains(ledger, "2026-27", PAN)
    (row,) = report.rows
    assert (row.term, row.section, row.tax_rate_pct) == ("STCG", "50AA", None)
    assert "not listed" in (row.rule_note or "").lower()


def test_sgb_shown_by_a_cdsl_file_counts_as_listed_without_a_depository_number(
    world: World,
) -> None:
    inst = world.instrument("sgb", "Sovereign Gold Bond", "IN0020200062")
    demat = world.account(PAN, "DEMAT")
    with write_tx(world.conn):
        world.conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
            "quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
            "VALUES ('SGB_ISSUE', ?, ?, '2020-04-28', '10', '4639', '46390', '0', 'cas_cdsl', "
            "'cdsl-sgb', ?, '2026-01-01')",
            (demat, inst, '{"demat_opening_balance": true}'),
        )
    world.event(demat, inst, "REDEMPTION", "2026-04-28", "10", "140000")
    ledger = load_ledger(world.conn, as_of=TODAY)
    (row,) = realized_gains(ledger, "2026-27", PAN).rows
    assert (row.term, row.section) == ("LTCG", "112")
    assert row.rule_note is not None and SGB_LISTED_NOTE in row.rule_note


# ----------------------------------------------------------------------------------------------
