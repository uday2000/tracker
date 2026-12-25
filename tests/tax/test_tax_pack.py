"""The year-end tax pack (issue #39).

All PANs, names and statements here are made up (the repo's allow-listed sample PANs).
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.analytics.income import compute_income
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ledger.engine import indian_fy, load_ledger
from chavanni.core.secrets import mask_pan
from chavanni.core.seed_demo import seed_demo_data
from chavanni.core.tax.gains import realized_gains
from chavanni.core.tax.pack import (
    PACK_FILES,
    build_tax_pack,
    tax_pack_filename,
)
from chavanni.core.tax.rules import RULES_DISCLAIMER
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name
from tests.tax.test_tax_cases import (
    _case_fys,
    _plain_unit,
    _section,
    fixture_files,
    load_case,
    load_case_file,
)

FIXED = datetime(2026, 12, 18, 6, 0, tzinfo=UTC)
PAN_A = "ABCDE1234F"
PAN_B = "FGHIJ5678K"


@pytest.fixture(autouse=True)
def _pin_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "now_utc", lambda: FIXED)


def _csv_parts(text: str) -> tuple[list[str], list[dict[str, str]]]:
    rows = list(csv.reader(io.StringIO(text)))
    header = rows[0]
    data = [
        dict(zip(header, row, strict=True))
        for row in rows[1:]
        if row and not row[0].startswith("#")
    ]
    return header, data


def _totals(text: str) -> dict[str, dict[str, str]]:
    _header, rows = _csv_parts(text)
    return {row["Figure"]: row for row in rows if row.get("Figure")}


def _open_zip(data: bytes) -> zipfile.ZipFile:
    zf = zipfile.ZipFile(io.BytesIO(data))
    assert set(zf.namelist()) == set(PACK_FILES)
    assert all(name.isascii() for name in zf.namelist())
    return zf


def _check_common_files(zf: zipfile.ZipFile, *, incomplete: bool) -> None:
    for name in PACK_FILES:
        text = zf.read(name).decode("utf-8")
        lines = text.rstrip("\n").splitlines()
        if name.endswith(".csv"):
            assert lines[-1] == f"# {RULES_DISCLAIMER}", (name, lines[-2:])
            assert lines[-2].startswith("# Status:")
            assert ("Incomplete" in lines[-2]) == incomplete, (name, lines[-2])
            assert "# Unverified rules this file relies on:" in text, name
        else:
            assert RULES_DISCLAIMER in text
            assert "<script" not in text.lower()
            assert "http://" not in text and "https://" not in text
            assert "<link" not in text.lower()
            assert "Incomplete" in text if incomplete else "Complete" in text


def _pack_for_loaded(loaded, fy: str, pan: str):
    gains = realized_gains(loaded.ledger, fy, pan, replay=loaded.replay)
    income = compute_income(loaded.ledger, fy, pan=pan, replay=loaded.replay)
    return build_tax_pack(ledger=loaded.ledger, gains=gains, income=income)


def _pack_for_case(path: Path, tmp_path: Path):
    case = load_case_file(path)
    return case, load_case(case, tmp_path / path.stem)


# ----------------------------------------------------------------------------------------------
# Totals match the Tax page API for every demo PAN and every year with data
# ----------------------------------------------------------------------------------------------


def test_pack_totals_match_tax_api_for_all_demo_pans_and_all_years_with_data(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    session = create_session(conn, scope="full")
    event_dates = [
        str(r["trade_date"])
        for r in conn.execute(
            "SELECT trade_date FROM ledger_events WHERE event_type != 'REVERSAL'"
        )
    ]
    conn.close()
    data_fys = sorted(
        {indian_fy(date.fromisoformat(d)) for d in event_dates},
        reverse=True,
    )
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), session.session_id)
    meta = client.get("/api/meta").json()
    pans = {p["pan"]: p for p in meta["pans"]}
    assert set(pans) == {PAN_A, PAN_B}
    # Every year with data that the Tax page can pick.
    years = [fy for fy in data_fys if fy in meta["available_fys"]]
    assert years and "2026-27" in years

    for pan, pan_info in pans.items():
        for fy in years:
            pid = pan_info["pan_id"]
            gains_resp = client.get(f"/api/gains?fy={fy}&pan_id={pid}")
            income_resp = client.get(f"/api/income?fy={fy}&pan_id={pid}")
            pack_resp = client.get(f"/api/tax-pack.zip?fy={fy}&pan_id={pid}")
            assert gains_resp.status_code == 200, gains_resp.text
            assert income_resp.status_code == 200, income_resp.text
            assert pack_resp.status_code == 200, pack_resp.text
            assert pack_resp.headers["content-type"].startswith("application/zip")
            assert pack_resp.headers["cache-control"] == "no-store"
            disp = pack_resp.headers["content-disposition"]
            assert disp.startswith('attachment; filename="chavanni-tax-pack-')
            assert pan not in disp
            assert pan[-4:] in disp
            assert disp.isascii()

            gains = gains_resp.json()
            income = income_resp.json()
            zf = _open_zip(pack_resp.content)
            incomplete = not gains["tax_pack_complete"]
            _check_common_files(zf, incomplete=incomplete)
            summary = zf.read("summary.html").decode("utf-8")
            assert mask_pan(pan) in summary
            assert pan not in summary
            assert "FY " + fy in summary
            assert "2026-12-18 11:30:00 IST" in summary
            assert gains["tax_pack_missing_count"] > 0 if incomplete else gains["tax_pack_missing_count"] == 0
            # Every printed page/section carries the status line.
            for chunk in summary.split('<section class="sheet">')[1:]:
                assert ("Incomplete" in chunk) if incomplete else ("Complete" in chunk)

            totals = _totals(zf.read("tax_totals.csv").decode("utf-8"))
            expected_pairs = {
                "stcg_111a_gain": gains["stcg_111a_gain"],
                "stcg_slab_gain": gains["stcg_slab_gain"],
                "ltcg_112a_gain": gains["ltcg_112a_gain"],
                "ltcg_112_gain": gains["ltcg_112_gain"],
                "exempt_gain": gains["exempt_gain"],
                "ltcg_112a_exemption_limit": gains["ltcg_112a_exemption_limit"],
                "ltcg_112a_exemption_used": gains["ltcg_112a_exemption_used"],
                "ltcg_112a_exemption_left": gains["ltcg_112a_exemption_left"],
                "ltcg_112a_taxable": gains["ltcg_112a_taxable"],
                "ltcg_112a_headroom": gains["ltcg_112a_headroom"],
                "estimated_stcg_111a_tax": gains["estimated_stcg_111a_tax"],
                "estimated_ltcg_112a_tax": gains["estimated_ltcg_112a_tax"],
                "estimated_ltcg_112_tax": gains["estimated_ltcg_112_tax"],
                "estimated_total_tax": gains["estimated_total_tax"],
                "speculative_gain": gains["speculative_gain"],
                "total_income": income["total_income"],
                "taxable_dividend": income["taxable_dividend"],
                "exempt_dividend": income["exempt_dividend"],
                "total_dividend": income["total_dividend"],
                "taxable_interest": income["taxable_interest"],
                "exempt_interest": income["exempt_interest"],
                "gross_interest": income["gross_interest"],
                "unknown_interest": income["unknown_interest"],
                "dividend_115bbda_taxable": income["dividend_115bbda_taxable"],
                "epf_taxable_interest": income["epf_taxable_interest"],
                "epf_exempt_interest": income["epf_exempt_interest"],
                "epf_unknown_interest": income["epf_unknown_interest"],
                "sgb_interest": income["sgb_interest"],
                "ppf_interest": income["ppf_interest"],
                "other_interest": income["other_interest"],
            }
            unknown_figures = set(gains["unknown_figures"])
            for figure, api_value in expected_pairs.items():
                cell = totals[figure]["Amount"]
                expected_cell = (
                    "unknown"
                    if api_value is None or figure in unknown_figures
                    else api_value
                )
                assert cell == expected_cell, (
                    pan,
                    fy,
                    figure,
                    cell,
                    expected_cell,
                    api_value,
                    sorted(unknown_figures),
                )
            count_pairs = {
                "speculative_rows_count": gains["speculative_rows_count"],
                "excluded_sales_count": gains["excluded_sales_count"],
                "guessed_class_count": gains["guessed_class_count"],
            }
            for figure, api_value in count_pairs.items():
                assert totals[figure]["Count"] == str(api_value), (pan, fy, figure)
            # Every total the Tax page computes is in the pack's own report object (no double sum).
            assert Decimal(gains["estimated_total_tax"]) == (
                Decimal(gains["estimated_stcg_111a_tax"])
                + Decimal(gains["estimated_ltcg_112a_tax"])
                + Decimal(gains["estimated_ltcg_112_tax"])
            )

            # Period rows match the API.
            _h, quarters = _csv_parts(zf.read("dividends_by_quarter.csv").decode("utf-8"))
            period_totals = {
                q["Period"]: q for q in quarters if q["Row Type"] == "period_total"
            }
            for q in income["dividend_quarters"]:
                row = period_totals[q["label"]]
                assert row["Taxable Dividends"] == q["taxable_dividend"]
                assert row["Exempt Dividends"] == q["exempt_dividend"]
                assert row["Total Dividends"] == q["total_dividend"]
                assert row["Period Start"] == q["start_date"]
                assert row["Period End"] == q["end_date"]
            dividend_csv_text = zf.read("dividends_by_quarter.csv").decode("utf-8")
            assert "Form ITR-2, Schedule OS item 10" in dividend_csv_text

            # Per-sale rows match the API rows, including provenance columns.
            _h, cap = _csv_parts(zf.read("capital_gains.csv").decode("utf-8"))
            api_rows = {
                (str(r["sell_event_id"]), str(r["lot_id"])): r for r in gains["rows"]
            }
            assert len(cap) == len(gains["rows"])
            for row in cap:
                api_row = api_rows[(row["Sell Event ID"], row["Lot ID"])]
                assert row["Gain"] == api_row["gain"]
                assert row["Cost of Acquisition"] == api_row["cost_of_acquisition"]
                assert row["Sale Consideration"] == api_row["sale_consideration"]
                assert Decimal(row["Units"]) == Decimal(api_row["units"])
                assert row["Cost Source"] == api_row["cost_source"]
                assert row["Rule Version"] == api_row["rule_version"]
                assert row["Assumptions"] == " | ".join(api_row["assumptions"])
                assert row["Rule IDs"] == "; ".join(api_row["rule_ids"])
                assert row["Rule Evidence"] == (api_row["rule_evidence"] or "")

            _h, left = _csv_parts(zf.read("sales_left_out.csv").decode("utf-8"))
            api_left = gains["incomplete_rows"]
            assert len(left) == len(api_left)
            for row, api_row in zip(left, api_left, strict=True):
                assert row["Sell Event ID"] == str(api_row["sell_event_id"])
                assert row["Instrument"] == api_row["instrument_name"]
                assert row["Status"] == {
                    "needs_earlier_purchase": "Needs earlier purchase",
                    "needs_sale_price": "Needs sale price",
                    "needs_cost": "Needs cost",
                    "needs_purchase_date": "Needs purchase date",
                    "needs_cost_and_purchase_date": "Needs cost and purchase date",
                    "needs_sgb_details": "Needs SGB details",
                    "needs_sgb_details_and_cost": "Needs cost and SGB details",
                }.get(api_row["status"], api_row["status"])
                assert row["Gain"] == "unknown"
                assert row["Cost Source"] == api_row["cost_source"]

            _h, spec = _csv_parts(zf.read("same_day_trades.csv").decode("utf-8"))
            assert len(spec) == len(gains["speculative_rows"])
            for row, api_row in zip(spec, gains["speculative_rows"], strict=True):
                assert row["Sell Event ID"] == str(api_row["sell_event_id"])
                assert row["Gain"] == api_row["gain"]

            _h, income_rows = _csv_parts(zf.read("other_income.csv").decode("utf-8"))
            events = {row["Event ID"]: row for row in income_rows if row["Row Type"] == "event"}
            assert set(events) == {str(e["event_id"]) for e in income["events"]}
            for api_event in income["events"]:
                row = events[str(api_event["event_id"])]
                assert row["Amount"] == api_event["amount"]
                assert row["Taxable Amount"] == (
                    "unknown" if api_event["taxable_amount"] is None else api_event["taxable_amount"]
                )
                assert row["Exempt Amount"] == (
                    "unknown" if api_event["exempt_amount"] is None else api_event["exempt_amount"]
                )
                assert row["Rule Version"] == api_event["rule_version"]
                assert row["Cost Source"] == "not applicable (income)"
                assert row["Assumptions"] == " | ".join(api_event["assumptions"])


# ----------------------------------------------------------------------------------------------
# The 33 agreed examples: pack rows and totals match their expected figures
# ----------------------------------------------------------------------------------------------


_TOTAL_MAP = {
    "ltcg_112a": "ltcg_112a_gain",
    "stcg_111a": "stcg_111a_gain",
    "ltcg_112": "ltcg_112_gain",
    "slab_gains": "stcg_slab_gain",
    "speculative": "speculative_gain",
    "exemption_used": "ltcg_112a_exemption_used",
    "exemption_left": "ltcg_112a_exemption_left",
    "estimated_tax": "estimated_total_tax",
    "exempt_dividend": "exempt_dividend",
    "taxable_dividend": "taxable_dividend",
    "epf_taxable_interest": "epf_taxable_interest",
    "epf_exempt_interest": "epf_exempt_interest",
}


def _assert_expected_totals(
    pack_totals: dict[str, dict[str, str]],
    expected: dict[str, object],
    where: str,
) -> None:
    for key, expected_value in expected.items():
        if key not in _TOTAL_MAP:
            continue
        figure = _TOTAL_MAP[key]
        row = pack_totals[figure]
        assert row["Amount"] == expected_value, (where, key, row, expected_value)


def test_pack_matches_the_33_tax_examples(tmp_path: Path) -> None:
    files = fixture_files()
    assert len(files) >= 33
    for path in files:
        case, loaded = _pack_for_case(path, tmp_path)
        try:
            fys = _case_fys(case)
            people = [str(p["pan"]).upper() for p in case["inputs"]["people"]]
            packs: dict[tuple[str, str], dict[str, dict[str, str]]] = {}
            zf_by_key: dict[tuple[str, str], zipfile.ZipFile] = {}
            for fy in fys:
                for pan in people:
                    result = _pack_for_loaded(loaded, fy, pan)
                    zf = _open_zip(result.zip_bytes)
                    zf_by_key[(pan, fy)] = zf
                    _check_common_files(zf, incomplete=not result.complete)
                    packs[(pan, fy)] = _totals(zf.read("tax_totals.csv").decode("utf-8"))

                    # Expected rows for this PAN/FY, matched by sale transaction and units.
                    expected_rows = case.get("expected", {}).get("rows", [])
                    event_account_pan = {
                        ev.id: loaded.ledger.accounts[ev.account_id].owner_pan
                        for ev in loaded.ledger.events
                    }
                    expected_for_fy = [
                        r
                        for r in expected_rows
                        if event_account_pan.get(loaded.tx_to_event[str(r["sale"])]) == pan
                    ]
                    # Rows belong to the case's financial year(s); compare on the first FY only
                    # when the fixture spans several years with income-only expectations.
                    if len(fys) > 1 and fy != fys[0] and case["inputs"].get("transactions"):
                        expected_for_fy = []
                    realized = _csv_parts(zf.read("capital_gains.csv").decode("utf-8"))[1]
                    speculative = _csv_parts(zf.read("same_day_trades.csv").decode("utf-8"))[1]
                    left_out = _csv_parts(zf.read("sales_left_out.csv").decode("utf-8"))[1]
                    for expected_row in expected_for_fy:
                        sale_id = loaded.tx_to_event[str(expected_row["sale"])]
                        units = _plain_unit(Decimal(str(expected_row["units"])))
                        candidates: list[dict[str, str]] = []
                        if expected_row["term"] == "SPECULATIVE":
                            candidates = [
                                r
                                for r in speculative
                                if r["Sell Event ID"] == str(sale_id)
                                and _plain_unit(Decimal(r["Units"])) == units
                            ]
                        elif expected_row.get("gain") is None:
                            candidates = [
                                r
                                for r in left_out
                                if r["Sell Event ID"] == str(sale_id)
                                and _plain_unit(Decimal(r["Units"])) == units
                            ]
                        else:
                            candidates = [
                                r
                                for r in realized
                                if r["Sell Event ID"] == str(sale_id)
                                and _plain_unit(Decimal(r["Units"])) == units
                            ]
                        assert candidates, (case["id"], fy, pan, expected_row)
                        row = candidates[0]
                        if expected_row["term"] == "SPECULATIVE":
                            net_sale = Decimal(row["Sale Amount"]) - Decimal(row["Sale Fees"])
                            assert net_sale == Decimal(str(expected_row["sale_amount"]))
                            assert row["Gain"] == expected_row["gain"]
                        elif expected_row.get("gain") is None:
                            assert row["Gain"] == "unknown"
                            assert row["Term"] == (
                                "unknown" if expected_row["term"] == "UNKNOWN" else expected_row["term"]
                            )
                            assert row["Sale Consideration"] == (
                                "unknown" if expected_row.get("sale_amount") is None else expected_row["sale_amount"]
                            ) or (
                                expected_row.get("sale_amount") is not None
                                and Decimal(row["Sale Consideration"]) - Decimal(row["Transfer Expenses"])
                                == Decimal(str(expected_row["sale_amount"]))
                            )
                            assert row["Actual Cost"] == (
                                "unknown" if expected_row.get("cost") is None else expected_row["cost"]
                            )
                            assert row["Acquisition Date"] == (
                                "unknown" if expected_row.get("acquired") is None else expected_row["acquired"]
                            )
                        else:
                            assert row["Term"] == expected_row["term"]
                            assert _section(row["Section"]) == _section(expected_row["section"])
                            assert Decimal(row["Cost of Acquisition"]) == Decimal(str(expected_row["cost"]))
                            assert Decimal(row["Gain"]) == Decimal(str(expected_row["gain"]))
                            assert row["Tax Rate %"] == (
                                "not applicable" if expected_row["rate_percent"] is None else expected_row["rate_percent"]
                            )
                            if expected_row.get("sale_amount") is not None:
                                net_sale = Decimal(row["Sale Consideration"]) - Decimal(
                                    row["Transfer Expenses"]
                                )
                                assert net_sale == Decimal(str(expected_row["sale_amount"]))
                            assert row["Rule Evidence"] == {
                                "Verified": "verified",
                                "Supported": "supported",
                                "Unverified": "unverified",
                            }.get(str(expected_row["evidence"]), str(expected_row["evidence"]))
                            assert row["Cost Source"]
                            assert row["Rule Version"]
                            assert "Assumptions" in row
            # Case-level expected totals.
            expected_totals = case.get("expected", {}).get("totals", {})
            flat = {
                k: v
                for k, v in expected_totals.items()
                if k not in ("by_pan", "by_financial_year")
            }
            if flat:
                first_fy = fys[0]
                if "by_pan" in expected_totals or len(fys) > 1:
                    # Multi-PAN or multi-year flat totals are combinations of the individual
                    # packs, which are one PAN and one FY each.
                    keys = [(pan, fy) for fy in fys for pan in people]
                    summed = {
                        figure: {
                            "Amount": f"{sum((Decimal(packs[key][figure]['Amount']) for key in keys), Decimal('0.00')):.2f}"
                        }
                        for figure in set(_TOTAL_MAP.values())
                    }
                    _assert_expected_totals(summed, flat, f"{case['id']} totals")
                else:
                    _assert_expected_totals(
                        packs[(people[0], first_fy)],
                        flat,
                        f"{case['id']} totals",
                    )
            if "by_pan" in expected_totals:
                for pan, entry in expected_totals["by_pan"].items():
                    _assert_expected_totals(
                        packs[(pan, fys[0])],
                        entry,
                        f"{case['id']} by_pan {pan}",
                    )
            if "by_financial_year" in expected_totals:
                for fy, entry in expected_totals["by_financial_year"].items():
                    _assert_expected_totals(
                        packs[(people[0], fy)],
                        entry,
                        f"{case['id']} by_financial_year {fy}",
                    )
        finally:
            loaded.conn.close()


# ----------------------------------------------------------------------------------------------
# Missing gaps, edge cases and safe output
# ----------------------------------------------------------------------------------------------


def test_unknown_cost_and_unmatched_sale_pack_is_incomplete_and_names_each_sale(tmp_path: Path) -> None:
    case, loaded = _pack_for_case(
        Path(__file__).resolve().parents[1] / "fixtures" / "tax_cases" / "unknown-cost-and-sale-without-purchase.json",
        tmp_path,
    )
    try:
        result = _pack_for_loaded(loaded, case["financial_year"], PAN_A)
    finally:
        loaded.conn.close()
    assert not result.complete
    assert result.missing_count == 2
    assert [m.instrument_name for m in result.missing] == [
        "Unknown Cost Holdings Ltd",
        "No Purchase Records Ltd",
    ]
    zf = _open_zip(result.zip_bytes)
    _check_common_files(zf, incomplete=True)
    summary = zf.read("summary.html").decode("utf-8")
    assert "Incomplete" in summary
    assert "Unknown Cost Holdings Ltd" in summary
    assert "2024-08-01" in summary
    assert "50.0000 units" in summary
    assert "No Purchase Records Ltd" in summary
    assert "Enter the cost of acquisition" in summary
    assert "Add the earlier purchase on record" in summary
    assert "2 things missing" in summary
    _header, left = _csv_parts(zf.read("sales_left_out.csv").decode("utf-8"))
    assert len(left) == 2
    assert {r["Status"] for r in left} == {"Needs cost", "Needs earlier purchase"}
    assert all(r["Gain"] == "unknown" for r in left)
    assert any("cost_unknown" in r["Reason Codes"] for r in left)


def test_unknown_date_pack_is_incomplete_and_names_the_sale(tmp_path: Path) -> None:
    case, loaded = _pack_for_case(
        Path(__file__).resolve().parents[1] / "fixtures" / "tax_cases" / "unknown-date-with-undated-units.json",
        tmp_path,
    )
    try:
        result = _pack_for_loaded(loaded, case["financial_year"], PAN_A)
    finally:
        loaded.conn.close()
    assert not result.complete and result.missing_count == 1
    zf = _open_zip(result.zip_bytes)
    _check_common_files(zf, incomplete=True)
    summary = zf.read("summary.html").decode("utf-8")
    assert "Dated Holding Ltd" in summary
    assert "2024-08-01" in summary
    assert "4.0000 units" in summary
    assert "Enter the cost of acquisition and the purchase date" in summary
    _header, left = _csv_parts(zf.read("sales_left_out.csv").decode("utf-8"))
    assert left[0]["Status"] == "Needs cost and purchase date"
    assert left[0]["Acquisition Date"] == "unknown"
    assert left[0]["Actual Cost"] == "unknown"


def test_pack_for_a_person_with_nothing_at_all_is_complete(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Nisha Empty', 1, ?)",
            ("QQQQQ1111Q", FIXED.isoformat()),
        )
    conn.close()
    ledger = load_ledger(conn_thin := connect_rw(cfg.db_path), as_of=date(2026, 12, 18))
    conn_thin.close()
    gains = realized_gains(ledger, "2026-27", "QQQQQ1111Q")
    income = compute_income(ledger, "2026-27", pan="QQQQQ1111Q")
    result = build_tax_pack(ledger=ledger, gains=gains, income=income)
    assert result.complete and result.missing_count == 0
    zf = _open_zip(result.zip_bytes)
    _check_common_files(zf, incomplete=False)
    summary = zf.read("summary.html").decode("utf-8")
    assert "Complete" in summary and "Nothing is missing" in summary
    totals = _totals(zf.read("tax_totals.csv").decode("utf-8"))
    assert totals["ltcg_112a_gain"]["Amount"] == "0.00"
    assert totals["total_income"]["Amount"] == "0.00"
    _h, accounts = _csv_parts(zf.read("accounts_and_statements.csv").decode("utf-8"))
    assert accounts == []


def test_pack_for_a_ledger_with_a_merger(tmp_path: Path) -> None:
    case, loaded = _pack_for_case(
        Path(__file__).resolve().parents[1] / "fixtures" / "tax_cases" / "merger-cost-and-holding.json",
        tmp_path,
    )
    try:
        result = _pack_for_loaded(loaded, case["financial_year"], PAN_A)
    finally:
        loaded.conn.close()
    assert result.complete and result.missing_count == 0
    zf = _open_zip(result.zip_bytes)
    _check_common_files(zf, incomplete=False)
    _h, rows = _csv_parts(zf.read("capital_gains.csv").decode("utf-8"))
    assert len(rows) == 1
    row = rows[0]
    assert row["Instrument"] == "Merged Co Ltd"
    assert row["Acquisition Date"] == "2022-01-10"
    assert row["Cost of Acquisition"] == "100000.00"
    assert row["Gain"] == "200000.00"
    totals = _totals(zf.read("tax_totals.csv").decode("utf-8"))
    assert totals["estimated_total_tax"]["Amount"] == "9375.00"


def test_closed_current_and_future_year_packs(tmp_path: Path) -> None:
    case, loaded = _pack_for_case(
        Path(__file__).resolve().parents[1] / "fixtures" / "tax_cases" / "listed-share-on-23-july-2024.json",
        tmp_path,
    )
    try:
        for fy, expected_complete in (("2024-25", True), ("2026-27", True), ("2030-31", True)):
            result = _pack_for_loaded(loaded, fy, PAN_A)
            assert result.complete is expected_complete
            assert result.filename == f"chavanni-tax-pack-{fy}-Asha_Example-234F.zip"
            zf = _open_zip(result.zip_bytes)
            _check_common_files(zf, incomplete=False)
            summary = zf.read("summary.html").decode("utf-8")
            assert f"FY {fy}" in summary
            if fy == "2030-31":
                assert "not verified" in summary  # rate table outside checked years says so
    finally:
        loaded.conn.close()


def test_pack_api_auth_pan_ids_cache_and_safe_filename(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, ?, 1, ?)",
            (
                "QQQQQ1111Q",
                'Asha "Quoted" / Sharma, <script>alert(1)</script> आरव',
                FIXED.isoformat(),
            ),
        )
    session = create_session(conn, scope="full")
    pan_id = str(conn.execute("SELECT pan_id FROM pans WHERE pan = 'QQQQQ1111Q'").fetchone()[0])
    conn.close()

    client = TestClient(create_app(cfg), base_url="https://localhost")
    unauth = client.get(f"/api/tax-pack.zip?fy=2026-27&pan_id={pan_id}")
    assert unauth.status_code in (401, 403)
    client.cookies.set(session_cookie_name(cfg), session.session_id)
    assert client.get("/api/tax-pack.zip?fy=2026-27").status_code == 422
    assert client.get("/api/tax-pack.zip?fy=2026-27&pan_id=nosuchid").status_code == 404
    raw_pan = client.get("/api/tax-pack.zip?fy=2026-27&pan=QQQQQ1111Q")
    assert raw_pan.status_code == 400
    resp = client.get(f"/api/tax-pack.zip?fy=2026-27&pan_id={pan_id}")
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    disp = resp.headers["content-disposition"]
    filename = disp.split('filename="', 1)[1].split('"', 1)[0]
    assert filename.startswith("chavanni-tax-pack-2026-27-")
    assert filename.endswith("-111Q.zip")
    assert filename.isascii()
    assert "QQQQQ1111Q" not in filename
    for bad in ('"', "/", ",", "<", ">", "<script>"):
        assert bad not in filename
    zf = _open_zip(resp.content)
    summary = zf.read("summary.html").decode("utf-8")
    assert "&lt;script&gt;" in summary
    assert "<script>" not in summary
    assert "आरव" in summary
    assert mask_pan("QQQQQ1111Q") in summary
    assert "QQQQQ1111Q" not in summary


def test_formula_cells_are_protected_in_pack_csvs(tmp_path: Path) -> None:
    case = {
        "id": "formula-cell",
        "title": "formula cell",
        "financial_year": "2025-26",
        "inputs": {
            "people": [{"pan": PAN_A, "name": "Asha Example"}],
            "accounts": [
                {
                    "id": "demat",
                    "pan": PAN_A,
                    "kind": "demat",
                    "institution": "CDSL",
                    "number": "1201",
                }
            ],
            "instruments": [
                {
                    "id": "FORMULA",
                    "kind": "equity",
                    "name": "=cmd|calc, Ltd",
                    "isin": "INE000A01048",
                    "facts": {"listed": True},
                }
            ],
            "transactions": [
                {
                    "id": "b1",
                    "date": "2024-05-01",
                    "account": "demat",
                    "instrument": "FORMULA",
                    "type": "BUY",
                    "units": "10",
                    "amount": "1000.00",
                    "charges": "0.00",
                    "stt": "1.00",
                    "facts": {},
                },
                {
                    "id": "s1",
                    "date": "2025-06-01",
                    "account": "demat",
                    "instrument": "FORMULA",
                    "type": "SELL",
                    "units": "10",
                    "amount": "1500.00",
                    "charges": "0.00",
                    "stt": "1.50",
                    "facts": {},
                },
            ],
            "corporate_actions": [],
        },
        "expected": {"rows": [], "totals": {}},
    }
    loaded = load_case(case, tmp_path)
    try:
        result = _pack_for_loaded(loaded, "2025-26", PAN_A)
    finally:
        loaded.conn.close()
    zf = _open_zip(result.zip_bytes)
    _h, rows = _csv_parts(zf.read("capital_gains.csv").decode("utf-8"))
    assert rows and rows[0]["Instrument"] == "'=cmd|calc, Ltd"
    for name in ("capital_gains.csv", "other_income.csv", "rules.csv"):
        text = zf.read(name).decode("utf-8")
        assert ",=cmd|calc" not in text
        assert "'=cmd|calc" in text or "=cmd" not in text


@pytest.mark.parametrize(
    "text",
    [
        "HDFC Top 1000 Fund",
        "Aditya Birla Sun Life Nifty SDL Apr 2027 Index Fund",
        "Aditya Birla Sun Life Nifty SDL Sep 2027 Index Fund",
        "BHARAT Bond FOF - April 2030 - Direct",
        "16 December 2025 to 15 March 2026",
        "received on or after 1 April 2020 are taxable at slab rates",
        "From 1 April 2026 a redemption is taxable",
        "2.50%GOLDBONDS2028SR-VIII",  # privacy-scan: allow
        "BHARAT Bond ETF April 2032 G",
        "Kotak Nifty 1000 G",
        "Nippon India FMP March 2029 D",
    ],
)
def test_ordinary_names_and_dates_are_not_masked(text: str) -> None:
    from chavanni.core.log_redaction import mask_pans_in_text

    assert mask_pans_in_text(text) == text


@pytest.mark.parametrize(
    "spelled",
    [
        "AAAPZ5454Q",
        "aaapz5454q",
        "AAAPZ 5454Q",
        "AAAPZ - 5454 - Q",
        "AAAPZ\u20135454\u2013Q",
        "A A A P Z 5 4 5 4 Q",
        "AAAPZ\u200b5454Q",
        "ＡＡＡＰＺ５４５４Ｑ",
    ],
)
def test_the_familys_pans_are_masked_in_every_spelling(spelled: str) -> None:
    from chavanni.core.log_redaction import mask_pans_in_text, masking_known_pans

    with masking_known_pans(["AAAPZ5454Q"]):
        assert mask_pans_in_text(f"Acc {spelled} Ltd") == "Acc ******454Q Ltd"


@pytest.mark.parametrize("number", ["AAAPZ_9999_Q", "AAAPZ 9999 Q", "AAAPZ-9999Q"])
def test_a_strangers_pan_in_an_account_number_is_masked_in_every_file(
    tmp_path: Path, number: str
) -> None:
    from chavanni.core.ledger.engine import replay_lots
    from tests.support.corporate_action_world import PAN_A as WORLD_PAN
    from tests.support.corporate_action_world import World

    world = World(tmp_path)
    try:
        with write_tx(world.conn):
            world.conn.execute(
                "UPDATE accounts SET external_id = ? WHERE id = ?", (number, world.acc_a)
            )
        inst = world.instrument(kind="equity", name="Plain Ltd", isin="INE000A01078")
        world.buy(world.acc_a, inst, "2024-05-01", "10", "1000")
        world.sell(world.acc_a, inst, "2025-06-01", "15", "1500")
        ledger = load_ledger(world.conn, as_of=date(2026, 12, 18))
        rep = replay_lots(ledger)
        gains = realized_gains(ledger, "2025-26", WORLD_PAN, replay=rep)
        income = compute_income(ledger, "2025-26", pan=WORLD_PAN, replay=rep)
        zf = _open_zip(build_tax_pack(ledger=ledger, gains=gains, income=income).zip_bytes)
    finally:
        world.conn.close()
    for name in PACK_FILES:
        assert number not in zf.read(name).decode("utf-8"), name
    assert "******999Q" in zf.read("capital_gains.csv").decode("utf-8")


def test_the_app_s_own_texts_are_never_masked() -> None:
    import ast

    from chavanni.core.log_redaction import mask_pans_in_text, masking_known_pans

    core = Path(__file__).resolve().parents[2] / "src" / "chavanni" / "core"
    texts = {
        node.value
        for folder in ("tax", "ledger", "analytics")
        for path in (core / folder).rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text("utf-8")))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and " " in node.value
    }
    assert any(text.startswith("From 1 April 2026 a redemption") for text in texts)
    with masking_known_pans([PAN_A]):
        changed = {t for t in texts if mask_pans_in_text(t).count("*") > t.count("*")}
    assert [t for t in changed if "ABCDE1234F" not in t] == []


def test_summary_keeps_names_periods_and_rule_dates(tmp_path: Path) -> None:
    from chavanni.core.ledger.engine import replay_lots
    from tests.support.corporate_action_world import PAN_A as WORLD_PAN
    from tests.support.corporate_action_world import World

    names = [f"Aditya Birla Sun Life Nifty SDL {m} 2027 Index Fund" for m in ("Apr", "Sep")]
    world = World(tmp_path)
    try:
        for n, name in enumerate(names):
            inst = world.instrument(kind="equity", name=name, isin=f"INE000A0107{n}")
            world.buy(world.acc_a, inst, "2024-05-01", "10", "1000")
            world.sell(world.acc_a, inst, "2025-06-01", "10", "1500")
        ledger = load_ledger(world.conn, as_of=date(2026, 12, 18))
        rep = replay_lots(ledger)
        gains = realized_gains(ledger, "2025-26", WORLD_PAN, replay=rep)
        income = compute_income(ledger, "2025-26", pan=WORLD_PAN, replay=rep)
        zf = _open_zip(build_tax_pack(ledger=ledger, gains=gains, income=income).zip_bytes)
    finally:
        world.conn.close()
    summary = zf.read("summary.html").decode("utf-8")
    for text in (*names, "16 December 2025 to 15 March 2026"):
        assert text in summary
    # The only masked text is the person's own PAN.
    assert set(re.findall(r"\*{6}\w{4}", summary)) == {mask_pan(WORLD_PAN)}
    for name in names:
        assert name in zf.read("capital_gains.csv").decode("utf-8")


def test_pack_filename_is_ascii_safe_and_never_has_the_full_pan() -> None:
    name = tax_pack_filename(
        "2025-26",
        'Asha "Quoted" / Sharma, <script> & आरव',
        "ABCDE1234F",
    )
    assert name.isascii()
    assert name.startswith("chavanni-tax-pack-2025-26-")
    assert name.endswith("-234F.zip")
    assert "ABCDE1234F" not in name
    assert not re.search(r"[^A-Za-z0-9._-]", name)
    pan_label = tax_pack_filename("2025-26", "ABCDE1234F", "ABCDE1234F")
    assert "ABCDE1234F" not in pan_label


# ----------------------------------------------------------------------------------------------
# Review fixes: unknown figures, complete/incomplete source, periods, section totals, print
# ----------------------------------------------------------------------------------------------


def _api_gains_income(loaded, fy: str, pan: str):
    from chavanni.core.pans import pan_ids

    sess = create_session(loaded.conn, scope="full")
    pid = pan_ids(loaded.conn)[pan]
    client = TestClient(create_app(loaded.cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(loaded.cfg), sess.session_id)
    try:
        gains = client.get(f"/api/gains?fy={fy}&pan_id={pid}").json()
        income = client.get(f"/api/income?fy={fy}&pan_id={pid}").json()
        return gains, income
    finally:
        client.close()


_GAIN_FIGURES = (
    "stcg_111a_gain",
    "stcg_slab_gain",
    "ltcg_112a_gain",
    "ltcg_112_gain",
    "exempt_gain",
    "ltcg_112a_exemption_limit",
    "ltcg_112a_exemption_used",
    "ltcg_112a_exemption_left",
    "ltcg_112a_taxable",
    "ltcg_112a_headroom",
    "estimated_stcg_111a_tax",
    "estimated_ltcg_112a_tax",
    "estimated_ltcg_112_tax",
    "estimated_total_tax",
)


def _assert_pack_unknown_matches_api(result, gains_api: dict, *, fd) -> None:
    zf = _open_zip(result.zip_bytes)
    totals = _totals(zf.read("tax_totals.csv").decode("utf-8"))
    unknown = set(gains_api.get("unknown_figures", []))
    # The page shows — only for the figures the API marks unknown; every one of them is unknown
    # in the pack, and every other one has the raw API figure.
    for figure in _GAIN_FIGURES:
        assert figure in totals or figure == "exempt_gain", (fd, figure, totals.keys())
        if figure in totals:
            expected = "unknown" if figure in unknown else gains_api[figure]
            if expected is None:
                expected = "unknown"
            assert totals[figure]["Amount"] == expected, (fd, figure, totals[figure], expected, unknown)
    # The summary and totals CSV agree with tax_totals.csv.
    summary = zf.read("summary.html").decode("utf-8")
    cg_totals = zf.read("capital_gains_totals.csv").decode("utf-8")
    for figure in _GAIN_FIGURES:
        if figure in unknown:
            assert "unknown" in cg_totals, (fd, figure)
            if figure == "estimated_total_tax":
                assert "Estimated total capital-gains tax" in summary
            if figure == "ltcg_112a_gain":
                assert "LTCG 112A" in summary
    # No unknown tax printed as a paisa zero on the cover's totals table.
    if "estimated_total_tax" in unknown:
        assert "Estimated total capital-gains tax</td><td class=\"num\">0.00" not in summary
        assert "LTCG 112A</td><td class=\"num\">0.00" not in summary


def test_pack_unknown_figures_match_api_for_every_tax_example(tmp_path: Path) -> None:
    for path in fixture_files():
        case, loaded = _pack_for_case(path, tmp_path)
        try:
            for fy in _case_fys(case):
                for person in case["inputs"]["people"]:
                    pan = str(person["pan"]).upper()
                    result = _pack_for_loaded(loaded, fy, pan)
                    gains_api, _income_api = _api_gains_income(loaded, fy, pan)
                    _assert_pack_unknown_matches_api(
                        result, gains_api, fd=(path.stem, fy, pan)
                    )
        finally:
            loaded.conn.close()


def test_pack_unknown_figures_for_extra_people(tmp_path: Path) -> None:
    from chavanni.core.ledger.engine import replay_lots
    from tests.support.corporate_action_world import PAN_A as WORLD_PAN
    from tests.support.corporate_action_world import World

    # Unknown cost and sale without purchase: existing fixture (two persons in one ledger).
    case, loaded = _pack_for_case(
        Path(__file__).resolve().parents[1] / "fixtures" / "tax_cases" / "unknown-cost-and-sale-without-purchase.json",
        tmp_path,
    )
    try:
        result = _pack_for_loaded(loaded, case["financial_year"], PAN_A)
        gains_api, _ = _api_gains_income(loaded, case["financial_year"], PAN_A)
        assert gains_api["tax_quality"]["state"] == "unknown"
        assert gains_api["unknown_figures"], gains_api
        _assert_pack_unknown_matches_api(result, gains_api, fd="unknown-cost")
    finally:
        loaded.conn.close()

    # Unknown sale price: CDSL market sale without a price (test helper).
    from tests.portfolio.test_returns_left_out import _market_sale_without_price
    from tests.portfolio.test_returns_left_out import open_env as open_returns_env

    with open_returns_env(tmp_path / "market") as env:
        _market_sale_without_price(env)
        ledger = load_ledger(env.conn, as_of=date(2026, 12, 18))
        replay = replay_lots(ledger)
        gains = realized_gains(ledger, "2025-26", "QQQQQ1111Q", replay=replay)
        income = compute_income(ledger, "2025-26", pan="QQQQQ1111Q", replay=replay)
        result = build_tax_pack(ledger=ledger, gains=gains, income=income)
        gains_api = env.client.get(
            f"/api/gains?fy=2025-26&pan_id={env.pid('QQQQQ1111Q')}"
        ).json()
        assert gains_api["tax_quality"]["state"] == "unknown"
        assert any(r["status"] == "needs_sale_price" for r in gains_api["incomplete_rows"])
        _assert_pack_unknown_matches_api(result, gains_api, fd="unknown-sale-price")

    # Gold bond without dates.
    world = World(tmp_path / "sgb")
    try:
        inst = world.instrument(kind="sgb", name="SGB No Dates", isin="IN0000SGB999")
        world.event(world.acc_a, inst, "SGB_ISSUE", "2020-09-01", "10", "50000")
        world.event(world.acc_a, inst, "REDEMPTION", "2026-04-01", "10", "65000")
        ledger = load_ledger(world.conn, as_of=date(2026, 12, 18))
        rep = replay_lots(ledger)
        gains = realized_gains(ledger, "2026-27", WORLD_PAN, replay=rep)
        income = compute_income(ledger, "2026-27", pan=WORLD_PAN, replay=rep)
        result = build_tax_pack(ledger=ledger, gains=gains, income=income)
        client = world.client()
        gains_api = client.get(
            f"/api/gains?fy=2026-27&pan_id={world.pan_id(WORLD_PAN)}"
        ).json()
        assert gains_api["tax_quality"]["state"] == "unknown"
        assert any(r["status"] == "needs_sgb_details" for r in gains_api["incomplete_rows"])
        _assert_pack_unknown_matches_api(result, gains_api, fd="sgb-no-dates")
    finally:
        world.conn.close()



def test_missing_31_jan_2018_value_marks_pack_incomplete_and_names_sale(tmp_path: Path) -> None:
    from chavanni.core.ledger.engine import replay_lots
    from tests.support.corporate_action_world import PAN_A as WORLD_PAN
    from tests.support.corporate_action_world import World

    world = World(tmp_path)
    try:
        inst = world.instrument(kind="equity", name="Old Share Ltd", isin="INE000A01099")
        world.buy(world.acc_a, inst, "2016-05-01", "100", "10000")
        world.sell(world.acc_a, inst, "2025-05-02", "100", "300000")
        ledger = load_ledger(world.conn, as_of=date(2026, 12, 18))
        rep = replay_lots(ledger)
        gains = realized_gains(ledger, "2025-26", WORLD_PAN, replay=rep)
        income = compute_income(ledger, "2025-26", pan=WORLD_PAN, replay=rep)
        result = build_tax_pack(ledger=ledger, gains=gains, income=income)
        client = world.client()
        gains_api = client.get(
            f"/api/gains?fy=2025-26&pan_id={world.pan_id(WORLD_PAN)}"
        ).json()
        assert gains_api["tax_quality"]["state"] == "incomplete"
        assert gains_api["tax_pack_complete"] is False
        assert gains_api["tax_pack_missing_count"] == 1
        assert not result.complete and result.missing_count == 1
        assert result.missing[0].instrument_name == "Old Share Ltd"
        assert "31-Jan-2018" in result.missing[0].what_to_enter
        zf = _open_zip(result.zip_bytes)
        _check_common_files(zf, incomplete=True)
        summary = zf.read("summary.html").decode("utf-8")
        assert "Incomplete" in summary
        assert "Old Share Ltd" in summary
        assert "2025-05-02" in summary
        assert "100.0000 units" in summary
        assert "31-Jan-2018" in summary
        _h, caps = _csv_parts(zf.read("capital_gains.csv").decode("utf-8"))
        assert caps[0]["Status"].startswith("Needs 31-Jan-2018 value")
    finally:
        world.conn.close()


def test_guessed_class_stays_complete_but_cover_names_unverified_figures(tmp_path: Path) -> None:
    from chavanni.core.ledger.engine import replay_lots
    from tests.support.corporate_action_world import PAN_A as WORLD_PAN
    from tests.support.corporate_action_world import World

    world = World(tmp_path)
    try:
        inst = world.instrument(kind="mutual_fund", name="Mystery Fund", isin="INF000A01077")
        world.buy(world.acc_a, inst, "2023-01-10", "100", "10000")
        world.sell(world.acc_a, inst, "2025-06-01", "100", "20000")
        ledger = load_ledger(world.conn, as_of=date(2026, 12, 18))
        rep = replay_lots(ledger)
        gains = realized_gains(ledger, "2025-26", WORLD_PAN, replay=rep)
        income = compute_income(ledger, "2025-26", pan=WORLD_PAN, replay=rep)
        result = build_tax_pack(ledger=ledger, gains=gains, income=income)
        assert result.complete
        client = world.client()
        gains_api = client.get(
            f"/api/gains?fy=2025-26&pan_id={world.pan_id(WORLD_PAN)}"
        ).json()
        assert gains_api["tax_pack_complete"] is True
        zf = _open_zip(result.zip_bytes)
        summary = zf.read("summary.html").decode("utf-8")
        assert "1 figure not verified" in summary
        assert "Mystery Fund" in summary
        assert "tax class is a guess" in summary.lower() or "tax class guessed" in summary.lower()
    finally:
        world.conn.close()


def test_dividend_periods_are_the_five_itr2_schedule_os_periods(tmp_path: Path) -> None:
    from chavanni.core.ledger.engine import replay_lots
    from chavanni.core.tax.rules import rules_payload
    from tests.support.corporate_action_world import PAN_A as WORLD_PAN
    from tests.support.corporate_action_world import World

    world = World(tmp_path)
    try:
        inst = world.instrument(kind="equity", name="Dividend Co Ltd", isin="INE000A01077")
        amounts = {
            "2025-04-01": 500,
            "2025-06-14": 1000,
            "2025-06-20": 2000,
            "2025-09-15": 3000,
            "2025-09-16": 4000,
            "2025-12-15": 5000,
            "2025-12-16": 6000,
            "2026-03-15": 7000,
            "2026-03-16": 8000,
            "2026-03-31": 9000,
        }
        for day, amt in amounts.items():
            world.event(world.acc_a, inst, "DIVIDEND", day, "1", str(amt))
        ledger = load_ledger(world.conn, as_of=date(2026, 12, 18))
        income = compute_income(ledger, "2025-26", pan=WORLD_PAN, replay=replay_lots(ledger))
        expected = [
            ("2025-04-01", "2025-06-15", 1500),
            ("2025-06-16", "2025-09-15", 5000),
            ("2025-09-16", "2025-12-15", 9000),
            ("2025-12-16", "2026-03-15", 13000),
            ("2026-03-16", "2026-03-31", 17000),
        ]
        assert len(income.dividend_quarters) == 5
        for q, (start, end, total) in zip(income.dividend_quarters, expected, strict=True):
            assert q.start_date.isoformat() == start
            assert q.end_date.isoformat() == end
            assert q.total_dividend == Decimal(total).quantize(Decimal("0.01"))
        assert income.dividend_period_rule_ids == ("dividend_periods_itr2_ay2026_27",)
        assert rules_payload(list(income.dividend_period_rule_ids), "2025-26")[0]["evidence"] == "verified"
        client = world.client()
        pid = world.pan_id(WORLD_PAN)
        api = client.get(f"/api/income?fy=2025-26&pan_id={pid}").json()
        assert len(api["dividend_quarters"]) == 5
        assert api["dividend_period_rule_ids"] == ["dividend_periods_itr2_ay2026_27"]
        assert "16 June to 15 September" in api["dividend_quarter_basis"]
        # A year whose form was not checked says so.
        income24 = compute_income(ledger, "2024-25", pan=WORLD_PAN, replay=replay_lots(ledger))
        api24 = client.get(f"/api/income?fy=2024-25&pan_id={pid}").json()
        assert income24.dividend_period_rule_ids == ("dividend_periods_itr2_unchecked",)
        assert "not verified" in income24.dividend_quarter_basis.lower()
        assert api24["dividend_period_rule_ids"] == ["dividend_periods_itr2_unchecked"]
        assert "not verified" in api24["dividend_quarter_basis"].lower()
        # Pack CSV and HTML use the same five periods.
        pack = build_tax_pack(ledger=ledger, gains=realized_gains(ledger, "2025-26", WORLD_PAN), income=income)
        zf = _open_zip(pack.zip_bytes)
        _h, rows = _csv_parts(zf.read("dividends_by_quarter.csv").decode("utf-8"))
        periods = [r for r in rows if r["Row Type"] == "period_total"]
        assert len(periods) == 5
        assert [r["Period Start"] for r in periods] == [e[0] for e in expected]
        assert [r["Period End"] for r in periods] == [e[1] for e in expected]
        assert [r["Total Dividends"] for r in periods] == [
            f"{Decimal(e[2]).quantize(Decimal('0.01')):.2f}" for e in expected
        ]
        assert "16 June to 15 September" in zf.read("summary.html").decode("utf-8")
        assert "dividend_periods_itr2_ay2026_27" in zf.read("rules.csv").decode("utf-8")
    finally:
        world.conn.close()


def test_dividend_period_rule_is_in_tax_rules_doc_with_sources() -> None:
    text = (Path(__file__).resolve().parents[2] / "docs" / "tax-rules.md").read_text(encoding="utf-8")
    assert 'id="dividend-periods"' in text or "dividend-periods" in text
    assert "Notification No.46_2026.pdf" in text or "Notification%20No.46_2026.pdf" in text
    assert "ITR2_Notified" in text or "ITR2_Notified%20Form" in text
    assert "Upto 15/6" in text or "Upto 15 June" in text or "up to 15 June" in text.lower()
    assert "16/6 to 15/9" in text or "16 June to 15 September" in text


def test_section_totals_split_by_section_and_rate_with_sale_cost_expenses(tmp_path: Path) -> None:
    from chavanni.core.ledger.engine import replay_lots
    from tests.support.corporate_action_world import PAN_A as WORLD_PAN
    from tests.support.corporate_action_world import World

    world = World(tmp_path)
    try:
        specs = [
            ("Old Equity", "INE000A01071", "2022-01-10", "2024-06-01", "100", "10000", "12000"),
            ("New Equity", "INE000A01072", "2022-01-10", "2024-10-01", "100", "10000", "12000"),
            ("Short Old", "INE000A01073", "2024-01-10", "2024-06-01", "100", "10000", "12000"),
            ("Short New", "INE000A01074", "2024-01-10", "2024-10-01", "100", "10000", "12000"),
        ]
        for name, isin, buy_day, sell_day, qty, cost, proceeds in specs:
            inst = world.instrument(kind="equity", name=name, isin=isin)
            world.buy(world.acc_a, inst, buy_day, qty, cost)
            world.sell(world.acc_a, inst, sell_day, qty, proceeds)
        ledger = load_ledger(world.conn, as_of=date(2026, 12, 18))
        rep = replay_lots(ledger)
        gains = realized_gains(ledger, "2024-25", WORLD_PAN, replay=rep)
        income = compute_income(ledger, "2024-25", pan=WORLD_PAN, replay=rep)
        # API exposes the rows split by section and rate, with sale value, cost and expenses.
        client = world.client()
        gains_api = client.get(
            f"/api/gains?fy=2024-25&pan_id={world.pan_id(WORLD_PAN)}"
        ).json()
        api_totals = gains_api["section_totals"]
        by_key = {(t["section"], t["rate_label"]): t for t in api_totals}
        for section, rate in (("112A", "10%"), ("112A", "12.5%"), ("111A", "15%"), ("111A", "20%")):
            assert (section, rate) in by_key, (section, rate, by_key)
            t = by_key[(section, rate)]
            assert t["sale_consideration"] == "12000.00"
            assert t["cost_of_acquisition"] == "10000.00"
            assert t["gain"] == "2000.00"
            assert t["transfer_expenses"] == "0.00"
        assert len(gains.section_totals) == 4
        pack = build_tax_pack(ledger=ledger, gains=gains, income=income)
        zf = _open_zip(pack.zip_bytes)
        _h, rows = _csv_parts(zf.read("capital_gains_totals.csv").decode("utf-8"))
        section_rows = [r for r in rows if r["Row Type"] == "section_total"]
        assert len(section_rows) == 4
        assert {r["Rate"] for r in section_rows} == {"10%", "12.5%", "15%", "20%"}
        for r in section_rows:
            assert r["Sale Value"] == "12000.00"
            assert r["Cost"] == "10000.00"
            assert r["Expenses"] == "0.00"
            assert r["Gain"] == "2000.00"
        summary = zf.read("summary.html").decode("utf-8")
        assert "Sale value" in summary and "Cost" in summary and "Expenses" in summary
        assert "12.5%" in summary and "10%" in summary and "20%" in summary and "15%" in summary
        # Unknown state makes every section total unknown too.
        case, loaded = _pack_for_case(
            Path(__file__).resolve().parents[1] / "fixtures" / "tax_cases" / "unknown-cost-and-sale-without-purchase.json",
            tmp_path / "unknown",
        )
        try:
            result = _pack_for_loaded(loaded, case["financial_year"], PAN_A)
            gains_api_unknown, _ = _api_gains_income(loaded, case["financial_year"], PAN_A)
            zf2 = _open_zip(result.zip_bytes)
            _h2, rows2 = _csv_parts(zf2.read("capital_gains_totals.csv").decode("utf-8"))
            uk_sections = [r for r in rows2 if r["Row Type"] == "section_total"]
            assert uk_sections
            for r in uk_sections:
                assert r["Sale Value"] == "unknown"
                assert r["Cost"] == "unknown"
                assert r["Expenses"] == "unknown"
                assert r["Gain"] == "unknown"
        finally:
            loaded.conn.close()
    finally:
        world.conn.close()


def test_filename_and_file_contents_mask_normalised_spaced_and_fullwidth_pans(tmp_path: Path) -> None:
    from chavanni.core.ledger.engine import replay_lots
    from tests.support.corporate_action_world import PAN_A as WORLD_PAN
    from tests.support.corporate_action_world import World

    for label, needle in (
        ("ABCDE 1234 F", "ABCDE 1234 F"),
        ("ABCDE_1234_F", "ABCDE_1234_F"),
        ("ＡＢＣＤＥ１２３４Ｆ", "ABCDE1234F"),
    ):
        name = tax_pack_filename("2025-26", label, "ABCDE1234F")
        assert "ABCDE1234F" not in name
        assert "ABCDE" not in name or "234F" in name
        assert needle not in name

    world = World(tmp_path)
    try:
        with write_tx(world.conn):
            world.conn.execute(
                "UPDATE pans SET label = ? WHERE pan = ?",
                ("Asha ABCDE 1234 F", WORLD_PAN),
            )
            world.conn.execute(
                "UPDATE accounts SET external_id = ? WHERE id = ?",
                ("ACC-ABCDE_1234_F", world.acc_a),
            )
        inst = world.instrument(kind="equity", name="Shares ABCDE1234F Ltd", isin="INE000A01078")
        world.buy(world.acc_a, inst, "2024-05-01", "10", "1000")
        world.sell(world.acc_a, inst, "2025-06-01", "10", "1500")
        ledger = load_ledger(world.conn, as_of=date(2026, 12, 18))
        rep = replay_lots(ledger)
        gains = realized_gains(ledger, "2025-26", WORLD_PAN, replay=rep)
        income = compute_income(ledger, "2025-26", pan=WORLD_PAN, replay=rep)
        result = build_tax_pack(ledger=ledger, gains=gains, income=income)
        for needle in ("ABCDE1234F", "ABCDE 1234 F", "ABCDE_1234_F"):
            assert needle not in result.filename
        zf = _open_zip(result.zip_bytes)
        for name in PACK_FILES:
            text = zf.read(name).decode("utf-8")
            if name == "summary.html":
                assert "ABCDE1234F" not in text
                assert "ABCDE 1234 F" not in text
                assert "ABCDE_1234_F" not in text
            else:
                # The owner's full PAN stays in the PAN column (Schedule 112A rule), but other
                # people's PAN-like text in names and account numbers is masked.
                assert "ABCDE1234F" not in text, (name, text[:300])
                assert "ABCDE 1234 F" not in text
                assert "ABCDE_1234_F" not in text
    finally:
        world.conn.close()


def test_merger_fraction_what_to_enter_says_cash_received(tmp_path: Path) -> None:
    from chavanni.core.ledger.corporate_actions import create_action, parse_draft
    from chavanni.core.ledger.engine import replay_lots
    from tests.support.corporate_action_world import PAN_A as WORLD_PAN
    from tests.support.corporate_action_world import World

    world = World(tmp_path)
    try:
        old = world.instrument(name="Old Fraction Ltd", isin="INE000A01081")
        new = world.instrument(name="New Fraction Ltd", isin="INE000A01082")
        world.buy(world.acc_a, old, "2020-01-10", "5", "10000")
        create_action(
            world.conn,
            parse_draft(
                instrument_id=old,
                action_kind="MERGER",
                ex_date="2026-06-01",
                ratio_num="1",
                ratio_den="10",
                new_instrument_id=new,
            ),
        )
        ledger = load_ledger(world.conn, as_of=date(2026, 12, 18))
        rep = replay_lots(ledger)
        gains = realized_gains(ledger, "2026-27", WORLD_PAN, replay=rep)
        income = compute_income(ledger, "2026-27", pan=WORLD_PAN, replay=rep)
        result = build_tax_pack(ledger=ledger, gains=gains, income=income)
        assert not result.complete
        assert any(
            "cash received" in m.what_to_enter.lower()
            and "tradebook" not in m.what_to_enter.lower()
            for m in result.missing
        ), result.missing
    finally:
        world.conn.close()


def test_pack_has_no_bare_list_comments_and_not_applicable_cells(tmp_path: Path) -> None:
    case, loaded = _pack_for_case(
        Path(__file__).resolve().parents[1] / "fixtures" / "tax_cases" / "fifo-charges-and-stt.json",
        tmp_path,
    )
    try:
        result = _pack_for_loaded(loaded, case["financial_year"], PAN_A)
    finally:
        loaded.conn.close()
    zf = _open_zip(result.zip_bytes)
    totals_text = zf.read("capital_gains_totals.csv").decode("utf-8")
    assert "\n# []\n" not in totals_text
    assert "\n# [\"" not in totals_text
    _h, caps = _csv_parts(zf.read("capital_gains.csv").decode("utf-8"))
    assert caps
    for row in caps:
        # Purchases after 2018 and slab-rate gains: not applicable, not unknown.
        if row["FMV 31-Jan-2018 Total"] == "unknown":
            # Missing value is allowed only when grandfathering applies; fifo charges case has
            # no pre-2018 lot.
            raise AssertionError(row)
        if row["Term"] == "STCG" and row["Section"] in ("SLAB", "50AA"):
            assert row["Tax Rate %"] == "not applicable", row


def test_pack_cover_says_schedule_cg_period_split_not_in_pack(tmp_path: Path) -> None:
    case, loaded = _pack_for_case(
        Path(__file__).resolve().parents[1] / "fixtures" / "tax_cases" / "listed-share-before-23-july-2024.json",
        tmp_path,
    )
    try:
        result = _pack_for_loaded(loaded, case["financial_year"], PAN_A)
    finally:
        loaded.conn.close()
    summary = _open_zip(result.zip_bytes).read("summary.html").decode("utf-8")
    assert "Not in this pack" in summary
    assert "Schedule CG item F" in summary


def test_print_pack_with_60_sales_has_every_row_and_footer_on_every_page(tmp_path: Path) -> None:
    import os
    import shutil
    import subprocess

    pdftotext = shutil.which("pdftotext")
    root = Path(__file__).resolve().parents[2]
    node_modules = root / "frontend" / "node_modules" / "@playwright" / "test"
    if not pdftotext or not node_modules.exists():
        pytest.skip("Playwright node modules or pdftotext not available")
    browser_dirs = []
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        browser_dirs.append(Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"]))
    browser_dirs.append(Path.home() / ".cache" / "ms-playwright")
    try:
        browser_dirs.extend(Path("/home").glob("*/.cache/ms-playwright"))
    except OSError:
        pass
    browser_root = next(
        (
            candidate
            for candidate in browser_dirs
            if any(candidate.glob("chromium_headless_shell-*"))
            or any(candidate.glob("chromium-*"))
        ),
        None,
    )
    if browser_root is None:
        pytest.skip("Playwright Chromium browser not installed")

    from chavanni.core.ledger.engine import replay_lots
    from tests.support.corporate_action_world import PAN_A as WORLD_PAN
    from tests.support.corporate_action_world import World

    world = World(tmp_path)
    try:
        for idx in range(60):
            inst = world.instrument(
                kind="equity",
                name=f"Sale Row {idx:02d} Ltd",
                isin=f"INE{idx:04d}01010",
            )
            world.buy(world.acc_a, inst, "2024-05-01", "10", "1000")
            world.sell(world.acc_a, inst, "2025-06-01", "10", "1500")
        # One custom-asset sale makes the pack incomplete without removing any of the 60 sale rows.
        custom = world.instrument(kind="custom", name="Custom Holding", isin=None)
        world.event(world.acc_a, custom, "BUY", "2025-04-10", "100", "2000")
        world.event(world.acc_a, custom, "SELL", "2026-03-10", "10", "250")
        ledger = load_ledger(world.conn, as_of=date(2026, 12, 18))
        rep = replay_lots(ledger)
        gains = realized_gains(ledger, "2025-26", WORLD_PAN, replay=rep)
        income = compute_income(ledger, "2025-26", pan=WORLD_PAN, replay=rep)
        result = build_tax_pack(ledger=ledger, gains=gains, income=income)
        assert not result.complete
        summary_path = tmp_path / "summary.html"
        summary_path.write_text(
            _open_zip(result.zip_bytes).read("summary.html").decode("utf-8"),
            encoding="utf-8",
        )
        pdf_path = tmp_path / "summary.pdf"
        script = tmp_path / "print_pack.js"
        script.write_text(
            """
