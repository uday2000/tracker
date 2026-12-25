"""Depository statements settle broker trades; they are not more units (issue #14).

A CDSL credit says that shares bought through a broker arrived in the demat account. The broker's
tradebook already lists those trades, so counting both doubles the units. This module decides, for
one PAN and one instrument, which depository rows are the delivery of which broker trades.

The rule (deterministic, one to one, documented in docs/architecture.md):

1. Broker trades are netted per trade date: buys minus sells. A positive net is a day on which the
   depository delivered shares in (a credit); a negative net is a day on which it took shares out (a
   debit). The depository only reports the net, so fills of 4 + 6 settle as one credit of 10.
2. A depository row can settle a trade day of the same direction when the day is on or up to
   `SETTLEMENT_WINDOW_DAYS` (5) calendar days before the row's date. That covers T+1 and T+2 settlement
   over weekends and holidays. A row never settles a trade that happened after it.
3. Rows are taken in date order (credits before debits on the same date, then a stable source key).
   Each row takes quantity from the earliest matching trade day in the window first, then later
   ones: trades settle in the order they were made. With one window length for every row this also
   settles as much as any pairing can, so busy weeks leave no false remainder. A trade day's
   quantity can be used once.
4. A row whose narration says off-market, gift, IPO, bonus, corporate action and so on is never matched:
   those units did not come from a broker trade. It is asked about instead.
5. Whatever a row could not settle is its remainder. The importer asks the user what to do with it.

Settlement is derived from the live source rows every time the ledger is read (`apply_settlement`), so
stored rows are never reversed or split when a later file arrives. Preview uses the same matcher over
the ledger plus the file's rows.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from chavanni.core.account_labels import account_label as format_account_label
from chavanni.core.ledger.models import ZERO, Account, Ledger, LedgerEvent
from chavanni.core.ledger.quality import ACQUIRED_ON_KEY, COST_KNOWN_KEY

# How many calendar days before a depository row's date a broker trade may have happened.
SETTLEMENT_WINDOW_DAYS = 5

DEPOSITORY_ACCOUNT_KINDS = ("demat", "broker")

# Keys in `ledger_events.detail`.
DEPOSITORY_TXN_KEY = "cdsl_depository_txn"
USER_ADDED_KEY = "user_added"
KEPT_BOTH_KEY = "kept_both_conflict"

KIND_MARKET = "market"
KIND_OFF_MARKET = "off_market"
KIND_UNKNOWN = "unknown"
# A DPC9 row whose own words could not be told apart from its name/other columns: never settle
# silently, always ask the group.
KIND_UNCLEAR = "unclear"

_OFF_MARKET_RE = re.compile(
    r"off\s*market|inter\s*depository|\bgift|\bipo\b|\ballot|\bbonus\b|corporate\s+action"
    r"|\brights?\b|transmission|\bpledge|\bremat|\bsplit\b|\bmerger|\bdemerger|\bamalgamation"
    r"|\bbuy\s*back|\bdelivery\s*out",
    re.IGNORECASE,
)
_MARKET_RE = re.compile(
    r"\bmarket\s+(purchase|sale|buy|sell|trade)\b|\bpay[\s\-]*(in|out)\b|\bclearing\b|\bexchange\s+(trade|settlement)\b",
    re.IGNORECASE,
)
_SALE_RE = re.compile(r"\b(sale|sell|pay[\s\-]*(?:in|out))\b", re.IGNORECASE)
# `-`, `_` and whitespace are equal separators in depository narrations.
_SEPARATOR_RE = re.compile(r"[\s_-]+")
# CDSL short codes (see docs/tax-rules.md#depository-short-codes). Each code is anchored at the
# start of the narration as a whole code; a following word character or a name-like tail never
# matches. `-`, `:`, `_` and a space are accepted between the two parts. A space-separated form
# and the single-part MDR/MCR codes only accept a reference-like tail (punctuation, or a token
# with a digit or `:`/`=`), so ordinary words such as "on credit" or "MDR Pharma" are never codes.
_CODE_RE = re.compile(r"^(ON|EP|OF|SETTLEMENT)([-:_]|\s+)(DR|CR)(?![A-Za-z0-9])", re.IGNORECASE)
_SINGLE_CODE_RE = re.compile(r"^(MDR|MCR)(?![A-Za-z0-9])", re.IGNORECASE)
_REF_PUNCTUATION = frozenset("([{,:;=/#-*")


def _code_tail_ok(rest: str, *, strict: bool) -> bool:
    if not rest:
        return True
    if rest[0].isalnum() or rest[0] == "_":
        return False
    if not strict:
        return True
    tail = rest.strip()
    if not tail:
        return True
    if tail[0] in _REF_PUNCTUATION:
        return True
    first = tail.split()[0]
    return any(ch.isdigit() or ch in ":=/=" for ch in first)


def _code_narration(text: str) -> tuple[str, bool] | None:
    """`(kind, is_sale)` for a CDSL short code narration, or None.

    The code must be at the start of the narration and whole. `ON-DR`, `SETTLEMENT-DR`,
    `EP-DR` and `MDR` are market sales; `ON-CR`, `SETTLEMENT-CR` and `MCR` are market purchases;
    `OF-DR` and `OF-CR` are off-market transfers. Source and evidence: docs/tax-rules.md#depository-short-codes.
    """
    raw = text.strip()
    m = _CODE_RE.match(raw)
    if m is not None:
        prefix, sep, side = m.group(1).upper(), m.group(2), m.group(3).upper()
        if prefix == "EP" and side != "DR":
            return None
        if not _code_tail_ok(raw[m.end():], strict=sep.isspace()):
            return None
        if prefix == "OF":
            return KIND_OFF_MARKET, False
        return KIND_MARKET, side == "DR"
    m = _SINGLE_CODE_RE.match(raw)
    if m is not None:
        if not _code_tail_ok(raw[m.end():], strict=True):
            return None
        return KIND_MARKET, m.group(1).upper() == "MDR"
    return None


def _normalize_narration(text: str) -> str:
    return _SEPARATOR_RE.sub(" ", text).strip()
# The parser's own placeholder when a row has no narration: not text from the statement.
_PLACEHOLDER_RE = re.compile(r"^CDSL\s+(?:DPC9\s+)?(CR|DR|C|D|IN|OUT|CREDIT|DEBIT)\b", re.IGNORECASE)


def narration_of(detail: Mapping[str, Any]) -> str:
    """The statement's own words for the row, or '' when it had none."""
    text = str(detail.get("narration") or detail.get("description") or "").strip()
    return "" if _PLACEHOLDER_RE.match(text) else text


