"""Import commit and its transaction."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import partial

from chavanni.core.account_labels import account_label as format_account_label
from chavanni.core.clock import today_ist
from chavanni.core.config import Config
from chavanni.core.db.connect import write_tx
from chavanni.core.ingest.accounts import (
    PAN_RE,
    clean_account_overrides,
    preferred_institution,
    resolve_account,
    validate_linked_account_pans,
)
from chavanni.core.ingest.conflicts import (
    active_ledger_fingerprint,
    incoming_fingerprint,
)
from chavanni.core.ingest.depository import (
    BROKER_EVENT_TYPES,
    CapturedState,
    IncomingRow,
    LiveState,
    capture_live_state,
    capture_state,
    load_accounts,
    select_settled_rows,
    stored_settlements_from_states,
)
from chavanni.core.ingest.instrument_kind import kind_for_isin
from chavanni.core.ingest.models import (
    CommitBlockedError,
    DepositoryGroupPreview,
    DiffEvent,
    GroupSnapshot,
    ImportPreview,
    ImportResult,
    IngestionError,
    ParsedAccount,
    ParsedEvent,
    ParsedInstrument,
    PreviewOutdatedError,
    statement_to_json,
)
from chavanni.core.ingest.pipeline.common import (
    CHAVANNI_CSV_SOURCE,
    MAPPED_SOURCE,
    VALID_CONFLICT_RESOLUTIONS,
    VALID_QUESTION_ANSWERS,
    _active_events_for_dedup,
    _active_events_for_dedup_all_sources,
    _covering_folio_duplicates,
    _cross_source_conflicts,
    _find_existing_instrument,
    _GroupRunInfo,
    _is_depository_event,
    _is_opening_only,
    _RunOutcome,
    _same_day_conflicts,
    _user_suppressed_count_for_dedup,
    commit_blockers,
    number_repeated_rows,
)
from chavanni.core.ledger.isin_history import link_resolution
from chavanni.core.ledger.models import Account
from chavanni.core.ledger.mutations import (
    list_ignored_instruments,
)
from chavanni.core.ledger.quality import (
    folio_parts,
)
from chavanni.core.ledger.settlement import (
    DEPOSITORY_ACCOUNT_KINDS,
    DEPOSITORY_TXN_KEY,
    USER_ADDED_KEY,
)
from chavanni.core.ledger.user_actions import (
    account_states,
    commit_checksum,
    commits_scope,
    content_checksum,
    next_seq,
    note_saved,
)
from chavanni.core.ledger_export import (
    commit_ledger_export,
)
from chavanni.core.log_redaction import redact_text_keep_example
from chavanni.core.secrets import mask_pan


def _upsert_pan(conn: sqlite3.Connection, pan: str, now: str) -> None:
    existing = conn.execute("SELECT pan FROM pans WHERE pan = ?", (pan,)).fetchone()
    if existing is None:
        is_first = conn.execute("SELECT count(*) FROM pans").fetchone()[0] == 0
        label = "Primary" if is_first else f"Member {pan[-4:]}"
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, ?, ?, ?)",
            (pan, label, 1 if is_first else 0, now),
        )

def _upsert_account(
    conn: sqlite3.Connection,
    acc: ParsedAccount,
    confirmed_pan: str | None,
    now: str,
    source_kind: str | None = None,
    *,
    preview: bool = False,
    account_warnings: list[str] | None = None,
    allow_conflict: bool = False,
    file_isins: object = None,
    inst_kind: str | None = None,
) -> int:
    acc, row = resolve_account(
        conn,
        acc,
        confirmed_pan,
        source_kind=source_kind,
        preview=preview,
        account_warnings=account_warnings,
        allow_conflict=allow_conflict,
        file_isins=file_isins,
        inst_kind=inst_kind,
    )
    effective_pan = (
        (confirmed_pan or "").strip().upper() or None
    ) or (acc.detected_pan.strip().upper() if acc.detected_pan else None)
    if row is not None:
        acc_id = int(row["id"])
        if acc.kind == "mf_folio":
            old_parts = folio_parts(str(row["external_id"] or ""))
            new_parts = folio_parts(acc.external_id)
            new_ext = str(row["external_id"] or "")
            if old_parts is not None and old_parts == new_parts:
                new_ext = new_parts[0] + (f"/{new_parts[1]}" if new_parts[1] else "")
            new_inst = preferred_institution(str(row["institution"] or ""), acc.institution)
            taken = conn.execute(
                "SELECT 1 FROM accounts WHERE kind = 'mf_folio' AND institution = ? "
                "AND external_id = ? AND status = 'active' AND id != ?",
                (new_inst, new_ext, acc_id),
            ).fetchone()
            if not taken and (new_ext != row["external_id"] or new_inst != row["institution"]):
                conn.execute(
                    "UPDATE accounts SET external_id = ?, institution = ? WHERE id = ?",
                    (new_ext, new_inst, acc_id),
                )
        if effective_pan and row["owner_pan"] is None:
            conn.execute(
                "UPDATE accounts SET owner_pan = ?, owner_confirmed_at = ? WHERE id = ?",
                (effective_pan, now, acc_id),
            )
        return acc_id

    cur = conn.execute(
        """
        INSERT INTO accounts (
            kind, institution, external_id, owner_pan, holding_pattern,
            owner_confirmed_at, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?)
        """,
        (
            acc.kind,
            acc.institution,
            acc.external_id,
            effective_pan,
            acc.holding_pattern,
            now if effective_pan else None,
            now,
        ),
    )
    return int(cur.lastrowid)


def _upsert_instrument(conn: sqlite3.Connection, inst: ParsedInstrument) -> int:
    wanted_kind = kind_for_isin(inst.kind, inst.isin)
    if wanted_kind != inst.kind:
        inst = replace(inst, kind=wanted_kind)
    row = _find_existing_instrument(conn, inst)
    if row is not None:
        stored_kind = str(row["kind"] or "")
        corrected = kind_for_isin(stored_kind, inst.isin or row["isin"])
        if corrected != stored_kind:
            conn.execute(
                "UPDATE instruments SET kind = ? WHERE id = ?",
                (corrected, int(row["id"])),
            )
        return int(row["id"])
    cur = conn.execute(
        """
        INSERT INTO instruments (
            kind, isin, amfi_code, ticker, exchange, name, amc,
            category, sub_category, plan_type, option_type, currency, metadata
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            inst.kind,
            inst.isin,
            inst.amfi_code,
            inst.ticker,
            inst.exchange,
            inst.name,
            inst.amc,
            inst.category,
            inst.sub_category,
            inst.plan_type,
            inst.option_type,
            inst.currency,
            json.dumps(inst.metadata or {}, sort_keys=True),
        ),
    )
    return int(cur.lastrowid)


def _ledger_id_floor(existing_imp: sqlite3.Row | None, ledger_end: int) -> int:
    """Last ledger id before the current commit of a file."""
    if existing_imp is not None and existing_imp["status"] == "committed":
        return int(json.loads(existing_imp["summary"])["ledger_id_floor"])
    return ledger_end


