"""File processing limits: authenticated route options, child parsing, save keys and masking."""

from __future__ import annotations

import asyncio
import io
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.parsers import cas_pdf, mapped_columns
from chavanni.core.ingest.parsers.cas_pdf import parse_cas_pdf
from chavanni.core.ingest.parsers.zerodha import parse_zerodha_tradebook
from chavanni.core.seed_demo import seed_demo_data
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name
from chavanni.web.request_limits import JSON_REQUEST_LIMIT, request_limit

ORIGIN = {"Origin": "https://localhost"}
ACCEPT = {"Accept": "application/json, text/event-stream"}
PAN_A = "ABCDE1234F"
PAN_B = "FGHIJ5678K"

def _setup(tmp_path: Path) -> tuple[Config, Any, TestClient, str, str]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    sess = create_session(conn, scope="full")
    ids = {r["pan"]: r["pan_id"] for r in conn.execute("SELECT pan, pan_id FROM pans")}
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return cfg, conn, client, sess.session_id, ids[PAN_A]

async def _raw_http(
    app: Any,
    *,
    method: str,
    path: str,
    headers: list[tuple[bytes, bytes]],
    chunks: list[bytes],
) -> tuple[int, int]:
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
    return status, calls

# ---------------------------------------------------------------------------
# Finding 4: every method / path authenticated before body, small GET/HEAD bodies
# ---------------------------------------------------------------------------

def test_head_get_delete_options_are_authenticated_and_small_bodies(tmp_path: Path) -> None:
    cfg, conn, _client, session, _pid = _setup(tmp_path)
    conn.close()
    app = create_app(cfg)
    cookie = f"{session_cookie_name(cfg)}={session}".encode()

    async def run() -> None:
        for method in ("HEAD", "GET", "DELETE", "OPTIONS"):
            status, calls = await _raw_http(
                app,
                method=method,
                path="/api/imports/preview",
                headers=[(b"content-length", b"600000000")],
                chunks=[b"x"],
            )
            assert status == 401 and calls == 0, (method, status, calls)
        # Unknown restore paths have no 2 GB allowance and refuse before the body.
        status, calls = await _raw_http(
            app,
            method="HEAD",
            path="/api/backup/restore",
            headers=[(b"cookie", cookie), (b"transfer-encoding", b"chunked")],
            chunks=[b"x" * (1024 * 1024)] * 3,
        )
        assert status == 413, status
        assert calls == 1  # first chunk arrived, then refused by the few-KB method cap
        assert request_limit("POST", "/api/backup/restore") == JSON_REQUEST_LIMIT
        assert request_limit("POST", "/api/restore") == JSON_REQUEST_LIMIT
        # Authenticated bodies on GET/HEAD/DELETE/OPTIONS are capped to a few KB.
        for method in ("GET", "HEAD", "DELETE", "OPTIONS"):
            status, calls = await _raw_http(
                app,
                method=method,
                path="/api/imports/preview",
                headers=[(b"content-length", b"20000"), (b"cookie", cookie)],
                chunks=[b"x" * 20000],
            )
            assert status == 413 and calls == 0, (method, status, calls)
        # Duplicate and quoted cookies are read the same way as the app itself.
        status, calls = await _raw_http(
            app,
            method="GET",
            path="/api/meta",
            headers=[
                (
                    b"cookie",
                    f'{session_cookie_name(cfg)}=wrong; {session_cookie_name(cfg)}="{session}"'.encode(),
                )
            ],
            chunks=[],
        )
        assert status == 200, status
        # Unrelated JSON cookies (e.g. Google's g_state on localhost) must not hide the session,
        # regardless of order or how the Cookie headers are split.
        name = session_cookie_name(cfg)
        json_cookie = 'g_state={"a":1,"b":2}'
        for headers in (
            [(b"cookie", f"{json_cookie}; {name}={session}".encode())],
            [(b"cookie", f"{name}={session}; {json_cookie}".encode())],
            [(b"cookie", json_cookie.encode()), (b"cookie", f"{name}={session}".encode())],
        ):
            status, calls = await _raw_http(
                app, method="GET", path="/api/meta", headers=headers, chunks=[]
            )
            assert status == 200, (headers, status)
        status, calls = await _raw_http(
            app,
            method="GET",
            path="/api/meta",
            headers=[(b"cookie", f"{name}={session}; {name}=wrong".encode())],
            chunks=[],
        )
        assert status == 401, status

    asyncio.run(run())
