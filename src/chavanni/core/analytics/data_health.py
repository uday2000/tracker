"""One read-only Data Health model for the web page, API and MCP (issue #18).

The page adds no rules of its own: every item comes from the data-quality model in
`core/ledger/quality.py`, Reconcile (`core/ledger/engine.py` + `settlement.py`), and the existing
source/freshness/backup facts. Web and MCP both call `build_data_health()` so they return the same
content for the same data.

All PANs, accounts, names and statements in tests are made up.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from chavanni.core.account_labels import account_label as format_account_label
from chavanni.core.analytics.income import compute_income
from chavanni.core.analytics.lookthrough import compute_look_through
from chavanni.core.analytics.returns import returns_left_out
from chavanni.core.backup_folders import (
    marker_problem,
    read_second_copy_metadata,
)
from chavanni.core.clock import to_ist_date, today_ist
from chavanni.core.config import Config
from chavanni.core.db import restore as restore_mod
from chavanni.core.installation import installation_id
from chavanni.core.jobs import latest_feed_check, latest_feed_data_date, latest_feed_run
from chavanni.core.ledger.engine import (
    compute_holdings,
    compute_reconcile,
    due_bonuses,
    fy_bounds,
    has_scope_events,
    indian_fy,
    replay_lots,
)
from chavanni.core.ledger.isin_history import canonical_instrument_id, instrument_group_ids
from chavanni.core.ledger.models import ZERO, ImportCoverage, Ledger, ReplayResult
from chavanni.core.ledger.quality import (
    COST_UNKNOWN,
    DEMAT_LINK_UNVERIFIED,
    DISCLOSURE_INVALID,
    DISCLOSURE_STALE,
    DISPOSAL_VALUE_UNKNOWN,
    NO_DISCLOSURE,
    PARTIAL_DISCLOSURE,
    PURCHASE_DATE_UNKNOWN,
    REASON_ORDER,
    SALE_PRICE_UNKNOWN,
    UNKNOWN_CLASS,
    UNMATCHED_DISPOSAL,
    QualityReason,
    event_quality,
    event_reason_breakdowns,
    holding_quality,
    incomplete_row_quality,
    make_reason,
    mismatch_reasons,
    realized_row_quality,
    reason_spec,
)
from chavanni.core.ledger.settlement import find_possible_double_counts
from chavanni.core.log_redaction import redact_text
from chavanni.core.secrets import mask_pan
from chavanni.core.settings import get_app_settings
from chavanni.core.tax.gains import realized_gains

__all__ = [
    "SOURCE_LABELS",
    "FEED_LABELS",
    "backup_state_stamp",
    "build_data_health",
    "latest_good_backup",
    "second_backup_status",
    "statement_source_limit_days",
]

SOURCE_LABELS: dict[str, str] = {
    "cas_cams": "CAMS MF CAS",
    "cas_kfintech": "KFintech MF CAS",
    "cas_nsdl": "NSDL Demat CAS",
    "cas_cdsl": "CDSL Demat CAS",
    "zerodha_tradebook": "Zerodha tradebook",
    "cdsl_dpc9": "CDSL Easi transaction file",
    "chavanni_csv": "Chavanni CSV",
}

FEED_LABELS: dict[str, str] = {
    "sync-nav": "AMFI NAV",
    "sync-bhavcopy": "NSE Bhavcopy",
    "sync-benchmark": "Nifty 50 TRI",
}

# Look-through coverage reasons shown on Data Health. `not_equity` is deliberately omitted: a
# gold/debt fund or REIT not being a company share is normal, not a problem to fix.
_LOOKTHROUGH_REASON_CODES = frozenset(
    {
        NO_DISCLOSURE,
        DISCLOSURE_STALE,
        DISCLOSURE_INVALID,
        UNKNOWN_CLASS,
        PARTIAL_DISCLOSURE,
    }
)

_ITEM_RANK: dict[str, int] = {code: i for i, code in enumerate(REASON_ORDER)}
_ITEM_RANK.update(
    {
        "double_count": len(REASON_ORDER),
        "source_due": len(REASON_ORDER) + 1,
        "source_gap": len(REASON_ORDER) + 2,
        "feed_error": len(REASON_ORDER) + 3,
        "feed_stale": len(REASON_ORDER) + 4,
        "backup_missing": len(REASON_ORDER) + 5,
        "backup_old": len(REASON_ORDER) + 6,
        "backup_damaged": len(REASON_ORDER) + 7,
        "backup_failed": len(REASON_ORDER) + 8,
        "backup_second_failed": len(REASON_ORDER) + 9,
        "isin_link_suggestion": len(REASON_ORDER) + 10,
        "folio_link_unverified": len(REASON_ORDER) + 11,
    }
)

BACKUP_DAILY_RE = re.compile(r"^chavanni-(\d{4}-\d{2}-\d{2})\.db$")
BACKUP_MAX_AGE_DAYS = 7
# Reasons that are about the sale itself: a held lot never adds to them.
_DISPOSAL_REASONS = frozenset(
    {UNMATCHED_DISPOSAL, SALE_PRICE_UNKNOWN, DISPOSAL_VALUE_UNKNOWN}
)
_BACKUP_CACHE_LOCK = threading.Lock()
_BACKUP_CHECK_CACHE: dict[tuple[str, int, int], bool] = {}


def _live_account(acc: object) -> bool:
    return (
        getattr(acc, "status", None) != "superseded"
        and getattr(acc, "superseded_by", None) is None
    )


def _s(value: Decimal | None, places: int = 2) -> str | None:
    if value is None:
        return None
    return f"{value:.{places}f}"


def _source_label(source_kind: str) -> str:
    label = SOURCE_LABELS.get(source_kind)
    if label:
        return label
    return source_kind.replace("_", " ").strip().title() or source_kind


def _pan_id_for(ledger: Ledger, pan: str | None) -> str | None:
    if not pan:
        return None
    info = ledger.pans.get(pan)
    return info.pan_id if info and info.pan_id else None


def _people_key(ledger: Ledger, pans: Iterable[str | None]) -> str:
    """Opaque person id(s) for item keys; never a raw PAN."""
    ids = sorted({pid for p in pans if (pid := _pan_id_for(ledger, p))})
    return "+".join(ids) if ids else "family"


def _instrument_people_key(
    ledger: Ledger,
    instrument_id: int,
    pan: str | None,
    scope_pan_id: str | None,
) -> str:
    if pan:
        return scope_pan_id or _people_key(ledger, [pan])
    owners: set[str] = set()
    for ev in ledger.events:
        if ev.instrument_id == instrument_id:
            acc = ledger.accounts.get(ev.account_id)
            if acc is not None and acc.owner_pan:
                owners.add(acc.owner_pan)
    for snap in ledger.snapshots:
        if snap.instrument_id == instrument_id:
            acc = ledger.accounts.get(snap.account_id)
            if acc is not None and acc.owner_pan:
                owners.add(acc.owner_pan)
    return _people_key(ledger, owners)


def statement_source_limit_days(
    source_kind: str, limits: Mapping[str, int]
) -> int | None:
    """The live Settings limit for a statement kind; bulk CSV has no renewal due date."""
    if source_kind.startswith("cas_"):
        return int(limits["cas"])
    if source_kind in ("zerodha_tradebook", "cdsl_dpc9"):
        return int(limits["broker"])
    return None


def _limits_from_settings(conn: sqlite3.Connection, cfg: Config) -> dict[str, int]:
    prefs = get_app_settings(conn)
    return {
        "cas": int(prefs.get("staleness_cas_days", cfg.staleness_days.get("cas_cams", 35))),
        "broker": int(
            prefs.get("staleness_broker_days", cfg.staleness_days.get("zerodha_tradebook", 35))
        ),
        "amfi_nav": int(prefs.get("staleness_nav_days", cfg.staleness_days.get("amfi_nav", 3))),
        "nse_bhavcopy": int(
            prefs.get("staleness_bhavcopy_days", cfg.staleness_days.get("nse_bhavcopy", 4))
        ),
    }


def _link(
    path: str | None,
    *,
    pan_id: str | None = None,
    instrument_id: int | None = None,
    tab: str | None = None,
    job: str | None = None,
) -> str | None:
    """Attach the current person filter and an exact instrument/tab/job to a plain screen path."""
    if not path:
        return None
    parts = urlsplit(path)
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    if pan_id:
        params.setdefault("pan_id", pan_id)
    if instrument_id is not None and parts.path in ("/holdings", "/tax"):
        params.setdefault("instrument", str(instrument_id))
    if tab is None and parts.path == "/inbox":
        tab = "upload"
    if tab:
        params.setdefault("tab", tab)
    if job:
        params.setdefault("job", job)
    query = urlencode(sorted(params.items()))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _item(
    *,
    key: str,
    category: str,
    code: str,
    label: str,
    state: str,
    subject: str,
    subject_kind: str,
    count: int = 1,
    value: Decimal | None = None,
    explanation: str,
    detail: str | None = None,
    instrument_id: int | None = None,
    account_id: int | None = None,
    account_label: str | None = None,
    link_path: str | None = None,
    link_label: str | None = None,
) -> dict[str, Any]:
    return {
        "key": key,
        "category": category,
        "code": code,
        "label": label,
        "state": state,
        "subject": subject,
        "subject_kind": subject_kind,
        "instrument_id": instrument_id,
        "account_id": account_id,
        "account_label": account_label,
        "count": max(1, int(count)),
        "value": _s(value),
        "value_unknown": value is None,
        "explanation": explanation,
        "detail": detail,
        "link_path": link_path,
        "link_label": link_label,
    }


def _merge_coverage(covs: Iterable[ImportCoverage]) -> tuple[list[dict[str, str | None]], list[dict[str, Any]]]:
    """Merge covered intervals and return (periods, gaps between them)."""
    raw: list[tuple[date | None, date | None]] = []
    for cov in covs:
        start, end = cov.coverage_start, cov.coverage_end
        if start is None and end is None:
            continue
        if start is not None and end is not None and start > end:
            start, end = end, start
        raw.append((start, end))
    raw.sort(key=lambda p: (p[0] or date.min, p[1] or p[0] or date.max))

    merged: list[list[date | None]] = []
    for start, end in raw:
        if start is None or end is None:
            merged.append([start, end])
            continue
        if merged:
            prev = merged[-1]
            if prev[0] is not None and prev[1] is not None and start <= prev[1] + timedelta(days=1):
                if end > prev[1]:
                    prev[1] = end
                continue
        merged.append([start, end])

    gaps: list[dict[str, Any]] = []
    for prev, nxt in zip(merged, merged[1:], strict=False):
        if prev[1] is not None and nxt[0] is not None and nxt[0] > prev[1] + timedelta(days=1):
            gap_start = prev[1] + timedelta(days=1)
            gap_end = nxt[0] - timedelta(days=1)
            gaps.append(
                {
                    "start": gap_start.isoformat(),
                    "end": gap_end.isoformat(),
                    "days": max(1, (nxt[0] - prev[1]).days - 1),
                }
            )
    periods = [
        {
            "start": p[0].isoformat() if p[0] is not None else None,
            "end": p[1].isoformat() if p[1] is not None else None,
        }
        for p in merged
    ]
    return periods, gaps


def _statement_sources(
    ledger: Ledger,
    *,
    pan: str | None,
    limits: Mapping[str, int],
    today: date,
    pan_id: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    grouped: dict[tuple[str, int], list[ImportCoverage]] = defaultdict(list)
    for cov in ledger.import_coverage:
        acc = ledger.accounts.get(cov.account_id)
        if acc is None:
            continue
        if pan and acc.owner_pan != pan:
            continue
        if acc.status == "superseded" or acc.superseded_by is not None:
            continue
        grouped[(cov.source_kind, cov.account_id)].append(cov)

    sources: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    for (kind, account_id), covs in sorted(
        grouped.items(), key=lambda kv: (_source_label(kv[0][0]), kv[0][1])
    ):
        acc = ledger.accounts.get(account_id)
        if acc is None:
            continue
        import_dates = [c.import_date for c in covs if c.import_date is not None]
        last_import = max(import_dates) if import_dates else ledger.import_latest_dates.get(kind)
        limit = statement_source_limit_days(kind, limits)
        age = (today - last_import).days if last_import is not None else None
        due = limit is not None and (age is None or age > limit)
        periods, gaps = _merge_coverage(covs)
        account_label = redact_text(format_account_label(acc.institution, acc.external_id, acc.kind))
        source_label = _source_label(kind)
        owner_key = _pan_id_for(ledger, acc.owner_pan) or "family"
        sources.append(
            {
                "source_kind": kind,
                "source_label": source_label,
                "account_id": account_id,
                "account_label": account_label,
                "last_import_date": last_import.isoformat() if last_import else None,
                "days_since_import": age,
                "limit_days": limit,
                "due": due,
                "coverage_periods": periods,
                "gaps": gaps,
            }
        )
        if due:
            detail = (
                f"Last imported {age} days ago; the limit in Settings is {limit} days."
                if age is not None
                else f"No import date is recorded; the limit in Settings is {limit} days."
            )
            items.append(
                _item(
                    key=f"source_due:{kind}:{owner_key}:{account_id}",
                    category="source",
                    code="source_due",
                    label="Statement due",
                    state="incomplete",
                    subject=source_label,
                    subject_kind="account",
                    account_id=account_id,
                    account_label=account_label,
                    explanation=(
                        "A newer statement is due under the staleness limit in Settings. "
                        "Import it in Inbox & Sync so recent activity is not missing."
                    ),
                    detail=detail,
                    link_path=_link("/inbox", pan_id=pan_id, tab="upload"),
                    link_label="Import statement",
                )
            )
        if gaps:
            gap_text = ", ".join(
                f"{g['start']} to {g['end']} ({g['days']} days)" for g in gaps
            )
            items.append(
                _item(
                    key=f"source_gap:{kind}:{owner_key}:{account_id}",
                    category="source",
                    code="source_gap",
                    label="Coverage gap",
                    state="incomplete",
                    subject=source_label,
                    subject_kind="account",
                    account_id=account_id,
                    account_label=account_label,
                    count=len(gaps),
                    explanation=(
                        "Some dates are not covered by any imported statement for this account. "
                        "Import a statement that covers the gap."
                    ),
                    detail=f"Gap: {gap_text}.",
                    link_path=_link("/inbox", pan_id=pan_id, tab="upload"),
                    link_label="Import statement",
                )
            )
    return sources, items


def _feed_stale_limit(job_name: str, limits: Mapping[str, int]) -> int:
    if job_name == "sync-nav":
        return int(limits["amfi_nav"])
    if job_name == "sync-bhavcopy":
        return int(limits["nse_bhavcopy"])
    return max(int(limits["amfi_nav"]), 5)


def _feed_facts(
    conn: sqlite3.Connection,
    *,
    limits: Mapping[str, int],
    today: date,
    pan_id: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    feeds: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    for job_name, label in FEED_LABELS.items():
        data_date = latest_feed_data_date(conn, job_name)
        age = (today - data_date).days if data_date else None
        limit = _feed_stale_limit(job_name, limits)
        stale = age is None or age > limit
        run = latest_feed_run(conn, job_name)
        success = latest_feed_check(conn, job_name)
        run_error = redact_text(run.error) if run.error else None
        feeds.append(
            {
                "job_name": job_name,
                "label": label,
                "data_date": data_date.isoformat() if data_date else None,
                "age_days": age,
                "limit_days": limit,
                "stale": stale,
                "last_run_at": run.last_run_at,
                "last_run_status": run.status,
                "last_error": run_error,
                "last_success_at": success.last_checked_at,
            }
        )
        if run.status == "failed":
            items.append(
                _item(
                    key=f"feed_error:{job_name}",
                    category="feed",
                    code="feed_error",
                    label="Latest run failed",
                    state="unknown",
                    subject=label,
                    subject_kind="feed",
                    explanation=(
                        "The latest sync run for this feed failed. Open Inbox & Sync to read the "
                        "error and run it again."
                    ),
                    detail=run_error,
                    link_path=_link("/inbox", pan_id=pan_id, tab="jobs", job=job_name),
                    link_label="Open sync jobs",
                )
            )
        if stale:
            detail = (
                f"Data is from {data_date.isoformat()} ({age} days old); the limit is {limit} days."
                if data_date and age is not None
                else f"No data date is recorded; the limit is {limit} days."
            )
            items.append(
                _item(
                    key=f"feed_stale:{job_name}",
                    category="feed",
                    code="feed_stale",
                    label="No price data yet" if data_date is None else "Price data is old",
                    state="unknown",
                    subject=label,
                    subject_kind="feed",
                    explanation=(
                        "The data is missing or older than the limit for this feed. Run the feed "
                        "sync in Inbox & Sync so prices and returns use current data."
                    ),
                    detail=detail,
                    link_path=_link("/inbox", pan_id=pan_id, tab="jobs", job=job_name),
                    link_label="Run sync job",
                )
            )
    return feeds, items


def _backup_candidates(
    backups_dir: Path, kinds: tuple[str, ...] = ("daily", "monthly")
) -> list[dict[str, Any]]:
    """Every backup file with its date, size and modification time, newest first."""
    out: list[dict[str, Any]] = []
    for kind in kinds:
        try:
            paths = list((backups_dir / kind).glob("chavanni-*.db"))
        except OSError:
            continue  # missing or unreadable folder: no backup can be read from it
        for path in paths:
            try:
                st = path.stat()
            except OSError:
                continue
            modified = datetime.fromtimestamp(st.st_mtime, tz=UTC)
            m = BACKUP_DAILY_RE.match(path.name)
            if m:
                try:
                    backup_date = date.fromisoformat(m.group(1))
                except ValueError:
                    backup_date = to_ist_date(modified)
            else:
                backup_date = to_ist_date(modified)
            out.append(
                {
                    "path": path,
                    "name": path.name,
                    "kind": kind,
                    "date": backup_date.isoformat(),
                    "size_bytes": st.st_size,
                    "modified_at": modified.isoformat(),
                    "mtime_ns": st.st_mtime_ns,
                }
            )
    out.sort(key=lambda c: (c["date"], c["mtime_ns"], c["name"]), reverse=True)
    return out


def _public_backup(candidate: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": candidate["name"],
        "kind": candidate["kind"],
        "date": candidate["date"],
        "size_bytes": candidate["size_bytes"],
        "modified_at": candidate["modified_at"],
    }


def _stamp_path(h: Any, path: Path, *, content: bool = False) -> None:
    h.update(str(path).encode("utf-8", "surrogateescape"))
    h.update(b"\x00")
    try:
        st = path.stat()
    except OSError:
        h.update(b"missing\x1e")
        return
    h.update(
        repr(
            (
                st.st_dev,
                st.st_ino,
                stat.S_IMODE(st.st_mode),
                st.st_size,
                st.st_mtime_ns,
            )
        ).encode("ascii")
    )
    if content and stat.S_ISREG(st.st_mode):
        try:
            h.update(hashlib.blake2b(path.read_bytes(), digest_size=16).digest())
        except OSError:
            h.update(b"unreadable")
    h.update(b"\x1e")


def backup_state_stamp(conn: sqlite3.Connection, cfg: Config) -> bytes:
    """Digest of backup files, markers and installation id that Data Health reads."""
    h = hashlib.blake2b(digest_size=16)
    folders = [cfg.backups_dir / "daily", cfg.backups_dir / "monthly"]
    second_text = str(get_app_settings(conn).get("backup_second_dir", "") or "").strip()
    if second_text:
        second = Path(second_text)
        _stamp_path(h, second)
        h.update(b"writable\x00" if os.access(second, os.W_OK) else b"readonly\x00")
        _stamp_path(h, second / ".chavanni-backup-folder", content=True)
        folders.extend((second / "daily", second / "monthly"))
    for folder in folders:
        _stamp_path(h, folder)
        try:
            children = sorted(folder.iterdir(), key=lambda p: p.name)
        except OSError:
            h.update(b"unreadable\x1f")
            continue
        for child in children:
            _stamp_path(h, child)
        h.update(b"\x1f")
    _stamp_path(h, cfg.config_dir / "installation_id", content=True)
    return h.digest()


def _backup_file_is_good(path: Path) -> bool:
    """Whether restore would accept this file; cached by path, size and modified time."""
    try:
        st = path.stat()
    except OSError:
        return False
    key = (str(path), int(st.st_size), int(st.st_mtime_ns))
    with _BACKUP_CACHE_LOCK:
        cached = _BACKUP_CHECK_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        restore_mod.check_backup_file(path)
        ok = True
    except Exception as exc:
        if isinstance(exc, OSError) or isinstance(exc.__cause__, OSError):
            return False  # the check could not run (a full temp folder, say): try again next time
        ok = False
    with _BACKUP_CACHE_LOCK:
        _BACKUP_CHECK_CACHE[key] = ok
        if len(_BACKUP_CHECK_CACHE) > 512:
            for old_key in list(_BACKUP_CHECK_CACHE)[:256]:
                _BACKUP_CHECK_CACHE.pop(old_key, None)
    return ok


def _second_backup_candidates(folder: Path, install_id: str) -> list[dict[str, Any]]:
    """This installation's own copies in the second folder (checked by copy metadata)."""
    out: list[dict[str, Any]] = []
    for candidate in _backup_candidates(folder, ("daily", "monthly")):
        path = candidate["path"]
        info = read_second_copy_metadata(path)
        if info is None or info["installation_id"] != install_id:
            continue
        date_text = str(info.get("date") or candidate["date"])
        try:
            date.fromisoformat(date_text[:10])
        except ValueError:
            date_text = candidate["date"]
        candidate = dict(candidate)
        candidate["date"] = date_text[:10]
        if info.get("kind") in ("daily", "monthly"):
            candidate["kind"] = str(info["kind"])
        out.append(candidate)
    out.sort(key=lambda c: (c["date"], c["mtime_ns"], c["name"]), reverse=True)
    return out


