"""Statement balances, reconcile dates and import-order independence.

All PANs, names and statements are made up.
"""

from __future__ import annotations

import itertools
import json
import random
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from casparser.enums import CASFileType, FileType
from casparser.types import (
    CASData,
    DematAccount,
    DematOwner,
    Equity,
    Folio,
    InvestorInfo,
    MutualFund,
    NSDLCASData,
    Scheme,
    SchemeValuation,
    StatementPeriod,
)

from chavanni.core import clock
from chavanni.core.analytics.returns import twr_and_series
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.parsers.cdsl_dpc9 import parse_cdsl_csv, parse_cdsl_dpc9
from chavanni.core.ingest.pipeline import commit_import, preview_import, reverse_import
from chavanni.core.ledger.engine import (
    compute_holdings,
    compute_reconcile,
    load_ledger,
    price_on,
    replay_lots,
)
from chavanni.core.ledger.quality import is_bonus_credit
from chavanni.core.ledger.settlement import classify_narration, is_market_sale
from chavanni.core.seed_demo import seed_demo_data

PAN = "ABCDE1234F"
OTHER = "FGHIJ5678K"
HDFC = "INE040A01034"
INFY = "INE009A01021"
REL = "INE002A01018"
SUMMARY_ISIN = "INF879O01027"  # PPFAS Flexi Cap in seed-demo
CHAV_HEADER = (
    "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
)
ZERODHA_HEADER = (
    "symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
)

def _setup(path: Path) -> tuple[Config, sqlite3.Connection]:
    cfg = Config.load(data_dir=path / "data", config_dir=path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg, connect_rw(cfg.db_path)

def _import(
    conn,
    cfg,
    raw: bytes,
    name: str,
    *,
    pan: str = PAN,
    cas_model=None,
    resolutions=None,
):
    if cas_model is not None:
        with patch(
            "chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf",
            return_value=cas_model,
        ):
            prev = preview_import(conn, raw, name)
            confirmations = {u.account_key: pan for u in prev.unconfirmed_accounts}
            res = commit_import(
                conn,
                cfg,
                prev,
                raw,
                pan_confirmations=confirmations,
                conflict_resolutions=resolutions,
            )
    else:
        prev = preview_import(conn, raw, name)
        confirmations = {u.account_key: pan for u in prev.unconfirmed_accounts}
        res = commit_import(
            conn,
            cfg,
            prev,
            raw,
            pan_confirmations=confirmations,
            conflict_resolutions=resolutions,
        )
    return prev, res

def _holdings(conn) -> list[tuple[str, Decimal, Decimal | None, bool]]:
    ledger = load_ledger(conn)
    rep = replay_lots(ledger)
    return sorted(
        (h.isin or "", h.units, h.cost_basis, h.cost_known)
        for h in compute_holdings(ledger, rep, pan=PAN)
    )

def _direct_account(conn, kind: str, institution: str, external_id: str, pan=PAN) -> int:
    now = clock.today_ist().isoformat()
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, "
                "holding_pattern, owner_confirmed_at, status, created_at) "
                "VALUES (?, ?, ?, ?, 'single', ?, 'active', ?)",
                (kind, institution, external_id, pan, now, now),
            ).lastrowid
        )

def _direct_instrument(conn, kind: str, isin: str, name: str) -> int:
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, exchange, name) VALUES (?, ?, 'NSE', ?)",
                (kind, isin, name),
            ).lastrowid
        )

def _direct_event(
    conn,
    *,
    event_type: str,
    account_id: int,
    instrument_id: int,
    trade_date: str,
    quantity: str,
    price: str = "0",
    amount: str | None = None,
    detail: dict | None = None,
    dedup_key: str | None = None,
) -> int:
    now = clock.today_ist().isoformat()
    if amount is None:
        amount = str(Decimal(quantity) * Decimal(price))
    with write_tx(conn):
        return int(
            conn.execute(
                """
                INSERT INTO ledger_events (
                    event_type, account_id, instrument_id, trade_date, settle_date,
                    quantity, price, amount, fees, currency, source_kind,
                    import_file_id, dedup_key, occurrence_index, detail, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '0', 'INR', 'manual', NULL, ?, 0, ?, ?)
                """,
                (
                    event_type,
                    account_id,
                    instrument_id,
                    trade_date,
                    trade_date if event_type == "OPENING_LOT" else None,
                    quantity,
                    price,
                    amount,
                    dedup_key
                    or f"test-{event_type}-{account_id}-{instrument_id}-{trade_date}-{quantity}",
                    json.dumps(detail or {}),
                    now,
                ),
            ).lastrowid
        )

