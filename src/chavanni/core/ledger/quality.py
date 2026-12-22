"""Whether a lot's cost and purchase date are known (issue #13).

A demat or summary CAS lists the units held and their market value, not what they cost or when
they were bought. A CDSL credit says units arrived, not what they cost. The importers still have to
store some amount and date on the event, so this module says which of those are facts:

- `cost_known`: the event's amount (plus fees) is what was paid for the units.
- `acquired_known`: the acquisition date (`original_acq_date` in the detail, else the trade date)
  is the real purchase date.

Statement importers write both flags into the event `detail` when a fact may be unknown. The user supplies the
real cost and date through the event edit (`PATCH /api/events/{id}`), which appends a reversal and a
corrected row with `cost_known` / `acquired_known` set.

Reason codes follow the names planned for the app-wide data-quality model (#17).
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

from chavanni.core.config import DEFAULT_STALENESS_DAYS
from chavanni.core.ledger.fmv_2018 import unverified_rule_note

COST_UNKNOWN = "cost_unknown"
PURCHASE_DATE_UNKNOWN = "purchase_date_unknown"
# A depository debit that says it was a market sale but gives no price (issue #14).
SALE_PRICE_UNKNOWN = "sale_price_unknown"
# A taxable sale larger than the units bought on or before its date (issue #15).
UNMATCHED_DISPOSAL = "unmatched_disposal"
# A merger or demerger whose other side is not counted in this view, or an old fund whose purchase
# is represented by the merger credit (#26).
CORPORATE_ACTION_SIDE = "corporate_action_side"
# A transfer out (not a fund merger) recorded with no amount, so what the units were worth is not
# known (issue #84).
DISPOSAL_VALUE_UNKNOWN = "disposal_value_unknown"
# Units are held but there is no current price, so their value and return cannot be worked out
# (issue #111).
PRICE_MISSING = "price_missing"
# An EPF or PPF account whose rows don't explain a withdrawal or stated balance: invested is
# unknown, not a cost the user can enter (the missing interest or stated balance fixes it).
PROVIDENT_INVESTED_UNKNOWN = "provident_invested_unknown"
# More than one matching of transfers between family members fits, so a return would be a guess.
GIFT_MATCH_AMBIGUOUS = "gift_match_ambiguous"
# The app has no tax rule for custom assets or bonds; each sale is left out, to be worked out by hand.
CUSTOM_ASSET_TAX_UNSUPPORTED = "custom_asset_tax_unsupported"
# A custom asset's latest price is from an earlier date than today.
CUSTOM_PRICE_OLD = "custom_price_old"

# Keys in `ledger_events.detail`.
COST_KNOWN_KEY = "cost_known"
ACQUIRED_KNOWN_KEY = "acquired_known"
ACQUIRED_ON_KEY = "original_acq_date"
# The CAS parser maps a BONUS transaction to a zero-amount BUY; this marks it as a bonus credit.
BONUS_CREDIT_KEY = "bonus_credit"
ENTERED_FOR_UNITS_KEY = "entered_for_units"
# Set when the user supplied a cost in an edit, so rows can show cost source "user-entered" (#23).
USER_ENTERED_COST_KEY = "cost_entered_by_user"
# Stable entry order of a custom asset stated value (VALUATION), kept across edits so editing a
# row does not move it to the end of its day.
CUSTOM_VALUE_ORDER_KEY = "custom_value_order"
CUSTOM_VALUE_ORDER_MAX = 1_000_000_000_000
_CUSTOM_VALUE_ORDER_RE = re.compile(r"^[0-9]+$")
STATEMENT_DETAIL_NUMBER_KEYS = ("statement_value", "statement_price")


def validated_custom_value_order(value: object) -> int:
    """Plain whole number in the archive's sensible range, or a plain ValueError."""
    message = (
        f"{CUSTOM_VALUE_ORDER_KEY} must be a plain whole number from 0 to "
        f"{CUSTOM_VALUE_ORDER_MAX}."
    )
    if isinstance(value, bool) or value is None:
        raise ValueError(message)
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and _CUSTOM_VALUE_ORDER_RE.fullmatch(value.strip()):
        text = value.strip()
        if len(text) > 13:
            raise ValueError(message)
        number = int(text)
    else:
        raise ValueError(message)
    if number < 0 or number > CUSTOM_VALUE_ORDER_MAX:
        raise ValueError(message)
    return number


_PLAIN_DETAIL_NUMBER_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$", re.ASCII)


def validated_detail_number(key: str, value: object) -> Decimal:
    """A strict plain non-negative ASCII decimal the engine reads from event detail."""
    message = f"{key} must be a plain non-negative number."
    if value == "":
        return _ZERO
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(message)
    if isinstance(value, str):
        if not _PLAIN_DETAIL_NUMBER_RE.fullmatch(value):
            raise ValueError(message)
        text = value
    else:
        if value < 0:
            raise ValueError(message)
        text = str(value)
    try:
        number = Decimal(text)
    except ArithmeticError:
        raise ValueError(message) from None
    if not number.is_finite() or number < _ZERO or number > Decimal("1e15"):
        raise ValueError(message)
    return number

OPENING_BALANCE_NOTE = (
    "Opening balance from a statement that lists units and value, not what was paid or when."
)
OPENING_PARTIAL_NOTE = (
    "Only the units not already in your records were added from this statement balance; "
    "their cost and purchase date are unknown."
)
# The sale may have used older units with an unknown purchase date (issue #129).
UNKNOWN_ORDER_NOTE = (
    "This sale may have used older units whose purchase date is missing. Enter that date and "
    "cost to see the gain."
)
UNKNOWN_ORDER_BEFORE_STATEMENT_NOTE = (
    "A statement shows units that your records don't explain, and this sale may have used "
    "them. If you bought them after this sale, enter that date. If you bought them before it, add "
    "the purchase as its own transaction."
)

_FOLIO_SEPARATOR_RE = re.compile(r"[\s/\-]+")
_UNNUMBERED_FOLIO_KEYS = frozenset({"", "SOAMF", "UNKNOWN"})
_DASH_TRANSLATION = str.maketrans(
    {
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2015": "-",
        "\u2212": "-",
        "\ufe58": "-",
        "\ufe63": "-",
        "\uff0d": "-",
    }
)


def normalize_dashes(text: str) -> str:
    """Count non-breaking hyphens and the other dash forms as an ASCII hyphen."""
    return str(text or "").translate(_DASH_TRANSLATION)


def normalize_folio_key(folio: str) -> str:
    """Compare folio numbers without spaces, slashes or dashes."""
    return _FOLIO_SEPARATOR_RE.sub("", normalize_dashes(folio)).upper()


def folio_parts(folio: str) -> tuple[str, str] | None:
    """(base, suffix) of a folio number; None when it has no number (SOA-MF/blank/unknown).

    Spaces and dashes are ignored, letters are upper-cased and leading zeros in both parts are
    dropped. Suffix ``0`` is treated like no suffix, so ``12345678/0`` is base 12345678 only.
    """
    raw = normalize_dashes(str(folio or ""))
    key = normalize_folio_key(raw)
    if key in _UNNUMBERED_FOLIO_KEYS or key.startswith("SOAMF"):
        return None
    compact = re.sub(r"\s+", "", raw.upper())
    if "/" in compact:
        base_raw, suffix_raw = compact.split("/", 1)
    else:
        base_raw, suffix_raw = compact, ""
    base = re.sub(r"[^A-Z0-9]", "", base_raw).lstrip("0")
    suffix = re.sub(r"[^A-Z0-9]", "", suffix_raw).lstrip("0")
    if not base:
        base = base_raw.strip() or "0"
    return base, suffix


def is_unnumbered_folio(folio: str) -> bool:
    """True for a balance/folder with no folio number (the parser uses SOA-MF)."""
    return folio_parts(folio) is None


def folio_covers(less: str, more: str) -> bool:
    """Whether the folio number `less` covers the more exact `more` of the same person/scheme."""
    lp = folio_parts(less)
    mp = folio_parts(more)
    if lp is None:
        return True
    if mp is None:
        return False
    if lp[1] == "":
        return lp[0] == mp[0]
    return lp == mp


def folio_exactness(folio: str) -> int:
    """0 no number, 1 number without suffix, 2 full number with suffix."""
    parts = folio_parts(folio)
    if parts is None:
        return 0
    return 1 if parts[1] == "" else 2


_DEMAT_ID_JUNK_RE = re.compile(r"[^A-Za-z0-9]+")


def normalize_demat_id(value: str) -> str:
    """Compare demat/depository account numbers without dashes, spaces or letter case."""
    return _DEMAT_ID_JUNK_RE.sub("", normalize_dashes(str(value or ""))).upper()


def plain_units(value: Decimal) -> str:
    if value == Decimal("0"):
        return "0"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def statement_display_amount(
    statement_units: Decimal | None, added_units: Decimal, amount: Decimal
) -> Decimal:
    """The statement amount for the units actually added (zero when the balance adds nothing).

    A statement balance event stores the statement's full amount and Q units, while replay stores
    the added units in `quantity`. Screens show the amount for those added units.
    """
    if statement_units is None or statement_units <= Decimal("0"):
        return amount
    added = abs(added_units)
    if added >= statement_units:
        return amount
    return amount * added / statement_units


def statement_balance_note(statement_units: Decimal, explained: Decimal) -> str | None:
    """The note shown where a statement balance event is listed (only when some was already known)."""
    if explained <= Decimal("0"):
        return None
    return (
        f"Statement says {plain_units(statement_units)} units, "
        f"{plain_units(explained)} already in your records."
    )


def _inr_text(value: Decimal) -> str:
    text = f"{abs(value):,.2f}"
    return text[:-3] if text.endswith(".00") else text


def entered_units_mismatch_note(
    amount: Decimal, entered_units: Decimal, added_units: Decimal
) -> str:
    """Plain note when a user-entered cost was for a different number of units than the balance adds."""
    money = _inr_text(amount)
    entered = plain_units(entered_units)
    added = plain_units(added_units)
    if added_units < entered_units:
        gone = plain_units(entered_units - added_units)
        return (
            f"You entered ₹{money} for {entered} units, and {gone} of them are now in your "
            f"other records. Enter the cost of the other {added}."
        )
    more = plain_units(added_units - entered_units)
    return (
        f"You entered ₹{money} for {entered} units, and the balance now adds {added} units "
        f"({more} more). Enter the cost of the {added} units."
    )
TRANSFER_NOTE = "Units transferred in: the statement does not say what they cost or when they were bought."
MERGER_NOTE = "Fund merger units: the outgoing scheme could not be linked, so the cost and purchase date are unknown."
USER_NOTE = "Cost or purchase date entered by you."
UNMATCHED_SALE_NOTE = (
    "No earlier purchase on record — an earlier statement may be missing."
)

# Why an instrument is left out of XIRR (and, for the disposal reasons, TWR), in the words shown to
# the user (issue #84). The rule itself is `returns_left_out()` in core/analytics/returns.py.
RETURN_LEFT_OUT_LABELS = {
    COST_UNKNOWN: "an acquisition has no known cost",
    PURCHASE_DATE_UNKNOWN: "an acquisition has no known purchase date",
    SALE_PRICE_UNKNOWN: "a sale has no known price",
    DISPOSAL_VALUE_UNKNOWN: "a transfer out has no known value",
    PRICE_MISSING: "a holding has no known price",
    UNMATCHED_DISPOSAL: "a sale has no matching earlier purchase",
    CORPORATE_ACTION_SIDE: "a merger, demerger or ISIN change is counted on one side only",
    PROVIDENT_INVESTED_UNKNOWN: "a provident fund stated balance does not match its rows",
    GIFT_MATCH_AMBIGUOUS: "a transfer between family members could not be matched clearly",
}
# Reasons that also leave an instrument out of TWR: the units left without a value, or with no
# purchase behind them. An unknown cost is not one: TWR values those units at market.
TWR_LEFT_OUT_REASONS = frozenset(
    {
        SALE_PRICE_UNKNOWN,
        DISPOSAL_VALUE_UNKNOWN,
        PRICE_MISSING,
        UNMATCHED_DISPOSAL,
        CORPORATE_ACTION_SIDE,
        PROVIDENT_INVESTED_UNKNOWN,
        GIFT_MATCH_AMBIGUOUS,
    }
)

def left_out_note(reasons: Collection[str]) -> str | None:
    """The sentence shown when an instrument's return is left out, or None when it is not."""
    labels = [RETURN_LEFT_OUT_LABELS[code] for code in RETURN_LEFT_OUT_LABELS if code in reasons]
    return f"Left out of returns: {'; '.join(labels)}." if labels else None


_BONUS_RE = re.compile(r"\bbonus\b", re.IGNORECASE)
_OPENING_MARKERS = ("demat_opening_balance", "opening_balance_only", "summary_cas")


@dataclass(frozen=True, slots=True)
class AcquisitionFacts:
    """What is known about one acquisition. `note` explains an unknown in plain words."""

    cost_known: bool = True
    acquired_known: bool = True
    note: str | None = None

    @property
    def complete(self) -> bool:
        return self.cost_known and self.acquired_known

    @property
    def reasons(self) -> tuple[str, ...]:
        out: list[str] = []
        if not self.cost_known:
            out.append(COST_UNKNOWN)
        if not self.acquired_known:
            out.append(PURCHASE_DATE_UNKNOWN)
        return tuple(out)


KNOWN = AcquisitionFacts()
_ZERO = Decimal("0")

OPENING_BONUS_UNVERIFIED_NOTE = (
    "A bonus falls between the purchase date and the statement, so some of these units "
    "may be bonus units."
)


def is_opening_balance(detail: Mapping[str, object]) -> bool:
    return any(bool(detail.get(k)) for k in _OPENING_MARKERS)


# Words that say the units moved in another way, so "bonus" next to them is part of a name.
_OTHER_MOVEMENT_RE = re.compile(
    r"\b(?:off\s*market|off\s*mk?t|market (?:purchase|sale|buy|sell|trade)|inter depository"
    r"|\bidt\b|transfer|gift|pledge|transmission|clearing|pay ?in|pay ?out)\b"
)
_CORPORATE_ACTION_RE = re.compile(r"\b(?:corporate action|ca)\b")
# "Bonus Ltd" is a company, "Bonus Issue" or "Bonus (1:1)" is not.
_BONUS_WORD_RE = re.compile(r"\bbonus\b(?! (?:ltd|limited|pvt|private|inc|llp|plc)\b)")


