"""Issue #84: leave an instrument out of returns when its sale has no price or no purchase.

Three kinds of disposal make an instrument's return a guess:

- a CDSL "Market Sale" debit with no price (`sale_price_unknown`),
- a zero-amount transfer out that is not a fund merger (`disposal_value_unknown`),
- a sale larger than the purchases on record (`unmatched_disposal`).

XIRR and TWR then leave that instrument out completely: its current value, its cashflows and its
value history, in every period, for every scope. The way to check it is by hand: a portfolio with
the instrument left out must give the same returns as the same portfolio where the instrument was
never entered. Entering the sale price or amount brings the return back. All PANs, ISINs and
statements here are made up.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.pans import pan_ids
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN1 = "QQQQQ1111Q"  # allow-listed made-up sample PANs
PAN2 = "AAAAA1111A"
TODAY = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
TODAY_ISO = "2026-12-10"
ORIGIN = {"Origin": "https://localhost"}

TCS = "INE467B01029"  # the clean stock
INFY = "INE009A01021"  # the stock that gets a sale with no purchase, or a transfer out
FUND = "INF999Z01AB9"  # a clean mutual fund held by the second PAN
REL = "INE002A01018"  # bought at a broker, sold on the market (CDSL)

ZERODHA_HEADER = (
    "symbol,isin,trade_date,exchange,segment,series,trade_type,auction,quantity,price,trade_id,"
    "order_id,order_execution_time\\n"
)

PERIODS = ("ALL", "1Y", "6M", "1M")
BUCKETS = ("all", "stocks", "mutual_funds")

@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "now_utc", lambda: TODAY)

class Env:
    def __init__(self, cfg: Config, conn: sqlite3.Connection, client: TestClient) -> None:
        self.cfg, self.conn, self.client = cfg, conn, client

    def pid(self, pan: str) -> str:
        return pan_ids(self.conn)[pan]

    def manual(self, **overrides: object) -> dict[str, Any]:
        body: dict[str, object] = {
            "pan": PAN1,
            "account_institution": "Manual",
            "account_external_id": "MANUAL-1",
            "kind": "equity",
            "isin": INFY,
            "ticker": "INFY",
            "name": "Infosys Ltd",
            "event_type": "BUY",
            "trade_date": "2025-01-10",
            "quantity": "10",
            "price": "100",
            "amount": "1000.00",
            "fees": "0",
        }
        body.update(overrides)
        r = self.client.post("/api/manual-events", json=body, headers=ORIGIN)
        assert r.status_code == 200, r.text
        return r.json()

    def price(self, isin: str, px: str, on: str = "2026-12-09") -> None:
        row = self.conn.execute("SELECT id FROM instruments WHERE isin = ?", (isin,)).fetchone()
        with write_tx(self.conn):
            self.conn.execute(
                "INSERT INTO prices (instrument_id, as_of, source, price) VALUES (?, ?, 'nse_bhavcopy', ?)",
                (int(row["id"]), on, px),
            )

    def inst_id(self, isin: str) -> int:
        return int(self.conn.execute("SELECT id FROM instruments WHERE isin = ?", (isin,)).fetchone()["id"])

    def overview(self, pan: str | None = None, bucket: str = "all", period: str = "ALL") -> dict[str, Any]:
        q = f"bucket={bucket}&period={period}" + (f"&pan_id={self.pid(pan)}" if pan else "")
        r = self.client.get(f"/api/overview?{q}")
        assert r.status_code == 200, r.text
        return r.json()

    def holdings(self, pan: str | None = None, bucket: str = "all") -> list[dict[str, Any]]:
        q = f"bucket={bucket}" + (f"&pan_id={self.pid(pan)}" if pan else "")
        r = self.client.get(f"/api/holdings?{q}")
        assert r.status_code == 200, r.text
        return r.json()
@contextmanager
def open_env(root: Path) -> Iterator[Env]:
    cfg = Config.load(data_dir=root / "data", config_dir=root / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    try:
        with client:
            yield Env(cfg, conn, client)
    finally:
        conn.close()

def _clean_portfolio(env: Env) -> None:
    """TCS 10 @ 100 for PAN1 (now 120) and a fund of 100 units @ 50 for PAN2 (now 60)."""
    env.manual(isin=TCS, ticker="TCS", name="Tata Consultancy", quantity="10", price="100", amount="1000")
    env.price(TCS, "120")
    env.manual(
        pan=PAN2,
        account_external_id="MANUAL-2",
        kind="mutual_fund",
        isin=FUND,
        ticker="FUND",
        name="Example Fund",
        trade_date="2025-03-10",
        quantity="100",
        price="50",
        amount="5000",
    )
    env.price(FUND, "60")

def _sale_without_purchase(env: Env, *, sold_out: bool) -> None:
    """The issue's example: BUY 6 @ 100, SELL 10 @ 150, then (unless sold out) BUY 2 @ 160, now 170."""
    # The first buy is older than every other event, so the TWR start date must not move either.
    env.manual(quantity="6", price="100", amount="600", trade_date="2024-11-05")
    env.manual(
        event_type="SELL",
        trade_date="2025-06-10",
        quantity="10",
        price="150",
        amount="1500",
        confirm_shortfall=True,
    )
    if not sold_out:
        env.manual(trade_date="2026-01-10", quantity="2", price="160", amount="320")
        env.price(INFY, "170")

def _returns(ov: dict[str, Any]) -> dict[str, Any]:
    """Every return a user is shown on the Overview, including the chart's TWR line."""
    return {
        "xirr": (ov["xirr_pct"], ov["xirr_annualised"], ov["xirr_multi_root_warning"]),
        "twr": (ov["twr_pct"], ov["twr_annualised"], ov["benchmark_twr_pct"]),
        "twr_line": [(p["as_of"], p["twr_pct"], p["benchmark_pct"]) for p in ov["twr_series"]],
    }

