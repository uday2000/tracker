"""Pydantic v2 response and request models for FastAPI OpenAPI generation."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, Field, StrictBool

SQLITE_INT_MIN = -(1 << 63)
SQLITE_INT_MAX = (1 << 63) - 1


def _check_sqlite_id(value: object) -> int:
    """One shared id validator: reject booleans and values SQLite's 64-bit INTEGER cannot hold."""
    if isinstance(value, bool):
        raise ValueError("ID must be a whole number within SQLite's 64-bit range.")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        digits = text[1:] if text[:1] in ("+", "-") else text
        if not text.isascii() or not digits.isascii() or not digits.isdigit():
            raise ValueError("ID must be a whole number within SQLite's 64-bit range.")
        number = int(text)
    else:
        raise ValueError("ID must be a whole number within SQLite's 64-bit range.")
    if not SQLITE_INT_MIN <= number <= SQLITE_INT_MAX:
        raise ValueError("ID is outside SQLite's signed 64-bit range.")
    return number


SqliteId = Annotated[int, BeforeValidator(_check_sqlite_id)]
# The parser in core.ledger.corporate_actions also refuses booleans with HTTP 400, so keep bool in
# the input union instead of letting Pydantic coerce JSON true/false to 1/0.
ActionNumber = str | int | float | bool

QUALITY_REASONS_DESC = (
    "Reason codes for a missing or estimated figure: `cost_unknown`, `purchase_date_unknown`, "
    "`sale_price_unknown`, `disposal_value_unknown`, `price_missing`, `unmatched_disposal`, "
    "`fmv_2018_missing`, `units_mismatch`, `price_stale`, `classification_guessed`, "
    "`holding_period_unverified`, `epf_employee_amount_missing`, `epf_split_unknown`, "
    "`provident_invested_unknown`, `bonus_stripping`, `segregation_cost_unverified` and `sgb_price_estimated`. The `quality` object carries the state, counts "
    "and affected value; see core/ledger/quality.py (issue #17)."
)


class QualityReasonDto(BaseModel):
    """One reason once, with how many items it affects and the value (null = amount not known)."""

    code: str
    label: str = Field(description="Short plain-language label, from core/ledger/quality.py.")
    note: str = Field(description="Plain-language explanation and what to do.")
    count: int = Field(description="How many items this reason affects.")
    value: str | None = Field(
        description="Affected rupee value (2 decimals), or null when the amount is not known."
    )
    value_unknown: bool = Field(
        description="True when the affected rupee amount itself is not known; never a made-up zero."
    )
    link_path: str | None = Field(description="Screen that fixes this reason, or null.")
    link_label: str | None = None


class QualityDto(BaseModel):
    """The app-wide data-quality state of one figure or total (issue #17).

    States: `exact` (all inputs known), `estimated` (a figure given from a guess, old price or an
    unverified rule), `unknown` (the figure cannot be given and is shown as —, never ₹0) and
    `incomplete` (a total that leaves something out; `reasons` says how much value / how many
    items are affected). A total takes the worst state of its parts, with every reason once.
    An empty portfolio is `unknown` (nothing to judge), never `exact`.
    """

    state: str = Field(description="exact | estimated | unknown | incomplete")
    label: str = Field(description="Short label for the state or its single reason.")
    note: str | None = Field(description="Plain-language summary, including affected values.")
    link_path: str | None = Field(description="The main screen that fixes this figure, or null.")
    link_label: str | None = None
    reasons: list[QualityReasonDto] = Field(default_factory=list)

SCHEME_BASIS_SOURCE_DESC = (
    "Who decided scheme_basis: `user` (your own choice), `amfi` (the AMFI category, and for a mixed "
    "category the scheme name), `guess` (no AMFI category known yet, or the category and name do not "
    "settle the class: a provisional class that is NOT verified) or `kind` (not a fund: a share, bond "
    "or provident fund)."
)


class HealthResponse(BaseModel):
    status: str


class AuthStatusResponse(BaseModel):
    authenticated: bool
    scope: str | None = None
    data_mode: str = Field(
        default="real",
        description="Which data set the web app is showing: real or sample.",
    )
    has_passkeys: bool
    rp_id: str | None = Field(
        default=None,
        description="WebAuthn RP ID for this host; null when passkeys cannot be used here.",
    )
    passkey_count: int = 0
    webauthn_error: str | None = Field(default=None)
    owner_setup_required: bool = Field(
        default=False, description="True until the single owner username and password are created."
    )


class OwnerCredentialsRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=1, max_length=1024)


class RecoveryLoginRequest(BaseModel):
    recovery_key: str


class RegisterOptionsRequest(BaseModel):
    bootstrap_token: str | None = None
    label: str = "Primary Passkey"


class RegisterVerifyRequest(BaseModel):
    challenge_id: str
    credential: dict[str, Any]
    bootstrap_token: str | None = None
    label: str = "Primary Passkey"


class LoginVerifyRequest(BaseModel):
    challenge_id: str
    credential: dict[str, Any]


class PanDto(BaseModel):
    pan: str
    # Opaque id used in URLs and query strings instead of the PAN (never PAN-shaped).
    pan_id: str
    label: str
    is_primary: bool


class AccountDematChoiceDto(BaseModel):
    account_id: int
    label: str


class AccountFolioLinkDto(BaseModel):
    instrument_id: int
    instrument_name: str
    folio_choices: list[AccountDematChoiceDto] = Field(default_factory=list)
    settles_into_folio_account_id: int | None = None
    settles_into_folio_label: str | None = None
    stored_folio_account_id: int | None = None
    separate_units: bool = False
    blocked: bool = False
    blocked_reason: str | None = None


class AccountDto(BaseModel):
    id: int
    kind: str
    institution: str
    external_id: str
    owner_pan: str | None
    status: str
    settles_into_account_id: int | None = Field(
        default=None,
        description="For a broker account: the demat it settles into (chosen, proven by the files or only demat); null when not known.",
    )
    settles_into_label: str | None = None
    settles_into_source: str | None = Field(
        default=None,
        description="user | files | only | outside, or null when not known.",
    )
    demat_choices: list[AccountDematChoiceDto] = Field(default_factory=list)
    stored_link_account_id: int | None = Field(
        default=None,
        description="The person's stored choice of demat for this broker account, or null.",
    )
    stored_link_outside_demat: bool | None = Field(
        default=None,
        description="True when the person chose a demat that isn't in Chavanni.",
    )
    proven_link_account_id: int | None = Field(
        default=None,
        description="The demat proven by the files for this broker account, or null.",
    )
    proven_link_label: str | None = None
    folio_links: list[AccountFolioLinkDto] = Field(
        default_factory=list,
        description="For a broker account: per mutual fund, the linked fund folio choice (issue #138).",
    )


class AccountLinkUpdateRequest(BaseModel):
    holds_in_account_id: SqliteId | Literal["outside"] | None = Field(
        default=None,
        description="Demat or fund folio account id, 'outside' for a demat that isn't in Chavanni, or null to remove the stored choice.",
    )
    outside_demat: bool = Field(
        default=False,
        description="True to choose 'A demat that isn't in Chavanni' (same as holds_in_account_id='outside').",
    )
    target_kind: Literal["demat", "folio", "separate"] | None = Field(
        default=None,
        description="Demat link, per-fund folio link, or the 'these are separate units' answer; inferred from the target account otherwise.",
    )
    instrument_id: SqliteId | None = Field(
        default=None,
        description="For a fund folio link: the mutual fund instrument id.",
    )


class AccountLinkResponse(BaseModel):
    account_id: int
    target_kind: str | None = None
    instrument_id: int | None = None
    holds_in_account_id: int | None
    outside_demat: bool | None = None
    message: str


class MetaResponse(BaseModel):
    pans: list[PanDto]
    accounts: list[AccountDto]
    available_fys: list[str]
    current_fy: str
    as_of: str
    data_mode: str = Field(
        default="real",
        description="Which data set this response comes from: real or sample.",
    )
    corporate_action_allotment_lead_days: int = Field(
        description="How many days after today a bonus's allotment date may be (from the backend)."
    )
    ledger_version: str = Field(
        description=(
            "Content version of the active ledger; changes when a ledger input changes, so an "
            "open tab can baseline and revalidate its in-memory cache."
        )
    )


class DataModeResponse(BaseModel):
    data_mode: str = Field(description="real or sample")
    sample_database_path: str | None = Field(
        default=None, description="Where the disposable sample database lives, when active."
    )
    ledger_version: str = Field(
        description=(
            "Content version of the active ledger; changes when a ledger input changes, so an "
            "open tab can revalidate its in-memory cache."
        )
    )


class TaxRuleDto(BaseModel):
    """One dated rule entry from core/tax/rules.py (issue #23)."""

    id: str
    section_1961: str | None
    section_2025: str | None
    section_label: str | None
    from_date: str | None
    to_date: str | None
    rate: str | None
    evidence: str = Field(description="verified | supported | unverified")
    evidence_label: str
    anchor: str
    sentence: str
    assumptions: list[str] = Field(default_factory=list)
    unsupported: bool = False


class TaxLabelsResponse(BaseModel):
    """Rate and exemption labels for the selected FY, taken from the dated rule table."""

    fy: str
    rule_version: str
    status: str = Field(description="Evidence status of the FY labels: verified | not_verified.")
    rule_ref: str
    rules_disclaimer: str = ""
    stcg_111a_label: str
    stcg_111a_rate_label: str
    stcg_111a_note: str
    ltcg_112a_label: str
    ltcg_112a_rate_label: str
    ltcg_112a_exemption_label: str
    ltcg_112a_note: str
    ltcg_112_label: str
    ltcg_112_rate_label: str
    ltcg_112_note: str
    debt_50aa_label: str
    debt_50aa_note: str


class FreshnessChipDto(BaseModel):
    source_kind: str
    label: str
    # Statements: date of the latest import. Feeds: date of the data last fetched (IST trading/NAV day).
    last_date: str | None
    age_days: int | None
    stale: bool
    # Feeds only: when the feed last ran successfully (UTC timestamp), whatever data it found.
    last_checked_at: str | None = None


class RiskNoteDto(BaseModel):
    note_key: str
    severity: str
    title: str
    body: str
    link_path: str
    link_label: str


class AllocationRowDto(BaseModel):
    label: str
    cost_basis: str | None = Field(
        description=(
            "Cost of the row's priced holdings whose cost is known (they add up to total_invested). "
            "None when no priced holding in the row has a known cost."
        )
    )
    market_value: str | None = Field(
        description=(
            "Market value of the row's priced holdings. None when no holding in the row has a price."
        )
    )
    pct: str | None = Field(
        description=(
            "Share of priced portfolio value. None when no holding in the row has a price."
        )
    )
    day_change: str | None = Field(
        description=(
            "Sum of day changes of the row's priced holdings that have a day change; None when "
            "none do (including a row with no priced holdings)."
        )
    )
    unrealized_gain: str | None = Field(
        description="Over priced holdings whose cost is known (includes bonus-stripping adjustment)."
    )
    unrealized_gain_pct: str | None
    bonus_stripping_adjustment: str = Field(default="0.00")
    cost_unknown_count: int = Field(
        default=0,
        description=(
            "Priced holdings in this row left out of cost and gain because their cost is unknown "
            "(holdings with no price count in unpriced_count instead)."
        ),
    )
    cost_unknown_value: str | None = Field(
        default=None,
        description=(
            "Market value of the priced holdings counted in cost_unknown_count; None when that count is 0."
        ),
    )
    unpriced_count: int = Field(
        default=0,
        description=(
            "Holdings in this row with no price, whatever their cost; they are not also counted in "
            "cost_unknown_count and are left out of invested, gain and day change."
        ),
    )
    quality: QualityDto


class TwrPointDto(BaseModel):
    as_of: str
    portfolio_value: str
    invested: str
    twr_pct: str | None = Field(
        description="None when no return can be linked in the period (nothing counted was held)."
    )
    benchmark_pct: str | None


class RecentEventDto(BaseModel):
    id: int
    trade_date: str
    event_type: str
    instrument_id: int
    instrument_name: str
    instrument_kind: str | None = Field(
        default=None, description="Instrument kind, so edit forms know when to show EPF amounts."
    )
    account_label: str
    owner_pan: str | None
    quantity: str
    price: str
    amount: str
    fees: str
    employee_amount: str | None = Field(
        default=None, description="Employee share of an EPF contribution, when recorded."
    )
    employer_amount: str | None = Field(
        default=None, description="Employer share of an EPF contribution, when recorded."
    )
    taxable_corpus: str | None = Field(
        default=None,
        description="Part of an EPF OPENING_LOT balance in the taxable account, if entered.",
    )
    voluntary_amount: str | None = Field(
        default=None, description="Voluntary share of an NPS contribution, when recorded."
    )
    nps_charge: bool = Field(
        default=False, description="True for an NPS charge that cancels units."
    )
    nps_scheme_change: bool = Field(
        default=False, description="True for either leg of an NPS scheme change."
    )
    nps_change_id: str | None = Field(
        default=None, description="Shared id of all rows that make up one NPS scheme change."
    )
    source_kind: str
    cost_known: bool = True
    acquired_known: bool = True
    acquired_on: str | None = Field(
        default=None,
        description="Purchase date entered for an opening balance, transfer in, merger allotment or segregation, if it differs from trade_date.",
    )
    quality_reasons: list[str] = Field(default_factory=list, description=QUALITY_REASONS_DESC)
    quality_note: str | None = None
    quality: QualityDto
    statement_units: str | None = Field(
        default=None,
        description="For a statement opening balance: the units the statement says, when adjusted.",
    )
    statement_explained: str | None = Field(
        default=None,
        description="Units of the statement balance already in the records at its date.",
    )
    statement_note: str | None = Field(
        default=None,
        description="For a partly/fully explained statement balance: 'Statement says Q units, N already in your records.'",
    )


