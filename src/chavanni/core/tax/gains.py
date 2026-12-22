"""Realized FIFO capital gains, grandfathering, Schedule 112A CSV export, and tax harvesting."""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from chavanni.core.account_labels import account_label as format_account_label
from chavanni.core.clock import today_ist
from chavanni.core.ledger.account_links import account_links, account_role
from chavanni.core.ledger.engine import (
    connected_shares,
    fy_bounds,
    indian_fy,
    isin_for_sale,
    latest_price,
    replay_lots,
    scheme_class_on,
)
from chavanni.core.ledger.fmv_2018 import (
    DUAL_LISTING_VALUE_NOTE,
    USER_VALUE_NOTE,
    unverified_rule_note,
)
from chavanni.core.ledger.fmv_2018 import USER_SOURCE as FMV_USER_SOURCE
from chavanni.core.ledger.models import (
    HUNDRED,
    ZERO,
    Ledger,
    LedgerEvent,
    PricePoint,
    ReplayResult,
)
from chavanni.core.ledger.quality import (
    COST_UNKNOWN,
    CUSTOM_ASSET_TAX_UNSUPPORTED,
    OPENING_BONUS_UNVERIFIED_NOTE,
    PURCHASE_DATE_UNKNOWN,
    SALE_PRICE_UNKNOWN,
    SGB_MATURITY_UNKNOWN,
    UNMATCHED_DISPOSAL,
    UNMATCHED_SALE_NOTE,
    USER_ENTERED_COST_KEY,
    effective_fmv_2018_per_unit,
    fmv_2018_value_for_instrument,
    is_bonus_credit,
)
from chavanni.core.log_redaction import mask_pans_in_text
from chavanni.core.rounding import to_paisa, without_noise
from chavanni.core.sgb import effective_sgb_details
from chavanni.core.tax.bonus_stripping import (
    bonus_stripping_applies,
    effective_record_date,
    harvest_loss_ignored_note,
    unlinked_statement_bonus_credits,
)
from chavanni.core.tax.fund_class import (
    GUESSED_NOTE,
    SOURCE_AMFI,
    SOURCE_GUESS,
    elss_status,
    requires_manual_tax,
)
from chavanni.core.tax.rules import (
    ESTIMATE_OMISSION_ORDER,
    ESTIMATE_OMISSION_TEXTS,
    EXEMPTION_ORDER_NOTE,
    EXEMPTION_ORDER_RULE_ID,
    GRANDFATHERING_DATE,
    RULE_VERSION,
    RULES_DISCLAIMER,
    SGB_MATURITY_UNKNOWN_NOTE,
    SGB_REDEMPTION_FROM_2026,
    account_holds_in_demat,
    add_months,
    classify_disposal,
    equity_ltcg_exemption,
    estimate_leaves_out,
    grandfathering_applies,
    lot_is_gain,
    lot_is_loss,
    ltcg_112a_rate,
    open_lot_term,
    rule_evidence_for,
    rule_sentence,
    rules_for,
    rules_payload,
    section_label,
)


@dataclass(frozen=True, slots=True)
class RealizedGainRow:
    sell_event_id: int
    lot_id: int
    account_id: int
    account_label: str
    instrument_id: int
    instrument_name: str
    isin: str | None
    kind: str
    scheme_basis: str
    acq_date: date
    sell_date: date
    holding_days: int
    # The date `holding_days` counts from: `acq_date`, or the split date for a gain on split shares.
    holding_from: date
    units: Decimal
    actual_cost: Decimal
    fmv_2018_total: Decimal | None
    grandfathered: bool
    cost_of_acquisition: Decimal
    sale_consideration: Decimal
    transfer_expenses: Decimal
    stt: Decimal
    gain: Decimal
    term: str  # LTCG | STCG | EXEMPT
    section: str  # 112A | 111A | 112 | 50AA | EXEMPT | SLAB
    tax_rate_pct: Decimal | None
    rule_version: str
    # Issue #23: the rules behind the row, its cost provenance, its assumptions and any unsupported
    # or upper-limit figure. `rule_ids` point into the one table in rules.py.
    rule_ids: tuple[str, ...] = ()
    section_label: str | None = None
    cost_source: str = "actual"  # actual | 31-Jan-2018 value | user-entered | unknown | nil
    assumptions: tuple[str, ...] = ()
    rule_evidence: str | None = None
    unsupported: bool = False
    upper_limit: bool = False
    unsupported_note: str | None = None
    # A loss that is not set off or carried forward (unverified SGB redemption exemption).
    loss_not_set_off: bool = False
    # Set when the term rests on a reading the docs mark "not verified": a gold bond treated as
    # listed or not listed, shares that went through a split, or a fund whose tax class is a guess;
    # also when bonus stripping applies (#62).
    rule_note: str | None = None
    # Bonus-stripping loss ignored on this row, the adjustment carried into its cost, and the
    # bonus-stripping note (e.g. unallocated loss, or unknown cost) (#62).
    bonus_stripping_loss_ignored: Decimal = ZERO
    bonus_stripping_cost_adjustment: Decimal = ZERO
    bonus_stripping_unallocated_loss: Decimal = ZERO
    bonus_stripping_note: str | None = None
    # True when a statement bonus credit makes the rule possibly apply and the loss is not settled (#125).
    bonus_stripping_pending: bool = False
    bonus_stripping_credit_date: date | None = None
    # Who decided `scheme_basis`: user | amfi | guess | kind. A guess is "not verified".
    basis_source: str = SOURCE_AMFI
    # Latest split/consolidation date of the lot, if any (used to decide grandfathering).
    split_date: date | None = None
    # Source of the 31-Jan-2018 value used for this row, when one was considered.
    fmv_2018_source: str | None = None
    # Carried 31-Jan-2018 value facts (set across a fund merger; see OpenLot).
    fmv_2018_per_unit: Decimal | None = None
    fmv_2018_carried: bool = False
    # A sale whose purchases may be from another demat while a broker link is unknown (#154).
    demat_link_note: str | None = None
    demat_link_account_id: int | None = None
    fmv_2018_source_instrument_id: int | None = None


def _note_with_guess(note: str | None, source: str) -> str | None:
    """Add the "class is a guess" note to a row's own note when its tax class is a guess."""
    if source != SOURCE_GUESS:
        return note
    if note and "class is a guess" in note.lower():
        return note
    return f"{note} {GUESSED_NOTE}" if note else GUESSED_NOTE


def _row_evidence(rule_ids: tuple[str, ...] | list[str]) -> str:
    """Evidence of a row's cited rules; a row that cites no rule at all is not verified."""
    return rule_evidence_for(rule_ids) or "unverified"


SALE_PRICE_NOTE = (
    "Your depository statement shows this as a sale on the exchange but lists no price. Import the "
    "broker's tradebook to record the sale with its real price."
)
MERGER_FRACTION_NOTE = (
    "The merger gave less than one new share, so no new share was credited. Enter the cash "
    "received for the fraction (if any) to work out the gain; until then the cost and gain stay "
    "unknown and are not lost."
)


# See docs/tax-rules.md#intraday-speculative
SPECULATIVE_RULE_STATUS = "not_verified"
SPECULATIVE_RULE_REF = "docs/tax-rules.md#intraday-speculative"
SPECULATIVE_NOTE = (
    "Not verified: matching same-day buys and sells in the same account before FIFO is not "
    "prescribed by the Income-tax Act, Rules or any circular (docs/tax-rules.md#intraday-speculative). "
    "Speculation income is taxed at slab rates and is not included in the capital-gains tax estimate "
    "because Chavanni does not know your slab. A speculation loss can be set off only against "
    "speculation profit, so it never reduces capital gains."
)


@dataclass(frozen=True, slots=True)
class SpeculativeGainRow:
    """One same-day intraday match in an account (issue #16, not verified).

    ``gain = sale_amount - sale_fees - buy_amount - buy_fees``. STT is split and shown separately,
    never deducted from the gain here (same convention as capital-gains rows). The row is kept out
    of every capital-gains total, tax estimate, 112A headroom, harvesting and Schedule 112A CSV.
    """

    buy_event_id: int
    sell_event_id: int
    account_id: int
    account_label: str
    instrument_id: int
    instrument_name: str
    isin: str | None
    kind: str
    scheme_basis: str
    buy_date: date
    sell_date: date
    units: Decimal
    buy_amount: Decimal
    buy_fees: Decimal
    buy_stt: Decimal
    sale_amount: Decimal
    sale_fees: Decimal
    sale_stt: Decimal
    gain: Decimal
    basis_source: str = SOURCE_AMFI
    rule_ids: tuple[str, ...] = ("speculative_same_day",)
    section_label: str | None = "Slab rate"
    cost_source: str = "actual"
    assumptions: tuple[str, ...] = ()
    rule_evidence: str | None = "unverified"


@dataclass(frozen=True, slots=True)
class IncompleteGainRow:
    """A sale (one FIFO slice or unmatched units) whose gain can't be worked out. It is listed,
    but left out of every total and tax estimate.

    `lot_id` is None when no earlier purchase matched the sale at all. `acq_date`, `section`,
    `term` and `holding_days` are None when the purchase date is unknown; `actual_cost` is None
    when the cost is unknown; `sale_consideration` is None when the sale price is unknown (a
    CDSL market-sale debit, which lists no price).
    """

    sell_event_id: int
    lot_id: int | None
    account_id: int
    account_label: str
    instrument_id: int
    instrument_name: str
    isin: str | None
    kind: str
    scheme_basis: str
    acq_date: date | None
    sell_date: date
    holding_days: int | None
    units: Decimal
    actual_cost: Decimal | None
    sale_consideration: Decimal | None
    transfer_expenses: Decimal
    stt: Decimal
    term: str | None
    section: str | None
    possibly_112a: bool
    reasons: tuple[str, ...]
    note: str | None
    basis_source: str = SOURCE_AMFI
    bonus_stripping_note: str | None = None
    bonus_stripping_pending: bool = False
    bonus_stripping_credit_date: date | None = None
    split_date: date | None = None
    rule_ids: tuple[str, ...] = ()
    section_label: str | None = None
    cost_source: str = "unknown"
    assumptions: tuple[str, ...] = ()
    rule_evidence: str | None = None
    unsupported: bool = False
    upper_limit: bool = False
    unsupported_note: str | None = None
    sale_price_note: str | None = None
    # Known rate for the known term and section when only the cost is missing (issue #28).
    tax_rate_pct: Decimal | None = None
    # Unknown-date units in the pool may have been sold first (issue #129).
    order_uncertain: bool = False
    order_source_event_id: int | None = None
    # Gain when both the cost and the sale amount are known (a custom asset sale left out for tax).
    gain: Decimal | None = None

    @property
    def status(self) -> str:
        """`needs_earlier_purchase`, `needs_sale_price`, `needs_cost`, `needs_purchase_date`,
        `needs_cost_and_purchase_date` or `work_this_out_by_hand`."""
        if CUSTOM_ASSET_TAX_UNSUPPORTED in self.reasons:
            return "work_this_out_by_hand"
        if UNMATCHED_DISPOSAL in self.reasons:
            return "needs_earlier_purchase"
        if SALE_PRICE_UNKNOWN in self.reasons:
            return "needs_sale_price"
        if SGB_MATURITY_UNKNOWN in self.reasons:
            if any(
                code in self.reasons
                for code in (
                    UNMATCHED_DISPOSAL,
                    SALE_PRICE_UNKNOWN,
                    COST_UNKNOWN,
                    PURCHASE_DATE_UNKNOWN,
                )
            ):
                return "needs_sgb_details_and_cost"
            return "needs_sgb_details"
        cost = COST_UNKNOWN in self.reasons
        when = PURCHASE_DATE_UNKNOWN in self.reasons
        if cost and when:
            return "needs_cost_and_purchase_date"
        return "needs_cost" if cost else "needs_purchase_date"


@dataclass(frozen=True, slots=True)
class GainSectionTotal:
    """One section and tax-rate group's sums, from the rows that are counted in totals."""

    section: str
    section_label: str
    tax_rate_pct: Decimal | None
    rate_label: str
    sale_consideration: Decimal | None
    cost_of_acquisition: Decimal | None
    transfer_expenses: Decimal | None
    gain: Decimal | None
    rows_count: int