def _xirr_oracle(flows: list[tuple[date, Decimal]]) -> float:
    """XIRR in percent by bisection on the textbook formula; independent of the app's solver."""
    t0 = flows[0][0]

    def npv(rate: float) -> float:
        return sum(float(a) / (1.0 + rate) ** ((d - t0).days / 365.0) for d, a in flows)

    lo, hi = -0.95, 50.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) <= 0:
            hi = mid
        else:
            lo = mid
    return round((lo + hi) / 2 * 100, 1)

def test_tcs_alone_is_ten_percent_by_hand() -> None:
    """Hand check of the clean portfolio: 1000 on 2025-01-10 becomes 1200 on 2026-12-10 (699 days)."""
    expected = (1.2 ** (365 / 699) - 1) * 100
    assert round(expected, 1) == 10.0
    assert _xirr_oracle([(date(2025, 1, 10), Decimal("-1000")), (date(2026, 12, 10), Decimal("1200"))]) == 10.0

@pytest.mark.parametrize("sold_out", [False, True], ids=["still-held", "sold-out"])
def test_unmatched_sale_instrument_is_left_out_of_every_return(tmp_path: Path, sold_out: bool) -> None:
    """With the instrument left out, every return equals the portfolio where it was never entered."""
    with open_env(tmp_path / "without") as base, open_env(tmp_path / "with") as env:
        for e in (base, env):
            _clean_portfolio(e)
        _sale_without_purchase(env, sold_out=sold_out)

        for pan in (None, PAN1, PAN2):
            for bucket in BUCKETS:
                for period in PERIODS:
                    want, got = base.overview(pan, bucket, period), env.overview(pan, bucket, period)
                    assert _returns(got) == _returns(want), (pan, bucket, period)

        # By hand: TCS alone is 10.0 % p.a. (above) for XIRR and for TWR over the whole history.
        ov = env.overview(PAN1)
        assert (ov["xirr_pct"], ov["twr_pct"]) == ("10.0", "10.0")

        # Counted and explained, only where the instrument is in scope.
        assert ov["xirr_excluded_count"] == 1 and ov["twr_excluded_count"] == 1
        assert ov["returns_left_out"] == [
            {
                "code": "unmatched_disposal",
                "label": "a sale has no matching earlier purchase",
                "count": 1,
                "twr": True,
            }
        ]
        assert env.overview(PAN1, "stocks")["xirr_excluded_count"] == 1
        for pan, bucket in ((PAN2, "all"), (PAN1, "mutual_funds"), (None, "mutual_funds")):
            other = env.overview(pan, bucket)
            assert other["xirr_excluded_count"] == 0 and other["twr_excluded_count"] == 0
            assert other["returns_left_out"] == []
        assert env.overview()["xirr_excluded_count"] == 1

        # Net worth still counts what is held; only the returns leave it out.
        extra = Decimal("0") if sold_out else Decimal("340.00")
        assert Decimal(ov["net_worth"]) == Decimal(base.overview(PAN1)["net_worth"]) + extra
        assert ov["holdings_count"] == base.overview(PAN1)["holdings_count"] + (0 if sold_out else 1)
def _import(env: Env, raw: bytes, name: str, *, answer: str | None = None) -> None:
    prev = preview_import(env.conn, raw, name)
    resolutions = {d.row_index: answer for d in prev.diff_events if d.status == "question"} if answer else {}
    commit_import(
        env.conn,
        env.cfg,
        prev,
        raw,
        pan_confirmations={u.account_key: PAN1 for u in prev.unconfirmed_accounts},
        conflict_resolutions=resolutions,
    )

def _market_sale_without_price(env: Env) -> int:
    """Broker buy of 10 REL @ 1000 (2025-01-10); a CDSL "Market Sale" of 4 on 2026-03-24 has no price."""
    tradebook = (
        ZERODHA_HEADER
        + f"RELIANCE,{REL},2025-01-10,NSE,EQ,EQ,buy,false,10,1000.00,T1,9T1,2025-01-10T10:00:00\n"
    ).encode()
    _import(env, tradebook, "tb.csv")
    cdsl = (
        f'"BO ID","1208160012345678"\n"PAN","{PAN1}"\n"Period","01-01-2025 to 31-03-2026"\n\n'
        '"Txn Date","Settlement ID","ISIN","Security Description","Debit/Credit","Quantity",'
        '"Current Balance","Counter Party BO ID","Description"\n'
        f'"13-01-2025","2025001","{REL}","RELIANCE","CR","10.000","0","1208160000000000","Market Purchase"\n'
        f'"24-03-2026","2026002","{REL}","RELIANCE","DR","4.000","0","1208160000000000","Market Sale"\n'
        "\n"
        '"ISIN","Security Description","Free Quantity","Locked Quantity","Pledged Quantity",'
        '"Earmarked Quantity","Total Holding Quantity","Market Value (INR)"\n'
        f'"{REL}","RELIANCE","6.000","0","0","0","6.000","1000.00"\n'
    ).encode()
    _import(env, cdsl, "cdsl.csv", answer="add")
    env.price(REL, "1200")
    row = env.conn.execute(
        """
        SELECT le.id FROM ledger_events le
        WHERE le.event_type = 'TRANSFER_OUT'
          AND NOT EXISTS (SELECT 1 FROM ledger_events r WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id)
        """
    ).fetchone()
    return int(row["id"])

