"""Lists, demergers of one day and damaged archives after a merger or demerger (PR #149).

Found by a reviewer. All names, PANs and figures are made up.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from chavanni.core import clock
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.pipeline import preview_import
from chavanni.core.ledger.corporate_actions import (
    CorporateActionConflict,
    CorporateActionError,
    create_action,
    delete_action,
    edit_action,
    parse_draft,
)
from chavanni.core.ledger_export import export_ledger_archive
from tests.ledger.test_isin_changes_archive import _roundtrip
from tests.ledger.test_isin_changes_credits import _damage_archive
from tests.ledger.test_isin_changes_dates import _cdsl, _demat, _holdings, _import
from tests.support.corporate_action_world import World, bump_far_ids

D = Decimal
BO = "1208160011111111"
OLD, NEW, THIRD = "INE000A01011", "INE000A01029", "INE000A01037"

@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)

@pytest.fixture
def world(tmp_path: Path):
    w = bump_far_ids(World(tmp_path))
    w.old = w.instrument(name="OLD Ltd", isin=OLD)
    w.new = w.instrument(name="NEW Ltd", isin=NEW)
    w.third = w.instrument(name="THIRD Ltd", isin=THIRD)
    yield w
    w.conn.close()

def _draft(inst: int, kind: str, day: str = "2024-01-12", num: str = "1", den: str = "1", **more):
    return parse_draft(
        instrument_id=inst, action_kind=kind, ex_date=day, ratio_num=num, ratio_den=den, **more
    )

# --- 1: lists show every row with the date of its file -----------------------------------------
def test_linking_is_refused_when_the_demergers_of_a_day_give_away_too_much(
    world: World, tmp_path: Path
) -> None:
    world.buy(world.acc_a, world.old, "2020-01-10", "100", "10000")
    world.buy(world.acc_a, world.new, "2020-01-10", "100", "10000")
    for inst, isin in ((world.old, "INE000A01045"), (world.new, "INE000A01052")):
        create_action(world.conn, _draft(inst, "DEMERGER", new_isin=isin, new_cost_pct="60"))
    with pytest.raises(CorporateActionError, match="more than 100%"):
        create_action(world.conn, _draft(world.old, "ISIN_CHANGE", "2024-03-01", new_isin=NEW))
    _roundtrip(world, tmp_path)

@pytest.mark.parametrize("named_first", [False, True])
def test_a_demerger_without_its_company_is_edited_and_not_entered_twice(
    world: World, named_first: bool
) -> None:
    world.buy(world.acc_a, world.old, "2020-01-10", "100", "10000")
    plain = _draft(world.old, "DEMERGER", new_cost_pct="25")
    named = _draft(world.old, "DEMERGER", new_cost_pct="25", new_instrument_id=world.third)
    first, second = (named, plain) if named_first else (plain, named)
    action = create_action(world.conn, first)
    with pytest.raises(CorporateActionConflict, match="Edit that one"):
        create_action(world.conn, second)
    edit_action(world.conn, action, named)
    _led, _rep, held = _holdings(world)
    assert held[world.old].cost_basis == 7500 and held[world.third].cost_basis == 2500

def test_linking_is_refused_when_one_demerger_of_a_day_names_no_company(world: World) -> None:
    world.buy(world.acc_a, world.old, "2020-01-10", "100", "10000")
    world.buy(world.acc_a, world.new, "2020-01-10", "100", "10000")
    create_action(world.conn, _draft(world.old, "DEMERGER", new_cost_pct="25"))
    create_action(
        world.conn,
        _draft(world.new, "DEMERGER", new_cost_pct="25", new_instrument_id=world.third),
    )
    with pytest.raises(CorporateActionConflict, match="remove one before linking"):
        create_action(world.conn, _draft(world.old, "ISIN_CHANGE", "2024-03-01", new_isin=NEW))

# --- 3: damaged archives -----------------------------------------------------------------------

def _changed(archive: bytes, **values: str) -> bytes:
    def edit(rows: list[list[str]]) -> None:
        live = next(r for r in rows[1:] if not r[rows[0].index("retired_at")])
        for column, value in values.items():
            live[rows[0].index(column)] = value

    return _damage_archive(archive, "corporate_actions.csv", edit)

@pytest.mark.parametrize(
    ("kind", "change", "message"),
    [
        ("DEMERGER", {"new_instrument_id": ""}, "in its detail only"),
        ("DEMERGER", {"new_instrument_id": "third"}, "names a different company"),
        ("DEMERGER", {"action_kind": "MERGER"}, "applies to a DEMERGER only"),
        ("MERGER", {"new_instrument_id": "third"}, "names a different company"),
        ("MERGER", {"action_kind": "SPLIT"}, "must not name a new company"),
        ("MERGER", {"action_kind": "BONUS"}, "must not name a new company"),
        ("MERGER", {"ratio_num": "0.00000000000000000001"}, "must be between"),
        ("MERGER", {"ratio_den": "1000000"}, "must be between"),
    ],
)
def test_an_archive_whose_action_does_not_fit_is_refused(
    world: World, kind: str, change: dict[str, str], message: str
) -> None:
    world.buy(world.acc_a, world.old, "2020-01-10", "100", "10000")
    share = {"new_cost_pct": "25"} if kind == "DEMERGER" else {}
    create_action(world.conn, _draft(world.old, kind, new_isin=NEW, **share))
    archive = export_ledger_archive(world.conn)
    change = {k: str(world.third) if v == "third" else v for k, v in change.items()}
    with pytest.raises(IngestionError, match=message):
        preview_import(world.conn, _changed(archive, **change), "damaged.zip")

@pytest.mark.parametrize("unlink", [False, True])
def test_a_merger_entered_with_an_older_isin_of_the_new_company_still_exports(
    world: World, tmp_path: Path, unlink: bool
) -> None:
    world.buy(world.acc_a, world.old, "2020-01-10", "100", "10000")
    link = create_action(world.conn, _draft(world.new, "ISIN_CHANGE", "2023-03-01", new_isin=THIRD))
    create_action(world.conn, _draft(world.old, "MERGER", new_isin=NEW))
    row = world.conn.execute(
        "SELECT new_instrument_id, detail FROM corporate_actions WHERE action_kind = 'MERGER'"
    ).fetchone()
    assert (row["new_instrument_id"], json.loads(row["detail"])["new_isin"]) == (world.third, NEW)
    if unlink:
        with pytest.raises(CorporateActionError, match="Delete that action first"):
            delete_action(world.conn, link)
        merger_id = int(
            world.conn.execute(
                "SELECT id FROM corporate_actions WHERE action_kind = 'MERGER'"
            ).fetchone()["id"]
        )
        delete_action(world.conn, merger_id)
        delete_action(world.conn, link)
    _roundtrip(world, tmp_path)
