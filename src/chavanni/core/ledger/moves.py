"""Pure matching and fact-carrying helpers for own-account moves and fund mergers (issue #24).

The replay itself moves units exactly as main; these functions only match rows up front and build
the carried lots for a matched incoming row.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_DOWN, Decimal, localcontext

from chavanni.core.ledger.models import (
    ZERO,
    Account,
    Ledger,
    LedgerEvent,
    MatchedMove,
    OpenLot,
)
from chavanni.core.ledger.quality import (
    USER_ENTERED_COST_KEY,
    AcquisitionFacts,
    is_bonus_credit,
    normalize_demat_id,
)
from chavanni.core.ledger.settlement import (
    KIND_MARKET,
    classify_narration,
    default_lot_key,
    depository_side,
    is_depository_row,
    is_market_sale,
)

_CASH_KINDS = frozenset({"epf", "ppf"})


def _join_notes_local(*notes: str | None) -> str | None:
    kept = [n for n in notes if n]
    return " ".join(kept) if kept else None


def _split_value(total: Decimal, slice_units: Sequence[Decimal]) -> list[Decimal]:
    total_qty = sum(slice_units, ZERO)
    if not slice_units:
        return []
    if len(slice_units) == 1:
        return [total]
    out: list[Decimal] = []
    allocated = ZERO
    paise = Decimal("0.01")
    for units in slice_units[:-1]:
        part = (total * units / total_qty).quantize(paise)
        out.append(part)
        allocated += part
    out.append(total - allocated)
    return out


# Quantities are kept to 8 decimal places (the app's event quantity precision).  Splitting
# arriving units at this precision and giving the last slice the exact remainder makes the sum
# of the lots equal to the arriving quantity exactly under the replay's Decimal arithmetic, so no
# sub-precision dust is left to look like an unknown purchase.
_UNIT_QUANTUM = Decimal("0.00000001")


def _split_units(total: Decimal, weights: Sequence[Decimal]) -> list[Decimal]:
    """Split ``total`` units in proportion to ``weights``, rounded down to 8 decimals.

    The last slice takes the exact remaining quantity, so the parts always add up to ``total``.
    """
    if not weights:
        return []
    if len(weights) == 1:
        return [total]
    weight_total = sum(weights, ZERO)
    if weight_total <= ZERO:
        return [total, *([ZERO] * (len(weights) - 1))]
    out: list[Decimal] = []
    remaining = total
    with localcontext() as ctx:
        ctx.prec = 60
        for weight in weights[:-1]:
            part = (total * weight / weight_total).quantize(
                _UNIT_QUANTUM, rounding=ROUND_DOWN
            )
            if part < ZERO:
                part = ZERO
            if part > remaining:
                part = remaining
            out.append(part)
            remaining -= part
    out.append(remaining)
    return out


OWN_TRANSFER_MATCH_DAYS = 3
FUND_MERGER_MATCH_DAYS = 3
_MERGER_TEXT_RE = re.compile(
    r"\b(?:merger|mergers|merged|merging|amalgamation|amalgamate|amalgamated|amalgamating)\b",
    re.IGNORECASE,
)
_MOVE_BLOCKED_WORDS_RE = re.compile(
    r"\b(?:settlement|settle|pledge|bonus|merger|mergers|amalgamation|amalgamated|"
    r"amalgamating|demerger|gift|transmission|reversal|"
    r"market\s+(?:purchase|sale|buy|sell|trade)|purchase|purchased|buy|bought|sell|sale|sold|"
    r"pay\s*(?:in|out)|clearing|exchange\s+(?:trade|settlement))\b",
    re.IGNORECASE,
)
_MERGER_BLOCKED_WORDS_RE = re.compile(
    r"\b(?:settlement|settle|pledge|bonus|demerger|gift|transmission|reversal|"
    r"market\s+(?:purchase|sale|buy|sell|trade)|purchase|purchased|buy|bought|sell|sale|sold|"
    r"pay\s*(?:in|out)|clearing|exchange\s+(?:trade|settlement))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class EventPairMatches:
    """Outgoing -> incoming event ids matched between accounts/folios (one-to-one)."""

    out_to_in: dict[int, int] = field(default_factory=dict)
    in_to_out: dict[int, int] = field(default_factory=dict)
    # out event id -> "own_transfer" | "fund_merger"
    kinds: dict[int, str] = field(default_factory=dict)

    @property
    def matched_event_ids(self) -> set[int]:
        return set(self.out_to_in) | set(self.in_to_out)


def row_words(ev: LedgerEvent) -> str:
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    if not detail:
        return ""
    return " ".join(
        str(detail.get(key) or "") for key in ("description", "narration", "transfer_reason")
    ).strip()


def move_row_blocked(ev: LedgerEvent) -> bool:
    """A row whose own fields or words say it is not a plain own-account transfer."""
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    if detail.get("merger") or detail.get("transfer_reason") or detail.get("cas_reversal"):
        return True
    if is_bonus_credit(detail):
        return True
    if is_market_sale(ev.event_type, detail) or classify_narration(detail) == KIND_MARKET:
        return True
    text = row_words(ev)
    return bool(text and _MOVE_BLOCKED_WORDS_RE.search(text))


def _merger_row_blocked(ev: LedgerEvent) -> bool:
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    if detail.get("transfer_reason") or detail.get("cas_reversal"):
        return True
    if is_bonus_credit(detail):
        return True
    if is_market_sale(ev.event_type, detail) or classify_narration(detail) == KIND_MARKET:
        return True
    text = row_words(ev)
    return bool(text and _MERGER_BLOCKED_WORDS_RE.search(text))


def _says_merger(ev: LedgerEvent) -> bool:
    text = row_words(ev)
    return bool(text and _MERGER_TEXT_RE.search(text))


def _matching_events(ledger: Ledger, cutoff: date) -> list[tuple[LedgerEvent, Account]]:
    out: list[tuple[LedgerEvent, Account]] = []
    for ev in ledger.events:
        if ev.trade_date > cutoff:
            continue
        acc = ledger.accounts.get(ev.account_id)
        if acc is None or acc.status == "superseded" or acc.superseded_by is not None:
            continue
        if ev.source_kind == "reversal":
            continue
        out.append((ev, acc))
    return out


def _match_quantity(ev: LedgerEvent) -> Decimal:
    return abs(ev.quantity)


def _corporate_action_between(
    ledger: Ledger,
    instrument_ids: Iterable[int],
    out_date: date,
    in_date: date,
) -> bool:
    for iid in set(instrument_ids):
        for ca in ledger.corporate_actions.get(iid, ()):
            if (
                ca.action_kind in ("SPLIT", "BONUS", "MERGER", "DEMERGER")
                and out_date < ca.ex_date <= in_date
            ):
                return True
    return False


def counterparty_ok(lev: LedgerEvent, lacc: Account, rev: LedgerEvent, racc: Account) -> bool:
    for ev, other in ((lev, racc), (rev, lacc)):
        detail = ev.detail if isinstance(ev.detail, dict) else {}
        raw = detail.get("counter_bo_id")
        if raw is not None and str(raw).strip():
            other_no = normalize_demat_id(other.external_id)
            if not other_no or normalize_demat_id(str(raw)) != other_no:
                return False
    return True


def mutual_unique(
    outs: list[tuple[LedgerEvent, Account]],
    ins: list[tuple[LedgerEvent, Account]],
    accepts,
) -> dict[int, int]:
    """A pair links only when each row is the other's only acceptable candidate."""
    out_candidates = {
        lev.id: [rev.id for rev, racc in ins if accepts(lev, lacc, rev, racc)]
        for lev, lacc in outs
    }
    in_candidates = {
        rev.id: [lev.id for lev, lacc in outs if accepts(lev, lacc, rev, racc)]
        for rev, racc in ins
    }
    return {
        out_id: candidates[0]
        for out_id, candidates in out_candidates.items()
        if len(candidates) == 1 and in_candidates.get(candidates[0]) == [out_id]
    }


