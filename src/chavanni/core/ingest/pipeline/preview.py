"""Import preview, statement parsing and depository preview handling."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal

from chavanni.core.account_labels import account_label as format_account_label
from chavanni.core.clock import today_ist
from chavanni.core.config import Config
from chavanni.core.export_format import (
    EXPORT_SOURCE_KIND,
    LEDGER_CSV_SPREADSHEET_MESSAGE,
    looks_like_exported_ledger_csv,
)
from chavanni.core.ingest import parsers as parser_registry
from chavanni.core.ingest.accounts import clean_account_overrides, clean_confirmations
from chavanni.core.ingest.conflicts import (
    active_ledger_fingerprint,
    incoming_fingerprint,
    parsed_event_partners,
)
from chavanni.core.ingest.depository import (
    QUESTION_CREDIT,
    IncomingRow,
    LiveState,
    capture_state,
    depository_event_identity,
    group_question_kind,
    group_reason,
    load_accounts,
    own_demat_credit_sources,
    own_demat_held_units,
    own_demat_question_reason,
    qty_text,
    snapshot_without_rows,
    trade_text,
)
from chavanni.core.ingest.file_guidance import unknown_file_error
from chavanni.core.ingest.instrument_kind import kind_for_isin
from chavanni.core.ingest.models import (
    MAX_FIELD_CHARS,
    ChildBusyError,
    ChildTimeoutError,
    DepositoryGroupPreview,
    DiffEvent,
    GroupSnapshot,
    ImportPreview,
    IngestionError,
    ParsedEvent,
    ParsedSnapshot,
    ParsedStatement,
    PasswordRequiredError,
    SettledDepositoryRow,
    UnconfirmedAccount,
)
from chavanni.core.ingest.parsers import mapped
from chavanni.core.ingest.pipeline.commit import (
    _import_transaction,
)
from chavanni.core.ingest.pipeline.common import (
    CHAVANNI_CSV_SOURCE,
    MAPPED_SOURCE,
    MAX_UPLOAD_BYTES,
    ZERO_DEC,
    _active_events_for_dedup_all_sources,
    _best_conflict_assignment,
    _covering_folio_duplicates,
    _cross_source_conflicts,
    _find_existing_instrument,
    _is_depository_event,
    _RunOutcome,
    _same_day_conflicts,
    _same_dedup_conflict_from_other_source,
    _user_suppressed_count_for_dedup,
    number_repeated_rows,
)
from chavanni.core.ledger.action_notes import share_action_statement_notes
from chavanni.core.ledger.fmv_2018 import listed_fmv_for_isin
from chavanni.core.ledger.isin_history import link_resolution
from chavanni.core.ledger.models import is_etf_instrument
from chavanni.core.ledger.mutations import (
    list_ignored_instruments,
    match_ignored_instrument,
)
from chavanni.core.ledger.quality import (
    statement_display_amount,
)
from chavanni.core.ledger.settlement import (
    is_depository_row,
)
from chavanni.core.ledger_export import (
    build_export_preview,
    is_export_zip,
    parse_ledger_export,
)
from chavanni.core.log_redaction import redact_text
from chavanni.core.secrets import get_secret, list_secret_names
from chavanni.core.tax.bonus_stripping import statement_bonus_preview_messages
from chavanni.core.tax.rules import format_inr as format_inr_text


def _with_corporate_action_counterparts(conn: sqlite3.Connection, ids: set[int]) -> set[int]:
    """Include both sides of any live merger/demerger touching these instruments."""
    out = {int(i) for i in ids}
    changed = True
    while changed and out:
        changed = False
        part = sorted(out)
        marks = ",".join("?" * len(part))
        for r in conn.execute(
            f"""
            SELECT instrument_id, new_instrument_id FROM corporate_actions
            WHERE retired_at IS NULL
              AND (instrument_id IN ({marks}) OR new_instrument_id IN ({marks}))
            """,
            (*part, *part),
        ):
            for value in (r["instrument_id"], r["new_instrument_id"]):
                if value is not None and int(value) not in out:
                    out.add(int(value))
                    changed = True
    return out

def _format_mismatch_error(parser: str, exc: IngestionError) -> bool:
    """True when a parser's failure means the file is not that format at all."""
    msg = str(exc)
    if parser == "chavanni_csv":
        return msg.startswith(
            (
                "Chavanni CSV missing required 'trade_date' column.",
                "Chavanni CSV must contain at least one of 'name', 'ticker', or 'isin'.",
                "Chavanni CSV is not valid UTF-8 text.",
            )
        )
    if parser == "zerodha":
        return msg.startswith(
            (
                "Zerodha tradebook header row not found",
                "Could not read Zerodha XLSX file:",
                "Legacy .xls format is not supported directly",
                "Zerodha tradebook file is empty.",
            )
        )
    if parser == "cas_pdf":
        return msg.startswith("Could not parse CAS PDF:")
    return False


def _refuse_long_names(stmt: ParsedStatement) -> None:
    """Names, symbols and account labels are repeated for every row of a preview (#168)."""
    for item in (*stmt.instruments.values(), *stmt.accounts):
        for field in dataclasses.fields(item):
            value = getattr(item, field.name)
            texts = value if isinstance(value, tuple) else (value,)
            if any(isinstance(text, str) and len(text) > MAX_FIELD_CHARS for text in texts):
                raise IngestionError(
                    f"A name, symbol or account in this file has more than {MAX_FIELD_CHARS} "
                    "characters. Shorten it and try again."
                )


def detect_and_parse(
    raw_bytes: bytes,
    filename: str,
    *,
    password: str | None = None,
    source_kind: str | None = None,
    mapping: Mapping[str, object] | None = None,
    conn: sqlite3.Connection | None = None,
    from_saved_mapping: bool = False,
) -> ParsedStatement:
    """Detect statement format from explicit override or extension/content and parse."""
    stmt = _detect_and_parse(
        raw_bytes,
        filename,
        password=password,
        source_kind=source_kind,
        mapping=mapping,
        conn=conn,
        from_saved_mapping=from_saved_mapping,
    )
    _refuse_long_names(stmt)
    return stmt


def _detect_and_parse(
    raw_bytes: bytes,
    filename: str,
    *,
    password: str | None,
    source_kind: str | None,
    mapping: Mapping[str, object] | None,
    conn: sqlite3.Connection | None,
    from_saved_mapping: bool,
) -> ParsedStatement:
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise IngestionError(f"File exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MB upload cap.")
    if not raw_bytes:
        raise IngestionError("Uploaded file is empty.")
    if looks_like_exported_ledger_csv(raw_bytes):
        raise IngestionError(LEDGER_CSV_SPREADSHEET_MESSAGE)
    if mapping is not None:
        detection = parser_registry.Detection(mapped.NAME, "column mapping supplied", 1.0)
        context = mapped.MappingParseContext(
            conn=conn,
            mapping=mapping,
            saved_mapping=from_saved_mapping,
        )
        return parser_registry.parse(
            detection,
            raw_bytes,
            filename,
            password=password,
            source_kind=source_kind,
            context=context,
        )
    unknown_exc: IngestionError | None = None
    try:
        detection = parser_registry.detect(raw_bytes, filename, source_kind)
    except (ChildBusyError, ChildTimeoutError):
        raise
    except IngestionError as exc:
        if str(exc).startswith("Unsupported source_kind"):
            raise
        unknown_exc = unknown_file_error(raw_bytes, filename)
        detection = None
    if detection is not None:
        try:
            return parser_registry.parse(
                detection,
                raw_bytes,
                filename,
                password=password,
                source_kind=source_kind,
            )
        except PasswordRequiredError:
            raise
        except IngestionError as exc:
            if _format_mismatch_error(detection.parser, exc):
                unknown_exc = unknown_file_error(raw_bytes, filename)
            else:
                raise
    assert unknown_exc is not None
    if conn is not None and source_kind is None:
        saved = mapped.parse_with_saved_mapping(conn, raw_bytes, filename)
        if saved is not None:
            return saved
    raise unknown_exc


def _same_decimal(a: object, b: object) -> bool:
    try:
        return Decimal(str(a)) == Decimal(str(b))
    except Exception:  # noqa: BLE001
        return str(a).strip() == str(b).strip()