class OverviewHoldingDto(BaseModel):
    instrument_id: int
    name: str
    kind: str
    market_value: str
    cost_basis: str | None
    weight_pct: str
    unrealized_gain: str | None = None
    unrealized_gain_pct: str | None = None
    day_change: str | None = None
    day_change_pct: str | None = None
    pending_bonus_note: str | None = Field(
        default=None, description="For example 'Includes 100 bonus shares due on 15 Dec 2026.'"
    )


class MonthlyCashflowDto(BaseModel):
    month_key: str
    label: str
    inflow: str
    outflow: str
    net: str
    unclear: bool = Field(
        default=False,
        description="True when unmatched transfers between family members in this month are left out.",
    )
    note: str | None = Field(
        default=None,
        description="Plain note shown with an unclear month's cashflows.",
    )


class ReturnsLeftOutDto(BaseModel):
    """One reason XIRR (and, when `twr` is true, TWR) leaves instruments out, with how many (issue #84)."""

    code: str = Field(description="A reason code: cost_unknown, purchase_date_unknown, sale_price_unknown, "
        "disposal_value_unknown, price_missing or unmatched_disposal.")
    label: str = Field(description="The reason in words, for example 'a sale has no known price'.")
    count: int = Field(description="Instruments left out for this reason; one instrument can have several.")
    twr: bool = Field(description="Whether TWR leaves those instruments out too.")


class OverviewResponse(BaseModel):
    as_of: str
    scope_label: str
    net_worth: str | None
    total_invested: str | None = Field(
        description=(
            "Cost of priced holdings whose cost is known. Holdings with no price are counted in "
            "unpriced_count and priced holdings with an unknown cost in cost_unknown_count; both "
            "are left out. None when no priced holding has a known cost."
        )
    )
    total_gain: str | None = Field(
        description=(
            "Market value minus cost over exactly the priced holdings whose cost is known. None "
            "when no holding qualifies."
        )
    )
    total_gain_pct: str | None
    bonus_stripping_adjustment: str = Field(
        default="0.00",
        description="Bonus-stripping loss added to tax cost across holdings; invested stays what was paid.",
    )
    day_change: str | None = Field(
        description=(
            "Sum of day changes of holdings with both a latest and previous price; for funds the "
            "earlier NAV must be on a different date at most 5 calendar days before the latest."
        )
    )
    day_change_pct: str | None = Field(
        description=(
            "Day change divided by the previous value (units × previous price) of exactly the "
            "holdings that have a day change."
        )
    )
    day_change_holdings_count: int = Field(
        default=0,
        description=(
            "Holdings with both a latest and previous price used in day_change. For funds the "
            "earlier NAV must be on a different date at most 5 calendar days before the latest; "
            "otherwise the holding has no day change and is left out of the base and this count. "
            "Day change's percentage divides by the previous value of these holdings only."
        ),
    )
    day_change_dates: list[str] = Field(
        default_factory=list,
        description=(
            "Distinct latest price dates (ISO, ascending) of the holdings in day_change, so a "
            "mixed-date day change is visible."
        ),
    )
    twr_pct: str | None
    twr_annualised: bool
    benchmark_twr_pct: str | None
    xirr_pct: str | None
    xirr_annualised: bool
    xirr_multi_root_warning: bool
    lead_sentence: str
    freshness_chips: list[FreshnessChipDto]
    allocation_rows: list[AllocationRowDto]
    twr_series: list[TwrPointDto]
    recent_events: list[RecentEventDto]
    risk_notes: list[RiskNoteDto]
    holdings_count: int = 0
    asset_mix: list[BreakdownSliceDto] = Field(default_factory=list)
    market_cap_mix: list[BreakdownSliceDto] = Field(default_factory=list)
    sector_mix: list[BreakdownSliceDto] = Field(default_factory=list)
    top_holdings: list[OverviewHoldingDto] = Field(default_factory=list)
    top_gainers: list[OverviewHoldingDto] = Field(default_factory=list)
    top_losers: list[OverviewHoldingDto] = Field(default_factory=list)
    monthly_cashflows: list[MonthlyCashflowDto] = Field(default_factory=list)
    cost_unknown_count: int = Field(
        default=0,
        description=(
            "Priced holdings with an unknown cost (holdings with no price count in unpriced_count "
            "instead, whatever their cost). Invested, gain and XIRR leave them out; net worth "
            "includes their market value."
        ),
    )
    cost_unknown_value: str | None = Field(
        default=None,
        description=(
            "Market value of the priced holdings counted in cost_unknown_count; None when that count is 0."
        ),
    )
    unpriced_count: int = Field(
        default=0,
        description=(
            "Holdings with no current price, whatever their cost (they are not also counted in "
            "cost_unknown_count). Invested and gain leave them out; net worth has no value for them."
        ),
    )
    xirr_excluded_count: int = Field(
        default=0,
        description=(
            "Instruments XIRR leaves out in this scope: those with an unknown cost or purchase date, "
            "a sale with no known price, a transfer out with no value, a holding with no price, or a sale "
            "with no matching earlier purchase. The reasons are in `returns_left_out`."
        ),
    )
    twr_excluded_count: int = Field(
        default=0,
        description="Instruments TWR leaves out: those with a sale or transfer out that has no known price or value, a holding with no price, or a sale with no matching earlier purchase.",
    )
    returns_left_out: list[ReturnsLeftOutDto] = Field(
        default_factory=list, description="Why instruments are left out of XIRR and TWR, with counts."
    )
    net_worth_quality: QualityDto
    day_change_quality: QualityDto
    invested_quality: QualityDto
    gain_quality: QualityDto
    xirr_quality: QualityDto
    twr_quality: QualityDto
    price_dates: list[str] = Field(default_factory=list, description="Distinct latest price dates of holdings in scope.")
    statement_dates: dict[str, str] = Field(
        default_factory=dict,
        description="Latest statement date (coverage end or snapshot date) per source kind, in scope.",
    )
    import_dates: dict[str, str] = Field(
        default_factory=dict,
        description="Latest import date per source kind, in scope (not the statement date).",
    )
    look_through_dates: list[dict[str, Any]] = Field(default_factory=list, description="Fund portfolio disclosure months read for holdings in scope.")
    pending_bonus_note: str | None = Field(
        default=None,
        description="Holdings with bonus shares due, for example 'Includes 100 bonus shares due on 15 Dec 2026.'",
    )


class UnmatchedSaleDto(BaseModel):
    """A sale or disposal with no matching purchase on or before its date (issue #15)."""

    event_id: int
    instrument_id: int
    instrument_name: str
    isin: str | None = None
    kind: str | None = None
    account_id: int
    account_label: str
    sell_date: str
    units: str
    event_type: str
    cause: str = Field(
        default="No earlier purchase on record — an earlier statement may be missing."
    )
    still_held: bool = Field(
        default=True, description="Whether the instrument still has an open position in scope."
    )


class SgbDetailsDto(BaseModel):
    """Issue details of a Sovereign Gold Bond, taken from the built-in table by ISIN or, for an
    unknown ISIN, from what the user entered. The nominal issue price is never a purchase cost."""

    isin: str | None
    nse_symbol: str | None = None
    series_name: str | None = None
    issue_date: str | None = None
    maturity_date: str | None = None
    face_value: str | None = Field(
        default=None, description="Nominal issue price per gram (face value), before online discount."
    )
    coupon_pct: str | None = None
    source_issue: str | None = None
    source_isin: str | None = None
    from_builtin_table: bool = Field(
        description="True when the details come from the shipped RBI/NSE/BSE tranche table."
    )
    can_edit: bool = Field(
        description="True only when the built-in table has no row for this ISIN and the user may enter details."
    )
    has_user_details: bool = Field(
        default=False,
        description="True only when the user has saved at least one detail for this SGB.",
    )


class NpsDetailsDto(BaseModel):
    """One NPS scheme: scheme code, pension fund manager, asset class and tier."""

    scheme_code: str
    pension_fund_manager: str
    asset_class: str | None = None
    tier: str
    locked: bool = Field(description="Tier I is locked; nothing suggests taking money out.")
    tax_note: str = Field(
        default="NPS tax isn't supported yet",
        description="NPS withdrawals, exit/annuity tax and Tier II sales are not computed yet.",
    )


class HoldingDto(BaseModel):
    instrument_id: int
    isin: str | None
    amfi_code: str | None
    ticker: str | None
    name: str
    kind: str
    bucket: str
    amc: str | None
    category: str | None
    sub_category: str | None
    plan_type: str | None
    sector: str | None
    market_cap: str | None
    ter: str | None
    units: str
    avg_cost: str | None
    cost_basis: str | None = Field(description="None when any open lot's cost is unknown.")
    latest_price: str | None
    price_date: str | None
    price_source: str | None
    market_value: str | None = Field(
        description="Market value when a price is available; None for a holding with no price."
    )
    day_change: str | None = Field(
        description=(
            "Day change from the feed previous close, or for funds from the previous stored NAV "
            "on a different date at most 5 calendar days earlier; None when unavailable."
        )
    )
    day_change_pct: str | None
    unrealized_gain: str | None
    unrealized_gain_pct: str | None
    xirr_pct: str | None
    xirr_annualised: bool
    xirr_left_out_reasons: list[str] = Field(
        default_factory=list, description="Why `xirr_pct` is missing: reason codes of `returns_left_out`."
    )
    xirr_note: str | None = Field(
        default=None, description="The reason XIRR is left out, in words; None when it is not."
    )
    owner_pans: list[str]
    scheme_basis: str
    scheme_basis_source: str = Field(
        default="amfi",
        description=SCHEME_BASIS_SOURCE_DESC,
    )
    cost_known: bool = True
    acquired_known: bool = True
    cost_unknown_units: str = "0.0000"
    quality_reasons: list[str] = Field(default_factory=list, description=QUALITY_REASONS_DESC)
    quality_note: str | None = None
    quality: QualityDto
    unmatched_sales: list[UnmatchedSaleDto] = Field(
        default_factory=list,
        description="Sales/disposals of this instrument not covered by an earlier purchase on record.",
    )
    pending_bonus_units: str = Field(
        default="0",
        description="Bonus shares entitled at the ex-date but not yet credited; valued, not in units/lots/tax.",
    )
    pending_bonus_due_on: str | None = Field(default=None, description="Allotment date of pending bonus shares.")
    pending_bonus_note: str | None = Field(
        default=None,
        description="For example 'Includes 100 bonus shares due on 15 Dec 2026.'",
    )
    sgb_details: SgbDetailsDto | None = Field(
        default=None,
        description="For an SGB: issue date, maturity, nominal issue price and coupon from the built-in table by ISIN.",
    )
    nps_details: NpsDetailsDto | None = Field(
        default=None,
        description="For an NPS scheme: scheme code, pension fund manager, asset class and tier; Tier I is locked.",
    )
    bonus_stripping_adjustment: str = Field(
        default="0.00",
        description="Bonus-stripping loss added to open lots' tax cost; paid cost stays in cost_basis.",
    )
    tax_cost_basis: str | None = Field(
        default=None,
        description="Paid cost plus the bonus-stripping adjustment (None when any cost is unknown).",
    )
    paid_avg_cost: str | None = Field(
        default=None, description="Average of what was paid per unit, without the tax adjustment."
    )
    paid_unrealized_gain: str | None = Field(
        default=None, description="Market value minus paid cost (no tax adjustment)."
    )
    paid_unrealized_gain_pct: str | None = Field(default=None)
    bonus_stripping_note: str | None = Field(
        default=None, description="'Not verified' note when open lots carry a bonus-stripping adjustment."
    )


class HoldingsSummaryResponse(BaseModel):
    """Aggregate data-quality state for the Holdings page ribbon (same model as Overview)."""

    invested_quality: QualityDto
    market_value_quality: QualityDto
    gain_quality: QualityDto


