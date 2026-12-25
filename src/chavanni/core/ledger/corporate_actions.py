"""Entering, listing, editing and deleting corporate actions, and previewing their effect (issue #25).

A corporate action (a bonus, a split, a demerger) is market-wide: it applies to every account that
held the instrument before its ex-date. This module owns the checks on what a user may enter, the
history of changes, and the preview. The effect itself is worked out by the replay in
`core/ledger/engine.py`; the preview runs that same replay on a copy of the ledger with the
action added, changed or removed, and writes nothing.

An edit never changes a row: it retires the row (`retired_reason = 'edited'`) and adds a new one
that names it in `replaces_id`. A delete retires the row (`'deleted'`). The ledger loads only
`retired_at IS NULL`, and the table's trigger stops an importer from bringing a retired action back.
See migration 003.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal, DecimalException, InvalidOperation, localcontext
from typing import Any

from chavanni.core import clock
from chavanni.core.account_labels import account_label as format_account_label
from chavanni.core.db.connect import write_tx
from chavanni.core.ledger.action_notes import share_action_statement_notes
from chavanni.core.ledger.engine import (
    BONUS_WHOLE_UNIT_KINDS,
    SHARE_CORPORATE_ACTION_KINDS,
    ledger_instrument_id,
    load_ledger,
    pending_bonus_units,
    replay_lots,
    replay_with_actions,
)
from chavanni.core.ledger.isin_history import (
    canonical_instrument_id,
    clean_isin,
    instrument_group_ids,
    link_closes_share_action_circle,
    resolve_isin_row,
    statement_blocks_link,
    stored_instrument_row_by_isin,
    valid_isin_format,
    would_close_link_circle,
)
from chavanni.core.ledger.models import (
    HUNDRED,
    ONE,
    ZERO,
    BonusEffect,
    CorporateAction,
    Ledger,
    OpenLot,
    ReplayResult,
    effective_instrument_kind,
)
from chavanni.core.tax.bonus_stripping import statement_bonus_difference_notes

# The kinds the replay applies (issue #26).
SUPPORTED_KINDS = ("SPLIT", "BONUS", "DEMERGER", "MERGER", "ISIN_CHANGE")
KIND_WORDS = {
    "SPLIT": "split",
    "BONUS": "bonus",
    "DEMERGER": "demerger",
    "MERGER": "merger",
    "ISIN_CHANGE": "ISIN change",
}
EARLIEST_DATE = date(1990, 1, 1)
# A ratio part above this is a typo in practice (the biggest real splits are 1:10 or 1:100).
MAX_RATIO_PART = Decimal(1000)
# Smallest allowed ratio part: permits real splits/consolidations (1:100 either way, 1000:1) while
# refusing inputs like 1000 / 0.0001 that would multiply units by ten million in one action.
MIN_RATIO_PART = Decimal("0.01")
MAX_RATIO_DECIMALS = 4
# A holding (credited units plus any bonus shares due) may not grow past this through a corporate
# action. 10^15 matches the 15 integer digits accepted on a manual event and stays far inside the
# digits the UI and Decimal formatting can show.
MAX_UNITS = Decimal("1000000000000000")
FRACTION_DECIMALS = 8
# A bonus of at least this many new shares per share held (2 for 1) triples the holding or more.
# Most bonuses are 1 for 1 (the holding doubles), so a bigger ratio is worth a second look.
UNUSUAL_BONUS_RATIO = Decimal(2)
# A bonus is announced before it is allotted: the allotment date may be a little ahead of today.
MAX_ALLOTMENT_LEAD_DAYS = 30
MANUAL_SOURCE = "manual"

_DATE_RE = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}\Z", re.ASCII)
_NUMBER_RE = re.compile(r"\A[+-]?[0-9]+(?:\.[0-9]+)?\Z", re.ASCII)

SOURCE_LABELS = {
    MANUAL_SOURCE: "Entered by hand",
    "nse_corporate": "From the NSE corporate actions feed",
}


class CorporateActionError(ValueError):
    """The entry is not acceptable. The message is safe to show to the user."""


class CorporateActionNotFound(LookupError):
    """No such corporate action (or instrument)."""


class CorporateActionConflict(ValueError):
    """The entry clashes with a live action that already exists."""


@dataclass(frozen=True, slots=True)
class ActionDraft:
    """A checked entry: nothing here can break the replay."""

    action_kind: str
    instrument_id: int
    ex_date: date
    allotment_date: date | None
    ratio_num: Decimal
    ratio_den: Decimal
    retained_cost_pct: Decimal | None
    # Optional record date (issue #62): the bonus-stripping limits count from it; when absent
    # the ex-date is used and the app says so.
    record_date: date | None = None
    # Resulting company of a merger or demerger, or the successor ISIN of an ISIN change (#26).
    new_instrument_id: int | None = None
    new_isin: str | None = None
    new_name: str | None = None
    save_key: str | None = None
    save_fingerprint: str | None = None


def plain(value: Decimal) -> str:
    """A Decimal as exact plain digits without trailing zeros or an exponent."""
    if value == ZERO:
        return "0"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text if text not in ("-0", "") else "0"


def _format_decimal(value: Decimal, places: int) -> str:
    """Round safely in a wide context and print plain decimal text (never raises on huge inputs)."""
    if value == ZERO:
        return "0"
    if not value.is_finite():
        return str(value)
    try:
        with localcontext() as ctx:
            ctx.prec = max(28, value.adjusted() + places + 12)
            rounded = value.quantize(Decimal(1).scaleb(-places))
        return plain(rounded)
    except (DecimalException, ValueError):
        return plain(value)


def units_text(value: Decimal) -> str:
    """Units shown with up to 4 decimal places and no trailing zeros."""
    return _format_decimal(value, 4)


def fraction_text(value: Decimal) -> str:
    """A dropped fraction, with enough places that a tiny non-zero part never reads as zero."""
    return _format_decimal(value, FRACTION_DECIMALS)


def _parse_date(text: object, field: str) -> date:
    if not isinstance(text, str) or not _DATE_RE.match(text.strip()):
        raise CorporateActionError(f"The {field} must be a date written YYYY-MM-DD.")
    try:
        return date.fromisoformat(text.strip())
    except ValueError as exc:
        raise CorporateActionError(f"The {field} is not a real date.") from exc


def _one_year_after(d: date) -> date:
    try:
        return d.replace(year=d.year + 1)
    except ValueError:
        return d.replace(year=d.year + 1, day=28)


def _parse_number(
    value: object,
    field: str,
    *,
    max_value: Decimal,
    decimals: int,
    invalid_message: str,
    negative_message: str,
    zero_message: str | None,
    too_large_message: str,
    min_value: Decimal = ZERO,
    min_message: str | None = None,
) -> Decimal:
    """One strict parser for every number a corporate action takes.

    Refuses JSON booleans, non-ASCII digits, signs other than a leading one, exponents,
    underscores, non-finite values, and too many integer or fractional digits before creating a
    Decimal (so no rounding can happen first).
    """
    if isinstance(value, bool):
        raise CorporateActionError(invalid_message)
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise CorporateActionError(invalid_message)
        text = repr(value)
    elif isinstance(value, Decimal):
        if not value.is_finite():
            raise CorporateActionError(invalid_message)
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise CorporateActionError(invalid_message)
    if not text or not text.isascii() or not _NUMBER_RE.match(text):
        raise CorporateActionError(invalid_message)
    unsigned = text.lstrip("+-")
    int_part, _dot, frac_part = unsigned.partition(".")
    if len(frac_part) > decimals:
        raise CorporateActionError(f"The {field} can have at most {decimals} decimal places.")
    int_digits = int_part.lstrip("0") or "0"
    if len(int_digits) > len(str(int(max_value))):
        raise CorporateActionError(too_large_message)
    try:
        number = Decimal(text)
    except InvalidOperation as exc:
        raise CorporateActionError(invalid_message) from exc
    if not number.is_finite():
        raise CorporateActionError(invalid_message)
    if number < ZERO:
        raise CorporateActionError(negative_message)
    if number == ZERO:
        if zero_message is not None:
            raise CorporateActionError(zero_message)
        return ZERO
    if number < min_value:
        raise CorporateActionError(
            min_message or f"The {field} cannot be less than {plain(min_value)}."
        )
    if number > max_value:
        raise CorporateActionError(too_large_message)
    return number


def _parse_ratio(value: object, field: str) -> Decimal:
    return _parse_number(
        value,
        field,
        max_value=MAX_RATIO_PART,
        decimals=MAX_RATIO_DECIMALS,
        invalid_message=f"The {field} must be a positive number such as 1 or 2.5.",
        negative_message=f"The {field} must be a positive number.",
        zero_message=f"The {field} must be more than zero.",
        too_large_message=f"The {field} cannot be more than {plain(MAX_RATIO_PART)}.",
        min_value=MIN_RATIO_PART,
        min_message=f"The {field} cannot be less than {plain(MIN_RATIO_PART)}.",
    )


def _parse_retained_cost(value: object) -> Decimal:
    message = "The retained cost percentage must be between 0 and 100."
    return _parse_number(
        value,
        "retained cost percentage",
        max_value=HUNDRED,
        decimals=MAX_RATIO_DECIMALS,
        invalid_message=message,
        negative_message=message,
        zero_message=None,
        too_large_message=message,
    )


_SHARE_ONLY_VALUES = frozenset(
    {"", "0", "0.0", "0.00", "none", "no", "nil", "share", "shares", "share only", "shares only", "share-only", "shares-only"}
)


def _refuse_non_share_consideration(value: object, field: str) -> None:
    """A merger paid only in shares: any cash or other consideration is refused."""
    if value is None:
        return
    if isinstance(value, bool):
        if value:
            raise CorporateActionError(
                "A merger paid with cash or other consideration is not supported. Only a merger "
                "paid in shares of an Indian company can be recorded."
            )
        return
    if isinstance(value, (int, float, Decimal)):
        try:
            if Decimal(str(value)) != ZERO:
                raise CorporateActionError(
                    "A merger paid with cash or other consideration is not supported. Only a "
                    "merger paid in shares of an Indian company can be recorded."
                )
        except InvalidOperation as exc:
            raise CorporateActionError(
                "A merger paid with cash or other consideration is not supported. Only a merger "
                "paid in shares of an Indian company can be recorded."
            ) from exc
        return
    text = str(value).strip().lower()
    if text not in _SHARE_ONLY_VALUES:
        raise CorporateActionError(
            "A merger paid with cash or other consideration is not supported. Only a merger paid "
            "in shares of an Indian company can be recorded."
        )


def parse_draft(
    *,
    instrument_id: int,
    action_kind: str,
    ex_date: object,
    record_date: object = None,
    allotment_date: object = None,
    ratio_num: object = "1",
    ratio_den: object = "1",
    retained_cost_pct: object = None,
    new_cost_pct: object = None,
    new_instrument_id: object = None,
    new_isin: object = None,
    new_name: object = None,
    cash_consideration: object = None,
    other_consideration: object = None,
    consideration: object = None,
) -> ActionDraft:
    """Check what a user typed; raises `CorporateActionError` with a clear message."""
    kind = str(action_kind or "").strip().upper()
    if kind not in SUPPORTED_KINDS:
        raise CorporateActionError(
            f"Unsupported corporate action kind. Use one of: {', '.join(SUPPORTED_KINDS)}."
        )
    _refuse_non_share_consideration(cash_consideration, "cash_consideration")
    _refuse_non_share_consideration(other_consideration, "other_consideration")
    _refuse_non_share_consideration(consideration, "consideration")
    today = clock.today_ist()
    ex = _parse_date(ex_date, "ex-date")
    if ex < EARLIEST_DATE:
        raise CorporateActionError(
            f"The ex-date cannot be before {EARLIEST_DATE.isoformat()}."
        )
    if ex > today:
        raise CorporateActionError("The ex-date cannot be in the future.")
    record: date | None = None
    if record_date not in (None, ""):
        record = _parse_date(record_date, "record date")
        if record < EARLIEST_DATE:
            raise CorporateActionError(
                f"The record date cannot be before {EARLIEST_DATE.isoformat()}."
            )
        if record > today + timedelta(days=MAX_ALLOTMENT_LEAD_DAYS):
            raise CorporateActionError(
                f"The record date cannot be more than {MAX_ALLOTMENT_LEAD_DAYS} days after today."
            )
        if ex > record:
            raise CorporateActionError(
                "The ex-date cannot be after the record date: in India the ex-date is the "
                "record date or the trading day before it."
            )
        if record > _one_year_after(ex) or ex > _one_year_after(record):
            raise CorporateActionError(
                "The record date cannot be more than a year from the ex-date."
            )
    allot: date | None = None
    if allotment_date not in (None, ""):
        if kind != "BONUS":
            raise CorporateActionError("An allotment date applies to a bonus only.")
        allot = _parse_date(allotment_date, "allotment date")
        if allot < ex:
            raise CorporateActionError("The allotment date cannot be before the ex-date.")
        if allot > today + timedelta(days=MAX_ALLOTMENT_LEAD_DAYS):
            raise CorporateActionError(
                f"The allotment date cannot be more than {MAX_ALLOTMENT_LEAD_DAYS} days after today."
            )
    target_id: int | None = None
    if new_instrument_id not in (None, ""):
        if kind not in ("MERGER", "DEMERGER", "ISIN_CHANGE"):
            raise CorporateActionError(
                "A new company applies to a merger, demerger or ISIN change only."
            )
        if isinstance(new_instrument_id, bool) or not isinstance(new_instrument_id, int):
            raise CorporateActionError("The new company id must be a whole number.")
        target_id = int(new_instrument_id)
    target_isin: str | None = None
    if new_isin not in (None, ""):
        if kind not in ("MERGER", "DEMERGER", "ISIN_CHANGE"):
            raise CorporateActionError(
                "A new ISIN applies to a merger, demerger or ISIN change only."
            )
        target_isin = clean_isin(new_isin)
        if target_isin is None or not valid_isin_format(target_isin):
            raise CorporateActionError(
                "The new ISIN must be 12 letters or digits (for example INE040A01034)."
            )
    target_name = None
    if new_name not in (None, ""):
        if kind not in ("MERGER", "DEMERGER"):
            raise CorporateActionError("A new company name applies to a merger or demerger only.")
        raw_name = str(new_name)
        if any(unicodedata.category(ch) in ("Cc", "Cs") for ch in raw_name):
            raise CorporateActionError(
                "The new company name can't contain control characters."
            )
        target_name = " ".join(raw_name.split()) or None
        if target_name is not None and len(target_name) > 200:
            raise CorporateActionError(
                "The new company name is too long (max 200 characters)."
            )
    if kind in ("MERGER", "DEMERGER") and target_id is None and target_isin is None and target_name:
        raise CorporateActionError(
            "The new company needs an ISIN: enter its ISIN. A name alone is not enough."
        )
    if kind == "MERGER" and target_id is None and target_isin is None:
        raise CorporateActionError(
            "A merger must name the new company: give its instrument id or ISIN."
        )
    if kind == "ISIN_CHANGE" and target_id is None and target_isin is None:
        raise CorporateActionError("An ISIN change must give the new ISIN.")
    num_name, den_name = (
        ("new shares", "old shares")
        if kind == "SPLIT"
        else ("new shares", "shares held")
    )
    if kind == "ISIN_CHANGE":
        num = ONE
        den = ONE
    else:
        num = _parse_ratio(ratio_num, num_name)
        den = _parse_ratio(ratio_den, den_name)
    if kind == "SPLIT" and num == den:
        raise CorporateActionError("A split with the same number of old and new shares changes nothing.")
    retained: Decimal | None = None
    pct_provided = retained_cost_pct not in (None, "")
    new_pct_provided = new_cost_pct not in (None, "")
    if pct_provided or new_pct_provided:
        if kind != "DEMERGER":
            raise CorporateActionError(
                "The retained cost percentage applies to a demerger only."
            )
        old_pct = _parse_retained_cost(retained_cost_pct) if pct_provided else None
        new_pct = _parse_retained_cost(new_cost_pct) if new_pct_provided else None
        if old_pct is not None and new_pct is not None and old_pct + new_pct != HUNDRED:
            raise CorporateActionError(
                "The retained and new-company cost percentages must add up to 100."
            )
        retained = old_pct if old_pct is not None else HUNDRED - (new_pct or ZERO)
        if retained < ZERO or retained > HUNDRED:
            raise CorporateActionError(
                "The retained cost percentage must be between 0 and 100."
            )
    elif kind == "DEMERGER":
        if target_id is not None or target_isin is not None:
            raise CorporateActionError(
                "A demerger that names the new company must say what share of the cost stays "
                "with the old shares (retained_cost_pct, or new_cost_pct for the new company)."
            )
        retained = HUNDRED
    if (
        kind == "DEMERGER"
        and target_id is None
        and target_isin is None
        and retained == HUNDRED
    ):
        raise CorporateActionError(
            "A demerger must name the new company or say what share of the cost goes to it. "
            "Nothing would change."
        )
    if isinstance(instrument_id, bool) or not isinstance(instrument_id, int):
        raise CorporateActionError("The instrument id must be a whole number.")
    return ActionDraft(
        kind,
        instrument_id,
        ex,
        allot,
        num,
        den,
        retained,
        record,
        target_id,
        target_isin,
        target_name,
    )


def _shares(count: Decimal) -> str:
    return "share" if count == 1 else "shares"


def describe(
    kind: str,
    num: Decimal,
    den: Decimal,
    retained_cost_pct: Decimal | None = None,
    *,
    new_label: str | None = None,
    old_isin: str | None = None,
    new_isin: str | None = None,
) -> str:
    """The action in words, the way the form words it."""
    if kind == "BONUS":
        return (
            f"Bonus: {plain(num)} new share{'' if num == 1 else 's'} for every {plain(den)} held"
        )
    if kind == "SPLIT":
        return (
            f"Split: each {plain(den)} old share{'' if den == 1 else 's'} became "
            f"{plain(num)} new share{'' if num == 1 else 's'}"
        )
    if kind == "DEMERGER":
        kept = plain(retained_cost_pct if retained_cost_pct is not None else HUNDRED)
        text = f"Demerger: {kept}% of the cost stays with the old shares"
        if new_label:
            text += (
                f"; each {plain(den)} old share{'' if den == 1 else 's'} gave "
                f"{plain(num)} share{'' if num == 1 else 's'} of {new_label}"
            )
        return text
    if kind == "MERGER":
        target = f" of {new_label}" if new_label else ""
        return (
            f"Merger: each {plain(den)} old share{'' if den == 1 else 's'} became "
            f"{plain(num)} share{'' if num == 1 else 's'}{target}"
        )
    if kind == "ISIN_CHANGE":
        if old_isin and new_isin:
            return f"ISIN change: {old_isin} became {new_isin}"
        return f"ISIN change to {new_isin or 'the new ISIN'}"
    return kind.title()


def _kind_phrase(kind: str) -> str:
    label = {
        "equity": "share",
        "etf": "ETF",
        "mutual_fund": "mutual fund",
        "sgb": "SGB",
        "epf": "EPF",
        "ppf": "PPF",
    }.get(str(kind), str(kind).replace("_", " "))
    article = "an" if label[:1].lower() in "aeiou" else "a"
    return f"{article} {label}"


def _better_company_name(current: str, other: str) -> str:
    """Keep the target's own name unless it looks like a short price-file symbol."""
    current_text = " ".join(str(current or "").split())
    other_text = " ".join(str(other or "").split())
    if not current_text:
        return other_text
    if not other_text:
        return current_text
    looks_like_symbol = (
        len(current_text.split()) == 1
        and not any(ch.islower() for ch in current_text)
        and any(ch.isalpha() for ch in current_text)
    )
    if looks_like_symbol and any(ch.islower() for ch in other_text):
        return other_text
    return current_text