def _epf_duplicate_reason(
    conn: sqlite3.Connection, ev: ParsedEvent, held_id: int, base_reason: str
) -> str:
    """A duplicate EPF row that carries a split says what happens to it and how to add it."""
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    split_keys = [
        key
        for key in ("employee_amount", "employer_amount")
        if str(detail.get(key) or "").strip()
    ]
    has_taxable = str(detail.get("taxable_corpus") or "").strip() != ""
    if not split_keys and not has_taxable:
        return base_reason
    row = conn.execute("SELECT detail FROM ledger_events WHERE id = ?", (held_id,)).fetchone()
    try:
        existing = json.loads(str(row["detail"] or "{}")) if row is not None else {}
    except json.JSONDecodeError:
        existing = {}
    if not isinstance(existing, dict):
        existing = {}
    notes: list[str] = []
    if split_keys:
        same = all(
            key in existing and _same_decimal(existing.get(key), detail.get(key))
            for key in split_keys
        )
        if same:
            notes.append("The employee and employer split matches the saved contribution.")
        else:
            verb = "change" if any(k in existing for k in split_keys) else "add"
            notes.append(
                "The employee and employer split in this file won't be saved because this "
                "contribution is already in your ledger. Edit the contribution under "
                f"Holdings → Ledger events to {verb} the split."
            )
    if has_taxable:
        same_tax = "taxable_corpus" in existing and _same_decimal(
            existing.get("taxable_corpus"), detail.get("taxable_corpus")
        )
        if same_tax:
            notes.append("The taxable-corpus part matches the saved opening balance.")
        else:
            verb = "change" if "taxable_corpus" in existing else "add"
            notes.append(
                "The taxable-corpus part in this file won't be saved because this opening "
                "balance is already in your ledger. Edit the opening balance under "
                f"Holdings → Ledger events to {verb} it."
            )
    return f"Duplicate: {base_reason[0].lower() + base_reason[1:]} {' '.join(notes)}"


def _conflict_was_skipped(
    conn: sqlite3.Connection,
    *,
    pan: str,
    account_identity: tuple[str, str, str],
    incoming_fp: str,
    clashing_ids: list[int],
) -> bool:
    kind, institution, external_id = account_identity
    stored = {
        str(r[0])
        for r in conn.execute(
            """
            SELECT sc.ledger_fingerprint
            FROM skipped_conflicts sc
            JOIN import_files f ON f.id = sc.import_file_id AND f.status = 'committed'
            WHERE sc.pan = ? AND sc.account_kind = ? AND sc.account_institution = ?
              AND sc.account_external_id = ? AND sc.incoming_fingerprint = ?
            """,
            (pan, kind, institution, external_id, incoming_fp),
        )
    }
    if not stored:
        return False
    current: list[str] = []
    for event_id in sorted(set(int(i) for i in clashing_ids)):
        found = active_ledger_fingerprint(conn, event_id)
        if found is None:
            return False
        current.append(found[0])
    return bool(current) and set(current) <= stored


_KIND_LABELS = {
    "custom": "a custom asset",
    "equity": "a share",
    "etf": "an ETF",
    "mutual_fund": "a mutual fund",
    "sgb": "an SGB",
    "epf": "EPF",
    "ppf": "PPF",
    "nps": "NPS",
    "benchmark": "a benchmark",
}


def _kind_label(kind: str) -> str:
    return _KIND_LABELS.get(str(kind or "").strip().lower(), str(kind or ""))


def _known_app_kind(conn: sqlite3.Connection, inst: object) -> str | None:
    """Kind of a share, ETF or fund in the app's own lists that a file calls a custom asset."""
    isin = str(getattr(inst, "isin", "") or "").strip().upper()
    if not isin:
        return None
    name = str(getattr(inst, "name", "") or "")
    ticker = str(getattr(inst, "ticker", "") or "")
    etf_like = "ETF" in name.upper() or "BEES" in name.upper()
    if not etf_like:
        try:
            etf_like = bool(
                is_etf_instrument(
                    kind="mutual_fund",
                    name=name,
                    ticker=ticker,
                    isin=isin,
                )
            )
        except Exception:
            etf_like = False
    if listed_fmv_for_isin(isin) is not None:
        # The 2018 list holds shares and exchange-traded units; an INF ISIN is never a share.
        return "etf" if etf_like or isin.startswith("INF") else "equity"
    try:
        found = conn.execute(
            "SELECT kind FROM price_feed_candidates WHERE upper(isin) = ? ORDER BY trade_date DESC LIMIT 1",
            (isin,),
        ).fetchone()
    except sqlite3.Error:
        found = None
    if found is not None and str(found["kind"] or "").lower() in (
        "equity",
        "etf",
        "mutual_fund",
    ):
        return str(found["kind"]).lower()
    if isin.startswith("INF"):
        try:
            from casparser_isin import MFISINDb

            with MFISINDb() as isin_db:
                if isin_db.direct_isin_lookup(isin):
                    return "etf" if etf_like else "mutual_fund"
        except Exception:
            pass
    return None


def _normalise_file_kinds(
    conn: sqlite3.Connection,
    parsed: ParsedStatement,
    warnings: list[str],
) -> ParsedStatement:
    """A file never changes the kind of an instrument the app already has, with or without rows.

    A new instrument takes the file's kind, except that a share, ETF or fund of the app's own
    lists never becomes a custom asset. Each difference is a short warning; no row is refused.
    """
    changed: dict[str, object] = {}
    kind_warnings: dict[str, str] = {}
    for key, inst in parsed.instruments.items():
        file_kind = kind_for_isin(str(inst.kind or "").strip().lower(), inst.isin)
        existing = _find_existing_instrument(conn, inst)
        chosen = file_kind
        if existing is not None:
            existing_kind = str(existing["kind"] or "").strip().lower() or file_kind
            chosen = kind_for_isin(existing_kind, existing["isin"] or inst.isin)
        elif file_kind == "custom":
            chosen = _known_app_kind(conn, inst) or file_kind
        if chosen != file_kind:
            kind_warnings[key] = (
                f"The file calls {inst.name} {_kind_label(file_kind)}; "
                f"the app keeps it as {_kind_label(chosen)}."
            )
            changed[key] = dataclasses.replace(inst, kind=chosen)
        else:
            changed[key] = inst
    if kind_warnings:
        parsed = dataclasses.replace(parsed, instruments=changed)
        for key in sorted(kind_warnings):
            warnings.append(redact_text(kind_warnings[key]))
    return parsed


def preview_import(
    conn: sqlite3.Connection,
    raw_bytes: bytes,
    filename: str,
    *,
    password: str | None = None,
    source_kind: str | None = None,
    force_reparse: bool = False,
    pan_confirmations: Mapping[str, str] | None = None,
    account_overrides: Mapping[str, int] | None = None,
    mapping: Mapping[str, object] | None = None,
    account_pins: Mapping[str, int] | None = None,
) -> ImportPreview:
    """Pure read-only preview: classifies +New, =Duplicate, !Conflict and PAN confirmations."""
    confirmations = clean_confirmations(pan_confirmations)
    if looks_like_exported_ledger_csv(raw_bytes):
        raise IngestionError(LEDGER_CSV_SPREADSHEET_MESSAGE)
    kind_hint = source_kind.strip().lower() if source_kind and source_kind.strip() else None
    if (
        kind_hint == EXPORT_SOURCE_KIND
        or is_export_zip(raw_bytes, filename)
        or (kind_hint is None and filename.lower().endswith(".zip"))
    ):
        archive = parse_ledger_export(raw_bytes)
        return build_export_preview(conn, archive, raw_bytes, filename)
    parsed = detect_and_parse(
        raw_bytes,
        filename,
        password=password,
        source_kind=source_kind,
        mapping=mapping,
        conn=conn,
    )
    return preview_statement(
        conn,
        parsed,
        hashlib.sha256(raw_bytes).hexdigest(),
        filename,
        force_reparse=force_reparse,
        pan_confirmations=confirmations,
        account_overrides=account_overrides,
        account_pins=account_pins,
    )