# Figures the Tax page and pack show as unknown / "—" when the tax/quality state is unknown.
GAINS_DISPLAY_FIGURES = (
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


def gains_unknown_figures(
    report: GainsReport, *, gains_quality_state: str, tax_quality_state: str
) -> tuple[str, ...]:
    """The one decision on which figures are unknown / shown as "—" (API, page, pack, MCP)."""
    return unknown_figures(
        gains_quality_state=gains_quality_state,
        tax_quality_state=tax_quality_state,
        headroom_known=report.totals_complete and report.ltcg_112a_headroom is not None,
    )


def unknown_figures(
    *, gains_quality_state: str, tax_quality_state: str, headroom_known: bool
) -> tuple[str, ...]:
    """`gains_unknown_figures` for one report or for a family's added-up figures."""
    gains_unknown = gains_quality_state == "unknown"
    tax_unknown = tax_quality_state == "unknown"
    unknown: set[str] = set()
    if gains_unknown or tax_unknown:
        unknown.update(
            {
                "stcg_111a_gain",
                "stcg_slab_gain",
                "ltcg_112a_gain",
                "ltcg_112_gain",
                "exempt_gain",
            }
        )
    if tax_unknown:
        unknown.update(
            {
                "ltcg_112a_exemption_used",
                "ltcg_112a_exemption_left",
                "ltcg_112a_taxable",
                "ltcg_112a_headroom",
                "estimated_stcg_111a_tax",
                "estimated_ltcg_112a_tax",
                "estimated_ltcg_112_tax",
                "estimated_total_tax",
            }
        )
    if not headroom_known:
        unknown.add("ltcg_112a_headroom")
    return tuple(key for key in GAINS_DISPLAY_FIGURES if key in unknown)


def gains_display_values(
    report: GainsReport, *, gains_quality_state: str, tax_quality_state: str
) -> dict[str, Decimal | None]:
    """Raw report figures with None where the page shows "—" and the pack writes "unknown"."""
    unknown = set(
        gains_unknown_figures(
            report,
            gains_quality_state=gains_quality_state,
            tax_quality_state=tax_quality_state,
        )
    )
    raw: dict[str, Decimal] = {
        "stcg_111a_gain": report.stcg_111a_gain,
        "stcg_slab_gain": report.stcg_slab_gain,
        "ltcg_112a_gain": report.ltcg_112a_gain,
        "ltcg_112_gain": report.ltcg_112_gain,
        "exempt_gain": report.exempt_gain,
        "ltcg_112a_exemption_limit": report.ltcg_112a_exemption_limit,
        "ltcg_112a_exemption_used": report.ltcg_112a_exemption_used,
        "ltcg_112a_exemption_left": report.ltcg_112a_exemption_left,
        "ltcg_112a_taxable": report.ltcg_112a_taxable,
        "ltcg_112a_headroom": report.ltcg_112a_headroom,
        "estimated_stcg_111a_tax": report.estimated_stcg_111a_tax,
        "estimated_ltcg_112a_tax": report.estimated_ltcg_112a_tax,
        "estimated_ltcg_112_tax": report.estimated_ltcg_112_tax,
        "estimated_total_tax": report.estimated_total_tax,
    }
    return {key: None if key in unknown else raw[key] for key in GAINS_DISPLAY_FIGURES}


_SECTION_FIGURE = {
    "111A": "stcg_111a_gain",
    "112A": "ltcg_112a_gain",
    "112": "ltcg_112_gain",
    "SLAB": "stcg_slab_gain",
    "50AA": "stcg_slab_gain",
    "EXEMPT": "exempt_gain",
}


def gain_section_totals_display(
    report: GainsReport, unknown_figures: tuple[str, ...] | list[str]
) -> list[GainSectionTotal]:
    """Section/rate totals with all four figures None when that section's gain is unknown."""
    unknown = set(unknown_figures)
    out: list[GainSectionTotal] = []
    for total in report.section_totals:
        key = _SECTION_FIGURE.get(total.section)
        hide = key is not None and key in unknown
        out.append(
            replace(
                total,
                sale_consideration=None if hide else total.sale_consideration,
                cost_of_acquisition=None if hide else total.cost_of_acquisition,
                transfer_expenses=None if hide else total.transfer_expenses,
                gain=None if hide else total.gain,
            )
        )
    return out


@dataclass(frozen=True, slots=True)
class GainsReport:
    """Realized gains for one PAN and FY.

    Every total, the 112A headroom and the tax estimate cover all of the PAN's assets. `rows_filter`
    (an asset-type filter such as "stocks") only chooses which disposals are listed in `rows`.
    """

    fy: str
    pan: str
    rows: list[RealizedGainRow]
    stcg_111a_gain: Decimal
    stcg_slab_gain: Decimal
    ltcg_112a_gain: Decimal
    ltcg_112_gain: Decimal
    exempt_gain: Decimal
    ltcg_112a_exemption_limit: Decimal
    ltcg_112a_exemption_used: Decimal
    ltcg_112a_taxable: Decimal
    ltcg_112a_headroom: Decimal
    estimated_stcg_111a_tax: Decimal
    estimated_ltcg_112a_tax: Decimal
    estimated_ltcg_112_tax: Decimal
    rows_filter: str = "all"
    # Sales left out of every total above because a lot's cost or purchase date is unknown.
    # `incomplete_rows` follows `rows_filter`; `excluded_sales_count` counts the whole PAN.
    incomplete_rows: list[IncompleteGainRow] = field(default_factory=list)
    excluded_sales_count: int = 0
    # Same-day speculative/intraday matches (issue #16): separate from all capital-gains figures.
    # `speculative_rows` follows `rows_filter`; `speculative_gain` and `speculative_rows_count`
    # cover the whole PAN.
    speculative_rows: list[SpeculativeGainRow] = field(default_factory=list)
    speculative_gain: Decimal = ZERO
    speculative_rows_count: int = 0
    # Sales in `rows` (the whole PAN, whatever `rows_filter` is) whose tax class is a guess. Their
    # section and rate, and so every total above, are "not verified".
    guessed_class_count: int = 0
    # Set when a sale counted in the totals has a `rule_note`: the tax estimate and the 112A headroom
    # then rest on that reading too. Covers the whole PAN, whatever `rows_filter` lists.
    estimate_note: str | None = None
    # What the tax estimate leaves out, in order; only entries that can matter for this page (#23).
    estimate_leaves_out: tuple[str, ...] = ()
    # FY 2024-25 exemption-order reading, attached to the exemption and estimated tax only when
    # both rate sides have net taxable gains and the exemption does not cover everything.
    exemption_order_rule_ids: tuple[str, ...] = ()
    exemption_order_rule_evidence: str | None = None
    exemption_order_note: str | None = None
    # Sale value, cost, expenses and gain by section and rate, from counted rows.
    section_totals: list[GainSectionTotal] = field(default_factory=list)

    @property
    def ltcg_112a_exemption_left(self) -> Decimal:
        """Unused part of the annual Section 112A exemption, as the Tax page and pack show it."""
        return self.ltcg_112a_exemption_limit - self.ltcg_112a_exemption_used

    @property
    def estimated_total_tax(self) -> Decimal:
        """All three estimated capital-gains tax figures added once, for the Tax page and pack."""
        return (
            self.estimated_stcg_111a_tax
            + self.estimated_ltcg_112a_tax
            + self.estimated_ltcg_112_tax
        )

    @property
    def totals_complete(self) -> bool:
        return self.excluded_sales_count == 0


@dataclass(frozen=True, slots=True)
class HarvestWarning:
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class HarvestSuggestion:
    """One option to discuss: sell `units` of the oldest units of one account and instrument.

    The figures come from the app's own replay and realized-gains code with an in-memory sell
    event on `sale_date` at `price`, so recording that sale gives the same result to the paisa.
    `short_term_gain` and `long_term_gain` are signed sums of the sale's rows (one may be a loss
    while the other is a gain); `total_gain` is their sum.
    """

    account_id: int
    account_label: str
    instrument_id: int
    instrument_name: str
    isin: str | None
    kind: str
    scheme_basis: str
    scheme_basis_source: str
    sale_date: date
    price: Decimal
    price_date: date
    sale_amount: Decimal
    units: Decimal
    short_term_gain: Decimal
    long_term_gain: Decimal
    total_gain: Decimal
    warnings: tuple[HarvestWarning, ...] = ()
    rule_notes: tuple[str, ...] = ()
    bonus_stripping_adjustment: Decimal = ZERO
    bonus_stripping_note: str | None = None
    # (acquisition date, split date, carried FMV/unit, carried flag, source fund) of sold lots.
    sold_lots: tuple[tuple[date, date | None, Decimal | None, bool, int | None], ...] = ()
    rule_ids: tuple[str, ...] = ()
    rule_evidence: str | None = None
    assumptions: tuple[str, ...] = ()
    section_labels: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HarvestReason:
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class HarvestLeftOut:
    """One holding left out of suggestions, with all its reasons together."""

    account_id: int
    account_label: str
    instrument_id: int
    instrument_name: str
    isin: str | None
    kind: str
    units: Decimal
    reasons: tuple[HarvestReason, ...]
    locked_units: Decimal = ZERO
    unlocks_on: date | None = None
    unlocks_last_on: date | None = None


HARVEST_OPTION_NOTE = (
    "These are options to discuss with a tax adviser, not advice. Each figure uses Chavanni's "
    "recorded prices and the app's own tax calculation, and leaves out costs it does not know "
    "(such as exit load). No chartered accountant or other tax professional has reviewed them."
)
SEPARATE_LISTS_NOTE = (
    "Gain suggestions and loss suggestions are worked out separately, not together."
)
HEADROOM_UNKNOWN_NOTE = (
    "ltcg_112a_headroom is null: some sales need a cost, purchase date or sale price, or an "
    "earlier purchase on record (excluded_sales_count), and each may hold a gain or a loss, so "
    "the Section 112A room left is unknown until they are resolved."
)
_GUESSED_DEPENDENT_REASON = (
    "Not verified: the tax result depends on this fund's tax class, which is a guess. Set the "
    "class on the holding or wait for the AMFI category before treating it as an option."
)


@dataclass(frozen=True, slots=True)
class TaxHarvestReport:
    """Harvesting options for one PAN and FY, from the same calculation as the Tax page.

    The realized figures and the 112A headroom cover all of the PAN's assets. `rows_filter` only
    chooses which suggestions and left-out entries are listed.
    """

    fy: str
    pan: str
    ltcg_112a_realized: Decimal
    ltcg_112a_limit: Decimal
    ltcg_112a_headroom: Decimal
    stcg_realized: Decimal
    gain_suggestions: list[HarvestSuggestion]
    loss_suggestions: list[HarvestSuggestion]
    left_out: list[HarvestLeftOut]
    rows_filter: str = "all"
    excluded_sales_count: int = 0
    estimate_note: str | None = None
    loss_offset_note: str | None = None
    option_note: str = HARVEST_OPTION_NOTE
    separate_lists_note: str = SEPARATE_LISTS_NOTE
    headroom_note: str | None = None
    year_note: str | None = None
    estimate_leaves_out: tuple[str, ...] = ()
    exemption_order_rule_ids: tuple[str, ...] = ()
    exemption_order_rule_evidence: str | None = None
    exemption_order_note: str | None = None

    @property
    def totals_complete(self) -> bool:
        return self.excluded_sales_count == 0


@dataclass(frozen=True, slots=True)
class _TrialMetrics:
    valid: bool = True
    invalid_code: str | None = None
    invalid_reason: str | None = None
    total_tax: Decimal = ZERO
    slab_gain: Decimal = ZERO
    sale_short_gain: Decimal = ZERO
    sale_long_gain: Decimal = ZERO
    sale_lt112a_gain: Decimal = ZERO
    independent: bool = True

def _estimate_note(rows: list[RealizedGainRow], fy: str) -> str | None:
    """Say what the estimated tax and the tax-free room rest on when a counted sale is not verified.

    One line covers every reason a counted sale is marked not verified: a guessed fund class, split
    shares, a gold bond treated as not listed, and bonus stripping. A sale with more than one reason
    is counted in every group it belongs to.
    """
    def base_note(r: RealizedGainRow) -> str:
        note = unverified_rule_note(r.rule_note)
        if not note:
            return ""
        bonus = r.bonus_stripping_note or ""
        if bonus and note.endswith(bonus):
            return note[: -len(bonus)].strip()
        return note

    flagged: list[tuple[RealizedGainRow, str]] = []
    bonus_sales: set[int] = set()
    pending_bonus_sales: set[int] = set()
    for r in rows:
        if r.term == "EXEMPT":
            continue
        base = base_note(r)
        if base:
            flagged.append((r, base))
        if (
            r.bonus_stripping_note
            or r.bonus_stripping_loss_ignored != ZERO
            or r.bonus_stripping_cost_adjustment != ZERO
            or r.bonus_stripping_unallocated_loss != ZERO
        ):
            if getattr(r, "bonus_stripping_pending", False):
                pending_bonus_sales.add(r.sell_event_id)
            else:
                bonus_sales.add(r.sell_event_id)

    parts: list[str] = []
    if flagged:
        sales = {r.sell_event_id for r, _base in flagged}
        guessed = {
            r.sell_event_id
            for r, _base in flagged
            if r.basis_source == SOURCE_GUESS
        }
        split = {
            r.sell_event_id
            for r, base in flagged
            if "split" in base.lower()
        }
        dual = {
            r.sell_event_id
            for r, base in flagged
            if "lower of the nse and bse highs" in base.lower()
        }
        demat = {
            r.sell_event_id
            for r, base in flagged
            if getattr(r, "demat_link_note", None) and "another demat" in base.lower()
        }
        other = sales - guessed - split - dual - demat
        n = len(sales)
        sale_word = "sale" if n == 1 else "sales"
        if demat and not guessed and not split and not dual and not other:
            parts.append(
                f"Not verified: the estimated tax counts {n} {sale_word} whose broker's demat is "
                "not known. Choose it in Settings; another demat can change the gain and term."
            )
        elif guessed and not split and not other and not dual and not demat:
            parts.append(
                f"Not verified: the estimated tax counts {n} {sale_word} whose fund class is a guess. "
                "At a gain the class with more tax is used; a loss after 12 months uses section 112. "
                "Tax-free room uses the same reading."
            )
        elif dual and not guessed and not split and not other and not demat:
            parts.append(
                f"Not verified: the estimated tax counts {n} {sale_word} whose 31-Jan-2018 value uses "
                "the lower of the NSE and BSE highs."
            )
        elif not guessed and not split and not dual and not demat:
            parts.append(
                f"Not verified: the estimated tax counts {n} {sale_word} whose holding period no "
                "official source settles. Another reading could raise tax and lower room."
            )
        elif not guessed and not dual and not demat:
            parts.append(
                f"Not verified: the estimated tax counts {n} {sale_word} whose holding period no "
                "official source settles (split shares). Another reading could raise tax and lower room."
            )
        else:
            bits: list[str] = []
            if guessed:
                bits.append(f"{len(guessed)} whose fund class is a guess")
            if split:
                bits.append(f"{len(split)} of split shares")
            if dual:
                bits.append(
                    f"{len(dual)} whose 31-Jan-2018 value uses the lower of the NSE and BSE highs"
                )
            if demat:
                bits.append(f"{len(demat)} whose broker's demat is not known")
            if other:
                bits.append(f"{len(other)} whose holding period no official source settles")
            parts.append(
                f"Not verified: the estimated tax counts {n} {sale_word} whose term, fund class or "
                f"31-Jan-2018 value no official source settles: {'; '.join(bits)}. Another reading "
                "could raise tax and lower room."
            )
    if bonus_sales:
        m = len(bonus_sales)
        parts.append(
            f"Not verified: the estimated tax counts {m} sale{'' if m == 1 else 's'} affected by "
            "bonus stripping, whose spreading or transfer treatment no official source settles."
        )
    if pending_bonus_sales:
        m = len(pending_bonus_sales)
        parts.append(
            f"Not verified: the estimated tax counts {m} sale{'' if m == 1 else 's'} where the "
            "bonus-stripping rule may apply to a statement bonus credit; the loss is not settled "
            "until the bonus is saved with its record date."
        )
    unsupported_sales = {r.sell_event_id for r in rows if getattr(r, "unsupported", False)}
    if unsupported_sales:
        m = len(unsupported_sales)
        parts.append(
            f"Unsupported: the estimated tax counts {m} sale{'' if m == 1 else 's'} needing "
            "indexation before 23 Jul 2024, which is not applied; the figure is an unindexed "
            "upper limit where valid."
        )
    same_day_sales = {
        r.sell_event_id
        for r in rows
        if r.term != "EXEMPT" and "speculative_same_day" in r.rule_ids
    }
    if same_day_sales:
        m = len(same_day_sales)
        parts.append(
            f"Not verified: the estimated tax counts {m} sale{'' if m == 1 else 's'} whose lots "
            "depend on same-day buy and sell matching."
        )
    undated_sales = {
        r.sell_event_id
        for r in rows
        if r.term != "EXEMPT" and "holding_undated_units" in r.rule_ids
    }
    if undated_sales:
        m = len(undated_sales)
        parts.append(
            f"Not verified: the estimated tax counts {m} sale{'' if m == 1 else 's'} whose units "
            "depend on older units with a missing purchase date."
        )
    return " ".join(parts) if parts else None


def _join_notes(*notes: str | None) -> str | None:
    kept = [n for n in notes if n]
    return " ".join(kept) if kept else None


def _csv_safe(val: object) -> str:
    s = str(val if val is not None else "")
    if s and (s[0] in ("=", "+", "-", "@", "\t", "\r") or s.lstrip(" ").startswith(("=", "+", "-", "@"))):
        return "'" + s
    return s


def _section_totals(rows: list[RealizedGainRow]) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Net gain per bucket: (111A STCG, slab STCG incl. 50AA, 112A LTCG, 112 LTCG)."""
    counted = [r for r in rows if not getattr(r, "loss_not_set_off", False)]
    stcg_111a = sum((r.gain for r in counted if r.section == "111A"), ZERO)
    stcg_slab = sum((r.gain for r in counted if r.section in ("50AA", "SLAB")), ZERO)
    ltcg_112a = sum((r.gain for r in counted if r.section == "112A"), ZERO)
    ltcg_112 = sum((r.gain for r in counted if r.section == "112"), ZERO)
    return stcg_111a, stcg_slab, ltcg_112a, ltcg_112


_SECTION_ORDER = {"111A": 0, "SLAB": 1, "50AA": 1, "112A": 2, "112": 3, "EXEMPT": 4}


def _section_totals_by_rate(rows: list[RealizedGainRow], fy: str) -> list[GainSectionTotal]:
    """Sale value, cost, expenses and gain per section and rate from counted rows."""
    groups: dict[tuple[str, Decimal | None], list[RealizedGainRow]] = {}
    for row in rows:
        if getattr(row, "loss_not_set_off", False):
            continue
        section = "SLAB" if row.section in ("SLAB", "50AA") else row.section
        groups.setdefault((section, row.tax_rate_pct), []).append(row)

    def summed(items: list[RealizedGainRow], field_name: str) -> Decimal | None:
        values = [getattr(r, field_name) for r in items]
        if any(v is None for v in values):
            return None
        return to_paisa(sum(values, ZERO))

    # When every sale is left out there are no counted rows: still list the standard sections so
    # they appear as unknown on the page and in the pack, never as 0.00.
    if not groups:
        for std in ("111A", "SLAB", "112A", "112", "EXEMPT"):
            groups[(std, None)] = []
    out: list[GainSectionTotal] = []
    for (section, rate), items in sorted(
        groups.items(),
        key=lambda kv: (
            _SECTION_ORDER.get(kv[0][0], 9),
            kv[0][0],
            kv[0][1] is None,
            kv[0][1] if kv[0][1] is not None else ZERO,
        ),
    ):
        first = items[0] if items else None
        if section == "SLAB":
            sec_label = "STCG slab (including s.50AA / s.76)"
        elif first is not None:
            sec_label = first.section_label or section_label(section, fy) or section
        else:
            sec_label = section_label(section, fy) or section
        rate_label = "not applicable" if rate is None else f"{rate.normalize():f}%"
        out.append(
            GainSectionTotal(
                section=section,
                section_label=sec_label,
                tax_rate_pct=rate,
                rate_label=rate_label,
                sale_consideration=summed(items, "sale_consideration"),
                cost_of_acquisition=summed(items, "cost_of_acquisition"),
                transfer_expenses=summed(items, "transfer_expenses"),
                gain=summed(items, "gain"),
                rows_count=len(items),
            )
        )
    return out


# Capital-loss set-off. The Act does not say in what order a loss goes against gains taxed at
# different rates, so the order is an assumption and is labelled "not verified".
# See docs/tax-rules.md#loss-set-off
LOSS_SET_OFF_RULE_STATUS = "not_verified"
LOSS_SET_OFF_RULE_REF = "docs/tax-rules.md#loss-set-off"
LOSS_SET_OFF_NOTE = (
    "Not verified: the Act doesn't say which gains a loss goes against first when they are taxed at "
    "different rates. Short-term results taxed at the same rate are netted first, and so are "
    "long-term ones, as in Form ITR-2. Each net loss then goes against the lowest-taxed eligible "
    "gains first (a long-term loss can't go against short-term gains): equity LTCG (112A), then "
    "lower rates before higher ones, and slab-rate gains last. The tax on filing may be lower "
    "(docs/tax-rules.md#loss-set-off)."
)

def loss_set_off_note(fy: str) -> str:
    """The loss set-off note for a FY, with the right Act's section number."""
    return (
        "Not verified: the Act doesn't say which gains a loss goes against first when they are taxed at "
        "different rates. Short-term results taxed at the same rate are netted first, and so are "
        "long-term ones, as in Form ITR-2. Each net loss then goes against the lowest-taxed eligible "
        "gains first (a long-term loss can't go against short-term gains): "
        f"equity LTCG {section_label('112A', fy) or '112A'}, then lower rates before higher ones, and "
        "slab-rate gains last. The tax on filing may be lower (docs/tax-rules.md#loss-set-off)."
    )


_SHORT_TERM = ("111A", "SLAB")
_LONG_TERM = ("112A", "112")
# Which set-off bucket a row's section belongs to. Exempt rows take no part.
_BUCKET = {"111A": "111A", "112A": "112A", "112": "112", "SLAB": "SLAB", "50AA": "SLAB"}
_Group = tuple[str, Decimal | None]  # (bucket, rate_pct); slab gains have no rate


@dataclass(frozen=True, slots=True)
class SetOff:
    """Result of setting the year's losses off against its gains (not rounded)."""

    tax_111a: Decimal
    tax_112a: Decimal
    tax_112: Decimal
    ltcg_112a_after_losses: Decimal  # the 112A gain the exemption is applied to
    # Slab-rate gain left after losses, in the loss order that leaves more of it. Its tax isn't in
    # the estimate (the slab is unknown), so the headroom checks it separately.
    slab_left: Decimal
    # Net s.112A gain left after losses, by rate (10% and 12.5% in FY 2024-25).
    ltcg_112a_by_rate: tuple[tuple[Decimal | None, Decimal], ...] = ()

    @property
    def total_tax(self) -> Decimal:
        return self.tax_111a + self.tax_112a + self.tax_112


def exemption_order_applies(so: SetOff, limit: Decimal, fy: str) -> bool:
    """True when the FY 2024-25 exemption allocation changes tax.

    The order matters only when net s.112A gains remain at both 10% and 12.5% after loss set-off
    and the single ₹1,25,000 exemption does not cover all of them.
    """
    if fy != "2024-25":
        return False
    by_rate = {rate: amount for rate, amount in so.ltcg_112a_by_rate if amount > ZERO}
    low = by_rate.get(Decimal("10"), ZERO)
    high = by_rate.get(Decimal("12.5"), ZERO)
    return low > ZERO and high > ZERO and low + high > limit


def _raw_groups(rows: list[RealizedGainRow]) -> dict[_Group, Decimal]:
    groups: dict[_Group, Decimal] = defaultdict(Decimal)
    for r in rows:
        if getattr(r, "loss_not_set_off", False):
            continue
        bucket = _BUCKET.get(r.section)
        if bucket is not None:
            groups[(bucket, None if bucket == "SLAB" else r.tax_rate_pct)] += r.gain
    return groups


def _gain_groups(rows: list[RealizedGainRow]) -> dict[_Group, Decimal]:
    """Net gain per (bucket, rate), netted as Schedule CG of Form ITR-2 does. Negative is a loss.

    The form adds up gains and losses of the same term and rate before any set-off between rates.
    Sections 112 and 112A share one such group when their rate is the same (12.5%).
    """
    return _net_same_rate_ltcg(_raw_groups(rows))


def _net_same_rate_ltcg(groups: Mapping[_Group, Decimal]) -> dict[_Group, Decimal]:
    """Net a 112A result with a 112 result of the opposite sign at the same rate."""
    out = defaultdict(Decimal, groups)
    for bucket, rate in groups:
        a, b = out[("112A", rate)], out[("112", rate)]
        if bucket == "112A" and (a > ZERO) != (b > ZERO):
            used = min(abs(a), abs(b))
            out[("112A", rate)] -= used if a > ZERO else -used
            out[("112", rate)] -= used if b > ZERO else -used
    return out


def _set_off(groups: dict[_Group, Decimal], limit: Decimal) -> SetOff:
    """The one place that holds the order in which losses are set off. Not verified.

    `groups` are already netted within each rate (`_gain_groups`). Each net loss then goes against
    the lowest-taxed eligible gain first. The order of the gains:

    1. 112A gains, lower rate first. The exemption comes after the losses. A loss against the
       112A gain saves the 112A rate on the part above the exemption and nothing on the part the
       exemption covers, and that covered part is the last part a loss reaches. Once the taxed
       part is used up, the rest of the 112A gain is taxed at zero, so the whole 112A gain is the
       lowest-taxed (its rate is no higher than any other rate in the rule table).
    2. 112 and 111A gains by rate, lowest first (long-term before short-term at the same rate).
    3. Slab-rate gains, taxed at the highest slab, last.

    A short-term loss (111A or slab) can use any gain, a long-term loss (112 or 112A) only
    long-term gains, so which kind goes first can change the result: a short-term loss that takes
    the lowest-taxed long-term gain can leave a long-term loss with nothing to use, and a
    long-term loss that goes first can push a short-term loss onto a cheaper gain than it would
    take otherwise. Both orders are tried and the one with more tax is used, so the estimate is
    never lower than either (and, checked by brute force on small cases, never lower than any
    mix of the two). Losses come before the 112A exemption.
    """
    short_loss = sum((-g for (b, _), g in groups.items() if g < 0 and b in _SHORT_TERM), ZERO)
    long_loss = sum((-g for (b, _), g in groups.items() if g < 0 and b in _LONG_TERM), ZERO)
    infinity = Decimal("Infinity")
    pools = sorted(
        ((b, rate) for (b, rate), g in groups.items() if g > 0),
        key=lambda p: (p[0] != "112A", infinity if p[1] is None else p[1], p[0] not in _LONG_TERM),
    )

    def run(losses: list[tuple[Decimal, tuple[str, ...]]]) -> SetOff:
        left = {p: groups[p] for p in pools}
        for loss, buckets in losses:
            for pool in pools:
                if pool[0] in buckets and loss > ZERO:
                    used = min(loss, left[pool])
                    left[pool] -= used
                    loss -= used

        def tax(bucket: str) -> Decimal:
            return sum((g * rate / HUNDRED for (b, rate), g in left.items() if b == bucket and rate), ZERO)

        # The 112A exemption takes the lowest-rate gain first, so the dearer gain stays taxed.
        exemption = max(ZERO, limit)
        tax_112a = after_losses = ZERO
        for pool in (p for p in pools if p[0] == "112A"):
            covered = min(exemption, left[pool])
            exemption -= covered
            after_losses += left[pool]
            tax_112a += (left[pool] - covered) * (pool[1] or ZERO) / HUNDRED
        slab_left = sum((g for (b, _), g in left.items() if b == "SLAB"), ZERO)
        by_rate = tuple(
            (pool[1], left[pool])
            for pool in pools
            if pool[0] == "112A" and left[pool] > ZERO
        )
        return SetOff(tax("111A"), tax_112a, tax("112"), after_losses, slab_left, by_rate)

    anything = (*_SHORT_TERM, *_LONG_TERM)
    short_first = run([(short_loss, anything), (long_loss, _LONG_TERM)])
    long_first = run([(long_loss, _LONG_TERM), (short_loss, anything)])

    result = long_first if long_first.total_tax > short_first.total_tax else short_first
    return replace(result, slab_left=max(short_first.slab_left, long_first.slab_left))


def set_off_losses(rows: list[RealizedGainRow], limit: Decimal) -> SetOff:
    """Set the losses of `rows` off against their gains and apply the 112A exemption `limit`."""
    return _set_off(_gain_groups(rows), limit)


def estimate_capital_gains_tax(
    rows: list[RealizedGainRow], limit: Decimal
) -> tuple[Decimal, Decimal, Decimal]:
    """Estimated tax `(111A, 112A, 112)` after loss set-off and the 112A exemption `limit`."""
    so = set_off_losses(rows, limit)
    return to_paisa(so.tax_111a), to_paisa(so.tax_112a), to_paisa(so.tax_112)


def ltcg_112a_headroom(rows: list[RealizedGainRow], limit: Decimal, rate_pct: Decimal) -> Decimal:
    """Most new 112A gain, taxed at `rate_pct`, that can be realized without more tax.

    "More tax" is a higher estimate, or more slab-rate gain left after losses: its tax isn't in the
    estimate, but a new gain that takes a loss away from it still costs the user money.

    It is found from `_set_off` itself, so it cannot disagree with the estimate: adding a 112A gain
    never lowers the tax and, past the headroom, raises it. New 112A gains go first in the set-off
    order, so they also take losses from other gains; the headroom stops where that raises the tax.
    """
    # See docs/tax-rules.md#section-112a-exemption and docs/tax-rules.md#loss-set-off
    raw = _raw_groups(rows)
    base = _set_off(_net_same_rate_ltcg(raw), limit)
    losses = sum((-g for g in raw.values() if g < 0), ZERO)
    new_group: _Group = ("112A", rate_pct)

    def tax_unchanged(paise: int) -> bool:
        more = defaultdict(Decimal, raw)
        more[new_group] += Decimal(paise) / 100
        so = _set_off(_net_same_rate_ltcg(more), limit)
        return so.total_tax <= base.total_tax and so.slab_left <= base.slab_left

    # Above the exemption plus every loss, the new gain is taxed whatever the set-off does.
    low, high = 0, int((max(ZERO, limit) + losses) * 100) + 100
    while low < high:
        mid = (low + high + 1) // 2
        if tax_unchanged(mid):
            low = mid
        else:
            high = mid - 1
    return Decimal(low) / 100


BONUS_STRIPPING_COST_SOURCE = "Loss moved to the bonus units under the bonus-stripping rule"
_COST_SOURCE_ASSUMPTIONS = {
    "actual": "Cost is the actual amount paid including purchase fees.",
    "31-Jan-2018 value": "Cost uses the higher of the actual cost and the 31-Jan-2018 value.",
    "user-entered": "The cost was entered by you.",
    "unknown": "The cost is unknown.",
    "nil": "Bonus shares or units have nil cost.",
    BONUS_STRIPPING_COST_SOURCE: (
        "The ignored loss on the original sale was added to these bonus units under the "
        "bonus-stripping rule."
    ),
}


def _assumptions_for(
    rule_ids: tuple[str, ...] | list[str],
    cost_source: str | None,
    extra: tuple[str, ...] = (),
    *,
    cost_assumption: str | None = None,
) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()

    def add(text: str) -> None:
        if text and text not in seen:
            seen.add(text)
            out.append(text)

    for rule in rules_for(tuple(rule_ids)):
        for item in rule.assumptions:
            add(item)
    if cost_assumption:
        add(cost_assumption)
    elif cost_source and cost_source in _COST_SOURCE_ASSUMPTIONS:
        add(_COST_SOURCE_ASSUMPTIONS[cost_source])
    for item in extra:
        add(item)
    return tuple(out)


def _origin_event(m, events_by_id):
    """The acquisition event that opened this lot (before any transfer or merger move)."""
    event_id = getattr(m, "origin_event_id", None)
    if event_id is None:
        event_id = m.lot_id
    return events_by_id.get(event_id)


def _transfer_rule_ids(m) -> tuple[str, ...]:
    return tuple(getattr(m, "transfer_rule_ids", ()) or ())


def _match_link(rep, m) -> tuple[str | None, int | None]:
    """The demat-link note of a match, unless undated units keep their own mark (#154)."""
    note = getattr(m, "link_note", None)
    account = getattr(m, "link_account_id", None)
    if note is None and not getattr(m, "order_uncertain", False):
        linked = getattr(rep, "link_notes", {}).get(m.sell_event_id)
        if linked is not None:
            note, account = linked
    if getattr(m, "order_uncertain", False):
        return None, None
    return note, account


def _cost_source_for_match(m, *, grandfathered: bool = False, event=None) -> str:
    """Where a row's acquisition cost came from (#23 fix round)."""
    # Unknown first: a bonus lot whose cost cannot be worked out is unknown, never nil.
    if not getattr(m, "cost_known", True):
        return "unknown"
    if grandfathered:
        return "31-Jan-2018 value"
    if getattr(m, "bonus_stripping_adjustment", ZERO) > ZERO:
        return BONUS_STRIPPING_COST_SOURCE
    if m.lot_event_type == "BONUS" or getattr(m, "bonus_action_id", None) is not None:
        return "nil"
    if event is not None:
        detail = event.detail if isinstance(event.detail, dict) else {}
        if detail.get(USER_ENTERED_COST_KEY) is True:
            return "user-entered"
        if event.source_kind == "manual" and event.event_type in ("OPENING_LOT", "TRANSFER_IN"):
            return "user-entered"
        if is_bonus_credit(detail) and to_paisa(m.cost_amount + m.allocated_acq_fees) == ZERO:
            return "nil"
    return "actual"


def _omission_ids_for(
    rows: list[RealizedGainRow],
    speculative_all: list[SpeculativeGainRow],
    fy: str,
    *,
    estimated_tax_total: Decimal,
    speculative_gain: Decimal,
    taxable_112a: Decimal,
) -> tuple[str, ...]:
    """The leaves-out entries that can matter for what this page shows (#23)."""
    ids: list[str] = []
    slab_rows = any(r.section in ("50AA", "SLAB") for r in rows)
    slab_positive = any(r.section in ("50AA", "SLAB") and r.gain > ZERO for r in rows) or speculative_gain > ZERO
    tax_possible = estimated_tax_total > ZERO or slab_positive
    if tax_possible:
        ids.extend(["surcharge", "cess", "tds_advance_tax"])
    if slab_rows or speculative_all:
        ids.append("slab_gains")
    if any(
        r.term != "EXEMPT" and r.gain > ZERO and not getattr(r, "loss_not_set_off", False)
        for r in rows
    ):
        ids.append("brought_forward_capital_losses")
    if speculative_gain > ZERO:
        ids.append("brought_forward_speculation_losses")
    if any(r.section in ("111A", "112A") and r.gain > ZERO for r in rows) or taxable_112a > ZERO:
        ids.append("basic_exemption")
    if any(r.section in ("111A", "112A") for r in rows):
        ids.append("stt_conditions")
    if any(r.unsupported for r in rows):
        ids.append("indexation_before_2024")
    if fy == "2017-18" and any(
        r.gain < ZERO
        and (r.section == "10(38)" or "ltcg_112a_fy2017_18_loss_bar" in r.rule_ids)
        for r in rows
    ):
        ids.append("s10_38_loss_bar")
    return ids


def merge_estimate_leaves_out(reports) -> tuple[str, ...]:
    """Merge per-PAN leaves-out lists into one list in the canonical order."""
    texts = {text for rep in reports for text in getattr(rep, "estimate_leaves_out", ())}
    order = {ESTIMATE_OMISSION_TEXTS[oid]: i for i, oid in enumerate(ESTIMATE_OMISSION_ORDER)}
    return tuple(sorted(texts, key=lambda text: order.get(text, 999)))


def _sgb_details_for(inst):
    """Tranche details for an SGB instrument, else None (issue #22/#63, used by #23)."""
    if inst.effective_kind != "sgb":
        return None
    return effective_sgb_details(inst.isin, inst.metadata if isinstance(inst.metadata, dict) else {})


def _sgb_missing_dates_for_redemption(inst, m, details) -> bool:
    """A post-1-Apr-2026 original-subscriber redemption lacks its issue or maturity date."""
    return (
        inst.effective_kind == "sgb"
        and m.sell_event_type == "REDEMPTION"
        and m.lot_event_type == "SGB_ISSUE"
        and m.sell_date >= SGB_REDEMPTION_FROM_2026
        and (details is None or details.issue_date is None or details.maturity_date is None)
    )


def realized_gains(
    ledger: Ledger,
    fy: str,
    pan: str,
    replay: ReplayResult | None = None,
    *,
    bucket: str | None = None,
    _rows_only: bool = False,
) -> GainsReport:
    """Compute per-PAN realized FIFO capital gains for an Indian financial year.

    The 112A exemption and loss set-off apply across all of a PAN's assets, so the totals, headroom
    and tax estimate always use every disposal. `bucket` only filters the rows returned in `rows`.
    """
    fy_start, fy_end = fy_bounds(fy)
    rep = replay or replay_lots(ledger)
    events_by_id = {ev.id: ev for ev in ledger.events}

    # A sale whose units are in doubt because of an undated units pool (issue #129) cites the
    # rule for undated units; every slice of that sale does (including a known slice whose
    # certainty follows from the same reading).
    order_sale_ids = {
        m.sell_event_id
        for m in rep.closed_matches
        if m.owner_pan == pan and m.order_uncertain
    }
    # A sale after a same-day buy/sell match of the same person's shares depends on that
    # matching: the old lots are still there only because the same-day trade matched first.
    # One demat and its linked brokers are one FIFO queue; a same-day trade in a demat known to be
    # separate does not affect the other demat's sales. An own transfer carries the lots, so the
    # dependency follows accounts joined by a matched move. The dependence also carries through a
    # saved merger/demerger (and a split with a new ISIN if the ids differ) in date order, old
    # company to new company only, when the old share's first same-day day is on or before the
    # ex-date.
    links = account_links(ledger)
    parent: dict[tuple[str, int], tuple[str, int]] = {}

    def nodes(aid: int) -> tuple[tuple[str, int], ...]:
        acc = ledger.accounts.get(aid)
        if acc is not None:
            role = account_role(acc)
            if role == "demat":
                return (("demat", aid),)
            if role == "broker":
                demat = links.demat_of(aid)
                if demat is not None:
                    return (("demat", demat),)
                possible = links.possible_demats(aid)
                if possible:
                    return tuple(("demat", d) for d in possible)
        return (("account", aid),)

    def root(key: tuple[str, int]) -> tuple[str, int]:
        while parent.setdefault(key, key) != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    for mv in rep.matched_moves:
        out_ev = events_by_id.get(mv.out_event_id)
        in_ev = events_by_id.get(mv.in_event_id)
        if out_ev is None or in_ev is None:
            continue
        out_nodes = [root(node) for node in nodes(out_ev.account_id)]
        in_nodes = [root(node) for node in nodes(in_ev.account_id)]
        for a in out_nodes:
            for b in in_nodes:
                if a != b:
                    parent[b] = a

    first_speculative_day: dict[tuple[str, int, tuple[str, int]], date] = {}
    for sm in rep.speculative_matches:
        if sm.owner_pan != pan:
            continue
        for node in nodes(sm.account_id):
            key = (pan, sm.instrument_id, root(node))
            earlier = first_speculative_day.get(key)
            if earlier is None or sm.trade_date < earlier:
                first_speculative_day[key] = sm.trade_date
    chained_speculative_day = dict(first_speculative_day)
    actions: list[tuple[date, int, int, int]] = []
    seen_actions: set[int] = set()
    for actions_of_instrument in ledger.corporate_actions.values():
        for ca in actions_of_instrument:
            if ca.id in seen_actions:
                continue
            seen_actions.add(ca.id)
            if (
                ca.action_kind in ("MERGER", "DEMERGER", "SPLIT", "ISIN_CHANGE")
                and ca.new_instrument_id is not None
                and ca.instrument_id != ca.new_instrument_id
            ):
                actions.append((ca.ex_date, ca.id, ca.instrument_id, ca.new_instrument_id))
    actions.sort()
    # A circle of actions cannot loop forever: every write only lowers a day to an action's
    # ex-date, so the fixed point is reached within a few passes over the saved actions.
    for _ in range(len(actions) + 2):
        changed = False
        for ex_date, _aid, source_id, target_id in actions:
            for (p_key, inst_id, group_key), old_day in list(chained_speculative_day.items()):
                if p_key != pan or inst_id != source_id or old_day > ex_date:
                    continue
                new_key = (pan, target_id, group_key)
                current = chained_speculative_day.get(new_key)
                if current is None or ex_date < current:
                    chained_speculative_day[new_key] = ex_date
                    changed = True
        if not changed:
            break

    def _same_day_matching_before(
        instrument_id: int, sell_date: date, account_id: int
    ) -> bool:
        for node in nodes(account_id):
            key = (pan, instrument_id, root(node))
            first = chained_speculative_day.get(key)
            if first is not None and first <= sell_date:
                return True
        return False

    # See docs/tax-rules.md#intraday-speculative (issue #16): speculative/intraday matches are
    # reported in their own section and never enter any capital-gains row or total below.
    speculative_all: list[SpeculativeGainRow] = []
    for sm in rep.speculative_matches:
        if sm.owner_pan != pan:
            continue
        if sm.trade_date < fy_start or sm.trade_date > fy_end:
            continue
        inst = ledger.instruments[sm.instrument_id]
        acc = ledger.accounts[sm.account_id]
        spec_class = scheme_class_on(ledger, sm.instrument_id, sm.trade_date)
        speculative_all.append(
            SpeculativeGainRow(
                buy_event_id=sm.buy_event_id,
                sell_event_id=sm.sell_event_id,
                account_id=sm.account_id,
                account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                instrument_id=sm.instrument_id,
                instrument_name=inst.name,
                isin=inst.isin,
                kind=inst.kind,
                scheme_basis=spec_class.basis,
                basis_source=spec_class.source,
                buy_date=sm.trade_date,
                sell_date=sm.trade_date,
                units=sm.units,
                buy_amount=to_paisa(sm.buy_amount),
                buy_fees=to_paisa(sm.buy_fees),
                buy_stt=to_paisa(sm.buy_stt),
                sale_amount=to_paisa(sm.sale_amount),
                sale_fees=to_paisa(sm.sale_fees),
                sale_stt=to_paisa(sm.sale_stt),
                gain=to_paisa(sm.sale_amount - sm.sale_fees - sm.buy_amount - sm.buy_fees),
                assumptions=_assumptions_for(("speculative_same_day",), "actual"),
            )
        )
    speculative_all.sort(
        key=lambda r: (r.sell_date, r.sell_event_id, r.buy_event_id, r.instrument_id)
    )
    speculative_gain = sum((r.gain for r in speculative_all), ZERO)

    rows: list[RealizedGainRow] = []
    incomplete: list[IncompleteGainRow] = []
    for m in rep.closed_matches:
        if m.owner_pan != pan:
            continue
        if m.sell_date < fy_start or m.sell_date > fy_end:
            continue
        # Transfers between own demats & Section 47(xviii) MF mergers are non-taxable
        # See docs/tax-rules.md#corporate-actions-and-transfers
        inst = ledger.instruments[m.instrument_id]
        if m.sell_event_type in ("TRANSFER_OUT", "SWITCH_OUT_MERGER") and m.sale_price_known:
            continue
        if requires_manual_tax(inst.kind, inst.isin):
            # The app has no tax rule for custom assets or bonds: list the sale with what is
            # known, leave it out of every total and ask the person to work it out by hand.
            custom_cost = (
                to_paisa(m.cost_amount + m.allocated_acq_fees) if m.cost_known else None
            )
            custom_sale = to_paisa(m.sale_amount) if m.sale_price_known else None
            custom_fees = to_paisa(m.allocated_sell_fees)
            custom_gain = (
                to_paisa(m.sale_amount) - custom_fees - custom_cost
                if custom_cost is not None and custom_sale is not None
                else None
            )
            custom_note = (
                "The app has no tax rule for custom assets or bonds; work this sale out by hand."
            )
            acc = ledger.accounts[m.account_id]
            incomplete.append(
                IncompleteGainRow(
                    sell_event_id=m.sell_event_id,
                    lot_id=m.lot_id,
                    account_id=m.account_id,
                    account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                    instrument_id=m.instrument_id,
                    instrument_name=inst.name,
                    isin=inst.isin,
                    kind=inst.kind,
                    scheme_basis=scheme_class_on(ledger, m.instrument_id, m.sell_date).basis,
                    basis_source=scheme_class_on(ledger, m.instrument_id, m.sell_date).source,
                    split_date=m.split_date,
                    acq_date=m.acq_date if m.acquired_known else None,
                    sell_date=m.sell_date,
                    holding_days=None,
                    units=m.units,
                    actual_cost=custom_cost,
                    sale_consideration=custom_sale,
                    transfer_expenses=custom_fees,
                    stt=to_paisa(m.stt),
                    term=None,
                    section=None,
                    possibly_112a=False,
                    reasons=(CUSTOM_ASSET_TAX_UNSUPPORTED,),
                    note=custom_note,
                    rule_ids=("custom_asset_tax_by_hand",),
                    cost_source=_cost_source_for_match(
                        m, event=_origin_event(m, events_by_id)
                    ),
                    assumptions=(
                        "The sale is left out of every total, the estimated tax and Schedule 112A.",
                    ),
                    rule_evidence="unverified",
                    unsupported=True,
                    unsupported_note=custom_note,
                    gain=custom_gain,
                )
            )
            continue

        acc = ledger.accounts[m.account_id]
        in_demat = account_holds_in_demat(acc, ledger, m.instrument_id)
        cls = scheme_class_on(ledger, m.instrument_id, m.sell_date)
        basis = cls.basis

        if not m.sale_price_known:
            # A depository "market sale" debit: a taxable sale, but the statement gives no price.
            # Never treat it as a transfer and never work out a gain: list it, out of the totals.
            sgb_details = _sgb_details_for(inst)
            sgb_missing = _sgb_missing_dates_for_redemption(inst, m, sgb_details)
            sp_reasons = tuple(
                r
                for r, missing in (
                    (SALE_PRICE_UNKNOWN, True),
                    (COST_UNKNOWN, not m.cost_known),
                    (PURCHASE_DATE_UNKNOWN, not m.acquired_known),
                    (SGB_MATURITY_UNKNOWN, sgb_missing),
                )
                if missing
            )
            sp_rules_list = list(_transfer_rule_ids(m))
            if m.sell_event_id in order_sale_ids and "holding_undated_units" not in sp_rules_list:
                sp_rules_list.append("holding_undated_units")
            if _same_day_matching_before(
                m.instrument_id, m.sell_date, m.account_id
            ) and "speculative_same_day" not in sp_rules_list:
                sp_rules_list.append("speculative_same_day")
            if (
                m.bonus_stripping_note
                or m.bonus_stripping_loss_ignored > ZERO
                or m.bonus_stripping_adjustment > ZERO
                or m.bonus_stripping_unallocated_loss > ZERO
            ) and "bonus_stripping" not in sp_rules_list:
                sp_rules_list.append("bonus_stripping")
            sp_rule_ids = tuple(dict.fromkeys(sp_rules_list))
            incomplete.append(
                IncompleteGainRow(
                    sell_event_id=m.sell_event_id,
                    lot_id=m.lot_id,
                    account_id=m.account_id,
                    account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                    instrument_id=m.instrument_id,
                    instrument_name=inst.name,
                    isin=inst.isin,
                    kind=inst.kind,
                    scheme_basis=basis,
                    basis_source=cls.source,
                    split_date=m.split_date,
                    acq_date=m.acq_date if m.acquired_known else None,
                    sell_date=m.sell_date,
                    holding_days=None,
                    units=m.units,
                    actual_cost=to_paisa(m.cost_amount + m.allocated_acq_fees) if m.cost_known else None,
                    sale_consideration=None,
                    transfer_expenses=to_paisa(m.allocated_sell_fees),
                    stt=to_paisa(m.stt),
                    term=None,
                    section=None,
                    possibly_112a=basis == "equity_oriented",
                    reasons=sp_reasons,
                    note=_join_notes(
                        (
                            MERGER_FRACTION_NOTE
                            if m.sell_event_type == "MERGER"
                            else SALE_PRICE_NOTE
                        ),
                        _match_link(rep, m)[0],
                        SGB_MATURITY_UNKNOWN_NOTE if sgb_missing else None,
                        m.bonus_stripping_note,
                    ),
                    sale_price_note=(
                        MERGER_FRACTION_NOTE if m.sell_event_type == "MERGER" else None
                    ),
                    bonus_stripping_note=m.bonus_stripping_note,
                    bonus_stripping_pending=m.bonus_stripping_pending,
                    bonus_stripping_credit_date=m.bonus_stripping_credit_date,
                    rule_ids=sp_rule_ids,
                    cost_source=_cost_source_for_match(m, event=_origin_event(m, events_by_id)),
                    assumptions=_assumptions_for(
                        sp_rule_ids,
                        _cost_source_for_match(m, event=_origin_event(m, events_by_id)),
                        (
                            "Sale price is unknown, so the gain is left out of every total.",
                            *(
                                ("The bond's issue and maturity dates are needed too.",)
                                if sgb_missing
                                else ()
                            ),
                        ),
                    ),
                    rule_evidence=_row_evidence(sp_rule_ids),
                    order_uncertain=m.order_uncertain,
                    order_source_event_id=m.order_source_event_id,
                )
            )
            continue

        if not (m.cost_known and m.acquired_known):
            # See core/ledger/quality.py: never work out a gain or tax class from a made-up
            # cost or date. The sale stays visible and out of the totals.
            # A split lot's term depends on whether the sale is a gain or a loss. With the cost or the
            # date unknown that is not known, so no term is shown (docs/tax-rules.md, decision 1, #68).
            needs_gain = m.split_date is not None or (
                cls.guessed and m.acquired_known and m.sell_date > add_months(m.acq_date, 12)
            )
            sgb_details = _sgb_details_for(inst)
            sgb_missing = _sgb_missing_dates_for_redemption(inst, m, sgb_details)
            known_decision = (
                classify_disposal(
                    kind=inst.effective_kind,
                    scheme_basis=basis,
                    acq_date=m.acq_date,
                    sell_date=m.sell_date,
                    sell_event_type=m.sell_event_type,
                    lot_event_type=m.lot_event_type,
                    guessed=cls.guessed,
                    sgb_details=sgb_details,
                    in_demat=in_demat,
                )
                if m.acquired_known and not needs_gain
                else None
            )
            reasons = tuple(
                r
                for r, missing in (
                    (COST_UNKNOWN, not m.cost_known),
                    (PURCHASE_DATE_UNKNOWN, not m.acquired_known),
                    (SGB_MATURITY_UNKNOWN, sgb_missing),
                )
                if missing
            )
            decision_terminal = (
                known_decision
                if known_decision is not None and not known_decision.incomplete_reason
                else None
            )
            incomplete_rule_ids_list = list(known_decision.rule_ids) if known_decision else []
            for rid in _transfer_rule_ids(m):
                if rid not in incomplete_rule_ids_list:
                    incomplete_rule_ids_list.append(rid)
            if (
                m.sell_event_id in order_sale_ids
                and "holding_undated_units" not in incomplete_rule_ids_list
            ):
                incomplete_rule_ids_list.append("holding_undated_units")
            if (
                _same_day_matching_before(m.instrument_id, m.sell_date, m.account_id)
                and "speculative_same_day" not in incomplete_rule_ids_list
            ):
                incomplete_rule_ids_list.append("speculative_same_day")
            if (
                m.bonus_stripping_note
                or m.bonus_stripping_loss_ignored > ZERO
                or m.bonus_stripping_adjustment > ZERO
                or m.bonus_stripping_unallocated_loss > ZERO
            ) and "bonus_stripping" not in incomplete_rule_ids_list:
                incomplete_rule_ids_list.append("bonus_stripping")
            incomplete_rule_ids = tuple(dict.fromkeys(incomplete_rule_ids_list))
            incomplete.append(
                IncompleteGainRow(
                    sell_event_id=m.sell_event_id,
                    lot_id=m.lot_id,
                    account_id=m.account_id,
                    account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                    instrument_id=m.instrument_id,
                    instrument_name=inst.name,
                    isin=inst.isin,
                    kind=inst.kind,
                    scheme_basis=basis,
                    basis_source=cls.source,
                    split_date=m.split_date,
                    acq_date=m.acq_date if m.acquired_known else None,
                    sell_date=m.sell_date,
                    holding_days=decision_terminal.holding_days if decision_terminal else None,
                    units=m.units,
                    actual_cost=to_paisa(m.cost_amount + m.allocated_acq_fees) if m.cost_known else None,
                    sale_consideration=to_paisa(m.sale_amount),
                    transfer_expenses=to_paisa(m.allocated_sell_fees),
                    stt=to_paisa(m.stt),
                    term=decision_terminal.term if decision_terminal else None,
                    section=decision_terminal.section if decision_terminal else None,
                    tax_rate_pct=decision_terminal.rate_pct if decision_terminal else None,
                    possibly_112a=(
                        decision_terminal.section == "112A"
                        if decision_terminal
                        else basis == "equity_oriented"
                    ),
                    reasons=reasons,
                    note=_join_notes(
                        m.quality_note,
                        _match_link(rep, m)[0],
                        SGB_MATURITY_UNKNOWN_NOTE if sgb_missing else None,
                        m.bonus_stripping_note,
                    ),
                    bonus_stripping_note=m.bonus_stripping_note,
                    bonus_stripping_pending=m.bonus_stripping_pending,
                    bonus_stripping_credit_date=m.bonus_stripping_credit_date,
                    rule_ids=incomplete_rule_ids,
                    section_label=(
                        section_label(decision_terminal.section, fy) if decision_terminal else None
                    ),
                    cost_source=_cost_source_for_match(m, event=_origin_event(m, events_by_id)),
                    assumptions=_assumptions_for(
                        incomplete_rule_ids,
                        _cost_source_for_match(m, event=_origin_event(m, events_by_id)),
                        (
                            "This sale is left out of every total until its cost, purchase date or sale price is known.",
                            *(
                                ("The bond's issue and maturity dates are needed too.",)
                                if sgb_missing
                                else ()
                            ),
                        ),
                    ),
                    rule_evidence=_row_evidence(incomplete_rule_ids),
                    unsupported=known_decision.unsupported if known_decision else False,
                    upper_limit=known_decision.upper_limit if known_decision else False,
                    unsupported_note=(
                        known_decision.unsupported_note if known_decision else None
                    ),
                    order_uncertain=m.order_uncertain,
                    order_source_event_id=m.order_source_event_id,
                )
            )
            continue

        actual_cost = m.cost_amount + m.allocated_acq_fees
        cost_of_acq = actual_cost
        fmv_total: Decimal | None = None
        grandfathered = False
        fmv_source_id = getattr(m, "fmv_2018_source_instrument_id", None) or m.instrument_id
        fmv_value = fmv_2018_value_for_instrument(ledger, fmv_source_id)
        fmv_source = fmv_value[1] if fmv_value is not None else None
        dual_listing_note: str | None = None
        user_value_note: str | None = None
        fmv_unit = effective_fmv_2018_per_unit(
            ledger,
            m.instrument_id,
            fmv_2018_per_unit=getattr(m, "fmv_2018_per_unit", None),
            fmv_2018_carried=getattr(m, "fmv_2018_carried", False),
            fmv_2018_source_instrument_id=getattr(
                m, "fmv_2018_source_instrument_id", None
            ),
        )

        # Split shares: is this row a gain? (docs/tax-rules.md#corporate-actions-and-transfers,
        # decision 1.) The gain decides the date, and the date decides whether the 31-Jan-2018
        # value applies, so the gain is worked out from the actual cost alone, never from the
        # value: otherwise the rule would go round in a circle. It does not need the value: a lot
        # split after 31 Jan 2018 gets none at a gain or a loss (`grandfathering_applies`), and one
        # split before it counts as acquired before it either way. A gain counts from the split
        # date, anything else from the original date.
        is_gain = (
            lot_is_gain(sale=m.sale_amount, sell_costs=m.allocated_sell_fees, cost=actual_cost)
            if m.split_date is not None or cls.guessed
            else None
        )
        decision = classify_disposal(
            kind=inst.effective_kind,
            scheme_basis=basis,
            acq_date=m.acq_date,
            sell_date=m.sell_date,
            sell_event_type=m.sell_event_type,
            lot_event_type=m.lot_event_type,
            split_date=m.split_date,
            gain=is_gain,
            guessed=cls.guessed,
            sgb_details=_sgb_details_for(inst),
            loss=lot_is_loss(
                sale=m.sale_amount, sell_costs=m.allocated_sell_fees, cost=actual_cost
            ),
            in_demat=in_demat,
        )
        if decision.incomplete_reason:
            incomplete.append(
                IncompleteGainRow(
                    sell_event_id=m.sell_event_id,
                    lot_id=m.lot_id,
                    account_id=m.account_id,
                    account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                    instrument_id=m.instrument_id,
                    instrument_name=inst.name,
                    isin=inst.isin,
                    kind=inst.kind,
                    scheme_basis=basis,
                    basis_source=cls.source,
                    split_date=m.split_date,
                    acq_date=m.acq_date,
                    sell_date=m.sell_date,
                    holding_days=None,
                    units=m.units,
                    actual_cost=to_paisa(actual_cost),
                    sale_consideration=to_paisa(m.sale_amount),
                    transfer_expenses=to_paisa(m.allocated_sell_fees),
                    stt=to_paisa(m.stt),
                    term=None,
                    section=None,
                    possibly_112a=False,
                    reasons=(decision.incomplete_reason,),
                    note=_join_notes(decision.incomplete_note, m.bonus_stripping_note),
                    bonus_stripping_note=m.bonus_stripping_note,
                    rule_ids=tuple(dict.fromkeys((*decision.rule_ids, *_transfer_rule_ids(m)))),
                    cost_source=_cost_source_for_match(m, event=_origin_event(m, events_by_id)),
                    assumptions=_assumptions_for(
                        tuple(dict.fromkeys((*decision.rule_ids, *_transfer_rule_ids(m)))),
                        _cost_source_for_match(m, event=_origin_event(m, events_by_id)),
                        (
                            "The sale is left out of every total until the missing SGB details are entered.",
                        ),
                    ),
                    rule_evidence=_row_evidence(
                        tuple(dict.fromkeys((*decision.rule_ids, *_transfer_rule_ids(m))))
                    ),
                    unsupported=decision.unsupported,
                    upper_limit=decision.upper_limit,
                    unsupported_note=decision.unsupported_note,
                )
            )
            continue

        # 31-Jan-2018 grandfathering applies to LTCG under 112A for acquisitions <= 31 Jan 2018.
        # Shares split after that date get no value, at a gain or a loss.
        # See docs/tax-rules.md#grandfathering-31-jan-2018
        if (
            decision.section == "112A"
            and grandfathering_applies(m.acq_date, m.split_date)
            and fmv_unit is not None
        ):
            fmv_total = fmv_unit * m.units
            deemed = max(actual_cost, min(fmv_total, m.sale_amount))
            if without_noise(deemed) > without_noise(actual_cost):
                grandfathered = True
            cost_of_acq = deemed
            if grandfathered and fmv_source == "nse_bse_low":
                dual_listing_note = DUAL_LISTING_VALUE_NOTE
            if fmv_source == FMV_USER_SOURCE:
                user_value_note = USER_VALUE_NOTE

        sale_q = to_paisa(m.sale_amount)
        sell_fee_q = to_paisa(m.allocated_sell_fees)
        cost_q = to_paisa(cost_of_acq)
        gain_q = sale_q - sell_fee_q - cost_q
        if m.bonus_stripping_loss_ignored > ZERO:
            gain_q = ZERO
        row_rule_ids = list(decision.rule_ids)
        if grandfathered and "grandfathering_112a" not in row_rule_ids:
            row_rule_ids.append("grandfathering_112a")
        if dual_listing_note is not None:
            row_rule_ids.append("grandfathering_112a_dual_listing")
        if cls.guessed and "holding_guessed_class" not in row_rule_ids:
            row_rule_ids.append("holding_guessed_class")
        for rid in _transfer_rule_ids(m):
            if rid not in row_rule_ids:
                row_rule_ids.append(rid)
        if (
            m.sell_event_id in order_sale_ids
            and "holding_undated_units" not in row_rule_ids
        ):
            row_rule_ids.append("holding_undated_units")
        if (
            _same_day_matching_before(m.instrument_id, m.sell_date, m.account_id)
            and "speculative_same_day" not in row_rule_ids
        ):
            row_rule_ids.append("speculative_same_day")
        if (
            m.bonus_stripping_loss_ignored > ZERO
            or m.bonus_stripping_adjustment > ZERO
            or m.bonus_stripping_unallocated_loss > ZERO
            or m.bonus_stripping_note
        ) and "bonus_stripping" not in row_rule_ids:
            row_rule_ids.append("bonus_stripping")
        link_note, link_account_id = _match_link(rep, m)
        row_rule_ids_tuple = tuple(dict.fromkeys(row_rule_ids))
        row_cost_source = _cost_source_for_match(
            m, grandfathered=grandfathered, event=_origin_event(m, events_by_id)
        )
        used_sale_cap = (
            grandfathered
            and fmv_total is not None
            and without_noise(m.sale_amount) < without_noise(fmv_total)
        )
        cost_assumption = None
        if row_cost_source == "31-Jan-2018 value":
            cost_assumption = (
                "The 31-Jan-2018 value is higher than the sale value, so cost is capped at the sale value."
                if used_sale_cap
                else "Cost uses the 31-Jan-2018 fair-market value because it is higher than the actual cost."
            )
        rows.append(
            RealizedGainRow(
                sell_event_id=m.sell_event_id,
                lot_id=m.lot_id,
                account_id=m.account_id,
                account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                instrument_id=m.instrument_id,
                instrument_name=inst.name,
                isin=inst.isin,
                kind=inst.kind,
                scheme_basis=basis,
                basis_source=cls.source,
                split_date=m.split_date,
                acq_date=m.acq_date,
                sell_date=m.sell_date,
                holding_days=decision.holding_days,
                holding_from=decision.holding_from,
                units=m.units,
                actual_cost=to_paisa(actual_cost),
                fmv_2018_total=to_paisa(fmv_total) if fmv_total is not None else None,
                grandfathered=grandfathered,
                cost_of_acquisition=cost_q,
                sale_consideration=sale_q,
                transfer_expenses=sell_fee_q,
                stt=to_paisa(m.stt),
                gain=gain_q,
                term=decision.term,
                section=decision.section,
                tax_rate_pct=decision.rate_pct,
                rule_version=decision.rule_version,
                rule_ids=row_rule_ids_tuple,
                section_label=section_label(decision.section, fy),
                cost_source=row_cost_source,
                assumptions=_assumptions_for(
                    row_rule_ids_tuple, row_cost_source, cost_assumption=cost_assumption
                ),
                rule_evidence=(
                    "unverified" if link_note else _row_evidence(row_rule_ids_tuple)
                ),
                unsupported=decision.unsupported,
                upper_limit=decision.upper_limit,
                unsupported_note=decision.unsupported_note,
                loss_not_set_off=decision.loss_not_set_off,
                rule_note=_join_notes(
                    _note_with_guess(decision.not_verified_note, cls.source),
                    dual_listing_note,
                    m.bonus_stripping_note,
                    (
                        OPENING_BONUS_UNVERIFIED_NOTE
                        if m.quality_note and OPENING_BONUS_UNVERIFIED_NOTE in m.quality_note
                        else None
                    ),
                    user_value_note,
                    link_note,
                    (
                        rule_sentence("fmv_2018_merger_demerger")
                        if "fmv_2018_merger_demerger" in row_rule_ids_tuple
                        else None
                    ),
                    (
                        rule_sentence("segregated_cost_not_split")
                        if "segregated_cost_not_split" in row_rule_ids_tuple
                        else None
                    ),
                ),
                demat_link_note=link_note,
                demat_link_account_id=link_account_id,
                bonus_stripping_loss_ignored=to_paisa(m.bonus_stripping_loss_ignored),
                bonus_stripping_cost_adjustment=to_paisa(m.bonus_stripping_adjustment),
                bonus_stripping_unallocated_loss=to_paisa(m.bonus_stripping_unallocated_loss),
                bonus_stripping_note=m.bonus_stripping_note,
                bonus_stripping_pending=m.bonus_stripping_pending,
                bonus_stripping_credit_date=m.bonus_stripping_credit_date,
                fmv_2018_source=fmv_source if fmv_total is not None else None,
                fmv_2018_per_unit=getattr(m, "fmv_2018_per_unit", None),
                fmv_2018_carried=getattr(m, "fmv_2018_carried", False),
                fmv_2018_source_instrument_id=getattr(
                    m, "fmv_2018_source_instrument_id", None
                ),
            )
        )

    # Taxable disposals with no matching purchase on or before their date (issue #15): list the
    # unmatched units as incomplete, never invent a cost or count them as a zero-cost sale.
    for ud in rep.unmatched_disposals:
        if not ud.taxable:
            continue
        acc = ledger.accounts.get(ud.account_id)
        if acc is None or acc.owner_pan != pan:
            continue
        if ud.date < fy_start or ud.date > fy_end:
            continue
        inst = ledger.instruments[ud.instrument_id]
        if requires_manual_tax(inst.kind, inst.isin):
            custom_sale = to_paisa(ud.sale_amount) if ud.sale_price_known else None
            custom_fees = to_paisa(ud.sell_fees) if ud.sale_price_known else ZERO
            custom_stt = to_paisa(ud.stt) if ud.sale_price_known else ZERO
            custom_note = (
                "The app has no tax rule for custom assets or bonds; work this sale out by hand."
            )
            incomplete.append(
                IncompleteGainRow(
                    sell_event_id=ud.event_id,
                    lot_id=None,
                    account_id=ud.account_id,
                    account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                    instrument_id=ud.instrument_id,
                    instrument_name=inst.name,
                    isin=inst.isin,
                    kind=inst.kind,
                    scheme_basis=scheme_class_on(ledger, ud.instrument_id, ud.date).basis,
                    basis_source=scheme_class_on(ledger, ud.instrument_id, ud.date).source,
                    acq_date=None,
                    sell_date=ud.date,
                    holding_days=None,
                    units=ud.units,
                    actual_cost=None,
                    sale_consideration=custom_sale,
                    transfer_expenses=custom_fees,
                    stt=custom_stt,
                    term=None,
                    section=None,
                    possibly_112a=False,
                    reasons=(CUSTOM_ASSET_TAX_UNSUPPORTED,),
                    note=custom_note,
                    rule_ids=("custom_asset_tax_by_hand",),
                    cost_source="unknown",
                    assumptions=(
                        custom_note,
                        "The sale is left out of every total, the estimated tax and Schedule 112A.",
                    ),
                    rule_evidence="unverified",
                    unsupported=True,
                    unsupported_note=custom_note,
                )
            )
            continue
        ud_class = scheme_class_on(ledger, ud.instrument_id, ud.date)
        basis = ud_class.basis
        sale_consideration: Decimal | None = None
        transfer_expenses = ZERO
        stt = ZERO
        if ud.sale_price_known:
            # Use the conserved remainders recorded by the replay; never recompute from the source
            # event or the earlier slices lose their paise rounding difference (issue #16).
            sale_consideration = to_paisa(ud.sale_amount)
            transfer_expenses = to_paisa(ud.sell_fees)
            stt = to_paisa(ud.stt)
        reasons = [UNMATCHED_DISPOSAL]
        if not ud.sale_price_known:
            reasons.append(SALE_PRICE_UNKNOWN)
        incomplete.append(
            IncompleteGainRow(
                sell_event_id=ud.event_id,
                lot_id=None,
                account_id=ud.account_id,
                account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                instrument_id=ud.instrument_id,
                instrument_name=inst.name,
                isin=inst.isin,
                kind=inst.kind,
                scheme_basis=basis,
                basis_source=ud_class.source,
                acq_date=None,
                sell_date=ud.date,
                holding_days=None,
                units=ud.units,
                actual_cost=None,
                sale_consideration=sale_consideration,
                transfer_expenses=transfer_expenses,
                stt=stt,
                term=None,
                section=None,
                possibly_112a=basis == "equity_oriented",
                reasons=tuple(reasons),
                note=UNMATCHED_SALE_NOTE,
                cost_source="unknown",
                assumptions=("No earlier purchase is on record, so no gain is worked out.",),
                rule_evidence="unverified",
            )
        )

    rows.sort(key=lambda r: (r.sell_date, r.sell_event_id, r.lot_id))
    if _rows_only:
        # Internal path for a trial sale in tax_harvesting: same row build, no headroom search
        # or whole-PAN totals (the caller combines the sale's rows with the current state rows).
        incomplete.sort(
            key=lambda r: (r.sell_date, r.sell_event_id, r.lot_id is None, r.lot_id or 0)
        )
        return GainsReport(
            fy=fy,
            pan=pan,
            rows=rows,
            stcg_111a_gain=ZERO,
            stcg_slab_gain=ZERO,
            ltcg_112a_gain=ZERO,
            ltcg_112_gain=ZERO,
            exempt_gain=ZERO,
            ltcg_112a_exemption_limit=equity_ltcg_exemption(fy),
            ltcg_112a_exemption_used=ZERO,
            ltcg_112a_taxable=ZERO,
            ltcg_112a_headroom=ZERO,
            estimated_stcg_111a_tax=ZERO,
            estimated_ltcg_112a_tax=ZERO,
            estimated_ltcg_112_tax=ZERO,
            incomplete_rows=incomplete,
            excluded_sales_count=len(
                {r.sell_event_id for r in incomplete}
            ),
            section_totals=_section_totals_by_rate(rows, fy),
        )

    stcg_111a, stcg_slab, ltcg_112a, ltcg_112 = _section_totals(rows)
    exempt = sum(
        (r.gain for r in rows if r.term == "EXEMPT" and not getattr(r, "loss_not_set_off", False)),
        ZERO,
    )

    # Loss set-off and the 112A exemption: one function holds the order (the headroom and the
    # estimate both use it). See docs/tax-rules.md#loss-set-off and docs/tax-rules.md#section-112a-exemption
    limit = equity_ltcg_exemption(fy)
    so = set_off_losses(rows, limit)
    exemption_used = min(so.ltcg_112a_after_losses, limit)
    taxable_112a = so.ltcg_112a_after_losses - exemption_used
    headroom = ltcg_112a_headroom(rows, limit, ltcg_112a_rate(fy))
    est_stcg_111a, est_ltcg_112a, est_ltcg_112 = (to_paisa(so.tax_111a), to_paisa(so.tax_112a), to_paisa(so.tax_112))
    exemption_order = exemption_order_applies(so, limit, fy)
    exemption_order_ids = (EXEMPTION_ORDER_RULE_ID,) if exemption_order else ()
    exemption_order_note = EXEMPTION_ORDER_NOTE if exemption_order else None
    omission_ids = _omission_ids_for(
        rows,
        speculative_all,
        fy,
        estimated_tax_total=est_stcg_111a + est_ltcg_112a + est_ltcg_112,
        speculative_gain=speculative_gain,
        taxable_112a=taxable_112a,
    )

    listed = [r for r in rows if ledger.instruments[r.instrument_id].matches_bucket(bucket)]
    listed_speculative = [
        r for r in speculative_all if ledger.instruments[r.instrument_id].matches_bucket(bucket)
    ]
    incomplete.sort(
        key=lambda r: (r.sell_date, r.sell_event_id, r.lot_id is None, r.lot_id or 0)
    )
    listed_incomplete = [
        r for r in incomplete if ledger.instruments[r.instrument_id].matches_bucket(bucket)
    ]

    def _with_sale_isin(rows_in):
        return [
            replace(
                r,
                isin=isin_for_sale(ledger, r.instrument_id, r.sell_event_id, r.sell_date)
                or r.isin,
            )
            for r in rows_in
        ]

    listed = _with_sale_isin(listed)
    listed_incomplete = _with_sale_isin(listed_incomplete)
    listed_speculative = _with_sale_isin(listed_speculative)
    return GainsReport(
        fy=fy,
        pan=pan,
        rows=listed,
        stcg_111a_gain=to_paisa(stcg_111a),
        stcg_slab_gain=to_paisa(stcg_slab),
        ltcg_112a_gain=to_paisa(ltcg_112a),
        ltcg_112_gain=to_paisa(ltcg_112),
        exempt_gain=to_paisa(exempt),
        ltcg_112a_exemption_limit=limit,
        ltcg_112a_exemption_used=to_paisa(exemption_used),
        ltcg_112a_taxable=to_paisa(taxable_112a),
        ltcg_112a_headroom=to_paisa(headroom),
        estimated_stcg_111a_tax=est_stcg_111a,
        estimated_ltcg_112a_tax=est_ltcg_112a,
        estimated_ltcg_112_tax=est_ltcg_112,
        rows_filter=bucket or "all",
        incomplete_rows=listed_incomplete,
        excluded_sales_count=len(
            {r.sell_event_id for r in incomplete}
        ),
        speculative_rows=listed_speculative,
        speculative_gain=to_paisa(speculative_gain),
        speculative_rows_count=len(speculative_all),
        guessed_class_count=sum(1 for r in rows if r.basis_source == SOURCE_GUESS),
        estimate_note=_estimate_note(rows, fy),
        estimate_leaves_out=estimate_leaves_out(omission_ids),
        exemption_order_rule_ids=exemption_order_ids,
        exemption_order_rule_evidence=rule_evidence_for(exemption_order_ids),
        exemption_order_note=exemption_order_note,
        section_totals=_section_totals_by_rate(rows, fy),
    )


_GUESSED_STATUS = " - tax class guessed, not verified"

_STATUS_LABELS = {
    "needs_earlier_purchase": "Needs earlier purchase",
    "needs_sale_price": "Needs sale price",
    "needs_cost": "Needs cost",
    "needs_purchase_date": "Needs purchase date",
    "needs_cost_and_purchase_date": "Needs cost and purchase date",
    "needs_sgb_details": "Needs SGB details",
    "needs_sgb_details_and_cost": "Needs cost and SGB details",
}



def _row_status(r: RealizedGainRow) -> str:
    """Schedule 112A Status for one complete row: missing 2018 value is never Complete."""
    missing_fmv = (
        r.section == "112A"
        and grandfathering_applies(r.acq_date, r.split_date)
        and r.fmv_2018_total is None
    )
    if missing_fmv:
        status = "Needs 31-Jan-2018 value"
        if r.basis_source == SOURCE_GUESS:
            status += _GUESSED_STATUS
        return status
    if r.basis_source == SOURCE_GUESS:
        return "Complete" + _GUESSED_STATUS
    if unverified_rule_note(r.rule_note) is not None or r.rule_evidence == "unverified":
        return "Complete, not verified"
    return "Complete, unsupported" if r.unsupported else "Complete"


def export_schedule_112a_csv(report: GainsReport, *, for_pack: bool = False) -> str:
    """Export Section 112A rows into ITR Schedule 112A compatible CSV.

    Sales that may belong in Schedule 112A but whose cost or purchase date is unknown are listed
    after the complete rows with empty cost and gain cells, and the Status column says what is
    missing. They are not part of any total. The tax pack asks for `for_pack=True`, which writes
    "unknown" instead of a blank figure cell and includes the rule version on every row.
    """
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "PAN",
            "FY",
            "Share/Unit Acquired",
            "ISIN Code",
            "Name of Share/Unit",
            "No. of Shares/Units",
            "Sale Price per Share/Unit",
            "Full Value of Consideration",
            "Cost of Acquisition (without indexation)",
            "Cost of Acquisition (Actual)",
            "FMV on 31-Jan-2018 (Total)",
            "Grandfathered",
            "Acquisition Date",
            "Sale Date",
            "Expenditure Wholly & Exclusively",
            "Total Deductions",
            "Balance (Capital Gain)",
            "Bonus Stripping Cost Adjustment",
            "Bonus Stripping Loss Ignored",
            "Bonus Stripping Unallocated Loss",
            "Lot ID",
            "Sell Event ID",
            "Rule IDs",
            "Section",
            "Rule Evidence",
            "Cost Source",
            "Assumptions",
            "Rule Explanation",
            "Loss Not Set Off",
            "Rule Version",
            "Status",
        ]
    )

    def _rule_explanation(rule_ids: tuple[str, ...]) -> str:
        return " ".join(item["sentence"] for item in rules_payload(rule_ids, report.fy))

    unknown_cell = "unknown" if for_pack else ""

    def _money_cell(value: Decimal) -> str:
        return f"{to_paisa(value):.2f}" if for_pack else f"{value:.2f}"

    def _name_cell(value: str) -> str:
        return _csv_safe(mask_pans_in_text(value) if for_pack else value)

    def _fmv_cell(value: Decimal | None, acq_date: date | None, split_date: date | None) -> str:
        if value is not None:
            return _money_cell(value)
        if for_pack and acq_date is not None and not grandfathering_applies(acq_date, split_date):
            return "not applicable"
        return unknown_cell

    for r in report.rows:
        if r.section != "112A":
            continue
        # A gain on split shares counts as acquired on the split date (docs/tax-rules.md, #68).
        acquired_tag = (
            "On or before 31st Jan 2018" if r.holding_from <= GRANDFATHERING_DATE else "After 31st Jan 2018"
        )
        sale_per_unit = (r.sale_consideration / r.units).quantize(Decimal("0.0001")) if r.units else ZERO
        total_deductions = r.cost_of_acquisition + r.transfer_expenses
        writer.writerow(
            [
                _csv_safe(report.pan),
                _csv_safe(report.fy),
                acquired_tag,
                _csv_safe(r.isin or ""),
                _name_cell(r.instrument_name),
                f"{r.units:.4f}",
                f"{sale_per_unit:.4f}",
                _money_cell(r.sale_consideration),
                _money_cell(r.cost_of_acquisition),
                _money_cell(r.actual_cost),
                _fmv_cell(r.fmv_2018_total, r.acq_date, r.split_date),
                "YES" if r.grandfathered else "NO",
                r.holding_from.isoformat(),
                r.sell_date.isoformat(),
                _money_cell(r.transfer_expenses),
                _money_cell(total_deductions),
                _money_cell(r.gain),
                _money_cell(r.bonus_stripping_cost_adjustment),
                _money_cell(r.bonus_stripping_loss_ignored),
                _money_cell(r.bonus_stripping_unallocated_loss),
                r.lot_id,
                r.sell_event_id,
                _csv_safe("; ".join(r.rule_ids)),
                _csv_safe(r.section_label or section_label(r.section, report.fy) or ""),
                _csv_safe(r.rule_evidence or ""),
                _csv_safe(r.cost_source),
                _csv_safe(" | ".join(r.assumptions)),
                _csv_safe(_rule_explanation(r.rule_ids)),
                "YES" if r.loss_not_set_off else "NO",
                _csv_safe(r.rule_version),
                _row_status(r),
            ]
        )

    for ir in report.incomplete_rows:
        if not ir.possibly_112a:
            continue
        if ir.acq_date is None:
            acquired_tag = "Unknown"
        elif ir.acq_date <= GRANDFATHERING_DATE:
            acquired_tag = "On or before 31st Jan 2018"
        else:
            acquired_tag = "After 31st Jan 2018"
        sale_per_unit = (
            (ir.sale_consideration / ir.units).quantize(Decimal("0.0001"))
            if ir.units and ir.sale_consideration is not None
            else None
        )
        unknown = "unknown" if for_pack else ""
        writer.writerow(
            [
                _csv_safe(report.pan),
                _csv_safe(report.fy),
                acquired_tag,
                _csv_safe(ir.isin or ""),
                _name_cell(ir.instrument_name),
                f"{ir.units:.4f}",
                f"{sale_per_unit:.4f}" if sale_per_unit is not None else unknown,
                _money_cell(ir.sale_consideration) if ir.sale_consideration is not None else unknown,
                unknown,
                _money_cell(ir.actual_cost) if ir.actual_cost is not None else unknown,
                _fmv_cell(None, ir.acq_date, ir.split_date),
                unknown,
                ir.acq_date.isoformat() if ir.acq_date else ("unknown" if for_pack else ""),
                ir.sell_date.isoformat(),
                _money_cell(ir.transfer_expenses),
                unknown,
                unknown,
                unknown,
                unknown,
                unknown,
                ir.lot_id if ir.lot_id is not None else unknown,
                ir.sell_event_id,
                _csv_safe("; ".join(ir.rule_ids)),
                _csv_safe(ir.section_label or ""),
                _csv_safe(ir.rule_evidence or ("unverified" if for_pack else "")),
                _csv_safe(ir.cost_source),
                _csv_safe(" | ".join(ir.assumptions)),
                _csv_safe(_rule_explanation(ir.rule_ids)),
                "NO",
                _csv_safe(RULE_VERSION if for_pack else ""),
                _STATUS_LABELS[ir.status] + (_GUESSED_STATUS if ir.basis_source == SOURCE_GUESS else ""),
            ]
        )

    if report.estimate_leaves_out:
        writer.writerow(["# Estimate leaves out:"])
        for item in report.estimate_leaves_out:
            writer.writerow([f"# - {item}"])
    if report.exemption_order_note:
        writer.writerow(["# Exemption and estimated tax (FY 2024-25):"])
        writer.writerow([f"# {report.exemption_order_note}"])
    writer.writerow([f"# {RULES_DISCLAIMER}"])
    return buf.getvalue()


