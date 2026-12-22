"""Review round 3 fixes for #174/#176: kind protection, archive detail numbers,
multi-price quality, preview units and zero cost."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from casparser.enums import FileType
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.pipeline import commit_import, preview_import, reverse_import
from chavanni.core.ledger.engine import compute_holdings, compute_reconcile, load_ledger
from chavanni.core.ledger_export import export_ledger_archive
from chavanni.core.tax.gains import realized_gains
from tests.ledger.test_settlement_cut_points import cas_spec as cas_spec_122d
from tests.support.corporate_action_world import PAN_A, PAN_B
from tests.support.statement_import_helpers import (
    PAN,
    demat_cas_model,
    import_file,
    setup,
    udiff_credit_file,
)

HDRS = {"Origin": "https://localhost"}
TODAY = datetime(2026, 12, 20, 6, 0, tzinfo=UTC)
D = Decimal
CHAV_HEADER = "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
BOND_ISIN = "INE134E07AB6"
BOND_NAME = "PFC 8.2% TAX FREE BOND 2031"
HDFC = "INE040A01034"


@pytest.fixture(autouse=True)
def _pin_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "now_utc", lambda: TODAY)


def _api(tmp_path: Path):
    from chavanni.core.config import Config
    from chavanni.core.db.migrate import migrate
    from chavanni.web.app import create_app
    from chavanni.web.auth import create_session, session_cookie_name

    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    sess = create_session(conn, scope="full")
    conn.close()
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return cfg, client


def _manual(client: TestClient, **payload: object) -> dict:
    body = {"pan": PAN, "kind": "custom", **payload}
    r = client.post("/api/manual-events", json=body, headers=HDRS)
    assert r.status_code == 200, r.text
    return r.json()


def _bond_cas(raw_id: str, day: str, *, qty: int, price: int, client_id: str = "12345678") -> dict:
    model = demat_cas_model(
        day,
        [{"client_id": client_id, "type": "CDSL Demat Account", "bonds": [(BOND_ISIN, BOND_NAME, qty, price)]}],
        file_type=FileType.CDSL,
    )
    return cas_spec_122d(raw_id, model)


def _share_cas(raw_id: str, day: str, *, qty: int, price: int, client_id: str = "12345678") -> dict:
    model = demat_cas_model(
        day,
        [{"client_id": client_id, "type": "CDSL Demat Account", "equities": [(HDFC, "HDFC BANK LTD", qty, price)]}],
        file_type=FileType.CDSL,
    )
    return cas_spec_122d(raw_id, model)


def _mutate_archive(archive: bytes, edit_events) -> bytes:
    src = zipfile.ZipFile(io.BytesIO(archive))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename == "ledger_events.csv":
                rows = list(csv.DictReader(io.StringIO(data.decode())))
                edit_events(rows)
                buf = io.StringIO()
                writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
                writer.writeheader()
                writer.writerows(rows)
                data = buf.getvalue().encode()
            zf.writestr(info, data)
    return out.getvalue()


# ----------------------------------------------------------------------------------------------
# Review B finding 1 / Review A blocker 3: wrong custom row never changes an existing kind
# ----------------------------------------------------------------------------------------------


def test_wrong_custom_row_warns_and_imports_under_the_existing_share_kind(tmp_path: Path) -> None:
    cfg, client = _api(tmp_path)
    _manual(
        client,
        kind="equity",
        isin=HDFC,
        name="HDFC Bank",
        event_type="BUY",
        trade_date="2020-01-01",
        quantity="10",
        price="1000",
        amount="10000",
    )
    _manual(
        client,
        kind="equity",
        isin=HDFC,
        name="HDFC Bank",
        event_type="SELL",
        trade_date="2025-06-01",
        quantity="5",
        price="4000",
        amount="20000",
    )
    conn = connect_rw(cfg.db_path)
    try:
        before = realized_gains(load_ledger(conn, as_of=date(2026, 12, 20)), "2025-26", PAN)
        assert [r.gain for r in before.rows] == [D("15000.00")]
        assert before.totals_complete is True

        wrong = (
            CHAV_HEADER
            + f"B,{PAN_A},custom,{HDFC},,HDFC Bank,BUY,2026-01-01,1,1500,1500,0\n"
        ).encode()
        prev = preview_import(conn, wrong, "wrong.csv")
        assert len(prev.diff_events) == 1
        assert prev.diff_events[0].status == "new"
        kind_warnings = [w for w in prev.warnings if "calls HDFC Bank" in w]
        assert len(kind_warnings) == 1, prev.warnings
        assert "custom asset" in kind_warnings[0].lower()
        assert "share" in kind_warnings[0].lower()
        res = commit_import(conn, cfg, prev, wrong)
        assert res.inserted_events == 1
        kind = conn.execute(
            "SELECT kind FROM instruments WHERE isin = ?", (HDFC,)
        ).fetchone()["kind"]
        assert kind == "equity"
        mid = realized_gains(load_ledger(conn, as_of=date(2026, 12, 20)), "2025-26", PAN)
        assert [r.gain for r in mid.rows] == [D("15000.00")]
        assert mid.totals_complete is True

        reverse_import(conn, res.import_file_id)
        kind = conn.execute(
            "SELECT kind FROM instruments WHERE isin = ?", (HDFC,)
        ).fetchone()["kind"]
        assert kind == "equity"
        after_undo = realized_gains(load_ledger(conn, as_of=date(2026, 12, 20)), "2025-26", PAN)
        assert [r.gain for r in after_undo.rows] == [D("15000.00")]
        assert after_undo.totals_complete is True

        correct = (
            CHAV_HEADER
            + f"B,{PAN_A},equity,{HDFC},,HDFC Bank,BUY,2026-01-01,1,1500,1500,0\n"
        ).encode()
        prev2 = preview_import(conn, correct, "right.csv")
        assert not any("calls HDFC Bank" in w for w in prev2.warnings)
        commit_import(conn, cfg, prev2, correct)
        final = realized_gains(load_ledger(conn, as_of=date(2026, 12, 20)), "2025-26", PAN)
        assert [r.gain for r in final.rows] == [D("15000.00")]
        assert final.totals_complete is True
    finally:
        conn.close()

def test_custom_row_for_known_listing_takes_the_list_kind_with_a_warning(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path / "fund")
    known_fund = "INF179K01XD8"
    raw = (
        CHAV_HEADER
        + f"B,{PAN_A},custom,{known_fund},,HDFC Corporate Bond Fund,BUY,2026-01-01,1,1500,1500,0\n"
    ).encode()
    prev = preview_import(conn, raw, "known.csv")
    assert prev.diff_events[0].status == "new"
    warnings = [w for w in prev.warnings if "calls HDFC Corporate Bond Fund" in w]
    assert len(warnings) == 1 and "mutual fund" in warnings[0].lower() and "custom asset" in warnings[0].lower()
    commit_import(conn, cfg, prev, raw)
    row = conn.execute("SELECT kind FROM instruments WHERE isin = ?", (known_fund,)).fetchone()
    assert row is not None and row["kind"] == "mutual_fund"
    conn.close()

    # An ISIN in the shipped share list gets the share kind, with the same warning.
    cfg2, conn2 = setup(tmp_path / "share")
    share_isin = "INE001A01036"
    raw2 = (
        CHAV_HEADER
        + f"B,{PAN_A},custom,{share_isin},,Known Share,BUY,2026-01-01,1,1500,1500,0\n"
    ).encode()
    prev2 = preview_import(conn2, raw2, "known-share.csv")
    assert any("Known Share" in w and "share" in w.lower() for w in prev2.warnings)
    commit_import(conn2, cfg2, prev2, raw2)
    row2 = conn2.execute("SELECT kind FROM instruments WHERE isin = ?", (share_isin,)).fetchone()
    assert row2 is not None and row2["kind"] == "equity"
    conn2.close()


# ----------------------------------------------------------------------------------------------
# Review B finding 2: archive detail numbers are validated, order_of is safe
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    ["1e999", "NaN", "-1", "999999999999999999999999999999", '"abc"', "[]", "true", "null"],
)
def test_bad_custom_value_order_in_archive_is_refused(tmp_path: Path, raw: str) -> None:
    cfg0, client = _api(tmp_path / "build")
    _manual(
        client,
        name="Gold",
        event_type="BUY",
        trade_date="2025-01-01",
        quantity="10",
        price="100",
        amount="1000",
    )
    _manual(
        client,
        name="Gold",
        event_type="VALUATION",
        trade_date="2025-06-01",
        quantity="10",
        amount="1000",
    )
    _manual(
        client,
        name="Gold",
        event_type="VALUATION",
        trade_date="2025-06-01",
        quantity="10",
        amount="2000",
    )
    events = client.get("/api/events?limit=50").json()
    first = min(
        (e for e in events if e["event_type"] == "VALUATION" and e["trade_date"] == "2025-06-01"),
        key=lambda e: e["id"],
    )
    r = client.patch(f"/api/events/{first['id']}", json={"amount": "1500"}, headers=HDRS)
    assert r.status_code == 200, r.text
    conn0 = connect_rw(cfg0.db_path)
    try:
        archive = export_ledger_archive(conn0)
    finally:
        conn0.close()

    def edit(rows):
        for row in rows:
            try:
                detail = json.loads(row["detail_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if "custom_value_order" in detail:
                clean = {k: v for k, v in detail.items() if k != "custom_value_order"}
                text = json.dumps(clean, sort_keys=True)
                row["detail_json"] = text[:-1] + f', "custom_value_order": {raw}}}'

    bad = _mutate_archive(archive, edit)
    cfg, conn = setup(tmp_path / f"import-{raw.replace('/', '_')}")
    with pytest.raises(IngestionError) as exc:
        prev = preview_import(conn, bad, "ledger.zip")
        commit_import(conn, cfg, prev, bad)
    assert "custom_value_order" in str(exc.value).lower()
    assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize(
    "raw", ["NaN", "1e999", '"abc"', "[]", "true", "null", "-1", '"1_0"', '"१०"']
)
def test_bad_statement_detail_number_in_archive_is_refused(tmp_path: Path, raw: str) -> None:
    cfg0, conn0 = setup(tmp_path / "build")
    import_file(conn0, cfg0, _bond_cas("stmt", "2026-08-31", qty=10, price=1050))
    export_conn = conn0
    archive = export_ledger_archive(export_conn)
    conn0.close()

    def edit(rows):
        for row in rows:
            try:
                detail = json.loads(row["detail_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if "statement_value" in detail:
                clean = {k: v for k, v in detail.items() if k not in ("statement_value", "statement_price")}
                text = json.dumps(clean, sort_keys=True)
                row["detail_json"] = text[:-1] + f', "statement_value": {raw}}}'

    bad = _mutate_archive(archive, edit)
    cfg, conn = setup(tmp_path / f"import-{raw.replace('/', '_')}")
    with pytest.raises(IngestionError) as exc:
        prev = preview_import(conn, bad, "ledger.zip")
        commit_import(conn, cfg, prev, bad)
    assert "statement_value" in str(exc.value).lower()
    assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == 0
    conn.close()


def test_bad_custom_value_order_in_a_stored_event_does_not_break_reads(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Member', 1, '2025-01-01')",
            (PAN,),
        )
        aid = int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, holding_pattern, status, created_at) "
                "VALUES ('fixed_income', 'Manual', 'MANUAL-1234', ?, 'single', 'active', '2025-01-01')",
                (PAN,),
            ).lastrowid
        )
        iid = int(
            conn.execute(
                "INSERT INTO instruments (kind, name) VALUES ('custom', 'Gold')"
            ).lastrowid
        )
        for idx, order_raw in enumerate(
            [float("inf"), "abc", ["x"], True, None, -1, 10**40]
        ):
            conn.execute(
                """
                INSERT INTO ledger_events (
                    event_type, account_id, instrument_id, trade_date, quantity, price, amount,
                    fees, currency, source_kind, dedup_key, occurrence_index, detail, created_at
                ) VALUES ('VALUATION', ?, ?, '2025-06-01', '10', '100', '1000', '0', 'INR',
                          'manual', ?, 0, ?, '2025-01-01')
                """,
                (aid, iid, f"v{idx}", json.dumps({"custom_value_order": order_raw})),
            )
        conn.execute(
            """
            INSERT INTO ledger_events (
                event_type, account_id, instrument_id, trade_date, quantity, price, amount,
                fees, currency, source_kind, dedup_key, occurrence_index, detail, created_at
            ) VALUES ('BUY', ?, ?, '2025-01-01', '10', '100', '1000', '0', 'INR',
                      'manual', 'b', 0, '{}', '2025-01-01')
            """,
            (aid, iid),
        )
    ledger = load_ledger(conn)
    rows = compute_holdings(ledger)
    assert len(rows) == 1 and rows[0].market_value == D("1000.00")
    conn.close()


# ----------------------------------------------------------------------------------------------
# Review B finding 3: multi-price holding state follows oldest price that counts
# ----------------------------------------------------------------------------------------------


def test_multi_price_custom_holding_is_not_exact_in_family_person_and_data_health(
    tmp_path: Path,
) -> None:
    cfg, client = _api(tmp_path)
    for pan, day, price in ((PAN_A, "2020-01-01", "2000000"), (PAN_B, "2021-02-01", "5000000")):
        r = client.post(
            "/api/manual-events",
            json={
                "pan": pan,
                "kind": "custom",
                "name": "Flat",
                "event_type": "BUY",
                "trade_date": day,
                "quantity": "1",
                "price": price,
                "amount": price,
            },
            headers=HDRS,
        )
        assert r.status_code == 200, r.text
    family = client.get("/api/holdings").json()[0]
    assert family["market_value"] == "7000000.00"
    reasons = {x["code"] for x in family["quality"]["reasons"]}
    assert "custom_price_old" in reasons
    assert family["quality"]["state"] != "exact"
    assert "Price not from today" in family["quality"]["label"]
    for pan in (PAN_A, PAN_B):
        meta = client.get("/api/meta").json()
        pid = next(p["pan_id"] for p in meta["pans"] if p["pan"] == pan)
        h = client.get(f"/api/holdings?pan_id={pid}").json()[0]
        assert "custom_price_old" in {x["code"] for x in h["quality"]["reasons"]}
    health = client.get("/api/data-health").json()
    assert health["summary"]["complete_holdings_count"] == 0
    assert health["summary"]["priced_holdings_count"] == 1
    assert any(item["code"] == "custom_price_old" for item in health["items"])


# ----------------------------------------------------------------------------------------------
# Review B finding 4: preview says units, not rupees
# ----------------------------------------------------------------------------------------------


def test_custom_preview_counts_units_not_rupees(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = (
        CHAV_HEADER
        + "Silver bars,ABCDE1234F,custom,,,Silver bars,BUY,2025-01-01,10,1000,10000,0\n"
    ).encode()
    prev = preview_import(conn, raw, "silver.csv")
    text = " ".join(prev.warnings) + " " + " ".join(d.reason for d in prev.diff_events)
    assert "Silver bars: 0 → 10 units (adds 10 units)." in text
    assert "₹10." not in text
    commit_import(conn, cfg, prev, raw)
    raw2 = (
        CHAV_HEADER
        + "Silver bars,ABCDE1234F,custom,,,Silver bars,BUY,2025-02-01,5,1000,5000,0\n"
    ).encode()
    prev2 = preview_import(conn, raw2, "silver2.csv")
    text2 = " ".join(prev2.warnings) + " " + " ".join(d.reason for d in prev2.diff_events)
    assert "adds 5 units" in text2
    assert "₹5" not in text2
    conn.close()


# ----------------------------------------------------------------------------------------------
# Cheap notes: zero is a known cost of 0 for a custom asset
# ----------------------------------------------------------------------------------------------


def test_custom_zero_cost_is_known_zero(tmp_path: Path) -> None:
    cfg, client = _api(tmp_path / "manual")
    free_id = _manual(
        client,
        name="Free gold",
        event_type="BUY",
        trade_date="2025-01-01",
        quantity="1",
        price="0",
        amount="0",
    )["event_id"]
    h = client.get("/api/holdings").json()[0]
    assert h["cost_basis"] == "0.00" and h["cost_known"] is True
    assert "cost_unknown" not in {r["code"] for r in h["quality"]["reasons"]}

    cfg2, conn = setup(tmp_path / "csv")
    raw = (
        CHAV_HEADER
        + "A,ABCDE1234F,custom,,,Free gold,BUY,2025-01-01,1,0,0,0\n"
    ).encode()
    prev = preview_import(conn, raw, "zero.csv")
    commit_import(conn, cfg2, prev, raw)
    ledger = load_ledger(conn)
    lots = __import__("chavanni.core.ledger.engine", fromlist=["replay_lots"]).replay_lots(ledger).open_lots
    assert len(lots) == 1 and lots[0].cost_known is True
    _lot = compute_holdings(ledger)[0]
    assert _lot.cost_basis == D("0") and _lot.cost_known is True

    # PATCH to zero on a custom purchase is also a known cost of 0.
    r = client.patch(f"/api/events/{free_id}", json={"amount": "5"}, headers=HDRS)
    assert r.status_code == 200 and r.json()["cost_known"] is True, r.text
    free_id = r.json()["id"]
    r = client.patch(f"/api/events/{free_id}", json={"amount": "0"}, headers=HDRS)
    assert r.status_code == 200 and r.json()["cost_known"] is True, r.text
    h2 = client.get("/api/holdings").json()[0]
    assert h2["cost_basis"] == "0.00" and h2["cost_known"] is True
    conn.close()


# ----------------------------------------------------------------------------------------------
# Review A blockers 1 and 2: a bond takes the share path, no custom trim
# ----------------------------------------------------------------------------------------------


def test_bond_statement_of_other_demat_does_not_remove_other_units(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    credit = udiff_credit_file(
        "1208160087654321", "02-01-2025", 10, "Market Buy", isin=BOND_ISIN, name=BOND_NAME
    )
    prev = preview_import(conn, credit, "d2-credit.csv")
    commit_import(conn, cfg, prev, credit)
    import_file(conn, cfg, _bond_cas("stmt-d1", "2026-10-31", qty=4, price=1100, client_id="12345678"))
    ledger = load_ledger(conn, as_of=date(2026, 12, 20))
    h = compute_holdings(ledger)[0]
    assert h.units == D("14")
    rec = [r for r in compute_reconcile(ledger) if r.isin == BOND_ISIN]
    assert rec and any(r.status == "mismatch" for r in rec)

    # Same files with a share give the same units and Reconcile state.
    cfg2, conn2 = setup(tmp_path / "share")
    s_credit = udiff_credit_file(
        "1208160087654321", "02-01-2025", 10, "Market Buy", isin=HDFC, name="HDFC BANK LTD"
    )
    prev = preview_import(conn2, s_credit, "d2-credit.csv")
    commit_import(conn2, cfg2, prev, s_credit)
    import_file(conn2, cfg2, _share_cas("stmt-d1-s", "2026-10-31", qty=4, price=1100, client_id="12345678"))
    ledger2 = load_ledger(conn2, as_of=date(2026, 12, 20))
    h2 = compute_holdings(ledger2)[0]
    assert h2.units == D("14")
    rec2 = [r for r in compute_reconcile(ledger2) if r.isin == HDFC]
    assert rec2 and any(r.status == "mismatch" for r in rec2)
    conn.close()
    conn.close()


def test_bond_full_two_demat_records_and_csv_costs_stay_whole(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path / "records")
    for bo, day, qty in (
        ("1208160087654321", "27-01-2026", 8),
        ("1208160012345678", "31-03-2026", 8),
    ):
        raw = udiff_credit_file(bo, day, qty, "Market Buy", isin=BOND_ISIN, name=BOND_NAME)
        prev = preview_import(conn, raw, f"{bo}.csv")
        commit_import(conn, cfg, prev, raw)
    import_file(conn, cfg, _bond_cas("st-d2", "2026-08-31", qty=8, price=1080, client_id="87654321"))
    import_file(conn, cfg, _bond_cas("st-d1", "2026-11-30", qty=8, price=1110, client_id="12345678"))
    ledger = load_ledger(conn, as_of=date(2026, 12, 20))
    h = compute_holdings(ledger)[0]
    assert h.units == D("16")
    assert h.market_value == D("17760")

    cfg2, conn2 = setup(tmp_path / "csvs")
    csv1 = (
        CHAV_HEADER
        + f"Broker1,{PAN},custom,{BOND_ISIN},,{BOND_NAME},BUY,2025-01-01,8,1100,8800,0\n"
        + f"Broker2,{PAN},custom,{BOND_ISIN},,{BOND_NAME},BUY,2025-01-01,10,1000,10000,0\n"
    ).encode()
    prev = preview_import(conn2, csv1, "brokers.csv")
    commit_import(conn2, cfg2, prev, csv1)
    import_file(conn2, cfg2, _bond_cas("csv-d2", "2026-08-31", qty=10, price=1080, client_id="87654321"))
    import_file(conn2, cfg2, _bond_cas("csv-d1", "2026-11-30", qty=8, price=1110, client_id="12345678"))
    ledger2 = load_ledger(conn2, as_of=date(2026, 12, 20))
    h2 = compute_holdings(ledger2)[0]
    assert h2.units == D("18") and h2.cost_basis == D("18800")
    conn.close()
    conn.close()


def test_bond_unsettled_purchase_before_statement_and_later_sale(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    csv_bytes = (
        CHAV_HEADER
        + f"Broker,{PAN},custom,{BOND_ISIN},,{BOND_NAME},BUY,2025-01-01,10,1000,10000,0\n"
        + f"Broker,{PAN},custom,{BOND_ISIN},,{BOND_NAME},BUY,2026-10-30,5,1200,6000,0\n"
    ).encode()
    prev = preview_import(conn, csv_bytes, "buys.csv")
    commit_import(conn, cfg, prev, csv_bytes)
    import_file(conn, cfg, _bond_cas("oct-st", "2026-10-31", qty=10, price=1100))
    ledger = load_ledger(conn, as_of=date(2026, 12, 20))
    h = compute_holdings(ledger)[0]
    assert h.units == D("15") and h.cost_basis == D("16000")
    assert [r.status for r in compute_reconcile(ledger) if r.isin == BOND_ISIN] == ["match"]
    import_file(conn, cfg, _bond_cas("nov-st", "2026-11-30", qty=15, price=1100))
    ledger = load_ledger(conn, as_of=date(2026, 12, 20))
    h = compute_holdings(ledger)[0]
    assert h.units == D("15") and h.cost_basis == D("16000")
    sell = (
        CHAV_HEADER
        + f"Broker,{PAN},custom,{BOND_ISIN},,{BOND_NAME},SELL,2026-12-10,8,1300,10400,0\n"
    ).encode()
    prev = preview_import(conn, sell, "sell.csv")
    commit_import(conn, cfg, prev, sell)
    ledger = load_ledger(conn, as_of=date(2026, 12, 20))
    h = compute_holdings(ledger)[0]
    assert h.units == D("7")
    rg = realized_gains(ledger, "2026-27", PAN)
    (row,) = rg.incomplete_rows
    assert row.gain == D("2400.00")
    conn.close()


def test_a_share_in_a_statements_bond_section_stays_a_share(tmp_path: Path) -> None:
    cfg, client = _api(tmp_path)
    _manual(
        client,
        kind="equity",
        isin=HDFC,
        name="HDFC Bank",
        event_type="BUY",
        trade_date="2020-01-01",
        quantity="10",
        price="1000",
        amount="10000",
    )
    conn = connect_rw(cfg.db_path)
    try:
        model = demat_cas_model(
            "2026-08-31",
            [{"client_id": "12345678", "type": "CDSL Demat Account", "bonds": [(HDFC, "HDFC BANK LTD", 4, 1050)]}],
            file_type=FileType.CDSL,
        )
        spec = cas_spec_122d("wrong-bond-section", model)
        raw = spec["raw"]
        from unittest.mock import patch

        with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model):
            prev = preview_import(conn, raw, spec["name"])
        assert not any(d.status == "problem" for d in prev.diff_events)
        with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model):
            res = commit_import(conn, cfg, prev, raw)
        assert res.inserted_events >= 1
        kind = conn.execute("SELECT kind FROM instruments WHERE isin = ?", (HDFC,)).fetchone()["kind"]
        assert kind == "equity"
    finally:
        conn.close()


def test_two_demats_same_day_different_prices_use_last_entered_for_both(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    import_file(conn, cfg, _bond_cas("d1", "2026-10-31", qty=10, price=1080, client_id="11111111"))
    import_file(conn, cfg, _bond_cas("d2", "2026-10-31", qty=10, price=1100, client_id="22222222"))
    ledger = load_ledger(conn, as_of=date(2026, 12, 20))
    h = compute_holdings(ledger)[0]
    assert h.units == D("20") and h.latest_price == D("1100")
    assert h.market_value == D("22000")  # last entered price, never the average 1090

    cfg2, conn2 = setup(tmp_path / "reverse")
    import_file(conn2, cfg2, _bond_cas("d2r", "2026-10-31", qty=10, price=1100, client_id="22222222"))
    import_file(conn2, cfg2, _bond_cas("d1r", "2026-10-31", qty=10, price=1080, client_id="11111111"))
    ledger2 = load_ledger(conn2, as_of=date(2026, 12, 20))
    h2 = compute_holdings(ledger2)[0]
    assert h2.units == D("20") and h2.latest_price == D("1080")
    assert h2.market_value == D("21600")
    conn.close()
    conn.close()


def _statement_equiv_snapshot(tmp_path: Path, kind: str, isin: str, name: str, seed: int):
    import random
    from unittest.mock import patch

    from chavanni.core.ledger.engine import compute_unmatched_sales, replay_lots

    cfg, conn = setup(tmp_path / f"{kind}-{seed}")
    rng = random.Random(seed)
    qty_buy = 8 + seed
    qty_cssell = 2 + seed % 3
    q1 = 6 + seed % 4
    q2 = 4 + seed % 5
    px1 = 1000 + seed * 10
    px2 = 1050 + seed * 15
    csv_buy = (
        CHAV_HEADER
        + f"Broker,{PAN},{kind}, {isin},,{name},BUY,2025-01-01,{qty_buy},1000,{qty_buy * 1000},0\n"
    ).replace(f", {isin},", f",{isin},").encode()
    csv_sell = (
        CHAV_HEADER
        + f"Broker,{PAN},{kind}, {isin},,{name},SELL,2025-06-01,{qty_cssell},1200,{qty_cssell * 1200},0\n"
    ).replace(f", {isin},", f",{isin},").encode()
    credit = udiff_credit_file(
        "1208160087654321", "02-01-2025", 3, "Market Buy", isin=isin, name=name
    )

    def cas_model(day: str, client_id: str, qty: int, price: int):
        body = (
            {"equities": [(isin, name, qty, price)]}
            if kind == "equity"
            else {"bonds": [(isin, name, qty, price)]}
        )
        return demat_cas_model(
            day,
            [{"client_id": client_id, "type": "CDSL Demat Account", **body}],
            file_type=FileType.CDSL,
        )

    files = [
        ("csv-buy", csv_buy, None, "csv"),
        ("csv-sell", csv_sell, None, "csv"),
        ("credit", credit, None, "csv"),
        ("cas1", b"%PDF-c1", cas_model("2026-08-31", "11111111", q1, px1), "cas"),
        ("cas2", b"%PDF-c2", cas_model("2026-09-30", "22222222", q2, px2), "cas"),
    ]
    rng.shuffle(files)
    for raw_id, raw, model, ftype in files:
        if ftype == "cas":
            with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model):
                prev = preview_import(conn, raw, raw_id + ".pdf")
                commit_import(conn, cfg, prev, raw)
        else:
            prev = preview_import(conn, raw, raw_id + ".csv")
            commit_import(conn, cfg, prev, raw)
    ledger = load_ledger(conn, as_of=date(2026, 12, 20))
    rep = replay_lots(ledger)
    holdings = compute_holdings(ledger, rep)
    h = holdings[0] if holdings else None
    lots = sorted(
        (
            lot.account_id,
            lot.acq_date,
            lot.event_type,
            lot.remaining_units,
            lot.remaining_cost,
            lot.cost_known,
            lot.acquired_known,
        )
        for lot in rep.open_lots
    )
    unmatched = sorted(
        (s.account_id, s.sell_date, s.units, s.event_type)
        for s in compute_unmatched_sales(ledger, rep)
    )
    rec = sorted(
        (r.account_id, r.as_of, r.status, r.reported_units, r.computed_units)
        for r in compute_reconcile(ledger)
    )
    result = (
        h.units if h else D("0"),
        h.cost_basis if h else None,
        lots,
        unmatched,
        rec,
    )
    conn.close()
    return result


def test_random_small_statement_ledgers_share_and_bond_match_units_lots_cost_and_reconcile(
    tmp_path: Path,
) -> None:
    for seed in range(1, 6):
        share = _statement_equiv_snapshot(tmp_path, "equity", HDFC, "HDFC BANK LTD", seed)
        bond = _statement_equiv_snapshot(tmp_path, "custom", BOND_ISIN, BOND_NAME, seed)
        assert bond == share, f"statement ledger differed for seed {seed}"


def test_sale_from_account_without_units_behaves_like_a_share(tmp_path: Path) -> None:
    snapshots = []
    for kind, extra in (
        ("custom", {"name": "Gold"}),
        ("equity", {"isin": HDFC, "name": "HDFC Bank"}),
    ):
        cfg, client = _api(tmp_path / kind)
        _manual(
            client,
            kind=kind,
            account_external_id="A1",
            event_type="BUY",
            trade_date="2025-01-01",
            quantity="2",
            price="100",
            amount="200",
            **extra,
        )
        _manual(
            client,
            kind=kind,
            account_external_id="A2",
            event_type="SELL",
            trade_date="2025-02-01",
            quantity="1",
            price="150",
            amount="150",
            **extra,
        )
        h = client.get("/api/holdings").json()[0]
        assert h["units"] == "1.0000"
        assert client.get("/api/unmatched-sales").json() == []
        conn = connect_rw(cfg.db_path)
        try:
            from chavanni.core.ledger.engine import replay_lots

            ledger = load_ledger(conn, as_of=date(2026, 12, 20))
            rep = replay_lots(ledger)
            (match,) = rep.closed_matches
            snapshots.append(
                (
                    h["units"],
                    match.account_id,
                    match.lot_account_id,
                    match.units,
                    match.cost_amount,
                )
            )
        finally:
            conn.close()
    assert snapshots[0] == snapshots[1]


# ----------------------------------------------------------------------------------------------
# Round 4: an instrument the app has keeps its kind (with a warning), never refused;
# CDSL INF priority; statement price may price a kept share.
# ----------------------------------------------------------------------------------------------


def _tradebook_bond_csv() -> bytes:
    return (
        "symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
        f"PFC-N5,{BOND_ISIN},2025-01-02,NSE,EQ,buy,10,1000,T1\n"
    ).encode()


def _import_cas_with_model(conn, cfg, raw_id: str, model, name: str):
    from unittest.mock import patch

    raw = f"%PDF-1.4 {raw_id}".encode()
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model):
        prev = preview_import(conn, raw, name)
        res = commit_import(conn, cfg, prev, raw)
    return prev, res


def test_bond_from_tradebook_keeps_equity_kind_gets_statement_and_statement_price_in_both_orders(
    tmp_path: Path,
) -> None:
    model = demat_cas_model(
        "2026-10-31",
        [{"client_id": "12345678", "type": "CDSL Demat Account", "bonds": [(BOND_ISIN, BOND_NAME, 15, 1100)]}],
        file_type=FileType.CDSL,
    )
    for tradebook_first in (True, False):
        cfg, conn = setup(tmp_path / ("trade-first" if tradebook_first else "stmt-first"))
        if tradebook_first:
            import_file(conn, cfg, {"raw": _tradebook_bond_csv(), "name": "tradebook.csv", "pan": PAN})
            prev, _res = _import_cas_with_model(conn, cfg, "stmt", model, "stmt.pdf")
            assert any("calls" in w and "custom asset" in w.lower() and "share" in w.lower() for w in prev.warnings)
        else:
            _import_cas_with_model(conn, cfg, "stmt", model, "stmt.pdf")
            import_file(conn, cfg, {"raw": _tradebook_bond_csv(), "name": "tradebook.csv", "pan": PAN})
            # The warning is produced in the tradebook preview; verify via a fresh preview on the
            # same file after undo is not needed here: import_file checked commit succeeded.
            prev = preview_import(conn, _tradebook_bond_csv(), "tradebook2.csv")
            # A second identical copy is a duplicate but still carries the kind warning.
            assert any("calls" in w and "share" in w.lower() and "custom asset" in w.lower() for w in prev.warnings)
        ledger = load_ledger(conn, as_of=date(2026, 12, 20))
        h = compute_holdings(ledger)[0]
        assert h.units == D("15")
        assert h.isin == BOND_ISIN
        assert h.market_value == D("16500")
        rec = [r for r in compute_reconcile(ledger) if r.isin == BOND_ISIN]
        assert rec and rec[0].status == "match" and rec[0].reported_units == rec[0].computed_units == D("15")
        kind = conn.execute("SELECT kind FROM instruments WHERE isin = ?", (BOND_ISIN,)).fetchone()["kind"]
        assert kind == ("equity" if tradebook_first else "custom")
        conn.close()


def test_unidentified_bond_credit_then_statement_matches_and_keeps_kind(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    credit = udiff_credit_file(
        "1208160012345678", "02-01-2025", 10, "Market Buy", isin=BOND_ISIN, name="8.20 PFC 2031"
    )
    prev = preview_import(conn, credit, "credit.csv")
    commit_import(conn, cfg, prev, credit)
    model = demat_cas_model(
        "2026-10-31",
        [{"client_id": "12345678", "type": "CDSL Demat Account", "bonds": [(BOND_ISIN, BOND_NAME, 10, 1100)]}],
        file_type=FileType.CDSL,
    )
    prev, _res = _import_cas_with_model(conn, cfg, "stmt", model, "stmt.pdf")
    assert any("custom asset" in w.lower() and "share" in w.lower() for w in prev.warnings)
    ledger = load_ledger(conn, as_of=date(2026, 12, 20))
    h = compute_holdings(ledger)[0]
    assert h.units == D("10")
    rec = [r for r in compute_reconcile(ledger) if r.isin == BOND_ISIN]
    assert rec and rec[0].status == "match"
    assert rec[0].reported_units == rec[0].computed_units == D("10")
    conn.close()


def test_debt_fund_cdsl_file_stays_mutual_fund_and_bond_name_never_makes_it_custom(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path / "fund")
    fund = "INF179K01XD8"
    name = "HDFC CORPORATE BOND FUND DIRECT GROWTH"
    credit = udiff_credit_file("1208160012345678", "02-01-2025", 10, "Market Buy", isin=fund, name=name)
    prev = preview_import(conn, credit, "credit.csv")
    commit_import(conn, cfg, prev, credit)
    row = conn.execute("SELECT kind FROM instruments WHERE isin = ?", (fund,)).fetchone()
    assert row is not None and row["kind"] == "mutual_fund"
    assert compute_holdings(load_ledger(conn))[0].units == D("10")
    # A debit file reduces the fund to 6 units.
    debit = (
        f'"BO ID","1208160012345678"\n"PAN","{PAN}"\n\n'
        '"Txn Date","Settlement ID","ISIN","Security Description","Debit/Credit","Quantity",'
        '"Current Balance","Counter Party BO ID","Description"\n'
        f'"02-02-2025","S1","{fund}","{name}","DR","4.000","6.000",'
        '"1208160000000000","Market Sale"\n'
    ).encode()
    prev = preview_import(conn, debit, "debit.csv")
    commit_import(conn, cfg, prev, debit)
    assert compute_holdings(load_ledger(conn))[0].units == D("6")

    # A made-up bond fund ISIN not in the fund list is still inferred as mutual_fund from INF.
    cfg2, conn2 = setup(tmp_path / "bond-fund")
    made_up = "INF999Z01AA1"
    raw = udiff_credit_file(
        "1208160012345678", "02-01-2025", 5, "Market Buy", isin=made_up, name="HDFC BANKING PSU BOND FUND"
    )
    prev = preview_import(conn2, raw, "bf.csv")
    commit_import(conn2, cfg2, prev, raw)
    row2 = conn2.execute("SELECT kind FROM instruments WHERE isin = ?", (made_up,)).fetchone()
    assert row2 is not None and row2["kind"] == "mutual_fund"
    conn.close()
    conn2.close()


def test_instrument_keeps_its_kind_after_an_undo_and_the_next_file_counts_right(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    row = f"Broker,{PAN},{{kind}},{BOND_ISIN},,{BOND_NAME},BUY,2025-01-01,10,1000,10000,0\n"
    wrong = (CHAV_HEADER + row.format(kind="equity")).encode()
    prev = preview_import(conn, wrong, "wrong.csv")
    res = commit_import(conn, cfg, prev, wrong)
    reverse_import(conn, res.import_file_id)
    right = (CHAV_HEADER + row.format(kind="custom")).encode()
    prev2 = preview_import(conn, right, "right.csv")
    assert len([w for w in prev2.warnings if "the app keeps it as a share" in w]) == 1
    commit_import(conn, cfg, prev2, right)
    assert _kind_of(conn, BOND_ISIN) == "equity"
    import_file(conn, cfg, _bond_cas("stmt", "2026-10-31", qty=10, price=1100))
    ledger = load_ledger(conn, as_of=date(2026, 12, 20))
    (h,) = compute_holdings(ledger)
    assert (h.units, h.cost_basis, h.market_value) == (D("10"), D("10000"), D("11000"))
    rec = [r for r in compute_reconcile(ledger) if r.isin == BOND_ISIN]
    assert rec and rec[0].status == "match"
    conn.close()


def _kind_of(conn, isin: str) -> str:
    return str(conn.execute("SELECT kind FROM instruments WHERE isin = ?", (isin,)).fetchone()["kind"])


def _csv_row(kind: str, isin: str, name: str, side: str, day: str, qty: int, price: int) -> bytes:
    return (
        CHAV_HEADER + f"Broker,{PAN},{kind},{isin},,{name},{side},{day},{qty},{price},{qty * price},0\n"
    ).encode()


def _import_csv(conn, cfg, raw: bytes, name: str) -> list[str]:
    prev = preview_import(conn, raw, name)
    commit_import(conn, cfg, prev, raw)
    return [w for w in prev.warnings if w.startswith("The file calls ")]


def _assert_share_sale(conn, isin: str, units: str, cost: str, gain: str) -> None:
    ledger = load_ledger(conn, as_of=date(2026, 12, 20))
    held = {h.isin: h for h in compute_holdings(ledger)}
    assert (held[isin].units, held[isin].cost_basis) == (D(units), D(cost))
    report = realized_gains(ledger, "2026-27", PAN)
    assert [r.gain for r in report.rows] == [D(gain)]
    assert not report.incomplete_rows


def test_catalogue_share_and_fund_never_become_custom(tmp_path: Path) -> None:
    """The price feeds store every listed share and fund before any file mentions them."""
    cfg, conn = setup(tmp_path)
    fund = "INF999Z01AB9"
    with write_tx(conn):
        conn.execute(
            "INSERT INTO instruments (kind, isin, ticker, exchange, name, currency) "
            "VALUES ('equity', ?, 'HDFCBANK', 'NSE', 'HDFC Bank', 'INR')",
            (HDFC,),
        )
        conn.execute(
            "INSERT INTO instruments (kind, isin, exchange, name, currency) "
            "VALUES ('mutual_fund', ?, 'AMFI', 'Test Corporate Bond Fund', 'INR')",
            (fund,),
        )
    buy = _csv_row("custom", HDFC, "HDFC Bank", "BUY", "2024-01-01", 10, 1000)
    assert len(_import_csv(conn, cfg, buy, "buy.csv")) == 1
    sell = _csv_row("equity", HDFC, "HDFC Bank", "SELL", "2026-06-01", 4, 1600)
    assert _import_csv(conn, cfg, sell, "sell.csv") == []
    assert _kind_of(conn, HDFC) == "equity"
    _assert_share_sale(conn, HDFC, "6", "6000", "2400")
    units = _csv_row("custom", fund, "Test Corporate Bond Fund", "BUY", "2024-01-01", 100, 10)
    assert len(_import_csv(conn, cfg, units, "fund.csv")) == 1
    assert _kind_of(conn, fund) == "mutual_fund"
    conn.close()


@pytest.mark.parametrize(
    ("action", "old_isin", "new_isin", "sold", "price", "units", "cost", "gain"),
    [
        # 10 bought at 1,000; 4 sold at 1,600 under the new ISIN: 6,400 - 4,000.
        ({"action_kind": "ISIN_CHANGE"}, "INE040A01026", HDFC, 4, 1600, "6", "6000", "2400"),
        # 20% of 10,000 goes to 10 new shares: 5 sold at 300 is 1,500 - 1,000.
        (
            {"action_kind": "DEMERGER", "retained_cost_pct": "80", "new_name": "NewCo"},
            HDFC, "INE999Z01012", 5, 300, "5", "1000", "500",
        ),
    ],
)  # fmt: skip
def test_new_isin_and_new_company_never_become_custom(
    tmp_path: Path, action: dict, old_isin: str, new_isin: str, sold: int, price: int, units: str, cost: str, gain: str
) -> None:
    cfg, client = _api(tmp_path)
    conn = connect_rw(cfg.db_path)
    _import_csv(conn, cfg, _csv_row("equity", old_isin, "HDFC Bank", "BUY", "2018-06-01", 10, 1000), "buy.csv")
    old = conn.execute("SELECT id FROM instruments WHERE isin = ?", (old_isin,)).fetchone()["id"]
    body = {"instrument_id": old, "ex_date": "2019-09-19", "ratio_num": "1", "ratio_den": "1", "new_isin": new_isin}
    r = client.post("/api/corporate-actions", json={**body, **action}, headers=HDRS)
    assert r.status_code == 200, r.text
    name = str(action.get("new_name") or "HDFC Bank")
    sale = _csv_row("custom", new_isin, name, "SELL", "2026-06-01", sold, price)
    assert len(_import_csv(conn, cfg, sale, "sell.csv")) == 1
    assert _kind_of(conn, new_isin) == "equity"
    _assert_share_sale(conn, new_isin, units, cost, gain)
    conn.close()


@pytest.mark.parametrize("statement", [False, True])
def test_a_share_isin_is_a_share_whatever_a_file_calls_it(tmp_path: Path, statement: bool) -> None:
    """A wrong file for a share the app doesn't know yet, undone, must not leave a custom asset."""
    cfg, conn = setup(tmp_path)
    isin, name = "INE758T01015", "ZOMATO LIMITED NCD"
    if statement:
        bonds = [(isin, name, 10, 100)]
        model = demat_cas_model("2024-01-31", [{"client_id": "12345678", "bonds": bonds}])
        _prev, res = _import_cas_with_model(conn, cfg, "wrong", model, "wrong.pdf")
    else:
        raw = udiff_credit_file("1208160012345678", "02-01-2024", 10, "Market Buy", isin=isin, name=name)
        res = commit_import(conn, cfg, preview_import(conn, raw, "wrong.csv"), raw)
    assert _kind_of(conn, isin) == "equity"
    reverse_import(conn, res.import_file_id)
    assert _import_csv(conn, cfg, _csv_row("equity", isin, "Zomato", "BUY", "2024-01-01", 10, 100), "buy.csv") == []
    _import_csv(conn, cfg, _csv_row("equity", isin, "Zomato", "SELL", "2026-06-01", 6, 200), "sell.csv")
    _assert_share_sale(conn, isin, "4", "400", "600")
    conn.close()