def preview_statement(
    conn: sqlite3.Connection,
    parsed: ParsedStatement,
    file_sha: str,
    filename: str,
    *,
    force_reparse: bool = False,
    pan_confirmations: Mapping[str, str] | None = None,
    ask_depository: bool = True,
    account_overrides: Mapping[str, int] | None = None,
    account_pins: Mapping[str, int] | None = None,
    joint_primary_account_ids: Collection[int] | None = None,
) -> ImportPreview:
    """Preview an already parsed statement. Undo replays stored statements through this.

    `ask_depository=False` skips the trial runs that work out depository questions when the file
    has no depository rows; it never changes the answer for a file that has some.
    """
    confirmations = clean_confirmations(pan_confirmations)
    warnings = list(parsed.warnings)
    last_event_id = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM ledger_events").fetchone()[0])
    parsed = _normalise_file_kinds(conn, parsed, warnings)

    existing_file = conn.execute(
        """
        SELECT id, status FROM import_files
        WHERE sha256 = ? AND parser_version = ?
        """,
        (file_sha, parsed.parser_version),
    ).fetchone()
    already_imported = bool(
        existing_file is not None and existing_file["status"] == "committed" and not force_reparse
    )

    overrides = clean_account_overrides(conn, account_overrides)
    pins = clean_account_overrides(conn, account_pins)
    acc_by_key = {a.account_key: a for a in parsed.accounts}
    matching = parser_registry.match_accounts(
        conn,
        parsed,
        confirmations,
        overrides,
        account_pins=pins,
        joint_primary_account_ids=joint_primary_account_ids,
    )
    assumed_pan = matching.assumed_pan
    unconfirmed = matching.unconfirmed
    existing_acc_ids = matching.existing_acc_ids
    account_identities = matching.account_identities
    effective_pan_by_key = matching.effective_pan_by_key
    account_pans = matching.account_pans
    secondary_joint_keys = matching.secondary_joint_keys
    warnings.extend(redact_text(w) for w in matching.account_warnings)
    warnings.extend(redact_text(w) for w in matching.holder_warnings)
    if parsed.events:
        # Keep each row's place in its own file for a stable same-day order (issue #138). A parser
        # that already saved the place it read (a tradebook sorted before returning) keeps it.
        # The detail dict is per-row and mutable; avoid rebuilding every ParsedEvent.
        for idx, ev in enumerate(parsed.events):
            if "_row_index" not in ev.detail:
                ev.detail["_row_index"] = idx
    if parsed.source_kind in (CHAVANNI_CSV_SOURCE, MAPPED_SOURCE):
        parsed = dataclasses.replace(
            parsed,
            events=number_repeated_rows(parsed.events, {**account_identities, **existing_acc_ids}),
        )

    if parsed.source_kind == "zerodha_tradebook" and parsed.instruments:
        demat_overlap_names: list[str] = []
        for inst in parsed.instruments.values():
            inst_row = _find_existing_instrument(conn, inst)
            if inst_row is None:
                continue
            has_demat_open = conn.execute(
                """
                SELECT 1 FROM ledger_events le
                WHERE le.instrument_id = ? AND le.event_type = 'OPENING_LOT'
                  AND json_extract(le.detail, '$.demat_opening_balance') = 1
                  AND NOT EXISTS (
                      SELECT 1 FROM ledger_events rev
                      WHERE rev.event_type = 'REVERSAL' AND rev.related_event_id = le.id
                  )
                LIMIT 1
                """,
                (int(inst_row["id"]),),
            ).fetchone()
            if has_demat_open is not None:
                demat_overlap_names.append(inst.ticker or inst.name)
        if demat_overlap_names:
            sample_names = ", ".join(demat_overlap_names[:5])
            warnings.append(
                f"Existing Demat CAS opening balances found for {sample_names}. "
                "If this Zerodha account and the demat account describe the same holdings, link this import to the demat account; the statement balance adds only the units not already explained at its date."
            )

    diff_events: list[DiffEvent] = []
    incoming_rows: list[IncomingRow] = []
    # With one PAN in the database a file whose owner is not yet confirmed is matched as that PAN's;
    # the commit repeats the matching with the PAN the user confirms.
    dedup_cache: dict[tuple[int, str], list[sqlite3.Row]] = {}
    suppressed_cache: dict[tuple[str, int, str], int] = {}
    ignored_list = list_ignored_instruments(conn)
    ignored_ev_counts: dict[str, int] = {}
    ignored_inst_keys: set[str] = set()
    link_groups = link_resolution(conn)
    group_cache: dict[int, tuple[int, ...]] = {}

    def _group_for(iid: int) -> tuple[int, ...]:
        if iid not in group_cache:
            group_cache[iid] = link_groups.group_of(iid)
        return group_cache[iid]

    inst_row_cache: dict[tuple[object, ...], sqlite3.Row | None] = {}

    def _cached_inst_row(inst: object) -> sqlite3.Row | None:
        key = (
            getattr(inst, "isin", None),
            getattr(inst, "amfi_code", None),
            getattr(inst, "ticker", None),
            getattr(inst, "kind", None),
            getattr(inst, "name", None),
        )
        if key not in inst_row_cache:
            inst_row_cache[key] = _find_existing_instrument(conn, inst)
        return inst_row_cache[key]

    event_partners = parsed_event_partners(parsed.events)
    same_day_conflict_cache: dict[tuple[object, ...], list[sqlite3.Row]] = {}
    cross_source_conflict_cache: dict[tuple[object, ...], list[sqlite3.Row]] = {}
    used_conflict_ids: set[int] = set()
    linked_duplicate_rows: dict[int, int] = {}
    linked_group_rows_cache: dict[tuple[int, tuple[int, ...]], list[sqlite3.Row]] = {}

    def _same_trade_row(ev: object, row: sqlite3.Row) -> bool:
        if str(row["event_type"]) != str(ev.event_type):  # type: ignore[attr-defined]
            return False
        if str(row["trade_date"]) != ev.trade_date.isoformat():  # type: ignore[attr-defined]
            return False
        if Decimal(str(row["quantity"])) != Decimal(str(ev.quantity)):  # type: ignore[attr-defined]
            return False
        if Decimal(str(row["amount"])) != Decimal(str(ev.amount)):  # type: ignore[attr-defined]
            return False
        ev_detail = getattr(ev, "detail", None) or {}
        try:
            row_detail = json.loads(str(row["detail"] or "{}"))
        except (TypeError, ValueError):
            row_detail = {}
        ev_tid = str(ev_detail.get("trade_id") or "").strip().upper()
        row_tid = str((row_detail or {}).get("trade_id") or "").strip().upper()
        if ev_tid and row_tid and ev_tid != row_tid:
            return False
        return True

    def _linked_isin_duplicate_row(
        ev: object,
        acc_id: int | None,
        inst_group: tuple[int, ...] | None,
        current_inst_id: int | None,
    ) -> sqlite3.Row | None:
        """A Zerodha trade re-issued under the linked new ISIN is the same row, not a conflict."""
        if parsed.source_kind != "zerodha_tradebook" or acc_id is None:
            return None
        if not inst_group or len(inst_group) <= 1:
            return None
        cache_key = (int(acc_id), tuple(int(i) for i in inst_group))
        if cache_key not in linked_group_rows_cache:
            marks = ",".join("?" for _ in inst_group)
            linked_group_rows_cache[cache_key] = conn.execute(
                f"""
                SELECT le.id, le.instrument_id, le.event_type, le.trade_date, le.quantity,
                       le.amount, le.detail, le.occurrence_index
                FROM ledger_events le
                WHERE le.account_id = ? AND le.source_kind = ? AND le.instrument_id IN ({marks})
                  AND le.event_type != 'REVERSAL'
                  AND NOT EXISTS (
                      SELECT 1 FROM ledger_events rev
                      WHERE rev.event_type = 'REVERSAL' AND rev.related_event_id = le.id
                  )
                ORDER BY le.id
                """,
                (int(acc_id), parsed.source_kind, *inst_group),
            ).fetchall()
        for row in linked_group_rows_cache[cache_key]:
            if int(row["id"]) in used_conflict_ids:
                continue
            if current_inst_id is not None and int(row["instrument_id"]) == current_inst_id:
                continue
            if _same_trade_row(ev, row):
                return row
        return None

    # Ordinary duplicates (including a row of the same file under the old ISIN) are matched
    # before a linked-ISIN duplicate, so one held row is claimed by at most one file row.
    for ev in parsed.events:
        if ev.account_key in secondary_joint_keys:
            continue
        acc_id = existing_acc_ids.get(ev.account_key)
        if acc_id is None:
            continue
        all_key = (acc_id, ev.dedup_key)
        if all_key not in dedup_cache:
            dedup_cache[all_key] = _active_events_for_dedup_all_sources(
                conn, acc_id, ev.dedup_key
            )
        active_matches = [
            r for r in dedup_cache[all_key] if r["source_kind"] == parsed.source_kind
        ]
        if ev.occurrence_index < len(active_matches):
            used_conflict_ids.add(int(active_matches[ev.occurrence_index]["id"]))

    # Old rows that this file already confirms as duplicates are used up before any question
    # is picked. The pass runs over the whole file first because a duplicate may come after
    # the rows that clash with it.
    cover_rows_cache: dict[int, list[sqlite3.Row]] = {}
    clash_rows: dict[int, tuple[list[sqlite3.Row], list[sqlite3.Row]]] = {}
    for row_idx, ev in enumerate(parsed.events):
        acc = acc_by_key[ev.account_key]
        inst = parsed.instruments[ev.instrument_key]
        if ev.account_key in secondary_joint_keys:
            continue
        acc_id = existing_acc_ids.get(ev.account_key)
        eff_pan = effective_pan_by_key.get(ev.account_key)
        inst_row = _cached_inst_row(inst)
        inst_group = _group_for(int(inst_row["id"])) if inst_row is not None else None
        if ignored_list and (
            match_ignored_instrument(
                ignored_list,
                existing_instrument_id=int(inst_row["id"]) if inst_row is not None else None,
                isin=inst.isin,
                amfi_code=inst.amfi_code,
                ticker=inst.ticker,
                kind=inst.kind,
            )
            is not None
        ):
            continue
        if acc_id is not None:
            all_key = (acc_id, ev.dedup_key)
            if all_key not in dedup_cache:
                dedup_cache[all_key] = _active_events_for_dedup_all_sources(
                    conn, acc_id, ev.dedup_key
                )
            all_matches = dedup_cache[all_key]
            active_matches = [
                r for r in all_matches if r["source_kind"] == parsed.source_kind
            ]
            if ev.occurrence_index < len(active_matches):
                used_conflict_ids.add(int(active_matches[ev.occurrence_index]["id"]))
                continue
            ckey = (parsed.source_kind, acc_id, ev.dedup_key)
            if ckey not in suppressed_cache:
                suppressed_cache[ckey] = _user_suppressed_count_for_dedup(
                    conn, parsed.source_kind, acc_id, ev.dedup_key
                )
            if ev.occurrence_index < len(active_matches) + suppressed_cache[ckey]:
                continue
            matched_other = _same_dedup_conflict_from_other_source(
                parsed.source_kind, ev, all_matches
            )
            if matched_other is not None and not ev.detail.get(
                "cdsl_depository_txn"
            ) and not (
                ev.detail.get("opening_balance_only")
                or ev.detail.get("demat_opening_balance")
            ):
                used_conflict_ids.add(int(matched_other["id"]))
                continue
        is_opening_only = bool(
            ev.detail.get("opening_balance_only") or ev.detail.get("demat_opening_balance")
        )
        if eff_pan and inst_row is not None and not is_opening_only:
            cover_rows = _covering_folio_duplicates(
                conn,
                eff_pan,
                int(inst_row["id"]),
                acc,
                ev,
                existing_acc_ids.get(ev.account_key),
                group_ids=inst_group,
            )
            cover_rows_cache[row_idx] = cover_rows
            if cover_rows:
                used_conflict_ids.add(int(cover_rows[0]["id"]))
                continue
        # Depository rows are settled against broker trades by the settlement rule, not matched
        # row by row here (issue #14).
        if inst_row is None or is_opening_only or ev.detail.get("cdsl_depository_txn"):
            continue
        linked_dup = _linked_isin_duplicate_row(
            ev, acc_id, inst_group, int(inst_row["id"]) if inst_row is not None else None
        )
        if linked_dup is not None:
            linked_duplicate_rows[row_idx] = int(linked_dup["id"])
            used_conflict_ids.add(int(linked_dup["id"]))
            continue
        if acc_id is not None:
            same_key = (
                acc_id,
                int(inst_row["id"]),
                tuple(inst_group) if inst_group is not None else (),
                ev.trade_date,
                ev.event_type,
                ev.dedup_key,
                str((ev.detail or {}).get("trade_id") or "").strip(),
            )
            own_rows = same_day_conflict_cache.get(same_key)
            if own_rows is None:
                own_rows = _same_day_conflicts(
                    conn, acc_id, int(inst_row["id"]), ev, group_ids=inst_group
                )
                same_day_conflict_cache[same_key] = own_rows
        else:
            own_rows = []
        if eff_pan:
            cross_key = (
                eff_pan,
                int(inst_row["id"]),
                tuple(inst_group) if inst_group is not None else (),
                acc_id,
                ev.trade_date,
                ev.event_type,
                abs(ev.quantity),
                abs(ev.amount),
                bool(
                    ev.detail.get("opening_balance_only")
                    or ev.detail.get("demat_opening_balance")
                ),
            )
            other_rows = cross_source_conflict_cache.get(cross_key)
            if other_rows is None:
                other_rows = _cross_source_conflicts(
                    conn, eff_pan, int(inst_row["id"]), acc_id, ev, group_ids=inst_group
                )
                cross_source_conflict_cache[cross_key] = other_rows
        else:
            other_rows = []
        if own_rows or other_rows:
            clash_rows[row_idx] = (own_rows, other_rows)

    # One stored row explains at most one row of this file, and one file row uses at most one
    # stored row. Include the skip records this same file already has, but never another file's.
    picked: dict[int, tuple[sqlite3.Row, bool]] = {}
    reserved_ids = set(used_conflict_ids)
    if existing_file is not None and clash_rows:
        existing_id = int(existing_file["id"])
        remembered = conn.execute(
            """
            SELECT sc.incoming_fingerprint, sc.ledger_fingerprint
            FROM skipped_conflicts sc
            JOIN import_files f ON f.id = sc.import_file_id AND f.status = 'committed'
            WHERE sc.import_file_id = ?
            ORDER BY sc.id
            """,
            (existing_id,),
        ).fetchall()
        if remembered:
            fp_by_row: dict[str, list[int]] = defaultdict(list)
            for row_idx in clash_rows:
                ev = parsed.events[row_idx]
                fp_by_row[
                    incoming_fingerprint(ev, partner=event_partners.get(id(ev)))
                ].append(row_idx)
            ledger_fps: dict[int, str | None] = {}
            fixed_stored: set[int] = set()
            for mem in remembered:
                for row_idx in fp_by_row.get(str(mem["incoming_fingerprint"]), ()):
                    if row_idx in picked:
                        continue
                    own_rows, other_rows = clash_rows[row_idx]
                    for own_flag, rows in ((True, own_rows), (False, other_rows)):
                        for row in rows:
                            sid = int(row["id"])
                            if sid in reserved_ids or sid in fixed_stored:
                                continue
                            if sid not in ledger_fps:
                                found = active_ledger_fingerprint(conn, sid)
                                ledger_fps[sid] = found[0] if found is not None else None
                            if ledger_fps[sid] == str(mem["ledger_fingerprint"]):
                                picked[row_idx] = (row, own_flag)
                                fixed_stored.add(sid)
                                reserved_ids.add(sid)
                                break
                        if row_idx in picked:
                            break
    entries = [
        (row_idx, parsed.events[row_idx], own_rows, other_rows)
        for row_idx, (own_rows, other_rows) in clash_rows.items()
        if row_idx not in picked
    ]
    if entries:
        for row_idx, chosen in _best_conflict_assignment(entries, reserved_ids).items():
            picked[row_idx] = chosen

    for row_idx, ev in enumerate(parsed.events):
        acc = acc_by_key[ev.account_key]
        inst = parsed.instruments[ev.instrument_key]
        target = account_identities.get(ev.account_key)
        if target and target != (acc.kind, acc.institution, acc.external_id):
            acc_label = format_account_label(target[1], target[2], target[0])
        else:
            acc_label = format_account_label(acc.institution, acc.external_id, acc.kind)

        if ev.account_key in secondary_joint_keys:
            diff_events.append(
                DiffEvent(
                    status="duplicate",
                    reason="Secondary joint-holder CAS copy (attributed to first holder PAN)",
                    account_key=ev.account_key,
                    account_label=acc_label,
                    instrument_key=ev.instrument_key,
                    instrument_name=inst.name,
                    isin=inst.isin,
                    event_type=ev.event_type,
                    trade_date=ev.trade_date,
                    quantity=ev.quantity,
                    price=ev.price,
                    amount=ev.amount,
                    fees=ev.fees,
                    dedup_key=ev.dedup_key,
                    occurrence_index=ev.occurrence_index,
                    event=ev,
                    row_index=row_idx,
                    conflicting_event_id=None,
                )
            )
            continue

        acc_id = existing_acc_ids.get(ev.account_key)
        eff_pan = effective_pan_by_key.get(ev.account_key)
        status = "new"
        reason = "New transaction"
        conflicting_id: int | None = None
        held_id: int | None = None
        skipped_before_flag = False
        inst_row = _cached_inst_row(inst)
        inst_group = _group_for(int(inst_row["id"])) if inst_row is not None else None

        ignored_hit = match_ignored_instrument(
            ignored_list,
            existing_instrument_id=int(inst_row["id"]) if inst_row is not None else None,
            isin=inst.isin,
            amfi_code=inst.amfi_code,
            ticker=inst.ticker,
            kind=inst.kind,
        )
        if ignored_hit is not None:
            ignored_inst_keys.add(ev.instrument_key)
            ignored_ev_counts[inst.name] = ignored_ev_counts.get(inst.name, 0) + 1
            diff_events.append(
                DiffEvent(
                    status="duplicate",
                    reason="Ignored instrument (manage in Settings → System & Backups)",
                    account_key=ev.account_key,
                    account_label=acc_label,
                    instrument_key=ev.instrument_key,
                    instrument_name=inst.name,
                    isin=inst.isin,
                    event_type=ev.event_type,
                    trade_date=ev.trade_date,
                    quantity=ev.quantity,
                    price=ev.price,
                    amount=ev.amount,
                    fees=ev.fees,
                    dedup_key=ev.dedup_key,
                    occurrence_index=ev.occurrence_index,
                    event=ev,
                    row_index=row_idx,
                    conflicting_event_id=None,
                )
            )
            continue

        covering_duplicate = False
        clashing: list[int] = []
        if acc_id is not None:
            all_key = (acc_id, ev.dedup_key)
            if all_key not in dedup_cache:
                dedup_cache[all_key] = _active_events_for_dedup_all_sources(
                    conn, acc_id, ev.dedup_key
                )
            all_matches = dedup_cache[all_key]
            active_matches = [
                r for r in all_matches if r["source_kind"] == parsed.source_kind
            ]
            if ev.occurrence_index < len(active_matches):
                status = "duplicate"
                held_id = int(active_matches[ev.occurrence_index]["id"])
                reason = f"Matches existing ledger event #{held_id}."
                reason = _epf_duplicate_reason(conn, ev, held_id, reason)
            else:
                ckey = (parsed.source_kind, acc_id, ev.dedup_key)
                if ckey not in suppressed_cache:
                    suppressed_cache[ckey] = _user_suppressed_count_for_dedup(
                        conn, parsed.source_kind, acc_id, ev.dedup_key
                    )
                if ev.occurrence_index < len(active_matches) + suppressed_cache[ckey]:
                    status = "duplicate"
                    reason = "Previously deleted or edited by user"
                else:
                    matched_other = _same_dedup_conflict_from_other_source(
                        parsed.source_kind, ev, all_matches
                    )
                    if matched_other is not None and not ev.detail.get(
                        "cdsl_depository_txn"
                    ) and not (
                        ev.detail.get("opening_balance_only")
                        or ev.detail.get("demat_opening_balance")
                    ):
                        status = "conflict"
                        conflicting_id = int(matched_other["id"])
                        clashing = [conflicting_id]
                        other_file = redact_text(
                            str(matched_other["filename"] or matched_other["source_kind"])
                        )
                        reason = (
                            f"Same trade is already in {other_file} "
                            f"(#{conflicting_id})."
                        )

        is_opening_only = bool(
            ev.detail.get("opening_balance_only") or ev.detail.get("demat_opening_balance")
        )
        if (
            status == "new"
            and eff_pan
            and inst_row is not None
            and not is_opening_only
        ):
            cover_rows = cover_rows_cache.get(row_idx)
            if cover_rows is None:
                cover_rows = _covering_folio_duplicates(
                    conn,
                    eff_pan,
                    int(inst_row["id"]),
                    acc,
                    ev,
                    existing_acc_ids.get(ev.account_key),
                    group_ids=inst_group,
                )
            if cover_rows:
                crow = cover_rows[0]
                status = "duplicate"
                held_id = int(crow["id"])
                covering_duplicate = True
                reason = redact_text(
                    f"Same transaction in covering folio {crow['institution']} · "
                    f"{crow['external_id']} (#{crow['id']})"
                )
        if status == "new" and row_idx in linked_duplicate_rows:
            held_id = linked_duplicate_rows[row_idx]
            status = "duplicate"
            reason = f"Matches existing ledger event #{held_id}."
        if status == "new" and row_idx in picked:
            named, from_own_account = picked[row_idx]
            own_rows, other_rows = clash_rows[row_idx]
            status = "conflict"
            conflicting_id = int(named["id"])
            clashing = list(
                dict.fromkeys(
                    [conflicting_id, *(int(row["id"]) for row in [*own_rows, *other_rows])]
                )
            )
            if from_own_account:
                reason = (
                    f"Same-day {ev.event_type} exists (#{named['id']}: "
                    f"{named['quantity']} units, ₹{named['amount']})"
                )
            else:
                other_lbl = redact_text(f"{named['institution']} · {named['external_id']}")
                reason = (
                    f"Cross-source match in {other_lbl} (#{named['id']} on {named['trade_date']}: "
                    f"{named['quantity']} units, ₹{named['amount']})"
                )

        if status == "conflict" and clashing:
            decision_pan = account_pans.get(ev.account_key) or ""
            decision_identity = account_identities[ev.account_key]
            checked_ids = (
                [int(conflicting_id)] if conflicting_id is not None else clashing
            )
            if _conflict_was_skipped(
                conn,
                pan=decision_pan,
                account_identity=decision_identity,
                incoming_fp=incoming_fingerprint(ev, partner=event_partners.get(id(ev))),
                clashing_ids=checked_ids,
            ):
                skipped_before_flag = True
                reason = (
                    f"Skipped before: same as existing ledger event #{conflicting_id}; "
                    "choose again to keep both or replace it."
                )

        diff_events.append(
            DiffEvent(
                status=status,
                reason=reason,
                account_key=ev.account_key,
                account_label=acc_label,
                instrument_key=ev.instrument_key,
                instrument_name=inst.name,
                isin=inst.isin,
                event_type=ev.event_type,
                trade_date=ev.trade_date,
                quantity=ev.quantity,
                price=ev.price,
                amount=ev.amount,
                fees=ev.fees,
                dedup_key=ev.dedup_key,
                occurrence_index=ev.occurrence_index,
                event=ev,
                row_index=row_idx,
                conflicting_event_id=conflicting_id,
                clashing_event_ids=tuple(clashing),
                held_duplicate=status == "duplicate" and not covering_duplicate,
                linked_duplicate=row_idx in linked_duplicate_rows,
                held_event_id=held_id,
                skipped_before=skipped_before_flag,
            )
        )
        if status == "new":
            incoming_rows.append(
                IncomingRow(
                    row_index=row_idx,
                    event=ev,
                    pan=eff_pan or assumed_pan,
                    instrument_id=int(inst_row["id"]) if inst_row is not None else None,
                    account_identity=account_identities[ev.account_key],
                    instrument_name=inst.name,
                    isin=inst.isin,
                    instrument_kind=inst.kind,
                )
            )

    filtered_snapshots = []
    ignored_snap_count = 0
    ignored_snap_names: set[str] = set()
    for snap in parsed.snapshots:
        snap_inst = parsed.instruments.get(snap.instrument_key)
        if snap.instrument_key in ignored_inst_keys:
            ignored_snap_count += 1
            if snap_inst:
                ignored_snap_names.add(snap_inst.name)
            continue
        if ignored_list and snap_inst is not None:
            snap_inst_row = _find_existing_instrument(conn, snap_inst)
            if (
                match_ignored_instrument(
                    ignored_list,
                    existing_instrument_id=int(snap_inst_row["id"]) if snap_inst_row is not None else None,
                    isin=snap_inst.isin,
                    amfi_code=snap_inst.amfi_code,
                    ticker=snap_inst.ticker,
                    kind=snap_inst.kind,
                )
                is not None
            ):
                ignored_snap_count += 1
                ignored_snap_names.add(snap_inst.name)
                continue
        filtered_snapshots.append(snap)

    if ignored_ev_counts or ignored_snap_count:
        tot_ev = sum(ignored_ev_counts.values())
        names = sorted(set(ignored_ev_counts.keys()) | ignored_snap_names)
        warnings.append(
            f"Skipped {tot_ev} event(s) and {ignored_snap_count} snapshot(s) for ignored instrument(s): "
            f"{', '.join(names)} (manage in Settings → System & Backups)."
        )

    settled_depository, depository_groups, diff_events = _preview_depository_groups(
        conn,
        parsed=parsed,
        file_sha256=file_sha,
        filename=filename,
        already_imported=already_imported,
        existing_import_id=int(existing_file["id"]) if existing_file else None,
        unconfirmed=unconfirmed,
        diff_events=diff_events,
        snapshots=filtered_snapshots,
        warnings=warnings,
        incoming_rows=incoming_rows,
        effective_pan_by_key=effective_pan_by_key,
        assumed_pan=assumed_pan,
        force_reparse=force_reparse,
        ask_depository=ask_depository,
        account_overrides=overrides,
        confirmations=confirmations,
        account_pins=pins,
    )

    safe_diff_events = [
        dataclasses.replace(
            d,
            reason=redact_text(d.reason),
            instrument_name=redact_text(d.instrument_name),
            account_label=redact_text(d.account_label),
        )
        for d in diff_events
    ]
    safe_groups = [
        dataclasses.replace(
            g,
            instrument_name=redact_text(g.instrument_name),
            reason=redact_text(g.reason),
        )
        for g in depository_groups
    ]
    safe_settled = [
        dataclasses.replace(
            st,
            reason=redact_text(st.reason),
            account_label=redact_text(st.account_label),
        )
        for st in settled_depository
    ]
    return ImportPreview(
        last_event_id=last_event_id,
        file_sha256=file_sha,
        filename=filename,
        source_kind=parsed.source_kind,
        parser_version=parsed.parser_version,
        already_imported=already_imported,
        existing_import_id=int(existing_file["id"]) if existing_file else None,
        accounts=parsed.accounts,
        instruments=parsed.instruments,
        unconfirmed_accounts=unconfirmed,
        diff_events=safe_diff_events,
        snapshots=filtered_snapshots,
        warnings=[redact_text(w) for w in warnings],
        settled_depository=safe_settled,
        depository_groups=safe_groups,
        account_overrides=dict(overrides),
        column_mapping=parsed.column_mapping,
        used_saved_mapping=bool(
            isinstance(parsed.column_mapping, dict)
            and parsed.column_mapping.get("used_saved_mapping")
        ),
        account_pins=dict(pins),
    )

