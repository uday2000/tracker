"""Year-end tax pack for one PAN and financial year (issue #39).

The pack is built only from the report objects the Tax page uses (`GainsReport` and
`IncomeReport`, which already include speculative rows, EPF and SGB income). It never adds,
rounds or classifies a figure on its own: every total comes from those reports. The web route
loads the ledger once and replays it once, then passes the same replay to both reports, so every
file in the zip describes the same state.

The zip is made in memory with the standard library. Every file ends with the permanent footer
from issue #28 and lists the unverified rules its figures rely on; while anything is missing
every file carries an "Incomplete" line (the printable page on every printed page).
"""

from __future__ import annotations

import csv
import functools
import html
import io
import json
import re
import unicodedata
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from chavanni.core.account_labels import account_label as format_account_label
from chavanni.core.analytics.income import (
    IncomeEventRow,
    IncomeReport,
)
from chavanni.core.clock import IST, now_ist
from chavanni.core.ledger.models import ZERO, Ledger
from chavanni.core.ledger.quality import (
    FMV_2018_MISSING,
    gains_report_quality,
    realized_row_quality,
    reason_spec,
)
from chavanni.core.log_redaction import (
    contains_pan_like,
    mask_pans_in_label,
    mask_pans_in_text,
    masking_known_pans,
)
from chavanni.core.rounding import to_paisa
from chavanni.core.secrets import mask_pan
from chavanni.core.tax.gains import (
    MERGER_FRACTION_NOTE,
    SPECULATIVE_NOTE,
    GainSectionTotal,
    GainsReport,
    RealizedGainRow,
    _csv_safe,
    _row_status,
    export_schedule_112a_csv,
    gain_section_totals_display,
    gains_display_values,
    gains_unknown_figures,
    loss_set_off_note,
)
from chavanni.core.tax.rules import (
    RULE_VERSION,
    RULES_DISCLAIMER,
    fy_tax_labels,
    grandfathering_applies,
    rule_evidence_for,
    rules_payload,
)

PAN_SHAPED_RE = re.compile(r"[A-Za-z]{5}[0-9]{4}[A-Za-z]")

# File names inside the zip are plain ASCII, fixed and free of labels or PANs.
SUMMARY_HTML = "summary.html"
CAPITAL_GAINS_CSV = "capital_gains.csv"
CAPITAL_GAINS_TOTALS_CSV = "capital_gains_totals.csv"
SCHEDULE_112A_CSV = "schedule_112a.csv"
SAME_DAY_TRADES_CSV = "same_day_trades.csv"
DIVIDENDS_BY_QUARTER_CSV = "dividends_by_quarter.csv"
OTHER_INCOME_CSV = "other_income.csv"
INTEREST_CSV = "interest.csv"
SGB_COUPONS_CSV = "sgb_coupons.csv"
EPF_INTEREST_CSV = "epf_interest.csv"
SALES_LEFT_OUT_CSV = "sales_left_out.csv"
ACCOUNTS_AND_STATEMENTS_CSV = "accounts_and_statements.csv"
RULES_CSV = "rules.csv"
TAX_TOTALS_CSV = "tax_totals.csv"

PACK_FILES = (
    SUMMARY_HTML,
    CAPITAL_GAINS_CSV,
    CAPITAL_GAINS_TOTALS_CSV,
    SCHEDULE_112A_CSV,
    SAME_DAY_TRADES_CSV,
    DIVIDENDS_BY_QUARTER_CSV,
    OTHER_INCOME_CSV,
    INTEREST_CSV,
    SGB_COUPONS_CSV,
    EPF_INTEREST_CSV,
    SALES_LEFT_OUT_CSV,
    ACCOUNTS_AND_STATEMENTS_CSV,
    RULES_CSV,
    TAX_TOTALS_CSV,
)

_SOURCE_LABELS = {
    "cas_cams": "CAMS MF CAS",
    "cas_kfintech": "KFintech MF CAS",
    "cas_nsdl": "NSDL Demat CAS",
    "cas_cdsl": "CDSL Demat CAS",
    "zerodha_tradebook": "Zerodha tradebook",
    "cdsl_dpc9": "CDSL Easi transaction file",
    "chavanni_csv": "Chavanni CSV",
}

_WHAT_TO_ENTER = {
    "needs_earlier_purchase": (
        "Add the earlier purchase on record (its cost and purchase date), or import the "
        "statement that shows it."
    ),
    "needs_sale_price": (
        "Enter the sale price, or import the broker's tradebook that shows this sale."
    ),
    "needs_cost": "Enter the cost of acquisition.",
    "needs_purchase_date": "Enter the purchase date.",
    "needs_cost_and_purchase_date": "Enter the cost of acquisition and the purchase date.",
    "needs_sgb_details": "Enter the Sovereign Gold Bond's issue date, maturity date and series.",
    "needs_sgb_details_and_cost": (
        "Enter the Sovereign Gold Bond's issue date, maturity date, series and cost of acquisition."
    ),
    "needs_fmv_2018": "Enter the 31-Jan-2018 value for this holding in Holdings.",
    "work_this_out_by_hand": "Work this sale out by hand; the app has no tax rule for custom assets or bonds.",
}

_STATUS_LABELS = {
    "needs_fmv_2018": "Needs 31-Jan-2018 value",
    "needs_earlier_purchase": "Needs earlier purchase",
    "needs_sale_price": "Needs sale price",
    "needs_cost": "Needs cost",
    "needs_purchase_date": "Needs purchase date",
    "needs_cost_and_purchase_date": "Needs cost and purchase date",
    "needs_sgb_details": "Needs SGB details",
    "needs_sgb_details_and_cost": "Needs cost and SGB details",
    "work_this_out_by_hand": "Work this out by hand",
}


@dataclass(frozen=True, slots=True)
class TaxPackMissing:
    """One thing that keeps a pack Incomplete, in words a person can act on."""

    kind: str  # sale | epf_interest
    instrument_name: str
    sell_date: date | None
    units: Decimal | None
    amount: Decimal | None
    what_to_enter: str
    status: str
    detail: str | None = None

    def as_text(self) -> str:
        bits = [self.instrument_name]
        if self.sell_date is not None:
            bits.append(f"sale on {self.sell_date.isoformat()}" if self.kind == "sale" else f"interest on {self.sell_date.isoformat()}")
        if self.units is not None:
            bits.append(f"{self.units:.4f} units")
        if self.amount is not None:
            bits.append(f"₹{self.amount:.2f}")
        return " — ".join(bits) + f": {self.what_to_enter}"


@dataclass(frozen=True, slots=True)
class TaxPackResult:
    filename: str
    zip_bytes: bytes
    complete: bool
    missing_count: int
    missing: tuple[TaxPackMissing, ...]
    generated_at_ist: str
    files: tuple[str, ...]
    unverified: tuple[str, ...] = ()


def _what_to_enter_for_row(row: Any) -> str:
    status = row.status
    if status == "needs_sale_price" and getattr(row, "sale_price_note", None) == MERGER_FRACTION_NOTE:
        return "Enter the cash received for the fraction (if any)."
    return _WHAT_TO_ENTER.get(status, "Enter the missing details for this sale.")


def _status_label_for_row(row: Any) -> str:
    if row.status == "needs_sale_price" and getattr(row, "sale_price_note", None) == MERGER_FRACTION_NOTE:
        return "Needs cash for fraction"
    return _STATUS_LABELS.get(row.status, row.status)


def _masks_family_pans[**P, R](build: Callable[P, R]) -> Callable[P, R]:
    """Mask every PAN of the ledger, however it is spelled, in what `build` writes."""

    @functools.wraps(build)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        ledger = kwargs.get("ledger", args[0] if args else None)
        assert isinstance(ledger, Ledger)
        with masking_known_pans(ledger.pans):
            return build(*args, **kwargs)

    return wrapper


@_masks_family_pans
def missing_items(
    ledger: Ledger,
    gains: GainsReport,
    income: IncomeReport,
    *,
    tax_quality: Any | None = None,
    gains_quality: Any | None = None,
) -> tuple[TaxPackMissing, ...]:
    """Everything missing from the reports, the one list behind the API, page and pack cover."""
    out: list[TaxPackMissing] = []
    for row in gains.incomplete_rows:
        out.append(
            TaxPackMissing(
                kind="sale",
                instrument_name=mask_pans_in_text(row.instrument_name),
                sell_date=row.sell_date,
                units=row.units,
                amount=row.sale_consideration,
                what_to_enter=_what_to_enter_for_row(row),
                status=row.status,
                detail=mask_pans_in_text(row.note) if row.note else None,
            )
        )
    # A complete row whose 31-Jan-2018 value is missing is still counted (without the step-up),
    # so it is Incomplete on the Tax page and must be listed here with what to enter.
    for row in gains.rows:
        qrow = realized_row_quality(ledger, row)
        if not any(reason.code == FMV_2018_MISSING for reason in qrow.reasons):
            continue
        out.append(
            TaxPackMissing(
                kind="sale",
                instrument_name=mask_pans_in_text(row.instrument_name),
                sell_date=row.sell_date,
                units=row.units,
                amount=row.sale_consideration,
                what_to_enter=(
                    "Enter the 31-Jan-2018 value for this holding in Holdings "
                    "(the 31 Jan 2018 value form)."
                ),
                status="needs_fmv_2018",
                detail=(
                    "These units were bought on or before 31 January 2018, but no 31-Jan-2018 "
                    "fair-market value is known; the grandfathering step-up is left out."
                ),
            )
        )
    for ev in income.events:
        if ev.kind != "epf" or ev.event_type != "INTEREST":
            continue
        if ev.taxable_amount is None or ev.exempt_amount is None:
            out.append(
                TaxPackMissing(
                    kind="epf_interest",
                    instrument_name=mask_pans_in_text(ev.instrument_name),
                    sell_date=ev.trade_date,
                    units=None,
                    amount=ev.amount,
                    what_to_enter=(
                        "Enter the EPF opening balance's taxable part, or import the EPF passbook, "
                        "so the taxable and exempt interest split can be worked out."
                    ),
                    status="epf_split_unknown",
                    detail=mask_pans_in_text(ev.quality.note) if ev.quality is not None else None,
                )
            )
    if income.unknown_interest > ZERO and not any(m.kind == "epf_interest" for m in out):
        out.append(
            TaxPackMissing(
                kind="epf_interest",
                instrument_name="EPF",
                sell_date=None,
                units=None,
                amount=income.unknown_interest,
                what_to_enter=(
                    "Enter the EPF opening balance's taxable part, or import the EPF passbook, "
                    "so the taxable and exempt interest split can be worked out."
                ),
                status="epf_split_unknown",
                detail=None,
            )
        )
    if tax_quality is not None and tax_quality.state in ("incomplete", "unknown") and not out:
        # Safety net: any page reason that says Incomplete/Unknown must never leave the cover
        # saying Complete. It should be covered above; name it in words if not.
        for qr in tax_quality.reasons:
            spec = reason_spec(qr.code)
            if spec.state not in ("incomplete", "unknown"):
                continue
            out.append(
                TaxPackMissing(
                    kind="figure",
                    instrument_name=spec.label,
                    sell_date=None,
                    units=None,
                    amount=qr.value,
                    what_to_enter=spec.link_label or spec.explanation,
                    status=f"needs_{qr.code}",
                    detail=mask_pans_in_text(qr.detail) if qr.detail else None,
                )
            )
    return tuple(out)


