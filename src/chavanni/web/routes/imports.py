"""Import preview, commit, listing and undo routes."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Annotated

from fastapi import (
    APIRouter,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)

from chavanni.core.db.connect import write_tx
from chavanni.core.ingest.file_guidance import UnknownFileError, build_unknown_file_info
from chavanni.core.ingest.models import (
    ColumnMappingSuggestedError,
    CommitBlockedError,
    ImportPreview,
    IngestionError,
    OwnerConflictError,
    PreviewOutdatedError,
)
from chavanni.core.ingest.parsers.mapped import (
    MappingQuestionsError,
    analyze_mapping,
    delete_saved_mapping,
    list_saved_mappings,
)
from chavanni.core.ingest.pipeline import (
    RereadContext,
    commit_import,
    commit_reread_import,
    preview_import_with_auto_unlock,
    reread_import_preview,
    reverse_import,
)
from chavanni.core.ingest.pipeline.common import (
    group_question_prompt,
    pan_confirmation_required,
    pan_required_message,
)
from chavanni.core.ledger.quality import (
    plain_units,
)
from chavanni.core.log_redaction import (
    mask_pans_in_filename,
    mask_pans_in_filename_keep_example,
    redact_text,
    redact_text_keep_example,
)
from chavanni.core.permissions import (
    harden_permissions,
)
from chavanni.core.secrets import mask_pan
from chavanni.web.auth import (
    require_full_session,
)
from chavanni.web.presenters import (
    _s,
)
from chavanni.web.routes.common import (
    DbDep,
    get_config,
    schedule_price_refresh_if_needed,
)
from chavanni.web.schemas import (
    ColumnMappingPlanDto,
    CommitImportRequest,
    DepositoryGroupDto,
    DiffEventDto,
    HoldingChangeDto,
    ImportCommitResponse,
    ImportFileDto,
    ImportPreviewErrorResponse,
    ImportPreviewResponse,
    LostEditDto,
    OwnerConflictDto,
    PreviewOutdatedDto,
    RereadPreviewDto,
    ReverseImportDto,
    SavedColumnMappingDto,
    SettledDepositoryRowDto,
    SqliteId,
    UnconfirmedAccountDto,
    UndoDecisionDto,
    _check_sqlite_id,
)

log = logging.getLogger(__name__)


router = APIRouter()

_PREVIEW_CACHE: dict[str, tuple[ImportPreview, bytes, datetime, str, int, RereadContext | None]] = {}
_PREVIEW_LOCK = Lock()
_MAX_PREVIEW_CACHE = 128
_MAX_IMPORT_BYTES = 50 * 1024 * 1024
_GROUP_KEY_SECRET = secrets.token_bytes(32)
_ACCOUNT_KEY_SECRET = secrets.token_bytes(32)
_ACCOUNT_KEY_INTERNALS: dict[str, str] = {}


def _public_account_key(internal: str) -> str:
    public = "acct_" + hmac.new(
        _ACCOUNT_KEY_SECRET, internal.encode(), hashlib.sha256
    ).hexdigest()[:32]
    _ACCOUNT_KEY_INTERNALS[public] = internal
    return public


def _private_account_key(key: str) -> bool:
    """An account key that carries a PAN (a Chavanni CSV person's block)."""
    return "@" in key


def _public_account_keys(accounts: list) -> tuple[dict[str, str], dict[str, str]]:
    """Map parser account keys (which can contain a PAN) to opaque keys for the browser.

    The same account keeps its key across previews in this process, so files can still be
    merged, while a PAN never travels in an account_key.
    """
    public_by_internal: dict[str, str] = {}
    internal_by_public: dict[str, str] = {}
    for acc in accounts:
        key = acc.account_key
        if key in public_by_internal:
            continue
        public = _public_account_key(key) if _private_account_key(key) else key
        public_by_internal[key] = public
        internal_by_public[public] = key
    return public_by_internal, internal_by_public


def _parse_form_object(raw: str | None, name: str) -> dict[str, object]:
    """A form field that holds a JSON object; empty when it wasn't sent."""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = None
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail=f"{name} must be a JSON object.")
    return {str(k): v for k, v in parsed.items()}


