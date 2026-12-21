"""One data-quality model across the app, API and API (issue #17).

All PANs, names, accounts and statements here are made up.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ledger.engine import load_ledger, replay_lots
from chavanni.core.ledger.quality import (
    CLASSIFICATION_GUESSED,
    COST_UNKNOWN,
    EXACT,
    INCOMPLETE,
    PRICE_MISSING,
    PRICE_STALE,
    build_quality,
    harvest_candidate_quality,
    holding_quality,
    incomplete_row_quality,
    lot_quality,
    make_reason,
    price_is_stale,
    quality_payload,
    realized_row_quality,
    worst_state,
)
from chavanni.core.pans import pan_ids
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "QQQQQ1111Q"  # allow-listed made-up sample PAN
FY = "2026-27"
TODAY = date(2026, 12, 10)
ORIGIN = {"Origin": "https://localhost"}
HDFC = "INE040A01034"
INFY = "INE009A01021"

@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime.combine(TODAY, datetime.min.time(), tzinfo=UTC).replace(hour=6)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)

def _setup(tmp_path: Path) -> tuple[Config, sqlite3.Connection]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg, connect_rw(cfg.db_path)

def _client(cfg: Config, conn: sqlite3.Connection) -> TestClient:
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client
def _manual(client: TestClient, **overrides: object) -> int:
    body: dict[str, object] = {
        "pan": PAN,
        "account_institution": "Manual",
        "account_external_id": "MANUAL-1",
        "kind": "equity",
        "isin": HDFC,
        "ticker": "HDFCBANK",
        "name": "HDFC Bank Ltd",
        "event_type": "BUY",
        "trade_date": "2025-01-10",
        "quantity": "10",
        "price": "100",
        "amount": "1000.00",
        "fees": "0",
    }
    body.update(overrides)
    r = client.post("/api/manual-events", json=body, headers=ORIGIN)
    assert r.status_code == 200, r.text
    return int(r.json()["event_id"])

def _pid(conn: sqlite3.Connection) -> str:
    return pan_ids(conn)[PAN]

def _inst_id(conn: sqlite3.Connection, isin: str) -> int:
    return int(conn.execute("SELECT id FROM instruments WHERE isin = ?", (isin,)).fetchone()["id"])

def _price(conn: sqlite3.Connection, instrument_id: int, price: str, on: date = date(2026, 12, 9), source: str = "nse_bhavcopy") -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price, prev_close, currency) VALUES (?, ?, ?, ?, NULL, 'INR')",
            (instrument_id, on.isoformat(), source, price),
        )

def _import_demat_opening(
    cfg: Config, conn: sqlite3.Connection, equities: list[tuple[str, str, str, str]]
) -> None:
    data = {
        "file_type": "CDSL",
        "statement_period": {"from": "2026-11-01", "to": "2026-11-30"},
        "investor_info": {"name": "Test Investor"},
        "accounts": [
            {
                "name": "Example Broking",
                "type": "CDSL Demat Account",
                "dp_id": "12081600",
                "client_id": "99998888",
                "owners": [{"name": "Test Investor", "PAN": PAN}],
                "equities": [
                    {
                        "name": name,
                        "isin": isin,
                        "num_shares": qty,
                        "price": px,
                        "value": str(Decimal(qty) * Decimal(px)),
                        "symbol": name.split()[0].upper(),
                        "exchange": "NSE",
                    }
                    for isin, name, qty, px in equities
                ],
                "mutual_funds": [],
                "bonds": [],
            }
        ],
    }
    from chavanni.core.ingest.pipeline import commit_import, preview_import

    raw = b"%PDF-1.4 made-up demat cas for quality"
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=data):
        prev = preview_import(conn, raw, "demat.pdf")
        commit_import(
            conn,
            cfg,
            prev,
            raw,
            pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
        )

# --------------------------------------------------------------------------------------
# States, order and empty portfolio
# --------------------------------------------------------------------------------------

def test_states_worst_wins_and_unknown_value_is_never_invented() -> None:
    assert worst_state([EXACT, "estimated", "incomplete", "unknown"]) == "unknown"
    assert worst_state(["exact", "estimated", "incomplete"]) == "incomplete"
    assert worst_state(["exact", "estimated"]) == "estimated"
    assert worst_state([]) == "exact"

    q = build_quality(
        [
            make_reason(PRICE_STALE, value=Decimal("500")),
            make_reason(PRICE_MISSING),
        ],
        figure_known=True,
        cap_unknown=True,
    )
    assert q.state == INCOMPLETE
    assert [r.code for r in q.reasons] == [PRICE_MISSING, PRICE_STALE]
    payload = quality_payload(q)
    missing = next(r for r in payload["reasons"] if r["code"] == PRICE_MISSING)
    assert missing["value"] is None and missing["value_unknown"] is True
    assert payload["note"] and all(r["value"] is None for r in payload["reasons"] if r["code"] == PRICE_MISSING)

    # A reason once with count summed and value only summed when every amount is known.
    merged = build_quality(
        [
            make_reason(COST_UNKNOWN, value=Decimal("100")),
            make_reason(COST_UNKNOWN, value=Decimal("250")),
        ],
        cap_unknown=True,
    )
    assert len(merged.reasons) == 1
    assert merged.reasons[0].count == 2 and merged.reasons[0].value == Decimal("350")
    merged_unknown = build_quality(
        [make_reason(COST_UNKNOWN, value=Decimal("100")), make_reason(COST_UNKNOWN)],
        cap_unknown=True,
    )
    assert merged_unknown.reasons[0].count == 2
    assert merged_unknown.reasons[0].value is None
def test_partially_known_costs_show_incomplete_with_count_and_known_value(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _import_demat_opening(cfg, conn, [(INFY, "INFY Ltd", "5", "1900")])
    _price(conn, _inst_id(conn, INFY), "1950")
    with _client(cfg, conn) as client:
        _manual(client)  # HDFC, known cost
        _price(conn, _inst_id(conn, HDFC), "120")
        ov = client.get(f"/api/overview?pan_id={_pid(conn)}").json()
        assert ov["net_worth_quality"]["state"] == "exact"
        assert ov["invested_quality"]["state"] == "incomplete"
        cost = next(r for r in ov["invested_quality"]["reasons"] if r["code"] == "cost_unknown")
        assert cost["count"] == 1
        assert cost["value"] == "9750.00"
    conn.close()

# --------------------------------------------------------------------------------------
# Price missing / stale, FMV missing, classification guessed, units mismatch
# --------------------------------------------------------------------------------------
def test_price_stale_uses_one_limit_per_kind_and_includes_weekends(tmp_path: Path) -> None:
    # Existing feed limits: funds 3 calendar days, listed shares/ETFs/SGBs 4 calendar days.
    assert price_is_stale("mutual_fund", date(2026, 12, 7), date(2026, 12, 10)) is False
    assert price_is_stale("mutual_fund", date(2026, 12, 6), date(2026, 12, 10)) is True
    assert price_is_stale("equity", date(2026, 12, 6), date(2026, 12, 10)) is False
    assert price_is_stale("equity", date(2026, 12, 5), date(2026, 12, 10)) is True
    # Friday price on Monday/Tuesday is still fresh; Wednesday is old (weekend included).
    assert price_is_stale("equity", date(2026, 12, 4), date(2026, 12, 8)) is False
    assert price_is_stale("equity", date(2026, 12, 4), date(2026, 12, 9)) is True
    assert price_is_stale("mutual_fund", date(2026, 12, 4), date(2026, 12, 7)) is False
    assert price_is_stale("mutual_fund", date(2026, 12, 4), date(2026, 12, 8)) is True

    cfg, conn = _setup(tmp_path)
    with _client(cfg, conn) as client:
        _manual(client)
        _price(conn, _inst_id(conn, HDFC), "120", on=date(2026, 12, 5), source="nse_bhavcopy")
        h = client.get(f"/api/holdings?pan_id={_pid(conn)}").json()[0]
        assert h["quality"]["state"] == "estimated"
        reason = next(r for r in h["quality"]["reasons"] if r["code"] == "price_stale")
        assert reason["value"] == h["market_value"]
        ov = client.get(f"/api/overview?pan_id={_pid(conn)}").json()
        assert ov["net_worth_quality"]["state"] == "estimated"
        assert any(r["code"] == "price_stale" for r in ov["net_worth_quality"]["reasons"])
    conn.close()

def test_fmv_2018_missing_for_pre_feb_2018_equity_without_a_value(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    missing_isin = "INE680T01A06"
    with _client(cfg, conn) as client:
        _manual(
            client,
            trade_date="2016-05-10",
            isin=missing_isin,
            ticker="TESTCO",
            name="Test Co Ltd",
        )
        inst = _inst_id(conn, missing_isin)
        _price(conn, inst, "150")
        h = client.get(f"/api/holdings?pan_id={_pid(conn)}").json()[0]
        assert h["quality"]["state"] == "incomplete"
        reason = next(r for r in h["quality"]["reasons"] if r["code"] == "fmv_2018_missing")
        assert reason["value"] == h["market_value"]
        lot = client.get(f"/api/lots?pan_id={_pid(conn)}").json()[0]
        assert lot["quality"]["state"] == "incomplete"
        assert any(r["code"] == "fmv_2018_missing" for r in lot["quality"]["reasons"])

        _manual(
            client,
            event_type="SELL",
            trade_date="2026-06-10",
            quantity="5",
            price="160",
            amount="800.00",
            isin=missing_isin,
            ticker="TESTCO",
            name="Test Co Ltd",
        )
        gains = client.get(f"/api/gains?fy={FY}&pan_id={_pid(conn)}").json()
        row = gains["rows"][0]
        assert row["quality"]["state"] == "incomplete"
        assert any(r["code"] == "fmv_2018_missing" for r in row["quality"]["reasons"])
        assert gains["gains_quality"]["state"] == "exact"
        assert gains["tax_quality"]["state"] == "incomplete"
        assert any(r["code"] == "fmv_2018_missing" for r in gains["tax_quality"]["reasons"])

        # Entering the 31-Jan-2018 value clears it.
        with write_tx(conn):
            conn.execute(
                "INSERT INTO nav_2018_01_31 (instrument_id, fmv, source) VALUES (?, '120', 'test')",
                (inst,),
            )
        client.get("/api/meta")  # no cache invalidation needed in this check; ledger cache keyed by data_version
        gains2 = client.get(f"/api/gains?fy={FY}&pan_id={_pid(conn)}").json()
        assert all(
            r["code"] != "fmv_2018_missing" for r in gains2["rows"][0]["quality"]["reasons"]
        )
    conn.close()

def test_classification_guessed_code_is_estimated_and_worst_order_respected(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    with _client(cfg, conn) as client:
        _manual(client)
    ledger = load_ledger(conn)
    inst = ledger.instruments[_inst_id(conn, HDFC)]
    # The PR #117 "guess" source is not on main yet; the code exists and the builder accepts it.
    holding = SimpleNamespace(
        instrument_id=inst.id,
        units=Decimal("10"),
        cost_known=True,
        acquired_known=True,
        cost_unknown_units=Decimal("0"),
        market_value=Decimal("1200"),
        latest_price=Decimal("120"),
        price_date=date(2026, 12, 9),
        price_source="nse_bhavcopy",
        quality_note=None,
        unmatched_sales=(),
        kind="mutual_fund",
        owner_pans=(PAN,),
        scheme_basis="equity_oriented",
    )
    q = holding_quality(ledger, holding, replay=replay_lots(ledger), classification_guessed=True)
    assert q.state == "estimated"
    assert any(r.code == CLASSIFICATION_GUESSED for r in q.reasons)
    payload = quality_payload(q, pan_id=_pid(conn), instrument_id=inst.id)
    assert payload["reasons"][0]["code"] == CLASSIFICATION_GUESSED
    # The field shape PR #117 adds (`scheme_basis_source == "guess"`) is picked up without a
    # separate quality flag on holding, lot, realized row, incomplete row and harvest candidate.
    h_guess = SimpleNamespace(**{**vars(holding), "scheme_basis_source": "guess"})
    q2 = holding_quality(ledger, h_guess, replay=replay_lots(ledger))
    assert any(r.code == CLASSIFICATION_GUESSED for r in q2.reasons)
    lot = SimpleNamespace(
        instrument_id=inst.id,
        remaining_units=Decimal("10"),
        cost_known=True,
        acquired_known=True,
        acq_date=date(2025, 1, 10),
        quality_note=None,
        split_date=None,
        scheme_basis_source="guess",
    )
    assert any(r.code == CLASSIFICATION_GUESSED for r in lot_quality(ledger, lot).reasons)
    row = SimpleNamespace(
        instrument_id=inst.id,
        sale_consideration=Decimal("1000"),
        section="112A",
        acq_date=date(2025, 1, 10),
        rule_note="Not verified: fund class guessed.",
        scheme_basis_source="guess",
    )
    rq = realized_row_quality(ledger, row)
    assert rq.state == "estimated"
    assert [r.code for r in rq.reasons] == [CLASSIFICATION_GUESSED]
    incomplete = SimpleNamespace(
        sale_consideration=Decimal("500"),
        reasons=("unmatched_disposal",),
        scheme_basis_source="guess",
    )
    assert any(r.code == CLASSIFICATION_GUESSED for r in incomplete_row_quality(incomplete).reasons)
    cand = SimpleNamespace(
        instrument_id=inst.id,
        market_value=Decimal("1200"),
        acq_date=date(2025, 1, 10),
        rule_note="Not verified: fund class guessed.",
        scheme_basis_source="guess",
    )
    cq = harvest_candidate_quality(ledger, cand)
    assert [r.code for r in cq.reasons] == [CLASSIFICATION_GUESSED]
    conn.close()
def test_quality_links_never_contain_a_pan() -> None:
    raw = "QQQQQ1111Q"
    q = build_quality(
        [make_reason(COST_UNKNOWN, value=Decimal("100"))],
        pan_id=raw,  # a caller passing a raw PAN by mistake is ignored, not echoed
        instrument_id=42,
    )
    payload = quality_payload(q, pan_id=raw, instrument_id=42)
    text = json.dumps(payload)
    assert raw not in text
    assert "QQQQQ" not in text
    assert payload["link_path"] == "/holdings"
    q2 = build_quality(
        [make_reason(PRICE_MISSING)],
        pan_id="p123456789012",
        instrument_id=42,
    )
    payload2 = quality_payload(q2, pan_id="p123456789012", instrument_id=42)
    assert payload2["link_path"] == "/inbox?tab=jobs"
    assert "p123456789012" not in json.dumps(payload2)