def _action_root_id(conn: sqlite3.Connection, action_id: int) -> int:
    """The first version's id for an action; an edit keeps the entry order of the action."""
    current = int(action_id)
    seen: set[int] = set()
    while current not in seen:
        seen.add(current)
        row = conn.execute(
            "SELECT replaces_id FROM corporate_actions WHERE id = ?", (current,)
        ).fetchone()
        if row is None or row["replaces_id"] is None:
            return current
        current = int(row["replaces_id"])
    return current


def _link_delete_blockers(
    conn: sqlite3.Connection, link: sqlite3.Row | Mapping[str, Any]
) -> list[sqlite3.Row]:
    """Live actions entered after the link that involve a company in its linked group."""
    old_id = int(link["old_instrument_id"])
    new_id = int(link["new_instrument_id"])
    group = sorted(
        set(instrument_group_ids(conn, old_id)) | set(instrument_group_ids(conn, new_id))
    )
    link_action_id = link["action_id"]
    if link_action_id is None or not group:
        return []
    link_root = _action_root_id(conn, int(link_action_id))
    marks = ",".join("?" for _ in group)
    rows = conn.execute(
        f"""
        SELECT * FROM corporate_actions
        WHERE retired_at IS NULL
          AND action_kind IN ('SPLIT', 'BONUS', 'MERGER', 'DEMERGER')
          AND (instrument_id IN ({marks}) OR new_instrument_id IN ({marks}))
        ORDER BY id
        """,
        (*group, *group),
    ).fetchall()
    return [row for row in rows if _action_root_id(conn, int(row["id"])) > link_root]