def _dry_run_import(
    conn: sqlite3.Connection,
    preview_stub: ImportPreview,
    *,
    answer: str,
    pan_confirmations: Mapping[str, str],
    force_reparse: bool,
    pre_live_override: LiveState | None = None,
    snapshot_as_of: date | None = None,
    inspect: Callable[[_RunOutcome], None] | None = None,
    account_overrides: Mapping[str, int] | None = None,
    account_pins: Mapping[str, int] | None = None,
) -> _RunOutcome:
    sp = f"chavanni_preview_{answer}"
    conn.execute(f"SAVEPOINT {sp}")
    try:
        outcome = _import_transaction(
            conn,
            preview_stub,
            now=datetime.now(UTC).isoformat(),
            pan_confirmations=pan_confirmations,
            include_conflicts=False,
            resolutions={},
            group_answers={},
            account_overrides=account_overrides or {},
            account_pins=account_pins or {},
            force_reparse=force_reparse,
            dry_run=True,
            dry_run_answer=answer,
            pre_live_override=pre_live_override,
            snapshot_as_of=snapshot_as_of,
        )
        if inspect is not None:
            inspect(outcome)
    except BaseException:
        conn.execute(f"ROLLBACK TO {sp}")
        conn.execute(f"RELEASE {sp}")
        raise
    else:
        conn.execute(f"ROLLBACK TO {sp}")
        conn.execute(f"RELEASE {sp}")
        return outcome


