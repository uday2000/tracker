"""Import replacement, sample mode and provident balance edges. All PANs, names and statements are made up."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

import tests.ingest.test_account_ownership as t150
import tests.ingest.test_import_guidance as ig
import tests.ingest.test_import_undo_origins as undo
from chavanni.core import clock
from chavanni.core.config import Config
from chavanni.core.data_mode import (
    SAMPLE_MARKER_CONTENT,
    SAMPLE_MARKER_FILENAME,
    DataModeError,
    ensure_sample_database,
)
from chavanni.core.db.connect import write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.pipeline import preview_import, reverse_import
from chavanni.core.ledger.engine import load_ledger
from chavanni.core.tax.gains import realized_gains
from tests.support.corporate_action_world import PAN_A, World

PAN = ig.PAN
D = Decimal


@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(2026, 12, 18, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)


# 7. A leftover marker temp file from an interrupted sample start is recognised as the app's own.
def test_sample_mode_rebuilds_over_an_own_leftover_marker_temp(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    sample_dir = cfg.data_dir / "sample"
    sample_dir.mkdir(parents=True)
    leftover = sample_dir / f".{SAMPLE_MARKER_FILENAME}.12345.67890.tmp"
    leftover.write_text(SAMPLE_MARKER_CONTENT, encoding="ascii")

    rebuilt = ensure_sample_database(cfg, fresh=True)
    assert rebuilt.db_path.is_file()
    assert (sample_dir / SAMPLE_MARKER_FILENAME).is_file()
    assert not leftover.exists()


def test_sample_mode_refuses_a_folder_with_any_other_file_and_leaves_it_alone(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    sample_dir = cfg.data_dir / "sample"
    sample_dir.mkdir(parents=True)
    leftover = sample_dir / f".{SAMPLE_MARKER_FILENAME}.1.2.tmp"
    leftover.write_text(SAMPLE_MARKER_CONTENT, encoding="ascii")
    stranger = sample_dir / "keep-me.txt"
    stranger.write_text("not the app's file", encoding="utf-8")

    with pytest.raises(DataModeError, match="no Chavanni sample marker"):
        ensure_sample_database(cfg, fresh=True)
    assert stranger.read_text(encoding="utf-8") == "not the app's file"
    assert leftover.exists()  # nothing was deleted from a refused folder


# 8 (server answer). Picking another person's PAN for a real account number names that account.
def test_preview_owner_conflict_error_names_the_account_card(tmp_path: Path) -> None:
    cfg, conn = t150.setup(tmp_path)
    number = "1208160012345678"
    t150.import_file(
        conn,
        cfg,
        t150.chavanni(t150.equity_row(number, t150.PAN, "10", "2026-04-10")),
        "a.csv",
    )
    raw = t150.chavanni(t150.equity_row(number, t150.OTHER_PAN, "4", "2026-04-11"))
    with t150.client_for(cfg, conn) as client:
        first = client.post(
            "/api/imports/preview",
            files={"file": ("b.csv", raw, "text/csv")},
            headers=t150.ORIGIN,
        )
        assert first.status_code == 200, first.text
        (acc,) = first.json()["unconfirmed_accounts"]
        assert acc["owner_conflict"] is True
        key = acc["account_key"]

        refused = client.post(
            "/api/imports/preview",
            files={"file": ("b.csv", raw, "text/csv")},
            data={"pan_confirmations": json.dumps({key: t150.OTHER_PAN})},
            headers=t150.ORIGIN,
        )
        assert refused.status_code == 400, refused.text
        detail = refused.json()["detail"]
        assert isinstance(detail, dict)
        assert detail["code"] == "owner_conflict"
        assert detail["account_key"] == key
        assert "belongs to PAN" in detail["message"]
        assert t150.PAN not in detail["message"]
    conn.close()


# 10. EPF or PPF with unknown invested is included in XIRR and its fix is interest/balance.
@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_provident_unknown_invested_overview_and_data_health_advice(
    tmp_path: Path, kind: str
) -> None:
    cfg, conn = ig.setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Me', 1, '2026-01-01')",
            (PAN,),
        )
        acc = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES (?, 'Made up', 'P1', ?, '2026-01-01')",
            (kind, PAN),
        ).lastrowid
        inst = conn.execute(
            "INSERT INTO instruments (kind, name, metadata) VALUES (?, 'Fund', '{}')",
            (kind,),
        ).lastrowid
        rows = (
            ("CONTRIBUTION", "2024-04-10", "100"),
            ("VALUATION", "2025-03-31", "200"),
            ("WITHDRAWAL", "2025-06-01", "60"),
        )
        for n, (event_type, day, amount) in enumerate(rows):
            conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
                "quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
                "VALUES (?, ?, ?, ?, '1', ?, ?, '0', 'manual', ?, '{}', '2026-01-01')",
                (event_type, acc, inst, day, amount, amount, f"k{n}"),
            )
    with ig.client_for(cfg, conn) as client:
        h = next(x for x in client.get("/api/holdings").json() if x["instrument_id"] == inst)
        assert h["cost_basis"] is None and h["cost_known"] is False
        assert "provident_invested_unknown" in h["quality_reasons"]

        ov = client.get("/api/overview").json()
        assert ov["xirr_excluded_count"] == 1
        assert ov["xirr_pct"] is None
        assert (
            "1 holding with an unknown cost is left out of invested, gain and XIRR."
            in ov["lead_sentence"]
        )

        dh = client.get("/api/data-health").json()
        items = [i for i in dh["items"] if i.get("instrument_id") == inst]
        assert items, dh["items"]
        item = items[0]
        assert item["code"] == "provident_invested_unknown"
        assert item["link_label"] != "Enter cost & date"
        text = f"{item['explanation']} {item['detail'] or ''}".lower()
        assert "missing interest" in text
        assert "stated balance" in text
    conn.close()


# 12. The 31-Jan-2018 value label does not depend on sale order when value equals cost.
def _grandfather_world(root: Path, *, reverse_sales: bool) -> list:
    w = World(root)
    try:
        inst = w.instrument(isin="INE000A01011", name="Grandfather Ltd")
        w.buy(w.acc_a, inst, "2016-02-10", "201", "20102.01")
        w.action(inst, "SPLIT", "2017-06-01", "2", "1")
        with write_tx(w.conn):
            w.conn.execute(
                "INSERT INTO nav_2018_01_31 (instrument_id, fmv, source) VALUES (?, '50.005', 'test')",
                (inst,),
            )
        sales = [
            ("2", "122.00"),
            ("1", "60.00"),
            ("1", "60.00"),
            ("1", "60.00"),
            ("1", "60.00"),
            ("1", "60.00"),
        ]
        if reverse_sales:
            sales = list(reversed(sales))
        for qty, amount in sales:
            w.sell(w.acc_a, inst, "2025-06-10", qty, amount)
        ledger = load_ledger(w.conn, as_of=date(2026, 12, 10))
        return list(realized_gains(ledger, "2025-26", PAN_A).rows)
    finally:
        w.conn.close()


def test_grandfathering_label_ignores_rounding_noise_and_sale_order(tmp_path: Path) -> None:
    forward = _grandfather_world(tmp_path / "forward", reverse_sales=False)
    backward = _grandfather_world(tmp_path / "backward", reverse_sales=True)
    assert len(forward) == len(backward) == 6
    assert all(row.grandfathered is False for row in forward)
    assert all(row.grandfathered is False for row in backward)
    key = lambda row: (  # noqa: E731
        row.units,
        row.sale_consideration,
        row.cost_of_acquisition,
        row.gain,
        row.grandfathered,
    )
    assert sorted(map(key, forward)) == sorted(map(key, backward))



def test_replace_on_share_rows_takes_only_the_old_row_the_preview_names(tmp_path: Path) -> None:
    """Each new row names its own old row (issue #187), and replacement touches only those."""
    cfg, conn = undo._setup_ledger(tmp_path)
    old = (
        b"INFY,INE009A01021,2025-01-10,NSE,EQ,buy,10,1600.00,\n"
        b"INFY,INE009A01021,2025-01-10,NSE,EQ,buy,5,1700.00,\n"
    )
    new = (
        b"INFY,INE009A01021,2025-01-10,NSE,EQ,buy,4,1600.00,\n"
        b"INFY,INE009A01021,2025-01-10,NSE,EQ,buy,6,1600.00,\n"
    )
    undo._import(conn, cfg, undo.tradebook(old), "old.csv")
    named = [
        diff.conflicting_event_id
        for diff in preview_import(conn, undo.tradebook(new), "new.csv").diff_events
    ]
    assert len(named) == 2 and len(set(named)) == 2
    new_id = undo._import(conn, cfg, undo.tradebook(new), "new.csv", resolution="replace_existing")
    held = [int(Decimal(r["quantity"])) for r in undo._active(conn, undo.INFY)]
    assert sorted(held) == [4, 6]
    reverse_import(conn, new_id)
    held = [int(Decimal(r["quantity"])) for r in undo._active(conn, undo.INFY)]
    assert sorted(held) == [5, 10]
    conn.close()
