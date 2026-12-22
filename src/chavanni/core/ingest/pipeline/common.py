"""Shared constants, lookup helpers and data structures for the ingestion pipeline."""

from __future__ import annotations

import dataclasses
import heapq
import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Collection, Iterator, Mapping, Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from chavanni.core.account_labels import account_label
from chavanni.core.ingest.accounts import (
    PAN_RE,
    amc_first_token,
    is_unnamed_fund_house,
)
from chavanni.core.ingest.depository import (
    DEPOSITORY_EVENT_TYPES,
    CapturedState,
    StoredSettlement,
)
from chavanni.core.ingest.models import (
    GroupSnapshot,
    ImportResult,
    ParsedAccount,
    ParsedEvent,
    ParsedInstrument,
)
from chavanni.core.ledger.isin_history import instrument_group_ids, stored_instrument_row_by_isin
from chavanni.core.ledger.quality import (
    folio_covers,
)
from chavanni.core.ledger.settlement import (
    DEPOSITORY_TXN_KEY,
)
from chavanni.core.secrets import mask_pan

MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB
VALID_CONFLICT_RESOLUTIONS = frozenset({"skip", "keep_both", "replace_existing"})
# Answers to a `question` row (an unmatched depository credit or debit, issue #14).
VALID_QUESTION_ANSWERS = frozenset({"add", "skip"})
ACQUISITION_TYPES = frozenset(
    {
        "OPENING_LOT",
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
DISPOSAL_TYPES = frozenset(
    {"SELL", "SWITCH_OUT", "SWITCH_OUT_MERGER", "REDEMPTION", "TRANSFER_OUT"}
)
ZERO_DEC = Decimal("0")


CHAVANNI_CSV_SOURCE = "chavanni_csv"
MAPPED_SOURCE = "column_mapping"


def number_repeated_rows(
    events: Sequence[ParsedEvent], account_of: Mapping[str, object]
) -> list[ParsedEvent]:
    """Count equal rows of one CSV per account they are filed under, in file order.

    The parser counts them per account block. Two blocks (with and without a PAN, or one whose PAN
    the person corrected) can end up in one account, where equal rows are still separate trades.
    """
    seen: Counter[tuple[object, str]] = Counter()
    numbered: list[ParsedEvent] = []
    for ev in events:
        key = (account_of.get(ev.account_key, ev.account_key), ev.dedup_key)
        numbered.append(dataclasses.replace(ev, occurrence_index=seen[key]))
        seen[key] += 1
    return numbered


def pan_confirmation_required(u: object) -> bool:
    """Whether a preview account still needs a PAN confirmation from the user."""
    external_id = str(getattr(u, "external_id", ""))
    detected_pan = getattr(u, "detected_pan", None)
    existing_pan = getattr(u, "existing_pan", None)
    if getattr(u, "is_secondary_joint_copy", False):
        return False
    if getattr(u, "owner_choice_required", False):
        return True
    if getattr(u, "linked_account_without_pan", False) or getattr(u, "owner_conflict", None):
        return True
    if external_id == "ZERODHA-PRIMARY" and detected_pan is None:
        return True
    if not getattr(u, "needs_confirmation", False):
        return False
    return not detected_pan and not existing_pan


def _unconfirmed_label(u: object) -> str:
    return account_label(
        getattr(u, "institution", ""), getattr(u, "external_id", ""), getattr(u, "kind", None)
    )


def pan_required_message(u: object) -> str:
    if conflict := getattr(u, "owner_conflict", None):
        return str(conflict)
    if getattr(u, "owner_choice_required", False):
        return f"Choose whose file this is: {_unconfirmed_label(u)}."
    return f"Choose a PAN for {_unconfirmed_label(u)}."


def invalid_pan_message(u: object) -> str:
    return f"Enter a valid PAN for {_unconfirmed_label(u)} (for example ABCDE1234F)."


def group_question_prompt(g: object) -> str:
    """The same plain sentence in the API refusal, CLI and Inbox for an unanswered group."""
    name = str(getattr(g, "instrument_name", ""))
    pan = getattr(g, "pan", None)
    label = f"{name} ({mask_pan(str(pan))})" if pan else name
    reason = str(getattr(g, "reason", ""))
    return f"Answer: choose Add or Skip for the unmatched depository rows of {label}: {reason}"


def commit_blockers(
    preview: object,
    *,
    pan_confirmations: Mapping[str, str] | None = None,
    account_overrides: Mapping[str, int] | None = None,
    depository_answers: Mapping[str, str] | None = None,
    conflict_resolutions: Mapping[int, str] | None = None,
) -> list[str]:
    """Everything still missing before a preview can be committed, in one list.

    Conflicts are settled by their preselected skip, so they never block a commit.
    """
    missing: list[str] = []
    overrides = account_overrides or {}
    confirmations = {
        str(k): str(v).strip().upper()
        for k, v in (pan_confirmations or {}).items()
        if str(v).strip()
    }
    for u in getattr(preview, "unconfirmed_accounts", []):
        if getattr(u, "is_secondary_joint_copy", False):
            continue
        provided = confirmations.get(u.account_key)
        if provided:
            if not PAN_RE.match(provided):
                missing.append(invalid_pan_message(u))
            continue
        in_override = u.account_key in overrides
        if in_override and not getattr(u, "linked_account_without_pan", False):
            continue
        if pan_confirmation_required(u):
            missing.append(pan_required_message(u))
    answers = {
        str(k): str(v).strip().lower()
        for k, v in (depository_answers or {}).items()
        if str(v).strip()
    }
    for g in getattr(preview, "depository_groups", []):
        if g.question_kind is None:
            continue
        if answers.get(g.group_key) not in VALID_QUESTION_ANSWERS:
            missing.append(group_question_prompt(g))
    _ = conflict_resolutions
    return missing


def _find_existing_instrument(conn: sqlite3.Connection, inst: ParsedInstrument) -> sqlite3.Row | None:
    if inst.kind == "nps":
        from chavanni.core.nps import nps_details_from_metadata

        wanted = nps_details_from_metadata(
            inst.metadata,
            ticker=inst.ticker,
            amc=inst.amc,
        )
        if wanted is not None:
            for cand in conn.execute("SELECT * FROM instruments WHERE kind = 'nps' ORDER BY id"):
                try:
                    meta = json.loads(cand["metadata"] or "{}")
                except (TypeError, ValueError):
                    meta = {}
                existing = nps_details_from_metadata(
                    meta if isinstance(meta, dict) else {},
                    ticker=cand["ticker"],
                    amc=cand["amc"],
                )
                if existing is not None and existing.tier == wanted.tier and existing.scheme_code == wanted.scheme_code:
                    return cand
        return None
    # Storage follows the ISIN the file names: an import with an old ISIN stays on the old
    # instrument even while an ISIN link makes both read as one share (issue #26).
    if inst.isin:
        row = stored_instrument_row_by_isin(conn, inst.isin)
        if row:
            return row
    if inst.amfi_code:
        row = conn.execute("SELECT * FROM instruments WHERE amfi_code = ?", (inst.amfi_code,)).fetchone()
        if row:
            return row
    if inst.ticker:
        if inst.exchange:
            # Without an ISIN, a ticker is only a safe fallback within its exchange. A same-named
            # ticker on another exchange must not silently attach trades to the wrong instrument.
            row = conn.execute(
                """
                SELECT * FROM instruments
                WHERE ticker = ? AND kind = ?
                  AND (
                    upper(trim(COALESCE(exchange, ''))) = ?
                    OR trim(COALESCE(exchange, '')) = ''
                  )
                ORDER BY
                    CASE WHEN upper(trim(COALESCE(exchange, ''))) = ? THEN 0 ELSE 1 END,
                    id
                LIMIT 1
                """,
                (
                    inst.ticker,
                    inst.kind,
                    inst.exchange.strip().upper(),
                    inst.exchange.strip().upper(),
                ),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM instruments WHERE ticker = ? AND kind = ? ORDER BY id LIMIT 1",
                (inst.ticker, inst.kind),
            ).fetchone()
        if row:
            return row
    if not inst.isin and not inst.amfi_code and not inst.ticker:
        # EPF/PPF/custom entries have no ISIN, AMFI code or ticker; the same fund is identified by
        # kind and name so two CSV files for one EPF account land in one instrument/account.
        row = conn.execute(
            "SELECT * FROM instruments WHERE kind = ? AND lower(name) = lower(?) "
            "AND isin IS NULL AND amfi_code IS NULL AND ticker IS NULL",
            (inst.kind, inst.name.strip()),
        ).fetchone()
        if row:
            return row
    return None


def _has_active_history(
    conn: sqlite3.Connection,
    account_id: int,
    instrument_id: int,
    *,
    exclude_openings_of: int | None = None,
) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM ledger_events le
        WHERE le.account_id = ? AND le.instrument_id = ?
          AND le.event_type != 'REVERSAL'
          AND (? IS NULL OR le.event_type != 'OPENING_LOT' OR le.import_file_id IS NOT ?)
          AND NOT EXISTS (
              SELECT 1 FROM ledger_events rev
              WHERE rev.event_type = 'REVERSAL' AND rev.related_event_id = le.id
          )
        LIMIT 1
        """,
        (account_id, instrument_id, exclude_openings_of, exclude_openings_of),
    ).fetchone()
    return row is not None


def _active_events_for_dedup(
    conn: sqlite3.Connection,
    source_kind: str,
    account_id: int,
    dedup_key: str,
) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT le.id, le.import_file_id, le.trade_date, le.quantity, le.amount, le.price
        FROM ledger_events le
        WHERE le.source_kind = ? AND le.account_id = ? AND le.dedup_key = ?
          AND le.event_type != 'REVERSAL'
          AND NOT EXISTS (
              SELECT 1 FROM ledger_events rev
              WHERE rev.event_type = 'REVERSAL' AND rev.related_event_id = le.id
          )
        ORDER BY le.occurrence_index ASC, le.id ASC
        """,
        (source_kind, account_id, dedup_key),
    ).fetchall()


def _active_events_for_dedup_all_sources(
    conn: sqlite3.Connection,
    account_id: int,
    dedup_key: str,
) -> list[sqlite3.Row]:
    """Active rows with this dedup key in the account, from every source kind (issue #40)."""
    return conn.execute(
        """
        SELECT le.id, le.import_file_id, le.source_kind, le.occurrence_index,
               le.trade_date, le.quantity, le.amount, le.price,
               COALESCE(f.filename, le.source_kind) AS filename
        FROM ledger_events le
        LEFT JOIN import_files f ON f.id = le.import_file_id
        WHERE le.account_id = ? AND le.dedup_key = ?
          AND le.event_type != 'REVERSAL'
          AND NOT EXISTS (
              SELECT 1 FROM ledger_events rev
              WHERE rev.event_type = 'REVERSAL' AND rev.related_event_id = le.id
          )
        ORDER BY le.occurrence_index ASC, le.id ASC
        """,
        (account_id, dedup_key),
    ).fetchall()


def _same_dedup_conflict_from_other_source(
    source_kind: str,
    ev: ParsedEvent,
    active_matches: list[sqlite3.Row],
) -> sqlite3.Row | None:
    """The active row from another source kind that fills this row's occurrence slot.

    Same-source rows are the ordinary duplicate lookup. A matching dedup key from another kind of
    file is a conflict with the ordinary skip/keep/replace choices, not a silent skip and not a
    second purchase. Occurrence numbers keep two identical trades two: two equal rows in the new
    file against one in the ledger give one conflict and one new row.
    """
    same_source = [r for r in active_matches if r["source_kind"] == source_kind]
    others = [r for r in active_matches if r["source_kind"] != source_kind]
    if not others:
        return None
    slot = int(ev.occurrence_index) - len(same_source)
    if 0 <= slot < len(others):
        return others[slot]
    return None


def _user_suppressed_events_for_dedup(
    conn: sqlite3.Connection,
    source_kind: str,
    account_id: int,
    dedup_key: str,
) -> list[sqlite3.Row]:
    """Original events edited or deleted during their import's current commit.

    Not those an undo released (`ledger_released` of the file's summary): the file's rows without
    them are what a fresh import of the remaining files would have made.
    """
    return conn.execute(
        """
        SELECT le.id, le.import_file_id FROM ledger_events le
        JOIN import_files f ON f.id = le.import_file_id
        WHERE le.source_kind = ? AND le.account_id = ? AND le.dedup_key = ?
          AND le.event_type != 'REVERSAL' AND f.status = 'committed'
          AND le.id > json_extract(f.summary, '$.ledger_id_floor')
          AND NOT EXISTS (
              SELECT 1 FROM json_each(f.summary, '$.ledger_released') j WHERE j.value = le.id
          )
          AND EXISTS (
              SELECT 1 FROM ledger_events rev
              WHERE rev.event_type = 'REVERSAL'
                AND rev.related_event_id = le.id
                AND (
                    json_extract(rev.detail, '$.user_deleted') = 1
                    OR json_extract(rev.detail, '$.user_edited') = 1
                    OR json_extract(rev.detail, '$.isin_link_id') IS NOT NULL
                )
          )
        ORDER BY le.occurrence_index ASC, le.id ASC
        """,
        (source_kind, account_id, dedup_key),
    ).fetchall()


def _user_suppressed_count_for_dedup(
    conn: sqlite3.Connection, source_kind: str, account_id: int, dedup_key: str
) -> int:
    return len(_user_suppressed_events_for_dedup(conn, source_kind, account_id, dedup_key))

def _same_day_conflicts(
    conn: sqlite3.Connection,
    account_id: int,
    instrument_id: int,
    ev: ParsedEvent,
    *,
    group_ids: Sequence[int] | None = None,
) -> list[sqlite3.Row]:
    """Active same-day rows of the same type in the account under another dedup key."""
    incoming_trade_id = str(ev.detail.get("trade_id") or "").strip()
    group = tuple(group_ids) if group_ids is not None else instrument_group_ids(conn, int(instrument_id))
    marks = ",".join("?" for _ in group)
    found = []
    for srow in conn.execute(
        f"""
        SELECT le.id, le.account_id, le.dedup_key, le.event_type, le.trade_date,
               le.quantity, le.price, le.amount, le.fees, le.currency, le.detail,
               a.institution, a.external_id
        FROM ledger_events le
        JOIN accounts a ON a.id = le.account_id
        WHERE le.account_id = ? AND le.instrument_id IN ({marks})
          AND le.trade_date = ? AND le.event_type = ?
          AND le.dedup_key != ?
          AND le.event_type != 'REVERSAL'
          AND COALESCE(json_extract(le.detail, '$.cdsl_depository_txn'), 0) = 0
          AND NOT EXISTS (
              SELECT 1 FROM ledger_events rev
              WHERE rev.event_type = 'REVERSAL' AND rev.related_event_id = le.id
          )
        ORDER BY le.id
        """,
        (account_id, *group, ev.trade_date.isoformat(), ev.event_type, ev.dedup_key),
    ):
        try:
            sdetail = json.loads(srow["detail"] or "{}")
        except json.JSONDecodeError:
            sdetail = {}
        existing_trade_id = str(sdetail.get("trade_id") or "").strip()
        if incoming_trade_id and existing_trade_id and incoming_trade_id != existing_trade_id:
            continue
        found.append(srow)
    return found


def _cross_source_conflicts(
    conn: sqlite3.Connection,
    pan: str,
    instrument_id: int,
    account_id: int | None,
    ev: ParsedEvent,
    *,
    group_ids: Sequence[int] | None = None,
) -> list[sqlite3.Row]:
    """Active rows of the PAN's other accounts within two days with the same units and amount.

    Nearest day first: which of two candidates comes first must not depend on which of them an
    earlier undo appended later.
    """
    target_types = ACQUISITION_TYPES if ev.event_type in ACQUISITION_TYPES else DISPOSAL_TYPES
    if ev.event_type not in ACQUISITION_TYPES and ev.event_type not in DISPOSAL_TYPES:
        return []
    ev_detail = getattr(ev, "detail", None) or {}
    if isinstance(ev_detail, Mapping) and _is_opening_only(ev_detail):
        # A statement balance is a fact for its date; replay works out what it adds. It is never
        # a possible copy of a purchase.
        return []
    placeholders = ",".join("?" for _ in target_types)
    group = tuple(group_ids) if group_ids is not None else instrument_group_ids(conn, int(instrument_id))
    group_marks = ",".join("?" for _ in group)
    try:
        low_date = (ev.trade_date - timedelta(days=2)).isoformat()
    except OverflowError:
        low_date = date.min.isoformat()
    try:
        high_date = (ev.trade_date + timedelta(days=2)).isoformat()
    except OverflowError:
        high_date = date.max.isoformat()
    params: list[object] = [
        pan,
        *group,
        low_date,
        high_date,
        *sorted(target_types),
    ]
    if account_id is not None:
        params.append(account_id)
    params.append(ev.trade_date.isoformat())
    found = []
    for crow in conn.execute(
        f"""
        SELECT le.id, le.account_id, le.dedup_key, le.trade_date, le.event_type, le.quantity,
               le.price, le.amount, le.fees, le.currency, le.detail,
               a.institution, a.external_id,
               json_extract(le.detail, '$.cdsl_depository_txn') AS depository_txn
        FROM ledger_events le
        JOIN accounts a ON a.id = le.account_id
        WHERE a.owner_pan = ? AND a.status = 'active'
          AND le.instrument_id IN ({group_marks})
          AND le.trade_date BETWEEN ? AND ?
          AND le.event_type IN ({placeholders})
          {"AND le.account_id != ?" if account_id is not None else ""}
          AND NOT EXISTS (
              SELECT 1 FROM ledger_events rev
              WHERE rev.event_type = 'REVERSAL' AND rev.related_event_id = le.id
          )
        ORDER BY ABS(julianday(le.trade_date) - julianday(?)), le.id
        """,
        tuple(params),
    ):
        if crow["depository_txn"]:
            continue  # settled by the depository rule, not a row-by-row conflict
        if _is_opening_only(_detail_dict(crow["detail"])):
            continue  # statement balances are never copies of purchases
        if abs(Decimal(crow["quantity"])) != abs(ev.quantity):
            continue
        camt = abs(Decimal(crow["amount"]))
        if abs(camt - abs(ev.amount)) <= Decimal("1.00") or camt == 0 or ev.amount == 0:
            found.append(crow)
    return found


def _conflict_row_stable_key(row: sqlite3.Row) -> tuple[object, ...]:
    """A database-order independent tie key for one stored ledger row."""
    keys = set(row.keys())

    def text(name: str) -> str:
        if name not in keys:
            return ""
        value = row[name]
        return "" if value is None else str(value)

    return (
        text("trade_date"),
        text("event_type"),
        text("institution"),
        text("external_id"),
        text("quantity"),
        text("price"),
        text("amount"),
        text("fees"),
        text("currency"),
        text("detail"),
        int(row["id"]),
    )


def _best_conflict_assignment(
    entries: Sequence[tuple[int, ParsedEvent, Sequence[sqlite3.Row], Sequence[sqlite3.Row]]],
    reserved_ids: Collection[int],
) -> dict[int, tuple[sqlite3.Row, bool]]:
    """Assign each file row at most one stored row, and each stored row at most one file row.

    Rows compete only through the candidate lists already found for the same fund/share, units
    and type. Maximises the number of matched file rows, then prefers same-date and nearest-date
    matches (and an own-account match on a tie), with stable content tie-breaking. Never depends
    on file row order or database id order except for truly identical stored rows.

    Equal rows are solved together as capacities between groups, so a month of equal daily rows
    is a small network instead of one shortest-path search per row. Groups contain only rows whose
    edges have identical costs and candidate relations; the general grouped min-cost flow gives
    the same matching (and the same deterministic row pairing) as solving every row separately.
    """
    reserved = {int(i) for i in reserved_ids}
    if not entries:
        return {}

    right_meta: dict[int, tuple] = {}
    right_rows: dict[int, sqlite3.Row] = {}

    def right_info(row: sqlite3.Row) -> tuple[int, tuple]:
        sid = int(row["id"])
        meta = right_meta.get(sid)
        if meta is not None:
            return sid, meta
        keys = set(row.keys())

        def text(name: str) -> str:
            if name not in keys:
                return ""
            value = row[name]
            return "" if value is None else str(value)

        date_text = text("trade_date")
        has_date = "trade_date" in keys
        day = None
        if has_date:
            try:
                day = date.fromisoformat(date_text)
            except ValueError:
                day = None
        try:
            qty_abs: Decimal | None = abs(Decimal(text("quantity")))
        except Exception:  # noqa: BLE001
            qty_abs = None
        detail_raw = text("detail")
        try:
            detail = json.loads(detail_raw or "{}")
        except (TypeError, ValueError):
            detail = {}
        trade_id = (
            str(detail.get("trade_id") or "").strip() if isinstance(detail, dict) else ""
        )
        stable = _conflict_row_stable_key(row)
        meta = (
            text("event_type"),
            day,
            has_date,
            qty_abs,
            trade_id,
            stable,
        )
        right_meta[sid] = meta
        right_rows[sid] = row
        return sid, meta

    def left_key_of(row_idx: int, ev: ParsedEvent) -> tuple[object, ...]:
        try:
            detail_text = json.dumps(
                ev.detail, sort_keys=True, separators=(",", ":"), default=str
            )
        except (TypeError, ValueError):
            detail_text = str(ev.detail)
        return (
            ev.trade_date.isoformat(),
            ev.event_type,
            str(ev.quantity),
            str(ev.amount),
            str(ev.price),
            str(ev.fees),
            ev.currency,
            ev.dedup_key,
            ev.occurrence_index,
            ev.account_key,
            detail_text,
            row_idx,
        )

    # Very small inputs keep one node per row, which is exactly the old solver's node order and
    # path choices. Larger inputs group identical rows and solve capacities, which is much faster
    # for many equal rows while giving the same optimal matching.
    group_rows = len(entries) > 64
    # Group identical file rows before touching their candidate lists. Preview caches each
    # candidate list by row signature, so equal rows share the same list objects.
    groups_map: dict[tuple[object, ...], dict[str, object]] = {}
    for row_idx, ev, own_rows, other_rows in entries:
        if not own_rows and not other_rows:
            continue
        trade_id = str((ev.detail or {}).get("trade_id") or "").strip()
        group_key = (
            ev.trade_date,
            ev.event_type,
            abs(ev.quantity),
            trade_id,
            id(own_rows) if own_rows else 0,
            id(other_rows) if other_rows else 0,
            row_idx if not group_rows else 0,
        )
        rec = groups_map.get(group_key)
        if rec is None:
            rec = {
                "own": own_rows,
                "other": other_rows,
                "items": [],
                "key": group_key,
            }
            groups_map[group_key] = rec
        rec["items"].append((row_idx, ev, left_key_of(row_idx, ev)))

    active_groups: list[dict[str, object]] = []
    total_edges = 0
    for rec in groups_map.values():
        items = rec["items"]
        ev = items[0][1]  # type: ignore[index]
        own_rows = rec["own"]
        other_rows = rec["other"]
        found: dict[int, tuple[sqlite3.Row, bool, int, tuple[int, int, int, int, int]]] = {}
        left_tid = str((ev.detail or {}).get("trade_id") or "").strip()
        for own_flag, rows in ((True, own_rows), (False, other_rows)):
            for row in rows:  # type: ignore[union-attr]
                sid, meta = right_info(row)
                if sid in reserved:
                    continue
                right_type, day, has_date, qty_abs, right_tid, stable = meta
                if has_date:
                    dist = abs((day - ev.trade_date).days) if day is not None else 3
                else:
                    dist = 0 if own_flag else 3
                current = found.get(sid)
                if current is not None:
                    cur_row, cur_own, cur_dist, _cur_attr = current
                    if not (dist, not own_flag, stable) < (
                        cur_dist,
                        not cur_own,
                        right_meta[sid][5],
                    ):
                        continue
                source_rank = 0 if own_flag else 1
                units_rank = 0 if qty_abs is None or qty_abs == abs(ev.quantity) else 1
                type_rank = 0 if right_type == ev.event_type else 1
                trade_rank = 0 if (left_tid and right_tid and left_tid == right_tid) else 1
                found[sid] = (
                    row,
                    own_flag,
                    dist,
                    (dist, source_rank, units_rank, type_rank, trade_rank),
                )
        if not found:
            continue
        count = len(items)  # type: ignore[arg-type]
        total_edges += len(found) * count
        min_left_key = min(item[2] for item in items)  # type: ignore[union-attr]
        active_groups.append(
            {
                "items": items,
                "found": found,
                "count": count,
                "min_left_key": min_left_key,
            }
        )
    if not active_groups:
        return {}
    active_groups.sort(key=lambda rec: rec["min_left_key"])  # type: ignore[arg-type,return-value]
    for lg_idx, rec in enumerate(active_groups):
        rec["index"] = lg_idx

    # Group stored rows that have identical candidate relations and edge costs to every file
    # group. Different ids/details can share a group; the stable key is used when pairing back.
    right_incidence: dict[int, list[tuple[int, tuple[int, int, int, int, int]]]] = defaultdict(list)
    for rec in active_groups:
        lg_idx = rec["index"]
        for sid, (_row, _own, _dist, attr) in rec["found"].items():  # type: ignore[union-attr]
            right_incidence[sid].append((lg_idx, attr))
    right_groups: list[dict[str, object]] = []
    if group_rows:
        right_groups_map: dict[tuple[object, ...], list[int]] = {}
        for sid, inc in right_incidence.items():
            inc.sort(key=lambda pair: pair[0])
            signature = tuple(inc)
            meta = right_meta[sid]
            rkey = (signature, meta[5][:9])
            right_groups_map.setdefault(rkey, []).append(sid)
        for sids in right_groups_map.values():
            sids.sort(key=lambda sid: right_meta[sid][5])
            right_groups.append(
                {
                    "sids": sids,
                    "count": len(sids),
                    "min_stable": min(right_meta[sid][5] for sid in sids),
                }
            )
    else:
        for sid in right_incidence:
            right_groups.append(
                {
                    "sids": [sid],
                    "count": 1,
                    "min_stable": right_meta[sid][5],
                }
            )
    right_groups.sort(key=lambda rec: rec["min_stable"])  # type: ignore[arg-type,return-value]
    for rg_idx, rec in enumerate(right_groups):
        rec["index"] = rg_idx
    sid_to_rg = {
        sid: int(rec["index"]) for rec in right_groups for sid in rec["sids"]  # type: ignore[union-attr]
    }

    tie_base = max(1, 15 * max(1, total_edges) + 1)
    card_base = max(1, (2 * max(1, total_edges) * tie_base) + 1)

    edges_by_left: dict[int, list[tuple[int, int, tuple[object, ...], bool]]] = {}
    left_neighbors: dict[int, set[int]] = defaultdict(set)
    right_neighbors: dict[int, set[int]] = defaultdict(set)
    for rec in active_groups:
        lg_idx = int(rec["index"])
        by_rg: dict[int, tuple[tuple[int, int, int, int, int], bool]] = {}
        for sid, (_row, own, _dist, attr) in rec["found"].items():  # type: ignore[union-attr]
            rg_idx = sid_to_rg[sid]
            prev_edge = by_rg.get(rg_idx)
            if prev_edge is None:
                by_rg[rg_idx] = (attr, own)
        edges: list[tuple[int, int, tuple[object, ...], bool]] = []
        for rg_idx, (attr, own) in by_rg.items():
            dist, source_rank, units_rank, type_rank, trade_rank = attr
            tie = (
                (((source_rank * 2 + units_rank) * 2 + type_rank) * 2) + trade_rank
            )
            same_date_cost = 0 if dist == 0 else card_base
            cost = same_date_cost + dist * tie_base + tie
            priority = (dist, right_groups[rg_idx]["min_stable"])
            edges.append((rg_idx, cost, priority, own))
            left_neighbors[lg_idx].add(rg_idx)
            right_neighbors[rg_idx].add(lg_idx)
        edges.sort(key=lambda item: (item[2], item[0]))
        edges_by_left[lg_idx] = edges

    # Components keep each flow graph small.
    adjacency: dict[tuple[str, int], set[tuple[str, int]]] = {}
    for lg_idx, rgs in left_neighbors.items():
        node = ("l", lg_idx)
        adjacency.setdefault(node, set())
        for rg_idx in rgs:
            rnode = ("r", rg_idx)
            adjacency[node].add(rnode)
            adjacency.setdefault(rnode, set()).add(node)
    seen: set[tuple[str, int]] = set()
    result: dict[int, tuple[sqlite3.Row, bool]] = {}
    for start in sorted(adjacency, key=lambda node: (node[0], node[1])):
        if start in seen:
            continue
        stack = [start]
        comp: list[tuple[str, int]] = []
        seen.add(start)
        while stack:
            node = stack.pop()
            comp.append(node)
            for nxt in adjacency[node]:
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        comp_left = sorted(n[1] for n in comp if n[0] == "l")
        comp_right = sorted(n[1] for n in comp if n[0] == "r")
        if not comp_left or not comp_right:
            continue
        left_pos = {lg: i + 1 for i, lg in enumerate(comp_left)}
        right_pos = {rg: len(comp_left) + i + 1 for i, rg in enumerate(comp_right)}
        node_count = len(comp_left) + len(comp_right) + 2
        source, sink = 0, node_count - 1
        graph: list[list[list[int]]] = [[] for _ in range(node_count)]

        def add_edge(
            u: int, v: int, cap: int, cost: int, _graph=graph
        ) -> list[int]:
            forward = [v, len(_graph[v]), cap, cost]
            backward = [u, len(_graph[u]), 0, -cost]
            _graph[u].append(forward)
            _graph[v].append(backward)
            return forward

        for lg in comp_left:
            add_edge(source, left_pos[lg], int(active_groups[lg]["count"]), 0)
        for rg in comp_right:
            add_edge(right_pos[rg], sink, int(right_groups[rg]["count"]), 0)
        edge_refs: list[tuple[int, int, int, list[int], bool]] = []
        for lg in comp_left:
            for rg_idx, cost, _priority, own in edges_by_left[lg]:
                if rg_idx not in right_pos:
                    continue
                cap = min(
                    int(active_groups[lg]["count"]), int(right_groups[rg_idx]["count"])
                )
                edge = add_edge(left_pos[lg], right_pos[rg_idx], cap, cost)
                edge_refs.append((lg, rg_idx, cap, edge, own))
        potential = [0] * node_count
        inf = 10**18
        while True:
            dist_arr = [inf] * node_count
            prev_node = [-1] * node_count
            prev_edge: list[list[int] | None] = [None] * node_count
            dist_arr[source] = 0
            heap: list[tuple[int, int]] = [(0, source)]
            while heap:
                d, u = heapq.heappop(heap)
                if d != dist_arr[u]:
                    continue
                for edge in graph[u]:
                    v, _rev, cap, cost = edge
                    if cap <= 0:
                        continue
                    nd = d + cost + potential[u] - potential[v]
                    if nd < dist_arr[v]:
                        dist_arr[v] = nd
                        prev_node[v] = u
                        prev_edge[v] = edge
                        heapq.heappush(heap, (nd, v))
            if dist_arr[sink] >= inf:
                break
            for i in range(node_count):
                if dist_arr[i] < inf:
                    potential[i] += dist_arr[i]
            if not group_rows:
                aug = inf
                v = sink
                while v != source:
                    edge = prev_edge[v]
                    assert edge is not None
                    if edge[2] < aug:
                        aug = edge[2]
                    v = prev_node[v]
                v = sink
                while v != source:
                    u = prev_node[v]
                    edge = prev_edge[v]
                    assert edge is not None
                    edge[2] -= aug
                    graph[v][edge[1]][2] += aug
                    v = u
                continue
            # Grouped networks send a blocking flow through every zero-reduced-cost shortest
            # path of this distance level before running Dijkstra again.
            while True:
                level = [-1] * node_count
                level[source] = 0
                queue = [source]
                for u in queue:
                    for edge in graph[u]:
                        v = edge[0]
                        if (
                            edge[2] > 0
                            and level[v] < 0
                            and edge[3] + potential[u] - potential[v] == 0
                        ):
                            level[v] = level[u] + 1
                            queue.append(v)
                if level[sink] < 0:
                    break
                it = [0] * node_count
                while True:
                    nodes = [source]
                    path: list[list[int]] = []
                    pushed = 0
                    while nodes:
                        u = nodes[-1]
                        if u == sink:
                            aug = inf
                            for edge in path:
                                if edge[2] < aug:
                                    aug = edge[2]
                            for edge in path:
                                edge[2] -= aug
                                graph[edge[0]][edge[1]][2] += aug
                            pushed = aug
                            break
                        advanced = False
                        while it[u] < len(graph[u]):
                            edge = graph[u][it[u]]
                            v = edge[0]
                            if (
                                edge[2] > 0
                                and level[v] == level[u] + 1
                                and edge[3] + potential[u] - potential[v] == 0
                            ):
                                path.append(edge)
                                nodes.append(v)
                                advanced = True
                                break
                            it[u] += 1
                        if advanced:
                            continue
                        nodes.pop()
                        if nodes:
                            path.pop()
                            it[nodes[-1]] += 1
                    if pushed == 0:
                        break

        flow: dict[int, dict[int, int]] = defaultdict(dict)
        edge_own: dict[tuple[int, int], bool] = {}
        for lg, rg_idx, orig_cap, edge, own in edge_refs:
            used = orig_cap - edge[2]
            if used > 0:
                flow[lg][rg_idx] = used
                edge_own[(lg, rg_idx)] = own
        # Which actual rows are matched: within identical groups the lexicographically first
        # rows in the old solver's order (left rows by left_key, right rows by stable key).
        # Pair each group's matched left rows with its right-group flow units in edge-cost order,
        # then give each right group's rows, by stable key, to its cheapest / earliest consumers.
        cost_by_edge: dict[tuple[int, int], int] = {}
        for lg in comp_left:
            for rg_idx, cost, _priority, _own in edges_by_left[lg]:
                cost_by_edge[(lg, rg_idx)] = cost
        consumers: dict[int, list[tuple[int, tuple[object, ...], tuple[object, ...], int, bool]]] = defaultdict(list)
        for lg in comp_left:
            rec = active_groups[lg]
            total_used = sum(flow.get(lg, {}).values())
            if total_used <= 0:
                continue
            items = sorted(rec["items"], key=lambda item: item[2])  # type: ignore[arg-type,index]
            units: list[tuple[int, int, bool]] = []
            for rg_idx, used in flow[lg].items():
                cost = cost_by_edge[(lg, rg_idx)]
                own = edge_own[(lg, rg_idx)]
                for _ in range(used):
                    units.append((rg_idx, cost, own))
            units.sort(
                key=lambda unit: (
                    unit[1],
                    right_groups[unit[0]]["min_stable"],  # type: ignore[index]
                    unit[0],
                )
            )
            for (row_idx, _ev, lkey), (rg_idx, cost, own) in zip(
                items[:total_used], units, strict=True
            ):
                consumers[rg_idx].append(
                    (lg, lkey, (row_idx, cost, own), cost, own)
                )
        # Re-sort each right group's consumers and assign its sorted row ids.
        for rg_idx, pairs in consumers.items():
            sids = list(right_groups[rg_idx]["sids"])  # type: ignore[arg-type]
            pairs.sort(key=lambda p: (p[3], p[1], p[0]))
            for sid, (_lg, _lkey, (row_idx, _cost, own), _c2, _own2) in zip(
                sids, pairs, strict=False
            ):
                result[row_idx] = (right_rows[sid], own)
    return result


def _covering_folio_duplicates(
    conn: sqlite3.Connection,
    pan: str,
    instrument_id: int,
    incoming: ParsedAccount,
    ev: ParsedEvent,
    existing_account_id: int | None = None,
    *,
    group_ids: Sequence[int] | None = None,
) -> list[sqlite3.Row]:
    """Active rows of covering folios that are the same transaction as `ev`.

    A folio number without a suffix and its suffixed folios are separate accounts at import; a
    transaction that appears once under the short number and once under its full number is the
    same transaction.
    """
    if incoming.kind != "mf_folio" or _is_opening_only(ev.detail):
        return []
    incoming_generic = is_unnamed_fund_house(incoming.institution)
    incoming_amc = amc_first_token(incoming.institution)
    found: list[sqlite3.Row] = []
    group = tuple(group_ids) if group_ids is not None else instrument_group_ids(conn, int(instrument_id))
    group_marks = ",".join("?" for _ in group)
    for crow in conn.execute(
        f"""
        SELECT le.id, le.account_id, le.quantity, le.amount, le.detail,
               a.institution, a.external_id
        FROM ledger_events le
        JOIN accounts a ON a.id = le.account_id
        WHERE a.owner_pan = ? AND a.status = 'active' AND a.kind = 'mf_folio'
          AND le.instrument_id IN ({group_marks}) AND le.trade_date = ? AND le.event_type = ?
          AND le.event_type != 'REVERSAL'
          AND NOT EXISTS (
              SELECT 1 FROM ledger_events rev
              WHERE rev.event_type = 'REVERSAL' AND rev.related_event_id = le.id
          )
        ORDER BY le.id
        """,
        (pan, *group, ev.trade_date.isoformat(), ev.event_type),
    ):
        if existing_account_id is not None and int(crow["account_id"]) == existing_account_id:
            continue
        if _is_opening_only(_detail_dict(crow["detail"])):
            continue
        cand_generic = is_unnamed_fund_house(crow["institution"])
        cand_amc = amc_first_token(str(crow["institution"] or ""))
        if not (incoming_generic or cand_generic or (incoming_amc and incoming_amc == cand_amc)):
            continue
        cand_ext = str(crow["external_id"] or "")
        if not (
            folio_covers(incoming.external_id, cand_ext)
            or folio_covers(cand_ext, incoming.external_id)
        ):
            continue
        if abs(abs(Decimal(crow["quantity"])) - abs(ev.quantity)) > Decimal("0.0000001"):
            continue
        if abs(abs(Decimal(crow["amount"])) - abs(ev.amount)) > Decimal("0.01"):
            continue
        found.append(crow)
    return found


@dataclasses.dataclass(slots=True)
class _GroupRunInfo:
    group_key: str
    pan: str
    instrument_id: int
    instrument_key: str
    instrument_name: str
    isin: str | None
    row_indices: tuple[int, ...]
    kept_row_indices: tuple[int, ...]
    has_broker_trades: bool


@dataclasses.dataclass(slots=True)
class _RunOutcome:
    result: ImportResult
    groups: dict[str, _GroupRunInfo]
    snapshots: dict[str, GroupSnapshot]
    captured: CapturedState | None
    inserted_event_ids: dict[int, int]
    stored_settlements: list[StoredSettlement]
    had_broker_by_group: dict[str, bool] = dataclasses.field(default_factory=dict)


def _is_depository_event(ev: ParsedEvent) -> bool:
    return (
        ev.event_type in DEPOSITORY_EVENT_TYPES
        and bool(ev.detail.get(DEPOSITORY_TXN_KEY))
    )

def _is_opening_only(detail: Mapping[str, object]) -> bool:
    return bool(detail.get("opening_balance_only") or detail.get("demat_opening_balance"))

def _chunks(ids: list[int], size: int = 500) -> Iterator[list[int]]:
    for i in range(0, len(ids), size):
        yield ids[i : i + size]


def _copy_rows(
    src: sqlite3.Connection, dst: sqlite3.Connection, select: str, table: str, params=()
) -> None:
    cur = src.execute(select, params)
    cols = [c[0] for c in cur.description]
    dst.executemany(
        f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
        (tuple(r) for r in cur),
    )

def _detail_dict(text: object) -> dict[str, Any]:
    try:
        detail = json.loads(str(text or "{}"))
    except json.JSONDecodeError:
        return {}
    return detail if isinstance(detail, dict) else {}

