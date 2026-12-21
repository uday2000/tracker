"""Capital-loss set-off order: lowest-taxed gain first, labelled "not verified" (issue #61).

See docs/tax-rules.md#loss-set-off. All PANs and names are made up.
"""

from __future__ import annotations

import asyncio
import itertools
import random
import sqlite3
from dataclasses import replace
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
from chavanni.core.tax import rules
from chavanni.core.tax.gains import (
    RealizedGainRow,
    estimate_capital_gains_tax,
    ltcg_112a_headroom,
    realized_gains,
    set_off_losses,
)
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "AAAPZ6161Q"
PAN_2 = "AAAPZ6262Q"
FY = "2025-26"
LIMIT = Decimal("125000")
RATE = Decimal("12.5")
D = Decimal

_dedup = count(1)

TERM = {"112A": "LTCG", "112": "LTCG", "111A": "STCG", "SLAB": "STCG", "50AA": "STCG"}
# The rates the rule table gives each section, before and from 23 Jul 2024.
RATES = {
    "111A": (D("15"), D("20")),
    "112A": (D("10"), D("12.5")),
    "112": (D("20"), D("12.5")),
    "SLAB": (None, None),
    "50AA": (None, None),
}

def _row(section: str, gain: str | Decimal, rate: str | None | Decimal = "default") -> RealizedGainRow:
    if isinstance(rate, str) and rate == "default":
        rate = RATES[section][1]
    elif isinstance(rate, str):
        rate = D(rate)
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
        units=D("1"),
        actual_cost=D("0"),
        fmv_2018_total=None,
        grandfathered=False,
        cost_of_acquisition=D("0"),
        sale_consideration=D(gain),
        transfer_expenses=D("0"),
        stt=D("0"),
        gain=D(gain),
        term=TERM[section],
        section=section,
        tax_rate_pct=rate,
        rule_version="test",
    )

def _tax(rows: list[RealizedGainRow], limit: Decimal = LIMIT) -> tuple[Decimal, Decimal, Decimal]:
    return estimate_capital_gains_tax(rows, limit)

# --- The issue's example -----------------------------------------------------------------------

def test_slab_loss_goes_against_the_112a_gain_inside_the_exemption_before_the_111a_gain() -> None:
    """Slab-rate short-term loss 50,000, 111A gain 50,000, 112A gain 50,000: the 111A gain is taxed."""
    rows = [_row("SLAB", "-50000"), _row("111A", "50000"), _row("112A", "50000")]
    assert _tax(rows) == (D("10000.00"), D("0.00"), D("0.00"))

# --- Each loss type against each gain type (FY 2025-26: 111A 20%, 112A 12.5% over 1.25 L, 112 12.5%) ---

# A ₹40,000 loss against one gain. The 112A gain is ₹2,00,000, so ₹75,000 of it is taxed.
LOSSES = {
    "short-term 111A loss": ("111A", True),
    "short-term slab loss": ("SLAB", True),
    "long-term 112 loss": ("112", False),
    "long-term 112A loss": ("112A", False),
}
GAINS = {
    "111A": ("111A", "100000"),
    "slab": ("SLAB", "100000"),
    "112A": ("112A", "200000"),
    "112": ("112", "100000"),
}

def _expected(loss_is_short: bool, gain: str) -> tuple[str, str, str]:
    if gain == "111A":
        return ("12000.00" if loss_is_short else "20000.00", "0.00", "0.00")
    if gain == "slab":
        return ("0.00", "0.00", "0.00")
    if gain == "112A":  # (200,000 - 40,000 - 125,000) * 12.5%
        return ("0.00", "4375.00", "0.00")
    return ("0.00", "0.00", "7500.00")  # (100,000 - 40,000) * 12.5%

@pytest.mark.parametrize("gain_name", list(GAINS))
@pytest.mark.parametrize("loss_name", list(LOSSES))
def test_each_loss_type_against_each_gain_type(loss_name: str, gain_name: str) -> None:
    loss_section, is_short = LOSSES[loss_name]
    gain_section, gain = GAINS[gain_name]
    rows = [_row(loss_section, "-40000"), _row(gain_section, gain)]
    want = tuple(D(x) for x in _expected(is_short, gain_name))
    assert _tax(rows) == want

# --- The order itself ----------------------------------------------------------------------------