def _unverified_figures(ledger: Ledger, gains: GainsReport, income: IncomeReport) -> tuple[str, ...]:
    """Figures whose tax is not verified (guessed class, split, gold bond etc.), named on cover."""
    items: list[str] = []
    for row in gains.rows:
        qrow = realized_row_quality(ledger, row)
        labels = [
            reason_spec(reason.code).label
            for reason in qrow.reasons
            if reason_spec(reason.code).state == "estimated"
        ]
        if not labels and row.rule_evidence == "unverified":
            labels.append("tax reading not verified")
        if not labels and row.unsupported:
            labels.append("tax rule not supported")
        if labels:
            items.append(
                f"Sale of {mask_pans_in_text(row.instrument_name)} on {row.sell_date.isoformat()}: "
                + "; ".join(dict.fromkeys(labels))
            )
    for row in gains.speculative_rows:
        items.append(
            f"Same-day trade of {mask_pans_in_text(row.instrument_name)} on "
            f"{row.sell_date.isoformat()}: same-day matching is not verified"
        )
    for ev in income.events:
        if ev.rule_status == "not_verified" or ev.rule_evidence == "unverified":
            items.append(
                f"{ev.event_type.replace('_', ' ').title()} from "
                f"{mask_pans_in_text(ev.instrument_name)} on {ev.trade_date.isoformat()}: "
                "not verified"
            )
        elif ev.quality.state == "estimated":
            items.append(
                f"{ev.event_type.replace('_', ' ').title()} from "
                f"{mask_pans_in_text(ev.instrument_name)} on {ev.trade_date.isoformat()}: "
                "estimated"
            )
    return tuple(dict.fromkeys(items))


def _money(value: Decimal | None) -> str:
    """Money on every pack file uses the same paisa rounding as the screens (`to_paisa`)."""
    return "unknown" if value is None else f"{to_paisa(value):.2f}"


def _units(value: Decimal | None) -> str:
    return "unknown" if value is None else f"{value:.4f}"


def _date(value: date | None) -> str:
    return "unknown" if value is None else value.isoformat()


def _text(value: object) -> str:
    return _csv_safe("" if value is None else value)


def _name_text(value: object) -> str:
    return _csv_safe(mask_pans_in_text("" if value is None else value))


def _masked_account(label: str) -> str:
    """"Institution · number": the number gets the stricter masker, as in the accounts list."""
    institution, dot, number = label.partition(" · ")
    if not dot:
        return mask_pans_in_label(label)
    return f"{mask_pans_in_text(institution)} · {mask_pans_in_label(number)}"


def _account_text(value: str) -> str:
    return _csv_safe(_masked_account(value))


def _rate(value: Decimal | None) -> str:
    if value is None:
        return "unknown"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _rate_text(
    value: Decimal | None, *, complete: bool, section: str | None = None
) -> str:
    if value is not None:
        return _rate(value)
    if complete:
        return "not applicable"
    if section in ("SLAB", "50AA"):
        return "not applicable"
    return "unknown"


def _fmv_text(
    value: Decimal | None,
    acq_date: date | None,
    split_date: date | None,
    *,
    complete: bool,
) -> str:
    if value is not None:
        return _money(value)
    if complete and acq_date is not None and not grandfathering_applies(acq_date, split_date):
        return "not applicable"
    if complete and acq_date is not None and grandfathering_applies(acq_date, split_date):
        return "unknown"
    return "unknown" if not complete else "not applicable"


def _yes_no(value: bool) -> str:
    return "YES" if value else "NO"


def _masked_label(label: str) -> str:
    """NFKC-normalised then the app's PAN masker; empty when PAN-like text still remains."""
    masked = mask_pans_in_label(label or "")
    if contains_pan_like(masked):
        return ""
    return masked


def _safe_label(label: str, pan: str) -> str:
    """A plain-ASCII file-name part for the person's label; never the full PAN."""
    masked = _masked_label(label)
    text = masked.encode("ascii", "ignore").decode("ascii") if masked.isascii() else unicodedata.normalize(
        "NFKC", masked
    ).encode("ascii", "ignore").decode("ascii")
    clean = re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")
    if clean:
        return clean[:80]
    if contains_pan_like(masked):
        return ""
    return "person" if masked else ""


def tax_pack_filename(fy: str, label: str, pan: str) -> str:
    """chavanni-tax-pack-<FY>-<safe label>-<last 4>.zip; never contains the full PAN."""
    last4 = re.sub(r"[^A-Za-z0-9]", "", pan.upper())[-4:] or "PAN"
    safe = _safe_label(label, pan)
    parts = ["chavanni-tax-pack", fy]
    if safe:
        parts.append(safe)
    parts.append(last4)
    return "-".join(parts) + ".zip"


def _unique_ids(ids: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(rid for rid in ids if rid))


def _rule_ids_gains(
    gains: GainsReport,
    *,
    rows: Iterable[RealizedGainRow] = (),
    include_incomplete: bool = False,
    include_speculative: bool = False,
    include_tax_rules: bool = False,
    include_work_by_hand: bool = False,
) -> list[str]:
    ids: list[str] = []
    for row in rows:
        ids.extend(row.rule_ids)
    if include_incomplete:
        for row in gains.incomplete_rows:
            if (
                not include_work_by_hand
                and "custom_asset_tax_by_hand" in row.rule_ids
            ):
                # A custom asset sale is left out of every total, so its by-hand rule is not a
                # rule behind a section total's counted figure.
                continue
            ids.extend(row.rule_ids)
    if include_speculative:
        for row in gains.speculative_rows:
            ids.extend(row.rule_ids)
    if include_tax_rules:
        ids.append("loss_set_off_order")
        ids.extend(gains.exemption_order_rule_ids)
    return _unique_ids(ids)


def _rule_ids_income(
    income: IncomeReport,
    *,
    events: Iterable[IncomeEventRow] | None = None,
    include_notes: bool = False,
) -> list[str]:
    ids: list[str] = []
    for ev in income.events if events is None else events:
        ids.extend(ev.rule_ids)
    if include_notes:
        for note in income.rule_notes:
            ids.extend(note.rule_ids)
        ids.extend(income.dividend_period_rule_ids)
    return _unique_ids(ids)


def _all_used_rule_ids(gains: GainsReport, income: IncomeReport) -> list[str]:
    return _unique_ids(
        [
            *_rule_ids_gains(
                gains,
                rows=gains.rows,
                include_incomplete=True,
                include_speculative=True,
                include_tax_rules=True,
                include_work_by_hand=True,
            ),
            *_rule_ids_income(income, include_notes=True),
            *income.dividend_period_rule_ids,
        ]
    )


def _rules_entries(rule_ids: Iterable[str], fy: str) -> list[dict[str, object]]:
    ids = _unique_ids(rule_ids)
    if not ids:
        return []
    return rules_payload(ids, fy)


def _unverified_entries(rule_ids: Iterable[str], fy: str) -> list[dict[str, object]]:
    """Rules with evidence other than Verified (including Supported), plus unsupported rules."""
    return [
        rule
        for rule in _rules_entries(rule_ids, fy)
        if rule.get("evidence") != "verified" or rule.get("unsupported")
    ]


def _status_line(complete: bool, missing_count: int) -> str:
    if complete:
        return "# Status: Complete"
    noun = "thing" if missing_count == 1 else "things"
    return f"# Status: Incomplete — {missing_count} {noun} missing"


def _csv_text(
    header: list[str],
    rows: list[list[object]],
    *,
    fy: str,
    complete: bool,
    missing_count: int,
    rule_ids: Iterable[str],
    extra_comments: Iterable[str] = (),
) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    for row in rows:
        writer.writerow(row)
    for comment in extra_comments:
        buf.write(f"# {comment}\n")
    unverified = _unverified_entries(rule_ids, fy)
    if unverified:
        buf.write("# Unverified rules this file relies on:\n")
        for rule in unverified:
            section = rule.get("section_label") or ""
            buf.write(
                f"# - {rule['id']} | {rule['evidence_label']} | {section} | {rule['sentence']}\n"
            )
    else:
        buf.write("# Unverified rules this file relies on: none\n")
    # The status line is its own line directly above the permanent footer.
    buf.write(_status_line(complete, missing_count) + "\n")
    buf.write(f"# {RULES_DISCLAIMER}\n")
    return buf.getvalue()


def _rule_explanation(rule_ids: tuple[str, ...], fy: str) -> str:
    return " ".join(str(item["sentence"]) for item in rules_payload(rule_ids, fy))


