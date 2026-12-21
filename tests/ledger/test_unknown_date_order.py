"""Unknown purchase-date units and FIFO order (issue #129).

All PANs, names and statements are made up. Expected figures are worked out by hand.
"""

from __future__ import annotations

import json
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
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.ledger.engine import compute_holdings, load_ledger, replay_lots
from chavanni.core.ledger.models import (
    PRICED_CASH_VALUE_TYPES,
    Account,
    CorporateAction,
    Instrument,
    Ledger,
    LedgerEvent,
    PanInfo,
    PricePoint,
    SchemeClassRow,
    StatementSnapshot,
)
from chavanni.core.ledger.quality import (
    PURCHASE_DATE_UNKNOWN,
    UNKNOWN_ORDER_BEFORE_STATEMENT_NOTE,
    UNKNOWN_ORDER_NOTE,
)
from chavanni.core.pans import pan_ids
from chavanni.core.tax.gains import realized_gains, tax_harvesting
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "QQQQQ1111Q"
PAN2 = "WWWWW1234W"
ISIN = "INE009A01021"
ORIGIN = {"Origin": "https://localhost"}
FY = "2025-26"
D = Decimal

@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(2026, 6, 10, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)

def _d(s: str) -> date:
    return date.fromisoformat(s)

class Book:
    def __init__(self, pan: str = PAN, as_of: str = "2026-06-01") -> None:
        self.as_of = _d(as_of)
        self.pans = {pan: PanInfo(pan=pan, label="Test Person", is_primary=True, pan_id="p1")}
        self.accounts: dict[int, Account] = {}
        self.instruments: dict[int, Instrument] = {}
        self.events: list[LedgerEvent] = []
        self.actions: dict[int, list[CorporateAction]] = defaultdict(list)
        self.scheme_classes: dict[int, list[SchemeClassRow]] = defaultdict(list)
        self.nav_2018: dict[int, Decimal] = {}
        self.prices_by_inst: dict[int, list[PricePoint]] = defaultdict(list)
        self.snapshots: list[StatementSnapshot] = []
        self._next_acc = 1
        self._next_inst = 1
        self._next_ev = 1
        self._next_snap = 1
        self.pan = pan

    def account(
        self,
        ext: str,
        pan: str | None = None,
        kind: str = "demat",
        institution: str = "TestBroker",
    ) -> int:
        aid = self._next_acc
        self._next_acc += 1
        self.accounts[aid] = Account(
            id=aid,
            kind=kind,
            institution=institution,
            external_id=ext,
            owner_pan=pan if pan is not None else self.pan,
            holding_pattern="single",
            owner_confirmed_at=None,
            status="active",
            superseded_by=None,
        )
        return aid

    def instrument(self, kind: str = "equity", name: str = "Test Ltd") -> int:
        iid = self._next_inst
        self._next_inst += 1
        self.instruments[iid] = Instrument(
            id=iid,
            kind=kind,
            isin=f"INE{self._next_inst:04d}01010",
            amfi_code=None,
            ticker=None,
            exchange=None,
            name=name,
            amc=None,
            category=None,
            sub_category=None,
            plan_type=None,
            option_type=None,
            sector=None,
            market_cap=None,
            ter=None,
            currency="INR",
            metadata={},
        )
        self.scheme_classes[iid].append(
            SchemeClassRow(
                instrument_id=iid,
                effective_from=_d("1990-01-01"),
                effective_to=None,
                basis="equity_oriented",
                source="user",
            )
        )
        return iid

    def event(
        self,
        etype: str,
        day: str,
        qty: str,
        amount: str,
        *,
        acc: int,
        inst: int,
        fees: str = "0",
        price: str = "0",
        detail: dict | None = None,
        source: str = "manual",
        statement_units: str | None = None,
    ) -> int:
        eid = self._next_ev
        self._next_ev += 1
        self.events.append(
            LedgerEvent(
                id=eid,
                event_type=etype,
                account_id=acc,
                instrument_id=inst,
                trade_date=_d(day),
                settle_date=None,
                quantity=D(qty),
                price=D(price),
                amount=D(amount),
                fees=D(fees),
                currency="INR",
                related_event_id=None,
                source_kind=source,
                import_file_id=None,
                dedup_key=f"k{eid}",
                occurrence_index=0,
                detail=detail or {},
                statement_units=D(statement_units) if statement_units is not None else None,
            )
        )
        return eid

    def snapshot(self, acc: int, inst: int, as_of: str, units: str) -> None:
        sid = self._next_snap
        self._next_snap += 1
        self.snapshots.append(
            StatementSnapshot(
                id=sid,
                import_file_id=1,
                account_id=acc,
                instrument_id=inst,
                as_of=_d(as_of),
                reported_units=D(units),
                reported_value=None,
                source_kind="cas_cdsl",
            )
        )

    def action(
        self,
        inst: int,
        kind: str,
        ex: str,
        num: str,
        den: str,
        *,
        record: str | None = None,
        allotment: str | None = None,
    ) -> None:
        action_id = sum(len(v) for v in self.actions.values()) + 1
        self.actions[inst].append(
            CorporateAction(
                id=action_id,
                instrument_id=inst,
                action_kind=kind,
                ex_date=_d(ex),
                record_date=_d(record) if record else _d(ex),
                ratio_num=D(num),
                ratio_den=D(den),
                detail={},
                source="manual",
                allotment_date=_d(allotment) if allotment else None,
            )
        )

    def price(self, inst: int, day: str, price: str) -> None:
        self.prices_by_inst[inst].append(
            PricePoint(
                instrument_id=inst,
                as_of=_d(day),
                source="nse_bhavcopy",
                price=D(price),
                prev_close=None,
                currency="INR",
            )
        )

    def ledger(self) -> Ledger:
        return Ledger(
            as_of=self.as_of,
            pans=dict(self.pans),
            accounts=dict(self.accounts),
            instruments=dict(self.instruments),
            events=list(self.events),
            corporate_actions=dict(self.actions),
            prices_by_inst=dict(self.prices_by_inst),
            scheme_classes=dict(self.scheme_classes),
            nav_2018=dict(self.nav_2018),
            snapshots=list(self.snapshots),
            mf_holdings={},
            import_latest_dates={},
        )

OPEN_UNKNOWN = {
    "opening_balance_only": True,
    "demat_opening_balance": True,
    "cost_known": False,
    "acquired_known": False,
}

def test_example_gain_is_unknown_until_date_and_cost_entered():
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("1208160099990001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "30", "300", acc=broker, inst=inst, price="10")
    b.event(
        "OPENING_LOT",
        "2025-03-31",
        "100",
        "2000",
        acc=demat,
        inst=inst,
        price="20",
        detail=OPEN_UNKNOWN,
        statement_units="100",
    )
    b.event("SELL", "2025-06-01", "50", "1250", acc=broker, inst=inst, price="25")

    rep = replay_lots(b.ledger())
    report = realized_gains(b.ledger(), FY, PAN, replay=rep)
    assert report.rows == []
    assert report.excluded_sales_count == 1
    assert report.totals_complete is False
    assert sum(r.units for r in report.incomplete_rows) == D("50")
    assert all(r.actual_cost is None and r.acq_date is None and r.term is None for r in report.incomplete_rows)
    assert {r.sell_event_id for r in report.incomplete_rows} == {3}
    # Hand figures: proceeds 50 * 25 = 1250; with the cost of the old 100 units at 2000
    # and original date 2025-02-01, 30 units come from the Jan buy (300) and 20 from the old
    # lot (20/100 * 2000 = 400): gain (750-300) + (500-400) = 450 + 100 = 550 STCG.
    b2 = Book()
    broker2 = b2.account("Z001", kind="broker", institution="Zerodha")
    demat2 = b2.account("1208160099990001", kind="demat", institution="CDSL")
    inst2 = b2.instrument()
    b2.event("BUY", "2025-01-10", "30", "300", acc=broker2, inst=inst2, price="10")
    b2.event(
        "OPENING_LOT",
        "2025-03-31",
        "100",
        "1400",
        acc=demat2,
        inst=inst2,
        price="20",
        detail={
            "opening_balance_only": True,
            "demat_opening_balance": True,
            "cost_known": True,
            "acquired_known": True,
            "original_acq_date": "2025-02-01",
            "cost_entered_by_user": True,
            "entered_for_units": "70",
        },
        statement_units="100",
    )
    b2.event("SELL", "2025-06-01", "50", "1250", acc=broker2, inst=inst2, price="25")
    rep2 = replay_lots(b2.ledger())
    report2 = realized_gains(b2.ledger(), FY, PAN, replay=rep2)
    assert report2.incomplete_rows == []
    assert [(r.units, r.gain, r.term) for r in report2.rows] == [
        (D("30"), D("450"), "STCG"),
        (D("20"), D("100"), "STCG"),
    ]
    assert report2.stcg_111a_gain == D("550")

def test_unknown_units_fewer_than_sale_leave_certain_known_units_known():
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2024-01-10", "30", "300", acc=broker, inst=inst, price="10")
    b.event(
        "OPENING_LOT",
        "2025-03-31",
        "40",
        "800",
        acc=demat,
        inst=inst,
        price="20",
        detail=OPEN_UNKNOWN,
        statement_units="40",
    )
    b.event("SELL", "2025-06-01", "25", "625", acc=broker, inst=inst, price="25")
    rep = replay_lots(b.ledger())
    report = realized_gains(b.ledger(), FY, PAN, replay=rep)
    # The statement adds 10 unknown units; they can be older, so 25 - 10 = 15 of the known lot
    # are certainly sold.
    assert [(r.units, r.gain, r.term) for r in report.rows] == [(D("15"), D("225"), "LTCG")]
    assert sum(r.units for r in report.incomplete_rows) == D("10")
    assert report.ltcg_112a_gain == D("225")

def test_unknown_units_as_many_as_sale_make_all_uncertain():
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2024-01-10", "30", "300", acc=broker, inst=inst, price="10")
    b.event(
        "OPENING_LOT",
        "2025-03-31",
        "100",
        "2000",
        acc=demat,
        inst=inst,
        price="20",
        detail=OPEN_UNKNOWN,
        statement_units="100",
    )
    b.event("SELL", "2025-06-01", "30", "750", acc=broker, inst=inst, price="25")
    rep = replay_lots(b.ledger())
    report = realized_gains(b.ledger(), FY, PAN, replay=rep)
    assert report.rows == []
    assert sum(r.units for r in report.incomplete_rows) == D("30")

def test_unknown_in_another_pan_does_not_change_the_sale():
    b = Book()
    acc = b.account("A1", kind="demat")
    other_pan_acc = b.account("B1", kind="demat", pan=PAN2)
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "30", "300", acc=acc, inst=inst, price="10")
    b.event(
        "OPENING_LOT",
        "2025-03-31",
        "100",
        "2000",
        acc=other_pan_acc,
        inst=inst,
        price="20",
        detail=OPEN_UNKNOWN,
        statement_units="100",
    )
    b.event("SELL", "2025-06-01", "30", "750", acc=acc, inst=inst, price="25")
    rep = replay_lots(b.ledger())
    report = realized_gains(b.ledger(), FY, PAN, replay=rep)
    assert [(r.units, r.gain, r.term) for r in report.rows] == [(D("30"), D("450"), "STCG")]
    assert report.incomplete_rows == []

