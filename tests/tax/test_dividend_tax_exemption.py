"""Pre-April-2020 dividends and IDCW are exempt, with s.115BBDA labelled not verified (issue #64)."""

from __future__ import annotations

import asyncio
import csv
import io
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from casparser.enums import CASFileType, FileType, TransactionType
from casparser.types import (
    CASData,
    Folio,
    InvestorInfo,
    Scheme,
    SchemeValuation,
    StatementPeriod,
    TransactionData,
)
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.analytics.income import compute_income
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.ledger.engine import load_ledger
from chavanni.core.ledger.mutations import delete_events
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN_A = "ABCDE1234F"
PAN_B = "FGHIJ5678K"
ORIGIN = {"Origin": "https://localhost"}

def _db(tmp_path: Path) -> tuple[Config, sqlite3.Connection]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg, connect_rw(cfg.db_path)

def _pan(conn: sqlite3.Connection, pan: str, label: str = "Test Person") -> None:
    conn.execute(
        "INSERT OR IGNORE INTO pans (pan, label, is_primary, created_at) VALUES (?, ?, ?, '2026-01-01')",
        (pan, label, 1 if pan == PAN_A else 0),
    )

def _account(conn: sqlite3.Connection, pan: str, ext: str = "ACC-1", kind: str = "demat") -> int:
    _pan(conn, pan)
    return int(
        conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES (?, 'TestBroker', ?, ?, '2026-01-01')",
            (kind, ext, pan),
        ).lastrowid
    )

def _instrument(
    conn: sqlite3.Connection,
    kind: str,
    name: str,
    *,
    isin: str | None = None,
    currency: str = "INR",
) -> int:
    return int(
        conn.execute(
            "INSERT INTO instruments (kind, isin, name, currency) VALUES (?, ?, ?, ?)",
            (kind, isin, name, currency),
        ).lastrowid
    )

_ev_seq = 0

def _event(
    conn: sqlite3.Connection,
    acc: int,
    inst: int,
    event_type: str,
    day: str,
    amount: str,
    *,
    source_kind: str = "manual",
) -> int:
    global _ev_seq
    _ev_seq += 1
    return int(
        conn.execute(
            """
            INSERT INTO ledger_events (
                event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees,
                source_kind, dedup_key, occurrence_index, detail, created_at
            ) VALUES (?, ?, ?, ?, '1', '1', ?, '0', ?, ?, 0, '{}', '2026-01-01')
            """,
            (event_type, acc, inst, day, amount, source_kind, f"div-{_ev_seq}"),
        ).lastrowid
    )

def _csv_rows(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text)))

def _tool_payload(res: object) -> object:
    sc = getattr(res, "structured_content", None)
    if isinstance(sc, dict) and "result" in sc:
        return sc["result"]
    return sc

