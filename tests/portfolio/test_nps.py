"""NPS holdings (issue #41): model, contributions, scheme changes, tax label, export, feed, UI data.

All PRANs, people, schemes, managers and figures here are made up.
"""

from __future__ import annotations

import asyncio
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
from chavanni.core.analytics.returns import returns_left_out
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.feeds.nps import (
    NPS_NAV_SOURCE,
    NPS_NAV_URL_TEMPLATE,
    parse_nps_nav_zip,
    sync_nps_nav,
)
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.ledger.engine import compute_holdings, load_ledger, replay_lots
from chavanni.core.ledger_export import export_ledger_archive, export_ledger_csv
from chavanni.core.log_redaction import PanRedactingFilter, redact_text
from chavanni.core.nps import NPS_TAX_NOTE
from chavanni.core.seed_demo import seed_demo_data
from chavanni.core.settings import set_app_settings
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

def _meta_pan_id(client: TestClient, pan: str = PAN) -> str:
    meta = client.get("/api/meta").json()
    for p in meta["pans"]:
        if p["pan"] == pan:
            return p["pan_id"]
    client.post("/api/settings/pans", json={"pan": pan, "label": pan[-4:], "is_primary": True}, headers=ORIGIN)
    return next(p["pan_id"] for p in client.get("/api/meta").json()["pans"] if p["pan"] == pan)

def _add_account(client: TestClient, pan: str = PAN, pran: str = PRAN, tier: str = "I"):
    return client.post(
        "/api/nps/accounts", json={"pan": pan, "pran": pran, "tier": tier}, headers=ORIGIN
    )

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
    amount: str | None = "2000",
    employee: str | None = None,
    employer: str | None = None,
    voluntary: str | None = None,
    fees: str = "0",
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
        "amount": amount or str(Decimal(qty) * Decimal(price)),
        "fees": fees,
    }
    if employee is not None:
        body["employee_amount"] = employee
    if employer is not None:
        body["employer_amount"] = employer
    if voluntary is not None:
        body["voluntary_amount"] = voluntary
    return client.post("/api/nps/contributions", json=body, headers=ORIGIN)

def _set_nav(client: TestClient, instrument_id: int, day: str = "2026-12-18", price: str = "25"):
    return client.post(
        f"/api/nps/schemes/{instrument_id}/nav",
        json={"as_of": day, "price": price},
        headers=ORIGIN,
    )
def _nps_zip(rows: list[str], extra: dict[str, bytes] | None = None, name: str = "NAV_File_17122026.out") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, "\n".join(rows) + "\n")
        if extra:
            for k, v in extra.items():
                zf.writestr(k, v)
    return buf.getvalue()

