"""Which transfers between two people in the family stayed inside the family (issue #177).

Every step asks "can all these units be explained as gifts between these people?" for a whole group
of rows, never for one pair at a time, so no answer depends on the order of the rows:

1. Only transfers count. A row whose own words say it was a sale, purchase, allotment or bonus, a
   row whose statement wording doesn't say that it was an off-market transfer, and a row that names
   an account of nobody in the app, is a flow and never part of a gift.
2. Two rows can belong together when they are of different people and at most 14 days apart, and
   every account they name fits. Units are compared after splits and bonuses with an ex-date
   between the two rows.
3. If all units out and in of connected rows explain each other, the whole group is a gift.
4. Otherwise the best evidence is taken out first, each time for whole groups that explain each
   other: rows that name each other's account, rows where one names the other, rows with the giver's
   purchase date, and equal units, of single rows or of all rows of one account and day. When single
   rows and whole days would pair the same units differently, the rows are unclear.
5. Of what is left, rows on one side only are real flows. One debit of more units than arrived in
   the family is a gift for the part that arrived, and the rest went to somebody outside. Anything
   else is unclear and is said to be unclear.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, localcontext
from fractions import Fraction
from math import lcm

from chavanni.core.ledger.engine import BONUS_WHOLE_UNIT_KINDS
from chavanni.core.ledger.models import ZERO, Ledger, LedgerEvent
from chavanni.core.ledger.moves import row_words
from chavanni.core.ledger.quality import ACQUIRED_ON_KEY, is_bonus_credit, normalize_demat_id
from chavanni.core.ledger.settlement import (
    DEPOSITORY_TXN_KEY,
    KIND_MARKET,
    classify_narration,
    is_market_sale,
    narration_of,
)

# Two transfers between different people can be the same gift when the credit is dated within two
# weeks either side of the debit. One rule for XIRR, TWR, the benchmark and Monthly Cashflows.
GIFT_DAY_WINDOW_DAYS = 14

_NOT_A_GIFT_RE = re.compile(
    r"\b(?:purchase|purchased|buy|bought|sell|sale|sold|"
    r"buy\s*back|ipo|allotment|allotted|settlement|pledge|clearing|pay\s*(?:in|out)|"
    r"corporate\s+action|merger|merged|demerger|amalgamation|amalgamated|reversal)\b",
    re.IGNORECASE,
)
_BONUS_RE = re.compile(r"\b(?:rights|bonus)\b", re.IGNORECASE)
# How depositories write a transfer between two accounts: in words, or as a short code such as
# CDSL's OF-DR, INTDEP-DR and IDT-CR. Other codes are trades on the exchange (ON-DR, EP-DR, MCR) or unknown.
_OFF_MARKET_RE = re.compile(
    r"\boff\W*(?:market|mkt)|\bof\W?(?:dr|cr)\b|\bint(?:er)?\W*dep|\bidt?\W?(?:dr|cr)\b|\bidt\b|\btransfer|\btrf\b",
    re.IGNORECASE,
)
_GIFT_WORDS_RE = re.compile(r"\b(?:gift|gifted|transmission|inheritance|inherited)\b", re.IGNORECASE)
_COUNTERPARTY_KEYS = (
    "counter_bo_id",
    "counterparty_bo_id",
    "counter_party_bo_id",
    "counterparty_account",
)


@dataclass(frozen=True, slots=True)
class FamilyGiftMatch:
    """Which units of transfers between family members stayed inside the family.

    `inside_units[event_id]` is the number of that row's units matched inside the family.
    `unclear_event_ids` names the rows that could not be matched clearly, and
    `ambiguous_instruments` their instruments. Clear matches on the same instrument are kept.
    """

    inside_units: dict[int, Decimal] = field(default_factory=dict)
    ambiguous_instruments: frozenset[int] = frozenset()
    unclear_event_ids: frozenset[int] = frozenset()


@dataclass(frozen=True, slots=True, eq=False)
class _Row:
    """One transfer row, or the rows of one account, day and direction taken together."""

    key: tuple[object, ...]
    event_ids: tuple[int, ...]
    is_out: bool
    account_id: int
    person: str
    day: date
    quantity: Decimal
    named_accounts: frozenset[int]
    bought_on: frozenset[date]
    # What decides the money flow of the row. Rows with equal values are interchangeable.
    money: tuple[object, ...]


def _not_a_gift(ev: LedgerEvent) -> bool:
    """The row's own fields or words say that it isn't a transfer between two people."""
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    if detail.get("merger") or detail.get("cas_reversal") or is_bonus_credit(detail):
        return True
    if ev.source_kind == "manual" and not detail.get(DEPOSITORY_TXN_KEY):
        return False  # a note typed by the user is not a statement's narration
    if classify_narration(detail) == KIND_MARKET or is_market_sale(ev.event_type, detail):
        return True
    text = row_words(ev).replace("_", " ")
    if not text or _GIFT_WORDS_RE.search(text):
        return False
    if _NOT_A_GIFT_RE.search(text):
        return True
    if _OFF_MARKET_RE.search(text):
        return False  # "bonus" or "rights" is then part of a name
    from_depository = bool(detail.get(DEPOSITORY_TXN_KEY) and narration_of(detail))
    return from_depository or bool(_BONUS_RE.search(text))


def _named_counterparty(detail: Mapping[str, object]) -> str:
    for key in _COUNTERPARTY_KEYS:
        value = str(detail.get(key) or "").strip()
        if value:
            return normalize_demat_id(value) or value
    return ""


def _can_pair(a: _Row, b: _Row) -> bool:
    return (
        a.is_out != b.is_out
        and a.person != b.person
        and abs((a.day - b.day).days) <= GIFT_DAY_WINDOW_DAYS
        and (not a.named_accounts or b.account_id in a.named_accounts)
        and (not b.named_accounts or a.account_id in b.named_accounts)
    )


class _Units:
    """Units of one instrument's rows, adjusted for splits and bonuses between two days."""

    def __init__(self, ledger: Ledger, instrument_id: int, cutoff: date) -> None:
        self.whole = ledger.instruments[instrument_id].effective_kind in BONUS_WHOLE_UNIT_KINDS
        factors: list[tuple[date, Fraction]] = []
        for ca in ledger.corporate_actions.get(instrument_id, ()):
            if ca.action_kind not in ("SPLIT", "BONUS") or ca.ex_date > cutoff:
                continue
            if ca.ratio_num <= ZERO or ca.ratio_den <= ZERO:
                continue
            ratio = Fraction(ca.ratio_num) / Fraction(ca.ratio_den)
            factors.append((ca.ex_date, ratio if ca.action_kind == "SPLIT" else 1 + ratio))
        self.factors = sorted(factors)

    def on(self, row: _Row, day: date) -> tuple[Fraction, Fraction]:
        """The row's units on a later day, and how far rounding may have changed them."""
        units = Fraction(row.quantity)
        crossed = False
        for ex_date, factor in self.factors:
            if row.day < ex_date <= day:
                units *= factor
                crossed = True
        if not crossed:
            return units, Fraction(0)
        if not self.whole:
            return units, Fraction(1, 1000)
        return units, Fraction(0 if units.denominator == 1 else 1)

    def equal(self, a: _Row, b: _Row) -> bool:
        day = max(a.day, b.day)
        (ua, ta), (ub, tb) = self.on(a, day), self.on(b, day)
        return abs(ua - ub) <= ta + tb and (ua == ub or abs(ua - ub) < 1)


