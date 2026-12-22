"""Corporate action edge cases and preview rules (issue #25).

All PANs, names and account numbers are made up.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from chavanni.core import clock
from chavanni.core.analytics.returns import day_change_summary, portfolio_totals, twr_and_series
from chavanni.core.db.connect import write_tx
from chavanni.core.ingest.pipeline import reverse_import
from chavanni.core.ledger.corporate_actions import (
    ActionDraft,
    create_action,
    delete_action,
    edit_action,
    parse_draft,
)
from chavanni.core.ledger.engine import compute_holdings, load_ledger
from tests.ingest.test_import_undo_shared_rows import (
    HDFC,
    R_BUY1,
    R_BUY2,
    _import,
    _setup,
    tradebook,
)
from tests.support.corporate_action_world import PAN_A, World

TODAY = date(2026, 12, 10)
ORIGIN = {"Origin": "https://localhost"}
D = Decimal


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


def _dump(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
    out: list[tuple[Any, ...]] = []
    for table in ("corporate_actions", "ledger_events", "instruments", "accounts", "prices"):
        out.extend((table, *tuple(r)) for r in conn.execute(f"SELECT * FROM {table} ORDER BY 1"))  # noqa: S608
    return out


def _one_holder(world: World, qty: str = "100") -> int:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2020-01-10", qty, "50000")
    world.price(inst, "600")
    return inst


# ---------------------------------------------------------------------------------------
# Review B 1 / Review A 5: the UI uses the backend's allotment lead limit
# ---------------------------------------------------------------------------------------


def test_meta_exposes_the_backends_allotment_lead_days(world: World) -> None:
    with world.client() as client:
        meta = client.get("/api/meta").json()
    assert meta["corporate_action_allotment_lead_days"] == 30


def test_corporate_action_form_helpers_match_the_api_limits() -> None:
    node = shutil.which("node")
    assert node is not None
    script = r"""