def test_harvesting_skips_a_known_lot_when_unknown_pool_units_may_be_older():
    b = Book(as_of="2026-06-01")
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2024-01-10", "30", "300", acc=broker, inst=inst, price="10")
    b.event(
        "OPENING_LOT",
        "2025-03-31",
        "100",
        "2000",
        acc=demat,
        inst=inst,
        price="20",
        detail=OPEN_UNKNOWN,
        statement_units="100",
    )
    b.price(inst, "2026-06-01", "25")
    rep = replay_lots(b.ledger())
    res = tax_harvesting(b.ledger(), "2026-27", PAN, replay=rep)
    assert res.gain_suggestions == []
    assert res.loss_suggestions == []
    assert any(
        r.code == PURCHASE_DATE_UNKNOWN
        for e in res.left_out
        for r in e.reasons
    )

def test_nps_scheme_change_carries_undated_units_to_the_new_scheme_holding():
    """Issue #129 with #41/#143: an undated NPS unit can make the moved units cost/date unknown."""
    def build(*, with_undated: bool) -> tuple[Book, int, int]:
        b = Book()
        acc = b.account("NPS1", kind="nps", institution="Protean")
        old = b.instrument(kind="nps", name="NPS Scheme A")
        new = b.instrument(kind="nps", name="NPS Scheme B")
        b.event("BUY", "2025-01-02", "100", "1000", acc=acc, inst=old, price="10")
        if with_undated:
            b.event(
                "OPENING_LOT",
                "2025-01-30",
                "110",
                "0",
                acc=acc,
                inst=old,
                price="0",
                detail={
                    "opening_balance_only": True,
                    "cost_known": False,
                    "acquired_known": False,
                },
                statement_units="110",
            )
        change = {"nps_scheme_change": True, "change_id": "c1"}
        b.event(
            "TRANSFER_OUT",
            "2025-02-10",
            "60",
            "0",
            acc=acc,
            inst=old,
            price="0",
            detail={**change, "cost_known": False, "acquired_known": False},
        )
        b.event(
            "TRANSFER_IN",
            "2025-02-10",
            "60",
            "0",
            acc=acc,
            inst=new,
            price="0",
            detail={**change, "cost_known": False, "acquired_known": False},
        )
        b.price(old, "2026-06-01", "25")
        b.price(new, "2026-06-01", "25")
        return b, old, new

    plain, plain_old, plain_new = build(with_undated=False)
    plain_holdings = {
        h.instrument_id: h for h in compute_holdings(plain.ledger(), pan=PAN, replay=replay_lots(plain.ledger()))
    }
    assert (plain_holdings[plain_old].units, plain_holdings[plain_old].cost_basis) == (D("40"), D("400"))
    assert plain_holdings[plain_old].unrealized_gain == D("600")
    assert (plain_holdings[plain_new].units, plain_holdings[plain_new].cost_basis) == (D("60"), D("600"))
    assert plain_holdings[plain_new].unrealized_gain == D("900")
    assert plain_holdings[plain_new].cost_known and plain_holdings[plain_new].acquired_known

    b, old, new = build(with_undated=True)
    ledger = b.ledger()
    rep = replay_lots(ledger)
    holdings = {h.instrument_id: h for h in compute_holdings(ledger, pan=PAN, replay=rep)}
    # The old scheme's holding has 10 undated units; the 60 moved units could include 10 of them.
    for iid in (old, new):
        h = holdings[iid]
        assert h.cost_known is False and h.acquired_known is False
        assert h.cost_basis is None and h.unrealized_gain is None
        assert h.cost_unknown_units == D("10")
    assert holdings[new].units == D("60")
    transfer_matches = [m for m in rep.closed_matches if m.sell_event_type == "TRANSFER_OUT"]
    assert sorted((m.units, m.acquired_known) for m in transfer_matches) == [
        (D("10"), False),
        (D("50"), True),
    ]
def _setup(tmp_path: Path) -> tuple[Config, sqlite3.Connection]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg, connect_rw(cfg.db_path)

def _client(cfg: Config, conn: sqlite3.Connection) -> TestClient:
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client
def _pid(conn: sqlite3.Connection) -> str:
    return pan_ids(conn)[PAN]

def _direct_account(conn, kind: str, institution: str, external_id: str) -> int:
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, "
                "holding_pattern, owner_confirmed_at, status, created_at) "
                "VALUES (?, ?, ?, ?, 'single', '2026-01-01', 'active', '2026-01-01')",
                (kind, institution, external_id, PAN),
            ).lastrowid
        )

def _direct_instrument(conn) -> int:
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, exchange, name) VALUES "
                "('equity', ?, 'NSE', 'Issue 129 Ltd')",
                (ISIN,),
            ).lastrowid
        )

def _direct_event(
    conn,
    *,
    event_type: str,
    account_id: int,
    instrument_id: int,
    trade_date: str,
    quantity: str,
    amount: str,
    price: str,
    detail: dict | None = None,
    statement_units: str | None = None,
) -> int:
    with write_tx(conn):
        return int(
            conn.execute(
                """
                INSERT INTO ledger_events (
                    event_type, account_id, instrument_id, trade_date, settle_date,
                    quantity, price, amount, fees, currency, source_kind, import_file_id,
                    dedup_key, occurrence_index, detail, created_at, origin
                ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, '0', 'INR', 'manual', NULL, ?, 0, ?, '2026-01-01', 'manual:test')
                """,
                (
                    event_type,
                    account_id,
                    instrument_id,
                    trade_date,
                    quantity,
                    price,
                    amount,
                    f"{event_type}-{trade_date}-{quantity}",
                    json.dumps(detail or {}),
                ),
            ).lastrowid
        )

def _price(conn, instrument_id: int, day: str, price: str) -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price) VALUES (?, ?, 'nse_bhavcopy', ?)",
            (instrument_id, day, price),
        )

def _seed_issue_129_db(tmp_path: Path) -> tuple[Config, sqlite3.Connection, int, int]:
    cfg, conn = _setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test Person', 1, '2019-01-01')",
            (PAN,),
        )
    broker = _direct_account(conn, "broker", "Zerodha", "Z129")
    demat = _direct_account(conn, "demat", "CDSL", "1208160099990129")
    inst = _direct_instrument(conn)
    _direct_event(
        conn,
        event_type="BUY",
        account_id=broker,
        instrument_id=inst,
        trade_date="2025-06-01",
        quantity="30",
        amount="300",
        price="10",
    )
    opening_id = _direct_event(
        conn,
        event_type="OPENING_LOT",
        account_id=demat,
        instrument_id=inst,
        trade_date="2026-03-31",
        quantity="100",
        amount="2000",
        price="20",
        detail=OPEN_UNKNOWN,
        statement_units="100",
    )
    _direct_event(
        conn,
        event_type="SELL",
        account_id=broker,
        instrument_id=inst,
        trade_date="2026-05-01",
        quantity="50",
        amount="1250",
        price="25",
    )
    _price(conn, inst, "2026-06-01", "25")
    return cfg, conn, inst, opening_id
def test_matched_own_transfer_and_merger_dates_are_known(tmp_path: Path) -> None:
    """Issue #129 decision 5: matched moves carry the original date, so no uncertainty is added."""
    b = Book()
    src = b.account("A1", kind="demat")
    dst = b.account("A2", kind="demat")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "30", "300", acc=src, inst=inst, price="10")
    b.event("TRANSFER_OUT", "2025-01-20", "30", "0", acc=src, inst=inst,
            detail={"cost_known": False, "acquired_known": False})
    b.event("TRANSFER_IN", "2025-01-21", "30", "0", acc=dst, inst=inst,
            detail={"cost_known": False, "acquired_known": False})
    b.event("SELL", "2025-06-01", "30", "900", acc=dst, inst=inst, price="30")
    rep = replay_lots(b.ledger())
    assert all(lot.acquired_known for lot in rep.open_lots)
    sell_matches = [m for m in rep.closed_matches if m.sell_event_type == "SELL"]
    assert [(m.units, m.cost_amount, m.acq_date, m.acquired_known) for m in sell_matches] == [
        (D("30"), D("300"), _d("2025-01-10"), True)
    ]
    report = realized_gains(b.ledger(), FY, PAN, replay=rep)
    assert [(r.units, r.gain, r.term) for r in report.rows] == [(D("30"), D("600"), "STCG")]
    assert report.incomplete_rows == []