type _Edge = Callable[[_Row, _Row], bool]


def _edges(rows: Sequence[_Row], accepts: _Edge) -> dict[_Row, list[_Row]]:
    """Debit -> credits that may belong together, nearest day first."""
    credits = sorted((r for r in rows if not r.is_out), key=lambda r: (r.day, r.key))
    days = [r.day for r in credits]
    window = timedelta(days=GIFT_DAY_WINDOW_DAYS)
    out: dict[_Row, list[_Row]] = {}
    for debit in sorted((r for r in rows if r.is_out), key=lambda r: (r.day, r.key)):
        near = credits[bisect_left(days, debit.day - window) : bisect_right(days, debit.day + window)]
        fits = [c for c in near if accepts(debit, c)]
        fits.sort(key=lambda c: (abs((c.day - debit.day).days), c.day < debit.day, c.key))
        out[debit] = fits
    return out


def _groups(rows: Sequence[_Row], accepts: _Edge) -> list[list[_Row]]:
    """Connected groups of rows that may belong together, with rows on both sides."""
    parent = {r: r for r in rows}

    def root(r: _Row) -> _Row:
        while parent[r] is not r:
            parent[r] = parent[parent[r]]
            r = parent[r]
        return r

    for debit, credits in _edges(rows, accepts).items():
        for credit in credits:
            a, b = root(debit), root(credit)
            if a is not b:
                parent[b] = a
    found: dict[_Row, list[_Row]] = defaultdict(list)
    for r in rows:
        found[root(r)].append(r)
    return [g for g in found.values() if len(g) > 1]


