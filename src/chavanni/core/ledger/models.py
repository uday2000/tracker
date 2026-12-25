"""Domain dataclasses for the Chavanni ledger, lots, holdings, and reconciliation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from functools import lru_cache
from typing import Any, NamedTuple

from chavanni.core.ledger.quality import (
    COST_UNKNOWN,
    DEMAT_LINK_UNVERIFIED,
    PROVIDENT_INVESTED_UNKNOWN,
    PURCHASE_DATE_UNKNOWN,
    UNMATCHED_DISPOSAL,
    left_out_note,
)
from chavanni.core.sgb import tranche_for_isin
from chavanni.core.tax.fund_class import is_fof_heading

ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")


def bonus_lot_id(action_id: int, account_id: int) -> int:
    """Stable lot id of the nil-cost bonus lot one action gave one account (issue #25)."""
    return -(action_id * 1_000_000 + account_id)

_FOF_RE = re.compile(r"\b(?:fof|fund\s+of\s+funds?|fund-of-funds?|feeder)\b", re.IGNORECASE)
_ETF_WORD_RE = re.compile(r"\b(?:etfs?|exchange\s+traded)\b", re.IGNORECASE)
_BEES_NAME_RE = re.compile(r"(?:\bbees\b|[a-z0-9]bees\b)", re.IGNORECASE)
# Depository statements can print a truncated ETF name without the word "ETF"
# ("MOTILAL OSWAL NASDAQ 100"), and the offline ISIN list may not know a newer fund.
# Only use an index/commodity name as a fallback when no ordinary-fund marker is present.
_PLAIN_ETF_INDEX_RE = re.compile(
    r"\b(?:nifty(?:\s*\d+)?|sensex(?:\s*\d+)?|nasdaq(?:\s*100)?|s&p\s*500|"
    r"msci\s+[a-z0-9+]+|hang\s+seng|bharat\s+bond|gold|silver|liquid|gilt|overnight)\b",
    re.IGNORECASE,
)
_PLAIN_FUND_WORD_RE = re.compile(
    r"\b(?:fund|funds|fof|scheme|plan|growth|idcw|dividend|regular|direct|"
    r"advantage|arbitrage|hybrid|savings|retirement|children|tax|index)\b",
    re.IGNORECASE,
)
_KNOWN_NSE_ETF_TICKERS: frozenset[str] = frozenset(
    {
        "MON100",
        "MOM100",
        "MAFANG",
        "MASPTOP50",
        "MOM50",
        "MOVALUE",
        "MOGSEC",
        "MONQ50",
        "MONIFTY500",
        "MOSMALL250",
        "MOMOMENTUM",
        "MODEFENCE",
        "ICICIB22",
        "HDFCNIFTY",
        "HDFCSENSEX",
        "HDFCNIFBAN",
        "HDFCNIF100",
        "HDFCNEXT50",
        "HDFCMID150",
        "HDFCSML250",
        "HDFCGOLD",
        "HDFCSILVER",
        "HDFCLIQUID",
        "UTINEXT50",
        "EBANK",
        "EGOLD",
        "ESILVER",
        "BHARAT22",
        "GOLDSHARE",
        "QGOLDHALF",
        "QNIFTY",
        "BSLNIFTY",
        "AXISNIFTY",
        "AXISGOLD",
        "AXISILVER",
        "KOTAKNIFTY",
        "KOTAKGOLD",
        "KOTAKNV20",
        "KOTAKPSUBK",
        "KOTAKIT",
        "KOTAKALPHA",
        "KOTAKMNC",
        "KOTAKLOVOL",
        "KOTAKSILV",
        "TATSILV",
        "TATAGOLD",
        "LIQUIDADD",
        "LIQUIDPLUS",
        "LIQUID1",
        "LIQUIDCASE",
        "GOLDCASE",
        "SILVERCASE",
        "TOP100CASE",
        "MID150CASE",
        "NIFTYCASE",
        "LICNMID100",
        "MANXT50",
        "MAHKTECH",
        "EVINDIA",
        "NIFTY50ADD",
        "SENSEXADD",
        "MIDQ50ADD",
        "NIFTYQLITY",
        "NV20",
        "NIFTY1",
        "BANKNIFTY1",
        "MAKEINDIA",
    }
)


def is_fund_isin(isin: str | None) -> bool:
    """Whether an ISIN is a mutual fund or ETF unit (INF...), not a company's share (INE...)."""
    return bool(isin) and str(isin).strip().upper().startswith("INF")


@lru_cache(maxsize=8192)
def is_etf_instrument(
    *,
    kind: str | None,
    name: str | None,
    ticker: str | None = None,
    category: str | None = None,
    sub_category: str | None = None,
    isin: str | None = None,
    allow_plain_index_name: bool = False,
) -> bool:
    """Return True if an instrument represents an Exchange Traded Fund (excluding FoFs).

    A broker's share segment also lists fund units. Their ISIN starts with INF, which no company
    share has, so such a row is a fund whatever its ticker.
    """
    if kind not in (None, "mutual_fund", "equity", "etf"):
        return False

    meta_text = f"{category or ''} {sub_category or ''} {name or ''}"
    # Feeder / Fund-of-Funds schemes often include the underlying ETF name ("Gold ETF FoF"), and
    # anything under an AMFI FoF heading is a mutual fund for tax even if an importer called it etf.
    if _FOF_RE.search(meta_text) or is_fof_heading(category, sub_category):
        return False
    if kind == "etf" or (kind == "equity" and is_fund_isin(isin)):
        return True

    if _ETF_WORD_RE.search(f"{category or ''} {sub_category or ''}"):
        return True
    if name and (_ETF_WORD_RE.search(name) or _BEES_NAME_RE.search(name)):
        return True
    if ticker:
        t = re.sub(r"(?:-EQ|-BE|\.NS|\.BO)$", "", ticker.strip().upper())
        if t in _KNOWN_NSE_ETF_TICKERS or t.endswith(("BEES", "ETF", "IETF")) or t.startswith(("SETF", "NETF", "EBBETF")):
            return True
    if (
        allow_plain_index_name
        and kind == "mutual_fund"
        and name
        and is_fund_isin(isin)
        and _PLAIN_ETF_INDEX_RE.search(name)
        and not _FOF_RE.search(name)
        and not _PLAIN_FUND_WORD_RE.search(name)
    ):
        return True
    return False


def classify_asset_label(
    kind: str,
    scheme_basis: str,
    *,
    name: str = "",
    category: str | None = None,
    sub_category: str | None = None,
    ticker: str | None = None,
    guessed: bool = False,
) -> str:
    """Map an instrument kind and tax basis to a human-readable asset allocation label.

    `guessed` is true when the tax class is a guess: a guess says only what is safe for tax, not what
    the fund holds, so it is never used to call a fund debt.
    """
    text = f"{category or ''} {sub_category or ''} {name} {ticker or ''}".lower()
    if kind in ("epf", "ppf"):
        return "Provident & Fixed (EPF/PPF)"
    if kind == "sgb":
        return "Gold & SGB"
    if kind == "etf":
        return "Gold & SGB" if ("gold" in text or "silver" in text) else "ETFs"
    if kind == "equity":
        return "Direct Stocks"
    if kind == "mutual_fund":
        if "gold" in text or "silver" in text:
            return "Gold & SGB"
        if scheme_basis == "equity_oriented":
            return "Equity Mutual Funds"
        if scheme_basis == "specified_mf" and not guessed:
            return "Debt & Liquid MFs"
        return "Hybrid & Other MFs"
    return "Other Assets"


@dataclass(frozen=True, slots=True)
class PanInfo:
    pan: str
    label: str
    is_primary: bool
    # Opaque URL-safe id (p<12 digits>); never the PAN.
    pan_id: str = ""


@dataclass(frozen=True, slots=True)
class Account:
    id: int
    kind: str  # mf_folio | demat | broker | fixed_income | manual
    institution: str
    external_id: str
    owner_pan: str | None
    holding_pattern: str
    owner_confirmed_at: str | None
    status: str
    superseded_by: int | None

    @property
    def display_label(self) -> str:
        """Label safe for screens, previews, logs and MCP."""
        from chavanni.core.account_labels import account_label

        return account_label(self.institution, self.external_id, self.kind)


def effective_instrument_kind(
    *,
    kind: str,
    isin: str | None = None,
    ticker: str | None = None,
    name: str | None = None,
    category: str | None = None,
    sub_category: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """The one effective kind of an instrument, from its stored kind and identifying fields."""
    if kind in ("equity", "etf", "mutual_fund", "custom") and tranche_for_isin(isin) is not None:
        return "sgb"
    if is_fof_heading(category, sub_category):
        return "mutual_fund"
    if isinstance(metadata, Mapping) and metadata.get("fund_of_funds") is True:
        return "mutual_fund"
    if is_etf_instrument(
        kind=kind,
        name=name,
        ticker=ticker,
        category=category,
        sub_category=sub_category,
        isin=isin,
    ):
        return "etf"
    if kind == "etf" or (kind == "equity" and is_fund_isin(isin)):
        # Listed units, but the name says fund of funds: it is a mutual fund.
        return "mutual_fund"
    return kind


_DEMAT_SECURITY_KINDS = frozenset({"equity", "etf", "sgb", "mutual_fund"})


def is_demat_security_kind(kind: str | None, isin: str | None = None) -> bool:
    """Whether an instrument kind takes the demat-security path (shares, ETFs, SGBs, MFs, bonds)."""
    k = str(kind or "").strip().lower()
    return k in _DEMAT_SECURITY_KINDS or (k == "custom" and bool(str(isin or "").strip()))


def is_demat_security(instrument: object) -> bool:
    """One rule for every share-kind check: custom assets with an ISIN are demat securities."""
    if instrument is None:
        return False
    if isinstance(instrument, str):
        return is_demat_security_kind(instrument)
    kind = isin = None
    if isinstance(instrument, dict):
        kind = instrument.get("kind")
        isin = instrument.get("isin")
    else:
        try:
            kind = instrument["kind"]  # sqlite3.Row
            isin = instrument["isin"]
        except (KeyError, IndexError, TypeError):
            kind = getattr(instrument, "kind", None)
            isin = getattr(instrument, "isin", None)
    return is_demat_security_kind(kind, isin)


@dataclass(frozen=True, slots=True)
class Instrument:
    id: int
    kind: str  # mutual_fund | equity | etf | sgb | epf | ppf | custom | benchmark
    isin: str | None
    amfi_code: str | None
    ticker: str | None
    exchange: str | None
    name: str
    amc: str | None
    category: str | None
    sub_category: str | None
    plan_type: str | None  # direct | regular | None
    option_type: str | None  # growth | idcw | None
    sector: str | None
    market_cap: str | None  # large | mid | small | None
    ter: Decimal | None
    currency: str
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def effective_kind(self) -> str:
        return effective_instrument_kind(
            kind=self.kind,
            isin=self.isin,
            ticker=self.ticker,
            name=self.name,
            category=self.category,
            sub_category=self.sub_category,
            metadata=self.metadata,
        )

    @property
    def bucket(self) -> str:
        ek = self.effective_kind
        if ek == "mutual_fund":
            return "mutual_funds"
        if ek in ("equity", "etf"):
            return "equity"
        return "fixed_gold"

    def matches_bucket(self, bucket: str | None) -> bool:
        """Match fine-grained asset filters or broad buckets."""
        if not bucket or bucket == "all":
            return True
        ek = self.effective_kind
        if bucket == "mutual_funds":
            return ek == "mutual_fund"
        if bucket == "stocks":
            return ek == "equity"
        if bucket == "etfs":
            return ek == "etf"
        if bucket == "equity":
            return ek in ("equity", "etf")
        if bucket == "fixed_gold":
            return ek not in ("mutual_fund", "equity", "etf")
        return self.bucket == bucket


@dataclass(frozen=True, slots=True)
class LedgerEvent:
    id: int
    event_type: str
    account_id: int
    instrument_id: int
    trade_date: date
    settle_date: date | None
    quantity: Decimal
    price: Decimal
    amount: Decimal
    fees: Decimal
    currency: str
    related_event_id: int | None
    source_kind: str
    import_file_id: int | None
    dedup_key: str
    occurrence_index: int
    detail: dict[str, Any]
    # Set on a statement opening balance when part of its balance is already explained at its date.
    # `quantity` is then the units actually added, `statement_units` the balance the statement says
    # and `statement_explained` the units already in the records at that date.
    statement_units: Decimal | None = None
    statement_explained: Decimal | None = None
    # Stored instrument id before any ISIN link was resolved for reading (issue #26).
    stored_instrument_id: int | None = None
    # The row's own date when it names a share that a merger or a split with a new ISIN had replaced
    # by then: `trade_date` is the day before that action, and the row comes last on it.
    printed_date: date | None = None


@dataclass(frozen=True, slots=True)
class CorporateAction:
    id: int
    instrument_id: int
    action_kind: str  # SPLIT | BONUS | DEMERGER | MERGER | ISIN_CHANGE
    ex_date: date
    record_date: date | None
    ratio_num: Decimal
    ratio_den: Decimal
    detail: dict[str, Any]
    source: str
    # The date a bonus was credited, when known. The bonus lot starts on it, else on `ex_date`.
    allotment_date: date | None = None
    # Resulting company of a merger or demerger (issue #26).
    new_instrument_id: int | None = None
    # Stored source/target ids before ISIN links were resolved for reading (issue #26).
    stored_instrument_id: int | None = None
    stored_new_instrument_id: int | None = None


@dataclass(frozen=True, slots=True)
class BonusEffect:
    """What one bonus did to one account (issue #25), recorded by the replay that applied it.

    `units_held` is what the account held before the ex-date; `exact_units` is that times the ratio.
    Shares and ETFs are credited whole, so `credited_units` is `exact_units` rounded down and
    `dropped_units` is the fraction left over (a company normally pays cash for it; the amount is
    not known and is not counted). Funds keep their fraction, so nothing is dropped.
    """

    action_id: int
    account_id: int
    instrument_id: int
    units_held: Decimal
    exact_units: Decimal
    credited_units: Decimal
    dropped_units: Decimal
    # The date the bonus lot starts: the allotment date when there is one, else the ex-date.
    credited_on: date
    credited_on_is_allotment_date: bool
    # Ignored bonus-stripping loss carried onto the bonus units while they are still due (#62).
    bonus_stripping_adjustment: Decimal = ZERO
    bonus_stripping_note: str | None = None
    # True when the bonus cost is unknown because an original sale's cost/date was unknown.
    bonus_stripping_cost_unknown: bool = False


@dataclass(frozen=True, slots=True)
class ShareActionEffect:
    """What one share merger or demerger did to one account (issue #26)."""

    action_id: int
    action_kind: str  # MERGER | DEMERGER
    account_id: int
    source_instrument_id: int
    new_instrument_id: int
    ex_date: date
    units_before: Decimal
    units_after: Decimal
    cost_before: Decimal
    cost_after: Decimal
    new_cost_total: Decimal = ZERO
    dropped_units: Decimal = ZERO
    fraction_note: str | None = None


@dataclass(frozen=True, slots=True)
class PricePoint:
    instrument_id: int
    as_of: date
    source: str
    price: Decimal
    prev_close: Decimal | None
    currency: str
    # An exchange SGB price whose accrued coupon could not be removed (details/coupon missing):
    # price is as published and its clean value is an estimate.
    sgb_price_estimated: bool = False


@dataclass(frozen=True, slots=True)
class SchemeClassRow:
    instrument_id: int
    effective_from: date
    effective_to: date | None
    basis: str  # equity_oriented | specified_mf | other
    source: str


@dataclass(frozen=True, slots=True)
class StatementSnapshot:
    id: int
    import_file_id: int
    account_id: int
    instrument_id: int
    as_of: date
    reported_units: Decimal
    reported_value: Decimal | None
    source_kind: str


@dataclass(frozen=True, slots=True)
class StatementAccountList:
    """One demat account a complete depository CAS listed for a statement date."""

    id: int
    import_file_id: int
    account_id: int
    as_of: date
    complete: bool
    source_kind: str


@dataclass(frozen=True, slots=True)
class ImportCoverage:
    """One statement file's coverage for one account, with its own and import dates."""

    source_kind: str
    account_id: int
    coverage_start: date | None
    coverage_end: date | None
    import_date: date | None
    import_file_id: int | None = None


@dataclass(frozen=True, slots=True)
class MfHoldingRow:
    scheme_id: int
    month: str
    holding_isin: str
    holding_name: str
    weight: Decimal  # 0..100 percentage
    asset_type: str
    sector: str | None
    market_cap: str | None
    is_hedged: bool
    source: str


@dataclass(slots=True)
class OpenLot:
    lot_id: int
    account_id: int
    instrument_id: int
    owner_pan: str | None
    acq_date: date
    event_type: str
    original_units: Decimal
    remaining_units: Decimal
    unit_cost: Decimal
    remaining_cost: Decimal
    remaining_fees: Decimal
    is_sgb_primary: bool = False
    is_epf_taxable: bool = False
    # See core/ledger/quality.py: False when the statement gave no real cost / purchase date.
    cost_known: bool = True
    acquired_known: bool = True
    quality_note: str | None = None
    # Trade date of the event that opened the lot (the statement or transfer date for an opening
    # balance whose purchase date is unknown).
    recorded_on: date | None = None
    # Date the lot is queued for FIFO selling: the credit date for TRANSFER_IN/SWITCH_IN_MERGER
    # lots (docs/tax-rules.md, Circular 768), otherwise as on main (`acq_date`).
    queue_date: date | None = None
    # The incoming row of the matched move that brought the lot to this account (issue #129).
    moved_in: int | None = None
    # Stable same-day FIFO tie-break from the source row, independent of import order/event ids.
    fifo_key: tuple[object, ...] = ()
    # Ex-date of the latest split or consolidation these units went through; `acq_date` stays the
    # original date. See docs/tax-rules.md#corporate-actions-and-transfers, decision 1 (#68).
    split_date: date | None = None
    # The bonus action that created this lot, when it is a bonus lot (#62).
    bonus_action_id: int | None = None
    # Fraction left out of a merger/demerger credit and the "cash not counted" note (issue #26).
    fraction_note: str | None = None
    # The statement bonus credit event that created this lot, when it came from a statement (#125).
    statement_bonus_credit_id: int | None = None
    # Bonus-stripping loss added to this lot's cost, and the "not verified" note (#62).
    # `remaining_cost` includes this adjustment (it is the tax cost); `paid_remaining_cost` is
    # what the person paid (nil for a bonus lot).
    bonus_stripping_adjustment: Decimal = ZERO
    bonus_stripping_note: str | None = None
    # 31-Jan-2018 value facts carried by this lot across a fund merger: when `fmv_2018_carried` is
    # True, `fmv_2018_per_unit` is this lot's own 31-Jan-2018 value per unit (None = missing), and
    # the instrument's nav_2018 row is not used. Transfers keep these fields unchanged.
    fmv_2018_per_unit: Decimal | None = None
    fmv_2018_carried: bool = False
    # Old fund whose 31-Jan-2018 value is used by a carried lot (None = this lot's instrument).
    fmv_2018_source_instrument_id: int | None = None
    # Event that opened the original lot (for cost_source across transfers/mergers), and the
    # tax rules that carried its cost/date (own-account transfer, scheme merger, gift/inheritance).
    origin_event_id: int | None = None
    transfer_rule_ids: tuple[str, ...] = ()
    # True when a charge carried unknown cost onto this otherwise-known lot; the lot's own event
    # has its cost and date, so editing that event would not fix this unknown (issue #138).
    # A held lot whose cost may depend on an unknown broker demat link (issue #154).
    link_note: str | None = None
    link_account_id: int | None = None

    @property
    def cost_with_fees(self) -> Decimal:
        """Remaining tax cost including fees (includes any bonus-stripping adjustment)."""
        return self.remaining_cost + self.remaining_fees

    @property
    def paid_remaining_cost(self) -> Decimal:
        """What was paid for the remaining units, without any bonus-stripping adjustment."""
        return self.remaining_cost - self.bonus_stripping_adjustment

    @property
    def paid_cost_with_fees(self) -> Decimal:
        """Paid cost basis including acquisition fees; never includes the tax adjustment."""
        return self.paid_remaining_cost + self.remaining_fees

    @property
    def paid_unit_cost(self) -> Decimal:
        if self.remaining_units <= ZERO:
            return ZERO
        return self.paid_remaining_cost / self.remaining_units

    @property
    def quality_reasons(self) -> tuple[str, ...]:
        out: list[str] = []
        if not self.cost_known:
            out.append(COST_UNKNOWN)
        if not self.acquired_known:
            out.append(PURCHASE_DATE_UNKNOWN)
        if self.link_note:
            out.append(DEMAT_LINK_UNVERIFIED)
        return tuple(out)

    def unrealized_gain(self, market_value: Decimal | None) -> Decimal | None:
        """Market value minus tax cost incl. fees; None without a price or a known cost."""
        if market_value is None or not self.cost_known:
            return None
        return market_value - self.cost_with_fees

    def paid_unrealized_gain(self, market_value: Decimal | None) -> Decimal | None:
        """Market value minus what was paid (no bonus-stripping adjustment)."""
        if market_value is None or not self.cost_known:
            return None
        return market_value - self.paid_cost_with_fees


@dataclass(frozen=True, slots=True)
class ClosedLotMatch:
    sell_event_id: int
    sell_event_type: str
    lot_id: int
    lot_event_type: str
    account_id: int
    instrument_id: int
    owner_pan: str | None
    acq_date: date
    sell_date: date
    units: Decimal
    cost_amount: Decimal
    allocated_acq_fees: Decimal
    sale_amount: Decimal
    allocated_sell_fees: Decimal
    stt: Decimal
    is_sgb_primary: bool
    cost_known: bool = True
    acquired_known: bool = True
    quality_note: str | None = None
    # False for a depository debit that was a market sale: the statement gives no sale price.
    sale_price_known: bool = True
    # The lot's split date when it was sold (see `OpenLot.split_date`).
    split_date: date | None = None
    # Bonus lot origin and bonus-stripping adjustments carried onto this match (#62).
    bonus_action_id: int | None = None
    lot_account_id: int | None = None
    bonus_stripping_adjustment: Decimal = ZERO
    bonus_stripping_loss_ignored: Decimal = ZERO
    bonus_stripping_unallocated_loss: Decimal = ZERO
    bonus_stripping_note: str | None = None
    # 31-Jan-2018 value facts of the closed lot (see OpenLot), original opening event and transfer rules.
    fmv_2018_per_unit: Decimal | None = None
    fmv_2018_carried: bool = False
    fmv_2018_source_instrument_id: int | None = None
    origin_event_id: int | None = None
    transfer_rule_ids: tuple[str, ...] = ()
    # The statement bonus credit this slice came from, when it is a statement bonus lot (#125).
    statement_bonus_credit_id: int | None = None
    # True when a statement bonus credit makes the rule possibly apply, keeping the loss figure
    # but marking it not settled (#125); the credit date is used only for the warning.
    bonus_stripping_pending: bool = False
    bonus_stripping_credit_date: date | None = None
    fifo_key: tuple[object, ...] = ()
    # True when unknown-date units in the pool may have been sold first (issue #129). The slice's
    # cost, date and term are then unknown. `order_source_event_id` is the row that brought the
    # undated units (also when they were sold themselves): the date is entered there.
    order_uncertain: bool = False
    order_source_event_id: int | None = None
    # A sale whose purchases may have come from another demat while a broker's demat link is
    # unknown (issue #154). The sale stays a counted row, marked "not verified".
    link_note: str | None = None
    link_account_id: int | None = None


@dataclass(frozen=True, slots=True)
class MatchedMove:
    """A matched own-account transfer or fund merger and its carried facts."""

    out_event_id: int
    in_event_id: int
    kind: str  # own_transfer | fund_merger
    out_date: date
    in_date: date
    out_instrument_id: int
    in_instrument_id: int
    out_units: Decimal
    in_units: Decimal
    cost_known: bool
    acquired_known: bool = False
    covered_units: Decimal = ZERO


@dataclass(frozen=True, slots=True)
class SpeculativeMatch:
    """Matched same-day buy and sell slices in one account (issue #16).

    See docs/tax-rules.md#intraday-speculative. The slices are speculative/intraday and never
    touch older lots; their amounts, fees and STT are split from the source fills without losing
    a paise.
    """

    buy_event_id: int
    sell_event_id: int
    account_id: int
    instrument_id: int
    owner_pan: str | None
    trade_date: date
    units: Decimal
    buy_amount: Decimal
    buy_fees: Decimal
    buy_stt: Decimal
    sale_amount: Decimal
    sale_fees: Decimal
    sale_stt: Decimal


class FyInterestSplit(NamedTuple):
    """One FY's EPF/PPF interest, split into its taxable and exempt parts.

    Named fields stop readers from unpacking the two amounts in the wrong order.
    """

    taxable: Decimal
    exempt: Decimal

    @property
    def total(self) -> Decimal:
        return self.taxable + self.exempt


@dataclass(slots=True)
class CashBalanceState:
    """Tracks EPF/PPF/manual valuation balance buckets."""

    account_id: int
    instrument_id: int
    owner_pan: str | None
    total_contributions: Decimal = ZERO
    total_withdrawals: Decimal = ZERO
    # What is still paid in after proportional withdrawals, for the gain shown (issue #138).
    # Contributions and withdrawals above keep their tax meaning; this never goes below zero.
    invested: Decimal = ZERO
    invested_known: bool = True
    exempt_interest: Decimal = ZERO
    taxable_interest: Decimal = ZERO
    # EPF interest whose taxable/exempt split cannot be known from the balance/composition on
    # record (no balance, unknown opening composition, or credited after a full withdrawal).
    # Its taxable part is never treated as 0 (issue #22 fix round).
    unknown_interest: Decimal = ZERO
    # A stated balance (VALUATION) is the balance on its day: this is how far the last stated
    # balance sits from the balance the rows add up to. Positive difference is explained by
    # interest entered later; it stays part of the balance for every later row.
    valuation_offset: Decimal = ZERO
    valuation_date: date | None = None
    valuation_note: str | None = None
    # Returns (XIRR/TWR) are unknown when a stated balance left money unplaced.
    returns_unknown: bool = False
    # A stated balance differed from the rows at its date.
    valuation_mismatch: bool = False
    # Withdrawal event ids that took out more than the balance on their date (issue #138).
    over_withdrawn_event_ids: set[int] = field(default_factory=set)
    fy_employee_contrib: dict[str, Decimal] = field(default_factory=dict)
    fy_interest: dict[str, FyInterestSplit] = field(default_factory=dict)
    # Per EPF INTEREST event: the exact taxable/exempt split computed when that credit accrued
    # (issue #22 note 1). The income report uses this rather than the year's average ratio.
    # Events absent here with a non-zero amount are unknown (not 0 taxable).
    epf_interest_splits: dict[int, FyInterestSplit] = field(default_factory=dict)
    epf_unknown_interest_events: set[int] = field(default_factory=set)
    # EPF contribution events for this person on/after 1 April 2021 with no employee_amount
    # recorded: the whole contribution is treated as the person's own (issue #22), and interest
    # in that year or later is marked estimated because the split is based on an estimate.
    epf_missing_employee_events: set[int] = field(default_factory=set)

    @property
    def net_invested(self) -> Decimal:
        """What the chart draws as invested: money in less money out when `invested` is unknown."""
        if self.invested_known:
            return self.invested
        return max(ZERO, self.total_contributions - self.total_withdrawals)

    @property
    def row_balance(self) -> Decimal:
        """What the contributions, withdrawals and interest rows add up to."""
        return (
            self.total_contributions
            - self.total_withdrawals
            + self.exempt_interest
            + self.taxable_interest
            + self.unknown_interest
        )

    @property
    def balance(self) -> Decimal:
        return self.row_balance + self.valuation_offset


@dataclass(slots=True)
class Ledger:
    as_of: date
    pans: dict[str, PanInfo]
    accounts: dict[int, Account]
    instruments: dict[int, Instrument]
    events: list[LedgerEvent]
    corporate_actions: dict[int, list[CorporateAction]]
    prices_by_inst: dict[int, list[PricePoint]]
    scheme_classes: dict[int, list[SchemeClassRow]]
    nav_2018: dict[int, Decimal]
    snapshots: list[StatementSnapshot]
    mf_holdings: dict[int, list[MfHoldingRow]]
    import_latest_dates: dict[str, date]
    import_coverage: list[ImportCoverage] = field(default_factory=list)
    statement_account_lists: list[StatementAccountList] = field(default_factory=list)
    # Where each 31-Jan-2018 value came from (user entry, exchange list, feed); aligned with nav_2018.
    nav_2018_source: dict[int, str] = field(default_factory=dict)
    # Derived read-only indexes (price date lists, events by instrument) built lazily.
    memo: dict[Any, Any] = field(default_factory=dict, repr=False, compare=False)
    # Full source rows for the partial remainders in events. Edits apply to the full row.
    settlement_remainders: dict[int, LedgerEvent] = field(default_factory=dict)
    # Rows that a merger or a split with a new ISIN moved to another day or left out of `events`
    # (`action_rows.py`), as they were before that, by id.
    moved_rows: dict[int, LedgerEvent] = field(default_factory=dict)
    # (account, new share, kind of action, units in the statement, units expected), for Reconcile.
    statement_action_records: tuple[tuple[int, int, str, Decimal, Decimal], ...] = ()
    # The person's own choice for a broker account (issue #154), broker -> demat id, or None for
    # a demat that isn't in Chavanni (the broker's own queue).
    account_links: dict[int, int | None] = field(default_factory=dict)
    # The person's chosen fund folio for one broker account and fund (issue #138),
    # (broker account id, instrument id) -> folio account id.
    folio_links: dict[tuple[int, int], int] = field(default_factory=dict)
    # The person's answer "these are separate units" for a (broker, fund) pair (issue #138).
    folio_separate: set[tuple[int, int]] = field(default_factory=set)
    # Stored skipped-conflict purchases from a fund folio that match a live broker purchase row:
    # (broker ledger event id, folio account id, canonical instrument id).
    skipped_folio_purchases: tuple[tuple[int, int, int], ...] = ()
    # Live broker or folio sale rows already paired by an import skip/replace with a hidden sale
    # row of the other account: (live event id, live account id, other account id, instrument id).
    # Replay must not pair these live rows with a visible row of the other side again (issue #191).
    paired_folio_sales: tuple[tuple[int, int, int | None, int], ...] = ()
    # Live source rows before depository settlement hid matched rows, by id, and the settlement
    # matches (row event id -> RowMatch). Kept as real fields so copies of the ledger that clear
    # `memo` still know which demat a broker's trades settled into.
    source_events: dict[int, LedgerEvent] = field(default_factory=dict)
    settlement_matches: dict[int, Any] = field(default_factory=dict)
    # ISIN link resolution and the active links (issue #26), also kept as fields so copies that
    # clear `memo` still follow linked shares.
    link_resolution: Any = None
    instrument_links: tuple[tuple[int, int, str], ...] = ()
    instrument_isins: dict[int, str | None] = field(default_factory=dict)
    fmv_2018_by_stored: dict[int, tuple[Decimal, str | None]] = field(default_factory=dict)

    @property
    def listed_events(self) -> list[LedgerEvent]:
        """Every row with the date, share and units of its file, for lists of transactions.

        An opening balance keeps the units worked out for it: what the statement adds to the rows.
        """
        if not self.moved_rows:
            return self.events
        left = dict(self.moved_rows)
        rows: list[LedgerEvent] = []
        for ev in self.events:
            printed = left.pop(ev.id, None)
            if printed is not None and ev.statement_units is not None:
                printed = replace(
                    printed,
                    quantity=ev.quantity,
                    statement_units=ev.statement_units,
                    statement_explained=ev.statement_explained,
                )
            rows.append(printed or ev)
        return sorted((*rows, *left.values()), key=lambda ev: (ev.trade_date, ev.id))


class UnmatchedDisposal(NamedTuple):
    """A disposal quantity that no earlier acquisition covered (issue #15).

    Positional order keeps `account_id, instrument_id, date, units` first for callers that
    snapshot or inspect them; `event_id`, `event_type`, `taxable` and `sale_price_known`
    identify the sale and whether it belongs in the tax year. `sale_amount`, `sell_fees`
    and `stt` are the conserved remainders of the fill after its earlier slices (issue #16),
    so an unmatched slice never recomputes them from the source event.
    """

    account_id: int
    instrument_id: int
    date: date
    units: Decimal
    event_id: int
    event_type: str
    taxable: bool
    sale_price_known: bool
    sale_amount: Decimal
    sell_fees: Decimal
    stt: Decimal


@dataclass(frozen=True, slots=True)
class UnmatchedSale:
    """A user-facing unmatched disposal/sale in the ledger scope (issue #15)."""

    event_id: int
    instrument_id: int
    instrument_name: str
    instrument_isin: str | None
    instrument_kind: str
    instrument_bucket: str
    account_id: int
    account_label: str
    sell_date: date
    units: Decimal
    event_type: str
    cause: str
    still_held: bool


@dataclass(slots=True)
class ReplayResult:
    open_lots: list[OpenLot]
    closed_matches: list[ClosedLotMatch]
    cash_balances: dict[tuple[int, int], CashBalanceState]
    units_by_acc_inst: dict[tuple[int, int], Decimal]
    unmatched_disposals: list[UnmatchedDisposal] = field(default_factory=list)
    # Same-day buy/sell slices matched as speculative/intraday (issue #16), outside FIFO lots.
    speculative_matches: list[SpeculativeMatch] = field(default_factory=list)
    # One entry per bonus applied to an account (issue #25).
    corporate_action_effects: list[BonusEffect] = field(default_factory=list)
    # One entry per share merger/demerger applied to an account (issue #26).
    share_action_effects: list[ShareActionEffect] = field(default_factory=list)
    # Statement credits of the new company explained by a merger/demerger action (#26).
    matched_statement_share_credits: dict[int, int] = field(default_factory=dict)
    statement_share_credit_linked_units: dict[int, Decimal] = field(default_factory=dict)
    statement_share_credit_remaining_units: dict[int, Decimal] = field(default_factory=dict)
    statement_share_credit_totals_by_action: dict[tuple[int, int], Decimal] = field(
        default_factory=dict
    )
    # Statement depository rows that are the record of a merger/demerger/split with a new ISIN
    # (old debit + new credit matching the action), not a sale or a second holding (issue #26).
    # Bonuses entitled by the cutoff whose allotment date is after it: not in any lot yet.
    pending_bonus_credits: list[BonusEffect] = field(default_factory=list)
    # Matched own-account transfers and fund mergers (issue #24).
    matched_moves: tuple[MatchedMove, ...] = ()
    # Statement bonus credit event id -> saved bonus action id chosen for it (#125).
    matched_statement_bonus_credits: dict[int, int] = field(default_factory=dict)
    # Event id -> units of that statement credit explained by the saved bonus action.
    statement_bonus_credit_linked_units: dict[int, Decimal] = field(default_factory=dict)
    # Event id -> units left as an unlinked statement bonus credit after rounding is dropped.
    statement_bonus_credit_remaining_units: dict[int, Decimal] = field(default_factory=dict)
    # (action id, account id) -> total statement credit units assigned to that bonus action.
    statement_bonus_credit_totals_by_action: dict[tuple[int, int], Decimal] = field(
        default_factory=dict
    )
    # sale event id -> (not verified note, broker account id) when a demat link is unknown (#154).
    link_notes: dict[int, tuple[str, int]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class HoldingSummary:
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
    ter: Decimal | None
    units: Decimal
    avg_cost: Decimal | None
    cost_basis: Decimal | None  # None when any open lot's cost is unknown
    latest_price: Decimal | None
    price_date: date | None
    price_source: str | None
    prev_close: Decimal | None
    market_value: Decimal | None
    day_change: Decimal | None
    day_change_pct: Decimal | None
    unrealized_gain: Decimal | None
    unrealized_gain_pct: Decimal | None
    xirr_pct: Decimal | None
    xirr_annualised: bool
    account_ids: tuple[int, ...]
    owner_pans: tuple[str, ...]
    scheme_basis: str
    cost_known: bool = True
    acquired_known: bool = True
    cost_unknown_units: Decimal = ZERO
    quality_note: str | None = None
    unmatched_sales: tuple[UnmatchedSale, ...] = ()
    # Who decided `scheme_basis`: user | amfi | guess | kind. A guess is "not verified".
    scheme_basis_source: str = "amfi"
    # Bonus shares entitled but not credited yet (issue #25): valued at today's price from the
    # ex-date, but never in open lots/lots/tax until the allotment date.
    pending_bonus_units: Decimal = ZERO
    pending_bonus_due_on: date | None = None
    pending_bonus_note: str | None = None
    # Why XIRR leaves this instrument out (reason codes; empty when it does not), issue #84.
    xirr_left_out_reasons: tuple[str, ...] = ()
    # Bonus-stripping adjustment on open lots (issue #62): paid cost stays in `cost_basis`,
    # while `tax_cost_basis`, `avg_cost` and `unrealized_gain` include the adjustment.
    bonus_stripping_adjustment: Decimal = ZERO
    tax_cost_basis: Decimal | None = None
    paid_avg_cost: Decimal | None = None
    paid_unrealized_gain: Decimal | None = None
    paid_unrealized_gain_pct: Decimal | None = None
    bonus_stripping_note: str | None = None
    # A held lot whose cost may depend on an unknown broker demat link (issue #154).
    demat_link_note: str | None = None
    demat_link_account_id: int | None = None

    @property
    def xirr_note(self) -> str | None:
        return left_out_note(self.xirr_left_out_reasons)

    @property
    def quality_reasons(self) -> tuple[str, ...]:
        out: list[str] = []
        if not self.cost_known:
            out.append(
                PROVIDENT_INVESTED_UNKNOWN if self.kind in ("epf", "ppf") else COST_UNKNOWN
            )
        if not self.acquired_known:
            out.append(PURCHASE_DATE_UNKNOWN)
        if self.unmatched_sales:
            out.append(UNMATCHED_DISPOSAL)
        if self.demat_link_note:
            out.append(DEMAT_LINK_UNVERIFIED)
        return tuple(out)


@dataclass(frozen=True, slots=True)
class ReconcileAccountPart:
    """One account's share of a Reconcile row: what the ledger holds there and what a statement says."""

    account_label: str
    computed_units: Decimal
    reported_units: Decimal | None  # None when this account has no statement of its own
    as_of: date | None = None  # this account's own statement date, when it has one


@dataclass(frozen=True, slots=True)
class ReconcileRow:
    account_id: int
    account_label: str
    owner_pan: str | None
    instrument_id: int
    instrument_name: str
    isin: str | None
    as_of: date
    source_kind: str
    reported_units: Decimal
    computed_units: Decimal
    diff_units: Decimal
    reported_value: Decimal | None
    status: str  # match | mismatch | can't compare
    # Demat and broker rows compare all of the PAN's demat accounts with the statements (issue #14), so
    # the same shares held as broker trades and as a depository credit cannot both look right.
    scope: str = "account"  # account | pan
    breakdown: tuple[ReconcileAccountPart, ...] = ()
    note: str = ""