def harvest_decimal_text(value: Decimal, min_places: int) -> str:
    """Exact decimal text with at least `min_places` decimals, shared by API and MCP."""
    if value == ZERO:
        value = ZERO
    text = format(value, "f")
    sign = ""
    if text.startswith("-"):
        sign, text = "-", text[1:]
    int_part, dot, frac = text.partition(".")
    if not dot:
        frac = ""
    if len(frac) < min_places:
        frac = frac.ljust(min_places, "0")
    else:
        trimmed = frac.rstrip("0")
        frac = trimmed if len(trimmed) >= min_places else frac[:min_places]
    return f"{sign}{int_part}.{frac}"


def _step_for(kind: str) -> Decimal:
    """What can be sold: whole units for shares and ETFs, statement decimals for fund units."""
    return Decimal("0.001") if kind == "mutual_fund" else Decimal("1")


def _floor_to_step(units: Decimal, step: Decimal) -> Decimal:
    if units <= ZERO:
        return ZERO
    return (units / step).to_integral_value(rounding=ROUND_FLOOR) * step



def _harvest_price(
    ledger: Ledger, instrument_id: int, eval_date: date
) -> tuple[PricePoint | None, str | None, str | None]:
    """The latest price on or before the evaluation date, however old, or why it is missing."""
    pt = latest_price(ledger, instrument_id, eval_date, max_step_back_days=None)
    if pt is not None and pt.price > ZERO:
        return pt, None, None
    if pt is not None:
        return (
            None,
            "price_unknown",
            f"The latest price on {pt.as_of.isoformat()} is not greater than zero, so a sale "
            "value and gain cannot be worked out.",
        )
    return (
        None,
        "price_unknown",
        f"No price is known on or before {eval_date.isoformat()}, so a sale value and gain "
        "cannot be worked out.",
    )