def test_pre_april_2020_dividend_and_idcw_are_exempt_with_rules(tmp_path: Path) -> None:
    _cfg, conn = _db(tmp_path)
    with write_tx(conn):
        acc = _account(conn, PAN_A)
        stock = _instrument(conn, "equity", "Test Ltd", isin="INE111A01017")
        fund = _instrument(conn, "mutual_fund", "Test Equity Fund", isin="INF111A01012")
        _event(conn, acc, stock, "DIVIDEND", "2019-08-10", "5000.00")
        _event(conn, acc, fund, "DIVIDEND", "2019-09-15", "1250.50")
        _event(conn, acc, fund, "DIVIDEND_REINVEST", "2019-10-15", "750.25")
    conn.close()

    conn = connect_rw(_cfg.db_path)
    ledger = load_ledger(conn, as_of=date(2020, 3, 31))
    conn.close()
    inc = compute_income(ledger, "2019-20", pan=PAN_A)
    assert inc.taxable_dividend == Decimal("0.00")
    assert inc.exempt_dividend == Decimal("7000.75")
    assert inc.exempt_interest == Decimal("0.00")
    assert inc.total_income == Decimal("7000.75")
    assert inc.not_verified is False
    assert inc.dividend_115bbda_taxable == Decimal("0.00")
    assert [n.section for n in inc.rule_notes] == ["10(34)", "10(35)"]
    assert all(n.status == "verified" for n in inc.rule_notes)

    by_date = {e.trade_date.isoformat(): e for e in inc.events}
    div = by_date["2019-08-10"]
    assert div.taxable_amount == Decimal("0.00")
    assert div.exempt_amount == Decimal("5000.00")
    assert div.rule_section == "10(34)"
    assert div.rule_status == "verified"
    assert div.tax_bucket == "exempt_s10_34"
    idcw = by_date["2019-09-15"]
    assert idcw.taxable_amount == Decimal("0.00")
    assert idcw.exempt_amount == Decimal("1250.50")
    assert idcw.rule_section == "10(35)"
    assert idcw.rule_status == "verified"
    assert idcw.tax_bucket == "exempt_s10_35"

    aug = next(m for m in inc.monthly_series if m.month_key == "2019-08")
    assert aug.taxable_dividend == Decimal("0.00")
    assert aug.exempt_dividend == Decimal("5000.00")
    assert aug.total == Decimal("5000.00")
    inst_row = next(r for r in inc.by_instrument if r.instrument_id == stock)
    assert inst_row.total_amount == Decimal("5000.00")
    assert inst_row.taxable_amount == Decimal("0.00")
    assert inst_row.exempt_amount == Decimal("5000.00")

    # Same trade on 1 April 2020 belongs to FY 2020-21 and is taxable.
    conn = connect_rw(_cfg.db_path)
    with write_tx(conn):
        _event(conn, acc, stock, "DIVIDEND", "2020-04-01", "5000.00")
    conn.close()
    conn = connect_rw(_cfg.db_path)
    ledger = load_ledger(conn, as_of=date(2021, 3, 31))
    conn.close()
    post = compute_income(ledger, "2020-21", pan=PAN_A)
    assert post.taxable_dividend == Decimal("5000.00")
    assert post.exempt_dividend == Decimal("0.00")
    assert post.total_income == Decimal("5000.00")
    assert post.not_verified is False
    assert post.events[0].taxable_amount == Decimal("5000.00")
    assert post.events[0].exempt_amount == Decimal("0.00")

    # 31 March 2020 is still in FY 2019-20, where it is exempt.
    conn = connect_rw(_cfg.db_path)
    with write_tx(conn):
        _event(conn, acc, stock, "DIVIDEND", "2020-03-31", "432.10")
    conn.close()
    conn = connect_rw(_cfg.db_path)
    ledger = load_ledger(conn, as_of=date(2020, 3, 31))
    conn.close()
    march = compute_income(ledger, "2019-20", pan=PAN_A)
    assert march.exempt_dividend == Decimal("7432.85")
    assert march.taxable_dividend == Decimal("0.00")

