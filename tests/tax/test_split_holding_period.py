"""Holding period of split shares (issue #68). All PANs and names are made up.

docs/tax-rules.md#corporate-actions-and-transfers, decision 1 (not verified):

- a gain on a lot that went through a split or consolidation counts as acquired on the split
  date (ex-date, as no allotment date is recorded), and a split after 31 Jan 2018 means no
  31-Jan-2018 value;
- a loss keeps the original purchase date;
- the gain or loss is decided per lot row, from the actual cost, before any 31-Jan-2018 value;
- every such row says "Not verified".

Every figure below was worked out by hand from that rule. FY 2025-26 rates: 111A 20%, 112A 12.5%,
112A exemption 1,25,000; FY 2026-27 the same.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, date, datetime, time
from decimal import Decimal
from itertools import count
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.analytics.risk_notes import compute_risk_notes
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ledger.engine import load_ledger, replay_lots
from chavanni.core.pans import pan_ids
from chavanni.core.tax.gains import (
    export_schedule_112a_csv,
    has_approaching_ltcg_lot,
    realized_gains,
    tax_harvesting,
)
from chavanni.core.tax.rules import classify_disposal, open_lot_term
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "AAAPZ6868Q"
D = Decimal
_dedup = count(1)

FY25 = "2025-26"
FY26 = "2026-27"

def _d(s: str) -> date:
    return date.fromisoformat(s)

class Book:
    """One PAN with two demat accounts and one equity instrument."""

    def __init__(self, tmp_path: Path, *, nav_2018: str | None = None) -> None:
        self.cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
        self.cfg.ensure_dirs()
        migrate(self.cfg.db_path)
        self.conn = connect_rw(self.cfg.db_path)
        with write_tx(self.conn):
            self.conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test Person', 1, '2016-01-01')",
                (PAN,),
            )
            self.acc = self._account("A1")
            self.acc2 = self._account("A2")
            self.inst = int(
                self.conn.execute(
                    "INSERT INTO instruments (kind, isin, name) VALUES ('equity', 'INE680T01A01', 'Test Splitco Ltd')"
                ).lastrowid
            )
            self.conn.execute(
                "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source)"
                " VALUES (?, '1990-01-01', 'equity_oriented', 'test')",
                (self.inst,),
            )
            if nav_2018 is not None:
                self.conn.execute(
                    "INSERT INTO nav_2018_01_31 (instrument_id, fmv, source) VALUES (?, ?, 'test')",
                    (self.inst, nav_2018),
                )

    def _account(self, ext: str) -> int:
        return int(
            self.conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at)"
                " VALUES ('demat', 'TestBroker', ?, ?, '2016-01-01')",
                (ext, PAN),
            ).lastrowid
        )

    def instrument(self, kind: str, basis: str, name: str) -> int:
        with write_tx(self.conn):
            inst = int(
                self.conn.execute(
                    "INSERT INTO instruments (kind, isin, name) VALUES (?, ?, ?)",
                    (kind, f"INE{next(_dedup):04d}01010", name),
                ).lastrowid
            )
            self.conn.execute(
                "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source)"
                " VALUES (?, '1990-01-01', ?, 'test')",
                (inst, basis),
            )
        return inst

    def event(
        self,
        etype: str,
        day: str,
        qty: str,
        amount: str,
        *,
        acc: int | None = None,
        detail: dict | None = None,
        source: str = "manual",
        inst: int | None = None,
        fees: str = "0",
    ) -> None:
        with write_tx(self.conn):
            self.conn.execute(
                """
                INSERT INTO ledger_events (
                    event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees,
                    source_kind, dedup_key, detail, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '2016-01-01')
                """,
                (
                    etype,
                    acc or self.acc,
                    inst or self.inst,
                    day,
                    qty,
                    str(D(amount) / D(qty)),
                    amount,
                    fees,
                    source,
                    f"k{next(_dedup)}",
                    json.dumps(detail or {}),
                ),
            )

    def buy(
        self, day: str, qty: str, amount: str, *, acc: int | None = None, inst: int | None = None
    ) -> None:
        self.event("BUY", day, qty, amount, acc=acc, inst=inst)

    def sell(
        self,
        day: str,
        qty: str,
        amount: str,
        *,
        acc: int | None = None,
        inst: int | None = None,
        fees: str = "0",
    ) -> None:
        self.event("SELL", day, qty, amount, acc=acc, inst=inst, fees=fees)

    def action(self, kind: str, day: str, num: str, den: str, *, inst: int | None = None) -> None:
        with write_tx(self.conn):
            self.conn.execute(
                "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, ratio_den,"
                " source, created_at) VALUES (?, ?, ?, ?, ?, 'test', '2016-01-01')",
                (inst or self.inst, kind, day, num, den),
            )

    def split(self, day: str, num: str, den: str = "1", *, inst: int | None = None) -> None:
        self.action("SPLIT", day, num, den, inst=inst)

    def price(self, day: str, price: str) -> None:
        with write_tx(self.conn):
            self.conn.execute(
                "INSERT INTO prices (instrument_id, as_of, source, price) VALUES (?, ?, 'manual', ?)",
                (self.inst, day, price),
            )

    def gains(self, fy: str, as_of: str):
        return realized_gains(load_ledger(self.conn, as_of=_d(as_of)), fy, PAN)

@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)

def _pin_today(monkeypatch: pytest.MonkeyPatch, d: date) -> None:
    instant = datetime.combine(d, time(12, 0), tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: instant)

def _example_setup(tmp_path: Path, sale_amount: str) -> Book:
    """100 shares bought 1 Jun 2023 for 1,00,000; split 1:5 on 1 Mar 2025; 500 sold 1 Sep 2025."""
    b = Book(tmp_path)
    b.buy("2023-06-01", "100", "100000")
    b.split("2025-03-01", "5")
    b.sell("2025-09-01", "500", sale_amount)
    return b

# --- The issue's examples -----------------------------------------------------------------------

def test_gain_on_split_shares_is_111a_stcg_from_the_split_date(tmp_path: Path) -> None:
    rep = _example_setup(tmp_path, "300000").gains(FY25, "2025-12-31")
    (r,) = rep.rows
    assert r.gain == D("200000.00")
    # 1 Mar 2025 to 1 Sep 2025 is 184 days: inside 12 months of the split.
    assert (r.term, r.section, r.tax_rate_pct) == ("STCG", "111A", D("20"))
    assert r.holding_days == 184
    assert r.acq_date == _d("2023-06-01")  # the original date is kept...
    assert r.holding_from == _d("2025-03-01")  # ...and the term runs from the split
    assert r.rule_note is not None and r.rule_note.startswith("Not verified")
    assert "1 Mar 2025" in r.rule_note
    assert rep.stcg_111a_gain == D("200000.00") and rep.ltcg_112a_gain == D("0.00")
    assert rep.estimated_stcg_111a_tax == D("40000.00")  # not 9,375 of 112A tax
    assert rep.estimated_ltcg_112a_tax == D("0.00")

def test_loss_on_the_same_split_lot_keeps_the_original_date(tmp_path: Path) -> None:
    rep = _example_setup(tmp_path, "40000").gains(FY25, "2025-12-31")
    (r,) = rep.rows
    assert r.gain == D("-60000.00")
    # 1 Jun 2023 to 1 Sep 2025 is 731 + 92 = 823 days: a long-term loss.
    assert (r.term, r.section, r.holding_days) == ("LTCG", "112A", 823)
    assert r.holding_from == _d("2023-06-01")
    assert r.rule_note is not None and r.rule_note.startswith("Not verified")
    assert rep.ltcg_112a_gain == D("-60000.00")

def test_a_gain_of_exactly_zero_is_not_a_gain(tmp_path: Path) -> None:
    (r,) = _example_setup(tmp_path, "100000").gains(FY25, "2025-12-31").rows
    assert r.gain == D("0.00") and r.term == "LTCG" and r.holding_from == _d("2023-06-01")

def test_lot_without_a_split_is_unchanged(tmp_path: Path) -> None:
    b = Book(tmp_path)
    b.buy("2023-06-01", "500", "100000")
    b.sell("2025-09-01", "500", "300000")
    (r,) = b.gains(FY25, "2025-12-31").rows
    assert (r.term, r.section, r.holding_days) == ("LTCG", "112A", 823)
    assert r.holding_from == r.acq_date == _d("2023-06-01")
    assert r.rule_note is None

# --- 31-Jan-2018 value --------------------------------------------------------------------------

def _grandfather_book(tmp_path: Path, split_day: str, sale_amount: str) -> Book:
    """100 shares bought 1 Mar 2016 for 90,000 (31-Jan-2018 value 1,200 before a 1:2 split)."""
    b = Book(tmp_path, nav_2018="1200")
    b.buy("2016-03-01", "100", "90000")
    b.split(split_day, "2")
    b.sell("2026-07-01", "200", sale_amount)
    return b

def test_split_after_jan_2018_gets_no_31_jan_2018_value_on_a_gain(tmp_path: Path) -> None:
    rep = _grandfather_book(tmp_path, "2021-06-01", "360000").gains(FY26, "2026-12-31")
    (r,) = rep.rows
    assert not r.grandfathered and r.fmv_2018_total is None
    assert r.cost_of_acquisition == D("90000.00") and r.gain == D("270000.00")
    assert (r.term, r.section) == ("LTCG", "112A")  # 5 years after the split
    assert r.holding_from == _d("2021-06-01") and r.acq_date == _d("2016-03-01")
    assert r.rule_note is not None and "31-Jan-2018" in r.rule_note
    assert "Schedule 112A" not in r.rule_note
    assert "After 31st Jan 2018" in export_schedule_112a_csv(rep)

def _fees_book(tmp_path: Path, sale_amount: str) -> Book:
    """100 shares bought 1 Jun 2016 for 1,00,000 (31-Jan-2018 value 5,000 each before a 1:2 split on
    1 Jun 2021), sold as 200 on 1 Sep 2025 with 6,000 of selling costs; plus an unsplit long-term
    lot sold the same year at a gain of 2,00,000."""
    b = Book(tmp_path, nav_2018="5000")
    b.buy("2016-06-01", "100", "100000")
    b.split("2021-06-01", "2")
    b.sell("2025-09-01", "200", sale_amount, fees="6000")
    other = b.instrument("equity", "equity_oriented", "Test Plainco Ltd")
    b.buy("2021-01-10", "100", "100000", inst=other)
    b.sell("2025-09-01", "100", "300000", inst=other)
    return b

def test_split_after_jan_2018_never_gets_the_value_even_when_selling_costs_make_a_loss(
    tmp_path: Path,
) -> None:
    """Sale 1,05,000 less 6,000 costs is 1,000 below the actual cost 1,00,000. Gross sale price
    above the cost would let the 31-Jan-2018 value lift the cost to 1,05,000 and the loss to 6,000:
    a lot split after 31 Jan 2018 gets no value at a gain or a loss."""
    rep = _fees_book(tmp_path, "105000").gains(FY25, "2025-12-31")
    row = next(r for r in rep.rows if r.units == D("200"))
    assert not row.grandfathered and row.fmv_2018_total is None
    assert row.cost_of_acquisition == D("100000.00") and row.gain == D("-1000.00")
    assert row.holding_from == _d("2016-06-01") and row.term == "LTCG"
    # 112A: 2,00,000 − 1,000 = 1,99,000, less the 1,25,000 exemption, at 12.5%.
    assert rep.estimated_ltcg_112a_tax == D("9250.00")

def test_a_split_lot_that_breaks_even_after_selling_costs_gets_no_value_and_is_not_called_a_loss(
    tmp_path: Path,
) -> None:
    rep = _fees_book(tmp_path, "106000").gains(FY25, "2025-12-31")
    row = next(r for r in rep.rows if r.units == D("200"))
    assert row.gain == D("0.00") and not row.grandfathered and row.fmv_2018_total is None
    assert row.rule_note is not None and "sold at a loss" not in row.rule_note
    assert "break-even" in row.rule_note
    assert rep.estimated_ltcg_112a_tax == D("9375.00")

def test_gain_is_decided_before_the_31_jan_2018_value(tmp_path: Path) -> None:
    """Sale 1,00,000 is above cost 90,000 but below the adjusted 31-Jan-2018 value 1,20,000.

    With the value the row would be a nil gain (cost 1,00,000); the rule decides gain or loss from
    the actual cost first, so it is a gain of 10,000 and the value is not used at all.
    """
    (r,) = _grandfather_book(tmp_path, "2021-06-01", "100000").gains(FY26, "2026-12-31").rows
    assert r.gain == D("10000.00") and not r.grandfathered
    assert r.cost_of_acquisition == D("90000.00") and r.fmv_2018_total is None

def test_loss_on_a_2016_share_split_in_2021_keeps_its_original_date(tmp_path: Path) -> None:
    (r,) = _grandfather_book(tmp_path, "2021-06-01", "60000").gains(FY26, "2026-12-31").rows
    assert r.gain == D("-30000.00") and not r.grandfathered
    assert r.cost_of_acquisition == D("90000.00")
    assert (r.term, r.section) == ("LTCG", "112A")
    assert r.holding_from == _d("2016-03-01") and r.holding_days == (_d("2026-07-01") - _d("2016-03-01")).days
    assert r.rule_note is not None and r.rule_note.startswith("Not verified")

def test_split_before_feb_2018_keeps_the_31_jan_2018_value_on_a_gain(tmp_path: Path) -> None:
    """Split on 1 Jun 2017: the shares exist before 1 Feb 2018 either way, and nav 1,200 is per
    post-split share here, so the value is not adjusted. FMV 1,20,000 > cost 90,000."""
    b = Book(tmp_path, nav_2018="600")
    b.buy("2016-03-01", "100", "90000")
    b.split("2017-06-01", "2")
    b.sell("2026-07-01", "200", "360000")
    (r,) = b.gains(FY26, "2026-12-31").rows
    assert r.grandfathered and r.fmv_2018_total == D("120000.00")
    assert r.cost_of_acquisition == D("120000.00") and r.gain == D("240000.00")
    assert r.holding_from == _d("2017-06-01")
    assert r.rule_note is not None and "31-Jan-2018" not in r.rule_note

# --- Several splits, bonus, consolidation, transfers ---------------------------------------------

def test_a_lot_split_twice_counts_from_the_latest_split(tmp_path: Path) -> None:
    b = Book(tmp_path)
    b.buy("2023-06-01", "100", "100000")
    b.split("2024-03-01", "2")  # 200 shares
    b.sell("2025-01-15", "100", "150000")  # after the first split only: cost 50,000
    b.split("2025-03-01", "5")  # the other 100 shares become 500
    b.sell("2025-09-01", "500", "300000")  # cost 50,000
    (first,) = b.gains("2024-25", "2025-12-31").rows
    # 1 Mar 2024 to 15 Jan 2025 is 320 days: short-term from the first split.
    assert first.holding_from == _d("2024-03-01") and first.holding_days == 320
    assert (first.term, first.gain) == ("STCG", D("100000.00"))
    (second,) = b.gains(FY25, "2025-12-31").rows
    # Held from the second split, not the first (549 days) and not the purchase (823 days).
    assert second.holding_from == _d("2025-03-01") and second.holding_days == 184
    assert (second.term, second.gain) == ("STCG", D("250000.00"))
    assert second.rule_note is not None and "1 Mar 2025" in second.rule_note

def test_split_then_bonus_only_the_split_lot_is_a_split_lot(tmp_path: Path) -> None:
    b = Book(tmp_path)
    b.buy("2023-06-01", "100", "100000")
    b.split("2024-03-01", "5")  # 500 shares
    b.action("BONUS", "2024-09-01", "1", "1")  # +500 bonus shares, cost nil
    b.sell("2024-12-01", "500", "200000")  # the split lot: cost 1,00,000, gain 1,00,000
    b.sell("2025-05-01", "500", "200000")  # the bonus lot: cost nil, gain 2,00,000
    (split_row,) = b.gains("2024-25", "2025-12-31").rows
    # 1 Mar 2024 to 1 Dec 2024 is 275 days: short-term from the split (the original date, 549 days,
    # would be long-term).
    assert (split_row.term, split_row.holding_from, split_row.holding_days) == ("STCG", _d("2024-03-01"), 275)
    assert split_row.gain == D("100000.00") and split_row.rule_note is not None
    (bonus_row,) = b.gains(FY25, "2025-12-31").rows
    # The bonus lot keeps its allotment date 1 Sep 2024 (242 days) and carries no split note.
    assert (bonus_row.term, bonus_row.holding_from, bonus_row.holding_days) == ("STCG", _d("2024-09-01"), 242)
    assert bonus_row.gain == D("200000.00") and bonus_row.rule_note is None

def test_bonus_then_split_makes_the_bonus_lot_a_split_lot_too(tmp_path: Path) -> None:
    b = Book(tmp_path)
    b.buy("2023-01-02", "100", "100000")
    b.action("BONUS", "2023-09-01", "1", "1")  # +100 bonus shares, cost nil
    b.split("2025-03-01", "2")  # 400 shares
    b.sell("2025-09-01", "400", "400000")
    rep = b.gains(FY25, "2025-12-31")
    rows = {r.gain: r for r in rep.rows}
    assert set(rows) == {D("100000.00"), D("200000.00")}
    for r in rows.values():
        assert (r.term, r.holding_from, r.holding_days) == ("STCG", _d("2025-03-01"), 184)
        assert r.rule_note is not None
    assert rep.estimated_stcg_111a_tax == D("60000.00")  # 20% of 3,00,000

@pytest.mark.parametrize(
    ("sale_amount", "gain", "term", "section", "tax"),
    [
        pytest.param("300000", "200000.00", "STCG", "111A", "40000.00", id="gain"),
        pytest.param("40000", "-60000.00", "LTCG", "112A", "0.00", id="loss"),
    ],
)
def test_consolidation_is_treated_like_a_split(
    tmp_path: Path, sale_amount: str, gain: str, term: str, section: str, tax: str
) -> None:
    b = Book(tmp_path)
    b.buy("2023-06-01", "1000", "100000")
    b.split("2025-03-01", "1", "10")  # 10:1 consolidation, 100 shares left
    b.sell("2025-09-01", "100", sale_amount)
    rep = b.gains(FY25, "2025-12-31")
    (r,) = rep.rows
    assert (r.gain, r.term, r.section) == (D(gain), term, section)
    assert r.rule_note is not None and r.rule_note.startswith("Not verified")
    assert rep.estimated_stcg_111a_tax == D(tax)

@pytest.mark.parametrize(
    ("price", "plain_cost", "split_gain", "split_term", "plain_gain", "plain_term"),
    [
        # 500 shares of lot A (cost 1,00,000) and 100 of lot B bought 1 Apr 2025, in one sale of 600.
        pytest.param("150", "10000", "-25000.00", "LTCG", "5000.00", "STCG", id="A-loss-B-gain"),
        pytest.param("500", "90000", "150000.00", "STCG", "-40000.00", "STCG", id="A-gain-B-loss"),
    ],
)
def test_one_sale_across_a_split_lot_and_a_plain_lot_is_decided_per_row(
    tmp_path: Path,
    price: str,
    plain_cost: str,
    split_gain: str,
    split_term: str,
    plain_gain: str,
    plain_term: str,
) -> None:
    b = Book(tmp_path)
    b.buy("2023-06-01", "100", "100000")
    b.split("2025-03-01", "5")
    b.buy("2025-04-01", "100", plain_cost)
    b.sell("2025-09-01", "600", str(D(price) * 600))
    rep = b.gains(FY25, "2025-12-31")
    by_cost = {r.actual_cost: r for r in rep.rows}
    split_row = by_cost[D("100000.00")]
    plain_row = by_cost[D(plain_cost).quantize(D("0.01"))]
    assert (split_row.gain, split_row.term) == (D(split_gain), split_term)
    assert split_row.rule_note is not None
    assert (plain_row.gain, plain_row.term) == (D(plain_gain), plain_term)
    assert plain_row.rule_note is None and plain_row.holding_from == plain_row.acq_date

@pytest.mark.parametrize("move", ["2025-04-01", "2025-02-01"], ids=["after-the-split", "before-the-split"])
def test_a_lot_moved_between_own_accounts_stays_a_split_lot(tmp_path: Path, move: str) -> None:
    b = Book(tmp_path)
    b.buy("2023-06-01", "100", "100000")
    b.split("2025-03-01", "5")
    after = move > "2025-03-01"
    out_qty, in_qty = ("500", "500") if after else ("100", "100")
    b.event("TRANSFER_OUT", move, out_qty, "0")
    b.event(
        "TRANSFER_IN",
        move,
        in_qty,
        "100000",
        acc=b.acc2,
        detail={"original_acq_date": "2023-06-01"},
    )
    b.sell("2025-09-01", "500", "300000", acc=b.acc2)
    (r,) = b.gains(FY25, "2025-12-31").rows
    assert r.account_label.endswith("A2")
    assert (r.term, r.holding_from, r.gain) == ("STCG", _d("2025-03-01"), D("200000.00"))
    assert r.acq_date == _d("2023-06-01") and r.rule_note is not None

def test_transfer_in_dated_after_the_split_with_an_earlier_date_is_not_split_when_the_date_is_later(
    tmp_path: Path,
) -> None:
    """A TRANSFER_IN whose original date is on or after the split was never split."""
    b = Book(tmp_path)
    b.split("2025-03-01", "5")
    b.event(
        "TRANSFER_IN", "2025-04-01", "500", "100000", detail={"original_acq_date": "2025-03-01"}
    )
    b.sell("2025-09-01", "500", "300000")
    (r,) = b.gains(FY25, "2025-12-31").rows
    assert r.holding_from == _d("2025-03-01") and r.rule_note is None

# --- Unknown cost or purchase date --------------------------------------------------------------

def test_split_lot_with_unknown_cost_has_no_term_and_stays_out_of_the_totals(tmp_path: Path) -> None:
    b = Book(tmp_path)
    b.event(
        "OPENING_LOT",
        "2023-06-01",
        "100",
        "100000",
        detail={"cost_known": False, "original_acq_date": "2023-06-01"},
    )
    b.split("2025-03-01", "5")
    b.sell("2025-09-01", "500", "300000")
    rep = b.gains(FY25, "2025-12-31")
    assert rep.rows == [] and rep.excluded_sales_count == 1
    (inc,) = rep.incomplete_rows
    # Gain or loss is unknown, so is the term: never one of the two readings stated as fact.
    assert inc.term is None and inc.section is None and inc.holding_days is None
    assert inc.acq_date == _d("2023-06-01") and inc.status == "needs_cost"
def test_open_lot_term_needs_the_gain_for_a_split_lot() -> None:
    kw = dict(
        kind="equity",
        scheme_basis="equity_oriented",
        acq_date=_d("2023-06-01"),
        on_date=_d("2025-09-01"),
        split_date=_d("2025-03-01"),
    )
    gain = open_lot_term(**kw, market_value=D("101"), cost=D("100"))
    loss = open_lot_term(**kw, market_value=D("99"), cost=D("100"))
    flat = open_lot_term(**kw, market_value=D("100"), cost=D("100"))
    assert gain is not None and (gain.term, gain.holding_days) == ("STCG", 184)
    assert loss is not None and (loss.term, loss.holding_days) == ("LTCG", 823)
    assert flat is not None and flat.term == "LTCG"
    assert gain.not_verified_note and loss.not_verified_note
    # No price or an unknown cost: the term is unknown, not one of the two readings.
    assert open_lot_term(**kw, market_value=None, cost=D("100")) is None
    assert open_lot_term(**kw, market_value=D("101"), cost=None) is None
    # A lot that was never split does not need the gain.
    plain = open_lot_term(
        kind="equity", scheme_basis="equity_oriented", acq_date=_d("2023-06-01"), on_date=_d("2025-09-01")
    )
    assert plain is not None and plain.term == "LTCG" and plain.not_verified_note is None

def test_classify_disposal_requires_the_gain_for_a_split_lot() -> None:
    with pytest.raises(ValueError):
        classify_disposal(
            kind="equity",
            scheme_basis="equity_oriented",
            acq_date=_d("2023-06-01"),
            sell_date=_d("2025-09-01"),
            sell_event_type="SELL",
            lot_event_type="BUY",
            split_date=_d("2025-03-01"),
        )

def _api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, b: Book, today: date):
    sess = create_session(b.conn, scope="full")
    b.conn.close()
    _pin_today(monkeypatch, today)
    client = TestClient(create_app(b.cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(b.cfg), sess.session_id)
    pid = client.get("/api/meta").json()["pans"][0]["pan_id"]
    return client, pid
@pytest.mark.parametrize(
    ("price", "expected_term", "expected_days", "expected_from"),
    [
        pytest.param("600", "STCG", 184, "2025-03-01", id="at-a-gain"),
        pytest.param("100", "LTCG", 823, "2023-06-01", id="at-a-loss"),
    ],
)
@pytest.mark.parametrize("price", ["600", "100"], ids=["at-a-gain", "at-a-loss"])
def test_harvesting_a_split_lot_inside_12_months_of_the_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, price: str
) -> None:
    """At a gain of 2,00,000 the lot is short-term from the split (184 days), so it is no tax-free
    long-term gain option. At a loss it is a long-term loss lot (823 days from the original date)."""
    _pin_today(monkeypatch, _d("2025-09-01"))
    b = Book(tmp_path)
    b.buy("2023-06-01", "100", "100000")
    b.split("2025-03-01", "5")
    b.price("2025-09-01", price)
    if price == "100":
        # A realised long-term gain above the exemption gives the loss tax to save.
        gainer = b.instrument("equity", "equity_oriented", "Test Gainer Ltd")
        b.buy("2021-01-01", "100", "100000", inst=gainer)
        b.sell("2025-09-01", "100", "400000", inst=gainer)
    h = tax_harvesting(load_ledger(b.conn, as_of=_d("2025-09-01")), FY25, PAN)
    assert h.gain_suggestions == []
    if price == "600":
        assert h.ltcg_112a_headroom == D("125000.00")
        assert h.loss_suggestions == []
    else:
        (c,) = h.loss_suggestions
        assert (c.short_term_gain, c.long_term_gain, c.total_gain) == (
            D("0.00"),
            D("-50000.00"),
            D("-50000.00"),
        )
        assert c.rule_notes and c.rule_notes[0].startswith("Not verified")
    b.conn.close()
def test_estimate_note_also_covers_gold_bonds_and_says_nothing_about_splits(tmp_path: Path) -> None:
    """A gold bond sale has a "not verified" holding period too, and was never split."""
    b = Book(tmp_path)
    bond = b.instrument("sgb", "other", "Test Gold Bond")
    b.buy("2024-06-03", "10", "70000", inst=bond)
    b.sell("2025-09-01", "10", "100000", inst=bond)
    rep = b.gains(FY25, "2025-09-01")
    assert rep.rows[0].rule_note is not None and "gold bond" in rep.rows[0].rule_note
    assert rep.estimate_note is not None and "counts 1 sale whose" in rep.estimate_note
    assert "split" not in rep.estimate_note
    b.conn.close()

def test_harvesting_a_split_gain_after_the_split_turns_long_term(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_today(monkeypatch, _d("2026-03-10"))
    b = Book(tmp_path)
    b.buy("2023-06-01", "100", "100000")
    b.split("2025-03-01", "5")
    b.price("2026-03-10", "600")  # 374 days after the split, 1,00,000... gain 2,00,000
    ledger = load_ledger(b.conn, as_of=_d("2026-03-10"))
    h = tax_harvesting(ledger, FY25, PAN)
    (c,) = h.gain_suggestions
    # 125,000 headroom / (600 - 200 cost per share) = 312 whole shares, gain 124,800.
    assert c.units == D("312")
    assert (c.short_term_gain, c.long_term_gain, c.total_gain) == (
        D("0.00"),
        D("124800.00"),
        D("124800.00"),
    )
    assert c.rule_notes and c.rule_notes[0].startswith("Not verified")

def test_turns_long_term_alert_counts_from_the_split_for_a_gain(tmp_path: Path) -> None:
    b = Book(tmp_path)
    b.buy("2023-06-01", "100", "100000")
    b.split("2025-03-01", "5")
    b.price("2026-02-20", "600")
    # The split anniversary is 1 Mar 2026; long-term from 2 Mar 2026, 10 days after 20 Feb.
    ledger = load_ledger(b.conn, as_of=_d("2026-02-20"))
    ((name, days, when, note),) = has_approaching_ltcg_lot(ledger, pan=PAN)
    assert (name, days, when) == ("Test Splitco Ltd", 10, _d("2026-03-02"))
    assert note is not None and note.startswith("Not verified") and "1 Mar 2025" in note
    # At a loss the lot is already long-term from its original date: nothing is approaching.
    b.price("2026-02-21", "100")
    ledger = load_ledger(b.conn, as_of=_d("2026-02-21"))
    assert has_approaching_ltcg_lot(ledger, pan=PAN) == []
    # No price: the term is unknown, so no alert.
    ledger = load_ledger(b.conn, as_of=_d("2025-12-01"))
    assert has_approaching_ltcg_lot(ledger, pan=PAN) == []
    b.conn.close()

def test_overview_alert_text_for_a_split_gain(tmp_path: Path) -> None:
    b = Book(tmp_path)
    b.buy("2023-06-01", "100", "100000")
    b.split("2025-03-01", "5")
    b.price("2026-02-20", "600")
    ledger = load_ledger(b.conn, as_of=_d("2026-02-20"))
    notes = compute_risk_notes(ledger, b.cfg, dismissed={}, pan_ids=pan_ids(b.conn), pan=PAN)
    (n,) = [n for n in notes if n.note_key.startswith("tax:approaching_ltcg")]
    assert "turns long-term in 10 days (02 Mar 2026)" in n.body
    # The date rests on a reading nothing settles: the alert says so and gives the reason.
    assert "Not verified" in n.body and "split date, 1 Mar 2025" in n.body
    # At a loss the lot is already long-term: no alert.
    b.price("2026-02-21", "100")
    ledger = load_ledger(b.conn, as_of=_d("2026-02-21"))
    notes = compute_risk_notes(ledger, b.cfg, dismissed={}, pan_ids=pan_ids(b.conn), pan=PAN)
    assert not [n for n in notes if n.note_key.startswith("tax:approaching_ltcg")]
    b.conn.close()

def test_replay_records_the_split_date_on_the_lot_and_its_matches(tmp_path: Path) -> None:
    b = Book(tmp_path)
    b.buy("2023-06-01", "300", "300000")
    b.split("2024-03-01", "2")
    b.sell("2024-06-01", "100", "50000")
    b.split("2025-03-01", "5")
    rep = replay_lots(load_ledger(b.conn, as_of=_d("2025-12-31")))
    (m,) = rep.closed_matches
    assert m.split_date == _d("2024-03-01") and m.acq_date == _d("2023-06-01")
    (lot,) = rep.open_lots
    assert lot.split_date == _d("2025-03-01") and lot.acq_date == _d("2023-06-01")
    assert lot.remaining_units == D("2500")
    b.conn.close()

def test_a_lot_bought_on_the_split_date_is_not_a_split_lot(tmp_path: Path) -> None:
    b = Book(tmp_path)
    b.split("2025-03-01", "5")
    b.buy("2025-03-01", "500", "100000")
    rep = replay_lots(load_ledger(b.conn, as_of=_d("2025-12-31")))
    (lot,) = rep.open_lots
    assert lot.split_date is None
    b.conn.close()

def test_a_sale_before_the_split_is_unaffected(tmp_path: Path) -> None:
    b = Book(tmp_path)
    b.buy("2023-06-01", "100", "100000")
    b.sell("2024-12-01", "100", "300000")
    b.split("2025-03-01", "5")
    (r,) = b.gains("2024-25", "2025-12-31").rows
    assert (r.term, r.holding_from, r.rule_note) == ("LTCG", _d("2023-06-01"), None)
def _tax(rep) -> Decimal:
    return rep.estimated_stcg_111a_tax + rep.estimated_ltcg_112a_tax + rep.estimated_ltcg_112_tax

def _gold_etf_mix(tmp_path: Path, *, split_lot_bought: str, split: bool) -> Book:
    """FY 2025-26. A gold ETF gain of 1,00,000 (s.112) and an equity gain of 1,25,000 (112A, exactly
    the exemption). A second gold ETF lot costing 2,00,000 sold for 1,00,000: a loss of 1,00,000."""
    b = Book(tmp_path)
    etf = b.instrument("etf", "other", "Test Gold ETF")
    b.buy("2021-01-10", "100", "100000", inst=etf)
    b.sell("2025-09-01", "100", "200000", inst=etf)
    b.buy("2021-01-10", "100", "100000")
    b.sell("2025-09-01", "100", "225000")
    lossy = b.instrument("etf", "other", "Test Gold ETF Two")
    b.buy(split_lot_bought, "100", "200000", inst=lossy)
    if split:
        b.split("2025-03-01", "2", inst=lossy)
    b.sell("2025-09-01", "200" if split else "100", "100000", inst=lossy)
    return b

def test_split_loss_nets_against_s112_gain_and_the_estimate_is_lower(tmp_path: Path) -> None:
    """Original date: a long-term s.112 loss nets against the s.112 gain, leaving only the exempt 112A
    gain: tax 0. Split date: a short-term loss is set off against the exempt 112A gain first, leaving
    the s.112 gain at 12.5%: tax 12,500."""
    original = _gold_etf_mix(tmp_path / "o", split_lot_bought="2021-01-10", split=True)
    rep = original.gains(FY25, "2025-12-31")
    loss = next(r for r in rep.rows if r.gain == D("-100000.00"))
    assert (loss.section, loss.term) == ("112", "LTCG") and loss.rule_note is not None
    assert "other reading gives more tax" in loss.rule_note
    assert _tax(rep) == D("0.00")
    other = _gold_etf_mix(tmp_path / "s", split_lot_bought="2025-03-01", split=False)
    assert _tax(other.gains(FY25, "2025-12-31")) == D("12500.00")

def test_before_23_jul_2024_a_112a_loss_wipes_out_the_20_percent_gain(
    tmp_path: Path,
) -> None:
    """FY 2023-24. s.112 gain 1,00,000 at 20%, 111A gain 1,00,000 at 15%, and a 1,00,000 equity loss.
    Original date: a 112A loss can only be set off against long-term gains, so it removes the 20% gain:
    tax 15,000. Split date: a 111A loss nets inside 111A, leaving the 20% gain: tax 20,000."""

    def mix(root: Path, *, bought: str, split: bool) -> Book:
        b = Book(root)
        mf = b.instrument("mutual_fund", "other", "Test Other Fund")
        b.buy("2019-01-10", "100", "100000", inst=mf)
        b.sell("2024-02-01", "100", "200000", inst=mf)
        b.buy("2023-10-01", "100", "100000")
        b.sell("2024-02-01", "100", "200000")
        lossy = b.instrument("equity", "equity_oriented", "Test Equity Two")
        b.buy(bought, "100", "200000", inst=lossy)
        if split:
            b.split("2023-09-01", "2", inst=lossy)
        b.sell("2024-02-01", "200" if split else "100", "100000", inst=lossy)
        return b

    rep = mix(tmp_path / "o", bought="2022-01-10", split=True).gains("2023-24", "2024-12-31")
    loss = next(r for r in rep.rows if r.gain == D("-100000.00"))
    assert (loss.section, loss.term) == ("112A", "LTCG") and loss.rule_note is not None
    assert _tax(rep) == D("15000.00")
    other = mix(tmp_path / "s", bought="2023-09-01", split=False)
    assert _tax(other.gains("2023-24", "2024-12-31")) == D("20000.00")

def test_a_split_loss_note_says_the_other_reading_can_give_more_tax(tmp_path: Path) -> None:
    (r,) = _example_setup(tmp_path, "40000").gains(FY25, "2025-12-31").rows
    assert r.rule_note is not None
    assert "in some years the other reading gives more tax" in r.rule_note
    assert "keep their original purchase date" in r.rule_note

# --- One gain test for open and closed lots -------------------------------------------------------

def test_open_lot_and_sale_round_the_gain_the_same_way(tmp_path: Path) -> None:
    """10 shares bought for 100.00, split 1:3: 30 shares. At 3.3334 each they are worth 100.002, which
    is 100.00 to the paisa: a break-even, not a gain, whether the lot is open or sold."""
    b = Book(tmp_path)
    b.buy("2023-06-01", "10", "100")
    b.split("2025-03-01", "3")
    ledger = load_ledger(b.conn, as_of=_d("2025-09-01"))
    (lot,) = replay_lots(ledger).open_lots
    kw = dict(
        kind="equity",
        scheme_basis="equity_oriented",
        acq_date=lot.acq_date,
        on_date=_d("2025-09-01"),
        split_date=lot.split_date,
    )
    held = open_lot_term(**kw, market_value=D("100.002"), cost=lot.cost_with_fees)
    assert held is not None and held.term == "LTCG" and held.holding_from == _d("2023-06-01")
    b.sell("2025-09-01", "30", "100.002")
    (r,) = b.gains(FY25, "2025-12-31").rows
    assert r.gain == D("0.00") and r.term == held.term and r.holding_from == held.holding_from
    # A paisa more is a gain for both.
    up = open_lot_term(**kw, market_value=D("100.006"), cost=lot.cost_with_fees)
    assert up is not None and up.term == "STCG"