def _scan_second_backups(
    folder: Path, install_id: str
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    latest: dict[str, Any] | None = None
    damaged: list[dict[str, Any]] = []
    for candidate in _second_backup_candidates(folder, install_id):
        if _backup_file_is_good(candidate["path"]):
            latest = candidate
            break
        damaged.append(_public_backup(candidate))
    return latest, damaged


def second_backup_status(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    today: date | None = None,
) -> dict[str, Any]:
    """Status and newest good copy of the optional second backup folder."""
    settings = get_app_settings(conn)
    configured = str(settings.get("backup_second_dir", "") or "").strip()
    now_date = today or today_ist()
    out: dict[str, Any] = {
        "configured_path": None,
        "available": False,
        "status": "not_configured",
        "last_good_date": None,
        "file": None,
        "kind": None,
        "size_bytes": None,
        "modified_at": None,
        "age_days": None,
        "stale": False,
        "limit_days": BACKUP_MAX_AGE_DAYS,
        "error": None,
        "last_attempt_at": None,
        "last_attempt_status": None,
        "same_device": None,
    }
    if cfg.sample_mode or not configured:
        return out
    folder = Path(configured)
    out["configured_path"] = str(folder)
    run_rows = conn.execute(
        """
        SELECT started_at, finished_at, summary FROM job_runs
        WHERE job_name = 'backup' ORDER BY id DESC
        """
    ).fetchall()
    for run_row in run_rows:
        try:
            summary = json.loads(run_row["summary"] or "{}")
        except (TypeError, ValueError):
            continue
        second = summary.get("second_backup") if isinstance(summary, dict) else None
        if not isinstance(second, dict) or str(second.get("path") or "") != str(folder):
            continue
        if out["last_attempt_at"] is None:
            out["last_attempt_at"] = (
                str(run_row["finished_at"] or run_row["started_at"])
                if run_row["finished_at"] or run_row["started_at"]
                else None
            )
            out["last_attempt_status"] = second.get("status")
            if second.get("status") == "failed":
                out["error"] = redact_text(
                    str(second.get("error") or "The second backup folder could not be written.")
                )
        if out["last_good_date"] is None and second.get("last_good_date"):
            out["last_good_date"] = second.get("last_good_date")
            out["file"] = second.get("file")
            out["kind"] = second.get("kind")
            out["size_bytes"] = second.get("size_bytes")
            out["modified_at"] = second.get("modified_at")

    problem = marker_problem(folder, cfg)
    if problem is not None:
        out["status"] = "unavailable"
        out["error"] = problem
        return out

    out["available"] = True
    try:
        out["same_device"] = folder.stat().st_dev == cfg.data_dir.stat().st_dev
    except OSError:
        out["same_device"] = None
    latest, _damaged = _scan_second_backups(folder, installation_id(cfg))
    if latest is not None:
        last_date = date.fromisoformat(str(latest["date"]))
        age = (now_date - last_date).days
        out.update(
            {
                "last_good_date": latest["date"],
                "file": latest["name"],
                "kind": latest["kind"],
                "size_bytes": latest["size_bytes"],
                "modified_at": latest["modified_at"],
                "age_days": age,
                "stale": age > BACKUP_MAX_AGE_DAYS,
            }
        )
    if out["last_attempt_status"] == "failed":
        out["status"] = "failed"
        if not out["error"]:
            out["error"] = "The last backup run could not write to the second backup folder."
    elif latest is None:
        out["status"] = "missing"
    elif out["stale"]:
        out["status"] = "old"
    else:
        out["status"] = "ok"
    if not os.access(folder, os.W_OK) and out["status"] in ("ok", "old", "missing"):
        out["status"] = "unavailable"
        out["error"] = f"The second backup folder {folder} is read-only."
    return out

def _scan_backups(backups_dir: Path) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """The newest file restore accepts, and newer files that fail the restore check."""
    latest: dict[str, Any] | None = None
    damaged: list[dict[str, Any]] = []
    for candidate in _backup_candidates(backups_dir):
        if _backup_file_is_good(candidate["path"]):
            latest = candidate
            break
        damaged.append(_public_backup(candidate))
    return latest, damaged


def latest_good_backup(backups_dir: Path) -> dict[str, Any] | None:
    """The newest backup file that restore would accept (opens and passes its check)."""
    latest, _damaged = _scan_backups(backups_dir)
    return _public_backup(latest) if latest is not None else None


def _backup_facts(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    today: date,
    pan_id: str | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    latest_candidate, damaged = _scan_backups(cfg.backups_dir)
    latest = _public_backup(latest_candidate) if latest_candidate is not None else None
    limit_days = BACKUP_MAX_AGE_DAYS
    last_date: date | None = None
    if latest is not None:
        try:
            last_date = date.fromisoformat(str(latest["date"]))
        except ValueError:
            last_date = None
    age = (today - last_date).days if last_date is not None else None
    stale = bool(latest is not None and age is not None and age > limit_days)
    status = "missing" if latest is None else ("old" if stale else "ok")

    run_row = conn.execute(
        """
        SELECT status, started_at, finished_at, error FROM job_runs
        WHERE job_name = 'backup'
        ORDER BY id DESC LIMIT 1
        """
    ).fetchone()
    last_run_at = (
        str(run_row["finished_at"] or run_row["started_at"]) if run_row is not None else None
    )
    last_run_status = str(run_row["status"]) if run_row is not None else None
    last_error = (
        redact_text(str(run_row["error"]))
        if run_row is not None and run_row["error"]
        else None
    )
    second = second_backup_status(conn, cfg, today=today)
    backup = {
        "last_good_date": latest["date"] if latest is not None else None,
        "file": latest["name"] if latest is not None else None,
        "kind": latest["kind"] if latest is not None else None,
        "size_bytes": latest["size_bytes"] if latest is not None else None,
        "modified_at": latest["modified_at"] if latest is not None else None,
        "limit_days": limit_days,
        "age_days": age,
        "stale": stale,
        "status": status,
        "damaged_files": damaged,
        "last_run_at": last_run_at,
        "last_run_status": last_run_status,
        "last_error": last_error,
        "second": second,
    }
    items: list[dict[str, Any]] = []
    backup_link = _link("/settings", pan_id=pan_id, tab="system")
    if latest is None:
        items.append(
            _item(
                key="backup_missing",
                category="backup",
                code="backup_missing",
                label="No backup yet",
                state="unknown",
                subject="Backup",
                subject_kind="backup",
                explanation=(
                    "No good backup has been made yet. Run a backup in Settings so the database "
                    "can be restored if it is lost or damaged."
                ),
                link_path=backup_link,
                link_label="Open backup settings",
            )
        )
    elif stale:
        items.append(
            _item(
                key="backup_old",
                category="backup",
                code="backup_old",
                label="Backup is old",
                state="unknown",
                subject="Backup",
                subject_kind="backup",
                explanation=(
                    "The last good backup is more than 7 days old. Run a new backup in Settings "
                    "so recent changes are protected."
                ),
                detail=(
                    f"Last good backup {latest['date']} ({age} days old); backups should be at "
                    f"most {limit_days} days old."
                ),
                link_path=backup_link,
                link_label="Open backup settings",
            )
        )
    if damaged:
        names = ", ".join(str(f["name"]) for f in damaged)
        items.append(
            _item(
                key="backup_damaged",
                category="backup",
                code="backup_damaged",
                label="Backup file damaged",
                state="unknown",
                subject="Backup",
                subject_kind="backup",
                count=len(damaged),
                explanation=(
                    "These backup files could not be opened and passed the same check restore "
                    "uses, so they are skipped. Run a new backup in Settings."
                ),
                detail=f"Damaged and skipped: {names}.",
                link_path=backup_link,
                link_label="Open backup settings",
            )
        )
    if second["status"] in ("failed", "unavailable"):
        seconds_error = str(second.get("error") or "The second backup folder has a problem.")
        items.append(
            _item(
                key="backup_second_failed",
                category="backup",
                code="backup_second_failed",
                label="Second backup folder problem",
                state="unknown",
                subject="Second backup folder",
                subject_kind="backup",
                explanation=(
                    "The second backup folder could not be used. The local backup still succeeds; "
                    "reconnect or fix the second folder in Settings, then run a backup again."
                ),
                detail=seconds_error,
                link_path=backup_link,
                link_label="Open backup settings",
            )
        )
    if last_run_status == "failed":
        items.append(
            _item(
                key="backup_failed",
                category="backup",
                code="backup_failed",
                label="Latest backup run failed",
                state="unknown",
                subject="Backup",
                subject_kind="backup",
                explanation=(
                    "The latest backup run failed, so the newest good backup may be missing it. "
                    "Open Settings to read the error and run a backup again."
                ),
                detail=last_error or "The backup job failed.",
                link_path=backup_link,
                link_label="Open backup settings",
            )
        )
    return backup, items

def _count_and_value(code: str, data: Mapping[str, Any]) -> tuple[int, Decimal | None]:
    """How many things one item covers, and the rupees they affect (None when not all are known).

    The same sale can be reported by the holding, its event and its tax rows, so each is kept
    apart: units still held, tax-year sales (by sale), transactions (by id) and income totals.
    Only units held, sales and income carry a value, and they never overlap.
    """
    held: list[tuple[int, Decimal | None]] = data["held"]
    sales: dict[int, list[Decimal | None]] = data["sales"]
    income: list[tuple[int, Decimal | None]] = data["income"]
    parts = [v for values in sales.values() for v in values] + [v for _n, v in income]
    if code in _DISPOSAL_REASONS:
        count = max(sum(n for n, _v in held), len(sales), len(data["events"]), data["facts"])
        if count > len(sales):
            parts.append(None)  # some of these sales are in older years, with no amount here
    else:
        parts += [v for _n, v in held]
        count = sum(n for n, _v in held) + len(sales)
        if not count:
            count = max(len(data["events"]), sum(n for n, _v in income), data["facts"])
    known = [v for v in parts if v is not None]
    value = sum(known, ZERO) if known and len(known) == len(parts) else None
    return max(1, count), value


def _sort_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def key(it: dict[str, Any]) -> tuple[int, Decimal, int, str, str]:
        val = Decimal(it["value"]) if it.get("value") is not None else None
        rank = _ITEM_RANK.get(str(it.get("code")), len(_ITEM_RANK))
        if val is not None:
            return (0, -val, rank, str(it.get("subject", "")), str(it.get("key", "")))
        return (1, ZERO, rank, str(it.get("subject", "")), str(it.get("key", "")))

    return sorted(items, key=key)


_NAME_STOPWORDS = frozenset(
    {"ltd", "limited", "the", "co", "company", "india", "inc", "plc", "corp", "corporation"}
)


def _name_tokens(value: str | None) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9]+", (value or "").lower())
        if token not in _NAME_STOPWORDS
    }