def classify_narration(detail: Mapping[str, Any]) -> str:
    """`off_market`, `market`, `unclear` or `unknown` from the statement's narration."""
    if detail.get("narration_unclear"):
        return KIND_UNCLEAR
    text = narration_of(detail)
    if not text:
        return KIND_UNKNOWN
    code = _code_narration(text)
    if code is not None:
        return code[0]
    norm = _normalize_narration(text)
    if _OFF_MARKET_RE.search(norm):
        return KIND_OFF_MARKET
    if _MARKET_RE.search(norm):
        return KIND_MARKET
    return KIND_UNKNOWN


def is_market_sale(event_type: str, detail: Mapping[str, Any]) -> bool:
    """A depository debit whose narration says it was a sale on the exchange.

    The statement gives no price for it, so it is not a transfer between own accounts: the sale is
    taxable and its proceeds are unknown (see core/tax/gains.py).
    """
    if event_type != "TRANSFER_OUT":
        return False
    return _narration_says_market_sale(detail)


def _narration_says_market_sale(detail: Mapping[str, Any]) -> bool:
    """A depository row's narration says it was a sale on the exchange (any event type)."""
    if not detail.get(DEPOSITORY_TXN_KEY):
        return False
    text = narration_of(detail)
    if not text:
        return False
    code = _code_narration(text)
    if code is not None:
        return code[0] == KIND_MARKET and code[1]
    if classify_narration(detail) != KIND_MARKET:
        return False
    return bool(_SALE_RE.search(_normalize_narration(text)))


# --------------------------------------------------------------------------------------
# The matcher
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DepositoryRow:
    """One depository credit (`side` "in") or debit ("out") to settle."""

    key: int
    trade_date: date
    quantity: Decimal  # positive
    side: str  # "in" | "out"
    kind: str = KIND_UNKNOWN
    order: int = 0


@dataclass(frozen=True, slots=True)
class BrokerTrade:
    """One broker fill. `ref` identifies it to the caller (a ledger event id)."""

    ref: int
    trade_date: date
    quantity: Decimal  # positive
    side: str  # "buy" | "sell"


@dataclass(frozen=True, slots=True)
class Allocation:
    """Part of a depository row settled by the net of one trade day."""

    trade_date: date
    side: str  # "buy" | "sell": the direction of the trade day
    quantity: Decimal
    refs: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class RowMatch:
    row: DepositoryRow
    allocations: tuple[Allocation, ...]

    @property
    def settled(self) -> Decimal:
        return sum((a.quantity for a in self.allocations), ZERO)

    @property
    def remainder(self) -> Decimal:
        return self.row.quantity - self.settled