def test_115bbda_threshold_is_per_pan_exact_and_one_paisa_over(tmp_path: Path) -> None:
    _cfg, conn = _db(tmp_path)
    with write_tx(conn):
        acc_a = _account(conn, PAN_A, "ACC-A")
        acc_b = _account(conn, PAN_B, "ACC-B")
        stock = _instrument(conn, "equity", "Company Ltd", isin="INE111A01017")
        fund = _instrument(conn, "mutual_fund", "Debt Free Fund", isin="INF111A01012")
        # Exactly 10 lakh: fully exempt, not flagged.
        _event(conn, acc_a, stock, "DIVIDEND", "2019-05-01", "1000000.00")
        _event(conn, acc_b, stock, "DIVIDEND", "2019-05-01", "5000.00")
    conn.close()

    conn = connect_rw(_cfg.db_path)
    ledger = load_ledger(conn, as_of=date(2020, 3, 31))
    conn.close()
    exact = compute_income(ledger, "2019-20", pan=PAN_A)
    assert exact.taxable_dividend == Decimal("0.00")
    assert exact.exempt_dividend == Decimal("1000000.00")
    assert exact.not_verified is False
    assert exact.dividend_115bbda_taxable == Decimal("0.00")

    # One paisa more: only the excess is taxable and the rule is not verified.
    conn = connect_rw(_cfg.db_path)
    with write_tx(conn):
        _event(conn, acc_a, stock, "DIVIDEND", "2019-06-01", "0.01")
    conn.close()
    conn = connect_rw(_cfg.db_path)
    ledger = load_ledger(conn, as_of=date(2020, 3, 31))
    conn.close()
    over = compute_income(ledger, "2019-20", pan=PAN_A)
    assert over.taxable_dividend == Decimal("0.01")
    assert over.exempt_dividend == Decimal("1000000.00")
    assert over.total_income == Decimal("1000000.01")
    assert over.not_verified is True
    assert over.dividend_115bbda_taxable == Decimal("0.01")
    assert {n.section for n in over.rule_notes} == {"10(34)", "115BBDA"}
    bbda = next(n for n in over.rule_notes if n.section == "115BBDA")
    assert bbda.status == "not_verified"
    assert "10" in bbda.note and "not verified" in bbda.note.lower()
    excess = next(e for e in over.events if e.amount == Decimal("0.01"))
    assert excess.taxable_amount == Decimal("0.01")
    assert excess.exempt_amount == Decimal("0.00")
    assert excess.tax_bucket == "not_verified_115bbda"
    assert excess.rule_section == "115BBDA"
    assert excess.rule_status == "not_verified"

    # Two PANs in the household each get their own ₹10 lakh threshold.
    other = compute_income(ledger, "2019-20", pan=PAN_B)
    assert other.taxable_dividend == Decimal("0.00")
    assert other.exempt_dividend == Decimal("5000.00")
    assert other.not_verified is False
    family = compute_income(ledger, "2019-20")
    assert family.taxable_dividend == Decimal("0.01")
    assert family.exempt_dividend == Decimal("1005000.00")
    assert family.total_income == Decimal("1005000.01")
    assert family.not_verified is True

    # Mutual fund IDCW above ₹10 lakh is still exempt under s.10(35), with no threshold.
    conn = connect_rw(_cfg.db_path)
    with write_tx(conn):
        _event(conn, acc_b, fund, "DIVIDEND", "2019-07-01", "1500000.00")
    conn.close()
    conn = connect_rw(_cfg.db_path)
    ledger = load_ledger(conn, as_of=date(2020, 3, 31))
    conn.close()
    idcw = compute_income(ledger, "2019-20", pan=PAN_B)
    assert idcw.taxable_dividend == Decimal("0.00")
    assert idcw.exempt_dividend == Decimal("1505000.00")
    assert idcw.not_verified is False