def test_statement_before_buy_does_not_make_gain_known():
    """Stories 1a and Review B: a statement before the buy only proves units arrived after it."""
    for old_statement in ("2023-12-31", "2024-12-31"):
        b = Book()
        broker = b.account("Z001", kind="broker", institution="Zerodha")
        demat = b.account("D001", kind="demat", institution="CDSL")
        inst = b.instrument()
        b.snapshot(demat, inst, old_statement, "0")
        b.event("BUY", "2025-01-10", "30", "300", acc=broker, inst=inst, price="10")
        b.event(
            "OPENING_LOT",
            "2025-03-31",
            "100",
            "2000",
            acc=demat,
            inst=inst,
            price="20",
            detail=OPEN_UNKNOWN,
            statement_units="100",
        )
        b.event("SELL", "2025-06-02", "50", "1250", acc=broker, inst=inst, price="25")
        rep = replay_lots(b.ledger())
        report = realized_gains(b.ledger(), FY, PAN, replay=rep)
        assert report.rows == [], old_statement
        assert report.totals_complete is False
        assert sum(r.units for r in report.incomplete_rows) == D("50")

def test_story_1b_old_units_after_statement_are_older_than_april_buy():
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.snapshot(demat, inst, "2024-12-31", "0")
    b.event(
        "OPENING_LOT",
        "2025-03-31",
        "100",
        "2000",
        acc=demat,
        inst=inst,
        price="20",
        detail=OPEN_UNKNOWN,
        statement_units="100",
    )
    b.event("BUY", "2025-04-10", "30", "300", acc=broker, inst=inst, price="10")
    b.event("SELL", "2025-06-02", "50", "1250", acc=broker, inst=inst, price="25")
    rep = replay_lots(b.ledger())
    report = realized_gains(b.ledger(), FY, PAN, replay=rep)
    assert report.rows == []
    assert report.totals_complete is False
    assert sum(r.units for r in report.incomplete_rows) == D("50")

def _entered_old_lot_book(*, amount: str, original_date: str) -> Book:
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "30", "300", acc=broker, inst=inst, price="10")
    b.event(
        "OPENING_LOT",
        "2025-03-31",
        "100",
        amount,
        acc=demat,
        inst=inst,
        price="20",
        detail={
            "opening_balance_only": True,
            "demat_opening_balance": True,
            "cost_known": True,
            "acquired_known": True,
            "original_acq_date": original_date,
            "cost_entered_by_user": True,
            "entered_for_units": "70",
        },
        statement_units="100",
    )
    b.event("SELL", "2025-06-02", "50", "1250", acc=broker, inst=inst, price="25")
    return b

@pytest.mark.parametrize(
    ("amount", "gain"),
    [("1400", D("250")), ("700", D("750"))],
)
def test_story_2_entered_older_date_uses_the_old_lot_first(amount: str, gain: Decimal):
    b = _entered_old_lot_book(amount=amount, original_date="2020-01-01")
    rep = replay_lots(b.ledger())
    report = realized_gains(b.ledger(), FY, PAN, replay=rep)
    assert report.incomplete_rows == []
    assert [(r.units, r.gain, r.term, r.actual_cost) for r in report.rows] == [
        (D("50"), gain, "LTCG", D("500") if amount == "700" else D("1000"))
    ]
    assert report.stcg_111a_gain == D("0") and report.ltcg_112a_gain == gain

def test_bonus_example_after_entered_date_takes_old_and_bonus_units():
    """Review A finding 2: old 4 units + 4 bonus units sell first, not the broker's 5 units."""
    b = Book()
    demat = b.account("D001", kind="demat", institution="CDSL")
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    inst = b.instrument()
    b.event(
        "OPENING_LOT",
        "2025-04-01",
        "4",
        "400",
        acc=demat,
        inst=inst,
        price="100",
        detail=OPEN_UNKNOWN,
        statement_units="4",
    )
    b.action(inst, "BONUS", "2025-05-01", "1", "1")
    b.event("BUY", "2025-05-10", "5", "50", acc=broker, inst=inst, price="10")
    b.event("SELL", "2025-06-01", "8", "200", acc=broker, inst=inst, price="25")
    rep = replay_lots(b.ledger())
    report = realized_gains(b.ledger(), FY, PAN, replay=rep)
    assert [(r.units, r.actual_cost, r.gain, r.term) for r in report.rows] == [
        (D("4"), D("0"), D("100"), "STCG")
    ]
    assert sum(r.units for r in report.incomplete_rows) == D("4")
    open_lots = [lot for lot in rep.open_lots if lot.remaining_units > 0]
    # One demat and one broker are main's single queue; its units stay as main has them.
    assert sorted((lot.account_id, lot.remaining_units, lot.remaining_cost) for lot in open_lots) == [
        (demat, D("5"), D("50"))
    ]

def test_story_4_sale_before_statement_is_unknown_until_the_purchase_is_added():
    b = Book()
    acc = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "30", "300", acc=acc, inst=inst, price="10")
    b.event("SELL", "2025-04-07", "10", "250", acc=acc, inst=inst, price="25")
    b.event(
        "OPENING_LOT",
        "2025-04-30",
        "90",
        "1800",
        acc=acc,
        inst=inst,
        price="20",
        detail=OPEN_UNKNOWN,
        statement_units="90",
    )
    rep = replay_lots(b.ledger())
    report = realized_gains(b.ledger(), FY, PAN, replay=rep)
    assert report.rows == []
    assert sum(r.units for r in report.incomplete_rows) == D("10")
    # A date before the sale on the statement's units doesn't say which units were sold: the app
    # asks for the purchase itself.
    assert _statement_story(entered="2020-01-01")[0] == []
    assert _statement_story(entered="2020-01-01")[1] == [(D("10"), UNKNOWN_ORDER_BEFORE_STATEMENT_NOTE)]
    # A date after the sale settles it, and so does the purchase as its own transaction.
    assert _statement_story(entered="2025-04-20") == ([(D("10"), D("150"), "STCG", D("100"))], [])
    assert _statement_story(purchase=True) == ([(D("10"), D("150"), "LTCG", D("100"))], [])

def _statement_story(*, entered: str | None = None, purchase: bool = False):
    """Buy 30, sell 10, then a statement of 90; 70 older units cost ₹700."""
    b = Book()
    acc = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    if purchase:
        b.event("BUY", "2020-01-01", "70", "700", acc=acc, inst=inst, price="10")
    b.event("BUY", "2025-01-10", "30", "300", acc=acc, inst=inst, price="10")
    b.event("SELL", "2025-04-07", "10", "250", acc=acc, inst=inst, price="25")
    b.event(
        "OPENING_LOT",
        "2025-04-30",
        "90",
        "700",
        acc=acc,
        inst=inst,
        price="10",
        detail=_entered_detail(entered, "70") if entered else OPEN_UNKNOWN,
        statement_units="90",
    )
    rep = replay_lots(b.ledger())
    report = realized_gains(b.ledger(), FY, PAN, replay=rep)
    assert sum(lot.remaining_units for lot in rep.open_lots) == D("90")
    return (
        [(r.units, r.gain, r.term, r.actual_cost) for r in report.rows],
        [(r.units, r.note) for r in report.incomplete_rows],
    )

def _entered_detail(day: str, units: str) -> dict:
    return {
        "opening_balance_only": True,
        "demat_opening_balance": True,
        "cost_known": True,
        "acquired_known": True,
        "original_acq_date": day,
        "cost_entered_by_user": True,
        "entered_for_units": units,
    }

def test_note_too_cautious_after_earlier_sale_keeps_last_unit_known():
    b = Book()
    acc = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "5", "50", acc=acc, inst=inst, price="10")
    b.event(
        "OPENING_LOT",
        "2025-03-31",
        "9",
        "360",
        acc=acc,
        inst=inst,
        price="40",
        detail=OPEN_UNKNOWN,
        statement_units="9",
    )
    b.event("SELL", "2025-05-01", "4", "100", acc=acc, inst=inst, price="25")
    b.event("SELL", "2025-06-01", "1", "25", acc=acc, inst=inst, price="25")
    rep = replay_lots(b.ledger())
    report = realized_gains(b.ledger(), FY, PAN, replay=rep)
    assert [(r.units, r.gain, r.term) for r in report.rows] == [(D("1"), D("15"), "STCG")]
    assert sum(r.units for r in report.incomplete_rows) == D("4")

def test_note_unmatched_transfer_credit_does_not_make_buy_sale_unknown():
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "5", "50", acc=broker, inst=inst, price="10")
    b.event(
        "TRANSFER_IN",
        "2025-03-31",
        "4",
        "0",
        acc=demat,
        inst=inst,
        price="0",
        detail={"cost_known": False, "acquired_known": False},
    )
    b.event("SELL", "2025-06-01", "3", "75", acc=broker, inst=inst, price="25")
    rep = replay_lots(b.ledger())
    report = realized_gains(b.ledger(), FY, PAN, replay=rep)
    assert [(r.units, r.gain, r.term) for r in report.rows] == [(D("3"), D("45"), "STCG")]
    assert report.incomplete_rows == []
    assert report.totals_complete is True

@pytest.mark.parametrize("narration", ["Off-Market Transfer", "Market Purchase"])
def test_b_unmatched_credit_after_buy_keeps_the_buy_sale_known(narration: str):
    """Review B note: a credit after a known buy queues after it, so the buy's sale is known."""
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "30", "300", acc=broker, inst=inst, price="10")
    b.event(
        "TRANSFER_IN",
        "2025-03-20",
        "100",
        "0",
        acc=demat,
        inst=inst,
        price="0",
        detail={
            "cost_known": False,
            "acquired_known": False,
            "cdsl_depository_txn": True,
            "narration": narration,
        },
    )
    b.event("SELL", "2025-06-01", "50", "1250", acc=broker, inst=inst, price="25")
    rep = replay_lots(b.ledger())
    report = realized_gains(b.ledger(), FY, PAN, replay=rep)
    assert [(r.units, r.gain, r.term) for r in report.rows] == [(D("30"), D("450"), "STCG")]
    assert sum(r.units for r in report.incomplete_rows) == D("20")
    assert all(UNKNOWN_ORDER_NOTE not in (r.note or "") for r in report.incomplete_rows)

