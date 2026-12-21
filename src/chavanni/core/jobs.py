"""Background job registry, flock locking, job_runs tracking, and SQLite backups."""

from __future__ import annotations

import json
import os

if os.name == "nt":  # pragma: no cover - exercised on Windows CI
    import msvcrt
else:
    import fcntl
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from chavanni.core.backup_folders import (
    SECOND_DAILY_RE,
    SECOND_MONTHLY_RE,
    SecondBackupError,
    ensure_second_folder_ready,
    prune_own_copies,
    write_second_copy,
)
from chavanni.core.clock import today_ist
from chavanni.core.config import Config
from chavanni.core.db.backup import BackupError, write_checked_backup
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.feeds.amfi import sync_amfi_nav
from chavanni.core.feeds.benchmark import sync_nifty_benchmark
from chavanni.core.feeds.equity_metadata import sync_equity_metadata
from chavanni.core.feeds.historical_equity import sync_historical_equity_prices
from chavanni.core.feeds.historical_mf import sync_historical_mf_navs
from chavanni.core.feeds.mf_portfolios import (
    held_lookthrough_rows,
    mf_portfolios_need_sync,
    sync_mf_portfolios,
)
from chavanni.core.feeds.nps import sync_nps_nav
from chavanni.core.feeds.nse_bhavcopy import sync_nse_bhavcopy
from chavanni.core.installation import installation_id
from chavanni.core.log_redaction import redact_text
from chavanni.core.permissions import ensure_private_dir, open_private_lock_file

log = logging.getLogger(__name__)


def _lock_job_file(fh) -> None:
    if os.name == "nt":
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write("0")
            fh.flush()
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_job_file(fh) -> None:
    if os.name == "nt":
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@dataclass(frozen=True, slots=True)
class JobResult:
    job_name: str
    status: str
    summary: dict


def backup_database(conn: sqlite3.Connection, config: Config) -> dict[str, object]:
    """Create an online SQLite backup, run PRAGMA integrity_check, and prune 14d/12m retention."""
    config.ensure_dirs()
    today = today_ist()
    daily_dir = config.backups_dir / "daily"
    monthly_dir = config.backups_dir / "monthly"
    from chavanni.core.data_mode import guard_sample_write

    ensure_private_dir(daily_dir)
    ensure_private_dir(monthly_dir)

    dest = guard_sample_write(config, daily_dir / f"chavanni-{today.isoformat()}.db")
    write_checked_backup(conn, dest)

    # Monthly snapshot copy on 1st of month or if current month snapshot missing
    month_dest = guard_sample_write(config, monthly_dir / f"chavanni-{today.strftime('%Y-%m')}.db")
    if not month_dest.exists():
        write_checked_backup(conn, month_dest)

    # Retention: 14 daily, 12 monthly (only files this app named).
    daily_files = sorted(
        (p for p in daily_dir.glob("chavanni-*.db") if SECOND_DAILY_RE.match(p.name)), reverse=True
    )
    for old in daily_files[14:]:
        old.unlink(missing_ok=True)
    monthly_files = sorted(
        (p for p in monthly_dir.glob("chavanni-*.db") if SECOND_MONTHLY_RE.match(p.name)), reverse=True
    )
    for old in monthly_files[12:]:
        old.unlink(missing_ok=True)

    second_summary: dict[str, object] = {"path": "", "status": "not_configured", "error": None}
    # A second backup folder does not exist in sample mode, whatever the setting says.
    second_row = (
        None
        if config.sample_mode
        else conn.execute(
            "SELECT value FROM app_settings WHERE key = 'backup_second_dir'"
        ).fetchone()
    )
    second_dir_text = str(second_row[0] or "").strip() if second_row is not None else ""
    if second_dir_text and not config.sample_mode:
        folder = Path(second_dir_text)
        install_id = installation_id(config)
        previous = _previous_second_last_good(conn, str(folder))
        second_summary = {
            "path": str(folder),
            "status": "ok",
            "error": None,
            **previous,
        }
        try:
            data_root = config.data_dir.resolve()
            resolved = folder.resolve()
            if (
                resolved in {data_root, config.config_dir.resolve()}
                or resolved.is_relative_to(data_root)
                or resolved.is_relative_to(config.config_dir.resolve())
            ):
                raise SecondBackupError(
                    "The second backup folder cannot be the data folder, config folder or a "
                    "subfolder of them. Choose a separate folder or drive."
                )
            ensure_second_folder_ready(folder, config)
            daily_second = write_second_copy(
                conn,
                folder,
                config,
                install_id,
                "daily",
                today.isoformat(),
                write_checked_backup,
            )
            # The folder can vanish between the daily and monthly copy: check its marker again.
            ensure_second_folder_ready(folder, config)
            monthly_second = write_second_copy(
                conn,
                folder,
                config,
                install_id,
                "monthly",
                today.strftime("%Y-%m"),
                write_checked_backup,
            )
            prune_own_copies(folder / "daily", SECOND_DAILY_RE, 14, install_id)
            prune_own_copies(folder / "monthly", SECOND_MONTHLY_RE, 12, install_id)
            try:
                st = daily_second.stat()
                modified = datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat()
                size = st.st_size
            except OSError:
                modified = None
                size = None
            second_summary.update(
                {
                    "daily_path": str(daily_second),
                    "monthly_path": str(monthly_second),
                    "last_good_date": today.isoformat(),
                    "file": daily_second.name,
                    "kind": "daily",
                    "size_bytes": size,
                    "modified_at": modified,
                }
            )
        except (SecondBackupError, OSError, BackupError, sqlite3.Error) as exc:
            message = redact_text(str(exc) or type(exc).__name__)
            second_summary = {
                "path": str(folder),
                "status": "failed",
                "error": message,
                **previous,
            }
            log.warning("Second backup folder %s failed: %s", folder, message)

    return {
        "backup_path": str(dest),
        "integrity": "ok",
        "daily_kept": min(len(daily_files), 14),
        "second_backup": second_summary,
    }


