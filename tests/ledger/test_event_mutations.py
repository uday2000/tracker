"""Tests for append-only event edit/delete, bulk delete, instrument removal, and ignore on re-import."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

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

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.seed_demo import seed_demo_data
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name


def _auth_client(tmp_path: Path) -> tuple[Config, TestClient]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    sess = create_session(conn, scope="full")
    conn.close()
    app = create_app(cfg)
    client = TestClient(app, base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return cfg, client


def test_edit_single_event_and_reimport_suppression(tmp_path: Path) -> None:
    cfg, client = _auth_client(tmp_path)
    hdrs = {"Origin": "https://localhost"}

    with client:
        csv_data = (
            b"symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
            b"INFY,INE009A01021,2026-04-10,NSE,EQ,buy,10,1800.00,E1001\n"
        )
        conn = connect_rw(cfg.db_path)
        prev = preview_import(conn, csv_data, "trades_apr.csv")
        commit_import(
            conn,
            cfg,
            prev,
            csv_data,
            pan_confirmations={u.account_key: "ABCDE1234F" for u in prev.unconfirmed_accounts},
        )
        ev_id = int(
            conn.execute("SELECT id FROM ledger_events WHERE event_type = 'BUY'").fetchone()["id"]
        )
        conn.close()

        # Edit quantity & amount via PATCH
        r_patch = client.patch(
            f"/api/events/{ev_id}",
            json={
                "event_type": "BUY",
                "trade_date": "2026-04-10",
                "quantity": "15",
                "price": "1800.00",
                "amount": "27000.00",
                "fees": "25.00",
            },
            headers=hdrs,
        )
        assert r_patch.status_code == 200
        body = r_patch.json()
        assert body["quantity"] == "15.0000"
        assert body["amount"] == "27000.00"
        assert body["source_kind"] == "manual_edit"

        # Verify holdings & append-only REVERSAL trail
        r_hold = client.get("/api/holdings")
        assert r_hold.status_code == 200
        assert len(r_hold.json()) == 1
        assert r_hold.json()[0]["units"] == "15.0000"
        assert r_hold.json()[0]["cost_basis"] == "27025.00"

        conn2 = connect_rw(cfg.db_path)
        rev_row = conn2.execute(
            "SELECT detail FROM ledger_events WHERE event_type = 'REVERSAL' AND related_event_id = ?",
            (ev_id,),
        ).fetchone()
        assert rev_row is not None
        assert '"user_edited": true' in rev_row["detail"]

        # Overlapping future CSV with identical trade E1001 must NOT re-insert the original unedited BUY
        csv_overlap = (
            b"symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
            b"INFY,INE009A01021,2026-04-10,NSE,EQ,buy,10,1800.00,E1001\n"
            b"TCS,INE467B01029,2026-05-05,NSE,EQ,buy,2,4000.00,E1002\n"
        )
        prev2 = preview_import(conn2, csv_overlap, "trades_may.csv")
        assert prev2.duplicate_count == 1
        assert prev2.new_count == 1
        assert any(d.status == "duplicate" and "edited" in d.reason.lower() for d in prev2.diff_events)
        conn2.close()


def test_delete_single_and_bulk_events_and_reimport_suppression(tmp_path: Path) -> None:
    cfg, client = _auth_client(tmp_path)
    hdrs = {"Origin": "https://localhost"}

    with client:
        csv_data = (
            b"symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
            b"INFY,INE009A01021,2026-04-10,NSE,EQ,buy,5,1800.00,D2001\n"
            b"TCS,INE467B01029,2026-04-12,NSE,EQ,buy,3,4000.00,D2002\n"
            b"HDFCBANK,INE040A01034,2026-04-15,NSE,EQ,buy,4,1700.00,D2003\n"
        )
        conn = connect_rw(cfg.db_path)
        prev = preview_import(conn, csv_data, "batch1.csv")
        commit_import(
            conn,
            cfg,
            prev,
            csv_data,
            pan_confirmations={u.account_key: "ABCDE1234F" for u in prev.unconfirmed_accounts},
        )
        ids = [
            int(r["id"])
            for r in conn.execute("SELECT id FROM ledger_events ORDER BY id ASC").fetchall()
        ]
        conn.close()
        assert len(ids) == 3

        # Delete first event via DELETE /api/events/{id}
        r_del1 = client.delete(f"/api/events/{ids[0]}", headers=hdrs)
        assert r_del1.status_code == 200
        assert r_del1.json()["reversed_events"] == 1
        assert client.delete(f"/api/events/{ids[0]}", headers=hdrs).status_code == 404

        # Bulk delete remaining 2 events via POST /api/events/bulk-delete
        r_bulk = client.post(
            "/api/events/bulk-delete",
            json={"event_ids": [ids[1], ids[2]]},
            headers=hdrs,
        )
        assert r_bulk.status_code == 200
        assert r_bulk.json()["reversed_events"] == 2

        assert client.get("/api/holdings").json() == []
        assert client.get("/api/events").json() == []

        # New statement containing those same deleted trades skips them automatically
        csv_re = (
            b"symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
            b"INFY,INE009A01021,2026-04-10,NSE,EQ,buy,5,1800.00,D2001\n"
            b"TCS,INE467B01029,2026-04-12,NSE,EQ,buy,3,4000.00,D2002\n"
            b"ITC,INE154A01025,2026-05-01,NSE,EQ,buy,10,450.00,D2004\n"
        )
        conn2 = connect_rw(cfg.db_path)
        prev_re = preview_import(conn2, csv_re, "batch2.csv")
        assert prev_re.duplicate_count == 2
        assert prev_re.new_count == 1
        conn2.close()


def _make_cas_with_uti(tx_date: date, closing_units: str) -> CASData:
    return CASData(
        cas_type=CASFileType.DETAILED,
        file_type=FileType.CAMS,
        statement_period=StatementPeriod(**{"from": "01-Jan-2026", "to": "30-Nov-2026"}),
        investor_info=InvestorInfo(
            name="Test Investor", email="t@example.com", address="BLR", mobile="9999999999"
        ),
        folios=[
            Folio(
                folio="77123456/09",
                amc="UTI Mutual Fund",
                PAN="ABCDE1234F",
                KYC="OK",
                PANKYC="OK",
                schemes=[
                    Scheme(
                        scheme="UTI Nifty 50 Index Fund - Direct Growth",
                        isin="INF789F01XA0",
                        amfi="120716",
                        rta_code="UTI-1",
                        rta="KFINTECH",
                        open=closing_units,
                        close=closing_units,
                        close_calculated=closing_units,
                        valuation=SchemeValuation(
                            date=date(2026, 11, 30), nav=Decimal("160.00"), value=Decimal("16000.00")
                        ),
                        transactions=[
                            TransactionData(
                                date=tx_date,
                                description="Purchase - SIP",
                                amount=Decimal("10000.00"),
                                units=Decimal(closing_units),
                                nav=Decimal("100.00"),
                                balance=Decimal(closing_units),
                                type=TransactionType.PURCHASE_SIP,
                            )
                        ],
                    )
                ],
            ),
            Folio(
                folio="10293847/01",
                amc="PPFAS Mutual Fund",
                PAN="ABCDE1234F",
                KYC="OK",
                PANKYC="OK",
                schemes=[
                    Scheme(
                        scheme="Parag Parikh Flexi Cap Fund - Direct Growth",
                        isin="INF879O01027",
                        amfi="122639",
                        rta_code="PPF-1",
                        rta="CAMS",
                        open="50.000",
                        close="50.000",
                        close_calculated="50.000",
                        valuation=SchemeValuation(
                            date=date(2026, 11, 30), nav=Decimal("80.00"), value=Decimal("4000.00")
                        ),
                        transactions=[
                            TransactionData(
                                date=tx_date,
                                description="Purchase",
                                amount=Decimal("4000.00"),
                                units=Decimal("50.000"),
                                nav=Decimal("80.00"),
                                balance=Decimal("50.000"),
                                type=TransactionType.PURCHASE,
                            )
                        ],
                    )
                ],
            ),
        ],
    )


def test_remove_instrument_clears_reconcile_and_ignores_future_imports(tmp_path: Path) -> None:
    cfg, client = _auth_client(tmp_path)
    hdrs = {"Origin": "https://localhost"}

    with client:
        cas1 = _make_cas_with_uti(date(2026, 2, 10), "100.000")
        conn = connect_rw(cfg.db_path)
        with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=cas1):
            p1 = preview_import(conn, b"%PDF-1.4 cas1", "cas1.pdf")
            commit_import(conn, cfg, p1, b"%PDF-1.4 cas1")
        conn.close()

        hs = client.get("/api/holdings").json()
        assert len(hs) == 2
        uti_row = next(h for h in hs if "UTI" in h["name"])
        uti_id = uti_row["instrument_id"]
        assert len(client.get("/api/reconcile").json()) == 2

        # Remove UTI + mark ignore_future_imports=True
        r_rm = client.post(
            f"/api/instruments/{uti_id}/remove",
            json={"pan": None, "ignore_future_imports": True, "clear_snapshots": True},
            headers=hdrs,
        )
        assert r_rm.status_code == 200
        rm_body = r_rm.json()
        assert rm_body["reversed_events"] == 1
        assert rm_body["cleared_snapshots"] == 1
        assert rm_body["ignored"] is True

        # Gone from Holdings, Events, AND Reconcile; visible in Settings ignored list
        hs_after = client.get("/api/holdings").json()
        assert [h["name"] for h in hs_after] == ["Parag Parikh Flexi Cap Fund - Direct Growth"]
        assert len(client.get("/api/reconcile").json()) == 1
        ignored = client.get("/api/settings/summary").json()["ignored_instruments"]
        assert len(ignored) == 1 and ignored[0]["instrument_id"] == uti_id

        # Upload a brand new CAS with new UTI transactions -> UTI events & snapshots must be skipped!
        cas2 = _make_cas_with_uti(date(2026, 8, 10), "250.000")
        conn2 = connect_rw(cfg.db_path)
        with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=cas2):
            p2 = preview_import(conn2, b"%PDF-1.4 cas2", "cas2.pdf")
            assert any("ignored instrument" in w.lower() for w in p2.warnings)
            commit_res = commit_import(conn2, cfg, p2, b"%PDF-1.4 cas2")
            assert commit_res.inserted_events == 1  # Only PPFAS inserted, UTI skipped
        conn2.close()

        assert len(client.get("/api/holdings").json()) == 1
        assert len(client.get("/api/reconcile").json()) == 1

        # Restore UTI from Settings ignored list -> a subsequent CAS accepts UTI again
        r_restore = client.delete(f"/api/settings/ignored-instruments/{uti_id}", headers=hdrs)
        assert r_restore.status_code == 200
        assert client.get("/api/settings/summary").json()["ignored_instruments"] == []

        cas3 = _make_cas_with_uti(date(2026, 9, 10), "300.000")
        conn3 = connect_rw(cfg.db_path)
        with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=cas3):
            p3 = preview_import(conn3, b"%PDF-1.4 cas3", "cas3.pdf")
            commit_res3 = commit_import(conn3, cfg, p3, b"%PDF-1.4 cas3")
            assert commit_res3.inserted_events == 2
        conn3.close()
        assert len(client.get("/api/holdings").json()) == 2


def test_reverse_import_still_allows_reimport(tmp_path: Path) -> None:
    cfg, client = _auth_client(tmp_path)
    hdrs = {"Origin": "https://localhost"}

    with client:
        csv_data = (
            b"symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
            b"INFY,INE009A01021,2026-04-10,NSE,EQ,buy,5,1800.00,R3001\n"
        )
        conn = connect_rw(cfg.db_path)
        prev = preview_import(conn, csv_data, "r1.csv")
        res = commit_import(
            conn,
            cfg,
            prev,
            csv_data,
            pan_confirmations={u.account_key: "ABCDE1234F" for u in prev.unconfirmed_accounts},
        )
        conn.close()

        # Reversing the whole import file does NOT mark events user_deleted -> re-import works cleanly
        r_rev = client.post(f"/api/imports/{res.import_file_id}/reverse", headers=hdrs)
        assert r_rev.status_code == 200

        conn2 = connect_rw(cfg.db_path)
        prev2 = preview_import(conn2, csv_data, "r1_reimport.csv", force_reparse=True)
        assert prev2.new_count == 1
        conn2.close()


def test_bucket_filtering_stocks_etfs_mfs_across_endpoints(tmp_path: Path) -> None:
    """Global asset filters (stocks, ETFs, mutual funds, fixed/gold and equity) filter across endpoints."""
    cfg, client = _auth_client(tmp_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    conn.close()

    with client:
        stocks = client.get("/api/holdings?bucket=stocks").json()
        assert stocks and {h["kind"] for h in stocks} == {"equity"}

        etfs = client.get("/api/holdings?bucket=etfs").json()
        assert etfs and {h["kind"] for h in etfs} == {"etf"}

        mfs = client.get("/api/holdings?bucket=mutual_funds").json()
        assert mfs and {h["kind"] for h in mfs} == {"mutual_fund"}

        fixed = client.get("/api/holdings?bucket=fixed_gold").json()
        assert fixed and {h["kind"] for h in fixed} <= {"sgb", "epf", "ppf", "custom"}


        both = client.get("/api/holdings?bucket=equity").json()
        assert {h["kind"] for h in both} == {"equity", "etf"}

        ev_etfs = client.get("/api/events?bucket=etfs").json()
        assert ev_etfs and all("GOLDBEES" in e["instrument_name"].upper() or "GOLD" in e["instrument_name"].upper() for e in ev_etfs)

        rec_mf = client.get("/api/reconcile?bucket=mutual_funds").json()
        rec_etf = client.get("/api/reconcile?bucket=etfs").json()
        assert len(rec_mf) >= 1 and len(rec_etf) == 0

        ov_stocks = client.get("/api/overview?bucket=stocks").json()
        assert "Stocks" in ov_stocks["scope_label"]

        inc_etfs = client.get("/api/income?bucket=etfs&fy=2026-27").json()
        assert inc_etfs["total_income"] == "0.00"