def is_bonus_credit(detail: Mapping[str, object]) -> bool:
    """A statement credit whose own narration says it is a bonus issue (cost is nil by law).

    A CAS BONUS row is marked by the parser. Depositories word the others in many ways ("Bonus
    Issue", "BONUS CR", "CA/Bonus/123", "Bonus (1:1)"), so any "bonus" counts, unless it is part of
    a company's name or the narration says the units moved in another way.
    """
    if detail.get(BONUS_CREDIT_KEY) is True:
        return True
    raw = detail.get("narration") or detail.get("description") or ""
    if not raw:
        return False
    text = " ".join(re.findall(r"[a-z0-9]+", str(raw).lower()))
    if not _BONUS_WORD_RE.search(text):
        return False
    return bool(_CORPORATE_ACTION_RE.search(text)) or not _OTHER_MOVEMENT_RE.search(text)


SEGREGATION_COST_NOTE = (
    "Not verified: part of this fund's cost belongs to the segregated portfolio units; the cost "
    "has not been reduced by their NAV share because splitting by NAV is not done yet."
)
SEGREGATION_COST_UNVERIFIED = "segregation_cost_unverified"
SEGREGATION_COST_RULE_ID = "segregated_cost_not_split"

_SEGREGATED_PORTFOLIO_RE = re.compile(
    r"\bsegregated\s+portfolio(?:\s+(?:[0-9]+|[ivx]+))?\b", re.IGNORECASE
)
_FUND_NAME_KEY_RE = re.compile(r"[^a-z0-9]+")


def segregation_fund_key(name: str | None) -> str:
    """The main fund's name with any 'Segregated Portfolio N' wording removed."""
    text = _SEGREGATED_PORTFOLIO_RE.sub(" ", str(name or ""))
    return " ".join(_FUND_NAME_KEY_RE.sub(" ", text.lower()).split())


def segregation_parent_instrument(ledger, ev) -> int | None:
    """The original fund instrument for a SEGREGATION row in the same account, when certain."""
    inst = ledger.instruments.get(ev.instrument_id)
    if inst is None:
        return None
    key = segregation_fund_key(inst.name)
    from chavanni.core.ledger.engine import ACQUISITION_EVENTS

    in_account = [
        e
        for e in ledger.events
        if e.account_id == ev.account_id
        and e.trade_date <= ev.trade_date
        and e.event_type in ACQUISITION_EVENTS
        and e.instrument_id in ledger.instruments
    ]
    candidates: set[int] = set()
    if key:
        for e in in_account:
            if e.instrument_id == ev.instrument_id:
                continue
            other = ledger.instruments[e.instrument_id]
            if segregation_fund_key(other.name) == key:
                candidates.add(e.instrument_id)
    if not candidates:
        # A folio holding exactly one other fund is the original fund.
        others = {
            e.instrument_id
            for e in in_account
            if e.instrument_id != ev.instrument_id
            and ledger.instruments[e.instrument_id].kind in ("mutual_fund", "etf")
        }
        if len(others) == 1:
            candidates = others
    return next(iter(candidates)) if len(candidates) == 1 else None


def segregation_inherited_date(ledger, ev) -> date | None:
    """The original units' single purchase date for a SEGREGATION row, when it can be told."""
    parent = segregation_parent_instrument(ledger, ev)
    if parent is None:
        return None
    from chavanni.core.ledger.engine import (
        ACQUISITION_EVENTS,
        acquisition_date,
        event_facts,
        statement_balance_adds_nothing,
    )

    dates: set[date] = set()
    for e in ledger.events:
        if (
            e.account_id != ev.account_id
            or e.instrument_id != parent
            or e.trade_date > ev.trade_date
            or e.event_type not in ACQUISITION_EVENTS
            or e.event_type == "SEGREGATION"
        ):
            continue
        if statement_balance_adds_nothing(e):
            continue
        if not event_facts(ledger, e).acquired_known:
            return None
        dates.add(acquisition_date(e))
    if len(dates) == 1:
        return next(iter(dates))
    return None


def acquisition_facts(
    event_type: str,
    detail: Mapping[str, object],
    amount: Decimal,
    fees: Decimal,
) -> AcquisitionFacts:
    """Read acquisition flags; an unmatched transfer or merger is unknown unless entered/flagged.

    A statement's transfer credit gives a date and sometimes an amount, but those are not the
    original purchase date or the previous owner's cost (#13, #24). Only explicit flags or an
    explicit original acquisition date with a real cost make it known; a bonus credit is known nil.
    A zero or missing amount means cost unknown for every acquisition that really costs money
    (#165), unless the row explicitly says cost_known true (the user entered a zero cost).
    """
    bonus = is_bonus_credit(detail)
    transfer_like = event_type in ("TRANSFER_IN", "SWITCH_IN_MERGER") and not bonus
    zero_amount = amount <= _ZERO
    if transfer_like:
        has_original_date = bool(detail.get(ACQUIRED_ON_KEY))
        default_cost = has_original_date and not zero_amount
        default_acquired = has_original_date
    elif event_type == "SEGREGATION" and not bonus:
        default_cost = not zero_amount
        # The purchase date belongs to the original units; without the original fund/date it
        # is unknown, never the segregation date.
        default_acquired = bool(detail.get(ACQUIRED_ON_KEY))
    else:
        # A purchase nobody priced is not a known zero cost unless it is a bonus (nil by law).
        default_cost = not (zero_amount and not bonus)
        default_acquired = True
    cost_known = detail.get(COST_KNOWN_KEY, default_cost) is not False
    acquired_known = detail.get(ACQUIRED_KNOWN_KEY, default_acquired) is not False
    if cost_known and acquired_known:
        return KNOWN
    note = None
    if event_type == "OPENING_LOT" and is_opening_balance(detail):
        note = OPENING_BALANCE_NOTE
    elif event_type == "SWITCH_IN_MERGER":
        note = MERGER_NOTE
    elif event_type == "SEGREGATION":
        note = SEGREGATION_COST_NOTE
    elif event_type == "TRANSFER_IN" and (
        (zero_amount and not bonus)
        or detail.get("cdsl_depository_txn")
        or detail.get("transfer_reason")
    ):
        note = TRANSFER_NOTE
    elif event_type == "TRANSFER_IN":
        note = TRANSFER_NOTE
    return AcquisitionFacts(cost_known=cost_known, acquired_known=acquired_known, note=note)

# ----------------------------------------------------------------------------------------------
# App-wide data-quality model (issue #17).
#
# One definition of the four states, every reason code, their order (worst wins), which figure
# takes which reason, and the words shown in the web UI, API and MCP. Callers pass the facts they
# already have; nothing else decides a state or invents a label.
# ----------------------------------------------------------------------------------------------

EXACT = "exact"
ESTIMATED = "estimated"
UNKNOWN = "unknown"
INCOMPLETE = "incomplete"

# The four states in the order used in the API documentation. "Worst" for a total is the highest
# severity: exact < estimated < incomplete < unknown.
STATES = (EXACT, ESTIMATED, UNKNOWN, INCOMPLETE)
STATE_LABELS = {
    EXACT: "Exact",
    ESTIMATED: "Estimated",
    UNKNOWN: "Unknown",
    INCOMPLETE: "Incomplete",
}
STATE_SEVERITY = {
    EXACT: 0,
    ESTIMATED: 1,
    INCOMPLETE: 2,
    UNKNOWN: 3,
}

# Reason codes added by the data-quality model (#17) and the issues that feed them.
#   - `price_missing` / `price_stale`: holding has no price / an old price (issue #111, #20).
#   - `classification_guessed`: a fund's tax class is a guess (issue #21 / PR #117).
#   - `fmv_2018_missing`: a pre-1-Feb-2018 lot has no 31-Jan-2018 value (issue #24).
#   - `units_mismatch`: a statement balance differs from the ledger (issue #14/#15).
PRICE_STALE = "price_stale"
CLASSIFICATION_GUESSED = "classification_guessed"
FMV_2018_MISSING = "fmv_2018_missing"
UNITS_MISMATCH = "units_mismatch"
# A term or tax reading the docs mark "not verified" (split shares, SGB term, ...).
HOLDING_PERIOD_UNVERIFIED = "holding_period_unverified"
# A sale whose purchases may come from another demat while a broker's demat link is unknown (#154).
DEMAT_LINK_UNVERIFIED = "demat_link_unverified"
# A broker/demat holding and a fund folio of the same fund may be the same units (#138).
POSSIBLE_DOUBLE_COUNT = "possible_double_count"
# An SGB redemption whose maturity/issue date is not recorded, so exemption cannot be decided.
SGB_MATURITY_UNKNOWN = "sgb_maturity_unknown"
# A tax rule the app does not compute (for example indexation before 23 July 2024) (#23).
TAX_RULE_UNSUPPORTED = "tax_rule_unsupported"
# Look-through coverage gaps (issue #19). A covered fund counts at full market value, split into
# its disclosed company shares and its "not in shares" (cash/debt) part; everything else is listed
# as uncovered with one of these reasons. `price_missing` above is used for an unpriced holding.
NO_DISCLOSURE = "no_disclosure"
DISCLOSURE_STALE = "disclosure_stale"
DISCLOSURE_INVALID = "disclosure_invalid"
NOT_EQUITY = "not_equity"
UNKNOWN_CLASS = "unknown_class"
PARTIAL_DISCLOSURE = "partial_disclosure"
# An EPF contribution with no employee/employer split: the whole amount is treated as the person's
# own contribution (which does not understate tax), and the interest split is marked estimated
# (issue #22).
EPF_EMPLOYEE_AMOUNT_MISSING = "epf_employee_amount_missing"
# An EPF interest credit with no recorded tax-year split: the report says unknown rather than
# guessing from the account's lifetime taxable ratio (issue #22/#63).
EPF_SPLIT_UNKNOWN = "epf_split_unknown"
# An ignored bonus-stripping loss changes this gain or tax cost (issue #62).
BONUS_STRIPPING = "bonus_stripping"
# An SGB exchange price could not be cleaned because the coupon or issue details are missing.
SGB_PRICE_ESTIMATED = "sgb_price_estimated"


@dataclass(frozen=True, slots=True)
class ReasonSpec:
    code: str
    label: str
    explanation: str
    state: str
    link_path: str | None
    link_label: str | None