def _harvest_breakpoints(prefix_lots, step: Decimal, max_units: Decimal) -> list[Decimal]:
    """Lot-boundary quantities inside [0, max_units], snapped to the sellable unit step."""
    points = {ZERO, max_units}
    cumulative = ZERO
    for lot in prefix_lots:
        cumulative += lot.remaining_units
        raw = cumulative / step
        lo = raw.to_integral_value(rounding=ROUND_FLOOR) * step
        hi = raw.to_integral_value(rounding=ROUND_CEILING) * step
        for q in (lo, hi):
            if ZERO < q < max_units:
                points.add(q)
    return sorted(points)


def _metrics_from_raw(
    raw: Mapping[_Group, Decimal], limit: Decimal
) -> tuple[Decimal, Decimal]:
    """The app's own estimated tax and slab-rate gains left after set-off for grouped rows."""
    so = _set_off(_net_same_rate_ltcg(raw), limit)
    total = to_paisa(so.tax_111a) + to_paisa(so.tax_112a) + to_paisa(so.tax_112)
    return total, so.slab_left


def _metrics_from_rows(
    rows: list[RealizedGainRow], limit: Decimal
) -> tuple[Decimal, Decimal]:
    """The app's own estimated tax and slab-rate gains left after set-off for `rows`."""
    return _metrics_from_raw(_raw_groups(rows), limit)


