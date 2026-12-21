"""Settings, tokens, sessions, passkeys, secrets and backup routes."""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from fastapi import (
    APIRouter,
    HTTPException,
    Request,
    Response,
)

from chavanni.core.analytics.data_health import second_backup_status
from chavanni.core.backup_folders import (
    SecondBackupConfirmRequired,
    SecondBackupError,
    configure_second_backup_folder,
    list_backup_files,
)
from chavanni.core.clock import today_ist
from chavanni.core.db.backup import BackupError
from chavanni.core.db.connect import SCHEMA_VERSION, write_tx
from chavanni.core.db.full_backup import (
    FULL_BACKUP_EXTENSION,
    PassphraseError,
    create_full_backup_bytes,
)
from chavanni.core.ingest.accounts import normalize_account_name
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ledger.account_links import set_account_link
from chavanni.core.ledger.mutations import (
    list_ignored_instruments,
    remove_ignored_instrument,
)
from chavanni.core.log_redaction import redact_text
from chavanni.core.pans import pan_for_id
from chavanni.core.scheduler import get_job_schedules, update_job_schedule
from chavanni.core.secrets import SecretKeyError, list_secret_names, set_secret
from chavanni.core.settings import get_app_settings, set_app_settings
from chavanni.web.auth import (
    list_sessions,
    recovery_key_status,
    regenerate_recovery_key,
    require_full_session,
    revoke_other_sessions,
    revoke_session,
)
from chavanni.web.routes.common import (
    DataContextDep,
    DbDep,
    RealDbDep,
    get_config,
    get_real_config,
)
from chavanni.web.schemas import (
    AccountLinkResponse,
    AccountLinkUpdateRequest,
    BackupFileDto,
    IgnoredInstrumentDto,
    PanDto,
    PanRenameRequest,
    PanUpsertRequest,
    PasskeyDto,
    PreferencesUpdateRequest,
    PreferencesUpdateResponse,
    ReassignPanRequest,
    RecoveryKeyCreatedResponse,
    RecoveryKeyStatusDto,
    ScheduledJobDto,
    ScheduleUpdateRequest,
    SecondBackupFolderDto,
    SecretSetRequest,
    SessionDto,
    SettingsSummaryResponse,
    SignOutOthersResponse,
    SqliteId,
)

log = logging.getLogger(__name__)


router = APIRouter()

_PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


@router.get("/api/settings/summary", response_model=SettingsSummaryResponse, tags=["settings"])
def get_settings_summary(request: Request, conn: DbDep) -> SettingsSummaryResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    prefs = get_app_settings(conn)
    jmode = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
    dismissed_cnt = int(conn.execute("SELECT count(*) FROM dismissed_notes").fetchone()[0])
    db_size = cfg.db_path.stat().st_size if cfg.db_path.exists() else 0

    backups = [BackupFileDto(**b) for b in list_backup_files(cfg)]
    raw_files: list[Path] = []
    if cfg.imports_dir.is_dir():
        try:
            raw_files = [p for p in cfg.imports_dir.iterdir() if p.is_file() and not p.is_symlink()]
        except OSError:
            raw_files = []
    raw_size = 0
    for raw_file in raw_files:
        try:
            raw_size += raw_file.stat().st_size
        except OSError:
            pass
    second = second_backup_status(conn, cfg)

    return SettingsSummaryResponse(
        db_path=str(cfg.db_path),
        schema_version=SCHEMA_VERSION,
        db_size_bytes=db_size,
        journal_mode=jmode,
        preferences=prefs,
        dismissed_notes_count=dismissed_cnt,
        backups=backups,
        scheduled_jobs=[ScheduledJobDto(**j) for j in get_job_schedules(conn)],
        ignored_instruments=[IgnoredInstrumentDto(**it) for it in list_ignored_instruments(conn)],
        imports_path=str(cfg.imports_dir),
        raw_statements_count=len(raw_files),
        raw_statements_size_bytes=raw_size,
        second_backup=SecondBackupFolderDto(**second),
    )