def match_own_transfers(ledger: Ledger, cutoff: date | None = None) -> EventPairMatches:
    """Match an own-account transfer out and in (same PAN, share/fund, units; out <= in <= out+3)."""
    cut = cutoff or ledger.as_of
    key = ("own_transfer_matches", cut)
    cached = ledger.memo.get(key)
    if isinstance(cached, EventPairMatches):
        return cached
    outs: list[tuple[LedgerEvent, Account]] = []
    ins: list[tuple[LedgerEvent, Account]] = []
    for ev, acc in _matching_events(ledger, cut):
        inst = ledger.instruments.get(ev.instrument_id)
        if inst is None or inst.kind in _CASH_KINDS:
            continue
        if _match_quantity(ev) <= ZERO:
            continue
        if ev.event_type == "TRANSFER_OUT" and not move_row_blocked(ev):
            outs.append((ev, acc))
        elif ev.event_type == "TRANSFER_IN" and not move_row_blocked(ev):
            ins.append((ev, acc))

    def accepts(
        lev: LedgerEvent, lacc: Account, rev: LedgerEvent, racc: Account
    ) -> bool:
        if not lacc.owner_pan or lacc.owner_pan != racc.owner_pan:
            return False
        if lev.account_id == rev.account_id:
            return False
        if lev.instrument_id != rev.instrument_id or _match_quantity(lev) != _match_quantity(rev):
            return False
        out_day, in_day = lev.printed_date or lev.trade_date, rev.printed_date or rev.trade_date
        if not 0 <= (in_day - out_day).days <= OWN_TRANSFER_MATCH_DAYS:
            return False
        if not counterparty_ok(lev, lacc, rev, racc):
            return False
        return not _corporate_action_between(
            ledger, (lev.instrument_id,), lev.trade_date, rev.trade_date
        )

    pairs = mutual_unique(outs, ins, accepts)
    result = EventPairMatches(
        out_to_in=pairs,
        in_to_out={in_id: out_id for out_id, in_id in pairs.items()},
        kinds={out_id: "own_transfer" for out_id in pairs},
    )
    ledger.memo[key] = result
    return result