class LotDto(BaseModel):
    lot_id: int
    account_id: int
    account_label: str
    owner_pan: str | None
    instrument_id: int
    instrument_name: str
    isin: str | None
    kind: str
    acq_date: str | None = Field(description="Purchase date; None when it is unknown.")
    event_type: str
    original_units: str
    remaining_units: str
    unit_cost: str | None = Field(description="None when the cost is unknown.")
    remaining_cost: str | None = Field(description="None when the cost is unknown.")
    remaining_fees: str | None
    holding_days: int | None = Field(
        description="Days since holding_from; None when the term is unknown."
    )
    holding_from: str | None = Field(
        default=None,
        description="Date holding_days counts from: acq_date, or the split date for a split lot at a gain. "
        "None when the term is unknown.",
    )
    term_status: str | None = Field(
        description="LTCG / STCG / EXEMPT. None when the purchase date is unknown, and for a lot that "
        "went through a split when it has no price or its cost is unknown: its term depends on whether it "
        "is at a gain."
    )
    rule_note: str | None = Field(
        default=None,
        description="Set when the term rests on a reading marked not verified (a split lot, an SGB), or "
        "says why a split lot's term is unknown.",
    )
    market_value: str | None
    unrealized_gain: str | None
    recorded_on: str | None = Field(
        default=None, description="Date the ledger first recorded the units (statement or transfer date)."
    )
    event_id: int | None = Field(
        default=None, description="Ledger event that opened the lot (None for a bonus lot from a corporate action)."
    )
    cost_unknown_from_charge: bool = Field(
        default=False,
        description="True when a charge carried unknown cost onto this lot; its own event has cost and date.",
    )
    cost_known: bool = True
    acquired_known: bool = True
    quality_reasons: list[str] = Field(default_factory=list, description=QUALITY_REASONS_DESC)
    quality_note: str | None = None
    bonus_stripping_adjustment: str = Field(
        default="0.00", description="Bonus-stripping loss added to this lot's cost (#62)."
    )
    bonus_stripping_note: str | None = Field(default=None)
    paid_remaining_cost: str | None = Field(
        default=None, description="What was paid for the remaining units, without the adjustment."
    )
    paid_unit_cost: str | None = Field(default=None)
    paid_unrealized_gain: str | None = Field(default=None)
    quality: QualityDto


class PricePointDto(BaseModel):
    as_of: str
    price: str
    source: str
    sgb_price_estimated: bool = Field(
        default=False,
        description="True when an exchange SGB price could not be cleaned because details/coupon are missing.",
    )


class CorporateActionEffectDto(BaseModel):
    """What a bonus did to one account, with the fraction of a share that was left out."""

    account_label: str
    units_held: str
    exact_units: str
    credited_units: str
    dropped_units: str
    credited_on: str
    credited_on_is_allotment_date: bool
    note: str | None = Field(
        default=None,
        description="Says that a fraction of a share was left out and that its cash is not counted.",
    )


class PendingBonusDto(BaseModel):
    """Bonus shares an account is entitled to but that are not credited on the date shown."""

    account_label: str
    action_id: int
    units: str
    due_on: str
    note: str = Field(
        description="For example '100 bonus shares are due on 10 Jan 2026.' The price has already "
        "fallen for them, so the holding can look worse than it is; the valuation is not changed."
    )
    bonus_stripping_adjustment: str = Field(default="0.00")
    bonus_stripping_note: str | None = None


class CorporateActionDto(BaseModel):
    id: int
    instrument_id: int
    action_kind: str
    description: str = Field(description="The action in words, as the form words it.")
    ex_date: str
    record_date: str | None = Field(
        default=None, description="Record date; the bonus-stripping limits count from it."
    )
    record_date_note: str | None = Field(
        default=None,
        description="Says whether the record date or the ex-date (fallback) is used for bonus stripping.",
    )
    allotment_date: str | None
    ratio_num: str
    ratio_den: str
    retained_cost_pct: str | None
    new_instrument_id: int | None = Field(
        default=None, description="Merger/demerger/ISIN change: the new company's instrument id."
    )
    new_isin: str | None = Field(
        default=None, description="New company or successor ISIN, for pre-filling an edit."
    )
    new_name: str | None = Field(
        default=None, description="New company or successor name, for pre-filling an edit."
    )
    new_cost_pct: str | None = Field(
        default=None, description="Demerger: share of cost given to the new company."
    )
    source: str
    source_label: str = Field(description="Where the action came from, in words.")
    created_at: str
    status: str = Field(description="live, edited (replaced by a newer version) or deleted.")
    retired_at: str | None
    replaces_id: int | None = Field(description="The earlier version this one replaced, if any.")
    date_used: str | None = Field(
        description="For a bonus: allotment_date or ex_date, the date its shares are counted from."
    )
    date_used_note: str | None
    effects: list[CorporateActionEffectDto] = Field(
        description="Per account, in the scope asked for. Empty for a retired version."
    )


class BonusCreditPrefillDto(BaseModel):
    """Suggested values for the existing bonus form from a statement bonus credit (issue #125)."""

    credit_date: str
    ex_date: str = Field(description="Credit date, to be checked or changed by the user.")
    record_date: str | None = Field(default=None, description="Left empty for the user.")
    allotment_date: str = Field(description="Statement credit date.")
    ratio_num: str = Field(description="New units received, or empty when the ratio is not clean.")
    ratio_den: str = Field(description="Units held, or empty when the ratio is not clean.")
    units: str = Field(description="Units the statement credited on this date.")
    account_labels: list[str] = Field(default_factory=list)


class HoldingDetailResponse(BaseModel):
    holding: HoldingDto
    lots: list[LotDto]
    events: list[RecentEventDto]
    price_history: list[PricePointDto]
    corporate_actions: list[CorporateActionDto]
    pending_bonus: list[PendingBonusDto]
    bonus_credit_prefills: list[BonusCreditPrefillDto] = Field(
        default_factory=list,
        description="Statement bonus credits with no saved bonus action, with suggested form values.",
    )
    bonus_credit_notes: list[str] = Field(
        default_factory=list,
        description="Shared notes where a saved bonus and its statement credits differ by 1 unit or more.",
    )
    fmv_2018_01_31: str | None
    fmv_2018_source: str | None = Field(
        default=None,
        description="user (entered by you), nse_bse_low, nse_high, bse_high, or a stored feed/demo source.",
    )
    fmv_2018_source_label: str | None = Field(
        default=None,
        description="Plain words for where the 31-Jan-2018 value came from; user entries say Entered by you.",
    )
    fmv_2018_entered_by_user: bool = False
    fmv_2018_applicable: bool = Field(
        default=False,
        description=(
            "True when this instrument has or had a pre-1-Feb-2018 lot under section 112A, "
            "including a fully sold-out holding, so the 31-Jan-2018 value form is shown."
        ),
    )
    fmv_2018_split: str | None = Field(
        default=None,
        description=(
            "First recorded split or consolidation after 31 Jan 2018 ('split on 19 Sep 2019'). "
            "The 31-Jan-2018 value is then used only for sales before it."
        ),
    )


class Fmv2018Request(BaseModel):
    fmv: str = Field(description="The 31-Jan-2018 fair-market value per share or unit, in rupees.")


class Fmv2018Response(BaseModel):
    instrument_id: int
    fmv: str | None = Field(
        description="Per share/unit 31-Jan-2018 value, or null when none is known; entered precision is kept."
    )
    source: str | None
    source_label: str | None = Field(description="Plain words; user entries say Entered by you.")
    entered_by_user: bool


class ReconcileAccountPartDto(BaseModel):
    account_label: str
    computed_units: str
    reported_units: str | None = Field(description="None when this account has no statement of its own.")
    as_of: str | None = Field(
        default=None, description="This account's own statement date, when it has a statement."
    )


class PossibleDoubleCountDto(BaseModel):
    """Broker trades and depository rows for the same shares, both counted (issue #14). Report only."""

    instrument_id: int
    instrument_name: str
    isin: str | None
    units: str
    depository_event_ids: list[int]
    depository_import_ids: list[int] = Field(
        description="Import batches of the depository rows. Undo the batch, then import the file again: "
        "it will settle the broker trades instead of adding units."
    )
    broker_event_ids: list[int]
    depository_accounts: list[str]
    broker_accounts: list[str]


class ReconcileRowDto(BaseModel):
    account_id: int
    account_label: str
    owner_pan: str | None
    instrument_id: int
    instrument_name: str
    isin: str | None
    as_of: str
    source_kind: str
    reported_units: str
    computed_units: str
    diff_units: str
    reported_value: str | None
    status: str = Field(
        description="match, mismatch, or can't compare when the files leave more than one answer "
        "open; note says why."
    )
    scope: str = Field(
        default="account",
        description="'pan': the statement balances of all of a PAN's demat accounts are compared with all "
        "units the ledger holds in them; 'account': one folio on its own.",
    )
    breakdown: list[ReconcileAccountPartDto] = Field(default_factory=list)
    note: str = Field(default="", description="Why a row can't be compared, or how mixed dates were compared.")
    quality: QualityDto


class DataHealthItemDto(BaseModel):
    """One item in the Data Health to-do list: one per reason and instrument (or account)."""

    key: str
    category: str = Field(description="holding | tax | income | reconcile | source | feed | backup.")
    code: str = Field(description="Reason code (from core/ledger/quality.py) or source/feed/backup code.")
    label: str
    state: str = Field(description="exact | estimated | incomplete | unknown.")
    subject: str = Field(description="Instrument, account/source, feed or backup name.")
    subject_kind: str = Field(description="instrument | account | feed | backup.")
    instrument_id: int | None = None
    account_id: int | None = None
    account_label: str | None = None
    count: int = 1
    value: str | None = Field(description="Affected rupee value (2 decimals), or null when not known.")
    value_unknown: bool = Field(description="True when value is null; shown as 'value not known'.")
    explanation: str = Field(description="Plain words on what the problem means and what helps.")
    detail: str | None = None
    link_path: str | None = Field(
        description="Screen path that fixes this item, keeping the person filter; null when the app has no fix."
    )
    link_label: str | None = None


class DataHealthCheckedDto(BaseModel):
    """What the page checked, so an all-clear state can say what was checked."""

    holdings: int
    reconcile_rows: int
    sources: int
    feeds: int
    backup: bool


class DataHealthSummaryDto(BaseModel):
    holdings_count: int
    priced_holdings_count: int
    complete_holdings_count: int
    unpriced_count: int = Field(description="Holdings with no price; not counted in the percentage.")
    priced_value: str | None = Field(description="Market value of all priced holdings, or null when none have a price.")
    complete_value: str | None = Field(description="Market value of priced holdings without any quality reason.")
    complete_pct: str | None = Field(
        description=(
            "Percentage of priced value whose holdings have no reason (1 decimal); null when no "
            "holding has a price."
        )
    )
    attention_count: int = Field(description="Number of items in the to-do list.")
    all_clear: bool
    checked: DataHealthCheckedDto


class DataHealthPeriodDto(BaseModel):
    start: str | None
    end: str | None


class DataHealthGapDto(BaseModel):
    start: str
    end: str
    days: int


class DataHealthSourceDto(BaseModel):
    source_kind: str
    source_label: str
    account_id: int
    account_label: str
    last_import_date: str | None
    days_since_import: int | None
    limit_days: int | None = Field(description="Live Settings limit for this statement kind, or null when none applies.")
    due: bool
    coverage_periods: list[DataHealthPeriodDto] = Field(default_factory=list)
    gaps: list[DataHealthGapDto] = Field(default_factory=list)


class DataHealthFeedDto(BaseModel):
    job_name: str
    label: str
    data_date: str | None = Field(description="Date of the data fetched (trading/NAV date), not the run time.")
    age_days: int | None
    limit_days: int
    stale: bool
    last_run_at: str | None = Field(description="Latest run (including a failed one), UTC ISO timestamp.")
    last_run_status: str | None
    last_error: str | None
    last_success_at: str | None = Field(description="Latest successful check, UTC ISO timestamp.")


class DataHealthDamagedBackupDto(BaseModel):
    """A backup file newer than the last good one that restore's check refused."""

    name: str
    kind: str
    date: str
    size_bytes: int
    modified_at: str


class SecondBackupFolderDto(BaseModel):
    """The optional second backup folder (mounted drive) and its newest good copy."""

    configured_path: str | None = None
    available: bool = False
    status: str = Field(
        description="not_configured | ok | old | missing | failed | unavailable."
    )
    last_good_date: str | None = None
    file: str | None = None
    kind: str | None = None
    size_bytes: int | None = None
    modified_at: str | None = None
    age_days: int | None = None
    stale: bool = False
    limit_days: int = 7
    error: str | None = None
    last_attempt_at: str | None = None
    last_attempt_status: str | None = None
    same_device: bool | None = None


class DataHealthBackupDto(BaseModel):
    last_good_date: str | None
    file: str | None
    kind: str | None
    size_bytes: int | None
    modified_at: str | None
    limit_days: int | None = Field(description="Backup age limit in days (7 days).")
    age_days: int | None
    stale: bool
    status: str = Field(description="ok | missing | old.")
    damaged_files: list[DataHealthDamagedBackupDto] = Field(
        default_factory=list,
        description="Newer backup files that failed the same check restore uses.",
    )
    last_run_at: str | None = Field(default=None, description="Latest backup job run time, UTC ISO.")
    last_run_status: str | None = None
    last_error: str | None = None
    second: SecondBackupFolderDto | None = None


