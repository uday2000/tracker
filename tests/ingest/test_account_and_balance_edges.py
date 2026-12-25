"""Provident balances, withdrawals, account matching and statement edits. All PANs, names and statements are made up."""

from __future__ import annotations

import random
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

import tests.ingest.test_import_guidance as ig
from chavanni.core import clock
from chavanni.core.analytics.returns import twr_and_series
from chavanni.core.db.connect import write_tx
from chavanni.core.ledger.engine import compute_holdings, load_ledger, replay_lots

PAN = ig.PAN
D = Decimal


@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(2026, 12, 18, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)


def _insert_provident(
    conn,
    *,
    pan: str,
    kind: str,
    external_id: str,
    rows: list[tuple[str, str, int | str]],
    created_at: str = "2026-01-01",
) -> tuple[int, int]:
    if conn.execute("SELECT 1 FROM pans WHERE pan = ?", (pan,)).fetchone() is None:
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) "
            "VALUES (?, 'Me', 1, '2026-01-01')",
            (pan,),
        )
    acc = conn.execute(
        "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
        "VALUES (?, 'Made up', ?, ?, '2026-01-01')",
        (kind, external_id, pan),
    ).lastrowid
    inst = conn.execute(
        "INSERT INTO instruments (kind, name, metadata) VALUES (?, 'Provident fund', '{}')",
        (kind,),
    ).lastrowid
    for n, (event_type, day, amount) in enumerate(rows):
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
            "quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
            "VALUES (?, ?, ?, ?, '1', ?, ?, '0', 'manual', ?, '{}', ?)",
            (event_type, acc, inst, day, str(amount), str(amount), f"k{n}", created_at),
        )
    return int(acc), int(inst)


# --------------------------------------------------------------------------------------
# 1. EPF/PPF: a withdrawal after a stated balance counts from that balance.
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_provident_withdrawal_after_stated_balance_is_140_not_40(
    tmp_path: Path, kind: str
) -> None:
    cfg, conn = ig.setup(tmp_path)
    with write_tx(conn):
        _acc, inst = _insert_provident(
            conn,
            pan=PAN,
            kind=kind,
            external_id="P1",
            rows=[
                ("CONTRIBUTION", "2024-04-10", 100),
                ("VALUATION", "2025-03-31", 200),
                ("WITHDRAWAL", "2025-06-01", 60),
            ],
        )
    with ig.client_for(cfg, conn) as client:
        h = next(x for x in client.get("/api/holdings").json() if x["instrument_id"] == inst)
        assert D(h["market_value"]) == D("140")
        # The rows do not explain the stated 200, so what was paid in is still unknown.
        assert h["cost_basis"] is None and h["cost_known"] is False
        assert h["unrealized_gain"] is None
        assert "provident_invested_unknown" in h["quality_reasons"]

        ov = client.get("/api/overview").json()
        assert D(ov["net_worth"]) == D("140")
        # The stated 200 is not explained by the rows, so XIRR and TWR are unknown too.
        assert ov["xirr_pct"] is None and ov["xirr_excluded_count"] == 1

    # Historical dates: before the valuation, on the stated day and after the withdrawal.
    for as_of, want in (
        ("2024-04-11", D("100")),
        ("2025-03-31", D("200")),
        ("2025-06-02", D("140")),
    ):
        ledger = load_ledger(conn, as_of=date.fromisoformat(as_of))
        rows = compute_holdings(ledger, pan=PAN)
        assert D(rows[0].market_value) == want, as_of

    # The value history still uses the corrected balance: -100 on 2024-04-10, +60 on
    # 2025-06-01, +140 today; but the returns are left out while 100 of the stated 200 is
    # unexplained.
    ledger = load_ledger(conn, as_of=date(2026, 12, 18))
    from chavanni.core.analytics.returns import returns_left_out

    left = returns_left_out(ledger, pan=PAN)
    assert inst in left.xirr_ids and inst in left.twr_ids
    twr = twr_and_series(ledger, date(2024, 4, 10), date(2026, 12, 18), pan=PAN)
    assert twr.twr_pct is None
    for as_of, want in (
        ("2024-04-11", D("100")),
        ("2025-03-31", D("200")),
        ("2025-06-02", D("140")),
    ):
        h = next(h for h in compute_holdings(load_ledger(conn, as_of=date.fromisoformat(as_of)), pan=PAN))
        assert D(h.market_value) == want
    conn.close()


