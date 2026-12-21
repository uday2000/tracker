"""Statement bonus credits and the bonus-stripping rule (issue #125).

All PANs, names, accounts, statements and figures are made up.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.pipeline import commit_import, preview_import, reverse_import
from chavanni.core.ledger.corporate_actions import delete_action
from chavanni.core.ledger.engine import compute_holdings, load_ledger, replay_lots
from chavanni.core.ledger.quality import (
    gains_report_quality,
    holding_quality,
    realized_row_quality,
)
from chavanni.core.tax.bonus_stripping import (
    clean_bonus_ratio,
    statement_bonus_credit_prefills,
)
from chavanni.core.tax.gains import realized_gains
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name
from tests.support.corporate_action_world import PAN_A, World

D = Decimal
PAN = "ABCDE1234F"
BO = "1208160012345678"
ISIN = "INE040A01034"
ORIGIN = {"Origin": "https://localhost"}
CHAV_HEADER = (
    "account,institution,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
)

@pytest.fixture
def world(tmp_path: Path):
    w = World(tmp_path)
    yield w
    w.conn.close()

def _action(
    w: World,
    inst: int,
    *,
    ex: str = "2025-06-01",
    record: str | None = "2025-06-01",
    allotment: str | None = "2025-06-01",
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
                ) VALUES (?, 'BONUS', ?, ?, ?, ?, ?, 'manual', '2026-01-01')
                """,
                (inst, ex, record, allotment, num, den),
            ).lastrowid
        )

def _bonus_credit(
    w: World,
    acc: int,
    inst: int,
    on: str,
    qty: str,
    *,
    narration: str = "Bonus Issue",
) -> int:
    return w.event(
        acc,
        inst,
        "TRANSFER_IN",
        on,
        qty,
        "0",
        detail={"cdsl_depository_txn": True, "narration": narration, "cost_known": True, "acquired_known": True},
    )

def _reason(quality: dict[str, Any], code: str = "bonus_stripping") -> dict[str, Any]:
    (found,) = [r for r in quality["reasons"] if r["code"] == code]
    return found

def _codes(quality: dict[str, Any]) -> list[str]:
    return [r["code"] for r in quality["reasons"]]
def _snapshot(world: World, inst: int, fy: str = "2025-26", as_of: date = date(2025, 7, 2)):
    ledger = load_ledger(world.conn, as_of=as_of)
    rep = replay_lots(ledger)
    holdings = {
        h.instrument_id: (h.units, h.cost_basis, h.tax_cost_basis, h.bonus_stripping_adjustment)
        for h in compute_holdings(ledger, rep, pan=PAN_A)
    }
    lots = sorted(
        (
            lot.account_id,
            lot.acq_date,
            lot.event_type,
            lot.original_units,
            lot.remaining_units,
            lot.remaining_cost,
            lot.remaining_fees,
            lot.bonus_action_id,
            lot.bonus_stripping_adjustment,
            lot.bonus_stripping_note or "",
            lot.cost_known,
            lot.acquired_known,
        )
        for lot in rep.open_lots
        if lot.instrument_id == inst and lot.remaining_units > 0
    )
    gains = realized_gains(ledger, fy, PAN_A)
    rows = sorted(
        (
            r.sell_date,
            r.account_id,
            r.units,
            r.actual_cost,
            r.sale_consideration,
            r.gain,
            r.term,
            r.section,
            r.bonus_stripping_loss_ignored,
            r.bonus_stripping_cost_adjustment,
            r.bonus_stripping_unallocated_loss,
            r.rule_note or "",
        )
        for r in gains.rows
    )
    tax = (
        gains.stcg_111a_gain,
        gains.stcg_slab_gain,
        gains.ltcg_112a_gain,
        gains.ltcg_112_gain,
        gains.estimated_stcg_111a_tax,
        gains.estimated_ltcg_112a_tax,
        gains.estimated_ltcg_112_tax,
        gains.estimate_note,
    )
    return holdings, lots, rows, tax