def _is_merger_out(ev: LedgerEvent, ledger: Ledger) -> bool:
    inst = ledger.instruments.get(ev.instrument_id)
    if inst is None or inst.effective_kind != "mutual_fund":
        return False
    if ev.event_type == "SWITCH_OUT_MERGER":
        return True
    if ev.event_type != "TRANSFER_OUT" or _merger_row_blocked(ev):
        return False
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    if detail.get("merger"):
        return True
    return (
        is_depository_row(ev)
        and depository_side(ev) == "out"
        and _says_merger(ev)
    )


def _is_merger_in(ev: LedgerEvent, ledger: Ledger) -> bool:
    inst = ledger.instruments.get(ev.instrument_id)
    if inst is None or inst.effective_kind != "mutual_fund":
        return False
    if ev.event_type == "SWITCH_IN_MERGER":
        return True
    if ev.event_type != "TRANSFER_IN" or _merger_row_blocked(ev):
        return False
    return (
        is_depository_row(ev)
        and depository_side(ev) == "in"
        and _says_merger(ev)
    )


def _drop_cycle_mergers(
    pairs: dict[int, int], events_by_id: Mapping[int, LedgerEvent]
) -> dict[int, int]:
    """A cycle of fund mergers means no match for the edges taking part in it."""
    edges: dict[int, set[int]] = defaultdict(set)
    for out_id, in_id in pairs.items():
        out_ev, in_ev = events_by_id.get(out_id), events_by_id.get(in_id)
        if out_ev is not None and in_ev is not None:
            edges[out_ev.instrument_id].add(in_ev.instrument_id)

    def reaches(start: int, target: int) -> bool:
        seen = {start}
        stack = [start]
        while stack:
            cur = stack.pop()
            if cur == target:
                return True
            for nxt in edges.get(cur, ()):
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return False

    keep: dict[int, int] = {}
    for out_id, in_id in pairs.items():
        out_ev, in_ev = events_by_id.get(out_id), events_by_id.get(in_id)
        if out_ev is None or in_ev is None:
            continue
        if out_ev.instrument_id != in_ev.instrument_id and reaches(
            in_ev.instrument_id, out_ev.instrument_id
        ):
            continue
        keep[out_id] = in_id
    return keep