# Display/order of reason codes: worst states first, then the established #13/#14/#15 order.
# A link is only present where the app can actually fix that problem. When there is no control,
# the explanation says in plain words what helps instead.
_REASON_SPECS: dict[str, ReasonSpec] = {
    COST_UNKNOWN: ReasonSpec(
        COST_UNKNOWN,
        "Cost unknown",
        "Enter the cost and purchase date in Holdings.",
        UNKNOWN,
        "/holdings",
        "Enter cost & date",
    ),
    PURCHASE_DATE_UNKNOWN: ReasonSpec(
        PURCHASE_DATE_UNKNOWN,
        "Purchase date unknown",
        "Enter the purchase date in Holdings.",
        UNKNOWN,
        "/holdings",
        "Enter purchase date",
    ),
    SALE_PRICE_UNKNOWN: ReasonSpec(
        SALE_PRICE_UNKNOWN,
        "Sale price unknown",
        "No sale price on the depository statement. Import the broker's tradebook.",
        UNKNOWN,
        "/inbox",
        "Import tradebook",
    ),
    DISPOSAL_VALUE_UNKNOWN: ReasonSpec(
        DISPOSAL_VALUE_UNKNOWN,
        "Transfer value unknown",
        "A transfer out has no amount. Edit it in the holding's transactions.",
        UNKNOWN,
        "/holdings",
        "Edit transfer amount",
    ),
    PRICE_MISSING: ReasonSpec(
        PRICE_MISSING,
        "Price missing",
        "No price stored. Run the price sync, or add a price to a manual holding.",
        UNKNOWN,
        "/inbox?tab=jobs",
        "Open Auto-sync & backups",
    ),
    CUSTOM_ASSET_TAX_UNSUPPORTED: ReasonSpec(
        CUSTOM_ASSET_TAX_UNSUPPORTED,
        "Work this out by hand",
        "No checked tax rule for custom assets or bonds. Left out of totals; work out the tax by hand.",
        UNKNOWN,
        None,
        None,
    ),
    CUSTOM_PRICE_OLD: ReasonSpec(
        CUSTOM_PRICE_OLD,
        "Price not from today",
        "Price is from an earlier date. Enter a newer buy, sale or stated value.",
        ESTIMATED,
        None,
        None,
    ),
    UNMATCHED_DISPOSAL: ReasonSpec(
        UNMATCHED_DISPOSAL,
        "No matching purchase",
        "No earlier purchase on record. Import an earlier statement or add the purchase in Holdings.",
        INCOMPLETE,
        "/holdings",
        "Add earlier purchase",
    ),
    CORPORATE_ACTION_SIDE: ReasonSpec(
        CORPORATE_ACTION_SIDE,
        "Merger or demerger side not counted",
        "A merger or demerger needs both sides in the same view to work out returns.",
        UNKNOWN,
        None,
        None,
    ),
    FMV_2018_MISSING: ReasonSpec(
        FMV_2018_MISSING,
        "31 Jan 2018 value missing",
        "No 31-Jan-2018 value for these pre-2018 units. Enter the value from Holdings.",
        INCOMPLETE,
        "/holdings?fmv=1",
        "Enter 31 Jan 2018 value",
    ),
    POSSIBLE_DOUBLE_COUNT: ReasonSpec(
        POSSIBLE_DOUBLE_COUNT,
        "May be counted twice",
        "Broker and folio records may be counted twice if they hold the same units. Link the broker to the folio in Settings.",
        INCOMPLETE,
        None,
        None,
    ),
    UNITS_MISMATCH: ReasonSpec(
        UNITS_MISMATCH,
        "Units mismatch",
        "Statement units differ from the ledger. Reconcile the missing trade or opening lot.",
        INCOMPLETE,
        "/reconcile",
        "Inspect in Reconcile",
    ),
    PRICE_STALE: ReasonSpec(
        PRICE_STALE,
        "Price is old",
        "Price is older than the limit. Run the price sync.",
        ESTIMATED,
        "/inbox?tab=jobs",
        "Open Auto-sync & backups",
    ),
    CLASSIFICATION_GUESSED: ReasonSpec(
        CLASSIFICATION_GUESSED,
        "Tax class guessed",
        "Fund tax class is a guess. Sync the fund list or set the class in Holdings.",
        ESTIMATED,
        "/holdings",
        "Set tax class",
    ),
    HOLDING_PERIOD_UNVERIFIED: ReasonSpec(
        HOLDING_PERIOD_UNVERIFIED,
        "Tax reading not verified",
        "Not verified: holding period or 31-Jan-2018 value uses an unsettled reading (split shares, dual-listed shares). Treat tax as an estimate.",
        ESTIMATED,
        None,
        None,
    ),
    DEMAT_LINK_UNVERIFIED: ReasonSpec(
        DEMAT_LINK_UNVERIFIED,
        "Demat link not known",
        "Broker's demat is not known; a sale may have used shares from another demat. Choose it in Settings.",
        ESTIMATED,
        "/settings?tab=family",
        "Choose the demat",
    ),
    SGB_MATURITY_UNKNOWN: ReasonSpec(
        SGB_MATURITY_UNKNOWN,
        "SGB issue or maturity date unknown",
        "Issue or maturity date is missing, so redemption exemption cannot be checked. Enter the dates on the holding.",
        UNKNOWN,
        "/holdings",
        "Enter SGB details",
    ),
    TAX_RULE_UNSUPPORTED: ReasonSpec(
        TAX_RULE_UNSUPPORTED,
        "Tax rule not supported",
        "This tax rule isn't computed (for example indexation before 23 Jul 2024). Treat tax as an estimate.",
        ESTIMATED,
        None,
        None,
    ),
    NO_DISCLOSURE: ReasonSpec(
        NO_DISCLOSURE,
        "No portfolio disclosure",
        "No monthly disclosure loaded. Sync MF holdings from Imports; value stays uncovered.",
        INCOMPLETE,
        "/inbox?tab=jobs&job=sync-mf-portfolios",
        "Sync MF holdings",
    ),
    DISCLOSURE_STALE: ReasonSpec(
        DISCLOSURE_STALE,
        "Disclosure too old",
        "Disclosure is older than the limit. Sync MF holdings from Imports.",
        INCOMPLETE,
        "/inbox?tab=jobs&job=sync-mf-portfolios",
        "Sync MF holdings",
    ),
    DISCLOSURE_INVALID: ReasonSpec(
        DISCLOSURE_INVALID,
        "Disclosure can't be trusted",
        "Disclosure weights exceed 100%, so its value is left out of coverage.",
        INCOMPLETE,
        None,
        None,
    ),
    NOT_EQUITY: ReasonSpec(
        NOT_EQUITY,
        "Not equity",
        "Not a company share or equity fund (gold, debt, REIT/InvIT or bond); not counted as company equity.",
        INCOMPLETE,
        None,
        None,
    ),
    PARTIAL_DISCLOSURE: ReasonSpec(
        PARTIAL_DISCLOSURE,
        "Partial disclosure",
        "Disclosure covers only part of this fund; the unlisted part is left out of covered value.",
        INCOMPLETE,
        "/inbox?tab=jobs&job=sync-mf-portfolios",
        "Sync MF holdings",
    ),
    UNKNOWN_CLASS: ReasonSpec(
        UNKNOWN_CLASS,
        "Fund class unknown",
        "Fund class is unknown, so it isn't counted as equity. Sync the fund list or set the class.",
        INCOMPLETE,
        "/holdings",
        "Set fund class",
    ),
    EPF_EMPLOYEE_AMOUNT_MISSING: ReasonSpec(
        EPF_EMPLOYEE_AMOUNT_MISSING,
        "EPF employee amount missing",
        "Employee share unknown; the whole contribution is treated as the employee's. Edit it to enter the split.",
        ESTIMATED,
        "/holdings",
        "Edit EPF contribution",
    ),
    EPF_SPLIT_UNKNOWN: ReasonSpec(
        EPF_SPLIT_UNKNOWN,
        "EPF interest split unknown",
        "No tax-year split is recorded for this EPF interest credit, so the taxable and exempt "
        "amounts cannot be worked out without guessing. Check the EPF account's transactions and "
        "its statement.",
        UNKNOWN,
        "/holdings",
        "Open EPF holding",
    ),
    PROVIDENT_INVESTED_UNKNOWN: ReasonSpec(
        PROVIDENT_INVESTED_UNKNOWN,
        "Invested unknown",
        "A withdrawal was more than the recorded contributions and interest, or a stated balance "
        "does not match them, so what was paid in cannot be split. Enter the missing interest or "
        "correct the stated balance from Holdings.",
        UNKNOWN,
        "/holdings",
        "Open holding",
    ),
    GIFT_MATCH_AMBIGUOUS: ReasonSpec(
        GIFT_MATCH_AMBIGUOUS,
        "Gift match unclear",
        "Transfers between family members could not be matched clearly, so the return cannot be "
        "worked out without guessing which units stayed in the family. Check the transfer dates "
        "and units from Holdings.",
        UNKNOWN,
        "/holdings",
        "Open holding",
    ),
    BONUS_STRIPPING: ReasonSpec(
        BONUS_STRIPPING,
        "Bonus stripping",
        "The bonus-stripping rule ignores a loss on the original units and adds it to the cost of the "
        "bonus units. For a bonus credit from a statement with no saved bonus action, the rule may "
        "apply and the loss shown is not settled until the bonus is saved with its record date. How it "
        "applies here rests on readings the docs mark not verified, so treat the gain and tax as an "
        "estimate.",
        ESTIMATED,
        None,
        None,
    ),
    SGB_PRICE_ESTIMATED: ReasonSpec(
        SGB_PRICE_ESTIMATED,
        "SGB price estimated",
        "This gold bond's issue details or coupon are not known, so the accrued interest could not "
        "be removed from the published price. The value is shown as published and is an estimate; "
        "enter the bond's details on its holding.",
        ESTIMATED,
        "/holdings",
        "Enter SGB details",
    ),
    SEGREGATION_COST_UNVERIFIED: ReasonSpec(
        SEGREGATION_COST_UNVERIFIED,
        "Cost not verified",
        SEGREGATION_COST_NOTE,
        ESTIMATED,
        None,
        None,
    ),
}
# The codes in output order (worst first, then established order), one place for every reader.
REASON_ORDER: tuple[str, ...] = (
    COST_UNKNOWN,
    PURCHASE_DATE_UNKNOWN,
    SALE_PRICE_UNKNOWN,
    DISPOSAL_VALUE_UNKNOWN,
    PRICE_MISSING,
    UNMATCHED_DISPOSAL,
    CORPORATE_ACTION_SIDE,
    CUSTOM_ASSET_TAX_UNSUPPORTED,
    FMV_2018_MISSING,
    POSSIBLE_DOUBLE_COUNT,
    UNITS_MISMATCH,
    PRICE_STALE,
    CUSTOM_PRICE_OLD,
    CLASSIFICATION_GUESSED,
    HOLDING_PERIOD_UNVERIFIED,
    DEMAT_LINK_UNVERIFIED,
    SGB_MATURITY_UNKNOWN,
    TAX_RULE_UNSUPPORTED,
    EPF_EMPLOYEE_AMOUNT_MISSING,
    EPF_SPLIT_UNKNOWN,
    PROVIDENT_INVESTED_UNKNOWN,
    GIFT_MATCH_AMBIGUOUS,
    BONUS_STRIPPING,
    NO_DISCLOSURE,
    DISCLOSURE_STALE,
    DISCLOSURE_INVALID,
    NOT_EQUITY,
    UNKNOWN_CLASS,
    PARTIAL_DISCLOSURE,
    SGB_PRICE_ESTIMATED,
    SEGREGATION_COST_UNVERIFIED,
)
_REASON_INDEX = {code: i for i, code in enumerate(REASON_ORDER)}


def reason_spec(code: str) -> ReasonSpec:
    """The one definition of a reason code (label, explanation, state, fix link)."""
    try:
        return _REASON_SPECS[code]
    except KeyError as exc:
        raise ValueError(f"Unknown quality reason code: {code!r}") from exc

# ----------------------------------------------------------------------------------------------
# One table: which reason affects which figure (decision 2). Nothing else decides this, including
# the frontend. A row/lot carries all of its own reasons; totals take only the reasons here.
# ----------------------------------------------------------------------------------------------
_NET_VALUE_CODES = frozenset(
    {
        PRICE_MISSING,
        PRICE_STALE,
        CUSTOM_PRICE_OLD,
        UNITS_MISMATCH,
        POSSIBLE_DOUBLE_COUNT,
        SGB_PRICE_ESTIMATED,
    }
)
_COST_CODES = frozenset(
    {COST_UNKNOWN, PROVIDENT_INVESTED_UNKNOWN, DEMAT_LINK_UNVERIFIED, SEGREGATION_COST_UNVERIFIED}
)
# Invested is the cost of what net worth and the gain count, so a holding with no price is left out.
_INVESTED_CODES = _COST_CODES | frozenset({PRICE_MISSING})
_GAIN_CODES = frozenset(
    {
        COST_UNKNOWN,
        PROVIDENT_INVESTED_UNKNOWN,
        DEMAT_LINK_UNVERIFIED,
        PRICE_MISSING,
        PRICE_STALE,
        CUSTOM_PRICE_OLD,
        UNITS_MISMATCH,
        POSSIBLE_DOUBLE_COUNT,
        BONUS_STRIPPING,
        SEGREGATION_COST_UNVERIFIED,
        SGB_PRICE_ESTIMATED,
    }
)
_REALIZED_CODES = frozenset(
    {
        SALE_PRICE_UNKNOWN,
        UNMATCHED_DISPOSAL,
        COST_UNKNOWN,
        PURCHASE_DATE_UNKNOWN,
        BONUS_STRIPPING,
        DEMAT_LINK_UNVERIFIED,
        SEGREGATION_COST_UNVERIFIED,
        SGB_MATURITY_UNKNOWN,
        TAX_RULE_UNSUPPORTED,
        CUSTOM_ASSET_TAX_UNSUPPORTED,
    }
)
_TAX_CODES = _REALIZED_CODES | frozenset(
    {
        HOLDING_PERIOD_UNVERIFIED,
        CLASSIFICATION_GUESSED,
        FMV_2018_MISSING,
        TAX_RULE_UNSUPPORTED,
        CUSTOM_ASSET_TAX_UNSUPPORTED,
    }
)
_XIRR_CODES = frozenset(RETURN_LEFT_OUT_LABELS) | frozenset(
    {PRICE_STALE, CUSTOM_PRICE_OLD, UNITS_MISMATCH, SGB_PRICE_ESTIMATED}
)
_TWR_CODES = frozenset(TWR_LEFT_OUT_REASONS) | frozenset(
    {COST_UNKNOWN, PRICE_STALE, CUSTOM_PRICE_OLD, UNITS_MISMATCH, SGB_PRICE_ESTIMATED}
)
FIGURE_REASON_CODES: dict[str, frozenset[str]] = {
    "net_worth": _NET_VALUE_CODES,
    "market_value": _NET_VALUE_CODES,
    "day_change": _NET_VALUE_CODES,
    "allocation": _NET_VALUE_CODES,
    "invested": _INVESTED_CODES,
    "cost": _COST_CODES,
    "average_cost": _COST_CODES,
    "unrealized_gain": _GAIN_CODES,
    "xirr": _XIRR_CODES,
    "twr": _TWR_CODES,
    "realized_gains": _REALIZED_CODES,
    "tax_totals": _TAX_CODES,
    "harvesting": _TAX_CODES,
    "ltcg_112a_room": _TAX_CODES,
    "look_through": frozenset(
        {
            PRICE_MISSING,
            PRICE_STALE,
            NO_DISCLOSURE,
            DISCLOSURE_STALE,
            DISCLOSURE_INVALID,
            NOT_EQUITY,
            UNKNOWN_CLASS,
            PARTIAL_DISCLOSURE,
        }
    ),
    "income": frozenset({EPF_EMPLOYEE_AMOUNT_MISSING, EPF_SPLIT_UNKNOWN}),
    "row": frozenset(REASON_ORDER),
}

_FIGURE_LEFTOUT_SENTENCE = {
    "net_worth": "Affected units are left out or valued from a doubtful input.",
    "market_value": "Affected units are left out or valued from a doubtful input.",
    "day_change": "Affected holdings are left out of day change.",
    "allocation": "Follows net worth; affected units are left out.",
    "invested": "Left out of cost.",
    "cost": "Left out of cost.",
    "average_cost": "Left out of cost.",
    "unrealized_gain": "Left out of unrealized gain.",
    "xirr": "Left out of XIRR.",
    "twr": "Left out of TWR.",
    "realized_gains": "Left out of realized gains.",
    "tax_totals": "Left out of tax totals; the estimate stays incomplete until resolved.",
    "harvesting": "Left out of harvesting and 112A room.",
    "ltcg_112a_room": "Left out of 112A room.",
    "look_through": "Left out of covered value; stays in the base as uncovered.",
    "income": "Left out of income totals.",
}


@dataclass(frozen=True, slots=True)
class QualityReason:
    """One reason once, with how many items it affects and their value (None = amount unknown)."""

    code: str
    count: int = 1
    value: Decimal | None = None
    detail: str | None = None
    # Optional dynamic fix link for this reason (for example one event's edit form); falls back to
    # the code's link in _REASON_SPECS when absent.
    link_path: str | None = None
    link_label: str | None = None


@dataclass(frozen=True, slots=True)
class Quality:
    state: str
    reasons: tuple[QualityReason, ...] = ()
    label: str = ""
    note: str | None = None
    link_path: str | None = None
    link_label: str | None = None

    @property
    def exact(self) -> bool:
        return self.state == EXACT and not self.reasons

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(r.code for r in self.reasons)


def _reason_link(code: str) -> tuple[str | None, str | None]:
    spec = _REASON_SPECS[code]
    return spec.link_path, spec.link_label


def reason_label(code: str) -> str:
    """The short plain-language label for a reason code."""
    return _REASON_SPECS[code].label


def _reason_link_for(r: QualityReason) -> tuple[str | None, str | None]:
    if r.link_path:
        spec = _REASON_SPECS[r.code]
        return r.link_path, r.link_label or spec.link_label
    return _reason_link(r.code)


def _reason_sort(code: str) -> tuple[int, int, str]:
    spec = _REASON_SPECS.get(code)
    rank = STATE_SEVERITY[spec.state] if spec else 1
    return (-rank, _REASON_INDEX.get(code, 999), code)


def make_reason(
    code: str,
    *,
    count: int = 1,
    value: Decimal | None = None,
    detail: str | None = None,
    link_path: str | None = None,
    link_label: str | None = None,
) -> QualityReason:
    if code not in _REASON_SPECS:
        raise ValueError(f"Unknown quality reason code: {code!r}")
    return QualityReason(
        code=code,
        count=max(1, int(count)),
        value=value,
        detail=detail,
        link_path=link_path,
        link_label=link_label,
    )


