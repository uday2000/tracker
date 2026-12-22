"""Row fingerprints for remembered conflict skips and re-reading an import (issue #37)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from decimal import Decimal
from typing import Any

from chavanni.core.ingest.models import ParsedEvent, _norm_dec

GENERATED_DETAIL_KEYS = frozenset(
    {"_row_index", "_order_key", "kept_both_conflict_origin"}
)


def _detail_text(detail: Any) -> str:
    if isinstance(detail, str):
        try:
            detail = json.loads(detail or "{}")
        except (json.JSONDecodeError, TypeError):
            detail = {}
    if not isinstance(detail, dict):
        detail = {}
    detail = {k: v for k, v in detail.items() if k not in GENERATED_DETAIL_KEYS}
    return json.dumps(detail, sort_keys=True, separators=(",", ":"), default=str)


def _fmt(value: object) -> str:
    try:
        return _norm_dec(Decimal(str(value)))
    except Exception:  # noqa: BLE001 - malformed stored text stays comparable as text
        return str(value)


def event_fields(ev: ParsedEvent) -> dict[str, str]:
    return {
        "event_type": ev.event_type,
        "trade_date": ev.trade_date.isoformat(),
        "settle_date": ev.settle_date.isoformat() if ev.settle_date else "",
        "quantity": _fmt(ev.quantity),
        "price": _fmt(ev.price),
        "amount": _fmt(ev.amount),
        "fees": _fmt(ev.fees),
        "currency": ev.currency,
        "detail": _detail_text(ev.detail),
    }


def ledger_fields(row: sqlite3.Row) -> dict[str, str]:
    return {
        "event_type": str(row["event_type"]),
        "trade_date": str(row["trade_date"]),
        "settle_date": str(row["settle_date"] or ""),
        "quantity": _fmt(row["quantity"]),
        "price": _fmt(row["price"]),
        "amount": _fmt(row["amount"]),
        "fees": _fmt(row["fees"]),
        "currency": str(row["currency"]),
        "detail": _detail_text(row["detail"]),
    }




def incoming_fingerprint(ev: ParsedEvent) -> str:
    """Fingerprint of one incoming row: changes when any economic field or detail changes."""
    payload = {
        "instrument_key": (ev.instrument_key or "").strip().upper(),
        "occurrence_index": int(ev.occurrence_index),
        **event_fields(ev),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def ledger_fingerprint(row: sqlite3.Row) -> str:
    """Fingerprint of one active ledger row (content, owner, origin)."""
    payload = {
        "instrument_id": int(row["instrument_id"]),
        "account_id": int(row["account_id"]),
        "origin": row["origin"],
        **ledger_fields(row),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def active_ledger_row(conn: sqlite3.Connection, event_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT le.* FROM ledger_events le
        WHERE le.id = ? AND le.event_type != 'REVERSAL'
          AND NOT EXISTS (
              SELECT 1 FROM ledger_events rev
              WHERE rev.event_type = 'REVERSAL' AND rev.related_event_id = le.id
          )
        """,
        (event_id,),
    ).fetchone()




def active_ledger_fingerprint(conn: sqlite3.Connection, event_id: int) -> tuple[str, str | None] | None:
    row = active_ledger_row(conn, event_id)
    if row is None:
        return None
    return ledger_fingerprint(row), row["origin"]


def event_matches_ledger_row(
    ev: ParsedEvent,
    row: sqlite3.Row,
    *,
    instrument_id: int | None,
    account_id: int | None,
) -> bool:
    """Whether an incoming row is the same row (unchanged) as an active ledger row."""
    if instrument_id is not None and int(row["instrument_id"]) != int(instrument_id):
        return False
    if account_id is not None and int(row["account_id"]) != int(account_id):
        return False
    return event_fields(ev) == ledger_fields(row)


__all__ = [
    "active_ledger_fingerprint",
    "active_ledger_row",
    "event_fields",
    "event_matches_ledger_row",
    "incoming_fingerprint",
    "ledger_fields",
    "ledger_fingerprint",
]