def match_fund_mergers(ledger: Ledger, cutoff: date | None = None) -> EventPairMatches:
    """Match a mutual fund merger's outgoing and incoming rows (same PAN, different funds)."""
    cut = cutoff or ledger.as_of
    key = ("fund_merger_matches", cut)
    cached = ledger.memo.get(key)
    if isinstance(cached, EventPairMatches):
        return cached
    events_by_id = {ev.id: ev for ev in ledger.events}
    outs: list[tuple[LedgerEvent, Account]] = []
    ins: list[tuple[LedgerEvent, Account]] = []
    for ev, acc in _matching_events(ledger, cut):
        if _match_quantity(ev) <= ZERO:
            continue
        if _is_merger_out(ev, ledger):
            outs.append((ev, acc))
        elif _is_merger_in(ev, ledger):
            ins.append((ev, acc))

    def accepts_base(
        lev: LedgerEvent, lacc: Account, rev: LedgerEvent, racc: Account
    ) -> bool:
        if not lacc.owner_pan or lacc.owner_pan != racc.owner_pan:
            return False
        if lev.instrument_id == rev.instrument_id:
            return False
        if lev.trade_date > rev.trade_date:
            return False
        if (rev.trade_date - lev.trade_date).days > FUND_MERGER_MATCH_DAYS:
            return False
        if _corporate_action_between(
            ledger,
            (lev.instrument_id, rev.instrument_id),
            lev.trade_date,
            rev.trade_date,
        ):
            return False
        return True

    def accepts(
        lev: LedgerEvent, lacc: Account, rev: LedgerEvent, racc: Account
    ) -> bool:
        if not accepts_base(lev, lacc, rev, racc):
            return False
        a, b = abs(lev.amount), abs(rev.amount)
        if a > ZERO and b > ZERO and abs(a - b) > max(a, b) * Decimal("0.01"):
            return False
        return True

    pairs = mutual_unique(outs, ins, accepts)
    # A one-row merger whose incoming cost was entered by the user: the entered cost can differ
    # from the old fund's statement value, and must not unlink the pair (#138). Multi-row
    # mergers keep main's stricter matching.
    paired_out = set(pairs)
    paired_in = set(pairs.values())
    unpaired_outs = [(ev, acc) for ev, acc in outs if ev.id not in paired_out]
    for lev, lacc in unpaired_outs:
        out_cands = [
            (rev, racc) for rev, racc in ins if accepts_base(lev, lacc, rev, racc)
        ]
        if len(out_cands) != 1:
            continue
        rev, racc = out_cands[0]
        if rev.id in paired_in:
            continue
        in_cands = [
            (oev, oacc) for oev, oacc in outs if accepts_base(oev, oacc, rev, racc)
        ]
        if len(in_cands) != 1:
            continue
        detail = rev.detail if isinstance(rev.detail, dict) else {}
        if detail.get(USER_ENTERED_COST_KEY) is not True:
            continue
        pairs[lev.id] = rev.id
        paired_out.add(lev.id)
        paired_in.add(rev.id)
    pairs = _drop_cycle_mergers(pairs, events_by_id)
    result = EventPairMatches(
        out_to_in=pairs,
        in_to_out={in_id: out_id for out_id, in_id in pairs.items()},
        kinds={out_id: "fund_merger" for out_id in pairs},
    )
    ledger.memo[key] = result
    return result




def move_matches(ledger: Ledger, cutoff: date | None = None) -> EventPairMatches:
    """Own-account transfers and fund mergers, cached once for one cutoff."""
    cut = cutoff or ledger.as_of
    key = ("move_matches", cut)
    cached = ledger.memo.get(key)
    if isinstance(cached, EventPairMatches):
        return cached
    own = match_own_transfers(ledger, cut)
    mergers = match_fund_mergers(ledger, cut)
    pairs = {**own.out_to_in, **mergers.out_to_in}
    result = EventPairMatches(
        out_to_in=pairs,
        in_to_out={in_id: out_id for out_id, in_id in pairs.items()},
        kinds={**own.kinds, **mergers.kinds},
    )
    ledger.memo[key] = result
    return result


def lot_queue_date(lot: OpenLot) -> date:
    """FIFO selling date: the date credited for transfer-in/merger lots, else the acq date."""
    return lot.queue_date or lot.acq_date


def lot_fifo_key(lot: OpenLot) -> tuple[object, ...]:
    """The lot's one comparable key (same shape for every lot)."""
    return lot.fifo_key or default_lot_key(lot.acq_date, lot.lot_id)


def lot_order_key(lot: OpenLot) -> tuple[object, ...]:
    """Queue order: by queue date, then by the original lot's key through actions and moves."""
    return (lot_queue_date(lot), lot_fifo_key(lot))


def lot_sell_order_key(lot: OpenLot, selling_account_id: int) -> tuple[object, ...]:
    """Selection order in a shared demat queue.

    Oldest queue day first, then the lot's own purchase-date key (so a merger's carried older
    purchase still leaves first), then the selling account's own units first on a same-day tie,
    then the rest of the one unified key.
    """
    fk = lot_fifo_key(lot)
    return (
        lot_queue_date(lot),
        fk[0],
        0 if lot.account_id == selling_account_id else 1,
        *fk[1:],
    )


_GIFT_WORDS_RE = re.compile(r"\b(?:gift|transmission)\b", re.IGNORECASE)


def unmatched_own_transfer_candidate(ledger: Ledger, ev: LedgerEvent) -> bool:
    """Whether an unmatched incoming transfer has a same-person outgoing row that could be its
    own-account move (for example a tie, a date outside the matching window or units that differ).
    Such a row is not cited as a gift; only unmatched transfers with no own-account counterpart are.
    """
    if ev.event_type != "TRANSFER_IN":
        return False
    acc = ledger.accounts.get(ev.account_id)
    if (
        acc is None
        or not acc.owner_pan
        or acc.status == "superseded"
        or acc.superseded_by is not None
        or ev.source_kind == "reversal"
        or move_row_blocked(ev)
    ):
        return False
    in_day = ev.printed_date or ev.trade_date
    for other in ledger.events:
        if (
            other.event_type != "TRANSFER_OUT"
            or other.id == ev.id
            or other.instrument_id != ev.instrument_id
            or other.trade_date > ledger.as_of
            or other.source_kind == "reversal"
            or move_row_blocked(other)
        ):
            continue
        oacc = ledger.accounts.get(other.account_id)
        if (
            oacc is None
            or oacc.id == acc.id
            or not oacc.owner_pan
            or oacc.owner_pan != acc.owner_pan
            or oacc.status == "superseded"
            or oacc.superseded_by is not None
        ):
            continue
        out_day = other.printed_date or other.trade_date
        # The unmatched row did not meet the 3-day out-before-in matching rule (a tie, different
        # units, a corporate action or a later credit); still treat a nearby same-person row as
        # its own-account counterpart rather than calling it a gift.
        if abs((in_day - out_day).days) > 14:
            continue
        if not counterparty_ok(other, oacc, ev, acc):
            continue
        return True
    return False


