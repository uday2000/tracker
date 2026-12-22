"""Runtime limits and save keys across API, PDF/Excel readers, request limits and feeds."""

from __future__ import annotations

import asyncio
import io
import json
import time
import zipfile
import zlib
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from chavanni.core.clock import today_ist
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.feeds import immediate
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.parsers.cas_pdf import parse_cas_pdf
from chavanni.core.ingest.parsers.zerodha import parse_zerodha_tradebook
from chavanni.core.ingest.pipeline import preview_import
from chavanni.core.jobs import latest_feed_check, latest_feed_run
from chavanni.core.seed_demo import seed_demo_data
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

ORIGIN = {"Origin": "https://localhost"}
ACCEPT = {"Accept": "application/json, text/event-stream"}
PAN_A = "ABCDE1234F"
PAN_B = "FGHIJ5678K"

def _setup(tmp_path: Path, *, seed: bool = True) -> tuple[Config, Any, TestClient, str]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    if seed:
        seed_demo_data(conn)
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return cfg, conn, client, sess.session_id
def _sc_payload(res: Any) -> Any:
    sc = getattr(res, "structured_content", None)
    if isinstance(sc, dict) and "result" in sc:
        return sc["result"]
    return sc
def _manual_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "pan": PAN_A,
        "account_institution": "Manual",
        "account_external_id": "MANUAL-IDEM",
        "kind": "equity",
        "isin": "INE009A01021",
        "ticker": "IDEM",
        "name": "Idem Share Ltd",
        "event_type": "BUY",
        "trade_date": "2026-01-10",
        "quantity": "5",
        "price": "100",
        "amount": "500",
        "fees": "0",
    }
    body.update(overrides)
    return body

def test_manual_save_key_is_idempotent_and_refuses_different_content(tmp_path: Path) -> None:
    cfg, conn, client, _sess = _setup(tmp_path, seed=False)
    with client:
        body = _manual_body()
        r1 = client.post("/api/manual-events", json={**body, "save_key": "key-manual-1"}, headers=ORIGIN)
        assert r1.status_code == 200, r1.text
        count1 = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        r2 = client.post("/api/manual-events", json={**body, "save_key": "key-manual-1"}, headers=ORIGIN)
        assert r2.status_code == 200, r2.text
        assert r2.json() == r1.json()
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == count1
        # Same key, different content -> clear refusal, nothing added.
        bad = client.post(
            "/api/manual-events",
            json={**_manual_body(quantity="6", amount="600"), "save_key": "key-manual-1"},
            headers=ORIGIN,
        )
        assert bad.status_code == 400
        assert "different entry" in bad.json()["detail"]
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == count1
        # The key lives in the event detail, not a new table, and is not an identity.
        detail = json.loads(
            conn.execute("SELECT detail FROM ledger_events WHERE id = ?", (r1.json()["event_id"],)).fetchone()["detail"]
        )
        assert {"save_key", "save_fingerprint"} <= detail.keys()
        # The spreadsheet CSV does not show the key; the archive keeps it.
        pid = conn.execute("SELECT pan_id FROM pans WHERE pan = ?", (PAN_A,)).fetchone()[0]
        csv_export = client.get(f"/api/export/ledger.csv?pan_id={pid}")
        assert csv_export.status_code == 200 and "save_key" not in csv_export.text
        from chavanni.core.ledger_export import export_ledger_archive, parse_ledger_export
        archive = parse_ledger_export(export_ledger_archive(conn))
        assert any("save_key" in str(row) for row in archive.tables["ledger_events"])
        # After deleting the entry, repeating the old key does not bring it back.
        ev_id = r1.json()["event_id"]
        deleted = client.delete(f"/api/events/{ev_id}", headers=ORIGIN)
        assert deleted.status_code == 200, deleted.text
        rows_after_delete = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        r3 = client.post("/api/manual-events", json={**body, "save_key": "key-manual-1"}, headers=ORIGIN)
        assert r3.status_code == 409
        assert "deleted" in r3.json()["detail"].lower()
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == rows_after_delete
        # A differing key with the same content is a real second purchase.
        r4 = client.post("/api/manual-events", json={**body, "save_key": "key-manual-2"}, headers=ORIGIN)
        assert r4.status_code == 200 and r4.json()["event_id"] != ev_id
    conn.close()