class DataHealthResponse(BaseModel):
    as_of: str
    scope: str = Field(description="Masked PAN or Family/Selected PANs; never a raw PAN.")
    pan_id: str | None = Field(description="Opaque PAN id of the person filter, or null for the household.")
    bucket: str
    empty: bool = Field(description="True when there is no portfolio data to check yet.")
    summary: DataHealthSummaryDto
    items: list[DataHealthItemDto] = Field(default_factory=list)
    sources: list[DataHealthSourceDto] = Field(default_factory=list)
    feeds: list[DataHealthFeedDto] = Field(default_factory=list)
    backup: DataHealthBackupDto


class RealizedGainRowDto(BaseModel):
    sell_event_id: int
    lot_id: int
    account_label: str
    instrument_id: int
    instrument_name: str
    isin: str | None
    kind: str
    scheme_basis: str
    scheme_basis_source: str = Field(
        default="amfi",
        description=SCHEME_BASIS_SOURCE_DESC,
    )
    acq_date: str
    sell_date: str
    holding_days: int
    holding_from: str = Field(
        description="Date holding_days counts from: acq_date, or the split date for a gain on split shares."
    )
    units: str
    actual_cost: str
    fmv_2018_total: str | None
    grandfathered: bool
    cost_of_acquisition: str
    sale_consideration: str
    transfer_expenses: str
    stt: str
    gain: str
    term: str
    section: str
    tax_rate_pct: str | None
    rule_version: str
    rule_ids: list[str] = Field(
        default_factory=list, description="Rule ids in the one rule table (core/tax/rules.py)."
    )
    section_label: str | None = Field(
        default=None,
        description="Section shown for the FY: from tax year 2026-27 the 2025 Act number with the 1961 Act's in brackets.",
    )
    rules: list[TaxRuleDto] = Field(
        default_factory=list, description="The rule entries behind this row, with evidence and plain-language text."
    )
    cost_source: str = Field(
        default="actual",
        description=(
            "Where the cost came from: actual | 31-Jan-2018 value | user-entered | unknown | nil | "
            "Loss moved to the bonus units under the bonus-stripping rule"
        ),
    )
    assumptions: list[str] = Field(
        default_factory=list, description="The assumptions behind this row's figures, in plain language."
    )
    rule_evidence: str | None = Field(
        default=None, description="Worst evidence level among this row's rules: verified | supported | unverified."
    )
    unsupported: bool = Field(
        default=False, description="True when the app does not compute a rule this row needs (for example pre-23-Jul-2024 indexation)."
    )
    upper_limit: bool = Field(
        default=False, description="True when the unindexed figure is shown as an upper limit."
    )
    unsupported_note: str | None = Field(default=None, description="Plain-language explanation of the unsupported rule.")
    loss_not_set_off: bool = Field(
        default=False,
        description="True when a loss is not set off or carried forward (unverified SGB redemption exemption).",
    )
    rule_note: str | None = Field(
        default=None,
        description=(
            "Set when the tax shown rests on a reading marked not verified: a taxable gold bond "
            "(SGB) row (listed or not-listed reading), shares that went through a split, a fund "
            "whose class is guessed (scheme_basis_source `guess`), a dual-listed 31-Jan-2018 "
            "value that changed the cost, and/or bonus stripping. Also says 'entered by you' "
            "when the 31-Jan-2018 value is a user entry."
        ),
    )
    fmv_2018_source: str | None = Field(
        default=None,
        description="Source of the 31-Jan-2018 value used for this row (user means entered by you).",
    )
    bonus_stripping_loss_ignored: str = Field(
        default="0.00", description="Loss on this sale ignored under bonus stripping (#62)."
    )
    bonus_stripping_cost_adjustment: str = Field(
        default="0.00", description="Bonus-stripping adjustment included in this row's cost."
    )
    bonus_stripping_unallocated_loss: str = Field(
        default="0.00",
        description="Ignored bonus-stripping loss not added to any lot yet (moved bonus units, check cost by hand).",
    )
    bonus_stripping_note: str | None = Field(
        default=None, description="Not verified line for bonus-stripping treatment (#62)."
    )
    quality: QualityDto


class IncompleteGainRowDto(BaseModel):
    """A sale left out of every total because its cost, date, price or earlier purchase is unknown."""

    sell_event_id: int
    lot_id: int | None = Field(
        default=None, description="None for a sale with no matching purchase on record."
    )
    event_id: int | None = Field(description="Event to edit to enter the cost and purchase date.")
    account_label: str
    instrument_id: int
    instrument_name: str
    isin: str | None
    kind: str
    scheme_basis: str
    scheme_basis_source: str = Field(
        default="amfi",
        description=SCHEME_BASIS_SOURCE_DESC,
    )
    acq_date: str | None
    sell_date: str
    holding_days: int | None
    units: str
    actual_cost: str | None
    sale_consideration: str | None = Field(
        description="None when a depository statement shows a market sale but no price."
    )
    gain: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Gain when both cost and sale amount are known (a custom asset sale left out for tax).",
    )
    transfer_expenses: str
    stt: str
    term: str | None
    section: str | None
    tax_rate_pct: str | None = Field(
        default=None,
        description="Rate for the known term and section, when the purchase date is known; null when unknown.",
    )
    status: str = Field(
        description=(
            "needs_sale_price | needs_cost | needs_purchase_date | "
            "needs_cost_and_purchase_date | needs_earlier_purchase | needs_sgb_details | "
            "needs_sgb_details_and_cost | nps_tax_unsupported | work_this_out_by_hand"
        )
    )
    quality_reasons: list[str] = Field(default_factory=list, description=QUALITY_REASONS_DESC)
    quality_note: str | None = None
    rule_ids: list[str] = Field(default_factory=list)
    section_label: str | None = None
    rules: list[TaxRuleDto] = Field(default_factory=list)
    cost_source: str = "unknown"
    assumptions: list[str] = Field(default_factory=list)
    rule_evidence: str | None = None
    unsupported: bool = False
    upper_limit: bool = False
    unsupported_note: str | None = None
    lot_event: RecentEventDto | None = Field(
        default=None,
        description="The event that opened the lot, to enter its cost and purchase date with PATCH /api/events/{id}.",
    )
    quality: QualityDto


class GainSectionTotalDto(BaseModel):
    section: str
    section_label: str
    tax_rate_pct: str | None = Field(default=None, description="None for slab-rate gains.")
    rate_label: str
    sale_consideration: str | None
    cost_of_acquisition: str | None
    transfer_expenses: str | None
    gain: str | None
    rows_count: int


class SpeculativeGainRowDto(BaseModel):
    """One same-day speculative/intraday match (issue #16, not verified)."""

    buy_event_id: int
    sell_event_id: int
    account_label: str
    instrument_id: int
    instrument_name: str
    isin: str | None
    kind: str
    scheme_basis: str
    scheme_basis_source: str = Field(
        default="amfi",
        description=SCHEME_BASIS_SOURCE_DESC,
    )
    buy_date: str
    sell_date: str
    units: str
    buy_amount: str
    buy_fees: str
    buy_stt: str
    sale_amount: str
    sale_fees: str
    sale_stt: str
    gain: str
    rule_ids: list[str] = Field(default_factory=list)
    section_label: str | None = None
    rules: list[TaxRuleDto] = Field(default_factory=list)
    cost_source: str = "actual"
    assumptions: list[str] = Field(default_factory=list)
    rule_evidence: str | None = None


class GainsResponse(BaseModel):
    fy: str
    pan: str
    rows: list[RealizedGainRowDto]
    incomplete_rows: list[IncompleteGainRowDto] = Field(
        default_factory=list,
        description=(
            "Sales that need a cost, purchase date, sale price or earlier purchase. Listed, "
            "never counted in totals; follows rows_filter."
        ),
    )
    excluded_sales_count: int = Field(
        default=0,
        description=(
            "Sales of this PAN and FY left out of every total below (all asset types): unknown "
            "cost/date/price, or an unmatched sale with no earlier purchase on record."
        ),
    )
    totals_complete: bool = Field(
        default=True,
        description=(
            "False while any sale is left out because its cost, date or price is unknown, or because "
            "it has no matching purchase on record."
        ),
    )
    guessed_class_count: int = Field(
        default=0,
        description=(
            "Sales of this PAN and FY (all asset types) whose fund class is a guess, not verified: no "
            "AMFI category is known yet, or the category and name do not settle the class. Their tax "
            "is shown but may change once the class is known."
        ),
    )
    stcg_111a_gain: str
    stcg_slab_gain: str
    ltcg_112a_gain: str
    ltcg_112_gain: str
    exempt_gain: str
    ltcg_112a_exemption_limit: str
    ltcg_112a_exemption_used: str
    ltcg_112a_exemption_left: str = "0.00"
    ltcg_112a_taxable: str
    ltcg_112a_headroom: str | None = Field(
        default=None,
        description=(
            "Section 112A room left (more 112A gain that leaves the estimated tax unchanged). Null while "
            "excluded_sales_count > 0: a left-out sale may hold a gain or a loss."
        ),
    )
    estimate_note: str | None = Field(
        default=None,
        description=(
            "Set when the tax estimate and the 112A headroom count a sale that is not verified (a "
            "guessed fund class, split shares, or a gold bond treated as not listed). Covers the whole "
            "PAN, whatever rows_filter lists."
        ),
    )
    estimate_leaves_out: list[str] = Field(
        default_factory=list,
        description="What the estimated tax leaves out, only entries that can matter for this page; same list in the CSV footer and API output.",
    )
    exemption_order_rule_ids: list[str] = Field(
        default_factory=list,
        description=(
            "The 2024-25 exemption-order rule id when the exemption and estimated tax depend on "
            "which rate side is covered first: only when both 10% and 12.5% have net gains after "
            "losses and the exemption does not cover all of them. Empty otherwise."
        ),
    )
    exemption_order_rules: list[TaxRuleDto] = Field(
        default_factory=list,
        description="The exemption-order rule entry with its Not verified evidence label, when it applies.",
    )
    exemption_order_rule_evidence: str | None = Field(
        default=None,
        description="Evidence level of the exemption-order rule (unverified) when it applies; null otherwise.",
    )
    exemption_order_note: str | None = Field(
        default=None,
        description="The Not verified exemption-order note shown beside the exemption and estimated tax when it applies.",
    )
    rules_disclaimer: str = Field(
        default="",
        description="Statement that no chartered accountant or other tax professional has reviewed these rules.",
    )
    estimated_stcg_111a_tax: str
    estimated_ltcg_112a_tax: str
    estimated_ltcg_112_tax: str
    estimated_total_tax: str = Field(
        default="0.00",
        description="The three estimated capital-gains tax figures added once, shared with the tax pack.",
    )
    tax_pack_complete: bool = Field(
        default=True,
        description="True when the year-end tax pack has nothing missing for this PAN and FY.",
    )
    tax_pack_missing_count: int = Field(
        default=0,
        description="Number of things missing from the year-end tax pack (incomplete sales and unknown EPF splits).",
    )
    unknown_figures: list[str] = Field(
        default_factory=list,
        description="Figures the Tax page shows as — and the tax pack writes as unknown.",
    )
    section_totals: list[GainSectionTotalDto] = Field(
        default_factory=list,
        description="Sale value, cost, expenses and gain by section and rate, summed from counted rows; null when unknown.",
    )
    rows_filter: str = Field(
        default="all",
        description=(
            "Asset-type filter applied to the listed rows only. Totals, tax estimates and the 112A "
            "headroom always cover all of the PAN's assets."
        ),
    )
    speculative_rows: list[SpeculativeGainRowDto] = Field(
        description=(
            "Speculative/intraday same-day matches, kept out of 111A/112A/STCG/LTCG totals, the "
            "tax estimate, 112A headroom, harvesting and the Schedule 112A CSV. Follows rows_filter."
        ),
    )
    speculative_gain: str = Field(
        description=(
            "Net speculative/intraday profit or loss for this PAN and FY (all assets). Taxed at slab "
            "rates; not included in the capital-gains tax estimate."
        ),
    )
    speculative_rows_count: int = Field(
        default=0,
        description=(
            "Number of speculative/intraday matches for this PAN and FY (all assets), before "
            "rows_filter. `speculative_rows` follows rows_filter."
        ),
    )
    speculative_rule_status: str = Field(
        description="Evidence status of same-day-before-FIFO matching: not_verified.",
    )
    speculative_rule_ref: str = Field(
        description="Reference to the documented rule for speculative/intraday matching.",
    )
    speculative_note: str = Field(
        description=(
            "Note that speculative matching is not verified, is taxed at slab rates outside the "
            "capital-gains estimate, and that a speculation loss only sets off speculation profit."
        ),
    )
    loss_set_off_rule_status: str = Field(
        description="Evidence status of the order in which losses are set off against gains: not_verified.",
    )
    loss_set_off_rule_ref: str = Field(
        description="Reference to the documented rule for the loss set-off order.",
    )
    loss_set_off_note: str = Field(
        description=(
            "The order the tax estimate and the 112A headroom use to set capital losses off "
            "against gains, and that it is not verified."
        ),
    )
    gains_quality: QualityDto
    tax_quality: QualityDto