def test_threshold_split_is_exact_across_events_and_bucket_filter(tmp_path: Path) -> None:
    _cfg, conn = _db(tmp_path)
    with write_tx(conn):
        acc = _account(conn, PAN_A)
        stock = _instrument(conn, "equity", "Company Ltd", isin="INE111A01017")
        fund = _instrument(conn, "mutual_fund", "Equity Fund", isin="INF111A01012")
        # Chronological allocation: first event uses 6 lakh, second uses the remaining 4 lakh
        # and the 0.01 excess is taxable. Insert out of order to check sorting.
        _event(conn, acc, stock, "DIVIDEND", "2019-06-01", "400000.01")
        _event(conn, acc, stock, "DIVIDEND", "2019-05-01", "600000.00")
        _event(conn, acc, fund, "DIVIDEND", "2019-07-01", "500.00")
    conn.close()
    conn = connect_rw(_cfg.db_path)
    ledger = load_ledger(conn, as_of=date(2020, 3, 31))
    conn.close()
    inc = compute_income(ledger, "2019-20", pan=PAN_A)
    assert inc.taxable_dividend == Decimal("0.01")
    assert inc.exempt_dividend == Decimal("1000500.00")
    assert inc.total_income == Decimal("1000500.01")
    by_date = {e.trade_date.isoformat(): e for e in inc.events}
    assert by_date["2019-05-01"].taxable_amount == Decimal("0.00")
    assert by_date["2019-05-01"].exempt_amount == Decimal("600000.00")
    assert by_date["2019-06-01"].taxable_amount == Decimal("0.01")
    assert by_date["2019-06-01"].exempt_amount == Decimal("400000.00")
    assert (
        by_date["2019-06-01"].taxable_amount + by_date["2019-06-01"].exempt_amount
        == by_date["2019-06-01"].amount
    )
    assert sum((m.exempt_dividend for m in inc.monthly_series), Decimal("0")) == Decimal("1000500.00")
    assert sum((m.taxable_dividend for m in inc.monthly_series), Decimal("0")) == Decimal("0.01")
    assert sum((m.total for m in inc.monthly_series), Decimal("0")) == inc.total_income
    for row in inc.by_instrument:
        assert row.taxable_amount + row.exempt_amount == row.total_amount
    assert sum((row.total_amount for row in inc.by_instrument), Decimal("0")) == inc.total_income

    # The bucket filter only limits listed rows; the PAN's threshold still covers all assets.
    only_funds = compute_income(ledger, "2019-20", pan=PAN_A, bucket="mutual_funds")
    assert only_funds.exempt_dividend == Decimal("500.00")
    assert only_funds.taxable_dividend == Decimal("0.00")
    assert len(only_funds.events) == 1
    only_stocks = compute_income(ledger, "2019-20", pan=PAN_A, bucket="stocks")
    assert only_stocks.taxable_dividend == Decimal("0.01")
    assert only_stocks.exempt_dividend == Decimal("1000000.00")

    # as_of before a later dividend excludes it.
    conn = connect_rw(_cfg.db_path)
    early = load_ledger(conn, as_of=date(2019, 5, 31))
    conn.close()
    before = compute_income(early, "2019-20", pan=PAN_A)
    assert before.exempt_dividend == Decimal("600000.00")
    assert before.taxable_dividend == Decimal("0.00")
    assert before.not_verified is False