def test_nps_and_corporate_action_and_cost_patch_save_keys(tmp_path: Path) -> None:
    cfg, conn, client, _sess = _setup(tmp_path, seed=False)
    today = today_ist().isoformat()
    with client:
        # Manual purchase for corporate action / PATCH.
        ev = client.post(
            "/api/manual-events", json={**_manual_body(trade_date=today), "save_key": "k-manual"}, headers=ORIGIN
        ).json()
        inst_id = ev["instrument_id"]

        # Corporate action add replay and conflicting content; delete then repeat old key.
        action_body = {
            "instrument_id": inst_id,
            "action_kind": "SPLIT",
            "ex_date": today,
            "ratio_num": "2",
            "ratio_den": "1",
            "save_key": "k-action-1",
        }
        a1 = client.post("/api/corporate-actions", json=action_body, headers=ORIGIN)
        assert a1.status_code == 200, a1.text
        action_rows = conn.execute("SELECT count(*) FROM corporate_actions").fetchone()[0]
        a2 = client.post("/api/corporate-actions", json=action_body, headers=ORIGIN)
        assert a2.json() == a1.json()
        assert conn.execute("SELECT count(*) FROM corporate_actions").fetchone()[0] == action_rows
        bad_action = client.post(
            "/api/corporate-actions", json={**action_body, "ratio_num": "3"}, headers=ORIGIN
        )
        assert bad_action.status_code == 400 and "different entry" in bad_action.json()["detail"]
        deleted = client.delete(f"/api/corporate-actions/{a1.json()['id']}", headers=ORIGIN)
        assert deleted.status_code == 200
        retired_count = conn.execute("SELECT count(*) FROM corporate_actions").fetchone()[0]
        a3 = client.post("/api/corporate-actions", json=action_body, headers=ORIGIN)
        assert a3.status_code == 409
        assert "deleted" in a3.json()["detail"].lower()
        assert conn.execute("SELECT count(*) FROM corporate_actions").fetchone()[0] == retired_count

        # PATCH (Enter cost & date) replay and different content.
        patch_body = {"amount": "450", "price": "90", "save_key": "k-patch-1"}
        p1 = client.patch(f"/api/events/{ev['event_id']}", json=patch_body, headers=ORIGIN)
        assert p1.status_code == 200, p1.text
        rows_after = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        p2 = client.patch(f"/api/events/{ev['event_id']}", json=patch_body, headers=ORIGIN)
        assert p2.json() == p1.json()
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == rows_after
        bad_patch = client.patch(
            f"/api/events/{ev['event_id']}", json={**patch_body, "amount": "460", "price": "92"}, headers=ORIGIN
        )
        assert bad_patch.status_code == 400 and "different entry" in bad_patch.json()["detail"]
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == rows_after
        replaced_id = p1.json()["id"]
        assert client.delete(f"/api/events/{replaced_id}", headers=ORIGIN).status_code == 200
        deleted_rows = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        p3 = client.patch(f"/api/events/{ev['event_id']}", json=patch_body, headers=ORIGIN)
        assert p3.status_code == 409
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == deleted_rows

        # NPS contribution, charge and scheme change all replay by key.
        acc = client.post(
            "/api/nps/accounts",
            json={"pan": PAN_A, "pran": "110000000041", "tier": "I"},
            headers=ORIGIN,
        )
        assert acc.status_code == 200, acc.text
        acc_id = acc.json()["id"]
        contrib = {
            "pan": PAN_A,
            "account_id": acc_id,
            "scheme_code": "SM001001",
            "pension_fund_manager": "SBI Pension Funds",
            "asset_class": "E",
            "trade_date": today,
            "quantity": "10",
            "price": "10",
            "amount": "100",
            "fees": "0",
            "save_key": "k-nps-contrib",
        }
        c1 = client.post("/api/nps/contributions", json=contrib, headers=ORIGIN)
        assert c1.status_code == 200, c1.text
        nps_events = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        c2 = client.post("/api/nps/contributions", json=contrib, headers=ORIGIN)
        assert c2.json() == c1.json()
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == nps_events
        bad_c = client.post(
            "/api/nps/contributions", json={**contrib, "quantity": "11", "amount": "110"}, headers=ORIGIN
        )
        assert bad_c.status_code == 400 and "different entry" in bad_c.json()["detail"]

        change = {
            "pan": PAN_A,
            "account_id": acc_id,
            "from_instrument_id": c1.json()["instrument_id"],
            "trade_date": today,
            "units_out": "2",
            "units_in": "2",
            "to_scheme_code": "SM009002",
            "to_pension_fund_manager": "SBI Pension Funds",
            "to_asset_class": "E",
            "to_tier": "I",
            "save_key": "k-nps-change",
        }
        s1 = client.post("/api/nps/scheme-changes", json=change, headers=ORIGIN)
        assert s1.status_code == 200, s1.text
        nps_rows = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        s2 = client.post("/api/nps/scheme-changes", json=change, headers=ORIGIN)
        assert s2.json() == s1.json()
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == nps_rows

        to_inst = s1.json()["to_instrument_id"]
        charge = {
            "pan": PAN_A,
            "account_id": acc_id,
            "instrument_id": to_inst,
            "trade_date": today,
            "quantity": "0.5",
            "save_key": "k-nps-charge",
        }
        ch1 = client.post("/api/nps/charges", json=charge, headers=ORIGIN)
        if ch1.status_code == 409:
            charge["confirm_shortfall"] = True
            ch1 = client.post("/api/nps/charges", json=charge, headers=ORIGIN)
        assert ch1.status_code == 200, ch1.text
        nps_rows2 = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        ch2 = client.post("/api/nps/charges", json=charge, headers=ORIGIN)
        assert ch2.json() == ch1.json()
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == nps_rows2
    conn.close()

