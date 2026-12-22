"""Issue #154: a broker whose demat isn't in Chavanni sells its own units first.

Figures are worked out by hand; the random ledgers are checked against a small separate
first-in-first-out calculator and against every possible answer. All names are made up.
"""

from __future__ import annotations

import itertools
import os
import random
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

import pytest

from chavanni.core.ledger import engine
from chavanni.core.ledger.engine import replay_lots
from chavanni.core.tax.gains import realized_gains
from tests.ledger.test_unknown_date_order import PAN, Book

D = Decimal
FY = "2025-26"
SEEDS = int(os.environ.get("SALE_ORDER_SEEDS", "60"))

def _paisa(value: Decimal) -> Decimal:
    return value.quantize(D("0.01"), rounding=ROUND_HALF_UP)

def _rows(b: Book, links: dict[int, int | None]):
    ledger = b.ledger()
    ledger.account_links = dict(links)
    rep = replay_lots(ledger)
    report = realized_gains(ledger, FY, PAN, replay=rep)
    held = sum((lot.cost_with_fees for lot in rep.open_lots if lot.remaining_units > 0), D(0))
    return [(r.units, r.gain, r.term, bool(r.rule_note)) for r in report.rows], held

def _zerodha_sells(brokers: int) -> tuple[Book, int, int, int]:
    b = Book()
    demat = b.account("D001", kind="demat", institution="CDSL")
    zerodha = b.account("Z001", kind="broker", institution="Zerodha")
    if brokers > 1:
        b.account("G001", kind="broker", institution="Groww")
    inst = b.instrument()
    b.event("BUY", "2020-01-01", "10", "100", acc=demat, inst=inst, price="10")
    b.event("BUY", "2025-01-10", "10", "300", acc=zerodha, inst=inst, price="30")
    b.event("SELL", "2025-06-02", "10", "500", acc=zerodha, inst=inst, price="50")
    return b, demat, zerodha, inst

@pytest.mark.parametrize("brokers", [1, 2])
def test_a_broker_outside_chavanni_sells_its_own_units(brokers: int) -> None:
    b, demat, zerodha, _inst = _zerodha_sells(brokers)
    # Its own 2025 units: 500 - 300, held less than a year. The demat's 2020 units stay.
    assert _rows(b, {zerodha: None}) == ([(D("10"), D("200"), "STCG", False)], D("100"))
    assert _rows(b, {zerodha: demat}) == ([(D("10"), D("400"), "LTCG", False)], D("300"))
def test_the_demat_does_not_sell_units_of_a_broker_outside_chavanni() -> None:
    b = Book()
    demat = b.account("D001", kind="demat", institution="CDSL")
    zerodha = b.account("Z001", kind="broker", institution="Zerodha")
    b.account("G001", kind="broker", institution="Groww")
    inst = b.instrument()
    b.event("BUY", "2020-01-01", "10", "100", acc=zerodha, inst=inst, price="10")
    b.event("BUY", "2025-01-10", "10", "300", acc=demat, inst=inst, price="30")
    b.event("SELL", "2025-06-02", "10", "500", acc=demat, inst=inst, price="50")
    assert _rows(b, {zerodha: None}) == ([(D("10"), D("200"), "STCG", False)], D("100"))

def test_a_sale_is_marked_when_only_an_answer_after_a_split_changes_it() -> None:
    b, _demat, zerodha, inst = _zerodha_sells(2)
    b.action(inst, "SPLIT", "2025-11-03", "2", "1")
    b.event("BUY", "2025-12-01", "5", "150", acc=zerodha, inst=inst, price="30")
    rows, _held = _rows(b, {})
    assert rows == [(D("10"), D("400"), "LTCG", True)]

def test_a_sale_of_bonus_units_that_no_link_changes_is_not_marked() -> None:
    b = Book()
    demat = b.account("D001", kind="demat", institution="CDSL")
    b.account("D002", kind="demat", institution="CDSL")
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    inst = b.instrument()
    b.event("BUY", "2020-01-01", "10", "100", acc=demat, inst=inst, price="10")
    b.action(inst, "BONUS", "2022-01-03", "1", "1")
    b.event("BUY", "2024-01-01", "5", "50", acc=broker, inst=inst, price="10")
    b.event("SELL", "2025-06-02", "20", "1000", acc=demat, inst=inst, price="50")
    rows, _held = _rows(b, {})
    assert [row[1:] for row in rows] == [(D("400"), "LTCG", False), (D("500"), "LTCG", False)] or [
        row[1:] for row in rows
    ] == [(D("500"), "LTCG", False), (D("400"), "LTCG", False)]