def _parse_confirmations(raw: str | None) -> dict[str, str]:
    return {
        _ACCOUNT_KEY_INTERNALS.get(k, k): str(v)
        for k, v in _parse_form_object(raw, "pan_confirmations").items()
    }


def _parse_account_overrides(raw: str | None) -> dict[str, int]:
    cleaned: dict[str, int] = {}
    for key, value in _parse_form_object(raw, "account_overrides").items():
        try:
            cleaned[_ACCOUNT_KEY_INTERNALS.get(key, key)] = _check_sqlite_id(value)
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=400, detail="account_overrides must map account keys to whole ids."
            ) from exc
    return cleaned


def _parse_conflict_resolutions(raw: str | None) -> dict[int, str]:
    cleaned: dict[int, str] = {}
    for key, value in _parse_form_object(raw, "conflict_resolutions").items():
        if not (key.isascii() and key.isdigit() and len(key) <= 9):
            raise HTTPException(
                status_code=400, detail="conflict_resolutions must map row numbers to answers."
            )
        cleaned[int(key)] = str(value)
    return cleaned


def _public_key_for(internal: str | None) -> str | None:
    if internal is None:
        return None
    return _public_account_key(internal) if _private_account_key(internal) else internal


def _known_pans(conn) -> list[str]:
    return [str(r["pan"]) for r in conn.execute("SELECT pan FROM pans ORDER BY rowid")]


def _file_text(value: object, known_pans: list[str]) -> str:
    return mask_pans_in_filename(value, known_pans)


def _file_error_text(value: object, known_pans: list[str]) -> str:
    return mask_pans_in_filename_keep_example(value, known_pans)


def _preview_error(exc: BaseException, known_pans: list[str] | None = None) -> HTTPException:
    known = known_pans or []
    if isinstance(exc, UnknownFileError):
        detail = exc.detail()
        detail["message"] = _file_error_text(str(detail.get("message") or ""), known)
        detail["columns"] = [redact_text(c) for c in detail.get("columns", [])]
        return HTTPException(status_code=400, detail=detail)
    if isinstance(exc, MappingQuestionsError):
        return HTTPException(
            status_code=400,
            detail={
                "code": "mapping_questions",
                "message": _file_error_text(str(exc), known),
                "missing": [_file_error_text(m, known) for m in exc.missing],
            },
        )
    if isinstance(exc, ColumnMappingSuggestedError):
        return HTTPException(
            status_code=400,
            detail={
                "code": "column_mapping_suggested",
                "message": _file_error_text(str(exc), known),
                "can_match_columns": True,
            },
        )
    if isinstance(exc, OwnerConflictError):
        return HTTPException(
            status_code=400,
            detail=OwnerConflictDto(
                account_key=_public_key_for(exc.account_key),
                message=_file_error_text(str(exc), known),
            ).model_dump(),
        )
    return HTTPException(status_code=400, detail=_file_error_text(str(exc), known))


def _public_group_key(group_key: str) -> str:
    return hmac.new(_GROUP_KEY_SECRET, group_key.encode(), hashlib.sha256).hexdigest()[:32]


def _public_depository_group_keys(groups: list) -> tuple[dict[str, str], dict[str, str]]:
    """Map internal (PAN, instrument) group keys to opaque keys safe for the browser.

    Keyed with a per-process secret: a plain hash could be reversed by trying every possible PAN.
    The same group keeps its key when a file is previewed again, so given answers stay with it.
    """
    public_by_internal: dict[str, str] = {}
    internal_by_public: dict[str, str] = {}
    for g in groups:
        public = _public_group_key(g.group_key)
        public_by_internal[g.group_key] = public
        internal_by_public[public] = g.group_key
    return public_by_internal, internal_by_public


