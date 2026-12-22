"""Fixture-backed tests for CAMS/KFintech/NSDL/CDSL CAS, Zerodha CSV/XLSX, CDSL DPC9/UDiFF CSV, and conflict resolution."""

from __future__ import annotations

import io
import json
import time
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import openpyxl
import pytest
from casparser.enums import CASFileType, FileType, TransactionType
from casparser.types import (
    Bond,
    CASData,
    DematAccount,
    DematOwner,
    Equity,
    Folio,
    InvestorInfo,
    MutualFund,
    NPSAccount,
    NPSScheme,
    NSDLCASData,
    Scheme,
    SchemeValuation,
    StatementPeriod,
    TransactionData,
)
from fastapi.testclient import TestClient

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.parsers.cas_pdf import PARSER_VERSION as CAS_PARSER_VERSION
from chavanni.core.ingest.parsers.cas_pdf import parse_cas_pdf
from chavanni.core.ingest.parsers.cdsl_dpc9 import parse_cdsl_csv, parse_cdsl_dpc9
from chavanni.core.ingest.parsers.zerodha import parse_zerodha_tradebook
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.ledger import settlement
from chavanni.core.ledger.engine import (
    compute_holdings,
    compute_reconcile,
    load_ledger,
    replay_lots,
)
from chavanni.core.tax.gains import realized_gains
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _make_minimal_pdf(items: list[tuple[float, float, int, str, str]]) -> bytes:
    """Build a valid single-page PDF 1.4 with exact text coordinates for real pypdfium2 parsing."""
    ops: list[str] = []
    for x, y, sz, txt, align in items:
        est_w = len(txt) * sz * 0.52
        draw_x = x - est_w if align == "right" else x
        esc = txt.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ops.append(f"BT /F1 {sz} Tf {draw_x:.2f} {y:.2f} Td ({esc}) Tj ET")
    stream = "\n".join(ops).encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("latin-1")
        + stream
        + b"\nendstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for o in objs:
        offsets.append(len(out))
        out.extend(o)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "latin-1"
        )
    )
    return bytes(out)


def _build_cams_detailed_pdf() -> bytes:
    return _make_minimal_pdf(
        [
            (40, 800, 10, "CAMSCASWS-SYNTHETIC Version:V3.5", "left"),
            (40, 784, 12, "Consolidated Account Statement", "left"),
            (40, 770, 9, "01-Apr-2025 To 31-Mar-2026", "left"),
            (40, 756, 8, "Email Id: family@example.com", "left"),
            (40, 744, 8, "Aarav Sharma", "left"),
            (40, 732, 8, "10 Sample Road, Bengaluru 560001", "left"),
            (40, 720, 8, "Mobile: 9999999999", "left"),
            (40, 700, 9, "PPFAS Mutual Fund", "left"),
            (40, 686, 8, "Folio No: 12345678 / 90   PAN: ABCDE1234F   KYC: OK   PAN: OK", "left"),
            (40, 674, 8, "Aarav Sharma", "left"),
            (
                40,
                662,
                8,
                "PP001-Parag Parikh Flexi Cap Fund - Direct Plan - Growth - ISIN: INF879O01027 (Advisor: DIRECT) Registrar : CAMS",
                "left",
            ),
            (40, 648, 8, "Opening Unit Balance: 0.000", "left"),
            (40, 634, 8, "Date", "left"),
            (110, 634, 8, "Transaction", "left"),
            (380, 634, 8, "Amount", "right"),
            (440, 634, 8, "Units", "right"),
            (495, 634, 8, "Price", "right"),
            (555, 634, 8, "Unit", "right"),
            (555, 624, 8, "Balance", "right"),
            (40, 610, 8, "10-Apr-2025", "left"),
            (110, 610, 8, "Systematic Investment Purchase", "left"),
            (380, 610, 8, "10,000.00", "right"),
            (440, 610, 8, "125.000", "right"),
            (495, 610, 8, "80.0000", "right"),
            (555, 610, 8, "125.000", "right"),
            (40, 598, 8, "10-Apr-2025", "left"),
            (110, 598, 8, "***Stamp Duty***", "left"),
            (380, 598, 8, "0.50", "right"),
            (40, 584, 8, "15-Jan-2026", "left"),
            (110, 584, 8, "Redemption", "left"),
            (380, 584, 8, "-2,125.00", "right"),
            (440, 584, 8, "-25.000", "right"),
            (495, 584, 8, "85.0000", "right"),
            (555, 584, 8, "100.000", "right"),
            (40, 572, 8, "15-Jan-2026", "left"),
            (110, 572, 8, "***STT Paid***", "left"),
            (380, 572, 8, "0.25", "right"),
            (40, 558, 8, "Closing Unit Balance: 100.000", "left"),
            (40, 546, 8, "NAV on 31-Mar-2026: INR 88.0000", "left"),
            (40, 534, 8, "Total Cost Value: 8,000.00", "left"),
            (40, 522, 8, "Valuation on 31-Mar-2026: INR 8,800.00", "left"),
        ]
    )


def _build_cams_summary_pdf() -> bytes:
    return _make_minimal_pdf(
        [
            (40, 800, 10, "CAMSCASWS-SYNTHETIC Version:V3.5", "left"),
            (40, 784, 12, "Consolidated Account Summary", "left"),
            (40, 770, 9, "As on 31-Mar-2026", "left"),
            (40, 756, 8, "Email Id: family@example.com", "left"),
            (40, 744, 8, "Aarav Sharma", "left"),
            (40, 732, 8, "10 Sample Road, Bengaluru 560001", "left"),
            (40, 720, 8, "Mobile: 9999999999", "left"),
            (40, 690, 8, "Folio", "left"),
            (95, 690, 8, "ISIN", "left"),
            (165, 690, 8, "Scheme", "left"),
            (350, 690, 8, "Cost", "right"),
            (405, 690, 8, "Unit", "right"),
            (420, 690, 8, "NAV", "left"),
            (490, 690, 8, "NAV", "right"),
            (545, 690, 8, "Market", "right"),
            (555, 690, 8, "Registrar", "left"),
            (40, 680, 8, "No.", "left"),
            (165, 680, 8, "Name", "left"),
            (350, 680, 8, "Value", "right"),
            (405, 680, 8, "Balance", "right"),
            (420, 680, 8, "Date", "left"),
            (545, 680, 8, "Value", "right"),
            (40, 662, 7, "12345678/90", "left"),
            (95, 662, 7, "INF879O01027", "left"),
            (165, 662, 7, "PP001-Parag Parikh Flexi Cap Dir Gr", "left"),
            (350, 662, 7, "8,000.00", "right"),
            (405, 662, 7, "100.000", "right"),
            (420, 662, 7, "31-Mar-2026", "left"),
            (490, 662, 7, "88.0000", "right"),
            (545, 662, 7, "8,800.00", "right"),
            (555, 662, 7, "CAMS", "left"),
        ]
    )