def _link_delete_refusal(conn: sqlite3.Connection, blockers: list[sqlite3.Row]) -> str:
    parts: list[str] = []
    for row in blockers:
        draft = draft_of_row(row)
        desc = describe(
            draft.action_kind,
            draft.ratio_num,
            draft.ratio_den,
            draft.retained_cost_pct,
            new_label=draft.new_name,
        )
        parts.append(f"{desc} (#{int(row['id'])})")
    if len(parts) == 1:
        return (
            f"Cannot delete this ISIN link while {parts[0]} involves its companies. "
            "Delete that action first; it can be entered again after the link is gone."
        )
    return (
        "Cannot delete this ISIN link while these actions involve its companies: "
        f"{'; '.join(parts)}. Delete those actions first; they can be entered again after "
        "the link is gone."
    )


def _effective_kind_of_row(row: sqlite3.Row | Mapping[str, Any]) -> str:
    return effective_instrument_kind(
        kind=str(row["kind"]),
        isin=(str(row["isin"]) if row["isin"] not in (None, "") else None),
        ticker=(str(row["ticker"]) if row["ticker"] not in (None, "") else None),
        name=(str(row["name"]) if row["name"] not in (None, "") else None),
        category=(str(row["category"]) if row["category"] not in (None, "") else None),
        sub_category=(
            str(row["sub_category"]) if row["sub_category"] not in (None, "") else None
        ),
    )


_SECURITY_JOIN_KINDS = frozenset({"equity", "etf", "mutual_fund"})
_ISIN_PREFIX_CLASS = {"INE": "share", "INF": "fund"}


def instruments_same_stored_kind(
    row_a: sqlite3.Row | Mapping[str, Any], row_b: sqlite3.Row | Mapping[str, Any]
) -> bool:
    """The stored-kind half of the join check: it cannot change after saving (archive uses it).

    Importers and manual entry may store the same share, ETF or fund under any of the three
    security kinds; at save time the effective kind (the fund/ETF/share distinction) is checked
    too. The archive cannot recompute that later because names and AMFI categories change, so it
    checks only these stored kinds.
    """
    kind_a = str(row_a["kind"])
    kind_b = str(row_b["kind"])
    if kind_a == kind_b:
        return True
    return kind_a in _SECURITY_JOIN_KINDS and kind_b in _SECURITY_JOIN_KINDS


def _join_class(row: sqlite3.Row | Mapping[str, Any]) -> str:
    """Share vs fund/ETF side as it stands now, from the effective kind."""
    kind = _effective_kind_of_row(row)
    if kind == "equity":
        return "share"
    if kind in ("etf", "mutual_fund"):
        return "fund"
    return kind


def instruments_can_join(
    row_a: sqlite3.Row | Mapping[str, Any], row_b: sqlite3.Row | Mapping[str, Any]
) -> bool:
    """Whether two instruments may be joined now, at save/preview time.

    Uses the stored kind check plus the share vs fund/ETF distinction as it stands now. The
    archive checks only `instruments_same_stored_kind`, because a later name/category sync can
    change the effective kind of one side after the join was accepted and saved.
    """
    return instruments_same_stored_kind(row_a, row_b) and (
        _join_class(row_a) == _join_class(row_b)
    )


def _isin_prefix_class(isin: object) -> str | None:
    code = clean_isin(isin)
    if not code or len(code) < 3:
        return None
    return _ISIN_PREFIX_CLASS.get(code[:3])


def _instrument_isin_class(row: sqlite3.Row | Mapping[str, Any]) -> str | None:
    prefix = _isin_prefix_class(row["isin"])
    if prefix is not None:
        return prefix
    kind = _effective_kind_of_row(row)
    if kind == "equity":
        return "share"
    if kind in ("etf", "mutual_fund"):
        return "fund"
    return None


def _check_isin_prefix_join(
    source: sqlite3.Row | Mapping[str, Any],
    new_isin: object,
    *,
    action_word: str = "ISIN change",
) -> None:
    """Refuse a new ISIN whose INE/INF prefix contradicts the source instrument's side.

    A share's ISIN starts with INE and a fund/ETF ISIN with INF. Typing the other prefix is
    almost always a typo; say so instead of saving a link that contradicts the ISIN.
    """
    source_class = _instrument_isin_class(source)
    target_class = _isin_prefix_class(new_isin)
    if source_class is None or target_class is None or source_class == target_class:
        return
    old_isin = clean_isin(source["isin"]) or "(no ISIN)"
    new_code = clean_isin(new_isin) or str(new_isin)
    source_desc = "company share" if source_class == "share" else "fund or ETF"
    target_desc = "company share" if target_class == "share" else "fund or ETF"
    raise CorporateActionError(
        f"Cannot use {new_code} as the new ISIN for {old_isin} ({action_word}): {old_isin} is a "
        f"{source_desc} ISIN ({'INE...' if source_class == 'share' else 'INF...'}) while "
        f"{new_code} is a {target_desc} ISIN "
        f"({'INE...' if target_class == 'share' else 'INF...'}). They would be different kinds "
        "of instrument, and this looks like a likely typo in the new ISIN. Check the new ISIN."
    )


def _resolve_target_company(
    conn: sqlite3.Connection, draft: ActionDraft, *, ignoring_id: int | None = None
) -> ActionDraft:
    """Resolve or create the resulting company of a merger/demerger."""
    if draft.action_kind not in ("MERGER", "DEMERGER"):
        return draft
    if (
        draft.action_kind == "DEMERGER"
        and draft.new_instrument_id is None
        and draft.new_isin is None
    ):
        # Parent only: as before #26, the new holding is missing and the preview says so.
        return draft
    source = conn.execute(
        "SELECT * FROM instruments WHERE id = ?", (draft.instrument_id,)
    ).fetchone()
    if source is None:
        raise CorporateActionNotFound("Instrument not found.")
    source_kind = _effective_kind_of_row(source)
    if source_kind not in ("equity", "etf"):
        raise CorporateActionError(
            "A merger or demerger corporate action is supported for shares and ETFs only."
        )
    target_row: sqlite3.Row | None = None
    target_isin = clean_isin(draft.new_isin)
    if draft.new_instrument_id is not None:
        if draft.new_instrument_id == draft.instrument_id:
            raise CorporateActionError("The new company must be a different instrument.")
        target_row = conn.execute(
            "SELECT * FROM instruments WHERE id = ?", (draft.new_instrument_id,)
        ).fetchone()
        if target_row is None:
            raise CorporateActionNotFound("New company instrument not found.")
        if target_isin is None:
            target_isin = clean_isin(target_row["isin"])
        elif clean_isin(target_row["isin"]) != target_isin:
            raise CorporateActionError(
                "The new company instrument does not have that ISIN. Check the instrument or ISIN."
            )
    elif target_isin is not None:
        # A merger/demerger target is the surviving instrument of any ISIN link.
        target_row = resolve_isin_row(conn, target_isin)
        if target_row is not None and int(target_row["id"]) == int(source["id"]):
            raise CorporateActionError(
                "The new company cannot be the same instrument as the old one."
            )
    if target_row is not None:
        if int(target_row["id"]) == int(source["id"]):
            raise CorporateActionError("The new company must be a different instrument.")
        if not instruments_can_join(source, target_row):
            target_kind = _effective_kind_of_row(target_row)
            raise CorporateActionError(
                f"Cannot merge {_kind_phrase(source_kind)} into {_kind_phrase(target_kind)}: "
                "the two instruments are different kinds."
            )
        _check_isin_prefix_join(
            source, target_row["isin"], action_word=KIND_WORDS[draft.action_kind]
        )
        if _live_clash_for_action(
            conn,
            int(target_row["id"]),
            draft.action_kind,
            draft.ex_date,
            source_id=int(draft.instrument_id),
            ignoring_id=ignoring_id,
        ):
            raise CorporateActionConflict(
                f"A {KIND_WORDS[draft.action_kind]} with the ex-date {draft.ex_date.isoformat()} "
                "is already saved for the new company. Edit that one, or delete it first."
            )
        target_name = str(target_row["name"]).strip() or target_isin or ""
        wanted_name = (draft.new_name or "").strip()
        # An edit may rename its own new company, never another one that its ISIN now leads to.
        edited = conn.execute(
            "SELECT new_instrument_id FROM corporate_actions WHERE id = ?", (ignoring_id,)
        ).fetchone()
        own_target = edited is not None and edited["new_instrument_id"] == target_row["id"]
        if own_target and wanted_name and wanted_name != target_name:
            conn.execute(
                "UPDATE instruments SET name = ? WHERE id = ?",
                (wanted_name, int(target_row["id"])),
            )
            target_name = wanted_name
        return replace(
            draft,
            new_instrument_id=int(target_row["id"]),
            new_isin=target_isin,
            new_name=target_name,
        )
    # New company given by ISIN only: create it in the catalogue, with the old one's stored kind
    # so the same stored-kind check passes later; refuse when the ISIN prefix contradicts it.
    if target_isin is None:
        raise CorporateActionError(
            "Name the new company: give its instrument id or ISIN."
        )
    _check_isin_prefix_join(source, target_isin, action_word=KIND_WORDS[draft.action_kind])
    name = draft.new_name or target_isin
    cur = conn.execute(
        """
        INSERT INTO instruments (kind, isin, exchange, name, currency)
        VALUES (?, ?, ?, ?, 'INR')
        """,
        (str(source["kind"]), target_isin, str(source["exchange"] or "NSE"), name),
    )
    new_id = int(cur.lastrowid)
    return replace(
        draft,
        new_instrument_id=new_id,
        new_isin=target_isin,
        new_name=name,
    )


def _live_clash_for_action(
    conn: sqlite3.Connection,
    instrument_id: int,
    action_kind: str,
    ex_date: date,
    *,
    source_id: int | None = None,
    ignoring_id: int | None = None,
) -> bool:
    # A merger/demerger may repeat on the same day into the same new company from a different
    # old company, and a company may demerge into two different companies on one day. Linked
    # shares are one company. An edit ignores the action being replaced.
    target_group = set(instrument_group_ids(conn, int(instrument_id)))
    source_group = set(instrument_group_ids(conn, int(source_id))) if source_id is not None else set()
    for r in conn.execute(
        "SELECT id, instrument_id, new_instrument_id FROM corporate_actions "
        "WHERE action_kind = ? AND ex_date = ? AND retired_at IS NULL",
        (action_kind, ex_date.isoformat()),
    ):
        if ignoring_id is not None and int(r["id"]) == int(ignoring_id):
            continue
        row_src = set(instrument_group_ids(conn, int(r["instrument_id"])))
        row_new = (
            set(instrument_group_ids(conn, int(r["new_instrument_id"])))
            if r["new_instrument_id"] is not None
            else set()
        )
        if row_src & target_group:
            if not source_group or not row_new or (row_new & source_group):
                return True
        if row_new & target_group:
            # Two different old companies may merge into the same new company on one day.
            if source_group and (row_src & source_group):
                return True
        if source_group and row_src & source_group and not row_new:
            return True
    return False