def _import_event_values(ev: ParsedEvent, detail: Mapping[str, object]) -> dict[str, object]:
    return {
        "event_type": ev.event_type,
        "trade_date": ev.trade_date.isoformat(),
        "settle_date": ev.settle_date.isoformat() if ev.settle_date else None,
        "quantity": str(ev.quantity),
        "price": str(ev.price),
        "amount": str(ev.amount),
        "fees": str(ev.fees),
        "currency": ev.currency,
        "detail": dict(detail),
    }


def _append_import_event(
    conn: sqlite3.Connection,
    import_file_id: int,
    source_kind: str,
    account_id: int,
    instrument_id: int,
    dedup_key: str,
    occurrence_index: int,
    values: dict[str, object],
    now: str,
    origin: str | None,
) -> int:
    while conn.execute(
        """
        SELECT 1 FROM ledger_events
        WHERE source_kind = ? AND account_id = ? AND dedup_key = ? AND occurrence_index = ?
        """,
        (source_kind, account_id, dedup_key, occurrence_index),
    ).fetchone() is not None:
        occurrence_index += 1
    cur = conn.execute(
        """
        INSERT INTO ledger_events (
            event_type, account_id, instrument_id, trade_date, settle_date,
            quantity, price, amount, fees, currency, source_kind,
            import_file_id, dedup_key, occurrence_index, detail, created_at, origin
        ) VALUES (
            :event_type, :account_id, :instrument_id, :trade_date, :settle_date,
            :quantity, :price, :amount, :fees, :currency, :source_kind,
            :import_file_id, :dedup_key, :occurrence_index, :detail, :created_at, :origin
        )
        """,
        {
            **values,
            "account_id": account_id,
            "instrument_id": instrument_id,
            "source_kind": source_kind,
            "import_file_id": import_file_id,
            "dedup_key": dedup_key,
            "occurrence_index": occurrence_index,
            "detail": json.dumps(values["detail"]),
            "created_at": now,
            "origin": origin,
        },
    )
    return int(cur.lastrowid)


def _append_reversal_for_event(
    conn: sqlite3.Connection,
    target_event_id: int,
    import_file_id: int,
    now: str,
    extra_detail: Mapping[str, object] | None = None,
) -> bool:
    """Reverse an older event on behalf of `import_file_id`; False if it was already reversed."""
    already_rev = conn.execute(
        "SELECT 1 FROM ledger_events WHERE event_type = 'REVERSAL' AND related_event_id = ? LIMIT 1",
        (target_event_id,),
    ).fetchone()
    if already_rev is not None:
        return False
    r = conn.execute("SELECT * FROM ledger_events WHERE id = ?", (target_event_id,)).fetchone()
    if r is None:
        raise IngestionError(f"Conflicting event #{target_event_id} does not exist.")
    dkey = hashlib.sha256(f"REVERSAL|{r['id']}|REPLACE|{import_file_id}".encode()).hexdigest()[:32]
    conn.execute(
        """
        INSERT INTO ledger_events (
            event_type, account_id, instrument_id, trade_date, settle_date,
            quantity, price, amount, fees, currency, related_event_id,
            source_kind, import_file_id, dedup_key, occurrence_index, detail, created_at
        ) VALUES ('REVERSAL', ?, ?, ?, ?, ?, ?, ?, '0', ?, ?, 'reversal', ?, ?, 0, ?, ?)
        """,
        (
            r["account_id"],
            r["instrument_id"],
            r["trade_date"],
            r["settle_date"],
            r["quantity"],
            r["price"],
            r["amount"],
            r["currency"],
            r["id"],
            import_file_id,
            dkey,
            json.dumps(
                {
                    "reversed_event_id": r["id"],
                    "replaced_by_import_file_id": import_file_id,
                    **(extra_detail or {}),
                }
            ),
            now,
        ),
    )
    return True


def prepare_commit(
    conn: sqlite3.Connection,
    preview: ImportPreview,
    *,
    pan_confirmations: Mapping[str, str] | None = None,
    include_conflicts: bool = False,
    conflict_resolutions: Mapping[int, str] | None = None,
    depository_answers: Mapping[str, str] | None = None,
    account_overrides: Mapping[str, int] | None = None,
) -> tuple[dict[int, str], dict[str, str], dict[str, int], dict[str, str]]:
    """Validate one commit request and return (resolutions, group answers, overrides, confirmations)."""
    resolutions: dict[int, str] = {}
    for raw_idx, raw_act in (conflict_resolutions or {}).items():
        act = str(raw_act).strip().lower()
        if act not in VALID_CONFLICT_RESOLUTIONS and act not in VALID_QUESTION_ANSWERS:
            raise IngestionError(f"Unsupported conflict resolution '{raw_act}'.")
        resolutions[int(raw_idx)] = act

    group_answers: dict[str, str] = {}
    for raw_key, raw_act in (depository_answers or {}).items():
        act = str(raw_act).strip().lower()
        if act not in VALID_QUESTION_ANSWERS:
            raise IngestionError(f"Unsupported depository answer '{raw_act}'.")
        group_answers[str(raw_key)] = act

    # Row-index answers from the older single-resolution API still map onto their group.
    for raw_idx, act in resolutions.items():
        if act not in VALID_QUESTION_ANSWERS:
            continue
        idx = int(raw_idx)
        for pg in preview.depository_groups:
            if idx in pg.row_indices:
                group_answers.setdefault(pg.group_key, act)
                break

    overrides = clean_account_overrides(conn, account_overrides)
    confirmations = {
        str(k): str(v).strip().upper()
        for k, v in (pan_confirmations or {}).items()
        if str(v).strip()
    }
    validate_linked_account_pans(conn, list(preview.accounts), overrides, confirmations)
    preview_overrides = dict(preview.account_overrides or {})
    if preview_overrides:
        if not overrides:
            overrides = preview_overrides
        elif overrides != preview_overrides:
            raise IngestionError(
                "The linked account changed since the preview. Preview the file again with this account."
            )
    elif overrides:
        raise IngestionError(
            "This account was linked only at commit. Preview the file again with this account "
            "so conflicts are shown."
        )

    blockers = commit_blockers(
        preview,
        pan_confirmations=pan_confirmations,
        account_overrides=overrides,
        depository_answers=group_answers,
        conflict_resolutions=resolutions,
    )
    if blockers:
        raise CommitBlockedError([redact_text_keep_example(m) for m in blockers])
    for acc_k, pan_val in confirmations.items():
        if not PAN_RE.match(pan_val):
            raise IngestionError(
                f"Invalid PAN format '{mask_pan(pan_val)}' for {acc_k}. "
                "Enter a valid PAN, for example ABCDE1234F."
            )
    return resolutions, group_answers, overrides, confirmations


