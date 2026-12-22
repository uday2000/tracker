"""Tests for statement parsers, preview/commit/reversal, AMFI/Bhavcopy feeds, and backup."""

from __future__ import annotations

import csv
import io
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.feeds.amfi import parse_nav_all, sync_amfi_nav
from chavanni.core.feeds.nse_bhavcopy import parse_bhavcopy_csv, sync_nse_bhavcopy
from chavanni.core.ingest.pipeline import commit_import, preview_import, reverse_import
from chavanni.core.jobs import run_job
from chavanni.core.ledger.engine import compute_reconcile, load_ledger


def test_zerodha_preview_commit_dedup_twin_and_reversal(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)

    # Includes two identical same-day buys (twin SIP/split orders) to verify occurrence_index
    csv_bytes = (
        b"symbol,isin,trade_date,exchange,trade_type,quantity,price,trade_id\n"
        b"HDFCBANK,INE040A01034,2026-04-10,NSE,buy,10,1650.00,T1\n"
        b"HDFCBANK,INE040A01034,2026-04-10,NSE,buy,10,1650.00,T2\n"
        b"INFY,INE009A01021,2026-04-12,NSE,buy,5,1800.00,T3\n"
    )

    prev = preview_import(conn, csv_bytes, "tradebook.csv")
    assert prev.source_kind == "zerodha_tradebook"
    assert prev.new_count == 3
    assert prev.duplicate_count == 0
    # Preview must be strictly read-only
    assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == 0

    res = commit_import(
        conn,
        cfg,
        prev,
        csv_bytes,
        pan_confirmations={u.account_key: "ABCDE1234F" for u in prev.unconfirmed_accounts},
    )
    assert res.inserted_events == 3
    assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == 3

    # Re-previewing with force_reparse=True flags all 3 (including twin buys) as duplicates
    prev2 = preview_import(conn, csv_bytes, "tradebook.csv", force_reparse=True)
    assert prev2.duplicate_count == 3
    assert prev2.new_count == 0

    # Reversing appends REVERSAL events and zeroes out holdings without deleting rows
    rev = reverse_import(conn, res.import_file_id)
    assert rev.reversed_events == 3
    assert rev.restored_events == 0
    assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == 6
    ledger = load_ledger(conn)
    assert len(ledger.events) == 0
    conn.close()


def test_cdsl_dpc9_snapshots_and_reconcile(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)

    dpc9_bytes = (
        b"01~1208160012345678~ABCDE1234F~2026-10-31\n"
        b"05~INE040A01034~HDFC BANK LTD~CR~2026-10-15~25~1720.00\n"
        b"04~INE040A01034~HDFC BANK LTD~25~43000.00~2026-10-31\n"
    )
    prev = preview_import(conn, dpc9_bytes, "cdsl.dpc9")
    assert prev.source_kind == "cdsl_dpc9"
    assert prev.new_count == 1
    assert len(prev.snapshots) == 1
    commit_import(conn, cfg, prev, dpc9_bytes)

    ledger = load_ledger(conn)
    rec = compute_reconcile(ledger)
    assert len(rec) == 1
    assert rec[0].status == "match"
    assert rec[0].diff_units == Decimal("0")
    conn.close()