def _check_isin_link(
    conn: sqlite3.Connection, draft: ActionDraft
) -> tuple[sqlite3.Row, sqlite3.Row | None, str, str]:
    """Validate an ISIN change/link and return (source row, target row or None, old isin, new isin)."""
    source = conn.execute(
        "SELECT * FROM instruments WHERE id = ?", (draft.instrument_id,)
    ).fetchone()
    if source is None:
        raise CorporateActionNotFound("Instrument not found.")
    # A source that is already the old side of an active link cannot branch to another target.
    if conn.execute(
        "SELECT 1 FROM instrument_links WHERE old_instrument_id = ? AND undone_at IS NULL",
        (int(source["id"]),),
    ).fetchone() is not None:
        raise CorporateActionError(
            "This ISIN was already linked to another instrument. Delete that link first if you "
            "want to change it."
        )
    old_isin = clean_isin(source["isin"])
    if not old_isin:
        raise CorporateActionError("This instrument has no ISIN to change.")
    new_isin = clean_isin(draft.new_isin)
    target_by_id: sqlite3.Row | None = None
    if draft.new_instrument_id is not None:
        if draft.new_instrument_id == draft.instrument_id:
            raise CorporateActionError(
                "The new instrument must be different from the old one. Enter the new ISIN to "
                "change this instrument's ISIN."
            )
        target_by_id = conn.execute(
            "SELECT * FROM instruments WHERE id = ?", (draft.new_instrument_id,)
        ).fetchone()
        if target_by_id is None:
            raise CorporateActionNotFound("New company instrument not found.")
        if new_isin is None:
            new_isin = clean_isin(target_by_id["isin"])
    if new_isin is None:
        raise CorporateActionError("An ISIN change must give the new ISIN.")
    if not valid_isin_format(new_isin):
        raise CorporateActionError(
            "The new ISIN must be 12 letters or digits (for example INE040A01034)."
        )
    if new_isin == old_isin:
        raise CorporateActionError("The new ISIN is the same as the current one.")
    if target_by_id is not None:
        current = clean_isin(target_by_id["isin"])
        if current != new_isin:
            raise CorporateActionError(
                "That instrument does not have the ISIN given. Check the instrument or ISIN."
            )
        if int(target_by_id["id"]) == int(source["id"]):
            raise CorporateActionError(
                f"Cannot link {old_isin} to {new_isin}: it belongs to the same instrument."
            )
        if would_close_link_circle(conn, int(source["id"]), int(target_by_id["id"])):
            raise CorporateActionError(
                f"Cannot link {old_isin} to {new_isin}: the links would close a circle."
            )
        if link_closes_share_action_circle(conn, int(source["id"]), int(target_by_id["id"])):
            raise CorporateActionError(
                "This ISIN link would make a circle between companies, and the app can't work "
                "this out yet. Nothing was changed."
            )
        if not instruments_can_join(source, target_by_id):
            src_kind = _effective_kind_of_row(source)
            tgt_kind = _effective_kind_of_row(target_by_id)
            raise CorporateActionError(
                f"Cannot link {old_isin} to {new_isin}: they are different kinds of instrument "
                f"({_kind_phrase(src_kind).split(' ', 1)[1]} and "
                f"{_kind_phrase(tgt_kind).split(' ', 1)[1]})."
            )
        _check_isin_prefix_join(source, new_isin)
        block = statement_blocks_link(conn, int(source["id"]), int(target_by_id["id"]))
        if block is not None:
            raise CorporateActionError(
                f"Cannot link {old_isin} to {new_isin}: {block}. These look like two different "
                "shares, not one ISIN change."
            )
        return source, target_by_id, old_isin, new_isin
    # New ISIN: find any stored row with it exactly (current or already-used old ISIN).
    target = stored_instrument_row_by_isin(conn, new_isin)
    if target is not None:
        if int(target["id"]) == int(source["id"]):
            raise CorporateActionError(
                f"Cannot link {old_isin} to {new_isin}: it belongs to the same instrument and "
                "would close a circle."
            )
        if would_close_link_circle(conn, int(source["id"]), int(target["id"])):
            raise CorporateActionError(
                f"Cannot link {old_isin} to {new_isin}: the links would close a circle."
            )
        if link_closes_share_action_circle(conn, int(source["id"]), int(target["id"])):
            raise CorporateActionError(
                "This ISIN link would make a circle between companies, and the app can't work "
                "this out yet. Nothing was changed."
            )
        if not instruments_can_join(source, target):
            src_kind = _effective_kind_of_row(source)
            tgt_kind = _effective_kind_of_row(target)
            raise CorporateActionError(
                f"Cannot link {old_isin} to {new_isin}: they are different kinds of instrument "
                f"({_kind_phrase(src_kind).split(' ', 1)[1]} and "
                f"{_kind_phrase(tgt_kind).split(' ', 1)[1]})."
            )
        _check_isin_prefix_join(source, new_isin)
        block = statement_blocks_link(conn, int(source["id"]), int(target["id"]))
        if block is not None:
            raise CorporateActionError(
                f"Cannot link {old_isin} to {new_isin}: {block}. These look like two different "
                "shares, not one ISIN change."
            )
        return source, target, old_isin, new_isin
    # A brand-new ISIN gets its own instrument row; nothing is renamed or moved.
    _check_isin_prefix_join(source, new_isin)
    return source, None, old_isin, new_isin


def _undo_link(conn: sqlite3.Connection, link: sqlite3.Row, now: str) -> None:
    """Undo a link. Nothing was moved, so marking it undone restores the exact earlier state."""
    conn.execute(
        "UPDATE instrument_links SET undone_at = ? WHERE id = ? AND undone_at IS NULL",
        (now, int(link["id"])),
    )


def require_events(
    conn: sqlite3.Connection, instrument_id: int, before_date: date | None = None
) -> None:
    """Refuse an action when the linked group has no transactions or arrived shares to apply to.

    Looks at the ledger rows and at shares that arrived through a merger/demerger on or before
    this action's date, not at today's holding: an old share fully merged away today still had
    its purchases in the ledger when a split/bonus/demerger dated before that merger is entered.
    """
    if conn.execute("SELECT 1 FROM instruments WHERE id = ?", (instrument_id,)).fetchone() is None:
        raise CorporateActionNotFound("Instrument not found.")
    group = instrument_group_ids(conn, int(instrument_id))
    marks = ",".join("?" for _ in group)
    live = conn.execute(
        f"""
        SELECT 1 FROM ledger_events e
        WHERE e.instrument_id IN ({marks}) AND e.event_type <> 'REVERSAL'
          AND NOT EXISTS (
              SELECT 1 FROM ledger_events r
              WHERE r.event_type = 'REVERSAL' AND r.related_event_id = e.id
          )
        LIMIT 1
        """,
        group,
    ).fetchone()
    if live is not None:
        return
    date_clause = ""
    date_params: list[object] = []
    if before_date is not None:
        date_clause = " AND ca.ex_date <= ?"
        date_params.append(before_date.isoformat())
    arrived = conn.execute(
        f"""
        SELECT 1 FROM corporate_actions ca
        WHERE ca.retired_at IS NULL
          AND ca.action_kind IN ('MERGER', 'DEMERGER')
          AND ca.new_instrument_id IN ({marks}){date_clause}
        LIMIT 1
        """,
        (*group, *date_params),
    ).fetchone()
    if arrived is not None:
        return
    raise CorporateActionError(
        "This instrument has no transactions, so there is nothing for the action to apply to. "
        "Add or import the purchase first."
    )

def _detail_json(draft: ActionDraft) -> str:
    detail: dict[str, str] = {}
    if draft.retained_cost_pct is not None:
        detail["retained_cost_pct"] = plain(draft.retained_cost_pct)
    if draft.new_isin:
        detail["new_isin"] = draft.new_isin
    if draft.new_name:
        detail["new_name"] = draft.new_name
    if draft.save_key and draft.save_fingerprint:
        detail["save_key"] = draft.save_key
        detail["save_fingerprint"] = draft.save_fingerprint
    return json.dumps(detail)