def test_112a_gain_above_the_exemption_is_taxed_at_its_rate_so_a_loss_saves_that_tax() -> None:
    # 112A gain 2,00,000 (75,000 over the exemption) and a short-term loss of 50,000.
    base = _tax([_row("112A", "200000")])
    assert base == (D("0.00"), D("9375.00"), D("0.00"))
    # The loss takes the taxed 75,000 down to 25,000; no saving is lost to the exemption.
    assert _tax([_row("112A", "200000"), _row("SLAB", "-50000")]) == (D("0.00"), D("3125.00"), D("0.00"))
    # A loss bigger than the taxed part saves only that part: 112A gain 2,00,000, loss 1,00,000.
    assert _tax([_row("112A", "200000"), _row("SLAB", "-100000")]) == (D("0.00"), D("0.00"), D("0.00"))

def test_loss_goes_to_112a_before_a_taxed_112_gain_but_not_past_it() -> None:
    # 112A 1,00,000 (inside the exemption) and 112 gain 50,000; short-term loss 1,20,000.
    rows = [_row("112A", "100000"), _row("112", "50000"), _row("SLAB", "-120000")]
    # 1,00,000 goes to the 112A gain (saves nothing), the last 20,000 to the 112 gain.
    assert _tax(rows) == (D("0.00"), D("0.00"), D("3750.00"))

def test_short_term_loss_is_used_before_long_term_loss_so_the_estimate_never_comes_out_lower() -> None:
    """A short-term loss can use any gain, a long-term loss only long-term gains. Using the
    short-term loss first on the lowest-taxed (long-term) gain can leave the long-term loss
    nothing to use; doing it the other way round would give less tax (here ₹0). The 112A gain is
    from before 23 Jul 2024, so it doesn't share the 112 loss's 12.5% group."""
    rows = [
        _row("112A", "100000", "10"),
        _row("111A", "100000"),
        _row("SLAB", "-100000"),  # short-term loss
        _row("112", "-100000"),  # long-term loss
    ]
    assert _tax(rows) == (D("20000.00"), D("0.00"), D("0.00"))

def test_gains_and_losses_at_the_same_rate_are_netted_first() -> None:
    """Schedule CG of Form ITR-2 adds them up before any set-off between rates."""
    # The 111A loss nets with the 111A gain; only the last 20,000 goes to the 112A gain.
    rows = [_row("111A", "80000"), _row("111A", "-100000"), _row("112A", "60000")]
    assert _tax(rows) == (D("0.00"), D("0.00"), D("0.00"))
    assert ltcg_112a_headroom(rows, LIMIT, RATE) == D("85000.00")
    # s.50AA and other slab-rate results are one group.
    rows = [_row("50AA", "-70000"), _row("SLAB", "40000"), _row("111A", "50000"), _row("112A", "50000")]
    assert _tax(rows) == (D("10000.00"), D("0.00"), D("0.00"))
    assert ltcg_112a_headroom(rows, LIMIT, RATE) == D("105000.00")
    # 112 and 112A share the 12.5% group, so the 112 loss can't go to the 10% gain first.
    rows = [_row("112A", "200000", "10"), _row("112A", "200000", "12.5"), _row("112", "-200000", "12.5")]
    assert _tax(rows) == (D("0.00"), D("7500.00"), D("0.00"))  # (200,000 - 125,000) * 10%

def test_fy_2024_25_results_at_different_rates_are_not_netted_first() -> None:
    # The 15% loss and the 20% gain are separate groups, so the loss goes to the exempt 112A gain.
    rows = [_row("111A", "-50000", "15"), _row("111A", "50000", "20"), _row("112A", "50000", "10")]
    assert _tax(rows) == (D("10000.00"), D("0.00"), D("0.00"))

def test_slab_rate_gains_come_last() -> None:
    rows = [
        _row("SLAB", "100000"),
        _row("111A", "100000", "20"),
        _row("111A", "-60000", "15"),  # short-term loss
        _row("112", "-60000"),  # long-term loss
    ]
    # The short-term loss goes to the 111A gain (the slab gain ranks last): 40,000 * 20%.
    # The long-term loss has no long-term gain to use.
    assert _tax(rows) == (D("8000.00"), D("0.00"), D("0.00"))

def test_long_term_loss_cannot_reduce_short_term_gains() -> None:
    assert _tax([_row("111A", "100000"), _row("112", "-100000")]) == (D("20000.00"), D("0.00"), D("0.00"))
    assert _tax([_row("111A", "100000"), _row("112A", "-100000")]) == (D("20000.00"), D("0.00"), D("0.00"))

# --- FY 2024-25: gains on both sides of 23 July 2024 --------------------------------------------