def acquisition_transfer_rules(
    ev: LedgerEvent, *, matched_move: bool = False, ledger: Ledger | None = None
) -> tuple[str, ...]:
    """Tax rules that explain how an acquisition row's units arrived.

    An incoming transfer that is not proven to be a move between the person's own accounts
    is treated as received from another person (gift or inheritance), never cited as an
    own-account move. Matched own transfers add their rule in `carried_incoming_lots`, and an
    unmatched row with an own-account counterpart on record cites the own-account rule.
    """
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    reason = detail.get("transfer_reason")
    if reason in ("gift", "transmission"):
        return ("gift_or_inheritance",)
    text = row_words(ev)
    if _GIFT_WORDS_RE.search(text):
        return ("gift_or_inheritance",)
    if ev.event_type == "SWITCH_IN_MERGER" or (
        ev.event_type == "TRANSFER_IN"
        and (detail.get("merger") or _MERGER_TEXT_RE.search(text))
    ):
        return ("fund_scheme_merger",)
    if ev.event_type == "TRANSFER_IN":
        if matched_move or (
            ledger is not None and unmatched_own_transfer_candidate(ledger, ev)
        ):
            return ("own_account_transfer",)
        return ("gift_or_inheritance",)
    return ()


@dataclass(frozen=True, slots=True)
class CarriedSlice:
    """The facts of one closed source-lot slice, to recreate on the matched incoming row."""

    out_event_id: int
    lot_id: int
    full_lot: bool
    source_units: Decimal
    cost_amount: Decimal
    fees: Decimal
    acq_date: date
    recorded_on: date | None
    split_date: date | None
    is_sgb_primary: bool
    cost_known: bool
    acquired_known: bool
    quality_note: str | None
    event_type: str
    bonus_action_id: int | None
    bonus_stripping_adjustment: Decimal
    bonus_stripping_note: str | None
    fmv_2018_per_unit: Decimal | None
    fmv_2018_carried: bool
    fmv_2018_source_instrument_id: int | None
    origin_event_id: int
    transfer_rule_ids: tuple[str, ...]
    statement_bonus_credit_id: int | None
    fifo_key: tuple[object, ...] = ()

    @classmethod
    def from_match(
        cls,
        m,
        *,
        full_lot: bool,
        recorded_on: date | None,
        out_event_id: int,
    ) -> CarriedSlice:
        return cls(
            out_event_id=out_event_id,
            lot_id=m.lot_id,
            full_lot=full_lot,
            source_units=m.units,
            cost_amount=m.cost_amount,
            fees=m.allocated_acq_fees,
            acq_date=m.acq_date,
            recorded_on=recorded_on,
            split_date=m.split_date,
            is_sgb_primary=m.is_sgb_primary,
            cost_known=m.cost_known,
            acquired_known=m.acquired_known,
            quality_note=m.quality_note,
            event_type=m.lot_event_type,
            bonus_action_id=m.bonus_action_id,
            bonus_stripping_adjustment=m.bonus_stripping_adjustment,
            bonus_stripping_note=m.bonus_stripping_note,
            fmv_2018_per_unit=m.fmv_2018_per_unit,
            fmv_2018_carried=m.fmv_2018_carried,
            fmv_2018_source_instrument_id=m.fmv_2018_source_instrument_id,
            origin_event_id=(
                m.order_source_event_id
                if m.order_uncertain and m.order_source_event_id is not None
                else m.origin_event_id
                if m.origin_event_id is not None
                else m.lot_id
            ),
            transfer_rule_ids=m.transfer_rule_ids,
            statement_bonus_credit_id=m.statement_bonus_credit_id,
            fifo_key=getattr(m, "fifo_key", ()),
        )


