"""EPF interest must keep its taxable/exempt split the right way round (issue #9).

The ledger records each FY's EPF interest split and the income report, the income CSV
and the API tool ``get_income_summary`` must all show it unchanged. The amounts are
deliberately unequal so that a swapped split cannot pass.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.analytics.income import compute_income, export_income_csv
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ledger.engine import load_ledger, replay_lots
from chavanni.core.ledger.models import FyInterestSplit
from chavanni.core.pans import pan_ids
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

FY = "2024-25"
# Made-up PANs.
PAN_SPLIT = "AAAAA1111A"  # 5,000 taxable / 55,000 exempt
PAN_EXEMPT = "BBBBB2222B"  # 15,000 fully exempt

def _add_epf(
    conn: sqlite3.Connection,
    *,
    pan: str,
    label: str,
    contribution: str,
    employee_amount: str,
    interest: str,
) -> None:
    acc_id = int(
        conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES ('fixed_income', 'EPFO', ?, ?, '2026-01-01')",
            (f"EPF-{pan}", pan),
        ).lastrowid
    )
    inst_id = int(
        conn.execute(
            "INSERT INTO instruments (kind, name) VALUES ('epf', ?)", (label,)
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
        "price, amount, fees, source_kind, dedup_key, detail, created_at) "
        "VALUES ('CONTRIBUTION', ?, ?, '2024-05-01', '1', '1', ?, '0', 'manual', ?, ?, '2026-01-01')",
        (
            acc_id,
            inst_id,
            contribution,
            f"c-{pan}",
            json.dumps({"employee_amount": employee_amount}),
        ),
    )
    conn.execute(
        "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
        "price, amount, fees, source_kind, dedup_key, created_at) "
        "VALUES ('INTEREST', ?, ?, '2025-03-31', '1', '1', ?, '0', 'manual', ?, '2026-01-01')",
        (acc_id, inst_id, interest, f"i-{pan}"),
    )

def _init(tmp_path: Path) -> Config:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) "
            "VALUES (?, 'Split Tester', 1, '2026-01-01')",
            (PAN_SPLIT,),
        )
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) "
            "VALUES (?, 'Exempt Tester', 0, '2026-01-01')",
            (PAN_EXEMPT,),
        )
        # Employee 3,00,000 (2,50,000 exempt + 50,000 taxable) + employer 3,00,000 (exempt):
        # taxable corpus 50,000 of 6,00,000 -> 60,000 interest splits 5,000 / 55,000.
        _add_epf(
            conn,
            pan=PAN_SPLIT,
            label="EPF Split",
            contribution="600000",
            employee_amount="300000",
            interest="60000",
        )
        # Employee 2,00,000, under the 2,50,000 threshold -> all 15,000 interest is exempt.
        _add_epf(
            conn,
            pan=PAN_EXEMPT,
            label="EPF Exempt",
            contribution="200000",
            employee_amount="200000",
            interest="15000",
        )
    conn.close()
    return cfg

def _csv_rows(text: str) -> dict[str, dict[str, str]]:
    return {r["PAN"]: r for r in csv.DictReader(io.StringIO(text))}

def test_ledger_records_named_split(tmp_path: Path) -> None:
    cfg = _init(tmp_path)
    conn = connect_rw(cfg.db_path)
    ledger = load_ledger(conn)
    conn.close()

    rep = replay_lots(ledger)
    splits = {st.owner_pan: st.fy_interest[FY] for st in rep.cash_balances.values()}
    assert splits[PAN_SPLIT] == FyInterestSplit(
        taxable=Decimal("5000.00"), exempt=Decimal("55000.00")
    )
    assert splits[PAN_EXEMPT] == FyInterestSplit(taxable=Decimal("0"), exempt=Decimal("15000"))

def test_compute_income_and_csv_keep_unequal_split(tmp_path: Path) -> None:
    cfg = _init(tmp_path)
    conn = connect_rw(cfg.db_path)
    ledger = load_ledger(conn)
    conn.close()

    split = compute_income(ledger, FY, pan=PAN_SPLIT)
    assert split.taxable_interest == Decimal("5000.00")
    assert split.exempt_interest == Decimal("55000.00")
    assert split.events[0].taxable_amount == Decimal("5000.00")
    assert split.events[0].exempt_amount == Decimal("55000.00")
    assert split.events[0].tax_bucket == "epf_split"
    assert split.by_instrument[0].taxable_amount == Decimal("5000.00")
    assert split.by_instrument[0].exempt_amount == Decimal("55000.00")
    mar = next(m for m in split.monthly_series if m.month_key == "2025-03")
    assert mar.taxable_interest == Decimal("5000.00")
    assert mar.exempt_interest == Decimal("55000.00")

    exempt = compute_income(ledger, FY, pan=PAN_EXEMPT)
    assert exempt.taxable_interest == Decimal("0.00")
    assert exempt.exempt_interest == Decimal("15000.00")
    assert exempt.events[0].tax_bucket == "exempt"

    family = compute_income(ledger, FY)
    assert family.taxable_interest == Decimal("5000.00")
    assert family.exempt_interest == Decimal("70000.00")

    rows = _csv_rows(export_income_csv(family))
    assert rows[PAN_SPLIT]["Taxable Amount (INR)"] == "5000.00"
    assert rows[PAN_SPLIT]["Exempt Amount (INR)"] == "55000.00"
    assert rows[PAN_SPLIT]["Tax Classification"] == "epf_split"
    assert rows[PAN_EXEMPT]["Taxable Amount (INR)"] == "0.00"
    assert rows[PAN_EXEMPT]["Exempt Amount (INR)"] == "15000.00"
    assert rows[PAN_EXEMPT]["Tax Classification"] == "exempt"

def test_income_api_and_csv_endpoint_keep_unequal_split(tmp_path: Path) -> None:
    cfg = _init(tmp_path)
    conn = connect_rw(cfg.db_path)
    sess = create_session(conn, scope="full")
    conn.close()

    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)

    ids = {p["pan"]: p["pan_id"] for p in client.get("/api/meta").json()["pans"]}
    r = client.get(f"/api/income?fy={FY}&pan_id={ids[PAN_SPLIT]}")
    assert r.status_code == 200
    body = r.json()
    assert body["taxable_interest"] == "5000.00"
    assert body["exempt_interest"] == "55000.00"
    assert body["events"][0]["taxable_amount"] == "5000.00"
    assert body["events"][0]["exempt_amount"] == "55000.00"

    r = client.get(f"/api/income?fy={FY}&pan_id={ids[PAN_EXEMPT]}")
    assert r.status_code == 200
    assert r.json()["taxable_interest"] == "0.00"
    assert r.json()["exempt_interest"] == "15000.00"

    r = client.get(f"/api/income.csv?fy={FY}")
    assert r.status_code == 200
    rows = _csv_rows(r.text)
    assert rows[PAN_SPLIT]["Taxable Amount (INR)"] == "5000.00"
    assert rows[PAN_SPLIT]["Exempt Amount (INR)"] == "55000.00"
    assert rows[PAN_EXEMPT]["Taxable Amount (INR)"] == "0.00"
    assert rows[PAN_EXEMPT]["Exempt Amount (INR)"] == "15000.00"

def _tool_payload(res: object) -> object:
    sc = getattr(res, "structured_content", None)
    if isinstance(sc, dict) and "result" in sc:
        return sc["result"]
    return sc
def test_income_default_fy_follows_the_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With no `fy`, /api/income uses the current IST FY, not a hard-coded one."""
    cfg = _init(tmp_path)
    conn = connect_rw(cfg.db_path)
    sess = create_session(conn, scope="full")
    conn.close()
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)

    pid = next(p["pan_id"] for p in client.get("/api/meta").json()["pans"] if p["pan"] == PAN_SPLIT)

    # 2027-04-02 10:00 IST is FY 2027-28; the FY 2024-25 EPF data must not appear.
    monkeypatch.setattr(clock, "now_utc", lambda: datetime(2027, 4, 2, 4, 30, tzinfo=UTC))
    r = client.get(f"/api/income?pan_id={pid}")
    assert r.status_code == 200
    assert r.json()["fy"] == "2027-28"
    assert r.json()["taxable_interest"] == "0.00"
    csv = client.get("/api/income.csv")
    assert csv.status_code == 200
    assert "2027-28" in csv.headers["content-disposition"]

    # 31 March 2025 23:00 IST is still FY 2024-25, where the test data lives.
    monkeypatch.setattr(clock, "now_utc", lambda: datetime(2025, 3, 31, 17, 30, tzinfo=UTC))
    r = client.get(f"/api/income?pan_id={pid}")
    assert r.json()["fy"] == FY
    assert r.json()["taxable_interest"] == "5000.00"