def test_fy_2024_25_losses_and_the_exemption_use_the_lower_rate_gains_first() -> None:
    limit = D("125000")
    # 111A: 15% before and 20% from 23 Jul 2024. A 50,000 loss takes the 15% gain first.
    rows = [_row("111A", "100000", "15"), _row("111A", "100000", "20"), _row("SLAB", "-50000")]
    assert _tax(rows, limit) == (D("27500.00"), D("0.00"), D("0.00"))  # 50,000*15% + 100,000*20%
    # 112A: 10% before, 12.5% from. The exemption and a 40,000 loss both take the 10% gain first.
    rows = [_row("112A", "100000", "10"), _row("112A", "100000", "12.5")]
    assert _tax(rows, limit) == (D("0.00"), D("9375.00"), D("0.00"))  # 75,000 * 12.5%
    rows.append(_row("SLAB", "-40000"))
    assert _tax(rows, limit) == (D("0.00"), D("4375.00"), D("0.00"))  # 35,000 * 12.5%
    # A 112A loss before 23 Jul 2024 nets with a 112A gain after it.
    rows = [_row("112A", "-30000", "10"), _row("112A", "100000", "12.5")]
    assert _tax(rows, limit) == (D("0.00"), D("0.00"), D("0.00"))
    # 112: 20% before and 12.5% from 23 Jul 2024. Lowest-taxed first means the 12.5% gain.
    rows = [_row("112", "100000", "20"), _row("112", "100000", "12.5"), _row("SLAB", "-50000")]
    assert _tax(rows, limit) == (D("0.00"), D("0.00"), D("26250.00"))  # 50,000*12.5% + 100,000*20%

def test_112a_rates_are_never_above_the_other_gain_rates_in_the_rule_table() -> None:
    """The order puts the whole 112A pool first. That is "lowest-taxed first" only while the
    highest 112A rate is not above the lowest rate of any other gain."""
    top_112a = max(rules.LTCG_112A_RATE_BEFORE_BUDGET_2024, rules.LTCG_112A_RATE_FROM_BUDGET_2024)
    others = (
        rules.STCG_111A_RATE_BEFORE_BUDGET_2024,
        rules.STCG_111A_RATE_FROM_BUDGET_2024,
        rules.LTCG_112_RATE_BEFORE_BUDGET_2024,
        rules.LTCG_112_RATE_FROM_BUDGET_2024,
    )
    assert top_112a <= min(others)

# --- Headroom follows the same function --------------------------------------------------------

GROUPS = [
    ("111A", "15"),
    ("111A", "20"),
    ("SLAB", None),
    ("112A", "10"),
    ("112A", "12.5"),
    ("112", "20"),
    ("112", "12.5"),
]

def _random_rows(rng: random.Random, scale: int) -> list[RealizedGainRow]:
    rows = []
    for section, rate in GROUPS:
        if rng.random() < 0.6:
            rows.append(_row(section, D(rng.randint(-4, 9) * scale), rate))
    return [r for r in rows if r.gain != 0]

def _slab_left(rows: list[RealizedGainRow], limit: Decimal) -> Decimal:
    return set_off_losses(rows, limit).slab_left

def _total(rows: list[RealizedGainRow], limit: Decimal) -> Decimal:
    """The estimated tax before rounding to paise."""
    so = set_off_losses(rows, limit)
    return so.tax_111a + so.tax_112a + so.tax_112

def test_random_headroom_agrees_with_the_estimate() -> None:
    """Adding a 112A gain of exactly the headroom costs nothing; ₹1 more raises the estimate or
    leaves more slab-rate gain without a loss against it."""
    rng = random.Random(61)
    raised = unchanged_nonzero = 0
    for _ in range(600):
        limit = rng.choice([D("100000"), D("125000")])
        rows = _random_rows(rng, 25000)
        rate = rng.choice(["10", "12.5"])
        headroom = ltcg_112a_headroom(rows, limit, D(rate))
        assert headroom >= 0
        base, slab = _total(rows, limit), _slab_left(rows, limit)
        new = [*rows, _row("112A", headroom, rate)]
        assert _total(new, limit) <= base and _slab_left(new, limit) <= slab, (rows, headroom)
        more = [*rows, _row("112A", headroom + D("1"), rate)]
        assert _total(more, limit) > base or _slab_left(more, limit) > slab, (rows, headroom)
        raised += 1
        unchanged_nonzero += headroom > 0
    assert raised == 600 and unchanged_nonzero > 100  # the cases are not all trivial