# ---------------------------------------------------------------------------------------
# Warning on sale row, realized totals and tax estimate; loss stays visible but unsettled
# ---------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("variant", "warns"),
    [
        ("sale_on_credit_date", True),
        ("sale_at_gain", False),
        ("sale_after_9_months", False),
        ("bonus_not_held_after_sale", False),
        ("exactly_9_months", True),
        ("credit_in_other_account", True),
    ],
)
def test_statement_warning_uses_same_window_and_end_of_day_held_units(
    tmp_path: Path, variant: str, warns: bool
) -> None:
    w = World(tmp_path / variant)
    try:
        inst = w.instrument()
        other = w.account(PAN_A, "A2")
        w.buy(w.acc_a, inst, "2025-05-10", "100", "20000")
        acc_credit = other if variant == "credit_in_other_account" else w.acc_a
        _bonus_credit(w, acc_credit, inst, "2025-06-01", "100")
        if variant == "sale_on_credit_date":
            w.sell(w.acc_a, inst, "2025-06-01", "100", "10000")
            as_of = date(2025, 6, 2)
        elif variant == "sale_at_gain":
            w.sell(w.acc_a, inst, "2025-07-01", "100", "25000")
            as_of = date(2025, 7, 2)
        elif variant == "sale_after_9_months":
            w.sell(w.acc_a, inst, "2026-03-02", "100", "10000")
            as_of = date(2026, 3, 3)
        elif variant == "bonus_not_held_after_sale":
            w.sell(w.acc_a, inst, "2025-07-01", "200", "20000")
            as_of = date(2025, 7, 2)
        elif variant == "exactly_9_months":
            w.sell(w.acc_a, inst, "2026-03-01", "100", "10000")
            as_of = date(2026, 3, 2)
        else:
            w.sell(w.acc_a, inst, "2025-07-01", "100", "10000")
            as_of = date(2025, 7, 2)
        ledger = load_ledger(w.conn, as_of=as_of)
        gains = realized_gains(ledger, "2025-26", PAN_A)
        assert gains.rows, variant
        # The row that sold the original lot at a loss.
        original = next(
            (r for r in gains.rows if r.actual_cost == D("20000.00")), gains.rows[0]
        )
        assert bool(original.bonus_stripping_pending) is warns
        if warns:
            assert original.bonus_stripping_note and "not settled" in original.bonus_stripping_note
        else:
            assert original.bonus_stripping_note is None
    finally:
        w.conn.close()

# ---------------------------------------------------------------------------------------
# Saving the bonus from the form: units counted once and equal to a hand-entered bonus
# ---------------------------------------------------------------------------------------

def test_saving_bonus_from_statement_credit_matches_hand_entered_bonus(tmp_path: Path) -> None:
    a = World(tmp_path / "with_credit")
    b = World(tmp_path / "hand")
    try:
        for w, with_credit in ((a, True), (b, False)):
            w.inst = w.instrument()
            w.buy(w.acc_a, w.inst, "2025-04-01", "100", "20000")
            if with_credit:
                _bonus_credit(w, w.acc_a, w.inst, "2025-06-01", "100")
            w.sell(w.acc_a, w.inst, "2025-07-01", "100", "10000")

        # Before saving: the warning is shown and the loss is still allowed in full.
        ledger_before = load_ledger(a.conn, as_of=date(2025, 7, 2))
        before = realized_gains(ledger_before, "2025-26", PAN_A)
        assert before.rows[0].gain == D("-10000.00")
        assert before.rows[0].bonus_stripping_pending is True

        with a.client() as client:
            # The fix is prefilled from the credit; the record date is left to the user.
            detail = client.get(f"/api/holdings/{a.inst}").json()
            (prefill,) = detail["bonus_credit_prefills"]
            assert prefill["credit_date"] == "2025-06-01"
            assert prefill["allotment_date"] == "2025-06-01"
            assert prefill["record_date"] is None
            assert (prefill["ratio_num"], prefill["ratio_den"]) == ("1", "1")
            assert prefill["units"] == "100"

            # Preview shows the statement credit is replaced, not added to.
            p = client.post(
                "/api/corporate-actions/preview",
                json={
                    "instrument_id": a.inst,
                    "action_kind": "BONUS",
                    "ex_date": "2025-06-01",
                    "record_date": "2025-06-01",
                    "allotment_date": "2025-06-01",
                    "ratio_num": "1",
                    "ratio_den": "1",
                },
                headers=ORIGIN,
            )
            assert p.status_code == 200, p.text
            body = p.json()
            assert body["units_before"] == body["units_after"] == "100"
            assert not any("count it twice" in w for w in body["warnings"])

            saved = client.post(
                "/api/corporate-actions",
                json={
                    "instrument_id": a.inst,
                    "action_kind": "BONUS",
                    "ex_date": "2025-06-01",
                    "record_date": "2025-06-01",
                    "allotment_date": prefill["allotment_date"],
                    "ratio_num": prefill["ratio_num"],
                    "ratio_den": prefill["ratio_den"],
                },
                headers=ORIGIN,
            )
            assert saved.status_code == 200, saved.text
            after_detail = client.get(f"/api/holdings/{a.inst}").json()
            assert after_detail["bonus_credit_prefills"] == []

        # The same action entered by hand with no statement credit.
        with b.client() as client:
            saved = client.post(
                "/api/corporate-actions",
                json={
                    "instrument_id": b.inst,
                    "action_kind": "BONUS",
                    "ex_date": "2025-06-01",
                    "record_date": "2025-06-01",
                    "allotment_date": "2025-06-01",
                    "ratio_num": "1",
                    "ratio_den": "1",
                },
                headers=ORIGIN,
            )
            assert saved.status_code == 200, saved.text

        ledger_a = load_ledger(a.conn, as_of=date(2025, 7, 2))
        rep_a = replay_lots(ledger_a)
        assert len(rep_a.matched_statement_bonus_credits) == 1
        # 100 original + 100 bonus - 100 original sold = 100; never double counted.
        assert _snapshot(a, a.inst) == _snapshot(b, b.inst)
        holdings, lots, rows, tax = _snapshot(a, a.inst)
        assert holdings[a.inst][0] == D(100)
        assert lots[0][2] == "BONUS" and lots[0][4] == D(100)
        assert lots[0][8] == D("10000")  # ignored loss added to bonus cost
        assert rows[0][5] == D("0.00")  # loss ignored
        assert rows[0][8] == D("10000.00")
        assert tax[0] == D("0.00")
        gains_a = realized_gains(ledger_a, "2025-26", PAN_A)
        assert not gains_a.rows[0].bonus_stripping_pending
        assert gains_a.estimate_note == realized_gains(
            load_ledger(b.conn, as_of=date(2025, 7, 2)), "2025-26", PAN_A
        ).estimate_note
    finally:
        a.conn.close()
        b.conn.close()