def _reread_dto(
    prev: ImportPreview,
    context: RereadContext,
    public_by_internal: dict[str, str],
    public_accounts: dict[str, str],
    known_pans: list[str] | None = None,
) -> RereadPreviewDto:
    known = known_pans or []
    answers = {
        public_by_internal[gkey]: action
        for gkey, action in context.depository_answers.items()
        if gkey in public_by_internal
    }
    return RereadPreviewDto(
        import_file_id=context.import_file_id,
        undo_decisions=[
            UndoDecisionDto(
                import_file_id=d.import_file_id,
                filename=_file_text(d.filename, known),
                instrument=_file_text(d.instrument, known),
                kind=d.kind,
                what_was_done=_file_text(d.what_was_done, known),
                if_wrong=_file_text(d.if_wrong, known),
            )
            for d in context.undo_decisions
        ],
        lost_edits=[
            LostEditDto(
                kind=edit.kind,
                instrument=edit.instrument,
                account=edit.account,
                message=edit.message,
            )
            for edit in context.lost_edits
        ],
        holding_changes=[
            HoldingChangeDto(
                person=change.person,
                account=change.account,
                name=change.name,
                units_before=plain_units(change.units_before),
                units_after=plain_units(change.units_after),
            )
            for change in (() if context.unanswered else context.holding_changes)
        ],
        nothing_changes=context.nothing_changes and not context.unanswered,
        unanswered=context.unanswered,
        starting_pan_confirmations={
            public_accounts.get(k, k): v for k, v in context.confirmations.items()
        },
        starting_account_overrides={
            public_accounts.get(k, k): v for k, v in context.account_overrides.items()
        },
        starting_conflict_resolutions=dict(context.conflict_resolutions),
        starting_depository_answers=answers,
    )