@router.delete("/api/settings/ignored-instruments/{instrument_id}", tags=["settings"])
def restore_ignored_instrument(instrument_id: int, request: Request, conn: DbDep) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    removed = remove_ignored_instrument(conn, instrument_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Ignored instrument not found.")
    return {"restored": True, "instrument_id": instrument_id}


@router.put("/api/settings/schedules/{job_name}", response_model=ScheduledJobDto, tags=["settings"])
def put_job_schedule(
    job_name: str,
    body: ScheduleUpdateRequest,
    request: Request,
    conn: DbDep,
) -> ScheduledJobDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        updated = update_job_schedule(conn, job_name, enabled=body.enabled, cron=body.cron)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ScheduledJobDto(**updated)


@router.patch("/api/settings/preferences", response_model=PreferencesUpdateResponse, tags=["settings"])
def update_preferences(
    body: PreferencesUpdateRequest, request: Request, conn: DbDep
) -> PreferencesUpdateResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    prefs = dict(body.preferences)
    warning: str | None = None
    if "backup_second_dir" in prefs:
        try:
            normalized, warning = configure_second_backup_folder(
                cfg, prefs["backup_second_dir"], confirm=body.confirm_backup_second_dir
            )
        except SecondBackupConfirmRequired as exc:
            raise HTTPException(
                status_code=409,
                detail={"message": str(exc), "requires_confirmation": True},
            ) from exc
        except SecondBackupError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Could not save the second backup folder: {exc.strerror or exc}.",
            ) from exc
        prefs["backup_second_dir"] = normalized
    try:
        updated = set_app_settings(conn, prefs, config=cfg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    second = second_backup_status(conn, cfg)
    return PreferencesUpdateResponse(
        preferences=updated,
        warning=warning,
        second_backup=SecondBackupFolderDto(**second),
    )


@router.post("/api/settings/pans", response_model=PanDto, tags=["settings"])
def upsert_pan(body: PanUpsertRequest, request: Request, conn: DbDep) -> PanDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    pan = body.pan.strip().upper()
    if not _PAN_RE.match(pan):
        raise HTTPException(status_code=400, detail="PAN must match format ABCDE1234F.")
    now = datetime.now(UTC).isoformat()
    # A blank label must not fall back to the PAN: labels are shown unmasked in pickers.
    try:
        clean_label = normalize_account_name(body.label, field="Person label")
    except IngestionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    label = clean_label or f"Member {pan[-4:]}"
    with write_tx(conn):
        if body.is_primary:
            conn.execute("UPDATE pans SET is_primary = 0")
        conn.execute(
            """
            INSERT INTO pans (pan, label, is_primary, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(pan) DO UPDATE SET
                label = excluded.label,
                is_primary = excluded.is_primary
            """,
            (pan, label, 1 if body.is_primary else 0, now),
        )
        row = conn.execute("SELECT pan_id FROM pans WHERE pan = ?", (pan,)).fetchone()
    return PanDto(
        pan=pan, pan_id=row["pan_id"], label=redact_text(label), is_primary=body.is_primary
    )


@router.patch("/api/settings/pans/{pan_id}", response_model=PanDto, tags=["settings"])
def rename_pan(
    pan_id: str, body: PanRenameRequest, request: Request, conn: DbDep
) -> PanDto:
    """Rename a PAN using its opaque `pan_id`."""
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    clean_pan = pan_for_id(conn, pan_id)
    if clean_pan is None:
        raise HTTPException(status_code=404, detail="PAN not found.")
    row = conn.execute("SELECT * FROM pans WHERE pan = ?", (clean_pan,)).fetchone()
    is_prim = bool(body.is_primary) if body.is_primary is not None else bool(row["is_primary"])
    try:
        clean_label = normalize_account_name(body.label, field="Person label")
    except IngestionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    label = clean_label or f"Member {clean_pan[-4:]}"
    with write_tx(conn):
        if body.is_primary:
            conn.execute("UPDATE pans SET is_primary = 0")
        conn.execute(
            "UPDATE pans SET label = ?, is_primary = ? WHERE pan = ?",
            (label, 1 if is_prim else 0, clean_pan),
        )
    return PanDto(pan=clean_pan, pan_id=row["pan_id"], label=redact_text(label), is_primary=is_prim)


@router.post("/api/settings/accounts/{account_id}/reassign-pan", tags=["settings"])
def reassign_account_pan(
    account_id: int, body: ReassignPanRequest, request: Request, conn: DbDep
) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    new_pan = body.owner_pan.strip().upper()
    if not _PAN_RE.match(new_pan):
        raise HTTPException(status_code=400, detail="PAN must match format ABCDE1234F.")
    row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Account not found.")
    now = datetime.now(UTC).isoformat()
    moved_ids = [account_id]
    if str(row["kind"]) == "nps":
        moved_ids = [
            int(r["id"])
            for r in conn.execute(
                """
                SELECT id FROM accounts
                WHERE kind = 'nps' AND external_id = ? AND status = 'active'
                ORDER BY id
                """,
                (str(row["external_id"]),),
            )
        ]
        if account_id not in moved_ids:
            moved_ids.append(account_id)
        moved_ids.sort()
    with write_tx(conn):
        if conn.execute("SELECT 1 FROM pans WHERE pan = ?", (new_pan,)).fetchone() is None:
            conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, ?, 0, ?)",
                (new_pan, f"Member {new_pan[-4:]}", now),
            )
        marks = ",".join("?" for _ in moved_ids)
        conn.execute(
            f"UPDATE accounts SET owner_pan = ?, owner_confirmed_at = ? WHERE id IN ({marks})",
            (new_pan, now, *moved_ids),
        )
    return {
        "account_id": account_id,
        "owner_pan": new_pan,
        "moved_account_ids": moved_ids,
        "message": (
            "Moved all active NPS accounts of this PRAN together to the new PAN."
            if str(row["kind"]) == "nps"
            else "Account PAN updated."
        ),
    }