def test_fraction_difference_of_one_unit_stays_as_statement_credit(tmp_path: Path) -> None:
    def build(name: str, with_credit: bool) -> World:
        w = World(tmp_path / name)
        inst = w.instrument()
        other = w.account(PAN_A, "A2")
        w.buy(w.acc_a, inst, "2025-05-10", "3", "600")
        w.buy(other, inst, "2025-05-10", "4", "800")
        if with_credit:
            # Account A's statement rounded 1.5 shares up to 2; the action credits 1 there.
            _bonus_credit(w, w.acc_a, inst, "2025-06-01", "2")
        _action(w, inst, ex="2025-06-01", record="2025-06-01", allotment="2025-06-01", num="1", den="2")
        w.inst = inst
        w.other = other
        return w

    a = build("with_credit", True)
    b = build("hand", False)
    try:
        def units_by_account(w: World):
            out: dict[int, Decimal] = {}
            for lot in w.lots(w.inst):
                out[lot.account_id] = out.get(lot.account_id, D(0)) + lot.remaining_units
            return out

        # The statement shows 2 bonus units in A: the action gives 1 and the extra 1 stays as an
        # unlinked statement credit (the larger of the two, never their sum).
        assert units_by_account(a) == {a.acc_a: D(5), a.other: D(6)}
        assert units_by_account(b) == {b.acc_a: D(4), b.other: D(6)}
    finally:
        a.conn.close()
        b.conn.close()

def test_only_some_accounts_have_statement_credit_and_hand_bonus_matches(tmp_path: Path) -> None:
    def build(name: str, with_credit: bool) -> World:
        w = World(tmp_path / name)
        inst = w.instrument()
        other = w.account(PAN_A, "A2")
        w.buy(w.acc_a, inst, "2025-05-10", "100", "20000")
        w.buy(other, inst, "2025-05-10", "100", "20000")
        if with_credit:
            _bonus_credit(w, w.acc_a, inst, "2025-06-01", "100")
        _action(w, inst, ex="2025-06-01", record="2025-06-01", allotment="2025-06-01")
        w.sell(w.acc_a, inst, "2025-07-01", "100", "10000")
        w.inst = inst
        w.other = other
        return w

    a = build("with_credit", True)
    b = build("hand", False)
    try:
        def units_by_account(w: World):
            out: dict[int, Decimal] = {}
            for lot in w.lots(w.inst):
                out[lot.account_id] = out.get(lot.account_id, D(0)) + lot.remaining_units
            return out

        # Each account has its own 100 bonus units; account A's statement credit is not added again.
        assert units_by_account(a) == units_by_account(b) == {a.acc_a: D(100), a.other: D(200)}
        assert _snapshot(a, a.inst) == _snapshot(b, b.inst)
    finally:
        a.conn.close()
        b.conn.close()

