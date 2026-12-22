"""Bonus stripping: s.94(8) of the 1961 Act / s.175(9)-(10) of the 2025 Act (issue #62).

# See docs/tax-rules.md#bonus-stripping

One rule, worked out inside the replay after all events of each day, per person (PAN) and
instrument across all of that person's accounts:

- the three-month purchase window and nine-month sale window count from the action's record date,
  or from its ex-date when no record date was entered (and the row says so);
- units of a mutual fund/ETF are covered every year; shares and other securities from FY 2022-23
  (AY 2023-24);
- "still held" means held at the end of the sale day after every sale of that day, whatever order
  the sales were entered in. A sale of 150 that leaves 50 bonus units still held gives the ignored
  loss to those 50 only;
- a sale between the record date and the bonus allotment date counts the bonus units that are due
  as held (the reading that does not understate tax, marked not verified);
- the ignored loss is added to the bonus units still held at the end of that day (open lots and
  units due but not yet allotted alike), in proportion to their number. Where two bonus actions
  would both catch the same loss, the earlier action takes it once. Spreading over several bonus
  lots is not settled by any source, so it is marked not verified;
- bonus units that left by a transfer still count as held if the same PAN has an incoming transfer
  of that share within the window. The lot that should carry the loss cannot be identified until
  issue #24 carries lots across transfers, so the loss is ignored and the row says the amount was
  not added to any lot yet and the cost must be checked by hand. A transfer out with no incoming
  transfer in the PAN means the units are gone: the rule does not apply, with a note;
- if the original lot's cost or purchase date is unknown, the ignored loss is unknown, so the
  bonus units that would carry it are marked cost unknown (never zero) and a later sale of them is
  incomplete like any other unknown cost. If the rule certainly cannot apply (outside the 9 months,
  no bonus unit held, purchase date known outside the 3 months), nothing changes;
- a split or consolidation between the dates scales both original and bonus units (not a bonus);
  a demerger scales the bonus lot's cost, including the added loss, through the normal replay;
- a sale matched to a lot whose sale price is unknown stays unknown: no adjustment is invented;
- an intraday/speculative match is not a sale of an original lot and is left alone.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import ROUND_FLOOR, Decimal
from fractions import Fraction

from chavanni.core.account_labels import account_label as format_account_label
from chavanni.core.ledger.models import (
    ONE,
    ZERO,
    BonusEffect,
    ClosedLotMatch,
    CorporateAction,
    Ledger,
    OpenLot,
    ReplayResult,
)
from chavanni.core.ledger.quality import (
    effective_fmv_2018_per_unit,
    is_bonus_credit,
)
from chavanni.core.rounding import PAISE, to_paisa, without_noise
from chavanni.core.tax.rules import (
    TaxRuleDecision,
    account_holds_in_demat,
    add_months,
    classify_disposal,
    grandfathering_applies,
    lot_is_gain,
)

BONUS_STRIPPING_RULE_REF = "docs/tax-rules.md#bonus-stripping"
BONUS_STRIPPING_RULE_STATUS = "not_verified"

# Up to FY 2021-22 only units (mutual fund and UTI units) were covered; from FY 2022-23 shares
# and other securities too. See docs/tax-rules.md#bonus-stripping.
SECURITIES_FIRST_FY = "2022-23"
UNIT_KINDS = frozenset({"mutual_fund", "etf"})

# Link rules for a statement bonus credit (#125 fix round):
# - the bonus action is the latest one (by earlier of ex-date and record date) on or before the
#   credit date, and the credit is at most 60 days after the later of the action's ex-date and
#   allotment date;
# - the action explains credits account by account, in date order, up to the units it credits to
#   that account; a remainder under one unit is dropped as whole-share rounding.
STATEMENT_BONUS_CREDIT_LINK_DAYS = 60
# The record date can be up to 31 days before the statement credit date, so the unsaved-credit
# warning covers sales from 31 days before the credit through 9 months after it.
STATEMENT_BONUS_CREDIT_WARNING_LOOKBACK_DAYS = 31
# The prefill ratio only uses small whole numbers (both at most 10).
BONUS_PREFILL_MAX_RATIO_PART = 10


def _money(value: Decimal) -> str:
    return f"{value:,.2f}"


def _plain(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _join_notes(*notes: str | None) -> str | None:
    kept = list(dict.fromkeys(n for n in notes if n))
    return " ".join(kept) if kept else None


def indian_fy(d: date) -> str:
    start = d.year if d.month >= 4 else d.year - 1
    return f"{start}-{(start + 1) % 100:02d}"


def bonus_stripping_applies(instrument_kind: str, sale_date: date) -> bool:
    """Units every year; shares and other securities from FY 2022-23."""
    if instrument_kind in UNIT_KINDS:
        return True
    return indian_fy(sale_date) >= SECURITIES_FIRST_FY


def effective_record_date(ca: CorporateAction) -> tuple[date, bool]:
    """(date the rule's limits count from, True when the ex-date was used as fallback)."""
    if ca.record_date is not None:
        return ca.record_date, False
    return ca.ex_date, True


def _buy_window_start(record_date: date) -> date:
    return add_months(record_date, -3)


def _sale_window_end(record_date: date) -> date:
    return add_months(record_date, 9)


def _in_buy_window(acq_date: date, record_date: date, ca: CorporateAction) -> bool:
    # Inclusive of the day exactly 3 months before the record date, before the record date, and
    # before the ex-date (a lot bought on/after the ex-date does not receive the bonus in the app).
    return _buy_window_start(record_date) <= acq_date < record_date and acq_date < ca.ex_date


def _in_sale_window(sell_date: date, record_date: date) -> bool:
    # Inclusive of the day exactly 9 months after the record date. A sale on the record date (or
    # between the ex-date and a later record date) is not "after" it, so its loss stays allowed;
    # docs/tax-rules.md#bonus-stripping states this reading is not verified.
    return record_date < sell_date <= _sale_window_end(record_date)


@dataclass(frozen=True, slots=True)
class StatementBonusCredit:
    """One bonus credit that came in through a statement (a bonus narration or a CAS BONUS row)."""

    event_id: int
    account_id: int
    instrument_id: int
    credit_date: date
    units: Decimal


BONUS_EVENT_TYPES = frozenset({"TRANSFER_IN", "BUY"})


def is_statement_bonus_credit_event(ev) -> bool:
    """A statement's own bonus row. Statements give no cost for one, so a row with a cost is one the
    user edited: it counts as what they entered, also when they turned it into a purchase.

    A CDSL bonus row changed to BUY at zero and a CAS BONUS row (also stored as BUY) are the same
    thing: the narration/marker makes it a bonus credit, never a zero-cost purchase nobody priced.
    """
    return (
        ev.event_type in BONUS_EVENT_TYPES
        and abs(ev.quantity) > ZERO
        and ev.amount == ZERO
        and ev.fees == ZERO
        and is_bonus_credit(ev.detail)
    )


def _split_factor(action: CorporateAction, actions: Sequence[CorporateAction], on: date) -> Fraction:
    """How many units on `on` one unit at this bonus's ex-date has become through splits."""
    factor = Fraction(1)
    for ca in actions:
        if (
            ca.action_kind == "SPLIT"
            and ca.instrument_id == action.instrument_id
            and action.ex_date < ca.ex_date <= on
            and ca.ratio_num > ZERO
            and ca.ratio_den > ZERO
        ):
            factor *= Fraction(ca.ratio_num) / Fraction(ca.ratio_den)
    return factor


def _as_decimal(value: Fraction) -> Decimal:
    return Decimal(value.numerator) / Decimal(value.denominator)


def _claim_statement_credit(
    *,
    action: CorporateAction,
    credit_units: Decimal,
    account_id: int,
    broker_accounts: Sequence[int],
    effect_units: Mapping[tuple[int, int], Decimal],
    explained: dict[tuple[int, int], Fraction],
    at_credit: Fraction = Fraction(1),
    at_effect: Fraction = Fraction(1),
    final: Fraction = Fraction(1),
) -> tuple[Decimal, Decimal, dict[int, Decimal]]:
    """The ONE rule for which accounts' shares explain a statement credit.

    A credit belongs first to the account the statement put it in and then to the same person's
    broker accounts (where shares bought through a broker live). Each account's effect explains
    credits up to its units, in date order; any surplus is attributed to the first account that
    could explain it, and a remainder under one unit is dropped as whole-share rounding. Bonus
    credits pass split factors so units are compared as of the credit date and reported as of the
    day the bonus is credited. Returns (linked units, remaining units, compared units per account).
    """
    left = Fraction(credit_units) / at_credit
    compared: dict[int, Fraction] = {}
    surplus_account = account_id
    for aid in (account_id, *broker_accounts):
        key = (action.id, aid)
        units = Fraction(effect_units.get(key, ZERO)) / at_effect
        if units <= 0:
            continue
        if not compared:
            surplus_account = aid
        used = explained.get(key, Fraction(0))
        linked_here = min(left, max(Fraction(0), units - used))
        explained[key] = used + linked_here
        left -= linked_here
        compared[aid] = linked_here
    if left:
        compared[surplus_account] = compared.get(surplus_account, Fraction(0)) + left
    remaining = _as_decimal(left * at_credit)
    linked = credit_units - remaining
    if remaining < ONE:
        remaining = ZERO
    return (
        linked,
        remaining,
        {aid: _as_decimal(units * final) for aid, units in compared.items() if units},
    )


def statement_bonus_credit_action(
    *,
    credit_date: date,
    credit_units: Decimal,
    account_id: int,
    instrument_id: int,
    actions: Sequence[CorporateAction],
    effect_units: Mapping[tuple[int, int], Decimal],
    explained: dict[tuple[int, int], Fraction],
    broker_accounts: Sequence[int] = (),
) -> tuple[CorporateAction | None, Decimal, Decimal, dict[int, Decimal]]:
    """The ONE link from a statement bonus credit to its saved bonus action (#125).

    For each account and share, the latest saved bonus action whose earlier date of ex-date and
    record date is on or before the credit date, with the credit at most 60 days after the later
    of its ex-date and allotment date. That bonus explains credits account by account in date
    order up to the units it credits to the account; a remainder under one unit is dropped as
    rounding. Shares bought through a broker have their bonus in the broker's account, while the
    depository reports the credit: a demat credit that its own account doesn't explain is explained
    by `broker_accounts`, the same person's. `effect_units` are units as of the day the bonus is
    credited (or the credit date, if earlier), `explained` units as of the ex-date.
    Returns (action, linked units, remaining units, the credit per account it was compared with, in
    units as of the day the bonus is credited).
    """
    candidates: list[tuple[tuple[date, date, date, int], CorporateAction]] = []
    for action in actions:
        if action.action_kind != "BONUS" or action.instrument_id != instrument_id:
            continue
        record = action.record_date or action.ex_date
        effective = min(action.ex_date, record)
        if effective > credit_date:
            continue
        later = max(action.ex_date, action.allotment_date or action.ex_date)
        if credit_date > later + timedelta(days=STATEMENT_BONUS_CREDIT_LINK_DAYS):
            continue
        order = (effective, action.ex_date, record, action.id)
        candidates.append((order, action))
    if not candidates:
        return None, ZERO, credit_units, {}
    # Exact match only: when an open bonus's remaining units equal this credit exactly, the
    # credit belongs to that bonus (oldest if several). In every other case keep main's matching
    # unchanged (#138).
    tolerance = Fraction(1, 10**8)
    credit_fraction = Fraction(credit_units)
    exact: list[tuple[tuple[date, date, date, int], CorporateAction]] = []
    for order, action in candidates:
        credited_on = action.allotment_date or action.ex_date
        at_credit = _split_factor(action, actions, credit_date)
        at_effect = _split_factor(action, actions, min(credit_date, credited_on))
        open_units = Fraction(0)
        seen_account = False
        for aid in (account_id, *broker_accounts):
            key = (action.id, aid)
            units = Fraction(effect_units.get(key, ZERO)) / at_effect
            if units <= 0:
                continue
            seen_account = True
            used = explained.get(key, Fraction(0))
            if units > used:
                open_units += units - used
        if not seen_account or open_units <= 0:
            continue
        if abs(open_units * at_credit - credit_fraction) <= tolerance:
            exact.append((order, action))
    _, action = (min(exact, key=lambda item: item[0]) if exact else max(candidates, key=lambda item: item[0]))
    credited_on = action.allotment_date or action.ex_date
    at_credit = _split_factor(action, actions, credit_date)
    at_effect = _split_factor(action, actions, min(credit_date, credited_on))
    final = _split_factor(action, actions, credited_on)
    linked, remaining, compared = _claim_statement_credit(
        action=action,
        credit_units=credit_units,
        account_id=account_id,
        broker_accounts=broker_accounts,
        effect_units=effect_units,
        explained=explained,
        at_credit=at_credit,
        at_effect=at_effect,
        final=final,
    )
    return action, linked, remaining, compared


def unlinked_statement_bonus_credits(
    ledger: Ledger,
    replay: ReplayResult | None = None,
    *,
    instrument_id: int | None = None,
    pan: str | None = None,
) -> list[StatementBonusCredit]:
    """Statement bonus credits not fully explained by a saved bonus action, in date order."""
    if replay is None:
        from chavanni.core.ledger.engine import replay_lots

        replay = replay_lots(ledger)
    remaining_map = getattr(replay, "statement_bonus_credit_remaining_units", {}) or {}
    allowed_instruments: set[int] | None = None
    if instrument_id is not None:
        from chavanni.core.ledger.engine import connected_shares

        allowed_instruments = connected_shares(ledger, {instrument_id})
    out: list[StatementBonusCredit] = []
    for ev in ledger.events:
        if allowed_instruments is not None and ev.instrument_id not in allowed_instruments:
            continue
        if not is_statement_bonus_credit_event(ev):
            continue
        acc = ledger.accounts.get(ev.account_id)
        if acc is None or acc.status == "superseded" or acc.superseded_by is not None:
            continue
        if pan is not None and acc.owner_pan != pan:
            continue
        units = remaining_map.get(ev.id, abs(ev.quantity))
        if units <= ZERO:
            continue
        out.append(
            StatementBonusCredit(
                event_id=ev.id,
                account_id=ev.account_id,
                instrument_id=ev.instrument_id,
                credit_date=ev.trade_date,
                units=units,
            )
        )
    out.sort(key=lambda c: (c.credit_date, c.event_id))
    return out


@dataclass(frozen=True, slots=True)
class MatchTaxOutcome:
    """The tax result of one closed FIFO slice, before bonus-stripping loss disallowance."""

    gain: Decimal
    actual_cost: Decimal
    cost_of_acquisition: Decimal
    fmv_2018_total: Decimal | None
    grandfathered: bool
    decision: TaxRuleDecision


def match_tax_outcome(
    ledger: Ledger, match: ClosedLotMatch, scheme_class_fn
) -> MatchTaxOutcome:
    """Classify a closed match and work out its gain, using its current (tax) cost.

    `match.cost_amount` already carries any bonus-stripping adjustment allocated to this slice.
    `scheme_class_fn(ledger, instrument_id, date)` returns a ClassDecision with basis/source.
    """
    inst = ledger.instruments[match.instrument_id]
    cls = scheme_class_fn(ledger, match.instrument_id, match.sell_date)
    basis = cls.basis
    guessed = cls.guessed
    actual_cost = match.cost_amount + match.allocated_acq_fees
    is_gain = (
        lot_is_gain(
            sale=match.sale_amount, sell_costs=match.allocated_sell_fees, cost=actual_cost
        )
        if match.split_date is not None or guessed
        else None
    )
    decision = classify_disposal(
        kind=inst.effective_kind,
        scheme_basis=basis,
        acq_date=match.acq_date,
        sell_date=match.sell_date,
        sell_event_type=match.sell_event_type,
        lot_event_type=match.lot_event_type,
        split_date=match.split_date,
        gain=is_gain,
        guessed=guessed,
        in_demat=account_holds_in_demat(ledger.accounts.get(match.account_id), ledger, match.instrument_id),
    )
    cost_of_acq = actual_cost
    fmv_total: Decimal | None = None
    grandfathered = False
    fmv_unit = effective_fmv_2018_per_unit(
        ledger,
        match.instrument_id,
        fmv_2018_per_unit=getattr(match, "fmv_2018_per_unit", None),
        fmv_2018_carried=getattr(match, "fmv_2018_carried", False),
        fmv_2018_source_instrument_id=getattr(
            match, "fmv_2018_source_instrument_id", None
        ),
    )
    if (
        decision.section == "112A"
        and grandfathering_applies(match.acq_date, match.split_date)
        and fmv_unit is not None
    ):
        fmv_total = fmv_unit * match.units
        deemed = max(actual_cost, min(fmv_total, match.sale_amount))
        if without_noise(deemed) > without_noise(actual_cost):
            grandfathered = True
        cost_of_acq = deemed
    sale_q = to_paisa(match.sale_amount)
    fee_q = to_paisa(match.allocated_sell_fees)
    cost_q = to_paisa(cost_of_acq)
    gain_q = sale_q - fee_q - cost_q
    return MatchTaxOutcome(
        gain=gain_q,
        actual_cost=actual_cost,
        cost_of_acquisition=cost_of_acq,
        fmv_2018_total=fmv_total,
        grandfathered=grandfathered,
        decision=decision,
    )


def _date_text(record_date: date, used_ex_date: bool) -> str:
    return (
        f"ex-date {record_date.isoformat()} (no record date was entered)"
        if used_ex_date
        else f"record date {record_date.isoformat()}"
    )


def ignored_loss_note(
    *,
    loss: Decimal,
    sale_date: date,
    record_date: date,
    used_ex_date: bool,
    tracked_units: Decimal,
    moved_units: Decimal = ZERO,
    moved_loss: Decimal = ZERO,
    moved_adjustment: Decimal = ZERO,
    split_between: bool = False,
) -> str:
    total_units = tracked_units + moved_units
    text = (
        f"Not verified: the bonus-stripping loss of ₹{_money(loss)} on the sale of "
        f"{sale_date.isoformat()} is ignored under s.94(8) / s.175(9)-(10) and belongs to the cost "
        f"of {_plain(total_units)} bonus units still held at the end of that day, in proportion "
        f"to their number ({_date_text(record_date, used_ex_date)}; spreading over several bonus "
        f"lots is not verified — {BONUS_STRIPPING_RULE_REF})."
    )
    if moved_units > ZERO:
        if tracked_units > ZERO:
            text += (
                f" {_plain(tracked_units)} tracked bonus units carry ₹{_money(loss - moved_loss)}."
            )
        text += (
            f" ₹{_money(moved_loss)} for {_plain(moved_units)} moved bonus units is NOT added to "
            "any lot yet because those units left by transfer and the lot cannot be identified; "
            "the cost must be checked by hand."
        )
    if moved_adjustment > ZERO:
        text += (
            f" ₹{_money(moved_adjustment)} of bonus-stripping adjustment already on the moved "
            "bonus units was not carried across the transfer; check that cost by hand too."
        )
    if split_between:
        text += (
            " A split or consolidation between the dates is treated as scaling the original and "
            "bonus units, not as a bonus; that reading is not verified."
        )
    return text


def gone_transfer_note(
    *,
    record_date: date,
    used_ex_date: bool,
    moved_adjustment: Decimal,
    has_incoming: bool = False,
) -> str:
    if has_incoming:
        why = (
            "bonus units from this action left by a transfer and none are tracked or still held "
            "in an account that had an incoming transfer of this share at the end of the day"
        )
    else:
        why = (
            "bonus units from this action left by a transfer and there is no incoming transfer "
            "of this share in this PAN on or after the record date"
        )
    text = (
        f"Not verified: {why}, so they are treated as "
        f"gone and this loss is allowed ({_date_text(record_date, used_ex_date)}; "
        f"{BONUS_STRIPPING_RULE_REF}). If this was a move between your own accounts, check it."
    )
    if moved_adjustment > ZERO:
        text += (
            f" ₹{_money(moved_adjustment)} of bonus-stripping adjustment already on the moved "
            "bonus units was not carried across the transfer; check that cost by hand."
        )
    return text


def unknown_loss_note(
    *,
    sale_date: date,
    record_date: date,
    used_ex_date: bool,
    tracked_units: Decimal,
    moved_units: Decimal,
    reason: str,
    moved_adjustment: Decimal,
) -> str:
    if tracked_units > ZERO:
        text = (
            f"Not verified: {reason}, so whether a bonus-stripping loss arose on "
            f"{sale_date.isoformat()} and the cost to add to the {_plain(tracked_units)} bonus "
            "units still held are unknown. Those bonus units' cost is marked unknown, never "
            f"zero ({_date_text(record_date, used_ex_date)}; {BONUS_STRIPPING_RULE_REF})."
        )
    else:
        text = (
            f"Not verified: {reason}, so whether a bonus-stripping loss arose on "
            f"{sale_date.isoformat()} is unknown; the {_plain(moved_units)} bonus units left by "
            "a transfer are not added to any lot, so the cost must be checked by hand "
            f"({_date_text(record_date, used_ex_date)}; {BONUS_STRIPPING_RULE_REF})."
        )
    if moved_units > ZERO and tracked_units > ZERO:
        text += (
            f" {_plain(moved_units)} bonus units also left by transfer; their cost part is not "
            "added to any lot and must be checked by hand."
        )
    if moved_adjustment > ZERO:
        text += (
            f" ₹{_money(moved_adjustment)} of bonus-stripping adjustment already on the moved "
            "bonus units was not carried across the transfer; check that cost by hand too."
        )
    return text


def unknown_bonus_cost_note(
    *, sale_date: date, record_date: date, used_ex_date: bool, reason: str
) -> str:
    return (
        f"Not verified: a bonus-stripping loss on the original units sold on "
        f"{sale_date.isoformat()} is unknown because {reason}, so this bonus lot's cost is "
        f"unknown, never zero ({_date_text(record_date, used_ex_date)}; "
        f"{BONUS_STRIPPING_RULE_REF})."
    )


def bonus_cost_adjustment_note(adjustment: Decimal) -> str:
    return (
        f"Not verified: cost includes ₹{_money(adjustment)} added by the bonus-stripping rule "
        f"from an earlier ignored loss ({BONUS_STRIPPING_RULE_REF})."
    )

_ADJUSTMENT_NOTE_RE = re.compile(
    r"Not verified: cost includes ₹[\d,]+\.\d{2} added by the bonus-stripping rule "
    r"from an earlier ignored loss \(docs/tax-rules\.md#bonus-stripping\)\."
)


def updated_bonus_cost_adjustment_note(note: str, adjustment: Decimal) -> str:
    """Replace the old adjustment figure in a lot's note, keeping any other note (issue #125)."""
    new_note = bonus_cost_adjustment_note(adjustment)
    if _ADJUSTMENT_NOTE_RE.search(note):
        return _ADJUSTMENT_NOTE_RE.sub(lambda _m: new_note, note, count=1)
    return _join_notes(note, new_note) or new_note


MIN_RATIO_PART = Decimal("0.01")
MAX_RATIO_PART = Decimal("1000")
MAX_RATIO_DECIMALS = 4


def clean_bonus_ratio(credited: Decimal, held: Decimal) -> tuple[str, str]:
    """The bonus ratio as (new units, units held), or empty strings when it is not clean.

    A clean ratio is an exact reduced fraction whose parts fit the bonus form (0.01 to 1000), or
    an exact terminating decimal with at most four places, sent as `ratio/1` (issue #125).
    """
    if credited <= ZERO or held <= ZERO:
        return "", ""
    ratio = Fraction(credited) / Fraction(held)
    n, d = ratio.numerator, ratio.denominator
    if n >= 1 and d >= 1 and Decimal(n) <= MAX_RATIO_PART and Decimal(d) <= MAX_RATIO_PART:
        return _plain(Decimal(n)), _plain(Decimal(d))
    rest = d
    twos = fives = 0
    while rest % 2 == 0:
        rest //= 2
        twos += 1
    while rest % 5 == 0:
        rest //= 5
        fives += 1
    if rest == 1:
        places = max(twos, fives)
        if places <= MAX_RATIO_DECIMALS:
            scaled = n * (10 ** places) // d
            value = Decimal(scaled).scaleb(-places)
            if MIN_RATIO_PART <= value <= MAX_RATIO_PART:
                return _plain(value), "1"
    return "", ""


@dataclass(frozen=True, slots=True)
class StatementBonusCreditPrefill:
    """Form values suggested by an unresolved statement bonus credit (issue #125)."""

    instrument_id: int
    credit_date: date
    account_ids: tuple[int, ...]
    units: Decimal
    ratio_num: str
    ratio_den: str
    allotment_date: date
    # The form asks the user for both dates; neither is guessed from the credit date.
    ex_date: date | None = None
    record_date: date | None = None


PREFILL_MOVEMENT_EVENTS = frozenset(
    {
        "BUY",
        "SELL",
        "SWITCH_IN",
        "SWITCH_OUT",
        "SWITCH_IN_MERGER",
        "SWITCH_OUT_MERGER",
        "SEGREGATION",
        "REDEMPTION",
        "TRANSFER_IN",
        "TRANSFER_OUT",
        "SGB_ISSUE",
        "RSU_VEST",
        "DIVIDEND_REINVEST",
    }
)


def _prefill_ratio(
    ledger: Ledger,
    instrument_id: int,
    credits_by_account: Mapping[int, Decimal],
    held_by_account: Mapping[int, Decimal],
) -> tuple[str, str]:
    """A single small whole-number ratio fitting every account's credit within one unit."""
    from chavanni.core.ledger.engine import _bonus_amounts

    inst = ledger.instruments.get(instrument_id)
    if inst is None or not credits_by_account:
        return "", ""
    if any(held_by_account.get(aid, ZERO) <= ZERO for aid in credits_by_account):
        return "", ""
    best: tuple[tuple[Decimal, Decimal, int, int, int, int], str, str] | None = None
    kind = inst.effective_kind
    for num in range(1, BONUS_PREFILL_MAX_RATIO_PART + 1):
        for den in range(1, BONUS_PREFILL_MAX_RATIO_PART + 1):
            if math.gcd(num, den) != 1:
                continue
            errors: list[Decimal] = []
            for aid, credited in credits_by_account.items():
                expected, _dropped = _bonus_amounts(
                    held_by_account[aid] * Decimal(num), Decimal(den), kind
                )
                errors.append(abs(expected - credited))
            if any(error > ONE for error in errors):
                continue
            score = (
                sum(errors, ZERO),
                max(errors, default=ZERO),
                num + den,
                max(num, den),
                num,
                den,
            )
            if best is None or score < best[0]:
                best = (score, str(num), str(den))
    return (best[1], best[2]) if best is not None else ("", "")


def statement_bonus_credit_prefills(
    ledger: Ledger,
    replay: ReplayResult | None = None,
    *,
    instrument_id: int | None = None,
    pan: str | None = None,
) -> list[StatementBonusCreditPrefill]:
    """Statement bonus credits not covered by a saved bonus action, with suggested form values.

    Only the share, credit date as allotment date and a ratio are suggested. The ratio is filled
    only when every account's credit fits one small whole-number ratio (both parts at most 10)
    within one unit of rounding, and no account of that person bought, sold or moved units of the
    share in the 31 days before the credit. Ex-date and record date are left for the user.
    """
    grouped: dict[tuple[int, date], list[StatementBonusCredit]] = defaultdict(list)
    for credit in unlinked_statement_bonus_credits(
        ledger, replay, instrument_id=instrument_id, pan=pan
    ):
        grouped[(credit.instrument_id, credit.credit_date)].append(credit)
    if not grouped:
        return []
    from chavanni.core.ledger.engine import _account_role, replay_checkpoints

    dates = sorted({credit_date - timedelta(days=1) for _iid, credit_date in grouped})
    checkpoints = replay_checkpoints(ledger, dates)
    date_index = {d: i for i, d in enumerate(dates)}
    out: list[StatementBonusCreditPrefill] = []
    for (iid, credit_date), credits in sorted(
        grouped.items(), key=lambda item: (item[0][1], item[0][0])
    ):
        credited = sum((c.units for c in credits), ZERO)
        account_ids = tuple(sorted({c.account_id for c in credits}))
        credits_by_account: dict[int, Decimal] = defaultdict(lambda: ZERO)
        for credit in credits:
            credits_by_account[credit.account_id] += credit.units
        owner_pans = {
            ledger.accounts[aid].owner_pan
            for aid in account_ids
            if aid in ledger.accounts and ledger.accounts[aid].owner_pan
        }
        watched_accounts = {
            aid
            for aid, acc in ledger.accounts.items()
            if aid in account_ids or (owner_pans and acc.owner_pan in owner_pans)
        }
        window_start = credit_date - timedelta(
            days=STATEMENT_BONUS_CREDIT_WARNING_LOOKBACK_DAYS
        )
        moved = any(
            ev.instrument_id == iid
            and ev.account_id in watched_accounts
            and window_start <= ev.trade_date < credit_date
            and ev.event_type in PREFILL_MOVEMENT_EVENTS
            and not is_statement_bonus_credit_event(ev)
            for ev in ledger.events
        )
        held_by_account: dict[int, Decimal] = {aid: ZERO for aid in account_ids}
        idx = date_index.get(credit_date - timedelta(days=1))
        if idx is not None:
            for aid in account_ids:
                cps = checkpoints.get((aid, iid))
                if cps is not None and idx < len(cps):
                    held_by_account[aid] = cps[idx][0]
        # Units in a broker's account may be in this demat or in one that wasn't imported, so the
        # units the credit was given for aren't known: no ratio.
        in_demat = any(_account_role(ledger.accounts[aid]) == "demat" for aid in account_ids)
        broker_holds = in_demat and idx is not None and any(
            _account_role(ledger.accounts[aid]) == "broker"
            and (cps := checkpoints.get((aid, iid))) is not None
            and idx < len(cps)
            and cps[idx][0] > ZERO
            for aid in watched_accounts
            if aid not in account_ids
        )
        ratio_num, ratio_den = (
            ("", "")
            if moved or broker_holds
            else _prefill_ratio(
                ledger, iid, credits_by_account, held_by_account
            )
        )
        out.append(
            StatementBonusCreditPrefill(
                instrument_id=iid,
                credit_date=credit_date,
                account_ids=account_ids,
                units=credited,
                ratio_num=ratio_num,
                ratio_den=ratio_den,
                allotment_date=credit_date,
                ex_date=None,
                record_date=None,
            )
        )
    return out


def pending_statement_bonus_note(
    *,
    loss: Decimal,
    sale_date: date,
    credit_date: date,
    credit_units: Decimal,
    tracked_units: Decimal,
    moved_units: Decimal = ZERO,
    credited_later: bool = False,
) -> str:
    """The warning for a statement bonus credit with no saved bonus action (issue #125)."""
    total_units = tracked_units + moved_units
    text = (
        f"Not verified: the bonus-stripping rule may apply. A bonus credit of "
        f"{_plain(credit_units)} units on {credit_date.isoformat()} came from a statement and is "
        f"not covered by a saved bonus action, so the loss of ₹{_money(loss)} shown on the sale of "
        f"{sale_date.isoformat()} is not settled. Save the bonus with its record date on the "
        f"holding so the rule can be applied; the credit date is used only to decide whether this "
        f"warning applies ({BONUS_STRIPPING_RULE_REF})."
    )
    if credited_later:
        text += (
            f" The {_plain(credit_units)} bonus units were credited later, within 31 days after "
            "that sale day."
        )
    elif total_units > ZERO:
        text += (
            f" {_plain(total_units)} bonus units from that credit were still held at the end of "
            "that day."
        )
    if moved_units > ZERO:
        text += (
            f" {_plain(moved_units)} of them left by transfer and the cost still needs checking "
            "by hand."
        )
    return text


@dataclass(slots=True)
class BonusTransferTracker:
    """Bonus units that left by TRANSFER_OUT (any date), and adjustment already on them."""

    left: dict[int, list[tuple[date, Decimal]]] = field(default_factory=lambda: defaultdict(list))
    left_adjustment: dict[int, Decimal] = field(default_factory=dict)
    # Statement bonus credit event id -> bonus units that left by TRANSFER_OUT (#125).
    statement_left: dict[int, list[tuple[date, Decimal]]] = field(
        default_factory=lambda: defaultdict(list)
    )


def _units_as_on(
    moves: Iterable[tuple[date, Decimal]], day: date, actions: Iterable[CorporateAction]
) -> Decimal:
    """Total of units moved on earlier dates, counted as they are on `day` after splits since."""
    splits = [
        ca
        for ca in actions
        if ca.action_kind == "SPLIT" and ca.ratio_num > ZERO and ca.ratio_den > ZERO
    ]
    total = ZERO
    for moved_on, units in moves:
        for ca in splits:
            if moved_on < ca.ex_date <= day:
                units = units * ca.ratio_num / ca.ratio_den
        total += units
    return total


@dataclass(frozen=True, slots=True)
class PendingBonusUpdate:
    """Change to a pending (entitled, not yet credited) bonus effect at the end of a day."""

    action_id: int
    account_id: int
    add_amount: Decimal = ZERO
    add_note: str | None = None
    cost_unknown_note: str | None = None


def _effective_sort_key(ca: CorporateAction) -> tuple[date, date, int]:
    rec, _ = effective_record_date(ca)
    return (rec, ca.ex_date, ca.id)


def _can_strip(match: ClosedLotMatch) -> bool:
    if (
        match.sell_event_type in ("TRANSFER_OUT", "SWITCH_OUT_MERGER")
        and match.sale_price_known
    ):
        return False
    return match.cost_known and match.acquired_known and match.sale_price_known


def _has_split_between(actions: list[CorporateAction], start: date, end: date) -> bool:
    return any(ca.action_kind == "SPLIT" and start < ca.ex_date <= end for ca in actions)


def _sale_at_a_loss(match: ClosedLotMatch) -> bool:
    """Could this sale be at a loss? False when the cost and sale price are known and not a loss."""
    if not match.cost_known or not match.sale_price_known:
        return True
    cost = match.cost_amount + match.allocated_acq_fees
    gain = (
        to_paisa(match.sale_amount)
        - to_paisa(match.allocated_sell_fees)
        - to_paisa(cost)
    )
    return gain < ZERO


def apply_bonus_stripping_day(
    ledger: Ledger,
    *,
    instrument_id: int,
    owner_pan: str | None,
    day: date,
    actions: list[CorporateAction],
    extra_bonus_actions: Sequence[CorporateAction] = (),
    closed_matches: list[ClosedLotMatch],
    day_match_indices: list[int],
    lots_by_acc: dict[int, object],
    account_ids: list[int],
    pending_effects: list[BonusEffect],
    tracker: BonusTransferTracker,
    transfer_in_events: list[tuple[date, int, Decimal]],
    all_transfer_in_events: list[tuple[date, int, Decimal]] | None = None,
    scheme_class_fn,
    statement_credits: list[StatementBonusCredit] = (),
    statement_credit_remaining: Mapping[int, Decimal] | None = None,
    matched_out_event_ids: Collection[int] = (),
) -> list[PendingBonusUpdate]:
    """Apply s.94(8) / s.175(9)-(10) at the end of one replay day (issue #62), and warn on
    statement bonus credits with no saved bonus action (#125)."""
    _ = owner_pan
    inst = ledger.instruments.get(instrument_id)

    # Record outgoing bonus-unit transfers whatever the transfer date; whether the instrument is
    # covered (shares from FY 2022-23) is decided only at the sale.
    for idx in day_match_indices:
        m = closed_matches[idx]
        if (
            m.sell_event_type == "TRANSFER_OUT"
            and m.sale_price_known
            and m.sell_event_id not in matched_out_event_ids
            and m.bonus_action_id is not None
            and m.units > ZERO
        ):
            tracker.left[m.bonus_action_id].append((day, m.units))
            if m.bonus_stripping_adjustment > ZERO:
                tracker.left_adjustment[m.bonus_action_id] = (
                    tracker.left_adjustment.get(m.bonus_action_id, ZERO)
                    + m.bonus_stripping_adjustment
                )
        if (
            m.sell_event_type == "TRANSFER_OUT"
            and m.sale_price_known
            and m.sell_event_id not in matched_out_event_ids
            and m.statement_bonus_credit_id is not None
            and m.units > ZERO
        ):
            tracker.statement_left[m.statement_bonus_credit_id].append((day, m.units))
        if m.bonus_stripping_adjustment > ZERO:
            m = replace(
                m,
                bonus_stripping_note=_join_notes(
                    m.bonus_stripping_note,
                    bonus_cost_adjustment_note(m.bonus_stripping_adjustment),
                ),
            )
            closed_matches[idx] = m

    credit_remaining = statement_credit_remaining or {}
    has_same_day_unlinked = any(
        c.credit_date == day and credit_remaining.get(c.event_id, c.units) > ZERO
        for c in statement_credits
    )
    if not day_match_indices and not has_same_day_unlinked:
        return []
    if inst is None or not bonus_stripping_applies(inst.effective_kind, day):
        return []
    bonus_actions = sorted(
        [
            ca
            for ca in (
                *[ca for ca in actions if ca.action_kind == "BONUS"],
                *[ca for ca in extra_bonus_actions if ca.action_kind == "BONUS"],
            )
            if ca.ex_date <= day
        ],
        key=_effective_sort_key,
    )
    remaining_by_event = statement_credit_remaining or {}
    unlinked_credits: list[StatementBonusCredit] = []
    for credit in statement_credits:
        units = remaining_by_event.get(credit.event_id, credit.units)
        if units > ZERO:
            unlinked_credits.append(replace(credit, units=units))
    if not bonus_actions and not unlinked_credits:
        return []

    # Account order (from the replay's deterministic account order key) so spreading a loss over
    # several accounts/lots cannot depend on database ids or import order.
    account_order = {aid: i for i, aid in enumerate(account_ids)}

    # Bonus units still held at the end of the day, by action: credited open lots and pending
    # (due but not yet allotted) effects.
    bonus_lots_by_action: dict[int, list[OpenLot]] = defaultdict(list)
    for aid in account_ids:
        for lot in lots_by_acc[aid]:
            if lot.bonus_action_id is not None and lot.remaining_units > ZERO:
                bonus_lots_by_action[lot.bonus_action_id].append(lot)
    for lst in bonus_lots_by_action.values():
        lst.sort(
            key=lambda lot: (
                account_order.get(lot.account_id, len(account_order)),
                lot.acq_date,
                lot.event_type,
                lot.remaining_units,
                lot.remaining_cost,
                lot.lot_id,
            )
        )
    pending_by_action: dict[int, list[BonusEffect]] = defaultdict(list)
    for eff in pending_effects:
        if eff.credited_units > ZERO:
            pending_by_action[eff.action_id].append(eff)
    for lst in pending_by_action.values():
        lst.sort(
            key=lambda e: (
                account_order.get(e.account_id, len(account_order)),
                e.credited_on,
                e.credited_units,
                e.account_id,
            )
        )

    # Statement bonus credits that are still in open lots at the end of this day, by credit event.
    statement_lots_by_credit: dict[int, list[OpenLot]] = defaultdict(list)
    for aid in account_ids:
        for lot in lots_by_acc[aid]:
            if (
                getattr(lot, "statement_bonus_credit_id", None) is not None
                and lot.remaining_units > ZERO
            ):
                statement_lots_by_credit[lot.statement_bonus_credit_id].append(lot)

    def tracked_units(action_id: int) -> Decimal:
        return sum(
            (lot.remaining_units for lot in bonus_lots_by_action.get(action_id, [])), ZERO
        ) + sum(
            (eff.credited_units for eff in pending_by_action.get(action_id, [])), ZERO
        )

    def left_units(action_id: int) -> Decimal:
        return _units_as_on(tracker.left.get(action_id, ()), day, actions)

    def moved_counts(rec: date, tracked: Decimal, left: Decimal) -> tuple[Decimal, Decimal, Decimal]:
        """(tracked, moved, any_incoming_units) for one bonus at the end of this day.

        `moved` uses only unmatched incoming transfer rows; matched rows already carried their
        own lots (and bonus action), so they never cover unmatched outgoing units twice. The
        third result keeps the old "had an incoming transfer" wording for the gone note.
        """
        all_events = all_transfer_in_events if all_transfer_in_events is not None else transfer_in_events
        all_incoming = [
            (d, units)
            for d, _aid, units in all_events
            if rec <= d <= day and units > ZERO
        ]
        any_incoming_units = _units_as_on(all_incoming, day, actions)
        if left <= ZERO:
            return tracked, ZERO, any_incoming_units
        incoming = [
            (d, aid, units)
            for d, aid, units in transfer_in_events
            if rec <= d <= day and units > ZERO
        ]
        incoming_units = _units_as_on(((d, units) for d, _aid, units in incoming), day, actions)
        incoming_accounts = {aid for _d, aid, _units in incoming}
        held_in_incoming_accounts = sum(
            (
                lot.remaining_units
                for aid in account_ids
                if aid in incoming_accounts
                for lot in lots_by_acc[aid]
                if lot.remaining_units > ZERO
            ),
            ZERO,
        )
        moved = min(left, incoming_units, held_in_incoming_accounts)
        return tracked, moved, any_incoming_units

    def transfer_counts(ca: CorporateAction) -> tuple[Decimal, Decimal, Decimal]:
        """(tracked, moved, incoming_units) for one bonus action at the end of this day."""
        tracked = tracked_units(ca.id)
        left = left_units(ca.id)
        rec, _used = effective_record_date(ca)
        return moved_counts(rec, tracked, left)

    loss_by_action: dict[int, Decimal] = defaultdict(lambda: ZERO)
    unknown_by_action: dict[int, tuple[date, date, bool, str]] = {}
    pending_updates: dict[tuple[int, int], dict[str, object]] = {}

    def add_pending(
        action_id: int,
        account_id: int,
        *,
        amount: Decimal = ZERO,
        note: str | None = None,
        unknown_note: str | None = None,
    ) -> None:
        slot = pending_updates.setdefault(
            (action_id, account_id),
            {"amount": ZERO, "notes": [], "unknown_notes": []},
        )
        slot["amount"] = slot["amount"] + amount
        if note:
            slot["notes"].append(note)
        if unknown_note:
            slot["unknown_notes"].append(unknown_note)

    actions_for_note = list(ledger.corporate_actions.get(instrument_id, [])) + [
        ca for ca in extra_bonus_actions if ca not in ledger.corporate_actions.get(instrument_id, [])
    ]
    seen_transfer_gone: set[tuple[int, int]] = set()

    for idx in day_match_indices:
        if not bonus_actions:
            break
        m = closed_matches[idx]
        if m.sell_event_type in ("TRANSFER_OUT", "SWITCH_OUT_MERGER") and m.sale_price_known:
            continue
        # Unknown cost, purchase date or sale price: mark the bonus units that would carry the
        # unknown loss as cost unknown, never zero, when the rule could possibly apply.
        if not (m.cost_known and m.acquired_known and m.sale_price_known):
            if not _sale_at_a_loss(m):
                continue
            chosen: tuple[CorporateAction, date, bool, Decimal, Decimal] | None = None
            gone: tuple[CorporateAction, date, bool, Decimal, Decimal] | None = None
            for ca in bonus_actions:
                rec, used_ex = effective_record_date(ca)
                if not _in_sale_window(m.sell_date, rec):
                    continue
                if m.acquired_known:
                    if not _in_buy_window(m.acq_date, rec, ca):
                        continue
                elif m.acq_date < _buy_window_start(rec):
                    # The record that brought these units in is before the three-month window,
                    # so they cannot have been bought within it.
                    continue
                tracked, moved, incoming_units = transfer_counts(ca)
                if tracked + moved > ZERO:
                    chosen = (ca, rec, used_ex, tracked, moved)
                    break
                if (
                    tracked + moved <= ZERO
                    and left_units(ca.id) > ZERO
                    and gone is None
                ):
                    gone = (
                        ca,
                        rec,
                        used_ex,
                        left_units(ca.id),
                        incoming_units,
                    )
            if chosen is not None:
                ca, rec, used_ex, tracked, moved = chosen
                reason = (
                    "this sale's price is unknown"
                    if not m.sale_price_known
                    else "this sale's cost or purchase date is unknown"
                )
                note = unknown_loss_note(
                    sale_date=m.sell_date,
                    record_date=rec,
                    used_ex_date=used_ex,
                    tracked_units=tracked,
                    moved_units=moved,
                    reason=reason,
                    moved_adjustment=tracker.left_adjustment.get(ca.id, ZERO),
                )
                m = replace(
                    m,
                    bonus_stripping_note=_join_notes(m.bonus_stripping_note, note),
                )
                closed_matches[idx] = m
                if tracked > ZERO:
                    unknown_by_action.setdefault(
                        ca.id, (m.sell_date, rec, used_ex, reason)
                    )
            elif gone is not None:
                ca, rec, used_ex, _left, t_in = gone
                note = gone_transfer_note(
                    record_date=rec,
                    used_ex_date=used_ex,
                    moved_adjustment=tracker.left_adjustment.get(ca.id, ZERO),
                    has_incoming=t_in > ZERO,
                )
                m = replace(
                    m,
                    bonus_stripping_note=_join_notes(m.bonus_stripping_note, note),
                )
                closed_matches[idx] = m
            continue

        if not _can_strip(m):
            continue
        if m.bonus_stripping_loss_ignored > ZERO:
            continue
        outcome = match_tax_outcome(ledger, m, scheme_class_fn)
        if outcome.gain >= ZERO or outcome.decision.term == "EXEMPT":
            continue
        loss_q = -outcome.gain
        chosen = None
        gone: tuple[CorporateAction, date, bool, Decimal, Decimal] | None = None
        for ca in bonus_actions:
            rec, used_ex = effective_record_date(ca)
            if not _in_sale_window(m.sell_date, rec):
                continue
            if not _in_buy_window(m.acq_date, rec, ca):
                continue
            tracked, moved, incoming_units = transfer_counts(ca)
            if tracked + moved > ZERO:
                chosen = (ca, rec, used_ex, tracked, moved)
                break
            if gone is None and left_units(ca.id) > ZERO:
                gone = (
                    ca,
                    rec,
                    used_ex,
                    left_units(ca.id),
                    incoming_units,
                )
        if chosen is not None:
            ca, rec, used_ex, tracked, moved = chosen
            total_units = tracked + moved
            if moved > ZERO and tracked > ZERO:
                tracked_part = (
                    loss_q * tracked / total_units
                ).quantize(PAISE, rounding=ROUND_FLOOR)
                if tracked_part > loss_q:
                    tracked_part = loss_q
            elif tracked > ZERO:
                tracked_part = loss_q
            else:
                tracked_part = ZERO
            moved_part = loss_q - tracked_part
            split_between = _has_split_between(actions_for_note, m.acq_date, m.sell_date)
            note = ignored_loss_note(
                loss=loss_q,
                sale_date=m.sell_date,
                record_date=rec,
                used_ex_date=used_ex,
                tracked_units=tracked,
                moved_units=moved,
                moved_loss=moved_part,
                moved_adjustment=(
                    tracker.left_adjustment.get(ca.id, ZERO) if moved > ZERO else ZERO
                ),
                split_between=split_between,
            )
            if tracked_part > ZERO:
                loss_by_action[ca.id] += tracked_part
            m = replace(
                m,
                bonus_stripping_loss_ignored=loss_q,
                bonus_stripping_unallocated_loss=moved_part,
                bonus_stripping_note=_join_notes(m.bonus_stripping_note, note),
            )
            closed_matches[idx] = m
        elif gone is not None:
            ca, rec, used_ex, _left, t_in = gone
            key = (idx, ca.id)
            if key not in seen_transfer_gone:
                seen_transfer_gone.add(key)
                note = gone_transfer_note(
                    record_date=rec,
                    used_ex_date=used_ex,
                    moved_adjustment=tracker.left_adjustment.get(ca.id, ZERO),
                    has_incoming=t_in > ZERO,
                )
                m = replace(
                    m,
                    bonus_stripping_note=_join_notes(m.bonus_stripping_note, note),
                )
                closed_matches[idx] = m

    # Statement bonus credits with no saved bonus action (#125): the loss figure stays as it is,
    # but the sale is marked "not settled" with the fix to save the bonus with its record date.
    # A credit of a share joined by a merger or demerger counts on the resulting share too (#138).
    from chavanni.core.ledger.engine import connected_shares

    credit_instruments = connected_shares(ledger, {instrument_id})
    if unlinked_credits:
        ordered_credits = sorted(
            unlinked_credits, key=lambda c: (c.credit_date, c.event_id)
        )
        for idx in day_match_indices:
            m = closed_matches[idx]
            if not bonus_stripping_applies(inst.effective_kind, m.sell_date):
                continue
            if m.bonus_stripping_loss_ignored > ZERO:
                continue
            if m.sell_event_type in ("TRANSFER_OUT", "SWITCH_OUT_MERGER") and m.sale_price_known:
                continue
            if not (m.cost_known and m.acquired_known and m.sale_price_known):
                continue
            if not _can_strip(m):
                continue
            outcome = match_tax_outcome(ledger, m, scheme_class_fn)
            if outcome.gain >= ZERO or outcome.decision.term == "EXEMPT":
                continue
            loss_q = -outcome.gain
            chosen_credit = None
            for credit in ordered_credits:
                if credit.instrument_id not in credit_instruments:
                    continue
                window_start = credit.credit_date - timedelta(
                    days=STATEMENT_BONUS_CREDIT_WARNING_LOOKBACK_DAYS
                )
                if not (
                    window_start <= m.sell_date <= add_months(credit.credit_date, 9)
                ):
                    continue
                if not (m.acq_date < credit.credit_date):
                    continue
                if m.sell_date < credit.credit_date:
                    continue
                tracked = sum(
                    (lot.remaining_units for lot in statement_lots_by_credit.get(credit.event_id, [])),
                    ZERO,
                )
                left = _units_as_on(
                    tracker.statement_left.get(credit.event_id, ()), day, actions
                )
                tracked, moved, _incoming = moved_counts(credit.credit_date, tracked, left)
                if tracked + moved > ZERO:
                    chosen_credit = (credit, tracked, moved, False)
                    break
            if chosen_credit is None:
                continue
            credit, tracked, moved, credited_later = chosen_credit
            note = pending_statement_bonus_note(
                loss=loss_q,
                sale_date=m.sell_date,
                credit_date=credit.credit_date,
                credit_units=credit.units,
                tracked_units=tracked,
                moved_units=moved,
                credited_later=credited_later,
            )
            m = replace(
                m,
                bonus_stripping_note=_join_notes(m.bonus_stripping_note, note),
                bonus_stripping_pending=True,
                bonus_stripping_credit_date=credit.credit_date,
            )
            closed_matches[idx] = m

    # A sale up to 31 days before the credit can be caught when the credit is finally unlinked:
    # at the credit day, look back at earlier loss sales in that window (credited later).
    same_day_unlinked = [
        c for c in unlinked_credits if c.credit_date == day and c.units > ZERO
    ]
    if same_day_unlinked:
        same_day_set = set(day_match_indices)
        for idx, m in enumerate(closed_matches):
            if idx in same_day_set or m.sell_date >= day:
                continue
            if not bonus_stripping_applies(inst.effective_kind, m.sell_date):
                continue
            if m.bonus_stripping_loss_ignored > ZERO:
                continue
            if m.sell_event_type in ("TRANSFER_OUT", "SWITCH_OUT_MERGER") and m.sale_price_known:
                continue
            if not (m.cost_known and m.acquired_known and m.sale_price_known):
                continue
            if not _can_strip(m):
                continue
            outcome = match_tax_outcome(ledger, m, scheme_class_fn)
            if outcome.gain >= ZERO or outcome.decision.term == "EXEMPT":
                continue
            loss_q = -outcome.gain
            chosen_later: StatementBonusCredit | None = None
            for credit in sorted(
                same_day_unlinked, key=lambda c: (c.credit_date, c.event_id)
            ):
                if credit.instrument_id not in credit_instruments:
                    continue
                window_start = credit.credit_date - timedelta(
                    days=STATEMENT_BONUS_CREDIT_WARNING_LOOKBACK_DAYS
                )
                if not (window_start <= m.sell_date < credit.credit_date):
                    continue
                if not (m.acq_date < credit.credit_date):
                    continue
                chosen_later = credit
                break
            if chosen_later is None:
                continue
            note = pending_statement_bonus_note(
                loss=loss_q,
                sale_date=m.sell_date,
                credit_date=chosen_later.credit_date,
                credit_units=chosen_later.units,
                tracked_units=ZERO,
                moved_units=ZERO,
                credited_later=True,
            )
            closed_matches[idx] = replace(
                m,
                bonus_stripping_note=_join_notes(m.bonus_stripping_note, note),
                bonus_stripping_pending=True,
                bonus_stripping_credit_date=chosen_later.credit_date,
            )

    # Mark bonus units whose cost becomes unknown, never zero (finding 5/6).
    for action_id, (sale_date, rec, used_ex, reason) in unknown_by_action.items():
        lot_note = unknown_bonus_cost_note(
            sale_date=sale_date, record_date=rec, used_ex_date=used_ex, reason=reason
        )
        for lot in bonus_lots_by_action.get(action_id, []):
            lot.cost_known = False
            lot.quality_note = _join_notes(lot.quality_note, lot_note)
            lot.bonus_stripping_note = _join_notes(lot.bonus_stripping_note, lot_note)
        for eff in pending_by_action.get(action_id, []):
            add_pending(action_id, eff.account_id, unknown_note=lot_note)

    # Add each action's total tracked share of ignored losses for the day to the tracked bonus
    # units still held at day end, once, in proportion to their number (paise, floor on
    # non-last targets and remainder on last; the moved part stays unallocated).
    for action_id, total_loss in loss_by_action.items():
        if total_loss <= ZERO:
            continue
        targets: list[tuple[str, object, int, Decimal]] = []
        for lot in bonus_lots_by_action.get(action_id, []):
            targets.append(("lot", lot, lot.account_id, lot.remaining_units))
        for eff in pending_by_action.get(action_id, []):
            targets.append(("pending", eff, eff.account_id, eff.credited_units))
        targets.sort(
            key=lambda t: (
                account_order.get(t[2], len(account_order)),
                0 if t[0] == "lot" else 1,
                getattr(t[1], "acq_date", getattr(t[1], "credited_on", None)),
                getattr(t[1], "remaining_units", getattr(t[1], "credited_units", ZERO)),
                getattr(t[1], "remaining_cost", ZERO),
                getattr(t[1], "lot_id", 0),
            )
        )
        total_units = sum((u for *_, u in targets), ZERO)
        if total_units <= ZERO:
            continue
        remaining = total_loss
        for i, (kind, target, _account_id, units) in enumerate(targets):
            if i == len(targets) - 1:
                share = remaining
            else:
                share = (total_loss * units / total_units).quantize(
                    PAISE, rounding=ROUND_FLOOR
                )
                if share > remaining:
                    share = remaining
            if share > ZERO:
                note = bonus_cost_adjustment_note(share)
                if kind == "lot":
                    lot = target
                    assert isinstance(lot, OpenLot)
                    lot.remaining_cost += share
                    lot.bonus_stripping_adjustment += share
                    lot.unit_cost = (
                        lot.remaining_cost / lot.remaining_units
                        if lot.remaining_units > ZERO
                        else ZERO
                    )
                    lot.bonus_stripping_note = _join_notes(lot.bonus_stripping_note, note)
                else:
                    eff = target
                    assert isinstance(eff, BonusEffect)
                    add_pending(action_id, eff.account_id, amount=share, note=note)
            remaining -= share

    updates: list[PendingBonusUpdate] = []
    for (action_id, account_id), slot in pending_updates.items():
        notes = [n for n in slot["notes"] if n]
        unk = [n for n in slot["unknown_notes"] if n]
        updates.append(
            PendingBonusUpdate(
                action_id=action_id,
                account_id=account_id,
                add_amount=slot["amount"],
                add_note=" ".join(notes) if notes else None,
                cost_unknown_note=" ".join(unk) if unk else None,
            )
        )
    return updates


def statement_bonus_difference_note(
    account_label: str,
    *,
    bonus_units: Decimal,
    statement_units: Decimal,
    whole_units: bool,
) -> str | None:
    """Shared message when a saved bonus and its statement credit differ by 1 unit or more."""
    difference = abs(bonus_units - statement_units)
    if difference < ONE:
        return None
    noun = ("share" if bonus_units == ONE else "shares") if whole_units else "units"
    larger = max(bonus_units, statement_units)
    if statement_units > bonus_units:
        return (
            f"{account_label}: this bonus gives {_plain(bonus_units)} {noun}, while the statement "
            f"credits {_plain(statement_units)} {noun}. The larger number is counted "
            f"({_plain(larger)}), never their sum; {_plain(statement_units - bonus_units)} stay as "
            "an unlinked statement bonus credit and the warning still applies to them."
        )
    return (
        f"{account_label}: the statement credits {_plain(statement_units)} {noun}, while this "
        f"bonus gives {_plain(bonus_units)} {noun}. The larger number is counted "
        f"({_plain(larger)}), never their sum."
    )


def statement_bonus_difference_notes(
    ledger: Ledger,
    replay: ReplayResult,
    *,
    action_id: int | None = None,
    pan: str | None = None,
) -> list[str]:
    """One note per account/action whose saved bonus and statement credits differ by >= 1 unit."""
    totals = getattr(replay, "statement_bonus_credit_totals_by_action", {}) or {}
    effects = {
        (effect.action_id, effect.account_id): effect
        for effect in replay.corporate_action_effects
    }
    out: list[str] = []
    noted_groups: set[tuple[int, str]] = set()
    effect_inst_kind: dict[int, str] = {}
    for aid, account_id in effects:
        acc = ledger.accounts.get(account_id)
        if acc is None:
            continue
        for actions in ledger.corporate_actions.values():
            for ca in actions:
                if ca.id == aid:
                    inst = ledger.instruments.get(ca.instrument_id)
                    if inst is not None:
                        effect_inst_kind[aid] = inst.effective_kind
    for (aid, account_id), statement_units in sorted(
        totals.items(), key=lambda item: (item[0][0], item[0][1])
    ):
        if action_id is not None and aid != action_id:
            continue
        acc = ledger.accounts.get(account_id)
        if acc is None or (pan is not None and acc.owner_pan != pan):
            continue
        inst_kind = ""
        effect = effects.get((aid, account_id))
        # Bonuses are market-wide; get the instrument kind from the effect or the ledger action.
        if effect is not None:
            inst = ledger.instruments.get(effect.instrument_id)
            inst_kind = inst.effective_kind if inst is not None else ""
        else:
            inst_kind = effect_inst_kind.get(aid, "")
        bonus_units = effect.credited_units if effect is not None else ZERO
        note = statement_bonus_difference_note(
            format_account_label(acc.institution, acc.external_id, acc.kind),
            bonus_units=bonus_units,
            statement_units=statement_units,
            whole_units=inst_kind in ("equity", "etf"),
        )
        if note:
            out.append(note)
            noted_groups.add((aid, acc.owner_pan or f"account:{acc.id}"))

    # With several accounts, one account can use up the whole credit so the others are never
    # compared on their own: say how many bonus units the statement does not credit at all.
    bonus_by_group: dict[tuple[int, str], Decimal] = defaultdict(lambda: ZERO)
    statement_by_group: dict[tuple[int, str], Decimal] = defaultdict(lambda: ZERO)
    accounts_by_group: dict[tuple[int, str], list[str]] = defaultdict(list)
    inst_by_group: dict[tuple[int, str], int] = {}
    for (aid, account_id), effect in effects.items():
        if action_id is not None and aid != action_id:
            continue
        acc = ledger.accounts.get(account_id)
        if acc is None or (pan is not None and acc.owner_pan != pan):
            continue
        gkey = (aid, acc.owner_pan or f"account:{acc.id}")
        bonus_by_group[gkey] += effect.credited_units
        inst_by_group[gkey] = effect.instrument_id
        label = format_account_label(acc.institution, acc.external_id, acc.kind)
        if label not in accounts_by_group[gkey]:
            accounts_by_group[gkey].append(label)
    for (aid, account_id), statement_units in totals.items():
        if action_id is not None and aid != action_id:
            continue
        acc = ledger.accounts.get(account_id)
        if acc is None or (pan is not None and acc.owner_pan != pan):
            continue
        gkey = (aid, acc.owner_pan or f"account:{acc.id}")
        statement_by_group[gkey] += statement_units
    for gkey in sorted(bonus_by_group, key=lambda k: (k[0], k[1])):
        if gkey in noted_groups:
            continue
        bonus_total = bonus_by_group[gkey]
        statement_total = statement_by_group.get(gkey, ZERO)
        if statement_total <= ZERO or bonus_total - statement_total < ONE:
            continue
        aid = gkey[0]
        inst = ledger.instruments.get(inst_by_group.get(gkey, -1))
        inst_name = inst.name if inst is not None else "Bonus"
        inst_kind = (
            inst.effective_kind
            if inst is not None
            else effect_inst_kind.get(aid, "")
        )
        whole = inst_kind in ("equity", "etf")
        missing = bonus_total - statement_total
        noun = ("share" if bonus_total == ONE else "shares") if whole else "units"
        missing_noun = ("share" if missing == ONE else "shares") if whole else "units"
        labels = ", ".join(sorted(accounts_by_group.get(gkey, [])))
        if labels:
            inst_name = f"{inst_name} ({labels})"
        out.append(
            f"{inst_name}: this bonus gives {_plain(bonus_total)} {noun} across accounts, while "
            f"the statement credits {_plain(statement_total)} {noun}. "
            f"{_plain(missing)} {missing_noun} {'is' if missing == ONE else 'are'} missing from the "
            "statement; the bonus units are counted."
        )
    return out


def statement_bonus_credit_warning_lines(
    ledger: Ledger, replay: ReplayResult | None = None
) -> list[tuple[tuple[object, ...], str]]:
    """Warnings for statement bonus credits with no saved action, keyed for preview comparison.

    The same note is shown on the sale row, the realized totals and the tax estimate (#125).
    """
    if replay is None:
        from chavanni.core.ledger.engine import replay_lots

        replay = replay_lots(ledger)
    out: list[tuple[tuple[object, ...], str]] = []
    for m in replay.closed_matches:
        if not m.bonus_stripping_pending or not m.bonus_stripping_note:
            continue
        inst = ledger.instruments.get(m.instrument_id)
        acc = ledger.accounts.get(m.account_id)
        name = inst.name if inst is not None else f"instrument {m.instrument_id}"
        label = format_account_label(acc.institution, acc.external_id, acc.kind) if acc is not None else "account"
        key = (
            m.instrument_id,
            m.account_id,
            m.sell_event_id,
            m.sell_date,
            m.acq_date,
            m.units,
            m.bonus_stripping_credit_date,
            m.bonus_stripping_note,
        )
        out.append(
            (
                key,
                f"Bonus stripping may apply for {name} ({label}): {m.bonus_stripping_note}",
            )
        )
    return out


def statement_bonus_preview_messages(
    ledger: Ledger, replay: ReplayResult | None = None
) -> list[str]:
    """All statement-bonus messages an import preview shows, from one replay."""
    if replay is None:
        from chavanni.core.ledger.engine import replay_lots

        replay = replay_lots(ledger)
    messages = [
        text for _key, text in statement_bonus_credit_warning_lines(ledger, replay)
    ]
    messages.extend(statement_bonus_difference_notes(ledger, replay))
    return list(dict.fromkeys(messages))


def harvest_loss_ignored_note(
    ledger: Ledger,
    replay: ReplayResult,
    lot: OpenLot,
    *,
    on_date: date,
    market_value: Decimal | None,
    cost: Decimal,
) -> str | None:
    """Why a hypothetical sale of `lot` at a loss on `on_date` would have its loss ignored.

    Used by tax harvesting so it never suggests a loss this rule would ignore. Returns the
    one-line "not verified" reason, or None when the loss would be allowed.
    """
    if market_value is None:
        return None
    if to_paisa(market_value) - to_paisa(cost) >= ZERO:
        return None
    inst = ledger.instruments.get(lot.instrument_id)
    if inst is None or not lot.acquired_known:
        return None
    if not bonus_stripping_applies(inst.effective_kind, on_date):
        return None
    actions = [
        ca
        for ca in ledger.corporate_actions.get(lot.instrument_id, [])
        if ca.action_kind == "BONUS" and ca.ex_date <= on_date
    ]
    actions.sort(key=_effective_sort_key)
    splits = ledger.corporate_actions.get(lot.instrument_id, [])
    acct = ledger.accounts.get(lot.account_id)
    lot_owner = acct.owner_pan if acct is not None else lot.owner_pan
    if lot_owner is None:
        return None
    pan_accounts = {a.id for a in ledger.accounts.values() if a.owner_pan == lot_owner}
    matched_out_ids = {
        mv.out_event_id for mv in (getattr(replay, "matched_moves", ()) or ())
    }
    matched_in_ids = {
        mv.in_event_id for mv in (getattr(replay, "matched_moves", ()) or ())
    }
    for ca in actions:
        rec, used_ex = effective_record_date(ca)
        if not _in_sale_window(on_date, rec):
            continue
        if not _in_buy_window(lot.acq_date, rec, ca):
            continue
        tracked = sum(
            (
                other.remaining_units
                for other in replay.open_lots
                if other.bonus_action_id == ca.id
                and other.instrument_id == lot.instrument_id
                and other.remaining_units > ZERO
                and other.account_id in pan_accounts
            ),
            ZERO,
        ) + sum(
            (
                eff.credited_units
                for eff in replay.pending_bonus_credits
                if eff.action_id == ca.id
                and eff.credited_units > ZERO
                and eff.account_id in pan_accounts
            ),
            ZERO,
        )
        left = _units_as_on(
            (
                (match.sell_date, match.units)
                for match in replay.closed_matches
                if match.instrument_id == lot.instrument_id
                and match.sell_event_type == "TRANSFER_OUT"
                and match.sale_price_known
                and match.sell_event_id not in matched_out_ids
                and match.bonus_action_id == ca.id
                and match.sell_date <= on_date
                and match.units > ZERO
            ),
            on_date,
            splits,
        )
        incoming = [
            ev
            for ev in ledger.events
            if ev.instrument_id == lot.instrument_id
            and ev.event_type == "TRANSFER_IN"
            and ev.id not in matched_in_ids
            and ev.account_id in pan_accounts
            and rec <= ev.trade_date <= on_date
            and abs(ev.quantity) > ZERO
        ]
        incoming_units = _units_as_on(
            ((ev.trade_date, abs(ev.quantity)) for ev in incoming), on_date, splits
        )
        incoming_accounts = {ev.account_id for ev in incoming}
        held_in_incoming = sum(
            (
                other.remaining_units
                for other in replay.open_lots
                if other.instrument_id == lot.instrument_id
                and other.remaining_units > ZERO
                and other.account_id in incoming_accounts
                # The lot that would be sold is no longer held after the sale.
                and (other.lot_id, other.account_id) != (lot.lot_id, lot.account_id)
            ),
            ZERO,
        )
        moved = min(left, incoming_units, held_in_incoming)
        if tracked + moved > ZERO:
            date_text = _date_text(rec, used_ex)
            return (
                "Not verified: selling this lot at a loss now would have that loss ignored "
                "under s.94(8) / s.175(9)-(10) because bonus units from the action are still "
                f"held ({date_text}; {BONUS_STRIPPING_RULE_REF})."
            )
    return None