@dataclass(slots=True)
class _Explained:
    """The most units of a group that can be explained as gifts, whatever the choice of pairs."""

    units: Fraction
    per_row: dict[_Row, Fraction]
    total_out: Fraction
    total_in: Fraction
    tolerance: Fraction

    @property
    def everything(self) -> bool:
        return self.units + self.tolerance >= max(self.total_out, self.total_in)


def _explain(
    rows: Sequence[_Row], accepts: _Edge, units: _Units, day: date | None = None
) -> _Explained:
    """Maximum flow from the debits to the credits of a group (exact, in whole smallest units)."""
    day = day or max(r.day for r in rows)
    sized = {r: units.on(r, day) for r in rows}
    scale = lcm(*(u.denominator for u, _t in sized.values()))
    left = {r: int(u * scale) for r, (u, _t) in sized.items()}
    size = dict(left)
    edges = _edges(rows, accepts)
    sent: dict[_Row, dict[_Row, int]] = defaultdict(dict)  # credit -> debit -> units
    for debit, credits in edges.items():
        for credit in credits:
            take = min(left[debit], left[credit])
            if take:
                sent[credit][debit] = take
                left[debit] -= take
                left[credit] -= take
            if not left[debit]:
                break
    for start in edges:
        while left[start]:
            # Shortest way to a credit with room, moving other debits to another credit if needed.
            came: dict[_Row, _Row | None] = {start: None}
            queue = [start]
            end: _Row | None = None
            for node in queue:
                nexts: Iterable[_Row] = edges[node] if node.is_out else sent[node]
                for nxt in nexts:
                    if nxt in came:
                        continue
                    came[nxt] = node
                    queue.append(nxt)
                    if not nxt.is_out and left[nxt]:
                        end = nxt
                        break
                if end is not None:
                    break
            if end is None:
                break
            path = [end]
            while (prev := came[path[-1]]) is not None:
                path.append(prev)
            path.reverse()  # debit, credit, debit, ... credit
            take = min(left[start], left[end])
            for credit, debit in zip(path[1:-1:2], path[2::2], strict=True):
                take = min(take, sent[credit][debit])
            for debit, credit in zip(path[::2], path[1::2], strict=True):
                sent[credit][debit] = sent[credit].get(debit, 0) + take
            for credit, debit in zip(path[1:-1:2], path[2::2], strict=True):
                sent[credit][debit] -= take
                if not sent[credit][debit]:
                    del sent[credit][debit]
            left[start] -= take
            left[end] -= take
    per_row = {r: Fraction(size[r] - left[r], scale) for r in rows}
    return _Explained(
        units=sum((per_row[r] for r in rows if r.is_out), Fraction(0)),
        per_row=per_row,
        total_out=sum((sized[r][0] for r in rows if r.is_out), Fraction(0)),
        total_in=sum((sized[r][0] for r in rows if not r.is_out), Fraction(0)),
        tolerance=sum((t for _u, t in sized.values()), Fraction(0)),
    )


def _together(rows: Sequence[_Row]) -> dict[_Row, tuple[_Row, ...]]:
    """Rows of one account, day, direction and named account as one row (a gift entered in lots)."""
    lots: dict[tuple[object, ...], list[_Row]] = defaultdict(list)
    for r in rows:
        lots[(r.is_out, r.account_id, r.day, r.named_accounts)].append(r)
    out: dict[_Row, tuple[_Row, ...]] = {}
    for members in lots.values():
        first = min(members, key=lambda r: r.key)
        merged = _Row(
            key=first.key,
            event_ids=tuple(eid for r in members for eid in r.event_ids),
            is_out=first.is_out,
            account_id=first.account_id,
            person=first.person,
            day=first.day,
            quantity=sum((r.quantity for r in members), ZERO),
            named_accounts=first.named_accounts,
            bought_on=frozenset().union(*(r.bought_on for r in members)),
            money=(),
        )
        out[merged] = tuple(members)
    return out