def merge_reasons(reasons: Collection[QualityReason]) -> tuple[QualityReason, ...]:
    """Merge the same code once: counts add; a value is summed only when every amount is known.

    A detail line is kept only when every affected item gives the same one; a total covering
    several holdings never borrows one holding's note for all of them.
    """
    grouped: dict[str, list[QualityReason]] = {}
    for r in reasons:
        grouped.setdefault(r.code, []).append(r)
    out: list[QualityReason] = []
    for code, rs in grouped.items():
        values = [r.value for r in rs]
        value = None if any(v is None for v in values) else sum(values, _ZERO)  # type: ignore[arg-type]
        details = {r.detail.strip() for r in rs if r.detail and r.detail.strip()}
        detail = next(iter(details)) if len(details) == 1 else None
        links = [(r.link_path, r.link_label) for r in rs if r.link_path]
        link_path, link_label = links[0] if links else (None, None)
        out.append(
            QualityReason(
                code=code,
                count=sum(max(1, int(r.count)) for r in rs),
                value=value,
                detail=detail,
                link_path=link_path,
                link_label=link_label,
            )
        )
    out.sort(key=lambda r: _reason_sort(r.code))
    return tuple(out)


def worst_state(states: Collection[str]) -> str:
    """The worst state by severity (exact < estimated < incomplete < unknown)."""
    if not states:
        return EXACT
    return max(states, key=lambda s: STATE_SEVERITY.get(s, 0))


def _state_of(
    reasons: Collection[QualityReason], *, figure_known: bool = True, cap_unknown: bool = False
) -> str:
    if not figure_known:
        return UNKNOWN
    if not reasons:
        return EXACT
    state = worst_state([_REASON_SPECS[r.code].state for r in reasons])
    if cap_unknown and state == UNKNOWN:
        return INCOMPLETE
    return state


def _label_for(state: str, reasons: Collection[QualityReason]) -> str:
    codes = {r.code for r in reasons}
    if not codes:
        return STATE_LABELS[state]
    if codes == {COST_UNKNOWN, PURCHASE_DATE_UNKNOWN}:
        return "Cost & date unknown"
    if len(codes) == 1:
        return _REASON_SPECS[next(iter(codes))].label
    return STATE_LABELS[state]


def _fmt_value(value: Decimal | None) -> str:
    if value is None:
        return "affected value not known"
    return f"affected value ₹{value:,.2f}"


def _reason_sentence(r: QualityReason) -> str:
    spec = _REASON_SPECS[r.code]
    detail = f" {r.detail.strip()}" if r.detail and r.detail.strip() else ""
    return (
        f"{spec.label}: {r.count} {'item' if r.count == 1 else 'items'}, "
        f"{_fmt_value(r.value)}. {spec.explanation}{detail}"
    )


def _figure_note(
    figure: str | None,
    state: str,
    reasons: Collection[QualityReason],
    *,
    empty: bool,
    empty_note: str | None,
    figure_known: bool,
) -> str:
    if empty:
        return empty_note or "No holdings yet — there is nothing to judge."
    if state == EXACT and not reasons:
        return "All inputs are known."
    parts = [_reason_sentence(r) for r in reasons]
    body = " ".join(parts)
    # An estimated figure counts everything, so it has no "left out" sentence.
    if figure and figure in _FIGURE_LEFTOUT_SENTENCE and state in (INCOMPLETE, UNKNOWN):
        sentence = _FIGURE_LEFTOUT_SENTENCE[figure]
        if figure in ("realized_gains", "tax_totals") and any(
            r.code == DEMAT_LINK_UNVERIFIED for r in reasons
        ):
            sentence = (
                "These tax totals count sales whose broker's demat is not known; "
                "sales whose cost, date or price is unknown are left out, and the tax shown "
                "is an estimate until they are resolved."
                if figure == "tax_totals"
                else "Realized gains count sales whose broker's demat is not known; "
                "sales whose cost, date or price is unknown are left out."
            )
        body = f"{body} {sentence}" if body else sentence
    if state == UNKNOWN:
        return f"Not known. {body}".strip()
    if state == INCOMPLETE:
        return body or "Incomplete."
    if state == ESTIMATED:
        return body or "Estimated."
    return body or "All inputs are known."


def build_quality(
    reasons: Collection[QualityReason],
    *,
    figure: str | None = None,
    figure_known: bool = True,
    cap_unknown: bool = False,
    empty: bool = False,
    pan_id: str | None = None,
    instrument_id: int | None = None,
    link_path: str | None = None,
    link_label: str | None = None,
    note: str | None = None,
) -> Quality:
    """Turn reasons into a state, plain-language note and one fix link (worst reason first)."""
    merged = merge_reasons(reasons)
    state = _state_of(merged, figure_known=figure_known, cap_unknown=cap_unknown)
    if empty:
        state = UNKNOWN
        merged = ()
    if state == EXACT:
        link_path, link_label = None, None
    elif link_path is None and merged:
        for r in merged:
            lk_p, lk_l = _reason_link_for(r)
            if lk_p:
                link_path, link_label = lk_p, lk_l
                break
    if note is None:
        note = _figure_note(
            figure, state, merged, empty=empty, empty_note=None, figure_known=figure_known
        )
    return Quality(
        state=state,
        reasons=merged,
        label=_label_for(state, merged),
        note=note,
        link_path=link_path,
        link_label=link_label,
    )


def exact_quality(*, note: str | None = "All inputs are known.") -> Quality:
    return Quality(
        state=EXACT,
        reasons=(),
        label=STATE_LABELS[EXACT],
        note=note,
        link_path=None,
        link_label=None,
    )


def empty_quality(note: str | None = None, *, label: str | None = None) -> Quality:
    """An empty portfolio has no figures to judge: unknown, never exact (#17)."""
    return Quality(
        state=UNKNOWN,
        reasons=(),
        label=label or STATE_LABELS[UNKNOWN],
        note=note or "No holdings yet — there is nothing to judge.",
        link_path=None,
        link_label=None,
    )


def reasons_for_figure(figure: str, reasons: Collection[QualityReason]) -> list[QualityReason]:
    """The one mapping table: only the reasons that affect `figure`."""
    allowed = FIGURE_REASON_CODES.get(figure)
    if allowed is None:
        return list(reasons)
    return [r for r in reasons if r.code in allowed]


def reasons_except(parts, codes: Collection[str]) -> list[QualityReason]:
    """Flatten parts, dropping codes another total already contributes once (e.g. mismatches)."""
    drop = set(codes)
    return [r for r in _collect_reasons(parts) if r.code not in drop]


def mismatch_reasons(
    ledger,
    reconcile_rows,
    *,
    instrument_id: int | None = None,
    pan: str | None = None,
    only: Collection[int] | None = None,
) -> list[QualityReason]:
    """One units_mismatch reason from the statement-vs-ledger rows in scope.

    The affected value is the difference in units at the instrument's latest price for that
    person (decision 4); statement-only and sold-out holdings count too (decision 5). `only` keeps
    the rows of these instruments.
    """
    rows = [
        r
        for r in (reconcile_rows or ())
        if getattr(r, "status", None) == "mismatch"
        and (instrument_id is None or getattr(r, "instrument_id", None) == instrument_id)
        and (only is None or r.instrument_id in only)
        and (pan is None or getattr(r, "owner_pan", None) in (pan, None))
    ]
    if not rows:
        return []
    total = _ZERO
    unknown = False
    for r in rows:
        value = _mismatch_value(ledger, r)
        if value is None:
            unknown = True
        else:
            total += value
    return [
        make_reason(
            UNITS_MISMATCH,
            count=len(rows),
            value=None if unknown else total,
        )
    ]


def _collect_reasons(parts) -> list[QualityReason]:
    out: list[QualityReason] = []
    for part in parts:
        if isinstance(part, Quality):
            out.extend(part.reasons)
        elif isinstance(part, QualityReason):
            out.append(part)
        else:
            out.extend(part)
    return out


def figure_quality(
    figure: str,
    parts,
    *,
    figure_known: bool = True,
    empty: bool = False,
    empty_note: str | None = None,
    pan_id: str | None = None,
    instrument_id: int | None = None,
) -> Quality:
    """Quality of one figure: filter with the mapping table, then apply the state rules."""
    raw = _collect_reasons(parts)
    filtered = reasons_for_figure(figure, raw)
    if empty:
        return empty_quality(empty_note)
    merged = merge_reasons(filtered)
    state = _state_of(merged, figure_known=figure_known, cap_unknown=figure_known)
    link_path = link_label = None
    if state != EXACT:
        for r in merged:
            lk_p, lk_l = _reason_link_for(r)
            if lk_p:
                link_path, link_label = lk_p, lk_l
                break
    note = _figure_note(
        figure,
        state,
        merged,
        empty=False,
        empty_note=empty_note,
        figure_known=figure_known,
    )
    if not figure_known and not merged and empty_note:
        note = empty_note
    return Quality(
        state=state,
        reasons=merged,
        label=_label_for(state, merged),
        note=note,
        link_path=link_path,
        link_label=link_label,
    )


def total_quality(
    parts,
    *,
    figure: str | None = None,
    figure_known: bool = True,
    empty: bool = False,
    empty_note: str | None = None,
    pan_id: str | None = None,
    link_path: str | None = None,
    link_label: str | None = None,
    cap_unknown: bool = True,
) -> Quality:
    """A total takes the worst state of its parts, keeping every reason once with its count/value."""
    if figure is not None:
        return figure_quality(
            figure,
            parts,
            figure_known=figure_known,
            empty=empty,
            empty_note=empty_note,
            pan_id=pan_id,
        )
    if empty:
        return empty_quality(empty_note)
    raw = _collect_reasons(parts)
    return build_quality(
        raw,
        figure_known=figure_known,
        cap_unknown=cap_unknown,
        pan_id=pan_id,
        link_path=link_path,
        link_label=link_label,
    )


def _reason_note(r: QualityReason) -> str:
    spec = _REASON_SPECS[r.code]
    detail = f" {r.detail.strip()}" if r.detail and r.detail.strip() else ""
    amount = _fmt_value(r.value)
    return f"{spec.explanation}{detail} {r.count} {'item' if r.count == 1 else 'items'} affected; {amount}."


def quality_payload(
    q: Quality,
    *,
    pan_id: str | None = None,
    instrument_id: int | None = None,
) -> dict[str, object]:
    """JSON-safe shape shared by the Web API and MCP, so both say exactly the same thing."""
    return {
        "state": q.state,
        "label": q.label or STATE_LABELS[q.state],
        "note": q.note,
        "link_path": q.link_path,
        "link_label": q.link_label,
        "reasons": [
            {
                "code": r.code,
                "label": _REASON_SPECS[r.code].label,
                "note": _reason_note(r),
                "count": r.count,
                "value": f"{r.value:.2f}" if r.value is not None else None,
                "value_unknown": r.value is None,
                "link_path": _reason_link_for(r)[0],
                "link_label": _reason_link_for(r)[1],
            }
            for r in q.reasons
        ],
    }


# ----------------------------------------------------------------------------------------------
# Price freshness: one definition of "old" per kind of instrument (#17).
# Uses the live Settings limits (calendar days, so weekends and holidays are included): AMFI NAV
# for funds, NSE Bhavcopy for listed shares/ETFs/SGBs.
# ----------------------------------------------------------------------------------------------

PRICE_STALE_KIND_KEY: dict[str, str] = {
    "mutual_fund": "amfi_nav",
    "equity": "nse_bhavcopy",
    "etf": "nse_bhavcopy",
    "sgb": "nse_bhavcopy",
}
# Instruments valued from the ledger itself (EPF/PPF/custom valuation) have no feed price.
_LEDGER_VALUED_KINDS = frozenset({"epf", "ppf", "benchmark"})


def price_stale_days(
    kind: str | None, staleness_days: Mapping[str, int] | None = None
) -> int | None:
    """The one limit, in calendar days, for a kind of instrument's price to be old."""
    if kind is None or kind in _LEDGER_VALUED_KINDS:
        return None
    key = PRICE_STALE_KIND_KEY.get(kind)
    if key is None:
        return None
    if staleness_days and key in staleness_days:
        return max(1, int(staleness_days[key]))
    return int(DEFAULT_STALENESS_DAYS.get(key, 4))


def price_is_stale(
    kind: str | None,
    price_date: date | None,
    as_of: date,
    *,
    staleness_days: Mapping[str, int] | None = None,
) -> bool:
    """True when `price_date` is older than the one limit for this kind (weekends/holidays included)."""
    limit = price_stale_days(kind, staleness_days)
    if limit is None or price_date is None:
        return False
    return (as_of - price_date).days > limit


# ----------------------------------------------------------------------------------------------
# Builders from the data the engine already returns.
# ----------------------------------------------------------------------------------------------


def _scheme_basis_for_quality(ledger, instrument_id: int, on_date: date) -> str:
    # Local import avoids the engine -> quality import cycle at module load.
    from chavanni.core.ledger.engine import scheme_basis_on

    return scheme_basis_on(ledger, instrument_id, on_date)


def fmv_2018_applies(
    ledger, instrument_id: int, acq_date: date | None, split_date: date | None = None
) -> bool:
    """Whether the 31-Jan-2018 grandfathering rule applies to this acquisition (and value is needed)."""
    from chavanni.core.tax.rules import grandfathering_applies

    if acq_date is None or not grandfathering_applies(acq_date, split_date):
        return False
    inst = ledger.instruments.get(instrument_id)
    if inst is None:
        return False
    from chavanni.core.tax.fund_class import requires_manual_tax

    if requires_manual_tax(inst.kind, inst.isin):
        return False
    # Section 112A equity LTCG: listed equity/ETF or an equity-oriented fund. The engine's own
    # scheme basis decides (one place); gold/debt funds are not 112A.
    return _scheme_basis_for_quality(ledger, instrument_id, acq_date) == "equity_oriented"


def fmv_2018_value_for_instrument(ledger, instrument_id: int) -> tuple[Decimal, str | None] | None:
    """(value per unit, source) for one stored instrument id, or None when it has no value.

    Linked shares keep the value of the ISIN the share had on 31 Jan 2018, so a lot recorded
    under the old ISIN must not fall back to the survivor's own value.
    """
    by_stored = ledger.fmv_2018_by_stored or ledger.memo.get("_fmv_2018_by_stored")
    if isinstance(by_stored, dict):
        return by_stored.get(int(instrument_id))
    value = ledger.nav_2018.get(int(instrument_id))
    if value is None:
        return None
    return value, ledger.nav_2018_source.get(int(instrument_id))


