"""Issue #19: look-through coverage, ETF look-through and single-stock warning.

All PANs, names and numbers here are made up.
"""

from __future__ import annotations

import asyncio
import random
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.analytics.lookthrough import compute_look_through
from chavanni.core.analytics.risk_notes import compute_risk_notes
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ledger.engine import load_ledger
from chavanni.core.pans import pan_ids
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN_A = "QQQQQ1111Q"  # allow-listed made-up sample PAN
PAN_B = "WWWWW1234W"  # allow-listed made-up sample PAN
TODAY = date(2026, 12, 15)
ORIGIN = {"Origin": "https://localhost"}

HDFC = "INE040A01034"
INFY = "INE009A01021"
RELIANCE = "INE002A01018"
TCS = "INE467B01029"
ITC = "INE154A01025"
CO = "INE000A01001"
NEWCO = "INE000A01002"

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
def _pan(conn: sqlite3.Connection, pan: str = PAN_A, label: str = "Sample") -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, ?, ?, ?)",
            (pan, label, 1 if pan == PAN_A else 0, TODAY.isoformat()),
        )

def _account(
    conn: sqlite3.Connection,
    pan: str = PAN_A,
    external_id: str = "ACC-1",
    *,
    kind: str = "broker",
    institution: str = "Sample Broker",
) -> int:
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, holding_pattern, status, created_at) "
                "VALUES (?, ?, ?, ?, 'single', 'active', ?)",
                (kind, institution, external_id, pan, TODAY.isoformat()),
            ).lastrowid
        )

def _inst(
    conn: sqlite3.Connection,
    *,
    kind: str = "equity",
    isin: str | None = "INE000A01001",
    name: str = "Sample Share",
    ticker: str | None = None,
    amfi_code: str | None = None,
    category: str | None = None,
    sub_category: str | None = None,
) -> int:
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, amfi_code, ticker, name, category, sub_category, currency) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'INR')",
                (kind, isin, amfi_code, ticker, name, category, sub_category),
            ).lastrowid
        )

_DEDUP = 0

def _event(
    conn: sqlite3.Connection,
    acc: int,
    inst: int,
    qty: str,
    price: str | None = None,
    *,
    event_type: str = "BUY",
    on: str = "2025-01-10",
    amount: str | None = None,
) -> None:
    global _DEDUP
    _DEDUP += 1
    px = price or "0"
    amt = amount or str(Decimal(qty) * Decimal(px))
    with write_tx(conn):
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, currency, source_kind, dedup_key, occurrence_index, detail, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, '0', 'INR', 'manual', ?, 0, '{}', ?)",
            (event_type, acc, inst, on, qty, px, amt, f"k-{_DEDUP}", f"{TODAY.isoformat()}T00:00:00+00:00"),
        )

def _price(conn: sqlite3.Connection, inst: int, px: str, on: date = TODAY) -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT OR REPLACE INTO prices (instrument_id, as_of, source, price, prev_close, currency) "
            "VALUES (?, ?, ?, ?, NULL, 'INR')",
            (inst, on.isoformat(), "nse_bhavcopy", px),
        )

def _disclosure(
    conn: sqlite3.Connection,
    scheme_id: int,
    rows: list[tuple[str, str, str] | tuple[str, str, str, str]],
    *,
    month: str = "2026-12",
    source: str = "test",
    asset_type: str = "equity",
    hedged: bool = False,
) -> None:
    with write_tx(conn):
        for item in rows:
            if len(item) == 4:
                isin, name, weight, row_asset_type = item
            else:
                isin, name, weight = item
                row_asset_type = asset_type
            conn.execute(
                "INSERT INTO mf_portfolio_holdings "
                "(scheme_id, month, holding_isin, holding_name, weight, asset_type, sector, market_cap, is_hedged, source) "
                "VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)",
                (scheme_id, month, isin, name, weight, row_asset_type, 1 if hedged else 0, source),
            )