def test_first_recorded_purchase_does_not_prove_complete_history():
    b = Book()
    acc = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "30", "300", acc=acc, inst=inst, price="10")
    b.event(
        "OPENING_LOT",
        "2025-03-31",
        "100",
        "2000",
        acc=acc,
        inst=inst,
        price="20",
        detail=OPEN_UNKNOWN,
        statement_units="100",
    )
    b.event("SELL", "2025-06-02", "50", "1250", acc=acc, inst=inst, price="25")
    rep = replay_lots(b.ledger())
    report = realized_gains(b.ledger(), FY, PAN, replay=rep)
    assert report.rows == []
    assert sum(r.units for r in report.incomplete_rows) == D("50")

def test_partial_uncertain_split_conserves_units_and_paise():
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event(
        "BUY", "2024-01-10", "30", "300.00", acc=broker, inst=inst, price="10", fees="0.30"
    )
    b.event(
        "OPENING_LOT",
        "2025-03-31",
        "40",
        "800",
        acc=demat,
        inst=inst,
        price="20",
        detail=OPEN_UNKNOWN,
        statement_units="40",
    )
    b.event(
        "SELL", "2025-06-01", "25", "626.25", acc=broker, inst=inst, price="25.05", fees="0.25"
    )
    rep = replay_lots(b.ledger())
    sell_matches = [m for m in rep.closed_matches if m.sell_event_type == "SELL"]
    assert sum(m.units for m in sell_matches) == D("25")
    # The 25 units taken from the 30-unit lot cost 25/30 of its 300.00 and 0.30 fees; the
    # 15 known + 10 uncertain split must keep every paise: 250.00, 0.25 fees, 626.25 proceeds.
    assert sum(m.cost_amount for m in sell_matches) == D("250")
    assert sum(m.allocated_acq_fees for m in sell_matches) == D("0.25")
    assert sum(m.sale_amount for m in sell_matches) == D("626.25")
    assert sum(m.allocated_sell_fees for m in sell_matches) == D("0.25")
    known = [m for m in sell_matches if m.acquired_known]
    uncertain = [m for m in sell_matches if not m.acquired_known]
    assert sum(m.units for m in known) == D("15")
    assert sum(m.units for m in uncertain) == D("10")
    assert sum(m.cost_amount for m in known) == D("150")
    assert sum(m.cost_amount for m in uncertain) == D("100")

# --------------------------------------------------------------------------------------
# Review stories 3 and B: realistic imports, account overrides, manual events, MF CAS
# --------------------------------------------------------------------------------------

def _import_model(conn, cfg, model, raw: bytes, name: str, **kwargs):
    from unittest.mock import patch

    with patch(
        "chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf",
        return_value=model,
    ):
        prev = preview_import(conn, raw, name)
        return commit_import(
            conn,
            cfg,
            prev,
            raw,
            pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
            **kwargs,
        )

def _opening_event_id(conn) -> int:
    row = conn.execute(
        """
        SELECT le.id FROM ledger_events le
        WHERE le.event_type = 'OPENING_LOT'
          AND NOT EXISTS (
            SELECT 1 FROM ledger_events r
            WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id
          )
        ORDER BY le.id DESC LIMIT 1
        """
    ).fetchone()
    assert row is not None
    return int(row["id"])

def _tradebook_30_50() -> bytes:
    return (
        "symbol,isin,trade_date,exchange,segment,series,trade_type,auction,quantity,price,"
        "trade_id,order_id,order_execution_time\n"
        f"ISSUE129,{ISIN},2025-01-10,NSE,EQ,EQ,buy,false,30,10.00,T1,1,2025-01-10T10:00:00\n"
        f"ISSUE129,{ISIN},2025-06-02,NSE,EQ,EQ,sell,false,50,25.00,T2,2,2025-06-02T10:00:00\n"
    ).encode()

def _demat_100_model():
    from tests.support.statement_import_helpers import demat_cas_model

    return demat_cas_model(
        "2025-03-31",
        [{"client_id": "12345678", "equities": [(ISIN, "Issue 129 Ltd", 100, 20)]}],
        pan=PAN,
    )

def _assert_unknown_then_850(tmp_path: Path, conn, cfg) -> None:
    from chavanni.core.tax.gains import realized_gains

    ledger = load_ledger(conn)
    report = realized_gains(ledger, "2025-26", PAN)
    assert report.rows == []
    assert report.totals_complete is False
    assert sum(r.units for r in report.incomplete_rows) == D("50")

    opening_id = _opening_event_id(conn)
    with _client(cfg, conn) as client:
        pid = _pid(conn)
        r = client.patch(
            f"/api/events/{opening_id}",
            json={"amount": "560.00", "cost_known": True, "acquired_on": "2020-01-01"},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        g = client.get(f"/api/gains?fy=2025-26&pan_id={pid}").json()
        assert g["incomplete_rows"] == [] and g["totals_complete"] is True
        assert [(Decimal(row["units"]), row["gain"], row["term"]) for row in g["rows"]] == [
            (D("50"), "850.00", "LTCG")
        ]
        assert g["stcg_111a_gain"] == "0.00" and g["ltcg_112a_gain"] == "850.00"

def test_story_3_tradebook_linked_to_cas_account_by_override(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path / "override")
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test Person', 1, '2019-01-01')",
            (PAN,),
        )
    _import_model(conn, cfg, _demat_100_model(), b"%PDF-1.4 issue-129-cas-override", "cas.pdf")
    demat_id = int(
        conn.execute(
            "SELECT id FROM accounts WHERE kind='demat' AND institution='CDSL' AND external_id=?",
            ("1208160012345678",),
        ).fetchone()[0]
    )
    raw = _tradebook_30_50()
    probe = preview_import(conn, raw, "tradebook.csv")
    overrides = {u.account_key: demat_id for u in probe.unconfirmed_accounts}
    prev = preview_import(conn, raw, "tradebook.csv", account_overrides=overrides)
    commit_import(
        conn,
        cfg,
        prev,
        raw,
        account_overrides=overrides,
        pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
    )
    _assert_unknown_then_850(tmp_path, conn, cfg)
    conn.close()

def test_b_older_cas_without_the_share_does_not_make_gain_known(tmp_path: Path) -> None:
    from chavanni.core.tax.gains import realized_gains
    from tests.support.statement_import_helpers import demat_cas_model

    cfg, conn = _setup(tmp_path / "old_cas")
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test Person', 1, '2019-01-01')",
            (PAN,),
        )
    old_cas = demat_cas_model(
        "2024-12-31",
        [{"client_id": "12345678", "equities": []}],
        pan=PAN,
    )
    _import_model(conn, cfg, old_cas, b"%PDF-1.4 issue-129-old-cas", "old-cas.pdf")
    demat_id = int(
        conn.execute(
            "SELECT id FROM accounts WHERE kind='demat' AND institution='CDSL' AND external_id=?",
            ("1208160012345678",),
        ).fetchone()[0]
    )
    raw = _tradebook_30_50()
    probe = preview_import(conn, raw, "tradebook.csv")
    overrides = {u.account_key: demat_id for u in probe.unconfirmed_accounts}
    prev = preview_import(conn, raw, "tradebook.csv", account_overrides=overrides)
    commit_import(
        conn,
        cfg,
        prev,
        raw,
        account_overrides=overrides,
        pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
    )
    _import_model(conn, cfg, _demat_100_model(), b"%PDF-1.4 issue-129-new-cas", "new-cas.pdf")
    report = realized_gains(load_ledger(conn), "2025-26", PAN)
    assert report.rows == []
    assert report.totals_complete is False
    assert sum(r.units for r in report.incomplete_rows) == D("50")
    conn.close()

def test_story_3_manual_trades_on_cas_account(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path / "manual")
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test Person', 1, '2019-01-01')",
            (PAN,),
        )
    _import_model(conn, cfg, _demat_100_model(), b"%PDF-1.4 issue-129-cas-manual", "cas.pdf")
    with _client(cfg, conn) as client:
        for event_type, day, qty, price, amount in (
            ("BUY", "2025-01-10", "30", "10", "300.00"),
            ("SELL", "2025-06-02", "50", "25", "1250.00"),
        ):
            r = client.post(
                "/api/manual-events",
                json={
                    "pan": PAN,
                    "account_institution": "CDSL",
                    "account_external_id": "1208160012345678",
                    "kind": "equity",
                    "isin": ISIN,
                    "name": "Issue 129 Ltd",
                    "event_type": event_type,
                    "trade_date": day,
                    "quantity": qty,
                    "price": price,
                    "amount": amount,
                },
                headers=ORIGIN,
            )
            assert r.status_code == 200, r.text
    _assert_unknown_then_850(tmp_path, conn, cfg)
    conn.close()

def _detailed_folio_model(start: str, end: str, transactions, *, open_units: int, close: int):
    from casparser.enums import CASFileType, FileType
    from casparser.types import (
        CASData,
        Folio,
        InvestorInfo,
        Scheme,
        SchemeValuation,
        StatementPeriod,
        TransactionData,
    )

    running = D(open_units)
    txns = []
    for day, ttype, units, amount, nav in transactions:
        running += D(units)
        txns.append(
            TransactionData(
                date=_d(day),
                description=ttype.name.title(),
                amount=D(amount),
                units=D(units),
                nav=D(nav),
                balance=running,
                type=ttype,
            )
        )
    scheme = Scheme(
        scheme="Parag Parikh Flexi Cap Fund - Direct Plan - Growth",
        rta_code="PP001",
        rta="CAMS",
        isin="INF879O01027",
        amfi="122639",
        open=D(open_units),
        close=D(close),
        close_calculated=D(close),
        valuation=SchemeValuation(
            date=end,
            nav=D("10"),
            cost=D("0"),
            value=D(close) * D("10"),
        ),
        transactions=txns,
    )
    return CASData(
        statement_period=StatementPeriod(**{"from": start, "to": end}),
        investor_info=InvestorInfo(
            name="Test Person",
            email="test@example.com",
            address="Bengaluru",
            mobile="9999999999",
        ),
        cas_type=CASFileType.DETAILED,
        file_type=FileType.CAMS,
        folios=[
            Folio(
                folio="12345678/90",
                amc="PPFAS Mutual Fund",
                name="Test Person",
                PAN=PAN,
                schemes=[scheme],
            )
        ],
    )