def incoming_main_lot(
    ev: LedgerEvent,
    *,
    instrument_id: int,
    account_id: int,
    owner_pan: str | None,
    qty: Decimal,
    amount: Decimal,
    fees: Decimal,
    facts: AcquisitionFacts,
    acq_date: date,
    split_date: date | None,
    lot_id: int,
    transfer_rule_ids: tuple[str, ...],
    statement_bonus_credit_id: int | None,
    recorded_on: date | None = None,
    queue_by_credit: bool = True,
    fifo_key: tuple[object, ...] = (),
) -> OpenLot:
    return OpenLot(
        lot_id=lot_id,
        account_id=account_id,
        instrument_id=instrument_id,
        owner_pan=owner_pan,
        acq_date=acq_date,
        event_type=ev.event_type,
        original_units=qty,
        remaining_units=qty,
        unit_cost=(amount / qty if qty > ZERO else ZERO),
        remaining_cost=amount,
        remaining_fees=fees,
        is_sgb_primary=(ev.event_type == "SGB_ISSUE"),
        cost_known=facts.cost_known,
        acquired_known=facts.acquired_known,
        quality_note=facts.note,
        recorded_on=recorded_on or ev.trade_date,
        split_date=split_date,
        origin_event_id=ev.id,
        transfer_rule_ids=transfer_rule_ids,
        statement_bonus_credit_id=statement_bonus_credit_id,
        queue_date=(
            ev.trade_date
            if queue_by_credit and ev.event_type in ("TRANSFER_IN", "SWITCH_IN_MERGER")
            else None
        ),
        fifo_key=fifo_key,
    )