def _cache_preview_response(
    prev: ImportPreview,
    raw: bytes,
    request: Request,
    context: RereadContext | None = None,
    known_pans: list[str] | None = None,
) -> ImportPreviewResponse:
    known = known_pans or []
    public_by_internal, _internal_by_public = _public_depository_group_keys(prev.depository_groups)
    public_accounts, _internal_accounts = _public_account_keys(list(prev.accounts))
    account_keys = set(public_accounts)
    account_keys.update(u.account_key for u in prev.unconfirmed_accounts)
    account_keys.update(d.account_key for d in prev.diff_events)
    for key in account_keys - set(public_accounts):
        public_accounts[key] = _public_account_key(key) if _private_account_key(key) else key
    token = secrets.token_urlsafe(18)
    data_ctx = getattr(request.state, "data_context", None)
    preview_mode = data_ctx.mode if data_ctx is not None else "real"
    preview_generation = data_ctx.generation if data_ctx is not None else 0
    with _PREVIEW_LOCK:
        now = datetime.now(UTC)
        expired = [
            k for k, (_, _, ts, _, _, _) in _PREVIEW_CACHE.items() if now - ts > timedelta(minutes=30)
        ]
        for k in expired:
            _PREVIEW_CACHE.pop(k, None)
        while len(_PREVIEW_CACHE) >= _MAX_PREVIEW_CACHE:
            oldest_tok = min(_PREVIEW_CACHE, key=lambda k: _PREVIEW_CACHE[k][2])
            _PREVIEW_CACHE.pop(oldest_tok, None)
        _PREVIEW_CACHE[token] = (
            prev,
            raw,
            now,
            preview_mode,
            preview_generation,
            context,
        )

    return ImportPreviewResponse(
        preview_token=token,
        file_sha256=prev.file_sha256,
        filename=_file_text(prev.filename, known),
        source_kind=prev.source_kind,
        parser_version=prev.parser_version,
        already_imported=prev.already_imported,
        existing_import_id=prev.existing_import_id,
        new_count=prev.new_count,
        duplicate_count=prev.duplicate_count,
        conflict_count=prev.conflict_count,
        skipped_before_count=prev.skipped_before_count,
        settles_count=prev.settles_count,
        question_count=prev.question_count,
        snapshot_count=len(prev.snapshots),
        unconfirmed_accounts=[
            UnconfirmedAccountDto(
                account_key=public_accounts[u.account_key],
                institution=u.institution,
                external_id=(
                    u.external_id
                ),
                kind=u.kind,
                detected_pan=u.detected_pan,
                existing_pan=u.existing_pan,
                holding_pattern=u.holding_pattern,
                needs_confirmation=u.needs_confirmation,
                is_secondary_joint_copy=u.is_secondary_joint_copy,
                pan_required=pan_confirmation_required(u),
                pan_required_message=(
                    pan_required_message(u) if pan_confirmation_required(u) else None
                ),
                confirmed_pan=u.confirmed_pan,
                linked_account_without_pan=u.linked_account_without_pan,
                owner_conflict=u.owner_conflict is not None,
                owner_choice_required=u.owner_choice_required,
            )
            for u in prev.unconfirmed_accounts
        ],
        diff_events=[
            DiffEventDto(
                row_index=d.row_index,
                conflicting_event_id=d.conflicting_event_id,
                skipped_before=d.skipped_before,
                status=d.status,
                reason=redact_text(d.reason),
                account_key=public_accounts[d.account_key],
                account_label=d.account_label,
                instrument_key=d.instrument_key,
                instrument_name=d.instrument_name,
                isin=d.isin,
                event_type=d.event_type,
                trade_date=d.trade_date.isoformat(),
                quantity=f"{d.quantity:.4f}",
                price=_s(d.price) or "0.00",
                amount=_s(d.amount) or "0.00",
                fees=_s(d.fees) or "0.00",
                settled_quantity=f"{d.settled_quantity:.4f}",
                question_kind=d.question_kind,
                group_key=(
                    public_by_internal.get(d.group_key, redact_text(d.group_key))
                    if d.group_key
                    else None
                ),
                statement_units=(
                    plain_units(d.statement_units) if d.statement_units is not None else None
                ),
                statement_explained=(
                    plain_units(d.statement_explained) if d.statement_explained is not None else None
                ),
            )
            for d in prev.diff_events
        ],
        depository_groups=[
            DepositoryGroupDto(
                group_key=public_by_internal[g.group_key],
                pan=mask_pan(g.pan) if g.pan else None,
                instrument_key=g.instrument_key,
                instrument_name=g.instrument_name,
                isin=g.isin,
                row_indices=list(g.row_indices),
                add_units=f"{g.add_units:.4f}",
                skip_units=f"{g.skip_units:.4f}",
                question_kind=g.question_kind,
                needs_answer=g.needs_answer,
                reason=redact_text(g.reason),
                has_broker_trades=g.has_broker_trades,
                question_prompt=group_question_prompt(g) if g.needs_answer else None,
                suggested_answer=g.suggested_answer,
            )
            for g in prev.depository_groups
        ],
        settled_depository=[
            SettledDepositoryRowDto(
                event_id=r.event_id,
                account_label=r.account_label,
                event_type=r.event_type,
                trade_date=r.trade_date.isoformat(),
                quantity=f"{r.quantity:.4f}",
                settled_quantity=f"{r.settled_quantity:.4f}",
                remainder=f"{r.remainder:.4f}",
                reason=r.reason,
            )
            for r in prev.settled_depository
        ],
        warnings=[_file_text(w, known) for w in prev.warnings],
        used_saved_mapping=prev.used_saved_mapping,
        column_mapping=prev.column_mapping,
        reread=(
            _reread_dto(prev, context, public_by_internal, public_accounts, known)
            if context is not None
            else None
        ),
    )


