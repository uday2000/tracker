"""Tax-harvesting suggestions from the app's own trial-sale tax calculation (issue #27).

All PANs, names, statements and prices are made up. Expected figures come from the review's hand
table and from independently recording the suggested sales and re-reading the tax report.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ledger.engine import load_ledger, replay_lots
from chavanni.core.ledger.models import (
    ZERO,
    Account,
    CorporateAction,
    Instrument,
    Ledger,
    LedgerEvent,
    PanInfo,
    PricePoint,
    SchemeClassRow,
)
from chavanni.core.ledger.quality import (
    harvest_suggestion_quality,
    quality_payload,
)
from chavanni.core.seed_demo import seed_demo_data
from chavanni.core.tax.fund_class import elss_status
from chavanni.core.tax.gains import (
    ltcg_112a_headroom,
    realized_gains,
    set_off_losses,
    tax_harvesting,
)
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name
from tests.support.speed import fastest

D = Decimal
PAN = "AAAPZ5454Q"
PAN2 = "BBBBB2222B"
FY = "2026-27"
TODAY = date(2026, 12, 18)

@pytest.fixture(autouse=True)
def _pin_today(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(2026, 12, 18, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)

class Book:
    """A small direct Ledger builder for harvesting cases."""

    def __init__(self, *, as_of: date = TODAY) -> None:
        self.as_of = as_of
        self.accounts: dict[int, Account] = {}
        self.instruments: dict[int, Instrument] = {}
        self.events: list[LedgerEvent] = []
        self.actions: dict[int, list[CorporateAction]] = defaultdict(list)
        self.prices: dict[int, list[PricePoint]] = defaultdict(list)
        self.classes: dict[int, list[SchemeClassRow]] = defaultdict(list)
        self.pans: dict[str, PanInfo] = {
            PAN: PanInfo(pan=PAN, label="Test One", is_primary=True)
        }
        self._acc = 0
        self._inst = 0
        self._ev = 0
        self._isn = 0
        self._ca = 0

    def account(self, label: str = "TestBroker · A1", *, kind: str = "demat", pan: str = PAN) -> int:
        self._acc += 1
        institution, _, ext = label.partition(" · ")
        self.accounts[self._acc] = Account(
            id=self._acc,
            kind=kind,
            institution=institution,
            external_id=ext or label,
            owner_pan=pan,
            holding_pattern="single",
            owner_confirmed_at=None,
            status="active",
            superseded_by=None,
        )
        if pan not in self.pans:
            self.pans[pan] = PanInfo(pan=pan, label=pan, is_primary=False)
        return self._acc

    def instrument(
        self,
        name: str,
        *,
        kind: str = "equity",
        isin: str | None = None,
        ticker: str | None = None,
        category: str | None = None,
        sub_category: str | None = None,
        scheme: str | None = None,
    ) -> int:
        self._inst += 1
        iid = self._inst
        if isin is None:
            self._isn += 1
            prefix = "INF" if kind in ("mutual_fund", "etf") else "INE"
            isin = f"{prefix}{self._isn:04d}01010"
        self.instruments[iid] = Instrument(
            id=iid,
            kind=kind,
            isin=isin,
            amfi_code=None,
            ticker=ticker,
            exchange="NSE" if kind in ("equity", "etf", "sgb") else None,
            name=name,
            amc=None,
            category=category,
            sub_category=sub_category,
            plan_type=None,
            option_type=None,
            sector=None,
            market_cap=None,
            ter=None,
            currency="INR",
            metadata={},
        )
        if scheme is not None:
            self.classes[iid].append(
                SchemeClassRow(
                    instrument_id=iid,
                    effective_from=date(1990, 1, 1),
                    effective_to=None,
                    basis=scheme,
                    source="user",
                )
            )
        return iid

    def event(
        self,
        account: int,
        instrument: int,
        etype: str,
        day: date | str,
        qty: str | Decimal,
        amount: str | Decimal,
        *,
        fees: str | Decimal = "0",
        detail: dict | None = None,
    ) -> int:
        if isinstance(day, str):
            day = date.fromisoformat(day)
        q = D(str(qty))
        a = D(str(amount))
        f = D(str(fees))
        self._ev += 1
        self.events.append(
            LedgerEvent(
                id=self._ev,
                event_type=etype,
                account_id=account,
                instrument_id=instrument,
                trade_date=day,
                settle_date=None,
                quantity=q,
                price=(a / q) if q else ZERO,
                amount=a,
                fees=f,
                currency="INR",
                related_event_id=None,
                source_kind="manual",
                import_file_id=None,
                dedup_key=f"e{self._ev}",
                occurrence_index=0,
                detail=dict(detail or {}),
            )
        )
        return self._ev

    def buy(self, account: int, instrument: int, day: date | str, qty: str, amount: str, **kw) -> int:
        return self.event(account, instrument, "BUY", day, qty, amount, **kw)

    def sell(self, account: int, instrument: int, day: date | str, qty: str, amount: str, **kw) -> int:
        return self.event(account, instrument, "SELL", day, qty, amount, **kw)

    def price(self, instrument: int, day: date | str, value: str, *, source: str = "manual") -> None:
        if isinstance(day, str):
            day = date.fromisoformat(day)
        self.prices[instrument].append(
            PricePoint(
                instrument_id=instrument,
                as_of=day,
                source=source,
                price=D(value),
                prev_close=None,
                currency="INR",
            )
        )

    def bonus(
        self,
        instrument: int,
        ex_date: date | str,
        *,
        ratio_num: str = "1",
        ratio_den: str = "1",
        record_date: date | str | None = None,
        allotment_date: date | str | None = None,
    ) -> None:
        if isinstance(ex_date, str):
            ex_date = date.fromisoformat(ex_date)
        if isinstance(record_date, str):
            record_date = date.fromisoformat(record_date)
        if isinstance(allotment_date, str):
            allotment_date = date.fromisoformat(allotment_date)
        self._ca += 1
        self.actions[instrument].append(
            CorporateAction(
                id=self._ca,
                instrument_id=instrument,
                action_kind="BONUS",
                ex_date=ex_date,
                record_date=record_date,
                ratio_num=D(ratio_num),
                ratio_den=D(ratio_den),
                detail={},
                source="test",
                allotment_date=allotment_date,
            )
        )

    def ledger(self, *, as_of: date | None = None) -> Ledger:
        when = as_of or self.as_of
        return Ledger(
            as_of=when,
            pans=dict(self.pans),
            accounts=dict(self.accounts),
            instruments=dict(self.instruments),
            events=sorted(self.events, key=lambda e: (e.trade_date, e.id)),
            corporate_actions={
                k: sorted(v, key=lambda a: (a.ex_date, a.id))
                for k, v in self.actions.items()
            },
            prices_by_inst={
                k: sorted(v, key=lambda p: p.as_of) for k, v in self.prices.items()
            },
            scheme_classes=dict(self.classes),
            nav_2018={},
            snapshots=[],
            mf_holdings={},
            import_latest_dates={},
            memo={},
            settlement_remainders={},
        )

def _metrics(ledger: Ledger, fy: str = FY, pan: str = PAN):
    rep = replay_lots(ledger, as_of=ledger.as_of)
    report = realized_gains(ledger, fy, pan, replay=rep)
    tax = (
        report.estimated_stcg_111a_tax
        + report.estimated_ltcg_112a_tax
        + report.estimated_ltcg_112_tax
    )
    slab = set_off_losses(report.rows, report.ltcg_112a_exemption_limit).slab_left
    return tax, slab, report

def _sale_event(suggestion, event_id: int) -> LedgerEvent:
    return LedgerEvent(
        id=event_id,
        event_type="SELL",
        account_id=suggestion.account_id,
        instrument_id=suggestion.instrument_id,
        trade_date=suggestion.sale_date,
        settle_date=None,
        quantity=suggestion.units,
        price=suggestion.price,
        amount=suggestion.sale_amount,
        fees=ZERO,
        currency="INR",
        related_event_id=None,
        source_kind="manual",
        import_file_id=None,
        dedup_key=f"recorded-{event_id}",
        occurrence_index=0,
        detail={},
    )

def _record(ledger: Ledger, suggestion, *, event_id: int | None = None) -> tuple[Ledger, int]:
    ev_id = event_id or max((e.id for e in ledger.events), default=0) + 1
    ev = _sale_event(suggestion, ev_id)
    return replace(ledger, events=[*ledger.events, ev], memo={}), ev_id

def _recorded_rows(ledger: Ledger, suggestion, pan: str = PAN, fy: str = FY):
    draft, ev_id = _record(ledger, suggestion)
    rep = replay_lots(draft, as_of=draft.as_of)
    report = realized_gains(draft, fy, pan, replay=rep)
    rows = [r for r in report.rows if r.sell_event_id == ev_id]
    assert sum((r.units for r in rows), ZERO) == suggestion.units
    return rows

def _assert_recorded_matches(ledger: Ledger, suggestion, pan: str = PAN, fy: str = FY) -> None:
    rows = _recorded_rows(ledger, suggestion, pan, fy)
    short = sum((r.gain for r in rows if r.term == "STCG"), ZERO)
    long = sum((r.gain for r in rows if r.term == "LTCG"), ZERO)
    assert (short, long, short + long) == (
        suggestion.short_term_gain,
        suggestion.long_term_gain,
        suggestion.total_gain,
    ), suggestion

def _record_all(ledger: Ledger, suggestions: list, pan: str = PAN):
    events = list(ledger.events)
    next_id = max((e.id for e in events), default=0) + 1
    for s in suggestions:
        events.append(_sale_event(s, next_id))
        next_id += 1
    return replace(ledger, events=events, memo={})

def _existing_gain(
    b, acc: int, amount: str, *, day: str = "2026-06-01", short_term: bool = False
) -> int:
    """A realised equity gain in this FY (long-term by default, short-term when asked)."""
    inst = b.instrument(f"Gainer {b._inst + 1}")
    buy_day = "2026-04-01" if short_term else "2021-01-01"
    b.buy(acc, inst, buy_day, "100", "100000")
    b.sell(acc, inst, day, "100", amount)
    return inst

def _simple_case(b: Book, lots: list[tuple[str, str, str]], price: str) -> int:
    acc = b.account()
    inst = b.instrument("Sample Ltd")
    for day, qty, amount in lots:
        b.buy(acc, inst, day, qty, amount)
    b.price(inst, TODAY.isoformat(), price)
    return inst

def _result(b: Book, **kwargs):
    ledger = b.ledger()
    return ledger, tax_harvesting(ledger, FY, PAN, **kwargs)

def _result_from_ledger(ledger: Ledger):
    return ledger, tax_harvesting(ledger, FY, PAN)

def _only_units_gain(report):
    (s,) = report.gain_suggestions
    return s.units, s.short_term_gain, s.long_term_gain, s.total_gain

def _left_reasons(entry) -> set[str]:
    return {r.code for r in entry.reasons}

# --- Review A's hand table -----------------------------------------------------------------------

def test_table_1_gain_before_newer_loss_lot():
    b = Book()
    _simple_case(
        b,
        [("2024-01-10", "100", "10000"), ("2026-06-01", "100", "30000")],
        "200",
    )
    _, r = _result(b)
    assert _only_units_gain(r) == (D("100"), D("0.00"), D("10000.00"), D("10000.00"))
    assert r.loss_suggestions == []

def test_table_1b_gain_before_newer_loss_lot_worth_more():
    b = Book()
    _simple_case(
        b,
        [("2024-01-10", "100", "10000"), ("2026-06-01", "100", "40000")],
        "200",
    )
    _, r = _result(b)
    assert _only_units_gain(r) == (D("100"), D("0.00"), D("10000.00"), D("10000.00"))
    assert r.loss_suggestions == []

def test_table_2_loss_before_newer_gain_nothing_realised():
    b = Book()
    _simple_case(
        b,
        [("2024-01-10", "100", "30000"), ("2026-06-01", "100", "10000")],
        "200",
    )
    _, r = _result(b)
    assert r.gain_suggestions == [] and r.loss_suggestions == []

def test_table_2b_loss_before_newer_gain_with_realised_gain():
    b2 = Book()
    acc2 = b2.account()
    _existing_gain(b2, acc2, "300000")
    inst2 = b2.instrument("Sample Ltd")
    b2.buy(acc2, inst2, "2024-01-10", "100", "30000")
    b2.buy(acc2, inst2, "2026-06-01", "100", "10000")
    b2.price(inst2, TODAY.isoformat(), "200")
    _, r2 = _result(b2)
    (loss,) = r2.loss_suggestions
    assert (loss.units, loss.short_term_gain, loss.long_term_gain, loss.total_gain) == (
        D("100"),
        D("0.00"),
        D("-10000.00"),
        D("-10000.00"),
    )
    assert r2.gain_suggestions == []

def test_table_2d_loss_saves_nothing_when_gain_already_exempt():
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "200000")  # 1,00,000 gain, inside the exemption
    inst = b.instrument("Sample Ltd")
    b.buy(acc, inst, "2024-01-10", "100", "30000")
    b.buy(acc, inst, "2026-06-01", "100", "15000")
    b.price(inst, TODAY.isoformat(), "200")
    ledger, r = _result(b)
    assert r.gain_suggestions == [] and r.loss_suggestions == []
    (entry,) = r.left_out
    assert "loss_saves_no_tax" in _left_reasons(entry)
    assert r.loss_offset_note is not None

def test_table_3_sized_to_remaining_tax_free_limit():
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "200000")  # 1,00,000 gain used
    inst = b.instrument("Sample Ltd")
    b.buy(acc, inst, "2024-01-10", "1000", "100000")
    b.price(inst, TODAY.isoformat(), "150")
    _, r = _result(b)
    assert _only_units_gain(r) == (D("500"), D("0.00"), D("25000.00"), D("25000.00"))

def test_table_4_no_room_left():
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "225000")  # 1,25,000 gain uses the whole limit
    inst = b.instrument("Sample Ltd")
    b.buy(acc, inst, "2024-01-10", "1000", "100000")
    b.price(inst, TODAY.isoformat(), "150")
    _, r = _result(b)
    assert r.gain_suggestions == [] and r.loss_suggestions == []
    assert "tax_free_limit_used" in _left_reasons(r.left_out[0])

def test_table_5a_realised_112a_loss_gives_room():
    b = Book()
    acc = b.account()
    loser = b.instrument("Realised Loser")
    b.buy(acc, loser, "2021-01-01", "100", "100000")
    b.sell(acc, loser, "2026-06-01", "100", "60000")  # -40,000 LT
    inst = b.instrument("Sample Ltd")
    b.buy(acc, inst, "2024-01-10", "10000", "1000000")
    b.price(inst, TODAY.isoformat(), "120")
    _, r = _result(b)
    assert _only_units_gain(r) == (D("8250"), D("0.00"), D("165000.00"), D("165000.00"))

def test_table_5b_realised_111a_loss_gives_room():
    b = Book()
    acc = b.account()
    loser = b.instrument("Realised ST Loser")
    b.buy(acc, loser, "2026-04-01", "100", "100000")
    b.sell(acc, loser, "2026-05-01", "100", "70000")  # -30,000 ST 111A
    inst = b.instrument("Sample Ltd")
    b.buy(acc, inst, "2024-01-10", "10000", "1000000")
    b.price(inst, TODAY.isoformat(), "120")
    _, r = _result(b)
    assert _only_units_gain(r) == (D("7750"), D("0.00"), D("155000.00"), D("155000.00"))

def test_table_6_two_options_share_headroom():
    b = Book()
    acc = b.account()
    x = b.instrument("A Sample X Ltd")
    y = b.instrument("B Sample Y Ltd")
    b.buy(acc, x, "2024-01-10", "1000", "100000")
    b.buy(acc, y, "2024-01-10", "1000", "100000")
    b.price(x, TODAY.isoformat(), "200")
    b.price(y, TODAY.isoformat(), "180")
    _, r = _result(b)
    by = {s.instrument_id: s for s in r.gain_suggestions}
    assert (by[x].units, by[x].total_gain) == (D("1000"), D("100000.00"))
    assert (by[y].units, by[y].total_gain) == (D("312"), D("24960.00"))
    assert sum(s.total_gain for s in r.gain_suggestions) <= D("125000.00")

@pytest.mark.parametrize("day", ["2024-01-10", "2026-06-01"])
def test_table_7a_7b_loss_limited_to_taxed_part(day: str):
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "275000")  # 1,75,000 gain: 50,000 above the limit
    inst = b.instrument("Sample Ltd")
    b.buy(acc, inst, day, "1000", "200000")
    b.price(inst, TODAY.isoformat(), "100")
    _, r = _result(b)
    (loss,) = r.loss_suggestions
    assert loss.units == D("500") and loss.total_gain == D("-50000.00")
    assert loss.short_term_gain == (D("-50000.00") if day == "2026-06-01" else D("0.00"))

def test_table_8a_8b_long_term_loss_only_against_long_term_gain():
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "160000", day="2026-05-01", short_term=True)  # 60,000 ST 111A gain
    inst = b.instrument("Sample Ltd")
    b.buy(acc, inst, "2024-01-10", "1000", "200000")
    b.price(inst, TODAY.isoformat(), "100")
    _, r = _result(b)
    assert r.gain_suggestions == [] and r.loss_suggestions == []
    assert "long_term_loss_needs_long_term_gains" in _left_reasons(r.left_out[0])

    b2 = Book()
    acc2 = b2.account()
    _existing_gain(b2, acc2, "160000", day="2026-05-01", short_term=True)
    inst2 = b2.instrument("Sample Ltd")
    b2.buy(acc2, inst2, "2026-06-01", "1000", "200000")
    b2.price(inst2, TODAY.isoformat(), "100")
    _, r2 = _result(b2)
    (loss,) = r2.loss_suggestions
    assert (loss.units, loss.short_term_gain, loss.total_gain) == (
        D("600"),
        D("-60000.00"),
        D("-60000.00"),
    )

def test_table_9_st_loss_nothing_or_only_exempt_gain():
    b = Book()
    acc = b.account()
    inst = b.instrument("Sample Ltd")
    b.buy(acc, inst, "2026-06-01", "1000", "200000")
    b.price(inst, TODAY.isoformat(), "100")
    _, r = _result(b)
    assert r.loss_suggestions == []
    assert "no_offsettable_gains" in _left_reasons(r.left_out[0])

    b2 = Book()
    acc2 = b2.account()
    _existing_gain(b2, acc2, "200000")  # 1,00,000 exempt
    inst2 = b2.instrument("Sample Ltd")
    b2.buy(acc2, inst2, "2026-06-01", "1000", "200000")
    b2.price(inst2, TODAY.isoformat(), "100")
    _, r2 = _result(b2)
    assert r2.loss_suggestions == []
    assert "loss_saves_no_tax" in _left_reasons(r2.left_out[0])

def test_table_10_10b_elss_locked_lot_behind_unlocked_and_exact_anniversary():
    b = Book()
    acc = b.account()
    inst = b.instrument(
        "Sample ELSS",
        kind="mutual_fund",
        category="Equity Scheme",
        sub_category="ELSS",
    )
    b.buy(acc, inst, "2023-03-01", "100", "5000")
    b.buy(acc, inst, "2024-03-01", "100", "5000")
    b.price(inst, TODAY.isoformat(), "80")
    _, r = _result(b)
    assert _only_units_gain(r) == (D("100"), D("0.00"), D("3000.00"), D("3000.00"))
    (entry,) = r.left_out
    assert entry.units == D("100") and entry.locked_units == D("100")
    assert entry.unlocks_on == date(2027, 3, 1) and entry.unlocks_last_on == date(2027, 3, 1)
    assert "elss_locked" in _left_reasons(entry)

    b2 = Book()
    acc2 = b2.account()
    inst2 = b2.instrument(
        "Sample ELSS",
        kind="mutual_fund",
        category="Equity Scheme",
        sub_category="ELSS",
    )
    b2.buy(acc2, inst2, "2023-12-18", "100", "5000")  # unlocks today
    b2.buy(acc2, inst2, "2023-12-19", "100", "5000")  # unlocks tomorrow
    b2.price(inst2, TODAY.isoformat(), "80")
    _, r2 = _result(b2)
    assert _only_units_gain(r2)[0] == D("100")
    (entry2,) = r2.left_out
    assert entry2.unlocks_on == date(2026, 12, 19)

def test_table_11_elss_only_locked():
    b = Book()
    acc = b.account()
    inst = b.instrument(
        "Sample ELSS",
        kind="mutual_fund",
        category="Equity Scheme",
        sub_category="ELSS",
    )
    b.buy(acc, inst, "2024-03-01", "100", "5000")
    b.price(inst, TODAY.isoformat(), "80")
    _, r = _result(b)
    assert r.gain_suggestions == [] and r.loss_suggestions == []
    (entry,) = r.left_out
    assert entry.unlocks_on == date(2027, 3, 1) and "elss_locked" in _left_reasons(entry)

def test_table_11b_older_unlocked_transfer_comes_first():
    b = Book()
    acc = b.account()
    inst = b.instrument(
        "Sample ELSS",
        kind="mutual_fund",
        category="Equity Scheme",
        sub_category="ELSS",
    )
    b.buy(acc, inst, "2024-03-01", "100", "5000")
    b.event(
        acc,
        inst,
        "TRANSFER_IN",
        "2026-01-01",
        "100",
        "5000",
        detail={"original_acq_date": "2021-03-01"},
    )
    b.price(inst, TODAY.isoformat(), "80")
    _, r = _result(b)
    # The transfer-in lot joins the receiving FIFO queue on its credit date (2026-01-01), so the
    # 2024-03-01 buy lot is sold first; it is ELSS-locked and blocks the newer units behind it.
    assert r.gain_suggestions == [] and r.loss_suggestions == []
    (entry,) = r.left_out
    assert entry.units == D("200") and "elss_locked" in _left_reasons(entry)

def test_table_12_12a_12b_long_term_boundary_and_no_st_gain():
    b = Book()
    _simple_case(b, [("2025-12-18", "100", "10000")], "150")
    _, r = _result(b)
    assert r.gain_suggestions == [] and "only_short_term_gains" in _left_reasons(r.left_out[0])

    b2 = Book()
    _simple_case(b2, [("2025-12-17", "100", "10000")], "150")
    _, r2 = _result(b2)
    assert _only_units_gain(r2) == (D("100"), D("0.00"), D("5000.00"), D("5000.00"))

    b3 = Book()
    _simple_case(
        b3,
        [("2024-01-10", "100", "10000"), ("2025-12-18", "100", "10000")],
        "150",
    )
    _, r3 = _result(b3)
    assert _only_units_gain(r3) == (D("100"), D("0.00"), D("5000.00"), D("5000.00"))

def test_table_13_grandfathering_values():
    def make(price: str, *, realised: bool) -> object:
        b = Book()
        acc = b.account()
        inst = b.instrument("2017 Ltd")
        b.buy(acc, inst, "2017-06-01", "100", "10000")
        b.prices[inst] = []
        # 31-Jan-2018 value is stored by replacing the ledger nav map below.
        if realised:
            _existing_gain(b, acc, "300000")
        b.price(inst, TODAY.isoformat(), price)
        ledger = b.ledger()
        ledger.nav_2018[inst] = D("180")
        from chavanni.core.tax.gains import tax_harvesting as th

        return th(ledger, FY, PAN)

    r200 = make("200", realised=False)
    assert _only_units_gain(r200) == (D("100"), D("0.00"), D("2000.00"), D("2000.00"))
    r150 = make("150", realised=False)
    assert r150.gain_suggestions == [] and r150.loss_suggestions == []
    r90 = make("90", realised=True)
    (loss,) = r90.loss_suggestions
    assert (loss.units, loss.total_gain) == (D("100"), D("-1000.00"))
    assert loss.long_term_gain == D("-1000.00")

def test_table_14_whole_units_vs_fund_decimals_with_room():
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "200000")  # 25,000 room left
    share = b.instrument("Sample Share Ltd")
    b.buy(acc, share, "2024-01-10", "1000", "100000")
    b.price(share, TODAY.isoformat(), "133.33")
    _, r = _result(b)
    assert _only_units_gain(r) == (D("750"), D("0.00"), D("24997.50"), D("24997.50"))

    b2 = Book()
    acc2 = b2.account()
    _existing_gain(b2, acc2, "200000")
    fund = b2.instrument(
        "Sample Fund",
        kind="mutual_fund",
        category="Equity Scheme",
        sub_category="Flexi Cap Fund",
    )
    b2.buy(acc2, fund, "2024-01-10", "1000", "100000")
    b2.price(fund, TODAY.isoformat(), "133.33")
    _, r2 = _result(b2)
    assert _only_units_gain(r2) == (D("750.075"), D("0.00"), D("25000.00"), D("25000.00"))

def test_table_15_unknown_front_and_behind():
    b = Book()
    acc = b.account()
    unknown = b.instrument("Unknown Front Ltd")
    b.buy(acc, unknown, "2024-01-10", "100", "10000", detail={"cost_known": False})
    b.price(unknown, TODAY.isoformat(), "150")
    _, r = _result(b)
    assert r.gain_suggestions == []
    (entry,) = r.left_out
    assert "cost_unknown" in _left_reasons(entry)

    b2 = Book()
    acc2 = b2.account()
    inst = b2.instrument("Unknown Behind Ltd")
    b2.buy(acc2, inst, "2022-01-10", "100", "10000")
    b2.buy(acc2, inst, "2024-01-10", "100", "20000", detail={"purchase_date_unknown": True}) if False else None
    b2.buy(acc2, inst, "2024-01-10", "100", "20000", detail={"acquired_known": False})
    b2.price(inst, TODAY.isoformat(), "150")
    _, r2 = _result(b2)
    # The undated lot may be older than the 2022 lot and sell first (issue #129).
    assert r2.gain_suggestions == [] and r2.loss_suggestions == []
    (entry2,) = r2.left_out
    assert entry2.units == D("200") and "purchase_date_unknown" in _left_reasons(entry2)

def test_table_16_net_total_across_long_term_lots():
    b = Book()
    _simple_case(
        b,
        [("2024-01-10", "100", "25000"), ("2024-02-10", "100", "5000")],
        "200",
    )
    _, r = _result(b)
    assert _only_units_gain(r) == (D("200"), D("0.00"), D("10000.00"), D("10000.00"))

def test_table_17_18_only_short_term_gain_and_shared_loss_budget():
    b = Book()
    _simple_case(b, [("2026-06-01", "100", "10000")], "150")
    _, r = _result(b)
    assert r.gain_suggestions == []
    assert "only_short_term_gains" in _left_reasons(r.left_out[0])

    b2 = Book()
    acc2 = b2.account()
    _existing_gain(b2, acc2, "160000", day="2026-05-01", short_term=True)  # 60,000 ST 111A gain
    loser1 = b2.instrument("A Test Loss Co")
    loser2 = b2.instrument("B Test Loss Co")
    for loser in (loser1, loser2):
        b2.buy(acc2, loser, "2026-06-01", "1000", "200000")
        b2.price(loser, TODAY.isoformat(), "100")
    _, r2 = _result(b2)
    (loss,) = r2.loss_suggestions
    assert loss.instrument_id == loser1
    assert (loss.units, loss.total_gain) == (D("600"), D("-60000.00"))
    assert any(e.instrument_id == loser2 for e in r2.left_out)

def test_table_19_two_pans_have_separate_rooms():
    b = Book()
    acc1 = b.account(pan=PAN)
    acc2 = b.account("TestBroker · B2", pan=PAN2)
    inst = b.instrument("Shared Ltd")
    b.buy(acc1, inst, "2024-01-10", "1000", "100000")
    b.buy(acc2, inst, "2024-01-10", "1000", "100000")
    b.price(inst, TODAY.isoformat(), "200")
    ledger = b.ledger()
    r1 = tax_harvesting(ledger, FY, PAN)
    r2 = tax_harvesting(ledger, FY, PAN2)
    assert r1.gain_suggestions[0].units == D("1000")
    assert r2.gain_suggestions[0].units == D("1000")

# --- ELSS / uncertainty / warnings / closed years -------------------------------------------------

def test_elss_category_decides_whatever_kind_is_stored_and_inf_without_category_is_unknown():
    b = Book()
    acc = b.account()
    inst = b.instrument(
        "Stored As Share ELSS",
        kind="equity",
        isin="INF000T01EL0",
        category="Equity Scheme",
        sub_category="ELSS",
    )
    b.buy(acc, inst, "2024-03-01", "100", "5000")
    b.price(inst, TODAY.isoformat(), "80")
    _, r = _result(b)
    assert r.gain_suggestions == [] and r.loss_suggestions == []
    (entry,) = r.left_out
    assert entry.unlocks_on == date(2027, 3, 1)
    assert "elss_locked" in _left_reasons(entry)

    b2 = Book()
    acc2 = b2.account()
    unknown = b2.instrument(
        "Fund Without Category",
        kind="equity",
        isin="INF000T02EL0",
        scheme="equity_oriented",  # a user-set class does not settle ELSS
    )
    b2.buy(acc2, unknown, "2021-01-10", "100", "5000")
    b2.price(unknown, TODAY.isoformat(), "80")
    _, r2 = _result(b2)
    assert r2.gain_suggestions == [] and r2.loss_suggestions == []
    (entry2,) = r2.left_out
    assert "elss_unknown" in _left_reasons(entry2)

def test_unknown_price_stale_guessed_and_current_sale_date():
    b = Book()
    acc = b.account()
    stale = b.instrument("Stale Price Ltd")
    b.buy(acc, stale, "2022-01-10", "100", "10000")
    b.price(stale, "2026-11-17", "150")  # 31 days before today -> stale

    no_price = b.instrument("No Price Ltd")
    b.buy(acc, no_price, "2022-01-10", "100", "10000")

    guessed = b.instrument(
        "Guessed Fund",
        kind="mutual_fund",
        category="Hybrid Scheme",
        sub_category="Dynamic Asset Allocation or Balanced Advantage",
    )
    b.buy(acc, guessed, "2021-01-01", "100", "10000")
    b.price(guessed, TODAY.isoformat(), "150")

    live = b.instrument("Live Price Ltd")
    b.buy(acc, live, "2022-01-10", "100", "10000")
    b.price(live, "2026-12-15", "150")
    ledger, r = _result(b)
    # An old price is still used (its shared quality payload says price_stale); a missing price
    # is left out with the reason.
    assert set(s.instrument_id for s in r.gain_suggestions) == {stale, live}
    live_s = next(s for s in r.gain_suggestions if s.instrument_id == live)
    assert live_s.sale_date == TODAY
    assert live_s.price_date == date(2026, 12, 15)
    stale_s = next(s for s in r.gain_suggestions if s.instrument_id == stale)
    stale_quality = quality_payload(harvest_suggestion_quality(ledger, stale_s))
    assert "price_stale" in [q["code"] for q in stale_quality["reasons"]]
    reasons = {e.instrument_id: _left_reasons(e) for e in r.left_out}
    assert reasons[no_price] == {"price_unknown"}
    assert "tax_class_guessed" in reasons[guessed]
    assert len(r.left_out) == 2

def test_guessed_short_term_loss_is_allowed_when_class_does_not_matter():
    b = Book()
    acc = b.account()
    guessed = b.instrument(
        "Guessed Fund",
        kind="mutual_fund",
        category="Hybrid Scheme",
        sub_category="Dynamic Asset Allocation or Balanced Advantage",
    )
    b.buy(acc, guessed, "2026-10-01", "1000", "100000")
    b.price(guessed, TODAY.isoformat(), "80")
    _existing_gain(b, acc, "160000", day="2026-05-01", short_term=True)  # ST 111A gain 60k
    _, r = _result(b)
    (loss,) = r.loss_suggestions
    assert loss.instrument_id == guessed and loss.total_gain < ZERO

def test_warnings_no_exit_load_on_shares_short_term_and_bonus_pending_ignored():
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "260000", day="2026-05-01", short_term=True)  # ST gain 160k
    inst = b.instrument("Short Loss Ltd")
    b.buy(acc, inst, "2026-06-01", "1000", "200000")
    b.price(inst, TODAY.isoformat(), "100")
    _, r = _result(b)
    (loss,) = r.loss_suggestions
    codes = [w.code for w in loss.warnings]
    assert "exit_load_unknown" not in codes
    assert "short_term_part" in codes
    assert all("docs/" not in w.message for w in loss.warnings)

    # Bonus units due but not credited yet, with no record date entered (the ex-date is used):
    # the rule ignores this loss, so it is not offered as a usable loss; the left-out reason says
    # why and the old "warning only" text is gone.
    b2 = Book()
    acc2 = b2.account()
    _existing_gain(b2, acc2, "160000", day="2026-05-01", short_term=True)  # gain to offset
    bonus_inst = b2.instrument("Bonus Pending Ltd")
    b2.buy(acc2, bonus_inst, "2026-10-20", "100", "100000")
    b2.bonus(
        bonus_inst,
        "2026-12-10",
        record_date=None,
        allotment_date="2026-12-30",
    )
    b2.price(bonus_inst, TODAY.isoformat(), "520")
    _, r2 = _result(b2)
    assert r2.loss_suggestions == []
    (entry,) = r2.left_out
    assert _left_reasons(entry) == {"bonus_stripping"}
    note = entry.reasons[0].message
    assert "ignored under s.94(8)" in note and "ex-date 2026-12-10" in note
    assert "no record date was entered" in note
    assert all(
        w.code != "bonus_stripping"
        for s in r2.gain_suggestions + r2.loss_suggestions
        for w in s.warnings
    )

def test_statement_bonus_credit_without_saved_action_leaves_the_loss_out():
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "160000", day="2026-05-01", short_term=True)
    inst = b.instrument("Statement Bonus Ltd")
    b.buy(acc, inst, "2026-10-20", "100", "100000")
    b.event(
        acc,
        inst,
        "TRANSFER_IN",
        "2026-11-24",
        "100",
        "0",
        detail={
            "cdsl_depository_txn": True,
            "description": "Bonus Issue",
            "cost_known": True,
            "acquired_known": True,
        },
    )
    b.price(inst, TODAY.isoformat(), "520")
    _, r = _result(b)
    assert r.loss_suggestions == []
    (entry,) = [e for e in r.left_out if e.instrument_id == inst]
    (reason,) = [x for x in entry.reasons if x.code == "bonus_stripping"]
    msg = reason.message.lower()
    assert "bonus-stripping" in msg and "may apply" in msg
    assert "record date" in msg and "save the bonus" in msg

def test_statement_bonus_credit_held_in_another_account_leaves_the_loss_out():
    b = Book()
    acc_a = b.account("TestBroker · A1")
    acc_b = b.account("TestBroker · B2")
    _existing_gain(b, acc_a, "160000", day="2026-05-01", short_term=True)
    inst = b.instrument("Other Account Statement Bonus Ltd")
    b.buy(acc_a, inst, "2026-10-20", "100", "100000")
    b.event(
        acc_b,
        inst,
        "TRANSFER_IN",
        "2026-11-24",
        "100",
        "0",
        detail={
            "cdsl_depository_txn": True,
            "description": "Bonus Issue",
            "cost_known": True,
            "acquired_known": True,
        },
    )
    b.price(inst, TODAY.isoformat(), "520")
    _, r = _result(b)
    assert not any(
        s.account_id == acc_a and s.instrument_id == inst
        for s in r.loss_suggestions
    )
    entry = next(
        e for e in r.left_out if e.account_id == acc_a and e.instrument_id == inst
    )
    assert any(
        x.code == "bonus_stripping" and "credited by a statement" in x.message
        for x in entry.reasons
    )

def test_statement_bonus_credit_outside_nine_months_or_with_saved_action_is_not_the_unknown_case():
    # Credit older than nine months is not the unknown statement-credit case.
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "160000", day="2026-05-01", short_term=True)
    inst = b.instrument("Old Statement Bonus Ltd")
    b.buy(acc, inst, "2026-01-20", "100", "100000")
    b.event(
        acc,
        inst,
        "TRANSFER_IN",
        "2026-03-17",
        "100",
        "0",
        detail={
            "cdsl_depository_txn": True,
            "description": "Bonus Issue",
            "cost_known": True,
            "acquired_known": True,
        },
    )
    b.price(inst, TODAY.isoformat(), "520")
    _, r = _result(b)
    assert len(r.loss_suggestions) == 1
    assert not any(
        "credited by a statement" in x.message
        for e in r.left_out
        for x in e.reasons
    )

    # With a saved bonus action the real rule decides, not the statement-credit fallback.
    b2 = Book()
    acc2 = b2.account()
    _existing_gain(b2, acc2, "160000", day="2026-05-01", short_term=True)
    inst2 = b2.instrument("Saved Action Bonus Ltd")
    b2.buy(acc2, inst2, "2026-10-20", "100", "100000")
    b2.bonus(
        inst2,
        "2026-11-20",
        record_date="2026-11-20",
        allotment_date="2026-11-24",
    )
    b2.price(inst2, TODAY.isoformat(), "520")
    _, r2 = _result(b2)
    assert r2.loss_suggestions == []
    (entry,) = [e for e in r2.left_out if e.instrument_id == inst2]
    msg = " ".join(x.message for x in entry.reasons)
    assert "credited by a statement" not in msg

def test_gain_suggestion_includes_bonus_stripping_cost_adjustment_and_quality_note_once():
    b = Book()
    acc = b.account()
    inst = b.instrument("Adjusted Bonus Ltd")
    b.buy(acc, inst, "2025-11-10", "100", "20000")
    b.bonus(inst, "2025-12-01", record_date="2025-12-01", allotment_date="2025-12-10")
    # Real sale inside the 9-month window while the bonus units are held: loss 10,000 ignored
    # and added to the bonus lot's cost.
    b.sell(acc, inst, "2026-05-01", "100", "10000")
    b.price(inst, TODAY.isoformat(), "200")
    ledger, r = _result(b)
    (s,) = r.gain_suggestions
    assert s.units == D("100")
    assert s.bonus_stripping_adjustment == D("10000.00")
    assert s.total_gain == D("10000.00")  # 20,000 sale less 10,000 adjusted cost
    assert s.bonus_stripping_note is not None
    assert "10,000.00" in s.bonus_stripping_note
    assert not any(s.bonus_stripping_note in note for note in s.rule_notes)
    quality = quality_payload(harvest_suggestion_quality(ledger, s))
    assert quality["state"] == "estimated"
    assert [x["code"] for x in quality["reasons"]] == ["bonus_stripping"]
    assert quality["reasons"][0]["label"] == "Bonus stripping"
    assert quality["note"].count(s.bonus_stripping_note) == 1
    _assert_recorded_matches(ledger, s)

def test_recording_matches_with_bonus_units_due_before_credit():
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "260000", day="2026-05-01", short_term=True)  # ST gain 160k
    inst = b.instrument("Due Bonus Ltd")
    b.buy(acc, inst, "2025-11-10", "100", "20000")
    b.bonus(inst, "2025-12-01", record_date="2025-12-01", allotment_date="2026-01-15")
    # Sold before the bonus units were credited (due 15 Jan 2026), so the ignored loss is held on
    # the pending bonus effect and becomes its cost when credited.
    b.sell(acc, inst, "2026-01-10", "100", "10000")
    b.price(inst, TODAY.isoformat(), "50")
    ledger, r = _result(b)
    (s,) = r.loss_suggestions
    assert s.units == D("100")
    assert s.bonus_stripping_adjustment == D("10000.00")
    assert s.total_gain == D("-5000.00")  # 5,000 sale less 10,000 cost
    quality = quality_payload(harvest_suggestion_quality(ledger, s))
    assert [x["code"] for x in quality["reasons"]] == ["bonus_stripping"]
    assert quality["note"].count(s.bonus_stripping_note) == 1
    _assert_recorded_matches(ledger, s)

def test_two_accounts_share_the_ignored_loss_and_each_records_exactly():
    b = Book()
    acc_a = b.account("TestBroker · A1")
    acc_b = b.account("TestBroker · B2")
    inst = b.instrument("Two Account Bonus Ltd")
    b.buy(acc_b, inst, "2021-01-01", "100", "10000")
    b.buy(acc_a, inst, "2025-11-10", "100", "20000")
    b.bonus(inst, "2025-12-01", record_date="2025-12-01", allotment_date="2025-12-10")
    # A's ignored loss of 10,000 is spread over both accounts' 100 bonus units (5,000 each).
    b.sell(acc_a, inst, "2026-05-01", "100", "10000")
    b.price(inst, TODAY.isoformat(), "200")
    ledger, r = _result(b)
    by_account = {s.account_id: s for s in r.gain_suggestions}
    assert set(by_account) == {acc_a, acc_b}
    a, bb = by_account[acc_a], by_account[acc_b]
    assert a.units == D("100") and a.total_gain == D("15000.00")
    assert a.bonus_stripping_adjustment == D("5000.00")
    assert bb.units == D("200") and bb.total_gain == D("25000.00")  # 10,000 + 15,000
    assert bb.bonus_stripping_adjustment == D("5000.00")
    for suggestion in (a, bb):
        quality = quality_payload(harvest_suggestion_quality(ledger, suggestion))
        assert [x["code"] for x in quality["reasons"]] == ["bonus_stripping"]
        assert quality["note"].count(suggestion.bonus_stripping_note) == 1
        _assert_recorded_matches(ledger, suggestion)

def test_recording_matches_with_bonus_adjustment_and_split():
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "300000")  # LTCG 200,000 so a long-term loss saves tax
    inst = b.instrument("Split Bonus Ltd")
    b.buy(acc, inst, "2025-11-10", "100", "20000")
    b.bonus(inst, "2025-12-01", record_date="2025-12-01", allotment_date="2025-12-10")
    b.actions[inst].append(
        CorporateAction(
            id=9001,
            instrument_id=inst,
            action_kind="SPLIT",
            ex_date=date(2026, 2, 1),
            record_date=None,
            ratio_num=D(2),
            ratio_den=D(1),
            detail={},
            source="test",
            allotment_date=None,
        )
    )
    # After the 2:1 split the original lot is 200 units (cost 20,000); selling all at 50 loses
    # 10,000, ignored and added to the 200 bonus units' scaled cost. At 40 they show a 2,000
    # long-term loss, which offsets part of the realised LTCG.
    b.sell(acc, inst, "2026-05-01", "200", "10000")
    b.price(inst, TODAY.isoformat(), "40")
    ledger, r = _result(b)
    (s,) = r.loss_suggestions
    assert s.units == D("200")
    assert s.bonus_stripping_adjustment == D("10000.00")
    assert s.total_gain == D("-2000.00")
    quality = quality_payload(harvest_suggestion_quality(ledger, s))
    assert {x["code"] for x in quality["reasons"]} == {
        "holding_period_unverified",
        "bonus_stripping",
    }
    assert quality["note"].count(s.bonus_stripping_note) == 1
    for note in s.rule_notes:
        assert quality["note"].count(note) == 1
        assert note not in s.bonus_stripping_note
    _assert_recorded_matches(ledger, s)

def test_closed_year_has_no_options_and_says_so():
    b = Book(as_of=date(2026, 12, 18))
    acc = b.account()
    inst = b.instrument("Past Test Ltd")
    b.buy(acc, inst, "2023-01-10", "100", "10000")
    b.sell(acc, inst, "2025-06-10", "100", "60000")
    b.price(inst, "2025-03-28", "150")
    ledger = b.ledger()
    r = tax_harvesting(ledger, "2024-25", PAN)
    assert r.gain_suggestions == [] and r.loss_suggestions == [] and r.left_out == []
    assert r.year_note is not None and "ended" in r.year_note.lower()

def test_only_short_term_gain_warning_does_not_mention_docs_and_fund_exit_load():
    b = Book()
    acc = b.account()
    fund = b.instrument(
        "Sample Equity Fund",
        kind="mutual_fund",
        category="Equity Scheme",
        sub_category="Flexi Cap Fund",
    )
    b.buy(acc, fund, "2022-01-10", "100", "10000")
    b.price(fund, TODAY.isoformat(), "150")
    _, r = _result(b)
    (s,) = r.gain_suggestions
    assert any(w.code == "exit_load_unknown" for w in s.warnings)
    for w in s.warnings:
        assert "docs/" not in w.message and "FIFO" not in w.message
    assert "docs/" not in r.option_note and "FIFO" not in r.option_note

def test_left_out_one_row_per_holding_with_all_reasons_and_elss_dates_range():
    b = Book()
    acc = b.account()
    both = b.instrument("Both Unknown Ltd")
    b.buy(
        acc,
        both,
        "2024-01-10",
        "100",
        "10000",
        detail={"cost_known": False, "acquired_known": False},
    )
    b.price(both, TODAY.isoformat(), "150")
    # 36 monthly ELSS purchases: one row with first and last unlock dates.
    elss = b.instrument(
        "Monthly ELSS",
        kind="mutual_fund",
        category="Equity Scheme",
        sub_category="ELSS",
    )
    for m in range(36):
        year = 2024 + (m // 12)
        month = (m % 12) + 1
        b.buy(acc, elss, f"{year}-{month:02d}-01", "10", "1000")
    b.price(elss, TODAY.isoformat(), "80")
    ledger, r = _result(b)
    entries = {(e.account_id, e.instrument_id): e for e in r.left_out}
    assert set(entries) == {(acc, both), (acc, elss)}
    both_entry = entries[(acc, both)]
    assert _left_reasons(both_entry) == {"cost_unknown", "purchase_date_unknown"}
    elss_entry = entries[(acc, elss)]
    assert elss_entry.units == D("360") and elss_entry.locked_units == D("360")
    assert elss_entry.unlocks_on == date(2027, 1, 1)
    assert elss_entry.unlocks_last_on == date(2029, 12, 1)
    assert len(elss_entry.reasons) == 1 and elss_entry.reasons[0].code == "elss_locked"

def test_non_equity_gain_is_held_out_with_reason():
    b = Book()
    acc = b.account()
    debt = b.instrument(
        "Sample Debt Fund",
        kind="mutual_fund",
        category="Debt Scheme",
        sub_category="Liquid Fund",
    )
    b.buy(acc, debt, "2022-01-10", "1000", "100000")
    b.price(debt, TODAY.isoformat(), "130")
    _, r = _result(b)
    assert r.gain_suggestions == []
    (entry,) = r.left_out
    assert "gain_not_tax_free_equity" in _left_reasons(entry)

def test_a_long_term_loss_that_lowers_slab_gain_is_suggested():
    b = Book()
    acc = b.account()
    # Realised: equity LTCG +50,000, equity STCL -60,000, debt-fund slab gain +40,000.
    gainer = b.instrument("Long Gainer")
    b.buy(acc, gainer, "2021-01-01", "100", "100000")
    b.sell(acc, gainer, "2026-05-01", "100", "150000")
    stloss = b.instrument("Short Loser")
    b.buy(acc, stloss, "2026-04-01", "100", "100000")
    b.sell(acc, stloss, "2026-06-01", "100", "40000")
    debt = b.instrument(
        "Debt Slab",
        kind="mutual_fund",
        category="Debt Scheme",
        sub_category="Liquid Fund",
    )
    b.buy(acc, debt, "2026-04-01", "1000", "100000")
    b.sell(acc, debt, "2026-05-01", "1000", "140000")
    # Held: 100 shares bought 2020 at 1,000, now 500 -> LT loss 30,000 for 60 units.
    held = b.instrument("Held Ltd")
    b.buy(acc, held, "2020-01-01", "100", "100000")
    b.price(held, TODAY.isoformat(), "500")
    ledger, r = _result(b)
    (loss,) = r.loss_suggestions
    assert loss.units == D("60")
    assert loss.total_gain == D("-30000.00")
    assert loss.long_term_gain == D("-30000.00")
    _assert_recorded_matches(ledger, loss)
    draft, _ = _record(ledger, loss)
    _tax, slab, _report = _metrics(draft)
    assert slab == D("0.00")
    # A 31-Jan-2018 value of 1 does not change this result.
    ledger.nav_2018[held] = D("1")
    _, r2 = _result_from_ledger(ledger)
    (loss2,) = r2.loss_suggestions
    assert (loss2.units, loss2.total_gain) == (D("60"), D("-30000.00"))

def test_a_second_option_changing_the_first_is_dropped():
    b = Book()
    a1 = b.account("TestBroker · A1")
    a2 = b.account("TestBroker · A2")
    _existing_gain(b, a1, "130000", day="2026-06-01", short_term=True)  # STCG 30,000
    bon = b.instrument("Bon")
    b.buy(a1, bon, "2026-07-01", "100", "20000")
    b.buy(a1, bon, "2026-09-01", "10", "20000")
    b.buy(a2, bon, "2026-07-02", "10", "2000")
    b.buy(a2, bon, "2026-09-01", "10", "20000")
    b.bonus(bon, "2026-08-01", record_date="2026-08-01")
    zeta = b.instrument("Zeta")
    b.buy(a1, zeta, "2026-05-01", "100", "20000")
    b.price(bon, TODAY.isoformat(), "100")
    b.price(zeta, TODAY.isoformat(), "100")
    ledger, r = _result(b)
    assert [
        (s.instrument_name, s.account_label, s.units, s.total_gain)
        for s in r.loss_suggestions
    ] == [("Bon", "TestBroker · A1", D("210"), D("-9000.00"))]
    assert not any(
        s.instrument_name == "Zeta"
        for s in r.gain_suggestions + r.loss_suggestions
    )
    # Re-recording the listed options in order gives exactly the shown gain, and the earlier
    # option keeps its figure.
    draft = ledger
    eid = max((e.id for e in ledger.events), default=0) + 1
    for s in r.loss_suggestions:
        draft = replace(draft, events=[*draft.events, _sale_event(s, eid)], memo={})
        rep = replay_lots(draft, as_of=draft.as_of)
        got = realized_gains(draft, FY, PAN, replay=rep)
        rows = [x for x in got.rows if x.sell_event_id == eid]
        assert sum((x.gain for x in rows), ZERO) == s.total_gain
        eid += 1

def test_left_out_reason_one_unit_gain_above_room():
    b = Book()
    acc = b.account()
    inst = b.instrument("Big Price Ltd")
    b.buy(acc, inst, "2021-01-05", "1", "10000")
    b.price(inst, TODAY.isoformat(), "160000")
    _, r = _result(b)
    assert r.gain_suggestions == []
    (entry,) = r.left_out
    by_code = {x.code: x for x in entry.reasons}
    assert "tax_free_limit_used" not in by_code
    assert "gain_above_room" in by_code
    msg = by_code["gain_above_room"].message.replace(",", "")
    assert "125000" in msg and "150000" in msg and "room" in msg.lower()

def test_left_out_reasons_not_tax_free_for_non_equity_and_short_term():
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "300000")  # LTCG 200,000 uses the whole room
    gold = b.instrument("Gold Bond", kind="sgb")
    b.buy(acc, gold, "2020-01-01", "100", "100000")
    b.price(gold, TODAY.isoformat(), "200000")
    short = b.instrument("Recent Share Ltd")
    b.buy(acc, short, "2026-10-01", "100", "10000")
    b.price(short, TODAY.isoformat(), "20000")
    _, r = _result(b)
    by_inst = {e.instrument_id: {x.code for x in e.reasons} for e in r.left_out}
    assert "gain_not_tax_free_equity" in by_inst[gold]
    assert "only_short_term_gains" in by_inst[short]
    for codes in by_inst.values():
        assert "tax_free_limit_used" not in codes

def test_loss_touching_tax_free_room_says_so_on_the_option():
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "130000", day="2026-06-01", short_term=True)  # STCG 30,000
    fund = b.instrument(
        "Slab Loss Fund",
        kind="mutual_fund",
        category="Debt Scheme",
        sub_category="Liquid Fund",
    )
    b.buy(acc, fund, "2026-04-01", "1000", "10000")
    b.price(fund, TODAY.isoformat(), "5")
    ledger, r = _result(b)
    (loss,) = r.loss_suggestions
    assert loss.units == D("999.996")
    assert loss.total_gain == D("-4999.98")
    warning = [w for w in loss.warnings if w.code == "uses_tax_free_room"]
    assert warning, loss.warnings
    assert "tax-free room" in warning[0].message.lower()
    rep = replay_lots(ledger, as_of=ledger.as_of)
    gains = realized_gains(ledger, FY, PAN, replay=rep)
    room_before = ltcg_112a_headroom(
        gains.rows, gains.ltcg_112a_exemption_limit, D("12.5")
    )
    draft, _ = _record(ledger, loss)
    rep2 = replay_lots(draft, as_of=draft.as_of)
    gains2 = realized_gains(draft, FY, PAN, replay=rep2)
    room_after = ltcg_112a_headroom(
        gains2.rows, gains2.ltcg_112a_exemption_limit, D("12.5")
    )
    assert room_before == D("125000.00")
    assert room_after == D("0.00")

def test_loss_only_reducing_exempt_covered_gain_is_not_suggested():
    b = Book()
    acc = b.account()
    gainer = b.instrument("Exempt Gainer")
    b.buy(acc, gainer, "2021-01-01", "100", "100000")
    b.sell(acc, gainer, "2026-05-01", "100", "130000")  # LTCG 30,000, below room
    loser = b.instrument("Covered Loser")
    b.buy(acc, loser, "2020-01-01", "100", "100000")
    b.price(loser, TODAY.isoformat(), "800")  # LT loss 20,000, still under room
    _, r = _result(b)
    assert r.loss_suggestions == []

def test_etf_without_amfi_category_is_not_elss():
    assert elss_status(kind="etf", isin="INF000T03ETF") is False
    assert elss_status(kind="etf") is False
    # An AMFI ELSS heading still decides the class whatever kind was stored.
    assert (
        elss_status(
            kind="etf",
            category="Equity Scheme",
            sub_category="ELSS",
        )
        is True
    )

def test_short_term_warning_does_not_say_part_when_all_short():
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "260000", day="2026-05-01", short_term=True)  # STCG 160,000
    inst = b.instrument("All Short Ltd")
    b.buy(acc, inst, "2026-06-01", "1000", "200000")
    b.price(inst, TODAY.isoformat(), "100")
    _, r = _result(b)
    (loss,) = r.loss_suggestions
    warn = next(w for w in loss.warnings if w.code == "short_term_part")
    assert "part of" not in warn.message.lower()
    assert "this sale is short term" in warn.message.lower()

# --- Recording, sequential lists, limits, random and slow checks --------------------------------

def _assert_sequential_and_record(ledger: Ledger, fy: str, pan: str) -> None:
    report = tax_harvesting(ledger, fy, pan)
    initial_tax, initial_slab, _ = _metrics(ledger, fy, pan)
    # One by one, each option must not raise the tax or slab-rate gain, and recording it as a
    # real sale must reproduce its short/long/total gain to the paisa (including bonus stripping
    # effects from earlier sales in the same list).
    for lst in (report.gain_suggestions, report.loss_suggestions):
        draft = ledger
        eid = max((e.id for e in ledger.events), default=0) + 1
        before_tax, before_slab = initial_tax, initial_slab
        for s in lst:
            draft = replace(draft, events=[*draft.events, _sale_event(s, eid)], memo={})
            rep = replay_lots(draft, as_of=draft.as_of)
            got = realized_gains(draft, fy, pan, replay=rep)
            rows = [r for r in got.rows if r.sell_event_id == eid]
            assert sum((r.units for r in rows), ZERO) == s.units, s
            short = sum((r.gain for r in rows if r.term == "STCG"), ZERO)
            long = sum((r.gain for r in rows if r.term == "LTCG"), ZERO)
            assert (short, long, short + long) == (
                s.short_term_gain,
                s.long_term_gain,
                s.total_gain,
            ), s
            eid += 1
            tax, slab, _ = _metrics(draft, fy, pan)
            assert tax <= before_tax and slab <= before_slab, s
            if lst is report.loss_suggestions:
                assert tax < before_tax or slab < before_slab, s
            before_tax, before_slab = tax, slab
        after_tax, after_slab, _ = _metrics(draft, fy, pan)
        assert after_tax <= initial_tax and after_slab <= initial_slab
    if report.gain_suggestions:
        _, _, before = _metrics(ledger, fy, pan)
        assert sum(s.total_gain for s in report.gain_suggestions) <= max(
            ZERO, before.ltcg_112a_headroom
        )
        draft = _record_all(ledger, report.gain_suggestions, pan)
        after_tax, after_slab, after = _metrics(draft, fy, pan)
        assert after_tax <= initial_tax and after_slab <= initial_slab
        assert after.estimated_ltcg_112a_tax <= before.estimated_ltcg_112a_tax
    if report.loss_suggestions:
        draft = _record_all(ledger, report.loss_suggestions, pan)
        after_tax, after_slab, _ = _metrics(draft, fy, pan)
        assert after_tax <= initial_tax and after_slab <= initial_slab

def test_demo_data_record_every_suggestion_and_limits(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    conn.close()
    conn = connect_rw(cfg.db_path)
    ledger = load_ledger(conn)
    conn.close()
    for pan in sorted(ledger.pans):
        _assert_sequential_and_record(ledger, FY, pan)
        report = tax_harvesting(ledger, FY, pan)
        # One row per holding and every holding with units is either an option or left out.
        left_keys = {(e.account_id, e.instrument_id) for e in report.left_out}
        opt_keys = {
            (s.account_id, s.instrument_id)
            for s in report.gain_suggestions + report.loss_suggestions
        }
        assert len(left_keys) == len(report.left_out)
        for key in left_keys & opt_keys:
            entry = next(e for e in report.left_out if (e.account_id, e.instrument_id) == key)
            assert entry.locked_units > ZERO or entry.units < D("1e20")
        held = {
            (lot.account_id, lot.instrument_id)
            for lot in replay_lots(ledger, as_of=TODAY).open_lots
            if lot.owner_pan == pan and lot.remaining_units > ZERO
        }
        assert held <= left_keys | opt_keys
    meera = "FGHIJ5678K"
    report = tax_harvesting(ledger, FY, meera)
    names = {s.instrument_name for s in report.gain_suggestions + report.loss_suggestions}
    assert "Kotak ELSS Tax Saver Fund - Regular Growth" not in names
    assert any(
        e.instrument_name == "Kotak ELSS Tax Saver Fund - Regular Growth"
        and "elss_locked" in _left_reasons(e)
        for e in report.left_out
    )

def _random_book(seed: int) -> tuple[Book, str]:
    import random

    rng = random.Random(seed)
    b = Book(as_of=TODAY)
    accounts = [b.account(f"TestBroker · R{i}") for i in range(3)]
    acc0 = accounts[0]
    gainer = b.instrument("00 Random Gainer Ltd")
    loser = b.instrument("00 Random Loser Ltd")
    if rng.random() < 0.8:
        b.buy(acc0, gainer, "2021-01-01", "100", "100000")
        b.sell(acc0, gainer, "2026-06-01", "100", str(D(rng.choice(["150000", "300000", "90000"]))))
    if rng.random() < 0.8:
        b.buy(acc0, loser, "2021-02-01", "100", "180000")
        b.sell(acc0, loser, "2026-06-15", "100", str(D(rng.choice(["90000", "140000", "210000"]))))
    shares = [b.instrument(f"Random Share {i} Ltd") for i in range(3)]
    normal_fund = b.instrument(
        "Random Equity Fund",
        kind="mutual_fund",
        category="Equity Scheme",
        sub_category="Flexi Cap Fund",
    )
    elss = b.instrument(
        "Random ELSS Fund",
        kind="mutual_fund",
        category="Equity Scheme",
        sub_category="ELSS",
    )
    debt = b.instrument(
        "Random Debt Fund",
        kind="mutual_fund",
        category="Debt Scheme",
        sub_category="Liquid Fund",
    )
    guessed = b.instrument(
        "Random Balanced Fund",
        kind="mutual_fund",
        category="Hybrid Scheme",
        sub_category="Dynamic Asset Allocation or Balanced Advantage",
    )
    symbols = shares + [normal_fund, elss, debt, guessed]
    for symbol in symbols:
        acc = rng.choice(accounts)
        kind = b.instruments[symbol].kind
        old = rng.choice(["2021-03-01", "2022-06-01", "2023-04-01", "2024-09-01"])
        recent = "2026-10-01"
        for day, qty in (
            (old, "100" if kind == "equity" else "1000"),
            (recent, "50" if kind == "equity" else "500"),
        ):
            if rng.random() < 0.75:
                amount = str(D(qty) * D(rng.choice(["100", "200", "300"])))
                b.buy(acc, symbol, day, qty, amount)
        if kind == "equity" and rng.random() < 0.35:
            if rng.random() < 0.5:
                b.actions[symbol].append(
                    CorporateAction(
                        id=1000 + symbol,
                        instrument_id=symbol,
                        action_kind="SPLIT",
                        ex_date=date(2025, 3, 1),
                        record_date=None,
                        ratio_num=D(2),
                        ratio_den=D(1),
                        detail={},
                        source="test",
                        allotment_date=None,
                    )
                )
            else:
                b.bonus(symbol, "2024-11-01")
        b.price(symbol, TODAY.isoformat(), rng.choice(["80", "100", "120", "150", "200", "320"]))
        if rng.random() < 0.2:
            acc_i = rng.choice(accounts)
            b.buy(
                acc_i,
                symbol,
                "2026-11-20",
                "10",
                "1000",
                detail={"order_execution_time": "09:15:00"},
            )
            b.sell(
                acc_i,
                symbol,
                "2026-11-20",
                "10",
                "900",
                detail={"order_execution_time": "14:00:00"},
            )
    # Bonus-stripping cases: a credited bonus with an ignored loss (possibly split and shared with
    # another account) and bonus units due but not yet credited.
    bp = b.instrument("Random Bonus Adjusted Ltd")
    acc_ba = rng.choice(accounts)
    acc_bb = rng.choice([a for a in accounts if a != acc_ba])
    b.buy(acc_bb, bp, "2021-01-01", "100", "10000")
    b.buy(acc_ba, bp, "2025-11-05", "100", "20000")
    b.bonus(bp, "2025-12-01", record_date="2025-12-01", allotment_date="2025-12-10")
    bonus_split = rng.random() < 0.35
    if bonus_split:
        b.actions[bp].append(
            CorporateAction(
                id=5000 + bp,
                instrument_id=bp,
                action_kind="SPLIT",
                ex_date=date(2026, 2, 1),
                record_date=None,
                ratio_num=D(2),
                ratio_den=D(1),
                detail={},
                source="test",
                allotment_date=None,
            )
        )
    b.sell(acc_ba, bp, "2026-05-01", "200" if bonus_split else "100", "10000")
    b.price(bp, TODAY.isoformat(), "10" if bonus_split else rng.choice(["120", "200"]))

    bpending = b.instrument("Random Bonus Due Ltd")
    acc_p = rng.choice(accounts)
    b.buy(acc_p, bpending, "2026-10-20", "100", "20000")
    b.bonus(
        bpending,
        "2026-11-20",
        record_date="2026-11-20",
        allotment_date="2027-01-15",
    )
    b.price(bpending, TODAY.isoformat(), rng.choice(["100", "150"]))
    return b, PAN

@pytest.mark.parametrize("seed", range(12))
def test_random_portfolios_record_every_suggestion_and_keep_total_tax(seed: int) -> None:
    b, pan = _random_book(seed)
    ledger = b.ledger()
    _assert_sequential_and_record(ledger, FY, pan)
    report = tax_harvesting(ledger, FY, pan)
    elss_ids = [i.id for i in ledger.instruments.values() if i.name == "Random ELSS Fund"]
    for s in report.gain_suggestions + report.loss_suggestions:
        if s.instrument_id in elss_ids:
            assert s.units <= D("1000")
    # The due-but-not-credited bonus in this seed must be ignored and explained, not suggested.
    assert any(
        any(r.code == "bonus_stripping" for r in e.reasons)
        for e in report.left_out
    )

def test_random_bonus_cases_include_adjusted_suggestions_and_ignore_due_bonus_losses() -> None:
    seen_adjusted = 0
    adjusted_accounts: set[int] = set()
    for seed in range(12):
        b, pan = _random_book(seed)
        ledger = b.ledger()
        _assert_sequential_and_record(ledger, FY, pan)
        report = tax_harvesting(ledger, FY, pan)
        suggestions = report.gain_suggestions + report.loss_suggestions
        for s in suggestions:
            if s.bonus_stripping_note or s.bonus_stripping_adjustment:
                seen_adjusted += 1
                adjusted_accounts.add(s.account_id)
                quality = quality_payload(harvest_suggestion_quality(ledger, s))
                assert "bonus_stripping" in [x["code"] for x in quality["reasons"]]
                assert quality["note"].count(s.bonus_stripping_note) == 1
        assert any(
            any(r.code == "bonus_stripping" for r in e.reasons)
            for e in report.left_out
        )
    assert seen_adjusted > 0
    assert len(adjusted_accounts) > 1

def test_slow_try_every_n_confirms_choice_on_small_portfolios() -> None:
    import random

    for seed in range(15):
        rng = random.Random(seed + 500)
        b = Book()
        acc = b.account()
        gainer = b.instrument("Realised Gainer")
        b.buy(acc, gainer, "2021-01-01", "100", "100000")
        b.sell(acc, gainer, "2026-06-01", "100", str(rng.choice(["80000", "130000", "200000", "300000"])))
        insts = [b.instrument(f"Small {i}") for i in range(rng.randint(1, 2))]
        for inst in insts:
            dates = ["2024-01-10", "2026-06-01", "2024-06-01"]
            for j in range(rng.randint(1, 2)):
                q = rng.randint(1, 12)
                cost = rng.randint(50, 250)
                b.buy(acc, inst, dates[j], str(q), str(q * cost))
            b.price(inst, TODAY.isoformat(), str(rng.randint(50, 300)))
        # A small bonus-stripping case: ignored loss adjusts the bonus lot's cost and may be split.
        if seed % 2 == 0:
            bi = b.instrument("Small Bonus")
            b.buy(acc, bi, "2025-11-05", "20", "4000")
            b.bonus(bi, "2025-12-01", record_date="2025-12-01", allotment_date="2025-12-10")
            b.sell(acc, bi, "2026-05-01", "10", "500")
            b.price(bi, TODAY.isoformat(), str(rng.choice([100, 200, 300])))
        ledger = b.ledger()
        report = tax_harvesting(ledger, FY, PAN)
        for mode, lst in (("loss", report.loss_suggestions), ("gain", report.gain_suggestions)):
            draft = ledger
            eid = max((e.id for e in ledger.events), default=0) + 1
            for s in lst:
                before_tax, before_slab, _ = _metrics(draft, FY, PAN)
                rep = replay_lots(draft, as_of=draft.as_of)
                max_units = sum(
                    (
                        lot.remaining_units
                        for lot in rep.open_lots
                        if lot.account_id == s.account_id
                        and lot.instrument_id == s.instrument_id
                    ),
                    ZERO,
                )
                best = None
                for n in range(1, int(max_units) + 1):
                    ev = LedgerEvent(
                        id=eid,
                        event_type="SELL",
                        account_id=s.account_id,
                        instrument_id=s.instrument_id,
                        trade_date=s.sale_date,
                        settle_date=None,
                        quantity=Decimal(n),
                        price=s.price,
                        amount=Decimal(n) * s.price,
                        fees=ZERO,
                        currency="INR",
                        related_event_id=None,
                        source_kind="manual",
                        import_file_id=None,
                        dedup_key=f"slow-{eid}",
                        occurrence_index=0,
                        detail={},
                    )
                    trial = replace(draft, events=[*draft.events, ev], memo={})
                    tax, slab, trial_report = _metrics(trial, FY, PAN)
                    rows = [r for r in trial_report.rows if r.sell_event_id == eid]
                    if not rows or sum((r.units for r in rows), ZERO) != Decimal(n):
                        continue
                    if many_exempt := any(r.term == "EXEMPT" for r in rows):
                        _ = many_exempt
                        continue
                    if not (tax <= before_tax and slab <= before_slab):
                        continue
                    sg = sum((r.gain for r in rows if r.term == "STCG"), ZERO)
                    lg = sum((r.gain for r in rows if r.term == "LTCG"), ZERO)
                    lt112 = sum(
                        (r.gain for r in rows if r.term == "LTCG" and r.section == "112A"),
                        ZERO,
                    )
                    if mode == "loss":
                        if not (tax < before_tax or slab < before_slab):
                            continue
                        if sg + lg >= 0:
                            continue
                        key = (tax, slab, n)
                    else:
                        if lt112 <= 0:
                            continue
                        key = (-lt112, n)
                    if best is None or key < best[0]:
                        best = (key, Decimal(n))
                assert best is not None and best[1] == s.units, (seed, mode, s.instrument_id, best, s.units)
                draft = replace(draft, events=[*draft.events, _sale_event(s, eid)], memo={})
                eid += 1

@pytest.mark.speed
def test_harvesting_performance_targets() -> None:
    def book_ledger(holdings: int, lots: int, bonuses: int = 0):
        b = Book()
        acc = b.account()
        # Some realised gains so loss search is exercised as well as gain search.
        g = b.instrument("Realised Long")
        b.buy(acc, g, "2021-01-01", "100", "100000")
        b.sell(acc, g, "2026-06-01", "100", "500000")
        st = b.instrument("Realised Short")
        b.buy(acc, st, "2026-04-01", "100", "100000")
        b.sell(acc, st, "2026-06-01", "100", "400000")
        rng = __import__("random").Random(7)
        for i in range(holdings):
            inst = b.instrument(f"Perf Share {i} Ltd")
            for j in range(lots):
                day = "2021-01-01"
                b.buy(acc, inst, day, "10", str(D(10) * D(100 + j * 3)))
            b.price(inst, TODAY.isoformat(), rng.choice(["80", "120", "180", "280", "400"]))
            if i < bonuses:
                b.bonus(inst, "2026-08-01", record_date="2026-08-01")
        return b.ledger()

    def funds_ledger():
        b = Book()
        acc = b.account()
        for fi in range(3):
            inst = b.instrument(
                f"Perf Fund {fi}",
                kind="mutual_fund",
                category="Equity Scheme",
                sub_category="Flexi Cap Fund",
            )
            start = date(2024, 1, 1)
            for j in range(900):
                day = start + __import__("datetime").timedelta(days=j)
                b.buy(acc, inst, day, "1", str(D(100) + D(j % 50)))
            b.price(inst, TODAY.isoformat(), "500")
        return b.ledger()

    cases = (
        # Many lots in one holding, so work over all its lots for each lot shows.
        ("100 holdings x 200 lots", book_ledger(100, 200), 4.0),
        ("300 holdings x 10 lots", book_ledger(300, 10), 3.0),
        ("300 holdings x 10 lots, ten with a recent bonus", book_ledger(300, 10, 10), 3.0),
        ("3600 lots", book_ledger(300, 12), 4.0),
        ("3 funds x 900 daily", funds_ledger(), 4.0),
    )
    for label, ledger, limit in cases:
        elapsed = fastest(lambda ledger=ledger: tax_harvesting(ledger, FY, PAN), limit)
        assert elapsed < limit, f"{label}: {elapsed:.3f}s (target < {limit}s)"

def test_seeded_random_against_plain_brute_force() -> None:
    import random

    for seed in range(120):
        rng = random.Random(seed + 9000)
        b = Book()
        acc = b.account()
        # Realised mix: long equity, short equity, and a debt-fund slab result.
        long_inst = b.instrument(f"Real Long {seed}")
        b.buy(acc, long_inst, "2021-01-01", "10", str(D(rng.choice([500, 1500, 3000]))))
        b.sell(acc, long_inst, "2026-06-01", "10", str(D(rng.choice([500, 1500, 4000, 6000]))))
        short_inst = b.instrument(f"Real Short {seed}")
        b.buy(acc, short_inst, "2026-04-01", "10", str(D(rng.choice([500, 1500, 3000]))))
        b.sell(acc, short_inst, "2026-07-01", "10", str(D(rng.choice([0, 1000, 3000, 5000]))))
        if rng.random() < 0.7:
            debt = b.instrument(
                f"Real Debt {seed}",
                kind="mutual_fund",
                category="Debt Scheme",
                sub_category="Liquid Fund",
            )
            b.buy(acc, debt, "2026-04-01", "100", str(D(rng.choice([5000, 10000]))))
            b.sell(acc, debt, "2026-07-15", "100", str(D(rng.choice([3000, 9000, 15000]))))
        held = b.instrument(f"Held {seed} Ltd")
        bonus_case = seed % 4 == 0
        split_case = seed % 5 == 0
        lots = rng.randint(1, 2)
        for j in range(lots):
            if bonus_case and j == 0:
                day = "2026-06-01"
            elif split_case and j == 0:
                day = "2021-01-01"
            else:
                day = rng.choice(["2020-01-10", "2024-03-15", "2026-06-01"])
            qty = rng.randint(1, 4)
            cost = rng.choice([40, 80, 120, 200, 320])
            fees = rng.choice([0, 0, 5, 25])
            b.buy(acc, held, day, str(qty), str(qty * cost), fees=str(fees))
        if bonus_case:
            b.bonus(held, "2026-08-01", record_date="2026-08-01", allotment_date="2026-09-01")
        if split_case:
            b.actions[held].append(
                CorporateAction(
                    id=7000 + seed,
                    instrument_id=held,
                    action_kind="SPLIT",
                    ex_date=date(2025, 3, 1),
                    record_date=None,
                    ratio_num=D(2),
                    ratio_den=D(1),
                    detail={},
                    source="test",
                    allotment_date=None,
                )
            )
        price = D(rng.choice(["20", "40", "80", "120", "180", "260", "400"]))
        b.price(held, TODAY.isoformat(), str(price))
        ledger = b.ledger()
        report = tax_harvesting(ledger, FY, PAN)
        actual_loss = next(
            (s for s in report.loss_suggestions if s.instrument_id == held), None
        )
        actual_gain = next(
            (s for s in report.gain_suggestions if s.instrument_id == held), None
        )
        assert not (actual_loss and actual_gain), seed
        before_tax, before_slab, base_report = _metrics(ledger)
        headroom = base_report.ltcg_112a_headroom if base_report.totals_complete else None
        rep = replay_lots(ledger, as_of=ledger.as_of)
        max_units = int(
            sum(
                (
                    lot.remaining_units
                    for lot in rep.open_lots
                    if lot.instrument_id == held
                    and lot.account_id == acc
                    and lot.remaining_units > ZERO
                ),
                ZERO,
            )
        )
        eid = max((e.id for e in ledger.events), default=0) + 1
        brute_loss = None
        brute_gain = None
        for n in range(1, max_units + 1):
            event = LedgerEvent(
                id=eid,
                event_type="SELL",
                account_id=acc,
                instrument_id=held,
                trade_date=TODAY,
                settle_date=None,
                quantity=D(n),
                price=price,
                amount=D(n) * price,
                fees=ZERO,
                currency="INR",
                related_event_id=None,
                source_kind="manual",
                import_file_id=None,
                dedup_key=f"brute-{eid}",
                occurrence_index=0,
                detail={},
            )
            trial = replace(ledger, events=[*ledger.events, event], memo={})
            rep2 = replay_lots(trial, as_of=trial.as_of)
            if any(sm.sell_event_id == eid for sm in rep2.speculative_matches):
                continue
            gr = realized_gains(trial, FY, PAN, replay=rep2)
            if any(ir.sell_event_id == eid for ir in gr.incomplete_rows):
                continue
            rows = [r for r in gr.rows if r.sell_event_id == eid]
            if not rows or sum((r.units for r in rows), ZERO) != D(n):
                continue
            if any(r.term == "EXEMPT" for r in rows):
                continue
            so = set_off_losses(gr.rows, gr.ltcg_112a_exemption_limit)
            tax = (
                gr.estimated_stcg_111a_tax
                + gr.estimated_ltcg_112a_tax
                + gr.estimated_ltcg_112_tax
            )
            slab = so.slab_left
            if tax > before_tax or slab > before_slab:
                continue
            short = sum((r.gain for r in rows if r.term == "STCG"), ZERO)
            long = sum((r.gain for r in rows if r.term == "LTCG"), ZERO)
            lt112 = sum(
                (r.gain for r in rows if r.term == "LTCG" and r.section == "112A"),
                ZERO,
            )
            if (tax < before_tax or slab < before_slab) and short + long < ZERO:
                key = (tax, slab, D(n))
                if brute_loss is None or key < brute_loss[0]:
                    brute_loss = (key, D(n), short, long)
            if lt112 > ZERO and (headroom is None or lt112 <= headroom):
                key = (-lt112, D(n))
                if brute_gain is None or key < brute_gain[0]:
                    brute_gain = (key, D(n), short, long)
        if brute_loss is not None:
            assert actual_loss is not None and actual_gain is None, (seed, brute_loss)
            assert actual_loss.units == brute_loss[1], (seed, brute_loss, actual_loss)
            assert actual_loss.short_term_gain == brute_loss[2]
            assert actual_loss.long_term_gain == brute_loss[3]
        elif brute_gain is not None:
            assert actual_gain is not None and actual_loss is None, (seed, brute_gain)
            assert actual_gain.units == brute_gain[1], (seed, brute_gain, actual_gain)
            assert actual_gain.short_term_gain == brute_gain[2]
            assert actual_gain.long_term_gain == brute_gain[3]
        else:
            assert actual_loss is None and actual_gain is None, seed
        for suggestion in (actual_loss, actual_gain):
            if suggestion is not None:
                _assert_recorded_matches(ledger, suggestion)

def test_seeded_random_fractional_funds_against_plain_brute_force() -> None:
    import random

    step = D("0.001")
    for seed in range(25):
        rng = random.Random(seed + 12000)
        b = Book()
        acc = b.account()
        gainer = b.instrument(f"Fund Gainer {seed}")
        b.buy(acc, gainer, "2021-01-01", "100", "100000")
        b.sell(acc, gainer, "2026-06-01", "100", str(D(rng.choice([160000, 220000, 300000]))))
        st = b.instrument(f"Fund Short Gainer {seed}")
        b.buy(acc, st, "2026-04-01", "100", "100000")
        b.sell(acc, st, "2026-07-01", "100", str(D(rng.choice([100000, 180000]))))
        held = b.instrument(
            f"Fractional Fund {seed}",
            kind="mutual_fund",
            category="Equity Scheme",
            sub_category="Flexi Cap Fund",
        )
        total = D("0.000")
        for _ in range(rng.randint(1, 2)):
            qty = D(rng.choice(["0.002", "0.003", "0.004"]))
            total += qty
            b.buy(acc, held, rng.choice(["2021-01-01", "2024-01-01"]), str(qty), str(qty * D(100)))
        price = D(rng.choice(["80", "150", "500000", "1500000"]))
        b.price(held, TODAY.isoformat(), str(price))
        ledger = b.ledger()
        report = tax_harvesting(ledger, FY, PAN)
        actual_loss = next(
            (s for s in report.loss_suggestions if s.instrument_id == held), None
        )
        actual_gain = next(
            (s for s in report.gain_suggestions if s.instrument_id == held), None
        )
        assert not (actual_loss and actual_gain), seed
        before_tax, before_slab, base_report = _metrics(ledger)
        headroom = base_report.ltcg_112a_headroom if base_report.totals_complete else None
        rep = replay_lots(ledger, as_of=ledger.as_of)
        max_units = sum(
            (
                lot.remaining_units
                for lot in rep.open_lots
                if lot.instrument_id == held and lot.account_id == acc
            ),
            ZERO,
        )
        max_steps = int((max_units / step).to_integral_value(rounding="ROUND_FLOOR"))
        eid = max((e.id for e in ledger.events), default=0) + 1
        brute_loss = None
        brute_gain = None
        for n in range(1, max_steps + 1):
            qty = step * n
            amount = (qty * price).quantize(D("0.01"))
            event = LedgerEvent(
                id=eid,
                event_type="SELL",
                account_id=acc,
                instrument_id=held,
                trade_date=TODAY,
                settle_date=None,
                quantity=qty,
                price=price,
                amount=amount,
                fees=ZERO,
                currency="INR",
                related_event_id=None,
                source_kind="manual",
                import_file_id=None,
                dedup_key=f"brute-fund-{eid}",
                occurrence_index=0,
                detail={},
            )
            trial = replace(ledger, events=[*ledger.events, event], memo={})
            rep2 = replay_lots(trial, as_of=trial.as_of)
            if any(sm.sell_event_id == eid for sm in rep2.speculative_matches):
                continue
            gr = realized_gains(trial, FY, PAN, replay=rep2)
            if any(ir.sell_event_id == eid for ir in gr.incomplete_rows):
                continue
            rows = [r for r in gr.rows if r.sell_event_id == eid]
            if not rows or sum((r.units for r in rows), ZERO) != qty:
                continue
            if any(r.term == "EXEMPT" for r in rows):
                continue
            so = set_off_losses(gr.rows, gr.ltcg_112a_exemption_limit)
            tax = (
                gr.estimated_stcg_111a_tax
                + gr.estimated_ltcg_112a_tax
                + gr.estimated_ltcg_112_tax
            )
            slab = so.slab_left
            if tax > before_tax or slab > before_slab:
                continue
            short = sum((r.gain for r in rows if r.term == "STCG"), ZERO)
            long = sum((r.gain for r in rows if r.term == "LTCG"), ZERO)
            lt112 = sum(
                (r.gain for r in rows if r.term == "LTCG" and r.section == "112A"),
                ZERO,
            )
            if (tax < before_tax or slab < before_slab) and short + long < ZERO:
                key = (tax, slab, qty)
                if brute_loss is None or key < brute_loss[0]:
                    brute_loss = (key, qty, short, long)
            if lt112 > ZERO and (headroom is None or lt112 <= headroom):
                key = (-lt112, qty)
                if brute_gain is None or key < brute_gain[0]:
                    brute_gain = (key, qty, short, long)
        if brute_loss is not None:
            assert actual_loss is not None and actual_gain is None, (seed, brute_loss)
            assert actual_loss.units == brute_loss[1], (seed, brute_loss, actual_loss)
        elif brute_gain is not None:
            assert actual_gain is not None and actual_loss is None, (seed, brute_gain)
            assert actual_gain.units == brute_gain[1], (seed, brute_gain, actual_gain)
        else:
            assert actual_loss is None and actual_gain is None, seed
        for suggestion in (actual_loss, actual_gain):
            if suggestion is not None:
                _assert_recorded_matches(ledger, suggestion)
def test_gain_found_when_only_the_middle_of_a_lot_fits() -> None:
    """A small old loss lot, then a lot whose whole gain is far above the room."""
    b = Book()
    _simple_case(b, [("2020-01-01", "10", "11000"), ("2021-01-01", "300", "60000")], "1000")
    ledger, report = _result(b)
    assert _only_units_gain(report) == (D(167), D(0), D("124600.00"), D("124600.00"))
    _assert_recorded_matches(ledger, report.gain_suggestions[0])

def test_gain_found_for_a_recent_bonus_share_with_a_first_lot_above_the_room() -> None:
    b = Book()
    inst = _simple_case(b, [("2021-01-01", "100", "20000")], "5000")
    b.bonus(inst, "2026-08-01", record_date="2026-08-01")
    ledger, report = _result(b)
    assert _only_units_gain(report) == (D(26), D(0), D("124800.00"), D("124800.00"))
    _assert_recorded_matches(ledger, report.gain_suggestions[0])

def test_gain_may_take_part_of_a_loss_lot_to_fit_the_room() -> None:
    """4 units gain ₹1,27,200 (too much); one unit of the loss lot behind brings it under."""
    b = Book()
    _simple_case(b, [("2021-01-01", "4", "12800"), ("2021-06-01", "6", "336000")], "35000")
    _ledger, report = _result(b)
    assert _only_units_gain(report) == (D(5), D(0), D("106200.00"), D("106200.00"))

def _big_gain_book(seed: int) -> tuple[Ledger, int, int, Decimal]:
    import random

    rng = random.Random(seed)
    b = Book()
    acc = b.account()
    if rng.random() < 0.5:
        _existing_gain(b, acc, str(rng.choice(["60000", "130000", "190000", "260000"])),
                       short_term=rng.random() < 0.4)
    inst = b.instrument("Big Ltd")
    price = rng.choice([2000, 9000, 20000])
    held = 0
    for day in sorted(rng.sample(["2017-05-01", "2020-01-01", "2021-01-01", "2023-03-01", "2024-05-01", "2026-06-15"], rng.randint(1, 4))):
        q = rng.randint(1, 14)
        held += q
        b.buy(acc, inst, day, str(q), str(q * int(price * rng.choice([0.1, 0.3, 0.8, 1.2, 2.5]))))
    if rng.random() < 0.4:
        b.bonus(inst, "2026-08-01", record_date="2026-08-01")
        held *= 2
    b.price(inst, TODAY.isoformat(), str(price))
    return b.ledger(), acc, inst, D(price)

def _check_big_gain(seed: int) -> bool:
    """Sell every quantity through the whole ledger and compare the best gain. True if one exists."""
    ledger, acc, inst, price = _big_gain_book(seed)
    report = tax_harvesting(ledger, FY, PAN)
    if any(s.instrument_id == inst for s in report.loss_suggestions):
        return False  # a holding is offered once, as a loss
    found = next((s for s in report.gain_suggestions if s.instrument_id == inst), None)
    before_tax, before_slab, _ = _metrics(ledger)
    room = report.ltcg_112a_headroom
    units = sum(
        (lot.remaining_units for lot in replay_lots(ledger, as_of=ledger.as_of).open_lots
         if lot.instrument_id == inst), ZERO,
    )
    eid = max(e.id for e in ledger.events) + 1
    best: tuple[Decimal, int] | None = None
    for n in range(1, int(units) + 1):
        sale = LedgerEvent(
            id=eid, event_type="SELL", account_id=acc, instrument_id=inst, trade_date=TODAY,
            settle_date=None, quantity=D(n), price=price, amount=D(n) * price, fees=ZERO,
            currency="INR", related_event_id=None, source_kind="manual", import_file_id=None,
            dedup_key=f"big-{eid}", occurrence_index=0, detail={},
        )
        tax, slab, trial = _metrics(replace(ledger, events=[*ledger.events, sale], memo={}))
        rows = [r for r in trial.rows if r.sell_event_id == eid]
        if sum((r.units for r in rows), ZERO) != D(n) or tax > before_tax or slab > before_slab:
            continue
        gain = sum((r.gain for r in rows if r.term == "LTCG" and r.section == "112A"), ZERO)
        if ZERO < gain <= room and (best is None or gain > best[0]):
            best = (gain, n)
    assert (found.units if found else None) == (D(best[1]) if best else None), (seed, best, found)
    return best is not None

@pytest.mark.parametrize("shard", range(4))
def test_gains_above_the_room_against_plain_brute_force(shard: int) -> None:
    with_gain = sum(_check_big_gain(seed) for seed in range(shard * 30, shard * 30 + 30))
    assert with_gain >= 8  # the portfolios do exercise the search

def test_harvesting_uses_the_statement_credit_link_not_any_earlier_bonus_action():
    """An unrelated earlier bonus of the same share must not hide a statement bonus credit (#125)."""
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "160000", day="2026-05-01", short_term=True)
    inst = b.instrument("Earlier Bonus Then Statement Credit Ltd")
    b.buy(acc, inst, "2026-01-10", "100", "100000")
    b.bonus(
        inst,
        "2026-02-01",
        record_date="2026-02-01",
        allotment_date="2026-02-01",
    )
    b.event(
        acc,
        inst,
        "TRANSFER_IN",
        "2026-11-24",
        "100",
        "0",
        detail={
            "cdsl_depository_txn": True,
            "description": "Bonus Issue",
            "cost_known": True,
            "acquired_known": True,
        },
    )
    b.price(inst, TODAY.isoformat(), "520")
    _, r = _result(b)
    assert not any(
        s.account_id == acc and s.instrument_id == inst for s in r.loss_suggestions
    )
    entry = next(
        e for e in r.left_out if e.account_id == acc and e.instrument_id == inst
    )
    assert any(
        x.code == "bonus_stripping" and "credited by a statement" in x.message
        for x in entry.reasons
    )

