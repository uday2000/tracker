"""Ingestion dataclasses and deterministic deduplication key helper."""

from __future__ import annotations

import dataclasses
import hashlib
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from chavanni.core.log_redaction import redact_text_keep_example

# The longest name, symbol, number or code an import accepts. Previews, warnings and entries repeat
# these texts for every row, so one long cell would otherwise use up the server's memory (#168).
MAX_FIELD_CHARS = 300


class IngestionError(ValueError):
    """Raised on unsupported format, bad password, or invalid import state."""

    def __init__(self, *args: object) -> None:
        super().__init__(
            *(
                redact_text_keep_example(arg) if isinstance(arg, str) else arg
                for arg in args
            )
        )


class PasswordRequiredError(IngestionError):
    """Raised when an encrypted statement PDF needs a password or wrong password was given."""


class ColumnMappingSuggestedError(IngestionError):
    """Refusal where the app should also offer Match the columns yourself."""


class ChildBusyError(IngestionError):
    """Another PDF/Excel read still holds the child slot after waiting."""


class ChildTimeoutError(IngestionError):
    """A PDF/Excel read took longer than its wall-time limit and was stopped."""


class OwnerConflictError(IngestionError):
    """The file's account number belongs to another person than the PAN chosen for it."""

    def __init__(self, message: str, *, account_key: str | None = None) -> None:
        super().__init__(message)
        self.account_key = account_key


class SharedFolioConfirmationRequired(IngestionError):
    """A hand entry names a folio another person already holds; the user must confirm."""


class PreviewOutdatedError(IngestionError):
    """Commit is refused because the ledger changed since the preview (issue #138)."""


class CommitBlockedError(IngestionError):
    """Commit is refused because required PANs or answers are still missing (issue #37)."""

    def __init__(self, missing: list[str]) -> None:
        self.missing = list(missing)
        message = (
            "Cannot commit yet: " + "; ".join(self.missing)
            if self.missing
            else "Cannot commit yet."
        )
        ValueError.__init__(self, message)