@router.post(
    "/api/imports/preview",
    response_model=ImportPreviewResponse,
    responses={400: {"model": ImportPreviewErrorResponse}},
    tags=["imports"],
)
def api_import_preview(
    request: Request,
    conn: DbDep,
    file: Annotated[UploadFile, File()],
    password: Annotated[str | None, Form()] = None,
    source_kind: Annotated[str | None, Form()] = None,
    force_reparse: Annotated[bool, Form()] = False,
    pan_confirmations: Annotated[str | None, Form()] = None,
    account_overrides: Annotated[str | None, Form()] = None,
    mapping: Annotated[str | None, Form()] = None,
) -> ImportPreviewResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    parsed_confirmations = _parse_confirmations(pan_confirmations)
    parsed_overrides = _parse_account_overrides(account_overrides)
    parsed_mapping = _parse_form_object(mapping, "mapping") if mapping else None
    raw = file.file.read(_MAX_IMPORT_BYTES + 1)
    if len(raw) > _MAX_IMPORT_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Uploaded statement exceeds 50 MB size limit.",
        )
    fname = file.filename or "upload.dat"
    try:
        prev = preview_import_with_auto_unlock(
            conn,
            cfg,
            raw,
            fname,
            password=password,
            source_kind=source_kind or None,
            force_reparse=force_reparse,
            pan_confirmations=parsed_confirmations,
            account_overrides=parsed_overrides,
            mapping=parsed_mapping or None,
        )
    except (IngestionError, ValueError) as exc:
        if isinstance(exc, MappingQuestionsError) and exc.from_saved:
            try:
                detail = UnknownFileError(build_unknown_file_info(raw, fname)).detail()
            except IngestionError as info_exc:
                raise _preview_error(info_exc, _known_pans(conn)) from info_exc
            detail["mapping_missing"] = [redact_text_keep_example(m) for m in exc.missing]
            detail["message"] = (
                "This file's saved column mapping needs answers before it can be imported. "
                'Use "Match the columns yourself" in the Inbox to answer them.'
            )
            raise HTTPException(status_code=400, detail=detail) from exc
        raise _preview_error(exc, _known_pans(conn)) from exc
    return _cache_preview_response(prev, raw, request, known_pans=_known_pans(conn))


@router.post(
    "/api/imports/mapping/plan",
    response_model=ColumnMappingPlanDto,
    responses={400: {"model": ImportPreviewErrorResponse}},
    tags=["imports"],
)
def api_mapping_plan(
    request: Request,
    conn: DbDep,
    file: Annotated[UploadFile, File()],
    sheet: Annotated[str | None, Form()] = None,
    mapping: Annotated[str | None, Form()] = None,
) -> ColumnMappingPlanDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    raw = file.file.read(_MAX_IMPORT_BYTES + 1)
    if len(raw) > _MAX_IMPORT_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Uploaded statement exceeds 50 MB size limit.",
        )
    fname = file.filename or "upload.dat"
    parsed_mapping = _parse_form_object(mapping, "mapping") if mapping else None
    try:
        plan = analyze_mapping(
            conn,
            raw,
            fname,
            sheet=sheet or None,
            mapping=parsed_mapping or None,
        )
    except (IngestionError, ValueError) as exc:
        raise _preview_error(exc, _known_pans(conn)) from exc
    return ColumnMappingPlanDto(**plan)


@router.get(
    "/api/imports/mapping/saved",
    response_model=list[SavedColumnMappingDto],
    tags=["imports"],
)
def api_saved_column_mappings(request: Request, conn: DbDep) -> list[SavedColumnMappingDto]:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    return [SavedColumnMappingDto(**row) for row in list_saved_mappings(conn)]


@router.delete("/api/imports/mapping/saved/{mapping_id}", tags=["imports"])
def api_delete_saved_column_mapping(
    mapping_id: SqliteId, request: Request, conn: DbDep
) -> dict[str, int]:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    with write_tx(conn):
        deleted = delete_saved_mapping(conn, int(mapping_id))
    if deleted == 0:
        raise HTTPException(status_code=404, detail="Saved column mapping not found.")
    return {"deleted": deleted}