def test_amfi_nav_and_nse_bhavcopy_parsers_and_backup(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)

    amfi_txt = (
        "Open Ended Schemes(Equity Scheme - Flexi Cap Fund)\n"
        "PPFAS Mutual Fund\n"
        "122639;INF879O01027;-;Parag Parikh Flexi Cap Fund - Direct Plan - Growth;85.1234;15-Dec-2026\n"
        "135759;INF846K01WJ1;-;Axis Flexi Cap Fund;Regular Plan;Growth Option;27.7615;15-Dec-2026\n"
    )
    rows = parse_nav_all(amfi_txt)
    assert len(rows) == 2
    assert rows[0].nav == Decimal("85.1234")
    assert rows[0].nav_date == date(2026, 12, 15)
    assert rows[0].plan_type == "direct"
    assert rows[1].nav == Decimal("27.7615")
    assert rows[1].plan_type == "regular"
    assert rows[1].option_type == "growth"
    res = sync_amfi_nav(conn, raw_text=amfi_txt)
    # The full catalogue is kept for search; only held instruments get daily prices (#29).
    assert res["prices_upserted"] == 0
    assert conn.execute("SELECT count(*) FROM instruments WHERE kind = 'mutual_fund'").fetchone()[0] == 2
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) "
            "VALUES ('ABCDE1234F', 'Me', 1, '2026-01-01T00:00:00+00:00')"
        )
        acc = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES ('mf_folio', 'PPFAS', 'F1', 'ABCDE1234F', '2026-01-01T00:00:00+00:00')"
        ).lastrowid
        held = conn.execute(
            "SELECT id FROM instruments WHERE isin = 'INF879O01027'"
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
            "price, amount, fees, source_kind, dedup_key, created_at) "
            "VALUES ('BUY', ?, ?, '2026-04-10', '10', '80', '800', '0', 'manual', 'h1', "
            "'2026-01-01T00:00:00+00:00')",
            (acc, held),
        )
    res = sync_amfi_nav(conn, raw_text=amfi_txt)
    assert res["prices_upserted"] == 1
    assert Decimal(
        conn.execute("SELECT price FROM prices WHERE instrument_id = ?", (held,)).fetchone()["price"]
    ) == Decimal("85.1234")

    bhav_csv = (
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,ClsPric,PrvsClsgPric\n"
        "2026-12-15,2026-12-15,CM,NSE,STK,1333,INE040A01034,HDFCBANK,EQ,1792.40,1780.10\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("BhavCopy_NSE_CM_0_0_0_20261215_F_0000.csv", bhav_csv)
    b_rows = parse_bhavcopy_csv(bhav_csv)
    assert len(b_rows) == 1
    assert b_rows[0].close_price == Decimal("1792.40")
    bres = sync_nse_bhavcopy(conn, zip_bytes=buf.getvalue())
    assert bres["prices_upserted"] == 0
    assert conn.execute("SELECT count(*) FROM instruments WHERE isin = 'INE040A01034'").fetchone()[0] == 1
    # A held stock gets its Bhavcopy price.
    stock = conn.execute("SELECT id FROM instruments WHERE isin = 'INE040A01034'").fetchone()["id"]
    with write_tx(conn):
        demat = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES ('demat', 'Broker', 'D1', 'ABCDE1234F', '2026-01-01T00:00:00+00:00')"
        ).lastrowid
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
            "price, amount, fees, source_kind, dedup_key, created_at) "
            "VALUES ('BUY', ?, ?, '2026-04-10', '10', '1700', '17000', '0', 'manual', 'h2', "
            "'2026-01-01T00:00:00+00:00')",
            (demat, stock),
        )
    bres = sync_nse_bhavcopy(conn, zip_bytes=buf.getvalue())
    assert bres["prices_upserted"] == 1
    conn.close()

    # Backup job writes verified SQLite copy
    jres = run_job(cfg, "backup")
    assert jres.status == "ok"
    assert Path(str(jres.summary["backup_path"])).exists()