def test_headroom_never_falls_back_below_a_larger_gain_that_costs_tax() -> None:
    """The search assumes that once a new gain costs tax, a larger one does too."""
    rng = random.Random(109)
    for _ in range(300):
        rows = _random_rows(rng, 1)
        limit, rate = D(rng.randint(0, 5)), rng.choice(["10", "12.5"])
        base, slab = _total(rows, limit), _slab_left(rows, limit)
        free = []
        for gain in range(0, 40):
            new = [*rows, _row("112A", D(gain), rate)]
            free.append(_total(new, limit) <= base and _slab_left(new, limit) <= slab)
        assert free == sorted(free, reverse=True), (rows, limit, rate)
        headroom = ltcg_112a_headroom(rows, limit, D(rate))
        assert free[int(headroom)] and not free[int(headroom) + 1], (rows, limit, rate, headroom)

def test_headroom_counts_the_slab_rate_gain_a_loss_covers() -> None:
    # The 111A loss covers the slab gain. A new 112A gain would take the loss away from it.
    rows = [_row("SLAB", "100000"), _row("111A", "-100000")]
    assert ltcg_112a_headroom(rows, LIMIT, RATE) == D("0.00")
    assert ltcg_112a_headroom([_row("SLAB", "100000")], LIMIT, RATE) == LIMIT

def test_headroom_before_fy_2024_25_uses_that_years_rate() -> None:
    # At 10% the new gain nets with the 10% loss, so it leaves the short-term loss alone.
    rows = [_row("112A", "-50000", "10"), _row("111A", "50000", "15"), _row("50AA", "-50000")]
    assert rules.ltcg_112a_rate("2023-24") == D("10") and rules.ltcg_112a_rate("2024-25") == RATE
    assert ltcg_112a_headroom(rows, D("100000"), D("10")) == D("50000.00")

def test_headroom_with_paise() -> None:
    rows = [_row("112A", "99999.99"), _row("SLAB", "-0.50")]
    headroom = ltcg_112a_headroom(rows, LIMIT, RATE)
    assert headroom == D("25000.51")
    assert _total([*rows, _row("112A", headroom)], LIMIT) == _total(rows, LIMIT)
    assert _total([*rows, _row("112A", headroom + D("0.01"))], LIMIT) > _total(rows, LIMIT)

# --- An independent reference, one rupee at a time -----------------------------------------------

def _ref_tax(units: list[tuple[str, D | None]], limit: int) -> D:
    """Tax of single-rupee gains `(section, rate)`: 112A units pay beyond the lowest `limit` ones."""
    total = D("0")
    a = sorted(rate for section, rate in units if section == "112A" and rate is not None)
    total += sum((rate / 100 for rate in a[limit:]), D("0"))
    total += sum((rate / 100 for section, rate in units if section in ("111A", "112") and rate), D("0"))
    return total

def _ref_total(
    gains: list[tuple[str, D | None]], sequence: tuple[str, ...], limit: int
) -> D:
    """Set each loss rupee (`"short"` or `"long"`, in this order) against the eligible gain rupee
    whose removal saves the least tax."""
    units = list(gains)
    for kind in sequence:
        best: tuple[tuple[D, int, int], int] | None = None
        for i, (section, _rate) in enumerate(units):
            if kind == "long" and section not in ("112A", "112"):
                continue
            saving = D("999") if section == "SLAB" else _ref_tax(units, limit) - _ref_tax(
                units[:i] + units[i + 1 :], limit
            )
            # Equal saving: use a long-term gain first, and 112A before 112.
            key = (saving, 0 if section in ("112A", "112") else 1, 0 if section == "112A" else 1)
            if best is None or key < best[0]:
                best = (key, i)
        if best is not None:
            del units[best[1]]
    return _ref_tax(units, limit)

def _random_case(rng: random.Random) -> tuple[list[RealizedGainRow], list[tuple[str, D | None]], int, int, int]:
    limit = rng.randint(2, 6)
    rows = []
    for section, rate in GROUPS:
        amount = rng.randint(-4, 7) if rng.random() < 0.7 else 0
        if amount:
            rows.append(_row(section, D(amount), rate))
    gains: list[tuple[str, D | None]] = []
    short_loss = long_loss = 0
    # 112 and 112A results of opposite sign at the same rate are netted before anything else.
    netted = {(r.section, r.tax_rate_pct): r.gain for r in rows}
    for rate in (D("20"), D("12.5"), D("10")):
        a, b = netted.get(("112A", rate), D("0")), netted.get(("112", rate), D("0"))
        if a * b < 0:
            netted["112A", rate], netted["112", rate] = (
                (a + b, D("0")) if abs(a) >= abs(b) else (D("0"), a + b)
            )
    for r in (replace(r, gain=netted[r.section, r.tax_rate_pct]) for r in rows):
        if r.gain > 0:
            gains += [(r.section, r.tax_rate_pct)] * int(r.gain)
        elif r.term == "STCG":
            short_loss += int(-r.gain)
        else:
            long_loss += int(-r.gain)
    return rows, gains, short_loss, long_loss, limit