def _previous_second_last_good(conn: sqlite3.Connection, folder: str) -> dict[str, object]:
    """The newest good copy of `folder` recorded in earlier backup job summaries."""
    rows = conn.execute(
        """
        SELECT summary FROM job_runs
        WHERE job_name = 'backup' AND summary LIKE '%second_backup%'
        ORDER BY id DESC
        """
    ).fetchall()
    for row in rows:
        try:
            summary = json.loads(row["summary"] or "{}")
        except (TypeError, ValueError):
            continue
        second = summary.get("second_backup") if isinstance(summary, dict) else None
        if not isinstance(second, dict) or str(second.get("path") or "") != folder:
            continue
        if second.get("last_good_date"):
            return {
                "last_good_date": second.get("last_good_date"),
                "file": second.get("file"),
                "kind": second.get("kind"),
                "size_bytes": second.get("size_bytes"),
                "modified_at": second.get("modified_at"),
            }
    return {}


# Summary key in `sync-all` -> the feed's own job name, so a failed part is recorded per feed.
PART_JOB_NAMES: dict[str, str] = {
    "sync_nav": "sync-nav",
    "sync_bhavcopy": "sync-bhavcopy",
    "sync_benchmark": "sync-benchmark",
    "sync_mf_portfolios": "sync-mf-portfolios",
    "sync_equity_metadata": "sync-equity-metadata",
    "sync_historical_nav": "sync-historical-nav",
    "sync_historical_equity": "sync-historical-equity",
}


def _record_part_failure(
    conn: sqlite3.Connection, job_name: str, started_at: datetime, exc: Exception
) -> None:
    """Record a sync-all part failure as a failed job_runs row for that feed."""
    finished_at = datetime.now(UTC)
    err_msg = f"{type(exc).__name__}: {exc}"
    with write_tx(conn):
        conn.execute(
            """
            INSERT INTO job_runs (job_name, status, started_at, finished_at, error)
            VALUES (?, 'failed', ?, ?, ?)
            """,
            (job_name, started_at.isoformat(), finished_at.isoformat(), err_msg),
        )


def _call_part(conn: sqlite3.Connection, key: str, fn: Callable[[], dict]) -> dict:
    """Run one sync-all part and record a per-feed failed row if it raises."""
    started_at = datetime.now(UTC)
    try:
        return fn()
    except Exception as exc:
        job_name = PART_JOB_NAMES.get(key)
        if job_name:
            _record_part_failure(conn, job_name, started_at, exc)
        raise


def _error_summary(exc: Exception) -> dict[str, str]:
    """A failed part's summary; an empty exception message still marks the part as failed."""
    message = str(exc)
    return {"error": message if message else type(exc).__name__}


def _has_nps_holdings(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            """
            SELECT 1 FROM instruments i
            JOIN ledger_events le ON le.instrument_id = i.id
            WHERE i.kind = 'nps'
            LIMIT 1
            """
        ).fetchone()
        is not None
    )


