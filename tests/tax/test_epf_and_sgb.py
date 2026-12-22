"""Issues #22 and #63: EPF employee/employer inputs and SGB tranche details.

All PANs, names, accounts and statements here are made up.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.analytics.income import compute_income
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.feeds.nse_bhavcopy import sync_nse_bhavcopy
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.parsers.chavanni_csv import parse_chavanni_csv
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.ledger.engine import load_ledger, replay_lots
from chavanni.core.ledger.models import FyInterestSplit
from chavanni.core.ledger.quality import EPF_EMPLOYEE_AMOUNT_MISSING, EPF_SPLIT_UNKNOWN
from chavanni.core.pans import pan_ids
from chavanni.core.sgb import (
    effective_sgb_details,
    load_sgb_table,
    sgb_accrued_interest,
)
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "QQQQQ1111Q"
PAN2 = "WWWWW1234W"
TODAY = date(2026, 12, 18)
ORIGIN = {"Origin": "https://localhost"}

@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime.combine(TODAY, datetime.min.time(), tzinfo=UTC).replace(hour=6)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)

def _setup(tmp_path: Path) -> tuple[Config, sqlite3.Connection]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Primary', 1, '2026-01-01')",
            (PAN,),
        )
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Spouse', 0, '2026-01-01')",
            (PAN2,),
        )
    return cfg, conn

def _client(cfg: Config, conn: sqlite3.Connection) -> TestClient:
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client

def _pid(conn: sqlite3.Connection, pan: str = PAN) -> str:
    return pan_ids(conn)[pan]

def _epf_account(conn: sqlite3.Connection, pan: str = PAN, ext: str = "EPF-1") -> tuple[int, int]:
    with write_tx(conn):
        acc = int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
                "VALUES ('fixed_income', 'EPFO', ?, ?, '2026-01-01')",
                (ext, pan),
            ).lastrowid
        )
        inst = int(
            conn.execute(
                "INSERT INTO instruments (kind, name) VALUES ('epf', ?)", (f"EPF {ext}",)
            ).lastrowid
        )
    return acc, inst

def _event(
    conn: sqlite3.Connection,
    acc: int,
    inst: int,
    event_type: str,
    on: str,
    amount: str,
    detail: dict | None = None,
    dedup: str | None = None,
) -> int:
    detail = detail or {}
    dedup = dedup or f"{event_type}:{on}:{amount}:{len(detail)}:{id(detail)}"
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
                "quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
                "VALUES (?, ?, ?, ?, '1', '1', ?, '0', 'manual', ?, ?, '2026-01-01')",
                (event_type, acc, inst, on, amount, dedup, json.dumps(detail)),
            ).lastrowid
        )

def _manual(client: TestClient, **overrides: object):
    body: dict[str, object] = {
        "pan": PAN,
        "account_institution": "Manual",
        "account_external_id": "MANUAL-1",
        "kind": "epf",
        "ticker": "EPF1",
        "name": "EPF Account",
        "event_type": "CONTRIBUTION",
        "trade_date": "2024-05-01",
        "quantity": "1",
        "price": "1",
        "amount": "600000",
        "fees": "0",
        "employee_amount": "300000",
        "employer_amount": "300000",
    }
    body.update(overrides)
    return client.post("/api/manual-events", json=body, headers=ORIGIN)

def _tool_payload(res: object) -> object:
    sc = getattr(res, "structured_content", None)
    if isinstance(sc, dict) and "result" in sc:
        return sc["result"]
    return sc

# ---------------------------------------------------------------------------
# EPF inputs, validation, quality and every entry path (#22, #63)
# ---------------------------------------------------------------------------

def test_manual_epf_employee_and_employer_amounts_are_stored_and_used(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    with _client(cfg, conn) as client:
        r = _manual(client)
        assert r.status_code == 200, r.text
        r2 = _manual(
            client,
            event_type="INTEREST",
            trade_date="2025-03-31",
            amount="60000",
            employee_amount=None,
            employer_amount=None,
        )
        assert r2.status_code == 200, r2.text

        events = client.get(f"/api/events?pan_id={_pid(conn)}").json()
        contribution = next(e for e in events if e["event_type"] == "CONTRIBUTION")
        assert contribution["employee_amount"] == "300000.00"
        assert contribution["employer_amount"] == "300000.00"
        # 3L employee + 3L employer: only the employee's 3L counts, so 50k is taxable of 6L.
        inc = client.get(f"/api/income?fy=2024-25&pan_id={_pid(conn)}").json()
        assert inc["taxable_interest"] == "5000.00"
        assert inc["exempt_interest"] == "55000.00"
        assert inc["quality"]["state"] == "exact"
        assert inc["not_verified"] is True
        assert any(n["status"] == "not_verified" and "EPF" in n["note"] for n in inc["rule_notes"])
        assert inc["events"][0]["rule_status"] == "not_verified"

        # Both amounts together must add up to the total.
        before = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        bad = _manual(client, employee_amount="300000", employer_amount="200000")
        assert bad.status_code == 400
        assert "add up" in bad.json()["detail"].lower()
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == before

        # Employee/employer amounts apply only to EPF contributions.
        bad2 = _manual(
            client,
            kind="equity",
            isin="INE009A01021",
            ticker="INFY",
            name="Infosys Ltd",
            event_type="BUY",
            quantity="1",
            price="100",
            amount="100",
            employee_amount="100",
            employer_amount="0",
        )
        assert bad2.status_code == 400
        assert "EPF" in bad2.json()["detail"]
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == before
    conn.close()

def test_epf_missing_employee_amount_is_estimated_with_working_edit_link(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    with _client(cfg, conn) as client:
        r = _manual(
            client,
            amount="600000",
            employee_amount=None,
            employer_amount=None,
        )
        assert r.status_code == 200, r.text
        contribution_id = int(r.json()["event_id"])
        r2 = _manual(
            client,
            event_type="INTEREST",
            trade_date="2025-03-31",
            amount="60000",
            employee_amount=None,
            employer_amount=None,
        )
        assert r2.status_code == 200, r2.text
        # Missing split: whole contribution counts as the employee's (conservative), marked estimated.
        inc = client.get(f"/api/income?fy=2024-25&pan_id={_pid(conn)}").json()
        assert inc["taxable_interest"] == "35000.00"
        assert inc["exempt_interest"] == "25000.00"
        assert inc["quality"]["state"] == "estimated"
        reason = next(
            x for x in inc["quality"]["reasons"] if x["code"] == EPF_EMPLOYEE_AMOUNT_MISSING
        )
        assert reason["link_path"] == (
            f"/holdings?instrument={r.json()['instrument_id']}&edit_event={contribution_id}"
        )
        assert reason["link_label"] == "Edit contribution"
        assert inc["events"][0]["quality"]["state"] == "estimated"
        assert any(
            x["code"] == EPF_EMPLOYEE_AMOUNT_MISSING
            for x in inc["events"][0]["quality"]["reasons"]
        )

        # The event itself carries the same reason and edit link.
        contribution = next(
            e for e in client.get(f"/api/events?pan_id={_pid(conn)}").json() if e["id"] == contribution_id
        )
        assert contribution["quality"]["state"] == "estimated"
        assert any(
            x["code"] == EPF_EMPLOYEE_AMOUNT_MISSING
            for x in contribution["quality"]["reasons"]
        )

        # Editing the contribution with the split clears the estimated state.
        patch = client.patch(
            f"/api/events/{contribution_id}",
            json={"employee_amount": "300000", "employer_amount": "300000"},
            headers=ORIGIN,
        )
        assert patch.status_code == 200, patch.text
        assert patch.json()["employee_amount"] == "300000.00"
        assert patch.json()["employer_amount"] == "300000.00"
        inc2 = client.get(f"/api/income?fy=2024-25&pan_id={_pid(conn)}").json()
        assert inc2["taxable_interest"] == "5000.00"
        assert inc2["exempt_interest"] == "55000.00"
        assert inc2["quality"]["state"] == "exact"

        # A bad edit is refused and leaves the database unchanged.
        before = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        bad = client.patch(
            f"/api/events/{patch.json()['id']}",
            json={"employee_amount": "300000", "employer_amount": "100000"},
            headers=ORIGIN,
        )
        assert bad.status_code == 400
        assert "add up" in bad.json()["detail"].lower()
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == before
        # Clearing the split is allowed and goes back to estimated.
        clear = client.patch(
            f"/api/events/{patch.json()['id']}",
            json={"employee_amount": "", "employer_amount": ""},
            headers=ORIGIN,
        )
        assert clear.status_code == 200, clear.text
        assert clear.json()["employee_amount"] is None
    conn.close()

def test_chavanni_csv_accepts_optional_epf_columns_and_refuses_bad_ones() -> None:
    header = (
        "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees,"
        "employee_amount,employer_amount\n"
    )
    good = (
        header
        + f"EPF-TEST,{PAN},epf,,,EPF Account,CONTRIBUTION,2024-05-01,1,1,600000,0,300000,300000\n"
    ).encode()
    parsed = parse_chavanni_csv(good)
    assert parsed.events[0].detail == {
        "employee_amount": "300000",
        "employer_amount": "300000",
    }

    bad_sum = (
        header
        + f"EPF-TEST,{PAN},epf,,,EPF Account,CONTRIBUTION,2024-05-01,1,1,600000,0,300000,100000\n"
    ).encode()
    with pytest.raises(IngestionError) as exc:
        parse_chavanni_csv(bad_sum)
    assert "line 2" in str(exc.value) and "add up" in str(exc.value).lower()

    non_epf = (
        header
        + f"ZERODHA,{PAN},equity,INE040A01034,HDFCBANK,HDFC Bank Ltd,BUY,2024-05-01,10,1700,17000,0,100,100\n"
    ).encode()
    with pytest.raises(IngestionError) as exc2:
        parse_chavanni_csv(non_epf)
    assert "EPF" in str(exc2.value)

def test_epf_pre_2021_contributions_are_non_taxable(tmp_path: Path) -> None:
    _cfg, conn = _setup(tmp_path)
    acc, inst = _epf_account(conn)
    _event(
        conn, acc, inst, "CONTRIBUTION", "2019-05-01", "300000",
        {"employee_amount": "300000", "employer_amount": "0"}, "pre1",
    )
    _event(conn, acc, inst, "INTEREST", "2020-03-31", "20000", {}, "pre2")
    _event(conn, acc, inst, "INTEREST", "2022-03-31", "10000", {}, "pre3")
    ledger = load_ledger(conn, as_of=date(2026, 6, 30))
    rep = replay_lots(ledger)
    state = rep.cash_balances[(acc, inst)]
    assert state.taxable_interest == Decimal("0")
    inc = compute_income(ledger, "2019-20", pan=PAN)
    assert inc.taxable_interest == Decimal("0.00")
    assert inc.exempt_interest == Decimal("20000.00")
    inc2 = compute_income(ledger, "2021-22", pan=PAN)
    assert inc2.taxable_interest == Decimal("0.00")
    assert inc2.exempt_interest == Decimal("10000.00")
    conn.close()

def test_epf_five_lakh_limit_needs_every_contribution_to_say_zero_employer(tmp_path: Path) -> None:
    _cfg, conn = _setup(tmp_path)
    # Employee 4L + employer 0, every contribution recorded with both amounts -> ₹5L limit.
    acc, inst = _epf_account(conn, ext="EPF-5L")
    _event(
        conn, acc, inst, "CONTRIBUTION", "2024-05-01", "400000",
        {"employee_amount": "400000", "employer_amount": "0"}, "a1",
    )
    _event(conn, acc, inst, "INTEREST", "2025-03-31", "40000", {}, "a2")
    ledger = load_ledger(conn, as_of=date(2026, 6, 30))
    inc = compute_income(ledger, "2024-25", pan=PAN)
    assert (inc.taxable_interest, inc.exempt_interest) == (Decimal("0.00"), Decimal("40000.00"))

    # Any employer contribution in the fund year makes the whole year use ₹2.5L.
    acc2, inst2 = _epf_account(conn, pan=PAN2, ext="EPF-WITH-EMPLOYER")
    _event(
        conn, acc2, inst2, "CONTRIBUTION", "2024-05-01", "500000",
        {"employee_amount": "400000", "employer_amount": "100000"}, "b1",
    )
    _event(conn, acc2, inst2, "INTEREST", "2025-03-31", "40000", {}, "b2")
    ledger2 = load_ledger(conn, as_of=date(2026, 6, 30))
    inc2 = compute_income(ledger2, "2024-25", pan=PAN2)
    # 150k excess of 500k corpus; 40k * 150/500 = 12k taxable.
    assert (inc2.taxable_interest, inc2.exempt_interest) == (Decimal("12000.00"), Decimal("28000.00"))

    # Missing employee/employer details in one contribution keeps the ₹2.5L limit for the year.
    acc3, inst3 = _epf_account(conn, ext="EPF-MISSING-DETAIL")
    _event(
        conn, acc3, inst3, "CONTRIBUTION", "2024-05-01", "400000",
        {"employee_amount": "400000", "employer_amount": "0"}, "c1",
    )
    _event(conn, acc3, inst3, "CONTRIBUTION", "2024-06-01", "10000", {}, "c2")
    _event(conn, acc3, inst3, "INTEREST", "2025-03-31", "40000", {}, "c3")
    ledger3 = load_ledger(conn, as_of=date(2026, 6, 30))
    state3 = replay_lots(ledger3).cash_balances[(acc3, inst3)]
    assert state3.taxable_interest > Decimal("0")
    conn.close()

def test_employer_later_in_year_changes_earlier_interest_but_past_report_is_point_in_time(
    tmp_path: Path,
) -> None:
    cfg, conn = _setup(tmp_path)
    acc, inst = _epf_account(conn, ext="EPF-LATER")
    _event(
        conn, acc, inst, "CONTRIBUTION", "2024-05-01", "400000",
        {"employee_amount": "400000", "employer_amount": "0"}, "d1",
    )
    _event(conn, acc, inst, "INTEREST", "2024-09-30", "40000", {}, "d2")
    _event(
        conn, acc, inst, "CONTRIBUTION", "2024-11-01", "100000",
        {"employee_amount": "50000", "employer_amount": "50000"}, "d3",
    )
    _event(conn, acc, inst, "INTEREST", "2025-03-31", "54000", {}, "d4")

    # As of 1 Oct 2024 the later employer contribution is not recorded yet: ₹5L year, all exempt.
    past = load_ledger(conn, as_of=date(2024, 10, 1))
    past_api = compute_income(past, "2024-25", pan=PAN)
    assert past_api.taxable_interest == Decimal("0.00")
    assert past_api.exempt_interest == Decimal("40000.00")

    # Full year: the November employer contribution changes the whole year's limit to ₹2.5L.
    full = load_ledger(conn, as_of=date(2026, 6, 30))
    rep = replay_lots(full)
    state = rep.cash_balances[(acc, inst)]
    # Sep interest: 40k * 150k/400k = 15k taxable, 25k exempt.
    sep = next(e for e in full.events if e.id and e.trade_date == date(2024, 9, 30))
    sep_split = state.epf_interest_splits[sep.id]
    assert sep_split == FyInterestSplit(taxable=Decimal("15000.00"), exempt=Decimal("25000.00"))
    inc = compute_income(full, "2024-25", pan=PAN)
    assert inc.taxable_interest == state.fy_interest["2024-25"].taxable
    assert inc.exempt_interest == state.fy_interest["2024-25"].exempt
    sep_row = next(e for e in inc.events if e.event_id == sep.id)
    assert (sep_row.taxable_amount, sep_row.exempt_amount) == (Decimal("15000.00"), Decimal("25000.00"))
    conn.close()

def test_withdrawal_reduces_non_taxable_account_first(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    acc, inst = _epf_account(conn, ext="EPF-WD")
    _event(
        conn, acc, inst, "CONTRIBUTION", "2024-05-01", "600000",
        {"employee_amount": "300000", "employer_amount": "300000"}, "w1",
    )
    # Corpus is 50k taxable, 550k non-taxable. Withdraw 100k: all from non-taxable.
    _event(conn, acc, inst, "WITHDRAWAL", "2024-08-01", "100000", {}, "w2")
    _event(conn, acc, inst, "INTEREST", "2025-03-31", "50000", {}, "w3")
    ledger = load_ledger(conn, as_of=date(2026, 6, 30))
    state = replay_lots(ledger).cash_balances[(acc, inst)]
    # Taxable corpus stays 50k of 500k total -> 5,000 taxable.
    assert state.fy_interest["2024-25"] == FyInterestSplit(
        taxable=Decimal("5000.00"), exempt=Decimal("45000.00")
    )
    inc = compute_income(ledger, "2024-25", pan=PAN)
    assert inc.taxable_interest == Decimal("5000.00")
    assert inc.exempt_interest == Decimal("45000.00")
    conn.close()
def test_epf_without_year_split_shows_unknown_not_lifetime_ratio(tmp_path: Path) -> None:
    _cfg, conn = _setup(tmp_path)
    acc, inst = _epf_account(conn, ext="EPF-NO-SPLIT")
    # Interest with no contribution/balance on record: the split cannot be known, and must not
    # be guessed from a lifetime ratio or treated as fully exempt.
    _event(conn, acc, inst, "INTEREST", "2025-03-31", "10000", {}, "u2")
    ledger = load_ledger(conn, as_of=date(2026, 6, 30))
    inc = compute_income(ledger, "2024-25", pan=PAN)
    assert (inc.taxable_interest, inc.exempt_interest) == (None, None)
    assert inc.unknown_interest == Decimal("10000.00")
    assert inc.events[0].taxable_amount is None
    assert inc.events[0].exempt_amount is None
    assert inc.events[0].tax_bucket == "unknown"
    assert inc.quality.state == "incomplete"
    assert any(r.code == EPF_SPLIT_UNKNOWN for r in inc.quality.reasons)
    assert inc.events[0].quality.state == "unknown"
    conn.close()

def test_manual_epf_without_ticker_reuses_the_same_fund_by_name(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    with _client(cfg, conn) as client:
        body = {
            "pan": PAN,
            "account_institution": "Manual",
            "account_external_id": "MANUAL-1",
            "kind": "epf",
            "ticker": "",
            "isin": "",
            "name": "My EPF",
            "event_type": "CONTRIBUTION",
            "trade_date": "2024-05-01",
            "quantity": "1",
            "price": "1",
            "amount": "600000",
            "fees": "0",
            "employee_amount": "300000",
            "employer_amount": "300000",
        }
        r1 = client.post("/api/manual-events", json=body, headers=ORIGIN)
        assert r1.status_code == 200, r1.text
        body2 = {**body, "event_type": "INTEREST", "trade_date": "2025-03-31", "amount": "60000"}
        body2.pop("employee_amount")
        body2.pop("employer_amount")
        r2 = client.post("/api/manual-events", json=body2, headers=ORIGIN)
        assert r2.status_code == 200, r2.text
        assert r1.json()["instrument_id"] == r2.json()["instrument_id"]
        inc = client.get(f"/api/income?fy=2024-25&pan_id={_pid(conn)}").json()
        assert inc["taxable_interest"] == "5000.00"
        assert inc["exempt_interest"] == "55000.00"
    conn.close()

# ---------------------------------------------------------------------------
# SGB offline tranche table, clean price and user details (#22)
# ---------------------------------------------------------------------------

def test_sgb_table_has_all_tranches_and_details_come_from_it() -> None:
    from importlib import resources

    data_dir = resources.files("chavanni").joinpath("data")
    assert data_dir.joinpath("sgb_tranches.csv").is_file()
    assert not resources.files("chavanni.core").joinpath("sgb_tranches.csv").is_file()
    table = load_sgb_table()
    assert len(table) == 67
    first = effective_sgb_details("IN0020150085")
    assert first.from_builtin_table and first.complete
    assert first.issue_date == date(2015, 11, 30)
    assert first.maturity_date == date(2023, 11, 30)
    assert first.face_value == Decimal("2684")
    assert first.coupon_pct == Decimal("2.75")
    # The table wins over stale user metadata for a known ISIN.
    known = effective_sgb_details(
        "IN0020200195",
        {"issue_date": "1999-01-01", "face_value": "1", "coupon_pct": "9"},
    )
    assert known.from_builtin_table
    assert known.issue_date == date(2020, 9, 8)
    assert known.maturity_date == date(2028, 9, 8)
    assert known.face_value == Decimal("5117")
    assert known.coupon_pct == Decimal("2.50")
    # Unknown ISIN: the user's entered details are used.
    unknown = effective_sgb_details(
        "IN0020999994",
        {
            "issue_date": "2024-01-01",
            "maturity_date": "2032-01-01",
            "face_value": "1234.50",
            "coupon_pct": "5.50",
        },
    )
    assert not unknown.from_builtin_table
    assert unknown.face_value == Decimal("1234.50")
    assert unknown.coupon_pct == Decimal("5.50")

def test_sgb_accrued_interest_hand_worked_and_clean_bhavcopy_price(tmp_path: Path) -> None:
    details = effective_sgb_details(
        "IN0020999994",
        {"issue_date": "2024-01-01", "maturity_date": "2032-01-01", "face_value": "1000", "coupon_pct": "10"},
    )
    # 1 Jan -> 14 Mar 2024 = 31 + 29 + 13 = 73 days. 1000 * 10% * 73/365 = 20.00.
    assert sgb_accrued_interest(details, date(2024, 3, 14)) == Decimal("20.00")
    assert sgb_accrued_interest(details, date(2024, 1, 1)) == Decimal("0")
    assert sgb_accrued_interest(details, date(2024, 7, 1)) == Decimal("0")

    _cfg, conn = _setup(tmp_path)
    with write_tx(conn):
        acc = int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
                "VALUES ('demat', 'Broker', 'D1', ?, '2026-01-01')",
                (PAN,),
            ).lastrowid
        )
        unknown_id = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, ticker, name, metadata) VALUES "
                "('sgb', 'IN0020999994', 'SGBUNK', 'Unknown SGB', ?)",
                (json.dumps({"issue_date": "2024-01-01", "maturity_date": "2032-01-01", "face_value": "1000", "coupon_pct": "10"}),),
            ).lastrowid
        )
        known_id = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, ticker, name) VALUES "
                "('sgb', 'IN0020150085', 'SGBNOV23', '2015-I')"
            ).lastrowid
        )
        for inst in (unknown_id, known_id):
            conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
                "price, amount, fees, source_kind, dedup_key, created_at) "
                "VALUES ('BUY', ?, ?, '2024-02-01', '10', '1000', '10000', '0', 'manual', ?, '2026-01-01')",
                (acc, inst, f"sgb-{inst}"),
            )
    import io
    import zipfile

    csv_body = (
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,ClsPric,PrvsClsgPric\n"
        "2024-03-14,2024-03-14,CM,NSE,STK,1,IN0020999994,SGBUNK,GB,1020.00,1019.00\n"
        # 13 Jun 2016: last coupon 30 May 2016 = 14 days. 2684 * 2.75% * 14/365 = 2.83.
        "2016-06-13,2016-06-13,CM,NSE,STK,2,IN0020150085,SGBNOV23,GB,3000.00,2999.00\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("bhav.csv", csv_body)
    # The known row's trade date predates the first file's date; inject each date separately.
    for _d, row in (
        ("2024-03-14", "2024-03-14,2024-03-14,CM,NSE,STK,1,IN0020999994,SGBUNK,GB,1020.00,1019.00\n"),
        ("2016-06-13", "2016-06-13,2016-06-13,CM,NSE,STK,2,IN0020150085,SGBNOV23,GB,3000.00,2999.00\n"),
    ):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as zf:
            zf.writestr(
                "bhav.csv",
                "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,ClsPric,PrvsClsgPric\n" + row,
            )
        sync_nse_bhavcopy(conn, zip_bytes=b.getvalue())
    # Stored prices stay exactly as published; cleaning happens when loaded for use.
    unknown_price = Decimal(
        conn.execute("SELECT price FROM prices WHERE instrument_id = ? AND as_of = '2024-03-14'", (unknown_id,)).fetchone()[0]
    )
    known_price = Decimal(
        conn.execute("SELECT price FROM prices WHERE instrument_id = ? AND as_of = '2016-06-13'", (known_id,)).fetchone()[0]
    )
    assert unknown_price == Decimal("1020.00")
    assert known_price == Decimal("3000.00")
    ledger = load_ledger(conn, as_of=date(2026, 6, 30))
    loaded_unknown = ledger.prices_by_inst[unknown_id][0]
    loaded_known = ledger.prices_by_inst[known_id][0]
    assert loaded_unknown.price == Decimal("1000.00")
    assert loaded_unknown.prev_close == Decimal("999.27")
    assert loaded_known.price == Decimal("2997.17")
    # 10 Jun 2016 (previous weekday): 2684 * 2.75% * 11/365 = 2.22 -> 2999 - 2.22 = 2996.78.
    assert loaded_known.prev_close == Decimal("2996.78")
    conn.close()

def test_sgb_from_chavanni_csv_import_gets_issue_date_and_clean_price(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    raw = (
        "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
        f"DEMAT-1,{PAN},sgb,IN0020200195,SGBSEP28VI,Sovereign Gold Bond 2.50% Sep 2028,"
        "SGB_ISSUE,2020-09-08,180,5117.00,921060.00,0\n"
    ).encode()
    prev = preview_import(conn, raw, "sgb.csv")
    commit_import(conn, cfg, prev, raw)
    with _client(cfg, conn) as client:
        hs = client.get(f"/api/holdings?pan_id={_pid(conn)}").json()
        assert len(hs) == 1
        assert hs[0]["sgb_details"]["issue_date"] == "2020-09-08"
        assert hs[0]["sgb_details"]["maturity_date"] == "2028-09-08"
        assert hs[0]["sgb_details"]["face_value"] == "5117.00"
        assert hs[0]["sgb_details"]["coupon_pct"] == "2.50"
        # Issue price is not used as the purchase cost.
        assert Decimal(hs[0]["cost_basis"]) == Decimal("921060.00")
    conn.close()

def test_sgb_from_import_gets_issue_details_and_unknown_isin_can_be_entered(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    with _client(cfg, conn) as client:
        # Normal manual entry of the same kind used by imports; the ISIN is enough.
        r = _manual(
            client,
            kind="sgb",
            ticker="SGBSEP28VI",
            isin="IN0020200195",
            name="Sovereign Gold Bond 2.50% Sep 2028",
            event_type="SGB_ISSUE",
            trade_date="2020-09-08",
            quantity="10",
            price="6000",
            amount="60000",
            employee_amount=None,
            employer_amount=None,
        )
        assert r.status_code == 200, r.text
        inst_id = int(r.json()["instrument_id"])
        holding = client.get(f"/api/holdings?pan_id={_pid(conn)}").json()[0]
        details = holding["sgb_details"]
        assert details["issue_date"] == "2020-09-08"
        assert details["maturity_date"] == "2028-09-08"
        assert details["face_value"] == "5117.00"
        assert details["coupon_pct"] == "2.50"
        assert details["from_builtin_table"] is True
        assert details["can_edit"] is False
        # The nominal issue price is not the purchase cost: the event's 60,000 is.
        assert holding["cost_basis"] == "60000.00"

        # A known ISIN cannot be overridden.
        bad = client.patch(
            f"/api/instruments/{inst_id}/sgb-details",
            json={"issue_date": "2021-01-01"},
            headers=ORIGIN,
        )
        assert bad.status_code == 400
        assert "built-in" in bad.json()["detail"]

        # Unknown ISIN: the user can enter the details.
        r2 = _manual(
            client,
            kind="sgb",
            ticker="SGBUNK",
            isin="IN0020999994",
            name="Unknown Gold Bond",
            event_type="BUY",
            trade_date="2024-02-01",
            quantity="5",
            price="1000",
            amount="5000",
            employee_amount=None,
            employer_amount=None,
        )
        assert r2.status_code == 200, r2.text
        unk_id = int(r2.json()["instrument_id"])
        patch = client.patch(
            f"/api/instruments/{unk_id}/sgb-details",
            json={
                "issue_date": "2024-01-01",
                "maturity_date": "2032-01-01",
                "face_value": "1234.50",
                "coupon_pct": "5.50",
            },
            headers=ORIGIN,
        )
        assert patch.status_code == 200, patch.text
        pd = patch.json()
        assert pd["issue_date"] == "2024-01-01"
        assert pd["maturity_date"] == "2032-01-01"
        assert pd["face_value"] == "1234.50"
        assert pd["coupon_pct"] == "5.50"
        assert pd["from_builtin_table"] is False and pd["can_edit"] is True
        # Invalid dates and values are refused without changing the stored details.
        bad2 = client.patch(
            f"/api/instruments/{unk_id}/sgb-details",
            json={"issue_date": "2033-01-01"},
            headers=ORIGIN,
        )
        assert bad2.status_code == 400
        still = next(
            h for h in client.get(f"/api/holdings?pan_id={_pid(conn)}").json() if h["instrument_id"] == unk_id
        )
        assert still["sgb_details"]["issue_date"] == "2024-01-01"
    conn.close()

def test_a_dividend_recorded_on_an_epf_account_does_not_break_the_reports(tmp_path: Path) -> None:
    """Editing an EPF interest row into a dividend made Overview answer with an error."""
    cfg, conn = _setup(tmp_path)
    acc, inst = _epf_account(conn)
    _event(conn, acc, inst, "DIVIDEND", "2026-05-31", "1000", {}, "div")
    report = compute_income(load_ledger(conn), "2026-27", pan=PAN)
    assert [e.amount for e in report.events] == [Decimal("1000")]
    with _client(cfg, conn) as client:
        assert client.get("/api/overview").status_code == 200