def _direct_snapshot(
    conn,
    *,
    account_id: int,
    instrument_id: int,
    as_of: str,
    reported_units: str,
    source_kind: str = "cas_cams",
) -> None:
    now = clock.today_ist().isoformat()
    with write_tx(conn):
        imp = int(
            conn.execute(
                "INSERT INTO import_files (sha256, filename, parser_version, source_kind, "
                "imported_at, status, summary) VALUES (?, ?, 'test-v1', ?, ?, 'committed', '{}')",
                (f"test-{as_of}-{account_id}-{instrument_id}", "test.csv", source_kind, now),
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO statement_snapshots (import_file_id, account_id, instrument_id, "
            "as_of, reported_units, source_kind) VALUES (?, ?, ?, ?, ?, ?)",
            (imp, account_id, instrument_id, as_of, reported_units, source_kind),
        )

# --------------------------------------------------------------------------------------
# #79 item 1: DPC9 narration/remarks
# --------------------------------------------------------------------------------------

def _udiff_with_one_row(drcr: str, narration: str) -> bytes:
    return (
        '"BO ID","1208160012345678"\n'
        '"PAN","ABCDE1234F"\n'
        '"Txn Date","Settlement ID","ISIN","Security Description","Debit/Credit",'
        '"Quantity","Current Balance","Counter Party BO ID","Description"\n'
        f'"24-11-2026","S1","{REL}","RELIANCE INDUSTRIES LTD EQ","{drcr}","5.000",'
        f'"0","1208160000000000","{narration}"\n'
        '"ISIN","Security Description","Free Quantity","Locked Quantity","Pledged Quantity",'
        '"Earmarked Quantity","Total Holding Quantity","Market Value (INR)"\n'
        f'"{REL}","RELIANCE INDUSTRIES LTD EQ","5.000","0.000","0.000","0.000","5.000","14900.00"\n'
    ).encode()

@pytest.mark.parametrize(
    ("drcr", "narration", "kind", "market_sale"),
    [
        ("DR", "Market Sale", "market", True),
        ("CR", "Off-Market Transfer", "off_market", False),
        ("DR", "Off-Market Transfer", "off_market", False),
    ],
)
def test_dpc9_remarks_are_classified_like_the_matching_udiff_row(
    drcr: str, narration: str, kind: str, market_sale: bool
) -> None:
    dpc9 = (
        "01~1208160012345678~ABCDE1234F~30112026\n"
        f"04~TXN9001~1208160012345678~{REL}~RELIANCE INDUSTRIES LTD~{drcr}~24112026~"
        f"5.000~2950.50~{narration}\n"
    ).encode()
    parsed_dpc9 = parse_cdsl_dpc9(dpc9)
    assert len(parsed_dpc9.events) == 1
    dpc9_ev = parsed_dpc9.events[0]
    assert dpc9_ev.detail.get("narration") == narration
    assert classify_narration(dpc9_ev.detail) == kind
    assert is_market_sale(dpc9_ev.event_type, dpc9_ev.detail) is market_sale

    parsed_udiff = parse_cdsl_csv(_udiff_with_one_row(drcr, narration))
    udiff_ev = parsed_udiff.events[0]
    assert classify_narration(dpc9_ev.detail) == classify_narration(udiff_ev.detail)
    assert is_market_sale(dpc9_ev.event_type, dpc9_ev.detail) == is_market_sale(
        udiff_ev.event_type, udiff_ev.detail
    )

def test_dpc9_off_market_credit_does_not_settle_broker_trade(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _import(
        conn,
        cfg,
        ZERODHA_HEADER.encode()
        + f"RELIANCE,{REL},2026-11-20,NSE,EQ,buy,10,1000.00,B1\n".encode(),
        "tb.csv",
    )
    dpc9 = (
        "01~1208160012345678~ABCDE1234F~30112026\n"
        f"04~TXN9001~1208160012345678~{REL}~RELIANCE INDUSTRIES LTD~CR~23112026~"
        "10.000~2950.50~Off-Market Transfer\n"
        f"07~1208160012345678~{REL}~RELIANCE INDUSTRIES LTD~10.000~29505.00~30112026\n"
    ).encode()
    udiff = (
        '"BO ID","1208160012345678"\n'
        '"PAN","ABCDE1234F"\n'
        '"Txn Date","Settlement ID","ISIN","Security Description","Debit/Credit",'
        '"Quantity","Current Balance","Counter Party BO ID","Description"\n'
        f'"23-11-2026","S1","{REL}","RELIANCE INDUSTRIES LTD EQ","CR","10.000",'
        '"10.000","1208160000000000","Off-Market Transfer"\n'
        '"ISIN","Security Description","Free Quantity","Locked Quantity","Pledged Quantity",'
        '"Earmarked Quantity","Total Holding Quantity","Market Value (INR)"\n'
        f'"{REL}","RELIANCE INDUSTRIES LTD EQ","10.000","0.000","0.000","0.000","10.000","29505.00"\n'
    ).encode()
    dpc9_status = preview_import(conn, dpc9, "d.dpc9").diff_events[0]
    udiff_status = preview_import(conn, udiff, "u.csv").diff_events[0]
    assert dpc9_status.status == udiff_status.status == "question"
    assert dpc9_status.question_kind == udiff_status.question_kind == "credit"
    conn.close()

def test_dpc9_real_layout_keeps_transaction_particulars() -> None:
    raw = (
        b"01~12081600~1208160012345678~ABCDE1234F~01112026~30112026\n"
        b"02~INE002A01018~RELIANCE INDUSTRIES LTD~S1~0~EQ\n"
        b"03~01112026~Opening Balance~~~100.000\n"
        b"04~24112026~Market Sale~D~5.000~95.000~S1~CS1~12345678~DIS1\n"
        b"05~30112026~Closing Balance~~~95.000\n"
        b"07~1208160012345678~INE002A01018~RELIANCE INDUSTRIES LTD~95.000~280000.00~30112026\n"
    )
    parsed = parse_cdsl_dpc9(raw)
    assert len(parsed.events) == 1
    ev = parsed.events[0]
    assert ev.quantity == Decimal("5.000")
    assert ev.event_type == "TRANSFER_OUT"
    assert ev.detail.get("narration") == "Market Sale"
    assert is_market_sale(ev.event_type, ev.detail) is True

# --------------------------------------------------------------------------------------
# #79 item 2: seed-demo Reconcile
# --------------------------------------------------------------------------------------

def test_seed_demo_has_no_reconcile_mismatch(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    seed_demo_data(conn)
    rows = compute_reconcile(load_ledger(conn))
    assert rows
    assert [r for r in rows if r.status == "mismatch"] == []
    conn.close()

# --------------------------------------------------------------------------------------
# #79 item 3: Reconcile with different statement dates
# --------------------------------------------------------------------------------------

def test_reconcile_compares_each_account_at_its_own_statement_date(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Primary', 1, ?)",
            (PAN, clock.today_ist().isoformat()),
        )
    inst = _direct_instrument(conn, "equity", HDFC, "HDFC Bank Ltd")
    acc_a = _direct_account(conn, "demat", "CDSL", "1208160011111111")
    acc_b = _direct_account(conn, "demat", "CDSL", "1208160022222222")
    _direct_event(conn, event_type="BUY", account_id=acc_a, instrument_id=inst,
                  trade_date="2025-01-10", quantity="10", price="100")
    _direct_event(conn, event_type="SELL", account_id=acc_a, instrument_id=inst,
                  trade_date="2025-02-10", quantity="5", price="110")
    _direct_event(conn, event_type="BUY", account_id=acc_b, instrument_id=inst,
                  trade_date="2025-02-15", quantity="5", price="120")
    _direct_snapshot(conn, account_id=acc_a, instrument_id=inst, as_of="2025-01-31",
                     reported_units="10", source_kind="cas_cdsl")
    _direct_snapshot(conn, account_id=acc_b, instrument_id=inst, as_of="2025-02-28",
                     reported_units="5", source_kind="cas_cdsl")
    rows = compute_reconcile(load_ledger(conn), pan=PAN)
    assert len(rows) == 1
    row = rows[0]
    # Each statement agrees with the units on record at its own date, and the change in A
    # between them is its own recorded sale: distinct dates still match.
    assert row.status == "match"
    assert row.reported_units == Decimal("15")
    assert row.computed_units == Decimal("15")
    parts = {p.account_label.rsplit("· ", 1)[-1]: p for p in row.breakdown}
    assert parts["1208160011111111"].as_of == date(2025, 1, 31)
    assert parts["1208160011111111"].computed_units == Decimal("10")
    assert parts["1208160011111111"].reported_units == Decimal("10")
    assert parts["1208160022222222"].as_of == date(2025, 2, 28)
    assert parts["1208160022222222"].computed_units == Decimal("5")
    assert parts["1208160022222222"].reported_units == Decimal("5")
    assert "2025-01-31" in row.note and "2025-02-28" in row.note
    conn.close()

def test_reconcile_mixed_dates_does_not_hide_a_mismatch(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Primary', 1, ?)",
            (PAN, clock.today_ist().isoformat()),
        )
    inst = _direct_instrument(conn, "equity", HDFC, "HDFC Bank Ltd")
    acc_a = _direct_account(conn, "demat", "CDSL", "1208160011111111")
    acc_b = _direct_account(conn, "demat", "CDSL", "1208160022222222")
    _direct_event(conn, event_type="BUY", account_id=acc_a, instrument_id=inst,
                  trade_date="2025-01-10", quantity="10", price="100")
    _direct_event(conn, event_type="SELL", account_id=acc_a, instrument_id=inst,
                  trade_date="2025-02-10", quantity="5", price="110")
    _direct_event(conn, event_type="BUY", account_id=acc_b, instrument_id=inst,
                  trade_date="2025-02-15", quantity="5", price="120")
    _direct_snapshot(conn, account_id=acc_a, instrument_id=inst, as_of="2025-01-31",
                     reported_units="10")
    _direct_snapshot(conn, account_id=acc_b, instrument_id=inst, as_of="2025-02-28",
                     reported_units="7")
    rows = compute_reconcile(load_ledger(conn), pan=PAN)
    assert len(rows) == 1
    row = rows[0]
    assert row.status == "mismatch"
    assert row.reported_units == Decimal("17")
    assert row.computed_units == Decimal("15")
    assert row.diff_units == Decimal("-2")
    conn.close()

def test_reconcile_mixed_dates_with_unchanged_broker_units_matches(tmp_path: Path) -> None:
    """Review B finding 5: units bought through the broker are in the non-statement account."""
    cfg, conn = _setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Primary', 1, ?)",
            (PAN, clock.today_ist().isoformat()),
        )
    inst = _direct_instrument(conn, "equity", HDFC, "HDFC Bank Ltd")
    acc_a = _direct_account(conn, "demat", "CDSL", "1208160011111111")
    acc_b = _direct_account(conn, "demat", "CDSL", "1208160022222222")
    broker = _direct_account(conn, "broker", "Zerodha", "Z1")
    _direct_event(conn, event_type="BUY", account_id=broker, instrument_id=inst,
                  trade_date="2025-01-05", quantity="15", price="100")
    _direct_snapshot(conn, account_id=acc_a, instrument_id=inst, as_of="2025-03-31",
                     reported_units="10")
    _direct_snapshot(conn, account_id=acc_b, instrument_id=inst, as_of="2025-04-30",
                     reported_units="5")
    rows = compute_reconcile(load_ledger(conn), pan=PAN)
    assert len(rows) == 1 and rows[0].status == "match"
    assert rows[0].reported_units == Decimal("15")
    assert rows[0].computed_units == Decimal("15")
    conn.close()

def test_reconcile_mixed_dates_that_cannot_be_decided_are_not_match_or_mismatch(
    tmp_path: Path,
) -> None:
    cfg, conn = _setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Primary', 1, ?)",
            (PAN, clock.today_ist().isoformat()),
        )
    inst = _direct_instrument(conn, "equity", HDFC, "HDFC Bank Ltd")
    acc_a = _direct_account(conn, "demat", "CDSL", "1208160011111111")
    acc_b = _direct_account(conn, "demat", "CDSL", "1208160022222222")
    broker = _direct_account(conn, "broker", "Zerodha", "Z1")
    _direct_event(conn, event_type="BUY", account_id=broker, instrument_id=inst,
                  trade_date="2025-01-05", quantity="10", price="100")
    _direct_event(conn, event_type="SELL", account_id=broker, instrument_id=inst,
                  trade_date="2025-02-05", quantity="10", price="110")
    _direct_event(conn, event_type="BUY", account_id=broker, instrument_id=inst,
                  trade_date="2025-02-10", quantity="5", price="120")
    _direct_snapshot(conn, account_id=acc_a, instrument_id=inst, as_of="2025-01-31",
                     reported_units="10")
    _direct_snapshot(conn, account_id=acc_b, instrument_id=inst, as_of="2025-02-28",
                     reported_units="5")
    ledger = load_ledger(conn)
    rows = compute_reconcile(ledger, pan=PAN)
    assert len(rows) == 1
    row = rows[0]
    assert row.status == "can't compare"
    assert row.status not in ("match", "mismatch")
    assert "statements of the same date would settle it" in row.note
    assert {p.as_of for p in row.breakdown} == {date(2025, 1, 31), date(2025, 2, 28)}
    from chavanni.core.analytics.risk_notes import compute_risk_notes
    from chavanni.core.pans import pan_ids
    notes = compute_risk_notes(ledger, cfg, dismissed={}, pan_ids=pan_ids(conn))
    assert not any(n.note_key.startswith("reconcile:mismatches") for n in notes)
    conn.close()

def test_reconcile_mixed_dates_keeps_a_broker_double_count_visible(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Primary', 1, ?)",
            (PAN, clock.today_ist().isoformat()),
        )
    inst = _direct_instrument(conn, "equity", HDFC, "HDFC Bank Ltd")
    acc_a = _direct_account(conn, "demat", "CDSL", "1208160011111111")
    acc_b = _direct_account(conn, "demat", "CDSL", "1208160022222222")
    broker = _direct_account(conn, "broker", "Zerodha", "Z1")
    # Z buys 10 before both dates; A and B each also add a credit (double count).
    _direct_event(conn, event_type="BUY", account_id=broker, instrument_id=inst,
                  trade_date="2025-04-10", quantity="10", price="100")
    _direct_event(conn, event_type="BUY", account_id=acc_a, instrument_id=inst,
                  trade_date="2025-04-13", quantity="10", price="100")
    _direct_event(conn, event_type="BUY", account_id=acc_b, instrument_id=inst,
                  trade_date="2025-05-20", quantity="5", price="100")
    _direct_snapshot(conn, account_id=acc_a, instrument_id=inst, as_of="2025-04-30",
                     reported_units="10")
    _direct_snapshot(conn, account_id=acc_b, instrument_id=inst, as_of="2025-05-31",
                     reported_units="5")
    rows = compute_reconcile(load_ledger(conn), pan=PAN)
    assert len(rows) == 1
    assert rows[0].status == "mismatch"
    assert rows[0].reported_units == Decimal("15")
    assert rows[0].computed_units == Decimal("25")
    conn.close()

# --------------------------------------------------------------------------------------
# #79 comment: a group with no question must state the actual holdings change
# --------------------------------------------------------------------------------------

def test_depository_group_states_actual_change_without_a_question(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Primary', 1, ?)",
            (PAN, clock.today_ist().isoformat()),
        )
    inst = _direct_instrument(conn, "equity", INFY, "Infosys Ltd")
    acc = _direct_account(conn, "demat", "CDSL", "1208160012345678")
    _direct_event(
        conn,
        event_type="OPENING_LOT",
        account_id=acc,
        instrument_id=inst,
        trade_date="2025-01-01",
        quantity="100",
        detail={
            "demat_opening_balance": True,
            "cost_known": False,
            "acquired_known": False,
        },
        dedup_key="opening-1",
    )
    cdsl = (
        '"BO ID","1208160012345678"\n'
        '"PAN","ABCDE1234F"\n'
        '"Txn Date","Settlement ID","ISIN","Security Description","Debit/Credit",'
        '"Quantity","Current Balance","Counter Party BO ID","Description"\n'
        f'"02-02-2025","S1","{INFY}","INFOSYS LTD EQ","CR","10.000",'
        '"110.000","1208160000000000","Market Purchase"\n'
        '"ISIN","Security Description","Free Quantity","Locked Quantity","Pledged Quantity",'
        '"Earmarked Quantity","Total Holding Quantity","Market Value (INR)"\n'
        f'"{INFY}","INFOSYS LTD EQ","110.000","0.000","0.000","0.000","110.000","110000.00"\n'
    ).encode()
    before = _holdings(conn)
    prev = preview_import(conn, cdsl, "c.csv")
    group = next(g for g in prev.depository_groups if g.isin == INFY)
    assert group.add_units == group.skip_units == Decimal("10")
    assert not group.needs_answer
    assert "adds 10 units" in group.reason
    row = next(d for d in prev.diff_events if d.isin == INFY)
    assert "adds 10 units" in row.reason
    commit_import(conn, cfg, prev, cdsl)
    after = _holdings(conn)
    assert after[0][1] - before[0][1] == group.add_units == Decimal("10")
    conn.close()

# --------------------------------------------------------------------------------------
# #79 comment: linking/importing an opening balance must not depend on import order
# --------------------------------------------------------------------------------------

def _demat_cas_model() -> NSDLCASData:
    return NSDLCASData(
        statement_period=StatementPeriod(**{"from": "01-Mar-2026", "to": "31-Mar-2026"}),
        investor_info=InvestorInfo(
            name="Aarav Sharma",
            email="aarav@example.com",
            address="Bengaluru",
            mobile="9999999999",
        ),
        file_type=FileType.CDSL,
        accounts=[
            DematAccount(
                name="Zerodha Broking",
                type="CDSL Demat Account",
                dp_id="12081600",
                client_id="99998888",
                folios=1,
                balance=Decimal("17800"),
                owners=[DematOwner(name="Aarav Sharma", PAN=PAN)],
                equities=[
                    Equity(
                        name="HDFC Bank Ltd",
                        isin=HDFC,
                        num_shares=Decimal("10"),
                        price=Decimal("1780"),
                        value=Decimal("17800"),
                        symbol="HDFCBANK",
                        exchange="NSE",
                    )
                ],
                mutual_funds=[],
                bonds=[],
            )
        ],
    )

def test_demat_opening_balance_and_broker_trades_agree_in_either_order(tmp_path: Path) -> None:
    cas_raw = b"%PDF-1.4 made-up demat cas"
    broker_raw = (
        ZERODHA_HEADER.encode()
        + f"HDFCBANK,{HDFC},2026-01-10,NSE,EQ,buy,10,1650.00,Z1\n".encode()
    )
    outcomes = []
    for idx, order in enumerate(
        [("cas", "broker"), ("broker", "cas")],
    ):
        cfg, conn = _setup(tmp_path / f"order_{idx}")
        for kind in order:
            if kind == "cas":
                _import(conn, cfg, cas_raw, "demat.pdf", cas_model=_demat_cas_model())
            else:
                _import(conn, cfg, broker_raw, "z.csv", pan=PAN)
        ledger = load_ledger(conn)
        holdings = _holdings(conn)
        rec = sorted(
            (r.isin, r.as_of.isoformat(), r.status, r.reported_units, r.computed_units)
            for r in compute_reconcile(ledger, pan=PAN)
        )
        outcomes.append((holdings, rec))
        conn.close()
    assert outcomes[0] == outcomes[1]
    assert outcomes[0][0] == [(HDFC, Decimal("10"), Decimal("16500.00"), True)]
    assert all(row[2] == "match" for row in outcomes[0][1])

def test_undo_restores_opening_balance_after_broker_trade_in_either_order(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    cas_raw = b"%PDF-1.4 made-up demat cas"
    broker_raw = (
        ZERODHA_HEADER.encode()
        + f"HDFCBANK,{HDFC},2026-01-10,NSE,EQ,buy,10,1650.00,Z1\n".encode()
    )
    _import(conn, cfg, cas_raw, "demat.pdf", cas_model=_demat_cas_model())
    _, res = _import(conn, cfg, broker_raw, "z.csv", pan=PAN)
    assert _holdings(conn) == [(HDFC, Decimal("10"), Decimal("16500.00"), True)]
    reverse_import(conn, res.import_file_id)
    assert _holdings(conn) == [(HDFC, Decimal("10"), None, False)]
    assert all(r.status == "match" for r in compute_reconcile(load_ledger(conn), pan=PAN))
    conn.close()

# --------------------------------------------------------------------------------------
# #86: a second mutual-fund folio is a separate holding
# --------------------------------------------------------------------------------------

def _summary_cas_model(folio: str = "12345678/90") -> CASData:
    return CASData(
        statement_period=StatementPeriod(**{"from": "01-Apr-2025", "to": "31-Mar-2026"}),
        investor_info=InvestorInfo(
            name="Aarav Sharma",
            email="aarav@example.com",
            address="Bengaluru",
            mobile="9999999999",
        ),
        cas_type=CASFileType.SUMMARY,
        file_type=FileType.CAMS,
        folios=[
            Folio(
                folio=folio,
                amc="PPFAS Mutual Fund",
                name="Aarav Sharma",
                schemes=[
                    Scheme(
                        scheme="Parag Parikh Flexi Cap Fund - Direct Plan - Growth",
                        rta_code="PP001",
                        rta="CAMS",
                        isin=SUMMARY_ISIN,
                        amfi="122639",
                        open=Decimal("0"),
                        close=Decimal("100"),
                        close_calculated=Decimal("100"),
                        valuation=SchemeValuation(
                            date="31-Mar-2026",
                            nav=Decimal("88"),
                            cost=Decimal("8000"),
                            value=Decimal("8800"),
                        ),
                        transactions=[],
                    )
                ],
            )
        ],
    )

def test_summary_cas_for_a_second_folio_is_imported_first_and_after_undo(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    # First folio holds the same scheme (no demo data: demo imports cannot be undone by design).
    first_raw = b"%PDF-1.4 made-up first folio summary"
    _import(
        conn,
        cfg,
        first_raw,
        "first_summary.pdf",
        cas_model=_summary_cas_model(folio="10293847/01"),
    )
    raw = b"%PDF-1.4 made-up second folio summary"
    model = _summary_cas_model(folio="12345678/90")

    def preview_and_commit():
        with patch(
            "chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf",
            return_value=model,
        ):
            prev = preview_import(conn, raw, "summary.pdf")
            confirmations = {u.account_key: PAN for u in prev.unconfirmed_accounts}
            res = commit_import(conn, cfg, prev, raw, pan_confirmations=confirmations)
            return prev, res, confirmations

    before_holdings = _holdings(conn)
    before = {isin: units for isin, units, _cost, _known in before_holdings}
    prev1, res1, conf1 = preview_and_commit()
    assert (prev1.new_count, prev1.duplicate_count) == (1, 0)
    assert res1.inserted_events == 1
    after_first = _holdings(conn)
    by_isin = {isin: units for isin, units, _cost, _known in after_first}
    assert by_isin[SUMMARY_ISIN] == before[SUMMARY_ISIN] + Decimal("100")
    folios = conn.execute(
        "SELECT external_id FROM accounts WHERE kind = 'mf_folio' ORDER BY external_id"
    ).fetchall()
    assert [r[0] for r in folios] == ["10293847/01", "12345678/90"]
    rec1 = [
        r
        for r in compute_reconcile(load_ledger(conn), pan=PAN)
        if r.instrument_name.startswith("Parag Parikh Flexi Cap")
    ]
    assert len(rec1) == 2 and all(r.status == "match" for r in rec1)

    reverse_import(conn, res1.import_file_id)
    assert _holdings(conn) == before_holdings

    with patch(
        "chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf",
        return_value=model,
    ):
        prev2 = preview_import(conn, raw, "summary.pdf")
        confirmations2 = {u.account_key: PAN for u in prev2.unconfirmed_accounts} or conf1
        assert (prev2.new_count, prev2.duplicate_count) == (1, 0)
        res2 = commit_import(conn, cfg, prev2, raw, pan_confirmations=confirmations2)
    assert res2.inserted_events == 1
    assert _holdings(conn) == after_first
    rec2 = [
        r
        for r in compute_reconcile(load_ledger(conn), pan=PAN)
        if r.instrument_name.startswith("Parag Parikh Flexi Cap")
    ]
    assert len(rec2) == 2 and all(r.status == "match" for r in rec2)
    conn.close()

# --------------------------------------------------------------------------------------
# #79 (#110 follow-up): import order must not change holdings or Wealth Growth
# --------------------------------------------------------------------------------------

@pytest.mark.parametrize("seed", range(4))
def test_importing_the_same_files_in_every_order_gives_the_same_holdings_and_wealth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    monkeypatch.setattr(
        clock, "now_utc", lambda: datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    )
    rng = random.Random(62000 + seed)
    qty_a, px_a = rng.randint(2, 9), rng.randint(80, 140)
    qty_b, px_b = rng.randint(3, 12), rng.randint(160, 240)
    day = f"2025-04-{rng.randint(10, 20)}"
    files = {
        "a": (
            CHAV_HEADER
            + f"TESTBROKER-A,{PAN},equity,{HDFC},HDFCBANK,HDFC Bank Ltd,BUY,{day},"
            f"{qty_a},{px_a},{qty_a * px_a},0\n"
        ).encode(),
        "b": (
            CHAV_HEADER
            + f"TESTBROKER-B,{PAN},equity,{HDFC},HDFCBANK,HDFC Bank Ltd,BUY,{day},"
            f"{qty_b},{px_b},{qty_b * px_b},0\n"
        ).encode(),
        "c": (
            CHAV_HEADER
            + f"TESTBROKER-A,{PAN},equity,{INFY},INFY,Infosys Ltd,BUY,2025-05-02,"
            "5,50,250,0\n"
        ).encode(),
    }
    expected_px = Decimal(qty_a * px_a + qty_b * px_b) / Decimal(qty_a + qty_b)
    outcomes = []
    for idx, order in enumerate(itertools.permutations(files)):
        cfg, conn = _setup(tmp_path / f"perm_{seed}_{idx}")
        for key in order:
            _import(conn, cfg, files[key], f"{key}.csv")
        ledger = load_ledger(conn)
        rep = replay_lots(ledger)
        holdings = sorted(
            (h.isin or "", h.units, h.cost_basis, h.cost_known)
            for h in compute_holdings(ledger, rep, pan=PAN)
        )
        hdfc_id = int(conn.execute("SELECT id FROM instruments WHERE isin = ?", (HDFC,)).fetchone()[0])
        pt = price_on(ledger, hdfc_id, date(2025, 5, 1), pan=PAN)
        assert pt is not None and pt.price == expected_px
        twr = twr_and_series(
            ledger, date(2025, 4, 1), date(2026, 12, 10), pan=PAN, bucket="all"
        )
        series = [(p.as_of.isoformat(), str(p.portfolio_value), str(p.twr_pct)) for p in twr.points]
        outcomes.append((holdings, str(twr.twr_pct), series))
        conn.close()
    assert all(outcome == outcomes[0] for outcome in outcomes[1:])
    by_isin = {isin: units for isin, units, _cost, _known in outcomes[0][0]}
    assert by_isin[HDFC] == Decimal(qty_a + qty_b)
    assert by_isin[INFY] == Decimal("5")

# --------------------------------------------------------------------------------------
# Review fixes: statement balances are facts for a date; replay works out what is new
# --------------------------------------------------------------------------------------

def _demat_cas_model_at(
    statement_date: str,
    accounts: list[tuple[str, list[tuple[str, str, int, str]]]],
) -> NSDLCASData:
    demat_accounts = []
    for client_id, holdings in accounts:
        equities = [
            Equity(
                name=name,
                isin=isin,
                num_shares=Decimal(str(qty)),
                price=Decimal(price),
                value=Decimal(qty) * Decimal(price),
                symbol=name.split()[0],
                exchange="NSE",
            )
            for isin, name, qty, price in holdings
        ]
        demat_accounts.append(
            DematAccount(
                name="Zerodha Broking",
                type="CDSL Demat Account",
                dp_id="12081600",
                client_id=client_id,
                folios=1,
                balance=sum((e.value for e in equities), Decimal("0")),
                owners=[DematOwner(name="Aarav Sharma", PAN=PAN)],
                equities=equities,
                mutual_funds=[],
                bonds=[],
            )
        )
    return NSDLCASData(
        statement_period=StatementPeriod(**{"from": "2025-01-01", "to": statement_date}),
        investor_info=InvestorInfo(
            name="Aarav Sharma",
            email="aarav@example.com",
            address="Bengaluru",
            mobile="9999999999",
        ),
        file_type=FileType.CDSL,
        accounts=demat_accounts,
    )

def _demat_cas_mf_no_folio(statement_date: str, units: int = 100, folio: str = "") -> NSDLCASData:
    return NSDLCASData(
        statement_period=StatementPeriod(**{"from": "2025-01-01", "to": statement_date}),
        investor_info=InvestorInfo(
            name="Aarav Sharma",
            email="aarav@example.com",
            address="Bengaluru",
            mobile="9999999999",
        ),
        file_type=FileType.CDSL,
        accounts=[
            DematAccount(
                name="Mutual Fund Folio",
                type="MUTUAL FUND FOLIO",
                dp_id="",
                client_id="",
                folios=1,
                balance=Decimal(units) * Decimal("88"),
                owners=[DematOwner(name="Aarav Sharma", PAN=PAN)],
                equities=[],
                mutual_funds=[
                    MutualFund(
                        name="Parag Parikh Flexi Cap Fund - Direct Plan - Growth",
                        isin=SUMMARY_ISIN,
                        amfi="122639",
                        type="Equity Scheme",
                        balance=Decimal(units),
                        nav=Decimal("88"),
                        value=Decimal(units) * Decimal("88"),
                        folio=folio or None,
                    )
                ],
                bonds=[],
            )
        ],
    )

def _summary_cas_model_args(
    folio: str, close: int = 100, valuation_date: str = "31-Mar-2026", cost: int = 8000
) -> CASData:
    return CASData(
        statement_period=StatementPeriod(**{"from": "01-Apr-2025", "to": "31-Mar-2026"}),
        investor_info=InvestorInfo(
            name="Aarav Sharma",
            email="aarav@example.com",
            address="Bengaluru",
            mobile="9999999999",
        ),
        cas_type=CASFileType.SUMMARY,
        file_type=FileType.CAMS,
        folios=[
            Folio(
                folio=folio,
                amc="PPFAS Mutual Fund",
                name="Aarav Sharma",
                schemes=[
                    Scheme(
                        scheme="Parag Parikh Flexi Cap Fund - Direct Plan - Growth",
                        rta_code="PP001",
                        rta="CAMS",
                        isin=SUMMARY_ISIN,
                        amfi="122639",
                        open=Decimal("0"),
                        close=Decimal(close),
                        close_calculated=Decimal(close),
                        valuation=SchemeValuation(
                            date=valuation_date,
                            nav=Decimal("88"),
                            cost=Decimal(cost),
                            value=Decimal(close) * Decimal("88"),
                        ),
                        transactions=[],
                    )
                ],
            )
        ],
    )

def _cdsl_credit_file(
    bo: str, day: str, qty: int, narration: str, *, isin: str = HDFC, name: str = "HDFC BANK LTD"
) -> bytes:
    return (
        f'"BO ID","{bo}"\n'
        f'"PAN","{PAN}"\n'
        '"Txn Date","Settlement ID","ISIN","Security Description","Debit/Credit",'
        '"Quantity","Current Balance","Counter Party BO ID","Description"\n'
        f'"{day}","S1","{isin}","{name} EQ","CR","{qty}.000","{qty}.000",'
        f'"1208160000000000","{narration}"\n'
        '"ISIN","Security Description","Free Quantity","Locked Quantity","Pledged Quantity",'
        '"Earmarked Quantity","Total Holding Quantity","Market Value (INR)"\n'
        f'"{isin}","{name} EQ","{qty}.000","0.000","0.000","0.000","{qty}.000","1000.00"\n'
    ).encode()

def _zerodha_file(rows: list[tuple[str, str, str, str, str, str]]) -> bytes:
    return ZERODHA_HEADER.encode() + b"".join(
        f"{sym},{isin},{day},NSE,EQ,{side},{qty},{price},{tid}\n".encode()
        for sym, isin, day, side, qty, price, tid in rows
    )

def _dividend_file() -> bytes:
    return (
        CHAV_HEADER
        + f"TESTBROKER,{PAN},equity,{HDFC},HDFCBANK,HDFC Bank Ltd,DIVIDEND,2025-04-10,"
        "0,5,500,0\n"
    ).encode()

def _units_of(conn, isin: str = HDFC, *, as_of: date | None = None) -> Decimal:
    ledger = load_ledger(conn, as_of=as_of)
    holdings = compute_holdings(ledger, replay_lots(ledger), pan=PAN)
    return next((h.units for h in holdings if h.isin == isin), Decimal("0"))

def _import_specs(cfg, conn, specs, tmp_path: Path) -> None:
    for idx, spec in enumerate(specs):
        _import(
            conn,
            cfg,
            spec["raw"],
            spec.get("name", f"file{idx}"),
            cas_model=spec.get("cas"),
            resolutions=spec.get("resolutions"),
        )

def test_statement_balance_units_are_the_same_in_every_import_order(tmp_path: Path) -> None:
    """Review A and B expected table, hand-worked first: units after importing in every order."""
    cas_31_100 = _demat_cas_model_at("2025-03-31", [("AAAA1111", [(HDFC, "HDFC Bank Ltd", 100, "100")])])
    cas_31_a10_b20 = _demat_cas_model_at(
        "2025-03-31",
        [
            ("AAAA1111", [(HDFC, "HDFC Bank Ltd", 10, "100")]),
            ("BBBB2222", [(HDFC, "HDFC Bank Ltd", 20, "100")]),
        ],
    )
    cas_a10 = _demat_cas_model_at("2025-03-31", [("AAAA1111", [(HDFC, "HDFC Bank Ltd", 10, "100")])])
    cas_b20 = _demat_cas_model_at("2025-03-31", [("BBBB2222", [(HDFC, "HDFC Bank Ltd", 20, "100")])])
    cas_mar = _demat_cas_model_at("2025-03-31", [("AAAA1111", [(HDFC, "HDFC Bank Ltd", 100, "100")])])
    cas_jun = _demat_cas_model_at("2025-06-30", [("AAAA1111", [(HDFC, "HDFC Bank Ltd", 120, "100")])])

    def spec(raw: bytes, name: str, cas=None) -> dict:
        return {"raw": raw, "name": name, "cas": cas}

    cases: list[tuple[str, list[dict], Decimal, dict[date, Decimal] | None]] = [
        (
            "opening 100 then off-market credit 5 on 10 Apr",
            [
                spec(b"%PDF-1.4 cas-a", "cas-a.pdf", cas_31_100),
                spec(_cdsl_credit_file("1208160022222222", "10-04-2025", 5, "Off-Market Transfer"), "b.csv"),
            ],
            Decimal("105"),
            None,
        ),
        (
            "opening 10 then broker buys 5 on 10 Apr",
            [
                spec(b"%PDF-1.4 cas-a10", "cas-a10.pdf", cas_a10),
                spec(_zerodha_file([("HDFCBANK", HDFC, "2025-04-10", "buy", "5", "100.00", "Z1")]), "z.csv"),
            ],
            Decimal("15"),
            None,
        ),
        (
            "A10 B20 in one CAS and Z buys 10 before D (unlinked)",
            [
                spec(b"%PDF-1.4 cas-ab", "cas-ab.pdf", cas_31_a10_b20),
                spec(_zerodha_file([("HDFCBANK", HDFC, "2025-03-10", "buy", "10", "100.00", "Z1")]), "z.csv"),
            ],
            Decimal("30"),
            None,
        ),
        (
            "opening 100 at 31 Mar and Z buys 5 on 10 Mar",
            [
                spec(b"%PDF-1.4 cas-mar", "cas-mar.pdf", cas_mar),
                spec(_zerodha_file([("HDFCBANK", HDFC, "2025-03-10", "buy", "5", "100.00", "Z1")]), "z.csv"),
            ],
            Decimal("100"),
            None,
        ),
        (
            "opening 100 at 31 Mar and Z buys 5 on 31 Mar",
            [
                spec(b"%PDF-1.4 cas-mar2", "cas-mar2.pdf", cas_mar),
                spec(_zerodha_file([("HDFCBANK", HDFC, "2025-03-31", "buy", "5", "100.00", "Z1")]), "z.csv"),
            ],
            Decimal("105"),
            None,
        ),
        (
            "A10 and B20 in separate CAS files same date",
            [
                spec(b"%PDF-1.4 cas-a10x", "cas-a10x.pdf", cas_a10),
                spec(b"%PDF-1.4 cas-b20", "cas-b20.pdf", cas_b20),
            ],
            Decimal("30"),
            None,
        ),
        (
            "opening 100 at 31 Mar and Z sells 10 on 10 May",
            [
                spec(b"%PDF-1.4 cas-mar3", "cas-mar3.pdf", cas_mar),
                spec(_zerodha_file([("HDFCBANK", HDFC, "2025-05-10", "sell", "10", "120.00", "Z1")]), "z.csv"),
            ],
            Decimal("90"),
            None,
        ),
        (
            "opening 100 at 31 Mar and a dividend",
            [
                spec(b"%PDF-1.4 cas-mar4", "cas-mar4.pdf", cas_mar),
                spec(_dividend_file(), "div.csv"),
            ],
            Decimal("100"),
            None,
        ),
        (
            "opening 100 at 31 Mar and Z buys and sells 10 in January",
            [
                spec(b"%PDF-1.4 cas-mar5", "cas-mar5.pdf", cas_mar),
                spec(
                    _zerodha_file(
                        [
                            ("HDFCBANK", HDFC, "2025-01-10", "buy", "10", "100.00", "Z1"),
                            ("HDFCBANK", HDFC, "2025-01-20", "sell", "10", "110.00", "Z2"),
                        ]
                    ),
                    "z.csv",
                ),
            ],
            Decimal("100"),
            None,
        ),
        (
            "folio 12345678/90 with 100 and demat CAS 100 with no folio number",
            [
                spec(b"%PDF-1.4 folio-num", "folio-num.pdf", _summary_cas_model_args("12345678/90")),
                spec(
                    b"%PDF-1.4 demat-mf-no-folio",
                    "demat-mf.pdf",
                    _demat_cas_mf_no_folio("2026-03-31", 100),
                ),
            ],
            Decimal("100"),
            None,
        ),
        (
            "folio 12345678/90 with 100 and a different number without a suffix 1234567890",
            [
                spec(b"%PDF-1.4 folio-num2", "folio-num2.pdf", _summary_cas_model_args("12345678/90")),
                spec(
                    b"%PDF-1.4 demat-mf-folio",
                    "demat-mf2.pdf",
                    _demat_cas_mf_no_folio("2026-03-31", 100, folio="1234567890"),
                ),
            ],
            Decimal("200"),
            None,
        ),
        (
            "same account balance 100 at 31 Mar then 120 at 30 Jun",
            [
                spec(b"%PDF-1.4 cas-mar6", "cas-mar6.pdf", cas_mar),
                spec(b"%PDF-1.4 cas-jun", "cas-jun.pdf", cas_jun),
            ],
            Decimal("120"),
            {date(2025, 3, 31): Decimal("100"), date(2025, 6, 30): Decimal("120")},
        ),
        (
            "two demat balances 30 and 40 at 31 Mar with a shared broker buy of 50",
            [
                spec(b"%PDF-1.4 cas-a30", "cas-a30.pdf", _demat_cas_model_at("2025-03-31", [("AAAA1111", [(HDFC, "HDFC Bank Ltd", 30, "100")])])),
                spec(b"%PDF-1.4 cas-b40", "cas-b40.pdf", _demat_cas_model_at("2025-03-31", [("BBBB2222", [(HDFC, "HDFC Bank Ltd", 40, "100")])])),
                spec(_zerodha_file([("HDFCBANK", HDFC, "2025-03-10", "buy", "50", "100.00", "Z1")]), "z.csv"),
            ],
            Decimal("70"),
            None,
        ),
    ]

    for case_idx, (label, specs, expected, by_date) in enumerate(cases):
        for order_idx, order in enumerate(itertools.permutations(specs)):
            cfg, conn = _setup(tmp_path / f"case_{case_idx}_{order_idx}")
            _import_specs(cfg, conn, order, tmp_path)
            isin = SUMMARY_ISIN if "folio" in label else HDFC
            assert _units_of(conn, isin) == expected, (label, [s["name"] for s in order])
            if by_date:
                for day, units in by_date.items():
                    assert _units_of(conn, isin, as_of=day) == units, (label, day)
            conn.close()

def test_linked_broker_trades_explain_only_their_own_demat_balance(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    cas = _demat_cas_model_at(
        "2025-03-31",
        [
            ("AAAA1111", [(HDFC, "HDFC Bank Ltd", 10, "100")]),
            ("BBBB2222", [(HDFC, "HDFC Bank Ltd", 20, "100")]),
        ],
    )
    _import(conn, cfg, b"%PDF-1.4 linked-cas", "cas.pdf", cas_model=cas)
    acc_a = conn.execute(
        "SELECT id FROM accounts WHERE external_id = '12081600AAAA1111'"
    ).fetchone()[0]
    broker = _zerodha_file([("HDFCBANK", HDFC, "2025-03-10", "buy", "10", "100.00", "Z1")])
    probe = preview_import(conn, broker, "z.csv")
    key = probe.unconfirmed_accounts[0].account_key
    overrides = {key: int(acc_a)}
    prev = preview_import(conn, broker, "z.csv", account_overrides=overrides)
    commit_import(conn, cfg, prev, broker, account_overrides=overrides)
    assert _units_of(conn, HDFC) == Decimal("30")
    conn.close()

# --------------------------------------------------------------------------------------
# Review fixes: DPC9 layout, damaged 02, counterparty ID, unclear narration
# --------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("name", "remark", "kind"),
    [
        ("INFOSYS LTD", "Off-Market Transfer", "off_market"),
        ("TCS LTD", "Market Sale", "market"),
        ("HDFC BANK LTD", "Inter Depository Transfer In", "off_market"),
    ],
)
def test_dpc9_short_name_longer_remark_is_not_swapped(
    name: str, remark: str, kind: str
) -> None:
    isin = INFY
    raw = (
        "01~1208160012345678~ABCDE1234F~30112026\n"
        f"04~TXN9001~1208160012345678~{isin}~{name}~CR~24112026~5.000~2950.50~{remark}\n"
    ).encode()
    parsed = parse_cdsl_dpc9(raw)
    assert len(parsed.events) == 1
    ev = parsed.events[0]
    assert parsed.instruments[isin].name == name
    assert ev.detail.get("narration") == remark
    assert classify_narration(ev.detail) == kind

def test_dpc9_short_name_bonus_remark_is_classified_as_bonus() -> None:
    raw = (
        "01~1208160012345678~ABCDE1234F~30112026\n"
        f"04~TXN9002~1208160012345678~{INFY}~INFOSYS LTD~CR~24112026~5.000~0.00~Bonus Issue 1:1\n"
    ).encode()
    parsed = parse_cdsl_dpc9(raw)
    assert len(parsed.events) == 1
    ev = parsed.events[0]
    assert parsed.instruments[INFY].name == "INFOSYS LTD"
    assert ev.detail.get("narration") == "Bonus Issue 1:1"
    assert is_bonus_credit(ev.detail)
    assert ev.detail.get("cost_known") is True and ev.detail.get("acquired_known") is True
    assert classify_narration(ev.detail) == "off_market"

def test_dpc9_short_name_off_market_credit_asks_instead_of_settling(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _import(
        conn,
        cfg,
        _zerodha_file([("HDFCBANK", HDFC, "2025-11-20", "buy", "10", "100.00", "B1")]),
        "tb.csv",
    )
    dpc9 = (
        "01~1208160012345678~ABCDE1234F~30112025\n"
        f"04~TXN9001~1208160012345678~{HDFC}~HDFC BANK LTD~CR~23112025~10.000~100.00~Off-Market Transfer\n"
    ).encode()
    prev = preview_import(conn, dpc9, "u.dpc9")
    row = prev.diff_events[0]
    assert row.status == "question"
    assert row.question_kind == "credit"
    group = next(g for g in prev.depository_groups if g.isin == HDFC)
    assert group.needs_answer
    before = _units_of(conn, HDFC)
    commit_import(
        conn,
        cfg,
        prev,
        dpc9,
        pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
        depository_answers={group.group_key: "add"},
    )
    assert _units_of(conn, HDFC) == before + Decimal("10")
    conn.close()

def test_later_broker_trade_before_statement_shows_opening_balance_removal(
    tmp_path: Path,
) -> None:
    cfg, conn = _setup(tmp_path)
    cas = _demat_cas_model_at(
        "2025-03-31", [("AAAA1111", [(HDFC, "HDFC Bank Ltd", 100, "100")])]
    )
    _import(conn, cfg, b"%PDF-1.4 cas-before", "cas.pdf", cas_model=cas)
    assert _units_of(conn, HDFC) == Decimal("100")
    z = _zerodha_file([("HDFCBANK", HDFC, "2025-03-10", "buy", "5", "100.00", "Z1")])
    prev = preview_import(conn, z, "z.csv")
    assert any(
        "Opening balance" in w and "removes 5 units" in w for w in prev.warnings
    ), prev.warnings
    assert not any("changes holdings" in w.lower() for w in prev.warnings)
    commit_import(
        conn,
        cfg,
        prev,
        z,
        pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
    )
    assert _units_of(conn, HDFC) == Decimal("100")
    ledger = load_ledger(conn)
    opening = next(e for e in ledger.events if e.event_type == "OPENING_LOT")
    assert (opening.quantity, opening.statement_units, opening.statement_explained) == (
        Decimal("95"), Decimal("100"), Decimal("5")
    )
    conn.close()

def test_dpc9_unreadable_02_line_skips_rows_under_it(tmp_path: Path) -> None:
    raw = (
        b"01~1208160012345678~ABCDE1234F~30112026\n"
        b"02~INE040A01034~HDFC BANK LTD~S1~0~EQ\n"
        b"04~24112026~Market Purchase~C~20.000~20.000~S1~CS1~12345678~DIS1\n"
        b"02~INE009A0102~INFOSYS LTD~S2~0~EQ\n"
        b"04~25112026~Market Purchase~C~7.000~7.000~S2~CS2~12345678~DIS2\n"
    )
    parsed = parse_cdsl_dpc9(raw)
    assert [ev.instrument_key for ev in parsed.events] == [HDFC]
    assert parsed.events[0].quantity == Decimal("20.000")
    assert any("can't be read" in w for w in parsed.warnings)
    assert "INFY" not in parsed.instruments

def test_dpc9_counterparty_bo_id_in_04_never_changes_account() -> None:
    raw = (
        b"01~1208160012345678~ABCDE1234F~30112026\n"
        b"02~INE009A01021~INFOSYS LTD~S1~0~EQ\n"
        b"04~24112026~Market Purchase~C~5.000~5.000~S1~1208160099999999~12345678~DIS1\n"
    )
    parsed = parse_cdsl_dpc9(raw)
    assert len(parsed.events) == 1
    assert [a.external_id for a in parsed.accounts] == ["1208160012345678"]
    assert parsed.events[0].account_key == "demat:CDSL:1208160012345678"

def test_dpc9_unclear_text_asks_instead_of_settling_silently(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _import(
        conn,
        cfg,
        _zerodha_file([("INFY", INFY, "2025-04-10", "buy", "5", "100.00", "B1")]),
        "tb.csv",
    )
    dpc9 = (
        "01~1208160012345678~ABCDE1234F~30112026\n"
        f"04~TXN9001~1208160012345678~{INFY}~INFOSYS LTD~CR~11042025~5.000~100.00~Some note\n"
    ).encode()
    prev = preview_import(conn, dpc9, "u.dpc9")
    row = prev.diff_events[0]
    assert row.status == "question"
    assert row.question_kind == "credit"
    conn.close()

def test_fallback_price_ignores_dividends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "now_utc", lambda: datetime(2026, 12, 10, 6, 0, tzinfo=UTC))
    from chavanni.core.analytics.returns import _portfolio_values_on_dates

    outcomes = []
    for idx, order in enumerate(
        [
            [
                _zerodha_file([("HDFCBANK", HDFC, "2025-04-10", "buy", "10", "100.00", "B1")]),
                _dividend_file(),
            ],
            [
                _dividend_file(),
                _zerodha_file([("HDFCBANK", HDFC, "2025-04-10", "buy", "10", "100.00", "B1")]),
            ],
        ]
    ):
        cfg, conn = _setup(tmp_path / f"div_{idx}")
        _import_specs(cfg, conn, [{"raw": b, "name": f"f{i}.csv"} for i, b in enumerate(order)], tmp_path)
        ledger = load_ledger(conn)
        values = _portfolio_values_on_dates(ledger, [date(2025, 5, 1)])
        outcomes.append(values[0][0])
        conn.close()
    assert outcomes == [Decimal("1000.00"), Decimal("1000.00")]

def test_preview_stated_change_equals_actual_holdings_change_random(tmp_path: Path) -> None:
    """Review A/B: every add and skip states the real holdings change for random cases."""
    import random

    from chavanni.core.ingest.depository import qty_text

    def delta_words(change: Decimal) -> str:
        if change > 0:
            return f"adds {qty_text(change)} units"
        if change < 0:
            return f"removes {qty_text(abs(change))} units"
        return "leaves holdings unchanged"

    rng = random.Random(79086)
    for case in range(18):
        opening_day = rng.choice(["2025-03-31", "2025-04-30"])
        a_units = rng.choice([0, 10, 25, 100])
        b_units = rng.choice([0, 0, 20])
        cas_holdings_a: list[tuple[str, str, int, str]] = []
        if a_units:
            cas_holdings_a.append((HDFC, "HDFC Bank Ltd", a_units, "100"))
        accounts = [("AAAA1111", cas_holdings_a)]
        if b_units:
            accounts.append(("BBBB2222", [(HDFC, "HDFC Bank Ltd", b_units, "100")]))
        broker_rows: list[tuple[str, str, str, str, str, str, str]] = []
        broker_days: list[tuple[str, int, str]] = []
        pattern = rng.choice(["none", "buy_before", "buy_after", "buy_sell"])
        if pattern == "buy_before":
            q = rng.choice([5, 10, 15])
            broker_rows.append(("HDFCBANK", HDFC, "2025-03-10", "buy", str(q), "100.00", "B1"))
            broker_days.append(("2025-03-10", q, "buy"))
        elif pattern == "buy_after":
            q = rng.choice([5, 10])
            broker_rows.append(("HDFCBANK", HDFC, "2025-04-10", "buy", str(q), "100.00", "B1"))
            broker_days.append(("2025-04-10", q, "buy"))
        elif pattern == "buy_sell":
            broker_rows.append(("HDFCBANK", HDFC, "2025-03-10", "buy", "10", "100.00", "B1"))
            broker_rows.append(("HDFCBANK", HDFC, "2025-04-10", "sell", "4", "110.00", "S1"))
            broker_days.append(("2025-03-10", 10, "buy"))
            broker_days.append(("2025-04-10", 4, "sell"))

        txn_rows: list[tuple[str, str, str, str, str]] = []
        settle_ids: list[str] = []
        # Market purchase/sale rows settle broker days when present.
        for bday, bqty, side in broker_days:
            if rng.random() < 0.5:
                # find a date within 5 days after bday
                base = date.fromisoformat(bday)
                sday = (base + timedelta(days=rng.choice([1, 2, 4]))).strftime("%d-%m-%Y")
                if side == "buy":
                    txn_rows.append((sday, HDFC, "CR", str(bqty), "Market Purchase"))
                else:
                    txn_rows.append((sday, HDFC, "DR", str(bqty), "Market Sale"))
                settle_ids.append(f"ST{len(txn_rows)}")
        # Add random off-market credit/debit or bonus.
        extra_kind = rng.choice(["none", "credit", "debit", "bonus"])
        if extra_kind != "none":
            q = rng.choice([2, 3, 5])
            day = rng.choice(["2025-04-15", "2025-05-02", "2025-03-20"])
            if extra_kind == "credit":
                txn_rows.append((day, HDFC, "CR", str(q), "Off-Market Transfer"))
            elif extra_kind == "debit":
                txn_rows.append((day, HDFC, "DR", str(q), "Off-Market Transfer"))
            else:
                txn_rows.append((day, HDFC, "CR", str(q), "Bonus Issue 1:1"))
            settle_ids.append("")
        if not txn_rows:
            txn_rows.append(("2025-04-15", HDFC, "CR", "1", "Off-Market Transfer"))
            settle_ids.append("")

        def make_cdsl(rows: list[tuple[str, str, str, str, str]], sids: list[str]) -> bytes:
            lines = [
                f'"BO ID","1208160012345678"\n"PAN","{PAN}"\n',
                '"Txn Date","Settlement ID","ISIN","Security Description","Debit/Credit",'
                '"Quantity","Current Balance","Counter Party BO ID","Description"\n',
            ]
            for i, (day, isin, side, qty, narration) in enumerate(rows):
                lines.append(
                    f'"{day}","{sids[i]}","{isin}","HDFC BANK LTD EQ","{side}","{qty}.000",'
                    f'"0","1208160000000000","{narration}"\n'
                )
            return "".join(lines).encode()

        cdsl_raw = make_cdsl(txn_rows, settle_ids)
        cas = (
            _demat_cas_model_at(opening_day, accounts)
            if accounts[0][1]
            else None
        )
        # If A has 0 units but B has units, still use a CAS with both accounts.
        if cas is None and b_units:
            cas = _demat_cas_model_at(opening_day, accounts)
        zerodha_raw = (
            ZERODHA_HEADER.encode()
            + b"".join(
                f"{sym},{isin},{day},NSE,EQ,{side},{qty},{price},{tid}\n".encode()
                for sym, isin, day, side, qty, price, tid in broker_rows
            )
            if broker_rows
            else None
        )

        previews = []
        changes: dict[str, Decimal] = {}
        for ans in ("add", "skip"):
            run_dir = tmp_path / f"rand_{case}_{ans}"
            cfg, conn = _setup(run_dir)
            if cas is not None:
                _import(conn, cfg, b"%PDF-1.4 cas-rand", "cas.pdf", cas_model=cas)
            if zerodha_raw is not None:
                _import(conn, cfg, zerodha_raw, "z.csv")
            before = _units_of(conn, HDFC)
            prev = preview_import(conn, cdsl_raw, "c.csv")
            group = next(g for g in prev.depository_groups if g.isin == HDFC)
            expected = group.add_units if ans == "add" else group.skip_units
            previews.append((ans, group, prev, expected))
            answers = {group.group_key: ans} if group.needs_answer else {}
            commit_import(
                conn,
                cfg,
                prev,
                cdsl_raw,
                pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
                depository_answers=answers,
            )
            after = _units_of(conn, HDFC)
            changes[ans] = after - before
            assert changes[ans] == expected, (
                case, ans, pattern, extra_kind, opening_day, a_units, b_units, broker_rows, txn_rows
            )
            phrases = [delta_words(expected)]
            if expected == 0:
                phrases.append("Holdings unchanged")
            assert any(p in group.reason for p in phrases), (case, ans, phrases, group.reason)
            hdfc_rows = [d for d in prev.diff_events if d.isin == HDFC and d.status != "duplicate"]
            if hdfc_rows:
                assert any(any(p in d.reason for p in phrases) for d in hdfc_rows), (
                    case, ans, phrases, [d.reason for d in hdfc_rows]
                )
            conn.close()
def _insert_bonus_action(conn, isin: str, ex: str, record: str | None = None) -> None:
    inst_id = conn.execute("SELECT id FROM instruments WHERE isin = ?", (isin,)).fetchone()
    if inst_id is None:
        inst_id = _direct_instrument(conn, "equity", isin, "HDFC Bank Ltd")
    else:
        inst_id = int(inst_id[0])
    with write_tx(conn):
        conn.execute(
            """
            INSERT INTO corporate_actions (
                instrument_id, action_kind, ex_date, record_date, allotment_date,
                ratio_num, ratio_den, source, created_at
            ) VALUES (?, 'BONUS', ?, ?, NULL, 1, 1, 'manual', '2025-01-01')
            """,
            (inst_id, ex, record),
        )

def _lot_snapshot(conn) -> tuple[list[tuple[object, ...]], list[tuple[object, ...]]]:
    from chavanni.core.tax.gains import realized_gains

    ledger = load_ledger(conn)
    rep = replay_lots(ledger)
    lots = sorted(
        (
            ledger.accounts[lot.account_id].institution,
            ledger.accounts[lot.account_id].external_id,
            ledger.instruments[lot.instrument_id].isin,
            lot.event_type,
            str(lot.remaining_units),
            str(lot.remaining_cost),
            str(lot.bonus_stripping_adjustment),
            lot.cost_known,
            lot.acquired_known,
            str(lot.acq_date),
            lot.bonus_action_id is not None,
            lot.bonus_stripping_note or "",
        )
        for lot in rep.open_lots
        if lot.instrument_id in ledger.instruments
        and ledger.instruments[lot.instrument_id].isin == HDFC
    )
    gains = realized_gains(ledger, "2025-26", PAN)
    rows = sorted(
        (
            r.sell_date.isoformat(),
            ledger.accounts[r.account_id].institution,
            ledger.accounts[r.account_id].external_id,
            str(r.units),
            str(r.actual_cost),
            str(r.gain),
            str(r.bonus_stripping_loss_ignored),
            str(r.bonus_stripping_cost_adjustment),
            str(r.bonus_stripping_unallocated_loss),
            r.rule_note or "",
        )
        for r in gains.rows
        if r.instrument_id in ledger.instruments
        and ledger.instruments[r.instrument_id].isin == HDFC
    )
    return lots, rows

@pytest.mark.parametrize(
    ("opening_day", "expected_units", "expected_adj_by_ext"),
    [
        ("2025-05-31", Decimal("200"), {"ZERODHA-PRIMARY": Decimal("3333.33"), "12081600AAAA1111": Decimal("1666.67")}),
        ("2025-07-01", Decimal("100"), {"ZERODHA-PRIMARY": Decimal("10000")}),
        ("2025-06-01", Decimal("100"), {"ZERODHA-PRIMARY": Decimal("10000")}),
    ],
)
def test_opening_balance_and_bonus_stripping_are_import_order_independent(
    tmp_path: Path,
    opening_day: str,
    expected_units: Decimal,
    expected_adj_by_ext: dict[str, Decimal],
) -> None:
    cas = _demat_cas_model_at(
        opening_day, [("AAAA1111", [(HDFC, "HDFC Bank Ltd", 150, "100")])]
    )
    buy = _zerodha_file([("HDFCBANK", HDFC, "2025-05-10", "buy", "100", "200.00", "B1")])
    sell = _zerodha_file([("HDFCBANK", HDFC, "2025-07-01", "sell", "100", "100.00", "S1")])
    specs = [
        {"raw": f"%PDF-1.4 opening-bonus-{opening_day}".encode(), "name": "cas.pdf", "cas": cas},
        {"raw": buy, "name": "buy.csv"},
        {"raw": sell, "name": "sell.csv"},
    ]
    expected_signature = None
    for idx, order in enumerate(itertools.permutations(specs)):
        cfg, conn = _setup(tmp_path / f"op_{opening_day}_{idx}")
        _insert_bonus_action(conn, HDFC, ex="2025-06-01", record="2025-06-01")
        _import_specs(cfg, conn, order, tmp_path)
        ledger = load_ledger(conn)
        units = next(
            (h.units for h in compute_holdings(ledger, replay_lots(ledger), pan=PAN) if h.isin == HDFC),
            Decimal("0"),
        )
        assert units == expected_units, (opening_day, [s["name"] for s in order])
        lots, rows = _lot_snapshot(conn)
        by_ext: dict[str, Decimal] = {}
        for lot in lots:
            if lot[3] == "BONUS":
                by_ext[lot[1]] = by_ext.get(lot[1], Decimal("0")) + Decimal(lot[6])
        assert by_ext == expected_adj_by_ext, (opening_day, by_ext, lots)
        assert len(rows) == 1
        # The 50 undated units of the opening row may have been sold first (issue #129), so only
        # 50 of the 100 sold units are known and only their loss moves to the bonus units.
        known = Decimal("0.5") if opening_day == "2025-05-31" else Decimal("1")
        assert sum(by_ext.values()) == 10000 * known
        assert Decimal(rows[0][4]) == 20000 * known
        assert Decimal(rows[0][5]) == Decimal("0.00")
        assert Decimal(rows[0][6]) == 10000 * known
        assert Decimal(rows[0][7]) == Decimal("0.00")
        assert Decimal(rows[0][8]) == Decimal("0.00")
        if expected_signature is None:
            expected_signature = (lots, rows)
        assert (lots, rows) == expected_signature, (opening_day, order, lots, rows)
        conn.close()

def test_same_day_trades_weighted_prices_and_bonus_stripping_across_two_accounts(
    tmp_path: Path,
) -> None:
    header = CHAV_HEADER
    files = {
        "a_buy": (
            header
            + f"AAA,{PAN},equity,{HDFC},HDFCBANK,HDFC Bank Ltd,BUY,2025-05-10,100,200,20000,0\n"
        ).encode(),
        "b_buy": (
            header
            + f"BBB,{PAN},equity,{HDFC},HDFCBANK,HDFC Bank Ltd,BUY,2025-05-10,50,500,25000,0\n"
        ).encode(),
        "a_sell": (
            header
            + f"AAA,{PAN},equity,{HDFC},HDFCBANK,HDFC Bank Ltd,SELL,2025-07-01,100,100,10000,0\n"
        ).encode(),
        "b_jul": (
            header
            + f"BBB,{PAN},equity,{HDFC},HDFCBANK,HDFC Bank Ltd,BUY,2025-07-01,10,2000,20000,0\n"
        ).encode(),
    }
    expected_may = Decimal("300")
    expected_jul = Decimal(30000) / Decimal(110)
    expected_signature = None
    for idx, order in enumerate(itertools.permutations(files)):
        cfg, conn = _setup(tmp_path / f"same_day_{idx}")
        _insert_bonus_action(conn, HDFC, ex="2025-06-01", record="2025-06-01")
        for key in order:
            _import(conn, cfg, files[key], f"{key}.csv")
        ledger = load_ledger(conn)
        rep = replay_lots(ledger)
        holding = next(
            h for h in compute_holdings(ledger, rep, pan=PAN) if h.isin == HDFC
        )
        assert holding.units == Decimal("210")
        inst_id = int(
            conn.execute("SELECT id FROM instruments WHERE isin = ?", (HDFC,)).fetchone()[0]
        )
        assert price_on(ledger, inst_id, date(2025, 5, 10), pan=PAN).price == expected_may
        # On the bonus ex-date the earlier trade price is shown per post-bonus unit (1:1 -> half).
        assert price_on(ledger, inst_id, date(2025, 6, 1), pan=PAN).price == expected_may / 2
        assert price_on(ledger, inst_id, date(2025, 7, 1), pan=PAN).price == expected_jul
        lots, rows = _lot_snapshot(conn)
        bonus_lots = [lot for lot in lots if lot[3] == "BONUS"]
        adj = {lot[1]: Decimal(lot[6]) for lot in bonus_lots}
        assert adj == {"AAA": Decimal("6666.66"), "BBB": Decimal("3333.34")}, (order, adj)
        assert len(rows) == 1
        assert Decimal(rows[0][4]) == Decimal("20000.00")
        assert Decimal(rows[0][5]) == Decimal("0.00")
        assert Decimal(rows[0][6]) == Decimal("10000.00")
        assert Decimal(rows[0][7]) == Decimal("0.00")
        assert Decimal(rows[0][8]) == Decimal("0.00")
        if expected_signature is None:
            expected_signature = (lots, rows)
        assert (lots, rows) == expected_signature, (order, lots, rows)
        conn.close()