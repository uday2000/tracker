"""Statement balances in lists, whose statement didn't fit, and trial sales after a merger (PR #149).

Found by a reviewer. All names, PANs and figures are made up.
"""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from chavanni.core import clock
from chavanni.core.ledger.corporate_actions import create_action, parse_draft
from chavanni.core.ledger.engine import compute_reconcile, load_ledger, replay_lots
from chavanni.core.tax.gains import realized_gains, tax_harvesting
from tests.ledger.test_isin_changes_dates import _cdsl, _demat, _import
from tests.support.corporate_action_world import PAN_A, PAN_B, World, bump_far_ids

D = Decimal
BO_A, BO_B = "1208160011111111", "1208160022222222"
OLD, NEW, THIRD = "INE000A01011", "INE000A01029", "INE000A01037"
TODAY = date(2026, 12, 10)
FY = "2026-27"
BALANCE = {"opening_balance_only": True, "demat_opening_balance": True}

@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "now_utc", lambda: datetime(2026, 12, 10, 6, 0, tzinfo=UTC))

def _world(tmp_path: Path) -> World:
    w = bump_far_ids(World(tmp_path))
    w.old = w.instrument(name="OLD Ltd", isin=OLD)
    w.new = w.instrument(name="NEW Ltd", isin=NEW)
    w.third = w.instrument(name="THIRD Ltd", isin=THIRD)
    return w

@pytest.fixture
def world(tmp_path: Path):
    w = _world(tmp_path)
    yield w
    w.conn.close()

def _act(w: World, kind: str, day: str, num: str = "1", den: str = "1", **more) -> None:
    create_action(
        w.conn,
        parse_draft(
            instrument_id=w.old,
            action_kind=kind,
            ex_date=day,
            ratio_num=num,
            ratio_den=den,
            new_instrument_id=w.new,
            **more,
        ),
    )

def _ledger(w: World):
    return load_ledger(w.conn, as_of=TODAY)

# --- 1: the list shows what a statement's balance adds, also for a share with a merger ---------

@pytest.mark.parametrize("merged", [False, True])
def test_list_shows_the_units_a_statement_balance_adds(world: World, merged: bool) -> None:
    demat = _demat(world, BO_A)
    world.buy(demat, world.old, "2023-05-10", "60", "12000")
    opening = world.event(
        demat, world.old, "OPENING_LOT", "2023-05-31", "100", "0", detail=BALANCE
    )
    if merged:
        _act(world, "MERGER", "2023-05-20")
    ledger = _ledger(world)
    row = next(ev for ev in ledger.listed_events if ev.id == opening)
    assert (row.quantity, row.statement_units, row.trade_date) == (D(40), D(100), date(2023, 5, 31))
    assert row.instrument_id == world.old and row.printed_date is None
    assert [ev.id for ev in ledger.listed_events] == sorted(ev.id for ev in ledger.listed_events)

# --- 2: one person's statement says nothing about another person ------------------------------
def _account(w: World, ext: str) -> int:
    return int(w.conn.execute("SELECT id FROM accounts WHERE external_id = ?", (ext,)).fetchone()[0])

# --- 3: the trial sale of harvesting has the shares that came from another company -------------

def _other_gain(w: World, demat: int) -> None:
    w.buy(demat, w.third, "2024-01-10", "1000", "100000")
    w.sell(demat, w.third, "2026-06-10", "1000", "499000")

def _enter(ledger, options) -> list[tuple[Decimal, Decimal]]:
    """(gain, tax saved) of each option when the sales are entered one after another."""
    out = []
    before = _tax(realized_gains(ledger, FY, PAN_A))
    for option in options:
        sale = replace(
            ledger.events[0],
            id=max(ev.id for ev in ledger.events) + 1,
            event_type="SELL",
            account_id=option.account_id,
            instrument_id=option.instrument_id,
            stored_instrument_id=None,
            trade_date=TODAY,
            quantity=option.units,
            price=option.price,
            amount=option.sale_amount,
            statement_units=None,
            detail={},
        )
        ledger = replace(ledger, events=[*ledger.events, sale], memo=dict(ledger.memo))
        after = realized_gains(ledger, FY, PAN_A, replay=replay_lots(ledger))
        gain = sum((r.gain for r in after.rows if r.sell_event_id == sale.id), D(0))
        out.append((gain, before - _tax(after)))
        before = _tax(after)
    return out

def _tax(report) -> Decimal:
    return (
        report.estimated_stcg_111a_tax
        + report.estimated_ltcg_112a_tax
        + report.estimated_ltcg_112_tax
    )

def _check(ledger) -> int:
    """Every suggested sale has the gain that the same sale has once it is entered."""
    report = tax_harvesting(ledger, FY, PAN_A)
    for options in (report.loss_suggestions, report.gain_suggestions):
        entered = _enter(ledger, options)
        assert [gain for gain, _saved in entered] == [o.total_gain for o in options]
        if options is report.loss_suggestions:
            assert all(gain < 0 for gain, _saved in entered)
    return len(report.loss_suggestions) + len(report.gain_suggestions)