class _Matcher:
    def __init__(self, units: _Units) -> None:
        self.units = units
        self.inside: dict[_Row, Fraction] = {}  # share of the row's units, 0 to 1
        self.unclear: set[_Row] = set()

    def _take_explained(self, rows: list[_Row], accepts: _Edge) -> list[_Row]:
        """Take out every group whose units explain each other completely; return the rest."""
        taken: set[_Row] = set()
        for group in _groups(rows, accepts):
            if _explain(group, accepts, self.units).everything:
                taken.update(group)
        for r in taken:
            self.inside[r] = Fraction(1)
        return [r for r in rows if r not in taken]

    def _take_equal(self, rows: list[_Row], accepts: _Edge) -> list[_Row]:
        """Equal units: all rows of one account and day taken together, then single rows.

        If a row that stays behind could take the place of a matched one in the other way of
        counting, nothing tells which of them was the gift: all of them are unclear.
        """
        for whole_days in (True, False):
            lots = _together(rows)
            units = list(lots) if whole_days else rows
            taken: set[_Row] = set()
            for group in _groups(units, accepts):
                if _explain(group, accepts, self.units).everything:
                    taken.update(m for lot in group for m in (lots[lot] if whole_days else (lot,)))
            if not taken:
                continue
            rest = [r for r in rows if r not in taken]
            others: dict[_Row, tuple[_Row, ...]]
            if whole_days:
                others = {r: (r,) for r in rest}
            else:
                others = {lot: m for lot, m in _together(rest).items() if len(m) > 1}
            partners: set[_Row] = set()
            doubtful: set[_Row] = set()
            for debit, credits in _edges([*others, *taken], accepts).items():
                for credit in credits:
                    for other, matched in ((debit, credit), (credit, debit)):
                        if other in others and matched in taken:
                            doubtful.update(others[other])
                            partners.add(matched)
            for group in _groups(units, accepts) if partners else ():
                members = {m for lot in group for m in (lots[lot] if whole_days else (lot,))}
                if partners & members:
                    doubtful |= members & taken
            self.unclear |= doubtful
            taken -= doubtful
            rows = [r for r in rest if r not in doubtful]
            for r in taken:
                self.inside[r] = Fraction(1)
        return rows

    def _take_interchangeable(self, rows: list[_Row]) -> list[_Row]:
        """Equal units with one side too many: clear when every choice leaves the same flow."""

        def same_units(a: _Row, b: _Row) -> bool:
            return _can_pair(a, b) and self.units.equal(a, b)

        taken: set[_Row] = set()
        for group in _groups(rows, same_units):
            outs = [r for r in group if r.is_out]
            ins = [r for r in group if not r.is_out]
            many = outs if len(outs) > len(ins) else ins
            if len({r.money for r in many}) != 1:
                continue
            found = _explain(group, same_units, self.units)
            if found.units + found.tolerance < min(found.total_out, found.total_in):
                continue
            taken.update(r for r in group if found.per_row[r] > 0)
        for r in taken:
            self.inside[r] = Fraction(1)
        return [r for r in rows if r not in taken]

    def run(self, rows: list[_Row]) -> None:
        # Whole groups first, then the strongest evidence: accounts named in the statements.
        def both_named(a: _Row, b: _Row) -> bool:
            return bool(a.named_accounts and b.named_accounts) and _can_pair(a, b)

        def one_named(a: _Row, b: _Row) -> bool:
            return bool(a.named_accounts or b.named_accounts) and _can_pair(a, b)

        for tier in (_can_pair, both_named, _can_pair, one_named, _can_pair):
            rows = self._take_explained(rows, tier)
        for group in _groups(rows, _can_pair):
            self._without_names(group)

    def _without_names(self, group: list[_Row]) -> None:
        def same_units(a: _Row, b: _Row) -> bool:
            return _can_pair(a, b) and self.units.equal(a, b)

        def one_purchase(a: _Row, b: _Row) -> bool:
            return bool(a.bought_on & b.bought_on) and _can_pair(a, b)

        def same_purchase(a: _Row, b: _Row) -> bool:
            return bool(a.bought_on & b.bought_on) and same_units(a, b)

        rest = self._take_explained(self._take_explained(group, one_purchase), _can_pair)
        for equal in (same_purchase, same_units):
            rest = self._take_explained(self._take_equal(rest, equal), _can_pair)
        rest = self._take_explained(self._take_interchangeable(rest), _can_pair)
        if rest and self.unclear.intersection(group):
            # They may belong to one of the unclear rows.
            self.unclear.update(rest)
            return
        if not rest or len({r.is_out for r in rest}) == 1:
            return
        # When another choice of pairs explains more units, the rows left over here are not clearly
        # money in or out, even if they can't belong to each other.
        day = max(r.day for r in group)
        taken = [r for r in group if r.is_out and r not in set(rest)]
        explained = sum((self.units.on(r, day)[0] for r in taken), Fraction(0))
        whole = _explain(group, _can_pair, self.units)
        over = _explain(rest, _can_pair, self.units, day)
        if whole.units > explained + over.units + whole.tolerance:
            self.unclear.update(rest)
            return
        for part in _groups(rest, _can_pair):
            self._one_gave_more(part)

    def _one_gave_more(self, part: list[_Row]) -> None:
        """One person sent more than arrived in the family: the rest went to somebody outside."""
        outs = [r for r in part if r.is_out]
        ins = [r for r in part if not r.is_out]
        day = max(r.day for r in part)
        sent = sum((self.units.on(r, day)[0] for r in outs), Fraction(0))
        arrived = sum((self.units.on(r, day)[0] for r in ins), Fraction(0))
        if len(outs) == 1 and arrived <= sent:
            self.inside[outs[0]] = arrived / sent
            for r in ins:
                self.inside[r] = Fraction(1)
        else:
            self.unclear.update(part)