def test_estimate_is_the_higher_of_the_two_loss_orders_in_a_rupee_by_rupee_reference() -> None:
    rng = random.Random(6161)
    for _ in range(400):
        rows, gains, short_loss, long_loss, limit = _random_case(rng)
        short_first = _ref_total(gains, ("short",) * short_loss + ("long",) * long_loss, limit)
        long_first = _ref_total(gains, ("long",) * long_loss + ("short",) * short_loss, limit)
        assert _total(rows, D(limit)) == max(short_first, long_first), (rows, limit)
def _db(tmp_path: Path) -> tuple[sqlite3.Connection, dict[str, int]]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    accounts: dict[str, int] = {}
    with write_tx(conn):
        for i, pan in enumerate((PAN, PAN_2)):
            conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, ?, ?, '2023-01-01')",
                (pan, f"Test Person {i}", int(i == 0)),
            )
            accounts[pan] = int(
                conn.execute(
                    "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at)"
                    " VALUES ('demat', 'TestBroker', ?, ?, '2023-01-01')",
                    (f"TB{i}", pan),
                ).lastrowid
            )
    return conn, accounts

def _round_trip(
    conn: sqlite3.Connection, acc: int, *, kind: str, basis: str, buy: date, sell: date, gain: str
) -> None:
    inst = conn.execute("INSERT INTO instruments (kind, name) VALUES (?, ?)", (kind, f"Test {next(_dedup)}")).lastrowid
    conn.execute(
        "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source)"
        " VALUES (?, '1990-01-01', ?, 'user')",
        (inst, basis),
    )
    for etype, d, amount in (("BUY", buy, "200000"), ("SELL", sell, str(D("200000") + D(gain)))):
        conn.execute(
            """
            INSERT INTO ledger_events (
                event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees,
                source_kind, dedup_key, created_at
            ) VALUES (?, ?, ?, ?, '100', ?, ?, '0', 'manual', ?, '2023-01-01')
            """,
            (etype, acc, inst, d.isoformat(), str(D(amount) / 100), amount, f"k{next(_dedup)}"),
        )

def _example_setup(conn: sqlite3.Connection, acc: int) -> None:
    # Slab-rate loss (specified fund bought after 1 Apr 2023), 111A gain and 112A gain, each 50,000.
    _round_trip(conn, acc, kind="mutual_fund", basis="specified_mf", buy=date(2024, 4, 1), sell=date(2025, 9, 1), gain="-50000")
    _round_trip(conn, acc, kind="equity", basis="equity_oriented", buy=date(2025, 5, 2), sell=date(2025, 8, 1), gain="50000")
    _round_trip(conn, acc, kind="equity", basis="equity_oriented", buy=date(2023, 4, 3), sell=date(2025, 6, 2), gain="50000")

def test_realized_gains_for_the_example_setup_and_its_labels(tmp_path: Path) -> None:
    conn, accounts = _db(tmp_path)
    with write_tx(conn):
        _example_setup(conn, accounts[PAN])
    rep = realized_gains(load_ledger(conn, as_of=date(2026, 3, 31)), FY, PAN)
    assert rep.estimated_stcg_111a_tax == D("10000.00")
    assert rep.estimated_ltcg_112a_tax == D("0.00")
    assert rep.estimated_ltcg_112_tax == D("0.00")
    # What the page shows beside the estimate follows the same function.
    # The short-term loss took the whole 112A gain, so none of the exemption is used up.
    assert rep.ltcg_112a_exemption_used == D("0.00")
    assert rep.ltcg_112a_taxable == D("0.00")
    assert rep.ltcg_112a_headroom == D("125000.00")

def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Config]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    conn = connect_rw(cfg.db_path)
    sess = create_session(conn, scope="full")
    conn.close()
    monkeypatch.setattr(clock, "now_utc", lambda: datetime(2026, 4, 1, 6, 0, tzinfo=UTC))
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client, cfg