def _norm_dec(val: Decimal) -> str:
    # Normalize decimal representation so trailing zeros never alter dedup keys
    q = val.normalize()
    s = format(q, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def compute_dedup_key(
    *,
    event_type: str,
    instrument_key: str,
    trade_date: date,
    quantity: Decimal,
    amount: Decimal,
    external_ref: str | None = None,
) -> str:
    """Hash only stable transaction facts (excludes descriptions, scheme names, balances)."""
    parts = [
        event_type.upper(),
        instrument_key.strip().upper(),
        trade_date.isoformat(),
        _norm_dec(abs(quantity)),
        _norm_dec(abs(amount)),
    ]
    if external_ref and external_ref.strip():
        parts.append(external_ref.strip().upper())
    payload = "|".join(parts)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class ParsedAccount:
    account_key: str  # unique within parsed statement e.g. f"{kind}:{institution}:{external_id}"
    kind: str  # mf_folio | demat | broker | fixed_income | manual
    institution: str
    external_id: str
    detected_pan: str | None
    holding_pattern: str = "single"  # single | joint
    holder_names: tuple[str, ...] = ()
    holder_pans: tuple[str, ...] = ()
    coverage_start: date | None = None
    coverage_end: date | None = None
    # For a depository CAS demat account: whether every holding row in this account was read
    # (no row skipped or unreadable), so a share missing from the account list is a fact of 0.
    listing_complete: bool = True


@dataclass(frozen=True, slots=True)
class ParsedInstrument:
    instrument_key: str  # isin if present else ticker/name key
    kind: str  # mutual_fund | equity | etf | sgb | epf | ppf | custom
    isin: str | None
    amfi_code: str | None
    ticker: str | None
    exchange: str | None
    name: str
    amc: str | None = None
    category: str | None = None
    sub_category: str | None = None
    plan_type: str | None = None
    option_type: str | None = None
    currency: str = "INR"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ParsedEvent:
    account_key: str
    instrument_key: str
    event_type: str
    trade_date: date
    settle_date: date | None
    quantity: Decimal
    price: Decimal
    amount: Decimal
    fees: Decimal = Decimal("0")
    currency: str = "INR"
    dedup_key: str = ""
    occurrence_index: int = 0
    detail: dict[str, Any] = field(default_factory=dict)
    description: str = ""


@dataclass(frozen=True, slots=True)
class ParsedSnapshot:
    account_key: str
    instrument_key: str
    as_of: date
    reported_units: Decimal
    reported_value: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ParsedStatement:
    source_kind: str
    parser_version: str
    accounts: list[ParsedAccount]
    instruments: dict[str, ParsedInstrument]
    events: list[ParsedEvent]
    snapshots: list[ParsedSnapshot]
    warnings: list[str] = field(default_factory=list)
    # The column mapping used for a mapped CSV/XLSX file (issue #40), never row contents.
    column_mapping: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class UnconfirmedAccount:
    account_key: str
    institution: str
    external_id: str
    kind: str
    detected_pan: str | None
    existing_pan: str | None
    holding_pattern: str
    needs_confirmation: bool
    is_secondary_joint_copy: bool
    confirmed_pan: str | None = None
    linked_account_without_pan: bool = False
    # Why the account can't be filed yet: it belongs to another person than the file names, and
    # the person has not chosen its present owner.
    owner_conflict: str | None = None
    # The file names no person and more than one exists: the existing account's owner is only a
    # guess, so the user must choose the person before commit even though an owner is on record.
    owner_choice_required: bool = False


@dataclass(frozen=True, slots=True)
class DiffEvent:
    status: str  # new | duplicate | conflict | settles | question
    reason: str
    account_key: str
    account_label: str
    instrument_key: str
    instrument_name: str
    isin: str | None
    event_type: str
    trade_date: date
    quantity: Decimal
    price: Decimal
    amount: Decimal
    fees: Decimal
    dedup_key: str
    occurrence_index: int
    event: ParsedEvent
    row_index: int = 0
    conflicting_event_id: int | None = None
    # Every row it clashes with, `conflicting_event_id` first. An undo looks here for the row an
    # answer was about.
    clashing_event_ids: tuple[int, ...] = ()
    # A duplicate the preview matched to ledger rows; the commit checks they are still there.
    held_duplicate: bool = False
    # A Zerodha row matched to a row under the linked old ISIN (same source, account and trade).
    linked_duplicate: bool = False
    # The active ledger row a duplicate is the same row as (the one it matched by dedup key).
    held_event_id: int | None = None
    # Depository rows (issue #14): how many units broker trades already settle, and for a
    # `question` row what the user is asked (credit | bonus | debit | market_sale).
    settled_quantity: Decimal = Decimal("0")
    question_kind: str | None = None
    group_key: str | None = None
    # A statement opening balance: what the statement says and what was already in the records.
    statement_units: Decimal | None = None
    statement_explained: Decimal | None = None
    # A conflict remembered from an earlier skip with unchanged fingerprints.
    skipped_before: bool = False


@dataclass(frozen=True, slots=True)
class GroupSnapshot:
    """Per (PAN, instrument) state at the fixed preview/commit date (issue #14).

    Canonical tuples hold economic facts only (no ledger ids or import-order positions), so a
    rolled-back preview commit and the real commit compare equal without relying on row ids.
    """

    units: Decimal = Decimal("0")
    open_lots: tuple[tuple[object, ...], ...] = ()
    realized_rows: tuple[tuple[object, ...], ...] = ()
    incomplete_rows: tuple[tuple[object, ...], ...] = ()
    depository_rows: tuple[tuple[object, ...], ...] = ()
    unmatched_disposals: tuple[tuple[object, ...], ...] = ()


@dataclass(frozen=True, slots=True)
class DepositoryGroupPreview:
    """One (PAN, instrument) depository group's two preview answers (issue #14)."""

    group_key: str
    pan: str | None
    instrument_key: str
    instrument_name: str
    isin: str | None
    row_indices: tuple[int, ...]
    add_units: Decimal
    skip_units: Decimal
    skip_row_indices: tuple[int, ...] = ()
    question_kind: str | None = None
    reason: str = ""
    has_broker_trades: bool = False
    add_snapshot: GroupSnapshot | None = None
    skip_snapshot: GroupSnapshot | None = None
    # The answer that fits when the own-demat transfer's units are already in the records.
    suggested_answer: str | None = None

    @property
    def needs_answer(self) -> bool:
        return self.question_kind is not None


@dataclass(frozen=True, slots=True)
class SettledDepositoryRow:
    """A depository row already stored in the ledger that the file being imported settles."""

    event_id: int
    account_label: str
    event_type: str
    trade_date: date
    quantity: Decimal
    settled_quantity: Decimal
    remainder: Decimal
    reason: str


@dataclass(slots=True)
class ImportPreview:
    file_sha256: str
    filename: str
    source_kind: str
    parser_version: str
    already_imported: bool
    existing_import_id: int | None
    accounts: list[ParsedAccount]
    instruments: dict[str, ParsedInstrument]
    unconfirmed_accounts: list[UnconfirmedAccount]
    diff_events: list[DiffEvent]
    snapshots: list[ParsedSnapshot]
    warnings: list[str]
    settled_depository: list[SettledDepositoryRow] = field(default_factory=list)
    depository_groups: list[DepositoryGroupPreview] = field(default_factory=list)
    # A parsed ledger export archive (`core/ledger_export.py`), when this preview is for one.
    export_archive: Any | None = None
    # The account links this preview used (so commit can refuse links made only at commit time).
    account_overrides: dict[str, int] = field(default_factory=dict)
    # The column mapping used for this file, saved with the import (issue #40).
    column_mapping: dict[str, Any] | None = None
    used_saved_mapping: bool = False
    # Re-read: the account ids saved with the commit, pinned while no new choice is made.
    account_pins: dict[str, int] = field(default_factory=dict)
    # The newest ledger event this preview has seen. A commit refuses when a later one may be the
    # same trade as a row the preview called new (None: not checked).
    last_event_id: int | None = None

    @property
    def new_count(self) -> int:
        # A statement balance that adds no units is already counted, not a new row.
        return sum(
            1
            for d in self.diff_events
            if d.status == "new"
            and not (
                d.event_type == "OPENING_LOT"
                and d.statement_units is not None
                and abs(d.quantity) <= Decimal("0")
            )
        )

    @property
    def duplicate_count(self) -> int:
        return sum(1 for d in self.diff_events if d.status == "duplicate")

    @property
    def conflict_count(self) -> int:
        return sum(
            1 for d in self.diff_events if d.status == "conflict" and not d.skipped_before
        )

    @property
    def skipped_before_count(self) -> int:
        return sum(1 for d in self.diff_events if d.skipped_before)

    @property
    def settles_count(self) -> int:
        return sum(1 for d in self.diff_events if d.status == "settles")

    @property
    def question_count(self) -> int:
        if self.depository_groups:
            return sum(1 for g in self.depository_groups if g.needs_answer)
        return sum(1 for d in self.diff_events if d.status == "question")


@dataclass(frozen=True, slots=True)
class ImportResult:
    import_file_id: int
    file_sha256: str
    already_imported: bool
    inserted_events: int
    skipped_duplicates: int
    inserted_snapshots: int
    warnings: list[str]
    # Depository rows this import settled instead of adding units (issue #14): rows of this file
    # kept as settled, and stored rows of earlier files that this file's trades settled.
    settled_events: int = 0
    settled_stored_rows: int = 0


@dataclass(frozen=True, slots=True)
class UndoDecision:
    """Something an undo had to decide that nobody was ever asked about, said in plain words.

    The file that was imported again for the undo no longer has what answered a question when it
    was first imported (the file that explained its units is gone, or a row it had skipped as a
    duplicate now clashes with another), so Chavanni chose and says what it chose.
    """

    import_file_id: int  # the surviving file the choice is about
    filename: str
    instrument: str
    kind: str  # units_added | bonus_added | units_removed | sale_price_unknown | kept_both | replaced
    what_was_done: str
    if_wrong: str


@dataclass(frozen=True, slots=True)
class ReverseImportResult:
    """Outcome of undoing one import batch."""

    import_file_id: int
    reversed_events: int  # events of this import that the undo removed
    restored_events: int  # rows put back: held by another surviving import, or restored after a replacement or an opening balance's supersession
    decisions: tuple[UndoDecision, ...] = ()


def _opt_date(text: object) -> date | None:
    return date.fromisoformat(str(text)) if text else None


def statement_to_json(
    accounts: list[ParsedAccount],
    instruments: dict[str, ParsedInstrument],
    events: list[ParsedEvent],
    snapshots: list[ParsedSnapshot],
) -> dict[str, Any]:
    """A parsed statement as JSON with exact Decimal and date text, for replaying an import."""
    return {
        "accounts": [
            {
                **dataclasses.asdict(a),
                "holder_names": list(a.holder_names),
                "holder_pans": list(a.holder_pans),
                "coverage_start": a.coverage_start.isoformat() if a.coverage_start else None,
                "coverage_end": a.coverage_end.isoformat() if a.coverage_end else None,
            }
            for a in accounts
        ],
        "instruments": {k: dataclasses.asdict(i) for k, i in instruments.items()},
        "events": [
            {
                **dataclasses.asdict(e),
                "trade_date": e.trade_date.isoformat(),
                "settle_date": e.settle_date.isoformat() if e.settle_date else None,
                "quantity": str(e.quantity),
                "price": str(e.price),
                "amount": str(e.amount),
                "fees": str(e.fees),
            }
            for e in events
        ],
        "snapshots": [
            {
                **dataclasses.asdict(s),
                "as_of": s.as_of.isoformat(),
                "reported_units": str(s.reported_units),
                "reported_value": None if s.reported_value is None else str(s.reported_value),
            }
            for s in snapshots
        ],
    }


def statement_from_json(
    data: dict[str, Any], *, source_kind: str, parser_version: str
) -> ParsedStatement:
    """Inverse of `statement_to_json`."""
    return ParsedStatement(
        source_kind=source_kind,
        parser_version=parser_version,
        accounts=[
            ParsedAccount(
                **{
                    **a,
                    "holder_names": tuple(a["holder_names"]),
                    "holder_pans": tuple(a.get("holder_pans") or ()),
                    "coverage_start": _opt_date(a["coverage_start"]),
                    "coverage_end": _opt_date(a["coverage_end"]),
                    "listing_complete": bool(a.get("listing_complete", True)),
                }
            )
            for a in data["accounts"]
        ],
        instruments={
            k: ParsedInstrument(
                **{
                    **i,
                    "metadata": dict(i.get("metadata") or {}),
                }
            )
            for k, i in data["instruments"].items()
        },
        events=[
            ParsedEvent(
                **{
                    **e,
                    "trade_date": date.fromisoformat(e["trade_date"]),
                    "settle_date": _opt_date(e["settle_date"]),
                    "quantity": Decimal(e["quantity"]),
                    "price": Decimal(e["price"]),
                    "amount": Decimal(e["amount"]),
                    "fees": Decimal(e["fees"]),
                }
            )
            for e in data["events"]
        ],
        snapshots=[
            ParsedSnapshot(
                **{
                    **s,
                    "as_of": date.fromisoformat(s["as_of"]),
                    "reported_units": Decimal(s["reported_units"]),
                    "reported_value": (
                        None if s["reported_value"] is None else Decimal(s["reported_value"])
                    ),
                }
            )
            for s in data["snapshots"]
        ],
    )