# ----------------------------------------------------------------------------------------------
# Model, contributions, valuation, Data Health and PRAN privacy
# ----------------------------------------------------------------------------------------------
def test_scheme_change_carries_cost_and_dates_with_no_taxable_sale_or_harvest(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    pid = _meta_pan_id(client)
    first = _contribute(client, day="2025-04-10", qty="100", price="20", amount="2000").json()
    second = _contribute(client, day="2025-08-10", qty="100", price="30", amount="3000").json()
    assert first["instrument_id"] == second["instrument_id"]
    inst_e = first["instrument_id"]
    c = _contribute(
        client,
        scheme_code="SM001007",
        asset_class="C",
        name="SBI NPS Scheme C Tier I",
        day="2025-09-10",
        qty="20",
        price="25",
        amount="500",
    ).json()
    inst_c = c["instrument_id"]
    tier2 = _contribute(client, tier="II", scheme_code="SM009002", day="2025-10-10", qty="50", price="22", amount="1100").json()
    inst_t2 = tier2["instrument_id"]
    _set_nav(client, inst_e, "2026-12-18", "40")
    _set_nav(client, inst_c, "2026-12-18", "35")
    _set_nav(client, inst_t2, "2026-12-18", "25")

    # Move 150 units of Scheme E: 100 from the old lot (20 each) and 50 from the newer (30 each).
    r = client.post(
        "/api/nps/scheme-changes",
        json={
            "pan": PAN,
            "pran": PRAN,
            "from_instrument_id": inst_e,
            "trade_date": "2026-02-10",
            "units_out": "150",
            "units_in": "150",
            "to_scheme_code": "SM001007",
            "to_pension_fund_manager": "SBI Pension Funds",
            "to_asset_class": "C",
            "to_tier": "I",
        },
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert Decimal(body["units_out"]) == Decimal("150")
    assert Decimal(body["units_in"]) == Decimal("150")
    # Tier II -> Tier I creates/uses the PRAN's Tier I account and carries the cost.
    r2 = client.post(
        "/api/nps/scheme-changes",
        json={
            "pan": PAN,
            "pran": PRAN,
            "from_instrument_id": inst_t2,
            "trade_date": "2026-03-10",
            "units_out": "20",
            "units_in": "20",
            "to_scheme_code": "SM001008",
            "to_pension_fund_manager": "Northstar Pension Trust",
            "to_asset_class": "G",
            "to_tier": "I",
        },
        headers=ORIGIN,
    )
    assert r2.status_code == 200, r2.text
    assert Decimal(r2.json()["units_out"]) == Decimal("20")
    assert Decimal(r2.json()["units_in"]) == Decimal("20")
    _set_nav(client, r2.json()["to_instrument_id"], "2026-12-18", "27")

    conn = connect_rw(cfg.db_path)
    try:
        ledger = load_ledger(conn, as_of=TODAY)
        rep = replay_lots(ledger)
        holdings = {h.instrument_id: h for h in compute_holdings(ledger, rep)}
        # Source E has 50 units left from the second lot, cost 1500. Destination C has 170 units, cost 4000.
        assert holdings[inst_e].units == Decimal("50")
        assert Decimal(str(holdings[inst_e].cost_basis)) == Decimal("1500")
        assert holdings[inst_c].units == Decimal("170")
        assert Decimal(str(holdings[inst_c].cost_basis)) == Decimal("4000")
        # Dates carried: destination C lots are dated 2025-04-10 (100) and 2025-08-10 (50) plus its own 2025-09-10 (20).
        c_lots = [lot for lot in rep.open_lots if lot.instrument_id == inst_c]
        assert sorted(
            (lot.acq_date.isoformat(), lot.remaining_units, lot.remaining_cost) for lot in c_lots
        ) == [
            ("2025-04-10", Decimal("100"), Decimal("2000")),
            ("2025-08-10", Decimal("50"), Decimal("1500")),
            ("2025-09-10", Decimal("20"), Decimal("500")),
        ]
        # Total cost across source + destination is conserved.
        assert (
            Decimal(str(holdings[inst_e].cost_basis))
            + Decimal(str(holdings[inst_c].cost_basis))
        ) == Decimal("5500")
        # Tier II source now has 30 units; destination G sits in the PRAN's Tier I account.
        g_hold = holdings[r2.json()["to_instrument_id"]]
        assert g_hold.units == Decimal("20")
        assert Decimal(str(g_hold.cost_basis)) == Decimal("440")
        g_lots = [lot for lot in rep.open_lots if lot.instrument_id == g_hold.instrument_id]
        assert g_lots[0].acq_date == date(2025, 10, 10)
        t1_accounts = conn.execute(
            "SELECT institution FROM accounts WHERE kind='nps' AND owner_pan=? ORDER BY institution",
            (PAN,),
        ).fetchall()
        assert [r["institution"] for r in t1_accounts] == ["NPS Tier I", "NPS Tier II"]
    finally:
        conn.close()

    # No taxable sale, no incomplete row, no harvested suggestion; NPS stays out of gains.
    fy = "2026-27"
    gains = client.get(f"/api/gains?fy={fy}&pan_id={pid}").json()
    assert gains["rows"] == []
    assert gains["incomplete_rows"] == []
    assert gains["excluded_sales_count"] == 0
    assert gains["totals_complete"] is True
    assert Decimal(gains["ltcg_112a_gain"]) == Decimal("0")
    harvest = client.get(f"/api/gains/harvest?fy={fy}&pan_id={pid}").json()
    assert harvest["gain_suggestions"] == [] and harvest["loss_suggestions"] == []
    assert any(r["code"] == "nps_tax_unsupported" for e in harvest["left_out"] for r in e["reasons"])
    assert all(NPS_TAX_NOTE in r["message"] for e in harvest["left_out"] for r in e["reasons"])

    # Internal scheme changes are not external cashflows for returns.
    conn = connect_rw(cfg.db_path)
    try:
        ledger = load_ledger(conn, as_of=TODAY)
        rep = replay_lots(ledger)
        left = returns_left_out(ledger, rep)
        assert not left.reasons
        from chavanni.core.analytics.returns import portfolio_cashflows

        flows = portfolio_cashflows(ledger, current_value=Decimal("100000"))
        before_today = [amt for d, amt in flows if d < TODAY]
        assert before_today and all(amt <= 0 for amt in before_today)
        # Four contributions plus the terminal value; scheme-change legs add no cashflow.
        assert len(flows) == 5
    finally:
        conn.close()

def test_charge_cancels_units_without_a_taxable_sale(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    pid = _meta_pan_id(client)
    inst = _contribute(client, qty="100", price="20", amount="2000").json()["instrument_id"]
    _set_nav(client, inst, "2026-12-18", "25")
    r = client.post(
        "/api/nps/charges",
        json={
            "pan": PAN,
            "pran": PRAN,
            "instrument_id": inst,
            "trade_date": "2026-02-10",
            "quantity": "10",
        },
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    h = next(h for h in client.get("/api/holdings").json() if h["instrument_id"] == inst)
    assert h["units"] == "90.0000"
    assert h["cost_basis"] == "2000.00"
    assert h["market_value"] == "2250.00"
    assert h["unrealized_gain"] == "250.00"
    gains = client.get(f"/api/gains?fy=2026-27&pan_id={pid}").json()
    assert gains["rows"] == [] and gains["incomplete_rows"] == []
    conn = connect_rw(cfg.db_path)
    try:
        ledger = load_ledger(conn, as_of=TODAY)
        assert not returns_left_out(ledger, replay_lots(ledger)).reasons
    finally:
        conn.close()

# ----------------------------------------------------------------------------------------------
# Tax not supported
# ----------------------------------------------------------------------------------------------
def test_chavanni_csv_and_archive_roundtrip_for_nps(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, "src")
    client = _client(cfg)
    import csv as _csv

    buf = io.StringIO()
    w = _csv.writer(buf)
    w.writerow([
        "account", "pran", "pan", "kind", "isin", "ticker", "name", "event_type",
        "trade_date", "quantity", "price", "amount", "fees", "scheme_code",
        "pension_fund_manager", "asset_class", "nps_tier", "employee_amount",
        "employer_amount", "voluntary_amount", "original_acq_date", "cost_known",
        "acquired_known",
    ])
    w.writerow(["110000000041", "", PAN, "nps", "", "", "SBI NPS E I", "BUY", "2025-04-10", "100", "20", "2000", "0", "SM001003", "SBI Pension Funds", "E", "I", "1000", "800", "200", "2025-04-10", "true", "true"])
    w.writerow(["110000000041", "", PAN, "nps", "", "", "SBI NPS C I", "BUY", "2025-05-10", "50", "25", "1250", "0", "SM001007", "SBI Pension Funds", "C", "I", "600", "500", "150", "2025-05-10", "true", "true"])
    w.writerow(["110000000041", "", PAN, "nps", "", "", "SBI NPS E I", "TRANSFER_OUT", "2026-01-10", "40", "20", "800", "0", "SM001003", "SBI Pension Funds", "E", "I", "", "", "", "", "", ""])
    w.writerow(["110000000041", "", PAN, "nps", "", "", "SBI NPS C I", "TRANSFER_IN", "2026-01-10", "40", "20", "800", "0", "SM001007", "SBI Pension Funds", "C", "I", "", "", "", "2025-04-10", "true", "true"])
    csv_text = buf.getvalue().encode()
    # use a real connection for preview
    conn = connect_rw(cfg.db_path)
    try:
        prev = preview_import(conn, csv_text, "nps.csv")
        assert prev.new_count == 4
        # Preview response masks the PRAN in its account label and external id.
        r = client.post(
            "/api/imports/preview",
            files={"file": ("nps.csv", csv_text, "text/csv")},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        assert PRAN not in r.text
        assert PRAN not in r.json()["diff_events"][0]["account_label"]
        assert "******0041" in r.json()["diff_events"][0]["account_label"]
        assert PRAN not in r.json()["unconfirmed_accounts"][0]["external_id"]
        # Commit through the API.
        commit_r = client.post(
            "/api/imports/commit",
            json={
                "preview_token": r.json()["preview_token"],
                "pan_confirmations": {
                    u["account_key"]: PAN for u in r.json()["unconfirmed_accounts"]
                },
            },
            headers=ORIGIN,
        )
        assert commit_r.status_code == 200, commit_r.text
        assert commit_r.json()["inserted_events"] == 4
    finally:
        conn.close()

    holdings = client.get("/api/holdings").json()
    nps = {h["ticker"]: h for h in holdings if h["kind"] == "nps"}
    assert nps["SM001003"]["units"] == "60.0000" and nps["SM001003"]["cost_basis"] == "1200.00"
    assert nps["SM001007"]["units"] == "90.0000" and nps["SM001007"]["cost_basis"] == "2050.00"
    assert nps["SM001007"].get("nps_details", {}).get("tier") == "I"

    # Bad CSV row is refused with its row number and writes nothing.
    bad_csv = (
        b"account,pran,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees,"
        b"scheme_code,pension_fund_manager,asset_class,nps_tier,employee_amount,employer_amount,voluntary_amount\n"
        b"110000000041,,ABCDE1234F,nps,,,Bad NPS,BUY,2025-04-10,10,10,100,0,SM001003,SBI Pension Funds,E,I,50,50,10\n"
    )
    conn = connect_rw(cfg.db_path)
    try:
        before = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        with pytest.raises(IngestionError, match=r"line 2:.*add up to the total"):
            preview_import(conn, bad_csv, "bad.csv")
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == before
    finally:
        conn.close()

    # Archive: includes voluntary_amount column and round-trips everything.
    conn = connect_rw(cfg.db_path)
    try:
        archive = export_ledger_archive(conn)
        csv_download = export_ledger_csv(conn)
    finally:
        conn.close()
    csv_lines = csv_download.splitlines()
    for col in (
        "voluntary_amount",
        "scheme_code",
        "pension_fund_manager",
        "asset_class",
        "nps_tier",
        "nps_scheme_change",
    ):
        assert col in csv_lines[0]
    nps_csv_rows = [line for line in csv_lines[1:] if "SM001003" in line]
    assert nps_csv_rows and all("SBI Pension Funds" in line for line in nps_csv_rows)
    assert any("200" in line for line in nps_csv_rows)
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        event_header = zf.read("ledger_events.csv").decode().splitlines()[0]
        assert "voluntary_amount" in event_header
        assert "scheme_code" in event_header
    dst = _cfg(tmp_path, "dst")
    dclient = _client(dst)
    dconn = connect_rw(dst.db_path)
    try:
        p2 = preview_import(dconn, archive, "chavanni_ledger.zip")
        res2 = commit_import(dconn, dst, p2, archive)
        assert res2.inserted_events == 4
    finally:
        dconn.close()
    for path in ("/api/holdings", "/api/events?limit=5000", "/api/lots"):
        assert client.get(path).json() == dclient.get(path).json(), path
    # Raw PRAN is preserved in the archive accounts file (needed to restore) but masked in screens.
    dmeta = dclient.get("/api/meta").text
    assert PRAN not in dmeta and "******0041" in dmeta
    archive_events = client.get("/api/events?limit=5000").json()
    assert any(e["voluntary_amount"] == "200.00" for e in archive_events if e["instrument_kind"] == "nps")

def test_nps_manual_event_and_patch_contribution_split(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    r = client.post(
        "/api/manual-events",
        json={
            "pan": PAN,
            "pran": PRAN,
            "nps_tier": "I",
            "kind": "nps",
            "scheme_code": "SM001003",
            "pension_fund_manager": "SBI Pension Funds",
            "asset_class": "E",
            "name": "Manual NPS E",
            "event_type": "BUY",
            "trade_date": "2025-04-10",
            "quantity": "10",
            "price": "50",
            "amount": "500",
            "employee_amount": "300",
            "employer_amount": "100",
            "voluntary_amount": "100",
        },
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    ev_id = r.json()["event_id"]
    # Editing the split to something that does not add up is refused and changes nothing.
    bad = client.patch(
        f"/api/events/{ev_id}",
        json={"voluntary_amount": "50"},
        headers=ORIGIN,
    )
    assert bad.status_code == 400
    ok = client.patch(
        f"/api/events/{ev_id}",
        json={"voluntary_amount": "150", "employee_amount": "250"},
        headers=ORIGIN,
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["voluntary_amount"] == "150.00"
    assert ok.json()["employee_amount"] == "250.00"
    assert ok.json()["employer_amount"] == "100.00"

# ----------------------------------------------------------------------------------------------
# Reconcile
# ----------------------------------------------------------------------------------------------
def test_nps_feed_parser_and_sync_are_strict_and_update_only_held_schemes(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        with write_tx(conn):
            conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Me', 1, '2026-01-01')",
                (PAN,),
            )
            acc = conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
                "VALUES ('nps', 'NPS Tier I', ?, ?, '2026-01-01')",
                (PRAN, PAN),
            ).lastrowid
            held = conn.execute(
                "INSERT INTO instruments (kind, ticker, name, amc, metadata) VALUES ('nps', 'SM001003', 'Held NPS', 'Manager', ?)",
                (json.dumps({"scheme_code": "SM001003", "pension_fund_manager": "Manager", "asset_class": "E", "tier": "I"}),),
            ).lastrowid
            unheld = conn.execute(
                "INSERT INTO instruments (kind, ticker, name, amc, metadata) VALUES ('nps', 'SM009999', 'Unheld NPS', 'Manager', ?)",
                (json.dumps({"scheme_code": "SM009999", "pension_fund_manager": "Manager", "asset_class": "C", "tier": "I"}),),
            ).lastrowid
            conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
                "VALUES ('BUY', ?, ?, '2025-04-10', '100', '20', '2000', '0', 'manual', 'nps1', '{}', '2026-01-01')",
                (acc, held),
            )
    finally:
        conn.close()
    good_rows = [
        "12/17/2026,PFM001,SBI PENSION FUNDS PRIVATE LIMITED,SM001003,SBI PENSION FUND SCHEME E - TIER I POP,59.0291",
        "12/17/2026,PFM001,SBI PENSION FUNDS PRIVATE LIMITED,SM009999,OTHER SCHEME,10.5000",
    ]
    archive = _nps_zip(good_rows, extra={"__MACOSX/._NAV_File_17122026.out": b"junk"}, name="NAV_File_17122026.out")
    # parser ignores __MACOSX and reads the rows strictly.
    assert len(parse_nps_nav_zip(archive)) == 2
    # Bad files are refused completely and change nothing.
    bad_payloads = [
        b"not a zip",
        _nps_zip(["bad-date,PFM001,Name,SM001003,Name,10"]),
        _nps_zip(["12/17/2026,PFM001,Name,SM001003,Name,-1"]),
        _nps_zip(["12/17/2026,PFM001,Name,SM001003,Name,10", "12/17/2026,PFM001,Name,SM001003,Name,11"]),
        _nps_zip([]),
    ]
    conn = connect_rw(cfg.db_path)
    try:
        for bad in bad_payloads:
            with pytest.raises(ValueError):
                sync_nps_nav(conn, raw_zip=bad)
            assert conn.execute("SELECT count(*) FROM prices").fetchone()[0] == 0
        res = sync_nps_nav(conn, raw_zip=archive)
        assert res["parsed_rows"] == 2
        assert res["prices_upserted"] == 1
        assert res["data_date"] == "2026-12-17"
        price_rows = conn.execute(
            "SELECT instrument_id, as_of, source, price FROM prices"
        ).fetchall()
        assert len(price_rows) == 1
        assert price_rows[0]["instrument_id"] == held
        assert price_rows[0]["source"] == NPS_NAV_SOURCE
        assert price_rows[0]["price"] == "59.0291"
        assert conn.execute("SELECT count(*) FROM prices WHERE instrument_id = ?", (unheld,)).fetchone()[0] == 0
    finally:
        conn.close()

    # Plain GET with a generic User-Agent; 404 for the latest unpublished day falls back to the prior weekday.
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("user-agent", "")))
        if "17122026" in str(request.url):
            return httpx.Response(200, content=_nps_zip(good_rows, name="NAV_File_17122026.out"))
        return httpx.Response(404)

    conn = connect_rw(cfg.db_path)
    try:
        set_app_settings(conn, {"nps_nav_feed_enabled": "true"})
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            res2 = sync_nps_nav(conn, http=http, today=date(2026, 12, 18))
        assert res2["prices_upserted"] == 1
        assert seen and seen[0][0] == NPS_NAV_URL_TEMPLATE.format(date="18122026")
        assert all("Mozilla/5.0" in ua for _url, ua in seen)
        assert all("chavanni" not in ua.lower() and "shantanu" not in ua.lower() for _url, ua in seen)
        # 429 is an error for retry, leaves prices alone.
        before = [tuple(r) for r in conn.execute("SELECT * FROM prices")]
        with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(429))) as http:
            with pytest.raises(RuntimeError, match="429"):
                sync_nps_nav(conn, http=http, today=date(2026, 12, 18))
        assert [tuple(r) for r in conn.execute("SELECT * FROM prices")] == before
    finally:
        conn.close()

def test_same_scheme_code_on_two_tiers_and_pran_belongs_to_one_pan(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    # The same scheme code entered for Tier I and Tier II must stay two separate instruments.
    c1 = _contribute(client, tier="I", pran=PRAN, scheme_code="SM001003", name="Scheme E")
    assert c1.status_code == 200, c1.text
    c2 = _contribute(client, tier="II", pran=PRAN, scheme_code="SM001003", name="Scheme E Tier II")
    assert c2.status_code == 200, c2.text
    assert c1.json()["instrument_id"] != c2.json()["instrument_id"]
    holdings = [h for h in client.get("/api/holdings").json() if h["kind"] == "nps"]
    assert {(h["nps_details"]["tier"], h["nps_details"]["scheme_code"]) for h in holdings} == {
        ("I", "SM001003"),
        ("II", "SM001003"),
    }
    # A PRAN belongs to one PAN across all its tiers.
    other_tier_clash = _add_account(client, pan=OTHER_PAN, pran=PRAN, tier="I")
    assert other_tier_clash.status_code == 400
    other_tier_clash2 = _add_account(client, pan=OTHER_PAN, pran=PRAN, tier="II")
    assert other_tier_clash2.status_code == 400
    # Another PRAN is independent.
    ok = _add_account(client, pan=OTHER_PAN, pran=OTHER_PRAN, tier="II")
    assert ok.status_code == 200, ok.text

def test_scheme_change_fractional_units_conserves_cost_exactly(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    inst = _contribute(client, qty="100", price="20.00", amount="2000.00").json()["instrument_id"]
    r = client.post(
        "/api/nps/scheme-changes",
        json={
            "pan": PAN,
            "pran": PRAN,
            "from_instrument_id": inst,
            "trade_date": "2026-02-10",
            "units_out": "33.3333",
            "units_in": "33.3333",
            "to_scheme_code": "SM001007",
            "to_pension_fund_manager": "SBI Pension Funds",
            "to_asset_class": "C",
            "to_tier": "I",
        },
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    conn = connect_rw(cfg.db_path)
    try:
        ledger = load_ledger(conn, as_of=TODAY)
        rep = replay_lots(ledger)
        holdings = {h.instrument_id: h for h in compute_holdings(ledger, rep)}
        total = (
            Decimal(str(holdings[inst].cost_basis))
            + Decimal(str(holdings[r.json()["to_instrument_id"]].cost_basis))
        )
        assert total == Decimal("2000")
    finally:
        conn.close()

def test_seed_demo_includes_tier_i_and_tier_ii_nps(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        seed_demo_data(conn)
        ledger = load_ledger(conn, as_of=TODAY)
        nps = [h for h in compute_holdings(ledger, replay_lots(ledger)) if h.kind == "nps"]
        assert len(nps) >= 3
        assert any("Tier I" in h.name for h in nps)
        assert any("Tier II" in h.name for h in nps)
        assert all(h.latest_price is not None for h in nps)
    finally:
        conn.close()
    client = _client(cfg)
    holdings = client.get("/api/holdings").json()
    nps_rows = [h for h in holdings if h["kind"] == "nps"]
    assert any(h["nps_details"]["locked"] for h in nps_rows)
    assert any(not h["nps_details"]["locked"] for h in nps_rows)
    overview = client.get("/api/overview").json()
    assert "NPS (Retirement)" in {r["label"] for r in overview["allocation_rows"]}
    # demo accounts/tier I shown locked in the NPS summary with masked PRANs.
    summary = client.get("/api/nps/summary").json()
    assert summary["tax_note"] == NPS_TAX_NOTE
    assert any(a["locked"] for a in summary["accounts"])
    assert all(a["pran_masked"].startswith("******") for a in summary["accounts"])
    # Hidden scheme-change legs keep cost across schemes and do not show as tax rows.
    pid = _meta_pan_id(client)
    gains = client.get(f"/api/gains?fy=2026-27&pan_id={pid}").json()
    assert all(r["kind"] != "nps" for r in gains["rows"])
    assert all(r["kind"] != "nps" for r in gains["incomplete_rows"])