@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_provident_single_pan_and_family_scope_and_known_proportional_withdrawal(
    tmp_path: Path, kind: str
) -> None:
    cfg, conn = ig.setup(tmp_path)
    other = "QQQQQ1111Q"
    with write_tx(conn):
        _, main_inst = _insert_provident(
            conn,
            pan=PAN,
            kind=kind,
            external_id="P1",
            rows=[
                ("CONTRIBUTION", "2024-04-10", 100),
                ("INTEREST", "2025-03-31", 50),
                ("VALUATION", "2025-04-01", 150),
                ("WITHDRAWAL", "2025-06-01", 60),
            ],
        )
        _, other_inst = _insert_provident(
            conn,
            pan=other,
            kind=kind,
            external_id="P2",
            rows=[
                ("CONTRIBUTION", "2024-04-10", 200),
                ("INTEREST", "2025-03-31", 40),
                ("WITHDRAWAL", "2025-06-01", 120),
            ],
        )
    with ig.client_for(cfg, conn) as client:
        from chavanni.core.pans import pan_ids

        pan_id = pan_ids(conn)[PAN]
        h = next(
            x
            for x in client.get(f"/api/holdings?pan_id={pan_id}").json()
            if x["instrument_id"] == main_inst
        )
        # 150 + 50 interest? The rows explain the stated 150: 100 paid + 50 interest.
        assert D(h["market_value"]) == D("90")
        assert D(h["cost_basis"]) == D("60")  # 100 - 100*60/150
        assert D(h["unrealized_gain"]) == D("30")
        assert D(h["unrealized_gain_pct"]) == D("50.0")
        assert h["xirr_pct"] is not None

        family = client.get("/api/holdings").json()
        by_inst = {x["instrument_id"]: x for x in family}
        assert D(by_inst[main_inst]["market_value"]) == D("90")
        assert D(by_inst[other_inst]["market_value"]) == D("120")
        assert D(by_inst[other_inst]["cost_basis"]) == D("100")  # 200 - 200*120/240
        ov = client.get("/api/overview").json()
        assert D(ov["net_worth"]) == D("210")
        assert ov["xirr_pct"] is not None
    conn.close()


def _provident_calculator(
    rows: list[tuple[int, str, str, int]]
) -> tuple[Decimal, Decimal | None]:
    """A simple calculator of the stated rule for random EPF/PPF rows.

    `rows` is (entry order, event type, date, amount). Same-day order is date, then opening,
    contribution, interest, withdrawal, and the last entered valuation.
    """
    phase = {"CONTRIBUTION": 1, "OPENING_LOT": 0, "INTEREST": 2, "WITHDRAWAL": 3, "VALUATION": 4}
    ordered = sorted(
        rows,
        key=lambda r: (r[2], phase[r[1]], r[0] if r[1] == "VALUATION" else 0, r[0]),
    )
    row_balance = D("0")
    offset = D("0")
    invested = D("0")
    known = True
    for _order, event_type, _day, amount in ordered:
        a = D(amount)
        if event_type == "CONTRIBUTION":
            row_balance += a
            if known:
                invested += a
        elif event_type == "INTEREST":
            row_balance += a
        elif event_type == "WITHDRAWAL":
            before = row_balance + offset
            effective = a
            if a > 0:
                if a > before:
                    known = False
                    effective = max(D("0"), before)
                elif known and before > 0:
                    invested = max(D("0"), invested - invested * a / before)
            row_balance -= effective
        elif event_type == "VALUATION":
            offset = a - row_balance
            if offset != 0:
                known = False
    return row_balance + offset, (invested if known else None)