def _statement_rows(ledger: Ledger, pan: str) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    accounts = [
        acc
        for acc in ledger.accounts.values()
        if acc.owner_pan == pan and acc.status != "superseded" and acc.superseded_by is None
    ]
    accounts.sort(key=lambda a: (a.kind, a.institution, a.external_id, a.id))
    for acc in accounts:
        covs = [c for c in ledger.import_coverage if c.account_id == acc.id]
        snaps = [s for s in ledger.snapshots if s.account_id == acc.id]
        kinds = sorted({c.source_kind for c in covs} | {s.source_kind for s in snaps})
        institution = mask_pans_in_text(acc.institution)
        label = _masked_account(
            format_account_label(acc.institution, acc.external_id, acc.kind)
        )
        if not kinds:
            rows.append(
                {
                    "account_id": acc.id,
                    "account_label": label,
                    "account_kind": acc.kind,
                    "institution": institution,
                    "pan": pan,
                    "source_kind": "",
                    "source_label": "No statement dates recorded",
                    "coverage_start": None,
                    "coverage_end": None,
                    "statement_date": None,
                    "imported_date": None,
                }
            )
            continue
        for source_kind in kinds:
            source_covs = sorted(
                (c for c in covs if c.source_kind == source_kind),
                key=lambda c: (c.coverage_start or date.min, c.coverage_end or date.min),
            )
            source_snaps = [s for s in snaps if s.source_kind == source_kind]
            statement_date = max((s.as_of for s in source_snaps), default=None)
            if not source_covs:
                rows.append(
                    {
                        "account_id": acc.id,
                        "account_label": label,
                        "account_kind": acc.kind,
                        "institution": institution,
                        "pan": pan,
                        "source_kind": source_kind,
                        "source_label": _SOURCE_LABELS.get(
                            source_kind, source_kind.replace("_", " ")
                        ),
                        "coverage_start": None,
                        "coverage_end": None,
                        "statement_date": statement_date,
                        "imported_date": None,
                    }
                )
                continue
            for cov in source_covs:
                rows.append(
                    {
                        "account_id": acc.id,
                        "account_label": label,
                        "account_kind": acc.kind,
                        "institution": institution,
                        "pan": pan,
                        "source_kind": source_kind,
                        "source_label": _SOURCE_LABELS.get(
                            source_kind, source_kind.replace("_", " ")
                        ),
                        "coverage_start": cov.coverage_start,
                        "coverage_end": cov.coverage_end,
                        "statement_date": statement_date or cov.coverage_end,
                        "imported_date": cov.import_date,
                    }
                )
    return rows


def _build_capital_gains_totals_csv(
    gains: GainsReport,
    display: dict[str, Decimal | None],
    section_totals: list[GainSectionTotal],
    complete: bool,
    missing_count: int,
) -> str:
    header = [
        "PAN",
        "FY",
        "Row Type",
        "Section / Figure",
        "Basis",
        "Rate",
        "Rows",
        "Sale Value",
        "Cost",
        "Expenses",
        "Gain",
        "Amount",
        "Rule Version",
        "Rule IDs",
        "Rule Evidence",
        "Assumptions",
        "Rule Explanation",
        "Cost Source",
        "Note",
    ]
    section_rule_ids = _rule_ids_gains(
        gains,
        rows=gains.rows,
        include_incomplete=True,
        include_speculative=True,
        include_tax_rules=True,
    )
    rows: list[list[object]] = []
    for total in section_totals:
        rows.append(
            [
                _text(gains.pan),
                _text(gains.fy),
                "section_total",
                _text(total.section_label),
                _text(total.section),
                _text(total.rate_label),
                str(total.rows_count),
                _money(total.sale_consideration),
                _money(total.cost_of_acquisition),
                _money(total.transfer_expenses),
                _money(total.gain),
                _money(total.gain),
                _text(RULE_VERSION),
                _text("; ".join(section_rule_ids)),
                _text(rule_evidence_for(section_rule_ids) or ""),
                _text(
                    "Summed from the counted rows in capital_gains.csv; left-out sales are not "
                    "included. Unknown if a counted figure is unknown."
                ),
                _text(""),
                _text("see capital_gains.csv rows"),
                _text(f"{total.rows_count} counted rows"),
            ]
        )
    figures = [
        ("ltcg_112a_exemption_limit", "Section 112A annual exemption limit", "limit"),
        ("ltcg_112a_exemption_used", "Section 112A annual exemption used", "used"),
        ("ltcg_112a_exemption_left", "Section 112A annual exemption left", "left"),
        ("ltcg_112a_taxable", "Section 112A taxable gain", "taxable"),
        ("ltcg_112a_headroom", "Section 112A headroom", "headroom"),
        ("estimated_stcg_111a_tax", "Estimated tax on STCG 111A", "tax"),
        ("estimated_ltcg_112a_tax", "Estimated tax on LTCG 112A", "tax"),
        ("estimated_ltcg_112_tax", "Estimated tax on LTCG 112", "tax"),
        ("estimated_total_tax", "Estimated total capital-gains tax", "tax"),
    ]
    for key, label, kind in figures:
        rows.append(
            [
                _text(gains.pan),
                _text(gains.fy),
                kind,
                _text(label),
                _text(key),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _money(display.get(key)),
                _text(RULE_VERSION),
                _text("; ".join(section_rule_ids)),
                _text(rule_evidence_for(section_rule_ids) or ""),
                _text(
                    "Computed by the Tax page reports from the same replay; see the row assumptions."
                ),
                _text(""),
                _text("see capital_gains.csv rows"),
                _text(
                    gains.estimate_note
                    or (
                        "Headroom is unknown while sales are left out."
                        if key == "ltcg_112a_headroom" and not gains.totals_complete
                        else ""
                    )
                ),
            ]
        )
    rows.append(
        [
            _text(gains.pan),
            _text(gains.fy),
            "total",
            _text("Net same-day speculative gain"),
            _text("speculative_gain"),
            _text("not applicable"),
            _text(""),
            _text(""),
            _text(""),
            _text(""),
            _text(""),
            _money(gains.speculative_gain),
            _text(RULE_VERSION),
            _text("; ".join(section_rule_ids)),
            _text(rule_evidence_for(section_rule_ids) or ""),
            _text("Same-day matches are reported separately and taxed at slab rates."),
            _text(""),
            _text("see same_day_trades.csv"),
            _text(f"{gains.speculative_rows_count} matches"),
        ]
    )
    for item in gains.estimate_leaves_out:
        rows.append(
            [
                _text(gains.pan),
                _text(gains.fy),
                "estimate_leaves_out",
                _text("What the estimate leaves out"),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _text(RULE_VERSION),
                _text(""),
                _text(""),
                _text(item),
                _text(""),
                _text(""),
                _text(""),
            ]
        )
    comments = [
        f"Speculative rows counted: {gains.speculative_rows_count}.",
        f"Guessed tax classes: {gains.guessed_class_count}.",
        f"Loss set-off order: {loss_set_off_note(gains.fy)}",
    ]
    if gains.exemption_order_note:
        comments.append("Exemption-order reading: " + str(gains.exemption_order_note))
    return _csv_text(
        header,
        rows,
        fy=gains.fy,
        complete=complete,
        missing_count=missing_count,
        rule_ids=section_rule_ids,
        extra_comments=comments,
    )


def _build_schedule_112a_csv(gains: GainsReport, *, complete: bool, missing_count: int) -> str:
    raw = export_schedule_112a_csv(gains, for_pack=True)
    lines = raw.rstrip("\n").splitlines()
    footer = f"# {RULES_DISCLAIMER}"
    if lines and lines[-1] == footer:
        lines = lines[:-1]
    # Only rows that can appear in Schedule 112A matter for its unverified-rule list.
    relevant_ids = _unique_ids(
        [
            *[
                rid
                for r in gains.rows
                if r.section == "112A"
                for rid in r.rule_ids
            ],
            *[
                rid
                for r in gains.incomplete_rows
                if r.possibly_112a
                for rid in r.rule_ids
            ],
            *gains.exemption_order_rule_ids,
        ]
    )
    unverified = _unverified_entries(relevant_ids, gains.fy)
    if unverified:
        lines.append("# Unverified rules this file relies on:")
        for rule in unverified:
            lines.append(
                f"# - {rule['id']} | {rule['evidence_label']} | "
                f"{rule.get('section_label') or ''} | {rule['sentence']}"
            )
    else:
        lines.append("# Unverified rules this file relies on: none")
    lines.append(_status_line(complete, missing_count))
    lines.append(footer)
    return "\n".join(lines) + "\n"


def _build_same_day_trades_csv(gains: GainsReport, complete: bool, missing_count: int) -> str:
    header = [
        "PAN",
        "FY",
        "Account",
        "Instrument",
        "ISIN",
        "Kind",
        "Scheme Basis",
        "Scheme Basis Source",
        "Buy Event ID",
        "Sell Event ID",
        "Buy Date",
        "Sell Date",
        "Units",
        "Buy Amount",
        "Buy Fees",
        "Buy STT",
        "Sale Amount",
        "Sale Fees",
        "Sale STT",
        "Gain",
        "Section Label",
        "Rule IDs",
        "Rule Evidence",
        "Rule Version",
        "Cost Source",
        "Assumptions",
        "Rule Explanation",
        "Note",
    ]
    rows: list[list[object]] = []
    for r in gains.speculative_rows:
        rows.append(
            [
                _text(gains.pan),
                _text(gains.fy),
                _account_text(r.account_label),
                _name_text(r.instrument_name),
                _text(r.isin or ""),
                _text(r.kind),
                _text(r.scheme_basis),
                _text(r.basis_source),
                str(r.buy_event_id),
                str(r.sell_event_id),
                _text(r.buy_date.isoformat()),
                _text(r.sell_date.isoformat()),
                _units(r.units),
                _money(r.buy_amount),
                _money(r.buy_fees),
                _money(r.buy_stt),
                _money(r.sale_amount),
                _money(r.sale_fees),
                _money(r.sale_stt),
                _money(r.gain),
                _text(r.section_label or "Slab rate"),
                _text("; ".join(r.rule_ids)),
                _text(r.rule_evidence or ""),
                _text(RULE_VERSION),
                _text(r.cost_source),
                _text(" | ".join(r.assumptions)),
                _text(_rule_explanation(r.rule_ids, gains.fy)),
                _text(SPECULATIVE_NOTE),
            ]
        )
    return _csv_text(
        header,
        rows,
        fy=gains.fy,
        complete=complete,
        missing_count=missing_count,
        rule_ids=_rule_ids_gains(gains, include_speculative=True),
        extra_comments=[
            f"Speculative rows count: {gains.speculative_rows_count}.",
            f"Net speculative gain: {_money(gains.speculative_gain)}.",
        ],
    )


def _income_event_rows(
    income: IncomeReport,
    events: list[IncomeEventRow],
) -> tuple[list[list[object]], list[str]]:
    rows: list[list[object]] = []
    rule_ids: list[str] = []
    for e in events:
        rule_ids.extend(e.rule_ids)
        status_parts: list[str] = []
        if e.quality.state != "exact":
            status_parts.append(e.quality.state)
        if e.rule_status == "not_verified":
            status_parts.append("not verified")
        if not status_parts:
            status_parts.append("exact")
        rows.append(
            [
                _text(income.pan or ""),
                _text(income.fy),
                "event",
                str(e.event_id),
                _text(e.trade_date.isoformat()),
                _text(e.event_type),
                _account_text(e.account_label),
                _name_text(e.instrument_name),
                _text(e.isin or ""),
                _text(e.kind),
                _money(e.amount),
                _money(e.taxable_amount),
                _money(e.exempt_amount),
                _text(e.tax_bucket),
                _text(e.rule_section or ""),
                _text(e.rule_status or ""),
                _text("; ".join(e.rule_ids)),
                _text(e.rule_evidence or ""),
                _text(e.rule_version),
                _text("not applicable (income)"),
                _text(" | ".join(e.assumptions)),
                _text(_rule_explanation(e.rule_ids, income.fy)),
                _text("; ".join(status_parts)),
            ]
        )
    return rows, _unique_ids(rule_ids)


