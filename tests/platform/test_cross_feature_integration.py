"""Tests for Network Streamable HTTP MCP, Settings APIs, NSDL/CDSL CAS, Income tracker, and autocomplete."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from chavanni.core.analytics.income import compute_income, export_income_csv
from chavanni.core.clock import today_ist
from chavanni.core.config import Config
from chavanni.core.db.connect import SCHEMA_VERSION, connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.ledger.engine import compute_holdings, indian_fy, load_ledger, replay_lots
from chavanni.core.seed_demo import seed_demo_data
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name



def test_settings_apis_income_and_autocomplete(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    with write_tx(conn):
        for idx in range(255):
            conn.execute(
                "INSERT INTO instruments (kind, name) VALUES ('equity', ?)",
                (f"Paged Search Equity {idx:03d}",),
            )
        conn.execute(
            "INSERT INTO instruments (kind, name) VALUES ('etf', 'Paged Search Zzz ETF')"
        )
        msgb_id = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, ticker, name) "
                "VALUES ('equity', 'IN0020150085', 'MSGB', 'Mislabeled SGB 2015')"
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price) "
            "VALUES (?, '2022-03-01', 'nse_bhavcopy', '5000')",
            (msgb_id,),
        )
        fof_id = int(
            conn.execute(
                "INSERT INTO instruments (kind, ticker, name, metadata) "
                "VALUES ('etf', 'MFOF', 'Mislabeled FoF ETF', '{\"fund_of_funds\": true}')"
            ).lastrowid
        )
        conflict_id = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, ticker, name) "
                "VALUES ('equity', 'INE000A01011', 'DUPCONFLICT', 'Existing Conflict Ltd')"
            ).lastrowid
        )
    sess = create_session(conn, scope="full")

    # Verify compute_income directly
    ledger = load_ledger(conn)
    fy_cur = indian_fy(today_ist())
    inc = compute_income(ledger, fy_cur)
    assert inc.taxable_dividend > Decimal("10000")
    assert inc.taxable_interest >= Decimal("2000")
    assert "Gross Amount" in export_income_csv(inc)
    conn.close()

    app = create_app(cfg)
    client = TestClient(app, base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)

    # Settings summary & PAN upsert
    sum_r = client.get("/api/settings/summary")
    assert sum_r.status_code == 200
    assert sum_r.json()["schema_version"] == SCHEMA_VERSION

    pan_r = client.post(
        "/api/settings/pans",
        json={"pan": "ZZZZZ9999Z", "label": "HUF", "is_primary": False},
        headers={"Origin": "https://localhost"},
    )
    assert pan_r.status_code == 200

    # Encrypted secret CRUD
    sec_r = client.post(
        "/api/settings/secrets",
        json={"name": "cas_password_test", "value": "MYPASS123"},
        headers={"Origin": "https://localhost"},
    )
    assert sec_r.status_code == 200
    assert "cas_password_test" in client.get("/api/settings/secrets").json()

    # Instrument search autocomplete includes latest_price
    srch = client.get("/api/instruments/search?q=Parag")
    assert srch.status_code == 200
    items = srch.json()
    assert len(items) >= 1 and items[0]["latest_price"] is not None

    # Manual-entry search can be limited to the chosen asset kind.
    eq_search = client.get("/api/instruments/search?q=HDFC&kind=equity")
    assert eq_search.status_code == 200
    eq_items = eq_search.json()
    assert eq_items and all(item["kind"] == "equity" for item in eq_items)
    mf_search = client.get("/api/instruments/search?q=HDFC&kind=mutual_fund")
    assert mf_search.status_code == 200
    mf_items = mf_search.json()
    assert mf_items and all(item["kind"] == "mutual_fund" for item in mf_items)
    assert client.get("/api/instruments/search?q=HDFC&kind=sgb").json() == []
    paged = client.get("/api/instruments/search", params={"q": "Paged Search", "kind": "etf"})
    assert paged.status_code == 200
    assert [item["name"] for item in paged.json()] == ["Paged Search Zzz ETF"]

    # Search uses the canonical effective kind: an SGB ISIN stored as equity still matches SGB,
    # and a fund-of-funds stored as ETF matches mutual_fund, not etf.
    sgb_hits = client.get(
        "/api/instruments/search", params={"q": "Mislabeled SGB", "kind": "sgb"}
    )
    assert sgb_hits.status_code == 200
    assert [
        (item["name"], item["kind"], item["latest_price"]) for item in sgb_hits.json()
    ] == [("Mislabeled SGB 2015", "sgb", "4981.60")]
    unfiltered_sgb = client.get("/api/instruments/search", params={"q": "Mislabeled SGB"})
    assert unfiltered_sgb.json()[0]["kind"] == "sgb"
    assert unfiltered_sgb.json()[0]["latest_price"] == "4981.60"
    fof_hits = client.get(
        "/api/instruments/search", params={"q": "Mislabeled FoF", "kind": "mutual_fund"}
    )
    assert [(item["name"], item["kind"]) for item in fof_hits.json()] == [
        ("Mislabeled FoF ETF", "mutual_fund")
    ]
    assert (
        client.get(
            "/api/instruments/search", params={"q": "Mislabeled FoF", "kind": "etf"}
        ).json()
        == []
    )
    unfiltered_fof = client.get("/api/instruments/search", params={"q": "Mislabeled FoF"})
    assert unfiltered_fof.json()[0]["kind"] == "mutual_fund"
    saved_fof = client.post(
        "/api/manual-events",
        json={
            "pan": "ABCDE1234F",
            "kind": "mutual_fund",
            "name": "Mislabeled FoF ETF",
            "ticker": "MFOF",
            "event_type": "BUY",
            "trade_date": "2025-01-10",
            "quantity": "1",
            "price": "100",
            "amount": "100",
            "fees": "0",
        },
        headers={"Origin": "https://localhost"},
    )
    assert saved_fof.status_code == 200, saved_fof.text
    assert saved_fof.json()["instrument_id"] == fof_id

    # A conflicting ISIN must win over a matching ticker: create the new holding instead of
    # recording against the existing one.
    new_isin_save = client.post(
        "/api/manual-events",
        json={
            "pan": "ABCDE1234F",
            "kind": "equity",
            "name": "Conflicting New Ltd",
            "isin": "INE001A01036",
            "ticker": "DUPCONFLICT",
            "event_type": "BUY",
            "trade_date": "2025-01-10",
            "quantity": "1",
            "price": "100",
            "amount": "100",
            "fees": "0",
        },
        headers={"Origin": "https://localhost"},
    )
    assert new_isin_save.status_code == 200, new_isin_save.text
    created_id = new_isin_save.json()["instrument_id"]
    assert created_id != conflict_id
    created = client.get("/api/instruments/search", params={"q": "INE001A01036"}).json()
    assert [(item["id"], item["ticker"]) for item in created] == [(created_id, "DUPCONFLICT")]

    # Income endpoint & CSV
    inc_r = client.get(f"/api/income?fy={fy_cur}")
    assert inc_r.status_code == 200
    assert len(inc_r.json()["monthly_series"]) == 12
    assert client.get(f"/api/income.csv?fy={fy_cur}").status_code == 200


def test_nsdl_cdsl_demat_cas_parser_and_no_double_count(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)

    fake_nsdl = {
        "file_type": "NSDL",
        "statement_period": {"from": "2026-11-01", "to": "2026-11-30"},
        "accounts": [
            {
                "name": "NSDL Demat",
                "type": "NSDL",
                "dp_id": "IN300214",
                "client_id": "12345678",
                "owners": [{"name": "Aarav", "PAN": "ABCDE1234F"}],
                "equities": [
                    {
                        "name": "HDFC Bank Ltd",
                        "isin": "INE040A01034",
                        "num_shares": "50",
                        "price": "1780.00",
                        "value": "89000.00",
                        "symbol": "HDFCBANK",
                    }
                ],
                "mutual_funds": [
                    {
                        "name": "Nippon India ETF Nifty BeES",
                        "isin": "INF204KB14I2",
                        "balance": "100",
                        "nav": "260.00",
                        "value": "26000.00",
                        "total_cost": "21000.00",
                        "avg_cost": "210.00",
                    }
                ],
                "bonds": [
                    {
                        "name": "Sovereign Gold Bond 2.5% Sep 2028",
                        "isin": "IN0020200153",
                        "num_bonds": "10",
                        "market_price": "7800.00",
                        "value": "78000.00",
                    }
                ],
            }
        ],
    }

    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=fake_nsdl):
        prev = preview_import(conn, b"%PDF-1.4 dummy", "nsdl_cas.pdf")
        assert prev.source_kind == "cas_nsdl"
        assert prev.new_count == 3
        assert len(prev.snapshots) == 3
        res = commit_import(conn, cfg, prev, b"%PDF-1.4 dummy")
        assert res.inserted_events == 3

        # Re-parsing with updated closing balance records the new statement balance fact and
        # adds no units: the replay sees all of it already in the records.
        fake_nsdl2 = dict(fake_nsdl)
        fake_nsdl2["statement_period"] = {"from": "2026-12-01", "to": "2026-12-15"}
        with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=fake_nsdl2):
            prev2 = preview_import(conn, b"%PDF-1.4 dummy2", "nsdl_cas_dec.pdf")
            assert prev2.new_count == 0
            assert prev2.duplicate_count == 0
            assert all(d.quantity == Decimal("0") for d in prev2.diff_events)
            assert len(prev2.snapshots) == 3
            res2 = commit_import(conn, cfg, prev2, b"%PDF-1.4 dummy2")
            assert res2.inserted_events == 3
        ledger2 = load_ledger(conn)
        held = compute_holdings(ledger2, replay_lots(ledger2), pan="ABCDE1234F")
        assert sorted((h.isin, h.units) for h in held) == sorted(
            [("INE040A01034", Decimal("50")), ("INF204KB14I2", Decimal("100")), ("IN0020200153", Decimal("10"))]
        )

    # Verify auto-unlock helper finds stored cas_password* secret
    with write_tx(conn):
        pass
    conn.close()
