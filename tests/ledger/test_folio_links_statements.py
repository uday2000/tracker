"""Folio link choice blocking, split sales and open questions."""

from __future__ import annotations

import csv
import io
import itertools
import random
import zipfile
from collections import deque
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from casparser.enums import TransactionType
from casparser.types import StatementPeriod

from chavanni.core.analytics.data_health import build_data_health
from chavanni.core.db.connect import write_tx
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.ledger.account_links import account_links, set_account_link
from chavanni.core.ledger.engine import (
    compute_reconcile,
    load_ledger,
    replay_lots,
)
from chavanni.core.ledger_export import export_ledger_archive
from chavanni.core.tax.gains import realized_gains
from tests.ledger.test_folio_links import (
    FY,
    D,
    _app_import,
    _detailed,
    _fund_summary,
    _tradebook_file,
)
from tests.ledger.test_settlement_cut_points import _detailed_cas, cas_spec
from tests.support.corporate_action_world import PAN_A, World
from tests.support.statement_import_helpers import PAN, SUMMARY_ISIN, setup, summary_cas_model

TODAY = date(2026, 12, 18)


def _choose(conn, folio_ext: str | None = None) -> tuple[int, int, int]:
    ledger = load_ledger(conn)
    broker = next(
        a.id
        for a in ledger.accounts.values()
        if a.kind == "broker" or (a.kind == "demat" and a.institution == "Zerodha")
    )
    folios = [a for a in ledger.accounts.values() if a.kind == "mf_folio"]
    folio = next(
        (a for a in folios if folio_ext is None or a.external_id == folio_ext), folios[0]
    )
    inst = next(i.id for i in ledger.instruments.values() if i.isin == SUMMARY_ISIN)
    set_account_link(conn, broker, folio.id, instrument_id=inst)
    return broker, folio.id, inst


def test_blocked_choice_with_skipped_cas_purchase_works_either_order(tmp_path: Path):
    cas = _detailed(
        [
            ("2025-05-01", TransactionType.PURCHASE, 50, 400),
            ("2025-06-02", TransactionType.PURCHASE, 100, 1000),
        ],
        close=150,
        statement="2025-06-30",
        folio="111/1",
    )
    trade = {
        "raw": _tradebook_file(
            [
                ("PPFAS", SUMMARY_ISIN, "2025-06-02", "buy", "100", "10.00", "P1"),
                ("PPFAS", SUMMARY_ISIN, "2025-10-10", "sell", "120", "12.00", "S1"),
            ]
        ),
        "name": "tb.csv",
    }
    for idx, order in enumerate([(0, 1), (1, 0)]):
        cfg, conn = setup(tmp_path / f"ord{idx}")
        for j in order:
            _app_import(conn, cfg, [cas, trade][j])
        broker, folio, inst = _choose(conn, "111/1")
        ledger = load_ledger(conn)
        assert account_links(ledger).folio_of(broker, inst) == folio
        assert not account_links(ledger).folio_choice_blocked(broker, inst)
        units, _cost, unmatched, _rep = _fund_summary(conn)
        assert units == D("30") and not unmatched, (order, units, unmatched)
        rows = realized_gains(ledger, FY, PAN).rows
        assert sum((r.units for r in rows), D(0)) == D("120")
        assert sum((r.gain for r in rows), D(0)) == D("340.00")
        health = build_data_health(ledger, conn, cfg, pan=PAN, today=TODAY)
        assert not [
            i
            for i in health["items"]
            if i["code"] == "folio_link_unverified" and "blocked" in (i.get("detail") or "")
        ]
        conn.close()