PAN = "QQQQQ1111Q"

@pytest.fixture
def env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Config, sqlite3.Connection, TestClient]]:
    monkeypatch.setattr(clock, "now_utc", lambda: datetime(2026, 12, 10, 6, 0, tzinfo=UTC))
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Me', 1, '2026-01-01')",
            (PAN,),
        )
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), create_session(conn, scope="full").session_id)
    with client:
        yield cfg, conn, client
    conn.close()

def _add(
    conn: sqlite3.Connection, kind: str, rows: list[tuple[str, str, str]], price: str | None = None
) -> None:
    """One instrument in its own account, with (event type, date, amount) rows."""
    with write_tx(conn):
        acc = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES (?, 'Made up', ?, ?, '2026-01-01')",
            ("mf_folio" if kind == "mutual_fund" else kind, kind, PAN),
        ).lastrowid
        inst = conn.execute(
            "INSERT INTO instruments (kind, name, metadata) VALUES (?, ?, '{}')", (kind, kind)
        ).lastrowid
        for event_type, on, amount in rows:
            conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
                "quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
                "VALUES (?, ?, ?, ?, '1', ?, ?, '0', 'manual', ?, '{}', '2026-01-01')",
                (event_type, acc, inst, on, amount, amount, f"{kind}:{event_type}:{on}"),
            )
        if price is not None:
            conn.execute(
                "INSERT INTO prices (instrument_id, as_of, source, price) "
                "VALUES (?, '2026-12-09', 'manual', ?)",
                (inst, price),
            )