class HarvestWarningDto(BaseModel):
    code: str = Field(
        description=(
            "Warning code: exit_load_unknown, short_term_part or uses_tax_free_room."
        )
    )
    message: str


class HarvestSuggestionDto(BaseModel):
    account_id: int
    account_label: str
    instrument_id: int
    instrument_name: str
    isin: str | None
    kind: str
    scheme_basis: str
    scheme_basis_source: str = Field(
        description="Who decided the tax class: user | amfi | guess | kind."
    )
    sale_date: str = Field(
        description="Date the trial sale would be made (today, for the current financial year)."
    )
    price: str
    price_date: str
    sale_amount: str
    units: str = Field(
        description="Units of the oldest lots to sell: whole for shares and ETFs, fund statement decimals for mutual funds."
    )
    short_term_gain: str = Field(description="Signed sum of the sale's short-term rows.")
    long_term_gain: str = Field(description="Signed sum of the sale's long-term rows.")
    total_gain: str = Field(description="short_term_gain + long_term_gain.")
    bonus_stripping_adjustment: str = Field(
        default="0.00",
        description=(
            "Cost added by the bonus-stripping rule to the bonus units sold, already included "
            "in the gains above."
        ),
    )
    bonus_stripping_note: str | None = Field(
        default=None,
        description=(
            "Why the bonus-stripping rule changed these figures (ignored loss or cost added), "
            "shown once in the shared quality badge."
        ),
    )
    warnings: list[HarvestWarningDto]
    rule_notes: list[str] = Field(
        default_factory=list,
        description=(
            "Not-verified notes from the sale's rows other than bonus stripping (for example "
            "split shares)."
        ),
    )
    rule_ids: list[str] = Field(default_factory=list)
    rules: list[TaxRuleDto] = Field(default_factory=list)
    rule_evidence: str | None = None
    assumptions: list[str] = Field(default_factory=list)
    section_labels: list[str] = Field(default_factory=list)
    quality: QualityDto


class HarvestReasonDto(BaseModel):
    code: str
    message: str


class HarvestLeftOutDto(BaseModel):
    account_id: int
    account_label: str
    instrument_id: int
    instrument_name: str
    isin: str | None
    kind: str
    units: str = Field(description="Units of the holding left out of the suggestions.")
    reasons: list[HarvestReasonDto] = Field(
        description="Every reason this holding is left out, together in one row."
    )
    locked_units: str = Field(
        default="0.0000", description="ELSS units locked by the three-year lock-in."
    )
    unlocks_on: str | None = Field(
        default=None, description="First ELSS unlock date (three years from that unit's purchase)."
    )
    unlocks_last_on: str | None = Field(
        default=None, description="Last ELSS unlock date for this holding."
    )


class TaxHarvestResponse(BaseModel):
    fy: str
    pan: str
    ltcg_112a_realized: str
    ltcg_112a_limit: str
    ltcg_112a_headroom: str | None = Field(
        default=None,
        description=(
            "Section 112A room left (more 112A gain that leaves the estimated tax unchanged). Null while "
            "excluded_sales_count > 0: a sale with an unknown cost or date may hold a gain or a loss."
        ),
    )
    estimate_note: str | None = Field(
        default=None,
        description=(
            "Set when the tax estimate and the 112A headroom count a sale that is not verified (a "
            "guessed fund class, split shares, or a gold bond treated as not listed). Covers the whole "
            "PAN, whatever rows_filter lists."
        ),
    )
    estimate_leaves_out: list[str] = Field(default_factory=list)
    exemption_order_rule_ids: list[str] = Field(
        default_factory=list,
        description="The 2024-25 exemption-order rule id when the exemption and estimated tax depend on it; empty otherwise.",
    )
    exemption_order_rules: list[TaxRuleDto] = Field(default_factory=list)
    exemption_order_rule_evidence: str | None = None
    exemption_order_note: str | None = None
    rules_disclaimer: str = ""
    stcg_realized: str
    excluded_sales_count: int = Field(
        default=0,
        description=(
            "Sales of this PAN and FY left out of the realized figures because a cost or purchase date "
            "is unknown. While above 0, no gain suggestions are listed."
        ),
    )
    totals_complete: bool = True
    headroom_note: str | None = Field(
        default=None,
        description="Why ltcg_112a_headroom is null while excluded_sales_count > 0.",
    )
    gain_suggestions: list[HarvestSuggestionDto] = Field(
        description=(
            "One option per account and instrument: sell the oldest units FIFO. Total gain never "
            "exceeds the remaining 112A headroom, including after set-off with realised gains/losses."
        )
    )
    loss_suggestions: list[HarvestSuggestionDto] = Field(
        description=(
            "One option per account and instrument: a sale whose total result is a loss that "
            "lowers the estimated tax or the slab-rate gain left, worked out separately from the "
            "gain list. An old price is used and shown as price_stale in quality, not left out."
        )
    )
    left_out: list[HarvestLeftOutDto] = Field(
        description=(
            "Every holding with units that has no suggestion, or whose units are blocked, with "
            "all its reasons together: unknown cost or purchase date, unknown price, guessed tax "
            "class, ELSS lock-in, intraday match, tax-free limit already used, one-unit gain over "
            "the room, no tax-free limit for this holding, short-term gain, bonus-stripping rule, "
            "or a loss that saves no tax."
        )
    )
    loss_offset_note: str | None = Field(
        default=None,
        description=(
            "Set when a loss sale was left out because it would save no tax this year or there "
            "was nothing of the right term to offset it against."
        ),
    )
    option_note: str = Field(
        description=(
            "These are options to discuss, not advice; no CA or tax professional has reviewed them."
        )
    )
    separate_lists_note: str = Field(
        default=(
            "Gain suggestions and loss suggestions are worked out separately, not together."
        ),
        description=(
            "Each gain option is worked out on top of the gain options before it, and each loss "
            "option on top of the loss options before it; the two lists are not worked out together."
        ),
    )
    year_note: str | None = Field(
        default=None,
        description=(
            "Set when the selected financial year has ended (closed), or has not started; no "
            "options are suggested in those years."
        ),
    )
    rows_filter: str = Field(
        default="all",
        description=(
            "Asset-type filter applied to the listed rows only. Totals, tax estimates and the 112A "
            "headroom always cover all of the PAN's assets."
        ),
    )
    quality: QualityDto

class UnderlyingStockDto(BaseModel):
    isin: str | None
    name: str
    sector: str
    market_cap: str
    direct_value: str
    fund_value: str
    total_value: str
    direct_pct: str
    fund_pct: str
    total_pct: str = Field(
        description="Share of look-through company exposure (real companies held directly or through funds/ETFs; not-in-shares cash/debt excluded)."
    )
    via_names: list[str]
    no_isin: bool = Field(
        default=False,
        description="True when a holding or disclosure row had no ISIN; it is never merged by name.",
    )
    note: str | None = Field(default=None, description="Plain note, for example a missing ISIN.")


class FundLookThroughDto(BaseModel):
    instrument_id: int
    name: str
    isin: str | None
    kind: str
    asset_class: str = Field(
        description="equity, gold, debt, hybrid, fund of funds, overseas, other or unknown, from the fund classifier and its AMFI category."
    )
    asset_class_source: str
    market_value: str | None
    status: str = Field(description="covered | partial | uncovered")
    reason_code: str | None
    reason_label: str | None
    reason_detail: str | None
    disclosure_month: str | None
    disclosure_source: str | None
    listed_weight_pct: str | None = Field(
        description="Weight of the fund the disclosure actually lists (100.0 when within 0.5 rounding)."
    )
    covered_value: str | None = Field(description="Listed weight of the fund value that is covered.")
    uncovered_value: str | None = Field(description="Unlisted part of the fund; uncovered partial disclosure.")
    share_weight_pct: str | None = Field(description="Listed weight that is company shares, not trust units or other non-shares.")
    not_in_shares_weight_pct: str | None
    not_in_shares_value: str | None
    trust_units_weight_pct: str | None = Field(description="Listed InvIT (23) / REIT (25) trust units weight; part of not in shares.")
    trust_units_value: str | None
    stocks_count: int


class UncoveredHoldingDto(BaseModel):
    instrument_id: int
    name: str
    isin: str | None
    kind: str
    asset_class: str
    value: str | None = Field(
        description="Market value (2 decimals), or null when the holding has no price; never a made-up zero."
    )
    reason_code: str
    reason_label: str
    reason_detail: str | None
    disclosure_month: str | None


class OverlapCellDto(BaseModel):
    scheme_a_id: int
    scheme_a_name: str
    scheme_b_id: int
    scheme_b_name: str
    overlap_pct: str
    common_stocks: int


class BreakdownSliceDto(BaseModel):
    label: str
    value: str
    pct: str


class PlanAuditRowDto(BaseModel):
    instrument_id: int
    scheme_name: str
    isin: str | None
    plan_type: str
    market_value: str
    ter: str | None
    estimated_annual_drag: str | None


class LookThroughResponse(BaseModel):
    base_description: str = Field(
        description="What is in the look-through base, in plain words: shares, ETFs and mutual funds at market value; excludes SGB, EPF, PPF, bonds and other assets."
    )
    coverage_description: str = Field(
        description="What covered and uncovered mean, in plain words."
    )
    stock_pct_base: str = Field(description="The base every company percentage uses.")
    total_value: str | None = Field(
        description="Market value of priced shares, ETFs and mutual funds in scope; null when none is priced. Unpriced holdings are listed as uncovered with value null and quality says incomplete/unknown."
    )
    covered_value: str
    uncovered_value: str
    coverage_pct: str | None
    not_in_shares_value: str
    coverage_quality: QualityDto
    effective_stocks: str | None
    top_10_concentration_pct: str | None
    underlying_stocks: list[UnderlyingStockDto]
    funds: list[FundLookThroughDto]
    uncovered_holdings: list[UncoveredHoldingDto]
    overlap_matrix: list[OverlapCellDto]
    asset_allocation: list[BreakdownSliceDto]
    sector_allocation: list[BreakdownSliceDto]
    market_cap_allocation: list[BreakdownSliceDto]
    plan_audit: list[PlanAuditRowDto]
    regular_plan_value: str
    estimated_annual_commission_drag: str


class UnconfirmedAccountDto(BaseModel):
    account_key: str
    institution: str
    external_id: str
    kind: str
    detected_pan: str | None
    existing_pan: str | None
    holding_pattern: str
    needs_confirmation: bool
    is_secondary_joint_copy: bool
    pan_required: bool = Field(
        default=False,
        description="True when commit still needs a PAN confirmation for this account.",
    )
    pan_required_message: str | None = Field(
        default=None,
        description="The exact missing-point sentence shown next to Commit and returned by the API.",
    )
    confirmed_pan: str | None = Field(
        default=None,
        description="The PAN already chosen for this account in the preview (saved starting choice on a re-read).",
    )
    linked_account_without_pan: bool = Field(
        default=False,
        description="True when the linked account has no PAN yet, so a PAN confirmation is required.",
    )
    owner_conflict: bool = Field(
        default=False,
        description="True when the account belongs to another person than the file names and nobody has chosen its owner yet; never preselect a PAN then.",
    )
    owner_choice_required: bool = Field(
        default=False,
        description="True when the file names no person and more than one exists, so the existing account's owner is only a guess and the user must choose the person.",
    )


class DiffEventDto(BaseModel):
    row_index: int = 0
    conflicting_event_id: int | None = None
    status: str
    reason: str
    account_key: str
    account_label: str
    instrument_key: str
    instrument_name: str
    isin: str | None
    event_type: str
    trade_date: str
    quantity: str
    price: str
    amount: str
    fees: str
    settled_quantity: str = Field(
        default="0.0000",
        description="Units of a depository row that existing broker trades settle (they add no units).",
    )
    question_kind: str | None = Field(
        default=None,
        description="For a row in a question group: credit | bonus | debit | market_sale. "
        "Answer the group in depository_answers with 'add' or 'skip'.",
    )
    group_key: str | None = Field(
        default=None,
        description="The (PAN, instrument) depository group this row belongs to, if any.",
    )
    statement_units: str | None = Field(
        default=None,
        description="For a statement opening balance: units the statement says.",
    )
    statement_explained: str | None = Field(
        default=None,
        description="Units of a statement balance already in the records at its date.",
    )
    skipped_before: bool = Field(
        default=False,
        description="A conflict remembered as skipped before with unchanged row fingerprints.",
    )