def test_split_sale_rows_count_once_both_directions(tmp_path: Path):
    # Broker sells 20 + 20; folio redeem 40.
    cas = _detailed(
        [
            ("2025-01-01", TransactionType.PURCHASE, 100, 1000),
            ("2025-09-01", TransactionType.REDEMPTION, 40, 480),
        ],
        close=60,
        statement="2025-12-31",
        folio="111/1",
    )
    trade = {
        "raw": _tradebook_file(
            [
                ("PPFAS", SUMMARY_ISIN, "2025-01-01", "buy", "100", "10.00", "P1"),
                ("PPFAS", SUMMARY_ISIN, "2025-09-01", "sell", "20", "12.00", "S1"),
                ("PPFAS", SUMMARY_ISIN, "2025-09-01", "sell", "20", "12.00", "S2"),
            ]
        ),
        "name": "tb.csv",
    }
    # Folio redeem 20 + 20; broker sells 40.
    cas2 = _detailed(
        [
            ("2025-01-01", TransactionType.PURCHASE, 100, 1000),
            ("2025-09-01", TransactionType.REDEMPTION, 20, 240),
            ("2025-09-01", TransactionType.REDEMPTION, 20, 240),
        ],
        close=60,
        statement="2025-12-31",
        folio="111/1",
    )
    trade2 = {
        "raw": _tradebook_file(
            [
                ("PPFAS", SUMMARY_ISIN, "2025-01-01", "buy", "100", "10.00", "P1"),
                ("PPFAS", SUMMARY_ISIN, "2025-09-01", "sell", "40", "12.00", "S1"),
            ]
        ),
        "name": "tb.csv",
    }
    for idx, (det, tb) in enumerate([(cas, trade), (cas2, trade2)]):
        for oidx, order in enumerate([(0, 1), (1, 0)]):
            cfg, conn = setup(tmp_path / f"s{idx}_{oidx}")
            for j in order:
                _app_import(conn, cfg, [det, tb][j])
            _choose(conn, "111/1")
            ledger = load_ledger(conn)
            units, _cost, unmatched, rep = _fund_summary(conn)
            assert units == D("60") and not unmatched, (idx, order, units, unmatched)
            rows = realized_gains(ledger, FY, PAN).rows
            assert sum((r.units for r in rows), D(0)) == D("40")
            assert sum((r.gain for r in rows), D(0)) == D("80.00"), (idx, order, rows)
            conn.close()


def test_reconcile_mismatch_survives_choice_and_summary_keeps_units(tmp_path: Path):
    # (a) 110 units against a 500 statement stays a mismatch with its Data Health item.
    det1 = _detailed(
        [("2025-06-02", TransactionType.PURCHASE, 100, 1000)],
        close=100,
        statement="2025-06-30",
        folio="111/1",
    )
    det2 = _detailed(
        [("2025-08-01", TransactionType.PURCHASE, 10, 120)],
        close=500,
        statement="2025-12-31",
        folio="111/1",
    )
    tb = {
        "raw": _tradebook_file(
            [("PPFAS", SUMMARY_ISIN, "2025-06-02", "buy", "100", "10.00", "P1")]
        ),
        "name": "tb.csv",
    }
    cfg, conn = setup(tmp_path / "a")
    _app_import(conn, cfg, det1)
    _app_import(conn, cfg, tb)
    _app_import(conn, cfg, det2)
    _choose(conn, "111/1")
    ledger = load_ledger(conn)
    rep = replay_lots(ledger)
    assert sum(lot.remaining_units for lot in rep.open_lots) == D("110")
    rows = [r for r in compute_reconcile(ledger) if r.isin == SUMMARY_ISIN]
    assert rows and all(r.status == "mismatch" for r in rows), rows
    health = build_data_health(ledger, conn, cfg, pan=PAN, today=TODAY)
    assert any(i["code"] == "units_mismatch" for i in health["items"]), health["items"]
    conn.close()

    # (b) summary says 50 while the broker holds 100: the units stay 150, not 100.
    w = World(tmp_path / "b")
    try:
        broker = w.account(PAN_A, "Z001")
        with write_tx(w.conn):
            w.conn.execute(
                "UPDATE accounts SET kind = 'broker', institution = 'Zerodha' WHERE id = ?",
                (broker,),
            )
        inst = w.instrument("mutual_fund", "Fund X", SUMMARY_ISIN)
        w.event(broker, inst, "BUY", "2021-01-10", "100", "1000")
        cas = cas_spec(
            "sum-r3",
            summary_cas_model(
                "2025-06-16",
                [{"folio": "111/1", "schemes": [{"close": 50, "cost": 500, "isin": SUMMARY_ISIN}]}],
                pan=PAN_A,
            ),
        )
        cas["pan"] = PAN_A
        _app_import(w.conn, w.cfg, cas)
        ledger = load_ledger(w.conn)
        folio = next(a.id for a in ledger.accounts.values() if a.kind == "mf_folio")
        set_account_link(w.conn, broker, folio, instrument_id=inst)
        ledger = load_ledger(w.conn)
        rep = replay_lots(ledger)
        assert sum(lot.remaining_units for lot in rep.open_lots if lot.instrument_id == inst) == D("150")
        rows = [r for r in compute_reconcile(ledger) if r.isin == SUMMARY_ISIN]
        assert rows and all(r.status != "match" for r in rows), rows
    finally:
        w.conn.close()


