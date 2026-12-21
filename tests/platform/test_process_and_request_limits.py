"""Process isolation, stdout limits and request edge cases."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest import limited_child
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.parsers import mapped_columns
from chavanni.core.ingest.parsers.cas_pdf import parse_cas_pdf
from chavanni.core.ingest.parsers.zerodha import parse_zerodha_tradebook
from chavanni.core.seed_demo import seed_demo_data
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

ORIGIN = {"Origin": "https://localhost"}
PAN_A = "ABCDE1234F"
PAN_B = "FGHIJ5678K"


def _setup(tmp_path: Path, *, seed: bool = True):
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    if seed:
        seed_demo_data(conn)
    sess = create_session(conn, scope="full")
    ids = {r["pan"]: r["pan_id"] for r in conn.execute("SELECT pan, pan_id FROM pans")}
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return cfg, conn, client, ids



def _manual(pan: str, **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "pan": pan,
        "account_institution": "Manual",
        "account_external_id": "REVIEW3-ACCT",
        "kind": "equity",
        "isin": "INE000A01012",
        "ticker": "REV3",
        "name": "Review Three Ltd",
        "event_type": "BUY",
        "trade_date": "2025-01-10",
        "quantity": "1",
        "price": "100",
        "amount": "100",
        "fees": "0",
    }
    body.update(overrides)
    return body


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


# 1. Child must not import modules from the current folder.
def test_child_ignores_modules_in_current_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "planted-ran"
    cwd = tmp_path / "downloads"
    cwd.mkdir()
    planted = f"open({str(marker)!r}, 'a').write('{marker.name}\\n')\nraise ImportError('planted module ran')\n"
    (cwd / "json.py").write_text(planted)
    (cwd / "openpyxl.py").write_text(planted)
    (cwd / "chavanni").mkdir()
    (cwd / "chavanni" / "__init__.py").write_text(planted)
    raw = _tradebook_xlsx()
    monkeypatch.chdir(cwd)
    parsed = parse_zerodha_tradebook(raw, is_xlsx=True, filename="tb.xlsx")
    assert len(parsed.events) == 1
    with pytest.raises(IngestionError):
        parse_cas_pdf(b"%PDF-1.4\nnot-valid")
    assert not marker.exists()


# 2. Child stdout is capped, and repeated long text is written once.
def test_child_stdout_limit_refuses_with_plain_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(limited_child, "MAX_CHILD_STDOUT_BYTES", 120)
    with pytest.raises(IngestionError, match="refused"):
        parse_cas_pdf(b"%PDF-1.4\nnot-valid")


def test_shared_workbook_text_is_not_duplicated_into_server_memory(tmp_path: Path) -> None:
    import openpyxl

    text = "Repeated long cell text " * 220_000  # ~5.5 million characters
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    for _ in range(80):
        ws.append([text])
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    raw = buf.getvalue()
    assert len(raw) < 30_000

    def rss_mb() -> float:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
        return 0.0

    before = rss_mb()
    try:
        parse_zerodha_tradebook(raw, is_xlsx=True, filename="big-string.xlsx")
    except IngestionError:
        pass
    added = rss_mb() - before
    assert added < 120, f"server memory grew by {added:.1f} MB"



# 4. Formatted empty cell in the last Excel row is ignored, like main.
def test_formatted_empty_last_row_does_not_refuse_tradebook() -> None:
    base = _tradebook_xlsx()
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(base)) as src, zipfile.ZipFile(out, "w") as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                text = data.decode("utf-8")
                text = text.replace(
                    "</sheetData>",
                    '<row r="1048576"><c r="A1048576" s="0"/></row></sheetData>',
                )
                data = text.encode("utf-8")
            dst.writestr(item, data)
    raw = out.getvalue()
    parsed = parse_zerodha_tradebook(raw, is_xlsx=True, filename="tb.xlsx")
    assert len(parsed.events) == 1
    table = mapped_columns._read_xlsx(raw, None)
    assert table.rows



# 8. Lost answer, entry deleted, repeat old key: clear 409, never Saved with nothing saved.
def test_retry_after_delete_is_a_plain_409_for_manual_and_corporate_and_nps(tmp_path: Path) -> None:
    cfg, conn, client, _ids = _setup(tmp_path, seed=False)
    with client:
        body = _manual(PAN_A, save_key="r3-manual-delete")
        first = client.post("/api/manual-events", json=body, headers=ORIGIN)
        assert first.status_code == 200, first.text
        ev_id = first.json()["event_id"]
        assert client.delete(f"/api/events/{ev_id}", headers=ORIGIN).status_code == 200
        rows = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        retry = client.post("/api/manual-events", json=body, headers=ORIGIN)
        assert retry.status_code == 409, retry.text
        detail = retry.json()["detail"]
        assert "deleted" in detail.lower() and "saved" not in detail.lower().replace("not saved", "")
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == rows

        base = client.post(
            "/api/manual-events",
            json=_manual(PAN_A, save_key="r3-action-base"),
            headers=ORIGIN,
        )
        assert base.status_code == 200, base.text
        action = {
            "instrument_id": base.json()["instrument_id"],
            "action_kind": "SPLIT",
            "ex_date": "2025-07-01",
            "ratio_num": "2",
            "ratio_den": "1",
            "save_key": "r3-action-delete",
        }
        a1 = client.post("/api/corporate-actions", json=action, headers=ORIGIN)
        assert a1.status_code == 200, a1.text
        assert client.delete(
            f"/api/corporate-actions/{a1.json()['id']}", headers=ORIGIN
        ).status_code == 200
        actions = conn.execute("SELECT count(*) FROM corporate_actions").fetchone()[0]
        a2 = client.post("/api/corporate-actions", json=action, headers=ORIGIN)
        assert a2.status_code == 409, a2.text
        assert conn.execute("SELECT count(*) FROM corporate_actions").fetchone()[0] == actions

        acc = client.post(
            "/api/nps/accounts",
            json={"pan": PAN_A, "pran": "110000000041", "tier": "I"},
            headers=ORIGIN,
        )
        assert acc.status_code == 200, acc.text
        contrib = {
            "pan": PAN_A,
            "account_id": acc.json()["id"],
            "scheme_code": "SM001001",
            "pension_fund_manager": "SBI Pension Funds",
            "asset_class": "E",
            "trade_date": "2025-01-10",
            "quantity": "10",
            "price": "10",
            "amount": "100",
            "fees": "0",
            "save_key": "r3-nps-delete",
        }
        c1 = client.post("/api/nps/contributions", json=contrib, headers=ORIGIN)
        assert c1.status_code == 200, c1.text
        assert client.delete(
            f"/api/events/{c1.json()['event_id']}", headers=ORIGIN
        ).status_code == 200
        events = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        c2 = client.post("/api/nps/contributions", json=contrib, headers=ORIGIN)
        assert c2.status_code == 409, c2.text
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == events
    conn.close()


def test_pdf_child_gets_a_long_time_limit_for_big_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run(job: str, data: bytes, **kwargs: object) -> object:
        captured.update(job=job, **kwargs)
        raise IngestionError("stop")

    monkeypatch.setattr(limited_child, "run_limited_job", fake_run)
    with pytest.raises(IngestionError):
        parse_cas_pdf(b"%PDF-1.4\nnot-valid")
    assert captured["job"] == "cas_pdf"
    assert float(captured["timeout"]) >= 300.0
    assert "split it or export a shorter period" in str(captured["refusal_message"])