def test_bonus_credit_prefill_ratio_clean_or_empty_and_account_by_account(world: World) -> None:
    inst = world.instrument()
    other = world.account(PAN_A, "A2")
    world.buy(world.acc_a, inst, "2025-04-01", "100", "20000")
    world.buy(other, inst, "2025-04-01", "100", "20000")
    _bonus_credit(world, world.acc_a, inst, "2025-06-01", "50")
    ledger = load_ledger(world.conn, as_of=date(2025, 6, 2))
    (prefill,) = statement_bonus_credit_prefills(ledger, instrument_id=inst, pan=PAN_A)
    # Only the account with the statement credit is used for the ratio (50 for 100 held).
    assert (prefill.ratio_num, prefill.ratio_den) == ("1", "2")
    assert prefill.allotment_date == date(2025, 6, 1)
    assert prefill.record_date is None

    # A ratio that cannot be written cleanly in the form is left empty.
    assert clean_bonus_ratio(D(1), D(60000)) == ("", "")
    assert clean_bonus_ratio(D(123), D(10000)) == ("0.0123", "1")
    with world.client() as client:
        detail = client.get(f"/api/holdings/{inst}").json()
        assert detail["bonus_credit_prefills"][0]["ratio_num"] == "1"
        assert detail["bonus_credit_prefills"][0]["ratio_den"] == "2"

# ---------------------------------------------------------------------------------------
# Import preview warns when the files create the case
# ---------------------------------------------------------------------------------------