def test_questions_only_when_choice_changes_and_separate_answer(tmp_path: Path):
    w, broker, _b2, folio, inst = _world_three_accounts_local(tmp_path / "sep")
    try:
        # No sale/statement: choosing a folio changes no figure -> no question.
        w.event(folio, inst, "BUY", "2025-01-01", "100", "1000")
        w.event(broker, inst, "BUY", "2025-02-01", "100", "1100")
        ledger = load_ledger(w.conn)
        health = build_data_health(ledger, w.conn, w.cfg, pan=PAN_A, today=TODAY)
        assert not [i for i in health["items"] if i["code"] == "folio_link_unverified"]

        # A sale whose FIFO cost changes when linked: question appears; separate answer keeps
        # baseline figures and clears the question.
        w.event(broker, inst, "SELL", "2025-03-01", "50", "600")
        ledger0 = load_ledger(w.conn)
        base_rep = replay_lots(ledger0)
        base_sig = _replay_sig(base_rep, inst)
        health = build_data_health(ledger0, w.conn, w.cfg, pan=PAN_A, today=TODAY)
        items = [i for i in health["items"] if i["code"] == "folio_link_unverified"]
        assert items
        item = items[0]
        assert "Nothing is linked" in item["explanation"]
        assert f"instrument={inst}" in item["link_path"]

        with w.client() as client:
            r = client.put(
                f"/api/settings/accounts/{broker}/link",
                json={
                    "holds_in_account_id": None,
                    "target_kind": "separate",
                    "instrument_id": inst,
                },
                headers={"Origin": "https://localhost"},
            )
            assert r.status_code == 200, r.text
            assert r.json()["target_kind"] == "separate"
            frozen = client.get("/api/meta").json()["accounts"]
            entry = next(a for a in frozen if a["id"] == broker)["folio_links"][0]
            assert entry["separate_units"] is True
            assert entry["settles_into_folio_account_id"] is None
            assert entry["stored_folio_account_id"] is None


        ledger1 = load_ledger(w.conn)
        assert ledger1.folio_separate == {(broker, inst)}
        assert account_links(ledger1).folio_of(broker, inst) is None
        assert _replay_sig(replay_lots(ledger1), inst) == base_sig
        health = build_data_health(ledger1, w.conn, w.cfg, pan=PAN_A, today=TODAY)
        assert not [i for i in health["items"] if i["code"] == "folio_link_unverified"]

        # Archive keeps the separate answer and restores it.
        archive = export_ledger_archive(w.conn)
        cfg2, conn2 = setup(tmp_path / "sep_archive")
        prev = preview_import(conn2, archive, "ledger.zip")
        commit_import(conn2, cfg2, prev, archive)
        ledger2 = load_ledger(conn2)
        assert ledger2.folio_separate == {(broker, inst)}
        assert _replay_sig(replay_lots(ledger2), inst) == base_sig
        conn2.close()

        # Later change to a folio works, then clearing removes it.
        set_account_link(w.conn, broker, folio, instrument_id=inst)
        ledger3 = load_ledger(w.conn)
        assert ledger3.folio_separate == set()
        assert account_links(ledger3).folio_of(broker, inst) == folio
        set_account_link(w.conn, broker, None, target_kind="folio", instrument_id=inst)
        ledger4 = load_ledger(w.conn)
        assert ledger4.folio_separate == set() and ledger4.folio_links == {}
        health = build_data_health(ledger4, w.conn, w.cfg, pan=PAN_A, today=TODAY)
        assert [i for i in health["items"] if i["code"] == "folio_link_unverified"]
    finally:
        w.conn.close()


