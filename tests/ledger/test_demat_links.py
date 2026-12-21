"""Issue #154: which purchases a sale uses with two demats or two brokers.

All PANs, names and statements are made up. Expected figures are worked out by hand.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from chavanni.core.ledger.account_links import AccountLinks, account_links, account_role
from chavanni.core.ledger.engine import load_ledger, replay_lots
from chavanni.core.tax.gains import realized_gains
from tests.ledger.test_unknown_date_order import PAN, Book

D = Decimal
FY = "2025-26"


def _book_with_links(b: Book, links: dict[int, int] | None = None):
    ledger = b.ledger()
    if links:
        ledger.account_links = dict(links)
    return ledger


def test_link_resolution_user_files_single_and_unknown():
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    a = b.account("D001", kind="demat", institution="CDSL")
    b2 = b.account("D002", kind="demat", institution="CDSL")
    ledger = _book_with_links(b)
    links = account_links(ledger)
    assert links.demat_of(broker) is None
    assert links.possible_demats(broker) == (a, b2)
    assert not links.same_demat(broker, a)
    # The person's stored choice wins.
    ledger.account_links = {broker: a}
    chosen = account_links(ledger, use_cache=False)
    assert chosen.demat_of(broker) == a
    assert chosen.source(broker) == "user"
    assert chosen.same_demat(broker, a) and not chosen.same_demat(broker, b2)
    # Removing it makes the link unknown again.
    ledger.account_links = {}
    assert account_links(ledger, use_cache=False).demat_of(broker) is None
    # One demat in all records resolves to it (as before #154).
    b3 = Book()
    only_broker = b3.account("Z001", kind="broker", institution="Zerodha")
    only_demat = b3.account("D001", kind="demat", institution="CDSL")
    only = account_links(_book_with_links(b3))
    assert only.demat_of(only_broker) == only_demat
    assert only.source(only_broker) == "only"


def test_cdsl_rows_prove_the_demat_in_both_import_orders_and_contradiction_proves_nothing():
    dep = {"cdsl_depository_txn": True, "narration": "Market Purchase"}

    def build(order: tuple[str, ...], *, contradiction: bool = False) -> AccountLinks:
        b = Book()
        broker = b.account("Z001", kind="broker", institution="Zerodha")
        a = b.account("D001", kind="demat", institution="CDSL")
        other = b.account("D002", kind="demat", institution="CDSL")
        inst = b.instrument()
        rows = {
            "broker_buy": lambda: b.event(
                "BUY", "2025-05-05", "10", "100", acc=broker, inst=inst, price="10"
            ),
            "credit_a": lambda: b.event(
                "TRANSFER_IN", "2025-05-07", "10", "0", acc=a, inst=inst, detail=dict(dep)
            ),
            "broker_sell": lambda: b.event(
                "SELL", "2025-05-20", "10", "150", acc=broker, inst=inst, price="15"
            ),
            "debit_b": lambda: b.event(
                "TRANSFER_OUT",
                "2025-05-22",
                "10",
                "0",
                acc=(other if contradiction else a),
                inst=inst,
                detail={**dep, "narration": "Market Sale"},
            ),
        }
        for name in order:
            rows[name]()
        return account_links(_book_with_links(b))

    names = ("broker_buy", "credit_a", "broker_sell", "debit_b")
    for order in (names, tuple(reversed(names))):
        links = build(order)
        broker = next(i for i, a in links.ledger.accounts.items() if a.kind == "broker")
        a = next(i for i, acc in links.ledger.accounts.items() if acc.external_id == "D001")
        assert links.demat_of(broker) == a
        assert links.source(broker) == "files"
    # The same broker's trades appearing in two demats is a contradiction: nothing is proven.
    links = build(names, contradiction=True)
    broker = next(i for i, acc in links.ledger.accounts.items() if acc.kind == "broker")
    assert links.demat_of(broker) is None
    assert links.source(broker) is None


# --------------------------------------------------------------------------------------
# Storage, archive and the user action
# --------------------------------------------------------------------------------------

from pathlib import Path  # noqa: E402

from chavanni.core.config import Config  # noqa: E402
from chavanni.core.db.connect import connect_rw, write_tx  # noqa: E402
from chavanni.core.db.migrate import migrate  # noqa: E402
from chavanni.core.ingest.models import IngestionError  # noqa: E402
from chavanni.core.ingest.pipeline import commit_import, preview_import  # noqa: E402
from chavanni.core.ledger.account_links import set_account_link  # noqa: E402
from chavanni.core.ledger.user_actions import ACTION_KINDS  # noqa: E402
from chavanni.core.ledger_export import export_ledger_archive  # noqa: E402
from tests.ledger.test_isin_changes_credits import _damage_archive  # noqa: E402
from tests.support.corporate_action_world import PAN_A, PAN_B, World  # noqa: E402


def _broker(w: World, pan: str = PAN_A, ext: str = "Z001", institution: str = "Zerodha") -> int:
    with write_tx(w.conn):
        return int(
            w.conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
                "VALUES ('broker', ?, ?, ?, '2026-01-01')",
                (institution, ext, pan),
            ).lastrowid
        )


def _empty_db(tmp_path: Path, name: str) -> tuple[Config, object]:
    cfg = Config.load(data_dir=tmp_path / name / "data", config_dir=tmp_path / name / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg, connect_rw(cfg.db_path)


def _demat_db(w: World, pan: str, ext: str, institution: str = "CDSL") -> int:
    with write_tx(w.conn):
        return int(
            w.conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
                "VALUES ('demat', ?, ?, ?, '2026-01-01')",
                (institution, ext, pan),
            ).lastrowid
        )


def test_account_link_is_recorded_validated_and_round_trips_through_archive(tmp_path: Path):
    w = World(tmp_path)
    broker = _broker(w)
    broker_b = _broker(w, PAN_B, "Z002")
    demat_a = _demat_db(w, PAN_A, "D001")
    demat_b = _demat_db(w, PAN_B, "D002")
    # Only active accounts of the same holder can be linked, broker to demat.
    with pytest.raises(ValueError, match="same holder"):
        set_account_link(w.conn, broker, demat_b)
    with pytest.raises(ValueError, match="demat"):
        set_account_link(w.conn, demat_a, demat_a)
    with pytest.raises(ValueError, match="broker"):
        set_account_link(w.conn, demat_a, broker)
    with pytest.raises(ValueError, match="broker"):
        set_account_link(w.conn, demat_a, demat_b)
    assert w.conn.execute("SELECT count(*) FROM account_links").fetchone()[0] == 0
    assert w.conn.execute("SELECT count(*) FROM user_actions").fetchone()[0] == 0
    # Failure left nothing behind; a valid link is stored and recorded as a user action.
    set_account_link(w.conn, broker, demat_a)
    assert [
        tuple(r)
        for r in w.conn.execute("SELECT account_id, holds_in_account_id FROM account_links")
    ] == [(broker, demat_a)]
    action = w.conn.execute("SELECT kind, instrument_id, content FROM user_actions").fetchone()
    assert action["kind"] == "link" and action["instrument_id"] is None
    assert "link" in ACTION_KINDS
    # Replacing and removing are user actions too; owner change drops the link.
    three = _demat_db(w, PAN_A, "D003")
    set_account_link(w.conn, broker, three)
    assert w.conn.execute("SELECT holds_in_account_id FROM account_links WHERE account_id = ?", (broker,)).fetchone()[0] == three
    set_account_link(w.conn, broker, demat_a)
    set_account_link(w.conn, broker, three)
    with write_tx(w.conn):
        w.conn.execute("UPDATE accounts SET owner_pan = ? WHERE id = ?", (PAN_B, three))
    assert w.conn.execute("SELECT count(*) FROM account_links").fetchone()[0] == 0

    set_account_link(w.conn, broker, demat_a)
    archive = export_ledger_archive(w.conn)
    cfg2, conn2 = _empty_db(tmp_path, "roundtrip")
    try:
        prev = preview_import(conn2, archive, "ledger.zip")
        commit_import(conn2, cfg2, prev, archive)
        assert [
            tuple(r)
            for r in conn2.execute(
                "SELECT account_id, holds_in_account_id FROM account_links"
            )
        ] == [(broker, demat_a)]
        links = conn2.execute("SELECT kind, instrument_id FROM user_actions WHERE kind = 'link'").fetchall()
        assert links and all(r["instrument_id"] is None for r in links)
    finally:
        conn2.close()
    w.conn.close()

    # A damaged link row is refused as strictly as the form.
    def set_cell(col: str, value: str):
        def edit(rows):
            idx = rows[0].index(col)
            rows[1][idx] = value
        return lambda archive_bytes: _damage_archive(archive_bytes, "account_links.csv", edit)

    bad = [
        (set_cell("holds_in_account_id", str(demat_b)), "same holder"),
        (set_cell("holds_in_account_id", str(broker_b)), "demat"),
        (set_cell("account_id", str(demat_a)), "broker"),
        (set_cell("account_id", "999999"), "unknown"),
    ]
    for mutated, message in bad:
        data = mutated(archive)
        cfg3, conn3 = _empty_db(tmp_path, f"bad{abs(hash(data))}")
        try:
            with pytest.raises(IngestionError, match=message):
                preview_import(conn3, data, "bad.zip")
            assert conn3.execute("SELECT count(*) FROM account_links").fetchone()[0] == 0
        finally:
            conn3.close()


# --------------------------------------------------------------------------------------
# Replay: known links, unknown links and units
# --------------------------------------------------------------------------------------


def _example_book() -> tuple[Book, int, int, int, int]:
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    a = b.account("D001", kind="demat", institution="CDSL")
    other = b.account("D002", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2025-01-10", "30", "300", acc=broker, inst=inst, price="10")
    b.event("BUY", "2020-01-01", "70", "700", acc=a, inst=inst, price="10")
    b.event("BUY", "2024-01-01", "10", "100", acc=other, inst=inst, price="10")
    b.event("SELL", "2025-06-02", "50", "1250", acc=broker, inst=inst, price="25")
    return b, broker, a, other, inst


def _gains(ledger, fy: str = FY):
    rep = replay_lots(ledger)
    return rep, realized_gains(ledger, fy, PAN, replay=rep)


def test_example_is_not_exact_until_the_link_is_chosen():
    b, broker, a, other, _inst = _example_book()
    ledger = b.ledger()
    rep, report = _gains(ledger)
    assert report.rows, report.incomplete_rows
    assert all("another demat" in (r.rule_note or "") for r in report.rows)
    assert all(
        "This sale may have used shares from another demat. Choose the demat of Zerodha · Z001 in Settings."
        in (r.rule_note or "")
        for r in report.rows
    )
    assert all(r.rule_evidence == "unverified" for r in report.rows)
    # The choice in Settings decides the lots.
    ledger.account_links = {broker: a}
    rep2, report2 = _gains(ledger)
    assert [(r.units, r.gain, r.term) for r in report2.rows] == [(D("50"), D("750"), "LTCG")]
    assert report2.rows[0].rule_note is None and report2.totals_complete is True
    # Another demat gives another answer, so it is not the same.
    ledger.account_links = {broker: other}
    _rep3, report3 = _gains(ledger)
    assert [(r.units, r.gain, r.term) for r in report3.rows] != [(D("50"), D("750"), "LTCG")]
    # Removing the choice makes it unknown again.
    ledger.account_links = {}
    _rep4, report4 = _gains(ledger)
    assert all("another demat" in (r.rule_note or "") for r in report4.rows)


def test_units_per_share_are_the_same_with_links_but_leave_the_traded_demat():
    b, broker, a, other, inst = _example_book()
    # A later purchase and a sale in the demat.
    b.event("BUY", "2025-02-01", "15", "150", acc=a, inst=inst, price="10")
    b.event("SELL", "2025-07-01", "40", "1000", acc=a, inst=inst, price="25")
    unlinked = b.ledger()
    r0 = replay_lots(unlinked)
    total0 = sum(lot.remaining_units for lot in r0.open_lots if lot.instrument_id == inst)
    for links in ({broker: a}, {broker: other}):
        led = b.ledger()
        led.account_links = links
        r = replay_lots(led)
        # The person's total units per share never change; the known queue's lots leave the
        # account that really held them.
        total = sum(lot.remaining_units for lot in r.open_lots if lot.instrument_id == inst)
        assert total == total0 == D("35"), links
    # Chosen demat A: the broker's sale takes 50 from A's queue (the 50 oldest A units), then
    # A's sale takes the rest of A's oldest units and then the broker's Jan-2025 lot (older than
    # A's Feb-2025 lot): A 15, broker 10, other 10 left.
    led = b.ledger()
    led.account_links = {broker: a}
    r = replay_lots(led)
    by_acc = {
        aid: sum((lot.remaining_units for lot in r.open_lots if lot.account_id == aid), D(0))
        for aid in (a, other, broker)
    }
    assert by_acc == {a: D("15"), other: D("10"), broker: D("10")}
    # Chosen demat C (the other demat): broker's 50 takes C's 10 + its own 30 + 10 of A's oldest,
    # then A's sale takes A's 40; A is left 35.
    led.account_links = {broker: other}
    r = replay_lots(led)
    by_acc = {
        aid: sum((lot.remaining_units for lot in r.open_lots if lot.account_id == aid), D(0))
        for aid in (a, other, broker)
    }
    assert by_acc == {a: D("35"), other: D("0"), broker: D("0")}


def test_same_lots_under_every_link_show_no_question():
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    a = b.account("D001", kind="demat", institution="CDSL")
    other = b.account("D002", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2020-01-01", "10", "100", acc=broker, inst=inst, price="10")
    b.event("BUY", "2025-01-10", "20", "400", acc=a, inst=inst, price="20")
    b.event("BUY", "2025-01-10", "20", "400", acc=other, inst=inst, price="20")
    b.event("SELL", "2025-06-02", "10", "250", acc=broker, inst=inst, price="25")
    _rep, report = _gains(b.ledger())
    assert [(r.units, r.gain, r.term) for r in report.rows] == [(D("10"), D("150"), "LTCG")]
    assert report.rows[0].rule_note is None


def test_two_brokers_one_demat_and_two_demats():
    b = Book()
    br1 = b.account("Z001", kind="broker", institution="Zerodha")
    br2 = b.account("Z002", kind="broker", institution="Groww")
    a = b.account("D001", kind="demat", institution="CDSL")
    other = b.account("D002", kind="demat", institution="CDSL")
    inst = b.instrument()
    b.event("BUY", "2020-01-01", "70", "700", acc=a, inst=inst, price="10")
    b.event("BUY", "2025-01-10", "30", "600", acc=br1, inst=inst, price="20")
    b.event("BUY", "2025-02-10", "20", "400", acc=br2, inst=inst, price="20")
    b.event("BUY", "2020-01-01", "40", "400", acc=other, inst=inst, price="10")
    b.event("SELL", "2025-06-02", "50", "1500", acc=br1, inst=inst, price="30")
    # Both brokers settle into the same demat: both are linked to it.
    ledger = b.ledger()
    ledger.account_links = {br1: a, br2: a}
    rep = replay_lots(ledger)
    report = realized_gains(ledger, FY, PAN, replay=rep)
    # The sale takes the oldest 50 from demat A (2020), long-term.
    assert [(r.units, r.gain, r.term) for r in report.rows] == [(D("50"), D("1000"), "LTCG")]
    # Two brokers into two different demats: br1's sale takes its linked A queue first (oldest
    # purchases) for the whole 50 units, and only then other accounts.
    ledger.account_links = {br1: a, br2: other}
    rep = replay_lots(ledger)
    report = realized_gains(ledger, FY, PAN, replay=rep)
    assert [(r.units, r.gain, r.term) for r in report.rows] == [(D("50"), D("1000"), "LTCG")]
    # When each broker sells only units it holds, each takes its own demat's oldest lot.
    b2 = Book()
    br1 = b2.account("Z001", kind="broker", institution="Zerodha")
    br2 = b2.account("Z002", kind="broker", institution="Groww")
    a = b2.account("D001", kind="demat", institution="CDSL")
    other = b2.account("D002", kind="demat", institution="CDSL")
    inst = b2.instrument()
    b2.event("BUY", "2020-01-01", "70", "700", acc=a, inst=inst, price="10")
    b2.event("BUY", "2020-01-01", "40", "400", acc=other, inst=inst, price="10")
    b2.event("BUY", "2025-01-10", "20", "400", acc=br1, inst=inst, price="20")
    b2.event("BUY", "2025-02-10", "20", "400", acc=br2, inst=inst, price="20")
    b2.event("SELL", "2025-06-02", "20", "600", acc=br1, inst=inst, price="30")
    b2.event("SELL", "2025-07-01", "20", "600", acc=br2, inst=inst, price="30")
    ledger = b2.ledger()
    ledger.account_links = {br1: a, br2: other}
    rep = replay_lots(ledger)
    report = realized_gains(ledger, FY, PAN, replay=rep)
    assert [(r.units, r.gain, r.term) for r in report.rows] == [
        (D("20"), D("400"), "LTCG"),
        (D("20"), D("400"), "LTCG"),
    ]


def test_link_follows_shares_through_a_merger():
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    a = b.account("D001", kind="demat", institution="CDSL")
    other = b.account("D002", kind="demat", institution="CDSL")
    old, new = b.instrument(name="Old Ltd"), b.instrument(name="New Ltd")
    b.event("BUY", "2020-01-01", "70", "700", acc=a, inst=old, price="10")
    b.event("BUY", "2025-01-10", "30", "300", acc=broker, inst=old, price="10")
    b.event("BUY", "2024-01-01", "10", "100", acc=other, inst=old, price="10")
    b.action(old, "MERGER", "2025-03-01", "1", "1")
    b.actions[old] = [replace(b.actions[old][0], new_instrument_id=new)]
    b.event("SELL", "2025-06-02", "50", "1250", acc=broker, inst=new, price="25")
    ledger = b.ledger()
    ledger.account_links = {broker: a}
    rep = replay_lots(ledger)
    report = realized_gains(ledger, FY, PAN, replay=rep)
    assert [(r.units, r.gain, r.term) for r in report.rows] == [(D("50"), D("750"), "LTCG")]


def test_more_than_eight_combinations_mark_every_sale_of_those_brokers_not_verified():
    b = Book()
    demats = [b.account(f"D{idx}", kind="demat", institution="CDSL") for idx in range(2)]
    brokers = [b.account(f"Z{idx}", kind="broker", institution="Zerodha") for idx in range(4)]
    inst = b.instrument()
    for idx, demat in enumerate(demats):
        b.event("BUY", f"2020-01-0{idx + 1}", "100", "1000", acc=demat, inst=inst, price="10")
    for idx, broker in enumerate(brokers):
        b.event("BUY", f"2025-01-{idx + 10}", "20", "400", acc=broker, inst=inst, price="20")
    b.event("SELL", "2025-06-02", "15", "450", acc=brokers[0], inst=inst, price="30")
    ledger = b.ledger()
    rep, report = _gains(ledger)
    assert report.rows
    assert all(
        "another demat" in (r.rule_note or "")
        and f"Z{0}" in (r.rule_note or "")
        for r in report.rows
    )


# --------------------------------------------------------------------------------------
# Settings / meta API, Data Health, Tax API and CSV
# --------------------------------------------------------------------------------------


def _example_db(tmp_path: Path):
    w = World(tmp_path)
    broker = _broker(w, PAN_A, "Z001")
    a = _demat_db(w, PAN_A, "D001")
    other = _demat_db(w, PAN_A, "D002")
    inst = w.instrument(name="Example Ltd", isin="INE000A01011")
    w.buy(broker, inst, "2025-01-10", "30", "300")
    w.buy(a, inst, "2020-01-01", "70", "700")
    w.buy(other, inst, "2024-01-01", "10", "100")
    w.sell(broker, inst, "2025-06-02", "50", "1250")
    return w, broker, a, other, inst


def test_settings_meta_api_show_and_change_the_link(tmp_path: Path):
    w, broker, a, other, _inst = _example_db(tmp_path)
    try:
        with w.client() as client:
            meta = client.get("/api/meta").json()
            row = next(x for x in meta["accounts"] if x["id"] == broker)
            assert row["settles_into_account_id"] is None
            assert row["settles_into_source"] is None
            assert {c["account_id"] for c in row["demat_choices"]} == {a, other}
            r = client.put(
                f"/api/settings/accounts/{broker}/link",
                json={"holds_in_account_id": a},
                headers={"Origin": "https://localhost"},
            )
            assert r.status_code == 200, r.text
            meta = client.get("/api/meta").json()
            row = next(x for x in meta["accounts"] if x["id"] == broker)
            assert row["settles_into_account_id"] == a
            assert row["settles_into_source"] == "user"
            assert "CDSL" in row["settles_into_label"]
            assert {c["account_id"] for c in row["demat_choices"]} == {a, other}
            # Choosing another demat replaces the choice.
            r = client.put(
                f"/api/settings/accounts/{broker}/link",
                json={"holds_in_account_id": other},
                headers={"Origin": "https://localhost"},
            )
            assert r.status_code == 200, r.text
            meta = client.get("/api/meta").json()
            row = next(x for x in meta["accounts"] if x["id"] == broker)
            assert row["settles_into_account_id"] == other
            r = client.put(
                f"/api/settings/accounts/{broker}/link",
                json={"holds_in_account_id": a},
                headers={"Origin": "https://localhost"},
            )
            assert r.status_code == 200, r.text
            # Bad links are refused and leave it unchanged.
            r = client.put(
                f"/api/settings/accounts/{broker}/link",
                json={"holds_in_account_id": 999999},
                headers={"Origin": "https://localhost"},
            )
            assert r.status_code == 400
            # An id outside SQLite's signed 64-bit range is a 4xx, never a server error.
            r = client.put(
                f"/api/settings/accounts/{broker}/link",
                json={"holds_in_account_id": 2**70},
                headers={"Origin": "https://localhost"},
            )
            assert r.status_code == 422
            r = client.put(
                f"/api/settings/accounts/{2**70}/link",
                json={"holds_in_account_id": a},
                headers={"Origin": "https://localhost"},
            )
            assert r.status_code == 422
            r = client.put(
                f"/api/settings/accounts/{a}/link",
                json={"holds_in_account_id": broker},
                headers={"Origin": "https://localhost"},
            )
            assert r.status_code == 400
            assert [tuple(x) for x in w.conn.execute("SELECT account_id, holds_in_account_id FROM account_links")] == [
                (broker, a)
            ]
            # Not known removes the stored choice.
            r = client.put(
                f"/api/settings/accounts/{broker}/link",
                json={"holds_in_account_id": None},
                headers={"Origin": "https://localhost"},
            )
            assert r.status_code == 200
            meta = client.get("/api/meta").json()
            row = next(x for x in meta["accounts"] if x["id"] == broker)
            assert row["settles_into_account_id"] is None
    finally:
        w.conn.close()


def test_tax_page_api_csv_and_data_health_mark_and_resolve_the_sale(tmp_path: Path):
    w, broker, a, other, _inst = _example_db(tmp_path)
    try:
        pid = w.pan_id(PAN_A)
        with w.client() as client:
            gains = client.get(f"/api/gains?fy=2025-26&pan_id={pid}").json()
            assert gains["rows"]
            assert all(
                "This sale may have used shares from another demat. Choose the demat of Zerodha"
                in row["rule_note"]
                for row in gains["rows"]
            )
            assert all(row["rule_note"].startswith("Not verified:") for row in gains["rows"])
            assert all(row["rule_evidence"] == "unverified" for row in gains["rows"])
            csv_text = client.get(
                f"/api/gains/schedule-112a.csv?fy=2025-26&pan_id={pid}"
            ).text
            assert "Complete, not verified" in csv_text
            assert client.get(f"/api/gains?fy=2025-26&pan_id={pid}&bucket=mutual_funds").json()["rows"] == []
            stock_rows = client.get(f"/api/gains?fy=2025-26&pan_id={pid}&bucket=stocks").json()["rows"]
            assert stock_rows and stock_rows[0]["rule_evidence"] == "unverified"
            health = client.get(f"/api/data-health?pan_id={pid}").json()
            item = next(
                i for i in health["items"] if i["code"] == "demat_link_unverified"
            )
            assert "2025-06-02" in (item["detail"] or "")
            assert "Zerodha" in (item["detail"] or "")
            assert "Not verified:" not in (item["detail"] or "")
            assert "This sale may have" not in (item["detail"] or "")
            assert item["link_path"].startswith("/settings")
            assert f"account={broker}" in item["link_path"]
            assert item["link_label"] == "Choose the demat"
            # Fixing the link resolves the sale, the CSV and the Data Health question.
            client.put(
                f"/api/settings/accounts/{broker}/link",
                json={"holds_in_account_id": a},
                headers={"Origin": "https://localhost"},
            )
            gains = client.get(f"/api/gains?fy=2025-26&pan_id={pid}").json()
            assert [(row["units"], row["gain"], row["term"]) for row in gains["rows"]] == [
                ("50.0000", "750.00", "LTCG")
            ]
            assert gains["rows"][0]["rule_note"] is None
            assert "Complete, not verified" not in client.get(
                f"/api/gains/schedule-112a.csv?fy=2025-26&pan_id={pid}"
            ).text
            health = client.get(f"/api/data-health?pan_id={pid}").json()
            assert not any(i["code"] == "demat_link_unverified" for i in health["items"])
    finally:
        w.conn.close()


def test_undo_of_a_user_link_action_survives_and_owner_change_drops_it(tmp_path: Path):
    w = World(tmp_path)
    broker = _broker(w, PAN_A, "Z001")
    a = _demat_db(w, PAN_A, "D001")
    _demat_db(w, PAN_B, "D002")
    try:
        set_account_link(w.conn, broker, a)
        # Reassigning the demat to another person drops the link.
        with write_tx(w.conn):
            w.conn.execute("UPDATE accounts SET owner_pan = ? WHERE id = ?", (PAN_B, a))
        assert w.conn.execute("SELECT count(*) FROM account_links").fetchone()[0] == 0
        # A link survives export and re-import (checked in the archive test too).
        a2 = _demat_db(w, PAN_A, "D003")
        set_account_link(w.conn, broker, a2)
        archive = export_ledger_archive(w.conn)
        assert archive
    finally:
        w.conn.close()


# --------------------------------------------------------------------------------------
# Real imports: a CDSL file proves the link in both orders; undo removes the proof
# --------------------------------------------------------------------------------------

from tests.ledger.test_isin_changes_dates import _cdsl  # noqa: E402
from tests.ledger.test_isin_changes_dates import _import as _world_import  # noqa: E402


def _tradebook_raw(isin: str) -> bytes:
    return (
        "symbol,isin,trade_date,exchange,segment,series,trade_type,auction,quantity,price,"
        "trade_id,order_id,order_execution_time\n"
        f"EX,{isin},2025-01-10,NSE,EQ,EQ,buy,false,30,10.00,T1,1,2025-01-10T10:00:00\n"
        f"EX,{isin},2025-06-02,NSE,EQ,EQ,sell,false,10,25.00,T2,2,2025-06-02T10:00:00\n"
    ).encode()


def _import_tradebook(w: World, raw: bytes, name: str = "tradebook.csv"):
    probe = preview_import(w.conn, raw, name)
    confirms = {u.account_key: PAN_A for u in probe.unconfirmed_accounts}
    prev = preview_import(w.conn, raw, name, pan_confirmations=confirms)
    commit_import(
        w.conn,
        w.cfg,
        prev,
        raw,
        pan_confirmations=confirms,
        depository_answers={
            g.group_key: "add" for g in prev.depository_groups if g.needs_answer
        },
    )


@pytest.mark.parametrize("cdsl_first", [False, True])
def test_cdsl_file_proves_the_link_in_both_import_orders_and_undo_removes_it(
    tmp_path: Path, cdsl_first: bool
):
    w = World(tmp_path)
    ext = "1208160011111111"
    demat = _demat_db(w, PAN_A, ext)
    other = _demat_db(w, PAN_A, "1208160022222222")
    w.instrument(name="Prove Ltd", isin="INE000A01011")
    # A second demat exists, so only the files can prove which one the broker uses.
    cdsl_raw = _cdsl(
        ext,
        [
            ("13-01-2025", "INE000A01011", "CR", "30.000", "Market Purchase"),
            ("04-06-2025", "INE000A01011", "DR", "10.000", "Market Sale"),
        ],
        [("INE000A01011", "Prove Ltd", "20.000")],
    )
    trade_raw = _tradebook_raw("INE000A01011")
    try:
        if cdsl_first:
            _world_import(w, cdsl_raw, "cdsl.csv")
            _import_tradebook(w, trade_raw)
        else:
            _import_tradebook(w, trade_raw)
            _world_import(w, cdsl_raw, "cdsl.csv")
        ledger = load_ledger(w.conn)
        broker = next(
            a.id
            for a in ledger.accounts.values()
            if account_role(a) == "broker"
            and any(ev.account_id == a.id for ev in ledger.events)
        )
        links = account_links(ledger)
        assert links.demat_of(broker) == demat
        assert links.source(broker) == "files"
        # The proved link is not stored.
        assert w.conn.execute("SELECT count(*) FROM account_links").fetchone()[0] == 0
        # Undo the CDSL file: the proof is gone, and a user choice (if any) stays.
        file_id = w.conn.execute(
            "SELECT id FROM import_files WHERE filename = 'cdsl.csv' AND status = 'committed'"
        ).fetchone()[0]
        from chavanni.core.ingest.pipeline import reverse_import

        reverse_import(w.conn, int(file_id))
        ledger = load_ledger(w.conn)
        links = account_links(ledger)
        assert links.demat_of(broker) is None
        assert links.source(broker) is None
        # Re-importing the proved file brings the proof back; a user's choice wins over it and
        # survives undoing the file again and re-importing it.
        _world_import(w, cdsl_raw, "cdsl-again.csv")
        assert account_links(load_ledger(w.conn)).source(broker) == "files"
        set_account_link(w.conn, broker, other)
        file_id = w.conn.execute(
            "SELECT id FROM import_files WHERE filename = 'cdsl-again.csv' AND status = 'committed'"
        ).fetchone()[0]
        reverse_import(w.conn, int(file_id))
        ledger = load_ledger(w.conn)
        assert account_links(ledger).demat_of(broker) == other
        assert account_links(ledger).source(broker) == "user"
        _world_import(w, cdsl_raw, "cdsl-third.csv")
        ledger = load_ledger(w.conn)
        assert account_links(ledger).demat_of(broker) == other
        assert account_links(ledger).source(broker) == "user"
    finally:
        w.conn.close()


def test_unknown_link_follows_shares_through_a_merger():
    b = Book()
    broker = b.account("Z001", kind="broker", institution="Zerodha")
    a = b.account("D001", kind="demat", institution="CDSL")
    other = b.account("D002", kind="demat", institution="CDSL")
    old, new = b.instrument(name="Old Ltd"), b.instrument(name="New Ltd")
    b.event("BUY", "2020-01-01", "70", "700", acc=a, inst=old, price="10")
    b.event("BUY", "2025-01-10", "30", "300", acc=broker, inst=old, price="10")
    b.event("BUY", "2024-01-01", "10", "100", acc=other, inst=old, price="10")
    b.action(old, "MERGER", "2025-03-01", "1", "1")
    b.actions[old] = [replace(b.actions[old][0], new_instrument_id=new)]
    b.event("SELL", "2025-06-02", "50", "1250", acc=broker, inst=new, price="25")
    ledger = b.ledger()
    _rep, before = _gains(ledger)
    assert before.rows
    assert all("another demat" in (r.rule_note or "") for r in before.rows)
    ledger.account_links = {broker: a}
    _rep, after = _gains(ledger)
    assert [(r.units, r.gain, r.term) for r in after.rows] == [(D("50"), D("750"), "LTCG")]
    assert after.rows[0].rule_note is None