def _sync_nav_with_nps(conn: sqlite3.Connection, config: Config | None = None) -> dict[str, object]:
    """AMFI NAVs, plus the official NPS bulk NAV file when an NPS scheme is held and the feed is on."""
    from chavanni.core.settings import get_app_settings

    out = dict(sync_amfi_nav(conn))
    feed_on = get_app_settings(conn).get("nps_nav_feed_enabled", "false") == "true"
    if feed_on and _has_nps_holdings(conn):
        nps = sync_nps_nav(conn)
        out["nps"] = nps
        if nps.get("data_date") and (
            not out.get("data_date") or str(nps["data_date"]) > str(out["data_date"])
        ):
            out["data_date"] = nps["data_date"]
    return out


def _sync_all(conn: sqlite3.Connection, config: Config) -> dict[str, object]:
    nav = _call_part(conn, "sync_nav", lambda: _sync_nav_with_nps(conn, config))
    bhav = _call_part(conn, "sync_bhavcopy", lambda: sync_nse_bhavcopy(conn))
    try:
        bench: dict[str, object] = _call_part(conn, "sync_benchmark", lambda: sync_nifty_benchmark(conn))
    except Exception as exc:
        bench = _error_summary(exc)
    out: dict[str, object] = {"sync_nav": nav, "sync_bhavcopy": bhav, "sync_benchmark": bench}

    try:
        need_mf_sync = mf_portfolios_need_sync(
            conn,
            today=today_ist(),
            max_age_days=max(1, int(config.staleness_days.get("mf_portfolios", 40))),
        )
    except Exception as exc:
        log.warning("Could not check MF disclosure freshness: %s", exc, exc_info=True)
        try:
            need_mf_sync = bool(held_lookthrough_rows(conn))
        except Exception:
            log.warning("Could not list held funds for the MF sync check", exc_info=True)
            need_mf_sync = False
    if need_mf_sync:
        try:
            out["sync_mf_portfolios"] = _call_part(
                conn, "sync_mf_portfolios", lambda: sync_mf_portfolios(conn)
            )
        except Exception as exc:
            out["sync_mf_portfolios"] = _error_summary(exc)

    needs_eq_meta = (
        conn.execute(
            """
            SELECT 1 FROM instruments i
            JOIN ledger_events le ON le.instrument_id = i.id
            WHERE i.kind IN ('equity', 'etf')
              AND (i.sector IS NULL OR trim(i.sector) = '' OR i.market_cap IS NULL OR trim(i.market_cap) = '')
            LIMIT 1
            """
        ).fetchone()
        is not None
    )
    if needs_eq_meta:
        try:
            out["sync_equity_metadata"] = _call_part(
                conn, "sync_equity_metadata", lambda: sync_equity_metadata(conn)
            )
        except Exception as exc:
            out["sync_equity_metadata"] = _error_summary(exc)

    needs_hist_mf = (
        conn.execute(
            """
            SELECT 1 FROM instruments i
            JOIN ledger_events le ON le.instrument_id = i.id
            WHERE i.kind = 'mutual_fund'
              AND (SELECT count(*) FROM prices p WHERE p.instrument_id = i.id) < 5
            LIMIT 1
            """
        ).fetchone()
        is not None
    )
    if needs_hist_mf:
        try:
            out["sync_historical_nav"] = _call_part(
                conn, "sync_historical_nav", lambda: sync_historical_mf_navs(conn)
            )
        except Exception as exc:
            out["sync_historical_nav"] = _error_summary(exc)

    needs_hist_eq = (
        conn.execute(
            """
            SELECT 1 FROM instruments i
            JOIN ledger_events le ON le.instrument_id = i.id
            WHERE i.kind IN ('equity', 'etf', 'sgb')
              AND i.ticker IS NOT NULL AND trim(i.ticker) != ''
              AND (SELECT count(*) FROM prices p WHERE p.instrument_id = i.id) < 5
            LIMIT 1
            """
        ).fetchone()
        is not None
    )
    if needs_hist_eq:
        try:
            out["sync_historical_equity"] = _call_part(
                conn,
                "sync_historical_equity",
                lambda: sync_historical_equity_prices(conn, min_existing_points=5),
            )
        except Exception as exc:
            out["sync_historical_equity"] = _error_summary(exc)

    return out