def test_manual_edit_chavanni_csv_and_cas_import_all_feed_the_same_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clock, "now_utc", lambda: datetime(2026, 12, 1, 6, 0, tzinfo=UTC))
    cfg, conn = _db(tmp_path)
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)

    # 1. Manual add: pre-April 2020 dividend.
    r = client.post(
        "/api/manual-events",
        json={
            "pan": PAN_A,
            "account_institution": "Manual",
            "account_external_id": "MAN-A",
            "kind": "equity",
            "isin": "INE111A01017",
            "ticker": "TESTCO",
            "name": "Test Company Ltd",
            "event_type": "DIVIDEND",
            "trade_date": "2019-08-10",
            "quantity": "1",
            "price": "1",
            "amount": "5000.00",
        },
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    eid = r.json()["event_id"]

    conn = connect_rw(cfg.db_path)
    ledger = load_ledger(conn, as_of=date(2020, 3, 31))
    assert compute_income(ledger, "2019-20", pan=PAN_A).exempt_dividend == Decimal("5000.00")

    # 2. Edit: move it to 1 April 2020 and change the amount; both old and new are append-only
    # ledger events, and it now belongs to FY 2020-21 as taxable.
    r = client.patch(
        f"/api/events/{eid}",
        json={"trade_date": "2020-04-01", "amount": "6000.00"},
        headers=ORIGIN,
    )
    assert r.status_code == 200, r.text
    conn = connect_rw(cfg.db_path)
    before_count = int(conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0])
    old_ledger = load_ledger(conn, as_of=date(2020, 3, 31))
    new_ledger = load_ledger(conn, as_of=date(2021, 3, 31))
    conn.close()
    assert compute_income(old_ledger, "2019-20", pan=PAN_A).exempt_dividend == Decimal("0.00")
    post = compute_income(new_ledger, "2020-21", pan=PAN_A)
    assert post.taxable_dividend == Decimal("6000.00")
    assert post.exempt_dividend == Decimal("0.00")

    # 3. Chavanni CSV import: mutual fund IDCW before April 2020.
    chav_csv = (
        "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
        f"MF1,{PAN_A},mutual_fund,INF111A01012,,Test IDCW Fund,DIVIDEND,2019-09-15,1,1,1250.50,0\n"
    ).encode()
    c2 = connect_rw(cfg.db_path)
    prev = preview_import(c2, chav_csv, "income.csv")
    res = commit_import(c2, cfg, prev, chav_csv)
    assert res.inserted_events == 1
    c2.close()

    # 4. CAS statement import: mutual fund IDCW payout before April 2020.
    cas_model = CASData(
        statement_period=StatementPeriod(**{"from": "01-Apr-2019", "to": "31-Mar-2020"}),
        investor_info=InvestorInfo(
            name="Test Person",
            email="test@example.com",
            address="Test City",
            mobile="9999999999",
        ),
        cas_type=CASFileType.DETAILED,
        file_type=FileType.CAMS,
        folios=[
            Folio(
                folio="900001 / 0",
                amc="Test Mutual Fund",
                name="Test Person",
                PAN=PAN_A,
                schemes=[
                    Scheme(
                        scheme="Test Equity Fund - Direct Plan - Growth",
                        rta_code="TEF",
                        rta="CAMS",
                        isin="INF111A01013",
                        amfi="999999",
                        open=Decimal("100"),
                        close=Decimal("100"),
                        close_calculated=Decimal("100"),
                        valuation=SchemeValuation(
                            date="31-Mar-2020",
                            nav=Decimal("10"),
                            cost=Decimal("1000"),
                            value=Decimal("1000"),
                        ),
                        transactions=[
                            TransactionData(
                                date=date(2019, 8, 20),
                                description="Dividend Payout",
                                amount=Decimal("2500.00"),
                                units=Decimal("0"),
                                nav=Decimal("0"),
                                type=TransactionType.DIVIDEND_PAYOUT,
                            )
                        ],
                    )
                ],
            )
        ],
    )
    c3 = connect_rw(cfg.db_path)
    with patch(
        "chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf",
        return_value=cas_model,
    ):
        prev_cas = preview_import(c3, b"%PDF-1.4 cas-dividend", "cas_dividend.pdf")
        assert prev_cas.new_count >= 1
        commit_import(c3, cfg, prev_cas, b"%PDF-1.4 cas-dividend")
    c3.close()

    conn = connect_rw(cfg.db_path)
    ledger = load_ledger(conn, as_of=date(2020, 3, 31))
    final_count = int(conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0])
    conn.close()
    inc = compute_income(ledger, "2019-20", pan=PAN_A)
    # 2019-20 now has the CSV IDCW (1250.50) + CAS IDCW (2500.00), both exempt.
    assert inc.taxable_dividend == Decimal("0.00")
    assert inc.exempt_dividend == Decimal("3750.50")
    assert {e.rule_section for e in inc.events} == {"10(35)"}
    assert final_count >= before_count + 2

def test_refused_income_label_request_changes_nothing(tmp_path: Path) -> None:
    cfg, conn = _db(tmp_path)
    sess = create_session(conn, scope="full")
    conn.close()
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    before = cfg.db_path.read_bytes()
    r = client.get("/api/income?fy=2026-28")
    assert r.status_code == 400
    assert cfg.db_path.read_bytes() == before

