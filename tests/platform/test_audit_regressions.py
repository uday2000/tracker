"""Comprehensive regression & adversarial tests from the full codebase audit."""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from casparser.exceptions import IncorrectPasswordError
from fastapi.testclient import TestClient

from chavanni.core.analytics.income import compute_income, export_income_csv
from chavanni.core.analytics.lookthrough import _latest_month_rows, overlap
from chavanni.core.analytics.returns import portfolio_cashflows, twr_and_series, xirr
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.feeds.amfi import parse_nav_all
from chavanni.core.feeds.nse_bhavcopy import sync_nse_bhavcopy
from chavanni.core.ingest.models import IngestionError, PasswordRequiredError
from chavanni.core.ingest.parsers.cas_pdf import parse_cas_pdf
from chavanni.core.ingest.parsers.cdsl_dpc9 import parse_cdsl_csv, parse_cdsl_dpc9
from chavanni.core.ingest.parsers.chavanni_csv import parse_chavanni_csv
from chavanni.core.ingest.parsers.zerodha import parse_zerodha_tradebook
from chavanni.core.ingest.pipeline import commit_import, preview_import, reverse_import
from chavanni.core.ledger.engine import load_ledger
from chavanni.core.ledger.models import MfHoldingRow
from chavanni.core.secrets import ensure_master_key, set_secret

from chavanni.core.tax.gains import export_schedule_112a_csv, realized_gains
from chavanni.web.app import create_app
from chavanni.web.auth import (
    _generate_recovery_key,
    create_session,
    session_cookie_name,
    verify_recovery_key,
)

def _init_db(tmp_path: Path):
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ABCDE1234F', 'Primary', 1, '2026-01-01')"
        )
    return cfg, conn