@router.put(
    "/api/settings/accounts/{account_id}/link",
    response_model=AccountLinkResponse,
    tags=["settings"],
)
def put_account_link(
    account_id: SqliteId,
    body: AccountLinkUpdateRequest,
    request: Request,
    conn: DbDep,
) -> AccountLinkResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    outside = body.outside_demat or body.holds_in_account_id == "outside"
    if outside and body.holds_in_account_id not in (None, "outside"):
        raise HTTPException(
            status_code=400,
            detail="Choose either a demat account or a demat outside Chavanni, not both.",
        )
    target = (
        None
        if outside or body.holds_in_account_id is None
        else int(body.holds_in_account_id)
    )
    try:
        result = set_account_link(
            conn,
            account_id,
            target,
            outside=outside,
            target_kind=body.target_kind,
            instrument_id=body.instrument_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return AccountLinkResponse(
        account_id=int(result["account_id"]),
        target_kind=result.get("target_kind"),
        instrument_id=result.get("instrument_id"),
        holds_in_account_id=result["holds_in_account_id"],
        outside_demat=bool(result.get("outside_demat", False)),
        message=(
            "Broker account set to a demat outside Chavanni."
            if result.get("outside_demat")
            else "Broker account fund folio link updated."
            if result.get("target_kind") == "folio"
            and result["holds_in_account_id"] is not None
            else "Broker account link updated."
            if result["holds_in_account_id"] is not None
            else "Broker account fund folio link removed."
            if result.get("target_kind") == "folio"
            else "Broker account link removed."
        ),
    )



@router.get("/api/settings/sessions", response_model=list[SessionDto], tags=["settings"])
def get_sessions(request: Request, conn: RealDbDep) -> list[SessionDto]:
    cfg = get_real_config(request)
    sess = require_full_session(request, conn, cfg)
    return [SessionDto(**r) for r in list_sessions(conn, sess.row_id)]


@router.post(
    "/api/settings/sessions/sign-out-others",
    response_model=SignOutOthersResponse,
    tags=["settings"],
)
def sign_out_other_sessions(
    request: Request, conn: RealDbDep, ctx: DataContextDep
) -> SignOutOthersResponse:
    cfg = get_real_config(request)
    sess = require_full_session(request, conn, cfg)
    return SignOutOthersResponse(signed_out=revoke_other_sessions(conn, sess.row_id))


@router.delete("/api/settings/sessions/{session_id}", tags=["settings"])
def sign_out_session(
    session_id: int, request: Request, conn: RealDbDep, ctx: DataContextDep
) -> dict:
    cfg = get_real_config(request)
    sess = require_full_session(request, conn, cfg)
    if session_id == sess.row_id:
        raise HTTPException(
            status_code=400,
            detail="This is the session you are using. Use Sign out to end it.",
        )
    if not revoke_session(conn, session_id):
        raise HTTPException(status_code=404, detail="Session not found.")
    return {"signed_out": True, "id": session_id}


@router.get("/api/settings/recovery-key", response_model=RecoveryKeyStatusDto, tags=["settings"])
def get_recovery_key_status(request: Request, conn: RealDbDep) -> RecoveryKeyStatusDto:
    cfg = get_real_config(request)
    require_full_session(request, conn, cfg)
    return RecoveryKeyStatusDto(**recovery_key_status(conn))


@router.post("/api/settings/recovery-key", response_model=RecoveryKeyCreatedResponse, tags=["settings"])
def post_recovery_key(
    request: Request, conn: RealDbDep, ctx: DataContextDep
) -> RecoveryKeyCreatedResponse:
    """Make a new recovery key; any unused earlier one stops working. Shown once."""
    cfg = get_real_config(request)
    require_full_session(request, conn, cfg)
    key, created = regenerate_recovery_key(conn)
    return RecoveryKeyCreatedResponse(recovery_key=key, created_at=created)


@router.get("/api/settings/passkeys", response_model=list[PasskeyDto], tags=["settings"])
def get_passkeys(request: Request, conn: RealDbDep) -> list[PasskeyDto]:
    cfg = get_real_config(request)
    require_full_session(request, conn, cfg)
    rows = conn.execute(
        "SELECT id, label, created_at, last_used_at FROM webauthn_credentials ORDER BY id DESC"
    ).fetchall()
    return [
        PasskeyDto(
            id=int(r["id"]),
            label=r["label"],
            created_at=r["created_at"],
            last_used_at=r["last_used_at"],
        )
        for r in rows
    ]


@router.delete("/api/settings/passkeys/{cred_id}", tags=["settings"])
def delete_passkey(
    cred_id: int, request: Request, conn: RealDbDep, ctx: DataContextDep
) -> dict:
    cfg = get_real_config(request)
    sess = require_full_session(request, conn, cfg)
    cnt = int(conn.execute("SELECT count(*) FROM webauthn_credentials").fetchone()[0])
    if cnt <= 1:
        raise HTTPException(
            status_code=400,
            detail="Cannot delete your only passkey. Register a replacement passkey first.",
        )
    with write_tx(conn):
        cur = conn.execute("DELETE FROM webauthn_credentials WHERE id = ?", (cred_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Passkey not found.")
        # Sessions do not record which passkey made them, and the passkey may have been removed
        # because the device holding it was lost: end every other session, keep this one.
        signed_out = conn.execute("DELETE FROM sessions WHERE id != ?", (sess.row_id,)).rowcount
    return {"deleted": True, "id": cred_id, "signed_out": signed_out}


@router.get("/api/settings/secrets", response_model=list[str], tags=["settings"])
def get_secrets_names(request: Request, conn: DbDep) -> list[str]:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    return list_secret_names(conn)


@router.post("/api/settings/secrets", tags=["settings"])
def save_secret(body: SecretSetRequest, request: Request, conn: DbDep) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    name = body.name.strip()
    if not name or not body.value:
        raise HTTPException(status_code=400, detail="Secret name and value are required.")
    if not _SECRET_NAME_RE.match(name):
        raise HTTPException(
            status_code=400,
            detail="Secret name may only contain letters, digits, '.', '_', and '-' (max 128 chars).",
        )
    try:
        set_secret(conn, cfg, name, body.value)
    except SecretKeyError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"saved": True, "name": name}


@router.delete("/api/settings/secrets/{name}", tags=["settings"])
def delete_secret(name: str, request: Request, conn: DbDep) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    clean_name = name.strip()
    if not _SECRET_NAME_RE.match(clean_name):
        raise HTTPException(status_code=400, detail="Invalid secret name.")
    with write_tx(conn):
        cur = conn.execute("DELETE FROM secrets WHERE name = ?", (clean_name,))
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Secret not found.")
    return {"deleted": True, "name": clean_name}


@router.post("/api/settings/notes/reset", tags=["settings"])
def reset_dismissed_notes(request: Request, conn: DbDep) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    with write_tx(conn):
        cur = conn.execute("DELETE FROM dismissed_notes")
    return {"cleared": cur.rowcount}


@router.post("/api/backup/full", tags=["settings"])
async def create_full_backup_api(request: Request, conn: DbDep) -> Response:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=400, detail="Send a JSON object with a text passphrase."
        ) from exc
    if not isinstance(body, dict) or not isinstance(body.get("passphrase"), str):
        raise HTTPException(
            status_code=400, detail="Send a JSON object with a text passphrase."
        )
    passphrase = body["passphrase"]
    try:
        content = create_full_backup_bytes(cfg, conn, passphrase)
    except (PassphraseError, BackupError, UnicodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Could not create the backup: {exc.strerror or exc}",
        ) from exc
    sample_part = "sample-" if cfg.sample_mode else ""
    filename = f"chavanni-full-{sample_part}{today_ist().isoformat()}{FULL_BACKUP_EXTENSION}"
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