def _build_dividends_by_quarter_csv(income: IncomeReport, complete: bool, missing_count: int) -> str:
    header = [
        "PAN",
        "FY",
        "Row Type",
        "Period",
        "Period Start",
        "Period End",
        "Taxable Dividends",
        "Exempt Dividends",
        "Total Dividends",
        "Quarter Basis",
        "Rule Version",
        "Rule IDs",
        "Rule Evidence",
        "Cost Source",
        "Assumptions",
    ]
    dividend_events = [
        e for e in income.events if e.event_type in ("DIVIDEND", "DIVIDEND_REINVEST")
    ]
    ids = _unique_ids(
        [
            *(
                _rule_ids_income(income, events=dividend_events)
                or _rule_ids_income(income, include_notes=True)
            ),
            *income.dividend_period_rule_ids,
        ]
    )
    rows: list[list[object]] = []
    for q in income.dividend_quarters:
        rows.append(
            [
                _text(income.pan or ""),
                _text(income.fy),
                "period_total",
                _text(q.label),
                _text(q.start_date.isoformat()),
                _text(q.end_date.isoformat()),
                _money(q.taxable_dividend),
                _money(q.exempt_dividend),
                _money(q.total_dividend),
                _text(income.dividend_quarter_basis),
                _text(RULE_VERSION),
                _text("; ".join(ids)),
                _text(rule_evidence_for(ids) or ""),
                _text("not applicable (income)"),
                _text(income.dividend_quarter_basis),
            ]
        )
    rows.append(
        [
            _text(income.pan or ""),
            _text(income.fy),
            "total",
            _text("Total"),
            _text(""),
            _text(""),
            _money(income.taxable_dividend),
            _money(income.exempt_dividend),
            _money(income.total_dividend),
            _text(income.dividend_quarter_basis),
            _text(RULE_VERSION),
            _text("; ".join(ids)),
            _text(rule_evidence_for(ids) or ""),
            _text("not applicable (income)"),
            _text(income.dividend_quarter_basis),
        ]
    )
    return _csv_text(
        header,
        rows,
        fy=income.fy,
        complete=complete,
        missing_count=missing_count,
        rule_ids=ids,
        extra_comments=[f"Dividend period basis: {income.dividend_quarter_basis}"],
    )


def _build_other_income_csv(income: IncomeReport, complete: bool, missing_count: int) -> str:
    # A separate total row per report figure, so the file carries every total without adding here.
    header = [
        "PAN",
        "FY",
        "Row Type",
        "Event ID",
        "Date",
        "Event Type",
        "Account",
        "Instrument",
        "ISIN",
        "Kind",
        "Amount",
        "Taxable Amount",
        "Exempt Amount",
        "Tax Classification",
        "Rule Section",
        "Rule Status",
        "Rule IDs",
        "Rule Evidence",
        "Rule Version",
        "Cost Source",
        "Assumptions",
        "Rule Explanation",
        "Status",
    ]
    base_rows, ids = _income_event_rows(income, income.events)
    totals = [
        ("Total income", income.total_income),
        ("Total taxable dividend", income.taxable_dividend),
        ("Total exempt dividend", income.exempt_dividend),
        ("Total taxable interest", income.taxable_interest),
        ("Total exempt interest", income.exempt_interest),
        ("Total unknown interest", income.unknown_interest),
        ("Total dividend (taxable + exempt)", income.total_dividend),
        ("Total gross interest", income.gross_interest),
        ("EPF taxable interest", income.epf_taxable_interest),
        ("EPF exempt interest", income.epf_exempt_interest),
        ("EPF unknown interest", income.epf_unknown_interest),
        ("SGB coupon interest", income.sgb_interest),
        ("PPF interest", income.ppf_interest),
        ("Other taxable interest", income.other_interest),
    ]
    for label, value in totals:
        base_rows.append(
            [
                _text(income.pan or ""),
                _text(income.fy),
                "total",
                _text(""),
                _text(""),
                _text(label),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _money(value),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _text("; ".join(ids)),
                _text(""),
                _text(RULE_VERSION),
                _text("not applicable (income)"),
                _text("Sum of the events above, from the same income report."),
                _text(""),
                _text(""),
            ]
        )
    return _csv_text(
        header,
        base_rows,
        fy=income.fy,
        complete=complete,
        missing_count=missing_count,
        rule_ids=_unique_ids([*ids, *_rule_ids_income(income, include_notes=True)]),
    )


def _build_interest_csv(income: IncomeReport, complete: bool, missing_count: int) -> str:
    events = [e for e in income.events if e.event_type == "INTEREST"]
    header = [
        "PAN",
        "FY",
        "Row Type",
        "Event ID",
        "Date",
        "Event Type",
        "Account",
        "Instrument",
        "ISIN",
        "Kind",
        "Amount",
        "Taxable Amount",
        "Exempt Amount",
        "Tax Classification",
        "Rule Section",
        "Rule Status",
        "Rule IDs",
        "Rule Evidence",
        "Rule Version",
        "Cost Source",
        "Assumptions",
        "Rule Explanation",
        "Status",
    ]
    rows, ids = _income_event_rows(income, events)
    totals = [
        ("Total gross interest", income.gross_interest),
        ("Total taxable interest", income.taxable_interest),
        ("Total exempt interest", income.exempt_interest),
        ("Total unknown interest", income.unknown_interest),
    ]
    for label, value in totals:
        rows.append(
            [
                _text(income.pan or ""),
                _text(income.fy),
                "total",
                _text(""),
                _text(""),
                _text(label),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _money(value),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _text("; ".join(ids)),
                _text(""),
                _text(RULE_VERSION),
                _text("not applicable (income)"),
                _text("Sum of the interest events above with known amounts."),
                _text(""),
                _text(""),
            ]
        )
    return _csv_text(
        header,
        rows,
        fy=income.fy,
        complete=complete,
        missing_count=missing_count,
        rule_ids=_unique_ids([*ids, *_rule_ids_income(income, include_notes=True)]),
    )


def _build_sgb_coupons_csv(income: IncomeReport, complete: bool, missing_count: int) -> str:
    events = [e for e in income.events if e.event_type == "INTEREST" and e.kind == "sgb"]
    header = [
        "PAN",
        "FY",
        "Row Type",
        "Event ID",
        "Date",
        "Event Type",
        "Account",
        "Instrument",
        "ISIN",
        "Kind",
        "Amount",
        "Taxable Amount",
        "Exempt Amount",
        "Tax Classification",
        "Rule Section",
        "Rule Status",
        "Rule IDs",
        "Rule Evidence",
        "Rule Version",
        "Cost Source",
        "Assumptions",
        "Rule Explanation",
        "Status",
    ]
    rows, ids = _income_event_rows(income, events)
    rows.append(
        [
            _text(income.pan or ""),
            _text(income.fy),
            "total",
            _text(""),
            _text(""),
            _text("Total SGB coupon interest"),
            _text(""),
            _text(""),
            _text(""),
            _text(""),
            _money(income.sgb_interest),
            _text(""),
            _text(""),
            _text(""),
            _text(""),
            _text(""),
            _text("; ".join(ids)),
            _text(""),
            _text(RULE_VERSION),
            _text("not applicable (income)"),
            _text("SGB interest is taxable; the report's sgb_interest total."),
            _text(""),
            _text(""),
        ]
    )
    return _csv_text(
        header,
        rows,
        fy=income.fy,
        complete=complete,
        missing_count=missing_count,
        rule_ids=ids,
    )


def _build_epf_interest_csv(income: IncomeReport, complete: bool, missing_count: int) -> str:
    events = [e for e in income.events if e.event_type == "INTEREST" and e.kind == "epf"]
    header = [
        "PAN",
        "FY",
        "Row Type",
        "Event ID",
        "Date",
        "Event Type",
        "Account",
        "Instrument",
        "ISIN",
        "Kind",
        "Amount",
        "Taxable Amount",
        "Exempt Amount",
        "Tax Classification",
        "Rule Section",
        "Rule Status",
        "Rule IDs",
        "Rule Evidence",
        "Rule Version",
        "Cost Source",
        "Assumptions",
        "Rule Explanation",
        "Status",
    ]
    rows, ids = _income_event_rows(income, events)
    totals = [
        ("Total EPF taxable interest", income.epf_taxable_interest),
        ("Total EPF exempt interest", income.epf_exempt_interest),
        ("Total EPF interest with unknown split", income.epf_unknown_interest),
    ]
    for label, value in totals:
        rows.append(
            [
                _text(income.pan or ""),
                _text(income.fy),
                "total",
                _text(""),
                _text(""),
                _text(label),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _money(value),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _text(""),
                _text("; ".join(_unique_ids([*ids, *_rule_ids_income(income, include_notes=True)]))),
                _text(""),
                _text(RULE_VERSION),
                _text("not applicable (income)"),
                _text("From the income report's EPF totals; unknown stays unknown."),
                _text(""),
                _text(""),
            ]
        )
    return _csv_text(
        header,
        rows,
        fy=income.fy,
        complete=complete,
        missing_count=missing_count,
        rule_ids=_unique_ids([*ids, *_rule_ids_income(income, include_notes=True)]),
    )