def effective_fmv_2018_per_unit(
    ledger,
    instrument_id: int,
    *,
    fmv_2018_per_unit: Decimal | None = None,
    fmv_2018_carried: bool = False,
    fmv_2018_source_instrument_id: int | None = None,
) -> Decimal | None:
    """The 31-Jan-2018 value per unit of a lot.

    A carried value uses the carried per-unit figure (None = missing, never zero). Otherwise the
    value belongs to the stored ISIN the share had on 31 Jan 2018 (`source_instrument_id`), not
    necessarily the survivor it is read under after an ISIN link.
    """
    if fmv_2018_carried:
        return fmv_2018_per_unit
    lookup_id = (
        int(fmv_2018_source_instrument_id)
        if fmv_2018_source_instrument_id is not None
        else int(instrument_id)
    )
    value = fmv_2018_value_for_instrument(ledger, lookup_id)
    return value[0] if value is not None else None


def fmv_2018_missing(
    ledger,
    instrument_id: int,
    acq_date: date | None,
    split_date: date | None = None,
    *,
    fmv_2018_per_unit: Decimal | None = None,
    fmv_2018_carried: bool = False,
    fmv_2018_source_instrument_id: int | None = None,
) -> bool:
    return fmv_2018_applies(ledger, instrument_id, acq_date, split_date) and (
        effective_fmv_2018_per_unit(
            ledger,
            instrument_id,
            fmv_2018_per_unit=fmv_2018_per_unit,
            fmv_2018_carried=fmv_2018_carried,
            fmv_2018_source_instrument_id=fmv_2018_source_instrument_id,
        )
        is None
    )


def fmv_2018_fix_link(instrument_id: int) -> str:
    """The fix link that opens this instrument's holding panel with the FMV form open."""
    return f"/holdings?instrument={instrument_id}&fmv=1"


def instrument_fmv_2018_applicable(ledger, replay, instrument_id: int) -> bool:
    """True when this instrument has (or had) a pre-Feb-2018 lot under section 112A.

    Covers open lots and fully sold-out lots, across the family, so the holding panel keeps the
    31-Jan-2018 value form even when no units remain.
    """
    for lot in replay.open_lots:
        if (
            lot.instrument_id == instrument_id
            and lot.acquired_known
            and fmv_2018_applies(
                ledger, instrument_id, lot.acq_date, getattr(lot, "split_date", None)
            )
        ):
            return True
    for match in replay.closed_matches:
        if (
            match.instrument_id == instrument_id
            and match.sell_date >= date(2018, 4, 1)
            and fmv_2018_applies(
                ledger,
                instrument_id,
                getattr(match, "acq_date", None),
                getattr(match, "split_date", None),
            )
        ):
            return True
    return False


def fmv_2018_split_label(ledger, instrument_id: int) -> str | None:
    """The first recorded split after 31 Jan 2018, as words ("split on 19 Sep 2019").

    Shares split after that day get no 31-Jan-2018 value (docs/tax-rules.md, decision 2), so an
    entered value is then used only for sales before this split, per share as counted at that time.
    """
    from chavanni.core.tax.rules import GRANDFATHERING_DATE

    splits = [
        ca
        for ca in ledger.corporate_actions.get(instrument_id, [])
        if ca.action_kind == "SPLIT" and ca.ex_date > GRANDFATHERING_DATE
    ]
    if not splits:
        return None
    first = min(splits, key=lambda ca: ca.ex_date)
    word = "consolidation" if first.ratio_num < first.ratio_den else "split"
    return f"{word} on {first.ex_date.day} {first.ex_date:%b %Y}"


def _matched_move_map(ledger, replay=None) -> dict[int, tuple[object, str]]:
    """Map event id -> (matched move, "out" | "in"), cached in the ledger memo."""
    key = ("quality_matched_moves", ledger.as_of)
    state = ledger.memo.get(key)
    if replay is not None:
        moves = replay.matched_moves
        if state is not None and state[0] is moves:
            return state[1]
    elif state is not None:
        return state[1]
    else:
        cached = ledger.memo.get(("matched_moves", ledger.as_of))
        if cached is not None:
            moves = cached
        else:
            from chavanni.core.ledger.engine import replay_lots

            moves = replay_lots(ledger).matched_moves
    mapping: dict[int, tuple[object, str]] = {}
    for mv in moves:
        mapping[mv.in_event_id] = (mv, "in")
        mapping[mv.out_event_id] = (mv, "out")
    ledger.memo[key] = (moves, mapping)
    return mapping


def event_facts_with_replay(ledger, ev, replay=None) -> AcquisitionFacts:
    """Event facts that follow what the replay carried for matched transfers.

    A matched own-account transfer has no stored cost/date of its own; when the replay carried
    known cost and dates from the source lots, its event-level quality must say so instead of
    calling a known figure unknown.
    """
    from chavanni.core.ledger.engine import event_facts

    facts = event_facts(ledger, ev)
    if ev.event_type == "SEGREGATION" and not facts.acquired_known:
        inherited = segregation_inherited_date(ledger, ev)
        if inherited is not None:
            facts = AcquisitionFacts(
                cost_known=facts.cost_known,
                acquired_known=True,
                note=facts.note if not facts.cost_known else None,
            )
    if facts.cost_known and facts.acquired_known:
        return facts
    if ev.event_type not in ("TRANSFER_IN", "SWITCH_IN_MERGER"):
        return facts
    info = _matched_move_map(ledger, replay).get(ev.id)
    if not info:
        return facts
    mv, side = info
    if side != "in" or mv.kind not in ("own_transfer", "fund_merger"):
        return facts
    cost_known = facts.cost_known or bool(mv.cost_known)
    acquired_known = facts.acquired_known or bool(
        getattr(mv, "acquired_known", False)
    )
    if cost_known == facts.cost_known and acquired_known == facts.acquired_known:
        return facts
    return AcquisitionFacts(
        cost_known=cost_known,
        acquired_known=acquired_known,
        note=None if cost_known and acquired_known else facts.note,
    )




def event_quality(ledger, ev, *, pan_id: str | None = None, replay=None) -> Quality:
    """Quality of one ledger event, following what the replay carried for matched moves."""
    from chavanni.core.ledger.engine import (
        ACQUISITION_EVENTS,
        EPF_EMPLOYEE_KEY,
        EPF_TAXABLE_START,
        _epf_nonneg_decimal,
    )
    from chavanni.core.ledger.settlement import is_market_sale

    detail = ev.detail if isinstance(ev.detail, dict) else {}
    info = None
    if (
        ev.event_type in ("TRANSFER_IN", "SWITCH_IN_MERGER")
        or (
            ev.event_type == "TRANSFER_OUT"
            and ev.amount == _ZERO
            and not detail.get("merger")
        )
    ):
        info = _matched_move_map(ledger, replay).get(ev.id)
    reasons: list[QualityReason] = []
    if ev.event_type in ACQUISITION_EVENTS:
        facts = event_facts_with_replay(ledger, ev, replay)
        if not facts.cost_known:
            reasons.append(make_reason(COST_UNKNOWN, value=None, detail=facts.note))
        if not facts.acquired_known:
            reasons.append(
                make_reason(
                    PURCHASE_DATE_UNKNOWN,
                    value=ev.amount + ev.fees if facts.cost_known and ev.amount > _ZERO else None,
                    detail=facts.note,
                )
            )
    elif is_market_sale(ev.event_type, detail):
        reasons.append(make_reason(SALE_PRICE_UNKNOWN))
    elif ev.event_type == "TRANSFER_OUT" and ev.amount == _ZERO and not detail.get("merger"):
        if not (
            info is not None
            and info[0].kind == "own_transfer"
            and info[0].cost_known
            and getattr(info[0], "acquired_known", False)
        ):
            reasons.append(make_reason(DISPOSAL_VALUE_UNKNOWN))
    inst = ledger.instruments.get(ev.instrument_id)
    if (
        inst is not None
        and inst.kind in ("epf", "ppf")
        and ev.event_type == "WITHDRAWAL"
    ):
        if replay is None:
            from chavanni.core.ledger.engine import replay_lots

            replay = replay_lots(ledger)
        state = replay.cash_balances.get((ev.account_id, ev.instrument_id))
        if state is not None and ev.id in state.over_withdrawn_event_ids:
            reasons.append(
                make_reason(
                    PROVIDENT_INVESTED_UNKNOWN,
                    value=None,
                    detail=(
                        "This withdrawal is more than the balance on its date, so invested "
                        "and gain are unknown. Enter the missing interest or correct the balance."
                    ),
                    link_path=f"/holdings?instrument={ev.instrument_id}&edit_event={ev.id}",
                    link_label="Edit withdrawal",
                )
            )
    if (
        inst is not None
        and inst.kind == "epf"
        and ev.event_type == "CONTRIBUTION"
        and ev.trade_date >= EPF_TAXABLE_START
    ):
        if _epf_nonneg_decimal(detail.get(EPF_EMPLOYEE_KEY)) is None:
            reasons.append(
                make_reason(
                    EPF_EMPLOYEE_AMOUNT_MISSING,
                    value=None,
                    link_path=f"/holdings?instrument={ev.instrument_id}&edit_event={ev.id}",
                    link_label="Edit contribution",
                )
            )
    if not reasons:
        from chavanni.core.ledger.engine import provident_valuation_note

        note = provident_valuation_note(ledger, ev)
        return exact_quality(note=note or "This transaction has all its inputs.")
    return build_quality(
        reasons,
        pan_id=pan_id,
        instrument_id=ev.instrument_id,
    )

def _is_guessed(obj) -> bool:
    """One flag for a guessed fund tax class, whichever field #117 provides."""
    return bool(
        getattr(obj, "classification_guessed", False) is True
        or getattr(obj, "guessed", False) is True
        or getattr(obj, "scheme_basis_source", None) == "guess"
        or getattr(obj, "basis_source", None) == "guess"
    )


def _guess_only_note(note: str | None) -> bool:
    """True when a rule note only explains a guessed tax class (no other doubt)."""
    if not note:
        return False
    low = note.lower()
    return "tax class is a guess" in low and "split" not in low


def _mismatch_value(ledger, row) -> Decimal | None:
    """Today's value of a row's difference in units, which is counted on the statement's date."""
    from chavanni.core.ledger.engine import latest_price, per_unit_factor

    diff = getattr(row, "diff_units", None)
    inst_id = int(row.instrument_id)
    inst = ledger.instruments.get(inst_id)
    scope: dict[str, object] = {}
    if inst is not None and inst.kind == "custom":
        # Price the mismatch in the same holding scope as the holding: per account without an
        # ISIN, per person with one.
        if inst.isin:
            scope = {
                "pan": getattr(row, "owner_pan", None),
                "account_id": getattr(row, "account_id", None),
            }
        else:
            scope = {"account_id": getattr(row, "account_id", None)}
    pt = latest_price(
        ledger, inst_id, ledger.as_of, max_step_back_days=None, **scope
    )
    if pt is None or diff is None:
        return None
    return abs(diff) * pt.price / per_unit_factor(ledger, inst_id, row.as_of, ledger.as_of)


def sgb_price_estimated_for(ledger, instrument_id: int, price_source: str | None) -> bool:
    """Whether this SGB price came from an exchange and could not be cleaned (unknown details)."""
    if price_source not in ("nse_bhavcopy", "yahoo_historical", "yahoo_nse"):
        return False
    inst = ledger.instruments.get(instrument_id)
    if inst is None or inst.kind != "sgb":
        return False
    from chavanni.core.sgb import effective_sgb_details

    details = effective_sgb_details(inst.isin, inst.metadata)
    return not details.price_basis_known


def lot_quality(
    ledger,
    lot,
    *,
    price: Decimal | None = None,
    price_date: date | None = None,
    kind: str | None = None,
    price_source: str | None = None,
    scheme_basis: str | None = None,
    pan_id: str | None = None,
    classification_guessed: bool = False,
    rule_note: str | None = None,
    staleness_days: Mapping[str, int] | None = None,
) -> Quality:
    """Quality of one open lot: its own reasons, each at the figure it affects."""
    value = lot.remaining_units * price if price is not None else None
    reasons: list[QualityReason] = []
    detail = lot.quality_note
    if price is None:
        reasons.append(make_reason(PRICE_MISSING))
    else:
        if kind == "custom" and price_date is not None and price_date < ledger.as_of:
            reasons.append(make_reason(CUSTOM_PRICE_OLD, value=value))
        elif (
            price_date is not None
            and kind is not None
            and price_source != "ledger"
            and price_is_stale(kind, price_date, ledger.as_of, staleness_days=staleness_days)
        ):
            reasons.append(make_reason(PRICE_STALE, value=value))
        if sgb_price_estimated_for(ledger, lot.instrument_id, price_source):
            reasons.append(make_reason(SGB_PRICE_ESTIMATED, value=value))
    if not lot.cost_known:
        reasons.append(make_reason(COST_UNKNOWN, value=value, detail=detail))
    if not lot.acquired_known:
        reasons.append(make_reason(PURCHASE_DATE_UNKNOWN, value=value, detail=detail))
    if lot.acquired_known and fmv_2018_missing(
        ledger,
        lot.instrument_id,
        lot.acq_date,
        getattr(lot, "split_date", None),
        fmv_2018_per_unit=getattr(lot, "fmv_2018_per_unit", None),
        fmv_2018_carried=getattr(lot, "fmv_2018_carried", False),
        fmv_2018_source_instrument_id=getattr(
            lot, "fmv_2018_source_instrument_id", None
        ),
    ):
        reasons.append(
            make_reason(
                FMV_2018_MISSING,
                value=value,
                link_path=fmv_2018_fix_link(
                    getattr(lot, "fmv_2018_source_instrument_id", None) or lot.instrument_id
                ),
            )
        )
    guessed = classification_guessed or _is_guessed(lot)
    if not guessed:
        # The shared tax helper decides whether the term is a guess or a not-verified reading.
        from chavanni.core.ledger.engine import open_lot_tax_context

        _decision, ctx_note, cls = open_lot_tax_context(
            ledger, lot, price=price, scheme_basis=scheme_basis
        )
        guessed = cls.guessed
        if rule_note is None:
            rule_note = ctx_note
    if guessed:
        reasons.append(make_reason(CLASSIFICATION_GUESSED, value=value))
    opening_bonus_unverified = bool(
        getattr(lot, "quality_note", None)
        and OPENING_BONUS_UNVERIFIED_NOTE in str(lot.quality_note)
    )
    if opening_bonus_unverified and rule_note is None:
        rule_note = OPENING_BONUS_UNVERIFIED_NOTE
    if (
        getattr(lot, "split_date", None) is not None
        or opening_bonus_unverified
        or (rule_note and not (guessed and _guess_only_note(rule_note)))
    ):
        reasons.append(
            make_reason(HOLDING_PERIOD_UNVERIFIED, value=value, detail=rule_note)
        )
    if bonus_note := getattr(lot, "bonus_stripping_note", None):
        _add_bonus_stripping(reasons, {bonus_note}, value=value)
    if SEGREGATION_COST_RULE_ID in tuple(getattr(lot, "transfer_rule_ids", ()) or ()):
        reasons.append(
            make_reason(
                SEGREGATION_COST_UNVERIFIED,
                value=value,
                detail=SEGREGATION_COST_NOTE,
            )
        )
    if link_note := getattr(lot, "link_note", None):
        account_id = getattr(lot, "link_account_id", None)
        link = "/settings?tab=family" + (f"&account={account_id}" if account_id else "")
        reasons.append(
            make_reason(
                DEMAT_LINK_UNVERIFIED,
                value=value,
                detail=link_note,
                link_path=link,
                link_label="Choose the demat",
            )
        )
    return build_quality(
        reasons,
        pan_id=pan_id,
        instrument_id=lot.instrument_id,
    )