def test_new_listed_etf_called_custom_is_an_etf_and_statement_price_never_values_an_sgb(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    etf = "INF109KA1962"
    assert len(_import_csv(conn, cfg, _csv_row("custom", etf, "Some ETF", "BUY", "2024-01-01", 10, 100), "etf.csv")) == 1
    assert _kind_of(conn, etf) == "etf"
    sgb = "IN0020200153"
    bonds = [(sgb, "Sovereign Gold Bond 2.5% Sep 2028", 10, 3050)]
    model = demat_cas_model("2026-10-31", [{"client_id": "12345678", "bonds": bonds}])
    import_file(conn, cfg, cas_spec_122d("sgb", model))
    iid = conn.execute("SELECT id FROM instruments WHERE isin = ?", (sgb,)).fetchone()["id"]
    with write_tx(conn):
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, price, source) VALUES (?, '2026-10-30', '3010', 'nse_bhavcopy')",
            (iid,),
        )
    held = {h.isin: h for h in compute_holdings(load_ledger(conn, as_of=date(2026, 12, 20)))}
    assert held[sgb].market_value == D("30100")  # the exchange price, as before
    conn.close()


def test_web_and_cli_import_warn_and_do_not_change_existing_share_kind(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg, client = _api(tmp_path / "web")
    _manual(
        client,
        kind="equity",
        isin=HDFC,
        name="HDFC Bank",
        event_type="BUY",
        trade_date="2020-01-01",
        quantity="10",
        price="1000",
        amount="10000",
    )
    wrong = (
        CHAV_HEADER
        + f"B,{PAN_A},custom,{HDFC},,HDFC Bank,BUY,2026-01-01,1,1500,1500,0\n"
    ).encode()
    prev = client.post(
        "/api/imports/preview",
        files={"file": ("wrong.csv", wrong, "text/csv")},
        headers=HDRS,
    )
    assert prev.status_code == 200, prev.text
    body = prev.json()
    assert any("calls HDFC Bank" in w and "share" in w.lower() for w in body["warnings"])
    done = client.post(
        "/api/imports/commit",
        json={"preview_token": body["preview_token"]},
        headers=HDRS,
    )
    assert done.status_code == 200, done.text
    conn = connect_rw(cfg.db_path)
    assert conn.execute("SELECT kind FROM instruments WHERE isin = ?", (HDFC,)).fetchone()["kind"] == "equity"
    assert conn.execute("SELECT count(*) FROM ledger_events WHERE event_type != 'REVERSAL'").fetchone()[0] == 2
    conn.close()

    # CLI uses the same preview warning and keeps the existing share kind.
    cfg2, client2 = _api(tmp_path / "cli")
    _manual(
        client2,
        kind="equity",
        isin=HDFC,
        name="HDFC Bank",
        event_type="BUY",
        trade_date="2020-01-01",
        quantity="10",
        price="1000",
        amount="10000",
    )
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(cfg2.data_dir))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(cfg2.config_dir))
    monkeypatch.setenv("HOME", str(tmp_path / "cli-home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cli-xdg"))
    csv_path = tmp_path / "cli-wrong.csv"
    csv_path.write_bytes(wrong)
    from chavanni.cli import main as cli_main

    monkeypatch.setattr(cli_main.import_prices, "instruments_needing_prices", lambda _conn: [])
    try:
        cli_main.main(["import", str(csv_path), "--commit", "--pan", PAN])
    except SystemExit as exc:
        assert exc.code in (None, 0)
    out = capsys.readouterr().out
    assert "The file calls HDFC Bank a custom asset; the app keeps it as a share." in out
    conn2 = connect_rw(cfg2.db_path)
    assert conn2.execute("SELECT kind FROM instruments WHERE isin = ?", (HDFC,)).fetchone()["kind"] == "equity"
    conn2.close()