def _world_three_accounts_local(tmp_path: Path):
    w = World(tmp_path)
    broker = w.account(PAN_A, "Z001")
    other = w.account(PAN_A, "Z002")
    folio = w.account(PAN_A, "111/1")
    with write_tx(w.conn):
        w.conn.execute(
            "UPDATE accounts SET kind = 'broker', institution = 'Zerodha' WHERE id = ?",
            (broker,),
        )
        w.conn.execute(
            "UPDATE accounts SET kind = 'broker', institution = 'Groww' WHERE id = ?",
            (other,),
        )
        w.conn.execute(
            "UPDATE accounts SET kind = 'mf_folio', institution = 'Test AMC', external_id = '111/1' WHERE id = ?",
            (folio,),
        )
    inst = w.instrument("mutual_fund", "Fund X", SUMMARY_ISIN)
    return w, broker, other, folio, inst


def _replay_sig(rep, inst: int) -> tuple:
    open_part = tuple(
        sorted(
            (lot.account_id, lot.remaining_units, lot.remaining_cost)
            for lot in rep.open_lots
            if lot.instrument_id == inst and lot.remaining_units > 0
        )
    )
    closed_part = tuple(
        sorted(
            (m.sell_event_id, m.units, m.cost_amount, m.sale_amount)
            for m in rep.closed_matches
            if m.instrument_id == inst
        )
    )
    return open_part, closed_part