def _fraction_decimal(value: Fraction) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 60
        return Decimal(value.numerator) / Decimal(value.denominator)


def _plain(value: Decimal) -> str:
    return format(value.normalize(), "f")


def match_family_gifts(
    ledger: Ledger,
    cutoff: date,
    *,
    own_moves: frozenset[int],
    bought_on: Mapping[int, frozenset[date]],
) -> FamilyGiftMatch:
    """Match the transfers between people of the ledger (see the module's rule).

    `own_moves` are rows already matched as moves between one person's own accounts; `bought_on`
    gives the purchase dates of the units that left with each outgoing row. Nothing tells which of
    one account's debits of one day took which purchase, so they share their dates.
    """

    accounts: dict[str, set[int]] = defaultdict(set)
    for acc in ledger.accounts.values():
        if acc.status != "superseded" and acc.superseded_by is None and acc.external_id:
            number = normalize_demat_id(str(acc.external_id))
            if number:
                accounts[number].add(acc.id)

    left_on: dict[tuple[int, int, date], set[date]] = defaultdict(set)
    for ev in ledger.events:
        if ev.event_type == "TRANSFER_OUT":
            left_on[(ev.instrument_id, ev.account_id, ev.trade_date)] |= bought_on.get(
                ev.id, frozenset()
            )

    by_instrument: dict[int, list[_Row]] = defaultdict(list)
    for ev in ledger.events:
        if ev.event_type not in ("TRANSFER_OUT", "TRANSFER_IN") or ev.trade_date > cutoff:
            continue
        detail = ev.detail if isinstance(ev.detail, dict) else {}
        if ev.id in own_moves or not ev.quantity:
            continue
        acc = ledger.accounts.get(ev.account_id)
        if (
            acc is None
            or acc.status == "superseded"
            or acc.superseded_by is not None
            or not acc.owner_pan
            or ev.instrument_id not in ledger.instruments
            or _not_a_gift(ev)
        ):
            continue
        number = _named_counterparty(detail)
        if number and number not in accounts:
            continue  # names an account of nobody in the app: money in or out
        is_out = ev.event_type == "TRANSFER_OUT"
        bought = (
            frozenset(left_on[(ev.instrument_id, ev.account_id, ev.trade_date)])
            if is_out
            else frozenset()
        )
        stated = str(detail.get(ACQUIRED_ON_KEY) or "")
        if not is_out and stated:
            try:
                bought = frozenset({date.fromisoformat(stated)})
            except ValueError:
                bought = frozenset()
        money = (
            ev.trade_date.isoformat(),
            _plain(abs(ev.quantity)),
            _plain(ev.amount),
            _plain(ev.fees),
            stated,
            str(detail.get("cost_known")),
            str(detail.get("acquired_known")),
        )
        account_name = normalize_demat_id(str(acc.external_id or "")) or str(acc.external_id or "")
        by_instrument[ev.instrument_id].append(
            _Row(
                key=(ev.trade_date.isoformat(), str(acc.owner_pan), account_name, number, *money, ev.id),
                event_ids=(ev.id,),
                is_out=is_out,
                account_id=ev.account_id,
                person=str(acc.owner_pan),
                day=ev.trade_date,
                quantity=abs(ev.quantity),
                named_accounts=frozenset(accounts[number]) if number else frozenset(),
                bought_on=bought,
                money=money,
            )
        )

    inside: dict[int, Decimal] = {}
    unclear: set[int] = set()
    ambiguous: set[int] = set()
    for instrument_id, rows in sorted(by_instrument.items()):
        if len({r.person for r in rows}) < 2 or len({r.is_out for r in rows}) < 2:
            continue
        matcher = _Matcher(_Units(ledger, instrument_id, cutoff))
        matcher.run(rows)
        for row, share in matcher.inside.items():
            inside[row.event_ids[0]] = (
                row.quantity if share >= 1 else _fraction_decimal(Fraction(row.quantity) * share)
            )
        if matcher.unclear:
            ambiguous.add(instrument_id)
            unclear.update(r.event_ids[0] for r in matcher.unclear)
    return FamilyGiftMatch(
        inside_units=inside,
        ambiguous_instruments=frozenset(ambiguous),
        unclear_event_ids=frozenset(unclear),
    )