def test_archive_roundtrip_keeps_tradebook_share_kind_and_statement_price(tmp_path: Path) -> None:
    from unittest.mock import patch

    model = demat_cas_model(
        "2026-10-31",
        [{"client_id": "12345678", "type": "CDSL Demat Account", "bonds": [(BOND_ISIN, BOND_NAME, 15, 1100)]}],
        file_type=FileType.CDSL,
    )
    cfg, conn = setup(tmp_path / "source")
    import_file(conn, cfg, {"raw": _tradebook_bond_csv(), "name": "tradebook.csv", "pan": PAN})
    raw = b"%PDF-1.4 stmt"
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model):
        prev = preview_import(conn, raw, "stmt.pdf")
        commit_import(conn, cfg, prev, raw)
    archive = export_ledger_archive(conn)
    conn.close()
    cfg2, conn2 = setup(tmp_path / "dest")
    prev2 = preview_import(conn2, archive, "ledger.zip")
    commit_import(conn2, cfg2, prev2, archive)
    row = conn2.execute("SELECT kind FROM instruments WHERE isin = ?", (BOND_ISIN,)).fetchone()
    assert row["kind"] == "equity"
    ledger = load_ledger(conn2, as_of=date(2026, 12, 20))
    h = compute_holdings(ledger)[0]
    assert h.units == D("15") and h.market_value == D("16500")
    rec = [r for r in compute_reconcile(ledger) if r.isin == BOND_ISIN]
    assert rec and rec[0].status == "match"
    conn2.close()