# --------------------------------------------------------------------------------------
# #168 PDF and Excel limits
# --------------------------------------------------------------------------------------

def _pdf_with_stream(filter_dict: bytes, compressed: bytes, extra_objs: list[bytes] | None = None) -> bytes:
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R /MediaBox [0 0 595 842] >>\nendobj\n",
        b"4 0 obj\n<< /Length %d " % len(compressed) + filter_dict + b" >>\nstream\n" + compressed + b"\nendstream\nendobj\n",
    ]
    objs.extend(extra_objs or [])
    return b"%PDF-1.4\n" + b"".join(objs) + b"trailer\n<< /Root 1 0 R >>\n%%EOF\n"

def _rss_mb() -> float:
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    except OSError:
        pass
    return 0.0

def test_pdf_bomb_refused_in_child_with_low_server_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep this a deterministic low-memory safety test after the normal PDF budget was raised.
    from chavanni.core import ingest
    monkeypatch.setattr(ingest.limited_child, "PDF_CHILD_MEMORY_LIMIT", 128 * 1024 * 1024)
    monkeypatch.setattr(ingest.limited_child, "PDF_CHILD_MIN_MEMORY_LIMIT", 128 * 1024 * 1024)
    # The 280 KB Flate PDF bomb from #168 (unpacks to ~100 MB of page text).
    c = zlib.compressobj(9)
    pieces = []
    for _ in range(100):
        pieces.append(
            c.compress(b"BT /F1 8 Tf 10 10 Td (Consolidated Account Statement) Tj ET\n" * 16000)
        )
    compressed = b"".join(pieces) + c.flush()
    pdf = _pdf_with_stream(b"/Filter /FlateDecode", compressed)
    before = _rss_mb()
    t0 = time.monotonic()
    with pytest.raises(IngestionError, match="refused"):
        parse_cas_pdf(pdf)
    elapsed = time.monotonic() - t0
    added = _rss_mb() - before
    assert elapsed < 30, f"PDF bomb refusal took {elapsed:.2f}s"
    assert added < 100, f"server memory grew by {added:.1f} MB"

def test_parsed_statement_json_roundtrip() -> None:
    from chavanni.core.ingest.child_jobs import statement_from_jsonable, statement_to_jsonable
    from chavanni.core.ingest.models import (
        ParsedAccount,
        ParsedEvent,
        ParsedInstrument,
        ParsedSnapshot,
        ParsedStatement,
    )

    stmt = ParsedStatement(
        source_kind="cas_cams",
        parser_version="cas-v3",
        accounts=[
            ParsedAccount(
                account_key="mf_folio:CAMS:F1",
                kind="mf_folio",
                institution="CAMS",
                external_id="F1",
                detected_pan=PAN_A,
                holder_names=("A", "B"),
                coverage_start=date(2025, 1, 1),
                coverage_end=date(2026, 1, 1),
            )
        ],
        instruments={
            "INE009A01021": ParsedInstrument(
                instrument_key="INE009A01021",
                kind="mutual_fund",
                isin="INE009A01021",
                amfi_code="100",
                ticker=None,
                exchange="AMFI",
                name="Example Fund",
                metadata={"nested": ["x", 1, True, None]},
            )
        },
        events=[
            ParsedEvent(
                account_key="mf_folio:CAMS:F1",
                instrument_key="INE009A01021",
                event_type="BUY",
                trade_date=date(2025, 1, 2),
                settle_date=None,
                quantity=Decimal("1.2345"),
                price=Decimal("10.25"),
                amount=Decimal("12.65"),
                fees=Decimal("0.01"),
                dedup_key="k",
                occurrence_index=1,
                detail={"stt": "0.02", "flag": True, "n": 2},
            )
        ],
        snapshots=[
            ParsedSnapshot(
                account_key="mf_folio:CAMS:F1",
                instrument_key="INE009A01021",
                as_of=date(2026, 1, 1),
                reported_units=Decimal("1.2345"),
                reported_value=Decimal("20.00"),
            )
        ],
        warnings=["w"],
        column_mapping={"sheet": "S1"},
    )
    assert statement_from_jsonable(statement_to_jsonable(stmt)) == stmt