def _build_sales_left_out_csv(gains: GainsReport, complete: bool, missing_count: int) -> str:
    header = [
        "PAN",
        "FY",
        "Sale Date",
        "Account",
        "Sell Event ID",
        "Lot ID",
        "Instrument",
        "ISIN",
        "Kind",
        "Units",
        "Sale Consideration",
        "Transfer Expenses",
        "STT",
        "Actual Cost",
        "Gain",
        "Acquisition Date",
        "Term",
        "Section",
        "Cost Source",
        "Rule Version",
        "Rule IDs",
        "Rule Evidence",
        "Assumptions",
        "Rule Explanation",
        "Status",
        "Reason Codes",
        "What To Enter",
        "Note",
    ]
    rows: list[list[object]] = []
    for r in gains.incomplete_rows:
        rows.append(
            [
                _text(gains.pan),
                _text(gains.fy),
                _text(r.sell_date.isoformat()),
                _account_text(r.account_label),
                str(r.sell_event_id),
                _text("" if r.lot_id is None else r.lot_id),
                _name_text(r.instrument_name),
                _text(r.isin or ""),
                _text(r.kind),
                _units(r.units),
                _money(r.sale_consideration),
                _money(r.transfer_expenses),
                _money(r.stt),
                _money(r.actual_cost),
                _money(getattr(r, "gain", None)),
                _date(r.acq_date),
                _text(r.term or "unknown"),
                _text(r.section or "unknown"),
                _text(r.cost_source),
                _text(RULE_VERSION),
                _text("; ".join(r.rule_ids)),
                _text(r.rule_evidence or ""),
                _text(" | ".join(r.assumptions)),
                _text(_rule_explanation(r.rule_ids, gains.fy)),
                _text(_status_label_for_row(r)),
                _text("; ".join(r.reasons)),
                _text(_what_to_enter_for_row(r)),
                _text(r.note or ""),
            ]
        )
    return _csv_text(
        header,
        rows,
        fy=gains.fy,
        complete=complete,
        missing_count=missing_count,
        rule_ids=_rule_ids_gains(gains, include_incomplete=True),
    )


def _build_accounts_csv(ledger: Ledger, pan: str, fy: str, complete: bool, missing_count: int) -> str:
    header = [
        "PAN",
        "FY",
        "Account",
        "Account Kind",
        "Institution",
        "Statement Source",
        "Coverage Start",
        "Coverage End",
        "Statement Date",
        "Imported Date",
    ]
    rows: list[list[object]] = []
    for row in _statement_rows(ledger, pan):
        rows.append(
            [
                _text(pan),
                _text(fy),
                _name_text(row["account_label"]),
                _text(row["account_kind"]),
                _name_text(row["institution"]),
                _text(row["source_label"]),
                _date(row["coverage_start"]),  # type: ignore[arg-type]
                _date(row["coverage_end"]),  # type: ignore[arg-type]
                _date(row["statement_date"]),  # type: ignore[arg-type]
                _date(row["imported_date"]),  # type: ignore[arg-type]
            ]
        )
    return _csv_text(
        header,
        rows,
        fy=fy,
        complete=complete,
        missing_count=missing_count,
        rule_ids=[],
    )


def _build_rules_csv(ledger: Ledger, gains: GainsReport, income: IncomeReport, complete: bool, missing_count: int) -> str:
    header = [
        "Rule ID",
        "Section 1961",
        "Section 2025",
        "Section Label",
        "From Date",
        "To Date",
        "Rate",
        "Evidence",
        "Evidence Label",
        "Anchor",
        "Rule Version",
        "Sentence",
        "Assumptions",
        "Unsupported",
    ]
    ids = _all_used_rule_ids(gains, income)
    rows: list[list[object]] = []
    for rule in _rules_entries(ids, gains.fy):
        rows.append(
            [
                _text(rule["id"]),
                _text(rule.get("section_1961") or ""),
                _text(rule.get("section_2025") or ""),
                _text(rule.get("section_label") or ""),
                _text(rule.get("from_date") or ""),
                _text(rule.get("to_date") or ""),
                _text(rule.get("rate") or ""),
                _text(rule.get("evidence") or ""),
                _text(rule.get("evidence_label") or ""),
                _text(rule.get("anchor") or ""),
                _text(RULE_VERSION),
                _text(rule.get("sentence") or ""),
                _text(" | ".join(rule.get("assumptions") or [])),
                _yes_no(bool(rule.get("unsupported"))),
            ]
        )
    return _csv_text(
        header,
        rows,
        fy=gains.fy,
        complete=complete,
        missing_count=missing_count,
        rule_ids=ids,
    )


def _build_tax_totals_csv(
    ledger: Ledger,
    gains: GainsReport,
    income: IncomeReport,
    display: dict[str, Decimal | None],
    complete: bool,
    missing_count: int,
) -> str:
    header = [
        "PAN",
        "FY",
        "Category",
        "Figure",
        "Amount",
        "Count",
        "Rule Version",
        "Rule IDs",
        "Rule Evidence",
        "Cost Source",
        "Assumptions",
        "Rule Explanation",
    ]
    gain_ids = _rule_ids_gains(
        gains,
        rows=gains.rows,
        include_incomplete=True,
        include_speculative=True,
        include_tax_rules=True,
    )
    income_ids = _unique_ids(
        [*_rule_ids_income(income, include_notes=True), *income.dividend_period_rule_ids]
    )
    rows: list[list[object]] = []
    figures: list[tuple[str, str, Decimal | None, str, list[str], str]] = [
        ("capital_gains", "stcg_111a_gain", display.get("stcg_111a_gain"), "", gain_ids, "section_total"),
        ("capital_gains", "stcg_slab_gain", display.get("stcg_slab_gain"), "", gain_ids, "section_total"),
        ("capital_gains", "ltcg_112a_gain", display.get("ltcg_112a_gain"), "", gain_ids, "section_total"),
        ("capital_gains", "ltcg_112_gain", display.get("ltcg_112_gain"), "", gain_ids, "section_total"),
        ("capital_gains", "exempt_gain", display.get("exempt_gain"), "", gain_ids, "section_total"),
        ("capital_gains", "ltcg_112a_exemption_limit", display.get("ltcg_112a_exemption_limit"), "", gain_ids, "tax_total"),
        ("capital_gains", "ltcg_112a_exemption_used", display.get("ltcg_112a_exemption_used"), "", gain_ids, "tax_total"),
        ("capital_gains", "ltcg_112a_exemption_left", display.get("ltcg_112a_exemption_left"), "", gain_ids, "tax_total"),
        ("capital_gains", "ltcg_112a_taxable", display.get("ltcg_112a_taxable"), "", gain_ids, "tax_total"),
        ("capital_gains", "ltcg_112a_headroom", display.get("ltcg_112a_headroom"), "", gain_ids, "tax_total"),
        ("capital_gains", "estimated_stcg_111a_tax", display.get("estimated_stcg_111a_tax"), "", gain_ids, "tax_total"),
        ("capital_gains", "estimated_ltcg_112a_tax", display.get("estimated_ltcg_112a_tax"), "", gain_ids, "tax_total"),
        ("capital_gains", "estimated_ltcg_112_tax", display.get("estimated_ltcg_112_tax"), "", gain_ids, "tax_total"),
        ("capital_gains", "estimated_total_tax", display.get("estimated_total_tax"), "", gain_ids, "tax_total"),
        ("speculative", "speculative_gain", gains.speculative_gain, "", gain_ids, "total"),
        ("speculative", "speculative_rows_count", None, str(gains.speculative_rows_count), gain_ids, "count"),
        ("capital_gains", "excluded_sales_count", None, str(gains.excluded_sales_count), gain_ids, "count"),
        ("capital_gains", "guessed_class_count", None, str(gains.guessed_class_count), gain_ids, "count"),
        ("income", "total_income", income.total_income, "", income_ids, "total"),
        ("income", "taxable_dividend", income.taxable_dividend, "", income_ids, "total"),
        ("income", "exempt_dividend", income.exempt_dividend, "", income_ids, "total"),
        ("income", "total_dividend", income.total_dividend, "", income_ids, "total"),
        ("income", "taxable_interest", income.taxable_interest, "", income_ids, "total"),
        ("income", "exempt_interest", income.exempt_interest, "", income_ids, "total"),
        ("income", "gross_interest", income.gross_interest, "", income_ids, "total"),
        ("income", "unknown_interest", income.unknown_interest, "", income_ids, "total"),
        ("income", "dividend_115bbda_taxable", income.dividend_115bbda_taxable, "", income_ids, "total"),
        ("income", "epf_taxable_interest", income.epf_taxable_interest, "", income_ids, "total"),
        ("income", "epf_exempt_interest", income.epf_exempt_interest, "", income_ids, "total"),
        ("income", "epf_unknown_interest", income.epf_unknown_interest, "", income_ids, "total"),
        ("income", "sgb_interest", income.sgb_interest, "", income_ids, "total"),
        ("income", "ppf_interest", income.ppf_interest, "", income_ids, "total"),
        ("income", "other_interest", income.other_interest, "", income_ids, "total"),
    ]
    for category, figure, amount, count, ids, kind in figures:
        rows.append(
            [
                _text(gains.pan),
                _text(gains.fy),
                _text(category),
                _text(figure),
                _money(amount)
                if amount is not None
                else (str(count) if kind == "count" else "unknown"),
                _text(count),
                _text(RULE_VERSION),
                _text("; ".join(ids)),
                _text(rule_evidence_for(ids) or ""),
                _text("see the row files" if category != "income" else "not applicable (income)"),
                _text(
                    income.dividend_quarter_basis
                    if figure in ("taxable_dividend", "exempt_dividend", "total_dividend")
                    else ""
                ),
                _text(""),
            ]
        )
    for q in income.dividend_quarters:
        rows.append(
            [
                _text(gains.pan),
                _text(gains.fy),
                "income",
                _text(f"dividend_{q.quarter}"),
                _money(q.total_dividend),
                _text(""),
                _text(RULE_VERSION),
                _text("; ".join(income_ids)),
                _text(rule_evidence_for(income_ids) or ""),
                _text("not applicable (income)"),
                _text(income.dividend_quarter_basis),
                _text(""),
            ]
        )
    comments = [
        f"Loss set-off order: {loss_set_off_note(gains.fy)}",
        f"Dividend period basis: {income.dividend_quarter_basis}",
    ]
    if gains.estimate_note:
        comments.append(f"Estimate note: {gains.estimate_note}")
    if gains.exemption_order_note:
        comments.append(f"Exemption-order reading: {gains.exemption_order_note}")
    return _csv_text(
        header,
        rows,
        fy=gains.fy,
        complete=complete,
        missing_count=missing_count,
        rule_ids=_unique_ids([*gain_ids, *income_ids]),
        extra_comments=comments,
    )


def _html_money(value: Decimal | None) -> str:
    return _money(value)


def _html_esc(value: object) -> str:
    return html.escape(
        mask_pans_in_text("" if value is None else str(value)), quote=True
    )