def test_foreign_company_dividend_before_2020_is_taxable(tmp_path: Path) -> None:
    """s.10(34) only exempts dividends referred to in s.115-O (domestic companies)."""
    _cfg, conn = _db(tmp_path)
    with write_tx(conn):
        acc = _account(conn, PAN_A)
        foreign = _instrument(conn, "equity", "Foreign Co", isin="US0000000001", currency="USD")
        _event(conn, acc, foreign, "DIVIDEND", "2019-08-10", "1000.00")
    conn.close()
    conn = connect_rw(_cfg.db_path)
    ledger = load_ledger(conn, as_of=date(2020, 3, 31))
    conn.close()
    inc = compute_income(ledger, "2019-20", pan=PAN_A)
    assert inc.taxable_dividend == Decimal("1000.00")
    assert inc.exempt_dividend == Decimal("0.00")
    assert inc.not_verified is False
    assert inc.events[0].taxable_amount == Decimal("1000.00")
    assert inc.events[0].exempt_amount == Decimal("0.00")

def test_year_picker_reaches_back_to_the_first_active_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FY 2019-20 must be selectable once there is a dividend in it, whatever today's date is."""
    monkeypatch.setattr(clock, "now_utc", lambda: datetime(2026, 12, 1, 6, 0, tzinfo=UTC))
    cfg, conn = _db(tmp_path)
    sess = create_session(conn, scope="full")

    def years() -> list[str]:
        with TestClient(create_app(cfg), base_url="https://localhost") as client:
            client.cookies.set(session_cookie_name(cfg), sess.session_id)
            return client.get("/api/meta").json()["available_fys"]

    assert len(years()) == 5
    with write_tx(conn):
        acc = _account(conn, PAN_A)
        stock = _instrument(conn, "equity", "Company Ltd", isin="INE111A01017")
        _event(conn, acc, stock, "DIVIDEND", "2019-08-10", "5000")
        wrong = _event(conn, acc, stock, "DIVIDEND", "1999-01-05", "1")
    assert years()[-1] == "1998-99"
    delete_events(conn, [wrong])
    got = years()
    assert got[-1] == "2019-20"
    assert got == sorted(got, reverse=True) and len(got) == len(set(got))
    with write_tx(conn):
        old = _account(conn, PAN_A, "OLD")
        _event(conn, old, stock, "DIVIDEND", "1999-01-05", "1")
        conn.execute("UPDATE accounts SET status = 'superseded' WHERE id = ?", (old,))
    assert years() == got
    conn.close()

@pytest.mark.parametrize(
    ("kind", "isin", "currency", "name", "section", "taxable", "status"),
    [
        # Manual entries and CSV rows store every instrument in INR, so only the ISIN tells.
        ("equity", "US0378331005", "INR", "Foreign Co", "IFOS", "1200000.00", "verified"),
        ("equity", "INE111A01017", "USD", "Foreign Listing", "IFOS", "1200000.00", "verified"),
        ("etf", "US78462F1030", "USD", "Foreign ETF", "IFOS", "1200000.00", "verified"),
        ("equity", None, "INR", "Unknown Co", "IFOS", "1200000.00", "not_verified"),
        ("mutual_fund", None, "INR", "Unknown Fund", "IFOS", "1200000.00", "not_verified"),
        ("equity", "INE111A01017", "INR", "Company Ltd", "10(34) / 115BBDA", "200000.00", "not_verified"),
        ("equity", "IN9111A01011", "INR", "Company Ltd DVR", "10(34) / 115BBDA", "200000.00", "not_verified"),
        # An Indian ETF stored as equity is still a fund, so s.115BBDA doesn't apply to it.
        ("equity", "INF732E01037", "INR", "Nippon India ETF Liquid BeES", "10(35)", "0.00", "verified"),
    ],
)
def test_exemption_needs_an_indian_payer(
    tmp_path: Path, kind: str, isin: str | None, currency: str, name: str, section: str,
    taxable: str, status: str,
) -> None:
    cfg, conn = _db(tmp_path)
    with write_tx(conn):
        acc = _account(conn, PAN_A)
        inst = _instrument(conn, kind, name, isin=isin, currency=currency)
        _event(conn, acc, inst, "DIVIDEND", "2019-08-10", "1200000.00")
    ledger = load_ledger(conn)
    conn.close()
    for bucket in (None, "etfs", "stocks", "mutual_funds"):
        inc = compute_income(ledger, "2019-20", pan=PAN_A, bucket=bucket)
        if not inc.events:
            continue
        assert inc.taxable_dividend == Decimal(taxable)
        assert inc.taxable_dividend + inc.exempt_dividend == Decimal("1200000.00")
        assert (inc.events[0].rule_section, inc.events[0].rule_status) == (section, status)
        assert inc.not_verified is (status == "not_verified")
        assert any(n.status == "not_verified" for n in inc.rule_notes) is inc.not_verified