def test_unmocked_cams_detailed_and_summary_pdf_end_to_end(tmp_path: Path) -> None:
    """Real pypdfium2 parsing via casparser works without AttributeError and reconciles."""
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)

    detailed_bytes = _build_cams_detailed_pdf()
    prev = preview_import(conn, detailed_bytes, "cams_detailed.pdf")
    assert prev.source_kind == "cas_cams"
    assert prev.parser_version == CAS_PARSER_VERSION
    assert prev.new_count == 2
    assert len(prev.snapshots) == 1
    assert prev.accounts[0].external_id == "12345678/90"
    assert prev.accounts[0].detected_pan == "ABCDE1234F"

    res = commit_import(conn, cfg, prev, detailed_bytes)
    assert res.inserted_events == 2
    assert res.inserted_snapshots == 1

    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    rep = replay_lots(ledger, as_of=date(2026, 3, 31))
    assert len(rep.open_lots) == 1
    assert rep.open_lots[0].remaining_units == Decimal("100.000")
    # Remaining fee proportional: 100/125 * 0.50 = 0.40
    assert rep.open_lots[0].remaining_fees == Decimal("0.40")

    rec = compute_reconcile(ledger)
    assert len(rec) == 1
    assert rec[0].status == "match"

    gains = realized_gains(ledger, "2025-26", "ABCDE1234F")
    assert len(gains.rows) == 1
    assert gains.rows[0].stt == Decimal("0.25")
    assert gains.rows[0].cost_of_acquisition == Decimal("2000.10")
    assert gains.rows[0].gain == Decimal("124.90")

    # Now upload CAMS SUMMARY PDF for the same folio: the balance is recorded for its date and
    # the replay works out that the 100 units are already in the records (adds 0 units).
    summary_bytes = _build_cams_summary_pdf()
    prev_sum = preview_import(conn, summary_bytes, "cams_summary.pdf")
    assert any("SUMMARY CAS" in w for w in prev_sum.warnings)
    assert prev_sum.new_count == 0
    assert prev_sum.duplicate_count == 0
    mf_diff = next(d for d in prev_sum.diff_events if d.isin == "INF879O01027")
    assert (mf_diff.statement_units, mf_diff.statement_explained) == (Decimal("100.000"), Decimal("100.000"))
    assert mf_diff.quantity == Decimal("0")
    assert len(prev_sum.snapshots) == 1
    commit_import(conn, cfg, prev_sum, summary_bytes)
    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    assert compute_holdings(ledger, replay_lots(ledger), pan="ABCDE1234F")[0].units == Decimal("100.000")
    conn.close()


def test_casparser_pydantic_models_edge_cases(tmp_path: Path) -> None:
    """Covers real CASData/NSDLCASData Pydantic models: stamp/STT split, REVERSAL, mergers, KFintech, NSDL/CDSL pseudo-account, NPS."""
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)

    cams_model = CASData(
        statement_period=StatementPeriod(**{"from": "01-Apr-2025", "to": "31-Mar-2026"}),
        investor_info=InvestorInfo(
            name="Aarav Sharma",
            email="aarav@example.com",
            address="Bengaluru",
            mobile="9999999999",
        ),
        cas_type=CASFileType.DETAILED,
        file_type=FileType.CAMS,
        parse_warnings=["Sample discontinuity notice from casparser"],
        folios=[
            Folio(
                folio="910121125 / 0",
                amc="HDFC Mutual Fund",
                name="Aarav Sharma",
                PAN="ABCDE1234F",
                schemes=[
                    Scheme(
                        scheme="HDFC Flexi Cap Fund - Direct Plan - Growth",
                        rta_code="HFG",
                        rta="CAMS",
                        isin="INF179K01UT0",
                        amfi="118989",
                        open=Decimal("0"),
                        close=Decimal("300"),
                        close_calculated=Decimal("300"),
                        valuation=SchemeValuation(
                            date="31-Mar-2026",
                            nav=Decimal("200"),
                            cost=Decimal("40000"),
                            value=Decimal("60000"),
                        ),
                        transactions=[
                            # Two same-day buys sharing proportional stamp duty (1.50 -> 0.50 + 1.00)
                            TransactionData(
                                date=date(2025, 5, 10),
                                description="Purchase",
                                amount=Decimal("10000"),
                                units=Decimal("100"),
                                nav=Decimal("100"),
                                type=TransactionType.PURCHASE,
                            ),
                            TransactionData(
                                date=date(2025, 5, 10),
                                description="Systematic Investment",
                                amount=Decimal("20000"),
                                units=Decimal("200"),
                                nav=Decimal("100"),
                                type=TransactionType.PURCHASE_SIP,
                            ),
                            TransactionData(
                                date=date(2025, 5, 10),
                                description="***Stamp Duty***",
                                amount=Decimal("1.50"),
                                type=TransactionType.STAMP_DUTY_TAX,
                            ),
                            # Bounced SIP + matching REVERSAL cancel each other out
                            TransactionData(
                                date=date(2025, 6, 10),
                                description="Systematic Investment",
                                amount=Decimal("5000"),
                                units=Decimal("40"),
                                nav=Decimal("125"),
                                type=TransactionType.PURCHASE_SIP,
                            ),
                            TransactionData(
                                date=date(2025, 6, 12),
                                description="SIP Dishonoured Reversal",
                                amount=Decimal("-5000"),
                                units=Decimal("-40"),
                                nav=Decimal("125"),
                                type=TransactionType.REVERSAL,
                            ),
                            # Unmatched reversal from prior statement -> non-taxable TRANSFER_OUT
                            TransactionData(
                                date=date(2025, 7, 1),
                                description="Prior period rejection reversal",
                                amount=Decimal("-1000"),
                                units=Decimal("-10"),
                                nav=Decimal("100"),
                                type=TransactionType.REVERSAL,
                            ),
                            # Tax-exempt merger switch-out -> TRANSFER_OUT with merger=True
                            TransactionData(
                                date=date(2025, 8, 1),
                                description="Switch Out - Merger",
                                amount=Decimal("-2000"),
                                units=Decimal("-20"),
                                nav=Decimal("100"),
                                type=TransactionType.SWITCH_OUT_MERGER,
                            ),
                            # Two same-day sells sharing proportional STT (3.00 -> 1.00 + 2.00)
                            TransactionData(
                                date=date(2025, 9, 15),
                                description="Redemption",
                                amount=Decimal("-1000"),
                                units=Decimal("-10"),
                                nav=Decimal("100"),
                                type=TransactionType.REDEMPTION,
                            ),
                            TransactionData(
                                date=date(2025, 9, 15),
                                description="Redemption",
                                amount=Decimal("-2000"),
                                units=Decimal("-20"),
                                nav=Decimal("100"),
                                type=TransactionType.REDEMPTION,
                            ),
                            TransactionData(
                                date=date(2025, 9, 15),
                                description="***STT Paid***",
                                amount=Decimal("3.00"),
                                type=TransactionType.STT_TAX,
                            ),
                        ],
                    )
                ],
            )
        ],
    )

    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=cams_model):
        prev = preview_import(conn, b"%PDF-1.4 cams_model", "cams_edge.pdf")
        assert any("Sample discontinuity notice" in w for w in prev.warnings)
        assert any("Matched and cancelled REVERSAL" in w for w in prev.warnings)
        assert any("Unmatched REVERSAL" in w for w in prev.warnings)
        assert prev.accounts[0].external_id == "910121125/0"
        # 2 buys + 1 unmatched reversal + 1 merger + 2 sells = 6 events (bounced SIP & reversal cancelled)
        assert prev.new_count == 6
        buys = [d for d in prev.diff_events if d.event_type == "BUY"]
        assert [b.fees for b in buys] == [Decimal("0.50"), Decimal("1.00")]
        sells = [d for d in prev.diff_events if d.event_type == "SELL"]
        assert [s.event.detail.get("stt") for s in sells] == ["1.00", "2.00"]
        mergers = [d for d in prev.diff_events if d.event.detail.get("merger")]
        assert len(mergers) == 1 and mergers[0].event_type == "TRANSFER_OUT"
        commit_import(conn, cfg, prev, b"%PDF-1.4 cams_model")

    # Tax computation ignores TRANSFER_OUT (unmatched reversal + merger), taxes only the 2 sells
    ledger = load_ledger(conn, as_of=date(2026, 3, 31))
    gains = realized_gains(ledger, "2025-26", "ABCDE1234F")
    assert len(gains.rows) == 2

    # KFintech DETAILED also parses cleanly
    kfin_model = cams_model.model_copy(update={"file_type": FileType.KFINTECH})
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=kfin_model):
        parsed_kfin = parse_cas_pdf(b"%PDF-1.4 kfin")
        assert parsed_kfin.source_kind == "cas_kfintech"

    # CDSL Demat CAS with Mutual Fund Folios pseudo-account + joint copy + NPS section
    cdsl_model = NSDLCASData(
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
                client_id="12345678",
                folios=1,
                balance=Decimal("89000"),
                owners=[DematOwner(name="Aarav Sharma", PAN="ABCDE1234F")],
                equities=[
                    Equity(
                        name="HDFC Bank Ltd",
                        isin="INE040A01034",
                        num_shares=Decimal("50"),
                        price=Decimal("1780"),
                        value=Decimal("89000"),
                        symbol="HDFCBANK",
                        exchange="NSE",
                    )
                ],
                mutual_funds=[],
                bonds=[
                    Bond(
                        name="Sovereign Gold Bond 2.5% Sep 2028",
                        isin="IN0020200153",
                        num_bonds=Decimal("2"),
                        market_price=Decimal("7800"),
                        value=Decimal("15600"),
                    )
                ],
            ),
            DematAccount(
                name="Mutual Fund Folios",
                type="Mutual Fund Folios",
                dp_id="",
                client_id="",
                folios=1,
                balance=Decimal("60000"),
                owners=[DematOwner(name="Aarav Sharma", PAN="ABCDE1234F")],
                equities=[],
                mutual_funds=[
                    MutualFund(
                        name="HDFC Flexi Cap Fund - Direct Plan - Growth",
                        isin="INF179K01UT0",
                        amfi="118989",
                        type="EQUITY",
                        balance=Decimal("300"),
                        nav=Decimal("200"),
                        value=Decimal("60000"),
                        folio="910121125/0",
                    )
                ],
                bonds=[],
            ),
        ],
        nps=NPSAccount(
            pran="1100XXXX1234",
            nps_sp="PROT",
            value=Decimal("100000"),
            schemes=[
                NPSScheme(
                    scheme="NPS Trust - HDFC Pension Tier I Scheme E",
                    units=Decimal("2000"),
                    nav=Decimal("50"),
                    value=Decimal("100000"),
                )
            ],
        ),
    )

    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=cdsl_model):
        prev_cdsl = preview_import(conn, b"%PDF-1.4 cdsl_demat", "cdsl_cas.pdf")
        assert prev_cdsl.source_kind == "cas_cdsl"
        assert any("NPS holdings" in w for w in prev_cdsl.warnings)
        # Mutual Fund Folios pseudo-account matches the existing HDFC folio 910121125/0: the
        # balance is recorded for its date and only the 60 units not yet in the records are added.
        mf_diffs = [d for d in prev_cdsl.diff_events if d.isin == "INF179K01UT0"]
        assert len(mf_diffs) == 1
        assert mf_diffs[0].status == "new"
        assert (mf_diffs[0].statement_units, mf_diffs[0].statement_explained) == (
            Decimal("300.0000"), Decimal("240.0000")
        )
        assert mf_diffs[0].quantity == Decimal("60.0000")
        # Equity + SGB remain +New, and the balance row is new too
        assert prev_cdsl.new_count == 3
        commit_import(conn, cfg, prev_cdsl, b"%PDF-1.4 cdsl_demat")

    # Joint-holder secondary CAS copy test
    joint_model = NSDLCASData(
        statement_period=StatementPeriod(**{"from": "01-Mar-2026", "to": "31-Mar-2026"}),
        investor_info=InvestorInfo(
            name="Meera Sharma",
            email="meera@example.com",
            address="Bengaluru",
            mobile="8888888888",
        ),
        file_type=FileType.NSDL,
        accounts=[
            DematAccount(
                name="Zerodha Broking",
                type="CDSL Demat Account",
                dp_id="12081600",
                client_id="12345678",
                folios=1,
                balance=Decimal("89000"),
                owners=[
                    DematOwner(name="Meera Sharma", PAN="ZZZZZ9999Z"),
                    DematOwner(name="Aarav Sharma", PAN="ABCDE1234F"),
                ],
                equities=[
                    Equity(
                        name="HDFC Bank Ltd",
                        isin="INE040A01034",
                        num_shares=Decimal("50"),
                        price=Decimal("1780"),
                        value=Decimal("89000"),
                        symbol="HDFCBANK",
                        exchange="NSE",
                    )
                ],
                mutual_funds=[],
                bonds=[],
            )
        ],
    )
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=joint_model):
        prev_joint = preview_import(conn, b"%PDF-1.4 joint", "joint_cas.pdf")
        assert prev_joint.unconfirmed_accounts[0].is_secondary_joint_copy is True
        assert prev_joint.new_count == 0
        assert prev_joint.duplicate_count == 1
    conn.close()