def _similar_names(old_name: str | None, old_ticker: str | None, new_name: str | None, new_ticker: str | None) -> bool:
    """Whole-name or exact-ticker match only (never a shared word such as STEEL)."""
    def norm_ticker(value: str | None) -> str:
        text = (value or "").strip().upper()
        return re.sub(r"(?:-EQ|-BE|\.NS|\.BO)$", "", text)

    def norm_full(value: str | None) -> str:
        return re.sub(r"[^a-z0-9]+", "", (value or "").lower())

    ot, nt = norm_ticker(old_ticker), norm_ticker(new_ticker)
    if ot and nt and ot == nt:
        return True
    for old in (old_name, old_ticker):
        old_full = norm_full(old)
        if not old_full:
            continue
        for new in (new_name, new_ticker):
            if old_full == norm_full(new):
                return True
    return False


def _isin_link_suggestion_items(
    ledger: Ledger,
    conn: sqlite3.Connection,
    holdings,
    *,
    pan: str | None,
    bucket: str | None,
    pan_id: str | None,
    limits: Mapping[str, int],
    today: date,
) -> list[dict[str, Any]]:
    """Held shares that stopped getting prices while a similarly named new ISIN has candidates.

    The price feed keeps only small hints (ISIN, ticker, name, date) for an ISIN not in use; no
    price is stored or fetched for a share nobody holds. Nothing is linked until the user confirms.
    """
    out: list[dict[str, Any]] = []
    seen_pairs: set[tuple[int, int]] = set()
    stale_holdings = []
    for h in holdings:
        if not h.isin or h.kind not in ("equity", "etf"):
            continue
        if len(instrument_group_ids(conn, int(h.instrument_id))) > 1:
            continue
        limit = int(limits.get("nse_bhavcopy", 4))
        old_date = h.price_date
        if old_date is not None and (today - old_date).days <= limit:
            continue
        stale_holdings.append((h, old_date, limit))
    if not stale_holdings:
        return out
    candidate_rows = conn.execute(
        """
        SELECT c.isin, c.ticker, c.name, c.trade_date, c.kind, i.id AS instrument_id,
               i.ticker AS inst_ticker, i.name AS inst_name, i.exchange, i.kind AS inst_kind
        FROM price_feed_candidates c
        JOIN instruments i ON i.isin = c.isin
        ORDER BY c.isin, c.trade_date
        """
    ).fetchall()
    candidates_by_isin: dict[str, dict[str, Any]] = {}
    for r in candidate_rows:
        code = str(r["isin"]).strip().upper()
        item = candidates_by_isin.setdefault(
            code,
            {
                "id": int(r["instrument_id"]),
                "kind": str(r["inst_kind"] or r["kind"]),
                "isin": code,
                "ticker": str(r["inst_ticker"] or r["ticker"] or ""),
                "name": str(r["inst_name"] or r["name"] or ""),
                "exchange": r["exchange"],
                "dates": [],
            },
        )
        date_text = str(r["trade_date"] or "")
        try:
            parsed_date = date.fromisoformat(date_text)
        except ValueError:
            continue
        if parsed_date not in item["dates"]:
            item["dates"].append(parsed_date)
    # An ISIN with its own transactions is in use, never a suggestion candidate.
    in_use_ids = {
        int(r[0])
        for r in conn.execute(
            """
            SELECT DISTINCT le.instrument_id FROM ledger_events le
            WHERE le.event_type <> 'REVERSAL'
              AND NOT EXISTS (
                  SELECT 1 FROM ledger_events r
                  WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id
              )
            """
        )
        if r[0] is not None
    }
    old_meta = {
        int(r["id"]): (r["ticker"], r["name"])
        for r in conn.execute("SELECT id, ticker, name FROM instruments")
    }
    for h, old_date, _limit in stale_holdings:
        old_isin = str(h.isin).strip().upper()
        old_ticker, old_name = old_meta.get(int(h.instrument_id), (None, h.name))
        for code, c in candidates_by_isin.items():
            if code == old_isin or c["kind"] != h.kind:
                continue
            if int(c["id"]) == int(h.instrument_id) or int(c["id"]) in in_use_ids:
                continue
            if not _similar_names(
                old_name, old_ticker, str(c["name"]), str(c["ticker"])
            ):
                continue
            if canonical_instrument_id(conn, int(c["id"])) == canonical_instrument_id(
                conn, int(h.instrument_id)
            ):
                continue
            if not c["dates"]:
                continue
            cand_date = max(c["dates"])
            if old_date is not None and cand_date <= old_date:
                continue
            after = [d for d in c["dates"] if old_date is None or d > old_date]
            changed_on = (min(after) if after else cand_date).isoformat()
            pair = (int(h.instrument_id), int(c["id"]))
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            old_price_label = old_date.isoformat() if old_date is not None else "no price at all"
            detail = (
                f"{old_name} ({old_isin}) has price date {old_price_label}; "
                f"{c['name']} ({code}) appears in the price file on {cand_date.isoformat()}."
            )
            person_key = _instrument_people_key(ledger, int(h.instrument_id), pan, pan_id)
            link_params = {
                "instrument": int(h.instrument_id),
                "isin_link_old": old_isin,
                "isin_link_old_id": int(h.instrument_id),
                "isin_link_new": code,
                "isin_link_new_id": int(c["id"]),
                "isin_link_new_name": str(c["name"]),
                "isin_link_on": changed_on,
            }
            if pan_id:
                link_params["pan_id"] = pan_id
            out.append(
                _item(
                    key=f"isin:{person_key}:{int(h.instrument_id)}:{int(c['id'])}",
                    category="holding",
                    code="isin_link_suggestion",
                    label="Suggested ISIN link",
                    state="incomplete",
                    subject=h.name,
                    subject_kind="instrument",
                    count=1,
                    value=h.market_value,
                    explanation=(
                        "This held share has had no new price for some days, while a share with "
                        "the same name or exact ticker and a new ISIN now appears in the price "
                        "file. If this is an ISIN change, link the old ISIN to the new instrument. "
                        "Nothing is linked until you confirm."
                    ),
                    detail=detail,
                    instrument_id=int(h.instrument_id),
                    link_path="/holdings?" + urlencode(sorted(link_params.items())),
                    link_label="Link old ISIN to new",
                )
            )
    return out


