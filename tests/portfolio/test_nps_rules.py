"""NPS scheme change rules: atomic edits, backdating, per-scheme returns, NAV limits,
masking by account kind, feed off by default and notes.

All PRANs, PANs, people, schemes, managers and figures are made up.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.account_labels import account_label
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw
from chavanni.core.db.migrate import migrate
from chavanni.core.feeds.immediate import refresh_instruments
from chavanni.core.feeds.nps import parse_nps_nav_zip, sync_nps_nav
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.log_redaction import PanRedactingFilter, redact_text
from chavanni.core.settings import get_app_settings
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "ABCDE1234F"
OTHER_PAN = "FGHIJ5678K"
PRAN = "110000000041"
OTHER_PRAN = "220000000087"
TODAY = date(2026, 12, 18)
ORIGIN = {"Origin": "https://localhost"}

@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime.combine(TODAY, datetime.min.time(), tzinfo=UTC).replace(hour=6)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)

def _cfg(tmp_path: Path, name: str = "a") -> Config:
    cfg = Config.load(data_dir=tmp_path / name / "data", config_dir=tmp_path / name / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg

def _client(cfg: Config) -> TestClient:
    conn = connect_rw(cfg.db_path)
    try:
        sess = create_session(conn, scope="full")
    finally:
        conn.close()
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client

def _contribute(
    client: TestClient,
    *,
    pan: str = PAN,
    pran: str = PRAN,
    tier: str = "I",
    scheme_code: str = "SM001003",
    manager: str = "SBI Pension Funds",
    asset_class: str = "E",
    name: str = "SBI NPS Scheme E Tier I",
    day: str = "2025-04-10",
    qty: str = "100",
    price: str = "20",
    amount: str | None = None,
    employee: str | None = None,
    employer: str | None = None,
    voluntary: str | None = None,
):
    body = {
        "pan": pan,
        "pran": pran,
        "tier": tier,
        "scheme_code": scheme_code,
        "pension_fund_manager": manager,
        "asset_class": asset_class,
        "name": name,
        "trade_date": day,
        "quantity": qty,
        "price": price,
        "amount": amount if amount is not None else str(Decimal(qty) * Decimal(price)),
        "fees": "0",
    }
    if employee is not None:
        body["employee_amount"] = employee
    if employer is not None:
        body["employer_amount"] = employer
    if voluntary is not None:
        body["voluntary_amount"] = voluntary
    return client.post("/api/nps/contributions", json=body, headers=ORIGIN)

def _scheme_change(
    client: TestClient,
    *,
    from_instrument_id: int,
    to_scheme_code: str = "SM001007",
    to_tier: str = "I",
    to_asset_class: str = "C",
    to_manager: str = "SBI Pension Funds",
    day: str = "2026-01-10",
    qty: str = "120",
    units_in: str | None = None,
    pran: str = PRAN,
    pan: str = PAN,
):
    return client.post(
        "/api/nps/scheme-changes",
        json={
            "pan": pan,
            "pran": pran,
            "from_instrument_id": from_instrument_id,
            "trade_date": day,
            "units_out": qty,
            "units_in": units_in if units_in is not None else qty,
            "to_scheme_code": to_scheme_code,
            "to_pension_fund_manager": to_manager,
            "to_asset_class": to_asset_class,
            "to_tier": to_tier,
        },
        headers=ORIGIN,
    )

def _set_nav(client: TestClient, instrument_id: int, price: str = "25", day: str = "2026-12-18"):
    return client.post(
        f"/api/nps/schemes/{instrument_id}/nav",
        json={"as_of": day, "price": price},
        headers=ORIGIN,
    )

def _move_setup(client: TestClient) -> tuple[int, int, list[dict]]:
    """100 @20 and 50 @22 in scheme E, then move 120 to scheme C. Returns (E, C, events)."""
    c1 = _contribute(client, day="2025-04-10", qty="100", price="20", amount="2000")
    assert c1.status_code == 200, c1.text
    c2 = _contribute(client, day="2025-08-10", qty="50", price="22", amount="1100")
    assert c2.status_code == 200, c2.text
    inst_e = c1.json()["instrument_id"]
    assert c2.json()["instrument_id"] == inst_e
    r = _scheme_change(client, from_instrument_id=inst_e, qty="120", day="2026-01-10")
    assert r.status_code == 200, r.text
    inst_c = r.json()["to_instrument_id"]
    assert _set_nav(client, inst_e, "25").status_code == 200
    assert _set_nav(client, inst_c, "25").status_code == 200
    return inst_e, inst_c, client.get("/api/events?limit=5000").json()

def _values(client: TestClient) -> tuple[Decimal, Decimal]:
    holdings = client.get("/api/holdings").json()
    net = sum((Decimal(h["market_value"]) for h in holdings if h["market_value"] is not None), Decimal("0"))
    cost = sum((Decimal(h["cost_basis"]) for h in holdings if h["cost_basis"] is not None), Decimal("0"))
    return net, cost

def _snapshot_changes(client: TestClient) -> dict[str, object]:
    return {
        "holdings": client.get("/api/holdings").json(),
        "events": client.get("/api/events?limit=5000").json(),
    }

# ----------------------------------------------------------------------------------------------
# 1. A scheme change is one thing
# ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("which", ["out", "in"])
def test_deleting_any_scheme_change_row_deletes_all_legs(tmp_path: Path, which: str) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    inst_e, inst_c, events = _move_setup(client)
    assert _values(client) == (Decimal("3750"), Decimal("3100"))
    change_rows = [e for e in events if e["nps_scheme_change"]]
    assert len(change_rows) == 2  # one TRANSFER_OUT and one TRANSFER_IN
    target = next(
        e for e in change_rows
        if e["event_type"] == ("TRANSFER_OUT" if which == "out" else "TRANSFER_IN")
    )
    r = client.request(
        "DELETE", f"/api/events/{target['id']}", json={}, headers=ORIGIN
    )
    assert r.status_code == 200, r.text
    assert r.json()["reversed_events"] == 2
    assert "scheme change" in (r.json().get("message") or "").lower()
    # Back to the two original contributions, no destination units.
    remaining = [e for e in client.get("/api/events?limit=5000").json() if not e.get("nps_scheme_change")]
    assert len(remaining) == 2
    holdings = client.get("/api/holdings").json()
    assert [h["kind"] for h in holdings] == ["nps"]
    assert holdings[0]["instrument_id"] == inst_e
    assert holdings[0]["units"] == "150.0000"
    assert _values(client) == (Decimal("3750"), Decimal("3100"))

def test_bulk_delete_one_leg_and_remove_instrument_delete_whole_change(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    inst_e, inst_c, events = _move_setup(client)
    out = next(e for e in events if e["event_type"] == "TRANSFER_OUT" and e["nps_scheme_change"])
    r = client.post("/api/events/bulk-delete", json={"event_ids": [out["id"]]}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    assert r.json()["reversed_events"] == 2
    assert len([e for e in client.get("/api/events?limit=5000").json() if e["nps_scheme_change"]]) == 0

    # Re-create the change, then remove the destination instrument: every leg goes too.
    r = _scheme_change(client, from_instrument_id=inst_e, qty="120", day="2026-01-10")
    assert r.status_code == 200, r.text
    r = client.post(
        f"/api/instruments/{inst_c}/remove",
        json={"pan": PAN, "ignore_future_imports": False, "clear_snapshots": False},
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    active = client.get("/api/events?limit=5000").json()
    assert [e for e in active if e["nps_scheme_change"]] == []
    # Source contributions remain; destination scheme had no other events.
    assert all(e["instrument_id"] == inst_e for e in active)

@pytest.mark.parametrize("which", ["out", "in"])
def test_editing_one_scheme_change_leg_is_refused(tmp_path: Path, which: str) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    _inst_e, _inst_c, events = _move_setup(client)
    row = next(
        e for e in events
        if e["nps_scheme_change"] and e["event_type"] == ("TRANSFER_OUT" if which == "out" else "TRANSFER_IN")
    )
    before = _snapshot_changes(client)
    r = client.patch(
        f"/api/events/{row['id']}",
        json={"quantity": "20" if which == "out" else "500", "amount": "400", "price": "20"},
        headers=ORIGIN,
    )
    assert r.status_code == 400, r.text
    msg = r.json()["detail"].lower()
    assert "scheme change" in msg and ("delete" in msg or "enter it again" in msg)
    assert _snapshot_changes(client) == before

def test_earlier_contribution_and_charge_can_be_edited_after_a_later_change(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    c1 = _contribute(client, day="2025-04-10", qty="100", price="20", amount="2000")
    assert c1.status_code == 200
    inst = c1.json()["instrument_id"]
    ch = client.post(
        "/api/nps/charges",
        json={"pan": PAN, "pran": PRAN, "instrument_id": inst, "trade_date": "2025-06-01", "quantity": "10"},
        headers=ORIGIN,
    )
    assert ch.status_code == 200, ch.text
    change = _scheme_change(client, from_instrument_id=inst, qty="50", day="2026-01-10")
    assert change.status_code == 200, change.text
    inst_c = change.json()["to_instrument_id"]
    assert _set_nav(client, inst, "25").status_code == 200
    assert _set_nav(client, inst_c, "25").status_code == 200
    # Editing the earlier contribution is allowed; the carried cost follows the new amount.
    r = client.patch(
        f"/api/events/{c1.json()['event_id']}",
        json={"amount": "4000", "price": "40", "confirm_shortfall": True},
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    h = {x["instrument_id"]: x for x in client.get("/api/holdings").json() if x["kind"] == "nps"}
    total_cost = Decimal(h[inst]["cost_basis"]) + Decimal(h[inst_c]["cost_basis"])
    assert total_cost.quantize(Decimal("0.01")) == Decimal("4000.00")
    # Editing the earlier charge is allowed too, and the total stays the contribution's 4000.
    r = client.patch(
        f"/api/events/{ch.json()['event_id']}",
        json={"quantity": "5", "confirm_shortfall": True},
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    h = {x["instrument_id"]: x for x in client.get("/api/holdings").json() if x["kind"] == "nps"}
    total_cost = Decimal(h[inst]["cost_basis"]) + Decimal(h[inst_c]["cost_basis"])
    assert total_cost.quantize(Decimal("0.01")) == Decimal("4000.00")
    # Editing only the contribution split (total unchanged) is also allowed.
    c2 = _contribute(client, day="2025-04-10", qty="10", price="20", amount="200", employee="200")
    assert c2.status_code == 200
    r = client.patch(
        f"/api/events/{c2.json()['event_id']}",
        json={"employee_amount": "100", "employer_amount": "100", "voluntary_amount": "0"},
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text

def test_deleting_an_earlier_scheme_change_recomputes_the_later_change(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    c = _contribute(client, qty="100", price="20", amount="2000")
    assert c.status_code == 200
    a = c.json()["instrument_id"]
    first = _scheme_change(
        client, from_instrument_id=a, qty="100", day="2025-09-01", to_scheme_code="SM001021"
    )
    assert first.status_code == 200, first.text
    b = first.json()["to_instrument_id"]
    second = _scheme_change(
        client, from_instrument_id=b, qty="50", day="2026-01-10", to_scheme_code="SM001022"
    )
    assert second.status_code == 200, second.text
    c_inst = second.json()["to_instrument_id"]
    for iid in (a, b, c_inst):
        assert _set_nav(client, iid, "25").status_code == 200
    first_rows = [e for e in client.get("/api/events?limit=5000").json() if e.get("nps_change_id") == first.json()["change_id"]]
    r = client.request("DELETE", f"/api/events/{first_rows[0]['id']}", json={"confirm_shortfall": True}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    assert r.json()["reversed_events"] == 2
    holdings = {h["instrument_id"]: h for h in client.get("/api/holdings").json() if h["kind"] == "nps"}
    assert holdings[a]["units"] == "100.0000"
    assert holdings[a]["cost_basis"] == "2000.00"
    assert holdings[c_inst]["units"] == "50.0000"
    assert holdings[c_inst]["cost_basis"] is None
    assert holdings[c_inst]["cost_unknown_units"] == "50.0000"
    assert b not in holdings

def test_undo_import_reverses_all_legs_of_a_scheme_change(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    csv_text = (
        b"account,pan,kind,ticker,name,event_type,trade_date,quantity,price,amount,fees,"
        b"scheme_code,pension_fund_manager,asset_class,nps_tier\n"
        b"110000000041,ABCDE1234F,nps,SM001003,SBI NPS E,BUY,2025-04-10,100,20,2000,0,SM001003,SBI Pension Funds,E,I\n"
        b"110000000041,ABCDE1234F,nps,SM001007,SBI NPS C,BUY,2025-05-10,50,25,1250,0,SM001007,SBI Pension Funds,C,I\n"
        b"110000000041,ABCDE1234F,nps,SM001003,SBI NPS E,TRANSFER_OUT,2026-01-10,50,20,1000,0,SM001003,SBI Pension Funds,E,I\n"
        b"110000000041,ABCDE1234F,nps,SM001007,SBI NPS C,TRANSFER_IN,2026-01-10,50,20,1000,0,SM001007,SBI Pension Funds,C,I\n"
    )
    r = client.post("/api/imports/preview", files={"file": ("nps.csv", csv_text, "text/csv")}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    body = r.json()
    confs = {u["account_key"]: PAN for u in body["unconfirmed_accounts"]}
    r = client.post(
        "/api/imports/commit",
        json={"preview_token": body["preview_token"], "pan_confirmations": confs},
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    imp_id = r.json()["import_file_id"]
    assert len([e for e in client.get("/api/events?limit=5000").json() if e.get("nps_scheme_change")]) == 2
    r = client.post(f"/api/imports/{imp_id}/reverse", json={}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    assert client.get("/api/events?limit=5000").json() == []
    assert client.get("/api/holdings").json() == []

def test_csv_manual_and_archive_cannot_import_half_a_scheme_change(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    c = _contribute(client, day="2025-04-10", qty="100", price="20", amount="2000")
    assert c.status_code == 200
    inst = c.json()["instrument_id"]
    # Manual TRANSFER_OUT/IN for NPS is refused with instructions.
    for ev_type in ("TRANSFER_OUT", "TRANSFER_IN"):
        r = client.post(
            "/api/manual-events",
            json={
                "pan": PAN, "pran": PRAN, "nps_tier": "I", "kind": "nps",
                "scheme_code": "SM001003", "pension_fund_manager": "SBI Pension Funds",
                "asset_class": "E", "name": "SBI NPS E", "event_type": ev_type,
                "trade_date": "2026-01-10", "quantity": "10", "price": "20", "amount": "200",
            },
            headers=ORIGIN,
        )
        assert r.status_code == 400, r.text
        assert "scheme change" in r.json()["detail"].lower()
    # CSV with only one half is refused, not silently marked as a scheme change.
    header = (
        "account,pran,pan,kind,ticker,name,event_type,trade_date,quantity,price,amount,fees,"
        "scheme_code,pension_fund_manager,asset_class,nps_tier\n"
    )
    half = (
        header
        + "110000000041,,ABCDE1234F,nps,,SBI NPS E,TRANSFER_OUT,2026-01-10,10,20,200,0,"
        "SM001003,SBI Pension Funds,E,I\n"
    ).encode()
    conn = connect_rw(cfg.db_path)
    try:
        with pytest.raises(IngestionError, match="(?i)scheme change"):
            preview_import(conn, half, "half.csv")
    finally:
        conn.close()
    # Archive with one leg removed is refused whole.
    r = _scheme_change(client, from_instrument_id=inst, qty="50", day="2026-01-10")
    assert r.status_code == 200, r.text
    archive = client.get("/api/export/ledger.zip").content
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(archive)) as zin, zipfile.ZipFile(out, "w") as zout:
        dropped = False
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "ledger_events.csv":
                rows = list(csv.reader(io.StringIO(data.decode())))
                kept = [rows[0]]
                for row in rows[1:]:
                    rec = dict(zip(rows[0], row, strict=True))
                    if not dropped and rec["event_type"] == "TRANSFER_IN" and "nps_scheme_change" in rec["detail_json"]:
                        dropped = True
                        continue
                    kept.append(row)
                buf = io.StringIO()
                csv.writer(buf, lineterminator="\n").writerows(kept)
                data = buf.getvalue().encode()
            zout.writestr(info, data)
    dst = _cfg(tmp_path, "dst")
    dconn = connect_rw(dst.db_path)
    try:
        with pytest.raises(IngestionError, match="(?i)scheme change"):
            preview_import(dconn, out.getvalue(), "half.zip")
    finally:
        dconn.close()

# ----------------------------------------------------------------------------------------------
# 2. Backdating
# ----------------------------------------------------------------------------------------------

def test_backdated_scheme_change_and_charge_are_refused_and_write_nothing(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    c = _contribute(client, day="2025-04-10", qty="100", price="20", amount="2000")
    assert c.status_code == 200
    inst = c.json()["instrument_id"]
    ok = _scheme_change(client, from_instrument_id=inst, qty="100", day="2025-09-01")
    assert ok.status_code == 200, ok.text
    assert _set_nav(client, inst, "25").status_code == 200
    assert _set_nav(client, ok.json()["to_instrument_id"], "25").status_code == 200
    before = _snapshot_changes(client)
    before_prices = len(client.get("/api/holdings").json())
    # Backdated change of 60 units: the later move already took all 100.
    r = _scheme_change(
        client, from_instrument_id=inst, qty="60", day="2025-06-01", to_scheme_code="SM001017"
    )
    assert r.status_code in (400, 409), r.text
    assert _snapshot_changes(client) == before
    # Backdated charge of 100 units is refused too.
    r = client.post(
        "/api/nps/charges",
        json={"pan": PAN, "pran": PRAN, "instrument_id": inst, "trade_date": "2025-06-01", "quantity": "100"},
        headers=ORIGIN,
    )
    assert r.status_code in (400, 409), r.text
    assert _snapshot_changes(client) == before
    assert _values(client) == (Decimal("2500"), Decimal("2000"))
    assert len(client.get("/api/holdings").json()) == before_prices

# ----------------------------------------------------------------------------------------------
# 3. Per-scheme XIRR after a scheme change
# ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad",
    ["1E+999999", "1E+30", "1_0", "10.123456789", "0", "-1", "1,000", "nan", "Infinity"],
)
def test_manual_and_feed_nav_values_are_strict(tmp_path: Path, bad: str) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    c = _contribute(client, price="20", amount="2000")
    assert c.status_code == 200
    inst = c.json()["instrument_id"]
    r = _set_nav(client, inst, bad)
    assert r.status_code == 400, (bad, r.status_code, r.text)
    # Feed parser: whole zip refused; no price written.
    def zip_rows(rows: list[str], name: str = "NAV_File_17122026.out") -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(name, "\n".join(rows) + "\n")
        return buf.getvalue()
    row = f"12/17/2026,PFM001,SBI PENSION FUNDS PRIVATE LIMITED,SM001003,SBI PENSION FUND SCHEME E - TIER I POP,{bad}"
    with pytest.raises(ValueError):
        parse_nps_nav_zip(zip_rows([row]))
    conn = connect_rw(cfg.db_path)
    try:
        before = conn.execute("SELECT count(*) FROM prices").fetchone()[0]
        with pytest.raises(ValueError):
            sync_nps_nav(conn, raw_zip=zip_rows([row]))
        assert conn.execute("SELECT count(*) FROM prices").fetchone()[0] == before
    finally:
        conn.close()

def test_feed_rejects_future_or_wrong_date_rows(tmp_path: Path) -> None:
    future = "12/20/2026,PFM001,SBI PENSION FUNDS PRIVATE LIMITED,SM001003,SBI PENSION FUND SCHEME E - TIER I POP,59.0291"
    old = "01/05/2020,PFM001,SBI PENSION FUNDS PRIVATE LIMITED,SM001003,SBI PENSION FUND SCHEME E - TIER I POP,59.0291"
    def z(rows: list[str], name: str) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(name, "\n".join(rows) + "\n")
        return buf.getvalue()
    with pytest.raises(ValueError):
        parse_nps_nav_zip(z([future], "NAV_File_20122026.out"))
    # File asked for 18 Dec but rows dated 5 Jan 2020: refused.
    with pytest.raises(ValueError):
        sync_nps_nav(
            connect_rw_path(tmp_path),
            raw_zip=z([old], "NAV_File_18122026.out"),
            today=date(2026, 12, 18),
        )

def connect_rw_path(tmp_path: Path):
    cfg = _cfg(tmp_path, "feed-date")
    return connect_rw(cfg.db_path)

def test_nps_request_amounts_names_and_nav_zero_are_bounded(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    # Exponent split amount gives a 4xx, never a 500, and writes nothing.
    before = len(client.get("/api/events").json())
    for field in ("employee_amount", "employer_amount", "voluntary_amount"):
        body = {
            "pan": PAN, "pran": PRAN, "tier": "I", "scheme_code": "SM001003",
            "pension_fund_manager": "SBI Pension Funds", "asset_class": "E",
            "name": "SBI NPS E", "trade_date": "2025-04-10", "quantity": "10",
            "price": "20", "amount": "200", field: "1E+999999999",
        }
        r = client.post("/api/nps/contributions", json=body, headers=ORIGIN)
        assert 400 <= r.status_code < 500, (field, r.status_code, r.text)
    assert len(client.get("/api/events").json()) == before
    # Name too long and control characters in names/managers are refused.
    long_name = "x" * 100_000
    for patch in (
        {"name": long_name},
        {"name": "Bad\x00Name"},
        {"pension_fund_manager": "Bad\x00Manager"},
        {"pension_fund_manager": "M" * 5000},
    ):
        body = {
            "pan": PAN, "pran": PRAN, "tier": "I", "scheme_code": "SM001003",
            "pension_fund_manager": "SBI Pension Funds", "asset_class": "E",
            "name": "SBI NPS E", "trade_date": "2025-04-10", "quantity": "10",
            "price": "20", "amount": "200",
        }
        body.update(patch)
        r = client.post("/api/nps/contributions", json=body, headers=ORIGIN)
        assert 400 <= r.status_code < 500, (patch, r.status_code, r.text)
    # Contribution with NAV 0 is refused.
    r = _contribute(client, qty="10", price="0", amount="0")
    assert r.status_code == 400, r.text
    # CSV contribution with NAV 0 / exponent refused.
    csv_text = (
        b"account,pan,kind,ticker,name,event_type,trade_date,quantity,price,amount,fees,"
        b"scheme_code,pension_fund_manager,asset_class,nps_tier\n"
        b"110000000041,ABCDE1234F,nps,SM001003,SBI NPS E,BUY,2025-04-10,10,0,0,0,SM001003,SBI Pension Funds,E,I\n"
    )
    conn = connect_rw(cfg.db_path)
    try:
        with pytest.raises(IngestionError):
            preview_import(conn, csv_text, "zero.csv")
    finally:
        conn.close()

def test_archive_rejects_bad_nps_nav_and_exponent_amounts(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    c = _contribute(client)
    assert c.status_code == 200
    inst = c.json()["instrument_id"]
    assert _set_nav(client, inst, "25").status_code == 200
    archive = client.get("/api/export/ledger.zip").content

    def mutate_zip(filename: str, transform) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(archive)) as zin, zipfile.ZipFile(out, "w") as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                if info.filename == filename:
                    data = transform(data.decode()).encode()
                zout.writestr(info, data)
        return out.getvalue()

    def bad_nav(text: str) -> str:
        rows = list(csv.reader(io.StringIO(text)))
        header = rows[0]
        out = [header]
        for row in rows[1:]:
            rec = dict(zip(header, row, strict=True))
            rec["price"] = "1E+999999"
            out.append([rec[h] for h in header])
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerows(out)
        return buf.getvalue()

    dst = _cfg(tmp_path, "dst")
    dconn = connect_rw(dst.db_path)
    try:
        with pytest.raises(IngestionError):
            preview_import(dconn, mutate_zip("prices.csv", bad_nav), "bad-nav.zip")
    finally:
        dconn.close()

# ----------------------------------------------------------------------------------------------
# 5. Masking by account kind and log redaction
# ----------------------------------------------------------------------------------------------

def test_fund_folios_are_not_masked_and_logs_only_mask_prans_known_or_named() -> None:
    assert account_label("HDFC MF", "510012341234", "mf_folio") == "HDFC MF · 510012341234"
    assert account_label("HDFC MF", "510099991234", "mf_folio") == "HDFC MF · 510099991234"
    assert account_label("NPS Tier I", PRAN, "nps") == "NPS Tier I · ******0041"
    # A 12-digit time is not a PRAN and is left alone.
    line = "2026-12-18 08:30:00 job 202612190830 finished"
    assert redact_text(line) == line
    # After the word PRAN, alphanumeric and spaced forms are masked.
    assert PRAN not in redact_text(f"PRAN {PRAN} rejected")
    assert "******0041" in redact_text(f"PRAN {PRAN} rejected")
    assert "******1234" in redact_text("pran: 1100 ABCD 1234 rejected")
    # Unknown 12-digit number without the word PRAN is left alone.
    assert redact_text("reference 999999999999") == "reference 999999999999"

def test_log_filter_masks_prans_known_from_database_without_word_pran(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    assert _contribute(client).status_code == 200
    rec = logging.LogRecord(
        "chavanni", logging.ERROR, __file__, 1, "failed for %s", (PRAN,), None
    )
    PanRedactingFilter().filter(rec)
    assert PRAN not in rec.getMessage()
    assert "******0041" in rec.getMessage()
    # An unrelated 12-digit number stays intact in logs.
    rec2 = logging.LogRecord(
        "chavanni", logging.ERROR, __file__, 1, "at 202612190830", (), None
    )
    PanRedactingFilter().filter(rec2)
    assert rec2.getMessage() == "at 202612190830"

def test_folio_labels_are_full_on_api_surfaces(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    csv_text = (
        b"account,pan,kind,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
        b"510012341234,ABCDE1234F,mutual_fund,FOO1,Foo Fund One,BUY,2025-04-10,10,10,100,0\n"
        b"510099991234,ABCDE1234F,mutual_fund,BAR2,Bar Fund Two,BUY,2025-04-10,5,10,50,0\n"
    )
    prev = preview_import(connect_rw(cfg.db_path), csv_text, "folios.csv")
    conn = connect_rw(cfg.db_path)
    try:
        confs = {u.account_key: PAN for u in prev.unconfirmed_accounts}
        commit_import(conn, cfg, prev, csv_text, pan_confirmations=confs)
    finally:
        conn.close()
    # Labels appear in holdings/lots/events without masking the 12-digit folio.
    for path in ("/api/holdings", "/api/lots", "/api/events?limit=500"):
        text = client.get(path).text
        assert "******1234" not in text
    assert "510012341234" in client.get("/api/events?limit=500").text
    assert "510099991234" in client.get("/api/events?limit=500").text

# ----------------------------------------------------------------------------------------------
# 6. Feed off by default
# ----------------------------------------------------------------------------------------------

def test_feed_is_off_by_default_and_makes_no_request_until_switched_on(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    assert _contribute(client).status_code == 200
    conn = connect_rw(cfg.db_path)
    try:
        assert get_app_settings(conn)["nps_nav_feed_enabled"] == "false"
    finally:
        conn.close()
    seen: list[httpx.Request] = []
    good_zip = io.BytesIO()
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr(
            "NAV_File_18122026.out",
            "12/18/2026,PFM001,SBI PENSION FUNDS PRIVATE LIMITED,SM001003,SBI PENSION FUND SCHEME E - TIER I POP,25.0000\n",
        )
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "18122026" in str(request.url):
            return httpx.Response(200, content=good_zip.getvalue())
        return httpx.Response(404)
    conn = connect_rw(cfg.db_path)
    try:
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            res = sync_nps_nav(conn, http=http, today=date(2026, 12, 18))
        assert seen == []
        assert res.get("skipped") or res.get("prices_upserted") == 0
        # Immediate refresh for NPS also makes no request while off.
        http2 = httpx.Client(transport=httpx.MockTransport(handler))
        try:
            refresh_instruments(conn, cfg, [int(r[0]) for r in conn.execute("SELECT id FROM instruments WHERE kind='nps'")], http=http2)
        finally:
            http2.close()
        assert seen == []
    finally:
        conn.close()
    # Summary exposes the switch (off) and the panel endpoint can turn it on.
    summary = client.get("/api/nps/summary").json()
    assert summary["nav_feed_enabled"] is False
    r = client.post("/api/nps/nav-feed", json={"enabled": True}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] is True
    assert client.get("/api/nps/summary").json()["nav_feed_enabled"] is True
    conn = connect_rw(cfg.db_path)
    try:
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            res = sync_nps_nav(conn, http=http, today=date(2026, 12, 18))
        assert seen  # now it asks
        assert res.get("prices_upserted") == 1
    finally:
        conn.close()

# ----------------------------------------------------------------------------------------------
# 7. Notes: scheme metadata lock, tier direction, charge cost, income refused, panel split
# ----------------------------------------------------------------------------------------------

def test_contribution_cannot_silently_change_existing_scheme_metadata(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    c1 = _contribute(client, asset_class="E", manager="SBI Pension Funds", qty="10", price="20", amount="200")
    assert c1.status_code == 200
    inst = c1.json()["instrument_id"]
    # Another PAN adding same scheme with wrong asset class or manager is refused; metadata stays.
    for patch in ({"asset_class": "G"}, {"manager": "HDFC Pension Funds"}):
        body = {
            "pan": OTHER_PAN, "pran": OTHER_PRAN, "tier": "I", "scheme_code": "SM001003",
            "pension_fund_manager": patch.get("manager", "SBI Pension Funds"),
            "asset_class": patch.get("asset_class", "E"), "name": "Other",
            "trade_date": "2025-05-10", "quantity": "5", "price": "20", "amount": "100",
        }
        r = client.post("/api/nps/contributions", json=body, headers=ORIGIN)
        assert r.status_code == 400, r.text
        assert "already" in r.json()["detail"].lower() or "scheme" in r.json()["detail"].lower()
    conn = connect_rw(cfg.db_path)
    try:
        meta = json.loads(conn.execute("SELECT metadata FROM instruments WHERE id = ?", (inst,)).fetchone()[0])
        assert meta["asset_class"] == "E"
        assert meta["pension_fund_manager"] == "SBI Pension Funds"
    finally:
        conn.close()

def test_scheme_change_only_allows_within_tier_or_tier_ii_to_tier_i(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    t1 = _contribute(client, tier="I", scheme_code="SM001003", qty="10", price="20", amount="200")
    assert t1.status_code == 200
    # Tier I -> Tier II is refused.
    r = _scheme_change(client, from_instrument_id=t1.json()["instrument_id"], to_tier="II", to_scheme_code="SM001013", qty="5")
    assert r.status_code == 400, r.text
    # Within Tier I is accepted.
    r = _scheme_change(client, from_instrument_id=t1.json()["instrument_id"], to_tier="I", to_scheme_code="SM001014", qty="5")
    assert r.status_code == 200, r.text
    # Tier II -> Tier I is accepted.
    t2 = _contribute(client, tier="II", pran=PRAN, scheme_code="SM002003", name="Tier II E", qty="10", price="20", amount="200")
    assert t2.status_code == 200
    r = _scheme_change(client, from_instrument_id=t2.json()["instrument_id"], to_tier="I", to_scheme_code="SM001015", qty="5")
    assert r.status_code == 200, r.text

def test_charge_keeps_cost_so_gain_shows_loss(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    c = _contribute(client, qty="10", price="20", amount="200")
    assert c.status_code == 200
    inst = c.json()["instrument_id"]
    assert _set_nav(client, inst, "20").status_code == 200
    r = client.post(
        "/api/nps/charges",
        json={"pan": PAN, "pran": PRAN, "instrument_id": inst, "trade_date": "2026-01-10", "quantity": "1"},
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    h = next(h for h in client.get("/api/holdings").json() if h["instrument_id"] == inst)
    assert h["units"] == "9.0000"
    assert h["cost_basis"] == "200.00"
    assert h["market_value"] == "180.00"
    assert h["unrealized_gain"] == "-20.00"

def test_nps_dividend_and_interest_are_refused(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    c = _contribute(client)
    assert c.status_code == 200
    for ev_type in ("DIVIDEND", "INTEREST", "DIVIDEND_REINVEST"):
        r = client.post(
            "/api/manual-events",
            json={
                "pan": PAN, "pran": PRAN, "nps_tier": "I", "kind": "nps",
                "scheme_code": "SM001003", "pension_fund_manager": "SBI Pension Funds",
                "asset_class": "E", "name": "SBI NPS E", "event_type": ev_type,
                "trade_date": "2026-01-10", "quantity": "1", "price": "1", "amount": "100",
            },
            headers=ORIGIN,
        )
        assert r.status_code == 400, (ev_type, r.text)

def test_nps_panel_is_split_into_small_files() -> None:
    root = Path(__file__).resolve().parents[2]
    files = list((root / "frontend" / "src" / "components" / "nps").glob("*.ts*"))
    assert len(files) >= 5
    for path in files:
        assert len(path.read_text(encoding="utf-8").splitlines()) <= 400, (path.name, len(path.read_text(encoding="utf-8").splitlines()))