const { chromium } = require('@playwright/test');
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  await page.goto('file://' + process.argv[2]);
  await page.pdf({ path: process.argv[3], format: 'A4', printBackground: true, preferCSSPageSize: true });
  const narrow = await browser.newPage({ viewport: { width: 390, height: 844 } });
  await narrow.goto('file://' + process.argv[2]);
  const layout = await narrow.evaluate(() => {
    const wraps = [...document.querySelectorAll('.table-wrap')];
    const perSale = wraps.find((w) => w.textContent.includes('Sale date') && w.textContent.includes('Proceeds'));
    return {
      documentWidth: document.documentElement.scrollWidth,
      tableClient: perSale ? perSale.clientWidth : 0,
      tableScroll: perSale ? perSale.scrollWidth : 0,
    };
  });
  if (layout.documentWidth > 390) throw new Error('summary overflows 390px: ' + JSON.stringify(layout));
  if (!(layout.tableScroll > layout.tableClient)) throw new Error('per-sale table does not scroll inside its box: ' + JSON.stringify(layout));
  await browser.close();
})();
""",
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["NODE_PATH"] = str(root / "frontend" / "node_modules")
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(browser_root)
        proc = subprocess.run(
            ["node", str(script), str(summary_path), str(pdf_path)],
            cwd=root / "frontend",
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        pdf_text = subprocess.run(
            [pdftotext, str(pdf_path), "-"],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        ).stdout
        pages = [p for p in pdf_text.split("\f") if p.strip()]
        assert len(pages) >= 2
        for number, page_text in enumerate(pages, start=1):
            assert RULES_DISCLAIMER in " ".join(page_text.split()), f"page {number} has no footer"
            assert "Incomplete" in page_text, f"page {number} has no Incomplete"
        all_text = " ".join(pdf_text.split())
        for idx in range(60):
            assert f"Sale Row {idx:02d} Ltd" in all_text, idx
        for header in ("Sale date", "Instrument", "Proceeds", "Section", "Evidence"):
            assert header in all_text, header
    finally:
        world.conn.close()