def _folio_scope_ledger(ledger: Ledger, owner_pan: str, instrument_id: int) -> Ledger:
    """A small ledger for one person and one fund, for trying folio choices."""
    owner_accounts = {
        aid: acc for aid, acc in ledger.accounts.items() if acc.owner_pan == owner_pan
    }
    account_ids = set(owner_accounts)
    events = [
        ev
        for ev in ledger.events
        if ev.instrument_id == instrument_id and ev.account_id in account_ids
    ]
    snapshots = [
        sn
        for sn in ledger.snapshots
        if sn.instrument_id == instrument_id and sn.account_id in account_ids
    ]
    owned_events = {ev.id for ev in ledger.source_events.values() if ev.account_id in account_ids and ev.instrument_id == instrument_id}
    source_events = {
        eid: ev for eid, ev in ledger.source_events.items() if eid in owned_events
    }
    return replace(
        ledger,
        pans={p: info for p, info in ledger.pans.items() if p == owner_pan},
        accounts=owner_accounts,
        events=events,
        snapshots=snapshots,
        corporate_actions={instrument_id: list(ledger.corporate_actions.get(instrument_id, ()))},
        import_coverage=[
            cov for cov in ledger.import_coverage if cov.account_id in account_ids
        ],
        statement_account_lists=[
            row for row in ledger.statement_account_lists if row.account_id in account_ids
        ],
        moved_rows={
            eid: ev
            for eid, ev in ledger.moved_rows.items()
            if ev.instrument_id == instrument_id and ev.account_id in account_ids
        },
        settlement_remainders={
            eid: ev
            for eid, ev in ledger.settlement_remainders.items()
            if ev.instrument_id == instrument_id and ev.account_id in account_ids
        },
        statement_action_records=tuple(
            rec for rec in ledger.statement_action_records if rec[1] == instrument_id
        ),
        account_links={
            k: v
            for k, v in ledger.account_links.items()
            if k in account_ids and (v is None or v in account_ids)
        },
        folio_links={
            k: v
            for k, v in ledger.folio_links.items()
            if k[0] in account_ids and v in account_ids
        },
        folio_separate={k for k in ledger.folio_separate if k[0] in account_ids},
        skipped_folio_purchases=tuple(
            item
            for item in ledger.skipped_folio_purchases
            if item[1] in account_ids and item[2] == instrument_id
        ),
        paired_folio_sales=tuple(
            item
            for item in ledger.paired_folio_sales
            if item[1] in account_ids and item[3] == instrument_id
        ),
        source_events=source_events,
        settlement_matches={
            eid: match
            for eid, match in ledger.settlement_matches.items()
            if (row := ledger.source_events.get(eid)) is None
            or (row.account_id in account_ids and row.instrument_id == instrument_id)
        },
        memo={},
    )


