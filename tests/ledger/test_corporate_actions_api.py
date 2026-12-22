"""List, edit, delete and preview corporate actions through the API (issue #25).

All PANs, names and account numbers are made up.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from chavanni.core import clock
from chavanni.core.db.connect import write_tx
from tests.support.corporate_action_world import PAN_A, PAN_B, World

TODAY = date(2026, 12, 10)
ORIGIN = {"Origin": "https://localhost"}
FY = "2026-27"


@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime.combine(TODAY, datetime.min.time(), tzinfo=UTC).replace(hour=6)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)


@pytest.fixture
def world(tmp_path: Path):
    w = World(tmp_path)
    yield w
    w.conn.close()


def _body(inst: int, **over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "instrument_id": inst,
        "action_kind": "BONUS",
        "ex_date": "2021-03-01",
        "ratio_num": "1",
        "ratio_den": "1",
    }
    body.update(over)
    return body


def _rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM corporate_actions ORDER BY id")]


def _dump(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
    """Every row of the tables a corporate action could touch (not sessions, which any request writes)."""
    out: list[tuple[Any, ...]] = []
    for table in ("corporate_actions", "ledger_events", "instruments", "accounts", "prices"):
        out.extend((table, *tuple(r)) for r in conn.execute(f"SELECT * FROM {table} ORDER BY 1"))  # noqa: S608
    return out


def _one_holder(world: World, qty: str = "100", amount: str = "50000") -> int:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2020-01-10", qty, amount)
    world.price(inst, "600")
    return inst


# ---------------------------------------------------------------------------------------
# Create and the refusals
# ---------------------------------------------------------------------------------------


def test_create_a_bonus_gives_whole_shares_and_lists_the_dropped_fraction(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2020-01-10", "15", "15000")
    world.price(inst, "600")
    with world.client() as client:
        r = client.post(
            "/api/corporate-actions",
            json=_body(inst, ratio_num="1", ratio_den="2", allotment_date="2021-03-05"),
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "saved"
        holding = next(h for h in client.get("/api/holdings").json() if h["instrument_id"] == inst)
        assert Decimal(holding["units"]) == 22
        detail = client.get(f"/api/holdings/{inst}").json()
        (ca,) = detail["corporate_actions"]
        assert ca["description"] == "Bonus: 1 new share for every 2 held"
        assert ca["status"] == "live" and ca["source"] == "manual"
        assert ca["source_label"] == "Entered by hand"
        assert ca["date_used"] == "allotment_date"
        assert "allotment date, 2021-03-05" in ca["date_used_note"]
        (effect,) = ca["effects"]
        assert effect["units_held"] == "15" and effect["credited_units"] == "7"
        assert effect["exact_units"] == "7.5" and effect["dropped_units"] == "0.5"
        assert "0.5 of a share" in effect["note"] and "not counted" in effect["note"]
        bonus_lot = next(lot for lot in detail["lots"] if lot["lot_id"] < 0)
        assert bonus_lot["acq_date"] == "2021-03-05"


def test_without_an_allotment_date_the_response_says_the_ex_date_was_used(world: World) -> None:
    inst = _one_holder(world)
    with world.client() as client:
        assert client.post("/api/corporate-actions", json=_body(inst), headers=ORIGIN).status_code == 200
        (ca,) = client.get(f"/api/holdings/{inst}").json()["corporate_actions"]
    assert ca["date_used"] == "ex_date"
    assert "No allotment date was entered" in ca["date_used_note"] and "2021-03-01" in ca["date_used_note"]


BAD_BODIES = [
    ({"ratio_num": "0"}, "new shares must be more than zero"),
    ({"ratio_den": "0"}, "shares held must be more than zero"),
    ({"action_kind": "SPLIT", "ratio_den": "0"}, "old shares must be more than zero"),
    ({"ratio_num": "-1"}, "positive number"),
    ({"ratio_num": "1001"}, "cannot be more than 1000"),
    ({"ratio_den": "100000000"}, "cannot be more than 1000"),
    ({"ratio_num": "1.23456"}, "at most 4 decimal places"),
    ({"ratio_num": "abc"}, "positive number"),
    ({"ratio_num": "1_0"}, "positive number"),
    ({"ratio_num": "NaN"}, "positive number"),
    ({"ratio_num": "Infinity"}, "positive number"),
    ({"ratio_num": ""}, "positive number"),
    ({"ex_date": "2027-01-01"}, "in the future"),
    ({"ex_date": "1989-12-31"}, "before 1990-01-01"),
    ({"ex_date": "2021-02-30"}, "not a real date"),
    ({"ex_date": "01/03/2021"}, "YYYY-MM-DD"),
    ({"ex_date": "20210301"}, "YYYY-MM-DD"),
    ({"allotment_date": "2021-02-28"}, "before the ex-date"),
    ({"allotment_date": "2027-01-10"}, "more than 30 days after today"),
    ({"allotment_date": "nonsense"}, "YYYY-MM-DD"),
    ({"action_kind": "SPLIT", "ratio_num": "5", "allotment_date": "2021-03-05"}, "bonus only"),
    ({"action_kind": "SPLIT", "ratio_num": "2", "ratio_den": "2"}, "changes nothing"),
    ({"action_kind": "MERGER"}, "must name the new company"),
    ({"action_kind": "ISIN_CHANGE"}, "must give the new ISIN"),
    ({"action_kind": "SPIN_OFF"}, "Unsupported"),
    ({"action_kind": "ABCDE1234F"}, "Unsupported"),
    ({"retained_cost_pct": "50"}, "demerger only"),
    ({"action_kind": "DEMERGER", "retained_cost_pct": "101"}, "between 0 and 100"),
    ({"action_kind": "DEMERGER", "retained_cost_pct": "-5"}, "between 0 and 100"),
]


@pytest.mark.parametrize(("over", "message"), BAD_BODIES)
def test_nonsense_is_refused_with_a_clear_400_and_writes_nothing(
    world: World, over: dict[str, Any], message: str
) -> None:
    inst = _one_holder(world)
    before = _dump(world.conn)
    with world.client() as client:
        r = client.post("/api/corporate-actions", json=_body(inst, **over), headers=ORIGIN)
        assert r.status_code == 400, r.text
        assert message in r.json()["detail"]
        p = client.post("/api/corporate-actions/preview", json=_body(inst, **over), headers=ORIGIN)
        assert p.status_code == 400, p.text
    assert _dump(world.conn) == before
    for pan in (PAN_A, PAN_B):
        assert pan not in r.text and pan not in p.text


def test_an_instrument_with_no_events_is_refused(world: World) -> None:
    inst = world.instrument()
    before = _dump(world.conn)
    with world.client() as client:
        r = client.post("/api/corporate-actions", json=_body(inst), headers=ORIGIN)
        assert r.status_code == 400 and "no transactions" in r.json()["detail"]
        assert client.post("/api/corporate-actions", json=_body(9999), headers=ORIGIN).status_code == 404
        p = client.post("/api/corporate-actions/preview", json=_body(inst), headers=ORIGIN)
        assert p.status_code == 400
    assert _dump(world.conn) == before


def test_an_instrument_whose_only_events_were_reversed_has_no_events(world: World) -> None:
    inst = world.instrument()
    ev = world.buy(world.acc_a, inst, "2020-01-10", "10", "1000")
    with write_tx(world.conn):
        world.conn.execute(
            """
            INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price,
                amount, fees, related_event_id, source_kind, dedup_key, created_at)
            VALUES ('REVERSAL', ?, ?, '2020-01-10', '10', '0', '1000', '0', ?, 'manual', 'rev', '2026-01-01')
            """,
            (world.acc_a, inst, ev),
        )
    with world.client() as client:
        r = client.post("/api/corporate-actions", json=_body(inst), headers=ORIGIN)
    assert r.status_code == 400 and "no transactions" in r.json()["detail"]


def test_saving_the_same_action_again_is_refused_and_never_overwrites(world: World) -> None:
    inst = _one_holder(world)
    with world.client() as client:
        assert client.post("/api/corporate-actions", json=_body(inst), headers=ORIGIN).status_code == 200
        before = _dump(world.conn)
        r = client.post(
            "/api/corporate-actions", json=_body(inst, ratio_num="3"), headers=ORIGIN
        )
        assert r.status_code == 409 and "already saved" in r.json()["detail"]
    assert _dump(world.conn) == before


def test_a_cross_site_post_and_a_missing_session_are_refused(world: World) -> None:
    inst = _one_holder(world)
    with world.client() as client:
        assert client.post("/api/corporate-actions", json=_body(inst)).status_code == 403
        client.cookies.clear()
        r = client.post("/api/corporate-actions", json=_body(inst), headers=ORIGIN)
        assert r.status_code == 401
        put = client.put(
            "/api/corporate-actions/1",
            json={"ex_date": "2021-03-01", "ratio_num": "1", "ratio_den": "1"},
            headers=ORIGIN,
        )
        assert put.status_code == 401
        assert client.delete("/api/corporate-actions/1", headers=ORIGIN).status_code == 401
        assert client.get(f"/api/corporate-actions?instrument_id={inst}").status_code == 401
    assert _rows(world.conn) == []


# ---------------------------------------------------------------------------------------
# Edit and delete, with history
# ---------------------------------------------------------------------------------------


def test_edit_keeps_the_earlier_version_as_history(world: World) -> None:
    inst = _one_holder(world, "15", "15000")
    with world.client() as client:
        first = client.post(
            "/api/corporate-actions", json=_body(inst, ratio_den="2"), headers=ORIGIN
        ).json()["id"]
        r = client.put(
            f"/api/corporate-actions/{first}",
            json={"ex_date": "2021-03-01", "ratio_num": "1", "ratio_den": "1"},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        second = r.json()["id"]
        assert second != first
        holding = next(h for h in client.get("/api/holdings").json() if h["instrument_id"] == inst)
        assert Decimal(holding["units"]) == 30  # 15 + 15 now, not 15 + 7
        live = client.get(f"/api/corporate-actions?instrument_id={inst}").json()
        assert [a["id"] for a in live] == [second]
        everything = client.get(f"/api/corporate-actions?instrument_id={inst}&include_history=true").json()
        assert [(a["id"], a["status"]) for a in everything] == [(second, "live"), (first, "edited")]
        old = everything[1]
        assert old["ratio_den"] == "2" and old["retired_at"] is not None and old["effects"] == []
        assert everything[0]["replaces_id"] == first
    rows = {row["id"]: row for row in _rows(world.conn)}
    assert rows[first]["retired_reason"] == "edited" and rows[first]["ratio_den"] == "2"
    assert rows[second]["retired_at"] is None


def test_edit_the_ex_date_and_add_an_allotment_date(world: World) -> None:
    inst = _one_holder(world)
    with world.client() as client:
        cid = client.post("/api/corporate-actions", json=_body(inst), headers=ORIGIN).json()["id"]
        r = client.put(
            f"/api/corporate-actions/{cid}",
            json={"ex_date": "2021-03-02", "allotment_date": "2021-03-09", "ratio_num": "1", "ratio_den": "1"},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        bonus = next(lot for lot in client.get("/api/lots").json() if lot["instrument_id"] == inst and lot["acq_date"] != "2020-01-10")
        assert bonus["acq_date"] == "2021-03-09"


def test_edit_refusals_leave_everything_as_it_was(world: World) -> None:
    inst = _one_holder(world)
    with world.client() as client:
        a = client.post("/api/corporate-actions", json=_body(inst), headers=ORIGIN).json()["id"]
        b = client.post(
            "/api/corporate-actions", json=_body(inst, ex_date="2022-03-01"), headers=ORIGIN
        ).json()["id"]
        before = _dump(world.conn)
        clash = client.put(
            f"/api/corporate-actions/{b}",
            json={"ex_date": "2021-03-01", "ratio_num": "1", "ratio_den": "1"},
            headers=ORIGIN,
        )
        assert clash.status_code == 409
        zero = client.put(
            f"/api/corporate-actions/{a}",
            json={"ex_date": "2021-03-01", "ratio_num": "0", "ratio_den": "1"},
            headers=ORIGIN,
        )
        assert zero.status_code == 400
        future = client.put(
            f"/api/corporate-actions/{a}",
            json={"ex_date": "2031-03-01", "ratio_num": "1", "ratio_den": "1"},
            headers=ORIGIN,
        )
        assert future.status_code == 400
        assert (
            client.put(
                "/api/corporate-actions/9999",
                json={"ex_date": "2021-03-01", "ratio_num": "1", "ratio_den": "1"},
                headers=ORIGIN,
            ).status_code
            == 404
        )
    assert _dump(world.conn) == before


def test_delete_restores_lots_cost_dates_gains_and_returns_exactly(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2020-01-10", "100", "50000")
    world.sell(world.acc_a, inst, "2026-06-10", "130", "104000")
    world.price(inst, "600")
    pid = world.pan_id(PAN_A)

    def snapshot(client) -> dict[str, Any]:
        detail = client.get(f"/api/holdings/{inst}").json()
        return {
            "holdings": client.get("/api/holdings").json(),
            "lots": client.get("/api/lots").json(),
            "detail_lots": detail["lots"],
            "detail_holding": detail["holding"],
            "gains": client.get(f"/api/gains?fy={FY}&pan_id={pid}").json(),
            "unmatched": client.get("/api/unmatched-sales").json(),
            "overview": client.get("/api/overview").json(),
        }

    with world.client() as client:
        before = snapshot(client)
        assert before["unmatched"], "without the bonus 30 of the 130 sold are unmatched"
        cid = client.post("/api/corporate-actions", json=_body(inst), headers=ORIGIN).json()["id"]
        during = snapshot(client)
        assert during != before and during["unmatched"] == []
        assert client.delete(f"/api/corporate-actions/{cid}", headers=ORIGIN).status_code == 200
        assert snapshot(client) == before
        # Gone for good: a second delete and an edit of the deleted action are refused.
        assert client.delete(f"/api/corporate-actions/{cid}", headers=ORIGIN).status_code == 404
        assert (
            client.put(
                f"/api/corporate-actions/{cid}",
                json={"ex_date": "2021-03-01", "ratio_num": "1", "ratio_den": "1"},
                headers=ORIGIN,
            ).status_code
            == 404
        )
        history = client.get(f"/api/corporate-actions?instrument_id={inst}&include_history=true").json()
        assert [(a["id"], a["status"]) for a in history] == [(cid, "deleted")]
        assert client.get(f"/api/corporate-actions?instrument_id={inst}").json() == []
    (row,) = _rows(world.conn)
    assert row["retired_reason"] == "deleted" and row["retired_at"].startswith("2026-12-10")


def test_the_same_action_can_be_entered_again_by_hand_after_a_delete(world: World) -> None:
    inst = _one_holder(world)
    with world.client() as client:
        cid = client.post("/api/corporate-actions", json=_body(inst), headers=ORIGIN).json()["id"]
        client.delete(f"/api/corporate-actions/{cid}", headers=ORIGIN)
        r = client.post("/api/corporate-actions", json=_body(inst), headers=ORIGIN)
        assert r.status_code == 200
        history = client.get(f"/api/corporate-actions?instrument_id={inst}&include_history=true").json()
        assert [(a["id"], a["status"]) for a in history] == [(r.json()["id"], "live"), (cid, "deleted")]


def test_a_changed_or_deleted_action_does_not_come_back_from_an_importer(world: World) -> None:
    """The feed that fills `source = 'nse_corporate'` rows must not undo what the user did."""
    inst = _one_holder(world)
    insert = (
        "INSERT OR IGNORE INTO corporate_actions "
        "(instrument_id, action_kind, ex_date, ratio_num, ratio_den, source, created_at) "
        "VALUES (?, 'BONUS', '2021-03-01', '1', '1', 'nse_corporate', '2026-12-10')"
    )
    with world.client() as client:
        with write_tx(world.conn):
            world.conn.execute(insert, (inst,))
        (feed,) = client.get(f"/api/corporate-actions?instrument_id={inst}").json()
        assert feed["source"] == "nse_corporate"
        assert feed["source_label"] == "From the NSE corporate actions feed"
        # Edit it: the feed's version is retired, the user's edit replaces it.
        r = client.put(
            f"/api/corporate-actions/{feed['id']}",
            json={"ex_date": "2021-03-01", "ratio_num": "1", "ratio_den": "2"},
            headers=ORIGIN,
        )
        assert r.status_code == 200
        with write_tx(world.conn):
            world.conn.execute(insert, (inst,))
        live = client.get(f"/api/corporate-actions?instrument_id={inst}").json()
        assert [(a["id"], a["ratio_den"]) for a in live] == [(r.json()["id"], "2")]
        # Delete the edit: still nothing comes back.
        client.delete(f"/api/corporate-actions/{r.json()['id']}", headers=ORIGIN)
        with write_tx(world.conn):
            world.conn.execute(insert, (inst,))
            world.conn.execute(insert.replace("INSERT OR IGNORE", "INSERT"), (inst,))
        assert client.get(f"/api/corporate-actions?instrument_id={inst}").json() == []
        holding = next(h for h in client.get("/api/holdings").json() if h["instrument_id"] == inst)
        assert Decimal(holding["units"]) == 100
    assert len(_rows(world.conn)) == 2


def test_demo_seeding_again_does_not_bring_a_deleted_action_back(tmp_path: Path) -> None:
    from chavanni.core.config import Config
    from chavanni.core.db.connect import connect_rw
    from chavanni.core.db.migrate import migrate
    from chavanni.core.seed_demo import seed_demo_data as seed_demo

    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    try:
        seed_demo(conn)
        seeded = _rows(conn)
        assert seeded and all(r["source"] == "nse_corporate" for r in seeded)
        from chavanni.core.ledger.corporate_actions import delete_action

        delete_action(conn, seeded[0]["id"])
        seed_demo(conn)
        live = [r for r in _rows(conn) if r["retired_at"] is None]
        assert seeded[0]["id"] not in [r["id"] for r in live]
        assert len(live) == len(seeded) - 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------------------
# Imports and undo never touch the saved actions
# ---------------------------------------------------------------------------------------


def test_undoing_and_repeating_an_import_leaves_saved_actions_alone(tmp_path: Path) -> None:
    from chavanni.core.ingest.pipeline import reverse_import
    from tests.ledger.test_unknown_cost_basis import (
        EQUITIES,
        HDFC,
        _client,
        _demat_cas,
        _import_cas,
        _inst_id,
        _setup,
    )

    cfg, conn = _setup(tmp_path)
    raw = b"%PDF-1.4 made-up demat cas"
    first = _import_cas(conn, cfg, _demat_cas(EQUITIES), raw)
    hdfc = _inst_id(conn, HDFC)
    with _client(cfg, conn) as client:
        edited = client.post(
            "/api/corporate-actions",
            json=_body(hdfc, ex_date="2026-12-01", ratio_den="2"),
            headers=ORIGIN,
        ).json()["id"]
        gone = client.post(
            "/api/corporate-actions",
            json=_body(hdfc, ex_date="2026-12-02"),
            headers=ORIGIN,
        ).json()["id"]
        new_id = client.put(
            f"/api/corporate-actions/{edited}",
            json={"ex_date": "2026-12-01", "ratio_num": "1", "ratio_den": "1"},
            headers=ORIGIN,
        ).json()["id"]
        client.delete(f"/api/corporate-actions/{gone}", headers=ORIGIN)
        saved = _rows(conn)

        reverse_import(conn, first.import_file_id)
        assert _rows(conn) == saved
        _import_cas(conn, cfg, _demat_cas(EQUITIES), raw)
        assert _rows(conn) == saved
        live = client.get(f"/api/corporate-actions?instrument_id={hdfc}").json()
        assert [a["id"] for a in live] == [new_id]
    conn.close()


# ---------------------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------------------


def test_preview_shows_units_and_average_cost_before_and_after_per_account(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2020-01-10", "15", "15000")
    world.buy(world.acc_b, inst, "2020-01-10", "9", "4500")
    before = _dump(world.conn)
    with world.client() as client:
        r = client.post(
            "/api/corporate-actions/preview",
            json=_body(inst, ratio_num="1", ratio_den="2"),
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["description"] == "Bonus: 1 new share for every 2 held"
        assert body["units_before"] == "24" and body["units_after"] == "35"
        accounts = {a["account_label"]: a for a in body["accounts"]}
        a1 = accounts["Example Broking · A1"]
        assert (a1["units_before"], a1["units_after"]) == ("15", "22")
        assert (a1["avg_cost_before"], a1["avg_cost_after"]) == ("1000.00", "681.82")  # 15000 / 22
        assert (a1["bonus_credited"], a1["fraction_dropped"]) == ("7", "0.5")
        assert "0.5 of a share" in a1["fraction_note"]
        b1 = accounts["Example Broking · B1"]
        assert (b1["units_before"], b1["units_after"]) == ("9", "13")
        assert (b1["avg_cost_before"], b1["avg_cost_after"]) == ("500.00", "346.15")  # 4500 / 13
        assert (b1["bonus_credited"], b1["fraction_dropped"]) == ("4", "0.5")
        assert body["date_used"] == "ex_date" and "ex-date, 2021-03-01" in body["date_used_note"]
        assert body["warnings"] == []
    assert _dump(world.conn) == before, "a preview writes nothing"


def test_preview_in_one_pans_view_never_shows_the_other_pans_accounts(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2020-01-10", "15", "15000")
    world.buy(world.acc_b, inst, "2020-01-10", "9", "4500")
    with world.client() as client:
        scoped = client.post(
            f"/api/corporate-actions/preview?pan_id={world.pan_id(PAN_A)}",
            json=_body(inst, ratio_num="1", ratio_den="2"),
            headers=ORIGIN,
        ).json()
        household = client.post(
            "/api/corporate-actions/preview", json=_body(inst, ratio_num="1", ratio_den="2"), headers=ORIGIN
        ).json()
        only_b = client.post(
            f"/api/corporate-actions/preview?pan_id={world.pan_id(PAN_B)}",
            json=_body(inst, ratio_num="1", ratio_den="2"),
            headers=ORIGIN,
        ).json()
        unknown = client.post(
            "/api/corporate-actions/preview?pan_id=nope", json=_body(inst), headers=ORIGIN
        )
    assert [a["account_label"] for a in scoped["accounts"]] == ["Example Broking · A1"]
    assert (scoped["units_before"], scoped["units_after"]) == ("15", "22")
    assert [a["account_label"] for a in only_b["accounts"]] == ["Example Broking · B1"]
    assert len(household["accounts"]) == 2
    assert unknown.status_code == 404
    for text in (json.dumps(scoped), json.dumps(only_b), json.dumps(household), unknown.text):
        assert PAN_A not in text and PAN_B not in text


def test_an_accidental_two_for_one_bonus_is_flagged_in_the_preview(world: World) -> None:
    inst = _one_holder(world)
    with world.client() as client:
        two = client.post(
            "/api/corporate-actions/preview", json=_body(inst, ratio_num="2", ratio_den="1"), headers=ORIGIN
        ).json()
        one = client.post("/api/corporate-actions/preview", json=_body(inst), headers=ORIGIN).json()
    assert (two["units_before"], two["units_after"], two["multiple"]) == ("100", "300", "3.00")
    assert len(two["warnings"]) == 1
    assert two["warnings"][0].startswith("2 new shares for every 1 held: each 1 share you held becomes 3, 3 times as many.")
    assert "1-for-1 bonus doubles a holding" in two["warnings"][0]
    assert (one["units_before"], one["units_after"], one["multiple"]) == ("100", "200", "2.00")
    assert one["warnings"] == []


def test_preview_of_an_edit_and_of_a_delete_use_the_saved_action(world: World) -> None:
    inst = _one_holder(world)
    with world.client() as client:
        cid = client.post("/api/corporate-actions", json=_body(inst), headers=ORIGIN).json()["id"]
        edit = client.post(
            "/api/corporate-actions/preview",
            json=_body(inst, ratio_num="2", ratio_den="1", replaces_id=cid),
            headers=ORIGIN,
        ).json()
        assert (edit["units_before"], edit["units_after"]) == ("200", "300")
        deletion = client.get(f"/api/corporate-actions/{cid}/delete-preview").json()
        assert (deletion["units_before"], deletion["units_after"]) == ("200", "100")
        assert deletion["accounts"][0]["avg_cost_before"] == "250.00"
        assert deletion["accounts"][0]["avg_cost_after"] == "500.00"
        # An edit onto a date another action already uses is a 409 in the preview as it would be on save.
        other = client.post(
            "/api/corporate-actions", json=_body(inst, ex_date="2022-03-01"), headers=ORIGIN
        ).json()["id"]
        clash = client.post(
            "/api/corporate-actions/preview",
            json=_body(inst, ex_date="2021-03-01", replaces_id=other),
            headers=ORIGIN,
        )
        assert clash.status_code == 409
        assert client.get("/api/corporate-actions/9999/delete-preview").status_code == 404
        assert (
            client.post(
                "/api/corporate-actions/preview", json=_body(inst, replaces_id=9999), headers=ORIGIN
            ).status_code
            == 404
        )
        wrong_kind = client.post(
            "/api/corporate-actions/preview",
            json=_body(inst, action_kind="SPLIT", ratio_num="5", replaces_id=cid),
            headers=ORIGIN,
        )
        assert wrong_kind.status_code == 400


def test_preview_says_when_the_cost_is_unknown_and_never_guesses_an_average(world: World) -> None:
    inst = world.instrument()
    world.event(
        world.acc_a,
        inst,
        "OPENING_LOT",
        "2026-11-30",
        "10",
        "0",
        detail={"cost_known": False, "acquired_known": False},
    )
    with world.client() as client:
        after = client.post(
            "/api/corporate-actions/preview", json=_body(inst, ex_date="2026-12-01"), headers=ORIGIN
        ).json()
        earlier = client.post(
            "/api/corporate-actions/preview", json=_body(inst, ex_date="2026-11-01"), headers=ORIGIN
        ).json()
    (acc,) = after["accounts"]
    assert (acc["units_before"], acc["units_after"]) == ("10", "20")
    assert acc["avg_cost_before"] is None and acc["avg_cost_after"] is None
    # An ex-date before the opening balance's date: the statement already includes the bonus.
    assert earlier["units_after"] == "10"
    assert any("changes nothing" in w for w in earlier["warnings"])


def test_a_split_preview_and_a_consolidation_note(world: World) -> None:
    inst = _one_holder(world, "100", "50000")
    with world.client() as client:
        split = client.post(
            "/api/corporate-actions/preview",
            json=_body(inst, action_kind="SPLIT", ratio_num="5", ratio_den="1"),
            headers=ORIGIN,
        ).json()
        reverse = client.post(
            "/api/corporate-actions/preview",
            json=_body(inst, action_kind="SPLIT", ratio_num="1", ratio_den="10"),
            headers=ORIGIN,
        ).json()
    assert split["description"] == "Split: each 1 old share became 5 new shares"
    assert (split["units_after"], split["accounts"][0]["avg_cost_after"]) == ("500", "100.00")
    assert split["date_used"] is None
    assert reverse["units_after"] == "10" and "consolidation" in reverse["warnings"][0]



# ---------------------------------------------------------------------------------------
# The form's words match the API's meaning
# ---------------------------------------------------------------------------------------

_FORM_SCRIPT = r"""
import { corporateActionBody, emptyCorporateActionForm, formFromSaved } from "./frontend/src/lib/corporateAction.ts";
const defaults = emptyCorporateActionForm("2021-03-01");
const bonus = { ...defaults, held: "2", received: "1", allotmentDate: "2021-03-05" };
const split = { ...defaults, kind: "SPLIT", held: "1", received: "5", allotmentDate: "2021-03-05" };
const back = formFromSaved({ action_kind: "BONUS", ex_date: "2021-03-01", allotment_date: null, ratio_num: "1", ratio_den: "2" });
console.log(JSON.stringify({
  defaults: corporateActionBody(defaults, 7),
  bonus: corporateActionBody(bonus, 7),
  split: corporateActionBody(split, 7),
  back,
}));
"""


def test_the_form_sends_what_its_sentences_say() -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    assert node is not None, "node is required to test the frontend helpers"
    out = subprocess.run(
        [node, "--input-type=module", "-e", _FORM_SCRIPT],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        check=True,
    )
    forms = json.loads(out.stdout)
    # "You received [1] new shares for every [1] held": a 1-for-1 bonus.
    assert (forms["defaults"]["ratio_num"], forms["defaults"]["ratio_den"]) == ("1", "1")
    # "You received [1] new share for every [2] held": 1 new for 2 held.
    assert (forms["bonus"]["ratio_num"], forms["bonus"]["ratio_den"]) == ("1", "2")
    assert forms["bonus"]["allotment_date"] == "2021-03-05"
    # "Each [1] old share became [5] new shares": ratio_num is the new shares.
    assert (forms["split"]["ratio_num"], forms["split"]["ratio_den"]) == ("5", "1")
    assert forms["split"]["allotment_date"] is None, "an allotment date applies to a bonus only"
    assert forms["back"] == {
        "kind": "BONUS",
        "exDate": "2021-03-01",
        "allotmentDate": "",
        "held": "2",
        "received": "1",
    }


# ---------------------------------------------------------------------------------------
# Bonus shares entitled but not credited yet (a future allotment date)
# ---------------------------------------------------------------------------------------


def test_a_holding_says_when_bonus_shares_are_due_and_counts_their_value(world: World) -> None:
    """Ex-date 5 Dec, allotment 15 Dec, today 10 Dec: value follows the ex-date, units the allotment."""
    inst = _one_holder(world)
    world.buy(world.acc_b, inst, "2020-01-10", "9", "4500")
    with world.client() as client:
        before = next(h for h in client.get("/api/holdings").json() if h["instrument_id"] == inst)
        r = client.post(
            "/api/corporate-actions",
            json=_body(inst, ex_date="2026-12-05", allotment_date="2026-12-15"),
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        after = next(h for h in client.get("/api/holdings").json() if h["instrument_id"] == inst)
        # Units stay credited-only; market value counts the shares due at today's price.
        assert after["units"] == before["units"]
        assert Decimal(after["market_value"]) == Decimal(before["market_value"]) * 2
        assert "Includes 109 bonus shares due on 15 Dec 2026." in (after["pending_bonus_note"] or "")
        detail = client.get(f"/api/holdings/{inst}").json()
        notes = sorted((p["account_label"], p["units"], p["due_on"], p["note"]) for p in detail["pending_bonus"])
        assert [(n[1], n[2], n[3]) for n in notes] == [
            ("100", "2026-12-15", "100 bonus shares are due on 15 Dec 2026."),
            ("9", "2026-12-15", "9 bonus shares are due on 15 Dec 2026."),
        ]
        # One PAN's view lists only its own account's shares.
        mine = client.get(f"/api/holdings/{inst}?pan_id={world.pan_id(PAN_A)}").json()
        assert [p["units"] for p in mine["pending_bonus"]] == ["100"]
        assert "ABCDE" not in json.dumps(mine["pending_bonus"])


def test_a_split_before_the_allotment_scales_the_shares_due(world: World) -> None:
    inst = _one_holder(world)
    world.action(inst, "SPLIT", "2026-12-08", "5", "1")
    with world.client() as client:
        r = client.post(
            "/api/corporate-actions",
            json=_body(inst, ex_date="2026-12-05", allotment_date="2026-12-15"),
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        detail = client.get(f"/api/holdings/{inst}").json()
        assert [p["note"] for p in detail["pending_bonus"]] == ["500 bonus shares are due on 15 Dec 2026."]
        assert Decimal(detail["holding"]["units"]) == 500


def test_nothing_is_pending_once_the_allotment_date_has_passed(world: World) -> None:
    inst = _one_holder(world)
    with world.client() as client:
        client.post(
            "/api/corporate-actions",
            json=_body(inst, ex_date="2026-12-05", allotment_date="2026-12-09"),
            headers=ORIGIN,
        )
        detail = client.get(f"/api/holdings/{inst}").json()
        assert detail["pending_bonus"] == []
        assert Decimal(detail["holding"]["units"]) == 200


def test_the_preview_says_shares_are_due_instead_of_saying_nothing_changes(world: World) -> None:
    inst = _one_holder(world)
    with world.client() as client:
        p = client.post(
            "/api/corporate-actions/preview",
            json=_body(inst, ex_date="2026-12-05", allotment_date="2026-12-15"),
            headers=ORIGIN,
        )
        assert p.status_code == 200, p.text
        warnings = p.json()["warnings"]
        assert any("100 bonus shares are due on 15 Dec 2026." in w for w in warnings)
        assert not any("changes nothing" in w for w in warnings)
        # An allotment date more than 30 days ahead is refused, and the database is untouched.
        before = _dump(world.conn)
        far = client.post(
            "/api/corporate-actions",
            json=_body(inst, ex_date="2026-12-05", allotment_date="2027-02-01"),
            headers=ORIGIN,
        )
        assert far.status_code == 400 and "30 days" in far.text
        assert _dump(world.conn) == before