class DepositoryGroupDto(BaseModel):
    """One (PAN, instrument) group of incoming depository rows and both preview answers."""

    group_key: str = Field(description="Opaque group key; no raw PAN.")
    pan: str | None = Field(default=None, description="Masked PAN (never the raw PAN).")
    instrument_key: str
    instrument_name: str
    isin: str | None
    row_indices: list[int]
    add_units: str = Field(description="Holdings units change if all incoming rows are added.")
    skip_units: str = Field(description="Holdings units change if only settled rows are kept.")
    question_kind: str | None = Field(
        default=None,
        description="credit | bonus | debit | market_sale when this group needs an add/skip answer.",
    )
    needs_answer: bool = False
    reason: str = ""
    has_broker_trades: bool = Field(
        default=False,
        description="Whether stored or incoming broker trades exist for this (PAN, instrument) group.",
    )
    question_prompt: str | None = Field(
        default=None,
        description="The exact missing-point sentence when this group still needs an answer.",
    )
    suggested_answer: str | None = Field(
        default=None,
        description="Answer that fits when the units are already held there or at a linked broker (skip), never preselected.",
    )


class SettledDepositoryRowDto(BaseModel):
    """A depository row already stored that the file being imported settles."""

    event_id: int
    account_label: str
    event_type: str
    trade_date: str
    quantity: str
    settled_quantity: str
    remainder: str
    reason: str


class ImportPreviewResponse(BaseModel):
    preview_token: str
    file_sha256: str
    filename: str
    source_kind: str
    parser_version: str
    already_imported: bool
    existing_import_id: int | None
    new_count: int
    duplicate_count: int
    conflict_count: int
    skipped_before_count: int = Field(
        default=0,
        description="Conflict rows remembered as skipped before, with unchanged fingerprints.",
    )
    settles_count: int = Field(
        default=0, description="Depository rows that existing broker trades settle: no units are added."
    )
    question_count: int = Field(
        default=0,
        description="Depository groups no broker trade explains; each needs one add or skip answer.",
    )
    snapshot_count: int
    unconfirmed_accounts: list[UnconfirmedAccountDto]
    diff_events: list[DiffEventDto]
    depository_groups: list[DepositoryGroupDto] = Field(
        default_factory=list,
        description="Per (PAN, instrument) holdings change for the add and skip answers.",
    )
    settled_depository: list[SettledDepositoryRowDto] = Field(
        default_factory=list,
        description="Stored depository rows that this file's broker trades settle when it is committed.",
    )
    warnings: list[str]
    used_saved_mapping: bool = Field(
        default=False,
        description="True when a saved column mapping was used automatically for this file.",
    )
    column_mapping: dict[str, Any] | None = Field(
        default=None,
        description="The column mapping used for this file (never row contents).",
    )
    reread: RereadPreviewDto | None = Field(
        default=None,
        description="Set by Read this file again: what undo+import shows and the saved starting choices.",
    )


class SupportedFormatDto(BaseModel):
    name: str
    format: str
    download: str


class UnknownFileDto(BaseModel):
    """Structured answer when no parser fits a file (issue #37)."""

    code: str = "unknown_file"
    message: str
    file_kind: str = Field(description="csv | excel | pdf | locked_pdf | other")
    file_kind_label: str
    brand: str | None = Field(description="Broker named in the file itself, or null when it does not say.")
    columns: list[str] = Field(description="Column heading words found; never row values.")
    other_columns: int = Field(
        default=0,
        description="Count of other cells in the header row, whose text is never shown.",
    )
    supported_formats: list[SupportedFormatDto]
    recommended_downloads: list[SupportedFormatDto]
    can_match_columns: bool = Field(
        default=False,
        description="True for CSV and Excel files that can be imported with Match the columns yourself.",
    )
    mapping_missing: list[str] = Field(
        default_factory=list,
        description="Open questions of a saved column mapping that fits this file.",
    )


class ColumnMappingSuggestedDto(BaseModel):
    """A refusal where the user can instead match the columns of the file."""

    code: str = "column_mapping_suggested"
    message: str
    can_match_columns: bool = True


class ColumnMappingColumnDto(BaseModel):
    index: int
    name: str
    field: str
    suggested_field: str


class ColumnMappingSheetDto(BaseModel):
    name: str
    hidden: bool = False


class ColumnMappingWordQuestionDto(BaseModel):
    word: str
    count: int
    value: str | None = None
    suggested: str | None = None
    restricted: bool = False
    allowed: list[str]
    note: str | None = None


class ColumnMappingInstrumentCandidateDto(BaseModel):
    isin: str | None = None
    ticker: str | None = None
    name: str
    kind: str


class ColumnMappingInstrumentQuestionDto(BaseModel):
    key: str
    label: str
    source: str
    count: int
    candidates: list[ColumnMappingInstrumentCandidateDto]
    value: dict[str, Any] | None = None


class ColumnMappingKindQuestionDto(BaseModel):
    needed: bool
    value: str | None = None


class ColumnMappingDateOrderQuestionDto(BaseModel):
    needed: bool
    value: str | None = None
    reason: str | None = None


class ColumnMappingTypeSourceQuestionDto(BaseModel):
    needed: bool
    value: str | None = None
    options: list[str] = Field(default_factory=list)


class ColumnMappingAmountBasisQuestionDto(BaseModel):
    needed: bool
    value: str | None = None
    reason: str | None = None


class ColumnMappingChargesCreditQuestionDto(BaseModel):
    needed: bool
    value: bool = False
    reason: str | None = None


class ColumnMappingStatusWordQuestionDto(BaseModel):
    word: str
    count: int
    value: str | None = None
    suggested: str | None = None
    allowed: list[str]


class ColumnMappingStatusColumnQuestionDto(BaseModel):
    column_index: int
    column: str
    words: list[ColumnMappingStatusWordQuestionDto]


class ColumnMappingQuestionsDto(BaseModel):
    kind: ColumnMappingKindQuestionDto
    date_order: ColumnMappingDateOrderQuestionDto
    type_source: ColumnMappingTypeSourceQuestionDto
    amount_basis: ColumnMappingAmountBasisQuestionDto = Field(
        default_factory=lambda: ColumnMappingAmountBasisQuestionDto(needed=False)
    )
    charges_are_credits: ColumnMappingChargesCreditQuestionDto = Field(
        default_factory=lambda: ColumnMappingChargesCreditQuestionDto(needed=False)
    )
    words: list[ColumnMappingWordQuestionDto]
    status_columns: list[ColumnMappingStatusColumnQuestionDto] = Field(default_factory=list)
    instruments: list[ColumnMappingInstrumentQuestionDto]


class ColumnMappingSampleRowDto(BaseModel):
    date: str
    event_type: str
    name: str
    quantity: str
    price: str
    amount: str
    fees: str
    stt: str | None = None


class ColumnMappingLeftOutDto(BaseModel):
    reason: str
    count: int


class SavedColumnMappingDto(BaseModel):
    id: int
    file_kind: str
    columns: list[str]
    kind: str | None = None
    created_at: str


class ColumnMappingSavedInfoDto(BaseModel):
    id: int
    created_at: str
    file_kind: str
    columns: list[str]
    kind: str | None = None


class ColumnMappingPlanDto(BaseModel):
    file_kind: str
    file_kind_label: str
    columns: list[ColumnMappingColumnDto]
    sheets: list[ColumnMappingSheetDto]
    selected_sheet: str | None = None
    sheet_question: bool = False
    hidden_sheet_notice: str | None = None
    formula_notice: str | None = None
    nps_notice: str | None = None
    mapping: dict[str, Any]
    questions: ColumnMappingQuestionsDto
    sample_rows: list[ColumnMappingSampleRowDto]
    left_out: list[ColumnMappingLeftOutDto]
    errors: list[str]
    error_count: int
    missing: list[str]
    can_preview: bool
    warnings: list[str] = Field(default_factory=list)
    saved_mapping: ColumnMappingSavedInfoDto | None = None


class MappingQuestionsDto(BaseModel):
    code: str = "mapping_questions"
    message: str
    missing: list[str]


class CommitBlockedDto(BaseModel):
    """Commit refused because required PANs or answers are missing (issue #37)."""

    message: str
    missing: list[str]


class PreviewOutdatedDto(BaseModel):
    """Commit refused because the ledger changed since this preview (issue #138)."""

    code: str = "preview_outdated"
    message: str


class OwnerConflictDto(BaseModel):
    """The chosen PAN belongs to another person for this real account number."""

    code: str = "owner_conflict"
    account_key: str | None = Field(
        default=None,
        description="The card's account key from the previous preview, so the reason sits next to that account.",
    )
    message: str


class ImportPreviewErrorResponse(BaseModel):
    detail: (
        str
        | UnknownFileDto
        | CommitBlockedDto
        | PreviewOutdatedDto
        | MappingQuestionsDto
        | OwnerConflictDto
        | ColumnMappingSuggestedDto
    )


class LostEditDto(BaseModel):
    kind: str = Field(description="edit | delete")
    instrument: str
    account: str
    message: str


class HoldingChangeDto(BaseModel):
    person: str = Field(description="Person label and masked PAN, or No PAN.")
    account: str
    name: str
    units_before: str
    units_after: str


class RereadPreviewDto(BaseModel):
    """What Read this file again will do (undo this import, then import the saved file)."""

    import_file_id: int
    undo_decisions: list[UndoDecisionDto]
    lost_edits: list[LostEditDto]
    holding_changes: list[HoldingChangeDto]
    nothing_changes: bool
    unanswered: bool = Field(
        description="A question has no answer yet: the units after the re-read aren't known."
    )
    starting_pan_confirmations: dict[str, str]
    starting_account_overrides: dict[str, int]
    starting_conflict_resolutions: dict[int, str]
    starting_depository_answers: dict[str, str]


class CommitImportRequest(BaseModel):
    preview_token: str
    pan_confirmations: dict[str, str] = Field(default_factory=dict)
    include_conflicts: bool = False
    conflict_resolutions: dict[int, str] = Field(default_factory=dict)
    depository_answers: dict[str, str] = Field(
        default_factory=dict,
        description="One 'add' or 'skip' per question group_key (depository_groups[].group_key).",
    )
    account_overrides: dict[str, SqliteId] = Field(default_factory=dict)
    confirm_lost_edits: bool = Field(
        default=False,
        description="True confirms that hand edits/deletions listed by a re-read preview may be lost.",
    )


class ImportCommitResponse(BaseModel):
    import_file_id: int
    file_sha256: str
    already_imported: bool
    inserted_events: int
    skipped_duplicates: int
    inserted_snapshots: int
    settled_events: int = 0
    settled_stored_rows: int = 0
    warnings: list[str]


class ImportFileDto(BaseModel):
    id: int
    filename: str
    source_kind: str
    parser_version: str
    imported_at: str
    status: str
    event_count: int


class UndoDecisionDto(BaseModel):
    """Something an undo had to decide that nobody was asked about (in plain words)."""

    import_file_id: int
    filename: str
    instrument: str
    kind: str
    what_was_done: str
    if_wrong: str


class ReverseImportDto(BaseModel):
    import_file_id: int
    reversed_events: int
    restored_events: int
    decisions: list[UndoDecisionDto]


class ManualEventRequest(BaseModel):
    pan: str
    save_key: str | None = Field(
        default=None,
        description="Random key for one form attempt; repeating the same key and content returns the same answer and adds nothing.",
    )
    account_institution: str = ""
    account_external_id: str | None = None
    account_id: SqliteId | None = Field(
        default=None,
        description=(
            "An account of the chosen PAN picked from the list; used instead of the name. "
            "NPS entries name their account by PRAN."
        ),
    )
    kind: str
    isin: str | None = None
    ticker: str | None = None
    name: str
    event_type: str
    trade_date: str
    quantity: str = "1"
    price: str = "1"
    amount: str | None = Field(
        default=None,
        description=(
            "Cash amount or cost. A zero or missing amount is cost unknown for costly "
            "acquisitions (unless cost_known is true); bonus rows stay nil."
        ),
    )
    fees: str = "0"
    cost_known: StrictBool | None = Field(
        default=None,
        description=(
            "True says the amount is the cost paid, including an entered zero cost; False leaves "
            "it unknown. Omitted uses the acquisition rule (zero or missing amount is unknown "
            "unless the acquisition is a bonus)."
        ),
    )
    employee_amount: str | None = Field(
        default=None,
        description="Optional employee share of an EPF CONTRIBUTION; with employer_amount it must add up to amount.",
    )
    employer_amount: str | None = Field(
        default=None,
        description="Optional employer share of an EPF CONTRIBUTION; with employee_amount it must add up to amount.",
    )
    taxable_corpus: str | None = Field(
        default=None,
        description="Optional part of an EPF OPENING_LOT balance in the taxable account; blank leaves it unknown.",
    )
    voluntary_amount: str | None = Field(
        default=None,
        description="Optional voluntary share of an NPS contribution; employee + employer + voluntary must add up to amount.",
    )
    pran: str | None = Field(
        default=None, description="NPS PRAN (12 letters/digits). Masked in screens and logs."
    )
    scheme_code: str | None = Field(default=None, description="NPS scheme code, e.g. SM001003.")
    pension_fund_manager: str | None = Field(
        default=None, description="NPS pension fund manager name."
    )
    asset_class: str | None = Field(
        default=None, description="NPS asset class E, C, G or A, when known."
    )
    nps_tier: str | None = Field(default=None, description="NPS tier I or II.")
    confirm_shortfall: StrictBool = Field(
        default=False,
        description=(
            "True records the entry even when it creates unmatched sale units (a shortfall). "
            "Without it the API refuses with HTTP 409 and a structured shortfall body. "
            "Only JSON true/false."
        ),
    )
    confirm_shared_folio: StrictBool = Field(
        default=False,
        description=(
            "True saves an entry into a folio another person already holds after the user "
            "confirms the joint folio is entered once. Without it the API refuses with HTTP 409."
        ),
    )