def test_market_sale_without_price_is_left_out_until_the_price_is_entered(tmp_path: Path) -> None:
    with open_env(tmp_path / "without") as base, open_env(tmp_path / "with") as env:
        for e in (base, env):
            _clean_portfolio(e)
        sale_id = _market_sale_without_price(env)

        # Left out: the held 6 REL (value 7200), the buy of 10000 and the sale of 4 for an unknown price.
        ov = env.overview(PAN1)
        assert (ov["xirr_pct"], ov["twr_pct"]) == ("10.0", "10.0")
        assert ov["xirr_excluded_count"] == 1 and ov["twr_excluded_count"] == 1
        debug_rows = [
            dict(r)
            for r in env.conn.execute(
                """
                SELECT e.id, e.event_type, e.trade_date, e.quantity, e.account_id,
                       a.kind, a.institution, a.external_id, a.owner_pan, a.status, e.detail
                FROM ledger_events e JOIN accounts a ON a.id = e.account_id
                WHERE e.instrument_id = (SELECT id FROM instruments WHERE isin = ?)
                ORDER BY e.id
                """,
                (REL,),
            )
        ]
        assert [(r["code"], r["count"]) for r in ov["returns_left_out"]] == [
            ("sale_price_unknown", 1)
        ], debug_rows
        assert ov["returns_left_out"][0]["label"] == "a sale has no known price"
        for pan in (None, PAN1):
            for bucket in ("all", "stocks"):
                for period in PERIODS:
                    assert _returns(env.overview(pan, bucket, period)) == _returns(base.overview(pan, bucket, period))
        rel = next(h for h in env.holdings(PAN1) if h["isin"] == REL)
        assert rel["xirr_pct"] is None and "sale_price_unknown" in rel["xirr_left_out_reasons"]
        assert Decimal(ov["net_worth"]) == Decimal(base.overview(PAN1)["net_worth"]) + Decimal("7200")

        # Entering the sale price (4 units at 1100) brings the return back.
        r = env.client.patch(
            f"/api/events/{sale_id}",
            json={"event_type": "SELL", "quantity": "4", "price": "1100", "amount": "4400"},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        ov = env.overview(PAN1)
        assert ov["xirr_excluded_count"] == 0 and ov["twr_excluded_count"] == 0
        assert ov["returns_left_out"] == []
        flows = [
            (date(2025, 1, 10), Decimal("-11000")),  # 10000 REL + 1000 TCS
            (date(2026, 3, 24), Decimal("4400")),
            (date(2026, 12, 10), Decimal("8400")),  # 6 REL at 1200 + 10 TCS at 120
        ]
        assert float(ov["xirr_pct"]) == pytest.approx(_xirr_oracle(flows), abs=0.1)
        rel = next(h for h in env.holdings(PAN1) if h["isin"] == REL)
        assert rel["xirr_pct"] is not None and rel["xirr_left_out_reasons"] == []
def test_zero_amount_transfer_out_is_left_out_until_its_value_is_entered(tmp_path: Path) -> None:
    with open_env(tmp_path / "without") as base, open_env(tmp_path / "with") as env:
        for e in (base, env):
            _clean_portfolio(e)
        env.manual(quantity="10", price="100", amount="1000")
        out = env.manual(
            event_type="TRANSFER_OUT", trade_date="2026-03-10", quantity="4", price="0", amount="0"
        )
        env.price(INFY, "120")

        for pan in (None, PAN1):
            for period in PERIODS:
                assert _returns(env.overview(pan, "all", period)) == _returns(base.overview(pan, "all", period))
        ov = env.overview(PAN1)
        assert (ov["xirr_pct"], ov["twr_pct"]) == ("10.0", "10.0")
        assert [(r["code"], r["count"]) for r in ov["returns_left_out"]] == [("disposal_value_unknown", 1)]
        assert ov["returns_left_out"][0]["label"] == "a transfer out has no known value"
        infy = next(h for h in env.holdings(PAN1) if h["isin"] == INFY)
        assert infy["xirr_pct"] is None and infy["xirr_left_out_reasons"] == ["disposal_value_unknown"]

        # Entering what the units were worth (4 at 120) is a known value: the return comes back.
        r = env.client.patch(
            f"/api/events/{out['event_id']}", json={"amount": "480", "price": "120"}, headers=ORIGIN
        )
        assert r.status_code == 200, r.text
        ov = env.overview(PAN1)
        assert ov["xirr_excluded_count"] == 0 and ov["returns_left_out"] == []
        flows = [
            (date(2025, 1, 10), Decimal("-2000")),
            (date(2026, 3, 10), Decimal("480")),
            (date(2026, 12, 10), Decimal("1920")),  # 6 INFY and 10 TCS at 120
        ]
        assert float(ov["xirr_pct"]) == pytest.approx(_xirr_oracle(flows), abs=0.1)

def test_only_sales_in_scope_leave_an_instrument_out(tmp_path: Path) -> None:
    """The same shares sold by PAN2 do not touch PAN1's returns, but do touch the family's."""
    with open_env(tmp_path / "without") as base, open_env(tmp_path / "with") as env:
        for e in (base, env):
            _clean_portfolio(e)
            e.manual(quantity="10", price="100", amount="1000")
            e.price(INFY, "120")
        env.manual(
            pan=PAN2,
            account_external_id="MANUAL-2",
            event_type="SELL",
            trade_date="2025-06-10",
            quantity="5",
            price="150",
            amount="750",
            confirm_shortfall=True,
        )
        assert env.overview(PAN1)["xirr_excluded_count"] == 0
        assert _returns(env.overview(PAN1)) == _returns(base.overview(PAN1))
        assert env.overview(PAN2)["xirr_excluded_count"] == 1
        fam = env.overview()
        assert fam["xirr_excluded_count"] == 1 and fam["twr_excluded_count"] == 1

def test_entering_the_missing_purchase_brings_the_returns_back(tmp_path: Path) -> None:
    with open_env(tmp_path) as env:
        _clean_portfolio(env)
        _sale_without_purchase(env, sold_out=False)
        assert env.overview(PAN1)["xirr_excluded_count"] == 1
        # The 4 units sold without a purchase were bought on 2024-10-01 at 90.
        env.manual(trade_date="2024-10-01", quantity="4", price="90", amount="360")
        ov = env.overview(PAN1)
        assert ov["xirr_excluded_count"] == 0 and ov["twr_excluded_count"] == 0
        assert ov["returns_left_out"] == []
        flows = [
            (date(2024, 10, 1), Decimal("-360")),
            (date(2024, 11, 5), Decimal("-600")),
            (date(2025, 1, 10), Decimal("-1000")),  # TCS
            (date(2025, 6, 10), Decimal("1500")),
            (date(2026, 1, 10), Decimal("-320")),
            (date(2026, 12, 10), Decimal("1540")),  # 2 INFY at 170 and 10 TCS at 120
        ]
        assert float(ov["xirr_pct"]) == pytest.approx(_xirr_oracle(flows), abs=0.1)
        infy = next(h for h in env.holdings(PAN1) if h["isin"] == INFY)
        assert infy["xirr_pct"] is not None and infy["xirr_note"] is None

def test_a_fund_merger_transfer_out_is_not_an_unvalued_disposal(tmp_path: Path) -> None:
    import dataclasses

    from chavanni.core.analytics.returns import is_unvalued_transfer_out
    from chavanni.core.ledger.engine import load_ledger

    with open_env(tmp_path) as env:
        env.manual()
        ev = load_ledger(env.conn).events[0]
        out = dataclasses.replace(ev, event_type="TRANSFER_OUT", amount=Decimal("0"), detail={})
        assert is_unvalued_transfer_out(out) is True
        assert is_unvalued_transfer_out(dataclasses.replace(out, detail={"merger": True})) is False
        assert is_unvalued_transfer_out(dataclasses.replace(out, amount=Decimal("480"))) is False
        assert is_unvalued_transfer_out(dataclasses.replace(out, event_type="SELL")) is False

# --------------------------------------------------------------------------------------
# Review A of #110, finding 1: no TWR when nothing counted was held during the period
# --------------------------------------------------------------------------------------

def _twr_view(ov: dict[str, Any]) -> tuple[Any, Any, list[Any], list[Any]]:
    return (
        ov["twr_pct"],
        ov["benchmark_twr_pct"],
        [p["twr_pct"] for p in ov["twr_series"]],
        [p["benchmark_pct"] for p in ov["twr_series"]],
    )

def _bench(env: Env) -> None:
    """A Nifty 50 history rising 10 % over the year, so a made-up alpha would show."""
    with write_tx(env.conn):
        cur = env.conn.execute(
            "INSERT INTO instruments (kind, name, ticker) VALUES ('benchmark', 'Nifty 50 TRI', 'NIFTY50')"
        )
        for d, px in (("2025-12-10", "24000"), ("2026-12-09", "26400")):
            env.conn.execute(
                "INSERT INTO prices (instrument_id, as_of, source, price) VALUES (?, ?, 'mfapi_nifty50_tri', ?)",
                (cur.lastrowid, d, px),
            )

def _exited_before_the_year_plus_problem(env: Env) -> None:
    env.manual(isin=TCS, ticker="TCS", name="Tata Consultancy", trade_date="2024-01-01")
    env.manual(
        isin=TCS, ticker="TCS", name="Tata Consultancy", event_type="SELL", trade_date="2025-01-01",
        quantity="10", price="120", amount="1200",
    )
    env.manual(trade_date="2025-12-10")
    env.manual(event_type="TRANSFER_OUT", trade_date="2026-06-10", quantity="4", price="0", amount="0")
    env.price(INFY, "150")
    _bench(env)
def test_twr_is_empty_for_a_portfolio_sold_before_the_period_even_with_nothing_left_out(tmp_path: Path) -> None:
    with open_env(tmp_path) as env:
        env.manual(isin=TCS, ticker="TCS", name="Tata Consultancy", trade_date="2024-01-01")
        env.manual(
            isin=TCS, ticker="TCS", name="Tata Consultancy", event_type="SELL", trade_date="2025-01-01",
            quantity="10", price="120", amount="1200",
        )
        ov = env.overview(PAN1, period="1Y")
        assert ov["twr_excluded_count"] == 0
        assert ov["twr_pct"] is None
        assert env.overview(PAN1, period="ALL")["twr_pct"] is not None

def test_a_flat_holding_that_was_held_still_gives_zero_twr(tmp_path: Path) -> None:
    with open_env(tmp_path) as env:
        env.manual(trade_date="2025-12-10")
        env.price(INFY, "100", "2026-12-09")
        ov = env.overview(PAN1, period="1Y")
        assert ov["twr_pct"] == "0.0"
        assert {p["twr_pct"] for p in ov["twr_series"]} == {"0.0"}

# --------------------------------------------------------------------------------------
# Review A of #110, finding 2: pricing a depository Market Sale makes it a SELL
# --------------------------------------------------------------------------------------

def _event_types(env: Env) -> list[str]:
    return [
        r["event_type"]
        for r in env.conn.execute(
            """
            SELECT le.event_type FROM ledger_events le
            WHERE le.event_type != 'REVERSAL'
              AND NOT EXISTS (SELECT 1 FROM ledger_events r WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id)
            ORDER BY le.id
            """
        )
    ]

@pytest.mark.parametrize(
    "patch",
    [
        {"price": "1100", "amount": "4400"},
        {"amount": "4400"},
        {"price": "1100"},
    ],
    ids=["price-and-amount", "amount-only", "price-only"],
)
def test_pricing_a_market_sale_stores_a_sell_like_picking_sell(tmp_path: Path, patch: dict[str, str]) -> None:
    with open_env(tmp_path / "picked") as picked, open_env(tmp_path / "plain") as plain:
        for e in (picked, plain):
            _clean_portfolio(e)
        picked_id, plain_id = _market_sale_without_price(picked), _market_sale_without_price(plain)
        r = picked.client.patch(
            f"/api/events/{picked_id}",
            json={"event_type": "SELL", "quantity": "4", "price": "1100", "amount": "4400"},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        r = plain.client.patch(f"/api/events/{plain_id}", json=patch, headers=ORIGIN)
        assert r.status_code == 200, r.text

        assert _event_types(plain) == _event_types(picked)
        assert "SELL" in _event_types(plain) and "TRANSFER_OUT" not in _event_types(plain)
        ev = next(
            e for e in plain.client.get(f"/api/holdings/{plain.inst_id(REL)}?pan_id={plain.pid(PAN1)}").json()["events"]
            if e["event_type"] == "SELL"
        )
        assert (ev["quantity"], ev["price"], ev["amount"]) == ("4.0000", "1100.00", "4400.00")
        def view(e: Env, pan: str | None, period: str) -> dict[str, Any]:
            ov = e.overview(pan, period=period)
            # Note keys and links carry the random opaque PAN id of each database.
            ov["risk_notes"] = [(n["title"], n["body"]) for n in ov["risk_notes"]]
            return ov

        for pan in (None, PAN1):
            for period in PERIODS:
                assert view(plain, pan, period) == view(picked, pan, period)
        assert plain.holdings(PAN1) == picked.holdings(PAN1)
        for fy in ("2025-26", "2026-27"):
            got = [e.client.get(f"/api/gains?fy={fy}&pan_id={e.pid(PAN1)}").json() for e in (plain, picked)]
            assert got[0] == got[1], fy
            assert got[0]["totals_complete"] is True or fy == "2025-26"
        assert plain.overview(PAN1)["xirr_excluded_count"] == 0

def test_editing_a_market_sale_without_a_price_stays_a_market_sale(tmp_path: Path) -> None:
    with open_env(tmp_path) as env:
        _clean_portfolio(env)
        sale_id = _market_sale_without_price(env)
        r = env.client.patch(f"/api/events/{sale_id}", json={"trade_date": "2026-03-25"}, headers=ORIGIN)
        assert r.status_code == 200, r.text
        assert "TRANSFER_OUT" in _event_types(env)
        assert env.overview(PAN1)["returns_left_out"][0]["code"] == "sale_price_unknown"

def test_lead_sentence_names_an_unknown_cost_in_sold_units_not_a_purchase_date(tmp_path: Path) -> None:
    with open_env(tmp_path) as env:
        env.manual(trade_date="2025-02-10")  # BUY 10 @ 100, known
        env.price(INFY, "120")
        acc = env.conn.execute("SELECT id FROM accounts").fetchone()["id"]
        with write_tx(env.conn):
            env.conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price,"
                " amount, fees, source_kind, dedup_key, created_at, detail)"
                " VALUES ('TRANSFER_IN', ?, ?, '2025-01-10', '10', '0', '0', '0', 'manual', 'tin-1', '2026-01-01',"
                " '{\"cost_known\": false, \"acquired_known\": true}')",
                (acc, env.inst_id(INFY)),
            )
        env.manual(event_type="SELL", trade_date="2025-06-10", quantity="10", price="150", amount="1500")
        ov = env.overview(PAN1)
        assert ov["cost_unknown_count"] == 0 and ov["xirr_excluded_count"] == 1
        assert "unknown cost for units already sold" in ov["lead_sentence"]
        assert "unknown purchase date" not in ov["lead_sentence"]

def test_when_everything_is_left_out_the_chart_still_has_value_and_invested(tmp_path: Path) -> None:
    with open_env(tmp_path) as env:
        _sale_without_purchase(env, sold_out=False)
        _bench(env)
        ov = env.overview(PAN1)
        assert ov["holdings_count"] == 1 and ov["xirr_excluded_count"] == 1
        assert (ov["twr_pct"], ov["benchmark_twr_pct"], ov["xirr_pct"]) == (None, None, None)
        assert ov["twr_series"]
        assert {p["twr_pct"] for p in ov["twr_series"]} == {None}
        assert {p["benchmark_pct"] for p in ov["twr_series"]} == {None}
        last = ov["twr_series"][-1]
        assert Decimal(last["portfolio_value"]) == Decimal(ov["net_worth"]) == Decimal("340.00")
        assert Decimal(last["invested"]) == Decimal("320.00")

# --------------------------------------------------------------------------------------
# A priced depository row is still the depository's row (issue #84 review).
#
# Entering a price turns a CDSL "Market Sale" debit into a SELL (and a credit can be turned into a
# BUY). The row keeps its depository marker, so the broker's own trades for the same shares still
# settle against it. Every case is checked against the same portfolio imported in another order.
# --------------------------------------------------------------------------------------

BROKER_BUY = ("2025-01-10", "buy", "10", "1000.00")

def _tradebook(*rows: tuple[str, str, str, str]) -> bytes:
    lines = [
        f"RELIANCE,{REL},{day},NSE,EQ,EQ,{side},false,{qty},{px},T{i}-{day},9T{i}-{day},{day}T10:00:00"
        for i, (day, side, qty, px) in enumerate(rows)
    ]
    return (ZERODHA_HEADER + "\n".join(lines) + "\n").encode()

def _cdsl_file(*debits: tuple[str, str], credit: str | None = "10") -> bytes:
    """A CDSL file with a credit of `credit` units (2025-01-13) and "Market Sale" debits (dd-mm-yyyy, qty)."""
    held = Decimal(credit or "0") - sum((Decimal(q) for _d, q in debits), Decimal("0"))
    rows = []
    if credit is not None:
        rows.append(
            f'"13-01-2025","2025001","{REL}","RELIANCE","CR","{credit}.000","0","1208160000000000","Market Purchase"'
        )
    for i, (day, qty) in enumerate(debits):
        rows.append(
            f'"{day}","20260{i}2","{REL}","RELIANCE","DR","{qty}.000","0","1208160000000000","Market Sale"'
        )
    return (
        f'"BO ID","1208160012345678"\n"PAN","{PAN1}"\n"Period","01-01-2025 to 31-03-2026"\n\n'
        '"Txn Date","Settlement ID","ISIN","Security Description","Debit/Credit","Quantity",'
        '"Current Balance","Counter Party BO ID","Description"\n'
        + "\n".join(rows)
        + "\n\n"
        '"ISIN","Security Description","Free Quantity","Locked Quantity","Pledged Quantity",'
        '"Earmarked Quantity","Total Holding Quantity","Market Value (INR)"\n'
        f'"{REL}","RELIANCE","{held}","0","0","0","{held}","1000.00"\n'
    ).encode()

def _commit(env: Env, raw: bytes, name: str, *, answer: str | None = "add") -> int:
    prev = preview_import(env.conn, raw, name)
    resolutions = {d.row_index: answer for d in prev.diff_events if d.status == "question"} if answer else {}
    res = commit_import(
        env.conn,
        env.cfg,
        prev,
        raw,
        pan_confirmations={u.account_key: PAN1 for u in prev.unconfirmed_accounts},
        conflict_resolutions=resolutions,
    )
    return int(res.import_file_id)

def _live_depository_ids(env: Env) -> list[int]:
    return [
        int(r["id"])
        for r in env.conn.execute(
            """
            SELECT le.id FROM ledger_events le
            WHERE json_extract(le.detail, '$.cdsl_depository_txn') = 1
              AND le.event_type != 'REVERSAL'
              AND NOT EXISTS (SELECT 1 FROM ledger_events r WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id)
            ORDER BY le.id
            """
        )
    ]

def _depository_row(env: Env, event_type: str, qty: str) -> int:
    ids = [
        int(r["id"])
        for r in env.conn.execute(
            """
            SELECT le.id FROM ledger_events le
            WHERE json_extract(le.detail, '$.cdsl_depository_txn') = 1 AND le.event_type = ?
              AND abs(CAST(le.quantity AS REAL)) = ?
              AND NOT EXISTS (SELECT 1 FROM ledger_events r WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id)
            ORDER BY le.id
            """,
            (event_type, float(qty)),
        )
    ]
    assert len(ids) == 1, (event_type, qty, ids)
    return ids[0]

def _enter_price(env: Env, event_id: int, patch: dict[str, str]) -> None:
    r = env.client.patch(f"/api/events/{event_id}", json=patch, headers=ORIGIN)
    assert r.status_code == 200, r.text

def _portfolio_view(env: Env) -> dict[str, Any]:
    """Everything a user can read that the ledger decides: holdings, gains, returns, double counts."""
    from chavanni.core.ledger.engine import load_ledger
    from chavanni.core.ledger.settlement import find_possible_double_counts

    has_price = env.conn.execute(
        "SELECT 1 FROM prices WHERE instrument_id = ?", (env.inst_id(REL),)
    ).fetchone()
    if has_price is None:
        env.price(REL, "1200")

    def gains(fy: str) -> dict[str, Any]:
        g = env.client.get(f"/api/gains?fy={fy}&pan_id={env.pid(PAN1)}").json()
        for key in ("rows", "incomplete_rows"):
            # Rows of one day come in event-id order; the ids are dropped and the rows sorted.
            g[key] = sorted(
                ({k: v for k, v in r.items() if k not in ("sell_event_id", "lot_id")} for r in g[key]),
                key=repr,
            )
        g["risk_notes"] = [(n["title"], n["body"]) for n in g.get("risk_notes", [])]
        return g

    def ov(period: str) -> dict[str, Any]:
        d = env.overview(PAN1, period=period)
        d["risk_notes"] = [
            (n["title"], n["body"].replace(f"SECURITY {REL}", "RELIANCE")) for n in d["risk_notes"]
        ]
        # Event ids differ between import orders; nothing else may.
        d["recent_events"] = sorted(
            ({k: v for k, v in e.items() if k not in ("id", "instrument_name")} for e in d["recent_events"]), key=repr
        )
        return d

    return {
        # Which file named the instrument first (its ticker) depends on the import order.
        "holdings": [{k: v for k, v in h.items() if k not in ("ticker", "name")} for h in env.holdings(PAN1)],
        "overview": {p: ov(p) for p in ("ALL", "1Y")},
        "gains": {fy: gains(fy) for fy in ("2025-26", "2026-27")},
        "double_counts": find_possible_double_counts(load_ledger(env.conn)),
    }

def _assert_same(a: Any, b: Any, path: str = "") -> None:
    """`a == b`, but the failure names the first field that differs."""
    if isinstance(a, dict) and isinstance(b, dict) and a.keys() == b.keys():
        for k in a:
            _assert_same(a[k], b[k], f"{path}/{k}")
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b, strict=True)):
            _assert_same(x, y, f"{path}[{i}]")
    else:
        assert a == b, f"{path}: {a!r} != {b!r}"