def commit_import(
    conn: sqlite3.Connection,
    config: Config,
    preview: ImportPreview,
    raw_bytes: bytes,
    *,
    pan_confirmations: Mapping[str, str] | None = None,
    include_conflicts: bool = False,
    conflict_resolutions: Mapping[int, str] | None = None,
    depository_answers: Mapping[str, str] | None = None,
    account_overrides: Mapping[str, int] | None = None,
    force_reparse: bool = False,
) -> ImportResult:
    """Atomically commit a previewed import in one BEGIN IMMEDIATE transaction."""
    if preview.export_archive is not None:
        return commit_ledger_export(conn, preview, preview.export_archive)
    if preview.already_imported and preview.existing_import_id is not None:
        return ImportResult(
            import_file_id=preview.existing_import_id,
            file_sha256=preview.file_sha256,
            already_imported=True,
            inserted_events=0,
            skipped_duplicates=preview.duplicate_count,
            inserted_snapshots=0,
            warnings=preview.warnings,
        )

    resolutions, group_answers, overrides, confirmations = prepare_commit(
        conn,
        preview,
        pan_confirmations=pan_confirmations,
        include_conflicts=include_conflicts,
        conflict_resolutions=conflict_resolutions,
        depository_answers=depository_answers,
        account_overrides=account_overrides,
    )

    now = datetime.now(UTC).isoformat()
    with write_tx(conn):
        outcome = _import_transaction(
            conn,
            preview,
            now=now,
            pan_confirmations=confirmations,
            include_conflicts=include_conflicts,
            resolutions=resolutions,
            group_answers=group_answers,
            account_overrides=overrides,
            force_reparse=force_reparse,
        )

    from chavanni.core.data_mode import guard_sample_write

    config.ensure_dirs()
    raw_dest = guard_sample_write(config, config.imports_dir / preview.file_sha256)
    if not raw_dest.exists():
        raw_dest.write_bytes(raw_bytes)

    return outcome.result