class SgbDetailsUpdateRequest(BaseModel):
    """User-entered issue details for an SGB whose ISIN is not in the built-in table."""

    issue_date: str | None = Field(default=None, description="YYYY-MM-DD, or empty string to clear.")
    maturity_date: str | None = Field(default=None, description="YYYY-MM-DD, or empty string to clear.")
    face_value: str | None = Field(
        default=None, description="Nominal issue price per gram, plain decimal; empty string clears."
    )
    coupon_pct: str | None = Field(
        default=None, description="Coupon percent per year from 0 to 20, plain decimal; empty string clears."
    )


class CorporateActionRequest(BaseModel):
    instrument_id: SqliteId
    save_key: str | None = Field(
        default=None,
        description="Random key for one form attempt; repeating the same key and content returns the same answer and adds nothing.",
    )
    action_kind: str = Field(
        description="SPLIT, BONUS, DEMERGER, MERGER or ISIN_CHANGE."
    )
    ex_date: str = Field(description="YYYY-MM-DD, after 1989 and not in the future.")
    record_date: str | None = Field(
        default=None,
        description="Optional YYYY-MM-DD record date. Bonus-stripping limits count from it; without it the ex-date is used and said so.",
    )
    allotment_date: str | None = Field(
        default=None,
        description="Bonus only: the date the shares were credited. The bonus lot starts on it, else on the ex-date.",
    )
    ratio_num: ActionNumber = Field(
        default="1",
        description="Bonus: new shares received. Split/Merger/Demerger: new shares each old share became. Plain ASCII decimal.",
    )
    ratio_den: ActionNumber = Field(
        default="1",
        description="Bonus: shares held for each ratio_num received. Split/Merger/Demerger: old shares. Plain ASCII decimal.",
    )
    retained_cost_pct: ActionNumber | None = Field(
        default=None,
        description="Demerger only: the share of cost that stays with the old shares. Required when the new company is named. Plain ASCII decimal.",
    )
    new_cost_pct: ActionNumber | None = Field(
        default=None,
        description="Demerger only: the share of cost that goes to the new company (alternative to retained_cost_pct). Plain ASCII decimal.",
    )
    new_instrument_id: SqliteId | None = Field(
        default=None,
        description="Merger/demerger: the new company's instrument id. Demerger may omit it (parent only).",
    )
    new_isin: str | None = Field(
        default=None,
        description="Merger/demerger: the new company's ISIN (matched or created). ISIN_CHANGE: the successor ISIN.",
    )
    new_name: str | None = Field(
        default=None,
        description="New company name when a merger/demerger names a new ISIN not in the catalogue.",
    )
    cash_consideration: ActionNumber | None = Field(
        default=None,
        description="Merger only: cash consideration is not supported; leave empty or 0.",
    )
    other_consideration: ActionNumber | str | None = Field(
        default=None,
        description="Merger only: other consideration is not supported; leave empty or 0.",
    )
    consideration: ActionNumber | str | None = Field(
        default=None,
        description="Merger only: only shares ('shares' or 0) are supported; anything else is refused.",
    )


class CorporateActionPreviewRequest(CorporateActionRequest):
    replaces_id: SqliteId | None = Field(
        default=None, description="Preview an edit of this saved action instead of a new one."
    )


class CorporateActionUpdateRequest(BaseModel):
    """The editable values of a saved action. The kind and the instrument cannot change."""
    save_key: str | None = Field(
        default=None,
        description="Random key for one form attempt; repeating the same key and content returns the same answer and adds nothing.",
    )

    ex_date: str
    record_date: str | None = None
    allotment_date: str | None = None
    ratio_num: ActionNumber = "1"
    ratio_den: ActionNumber = "1"
    retained_cost_pct: ActionNumber | None = None
    new_cost_pct: ActionNumber | None = None
    new_instrument_id: SqliteId | None = None
    new_isin: str | None = None
    new_name: str | None = None


class CorporateActionSavedResponse(BaseModel):
    id: int
    status: str


class CorporateActionPreviewAccountDto(BaseModel):
    account_label: str
    units_before: str
    units_after: str
    avg_cost_before: str | None = Field(description="Null when any lot's cost is unknown.")
    avg_cost_after: str | None
    bonus_credited: str | None = Field(description="Whole bonus shares credited to the account.")
    fraction_dropped: str | None
    fraction_note: str | None


class CorporateActionPreviewCompanyDto(BaseModel):
    role: str = Field(description="old or new company")
    name: str
    isin: str | None = None
    units_before: str
    units_after: str
    avg_cost_before: str | None = None
    avg_cost_after: str | None = None


class CorporateActionPreviewResponse(BaseModel):
    description: str
    units_before: str
    units_after: str
    multiple: str | None = Field(
        description="Units after divided by units before for the accounts shown, 2 places."
    )
    accounts: list[CorporateActionPreviewAccountDto]
    warnings: list[str]
    date_used: str | None
    date_used_note: str | None
    record_date: str | None = Field(default=None)
    record_date_note: str | None = Field(default=None)
    companies: list[CorporateActionPreviewCompanyDto] = Field(default_factory=list)


class JobRunDto(BaseModel):
    id: int
    job_name: str
    status: str
    started_at: str
    finished_at: str | None
    summary: str
    error: str | None


class NoteActionRequest(BaseModel):
    action: str = "dismiss"  # dismiss | snooze
    snooze_days: int = 14


class IncomeEventDto(BaseModel):
    event_id: int
    trade_date: str
    event_type: str
    instrument_id: int
    instrument_name: str
    isin: str | None
    kind: str
    account_label: str
    owner_pan: str | None
    amount: str
    taxable_amount: str | None = Field(description="None when the EPF tax-year split is not recorded.")
    exempt_amount: str | None = Field(description="None when the EPF tax-year split is not recorded.")
    tax_bucket: str
    rule_section: str | None
    rule_status: str | None
    rule_ids: list[str] = Field(default_factory=list)
    rule_evidence: str | None = None
    rules: list[TaxRuleDto] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    rule_version: str = ""
    quality: QualityDto


class IncomeRuleNoteDto(BaseModel):
    section: str
    status: str = Field(description="Evidence status of the rule: verified | supported | not_verified.")
    note: str
    rule_ids: list[str] = Field(default_factory=list)
    rules: list[TaxRuleDto] = Field(default_factory=list)


class InstrumentIncomeDto(BaseModel):
    instrument_id: int
    instrument_name: str
    isin: str | None
    kind: str
    events_count: int
    total_amount: str
    taxable_amount: str | None
    exempt_amount: str | None
    quality: QualityDto
    unknown_interest: str = Field(
        default="0.00", description="Interest left out of the taxable/exempt totals because the split is unknown."
    )


class DividendQuarterDto(BaseModel):
    quarter: str
    label: str
    start_date: str
    end_date: str
    taxable_dividend: str
    exempt_dividend: str
    total_dividend: str


class MonthlyIncomePointDto(BaseModel):
    month_key: str
    label: str
    taxable_dividend: str
    exempt_dividend: str
    taxable_interest: str | None
    exempt_interest: str | None
    total: str
    unknown_interest: str = "0.00"


class IncomeResponse(BaseModel):
    fy: str
    pan: str | None
    total_income: str
    taxable_dividend: str
    exempt_dividend: str
    taxable_interest: str | None
    exempt_interest: str | None
    not_verified: bool = Field(
        description=(
            "True when any figure rests on a rule_notes entry with status not_verified: the "
            "s.115BBDA excess, a pre-April-2020 dividend whose payer is unknown, or the EPF "
            "interest split."
        )
    )
    dividend_115bbda_taxable: str = Field(
        description="Domestic-company dividend excess over ₹10 lakh per PAN treated as taxable."
    )
    rule_notes: list[IncomeRuleNoteDto]
    monthly_series: list[MonthlyIncomePointDto]
    by_instrument: list[InstrumentIncomeDto]
    events: list[IncomeEventDto]
    quality: QualityDto
    unknown_interest: str = Field(
        default="0.00", description="EPF interest left out of taxable_interest/exempt_interest because its split is unknown."
    )
    rule_version: str = ""
    total_dividend: str = "0.00"
    gross_interest: str = "0.00"
    epf_taxable_interest: str | None = None
    epf_exempt_interest: str | None = None
    epf_unknown_interest: str = "0.00"
    sgb_interest: str = "0.00"
    ppf_interest: str = "0.00"
    other_interest: str = "0.00"
    dividend_quarters: list[DividendQuarterDto] = Field(default_factory=list)
    dividend_quarter_basis: str = ""
    dividend_period_rule_ids: list[str] = Field(default_factory=list)
    rules_disclaimer: str = ""


class InstrumentSearchDto(BaseModel):
    id: int
    kind: str
    isin: str | None
    amfi_code: str | None
    ticker: str | None
    exchange: str | None
    name: str
    plan_type: str | None
    latest_price: str | None = None


class SessionDto(BaseModel):
    id: int
    scope: str
    created_at: str
    last_seen_at: str
    expires_at: str
    # A short summary such as "Firefox on Linux"; the raw browser string is not stored.
    user_agent: str
    current: bool


class SignOutOthersResponse(BaseModel):
    signed_out: int


class RecoveryKeyStatusDto(BaseModel):
    active: bool
    created_at: str | None
    used_at: str | None


class RecoveryKeyCreatedResponse(BaseModel):
    recovery_key: str
    created_at: str


class PasskeyDto(BaseModel):
    id: int
    label: str
    created_at: str
    last_used_at: str | None


class SecretSetRequest(BaseModel):
    name: str
    value: str


class PanUpsertRequest(BaseModel):
    pan: str
    label: str
    is_primary: bool = False


class PanRenameRequest(BaseModel):
    label: str
    is_primary: bool | None = None


class ReassignPanRequest(BaseModel):
    owner_pan: str


class BackupFileDto(BaseModel):
    name: str
    kind: str
    size_bytes: int
    modified_at: str
    path: str | None = None
    restore_command: str | None = None
    verified: bool = True


class ScheduledJobDto(BaseModel):
    job_name: str
    label: str
    description: str
    enabled: bool
    cron: str
    timezone: str
    next_run_at: str | None = None
    last_status: str | None = None
    last_started_at: str | None = None
    last_finished_at: str | None = None
    last_error: str | None = None
    last_data_date: str | None = None


class ScheduleUpdateRequest(BaseModel):
    enabled: bool
    cron: str