def test_harvesting_calls_a_gain_on_merged_shares_a_gain(world: World) -> None:
    demat = _demat(world, BO_A)
    _other_gain(world, demat)
    world.buy(demat, world.old, "2020-01-10", "100", "10100")
    world.buy(demat, world.new, "2024-09-10", "300", "90000")
    _act(world, "MERGER", "2023-06-01")
    world.price(world.new, "250")
    ledger = _ledger(world)
    _check(ledger)
    # The oldest 100 shares have a gain of 14,900, the other 300 a loss of 15,000.
    (option,) = tax_harvesting(ledger, FY, PAN_A).loss_suggestions
    assert (option.units, option.total_gain) == (D(400), D(-100))

@pytest.mark.parametrize("kind", ["MERGER", "DEMERGER"])
def test_harvesting_finds_the_loss_on_shares_from_another_company(world: World, kind: str) -> None:
    demat = _demat(world, BO_A)
    _other_gain(world, demat)
    world.buy(demat, world.old, "2020-01-10", "700", "70700")
    half = {"new_cost_pct": "50"} if kind == "DEMERGER" else {}
    _act(world, kind, "2023-06-01", **half)
    world.price(world.new, "25")
    ledger = _ledger(world)
    (option,) = tax_harvesting(ledger, FY, PAN_A).loss_suggestions
    loss = D(-53200) if kind == "MERGER" else D(-17850)
    assert (option.instrument_id, option.units, option.total_gain) == (world.new, D(700), loss)
    ((gain, saved),) = _enter(ledger, [option])
    assert gain == loss and saved > 0

def test_random_suggestions_match_the_entered_sales(tmp_path: Path) -> None:
    suggested = 0
    for seed in range(24):
        rng = random.Random(seed)
        w = _world(tmp_path / str(seed))
        demats = [_demat(w, BO_A), _demat(w, BO_B)]
        _other_gain(w, demats[0])
        start = date(2023, 1, 10)
        for n in range(rng.randint(2, 6)):
            share = rng.choice((w.old, w.old, w.new)) if n else w.old
            day = start + timedelta(days=rng.randint(0, 1300))
            if share == w.old:
                day = start + timedelta(days=rng.randint(0, 400))
            units = rng.randint(1, 60) * 10
            cost = units * rng.randint(50, 400)
            w.buy(rng.choice(demats), share, day.isoformat(), str(units), str(cost))
        kind = rng.choice(("MERGER", "DEMERGER"))
        more = {"new_cost_pct": str(rng.choice((20, 50)))} if kind == "DEMERGER" else {}
        # Some within nine months before the sale, with a bonus of the old share before it.
        ex = rng.choice(("2024-06-03", "2026-10-05"))
        if rng.random() < 0.5:
            w.action(w.old, "BONUS", "2026-07-06" if ex > "2026" else "2024-03-04", "1", "1")
        _act(w, kind, ex, *rng.choice((("1", "1"), ("1", "2"), ("3", "2"))), **more)
        for share in (w.old, w.new):
            w.price(share, str(rng.randint(50, 400)))
        suggested += _check(_ledger(w))
        w.conn.close()
    assert suggested >= 12

def _suggested(w: World) -> list[tuple[Decimal, Decimal]]:
    report = tax_harvesting(_ledger(w), FY, PAN_A)
    return [
        (o.units, o.total_gain)
        for options in (report.loss_suggestions, report.gain_suggestions)
        for o in options
        if o.instrument_id == w.new
    ]

def test_harvesting_suggests_the_same_units_as_without_the_merger(tmp_path: Path) -> None:
    """Person B's shares go through the same merger, which numbers the lots differently."""
    partial = 0
    for seed in range(30):
        rng = random.Random(seed)
        rows = []
        if seed == 0:
            # The reviewer's case: 35,000 of losses are needed, 250 units give them.
            rows = [("B", 0, 50, 100), ("A", 60, 100, 300), ("A", 425, 500, 100)]
            price, other = 40, 160000
        else:
            for n in range(rng.randint(2, 7)):
                who = rng.choice("AAB") if n else "A"
                rows.append((who, rng.randint(0, 1200), rng.randint(5, 60) * 10, rng.randint(40, 400)))
            price, other = rng.randint(30, 400), rng.randint(126, 200) * 1000
        found = []
        for merged in (True, False):
            w = _world(tmp_path / f"{seed}{merged}")
            demats = {"A": _demat(w, BO_A), "B": _demat(w, BO_B, PAN_B)}
            w.buy(demats["A"], w.third, "2024-01-10", "1000", "100000")
            w.sell(demats["A"], w.third, "2026-06-10", "1000", str(100000 + other))
            for who, days, units, each in rows:
                day = (date(2020, 1, 5) + timedelta(days=days)).isoformat()
                w.buy(demats[who], w.old if merged else w.new, day, str(units), str(units * each))
            if merged:
                _act(w, "MERGER", "2023-06-05")
            w.price(w.new, str(price))
            found.append(_suggested(w))
            w.conn.close()
        assert found[0] == found[1], seed
        if seed == 0:
            assert found[0][0] == (D(250), D(-35000))
        held = sum(units for who, _days, units, _each in rows if who == "A")
        partial += any(units != held for units, _gain in found[0])
    assert partial >= 5