def _sync_feed(tmp_path: Path, schemes: list[tuple[str, str, str, str]], rows: list[tuple[object, ...]]) -> Path:
    """Write a captn3m0-schema portfolio db.zst and return its path (local feed for sync tests)."""
    import zstandard as zstd

    tmp_path.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "ext_port.db"
    zst_path = tmp_path / "portfolio.db.zst"
    ext = sqlite3.connect(str(db_path))
    ext.execute("CREATE TABLE schemes (scheme_id TEXT PRIMARY KEY, amc TEXT, name TEXT, isin TEXT)")
    ext.execute(
        "CREATE TABLE holdings (scheme_id TEXT, period TEXT, as_on TEXT, section TEXT, subsection TEXT, "
        "name TEXT, isin TEXT, industry_rating TEXT, quantity REAL, market_value_lakh REAL, pct_nav, ytm REAL)"
    )
    ext.executemany("INSERT INTO schemes VALUES (?, ?, ?, ?)", schemes)
    ext.executemany("INSERT INTO holdings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    ext.commit()
    ext.close()
    zst_path.write_bytes(zstd.ZstdCompressor().compress(db_path.read_bytes()))
    return zst_path

def _report(conn: sqlite3.Connection, pan: str | None = PAN_A, bucket: str | None = None):
    ledger = load_ledger(conn, as_of=TODAY)
    if pan is None:
        return compute_look_through(ledger, bucket=bucket)
    return compute_look_through(ledger, pan=pan, bucket=bucket)

def _dec(v: str) -> Decimal:
    return Decimal(v)

def _uncovered_by_name(lt) -> dict[str, Any]:
    return {u.name: u for u in lt.uncovered_holdings}
def test_niftybees_alone_never_triggers_single_stock_warning(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn)
    acc = _account(conn, external_id="ACC-1")
    etf = _inst(
        conn, kind="etf", isin="INF204KB14I2", name="Nippon India ETF Nifty 50 BeES",
        ticker="NIFTYBEES", category="Exchange Traded Funds (ETFs)", sub_category="Equity ETF",
    )
    _event(conn, acc, etf, "1000")
    _price(conn, etf, "250")  # 2,50,000

    lt = _report(conn)
    assert lt.underlying_stocks == []
    assert lt.covered_value == Decimal("0.00")
    assert lt.uncovered_value == Decimal("250000.00")
    unc = _uncovered_by_name(lt)
    assert unc["Nippon India ETF Nifty 50 BeES"].reason_code == "no_disclosure"

    notes = compute_risk_notes(
        load_ledger(conn, as_of=TODAY), cfg, dismissed={}, pan_ids=pan_ids(conn), pan=PAN_A
    )
    assert not any(n.note_key.startswith("concentration:") for n in notes)

    # With a disclosure that spreads across many companies, each is a real company below 10%.
    many = [(f"INE000A01{i:03d}", f"Sample Company {i}", "5") for i in range(12)]
    many.append(("", "Listed Cash", "40", "debt"))
    _disclosure(conn, etf, many)
    lt2 = _report(conn)
    assert lt2.covered_value == Decimal("250000.00")
    assert lt2.not_in_shares_value == Decimal("100000.00")
    assert len(lt2.underlying_stocks) == 12
    assert all(u.total_pct < Decimal("10") for u in lt2.underlying_stocks)
    notes2 = compute_risk_notes(
        load_ledger(conn, as_of=TODAY), cfg, dismissed={}, pan_ids=pan_ids(conn), pan=PAN_A
    )
    assert not any(n.note_key.startswith("concentration:") for n in notes2)
    conn.close()

# ----------------------------------------------------------------------------------------------
# Done when: a stock held directly, through an ETF and through a fund is added together
# ----------------------------------------------------------------------------------------------

def test_stock_direct_through_etf_and_fund_added_by_isin_and_no_isin_not_merged(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn)
    stock_acc = _account(conn, external_id="STK-1", kind="demat")
    mf_acc = _account(conn, external_id="MF-1", kind="mf_folio")

    hdfc = _inst(conn, isin=HDFC, name="HDFC Bank Ltd", ticker="HDFCBANK")
    _event(conn, stock_acc, hdfc, "100")
    _price(conn, hdfc, "10")  # 1000 direct
    infy = _inst(conn, isin=INFY, name="Infosys Ltd", ticker="INFY")
    _event(conn, stock_acc, infy, "11")
    _price(conn, infy, "100")  # 1100 direct, so company exposure is 3000

    etf = _inst(
        conn, kind="etf", isin="INF000A02001", name="Sample Bank ETF", ticker="BANKBEES",
        category="Exchange Traded Funds (ETFs)", sub_category="Equity ETF",
    )
    _event(conn, stock_acc, etf, "10")
    _price(conn, etf, "100")  # 1000; 50% HDFC, 50% listed debt
    _disclosure(conn, etf, [(HDFC, "HDFC Bank Ltd", "50"), ("", "Listed Cash", "50", "debt")])

    fund = _inst(
        conn, kind="mutual_fund", isin="INF000A02002", name="Sample Flexi Cap Fund - Direct Growth",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    _event(conn, mf_acc, fund, "10")
    _price(conn, fund, "100")  # 1000; 40% HDFC, 60% listed debt
    _disclosure(conn, fund, [(HDFC, "HDFC Bank Ltd", "40"), ("", "Listed Debt", "60", "debt")])

    lt = _report(conn)
    assert lt.covered_value == Decimal("4100.00")
    assert len(lt.underlying_stocks) == 2
    row = next(u for u in lt.underlying_stocks if u.isin == HDFC)
    assert row.direct_value == Decimal("1000.00")
    assert row.fund_value == Decimal("900.00")
    assert row.total_value == Decimal("1900.00")
    assert set(row.via_names) == {"Sample Bank ETF", "Sample Flexi Cap Fund - Direct Growth"}
    assert row.total_pct == Decimal("63.3")
    assert sum(u.total_value for u in lt.underlying_stocks) + lt.not_in_shares_value == lt.covered_value

    # The warning and the page use the same percentage and say which base it uses.
    ledger = load_ledger(conn, as_of=TODAY)
    lt2 = compute_look_through(ledger, pan=PAN_A)
    notes = compute_risk_notes(ledger, cfg, dismissed={}, pan_ids=pan_ids(conn), pan=PAN_A)
    conc = next(n for n in notes if n.note_key.startswith("concentration:"))
    assert f"{row.total_pct}%" in conc.title and f"{row.total_pct}%" in conc.body
    assert lt2.underlying_stocks[0].total_pct == row.total_pct

    # Two disclosure rows without an ISIN, even with the same name, stay separate rows.
    f1 = _inst(
        conn, kind="mutual_fund", isin="INF000A02003", name="No Isin Fund One",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    f2 = _inst(
        conn, kind="mutual_fund", isin="INF000A02004", name="No Isin Fund Two",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    for fid in (f1, f2):
        _event(conn, mf_acc, fid, "10")
        _price(conn, fid, "100")
        _disclosure(conn, fid, [("", "No Isin Labs Ltd", "100")])
    lt3 = _report(conn)
    missing = [u for u in lt3.underlying_stocks if u.no_isin]
    assert len(missing) == 2
    assert all(u.isin is None and u.name == "No Isin Labs Ltd" for u in missing)
    assert all(u.note and "not merged" in u.note.lower() for u in missing)
    # Same-name rows without ISIN are never combined.
    assert {u.total_value for u in missing} == {Decimal("1000.00")}
    assert sum(u.total_value for u in lt3.underlying_stocks) + lt3.not_in_shares_value == lt3.covered_value
    conn.close()

# ----------------------------------------------------------------------------------------------
# Done when: gold and debt ETFs are not counted as equity
# ----------------------------------------------------------------------------------------------

def test_gold_debt_and_hybrid_funds_not_counted_as_equity(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn)
    acc = _account(conn, external_id="ACC-1")

    specs = [
        ("Sample Gold ETF", "INF000A03001", "etf", "Exchange Traded Funds (ETFs)", "Gold ETF", "gold", "not_equity"),
        ("Sample Debt ETF", "INF000A03002", "etf", "Exchange Traded Funds (ETFs)", "Debt ETF", "debt", "not_equity"),
        ("Sample Mystery Fund", "INF000A03004", "mutual_fund", None, None, "unknown", "unknown_class"),
    ]
    for name, isin, kind, cat, sub, _, _ in specs:
        inst = _inst(conn, kind=kind, isin=isin, name=name, category=cat, sub_category=sub)
        _event(conn, acc, inst, "100")
        _price(conn, inst, "100")
        # Pure gold/debt and unknown class are not opened into stocks even with rows present.
        _disclosure(conn, inst, [(HDFC, "HDFC Bank Ltd", "60")])
    hybrid = _inst(
        conn, kind="mutual_fund", isin="INF000A03003", name="Sample Balanced Advantage",
        category="Hybrid Scheme", sub_category="Dynamic Asset Allocation or Balanced Advantage",
    )
    _event(conn, acc, hybrid, "100")
    _price(conn, hybrid, "100")
    _disclosure(
        conn,
        hybrid,
        [(HDFC, "HDFC Bank Ltd", "60"), ("", "Listed Debt", "40", "debt")],
    )

    lt = _report(conn)
    by_isin = {u.isin: u for u in lt.underlying_stocks}
    assert set(by_isin) == {HDFC}
    assert by_isin[HDFC].fund_value == Decimal("6000.00")
    assert lt.covered_value == Decimal("10000.00")
    assert lt.total_value == Decimal("40000.00")
    assert lt.uncovered_value == Decimal("30000.00")
    unc = _uncovered_by_name(lt)
    for name, _, _, _, _, asset_class, reason in specs:
        assert unc[name].asset_class == asset_class, name
        assert unc[name].reason_code == reason, name
    frow = next(f for f in lt.funds if f.instrument_id == hybrid)
    assert frow.status == "covered" and frow.asset_class == "hybrid"
    assert frow.not_in_shares_value == Decimal("4000.00")

    notes = compute_risk_notes(
        load_ledger(conn, as_of=TODAY), cfg, dismissed={}, pan_ids=pan_ids(conn), pan=PAN_A
    )
    # Only the real HDFC company can be in the warning, never the gold/debt/hybrid funds.
    for n in notes:
        if n.note_key.startswith("concentration:"):
            assert "HDFC Bank" in n.body
            assert "Sample Gold ETF" not in n.body and "Sample Debt ETF" not in n.body
    conn.close()

# ----------------------------------------------------------------------------------------------
# Decisions 3, 4 and 6: weights, missing ISIN, unpriced never zero
# ----------------------------------------------------------------------------------------------

def test_disclosure_weights_remainder_and_over_100_rounding(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn)
    mf_acc = _account(conn, external_id="MF-1", kind="mf_folio")

    good = _inst(
        conn, kind="mutual_fund", isin="INF000A04001", name="Good Weights Fund",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    _event(conn, mf_acc, good, "10")
    _price(conn, good, "100")  # 1000
    _disclosure(
        conn,
        good,
        [(HDFC, "HDFC Bank Ltd", "60"), (INFY, "Infosys Ltd", "30"), ("", "Listed Debt", "10", "debt")],
    )

    rounding = _inst(
        conn, kind="mutual_fund", isin="INF000A04002", name="Rounding Fund",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    _event(conn, mf_acc, rounding, "10")
    _price(conn, rounding, "100")
    _disclosure(conn, rounding, [(HDFC, "HDFC Bank Ltd", "50.1"), (INFY, "Infosys Ltd", "50.1")])

    broken = _inst(
        conn, kind="mutual_fund", isin="INF000A04003", name="Over 100 Fund",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    _event(conn, mf_acc, broken, "10")
    _price(conn, broken, "100")
    _disclosure(conn, broken, [(HDFC, "HDFC Bank Ltd", "70"), (INFY, "Infosys Ltd", "40.5")])

    lt = _report(conn)
    funds = {f.name: f for f in lt.funds}
    assert funds["Good Weights Fund"].status == "covered"
    assert funds["Good Weights Fund"].disclosure_month == "2026-12"
    assert funds["Good Weights Fund"].listed_weight_pct == Decimal("100.0")
    assert funds["Good Weights Fund"].share_weight_pct == Decimal("90.0")
    assert funds["Good Weights Fund"].not_in_shares_weight_pct == Decimal("10.0")
    assert funds["Good Weights Fund"].not_in_shares_value == Decimal("100.00")
    assert funds["Rounding Fund"].status == "covered"
    assert funds["Rounding Fund"].listed_weight_pct == Decimal("100.0")
    assert funds["Over 100 Fund"].status == "uncovered"
    assert funds["Over 100 Fund"].reason_code == "disclosure_invalid"
    unc = _uncovered_by_name(lt)
    assert unc["Over 100 Fund"].value == Decimal("1000.00")
    assert lt.covered_value == Decimal("2000.00")
    assert lt.uncovered_value == Decimal("1000.00")
    assert lt.total_value == Decimal("3000.00")
    assert sum(u.total_value for u in lt.underlying_stocks) + lt.not_in_shares_value == lt.covered_value
    assert all(p <= Decimal("100.0") for p in [u.total_pct for u in lt.underlying_stocks] + [lt.coverage_pct])
    conn.close()
def test_seeded_random_portfolios_keep_invariants_and_pan_sums(tmp_path: Path) -> None:
    rng = random.Random(190319)
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, "A")
    _pan(conn, PAN_B, "B")
    accs = {
        (PAN_A, "stk"): _account(conn, PAN_A, "A-STK", kind="demat"),
        (PAN_A, "mf"): _account(conn, PAN_A, "A-MF", kind="mf_folio"),
        (PAN_B, "stk"): _account(conn, PAN_B, "B-STK", kind="demat"),
        (PAN_B, "mf"): _account(conn, PAN_B, "B-MF", kind="mf_folio"),
    }
    next_isin = 5000

    def new_fund(kind: str, category: str | None, sub: str | None, name: str) -> int:
        nonlocal next_isin
        next_isin += 1
        return _inst(
            conn, kind=kind, isin=f"INF000A{next_isin:05d}", name=name,
            category=category, sub_category=sub,
        )

    for iteration in range(8):
        # One instrument per made-up company for this iteration, shared by both PANs so the
        # PAN views and the household view split the same position.
        companies = [
            (f"INE{iteration:02d}{idx:02d}01{idx:02d}0", f"Company {iteration}-{idx}")
            for idx in range(7)
        ]
        company_inst = {
            isin: _inst(conn, isin=isin, name=name, ticker=f"C{iteration}{idx}")
            for idx, (isin, name) in enumerate(companies)
        }
        company_name = dict(companies)
        company_isins = [isin for isin, _ in companies]
        for pan in (PAN_A, PAN_B):
            stock_acc = accs[(pan, "stk")]
            mf_acc = accs[(pan, "mf")]
            # Direct shares, one of them unpriced by chance (the first is always priced).
            for j in range(rng.randint(2, 4)):
                isin = rng.choice(company_isins)
                inst = company_inst[isin]
                qty = Decimal(rng.randint(1, 500)) / Decimal("100")
                px = Decimal(rng.randint(50, 5000)) / Decimal("100")
                _event(conn, stock_acc, inst, str(qty), str(px))
                if j == 0 or rng.random() > 0.15:
                    _price(conn, inst, str(px))
            # Funds and ETFs with different coverage states.
            for j in range(rng.randint(1, 3)):
                kind = rng.choice(["mutual_fund", "etf"])
                state = rng.choice([
                    "equity_fresh", "equity_fresh", "equity_fresh",
                    "equity_stale", "no_disclosure", "bad_weights",
                    "gold", "debt", "unknown", "unpriced",
                ])
                if state == "gold":
                    cat, sub = ("Exchange Traded Funds (ETFs)", "Gold ETF") if kind == "etf" else (
                        "Equity Scheme", "Gold ETF"
                    )
                    inst = new_fund(kind, cat, sub, f"Gold {iteration}-{j}")
                elif state == "debt":
                    cat, sub = ("Exchange Traded Funds (ETFs)", "Debt ETF") if kind == "etf" else (
                        "Debt Scheme", "Liquid Fund"
                    )
                    inst = new_fund(kind, cat, sub, f"Debt {iteration}-{j}")
                elif state == "unknown":
                    inst = new_fund(kind, None, None, f"Unknown {iteration}-{j}")
                else:
                    cat, sub = ("Exchange Traded Funds (ETFs)", "Equity ETF") if kind == "etf" else (
                        "Equity Scheme", "Flexi Cap Fund"
                    )
                    inst = new_fund(kind, cat, sub, f"Equity {iteration}-{j}")
                qty = Decimal(rng.randint(1, 100))
                px = Decimal(rng.randint(500, 5000)) / Decimal("100")
                _event(conn, mf_acc, inst, str(qty), str(px))
                if state != "unpriced":
                    _price(conn, inst, str(px))
                if state in ("equity_fresh", "equity_stale", "bad_weights"):
                    rows = []
                    total_w = Decimal("0")
                    for _k in range(rng.randint(1, 5)):
                        w = Decimal(rng.randint(5, 22))
                        if state == "bad_weights":
                            w = Decimal(rng.randint(25, 45))
                        chosen_isin = rng.choice(company_isins)
                        rows.append((chosen_isin, company_name[chosen_isin], str(w)))
                        total_w += w
                    if state == "bad_weights" and total_w <= Decimal("101"):
                        extra_isin = rng.choice(company_isins)
                        rows.append((extra_isin, company_name[extra_isin], "30"))
                    month = "2025-06" if state == "equity_stale" else "2026-12"
                    _disclosure(conn, inst, rows, month=month)
                    if rng.random() < 0.25:
                        # A row without an ISIN must stay separate, never merged by name.
                        _disclosure(conn, inst, [("", f"No ISIN {iteration}-{j}", "5")], month=month)
                if state == "no_disclosure" and rng.random() < 0.5:
                    # Same fund also creates debt/cash rows in a later stale month? no rows remain.
                    pass

        ledger = load_ledger(conn, as_of=TODAY)
        reports = {
            "A": compute_look_through(ledger, pan=PAN_A),
            "B": compute_look_through(ledger, pan=PAN_B),
            "all": compute_look_through(ledger),
        }
        for label, lt in reports.items():
            assert lt.total_value is not None, label
            assert lt.covered_value + lt.uncovered_value == lt.total_value, label
            assert (
                sum(u.total_value for u in lt.underlying_stocks) + lt.not_in_shares_value
                == lt.covered_value
            ), label
            assert lt.coverage_pct is not None and Decimal("0") <= lt.coverage_pct <= Decimal("100.0")
            for u in lt.underlying_stocks:
                assert Decimal("0") <= u.total_pct <= Decimal("100.0")
                assert Decimal("0") <= u.direct_pct <= Decimal("100.0")
                assert Decimal("0") <= u.fund_pct <= Decimal("100.0")
            for f in lt.funds:
                if f.not_in_shares_weight_pct is not None:
                    assert Decimal("0") <= f.not_in_shares_weight_pct <= Decimal("100")
                    assert Decimal("0") <= (f.share_weight_pct or Decimal("0")) <= Decimal("100")
            if lt.uncovered_holdings:
                assert lt.coverage_quality.state != "exact", label
            for u in lt.uncovered_holdings:
                assert u.value is None or u.value >= Decimal("0")

        # Household values are exactly the sum of the PAN views, to the paisa.
        for field in ("total_value", "covered_value", "uncovered_value", "not_in_shares_value"):
            assert getattr(reports["all"], field) == (
                getattr(reports["A"], field) + getattr(reports["B"], field)
            ), field
        def by_key(lt):
            return {(u.isin, u.no_isin, u.name): u.total_value for u in lt.underlying_stocks}

        a_rows, b_rows, all_rows = by_key(reports["A"]), by_key(reports["B"]), by_key(reports["all"])
        for key in set(a_rows) | set(b_rows):
            assert all_rows.get(key, Decimal("0")) == a_rows.get(key, Decimal("0")) + b_rows.get(key, Decimal("0")), key
        assert set(all_rows) == set(a_rows) | set(b_rows)
    conn.close()

# ----------------------------------------------------------------------------------------------
# Fix round for PR #126: ISIN security type, partial disclosure, real ETF sync, as_of,
# trusts, stale prices, hybrids, Overview title, Indian grouping
# ----------------------------------------------------------------------------------------------

def test_isin_security_type_rule_and_foreign_and_in9_shares(tmp_path: Path) -> None:
    from chavanni.core.analytics.lookthrough import isin_security_kind

    # Indian security type is characters 8-9 (1-based): 01 share (INE and IN9), 23/25 trust,
    # anything else (debenture 02, government 00, fund units B1) is not a share.
    assert isin_security_kind("INE040A01034") == "share"
    assert isin_security_kind("IN9397D01014") == "share"  # partly paid
    assert isin_security_kind("IN9155A01020") == "share"  # DVR
    assert isin_security_kind("INE219X23014") == "trust"  # InvIT
    assert isin_security_kind("INE000A25010") == "trust"  # REIT
    assert isin_security_kind("INE000A02010") == "not_share"  # debenture
    assert isin_security_kind("IN0020200153") == "not_share"  # government security
    assert isin_security_kind("INF204KB17I5") == "not_share"  # fund units
    assert isin_security_kind("INF179K01VX0") == "not_share"  # fund units despite 01 type
    assert isin_security_kind("US02079K3059") == "foreign"
    assert isin_security_kind("") == "missing"

    cfg, conn = _setup(tmp_path)
    _pan(conn)
    mf_acc = _account(conn, external_id="MF-1", kind="mf_folio")
    f = _inst(
        conn, kind="mutual_fund", isin="INF000A90001", name="Global Flexi Cap Fund",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    g = _inst(
        conn, kind="mutual_fund", isin="INF000A90002", name="Second Global Fund",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    for inst in (f, g):
        _event(conn, mf_acc, inst, "100")
        _price(conn, inst, "1000")  # 1,00,000 each
    _disclosure(
        conn,
        f,
        [
            (HDFC, "HDFC Bank Ltd", "60"),
            ("US02079K3059", "Alphabet Inc", "20"),
            ("IN9397D01014", "Bharti Airtel partly paid", "10"),
            ("", "Company With No Isin", "7"),
            ("IN0020200153", "Government of India 2030", "3", "debt"),
        ],
    )
    _disclosure(
        conn,
        g,
        [
            (INFY, "Infosys Ltd", "75"),
            ("US02079K3059", "Alphabet Inc", "25"),
        ],
    )
    lt = _report(conn)
    by_isin = {u.isin: u for u in lt.underlying_stocks}
    assert by_isin["US02079K3059"].total_value == Decimal("45000.00")
    assert by_isin["IN9397D01014"].total_value == Decimal("10000.00")
    no_isin_row = next(u for u in lt.underlying_stocks if u.no_isin)
    assert no_isin_row.total_value == Decimal("7000.00")
    assert by_isin["INE040A01034"].total_value == Decimal("60000.00")
    assert by_isin["INE009A01021"].total_value == Decimal("75000.00")
    assert "IN0020200153" not in by_isin
    # F and G share Alphabet only: 20% overlap.
    pair = next(c for c in lt.overlap_matrix if {c.scheme_a_id, c.scheme_b_id} == {f, g})
    assert pair.overlap_pct == Decimal("20.0")
    assert pair.common_stocks == 1
    # Not in shares is only the listed government/debt row (3%), not the 7% no-ISIN company.
    ff = next(x for x in lt.funds if x.instrument_id == f)
    assert ff.listed_weight_pct == Decimal("100.0")
    assert ff.not_in_shares_weight_pct == Decimal("3.0")
    assert ff.not_in_shares_value == Decimal("3000.00")
    assert ff.share_weight_pct == Decimal("97.0")
    assert ff.status == "covered"
    conn.close()

def test_real_sync_opens_etf_and_adds_direct_etf_fund_by_isin(tmp_path: Path) -> None:
    from chavanni.core.feeds.mf_portfolios import sync_mf_portfolios

    cfg, conn = _setup(tmp_path)
    _pan(conn)
    stock_acc = _account(conn, external_id="STK-1", kind="demat")
    mf_acc = _account(conn, external_id="MF-1", kind="mf_folio")
    direct = _inst(conn, isin=HDFC, name="HDFC Bank Ltd")
    _event(conn, stock_acc, direct, "10")
    _price(conn, direct, "100")  # 1000 direct
    etf = _inst(
        conn, kind="etf", isin="INF000A91001", name="Sample Equity ETF", ticker="SMPETF",
        category="Exchange Traded Funds (ETFs)", sub_category="Equity ETF",
    )
    fund = _inst(
        conn, kind="mutual_fund", isin="INF000A91002", name="Sample Flexi Cap Fund",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    for inst in (etf, fund):
        _event(conn, mf_acc, inst, "10")
        _price(conn, inst, "100")  # 1000 each
    zst = _sync_feed(
        tmp_path,
        [
            ("ETF1", "Sample AMC", "Sample Equity ETF", "INF000A91001"),
            ("MF1", "Sample AMC", "Sample Flexi Cap Fund", "INF000A91002"),
        ],
        [
            ("ETF1", "2026-12", "2026-12-31", "Equity & Equity Related", "Listed", "HDFC Bank Ltd", HDFC, "Banks", 1, 1, 50, None),
            ("ETF1", "2026-12", "2026-12-31", "Equity & Equity Related", "Listed", "Infosys Ltd", INFY, "IT", 1, 1, 50, None),
            ("MF1", "2026-12", "2026-12-31", "Equity & Equity Related", "Listed", "HDFC Bank Ltd", HDFC, "Banks", 1, 1, 40, None),
            ("MF1", "2026-12", "2026-12-31", "Equity & Equity Related", "Listed", "Infosys Ltd", INFY, "IT", 1, 1, 40, None),
            ("MF1", "2026-12", "2026-12-31", "Debt", "TREPS", "Cash & equivalents", "TREPS0001", "Sovereign", 1, 1, 20, None),
        ],
    )
    res = sync_mf_portfolios(conn, local_zst_path=zst)
    assert res["held_schemes"] == 2 and res["matched_schemes"] == 2
    lt = _report(conn)
    by_isin = {u.isin: u for u in lt.underlying_stocks}
    assert by_isin[HDFC].direct_value == Decimal("1000.00")
    assert by_isin[HDFC].fund_value == Decimal("900.00")
    assert by_isin[HDFC].total_value == Decimal("1900.00")
    assert by_isin[INFY].fund_value == Decimal("900.00")
    assert lt.covered_value == Decimal("3000.00")
    assert lt.not_in_shares_value == Decimal("200.00")
    assert sum(u.total_value for u in lt.underlying_stocks) + lt.not_in_shares_value == lt.covered_value
    eth = next(f for f in lt.funds if f.instrument_id == etf)
    assert eth.status == "covered" and eth.disclosure_month == "2026-12"
    conn.close()

def test_sync_stores_no_isin_rows_and_unreadable_weights_fall_uncovered(tmp_path: Path) -> None:
    from chavanni.core.feeds.mf_portfolios import sync_mf_portfolios

    cfg, conn = _setup(tmp_path)
    _pan(conn)
    mf_acc = _account(conn, external_id="MF-1", kind="mf_folio")
    fund = _inst(
        conn, kind="mutual_fund", isin="INF000A92001", name="Damaged Feed Fund",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    _event(conn, mf_acc, fund, "10")
    _price(conn, fund, "100")
    zst = _sync_feed(
        tmp_path,
        [("MF1", "Sample AMC", "Damaged Feed Fund", "INF000A92001")],
        [
            ("MF1", "2026-12", "2026-12-31", "Equity & Equity Related", "Listed", "HDFC Bank Ltd", HDFC, "Banks", 1, 1, 40, None),
            ("MF1", "2026-12", "2026-12-31", "Equity & Equity Related", "Listed", "Infosys Ltd", INFY, "IT", 1, 1, "n/a", None),
            ("MF1", "2026-12", "2026-12-31", "Equity & Equity Related", "Listed", "TCS Ltd", "", "IT", 1, 1, 30, None),
            ("MF1", "2026-12", "2026-12-31", "Equity & Equity Related", "Listed", "ITC Ltd", ITC, "FMCG", 1, 1, "n/a", None),
        ],
    )
    res = sync_mf_portfolios(conn, local_zst_path=zst)
    assert res["holdings_upserted"] == 2  # HDFC 40 + the no-ISIN TCS row 30
    stored = conn.execute(
        "SELECT holding_isin, weight FROM mf_portfolio_holdings WHERE scheme_id = ?", (fund,)
    ).fetchall()
    assert {r["holding_isin"] for r in stored} == {HDFC, ""}
    lt = _report(conn)
    by_name = {u.name: u for u in lt.underlying_stocks}
    assert by_name["HDFC Bank Ltd"].total_value == Decimal("400.00")
    assert by_name["TCS Ltd"].total_value == Decimal("300.00")
    assert by_name["TCS Ltd"].no_isin is True
    assert "Infosys Ltd" not in by_name and "ITC Ltd" not in by_name
    # The 40 + 30 stored rows are listed; the unreadable weights make 30% uncovered partial.
    assert lt.covered_value == Decimal("700.00")
    assert lt.uncovered_value == Decimal("300.00")
    assert lt.not_in_shares_value == Decimal("0.00")
    unc = _uncovered_by_name(lt)
    assert unc["Damaged Feed Fund"].reason_code == "partial_disclosure"
    assert unc["Damaged Feed Fund"].value == Decimal("300.00")
    assert lt.coverage_quality.state == "incomplete"
    frow = next(f for f in lt.funds if f.instrument_id == fund)
    assert frow.status == "partial" and frow.reason_code == "partial_disclosure"
    assert frow.covered_value == Decimal("700.00") and frow.uncovered_value == Decimal("300.00")
    conn.close()

def test_partial_disclosure_is_uncovered_and_not_in_shares_only_listed_nonshares(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn)
    mf_acc = _account(conn, external_id="MF-1", kind="mf_folio")
    fund = _inst(
        conn, kind="mutual_fund", isin="INF000A93001", name="Partly Listed Fund",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    _event(conn, mf_acc, fund, "100")
    _price(conn, fund, "100")  # 10,000
    _disclosure(
        conn,
        fund,
        [
            (HDFC, "HDFC Bank Ltd", "60"),
            ("INE219X23014", "India Grid Trust", "15"),
            ("", "Listed Cash Row", "5", "debt"),
        ],
    )
    lt = _report(conn)
    frow = next(f for f in lt.funds if f.instrument_id == fund)
    assert frow.status == "partial"
    assert frow.reason_code == "partial_disclosure"
    assert frow.listed_weight_pct == Decimal("80.0")
    assert frow.share_weight_pct == Decimal("60.0")
    assert frow.not_in_shares_weight_pct == Decimal("20.0")
    assert frow.trust_units_weight_pct == Decimal("15.0")
    assert frow.trust_units_value == Decimal("1500.00")
    assert frow.not_in_shares_value == Decimal("2000.00")
    assert frow.covered_value == Decimal("8000.00")
    assert frow.uncovered_value == Decimal("2000.00")
    assert frow.market_value == Decimal("10000.00")
    assert lt.covered_value == Decimal("8000.00")
    assert lt.uncovered_value == Decimal("2000.00")
    assert lt.total_value == Decimal("10000.00")
    assert lt.not_in_shares_value == Decimal("2000.00")
    by_isin = {u.isin: u for u in lt.underlying_stocks}
    assert set(by_isin) == {HDFC}  # trust units are not a company
    assert by_isin[HDFC].total_value == Decimal("6000.00")
    assert sum(u.total_value for u in lt.underlying_stocks) + lt.not_in_shares_value == lt.covered_value
    unc = _uncovered_by_name(lt)
    assert unc["Partly Listed Fund"].reason_code == "partial_disclosure"
    assert unc["Partly Listed Fund"].value == Decimal("2000.00")
    assert "80.0%" in (unc["Partly Listed Fund"].reason_detail or "")
    assert lt.coverage_quality.state == "incomplete"
    assert any(r.code == "partial_disclosure" for r in lt.coverage_quality.reasons)

    # A fully listed fund with listed debt/cash is covered and not in shares, exact.
    full = _inst(
        conn, kind="mutual_fund", isin="INF000A93002", name="Fully Listed Fund",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    _event(conn, mf_acc, full, "100")
    _price(conn, full, "100")
    _disclosure(
        conn,
        full,
        [
            (INFY, "Infosys Ltd", "60"),
            ("", "Listed Debt Row", "40", "debt"),
        ],
    )
    lt2 = _report(conn)
    full_row = next(f for f in lt2.funds if f.instrument_id == full)
    assert full_row.status == "covered" and full_row.reason_code is None
    assert full_row.listed_weight_pct == Decimal("100.0")
    assert full_row.share_weight_pct == Decimal("60.0")
    assert full_row.not_in_shares_weight_pct == Decimal("40.0")
    assert full_row.not_in_shares_value == Decimal("4000.00")
    assert full_row.uncovered_value == Decimal("0.00")
    assert full_row.trust_units_value == Decimal("0.00")
    # A fresh portfolio with only the fully listed fund is exact.
    cfg2, conn2 = _setup(tmp_path / "exact")
    _pan(conn2)
    mf_acc2 = _account(conn2, external_id="MF-1", kind="mf_folio")
    only = _inst(
        conn2, kind="mutual_fund", isin="INF000A93003", name="Only Full Fund",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    _event(conn2, mf_acc2, only, "100")
    _price(conn2, only, "100")
    _disclosure(conn2, only, [(INFY, "Infosys Ltd", "60"), ("", "Listed Debt", "40", "debt")])
    lt3 = _report(conn2)
    assert lt3.covered_value == Decimal("10000.00")
    assert lt3.uncovered_value == Decimal("0.00")
    assert lt3.not_in_shares_value == Decimal("4000.00")
    assert lt3.coverage_quality.state == "exact"
    conn2.close()
    conn.close()

def test_as_of_uses_latest_month_not_after_date_and_ignores_damaged_month(tmp_path: Path) -> None:
    from chavanni.core.feeds.mf_portfolios import _normalize_month

    assert _normalize_month("2026-12") == "2026-12"
    assert _normalize_month("2026-12-31") == "2026-12"
    assert _normalize_month("2026-13") is None
    assert _normalize_month("2026-00") is None
    assert _normalize_month("not-a-month") is None

    cfg, conn = _setup(tmp_path)
    _pan(conn)
    mf_acc = _account(conn, external_id="MF-1", kind="mf_folio")
    fund = _inst(
        conn, kind="mutual_fund", isin="INF000A94001", name="Two Month Fund",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    _event(conn, mf_acc, fund, "10")
    _price(conn, fund, "100", on=date(2026, 6, 14))
    _disclosure(conn, fund, [(HDFC, "HDFC Bank Ltd", "90")], month="2026-05")
    _disclosure(conn, fund, [(RELIANCE, "Reliance Industries Ltd", "90")], month="2026-11")
    _disclosure(conn, fund, [(INFY, "Infosys Ltd", "90")], month="2099-12")

    ledger_may = load_ledger(conn, as_of=date(2026, 6, 15))
    lt_may = compute_look_through(ledger_may, pan=PAN_A)
    by_isin = {u.isin: u for u in lt_may.underlying_stocks}
    assert set(by_isin) == {HDFC}
    assert by_isin[HDFC].total_value == Decimal("900.00")
    frow = next(f for f in lt_may.funds if f.instrument_id == fund)
    assert frow.disclosure_month == "2026-05"
    assert frow.status == "partial"  # 90% listed, 10% uncovered
    assert lt_may.uncovered_value == Decimal("100.00")
    assert any(r.code == "partial_disclosure" for r in lt_may.coverage_quality.reasons)

    # With only a later disclosure stored, the fund has no disclosure for 2026-06-15.
    conn.execute("DELETE FROM mf_portfolio_holdings WHERE month = '2026-05'")
    lt_later_only = compute_look_through(load_ledger(conn, as_of=date(2026, 6, 15)), pan=PAN_A)
    assert lt_later_only.underlying_stocks == []
    unc = _uncovered_by_name(lt_later_only)
    assert unc["Two Month Fund"].reason_code == "no_disclosure"
    assert lt_later_only.covered_value == Decimal("0.00")
    # A damaged future month (2099-12) never wins either.
    conn.execute("DELETE FROM mf_portfolio_holdings WHERE month = '2026-11'")
    lt_future = compute_look_through(load_ledger(conn, as_of=date(2026, 6, 15)), pan=PAN_A)
    assert lt_future.underlying_stocks == []
    assert _uncovered_by_name(lt_future)["Two Month Fund"].reason_code == "no_disclosure"
    conn.close()

def test_direct_reit_invit_by_isin_never_company_and_trust_units_in_disclosure(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn)
    stock_acc = _account(conn, external_id="STK-1", kind="demat")
    mf_acc = _account(conn, external_id="MF-1", kind="mf_folio")
    trusts = [
        ("INE219X23014", "India Grid Trust"),
        ("INE000A25010", "Nexus Select Trust"),
        ("INE000A25011", "Brookfield India Real Estate Trust"),
        ("INE000A25012", "Embassy Office Parks REIT"),
    ]
    for isin, name in trusts:
        inst = _inst(conn, isin=isin, name=name)
        _event(conn, stock_acc, inst, "1000")
        _price(conn, inst, "1000")  # 10 lakh each, would dominate if counted
    company = _inst(conn, isin=HDFC, name="HDFC Bank Ltd")
    _event(conn, stock_acc, company, "10")
    _price(conn, company, "100")
    fund = _inst(
        conn, kind="mutual_fund", isin="INF000A95001", name="Trust Holder Fund",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    _event(conn, mf_acc, fund, "100")
    _price(conn, fund, "100")
    _disclosure(
        conn,
        fund,
        [
            (HDFC, "HDFC Bank Ltd", "60"),
            ("INE219X23014", "India Grid Trust", "40"),
        ],
    )
    lt = _report(conn)
    by_isin = {u.isin: u for u in lt.underlying_stocks}
    assert set(by_isin) == {HDFC}
    assert by_isin[HDFC].total_value == Decimal("7000.00")  # direct 1000 + fund 6000
    # Direct trust units are uncovered not-equity, never companies.
    unc = _uncovered_by_name(lt)
    for _, name in trusts:
        assert unc[name].reason_code == "not_equity"
        assert "trust" in unc[name].asset_class.lower()
    frow = next(f for f in lt.funds if f.instrument_id == fund)
    assert frow.trust_units_weight_pct == Decimal("40.0")
    assert frow.trust_units_value == Decimal("4000.00")
    assert frow.not_in_shares_value == Decimal("4000.00")
    notes = compute_risk_notes(
        load_ledger(conn, as_of=TODAY), cfg, dismissed={}, pan_ids=pan_ids(conn), pan=PAN_A
    )
    for note in notes:
        if note.note_key.startswith("concentration:"):
            assert "HDFC Bank" in note.body
            for _, trust_name in trusts:
                assert trust_name not in note.body
    conn.close()

def test_price_stale_in_lookthrough_quality(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn)
    acc = _account(conn, external_id="ACC-1")
    inst = _inst(conn, isin=HDFC, name="HDFC Bank Ltd")
    _event(conn, acc, inst, "10")
    _price(conn, inst, "100", on=date(2025, 1, 1))  # 18+ months old
    lt = _report(conn)
    assert lt.covered_value == Decimal("1000.00")
    assert lt.coverage_quality.state == "estimated"
    stale = next(r for r in lt.coverage_quality.reasons if r.code == "price_stale")
    assert stale.value == Decimal("1000.00")
    conn.close()

def test_hybrid_funds_open_and_pure_gold_debt_stay_uncovered(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn)
    acc = _account(conn, external_id="ACC-1")
    specs = [
        ("Aggressive Hybrid", "INF000A96001", "Hybrid Scheme", "Aggressive Hybrid Fund", "covered"),
        ("Balanced Advantage", "INF000A96002", "Hybrid Scheme", "Dynamic Asset Allocation or Balanced Advantage", "covered"),
        ("Pure Debt", "INF000A96003", "Debt Scheme", "Liquid Fund", "uncovered"),
        ("Pure Gold", "INF000A96004", "Equity Scheme", "Gold ETF", "uncovered"),
    ]
    ids = {}
    for name, isin, cat, sub, _ in specs:
        inst = _inst(conn, kind="mutual_fund", isin=isin, name=name, category=cat, sub_category=sub)
        ids[name] = inst
        _event(conn, acc, inst, "100")
        _price(conn, inst, "100")  # 10,000 each
        if cat == "Hybrid Scheme":
            _disclosure(
                conn,
                inst,
                [
                    (HDFC, "HDFC Bank Ltd", "60"),
                    ("", "Listed Debt Part", "40", "debt"),
                ],
            )
        else:
            _disclosure(conn, inst, [(HDFC, "HDFC Bank Ltd", "100")])
    lt = _report(conn)
    funds = {f.name: f for f in lt.funds}
    for name in ("Aggressive Hybrid", "Balanced Advantage"):
        assert funds[name].status == "covered", name
        assert funds[name].not_in_shares_value == Decimal("4000.00"), name
    assert lt.covered_value == Decimal("20000.00")
    assert lt.uncovered_value == Decimal("20000.00")
    assert lt.total_value == Decimal("40000.00")
    assert lt.not_in_shares_value == Decimal("8000.00")
    by_isin = {u.isin: u for u in lt.underlying_stocks}
    assert by_isin[HDFC].fund_value == Decimal("12000.00")  # 6000 each hybrid
    unc = _uncovered_by_name(lt)
    assert unc["Pure Debt"].reason_code == "not_equity"
    assert unc["Pure Gold"].reason_code == "not_equity"
    assert "Aggressive Hybrid" not in unc and "Balanced Advantage" not in unc
    conn.close()

def test_overview_title_caps_at_99_9_when_something_is_uncovered_and_indian_grouping(
    tmp_path: Path,
) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn)
    acc = _account(conn, external_id="ACC-1")
    big = _inst(conn, isin=HDFC, name="HDFC Bank Ltd")
    _event(conn, acc, big, "10000", "4939.81152")  # 4,93,98,115.20
    _price(conn, big, "4939.81152")
    unpriced = _inst(conn, isin=TCS, name="TCS Ltd")
    _event(conn, acc, unpriced, "5", amount="250.00")
    lt = _report(conn)
    assert lt.covered_value + lt.uncovered_value == lt.total_value
    # The unpriced holding is left out, so coverage is shown as at most 99.9%, never 100.0.
    assert lt.coverage_pct is not None and lt.coverage_pct <= Decimal("99.9")
    ledger = load_ledger(conn, as_of=TODAY)
    notes = compute_risk_notes(ledger, cfg, dismissed={}, pan_ids=pan_ids(conn), pan=PAN_A)
    cov = next(n for n in notes if n.note_key.startswith("coverage:"))
    assert "99.9%" in cov.title and "100.0%" not in cov.title
    # Indian digit grouping, not Western grouping.
    assert "₹4,93,98,115.20" in cov.body
    assert "₹49,398,115.20" not in cov.body
    conc = next(n for n in notes if n.note_key.startswith("concentration:"))
    assert "₹4,93,98,115.20" in conc.body
    assert "₹49,398,115.20" not in conc.body
    conn.close()

# ----------------------------------------------------------------------------------------------
# Second fix round: real feed row shapes, replacement, duplicates and negative rows
# ----------------------------------------------------------------------------------------------

def test_sync_replaces_old_rows_for_same_fund_month_source(tmp_path: Path) -> None:
    from chavanni.core.feeds.mf_portfolios import sync_mf_portfolios

    cfg, conn = _setup(tmp_path)
    _pan(conn)
    mf_acc = _account(conn, external_id="MF-1", kind="mf_folio")
    fund = _inst(
        conn, kind="mutual_fund", isin="INF000A97001", name="Corrected File Fund",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    _event(conn, mf_acc, fund, "100")
    _price(conn, fund, "10")  # 1000
    schemes = [("MF1", "Sample AMC", "Corrected File Fund", "INF000A97001")]

    def row(name: str, isin: str, weight: object, section: str = "Equity & Equity and Related") -> tuple[object, ...]:
        return ("MF1", "2026-12", "2026-12-31", section, "Listed", name, isin, None, 1, 1, weight, None)

    # a. HDFC 50, TCS 20 with no ISIN, Infosys unreadable.
    zst_a = _sync_feed(tmp_path / "a", schemes, [
        row("HDFC Bank Ltd", HDFC, 50),
        row("TCS Ltd", "", 20),
        row("Infosys Ltd", INFY, "n/a"),
    ])
    sync_mf_portfolios(conn, local_zst_path=zst_a)
    lt = _report(conn)
    assert lt.covered_value == Decimal("700.00")
    assert lt.uncovered_value == Decimal("300.00")
    tcs_rows = [u for u in lt.underlying_stocks if u.name == "TCS Ltd"]
    assert len(tcs_rows) == 1 and tcs_rows[0].total_value == Decimal("200.00")

    # b. TCS now has its ISIN: old blank row is replaced, not added to.
    zst_b = _sync_feed(tmp_path / "b", schemes, [
        row("HDFC Bank Ltd", HDFC, 50),
        row("TCS Ltd", TCS, 20),
        row("Infosys Ltd", INFY, "n/a"),
    ])
    sync_mf_portfolios(conn, local_zst_path=zst_b)
    lt = _report(conn)
    assert lt.covered_value == Decimal("700.00")
    assert lt.uncovered_value == Decimal("300.00")
    tcs_rows = [u for u in lt.underlying_stocks if u.name == "TCS Ltd"]
    assert len(tcs_rows) == 1 and tcs_rows[0].total_value == Decimal("200.00")
    assert {u.isin for u in lt.underlying_stocks} == {HDFC, TCS}

    # c. Infosys 30 now readable: all three stored, fully covered and exact.
    zst_c = _sync_feed(tmp_path / "c", schemes, [
        row("HDFC Bank Ltd", HDFC, 50),
        row("TCS Ltd", TCS, 20),
        row("Infosys Ltd", INFY, 30),
    ])
    sync_mf_portfolios(conn, local_zst_path=zst_c)
    lt = _report(conn)
    assert lt.covered_value == Decimal("1000.00")
    assert lt.uncovered_value == Decimal("0.00")
    assert lt.coverage_quality.state == "exact"
    by_isin = {u.isin: u for u in lt.underlying_stocks}
    assert set(by_isin) == {HDFC, TCS, INFY}
    assert by_isin[HDFC].total_value == Decimal("500.00")
    assert by_isin[TCS].total_value == Decimal("200.00")
    assert by_isin[INFY].total_value == Decimal("300.00")

    # d. Infosys dropped from corrected file disappears; remaining 70% is covered.
    zst_d = _sync_feed(tmp_path / "d", schemes, [
        row("HDFC Bank Ltd", HDFC, 50),
        row("TCS Ltd", TCS, 20),
    ])
    sync_mf_portfolios(conn, local_zst_path=zst_d)
    lt = _report(conn)
    assert {u.isin for u in lt.underlying_stocks} == {HDFC, TCS}
    assert lt.covered_value == Decimal("700.00")
    assert lt.uncovered_value == Decimal("300.00")
    assert any(r.code == "partial_disclosure" for r in lt.coverage_quality.reasons)

    # e. An empty/unusable sync for the month leaves the old rows alone.
    zst_e = _sync_feed(tmp_path / "e", schemes, [
        row("Infosys Ltd", INFY, "n/a"),
        row("ITC Ltd", ITC, ""),
    ])
    sync_mf_portfolios(conn, local_zst_path=zst_e)
    lt = _report(conn)
    assert {u.isin for u in lt.underlying_stocks} == {HDFC, TCS}
    assert lt.covered_value == Decimal("700.00")
    conn.close()

def test_real_feed_row_shapes_classified_and_duplicates_negative_rows(tmp_path: Path) -> None:
    from chavanni.core.feeds.mf_portfolios import sync_mf_portfolios

    cfg, conn = _setup(tmp_path)
    _pan(conn)
    mf_acc = _account(conn, external_id="MF-1", kind="mf_folio")
    specs = [
        ("F1", "INF000A98001", "Equity Scheme", "Flexi Cap Fund", "Shape One"),
        ("F2", "INF000A98002", "Equity Scheme", "Flexi Cap Fund", "Shape Two"),
        ("F3", "INF000A98003", "Equity Scheme", "Flexi Cap Fund", "Shape Three"),
        ("F4", "INF000A98004", "Equity Scheme", "Flexi Cap Fund", "Shape Four"),
        ("F5", "INF000A98005", "Equity Scheme", "Flexi Cap Fund", "Shape Five"),
    ]
    inst_ids = {}
    for key, isin, cat, sub, name in specs:
        inst = _inst(conn, kind="mutual_fund", isin=isin, name=name, category=cat, sub_category=sub)
        inst_ids[key] = inst
        _event(conn, mf_acc, inst, "100")
        _price(conn, inst, "10")  # 1000 each
    # Make one ETF too, matched by ISIN from the feed.
    etf = _inst(
        conn, kind="etf", isin="INF000A98006", name="Shape ETF",
        category="Exchange Traded Funds (ETFs)", sub_category="Equity ETF",
    )
    _event(conn, mf_acc, etf, "100")
    _price(conn, etf, "10")
    schemes = [
        ("F1", "AMC", "Shape One", "INF000A98001"),
        ("F2", "AMC", "Shape Two", "INF000A98002"),
        ("F3", "AMC", "Shape Three", "INF000A98003"),
        ("F4", "AMC", "Shape Four", "INF000A98004"),
        ("F5", "AMC", "Shape Five", "INF000A98005"),
        ("F6", "AMC", "Shape ETF", "INF000A98006"),
    ]

    def h(scheme: str, section: str, sub: str, name: str, isin: str, weight: object) -> tuple[object, ...]:
        return (scheme, "2026-12", "2026-12-31", section, sub, name, isin, None, 1, 1, weight, None)

    rows = [
        # F1: Indian shares (INE 01, IN9 01), foreign shares under Foreign Securities headings,
        # mutual fund unit INF... (even with type 01), ETF units, trust units, debenture, government
        # security and a negative share row.
        h("F1", "Equity & Equity related", "(a) Listed / awaiting listing on Stock Exchanges", "HDFC Bank Ltd", HDFC, 30),
        h("F1", "Equity Shares", "", "Bharti Airtel partly paid", "IN9397D01014", 5),
        h("F1", "Foreign Securities and /or overseas ETF", "", "Alphabet Inc.", "US02079K3059", 10),
        h("F1", "Foreign Securities", "", "Nvidia Corporation", "US67066G1040", 5),
        h("F1", "International Exchange Traded Funds", "", "iShares NASDAQ 100 UCITS ETF", "IE00B53SZB19", 5),
        h("F1", "Mutual Fund Units", "", "HDFC Liquid Fund", "INF179K01VX0", 5),
        h("F1", "Equity & Equity related", "Listed", "India Grid Trust", "INE219X23014", 5),
        h("F1", "Non-Convertible debentures / Bonds", "", "Sample Debentures", "INE000A02010", 5),
        h("F1", "Government Securities", "", "Government of India 2030", "IN0020200153", 5),
        h("F1", "Equity & Equity related", "Listed", "Negative Share Co", "INE000A01098", -5),
        # F2: duplicate same ISIN added together (55 + 5 = 60), negative payable no ISIN, and a
        # listed government security 45 -> total listed 100, covered 1000.
        h("F2", "Equity & Equity related", "Listed", "HDFC Bank Ltd", HDFC, 55),
        h("F2", "Equity & Equity related", "Listed", "HDFC Bank Ltd", HDFC, 5),
        h("F2", "Other Current Assets / (Liabilities)", "", "Net Receivables / (Payables)", "", -5),
        h("F2", "Government Securities", "", "Government of India 2030", "IN0020200153", 45),
        # F3: no-ISIN cash-like name under an equity heading is cash, not a company.
        h("F3", "Equity & Equity related", "Listed", "HDFC Bank Ltd", HDFC, 50),
        h("F3", "Equity & Equity related", "Listed", "Call, Cash & Other Assets", "", 50),
        # F4: no-ISIN company under an equity heading is a company.
        h("F4", "Equity & Equity related", "Listed", "HDFC Bank Ltd", HDFC, 60),
        h("F4", "Equity & Equity related", "Listed", "Unlisted Company With No Isin", "", 40),
        # F5: no-ISIN row with no equity section and a non-cash name is unidentified: its weight is
        # uncovered, never a company.
        h("F5", "", "", "Mystery Holding", "", 40),
        h("F5", "Equity & Equity related", "Listed", "HDFC Bank Ltd", HDFC, 60),
        # F6 ETF: opens up with an ordinary share row.
        h("F6", "Equity & Equity related", "Listed", "Infosys Ltd", INFY, 100),
    ]
    zst = _sync_feed(tmp_path / "shapes", schemes, rows)
    res = sync_mf_portfolios(conn, local_zst_path=zst)
    assert res["matched_schemes"] == 6
    lt = _report(conn)
    by_isin = {u.isin: u for u in lt.underlying_stocks}
    # F1: HDFC300 + Bharti50 + Alphabet100 + Nvidia50 = 500 company value; positive non-shares
    # 25% minus negative share 5% = 20%, covered 70% = 700.
    assert by_isin[HDFC].total_value == (
        Decimal("300.00") + Decimal("600.00") + Decimal("500.00") + Decimal("600.00") + Decimal("600.00")
    )
    assert by_isin["IN9397D01014"].total_value == Decimal("50.00")
    assert by_isin["US02079K3059"].total_value == Decimal("100.00")
    assert by_isin["US67066G1040"].total_value == Decimal("50.00")
    assert by_isin[INFY].total_value == Decimal("1000.00")
    assert "INF179K01VX0" not in by_isin
    assert "IE00B53SZB19" not in by_isin
    assert "INE219X23014" not in by_isin
    assert "INE000A02010" not in by_isin
    assert "IN0020200153" not in by_isin
    assert "INE000A01098" not in by_isin
    names = {u.name for u in lt.underlying_stocks}
    assert "HDFC Liquid Fund" not in names
    assert "Call, Cash & Other Assets" not in names
    assert "Net Receivables / (Payables)" not in names
    assert "Mystery Holding" not in names
    assert "Unlisted Company With No Isin" in names
    f1 = next(f for f in lt.funds if f.instrument_id == inst_ids["F1"])
    assert f1.status == "partial"
    assert f1.covered_value == Decimal("700.00")
    assert f1.uncovered_value == Decimal("300.00")
    assert f1.not_in_shares_value == Decimal("200.00")  # +25% -5% of 1000
    assert f1.trust_units_value == Decimal("50.00")
    f2 = next(f for f in lt.funds if f.instrument_id == inst_ids["F2"])
    assert f2.status == "covered"
    assert f2.covered_value == Decimal("1000.00")
    assert f2.share_weight_pct == Decimal("60.0")
    assert f2.not_in_shares_weight_pct == Decimal("40.0")
    assert f2.not_in_shares_value == Decimal("400.00")
    f3 = next(f for f in lt.funds if f.instrument_id == inst_ids["F3"])
    assert f3.share_weight_pct == Decimal("50.0")
    assert f3.not_in_shares_weight_pct == Decimal("50.0")
    f4 = next(f for f in lt.funds if f.instrument_id == inst_ids["F4"])
    assert f4.share_weight_pct == Decimal("100.0")
    assert "Unlisted Company With No Isin" in names
    f5 = next(f for f in lt.funds if f.instrument_id == inst_ids["F5"])
    assert f5.status == "partial"
    assert f5.covered_value == Decimal("600.00")
    assert f5.uncovered_value == Decimal("400.00")
    assert f5.share_weight_pct == Decimal("60.0")
    f6 = next(f for f in lt.funds if f.instrument_id == etf)
    assert f6.status == "covered"
    assert f6.covered_value == Decimal("1000.00")
    conn.close()

# ----------------------------------------------------------------------------------------------
# Every disclosed row is kept as published (schema v4)
# ----------------------------------------------------------------------------------------------

def _synced_fund(tmp_path: Path, rows: list[tuple[str, str, str, str | None, object]]):
    """Hold ₹1,000 of one fund, sync these (section, name, isin, industry, weight) rows, report."""
    from chavanni.core.feeds.mf_portfolios import sync_mf_portfolios

    _cfg, conn = _setup(tmp_path)
    _pan(conn)
    acc = _account(conn, external_id="MF-1", kind="mf_folio")
    fund = _inst(
        conn, kind="mutual_fund", isin="INF000A97001", name="Row Shape Fund",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    _event(conn, acc, fund, "10")
    _price(conn, fund, "100")
    feed = [
        ("F1", "2026-12", "2026-12-31", section, "", name, isin, industry, 1, 1, weight, None)
        for section, name, isin, industry, weight in rows
    ]
    zst = _sync_feed(tmp_path / "feed", [("F1", "AMC", "Row Shape Fund", "INF000A97001")], feed)
    sync_mf_portfolios(conn, local_zst_path=zst)
    lt = _report(conn)
    conn.close()
    return lt, next(f for f in lt.funds if f.name == "Row Shape Fund")

EQ = "Equity & Equity related"

def test_every_row_without_an_isin_counts_so_a_full_disclosure_is_trusted(tmp_path: Path) -> None:
    lt, fund = _synced_fund(
        tmp_path,
        [
            (EQ, "HDFC Bank Ltd", HDFC, "Banks", 98),
            ("TREPS / Reverse Repo", "Clearing Corporation of India", "", None, 3),
            ("Others", "Net Receivables / (Payables)", "", None, -1),
        ],
    )
    assert fund.status == "covered" and fund.covered_value == Decimal("1000.00")
    assert fund.not_in_shares_value == Decimal("20.00")
    assert {u.name: u.total_value for u in lt.underlying_stocks} == {"HDFC Bank Ltd": Decimal("980.00")}

@pytest.mark.parametrize(
    ("long", "short"), [([70], Decimal("-69.5")), ([70, 30], Decimal("-99"))]
)
def test_short_futures_do_not_turn_percent_weights_into_fractions(
    tmp_path: Path, long: list[int], short: Decimal
) -> None:
    shares = [("HDFC Bank Ltd", HDFC), ("Infosys Ltd", INFY)]
    rows = [(EQ, name, isin, None, w) for (name, isin), w in zip(shares, long, strict=False)]
    lt, fund = _synced_fund(tmp_path, [*rows, ("Derivatives", "HDFC Futures", "", None, float(short))])
    assert all(u.total_value <= Decimal("1000") for u in lt.underlying_stocks)
    assert fund.status != "covered"

def test_fraction_weights_are_still_read_as_percent(tmp_path: Path) -> None:
    lt, fund = _synced_fund(
        tmp_path, [(EQ, "HDFC Bank Ltd", HDFC, None, 0.6), (EQ, "Infosys Ltd", INFY, None, 0.4)]
    )
    assert fund.status == "covered"
    assert {u.name: u.total_value for u in lt.underlying_stocks} == {
        "HDFC Bank Ltd": Decimal("600.00"), "Infosys Ltd": Decimal("400.00"),
    }

@pytest.mark.parametrize("flip", [False, True])
def test_share_and_future_with_one_isin_stay_apart_in_any_order(tmp_path: Path, flip: bool) -> None:
    rows: list[tuple[str, str, str, str | None, object]] = [
        ("Derivatives", "HDFC Bank Ltd", HDFC, None, -10),
        (EQ, "HDFC Bank Ltd", HDFC, "Banks", 60),
        (EQ, "Infosys Ltd", INFY, "IT", 50),
    ]
    lt, fund = _synced_fund(tmp_path, rows[::-1] if flip else rows)
    assert {u.name: u.total_value for u in lt.underlying_stocks} == {
        "HDFC Bank Ltd": Decimal("600.00"), "Infosys Ltd": Decimal("500.00"),
    }
    assert fund.not_in_shares_value == Decimal("-100.00")

@pytest.mark.parametrize("placeholder", ["N/A", "-", "nil", ""])
def test_placeholder_isins_do_not_join_different_rows(tmp_path: Path, placeholder: str) -> None:
    lt, fund = _synced_fund(
        tmp_path,
        [
            (EQ, "HDFC Bank Ltd", HDFC, "Banks", 50),
            (EQ, "Unlisted Co", placeholder, None, 10),
            (EQ, "TREPS", placeholder, None, 40),
        ],
    )
    by_name = {u.name: u for u in lt.underlying_stocks}
    assert by_name["Unlisted Co"].total_value == Decimal("100.00")
    assert by_name["Unlisted Co"].no_isin is True
    assert "TREPS" not in by_name
    assert fund.not_in_shares_value == Decimal("400.00")

def test_a_foreign_fund_named_only_by_its_industry_is_not_a_company(tmp_path: Path) -> None:
    lt, fund = _synced_fund(
        tmp_path,
        [
            ("Privately placed / Unlisted", "Sample Global Innovation S USD ACC", "LU1547288214",
             "Overseas Mutual Fund", 80),
            ("Foreign Securities", "Royal Gold Inc", "US7802871084", "Metals & Mining", 15),
            ("Foreign Securities", "SPDR Gold Shares", "US78463V1070", None, 2),
            ("", "ISHARES MSCI INTERNATIONAL", "US46434V4564", "Financial Services", 3),
        ],
    )
    assert {u.name for u in lt.underlying_stocks} == {"Royal Gold Inc"}
    assert fund.not_in_shares_value == Decimal("850.00")

def test_a_company_with_future_in_its_name_is_a_company(tmp_path: Path) -> None:
    lt, _fund = _synced_fund(
        tmp_path,
        [
            (EQ, "Sample Future Tek Ltd", "INE000A01012", None, 60),
            (EQ, "HDFC Bank Ltd Future 31-Dec-2026", HDFC, None, 40),
        ],
    )
    assert {u.name for u in lt.underlying_stocks} == {"Sample Future Tek Ltd"}

def test_metal_and_repo_rows_are_never_companies(tmp_path: Path) -> None:
    """Real row shapes: metal under an equity heading, and house codes that look like ISINs."""
    lt, fund = _synced_fund(
        tmp_path,
        [
            (EQ, "SILVER PHYSICAL -PURITY 999", "", "Precious Metals", 30),
            ("Others", "GOLD 995 Finnese", "IDIA00190068", "OTHERS", 15),
            ("", "SILVER", "IDIA00269689", None, 5),
            ("", "Silver", "IDIA00500002", None, 5),  # this house code passes the check digit
            ("", "Gold - Mumbai", "IDIA00500001", None, 5),
            ("TREPS / Reverse Repo Investments", "Reverse Repo", "GSECREPO1222", "Sovereign", 10),
            ("Reverse Repo / TREPS", "Clearing Corporation of India Ltd", "GSECREPO1179", None, 5),
            (EQ, "Bank Central Asia Tbk PT", "ID1000109507", "Banks", 10),
            (EQ, "Gold Circuit Electronics Ltd", "TW0002368008", "Electronic Components", 5),
            (EQ, "Sample Finance Ltd", "DUMMY2697584", "Finance", 5),
            (EQ, "Gold Sample Jewellers Ltd", "", None, 5),
        ],
    )
    assert {u.name for u in lt.underlying_stocks} == {
        "Bank Central Asia Tbk PT", "Gold Circuit Electronics Ltd", "Sample Finance Ltd",
        "Gold Sample Jewellers Ltd",
    }
    assert fund.status == "covered"
    assert fund.not_in_shares_value == Decimal("750.00")