class EventUpdateRequest(BaseModel):
    """Fields left out keep their current value. A PATCH that changes nothing appends no rows.

    Only fields present in the request are validated; stored database values are read as Decimal
    as-is, so imported opening balances with long division prices stay editable. A sent number
    numerically equal to the stored value (Decimal comparison, e.g. 57.20 == 57.2000, compared before
    the decimal-place bound so stored values with more than 8 decimals round-trip) counts as not
    sent: it triggers no derivation and, if nothing else changes, appends no rows.

    For BUY and SELL events, quantity x price = amount is checked on the final event values; the
    amount is the cost or proceeds figure the engine uses and the price is derived from it:
    - quantity only: the amount is kept and price = amount / quantity (stored to up to 8 decimals);
    - amount only (or quantity + amount): price = amount / quantity (stored to up to 8 decimals);
    - price only (or quantity + price without amount): amount = quantity x price;
    - all three given: |quantity x price - amount| <= quantity x 0.00005 + price x 0.0005 + 0.01
      (prices rounded to 4 decimals, units rounded to 3 decimals), otherwise HTTP 400;
    - a statement's opening balance keeps its type (HTTP 400), as it adds only the units no other
      record explains;
    - changing another event type to BUY or SELL without enough fields to resolve a mismatch is
      refused with HTTP 400;
    - quantity must be greater than zero on unit-based events (acquisitions and disposals);
    - a non-zero amount requires a price greater than zero; a derived price that would round to zero
      is refused when the amount is non-zero, and a derived amount that would round to zero while
      quantity and price are non-zero is refused too;
    - other unit-based events with a positive price and amount (such as REDEMPTION, SWITCH_IN,
      SWITCH_OUT, DIVIDEND_REINVEST, SGB_ISSUE, RSU_VEST or priced OPENING_LOT/TRANSFER_IN) must
      keep |quantity x price - amount| <= 2% of max(quantity x price, amount) plus the tolerance
      above, and a PATCH checks that when quantity, price or amount changes or event_type changes;
    - REDEMPTION, SWITCH_IN, SWITCH_OUT, DIVIDEND_REINVEST, SGB_ISSUE and RSU_VEST carry the cash
      value in the amount: a positive price with a zero amount is refused on add, CSV and a PATCH
      that sends quantity, price, amount or event_type; a zero or missing amount on a costly
      acquisition (OPENING_LOT, SWITCH_IN, SWITCH_IN_MERGER, DIVIDEND_REINVEST, SGB_ISSUE,
      RSU_VEST, SEGREGATION) means cost unknown unless cost_known is explicitly true, while
      bonus rows keep nil cost by rule and TRANSFER_OUT still allows zero for no cash flow.

    Numbers sent by the client (quantity, price, amount, fees) are plain ASCII decimals with an
    optional sign, at most 15 integer digits and 8 decimal places; exponents, underscores, commas,
    Unicode digits, inner whitespace and non-finite values are refused. Negative zero is stored and
    returned as zero. trade_date and acquired_on must be strict YYYY-MM-DD, and trade_date cannot be
    after today in IST. An edit that would create new unmatched disposal units is refused with
    HTTP 409 unless confirm_shortfall is true, writing nothing. acquired_on applies only to
    OPENING_LOT, TRANSFER_IN, SWITCH_IN_MERGER and SEGREGATION; only an explicit
    empty string clears it (whitespace-only is refused as an invalid date), and it is refused on any
    other event type, even when empty. A BUY's acquisition date is its trade date: switching to BUY
    or changing a BUY's trade date sets acquired_known true and drops any stale original_acq_date.
    """

    save_key: str | None = Field(
        default=None,
        description="Random key for one form attempt; repeating the same key and content returns the same answer and adds nothing.",
    )
    event_type: str | None = None
    trade_date: str | None = Field(
        default=None, description="Strict YYYY-MM-DD, not after today in IST."
    )
    quantity: str | None = Field(
        default=None,
        description=(
            "Plain ASCII decimal sent by the client, up to 15 integer digits and 8 decimal places; "
            "> 0 on unit-based events. A value numerically equal to the stored one counts as not sent."
        ),
    )
    price: str | None = Field(
        default=None,
        description=(
            "Plain ASCII decimal sent by the client, up to 15 integer digits and 8 decimal places; "
            "derived prices are stored to up to 8 decimals. A value numerically equal to the stored "
            "one counts as not sent."
        ),
    )
    amount: str | None = Field(
        default=None,
        description=(
            "Plain ASCII decimal sent by the client, up to 15 integer digits and 8 decimal places. "
            "A value numerically equal to the stored one counts as not sent."
        ),
    )
    fees: str | None = Field(
        default=None,
        description=(
            "Plain ASCII decimal sent by the client, up to 15 integer digits and 8 decimal places. "
            "A value numerically equal to the stored one counts as not sent."
        ),
    )
    employee_amount: str | None = Field(
        default=None,
        description=(
            "Employee share of an EPF CONTRIBUTION. Left out: unchanged; empty string clears it. "
            "Together with employer_amount it must add up to the event's total amount."
        ),
    )
    employer_amount: str | None = Field(
        default=None,
        description=(
            "Employer share of an EPF CONTRIBUTION. Left out: unchanged; empty string clears it. "
            "Together with employee_amount it must add up to the event's total amount."
        ),
    )
    taxable_corpus: str | None = Field(
        default=None,
        description=(
            "Part of an EPF OPENING_LOT balance in the taxable account. Left out: unchanged; "
            "empty string clears it (composition unknown). Refused on other events."
        ),
    )
    voluntary_amount: str | None = Field(
        default=None,
        description=(
            "Voluntary share of an NPS contribution. Left out: unchanged; empty string clears "
            "the split; together with employee and employer it must add up to the amount."
        ),
    )
    cost_known: StrictBool | None = Field(
        default=None,
        description=(
            "true: the amount and fees are what was paid (send the amount too when the cost was unknown). "
            "Left out: unchanged. Only JSON true/false."
        ),
    )
    acquired_on: str | None = Field(
        default=None,
        description=(
            "Real purchase date (strict YYYY-MM-DD) of an opening balance, transfer in, merger "
            "allotment or segregation; the trade date stays the date the units were recorded. Only an explicit "
            "empty string clears it; "
            "whitespace-only is rejected as an invalid date. Left out: unchanged. Refused on any "
            "other event type, even when empty."
        ),
    )
    confirm_shortfall: StrictBool = Field(
        default=False,
        description=(
            "True accepts an edit that creates new unmatched disposal units (for example a larger "
            "sale or a back-dated change that leaves a later sale short). Otherwise HTTP 409 with "
            "the shortfall rows; nothing is written. Only JSON true/false."
        ),
    )


class DeleteEventRequest(BaseModel):
    confirm_shortfall: StrictBool = Field(
        default=False,
        description=(
            "True deletes the event even when it leaves a later sale with no matching purchase. "
            "Otherwise HTTP 409 with the shortfall rows; nothing is written. Only JSON true/false."
        ),
    )


class BulkDeleteEventsRequest(BaseModel):
    event_ids: list[int]
    reason: str = "Deleted by user"
    confirm_shortfall: StrictBool = Field(
        default=False,
        description=(
            "True deletes the events even when they leave a later sale with no matching purchase. "
            "Otherwise HTTP 409 with the shortfall rows; nothing is written. Only JSON true/false."
        ),
    )


class BulkDeleteEventsResponse(BaseModel):
    reversed_events: int
    message: str | None = None


class RemoveInstrumentRequest(BaseModel):
    pan: str | None = None
    ignore_future_imports: bool = True
    clear_snapshots: bool = True


class RemoveInstrumentResponse(BaseModel):
    instrument_id: int
    instrument_name: str
    reversed_events: int
    cleared_snapshots: int
    ignored: bool


class IgnoredInstrumentDto(BaseModel):
    instrument_id: int
    isin: str | None = None
    amfi_code: str | None = None
    ticker: str | None = None
    kind: str
    name: str
    ignored_at: str


class SettingsSummaryResponse(BaseModel):
    db_path: str
    schema_version: int
    db_size_bytes: int
    journal_mode: str
    preferences: dict[str, str]
    dismissed_notes_count: int
    backups: list[BackupFileDto]
    scheduled_jobs: list[ScheduledJobDto] = Field(default_factory=list)
    ignored_instruments: list[IgnoredInstrumentDto] = Field(default_factory=list)
    imports_path: str = ""
    raw_statements_count: int = 0
    raw_statements_size_bytes: int = 0
    second_backup: SecondBackupFolderDto | None = None


class PreferencesUpdateRequest(BaseModel):
    preferences: dict[str, str]
    confirm_backup_second_dir: bool = False


class PreferencesUpdateResponse(BaseModel):
    preferences: dict[str, str]
    warning: str | None = None
    second_backup: SecondBackupFolderDto | None = None



class TaxClassChoiceRequest(BaseModel):
    """A fund's tax class for sales in each of the two periods of the s.50AA definition."""

    before_fy2025_26: str = Field(
        description="Class for sales before 1 Apr 2025 (the old s.50AA definition): equity_oriented, specified_mf or other."
    )
    from_fy2025_26: str = Field(
        description="Class for sales on or after 1 Apr 2025 (the new s.50AA definition): equity_oriented, specified_mf or other."
    )


class TaxClassPeriodDto(BaseModel):
    before_fy2025_26: str
    from_fy2025_26: str


class InstrumentClassificationResponse(BaseModel):
    """How a fund's tax class was decided, and the choice you can make."""

    instrument_id: int
    can_override: bool = Field(description="False for anything that is not a mutual fund or an ETF.")
    automatic: TaxClassPeriodDto = Field(description="The class Chavanni works out by itself.")
    automatic_sources: TaxClassPeriodDto = Field(
        description="Who decided each period's automatic class: amfi | guess | kind. A `guess` is not verified."
    )
    automatic_note: str
    user_override: TaxClassPeriodDto | None = Field(
        description="Your own choice, if you made one. It wins over the automatic class and every sync."
    )
    effective: TaxClassPeriodDto
    effective_sources: TaxClassPeriodDto = Field(
        description="user | amfi | guess | kind: who decided each period's effective class."
    )
    classes: list[str] = Field(description="The classes a choice can take.")


class ChangedSaleDto(BaseModel):
    pan_id: str
    fy: str
    sell_event_id: int
    lot_id: int
    sell_date: str
    acq_date: str
    units: str
    gain: str = Field(description="Gain before saving this choice (with 31-Jan-2018 value where it applies).")
    after_gain: str = Field(description="Gain after saving this choice (with 31-Jan-2018 value where it applies).")
    before_class: str
    after_class: str
    before_term: str
    after_term: str
    before_section: str
    after_section: str
    before_tax_rate_pct: str | None = Field(description="None: taxed at slab rate.")
    after_tax_rate_pct: str | None = Field(description="None: taxed at slab rate.")


class ChangedYearDto(BaseModel):
    pan_id: str
    fy: str
    changed_sales: int
    estimated_tax_before: str = Field(
        description="Estimated 111A + 112A + 112 tax for this PAN and FY now. Excludes slab-rate gains."
    )
    estimated_tax_after: str
    slab_gain_before: str = Field(description="Short-term gain taxed at your slab rate, now.")
    slab_gain_after: str


class ClassPreviewResponse(BaseModel):
    """Which sales change if a choice is saved, and by how much. Nothing is saved by asking."""

    instrument_id: int
    sales: list[ChangedSaleDto]
    years: list[ChangedYearDto]
    unchanged_sales: int
    other_changed_sales: int = Field(
        default=0,
        description=(
            "Changed sales of other PANs when the preview is scoped to one PAN: a count only, with "
            "no figures or names. Saving still changes the class for the whole fund."
        ),
    )


class NpsAccountCreateRequest(BaseModel):
    pan: str = Field(description="Owner PAN, format ABCDE1234F.")
    pran: str = Field(description="PRAN: 12 letters or digits.")
    tier: str = Field(description="Tier I or Tier II (I / II).")


class NpsAccountDto(BaseModel):
    id: int
    owner_pan: str
    institution: str
    tier: str
    pran_masked: str
    locked: bool
    label: str


class NpsContributionRequest(BaseModel):
    pan: str
    save_key: str | None = Field(
        default=None,
        description="Random key for one form attempt; repeating the same key and content returns the same answer and adds nothing.",
    )
    account_id: SqliteId | None = None
    pran: str | None = None
    tier: str | None = None
    scheme_code: str
    pension_fund_manager: str
    asset_class: str | None = None
    name: str | None = None
    trade_date: str = Field(description="YYYY-MM-DD, not after today in IST.")
    quantity: str = Field(description="Units bought, plain decimal > 0.")
    price: str = Field(description="NAV per unit, plain decimal > 0.")
    amount: str | None = Field(default=None, description="Contribution total; derived from units x NAV when blank.")
    fees: str = "0"
    employee_amount: str | None = None
    employer_amount: str | None = None
    voluntary_amount: str | None = None


class NpsSchemeChangeRequest(BaseModel):
    pan: str
    save_key: str | None = Field(
        default=None,
        description="Random key for one form attempt; repeating the same key and content returns the same answer and adds nothing.",
    )
    account_id: SqliteId | None = None
    pran: str | None = None
    from_instrument_id: SqliteId
    trade_date: str = Field(description="YYYY-MM-DD, not after today in IST.")
    units_out: str = Field(
        description="Units that left the source scheme, plain decimal > 0."
    )
    units_in: str = Field(
        description="Units that arrived in the new scheme, plain decimal > 0."
    )
    to_scheme_code: str
    to_pension_fund_manager: str
    to_asset_class: str | None = None
    to_tier: str
    to_name: str | None = None
    confirm_shortfall: StrictBool = Field(
        default=False,
        description=(
            "True records the scheme change even when the source has too few units; the missing "
            "part arrives with an unknown cost. Without it the API refuses with HTTP 409."
        ),
    )


class NpsChargeRequest(BaseModel):
    pan: str
    save_key: str | None = Field(
        default=None,
        description="Random key for one form attempt; repeating the same key and content returns the same answer and adds nothing.",
    )
    account_id: SqliteId | None = None
    pran: str | None = None
    instrument_id: SqliteId
    trade_date: str = Field(description="YYYY-MM-DD, not after today in IST.")
    quantity: str = Field(description="Units cancelled by the charge, plain decimal > 0.")
    confirm_shortfall: StrictBool = Field(
        default=False,
        description=(
            "True records the charge even when it leaves later units short. Without it the API "
            "refuses with HTTP 409."
        ),
    )


class NpsNavRequest(BaseModel):
    as_of: str = Field(description="NAV date, YYYY-MM-DD, not after today in IST.")
    price: str = Field(description="NAV per unit, plain decimal > 0.")


class NpsNavFeedRequest(BaseModel):
    enabled: bool = Field(description="Turn the automatic Protean CRA NPS NAV download on or off.")


class NpsNavFeedResponse(BaseModel):
    enabled: bool


class NpsSummaryResponse(BaseModel):
    accounts: list[NpsAccountDto]
    holdings: list[HoldingDto]
    events: list[RecentEventDto]
    tax_note: str = "NPS tax isn't supported yet"
    nav_feed_enabled: bool = False
