"""Pure-Python XIRR solver and chain-linked Time-Weighted Return (TWR) engine."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, DecimalException, localcontext

from chavanni.core.analytics.family_gifts import FamilyGiftMatch, match_family_gifts
from chavanni.core.ledger.engine import (
    ACQUISITION_EVENTS,
    CASH_LEDGER_KINDS,
    HELD_UNITS_MIN,
    acquisition_date,
    event_facts,
    latest_price,
    price_after,
    price_on,
    replay_checkpoints,
    replay_lots,
    statement_balance_adds_nothing,
)
from chavanni.core.ledger.models import (
    HUNDRED,
    ZERO,
    ClosedLotMatch,
    HoldingSummary,
    Ledger,
    LedgerEvent,
    OpenLot,
    ReplayResult,
)
from chavanni.core.ledger.quality import (
    CORPORATE_ACTION_SIDE,
    COST_UNKNOWN,
    DISPOSAL_VALUE_UNKNOWN,
    GIFT_MATCH_AMBIGUOUS,
    PRICE_MISSING,
    PROVIDENT_INVESTED_UNKNOWN,
    RETURN_LEFT_OUT_LABELS,
    SALE_PRICE_UNKNOWN,
    TWR_LEFT_OUT_REASONS,
    UNMATCHED_DISPOSAL,
)
from chavanni.core.ledger.settlement import is_market_sale

INFLOW_TYPES = frozenset(
    {
        "OPENING_LOT",
        "BUY",
        "SWITCH_IN",
        "SWITCH_IN_MERGER",
        "SGB_ISSUE",
        "CONTRIBUTION",
        "TRANSFER_IN",
        "RSU_VEST",
    }
)
# Units that arrive without money moving on the row's day: a statement opening balance, a
# transfer/gift credit or a fund-merger allotment. In TWR they enter at market value (#164).
NO_MONEY_ARRIVAL_TYPES = frozenset({"OPENING_LOT", "TRANSFER_IN", "SWITCH_IN_MERGER"})
OUTFLOW_TYPES = frozenset(
    {
        "SELL",
        "SWITCH_OUT",
        "SWITCH_OUT_MERGER",
        "REDEMPTION",
        "WITHDRAWAL",
        "DIVIDEND",
        "TRANSFER_OUT",
    }
)
_MERGER_TEXT_RE = re.compile(
    r"\b(?:merger|merged|amalgamation|amalgamated|amalgamating|scheme\s+merger)\b",
    re.IGNORECASE,
)


def _replay_for(ledger: Ledger, cutoff: date | None = None) -> ReplayResult:
    """The replay up to `cutoff`, kept with the ledger: the returns of every holding need it."""
    cut = cutoff or ledger.as_of
    key = ("returns_replay", cut)
    rep = ledger.memo.get(key)
    if rep is None:
        rep = ledger.memo[key] = replay_lots(ledger, cut)
    return rep


def _matched_moves_for(ledger: Ledger, cutoff: date | None = None):
    """Replay-derived matched moves (cost carries) for `cutoff`, cached in the ledger memo."""
    cut = cutoff or ledger.as_of
    key = ("matched_moves", cut)
    moves = ledger.memo.get(key)
    if moves is None:
        moves = _replay_for(ledger, cut).matched_moves
    return tuple(moves)


def _known_move_event_ids(ledger: Ledger, cutoff: date | None = None) -> set[int]:
    """Both event ids of matched moves that carried known cost for all their units."""
    out: set[int] = set()
    for mv in _matched_moves_for(ledger, cutoff):
        if mv.cost_known:
            out.add(mv.out_event_id)
            out.add(mv.in_event_id)
    return out


def _suppressed_share_credit_ids(ledger: Ledger, replay: ReplayResult | None) -> set[int]:
    """Statement credits of a new company that its merger/demerger action already explains."""
    if replay is None:
        return set()
    out: set[int] = set()
    remaining = getattr(replay, "statement_share_credit_remaining_units", {}) or {}
    for event_id in getattr(replay, "matched_statement_share_credits", {}) or {}:
        if remaining.get(event_id, ZERO) <= ZERO:
            out.add(int(event_id))
    return out


def _merger_out_event(ev: LedgerEvent) -> bool:
    if ev.event_type == "SWITCH_OUT_MERGER":
        return True
    if ev.event_type != "TRANSFER_OUT":
        return False
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    if detail.get("merger"):
        return True
    text = " ".join(
        str(detail.get(key) or "")
        for key in ("description", "narration", "transfer_reason")
    )
    return bool(text and _MERGER_TEXT_RE.search(text))


def _uncertain_merged_holdings(
    ledger: Ledger,
    cutoff: date,
    moves,
    *,
    pan: str | None = None,
) -> set[int]:
    """Merged holdings whose own cost cannot safely count as money in.

    A known-cost `SWITCH_IN_MERGER` row entered by the user counts as money in only when no
    other merged-out fund without a matched partner exists for that person. If one exists, the
    old fund could be that one, so only the merged holding is left out of XIRR (with a reason);
    no other holding is ever left out and no old fund is guessed by date or amount.
    """
    from chavanni.core.ledger.moves import FUND_MERGER_MATCH_DAYS

    matched_in = {
        mv.in_event_id for mv in moves if mv.kind == "fund_merger" and mv.cost_known
    }
    matched_out = {
        mv.out_event_id for mv in moves if mv.kind == "fund_merger" and mv.cost_known
    }
    incoming = [
        ev
        for ev in ledger.events
        if ev.trade_date <= cutoff
        and ev.event_type == "SWITCH_IN_MERGER"
        and ev.id not in matched_in
        and event_facts(ledger, ev).cost_known
    ]
    if not incoming:
        return set()
    accounts = ledger.accounts
    out: set[int] = set()
    for in_ev in incoming:
        in_acc = accounts.get(in_ev.account_id)
        if in_acc is None or (pan and in_acc.owner_pan != pan):
            continue
        in_inst = ledger.instruments.get(in_ev.instrument_id)
        if in_inst is None or in_inst.kind != "mutual_fund":
            continue
        candidate = False
        for ev in ledger.events:
            if ev.instrument_id == in_ev.instrument_id:
                continue
            if ev.id in matched_in or ev.id in matched_out:
                continue
            if not _merger_out_event(ev):
                continue
            if not 0 <= (in_ev.trade_date - ev.trade_date).days <= FUND_MERGER_MATCH_DAYS:
                continue
            inst = ledger.instruments.get(ev.instrument_id)
            if inst is None or inst.kind != "mutual_fund":
                continue
            acc = accounts.get(ev.account_id)
            if acc is None or acc.status == "superseded" or acc.superseded_by is not None:
                continue
            if pan and acc.owner_pan != pan:
                continue
            if acc.owner_pan and in_acc.owner_pan and acc.owner_pan != in_acc.owner_pan:
                continue
            candidate = True
            break
        if candidate:
            out.add(int(in_ev.instrument_id))
    return out


@dataclass(frozen=True, slots=True)
class XirrResult:
    rate_pct: Decimal | None
    annualised: bool
    multi_root_warning: bool = False


@dataclass(frozen=True, slots=True)
class TwrPoint:
    as_of: date
    portfolio_value: Decimal
    invested: Decimal
    twr_pct: Decimal | None  # None when no return can be linked (see `twr_and_series`)
    benchmark_pct: Decimal | None


@dataclass(frozen=True, slots=True)
class TwrSeries:
    twr_pct: Decimal | None
    annualised: bool
    benchmark_twr_pct: Decimal | None
    points: list[TwrPoint]


def _xnpv(rate: float, cashflows: list[tuple[float, float]]) -> float:
    return sum(amt / ((1.0 + rate) ** t) for t, amt in cashflows)


def xirr(cashflows: list[tuple[date, Decimal]]) -> XirrResult:
    """Compute money-weighted XIRR in pure Python.

    Refuses to annualise when span < 365 days (returns simple return with annualised=False)
    and flags potential multi-root cashflow streams.
    """
    by_date: dict[date, Decimal] = defaultdict(Decimal)
    for d, amt in cashflows:
        by_date[d] += amt
    filtered = [(d, amt) for d, amt in sorted(by_date.items()) if amt != ZERO]
    if len(filtered) < 2:
        return XirrResult(rate_pct=None, annualised=False)

    start_d = filtered[0][0]
    end_d = filtered[-1][0]
    span_days = (end_d - start_d).days
    if span_days <= 0:
        return XirrResult(rate_pct=None, annualised=False)

    has_pos = any(amt > ZERO for _, amt in filtered)
    has_neg = any(amt < ZERO for _, amt in filtered)
    if not (has_pos and has_neg):
        return XirrResult(rate_pct=None, annualised=False)

    # Check sign changes for multi-root warning
    signs = [1 if amt > ZERO else -1 for _, amt in filtered]
    sign_changes = sum(1 for i in range(1, len(signs)) if signs[i] != signs[i - 1])

    if span_days < 365:
        invested = sum((-amt for _, amt in filtered if amt < ZERO), ZERO)
        returned = sum((amt for _, amt in filtered if amt > ZERO), ZERO)
        if invested <= ZERO:
            return XirrResult(rate_pct=None, annualised=False)
        try:
            # Accepted edits can make a tiny cost against a huge value. Compute the simple return
            # in a wide context and report unknown if it still overflows or is non-finite.
            with localcontext() as ctx:
                ctx.prec = 120
                ctx.Emax = 999_999_999
                ctx.Emin = -999_999_999
                simple_pct = ((returned - invested) / invested * HUNDRED).quantize(Decimal("0.1"))
                if not simple_pct.is_finite():
                    raise ValueError("non-finite XIRR")
        except (DecimalException, OverflowError, ValueError):
            return XirrResult(
                rate_pct=None,
                annualised=False,
                multi_root_warning=sign_changes > 1,
            )
        return XirrResult(
            rate_pct=simple_pct,
            annualised=False,
            multi_root_warning=sign_changes > 1,
        )

    pts = [((d - start_d).days / 365.0, float(amt)) for d, amt in filtered]

    # Scan brackets in (-0.999, 100.0) to detect roots reliably
    grid = [-0.999, -0.95, -0.75, -0.5, -0.25, -0.1, 0.0, 0.08, 0.15, 0.3, 0.6, 1.0, 2.0, 5.0, 10.0, 25.0, 100.0]
    roots: list[float] = []
    vals = []
    for g in grid:
        try:
            v = _xnpv(g, pts)
            vals.append((g, v if math.isfinite(v) else float("nan")))
        except Exception:
            vals.append((g, float("nan")))

    for i in range(len(vals) - 1):
        a, fa = vals[i]
        b, fb = vals[i + 1]
        if fa != fa or fb != fb:
            continue
        if fa == 0.0:
            roots.append(a)
            continue
        if fa * fb < 0:
            lo, hi, flo = a, b, fa
            for _ in range(80):
                mid = (lo + hi) / 2.0
                try:
                    fmid = _xnpv(mid, pts)
                except (OverflowError, ZeroDivisionError, ValueError):
                    break
                if not math.isfinite(fmid):
                    break
                if abs(fmid) < 1e-9 or (hi - lo) < 1e-8:
                    roots.append(mid)
                    break
                if flo * fmid < 0:
                    hi = mid
                else:
                    lo, flo = mid, fmid
            else:
                roots.append((lo + hi) / 2.0)

    if vals and vals[-1][1] == 0.0:
        roots.append(vals[-1][0])

    if not roots:
        return XirrResult(rate_pct=None, annualised=True, multi_root_warning=sign_changes > 1)

    # Prefer the root closest to 12%
    best = min(roots, key=lambda r: abs(r - 0.12))
    pct = Decimal(str(round(best * 100.0, 1)))
    return XirrResult(
        rate_pct=pct,
        annualised=True,
        multi_root_warning=(len(roots) > 1 or sign_changes > 1),
    )


@dataclass(frozen=True, slots=True)
class ReturnsLeftOut:
    """The instruments XIRR and TWR leave out, and why (issue #84). The one rule is `returns_left_out()`.

    `reasons` maps each instrument in the PAN and bucket scope to the reason codes for XIRR.
    `twr_reasons` maps the instruments TWR leaves out to their reasons: the disposal reasons plus
    `cost_unknown` when a no-known-cost arrival cannot be valued on its own date (decision 7).
    Left out means everything of the instrument: its current value, its cashflows and its value
    history, so a return never mixes a flow of one with the value of another.
    """

    reasons: Mapping[int, tuple[str, ...]]
    twr_reasons: Mapping[int, tuple[str, ...]] = field(default_factory=dict)

    @property
    def xirr_ids(self) -> frozenset[int]:
        return frozenset(self.reasons)

    @property
    def twr_ids(self) -> frozenset[int]:
        return frozenset(self.twr_reasons)

    def counted_ids(self, held_ids: Collection[int]) -> frozenset[int]:
        """The instruments to count and name: those still held, and any left out for a disposal.

        An instrument no longer held that is left out only for an unknown cost or date was never
        counted, and still is not.
        """
        held = set(held_ids)
        return frozenset(i for i in self.reasons if i in held or i in self.twr_ids)

    def reason_counts(self, ids: Collection[int]) -> tuple[tuple[str, int], ...]:
        """(reason code, instruments with it) for `ids`, in a fixed order; an instrument may have several."""
        out = []
        for code in RETURN_LEFT_OUT_LABELS:
            n = sum(1 for i in ids if code in self.reasons.get(i, ()))
            if n:
                out.append((code, n))
        return tuple(out)


def is_unvalued_transfer_out(ev: LedgerEvent) -> bool:
    """A transfer out with no amount: the units left, but what they were worth is not recorded.

    A fund merger's outgoing leg carries no amount by design and is not a disposal.
    """
    if ev.event_type != "TRANSFER_OUT":
        return False
    return ev.amount == ZERO and not ev.detail.get("merger")


def _event_scope_reason_codes(
    ledger: Ledger,
    ev: LedgerEvent,
    *,
    cutoff: date,
    pan: str | None,
    instrument_ok,
    twr: bool,
) -> set[str]:
    if ev.trade_date > cutoff or not instrument_ok(ev.instrument_id):
        return set()
    acc = ledger.accounts.get(ev.account_id)
    if acc is None or acc.status == "superseded" or acc.superseded_by is not None:
        return set()
    if pan and acc.owner_pan != pan:
        return set()
    if statement_balance_adds_nothing(ev):
        return set()
    codes: set[str] = set()
    if ev.event_type in ACQUISITION_EVENTS:
        facts = event_facts(ledger, ev)
        if twr:
            if ev.event_type in NO_MONEY_ARRIVAL_TYPES and facts.cost_known:
                # The balance of an EPF or PPF account is its value; it has no price.
                if ledger.instruments[ev.instrument_id].kind not in CASH_LEDGER_KINDS and (
                    price_on(
                        ledger, ev.instrument_id, ev.trade_date, pan=pan, account_id=ev.account_id
                    ) is None
                    and price_after(
                        ledger, ev.instrument_id, ev.trade_date, pan=pan, account_id=ev.account_id
                    ) is None
                ):
                    codes.add(PRICE_MISSING)
            elif not facts.cost_known and price_on(
                ledger, ev.instrument_id, ev.trade_date, pan=pan, account_id=ev.account_id
            ) is None:
                codes.add(COST_UNKNOWN)
        else:
            codes.update(facts.reasons)
    elif is_market_sale(ev.event_type, ev.detail):
        codes.add(SALE_PRICE_UNKNOWN)
    elif is_unvalued_transfer_out(ev):
        codes.add(DISPOSAL_VALUE_UNKNOWN)
    if twr:
        codes &= TWR_LEFT_OUT_REASONS | {COST_UNKNOWN}
    return codes


def _scope_return_reasons(
    ledger: Ledger,
    replay: ReplayResult,
    cutoff: date,
    *,
    pan: str | None,
    bucket: str | None,
    only_instrument: int | None,
    twr: bool,
) -> tuple[dict[int, frozenset[str]], frozenset[int]]:
    """Reasons and internal matched event ids for one counting scope.

    A merger pair is internal only when both funds are in the counted scope and neither has a
    reason of its own; otherwise the rows keep main's unknown-cost behaviour.
    """
    moves = _matched_moves_for(ledger, cutoff)
    events_by_id = {ev.id: ev for ev in ledger.events}

    def instrument_ok(iid: int) -> bool:
        if only_instrument is not None:
            return iid == only_instrument
        inst = ledger.instruments.get(iid)
        return inst is not None and inst.matches_bucket(bucket)

    def account_ok(ev: LedgerEvent) -> bool:
        acc = ledger.accounts.get(ev.account_id)
        return (
            acc is not None
            and acc.status != "superseded"
            and acc.superseded_by is None
            and (not pan or acc.owner_pan == pan)
        )

    gift_match = family_gift_match(ledger, cutoff) if pan is None else None
    gift_inside: dict[int, Decimal] = {}
    if gift_match is not None:
        for eid, units in gift_match.inside_units.items():
            ev = events_by_id.get(eid)
            if (
                ev is not None
                and ev.trade_date <= cutoff
                and account_ok(ev)
                and instrument_ok(ev.instrument_id)
            ):
                gift_inside[eid] = units
    gift_full_ids = {
        eid
        for eid, units in gift_inside.items()
        if units >= abs(events_by_id[eid].quantity)
    }

    own_event_ids: set[int] = set()
    merger_pairs: list[tuple[object, LedgerEvent, LedgerEvent]] = []
    pair_event_ids: set[int] = set()
    for mv in moves:
        if not mv.cost_known:
            continue
        out_ev = events_by_id.get(mv.out_event_id)
        in_ev = events_by_id.get(mv.in_event_id)
        if out_ev is None or in_ev is None:
            continue
        if mv.kind == "own_transfer":
            own_event_ids.update((mv.out_event_id, mv.in_event_id))
        elif mv.kind == "fund_merger":
            merger_pairs.append((mv, out_ev, in_ev))
            pair_event_ids.update((mv.out_event_id, mv.in_event_id))

    suppressed_share_credits = _suppressed_share_credit_ids(ledger, replay)
    uncertain_merged = _uncertain_merged_holdings(ledger, cutoff, moves, pan=pan)
    base: dict[int, set[str]] = defaultdict(set)
    if gift_match is not None:
        for iid in gift_match.ambiguous_instruments:
            if instrument_ok(iid):
                base[iid].add(GIFT_MATCH_AMBIGUOUS)
    for ev in ledger.events:
        if (
            ev.id in own_event_ids
            or ev.id in pair_event_ids
            or ev.id in suppressed_share_credits
            or ev.id in gift_full_ids
        ):
            continue
        codes = _event_scope_reason_codes(
            ledger, ev, cutoff=cutoff, pan=pan, instrument_ok=instrument_ok, twr=twr
        )
        if codes:
            base[ev.instrument_id].update(codes)
    if not twr:
        for merged_id in uncertain_merged:
            if instrument_ok(merged_id):
                base[merged_id].add(CORPORATE_ACTION_SIDE)
    for m in replay.closed_matches:
        if m.sale_price_known or m.sell_event_type not in ("MERGER",):
            continue
        acc = ledger.accounts.get(m.account_id)
        if (
            acc is None
            or acc.status == "superseded"
            or acc.superseded_by is not None
            or (pan and acc.owner_pan != pan)
            or not instrument_ok(m.instrument_id)
        ):
            continue
        base[m.instrument_id].add(SALE_PRICE_UNKNOWN)
    for ud in replay.unmatched_disposals:
        acc = ledger.accounts.get(ud.account_id)
        if (
            acc is None
            or acc.status == "superseded"
            or acc.superseded_by is not None
            or (pan and acc.owner_pan != pan)
            or not instrument_ok(ud.instrument_id)
        ):
            continue
        base[ud.instrument_id].add(UNMATCHED_DISPOSAL)
    # Every held custom holding needs its own price: per account without an ISIN, per person
    # with one. Other instruments keep one price per instrument.
    held_price_scopes: dict[tuple[int, str, object], tuple[int, str | None, int | None]] = {}
    for lot in replay.open_lots:
        if lot.remaining_units <= HELD_UNITS_MIN:
            continue
        if pan and lot.owner_pan != pan:
            continue
        inst = ledger.instruments.get(lot.instrument_id)
        if inst is None or inst.kind in CASH_LEDGER_KINDS:
            continue
        if not instrument_ok(lot.instrument_id):
            continue
        acc = ledger.accounts.get(lot.account_id)
        if inst.kind == "custom":
            if inst.isin:
                owner = lot.owner_pan or (acc.owner_pan if acc is not None else None)
                skey = (lot.instrument_id, "pan", owner or f"account:{lot.account_id}")
                pan_arg, aid_arg = owner, lot.account_id
            else:
                skey = (lot.instrument_id, "account", lot.account_id)
                pan_arg, aid_arg = None, lot.account_id
        else:
            skey = (lot.instrument_id, "all", None)
            pan_arg, aid_arg = pan, None
        held_price_scopes.setdefault(
            skey, (lot.instrument_id, pan_arg, aid_arg)
        )
    for inst_id, pan_arg, aid_arg in held_price_scopes.values():
        if latest_price(
            ledger,
            inst_id,
            cutoff,
            max_step_back_days=None,
            pan=pan_arg,
            account_id=aid_arg,
        ) is None:
            base[inst_id].add(PRICE_MISSING)
    # A provident fund (or custom asset) whose stated balance left money unplaced has no known return.
    for (acc_id, inst_id), state in replay.cash_balances.items():
        if not getattr(state, "returns_unknown", False):
            continue
        acc = ledger.accounts.get(acc_id)
        inst = ledger.instruments.get(inst_id)
        if acc is None or inst is None or inst.kind not in CASH_LEDGER_KINDS:
            continue
        if acc.status == "superseded" or acc.superseded_by is not None:
            continue
        if pan and acc.owner_pan != pan:
            continue
        if not instrument_ok(inst_id):
            continue
        base[inst_id].add(
            PROVIDENT_INVESTED_UNKNOWN if inst.kind in ("epf", "ppf") else COST_UNKNOWN
        )

    # Share mergers and demergers: neutral only when both instruments and accounts are counted.
    share_links: set[tuple[int, int]] = set()
    for eff in getattr(replay, "share_action_effects", ()) or ():
        acc = ledger.accounts.get(eff.account_id)
        if acc is None or acc.status == "superseded" or acc.superseded_by is not None:
            continue
        if pan and acc.owner_pan != pan:
            continue
        src_ok = instrument_ok(eff.source_instrument_id)
        new_ok = instrument_ok(eff.new_instrument_id)
        if only_instrument is not None:
            relevant = only_instrument in (eff.source_instrument_id, eff.new_instrument_id)
        else:
            relevant = src_ok or new_ok
        if not relevant:
            continue
        if not (src_ok and new_ok):
            if src_ok:
                base[eff.source_instrument_id].add(CORPORATE_ACTION_SIDE)
            if new_ok:
                base[eff.new_instrument_id].add(CORPORATE_ACTION_SIDE)
        else:
            share_links.add((eff.source_instrument_id, eff.new_instrument_id))
    # A reason on either side of a share merger/demerger leaves both sides out: counting only one
    # side would mix the old purchase with the new value or drop the cost of the new value. A
    # company that received no shares and has no rows of its own is not a holding to list.
    event_instruments = {ev.instrument_id for ev in ledger.events if ev.trade_date <= cutoff}
    held_instrument_ids = {key[0] for key in held_price_scopes}

    def _side_exists(iid: int) -> bool:
        return iid in held_instrument_ids or iid in event_instruments

    while True:
        changed_share = False
        for src_iid, new_iid in share_links:
            combined = set(base.get(src_iid, ())) | set(base.get(new_iid, ()))
            if not combined:
                continue
            if _side_exists(src_iid) and not combined <= base.get(src_iid, set()):
                base[src_iid].update(combined)
                changed_share = True
            if _side_exists(new_iid) and not combined <= base.get(new_iid, set()):
                base[new_iid].update(combined)
                changed_share = True
        if not changed_share:
            break

    pair_contrib: dict[int, dict[int, set[str]]] = {}
    pair_counted: dict[int, bool] = {}
    for mv, out_ev, in_ev in merger_pairs:
        contrib: dict[int, set[str]] = defaultdict(set)
        for ev in (out_ev, in_ev):
            codes = _event_scope_reason_codes(
                ledger, ev, cutoff=cutoff, pan=pan, instrument_ok=instrument_ok, twr=twr
            )
            if codes:
                contrib[ev.instrument_id].update(codes)
        pair_contrib[mv.out_event_id] = dict(contrib)
        pair_counted[mv.out_event_id] = (
            instrument_ok(mv.out_instrument_id)
            and instrument_ok(mv.in_instrument_id)
            and account_ok(out_ev)
            and account_ok(in_ev)
        )

    # An outgoing merger row that isn't internal would turn the old fund into a cash withdrawal (or
    # lose it) when its purchase is counted, so XIRR leaves the old fund out with a reason.
    always_internal = (
        set(own_event_ids) | set(suppressed_share_credits) | gift_full_ids
    )
    merger_outs: dict[int, int] = {}
    if not twr:
        from chavanni.core.ledger.moves import _is_merger_out

        counted_rows = [
            ev
            for ev in ledger.events
            if ev.trade_date <= cutoff and account_ok(ev) and instrument_ok(ev.instrument_id)
        ]
        bought = {
            ev.instrument_id
            for ev in counted_rows
            if ev.event_type in INFLOW_TYPES and not statement_balance_adds_nothing(ev)
        }
        merger_outs = {
            ev.id: ev.instrument_id
            for ev in counted_rows
            if ev.instrument_id in bought
            and ev.id not in always_internal
            and _is_merger_out(ev, ledger)
        }

    def left_out_with(internal: set[int]) -> dict[int, set[str]]:
        total: dict[int, set[str]] = {i: set(codes) for i, codes in base.items()}
        for out_id, contrib in pair_contrib.items():
            if out_id not in internal:
                for iid, codes in contrib.items():
                    total.setdefault(iid, set()).update(codes)
        for out_id, iid in merger_outs.items():
            if out_id not in internal:
                total.setdefault(iid, set()).add(CORPORATE_ACTION_SIDE)
        return total

    # Leaving one fund out takes the mergers into and out of it with it, along a whole chain.
    internal: set[int] = {out_id for out_id, counted in pair_counted.items() if counted}
    while True:
        total = left_out_with(internal)
        drop = {
            mv.out_event_id
            for mv, _oev, _iev in merger_pairs
            if mv.out_event_id in internal
            and (total.get(mv.out_instrument_id) or total.get(mv.in_instrument_id))
        }
        if not drop:
            break
        internal -= drop
    internal_ids = set(always_internal)
    for mv, _oev, _iev in merger_pairs:
        if mv.out_event_id in internal:
            internal_ids.update((mv.out_event_id, mv.in_event_id))
    reasons = {
        iid: frozenset(codes)
        for iid, codes in total.items()
        if codes and instrument_ok(iid)
    }
    return reasons, frozenset(internal_ids)


def returns_left_out(
    ledger: Ledger,
    replay: ReplayResult | None = None,
    *,
    pan: str | None = None,
    bucket: str | None = None,
    instrument_id: int | None = None,
) -> ReturnsLeftOut:
    """Which instruments XIRR and TWR leave out for a PAN/bucket (or one instrument) scope."""
    rep = replay or _replay_for(ledger)
    xirr_reasons, _xirr_internal = _scope_return_reasons(
        ledger,
        rep,
        ledger.as_of,
        pan=pan,
        bucket=bucket,
        only_instrument=instrument_id,
        twr=False,
    )
    twr_reasons, _twr_internal = _scope_return_reasons(
        ledger,
        rep,
        ledger.as_of,
        pan=pan,
        bucket=bucket,
        only_instrument=instrument_id,
        twr=True,
    )
    order = list(RETURN_LEFT_OUT_LABELS)
    scoped = {
        i: tuple(sorted(codes, key=order.index))
        for i, codes in sorted(xirr_reasons.items())
    }
    twr_scoped = {
        i: tuple(sorted(codes, key=order.index))
        for i, codes in sorted(twr_reasons.items())
        if codes
    }
    return ReturnsLeftOut(reasons=scoped, twr_reasons=twr_scoped)


def _events_for_instrument(ledger: Ledger, instrument_id: int) -> list[LedgerEvent]:
    idx = ledger.memo.get("events_by_inst")
    if idx is None:
        built: dict[int, list[LedgerEvent]] = defaultdict(list)
        for ev in ledger.events:
            built[ev.instrument_id].append(ev)
        idx = dict(built)
        ledger.memo["events_by_inst"] = idx
    return idx.get(instrument_id, [])


def internal_return_event_ids(
    ledger: Ledger,
    cutoff: date | None = None,
    *,
    pan: str | None = None,
    bucket: str | None = None,
) -> frozenset[int]:
    """Event ids XIRR treats as internal (matched own transfers and fund mergers)."""
    cut = cutoff or ledger.as_of
    rep = _replay_for(ledger, cut)
    _reasons, internal = _scope_return_reasons(
        ledger, rep, cut, pan=pan, bucket=bucket, only_instrument=None, twr=False
    )
    return internal


def _units_with_counted_money(
    ledger: Ledger, cutoff: date
) -> tuple[dict[int, Decimal], dict[int, set[int]]]:
    """For each row that takes units out: units whose money counts as put in, and their rows."""
    units: dict[int, Decimal] = defaultdict(lambda: ZERO)
    sources: dict[int, set[int]] = defaultdict(set)
    for match in _replay_for(ledger, cutoff).closed_matches:
        if match.cost_known and match.acquired_known:
            units[match.sell_event_id] += match.units
            sources[match.sell_event_id].add(
                match.lot_id if match.origin_event_id is None else match.origin_event_id
            )
    return units, sources


def family_gift_match(ledger: Ledger, cutoff: date) -> FamilyGiftMatch:
    """The one family gift rule of XIRR, TWR, Monthly Cashflows and the benchmark.

    See `family_gifts.py` for the rule itself.
    """
    key = ("family_gift_match", cutoff)
    cached = ledger.memo.get(key)
    if isinstance(cached, FamilyGiftMatch):
        return cached
    # Purchases of one person that arrived on one day are sold in an order that depends on how the
    # rows were entered, so each of them counts for a row that took any of that day's units.
    rep = _replay_for(ledger, cutoff)
    day_of = {ev.id: ev.trade_date for ev in ledger.events}

    def arrival(lot: ClosedLotMatch | OpenLot) -> tuple[object, ...]:
        source = lot.lot_id if lot.origin_event_id is None else lot.origin_event_id
        acc = ledger.accounts.get(lot.account_id)
        person = acc.owner_pan if acc is not None else None
        return (lot.instrument_id, person or lot.account_id, day_of.get(source, lot.acq_date))

    arrived: dict[tuple[object, ...], set[date]] = defaultdict(set)
    for lot in (*rep.closed_matches, *rep.open_lots):
        if lot.acquired_known:
            arrived[arrival(lot)].add(lot.acq_date)
    bought_on: dict[int, set[date]] = defaultdict(set)
    for closed in rep.closed_matches:
        bought_on[closed.sell_event_id] |= arrived.get(arrival(closed), set())
    match = match_family_gifts(
        ledger,
        cutoff,
        own_moves=frozenset(
            eid
            for mv in _matched_moves_for(ledger, cutoff)
            for eid in (mv.out_event_id, mv.in_event_id)
        ),
        bought_on={eid: frozenset(days) for eid, days in bought_on.items()},
    )
    ledger.memo[key] = match
    return match


def _gift_outside_amount(amount: Decimal, inside_units: Decimal, quantity: Decimal) -> Decimal:
    """The part of `amount` for units outside the family, exact to the paisa.

    The inside part is rounded half-up to paisa; the outside part is the remainder, so
    inside + outside always equals the original amount.
    """
    if amount <= ZERO or inside_units <= ZERO or quantity <= ZERO:
        return amount if amount > ZERO else ZERO
    if inside_units >= quantity:
        return ZERO
    inside = (amount * inside_units / quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if inside > amount:
        inside = amount
    return amount - inside


def gift_cashflow_outside(amount: Decimal, ev: LedgerEvent, inside_units: Decimal) -> Decimal:
    """Cashflow magnitude left after leaving out the part of a row whose units stay in family."""
    return _gift_outside_amount(amount, inside_units, abs(ev.quantity))


def own_moves_with_uncounted_money(ledger: Ledger, cutoff: date) -> frozenset[int]:
    """Rows of own transfers and fund mergers whose first purchase doesn't count as money put in.

    Units bought without a date are not money put in. When the person enters the cost and date on
    the row that arrived, that row is the only one that shows the money.
    """
    moves = _matched_moves_for(ledger, cutoff)
    if not moves:
        return frozenset()
    units, _sources = _units_with_counted_money(ledger, cutoff)
    quantities = {ev.id: abs(ev.quantity) for ev in ledger.events}
    return frozenset(
        eid
        for mv in moves
        if units[mv.out_event_id] < quantities.get(mv.out_event_id, ZERO)
        for eid in (mv.out_event_id, mv.in_event_id)
    )


def portfolio_cashflows(
    ledger: Ledger,
    *,
    pan: str | None = None,
    bucket: str | None = None,
    instrument_id: int | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    current_value: Decimal | None = None,
    exclude_instruments: frozenset[int] | set[int] = frozenset(),
) -> list[tuple[date, Decimal]]:
    """Extract investor cashflows (negative = invested, positive = withdrawn/terminal).

    `exclude_instruments` leaves out every flow of those instruments (for example ones with an
    unknown cost); `current_value` must then exclude their value too.
    """
    cutoff = end_date or ledger.as_of
    cfs: list[tuple[date, Decimal]] = []

    source = ledger.events if instrument_id is None else _events_for_instrument(ledger, instrument_id)
    rep_for_credits = _replay_for(ledger, cutoff)
    suppressed_credits = _suppressed_share_credit_ids(ledger, rep_for_credits)
    gift_match = family_gift_match(ledger, cutoff) if pan is None else None
    gift_inside = gift_match.inside_units if gift_match is not None else {}
    gift_unclear = gift_match.unclear_event_ids if gift_match is not None else frozenset()
    if instrument_id is not None:
        internal_known = {
            eid
            for mv in _matched_moves_for(ledger, cutoff)
            if mv.cost_known and mv.kind == "own_transfer"
            for eid in (mv.out_event_id, mv.in_event_id)
        }
        internal_known.update(suppressed_credits)
    else:
        rep = rep_for_credits
        _reasons, internal_set = _scope_return_reasons(
            ledger,
            rep,
            cutoff,
            pan=pan,
            bucket=bucket,
            only_instrument=None,
            twr=False,
        )
        internal_known = set(internal_set)
    for ev in source:
        if ev.trade_date > cutoff or ev.id in internal_known:
            continue
        if start_date and ev.trade_date < start_date:
            continue
        acc = ledger.accounts.get(ev.account_id)
        if acc is None or acc.status == "superseded":
            continue
        if pan and acc.owner_pan != pan:
            continue
        inst = ledger.instruments[ev.instrument_id]
        if instrument_id is not None and inst.id != instrument_id:
            continue
        if inst.id in exclude_instruments:
            continue
        if not inst.matches_bucket(bucket):
            continue
        if statement_balance_adds_nothing(ev):
            continue

        if ev.id in gift_unclear:
            continue
        inside = gift_inside.get(ev.id, ZERO)
        if inside > ZERO and inside >= abs(ev.quantity):
            continue
        # Dividend reinvestments and mergers are internal, not external cashflows
        if ev.event_type in INFLOW_TYPES:
            # Money went in on the purchase date, which a user may have entered for an opening balance.
            gross = ev.amount + ev.fees
            outside = (
                gift_cashflow_outside(gross, ev, inside) if inside > ZERO else gross
            )
            if outside > ZERO:
                cfs.append((acquisition_date(ev), -outside))
        elif ev.event_type in OUTFLOW_TYPES:
            gross = max(ZERO, ev.amount - ev.fees)
            outside = (
                gift_cashflow_outside(gross, ev, inside) if inside > ZERO else gross
            )
            if outside > ZERO:
                cfs.append((ev.trade_date, outside))
        elif ev.event_type == "INTEREST":
            if inst.kind not in CASH_LEDGER_KINDS and ev.amount > ZERO:
                cfs.append((ev.trade_date, max(ZERO, ev.amount - ev.fees)))

    if current_value is not None and current_value > ZERO:
        cfs.append((cutoff, current_value))
    return cfs


def xirr_for_instrument(
    ledger: Ledger,
    instrument_id: int,
    *,
    pan: str | None = None,
    current_value: Decimal | None = None,
) -> XirrResult:
    left = returns_left_out(ledger, pan=pan, instrument_id=instrument_id).reasons.get(
        instrument_id, ()
    )
    # `price_missing` does not hide a caller-supplied current value; every other left-out reason
    # means the instrument must not show a return. An empty result then keeps its reason.
    if any(code != PRICE_MISSING for code in left):
        return XirrResult(rate_pct=None, annualised=True)
    cfs = portfolio_cashflows(
        ledger,
        pan=pan,
        instrument_id=instrument_id,
        current_value=current_value,
    )
    return xirr(cfs)


def _inflow_value(ledger: Ledger, ev: LedgerEvent, *, pan: str | None = None) -> Decimal:
    """Value an inflow brought into the portfolio, for TWR.

    For units whose cost is unknown (a zero-cost transfer, an opening balance) the stored amount is
    not what they were worth, so use their market value on the day when a price exists (decision 7;
    an arrival that cannot be valued is left out of TWR in returns_left_out). A statement arrival
    whose entered purchase date is earlier than the row's own date (an opening balance or transfer
    credit) is also valued at market on the day it arrives, not at the old cost, which would
    create a made-up gain when the cost is entered (#164).
    """
    no_money_arrival = (
        ev.event_type in NO_MONEY_ARRIVAL_TYPES
        and ledger.instruments[ev.instrument_id].kind not in CASH_LEDGER_KINDS
    )
    if no_money_arrival or not event_facts(ledger, ev).cost_known:
        pt = price_on(
            ledger, ev.instrument_id, ev.trade_date, pan=pan, account_id=ev.account_id
        )
        if pt is None:
            pt = price_after(
                ledger, ev.instrument_id, ev.trade_date, pan=pan, account_id=ev.account_id
            )
        if pt is not None:
            return abs(ev.quantity) * pt.price
        if no_money_arrival:
            return ZERO
    return ev.amount + ev.fees


def _matched_move_market_value(ledger: Ledger, ev: LedgerEvent, *, pan: str | None = None) -> Decimal:
    """Market value of one leg of a matched move on its own date, for TWR."""
    pt = price_on(
        ledger, ev.instrument_id, ev.trade_date, pan=pan, account_id=ev.account_id
    )
    units = abs(ev.quantity)
    if pt is not None:
        return units * pt.price
    if ev.event_type in INFLOW_TYPES:
        return ev.amount + ev.fees
    return max(ZERO, ev.amount - ev.fees)


def _portfolio_value_on(
    ledger: Ledger,
    target_date: date,
    *,
    pan: str | None = None,
    bucket: str | None = None,
) -> tuple[Decimal, Decimal]:
    """Return (market_value, net_invested) on `target_date`."""
    return _portfolio_values_on_dates(ledger, [target_date], pan=pan, bucket=bucket)[0]


def _portfolio_values_on_dates(
    ledger: Ledger,
    dates: list[date],
    *,
    pan: str | None = None,
    bucket: str | None = None,
    exclude_instruments: Collection[int] = (),
) -> list[tuple[Decimal, Decimal]]:
    """Return (market_value, net_invested) for each sorted unique date using ONE replay pass.

    `exclude_instruments` leaves out the whole history of those instruments, as `portfolio_cashflows`
    does for their flows. Valuation uses one shared `price_on()` for stored and trade prices.
    """
    if not dates:
        return []
    cps = replay_checkpoints(ledger, dates)

    scoped: list[tuple[int, int, list]] = []
    for (acc_id, inst_id), series in cps.items():
        acc = ledger.accounts.get(acc_id)
        if acc is None or (pan and acc.owner_pan != pan):
            continue
        inst = ledger.instruments[inst_id]
        if inst_id in exclude_instruments or not inst.matches_bucket(bucket):
            continue
        scoped.append((acc_id, inst_id, series))

    out: list[tuple[Decimal, Decimal]] = []
    for i, d in enumerate(dates):
        total_val = ZERO
        total_cost = ZERO
        px_cache: dict[tuple[int, int], Decimal | None] = {}
        for acc_id, inst_id, series in scoped:
            units, cost, cash_val, known_cost, pending_units = series[i]
            if cash_val is not None:
                total_val += cash_val
                total_cost += cost
                continue
            valued_units = units + pending_units
            if valued_units <= ZERO:
                continue
            # "Invested" counts only lots whose cost is known; an unknown cost is not money in.
            total_cost += known_cost
            cache_key = (inst_id, acc_id)
            if cache_key not in px_cache:
                pt = price_on(
                    ledger, inst_id, d, pan=pan, account_id=acc_id
                )
                if pt is None:
                    pt = price_after(
                        ledger, inst_id, d, pan=pan, account_id=acc_id
                    )
                px_cache[cache_key] = pt.price if pt is not None else None
            px = px_cache[cache_key]
            total_val += valued_units * px if px is not None else cost
        out.append((total_val, total_cost))
    return out

def _downsample(points: list[TwrPoint], max_points: int) -> list[TwrPoint]:
    if max_points < 2 or len(points) <= max_points:
        return points
    step = (len(points) - 1) / (max_points - 1)
    idxs = sorted({round(i * step) for i in range(max_points)} | {0, len(points) - 1})
    return [points[i] for i in idxs]


def _benchmark_instrument_id(ledger: Ledger) -> int | None:
    for inst in ledger.instruments.values():
        if inst.kind == "benchmark" and (inst.ticker == "NIFTY50" or "NIFTY" in inst.name.upper()):
            return inst.id
    return None


def _sample_dates(start: date, end: date, flow_dates: set[date]) -> list[date]:
    """Generate monthly sample dates plus cashflow dates and endpoints."""
    dates: set[date] = {start, end}
    cur = date(start.year, start.month, 1)
    while cur <= end:
        # Month-end or 15th
        nxt = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
        month_end = nxt - timedelta(days=1)
        if start <= month_end <= end:
            dates.add(month_end)
        cur = nxt
    for fd in flow_dates:
        if start <= fd <= end:
            dates.add(fd)
    return sorted(dates)


def _annualised_twr_pct(factor: Decimal, span_days: int) -> Decimal | None:
    """Annualise a TWR growth factor; None when the result is not a finite number."""
    try:
        if span_days <= 0:
            return None
        total_factor = float(factor)
        if not math.isfinite(total_factor) or total_factor <= 0:
            return None
        ann_rate = (total_factor ** (365.0 / span_days)) - 1.0
        if not math.isfinite(ann_rate):
            return None
        pct = Decimal(str(round(ann_rate * 100.0, 1)))
    except (DecimalException, OverflowError, ValueError):
        return None
    return pct if pct.is_finite() else None


def twr_and_series(
    ledger: Ledger,
    start: date,
    end: date,
    *,
    pan: str | None = None,
    bucket: str | None = None,
    max_points: int | None = None,
    replay: ReplayResult | None = None,
) -> TwrSeries:
    """Compute chain-linked TWR across cashflow boundaries and compare against Nifty 50.

    `max_points` only thins the returned chart series; the headline TWR always uses every
    cashflow boundary.

    Instruments in `returns_left_out(...).twr_ids` (issue #84) are left out of the return: their
    flows, their value on every date and their first event date. The chart's value and invested
    columns still show the whole portfolio, since they are amounts and not a return.
    """
    twr_left_out = returns_left_out(ledger, replay, pan=pan, bucket=bucket).twr_ids
    twr_rep = replay or _replay_for(ledger, end)
    _twr_reasons, twr_internal = _scope_return_reasons(
        ledger,
        twr_rep,
        end,
        pan=pan,
        bucket=bucket,
        only_instrument=None,
        twr=True,
    )
    known_move_by_event = {}
    for mv in _matched_moves_for(ledger, end):
        if (
            mv.cost_known
            and mv.out_event_id in twr_internal
            and mv.in_event_id in twr_internal
        ):
            known_move_by_event[mv.out_event_id] = mv
            known_move_by_event[mv.in_event_id] = mv
    suppressed_share_credits = _suppressed_share_credit_ids(ledger, twr_rep)
    gift_match = family_gift_match(ledger, end) if pan is None else None
    gift_inside = gift_match.inside_units if gift_match is not None else {}
    gift_unclear = gift_match.unclear_event_ids if gift_match is not None else frozenset()
    # Group external cashflows by date. Inside gift units move between dates at market value;
    # aggregating them by date lets a same-day pair cancel exactly and links different days.
    flows_by_date: dict[date, Decimal] = defaultdict(Decimal)
    inside_net_units: dict[tuple[date, int], Decimal] = defaultdict(Decimal)
    inside_fallback: dict[tuple[date, int], Decimal] = defaultdict(Decimal)
    first_event_date: date | None = None
    first_any_date: date | None = None  # including instruments left out, for the amounts on the chart
    for ev in ledger.events:
        if ev.trade_date > end or ev.id in suppressed_share_credits:
            continue
        acc = ledger.accounts.get(ev.account_id)
        if acc is None or acc.status == "superseded":
            continue
        if pan and acc.owner_pan != pan:
            continue
        inst = ledger.instruments[ev.instrument_id]
        if not inst.matches_bucket(bucket):
            continue
        if statement_balance_adds_nothing(ev):
            continue
        if first_any_date is None or ev.trade_date < first_any_date:
            first_any_date = ev.trade_date
        if ev.instrument_id in twr_left_out:
            continue
        if first_event_date is None or ev.trade_date < first_event_date:
            first_event_date = ev.trade_date
        if ev.id in gift_unclear:
            continue
        move = known_move_by_event.get(ev.id)
        if move is not None:
            # A matched move with known cost is not outside money. Same-day legs add no flow;
            # different-day legs value both legs at market price so TWR stays linked.
            if move.out_date != move.in_date:
                value = _matched_move_market_value(ledger, ev, pan=pan)
                if ev.id == move.out_event_id:
                    flows_by_date[ev.trade_date] -= value
                else:
                    flows_by_date[ev.trade_date] += value
            continue
        if _merger_out_event(ev) and inst.effective_kind == "mutual_fund":
            # An outgoing merger row is internal only when its credit is internal too (handled
            # above); otherwise it is money out at market value that day, not at a zero amount.
            pt = price_on(
                ledger, ev.instrument_id, ev.trade_date, pan=pan, account_id=ev.account_id
            )
            value = abs(ev.quantity) * pt.price if pt is not None else max(ZERO, ev.amount - ev.fees)
            flows_by_date[ev.trade_date] -= value
            continue
        inside = gift_inside.get(ev.id, ZERO)
        if ev.event_type in INFLOW_TYPES:
            base_value = _inflow_value(ledger, ev, pan=pan)
            outside = (
                gift_cashflow_outside(base_value, ev, inside) if inside > ZERO else base_value
            )
            if inside > ZERO:
                inside_part = base_value - outside
                key_day = (ev.trade_date, ev.instrument_id)
                inside_net_units[key_day] += inside
                inside_fallback[key_day] += inside_part
            flows_by_date[ev.trade_date] += outside
        elif ev.event_type in OUTFLOW_TYPES:
            base_value = max(ZERO, ev.amount - ev.fees)
            outside = (
                gift_cashflow_outside(base_value, ev, inside) if inside > ZERO else base_value
            )
            if inside > ZERO:
                inside_part = base_value - outside
                key_day = (ev.trade_date, ev.instrument_id)
                inside_net_units[key_day] -= inside
                inside_fallback[key_day] -= inside_part
            flows_by_date[ev.trade_date] -= outside
        elif ev.event_type == "INTEREST":
            if inst.kind not in CASH_LEDGER_KINDS and ev.amount > ZERO:
                flows_by_date[ev.trade_date] -= max(ZERO, ev.amount - ev.fees)
    for (flow_day, flow_inst_id), net_units in inside_net_units.items():
        if net_units == ZERO:
            continue
        pt = price_on(ledger, flow_inst_id, flow_day, pan=pan)
        if pt is not None:
            flows_by_date[flow_day] += net_units * pt.price
        else:
            flows_by_date[flow_day] += inside_fallback[(flow_day, flow_inst_id)]

    if first_event_date is None:
        if first_any_date is None:
            return TwrSeries(twr_pct=None, annualised=False, benchmark_twr_pct=None, points=[])
        # Everything in scope is left out: no return, but the value and invested amounts still chart.
        first_event_date = first_any_date

    eff_start = max(start, first_event_date)
    # No day has passed with money in the counted instruments: there is no return to show, and a
    # Nifty figure beside nothing would read as a made-up gap.
    if eff_start >= end:
        val, inv = _portfolio_value_on(ledger, end, pan=pan, bucket=bucket)
        try:
            with localcontext() as ctx:
                ctx.prec = 120
                ctx.Emax = 999_999_999
                ctx.Emin = -999_999_999
                point = TwrPoint(
                    as_of=end,
                    portfolio_value=val.quantize(Decimal("0.01")),
                    invested=inv.quantize(Decimal("0.01")),
                    twr_pct=None,
                    benchmark_pct=None,
                )
        except (DecimalException, OverflowError, ValueError):
            return TwrSeries(twr_pct=None, annualised=False, benchmark_twr_pct=None, points=[])
        return TwrSeries(
            twr_pct=None,
            annualised=False,
            benchmark_twr_pct=None,
            points=[point],
        )

    dates = _sample_dates(eff_start, end, set(flows_by_date.keys()))
    bench_id = _benchmark_instrument_id(ledger)
    bench_start = (
        latest_price(ledger, bench_id, eff_start, max_step_back_days=15) if bench_id else None
    )
    if bench_id and bench_start is None:
        for bp in ledger.prices_by_inst.get(bench_id, []):
            if bp.as_of >= eff_start:
                bench_start = bp
                break

    try:
        # Use a wide local context so chain-linking many large (but accepted) flows cannot raise
        # decimal.InvalidOperation in quantize or overflow float conversion while reading the
        # dashboard. If it still overflows, report TWR as unknown instead of a made-up figure.
        with localcontext() as ctx:
            ctx.prec = 120
            ctx.Emax = 999_999_999
            ctx.Emin = -999_999_999
            cumulative_factor = Decimal("1")
            prev_val = ZERO
            linked = False  # whether any step had money in the counted instruments at its start
            points: list[TwrPoint] = []
            values = _portfolio_values_on_dates(ledger, dates, pan=pan, bucket=bucket)
            chain_values = (
                _portfolio_values_on_dates(
                    ledger, dates, pan=pan, bucket=bucket, exclude_instruments=twr_left_out
                )
                if twr_left_out
                else values
            )

            for i, d in enumerate(dates):
                val, inv = values[i]
                chain_val = chain_values[i][0]
                if i > 0:
                    net_flow = flows_by_date.get(d, ZERO)
                    if prev_val > ZERO:
                        linked = True
                        sub_return = (chain_val - net_flow) / prev_val
                        if sub_return > ZERO:
                            cumulative_factor *= sub_return
                prev_val = chain_val

                bench_pct: Decimal | None = None
                if bench_id and bench_start and bench_start.price > ZERO and d >= bench_start.as_of:
                    b_pt = latest_price(ledger, bench_id, d, max_step_back_days=15)
                    if b_pt is not None:
                        bench_pct = ((b_pt.price / bench_start.price - Decimal("1")) * HUNDRED).quantize(
                            Decimal("0.1")
                        )

                twr_so_far = ((cumulative_factor - Decimal("1")) * HUNDRED).quantize(Decimal("0.1"))
                points.append(
                    TwrPoint(
                        as_of=d,
                        portfolio_value=val.quantize(Decimal("0.01")),
                        invested=inv.quantize(Decimal("0.01")),
                        twr_pct=twr_so_far,
                        benchmark_pct=bench_pct,
                    )
                )

            if not linked:
                # Nothing counted was held in this period (for example it was all sold before it, or
                # what is left is left out): not 0 %, and no Nifty figure to compare with.
                return TwrSeries(
                    twr_pct=None,
                    annualised=False,
                    benchmark_twr_pct=None,
                    points=[
                        TwrPoint(
                            as_of=pt.as_of,
                            portfolio_value=pt.portfolio_value,
                            invested=pt.invested,
                            twr_pct=None,
                            benchmark_pct=None,
                        )
                        for pt in (_downsample(points, max_points) if max_points else points)
                    ],
                )

            span_days = (end - eff_start).days
            annualised = span_days >= 365
            if annualised:
                headline_twr = _annualised_twr_pct(cumulative_factor, span_days)
                if headline_twr is None:
                    # Unknown, never a made-up figure such as Infinity.
                    raise OverflowError("Annualised TWR is not finite.")
            else:
                headline_twr = ((cumulative_factor - Decimal("1")) * HUNDRED).quantize(Decimal("0.1"))

            bench_headline: Decimal | None = None
            if bench_id and bench_start and bench_start.price > ZERO:
                b_end = latest_price(ledger, bench_id, end, max_step_back_days=15)
                if b_end is not None and b_end.as_of >= bench_start.as_of:
                    bench_span_days = (b_end.as_of - bench_start.as_of).days
                    ratio = float(b_end.price / bench_start.price)
                    if annualised and bench_span_days > 0 and ratio > 0:
                        if math.isfinite(ratio):
                            b_ann = (ratio ** (365.0 / bench_span_days)) - 1.0
                            bench_headline = (
                                Decimal(str(round(b_ann * 100.0, 1)))
                                if math.isfinite(b_ann)
                                else None
                            )
                        else:
                            bench_headline = None
                    elif bench_span_days == 0:
                        bench_headline = ZERO
                    else:
                        bench_headline = ((b_end.price / bench_start.price - Decimal("1")) * HUNDRED).quantize(
                            Decimal("0.1")
                        )

            return TwrSeries(
                twr_pct=headline_twr,
                annualised=annualised,
                benchmark_twr_pct=bench_headline,
                points=_downsample(points, max_points) if max_points else points,
            )
    except (DecimalException, OverflowError, ValueError):
        return TwrSeries(twr_pct=None, annualised=False, benchmark_twr_pct=None, points=[])


@dataclass(frozen=True, slots=True)
class PortfolioTotals:
    """Net worth, invested, gain and XIRR for a list of holdings, without made-up costs.

    `net_worth` values every priced holding. Invested and gain cover only holdings whose cost is
    known and which have a price. A holding with no price counts in `unpriced_count` only, whatever
    its cost; `cost_unknown_count`/`cost_unknown_value` cover only priced holdings with an unknown
    cost. XIRR also leaves out every instrument that `returns_left_out()` lists
    (`xirr_excluded_count`), and TWR the ones with a disposal reason (`twr_excluded_count`);
    `left_out_counts` says how many for each reason code.
    See core/ledger/quality.py. Web and MCP both use this.
    """

    net_worth: Decimal | None
    invested: Decimal | None
    gain: Decimal | None
    gain_pct: Decimal | None
    cost_unknown_count: int
    cost_unknown_value: Decimal
    unpriced_count: int
    xirr: XirrResult
    xirr_excluded_count: int
    twr_excluded_count: int = 0
    left_out_counts: tuple[tuple[str, int], ...] = ()
    bonus_stripping_adjustment: Decimal = ZERO


def _portfolio_totals_impl(
    ledger: Ledger,
    holdings_list: list,
    *,
    pan: str | None = None,
    bucket: str | None = None,
    replay: ReplayResult | None = None,
) -> PortfolioTotals:
    valued = [h for h in holdings_list if h.market_value is not None]
    unpriced_h = [h for h in holdings_list if h.market_value is None]
    net_worth: Decimal | None = sum((h.market_value for h in valued), ZERO)
    if holdings_list and not valued:
        net_worth = None

    # A holding with no price counts only in unpriced_count, whatever its cost; unknown cost
    # then counts only priced holdings, and its value is the value of those priced holdings.
    cost_unknown_h = [
        h for h in holdings_list if h.market_value is not None and h.cost_basis is None
    ]
    # Invested and gain cover exactly the priced holdings whose cost is known: an unpriced
    # holding's cost is left out too, never subtracted from the gain as a made-up loss.
    eligible = [h for h in valued if h.cost_basis is not None]
    invested: Decimal | None = (
        sum((h.cost_basis for h in eligible if h.cost_basis is not None), ZERO)
        if eligible or not holdings_list
        else None
    )
    gain: Decimal | None = None
    if net_worth is not None and invested is not None and eligible:
        # Unrealized gain follows the tax cost (which includes a bonus-stripping adjustment),
        # while invested stays what the person paid.
        gain = sum(
            (
                h.unrealized_gain
                for h in eligible
                if h.unrealized_gain is not None
            ),
            ZERO,
        )
    tax_invested = sum(
        (
            h.tax_cost_basis if h.tax_cost_basis is not None else h.cost_basis
            for h in eligible
        ),
        ZERO,
    )
    gain_pct = (
        (gain / tax_invested * HUNDRED)
        if gain is not None and tax_invested and tax_invested > ZERO
        else None
    )

    # XIRR needs the value and the flows of the same instruments: both leave out `left_out`.
    left_out = returns_left_out(ledger, replay, pan=pan, bucket=bucket)
    left_out_ids = left_out.xirr_ids
    counted = left_out.counted_ids({h.instrument_id for h in holdings_list})
    xirr_value = (
        sum((h.market_value for h in valued if h.instrument_id not in left_out_ids), ZERO)
        if net_worth is not None
        else None
    )
    cfs = portfolio_cashflows(
        ledger,
        pan=pan,
        bucket=bucket,
        current_value=xirr_value,
        exclude_instruments=left_out_ids,
    )
    return PortfolioTotals(
        net_worth=net_worth,
        invested=invested,
        gain=gain,
        gain_pct=gain_pct,
        cost_unknown_count=len(cost_unknown_h),
        cost_unknown_value=sum((h.market_value or ZERO for h in cost_unknown_h), ZERO),
        unpriced_count=len(unpriced_h),
        xirr=xirr(cfs),
        xirr_excluded_count=len(counted),
        twr_excluded_count=len(left_out.twr_ids),
        left_out_counts=left_out.reason_counts(counted),
        bonus_stripping_adjustment=sum(
            (h.bonus_stripping_adjustment for h in holdings_list), ZERO
        ),
    )


def portfolio_totals(
    ledger: Ledger,
    holdings_list: list,
    *,
    pan: str | None = None,
    bucket: str | None = None,
    replay: ReplayResult | None = None,
) -> PortfolioTotals:
    """Net worth, invested, gain and XIRR for a list of holdings, without made-up costs.

    `net_worth` values every priced holding. Invested and gain cover only holdings whose cost is
    known and which have a price. A holding with no price counts in `unpriced_count` only, whatever
    its cost; `cost_unknown_count`/`cost_unknown_value` cover only priced holdings with an unknown
    cost. XIRR also leaves out the instruments of `returns_left_out()` (`xirr_excluded_count`).
    Pass the `replay` the holdings came from, if any.
    See core/ledger/quality.py. Web and MCP both use this.
    """
    with localcontext() as ctx:
        # Accepted 15-digit edits can push products past the default 28-digit context; TWR/XIRR
        # still report unknown if they overflow, while totals stay computable.
        ctx.prec = 120
        ctx.Emax = 999_999_999
        ctx.Emin = -999_999_999
        return _portfolio_totals_impl(ledger, holdings_list, pan=pan, bucket=bucket, replay=replay)


@dataclass(frozen=True, slots=True)
class DayChangeSummary:
    """Portfolio day change over exactly the holdings that have a day change.

    `change_pct` divides by the previous value of those holdings only (units and bonus shares due,
    times the previous price, as `day_change` counts them),
    never by total net worth, so one-NAV funds, unpriced holdings and cash-ledger buckets do not
    dilute it. `dates` are the distinct latest price dates of the contributing holdings.
    """

    change: Decimal | None
    change_pct: Decimal | None
    holdings_count: int
    dates: tuple[date, ...]


def day_change_summary(holdings_list: list[HoldingSummary]) -> DayChangeSummary:
    with localcontext() as ctx:
        ctx.prec = 120
        ctx.Emax = 999_999_999
        ctx.Emin = -999_999_999
        contributors = [
            h
            for h in holdings_list
            if h.day_change is not None and h.prev_close is not None and h.prev_close > ZERO
        ]
        if not contributors:
            return DayChangeSummary(change=None, change_pct=None, holdings_count=0, dates=())
        change = sum(
            (h.day_change for h in contributors if h.day_change is not None), ZERO
        )
        previous_value = sum(
            (
                (h.units + h.pending_bonus_units) * h.prev_close
                for h in contributors
                if h.prev_close is not None
            ),
            ZERO,
        )
        pct = (change / previous_value * HUNDRED) if previous_value > ZERO else None
        dates = tuple(sorted({h.price_date for h in contributors if h.price_date is not None}))
        return DayChangeSummary(
            change=change, change_pct=pct, holdings_count=len(contributors), dates=dates
        )
