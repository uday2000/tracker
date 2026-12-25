"""Idempotent realistic Indian family demo dataset seeder (for QA, demos, and exploration)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from chavanni.core.clock import today_ist
from chavanni.core.db.connect import write_tx
from chavanni.core.ingest.parsers.cas_pdf import PARSER_VERSION as CAS_PARSER_VERSION
from chavanni.core.ingest.parsers.cdsl_dpc9 import PARSER_VERSION as CDSL_DPC9_PARSER_VERSION
from chavanni.core.ingest.parsers.zerodha import PARSER_VERSION as ZERODHA_PARSER_VERSION
from chavanni.core.ledger.user_actions import added_origin, record_added_row


def seed_demo_data(conn: sqlite3.Connection) -> dict[str, int]:
    """Seed an idempotent 2-PAN multi-crore Indian household portfolio if empty."""
    existing = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
    if existing > 0:
        return {"already_seeded": 1, "events": int(existing)}

    now = datetime.now(UTC).isoformat()
    today = today_ist()
    fy_start = date(today.year if today.month >= 4 else today.year - 1, 4, 1)
    fy_prev_end = date(fy_start.year, 3, 31)
    start_month = date(today.year - 3, today.month, 1)

    with write_tx(conn):
        # 1. Family PANs
        conn.execute(
            "INSERT OR IGNORE INTO pans (pan, label, is_primary, created_at) VALUES (?, ?, 1, ?)",
            ("ABCDE1234F", "Aarav (Primary)", now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO pans (pan, label, is_primary, created_at) VALUES (?, ?, 0, ?)",
            ("FGHIJ5678K", "Meera (Spouse)", now),
        )

        # 2. Accounts
        accounts_spec = [
            ("mf_folio", "PPFAS Mutual Fund", "10293847/01", "ABCDE1234F"),
            ("mf_folio", "HDFC Mutual Fund", "44991122/18", "ABCDE1234F"),
            ("mf_folio", "UTI Mutual Fund", "77123456/09", "ABCDE1234F"),
            ("mf_folio", "ICICI Prudential Mutual Fund", "66778899/04", "ABCDE1234F"),
            ("mf_folio", "Kotak Mutual Fund", "55889900/12", "FGHIJ5678K"),
            ("mf_folio", "Axis Mutual Fund", "33445566/07", "FGHIJ5678K"),
            ("mf_folio", "Mirae Asset Mutual Fund", "88224466/15", "FGHIJ5678K"),
            ("demat", "Zerodha", "ZRD-AARAV-01", "ABCDE1234F"),
            ("demat", "Zerodha", "ZRD-MEERA-02", "FGHIJ5678K"),
            ("fixed_income", "EPFO", "MH/BAN/0045123", "ABCDE1234F"),
            ("fixed_income", "SBI PPF", "PPF-30991122", "FGHIJ5678K"),
        ]
        acc_ids: dict[str, int] = {}
        for kind, inst_name, ext_id, pan in accounts_spec:
            conn.execute(
                """
                INSERT OR IGNORE INTO accounts (kind, institution, external_id, owner_pan, holding_pattern, owner_confirmed_at, status, created_at)
                VALUES (?, ?, ?, ?, 'single', ?, 'active', ?)
                """,
                (kind, inst_name, ext_id, pan, now, now),
            )
            acc_row = conn.execute(
                "SELECT id FROM accounts WHERE kind = ? AND institution = ? AND external_id = ?",
                (kind, inst_name, ext_id),
            ).fetchone()
            acc_ids[ext_id] = int(acc_row["id"])
            acc_ids[f"{kind}:{inst_name}:{ext_id}"] = int(acc_row["id"])

        # 3. Instruments (8 MFs, 12 Direct Stocks, Gold ETF, SGB, EPF, PPF, Benchmark)
        inst_specs = [
            # Mutual Funds
            ("PPFAS", "mutual_fund", "INF879O01027", "122639", None, "AMFI", "Parag Parikh Flexi Cap Fund - Direct Growth", "PPFAS Mutual Fund", "Equity Scheme", "Flexi Cap Fund", "direct", "growth", None, None, "0.63", Decimal("84.50")),
            ("HDFC_MID", "mutual_fund", "INF179K01XQ0", "118989", None, "AMFI", "HDFC Mid-Cap Opportunities Fund - Direct Growth", "HDFC Mutual Fund", "Equity Scheme", "Mid Cap Fund", "direct", "growth", None, None, "0.76", Decimal("188.40")),
            ("UTI_NIFTY", "mutual_fund", "INF789F01XA0", "120716", None, "AMFI", "UTI Nifty 50 Index Fund - Direct Growth", "UTI Mutual Fund", "Other Scheme", "Index Funds", "direct", "growth", None, None, "0.18", Decimal("164.20")),
            ("ICICI_BAL", "mutual_fund", "INF109K01Z48", "120256", None, "AMFI", "ICICI Prudential Equity & Debt Fund - Direct Growth", "ICICI Prudential Mutual Fund", "Hybrid Scheme", "Aggressive Hybrid Fund", "direct", "growth", None, None, "0.98", Decimal("382.50")),
            ("MIRAE_LARGE", "mutual_fund", "INF769K01BI1", "118834", None, "AMFI", "Mirae Asset Large & Midcap Fund - Direct Growth", "Mirae Asset Mutual Fund", "Equity Scheme", "Large & Mid Cap Fund", "direct", "growth", None, None, "0.56", Decimal("156.20")),
            ("KOTAK_ELSS", "mutual_fund", "INF174K01369", "120166", None, "AMFI", "Kotak ELSS Tax Saver Fund - Regular Growth", "Kotak Mutual Fund", "Equity Scheme", "ELSS", "regular", "growth", None, None, "1.78", Decimal("112.80")),
            ("AXIS_SMALL", "mutual_fund", "INF846K01K35", "125354", None, "AMFI", "Axis Small Cap Fund - Direct Growth", "Axis Mutual Fund", "Equity Scheme", "Small Cap Fund", "direct", "growth", None, None, "0.55", Decimal("104.30")),
            ("HDFC_LIQ", "mutual_fund", "INF179KB1HK0", "119091", None, "AMFI", "HDFC Liquid Fund - Direct Growth", "HDFC Mutual Fund", "Debt Scheme", "Liquid Fund", "direct", "growth", None, None, "0.20", Decimal("4980.00")),
            # Direct Indian Stocks & Gold ETF
            ("HDFCBANK", "equity", "INE040A01034", None, "HDFCBANK", "NSE", "HDFC Bank Ltd", None, "Equity", "Private Banks", None, None, "Financial Services", "Large Cap", None, Decimal("1785.00")),
            ("INFY", "equity", "INE009A01021", None, "INFY", "NSE", "Infosys Ltd", None, "Equity", "IT Services", None, None, "Information Technology", "Large Cap", None, Decimal("1920.00")),
            ("TCS", "equity", "INE467B01029", None, "TCS", "NSE", "Tata Consultancy Services Ltd", None, "Equity", "IT Services", None, None, "Information Technology", "Large Cap", None, Decimal("4190.00")),
            ("RELIANCE", "equity", "INE002A01018", None, "RELIANCE", "NSE", "Reliance Industries Ltd", None, "Equity", "Oil & Gas", None, None, "Energy", "Large Cap", None, Decimal("1295.00")),
            ("ICICIBANK", "equity", "INE090A01021", None, "ICICIBANK", "NSE", "ICICI Bank Ltd", None, "Equity", "Private Banks", None, None, "Financial Services", "Large Cap", None, Decimal("1310.00")),
            ("BHARTIARTL", "equity", "INE397D01024", None, "BHARTIARTL", "NSE", "Bharti Airtel Ltd", None, "Equity", "Telecom", None, None, "Telecom", "Large Cap", None, Decimal("1685.00")),
            ("LT", "equity", "INE018A01030", None, "LT", "NSE", "Larsen & Toubro Ltd", None, "Equity", "Engineering & Construction", None, None, "Industrials", "Large Cap", None, Decimal("3640.00")),
            ("M&M", "equity", "INE101A01026", None, "M&M", "NSE", "Mahindra & Mahindra Ltd", None, "Equity", "Automobiles", None, None, "Automobile", "Large Cap", None, Decimal("3045.00")),
            ("HAL", "equity", "INE066F01020", None, "HAL", "NSE", "Hindustan Aeronautics Ltd", None, "Equity", "Aerospace & Defense", None, None, "Industrials", "Mid Cap", None, Decimal("4420.00")),
            ("SUNPHARMA", "equity", "INE044A01036", None, "SUNPHARMA", "NSE", "Sun Pharmaceutical Industries Ltd", None, "Equity", "Pharmaceuticals", None, None, "Healthcare", "Large Cap", None, Decimal("1860.00")),
            ("ITC", "equity", "INE154A01025", None, "ITC", "NSE", "ITC Ltd", None, "Equity", "FMCG", None, None, "Consumer Staples", "Large Cap", None, Decimal("478.00")),
            ("WIPRO", "equity", "INE075A01022", None, "WIPRO", "NSE", "Wipro Ltd", None, "Equity", "IT Services", None, None, "Information Technology", "Large Cap", None, Decimal("262.00")),
            ("ASIANPAINT", "equity", "INE021A01026", None, "ASIANPAINT", "NSE", "Asian Paints Ltd", None, "Equity", "Paints", None, None, "Materials", "Large Cap", None, Decimal("2410.00")),
            ("GOLDBEES", "etf", "INF204KB17I5", None, "GOLDBEES", "NSE", "Nippon India ETF Gold BeES", "Nippon India", "Exchange Traded Funds (ETFs)", "Gold ETF", None, None, "Gold", "Commodity", "0.79", Decimal("64.80")),
            # SGB, EPF, PPF
            ("SGB", "sgb", "IN0020200195", None, "SGBSEP28VI", "NSE", "Sovereign Gold Bond 2.50% Sep 2028", "RBI", "Sovereign Gold Bond", "SGB", None, None, "Gold", "Sovereign", None, Decimal("7850.00")),
            ("EPF", "epf", None, None, "EPF-AARAV", "EPFO", "Employees' Provident Fund (Aarav)", "EPFO", "Provident Fund", "EPF", None, None, "Fixed Income", "Fixed Income", None, Decimal("1.00")),
            ("PPF", "ppf", None, None, "PPF-MEERA", "SBI", "Public Provident Fund (Meera)", "SBI", "Provident Fund", "PPF", None, None, "Fixed Income", "Fixed Income", None, Decimal("1.00")),
            # Benchmark
            ("NIFTY50", "benchmark", None, None, "NIFTY50", "NSE", "Nifty 50 TRI Proxy", None, "Index", "Benchmark", None, None, None, None, None, Decimal("24650.00")),
        ]

        inst_ids: dict[str, int] = {}
        latest_px: dict[str, Decimal] = {}
        for key, kind, isin, amfi, ticker, exch, name, amc, cat, sub, plan, opt, sec, mcap, ter, cur_px in inst_specs:
            existing_inst = (
                conn.execute("SELECT id FROM instruments WHERE isin = ?", (isin,)).fetchone()
                if isin
                else conn.execute(
                    "SELECT id FROM instruments WHERE kind = ? AND ticker = ?", (kind, ticker)
                ).fetchone()
            )
            if existing_inst is not None:
                iid = int(existing_inst["id"])
            else:
                cur = conn.execute(
                    """
                    INSERT INTO instruments (
                        kind, isin, amfi_code, ticker, exchange, name, amc,
                        category, sub_category, plan_type, option_type, sector, market_cap, ter, currency
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'INR')
                    """,
                    (kind, isin, amfi, ticker, exch, name, amc, cat, sub, plan, opt, sec, mcap, ter),
                )
                iid = int(cur.lastrowid)
            inst_ids[key] = iid
            latest_px[key] = cur_px

        # 31-Jan-2018 grandfathering FMVs for pre-2018 holdings
        conn.execute("INSERT OR IGNORE INTO nav_2018_01_31 (instrument_id, fmv, source) VALUES (?, '24.85', 'amfi_seed')", (inst_ids["PPFAS"],))
        conn.execute("INSERT OR IGNORE INTO nav_2018_01_31 (instrument_id, fmv, source) VALUES (?, '1810.00', 'nse_seed')", (inst_ids["HDFCBANK"],))
        conn.execute("INSERT OR IGNORE INTO nav_2018_01_31 (instrument_id, fmv, source) VALUES (?, '1140.00', 'nse_seed')", (inst_ids["INFY"],))

        # Corporate actions: INFY 1:1 bonus (2018-09-04) & RELIANCE 1:1 bonus (2024-10-28)
        conn.execute(
            """
            INSERT OR IGNORE INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, ratio_den, source, created_at)
            VALUES (?, 'BONUS', '2018-09-04', '1', '1', 'nse_corporate', ?)
            """,
            (inst_ids["INFY"], now),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, ratio_den, source, created_at)
            VALUES (?, 'BONUS', '2024-10-28', '1', '1', 'nse_corporate', ?)
            """,
            (inst_ids["RELIANCE"], now),
        )

        # Distinct price-trajectory profiles per instrument over 37 months for crisp TWR vs benchmark chart
        curve_profile: dict[str, tuple[str, int]] = {
            "PPFAS": ("0.63", 0),
            "HDFC_MID": ("0.58", 1),
            "UTI_NIFTY": ("0.73", 2),
            "ICICI_BAL": ("0.66", 3),
            "MIRAE_LARGE": ("0.64", 4),
            "KOTAK_ELSS": ("0.71", 1),
            "AXIS_SMALL": ("0.60", 2),
            "HDFC_LIQ": ("0.81", 0),
            "HDFCBANK": ("0.84", 3),
            "INFY": ("0.76", 4),
            "TCS": ("0.79", 1),
            "RELIANCE": ("0.78", 2),
            "ICICIBANK": ("0.68", 0),
            "BHARTIARTL": ("0.56", 1),
            "LT": ("0.62", 3),
            "M&M": ("0.54", 4),
            "HAL": ("0.48", 2),
            "SUNPHARMA": ("0.61", 0),
            "ITC": ("0.77", 3),
            "ASIANPAINT": ("1.21", 2),
            "GOLDBEES": ("0.69", 4),
            "SGB": ("0.69", 4),
            "NIFTY50": ("0.73", 2),
        }
        mf_keys = {"PPFAS", "HDFC_MID", "UTI_NIFTY", "ICICI_BAL", "MIRAE_LARGE", "KOTAK_ELSS", "AXIS_SMALL", "HDFC_LIQ"}

        for m_idx in range(38):
            d = start_month + timedelta(days=m_idx * 30)
            if d > today:
                d = today
            progress = Decimal(min(m_idx, 37)) / Decimal(37)
            for key, cur_px in latest_px.items():
                if key in ("EPF", "PPF"):
                    continue
                start_fac_s, phase = curve_profile.get(key, ("0.72", 0))
                start_fac = Decimal(start_fac_s)
                if key == "HDFC_LIQ":
                    wave = Decimal("1")
                else:
                    wave = Decimal("1") + Decimal(str((((m_idx + phase) % 6) - 2.5) * 0.011))
                px = (cur_px * (start_fac + (Decimal("1") - start_fac) * progress) * wave).quantize(Decimal("0.01"))
                if m_idx == 37:
                    px = cur_px
                prev = (px * Decimal("0.994")).quantize(Decimal("0.01"))
                src = "amfi_nav" if key in mf_keys else ("yahoo_nse" if key == "NIFTY50" else "nse_bhavcopy")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO prices (instrument_id, as_of, source, price, prev_close, currency)
                    VALUES (?, ?, ?, ?, ?, 'INR')
                    """,
                    (inst_ids[key], d.isoformat(), src, str(px), str(prev)),
                )
        # Ensure exact latest price on today
        for key, cur_px in latest_px.items():
            if key in ("EPF", "PPF"):
                continue
            prev = (cur_px * Decimal("0.992")).quantize(Decimal("0.01"))
            src = "amfi_nav" if key in mf_keys else ("yahoo_nse" if key == "NIFTY50" else "nse_bhavcopy")
            conn.execute(
                """
                INSERT OR REPLACE INTO prices (instrument_id, as_of, source, price, prev_close, currency)
                VALUES (?, ?, ?, ?, ?, 'INR')
                """,
                (inst_ids[key], today.isoformat(), src, str(cur_px), str(prev)),
            )

        # Import file records for Freshness chips & Reconcile
        floor = conn.execute("SELECT COALESCE(MAX(id), 0) FROM ledger_events").fetchone()[0]

        demo_summary = json.dumps({"ledger_id_floor": floor, "demo": True})

        imp_cas = conn.execute(
            "INSERT INTO import_files (sha256, filename, parser_version, source_kind, imported_at, status, summary) VALUES ('demo_cas_sha', 'cams_kfintech_family_cas.pdf', ?, 'cas_cams', ?, 'committed', ?)",
            (CAS_PARSER_VERSION, (today - timedelta(days=4)).isoformat() + "T10:00:00+00:00", demo_summary),
        ).lastrowid
        imp_zrd = conn.execute(
            "INSERT INTO import_files (sha256, filename, parser_version, source_kind, imported_at, status, summary) VALUES ('demo_zrd_sha', 'zerodha_tradebook_2026.csv', ?, 'zerodha_tradebook', ?, 'committed', ?)",
            (ZERODHA_PARSER_VERSION, (today - timedelta(days=6)).isoformat() + "T10:00:00+00:00", demo_summary),
        ).lastrowid
        imp_cdsl = conn.execute(
            "INSERT INTO import_files (sha256, filename, parser_version, source_kind, imported_at, status, summary) VALUES ('demo_cdsl_sha', 'cdsl_easi_transactions.txt', ?, 'cdsl_dpc9', ?, 'committed', ?)",
            (CDSL_DPC9_PARSER_VERSION, (today - timedelta(days=42)).isoformat() + "T10:00:00+00:00", demo_summary),
        ).lastrowid

        events_added = 0

        def add_ev(acc_key: str, inst_key: str, ev_type: str, td: date, qty: str, px: str, amt: str, fees: str = "0", src: str = "cas_cams", imp_id: int | None = None, detail: dict | None = None) -> None:
            nonlocal events_added
            d_json = json.dumps(detail or {})
            dk = hashlib.sha256(f"{acc_key}|{inst_key}|{ev_type}|{td.isoformat()}|{qty}|{amt}|{events_added}".encode()).hexdigest()[:32]
            event_id = conn.execute(
                """
                INSERT INTO ledger_events (
                    event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees,
                    currency, source_kind, import_file_id, dedup_key, occurrence_index, detail, created_at, origin
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'INR', ?, ?, ?, 0, ?, ?, ?)
                """,
                (ev_type, acc_ids[acc_key], inst_ids[inst_key], td.isoformat(), qty, px, amt, fees, src, imp_id, dk, d_json, now, added_origin(conn) if imp_id is None else None),
            ).lastrowid
            if imp_id is None:  # entered by hand, as far as an undo is concerned
                record_added_row(conn, conn.execute("SELECT * FROM ledger_events WHERE id = ?", (event_id,)).fetchone())
            events_added += 1

        # Mutual Funds (~₹2.18 Cr)
        # PPFAS: Pre-2018 grandfathered lot + 28 monthly SIPs + current-FY LTCG sale
        add_ev("10293847/01", "PPFAS", "BUY", date(2017, 6, 15), "15000.000", "21.50", "322500.00", "0", "cas_cams", imp_cas)
        sip_start_ppfas = today - timedelta(days=900)
        for m in range(28):
            sd = sip_start_ppfas + timedelta(days=m * 30)
            if sd >= today - timedelta(days=60):
                break
            nav = Decimal("57.20") + Decimal(m) * Decimal("0.92")
            units = (Decimal("120000") / nav).quantize(Decimal("0.001"))
            add_ev("10293847/01", "PPFAS", "BUY", sd, str(units), str(nav), "120000.00", "6.00", "cas_cams", imp_cas)
        add_ev("10293847/01", "PPFAS", "SELL", max(fy_start, today - timedelta(days=55)), "4500.000", "81.20", "365400.00", "0", "cas_cams", imp_cas, {"stt": "3.65"})

        # HDFC Mid-Cap Opportunities: 22 monthly SIPs
        sip_start_mid = today - timedelta(days=720)
        for m in range(22):
            sd = sip_start_mid + timedelta(days=m * 30)
            if sd >= today:
                break
            nav = Decimal("134.00") + Decimal(m) * Decimal("2.45")
            units = (Decimal("110000") / nav).quantize(Decimal("0.001"))
            add_ev("44991122/18", "HDFC_MID", "BUY", sd, str(units), str(nav), "110000.00", "5.50", "cas_cams", imp_cas)

        # UTI Nifty 50 Index: 22,000 units
        add_ev("77123456/09", "UTI_NIFTY", "BUY", date(today.year - 3, 2, 10), "14000.000", "118.40", "1657600.00", "82.88", "cas_cams", imp_cas)
        add_ev("77123456/09", "UTI_NIFTY", "BUY", date(today.year - 1, 8, 12), "8000.000", "146.50", "1172000.00", "58.60", "cas_cams", imp_cas)

        # ICICI Prudential Equity & Debt (Aggressive Hybrid): 5,000 units
        add_ev("66778899/04", "ICICI_BAL", "BUY", date(today.year - 2, 4, 18), "3200.000", "288.00", "921600.00", "46.08", "cas_cams", imp_cas)
        add_ev("66778899/04", "ICICI_BAL", "BUY", date(today.year - 1, 5, 22), "1800.000", "336.00", "604800.00", "30.24", "cas_cams", imp_cas)

        # HDFC Liquid (Section 50AA post-Apr 2023) + current-FY partial sale
        add_ev("44991122/18", "HDFC_LIQ", "BUY", max(date(2023, 5, 1), today - timedelta(days=420)), "420.000", "4615.00", "1938300.00", "96.90", "cas_cams", imp_cas)
        add_ev("44991122/18", "HDFC_LIQ", "SELL", max(fy_start, today - timedelta(days=45)), "70.000", "4895.00", "342650.00", "0", "cas_cams", imp_cas)

        # Spouse MFs: Kotak ELSS (Regular Plan — triggers regular-plan drag alert), Mirae Asset Large & Midcap, Axis Small Cap
        add_ev("55889900/12", "KOTAK_ELSS", "BUY", date(today.year - 2, 3, 20), "16000.000", "91.50", "1464000.00", "73.20", "cas_cams", imp_cas)
        add_ev("88224466/15", "MIRAE_LARGE", "BUY", date(today.year - 2, 7, 14), "9000.000", "121.40", "1092600.00", "54.63", "cas_cams", imp_cas)
        add_ev("88224466/15", "MIRAE_LARGE", "BUY", date(today.year - 1, 9, 10), "5000.000", "139.20", "696000.00", "34.80", "cas_cams", imp_cas)

        sip_start_small = today - timedelta(days=620)
        for m in range(20):
            sd = sip_start_small + timedelta(days=m * 30)
            if sd >= today:
                break
            nav = Decimal("78.50") + Decimal(m) * Decimal("1.30")
            units = (Decimal("90000") / nav).quantize(Decimal("0.001"))
            add_ev("33445566/07", "AXIS_SMALL", "BUY", sd, str(units), str(nav), "90000.00", "4.50", "cas_cams", imp_cas)

        # Direct NSE Stocks & Gold ETF (~₹1.67 Cr)
        # Aarav's Demat
        add_ev("ZRD-AARAV-01", "HDFCBANK", "BUY", date(2017, 9, 10), "750", "1740.00", "1305000.00", "650.00", "zerodha_tradebook", imp_zrd)
        add_ev("ZRD-AARAV-01", "HDFCBANK", "BUY", today - timedelta(days=450), "600", "1615.00", "969000.00", "485.00", "zerodha_tradebook", imp_zrd)
        add_ev("ZRD-AARAV-01", "HDFCBANK", "SELL", max(fy_start, today - timedelta(days=25)), "150", "1745.00", "261750.00", "130.00", "zerodha_tradebook", imp_zrd, {"stt": "261.75"})
        add_ev("ZRD-AARAV-01", "INFY", "BUY", date(2017, 11, 20), "400", "975.00", "390000.00", "195.00", "zerodha_tradebook", imp_zrd)
        add_ev("ZRD-AARAV-01", "TCS", "BUY", date(today.year - 2, 6, 8), "300", "3580.00", "1074000.00", "537.00", "zerodha_tradebook", imp_zrd)
        add_ev("ZRD-AARAV-01", "RELIANCE", "BUY", min(date(today.year - 3, 5, 11), date(2024, 5, 11)), "700", "2420.00", "1694000.00", "847.00", "zerodha_tradebook", imp_zrd)
        add_ev("ZRD-AARAV-01", "ICICIBANK", "BUY", date(today.year - 2, 1, 18), "750", "1015.00", "761250.00", "380.00", "zerodha_tradebook", imp_zrd)
        add_ev("ZRD-AARAV-01", "BHARTIARTL", "BUY", date(today.year - 2, 4, 11), "700", "1085.00", "759500.00", "380.00", "zerodha_tradebook", imp_zrd)
        add_ev("ZRD-AARAV-01", "LT", "BUY", date(today.year - 2, 9, 19), "300", "2790.00", "837000.00", "418.00", "zerodha_tradebook", imp_zrd)
        add_ev("ZRD-AARAV-01", "M&M", "BUY", date(today.year - 2, 11, 6), "300", "1940.00", "582000.00", "291.00", "zerodha_tradebook", imp_zrd)
        add_ev("ZRD-AARAV-01", "HAL", "BUY", today - timedelta(days=310), "200", "3180.00", "636000.00", "318.00", "zerodha_tradebook", imp_zrd)
        add_ev("ZRD-AARAV-01", "GOLDBEES", "BUY", date(today.year - 2, 10, 24), "22000", "51.80", "1139600.00", "570.00", "zerodha_tradebook", imp_zrd)

        # Meera's Demat (including Asian Paints for tax-loss harvesting demo)
        add_ev("ZRD-MEERA-02", "ITC", "BUY", date(today.year - 2, 8, 18), "2200", "438.00", "963600.00", "482.00", "zerodha_tradebook", imp_zrd)
        add_ev("ZRD-MEERA-02", "ICICIBANK", "BUY", today - timedelta(days=190), "550", "1215.00", "668250.00", "334.00", "zerodha_tradebook", imp_zrd)
        add_ev("ZRD-MEERA-02", "SUNPHARMA", "BUY", date(today.year - 2, 2, 22), "550", "1340.00", "737000.00", "368.00", "zerodha_tradebook", imp_zrd)
        add_ev("ZRD-MEERA-02", "ASIANPAINT", "BUY", date(today.year - 1, 7, 9), "300", "2960.00", "888000.00", "444.00", "zerodha_tradebook", imp_zrd)

        # Holdings a statement listed without what was paid or when (issue #13): a demat CAS
        # opening balance, part of it sold this FY, and an inter-depository credit. Their cost and
        # purchase date stay unknown until entered, so they are left out of costs, gains and XIRR.
        opening_date = today - timedelta(days=200)
        add_ev(
            "ZRD-AARAV-01", "WIPRO", "OPENING_LOT", opening_date, "1200", "240.00", "288000.00", "0",
            "cas_cdsl", imp_cdsl,
            {"demat_opening_balance": True, "cost_known": False, "acquired_known": False},
        )
        conn.execute(
            "INSERT INTO statement_snapshots (import_file_id, account_id, instrument_id, as_of, reported_units, reported_value, source_kind) VALUES (?, ?, ?, ?, '1200', '288000.00', 'cas_cdsl')",
            (imp_cdsl, acc_ids["ZRD-AARAV-01"], inst_ids["WIPRO"], opening_date.isoformat()),
        )
        add_ev(
            "ZRD-AARAV-01", "WIPRO", "SELL", max(fy_start, today - timedelta(days=35)), "400", "268.00", "107200.00", "54.00",
            "zerodha_tradebook", imp_zrd, {"stt": "107.20"},
        )
        add_ev(
            "ZRD-AARAV-01", "LT", "TRANSFER_IN", today - timedelta(days=120), "50", "0", "0", "0",
            "cdsl_dpc9", imp_cdsl,
            {"cdsl_depository_txn": True, "description": "INTER DEPOSITORY CREDIT", "cost_known": False, "acquired_known": False},
        )

        # SGB Primary + Secondary + Half-yearly 2.5% Coupon Interest
        add_ev("ZRD-AARAV-01", "SGB", "SGB_ISSUE", date(2020, 9, 8), "180", "5117.00", "921060.00", "0", "chavanni_csv", None)
        add_ev("ZRD-AARAV-01", "SGB", "BUY", date(2023, 11, 14), "70", "6180.00", "432600.00", "216.00", "zerodha_tradebook", imp_zrd)
        add_ev("ZRD-AARAV-01", "SGB", "INTEREST", max(fy_start, today - timedelta(days=30)), "250", "63.96", "15990.00", "0", "manual", None)

        # Current-FY Equity Dividends spread across months (Aarav & Meera)
        add_ev("ZRD-AARAV-01", "HDFCBANK", "DIVIDEND", max(fy_start, today - timedelta(days=175)), "1350", "19.50", "26325.00", "0", "manual", None)
        add_ev("ZRD-AARAV-01", "INFY", "DIVIDEND", max(fy_start, today - timedelta(days=140)), "800", "22.00", "17600.00", "0", "manual", None)
        add_ev("ZRD-AARAV-01", "TCS", "DIVIDEND", max(fy_start, today - timedelta(days=105)), "300", "28.00", "8400.00", "0", "manual", None)
        add_ev("ZRD-AARAV-01", "LT", "DIVIDEND", max(fy_start, today - timedelta(days=75)), "300", "28.00", "8400.00", "0", "manual", None)
        add_ev("ZRD-MEERA-02", "ITC", "DIVIDEND", max(fy_start, today - timedelta(days=45)), "2200", "7.50", "16500.00", "0", "manual", None)
        add_ev("ZRD-MEERA-02", "SUNPHARMA", "DIVIDEND", max(fy_start, today - timedelta(days=20)), "550", "13.50", "7425.00", "0", "manual", None)
        add_ev("ZRD-MEERA-02", "ICICIBANK", "DIVIDEND", max(fy_start, today - timedelta(days=10)), "550", "10.00", "5500.00", "0", "manual", None)

        # EPF (>₹2.5L/yr employee contribution taxable-interest split) & PPF (~₹50L combined)
        add_ev("MH/BAN/0045123", "EPF", "OPENING_LOT", date(fy_prev_end.year - 2, 4, 1), "1", "1", "1350000.00", "0", "manual", None, {"taxable_corpus": "0"})
        for yr_off, emp_amt, tot_amt, int_amt in (
            (2, "340000.00", "500000.00", "142000.00"),
            (1, "380000.00", "560000.00", "198000.00"),
        ):
            c_date = date(fy_prev_end.year - yr_off, 4, 30)
            i_date = date(fy_prev_end.year - yr_off + 1, 3, 31)
            employer_amt = format(Decimal(tot_amt) - Decimal(emp_amt), "f")
            add_ev("MH/BAN/0045123", "EPF", "CONTRIBUTION", c_date, "1", "1", tot_amt, "0", "manual", None, {"employee_amount": emp_amt, "employer_amount": employer_amt})
            add_ev("MH/BAN/0045123", "EPF", "INTEREST", i_date, "1", "1", int_amt, "0", "manual", None)
        if today > fy_start + timedelta(days=30):
            add_ev("MH/BAN/0045123", "EPF", "CONTRIBUTION", fy_start + timedelta(days=29), "1", "1", "380000.00", "0", "manual", None, {"employee_amount": "260000.00", "employer_amount": "120000.00"})

        add_ev("PPF-30991122", "PPF", "OPENING_LOT", date(fy_prev_end.year - 2, 4, 1), "1", "1", "850000.00", "0", "manual", None)
        add_ev("PPF-30991122", "PPF", "CONTRIBUTION", date(fy_prev_end.year - 2, 4, 5), "1", "1", "150000.00", "0", "manual", None)
        add_ev("PPF-30991122", "PPF", "INTEREST", date(fy_prev_end.year - 1, 3, 31), "1", "1", "71000.00", "0", "manual", None)
        add_ev("PPF-30991122", "PPF", "CONTRIBUTION", date(fy_prev_end.year - 1, 4, 5), "1", "1", "150000.00", "0", "manual", None)
        add_ev("PPF-30991122", "PPF", "INTEREST", fy_prev_end, "1", "1", "86500.00", "0", "manual", None)
        if today > fy_start + timedelta(days=5):
            add_ev("PPF-30991122", "PPF", "CONTRIBUTION", fy_start + timedelta(days=4), "1", "1", "150000.00", "0", "manual", None)

        # Statement snapshots for Reconcile: each matches the ledger on its statement date.
        snap_date = today - timedelta(days=4)
        conn.execute(
            "INSERT INTO statement_snapshots (import_file_id, account_id, instrument_id, as_of, reported_units, reported_value, source_kind) VALUES (?, ?, ?, ?, '22000.000', '3612400.00', 'cas_cams')",
            (imp_cas, acc_ids["77123456/09"], inst_ids["UTI_NIFTY"], snap_date.isoformat()),
        )
        conn.execute(
            "INSERT INTO statement_snapshots (import_file_id, account_id, instrument_id, as_of, reported_units, reported_value, source_kind) VALUES (?, ?, ?, ?, '16000.000', '1804800.00', 'cas_cams')",
            (imp_cas, acc_ids["55889900/12"], inst_ids["KOTAK_ELSS"], snap_date.isoformat()),
        )
        conn.execute(
            "INSERT INTO statement_snapshots (import_file_id, account_id, instrument_id, as_of, reported_units, reported_value, source_kind) VALUES (?, ?, ?, ?, '14000.000', '2186800.00', 'cas_cams')",
            (imp_cas, acc_ids["88224466/15"], inst_ids["MIRAE_LARGE"], snap_date.isoformat()),
        )
        axis_rows = conn.execute(
            "SELECT quantity FROM ledger_events WHERE account_id = ? AND instrument_id = ?",
            (acc_ids["33445566/07"], inst_ids["AXIS_SMALL"]),
        ).fetchall()
        axis_computed = sum((Decimal(str(r[0])) for r in axis_rows), Decimal("0"))
        conn.execute(
            "INSERT INTO statement_snapshots (import_file_id, account_id, instrument_id, as_of, reported_units, source_kind) VALUES (?, ?, ?, ?, ?, 'cas_cams')",
            (imp_cas, acc_ids["33445566/07"], inst_ids["AXIS_SMALL"], snap_date.isoformat(), f"{axis_computed:.3f}"),
        )
        # CDSL DPC9 snapshots for stocks
        for tk, qty_s in (("HDFCBANK", "1200"), ("INFY", "800"), ("RELIANCE", "1400"), ("BHARTIARTL", "700")):
            conn.execute(
                "INSERT INTO statement_snapshots (import_file_id, account_id, instrument_id, as_of, reported_units, source_kind) VALUES (?, ?, ?, ?, ?, 'cdsl_dpc9')",
                (imp_cdsl, acc_ids["ZRD-AARAV-01"], inst_ids[tk], (today - timedelta(days=10)).isoformat(), qty_s),
            )

        # Import file coverage (dates each statement covers, per account) for Data Health.
        cas_start = today - timedelta(days=365)
        cas_end = snap_date
        for ext in (
            "10293847/01", "44991122/18", "77123456/09", "66778899/04",
            "55889900/12", "33445566/07", "88224466/15",
        ):
            conn.execute(
                "INSERT OR REPLACE INTO import_file_coverage (import_file_id, account_id, coverage_start, coverage_end) VALUES (?, ?, ?, ?)",
                (imp_cas, acc_ids[ext], cas_start.isoformat(), cas_end.isoformat()),
            )
        for ext in ("ZRD-AARAV-01", "ZRD-MEERA-02"):
            conn.execute(
                "INSERT OR REPLACE INTO import_file_coverage (import_file_id, account_id, coverage_start, coverage_end) VALUES (?, ?, ?, ?)",
                (imp_zrd, acc_ids[ext], (today - timedelta(days=1100)).isoformat(), (today - timedelta(days=6)).isoformat()),
            )
        conn.execute(
            "INSERT OR REPLACE INTO import_file_coverage (import_file_id, account_id, coverage_start, coverage_end) VALUES (?, ?, ?, ?)",
            (imp_cdsl, acc_ids["ZRD-AARAV-01"], (today - timedelta(days=90)).isoformat(), (today - timedelta(days=10)).isoformat()),
        )

        # MF underlying portfolio disclosures (for Look-through & SEBI Feb-2026 Overlap Matrix)
        month = today.strftime("%Y-%m")
        mf_portfolios = {
            "PPFAS": [
                ("INE040A01034", "HDFC Bank Ltd", "8.4", "Financial Services", "Large Cap"),
                ("INE090A01021", "ICICI Bank Ltd", "5.9", "Financial Services", "Large Cap"),
                ("INE154A01025", "ITC Ltd", "4.8", "Consumer Staples", "Large Cap"),
                ("INE009A01021", "Infosys Ltd", "4.2", "Information Technology", "Large Cap"),
                ("INE467B01029", "Tata Consultancy Services Ltd", "3.9", "Information Technology", "Large Cap"),
                ("INE238A01034", "Axis Bank Ltd", "4.1", "Financial Services", "Large Cap"),
                ("INE397D01024", "Bharti Airtel Ltd", "4.5", "Telecom", "Large Cap"),
                ("INE018A01030", "Larsen & Toubro Ltd", "3.6", "Industrials", "Large Cap"),
            ],
            "UTI_NIFTY": [
                ("INE040A01034", "HDFC Bank Ltd", "11.8", "Financial Services", "Large Cap"),
                ("INE090A01021", "ICICI Bank Ltd", "8.2", "Financial Services", "Large Cap"),
                ("INE002A01018", "Reliance Industries Ltd", "8.6", "Energy", "Large Cap"),
                ("INE009A01021", "Infosys Ltd", "5.8", "Information Technology", "Large Cap"),
                ("INE467B01029", "Tata Consultancy Services Ltd", "4.1", "Information Technology", "Large Cap"),
                ("INE154A01025", "ITC Ltd", "4.0", "Consumer Staples", "Large Cap"),
                ("INE397D01024", "Bharti Airtel Ltd", "3.9", "Telecom", "Large Cap"),
                ("INE018A01030", "Larsen & Toubro Ltd", "3.8", "Industrials", "Large Cap"),
            ],
            "KOTAK_ELSS": [
                ("INE040A01034", "HDFC Bank Ltd", "9.1", "Financial Services", "Large Cap"),
                ("INE090A01021", "ICICI Bank Ltd", "7.4", "Financial Services", "Large Cap"),
                ("INE002A01018", "Reliance Industries Ltd", "6.2", "Energy", "Large Cap"),
                ("INE009A01021", "Infosys Ltd", "5.3", "Information Technology", "Large Cap"),
                ("INE018A01030", "Larsen & Toubro Ltd", "4.4", "Industrials", "Large Cap"),
                ("INE238A01034", "Axis Bank Ltd", "3.5", "Financial Services", "Large Cap"),
                ("INE585B01010", "Maruti Suzuki India Ltd", "3.1", "Automobile", "Large Cap"),
            ],
            "MIRAE_LARGE": [
                ("INE040A01034", "HDFC Bank Ltd", "7.6", "Financial Services", "Large Cap"),
                ("INE090A01021", "ICICI Bank Ltd", "6.5", "Financial Services", "Large Cap"),
                ("INE397D01024", "Bharti Airtel Ltd", "4.8", "Telecom", "Large Cap"),
                ("INE018A01030", "Larsen & Toubro Ltd", "4.6", "Industrials", "Large Cap"),
                ("INE044A01036", "Sun Pharmaceutical Industries Ltd", "3.8", "Healthcare", "Large Cap"),
                ("INE009A01021", "Infosys Ltd", "4.3", "Information Technology", "Large Cap"),
                ("INE263A01024", "Bharat Electronics Ltd", "3.4", "Industrials", "Mid Cap"),
            ],
            "ICICI_BAL": [
                ("INE040A01034", "HDFC Bank Ltd", "6.8", "Financial Services", "Large Cap"),
                ("INE090A01021", "ICICI Bank Ltd", "6.1", "Financial Services", "Large Cap"),
                ("INE002A01018", "Reliance Industries Ltd", "5.4", "Energy", "Large Cap"),
                ("INE397D01024", "Bharti Airtel Ltd", "4.2", "Telecom", "Large Cap"),
                ("INE044A01036", "Sun Pharmaceutical Industries Ltd", "3.5", "Healthcare", "Large Cap"),
                ("INE101A01026", "Mahindra & Mahindra Ltd", "3.3", "Automobile", "Large Cap"),
            ],
            "HDFC_MID": [
                ("INE066F01020", "Hindustan Aeronautics Ltd", "4.5", "Industrials", "Mid Cap"),
                ("INE361B01024", "Divi's Laboratories Ltd", "3.9", "Healthcare", "Mid Cap"),
                ("INE028A01039", "Bank of Baroda", "3.6", "Financial Services", "Mid Cap"),
                ("INE775A01035", "Samvardhana Motherson", "3.4", "Automobile", "Mid Cap"),
                ("INE669C01036", "Tech Mahindra Ltd", "3.2", "Information Technology", "Mid Cap"),
                ("INE263A01024", "Bharat Electronics Ltd", "4.1", "Industrials", "Mid Cap"),
            ],
            "AXIS_SMALL": [
                ("INE118H01025", "BSE Ltd", "4.8", "Financial Services", "Small Cap"),
                ("INE372A01015", "Apar Industries Ltd", "3.1", "Industrials", "Small Cap"),
                ("INE414G01012", "Muthoot Finance Ltd", "3.2", "Financial Services", "Mid Cap"),
                ("INE881D01027", "Oracle Financial Services", "3.5", "Information Technology", "Mid Cap"),
                ("INE935N01020", "Dixon Technologies", "3.8", "Consumer Discretionary", "Mid Cap"),
                ("INE066F01020", "Hindustan Aeronautics Ltd", "2.6", "Industrials", "Mid Cap"),
            ],
        }
        for skey, rows in mf_portfolios.items():
            # Make the demo funds fully listed: 95% in the listed shares and 5% in a listed cash
            # row (never call an unlisted remainder cash or debt).
            total_w = sum((Decimal(wt) for _hisin, _hname, wt, _sec, _mcap in rows), Decimal("0"))
            remaining = Decimal("95")
            for idx, (hisin, hname, wt, sec, mcap) in enumerate(rows):
                if idx < len(rows) - 1 and total_w > 0:
                    weight = (Decimal(wt) / total_w * remaining).quantize(Decimal("0.01"))
                else:
                    weight = remaining
                remaining -= weight
                conn.execute(
                    """
                    INSERT INTO mf_portfolio_holdings (
                        scheme_id, month, holding_isin, holding_name, weight,
                        asset_type, sector, market_cap, is_hedged, source
                    ) VALUES (?, ?, ?, ?, ?, 'equity', ?, ?, 0, 'india_mf_info')
                    """,
                    (inst_ids[skey], month, hisin, hname, str(weight), sec, mcap),
                )
            conn.execute(
                """
                INSERT INTO mf_portfolio_holdings (
                    scheme_id, month, holding_isin, holding_name, weight,
                    asset_type, sector, market_cap, is_hedged, source
                ) VALUES (?, ?, '', 'Cash & equivalents', '5.00', 'debt', NULL, NULL, 0, 'india_mf_info')
                """,
                (inst_ids[skey], month),
            )

        # Record sample recent job runs
        nav_summary = json.dumps(
            {"parsed_rows": 14210, "prices_upserted": 8, "data_date": today.isoformat()}
        )
        bhav_summary = json.dumps(
            {"parsed_rows": 2180, "prices_upserted": 14, "data_date": today.isoformat()}
        )
        conn.execute(
            """
            INSERT INTO job_runs (job_name, status, started_at, finished_at, summary)
            VALUES ('sync-nav', 'ok', ?, ?, ?)
            """,
            (now, now, nav_summary),
        )
        conn.execute(
            """
            INSERT INTO job_runs (job_name, status, started_at, finished_at, summary)
            VALUES ('sync-bhavcopy', 'ok', ?, ?, ?)
            """,
            (now, now, bhav_summary),
        )

    return {"already_seeded": 0, "events": events_added}