def _units_held(env: Env) -> Decimal:
    return sum((Decimal(h["units"]) for h in env.holdings(PAN1) if h["isin"] == REL), Decimal("0"))

PRICE_ENTRIES = {
    "price-and-amount": {"price": "1150", "amount": "4600"},
    "price-only": {"price": "1150"},
    "amount-only": {"amount": "4600"},
    "picked-sell": {"event_type": "SELL", "quantity": "4", "price": "1150", "amount": "4600"},
}

@pytest.mark.parametrize("sale_day", ["2026-03-24", "2026-03-23", "2026-03-20"], ids=["same-day", "1-day", "4-days"])
@pytest.mark.parametrize("entry", list(PRICE_ENTRIES))
def test_priced_market_sale_is_settled_by_the_brokers_sale_in_any_import_order(
    tmp_path: Path, sale_day: str, entry: str
) -> None:
    buy = _tradebook(BROKER_BUY)
    sell = _tradebook(BROKER_BUY, (sale_day, "sell", "4", "1100.00"))
    cdsl = _cdsl_file(("24-03-2026", "4"))
    price = PRICE_ENTRIES[entry]
    views: dict[str, dict[str, Any]] = {}
    for name in ("price-then-broker", "broker-then-price", "never-priced"):
        with open_env(tmp_path / name) as env:
            if name == "price-then-broker":
                _import(env, buy, "tb1.csv")
                _commit(env, cdsl, "cdsl.csv")
                _enter_price(env, _depository_row(env, "TRANSFER_OUT", "4"), price)
                assert _units_held(env) == Decimal("6")
                _import(env, sell, "tb2.csv")
            elif name == "broker-then-price":
                _import(env, sell, "tb.csv")
                _commit(env, cdsl, "cdsl.csv")
                _enter_price(env, _depository_row(env, "TRANSFER_OUT", "4"), price)
            else:
                _import(env, sell, "tb.csv")
                _commit(env, cdsl, "cdsl.csv")
            assert _units_held(env) == Decimal("6")
            views[name] = _portfolio_view(env)
    reference = views["never-priced"]
    # The broker's real price (1100) wins over the typed one (1150): one sale of 4, once.
    fy = reference["gains"]["2026-27" if sale_day >= "2026-04-01" else "2025-26"]
    assert reference["double_counts"] == []
    _assert_same(views["price-then-broker"], reference)
    _assert_same(views["broker-then-price"], reference)
    sold = [r for g in reference["gains"].values() for r in g["rows"]]
    assert len(sold) == 1 and Decimal(sold[0]["sale_consideration"]) == Decimal("4400.00"), (fy, sold)
    assert reference["overview"]["ALL"]["xirr_excluded_count"] == 0