def test_foreign_currency_dividend_event_is_taxable(tmp_path: Path) -> None:
    cfg, conn = _db(tmp_path)
    with write_tx(conn):
        acc = _account(conn, PAN_A)
        inst = _instrument(conn, "equity", "Company Ltd", isin="INE111A01017")
        eid = _event(conn, acc, inst, "DIVIDEND", "2018-09-12", "10000")
        row = dict(conn.execute("SELECT * FROM ledger_events WHERE id = ?", (eid,)).fetchone())
        row.update(id=eid + 1, currency="USD", dedup_key="usd")
        conn.execute(
            f"INSERT INTO ledger_events ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
            tuple(row.values()),
        )
    inc = compute_income(load_ledger(conn), "2018-19")
    conn.close()
    assert {e.event_id: (e.tax_bucket, e.taxable_amount) for e in inc.events} == {
        eid: ("exempt_s10_34", Decimal("0")),
        eid + 1: ("taxable_ifos", Decimal("10000.00")),
    }

@pytest.mark.parametrize(
    ("known", "no_pan", "taxable"),
    [
        # No PAN anywhere: one allowance, shared by every account without one.
        ({}, ["600000", "400000"], "0.00"),
        ({}, ["600000", "400000.01"], "0.01"),
        # It may belong to the person who already used the allowance.
        ({PAN_A: "1000000"}, ["400000"], "400000.00"),
        ({PAN_A: "700000", PAN_B: "100000"}, ["200000", "200000"], "100000.00"),
        ({PAN_A: "700000", PAN_B: "100000"}, ["300000"], "0.00"),
    ],
)
def test_accounts_with_no_pan_get_no_extra_allowance(
    tmp_path: Path, known: dict[str, str], no_pan: list[str], taxable: str
) -> None:
    cfg, conn = _db(tmp_path)
    with write_tx(conn):
        inst = _instrument(conn, "equity", "Company Ltd", isin="INE111A01017")
        # The dividends with no PAN come first, so the order of dates must not matter.
        for i, amount in enumerate(no_pan):
            acc = _account(conn, PAN_A, f"NOPAN-{i}")
            conn.execute("UPDATE accounts SET owner_pan = NULL WHERE id = ?", (acc,))
            _event(conn, acc, inst, "DIVIDEND", f"2019-05-0{i + 1}", amount)
        for pan, amount in known.items():
            _event(conn, _account(conn, pan, pan), inst, "DIVIDEND", "2019-08-10", amount)
    ledger = load_ledger(conn)
    conn.close()
    inc = compute_income(ledger, "2019-20")
    assert inc.taxable_dividend == Decimal(taxable)
    assert inc.not_verified is (Decimal(taxable) > 0)
    for pan in known:
        assert compute_income(ledger, "2019-20", pan=pan).taxable_dividend == Decimal("0")