def carried_incoming_lots(
    ledger: Ledger,
    ev: LedgerEvent,
    *,
    instrument_id: int,
    account_id: int,
    owner_pan: str | None,
    qty: Decimal,
    amount: Decimal,
    fees: Decimal,
    facts: AcquisitionFacts,
    acq_date: date,
    split_date: date | None,
    out_ev: LedgerEvent,
    out_qty: Decimal,
    slices: Sequence[CarriedSlice],
    match_kind: str,
    next_lot_id: list[int],
) -> list[OpenLot]:
    """Create the lots the matched incoming row carries, using main's facts only as fallback."""
    pair_rule = (
        "fund_scheme_merger"
        if match_kind == "fund_merger"
        else "own_account_transfer"
    )
    base_rules = tuple(
        dict.fromkeys((*acquisition_transfer_rules(ev, matched_move=True), pair_rule))
    )
    if not slices:
        return [
            incoming_main_lot(
                ev,
                instrument_id=instrument_id,
                account_id=account_id,
                owner_pan=owner_pan,
                qty=qty,
                amount=amount,
                fees=fees,
                facts=facts,
                acq_date=acq_date,
                split_date=split_date,
                lot_id=ev.id,
                transfer_rule_ids=base_rules,
                statement_bonus_credit_id=None,
            )
        ]

    slice_units = [sl.source_units for sl in slices]
    consumed_units = sum(slice_units, ZERO)
    effective_out_qty = out_qty if out_qty > ZERO else consumed_units
    has_remainder = consumed_units < effective_out_qty
    weights = list(slice_units)
    if has_remainder:
        weights.append(effective_out_qty - consumed_units)
    target_units = _split_units(qty, weights)
    entries: list[tuple[CarriedSlice | None, Decimal]] = []
    dropped: list[CarriedSlice] = []
    for idx, sl in enumerate(slices):
        if idx < len(target_units) and target_units[idx] > ZERO:
            entries.append((sl, target_units[idx]))
        else:
            dropped.append(sl)
    if has_remainder and len(target_units) > len(slices):
        rem = target_units[len(slices)]
        if rem > ZERO:
            entries.append((None, rem))
    if not entries:
        return [
            incoming_main_lot(
                ev,
                instrument_id=instrument_id,
                account_id=account_id,
                owner_pan=owner_pan,
                qty=qty,
                amount=amount,
                fees=fees,
                facts=facts,
                acq_date=acq_date,
                split_date=split_date,
                lot_id=ev.id,
                transfer_rule_ids=base_rules,
                statement_bonus_credit_id=None,
            )
        ]

    unit_parts = [u for _sl, u in entries]
    row_amount_parts = _split_value(amount, unit_parts)
    row_fee_parts = _split_value(fees, unit_parts)
    row_cost_known = facts.cost_known
    row_acq_known = facts.acquired_known
    new_lots: list[OpenLot] = []
    ev_id_used = False
    for idx, (sl, units) in enumerate(entries):
        if sl is not None and sl.full_lot:
            lot_id = sl.lot_id
            if lot_id == ev.id:
                ev_id_used = True
        elif not ev_id_used:
            lot_id = ev.id
            ev_id_used = True
        else:
            lot_id = next_lot_id[0]
            next_lot_id[0] -= 1
        row_part_cost = row_amount_parts[idx]
        row_part_fee = row_fee_parts[idx]

        if row_cost_known:
            cost = row_part_cost
            acq_fee = row_part_fee
            cost_known = True
        elif sl is not None and sl.cost_known:
            cost = sl.cost_amount
            acq_fee = sl.fees
            cost_known = True
        else:
            cost = row_part_cost
            acq_fee = row_part_fee
            cost_known = False

        if row_acq_known:
            lot_acq_date = acq_date
            acquired_known = True
        elif sl is not None and sl.acquired_known:
            lot_acq_date = sl.acq_date
            acquired_known = True
        else:
            lot_acq_date = acq_date
            acquired_known = False

        note_parts: list[str | None] = []
        if sl is not None:
            if not cost_known:
                note_parts.append(facts.note)
            elif not row_cost_known:
                note_parts.append(sl.quality_note)
            if not acquired_known and row_acq_known is False:
                note_parts.append(facts.note if sl.acquired_known else sl.quality_note or facts.note)
        else:
            note_parts.append(facts.note)

        adjustment = sl.bonus_stripping_adjustment if sl is not None else ZERO
        bonus_note = sl.bonus_stripping_note if sl is not None else None
        if idx == len(entries) - 1 and dropped and not row_cost_known:
            # A slice whose share of the arriving units rounded to zero keeps its money and its
            # unknown marks on the remaining units; nothing is lost to 8-decimal rounding (#138).
            for gone in dropped:
                cost += gone.cost_amount
                acq_fee += gone.fees
                adjustment += gone.bonus_stripping_adjustment
                gone_note = gone.quality_note or facts.note
                if not gone.cost_known:
                    cost_known = False
                    if gone_note not in note_parts:
                        note_parts.append(gone_note)
                if not gone.acquired_known:
                    acquired_known = False
                    if gone_note not in note_parts:
                        note_parts.append(gone_note)
                if gone.quality_note and gone.quality_note not in note_parts:
                    note_parts.append(gone.quality_note)
                if gone.bonus_stripping_note:
                    bonus_note = _join_notes_local(bonus_note, gone.bonus_stripping_note)
        quality_note = _join_notes_local(*note_parts) if any(note_parts) else None
        if match_kind == "fund_merger" and sl is not None:
            old_fmv = (
                sl.fmv_2018_per_unit if sl.fmv_2018_carried else ledger.nav_2018.get(out_ev.instrument_id)
            )
            if old_fmv is None:
                fmv_unit = None
            else:
                with localcontext() as ctx:
                    ctx.prec = 60
                    fmv_unit = old_fmv * effective_out_qty / qty if qty > ZERO else None
            fmv_carried = True
            fmv_source = (
                sl.fmv_2018_source_instrument_id
                if sl.fmv_2018_carried and sl.fmv_2018_source_instrument_id is not None
                else out_ev.instrument_id
            )
        elif sl is not None:
            fmv_unit = sl.fmv_2018_per_unit
            fmv_carried = sl.fmv_2018_carried
            fmv_source = sl.fmv_2018_source_instrument_id
        else:
            fmv_unit = None
            fmv_carried = False
            fmv_source = None

        rules = tuple(
            dict.fromkeys((*(sl.transfer_rule_ids if sl is not None else ()), *base_rules))
        )
        origin_event_id = (
            ev.id
            if row_cost_known
            else (sl.origin_event_id if sl is not None else ev.id)
        )
        new_lots.append(
            OpenLot(
                lot_id=lot_id,
                account_id=account_id,
                instrument_id=instrument_id,
                owner_pan=owner_pan,
                acq_date=lot_acq_date,
                event_type=sl.event_type if sl is not None else ev.event_type,
                original_units=units,
                remaining_units=units,
                unit_cost=(cost / units if units > ZERO else ZERO),
                remaining_cost=cost,
                remaining_fees=acq_fee,
                is_sgb_primary=(sl.is_sgb_primary if sl is not None else False),
                is_epf_taxable=False,
                cost_known=cost_known,
                acquired_known=acquired_known,
                quality_note=quality_note,
                recorded_on=(sl.recorded_on if sl is not None else ev.trade_date) or ev.trade_date,
                split_date=(sl.split_date if sl is not None else split_date),
                bonus_action_id=(sl.bonus_action_id if sl is not None else None),
                bonus_stripping_adjustment=adjustment,
                bonus_stripping_note=bonus_note,
                fmv_2018_per_unit=fmv_unit,
                fmv_2018_carried=fmv_carried,
                fmv_2018_source_instrument_id=fmv_source,
                origin_event_id=origin_event_id,
                transfer_rule_ids=rules,
                statement_bonus_credit_id=(
                    sl.statement_bonus_credit_id if sl is not None else None
                ),
                fifo_key=(sl.fifo_key if sl is not None else ()),
                queue_date=ev.trade_date,
            )
        )
    _keep_senders_order(new_lots)
    return new_lots