@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_seeded_random_provident_stated_balances_match_simple_calculator(
    tmp_path: Path, kind: str
) -> None:
    rng = random.Random(1384)
    for seq in range(8):
        cfg, conn = ig.setup(tmp_path / f"s{seq}")
        rows: list[tuple[str, str, int | str]] = []
        raw_rows: list[tuple[int, str, str, int]] = []
        used_days = set()
        for idx in range(rng.randint(10, 26)):
            # Mostly distinct days, with occasional same-day pairs (including two valuations).
            day = f"202{rng.choice([3, 4, 5])}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"
            event_type = rng.choice(
                ["CONTRIBUTION", "INTEREST", "WITHDRAWAL", "VALUATION", "VALUATION"]
            )
            if event_type != "VALUATION" and (day, event_type) in used_days:
                day = f"202{rng.choice([3, 4, 5])}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"
            used_days.add((day, event_type))
            amount = (
                rng.randint(1, 4000)
                if event_type == "VALUATION"
                else rng.randint(1, 600)
                if event_type in ("CONTRIBUTION", "WITHDRAWAL")
                else rng.randint(1, 200)
            )
            rows.append((event_type, day, amount))
            raw_rows.append((idx, event_type, day, amount))
        # Insert in a shuffled order: id is entry order, dates may be earlier than a valuation
        # already entered. The calculator sees the same entry order.
        order = list(range(len(rows)))
        rng.shuffle(order)
        rows = [rows[i] for i in order]
        raw_rows = [(pos, rows[pos][0], rows[pos][1], int(rows[pos][2])) for pos in range(len(rows))]
        with write_tx(conn):
            _, inst = _insert_provident(
                conn, pan=PAN, kind=kind, external_id="P1", rows=rows
            )
        want_value, want_cost = _provident_calculator(raw_rows)
        ledger = load_ledger(conn, as_of=date(2026, 12, 18))
        infos = compute_holdings(ledger, pan=PAN)
        if want_value <= 0:
            assert not infos
        else:
            (h,) = infos
            assert h.instrument_id == inst
            assert D(h.market_value) == want_value, (seq, rows)
            if want_cost is None:
                assert h.cost_basis is None and h.cost_known is False
            else:
                assert h.cost_known is True and D(h.cost_basis) == want_cost, (seq, rows)
        # Two stated balances on one day: the note names the last entered one.
        by_day: dict[str, list[int]] = {}
        for pos, event_type, day, amount in raw_rows:
            if event_type == "VALUATION":
                by_day.setdefault(day, []).append((pos, amount))
        notes = [h.quality_note or "" for h in infos]
        for day, vals in by_day.items():
            if len(vals) > 1:
                vals_ordered = sorted(vals, key=lambda x: x[0])
                winner = vals_ordered[-1][1]
                assert any(
                    day in note and str(winner) in note for note in notes
                ), (seq, day, vals, notes)
        conn.close()


# 2. Two stated balances on one day: the last entered or imported counts and the note says so.
def test_two_stated_balances_one_day_last_wins_and_note_says_which(
    tmp_path: Path,
) -> None:
    cfg, conn = ig.setup(tmp_path)
    with write_tx(conn):
        _, inst = _insert_provident(
            conn,
            pan=PAN,
            kind="ppf",
            external_id="P1",
            rows=[
                ("CONTRIBUTION", "2024-04-10", 100),
                ("VALUATION", "2025-03-31", 200),
                ("VALUATION", "2025-03-31", 250),
                ("WITHDRAWAL", "2025-06-01", 60),
            ],
        )
    with ig.client_for(cfg, conn) as client:
        h = next(x for x in client.get("/api/holdings").json() if x["instrument_id"] == inst)
        assert D(h["market_value"]) == D("190")
        note = h["quality_note"] or ""
        assert "2025-03-31" in note and "250" in note and "200" in note
        assert "counts" in note and "ignored" in note
        events = client.get("/api/events?limit=100").json()
        vals = [e for e in events if e["event_type"] == "VALUATION"]
        assert len(vals) == 2
        assert all("250" in e["quality_note"] and "counts" in e["quality_note"] for e in vals)
        assert all("250" in (e["quality"]["note"] or "") for e in vals)
    conn.close()


def test_stated_balance_order_is_the_same_after_undo_reread_and_archive(tmp_path: Path) -> None:
    from chavanni.core.ingest.pipeline import (
        commit_import,
        commit_reread_import,
        preview_import,
        reread_import_preview,
        reverse_import,
    )
    from chavanni.core.ledger_export import export_ledger_archive

    cfg, conn = ig.setup(tmp_path / "src")
    csv_header = (
        "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
    )
    raw = (
        csv_header
        + f"PPF-1,{PAN},ppf,,,PPF,CONTRIBUTION,2024-04-10,1,1,100,0\n"
        + f"PPF-1,{PAN},ppf,,,PPF,VALUATION,2025-03-31,1,200,200,0\n"
        + f"PPF-1,{PAN},ppf,,,PPF,VALUATION,2025-03-31,1,250,250,0\n"
    ).encode()
    prev = preview_import(conn, raw, "ppf.csv")
    res = commit_import(
        conn, cfg, prev, raw, pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts}
    )
    # Another import on the same instrument: undoing it keeps the order.
    other = (
        csv_header + f"PPF-1,{PAN},ppf,,,PPF,CONTRIBUTION,2025-06-01,1,10,10,0\n"
    ).encode()
    prev2 = preview_import(conn, other, "interest.csv")
    res2 = commit_import(
        conn, cfg, prev2, other, pan_confirmations={u.account_key: PAN for u in prev2.unconfirmed_accounts}
    )

    def value() -> Decimal:
        ledger = load_ledger(conn, as_of=date(2026, 12, 18))
        (h,) = compute_holdings(ledger, pan=PAN)
        return D(h.market_value)

    assert value() == D("260")  # 250 + 10 contribution
    reverse_import(conn, res2.import_file_id)
    assert value() == D("250")
    # Re-read the file holding both stated balances: still the second row that counts.
    preview, raw_bytes, context = reread_import_preview(conn, cfg, res.import_file_id)
    commit_reread_import(conn, cfg, preview, raw_bytes, context)
    assert value() == D("250")
    archive = export_ledger_archive(conn)
    src_conn = conn
    cfg2, dst_conn = ig.setup(tmp_path / "dst")
    prev_arc = preview_import(dst_conn, archive, "ledger.zip")
    commit_import(dst_conn, cfg2, prev_arc, archive)
    ledger = load_ledger(dst_conn, as_of=date(2026, 12, 18))
    (h,) = compute_holdings(ledger, pan=PAN)
    assert D(h.market_value) == D("250")
    assert "250" in (h.quality_note or "") and "200" in (h.quality_note or "")
    src_conn.close()
    dst_conn.close()