def test_a_partly_matched_priced_sale_keeps_only_its_unmatched_units(tmp_path: Path) -> None:
    buy = _tradebook(BROKER_BUY)
    part = _tradebook(BROKER_BUY, ("2026-03-23", "sell", "2", "1100.00"))
    cdsl = _cdsl_file(("24-03-2026", "4"))
    views: dict[str, dict[str, Any]] = {}
    for name in ("price-then-broker", "broker-then-price"):
        with open_env(tmp_path / name) as env:
            if name == "price-then-broker":
                _import(env, buy, "tb1.csv")
                _commit(env, cdsl, "cdsl.csv")
                _enter_price(env, _depository_row(env, "TRANSFER_OUT", "4"), {"price": "1150", "amount": "4600"})
                _import(env, part, "tb2.csv")
            else:
                _import(env, part, "tb.csv")
                _commit(env, cdsl, "cdsl.csv")
                _enter_price(env, _depository_row(env, "TRANSFER_OUT", "4"), {"price": "1150", "amount": "4600"})
            assert _units_held(env) == Decimal("6")
            views[name] = _portfolio_view(env)
    _assert_same(views["price-then-broker"], views["broker-then-price"])
    v = views["price-then-broker"]
    rows = sorted((r["units"], r["sale_consideration"]) for g in v["gains"].values() for r in g["rows"])
    # 2 units at the broker's 1100, and the 2 units left of the typed sale at 1150 (amount 2300).
    assert [(Decimal(q), Decimal(p)) for q, p in rows] == [
        (Decimal("2"), Decimal("2200")),
        (Decimal("2"), Decimal("2300")),
    ]
    assert v["double_counts"] == []
    assert v["overview"]["ALL"]["xirr_excluded_count"] == 0