def test_harvesting_uses_the_link_for_a_saved_bonus_action_matching_the_statement_credit():
    """A saved bonus linked to the statement credit is handled by the real rule, not the fallback."""
    b = Book()
    acc = b.account()
    _existing_gain(b, acc, "160000", day="2026-05-01", short_term=True)
    inst = b.instrument("Linked Statement Bonus Ltd")
    b.buy(acc, inst, "2026-10-20", "100", "100000")
    b.bonus(
        inst,
        "2026-11-20",
        record_date="2026-11-20",
        allotment_date="2026-11-24",
    )
    credit_id = b.event(
        acc,
        inst,
        "TRANSFER_IN",
        "2026-11-24",
        "100",
        "0",
        detail={
            "cdsl_depository_txn": True,
            "description": "Bonus Issue",
            "cost_known": True,
            "acquired_known": True,
        },
    )
    ledger = b.ledger()
    rep = replay_lots(ledger)
    assert credit_id in rep.matched_statement_bonus_credits
    b.price(inst, TODAY.isoformat(), "520")
    _, r = _result(b)
    assert not any(
        s.account_id == acc and s.instrument_id == inst for s in r.loss_suggestions
    )
    entry = next(
        e for e in r.left_out if e.account_id == acc and e.instrument_id == inst
    )
    msg = " ".join(x.message for x in entry.reasons)
    assert "credited by a statement" not in msg
    assert any(x.code == "bonus_stripping" for x in entry.reasons)
