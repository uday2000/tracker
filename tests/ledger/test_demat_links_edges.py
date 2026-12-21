"""Review fixes for issue #154: known queues, unknown marks, proof copies, one replay, held lots."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.analytics.returns import twr_and_series
from chavanni.core.db.connect import connect_rw
from chavanni.core.ledger.account_links import (
    account_links,
    account_role,
    link_replay_plan,
)
from chavanni.core.ledger.engine import (
    _sale_signatures,
    compute_holdings,
    load_ledger,
    replay_checkpoints,
    replay_lots,
)
from chavanni.core.ledger.models import ClosedLotMatch
from chavanni.core.ledger.quality import DEMAT_LINK_UNVERIFIED, holding_quality, lot_quality

from chavanni.core.tax.class_override import with_override
from chavanni.core.tax.gains import realized_gains, tax_harvesting
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name
from tests.ledger.test_unknown_date_order import PAN, Book
from tests.support.corporate_action_world import PAN_A, PAN_B, World

D = Decimal
FY = "2025-26"

def _report(ledger, fy=FY):
    rep = replay_lots(ledger)
    return rep, realized_gains(ledger, fy, PAN, replay=rep)

def _rows(ledger, fy=FY):
    return _report(ledger, fy)[1].rows

@pytest.mark.parametrize("old_first", [True, False])
def test_known_link_sale_uses_own_demat_queue_not_another_demat(old_first: bool):
    b = Book()
    if old_first:
        old = b.account("1208160022222222", kind="demat", institution="CDSL")
        new = b.account("1208160011111111", kind="demat", institution="CDSL")
    else:
        new = b.account("1208160011111111", kind="demat", institution="CDSL")
        old = b.account("1208160022222222", kind="demat", institution="CDSL")
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    inst = b.instrument()
    b.event("BUY", "2020-01-01", "70", "700", acc=old, inst=inst, price="10")
    b.event("BUY", "2025-01-05", "10", "180", acc=new, inst=inst, price="18")
    b.event("BUY", "2025-01-10", "30", "300", acc=broker, inst=inst, price="10")
    b.event("SELL", "2025-06-02", "50", "1250", acc=broker, inst=inst, price="25")
    ledger = b.ledger()
    ledger.account_links = {broker: old}
    rep, report = _report(ledger)
    assert [(r.units, r.gain, r.term) for r in report.rows] == [(D("50"), D("750"), "LTCG")]
    assert all(r.rule_note is None for r in report.rows)
    # Units really left the linked demat, not the other demat.
    units = {lot.account_id: lot.remaining_units for lot in rep.open_lots}
    assert units[old] == D("20")
    assert units[new] == D("10")
    assert units[broker] == D("30")

def test_unknown_link_marks_sale_when_another_broker_holds_shares_but_never_sold():
    b = Book()
    d1 = b.account("D001", kind="demat", institution="CDSL")
    b.account("D002", kind="demat", institution="CDSL")
    groww = b.account("G001", kind="broker", institution="Groww")
    zerodha = b.account("Z001", kind="broker", institution="Zerodha")
    inst = b.instrument()
    b.event("BUY", "2020-01-01", "10", "100", acc=groww, inst=inst, price="10")
    b.event("BUY", "2025-01-10", "10", "200", acc=zerodha, inst=inst, price="20")
    b.event("SELL", "2025-06-02", "10", "250", acc=zerodha, inst=inst, price="25")
    ledger = b.ledger()
    rep, report = _report(ledger)
    assert report.rows and all(
        r.units == D("10") and r.gain == D("50") and r.term == "STCG" for r in report.rows
    )
    assert all("another demat" in (r.rule_note or "") for r in report.rows)
    assert all(r.rule_evidence == "unverified" for r in report.rows)
    # Linked to the same demat, the old Groww lot is used first: long-term gain 150.
    ledger.account_links = {groww: d1, zerodha: d1}
    _rep2, report2 = _report(ledger)
    assert [(r.units, r.gain, r.term) for r in report2.rows] == [(D("10"), D("150"), "LTCG")]
    assert all(r.rule_note is None for r in report2.rows)

def test_unknown_link_above_eight_combinations_marks_demat_sale_too():
    b = Book()
    demats = [b.account(f"D{idx}", kind="demat", institution="CDSL") for idx in range(3)]
    brokers = [b.account(f"Z{idx}", kind="broker", institution="Zerodha") for idx in range(4)]
    inst = b.instrument()
    b.event("BUY", "2020-01-01", "10", "100", acc=brokers[0], inst=inst, price="10")
    b.event("BUY", "2025-01-10", "20", "400", acc=demats[0], inst=inst, price="20")
    for idx, broker in enumerate(brokers[1:], start=1):
        b.event("BUY", f"2025-01-{10 + idx}", "5", "50", acc=broker, inst=inst, price="10")
    b.event("SELL", "2025-06-02", "10", "250", acc=demats[0], inst=inst, price="25")
    _rep, report = _report(b.ledger())
    assert report.rows and all("another demat" in (r.rule_note or "") for r in report.rows)
    assert all(r.rule_evidence == "unverified" for r in report.rows)

def test_unknown_link_combinations_are_per_share_and_four_unrelated_brokers_ask_nothing():
    b = Book()
    d1 = b.account("D001", kind="demat", institution="CDSL")
    d2 = b.account("D002", kind="demat", institution="CDSL")
    brokers = [b.account(f"Z{idx}", kind="broker", institution="Zerodha") for idx in range(4)]
    x = b.instrument(name="X Ltd")
    b.event("BUY", "2020-01-01", "10", "100", acc=d1, inst=x, price="10")
    b.event("BUY", "2020-01-01", "10", "100", acc=d2, inst=x, price="10")
    b.event("SELL", "2025-06-02", "10", "250", acc=d1, inst=x, price="25")
    for idx, broker in enumerate(brokers):
        other = b.instrument(name=f"Other {idx} Ltd")
        b.event("BUY", "2020-01-01", "5", "50", acc=broker, inst=other, price="10")
        b.event("SELL", "2025-06-02", "5", "100", acc=broker, inst=other, price="20")
    _rep, report = _report(b.ledger())
    assert report.rows and all(r.rule_note is None for r in report.rows)
    assert all(r.rule_evidence == "verified" for r in report.rows)
    assert link_replay_plan(b.ledger(), b.as_of) is None

def test_only_one_demat_and_one_broker_skips_the_link_plan():
    b = Book()
    b.account("D001", kind="demat", institution="CDSL")
    b.account("Z001", kind="broker", institution="Zerodha")
    inst = b.instrument()
    b.event("BUY", "2020-01-01", "10", "100", acc=2, inst=inst, price="10")
    b.event("SELL", "2025-06-02", "10", "250", acc=2, inst=inst, price="25")
    assert link_replay_plan(b.ledger(), b.as_of) is None

    # One demat with two or more brokers leaves the unknown brokers with a question.
    b2 = Book()
    demat = b2.account("D001", kind="demat", institution="CDSL")
    brokers = [b2.account(f"Z{idx}", kind="broker", institution="Zerodha") for idx in range(2)]
    inst2 = b2.instrument()
    b2.event("BUY", "2020-01-01", "10", "100", acc=demat, inst=inst2, price="10")
    b2.event("BUY", "2025-01-10", "10", "300", acc=brokers[0], inst=inst2, price="30")
    b2.event("SELL", "2025-06-02", "10", "500", acc=brokers[0], inst=inst2, price="50")
    plan = link_replay_plan(b2.ledger(), b2.as_of)
    assert plan is not None and plan.groups
    group = plan.groups[0]
    assert group.brokers == (brokers[0],)
    assert {c[brokers[0]] for c in group.combos} == {demat, None}

def test_unknown_link_holdings_and_returns_use_one_replay_rule_with_checkpoints():
    b = Book()
    a = b.account("D001", kind="demat", institution="CDSL")
    # A second (empty) demat makes the broker's link unknown.
    b.account("D002", kind="demat", institution="CDSL")
    z = b.account("Z001", kind="broker", institution="Zerodha")
    inst = b.instrument()
    b.event("BUY", "2020-01-01", "10", "100", acc=a, inst=inst, price="10")
    b.event("BUY", "2025-01-10", "20", "400", acc=z, inst=inst, price="20")
    b.event("SELL", "2025-06-02", "10", "250", acc=z, inst=inst, price="25")
    ledger = b.ledger()
    end = date(2025, 7, 1)
    rep = replay_lots(ledger, as_of=end)
    holdings = compute_holdings(ledger, rep, pan=PAN)
    h = holdings[0]
    assert h.cost_basis == D("400")
    series = twr_and_series(ledger, date(2020, 1, 1), end, pan=PAN)
    assert series.points[-1].invested == h.cost_basis
    # Checkpoints give exactly the same state at the end and at a mid date.
    cps = replay_checkpoints(ledger, [end])
    units_by = {}
    cost_by = {}
    for lot in rep.open_lots:
        key = (lot.account_id, lot.instrument_id)
        units_by[key] = units_by.get(key, D(0)) + lot.remaining_units
        cost_by[key] = cost_by.get(key, D(0)) + lot.paid_cost_with_fees
    for key, series_cp in cps.items():
        cp = series_cp[0]
        assert cp[0] == units_by.get(key, D(0))
        assert cp[1] == cost_by.get(key, D(0))
    mid = date(2025, 2, 1)
    rep_mid = replay_lots(ledger, as_of=mid)
    cps_mid = replay_checkpoints(ledger, [mid])
    h_mid = compute_holdings(ledger, rep_mid, pan=PAN)[0]
    invested_mid = twr_and_series(ledger, date(2020, 1, 1), mid, pan=PAN).points[-1].invested
    assert invested_mid == h_mid.cost_basis
    # The mid checkpoint agrees with replay_lots at mid too.
    units_mid = {}
    for lot in rep_mid.open_lots:
        key = (lot.account_id, lot.instrument_id)
        units_mid[key] = units_mid.get(key, D(0)) + lot.remaining_units
    for key, series_cp in cps_mid.items():
        assert series_cp[0][0] == units_mid.get(key, D(0))

def test_held_lot_cost_unknown_link_is_marked_with_same_reason():
    b = Book()
    a = b.account("D001", kind="demat", institution="CDSL")
    c = b.account("D002", kind="demat", institution="CDSL")
    z = b.account("Z001", kind="broker", institution="Zerodha")
    inst = b.instrument()
    b.event("BUY", "2020-01-01", "10", "100", acc=a, inst=inst, price="10")
    b.event("BUY", "2020-01-01", "10", "200", acc=c, inst=inst, price="20")
    b.event("BUY", "2025-01-10", "10", "300", acc=z, inst=inst, price="30")
    b.event("SELL", "2025-06-02", "10", "500", acc=z, inst=inst, price="50")
    b.price(inst, "2026-01-01", "50")
    ledger = b.ledger()
    rep = replay_lots(ledger)
    h = compute_holdings(ledger, rep, pan=PAN)[0]
    # Baseline source order sells Z's own lot, leaving A 100 + C 200 = 300; linked to A leaves 500,
    # linked to C leaves 400, so the held cost differs.
    q = holding_quality(ledger, h, replay=rep, pan=PAN)
    codes = {r.code for r in q.reasons}
    assert DEMAT_LINK_UNVERIFIED in codes
    reason = next(r for r in q.reasons if r.code == DEMAT_LINK_UNVERIFIED)
    assert "another demat" in (reason.detail or "") and "Zerodha" in (reason.detail or "")
    assert reason.link_path and f"account={z}" in reason.link_path
    for lot in rep.open_lots:
        lq = lot_quality(ledger, lot, price=None)
        assert DEMAT_LINK_UNVERIFIED in {r.code for r in lq.reasons}
        assert lot.link_note and lot.link_account_id == z
    # Holdings' ribbon also stops saying Exact for invested and unrealized gain.
    from chavanni.core.ledger.quality import figure_quality

    assert figure_quality("invested", [q], figure_known=True).state == "estimated"
    assert figure_quality("unrealized_gain", [q], figure_known=True).state == "estimated"

def test_sale_signature_compares_rounded_cost_and_gain_and_dates():
    def match(**kw):
        base = dict(
            sell_event_id=1,
            sell_event_type="SELL",
            lot_id=1,
            lot_event_type="BUY",
            account_id=1,
            instrument_id=1,
            owner_pan=PAN,
            acq_date=date(2020, 1, 1),
            sell_date=date(2025, 6, 2),
            units=D("10"),
            cost_amount=D("4916.404"),
            allocated_acq_fees=D("0"),
            sale_amount=D("1250"),
            allocated_sell_fees=D("0"),
            stt=D("0"),
            is_sgb_primary=False,
        )
        base.update(kw)
        return ClosedLotMatch(**base)

    a = _sale_signatures(SimpleNamespace(closed_matches=[match(cost_amount=D("4916.4040000000000000000000007"))]))
    b = _sale_signatures(SimpleNamespace(closed_matches=[match(cost_amount=D("4916.4040000000000000000000008"))]))
    assert a == b
    # A different paisa, gain, or acquisition date is a different answer.
    assert a != _sale_signatures(SimpleNamespace(closed_matches=[match(cost_amount=D("4916.41"))]))
    assert a != _sale_signatures(SimpleNamespace(closed_matches=[match(acq_date=date(2021, 1, 1))]))
    assert a != _sale_signatures(SimpleNamespace(closed_matches=[match(sale_amount=D("1251"))]))
@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch):
    fixed = datetime(2026, 12, 18, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)

def _demat(w: World, pan: str, ext: str) -> int:
    from chavanni.core.db.connect import write_tx

    with write_tx(w.conn):
        return int(
            w.conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
                "VALUES ('demat', 'CDSL', ?, ?, '2026-01-01')",
                (ext, pan),
            ).lastrowid
        )

def _tradebook_raw(rows: list[tuple[str, str, str, str, str, str]]) -> bytes:
    lines = [
        "symbol,isin,trade_date,exchange,segment,series,trade_type,auction,quantity,price,"
        "trade_id,order_id,order_execution_time"
    ]
    for idx, (isin, day, side, qty, price, _amount) in enumerate(rows, start=1):
        lines.append(
            f"EX,{isin},{day},NSE,EQ,EQ,{side},false,{qty},{price},T{idx},{idx},{day}T10:00:00"
        )
    return ("\n".join(lines) + "\n").encode()

def _import_tradebook(w: World, raw: bytes, name: str) -> None:
    from chavanni.core.ingest.pipeline import commit_import as commit
    from chavanni.core.ingest.pipeline import preview_import as preview

    probe = preview(w.conn, raw, name)
    confirms = {u.account_key: PAN_A for u in probe.unconfirmed_accounts}
    prev = preview(w.conn, raw, name, pan_confirmations=confirms)
    from chavanni.core.db.connect import write_tx  # noqa: F401

    commit(
        w.conn,
        w.cfg,
        prev,
        raw,
        pan_confirmations=confirms,
        depository_answers={g.group_key: "add" for g in prev.depository_groups if g.needs_answer},
    )

def _cdsl_file(ext: str, txns, holdings) -> bytes:
    from tests.ledger.test_isin_changes_dates import _cdsl

    return _cdsl(ext, txns, holdings)

def _import_file(w: World, raw: bytes, name: str) -> None:
    from tests.ledger.test_isin_changes_dates import _import as world_import

    world_import(w, raw, name)
def _proof_world(tmp_path):
    w = World(tmp_path)
    inst = w.instrument(name="Prove Ltd", isin="INE000A01011")
    demat2 = _demat(w, PAN_A, "1208160022222222")
    demat1 = _demat(w, PAN_A, "1208160011111111")
    w.buy(demat2, inst, "2020-01-01", "70", "700")
    w.buy(demat1, inst, "2024-01-01", "10", "180")
    tradebook = _tradebook_raw(
        [
            ("INE000A01011", "2025-01-10", "buy", "30", "10.00", "300"),
            ("INE000A01011", "2025-06-02", "sell", "50", "25.00", "1250"),
        ]
    )
    cdsl = _cdsl_file(
        "1208160022222222",
        [
            ("13-01-2025", "INE000A01011", "CR", "30.000", "Market Purchase"),
            ("04-06-2025", "INE000A01011", "DR", "50.000", "Market Sale"),
        ],
        [("INE000A01011", "Prove Ltd", "50.000")],
    )
    # Another person's data to prove a limited token sees nothing of it.
    secret = w.instrument(name="Secret B Ltd", isin="INE000B01012")
    other = _demat(w, PAN_B, "1208160033333333")
    w.buy(other, secret, "2020-01-01", "5", "50")
    w.sell(other, secret, "2025-06-02", "5", "100")
    _import_tradebook(w, tradebook, "tradebook.csv")
    _import_file(w, cdsl, "cdsl.csv")
    return w, inst, demat2, demat1
def test_proven_link_survives_harvesting_trial_replay_with_bonus(tmp_path):
    w = World(tmp_path)
    inst = w.instrument(name="Bonus Ltd", isin="INE000A01011")
    demat2 = _demat(w, PAN_A, "1208160022222222")
    _demat1 = _demat(w, PAN_A, "1208160011111111")
    w.buy(demat2, inst, "2020-01-01", "70", "700")
    w.buy(_demat1, inst, "2024-01-01", "10", "100")
    tradebook = _tradebook_raw(
        [
            ("INE000A01011", "2026-06-10", "buy", "30", "10.00", "300"),
            ("INE000A01011", "2026-07-02", "sell", "10", "25.00", "250"),
        ]
    )
    cdsl = _cdsl_file(
        "1208160022222222",
        [
            ("12-06-2026", "INE000A01011", "CR", "30.000", "Market Purchase"),
            ("04-07-2026", "INE000A01011", "DR", "10.000", "Market Sale"),
        ],
        [("INE000A01011", "Bonus Ltd", "90.000")],
    )
    gainer = w.instrument(name="Gainer Ltd", isin="INE000B01012")
    w.buy(demat2, gainer, "2021-01-01", "100", "1000")
    w.sell(demat2, gainer, "2026-08-01", "100", "5000")
    _import_tradebook(w, tradebook, "tradebook.csv")
    _import_file(w, cdsl, "cdsl.csv")
    # A 1:1 bonus after the sale and a price for harvesting today (18 Dec 2026).
    from chavanni.core.ledger.corporate_actions import create_action, parse_draft

    create_action(w.conn, parse_draft(instrument_id=inst, action_kind="BONUS", ex_date="2026-09-01", ratio_num="1", ratio_den="1"))
    w.price(inst, "60", on="2026-12-18")
    try:
        ledger = load_ledger(w.conn, as_of=date(2026, 12, 18))
        broker = next(
            a.id
            for a in ledger.accounts.values()
            if account_role(a) == "broker" and any(ev.account_id == a.id for ev in ledger.events)
        )
        assert account_links(ledger).source(broker) == "files"
        proven = tax_harvesting(ledger, "2026-27", PAN_A)
        # The same explicit choice gives the same harvesting suggestions.
        chosen = replace(ledger, account_links={broker: demat2}, memo={})
        chosen_rep = tax_harvesting(chosen, "2026-27", PAN_A)
        def key(r):
            return sorted(
                (s.account_id, s.instrument_id, str(s.units)) for s in r.gain_suggestions
            )

        assert key(proven) == key(chosen_rep)
        assert len(proven.gain_suggestions) >= 2
        assert not any(
            reason.code == "demat_link_unverified"
            for opt in proven.left_out
            for reason in getattr(opt, "reasons", ())
        )
    finally:
        w.conn.close()

def test_tax_pack_names_unknown_demat_sale_under_figures_not_verified():
    import io
    import zipfile

    from chavanni.core.analytics.income import compute_income
    from chavanni.core.tax.pack import SUMMARY_HTML, build_tax_pack

    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    a = b.account("D001", kind="demat", institution="CDSL")
    b.account("D002", kind="demat", institution="CDSL")
    inst = b.instrument(name="Example Ltd")
    b.event("BUY", "2025-01-10", "30", "300", acc=broker, inst=inst, price="10")
    b.event("BUY", "2020-01-01", "70", "700", acc=a, inst=inst, price="10")
    b.event("SELL", "2025-06-02", "50", "1250", acc=broker, inst=inst, price="25")
    ledger = b.ledger()
    gains = realized_gains(ledger, FY, PAN, replay=replay_lots(ledger))
    income = compute_income(ledger, FY, pan=PAN, replay=replay_lots(ledger))
    pack = build_tax_pack(ledger=ledger, gains=gains, income=income)
    with zipfile.ZipFile(io.BytesIO(pack.zip_bytes)) as zf:
        summary = zf.read(SUMMARY_HTML).decode("utf-8")
    assert "Figures not verified" in summary
    assert "Demat link not known" in summary
    assert "Sale of Example Ltd on 2025-06-02" in summary

def test_known_link_keeps_statements_and_opening_balances_reconciled():
    b = Book()
    d = b.account("D001", kind="demat", institution="CDSL")
    z = b.account("Z001", kind="broker", institution="Zerodha")
    inst = b.instrument()
    b.event("BUY", "2020-01-01", "70", "700", acc=d, inst=inst, price="10")
    b.event("BUY", "2025-01-10", "30", "300", acc=z, inst=inst, price="10")
    b.event("SELL", "2025-06-02", "50", "1250", acc=z, inst=inst, price="25")
    # The demat statement after both trades (70 old + 30 bought - 50 sold = 50).
    b.snapshot(d, inst, "2025-06-05", "50")
    ledger = b.ledger()
    rep = replay_lots(ledger)
    rows = realized_gains(ledger, FY, PAN, replay=rep).rows
    assert [(r.units, r.gain, r.term) for r in rows] == [(D("50"), D("750"), "LTCG")]
    from chavanni.core.ledger.engine import compute_reconcile

    recon = compute_reconcile(ledger)
    assert [r.status for r in recon] == ["match"]
    assert recon[0].computed_units == D("50")

def test_unknown_link_combinations_are_counted_per_holding_not_person():
    b = Book()
    d0 = b.account("D0", kind="demat", institution="CDSL")
    d1 = b.account("D1", kind="demat", institution="CDSL")
    z = [b.account(f"Z{i}", kind="broker", institution="Zerodha") for i in range(4)]
    x = b.instrument(name="X Ltd")
    y = b.instrument(name="Y Ltd")
    # X: brokers Z0,Z1 (2*2=4 combinations, not 16 across all four brokers). Same date/cost
    # purchases make every link give the same figures, so there is no question.
    for aid in (d0, z[0], z[1]):
        b.event("BUY", "2020-01-01", "10", "100", acc=aid, inst=x, price="10")
    b.event("SELL", "2025-06-02", "10", "250", acc=d0, inst=x, price="25")
    for aid in (d1, z[2], z[3]):
        b.event("BUY", "2020-01-01", "10", "100", acc=aid, inst=y, price="10")
    b.event("SELL", "2025-06-02", "10", "250", acc=d1, inst=y, price="25")
    ledger = b.ledger()
    plan = link_replay_plan(ledger, ledger.as_of)
    assert plan is not None
    assert len(plan.groups) == 2
    assert sorted(len(g.combos) for g in plan.groups) == [4, 4]
    report = realized_gains(ledger, FY, PAN, replay=replay_lots(ledger))
    assert len(report.rows) == 2
    assert all(r.rule_note is None for r in report.rows)

# --------------------------------------------------------------------------------------
# Review round 3: moves keep facts, same-day own-account tie, one-demat/outside choice
# --------------------------------------------------------------------------------------

def _move(book, source: int, target: int, inst: int, day: str, units: str) -> None:
    detail = {"cost_known": False, "acquired_known": False}
    book.event("TRANSFER_OUT", day, units, "0", acc=source, inst=inst, detail=detail)
    book.event("TRANSFER_IN", day, units, "0", acc=target, inst=inst, detail=detail)

def test_move_from_broker_to_demat_keeps_cost_and_date():
    b = Book()
    d = b.account("D001", kind="demat", institution="CDSL")
    z = b.account("Z001", kind="broker", institution="Zerodha")
    inst = b.instrument()
    b.event("BUY", "2020-01-01", "10", "100", acc=d, inst=inst, price="10")
    b.event("BUY", "2024-01-01", "10", "300", acc=z, inst=inst, price="30")
    _move(b, z, d, inst, "2025-01-01", "10")
    ledger = b.ledger()
    rep = replay_lots(ledger)
    h = compute_holdings(ledger, rep, pan=PAN)[0]
    assert (h.units, h.cost_basis) == (D("20"), D("400"))
    b.event("SELL", "2025-06-02", "15", "750", acc=d, inst=inst, price="50")
    ledger = b.ledger()
    rep = replay_lots(ledger)
    report = realized_gains(ledger, FY, PAN, replay=rep)
    assert sorted((r.units, r.gain) for r in report.rows) == [
        (D("5"), D("100.00")),
        (D("10"), D("400.00")),
    ]
    assert report.incomplete_rows == []

def test_move_to_second_demat_carries_the_linked_queue_lot():
    b = Book()
    d1 = b.account("D001", kind="demat", institution="CDSL")
    d2 = b.account("D002", kind="demat", institution="CDSL")
    z = b.account("Z001", kind="broker", institution="Zerodha")
    inst = b.instrument()
    b.event("BUY", "2020-01-01", "10", "100", acc=d1, inst=inst, price="10")
    b.event("BUY", "2024-01-01", "10", "300", acc=z, inst=inst, price="30")
    _move(b, z, d2, inst, "2025-01-01", "10")
    b.event("SELL", "2025-06-02", "10", "500", acc=d2, inst=inst, price="50")
    ledger = b.ledger()
    ledger.account_links = {z: d1}
    rep = replay_lots(ledger)
    report = realized_gains(ledger, FY, PAN, replay=rep)
    assert [(r.units, r.gain, r.term, r.acq_date) for r in report.rows] == [
        (D("10"), D("400.00"), "LTCG", date(2020, 1, 1))
    ]

def test_same_day_buy_tie_uses_the_selling_account_first_for_both_entry_orders():
    for broker_first in (False, True):
        b = Book()
        d = b.account("D001", kind="demat", institution="CDSL")
        z = b.account("Z001", kind="broker", institution="Zerodha")
        inst = b.instrument()
        if broker_first:
            b.event("BUY", "2022-01-03", "10", "200", acc=z, inst=inst, price="20")
            b.event("BUY", "2022-01-03", "10", "100", acc=d, inst=inst, price="10")
        else:
            b.event("BUY", "2022-01-03", "10", "100", acc=d, inst=inst, price="10")
            b.event("BUY", "2022-01-03", "10", "200", acc=z, inst=inst, price="20")
        sale = b.event("SELL", "2025-06-02", "10", "500", acc=z, inst=inst, price="50")
        ledger = b.ledger()
        report = realized_gains(ledger, FY, PAN, replay=replay_lots(ledger))
        assert [(r.units, r.gain, r.term) for r in report.rows] == [
            (D("10"), D("300.00"), "LTCG")
        ], broker_first
        assert report.rows[0].rule_note is None and report.rows[0].rule_evidence == "verified"
        # The simple alternative-link calculator makes the same tie choice.
        from chavanni.core.ledger.engine import (
            _prepare_simple_group,
            _sale_signatures,
            _simple_link_outcomes,
        )

        rep = replay_lots(ledger)
        events = [ev for ev in ledger.events if ev.account_id in (d, z)]
        prepared = _prepare_simple_group(
            ledger, ledger.as_of, frozenset({inst}), PAN, events
        )
        assert prepared is not None
        sales_sig, _held = _simple_link_outcomes(
            ledger, account_links(ledger, use_cache=False), {}, prepared, frozenset({inst}), PAN
        )
        assert sales_sig[sale] == _sale_signatures(rep)[sale], broker_first

def test_one_demat_two_brokers_is_unknown_and_outside_choice_answers_it(tmp_path):
    w = World(tmp_path)
    try:
        d = _demat(w, PAN_A, "D001")
        inst = w.instrument(name="Only Ltd", isin="INE000A01011")

        def broker(ext: str, institution: str) -> int:
            from chavanni.core.db.connect import write_tx

            with write_tx(w.conn):
                return int(
                    w.conn.execute(
                        "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
                        "VALUES ('broker', ?, ?, ?, '2026-01-01')",
                        (institution, ext, PAN_A),
                    ).lastrowid
                )

        z = broker("Z001", "Zerodha")
        g = broker("G001", "Groww")
        w.buy(z, inst, "2020-01-01", "10", "100")
        w.buy(g, inst, "2025-01-10", "10", "300")
        w.sell(g, inst, "2025-06-02", "10", "500")
        ledger = load_ledger(w.conn)
        links = account_links(ledger)
        info_g = links.info(g)
        assert info_g.source is None and info_g.unknown
        assert info_g.possible_demats == (d,)
        assert links.possible_choices(g) == (d, None)
        report = realized_gains(ledger, FY, PAN_A, replay=replay_lots(ledger))
        # Main's figures stay until the person answers; the sale is marked because the local
        # demat would give the 2020 units (₹400 long-term).
        assert [(r.units, r.gain, r.term) for r in report.rows] == [
            (D("10"), D("200.00"), "STCG")
        ]
        assert report.rows[0].rule_note and "another demat" in report.rows[0].rule_note
        assert report.rows[0].rule_evidence == "unverified"
        held = compute_holdings(ledger, replay_lots(ledger), pan=PAN_A)[0]
        hq = holding_quality(ledger, held, replay=replay_lots(ledger), pan=PAN_A)
        assert DEMAT_LINK_UNVERIFIED in {r.code for r in hq.reasons}

        with w.client() as client:
            pid = w.pan_id(PAN_A)
            # Choosing "A demat that isn't in Chavanni" is a stored choice, distinct from Not known.
            r = client.put(
                f"/api/settings/accounts/{g}/link",
                json={"holds_in_account_id": "outside"},
                headers={"Origin": "https://localhost"},
            )
            assert r.status_code == 200, r.text
            meta = client.get("/api/meta").json()
            row = next(a for a in meta["accounts"] if a["id"] == g)
            assert row["settles_into_account_id"] is None
            assert row["settles_into_source"] == "outside"
            assert row["settles_into_label"] == "A demat that isn't in Chavanni"
            assert row["stored_link_account_id"] is None
            assert row["stored_link_outside_demat"] is True
            # With Groww outside and Zerodha outside as well, figures are main's verified ones.
            r = client.put(
                f"/api/settings/accounts/{z}/link",
                json={"holds_in_account_id": None, "outside_demat": True},
                headers={"Origin": "https://localhost"},
            )
            assert r.status_code == 200, r.text
            gains = client.get(f"/api/gains?fy=2025-26&pan_id={pid}").json()
            assert [(x["units"], x["gain"], x["term"]) for x in gains["rows"]] == [
                ("10.0000", "200.00", "STCG")
            ]
            assert gains["rows"][0]["rule_note"] is None
            # The outside choice survives the ledger archive with a NULL target.
            from chavanni.core.config import Config
            from chavanni.core.db.migrate import migrate
            from chavanni.core.ingest.pipeline import commit_import, preview_import
            from chavanni.core.ledger_export import export_ledger_archive

            cfg2 = Config.load(
                data_dir=tmp_path / "archive" / "data",
                config_dir=tmp_path / "archive" / "cfg",
            )
            cfg2.ensure_dirs()
            migrate(cfg2.db_path)
            conn2 = connect_rw(cfg2.db_path)
            try:
                archive = export_ledger_archive(w.conn)
                prev = preview_import(conn2, archive, "ledger.zip")
                commit_import(conn2, cfg2, prev, archive)
                archived = {
                    int(r["account_id"]): r["holds_in_account_id"]
                    for r in conn2.execute("SELECT account_id, holds_in_account_id FROM account_links")
                }
                assert archived[g] is None and archived[z] is None
            finally:
                conn2.close()
            # Both in the local demat gives the old queue's units: ₹400 long-term.
            for account in (g, z):
                r = client.put(
                    f"/api/settings/accounts/{account}/link",
                    json={"holds_in_account_id": d},
                    headers={"Origin": "https://localhost"},
                )
                assert r.status_code == 200, r.text
            gains = client.get(f"/api/gains?fy=2025-26&pan_id={pid}").json()
            assert [(x["units"], x["gain"], x["term"]) for x in gains["rows"]] == [
                ("10.0000", "400.00", "LTCG")
            ]
            assert gains["rows"][0]["rule_note"] is None
        rows = [tuple(r) for r in w.conn.execute("SELECT account_id, holds_in_account_id FROM account_links ORDER BY account_id")]
        assert (g, d) in rows and (z, d) in rows
    finally:
        w.conn.close()

def test_simple_link_replay_steps_aside_when_a_bonus_stripping_loss_is_possible():
    """With a bonus and a loss in its window the full replay compares the alternatives."""
    b = Book()
    d1 = b.account("D1", kind="demat", institution="CDSL")
    d2 = b.account("D2", kind="demat", institution="CDSL")
    z = b.account("Z1", kind="broker", institution="Broker")
    inst = b.instrument(name="Bonus Ltd")
    b.event("BUY", "2025-01-10", "10", "1000", acc=d1, inst=inst, price="100")
    b.event("BUY", "2025-01-10", "10", "1000", acc=d2, inst=inst, price="100")
    b.event("SELL", "2025-03-01", "10", "500", acc=z, inst=inst, price="50")
    b.action(inst, "BONUS", "2025-02-01", "1", "1")
    led = b.ledger()
    led.account_links = {}
    rep = replay_lots(led)
    from chavanni.core.ledger.account_links import account_links

    links = account_links(led)
    assert links.info(z).unknown
    sale = next(m for m in rep.closed_matches if m.sell_event_type == "SELL")
    # Both linked demats hold identical lots, so the link cannot change the figures and the
    # sale must not be marked just because bonus stripping ignores its loss.
    assert sale.link_note is None
    assert sale.bonus_stripping_loss_ignored == D("500.00")
    bonuses = [lot for lot in rep.open_lots if lot.event_type == "BONUS"]
    assert [lot.bonus_stripping_adjustment for lot in bonuses] == [D("250.00"), D("250.00")]