def test_zerodha_csv_xlsx_multipan_and_cdsl_cross_reconcile(tmp_path: Path) -> None:
    """Zerodha CSV partial fills, F&O skip, multi-sheet XLSX Client ID, multi-PAN disambig, and CDSL CAS reconcile."""
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)

    sample_bytes = (FIXTURES / "zerodha_tradebook_sample.csv").read_bytes()
    prev = preview_import(conn, sample_bytes, "zerodha_tradebook_sample.csv")
    assert prev.source_kind == "zerodha_tradebook"
    # 6 valid equity/ETF trades (2 INFY partial fills + 2 GOLDBEES + 2 RELIANCE buy/sell); 1 malformed + 1 FO skipped
    assert prev.new_count == 6
    assert prev.conflict_count == 0
    assert any("non-delivery segment" in w for w in prev.warnings)
    assert any("malformed quantity/price" in w for w in prev.warnings)

    res = commit_import(
        conn,
        cfg,
        prev,
        sample_bytes,
        pan_confirmations={u.account_key: "ABCDE1234F" for u in prev.unconfirmed_accounts},
    )
    assert res.inserted_events == 6

    # Overlapping export flags INFY 2001/2002 as Duplicate and TCS 4001 as New
    overlap_bytes = (FIXTURES / "zerodha_tradebook_overlapping.csv").read_bytes()
    prev_ov = preview_import(conn, overlap_bytes, "zerodha_tradebook_overlapping.csv")
    assert prev_ov.duplicate_count == 2
    assert prev_ov.new_count == 1
    assert prev_ov.conflict_count == 0

    # Multi-PAN generic ZERODHA-PRIMARY disambiguation -> creates ZERODHA-999Z instead of colliding
    other_pan_csv = (
        b"symbol,isin,trade_date,exchange,segment,series,trade_type,auction,quantity,price,trade_id,order_id,order_execution_time\n"
        b"TCS,INE467B01029,2026-11-26,NSE,EQ,EQ,buy,false,4,4020.00,9001,1300000000000099,2026-11-26T10:00:00\n"
    )
    prev_p2 = preview_import(conn, other_pan_csv, "tradebook_spouse.csv")
    assert prev_p2.unconfirmed_accounts[0].needs_confirmation is True
    commit_import(
        conn,
        cfg,
        prev_p2,
        other_pan_csv,
        pan_confirmations={u.account_key: "ZZZZZ9999Z" for u in prev_p2.unconfirmed_accounts},
    )
    accs = conn.execute("SELECT external_id, owner_pan FROM accounts ORDER BY id").fetchall()
    assert ("ZERODHA-PRIMARY", "ABCDE1234F") in [(r["external_id"], r["owner_pan"]) for r in accs]
    assert ("ZERODHA-999Z", "ZZZZZ9999Z") in [(r["external_id"], r["owner_pan"]) for r in accs]

    # Now import CDSL Demat CAS for ABCDE1234F -> no double count AND Reconcile matches Zerodha ledger!
    cdsl_model = NSDLCASData(
        statement_period=StatementPeriod(**{"from": "01-Nov-2026", "to": "30-Nov-2026"}),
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
                client_id="12345678",
                folios=1,
                balance=Decimal("200000"),
                owners=[DematOwner(name="Aarav Sharma", PAN="ABCDE1234F")],
                equities=[
                    Equity(
                        name="Reliance Industries Ltd",
                        isin="INE002A01018",
                        num_shares=Decimal("5"),
                        price=Decimal("2980"),
                        value=Decimal("14900"),
                        symbol="RELIANCE",
                        exchange="NSE",
                    ),
                    Equity(
                        name="Infosys Ltd",
                        isin="INE009A01021",
                        num_shares=Decimal("100"),
                        price=Decimal("1820"),
                        value=Decimal("182000"),
                        symbol="INFY",
                        exchange="NSE",
                    ),
                ],
                mutual_funds=[],
                bonds=[],
            )
        ],
    )
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=cdsl_model):
        prev_demat = preview_import(conn, b"%PDF-1.4 cdsl_rec", "cdsl_nov.pdf")
        assert prev_demat.new_count == 0
        assert prev_demat.duplicate_count == 0
        assert all(d.quantity == Decimal("0") for d in prev_demat.diff_events)
        assert [(d.statement_units, d.statement_explained) for d in prev_demat.diff_events] == [
            (Decimal("5"), Decimal("5")), (Decimal("100"), Decimal("100"))
        ]
        res_demat = commit_import(conn, cfg, prev_demat, b"%PDF-1.4 cdsl_rec")
        assert res_demat.inserted_events == 2
        assert res_demat.inserted_snapshots == 2

    ledger = load_ledger(conn, as_of=date(2026, 11, 30))
    rec = compute_reconcile(ledger, pan="ABCDE1234F")
    assert len(rec) == 2
    assert all(r.status == "match" for r in rec)

    # Multi-sheet Zerodha XLSX with Client ID banner -> detects ZERODHA-AB1234 and warns about Demat CAS overlap
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Equity"
    ws1.append(["Tradebook for AB1234"])
    ws1.append(["Client ID", "AB1234"])
    ws1.append(["symbol", "isin", "trade_date", "exchange", "segment", "trade_type", "quantity", "price", "trade_id"])
    ws1.append(["RELIANCE", "INE002A01018", date(2026, 12, 1), "NSE", "EQ", "buy", 2, 3000.0, "X1"])
    ws2 = wb.create_sheet("Additional")
    ws2.append(["symbol", "isin", "trade_date", "exchange", "segment", "trade_type", "quantity", "price", "trade_id"])
    ws2.append(["INFY", "INE009A01021", date(2026, 12, 2), "NSE", "EQ", "buy", 3, 1850.0, "X2"])
    buf = io.BytesIO()
    wb.save(buf)

    prev_xlsx = preview_import(conn, buf.getvalue(), "tradebook.xlsx")
    assert prev_xlsx.accounts[0].external_id == "ZERODHA-AB1234"
    assert prev_xlsx.new_count == 2
    conn.close()