_CASH_KINDS = frozenset({"epf", "ppf"})


def _delta_words(change: Decimal, kind: str | None = None) -> str:
    if kind in _CASH_KINDS:
        def money(v: Decimal) -> str:
            places = 0 if v == v.to_integral_value() else 2
            return format_inr_text(v, places)

        if change > Decimal("0"):
            return f"adds {money(change)}"
        if change < Decimal("0"):
            return f"removes {money(abs(change))}"
        return "leaves the balance unchanged"
    if change > Decimal("0"):
        return f"adds {qty_text(change)} units"
    if change < Decimal("0"):
        return f"removes {qty_text(abs(change))} units"
    return "leaves holdings unchanged"


def _holding_change_notices(
    affected: list[
        tuple[str, Decimal, Decimal, str | None, Decimal, Decimal, Decimal]
    ],
) -> list[str]:
    """Describe holding deltas as positions and before/after quantities, not unit counts."""
    if not affected:
        return []

    def summary(changes: list[Decimal]) -> str:
        increased = sum(1 for value in changes if value > 0)
        decreased = sum(1 for value in changes if value < 0)
        unchanged = sum(1 for value in changes if value == 0)
        parts = []
        if increased:
            verb = "increases" if increased == 1 else "increase"
            parts.append(f"{increased} holding{'s' if increased != 1 else ''} {verb}")
        if decreased:
            verb = "decreases" if decreased == 1 else "decrease"
            parts.append(f"{decreased} holding{'s' if decreased != 1 else ''} {verb}")
        if unchanged:
            parts.append(f"{unchanged} unchanged")
        return ", ".join(parts)

    added = [item[1] for item in affected]
    skipped = [item[2] for item in affected]
    notices: list[str] = []
    if all(a == s for a, s in zip(added, skipped, strict=True)):
        notices.append(f"Holdings change: {summary(added)}.")
    else:
        notices.append(
            f"Holdings change if added: {summary(added)}; if skipped: {summary(skipped)}."
        )

    # Keep large statement previews readable: summarize bulk changes instead of emitting
    # hundreds of per-holding warnings. Small imports retain the requested before/after detail.
    if len(affected) > 5:
        return notices

    for name, add_delta, skip_delta, kind, before, after_add, after_skip in affected:
        measure = "balance" if kind in _CASH_KINDS else "units"
        before_text = qty_text(before)
        add_text = qty_text(after_add)
        if add_delta == skip_delta:
            notices.append(
                f"{name}: {before_text} → {add_text} {measure} "
                f"({_delta_words(add_delta, kind)})."
            )
        else:
            skip_text = qty_text(after_skip)
            notices.append(
                f"{name}: if added, {before_text} → {add_text} {measure}; "
                f"if skipped, {before_text} → {skip_text} {measure}."
            )
    return notices