def _common_ok(before: _TrialMetrics, after: _TrialMetrics) -> bool:
    """Neither estimated tax nor slab-rate gain may rise."""
    return (
        after.valid
        and after.independent
        and after.total_tax <= before.total_tax
        and after.slab_gain <= before.slab_gain
    )


def _loss_saves(before: _TrialMetrics, after: _TrialMetrics) -> bool:
    """The one measure for a useful loss option: estimated tax or slab-rate gain goes down."""
    return _common_ok(before, after) and (
        after.total_tax < before.total_tax or after.slab_gain < before.slab_gain
    )


def _gain_not_too_big(
    before: _TrialMetrics, after: _TrialMetrics, gain_room: Decimal | None
) -> bool:
    """The upper limit of a gain option: within the room, without raising tax or slab gains."""
    return _common_ok(before, after) and (
        gain_room is None or after.sale_lt112a_gain <= gain_room
    )


def _gain_allowed(
    before: _TrialMetrics, after: _TrialMetrics, gain_room: Decimal | None
) -> bool:
    """A gain option: a positive 112A long-term gain that is not too big."""
    return after.sale_lt112a_gain > ZERO and _gain_not_too_big(before, after, gain_room)


def _metric_key(m: _TrialMetrics) -> tuple[Decimal, Decimal]:
    return (m.total_tax, m.slab_gain)


def _option_saving(before: _TrialMetrics, after: _TrialMetrics) -> tuple[Decimal, Decimal]:
    return (before.total_tax - after.total_tax, before.slab_gain - after.slab_gain)


def _money_text(value: Decimal) -> str:
    return f"₹{value:,.2f}"


def _statement_bonus_credit_risk(
    ledger: Ledger,
    rep: ReplayResult,
    pan: str,
    instrument_id: int,
    eval_date: date,
) -> bool:
    """A statement bonus credit in the last 9 months, not linked to a saved action, still held."""
    inst = ledger.instruments.get(instrument_id)
    if inst is None or not bonus_stripping_applies(inst.effective_kind, eval_date):
        return False
    account_ids = {aid for aid, acc in ledger.accounts.items() if acc.owner_pan == pan}
    if not account_ids:
        return False
    unlinked = {
        c.event_id: c
        for c in unlinked_statement_bonus_credits(
            ledger, rep, instrument_id=instrument_id, pan=pan
        )
    }
    if not unlinked:
        return False
    window_start = add_months(eval_date, -9)
    for lot in rep.open_lots:
        if (
            lot.instrument_id != instrument_id
            or lot.account_id not in account_ids
            or lot.remaining_units <= ZERO
        ):
            continue
        credit = unlinked.get(getattr(lot, "statement_bonus_credit_id", None))
        if credit is None:
            continue
        if window_start <= credit.credit_date <= eval_date:
            return True
    return False


def _bonus_action_can_apply(
    ledger: Ledger, instrument_id: int, eval_date: date
) -> bool:
    """A saved BONUS action is inside its nine-month sale window at eval_date."""
    inst = ledger.instruments.get(instrument_id)
    if inst is None or not bonus_stripping_applies(inst.effective_kind, eval_date):
        return False
    for ca in (
        ca
        for iid in connected_shares(ledger, {instrument_id})
        for ca in ledger.corporate_actions.get(iid, ())
    ):
        if ca.action_kind != "BONUS" or ca.ex_date > eval_date:
            continue
        rec, _used_ex = effective_record_date(ca)
        if rec < eval_date <= add_months(rec, 9):
            return True
    return False


def _is_independent(pos: _Position, rows) -> bool:
    if not getattr(pos.cls, "guessed", False):
        return True
    return all(r.term == "STCG" and r.gain <= ZERO for r in rows)


def _classify_position(pos: _Position, rows: tuple[RealizedGainRow, ...]) -> None:
    """Set the left-out reason facts from the trial sale of all sellable units."""
    pos.classified = True
    if not rows:
        return
    pos.saw_short_gain = any(r.term == "STCG" and r.gain > ZERO for r in rows)
    pos.saw_lt112a_gain = any(
        r.term == "LTCG" and r.section == "112A" and r.gain > ZERO for r in rows
    )
    pos.saw_long_non112a_gain = any(
        r.term == "LTCG" and r.section != "112A" and r.gain > ZERO for r in rows
    )
    pos.saw_long_term_loss = any(r.term == "LTCG" and r.gain < ZERO for r in rows)
    pos.saw_short_term_loss = any(r.term == "STCG" and r.gain < ZERO for r in rows)
    running = ZERO
    minimum = ZERO
    maximum = ZERO
    for r in rows:
        running += r.gain
        if running < minimum:
            minimum = running
        if running > maximum:
            maximum = running
    pos.saw_loss_sale = minimum < ZERO
    pos.saw_gain_sale = maximum > ZERO
    if getattr(pos.cls, "guessed", False) and not _is_independent(pos, rows):
        pos.saw_dependent = True
    positives = [
        r.gain / r.units
        for r in rows
        if r.term == "LTCG" and r.section == "112A" and r.gain > ZERO and r.units > ZERO
    ]
    pos.min_lt112a_gain_per_unit = min(positives) if positives else None


def _trial_metrics_from_rows(
    pos: _Position,
    rows: tuple[RealizedGainRow, ...],
    state_raw: Mapping[_Group, Decimal],
    limit: Decimal,
) -> _TrialMetrics:
    short_gain = to_paisa(sum((r.gain for r in rows if r.term == "STCG"), ZERO))
    long_gain = to_paisa(sum((r.gain for r in rows if r.term == "LTCG"), ZERO))
    lt112a_gain = to_paisa(
        sum(
            (r.gain for r in rows if r.term == "LTCG" and r.section == "112A"),
            ZERO,
        )
    )
    combined_raw = defaultdict(Decimal, state_raw)
    for group_key, value in _raw_groups(list(rows)).items():
        combined_raw[group_key] += value
    total, slab_gain = _metrics_from_raw(combined_raw, limit)
    return _TrialMetrics(
        total_tax=total,
        slab_gain=slab_gain,
        sale_short_gain=short_gain,
        sale_long_gain=long_gain,
        sale_lt112a_gain=lt112a_gain,
        independent=_is_independent(pos, rows),
    )


def _make_warnings(
    ledger: Ledger,
    instrument,
    rows: tuple[RealizedGainRow, ...],
    sale_date: date,
    *,
    has_short_term: bool,
) -> tuple[HarvestWarning, ...]:
    warnings: list[HarvestWarning] = []
    if instrument.effective_kind == "mutual_fund":
        warnings.append(
            HarvestWarning(
                "exit_load_unknown",
                "Exit load is not known: Chavanni has no exit-load data for this fund, so the "
                "result does not include any exit load.",
            )
        )
    if has_short_term:
        all_short = bool(rows) and all(r.term == "STCG" for r in rows)
        warnings.append(
            HarvestWarning(
                code="short_term_part",
                message=(
                    ("This sale is short term. " if all_short else "Part of this sale is short term. ")
                    + "Short-term gains are taxed at 20% on listed "
                    "equity (15% before 23 July 2024) or at your slab rate for other assets, and "
                    "short-term losses can be set off against any capital gain."
                ),
            )
        )
    return tuple(warnings)


@dataclass(slots=True)
class _Position:
    account_id: int
    instrument_id: int
    account_label: str
    instrument_name: str
    isin: str | None
    kind: str
    instrument: object
    cls: object
    price: PricePoint
    prefix_lots: list
    max_units: Decimal
    step: Decimal
    breakpoints: list[Decimal]
    total_units: Decimal
    matches_bucket: bool
    may_loss: bool = True
    may_gain: bool = True
    needs_exact: bool = False
    statement_bonus_risk: bool = False
    classified: bool = False
    full_rows: tuple[RealizedGainRow, ...] | None = None
    full_invalid: _TrialMetrics | None = None
    fast_slices: _SliceData | None = None
    saw_loss_sale: bool = False
    saw_gain_sale: bool = False
    saw_lt112a_gain: bool = False
    saw_short_gain: bool = False
    saw_long_non112a_gain: bool = False
    saw_long_term_loss: bool = False
    saw_short_term_loss: bool = False
    saw_dependent: bool = False
    saw_intraday: bool = False
    saw_unknown_order: bool = False
    gain_room_unknown: bool = False
    loss_chosen: bool = False
    gain_chosen: bool = False
    gain_checked: bool = False
    room_at_check: Decimal | None = None
    min_lt112a_gain_per_unit: Decimal | None = None


def _trial_sale_event(
    position: _Position,
    eval_date: date,
    qty: Decimal,
    event_id: int,
) -> LedgerEvent:
    price = position.price.price
    return LedgerEvent(
        id=event_id,
        event_type="SELL",
        account_id=position.account_id,
        instrument_id=position.instrument_id,
        trade_date=eval_date,
        settle_date=None,
        quantity=qty,
        price=price,
        amount=to_paisa(qty * price),
        fees=ZERO,
        currency="INR",
        related_event_id=None,
        source_kind="manual",
        import_file_id=None,
        dedup_key=f"harvest-option-{event_id}",
        occurrence_index=0,
        detail={},
    )