def test_corrupt_cas_pdf_and_password_auto_unlock_api(tmp_path: Path, monkeypatch) -> None:
    # Corrupt PDF bytes raise IngestionError rather than crashing with unhandled pdfminer error
    with pytest.raises(IngestionError):
        parse_cas_pdf(b"%PDF-1.4\nnot-actually-valid-xref-trailer")

    # Wrong password raises PasswordRequiredError
    def _raise_pw(*_args, **_kwargs):
        raise IncorrectPasswordError("wrong pw")

    monkeypatch.setattr("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", _raise_pw)
    with pytest.raises(PasswordRequiredError):
        parse_cas_pdf(b"%PDF-1.4\ndummy", password="bad")

    # Saved cas_password* secret auto-unlocks via /api/imports/preview
    cfg, conn = _init_db(tmp_path)
    ensure_master_key(cfg)
    set_secret(conn, cfg, "cas_password_primary", "SECRET123")
    sess = create_session(conn, scope="full")
    conn.close()

    def _unlock_only_with_secret(_bio, password=None, **_kwargs):
        if password != "SECRET123":
            raise IncorrectPasswordError("need password")
        return {
            "investor_info": {"name": "Aarav", "email": "a@example.com"},
            "statement_period": {"to": "2026-06-30"},
            "folios": [
                {
                    "folio": "F-1001/01",
                    "amc": "PPFAS Mutual Fund",
                    "PAN": "ABCDE1234F",
                    "schemes": [
                        {
                            "scheme": "Parag Parikh Flexi Cap Direct Growth",
                            "isin": "INF879O01027",
                            "amfi": "122639",
                            "type": "EQUITY",
                            "close": "10.000",
                            "valuation": {"date": "2026-06-30", "value": "850.00"},
                            "transactions": [
                                {
                                    "date": "2025-04-10",
                                    "type": "PURCHASE",
                                    "description": "Purchase",
                                    "units": "10.000",
                                    "nav": "80.00",
                                    "amount": "800.00",
                                    "balance": "10.000",
                                }
                            ],
                        }
                    ],
                }
            ],
        }

    monkeypatch.setattr("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", _unlock_only_with_secret)
    app = create_app(cfg)
    client = TestClient(app, base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)

    resp = client.post(
        "/api/imports/preview",
        files={"file": ("cas.pdf", b"%PDF-1.4\nfake", "application/pdf")},
        headers={"Origin": "https://localhost"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["new_count"] == 1
    assert any("cas_password_primary" in w for w in body["warnings"])

def test_chavanni_csv_rejects_malformed_inputs() -> None:
    with pytest.raises(IngestionError, match="trade_date"):
        parse_chavanni_csv(b"foo,bar\n1,2\n")
    with pytest.raises(IngestionError, match="PAN"):
        parse_chavanni_csv(
            b"account,pan,kind,name,event_type,trade_date,quantity,price,amount\n"
            b"A1,BADPAN,equity,HDFC Bank,BUY,2026-04-10,1,100,100\n"
        )
    with pytest.raises(IngestionError, match="finite"):
        parse_chavanni_csv(
            b"account,pan,kind,name,event_type,trade_date,quantity,price,amount\n"
            b"A1,ABCDE1234F,equity,HDFC Bank,BUY,2026-04-10,NaN,100,100\n"
        )
    with pytest.raises(IngestionError, match="negative"):
        parse_chavanni_csv(
            b"account,pan,kind,name,event_type,trade_date,quantity,price,amount\n"
            b"A1,ABCDE1234F,equity,HDFC Bank,BUY,2026-04-10,1,100,-50\n"
        )

def test_reversal_and_reimport_active_ordinal_matching(tmp_path: Path) -> None:
    cfg, conn = _init_db(tmp_path)
    csv1 = (
        b"account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
        b"Z1,ABCDE1234F,equity,INE040A01034,HDFCBANK,HDFC Bank Ltd,BUY,2026-04-10,10,1700,17000,10\n"
    )
    p1 = preview_import(conn, csv1, "imp1.csv", source_kind="chavanni_csv")
    c1 = commit_import(conn, cfg, p1, csv1, pan_confirmations={})
    assert c1.inserted_events == 1

    rev = reverse_import(conn, c1.import_file_id)
    assert rev.reversed_events == 1
    assert rev.restored_events == 0

    # Re-import with a minor comment/whitespace change so file sha differs, active events = 0 -> classified NEW
    csv2 = csv1 + b"\n"
    p2 = preview_import(conn, csv2, "imp2.csv", source_kind="chavanni_csv")
    assert p2.new_count == 1
    assert p2.duplicate_count == 0
    c2 = commit_import(conn, cfg, p2, csv2, pan_confirmations={})
    assert c2.inserted_events == 1

    # Web endpoint /api/imports excludes reversed events from event_count
    sess = create_session(conn, scope="full")
    conn.close()
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    imports = client.get("/api/imports").json()
    by_name = {i["filename"]: i for i in imports}
    assert by_name["imp1.csv"]["event_count"] == 0
    assert by_name["imp2.csv"]["event_count"] == 1

def test_cdsl_dpc9_multiboid_and_seamless_sot_soh() -> None:
    raw = (
        b"01~12081600~1208160000000001~ABCDE1234F~30112026~110000~01\n"
        b"02~1208160000000001~AARAV~ABCDE1234F~ACTIVE\n"
        b"04~TXN1~1208160000000001~INE040A01034~HDFCBANK~CR~10042026~10.000~1700.00\n"
        b"07~1208160000000001~INE040A01034~HDFCBANK~10.000~17000.00~30112026\n"
        b"01~12081600~1208160000000002~FGHIJ5678K~30112026~110000~01\n"
        b"02~1208160000000002~MEERA~FGHIJ5678K~ACTIVE\n"
        b"04~TXN2~1208160000000002~INE009A01021~INFY~CR~11042026~5.000~1800.00\n"
        b"07~1208160000000002~INE009A01021~INFY~5.000~9000.00~30112026\n"
    )
    parsed = parse_cdsl_dpc9(raw)
    assert len(parsed.accounts) == 2
    assert {a.external_id for a in parsed.accounts} == {"1208160000000001", "1208160000000002"}
    assert len(parsed.events) == 2
    assert len(parsed.snapshots) == 2
    ev_by_key = {e.instrument_key: e.account_key for e in parsed.events}
    assert ev_by_key["INE040A01034"] != ev_by_key["INE009A01021"]

    # Seamless SOT -> SOH transition without a blank separator row
    udiff_seamless = (
        b'"BO ID","1208160012345678"\n'
        b'"PAN","ABCDE1234F"\n'
        b'"Txn Date","Settlement ID","ISIN","Security Description","Debit/Credit","Quantity","Current Balance","Counter Party BO ID","Description"\n'
        b'"23-11-2026","2026218","INE002A01018","RELIANCE INDUSTRIES LTD EQ","CR","10.000","10.000","1208160000000000","Market Purchase"\n'
        b'"ISIN","Security Description","Free Quantity","Locked Quantity","Pledged Quantity","Earmarked Quantity","Total Holding Quantity","Market Value (INR)"\n'
        b'"INE002A01018","RELIANCE INDUSTRIES LTD EQ","10.000","0.000","0.000","0.000","10.000","29500.00"\n'
    )
    p_csv = parse_cdsl_csv(udiff_seamless)
    assert len(p_csv.events) == 1
    assert len(p_csv.snapshots) == 1

def test_zerodha_duplicate_trade_id_and_intraday_ordering() -> None:
    csv_bytes = (
        b"symbol,isin,trade_date,exchange,segment,series,trade_type,auction,quantity,price,trade_id,order_id,order_execution_time\n"
        b"INFY,INE009A01021,2026-04-10,NSE,EQ,EQ,sell,false,5,1850.00,T200,O2,2026-04-10T10:15:00\n"
        b"INFY,INE009A01021,2026-04-10,NSE,EQ,EQ,buy,false,5,1800.00,T100,O1,2026-04-10T10:15:00\n"
        b"INFY,INE009A01021,2026-04-10,NSE,EQ,EQ,buy,false,5,1800.00,T100,O1,2026-04-10T10:15:00\n"
    )
    parsed = parse_zerodha_tradebook(csv_bytes)
    # Duplicate trade_id T100 skipped -> 2 events remaining; BUY sorted before SELL on equal timestamp
    assert len(parsed.events) == 2
    assert parsed.events[0].event_type == "BUY"
    assert parsed.events[1].event_type == "SELL"
    assert any("identical trade_id" in w.lower() for w in parsed.warnings)

def test_tax_merger_rule9d_rates_etf_and_csv_escaping(tmp_path: Path) -> None:
    cfg, conn = _init_db(tmp_path)
    with write_tx(conn):
        acc_id = int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) VALUES ('demat', 'Zerodha', 'Z1', 'ABCDE1234F', '2026-01-01')"
            ).lastrowid
        )
        epf_acc = int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) VALUES ('fixed_income', 'EPFO', 'EPF1', 'ABCDE1234F', '2026-01-01')"
            ).lastrowid
        )
        etf_id = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, ticker, name) VALUES ('etf', 'INF204KB17I5', 'NIFTYBEES', '=cmd|calc')"
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source) VALUES (?, '1990-01-01', 'other', 'user')",
            (etf_id,),
        )
        epf_id = int(
            conn.execute(
                "INSERT INTO instruments (kind, name) VALUES ('epf', 'EPF Test')"
            ).lastrowid
        )
        eq_id = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, ticker, name) VALUES ('equity', 'INE002A01018', 'RIL', 'Reliance')"
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source) VALUES (?, '1990-01-01', 'equity_oriented', 'user')",
            (eq_id,),
        )
        # Listed ETF held 13 months post-Jul-2024 -> 12m threshold applies (LTCG Section 112)
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, source_kind, dedup_key, created_at) "
            "VALUES ('BUY', ?, ?, '2024-08-01', '100', '100', '10000', '0', 'manual', 'e1', '2026-01-01')",
            (acc_id, etf_id),
        )
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, source_kind, dedup_key, created_at) "
            "VALUES ('SELL', ?, ?, '2025-09-15', '100', '150', '15000', '0', 'manual', 'e2', '2026-01-01')",
            (acc_id, etf_id),
        )
        # Equity STCG: one sell before 23-Jul-2024 (15%) and one after (20%) in FY 2024-25
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, source_kind, dedup_key, created_at) "
            "VALUES ('BUY', ?, ?, '2024-01-10', '20', '1000', '20000', '0', 'manual', 'q1', '2026-01-01')",
            (acc_id, eq_id),
        )
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, source_kind, dedup_key, created_at) "
            "VALUES ('SELL', ?, ?, '2024-07-01', '10', '1100', '11000', '0', 'manual', 'q2', '2026-01-01')",
            (acc_id, eq_id),
        )
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, source_kind, dedup_key, created_at) "
            "VALUES ('SELL', ?, ?, '2024-08-01', '10', '1200', '12000', '0', 'manual', 'q3', '2026-01-01')",
            (acc_id, eq_id),
        )
        # SWITCH_OUT_MERGER on eq_id must not create realized gain
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, source_kind, dedup_key, created_at) "
            "VALUES ('BUY', ?, ?, '2024-02-01', '5', '1000', '5000', '0', 'manual', 'm1', '2026-01-01')",
            (acc_id, eq_id),
        )
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, source_kind, dedup_key, created_at) "
            "VALUES ('SWITCH_OUT_MERGER', ?, ?, '2025-05-01', '5', '1400', '7000', '0', 'manual', 'm2', '2026-01-01')",
            (acc_id, eq_id),
        )
        # Rule 9D Multi-FY EPF: FY24-25 contrib 5,00,000 + 40,000 int -> 20k/20k; FY25-26 contrib 1,00,000 + 54,000 int
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
            "VALUES ('CONTRIBUTION', ?, ?, '2024-05-01', '1', '1', '500000', '0', 'manual', 'p1', ?, '2026-01-01')",
            (epf_acc, epf_id, json.dumps({"employee_amount": "500000"})),
        )
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, source_kind, dedup_key, created_at) "
            "VALUES ('INTEREST', ?, ?, '2025-03-31', '1', '1', '40000', '0', 'manual', 'p2', '2026-01-01')",
            (epf_acc, epf_id),
        )
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
            "VALUES ('CONTRIBUTION', ?, ?, '2025-05-01', '1', '1', '100000', '0', 'manual', 'p3', ?, '2026-01-01')",
            (epf_acc, epf_id, json.dumps({"employee_amount": "100000"})),
        )
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, source_kind, dedup_key, created_at) "
            "VALUES ('INTEREST', ?, ?, '2026-03-31', '1', '1', '54000', '0', 'manual', 'p4', '2026-01-01')",
            (epf_acc, epf_id),
        )

    ledger = load_ledger(conn, as_of=date(2026, 6, 30))
    rep25 = realized_gains(ledger, "2024-25", "ABCDE1234F")
    assert rep25.stcg_111a_gain == Decimal("3000.00")
    # 1000 @ 15% + 2000 @ 20% = 150 + 400 = 550.00
    assert rep25.estimated_stcg_111a_tax == Decimal("550.00")

    rep26 = realized_gains(ledger, "2025-26", "ABCDE1234F")
    # Only ETF sell counted (LTCG Section 112); SWITCH_OUT_MERGER excluded
    assert len(rep26.rows) == 1
    assert rep26.rows[0].term == "LTCG"
    assert rep26.rows[0].section == "112"
    csv_112a = export_schedule_112a_csv(rep26)
    assert "'=cmd|calc" in csv_112a or "=cmd|calc" not in csv_112a  # No unescaped formula prefix

    inc25 = compute_income(ledger, "2024-25", pan="ABCDE1234F")
    assert inc25.exempt_interest == Decimal("20000.00")
    assert inc25.taxable_interest == Decimal("20000.00")
    inc26 = compute_income(ledger, "2025-26", pan="ABCDE1234F")
    # FY25-26 taxable corpus = 250k + 20k = 270k; exempt corpus = 250k + 20k + 100k = 370k; total = 640k
    # 54,000 x 270k / 640k = 22,781.25 taxable; the rest is exempt.
    assert inc26.taxable_interest == Decimal("22781.25")
    assert inc26.exempt_interest == Decimal("31218.75")
    inc_csv = export_income_csv(inc26)
    assert "FY,Date,PAN" in inc_csv
    conn.close()