def event_reason_breakdowns(
    ledger,
    rep,
    *,
    pan: str | None = None,
    bucket: str | None = None,
    left_out=None,
) -> dict[int, dict[str, QualityReason]]:
    """One pass over events and disposals: event-driven reasons per instrument, cached per scope.

    Counts are distinct events/sales, never lots; the affected value is unknown because the
    event itself does not carry a market value. Callers that hold lots add their own lot-based
    affected value instead (holding_quality); sold-out instruments use these counts.
    """
    from chavanni.core.analytics.returns import is_unvalued_transfer_out, returns_left_out
    from chavanni.core.ledger.engine import ACQUISITION_EVENTS
    from chavanni.core.ledger.settlement import is_market_sale

    key = ("quality_event_breakdowns", pan, bucket)
    cached = ledger.memo.get(key)
    if cached is not None:
        return cached
    left = left_out if left_out is not None else returns_left_out(
        ledger, rep, pan=pan, bucket=bucket
    )
    sale_ids: dict[int, set[int]] = {}
    transfer_ids: dict[int, set[int]] = {}
    cost_ids: dict[int, set[int]] = {}
    date_ids: dict[int, set[int]] = {}
    for ev in ledger.events:
        if ev.trade_date > ledger.as_of:
            continue
        acc = ledger.accounts.get(ev.account_id)
        if acc is None or acc.status == "superseded" or acc.superseded_by is not None:
            continue
        if pan and acc.owner_pan != pan:
            continue
        inst = ledger.instruments.get(ev.instrument_id)
        if inst is None or not inst.matches_bucket(bucket):
            continue
        if is_market_sale(ev.event_type, ev.detail):
            sale_ids.setdefault(ev.instrument_id, set()).add(ev.id)
        elif is_unvalued_transfer_out(ev):
            transfer_ids.setdefault(ev.instrument_id, set()).add(ev.id)
        if ev.event_type in ACQUISITION_EVENTS:
            facts = event_facts_with_replay(ledger, ev, rep)
            if not facts.cost_known:
                cost_ids.setdefault(ev.instrument_id, set()).add(ev.id)
            if not facts.acquired_known:
                date_ids.setdefault(ev.instrument_id, set()).add(ev.id)
    merger_fraction_notes: dict[int, str] = {}
    for m in rep.closed_matches:
        if m.sale_price_known or m.sell_event_type != "MERGER":
            continue
        acc = ledger.accounts.get(m.account_id)
        if acc is None or acc.status == "superseded" or acc.superseded_by is not None:
            continue
        if pan and acc.owner_pan != pan:
            continue
        inst = ledger.instruments.get(m.instrument_id)
        if inst is None or not inst.matches_bucket(bucket):
            continue
        sale_ids.setdefault(m.instrument_id, set()).add(m.sell_event_id)
        merger_fraction_notes[m.instrument_id] = (
            "The merger gave less than one new share, so no new share was credited. Enter the "
            "cash received for the fraction (if any) to work out the gain; until then the cost "
            "and gain stay unknown and are not lost."
        )
    for eff in getattr(rep, "share_action_effects", ()) or ():
        if (
            eff.action_kind == "MERGER"
            and eff.units_after <= _ZERO
            and eff.dropped_units > _ZERO
            and eff.new_instrument_id not in merger_fraction_notes
        ):
            merger_fraction_notes[eff.new_instrument_id] = (
                "The merger gave less than one new share, so no new share was credited. Enter "
                "the cash received for the fraction (if any) to work out the gain; until then "
                "the cost and gain stay unknown and are not lost."
            )
    unmatched_ids: dict[int, set[int]] = {}
    for ud in rep.unmatched_disposals:
        acc = ledger.accounts.get(ud.account_id)
        if acc is None or acc.status == "superseded" or acc.superseded_by is not None:
            continue
        if pan and acc.owner_pan != pan:
            continue
        inst = ledger.instruments.get(ud.instrument_id)
        if inst is None or not inst.matches_bucket(bucket):
            continue
        unmatched_ids.setdefault(ud.instrument_id, set()).add(ud.event_id)
    out: dict[int, dict[str, QualityReason]] = {}
    for inst_id, codes in left.reasons.items():
        code_set = set(codes)
        item: dict[str, QualityReason] = {}
        if SALE_PRICE_UNKNOWN in code_set:
            item[SALE_PRICE_UNKNOWN] = make_reason(
                SALE_PRICE_UNKNOWN,
                count=max(1, len(sale_ids.get(inst_id, ()))),
                value=None,
                detail=merger_fraction_notes.get(inst_id),
            )
        if DISPOSAL_VALUE_UNKNOWN in code_set:
            item[DISPOSAL_VALUE_UNKNOWN] = make_reason(
                DISPOSAL_VALUE_UNKNOWN,
                count=max(1, len(transfer_ids.get(inst_id, ()))),
                value=None,
            )
        if UNMATCHED_DISPOSAL in code_set:
            item[UNMATCHED_DISPOSAL] = make_reason(
                UNMATCHED_DISPOSAL,
                count=max(1, len(unmatched_ids.get(inst_id, ()))),
                value=None,
            )
        if COST_UNKNOWN in code_set and cost_ids.get(inst_id):
            item[COST_UNKNOWN] = make_reason(
                COST_UNKNOWN, count=len(cost_ids[inst_id]), value=None
            )
        if PURCHASE_DATE_UNKNOWN in code_set and date_ids.get(inst_id):
            item[PURCHASE_DATE_UNKNOWN] = make_reason(
                PURCHASE_DATE_UNKNOWN, count=len(date_ids[inst_id]), value=None
            )
        out[inst_id] = item
    ledger.memo[key] = out
    return out


def _event_reason_breakdown_for_instrument(
    ledger,
    instrument_id: int,
    pan: str | None,
    bucket: str | None = None,
    *,
    rep=None,
    breakdowns: Mapping[int, Mapping[str, QualityReason]] | None = None,
) -> Mapping[str, QualityReason]:
    if breakdowns is None:
        from chavanni.core.ledger.engine import replay_lots

        breakdowns = event_reason_breakdowns(
            ledger, rep if rep is not None else replay_lots(ledger), pan=pan, bucket=bucket
        )
    return breakdowns.get(instrument_id, {})

def _reconcile_mismatches_for(reconcile_rows, instrument_id: int, pan: str | None = None) -> list:
    rows = [
        r
        for r in reconcile_rows or ()
        if getattr(r, "instrument_id", None) == instrument_id
        and getattr(r, "status", None) == "mismatch"
    ]
    if pan:
        rows = [r for r in rows if getattr(r, "owner_pan", None) in (pan, None)]
    return rows


def reconcile_row_quality(
    row, *, ledger, pan_id: str | None = None
) -> Quality:
    """Quality of one statement-vs-ledger row: value is the unit difference at the latest price."""
    if getattr(row, "status", None) == "mismatch":
        value = _mismatch_value(ledger, row)
        reasons = [make_reason(UNITS_MISMATCH, value=value)]
        return build_quality(reasons, pan_id=pan_id)
    return exact_quality(note="Statement units match the ledger.")


def folio_broker_overlaps(ledger, rep, instrument_id: int) -> list[tuple[int, str]]:
    """Broker/demat + fund folio holdings of one fund that may be the same units (issue #138)."""
    from chavanni.core.ledger.account_links import account_links, account_role

    links = account_links(ledger)
    folios: dict[str, set[int]] = {}
    depository: dict[str, set[int]] = {}
    for lot in rep.open_lots:
        if lot.instrument_id != instrument_id or lot.remaining_units <= _ZERO:
            continue
        acc = ledger.accounts.get(lot.account_id)
        if acc is None or not acc.owner_pan:
            continue
        role = account_role(acc)
        if role in ("numbered_folio", "unnumbered_folio"):
            folios.setdefault(acc.owner_pan, set()).add(acc.id)
        elif role in ("broker", "demat") and acc.kind in ("broker", "demat"):
            depository.setdefault(acc.owner_pan, set()).add(acc.id)
    out: list[tuple[int, str]] = []
    from chavanni.core.account_labels import account_label as _label

    for pan in sorted(set(folios) & set(depository)):
        folio_ids = folios[pan]
        unlinked = [
            bid
            for bid in sorted(depository[pan], key=lambda aid: (ledger.accounts[aid].kind, ledger.accounts[aid].institution, ledger.accounts[aid].external_id, aid))
            if links.folio_of(bid, instrument_id) not in folio_ids
        ]
        if not unlinked:
            continue
        folio_labels = ", ".join(
            _label(ledger.accounts[fid].institution, ledger.accounts[fid].external_id, ledger.accounts[fid].kind)
            for fid in sorted(folio_ids)
        )
        broker_labels = ", ".join(
            _label(ledger.accounts[bid].institution, ledger.accounts[bid].external_id, ledger.accounts[bid].kind)
            for bid in unlinked
        )
        out.append(
            (
                unlinked[0],
                f"{folio_labels} and {broker_labels} both hold units of this fund; "
                "they may be counted twice. If they are the same units, link the broker to "
                "the fund folio in Settings.",
            )
        )
    return out