def _shown(cfg: Config, client: TestClient, pid: str | None, bucket: str) -> tuple[str, str]:
    scope = {"bucket": bucket} | ({"pan_id": pid} if pid else {})
    overview = client.get("/api/overview", params=scope | {"period": "1Y"}).json()
    rows = client.get("/api/holdings", params=scope).json()
    cost = sum(Decimal(h["cost_basis"]) for h in rows)
    gain = sum(Decimal(h["unrealized_gain"]) for h in rows)
    return overview["total_gain_pct"], f"{gain / cost * 100:.1f}"


@pytest.mark.parametrize(
    ("kinds", "everything"),
    [
        (("ppf",), "15.0"),  # 20 + 10 on 100 + 100
        (("epf",), "15.0"),
        (("epf", "ppf"), "13.3"),  # 20 + 10 + 10 on 300
    ],
)
def test_gain_percentage_counts_epf_and_ppf_contributions(
    env: tuple[Config, sqlite3.Connection, TestClient], kinds: tuple[str, ...], everything: str
) -> None:
    cfg, conn, client = env
    _add(conn, "mutual_fund", [("BUY", "2026-01-10", "100")], price="120")
    for kind in kinds:
        _add(conn, kind, [("CONTRIBUTION", "2026-01-10", "100"), ("INTEREST", "2026-03-31", "10")])
    for pid in (pan_ids(conn)[PAN], None):  # the person, and the family
        assert _shown(cfg, client, pid, "all") == (everything,) * 2
        assert _shown(cfg, client, pid, "fixed_gold") == ("10.0",) * 2