def test_analytics_twr_crash_xirr_bounds_and_lookthrough(tmp_path: Path) -> None:
    cfg, conn = _init_db(tmp_path)
    with write_tx(conn):
        acc = int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) VALUES ('demat', 'Zerodha', 'Z1', 'ABCDE1234F', '2026-01-01')"
            ).lastrowid
        )
        ppf_acc = int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) VALUES ('fixed_income', 'SBI', 'PPF1', 'ABCDE1234F', '2026-01-01')"
            ).lastrowid
        )
        eq = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, ticker, name) VALUES ('equity', 'INE001A01036', 'CRASH', 'Crash Co')"
            ).lastrowid
        )
        ppf = int(conn.execute("INSERT INTO instruments (kind, name) VALUES ('ppf', 'PPF')").lastrowid)
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, source_kind, dedup_key, created_at) "
            "VALUES ('BUY', ?, ?, '2025-04-01', '10', '100', '1000', '0', 'manual', 'c1', '2026-01-01')",
            (acc, eq),
        )
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price, currency) VALUES (?, '2025-04-01', 'nse_bhavcopy', '100.00', 'INR')",
            (eq,),
        )
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price, currency) VALUES (?, '2025-10-01', 'nse_bhavcopy', '2.00', 'INR')",
            (eq,),
        )
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, source_kind, dedup_key, created_at) "
            "VALUES ('CONTRIBUTION', ?, ?, '2024-04-05', '1', '1', '100000', '0', 'manual', 'ppf1', '2026-01-01')",
            (ppf_acc, ppf),
        )
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, source_kind, dedup_key, created_at) "
            "VALUES ('INTEREST', ?, ?, '2025-03-31', '1', '1', '7100', '0', 'manual', 'ppf2', '2026-01-01')",
            (ppf_acc, ppf),
        )
    ledger = load_ledger(conn, as_of=date(2025, 10, 1))
    twr = twr_and_series(ledger, date(2025, 4, 1), date(2025, 10, 1), bucket="equity")
    assert twr.twr_pct is not None
    assert twr.twr_pct < Decimal("-90.0")  # >95% drop preserved

    # PPF INTEREST is NOT treated as an external outflow
    cfs = portfolio_cashflows(ledger, bucket="fixed_gold")
    assert len(cfs) == 1
    assert cfs[0][1] == Decimal("-100000")

    # XIRR handles >500% return and aggregates same-date flows cleanly
    res = xirr(
        [
            (date(2024, 1, 1), Decimal("-100")),
            (date(2024, 1, 1), Decimal("-100")),
            (date(2025, 1, 1), Decimal("2000")),
        ]
    )
    assert res.rate_pct is not None and res.rate_pct > Decimal("800")
    assert res.multi_root_warning is False

    # Lookthrough single-source selection in same month & additive ISIN weights
    rows = [
        MfHoldingRow(1, "2026-05", "INE000A01001", "Co1", Decimal("5"), "equity", None, None, False, "src_a"),
        MfHoldingRow(1, "2026-05", "INE000A01001", "Co1", Decimal("3"), "equity", None, None, False, "src_a"),
        MfHoldingRow(1, "2026-05", "INE000A01001", "Co1", Decimal("8"), "equity", None, None, False, "src_b"),
    ]
    chosen = _latest_month_rows(rows)
    assert len({r.source for r in chosen}) == 1
    pct, cnt = overlap(chosen, chosen)
    assert pct == Decimal("8.0")
    assert cnt == 1
    conn.close()