def holding_quality(
    ledger,
    h,
    *,
    replay=None,
    reconcile_rows=(),
    pan: str | None = None,
    bucket: str | None = None,
    pan_id: str | None = None,
    classification_guessed: bool = False,
    staleness_days: Mapping[str, int] | None = None,
    left_out=None,
    event_breakdown_map: Mapping[int, Mapping[str, QualityReason]] | None = None,
) -> Quality:
    """Quality of one holding row: every reason its own lots/events/mismatches have."""
    from chavanni.core.ledger.engine import due_bonuses, replay_lots

    rep = replay if replay is not None else replay_lots(ledger)
    price = h.latest_price
    price_date = getattr(h, "price_date", None)
    kind = getattr(h, "kind", None)
    price_source = getattr(h, "price_source", None)
    market_value = h.market_value
    reasons: list[QualityReason] = []

    lots = [
        lot
        for lot in rep.open_lots
        if lot.instrument_id == h.instrument_id
        and lot.remaining_units > _ZERO
        and (not pan or lot.owner_pan == pan)
    ]
    # Bonus units that are due but not credited yet have no lot, but their cost and any
    # bonus-stripping adjustment already count in this holding (#62).
    due = [e for e in due_bonuses(ledger, rep, pan) if e.instrument_id == h.instrument_id]
    unit_price = price
    if lots:
        cost_lots = [lot for lot in lots if not lot.cost_known]
        cost_due = [e for e in due if e.bonus_stripping_cost_unknown]
        if cost_lots or cost_due:
            units = sum((lot.remaining_units for lot in cost_lots), _ZERO) + sum(
                (e.credited_units for e in cost_due), _ZERO
            )
            details = {lot.quality_note for lot in cost_lots if lot.quality_note} | {
                e.bonus_stripping_note for e in cost_due if e.bonus_stripping_note
            }
            reasons.append(
                make_reason(
                    COST_UNKNOWN,
                    count=len(cost_lots) + len(cost_due),
                    value=units * unit_price if unit_price is not None else None,
                    detail=next(iter(details)) if len(details) == 1 else None,
                )
            )
        date_lots = [lot for lot in lots if not lot.acquired_known]
        if date_lots:
            units = sum((lot.remaining_units for lot in date_lots), _ZERO)
            details = {lot.quality_note for lot in date_lots if lot.quality_note}
            reasons.append(
                make_reason(
                    PURCHASE_DATE_UNKNOWN,
                    count=len(date_lots),
                    value=units * unit_price if unit_price is not None else None,
                    detail=next(iter(details)) if len(details) == 1 else None,
                )
            )
        fmv_lots = [
            lot
            for lot in lots
            if lot.acquired_known
            and fmv_2018_missing(
                ledger,
                lot.instrument_id,
                lot.acq_date,
                getattr(lot, "split_date", None),
                fmv_2018_per_unit=getattr(lot, "fmv_2018_per_unit", None),
                fmv_2018_carried=getattr(lot, "fmv_2018_carried", False),
                fmv_2018_source_instrument_id=getattr(
                    lot, "fmv_2018_source_instrument_id", None
                ),
            )
        ]
        if fmv_lots:
            units = sum((lot.remaining_units for lot in fmv_lots), _ZERO)
            reasons.append(
                make_reason(
                    FMV_2018_MISSING,
                    count=len(fmv_lots),
                    value=units * unit_price if unit_price is not None else None,
                    link_path=fmv_2018_fix_link(
                        getattr(fmv_lots[0], "fmv_2018_source_instrument_id", None)
                        or h.instrument_id
                    ),
                )
            )
        from chavanni.core.ledger.engine import open_lot_tax_context

        split_lots: list = []
        guessed_lots: list = []
        for lot in lots:
            decision, note, cls = open_lot_tax_context(ledger, lot, price=unit_price)
            guessed = classification_guessed or cls.guessed or _is_guessed(lot)
            if guessed:
                guessed_lots.append(lot)
            fmv_note = (
                "Not verified: how the 31-Jan-2018 value maps onto the new shares after a merger "
                "or demerger is not stated in the law."
                if "fmv_2018_merger_demerger" in (getattr(lot, "transfer_rule_ids", ()) or ())
                else None
            )
            opening_bonus_note = (
                OPENING_BONUS_UNVERIFIED_NOTE
                if getattr(lot, "quality_note", None)
                and OPENING_BONUS_UNVERIFIED_NOTE in str(lot.quality_note)
                else None
            )
            if (
                lot.split_date is not None
                or fmv_note is not None
                or opening_bonus_note is not None
                or (note and not (guessed and _guess_only_note(note)))
            ):
                split_lots.append((lot, fmv_note or opening_bonus_note or note))
        if guessed_lots:
            units = sum((lot.remaining_units for lot in guessed_lots), _ZERO)
            reasons.append(
                make_reason(
                    CLASSIFICATION_GUESSED,
                    count=len(guessed_lots),
                    value=units * unit_price if unit_price is not None else None,
                )
            )
        if split_lots:
            units = sum((lot.remaining_units for lot, _n in split_lots), _ZERO)
            details = {n for _lot, n in split_lots if n}
            reasons.append(
                make_reason(
                    HOLDING_PERIOD_UNVERIFIED,
                    count=len(split_lots),
                    value=units * unit_price if unit_price is not None else None,
                    detail=next(iter(details)) if len(details) == 1 else None,
                )
            )
        segregation_lots = [
            lot
            for lot in lots
            if SEGREGATION_COST_RULE_ID in tuple(getattr(lot, "transfer_rule_ids", ()) or ())
        ]
        if segregation_lots:
            units = sum((lot.remaining_units for lot in segregation_lots), _ZERO)
            reasons.append(
                make_reason(
                    SEGREGATION_COST_UNVERIFIED,
                    count=len(segregation_lots),
                    value=units * unit_price if unit_price is not None else None,
                    detail=SEGREGATION_COST_NOTE,
                )
            )
    else:
        if not h.cost_known:
            unknown_due_units = sum(
                (e.credited_units for e in due if e.bonus_stripping_cost_unknown), _ZERO
            )
            cost_unknown_units = getattr(h, "cost_unknown_units", _ZERO) + unknown_due_units
            cost_value = (
                cost_unknown_units * price
                if price is not None and cost_unknown_units > _ZERO
                else (market_value if market_value is not None else None)
            )
            cost_code = (
                PROVIDENT_INVESTED_UNKNOWN
                if kind in ("epf", "ppf")
                else COST_UNKNOWN
            )
            reasons.append(make_reason(cost_code, value=cost_value, detail=h.quality_note))
        if not h.acquired_known:
            reasons.append(
                make_reason(PURCHASE_DATE_UNKNOWN, value=market_value, detail=h.quality_note)
            )
        if classification_guessed or _is_guessed(h):
            reasons.append(make_reason(CLASSIFICATION_GUESSED, value=market_value))
    if classification_guessed or _is_guessed(h):
        if not any(r.code == CLASSIFICATION_GUESSED for r in reasons):
            reasons.append(make_reason(CLASSIFICATION_GUESSED, value=market_value))

    bonus_parts = [
        (lot.remaining_units, lot.bonus_stripping_note)
        for lot in lots
        if getattr(lot, "bonus_stripping_note", None)
    ] + [(e.credited_units, e.bonus_stripping_note) for e in due if e.bonus_stripping_note]
    if bonus_parts:
        units = sum((u for u, _n in bonus_parts), _ZERO)
        _add_bonus_stripping(
            reasons,
            {n for _u, n in bonus_parts},
            count=len(bonus_parts),
            value=units * price if price is not None else None,
        )

    for broker_id, overlap_note in folio_broker_overlaps(ledger, rep, h.instrument_id):
        reasons.append(
            make_reason(
                POSSIBLE_DOUBLE_COUNT,
                value=market_value,
                detail=overlap_note,
                link_path=f"/settings?tab=family&account={broker_id}",
                link_label="Choose the fund folio",
            )
        )

    link_note = getattr(h, "demat_link_note", None)
    if link_note:
        link_account_id = getattr(h, "demat_link_account_id", None)
        link = "/settings?tab=family" + (
            f"&account={link_account_id}" if link_account_id else ""
        )
        link_lots = [lot for lot in lots if getattr(lot, "link_note", None)]
        reasons.append(
            make_reason(
                DEMAT_LINK_UNVERIFIED,
                count=max(1, len(link_lots)),
                value=market_value,
                detail=link_note,
                link_path=link,
                link_label="Choose the demat",
            )
        )

    # Price reasons: missing only when there is no price at all; an old price is old, not missing.
    if price is None and market_value is None and (h.units > _ZERO or getattr(h, "pending_bonus_units", _ZERO) > _ZERO):
        reasons.append(make_reason(PRICE_MISSING))
    else:
        if kind == "custom" and price_date is not None and price_date < ledger.as_of:
            reasons.append(make_reason(CUSTOM_PRICE_OLD, value=market_value))
        elif (
            price is not None
            and price_date is not None
            and price_source != "ledger"
            and price_is_stale(kind, price_date, ledger.as_of, staleness_days=staleness_days)
        ):
            reasons.append(make_reason(PRICE_STALE, value=market_value))
        if price is not None and sgb_price_estimated_for(ledger, h.instrument_id, price_source):
            reasons.append(make_reason(SGB_PRICE_ESTIMATED, value=market_value))

    # Event/disposal reasons come from the same rule as returns_left_out(), never a second scan.
    from chavanni.core.analytics.returns import returns_left_out

    left = left_out if left_out is not None else returns_left_out(ledger, rep, pan=pan, bucket=bucket)
    scope_codes = set(left.reasons.get(h.instrument_id, ()))
    event_codes = set(scope_codes)
    # A linked merger leaves one fund's own XIRR out, although the cost it carried is known: that is
    # no reason to call the holding's cost or date unknown.
    for code in getattr(h, "xirr_left_out_reasons", ()):
        if code in (COST_UNKNOWN, PURCHASE_DATE_UNKNOWN):
            continue
        if code == CORPORATE_ACTION_SIDE and CORPORATE_ACTION_SIDE not in scope_codes:
            continue
        event_codes.add(code)
    if price is not None:
        event_codes.discard(PRICE_MISSING)
    event_details = _event_reason_breakdown_for_instrument(
        ledger,
        h.instrument_id,
        pan,
        bucket,
        rep=rep,
        breakdowns=(
            event_breakdown_map
            if event_breakdown_map is not None
            else event_reason_breakdowns(ledger, rep, pan=pan, bucket=bucket)
        ),
    )
    covered = {r.code for r in reasons}
    for code in event_codes:
        if code in covered:
            continue
        if code == SALE_PRICE_UNKNOWN and code in event_details:
            reasons.append(event_details[code])
        elif code == DISPOSAL_VALUE_UNKNOWN and code in event_details:
            reasons.append(event_details[code])
        elif code == UNMATCHED_DISPOSAL and code in event_details:
            reasons.append(event_details[code])
        elif code == PRICE_MISSING:
            reasons.append(make_reason(PRICE_MISSING))
        elif code in (COST_UNKNOWN, PURCHASE_DATE_UNKNOWN):
            reasons.append(
                make_reason(
                    code,
                    value=market_value if code == COST_UNKNOWN else None,
                    detail=_unquoted(reasons, getattr(h, "quality_note", None)),
                )
            )
        elif code in _REASON_SPECS:
            reasons.append(make_reason(code, value=market_value))
        covered.add(code)

    # Reconcile mismatches for this instrument (including statement-only or sold-out units).
    reasons.extend(mismatch_reasons(ledger, reconcile_rows, instrument_id=h.instrument_id, pan=pan))
    return build_quality(
        reasons,
        pan_id=pan_id,
        instrument_id=h.instrument_id,
    )


def _unquoted(reasons: Collection[QualityReason], detail: str | None) -> str | None:
    """`detail`, or None when another reason already quotes it."""
    return None if detail and any(r.detail and detail in r.detail for r in reasons) else detail


def _add_bonus_stripping(
    reasons: list[QualityReason], notes: Collection[str], *, value: Decimal | None, count: int = 1
) -> None:
    """Add the bonus-stripping reason, with its note unless another reason already quotes it."""
    detail = _unquoted(reasons, next(iter(notes))) if len(notes) == 1 else None
    reasons.append(make_reason(BONUS_STRIPPING, count=count, value=value, detail=detail))


def _statement_bonus_fix_link(instrument_id: int | None, credit_date) -> tuple[str, str]:
    path = f"/holdings?instrument={int(instrument_id)}"
    if credit_date is not None:
        path += f"&bonus_credit={credit_date.isoformat()}"
    return path, "Save bonus with record date"


def _split_notes(row) -> tuple[str | None, str | None]:
    """A row's note about its term or class, and its bonus-stripping note (`rule_note` joins both)."""
    bonus = getattr(row, "bonus_stripping_note", None)
    note = unverified_rule_note(getattr(row, "rule_note", None))
    demat = getattr(row, "demat_link_note", None)
    if note and demat:
        note = note.replace(demat, "").strip() or None
    if note and bonus:
        note = note.removesuffix(bonus).strip() or None
    return note, bonus


def realized_row_quality(
    ledger, row, *, pan_id: str | None = None, staleness_days: Mapping[str, int] | None = None
) -> Quality:
    """Quality of one complete realized-gain row (all of the row's own reasons)."""
    reasons: list[QualityReason] = []
    value = row.sale_consideration
    guessed = _is_guessed(row)
    rule_note, bonus_note = _split_notes(row)
    if guessed:
        reasons.append(
            make_reason(CLASSIFICATION_GUESSED, value=value, detail=rule_note)
        )
    elif rule_note:
        reasons.append(
            make_reason(HOLDING_PERIOD_UNVERIFIED, value=value, detail=rule_note)
        )
    demat_note = getattr(row, "demat_link_note", None)
    if demat_note:
        account_id = getattr(row, "demat_link_account_id", None)
        link = "/settings?tab=family" + (f"&account={account_id}" if account_id else "")
        reasons.append(
            make_reason(
                DEMAT_LINK_UNVERIFIED,
                value=value,
                detail=demat_note,
                link_path=link,
                link_label="Choose the demat",
            )
        )
    if bonus_note:
        _add_bonus_stripping(reasons, {bonus_note}, value=value)
    if SEGREGATION_COST_RULE_ID in tuple(getattr(row, "rule_ids", ()) or ()):
        reasons.append(
            make_reason(
                SEGREGATION_COST_UNVERIFIED,
                value=value,
                detail=SEGREGATION_COST_NOTE,
            )
        )
    if getattr(row, "unsupported", False):
        reasons.append(
            make_reason(
                TAX_RULE_UNSUPPORTED,
                value=value,
                detail=getattr(row, "unsupported_note", None),
            )
        )
    if getattr(row, "section", None) == "112A" and fmv_2018_missing(
        ledger,
        row.instrument_id,
        getattr(row, "acq_date", None),
        getattr(row, "split_date", None),
        fmv_2018_per_unit=getattr(row, "fmv_2018_per_unit", None),
        fmv_2018_carried=getattr(row, "fmv_2018_carried", False),
        fmv_2018_source_instrument_id=getattr(
            row, "fmv_2018_source_instrument_id", None
        ),
    ):
        reasons.append(
            make_reason(
                FMV_2018_MISSING,
                value=value,
                link_path=fmv_2018_fix_link(
                    getattr(row, "fmv_2018_source_instrument_id", None) or row.instrument_id
                ),
            )
        )
    link_path = link_label = None
    if getattr(row, "bonus_stripping_pending", False):
        link_path, link_label = _statement_bonus_fix_link(
            getattr(row, "instrument_id", None),
            getattr(row, "bonus_stripping_credit_date", None),
        )
    return build_quality(
        reasons,
        pan_id=pan_id,
        link_path=link_path,
        link_label=link_label,
    )


def incomplete_row_quality(row, *, pan_id: str | None = None) -> Quality:
    """Quality of one left-out sale: the gain cannot be given, so the state is unknown."""
    # The bonus-stripping note says why this sale matters to the bonus units; it goes with the
    # first reason, because a left-out sale has no figure for the rule to change.
    bonus_note = getattr(row, "bonus_stripping_note", None)
    sale_price_note = getattr(row, "sale_price_note", None)
    first_detail = " ".join(
        part for part in (sale_price_note, bonus_note) if part
    ) or None
    reasons = [
        make_reason(
            code,
            value=row.sale_consideration,
            detail=first_detail if i == 0 else None,
        )
        for i, code in enumerate(row.reasons)
    ]
    if _is_guessed(row):
        reasons.append(make_reason(CLASSIFICATION_GUESSED, value=row.sale_consideration))
    if getattr(row, "unsupported", False) and not (
        {CUSTOM_ASSET_TAX_UNSUPPORTED}
        & set(getattr(row, "reasons", ()))
    ):
        reasons.append(
            make_reason(
                TAX_RULE_UNSUPPORTED,
                value=row.sale_consideration,
                detail=getattr(row, "unsupported_note", None),
            )
        )
    link_path = link_label = None
    if getattr(row, "bonus_stripping_pending", False):
        link_path, link_label = _statement_bonus_fix_link(
            getattr(row, "instrument_id", None),
            getattr(row, "bonus_stripping_credit_date", None),
        )
    if SEGREGATION_COST_RULE_ID in tuple(getattr(row, "rule_ids", ()) or ()):
        reasons.append(
            make_reason(
                SEGREGATION_COST_UNVERIFIED,
                detail=SEGREGATION_COST_NOTE,
            )
        )
    return build_quality(
        reasons,
        figure_known=False,
        pan_id=pan_id,
        link_path=link_path,
        link_label=link_label,
    )