def test_b_mf_folio_detailed_summary_detailed_redemption_is_unknown_until_entered(
    tmp_path: Path,
) -> None:
    from casparser.enums import TransactionType

    from chavanni.core.tax.gains import realized_gains
    from tests.support.statement_import_helpers import summary_cas_model

    cfg, conn = _setup(tmp_path / "mf_folio")
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test Person', 1, '2019-01-01')",
            (PAN,),
        )
    detailed1 = _detailed_folio_model(
        "2024-04-01",
        "2025-03-31",
        [("2025-01-10", TransactionType.PURCHASE, 30, 300, 10)],
        open_units=70,
        close=100,
    )
    summary = summary_cas_model(
        "2025-03-31",
        [{"folio": "12345678/90", "schemes": [{"close": 100, "nav": 10}]}],
        pan=PAN,
    )
    detailed2 = _detailed_folio_model(
        "2025-04-01",
        "2025-06-30",
        [("2025-06-01", TransactionType.REDEMPTION, -50, -1250, 25)],
        open_units=100,
        close=50,
    )
    for idx, model in enumerate((detailed1, summary, detailed2)):
        _import_model(
            conn,
            cfg,
            model,
            f"%PDF-1.4 issue-129-mf-{idx}".encode(),
            f"cas{idx}.pdf",
        )
    ledger = load_ledger(conn)
    report = realized_gains(ledger, "2025-26", PAN)
    assert report.rows == []
    assert report.totals_complete is False
    assert sum(r.units for r in report.incomplete_rows) == D("50")

    with _client(cfg, conn) as client:
        pid = _pid(conn)
        r = client.patch(
            f"/api/events/{_opening_event_id(conn)}",
            json={"amount": "560.00", "cost_known": True, "acquired_on": "2020-01-01"},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        g = client.get(f"/api/gains?fy=2025-26&pan_id={pid}").json()
        assert g["incomplete_rows"] == [] and g["totals_complete"] is True
        assert [(Decimal(row["units"]), row["gain"], row["term"]) for row in g["rows"]] == [
            (D("50"), "850.00", "LTCG")
        ]
    conn.close()

# --------------------------------------------------------------------------------------
# Review A/B round 2 (523d6c0): binding fix148b decisions
# --------------------------------------------------------------------------------------

def _run_book(book: Book, fy: str = FY):
    ledger = book.ledger()
    rep = replay_lots(ledger)
    return ledger, rep, realized_gains(ledger, fy, PAN, replay=rep)

def test_second_demat_or_broker_keeps_example_setup_unknown():
    for extra in ("second_demat", "second_broker", "second_broker_after_sale"):
        b = Book()
        broker = b.account("Z001", kind="broker", institution="Zerodha")
        demat = b.account("D001", kind="demat", institution="CDSL")
        inst = b.instrument()
        b.event("BUY", "2025-01-10", "30", "300", acc=broker, inst=inst, price="10")
        b.event(
            "OPENING_LOT",
            "2025-03-31",
            "100",
            "2000",
            acc=demat,
            inst=inst,
            price="20",
            detail=OPEN_UNKNOWN,
            statement_units="100",
        )
        if extra == "second_demat":
            d2 = b.account("D002", kind="demat", institution="CDSL")
            b.event(
                "OPENING_LOT",
                "2025-03-31",
                "10",
                "0",
                acc=d2,
                inst=inst,
                price="0",
                detail=OPEN_UNKNOWN,
                statement_units="10",
            )
        elif extra == "second_broker":
            br2 = b.account("Z002", kind="broker", institution="Groww")
            b.event("BUY", "2025-02-20", "5", "50", acc=br2, inst=inst, price="10")
        else:
            br2 = b.account("Z002", kind="broker", institution="Groww")
            b.event("BUY", "2025-07-01", "1", "10", acc=br2, inst=inst, price="10")
        b.event("SELL", "2025-06-02", "50", "1250", acc=broker, inst=inst, price="25")
        _ledger, rep, report = _run_book(b)
        assert report.rows == [], (extra, report.rows)
        assert report.totals_complete is False
        assert sum(r.units for r in report.incomplete_rows) == D("50"), extra
        assert sum(m.units for m in rep.closed_matches if m.sell_event_type == "SELL") == D("50")

def test_later_purchase_at_a_second_broker_does_not_change_earlier_sale():
    b = Book()
    demat = b.account("D001", kind="demat", institution="CDSL")
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    inst = b.instrument()
    b.event("BUY", "2023-01-10", "30", "300", acc=demat, inst=inst, price="10")
    b.event("BUY", "2024-01-10", "30", "600", acc=broker, inst=inst, price="20")
    b.event("SELL", "2024-06-03", "20", "500", acc=broker, inst=inst, price="25")
    _ledger, _rep, before = _run_book(b, fy="2024-25")
    assert [(r.units, r.gain, r.term) for r in before.rows] == [(D("20"), D("300"), "LTCG")]
    broker2 = b.account("Z002", kind="broker", institution="Groww")
    b.event("BUY", "2026-05-04", "1", "10", acc=broker2, inst=inst, price="10")
    _ledger, _rep, after = _run_book(b, fy="2024-25")
    assert [(r.units, r.gain, r.term) for r in after.rows] == [(D("20"), D("300"), "LTCG")]

def test_entered_date_keeps_units_and_unmatched():
    # 18 bought, 24 sold, statement 6: entering the date must keep 6 held and 6 unmatched.
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "18", "180", acc=broker, inst=inst, price="10")
    b.event("SELL", "2025-04-10", "24", "600", acc=broker, inst=inst, price="25")
    b.event(
        "OPENING_LOT",
        "2025-04-30",
        "6",
        "60",
        acc=demat,
        inst=inst,
        price="10",
        detail={
            "opening_balance_only": True,
            "demat_opening_balance": True,
            "cost_known": True,
            "acquired_known": True,
            "original_acq_date": "2020-01-01",
            "cost_entered_by_user": True,
            "entered_for_units": "6",
        },
        statement_units="6",
    )
    _ledger, rep, report = _run_book(b)
    assert sum(lot.remaining_units for lot in rep.open_lots) == D("6")
    assert sum(u.units for u in rep.unmatched_disposals) == D("6")
    assert report.totals_complete is False
    # At least 12 old units were sold, so 12 of the 18 bought units were too; 6 more are not sure.
    assert [(r.units, r.gain) for r in report.rows] == [(D("12"), D("180"))]
    assert sum(r.units for r in report.incomplete_rows) == D("12")

    # 30 bought, 40 sold, statement 70: 70 units stay, 10 unmatched stay.
    b2 = Book()
    broker2 = b2.account("Z001", kind="broker", institution="Zerodha")
    demat2 = b2.account("D001", kind="demat", institution="CDSL")
    inst2 = b2.instrument()
    b2.event("BUY", "2025-01-10", "30", "300", acc=broker2, inst=inst2, price="10")
    b2.event("SELL", "2025-04-10", "40", "1000", acc=broker2, inst=inst2, price="25")
    b2.event(
        "OPENING_LOT",
        "2025-04-30",
        "70",
        "700",
        acc=demat2,
        inst=inst2,
        price="10",
        detail={
            "opening_balance_only": True,
            "demat_opening_balance": True,
            "cost_known": True,
            "acquired_known": True,
            "original_acq_date": "2020-01-01",
            "cost_entered_by_user": True,
            "entered_for_units": "70",
        },
        statement_units="70",
    )
    _ledger2, rep2, report2 = _run_book(b2)
    assert sum(lot.remaining_units for lot in rep2.open_lots) == D("70")
    assert sum(u.units for u in rep2.unmatched_disposals) == D("10")
    assert report2.totals_complete is False

def test_oversold_late_statement_keeps_units():
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "30", "300", acc=broker, inst=inst, price="10")
    b.event("SELL", "2025-02-03", "50", "1250", acc=broker, inst=inst, price="25")
    b.event(
        "OPENING_LOT",
        "2025-03-31",
        "50",
        "500",
        acc=demat,
        inst=inst,
        price="10",
        detail={
            "opening_balance_only": True,
            "demat_opening_balance": True,
            "cost_known": True,
            "acquired_known": True,
            "original_acq_date": "2020-01-01",
            "cost_entered_by_user": True,
            "entered_for_units": "50",
        },
        statement_units="50",
    )
    _ledger, rep, report = _run_book(b, fy="2024-25")
    assert sum(lot.remaining_units for lot in rep.open_lots) == D("50")
    assert sum(u.units for u in rep.unmatched_disposals) == D("20")
    assert report.totals_complete is False

def _action_between_sale_and_statement(kind: str, ratio: str, *, purchase: bool):
    """Buy 10, sell 5, then a split or bonus and a statement of 40, so 30 units are older."""
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    if purchase:
        b.event("BUY", "2020-01-01", "15", "300", acc=broker, inst=inst, price="20")
    b.event("BUY", "2025-01-10", "10", "100", acc=broker, inst=inst, price="10")
    b.event("SELL", "2025-04-10", "5", "125", acc=broker, inst=inst, price="25")
    b.action(inst, kind, "2025-05-05", ratio, "1")
    b.event(
        "OPENING_LOT",
        "2025-05-31",
        "40",
        "300",
        acc=demat,
        inst=inst,
        price="10",
        detail=_entered_detail("2020-01-01", "30"),
        statement_units="40",
    )
    _ledger, rep, report = _run_book(b)
    assert sum(lot.remaining_units for lot in rep.open_lots) == D("40")
    return report