def test_cdsl_dpc9_multicolumn_udiff_csv_and_chavanni_csv(tmp_path: Path) -> None:
    """Real multi-column CDSL DPC9, CDSL UDiFF SOT/SOH CSV, and Chavanni Universal CSV."""
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)

    # 1. Multi-column DPC9
    dpc9_bytes = (FIXTURES / "cdsl_dpc9_multicolumn.dpc9").read_bytes()
    prev_dpc9 = preview_import(conn, dpc9_bytes, "cdsl_dpc9_multicolumn.dpc9")
    assert prev_dpc9.source_kind == "cdsl_dpc9"
    assert prev_dpc9.accounts[0].external_id == "1208160012345678"
    assert prev_dpc9.accounts[0].detected_pan == "ABCDE1234F"
    assert prev_dpc9.new_count == 1
    assert len(prev_dpc9.snapshots) == 2

    # 2. CDSL UDiFF Transaction-cum-Holding CSV
    udiff_bytes = (FIXTURES / "cdsl_udiff_sot_soh.csv").read_bytes()
    prev_udiff = preview_import(conn, udiff_bytes, "cdsl_udiff_sot_soh.csv")
    assert prev_udiff.source_kind == "cdsl_dpc9"
    assert prev_udiff.new_count == 2
    assert len(prev_udiff.snapshots) == 2
    commit_import(conn, cfg, prev_udiff, udiff_bytes)

    ledger = load_ledger(conn, as_of=date(2026, 11, 30))
    rec = compute_reconcile(ledger)
    rel_rec = [r for r in rec if r.isin == "INE002A01018"]
    assert len(rel_rec) == 1
    assert rel_rec[0].status == "match"

    # 3. Chavanni Universal CSV
    univ_bytes = (FIXTURES / "chavanni_universal.csv").read_bytes()
    prev_univ = preview_import(conn, univ_bytes, "chavanni_universal.csv")
    assert prev_univ.source_kind == "chavanni_csv"
    assert prev_univ.new_count == 3
    commit_import(conn, cfg, prev_univ, univ_bytes)
    prev_univ2 = preview_import(conn, univ_bytes, "chavanni_universal.csv", force_reparse=True)
    assert prev_univ2.duplicate_count == 3
    conn.close()