import {
  actionKindWord,
  isEditableActionKind,
  maxAllotmentDate,
  unitWord,
  formFromSaved,
} from "./frontend/src/lib/corporateAction.ts";
console.log(JSON.stringify({
  demergerWord: actionKindWord("DEMERGER"),
  demergerEditable: isEditableActionKind("DEMERGER"),
  bonusEditable: isEditableActionKind("BONUS"),
  maxDate: maxAllotmentDate("2026-12-18", 30),
  shareWord: unitWord("1", true),
  shareWords: unitWord("2", true),
  unitWord: unitWord("1", false),
  unitsWord: unitWord("2", false),
  demergerFormKind: formFromSaved({
    action_kind: "DEMERGER", ex_date: "2021-03-01", allotment_date: null,
    ratio_num: "1", ratio_den: "1",
  }).kind,
}));
"""
    out = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        check=True,
    )
    got = json.loads(out.stdout)
    assert got == {
        "demergerWord": "demerger",
        "demergerEditable": True,
        "bonusEditable": True,
        "maxDate": "2027-01-17",
        "shareWord": "share",
        "shareWords": "shares",
        "unitWord": "unit",
        "unitsWord": "units",
        "demergerFormKind": "DEMERGER",
    }


# ---------------------------------------------------------------------------------------
# Review B 2: ids outside SQLite's signed 64-bit range are a 4xx, never a 500
# ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("bad_id", [2**63, -(2**63) - 1])
def test_ids_outside_sqlite_range_are_refused_at_the_edge_and_write_nothing(
    world: World, bad_id: int
) -> None:
    inst = _one_holder(world)
    before = _dump(world.conn)
    with world.client() as client:
        calls = [
            client.post("/api/corporate-actions", json=_body(bad_id), headers=ORIGIN),
            client.post(
                "/api/corporate-actions/preview", json=_body(bad_id), headers=ORIGIN
            ),
            client.post(
                "/api/corporate-actions/preview",
                json=_body(inst, replaces_id=bad_id),
                headers=ORIGIN,
            ),
            client.put(
                f"/api/corporate-actions/{bad_id}",
                json={"ex_date": "2021-03-01", "ratio_num": "1", "ratio_den": "1"},
                headers=ORIGIN,
            ),
            client.delete(f"/api/corporate-actions/{bad_id}", headers=ORIGIN),
            client.get(f"/api/corporate-actions/{bad_id}/delete-preview"),
            client.get(f"/api/corporate-actions?instrument_id={bad_id}"),
        ]
    for r in calls:
        assert 400 <= r.status_code < 500, (r.status_code, r.text)
        assert r.status_code != 500
    assert _dump(world.conn) == before


def test_boolean_ids_are_refused(world: World) -> None:
    inst = _one_holder(world)
    before = _dump(world.conn)
    with world.client() as client:
        for payload in (
            _body(True),
            _body(inst, replaces_id=True),
        ):
            r = client.post("/api/corporate-actions/preview", json=payload, headers=ORIGIN)
            assert 400 <= r.status_code < 500, (r.status_code, r.text)
        r = client.post("/api/corporate-actions", json=_body(True), headers=ORIGIN)
        assert 400 <= r.status_code < 500, (r.status_code, r.text)
    assert _dump(world.conn) == before


# ---------------------------------------------------------------------------------------
# Review B 3: units that grow past what the app can show are refused at entry
# ---------------------------------------------------------------------------------------


def test_extreme_ratio_is_refused_and_real_split_and_consolidation_pass(world: World) -> None:
    inst = _one_holder(world)
    before = _dump(world.conn)
    with world.client() as client:
        bad = client.post(
            "/api/corporate-actions",
            json=_body(inst, action_kind="SPLIT", ratio_num="1000", ratio_den="0.0001"),
            headers=ORIGIN,
        )
        assert bad.status_code == 400, bad.text
        assert _dump(world.conn) == before
        split = client.post(
            "/api/corporate-actions",
            json=_body(inst, action_kind="SPLIT", ex_date="2021-04-01", ratio_num="10", ratio_den="1"),
            headers=ORIGIN,
        )
        assert split.status_code == 200, split.text
        consolidation = client.post(
            "/api/corporate-actions",
            json=_body(inst, action_kind="SPLIT", ex_date="2021-05-01", ratio_num="1", ratio_den="10"),
            headers=ORIGIN,
        )
        assert consolidation.status_code == 200, consolidation.text
        holding = next(h for h in client.get("/api/holdings").json() if h["instrument_id"] == inst)
        assert Decimal(holding["units"]) == 100


def test_stacked_splits_are_refused_once_units_pass_the_limit(world: World) -> None:
    inst = _one_holder(world)
    with world.client() as client:
        for day in ("2021-03-01", "2021-03-02", "2021-03-03", "2021-03-04"):
            r = client.post(
                "/api/corporate-actions",
                json=_body(
                    inst, action_kind="SPLIT", ex_date=day, ratio_num="1000", ratio_den="1"
                ),
                headers=ORIGIN,
            )
            assert r.status_code == 200, r.text
        before = _dump(world.conn)
        too_many = client.post(
            "/api/corporate-actions",
            json=_body(
                inst, action_kind="SPLIT", ex_date="2021-03-05", ratio_num="1000", ratio_den="1"
            ),
            headers=ORIGIN,
        )
        assert too_many.status_code == 400, too_many.text
        assert "units" in too_many.json()["detail"].lower()
        preview = client.post(
            "/api/corporate-actions/preview",
            json=_body(
                inst, action_kind="SPLIT", ex_date="2021-03-05", ratio_num="1000", ratio_den="1"
            ),
            headers=ORIGIN,
        )
        assert preview.status_code == 400, preview.text
        assert _dump(world.conn) == before
        holdings = client.get("/api/holdings")
        assert holdings.status_code == 200
        holding = next(h for h in holdings.json() if h["instrument_id"] == inst)
        assert Decimal(holding["units"]) == Decimal("100000000000000")


def test_pages_never_500_when_a_later_purchase_pushes_units_past_the_limit(world: World) -> None:
    inst = world.instrument()
    # A very large existing holding and bonus (beyond what the entry limit now accepts), then a
    # later purchase through the API. Every read page must still answer with 200.
    world.event(world.acc_a, inst, "BUY", "2020-01-10", "1000000000000000000000000", "1000")
    world.action(inst, "BONUS", "2021-03-01", "1", "1")
    with world.client() as client:
        buy = client.post(
            "/api/manual-events",
            json={
                "pan": PAN_A,
                "account_institution": "Example Broking",
                "account_external_id": "A1",
                "kind": "equity",
                "isin": "INE000A01012",
                "name": "Alpha Ltd",
                "event_type": "BUY",
                "trade_date": "2021-04-01",
                "quantity": "100",
                "price": "10",
                "amount": "1000",
                "fees": "0",
            },
            headers=ORIGIN,
        )
        assert buy.status_code == 200, buy.text
        pid = world.pan_id(PAN_A)
        urls = [
            "/api/holdings",
            f"/api/holdings/{inst}",
            "/api/overview",
            "/api/lots",
            "/api/events",
            f"/api/gains?fy=2021-22&pan_id={pid}",
            f"/api/corporate-actions?instrument_id={inst}",
        ]
        for url in urls:
            r = client.get(url)
            assert r.status_code == 200, (url, r.status_code, r.text)


# ---------------------------------------------------------------------------------------
# Review B 5: one strict number parser
# ---------------------------------------------------------------------------------------


BAD_NUMBERS = [
    {"ratio_num": True},
    {"ratio_den": True},
    {"ratio_num": "١"},
    {"ratio_den": "१"},
    {"ratio_num": "１"},
    {"action_kind": "DEMERGER", "retained_cost_pct": True},
    {"action_kind": "DEMERGER", "retained_cost_pct": "५०"},
    {"ratio_num": "1." + "0" * 30 + "1"},
    {"ratio_num": "9" * 5000},
    {"action_kind": "DEMERGER", "retained_cost_pct": "0." + "0" * 5000 + "1"},
    {"action_kind": "DEMERGER", "retained_cost_pct": "50." + "1" * 500},
]


@pytest.mark.parametrize("over", BAD_NUMBERS)
def test_numbers_refuse_booleans_unicode_digits_and_overlong_inputs(
    world: World, over: dict[str, Any]
) -> None:
    inst = _one_holder(world)
    body = _body(inst, **over)
    before = _dump(world.conn)
    with world.client() as client:
        r = client.post("/api/corporate-actions", json=body, headers=ORIGIN)
        p = client.post("/api/corporate-actions/preview", json=body, headers=ORIGIN)
    assert r.status_code == 400, (r.status_code, r.text)
    assert p.status_code == 400, (p.status_code, p.text)
    for raw in (
        "ratio_num",
        "ratio_den",
        "ex_date",
        "allotment_date",
        "retained_cost_pct",
    ):
        assert raw not in r.json()["detail"]
    assert _dump(world.conn) == before


# ---------------------------------------------------------------------------------------
# Review B 4: no demerger Edit button; delete confirmation names the real kind
# ---------------------------------------------------------------------------------------


def test_saved_demerger_lists_effects_and_delete_names_its_kind(world: World) -> None:
    inst = _one_holder(world)
    with world.client() as client:
        r = client.post(
            "/api/corporate-actions",
            json=_body(
                inst,
                action_kind="DEMERGER",
                ex_date="2021-03-01",
                ratio_num="1",
                ratio_den="1",
                retained_cost_pct="72.5",
            ),
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        (ca,) = client.get(f"/api/corporate-actions?instrument_id={inst}").json()
        assert ca["action_kind"] == "DEMERGER"
        assert "72.5%" in ca["description"]
    # The UI helper hides Edit for a kind the form cannot enter (#26) and names the delete kind.
    node = shutil.which("node")
    assert node is not None
    script = r"""