def test_every_excel_reader_uses_the_checked_child() -> None:
    import zipfile

    from chavanni.core.ingest.parsers import mapped_columns

    xml_rows = "".join(
        f'<row r="{i}"><c r="A{i}"><v>{i}</v></c></row>' for i in range(1, 200_002)
    )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{xml_rows}</sheetData></worksheet>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/></Relationships>',
        )
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    raw = buf.getvalue()
    with pytest.raises(IngestionError, match="200,000 rows"):
        parse_zerodha_tradebook(raw, is_xlsx=True, filename="t.xlsx")
    with pytest.raises(IngestionError, match="200,000 rows"):
        mapped_columns._read_xlsx(raw, None)

# --------------------------------------------------------------------------------------
# #169 request limits middleware
# --------------------------------------------------------------------------------------

async def _raw_http(
    app: Any,
    *,
    method: str,
    path: str,
    headers: list[tuple[bytes, bytes]],
    chunks: list[bytes],
) -> tuple[int, bytes, int]:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 1234),
        "server": ("localhost", 443),
        "state": {},
    }
    calls = 0
    messages: list[dict] = []

    async def receive():
        nonlocal calls
        calls += 1
        if chunks:
            body = chunks.pop(0)
            return {"type": "http.request", "body": body, "more_body": bool(chunks)}
        return {"type": "http.disconnect"}

    async def send(msg):
        messages.append(msg)

    await asyncio.wait_for(app(scope, receive, send), timeout=5)
    status = next(m["status"] for m in messages if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return status, body, calls
def test_caddyfile_has_matching_body_limit_and_read_timeout() -> None:
    text = Path("deploy/Caddyfile").read_text()
    assert "request_body" in text and "max_size 54MB" in text
    assert "read_body" in text
def test_other_small_points(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, conn, client, _sess = _setup(tmp_path, seed=False)
    with client:
        # Unwritable second backup folder is a clear 400, not an internal error.
        import chavanni.core.backup_folders as bf

        marker_dir = tmp_path / "second"
        marker_dir.mkdir()
        monkeypatch.setattr(bf, "write_marker", lambda *_a, **_k: (_ for _ in ()).throw(PermissionError(13, "Permission denied")))
        r = client.patch(
            "/api/settings/preferences",
            json={"preferences": {"backup_second_dir": str(marker_dir)}, "confirm_backup_second_dir": True},
            headers=ORIGIN,
        )
        assert r.status_code == 400, r.text
        assert "Could not write" in r.json()["detail"]
        # A schedule that can never run is refused and the old one stays.
        before = client.get("/api/settings/summary").json()["scheduled_jobs"]
        bad = client.put(
            "/api/settings/schedules/sync-nav", json={"enabled": True, "cron": "0 0 30 2 *"}, headers=ORIGIN
        )
        assert bad.status_code == 400, bad.text
        after = client.get("/api/settings/summary").json()["scheduled_jobs"]
        assert before == after
        # A very long event number is a 404, not a 500.
        long_num = "9" * 100
        assert client.patch(f"/api/events/{long_num}", json={"amount": "1"}, headers=ORIGIN).status_code == 404
        assert client.delete(f"/api/events/{long_num}", headers=ORIGIN).status_code == 404
        # PAN in a file name is masked in Import history.
        with write_tx(conn):
            conn.execute(
                "INSERT INTO import_files (sha256, filename, parser_version, source_kind, imported_at) "
                "VALUES ('abc', 'AAAPZ5454Q_stmt.csv', 'v1', 'chavanni_csv', '2026-12-18T00:00:00+00:00')"
            )
        imports = client.get("/api/imports").json()
        assert "AAAPZ5454Q" not in json.dumps(imports)
        assert "******454Q" in imports[0]["filename"]
    conn.close()

def test_preview_epf_calls_rupees_and_feed_runs_are_recorded(tmp_path: Path) -> None:
    cfg, conn, client, _sess = _setup(tmp_path, seed=False)
    # EPF contribution preview says rupees, not units.
    raw = (
        "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
        f"EPF-A,{PAN_A},epf,,,EPF A,CONTRIBUTION,2026-12-18,1,1,1440000,0\n"
    ).encode()
    prev = preview_import(conn, raw, "epf.csv")
    joined = " ".join(prev.warnings)
    assert "14,40,000" in joined and "rupee" not in joined.lower()
    assert "1440000 units" not in joined and "adds ₹14,40,000" in joined
    conn.close()

    # Immediate price refresh records feed runs so Overview and Data Health do not say "never ran".
    cfg2, conn2, client2, _sess2 = _setup(tmp_path / "feeds", seed=False)
    today = today_ist()
    with write_tx(conn2):
        conn2.execute("INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Primary', 1, '2026-01-01')", (PAN_A,))
        acc = conn2.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES ('mf_folio', 'Fund House', 'F1', ?, '2026-01-01')",
            (PAN_A,),
        ).lastrowid
        fund = conn2.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('mutual_fund', 'INF879O01027', 'Made Up Fund')"
        ).lastrowid
        stock_acc = conn2.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES ('demat', 'Broker', 'D1', ?, '2026-01-01')",
            (PAN_A,),
        ).lastrowid
        stock = conn2.execute(
            "INSERT INTO instruments (kind, isin, ticker, exchange, name) VALUES ('equity', 'INE009A01021', 'INFY', 'NSE', 'Infosys')"
        ).lastrowid
        for aid, iid in ((acc, fund), (stock_acc, stock)):
            conn2.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
                "price, amount, fees, source_kind, dedup_key, occurrence_index, created_at) "
                "VALUES ('BUY', ?, ?, '2025-01-10', '10', '100', '1000', '0', 'manual', ?, 0, '2026-01-01')",
                (aid, iid, f"k-{iid}"),
            )
    amfi_text = (
        "Open Ended Schemes(Equity Scheme - Large Cap Fund)\n"
        "Made Up Mutual Fund\n"
        f"123456;INF879O01027;-;Made Up Fund - Direct Plan - Growth;10.0000;{today.strftime('%d-%b-%Y')}\n"
    )
    days_back = today.weekday() - 4 if today.weekday() >= 5 else 0
    expected_date = today - __import__("datetime").timedelta(days=days_back)
    csv_text = (
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,ClsPric,PrvsClsgPric\n"
        f"{expected_date.isoformat()},{expected_date.isoformat()},CM,NSE,STK,1,INE009A01021,INFY,EQ,101.00,99.00\n"
    )
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("bhav.csv", csv_text)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "portal.amfiindia.com" in url:
            return httpx.Response(200, text=amfi_text)
        if "nsearchives.nseindia.com" in url:
            return httpx.Response(200, content=zbuf.getvalue())
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        res = immediate.refresh_missing_prices(conn2, cfg2, http=http)
    assert "sync_nav" not in res["errors"] and "sync_bhavcopy" not in res["errors"]
    assert latest_feed_run(conn2, "sync-nav").status == "ok"
    assert latest_feed_run(conn2, "sync-bhavcopy").status == "ok"
    assert latest_feed_check(conn2, "sync-nav").data_date == today
    assert latest_feed_check(conn2, "sync-bhavcopy").data_date == expected_date
    with client2:
        health = client2.get("/api/data-health").json()
        feeds = {f["job_name"]: f for f in health["feeds"]}
        assert feeds["sync-nav"]["last_run_status"] == "ok"
        assert feeds["sync-nav"]["data_date"] == today.isoformat()
        assert feeds["sync-bhavcopy"]["last_run_status"] == "ok"
        ov = client2.get("/api/overview").json()
        chips = {c["source_kind"]: c for c in ov["freshness_chips"]}
        assert chips["sync-nav"]["last_date"] == today.isoformat()
        assert chips["sync-nav"]["last_checked_at"] is not None
        assert chips["sync-bhavcopy"]["last_date"] == expected_date.isoformat()
    conn2.close()