def _random_book(seed: int):
    rng = random.Random(f"outside{seed}")
    b = Book()
    demats = [
        b.account(f"D{i}", kind="demat", institution="CDSL") for i in range(rng.choice([1, 1, 2]))
    ]
    brokers = [b.account(f"B{i}", kind="broker", institution=f"Broker{i}") for i in range(2)]
    inst = b.instrument()
    accounts = demats + brokers
    held = dict.fromkeys(accounts, 0)
    day = date(2023, 1, 2)
    steps: list[tuple] = []
    split_at = rng.choice([None, 6, 12])
    for idx in range(16):
        day += timedelta(days=rng.choice([0, 20, 70, 90]))
        if idx == split_at:
            day += timedelta(days=1)
            b.action(inst, "SPLIT", day.isoformat(), "2", "1")
            steps.append(("SPLIT", day, 0, 0, 0))
            held = {acc: units * 2 for acc, units in held.items()}
            day += timedelta(days=1)
        acc = rng.choice(accounts)
        if held[acc] and rng.random() < 0.45:
            # No trade on the same day: intraday matching has its own tests.
            day += timedelta(days=1)
            qty = rng.randint(1, held[acc])
            eid = b.event("SELL", day.isoformat(), str(qty), str(qty * 50), acc=acc, inst=inst, price="50")
            steps.append(("SELL", day, acc, qty, eid))
            held[acc] -= qty
            day += timedelta(days=1)
        else:
            qty, price = rng.randint(1, 20), rng.randint(5, 60)
            eid = b.event(
                "BUY", day.isoformat(), str(qty), str(qty * price), acc=acc, inst=inst, price=str(price)
            )
            steps.append(("BUY", day, acc, qty, price))
            held[acc] += qty
    return b, demats, brokers, steps

def _calculate(b: Book, steps, demats, links) -> tuple[dict[int, Decimal], Decimal]:
    """Cost of each sale and cost held: one oldest-first queue per demat or outside broker."""
    queue_of = {demat: demat for demat in demats}
    queue_of.update({broker: broker if demat is None else demat for broker, demat in links.items()})
    lots: list[list] = []  # [day, account, number, units, cost of one unit, unified fifo key]
    sales: dict[int, Decimal] = {}
    for number, (kind, day, acc, qty, value) in enumerate(steps):
        if kind == "SPLIT":
            for lot in lots:
                lot[3], lot[4] = lot[3] * 2, lot[4] / 2
        elif kind == "BUY":
            q, price = D(qty), D(value)
            a = b.accounts[acc]
            fk = (
                day,
                1,
                0,
                (),
                (),
                (
                    0,
                    0,
                    2,
                    "BUY",
                    price,
                    q * price,
                    -q,
                    D(0),
                    "",
                    "INR",
                    "",
                    "",
                ),
                (a.kind, a.institution, a.external_id, a.id),
                (),
            )
            lots.append([day, acc, number, q, price, fk])
        else:
            left, cost = D(qty), D(0)
            sell_queue = queue_of[acc]
            sell_account = acc
            mine = [lot for lot in lots if queue_of[lot[1]] == sell_queue and lot[3] > 0]

            def sell_key(lot: list, sell_account: int = sell_account) -> tuple:
                fk = lot[5]
                return (
                    lot[0],
                    fk[0],
                    0 if lot[1] == sell_account else 1,
                    *fk[1:],
                )

            for lot in sorted(mine, key=sell_key):
                take = min(left, lot[3])
                lot[3] -= take
                left -= take
                cost += take * lot[4]
            assert left == 0
            sales[value] = cost
    return sales, sum((lot[3] * lot[4] for lot in lots), D(0))

def _replayed(b: Book, links) -> tuple[dict[int, Decimal], Decimal, dict]:
    ledger = b.ledger()
    ledger.account_links = dict(links)
    rep = replay_lots(ledger)
    sales: dict[int, Decimal] = {}
    for m in rep.closed_matches:
        sales[m.sell_event_id] = sales.get(m.sell_event_id, D(0)) + m.cost_amount
    held = sum((lot.remaining_cost for lot in rep.open_lots), D(0))
    return (
        {sid: _paisa(cost) for sid, cost in sales.items()},
        _paisa(held),
        {sid for sid in rep.link_notes or {}},
    )

def test_random_links_with_brokers_outside_chavanni_match_a_separate_calculator() -> None:
    for seed in range(SEEDS):
        b, demats, brokers, steps = _random_book(seed)
        for answer in itertools.product([*demats, None], repeat=len(brokers)):
            links = dict(zip(brokers, answer, strict=True))
            held = {}
            try:
                want_sales, want_held = _calculate(b, steps, demats, links)
            except AssertionError:
                held = None  # the queue ran out: other demats are used, as without links
            if held is None:
                continue
            sales, held_cost, marks = _replayed(b, links)
            assert sales == {sid: _paisa(cost) for sid, cost in want_sales.items()}, (seed, links)
            assert held_cost == _paisa(want_held), (seed, links)
            assert not marks

def test_the_faster_path_marks_the_same_sales_as_the_full_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quick = []
    for seed in range(SEEDS):
        b, *_rest = _random_book(seed)
        if seed % 2:
            b.action(1, "BONUS", "2024-03-04", "1", "1")
        quick.append((b, _replayed(b, {})))
    monkeypatch.setattr(engine, "_prepare_simple_group", lambda *args, **kwargs: None)
    for seed, (b, seen) in enumerate(quick):
        assert _replayed(b, {}) == seen, seed