def _html_table(
    headers: list[str],
    rows: list[list[object]],
    *,
    numeric: set[int] | None = None,
) -> str:
    numeric = numeric or set()
    wide = len(headers) >= 5
    out = [
        '<div class="table-wrap">',
        f'<table class="{"wide" if wide else "plain"}">',
        "<thead><tr>",
    ]
    for h in headers:
        out.append(f"<th>{_html_esc(h)}</th>")
    out.append("</tr></thead><tbody>")
    if not rows:
        out.append(f'<tr><td colspan="{len(headers)}">None.</td></tr>')
    for row in rows:
        out.append("<tr>")
        for idx, cell in enumerate(row):
            cls = ' class="num"' if idx in numeric else ""
            out.append(f"<td{cls}>{_html_esc(cell)}</td>")
        out.append("</tr>")
    out.append("</tbody></table></div>")
    return "".join(out)


def _html_unverified_rules(rule_ids: Iterable[str], fy: str) -> str:
    entries = _unverified_entries(rule_ids, fy)
    if not entries:
        return '<p class="muted">No unverified rules relied on in this section.</p>'
    items = []
    for rule in entries:
        section = rule.get("section_label") or ""
        items.append(
            "<li>"
            f"<strong>{_html_esc(rule['id'])}</strong> "
            f"<span class=\"pill\">{_html_esc(rule['evidence_label'])}</span>"
            + (f" <span class=\"muted\">{_html_esc(section)}</span>" if section else "")
            + f"<br>{_html_esc(rule['sentence'])}"
            + f"<br><span class=\"muted\">{_html_esc(rule.get('anchor') or '')}</span>"
            "</li>"
        )
    return "<ul>" + "".join(items) + "</ul>"


def _html_missing_list(missing: tuple[TaxPackMissing, ...]) -> str:
    if not missing:
        return "<p>Nothing is missing for this financial year.</p>"
    items = []
    for m in missing:
        bits = [f"<strong>{_html_esc(m.instrument_name)}</strong>"]
        if m.sell_date is not None:
            bits.append(
                f"{'sale on' if m.kind == 'sale' else 'interest on'} "
                f"{_html_esc(m.sell_date.isoformat())}"
            )
        if m.units is not None:
            bits.append(f"{_html_esc(_units(m.units))} units")
        if m.amount is not None:
            bits.append(f"₹{_html_esc(_money(m.amount))}")
        detail = f" <span class=\"muted\">({_html_esc(m.detail)})</span>" if m.detail else ""
        items.append(
            "<li>"
            + " — ".join(bits)
            + f": {_html_esc(m.what_to_enter)}"
            + detail
            + "</li>"
        )
    return "<ul>" + "".join(items) + "</ul>"