def test_corrupt_pdf_is_parsed_only_in_child(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("PDF must not be parsed in the parent process")

    monkeypatch.setattr(cas_pdf, "_parse_cas_pdf_local", explode)
    with pytest.raises(IngestionError):
        parse_cas_pdf(b"%PDF-1.4\nnot-actually-valid-xref-trailer")

def test_pdf_child_cannot_start_gives_one_plain_message(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def fail(*_args: object, **_kwargs: object) -> object:
        raise FileNotFoundError("no python")

    monkeypatch.setattr(subprocess, "Popen", fail)
    with pytest.raises(IngestionError, match="refused"):
        parse_cas_pdf(b"%PDF-1.4\nnot-actually-valid-xref-trailer")

# ---------------------------------------------------------------------------
# Finding 6: workbooks are parsed in the limited child too
# ---------------------------------------------------------------------------

def _tradebook_xlsx() -> bytes:
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["symbol", "isin", "trade_date", "trade_type", "quantity", "price"])
    ws.append(["INFY", "INE009A01021", "2025-01-10", "buy", 1, 100])
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()

def test_excel_workbooks_open_only_in_child(monkeypatch: pytest.MonkeyPatch) -> None:
    import openpyxl

    raw = _tradebook_xlsx()

    def explode(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("openpyxl must not open workbook in the parent process")

    monkeypatch.setattr(openpyxl, "load_workbook", explode)
    parsed = parse_zerodha_tradebook(raw, is_xlsx=True, filename="t.xlsx")
    assert len(parsed.events) == 1
    table = mapped_columns._read_xlsx(raw, None)
    assert table.header_row is not None and table.rows

# ---------------------------------------------------------------------------
# Second review: confirmations in save keys, imported holdings, leap-day schedules,
# file names inside longer words and undo text
# ---------------------------------------------------------------------------

def _manual(pan: str, **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "pan": pan,
        "account_institution": "Manual",
        "account_external_id": "MANUAL-REVIEW",
        "kind": "equity",
        "isin": "INE000A01012",
        "ticker": "REVCO",
        "name": "Review Holding Ltd",
        "event_type": "BUY",
        "trade_date": "2026-01-10",
        "quantity": "5",
        "price": "100",
        "amount": "500",
        "fees": "0",
    }
    body.update(overrides)
    return body

def test_record_anyway_confirmation_is_not_part_of_the_save_key(tmp_path: Path) -> None:
    cfg, conn, client, _session, _pid = _setup(tmp_path)
    with client:
        buy = client.post("/api/manual-events", json=_manual(PAN_A, save_key="buy-key"), headers=ORIGIN)
        assert buy.status_code == 200, buy.text
        sale = _manual(
            PAN_A,
            event_type="SELL",
            quantity="10",
            price="110",
            amount="1100",
            save_key="sale-confirm-key",
        )
        r409 = client.post("/api/manual-events", json=sale, headers=ORIGIN)
        assert r409.status_code == 409, r409.text
        confirmed = client.post(
            "/api/manual-events",
            json={**sale, "confirm_shortfall": True},
            headers=ORIGIN,
        )
        assert confirmed.status_code == 200, confirmed.text
        rows = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        # Losing that answer and pressing Save again (without confirm_shortfall) is the same save.
        retry = client.post("/api/manual-events", json=sale, headers=ORIGIN)
        assert retry.status_code == 200, retry.text
        assert retry.json() == confirmed.json()
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == rows
        # The refusal says the first entry was saved and kept, not "save key".
        other = client.post(
            "/api/manual-events",
            json={**sale, "quantity": "11", "amount": "1210", "confirm_shortfall": True},
            headers=ORIGIN,
        )
        assert other.status_code == 400
        detail = other.json()["detail"]
        assert "first entry was saved" in detail and "save key" not in detail.lower()

def test_manual_add_to_existing_imported_holding_keeps_its_long_name_and_isin(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    with client:
        first = client.post("/api/manual-events", json=_manual(PAN_A), headers=ORIGIN)
        assert first.status_code == 200, first.text
        inst_id = first.json()["instrument_id"]
        long_name = "Long imported holding name " * 8
        conn.execute(
            "UPDATE instruments SET name = ?, isin = ? WHERE id = ?",
            (long_name, "INE009A01020", inst_id),
        )
        conn.commit()
        another = client.post(
            "/api/manual-events",
            json=_manual(
                PAN_A,
                name=long_name,
                isin="INE009A01020",
                ticker="REVCO",
                quantity="1",
                amount="100",
                save_key="existing-holding-add",
            ),
            headers=ORIGIN,
        )
        assert another.status_code == 200, another.text
        assert another.json()["instrument_id"] == inst_id
        assert conn.execute("SELECT count(*) FROM instruments").fetchone()[0] == 1
    conn.close()

def test_leap_day_schedule_is_accepted(tmp_path: Path) -> None:
    cfg, conn, client, _session, _pid = _setup(tmp_path)
    with client:
        r = client.put(
            "/api/settings/schedules/sync-nav",
            json={"enabled": True, "cron": "0 0 29 2 *"},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        next_run = r.json().get("next_run_at") or ""
        assert "2028-02-29" in next_run, r.json()
    conn.close()

def test_file_names_mask_pans_inside_longer_words_and_known_pans(tmp_path: Path) -> None:
    from chavanni.core.log_redaction import mask_pans_in_filename

    assert "AAAPZ5454Q" not in mask_pans_in_filename(
        "idAAAPZ5454Q01011990.csv", ["AAAPZ5454Q"]
    )
    assert "AAAPZ" not in mask_pans_in_filename(
        "AAAPZ 5454 Q_stmt.csv", ["AAAPZ5454Q"]
    )
    assert "ZZZZZ9999Z" not in mask_pans_in_filename(
        "report-ZZZZZ9999Z-2026.csv", []
    )
    cfg, conn, client, _session, _pid = _setup(tmp_path)
    conn.execute(
        "INSERT INTO import_files (sha256, filename, parser_version, source_kind, imported_at, status) "
        "VALUES (?, ?, 'v1', 'chavanni_csv', '2026-12-18T00:00:00+00:00', 'committed')",
        ("a" * 64, "idAAAPZ5454Q01011990.csv"),
    )
    conn.execute(
        "INSERT INTO import_files (sha256, filename, parser_version, source_kind, imported_at, status) "
        "VALUES (?, ?, 'v1', 'chavanni_csv', '2026-12-18T00:00:00+00:00', 'committed')",
        ("b" * 64, "ABCDE 1234 F_stmt.csv"),
    )
    conn.commit()
    with client:
        rows = client.get("/api/imports").json()
        names = [r["filename"] for r in rows]
        assert all("ABCDE" not in n for n in names), names
    conn.close()

def test_pdf_child_keeps_password_out_of_argv_and_env_and_treats_nul_as_wrong(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from chavanni.core.ingest.limited_child import child_memory_limit
    from chavanni.core.ingest.models import PasswordRequiredError

    captured: dict[str, object] = {}
    real_popen = subprocess.Popen

    def spy(cmd, **kwargs):  # type: ignore[no-untyped-def]
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")
        return real_popen(cmd, **kwargs)

    monkeypatch.setattr("chavanni.core.ingest.limited_child.subprocess.Popen", spy)
    with pytest.raises(IngestionError):
        parse_cas_pdf(b"%PDF-1.4\nnot-a-real-pdf", password="SECRET-PDF-PASSWORD-987")
    assert "SECRET-PDF-PASSWORD-987" not in " ".join(str(x) for x in captured["cmd"])
    assert "SECRET-PDF-PASSWORD-987" not in str(captured["env"])
    with pytest.raises(PasswordRequiredError, match="Incorrect or missing CAS PDF password"):
        parse_cas_pdf(b"%PDF-1.4\nnot-a-real-pdf", password="bad\x00pass")
    # The memory cap is lowered when the machine has little free memory.
    monkeypatch.setattr(
        "chavanni.core.ingest.limited_child.available_memory_bytes",
        lambda: 600 * 1024 * 1024,
    )
    assert child_memory_limit() < 1024 * 1024 * 1024


def test_pdf_memory_budget_is_larger_and_adapts_to_available_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from chavanni.core.ingest.limited_child import (
        PDF_CHILD_MEMORY_LIMIT,
        PDF_CHILD_MIN_MEMORY_LIMIT,
        child_memory_limit,
    )

    monkeypatch.setattr(
        "chavanni.core.ingest.limited_child.available_memory_bytes",
        lambda: 8 * 1024 * 1024 * 1024,
    )
    assert child_memory_limit(
        maximum=PDF_CHILD_MEMORY_LIMIT,
        minimum=PDF_CHILD_MIN_MEMORY_LIMIT,
    ) == PDF_CHILD_MEMORY_LIMIT

    monkeypatch.setattr(
        "chavanni.core.ingest.limited_child.available_memory_bytes",
        lambda: 600 * 1024 * 1024,
    )
    assert child_memory_limit(
        maximum=PDF_CHILD_MEMORY_LIMIT,
        minimum=PDF_CHILD_MIN_MEMORY_LIMIT,
    ) == PDF_CHILD_MIN_MEMORY_LIMIT


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process RSS API")
def test_windows_child_memory_monitor_can_read_process_rss() -> None:
    from chavanni.core.ingest.limited_child import _process_rss_bytes

    assert _process_rss_bytes(os.getpid()) is not None
    assert _process_rss_bytes(os.getpid()) > 0