import { actionKindWord, isEditableActionKind } from "./frontend/src/lib/corporateAction.ts";
console.log(JSON.stringify({
  kind: actionKindWord("DEMERGER"),
  editable: isEditableActionKind("DEMERGER"),
}));
"""
    out = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(out.stdout) == {"kind": "demerger", "editable": True}


# ---------------------------------------------------------------------------------------
# Review B 6 / Review A 4: the "changes nothing" warning
# ---------------------------------------------------------------------------------------


def test_editing_a_bonus_allotment_date_has_no_no_op_warning(world: World) -> None:
    inst = _one_holder(world)
    with world.client() as client:
        cid = client.post(
            "/api/corporate-actions", json=_body(inst, ex_date="2021-03-01"), headers=ORIGIN
        ).json()["id"]
        p = client.post(
            "/api/corporate-actions/preview",
            json=_body(inst, ex_date="2021-03-01", allotment_date="2021-03-10", replaces_id=cid),
            headers=ORIGIN,
        )
        assert p.status_code == 200, p.text
        body = p.json()
        assert body["accounts"]
        assert not any("changes nothing" in w for w in body["warnings"])


def test_one_share_for_a_one_for_two_bonus_has_an_effect_to_report(world: World) -> None:
    inst = _one_holder(world, "1")
    with world.client() as client:
        p = client.post(
            "/api/corporate-actions/preview",
            json=_body(inst, ex_date="2021-03-01", ratio_num="1", ratio_den="2"),
            headers=ORIGIN,
        )
        assert p.status_code == 200, p.text
        body = p.json()
    assert body["accounts"]
    assert body["accounts"][0]["fraction_dropped"] == "0.5"
    assert "0.5 of a share" in body["accounts"][0]["fraction_note"]
    assert not any("changes nothing" in w for w in body["warnings"])


def test_a_bonus_ex_date_before_any_purchase_still_says_it_changes_nothing(world: World) -> None:
    inst = _one_holder(world)
    with world.client() as client:
        p = client.post(
            "/api/corporate-actions/preview",
            json=_body(inst, ex_date="2019-03-01"),
            headers=ORIGIN,
        )
        assert p.status_code == 200, p.text
        warnings = p.json()["warnings"]
    assert any("changes nothing" in w for w in warnings)


# ---------------------------------------------------------------------------------------
# Review B non-blocking: delete preview warns about a new unmatched sale
# ---------------------------------------------------------------------------------------


def test_delete_preview_warns_when_it_leaves_a_sale_unmatched(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2020-01-10", "100", "50000")
    world.sell(world.acc_a, inst, "2026-06-10", "150", "104000")
    world.price(inst, "600")
    with world.client() as client:
        cid = client.post(
            "/api/corporate-actions", json=_body(inst, ex_date="2021-03-01"), headers=ORIGIN
        ).json()["id"]
        p = client.get(f"/api/corporate-actions/{cid}/delete-preview")
        assert p.status_code == 200, p.text
        warnings = p.json()["warnings"]
    assert any("unmatched" in w.lower() or "no matching purchase" in w.lower() for w in warnings)


# ---------------------------------------------------------------------------------------
# Review A 2: repeating decimals within 1e-6 of a whole number are that whole number
# ---------------------------------------------------------------------------------------


def test_ten_units_after_a_third_consolidation_and_a_three_for_one_bonus_credit_ten(
    world: World,
) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2023-01-10", "10", "10000")
    world.action(inst, "SPLIT", "2024-01-10", "1", "3")
    world.action(inst, "BONUS", "2024-05-10", "3", "1")
    (effect,) = world.replay().corporate_action_effects
    assert effect.credited_units == D(10)
    assert effect.dropped_units == D(0)
    with world.client() as client:
        actions = client.get(f"/api/corporate-actions?instrument_id={inst}").json()
        bonus = next(a for a in actions if a["action_kind"] == "BONUS")
        (api_effect,) = bonus["effects"]
        assert api_effect["credited_units"] == "10"
        assert api_effect["dropped_units"] == "0"
        assert api_effect["note"] is None


def test_a_tiny_dropped_fraction_is_not_shown_as_zero(world: World) -> None:
    inst = _one_holder(world, "1")
    with world.client() as client:
        r = client.post(
            "/api/corporate-actions",
            json=_body(inst, ex_date="2021-03-01", ratio_num="0.01", ratio_den="1000"),
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        (ca,) = client.get(f"/api/corporate-actions?instrument_id={inst}").json()
        (effect,) = ca["effects"]
    assert effect["credited_units"] == "0"
    assert effect["dropped_units"] == "0.00001"
    assert "0.00001 of a share" in effect["note"]
    assert "0 of a share" not in effect["note"]


def test_unusual_bonus_warning_rounds_the_multiple(world: World) -> None:
    inst = _one_holder(world)
    with world.client() as client:
        p = client.post(
            "/api/corporate-actions/preview",
            json=_body(inst, ex_date="2021-03-01", ratio_num="7", ratio_den="3"),
            headers=ORIGIN,
        )
        assert p.status_code == 200, p.text
        warnings = p.json()["warnings"]
    (warning,) = [w for w in warnings if "times as many" in w]
    assert "3.33 times as many" in warning
    assert "3.333333333333333333333333333" not in warning


# ---------------------------------------------------------------------------------------
# Review A 3: sold-out accounts appear in preview; pending-only holding detail works
# ---------------------------------------------------------------------------------------


def test_preview_includes_accounts_sold_out_before_a_future_allotment(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2025-01-10", "100", "50000")
    world.sell(world.acc_a, inst, "2026-12-08", "100", "60000")
    world.price(inst, "600")
    with world.client() as client:
        p = client.post(
            "/api/corporate-actions/preview",
            json=_body(inst, ex_date="2026-12-05", allotment_date="2026-12-15"),
            headers=ORIGIN,
        )
        assert p.status_code == 200, p.text
        body = p.json()
        assert body["accounts"], "the account that held shares before the ex-date must be shown"
        assert body["accounts"][0]["bonus_credited"] == "100"
        assert any("100 bonus shares are due on 15 Dec 2026." in w for w in body["warnings"])
        assert not any("changes nothing" in w for w in body["warnings"])

        save = client.post(
            "/api/corporate-actions",
            json=_body(inst, ex_date="2026-12-05", allotment_date="2026-12-15"),
            headers=ORIGIN,
        )
        assert save.status_code == 200, save.text
        detail = client.get(f"/api/holdings/{inst}")
        assert detail.status_code == 200, detail.text
        d = detail.json()
        assert Decimal(d["holding"]["units"]) == 0
        assert Decimal(d["holding"]["market_value"]) == Decimal("60000")
        assert "Includes 100 bonus shares due on 15 Dec 2026." in (d["holding"]["pending_bonus_note"] or "")
        assert [p["units"] for p in d["pending_bonus"]] == ["100"]
        holdings = client.get("/api/holdings").json()
        row = next(h for h in holdings if h["instrument_id"] == inst)
        assert Decimal(row["units"]) == 0
        assert Decimal(row["pending_bonus_units"]) == 100
        assert "Includes 100 bonus shares due on 15 Dec 2026." in row["pending_bonus_note"]
        overview = client.get("/api/overview").json()
        assert "Includes 100 bonus shares due on 15 Dec 2026." in (overview["pending_bonus_note"] or "")
        top = next(h for h in overview["top_holdings"] if h["instrument_id"] == inst)
        assert "Includes 100 bonus shares due on 15 Dec 2026." in (top["pending_bonus_note"] or "")


def test_preview_includes_an_account_sold_out_after_a_bonus(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2023-01-10", "15", "15000")
    world.sell(world.acc_a, inst, "2024-06-01", "22", "22000")
    world.price(inst, "600")
    with world.client() as client:
        p = client.post(
            "/api/corporate-actions/preview",
            json=_body(inst, ex_date="2024-05-10", allotment_date="2024-05-15", ratio_den="2"),
            headers=ORIGIN,
        )
        assert p.status_code == 200, p.text
        body = p.json()
        assert body["accounts"]
        assert body["accounts"][0]["bonus_credited"] == "7"
        assert body["accounts"][0]["fraction_dropped"] == "0.5"
        assert not any("changes nothing" in w for w in body["warnings"])


def test_preview_includes_a_sold_out_account_for_a_split(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2023-01-10", "15", "15000")
    world.sell(world.acc_a, inst, "2024-06-01", "15", "15000")
    world.price(inst, "600")
    with world.client() as client:
        p = client.post(
            "/api/corporate-actions/preview",
            json=_body(inst, action_kind="SPLIT", ex_date="2024-05-10", ratio_num="2", ratio_den="1"),
            headers=ORIGIN,
        )
        assert p.status_code == 200, p.text
        body = p.json()
        assert body["accounts"]
        assert not any("changes nothing" in w for w in body["warnings"])


# ---------------------------------------------------------------------------------------
# Review A 1: value follows the ex-date; units follow the allotment date
# ---------------------------------------------------------------------------------------


def _bonus_price_world(world: World) -> tuple[int, int]:
    inst = world.instrument()
    other = world.instrument(name="Beta Ltd", isin="INE000A01012")
    world.buy(world.acc_a, inst, "2024-01-02", "100", "20000")
    world.action(inst, "BONUS", "2024-05-10", "1", "1", allotment="2024-05-15")
    for day, px in (
        ("2024-01-02", "200"),
        ("2024-05-09", "200"),
        ("2024-05-10", "100"),
        ("2025-01-02", "100"),
    ):
        world.price(inst, px, on=day)
    return inst, other


@pytest.mark.parametrize("case", ["sell_half", "sell_all", "buy_other"])
def test_cash_flows_in_the_gap_give_zero_twr_and_xirr(world: World, case: str) -> None:
    inst, other = _bonus_price_world(world)
    if case == "sell_half":
        world.sell(world.acc_a, inst, "2024-05-13", "50", "5000")
    elif case == "sell_all":
        world.sell(world.acc_a, inst, "2024-05-13", "100", "10000")
    else:
        world.buy(world.acc_a, other, "2024-05-13", "100", "10000")
        world.price(other, "100", on="2024-05-13")
        world.price(other, "100", on="2025-01-02")
    ledger = load_ledger(world.conn, as_of=date(2025, 1, 2))
    twr = twr_and_series(ledger, date(2024, 1, 2), date(2025, 1, 2))
    assert twr.twr_pct == D("0.0"), (case, twr)
    hs = compute_holdings(ledger)
    totals = portfolio_totals(ledger, hs)
    assert totals.xirr.rate_pct == D("0.0"), (case, totals.xirr)


def test_pending_bonus_value_as_of_before_inside_and_after_the_gap(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2024-01-02", "100", "20000")
    world.action(inst, "BONUS", "2024-05-10", "1", "1", allotment="2024-05-15")
    for day, px in (
        ("2024-01-02", "200"),
        ("2024-05-09", "200"),
        ("2024-05-10", "100"),
        ("2024-05-16", "100"),
    ):
        world.price(inst, px, on=day)

    before = load_ledger(world.conn, as_of=date(2024, 5, 9))
    h_before = compute_holdings(before)[0]
    assert h_before.units == D(100) and h_before.pending_bonus_units == D(0)
    assert h_before.market_value == D("20000") and h_before.pending_bonus_note is None

    inside = load_ledger(world.conn, as_of=date(2024, 5, 12))
    (h_inside,) = compute_holdings(inside)
    assert h_inside.units == D(100) and h_inside.pending_bonus_units == D(100)
    assert h_inside.market_value == D("20000")
    assert "Includes 100 bonus shares due on 15 May 2024." in (h_inside.pending_bonus_note or "")

    after = load_ledger(world.conn, as_of=date(2024, 5, 16))
    h_after = compute_holdings(after)[0]
    assert h_after.units == D(200) and h_after.pending_bonus_units == D(0)
    assert h_after.market_value == D("20000") and h_after.pending_bonus_note is None


def test_selling_everything_in_the_gap_keeps_the_holding_at_zero_units_with_due_value(
    world: World,
) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2024-01-02", "100", "20000")
    world.action(inst, "BONUS", "2024-05-10", "1", "1", allotment="2024-05-15")
    world.sell(world.acc_a, inst, "2024-05-13", "100", "10000")
    for day, px in (
        ("2024-01-02", "200"),
        ("2024-05-10", "100"),
        ("2024-05-16", "100"),
    ):
        world.price(inst, px, on=day)
    ledger = load_ledger(world.conn, as_of=date(2024, 5, 13))
    (h,) = compute_holdings(ledger)
    assert h.units == D(0) and h.pending_bonus_units == D(100)
    assert h.market_value == D("10000")
    assert "Includes 100 bonus shares due on 15 May 2024." in (h.pending_bonus_note or "")


def test_pending_bonus_two_accounts_two_pans_split_and_missing_price(world: World) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2024-01-02", "100", "20000")
    world.buy(world.acc_b, inst, "2024-01-02", "50", "10000")
    world.action(inst, "BONUS", "2024-05-10", "1", "1", allotment="2024-05-15")
    world.action(inst, "SPLIT", "2024-05-12", "5", "1")
    world.price(inst, "100", on="2024-05-10")
    world.price(inst, "100", on="2024-05-13")
    ledger = load_ledger(world.conn, as_of=date(2024, 5, 13))
    family = {h.instrument_id: h for h in compute_holdings(ledger)}
    h = family[inst]
    # Old units after the 5:1 split: 500 + 250; due: 500 + 250. Total valued units = 1,500.
    assert h.units == D(750) and h.pending_bonus_units == D(750)
    assert h.market_value == D("150000")
    assert "Includes 750 bonus shares due on 15 May 2024." in (h.pending_bonus_note or "")
    only_a = compute_holdings(ledger, pan=PAN_A)[0]
    assert only_a.units == D(500) and only_a.pending_bonus_units == D(500)
    assert only_a.market_value == D("100000")
    # Missing price: value is unknown, never a guess, and the note still says shares are due.
    bare = load_ledger(world.conn, as_of=date(2024, 5, 13), instrument_ids=[inst])
    for p in list(bare.prices_by_inst.get(inst, [])):
        bare.prices_by_inst[inst].remove(p)
    (no_price,) = compute_holdings(bare)
    assert no_price.market_value is None
    assert no_price.pending_bonus_units == D(750)
    assert "Includes 750 bonus shares due on 15 May 2024." in (no_price.pending_bonus_note or "")



def test_preview_matches_an_imported_bonus_credit_once_without_a_double_count_warning(
    world: World,
) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2020-01-10", "100", "10000")
    world.event(
        world.acc_a,
        inst,
        "TRANSFER_IN",
        "2021-01-15",
        "100",
        "0",
        detail={"narration": "Bonus Issue"},
    )
    with world.client() as client:
        p = client.post(
            "/api/corporate-actions/preview",
            json=_body(
                inst,
                ex_date="2021-01-10",
                record_date="2021-01-10",
                allotment_date="2021-01-15",
            ),
            headers=ORIGIN,
        )
        assert p.status_code == 200, p.text
        body = p.json()
    assert body["units_before"] == body["units_after"] == "200"
    assert not any("count it twice" in w.lower() for w in body["warnings"])


# ---------------------------------------------------------------------------------------
# Fix check of 6911670
# ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(("sold", "change"), [("0", "1000"), ("50", "750"), ("100", "500")])
def test_day_change_percent_counts_the_shares_due_like_the_rupees_do(
    world: World, sold: str, change: str
) -> None:
    """100 shares, 100 due: 50 to 55 is 10%, however many of the first 100 were sold since."""
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2020-01-10", "100", "10000")
    world.action(inst, "BONUS", "2026-12-01", "1", "1", allotment="2026-12-20")
    if sold != "0":
        world.sell(world.acc_a, inst, "2026-12-03", sold, "2500")
    world.price(inst, "55", "2026-12-09")
    with write_tx(world.conn):
        world.conn.execute("UPDATE prices SET prev_close = '50' WHERE instrument_id = ?", (inst,))
    holdings = compute_holdings(load_ledger(world.conn, as_of=TODAY))
    summary = day_change_summary(holdings)
    assert (summary.change, summary.change_pct) == (D(change), D("10"))
    (held,) = holdings
    assert held.day_change_pct == D("10")


@pytest.mark.parametrize(
    ("held", "steps", "credited"),
    [
        ("999999", [("1", "1000")], ("1", "1000", "0")),  # 0.999999 of a share
        ("999999999", [("1", "1000"), ("1", "1000")], ("1", "1", "999")),  # 999.999999
        ("10", [("1", "3")], ("3", "1", "10")),  # 3.333... x 3 is exactly 10
        ("1000000000000", [("1", "7"), ("1", "3")], ("21", "1", "1000000000000")),
    ],
)
def test_a_real_fraction_is_never_rounded_up_and_a_repeating_decimal_is(
    world: World, held: str, steps: list[tuple[str, str]], credited: tuple[str, str, str]
) -> None:
    inst = world.instrument()
    world.buy(world.acc_a, inst, "2020-01-10", held, "50000")
    for n, (num, den) in enumerate(steps):
        world.action(inst, "SPLIT", f"2021-01-0{n + 1}", num, den)
    world.action(inst, "BONUS", "2021-03-01", credited[0], credited[1])
    (effect,) = world.replay().corporate_action_effects
    assert effect.credited_units == D(credited[2])


def test_the_units_limit_never_stops_a_wrong_action_from_being_taken_back(world: World) -> None:
    """Five 1:1000 splits of one share, then an earlier purchase: any of the splits can go, or be
    lowered, though what is left is still above the limit. Raising one is still refused."""
    inst = _one_holder(world, "1")
    split = {"action_kind": "SPLIT", "ratio_num": "1000", "ratio_den": "1"}
    with world.client() as client:
        for day in range(1, 6):
            r = client.post(
                "/api/corporate-actions", json=_body(inst, ex_date=f"2021-03-0{day}", **split), headers=ORIGIN
            )
            assert r.status_code == 200, r.text
        world.buy(world.acc_a, inst, "2020-01-05", "2000000", "50000")
        ids = [
            int(r[0])
            for r in world.conn.execute("SELECT id FROM corporate_actions WHERE retired_at IS NULL ORDER BY id")
        ]
        lower = {"ex_date": "2021-03-01", "ratio_num": "900", "ratio_den": "1"}
        edited = client.put(f"/api/corporate-actions/{ids[0]}", json=lower, headers=ORIGIN)
        assert edited.status_code == 200, edited.text
        more = _body(inst, ex_date="2021-03-06", **split)
        assert client.post("/api/corporate-actions", json=more, headers=ORIGIN).status_code == 400
        preview = client.get(f"/api/corporate-actions/{ids[1]}/delete-preview")
        assert preview.status_code == 200, preview.text
        gone = client.delete(f"/api/corporate-actions/{ids[1]}", headers=ORIGIN)
        assert gone.status_code == 200, gone.text
        assert client.get("/api/holdings").status_code == 200


def test_undo_of_an_import_keeps_every_version_of_a_corporate_action(tmp_path: Path) -> None:
    """The undo replays the imports on a copy that also holds the edited and deleted actions."""
    cfg, conn = _setup(tmp_path)
    _import(conn, cfg, tradebook(R_BUY1), "first.csv")
    _, second = _import(conn, cfg, tradebook(R_BUY2), "second.csv")
    inst = int(conn.execute("SELECT id FROM instruments WHERE isin = ?", (HDFC,)).fetchone()[0])
    with write_tx(conn):  # one that did not come from the user, which the user then edits
        saved = conn.execute(
            "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, ratio_den, "
            "source, created_at) VALUES (?, 'SPLIT', '2026-05-01', '2', '1', 'feed', '2026-01-01')",
            (inst,),
        ).lastrowid

    def draft(kind: str, day: str, num: str) -> ActionDraft:
        return parse_draft(instrument_id=inst, action_kind=kind, ex_date=day, ratio_num=num, ratio_den="1")

    edit_action(conn, int(saved), draft("SPLIT", "2026-05-01", "5"))
    delete_action(conn, create_action(conn, draft("BONUS", "2026-06-01", "1")))
    history = [tuple(r) for r in conn.execute("SELECT * FROM corporate_actions ORDER BY id")]
    assert len(history) == 3

    reverse_import(conn, second.import_file_id)
    assert [tuple(r) for r in conn.execute("SELECT * FROM corporate_actions ORDER BY id")] == history
    (held,) = compute_holdings(load_ledger(conn, as_of=TODAY))
    assert held.units == D("50")  # 10 bought by the import that is left, split 1:5
    conn.close()