def _folio_choice_outcome(
    ledger: Ledger,
    owner_pan: str,
    instrument_id: int,
    broker_id: int,
    folio_id: int | None,
) -> tuple[object, ...]:
    """Figures for one fund/person with no choice, or with one trial folio choice."""
    memo = ledger.memo
    cache_key = (
        "_folio_choice_outcome",
        owner_pan,
        instrument_id,
        broker_id,
        folio_id,
    )
    cached = memo.get(cache_key)
    if cached is not None:
        return cached
    scoped = _folio_scope_ledger(ledger, owner_pan, instrument_id)
    if folio_id is not None:
        scoped.folio_links[(broker_id, instrument_id)] = folio_id
    rep = replay_lots(scoped)
    open_lots = tuple(
        sorted(
            (
                lot.account_id,
                str(lot.remaining_units),
                str(lot.remaining_cost),
                str(lot.remaining_fees),
                lot.cost_known,
                lot.acquired_known,
            )
            for lot in rep.open_lots
            if lot.instrument_id == instrument_id and lot.remaining_units > ZERO
        )
    )
    closed = tuple(
        sorted(
            (
                m.sell_event_id,
                str(m.units),
                str(m.cost_amount),
                str(m.allocated_acq_fees),
                str(m.sale_amount),
                str(m.allocated_sell_fees),
                str(m.stt),
                m.cost_known,
                m.acquired_known,
                m.acq_date.isoformat(),
            )
            for m in rep.closed_matches
            if m.instrument_id == instrument_id
        )
    )
    reconcile = tuple(
        sorted(
            (
                row.account_id,
                row.as_of.isoformat(),
                row.status,
                str(row.reported_units),
                str(row.computed_units),
                str(row.diff_units),
                str(row.note or ""),
            )
            for row in compute_reconcile(scoped, pan=owner_pan)
            if row.instrument_id == instrument_id
        )
    )
    outcome = (open_lots, closed, reconcile)
    memo[cache_key] = outcome
    return outcome


