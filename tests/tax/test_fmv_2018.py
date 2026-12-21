"""31-Jan-2018 values for listed shares and ETFs, and user entries (issue #24).

All PANs, names and statements here are made up. The shipped data came from the two official
exchange files for 31 January 2018 (scripts/build_fmv_2018.py). Figures are worked out by hand.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.feeds.historical_mf import seed_2018_fmvs_offline
from chavanni.core.ingest.pipeline import commit_import, preview_import, reverse_import
from chavanni.core.ledger import fmv_2018 as fmv_mod
from chavanni.core.ledger.engine import load_ledger
from chavanni.core.ledger.fmv_2018 import (
    fmv_2018_source_label,
    listed_fmv_2018,
    listed_fmv_for_isin,
)
from chavanni.core.ledger.quality import fmv_2018_missing
from chavanni.core.pans import pan_ids
from chavanni.core.tax.gains import realized_gains
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "QQQQQ1111Q"  # allow-listed made-up sample PAN
FY = "2026-27"
ORIGIN = {"Origin": "https://localhost"}
HDFC_BANK_OLD = "INE040A01026"
HDFC_BANK_NEW = "INE040A01034"
RELIANCE = "INE002A01018"
INFY = "INE009A01021"
MISSING = "INE680T01A06"
CSV_HEADER = (
    b"symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
)

@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)

def _setup(tmp_path: Path) -> tuple[Config, sqlite3.Connection]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test Person', 1, '2016-01-01')",
            (PAN,),
        )
    return cfg, conn

def _account(conn: sqlite3.Connection, external_id: str = "A1") -> int:
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
                "VALUES ('demat', 'TestBroker', ?, ?, '2016-01-01')",
                (external_id, PAN),
            ).lastrowid
        )

def _instrument(conn: sqlite3.Connection, isin: str, *, kind: str = "equity", ticker: str | None = None, name: str = "Test Ltd") -> int:
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, ticker, name) VALUES (?, ?, ?, ?)",
                (kind, isin, ticker, name),
            ).lastrowid
        )

def _event(
    conn: sqlite3.Connection,
    account_id: int,
    instrument_id: int,
    event_type: str,
    day: str,
    qty: str,
    amount: str,
    *,
    price: str = "0",
    dedup: str | None = None,
) -> None:
    with write_tx(conn):
        conn.execute(
            """
            INSERT INTO ledger_events (
                event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees,
                source_kind, dedup_key, occurrence_index, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, '0', 'manual', ?, 0, '2026-01-01')
            """,
            (event_type, account_id, instrument_id, day, qty, price, amount, dedup or f"{event_type}-{day}-{qty}"),
        )

def _client(cfg: Config, conn: sqlite3.Connection) -> TestClient:
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client

def _pid(conn: sqlite3.Connection) -> str:
    return pan_ids(conn)[PAN]

# --------------------------------------------------------------------------------------
# The shipped exchange list
# --------------------------------------------------------------------------------------

def test_shipped_list_uses_high_lower_dual_listing_and_ignores_bse_6xxxxx() -> None:
    table = listed_fmv_2018()
    # HDFC Bank: NSE high 2013.50, BSE normal 500180 high 2011.90, BSE 600180 high 2095.00 (a
    # separate window, never used). Lower of NSE/BSE = 2011.90.
    assert listed_fmv_for_isin(HDFC_BANK_OLD) == (
        Decimal("2011.90"),
        "nse_bse_low",
    )
    # Reliance: NSE 964.50, BSE 964.90 -> lower 964.50. Infosys: 1166.60 vs 1166.00 -> 1166.00.
    assert table[RELIANCE][0] == Decimal("964.50")
    assert table[INFY][0] == Decimal("1166.00")
    # BSE-only share uses the BSE high.
    assert listed_fmv_for_isin("INE001E01012") == (Decimal("424.50"), "bse_high")
    # NSE-only share uses the NSE high.
    assert listed_fmv_for_isin("INE025A01027") == (Decimal("80.45"), "nse_high")
    # Equity ETF: Nifty BeES lower of 1138.50 (NSE) and 1138.70 (BSE).
    assert listed_fmv_for_isin("INF732E01011") == (Decimal("1138.50"), "nse_bse_low")
    # Bonds, gold/gold bonds, non-equity and debt funds are not in the list.
    for isin in (
        "IN0020150101",  # SGB 2016-I gold bond
        "INF732E01102",  # GOLDBEES
        "INF732E01037",  # LIQUIDBEES
        "INE306N07BM6",  # a bond
        "INF204KB1882",  # Reliance long-term gilt ETF
        "INF760K01BR1",  # Canara Robeco Gold ETF
        "INE304A04012",  # partly paid / preference series, not an ordinary share
        "INF732E01227",  # Nippon India ETF Hang Seng BeES (foreign index)
        "INF247L01031",  # Motilal Oswal Nasdaq 100 ETF (foreign index)
    ):
        assert isin not in table
    # HDFC (the parent, not HDFC Bank): NSE 1963.05 vs BSE 1962.80 -> lower 1962.80.
    assert table["INE001A01036"][0] == Decimal("1962.80")

def test_changed_isin_is_not_mapped_to_an_older_security() -> None:
    # HDFC Bank changed ISIN after 31 Jan 2018 (INE040A01026 -> INE040A01034) because of a split.
    # The old price is per old share, so the new ISIN must stay missing, never use its predecessor.
    assert listed_fmv_for_isin(HDFC_BANK_NEW) is None
    assert listed_fmv_for_isin("INE040A01042") is None
    assert listed_fmv_for_isin(MISSING) is None
    assert listed_fmv_for_isin("INE040A01099") is None
    assert listed_fmv_for_isin("NOTANISIN") is None

def test_shipped_fmv_file_matches_the_sha256_in_code() -> None:
    from importlib import resources

    text = resources.files("chavanni").joinpath("data", "fmv_2018_01_31.csv").read_bytes()
    assert hashlib.sha256(text).hexdigest() == fmv_mod.FMV_DATA_SHA256

@pytest.mark.parametrize("damage", ["missing", "truncated", "bad_utf8", "bad_value", "partial"])
def test_damaged_or_missing_list_is_ignored_as_a_whole_and_pages_keep_working(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    damage: str,
) -> None:
    cfg, conn = _setup(tmp_path)
    acc = _account(conn)
    inst = _instrument(conn, RELIANCE, ticker="RELIANCE", name="Reliance Industries")
    _event(conn, acc, inst, "BUY", "2017-05-10", "10", "1000", price="100")
    _event(conn, acc, inst, "SELL", "2026-06-10", "10", "30000", price="3000")
    with _client(cfg, conn) as client:
        pid = _pid(conn)
        good = listed_fmv_2018()
        assert RELIANCE in good
        original = fmv_mod._read_shipped_bytes()
        if damage == "missing":
            def broken() -> bytes:
                raise FileNotFoundError("fmv_2018_01_31.csv")
            monkeypatch.setattr(fmv_mod, "_read_shipped_bytes", broken)
        elif damage == "truncated":
            monkeypatch.setattr(fmv_mod, "_read_shipped_bytes", lambda: original[: len(original) // 2])
        elif damage == "bad_utf8":
            monkeypatch.setattr(fmv_mod, "_read_shipped_bytes", lambda: b"\xff\xfe\x00broken")
        elif damage == "bad_value":
            payload = b"isin,fmv,source\nINE002A01018,NaN,nse_bse_low\n"
            monkeypatch.setattr(fmv_mod, "_read_shipped_bytes", lambda: payload)
            monkeypatch.setattr(fmv_mod, "FMV_DATA_SHA256", hashlib.sha256(payload).hexdigest())
        else:
            payload = (
                b"isin,fmv,source\nINE002A01018,964.50,nse_bse_low\n"
                b"INE009A01021,not-a-number,nse_bse_low\n"
            )
            monkeypatch.setattr(fmv_mod, "_read_shipped_bytes", lambda: payload)
            monkeypatch.setattr(fmv_mod, "FMV_DATA_SHA256", hashlib.sha256(payload).hexdigest())
        fmv_mod.listed_fmv_2018.cache_clear()
        try:
            with caplog.at_level(logging.ERROR):
                assert listed_fmv_2018() == {}
                assert client.get(f"/api/overview?pan_id={pid}").status_code == 200
                assert client.get(f"/api/holdings?pan_id={pid}").status_code == 200
                assert client.get(f"/api/holdings/{inst}?pan_id={pid}").status_code == 200
                gains = client.get(f"/api/gains?fy={FY}&pan_id={pid}")
                assert gains.status_code == 200
                row = gains.json()["rows"][0]
                assert row["fmv_2018_total"] is None
                assert row["cost_of_acquisition"] == "1000.00"
                assert row["gain"] == "29000.00"
                assert any(
                    r["code"] == "fmv_2018_missing" for r in row["quality"]["reasons"]
                )
            errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
            assert len(errors) == 1
            assert "31-Jan-2018" in errors[0].getMessage()
        finally:
            fmv_mod.listed_fmv_2018.cache_clear()
    conn.close()

def test_source_labels_say_entered_by_you_for_user_values() -> None:
    assert fmv_2018_source_label("user") == "Entered by you"
    assert "not verified" in (fmv_2018_source_label("nse_bse_low") or "")
    assert "31 Jan 2018" in (fmv_2018_source_label("nse_high") or "")
def test_dual_listing_note_only_when_the_value_changes_the_cost(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    acc = _account(conn)
    inst = _instrument(conn, RELIANCE, ticker="RELIANCE", name="Reliance Industries")
    # Cost is 1,000 per share, above the dual-listing value 964.50: the cost is unchanged.
    _event(conn, acc, inst, "BUY", "2017-05-10", "10", "10000", price="1000")
    _event(conn, acc, inst, "SELL", "2026-06-10", "10", "30000", price="3000")
    with _client(cfg, conn) as client:
        gains = client.get(f"/api/gains?fy={FY}&pan_id={_pid(conn)}").json()
        row = gains["rows"][0]
        assert row["grandfathered"] is False
        assert row["cost_of_acquisition"] == "10000.00"
        assert row["rule_note"] is None
        assert row["quality"]["state"] == "exact"
        assert gains["tax_quality"]["state"] == "exact"
        csv_resp = client.get(
            f"/api/gains/schedule-112a.csv?fy={FY}&pan_id={_pid(conn)}"
        )
        assert "Complete, not verified" not in csv_resp.text
        assert "Complete" in csv_resp.text
    conn.close()

# --------------------------------------------------------------------------------------
# Grandfathering figures with the shipped list
# --------------------------------------------------------------------------------------

def test_pre_2018_lot_with_unchanged_isin_is_grandfathered_from_the_shipped_value(
    tmp_path: Path,
) -> None:
    cfg, conn = _setup(tmp_path)
    acc = _account(conn)
    inst = _instrument(conn, HDFC_BANK_OLD, ticker="HDFCBANK", name="HDFC Bank Ltd")
    # 10 shares bought 1 Jun 2017 for 1,000 (100 each), sold 10 Jun 2026 for 30,000 (3,000 each).
    _event(conn, acc, inst, "BUY", "2017-06-01", "10", "1000", price="100")
    _event(conn, acc, inst, "SELL", "2026-06-10", "10", "30000", price="3000")
    ledger = load_ledger(conn)
    assert ledger.nav_2018[inst] == Decimal("2011.90")
    assert ledger.nav_2018_source[inst] == "nse_bse_low"
    rep = realized_gains(ledger, FY, PAN)
    row = rep.rows[0]
    # FMV total 10 x 2011.90 = 20,119. Deemed cost = max(1,000, min(20,119, 30,000)) = 20,119.
    # Gain = 30,000 - 20,119 = 9,881.
    assert row.grandfathered is True
    assert row.fmv_2018_total == Decimal("20119.00")
    assert row.cost_of_acquisition == Decimal("20119.00")
    assert row.gain == Decimal("9881.00")
    conn.close()

def test_pre_2018_lot_with_changed_isin_gets_no_shipped_value_and_is_marked_missing(
    tmp_path: Path,
) -> None:
    cfg, conn = _setup(tmp_path)
    acc = _account(conn)
    inst = _instrument(conn, HDFC_BANK_NEW, ticker="HDFCBANK", name="HDFC Bank Ltd")
    # 20 shares bought 1 Jun 2017 for 10,000 (500 each), sold 10 Jun 2026 for 40,000 (2,000 each).
    _event(conn, acc, inst, "BUY", "2017-06-01", "20", "10000", price="500")
    _event(conn, acc, inst, "SELL", "2026-06-10", "20", "40000", price="2000")
    ledger = load_ledger(conn)
    assert inst not in ledger.nav_2018
    assert inst not in ledger.nav_2018_source
    rep = realized_gains(ledger, FY, PAN)
    row = rep.rows[0]
    assert row.grandfathered is False
    assert row.fmv_2018_total is None
    assert row.cost_of_acquisition == Decimal("10000.00")
    assert row.gain == Decimal("30000.00")
    assert any(
        r["code"] == "fmv_2018_missing" for r in client_gains_quality(rep, ledger, row)
    )
    conn.close()

def client_gains_quality(rep, ledger, row) -> list[dict]:
    from chavanni.core.ledger.quality import quality_payload, realized_row_quality

    return quality_payload(realized_row_quality(ledger, row))["reasons"]

def test_shipped_list_is_never_used_for_a_mutual_fund_that_is_not_exchange_traded(
    tmp_path: Path,
) -> None:
    cfg, conn = _setup(tmp_path)
    acc = _account(conn)
    # This ISIN is in the shipped list as an ETF, but the instrument is an ordinary equity fund.
    inst = _instrument(conn, "INF732E01011", kind="mutual_fund", name="Test Equity Fund - Direct Growth")
    with write_tx(conn):
        conn.execute(
            "UPDATE instruments SET category = 'Equity Scheme', sub_category = 'Large Cap Fund' WHERE id = ?",
            (inst,),
        )
    _event(conn, acc, inst, "BUY", "2017-05-10", "10", "1000", price="100")
    _event(conn, acc, inst, "SELL", "2026-06-10", "10", "30000", price="3000")
    ledger = load_ledger(conn)
    assert listed_fmv_for_isin("INF732E01011") is not None
    assert inst not in ledger.nav_2018
    rep = realized_gains(ledger, FY, PAN)
    row = rep.rows[0]
    assert row.fmv_2018_total is None
    assert row.gain == Decimal("29000.00")
    assert any(
        r["code"] == "fmv_2018_missing" for r in client_gains_quality(rep, ledger, row)
    )

    # Its own stored NAV (seeded by the historical feed) is what applies instead.
    with write_tx(conn):
        conn.execute(
            "INSERT INTO nav_2018_01_31 (instrument_id, fmv, source) VALUES (?, '500.00', 'casparser_isin')",
            (inst,),
        )
    ledger2 = load_ledger(conn)
    assert ledger2.nav_2018[inst] == Decimal("500.00")
    assert ledger2.nav_2018_source[inst] == "casparser_isin"
    rep2 = realized_gains(ledger2, FY, PAN)
    row2 = rep2.rows[0]
    assert row2.fmv_2018_total == Decimal("5000.00")
    assert row2.gain == Decimal("25000.00")
    conn.close()

def test_split_after_31_jan_2018_still_gets_no_value_even_with_the_shipped_list(
    tmp_path: Path,
) -> None:
    cfg, conn = _setup(tmp_path)
    acc = _account(conn)
    inst = _instrument(conn, INFY, ticker="INFY", name="Infosys Ltd")
    assert listed_fmv_for_isin(INFY) is not None
    _event(conn, acc, inst, "BUY", "2017-05-01", "100", "90000", price="900")
    with write_tx(conn):
        conn.execute(
            "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, ratio_den, source, created_at) "
            "VALUES (?, 'SPLIT', '2018-09-04', '2', '1', 'test', '2026-01-01')",
            (inst,),
        )
    _event(conn, acc, inst, "SELL", "2026-07-01", "100", "180000", price="1800")
    rep = realized_gains(load_ledger(conn), FY, PAN)
    row = rep.rows[0]
    assert row.grandfathered is False
    assert row.fmv_2018_total is None
    assert row.cost_of_acquisition == Decimal("45000.00")
    conn.close()

def test_missing_value_shows_fmv_2018_missing_until_the_user_enters_it(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    acc = _account(conn)
    inst = _instrument(conn, MISSING, ticker="TESTCO", name="Test Co Ltd")
    _event(conn, acc, inst, "BUY", "2017-05-10", "10", "1000", price="100")
    ledger = load_ledger(conn)
    assert fmv_2018_missing(ledger, inst, date(2017, 5, 10)) is True
    assert realized_gains(ledger, FY, PAN).rows == []
    conn.close()

def test_user_value_is_refused_below_one_paise_and_for_kinds_where_the_rule_does_not_apply(
    tmp_path: Path,
) -> None:
    cfg, conn = _setup(tmp_path)
    _account(conn)
    equity = _instrument(conn, MISSING, ticker="TESTCO", name="Test Co Ltd")
    fund = _instrument(
        conn,
        "INF000C00010",
        kind="mutual_fund",
        name="Test Equity Fund - Direct Growth",
    )
    with write_tx(conn):
        conn.execute(
            "UPDATE instruments SET category = 'Equity Scheme', sub_category = 'Large Cap Fund' WHERE id = ?",
            (fund,),
        )
        conn.execute(
            "INSERT INTO instruments (kind, isin, name, category, sub_category) "
            "VALUES ('mutual_fund', 'INF000C00099', 'Test Liquid Fund', 'Debt Scheme', 'Liquid Fund')"
        )
        conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('etf', 'INF732E01011', 'Nifty BeES')"
        )
        nifty_etf = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('etf', 'INF732E01102', 'Gold BeES')"
        )
        gold_etf = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        liquid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('sgb', 'IN0020150101', 'SGB 2016-I')"
        )
        sgb = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO instruments (kind, name) VALUES ('epf', 'EPF')"
        )
        epf = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('custom', 'INE000T68A02', 'A Bond')"
        )
        custom = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

    with _client(cfg, conn) as client:
        # Values below 0.01 would round to ₹0.00 and are refused.
        for bad in ("0.004", "0.00000001", "0.009"):
            r = client.put(
                f"/api/instruments/{equity}/fmv-2018", json={"fmv": bad}, headers=ORIGIN
            )
            assert r.status_code == 400, (bad, r.text)
        r = client.put(
            f"/api/instruments/{equity}/fmv-2018", json={"fmv": "0.01"}, headers=ORIGIN
        )
        assert r.status_code == 200, r.text
        assert r.json()["fmv"] == "0.01"

        # Equity shares and equity-oriented funds/ETFs are accepted.
        assert (
            client.put(
                f"/api/instruments/{fund}/fmv-2018", json={"fmv": "123.45"}, headers=ORIGIN
            ).status_code
            == 200
        )
        assert (
            client.put(
                f"/api/instruments/{nifty_etf}/fmv-2018", json={"fmv": "100"}, headers=ORIGIN
            ).status_code
            == 200
        )
        for inst in (liquid, gold_etf, sgb, epf, custom):
            r = client.put(
                f"/api/instruments/{inst}/fmv-2018", json={"fmv": "100"}, headers=ORIGIN
            )
            assert r.status_code == 400, (inst, r.text)
            assert "applies" in r.json()["detail"].lower()
        # Ids outside SQLite's signed 64-bit range are a 4xx, not a 500.
        huge = (1 << 63) + 10
        for method in ("get", "put", "delete"):
            kwargs = {"json": {"fmv": "100"}} if method == "put" else {}
            r = getattr(client, method)(
                f"/api/instruments/{huge}/fmv-2018", headers=ORIGIN, **kwargs
            )
            assert 400 <= r.status_code < 500, (method, r.status_code, r.text)
    conn.close()
@pytest.mark.parametrize(
    ("splits", "expected"),
    [
        ([], None),
        ([("BONUS", "2019-09-19", "1", "1")], None),
        ([("SPLIT", "2018-01-31", "2", "1")], None),
        ([("SPLIT", "2018-02-01", "2", "1")], "split on 1 Feb 2018"),
        ([("SPLIT", "2022-07-28", "10", "1"), ("SPLIT", "2019-09-19", "2", "1")], "split on 19 Sep 2019"),
        ([("SPLIT", "2019-09-19", "1", "10")], "consolidation on 19 Sep 2019"),
    ],
)
def test_form_names_the_first_recorded_split_after_jan_2018(
    tmp_path: Path, splits: list[tuple[str, str, str, str]], expected: str | None
) -> None:
    """The value is used only for sales before that split, so the form must not ask to divide by it."""
    cfg, conn = _setup(tmp_path)
    acc = _account(conn)
    inst = _instrument(conn, MISSING, ticker="TESTCO", name="Test Co Ltd")
    _event(conn, acc, inst, "BUY", "2017-05-10", "100", "1000", price="10")
    for kind, ex_date, num, den in splits:
        with write_tx(conn):
            conn.execute(
                "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, "
                "ratio_den, source, created_at) VALUES (?, ?, ?, ?, ?, 'test', '2026-01-01')",
                (inst, kind, ex_date, num, den),
            )
    with _client(cfg, conn) as client:
        assert client.get(f"/api/holdings/{inst}").json()["fmv_2018_split"] == expected
    conn.close()

def test_sold_out_pre_2018_lot_is_marked_and_link_opens_its_fmv_form(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    acc = _account(conn)
    inst = _instrument(conn, MISSING, ticker="TESTCO", name="Test Co Ltd")
    _event(conn, acc, inst, "BUY", "2017-05-10", "10", "1000", price="100")
    _event(conn, acc, inst, "SELL", "2026-06-10", "10", "30000", price="3000")
    with _client(cfg, conn) as client:
        pid = _pid(conn)
        gains = client.get(f"/api/gains?fy={FY}&pan_id={pid}").json()
        row = gains["rows"][0]
        reason = next(
            r for r in row["quality"]["reasons"] if r["code"] == "fmv_2018_missing"
        )
        expected_link = f"/holdings?instrument={inst}&fmv=1"
        assert reason["link_path"] == expected_link
        assert row["quality"]["link_path"] == expected_link
        assert gains["tax_quality"]["link_path"] == expected_link

        detail = client.get(f"/api/holdings/{inst}?pan_id={pid}").json()
        assert detail["fmv_2018_applicable"] is True
        assert detail["fmv_2018_01_31"] is None

        # Enter a value, then remove it: the sold-out instrument still has its form and stays visible.
        r = client.put(f"/api/instruments/{inst}/fmv-2018", json={"fmv": "150"}, headers=ORIGIN)
        assert r.status_code == 200, r.text
        assert client.get(f"/api/holdings/{inst}?pan_id={pid}").json()["fmv_2018_applicable"] is True
        d = client.delete(f"/api/instruments/{inst}/fmv-2018", headers=ORIGIN)
        assert d.status_code == 200
        after = client.get(f"/api/holdings/{inst}?pan_id={pid}").json()
        assert after["fmv_2018_applicable"] is True
        assert after["fmv_2018_01_31"] is None

        health = client.get(f"/api/data-health?pan_id={pid}").json()
        item = next(i for i in health["items"] if i["code"] == "fmv_2018_missing")
        assert "instrument=" in item["link_path"]
        assert f"instrument={inst}" in item["link_path"]
        assert "fmv=1" in item["link_path"]
        assert item["link_path"].startswith("/holdings?")
    conn.close()

def test_user_entered_value_is_editable_removable_and_used_for_tax(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    acc = _account(conn)
    inst = _instrument(conn, MISSING, ticker="TESTCO", name="Test Co Ltd")
    _event(conn, acc, inst, "BUY", "2017-05-10", "10", "1000", price="100")
    _event(conn, acc, inst, "SELL", "2026-06-10", "10", "30000", price="3000")
    with _client(cfg, conn) as client:
        pid = _pid(conn)
        missing = client.get(f"/api/gains?fy={FY}&pan_id={pid}").json()
        assert missing["rows"][0]["quality"]["state"] == "incomplete"
        assert any(
            r["code"] == "fmv_2018_missing" for r in missing["rows"][0]["quality"]["reasons"]
        )
        assert missing["tax_quality"]["state"] == "incomplete"

        # Enter 150 per share: FMV total 1,500, deemed cost 1,500, gain 30,000 - 1,500 = 28,500.
        r = client.put(
            f"/api/instruments/{inst}/fmv-2018",
            json={"fmv": "150.00"},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["fmv"] == "150.00"
        assert body["entered_by_user"] is True
        assert body["source_label"] == "Entered by you"

        detail = client.get(f"/api/holdings/{inst}?pan_id={pid}").json()
        assert detail["fmv_2018_01_31"] == "150.00"
        assert detail["fmv_2018_entered_by_user"] is True
        assert detail["fmv_2018_source_label"] == "Entered by you"

        gains = client.get(f"/api/gains?fy={FY}&pan_id={pid}").json()
        row = gains["rows"][0]
        assert row["grandfathered"] is True
        assert row["fmv_2018_total"] == "1500.00"
        assert row["gain"] == "28500.00"
        assert not any(r["code"] == "fmv_2018_missing" for r in row["quality"]["reasons"])

        # Editable: 200 per share -> FMV 2,000 -> gain 28,000.
        r = client.put(
            f"/api/instruments/{inst}/fmv-2018",
            json={"fmv": "200"},
            headers=ORIGIN,
        )
        assert r.status_code == 200
        assert r.json()["fmv"] == "200.00"
        gains2 = client.get(f"/api/gains?fy={FY}&pan_id={pid}").json()
        assert gains2["rows"][0]["gain"] == "28000.00"

        # Refuses a zero, negative, exponent or non-number and changes nothing.
        for bad in ("0", "-5", "1e2", "NaN", "1,20", ""):
            bad_r = client.put(
                f"/api/instruments/{inst}/fmv-2018",
                json={"fmv": bad},
                headers=ORIGIN,
            )
            assert bad_r.status_code == 400, (bad, bad_r.text)
        assert client.get(f"/api/instruments/{inst}/fmv-2018").json()["fmv"] == "200.00"

        # Removable: back to missing, and the sale is incomplete again.
        d = client.delete(f"/api/instruments/{inst}/fmv-2018", headers=ORIGIN)
        assert d.status_code == 200
        assert d.json()["fmv"] is None
        assert d.json()["entered_by_user"] is False
        gains3 = client.get(f"/api/gains?fy={FY}&pan_id={pid}").json()
        assert any(
            r["code"] == "fmv_2018_missing" for r in gains3["rows"][0]["quality"]["reasons"]
        )
        detail2 = client.get(f"/api/holdings/{inst}?pan_id={pid}").json()
        assert detail2["fmv_2018_01_31"] is None
    conn.close()

def test_user_entry_is_a_separate_row_and_removing_restores_stored_official_value(
    tmp_path: Path,
) -> None:
    cfg, conn = _setup(tmp_path)
    acc = _account(conn)
    inst = _instrument(conn, MISSING, ticker="TESTCO", name="Test Co Ltd")
    _event(conn, acc, inst, "BUY", "2016-05-10", "10", "1000", price="100")
    _event(conn, acc, inst, "SELL", "2026-06-10", "10", "30000", price="3000")
    # An official/stored value seeded by a feed must not be overwritten or deleted by a user entry.
    with write_tx(conn):
        conn.execute(
            "INSERT INTO nav_2018_01_31 (instrument_id, fmv, source) VALUES (?, '44.89', 'casparser_isin')",
            (inst,),
        )
    with _client(cfg, conn) as client:
        pid = _pid(conn)
        base = client.get(f"/api/instruments/{inst}/fmv-2018").json()
        assert base["fmv"] == "44.89" and base["source"] == "casparser_isin"

        r = client.put(
            f"/api/instruments/{inst}/fmv-2018", json={"fmv": "45.00"}, headers=ORIGIN
        )
        assert r.status_code == 200, r.text
        assert r.json()["fmv"] == "45.00" and r.json()["entered_by_user"] is True
        rows = [
            (row["fmv"], row["source"])
            for row in conn.execute(
                "SELECT fmv, source FROM nav_2018_01_31 WHERE instrument_id = ? ORDER BY source",
                (inst,),
            )
        ]
        assert rows == [("44.89", "casparser_isin"), ("45.00", "user")]
        gains_user = client.get(f"/api/gains?fy={FY}&pan_id={pid}").json()
        assert gains_user["rows"][0]["fmv_2018_total"] == "450.00"

        d = client.delete(f"/api/instruments/{inst}/fmv-2018", headers=ORIGIN)
        assert d.status_code == 200
        body = d.json()
        assert body["fmv"] == "44.89"
        assert body["source"] == "casparser_isin"
        assert body["entered_by_user"] is False
        rows = [
            (row["fmv"], row["source"])
            for row in conn.execute(
                "SELECT fmv, source FROM nav_2018_01_31 WHERE instrument_id = ? ORDER BY source",
                (inst,),
            )
        ]
        assert rows == [("44.89", "casparser_isin")]
        gains_official = client.get(f"/api/gains?fy={FY}&pan_id={pid}").json()
        assert gains_official["rows"][0]["fmv_2018_total"] == "448.90"
    conn.close()

def test_entered_value_is_returned_exactly_without_rounding_to_two_decimals(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    acc = _account(conn)
    inst = _instrument(conn, MISSING, ticker="TESTCO", name="Test Co Ltd")
    _event(conn, acc, inst, "BUY", "2017-05-10", "10", "1000", price="100")
    _event(conn, acc, inst, "SELL", "2026-06-10", "10", "30000", price="3000")
    with _client(cfg, conn) as client:
        r = client.put(
            f"/api/instruments/{inst}/fmv-2018",
            json={"fmv": "150.1255"},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        assert r.json()["fmv"] == "150.1255"
        assert client.get(f"/api/instruments/{inst}/fmv-2018").json()["fmv"] == "150.1255"
        detail = client.get(f"/api/holdings/{inst}?pan_id={_pid(conn)}").json()
        assert detail["fmv_2018_01_31"] == "150.1255"
        # Saving the same value back (Edit then Save) keeps it exact.
        r = client.put(
            f"/api/instruments/{inst}/fmv-2018",
            json={"fmv": detail["fmv_2018_01_31"]},
            headers=ORIGIN,
        )
        assert r.status_code == 200
        assert r.json()["fmv"] == "150.1255"
        assert conn.execute(
            "SELECT fmv FROM nav_2018_01_31 WHERE instrument_id = ? AND source = 'user'",
            (inst,),
        ).fetchone()["fmv"] == "150.1255"
    conn.close()

def test_user_value_survives_price_sync_reimport_and_import_undo(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    with _client(cfg, conn) as client:
        added = client.post(
            "/api/manual-events",
            json={
                "pan": PAN,
                "account_institution": "TestBroker",
                "account_external_id": "ZERODHA-1234",
                "kind": "equity",
                "isin": MISSING,
                "ticker": "TESTCO",
                "name": "Test Co Ltd",
                "event_type": "BUY",
                "trade_date": "2017-05-10",
                "quantity": "10",
                "price": "100",
                "amount": "1000",
                "fees": "0",
            },
            headers=ORIGIN,
        )
        assert added.status_code == 200, added.text
        acc = int(
            conn.execute(
                "SELECT account_id FROM ledger_events WHERE id = ?", (added.json()["event_id"],)
            ).fetchone()[0]
        )
        inst = int(
            conn.execute("SELECT id FROM instruments WHERE isin = ?", (MISSING,)).fetchone()[0]
        )
        r = client.put(
            f"/api/instruments/{inst}/fmv-2018",
            json={"fmv": "150"},
            headers=ORIGIN,
        )
        assert r.status_code == 200

        # A price sync / 2018 seeding run must not replace the user's value.
        seed_2018_fmvs_offline(conn)
        with write_tx(conn):
            conn.execute(
                "INSERT INTO prices (instrument_id, as_of, source, price, currency) "
                "VALUES (?, '2026-12-09', 'nse_bhavcopy', '180', 'INR')",
                (inst,),
            )
        assert tuple(
            conn.execute(
                "SELECT fmv, source FROM nav_2018_01_31 WHERE instrument_id = ?", (inst,)
            ).fetchone()
        ) == ("150", "user")

        # A re-import of a tradebook row for the same ISIN keeps the entered value.
        raw = (
            CSV_HEADER
            + b"TESTCO,INE680T01A06,2025-04-10,NSE,EQ,buy,2,200.00,T-1\n"
        )
        probe = preview_import(conn, raw, "trades.csv")
        fmv_overrides = {k: acc for k in {u.account_key for u in probe.unconfirmed_accounts}}
        prev = preview_import(conn, raw, "trades.csv", account_overrides=fmv_overrides)
        res = commit_import(
            conn,
            cfg,
            prev,
            raw,
            pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
            account_overrides=fmv_overrides,
        )
        row = conn.execute(
            "SELECT fmv, source FROM nav_2018_01_31 WHERE instrument_id = ?", (inst,)
        ).fetchone()
        assert tuple(row) == ("150", "user")
        assert client.get(f"/api/instruments/{inst}/fmv-2018").json()["fmv"] == "150.00"

        # Undo the import: the value stays; importing the file again also leaves it alone.
        reverse_import(conn, res.import_file_id)
        row = conn.execute(
            "SELECT fmv, source FROM nav_2018_01_31 WHERE instrument_id = ?", (inst,)
        ).fetchone()
        assert tuple(row) == ("150", "user")
        probe2 = preview_import(conn, raw, "trades.csv")
        fmv_overrides2 = {k: acc for k in {u.account_key for u in probe2.unconfirmed_accounts}}
        prev2 = preview_import(conn, raw, "trades.csv", account_overrides=fmv_overrides2)
        commit_import(
            conn,
            cfg,
            prev2,
            raw,
            pan_confirmations={u.account_key: PAN for u in prev2.unconfirmed_accounts},
            account_overrides=fmv_overrides2,
        )
        row = conn.execute(
            "SELECT fmv, source FROM nav_2018_01_31 WHERE instrument_id = ?", (inst,)
        ).fetchone()
        assert tuple(row) == ("150", "user")
        assert client.get(f"/api/instruments/{inst}/fmv-2018").json()["fmv"] == "150.00"
    conn.close()

def test_user_can_override_an_official_value_then_remove_back_to_it(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    acc = _account(conn)
    inst = _instrument(conn, HDFC_BANK_OLD, ticker="HDFCBANK", name="HDFC Bank Ltd")
    _event(conn, acc, inst, "BUY", "2017-06-01", "1", "100", price="100")
    with _client(cfg, conn) as client:
        base = client.get(f"/api/instruments/{inst}/fmv-2018").json()
        assert base["fmv"] == "2011.90"
        assert base["source"] == "nse_bse_low"
        assert base["entered_by_user"] is False
        assert "not verified" in base["source_label"]

        r = client.put(
            f"/api/instruments/{inst}/fmv-2018",
            json={"fmv": "2200"},
            headers=ORIGIN,
        )
        assert r.status_code == 200
        assert r.json()["fmv"] == "2200.00"
        assert r.json()["source_label"] == "Entered by you"

        d = client.delete(f"/api/instruments/{inst}/fmv-2018", headers=ORIGIN)
        assert d.json()["fmv"] == "2011.90"
        assert d.json()["source"] == "nse_bse_low"
        assert d.json()["entered_by_user"] is False
    conn.close()