def _side_for(row: DepositoryRow) -> str:
    return "buy" if row.side == "in" else "sell"


def match_settlements(
    rows: Iterable[DepositoryRow],
    trades: Iterable[BrokerTrade],
    *,
    window_days: int = SETTLEMENT_WINDOW_DAYS,
) -> list[RowMatch]:
    """Settle depository rows against broker trades (one PAN, one instrument). See the module doc."""
    by_day: dict[date, list[BrokerTrade]] = defaultdict(list)
    for t in trades:
        if t.quantity > ZERO:
            by_day[t.trade_date].append(t)

    capacity: dict[tuple[str, int], Decimal] = {}
    trade_days: dict[int, tuple[date, tuple[int, ...]]] = {}
    for day, day_trades in by_day.items():
        net = sum((t.quantity if t.side == "buy" else -t.quantity for t in day_trades), ZERO)
        if net == ZERO:
            continue
        side = "buy" if net > ZERO else "sell"
        ordinal = day.toordinal()
        capacity[(side, ordinal)] = abs(net)
        trade_days[ordinal] = day, tuple(t.ref for t in day_trades)

    ordered = sorted(rows, key=lambda r: (r.trade_date, 0 if r.side == "in" else 1, r.order))
    out: list[RowMatch] = []
    for row in ordered:
        allocations: list[Allocation] = []
        if row.kind not in (KIND_OFF_MARKET, KIND_UNCLEAR) and row.quantity > ZERO:
            side = _side_for(row)
            need = row.quantity
            row_day = row.trade_date.toordinal()
            for ordinal in range(row_day - window_days, row_day + 1):
                if need <= ZERO:
                    break
                key = (side, ordinal)
                free = capacity.get(key, ZERO)
                if free <= ZERO:
                    continue
                take = min(free, need)
                capacity[key] = free - take
                need -= take
                day, refs = trade_days[ordinal]
                allocations.append(Allocation(day, side, take, refs))
        out.append(RowMatch(row, tuple(allocations)))
    return out


# --------------------------------------------------------------------------------------
# Read-time derivation over live source rows
# --------------------------------------------------------------------------------------


# A depository row keeps its marker when the user prices it: a Market Sale debit becomes a SELL
# and a credit can become a BUY (see `edit_event`). It is still the depository's row, so it is
# settled against the broker's own trades whatever its event type is.
_DEPOSITORY_IN_TYPES = ("TRANSFER_IN", "BUY")
_DEPOSITORY_OUT_TYPES = ("TRANSFER_OUT", "SELL")


def is_depository_row(ev: LedgerEvent) -> bool:
    return bool(ev.detail.get(DEPOSITORY_TXN_KEY)) and (
        ev.event_type in _DEPOSITORY_IN_TYPES or ev.event_type in _DEPOSITORY_OUT_TYPES
    )


def depository_side(ev: LedgerEvent) -> str:
    """"in" for a credit (TRANSFER_IN, or a BUY the user priced), else "out"."""
    return "in" if ev.event_type in _DEPOSITORY_IN_TYPES else "out"


def depository_says_market_sale(ev: LedgerEvent) -> bool:
    """A depository debit whose narration says market sale, priced by the user or not.

    Same-day ordering uses this and not `is_market_sale`, so entering the price (which turns the
    row into a SELL) does not move the row in the order.
    """
    return depository_side(ev) == "out" and _narration_says_market_sale(ev.detail)


def _eligible_account(acc: Account | None) -> bool:
    return (
        acc is not None
        and acc.status == "active"
        and acc.superseded_by is None
        and bool(acc.owner_pan)
        and acc.kind in DEPOSITORY_ACCOUNT_KINDS
    )


def account_order_key(acc: Account) -> tuple[str, str, str]:
    return acc.kind, acc.institution, acc.external_id


# Fields that are bookkeeping/links rather than the row's own content. They differ between a
# rolled-back preview commit and the real commit (ids and relation flags), so they must not take
# part in content ordering, identities or snapshots.
_VOLATILE_DETAIL_KEYS = frozenset(
    {
        "user_added",
        "replaced_by_import_file_id",
        "replaced_by_origin",
        "reversed_event_id",
        "edited_from_event_id",
        KEPT_BOTH_KEY,
        "kept_both_conflict_origin",
        "_row_index",
        "_order_key",
        "save_key",
        "save_fingerprint",
        "save_reply",
    }
)


def _norm_decimal_text(val: Decimal) -> str:
    return format(val.normalize(), "f") or "0"