def build_data_health(
    ledger: Ledger,
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    pan: str | None = None,
    pan_id: str | None = None,
    bucket: str = "all",
    family_scope: str = "Family",
    limits: Mapping[str, int] | None = None,
    today: date | None = None,
    replay: ReplayResult | None = None,
) -> dict[str, Any]:
    """Build the complete Data Health payload shared by the Web API and MCP."""
    today = today or today_ist()
    limits = dict(limits) if limits is not None else _limits_from_settings(conn, cfg)
    if pan_id is None and pan:
        info = ledger.pans.get(pan)
        pan_id = info.pan_id if info and info.pan_id else None
    scope = mask_pan(pan) if pan else family_scope

    rep = replay if replay is not None else replay_lots(ledger)
    holdings = compute_holdings(ledger, rep, pan=pan, bucket=bucket)
    reconcile_rows = compute_reconcile(ledger, pan=pan, bucket=bucket)
    left = returns_left_out(ledger, rep, pan=pan, bucket=bucket)
    breakdowns = event_reason_breakdowns(
        ledger, rep, pan=pan, bucket=bucket, left_out=left
    )

    sources, source_items = _statement_sources(
        ledger, pan=pan, limits=limits, today=today, pan_id=pan_id
    )
    feeds, feed_items = _feed_facts(conn, limits=limits, today=today, pan_id=pan_id)
    backup, backup_items = _backup_facts(conn, cfg, today=today, pan_id=pan_id)

    mismatch_rows = [r for r in reconcile_rows if r.status == "mismatch"]
    empty = (
        not holdings
        and not has_scope_events(ledger, pan=pan, bucket=bucket)
        and not mismatch_rows
    )

    items: list[dict[str, Any]] = []
    reason_buckets: dict[tuple[str, int], dict[str, Any]] = {}
    holding_person_by_inst: dict[int, str] = {}

    def add_reason(
        reason: QualityReason,
        *,
        subject: str,
        instrument_id: int,
        person_key: str,
        category: str,
        source: str = "held",
        ref: int = 0,
    ) -> None:
        identity = (reason.code, instrument_id)
        data = reason_buckets.setdefault(
            identity,
            {
                "code": reason.code,
                "detail": None,
                "link_path": None,
                "link_label": None,
                "subject": subject,
                "instrument_id": instrument_id,
                "persons": set(),
                "category": category,
                "held": [],
                "sales": {},
                "events": set(),
                "income": [],
                "facts": 0,
            },
        )
        data["persons"].update({p for p in person_key.split("+") if p} or {"family"})
        if data["link_path"] is None and reason.link_path:
            data["link_path"] = reason.link_path
            data["link_label"] = reason.link_label
        if not data["detail"] and reason.detail:
            data["detail"] = reason.detail
        if source == "sale":
            data["sales"].setdefault(ref, []).append(reason.value)
        elif source == "event":
            data["events"].add(ref)
        elif source == "fact":
            data["facts"] = max(data["facts"], int(reason.count))
        else:
            data[source].append((max(1, int(reason.count)), reason.value))

    priced_holdings = [h for h in holdings if h.market_value is not None]
    priced_value = sum((h.market_value for h in priced_holdings if h.market_value is not None), ZERO)
    complete_value = ZERO
    complete_holdings_count = 0
    holding_ids: set[int] = set()

    open_lots = [
        lot
        for lot in rep.open_lots
        if lot.remaining_units > ZERO and (not pan or lot.owner_pan == pan)
    ]
    with_lots = {lot.instrument_id for lot in open_lots}
    held_with_unknown = {
        COST_UNKNOWN: {lot.instrument_id for lot in open_lots if not lot.cost_known}
        | {b.instrument_id for b in due_bonuses(ledger, rep, pan) if b.bonus_stripping_cost_unknown}
        | {h.instrument_id for h in holdings if h.instrument_id not in with_lots and not h.cost_known},
        PURCHASE_DATE_UNKNOWN: {lot.instrument_id for lot in open_lots if not lot.acquired_known}
        | {
            h.instrument_id
            for h in holdings
            if h.instrument_id not in with_lots and not h.acquired_known
        },
        DEMAT_LINK_UNVERIFIED: {
            lot.instrument_id for lot in open_lots if getattr(lot, "link_note", None)
        },
    }

    for h in holdings:
        holding_ids.add(h.instrument_id)
        holding_person = _people_key(ledger, h.owner_pans) or pan_id or "family"
        holding_person_by_inst[h.instrument_id] = holding_person
        q = holding_quality(
            ledger,
            h,
            replay=rep,
            reconcile_rows=reconcile_rows,
            pan=pan,
            bucket=bucket,
            pan_id=pan_id,
            staleness_days=limits,
            left_out=left,
            event_breakdown_map=breakdowns,
        )
        if h.market_value is not None and not q.reasons:
            complete_value += h.market_value
            complete_holdings_count += 1
        if empty:
            continue
        for reason in q.reasons:
            # Units sold earlier can have had an unknown cost while the ones still held are known.
            about_held = h.instrument_id in held_with_unknown.get(reason.code, {h.instrument_id})
            add_reason(
                reason,
                subject=h.name,
                instrument_id=h.instrument_id,
                person_key=holding_person,
                category="holding",
                source="held" if about_held else "fact",
            )

    if not empty:
        # Sold-out instruments are not rows of compute_holdings, but their disposal reasons still
        # affect returns; tax-row reasons from current and previous FY are added below.
        for inst_id, codes in left.reasons.items():
            if inst_id in holding_ids or not codes:
                continue
            inst = ledger.instruments.get(inst_id)
            if inst is None or not inst.matches_bucket(bucket):
                continue
            details = breakdowns.get(inst_id, {})
            person_key = _instrument_people_key(ledger, inst_id, pan, pan_id)
            for code in codes:
                reason = details.get(code)
                if reason is None:
                    reason = make_reason(code, count=1, value=None)
                add_reason(
                    reason,
                    subject=inst.name,
                    instrument_id=inst_id,
                    person_key=person_key,
                    category="holding",
                    source="fact",
                )

        # Tax-row reasons for every PAN in scope, current and previous FY, from the same quality
        # objects the Tax page uses (realized rows and left-out sales).
        current_fy = indian_fy(ledger.as_of)
        previous_fy = indian_fy(fy_bounds(current_fy)[0] - timedelta(days=1))
        target_pans = [pan] if pan else sorted(ledger.pans.keys())
        for target_pan in target_pans:
            tax_person = _pan_id_for(ledger, target_pan) or _people_key(ledger, [target_pan])
            for fy in (current_fy, previous_fy):
                report = realized_gains(ledger, fy, target_pan, replay=rep)
                for row in report.rows:
                    inst = ledger.instruments.get(row.instrument_id)
                    if inst is None or not inst.matches_bucket(bucket):
                        continue
                    qrow = realized_row_quality(ledger, row, pan_id=tax_person)
                    person_key = holding_person_by_inst.get(row.instrument_id, tax_person)
                    for reason in qrow.reasons:
                        add_reason(
                            reason,
                            subject=inst.name,
                            instrument_id=row.instrument_id,
                            person_key=person_key,
                            category=(
                                "holding"
                                if row.instrument_id in holding_ids
                                else "tax"
                            ),
                            source="sale",
                            ref=row.sell_event_id,
                        )
                for row in report.incomplete_rows:
                    inst = ledger.instruments.get(row.instrument_id)
                    if inst is None or not inst.matches_bucket(bucket):
                        continue
                    qrow = incomplete_row_quality(row, pan_id=tax_person)
                    person_key = holding_person_by_inst.get(row.instrument_id, tax_person)
                    for reason in qrow.reasons:
                        add_reason(
                            reason,
                            subject=inst.name,
                            instrument_id=row.instrument_id,
                            person_key=person_key,
                            category=(
                                "holding"
                                if row.instrument_id in holding_ids
                                else "tax"
                            ),
                            source="sale",
                            ref=row.sell_event_id,
                        )

        # Sales before the two tax years read above still count for an unknown lot, with the
        # older sale's amount unknown (as the existing older-sale test expects).
        older_start = fy_bounds(previous_fy)[0]
        older_added: set[tuple[str, int, int]] = set()
        for match in rep.closed_matches:
            if match.sell_date >= older_start:
                continue
            if match.sell_event_type in ("TRANSFER_OUT", "SWITCH_OUT_MERGER") and match.sale_price_known:
                continue
            acc = ledger.accounts.get(match.account_id)
            if acc is None or (pan and acc.owner_pan != pan):
                continue
            inst = ledger.instruments.get(match.instrument_id)
            if inst is None or not inst.matches_bucket(bucket):
                continue
            for code, missing in (
                (COST_UNKNOWN, not match.cost_known),
                (PURCHASE_DATE_UNKNOWN, not match.acquired_known),
            ):
                if not missing or (code, match.instrument_id) not in reason_buckets:
                    continue
                key = (code, match.sell_event_id, match.instrument_id)
                if key in older_added:
                    continue
                older_added.add(key)
                add_reason(
                    make_reason(code, value=None, detail=match.quality_note),
                    subject=inst.name,
                    instrument_id=match.instrument_id,
                    person_key=holding_person_by_inst.get(
                        match.instrument_id,
                        _instrument_people_key(ledger, match.instrument_id, pan, pan_id),
                    ),
                    category=(
                        "holding" if match.instrument_id in holding_ids else "tax"
                    ),
                    source="sale",
                    ref=match.sell_event_id,
                )

        # Event quality reasons (for example an EPF contribution without its employee amount),
        # merged into the same reason-and-instrument item when a holding/tax row already has it.
        for ev in ledger.events:
            if ev.trade_date > ledger.as_of:
                continue
            acc = ledger.accounts.get(ev.account_id)
            if acc is None or acc.status == "superseded" or acc.superseded_by is not None:
                continue
            if pan and acc.owner_pan != pan:
                continue
            inst = ledger.instruments.get(ev.instrument_id)
            if inst is None or not inst.matches_bucket(bucket):
                continue
            qev = event_quality(
                ledger, ev, pan_id=_pan_id_for(ledger, acc.owner_pan), replay=rep
            )
            if not qev.reasons:
                continue
            person_key = holding_person_by_inst.get(
                ev.instrument_id,
                _pan_id_for(ledger, acc.owner_pan) or _people_key(ledger, [acc.owner_pan]),
            )
            for reason in qev.reasons:
                add_reason(
                    reason,
                    subject=inst.name,
                    instrument_id=ev.instrument_id,
                    person_key=person_key,
                    category="holding" if ev.instrument_id in holding_ids else "tax",
                    source="event",
                    ref=ev.id,
                )

        # Income quality reasons (EPF employee amount / split unknown) from the current and
        # previous FY, using the same income report object as the Tax/income screen.
        for target_pan in target_pans:
            tax_person = _pan_id_for(ledger, target_pan) or _people_key(ledger, [target_pan])
            for fy in (current_fy, previous_fy):
                income_report = compute_income(
                    ledger, fy, pan=target_pan, bucket=bucket, replay=rep
                )
                for row in income_report.by_instrument:
                    inst = ledger.instruments.get(row.instrument_id)
                    if inst is None or not inst.matches_bucket(bucket):
                        continue
                    person_key = holding_person_by_inst.get(row.instrument_id, tax_person)
                    for reason in row.quality.reasons:
                        add_reason(
                            reason,
                            subject=inst.name,
                            instrument_id=row.instrument_id,
                            person_key=person_key,
                            category=(
                                "holding"
                                if row.instrument_id in holding_ids
                                else "income"
                            ),
                            source="income",
                        )

        # Look-through coverage reasons (missing/stale/invalid/partial disclosures and unknown fund
        # class) in the same shape as the Overlap & Risk screen. `not_equity` is not a problem.
        look_through = compute_look_through(
            ledger,
            pan=pan,
            bucket=bucket,
            holdings_list=holdings,
            staleness_days=limits,
            replay=rep,
        )
        for uncovered in look_through.uncovered_holdings:
            if uncovered.reason_code not in _LOOKTHROUGH_REASON_CODES:
                continue
            inst = ledger.instruments.get(uncovered.instrument_id)
            if inst is None or not inst.matches_bucket(bucket):
                continue
            person_key = holding_person_by_inst.get(
                uncovered.instrument_id,
                _instrument_people_key(ledger, uncovered.instrument_id, pan, pan_id),
            )
            add_reason(
                make_reason(
                    uncovered.reason_code,
                    value=uncovered.value,
                    detail=uncovered.reason_detail,
                ),
                subject=inst.name,
                instrument_id=uncovered.instrument_id,
                person_key=person_key,
                category=(
                    "holding" if uncovered.instrument_id in holding_ids else "look_through"
                ),
            )

        # Reconcile mismatches for instruments that are not in holdings (sold-out or statement-only).
        mismatch_by_inst = {r.instrument_id for r in mismatch_rows} - holding_ids
        for inst_id in sorted(mismatch_by_inst):
            inst = ledger.instruments.get(inst_id)
            if inst is None or not inst.matches_bucket(bucket):
                continue
            person_key = _instrument_people_key(ledger, inst_id, pan, pan_id)
            for reason in mismatch_reasons(
                ledger, reconcile_rows, instrument_id=inst_id, pan=pan
            ):
                add_reason(
                    reason,
                    subject=inst.name,
                    instrument_id=inst_id,
                    person_key=person_key,
                    category="reconcile",
                )

        for bucket_data in reason_buckets.values():
            code = str(bucket_data["code"])
            count, value = _count_and_value(code, bucket_data)
            inst_id = int(bucket_data["instrument_id"])
            person_part = "+".join(sorted(bucket_data["persons"])) or "family"
            spec = reason_spec(code)
            override_path = bucket_data.get("link_path")
            override_label = bucket_data.get("link_label")
            link_path = _link(
                override_path or spec.link_path,
                pan_id=pan_id,
                instrument_id=inst_id,
            )
            link_label = (override_label or spec.link_label) if link_path else None
            category = str(bucket_data["category"])
            explanation = spec.explanation
            bucket_detail = bucket_data["detail"]
            if code == DEMAT_LINK_UNVERIFIED and bucket_data["sales"]:
                sale_events = {ev.id: ev for ev in ledger.events}
                dates = sorted(
                    {
                        sale_events[sid].trade_date.isoformat()
                        for sid in bucket_data["sales"]
                        if sid in sale_events
                    }
                )
                if dates:
                    labels = sorted(
                        {
                            format_account_label(
                                ledger.accounts[sale_events[sid].account_id].institution,
                                ledger.accounts[sale_events[sid].account_id].external_id,
                                ledger.accounts[sale_events[sid].account_id].kind,
                            )
                            for sid in bucket_data["sales"]
                            if sid in sale_events
                            and sale_events[sid].account_id in ledger.accounts
                        }
                    )
                    where = f" ({', '.join(labels)})" if labels else ""
                    prefix = "Sales on " + ", ".join(dates) + where + "."
                    clean = str(bucket_detail or "").strip()
                    clean = clean.removeprefix("Not verified: ")
                    sentence = "This sale may have used shares from another demat."
                    if clean.startswith(sentence):
                        prefix = prefix[:-1] + " may have used shares from another demat."
                        clean = clean[len(sentence) :].strip()
                    bucket_detail = f"{prefix} {clean}".strip() if clean else prefix
            if (
                code == SALE_PRICE_UNKNOWN
                and bucket_detail
                and "fraction" in str(bucket_detail).lower()
            ):
                explanation = str(bucket_detail)
            items.append(
                _item(
                    key=f"{category}:{code}:{person_part}:{inst_id}",
                    category=category,
                    code=code,
                    label=spec.label,
                    state=spec.state,
                    subject=str(bucket_data["subject"]),
                    subject_kind="instrument",
                    count=count,
                    value=value,
                    explanation=explanation,
                    detail=bucket_detail,
                    instrument_id=inst_id,
                    link_path=link_path,
                    link_label=link_label,
                )
            )

        # Open question for a broker account and a fund folio of the same person when the
        # choice is open (issue #138). Ask only when choosing one of the possible folios would
        # change units, gains or Reconcile; replay just this person and fund (cached on the
        # ledger). Demat data showing the fund blocks every choice, so no question is asked.
        from chavanni.core.account_labels import account_label as _account_label
        from chavanni.core.ledger.account_links import account_links, account_role

        links_now = account_links(ledger)
        live_accounts = [a for a in ledger.accounts.values() if _live_account(a)]
        broker_funds: dict[int, set[int]] = defaultdict(set)
        for acc in live_accounts:
            if account_role(acc) != "broker" or not acc.owner_pan:
                continue
            if pan and acc.owner_pan != pan:
                continue
            for ev in ledger.events:
                if ev.account_id == acc.id and ev.event_type != "REVERSAL":
                    broker_funds[acc.id].add(ev.instrument_id)
            for snap in ledger.snapshots:
                if snap.account_id == acc.id:
                    broker_funds[acc.id].add(snap.instrument_id)

        asked: set[tuple[int, int, int]] = set()
        for broker_id in sorted(broker_funds):
            acc = ledger.accounts[broker_id]
            owner_pan = acc.owner_pan
            if not owner_pan:
                continue
            for instrument_id in sorted(broker_funds[broker_id]):
                inst = ledger.instruments.get(instrument_id)
                if (
                    inst is None
                    or inst.effective_kind != "mutual_fund"
                    or not inst.matches_bucket(bucket)
                ):
                    continue
                if links_now.folio_choice_stored(broker_id, instrument_id):
                    continue
                if links_now.demat_has_fund(owner_pan, instrument_id):
                    continue
                folios = list(links_now.holder_folios_for_instrument(broker_id, instrument_id))
                if not folios:
                    continue
                if (owner_pan, instrument_id, broker_id) in asked:
                    continue
                baseline = _folio_choice_outcome(
                    ledger, owner_pan, instrument_id, broker_id, None
                )
                changes = False
                for folio_id in folios:
                    if (
                        _folio_choice_outcome(
                            ledger, owner_pan, instrument_id, broker_id, folio_id
                        )
                        != baseline
                    ):
                        changes = True
                        break
                if not changes:
                    continue
                asked.add((owner_pan, instrument_id, broker_id))
                folios.sort(
                    key=lambda aid: (
                        ledger.accounts[aid].kind,
                        ledger.accounts[aid].institution,
                        ledger.accounts[aid].external_id,
                        aid,
                    )
                )
                folio_label = ", ".join(
                    _account_label(
                        ledger.accounts[fid].institution,
                        ledger.accounts[fid].external_id,
                        ledger.accounts[fid].kind,
                    )
                    for fid in folios
                )
                broker_label = _account_label(acc.institution, acc.external_id, acc.kind)
                person_key = _pan_id_for(ledger, owner_pan) or _people_key(ledger, [owner_pan])
                explanation = (
                    f"Nothing is linked for {inst.name} between {broker_label} and the fund "
                    f"folio(s) {folio_label} until you choose one in Settings or answer that "
                    "these are separate units. Without a choice the figures stay as they are "
                    "now. Choosing a folio could change units, gains or statement reconciliation."
                )
                items.append(
                    _item(
                        key=f"folio_link_unverified:{person_key}:{instrument_id}:{broker_id}",
                        category="tax",
                        code="folio_link_unverified",
                        label="Choose a fund folio",
                        state="incomplete",
                        subject=inst.name,
                        subject_kind="instrument",
                        instrument_id=instrument_id,
                        count=1,
                        value=None,
                        explanation=explanation,
                        detail=f"{broker_label}; fund folios: {folio_label}",
                        account_label=broker_label,
                        link_path=(
                            f"/settings?tab=family&account={broker_id}"
                            f"&instrument={instrument_id}"
                        ),
                        link_label="Choose a fund folio",
                    )
                )

        # A stored folio choice that can't be used (demat data or a detailed-period purchase
        # the folio doesn't have) is named on its own item with the reason.
        for (broker_id, instrument_id) in sorted(ledger.folio_links):
            acc = ledger.accounts.get(broker_id)
            if acc is None or not _live_account(acc):
                continue
            if pan and acc.owner_pan != pan:
                continue
            inst = ledger.instruments.get(instrument_id)
            if inst is None or not inst.matches_bucket(bucket):
                continue
            reason = links_now.folio_choice_block_reason(broker_id, instrument_id)
            if reason is None:
                continue
            target = links_now.stored_folio(broker_id, instrument_id)
            if target is None:
                continue
            folio_acc = ledger.accounts.get(target)
            folio_label = (
                _account_label(folio_acc.institution, folio_acc.external_id, folio_acc.kind)
                if folio_acc is not None
                else links_now.label(target)
            )
            broker_label = _account_label(acc.institution, acc.external_id, acc.kind)
            person_key = _pan_id_for(ledger, acc.owner_pan) or _people_key(
                ledger, [acc.owner_pan]
            )
            tag = (
                "(blocked by demat data)"
                if "demat" in reason
                else "(blocked by a purchase the folio doesn't have)"
            )
            items.append(
                _item(
                    key=f"folio_choice_blocked:{person_key}:{instrument_id}:{broker_id}",
                    category="holding",
                    code="folio_link_unverified",
                    label="Fund folio choice not used",
                    state="incomplete",
                    subject=inst.name,
                    subject_kind="instrument",
                    instrument_id=instrument_id,
                    count=1,
                    value=None,
                    explanation=(
                        f"Your chosen link from {broker_label} to {folio_label} for {inst.name} "
                        f"can't be used: {reason}. The figures stay as without the link. Change "
                        "or clear the choice in Settings."
                    ),
                    detail=f"{broker_label} -> {folio_label} {tag}",
                    account_label=broker_label,
                    link_path=(
                        f"/settings?tab=family&account={broker_id}"
                        f"&instrument={instrument_id}"
                    ),
                    link_label="Change the fund folio",
                )
            )

        # Reconcile report-only double counts.
        for d in find_possible_double_counts(ledger):
            if pan and d.pan != pan:
                continue
            inst = ledger.instruments.get(d.instrument_id)
            if inst is None or not inst.matches_bucket(bucket):
                continue
            person_key = _pan_id_for(ledger, d.pan) or _people_key(ledger, [d.pan])
            items.append(
                _item(
                    key=f"double_count:{person_key}:{d.instrument_id}",
                    category="reconcile",
                    code="double_count",
                    label="May be counted twice",
                    state="incomplete",
                    subject=d.instrument_name,
                    subject_kind="instrument",
                    instrument_id=d.instrument_id,
                    count=len(d.depository_event_ids),
                    explanation=(
                        f"The same shares appear as broker trades and again as a "
                        f"{d.depository_noun}. Undo the depository import in Inbox and import the "
                        "file again; it will settle the broker trades instead of adding units."
                    ),
                    detail=(
                        f"{d.units:.4f} units · depository: "
                        f"{', '.join(d.depository_accounts) or '—'} · broker: "
                        f"{', '.join(d.broker_accounts) or '—'}"
                    ),
                    account_label=", ".join(d.depository_accounts) or None,
                    link_path=_link("/inbox", pan_id=pan_id, tab="history"),
                    link_label="Undo import in Inbox",
                )
            )

        items.extend(
            _isin_link_suggestion_items(
                ledger,
                conn,
                holdings,
                pan=pan,
                bucket=bucket,
                pan_id=pan_id,
                limits=limits,
                today=today,
            )
        )
        items.extend(source_items)
        items.extend(feed_items)
        items.extend(backup_items)

    items = [] if empty else _sort_items(items)
    complete_pct: str | None = None
    if priced_holdings and priced_value > ZERO:
        pct = (complete_value / priced_value) * Decimal("100")
        complete_pct = f"{pct:.1f}"
    attention_count = len(items)
    checked = {
        "holdings": len(holdings),
        "reconcile_rows": len(reconcile_rows),
        "sources": len(sources),
        "feeds": len(feeds),
        "backup": backup["last_good_date"] is not None,
    }
    summary = {
        "holdings_count": len(holdings),
        "priced_holdings_count": len(priced_holdings),
        "complete_holdings_count": complete_holdings_count,
        "unpriced_count": len(holdings) - len(priced_holdings),
        "priced_value": _s(priced_value) if priced_holdings else None,
        "complete_value": _s(complete_value) if priced_holdings else None,
        "complete_pct": complete_pct,
        "attention_count": attention_count,
        "all_clear": bool(not empty and attention_count == 0),
        "checked": checked,
    }
    return {
        "as_of": ledger.as_of.isoformat(),
        "scope": scope,
        "pan_id": pan_id,
        "bucket": bucket,
        "empty": empty,
        "summary": summary,
        "items": items,
        "sources": sources,
        "feeds": feeds,
        "backup": backup,
    }