@router.post(
    "/api/imports/{import_file_id}/reread",
    response_model=ImportPreviewResponse,
    responses={400: {"model": ImportPreviewErrorResponse}},
    tags=["imports"],
)
def api_reread_import(
    import_file_id: SqliteId,
    request: Request,
    conn: DbDep,
    password: Annotated[str | None, Form()] = None,
    source_kind: Annotated[str | None, Form()] = None,
    pan_confirmations: Annotated[str | None, Form()] = None,
    account_overrides: Annotated[str | None, Form()] = None,
    conflict_resolutions: Annotated[str | None, Form()] = None,
    depository_answers: Annotated[str | None, Form()] = None,
    use_saved_choices: Annotated[bool, Form()] = True,
) -> ImportPreviewResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    parsed_confirmations = _parse_confirmations(pan_confirmations)
    parsed_overrides = _parse_account_overrides(account_overrides)
    parsed_resolutions = _parse_conflict_resolutions(conflict_resolutions)
    parsed_answers = {
        k: str(v) for k, v in _parse_form_object(depository_answers, "depository_answers").items()
    }
    try:
        prev, raw, context = reread_import_preview(
            conn,
            cfg,
            int(import_file_id),
            password=password,
            source_kind=source_kind or None,
            pan_confirmations=parsed_confirmations,
            account_overrides=parsed_overrides,
            conflict_resolutions=parsed_resolutions,
            depository_answers=parsed_answers,
            answer_key=_public_group_key,
            use_saved_choices=use_saved_choices,
        )
    except (IngestionError, ValueError) as exc:
        raise _preview_error(exc, _known_pans(conn)) from exc
    return _cache_preview_response(prev, raw, request, context, known_pans=_known_pans(conn))


@router.post("/api/imports/commit", response_model=ImportCommitResponse, tags=["imports"])
def api_import_commit(
    body: CommitImportRequest, request: Request, conn: DbDep
) -> ImportCommitResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    with _PREVIEW_LOCK:
        entry = _PREVIEW_CACHE.get(body.preview_token)
    if entry is None:
        raise HTTPException(
            status_code=400, detail="Import preview expired. Please upload the file again."
        )
    prev, raw, _ts, preview_mode, preview_generation, context = entry
    data_ctx = getattr(request.state, "data_context", None)
    current_mode = data_ctx.mode if data_ctx is not None else "real"
    current_generation = data_ctx.generation if data_ctx is not None else 0
    if preview_mode != current_mode or preview_generation != current_generation:
        raise HTTPException(
            status_code=400,
            detail="The data changed since this preview was made. Please upload the file again.",
        )
    _public_by_internal, internal_by_public = _public_depository_group_keys(
        prev.depository_groups
    )
    public_accounts, internal_accounts = _public_account_keys(list(prev.accounts))
    account_keys = set(public_accounts)
    account_keys.update(u.account_key for u in prev.unconfirmed_accounts)
    account_keys.update(d.account_key for d in prev.diff_events)
    for key in account_keys - set(public_accounts):
        public_accounts[key] = _public_account_key(key) if _private_account_key(key) else key
    internal_accounts = {v: k for k, v in public_accounts.items()}
    if not body.pan_confirmations.keys() <= internal_accounts.keys():
        raise HTTPException(
            status_code=400,
            detail="A PAN confirmation does not match this preview. Please preview the file again.",
        )
    if not body.account_overrides.keys() <= internal_accounts.keys():
        raise HTTPException(
            status_code=400,
            detail="An account link does not match this preview. Please preview the file again.",
        )
    pan_confirmations = {
        internal_accounts[k]: v for k, v in body.pan_confirmations.items()
    }
    account_overrides = {
        internal_accounts[k]: v for k, v in body.account_overrides.items()
    }
    if not body.depository_answers.keys() <= internal_by_public.keys():
        raise HTTPException(
            status_code=400,
            detail="An answer does not match this preview. Please preview the file again.",
        )
    depository_answers = {
        internal_by_public[k]: v for k, v in body.depository_answers.items()
    }
    try:
        if context is not None:
            res = commit_reread_import(
                conn,
                cfg,
                prev,
                raw,
                context,
                pan_confirmations=pan_confirmations,
                include_conflicts=body.include_conflicts,
                conflict_resolutions=body.conflict_resolutions,
                depository_answers=depository_answers,
                account_overrides=account_overrides,
                confirm_lost_edits=body.confirm_lost_edits,
            )
        else:
            res = commit_import(
                conn,
                cfg,
                prev,
                raw,
                pan_confirmations=pan_confirmations,
                include_conflicts=body.include_conflicts,
                conflict_resolutions=body.conflict_resolutions,
                depository_answers=depository_answers,
                account_overrides=account_overrides,
            )
    except CommitBlockedError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "message": _file_error_text(str(exc), _known_pans(conn)),
                "missing": [
                    _file_error_text(m, _known_pans(conn))
                    for m in exc.missing
                ],
            },
        ) from exc
    except PreviewOutdatedError as exc:
        raise HTTPException(
            status_code=400,
            detail=PreviewOutdatedDto(
                message=_file_error_text(str(exc), _known_pans(conn))
            ).model_dump(),
        ) from exc
    except IngestionError as exc:
        raise HTTPException(
            status_code=400,
            detail=_file_error_text(str(exc), _known_pans(conn)),
        ) from exc
    # The raw statement was saved under the server's umask; make it private to this user.
    harden_permissions(cfg.imports_dir)
    # Fetch prices/history for any holding that now matters without a stored price; never blocks
    # or fails the commit when the network is slow or down.
    schedule_price_refresh_if_needed(cfg, conn)
    with _PREVIEW_LOCK:
        _PREVIEW_CACHE.pop(body.preview_token, None)
    return ImportCommitResponse(
        import_file_id=res.import_file_id,
        file_sha256=res.file_sha256,
        already_imported=res.already_imported,
        inserted_events=res.inserted_events,
        skipped_duplicates=res.skipped_duplicates,
        inserted_snapshots=res.inserted_snapshots,
        settled_events=res.settled_events,
        settled_stored_rows=res.settled_stored_rows,
        warnings=res.warnings,
    )