def _change_sentence(add: Decimal, skip: Decimal) -> str:
    if add == skip:
        if add == Decimal("0"):
            return "Holdings unchanged."
        return f"The holding {_delta_words(add)}."
    return (
        f"If added, the holding {_delta_words(add)}; "
        f"if skipped, the holding {_delta_words(skip)}."
    )


def _statement_note(units: Decimal, explained: Decimal) -> str:
    return (
        f"Statement says {qty_text(units)} units, {qty_text(explained)} already in your records."
    )


def _outcome_row_state(
    outcome: _RunOutcome, row_index: int
) -> tuple[Decimal, Decimal, str] | None:
    if outcome.captured is None:
        return None
    live = outcome.captured.live
    eid = outcome.inserted_event_ids.get(row_index)
    if eid is None:
        return None
    ev = live.events_by_id.get(eid)
    if ev is None:
        return None
    match = live.matches.get(eid)
    settled = match.settled if match is not None else Decimal("0")
    remainder = max(Decimal("0"), abs(ev.quantity) - settled)
    allocs = match.allocations if match is not None else ()
    return settled, remainder, trade_text(allocs, live.events_by_id, live.labels)

def _preview_depository_groups(
    conn: sqlite3.Connection,
    *,
    parsed: ParsedStatement,
    file_sha256: str,
    filename: str,
    already_imported: bool,
    existing_import_id: int | None,
    unconfirmed: list[UnconfirmedAccount],
    diff_events: list[DiffEvent],
    snapshots: list[ParsedSnapshot],
    warnings: list[str],
    incoming_rows: list[IncomingRow],
    effective_pan_by_key: Mapping[str, str | None],
    assumed_pan: str | None,
    force_reparse: bool,
    ask_depository: bool = True,
    account_overrides: Mapping[str, int] | None = None,
    confirmations: Mapping[str, str] | None = None,
    account_pins: Mapping[str, int] | None = None,
) -> tuple[list[SettledDepositoryRow], list[DepositoryGroupPreview], list[DiffEvent]]:
    """Run the real import transaction (add, then skip) inside savepoints and roll back."""
    if not ask_depository and not any(_is_depository_event(r.event) for r in incoming_rows):
        return [], [], list(diff_events)
    stub = ImportPreview(
        file_sha256=file_sha256,
        filename=filename,
        source_kind=parsed.source_kind,
        parser_version=parsed.parser_version,
        already_imported=already_imported,
        existing_import_id=existing_import_id,
        accounts=parsed.accounts,
        instruments=parsed.instruments,
        unconfirmed_accounts=unconfirmed,
        diff_events=list(diff_events),
        snapshots=list(snapshots),
        warnings=list(warnings),
        settled_depository=[],
        depository_groups=[],
        account_overrides=dict(account_overrides or {}),
        account_pins=dict(account_pins or {}),
    )
    as_of = today_ist()
    potential: dict[str, tuple[str, int | None]] = {}
    for row in incoming_rows:
        ev = row.event
        if not _is_depository_event(ev) or not row.pan:
            continue
        gkey = f"{row.pan}:{ev.instrument_key}"
        if gkey not in potential:
            inst = parsed.instruments.get(ev.instrument_key)
            existing = _find_existing_instrument(conn, inst) if inst is not None else None
            potential[gkey] = (
                row.pan,
                int(existing["id"]) if existing is not None else None,
            )
    relevant_ids = _with_corporate_action_counterparts(
        conn,
        {
            int(row.instrument_id)
            for row in incoming_rows
            if row.instrument_id is not None
        }
        | {int(iid) for _pan, iid in potential.values() if iid is not None},
    )
    dry_confirmations: dict[str, str] = {}
    overrides = account_overrides or {}
    pins = account_pins or {}
    requested = confirmations or {}
    for acc in parsed.accounts:
        if acc.account_key in overrides or acc.account_key in pins:
            pan = requested.get(acc.account_key) or acc.detected_pan
        else:
            pan = effective_pan_by_key.get(acc.account_key) or assumed_pan
        if pan:
            dry_confirmations[acc.account_key] = str(pan).upper()

    own_sources = own_demat_credit_sources(incoming_rows, load_accounts(conn))
    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN IMMEDIATE")
    try:
        from chavanni.core.ledger.engine import load_ledger, replay_lots

        existing_ids = set(relevant_ids)
        for inst in parsed.instruments.values():
            row = _find_existing_instrument(conn, inst)
            if row is not None:
                existing_ids.add(int(row["id"]))
        existing_ids = _with_corporate_action_counterparts(conn, existing_ids)
        before_ledger = (
            load_ledger(conn, as_of=as_of, instrument_ids=sorted(existing_ids))
            if existing_ids and not already_imported
            else None
        )
        after_capture: dict[str, tuple[object | None, dict[int, int]]] = {}

        def _capture_after(kind: str) -> Callable[[_RunOutcome], None]:
            def capture(out: _RunOutcome) -> None:
                ids = set(existing_ids)
                for inst in parsed.instruments.values():
                    row = _find_existing_instrument(conn, inst)
                    if row is not None:
                        ids.add(int(row["id"]))
                ids = _with_corporate_action_counterparts(conn, ids)
                after_ledger = (
                    load_ledger(conn, as_of=as_of, instrument_ids=sorted(ids)) if ids else None
                )
                new_rows: dict[int, int] = {}
                file_id = out.result.import_file_id
                for r in conn.execute(
                    "SELECT id, origin FROM ledger_events WHERE import_file_id = ? "
                    "AND event_type = 'OPENING_LOT'",
                    (file_id,),
                ):
                    origin_text = str(r["origin"] or "")
                    if origin_text.startswith("c") and ":" in origin_text:
                        try:
                            new_rows[int(origin_text.split(":", 1)[1])] = int(r["id"])
                        except ValueError:
                            pass
                after_capture[kind] = (after_ledger, new_rows)

            return capture

        baseline_live: LiveState | None = None
        baseline_snapshots: dict[str, GroupSnapshot] = {}
        if potential:
            baseline = capture_state(conn, potential, sorted(relevant_ids), as_of=as_of)
            baseline_live = baseline.live
            baseline_snapshots = baseline.snapshots
        add_out = _dry_run_import(
            conn,
            stub,
            answer="add",
            pan_confirmations=dry_confirmations,
            force_reparse=force_reparse,
            pre_live_override=baseline_live,
            snapshot_as_of=as_of,
            inspect=_capture_after("add"),
            account_overrides=overrides,
            account_pins=pins,
        )
        if potential or add_out.groups:
            skip_out = _dry_run_import(
                conn,
                stub,
                answer="skip",
                pan_confirmations=dry_confirmations,
                force_reparse=force_reparse,
                pre_live_override=baseline_live,
                snapshot_as_of=as_of,
                inspect=_capture_after("skip"),
                account_overrides=overrides,
                account_pins=pins,
            )
        else:
            skip_out = add_out

        groups_by_key: dict[str, DepositoryGroupPreview] = {}
        row_group: dict[int, str] = {}
        add_live = add_out.captured.live if add_out.captured is not None else None
        skip_live = skip_out.captured.live if skip_out.captured is not None else None
        _ = skip_live
        for gkey, ginfo in add_out.groups.items():
            base_snap = baseline_snapshots.get(gkey, GroupSnapshot())
            add_snap = add_out.snapshots.get(gkey, GroupSnapshot())
            skip_ginfo = skip_out.groups.get(gkey)
            skip_snap = skip_out.snapshots.get(gkey, add_snap if not skip_ginfo else GroupSnapshot())
            settled_identities: set[tuple[object, ...]] = set()
            has_unsettled_incoming = False
            if add_live is not None:
                for ridx in ginfo.row_indices:
                    eid = add_out.inserted_event_ids.get(ridx)
                    if eid is None:
                        has_unsettled_incoming = True
                        continue
                    ev = add_live.events_by_id.get(eid)
                    if ev is None or not is_depository_row(ev):
                        continue
                    match = add_live.matches.get(eid)
                    settled_qty = match.settled if match is not None else Decimal("0")
                    if settled_qty < abs(ev.quantity):
                        # Partial and unmatched incoming rows stay in the snapshot comparison:
                        # they must produce a question even when a credit and a debit cancel.
                        has_unsettled_incoming = True
                        continue
                    acc = add_live.accounts.get(ev.account_id)
                    if acc is not None:
                        settled_identities.add(depository_event_identity(ev, acc))
            effective_add = snapshot_without_rows(add_snap, settled_identities)
            needs_question = bool(ginfo.has_broker_trades) and (
                has_unsettled_incoming or effective_add != base_snap
            )
            if needs_question and add_snap == skip_snap:
                needs_question = False
            add_change = add_snap.units - base_snap.units
            skip_change = skip_snap.units - base_snap.units
            all_indices = tuple(sorted(ginfo.row_indices))
            skip_ids = (
                tuple(sorted(skip_ginfo.kept_row_indices))
                if skip_ginfo is not None
                else all_indices
            )
            dep_rows = [r for r in incoming_rows if r.row_index in set(all_indices)]
            suggested_answer: str | None = None
            if needs_question:
                dropped = [r for r in dep_rows if r.row_index not in set(skip_ids)]
                qkind = group_question_kind(dep_rows, dropped)
                base_reason = group_reason(ginfo.instrument_name, qkind, add_change - skip_change)
                reason = f"{base_reason} {_change_sentence(add_change, skip_change)}"
                if qkind == QUESTION_CREDIT and own_sources and before_ledger is not None:
                    own_rows = [r for r in (dropped or dep_rows) if r.row_index in own_sources]
                    # Only when the file says nothing else about this share, such as a bonus.
                    if own_rows and len(own_rows) == len(dep_rows):
                        own_accounts = {
                            own_sources[r.row_index].id: own_sources[r.row_index]
                            for r in own_rows
                        }
                        if own_demat_held_units(
                            before_ledger,
                            [
                                (
                                    own_sources[r.row_index].id,
                                    r.event.trade_date,
                                    abs(r.event.quantity),
                                )
                                for r in own_rows
                            ],
                            ginfo.instrument_id,
                        ):
                            suggested_answer = "skip"
                            labels = [
                                format_account_label(a.institution, a.external_id, a.kind)
                                for a in own_accounts.values()
                            ]
                            reason = own_demat_question_reason(
                                ginfo.instrument_name,
                                add_change - skip_change,
                                ", ".join(labels),
                            )
            else:
                qkind = None
                # A group without a question always stores all its rows.
                skip_ids = all_indices
                skip_snap = add_snap
                skip_change = add_change
                reason = (
                    f"This file leaves holdings unchanged for {ginfo.instrument_name}."
                    if add_change == Decimal("0")
                    else f"This file {_delta_words(add_change)} of {ginfo.instrument_name}."
                )
            groups_by_key[gkey] = DepositoryGroupPreview(
                group_key=gkey,
                pan=ginfo.pan,
                instrument_key=ginfo.instrument_key,
                instrument_name=ginfo.instrument_name,
                isin=ginfo.isin,
                row_indices=all_indices,
                add_units=add_change,
                skip_units=skip_change,
                skip_row_indices=skip_ids,
                question_kind=qkind,
                reason=reason,
                has_broker_trades=ginfo.has_broker_trades,
                add_snapshot=add_snap,
                skip_snapshot=skip_snap,
                suggested_answer=suggested_answer,
            )
            for ridx in all_indices:
                row_group[ridx] = gkey

        updated_diffs = list(diff_events)
        for idx, d in enumerate(updated_diffs):
            if d.status != "new":
                continue
            gkey = row_group.get(d.row_index)
            if gkey is None:
                continue
            ginfo = add_out.groups[gkey]
            group_preview = groups_by_key[gkey]
            if not ginfo.has_broker_trades:
                updated_diffs[idx] = dataclasses.replace(
                    d,
                    reason=(
                        f"New transaction. {_change_sentence(group_preview.add_units, group_preview.skip_units)}"
                    ),
                )
                continue
            skip_state = None
            if d.row_index in set(group_preview.skip_row_indices):
                skip_state = _outcome_row_state(skip_out, d.row_index) or _outcome_row_state(
                    add_out, d.row_index
                )
            full_skip = (
                skip_state is not None
                and skip_state[1] <= Decimal("0")
                and skip_state[0] >= abs(d.quantity)
            )
            if d.row_index in set(group_preview.skip_row_indices) and full_skip:
                _settled, remainder, alloc_text = skip_state
                row_reason = (
                    f"Settles existing broker trades: {alloc_text}. "
                    f"{_change_sentence(group_preview.add_units, group_preview.skip_units)}"
                )
                settled_qty = max(Decimal("0"), abs(d.quantity) - remainder)
                updated_diffs[idx] = dataclasses.replace(
                    d,
                    status="settles",
                    reason=row_reason,
                    settled_quantity=settled_qty,
                    question_kind=None,
                    group_key=gkey,
                )
            else:
                add_state = _outcome_row_state(add_out, d.row_index)
                if add_state is not None:
                    _settled, add_remainder, _alloc = add_state
                    settled_qty = max(Decimal("0"), abs(d.quantity) - add_remainder)
                else:
                    settled_qty = Decimal("0")
                updated_diff = dataclasses.replace(
                    d,
                    status="question",
                    reason=group_preview.reason,
                    settled_quantity=settled_qty,
                    question_kind=group_preview.question_kind or QUESTION_CREDIT,
                    group_key=gkey,
                )
                updated_diffs[idx] = updated_diff

        # Preview changes: holdings after minus holdings before from the same replay, plus the
        # statement balances whose counted units change. The dry runs above already hold the
        # committed state inside their savepoints.
        if not already_imported and "add" in after_capture:
            add_ledger, add_new_rows = after_capture["add"]
            skip_ledger, skip_new_rows = after_capture.get("skip", after_capture["add"])

            def _opening_map(ledger_obj) -> dict[int, object]:
                if ledger_obj is None:
                    return {}
                return {
                    ev.id: ev
                    for ev in ledger_obj.events
                    if ev.event_type == "OPENING_LOT" and ev.statement_units is not None
                }

            def _opening_lines(ledger_obj, new_rows: dict[int, int]):
                if ledger_obj is None:
                    return []
                before_open = _opening_map(before_ledger)
                after_open = _opening_map(ledger_obj)
                lines: list[tuple[int | None, str, str, Decimal]] = []
                for eid, ev in after_open.items():
                    acc = ledger_obj.accounts.get(ev.account_id)
                    inst_obj = ledger_obj.instruments.get(ev.instrument_id)
                    label = format_account_label(acc.institution, acc.external_id, acc.kind) if acc else "account"
                    name = inst_obj.name if inst_obj else "holding"
                    q = ev.statement_units or ZERO_DEC
                    explained = ev.statement_explained or ZERO_DEC
                    added = abs(ev.quantity)
                    old_ev = before_open.get(eid)
                    row_index = next((ri for ri, nid in new_rows.items() if nid == eid), None)
                    if old_ev is not None:
                        old_added = abs(old_ev.quantity)
                        if old_added != added:
                            removed = old_added - added
                            if removed > 0:
                                line = (
                                    f"Opening balance in {label} for {name} on {ev.trade_date.isoformat()}: "
                                    f"removes {qty_text(removed)} units from the balance counted "
                                    f"({_statement_note(q, explained)} It now adds {qty_text(added)} units.)"
                                )
                                lines.append((None, line, "lowered", removed))
                            else:
                                line = (
                                    f"Opening balance in {label} for {name} on {ev.trade_date.isoformat()}: "
                                    f"adds {qty_text(-removed)} more units ({_statement_note(q, explained)} "
                                    f"It now adds {qty_text(added)} units.)"
                                )
                                lines.append((None, line, "raised", -removed))
                    else:
                        if added <= ZERO_DEC and explained > q:
                            removed = explained - q
                            line = (
                                f"Opening balance in {label} for {name} on {ev.trade_date.isoformat()}: "
                                f"{_statement_note(q, explained)} Removes {qty_text(removed)} units "
                                "from the balance counted."
                            )
                            lines.append((row_index, line, "lowered", removed))
                            continue
                        if added <= ZERO_DEC:
                            if explained > 0:
                                line = (
                                    f"Opening balance in {label} for {name} on {ev.trade_date.isoformat()}: "
                                    f"{_statement_note(q, explained)} Already counted."
                                )
                            else:
                                line = (
                                    f"Opening balance in {label} for {name} on {ev.trade_date.isoformat()}: "
                                    f"already counted."
                                )
                        elif explained > 0:
                            line = (
                                f"Opening balance in {label} for {name} on {ev.trade_date.isoformat()}: "
                                f"{_statement_note(q, explained)} Adds {qty_text(added)} units."
                            )
                        else:
                            line = (
                                f"Opening balance in {label} for {name} on {ev.trade_date.isoformat()}: "
                                f"adds {qty_text(added)} units."
                            )
                        lines.append((row_index, line, "added" if added > ZERO_DEC else "unchanged", added))
                return lines

            def _opening_warning_lines(lines) -> list[str]:
                if len(lines) <= 5:
                    return [line for _, line, _, _ in lines]
                added_n = sum(1 for _, _, kind, _ in lines if kind == "added")
                lowered_n = sum(1 for _, _, kind, _ in lines if kind == "lowered")
                raised_n = sum(1 for _, _, kind, _ in lines if kind == "raised")
                unchanged_n = sum(1 for _, _, kind, _ in lines if kind == "unchanged")
                parts: list[str] = []
                if added_n:
                    parts.append(f"{added_n} added")
                if lowered_n:
                    parts.append(f"{lowered_n} lowered")
                if raised_n:
                    parts.append(f"{raised_n} raised")
                if unchanged_n:
                    parts.append(f"{unchanged_n} unchanged")
                return [f"Opening balances: {', '.join(parts)}."]

            add_lines = _opening_lines(add_ledger, add_new_rows)
            skip_lines = (
                _opening_lines(skip_ledger, skip_new_rows)
                if skip_ledger is not add_ledger
                else add_lines
            )
            for row_index, line, _kind, _units in add_lines:
                if row_index is not None:
                    for idx, d in enumerate(updated_diffs):
                        if d.row_index == row_index:
                            ev_obj = after_capture["add"][0]
                            after_ev = None
                            if ev_obj is not None:
                                for candidate in ev_obj.events:
                                    if candidate.id == add_new_rows.get(row_index):
                                        after_ev = candidate
                                        break
                            if after_ev is not None:
                                added_units = abs(after_ev.quantity)
                                display_amt = statement_display_amount(
                                    after_ev.statement_units, added_units, after_ev.amount
                                )
                                updated_diffs[idx] = dataclasses.replace(
                                    d,
                                    quantity=added_units,
                                    amount=display_amt,
                                    reason=line,
                                    statement_units=after_ev.statement_units,
                                    statement_explained=after_ev.statement_explained,
                                )
                            break

            def _unit_map(ledger_obj) -> dict[tuple[str | None, int], Decimal]:
                if ledger_obj is None:
                    return {}
                rep = replay_lots(ledger_obj)
                out: dict[tuple[str | None, int], Decimal] = defaultdict(lambda: ZERO_DEC)
                for (aid, iid), value in rep.units_by_acc_inst.items():
                    acc = ledger_obj.accounts.get(aid)
                    out[(acc.owner_pan if acc else None, iid)] += value
                return out

            before_units = _unit_map(before_ledger)
            add_units = _unit_map(add_ledger)
            skip_units = _unit_map(skip_ledger)
            keys = set(before_units) | set(add_units) | set(skip_units)
            if skip_ledger is not add_ledger and skip_lines != add_lines:
                warnings.extend(f"If added: {line}" for line in _opening_warning_lines(add_lines))
                warnings.extend(f"If skipped: {line}" for line in _opening_warning_lines(skip_lines))
            else:
                warnings.extend(_opening_warning_lines(add_lines))
            affected: list[tuple[str, Decimal, Decimal, str | None, Decimal, Decimal, Decimal]] = []
            for k in sorted(keys, key=lambda x: (x[0] or "", x[1])):
                d_add = add_units.get(k, ZERO_DEC) - before_units.get(k, ZERO_DEC)
                d_skip = skip_units.get(k, ZERO_DEC) - before_units.get(k, ZERO_DEC)
                if d_add == 0 and d_skip == 0:
                    continue
                name = "holding"
                kind = None
                any_ledger = add_ledger or skip_ledger
                if any_ledger is not None and k[1] in any_ledger.instruments:
                    inst_obj = any_ledger.instruments[k[1]]
                    name = inst_obj.name
                    kind = inst_obj.kind
                affected.append((
                    name,
                    d_add,
                    d_skip,
                    kind,
                    before_units.get(k, ZERO_DEC),
                    add_units.get(k, ZERO_DEC),
                    skip_units.get(k, ZERO_DEC),
                ))
            warnings.extend(_holding_change_notices(affected))
            before_messages = (
                set(statement_bonus_preview_messages(before_ledger))
                if before_ledger is not None
                else set()
            )
            if add_ledger is not None:
                for text in statement_bonus_preview_messages(add_ledger):
                    if text not in before_messages:
                        warnings.append(text)
            before_share_notes = (
                set(share_action_statement_notes(before_ledger, replay_lots(before_ledger)))
                if before_ledger is not None
                else set()
            )
            if add_ledger is not None:
                add_rep_for_notes = replay_lots(add_ledger)
                for text in share_action_statement_notes(add_ledger, add_rep_for_notes):
                    if text not in before_share_notes:
                        warnings.append(text)

        settled_stored = [
            SettledDepositoryRow(
                event_id=st.event.id,
                account_label=st.account_label,
                event_type=st.event.event_type,
                trade_date=st.event.trade_date,
                quantity=abs(st.event.quantity),
                settled_quantity=st.settled,
                remainder=st.remainder,
                reason=st.reason,
            )
            for st in add_out.stored_settlements
        ]
        return settled_stored, list(groups_by_key.values()), updated_diffs
    finally:
        if started:
            conn.execute("ROLLBACK")