def test_conflict_detection_and_per_row_resolution_via_api(tmp_path: Path) -> None:
    """Tests same-day conflict, cross-source conflict, and skip/keep_both/replace_existing via FastAPI."""
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    sess = create_session(conn, scope="full")

    # Initial Zerodha import (no trade_id on first row to simulate legacy/CSV import with differing price)
    csv1 = (
        b"symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
        b"HDFCBANK,INE040A01034,2026-04-10,NSE,EQ,buy,10,1600.00,\n"
        b"INFY,INE009A01021,2026-04-12,NSE,EQ,buy,5,1800.00,\n"
    )
    p1 = preview_import(conn, csv1, "z1.csv")
    commit_import(conn, cfg, p1, csv1, pan_confirmations={p1.accounts[0].account_key: "ABCDE1234F"})
    conn.close()

    app = create_app(cfg)
    client = TestClient(app, base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    hdrs = {"Origin": "https://localhost"}

    # Upload corrected Zerodha export with adjusted price on both rows
    csv2 = (
        b"symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
        b"HDFCBANK,INE040A01034,2026-04-10,NSE,EQ,buy,10,1650.00,T-FIX-1\n"
        b"INFY,INE009A01021,2026-04-12,NSE,EQ,buy,5,1820.00,T-FIX-2\n"
    )
    r_prev = client.post(
        "/api/imports/preview",
        files={"file": ("z2.csv", csv2, "text/csv")},
        headers=hdrs,
    )
    assert r_prev.status_code == 200
    body = r_prev.json()
    assert body["conflict_count"] == 2
    assert body["diff_events"][0]["row_index"] == 0
    assert body["diff_events"][0]["conflicting_event_id"] is not None

    # Resolve row 0 with replace_existing and row 1 with skip
    r_commit = client.post(
        "/api/imports/commit",
        json={
            "preview_token": body["preview_token"],
            "pan_confirmations": {u["account_key"]: "ABCDE1234F" for u in body["unconfirmed_accounts"]},
            "include_conflicts": False,
            "conflict_resolutions": {"0": "replace_existing", "1": "skip"},
        },
        headers=hdrs,
    )
    assert r_commit.status_code == 200
    cres = r_commit.json()
    assert cres["inserted_events"] == 1
    assert cres["skipped_duplicates"] == 1

    # Verify append-only ledger: 2 original + 1 REVERSAL + 1 replacement = 4 rows; active holdings = 10 HDFCBANK @ 1650, 5 INFY @ 1800
    conn2 = connect_rw(cfg.db_path)
    total_rows = conn2.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
    rev_rows = conn2.execute("SELECT count(*) FROM ledger_events WHERE event_type = 'REVERSAL'").fetchone()[0]
    assert total_rows == 4
    assert rev_rows == 1

    ledger = load_ledger(conn2)
    rep = replay_lots(ledger)
    hdfc_lots = [lot for lot in rep.open_lots if ledger.instruments[lot.instrument_id].isin == "INE040A01034"]
    assert len(hdfc_lots) == 1
    assert hdfc_lots[0].remaining_units == Decimal("10")
    assert hdfc_lots[0].remaining_cost == Decimal("16500.00")

    # Test keep_both conflict resolution and explicit account_overrides via API
    csv3 = (
        b"symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
        b"INFY,INE009A01021,2026-04-12,NSE,EQ,buy,5,1825.00,T-KEEP-2\n"
    )
    probe3 = client.post(
        "/api/imports/preview",
        files={"file": ("z3.csv", csv3, "text/csv")},
        headers=hdrs,
    )
    acc_id = conn2.execute(
        "SELECT id FROM accounts WHERE institution = 'Zerodha' AND status = 'active' LIMIT 1"
    ).fetchone()["id"]
    overrides3 = {probe3.json()["unconfirmed_accounts"][0]["account_key"]: int(acc_id)}
    r_prev3 = client.post(
        "/api/imports/preview",
        files={"file": ("z3.csv", csv3, "text/csv")},
        data={"account_overrides": json.dumps(overrides3)},
        headers=hdrs,
    )
    assert r_prev3.status_code == 200
    body3 = r_prev3.json()
    assert body3["conflict_count"] == 1
    r_commit3 = client.post(
        "/api/imports/commit",
        json={
            "preview_token": body3["preview_token"],
            "pan_confirmations": {},
            "include_conflicts": False,
            "conflict_resolutions": {"0": "keep_both"},
            "account_overrides": overrides3,
        },
        headers=hdrs,
    )
    assert r_commit3.status_code == 200
    assert r_commit3.json()["inserted_events"] == 1

    # A CDSL DPC9 credit next to an existing Zerodha INFY buy of the same size is that trade's
    # delivery: it settles the trade instead of being a conflict or more units (issue #14).
    dpc9_cross = b"01~1208160012345678~ABCDE1234F~2026-04-30\n05~INE009A01021~INFOSYS~CR~2026-04-13~5~1800.00\n"
    r_cross = client.post(
        "/api/imports/preview",
        files={"file": ("cross.dpc9", dpc9_cross, "text/plain")},
        headers=hdrs,
    )
    assert r_cross.status_code == 200
    cross_body = r_cross.json()
    assert cross_body["conflict_count"] == 0
    assert cross_body["settles_count"] == 1
    assert cross_body["diff_events"][0]["status"] == "settles"
    assert "Settles existing broker trades" in cross_body["diff_events"][0]["reason"]
    conn2.close()


def test_regressions_account_override_reversal_negative_cas_and_retry(tmp_path: Path) -> None:
    """Covers review fixes: demat opening-lot auto-reversal on link, negative CAS purchase, DPC9 8-digit DP ID, Coin MF, retryable token."""
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    sess = create_session(conn, scope="full")

    # 1. Negative-unit PURCHASE in CAS does not become a positive BUY
    cas_neg = CASData(
        statement_period=StatementPeriod(**{"from": "01-Apr-2025", "to": "31-Mar-2026"}),
        investor_info=InvestorInfo(
            name="Aarav", email="a@example.com", address="BLR", mobile="9999999999"
        ),
        cas_type=CASFileType.DETAILED,
        file_type=FileType.CAMS,
        folios=[
            Folio(
                folio="555000/1",
                amc="PPFAS Mutual Fund",
                PAN="ABCDE1234F",
                schemes=[
                    Scheme(
                        scheme="Parag Parikh Flexi Cap Fund - Direct Plan - Growth",
                        rta_code="PP001",
                        rta="CAMS",
                        isin="INF879O01027",
                        amfi="122639",
                        open=Decimal("0"),
                        close=Decimal("0"),
                        close_calculated=Decimal("0"),
                        valuation=SchemeValuation(
                            date="31-Mar-2026",
                            nav=Decimal("80"),
                            cost=Decimal("0"),
                            value=Decimal("0"),
                        ),
                        transactions=[
                            TransactionData(
                                date=date(2025, 5, 1),
                                description="Purchase",
                                amount=Decimal("1000"),
                                units=Decimal("10"),
                                nav=Decimal("100"),
                                type=TransactionType.PURCHASE,
                            ),
                            TransactionData(
                                date=date(2025, 5, 2),
                                description="Purchase rejected",
                                amount=Decimal("-1000"),
                                units=Decimal("-10"),
                                nav=Decimal("100"),
                                type=TransactionType.PURCHASE,
                            ),
                        ],
                    )
                ],
            )
        ],
    )
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=cas_neg):
        prev_neg = preview_import(conn, b"%PDF-1.4 neg", "neg.pdf")
        assert prev_neg.new_count == 0
        assert any("Matched and cancelled" in w for w in prev_neg.warnings)

    # 2. CDSL DPC9 row with 8-digit DP ID & 7-digit settlement ID does not use DP ID as qty
    dpc9_realish = (
        b"\xef\xbb\xbf01~12081600~1208160012345678~ABCDE1234F~30112026\n"
        b"04~12081600~2026218~INE002A01018~RELIANCE IND~C~CR~23112026~10.000~2950.50\n"
        b"07~12081600~INE002A01018~RELIANCE IND~10.000~29505.00~30112026\n"
    )
    prev_dpc9 = preview_import(conn, dpc9_realish, "cdsl_real.txt")
    assert prev_dpc9.source_kind == "cdsl_dpc9"
    assert prev_dpc9.diff_events[0].quantity == Decimal("10.000")
    assert prev_dpc9.snapshots[0].reported_units == Decimal("10.000")

    # 3. Zerodha XLSX 3-letter Client ID + Coin MF segment='MF'
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Tradebook for YGB123"])
    ws.append(["symbol", "isin", "trade_date", "exchange", "segment", "trade_type", "quantity", "price", "trade_id"])
    ws.append(["PPFCG", "INF879O01027", date(2026, 4, 15), "BSE", "MF", "buy", 10, 85.0, 7001.0])
    buf = io.BytesIO()
    wb.save(buf)
    prev_coin = preview_import(conn, buf.getvalue(), "coin.xlsx")
    assert prev_coin.accounts[0].external_id == "ZERODHA-YGB123"
    assert prev_coin.instruments["INF879O01027"].kind == "mutual_fund"
    assert prev_coin.diff_events[0].event.detail["trade_id"] == "7001"

    # 4. CDSL Demat CAS imported first, then Zerodha linked via account_overrides -> reverses superseded OPENING_LOT!
    cdsl_model = NSDLCASData(
        statement_period=StatementPeriod(**{"from": "01-Mar-2026", "to": "31-Mar-2026"}),
        investor_info=InvestorInfo(
            name="Aarav", email="a@example.com", address="BLR", mobile="9999999999"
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
                owners=[DematOwner(name="Aarav", PAN="ABCDE1234F")],
                equities=[
                    Equity(
                        name="HDFC Bank Ltd",
                        isin="INE040A01034",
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
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=cdsl_model):
        p_demat = preview_import(conn, b"%PDF-1.4 demat_first", "demat_first.pdf")
        commit_import(conn, cfg, p_demat, b"%PDF-1.4 demat_first")

    demat_acc_id = conn.execute(
        "SELECT id FROM accounts WHERE external_id = '1208160099998888'"
    ).fetchone()["id"]
    conn.close()

    app = create_app(cfg)
    client = TestClient(app, base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    hdrs = {"Origin": "https://localhost"}

    z_csv = (
        b"symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
        b"HDFCBANK,INE040A01034,2026-01-10,NSE,EQ,buy,10,1650.00,Z-HDFC-1\n"
    )
    probe = client.post(
        "/api/imports/preview", files={"file": ("z.csv", z_csv, "text/csv")}, headers=hdrs
    )
    assert probe.status_code == 200
    z_overrides = {probe.json()["unconfirmed_accounts"][0]["account_key"]: int(demat_acc_id)}
    rp = client.post(
        "/api/imports/preview",
        files={"file": ("z.csv", z_csv, "text/csv")},
        data={"account_overrides": json.dumps(z_overrides)},
        headers=hdrs,
    )
    assert rp.status_code == 200
    pbody = rp.json()
    assert any("Existing Demat CAS opening balances" in w for w in pbody["warnings"])

    # Invalid PAN returns 400 but MUST preserve preview_token for retry
    bad_commit = client.post(
        "/api/imports/commit",
        json={
            "preview_token": pbody["preview_token"],
            "pan_confirmations": {pbody["unconfirmed_accounts"][0]["account_key"]: "BADPAN"},
            "account_overrides": z_overrides,
        },
        headers=hdrs,
    )
    assert bad_commit.status_code == 400

    # Retry with account_overrides linking to the Demat CAS account succeeds and reverses the OPENING_LOT!
    ok_commit = client.post(
        "/api/imports/commit",
        json={
            "preview_token": pbody["preview_token"],
            "pan_confirmations": {},
            "account_overrides": z_overrides,
        },
        headers=hdrs,
    )
    assert ok_commit.status_code == 200
    assert ok_commit.json()["inserted_events"] == 1

    conn3 = connect_rw(cfg.db_path)
    ledger = load_ledger(conn3)
    rep = replay_lots(ledger)
    hdfc_lots = [lot for lot in rep.open_lots if ledger.instruments[lot.instrument_id].isin == "INE040A01034"]
    assert len(hdfc_lots) == 1
    assert hdfc_lots[0].remaining_units == Decimal("10")
    assert hdfc_lots[0].remaining_cost == Decimal("16500.00")
    conn3.close()


def test_zerodha_xlsx_header_aliases_broken_dimensions_and_diagnostics(tmp_path: Path) -> None:
    """Handle broken XLSX dimensions, blank col A + metadata rows, aliased headers, and report diagnostics."""
    # 1. Broken <dimension ref="A1:A1"/> with blank col A + 14 metadata rows + Tradebook for client
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Equity"
    ws.cell(row=4, column=2, value="Tradebook for AB1234")
    headers = ["Symbol", "ISIN", "Trade-Date", "Exchange", "Segment", "Buy/Sell", "Qty.", "Avg. Price", "Trade ID"]
    for ci, h in enumerate(headers, start=2):
        ws.cell(row=15, column=ci, value=h)
    row1 = ["INFY", "INE009A01021", "2026-04-10", "NSE", "EQ", "buy", 5, 1800.0, 1001]
    row2 = ["TCS", "INE467B01029", "2026-04-12", "NSE", "EQ", "sell", 2, 4100.0, 1002]
    for ci, v in enumerate(row1, start=2):
        ws.cell(row=16, column=ci, value=v)
    for ci, v in enumerate(row2, start=2):
        ws.cell(row=17, column=ci, value=v)

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()

    # Patch sheet1.xml dimension ref to A1:A1 (reproduces Console XLSX read_only truncation bug)
    patched = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(buf.getvalue()), "r") as zin, zipfile.ZipFile(
        patched, "w", zipfile.ZIP_DEFLATED
    ) as zout:
        for item in zin.infolist():
            content = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                xml_txt = content.decode("utf-8")
                idx_a = xml_txt.find("<dimension ")
                idx_b = xml_txt.find(">", idx_a)
                assert idx_a != -1 and idx_b != -1
                content = (xml_txt[:idx_a] + '<dimension ref="A1:A1"/>' + xml_txt[idx_b + 1 :]).encode("utf-8")
            zout.writestr(item, content)

    parsed = parse_zerodha_tradebook(patched.getvalue(), is_xlsx=True, filename="tradebook.xlsx")
    assert parsed.accounts[0].external_id == "ZERODHA-AB1234"
    assert len(parsed.events) == 2
    assert parsed.events[0].event_type == "BUY"
    assert parsed.events[1].event_type == "SELL"

    # 2. Coin / MF XLSX aliased headers ("Scheme Name", "Date", "Type", "Units", "NAV")
    wb_mf = openpyxl.Workbook()
    ws_mf = wb_mf.active
    assert ws_mf is not None
    ws_mf.title = "Mutual Funds"
    ws_mf.append(["Client ID", "XY9876"])
    ws_mf.append(["Scheme Name", "ISIN", "Date", "Type", "Units", "NAV", "Segment"])
    ws_mf.append(["PPFAS FLEXI CAP", "INF879O01027", "2026-05-01", "buy", 12.5, 80.0, "MF"])
    buf_mf = io.BytesIO()
    wb_mf.save(buf_mf)
    wb_mf.close()
    parsed_mf = parse_zerodha_tradebook(buf_mf.getvalue(), is_xlsx=True, filename="coin_mf.xlsx")
    assert parsed_mf.accounts[0].external_id == "ZERODHA-XY9876"
    assert parsed_mf.instruments["INF879O01027"].kind == "mutual_fund"
    assert parsed_mf.events[0].quantity == Decimal("12.5")

    # 3. Holdings XLSX produces actionable guidance error
    wb_hold = openpyxl.Workbook()
    ws_hold = wb_hold.active
    assert ws_hold is not None
    ws_hold.append(["Symbol", "ISIN", "Quantity Available", "Average Price", "Unrealized P&L"])
    ws_hold.append(["HDFCBANK", "INE040A01034", 10, 1700.0, 500.0])
    buf_hold = io.BytesIO()
    wb_hold.save(buf_hold)
    wb_hold.close()
    try:
        parse_zerodha_tradebook(buf_hold.getvalue(), is_xlsx=True, filename="holdings.xlsx")
        raise AssertionError("Expected IngestionError for Holdings XLSX")
    except IngestionError as exc:
        assert "Holdings snapshot" in str(exc)

    # 4. Tax P&L XLSX produces actionable guidance error
    wb_pnl = openpyxl.Workbook()
    ws_pnl = wb_pnl.active
    assert ws_pnl is not None
    ws_pnl.append(["Symbol", "ISIN", "Entry Date", "Exit Date", "Quantity", "Buy Value", "Sell Value"])
    buf_pnl = io.BytesIO()
    wb_pnl.save(buf_pnl)
    wb_pnl.close()
    try:
        parse_zerodha_tradebook(buf_pnl.getvalue(), is_xlsx=True, filename="taxpnl.xlsx")
        raise AssertionError("Expected IngestionError for Tax P&L XLSX")
    except IngestionError as exc:
        assert "Tax P&L" in str(exc)


def test_zerodha_csv_spaced_headers_and_xls_error(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    try:
        csv_bytes = (
            b"Symbol,ISIN,Trade Date,Exchange,Segment,Buy/Sell,Qty.,Avg. Price,Trade ID\n"
            b"HDFCBANK,INE040A01034,2026-06-01,NSE,EQ,buy,5,1750.00,77001\n"
        )
        prev = preview_import(conn, csv_bytes, "spaced.csv")
        assert prev.source_kind == "zerodha_tradebook"
        assert prev.new_count == 1

        try:
            preview_import(conn, b"\xd0\xcf\x11\xe0dummy", "legacy.xls")
            raise AssertionError("Expected IngestionError for legacy .xls")
        except IngestionError as exc:
            assert ".xlsx" in str(exc)
    finally:
        conn.close()



def test_zerodha_missing_isin_notice_explains_exchange_ticker_fallback() -> None:
    parsed = parse_zerodha_tradebook(
        b"Symbol,ISIN,Trade Date,Exchange,Segment,Buy/Sell,Qty.,Avg. Price,Trade ID\\n"
        b"XYZ,,2026-06-01,NSE,EQ,buy,5,100.00,77001\\n"
    )
    notice = next(w for w in parsed.warnings if "ISIN" in w)
    assert "No ISIN was supplied for XYZ on NSE" in notice
    assert "NSE:XYZ" in notice
    assert "less unique than ISINs" in notice


def test_demat_cas_with_no_readable_accounts_is_refused() -> None:
    empty_nsdl = NSDLCASData(
        statement_period=StatementPeriod(**{"from": "01-Jan-2022", "to": "31-Jan-2022"}),
        investor_info=InvestorInfo(
            name="Test Investor",
            email="test@example.com",
            address="Test Address",
            mobile="9999999999",
        ),
        file_type=FileType.NSDL,
        accounts=[],
    )
    with patch(
        "chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf",
        return_value=empty_nsdl,
    ):
        with pytest.raises(
            IngestionError,
            match="Could not read any accounts or holdings from this NSDL CAS PDF",
        ):
            parse_cas_pdf(b"%PDF-1.4 empty nsdl")


def test_demat_cas_fof_is_not_misclassified_as_etf_from_truncated_name(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    data = NSDLCASData(
        statement_period=StatementPeriod(**{"from": "01-Nov-2026", "to": "30-Nov-2026"}),
        investor_info=InvestorInfo(
            name="Test Investor",
            email="test@example.com",
            address="Test Address",
            mobile="9999999999",
        ),
        file_type=FileType.CDSL,
        accounts=[
            DematAccount(
                name="Test Broker",
                type="CDSL Demat Account",
                dp_id="12081600",
                client_id="12345678",
                folios=1,
                balance=Decimal("2000"),
                owners=[DematOwner(name="Test Investor", PAN="ABCDE1234F")],
                equities=[],
                mutual_funds=[
                    MutualFund(
                        name="MOTILAL OSWAL NASDAQ 100",
                        isin="INF247L01718",
                        balance=Decimal("10"),
                        nav=Decimal("100"),
                        value=Decimal("1000"),
                    ),
                    MutualFund(
                        name="MOTILAL OSWAL NASDAQ 100 ETF",
                        isin="INF247L01700",
                        balance=Decimal("10"),
                        nav=Decimal("100"),
                        value=Decimal("1000"),
                    ),
                ],
                bonds=[],
            )
        ],
    )
    with patch(
        "chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf",
        return_value=data,
    ):
        raw = b"%PDF-1.4 cdsl fof"
        prev = preview_import(conn, raw, "cdsl_fof.pdf")
        commit_import(
            conn,
            cfg,
            prev,
            raw,
            pan_confirmations={u.account_key: "ABCDE1234F" for u in prev.unconfirmed_accounts},
        )
    ledger = load_ledger(conn)
    insts = [
        i
        for i in ledger.instruments.values()
        if i.isin in ("INF247L01718", "INF247L01700")
    ]
    assert len(insts) == 2
    assert all(i.kind == "mutual_fund" and i.effective_kind == "mutual_fund" for i in insts)
    conn.close()


def test_cams_cas_uses_known_isin_name_over_truncated_scheme_even_with_metadata() -> None:
    cams = CASData(
        statement_period=StatementPeriod(**{"from": "01-Nov-2026", "to": "30-Nov-2026"}),
        investor_info=InvestorInfo(
            name="Test Investor",
            email="test@example.com",
            address="Test Address",
            mobile="9999999999",
        ),
        cas_type=CASFileType.DETAILED,
        file_type=FileType.CAMS,
        folios=[
            Folio(
                folio="12345678/0",
                amc="Motilal Oswal Mutual Fund",
                PAN="ABCDE1234F",
                schemes=[
                    Scheme(
                        scheme="MOTILAL OSWAL NASDAQ 100",
                        rta_code="MOTILAL OSWAL NASDAQ 100",
                        rta="CAMS",
                        isin="INF247L01718",
                        amfi="145552",
                        type="DEBT",
                        open=Decimal("0"),
                        close=Decimal("10"),
                        close_calculated=Decimal("10"),
                        valuation=SchemeValuation(
                            date="30-Nov-2026",
                            nav=Decimal("100"),
                            cost=Decimal("1000"),
                            value=Decimal("1000"),
                        ),
                        transactions=[],
                    )
                ],
            )
        ],
    )
    with patch(
        "chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf",
        return_value=cams,
    ):
        parsed = parse_cas_pdf(b"%PDF-1.4 cams fof")
    inst = parsed.instruments["INF247L01718"]
    assert inst.kind == "mutual_fund"


def test_cdsl_account_with_balance_but_no_holdings_warns() -> None:
    data = NSDLCASData(
        statement_period=StatementPeriod(**{"from": "01-Nov-2026", "to": "30-Nov-2026"}),
        investor_info=InvestorInfo(
            name="Test Investor",
            email="test@example.com",
            address="Test Address",
            mobile="9999999999",
        ),
        file_type=FileType.CDSL,
        accounts=[
            DematAccount(
                name="Test Broker",
                type="CDSL Demat Account",
                dp_id="12081600",
                client_id="12345678",
                folios=1,
                balance=Decimal("1000"),
                owners=[DematOwner(name="Test Investor", PAN="ABCDE1234F")],
                equities=[],
                mutual_funds=[],
                bonds=[],
            )
        ],
    )
    with patch(
        "chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf",
        return_value=data,
    ):
        parsed = parse_cas_pdf(b"%PDF-1.4 cdsl empty holdings")
    assert any("no holdings rows were read" in w for w in parsed.warnings)


def test_demat_cas_with_only_nps_holdings_is_refused_plainly() -> None:
    nps_only = NSDLCASData(
        statement_period=StatementPeriod(**{"from": "01-Jan-2022", "to": "31-Jan-2022"}),
        investor_info=InvestorInfo(
            name="Test Investor",
            email="test@example.com",
            address="Test Address",
            mobile="9999999999",
        ),
        file_type=FileType.NSDL,
        accounts=[],
        nps=NPSAccount(
            pran="110000000041",
            nps_sp="PROT",
            value=Decimal("1000"),
            schemes=[
                NPSScheme(
                    scheme="Test Pension Tier I Scheme E",
                    units=Decimal("10"),
                    nav=Decimal("100"),
                    value=Decimal("1000"),
                )
            ],
        ),
    )
    with patch(
        "chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf",
        return_value=nps_only,
    ):
        with pytest.raises(IngestionError, match="contains only NPS holdings"):
            parse_cas_pdf(b"%PDF-1.4 nps only")


def test_parse_trade_time_refuses_impossible_offsets():
    parse = settlement.parse_trade_time_key
    # Offset more than 14 hours is impossible, both in ISO and in the printed date form.
    for text in (
        "2024-01-10T09:30:00+14:01",
        "2024-01-10T09:30:00+15:00",
        "2024-01-10T09:30:00-14:01",
        "10-01-2024 09:30:00 +14:01",
        "10-01-2024 09:30:00 +15:00",
        "10-01-2024 09:30:00 -15:00",
        "10-01-2024 09:30:00 +9999",
        "10-01-2024 09:30:00 +05:60",
    ):
        assert parse(text) is None, text
    # The largest valid offsets still work.
    assert parse("2024-01-10T09:30:00+14:00") == 3600 * 1_000_000
    assert parse("10-01-2024 09:30:00 +14:00") == 3600 * 1_000_000
    assert parse("10-01-2024 09:30:00 -14:00") == 18000 * 1_000_000
    # Converting at the date limits can overflow: treat as no readable time, never crash.
    for text in (
        "0001-01-01T00:00:00+14:00",
        "9999-12-31T23:59:59-14:00",
    ):
        assert parse(text) is None, text
    # The opposite edge offsets stay within the date range and still parse.
    assert parse("0001-01-01T00:00:00-14:00") == 70200 * 1_000_000
    assert parse("9999-12-31T23:59:59+14:00") == 55799 * 1_000_000


def test_parse_trade_time_collapses_whitespace_and_ignores_overlong_text():
    parse = settlement.parse_trade_time_key
    # Many spaces collapse first, so this is still just "10-01-2024 09:30".
    assert parse("10-01-2024" + " " * 300 + "09:30") == 34200 * 1_000_000
    # Longer than about 80 characters after collapsing gives up before regex matching.
    assert parse("a" * 100 + " 09:30") is None
    assert parse("x" * 200 + ":") is None
    # 300 spaces in a damaged cell does not make the parser quadratic.
    started = time.perf_counter()
    for _ in range(200):
        assert parse("10-01-2024" + " " * 300 + "x:") is None
    assert time.perf_counter() - started < 0.5


def test_pooled_instrument_kinds_is_gone():
    assert not hasattr(settlement, "POOLED_INSTRUMENT_KINDS")


BO = "1208160012345678"
HEAD = f"01~12081600~{BO}~ABCDE1234F~01012025~31032025\n"

HOLDING_07 = f"07~{BO}~INE040A01034~HDFC BANK LTD~125.000~10000.00~31032025"
HOLDING_04 = "04~INE040A01034~HDFC BANK LTD~125~43000.00~2025-03-31"
TXN_05 = "05~INE040A01034~HDFC BANK LTD~CR~2025-03-10~125~1720.00"
TXN_04 = f"04~TXN9001~{BO}~INE040A01034~HDFC BANK LTD~CR~10032025~125.000~2950.50~Market Purchase"
SHARE_02 = "02~INE040A01034~HDFC BANK LTD~S1~0~EQ\n"
TXN_04_SHARE = "04~10-03-2025~Market Purchase~C~125~125~S1~CS1~12345678~DIS1"


def _units(parsed):
    return [s.reported_units for s in parsed.snapshots] + [e.quantity for e in parsed.events]


@pytest.mark.parametrize(
    ("head", "row"),
    [
        (HEAD, HOLDING_07),
        (HEAD, HOLDING_04),
        (HEAD, TXN_05),
        (HEAD, TXN_04),
        (HEAD + SHARE_02, TXN_04_SHARE),
    ],
)
def test_row_cut_at_any_place_never_gives_other_units_or_dates(head, row):
    full = parse_cdsl_dpc9((head + row + "\n").encode())
    assert _units(full) == [Decimal("125")]
    assert _units(parse_cdsl_dpc9((head + row).encode())) == [Decimal("125")]
    days = {s.as_of for s in full.snapshots} | {e.trade_date for e in full.events}
    for end in range(len("04~"), len(row)):
        cut = parse_cdsl_dpc9((head + row[:end]).encode())
        assert _units(cut) in ([], [Decimal("125")]), row[:end]
        got = {s.as_of for s in cut.snapshots} | {e.trade_date for e in cut.events}
        assert got <= days | {date(2025, 3, 31)}, row[:end]
        # A value that may have lost digits is not kept as the value.
        for snap in cut.snapshots:
            assert snap.reported_value in (None, full.snapshots[0].reported_value), row[:end]
        if not _units(cut) and row[:end].count("~") >= 5:
            assert any("Line" in w for w in cut.warnings), row[:end]


SOT = (
    'BO ID,ISIN,Security Description,Txn Date,Debit/Credit,Quantity,Description\n'
    f"{BO},INE040A01034,HDFC BANK LTD,2025-03-10,CR,125,Market Purchase"
)
SOH = (
    "BO ID,ISIN,Security Description,Total Holding Quantity,Market Value (INR)\n"
    f'"{BO}","INE040A01034","HDFC BANK LTD","125","10000.00"'
)


@pytest.mark.parametrize("text", [SOT, SOH])
def test_udiff_row_cut_at_any_place_never_gives_other_units(text):
    start = text.index("\n") + 1
    assert _units(parse_cdsl_csv(text.encode())) == [Decimal("125")]
    full_value = [s.reported_value for s in parse_cdsl_csv(text.encode()).snapshots]
    for end in range(start + 30, len(text)):
        cut = parse_cdsl_csv(text[:end].encode())
        assert _units(cut) in ([], [Decimal("125")]), text[start:end]
        for snap in cut.snapshots:
            assert [snap.reported_value] in ([None], full_value), text[start:end]
        if not _units(cut):
            assert any("Row" in w for w in cut.warnings), text[start:end]


@pytest.mark.parametrize(
    "name",
    ["3M INDIA LIMITED", "NIFTY 50 BEES ETF", "360 ONE WAM LTD", "SGB JUN 2029 SR-I", "20 MICRONS-LIMITED"],
)
def test_share_name_is_not_a_demat_number(name):
    text = (
        HEAD
        + f"02~INE470A01017~{name}~S1~0~EQ\n"
        + "04~10-03-2025~Market Purchase~C~10~10~S1~CS1~12345678~DIS1\n"
        + SHARE_02
        + TXN_04_SHARE
        + f"\n07~{BO}~INE470A01017~{name}~10.000~1000.00~31032025\n"
        + f"07~INE040A01034~{name}~125.000~1000.00~31032025\n"
    )
    parsed = parse_cdsl_dpc9(text.encode())
    assert [a.external_id for a in parsed.accounts] == [BO]
    assert {e.account_key for e in parsed.events} == {f"demat:CDSL:{BO}"}
    assert {s.account_key for s in parsed.snapshots} == {f"demat:CDSL:{BO}"}


def test_address_is_not_a_demat_number():
    text = f'"BO ID","{BO}"\n"Address","12 MG ROAD PUNE"\n"Phone","020-2612 34567"\n\n' + SOT
    parsed = parse_cdsl_csv(text.encode())
    assert [a.external_id for a in parsed.accounts] == [BO]


@pytest.mark.parametrize("written", ["12081600-12345678", "12081600 12345678", BO])
def test_written_forms_of_a_demat_number_are_one_account(written):
    parsed = parse_cdsl_dpc9(f"01~{written}~ABCDE1234F~31102025\n{HOLDING_07}\n".encode())
    assert [a.external_id for a in parsed.accounts] == [BO]


def test_nsdl_number_is_a_demat_number():
    parsed = parse_cdsl_dpc9(b"01~IN300123-12345678~ABCDE1234F~31102025\n")
    assert [a.external_id for a in parsed.accounts] == ["IN30012312345678"]