def test_hdfc_import_without_isin_receives_nse_bhavcopy_price_by_unique_ticker(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)

    rows = [
        ["Equity Trade Report/AGTS for the period 01/01/26 to 31/01/26"],
        [],
        ["Name of client", "Test Investor"],
        [],
        [],
        ["Entity Id : 123456"],
        [\n            "Trd", "Trd No.", "Order No.", "Exch", "Sett", "Sett", "Trade", "Order",\n            "Scrip", "Buy", "Qty", "Mkt", "Mkt",\n        ],
        ["Dt", "", "", "", "No", "Type", "Time", "Time", "Name", "/Sell", "", "Price", "Value"],
        [],
        [],
        [\n            "01-Jan-26", "", "", "NSE", "", "M", "10:00:00", "10:00:00", "HDFCBANK",\n            "B", "10", "1700.00", "17000", "D", "0", "0", "0", "0", "0", "0",\n            "0", "0", "0", "0", "17000", "Cash", "N", "0",\n        ],
    ]
    raw = io.StringIO()
    zip_buf = io.BytesIO()
    csv.writer(raw).writerows(rows)
    statement = raw.getvalue().encode()
    preview = preview_import(conn, statement, "HDFC Equity Trade Report.csv")
    assert preview.source_kind == "hdfc_tradebook"
    result = commit_import(
        conn,
        cfg,
        preview,
        statement,
        pan_confirmations={\n            item.account_key: "ABCDE1234F" for item in preview.unconfirmed_accounts\n        },
    )
    assert result.inserted_events == 1

    holding = conn.execute(
        "SELECT id, isin, ticker, exchange FROM instruments WHERE ticker = 'HDFCBANK'"
    ).fetchone()
    assert holding is not None
    assert holding["isin"] is None
    assert holding["exchange"] == "NSE"

    bhav_csv = (
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,ClsPric,PrvsClsgPric\n"
        "2026-12-15,2026-12-15,CM,NSE,STK,1333,INE040A01034,HDFCBANK,EQ,1792.40,1780.10\n"
    )
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("BhavCopy_NSE_CM_0_0_0_20261215_F_0000.csv", bhav_csv)
    synced = sync_nse_bhavcopy(conn, zip_bytes=zip_buf.getvalue())
    assert synced["prices_upserted"] == 1
    price = conn.execute(
        "SELECT price, source FROM prices WHERE instrument_id = ?",
        (int(holding["id"]),),
    ).fetchone()
    assert price["price"] == "1792.40"
    assert price["source"] == "nse_bhavcopy"
    # A second catalogue instrument with the Bhavcopy ISIN must not be created.
    assert conn.execute(
        "SELECT count(*) FROM instruments WHERE isin = 'INE040A01034'"
    ).fetchone()[0] == 0
    conn.close()


def test_nse_bhavcopy_does_not_guess_when_no_isin_ticker_is_ambiguous(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    now = "2026-12-01T00:00:00+00:00"

    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ABCDE1234F', 'Me', 1, ?)",
            (now,),
        )
        account = int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
                "VALUES ('demat', 'HDFC Securities', 'HDFC-PRIMARY', 'ABCDE1234F', ?)",
                (now,),
            ).lastrowid
        )
        instrument_ids = []
        for suffix in ("A", "B"):
            instrument_ids.append(
                int(
                    conn.execute(
                        "INSERT INTO instruments (kind, ticker, exchange, name, currency) "
                        "VALUES ('equity', 'AMBIG', 'NSE', ?, 'INR')",
                        (f"Ambiguous {suffix}",),
                    ).lastrowid
                )
            )
        for index, instrument_id in enumerate(instrument_ids):
            conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
                "price, amount, fees, source_kind, dedup_key, created_at) "
                "VALUES ('BUY', ?, ?, '2026-04-10', '10', '100', '1000', '0', 'hdfc_tradebook', ?, ?)",
                (account, instrument_id, f"ambig-{index}", now),
            )

    bhav_csv = (
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,ClsPric,PrvsClsgPric\n"
        "2026-12-15,2026-12-15,CM,NSE,STK,9999,INE123A01016,AMBIG,EQ,250.00,245.00\n"
    )
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("BhavCopy_NSE_CM_0_0_0_20261215_F_0000.csv", bhav_csv)
    synced = sync_nse_bhavcopy(conn, zip_bytes=zip_buf.getvalue())
    assert synced["prices_upserted"] == 0
    for instrument_id in instrument_ids:
        assert conn.execute(
            "SELECT count(*) FROM prices WHERE instrument_id = ?", (instrument_id,)
        ).fetchone()[0] == 0
    conn.close()