@pytest.mark.parametrize("priced_qty", ["3", "4"])
def test_two_sales_on_one_day_one_of_them_priced(tmp_path: Path, priced_qty: str) -> None:
    buy = _tradebook(BROKER_BUY)
    sell = _tradebook(BROKER_BUY, ("2026-03-24", "sell", "4", "1100.00"))
    cdsl = _cdsl_file(("24-03-2026", "4"), ("24-03-2026", "3"))
    # The same price as the broker's, so the last price before the market has one (taken from the
    # same-day trade that comes last in the ledger, which follows import order) is not in question.
    typed = {"price": "1100", "amount": str(Decimal("1100") * Decimal(priced_qty))}
    views: dict[str, dict[str, Any]] = {}
    for name in ("price-then-broker", "broker-then-price", "never-priced"):
        with open_env(tmp_path / name) as env:
            if name == "price-then-broker":
                _import(env, buy, "tb1.csv")
                _commit(env, cdsl, "cdsl.csv")
                _enter_price(env, _depository_row(env, "TRANSFER_OUT", priced_qty), typed)
                _import(env, sell, "tb2.csv")
            elif name == "broker-then-price":
                _import(env, sell, "tb.csv")
                _commit(env, cdsl, "cdsl.csv")
                _enter_price(env, _depository_row(env, "TRANSFER_OUT", priced_qty), typed)
            else:
                _import(env, sell, "tb.csv")
                _commit(env, cdsl, "cdsl.csv")
            assert _units_held(env) == Decimal("3")
            views[name] = _portfolio_view(env)
    _assert_same(views["price-then-broker"], views["broker-then-price"])
    v = views["price-then-broker"]
    assert v["double_counts"] == []
    # The matcher takes the smaller debit first, priced or not. Pricing the 3-unit debit changes
    # nothing: it is settled by the broker's units, and the 4-unit debit keeps its 3 unmatched
    # units with no price. Pricing the 4-unit debit keeps its typed price for those 3 units (amount scaled to 3300).
    sold = sorted(Decimal(r["sale_consideration"]) for g in v["gains"].values() for r in g["rows"])
    if priced_qty == "3":
        _assert_same(v, views["never-priced"])
        assert sold == [Decimal("4400.00")]
        assert v["overview"]["ALL"]["xirr_excluded_count"] == 1
    else:
        assert sold == [Decimal("3300.00"), Decimal("4400.00")]
        assert v["overview"]["ALL"]["xirr_excluded_count"] == 0