def _sale_reason_rollup(
    ledger, report, *, pan_id: str | None, tax: bool, figure: str | None = None
) -> list[QualityReason]:
    """Aggregate tax-row reasons by reason, counting each sale once and summing its affected slices."""
    if figure is None:
        figure = "tax_totals" if tax else "realized_gains"
    allowed = FIGURE_REASON_CODES[figure]
    grouped: dict[str, dict[str, object]] = {}

    def add(
        code: str,
        sale_id: int,
        value: Decimal | None,
        detail: str | None,
        link_path: str | None = None,
        link_label: str | None = None,
    ) -> None:
        if code not in allowed:
            return
        slot = grouped.setdefault(
            code,
            {
                "sales": set(),
                "value": _ZERO,
                "unknown": False,
                "details": set(),
                "links": [],
            },
        )
        links: list[tuple[str | None, str | None]] = slot["links"]  # type: ignore[assignment]
        if link_path and link_path not in {p for p, _label in links}:
            links.append((link_path, link_label))
        sales: set[int] = slot["sales"]  # type: ignore[assignment]
        sales.add(sale_id)
        if value is None:
            slot["unknown"] = True
        else:
            slot["value"] = Decimal(slot["value"]) + value  # type: ignore[arg-type]
        if detail and detail.strip():
            details: set[str] = slot["details"]  # type: ignore[assignment]
            details.add(detail.strip())

    for row in report.rows:
        qrow = realized_row_quality(ledger, row, pan_id=pan_id)
        sale_id = int(getattr(row, "sell_event_id", id(row)))
        for r in qrow.reasons:
            add(
                r.code,
                sale_id,
                row.sale_consideration,
                r.detail,
                r.link_path,
                r.link_label,
            )
    for ir in report.incomplete_rows:
        qir = incomplete_row_quality(ir, pan_id=pan_id)
        sale_id = int(getattr(ir, "sell_event_id", id(ir)))
        for r in qir.reasons:
            add(
                r.code,
                sale_id,
                ir.sale_consideration,
                r.detail,
                r.link_path,
                r.link_label,
            )

    out: list[QualityReason] = []
    for code, slot in grouped.items():
        sales = slot["sales"]
        details = slot["details"]
        links = slot["links"]  # type: ignore[assignment]
        link_path, link_label = links[0] if links else (None, None)
        out.append(
            QualityReason(
                code=code,
                count=max(1, len(sales)),  # type: ignore[arg-type]
                value=None if slot["unknown"] else Decimal(slot["value"]),  # type: ignore[arg-type]
                detail=next(iter(details)) if len(details) == 1 else None,  # type: ignore[arg-type]
                link_path=link_path,
                link_label=link_label,
            )
        )
    return out


def gains_report_quality(
    ledger,
    report,
    *,
    pan_id: str | None = None,
    tax: bool = False,
    figure: str | None = None,
) -> Quality:
    """Quality of the realized gains totals (or the tax estimate built on them)."""
    figure = figure or ("tax_totals" if tax else "realized_gains")
    reasons = sorted(
        _sale_reason_rollup(ledger, report, pan_id=pan_id, tax=tax, figure=figure),
        key=lambda r: _reason_sort(r.code),
    )
    if tax and getattr(report, "estimate_note", None):
        # One explanation, not two (#21/#117): the model's tax note carries the report's
        # estimate_note instead of the UI adding a second banner.
        assigned = False
        updated: list[QualityReason] = []
        for r in reasons:
            if r.code in (CLASSIFICATION_GUESSED, HOLDING_PERIOD_UNVERIFIED, BONUS_STRIPPING):
                if not assigned:
                    updated.append(replace(r, detail=report.estimate_note))
                    assigned = True
                else:
                    updated.append(replace(r, detail=None))
            else:
                updated.append(r)
        reasons = updated
    has_complete = bool(report.rows)
    has_incomplete = bool(report.incomplete_rows)
    # No sales in the year is a known ₹0, exact. All left out is unknown; some left out leaves
    # a known partial total (incomplete).
    figure_known = has_complete or not has_incomplete
    merged = merge_reasons(reasons_for_figure(figure, reasons))
    state = _state_of(merged, figure_known=figure_known, cap_unknown=figure_known)
    link_path = link_label = None
    if state != EXACT:
        for r in merged:
            lk_p, lk_l = _reason_link_for(r)
            if lk_p:
                link_path, link_label = lk_p, lk_l
                break
    if state != EXACT and any(r.code == BONUS_STRIPPING for r in merged):
        for row in getattr(report, "rows", ()):
            if getattr(row, "bonus_stripping_pending", False):
                link_path, link_label = _statement_bonus_fix_link(
                    getattr(row, "instrument_id", None),
                    getattr(row, "bonus_stripping_credit_date", None),
                )
                break
    note = _figure_note(
        figure,
        state,
        merged,
        empty=False,
        empty_note=None,
        figure_known=figure_known,
    )
    return Quality(
        state=state,
        reasons=merged,
        label=_label_for(state, merged),
        note=note,
        link_path=link_path,
        link_label=link_label,
    )


def harvest_candidate_quality(
    ledger,
    cand,
    *,
    pan_id: str | None = None,
    staleness_days: Mapping[str, int] | None = None,
    classification_guessed: bool = False,
) -> Quality:
    reasons: list[QualityReason] = []
    value = getattr(cand, "market_value", None)
    guessed = classification_guessed or _is_guessed(cand)
    rule_note, bonus_note = _split_notes(cand)
    price_date = getattr(cand, "price_date", None)
    if price_date is not None and price_is_stale(
        getattr(cand, "kind", None), price_date, ledger.as_of, staleness_days=staleness_days
    ):
        reasons.append(make_reason(PRICE_STALE, value=value))
    if guessed:
        reasons.append(make_reason(CLASSIFICATION_GUESSED, value=value, detail=rule_note))
    elif rule_note:
        reasons.append(
            make_reason(HOLDING_PERIOD_UNVERIFIED, value=value, detail=rule_note)
        )
    if bonus_note:
        _add_bonus_stripping(reasons, {bonus_note}, value=value)
    if fmv_2018_missing(
        ledger,
        cand.instrument_id,
        getattr(cand, "acq_date", None),
        getattr(cand, "split_date", None),
        fmv_2018_per_unit=getattr(cand, "fmv_2018_per_unit", None),
        fmv_2018_carried=getattr(cand, "fmv_2018_carried", False),
        fmv_2018_source_instrument_id=getattr(
            cand, "fmv_2018_source_instrument_id", None
        ),
    ):
        reasons.append(
            make_reason(
                FMV_2018_MISSING,
                value=value,
                link_path=fmv_2018_fix_link(
                    getattr(cand, "fmv_2018_source_instrument_id", None) or cand.instrument_id
                ),
            )
        )
    return build_quality(
        reasons,
        pan_id=pan_id,
    )


def harvest_suggestion_quality(
    ledger,
    suggestion,
    *,
    pan_id: str | None = None,
    staleness_days: Mapping[str, int] | None = None,
) -> Quality:
    """Quality of one harvesting suggestion from the shared model (price, class, term, FMV)."""
    reasons: list[QualityReason] = []
    value = getattr(suggestion, "sale_amount", None)
    price_date = getattr(suggestion, "price_date", None)
    if price_date is not None and price_is_stale(
        getattr(suggestion, "kind", None),
        price_date,
        ledger.as_of,
        staleness_days=staleness_days,
    ):
        reasons.append(make_reason(PRICE_STALE, value=value))
    rule_notes = list(getattr(suggestion, "rule_notes", ()) or ())
    rule_note = unverified_rule_note("; ".join(rule_notes)) if rule_notes else None
    guessed = _is_guessed(suggestion)
    if guessed:
        reasons.append(
            make_reason(CLASSIFICATION_GUESSED, value=value, detail=rule_note)
        )
    elif rule_note:
        if "another demat" in rule_note.lower():
            reasons.append(
                make_reason(
                    DEMAT_LINK_UNVERIFIED,
                    value=value,
                    detail=rule_note,
                    link_path="/settings?tab=family",
                    link_label="Choose the demat",
                )
            )
        else:
            reasons.append(
                make_reason(HOLDING_PERIOD_UNVERIFIED, value=value, detail=rule_note)
            )
    bonus_note = getattr(suggestion, "bonus_stripping_note", None)
    bonus_adjustment = getattr(suggestion, "bonus_stripping_adjustment", None)
    if bonus_note or bonus_adjustment:
        _add_bonus_stripping(
            reasons,
            {bonus_note} if bonus_note else set(),
            value=value,
        )
    sold_lots = list(getattr(suggestion, "sold_lots", ()) or ())
    missing_fmv = 0
    missing_source: int | None = None
    for slot in sold_lots:
        acq_date, split_date = slot[0], slot[1]
        carried_fmv = slot[2] if len(slot) > 2 else None
        carried_flag = bool(slot[3]) if len(slot) > 3 else False
        source_inst = slot[4] if len(slot) > 4 else None
        if fmv_2018_missing(
            ledger,
            suggestion.instrument_id,
            acq_date,
            split_date,
            fmv_2018_per_unit=carried_fmv,
            fmv_2018_carried=carried_flag,
            fmv_2018_source_instrument_id=source_inst,
        ):
            missing_fmv += 1
            if missing_source is None:
                missing_source = source_inst
    if missing_fmv:
        reasons.append(
            make_reason(
                FMV_2018_MISSING,
                count=missing_fmv,
                value=value,
                link_path=fmv_2018_fix_link(missing_source or suggestion.instrument_id),
            )
        )
    rule_ids = tuple(getattr(suggestion, "rule_ids", ()) or ())
    if rule_ids:
        from chavanni.core.tax.rules import get_rule

        if any(get_rule(rid).unsupported for rid in rule_ids):
            reasons.append(make_reason(TAX_RULE_UNSUPPORTED, value=value))
    return build_quality(reasons, pan_id=pan_id)


def returns_quality(
    left_out,
    holdings: Collection,
    holding_qualities: Mapping[int, Quality],
    *,
    ledger,
    reconcile_rows,
    pan: str | None = None,
    mode: str = "xirr",
    figure_known: bool = True,
    empty: bool = False,
    pan_id: str | None = None,
    has_events: bool = True,
) -> Quality:
    """Quality of XIRR or TWR from the one `returns_left_out` rule (#17 decision 2).

    XIRR/TWR carry what `returns_left_out` gives for that figure, plus price_stale and
    units_mismatch for what is counted, sold-out holdings included. Nothing tax-only or cost-only spreads here.
    """
    if empty:
        return empty_quality("No holdings yet — there is nothing to judge.")
    figure = "twr" if mode == "twr" else "xirr"
    mode_reasons = left_out.twr_reasons if mode == "twr" else left_out.reasons
    excluded_ids = set(mode_reasons)
    holdings_by_id = {h.instrument_id: h for h in holdings}
    raw: list[QualityReason] = []
    for inst_id, codes in mode_reasons.items():
        for code in codes:
            if code not in FIGURE_REASON_CODES[figure]:
                continue
            q = holding_qualities.get(inst_id)
            match = next((r for r in q.reasons if r.code == code), None) if q else None
            if match is not None:
                raw.append(match)
            else:
                val = holdings_by_id.get(inst_id).market_value if inst_id in holdings_by_id else None
                raw.append(make_reason(code, count=1, value=None if code == PRICE_MISSING else val))
    # Doubtful inputs on what is counted (not what was left out).
    for inst_id, q in holding_qualities.items():
        if inst_id in excluded_ids:
            continue
        for r in q.reasons:
            if r.code == PRICE_STALE:
                raw.append(r)
    counted = {ev.instrument_id for ev in ledger.events} - excluded_ids
    raw.extend(mismatch_reasons(ledger, reconcile_rows, pan=pan, only=counted))
    filtered = merge_reasons(reasons_for_figure(figure, raw))
    state = _state_of(filtered, figure_known=figure_known, cap_unknown=figure_known)
    link_path = link_label = None
    if state != EXACT:
        for r in filtered:
            lk_p, lk_l = _reason_link_for(r)
            if lk_p:
                link_path, link_label = lk_p, lk_l
                break
    note = _figure_note(
        figure,
        state,
        filtered,
        empty=False,
        empty_note=None,
        figure_known=figure_known,
    )
    if figure_known and filtered and all(r.code in (PRICE_STALE, UNITS_MISMATCH) for r in filtered):
        # Nothing is left out: these instruments count with the units and price the app has.
        note = " ".join(
            [f"{figure.upper()} counts every instrument, but not every input is certain."]
            + [_reason_sentence(r) for r in filtered]
        )
    if not figure_known and not filtered:
        note = "No return can be worked out for these flows."
    return Quality(
        state=state,
        reasons=filtered,
        label=_label_for(state, filtered),
        note=note,
        link_path=link_path,
        link_label=link_label,
    )


# ----------------------------------------------------------------------------------------------
# Dates and provenance
# ----------------------------------------------------------------------------------------------


def provenance_dates(ledger, holdings_list, *, pan: str | None = None) -> dict[str, object]:
    """Price, statement and import dates and fund look-through months for the API and MCP.

    `statement_dates` is the statement's own date (latest coverage end or snapshot date) per
    source, only from accounts in the caller's scope. `import_dates` is when those files were
    imported, under its own name and with the same scope. Web and MCP return identical payloads.
    """
    price_dates = sorted(
        {h.price_date.isoformat() for h in holdings_list if getattr(h, "price_date", None)}
    )
    if pan:
        scoped_accounts = {
            a.id for a in ledger.accounts.values() if getattr(a, "owner_pan", None) == pan
        }
    else:
        scoped_accounts = set(ledger.accounts)
    statement_dates: dict[str, date] = {}
    for snap in ledger.snapshots:
        if snap.account_id not in scoped_accounts:
            continue
        prev = statement_dates.get(snap.source_kind)
        if prev is None or snap.as_of > prev:
            statement_dates[snap.source_kind] = snap.as_of
    import_dates: dict[str, date] = {}
    for cov in getattr(ledger, "import_coverage", ()):
        if cov.account_id not in scoped_accounts:
            continue
        if cov.coverage_end is not None:
            prev = statement_dates.get(cov.source_kind)
            if prev is None or cov.coverage_end > prev:
                statement_dates[cov.source_kind] = cov.coverage_end
        if cov.import_date is not None:
            prev_i = import_dates.get(cov.source_kind)
            if prev_i is None or cov.import_date > prev_i:
                import_dates[cov.source_kind] = cov.import_date
    held_ids = {h.instrument_id for h in holdings_list}
    look_through_dates = []
    for inst_id in sorted(held_ids):
        rows = ledger.mf_holdings.get(inst_id) or []
        if not rows:
            continue
        limit_month = ledger.as_of.strftime("%Y-%m")
        months: list[str] = []
        for r in rows:
            m = str(r.month or "").strip()
            match = re.fullmatch(r"(\d{4})-(\d{2})", m)
            if not match:
                continue
            year, mon = int(match.group(1)), int(match.group(2))
            if year < 1900 or year > 9999 or not 1 <= mon <= 12:
                continue
            key = f"{year:04d}-{mon:02d}"
            if key <= limit_month:
                months.append(key)
        months = sorted(set(months))
        sources = sorted({r.source for r in rows})
        look_through_dates.append(
            {
                "instrument_id": inst_id,
                "months": months,
                "latest_month": months[-1] if months else None,
                "sources": sources,
            }
        )
    return {
        "price_dates": price_dates,
        "statement_dates": {k: d.isoformat() for k, d in sorted(statement_dates.items())},
        "import_dates": {k: d.isoformat() for k, d in sorted(import_dates.items())},
        "look_through_dates": look_through_dates,
    }