def _setup(path: Path) -> tuple[Config, sqlite3.Connection]:
    cfg = Config.load(data_dir=path / "data", config_dir=path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg, connect_rw(cfg.db_path)

def _csv_file(*rows: str) -> bytes:
    return (CHAV_HEADER + "".join(rows)).encode()

def _csv_row(event: str, day: str, qty: str, price: str, amount: str) -> str:
    return f"{BO},CDSL,{PAN},equity,{ISIN},HDFCBANK,HDFC Bank Ltd,{event},{day},{qty},{price},{amount},0\n"

def _cdsl_bonus_file(day: str, qty: str = "100") -> bytes:
    return (
        f'"BO ID","{BO}"\n"PAN","{PAN}"\n'
        '"Txn Date","Settlement ID","ISIN","Security Description","Debit/Credit",'
        '"Quantity","Current Balance","Counter Party BO ID","Description"\n'
        f'"{day}","S1","{ISIN}","HDFC BANK LTD EQ","CR","{qty}.000","{qty}.000",'
        '"1208160000000000","Bonus Issue"\n'
    ).encode()

def _import(conn, cfg, raw: bytes, name: str):
    prev = preview_import(conn, raw, name)
    answers = {g.group_key: "add" for g in prev.depository_groups if g.needs_answer}
    res = commit_import(
        conn,
        cfg,
        prev,
        raw,
        pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
        depository_answers=answers,
    )
    return prev, res

def test_import_preview_warns_when_purchase_and_sale_files_create_the_case(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    try:
        _prev, bonus_res = _import(conn, cfg, _cdsl_bonus_file("01-06-2025"), "bonus.csv")
        raw = _csv_file(
            _csv_row("BUY", "2025-05-10", "100", "200", "20000"),
            _csv_row("SELL", "2025-07-01", "100", "100", "10000"),
        )
        prev = preview_import(conn, raw, "buy_sell.csv")
        assert any(
            "Bonus stripping may apply" in w and "not settled" in w and "record date" in w
            for w in prev.warnings
        ), prev.warnings
        _prev, res = _import(conn, cfg, raw, "buy_sell.csv")
        ledger = load_ledger(conn, as_of=date(2025, 7, 2))
        gains = realized_gains(ledger, "2025-26", PAN)
        (row,) = gains.rows
        assert row.gain == D("-10000.00") and row.bonus_stripping_pending is True
        assert [r.code for r in realized_row_quality(ledger, row).reasons] == ["bonus_stripping"]

        # Once the context did not exist before, previewing another file does not repeat it.
        again = preview_import(conn, raw, "buy_sell_again.csv")
        assert not any("Bonus stripping may apply" in w for w in again.warnings)
    finally:
        conn.close()

def test_import_preview_links_multiple_rows_and_shows_the_same_mismatch_note_as_banner(
    tmp_path: Path,
) -> None:
    cfg, conn = _setup(tmp_path)
    try:
        _import(
            conn,
            cfg,
            _csv_file(_csv_row("BUY", "2025-05-01", "60", "200", "12000")),
            "buy60.csv",
        )
        action_id = _save_bonus(conn, cfg)  # 1:1, ex/record/allotment 1 Jun 2025
        # A mismatch of 40 units (statement 100 vs bonus 60), imported after the bonus is saved.
        mismatch = (
            f'"BO ID","{BO}"\n"PAN","{PAN}"\n'
            '"Txn Date","Settlement ID","ISIN","Security Description","Debit/Credit",'
            '"Quantity","Current Balance","Counter Party BO ID","Description"\n'
            f'"03-06-2025","S1","{ISIN}","HDFC BANK LTD EQ","CR","100.000","100.000",'
            '"1208160000000000","Bonus Issue"\n'
        ).encode()
        prev = preview_import(conn, mismatch, "mismatch.csv")
        note = next(
            (w for w in prev.warnings if "this bonus gives 60" in w and "statement" in w),
            None,
        )
        assert note is not None and "100" in note and "never their sum" in note, prev.warnings
        assert not any("may count it twice" in w for w in prev.warnings)
        group = next(g for g in prev.depository_groups if g.isin == ISIN)
        assert group.add_units == D(40)  # only the leftover 40 units are added

        answers = {g.group_key: "add" for g in prev.depository_groups if g.needs_answer}
        commit_import(
            conn,
            cfg,
            prev,
            mismatch,
            pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
            depository_answers=answers,
        )
        inst = int(
            conn.execute("SELECT id FROM instruments WHERE isin = ?", (ISIN,)).fetchone()[0]
        )
        sess = create_session(conn, scope="full")
        with TestClient(create_app(cfg), base_url="https://localhost") as client:
            client.cookies.set(session_cookie_name(cfg), sess.session_id)
            detail = client.get(f"/api/holdings/{inst}").json()
        # The holding banner carries the exact same note as the import preview.
        assert note in detail["bonus_credit_notes"]
        assert _units_and_gain(conn)[0] == D(160)
        assert action_id > 0
    finally:
        conn.close()

# ---------------------------------------------------------------------------------------
# Undo import and delete bonus in any order
# ---------------------------------------------------------------------------------------

def _imported_world(path: Path):
    cfg, conn = _setup(path)
    _p, buy_res = _import(
        conn,
        cfg,
        _csv_file(_csv_row("BUY", "2025-05-10", "100", "200", "20000")),
        "buy.csv",
    )
    _p, bonus_res = _import(conn, cfg, _cdsl_bonus_file("01-06-2025"), "bonus.csv")
    _p, sale_res = _import(
        conn,
        cfg,
        _csv_file(_csv_row("SELL", "2025-07-01", "100", "100", "10000")),
        "sale.csv",
    )
    return cfg, conn, bonus_res.import_file_id

def _units_and_gain(conn) -> tuple[Decimal, Decimal, Decimal]:
    ledger = load_ledger(conn, as_of=date(2025, 7, 2))
    rep = replay_lots(ledger)
    holdings = [h for h in compute_holdings(ledger, rep, pan=PAN)]
    units = holdings[0].units if holdings else D(0)
    gains = realized_gains(ledger, "2025-26", PAN)
    gain = gains.rows[0].gain if gains.rows else D(0)
    ignored = sum((r.bonus_stripping_loss_ignored for r in gains.rows), D(0))
    return units, gain, ignored

def _save_bonus(conn, cfg) -> int:
    inst = int(
        conn.execute("SELECT id FROM instruments WHERE isin = ?", (ISIN,)).fetchone()["id"]
    )
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    with client:
        res = client.post(
            "/api/corporate-actions",
            json={
                "instrument_id": inst,
                "action_kind": "BONUS",
                "ex_date": "2025-06-01",
                "record_date": "2025-06-01",
                "allotment_date": "2025-06-01",
                "ratio_num": "1",
                "ratio_den": "1",
            },
            headers=ORIGIN,
        )
        assert res.status_code == 200, res.text
        return int(res.json()["id"])

def _delete_bonus(conn, action_id: int) -> None:
    delete_action(conn, action_id)

@pytest.mark.parametrize("order", ["delete_then_undo", "undo_then_delete", "undo_reimport_delete"])
def test_undo_import_and_delete_bonus_return_to_right_units_in_any_order(
    tmp_path: Path, order: str
) -> None:
    cfg, conn, bonus_file_id = _imported_world(tmp_path / order)
    try:
        action_id = _save_bonus(conn, cfg)
        # With the saved bonus, the statement credit is replaced: 100 bonus units, loss ignored.
        assert _units_and_gain(conn) == (D(100), D("0.00"), D("10000.00"))

        if order == "delete_then_undo":
            _delete_bonus(conn, action_id)
            assert _units_and_gain(conn) == (D(100), D("-10000.00"), D("0.00"))
            reverse_import(conn, bonus_file_id)
            assert _units_and_gain(conn) == (D(0), D("-10000.00"), D("0.00"))
        elif order == "undo_then_delete":
            reverse_import(conn, bonus_file_id)
            assert _units_and_gain(conn) == (D(100), D("0.00"), D("10000.00"))
            _delete_bonus(conn, action_id)
            assert _units_and_gain(conn) == (D(0), D("-10000.00"), D("0.00"))
        else:
            reverse_import(conn, bonus_file_id)
            assert _units_and_gain(conn) == (D(100), D("0.00"), D("10000.00"))
            _import(conn, cfg, _cdsl_bonus_file("01-06-2025"), "bonus.csv")
            # Re-importing with the saved bonus still counts the bonus units once.
            assert _units_and_gain(conn) == (D(100), D("0.00"), D("10000.00"))
            _delete_bonus(conn, action_id)
            assert _units_and_gain(conn) == (D(100), D("-10000.00"), D("0.00"))
    finally:
        conn.close()

def test_unrelated_earlier_bonus_action_does_not_link_or_hide_the_statement_credit(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-01-10", "100", "20000")
    _action(
        world,
        inst,
        ex="2025-02-01",
        record="2025-02-01",
        allotment="2025-02-01",
    )
    credit_id = _bonus_credit(world, world.acc_a, inst, "2025-11-24", "100")
    world.sell(world.acc_a, inst, "2025-12-01", "100", "10000")
    ledger = load_ledger(world.conn, as_of=date(2025, 12, 2))
    rep = replay_lots(ledger)
    assert rep.matched_statement_bonus_credits == {}
    gains = realized_gains(ledger, "2025-26", PAN_A)
    row = next(r for r in gains.rows if r.sell_date == date(2025, 12, 1))
    assert row.bonus_stripping_pending is True
    assert row.bonus_stripping_loss_ignored == D("0.00")
    assert row.bonus_stripping_note and "may apply" in row.bonus_stripping_note
    assert credit_id not in rep.matched_statement_bonus_credits

# ---------------------------------------------------------------------------------------
# Seeded random comparison: saved bonus with statement credit == hand-entered bonus
# ---------------------------------------------------------------------------------------

def _snapshot_no_notes(world: World, inst: int):
    holdings, lots, rows, tax = _snapshot(world, inst)
    return holdings, lots, rows, tax

@pytest.mark.parametrize("seed", range(12))
def test_seeded_random_statement_credit_with_saved_bonus_equals_hand_bonus(
    tmp_path: Path, seed: int
) -> None:
    import random
    from decimal import ROUND_FLOOR

    rng = random.Random(seed)
    ratios = [("1", "1"), ("1", "2"), ("2", "1"), ("1", "3"), ("3", "2"), ("2", "3")]
    num, den = rng.choice(ratios)
    n_accounts = rng.randint(1, 3)
    accounts_qty = [D(rng.randint(1, 400)) for _ in range(n_accounts)]
    buy_price = D(rng.randint(50, 500))
    credit_flags = [rng.random() < 0.6 for _ in range(n_accounts)]
    if not any(credit_flags):
        credit_flags[rng.randrange(n_accounts)] = True
    deltas = [0 for _ in range(n_accounts)]
    sale_qty = D(rng.randint(1, int(sum(accounts_qty))))
    sale_price = D(rng.randint(20, 700))
    credit_quantities: dict[int, Decimal] = {}
    for i, held in enumerate(accounts_qty):
        if not credit_flags[i]:
            continue
        effect = (held * D(num) / D(den)).to_integral_value(rounding=ROUND_FLOOR)
        credit_quantities[i] = max(D(0), effect + D(deltas[i]))

    def build(name: str, with_credit: bool) -> World:
        w = World(tmp_path / f"{name}_{seed}")
        inst = w.instrument()
        accs = [w.acc_a] + [w.account(PAN_A, f"R{i}") for i in range(1, n_accounts)]
        for acc, qty in zip(accs, accounts_qty, strict=True):
            w.buy(acc, inst, "2025-05-10", str(qty), str(qty * buy_price))
        if with_credit:
            for i, qty in credit_quantities.items():
                if qty > 0:
                    _bonus_credit(w, accs[i], inst, "2025-06-01", str(qty))
        _action(
            w,
            inst,
            ex="2025-06-01",
            record="2025-06-01",
            allotment="2025-06-01",
            num=num,
            den=den,
        )
        w.sell(accs[0], inst, "2025-07-01", str(sale_qty), str(sale_qty * sale_price))
        w.inst = inst
        return w

    a = build("credit", True)
    b = build("hand", False)
    try:
        assert _snapshot_no_notes(a, a.inst) == _snapshot_no_notes(b, b.inst), seed
    finally:
        a.conn.close()
        b.conn.close()

# ---------------------------------------------------------------------------------------
# Leftovers from issue #123's check (in the issue #125 comment)
# ---------------------------------------------------------------------------------------

def test_affected_value_for_unknown_due_bonus_ignores_only_known_due_units(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 12, 12, 6, 0, tzinfo=UTC)
    monkeypatch.setattr("chavanni.core.clock.now_utc", lambda: fixed)
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2026-07-01", "100", "20000")
    _action(world, inst, ex="2026-08-01", record="2026-08-01", allotment="2026-12-28")
    # Unknown sale price marks the first action's due bonus cost unknown.
    world.event(
        world.acc_a,
        inst,
        "TRANSFER_OUT",
        "2026-08-10",
        "100",
        "0",
        detail={"cdsl_depository_txn": True, "narration": "Market Sale"},
    )
    world.buy(world.acc_a, inst, "2026-10-10", "100", "30000")
    _action(world, inst, ex="2026-12-05", record="2026-12-05", allotment="2026-12-28")
    world.sell(world.acc_a, inst, "2026-12-06", "100", "15000")
    world.price(inst, "120", "2026-12-11")
    ledger = load_ledger(world.conn, as_of=date(2026, 12, 12))
    rep = replay_lots(ledger)
    (h,) = compute_holdings(ledger, rep)
    assert h.units == D(0) and h.pending_bonus_units == D(200)
    assert h.market_value == D(24000) and h.cost_known is False
    quality = holding_quality(ledger, h, replay=rep)
    (reason,) = [r for r in quality.reasons if r.code == "cost_unknown"]
    # Only 100 of the 200 due units have an unknown cost: 100 * 120 = 12,000.
    assert reason.value == D(12000)

def test_partial_sale_of_unknown_cost_bonus_lot_quotes_remaining_adjustment(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-05-10", "200", "40000")
    _action(world, inst, ex="2025-06-01", record="2025-06-01")
    # First sale ignores a 10,000 loss and adds it to the 200 bonus shares.
    world.sell(world.acc_a, inst, "2025-07-01", "100", "10000")
    # A later unknown-price sale of the remaining original lot makes the bonus lot's cost unknown.
    world.event(
        world.acc_a,
        inst,
        "TRANSFER_OUT",
        "2025-08-01",
        "100",
        "0",
        detail={"cdsl_depository_txn": True, "narration": "Market Sale"},
    )
    # Sell 20 of the 200 bonus shares: 9,000 of the adjustment is left.
    world.sell(world.acc_a, inst, "2025-09-01", "20", "3000")
    ledger = load_ledger(world.conn, as_of=date(2025, 9, 2))
    (lot,) = [x for x in replay_lots(ledger).open_lots if x.event_type == "BONUS"]
    assert lot.cost_known is False
    assert lot.remaining_units == D(180)
    assert lot.bonus_stripping_adjustment == D(9000)
    note = lot.bonus_stripping_note or ""
    assert "9,000.00" in note
    assert "10,000.00" not in note
    assert "unknown, never zero" in note