class _TrialEvaluator:
    """Evaluate a trial sale for one account and instrument, replaying only those events."""

    def __init__(
        self,
        *,
        ledger: Ledger,
        fy: str,
        pan: str,
        position: _Position,
        eval_date: date,
        state_raw: Mapping[_Group, Decimal],
        state_metrics: _TrialMetrics,
        limit: Decimal,
        trial_event_id: int,
        extra_events: list[LedgerEvent] | None = None,
    ) -> None:
        self.ledger = ledger
        self.fy = fy
        self.pan = pan
        self.pos = position
        self.eval_date = eval_date
        self.state_raw = state_raw
        self.state_metrics = state_metrics
        self.limit = limit
        self.trial_event_id = trial_event_id
        self.cache: dict[Decimal, _TrialMetrics] = {ZERO: state_metrics}
        self.result_cache: dict[Decimal, tuple[_TrialMetrics, tuple[RealizedGainRow, ...]]] = {}
        pan_accounts = {
            aid for aid, acc in ledger.accounts.items() if acc.owner_pan == pan
        }
        # Shares from a merger or demerger have their purchases in the other company's rows.
        shares = connected_shares(ledger, {position.instrument_id})
        self.mini_events = [
            ev
            for ev in ledger.events
            if ev.account_id in pan_accounts and ev.instrument_id in shares
        ]
        if extra_events:
            extra = [
                ev
                for ev in extra_events
                if ev.instrument_id in shares and ev.account_id in pan_accounts
            ]
            accepted_ids = {ev.id for ev in extra}
            deduped = [
                ev for ev in self.mini_events if ev.id not in accepted_ids
            ]
            self.mini_events = [*deduped, *extra]
        self.actions = {iid: list(ledger.corporate_actions.get(iid, ())) for iid in shares}

    def _note(self, m: _TrialMetrics) -> None:
        pos = self.pos
        if not m.valid:
            if m.invalid_code == "intraday_match":
                pos.saw_intraday = True
            return
        if not m.independent:
            pos.saw_dependent = True
        total = m.sale_short_gain + m.sale_long_gain
        if total < ZERO:
            pos.saw_loss_sale = True
        if total > ZERO:
            pos.saw_gain_sale = True
        if m.sale_short_gain < ZERO:
            pos.saw_short_term_loss = True
        if m.sale_long_gain < ZERO:
            pos.saw_long_term_loss = True
        if m.sale_short_gain > ZERO:
            pos.saw_short_gain = True
        if m.sale_lt112a_gain > ZERO:
            pos.saw_lt112a_gain = True
        elif m.sale_long_gain > ZERO:
            pos.saw_long_non112a_gain = True

    def _draft(self, *trial: LedgerEvent) -> Ledger:
        return replace(
            self.ledger,
            events=[*self.mini_events, *trial],
            corporate_actions=self.actions,
            memo=dict(self.ledger.memo),
        )

    def lots(self) -> dict[int, object]:
        """The position's lots by id, with the ids that the rows of a trial sale have.

        Lots that a move, merger or demerger made get running numbers, which can mean another
        lot in a replay of the whole ledger.
        """
        pos = self.pos
        return {
            lot.lot_id: lot
            for lot in replay_lots(self._draft(), as_of=self.eval_date).open_lots
            if (lot.account_id, lot.instrument_id) == (pos.account_id, pos.instrument_id)
        }

    def run(self, qty: Decimal) -> tuple[_TrialMetrics, tuple[RealizedGainRow, ...]]:
        if qty in self.result_cache:
            return self.result_cache[qty]
        if qty <= ZERO:
            return self.state_metrics, ()
        pos = self.pos
        event = _trial_sale_event(pos, self.eval_date, qty, self.trial_event_id)
        draft = self._draft(event)
        rep = replay_lots(draft, as_of=self.eval_date)
        if any(
            m.sell_event_id == event.id and m.units > ZERO
            for m in rep.speculative_matches
        ):
            result = (
                _TrialMetrics(
                    valid=False,
                    invalid_code="intraday_match",
                    invalid_reason=(
                        "A sale on this date in this account would match a same-day buy as "
                        "speculative/intraday, so it is not a capital-gains sale."
                    ),
                ),
                (),
            )
            self.result_cache[qty] = result
            return result
        gains = realized_gains(
            draft, self.fy, self.pan, replay=rep, _rows_only=True
        )
        trial_incomplete = [
            ir for ir in gains.incomplete_rows if ir.sell_event_id == event.id
        ]
        if trial_incomplete:
            unknown_order = any(ir.order_uncertain for ir in trial_incomplete)
            if unknown_order:
                pos.saw_unknown_order = True
            result = (
                _TrialMetrics(
                    valid=False,
                    invalid_code=(
                        "unknown_order" if unknown_order else "sale_not_matched"
                    ),
                    invalid_reason=(
                        "Older units with an unknown purchase date are open in the same pool, "
                        "so a sale could take them first. Enter their purchase date and cost "
                        "before selling the known units."
                        if unknown_order
                        else (
                            "The trial sale could not be matched to known lots for the whole "
                            "quantity, so no gain is guessed."
                        )
                    ),
                ),
                (),
            )
            self.result_cache[qty] = result
            return result
        rows = tuple(r for r in gains.rows if r.sell_event_id == event.id)
        # `realized_gains` sorts rows by lot id; the trial slices must stay in FIFO order.
        match_order = {
            (m.lot_id, m.account_id): idx
            for idx, m in enumerate(rep.closed_matches)
            if m.sell_event_id == event.id
        }
        rows = tuple(
            sorted(
                rows,
                key=lambda r: match_order.get((r.lot_id, r.account_id), 0),
            )
        )
        if not rows or sum((r.units for r in rows), ZERO) != qty:
            result = (
                _TrialMetrics(
                    valid=False,
                    invalid_code="sale_not_matched",
                    invalid_reason=(
                        "The trial sale could not be matched to known lots for the whole "
                        "quantity, so no gain is guessed."
                    ),
                ),
                (),
            )
            self.result_cache[qty] = result
            return result
        if any(r.term == "EXEMPT" for r in rows):
            result = (
                _TrialMetrics(
                    valid=False,
                    invalid_code="exempt_disposal",
                    invalid_reason=(
                        "This sale would be exempt from capital gains, so there is no taxable "
                        "gain or loss to harvest."
                    ),
                ),
                (),
            )
            self.result_cache[qty] = result
            return result
        short_gain = to_paisa(sum((r.gain for r in rows if r.term == "STCG"), ZERO))
        long_gain = to_paisa(sum((r.gain for r in rows if r.term == "LTCG"), ZERO))
        lt112a_gain = to_paisa(
            sum(
                (r.gain for r in rows if r.term == "LTCG" and r.section == "112A"),
                ZERO,
            )
        )
        combined_raw = defaultdict(Decimal, self.state_raw)
        for group_key, value in _raw_groups(list(rows)).items():
            combined_raw[group_key] += value
        total, slab_gain = _metrics_from_raw(combined_raw, self.limit)
        metrics = _TrialMetrics(
            total_tax=total,
            slab_gain=slab_gain,
            sale_short_gain=short_gain,
            sale_long_gain=long_gain,
            sale_lt112a_gain=lt112a_gain,
            independent=_is_independent(pos, rows),
        )
        result = (metrics, rows)
        self.result_cache[qty] = result
        return result

    def metrics(self, qty: Decimal) -> _TrialMetrics:
        if qty not in self.cache:
            result, _ = self.run(qty)
            self.cache[qty] = result
            self._note(result)
        return self.cache[qty]


@dataclass(frozen=True, slots=True)
class _Slice:
    units: Decimal
    gain: Decimal
    short_gain: Decimal
    long_gain: Decimal
    lt112a_gain: Decimal
    group: _Group | None
    independent_ok: bool
    row: RealizedGainRow
    lot: object | None
    term: str
    is_lt112a: bool


class _SliceData:
    """FIFO slices of one full-account trial sale, with prefix sums for any quantity."""

    def __init__(
        self,
        rows: tuple[RealizedGainRow, ...],
        step: Decimal,
        guessed: bool,
        *,
        lots_by_id: Mapping[int, object] | None = None,
        nav_2018: Decimal | None = None,
        price: Decimal | None = None,
    ) -> None:
        self.step = step
        self.rows = rows
        self.price = price
        self.nav_2018 = nav_2018
        slots = lots_by_id or {}
        slices: list[_Slice] = []
        cumulative: list[Decimal] = []
        running = ZERO
        for row in rows:
            if row.units <= ZERO:
                continue
            bucket = _BUCKET.get(row.section)
            group = (
                (bucket, None if bucket == "SLAB" else row.tax_rate_pct)
                if bucket is not None
                else None
            )
            short_gain = row.gain if row.term == "STCG" else ZERO
            long_gain = row.gain if row.term == "LTCG" else ZERO
            lt112a_gain = (
                row.gain if row.term == "LTCG" and row.section == "112A" else ZERO
            )
            independent_ok = True if not guessed else (
                row.term == "STCG" and row.gain <= ZERO
            )
            slices.append(
                _Slice(
                    units=row.units,
                    gain=row.gain,
                    short_gain=short_gain,
                    long_gain=long_gain,
                    lt112a_gain=lt112a_gain,
                    group=group,
                    independent_ok=independent_ok,
                    row=row,
                    lot=slots.get(row.lot_id),
                    term=row.term,
                    is_lt112a=row.term == "LTCG" and row.section == "112A",
                )
            )
            running += row.units
            cumulative.append(running)
        self.slices = tuple(slices)
        self.cumulative = tuple(cumulative)
        self.max_units = running
        self.max_steps = int(
            (running / step).to_integral_value(rounding=ROUND_FLOOR)
        )
        keys: list[_Group] = []
        seen: set[_Group] = set()
        for sl in slices:
            if sl.group is not None and sl.group not in seen:
                seen.add(sl.group)
                keys.append(sl.group)
        self.groups = tuple(keys)
        self.prefix_group: dict[_Group, tuple[Decimal, ...]] = {}
        for group in self.groups:
            values = [ZERO]
            acc = ZERO
            for sl in slices:
                if sl.group == group:
                    acc += sl.gain
                values.append(acc)
            self.prefix_group[group] = tuple(values)
        prefix_short = [ZERO]
        prefix_long = [ZERO]
        prefix_lt112a = [ZERO]
        prefix_independent = [True]
        for sl in slices:
            prefix_short.append(prefix_short[-1] + sl.short_gain)
            prefix_long.append(prefix_long[-1] + sl.long_gain)
            prefix_lt112a.append(prefix_lt112a[-1] + sl.lt112a_gain)
            prefix_independent.append(prefix_independent[-1] and sl.independent_ok)
        self.prefix_short = tuple(prefix_short)
        self.prefix_long = tuple(prefix_long)
        self.prefix_lt112a = tuple(prefix_lt112a)
        self.prefix_independent = tuple(prefix_independent)

    def _partial_gain(
        self, index: int, q: Decimal, previous_units: Decimal
    ) -> Decimal:
        """The exact row gain for a partial slice inside one lot at total quantity q."""
        sl = self.slices[index]
        take = q - previous_units
        if take <= ZERO:
            return ZERO
        lot = sl.lot
        row = sl.row
        if self.price is None or lot is None:
            frac = take / sl.units if sl.units > ZERO else ZERO
            return to_paisa(sl.gain * frac)
        lot_units = getattr(lot, "remaining_units", sl.units)
        if lot_units <= ZERO:
            return ZERO
        if take == lot_units:
            cost_amt = getattr(lot, "remaining_cost", ZERO)
            acq_fee = getattr(lot, "remaining_fees", ZERO)
        else:
            frac_lot = take / lot_units
            cost_amt = getattr(lot, "remaining_cost", ZERO) * frac_lot
            acq_fee = getattr(lot, "remaining_fees", ZERO) * frac_lot
        total_sale = to_paisa(q * self.price)
        slice_sale = total_sale * take / q if q > ZERO else ZERO
        actual_cost = cost_amt + acq_fee
        cost_of_acq = actual_cost
        nav = row.fmv_2018_per_unit if row.fmv_2018_carried else self.nav_2018
        if (
            row.section == "112A"
            and nav is not None
            and row.acq_date is not None
            and grandfathering_applies(row.acq_date, row.split_date)
        ):
            fmv_total = nav * take
            cost_of_acq = max(actual_cost, min(fmv_total, slice_sale))
        return to_paisa(slice_sale) - to_paisa(cost_of_acq)

    def metrics_at(
        self, n: int, state_raw: Mapping[_Group, Decimal], limit: Decimal
    ) -> _TrialMetrics:
        from bisect import bisect_left

        q = self.step * n
        idx = bisect_left(self.cumulative, q)
        if idx >= len(self.cumulative):
            idx = len(self.cumulative) - 1
        if self.cumulative[idx] == q:
            full_count = idx + 1
            partial: _Slice | None = None
            partial_gain = ZERO
        else:
            full_count = idx
            partial = self.slices[idx]
            previous = self.cumulative[idx - 1] if idx > 0 else ZERO
            partial_gain = self._partial_gain(idx, q, previous)
        combined = defaultdict(Decimal, state_raw)
        for group in self.groups:
            value = self.prefix_group[group][full_count]
            if partial is not None and partial.group == group:
                value += partial_gain
            if value:
                combined[group] += value
        short_gain = self.prefix_short[full_count]
        long_gain = self.prefix_long[full_count]
        lt112a_gain = self.prefix_lt112a[full_count]
        if partial is not None:
            if partial.term == "STCG":
                short_gain += partial_gain
            else:
                long_gain += partial_gain
                if partial.is_lt112a:
                    lt112a_gain += partial_gain
        independent = self.prefix_independent[full_count] and (
            True if partial is None else partial.independent_ok
        )
        total, slab_gain = _metrics_from_raw(combined, limit)
        return _TrialMetrics(
            total_tax=total,
            slab_gain=slab_gain,
            sale_short_gain=short_gain,
            sale_long_gain=long_gain,
            sale_lt112a_gain=lt112a_gain,
            independent=independent,
        )


class _FastEvaluator:
    def __init__(
        self,
        data: _SliceData,
        state_raw: Mapping[_Group, Decimal],
        limit: Decimal,
        before: _TrialMetrics,
    ) -> None:
        self.data = data
        self.state_raw = state_raw
        self.limit = limit
        self.cache: dict[int, _TrialMetrics] = {0: before}

    def metrics(self, n: int) -> _TrialMetrics:
        if n not in self.cache:
            self.cache[n] = self.data.metrics_at(n, self.state_raw, self.limit)
        return self.cache[n]


def _fast_search(
    evaluator: _FastEvaluator,
    position: _Position,
    before: _TrialMetrics,
    mode: str,
    *,
    gain_room: Decimal | None = None,
) -> tuple[tuple[Decimal, _TrialMetrics] | None, bool]:
    """Find the best quantity from the prefix slices; return (result, uncertain)."""
    data = evaluator.data
    if data is None or not data.slices:
        return None, False
    step = data.step
    max_steps = data.max_steps
    if max_steps <= 0:
        return None, False
    best_key: tuple | None = None
    best_idx: int | None = None
    best_metrics: _TrialMetrics | None = None

    def consider(n: int) -> None:
        nonlocal best_key, best_idx, best_metrics
        if n <= 0:
            return
        m = evaluator.metrics(n)
        if mode == "loss":
            if not _loss_saves(before, m):
                return
            if (m.sale_short_gain + m.sale_long_gain) >= ZERO:
                return
            key: tuple = (*_metric_key(m), n)
        else:
            if not _gain_allowed(before, m, gain_room):
                return
            key = (-m.sale_lt112a_gain, n)
        if best_key is None or key < best_key:
            best_key, best_idx, best_metrics = key, n, m

    edges: set[int] = {0, max_steps}
    for cumulative in data.cumulative:
        ratio = cumulative / step
        lo = int(ratio.to_integral_value(rounding=ROUND_FLOOR))
        hi = int(ratio.to_integral_value(rounding=ROUND_CEILING))
        for value in (lo, hi):
            if 0 < value <= max_steps:
                edges.add(value)
    for n in sorted(edges):
        consider(n)

    for index, sl in enumerate(data.slices):
        previous = data.cumulative[index - 1] if index > 0 else ZERO
        cumulative = data.cumulative[index]
        lo_n = int((previous / step).to_integral_value(rounding=ROUND_FLOOR)) + 1
        hi_n = int((cumulative / step).to_integral_value(rounding=ROUND_FLOOR))
        lo_n = max(1, lo_n)
        hi_n = min(max_steps, hi_n)
        if lo_n > hi_n:
            continue
        if mode == "gain":
            # Inside one lot every figure moves one way only. A gain lot goes from allowed to too
            # big, so its last allowed quantity gains the most; a loss lot goes the other way, so
            # its first allowed quantity does. Whether the gain is above zero is checked on that
            # quantity alone: it can be false at one end of the lot and "too big" at the other.
            consider(lo_n)

            def fits(n: int) -> bool:
                return _gain_not_too_big(before, evaluator.metrics(n), gain_room)

            if sl.gain <= ZERO:
                first_fit = _first_true_index(lo_n, hi_n, fits)
                if first_fit is not None:
                    consider(first_fit)
                continue
            last_fit = _last_true_index(lo_n, hi_n, fits)
            if last_fit > 0:
                top = evaluator.metrics(last_fit).sale_lt112a_gain
                fewest = _first_true_index(
                    lo_n,
                    last_fit,
                    lambda n, t=top: evaluator.metrics(n).sale_lt112a_gain >= t,
                )
                consider(fewest if fewest is not None else last_fit)
        else:
            if sl.gain >= ZERO:
                continue
            end_metrics = evaluator.metrics(hi_n)
            if not _loss_saves(before, end_metrics):
                continue
            if (end_metrics.sale_short_gain + end_metrics.sale_long_gain) >= ZERO:
                continue
            end_key = _metric_key(end_metrics)

            def ok_loss(n: int, _end_key=end_key) -> bool:
                m = evaluator.metrics(n)
                return (
                    _loss_saves(before, m)
                    and (m.sale_short_gain + m.sale_long_gain) < ZERO
                    and _metric_key(m) <= _end_key
                )

            lo_ok = ok_loss(lo_n)
            hi_ok = ok_loss(hi_n)
            if not lo_ok and hi_ok:
                first = _first_true_index(lo_n, hi_n, ok_loss)
                if first is not None:
                    consider(first)
            elif lo_ok and not hi_ok:
                return None, True
            elif lo_ok:
                consider(lo_n)
    if best_idx is None or best_metrics is None:
        return None, False
    return (step * best_idx, best_metrics), False


def _search_best(
    evaluator: _TrialEvaluator,
    position: _Position,
    before: _TrialMetrics,
    mode: str,
    *,
    gain_room: Decimal | None = None,
) -> tuple[Decimal, _TrialMetrics] | None:
    """Exact search for holdings where bonus stripping can change the sale result."""
    step = position.step
    max_steps = int(
        (position.max_units / step).to_integral_value(rounding=ROUND_FLOOR)
    )
    points = {
        int((q / step).to_integral_value(rounding=ROUND_FLOOR))
        for q in position.breakpoints
    }
    points.update({0, max_steps})
    bps = sorted(p for p in points if 0 <= p <= max_steps)

    def res(idx: int) -> _TrialMetrics:
        return evaluator.metrics(step * idx)

    def loss_ok(m: _TrialMetrics) -> bool:
        return (
            _loss_saves(before, m)
            and (m.sale_short_gain + m.sale_long_gain) < ZERO
        )

    def gain_ok(m: _TrialMetrics) -> bool:
        return _gain_allowed(before, m, gain_room)

    def gain_fits(m: _TrialMetrics) -> bool:
        return _gain_not_too_big(before, m, gain_room)

    best_key: tuple | None = None
    best_idx: int | None = None
    best_metrics: _TrialMetrics | None = None

    def consider(idx: int) -> None:
        nonlocal best_key, best_idx, best_metrics
        if idx <= 0:
            return
        m = res(idx)
        if mode == "loss":
            if not loss_ok(m):
                return
            key: tuple = (*_metric_key(m), idx)
        else:
            if not gain_ok(m):
                return
            key = (-m.sale_lt112a_gain, idx)
        if best_key is None or key < best_key:
            best_key, best_idx, best_metrics = key, idx, m

    def boundary(a: int, b: int, pred) -> set[int]:
        if a >= b:
            return set()
        pa = pred(res(a))
        pb = pred(res(b))
        if pa == pb:
            return set()
        lo, hi = a, b
        while lo + 1 < hi:
            mid = (lo + hi) // 2
            if pred(res(mid)) == pa:
                lo = mid
            else:
                hi = mid
        found = {lo, hi}
        if lo > a:
            found.add(lo - 1)
        if hi < b:
            found.add(hi + 1)
        return found

    for a, b in zip(bps, bps[1:], strict=False):
        if a == b:
            consider(a)
            continue
        ma, mb = res(a), res(b)
        seg: set[int] = {a, b}

        def state_ok(m: _TrialMetrics) -> bool:
            return m.valid and m.independent

        va, vb = state_ok(ma), state_ok(mb)
        if va != vb:
            # Search the usable part of the segment only.
            good, bad = (a, b) if va else (b, a)
            while abs(good - bad) > 1:
                mid = (good + bad) // 2
                if state_ok(res(mid)):
                    good = mid
                else:
                    bad = mid
            a, b = (a, good) if va else (good, b)
            ma, mb = res(a), res(b)
            seg = {a, b}
        elif not va:
            continue
        if mode == "loss":
            la, lb = loss_ok(ma), loss_ok(mb)
            if la != lb:
                seg |= boundary(a, b, loss_ok)
            ka, kb = _metric_key(ma), _metric_key(mb)
            if loss_ok(mb) and (kb < ka or not loss_ok(ma)):
                seg |= boundary(
                    a,
                    b,
                    lambda m, t=kb: loss_ok(m) and _metric_key(m) <= t,
                )
            for getter in (
                lambda m: m.total_tax,
                lambda m: m.slab_gain,
            ):
                val_a, val_b = getter(ma), getter(mb)
                if val_a != val_b:
                    target = min(val_a, val_b)
                    seg |= boundary(
                        a,
                        b,
                        lambda m, g=getter, t=target: m.valid
                        and m.independent
                        and g(m) <= t,
                    )
        else:
            seg |= boundary(a, b, gain_fits)
            seg |= boundary(a, b, gain_ok)
            ga, gb = ma.sale_lt112a_gain, mb.sale_lt112a_gain
            if gain_ok(mb) and (gb > ga or not gain_ok(ma)):
                seg |= boundary(
                    a,
                    b,
                    lambda m, t=gb: gain_ok(m) and m.sale_lt112a_gain >= t,
                )
        for idx in sorted(seg):
            if 0 <= idx <= max_steps:
                consider(idx)
    if best_idx is None or best_metrics is None:
        return None
    return step * best_idx, best_metrics