def _keep_senders_order(lots: Sequence[OpenLot]) -> None:
    """The parts of one move leave the receiver in the order in which they left the sender."""
    keys = [lot_fifo_key(lot) for lot in lots]
    if keys != sorted(keys):
        best = min(keys)
        for idx, lot in enumerate(lots):
            lot.fifo_key = (*best[:-1], (*best[-1], idx))


def order_replay_groups(
    pool_groups: Mapping[tuple, list],
    matches: EventPairMatches,
    events_by_id: Mapping[int, LedgerEvent],
    corporate_action_edges: Sequence[tuple[int, int]] = (),
) -> list[tuple]:
    """Order (instrument, owner) groups so a source fund (fund merger)
    replays before its destination, and a share merger or demerger replays the old instrument
    before the resulting company.
    """
    gkey_for_pair: dict[tuple[int, int], tuple] = {}
    for gkey, entries in pool_groups.items():
        for _pkey, keys in entries:
            for aid, iid in keys:
                gkey_for_pair[(aid, iid)] = gkey
    deps: dict[tuple, set[tuple]] = defaultdict(set)
    for out_id, in_id in matches.out_to_in.items():
        if matches.kinds.get(out_id) != "fund_merger":
            continue
        out_ev, in_ev = events_by_id.get(out_id), events_by_id.get(in_id)
        if out_ev is None or in_ev is None:
            continue
        src = gkey_for_pair.get((out_ev.account_id, out_ev.instrument_id))
        dst = gkey_for_pair.get((in_ev.account_id, in_ev.instrument_id))
        if src is not None and dst is not None and src != dst:
            deps[src].add(dst)
    groups_by_instrument: dict[int, list[tuple]] = defaultdict(list)
    for gkey in pool_groups:
        if isinstance(gkey, tuple) and gkey and isinstance(gkey[0], int):
            groups_by_instrument[gkey[0]].append(gkey)
    for source_iid, target_iid in corporate_action_edges:
        for src in groups_by_instrument.get(int(source_iid), ()):
            for dst in groups_by_instrument.get(int(target_iid), ()):
                if src != dst:
                    deps[src].add(dst)
    order = list(pool_groups.keys())
    pos = {g: i for i, g in enumerate(order)}
    indeg = {g: 0 for g in order}
    for src, targets in deps.items():
        if src in indeg:
            for tgt in targets:
                if tgt in indeg:
                    indeg[tgt] += 1
    ready = [g for g in order if indeg[g] == 0]
    result: list[tuple] = []
    while ready:
        ready.sort(key=pos.__getitem__)
        g = ready.pop(0)
        result.append(g)
        for tgt in sorted(deps.get(g, ()), key=lambda x: pos.get(x, 0)):
            if tgt in indeg:
                indeg[tgt] -= 1
                if indeg[tgt] == 0:
                    ready.append(tgt)
    result.extend(g for g in order if g not in result)
    return result


def build_matched_moves(
    matches: EventPairMatches,
    events_by_id: Mapping[int, LedgerEvent],
    carried_slices: Mapping[int, list[CarriedSlice]],
    carry_moves: bool,
) -> tuple[MatchedMove, ...]:
    """ReplayResult.matched_moves: dates/units/kind, covered units and known cost/date flags."""
    out: list[MatchedMove] = []
    for out_id, in_id in matches.out_to_in.items():
        out_ev, in_ev = events_by_id.get(out_id), events_by_id.get(in_id)
        if out_ev is None or in_ev is None:
            continue
        slices = carried_slices.get(in_id, [])
        out_qty = abs(out_ev.quantity)
        covered_units = sum((sl.source_units for sl in slices), ZERO)
        complete = carry_moves and bool(slices) and covered_units == out_qty
        known = complete and all(sl.cost_known for sl in slices)
        date_known = complete and all(sl.acquired_known for sl in slices)
        out.append(
            MatchedMove(
                out_event_id=out_id,
                in_event_id=in_id,
                kind=matches.kinds.get(out_id, "own_transfer"),
                out_date=out_ev.trade_date,
                in_date=in_ev.trade_date,
                out_instrument_id=out_ev.instrument_id,
                in_instrument_id=in_ev.instrument_id,
                out_units=out_qty,
                in_units=abs(in_ev.quantity),
                cost_known=known,
                acquired_known=date_known,
                covered_units=covered_units,
            )
        )
    out.sort(key=lambda m: (m.out_date, m.in_date, m.out_event_id, m.in_event_id))
    return tuple(out)