@pytest.mark.parametrize(("kind", "ratio"), [("SPLIT", "2"), ("BONUS", "1")])
def test_action_between_sale_and_statement_is_unknown_until_the_purchase_is_added(
    kind: str, ratio: str
):
    report = _action_between_sale_and_statement(kind, ratio, purchase=False)
    assert report.rows == []
    assert [(r.units, r.note) for r in report.incomplete_rows] == [
        (D("5"), UNKNOWN_ORDER_BEFORE_STATEMENT_NOTE)
    ]
    report = _action_between_sale_and_statement(kind, ratio, purchase=True)
    assert [(r.units, r.gain, r.term, r.actual_cost) for r in report.rows] == [
        (D("5"), D("25"), "LTCG", D("100"))
    ]
    assert report.incomplete_rows == []

def test_only_the_statement_units_in_sale_day_units_are_unknown_after_a_split():
    """A 1:5 split lies between: 50 unexplained units are 10 of the sale's."""
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2024-01-10", "100", "1000", acc=broker, inst=inst, price="10")
    b.event("SELL", "2025-03-01", "30", "750", acc=broker, inst=inst, price="25")
    b.action(inst, "SPLIT", "2025-05-02", "5", "1")
    b.event(
        "OPENING_LOT",
        "2025-06-30",
        "400",
        "0",
        acc=demat,
        inst=inst,
        detail=OPEN_UNKNOWN,
        statement_units="400",
    )
    _ledger, rep, report = _run_book(b, fy="2024-25")
    assert sum(lot.remaining_units for lot in rep.open_lots) == D("400")
    assert [(r.units, r.gain) for r in report.rows] == [(D("20"), D("300"))]
    assert [r.units for r in report.incomplete_rows] == [D("10")]

def test_own_transfer_keeps_old_order_unknown_then_uses_old_lot():
    b = Book()
    a = b.account("A1", kind="demat", institution="CDSL")
    bacc = b.account("B1", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "30", "300", acc=a, inst=inst, price="10")
    b.event(
        "OPENING_LOT",
        "2025-03-31",
        "50",
        "0",
        acc=a,
        inst=inst,
        price="0",
        detail=OPEN_UNKNOWN,
        statement_units="50",
    )
    b.event("TRANSFER_OUT", "2025-05-05", "30", "0", acc=a, inst=inst, price="0",
            detail={"cost_known": False, "acquired_known": False})
    b.event("TRANSFER_IN", "2025-05-05", "30", "0", acc=bacc, inst=inst, price="0",
            detail={"cost_known": False, "acquired_known": False})
    b.event("SELL", "2025-06-02", "10", "250", acc=bacc, inst=inst, price="25")
    _ledger, rep, report = _run_book(b)
    assert sum(lot.remaining_units for lot in rep.open_lots) == D("40")
    assert report.rows == []
    assert sum(r.units for r in report.incomplete_rows) == D("10")

    b2 = Book()
    a2 = b2.account("A1", kind="demat", institution="CDSL")
    b2acc = b2.account("B1", kind="demat", institution="CDSL")
    inst2 = b2.instrument()
    b2.event("BUY", "2025-01-10", "30", "300", acc=a2, inst=inst2, price="10")
    b2.event(
        "OPENING_LOT",
        "2025-03-31",
        "50",
        "100",
        acc=a2,
        inst=inst2,
        price="5",
        detail={
            "opening_balance_only": True,
            "demat_opening_balance": True,
            "cost_known": True,
            "acquired_known": True,
            "original_acq_date": "2020-01-01",
            "cost_entered_by_user": True,
            "entered_for_units": "20",
        },
        statement_units="50",
    )
    b2.event("TRANSFER_OUT", "2025-05-05", "30", "0", acc=a2, inst=inst2, price="0",
             detail={"cost_known": False, "acquired_known": False})
    b2.event("TRANSFER_IN", "2025-05-05", "30", "0", acc=b2acc, inst=inst2, price="0",
             detail={"cost_known": False, "acquired_known": False})
    b2.event("SELL", "2025-06-02", "10", "250", acc=b2acc, inst=inst2, price="25")
    _ledger2, rep2, report2 = _run_book(b2)
    assert sum(lot.remaining_units for lot in rep2.open_lots) == D("40")
    assert [(r.units, r.gain, r.term, r.actual_cost) for r in report2.rows] == [
        (D("10"), D("200"), "LTCG", D("50"))
    ]
    assert report2.incomplete_rows == []

def test_oversold_units_are_older_unknown_units():
    # Buy 8, sell 10, statement 4: at most 4 known.
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "8", "80", acc=broker, inst=inst, price="10")
    b.event("SELL", "2025-04-10", "10", "250", acc=broker, inst=inst, price="25")
    b.event(
        "OPENING_LOT",
        "2025-04-30",
        "4",
        "0",
        acc=demat,
        inst=inst,
        price="0",
        detail=OPEN_UNKNOWN,
        statement_units="4",
    )
    _ledger, rep, report = _run_book(b)
    known_units = sum(r.units for r in report.rows)
    assert known_units <= D("4")
    assert report.totals_complete is False
    assert sum(u.units for u in rep.unmatched_disposals) >= D("2")

    # Two demats: A buy 14, B buy 8 and sell 19; statements list A 14, B 13.
    b2 = Book()
    a = b2.account("A1", kind="demat", institution="CDSL")
    bacc = b2.account("B1", kind="demat", institution="CDSL")
    inst2 = b2.instrument()
    b2.event("BUY", "2024-01-10", "14", "140", acc=a, inst=inst2, price="10")
    b2.event("BUY", "2024-09-02", "8", "400", acc=bacc, inst=inst2, price="50")
    b2.event("SELL", "2025-05-26", "19", "475", acc=bacc, inst=inst2, price="25")
    for acc, q in ((a, "14"), (bacc, "13")):
        b2.event(
            "OPENING_LOT",
            "2025-06-30",
            q,
            "0",
            acc=acc,
            inst=inst2,
            price="0",
            detail=OPEN_UNKNOWN,
            statement_units=q,
        )
    _ledger2, _rep2, report2 = _run_book(b2)
    assert report2.rows == []
    assert sum(r.units for r in report2.incomplete_rows) == D("19")

def test_twr_stays_flat_after_entering_date():
    from chavanni.core.analytics.returns import twr_and_series

    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    other = b.instrument(name="Other Ltd")
    inst = b.instrument()
    b.event("BUY", "2024-06-03", "100", "1000", acc=broker, inst=other, price="10")
    b.event("BUY", "2025-01-10", "30", "300", acc=broker, inst=inst, price="10")
    b.event(
        "OPENING_LOT",
        "2025-03-31",
        "70",
        "700",
        acc=demat,
        inst=inst,
        price="10",
        detail={
            "opening_balance_only": True,
            "demat_opening_balance": True,
            "cost_known": True,
            "acquired_known": True,
            "original_acq_date": "2024-06-10",
            "cost_entered_by_user": True,
            "entered_for_units": "70",
        },
        statement_units="100",
    )
    for iid in (other, inst):
        for day in ("2024-06-03", "2025-01-10", "2025-03-31", "2026-06-01"):
            b.price(iid, day, "10")
    ledger = b.ledger()
    twr = twr_and_series(ledger, date(2024, 6, 3), date(2026, 6, 1), pan=PAN)
    assert twr.twr_pct == D("0.0")