@router.get("/api/imports", response_model=list[ImportFileDto], tags=["imports"])
def list_imports(request: Request, conn: DbDep) -> list[ImportFileDto]:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    rows = conn.execute(
        """
        SELECT f.id, f.filename, f.source_kind, f.parser_version, f.imported_at, f.status,
               (SELECT count(*) FROM ledger_events le WHERE le.import_file_id = f.id AND le.event_type != 'REVERSAL'
                AND NOT EXISTS (SELECT 1 FROM ledger_events r WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id)) AS cnt
        FROM import_files f
        ORDER BY f.id DESC
        """
    ).fetchall()
    known = _known_pans(conn)
    return [
        ImportFileDto(
            id=r["id"],
            filename=_file_text(r["filename"], known),
            source_kind=r["source_kind"],
            parser_version=r["parser_version"],
            imported_at=r["imported_at"],
            status=r["status"],
            event_count=int(r["cnt"]),
        )
        for r in rows
    ]


@router.post(
    "/api/imports/{import_file_id}/reverse", response_model=ReverseImportDto, tags=["imports"]
)
def api_reverse_import(
    import_file_id: SqliteId, request: Request, conn: DbDep
) -> ReverseImportDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        res = reverse_import(conn, import_file_id)
    except IngestionError as exc:
        raise HTTPException(
            status_code=400,
            detail=_file_error_text(str(exc), _known_pans(conn)),
        ) from exc
    schedule_price_refresh_if_needed(cfg, conn)
    known = _known_pans(conn)
    return ReverseImportDto(
        import_file_id=import_file_id,
        reversed_events=res.reversed_events,
        restored_events=res.restored_events,
        decisions=[
            UndoDecisionDto(
                import_file_id=d.import_file_id,
                filename=_file_text(d.filename, known),
                instrument=_file_text(d.instrument, known),
                kind=d.kind,
                what_was_done=_file_text(d.what_was_done, known),
                if_wrong=_file_text(d.if_wrong, known),
            )
            for d in res.decisions
        ],
    )