JOBS: dict[str, Callable[[sqlite3.Connection, Config], dict]] = {
    "sync-nav": lambda conn, cfg: _sync_nav_with_nps(conn, cfg),
    "sync-nps-nav": lambda conn, _cfg: sync_nps_nav(conn),
    "sync-historical-nav": lambda conn, _cfg: sync_historical_mf_navs(conn),
    "sync-historical-equity": lambda conn, _cfg: sync_historical_equity_prices(conn),
    "sync-bhavcopy": lambda conn, _cfg: sync_nse_bhavcopy(conn),
    "sync-equity-metadata": lambda conn, _cfg: sync_equity_metadata(conn),
    "sync-mf-portfolios": lambda conn, _cfg: sync_mf_portfolios(conn),
    "sync-benchmark": lambda conn, _cfg: sync_nifty_benchmark(conn),
    "sync-all": _sync_all,
    "backup": backup_database,
}


# Feed jobs whose results also come from `sync-all`, with the key of their part of its summary.
FEED_JOBS: dict[str, str] = {
    "sync-nav": "sync_nav",
    "sync-bhavcopy": "sync_bhavcopy",
    "sync-benchmark": "sync_benchmark",
}


@dataclass(frozen=True, slots=True)
class FeedCheck:
    last_checked_at: str | None  # finished_at (UTC) of the latest successful run
    data_date: date | None  # trading/NAV date of the data that run fetched


def _parse_data_date(raw: object) -> date | None:
    if not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def latest_feed_check(conn: sqlite3.Connection, job_name: str) -> FeedCheck:
    """When a feed last succeeded (its own job or `sync-all`) and the date of the data it fetched.

    A run that succeeded but found only old data reports that old date. A run whose summary has
    no `data_date` reports none. A `sync-all` run whose part for this feed failed is skipped, so
    its finish time is never shown as the feed's last check.
    """
    part_key = FEED_JOBS[job_name]
    runs = conn.execute(
        """
        SELECT job_name, finished_at, summary FROM job_runs
        WHERE job_name IN (?, 'sync-all') AND status = 'ok'
        ORDER BY id DESC
        """,
        (job_name,),
    )
    for row in runs:
        summary: object = None
        try:
            summary = json.loads(row["summary"]) if row["summary"] else None
        except ValueError:
            summary = None
        if row["job_name"] == "sync-all":
            part = summary.get(part_key) if isinstance(summary, dict) else None
            if not isinstance(part, dict) or "error" in part:
                continue
            summary = part
        data_d: date | None = None
        if isinstance(summary, dict) and "data_date" in summary:
            data_d = _parse_data_date(summary.get("data_date"))
        return FeedCheck(
            last_checked_at=str(row["finished_at"]) if row["finished_at"] else None,
            data_date=data_d,
        )
    return FeedCheck(last_checked_at=None, data_date=None)


@dataclass(frozen=True, slots=True)
class FeedRun:
    """The latest run of a feed, including a failed one and its error, for Data Health."""

    last_run_at: str | None
    status: str | None  # ok | failed | running | None
    error: str | None


def latest_feed_run(conn: sqlite3.Connection, job_name: str) -> FeedRun:
    """Latest run of a feed from its own job or its part of `sync-all`, failed runs included.

    `latest_feed_check` gives the latest *successful* check and data date; this tells the Data
    Health page what happened on the latest attempt, including its error. A `sync-all` row is used
    only when its summary has this feed's part (or the feed's own job recorded the failure).
    """
    part_key = FEED_JOBS.get(job_name)
    rows = conn.execute(
        """
        SELECT job_name, status, started_at, finished_at, summary, error FROM job_runs
        WHERE job_name IN (?, 'sync-all')
        ORDER BY id DESC
        """,
        (job_name,),
    )
    for row in rows:
        summary: object = None
        try:
            summary = json.loads(row["summary"]) if row["summary"] else None
        except ValueError:
            summary = None
        run_at = row["finished_at"] or row["started_at"]
        if row["job_name"] == "sync-all":
            if part_key is None or not isinstance(summary, dict):
                continue
            part = summary.get(part_key)
            if not isinstance(part, dict):
                continue
            if "error" in part:
                return FeedRun(
                    last_run_at=str(run_at) if run_at else None,
                    status="failed",
                    error=str(part["error"]),
                )
            return FeedRun(
                last_run_at=str(run_at) if run_at else None,
                status=str(row["status"]) if row["status"] else "ok",
                error=None if row["status"] == "ok" else (str(row["error"]) if row["error"] else None),
            )
        return FeedRun(
            last_run_at=str(run_at) if run_at else None,
            status=str(row["status"]) if row["status"] else None,
            error=str(row["error"]) if row["error"] else None,
        )
    return FeedRun(last_run_at=None, status=None, error=None)