def _import_transaction(
    conn: sqlite3.Connection,
    preview: ImportPreview,
    *,
    now: str,
    pan_confirmations: Mapping[str, str],
    include_conflicts: bool,
    resolutions: Mapping[int, str],
    group_answers: Mapping[str, str],
    account_overrides: Mapping[str, int],
    account_pins: Mapping[str, int] | None = None,
    force_reparse: bool,
    dry_run: bool = False,
    dry_run_answer: str | None = None,
    pre_live_override: LiveState | None = None,
    snapshot_as_of: date | None = None,
    record: bool = True,
    asked: frozenset[str] | None = None,
    capture_live: bool = True,
    origin_of: Callable[[int], str] | None = None,
    expected_snapshots: Mapping[str, GroupSnapshot] | None = None,
) -> _RunOutcome:
    """Write one import inside the caller's transaction and run group snapshot validation.

    A real commit (`record`) also stores what it contained, so undo can replay it. Undo replays
    with `record=False`. `asked` names the depository groups the user answered; `None` means
    the groups the preview asked about. An "add" is marked `user_added` only for those, so a
    group that was never asked keeps its rows as they were first imported. `capture_live=False`
    (undo) skips loading and matching the live rows when the file has no depository rows, since
    only the depository questions and the settled-rows count use them. Every row written gets its
    origin from `origin_of(row_index)`: a real commit's rows are `c<number of the commit it saves>:<row>`;
    an undo gives the origin each row had in the commit it replays.
    """
    if not dry_run and expected_snapshots is None:
        question_answers = {
            g.group_key: group_answers.get(g.group_key, "add")
            for g in preview.depository_groups
            if g.question_kind is not None
        }
        if len(set(question_answers.values())) > 1:
            # Linked ISINs share one surviving instrument while each ISIN row group can have its
            # own answer (skip one, add the other). The preview's all-add and all-skip snapshots
            # are both aggregate states of that survivor, so work out the exact mixed state by
            # running the same transaction once more in a rolled-back savepoint.
            sp = "chavanni_mixed_answers_probe"
            conn.execute(f"SAVEPOINT {sp}")
            try:
                probe = _import_transaction(
                    conn,
                    preview,
                    now=now,
                    pan_confirmations=pan_confirmations,
                    include_conflicts=include_conflicts,
                    resolutions=resolutions,
                    group_answers=group_answers,
                    account_overrides=account_overrides,
                    account_pins=account_pins,
                    force_reparse=force_reparse,
                    dry_run=True,
                    pre_live_override=pre_live_override,
                    snapshot_as_of=snapshot_as_of,
                    asked=asked,
                    capture_live=capture_live,
                    origin_of=origin_of,
                )
                expected_snapshots = dict(probe.snapshots)
            finally:
                conn.execute(f"ROLLBACK TO {sp}")
                conn.execute(f"RELEASE {sp}")
    commit_seq = next_seq(conn, "import_commits")
    if origin_of is None and record:
        origin_of = partial("c{}:{}".format, commit_seq)
    inserted_events = 0
    skipped_dups = preview.duplicate_count
    inserted_snaps = 0
    secondary_joint_keys = {
        u.account_key for u in preview.unconfirmed_accounts if u.is_secondary_joint_copy
    }
    confirmations = pan_confirmations
    overrides = account_overrides
    pins = account_pins or {}

    existing_imp = conn.execute(
        "SELECT id, status, summary FROM import_files WHERE sha256 = ? AND parser_version = ?",
        (preview.file_sha256, preview.parser_version),
    ).fetchone()
    if existing_imp is not None and existing_imp["status"] == "committed" and not force_reparse:
        return _RunOutcome(
            result=ImportResult(
                import_file_id=int(existing_imp["id"]),
                file_sha256=preview.file_sha256,
                already_imported=True,
                inserted_events=0,
                skipped_duplicates=preview.duplicate_count,
                inserted_snapshots=0,
                warnings=preview.warnings,
            ),
            groups={},
            snapshots={},
            captured=None,
            inserted_event_ids={},
            stored_settlements=[],
        )

    # Ledger rows of this file's current commit all have ids above `ledger_id_floor`, so a user
    # change to a row of an earlier, undone commit of the same file can be told apart (#89).
    # A forced re-parse of a still-committed file continues that commit and keeps it.
    ledger_end = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM ledger_events").fetchone()[0])
    summary: dict[str, object] = {
        "warnings": preview.warnings,
        "ledger_id_floor": _ledger_id_floor(existing_imp, ledger_end),
    }

    if existing_imp is not None:
        import_file_id = int(existing_imp["id"])
        conn.execute(
            "UPDATE import_files SET filename = ?, status = 'committed', imported_at = ?, summary = ? WHERE id = ?",
            (preview.filename, now, json.dumps(summary), import_file_id),
        )
        conn.execute(
            "DELETE FROM statement_snapshots WHERE import_file_id = ?",
            (import_file_id,),
        )
        conn.execute(
            "DELETE FROM statement_account_lists WHERE import_file_id = ?",
            (import_file_id,),
        )
        conn.execute(
            "DELETE FROM import_file_coverage WHERE import_file_id = ?",
            (import_file_id,),
        )
    else:
        cur = conn.execute(
            """
            INSERT INTO import_files (sha256, filename, parser_version, source_kind, imported_at, status, summary)
            VALUES (?, ?, ?, ?, ?, 'committed', ?)
            """,
            (
                preview.file_sha256,
                preview.filename,
                preview.parser_version,
                preview.source_kind,
                now,
                json.dumps(summary),
            ),
        )
        import_file_id = int(cur.lastrowid)

    account_isins: dict[str, set[str]] = defaultdict(set)
    account_kinds: dict[str, set[str]] = defaultdict(set)
    for diff in preview.diff_events:
        inst = preview.instruments.get(diff.instrument_key)
        if inst is not None:
            account_kinds[diff.event.account_key].add(inst.kind)
            if inst.isin:
                account_isins[diff.event.account_key].add(inst.isin)
    for snap in preview.snapshots:
        inst = preview.instruments.get(snap.instrument_key)
        if inst is not None:
            account_kinds[snap.account_key].add(inst.kind)
            if inst.isin:
                account_isins[snap.account_key].add(inst.isin)
    account_inst_kinds = {
        key: "mutual_fund" if "mutual_fund" in values else sorted(values)[0]
        for key, values in account_kinds.items()
        if values
    }
    account_ids: dict[str, int] = {}
    account_pans: dict[str, str | None] = {}
    account_identities: dict[str, tuple[str, str, str]] = {}
    for acc in preview.accounts:
        chosen = confirmations.get(acc.account_key)
        pan = chosen or acc.detected_pan
        if pan and not PAN_RE.match(pan):
            label = format_account_label(acc.institution, acc.external_id, acc.kind)
            raise IngestionError(f"Invalid detected PAN '{mask_pan(pan)}' for {label}.")
        if pan:
            _upsert_pan(conn, pan, now)
        if acc.account_key in overrides:
            acc_id = overrides[acc.account_key]
            if pan:
                conn.execute(
                    "UPDATE accounts SET owner_pan = ?, owner_confirmed_at = ? "
                    "WHERE id = ? AND owner_pan IS NULL",
                    (pan, now, acc_id),
                )
        elif acc.account_key in pins:
            acc_id = int(pins[acc.account_key])
            if pan:
                conn.execute(
                    "UPDATE accounts SET owner_pan = ?, owner_confirmed_at = ? "
                    "WHERE id = ? AND owner_pan IS NULL",
                    (pan, now, acc_id),
                )
        else:
            acc_id = _upsert_account(
                conn,
                acc,
                chosen,
                now,
                preview.source_kind,
                preview=dry_run,
                allow_conflict=dry_run,
                file_isins=account_isins.get(acc.account_key, ()),
                inst_kind=account_inst_kinds.get(acc.account_key),
            )
        acc_row = conn.execute(
            "SELECT owner_pan, kind, institution, external_id FROM accounts WHERE id = ?",
            (acc_id,),
        ).fetchone()
        account_ids[acc.account_key] = acc_id
        account_pans[acc.account_key] = acc_row["owner_pan"]
        account_identities[acc.account_key] = (
            acc_row["kind"], acc_row["institution"], acc_row["external_id"],
        )
        conn.execute(
            """
            INSERT INTO import_file_coverage (import_file_id, account_id, coverage_start, coverage_end)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(import_file_id, account_id) DO UPDATE SET
                coverage_start = excluded.coverage_start,
                coverage_end = excluded.coverage_end
            """,
            (
                import_file_id,
                acc_id,
                acc.coverage_start.isoformat() if acc.coverage_start else None,
                acc.coverage_end.isoformat() if acc.coverage_end else None,
            ),
        )
        if (
            preview.source_kind in ("cas_cdsl", "cas_nsdl")
            and acc.kind == "demat"
            and acc.coverage_end is not None
            and acc.account_key not in secondary_joint_keys
        ):
            conn.execute(
                """
                INSERT INTO statement_account_lists (
                    import_file_id, account_id, as_of, complete, source_kind
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(import_file_id, account_id, as_of) DO UPDATE SET
                    complete = excluded.complete,
                    source_kind = excluded.source_kind
                """,
                (
                    import_file_id,
                    acc_id,
                    acc.coverage_end.isoformat(),
                    1 if acc.listing_complete else 0,
                    preview.source_kind,
                ),
            )

    if preview.source_kind in (CHAVANNI_CSV_SOURCE, MAPPED_SOURCE):
        numbered = number_repeated_rows([d.event for d in preview.diff_events], account_ids)
        preview = replace(
            preview,
            diff_events=[
                replace(d, event=ev, occurrence_index=ev.occurrence_index)
                for d, ev in zip(preview.diff_events, numbered, strict=True)
            ],
        )

    instrument_ids: dict[str, int] = {}
    problem_inst_keys = {
        d.instrument_key for d in preview.diff_events if d.status == "problem"
    }
    needed_inst_keys = {
        d.instrument_key for d in preview.diff_events if d.status != "problem"
    } | {s.instrument_key for s in preview.snapshots}
    for inst_key, inst in preview.instruments.items():
        if inst_key in problem_inst_keys and inst_key not in needed_inst_keys:
            continue
        instrument_ids[inst_key] = _upsert_instrument(conn, inst)

    active_count_cache: dict[tuple[str, int, str], int] = {}

    def _occurrences_held(acc_id: int, ev: ParsedEvent) -> int:
        ckey = (preview.source_kind, acc_id, ev.dedup_key)
        if ckey not in active_count_cache:
            active_count_cache[ckey] = len(
                _active_events_for_dedup(conn, preview.source_kind, acc_id, ev.dedup_key)
            ) + _user_suppressed_count_for_dedup(
                conn, preview.source_kind, acc_id, ev.dedup_key
            )
        return active_count_cache[ckey]

    def _check_duplicate_is_held(diff: DiffEvent, acc_id: int, inst_id: int) -> None:
        """Refuse a commit whose preview called a row a duplicate of a row that is gone now.

        When an equal row is still there (the PAN correction merged two blocks of the file into
        one account, so the extra copy is now occurrence 1 of 1), the extra copy is written as
        new by the normal loop instead of refusing the whole file.
        """
        ev = diff.event
        if diff.linked_duplicate:
            held_id = diff.held_event_id
            row = (
                conn.execute(
                    "SELECT 1 FROM ledger_events le WHERE le.id = ? AND le.event_type != 'REVERSAL' "
                    "AND NOT EXISTS (SELECT 1 FROM ledger_events rev WHERE rev.event_type = 'REVERSAL' "
                    "AND rev.related_event_id = le.id)",
                    (int(held_id),),
                ).fetchone()
                if held_id is not None
                else None
            )
            if row is not None:
                return
            raise PreviewOutdatedError("Commit refused: a duplicate row changed. Preview the file again.")
        held = _occurrences_held(acc_id, ev)
        if ev.occurrence_index < held or held > 0:
            return
        raise PreviewOutdatedError("Commit refused: a duplicate row changed. Preview the file again.")

    if not dry_run:
        for diff in preview.diff_events:
            if diff.held_duplicate:
                ev = diff.event
                _check_duplicate_is_held(
                    diff, account_ids[ev.account_key], instrument_ids[ev.instrument_key]
                )
        _check_new_rows_are_still_new(conn, preview, account_ids, account_pans, instrument_ids)

    incoming_rows: list[IncomingRow] = []
    conflict_actions = {
        diff.row_index: resolutions.get(diff.row_index, "keep_both" if include_conflicts else "skip")
        for diff in preview.diff_events
        if diff.status == "conflict"
    }

    replace_targets: dict[int, int] = {}
    for diff in preview.diff_events:
        if conflict_actions.get(diff.row_index) != "replace_existing":
            continue
        target = diff.conflicting_event_id
        if target is None and diff.clashing_event_ids:
            target = diff.clashing_event_ids[0]
        if target is not None:
            replace_targets[diff.row_index] = int(target)

    replaced_ids = frozenset(replace_targets.values())

    def _duplicate_row_is_now_new(diff: DiffEvent) -> bool:
        """A preview duplicate whose occurrence now lies past the held copies is an extra copy."""
        if diff.status != "duplicate":
            return False
        if not diff.held_duplicate or diff.linked_duplicate:
            return False
        ev = diff.event
        acc_id = account_ids.get(ev.account_key)
        if acc_id is None:
            return False
        held = _occurrences_held(acc_id, ev)
        if replaced_ids and ev.occurrence_index < held:
            held -= sum(
                r["id"] in replaced_ids
                for r in _active_events_for_dedup(
                    conn, preview.source_kind, acc_id, ev.dedup_key,
                )
            )
        return ev.occurrence_index >= held

    for diff in preview.diff_events:
        ev = diff.event
        if diff.status == "problem":
            continue
        if diff.status == "duplicate" and not _duplicate_row_is_now_new(diff):
            continue
        is_dep_candidate = _is_depository_event(ev)
        if diff.status == "conflict":
            action = conflict_actions.get(diff.row_index, resolutions.get(diff.row_index))
            if action == "skip":
                continue
        else:
            action = None
        if ev.event_type not in BROKER_EVENT_TYPES and not is_dep_candidate:
            continue
        acc_id = account_ids[ev.account_key]
        if action != "keep_both":
            held = _occurrences_held(acc_id, ev)
            if replaced_ids and ev.occurrence_index < held:
                held -= sum(
                    r["id"] in replaced_ids
                    for r in _active_events_for_dedup(
                        conn, preview.source_kind, acc_id, ev.dedup_key,
                    )
                )
            if ev.occurrence_index < held:
                continue
        incoming_rows.append(
            IncomingRow(
                row_index=diff.row_index,
                event=ev,
                pan=account_pans[ev.account_key],
                instrument_id=instrument_ids[ev.instrument_key],
                account_identity=account_identities[ev.account_key],
                instrument_name=preview.instruments[ev.instrument_key].name,
                isin=preview.instruments[ev.instrument_key].isin,
                instrument_kind=preview.instruments[ev.instrument_key].kind,
            )
        )

    instrument_id_list = sorted(
        {int(row.instrument_id) for row in incoming_rows if row.instrument_id is not None}
    )
    as_of = snapshot_as_of or today_ist()
    skip_live = not capture_live and not any(_is_depository_event(r.event) for r in incoming_rows)
    if skip_live:
        accounts_now = load_accounts(conn)
        pre_live = LiveState(events_by_id={}, accounts=accounts_now, matches={}, labels={})
    elif pre_live_override is not None:
        # The preview baseline state already loaded and matched these source rows; refresh the
        # account map because this transaction may have just upserted new accounts.
        fresh_accounts = load_accounts(conn)
        labels = {
            aid: format_account_label(acc.institution, acc.external_id, acc.kind)
            for aid, acc in fresh_accounts.items()
        }
        pre_live = LiveState(
            events_by_id=pre_live_override.events_by_id,
            accounts=fresh_accounts,
            matches=pre_live_override.matches,
            labels=labels,
        )
    else:
        pre_live = capture_live_state(conn, instrument_id_list, as_of=as_of)
    account_by_key: dict[str, Account] = {}
    for acc_key, acc_id in account_ids.items():
        acc = pre_live.accounts.get(acc_id)
        if acc is not None:
            account_by_key[acc_key] = acc

    dep_by_pi: dict[tuple[str, int], list[IncomingRow]] = defaultdict(list)
    other_by_pi: dict[tuple[str, int], list[IncomingRow]] = defaultdict(list)
    for row in incoming_rows:
        if row.pan is None or row.instrument_id is None:
            continue
        pi = (row.pan, int(row.instrument_id))
        if _is_depository_event(row.event):
            dep_by_pi[pi].append(row)
        elif row.event.event_type in BROKER_EVENT_TYPES:
            other_by_pi[pi].append(row)

    current_groups: dict[str, _GroupRunInfo] = {}
    group_link_groups = link_resolution(conn)
    for pi, rows in dep_by_pi.items():
        pan, iid = pi
        first = rows[0]
        gkey = f"{pan}:{first.event.instrument_key}"
        iid_group = set(group_link_groups.group_of(int(iid)))
        has_broker = any(
            r.event.event_type in BROKER_EVENT_TYPES for r in other_by_pi.get(pi, [])
        )
        if not has_broker:
            for ev in pre_live.events_by_id.values():
                if int(ev.instrument_id) not in iid_group:
                    continue
                acc = pre_live.accounts.get(ev.account_id)
                if (
                    acc is None
                    or acc.status != "active"
                    or acc.superseded_by is not None
                    or acc.owner_pan != pan
                    or acc.kind not in DEPOSITORY_ACCOUNT_KINDS
                ):
                    continue
                if ev.event_type in BROKER_EVENT_TYPES and not ev.detail.get(DEPOSITORY_TXN_KEY):
                    has_broker = True
                    break
        inst = preview.instruments.get(first.event.instrument_key)
        inst_row = conn.execute(
            "SELECT name, isin FROM instruments WHERE id = ?", (iid,)
        ).fetchone()
        inst_name = (
            inst_row["name"]
            if inst_row is not None
            else (inst.name if inst is not None else (first.instrument_name or first.event.instrument_key))
        )
        inst_isin = (
            inst_row["isin"] if inst_row is not None else (inst.isin if inst is not None else first.isin)
        )
        current_groups[gkey] = _GroupRunInfo(
            group_key=gkey,
            pan=pan,
            instrument_id=iid,
            instrument_key=first.event.instrument_key,
            instrument_name=inst_name,
            isin=inst_isin,
            row_indices=tuple(sorted(r.row_index for r in rows)),
            kept_row_indices=(),
            has_broker_trades=has_broker,
        )

    expected_by_current: dict[str, DepositoryGroupPreview] = {}
    chosen_answers: dict[str, str] = {}
    if not dry_run:
        # Pair preview groups with current groups. A PAN confirmation may change the effective
        # PAN since preview (for example overriding a detected PAN), so fall back to the
        # instrument key when it identifies one remaining group.
        remaining_preview = {g.group_key: g for g in preview.depository_groups}
        for gkey in list(current_groups):
            pg = remaining_preview.pop(gkey, None)
            if pg is not None:
                expected_by_current[gkey] = pg
        for gkey, ginfo in current_groups.items():
            if gkey in expected_by_current:
                continue
            candidates = [
                pg
                for pg in remaining_preview.values()
                if pg.instrument_key == ginfo.instrument_key
            ]
            if len(candidates) == 1:
                pg = candidates[0]
                expected_by_current[gkey] = pg
                remaining_preview.pop(pg.group_key, None)
        if remaining_preview:
            pg = next(iter(remaining_preview.values()))
            raise PreviewOutdatedError(
                f"Commit refused: the preview no longer matches the ledger for "
                f"{pg.instrument_name}: this depository group is no longer in the import. "
                "Preview the file again."
            )
        for gkey, ginfo in current_groups.items():
            pg = expected_by_current.get(gkey)
            if pg is None:
                raise PreviewOutdatedError(
                    f"Commit refused: the preview no longer matches the ledger for "
                    f"{ginfo.instrument_name}: this depository group was not in the preview. "
                    "Preview the file again."
                )
            if tuple(sorted(pg.row_indices)) != tuple(sorted(ginfo.row_indices)):
                raise PreviewOutdatedError(
                    f"Commit refused: the preview no longer matches the ledger for "
                    f"{ginfo.instrument_name}: the rows in this depository group changed. "
                    "Preview the file again."
                )
            ans = group_answers.get(gkey)
            if ans is None:
                ans = group_answers.get(pg.group_key)
            if pg.question_kind is not None and ans is None:
                raise IngestionError(
                    "1 depository group needs an answer: unmatched rows are not settled by broker "
                    "trades, so choose to add or skip each group. Preview the file again to see them."
                )
            chosen_answers[gkey] = ans or "add"

    for gkey, ginfo in current_groups.items():
        pi = (ginfo.pan, ginfo.instrument_id)
        dep_rows = dep_by_pi.get(pi, [])
        if dry_run:
            answer = dry_run_answer or "add"
            use_skip = answer == "skip" and ginfo.has_broker_trades
            if group_answers:
                pg = next(
                    (g for g in preview.depository_groups if g.group_key == gkey),
                    None,
                )
                if pg is None:
                    candidates = [
                        g
                        for g in preview.depository_groups
                        if g.instrument_key == ginfo.instrument_key
                    ]
                    if len(candidates) == 1:
                        pg = candidates[0]
                if pg is not None:
                    ans = group_answers.get(gkey)
                    if ans is None:
                        ans = group_answers.get(pg.group_key)
                    if ans is not None:
                        answer = ans
                        use_skip = ans == "skip" and pg.question_kind is not None
        else:
            pg = expected_by_current[gkey]
            answer = chosen_answers.get(gkey, "add")
            use_skip = answer == "skip" and pg.question_kind is not None
        if use_skip:
            kept = select_settled_rows(
                pre_live,
                ginfo.pan,
                ginfo.instrument_id,
                dep_rows,
                other_by_pi.get(pi, []),
                account_by_key=account_by_key,
                source_kind=preview.source_kind,
            )
        else:
            kept = {r.row_index for r in dep_rows}
        ginfo.kept_row_indices = tuple(sorted(kept))

    row_group: dict[int, str] = {}
    for gkey, ginfo in current_groups.items():
        for ridx in ginfo.row_indices:
            row_group[ridx] = gkey

    inserted_event_ids: dict[int, int] = {}
    for diff in preview.diff_events:
        if diff.status == "problem":
            skipped_dups += 1
            continue
        if diff.status == "duplicate" and not _duplicate_row_is_now_new(diff):
            continue
        action = "insert"
        if diff.status == "conflict":
            action = conflict_actions[diff.row_index]
            if action == "add":
                raise IngestionError(
                    f"Row #{diff.row_index} is a conflict: choose skip, keep_both or replace_existing."
                )
            if action == "skip":
                skipped_dups += 1
                continue
            if action == "keep_both" and diff.event.occurrence_index < _user_suppressed_count_for_dedup(
                conn, preview.source_kind, account_ids[diff.event.account_key], diff.event.dedup_key
            ):
                # The user deleted or edited this row: keeping it beside another does not bring it back.
                skipped_dups += 1
                continue
            if action == "replace_existing":
                replace_target = replace_targets.get(diff.row_index, diff.conflicting_event_id)
                if replace_target is None:
                    raise IngestionError(
                        f"Conflict row #{diff.row_index} has no conflicting_event_id to replace."
                    )
                # A row this commit would skip (it is held, or the user deleted or edited it, in the
                # account it is filed to; the preview may have seen another) replaces nothing.
                replacing = diff.event
                others = [
                    r
                    for r in _active_events_for_dedup(
                        conn, preview.source_kind, account_ids[replacing.account_key], replacing.dedup_key
                    )
                    if int(r["id"]) != int(replace_target)
                ]
                if replacing.occurrence_index < len(others) + _user_suppressed_count_for_dedup(
                    conn, preview.source_kind, account_ids[replacing.account_key], replacing.dedup_key
                ):
                    skipped_dups += 1
                    continue
                replaced_by_origin = (
                    origin_of(diff.row_index) if origin_of is not None else None
                )
                if _append_reversal_for_event(
                    conn,
                    replace_target,
                    import_file_id,
                    now,
                    {
                        "reason": "replace_existing",
                        **(
                            {"replaced_by_origin": replaced_by_origin}
                            if replaced_by_origin is not None
                            else {}
                        ),
                    },
                ):
                    active_count_cache.clear()

        ev = diff.event
        acc_id = account_ids[ev.account_key]
        inst_id = instrument_ids[ev.instrument_key]
        ckey = (preview.source_kind, acc_id, ev.dedup_key)
        held = _occurrences_held(acc_id, ev)
        if action != "keep_both" and ev.occurrence_index < held:
            skipped_dups += 1
            continue

        is_dep = _is_depository_event(ev)
        gkey = row_group.get(diff.row_index)
        if (
            is_dep
            and gkey is not None
            and diff.row_index not in set(current_groups[gkey].kept_row_indices)
        ):
            skipped_dups += 1
            continue
        detail = dict(ev.detail)
        if diff.status == "conflict" and action == "keep_both":
            detail["kept_both_conflict"] = True
            if diff.conflicting_event_id is not None:
                origin_row = conn.execute(
                    "SELECT origin FROM ledger_events WHERE id = ?",
                    (int(diff.conflicting_event_id),),
                ).fetchone()
                if origin_row is not None and origin_row[0] is not None:
                    detail["kept_both_conflict_origin"] = str(origin_row[0])
        if is_dep and gkey is not None and not dry_run:
            pg = expected_by_current.get(gkey)
            if (
                pg is not None
                and pg.question_kind is not None
                and (asked is None or gkey in asked)
                and chosen_answers.get(gkey) == "add"
            ):
                detail[USER_ADDED_KEY] = True
        eid = _append_import_event(
            conn, import_file_id, preview.source_kind, acc_id, inst_id,
            ev.dedup_key, ev.occurrence_index, _import_event_values(ev, detail), now,
            origin_of(diff.row_index) if origin_of is not None else None,
        )
        inserted_event_ids[diff.row_index] = eid
        active_count_cache[ckey] += 1

        count_new = True
        if is_dep and gkey is not None and not dry_run:
            pg = expected_by_current.get(gkey)
            if pg is not None and pg.has_broker_trades:
                if pg.question_kind is None or diff.row_index in pg.skip_row_indices:
                    count_new = False
        if count_new:
            inserted_events += 1

    for snap in preview.snapshots:
        if snap.account_key in secondary_joint_keys:
            continue
        acc_id = account_ids[snap.account_key]
        inst_id = instrument_ids[snap.instrument_key]

        conn.execute(
            """
            INSERT INTO statement_snapshots (
                import_file_id, account_id, instrument_id, as_of,
                reported_units, reported_value, source_kind
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                import_file_id,
                acc_id,
                inst_id,
                snap.as_of.isoformat(),
                str(snap.reported_units),
                str(snap.reported_value) if snap.reported_value is not None else None,
                preview.source_kind,
            ),
        )
        inserted_snaps += 1

    group_specs = {
        gkey: (ginfo.pan, ginfo.instrument_id) for gkey, ginfo in current_groups.items()
    }
    post_as_of = snapshot_as_of or today_ist()
    if group_specs:
        post_state = capture_state(
            conn, group_specs, instrument_id_list, as_of=post_as_of
        )
    elif skip_live:
        post_state = CapturedState(snapshots={}, live=pre_live)
    else:
        post_state = CapturedState(
            snapshots={},
            live=capture_live_state(conn, instrument_id_list, as_of=post_as_of),
        )

    if not dry_run:
        for gkey, ginfo in current_groups.items():
            pg = expected_by_current[gkey]
            chosen = chosen_answers.get(gkey, "add")
            if expected_snapshots is not None:
                expected_snap = expected_snapshots.get(gkey)
            else:
                expected_snap = pg.add_snapshot if chosen == "add" else pg.skip_snapshot
            actual_snap = post_state.snapshots.get(gkey, GroupSnapshot())
            group_label = (
                f"{ginfo.instrument_name} ({mask_pan(ginfo.pan)})"
                if ginfo.pan
                else ginfo.instrument_name
            )
            if expected_snap is None or actual_snap != expected_snap:
                raise PreviewOutdatedError(
                    f"Commit refused: the preview no longer matches the ledger for "
                    f"{group_label} ({chosen}). Preview the file again."
                )
            if chosen == "skip" and pg.question_kind is not None:
                if tuple(sorted(ginfo.kept_row_indices)) != tuple(sorted(pg.skip_row_indices)):
                    raise PreviewOutdatedError(
                        f"Commit refused: the preview no longer matches the ledger for "
                        f"{group_label} (skip). Preview the file again."
                    )

    relevant_pairs = {
        (row.pan, int(row.instrument_id))
        for row in incoming_rows
        if row.pan is not None and row.instrument_id is not None
    }
    stored_settlements = stored_settlements_from_states(
        pre_live, post_state.live, relevant_pairs, set(instrument_id_list)
    )
    settled_events = 0
    for ridx, eid in inserted_event_ids.items():
        gkey = row_group.get(ridx)
        if gkey is None:
            continue
        if not current_groups[gkey].has_broker_trades:
            continue
        match = post_state.live.matches.get(eid)
        if match is not None and match.settled > Decimal("0"):
            settled_events += 1

    if record and not dry_run:
        _store_skipped_conflict_decisions(
            conn,
            preview,
            conflict_actions=conflict_actions,
            import_file_id=import_file_id,
            account_identities=account_identities,
            account_pans=account_pans,
            now=now,
        )
        _store_commit(
            conn,
            preview,
            seq=commit_seq,
            import_file_id=import_file_id,
            account_ids=account_ids,
            instrument_ids=instrument_ids,
            account_pans=account_pans,
            confirmations=confirmations,
            conflict_actions=conflict_actions,
            account_overrides=overrides,
            answers={
                gkey: ans
                for gkey, ans in chosen_answers.items()
                if expected_by_current[gkey].question_kind is not None
            },
            force_reparse=force_reparse,
        )
        if preview.column_mapping:
            from chavanni.core.ingest.parsers.mapped import save_mapping

            save_mapping(conn, import_file_id, preview.column_mapping)

    return _RunOutcome(
        result=ImportResult(
            import_file_id=import_file_id,
            file_sha256=preview.file_sha256,
            already_imported=False,
            inserted_events=inserted_events,
            skipped_duplicates=skipped_dups,
            inserted_snapshots=inserted_snaps,
            warnings=preview.warnings,
            settled_events=settled_events,
            settled_stored_rows=len(stored_settlements),
        ),
        groups=current_groups,
        snapshots=post_state.snapshots,
        captured=post_state,
        inserted_event_ids=inserted_event_ids,
        stored_settlements=stored_settlements,
    )



def _check_new_rows_are_still_new(
    conn: sqlite3.Connection,
    preview: ImportPreview,
    account_ids: Mapping[str, int],
    account_pans: Mapping[str, str | None],
    instrument_ids: Mapping[str, int],
) -> None:
    """Refuse when an event added since the preview may be the same trade as a "new" row.

    Another file of the same batch, or another tab, can add the trade first. A fresh preview then
    shows the conflict and asks, instead of this commit counting the trade twice.
    """
    seen = preview.last_event_id
    if seen is None:
        return
    newest = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM ledger_events").fetchone()[0])
    if newest <= seen:
        return
    parsed_accounts = {acc.account_key: acc for acc in preview.accounts}
    link_groups = link_resolution(conn)
    for diff in preview.diff_events:
        ev = diff.event
        if (
            diff.status != "new"
            or _is_opening_only(ev.detail)
            or ev.detail.get("cdsl_depository_txn")
        ):
            continue
        acc_id = account_ids[ev.account_key]
        inst_id = int(instrument_ids[ev.instrument_key])
        pan = account_pans[ev.account_key]
        group_ids = link_groups.group_of(inst_id)
        found = [
            row
            for row in _active_events_for_dedup_all_sources(conn, acc_id, ev.dedup_key)
            if row["source_kind"] != preview.source_kind
        ]
        found += _same_day_conflicts(conn, acc_id, inst_id, ev, group_ids=group_ids)
        if pan:
            found += _cross_source_conflicts(conn, pan, inst_id, acc_id, ev, group_ids=group_ids)
            found += _covering_folio_duplicates(
                conn, pan, inst_id, parsed_accounts[ev.account_key], ev, acc_id, group_ids=group_ids
            )
        if any(int(row["id"]) > seen for row in found):
            raise PreviewOutdatedError(
                f"Commit refused: a trade of {diff.instrument_name} on {ev.trade_date.isoformat()} "
                "that was just added may be the same as one in this file. Preview the file again."
            )


def _store_skipped_conflict_decisions(
    conn: sqlite3.Connection,
    preview: ImportPreview,
    *,
    conflict_actions: Mapping[int, str],
    import_file_id: int,
    account_identities: Mapping[str, tuple[str, str, str]],
    account_pans: Mapping[str, str | None],
    now: str,
) -> None:
    """Remember skipped conflicts and forget choices that were changed (issue #37)."""
    for diff in preview.diff_events:
        if diff.status != "conflict":
            continue
        ev = diff.event
        kind, institution, external_id = account_identities[ev.account_key]
        pan = account_pans.get(ev.account_key) or ""
        incoming_fp = incoming_fingerprint(ev)
        action = conflict_actions.get(diff.row_index, "skip")
        if action == "skip":
            if diff.conflicting_event_id is not None:
                ids = [int(diff.conflicting_event_id)]
            else:
                ids = [int(i) for i in diff.clashing_event_ids[:1]]
            for event_id in ids:
                found = active_ledger_fingerprint(conn, event_id)
                if found is None:
                    continue
                ledger_fp, origin = found
                already = conn.execute(
                    """
                    SELECT 1 FROM skipped_conflicts
                    WHERE import_file_id = ? AND pan = ? AND account_kind = ?
                      AND account_institution = ? AND account_external_id = ?
                      AND incoming_fingerprint = ? AND ledger_fingerprint = ?
                    LIMIT 1
                    """,
                    (
                        import_file_id,
                        pan,
                        kind,
                        institution,
                        external_id,
                        incoming_fp,
                        ledger_fp,
                    ),
                ).fetchone()
                if already is not None:
                    continue
                conn.execute(
                    """
                    INSERT INTO skipped_conflicts (
                        import_file_id, pan, account_kind, account_institution,
                        account_external_id, incoming_fingerprint, ledger_fingerprint,
                        ledger_origin, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        import_file_id,
                        pan,
                        kind,
                        institution,
                        external_id,
                        incoming_fp,
                        ledger_fp,
                        origin,
                        now,
                    ),
                )
        else:
            conn.execute(
                """
                DELETE FROM skipped_conflicts
                WHERE pan = ? AND account_kind = ? AND account_institution = ?
                  AND account_external_id = ? AND incoming_fingerprint = ?
                """,
                (pan, kind, institution, external_id, incoming_fp),
            )


def _store_commit(
    conn: sqlite3.Connection,
    preview: ImportPreview,
    *,
    seq: int,
    import_file_id: int,
    account_ids: Mapping[str, int],
    instrument_ids: Mapping[str, int],
    account_pans: Mapping[str, str | None],
    confirmations: Mapping[str, str],
    conflict_actions: Mapping[int, str],
    account_overrides: Mapping[str, int],
    answers: Mapping[str, str],
    force_reparse: bool,
) -> None:
    """Save the parsed statement and every choice needed to commit it again (`import_commits`).

    A replay sees what the commit ended with: the account of every statement account, the PAN the
    user gave for each (the preview a replay makes is the one made with it), the answers, the
    ignore list, and the PAN and status of every account. `beside` lists, for each row the commit
    kept without a conflict answer (new or duplicate), the same-day and cross-source rows that
    were active next to it when the commit finished. A replay in which that row is a conflict (no one was asked then)
    keeps both when its partner is one of them, since it was never in the way, and replaces the
    partner otherwise. `held` says, for every row that was already held (a duplicate), the origin of
    the row that held it: that row is the same row, so a change made on it is a change to this
    file's row once the file that made it is gone.
    """
    events = [d.event for d in sorted(preview.diff_events, key=lambda d: d.row_index)]
    held: dict[str, str] = {}
    for d in preview.diff_events:
        if d.held_event_id is None:
            continue
        origin = conn.execute(
            "SELECT origin FROM ledger_events WHERE id = ?", (d.held_event_id,)
        ).fetchone()[0]
        if origin is not None:
            held[str(d.row_index)] = origin
    # For each conflict row, the origin of the row its answer was about.
    partners: dict[str, str] = {}
    for d in preview.diff_events:
        if d.status == "conflict" and d.conflicting_event_id is not None:
            origin = conn.execute(
                "SELECT origin FROM ledger_events WHERE id = ?", (d.conflicting_event_id,)
            ).fetchone()[0]
            if origin is not None:
                partners[str(d.row_index)] = origin
    beside: dict[str, list[str]] = {}
    link_groups = link_resolution(conn)
    for d in preview.diff_events:
        ev = d.event
        # A row that was answered replace or keep both is in the ledger, beside the rows it left.
        kept = d.status == "conflict" and conflict_actions.get(d.row_index) in (
            "keep_both",
            "replace_existing",
        )
        if not (d.held_duplicate or d.status == "new" or kept) or ev.detail.get("cdsl_depository_txn"):
            continue
        acc_id, inst_id = account_ids[ev.account_key], instrument_ids[ev.instrument_key]
        pan = account_pans[ev.account_key]
        # Every account of the PAN, whichever account a replay's preview looks at.
        same_pan = [
            int(r[0])
            for r in conn.execute("SELECT id FROM accounts WHERE owner_pan = ? AND id != ?", (pan, acc_id))
        ] if pan else []
        group_ids = link_groups.group_of(int(inst_id))
        found = [
            r
            for a in (acc_id, *same_pan)
            for r in _same_day_conflicts(conn, a, inst_id, ev, group_ids=group_ids)
        ]
        if pan and not _is_opening_only(ev.detail):
            found += _cross_source_conflicts(
                conn, pan, inst_id, None, ev, group_ids=group_ids
            )
        if found:
            origins = {
                o
                for r in found
                if (o := conn.execute("SELECT origin FROM ledger_events WHERE id = ?", (r["id"],)).fetchone()[0])
            }
            if origins:
                beside[str(d.row_index)] = sorted(origins)
    content = {
        "statement": statement_to_json(
            preview.accounts, preview.instruments, events, preview.snapshots
        ),
        "mapping": preview.column_mapping,
        "account_ids": dict(account_ids),
        "account_overrides": {str(k): int(v) for k, v in account_overrides.items()},
        "confirmations": dict(confirmations),
        "joint_copies": sorted(
            u.account_key for u in preview.unconfirmed_accounts if u.is_secondary_joint_copy
        ),
        "account_states": account_states(conn),
        "instrument_ids": dict(instrument_ids),
        "resolutions": {str(i): act for i, act in conflict_actions.items()},
        "answers": dict(answers),
        "beside": beside,
        "partners": partners,
        "held": held,
        "ignored": list_ignored_instruments(conn),
        "force_reparse": force_reparse,
    }
    assert seq == next_seq(conn, "import_commits")
    instruments = json.dumps(sorted(set(instrument_ids.values())))
    text = json.dumps(content)
    sha = content_checksum(text)
    conn.execute(
        "INSERT INTO import_commits (seq, import_file_id, instruments, content, content_sha, checksum) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (seq, import_file_id, instruments, text, sha, commit_checksum(seq, import_file_id, instruments, sha)),
    )
    note_saved(conn, commits_scope(import_file_id), seq)