def event_content_hash(ev: LedgerEvent, acc: Account | None) -> str:
    """A stable hash of a event's own content (never its id, CSV position or import file)."""
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    parts: list[str] = [
        acc.kind if acc is not None else "",
        acc.institution if acc is not None else "",
        acc.external_id if acc is not None else "",
        ev.event_type,
        ev.trade_date.isoformat(),
        ev.settle_date.isoformat() if ev.settle_date else "",
        _norm_decimal_text(ev.quantity),
        _norm_decimal_text(ev.price),
        _norm_decimal_text(ev.amount),
        _norm_decimal_text(ev.fees),
        ev.currency,
        "" if ev.source_kind == "manual_edit" else ev.dedup_key,
        ev.source_kind,
    ]
    for key in sorted(detail):
        name = str(key)
        if name in _VOLATILE_DETAIL_KEYS:
            continue
        val = detail[key]
        if isinstance(val, (str, int, bool)) or val is None:
            rendered = repr(val)
        else:
            rendered = json.dumps(val, sort_keys=True, separators=(",", ":"), default=str)
        parts.append(name)
        parts.append(rendered)
    raw = "\x1f".join(parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


MAX_REF_DIGITS = 32
MAX_ROW_INDEX = 10_000_000
_EVENT_CONTENT_RANK = {
    "OPENING_LOT": 0,
    "TRANSFER_IN": 1,
    "BUY": 2,
    "DIVIDEND_REINVEST": 3,
    "SWITCH_IN": 4,
    "SWITCH_IN_MERGER": 5,
    "SEGREGATION": 6,
    "SGB_ISSUE": 7,
    "RSU_VEST": 8,
    "SELL": 10,
    "REDEMPTION": 11,
    "SWITCH_OUT": 12,
    "SWITCH_OUT_MERGER": 13,
    "TRANSFER_OUT": 14,
}
_EMPTY_CONTENT = (0, 0, 9, "", ZERO, ZERO, ZERO, ZERO, "", "", "", "")


_IST = timezone(timedelta(hours=5, minutes=30))


_TIME_RE = re.compile(
    r"^(?P<hour>[0-9]{1,2})(?P<sep>[:.])(?P<minute>[0-5][0-9])"
    r"(?:(?P=sep)(?P<second>[0-5][0-9])(?:[.,](?P<frac>[0-9]{1,9}))?)?"
    r"\s*(?P<ampm>[ap]\.?\s*m\.?)?$",
    re.IGNORECASE,
)
_COMPACT_TIME_RE = re.compile(r"^(?P<hour>[0-9]{2})(?P<minute>[0-5][0-9])(?P<second>[0-5][0-9])?$")
_DATE_PREFIX_RE = re.compile(
    r"^(?:(?:[0-9]{4}[-/.][0-9]{1,2}[-/.][0-9]{1,2})"
    r"|(?:[0-9]{1,2}[-/.][0-9]{1,2}[-/.][0-9]{2,4}))(?:T|\s+)",
    re.IGNORECASE,
)
# One clock time with colons at the end, after a date written in any way.
_LAST_CLOCK_RE = re.compile(
    r"^(?:[^:]*(?:[\s,]|[0-9]T))?"
    r"(?P<clock>[0-9]{1,2}:[0-9]{2}(?::[0-9]{2}(?:[.,][0-9]{1,9})?)?(?:\s*[ap]\.?\s*m\.?)?)$",
    re.IGNORECASE,
)
_ZONE_RE = re.compile(
    r"\s*(?:\(?(?P<ist>IST)\)?|(?:(?P<utc>UTC|GMT|Z)?(?P<offset>[+-][0-9]{2}:?[0-9]{2})?))$",
    re.IGNORECASE,
)
_DAY_MICROS = 24 * 3600 * 1_000_000


def _parse_clock_text(text: str) -> int | None:
    """Strict whole-string time (no surrounding text); returns microseconds or None."""
    m = _TIME_RE.fullmatch(text)
    if m is not None:
        hour = int(m.group("hour"))
        minute = int(m.group("minute"))
        second = int(m.group("second") or 0)
        frac = m.group("frac") or ""
        micro = int((frac + "000000")[:6]) if frac else 0
        ampm_raw = (m.group("ampm") or "").lower()
        if ampm_raw:
            if hour < 1 or hour > 12:
                return None
            is_pm = ampm_raw.startswith("p")
            if is_pm:
                hour = hour if hour == 12 else hour + 12
            else:
                hour = 0 if hour == 12 else hour
        elif hour > 23:
            return None
        return (hour * 3600 + minute * 60 + second) * 1_000_000 + micro
    m = _COMPACT_TIME_RE.fullmatch(text)
    if m is not None:
        hour = int(m.group("hour"))
        minute = int(m.group("minute"))
        second = int(m.group("second") or 0)
        if hour > 23:
            return None
        return (hour * 3600 + minute * 60 + second) * 1_000_000
    return None


def parse_trade_time_key(value: object) -> int | None:
    """Microseconds since IST midnight of a trade time written any way; None when unreadable."""
    # Collapse whitespace first so damaged cells with long runs of spaces stay cheap, and give
    # up on text clearly longer than a date and time before any regex runs.
    text = " ".join(str(value or "").split())
    if not text or len(text) > 80:
        return None
    # An ISO date + time (with optional timezone or fraction) is unambiguous.
    if ":" in text:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except (ValueError, OverflowError):
            dt = None
        if dt is not None and dt.tzinfo is not None:
            offset = dt.utcoffset()
            if offset is None or abs(offset) > timedelta(hours=14):
                dt = None
        if dt is not None:
            if dt.tzinfo is not None:
                try:
                    dt = dt.astimezone(_IST)
                except (ValueError, OverflowError):
                    return None
            return (
                (dt.hour * 3600 + dt.minute * 60 + dt.second) * 1_000_000
                + dt.microsecond
            )
    if ":" in text:
        # "Wed Jan 10 09:30:00 IST 2024" has its year at the end.
        text = re.sub(r"(?<=[0-9a-z])\s+[0-9]{4}$", "", text, flags=re.IGNORECASE)
        zone = _ZONE_RE.search(text)
        body = text[: zone.start()] if zone else text
        clock = _LAST_CLOCK_RE.fullmatch(body)
        micros = _parse_clock_text(clock.group("clock")) if clock else None
        if micros is None or zone is None or zone.group("ist"):
            return micros
        if zone.group("offset"):
            digits = zone.group("offset").replace(":", "")
            hours = int(digits[1:3])
            mins = int(digits[3:5])
            if mins >= 60 or hours * 60 + mins > 14 * 60:
                return None
            ahead = hours * 60 + mins
            minutes = 330 - (ahead if digits[0] == "+" else -ahead)
        else:
            minutes = 330 if zone.group("utc") else 0
        return (micros + minutes * 60 * 1_000_000) % _DAY_MICROS
    # Without colons, a leading date (ISO, dotted, slashed or dashed) is split off; the rest must
    # be a whole, clearly readable time.
    rest = _DATE_PREFIX_RE.sub("", text, count=1).strip()
    if rest != text:
        return _parse_clock_text(rest)
    return _parse_clock_text(text)


def parse_trade_time_seconds(value: object) -> int | None:
    """Seconds since IST midnight of a trade time written any way; None when unreadable."""
    key = parse_trade_time_key(value)
    return None if key is None else key // 1_000_000


def natural_ref_key(value: object) -> tuple[tuple[int, object], ...]:
    """Natural order of an order/trade id (ASCII digits only, bounded); () when unusable."""
    text = str(value or "").strip()
    if not text:
        return ()
    parts: list[tuple[int, object]] = []
    pos = 0
    while pos < len(text):
        ch = text[pos]
        if "0" <= ch <= "9":
            end = pos
            while end < len(text) and "0" <= text[end] <= "9":
                end += 1
            chunk = text[pos:end]
            if len(chunk) > MAX_REF_DIGITS:
                return ()
            parts.append((0, int(chunk)))
            pos = end
        else:
            end = pos
            while end < len(text) and not ("0" <= text[end] <= "9"):
                end += 1
            parts.append((1, text[pos:end].casefold()))
            pos = end
    return tuple(parts)


def safe_row_index(detail: Mapping[str, Any] | None) -> int | None:
    detail = detail or {}
    raw = detail.get("_row_index", detail.get("row_index"))
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 <= raw <= MAX_ROW_INDEX else None
    if isinstance(raw, str):
        text = raw.strip()
        if text and text.isascii() and text.isdigit() and len(text) <= 9:
            value = int(text)
            return value if value <= MAX_ROW_INDEX else None
    return None


def _detail_order_text(detail: Mapping[str, Any] | None) -> str:
    detail = detail or {}
    relevant = [key for key in detail if str(key) not in _VOLATILE_DETAIL_KEYS]
    if not relevant:
        return ""
    extra = {str(key): detail[key] for key in relevant}
    return json.dumps(extra, sort_keys=True, separators=(",", ":"), default=str)


def event_content_order(ev: LedgerEvent) -> tuple[object, ...]:
    """Fixed content key: market-sale/depository flags, price, units, amount, fees, date, row."""
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    rank = _EVENT_CONTENT_RANK.get(ev.event_type, 9)
    if not detail or (
        len(detail) == 1 and next(iter(detail)) in _VOLATILE_DETAIL_KEYS
    ):
        flags = (0, 0)
        return (
            *flags,
            rank,
            ev.event_type,
            abs(ev.price),
            abs(ev.amount),
            -abs(ev.quantity),
            abs(ev.fees),
            "",
            ev.currency,
            "",
            "",
        )
    dep = is_depository_row(ev)
    market_sale = depository_says_market_sale(ev) if dep else is_market_sale(ev.event_type, detail)
    flags = (1 if market_sale else 0, 1 if dep else 0)
    acq = str(detail.get("original_acq_date") or detail.get("acquired_on") or "")
    desc = str(detail.get("narration") or detail.get("description") or "")
    return (
        *flags,
        rank,
        ev.event_type,
        abs(ev.price),
        abs(ev.amount),
        -abs(ev.quantity),
        abs(ev.fees),
        acq,
        ev.currency,
        desc,
        _detail_order_text(detail),
    )


def account_key_fields(acc: Account | None) -> tuple[str, str, str, int]:
    if acc is None:
        return ("", "", "", 0)
    return (str(acc.kind), str(acc.institution), str(acc.external_id), int(acc.id))


_ACQ_EVENT_TYPES = frozenset(
    {
        "BUY",
        "DIVIDEND_REINVEST",
        "SWITCH_IN",
        "SWITCH_IN_MERGER",
        "SEGREGATION",
        "SGB_ISSUE",
        "TRANSFER_IN",
        "RSU_VEST",
    }
)
_DISP_EVENT_TYPES = frozenset(
    {"SELL", "SWITCH_OUT", "SWITCH_OUT_MERGER", "REDEMPTION", "TRANSFER_OUT"}
)


def event_priority(ev: LedgerEvent) -> int:
    if ev.event_type == "OPENING_LOT":
        return 0
    if ev.event_type in _ACQ_EVENT_TYPES:
        return 1
    if ev.event_type in _DISP_EVENT_TYPES:
        return 2
    return 3


def event_source_natural_key(
    ev: LedgerEvent,
    acc: Account | None,
    *,
    date_override: date | None = None,
    rank: int | None = None,
    account_key: tuple[str, str, str, int] | None = None,
) -> tuple[object, ...]:
    """The one comparable key of an event (and of the lot it opens), same types everywhere.

    Plain lexicographic per row: date, event kind, timeness/time, order id, trade id, content
    and account. Rows without a readable trade time come before timed rows; timed rows follow
    their parsed time. No group-level decision changes a row's key.
    """
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    raw_time = detail.get("order_execution_time")
    parsed_time = parse_trade_time_key(raw_time) if raw_time else None
    time_present = 0 if parsed_time is None else 1
    time_s = parsed_time or 0
    if rank is None:
        rank = event_priority(ev)
    raw_order = detail.get("order_id")
    order_key = natural_ref_key(raw_order) if raw_order else ()
    trade_raw = detail.get("trade_id")
    if trade_raw in (None, ""):
        trade_raw = detail.get("transaction_id")
    trade_key = natural_ref_key(trade_raw) if trade_raw else ()
    if account_key is None:
        account_key = account_key_fields(acc)
    return (
        date_override or ev.trade_date,
        rank,
        time_present,
        time_s,
        order_key,
        trade_key,
        event_content_order(ev),
        account_key,
        (),
    )


def produced_lot_key(day: date, action_id: int) -> tuple[object, ...]:
    """Key of a bonus/action lot of one day: before ordinary rows of that day, in action order."""
    return (
        day,
        -1,
        0,
        0,
        (),
        (),
        _EMPTY_CONTENT,
        ("", "", "", 0),
        (int(action_id),),
    )


def default_lot_key(day: date, lot_id: int) -> tuple[object, ...]:
    return (
        day,
        0,
        0,
        0,
        (),
        (),
        _EMPTY_CONTENT,
        ("", "", "", 0),
        (int(lot_id),),
    )


def depository_row_hash(ev: LedgerEvent, acc: Account) -> str:
    return event_content_hash(ev, acc)


def depository_order_key(ev: LedgerEvent, acc: Account) -> tuple[object, ...]:
    """Content order for same-day depository rows (issue #14).

    Ordered by market-sale type, credit/debit direction, quantity, normalized narration and a
    stable hash of the row's content. Never by CSV position or `ev.id`, so row order inside a
    file and file import order do not change settlement, FIFO lots or tax.
    """
    narration = _normalize_narration(narration_of(ev.detail)).casefold()
    return (
        ev.trade_date,
        1 if depository_says_market_sale(ev) else 0,
        depository_side(ev),
        abs(ev.quantity),
        narration,
        # Keep the unsupported cost/date visible in the remainder when equally plausible rows
        # overlap, as before. These are row content, never CSV position or `ev.id`.
        not bool(ev.detail.get(COST_KNOWN_KEY)),
        not bool(ev.detail.get(ACQUIRED_ON_KEY)),
        account_order_key(acc),
        str(ev.detail.get("settlement_id") or ""),
        depository_row_hash(ev, acc),
    )


def depository_event_identity(ev: LedgerEvent, acc: Account) -> tuple[object, ...]:
    """Stable identity of a stored depository row for parent/child snapshots."""
    return (
        acc.kind,
        acc.institution,
        acc.external_id,
        ev.event_type,
        ev.trade_date.isoformat(),
        _norm_decimal_text(abs(ev.quantity)),
        ev.dedup_key,
        int(ev.occurrence_index),
        ev.source_kind,
    )


def match_live_events(
    events: Sequence[LedgerEvent],
    accounts: Mapping[int, Account],
) -> dict[int, RowMatch]:
    """Match every live depository row against live broker trades, per PAN and instrument.

    Returns a match for every live depository row in a group that has at least one broker trade;
    rows in groups with no broker trades are omitted (a depository-only holding stays ordinary).
    """
    dep_by_group: dict[tuple[str, int], list[LedgerEvent]] = defaultdict(list)
    trades_by_group: dict[tuple[str, int], list[LedgerEvent]] = defaultdict(list)
    for ev in events:
        acc = accounts.get(ev.account_id)
        if not _eligible_account(acc):
            continue
        assert acc is not None and acc.owner_pan is not None
        key = (acc.owner_pan, ev.instrument_id)
        if is_depository_row(ev):
            if abs(ev.quantity) > ZERO:
                dep_by_group[key].append(ev)
        elif ev.event_type in ("BUY", "SELL") and not ev.detail.get(DEPOSITORY_TXN_KEY):
            if abs(ev.quantity) > ZERO:
                trades_by_group[key].append(ev)

    matches: dict[int, RowMatch] = {}
    for key, dep_events in dep_by_group.items():
        trade_events = trades_by_group.get(key)
        if not trade_events:
            continue
        ordered = sorted(
            dep_events,
            key=lambda ev: depository_order_key(ev, accounts[ev.account_id]),
        )
        rows = [depository_row_of(ev, idx) for idx, ev in enumerate(ordered)]
        for m in match_settlements(rows, broker_trades_of(trade_events)):
            matches[m.row.key] = m
    return matches


@dataclass(frozen=True, slots=True)
class SettlementResult:
    """Derived live events plus the settlement matches used to make them."""

    events: list[LedgerEvent]
    remainders: dict[int, LedgerEvent]
    matches: dict[int, RowMatch] = field(default_factory=dict)


def apply_settlement(
    events: Sequence[LedgerEvent],
    accounts: Mapping[int, Account],
) -> SettlementResult:
    """Hide matched depository quantities from lot replay and make partial remainders explicit.

    A fully matched depository row is hidden (its units are the broker trade's). A partly matched
    row becomes an in-memory remainder row (never stored), carrying the source row's own cost/date
    facts (unknown for a parsed CDSL credit, or what the user entered on the source row). Everything
    else is unchanged. No rows are written.
    """
    matches = match_live_events(events, accounts)
    effective: list[LedgerEvent] = []
    remainders: dict[int, LedgerEvent] = {}
    for ev in events:
        match = matches.get(ev.id)
        if match is None:
            effective.append(ev)
            continue
        qty = abs(ev.quantity)
        settled = match.settled
        if settled <= ZERO:
            effective.append(ev)
            continue
        if settled >= qty:
            continue
        remainder = qty - settled
        detail = ev.detail
        raw_stt = detail.get("stt")
        if raw_stt is not None and raw_stt != "":
            detail = {**detail, "stt": str(Decimal(str(raw_stt)) * remainder / qty)}
        effective.append(
            replace(
                ev,
                quantity=remainder.copy_sign(ev.quantity),
                amount=ev.amount * remainder / qty,
                fees=ev.fees * remainder / qty,
                detail=detail,
            )
        )
        remainders[ev.id] = ev
    return SettlementResult(events=effective, remainders=remainders, matches=matches)


def depository_row_of(ev: LedgerEvent, order: int = 0) -> DepositoryRow:
    return DepositoryRow(
        key=ev.id,
        trade_date=ev.trade_date,
        quantity=abs(ev.quantity),
        side=depository_side(ev),
        kind=classify_narration(ev.detail),
        order=order,
    )


def broker_trades_of(events: Iterable[LedgerEvent]) -> list[BrokerTrade]:
    return [
        BrokerTrade(ev.id, ev.trade_date, abs(ev.quantity), "buy" if ev.event_type == "BUY" else "sell")
        for ev in events
        if ev.event_type in ("BUY", "SELL") and not ev.detail.get(DEPOSITORY_TXN_KEY)
    ]


# --------------------------------------------------------------------------------------
# Possible double counts left in the derived ledger (report only)
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PossibleDoubleCount:
    """Units that look counted twice: the broker's trades and a depository row for the same shares."""

    pan: str
    instrument_id: int
    instrument_name: str
    isin: str | None
    units: Decimal
    depository_event_ids: tuple[int, ...]
    depository_import_ids: tuple[int, ...]
    broker_event_ids: tuple[int, ...]
    depository_accounts: tuple[str, ...] = field(default_factory=tuple)
    broker_accounts: tuple[str, ...] = field(default_factory=tuple)
    depository_noun: str = "depository credit"


def find_possible_double_counts(ledger: Ledger) -> list[PossibleDoubleCount]:
    """Report active depository rows that broker trades could explain if not already settled.

    Read-time settlement already hides fully matched rows and marks partial remainders; what is
    left here is a surplus depository row (for example an overlapping file imported with a new
    settlement id) that a broker trade in the same PAN and instrument could also explain. Report
    only: nothing is changed.
    """
    per_key: dict[tuple[str, int], tuple[list[LedgerEvent], list[LedgerEvent]]] = defaultdict(
        lambda: ([], [])
    )
    for ev in ledger.events:
        acc = ledger.accounts.get(ev.account_id)
        if acc is None or not acc.owner_pan or acc.kind not in DEPOSITORY_ACCOUNT_KINDS:
            continue
        if acc.status == "superseded" or acc.superseded_by is not None:
            continue
        if is_depository_row(ev):
            if ev.id not in ledger.settlement_remainders:
                per_key[(acc.owner_pan, ev.instrument_id)][0].append(ev)
        elif ev.event_type in ("BUY", "SELL"):
            per_key[(acc.owner_pan, ev.instrument_id)][1].append(ev)

    found: list[PossibleDoubleCount] = []
    for (pan, inst_id), (dep_events, broker_events) in sorted(per_key.items()):
        if not dep_events or not broker_events:
            continue
        ordered = sorted(
            dep_events,
            key=lambda ev: depository_order_key(ev, ledger.accounts[ev.account_id]),
        )
        rows = [depository_row_of(ev, i) for i, ev in enumerate(ordered)]
        matches = match_settlements(rows, broker_trades_of(broker_events))
        hit = [m for m in matches if m.settled > ZERO]
        if not hit:
            continue
        dep_by_id = {ev.id: ev for ev in dep_events}
        broker_by_id = {ev.id: ev for ev in broker_events}
        inst = ledger.instruments[inst_id]
        broker_ids = sorted({ref for m in hit for a in m.allocations for ref in a.refs})
        dep_ids = sorted(m.row.key for m in hit)
        dep_sides = {depository_side(dep_by_id[i]) for i in dep_ids}
        if dep_sides == {"out"}:
            dep_noun = "depository debit"
        elif dep_sides == {"in"}:
            dep_noun = "depository credit"
        else:
            dep_noun = "depository row"
        found.append(
            PossibleDoubleCount(
                pan=pan,
                instrument_id=inst_id,
                instrument_name=inst.name,
                isin=inst.isin,
                units=sum((m.settled for m in hit), ZERO),
                depository_event_ids=tuple(dep_ids),
                depository_import_ids=tuple(
                    sorted({dep_by_id[i].import_file_id for i in dep_ids if dep_by_id[i].import_file_id is not None})
                ),
                broker_event_ids=tuple(broker_ids),
                depository_accounts=tuple(
                    sorted({_label(ledger, dep_by_id[i].account_id) for i in dep_ids})
                ),
                broker_accounts=tuple(
                    sorted({_label(ledger, broker_by_id[i].account_id) for i in broker_ids if i in broker_by_id})
                ),
                depository_noun=dep_noun,
            )
        )
    found.sort(key=lambda f: (f.instrument_name, f.pan))
    return found


def _label(ledger: Ledger, account_id: int) -> str:
    acc = ledger.accounts[account_id]
    return format_account_label(acc.institution, acc.external_id, acc.kind)