# --------------------------------------------------------------------------------------
# 4. Same-day purchase and outgoing move with the credit on a later day.
# --------------------------------------------------------------------------------------


def test_same_day_purchase_before_outgoing_move_credit_next_day() -> None:
    import tests.ledger.test_transfers_and_mergers as t130
    from chavanni.core.ledger.engine import replay_checkpoints

    b = t130.LedgerBook(as_of="2025-06-20")
    a = b.account("A", institution="CDSL")
    dest = b.account("B", institution="CDSL")
    inst = b.instrument("equity", "Moved Ltd", "INE040T01001")
    # The sender has no other units to give on the day it buys and sends.
    b.event("BUY", "2025-06-10", "10", "1000", acc=a, inst=inst, price="100")
    detail = {
        "cdsl_depository_txn": True,
        "description": "Off Market Transfer",
        "narration": "Off Market Transfer",
    }
    b.event(
        "TRANSFER_OUT",
        "2025-06-10",
        "10",
        "0",
        acc=a,
        inst=inst,
        detail=detail,
        source="cdsl_dpc9",
    )
    b.event(
        "TRANSFER_IN",
        "2025-06-11",
        "10",
        "0",
        acc=dest,
        inst=inst,
        detail={**detail, "cost_known": False, "acquired_known": False},
        source="cdsl_dpc9",
    )
    ledger = b.ledger()
    rep = replay_lots(ledger)
    assert not rep.unmatched_disposals
    (lot,) = rep.open_lots
    assert lot.account_id == dest and lot.remaining_units == D("10")
    assert lot.cost_known and lot.acquired_known and lot.remaining_cost == D("1000")
    # Units and lots on every day: 10 in the sender after the buy, then all 10 at the receiver.
    cps = replay_checkpoints(ledger, [date(2025, 6, 10), date(2025, 6, 11)])
    assert cps[(a, inst)][0][0] == D("0")
    assert cps[(dest, inst)][0][0] == D("0")
    assert cps[(a, inst)][1][0] == D("0")
    assert cps[(dest, inst)][1][0] == D("10")
    # A transfer whose sender has enough older units still consumes the oldest lots first.
    b2 = t130.LedgerBook(as_of="2025-06-20")
    a2 = b2.account("A2", institution="CDSL")
    d2 = b2.account("B2", institution="CDSL")
    inst2 = b2.instrument("equity", "Moved Two Ltd", "INE040T01002")
    b2.event("BUY", "2024-01-10", "10", "500", acc=a2, inst=inst2, price="50")
    b2.event("BUY", "2025-06-10", "10", "1000", acc=a2, inst=inst2, price="100")
    b2.event("TRANSFER_OUT", "2025-06-10", "10", "0", acc=a2, inst=inst2, detail=detail, source="cdsl_dpc9")
    b2.event(
        "TRANSFER_IN", "2025-06-11", "10", "0", acc=d2, inst=inst2,
        detail={**detail, "cost_known": False, "acquired_known": False}, source="cdsl_dpc9",
    )
    rep2 = replay_lots(b2.ledger())
    moved = [lot for lot in rep2.open_lots if lot.account_id == d2]
    left = [lot for lot in rep2.open_lots if lot.account_id == a2]
    assert [(lot.remaining_units, lot.acq_date) for lot in moved] == [(D("10"), date(2024, 1, 10))]
    assert [(lot.remaining_units, lot.acq_date) for lot in left] == [(D("10"), date(2025, 6, 10))]



# --------------------------------------------------------------------------------------