def test_random_families_true_choice_all_import_orders_vs_calculator(tmp_path: Path):
    for seed in range(8):
        rng = random.Random(3000 + seed)
        two_folios = seed % 3 == 0
        day = date(2025, 1, 10)
        # Build chronological simple events first, then write matching files.
        chosen_buys: list[tuple[date, int, int]] = []
        chosen_redemptions: list[tuple[date, int, int]] = []
        broker_buys: list[tuple[date, int, int]] = []
        broker_sells: list[tuple[date, int, int]] = []
        other_buys: list[tuple[date, int, int]] = []
        other_redemptions: list[tuple[date, int, int]] = []
        p1_day = day
        # P1 is listed by both the chosen folio CAS and the tradebook (same trade).
        chosen_buys.append((p1_day, 100, 10))
        # Extra purchases for chosen folio.
        for _ in range(rng.randint(0, 2)):
            day += timedelta(days=rng.choice([2, 5, 9]))
            chosen_buys.append((day, rng.randint(10, 40), rng.randint(8, 30)))
        # Extra broker buys (also in the tradebook, not in the folio).
        for _ in range(rng.randint(0, 2)):
            day += timedelta(days=rng.choice([2, 5, 9]))
            broker_buys.append((day, rng.randint(5, 30), rng.randint(8, 30)))
        # Other folio purchases.
        if two_folios:
            for _ in range(rng.randint(1, 2)):
                day += timedelta(days=rng.choice([2, 5, 9]))
                other_buys.append((day, rng.randint(10, 50), rng.randint(8, 30)))
        # Disposals after all buys. Pool has chosen buys + broker extra buys (P1 once).
        pool_qty = 100 + sum(q for _, q, _ in chosen_buys[1:]) + sum(q for _, q, _ in broker_buys)
        offered = max(1, pool_qty // 4)
        if rng.random() < 0.8:
            day += timedelta(days=10)
            q = rng.randint(1, min(offered, pool_qty))
            broker_sells.append((day, q, rng.randint(20, 60)))
            pool_qty -= q
        if rng.random() < 0.7 and pool_qty > 1:
            day += timedelta(days=7)
            q = rng.randint(1, pool_qty - 1)
            chosen_redemptions.append((day, q, rng.randint(20, 60)))
            pool_qty -= q
        if two_folios and rng.random() < 0.8:
            day += timedelta(days=4)
            other_total = sum(q for _, q, _ in other_buys)
            q = rng.randint(1, max(1, other_total // 2))
            other_redemptions.append((day, q, rng.randint(20, 60)))

        cas1_txns = [
            (d.isoformat(), TransactionType.PURCHASE, q, q * p)
            for d, q, p in sorted(chosen_buys + broker_buys)
        ] + [
            (d.isoformat(), TransactionType.REDEMPTION, q, q * p)
            for d, q, p in sorted(chosen_redemptions)
        ]
        cas1 = _detailed(
            cas1_txns,
            close=sum(q for _, q, _ in chosen_buys)
            + sum(q for _, q, _ in broker_buys)
            - sum(q for _, q, _ in chosen_redemptions),
            statement="2025-12-31",
            folio="111/1",
        )
        tb_rows = [("PPFAS", SUMMARY_ISIN, p1_day.isoformat(), "buy", "100", "10.00", "P1")]
        tb_rows += [
            ("PPFAS", SUMMARY_ISIN, d.isoformat(), "buy", str(q), f"{p}.00", f"B{i}")
            for i, (d, q, p) in enumerate(broker_buys)
        ]
        tb_rows += [
            ("PPFAS", SUMMARY_ISIN, d.isoformat(), "sell", str(q), f"{p}.00", f"S{i}")
            for i, (d, q, p) in enumerate(broker_sells)
        ]
        tb = {"raw": _tradebook_file(tb_rows), "name": "tb.csv"}
        specs = [cas1, tb]
        if two_folios:
            cas2 = _detailed(
                [
                    (d.isoformat(), TransactionType.PURCHASE, q, q * p)
                    for d, q, p in sorted(other_buys)
                ]
                + [
                    (d.isoformat(), TransactionType.REDEMPTION, q, q * p)
                    for d, q, p in sorted(other_redemptions)
                ],
                close=sum(q for _, q, _ in other_buys) - sum(q for _, q, _ in other_redemptions),
                statement="2025-12-31",
                folio="222/2",
            )
            specs.append(cas2)

        # Simple independent calculator: chosen folio + broker one FIFO pool; other folio separate.
        events: list[tuple[date, str, str, int, int]] = []
        events += [(d, "pool", "BUY", q, p) for d, q, p in chosen_buys[1:]]
        events += [(p1_day, "pool", "BUY", 100, 10)]
        events += [(d, "pool", "BUY", q, p) for d, q, p in broker_buys]
        events += [(d, "pool", "SELL", q, p) for d, q, p in broker_sells]
        events += [(d, "pool", "SELL", q, p) for d, q, p in chosen_redemptions]
        events += [(d, "other", "BUY", q, p) for d, q, p in other_buys]
        events += [(d, "other", "SELL", q, p) for d, q, p in other_redemptions]
        events.sort(key=lambda e: e[0])
        queues: dict[str, deque] = {"pool": deque(), "other": deque()}
        sold_proceeds = D(0)
        sold_cost = D(0)
        for _d, queue_name, side, qty, price in events:
            if side == "BUY":
                queues[queue_name].append([D(qty), D(price)])
            else:
                left = D(qty)
                while left > 0:
                    lot = queues[queue_name][0]
                    take = min(left, lot[0])
                    lot[0] -= take
                    left -= take
                    sold_cost += take * lot[1]
                    sold_proceeds += take * D(price)
                    if lot[0] == 0:
                        queues[queue_name].popleft()
        want_units = sum(lot[0] for q in queues.values() for lot in q)
        want_cost = sum(lot[0] * lot[1] for q in queues.values() for lot in q)
        want_gain = sold_proceeds - sold_cost

        for order in itertools.permutations(range(len(specs))):
            cfg, conn = setup(tmp_path / f"r{seed}_{'_'.join(map(str, order))}")
            for j in order:
                _app_import(conn, cfg, specs[j])
            broker, folio, inst = _choose(conn, "111/1")
            ledger = load_ledger(conn)
            assert account_links(ledger).folio_of(broker, inst) == folio, (seed, order)
            rep = replay_lots(ledger)
            units = sum(
                lot.remaining_units for lot in rep.open_lots if lot.instrument_id == inst
            )
            cost = sum(
                lot.remaining_cost for lot in rep.open_lots if lot.instrument_id == inst
            )
            gain = sum(
                (
                    m.sale_amount - m.cost_amount - m.allocated_sell_fees - m.stt
                    for m in rep.closed_matches
                    if m.instrument_id == inst and m.cost_known
                ),
                D(0),
            )
            assert units == want_units, (seed, order, units, want_units)
            assert _paisa(cost) == _paisa(want_cost), (seed, order, cost, want_cost)
            assert _paisa(gain) == _paisa(want_gain), (seed, order, gain, want_gain)
            conn.close()


def _paisa(value: Decimal) -> Decimal:
    return value.quantize(D("0.01"))


def test_choice_survives_next_month_statement_with_skipped_purchase(tmp_path: Path):
    cas1 = _detailed(
        [("2025-06-02", TransactionType.PURCHASE, 100, 1000)],
        close=100,
        statement="2025-06-30",
        folio="111/1",
    )
    tb1 = {
        "raw": _tradebook_file(
            [("PPFAS", SUMMARY_ISIN, "2025-06-02", "buy", "100", "10.00", "P1")]
        ),
        "name": "tb1.csv",
    }
    tb2 = {
        "raw": _tradebook_file(
            [
                ("PPFAS", SUMMARY_ISIN, "2025-09-02", "buy", "50", "11.00", "P2"),
                ("PPFAS", SUMMARY_ISIN, "2025-11-10", "sell", "120", "15.00", "S1"),
            ]
        ),
        "name": "tb2.csv",
    }
    model2 = _detailed_cas(
        "2025-10-31",
        "111/1",
        [
            ("2025-09-02", TransactionType.PURCHASE, 50, 550, 11),
            ("2025-09-15", TransactionType.DIVIDEND_REINVEST, 5, 55, 11),
        ],
        close=155,
        nav=11,
        cost=1550,
    )
    model2.statement_period = StatementPeriod(**{"from": "2025-07-01", "to": "2025-10-31"})
    cas2 = cas_spec("cas2-month", model2)
    cfg, conn = setup(tmp_path)
    _app_import(conn, cfg, cas1)
    _app_import(conn, cfg, tb1)
    _choose(conn, "111/1")
    _app_import(conn, cfg, tb2)
    ledger = load_ledger(conn)
    units, _cost, unmatched, _rep = _fund_summary(conn)
    assert units == D("30") and not unmatched
    rows = realized_gains(ledger, FY, PAN).rows
    assert sum((r.units for r in rows), D(0)) == D("120")
    assert sum((r.gain for r in rows), D(0)) == D("580.00")
    _app_import(conn, cfg, cas2)
    ledger2 = load_ledger(conn)
    broker = next(a.id for a in ledger2.accounts.values() if a.institution == "Zerodha")
    folio = next(a.id for a in ledger2.accounts.values() if a.kind == "mf_folio")
    inst = next(i.id for i in ledger2.instruments.values() if i.isin == SUMMARY_ISIN)
    assert account_links(ledger2).folio_of(broker, inst) == folio
    assert not account_links(ledger2).folio_choice_blocked(broker, inst)
    units2, _cost2, unmatched2, _rep2 = _fund_summary(conn)
    assert units2 == D("35") and not unmatched2, (units2, unmatched2)
    rows2 = realized_gains(ledger2, FY, PAN).rows
    assert sum((r.units for r in rows2), D(0)) == D("120")
    assert sum((r.gain for r in rows2), D(0)) == D("580.00")
    conn.close()


def test_archive_duplicate_link_id_has_its_own_reason(tmp_path: Path):
    w, broker, _b2, folio, inst = _world_three_accounts_local(tmp_path / "dup")
    demat = w.account(PAN_A, "D001")
    with write_tx(w.conn):
        w.conn.execute(
            "UPDATE accounts SET kind = 'demat', institution = 'CDSL', external_id = 'D001' WHERE id = ?",
            (demat,),
        )
    set_account_link(w.conn, broker, demat)
    set_account_link(w.conn, broker, folio, instrument_id=inst)
    archive = export_ledger_archive(w.conn)
    w.conn.close()
    zin = zipfile.ZipFile(io.BytesIO(archive))
    out = io.BytesIO()
    zout = zipfile.ZipFile(out, "w")
    for name in zin.namelist():
        data = zin.read(name)
        if name == "account_links.csv":
            rows = list(csv.reader(io.StringIO(data.decode())))
            rows[2][rows[0].index("id")] = rows[1][rows[0].index("id")]
            buf = io.StringIO()
            csv.writer(buf).writerows(rows)
            data = buf.getvalue().encode()
        zout.writestr(name, data)
    zout.close()
    cfg2, conn2 = setup(tmp_path / "dup_dst")
    with pytest.raises(IngestionError, match="account link id is repeated"):
        preview_import(conn2, out.getvalue(), "bad.zip")
    assert conn2.execute("SELECT count(*) FROM account_links").fetchone()[0] == 0
    conn2.close()


def test_parse_trade_time_table():
    from chavanni.core.ledger.settlement import parse_trade_time_key, parse_trade_time_seconds

    cases = {
        "09:30": 34200,
        "9:30": 34200,
        "9.30": 34200,
        "09:30:45": 34245,
        "9.30.45": 34245,
        "093045": 34245,
        "093045.5": None,  # fractions need a colon/dot clock, not digits glued to a date
        "09:30:00.5": 34200.5,
        "09:30:00,25": 34200.25,
        "9:30 am": 34200,
        "9:30 a.m.": 34200,
        "9:30 AM": 34200,
        "2:30 p.m.": 52200,
        "2:30 pm": 52200,
        "14:30:00": 52200,
        "2024-01-10T09:30:00": 34200,
        "2024-01-10 09:30:00": 34200,
        "2024-01-10T09:30:00+05:30": 34200,
        "2024-01-10T04:00:00Z": 34200,
        "10.01.2024 14:30:00": 52200,
        "10/01/2024 2:30 p.m.": 52200,
        "10-01-2024 02:30 PM": 52200,
        "2024.01.10 14:30": 52200,
        "10 Jan 2024 2:30 pm": 52200,
        "10-Jan-2024 09:30:00": 34200,
        "10-Jan-24 9:30 AM": 34200,
        "10 January 2024, 14:30": 52200,
        "10JAN2024 14:30:00": 52200,
        "Jan 10, 2024 2:30 PM": 52200,
        "Wed, 10 Jan 2024 09:30:00": 34200,
        "Wed Jan 10 09:30:00 2024": 34200,
        "Wed Jan 10 09:30:00 IST 2024": 34200,
        "10 Jan 2024 09:30:00 IST": 34200,
        "10 Jan 2024 09:30:00 +0530": 34200,
        "10-01-2024 09:30:00 +05:30": 34200,
        "10-01-2024 04:00:00 UTC": 34200,
        "10-01-2024 20:00:00 GMT+0000": 5400,
        "10-01-2024 2:30 pm (IST)": 52200,
        "2024 Jan 10 09:30": 34200,
        "Trade 12345": None,
        "09:30:00 14:30:00": None,
        "10-Jan-2024": None,
        "10.01.2024": None,
        "2024-01-10": None,
        "14:30:00 extra": None,
        "10.01.2024 14:30:00 extra": None,
        "25:00:00": None,
        "09:61:00": None,
        "13:00 p.m.": None,
        "00:30 a.m.": None,
    }
    for text, expected_seconds in cases.items():
        key = parse_trade_time_key(text)
        seconds = parse_trade_time_seconds(text)
        if expected_seconds is None:
            assert key is None and seconds is None, text
        elif expected_seconds == int(expected_seconds):
            assert seconds == int(expected_seconds), (text, seconds)
            assert key == int(expected_seconds) * 1_000_000, (text, key)
        else:
            assert key == int(expected_seconds * 1_000_000), (text, key)


def test_summary_known_cost_survives_numberless_cdsl_every_order(tmp_path: Path):
    from chavanni.core.ledger.engine import compute_holdings
    from tests.support.statement_import_helpers import import_file as fix_import
    from tests.support.statement_import_helpers import mf_pseudo_cas
    from tests.support.statement_import_helpers import setup as fix_setup

    specs = [
        cas_spec(
            "summary-known",
            summary_cas_model(
                "2025-03-31",
                [{"folio": "12345678/90", "schemes": [{"close": 100, "cost": 1200}]}],
            ),
        ),
        cas_spec("cdsl-numberless", mf_pseudo_cas("2025-03-31", None, 100)),
    ]
    for order in itertools.permutations(range(len(specs))):
        directory = tmp_path / ("order-" + "".join(str(i) for i in order))
        cfg, conn = fix_setup(directory)
        for idx in order:
            fix_import(conn, cfg, specs[idx])
        ledger = load_ledger(conn, as_of=date(2026, 12, 18))
        holdings = compute_holdings(ledger, replay_lots(ledger))
        fund = next(h for h in holdings if h.isin == SUMMARY_ISIN)
        assert fund.units == D("100"), (order, fund.units)
        assert fund.cost_known and fund.cost_basis == D("1200"), (order, fund.cost_basis)
        conn.close()


def test_month_name_times_keep_the_order_of_same_day_purchases(tmp_path: Path) -> None:
    """Order ids don't follow the time here; the 09:30 purchase at 200 is sold first."""
    from tests.ledger.test_folio_links_choices import def_timed_raw

    isin = "INE002A01018"
    sale = ("RELIANCE", isin, "2024-03-01", "NSE", "sell", "10", "300.00", "S1", "1", "2024-03-01T10:00:00")
    for n, (early, late) in enumerate(
        [
            ("10-Jan-2024 09:30:00", "10-Jan-2024 14:00:00"),
            ("10 Jan 2024 09:30:00", "10 Jan 2024 14:00:00"),
            ("10-Jan-24 9:30 AM", "10-Jan-24 2:00 PM"),
            ("Wed 10 Jan 2024 09:30:00 IST", "Wed 10 Jan 2024 14:00:00 IST"),
            ("10-01-2024 09:30:00 +05:30", "10-01-2024 14:00:00 +05:30"),
        ]
    ):
        buys = [
            ("RELIANCE", isin, "2024-01-10", "NSE", "buy", "10", "200.00", "", "1700000000100", early),
            ("RELIANCE", isin, "2024-01-10", "NSE", "buy", "10", "100.00", "", "1100000000900", late),
        ]
        for rows in (buys, buys[::-1]):
            cfg, conn = setup(tmp_path / f"{n}-{rows[0] is buys[0]}")
            _app_import(conn, cfg, {"raw": def_timed_raw([*rows, sale]), "name": "tb.csv"})
            (row,) = realized_gains(load_ledger(conn), "2023-24", PAN).rows
            assert row.gain == D("1000.00")
            conn.close()


def test_surplus_over_the_chosen_folio_is_a_mismatch_in_both_orders(tmp_path: Path) -> None:
    """The statement lists the broker's purchase and closes at 60; the app has 110 units."""
    tradebook = {
        "raw": _tradebook_file([("FUNDX", SUMMARY_ISIN, "2025-06-02", "buy", "100", "10", "T1")]),
        "name": "tb.csv",
    }
    detailed = _detailed(
        [
            ("2025-06-02", TransactionType.PURCHASE, 100, 1000),
            ("2025-08-01", TransactionType.PURCHASE, 10, 120),
        ],
        close=60,
        statement="2025-12-31",
    )
    for n, files in enumerate(([tradebook, detailed], [detailed, tradebook])):
        cfg, conn = setup(tmp_path / str(n))
        for spec in files:
            _app_import(conn, cfg, spec)
        _choose(conn)
        ledger = load_ledger(conn)
        rows = [r for r in compute_reconcile(ledger) if r.isin == SUMMARY_ISIN]
        assert [(r.status, r.reported_units, r.computed_units) for r in rows] == [
            ("mismatch", D("60"), D("110"))
        ]
        health = build_data_health(ledger, conn, cfg, pan=PAN, today=TODAY)
        assert "units_mismatch" in {item["code"] for item in health["items"]}
        conn.close()


def test_the_latest_answer_counts_when_an_isin_change_joins_two_answers(tmp_path: Path) -> None:
    from chavanni.core.ledger.corporate_actions import create_action, delete_action, parse_draft
    from chavanni.core.ledger.isin_history import resolve_isin_id
    from tests.ledger.test_folio_links_choices import _world_three_accounts

    w, broker, _other, folio, inst = _world_three_accounts(tmp_path)
    w.event(folio, inst, "BUY", "2025-01-01", "100", "1000")
    w.event(broker, inst, "SELL", "2025-06-01", "30", "360")

    def change_isin() -> int:
        return create_action(
            w.conn,
            parse_draft(
                instrument_id=inst,
                action_kind="ISIN_CHANGE",
                ex_date="2025-06-15",
                new_isin="INF000Z01999",
            ),
        )

    def held() -> Decimal:
        return sum((lot.remaining_units for lot in replay_lots(load_ledger(w.conn)).open_lots), D(0))

    action = change_isin()
    set_account_link(w.conn, broker, folio, instrument_id=resolve_isin_id(w.conn, "INF000Z01999"))
    assert held() == D("70")
    delete_action(w.conn, action)
    set_account_link(w.conn, broker, None, target_kind="separate", instrument_id=inst)
    change_isin()
    assert held() == D("100")
    # The archive keeps which answer is the latest.
    archive = export_ledger_archive(w.conn)
    cfg, copy = setup(tmp_path / "copy")
    commit_import(copy, cfg, preview_import(copy, archive, "a.zip"), archive)
    restored = replay_lots(load_ledger(copy)).open_lots
    assert sum((lot.remaining_units for lot in restored), D(0)) == D("100")
    copy.close()
    w.conn.close()
