"""One fund classifier, the user's override and the "not verified" label (issue #21).

All PANs, names and prices are made up.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import count
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.feeds.amfi import sync_amfi_nav
from chavanni.core.ledger.engine import automatic_fund_class, load_ledger
from chavanni.core.ledger.isin_history import valid_isin_check_digit
from chavanni.core.tax.fund_class import SOURCE_GUESS
from chavanni.core.tax.gains import export_schedule_112a_csv, realized_gains
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "AAAPZ9999Q"
PAN_2 = "BBBBB2222B"
ORIGIN = {"Origin": "https://localhost"}
_n = count(1)

def _nav(heading: str, code: str, isin: str, name: str) -> str:
    return (
        "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;"
        "Net Asset Value;Date\n\n"
        f"{heading}\n\nTest Mutual Fund\n"
        f"{code};{isin};-;{name};Direct;Growth;10.0000;17-Dec-2026\n"
    )

BOND_NAME = "Test Corporate Bond Fund - Direct Growth"
BOND_ISIN = "INF000A00001"
BOND_DEBT_HEADING = "Open Ended Schemes(Debt Scheme - Corporate Bond Fund)"
BOND_EQUITY_HEADING = "Open Ended Schemes(Equity Scheme - Large Cap Fund)"

class Env:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
        self.cfg.ensure_dirs()
        migrate(self.cfg.db_path)
        self.conn = connect_rw(self.cfg.db_path)
        with write_tx(self.conn):
            self.conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test One', 1, '2025-01-01')",
                (PAN,),
            )
            self.conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test Two', 0, '2025-01-01')",
                (PAN_2,),
            )
            self.accounts = {
                pan: int(
                    self.conn.execute(
                        "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at)"
                        " VALUES ('mf_folio', 'TestBroker', ?, ?, '2025-01-01')",
                        (f"F-{pan}", pan),
                    ).lastrowid
                )
                for pan in (PAN, PAN_2)
            }
        sess = create_session(self.conn, scope="full")
        monkeypatch.setattr(clock, "now_utc", lambda: datetime(2026, 12, 18, 6, 0, tzinfo=UTC))
        self.client = TestClient(create_app(self.cfg), base_url="https://localhost", headers=ORIGIN)
        self.client.cookies.set(session_cookie_name(self.cfg), sess.session_id)

    def instrument(self, **cols: str | None) -> int:
        names = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        with write_tx(self.conn):
            return int(
                self.conn.execute(f"INSERT INTO instruments ({names}) VALUES ({marks})", tuple(cols.values())).lastrowid
            )

    def trade(self, pan: str, inst: int, etype: str, d: str, amount: str, qty: str = "100") -> None:
        with write_tx(self.conn):
            self.conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price,"
                " amount, fees, source_kind, dedup_key, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, '0', 'manual', ?, '2025-01-01')",
                (
                    etype,
                    self.accounts[pan],
                    inst,
                    d,
                    qty,
                    str(Decimal(amount) / Decimal(qty)),
                    amount,
                    f"k{next(_n)}",
                ),
            )

    def round_trip(self, pan: str, inst: int, buy: str, sell: str, cost: str = "100000", proceeds: str = "130000") -> None:
        self.trade(pan, inst, "BUY", buy, cost)
        self.trade(pan, inst, "SELL", sell, proceeds)

    def pan_id(self, pan: str = PAN) -> str:
        pans = self.client.get("/api/meta").json()["pans"]
        return next(p["pan_id"] for p in pans if p["pan"] == pan)

    def gains(self, fy: str = "2025-26", pan: str = PAN) -> dict:
        res = self.client.get(f"/api/gains?fy={fy}&pan_id={self.pan_id(pan)}")
        assert res.status_code == 200, res.text
        return res.json()

    def ledger(self):  # noqa: ANN201
        return load_ledger(self.conn, as_of=date(2026, 12, 18))

    def classification_rows(self) -> list[tuple]:
        return [tuple(r) for r in self.conn.execute("SELECT * FROM scheme_classification ORDER BY 1, 2, 3")]

@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(tmp_path, monkeypatch)

def _bond(env: Env) -> int:
    """A corporate bond fund as a CAS import leaves it: only a coarse type, no AMFI category yet."""
    return env.instrument(
        kind="mutual_fund", isin=BOND_ISIN, amfi_code="900001", name=BOND_NAME, category="DEBT"
    )

# --- The override: preview, save, survive a sync, go back ----------------------------------------

def test_override_preview_save_and_back_to_automatic(env: Env) -> None:
    inst = _bond(env)
    env.round_trip(PAN, inst, "2023-06-01", "2025-08-01")
    sync_amfi_nav(env.conn, raw_text=_nav(BOND_DEBT_HEADING, "900001", BOND_ISIN, BOND_NAME))
    url = f"/api/instruments/{inst}/classification"

    row = env.gains()["rows"][0]
    assert (row["scheme_basis"], row["scheme_basis_source"], row["section"]) == ("specified_mf", "amfi", "50AA")

    info = env.client.get(url).json()
    assert info["can_override"] is True and info["user_override"] is None
    assert info["effective_sources"] == {"before_fy2025_26": "amfi", "from_fy2025_26": "amfi"}
    assert info["effective"] == {"before_fy2025_26": "specified_mf", "from_fy2025_26": "specified_mf"}

    # A preview names the sale and the year, and saves nothing.
    rows_before = env.classification_rows()
    choice = {"before_fy2025_26": "equity_oriented", "from_fy2025_26": "equity_oriented"}
    pv = env.client.post(f"{url}/preview", json=choice).json()
    assert env.classification_rows() == rows_before
    assert pv["unchanged_sales"] == 0 and len(pv["sales"]) == 1
    sale = pv["sales"][0]
    assert (sale["before_class"], sale["after_class"]) == ("specified_mf", "equity_oriented")
    assert (sale["before_section"], sale["after_section"]) == ("50AA", "112A")
    assert sale["before_tax_rate_pct"] is None and sale["after_tax_rate_pct"] == "12.5"
    assert sale["gain"] == "30000.00" and sale["fy"] == "2025-26" and sale["pan_id"] == env.pan_id()
    year = pv["years"][0]
    assert year["slab_gain_before"] == "30000.00" and year["slab_gain_after"] == "0.00"
    assert year["estimated_tax_before"] == "0.00" and year["estimated_tax_after"] == "0.00"  # inside the 1.25 lakh
    assert env.gains()["rows"][0]["section"] == "50AA"  # nothing changed yet

    # Saving it changes the very next Tax page request (the cached ledger is rebuilt).
    saved = env.client.put(url, json=choice)
    assert saved.status_code == 200
    assert saved.json()["effective_sources"] == {"before_fy2025_26": "user", "from_fy2025_26": "user"}
    assert saved.json()["user_override"] == choice
    row = env.gains()["rows"][0]
    assert (row["scheme_basis"], row["scheme_basis_source"], row["section"]) == ("equity_oriented", "user", "112A")
    assert row["rule_note"] is None
    assert env.gains()["guessed_class_count"] == 0

    # And a way back.
    back = env.client.get(f"{url}")
    assert back.json()["automatic"] == {"before_fy2025_26": "specified_mf", "from_fy2025_26": "specified_mf"}
    pv_back = env.client.post(f"{url}/preview").json()
    assert [s["after_section"] for s in pv_back["sales"]] == ["50AA"]
    gone = env.client.delete(url)
    assert gone.status_code == 200 and gone.json()["user_override"] is None
    assert env.gains()["rows"][0]["section"] == "50AA"
    assert env.classification_rows() == []

def test_override_is_per_period_and_sale_date_picks_the_period(env: Env) -> None:
    inst = _bond(env)
    sync_amfi_nav(env.conn, raw_text=_nav(BOND_DEBT_HEADING, "900001", BOND_ISIN, BOND_NAME))
    env.trade(PAN, inst, "BUY", "2022-12-01", "200000", "200")
    env.trade(PAN, inst, "SELL", "2025-03-31", "65000", "50")  # last day of the old definition
    env.trade(PAN, inst, "SELL", "2025-04-01", "65000", "50")  # first day of the new one
    r = env.client.put(
        f"/api/instruments/{inst}/classification",
        json={"before_fy2025_26": "equity_oriented", "from_fy2025_26": "other"},
    )
    assert r.status_code == 200
    old = env.gains("2024-25")["rows"][0]
    new = env.gains("2025-26")["rows"][0]
    assert (old["scheme_basis"], old["section"]) == ("equity_oriented", "112A")
    assert (new["scheme_basis"], new["section"]) == ("other", "112")

def test_override_survives_an_amfi_sync_and_automatic_class_does_not(env: Env) -> None:
    inst = _bond(env)
    env.round_trip(PAN, inst, "2023-06-01", "2025-08-01")
    url = f"/api/instruments/{inst}/classification"
    # Before any category is known the class is a guess, and a sync corrects it.
    assert env.client.get(url).json()["automatic_sources"] == {
        "before_fy2025_26": SOURCE_GUESS, "from_fy2025_26": SOURCE_GUESS
    }
    sync_amfi_nav(env.conn, raw_text=_nav(BOND_DEBT_HEADING, "900001", BOND_ISIN, BOND_NAME))
    assert env.client.get(url).json()["automatic_sources"] == {
        "before_fy2025_26": "amfi", "from_fy2025_26": "amfi"
    }
    # The user disagrees. A later sync, even one that moves the fund to another category, leaves it alone.
    choice = {"before_fy2025_26": "other", "from_fy2025_26": "other"}
    assert env.client.put(url, json=choice).status_code == 200
    rows = env.classification_rows()
    sync_amfi_nav(env.conn, raw_text=_nav(BOND_EQUITY_HEADING, "900001", BOND_ISIN, BOND_NAME))
    assert env.classification_rows() == rows
    info = env.client.get(url).json()
    assert info["user_override"] == choice and info["effective_sources"] == {
        "before_fy2025_26": "user", "from_fy2025_26": "user"
    }
    assert info["automatic"]["from_fy2025_26"] == "equity_oriented"  # the automatic class did follow AMFI
    assert env.gains()["rows"][0]["scheme_basis"] == "other"
    env.client.delete(url)
    assert env.gains()["rows"][0]["scheme_basis"] == "equity_oriented"

def test_refused_requests_leave_the_database_unchanged(env: Env) -> None:
    inst = _bond(env)
    share = env.instrument(kind="equity", isin="INE000A01011", ticker="TESTCO", name="Test Company Ltd")
    sgb = env.instrument(kind="sgb", isin="IN0000000001", name="Test Gold Bond 2031")
    env.round_trip(PAN, inst, "2023-06-01", "2025-08-01")
    good = {"before_fy2025_26": "other", "from_fy2025_26": "other"}
    assert env.client.put(f"/api/instruments/{inst}/classification", json=good).status_code == 200
    rows = env.classification_rows()

    bad = {"before_fy2025_26": "equity_oriented", "from_fy2025_26": "tax_free"}
    assert env.client.put(f"/api/instruments/{inst}/classification", json=bad).status_code == 400
    assert env.client.post(f"/api/instruments/{inst}/classification/preview", json=bad).status_code == 400
    for other in (share, sgb):
        url = f"/api/instruments/{other}/classification"
        assert env.client.get(url).json()["can_override"] is False
        assert env.client.put(url, json=good).status_code == 400
        assert env.client.delete(url).status_code == 400
        assert env.client.post(f"{url}/preview", json=good).status_code == 400
    assert env.client.put("/api/instruments/99999/classification", json=good).status_code == 404
    assert env.client.delete("/api/instruments/99999/classification").status_code == 404
    assert env.client.get("/api/instruments/99999/classification").status_code == 404
    assert env.client.put(f"/api/instruments/{inst}/classification", json={"before_fy2025_26": "other"}).status_code == 422
    assert env.classification_rows() == rows

def test_override_needs_a_full_session(env: Env) -> None:
    inst = _bond(env)
    anon = TestClient(env.client.app, base_url="https://localhost", headers=ORIGIN)
    body = {"before_fy2025_26": "other", "from_fy2025_26": "other"}
    for res in (
        anon.get(f"/api/instruments/{inst}/classification"),
        anon.put(f"/api/instruments/{inst}/classification", json=body),
        anon.delete(f"/api/instruments/{inst}/classification"),
        anon.post(f"/api/instruments/{inst}/classification/preview", json=body),
    ):
        assert res.status_code in (401, 403)
    assert env.classification_rows() == []

def test_preview_covers_every_pan_and_year_of_the_fund(env: Env) -> None:
    inst = _bond(env)
    sync_amfi_nav(env.conn, raw_text=_nav(BOND_DEBT_HEADING, "900001", BOND_ISIN, BOND_NAME))
    env.round_trip(PAN, inst, "2023-06-01", "2024-09-01")  # FY 2024-25, before the new definition
    env.round_trip(PAN, inst, "2023-06-01", "2025-08-01")  # FY 2025-26
    env.round_trip(PAN_2, inst, "2023-06-01", "2025-09-01")
    pv = env.client.post(
        f"/api/instruments/{inst}/classification/preview",
        json={"before_fy2025_26": "specified_mf", "from_fy2025_26": "other"},
    ).json()
    # Only the two sales from 1 Apr 2025 change; the FY 2024-25 sale keeps its class.
    assert sorted((s["pan_id"], s["fy"]) for s in pv["sales"]) == sorted(
        [(env.pan_id(PAN), "2025-26"), (env.pan_id(PAN_2), "2025-26")]
    )
    assert pv["unchanged_sales"] == 1
    assert {(y["pan_id"], y["fy"]) for y in pv["years"]} == {(env.pan_id(PAN), "2025-26"), (env.pan_id(PAN_2), "2025-26")}
    for s in pv["sales"]:
        assert (s["before_section"], s["after_section"]) == ("50AA", "112")

# --- One classifier whatever route a fund came in by ---------------------------------------------

FUNDS = [
    # (name, AMFI heading, isin, expected before, expected from)
    ("Test Flexi Cap Fund - Direct Growth", "Open Ended Schemes(Equity Scheme - Flexi Cap Fund)", "INF000B00001", "equity_oriented", "equity_oriented"),
    ("Test Liquid Fund - Direct Growth", "Open Ended Schemes(Debt Scheme - Liquid Fund)", "INF000B00002", "specified_mf", "specified_mf"),
    ("Test Gold Fund of Fund - Direct Growth", "Open Ended Schemes(Other Scheme - FoF Domestic)", "INF000B00003", "specified_mf", "other"),
]

def _nav_many(heading: str, rows: list[tuple[str, str, str]]) -> str:
    head = _nav(heading, *rows[0])
    return head + "".join(
        f"{code};{isin};-;{name};Direct;Growth;10.0000;17-Dec-2026\n" for code, isin, name in rows[1:]
    )

def _manual_buy(env: Env, name: str, isin: str | None) -> None:
    body = {
        "pan": PAN, "kind": "mutual_fund", "name": name, "event_type": "BUY",
        "trade_date": "2024-01-02", "quantity": "10", "price": "10", "amount": "100",
    }
    if isin:
        body["isin"] = isin
    res = env.client.post("/api/manual-events", json=body)
    assert res.status_code == 200, res.text

def _class_of_isin(env: Env, isin: str) -> tuple[str, str, str, str]:
    ids = [int(r[0]) for r in env.conn.execute("SELECT id FROM instruments")]
    ledger = load_ledger(env.conn, as_of=date(2026, 12, 18), instrument_ids=ids)
    inst = next(i for i in ledger.instruments.values() if i.isin == isin)
    found = automatic_fund_class(ledger, inst.id)
    return found.before, found.from_fy2025, found.before_source, found.from_fy2025_source

@pytest.mark.parametrize("amfi_first", [True, False])
def test_same_fund_same_class_from_cas_amfi_feed_and_manual_entry(env: Env, amfi_first: bool) -> None:
    """Three ways in for the same kind of fund; once the AMFI list has been read all three agree."""
    for i, (name, heading, isin, before, after) in enumerate(FUNDS):
        manual_base = f"INF998{i:05d}"
        manual_isin = next(
            manual_base + d for d in "0123456789"
            if valid_isin_check_digit(manual_base + d)
        )
        isins = {"feed": isin, "cas": f"INF999{i:06d}", "manual": manual_isin}
        feed = _nav_many(
            heading, [(str(900100 + 10 * i + k), v, name) for k, v in enumerate(isins.values())]
        )
        if amfi_first:
            sync_amfi_nav(env.conn, raw_text=feed)
        # A CAS import knows the ISIN, the name and a coarse type, not the AMFI category.
        if not amfi_first:
            env.instrument(kind="mutual_fund", isin=isins["cas"], name=name, category="EQUITY")
        _manual_buy(env, name, isins["manual"])
        if not amfi_first:
            # Before the fund list is read: no category, so the same guess for both, with most tax.
            for route in ("cas", "manual"):
                assert _class_of_isin(env, isins[route]) == (
                    "specified_mf", "specified_mf", SOURCE_GUESS, SOURCE_GUESS
                ), route
            sync_amfi_nav(env.conn, raw_text=feed)
        for route, isin_of_route in isins.items():
            assert _class_of_isin(env, isin_of_route) == (before, after, "amfi", "amfi"), (name, route)
    # A manual entry that gives no ISIN stays a guess (it has no category to be settled by).
    _manual_buy(env, "Test Flexi Cap Fund - Direct Growth no isin", None)
    ids = [int(r[0]) for r in env.conn.execute("SELECT id FROM instruments")]
    ledger = load_ledger(env.conn, as_of=date(2026, 12, 18), instrument_ids=ids)
    inst = next(i for i in ledger.instruments.values() if i.name.endswith("no isin"))
    found = automatic_fund_class(ledger, inst.id)
    assert (found.before_source, found.from_fy2025_source) == (SOURCE_GUESS, SOURCE_GUESS)

def test_sync_corrects_the_automatic_category_of_a_cas_fund(env: Env) -> None:
    inst = _bond(env)
    assert env.conn.execute("SELECT category FROM instruments WHERE id = ?", (inst,)).fetchone()[0] == "DEBT"
    sync_amfi_nav(env.conn, raw_text=_nav(BOND_EQUITY_HEADING, "900001", BOND_ISIN, BOND_NAME))
    row = env.conn.execute("SELECT category, sub_category FROM instruments WHERE id = ?", (inst,)).fetchone()
    assert tuple(row) == ("Equity Scheme", "Large Cap Fund")
    assert env.conn.execute("SELECT count(*) FROM scheme_classification").fetchone()[0] == 0

# --- Debt ETFs from 1 Apr 2023 --------------------------------------------------------------------

@pytest.mark.parametrize(
    ("name", "ticker"),
    [
        ("Test Gilt 10 Year Constant Maturity ETF", "GILT10"),
        ("Test SDL ETF 2028", "SDLETF"),
        ("Test Liquid ETF", "LIQUIDTEST"),
        ("Test Bharat Bond ETF - April 2030", "BBETF2030"),
    ],
)
def test_debt_etf_bought_after_april_2023_is_specified_and_slab_rate_in_every_year(
    env: Env, name: str, ticker: str
) -> None:
    inst = env.instrument(kind="etf", ticker=ticker, exchange="NSE", name=name)
    env.trade(PAN, inst, "BUY", "2023-04-03", "1000000", "1000")
    for sell in ("2024-06-03", "2025-03-31", "2025-04-01", "2026-06-01"):
        env.trade(PAN, inst, "SELL", sell, "300000", "100")
    rows = [
        r
        for fy in ("2024-25", "2025-26", "2026-27")
        for r in realized_gains(env.ledger(), fy, PAN).rows
        if r.instrument_id == inst
    ]
    assert len(rows) == 4
    for r in rows:
        assert r.scheme_basis == "specified_mf", r.sell_date
        assert (r.term, r.section, r.tax_rate_pct) == ("STCG", "50AA", None), r.sell_date

# --- A guess is shown as not verified, everywhere its tax is shown --------------------------------

def _guessed_setup(env: Env) -> tuple[int, int]:
    """One fund the name settles only as a guess, one a verified equity fund."""
    guess = env.instrument(kind="mutual_fund", isin="INF000C00001", name="Test Balanced Advantage Fund - Direct Growth")
    verified = env.instrument(
        kind="mutual_fund", isin="INF000C00002", name="Test Flexi Cap Fund - Direct Growth",
        category="Equity Scheme", sub_category="Flexi Cap Fund",
    )
    for inst in (guess, verified):
        env.round_trip(PAN, inst, "2023-06-01", "2025-08-01")
    env.round_trip(PAN_2, guess, "2023-06-01", "2025-09-01")
    env.trade(PAN, guess, "BUY", "2025-10-01", "50000", "50")  # still held
    return guess, verified
def test_user_choice_replaces_the_guess_label(env: Env) -> None:
    guess, _verified = _guessed_setup(env)
    r = env.client.put(
        f"/api/instruments/{guess}/classification",
        json={"before_fy2025_26": "other", "from_fy2025_26": "other"},
    )
    assert r.status_code == 200
    g = env.gains()
    assert g["guessed_class_count"] == 0
    row = next(x for x in g["rows"] if x["instrument_id"] == guess)
    assert (row["scheme_basis_source"], row["scheme_basis"], row["section"]) == ("user", "other", "112")
    assert row["rule_note"] is None

def test_asset_allocation_never_calls_a_guessed_fund_debt(env: Env) -> None:
    guess = env.instrument(kind="mutual_fund", isin="INF000C00001", name="Test Balanced Advantage Fund - Direct Growth")
    env.trade(PAN, guess, "BUY", "2025-01-02", "100000")
    res = env.client.get(f"/api/overview?pan_id={env.pan_id()}")
    assert res.status_code == 200, res.text
    labels = {r["label"] for r in res.json()["allocation_rows"]}
    assert labels and "Debt & Liquid MFs" not in labels

def test_demo_data_funds_all_have_a_real_amfi_category(env: Env, tmp_path: Path) -> None:
    from chavanni.core.seed_demo import seed_demo_data

    seed_demo_data(env.conn)
    ledger = env.ledger()
    classes = {
        i.name: automatic_fund_class(ledger, i.id)
        for i in ledger.instruments.values()
        if i.effective_kind in ("mutual_fund", "etf")
        and i.name not in (BOND_NAME,)
    }
    assert classes, "the demo has funds"
    assert {c.before_source for c in classes.values()} == {"amfi"}, {
        n: c.before_source for n, c in classes.items()
    }
    assert {c.from_fy2025_source for c in classes.values()} == {"amfi"}, {
        n: c.from_fy2025_source for n, c in classes.items()
    }
    assert (classes["Nippon India ETF Gold BeES"].before, classes["Nippon India ETF Gold BeES"].from_fy2025) == (
        "specified_mf",
        "other",
    )
    assert classes["HDFC Liquid Fund - Direct Growth"].before == "specified_mf"
    assert classes["UTI Nifty 50 Index Fund - Direct Growth"].from_fy2025 == "equity_oriented"

# --- Review A fixes: guessed-class losses and per-period sources (issue #21) --------------------

def _guessed_fund(env: Env, isin: str = "INF000C00010") -> int:
    return env.instrument(
        kind="mutual_fund",
        isin=isin,
        name="Test Balanced Advantage Fund - Direct Growth",
        category="Hybrid Scheme",
        sub_category="Dynamic Asset Allocation or Balanced Advantage",
    )

def _price(env: Env, inst: int, day: str, price: str) -> None:
    with write_tx(env.conn):
        env.conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price) VALUES (?, ?, 'manual', ?)",
            (inst, day, price),
        )

def test_guessed_loss_held_over_a_year_is_long_term_and_cannot_offset_stcg(env: Env) -> None:
    """Review A finding 2: a guessed class sold at a loss must not lower the tax because of the guess."""
    stock = env.instrument(kind="equity", isin="INE000A01021", name="Test Gains Ltd")
    env.trade(PAN, stock, "BUY", "2026-05-01", "100000")
    env.trade(PAN, stock, "SELL", "2026-08-15", "200000")  # +1,00,000 111A STCG at 20% = 20,000
    guess = _guessed_fund(env)
    env.trade(PAN, guess, "BUY", "2023-05-01", "200000")
    env.trade(PAN, guess, "SELL", "2026-08-15", "100000")  # -1,00,000 after 39 months
    g = env.gains("2026-27")
    row = next(r for r in g["rows"] if r["instrument_id"] == guess)
    assert (row["gain"], row["term"], row["section"], row["tax_rate_pct"]) == (
        "-100000.00",
        "LTCG",
        "112",
        "12.5",
    )
    assert row["scheme_basis_source"] == "guess"
    note = (row["rule_note"] or "").lower()
    assert "guess" in note and "long-term" in note and "112" in note
    # It cannot be set off against the 111A STCG, so the 111A tax stays 20,000.
    assert g["stcg_111a_gain"] == "100000.00"
    assert g["estimated_stcg_111a_tax"] == "20000.00"
    assert g["ltcg_112_gain"] == "-100000.00"
    assert g["guessed_class_count"] == 1
    assert g["estimate_note"] and g["estimate_note"].startswith("Not verified")
    assert "guess" in g["estimate_note"].lower()

def test_guessed_loss_held_twelve_months_or_less_stays_short_term(env: Env) -> None:
    guess = _guessed_fund(env)
    env.trade(PAN, guess, "BUY", "2025-04-01", "100000")
    env.trade(PAN, guess, "SELL", "2025-09-01", "90000")
    row = env.gains("2025-26")["rows"][0]
    assert (row["term"], row["section"]) == ("STCG", "50AA")
    assert row["gain"] == "-10000.00"
    note = (row["rule_note"] or "").lower()
    assert "guess" in note and "12 months" in note and "short-term" in note

def test_guessed_break_even_held_over_a_year_is_counted_long_term_and_says_so(env: Env) -> None:
    guess = _guessed_fund(env)
    env.trade(PAN, guess, "BUY", "2023-06-01", "100000")
    env.trade(PAN, guess, "SELL", "2025-08-01", "100000")
    row = env.gains("2025-26")["rows"][0]
    assert (row["gain"], row["term"], row["section"]) == ("0.00", "LTCG", "112")
    note = (row["rule_note"] or "").lower()
    assert "guess" in note and "break-even" in note and "long-term" in note

def test_guessed_gain_keeps_the_provisional_class(env: Env) -> None:
    guess = _guessed_fund(env)
    env.trade(PAN, guess, "BUY", "2023-06-01", "100000")
    env.trade(PAN, guess, "SELL", "2025-08-01", "130000")
    row = env.gains("2025-26")["rows"][0]
    assert (row["term"], row["section"], row["gain"]) == ("STCG", "50AA", "30000.00")
    assert row["scheme_basis_source"] == "guess"
    assert "guess" in (row["rule_note"] or "").lower()

@pytest.mark.parametrize(
    ("price", "term", "section", "note_bits"),
    [
        pytest.param("600", "LTCG", "112", ("guess", "long-term", "112"), id="at-a-loss"),
        pytest.param("1500", "STCG", "50AA", ("guess",), id="at-a-gain"),
    ],
)
def test_single_etf_fof_sale_from_april_2025_is_settled_and_not_guessed(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clock, "now_utc", lambda: datetime(2026, 3, 20, 6, 0, tzinfo=UTC))
    fof = env.instrument(
        kind="mutual_fund",
        isin="INF000C00020",
        name="Test Nifty 50 ETF Fund of Fund - Direct Growth",
        category="Other Scheme",
        sub_category="FoF Domestic",
    )
    env.trade(PAN, fof, "BUY", "2023-06-01", "100000")
    env.trade(PAN, fof, "SELL", "2025-08-01", "130000")
    env.trade(PAN, fof, "BUY", "2024-01-01", "100000")
    _price(env, fof, "2026-03-20", "1500")
    g = env.gains("2025-26")
    row = next(r for r in g["rows"] if r["instrument_id"] == fof)
    assert (row["scheme_basis"], row["scheme_basis_source"], row["section"]) == (
        "equity_oriented",
        "amfi",
        "112A",
    )
    assert row["rule_note"] is None and row["term"] == "LTCG"
    assert g["guessed_class_count"] == 0
    assert g["estimate_note"] is None
    csv_text = export_schedule_112a_csv(realized_gains(env.ledger(), "2025-26", PAN))
    mine = next(line for line in csv_text.splitlines() if "Test Nifty 50 ETF Fund of Fund" in line)
    assert mine.endswith(",Complete")
    harvest = env.client.get(f"/api/gains/harvest?fy=2025-26&pan_id={env.pan_id()}").json()
    assert any(c["instrument_id"] == fof for c in harvest["gain_suggestions"])

# --- Review B fixes -----------------------------------------------------------------------------

def test_preview_is_scoped_to_one_pan_and_counts_other_family_sales(env: Env) -> None:
    inst = _bond(env)
    sync_amfi_nav(env.conn, raw_text=_nav(BOND_DEBT_HEADING, "900001", BOND_ISIN, BOND_NAME))
    env.round_trip(PAN, inst, "2023-06-01", "2025-08-01")
    env.round_trip(PAN_2, inst, "2023-06-01", "2025-09-01")
    choice = {"before_fy2025_26": "specified_mf", "from_fy2025_26": "other"}
    pv = env.client.post(
        f"/api/instruments/{inst}/classification/preview?pan_id={env.pan_id(PAN)}", json=choice
    ).json()
    assert [s["pan_id"] for s in pv["sales"]] == [env.pan_id(PAN)]
    assert [y["pan_id"] for y in pv["years"]] == [env.pan_id(PAN)]
    assert pv["other_changed_sales"] == 1
    # No other PAN's id, sale or figures appear anywhere in the response.
    assert env.pan_id(PAN_2) not in str(pv)
    bad = env.client.post(f"/api/instruments/{inst}/classification/preview?pan_id=p000000000000", json=choice)
    assert bad.status_code == 404
    # Without pan_id the family view still shows both PANs and no "other" count.
    family = env.client.post(f"/api/instruments/{inst}/classification/preview", json=choice).json()
    assert len(family["sales"]) == 2 and family["other_changed_sales"] == 0

def test_saving_override_deletes_stale_non_user_rows(env: Env) -> None:
    inst = _bond(env)
    with write_tx(env.conn):
        env.conn.execute(
            "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source) "
            "VALUES (?, '1990-01-01', 'specified_mf', 'amfi_nav')",
            (inst,),
        )
        env.conn.execute(
            "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source) "
            "VALUES (?, '2025-04-01', 'specified_mf', 'seed')",
            (inst,),
        )
    res = env.client.put(
        f"/api/instruments/{inst}/classification",
        json={"before_fy2025_26": "other", "from_fy2025_26": "other"},
    )
    assert res.status_code == 200, res.text
    rows = env.classification_rows()
    assert [(r[1], r[3], r[4]) for r in rows] == [
        ("1990-01-01", "other", "user"),
        ("2025-04-01", "other", "user"),
    ]

def test_preview_shows_gain_before_and_after_grandfathering(env: Env) -> None:
    inst = _bond(env)
    sync_amfi_nav(env.conn, raw_text=_nav(BOND_DEBT_HEADING, "900001", BOND_ISIN, BOND_NAME))
    with write_tx(env.conn):
        env.conn.execute(
            "INSERT INTO nav_2018_01_31 (instrument_id, fmv, source) VALUES (?, '150', 'test')",
            (inst,),
        )
    env.trade(PAN, inst, "BUY", "2016-05-01", "100000", "1000")
    env.trade(PAN, inst, "SELL", "2024-09-01", "200000", "1000")
    choice = {"before_fy2025_26": "equity_oriented", "from_fy2025_26": "equity_oriented"}
    pv = env.client.post(f"/api/instruments/{inst}/classification/preview", json=choice).json()
    (sale,) = pv["sales"]
    # Specified before: gain 1,00,000 with no 112A value. Equity-oriented after: FMV 1,50,000,
    # gain 50,000.
    assert (sale["gain"], sale["after_gain"]) == ("100000.00", "50000.00")
    assert (sale["before_section"], sale["after_section"]) == ("112", "112A")
    assert env.client.put(f"/api/instruments/{inst}/classification", json=choice).status_code == 200
    row = env.gains("2024-25")["rows"][0]
    assert row["gain"] == sale["after_gain"] == "50000.00"
    assert row["grandfathered"] is True

def test_a_fully_sold_fund_can_be_opened_and_overridden(env: Env) -> None:
    guess = _guessed_fund(env, "INF000C00030")
    env.round_trip(PAN, guess, "2023-06-01", "2025-08-01")
    assert guess not in [h["instrument_id"] for h in env.client.get("/api/holdings").json()]
    detail = env.client.get(f"/api/holdings/{guess}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["holding"]["instrument_id"] == guess
    assert body["holding"]["units"] == "0.0000"
    assert body["events"] and body["lots"] == []
    res = env.client.put(
        f"/api/instruments/{guess}/classification",
        json={"before_fy2025_26": "other", "from_fy2025_26": "other"},
    )
    assert res.status_code == 200
    row = env.gains()["rows"][0]
    assert (row["scheme_basis"], row["scheme_basis_source"], row["section"]) == ("other", "user", "112")

def test_preview_does_not_report_a_class_only_change_as_a_tax_change(env: Env) -> None:
    guess = _guessed_fund(env, "INF000C00031")
    env.trade(PAN, guess, "BUY", "2022-01-01", "100000")
    env.trade(PAN, guess, "SELL", "2025-08-01", "130000")  # pre-Apr-2023 lot: 112 under either class
    pv = env.client.post(
        f"/api/instruments/{guess}/classification/preview",
        json={"before_fy2025_26": "other", "from_fy2025_26": "other"},
    ).json()
    assert pv["sales"] == [] and pv["unchanged_sales"] == 1 and pv["years"] == []