def latest_feed_data_date(conn: sqlite3.Connection, job_name: str) -> date | None:
    """One data-date definition shared by Overview freshness chips and Settings schedules.

    For the benchmark feed, a database with seeded prices but no benchmark job run falls back to
    the newest stored benchmark price date.
    """
    check = latest_feed_check(conn, job_name)
    if check.data_date is not None:
        return check.data_date
    if job_name == "sync-benchmark":
        row = conn.execute(
            """
            SELECT MAX(p.as_of) AS d FROM prices p
            JOIN instruments i ON i.id = p.instrument_id
            WHERE i.kind = 'benchmark' AND i.ticker = 'NIFTY50'
            """
        ).fetchone()
        if row is not None and row["d"]:
            return _parse_data_date(str(row["d"]))
    return None


def clear_interrupted_job_runs(conn: sqlite3.Connection, config: Config) -> int:
    """Mark stale `running` rows failed when their job's lock is not held by a live process."""
    rows = conn.execute(
        "SELECT DISTINCT job_name FROM job_runs WHERE status = 'running'"
    ).fetchall()
    if not rows:
        return 0
    ensure_private_dir(config.locks_dir)
    cleared = 0
    for row in rows:
        job_name = str(row["job_name"])
        if job_name not in JOBS:
            continue
        fh = open_private_lock_file(config.locks_dir / f"{job_name}.lock", "a")
        try:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                continue
            try:
                finished = datetime.now(UTC).isoformat()
                with write_tx(conn):
                    cur = conn.execute(
                        """
                        UPDATE job_runs
                        SET status = 'failed', finished_at = ?,
                            error = 'Interrupted when the service stopped'
                        WHERE job_name = ? AND status = 'running'
                        """,
                        (finished, job_name),
                    )
                    cleared += cur.rowcount
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()
    return cleared


def run_job(config: Config, job_name: str) -> JobResult:
    """Execute a registered job under a non-blocking process lock and record its job_runs row."""
    if job_name not in JOBS:
        raise KeyError(f"Unknown job '{job_name}'. Available: {', '.join(sorted(JOBS))}")
    if config.sample_mode and job_name != "backup":
        raise RuntimeError(
            "Feeds and sync jobs do not run for sample data; sample mode makes no network requests."
        )

    config.ensure_dirs()
    lock_path: Path = config.locks_dir / f"{job_name}.lock"
    lock_fh = open_private_lock_file(lock_path, "a")
    try:
        try:
            _lock_job_file(lock_fh)
        except (BlockingIOError, OSError) as exc:
            raise RuntimeError(f"Job '{job_name}' is already running.") from exc

        conn = connect_rw(config.db_path)
        started_at = datetime.now(UTC).isoformat()
        try:
            with write_tx(conn):
                conn.execute(
                    """
                    UPDATE job_runs
                    SET status = 'failed', finished_at = ?,
                        error = 'Interrupted before this run'
                    WHERE job_name = ? AND status = 'running'
                    """,
                    (started_at, job_name),
                )
                cur = conn.execute(
                    """
                    INSERT INTO job_runs (job_name, status, started_at)
                    VALUES (?, 'running', ?)
                    """,
                    (job_name, started_at),
                )
                run_id = int(cur.lastrowid)

            try:
                summary = JOBS[job_name](conn, config)
                finished_at = datetime.now(UTC).isoformat()
                with write_tx(conn):
                    conn.execute(
                        """
                        UPDATE job_runs
                        SET status = 'ok', finished_at = ?, summary = ?
                        WHERE id = ?
                        """,
                        (finished_at, json.dumps(summary), run_id),
                    )
                return JobResult(job_name=job_name, status="ok", summary=summary)
            except Exception as exc:
                if conn.in_transaction:
                    conn.rollback()
                finished_at = datetime.now(UTC).isoformat()
                err_msg = f"{type(exc).__name__}: {exc}"
                try:
                    with write_tx(conn):
                        conn.execute(
                            """
                            UPDATE job_runs
                            SET status = 'failed', finished_at = ?, error = ?
                            WHERE id = ?
                            """,
                            (finished_at, err_msg, run_id),
                        )
                except Exception:
                    pass
                raise
        finally:
            conn.close()
    finally:
        _unlock_job_file(lock_fh)
        lock_fh.close()