def preview_import_with_auto_unlock(
    conn: sqlite3.Connection,
    config: Config,
    raw_bytes: bytes,
    filename: str,
    *,
    password: str | None = None,
    source_kind: str | None = None,
    force_reparse: bool = False,
    pan_confirmations: Mapping[str, str] | None = None,
    account_overrides: Mapping[str, int] | None = None,
    mapping: Mapping[str, object] | None = None,
    account_pins: Mapping[str, int] | None = None,
) -> ImportPreview:
    """Run preview_import, automatically trying saved cas_password* secrets on PasswordRequiredError."""
    try:
        return preview_import(
            conn,
            raw_bytes,
            filename,
            password=password,
            source_kind=source_kind,
            force_reparse=force_reparse,
            pan_confirmations=pan_confirmations,
            account_overrides=account_overrides,
            mapping=mapping,
            account_pins=account_pins,
        )
    except PasswordRequiredError as first_exc:
        if password or not (filename.lower().endswith(".pdf") or raw_bytes.lstrip()[:5] == b"%PDF-"):
            raise
        secret_names = [n for n in list_secret_names(conn) if n.startswith("cas_password")]
        for sname in secret_names:
            try:
                cand_pw = get_secret(conn, config, sname)
            except Exception:
                cand_pw = None
            if not cand_pw:
                continue
            try:
                prev_unlocked = preview_import(
                    conn,
                    raw_bytes,
                    filename,
                    password=cand_pw,
                    source_kind=source_kind,
                    force_reparse=force_reparse,
                    pan_confirmations=pan_confirmations,
                    account_overrides=account_overrides,
                    mapping=mapping,
                    account_pins=account_pins,
                )
                prev_unlocked.warnings.append(f"Unlocked using saved secret '{sname}'.")
                return prev_unlocked
            except PasswordRequiredError:
                continue
        raise first_exc