def _summary_html(
    *,
    ledger: Ledger,
    gains: GainsReport,
    income: IncomeReport,
    label: str,
    masked_pan: str,
    generated_at: str,
    missing: tuple[TaxPackMissing, ...],
    display: dict[str, Decimal | None],
    section_totals: list[GainSectionTotal],
    unverified_figures: tuple[str, ...],
) -> str:
    complete = not missing
    status_word = "Complete" if complete else "Incomplete"
    status_line = (
        "Status: Complete"
        if complete
        else f"Status: Incomplete ({len(missing)} {'thing' if len(missing) == 1 else 'things'} missing)"
    )
    labels = fy_tax_labels(gains.fy)
    all_rule_ids = _all_used_rule_ids(gains, income)
    statement_rows = _statement_rows(ledger, gains.pan)
    esc = _html_esc

    def section(title: str, body: str, rule_ids: Iterable[str]) -> str:
        return (
            '<section class="sheet">'
            '<div class="section-head">'
            f"<h2>{esc(title)}</h2>"
            f'<span class="status {"status-incomplete" if not complete else "status-complete"}">{esc(status_word)}</span>'
            "</div>"
            f"{body}"
            f"<h3>Unverified rules this section relies on</h3>{_html_unverified_rules(rule_ids, gains.fy)}"
            "</section>"
        )

    def account_rows() -> list[list[object]]:
        return [
            [
                r["account_label"],
                r["account_kind"],
                r["source_label"],
                _date(r["coverage_start"]),  # type: ignore[arg-type]
                _date(r["coverage_end"]),  # type: ignore[arg-type]
                _date(r["statement_date"]),  # type: ignore[arg-type]
                _date(r["imported_date"]),  # type: ignore[arg-type]
            ]
            for r in statement_rows
        ]

    # Cover
    unverified_text = (
        f"{len(unverified_figures)} figure{'' if len(unverified_figures) == 1 else 's'} not verified"
    )
    cover_parts = [
        '<section class="sheet cover">',
        '<div class="cover-top"><div><h1>Chavanni tax pack</h1>',
        f'<p class="subtitle">Year-end tax pack for FY {esc(gains.fy)} (1 April to 31 March)</p></div>',
        f'<div class="status-box"><div class="status-big {"status-incomplete" if not complete else "status-complete"}">{esc(status_word)}</div>',
        f"<div>{esc(status_line)}</div></div></div>",
        '<dl class="facts">',
        f"<dt>Person</dt><dd>{esc(label)}</dd>",
        f"<dt>PAN</dt><dd>{esc(masked_pan)}</dd>",
        f"<dt>Financial year</dt><dd>FY {esc(gains.fy)}</dd>",
        f"<dt>Made on</dt><dd>{esc(generated_at)} IST</dd>",
        f"<dt>Rules</dt><dd>{esc(RULE_VERSION)} — {esc(labels.status.replace('_', ' '))} rate table for this year</dd>",
        "</dl>",
        "<p><strong>Not in this pack:</strong> the split of capital gains into the five Form ITR-2 "
        "Schedule CG item F periods is not included.</p>",
        f"<h2>Figures not verified</h2><p>{esc(unverified_text)}.</p>",
        (
            "<ul>" + "".join(f"<li>{esc(item)}</li>" for item in unverified_figures) + "</ul>"
            if unverified_figures
            else ""
        ),
        f"<h2>What is missing</h2>{_html_missing_list(missing)}",
        "<h2>Accounts and statement dates covered</h2>",
        _html_table(
            [
                "Account",
                "Kind",
                "Statement source",
                "Coverage start",
                "Coverage end",
                "Statement date",
                "Imported",
            ],
            account_rows(),
        ),
        "<h3>Unverified rules this section relies on</h3>",
        _html_unverified_rules(all_rule_ids, gains.fy),
        "</section>",
    ]

    # Capital gains
    section_rows = [
        ["STCG 111A", display.get("stcg_111a_gain")],
        ["STCG slab (including s.50AA / s.76)", display.get("stcg_slab_gain")],
        ["LTCG 112A", display.get("ltcg_112a_gain")],
        ["LTCG 112", display.get("ltcg_112_gain")],
        ["Exempt", display.get("exempt_gain")],
        ["112A exemption limit", display.get("ltcg_112a_exemption_limit")],
        ["112A exemption used", display.get("ltcg_112a_exemption_used")],
        ["112A exemption left", display.get("ltcg_112a_exemption_left")],
        ["112A taxable", display.get("ltcg_112a_taxable")],
        ["112A headroom", display.get("ltcg_112a_headroom")],
        ["Estimated STCG 111A tax", display.get("estimated_stcg_111a_tax")],
        ["Estimated LTCG 112A tax", display.get("estimated_ltcg_112a_tax")],
        ["Estimated LTCG 112 tax", display.get("estimated_ltcg_112_tax")],
        ["Estimated total capital-gains tax", display.get("estimated_total_tax")],
        ["Net same-day speculative gain", gains.speculative_gain],
    ]
    section_total_rows = [
        [
            t.section_label,
            t.rate_label,
            t.rows_count,
            _money(t.sale_consideration),
            _money(t.cost_of_acquisition),
            _money(t.transfer_expenses),
            _money(t.gain),
        ]
        for t in section_totals
    ]
    gain_rows = [
        [
            r.sell_date.isoformat(),
            r.instrument_name,
            _units(r.units),
            _money(r.cost_of_acquisition),
            _money(r.sale_consideration),
            _money(r.transfer_expenses),
            _money(r.gain),
            r.section_label or r.section,
            r.term,
            _rate_text(r.tax_rate_pct, complete=True, section=r.section),
            _fmv_text(r.fmv_2018_total, r.acq_date, r.split_date, complete=True),
            {
                "verified": "Verified",
                "supported": "Based on secondary sources",
                "unverified": "Not verified",
            }.get(r.rule_evidence or "", r.rule_evidence or ""),
        ]
        for r in gains.rows
    ]
    capital_body = (
        f"<p>FY {esc(gains.fy)}. All totals cover every asset of this PAN. "
        "Rows with gaps are left out and listed under Sales left out.</p>"
        + _html_table(["Total", "Amount"], [[a, _html_money(b)] for a, b in section_rows], numeric={1})
        + (
            f'<p class="note"><strong>Estimate note:</strong> {esc(gains.estimate_note)}</p>'
            if gains.estimate_note
            else ""
        )
        + (
            f'<p class="note"><strong>Exemption-order reading:</strong> {esc(gains.exemption_order_note)}</p>'
            if gains.exemption_order_note
            else ""
        )
        + (
            "<h3>What the estimate leaves out</h3><ul>"
            + "".join(f"<li>{esc(item)}</li>" for item in gains.estimate_leaves_out)
            + "</ul>"
            if gains.estimate_leaves_out
            else ""
        )
        + f'<p class="note">{esc(loss_set_off_note(gains.fy))}</p>'
        + "<h3>Section totals by rate</h3>"
        + _html_table(
            ["Section", "Rate", "Rows", "Sale value", "Cost", "Expenses", "Gain"],
            section_total_rows,
            numeric={2, 3, 4, 5, 6},
        )
        + "<h3>Capital gains per sale</h3>"
        + _html_table(
            [
                "Sale date",
                "Instrument",
                "Units",
                "Cost",
                "Proceeds",
                "Expenses",
                "Gain",
                "Section",
                "Term",
                "Rate",
                "31-Jan-2018 value",
                "Evidence",
            ],
            gain_rows,
            numeric={2, 3, 4, 5, 6},
        )
    )
    sections = [
        section(
            "Capital gains",
            capital_body,
            _rule_ids_gains(
                gains,
                rows=gains.rows,
                include_incomplete=True,
                include_speculative=True,
                include_tax_rules=True,
            ),
        )
    ]

    # Schedule 112A
    schedule_rows = [
        [
            r.sell_date.isoformat(),
            r.instrument_name,
            r.isin or "",
            _units(r.units),
            _money(r.gain),
            r.rule_evidence or "",
            r.rule_note or "",
        ]
        for r in gains.rows
        if r.section == "112A"
    ]
    incomplete_112a = [
        [
            r.sell_date.isoformat(),
            r.instrument_name,
            _units(r.units),
            _status_label_for_row(r),
            _what_to_enter_for_row(r),
        ]
        for r in gains.incomplete_rows
        if r.possibly_112a
    ]
    schedule_ids = _unique_ids(
        [
            *[rid for r in gains.rows if r.section == "112A" for rid in r.rule_ids],
            *[rid for r in gains.incomplete_rows if r.possibly_112a for rid in r.rule_ids],
            *gains.exemption_order_rule_ids,
        ]
    )
    sections.append(
        section(
            "Schedule 112A",
            "<p>The full ITR Schedule 112A CSV is in <code>schedule_112a.csv</code>.</p>"
            + "<h3>Section 112A rows</h3>"
            + _html_table(
                ["Sale date", "Instrument", "ISIN", "Units", "Gain", "Evidence", "Reading"],
                schedule_rows,
                numeric={3, 4},
            )
            + "<h3>Rows that may belong in Schedule 112A but are incomplete</h3>"
            + _html_table(
                ["Sale date", "Instrument", "Units", "Status", "What to enter"],
                incomplete_112a,
                numeric={2},
            ),
            schedule_ids,
        )
    )

    # Same-day trades
    spec_rows = [
        [
            r.sell_date.isoformat(),
            r.instrument_name,
            _units(r.units),
            _money(r.buy_amount),
            _money(r.sale_amount),
            _money(r.gain),
            r.rule_evidence or "",
        ]
        for r in gains.speculative_rows
    ]
    spec_ids = _rule_ids_gains(gains, include_speculative=True)
    sections.append(
        section(
            "Same-day trades",
            f"<p>Net same-day speculative gain: {esc(_money(gains.speculative_gain))}. "
            f"Matches: {gains.speculative_rows_count}. {esc(SPECULATIVE_NOTE)}</p>"
            + _html_table(
                ["Date", "Instrument", "Units", "Buy amount", "Sale amount", "Gain", "Evidence"],
                spec_rows,
                numeric={2, 3, 4, 5},
            ),
            spec_ids,
        )
    )

    # Dividends by period (Form ITR-2, Schedule OS item 10)
    period_rows = [
        [
            q.label,
            q.start_date.isoformat(),
            q.end_date.isoformat(),
            _money(q.taxable_dividend),
            _money(q.exempt_dividend),
            _money(q.total_dividend),
        ]
        for q in income.dividend_quarters
    ]
    period_ids = _unique_ids(
        [
            *(
                _rule_ids_income(
                    income,
                    events=[
                        e
                        for e in income.events
                        if e.event_type in ("DIVIDEND", "DIVIDEND_REINVEST")
                    ],
                )
                or _rule_ids_income(income, include_notes=True)
            ),
            *income.dividend_period_rule_ids,
        ]
    )
    sections.append(
        section(
            "Dividends by period",
            f"<p class=\"note\">{esc(income.dividend_quarter_basis)}</p>"
            f"<p>Total dividends: taxable {esc(_money(income.taxable_dividend))}, "
            f"exempt {esc(_money(income.exempt_dividend))}, "
            f"total {esc(_money(income.total_dividend))}.</p>"
            + _html_table(
                ["Period", "From", "To", "Taxable", "Exempt", "Total"],
                period_rows,
                numeric={3, 4, 5},
            ),
            period_ids,
        )
    )

    # Other income
    income_rows = [
        [
            e.trade_date.isoformat(),
            e.instrument_name,
            e.kind,
            e.event_type,
            _money(e.amount),
            _money(e.taxable_amount),
            _money(e.exempt_amount),
            e.tax_bucket,
            e.rule_status or "",
        ]
        for e in income.events
    ]
    income_ids = _unique_ids(
        [*_rule_ids_income(income, include_notes=True), *income.dividend_period_rule_ids]
    )
    sections.append(
        section(
            "Dividends, SGB coupons and other income",
            f"<p>Total income: {esc(_money(income.total_income))}. "
            f"Unknown interest left out: {esc(_money(income.unknown_interest))}.</p>"
            + _html_table(
                ["Date", "Instrument", "Kind", "Type", "Amount", "Taxable", "Exempt", "Classification", "Rule status"],
                income_rows,
                numeric={4, 5, 6},
            ),
            income_ids,
        )
    )

    # Interest
    interest_rows = [
        [
            e.trade_date.isoformat(),
            e.instrument_name,
            e.kind,
            _money(e.amount),
            _money(e.taxable_amount),
            _money(e.exempt_amount),
            e.rule_status or "",
        ]
        for e in income.events
        if e.event_type == "INTEREST"
    ]
    interest_ids = _unique_ids(
        [
            *_rule_ids_income(
                income, events=[e for e in income.events if e.event_type == "INTEREST"]
            ),
            *_rule_ids_income(income, include_notes=True),
        ]
    )
    sections.append(
        section(
            "Interest",
            f"<p>Gross interest {esc(_money(income.gross_interest))}; "
            f"taxable {esc(_money(income.taxable_interest))}; "
            f"exempt {esc(_money(income.exempt_interest))}; "
            f"unknown {esc(_money(income.unknown_interest))}.</p>"
            + _html_table(
                ["Date", "Instrument", "Kind", "Amount", "Taxable", "Exempt", "Rule status"],
                interest_rows,
                numeric={3, 4, 5},
            ),
            interest_ids,
        )
    )

    # SGB coupons
    sgb_rows = [
        [
            e.trade_date.isoformat(),
            e.instrument_name,
            e.isin or "",
            _money(e.amount),
            _money(e.taxable_amount),
            e.rule_status or "",
        ]
        for e in income.events
        if e.event_type == "INTEREST" and e.kind == "sgb"
    ]
    sgb_ids = _unique_ids(
        [
            rid
            for e in income.events
            if e.event_type == "INTEREST" and e.kind == "sgb"
            for rid in e.rule_ids
        ]
    )
    sections.append(
        section(
            "SGB coupons",
            f"<p>Total SGB coupon interest: {esc(_money(income.sgb_interest))}. SGB interest is taxable.</p>"
            + _html_table(
                ["Date", "Instrument", "ISIN", "Amount", "Taxable", "Rule status"],
                sgb_rows,
                numeric={3, 4},
            ),
            sgb_ids,
        )
    )

    # EPF interest
    epf_rows = [
        [
            e.trade_date.isoformat(),
            e.instrument_name,
            _money(e.amount),
            _money(e.taxable_amount),
            _money(e.exempt_amount),
            e.tax_bucket,
            e.quality.state,
            e.rule_status or "",
        ]
        for e in income.events
        if e.event_type == "INTEREST" and e.kind == "epf"
    ]
    sections.append(
        section(
            "EPF taxable and exempt interest",
            f"<p>EPF taxable interest: {esc(_money(income.epf_taxable_interest))}; "
            f"EPF exempt interest: {esc(_money(income.epf_exempt_interest))}; "
            f"unknown split: {esc(_money(income.epf_unknown_interest))}.</p>"
            + _html_table(
                ["Date", "Instrument", "Amount", "Taxable", "Exempt", "Classification", "Quality", "Rule status"],
                epf_rows,
                numeric={2, 3, 4},
            ),
            _unique_ids([*income_ids, "loss_set_off_order"]),
        )
    )

    # Sales left out
    left_out_rows = [
        [
            r.sell_date.isoformat(),
            r.instrument_name,
            r.isin or "",
            _units(r.units),
            _money(r.sale_consideration),
            _money(r.actual_cost),
            _status_label_for_row(r),
            _what_to_enter_for_row(r),
            r.note or "",
        ]
        for r in gains.incomplete_rows
    ]
    sections.append(
        section(
            "Sales left out",
            "<p>These sales are left out of every total until the missing details are entered.</p>"
            + _html_table(
                ["Sale date", "Instrument", "ISIN", "Units", "Proceeds", "Cost", "Status", "What to enter", "Note"],
                left_out_rows,
                numeric={3, 4, 5},
            ),
            _rule_ids_gains(gains, include_incomplete=True),
        )
    )

    # Accounts and statement dates
    sections.append(
        section(
            "Accounts and statement dates covered",
            _html_table(
                [
                    "Account",
                    "Kind",
                    "Statement source",
                    "Coverage start",
                    "Coverage end",
                    "Statement date",
                    "Imported",
                ],
                account_rows(),
            ),
            [],
        )
    )

    # Rules used
    all_rule_rows = [
        [
            rule["id"],
            rule.get("section_label") or "",
            rule.get("evidence_label") or "",
            rule.get("anchor") or "",
            rule.get("sentence") or "",
        ]
        for rule in _rules_entries(all_rule_ids, gains.fy)
    ]
    sections.append(
        section(
            "Rules used",
            f"<p>Rule version: <code>{esc(RULE_VERSION)}</code>. "
            "Every rule this pack relies on is listed in <code>rules.csv</code>.</p>"
            + _html_table(
                ["Rule", "Section", "Evidence", "Reference", "Explanation"],
                all_rule_rows,
            ),
            all_rule_ids,
        )
    )

    css = f"""
    :root {{ color-scheme: light; }}
    * {{ box-sizing: border-box; }}
    html, body {{ margin: 0; padding: 0; background: #fff; color: #161816; }}
    body {{ font-family: Georgia, "Times New Roman", serif; font-size: 11pt; line-height: 1.4; }}
    main {{ max-width: 1080px; margin: 0 auto; padding: 22px 18px 36px; }}
    h1 {{ font-size: 25pt; margin: 0 0 4px; letter-spacing: -0.01em; }}
    h2 {{ font-size: 15pt; margin: 0 0 8px; }}
    h3 {{ font-size: 11.5pt; margin: 16px 0 6px; text-transform: uppercase; letter-spacing: 0.04em; }}
    p {{ margin: 6px 0; }}
    .subtitle, .muted, .note {{ color: #5f625d; }}
    .note {{ font-size: 10pt; }}
    code, .mono {{ font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 0.92em; overflow-wrap: anywhere; }}
    .sheet {{ margin: 0 0 26px; padding: 16px 18px 20px; border: 1px solid #cbc4b6; background: #fff; }}
    .cover {{ border-width: 2px; }}
    .cover-top {{ display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 14px; }}
    .status-box {{ border: 1px solid #cbc4b6; padding: 10px 12px; min-width: 190px; }}
    .status-big {{ font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 14pt; font-weight: 700; margin-bottom: 2px; }}
    .status {{ display: inline-block; border: 1px solid #cbc4b6; padding: 2px 8px; font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 9.5pt; font-weight: 700; white-space: nowrap; }}
    .status-incomplete {{ color: #7a1f16; border-color: #b83b2e; background: #fdecea; }}
    .status-complete {{ color: #136f4a; border-color: #136f4a; background: #eef8f2; }}
    .section-head {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; border-bottom: 2px solid #161816; padding-bottom: 6px; margin-bottom: 10px; }}
    .section-head h2 {{ margin: 0; }}
    dl.facts {{ display: grid; grid-template-columns: max-content 1fr; gap: 4px 14px; margin: 14px 0 12px; }}
    dl.facts dt {{ font-weight: 700; }}
    dl.facts dd {{ margin: 0; }}
    .table-wrap {{ max-width: 100%; overflow-x: auto; }}
    table {{ width: 100%; border-collapse: collapse; margin: 8px 0 14px; font-size: 9.5pt; }}
    table.wide {{ min-width: 700px; }}
    th, td {{ border-bottom: 1px solid #e4dfd4; padding: 4px 6px; text-align: left; vertical-align: top; overflow-wrap: break-word; word-break: normal; }}
    th {{ background: #f1eee7; font-weight: 700; }}
    td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
    ul {{ margin: 5px 0 10px 18px; padding: 0; }}
    li {{ margin: 0 0 5px; }}
    .pill {{ display: inline-block; border: 1px solid #cbc4b6; padding: 0 5px; font-size: 8.5pt; }}
    .footer {{ margin-top: 20px; padding-top: 8px; border-top: 1px solid #cbc4b6; color: #5f625d; font-size: 9.5pt; }}
    @page {{
      size: A4;
      margin: 16mm 9mm 20mm 9mm;
      @top-center {{
        content: {json.dumps(status_word)};
        font-family: Georgia, "Times New Roman", serif;
        font-size: 8.5pt;
        font-weight: 700;
        color: {"#7a1f16" if not complete else "#136f4a"};
      }}
      @bottom-center {{
        content: {json.dumps(RULES_DISCLAIMER)};
        font-family: Georgia, "Times New Roman", serif;
        font-size: 6.8pt;
        color: #5f625d;
      }}
    }}
    @media print {{
      body {{ font-size: 9pt; }}
      main {{ max-width: none; padding: 0; }}
      .sheet {{ border: 0; margin: 0; padding: 0; }}
      .sheet + .sheet {{ break-before: page; }}
      .table-wrap {{ overflow: visible; max-width: none; }}
      table, table.wide {{ min-width: 0; width: 100%; font-size: 7.6pt; }}
      th, td {{ padding: 2px 3px; overflow-wrap: break-word; word-break: normal; }}
      tr, li {{ break-inside: avoid; }}
      thead {{ display: table-header-group; }}
      h2, h3 {{ break-after: avoid; }}
    }}
    """
    return (
        "<!doctype html>\n"
        '<html lang="en"><head><meta charset="utf-8"><meta name="color-scheme" content="light">'
        f"<title>Chavanni tax pack — FY {esc(gains.fy)} — {esc(label)}</title>"
        f"<style>{css}</style></head><body>"
        "<main>"
        + "".join(cover_parts)
        + "".join(sections)
        + '<footer class="footer">'
        + f"<p>Rule version: <code>{esc(RULE_VERSION)}</code> · "
        + f"Status: {esc(status_word)} · Made on {esc(generated_at)} IST</p>"
        + f"<p>{esc(RULES_DISCLAIMER)}</p>"
        + "</footer></main></body></html>\n"
    )