def test_classification_and_actions_stay_after_undo_and_a_file_with_another_kind(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    wrong = (
        CHAV_HEADER
        + f"Broker,{PAN},equity,{BOND_ISIN},,{BOND_NAME},BUY,2025-01-01,10,1000,10000,0\n"
    ).encode()
    prev = preview_import(conn, wrong, "wrong.csv")
    res = commit_import(conn, cfg, prev, wrong)
    iid = int(conn.execute("SELECT id FROM instruments WHERE isin = ?", (BOND_ISIN,)).fetchone()["id"])
    with write_tx(conn):
        conn.execute(
            "INSERT INTO scheme_classification (instrument_id, effective_from, effective_to, basis, source) "
            "VALUES (?, '2025-04-01', NULL, 'specified_mf', 'user')",
            (iid,),
        )
        conn.execute(
            "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, ratio_den, detail, source, created_at) "
            "VALUES (?, 'BONUS', '2025-05-01', '1', '1', '{}', 'manual', '2025-01-01')",
            (iid,),
        )
    reverse_import(conn, res.import_file_id)
    right = (
        CHAV_HEADER
        + f"Broker,{PAN},custom,{BOND_ISIN},,{BOND_NAME},BUY,2025-01-01,10,1000,10000,0\n"
    ).encode()
    prev2 = preview_import(conn, right, "right.csv")
    commit_import(conn, cfg, prev2, right)
    assert conn.execute("SELECT kind FROM instruments WHERE id = ?", (iid,)).fetchone()["kind"] == "equity"
    assert conn.execute(
        "SELECT basis, source FROM scheme_classification WHERE instrument_id = ?", (iid,)
    ).fetchone() is not None
    assert conn.execute("SELECT count(*) FROM corporate_actions WHERE instrument_id = ?", (iid,)).fetchone()[0] == 1
    compute_holdings(load_ledger(conn, as_of=date(2026, 12, 20)))
    conn.close()


def _mixed_source_snapshot(
    tmp_path: Path,
    app_kind: str,
    isin: str,
    name: str,
    seed: int,
    *,
    canonical: bool,
) -> tuple[object, ...]:
    import random
    from unittest.mock import patch

    rng = random.Random(seed)
    cfg, conn = setup(tmp_path / f"{('control' if canonical else 'mixed')}-{app_kind}-{seed}")
    file_kinds = (
        [app_kind] * 3
        if canonical
        else [rng.choice([app_kind, "custom", "equity", "mutual_fund"]) for _ in range(3)]
    )
    buy_qty = 6 + seed
    sell_qty = 2 + seed % 3
    statement_qty = 5 + seed % 4
    files: list[tuple[str, str, bytes, object]] = []
    files.append(
        (
            "csv-buy.csv",
            "csv",
            (
                CHAV_HEADER
                + f"A1,{PAN},{file_kinds[0]},{isin},,{name},BUY,2025-01-01,{buy_qty},1000,{buy_qty * 1000},0\n"
            ).encode(),
            None,
        )
    )
    files.append(
        (
            "csv-sell.csv",
            "csv",
            (
                CHAV_HEADER
                + f"A1,{PAN},{file_kinds[1]},{isin},,{name},SELL,2025-03-01,{sell_qty},1200,{sell_qty * 1200},0\n"
            ).encode(),
            None,
        )
    )
    credit = udiff_credit_file(
        "1208160012345678", "02-01-2025", 3, "Market Buy", isin=isin, name=name
    )
    files.append(("credit.csv", "csv", credit, None))
    if app_kind == "equity":
        cas = demat_cas_model(
            "2026-08-31",
            [{"client_id": "12345678", "type": "CDSL Demat Account", "equities": [(isin, name, statement_qty, 1100)]}],
            file_type=FileType.CDSL,
        )
    else:
        cas = demat_cas_model(
            "2026-08-31",
            [
                {
                    "client_id": "12345678",
                    "type": "CDSL Demat Account",
                    "mutual_funds": [
                        {"isin": isin, "name": name, "units": statement_qty, "nav": 1100}
                    ],
                }
            ],
            file_type=FileType.CDSL,
        )
    files.append(("stmt.pdf", "cas", b"%PDF-1.4 mixed-stmt", cas))
    rng.shuffle(files)
    for fname, ftype, raw, model in files:
        if ftype == "cas":
            with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model):
                prev = preview_import(conn, raw, fname)
                answers = {g.group_key: "add" for g in prev.depository_groups if g.needs_answer}
                confs = {u.account_key: PAN for u in prev.unconfirmed_accounts}
                commit_import(conn, cfg, prev, raw, pan_confirmations=confs, depository_answers=answers)
        else:
            prev = preview_import(conn, raw, fname)
            answers = {g.group_key: "add" for g in prev.depository_groups if g.needs_answer}
            confs = {u.account_key: PAN for u in prev.unconfirmed_accounts}
            commit_import(conn, cfg, prev, raw, pan_confirmations=confs, depository_answers=answers)
    ledger = load_ledger(conn, as_of=date(2026, 12, 20))
    holdings = compute_holdings(ledger)
    h = holdings[0] if holdings else None
    rec = sorted(
        (r.as_of, r.status, r.reported_units, r.computed_units)
        for r in compute_reconcile(ledger)
    )
    kinds = sorted(r["kind"] for r in conn.execute("SELECT kind FROM instruments WHERE isin = ?", (isin,)))
    result = (
        h.units if h else D("0"),
        h.cost_basis if h else None,
        tuple(rec),
        tuple(kinds),
    )
    conn.close()
    return result


def test_random_mixed_source_kinds_keep_share_and_fund_out_of_custom(tmp_path: Path) -> None:
    share_isin, share_name = "INE001A01036", "HDFC BANK LTD"
    fund_isin, fund_name = "INF179K01XD8", "HDFC CORPORATE BOND FUND DIRECT GROWTH"
    for seed in range(1, 4):
        share_control = _mixed_source_snapshot(
            tmp_path, "equity", share_isin, share_name, seed, canonical=True
        )
        share_mixed = _mixed_source_snapshot(
            tmp_path, "equity", share_isin, share_name, seed, canonical=False
        )
        assert share_mixed[:3] == share_control[:3]
        assert share_control[0] > D("0")
        assert share_mixed[3] == ("equity",)
        fund_control = _mixed_source_snapshot(
            tmp_path, "mutual_fund", fund_isin, fund_name, seed, canonical=True
        )
        fund_mixed = _mixed_source_snapshot(
            tmp_path, "mutual_fund", fund_isin, fund_name, seed, canonical=False
        )
        assert fund_mixed[:3] == fund_control[:3]
        assert fund_mixed[3] == ("mutual_fund",)
