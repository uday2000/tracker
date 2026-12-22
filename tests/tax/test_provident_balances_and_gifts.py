"""Issues #175 and #177: stated provident balances and family gifts in returns.

All PANs, names and figures are made up and worked out by hand from the rules.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

import tests.ingest.test_import_guidance as ig
from chavanni.core import clock
from chavanni.core.analytics.returns import (
    family_gift_match,
    portfolio_cashflows,
    returns_left_out,
    twr_and_series,
    xirr,
)
from chavanni.core.db.connect import write_tx
from chavanni.core.ledger.engine import compute_holdings, load_ledger
from tests.support.corporate_action_world import PAN_A, PAN_B, World

PAN = ig.PAN
D = Decimal
TODAY = date(2026, 12, 20)


@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(2026, 12, 20, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)


def _provident(tmp_path: Path, kind: str, rows: list[tuple]):
    cfg, conn = ig.setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) "
            "VALUES (?, 'Me', 1, '2026-01-01')",
            (PAN,),
        )
        acc = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES (?, 'Made up', 'P1', ?, '2026-01-01')",
            (kind, PAN),
        ).lastrowid
        inst = conn.execute(
            "INSERT INTO instruments (kind, name, metadata) VALUES (?, 'Provident fund', '{}')",
            (kind,),
        ).lastrowid
        for n, row in enumerate(rows):
            event_type, day, amount = row[:3]
            detail = row[3] if len(row) > 3 else {}
            conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
                "quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
                "VALUES (?, ?, ?, ?, '1', ?, ?, '0', 'manual', ?, ?, ?)",
                (
                    event_type,
                    acc,
                    inst,
                    day,
                    str(amount),
                    str(amount),
                    f"k{n}",
                    json.dumps(detail),
                    "2026-01-01",
                ),
            )
    return cfg, conn, int(inst)


# ----------------------------------------------------------------------------------------------
# #175: EPF or PPF stated balance that rows do not explain makes invested, gain, XIRR & TWR unknown
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_valuation_only_is_value_known_but_cost_gain_and_returns_unknown(
    tmp_path: Path, kind: str
) -> None:
    cfg, conn, inst = _provident(
        tmp_path, kind, [("VALUATION", "2024-03-31", 2000000)]
    )
    try:
        with ig.client_for(cfg, conn) as client:
            h = next(
                x for x in client.get("/api/holdings").json() if x["instrument_id"] == inst
            )
            assert D(h["market_value"]) == D("2000000")
            assert h["cost_basis"] is None and h["unrealized_gain"] is None
            assert h["cost_known"] is False
            assert h["xirr_pct"] is None
            assert "provident_invested_unknown" in h["quality_reasons"]
            ov = client.get("/api/overview").json()
            assert D(ov["net_worth"]) == D("2000000")
            assert ov["total_invested"] is None
            assert ov["total_gain"] is None
            assert ov["xirr_pct"] is None
            assert ov["xirr_excluded_count"] == 1
            assert "left out of invested, gain and XIRR" in ov["lead_sentence"]
            dh = client.get("/api/data-health").json()
            assert any(
                i.get("code") == "provident_invested_unknown"
                and i.get("instrument_id") == inst
                for i in dh["items"]
            )
        ledger = load_ledger(conn, as_of=TODAY)
        left = returns_left_out(ledger)
        assert inst in left.xirr_ids and inst in left.twr_ids
        twr = twr_and_series(ledger, date(2024, 4, 1), TODAY)
        assert twr.twr_pct is None
        assert twr.points and all(
            p.portfolio_value == D("2000000.00") for p in twr.points
        )
    finally:
        conn.close()


@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_balance_then_contribution_and_epf_interest_split(
    tmp_path: Path, kind: str
) -> None:
    cfg, conn, inst = _provident(
        tmp_path,
        kind,
        [
            ("VALUATION", "2024-03-31", 2000000, {}),
            (
                "CONTRIBUTION",
                "2024-09-30",
                400000,
                {"employee_amount": "300000", "employer_amount": "100000"},
            ),
            ("INTEREST", "2025-03-31", 180000, {}),
        ],
    )
    try:
        with ig.client_for(cfg, conn) as client:
            h = next(
                x for x in client.get("/api/holdings").json() if x["instrument_id"] == inst
            )
            assert D(h["market_value"]) == D("2580000")
            assert h["cost_basis"] is None and h["unrealized_gain"] is None
            assert h["xirr_pct"] is None
            ov = client.get("/api/overview").json()
            assert D(ov["net_worth"]) == D("2580000")
            assert ov["xirr_pct"] is None
            inc = client.get("/api/income?fy=2024-25&pan_id=" + client.get("/api/meta").json()["pans"][0]["pan_id"]).json()
            if kind == "epf":
                assert inc["taxable_interest"] is None
                assert inc["exempt_interest"] is None
                assert D(inc["unknown_interest"]) == D("180000")
                assert any(
                    r["code"] == "epf_split_unknown" for r in inc["quality"]["reasons"]
                )
            else:
                assert D(inc["exempt_interest"]) == D("180000")
                assert D(inc["ppf_interest"]) == D("180000")
    finally:
        conn.close()


@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_stated_balance_lower_than_rows_makes_invested_unknown(
    tmp_path: Path, kind: str
) -> None:
    cfg, conn, inst = _provident(
        tmp_path,
        kind,
        [("CONTRIBUTION", "2024-04-10", 1000), ("VALUATION", "2025-03-31", 800)],
    )
    try:
        ledger = load_ledger(conn, as_of=TODAY)
        (h,) = [h for h in compute_holdings(ledger, pan=PAN) if h.instrument_id == inst]
        assert D(h.market_value) == D("800")
        assert h.cost_basis is None and h.cost_known is False
        assert h.xirr_pct is None
        assert inst in returns_left_out(ledger).xirr_ids
    finally:
        conn.close()


@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_matching_stated_balance_changes_nothing(
    tmp_path: Path, kind: str
) -> None:
    rows = [
        ("CONTRIBUTION", "2024-04-10", 1000, {"employee_amount": "1000", "employer_amount": "0"}),
        ("INTEREST", "2025-03-31", 500, {}),
        ("VALUATION", "2025-04-01", 1500, {}),
    ]
    cfg, conn, inst = _provident(tmp_path, kind, rows)
    try:
        with ig.client_for(cfg, conn) as client:
            h = next(
                x for x in client.get("/api/holdings").json() if x["instrument_id"] == inst
            )
            assert D(h["market_value"]) == D("1500")
            assert D(h["cost_basis"]) == D("1000")
            assert D(h["unrealized_gain"]) == D("500")
            assert h["xirr_pct"] is not None
            assert h["quality"]["state"] == "exact"
    finally:
        conn.close()


@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_interest_entered_later_does_not_explain_higher_balance(
    tmp_path: Path, kind: str
) -> None:
    cfg, conn, inst = _provident(
        tmp_path,
        kind,
        [
            ("CONTRIBUTION", "2024-04-10", 1000),
            ("VALUATION", "2025-03-30", 1500),
            ("INTEREST", "2025-03-31", 500),
        ],
    )
    try:
        ledger = load_ledger(conn, as_of=TODAY)
        (h,) = [h for h in compute_holdings(ledger, pan=PAN) if h.instrument_id == inst]
        # The stated 1500 on 30 Mar after 1000 paid in leaves 500 unexplained; the later 500
        # interest only adds to the balance (2000), it cannot pay in the old 500.
        assert D(h.market_value) == D("2000")
        assert h.cost_basis is None and h.unrealized_gain is None
        assert h.xirr_pct is None
        assert inst in returns_left_out(ledger).xirr_ids
    finally:
        conn.close()


@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_balance_only_with_later_interest_stays_unknown(
    tmp_path: Path, kind: str
) -> None:
    cfg, conn, inst = _provident(
        tmp_path,
        kind,
        [
            ("VALUATION", "2015-03-31", 100000, {}),
            ("INTEREST", "2020-03-31", 60000, {}),
            ("INTEREST", "2025-03-31", 60000, {}),
        ],
    )
    try:
        with ig.client_for(cfg, conn) as client:
            h = next(x for x in client.get("/api/holdings").json() if x["instrument_id"] == inst)
            assert D(h["market_value"]) == D("220000")
            assert h["cost_basis"] is None and h["unrealized_gain"] is None
            assert h["xirr_pct"] is None
            assert h["quality"]["state"] != "exact"
            ov = client.get("/api/overview").json()
            assert ov["total_gain"] is None
            assert "gain is ₹2.20 L" not in ov["lead_sentence"]
    finally:
        conn.close()


@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_equal_balance_after_contribution_and_interest_is_exact(
    tmp_path: Path, kind: str
) -> None:
    rows = [
        ("CONTRIBUTION", "2022-04-10", 100000,
         {"employee_amount": "100000", "employer_amount": "0"}),
        ("INTEREST", "2025-03-31", 50000, {}),
        ("VALUATION", "2025-04-01", 150000, {}),
    ]
    cfg, conn, inst = _provident(tmp_path, kind, rows)
    try:
        ledger = load_ledger(conn, as_of=TODAY)
        (h,) = [h for h in compute_holdings(ledger, pan=PAN) if h.instrument_id == inst]
        assert D(h.market_value) == D("150000")
        assert D(h.cost_basis) == D("100000")
        assert D(h.unrealized_gain) == D("50000")
        assert h.xirr_pct is not None
    finally:
        conn.close()


@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_interest_on_the_stated_day_counts_before_the_valuation(
    tmp_path: Path, kind: str
) -> None:
    cfg, conn, inst = _provident(
        tmp_path,
        kind,
        [
            ("CONTRIBUTION", "2022-04-10", 100000,
             {"employee_amount": "100000", "employer_amount": "0"}),
            ("INTEREST", "2025-03-31", 50000, {}),
            ("VALUATION", "2025-03-31", 150000, {}),
        ],
    )
    try:
        ledger = load_ledger(conn, as_of=TODAY)
        (h,) = [h for h in compute_holdings(ledger, pan=PAN) if h.instrument_id == inst]
        assert D(h.market_value) == D("150000")
        assert D(h.cost_basis) == D("100000")
        assert D(h.unrealized_gain) == D("50000")
        assert h.cost_known is True
    finally:
        conn.close()


@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_second_matching_balance_does_not_clear_earlier_mismatch(
    tmp_path: Path, kind: str
) -> None:
    cfg, conn, inst = _provident(
        tmp_path,
        kind,
        [
            ("CONTRIBUTION", "2024-04-10", 100000, {}),
            ("VALUATION", "2025-03-31", 150000, {}),
            ("CONTRIBUTION", "2025-04-10", 50000, {}),
            ("VALUATION", "2025-06-02", 150000, {}),
        ],
    )
    try:
        ledger = load_ledger(conn, as_of=TODAY)
        (h,) = [h for h in compute_holdings(ledger, pan=PAN) if h.instrument_id == inst]
        assert D(h.market_value) == D("150000")
        assert h.cost_basis is None and h.unrealized_gain is None
        assert inst in returns_left_out(ledger).xirr_ids
    finally:
        conn.close()


@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_valuation_lower_than_rows_is_unknown(tmp_path: Path, kind: str) -> None:
    cfg, conn, inst = _provident(
        tmp_path,
        kind,
        [
            ("CONTRIBUTION", "2024-04-10", 100000, {}),
            ("INTEREST", "2025-03-31", 20000, {}),
            ("VALUATION", "2025-04-01", 100000, {}),
        ],
    )
    try:
        ledger = load_ledger(conn, as_of=TODAY)
        (h,) = [h for h in compute_holdings(ledger, pan=PAN) if h.instrument_id == inst]
        assert D(h.market_value) == D("100000")
        assert h.cost_basis is None and h.unrealized_gain is None
    finally:
        conn.close()


def test_epf_full_withdrawal_ends_unknown_composition_for_new_money(
    tmp_path: Path,
) -> None:
    cfg, conn, inst = _provident(
        tmp_path,
        "epf",
        [
            ("VALUATION", "2022-03-31", 2000000, {}),
            ("WITHDRAWAL", "2023-06-01", 2000000, {}),
            (
                "CONTRIBUTION",
                "2024-04-10",
                100000,
                {"employee_amount": "50000", "employer_amount": "50000"},
            ),
            ("INTEREST", "2025-03-31", 8000, {}),
        ],
    )
    try:
        with ig.client_for(cfg, conn) as client:
            pid = client.get("/api/meta").json()["pans"][0]["pan_id"]
            inc = client.get(f"/api/income?fy=2024-25&pan_id={pid}").json()
            assert D(inc["taxable_interest"]) == D("0")
            assert D(inc["exempt_interest"]) == D("8000")
            assert D(inc["unknown_interest"]) == D("0")
            h = next(
                x for x in client.get("/api/holdings").json()
                if x["instrument_id"] == inst
            )
            assert D(h["market_value"]) == D("108000")
            assert h["cost_basis"] is None
    finally:
        conn.close()


def test_epf_zero_stated_balance_ends_unknown_composition(tmp_path: Path) -> None:
    cfg, conn, inst = _provident(
        tmp_path,
        "epf",
        [
            ("CONTRIBUTION", "2021-04-10", 70000, {}),
            ("VALUATION", "2022-03-31", 0, {}),
            (
                "CONTRIBUTION",
                "2024-04-10",
                100000,
                {"employee_amount": "50000", "employer_amount": "50000"},
            ),
            ("INTEREST", "2025-03-31", 8000, {}),
        ],
    )
    try:
        with ig.client_for(cfg, conn) as client:
            pid = client.get("/api/meta").json()["pans"][0]["pan_id"]
            inc = client.get(f"/api/income?fy=2024-25&pan_id={pid}").json()
            assert D(inc["taxable_interest"]) == D("0")
            assert D(inc["exempt_interest"]) == D("8000")
            h = next(
                x for x in client.get("/api/holdings").json()
                if x["instrument_id"] == inst
            )
            assert D(h["market_value"]) == D("108000")
    finally:
        conn.close()


def test_over_withdrawal_does_not_make_later_deposit_smaller(tmp_path: Path) -> None:
    cfg, conn, inst = _provident(
        tmp_path,
        "ppf",
        [
            ("CONTRIBUTION", "2024-04-10", 100000, {}),
            ("WITHDRAWAL", "2025-06-01", 150000, {}),
            ("CONTRIBUTION", "2025-07-01", 200000, {}),
        ],
    )
    try:
        ledger = load_ledger(conn, as_of=TODAY)
        (h,) = [h for h in compute_holdings(ledger, pan=PAN) if h.instrument_id == inst]
        assert D(h.market_value) == D("200000")
        assert h.cost_basis is None
    finally:
        conn.close()


@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_same_day_valuations_ignore_the_earlier_typo(
    tmp_path: Path, kind: str
) -> None:
    cfg, conn, inst = _provident(
        tmp_path,
        kind,
        [
            ("CONTRIBUTION", "2022-04-10", 100000,
             {"employee_amount": "50000", "employer_amount": "50000"}),
            ("VALUATION", "2024-03-31", 1000000),
            ("VALUATION", "2024-03-31", 100000),
            ("INTEREST", "2025-03-31", 8000),
        ],
    )
    try:
        with ig.client_for(cfg, conn) as client:
            h = next(
                x for x in client.get("/api/holdings").json() if x["instrument_id"] == inst
            )
            assert D(h["market_value"]) == D("108000")
            assert D(h["cost_basis"]) == D("100000")
            assert D(h["unrealized_gain"]) == D("8000")
            assert h["cost_known"] is True
            assert h["xirr_pct"] is not None
            assert h["quality"]["state"] != "unknown"
            if kind == "epf":
                pid = client.get("/api/meta").json()["pans"][0]["pan_id"]
                inc = client.get(f"/api/income?fy=2024-25&pan_id={pid}").json()
                assert D(inc["taxable_interest"]) == D("0")
                assert D(inc["exempt_interest"]) == D("8000")
                assert D(inc["unknown_interest"]) == D("0")
    finally:
        conn.close()


def test_income_api_handles_an_existing_epf_dividend_row(tmp_path: Path) -> None:
    cfg, conn, inst = _provident(
        tmp_path,
        "epf",
        [
            ("CONTRIBUTION", "2024-04-10", 50000,
             {"employee_amount": "50000", "employer_amount": "0"}),
            ("DIVIDEND", "2024-06-01", 1000),
            ("INTEREST", "2025-03-31", 4000),
        ],
    )
    try:
        with ig.client_for(cfg, conn) as client:
            pid = client.get("/api/meta").json()["pans"][0]["pan_id"]
            r = client.get(f"/api/income?fy=2024-25&pan_id={pid}")
            assert r.status_code == 200, r.text
            inc = r.json()
            assert D(inc["exempt_interest"]) == D("4000")
    finally:
        conn.close()


def test_custom_purchase_then_stated_value_keeps_cost_and_gain(tmp_path: Path) -> None:
    cfg, conn, inst = _provident(
        tmp_path,
        "custom",
        [
            ("BUY", "2024-03-01", 1000000),
            ("VALUATION", "2024-03-31", 1600000),
        ],
    )
    try:
        with ig.client_for(cfg, conn) as client:
            h = next(
                x for x in client.get("/api/holdings").json() if x["instrument_id"] == inst
            )
            assert D(h["market_value"]) == D("1600000")
            assert D(h["cost_basis"]) == D("1000000")
            assert D(h["unrealized_gain"]) == D("600000")
            assert h["cost_known"] is True
    finally:
        conn.close()


def test_custom_asset_sold_in_full_then_stated_as_zero_keeps_its_return(tmp_path: Path) -> None:
    rows = [
        ("BUY", "2023-12-20", 1000000),
        ("VALUATION", "2024-12-20", 1600000),
        ("SELL", "2025-12-20", 1600000),
    ]
    returns = []
    for name, extra in (("without", []), ("with", [("VALUATION", "2025-12-21", 0)])):
        root = tmp_path / name
        root.mkdir()
        cfg, conn, inst = _provident(root, "custom", rows + extra)
        try:
            ledger = load_ledger(conn, as_of=TODAY)
            assert inst not in returns_left_out(ledger).xirr_ids
            returns.append(portfolio_cashflows(ledger, current_value=D("0")))
        finally:
            conn.close()
    assert returns[0] == returns[1]


# ----------------------------------------------------------------------------------------------
# #177: gifts between two people inside the family view are not cash flows
# ----------------------------------------------------------------------------------------------


def _gift_world(tmp_path: Path, *, out_amount: str = "200000", in_amount: str = "100000",
                in_day: str = "2024-01-10") -> tuple[World, int]:
    w = World(tmp_path)
    inst = w.instrument()
    w.buy(w.acc_a, inst, "2023-01-10", "100", "100000")
    w.event(w.acc_a, inst, "TRANSFER_OUT", "2024-01-10", "100", out_amount)
    w.event(
        w.acc_b,
        inst,
        "TRANSFER_IN",
        in_day,
        "100",
        in_amount,
        detail={
            "cost_known": True,
            "acquired_known": True,
            "original_acq_date": "2023-01-10",
        },
    )
    w.price(inst, "2200", on=TODAY.isoformat())
    return w, inst


def test_family_xirr_and_holding_xirr_skip_gift_both_ways(tmp_path: Path) -> None:
    w, inst = _gift_world(tmp_path)
    try:
        ledger = load_ledger(w.conn, as_of=TODAY)
        flows = portfolio_cashflows(ledger, current_value=D("220000"))
        assert flows == [
            (date(2023, 1, 10), D("-100000")),
            (TODAY, D("220000")),
        ]
        assert xirr(flows).rate_pct == D("22.1")
        assert inst not in returns_left_out(ledger).xirr_ids
        with w.client() as client:
            ov = client.get("/api/overview").json()
            assert ov["xirr_pct"] == "22.1"
            fam_h = next(h for h in client.get("/api/holdings").json() if h["instrument_id"] == inst)
            assert fam_h["xirr_pct"] == "22.1"
            # Single-person views keep main's treatment.
            pan_a = w.pan_id(PAN_A)
            pan_b = w.pan_id(PAN_B)
            asha = client.get(f"/api/holdings?pan_id={pan_a}").json()
            assert asha == []
            bala = next(
                h for h in client.get(f"/api/holdings?pan_id={pan_b}").json()
                if h["instrument_id"] == inst
            )
            assert bala["xirr_pct"] == "22.1"
    finally:
        w.conn.close()


def test_outgoing_gift_without_amount_is_still_internal_when_both_in_view(
    tmp_path: Path,
) -> None:
    w, inst = _gift_world(tmp_path, out_amount="0")
    try:
        ledger = load_ledger(w.conn, as_of=TODAY)
        left = returns_left_out(ledger)
        assert inst not in left.xirr_ids and inst not in left.twr_ids
        flows = portfolio_cashflows(ledger, current_value=D("220000"))
        assert flows == [
            (date(2023, 1, 10), D("-100000")),
            (TODAY, D("220000")),
        ]
        twr = twr_and_series(ledger, date(2023, 1, 10), TODAY)
        assert twr.twr_pct is not None
    finally:
        w.conn.close()


def test_gift_to_outside_stays_main_treatment(tmp_path: Path) -> None:
    w = World(tmp_path)
    try:
        inst = w.instrument()
        w.buy(w.acc_a, inst, "2023-01-10", "100", "100000")
        w.event(w.acc_a, inst, "TRANSFER_OUT", "2024-01-10", "100", "200000")
        w.price(inst, "2200", on=TODAY.isoformat())
        ledger = load_ledger(w.conn, as_of=TODAY)
        # No other side is in view, so the outgoing transfer keeps main's treatment.
        flows = portfolio_cashflows(ledger)
        assert flows == [
            (date(2023, 1, 10), D("-100000")),
            (date(2024, 1, 10), D("200000")),
        ]
        assert xirr(flows).rate_pct == D("100.0")
    finally:
        w.conn.close()


def test_partial_gift_leaves_only_the_outside_part_as_a_flow(tmp_path: Path) -> None:
    w = World(tmp_path)
    try:
        inst = w.instrument()
        w.buy(w.acc_a, inst, "2023-01-10", "100", "100000")
        w.event(w.acc_a, inst, "TRANSFER_OUT", "2024-01-10", "100", "200000")
        w.event(
            w.acc_b, inst, "TRANSFER_IN", "2024-01-10", "60", "100000",
            detail={"cost_known": True, "acquired_known": True, "original_acq_date": "2023-01-10"},
        )
        w.price(inst, "2200", on=TODAY.isoformat())
        ledger = load_ledger(w.conn, as_of=TODAY)
        flows = portfolio_cashflows(ledger, current_value=D("60") * D("2200"))
        # 60 of the 100 units stay in the family; the other 40 leave at 40% of the stated value,
        # 80,000, and the 132,000 of units left are worth 132,000 today.
        assert flows == [
            (date(2023, 1, 10), D("-100000")),
            (date(2024, 1, 10), D("80000.00")),
            (TODAY, D("132000")),
        ]
        assert xirr(flows).rate_pct == D("34.8")
    finally:
        w.conn.close()


def test_gift_on_later_day_is_internal_and_twr_links(tmp_path: Path) -> None:
    w, inst = _gift_world(tmp_path, in_day="2024-01-12")
    try:
        for day, px in (("2023-01-10", "1000"), ("2024-01-10", "2000"), ("2024-01-12", "2000")):
            w.price(inst, px, on=day)
        ledger = load_ledger(w.conn, as_of=TODAY)
        flows = portfolio_cashflows(ledger, current_value=D("220000"))
        assert flows == [
            (date(2023, 1, 10), D("-100000")),
            (TODAY, D("220000")),
        ]
        twr = twr_and_series(ledger, date(2023, 1, 10), TODAY)
        assert twr.twr_pct is not None
        # Growth 100000 -> 220000 over the period, same as a same-day gift.
        same_w, same_inst = _gift_world(tmp_path / "same")
        try:
            for day, px in (("2023-01-10", "1000"), ("2024-01-10", "2000")):
                same_w.price(same_inst, px, on=day)
            same_twr = twr_and_series(load_ledger(same_w.conn, as_of=TODAY), date(2023, 1, 10), TODAY)
            assert twr.twr_pct == same_twr.twr_pct
        finally:
            same_w.conn.close()
    finally:
        w.conn.close()


def test_view_of_one_person_keeps_its_own_cashflows(tmp_path: Path) -> None:
    w, inst = _gift_world(tmp_path)
    try:
        ledger = load_ledger(w.conn, as_of=TODAY)
        asha_flows = portfolio_cashflows(ledger, pan=PAN_A)
        assert asha_flows == [
            (date(2023, 1, 10), D("-100000")),
            (date(2024, 1, 10), D("200000")),
        ]
        bala_flows = portfolio_cashflows(ledger, pan=PAN_B, current_value=D("220000"))
        assert bala_flows == [
            (date(2023, 1, 10), D("-100000")),
            (TODAY, D("220000")),
        ]
    finally:
        w.conn.close()


PAN_C = "WWWWW1234W"


def _add_third_person(w: World) -> int:
    with write_tx(w.conn):
        w.conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'C', 0, '2026-01-01')",
            (PAN_C,),
        )
    return w.account(PAN_C, "C1")


def _transfer_in(w: World, acc: int, inst: int, day: str, qty: str, amount: str) -> None:
    w.event(
        acc, inst, "TRANSFER_IN", day, qty, amount,
        detail={"cost_known": True, "acquired_known": True, "original_acq_date": "2023-01-10"},
    )


def _gift_prices(w: World, inst: int) -> None:
    w.price(inst, "1000", on="2023-01-10")
    w.price(inst, "2000", on="2024-01-10")
    w.price(inst, "2200", on=TODAY.isoformat())


def test_two_gifts_same_day_to_two_people_are_both_internal(tmp_path: Path) -> None:
    w = World(tmp_path)
    try:
        acc_c = _add_third_person(w)
        inst = w.instrument()
        w.buy(w.acc_a, inst, "2023-01-10", "100", "100000")
        w.event(w.acc_a, inst, "TRANSFER_OUT", "2024-01-10", "50", "100000")
        w.event(w.acc_a, inst, "TRANSFER_OUT", "2024-01-10", "50", "100000")
        _transfer_in(w, w.acc_b, inst, "2024-01-10", "50", "50000")
        _transfer_in(w, acc_c, inst, "2024-01-10", "50", "50000")
        _gift_prices(w, inst)
        ledger = load_ledger(w.conn, as_of=TODAY)
        flows = portfolio_cashflows(ledger, current_value=D("220000"))
        assert flows == [(date(2023, 1, 10), D("-100000")), (TODAY, D("220000"))]
        assert xirr(flows).rate_pct == D("22.1")
        left = returns_left_out(ledger)
        assert inst not in left.xirr_ids and inst not in left.twr_ids
        assert twr_and_series(ledger, date(2023, 1, 10), TODAY).twr_pct == D("22.1")
    finally:
        w.conn.close()


def test_two_gifts_to_one_person_same_day_and_days_apart(tmp_path: Path) -> None:
    for label, in_days in (("same", ("2024-01-10", "2024-01-10")),
                           ("apart", ("2024-01-12", "2024-01-15"))):
        w = World(tmp_path / label)
        try:
            inst = w.instrument()
            w.buy(w.acc_a, inst, "2023-01-10", "100", "100000")
            w.event(w.acc_a, inst, "TRANSFER_OUT", "2024-01-10", "100", "200000")
            for day in in_days:
                _transfer_in(w, w.acc_b, inst, day, "50", "50000")
            _gift_prices(w, inst)
            w.price(inst, "2000", on="2024-01-12")
            w.price(inst, "2000", on="2024-01-15")
            ledger = load_ledger(w.conn, as_of=TODAY)
            flows = portfolio_cashflows(ledger, current_value=D("220000"))
            assert flows == [(date(2023, 1, 10), D("-100000")), (TODAY, D("220000"))]
            assert xirr(flows).rate_pct == D("22.1")
            assert inst not in returns_left_out(ledger).xirr_ids
            assert twr_and_series(ledger, date(2023, 1, 10), TODAY).twr_pct == D("22.1")
        finally:
            w.conn.close()


def test_one_row_split_between_two_people_is_fully_internal(tmp_path: Path) -> None:
    w = World(tmp_path)
    try:
        acc_c = _add_third_person(w)
        inst = w.instrument()
        w.buy(w.acc_a, inst, "2023-01-10", "100", "100000")
        w.event(w.acc_a, inst, "TRANSFER_OUT", "2024-01-10", "100", "200000")
        _transfer_in(w, w.acc_b, inst, "2024-01-10", "60", "60000")
        _transfer_in(w, acc_c, inst, "2024-01-10", "40", "40000")
        _gift_prices(w, inst)
        ledger = load_ledger(w.conn, as_of=TODAY)
        flows = portfolio_cashflows(ledger, current_value=D("220000"))
        assert flows == [(date(2023, 1, 10), D("-100000")), (TODAY, D("220000"))]
        assert xirr(flows).rate_pct == D("22.1")
        assert twr_and_series(ledger, date(2023, 1, 10), TODAY).twr_pct == D("22.1")
    finally:
        w.conn.close()


def test_one_row_of_200_gifted_in_two_rows_keeps_both_purchase_costs(
    tmp_path: Path,
) -> None:
    w = World(tmp_path)
    try:
        acc_c = _add_third_person(w)
        inst = w.instrument()
        w.buy(w.acc_a, inst, "2023-01-10", "100", "100000")
        w.buy(w.acc_a, inst, "2023-06-10", "100", "150000")
        w.event(w.acc_a, inst, "TRANSFER_OUT", "2024-01-10", "200", "400000")
        _transfer_in(w, w.acc_b, inst, "2024-01-10", "100", "100000")
        _transfer_in(w, acc_c, inst, "2024-01-10", "100", "150000")
        _gift_prices(w, inst)
        ledger = load_ledger(w.conn, as_of=TODAY)
        flows = portfolio_cashflows(ledger, current_value=D("440000"))
        assert flows == [
            (date(2023, 1, 10), D("-100000")),
            (date(2023, 6, 10), D("-150000")),
            (TODAY, D("440000")),
        ]
        assert xirr(flows).rate_pct == D("16.5")
    finally:
        w.conn.close()


def test_gift_passed_on_to_a_third_member_is_internal(tmp_path: Path) -> None:
    w = World(tmp_path)
    try:
        acc_c = _add_third_person(w)
        inst = w.instrument()
        w.buy(w.acc_a, inst, "2023-01-10", "100", "100000")
        w.event(w.acc_a, inst, "TRANSFER_OUT", "2024-01-10", "100", "200000")
        _transfer_in(w, w.acc_b, inst, "2024-01-10", "100", "100000")
        w.event(w.acc_b, inst, "TRANSFER_OUT", "2024-01-10", "100", "200000")
        _transfer_in(w, acc_c, inst, "2024-01-10", "100", "100000")
        _gift_prices(w, inst)
        ledger = load_ledger(w.conn, as_of=TODAY)
        flows = portfolio_cashflows(ledger, current_value=D("220000"))
        assert flows == [(date(2023, 1, 10), D("-100000")), (TODAY, D("220000"))]
        assert xirr(flows).rate_pct == D("22.1")
        assert inst not in returns_left_out(ledger).xirr_ids
    finally:
        w.conn.close()


def test_credit_four_days_after_and_one_day_before_still_match(tmp_path: Path) -> None:
    for label, in_day in (("after4", "2024-01-14"), ("before1", "2024-01-09")):
        w = World(tmp_path / label)
        try:
            inst = w.instrument()
            w.buy(w.acc_a, inst, "2023-01-10", "100", "100000")
            w.event(w.acc_a, inst, "TRANSFER_OUT", "2024-01-10", "100", "200000")
            _transfer_in(w, w.acc_b, inst, in_day, "100", "100000")
            _gift_prices(w, inst)
            ledger = load_ledger(w.conn, as_of=TODAY)
            flows = portfolio_cashflows(ledger, current_value=D("220000"))
            assert flows == [(date(2023, 1, 10), D("-100000")), (TODAY, D("220000"))]
            assert xirr(flows).rate_pct == D("22.1")
        finally:
            w.conn.close()


def test_matched_own_move_is_not_used_up_as_a_gift(tmp_path: Path) -> None:
    w = World(tmp_path)
    try:
        own_second = w.account(PAN_A, "A2")
        inst = w.instrument()
        w.buy(w.acc_a, inst, "2023-01-10", "200", "200000")
        # A matched own move (Jan 8-9) and a gift to Bala (Jan 10) on the same share.
        w.event(w.acc_a, inst, "TRANSFER_OUT", "2024-01-08", "100", "0")
        w.event(
            own_second, inst, "TRANSFER_IN", "2024-01-09", "100", "0",
            detail={"cost_known": True, "acquired_known": True, "original_acq_date": "2023-01-10"},
        )
        w.event(w.acc_a, inst, "TRANSFER_OUT", "2024-01-10", "100", "200000")
        _transfer_in(w, w.acc_b, inst, "2024-01-10", "100", "100000")
        _gift_prices(w, inst)
        ledger = load_ledger(w.conn, as_of=TODAY)
        match = family_gift_match(ledger, TODAY)
        assert not match.ambiguous_instruments
        flows = portfolio_cashflows(ledger, current_value=D("440000"))
        assert flows == [(date(2023, 1, 10), D("-200000")), (TODAY, D("440000"))]
        assert xirr(flows).rate_pct == D("22.1")
        left = returns_left_out(ledger)
        assert inst not in left.xirr_ids and inst not in left.twr_ids
    finally:
        w.conn.close()


def test_gift_back_and_receiver_sale_stay_consistent(tmp_path: Path) -> None:
    w = World(tmp_path)
    try:
        inst = w.instrument()
        w.buy(w.acc_a, inst, "2023-01-10", "100", "100000")
        w.event(w.acc_a, inst, "TRANSFER_OUT", "2024-01-10", "100", "200000")
        _transfer_in(w, w.acc_b, inst, "2024-01-10", "100", "100000")
        w.event(w.acc_b, inst, "TRANSFER_OUT", "2024-06-10", "100", "220000")
        _transfer_in(w, w.acc_a, inst, "2024-06-10", "100", "100000")
        w.event(w.acc_a, inst, "SELL", "2025-01-10", "40", "100000")
        w.price(inst, "1000", on="2023-01-10")
        w.price(inst, "2000", on="2024-01-10")
        w.price(inst, "2200", on="2024-06-10")
        w.price(inst, "2500", on="2025-01-10")
        w.price(inst, "2200", on=TODAY.isoformat())
        ledger = load_ledger(w.conn, as_of=TODAY)
        flows = portfolio_cashflows(ledger, current_value=D("60") * D("2200"))
        # Purchase and final sale proceeds plus remaining value; both gifts and the sale are
        # external only at the real sale.
        assert flows == [
            (date(2023, 1, 10), D("-100000")),
            (date(2025, 1, 10), D("100000")),
            (TODAY, D("132000")),
        ]
        assert inst not in returns_left_out(ledger).xirr_ids
        assert family_gift_match(ledger, TODAY).ambiguous_instruments == frozenset()
    finally:
        w.conn.close()


def test_several_debits_and_credits_with_unequal_totals_are_unclear(
    tmp_path: Path,
) -> None:
    w = World(tmp_path)
    try:
        acc_c = _add_third_person(w)
        inst = w.instrument()
        w.buy(w.acc_a, inst, "2025-01-10", "200", "200000")
        w.event(w.acc_a, inst, "TRANSFER_OUT", "2026-03-10", "120", "240000")
        w.event(w.acc_b, inst, "TRANSFER_OUT", "2026-03-10", "80", "160000")
        _transfer_in(w, w.acc_b, inst, "2026-03-10", "100", "100000")
        _transfer_in(w, acc_c, inst, "2026-03-10", "70", "70000")
        w.price(inst, "2200", on=TODAY.isoformat())
        ledger = load_ledger(w.conn, as_of=TODAY)
        left = returns_left_out(ledger)
        assert inst in left.xirr_ids and inst in left.twr_ids
        assert "gift_match_ambiguous" in left.reasons[inst]
        match = family_gift_match(ledger, TODAY)
        assert inst in match.ambiguous_instruments
        assert len(match.unclear_event_ids) == 4
        with w.client() as client:
            h = next(x for x in client.get("/api/holdings").json() if x["instrument_id"] == inst)
            assert h["quality"]["state"] != "exact"
            ov = client.get("/api/overview").json()
            month = next(m for m in ov["monthly_cashflows"] if m["month_key"] == "2026-03")
            assert month["unclear"] is True
            assert "could not be matched" in (month["note"] or "")
            assert (month["inflow"], month["outflow"]) == ("0.00", "0.00")
    finally:
        w.conn.close()


# ----------------------------------------------------------------------------------------------
# #175 extra checks: family totals incomplete, two balances, earlier date, interest before/after,
# net worth history, MCP and exports
# ----------------------------------------------------------------------------------------------


def _add_pan(conn, pan: str, label: str, primary: int = 0) -> None:
    if conn.execute("SELECT 1 FROM pans WHERE pan = ?", (pan,)).fetchone() is None:
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, ?, ?, '2026-01-01')",
            (pan, label, primary),
        )


def _add_provident(
    conn, *, pan: str, kind: str, ext: str, rows: list[tuple]
) -> int:
    acc = conn.execute(
        "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
        "VALUES (?, 'Made up', ?, ?, '2026-01-01')",
        (kind, ext, pan),
    ).lastrowid
    inst = conn.execute(
        "INSERT INTO instruments (kind, name, metadata) VALUES (?, 'Provident fund', '{}')",
        (kind,),
    ).lastrowid
    for n, row in enumerate(rows):
        event_type, day, amount = row[:3]
        detail = row[3] if len(row) > 3 else {}
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
            "quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
            "VALUES (?, ?, ?, ?, '1', ?, ?, '0', 'manual', ?, ?, '2026-01-01')",
            (event_type, acc, inst, day, str(amount), str(amount),
             f"{ext}-{n}", json.dumps(detail)),
        )
    return int(inst)


def test_family_totals_are_incomplete_with_one_unexplained_provident_account(
    tmp_path: Path,
) -> None:
    cfg, conn = ig.setup(tmp_path / "fam")
    other = "QQQQQ1111Q"
    with write_tx(conn):
        _add_pan(conn, PAN, "Me", 1)
        _add_pan(conn, other, "Spouse", 0)
        unknown_inst = _add_provident(
            conn, pan=PAN, kind="epf", ext="EPF-1",
            rows=[("VALUATION", "2024-03-31", 2000000)],
        )
        known_inst = _add_provident(
            conn, pan=other, kind="ppf", ext="PPF-1",
            rows=[
                ("CONTRIBUTION", "2024-04-10", 1000),
                ("INTEREST", "2025-03-31", 500),
                ("VALUATION", "2025-04-01", 1500),
            ],
        )
    try:
        with ig.client_for(cfg, conn) as client:
            unknown = next(
                h for h in client.get("/api/holdings").json()
                if h["instrument_id"] == unknown_inst
            )
            assert unknown["cost_basis"] is None
            assert "provident_invested_unknown" in unknown["quality_reasons"]
            ov = client.get("/api/overview").json()
            assert D(ov["net_worth"]) == D("2001500")
            assert D(ov["total_invested"]) == D("1000")
            assert D(ov["total_gain"]) == D("500")
            assert ov["invested_quality"]["state"] == "incomplete"
            assert ov["gain_quality"]["state"] == "incomplete"
            assert ov["xirr_quality"]["state"] == "incomplete"
            assert ov["xirr_pct"] is not None  # the remaining known account alone
            assert ov["xirr_excluded_count"] == 1
            assert "left out of invested, gain and XIRR" in ov["lead_sentence"]
            # Single person views: the known account alone is exact.
            other_pid = next(
                p["pan_id"] for p in client.get("/api/meta").json()["pans"] if p["pan"] == other
            )
            known = next(
                h for h in client.get(f"/api/holdings?pan_id={other_pid}").json()
                if h["instrument_id"] == known_inst
            )
            assert known["quality"]["state"] == "exact"
        # Net worth history shows the stated balance even though returns are unknown.
        ledger = load_ledger(conn, as_of=TODAY)
        twr = twr_and_series(ledger, date(2024, 4, 1), TODAY)
        assert twr.twr_pct is not None  # the known account alone
        assert twr.points and twr.points[-1].portfolio_value == D("2001500.00")
    finally:
        conn.close()


@pytest.mark.parametrize("kind", ["epf", "ppf"])
def test_two_stated_balances_and_later_earlier_date_and_interest(
    tmp_path: Path, kind: str
) -> None:
    # First valuation matches, later one does not; inserted out of date order.
    cfg, conn, inst = _provident(
        tmp_path / "two",
        kind,
        [
            ("VALUATION", "2025-06-02", 1500, {}),
            ("CONTRIBUTION", "2024-04-10", 1000, {}),
            ("INTEREST", "2025-03-31", 200, {}),
            ("VALUATION", "2025-03-31", 1000, {}),
            ("CONTRIBUTION", "2025-07-01", 100, {}),
        ],
    )
    try:
        ledger = load_ledger(conn, as_of=TODAY)
        (h,) = [h for h in compute_holdings(ledger, pan=PAN) if h.instrument_id == inst]
        # The last stated balance is 1500 on 2 Jun, after rows of 1000 + 200; it leaves 300
        # unexplained, and the later 100 contribution counts from it: 1500 + 100 = 1600.
        assert D(h.market_value) == D("1600")
        assert h.cost_basis is None and h.cost_known is False
        assert inst in returns_left_out(ledger).xirr_ids
    finally:
        conn.close()

    # A stated balance equal to rows before it is known; interest before it counts in the rows.
    cfg2, conn2, inst2 = _provident(
        tmp_path / "explained",
        kind,
        [
            ("CONTRIBUTION", "2024-04-10", 1000, {}),
            ("INTEREST", "2025-03-31", 200, {}),
            ("VALUATION", "2025-04-01", 1200, {}),
            ("INTEREST", "2025-04-02", 300, {}),
        ],
    )
    try:
        ledger = load_ledger(conn2, as_of=TODAY)
        (h,) = [h for h in compute_holdings(ledger, pan=PAN) if h.instrument_id == inst2]
        assert D(h.market_value) == D("1500")
        assert D(h.cost_basis) == D("1000")
        assert h.cost_known is True
    finally:
        conn2.close()


def test_epf_case_three_income_csv_reports_unknown_interest(tmp_path: Path) -> None:
    cfg, conn, inst = _provident(
        tmp_path,
        "epf",
        [
            ("VALUATION", "2024-03-31", 2000000, {}),
            ("CONTRIBUTION", "2024-09-30", 400000,
             {"employee_amount": "300000", "employer_amount": "100000"}),
            ("INTEREST", "2025-03-31", 180000, {}),
        ],
    )
    try:
        with ig.client_for(cfg, conn) as client:
            pid = client.get("/api/meta").json()["pans"][0]["pan_id"]
            csv_text = client.get(f"/api/income.csv?fy=2024-25&pan_id={pid}").text
            assert "180000.00" in csv_text
            assert "unknown" in csv_text
            inc = client.get(f"/api/income?fy=2024-25&pan_id={pid}").json()
            assert inc["unknown_interest"] == "180000.00"
    finally:
        conn.close()


def test_epf_pre_2021_stated_balance_is_all_non_taxable(tmp_path: Path) -> None:
    cfg, conn, inst = _provident(
        tmp_path,
        "epf",
        [
            ("VALUATION", "2020-03-31", 500000, {}),
            ("INTEREST", "2025-03-31", 35000, {}),
        ],
    )
    try:
        with ig.client_for(cfg, conn) as client:
            pid = client.get("/api/meta").json()["pans"][0]["pan_id"]
            inc = client.get(f"/api/income?fy=2024-25&pan_id={pid}").json()
            assert D(inc["exempt_interest"]) == D("35000")
            assert D(inc["taxable_interest"]) == D("0")
            assert inc["quality"]["state"] == "exact"
            # The value is still known, while the unexplained excess leaves invested unknown.
            h = next(
                x for x in client.get("/api/holdings").json() if x["instrument_id"] == inst
            )
            assert D(h["market_value"]) == D("535000")
            assert h["cost_basis"] is None
    finally:
        conn.close()