def test_a_credit_changed_to_a_buy_is_settled_by_the_brokers_buy(tmp_path: Path) -> None:
    buy = _tradebook(("2025-01-13", "buy", "10", "990.00"))
    credit = _cdsl_file(credit="10")
    views: dict[str, dict[str, Any]] = {}
    for name in ("price-then-broker", "broker-then-price", "never-priced"):
        with open_env(tmp_path / name) as env:
            if name == "price-then-broker":
                _commit(env, credit, "cdsl.csv")
                _enter_price(
                    env,
                    _depository_row(env, "TRANSFER_IN", "10"),
                    {"event_type": "BUY", "price": "1000", "amount": "10000"},
                )
                assert _units_held(env) == Decimal("10")
                _import(env, buy, "tb.csv")
            elif name == "broker-then-price":
                _import(env, buy, "tb.csv")
                _commit(env, credit, "cdsl.csv")
                _enter_price(
                    env,
                    _depository_row(env, "TRANSFER_IN", "10"),
                    {"event_type": "BUY", "price": "1000", "amount": "10000"},
                )
            else:
                _import(env, buy, "tb.csv")
                _commit(env, credit, "cdsl.csv")
            assert _units_held(env) == Decimal("10")
            views[name] = _portfolio_view(env)
    _assert_same(views["price-then-broker"], views["never-priced"])
    _assert_same(views["broker-then-price"], views["never-priced"])
    assert views["never-priced"]["double_counts"] == []
    h = next(h for h in views["never-priced"]["holdings"] if h["isin"] == REL)
    assert Decimal(h["cost_basis"]) == Decimal("9900.00")  # the broker's price, not the typed one