def _last_true_index(lo: int, hi: int, pred) -> int:
    """Largest index in [lo, hi] where pred is true (true then false); 0 if none."""
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if pred(mid):
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _first_true_index(lo: int, hi: int, pred) -> int | None:
    """Smallest index in [lo, hi] where pred is true (false then true)."""
    while lo <= hi:
        mid = (lo + hi) // 2
        if pred(mid):
            if mid == lo or not pred(mid - 1):
                return mid
            hi = mid - 1
        else:
            lo = mid + 1
    return None


def _harvest_ignored_loss_note(
    ledger: Ledger, rep: ReplayResult, lot, eval_date: date, price: Decimal
) -> str | None:
    """Why a trial sale of this loss lot would be ignored by the bonus-stripping rule."""
    if lot.remaining_units <= ZERO or not (lot.cost_known and lot.acquired_known):
        return None
    inst = ledger.instruments.get(lot.instrument_id)
    if inst is None:
        return None
    market_value = lot.remaining_units * price
    cost = lot.cost_with_fees
    fmv_unit = effective_fmv_2018_per_unit(
        ledger,
        lot.instrument_id,
        fmv_2018_per_unit=getattr(lot, "fmv_2018_per_unit", None),
        fmv_2018_carried=getattr(lot, "fmv_2018_carried", False),
        fmv_2018_source_instrument_id=getattr(
            lot, "fmv_2018_source_instrument_id", None
        ),
    )
    if grandfathering_applies(lot.acq_date, lot.split_date) and fmv_unit is not None:
        cost = max(cost, min(fmv_unit * lot.remaining_units, market_value))
    return harvest_loss_ignored_note(
        ledger,
        rep,
        lot,
        on_date=eval_date,
        market_value=market_value,
        cost=cost,
    )


@dataclass(slots=True)
class _ChosenOption:
    position: _Position
    mode: str
    qty: Decimal
    rows: tuple[RealizedGainRow, ...]
    metrics: _TrialMetrics
    shown_gain: tuple[Decimal, Decimal, Decimal]
    shown_saving: tuple[Decimal, Decimal]


def _sum_sale_gains(rows: tuple[RealizedGainRow, ...]) -> tuple[Decimal, Decimal, Decimal]:
    short = to_paisa(sum((r.gain for r in rows if r.term == "STCG"), ZERO))
    long = to_paisa(sum((r.gain for r in rows if r.term == "LTCG"), ZERO))
    return short, long, short + long


def _actual_sequence(
    chosen: list[_ChosenOption],
    *,
    ledger: Ledger,
    fy: str,
    pan: str,
    eval_date: date,
    base_raw: Mapping[_Group, Decimal],
    base_metrics: _TrialMetrics,
    limit: Decimal,
) -> tuple[
    list[tuple[Decimal, Decimal, Decimal]],
    list[tuple[Decimal, Decimal]],
    list[list[tuple[Decimal, Decimal, Decimal]]] | None,
]:
    """Replay the list in order; return final gains, savings and per-step prefix gains."""
    if not chosen:
        return [], [], []
    def replayed_rows(
        shares: frozenset[int], trials: list[LedgerEvent]
    ) -> tuple[RealizedGainRow, ...]:
        """These shares' sales in the year with the trial sales added, for one person."""
        draft = replace(
            ledger,
            events=[
                *(
                    ev
                    for ev in ledger.events
                    if ev.account_id in pan_accounts and ev.instrument_id in shares
                ),
                *trials,
            ],
            corporate_actions={
                iid: list(ledger.corporate_actions.get(iid, ())) for iid in shares
            },
            memo={},
        )
        rep = replay_lots(draft, as_of=eval_date)
        return tuple(realized_gains(draft, fy, pan, replay=rep, _rows_only=True).rows)

    # Only a holding with a bonus in its nine-month window can change an earlier sale, and only of
    # the same share or of one joined to it by a merger or demerger. Those are replayed together;
    # every other sale keeps its own rows.
    pan_accounts = {aid for aid, acc in ledger.accounts.items() if acc.owner_pan == pan}
    group_of = {
        iid: frozenset(connected_shares(ledger, {iid}))
        for iid in {opt.position.instrument_id for opt in chosen}
    }
    replayed = {
        group_of[opt.position.instrument_id]
        for opt in chosen
        if opt.position.needs_exact or opt.position.full_invalid is not None
    }
    trials: dict[frozenset[int], list[LedgerEvent]] = {shares: [] for shares in replayed}
    raw = defaultdict(Decimal, base_raw)
    counted = {shares: _raw_groups(list(replayed_rows(shares, []))) for shares in replayed}
    event_ids: list[int | None] = []
    next_id = max((ev.id for ev in ledger.events), default=0) + 1
    gains: list[tuple[Decimal, Decimal, Decimal]] = []
    savings: list[tuple[Decimal, Decimal]] = []
    prefix_gains: list[list[tuple[Decimal, Decimal, Decimal]]] = []
    before = base_metrics
    for opt in chosen:
        shares = group_of[opt.position.instrument_id]
        if shares not in replayed:
            for group, value in _raw_groups(list(opt.rows)).items():
                raw[group] += value
            event_ids.append(None)
            gains.append(_sum_sale_gains(opt.rows))
        else:
            event_ids.append(next_id)
            trials[shares].append(_trial_sale_event(opt.position, eval_date, opt.qty, next_id))
            next_id += 1
            rows = replayed_rows(shares, trials[shares])
            for group, value in counted[shares].items():
                raw[group] -= value
            counted[shares] = _raw_groups(list(rows))
            for group, value in counted[shares].items():
                raw[group] += value
            gains.append((ZERO, ZERO, ZERO))
            by_event: dict[int, list[RealizedGainRow]] = defaultdict(list)
            for row in rows:
                by_event[row.sell_event_id].append(row)
            for k, (other, event_id) in enumerate(zip(chosen, event_ids, strict=False)):
                if event_id is not None and other.position.instrument_id in shares:
                    gains[k] = _sum_sale_gains(tuple(by_event.get(event_id, ())))
        total, slab = _metrics_from_raw(raw, limit)
        after = _TrialMetrics(total_tax=total, slab_gain=slab)
        savings.append(_option_saving(before, after))
        before = after
        prefix_gains.append(list(gains))
    return gains, savings, prefix_gains if replayed else None


def _reconcile_options(
    chosen: list[_ChosenOption],
    *,
    ledger: Ledger,
    fy: str,
    pan: str,
    eval_date: date,
    base_raw: Mapping[_Group, Decimal],
    base_metrics: _TrialMetrics,
    limit: Decimal,
) -> tuple[list[_ChosenOption], list[_ChosenOption]]:
    """Drop options whose gain or saving changes when all are recorded in the listed order."""
    kept = list(chosen)
    dropped: list[_ChosenOption] = []
    while kept:
        final_gains, savings, prefix = _actual_sequence(
            kept,
            ledger=ledger,
            fy=fy,
            pan=pan,
            eval_date=eval_date,
            base_raw=base_raw,
            base_metrics=base_metrics,
            limit=limit,
        )
        drops: set[int] = set()
        for i, opt in enumerate(kept):
            if final_gains[i] != opt.shown_gain:
                causer: int | None = None
                if prefix is not None:
                    for j in range(i + 1, len(kept)):
                        if prefix[j][i] != opt.shown_gain:
                            causer = j
                            break
                drops.add(causer if causer is not None else i)
            if savings[i] != opt.shown_saving:
                drops.add(i)
        if not drops:
            break
        for i in sorted(drops, reverse=True):
            dropped.append(kept.pop(i))
    dropped.reverse()
    return kept, dropped


def _ensure_fast_data(
    pos: _Position,
    *,
    ledger: Ledger,
    fy: str,
    pan: str,
    eval_date: date,
    state_raw: Mapping[_Group, Decimal],
    state_metrics: _TrialMetrics,
    limit: Decimal,
    trial_event_id: int,
) -> None:
    if pos.fast_slices is not None or pos.full_invalid is not None:
        return
    evaluator = _TrialEvaluator(
        ledger=ledger,
        fy=fy,
        pan=pan,
        position=pos,
        eval_date=eval_date,
        state_raw=state_raw,
        state_metrics=state_metrics,
        limit=limit,
        trial_event_id=trial_event_id,
        extra_events=None,
    )
    metrics, rows = evaluator.run(pos.max_units)
    if not metrics.valid:
        pos.full_invalid = metrics
        return
    pos.full_rows = rows
    _classify_position(pos, rows)
    if any(row.lot_id < 0 for row in rows):
        lots_by_id = evaluator.lots()
    else:
        lots_by_id = {lot.lot_id: lot for lot in pos.prefix_lots}
    pos.fast_slices = _SliceData(
        rows,
        pos.step,
        bool(getattr(pos.cls, "guessed", False)),
        lots_by_id=lots_by_id,
        nav_2018=ledger.nav_2018.get(pos.instrument_id),
        price=pos.price.price,
    )