def _insert(
    conn: sqlite3.Connection, draft: ActionDraft, *, replaces_id: int | None, source: str
) -> int:
    return int(
        conn.execute(
            """
            INSERT INTO corporate_actions (
                instrument_id, action_kind, ex_date, record_date, allotment_date, ratio_num,
                ratio_den, detail, source, created_at, replaces_id, new_instrument_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                draft.instrument_id,
                draft.action_kind,
                draft.ex_date.isoformat(),
                draft.record_date.isoformat() if draft.record_date else None,
                draft.allotment_date.isoformat() if draft.allotment_date else None,
                plain(draft.ratio_num),
                plain(draft.ratio_den),
                _detail_json(draft),
                source,
                clock.now_utc().isoformat(),
                replaces_id,
                draft.new_instrument_id,
            ),
        ).lastrowid
    )


def _live_clash(conn: sqlite3.Connection, draft: ActionDraft, *, ignoring_id: int | None) -> bool:
    source_group = set(instrument_group_ids(conn, int(draft.instrument_id)))
    target_group = (
        set(instrument_group_ids(conn, int(draft.new_instrument_id)))
        if draft.new_instrument_id is not None
        else None
    )
    for row in conn.execute(
        "SELECT id, instrument_id, new_instrument_id FROM corporate_actions "
        "WHERE action_kind = ? AND ex_date = ? AND retired_at IS NULL",
        (draft.action_kind, draft.ex_date.isoformat()),
    ):
        if ignoring_id is not None and int(row["id"]) == int(ignoring_id):
            continue
        row_source = set(instrument_group_ids(conn, int(row["instrument_id"])))
        if not (row_source & source_group):
            continue
        row_target_raw = row["new_instrument_id"]
        if target_group is None or row_target_raw is None:
            # A demerger that doesn't name its company could be the one that does: edit it.
            return True
        row_target = set(instrument_group_ids(conn, int(row_target_raw)))
        if row_target & target_group:
            return True
    return False


def _clash_error(draft: ActionDraft) -> CorporateActionConflict:
    word = KIND_WORDS[draft.action_kind]
    return CorporateActionConflict(
        f"A {word} with the ex-date {draft.ex_date.isoformat()} is already saved for this "
        "instrument. Edit that one, or delete it first."
    )


def check_no_clash(conn: sqlite3.Connection, draft: ActionDraft, *, ignoring_id: int | None) -> None:
    """Raise `CorporateActionConflict` when saving `draft` would duplicate a live action."""
    if _live_clash(conn, draft, ignoring_id=ignoring_id):
        raise _clash_error(draft)


def bonus_date_note(ex_date: date, allotment_date: date | None) -> str:
    """Says which date a bonus's new shares are counted from."""
    if allotment_date is not None:
        return (
            f"The new shares are counted from the allotment date, {allotment_date.isoformat()}. "
            "Their holding period starts then."
        )
    return (
        f"No allotment date was entered, so the new shares are counted from the ex-date, "
        f"{ex_date.isoformat()}. Their holding period starts then; if the company credited them "
        "later, add the allotment date."
    )


def record_date_note(ex_date: date, record_date: date | None) -> str:
    """Says which date the bonus-stripping rule's three- and nine-month limits count from."""
    if record_date is not None:
        return (
            "Bonus-stripping limits count from the record date, "
            f"{record_date.isoformat()}."
        )
    return (
        "No record date was entered, so the bonus-stripping limits use the ex-date, "
        f"{ex_date.isoformat()}."
    )


def _action_from_draft(
    draft: ActionDraft, action_id: int, instrument_id: int | None = None
) -> CorporateAction:
    return CorporateAction(
        id=action_id,
        instrument_id=instrument_id if instrument_id is not None else draft.instrument_id,
        action_kind=draft.action_kind,
        ex_date=draft.ex_date,
        record_date=draft.record_date,
        ratio_num=draft.ratio_num,
        ratio_den=draft.ratio_den,
        detail=json.loads(_detail_json(draft)),
        source=MANUAL_SOURCE,
        allotment_date=draft.allotment_date,
        new_instrument_id=draft.new_instrument_id,
    )


def _replay_actions(
    ledger: Ledger,
    instrument_id: int,
    actions: list[CorporateAction],
    *,
    as_of: date | None = None,
    extra_instrument_ids: Sequence[int] = (),
) -> ReplayResult:
    """The engine's own replay of one instrument with `actions`, including statement balances again."""
    return replay_with_actions(
        ledger,
        instrument_id,
        actions,
        as_of=as_of,
        extra_instrument_ids=extra_instrument_ids,
    )


def _lots_by_account(rep: ReplayResult, instrument_id: int) -> dict[int, list[OpenLot]]:
    lots: dict[int, list[OpenLot]] = {}
    for lot in rep.open_lots:
        if lot.instrument_id == instrument_id and lot.remaining_units > ZERO:
            lots.setdefault(lot.account_id, []).append(lot)
    return lots


def _units_by_account(rep: ReplayResult) -> dict[int, Decimal]:
    """Units held and bonus units due, per account."""
    units_by_account: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for lot in rep.open_lots:
        if lot.remaining_units > ZERO:
            units_by_account[lot.account_id] += lot.remaining_units
    pending_by_account: dict[int, list[BonusEffect]] = defaultdict(list)
    for effect in rep.pending_bonus_credits:
        pending_by_account[effect.account_id].append(effect)
    for account_id, effects in pending_by_account.items():
        units_by_account[account_id] += pending_bonus_units(effects)
    return units_by_account


def _check_units_limit(before: ReplayResult, after: ReplayResult) -> None:
    """Refuse a new or changed action that would take an account above the units the app can show.

    One that does not raise an account already above the limit is fine, and a delete is never checked: a
    limit must not stop anyone from taking back a wrong action.
    """
    units_before = _units_by_account(before)
    for account_id, units in _units_by_account(after).items():
        if units > MAX_UNITS and units > units_before.get(account_id, ZERO):
            raise CorporateActionError(
                f"This action would leave {plain(units)} units in one account, more than "
                f"Chavanni can handle (at most {plain(MAX_UNITS)} units). Check the ratio."
            )


def _validate_draft_units(
    conn: sqlite3.Connection, draft: ActionDraft, replacing_id: int | None
) -> None:
    ids = [draft.instrument_id]
    if draft.new_instrument_id is not None and draft.new_instrument_id not in ids:
        ids.append(draft.new_instrument_id)
    ledger = load_ledger(conn, instrument_ids=ids)
    source_iid = ledger_instrument_id(ledger, draft.instrument_id)
    if source_iid not in ledger.instruments:
        raise CorporateActionNotFound("Instrument not found.")
    target_iid = (
        ledger_instrument_id(ledger, draft.new_instrument_id)
        if draft.new_instrument_id is not None
        else None
    )
    if (
        draft.action_kind in SHARE_CORPORATE_ACTION_KINDS
        and target_iid is not None
        and target_iid not in ledger.instruments
    ):
        raise CorporateActionNotFound("New company instrument not found.")
    saved = list(ledger.corporate_actions.get(source_iid, []))
    kept = [ca for ca in saved if ca.id != replacing_id]
    new_id = max((ca.id for ca in saved), default=0) + 1
    rep = _replay_actions(
        ledger,
        source_iid,
        kept + [_action_from_draft(draft, new_id, source_iid)],
    )
    _check_units_limit(_replay_actions(ledger, source_iid, saved), rep)


def _create_isin_action(conn: sqlite3.Connection, draft: ActionDraft) -> int:
    source, target, old_isin, new_isin = _check_isin_link(conn, draft)
    source_id = int(source["id"])
    now = clock.now_utc().isoformat()
    target_id: int
    if target is not None:
        target_id = int(target["id"])
    else:
        name = draft.new_name or str(source["name"]).strip() or new_isin
        cur = conn.execute(
            """
            INSERT INTO instruments (
                kind, isin, ticker, exchange, name, amc, category, sub_category,
                plan_type, option_type, sector, market_cap, currency, metadata
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(source["kind"]),
                new_isin,
                source["ticker"],
                str(source["exchange"] or "NSE"),
                name,
                source["amc"],
                source["category"],
                source["sub_category"],
                source["plan_type"],
                source["option_type"],
                source["sector"],
                source["market_cap"],
                str(source["currency"] or "INR"),
                str(source["metadata"] or "{}"),
            ),
        )
        target_id = int(cur.lastrowid)
        target = conn.execute(
            "SELECT * FROM instruments WHERE id = ?", (target_id,)
        ).fetchone()
    if target is not None and int(target_id) != int(source_id):
        source_name = str(source["name"]).strip()
        target_name = str(target["name"]).strip()
        better_name = _better_company_name(target_name, source_name)
        if better_name and better_name != target_name:
            conn.execute(
                "UPDATE instruments SET name = ? WHERE id = ?",
                (better_name, int(target_id)),
            )
            target = conn.execute(
                "SELECT * FROM instruments WHERE id = ?", (target_id,)
            ).fetchone()
    final = replace(
        draft,
        instrument_id=source_id,
        new_instrument_id=target_id,
        new_isin=new_isin,
        new_name=str(target["name"]).strip() if target is not None else None,
    )
    if _live_clash(conn, final, ignoring_id=None):
        raise _clash_error(final)
    # Two live actions of the same kind, source, date and target on the linked shares would both
    # apply after the link. Two different old companies merging into one company on a day stay
    # distinct (different sources), and two demergers of one share into different companies stay
    # distinct (different targets).
    group = list(dict.fromkeys(
        (*instrument_group_ids(conn, source_id), *instrument_group_ids(conn, target_id))
    ))
    group_set = set(group)
    survivor_after = canonical_instrument_id(conn, int(target_id))
    old_rows = conn.execute(
        f"SELECT id, instrument_id, action_kind, ex_date, new_instrument_id FROM corporate_actions "
        f"WHERE instrument_id IN ({','.join('?' for _ in group)}) AND retired_at IS NULL",
        group,
    ).fetchall()
    target_rows = conn.execute(
        "SELECT id, instrument_id, action_kind, ex_date, new_instrument_id FROM corporate_actions "
        "WHERE new_instrument_id IN (" + ",".join("?" for _ in group) + ") AND retired_at IS NULL",
        group,
    ).fetchall()
    rows_by_id = {int(r["id"]): r for r in [*old_rows, *target_rows]}

    def _after_link(iid: object) -> int | None:
        if iid is None:
            return None
        value = int(iid)
        if value in group_set:
            return survivor_after
        return canonical_instrument_id(conn, value)

    other_counts: dict[tuple[str, str, int | None, int | None], int] = defaultdict(int)
    for r in rows_by_id.values():
        kind_text = str(r["action_kind"])
        if kind_text == "ISIN_CHANGE":
            continue
        ex_text = str(r["ex_date"])
        new_id = r["new_instrument_id"]
        other_counts[
            (kind_text, ex_text, _after_link(r["instrument_id"]), _after_link(new_id))
        ] += 1
    for ex_text in {key[1] for key in other_counts if key[0] == "DEMERGER"}:
        _check_demerger_cost_total(conn, group, date.fromisoformat(ex_text))
    for (kind_text, ex_text, source_key, target_key), count in other_counts.items():
        if count > 1 or (
            kind_text == "DEMERGER"
            and target_key is None
            and any(key[:3] == (kind_text, ex_text, source_key) and key[3] for key in other_counts)
        ):
            raise CorporateActionConflict(
                f"Both shares have a {KIND_WORDS.get(kind_text, kind_text)} on {ex_text}; "
                "remove one before linking them."
            )
    action_id = _insert(conn, final, replaces_id=None, source=MANUAL_SOURCE)
    conn.execute(
        """
        INSERT INTO instrument_links (
            old_instrument_id, new_instrument_id, action_id, old_isin, new_isin,
            changed_on, source, created_at, undone_at, moved_rows
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, '{}')
        """,
        (
            source_id,
            target_id,
            action_id,
            old_isin,
            new_isin,
            draft.ex_date.isoformat(),
            MANUAL_SOURCE,
            now,
        ),
    )
    return action_id


def _share_action_edges(
    conn: sqlite3.Connection, *, ignoring_id: int | None = None
) -> dict[int, set[int]]:
    edges: dict[int, set[int]] = defaultdict(set)
    for r in conn.execute(
        """
        SELECT id, instrument_id, new_instrument_id FROM corporate_actions
        WHERE action_kind IN ('MERGER', 'DEMERGER')
          AND new_instrument_id IS NOT NULL AND retired_at IS NULL
        """
    ):
        if ignoring_id is not None and int(r["id"]) == int(ignoring_id):
            continue
        src = canonical_instrument_id(conn, int(r["instrument_id"]))
        dst = canonical_instrument_id(conn, int(r["new_instrument_id"]))
        edges[src].add(dst)
    return edges


def _edge_closes_circle(edges: Mapping[int, set[int]], src: int, dst: int) -> bool:
    if src == dst:
        return True
    seen: set[int] = set()
    stack = [dst]
    while stack:
        current = stack.pop()
        if current == src:
            return True
        if current in seen:
            continue
        seen.add(current)
        stack.extend(edges.get(current, ()))
    return False


def check_no_share_cycle(
    conn: sqlite3.Connection, draft: ActionDraft, *, ignoring_id: int | None = None
) -> None:
    """Refuse a merger/demerger that would make a circle between companies."""
    if draft.action_kind not in ("MERGER", "DEMERGER") or draft.new_instrument_id is None:
        return
    src = canonical_instrument_id(conn, int(draft.instrument_id))
    dst = canonical_instrument_id(conn, int(draft.new_instrument_id))
    edges = _share_action_edges(conn, ignoring_id=ignoring_id)
    if src == dst or _edge_closes_circle(edges, src, dst):
        raise CorporateActionError(
            "This merger or demerger would make a circle between companies, and the app can't "
            "work this out yet. Nothing was changed."
        )


def _check_demerger_cost_total(
    conn: sqlite3.Connection,
    instrument_ids: Iterable[int],
    ex_date: date,
    *,
    draft: ActionDraft | None = None,
    ignoring_id: int | None = None,
) -> None:
    """Refuse demergers of one share on one day that together give away more than 100% of cost.

    `instrument_ids` are the ids of the share, also of one that is about to be linked to it.
    """
    ids = {int(i) for iid in instrument_ids for i in instrument_group_ids(conn, int(iid))}
    given = [] if draft is None else [HUNDRED - (draft.retained_cost_pct or ZERO)]
    for row in conn.execute(
        "SELECT * FROM corporate_actions "
        "WHERE action_kind = 'DEMERGER' AND ex_date = ? AND retired_at IS NULL",
        (ex_date.isoformat(),),
    ):
        if row["id"] != ignoring_id and int(row["instrument_id"]) in ids:
            retained = draft_of_row(row).retained_cost_pct
            if retained is not None:
                given.append(HUNDRED - retained)
    if len(given) > 1 and sum(given, ZERO) > HUNDRED:
        raise CorporateActionError(
            "These demergers of the same share on one day give away more than 100% of its "
            "cost. Lower their cost shares; nothing was changed."
        )


def _check_demerger_draft(
    conn: sqlite3.Connection, draft: ActionDraft, *, ignoring_id: int | None
) -> None:
    if draft.action_kind == "DEMERGER" and draft.retained_cost_pct is not None:
        _check_demerger_cost_total(
            conn, [draft.instrument_id], draft.ex_date, draft=draft, ignoring_id=ignoring_id
        )


def create_action(conn: sqlite3.Connection, draft: ActionDraft) -> int:
    """Save a new action entered by hand. Never replaces a saved one."""
    if draft.action_kind != "ISIN_CHANGE":
        require_events(conn, draft.instrument_id, draft.ex_date)
    else:
        if conn.execute(
            "SELECT 1 FROM instruments WHERE id = ?", (draft.instrument_id,)
        ).fetchone() is None:
            raise CorporateActionNotFound("Instrument not found.")
    with write_tx(conn):
        if draft.action_kind == "ISIN_CHANGE":
            return _create_isin_action(conn, draft)
        resolved = _resolve_target_company(conn, draft)
        check_no_share_cycle(conn, resolved, ignoring_id=None)
        _check_demerger_draft(conn, resolved, ignoring_id=None)
        if _live_clash(conn, resolved, ignoring_id=None):
            raise _clash_error(resolved)
        _validate_draft_units(conn, resolved, None)
        return _insert(conn, resolved, replaces_id=None, source=MANUAL_SOURCE)


def _live_row(conn: sqlite3.Connection, action_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM corporate_actions WHERE id = ?", (action_id,)).fetchone()
    if row is None:
        raise CorporateActionNotFound(f"Corporate action #{action_id} not found.")
    if row["retired_at"] is not None:
        raise CorporateActionNotFound(
            f"Corporate action #{action_id} was already {row['retired_reason']}."
        )
    return row


def edit_action(conn: sqlite3.Connection, action_id: int, draft: ActionDraft) -> int:
    """Retire the saved action and add the corrected one; returns the new action's id."""
    with write_tx(conn):
        old = _live_row(conn, action_id)
        same_group = (
            int(old["instrument_id"]) == int(draft.instrument_id)
            or canonical_instrument_id(conn, int(old["instrument_id"]))
            == canonical_instrument_id(conn, int(draft.instrument_id))
        )
        if old["action_kind"] != draft.action_kind or not same_group:
            raise CorporateActionError("An action's kind and instrument cannot be changed.")
        if draft.action_kind == "ISIN_CHANGE":
            raise CorporateActionError(
                "Delete this ISIN change and add it again to change its date or ISIN."
            )
        require_events(conn, draft.instrument_id, draft.ex_date)
        resolved = _resolve_target_company(conn, draft, ignoring_id=action_id)
        check_no_share_cycle(conn, resolved, ignoring_id=action_id)
        _check_demerger_draft(conn, resolved, ignoring_id=action_id)
        if _live_clash(conn, resolved, ignoring_id=action_id):
            raise _clash_error(resolved)
        _validate_draft_units(conn, resolved, action_id)
        conn.execute(
            "UPDATE corporate_actions SET retired_at = ?, retired_reason = 'edited' WHERE id = ?",
            (clock.now_utc().isoformat(), action_id),
        )
        return _insert(conn, resolved, replaces_id=action_id, source=MANUAL_SOURCE)


def delete_action(conn: sqlite3.Connection, action_id: int) -> None:
    """Retire the action. Its row stays as history and is not replayed."""
    with write_tx(conn):
        row = _live_row(conn, action_id)
        now = clock.now_utc().isoformat()
        if row["action_kind"] == "ISIN_CHANGE":
            link = conn.execute(
                "SELECT * FROM instrument_links WHERE action_id = ? AND undone_at IS NULL "
                "ORDER BY id DESC LIMIT 1",
                (action_id,),
            ).fetchone()
            if link is not None:
                blockers = _link_delete_blockers(conn, link)
                if blockers:
                    raise CorporateActionError(_link_delete_refusal(conn, blockers))
                _undo_link(conn, link, now)
        conn.execute(
            "UPDATE corporate_actions SET retired_at = ?, retired_reason = 'deleted' WHERE id = ?",
            (now, action_id),
        )


def draft_of_row(row: sqlite3.Row | dict[str, Any]) -> ActionDraft:
    """The values of a stored action, as a draft (used to pre-fill an edit)."""
    detail = json.loads(row["detail"] or "{}")
    retained = detail.get("retained_cost_pct")
    new_id = row["new_instrument_id"] if "new_instrument_id" in row.keys() else None
    if new_id is None and detail.get("new_instrument_id") not in (None, ""):
        try:
            new_id = int(detail.get("new_instrument_id"))
        except (TypeError, ValueError):
            new_id = None
    return ActionDraft(
        action_kind=row["action_kind"],
        instrument_id=int(row["instrument_id"]),
        ex_date=date.fromisoformat(row["ex_date"]),
        allotment_date=date.fromisoformat(row["allotment_date"]) if row["allotment_date"] else None,
        ratio_num=Decimal(row["ratio_num"]),
        ratio_den=Decimal(row["ratio_den"]),
        retained_cost_pct=Decimal(str(retained)) if retained not in (None, "") else None,
        record_date=date.fromisoformat(row["record_date"]) if row["record_date"] else None,
        new_instrument_id=int(new_id) if new_id is not None else None,
        new_isin=clean_isin(detail.get("new_isin")),
        new_name=(str(detail["new_name"]).strip() if detail.get("new_name") else None),
    )


def stored_actions(
    conn: sqlite3.Connection, instrument_id: int, *, include_history: bool
) -> list[sqlite3.Row]:
    """The instrument's saved actions: live ones, newest ex-date last; with history, retired ones too."""
    where = "" if include_history else " AND retired_at IS NULL"
    group = instrument_group_ids(conn, int(instrument_id))
    if not group:
        group = (int(instrument_id),)
    marks = ",".join("?" for _ in group)
    rows = conn.execute(
        f"SELECT * FROM corporate_actions WHERE (instrument_id IN ({marks}) "
        f"OR new_instrument_id IN ({marks})){where} ORDER BY id",  # noqa: S608
        (*group, *group),
    ).fetchall()
    return sorted(rows, key=lambda r: (r["retired_at"] is not None, r["ex_date"], r["id"]))


def pending_bonus_note(effect: BonusEffect, *, whole_units: bool) -> str:
    """"100 bonus shares are due on 10 Jan 2026": entitled, not credited on the date shown.

    Until the allotment date the price has fallen for the new shares but they are not in the
    holding, so the holding looks worse than it is. Valuation is not changed; this says why.
    """
    count = effect.credited_units
    noun = ("share" if whole_units else "unit") if count == 1 else ("shares" if whole_units else "units")
    verb = "is" if count == 1 else "are"
    due = effect.credited_on
    return f"{plain(count)} bonus {noun} {verb} due on {due.day} {due:%b} {due.year}."


def bonus_effect_note(effect: BonusEffect, *, whole_units: bool) -> str | None:
    """One sentence on the fraction left out of a bonus, without inventing an amount."""
    if effect.dropped_units <= ZERO:
        return None
    if not whole_units:
        return None
    return (
        f"{fraction_text(effect.dropped_units)} of a share was left out of the "
        "new shares. The company normally pays cash for it. Chavanni does not know the amount and "
        "has not counted it."
    )


def is_whole_unit_kind(kind: str) -> bool:
    return kind in BONUS_WHOLE_UNIT_KINDS


# --------------------------------------------------------------------------------------------
# Preview
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AccountState:
    units: Decimal
    cost: Decimal | None  # None when any lot's cost is unknown
    avg_cost: Decimal | None


@dataclass(frozen=True, slots=True)
class AccountPreview:
    account_id: int
    account_label: str
    before: AccountState
    after: AccountState
    bonus: BonusEffect | None
    share_credited: Decimal | None = None
    share_fraction_dropped: Decimal | None = None
    share_fraction_note: str | None = None


@dataclass(frozen=True, slots=True)
class CompanyPreview:
    role: str  # old | new
    name: str
    isin: str | None
    units_before: Decimal
    units_after: Decimal
    avg_cost_before: Decimal | None
    avg_cost_after: Decimal | None


@dataclass(frozen=True, slots=True)
class ActionPreview:
    description: str
    accounts: list[AccountPreview]
    units_before: Decimal
    units_after: Decimal
    # "allotment_date" | "ex_date" | None (None: not a bonus)
    date_used: str | None
    date_used_note: str | None
    # Bonus-stripping record date (issue #62) and which date the rule's limits use.
    record_date: date | None
    record_date_note: str | None
    warnings: list[str]
    companies: list[CompanyPreview] = field(default_factory=list)


def _state(lots: list[OpenLot]) -> AccountState:
    units = sum((lot.remaining_units for lot in lots), ZERO)
    if units <= ZERO:
        return AccountState(ZERO, ZERO, None)
    if not all(lot.cost_known for lot in lots):
        return AccountState(units, None, None)
    cost = sum((lot.cost_with_fees for lot in lots), ZERO)
    return AccountState(units, cost, cost / units)


def _replay_one_instrument(
    ledger: Ledger, instrument_id: int, actions: list[CorporateAction]
) -> tuple[dict[int, list[OpenLot]], list[BonusEffect]]:
    rep = _replay_actions(ledger, instrument_id, actions)
    return (
        _lots_by_account(rep, instrument_id),
        [e for e in rep.corporate_action_effects if e.instrument_id == instrument_id],
    )


def effects_for_instrument(ledger: Ledger, instrument_id: int) -> list[BonusEffect]:
    """What each saved bonus did to each account, from one replay of the instrument."""
    saved = list(ledger.corporate_actions.get(instrument_id, []))
    _, effects = _replay_one_instrument(ledger, instrument_id, saved)
    return effects


def _company_stats(
    ledger: Ledger,
    rep: ReplayResult,
    instrument_id: int | None,
    *,
    pan: str | None,
) -> tuple[Decimal, Decimal, Decimal | None]:
    if instrument_id is None:
        return ZERO, ZERO, None
    lots = [
        lot
        for lot in rep.open_lots
        if lot.instrument_id == instrument_id
        and lot.remaining_units > ZERO
        and (
            pan is None
            or (
                (acc := ledger.accounts.get(lot.account_id)) is not None
                and acc.owner_pan == pan
            )
        )
    ]
    units = sum((lot.remaining_units for lot in lots), ZERO)
    if units <= ZERO:
        return ZERO, ZERO, None
    if not all(lot.cost_known for lot in lots):
        return units, ZERO, None
    cost = sum((lot.cost_with_fees for lot in lots), ZERO)
    return units, cost, (cost / units)


def _identity_from_draft(
    ledger: Ledger, iid: int, draft: ActionDraft
) -> tuple[str, str | None]:
    inst = ledger.instruments.get(iid)
    if inst is not None:
        return inst.name, inst.isin
    if iid < 0:
        return (draft.new_name or draft.new_isin or "New company"), draft.new_isin
    return (draft.new_name or draft.new_isin or "New company"), draft.new_isin


def _final_company_after_mergers(ledger: Ledger, instrument_id: int) -> int:
    """The company whose holding the instrument's shares end up in through live full mergers."""
    current = int(instrument_id)
    seen = {current}
    while True:
        mergers = [
            ca
            for ca in ledger.corporate_actions.get(current, ())
            if ca.action_kind == "MERGER" and ca.new_instrument_id is not None
        ]
        if not mergers:
            return current
        nxt = int(mergers[-1].new_instrument_id)
        if nxt in seen:
            return current
        seen.add(nxt)
        current = nxt


def preview_from_saved_change(
    conn: sqlite3.Connection,
    before_ledger: Ledger,
    after_ledger: Ledger,
    *,
    action_id: int | None,
    replaced_action_id: int | None,
    pan: str | None = None,
) -> ActionPreview:
    """Preview built from the real before/after ledgers inside a rolled-back savepoint.

    The route saves, edits or deletes the action in a transaction that is rolled back, loads the
    ledger before and after with `load_ledger`, and calls this function. Both sides therefore use
    exactly the replay that saving and reading use; no second unit calculation exists here.
    """
    is_delete = action_id is None
    row_after = (
        conn.execute("SELECT * FROM corporate_actions WHERE id = ?", (action_id,)).fetchone()
        if action_id is not None
        else None
    )
    row_before = (
        conn.execute(
            "SELECT * FROM corporate_actions WHERE id = ?", (replaced_action_id,)
        ).fetchone()
        if replaced_action_id is not None
        else None
    )
    row = row_after or row_before
    if row is None:
        raise CorporateActionNotFound("Corporate action not found.")
    draft = None if is_delete else draft_of_row(row)
    stored_source = int(row["instrument_id"])
    stored_target = (
        int(row["new_instrument_id"]) if row["new_instrument_id"] is not None else None
    )
    before_rep = replay_lots(before_ledger)
    after_rep = replay_lots(after_ledger)

    def _canon(ledger: Ledger, iid: int) -> int:
        return ledger_instrument_id(ledger, int(iid))

    def _row_identity(stored_id: int | None) -> tuple[str, str | None]:
        if stored_id is None:
            return "New company", None
        inst_row = conn.execute(
            "SELECT name, isin FROM instruments WHERE id = ?", (int(stored_id),)
        ).fetchone()
        if inst_row is not None:
            return str(inst_row["name"]), (str(inst_row["isin"]) if inst_row["isin"] else None)
        inst = after_ledger.instruments.get(_canon(after_ledger, stored_id)) or (
            before_ledger.instruments.get(_canon(before_ledger, stored_id))
        )
        if inst is not None:
            return inst.name, inst.isin
        return "New company", None

    link_row = None
    if row["action_kind"] == "ISIN_CHANGE":
        link_row = conn.execute(
            "SELECT * FROM instrument_links WHERE action_id = ? "
            "ORDER BY CASE WHEN undone_at IS NULL THEN 0 ELSE 1 END, id DESC LIMIT 1",
            (int(row["id"]),),
        ).fetchone()
    is_link = draft is not None and draft.action_kind == "ISIN_CHANGE"
    is_delete_link = is_delete and row["action_kind"] == "ISIN_CHANGE"

    # Source/target instrument ids in the before and after ledgers.
    source_before = _canon(before_ledger, stored_source)
    source_after = _canon(after_ledger, stored_source)
    target_after = (
        _canon(after_ledger, stored_target) if stored_target is not None else None
    )
    target_before = (
        _canon(before_ledger, stored_target) if stored_target is not None else None
    )
    link_old_stored = int(link_row["old_instrument_id"]) if link_row is not None else stored_source
    link_new_stored = (
        int(link_row["new_instrument_id"]) if link_row is not None else stored_target
    )
    if is_link and draft is not None and draft.new_instrument_id is not None:
        link_new_stored = int(draft.new_instrument_id)
    if link_new_stored is None:
        link_new_stored = stored_source
    if is_link:
        # Before: old company and target company are separate; after: one surviving company.
        before_old_iid = _canon(before_ledger, link_old_stored)
        before_new_iid = _canon(before_ledger, link_new_stored)
        after_survivor = _canon(after_ledger, link_new_stored)
        before_accounts_iid = before_old_iid
        after_accounts_iid = after_survivor
    elif is_delete_link:
        before_old_iid = _canon(before_ledger, link_old_stored)
        before_new_iid = _canon(before_ledger, link_new_stored)
        after_survivor = _canon(after_ledger, link_new_stored)
        before_accounts_iid = before_old_iid
        after_accounts_iid = _canon(after_ledger, link_old_stored)
    else:
        before_old_iid = source_before
        before_new_iid = target_before
        after_survivor = target_after
        before_accounts_iid = source_before
        if draft is not None and draft.action_kind == "MERGER" and target_after is not None:
            after_accounts_iid = target_after
        else:
            after_accounts_iid = source_after

    display_before_iid = before_accounts_iid
    display_after_iid = after_accounts_iid
    row_kind = str(row["action_kind"])
    if draft is not None and row_kind in ("SPLIT", "BONUS", "DEMERGER"):
        display_before_iid = _final_company_after_mergers(before_ledger, before_accounts_iid)
        display_after_iid = _final_company_after_mergers(after_ledger, after_accounts_iid)
    before_lots = _lots_by_account(before_rep, display_before_iid)
    after_lots = _lots_by_account(after_rep, display_after_iid)
    target_before_lots = (
        _lots_by_account(before_rep, before_new_iid)
        if is_link and before_new_iid is not None
        else {}
    )
    after_target_lots = (
        _lots_by_account(after_rep, after_survivor)
        if is_link and after_survivor is not None
        else {}
    )

    target_action_id = int(row["id"])
    effect_rep = before_rep if is_delete else after_rep
    bonus_effects = {
        e.account_id: e
        for e in effect_rep.corporate_action_effects
        if e.action_id == target_action_id
    }
    share_effects = {
        e.account_id: e
        for e in getattr(effect_rep, "share_action_effects", ())
        if e.action_id == target_action_id
    }
    pre_ex_lots: dict[int, list[OpenLot]] = {}
    if draft is not None and draft.ex_date > date.min and not is_delete:
        pre_ex_rep = replay_lots(
            before_ledger, as_of=draft.ex_date - timedelta(days=1)
        )
        pre_ex_lots = _lots_by_account(pre_ex_rep, before_accounts_iid)

    account_ids: set[int] = set(before_lots) | set(after_lots) | set(bonus_effects) | set(share_effects)
    if is_link:
        account_ids |= set(target_before_lots) | set(after_target_lots)
    account_ids |= set(pre_ex_lots)

    accounts: list[AccountPreview] = []
    for account_id in sorted(account_ids):
        account = after_ledger.accounts.get(account_id) or before_ledger.accounts.get(account_id)
        if account is None or (pan is not None and account.owner_pan != pan):
            continue
        bonus_eff = bonus_effects.get(account_id)
        share_eff = share_effects.get(account_id)
        fraction_note = None
        if share_eff is not None:
            fraction_note = share_eff.fraction_note
            if fraction_note is None and share_eff.dropped_units > ZERO:
                fraction_note = _fraction_note_text(
                    share_eff.dropped_units,
                    "merger" if share_eff.action_kind == "MERGER" else "demerger",
                )
        accounts.append(
            AccountPreview(
                account_id=account_id,
                account_label=format_account_label(
                    account.institution, account.external_id, account.kind
                ),
                before=_state(before_lots.get(account_id, [])),
                after=_state(after_lots.get(account_id, [])),
                bonus=bonus_eff,
                share_credited=share_eff.units_after if share_eff is not None else None,
                share_fraction_dropped=(
                    share_eff.dropped_units
                    if share_eff is not None and share_eff.dropped_units > ZERO
                    else None
                ),
                share_fraction_note=fraction_note,
            )
        )
    total_before = sum((a.before.units for a in accounts), ZERO)
    total_after = sum((a.after.units for a in accounts), ZERO)
    if is_link or is_delete_link:
        old_before_units, _oc, _oa = _company_stats(
            before_ledger, before_rep, before_old_iid, pan=pan
        )
        new_before_units, _nc, _na = _company_stats(
            before_ledger, before_rep, before_new_iid, pan=pan
        )
        survivor_after_units, _sc, _sa = _company_stats(
            after_ledger, after_rep, after_survivor, pan=pan
        )
        if is_link:
            total_before = old_before_units + new_before_units
            total_after = survivor_after_units
        else:
            total_after = _company_stats(
                after_ledger, after_rep, after_accounts_iid, pan=pan
            )[0]

    display_iid = display_after_iid
    display_inst = after_ledger.instruments.get(display_iid) or before_ledger.instruments.get(
        display_iid
    ) or before_ledger.instruments.get(before_accounts_iid)
    whole = is_whole_unit_kind(display_inst.effective_kind) if display_inst is not None else True

    warnings: list[str] = []
    date_used: str | None = None
    date_used_note: str | None = None
    preview_record_date: date | None = None
    preview_record_date_note: str | None = None
    if is_delete:
        description = "Delete the action"
        if row_kind == "DEMERGER" and stored_target is not None:
            target_name, _target_isin = _row_identity(stored_target)
            target_canon = _canon(before_ledger, stored_target)
            has_own_rows = any(
                ev.instrument_id == target_canon for ev in before_ledger.events
            )
            if has_own_rows:
                warnings.append(
                    f"Deleting this demerger removes the shares it gave in {target_name}; "
                    "the company's other shares stay."
                )
            else:
                warnings.append(
                    f"Deleting this demerger removes the new company's holding ({target_name}) "
                    "and its shares."
                )

        def _unmatched_by_key(rep: ReplayResult) -> dict[tuple[int, date, int, int], Decimal]:
            out: dict[tuple[int, date, int, int], Decimal] = defaultdict(lambda: ZERO)
            for ud in rep.unmatched_disposals:
                acc = before_ledger.accounts.get(ud.account_id) or after_ledger.accounts.get(
                    ud.account_id
                )
                if acc is None or (pan is not None and acc.owner_pan != pan):
                    continue
                out[(ud.account_id, ud.date, ud.instrument_id, ud.event_id)] += ud.units
            return out

        before_unmatched = _unmatched_by_key(before_rep)
        after_unmatched = _unmatched_by_key(after_rep)
        new_unmatched = [
            (key[1], key[2], units - before_unmatched.get(key, ZERO))
            for key, units in after_unmatched.items()
            if units > before_unmatched.get(key, ZERO)
        ]
        if new_unmatched:
            extra = sum((units for _, _, units in new_unmatched), ZERO)
            first_date = min(d for d, _, _ in new_unmatched)
            first_iid = next(i for d, i, _ in new_unmatched if d == first_date)
            un_inst = after_ledger.instruments.get(first_iid)
            noun = "share" if (un_inst is None or is_whole_unit_kind(un_inst.effective_kind)) else "unit"
            if extra != 1:
                noun += "s"
            warnings.append(
                f"Deleting this action leaves {plain(extra)} {noun} sold on "
                f"{first_date.isoformat()} with no matching purchase (an unmatched sale)."
            )
    else:
        assert draft is not None
        src_name, src_isin = _row_identity(
            link_old_stored if is_link else stored_source
        )
        new_identity_id = link_new_stored if is_link else draft.new_instrument_id
        new_name, new_isin = _row_identity(new_identity_id)
        new_label = new_name if new_identity_id is not None else (draft.new_name or draft.new_isin)
        old_isin_text = src_isin
        new_isin_text = draft.new_isin or new_isin
        description = describe(
            draft.action_kind,
            draft.ratio_num,
            draft.ratio_den,
            draft.retained_cost_pct,
            new_label=new_label,
            old_isin=old_isin_text,
            new_isin=new_isin_text,
        )
        if (
            draft.action_kind == "DEMERGER"
            and draft.new_instrument_id is None
            and not draft.new_isin
        ):
            warnings.append(
                "The new company is not named, so only the old shares' cost changes; the new "
                "holding is missing. Add the new company to create its lots."
            )
        if draft.action_kind == "ISIN_CHANGE":
            warnings.append(
                "This links the old ISIN to the new one. Old statements and imports still find "
                "this holding under its old ISIN; nothing is moved."
            )
        if draft.action_kind == "BONUS":
            date_used = "allotment_date" if draft.allotment_date else "ex_date"
            date_used_note = bonus_date_note(draft.ex_date, draft.allotment_date)
            preview_record_date = draft.record_date
            preview_record_date_note = record_date_note(draft.ex_date, draft.record_date)
            becomes = draft.ratio_den + draft.ratio_num
            if draft.ratio_num / draft.ratio_den >= UNUSUAL_BONUS_RATIO:
                with localcontext() as ctx:
                    ctx.prec = 40
                    multiple = becomes / draft.ratio_den
                warnings.append(
                    f"{plain(draft.ratio_num)} new {_shares(draft.ratio_num)} for every "
                    f"{plain(draft.ratio_den)} held: each {plain(draft.ratio_den)} "
                    f"{_shares(draft.ratio_den)} you held becomes {plain(becomes)}, "
                    f"{_format_decimal(multiple, 2)} times as many. A 1-for-1 bonus doubles "
                    "a holding, so check this is the ratio the company announced."
                )
            warnings.extend(
                statement_bonus_difference_notes(
                    after_ledger, after_rep, action_id=target_action_id, pan=pan
                )
            )
        if draft.action_kind in ("BONUS", "SPLIT", "MERGER", "DEMERGER"):
            warnings.extend(share_action_statement_notes(after_ledger, after_rep))
        if draft.action_kind == "SPLIT" and draft.ratio_num < draft.ratio_den:
            warnings.append(
                "Fewer new shares than old ones: this is a consolidation (a reverse split), "
                "so the number of shares goes down."
            )
        if draft.record_date is not None and abs((draft.record_date - draft.ex_date).days) > 30:
            warnings.append(
                "The record date and ex-date are more than 30 days apart. Check both dates: "
                "the bonus-stripping limits count from the record date."
            )
        waiting = [
            a
            for a in accounts
            if a.bonus is not None
            and a.bonus.credited_on > after_ledger.as_of
            and a.bonus.credited_units > ZERO
        ]
        for a in waiting:
            if a.bonus is not None:
                warnings.append(
                    f"{a.account_label}: {pending_bonus_note(a.bonus, whole_units=whole)} "
                    "Their value is counted from the ex-date at today's price; the units are added "
                    "on the allotment date."
                )
        visible_account_ids = {
            aid
            for aid in account_ids
            if (acc := after_ledger.accounts.get(aid) or before_ledger.accounts.get(aid)) is not None
            and (pan is None or acc.owner_pan == pan)
        }
        held_before = any(
            aid in visible_account_ids
            and any(
                lot.remaining_units > ZERO and lot.acq_date < draft.ex_date
                for lot in lots
            )
            for aid, lots in pre_ex_lots.items()
        )
        if draft.action_kind == "BONUS" and not held_before:
            held_before = any(
                e.action_id == target_action_id
                and e.account_id in visible_account_ids
                and e.units_held > ZERO
                for e in effect_rep.corporate_action_effects
            )
        if draft.action_kind in ("SPLIT", "BONUS") and accounts and not waiting and not held_before:
            warnings.append(
                "No account held units before the ex-date, so this changes nothing today."
            )
        for a in accounts:
            if (
                a.share_fraction_note
                and a.share_credited is not None
                and a.share_credited <= ZERO
            ):
                verb = "keep the whole cost" if "demerger" in a.share_fraction_note else "close with an unknown cash value"
                warnings.append(f"{a.account_label}: {a.share_fraction_note} The old shares {verb}.")
        if not accounts:
            warnings.append(
                "No account in this view holds this instrument, so there is nothing to show yet."
            )

    companies: list[CompanyPreview] = []
    if draft is not None and draft.action_kind in ("MERGER", "DEMERGER", "ISIN_CHANGE"):
        if is_link:
            old_name, old_isin = _row_identity(link_old_stored)
            new_name, new_isin2 = _row_identity(link_new_stored)
            ob_units, _obc, ob_avg = _company_stats(
                before_ledger, before_rep, before_old_iid, pan=pan
            )
            nb_units, _nbc, nb_avg = _company_stats(
                before_ledger, before_rep, before_new_iid, pan=pan
            )
            na_units, _nac, na_avg = _company_stats(
                after_ledger, after_rep, after_survivor, pan=pan
            )
            companies.append(
                CompanyPreview(
                    role="old",
                    name=old_name,
                    isin=old_isin,
                    units_before=ob_units,
                    units_after=ZERO,
                    avg_cost_before=ob_avg,
                    avg_cost_after=None,
                )
            )
            companies.append(
                CompanyPreview(
                    role="new",
                    name=new_name,
                    isin=new_isin2,
                    units_before=nb_units,
                    units_after=na_units,
                    avg_cost_before=nb_avg,
                    avg_cost_after=na_avg,
                )
            )
        else:
            src_name, src_isin = _row_identity(stored_source)
            src_before_units, _sbc, src_before_avg = _company_stats(
                before_ledger, before_rep, before_accounts_iid, pan=pan
            )
            src_after_units, _sac, src_after_avg = _company_stats(
                after_ledger, after_rep, source_after, pan=pan
            )
            companies.append(
                CompanyPreview(
                    role="old",
                    name=src_name,
                    isin=src_isin,
                    units_before=src_before_units,
                    units_after=src_after_units,
                    avg_cost_before=src_before_avg,
                    avg_cost_after=src_after_avg,
                )
            )
            if draft.new_instrument_id is not None:
                tgt_name, tgt_isin = _row_identity(draft.new_instrument_id)
                nb_units, _nbc, nb_avg = _company_stats(
                    before_ledger, before_rep, target_before, pan=pan
                )
                na_units, _nac, na_avg = _company_stats(
                    after_ledger, after_rep, target_after, pan=pan
                )
                companies.append(
                    CompanyPreview(
                        role="new",
                        name=tgt_name,
                        isin=tgt_isin,
                        units_before=nb_units,
                        units_after=na_units,
                        avg_cost_before=nb_avg,
                        avg_cost_after=na_avg,
                    )
                )
    return ActionPreview(
        description=description,
        accounts=accounts,
        units_before=total_before,
        units_after=total_after,
        date_used=date_used,
        date_used_note=date_used_note,
        record_date=preview_record_date,
        record_date_note=preview_record_date_note,
        warnings=warnings,
        companies=companies,
    )


def _fraction_note_text(dropped: Decimal, action_word: str) -> str:
    text = fraction_text(dropped)
    return (
        f"{text} of a share was left out of the {action_word}; the company normally pays cash "
        "for it. Chavanni does not know the amount and has not counted it."
    )