def test_feeds_amfi_parentheses_and_bhavcopy_sgb_coupon(tmp_path: Path) -> None:
    nav_text = (
        "Open Ended Schemes(Equity Scheme - Flexi Cap Fund)\n"
        "Franklin Templeton Mutual Fund (India)\n"
        "120503;INF090I01239;-;Templeton India Value Fund - Direct Plan - Growth;456.78;10-Apr-2026\n"
    )
    rows = parse_nav_all(nav_text)
    assert len(rows) == 1
    assert rows[0].amc == "Franklin Templeton Mutual Fund (India)"
    assert rows[0].category == "Equity Scheme"

    _, conn = _init_db(tmp_path)
    with write_tx(conn):
        sgb_id = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, ticker, name, metadata) VALUES ('sgb', 'IN0020200153', 'SGBSEP28VI', 'SGB', ?)",
                (json.dumps({"issue_date": "2020-09-09", "maturity_date": "2028-09-09", "face_value": "1000", "coupon_pct": "2.5"}),),
            ).lastrowid
        )
        acc = int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
                "VALUES ('demat', 'Broker', 'SGB1', 'ABCDE1234F', '2026-01-01')"
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
            "price, amount, fees, source_kind, dedup_key, created_at) "
            "VALUES ('BUY', ?, ?, '2026-01-01', '10', '7400', '74000', '0', 'manual', 'sgb1', '2026-01-01')",
            (acc, sgb_id),
        )

    csv_body = (
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,ClsPric,PrvsClsgPric\n"
        "2026-03-09,2026-03-09,CM,NSE,EQ,1,IN0020200153,SGBSEP28VI,GB,7500.00,7450.00\n"
        "2026-04-09,2026-04-09,CM,NSE,EQ,1,IN0020200153,SGBSEP28VI,GB,7550.00,7500.00\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("bhav.csv", csv_body)

    res = sync_nse_bhavcopy(conn, zip_bytes=buf.getvalue())
    assert res["prices_upserted"] == 2
    p_clean_coupon_day = conn.execute(
        "SELECT price FROM prices WHERE instrument_id = ? AND as_of = '2026-03-09'",
        (sgb_id,),
    ).fetchone()["price"]
    p_accrued = conn.execute(
        "SELECT price FROM prices WHERE instrument_id = ? AND as_of = '2026-04-09'",
        (sgb_id,),
    ).fetchone()["price"]
    # Stored as published; cleaning happens once when the ledger loads prices for use.
    assert Decimal(p_clean_coupon_day) == Decimal("7500.00")
    assert Decimal(p_accrued) == Decimal("7550.00")
    ledger = load_ledger(conn, as_of=date(2026, 6, 30))
    by_date = {p.as_of: p for p in ledger.prices_by_inst[sgb_id]}
    assert by_date[date(2026, 3, 9)].price == Decimal("7500.00")
    assert by_date[date(2026, 4, 9)].price < Decimal("7550.00")
    conn.close()