def tax_harvesting(
    ledger: Ledger,
    fy: str,
    pan: str,
    replay: ReplayResult | None = None,
    *,
    bucket: str | None = None,
) -> TaxHarvestReport:
    """Work out harvesting options using the app's own trial-sale tax calculation.

    One suggestion is made per account and instrument: the oldest units first, for the quantity
    whose trial sale gives the best result under the tax estimate and slab-rate gain rules. Gain
    and loss lists are worked out separately; a locked ELSS lot stops the oldest units first order.
    """
    fy_start, fy_end = fy_bounds(fy)
    today = today_ist()
    current_fy = indian_fy(today)
    is_current = fy == current_fy
    year_note: str | None = None
    if not is_current:
        if fy_end < today:
            year_note = (
                f"FY {fy} has ended (closed). Nothing can be sold in a closed financial year, "
                "so no harvesting options are suggested."
            )
        else:
            year_note = (
                f"FY {fy} has not started yet (today is in FY {current_fy}). Harvesting options "
                "are shown only for the current financial year using today's prices."
            )
    eval_date = today if is_current else min(ledger.as_of, fy_end)
    rep = (
        replay
        if (replay is not None and eval_date == ledger.as_of)
        else replay_lots(ledger, as_of=eval_date)
    )
    gains = realized_gains(ledger, fy, pan, replay=rep)
    headroom_note = None if gains.totals_complete else HEADROOM_UNKNOWN_NOTE
    base_report = TaxHarvestReport(
        fy=fy,
        pan=pan,
        ltcg_112a_realized=gains.ltcg_112a_gain,
        ltcg_112a_limit=gains.ltcg_112a_exemption_limit,
        ltcg_112a_headroom=gains.ltcg_112a_headroom,
        stcg_realized=gains.stcg_111a_gain,
        gain_suggestions=[],
        loss_suggestions=[],
        left_out=[],
        rows_filter=bucket or "all",
        excluded_sales_count=gains.excluded_sales_count,
        estimate_note=gains.estimate_note,
        headroom_note=headroom_note,
        year_note=year_note,
        exemption_order_rule_ids=gains.exemption_order_rule_ids,
        exemption_order_rule_evidence=gains.exemption_order_rule_evidence,
        exemption_order_note=gains.exemption_order_note,
    )
    if not is_current:
        return base_report

    limit = gains.ltcg_112a_exemption_limit
    base_rows = list(gains.rows)
    base_raw = _raw_groups(base_rows)
    base_total, base_slab = _metrics_from_raw(base_raw, limit)
    before_zero = _TrialMetrics(total_tax=base_total, slab_gain=base_slab)

    # One group per account and instrument, oldest units first.
    groups: dict[tuple[int, int], list] = defaultdict(list)
    for lot in rep.open_lots:
        if lot.owner_pan != pan or lot.remaining_units <= ZERO:
            continue
        groups[(lot.account_id, lot.instrument_id)].append(lot)
    ordered_keys = sorted(
        groups,
        key=lambda k: (
            ledger.instruments[k[1]].name,
            ledger.accounts[k[0]].institution,
            ledger.accounts[k[0]].external_id,
            k[1],
            k[0],
        ),
    )

    positions: list[_Position] = []

    # Per-holding accumulator so one row shows every reason together.
    acc_reasons: dict[tuple[int, int], list[HarvestReason]] = defaultdict(list)
    acc_units: dict[tuple[int, int], Decimal] = {}
    acc_total: dict[tuple[int, int], Decimal] = {}
    acc_locked: dict[tuple[int, int], Decimal] = {}
    acc_unlock_first: dict[tuple[int, int], date] = {}
    acc_unlock_last: dict[tuple[int, int], date] = {}

    def add_reason(key: tuple[int, int], code: str, message: str) -> None:
        existing = acc_reasons[key]
        if not any(r.code == code and r.message == message for r in existing):
            existing.append(HarvestReason(code, message))

    bonus_action_risk_cache: dict[int, bool] = {}
    statement_risk_cache: dict[int, bool] = {}

    def bonus_action_risk(instrument_id: int) -> bool:
        if instrument_id not in bonus_action_risk_cache:
            bonus_action_risk_cache[instrument_id] = _bonus_action_can_apply(
                ledger, instrument_id, eval_date
            )
        return bonus_action_risk_cache[instrument_id]

    def statement_risk(instrument_id: int) -> bool:
        if instrument_id not in statement_risk_cache:
            statement_risk_cache[instrument_id] = _statement_bonus_credit_risk(
                ledger, rep, pan, instrument_id, eval_date
            )
        return statement_risk_cache[instrument_id]

    for account_id, instrument_id in ordered_keys:
        key = (account_id, instrument_id)
        lots = groups[key]
        inst = ledger.instruments[instrument_id]
        acc = ledger.accounts[account_id]
        account_label = format_account_label(acc.institution, acc.external_id, acc.kind)
        total_units = sum((lot.remaining_units for lot in lots), ZERO)
        if requires_manual_tax(inst.kind, inst.isin):
            acc_total[key] = total_units
            add_reason(
                key,
                "custom_asset_tax_unsupported",
                "The app has no tax rule for custom assets or bonds; work out any sale by hand.",
            )
            continue
        acc_total[key] = total_units
        matches_bucket = inst.matches_bucket(bucket)

        elss = elss_status(
            # A stored ETF is never ELSS; a fund unit stored as equity with no AMFI heading
            # keeps its unknown ELSS status (its effective kind may look like an ETF).
            kind=inst.kind,
            name=inst.name,
            category=inst.category,
            sub_category=inst.sub_category,
            ticker=inst.ticker,
            isin=inst.isin,
        )
        first_blocked_index: int | None = None
        missing_cost_units = ZERO
        missing_date_units = ZERO
        locked_units = ZERO
        unlock_dates: list[date] = []
        for idx, lot in enumerate(lots):
            if not lot.cost_known:
                missing_cost_units += lot.remaining_units
            if not lot.acquired_known:
                missing_date_units += lot.remaining_units
            if first_blocked_index is None and (
                not lot.cost_known or not lot.acquired_known
            ):
                first_blocked_index = idx
        if missing_cost_units > ZERO:
            add_reason(
                key,
                "cost_unknown",
                "The cost is unknown for some units here, so no gain or loss is guessed for them "
                "or for newer units behind them when selling oldest units first.",
            )
        if missing_date_units > ZERO:
            add_reason(
                key,
                "purchase_date_unknown",
                "The purchase date is unknown for some units here, so no holding period, gain or "
                "loss is guessed for them or for newer units behind them when selling oldest units first.",
            )
        if elss is None:
            add_reason(
                key,
                "elss_unknown",
                "It is not known whether this fund is a tax-saving ELSS fund with a three-year "
                "lock-in: its AMFI category is not known, so no sale is suggested until it is.",
            )
            first_blocked_index = 0
        elif elss:
            for idx, lot in enumerate(lots):
                if not lot.acquired_known:
                    continue
                unlock = add_months(lot.acq_date, 36)
                if eval_date < unlock:
                    locked_units += lot.remaining_units
                    unlock_dates.append(unlock)
                    if first_blocked_index is None or idx < first_blocked_index:
                        first_blocked_index = idx
            if locked_units > ZERO:
                first = min(unlock_dates)
                last = max(unlock_dates)
                locked_text = harvest_decimal_text(locked_units, 0).rstrip(".") or "0"
                unit_word = "unit" if locked_units == 1 else "units"
                message = (
                    f"These ELSS units are locked for three years from purchase: {locked_text} "
                    f"{unit_word} unlock from {first.isoformat()}"
                    + (f" to {last.isoformat()}" if last != first else "")
                    + ". The locked lot stops any newer units behind it."
                )
                add_reason(key, "elss_locked", message)
                acc_locked[key] = locked_units
                acc_unlock_first[key] = first
                acc_unlock_last[key] = last

        prefix_lots = lots if first_blocked_index is None else lots[:first_blocked_index]
        step = _step_for(inst.effective_kind)
        max_units = _floor_to_step(
            sum((lot.remaining_units for lot in prefix_lots), ZERO), step
        )
        blocked_units = max(ZERO, total_units - max_units) if prefix_lots != lots else ZERO
        if max_units <= ZERO:
            if prefix_lots and first_blocked_index is None and elss is not None:
                add_reason(
                    key,
                    "below_minimum_quantity",
                    f"Less than one sellable unit ({step}) is held, so no sale is suggested.",
                )
            if blocked_units > ZERO:
                acc_units[key] = max(acc_units.get(key, ZERO), blocked_units)
            continue

        pt, price_code, price_reason = _harvest_price(ledger, instrument_id, eval_date)
        if pt is None:
            add_reason(key, price_code or "price_unknown", price_reason or "The price is unknown.")
            acc_units[key] = total_units
            continue

        cls = scheme_class_on(ledger, instrument_id, eval_date)
        breakpoints = _harvest_breakpoints(prefix_lots, step, max_units)
        unit_costs = [
            (lot.cost_with_fees / lot.remaining_units)
            for lot in prefix_lots
            if lot.remaining_units > ZERO
        ]
        may_loss = any(uc > pt.price for uc in unit_costs)
        may_gain = any(uc < pt.price for uc in unit_costs)
        statement_bonus_risk = statement_risk(instrument_id)
        needs_exact = bonus_action_risk(instrument_id) or statement_bonus_risk
        pos = _Position(
            account_id=account_id,
            instrument_id=instrument_id,
            account_label=account_label,
            instrument_name=inst.name,
            isin=inst.isin,
            kind=inst.kind,
            instrument=inst,
            cls=cls,
            price=pt,
            prefix_lots=prefix_lots,
            max_units=max_units,
            step=step,
            breakpoints=breakpoints,
            total_units=total_units,
            matches_bucket=matches_bucket,
            may_loss=may_loss,
            may_gain=may_gain,
            needs_exact=needs_exact,
            statement_bonus_risk=statement_bonus_risk,
        )
        positions.append(pos)
        if blocked_units > ZERO or first_blocked_index is not None:
            acc_units[key] = max(acc_units.get(key, ZERO), blocked_units)

    trial_event_id = max((ev.id for ev in ledger.events), default=0) + 1
    rate_pct = ltcg_112a_rate(fy)

    def fallback_exact(
        pos: _Position,
        before: _TrialMetrics,
        mode: str,
        *,
        gain_room: Decimal | None,
        event_id: int,
        state_raw: Mapping[_Group, Decimal],
        state_metrics: _TrialMetrics,
        extra_events: list[LedgerEvent] | None,
    ) -> tuple[Decimal, _TrialMetrics, tuple[RealizedGainRow, ...]] | None:
        evaluator = _TrialEvaluator(
            ledger=ledger,
            fy=fy,
            pan=pan,
            position=pos,
            eval_date=eval_date,
            state_raw=state_raw,
            state_metrics=state_metrics,
            limit=limit,
            trial_event_id=event_id,
            extra_events=extra_events,
        )
        full_metrics, full_rows = evaluator.run(pos.max_units)
        if full_metrics.valid and not pos.classified:
            pos.full_rows = full_rows
            _classify_position(pos, full_rows)
        best = _search_best(
            evaluator,
            pos,
            before,
            mode,
            gain_room=gain_room if mode == "gain" else None,
        )
        if best is None:
            return None
        qty, metrics = best
        if qty == pos.max_units and full_metrics.valid:
            rows = full_rows
        else:
            metrics, rows = evaluator.run(qty)
        if mode == "gain":
            if not _gain_allowed(before, metrics, gain_room):
                return None
        else:
            if not _loss_saves(before, metrics):
                return None
            if (metrics.sale_short_gain + metrics.sale_long_gain) >= ZERO:
                return None
        return qty, metrics, rows

    def process_pass(mode: str) -> list[_ChosenOption]:
        state_rows = list(base_rows)
        state_raw = defaultdict(Decimal, base_raw)
        state_metrics = before_zero
        state_headroom: Decimal | None = (
            gains.ltcg_112a_headroom if gains.totals_complete else None
        )
        accepted: list[_ChosenOption] = []
        accepted_events: list[LedgerEvent] = []
        for pos in positions:
            if mode == "gain" and pos.loss_chosen:
                continue
            if mode == "loss":
                if not pos.may_loss:
                    continue
                if pos.statement_bonus_risk:
                    continue
                if state_metrics.total_tax == ZERO and state_metrics.slab_gain == ZERO:
                    continue
            else:
                if not pos.may_gain:
                    continue
                if not gains.totals_complete:
                    pos.gain_room_unknown = True
                    continue
                pos.gain_checked = True
                pos.room_at_check = state_headroom
            event_id = trial_event_id + len(accepted)
            if not pos.needs_exact:
                _ensure_fast_data(
                    pos,
                    ledger=ledger,
                    fy=fy,
                    pan=pan,
                    eval_date=eval_date,
                    state_raw=state_raw,
                    state_metrics=state_metrics,
                    limit=limit,
                    trial_event_id=event_id,
                )
            if mode == "gain" and state_headroom is not None and state_headroom <= ZERO:
                if pos.needs_exact and not pos.classified:
                    evaluator = _TrialEvaluator(
                        ledger=ledger,
                        fy=fy,
                        pan=pan,
                        position=pos,
                        eval_date=eval_date,
                        state_raw=state_raw,
                        state_metrics=state_metrics,
                        limit=limit,
                        trial_event_id=event_id,
                        extra_events=accepted_events if pos.needs_exact else None,
                    )
                    full_metrics, full_rows = evaluator.run(pos.max_units)
                    if full_metrics.valid:
                        pos.full_rows = full_rows
                        _classify_position(pos, full_rows)
                continue
            before = state_metrics
            selected: tuple[Decimal, _TrialMetrics, tuple[RealizedGainRow, ...]] | None = None
            if pos.needs_exact or pos.full_invalid is not None:
                selected = fallback_exact(
                    pos,
                    before,
                    mode,
                    gain_room=state_headroom if mode == "gain" else None,
                    event_id=event_id,
                    state_raw=state_raw,
                    state_metrics=state_metrics,
                    extra_events=accepted_events if pos.needs_exact else None,
                )
            else:
                if pos.fast_slices is None:
                    continue
                fast_eval = _FastEvaluator(pos.fast_slices, state_raw, limit, before)
                predicted, uncertain = _fast_search(
                    fast_eval,
                    pos,
                    before,
                    mode,
                    gain_room=state_headroom if mode == "gain" else None,
                )
                if uncertain:
                    selected = fallback_exact(
                        pos,
                        before,
                        mode,
                        gain_room=state_headroom if mode == "gain" else None,
                        event_id=event_id,
                        state_raw=state_raw,
                        state_metrics=state_metrics,
                        extra_events=None,
                    )
                elif predicted is not None:
                    qty_pred, _pred_metrics = predicted
                    if qty_pred == pos.max_units and pos.full_rows is not None:
                        exact_rows = pos.full_rows
                        exact_metrics = _trial_metrics_from_rows(
                            pos, exact_rows, state_raw, limit
                        )
                    else:
                        evaluator = _TrialEvaluator(
                            ledger=ledger,
                            fy=fy,
                            pan=pan,
                            position=pos,
                            eval_date=eval_date,
                            state_raw=state_raw,
                            state_metrics=state_metrics,
                            limit=limit,
                            trial_event_id=event_id,
                            extra_events=None,
                        )
                        exact_metrics, exact_rows = evaluator.run(qty_pred)
                    ok = (
                        _gain_allowed(before, exact_metrics, state_headroom)
                        if mode == "gain"
                        else (
                            _loss_saves(before, exact_metrics)
                            and (exact_metrics.sale_short_gain + exact_metrics.sale_long_gain)
                            < ZERO
                        )
                    )
                    if ok:
                        selected = (qty_pred, exact_metrics, exact_rows)
                    else:
                        selected = fallback_exact(
                            pos,
                            before,
                            mode,
                            gain_room=state_headroom if mode == "gain" else None,
                            event_id=event_id,
                            state_raw=state_raw,
                            state_metrics=state_metrics,
                            extra_events=None,
                        )
            if selected is None:
                continue
            qty, metrics, rows = selected
            if mode == "loss":
                pos.loss_chosen = True
            else:
                pos.gain_chosen = True
            chosen = _ChosenOption(
                position=pos,
                mode=mode,
                qty=qty,
                rows=rows,
                metrics=metrics,
                shown_gain=(
                    metrics.sale_short_gain,
                    metrics.sale_long_gain,
                    metrics.sale_short_gain + metrics.sale_long_gain,
                ),
                shown_saving=_option_saving(before, metrics),
            )
            accepted.append(chosen)
            accepted_events.append(_trial_sale_event(pos, eval_date, qty, event_id))
            state_rows = [*state_rows, *rows]
            for group_key, value in _raw_groups(list(rows)).items():
                state_raw[group_key] += value
            total, slab_gain = _metrics_from_raw(state_raw, limit)
            state_metrics = _TrialMetrics(total_tax=total, slab_gain=slab_gain)
            if mode == "gain":
                state_headroom = ltcg_112a_headroom(state_rows, limit, rate_pct)
        return accepted

    loss_accepted = process_pass("loss")
    gain_accepted = process_pass("gain")

    loss_kept, loss_dropped = _reconcile_options(
        loss_accepted,
        ledger=ledger,
        fy=fy,
        pan=pan,
        eval_date=eval_date,
        base_raw=base_raw,
        base_metrics=before_zero,
        limit=limit,
    )
    gain_kept, gain_dropped = _reconcile_options(
        gain_accepted,
        ledger=ledger,
        fy=fy,
        pan=pan,
        eval_date=eval_date,
        base_raw=base_raw,
        base_metrics=before_zero,
        limit=limit,
    )
    dropped_options = [*loss_dropped, *gain_dropped]

    def make_suggestion(
        opt: _ChosenOption,
        warnings: tuple[HarvestWarning, ...],
    ) -> HarvestSuggestion:
        pos = opt.position
        rows = opt.rows
        metrics = opt.metrics
        base_rule_notes: list[str] = []
        bonus_notes: list[str] = []
        for r in rows:
            bonus_note = r.bonus_stripping_note
            rule_note = r.rule_note
            if bonus_note and rule_note:
                rule_note = rule_note.removesuffix(bonus_note).strip() or None
            if rule_note:
                base_rule_notes.append(rule_note)
            if bonus_note:
                bonus_notes.append(bonus_note)
        bonus_adjustment = to_paisa(
            sum((r.bonus_stripping_cost_adjustment for r in rows), ZERO)
        )
        rule_ids: list[str] = []
        assumptions: list[str] = []
        section_labels: list[str] = []
        for r in rows:
            for rid in r.rule_ids:
                if rid not in rule_ids:
                    rule_ids.append(rid)
            for item in r.assumptions:
                if item not in assumptions:
                    assumptions.append(item)
            if r.section_label and r.section_label not in section_labels:
                section_labels.append(r.section_label)
        if (
            bonus_adjustment > ZERO or bonus_notes
        ) and "bonus_stripping" not in rule_ids:
            rule_ids.append("bonus_stripping")
        return HarvestSuggestion(
            account_id=pos.account_id,
            account_label=pos.account_label,
            instrument_id=pos.instrument_id,
            instrument_name=pos.instrument_name,
            isin=pos.isin,
            kind=pos.kind,
            scheme_basis=pos.cls.basis,
            scheme_basis_source=pos.cls.source,
            sale_date=eval_date,
            price=pos.price.price,
            price_date=pos.price.as_of,
            sale_amount=to_paisa(opt.qty * pos.price.price),
            units=opt.qty,
            short_term_gain=metrics.sale_short_gain,
            long_term_gain=metrics.sale_long_gain,
            total_gain=metrics.sale_short_gain + metrics.sale_long_gain,
            warnings=warnings,
            rule_notes=tuple(dict.fromkeys(base_rule_notes)),
            bonus_stripping_adjustment=bonus_adjustment,
            bonus_stripping_note=(
                " ".join(dict.fromkeys(bonus_notes)) if bonus_notes else None
            ),
            sold_lots=tuple(
                (
                    r.acq_date,
                    r.split_date,
                    r.fmv_2018_per_unit,
                    r.fmv_2018_carried,
                    r.fmv_2018_source_instrument_id,
                )
                for r in rows
            ),
            rule_ids=tuple(rule_ids),
            rule_evidence=(
                "unverified"
                if any(r.demat_link_note for r in rows)
                else _row_evidence(tuple(rule_ids))
            ),
            assumptions=tuple(assumptions),
            section_labels=tuple(section_labels),
        )

    def build_list(
        chosen: list[_ChosenOption], *, add_room_warning: bool
    ) -> list[HarvestSuggestion]:
        room_rows = list(base_rows)
        out: list[HarvestSuggestion] = []
        for opt in chosen:
            rows = opt.rows
            has_short = any(r.term == "STCG" for r in rows)
            warnings = list(
                _make_warnings(
                    ledger,
                    opt.position.instrument,
                    rows,
                    eval_date,
                    has_short_term=has_short,
                )
            )
            if add_room_warning and gains.totals_complete:
                room_before = ltcg_112a_headroom(room_rows, limit, rate_pct)
                room_after = ltcg_112a_headroom([*room_rows, *rows], limit, rate_pct)
                if room_after < room_before:
                    used = room_before - room_after
                    warnings.append(
                        HarvestWarning(
                            code="uses_tax_free_room",
                            message=(
                                f"This loss also reduces the tax-free room left for long-term "
                                f"equity gains by {_money_text(used)} (from "
                                f"{_money_text(room_before)} to {_money_text(room_after)}). "
                                "Gain and loss suggestions are worked out separately; check both "
                                "before selling."
                            ),
                        )
                    )
            out.append(make_suggestion(opt, tuple(warnings)))
            room_rows.extend(rows)
        return out

    loss_suggestions = build_list(loss_kept, add_room_warning=True)
    gain_suggestions = build_list(gain_kept, add_room_warning=False)

    chosen_keys = {
        (opt.position.account_id, opt.position.instrument_id)
        for opt in [*loss_kept, *gain_kept]
    }
    dropped_keys = {
        (opt.position.account_id, opt.position.instrument_id)
        for opt in dropped_options
    }
    dropped_keys -= chosen_keys

    # Left-out reasons for every holding that has no option, or has blocked units.
    for pos in positions:
        key = (pos.account_id, pos.instrument_id)
        if key in chosen_keys:
            if key not in acc_units:
                continue
        else:
            if key in dropped_keys:
                add_reason(
                    key,
                    "option_dropped",
                    "This option was left out because recording the suggestions in order would "
                    "change an earlier suggestion or its saving. Check the options above before "
                    "selling.",
                )
            if pos.statement_bonus_risk and (pos.may_loss or pos.saw_loss_sale):
                add_reason(
                    key,
                    "bonus_stripping",
                    "The bonus-stripping rule may apply to a loss on this holding: bonus units "
                    "were credited by a statement with no saved bonus action, so the record date "
                    "is not known. Save the bonus with its record date first; until then no loss "
                    "sale is suggested.",
                )
            if pos.may_loss and not pos.statement_bonus_risk:
                for lot in pos.prefix_lots:
                    ignored_note = _harvest_ignored_loss_note(
                        ledger, rep, lot, eval_date, pos.price.price
                    )
                    if ignored_note:
                        add_reason(key, "bonus_stripping", ignored_note)
            if pos.gain_room_unknown:
                add_reason(
                    key,
                    "tax_estimate_incomplete",
                    "Some sales this year need a cost, purchase date or sale price, so the tax "
                    "estimate is incomplete and no gain option is suggested here.",
                )
            if pos.saw_dependent:
                add_reason(key, "tax_class_guessed", _GUESSED_DEPENDENT_REASON)
            if pos.saw_intraday:
                add_reason(
                    key,
                    "intraday_match",
                    "A sale today in this account would match a same-day buy as speculative/"
                    "intraday, so no capital-gains option is suggested.",
                )
            if pos.saw_unknown_order:
                order_message = (
                    "Unknown-date units in the same account pool may have been bought before "
                    "these known units and sold first, so no holding period, gain or loss is "
                    "guessed until their purchase date and cost are entered."
                )
                existing = acc_reasons.get(key, [])
                if any(r.code == "purchase_date_unknown" for r in existing):
                    acc_reasons[key] = [
                        HarvestReason(r.code, order_message)
                        if r.code == "purchase_date_unknown"
                        else r
                        for r in existing
                    ]
                else:
                    add_reason(key, "purchase_date_unknown", order_message)
            loss_sale = pos.saw_loss_sale or (
                pos.may_loss and not pos.classified and not pos.statement_bonus_risk
            )
            if loss_sale and not pos.statement_bonus_risk:
                has_long_gain_now = any(
                    r.gain > ZERO and r.term == "LTCG" for r in base_rows
                )
                if not any(r.gain > ZERO for r in base_rows):
                    add_reason(
                        key,
                        "no_offsettable_gains",
                        "There are no realised capital gains this year for a loss to offset, so "
                        "no loss sale is suggested.",
                    )
                elif pos.saw_long_term_loss and not has_long_gain_now:
                    add_reason(
                        key,
                        "long_term_loss_needs_long_term_gains",
                        "A long-term loss can be set off only against long-term gains, and there "
                        "are no long-term realised gains left to offset this one.",
                    )
                else:
                    add_reason(
                        key,
                        "loss_saves_no_tax",
                        "A loss here saves no tax this year: any gain it could offset is already "
                        "covered by the tax-free limit or by other losses.",
                    )
            if pos.saw_gain_sale:
                if pos.saw_lt112a_gain:
                    room = pos.room_at_check
                    per_unit = pos.min_lt112a_gain_per_unit
                    if room is not None and room <= ZERO:
                        add_reason(
                            key,
                            "tax_free_limit_used",
                            "The tax-free limit for long-term equity gains this year is already "
                            "used by earlier gains or the options above, so no gain sale is "
                            "suggested here.",
                        )
                    elif (
                        room is not None
                        and per_unit is not None
                        and per_unit * pos.step > room
                    ):
                        smallest = to_paisa(per_unit * pos.step)
                        per_unit_text = to_paisa(per_unit)
                        unit_text = "one unit" if pos.step == 1 else f"{pos.step} units"
                        add_reason(
                            key,
                            "gain_above_room",
                            f"Even {unit_text} would add a gain of {_money_text(smallest)} "
                            f"({_money_text(per_unit_text)} per unit), more than the "
                            f"{_money_text(room)} tax-free room left.",
                        )
                    elif pos.saw_short_gain:
                        add_reason(
                            key,
                            "only_short_term_gains",
                            "This holding's gain is short-term, so it is taxed at 20% on listed "
                            "equity (15% before 23 July 2024) or at your slab rate and is not "
                            "covered by the long-term equity tax-free limit.",
                        )
                elif pos.saw_short_gain:
                    add_reason(
                        key,
                        "only_short_term_gains",
                        "This holding's gain is short-term, so it is taxed at 20% on listed "
                        "equity (15% before 23 July 2024) or at your slab rate and is not "
                        "covered by the long-term equity tax-free limit.",
                    )
                elif pos.saw_long_non112a_gain:
                    add_reason(
                        key,
                        "gain_not_tax_free_equity",
                        "This kind of holding has no tax-free limit for long-term gains, so "
                        "booking the gain now saves nothing.",
                    )
            if not acc_reasons.get(key):
                add_reason(
                    key,
                    "no_tax_change",
                    "Selling here at the recorded price would not change the estimated tax or "
                    "slab-rate gain.",
                )

    # Build one left-out row per holding, with all reasons together.
    left_out: list[HarvestLeftOut] = []
    all_keys = sorted(
        set(acc_reasons) | set(acc_units),
        key=lambda k: (
            ledger.instruments[k[1]].name,
            ledger.accounts[k[0]].institution,
            ledger.accounts[k[0]].external_id,
            k[1],
            k[0],
        ),
    )
    for key in all_keys:
        reasons = acc_reasons.get(key, [])
        if not reasons:
            if key not in acc_units:
                continue
        account_id, instrument_id = key
        inst = ledger.instruments[instrument_id]
        acc = ledger.accounts[account_id]
        if not inst.matches_bucket(bucket):
            continue
        if key in chosen_keys:
            if key not in acc_units:
                continue
            units = acc_units[key]
        else:
            units = acc_total.get(key, ZERO)
        if units <= ZERO:
            continue
        left_out.append(
            HarvestLeftOut(
                account_id=account_id,
                account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                instrument_id=instrument_id,
                instrument_name=inst.name,
                isin=inst.isin,
                kind=inst.kind,
                units=units,
                reasons=tuple(reasons),
                locked_units=acc_locked.get(key, ZERO),
                unlocks_on=acc_unlock_first.get(key),
                unlocks_last_on=acc_unlock_last.get(key),
            )
        )

    if bucket and bucket != "all":
        gain_suggestions = [
            s
            for s in gain_suggestions
            if ledger.instruments[s.instrument_id].matches_bucket(bucket)
        ]
        loss_suggestions = [
            s
            for s in loss_suggestions
            if ledger.instruments[s.instrument_id].matches_bucket(bucket)
        ]

    loss_offset_note = None
    if any(
        any(
            r.code
            in ("no_offsettable_gains", "long_term_loss_needs_long_term_gains", "loss_saves_no_tax")
            for r in row.reasons
        )
        for row in left_out
    ):
        loss_offset_note = (
            "A loss sale is suggested only where it lowers the estimated tax or the gain taxed "
            "at slab rates without raising the other; a loss that only offsets gains already "
            "covered by the tax-free limit saves nothing. A long-term loss can offset only "
            "long-term gains."
        )

    return TaxHarvestReport(
        fy=fy,
        pan=pan,
        ltcg_112a_realized=gains.ltcg_112a_gain,
        ltcg_112a_limit=gains.ltcg_112a_exemption_limit,
        ltcg_112a_headroom=gains.ltcg_112a_headroom,
        stcg_realized=gains.stcg_111a_gain,
        gain_suggestions=gain_suggestions,
        loss_suggestions=loss_suggestions,
        left_out=left_out,
        rows_filter=bucket or "all",
        excluded_sales_count=gains.excluded_sales_count,
        estimate_note=gains.estimate_note,
        loss_offset_note=loss_offset_note,
        headroom_note=headroom_note,
        year_note=year_note,
        estimate_leaves_out=gains.estimate_leaves_out,
        exemption_order_rule_ids=gains.exemption_order_rule_ids,
        exemption_order_rule_evidence=gains.exemption_order_rule_evidence,
        exemption_order_note=gains.exemption_order_note,
    )


def has_approaching_ltcg_lot(
    ledger: Ledger, *, pan: str | None = None, within_days: int = 30
) -> list[tuple[str, int, date, str | None]]:
    """Return `(name, days, date, note)` for lots crossing the 12-month equity LTCG boundary within
    `within_days`. `note` is the "not verified" line when the date rests on a reading nothing settles
    (a split lot), else None.

    A lot's term comes from `open_lot_term`, as on Holdings, Lots and the Tax page. For a lot that
    went through a split it depends on whether the lot is at a gain, so one with no price or an
    unknown cost is left out: its term is unknown.
    """
    rep = replay_lots(ledger)
    hits: list[tuple[str, int, date, str | None]] = []
    for lot in rep.open_lots:
        if pan and lot.owner_pan != pan:
            continue
        if lot.remaining_units <= ZERO or not lot.acquired_known:
            continue
        inst = ledger.instruments[lot.instrument_id]
        cls = scheme_class_on(ledger, lot.instrument_id, ledger.as_of)
        if cls.basis != "equity_oriented" or cls.guessed:
            continue
        pt = (
            latest_price(ledger, lot.instrument_id, max_step_back_days=None)
            if lot.split_date is not None
            else None
        )
        decision = open_lot_term(
            kind=inst.effective_kind,
            scheme_basis=cls.basis,
            acq_date=lot.acq_date,
            on_date=ledger.as_of,
            split_date=lot.split_date,
            market_value=lot.remaining_units * pt.price if pt is not None else None,
            cost=lot.cost_with_fees if lot.cost_known else None,
            guessed=cls.guessed,
            in_demat=account_holds_in_demat(ledger.accounts.get(lot.account_id), ledger, lot.instrument_id),
        )
        if decision is None:
            continue
        # See docs/tax-rules.md#holding-periods: long-term from the day after the 12-month mark.
        delta = decision.ltcg_threshold_days + 1 - decision.holding_days
        if 0 <= delta <= within_days:
            hits.append((inst.name, delta, ledger.as_of + timedelta(days=delta), decision.not_verified_note))
    return hits