def test_same_day_transfer_and_fund_merger_keep_old_order():
    # Same-day transfer: A has 10 known @68 and 14 undated; move 2 to B; B sells 1 @86.
    b = Book()
    a = b.account("A1", kind="demat", institution="CDSL")
    bacc = b.account("B1", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2024-03-25", "10", "680", acc=a, inst=inst, price="68")
    b.event(
        "OPENING_LOT",
        "2025-03-31",
        "24",
        "0",
        acc=a,
        inst=inst,
        price="0",
        detail=OPEN_UNKNOWN,
        statement_units="24",
    )
    b.event("TRANSFER_OUT", "2025-05-05", "2", "0", acc=a, inst=inst, price="0",
            detail={"cost_known": False, "acquired_known": False})
    b.event("TRANSFER_IN", "2025-05-05", "2", "0", acc=bacc, inst=inst, price="0",
            detail={"cost_known": False, "acquired_known": False})
    b.event("SELL", "2025-06-02", "1", "86", acc=bacc, inst=inst, price="86")
    _ledger, rep, report = _run_book(b)
    assert report.rows == []
    assert sum(r.units for r in report.incomplete_rows) == D("1")

    b2 = Book()
    a2 = b2.account("A1", kind="demat", institution="CDSL")
    b2acc = b2.account("B1", kind="demat", institution="CDSL")
    inst2 = b2.instrument()
    b2.event("BUY", "2024-03-25", "10", "680", acc=a2, inst=inst2, price="68")
    b2.event(
        "OPENING_LOT",
        "2025-03-31",
        "24",
        "140",
        acc=a2,
        inst=inst2,
        price="10",
        detail={
            "opening_balance_only": True,
            "demat_opening_balance": True,
            "cost_known": True,
            "acquired_known": True,
            "original_acq_date": "2020-01-01",
            "cost_entered_by_user": True,
            "entered_for_units": "14",
        },
        statement_units="24",
    )
    b2.event("TRANSFER_OUT", "2025-05-05", "2", "0", acc=a2, inst=inst2, price="0",
             detail={"cost_known": False, "acquired_known": False})
    b2.event("TRANSFER_IN", "2025-05-05", "2", "0", acc=b2acc, inst=inst2, price="0",
             detail={"cost_known": False, "acquired_known": False})
    b2.event("SELL", "2025-06-02", "1", "86", acc=b2acc, inst=inst2, price="86")
    _ledger2, _rep2, report2 = _run_book(b2)
    assert [(r.units, r.gain, r.term, r.actual_cost) for r in report2.rows] == [
        (D("1"), D("76"), "LTCG", D("10"))
    ]
    assert report2.incomplete_rows == []

    # Fund merger: old fund 10 known + 10 undated, merger into new fund, redeem 5.
    bm = Book()
    folio = bm.account("F1", kind="mf_folio", institution="CAMS")
    old = bm.instrument(kind="mutual_fund", name="Old Fund")
    new = bm.instrument(kind="mutual_fund", name="New Fund")
    bm.event("BUY", "2025-01-10", "10", "500", acc=folio, inst=old, price="50")
    bm.event(
        "OPENING_LOT",
        "2025-03-31",
        "20",
        "0",
        acc=folio,
        inst=old,
        price="0",
        detail=OPEN_UNKNOWN,
        statement_units="20",
    )
    bm.event("TRANSFER_OUT", "2025-06-15", "20", "0", acc=folio, inst=old, price="0",
             detail={"merger": True})
    bm.event("SWITCH_IN_MERGER", "2025-06-15", "20", "0", acc=folio, inst=new, price="0",
             detail={"cost_known": False, "acquired_known": False})
    bm.event("REDEMPTION", "2025-07-01", "5", "1250", acc=folio, inst=new, price="250")
    _ledger_m, _rep_m, report_m = _run_book(bm)
    assert report_m.rows == []
    assert sum(r.units for r in report_m.incomplete_rows) == D("5")

# --------------------------------------------------------------------------------------
# Findings of the reviews of 8801948: the units held are always those of the replay alone
# --------------------------------------------------------------------------------------

def _opening(b: Book, acc: int, inst: int, day: str, units: str, entered: tuple | None = None):
    """A statement row; `entered` is (purchase date, cost, units the cost is for)."""
    b.event(
        "OPENING_LOT",
        day,
        units,
        entered[1] if entered else "0",
        acc=acc,
        inst=inst,
        detail=_entered_detail(entered[0], entered[2]) if entered else OPEN_UNKNOWN,
        statement_units=units,
    )

def _held(rep) -> Decimal:
    return sum((lot.remaining_units for lot in rep.open_lots), D("0"))

def test_complete_history_with_a_later_bonus_and_statement_keeps_its_gain():
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2023-01-06", "100", "10000", acc=broker, inst=inst, price="100")
    b.event("SELL", "2024-06-03", "40", "20000", acc=broker, inst=inst, price="500")
    b.action(inst, "BONUS", "2024-10-28", "1", "1")
    b.event("SELL", "2025-06-02", "20", "8000", acc=broker, inst=inst, price="400")
    _opening(b, demat, inst, "2026-03-31", "100")
    _ledger, rep, report = _run_book(b, fy="2024-25")
    assert _held(rep) == D("100")
    assert [(r.units, r.gain, r.term) for r in report.rows] == [(D("40"), D("16000"), "LTCG")]
    assert report.totals_complete is True

@pytest.mark.parametrize("entered", [None, ("2022-06-01", "3200", "32")])
def test_entering_a_date_keeps_the_units_of_two_demats(entered: tuple | None):
    b = Book()
    first = b.account("D001", kind="demat", institution="CDSL")
    second = b.account("D002", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2022-01-06", "24", "2400", acc=second, inst=inst, price="100")
    b.event("SELL", "2023-02-15", "8", "1600", acc=first, inst=inst, price="200")
    _opening(b, first, inst, "2023-03-31", "32", entered)
    _ledger, rep, _report = _run_book(b)
    assert _held(rep) == D("48")
    if entered:
        assert sum(lot.remaining_cost for lot in rep.open_lots) == D("4800")

def test_two_dated_statements_of_one_demat_keep_their_own_units():
    b = Book()
    acc = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    _opening(b, acc, inst, "2022-03-31", "10", ("2017-01-01", "50", "10"))
    b.event("SELL", "2022-06-01", "5", "100", acc=acc, inst=inst, price="20")
    _opening(b, acc, inst, "2023-03-31", "40", ("2018-01-01", "350", "35"))
    b.event("SELL", "2025-06-01", "40", "800", acc=acc, inst=inst, price="20")
    _ledger, rep, report = _run_book(b, fy="2022-23")
    # The 35 units were not in the account on 31 March 2022, so they can't be the ones sold.
    assert [(r.units, r.gain) for r in report.rows] == [(D("5"), D("75"))]
    assert report.incomplete_rows == []
    _ledger, rep, report = _run_book(b)
    assert sorted(r.gain for r in report.rows) == [D("75"), D("350")]
    assert report.incomplete_rows == [] and _held(rep) == D("0")

def test_uneven_split_leaves_no_tiny_unknown_units():
    b = Book()
    acc = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2021-01-11", "4", "4000", acc=acc, inst=inst, price="1000")
    b.event("SELL", "2021-02-10", "4", "4400", acc=acc, inst=inst, price="1100")
    b.action(inst, "SPLIT", "2022-01-10", "3", "1")
    _opening(b, acc, inst, "2023-03-31", "4", ("2021-01-20", "3000", "4"))
    _ledger, rep, _report = _run_book(b)
    assert [(lot.remaining_units, lot.remaining_cost) for lot in rep.open_lots] == [
        (D("4"), D("3000"))
    ]

    b = Book()
    acc = b.account("D001", kind="demat", institution="CDSL")
    own = b.account("D002", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2021-01-11", "10", "1000", acc=acc, inst=inst, price="100")
    b.event("BUY", "2021-03-11", "15", "1500", acc=acc, inst=inst, price="100")
    for name, to in (("TRANSFER_OUT", acc), ("TRANSFER_IN", own)):
        b.event(name, "2021-06-01", "21", "0", acc=to, inst=inst,
                detail={"cost_known": False, "acquired_known": False})
    b.action(inst, "SPLIT", "2022-01-10", "1", "3")
    b.event("SELL", "2025-06-02", "3", "1200", acc=own, inst=inst, price="400")
    b.event("SELL", "2025-07-02", "1", "400", acc=own, inst=inst, price="400")
    _ledger, _rep, report = _run_book(b)
    assert report.totals_complete is True and report.incomplete_rows == []

@pytest.mark.parametrize("entered", [None, ("2020-01-01", "1000", "100")])
def test_transfer_out_of_the_demat_after_a_broker_sale_finds_its_units(entered: tuple | None):
    b = Book()
    demat = b.account("D001", kind="demat", institution="CDSL")
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    inst = b.instrument()
    _opening(b, demat, inst, "2025-03-31", "100", entered)
    b.event("BUY", "2025-04-10", "50", "1000", acc=broker, inst=inst, price="20")
    b.event("SELL", "2025-06-02", "50", "1500", acc=broker, inst=inst, price="30")
    b.event("TRANSFER_OUT", "2025-08-04", "80", "0", acc=demat, inst=inst,
            detail={"cost_known": False, "acquired_known": False})
    _ledger, rep, report = _run_book(b)
    assert _held(rep) == D("20") and rep.unmatched_disposals == []
    if entered:
        # One demat and its broker sell the oldest units first, wherever the replay keeps them.
        assert [(r.units, r.gain, r.term) for r in report.rows if r.units] == [
            (D("50"), D("1000"), "LTCG")
        ]
    else:
        assert report.rows == []

def test_statement_of_a_second_demat_keeps_the_brokers_own_purchase():
    b = Book()
    old = b.account("D002", kind="demat", institution="CDSL")
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    own = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    _opening(b, old, inst, "2024-01-31", "18", ("2020-05-04", "666", "18"))
    b.event("BUY", "2024-02-22", "18", "1170", acc=broker, inst=inst, price="65")
    b.event("BUY", "2024-04-18", "20", "1300", acc=broker, inst=inst, price="65")
    b.event("SELL", "2024-06-17", "17", "612", acc=broker, inst=inst, price="36")
    _opening(b, own, inst, "2024-08-06", "27")
    _ledger, rep, report = _run_book(b, fy="2024-25")
    assert _held(rep) == D("45")
    assert all(r.term == "STCG" for r in report.rows)  # never the other demat's 2020 units
    assert sum(r.units for r in report.incomplete_rows) == D("6")

@pytest.mark.parametrize("entered", [None, ("2021-02-10", "136", "4")])
def test_returns_stay_available_after_a_move_between_own_demats(entered: tuple | None):
    from chavanni.core.analytics.returns import twr_and_series

    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    first = b.account("D001", kind="demat", institution="CDSL")
    second = b.account("D002", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2024-04-22", "15", "810", acc=broker, inst=inst, price="54")
    for name, to in (("TRANSFER_OUT", first), ("TRANSFER_IN", second)):
        b.event(name, "2024-05-27", "14", "0", acc=to, inst=inst,
                detail={"cost_known": False, "acquired_known": False, "cdsl_depository_txn": True})
    _opening(b, first, inst, "2024-06-28", "5", entered)
    _opening(b, second, inst, "2024-06-28", "14")
    for day, price in (("2024-04-22", "54"), ("2024-05-27", "56"), ("2024-06-28", "60"),
                       ("2026-06-01", "90")):
        b.price(inst, day, price)
    twr = twr_and_series(b.ledger(), date(2024, 4, 22), date(2026, 6, 1), pan=PAN)
    assert twr.twr_pct is not None
    assert _held(replay_lots(b.ledger())) == D("19")

def test_a_date_older_than_an_earlier_sale_doesnt_make_later_sales_known():
    """Review of 5692e3c, finding 1: the sale in February took the 90 old units already."""

    def story(*, entered: bool = False, purchase: bool = False):
        b = Book()
        acc = b.account("D001", kind="demat", institution="CDSL")
        inst = b.instrument()
        if purchase:
            b.event("BUY", "2020-01-01", "90", "450", acc=acc, inst=inst, price="5")
        b.event("BUY", "2025-01-10", "100", "1000", acc=acc, inst=inst, price="10")
        b.event("SELL", "2025-02-10", "90", "2250", acc=acc, inst=inst, price="25")
        _opening(b, acc, inst, "2025-03-31", "100", ("2020-01-01", "450", "90") if entered else None)
        b.event("SELL", "2025-06-02", "50", "1250", acc=acc, inst=inst, price="25")
        _ledger, rep, report = _run_book(b)
        assert _held(rep) == D("50")
        return report

    for entered in (False, True):
        report = story(entered=entered)
        assert report.rows == [] and report.totals_complete is False
        assert sum(r.units for r in report.incomplete_rows) == D("50")
    assert {r.note for r in report.incomplete_rows} == {UNKNOWN_ORDER_BEFORE_STATEMENT_NOTE}
    report = story(purchase=True)
    assert [(r.units, r.gain, r.term) for r in report.rows] == [(D("50"), D("750"), "STCG")]
    assert report.totals_complete is True

def test_only_the_units_an_earlier_sale_took_stay_unknown_after_entering_a_date():
    b = Book()
    acc = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "36", "360", acc=acc, inst=inst, price="10")
    b.event("SELL", "2025-02-10", "4", "100", acc=acc, inst=inst, price="25")
    _opening(b, acc, inst, "2025-03-31", "72", ("2020-01-01", "200", "40"))
    b.event("SELL", "2025-06-02", "69", "1725", acc=acc, inst=inst, price="25")
    _ledger, rep, report = _run_book(b)
    assert _held(rep) == D("3")
    # The sale in February took 4 old units, so 36 were left. The sale in June took those and 33 of
    # January. The app can't tell 4 of the 72 units apart, so it is sure of 29.
    assert sorted((r.units, r.gain, r.term) for r in report.rows) == [
        (D("29"), D("435"), "STCG"),
        (D("36"), D("720"), "LTCG"),
    ]
    assert sum(r.units for r in report.incomplete_rows) == D("4")

def test_two_own_moves_before_the_statement_each_keep_their_own_doubt():
    """Review of 5692e3c, finding 2: only the first move could have taken the old units."""
    b = Book()
    first = b.account("D001", kind="demat", institution="CDSL")
    second = b.account("D002", kind="demat", institution="CDSL")
    inst = b.instrument()

    def move(day: str, units: str) -> None:
        for name, to in (("TRANSFER_OUT", first), ("TRANSFER_IN", second)):
            b.event(name, day, units, "0", acc=to, inst=inst,
                    detail={"cost_known": False, "acquired_known": False})

    b.event("BUY", "2025-01-10", "10", "100", acc=first, inst=inst, price="10")
    move("2025-01-20", "6")
    b.event("BUY", "2025-02-03", "34", "680", acc=first, inst=inst, price="20")
    b.event("SELL", "2025-02-10", "21", "525", acc=first, inst=inst, price="25")
    move("2025-02-20", "14")
    _opening(b, first, inst, "2025-03-31", "8")
    b.event("SELL", "2025-06-02", "20", "500", acc=second, inst=inst, price="25")
    _ledger, _rep, report = _run_book(b)
    january = sum((r.units for r in report.rows if r.actual_cost == r.units * 10), D("0"))
    assert january <= D("1")

# --------------------------------------------------------------------------------------
# Findings of review F of 5692e3c
# --------------------------------------------------------------------------------------

@pytest.mark.parametrize("day", ["2025-06-29", "2025-06-30", "2025-07-01"])
def test_fund_redemption_around_the_statement_day_is_unknown(day: str):
    """A folio's balance is the end of its day, so a redemption on that day came before it."""
    b = Book()
    folio = b.account("12345678", kind="mf_folio", institution="Test MF")
    inst = b.instrument(kind="mutual_fund")
    b.event("BUY", "2025-04-10", "30", "300", acc=folio, inst=inst, price="10")
    b.event("OPENING_LOT", "2025-06-30", "100", "0", acc=folio, inst=inst,
            detail={"opening_balance_only": True, "cost_known": False, "acquired_known": False},
            statement_units="100")
    b.event("REDEMPTION", day, "20", "500", acc=folio, inst=inst, price="25")
    _ledger, _rep, report = _run_book(b)
    assert report.rows == []
    assert sum(r.units for r in report.incomplete_rows) == D("20")

@pytest.mark.parametrize("entered", [False, True])
def test_unsettled_sale_before_a_statement_is_settled_by_the_entered_date(entered: bool):
    """Sold on Friday 30 May; the demat's statement of 31 May still lists the units."""
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    demat = b.account("D001", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "60", "600", acc=broker, inst=inst, price="10")
    b.event("SELL", "2025-05-30", "50", "1250", acc=broker, inst=inst, price="25")
    _opening(b, demat, inst, "2025-05-31", "100", ("2020-01-01", "400", "40") if entered else None)
    _ledger, rep, report = _run_book(b)
    assert _held(rep) == D("50")
    if entered:
        assert sorted((r.units, r.gain, r.term) for r in report.rows) == [
            (D("10"), D("150"), "STCG"),
            (D("40"), D("600"), "LTCG"),
        ]
        assert report.totals_complete is True
    else:
        assert sum(r.units for r in report.rows) == D("10")
        assert [r.units for r in report.incomplete_rows] == [D("40")]

def test_unknown_units_that_moved_point_at_the_statement_row():
    b = Book()
    first = b.account("D001", kind="demat", institution="CDSL")
    second = b.account("D002", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "30", "300", acc=first, inst=inst, price="10")
    _opening(b, first, inst, "2025-03-31", "100")
    statement = b.events[-1].id
    for name, to in (("TRANSFER_OUT", first), ("TRANSFER_IN", second)):
        b.event(name, "2025-04-10", "50", "0", acc=to, inst=inst,
                detail={"cost_known": False, "acquired_known": False})
    b.event("SELL", "2025-06-02", "50", "1250", acc=second, inst=inst, price="25")
    _ledger, _rep, report = _run_book(b)
    assert sum(r.units for r in report.incomplete_rows) == D("50")
    assert {r.order_source_event_id for r in report.incomplete_rows} == {statement}

def test_bonus_note_names_the_amount_of_the_part_that_was_sold():
    b = Book()
    demat = b.account("D001", kind="demat", institution="CDSL")
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    inst = b.instrument()
    b.event("BUY", "2025-05-01", "100", "2000", acc=demat, inst=inst, price="20")
    b.action(inst, "BONUS", "2025-06-02", "1", "1", allotment="2025-06-05")
    b.event("SELL", "2025-06-20", "100", "1000", acc=demat, inst=inst, price="10")
    b.event("BUY", "2025-07-01", "50", "500", acc=broker, inst=inst, price="10")
    b.event("SELL", "2025-08-01", "40", "800", acc=broker, inst=inst, price="20")
    _ledger, rep, _report = _run_book(b)
    sold = [m for m in rep.closed_matches if m.sell_date == _d("2025-08-01")]
    assert [(m.units, m.cost_amount) for m in sold] == [(D("40"), D("400"))]
    note = sold[0].bonus_stripping_note
    assert note.count("cost includes") == 1 and "400.00" in note

# --------------------------------------------------------------------------------------
# Finding of the fix check of 7dfa6bc
# --------------------------------------------------------------------------------------

def _move(b: Book, inst: int, day: str, units: str, out: int, into: int) -> None:
    for name, acc in (("TRANSFER_OUT", out), ("TRANSFER_IN", into)):
        b.event(name, day, units, "0", acc=acc, inst=inst,
                detail={"cost_known": False, "acquired_known": False})

@pytest.mark.parametrize("entered", [None, ("2020-01-01", "50", "10")])
def test_units_that_moved_away_and_back_are_in_doubt_once_per_queue(entered):
    """With the 10 units bought in 2020 the sale takes 10 of 2025 and those 10, none of 2023."""
    b = Book()
    first = b.account("D001", kind="demat", institution="CDSL")
    second = b.account("D002", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2023-01-10", "30", "300", acc=first, inst=inst, price="10")
    b.event("BUY", "2025-01-10", "10", "200", acc=first, inst=inst, price="20")
    _move(b, inst, "2025-02-03", "40", first, second)
    _move(b, inst, "2025-03-03", "20", second, first)
    b.event("SELL", "2025-05-05", "20", "500", acc=first, inst=inst, price="25")
    _opening(b, first, inst, "2025-05-31", "10", entered)
    _ledger, rep, report = _run_book(b)
    assert _held(rep) == D("30")
    assert report.rows == []
    assert sum(r.units for r in report.incomplete_rows) == D("20")

# --------------------------------------------------------------------------------------
# Together with mergers and demergers (issue #26)
# --------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["MERGER", "DEMERGER"])
@pytest.mark.parametrize("undated", [False, True])
def test_undated_units_stay_in_doubt_after_a_merger_or_demerger(kind: str, undated: bool):
    b = Book()
    demat = b.account("D001", kind="demat", institution="CDSL")
    old, new = b.instrument(), b.instrument(name="New Company")
    b.event("BUY", "2025-01-10", "30", "300", acc=demat, inst=old, price="10")
    if undated:
        _opening(b, demat, old, "2025-03-31", "100")
    else:
        b.event("BUY", "2025-03-31", "70", "700", acc=demat, inst=old, price="10")
    b.action(old, kind, "2025-04-15", "1", "1")
    detail = {"new_cost_pct": "40"} if kind == "DEMERGER" else {}
    b.actions[old] = [replace(b.actions[old][0], new_instrument_id=new, detail=detail)]
    b.event("SELL", "2025-06-02", "50", "1250", acc=demat, inst=new, price="25")
    _ledger, rep, report = _run_book(b)
    assert sum(lot.remaining_units for lot in rep.open_lots if lot.instrument_id == new) == D("50")
    known = sum(r.units for r in report.rows)
    unknown = sum(r.units for r in report.incomplete_rows)
    assert (known, unknown) == ((D("0"), D("50")) if undated else (D("50"), D("0")))