@pytest.mark.parametrize("how", ["reverse-import", "delete-event"])
def test_removing_the_brokers_sale_brings_the_typed_price_back(tmp_path: Path, how: str) -> None:
    buy = _tradebook(BROKER_BUY)
    sell = _tradebook(BROKER_BUY, ("2026-03-23", "sell", "4", "1100.00"))
    with open_env(tmp_path / "before") as before, open_env(tmp_path / "after") as env:
        for e in (before, env):
            _import(e, buy, "tb1.csv")
            _commit(e, _cdsl_file(("24-03-2026", "4")), "cdsl.csv")
            _enter_price(e, _depository_row(e, "TRANSFER_OUT", "4"), {"price": "1150", "amount": "4600"})
        expected = _portfolio_view(before)
        assert [Decimal(r["sale_consideration"]) for g in expected["gains"].values() for r in g["rows"]] == [Decimal("4600")]

        file_id = _commit(env, sell, "tb2.csv")
        assert [Decimal(r["sale_consideration"]) for g in _portfolio_view(env)["gains"].values() for r in g["rows"]] == [
            Decimal("4400")
        ]
        if how == "reverse-import":
            r = env.client.post(f"/api/imports/{file_id}/reverse", headers=ORIGIN)
            assert r.status_code == 200, r.text
        else:
            sell_id = int(
                env.conn.execute(
                    """
                    SELECT le.id FROM ledger_events le
                    WHERE le.event_type = 'SELL' AND json_extract(le.detail, '$.cdsl_depository_txn') IS NULL
                      AND NOT EXISTS (SELECT 1 FROM ledger_events r WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id)
                    """
                ).fetchone()["id"]
            )
            r = env.client.delete(f"/api/events/{sell_id}", headers=ORIGIN)
            assert r.status_code == 200, r.text
        after = _portfolio_view(env)
        # Deleting the broker event does not delete the statement file, so its statement coverage
        # date is unaffected; compare the portfolio figures, not provenance dates.
        for view in (after, expected):
            for period in view["overview"].values():
                period.pop("statement_dates", None)
                period.pop("import_dates", None)
        _assert_same(after, expected)

def test_a_priced_row_keeps_the_place_of_the_unpriced_one_in_the_order() -> None:
    from dataclasses import replace

    from chavanni.core.ledger.models import Account, LedgerEvent
    from chavanni.core.ledger.settlement import (
        depository_order_key,
        depository_side,
        is_depository_row,
    )

    acc = Account(
        id=1, kind="demat", institution="CDSL", external_id="1208160012345678", owner_pan=PAN1,
        holding_pattern="single", owner_confirmed_at=None, status="active", superseded_by=None,
    )
    base = dict(
        id=7, account_id=1, instrument_id=1, trade_date=date(2026, 3, 24), settle_date=None,
        quantity=Decimal("-4"), price=Decimal("0"), amount=Decimal("0"), fees=Decimal("0"),
        currency="INR", related_event_id=None, source_kind="cdsl", import_file_id=None,
        dedup_key="k", occurrence_index=0,
        detail={"cdsl_depository_txn": True, "description": "Market Sale"},
    )
    debit = LedgerEvent(event_type="TRANSFER_OUT", **base)  # type: ignore[arg-type]
    sell = replace(debit, event_type="SELL", price=Decimal("1100"), amount=Decimal("4400"))
    credit = replace(debit, event_type="TRANSFER_IN", quantity=Decimal("4"), detail={**base["detail"], "description": "Market Purchase"})
    buy = replace(credit, event_type="BUY", price=Decimal("1000"), amount=Decimal("4000"))
    for a, b in ((debit, sell), (credit, buy)):
        assert is_depository_row(a) and is_depository_row(b)
        assert depository_side(a) == depository_side(b)
        # Everything but the last element (a hash of the row's whole content, which holds the price).
        assert depository_order_key(a, acc)[:-1] == depository_order_key(b, acc)[:-1]
    # The market-sale flag stays set for the priced sale, and a credit never gets it.
    assert depository_order_key(sell, acc)[1] == 1 and depository_order_key(buy, acc)[1] == 0
    plain_buy = replace(buy, detail={})
    assert not is_depository_row(plain_buy)

def test_a_priced_depository_row_is_not_a_brokers_intraday_trade() -> None:
    from dataclasses import replace

    from chavanni.core.ledger.engine import match_same_day_trades
    from chavanni.core.ledger.models import LedgerEvent

    base = LedgerEvent(
        id=1, event_type="BUY", account_id=1, instrument_id=1, trade_date=date(2026, 3, 24),
        settle_date=None, quantity=Decimal("4"), price=Decimal("1000"), amount=Decimal("4000"),
        fees=Decimal("0"), currency="INR", related_event_id=None, source_kind="zerodha_tradebook",
        import_file_id=None, dedup_key="a", occurrence_index=0, detail={},
    )
    sell = replace(base, id=2, event_type="SELL", price=Decimal("1100"), amount=Decimal("4400"), dedup_key="b")
    assert match_same_day_trades([base, sell], instrument_kind="equity", accounts={}).matches
    priced_row = replace(sell, detail={"cdsl_depository_txn": True})
    assert not match_same_day_trades([base, priced_row], instrument_kind="equity", accounts={}).matches