@_masks_family_pans
def build_tax_pack(
    *,
    ledger: Ledger,
    gains: GainsReport,
    income: IncomeReport,
    generated_at: datetime | None = None,
) -> TaxPackResult:
    """Lay out one PAN and FY's reports as a zip; one call uses only the passed state."""
    pan = gains.pan
    fy = gains.fy
    pan_info = ledger.pans.get(pan)
    raw_label = pan_info.label if pan_info is not None else (mask_pan(pan) or "PAN")
    pan_id = pan_info.pan_id if pan_info is not None else None
    label = _masked_label(raw_label)
    person_label = label or mask_pan(pan)
    masked_pan = mask_pan(pan)
    if generated_at is None:
        now = now_ist()
    elif generated_at.tzinfo is None:
        now = generated_at.replace(tzinfo=IST)
    else:
        now = generated_at.astimezone(IST)
    generated_at_ist = now.strftime("%Y-%m-%d %H:%M:%S")
    gains_q = gains_report_quality(ledger, gains, pan_id=pan_id, tax=False)
    tax_q = gains_report_quality(ledger, gains, pan_id=pan_id, tax=True)
    unknown_figures = gains_unknown_figures(
        gains, gains_quality_state=gains_q.state, tax_quality_state=tax_q.state
    )
    display = gains_display_values(
        gains, gains_quality_state=gains_q.state, tax_quality_state=tax_q.state
    )
    section_totals = gain_section_totals_display(gains, unknown_figures)
    missing = missing_items(
        ledger, gains, income, tax_quality=tax_q, gains_quality=gains_q
    )
    unverified_figures = _unverified_figures(ledger, gains, income)
    complete = not missing
    missing_count = len(missing)

    files: dict[str, str] = {}
    files[SUMMARY_HTML] = _summary_html(
        ledger=ledger,
        gains=gains,
        income=income,
        label=person_label,
        masked_pan=masked_pan,
        generated_at=generated_at_ist,
        missing=missing,
        display=display,
        section_totals=section_totals,
        unverified_figures=unverified_figures,
    )
    files[CAPITAL_GAINS_CSV] = _build_capital_gains_csv_with_status(gains, complete, missing_count)
    files[CAPITAL_GAINS_TOTALS_CSV] = _build_capital_gains_totals_csv(
        gains, display, section_totals, complete, missing_count
    )
    files[SCHEDULE_112A_CSV] = _build_schedule_112a_csv(
        gains, complete=complete, missing_count=missing_count
    )
    files[SAME_DAY_TRADES_CSV] = _build_same_day_trades_csv(gains, complete, missing_count)
    files[DIVIDENDS_BY_QUARTER_CSV] = _build_dividends_by_quarter_csv(income, complete, missing_count)
    files[OTHER_INCOME_CSV] = _build_other_income_csv(income, complete, missing_count)
    files[INTEREST_CSV] = _build_interest_csv(income, complete, missing_count)
    files[SGB_COUPONS_CSV] = _build_sgb_coupons_csv(income, complete, missing_count)
    files[EPF_INTEREST_CSV] = _build_epf_interest_csv(income, complete, missing_count)
    files[SALES_LEFT_OUT_CSV] = _build_sales_left_out_csv(gains, complete, missing_count)
    files[ACCOUNTS_AND_STATEMENTS_CSV] = _build_accounts_csv(
        ledger, pan, fy, complete, missing_count
    )
    files[RULES_CSV] = _build_rules_csv(ledger, gains, income, complete, missing_count)
    files[TAX_TOTALS_CSV] = _build_tax_totals_csv(
        ledger, gains, income, display, complete, missing_count
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in PACK_FILES:
            assert name.isascii()
            zf.writestr(name, files[name].encode("utf-8"))
    return TaxPackResult(
        filename=tax_pack_filename(fy, raw_label, pan),
        zip_bytes=buf.getvalue(),
        complete=complete,
        missing_count=missing_count,
        missing=missing,
        generated_at_ist=generated_at_ist,
        files=PACK_FILES,
        unverified=unverified_figures,
    )


def _build_capital_gains_csv_with_status(
    gains: GainsReport, complete: bool, missing_count: int
) -> str:
    """Capital gains CSV with the pack-wide status (the route passes complete/missing_count)."""
    header = [
        "PAN",
        "FY",
        "Account",
        "Sell Event ID",
        "Lot ID",
        "Instrument",
        "ISIN",
        "Kind",
        "Scheme Basis",
        "Scheme Basis Source",
        "Acquisition Date",
        "Holding From",
        "Sale Date",
        "Holding Days",
        "Units",
        "Sale Consideration",
        "Transfer Expenses",
        "STT",
        "Actual Cost",
        "FMV 31-Jan-2018 Total",
        "Grandfathered",
        "Cost of Acquisition",
        "Gain",
        "Term",
        "Section",
        "Section Label",
        "Tax Rate %",
        "Rule Version",
        "Rule IDs",
        "Rule Evidence",
        "Rule Note",
        "Cost Source",
        "Assumptions",
        "Rule Explanation",
        "Bonus Stripping Loss Ignored",
        "Bonus Stripping Cost Adjustment",
        "Bonus Stripping Unallocated Loss",
        "Loss Not Set Off",
        "Unsupported",
        "Upper Limit",
        "Status",
    ]
    rows: list[list[object]] = []
    for r in gains.rows:
        rows.append(
            [
                _text(gains.pan),
                _text(gains.fy),
                _account_text(r.account_label),
                str(r.sell_event_id),
                str(r.lot_id),
                _name_text(r.instrument_name),
                _text(r.isin or ""),
                _text(r.kind),
                _text(r.scheme_basis),
                _text(r.basis_source),
                _text(r.acq_date.isoformat()),
                _text(r.holding_from.isoformat()),
                _text(r.sell_date.isoformat()),
                str(r.holding_days),
                _units(r.units),
                _money(r.sale_consideration),
                _money(r.transfer_expenses),
                _money(r.stt),
                _money(r.actual_cost),
                _fmv_text(r.fmv_2018_total, r.acq_date, r.split_date, complete=True),
                _yes_no(r.grandfathered),
                _money(r.cost_of_acquisition),
                _money(r.gain),
                _text(r.term),
                _text(r.section),
                _text(r.section_label or r.section),
                _rate_text(r.tax_rate_pct, complete=True, section=r.section),
                _text(r.rule_version),
                _text("; ".join(r.rule_ids)),
                _text(r.rule_evidence or ""),
                _text(r.rule_note or ""),
                _text(r.cost_source),
                _text(" | ".join(r.assumptions)),
                _text(_rule_explanation(r.rule_ids, gains.fy)),
                _money(r.bonus_stripping_loss_ignored),
                _money(r.bonus_stripping_cost_adjustment),
                _money(r.bonus_stripping_unallocated_loss),
                _yes_no(r.loss_not_set_off),
                _yes_no(r.unsupported),
                _yes_no(r.upper_limit),
                _text(_row_status(r)),
            ]
        )
    return _csv_text(
        header,
        rows,
        fy=gains.fy,
        complete=complete,
        missing_count=missing_count,
        rule_ids=_rule_ids_gains(gains, rows=gains.rows),
    )
