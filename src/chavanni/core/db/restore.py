"""Restore the database from a backup file, and the lock that keeps it from happening under the app.

"In use" detection
------------------
Every `chavanni` command that opens the database (`web`, `scheduler`, `mcp`, `run`, `import`,
`migrate`, `seed-demo`, `secret`, `auth`, `mcp-token`) holds a *shared* `flock` on
`locks/database.lock` for as long as it runs. `chavanni restore` takes the same lock *exclusively*
and without waiting, so it refuses to run while any of those processes is alive, and they refuse to
start while a restore is running. This covers processes started through the `chavanni` CLI on the
same machine (including Docker containers sharing the data volume). It does not cover other
programs that open the file directly (the `sqlite3` shell, a Python session, a server started
without the CLI) or file systems where `flock` is not shared between hosts (for example some NFS
setups). Even then the swap below goes through SQLite's own locking, so such a reader sees either
the old or the new database, never a mix.

Restore steps
-------------
1. Copy the backup (and any `-wal`/`-journal` file next to it) into a private staging folder, so
   the user's file is never modified and what is checked is exactly what is installed.
2. Refuse unless the copy opens, passes `PRAGMA integrity_check`, is a Chavanni database and its
   `user_version` is not newer than this code. An older schema is upgraded on the staging copy
   (with the normal migrations) before anything else happens, so the live database is never left
   at an old version and a failed upgrade changes nothing.
3. Save the current database to `backups/pre-restore/` as a checked backup. Only if SQLite reports
   it as corrupt / not a database, or its copy fails the integrity check, are its files
   (`chavanni.db`, `-wal`, `-shm`) copied as found into a `...-unverified/` folder instead. Any
   other failure (permissions, full disk, a lock held by another program) refuses the restore with
   nothing changed. Waits on locks held outside the CLI are bounded (`LOCK_TIMEOUT_SECONDS`).
4. Write the staged copy into the live path with SQLite's online backup API, which replaces the
   whole database in one transaction and keeps the live `-wal`/`-shm` consistent, then checkpoint
   and truncate the WAL. A backup with a different page size is first rewritten (`VACUUM`) to the
   live page size, because the backup API cannot change the page size of a WAL database. A damaged
   live file is instead replaced by renaming the (fsynced) staged file over it after deleting the
   old `-wal`/`-shm`.
5. Re-open the result with the normal schema check and run `PRAGMA integrity_check` again.
"""

from __future__ import annotations

import os

if os.name == "nt":  # pragma: no cover - exercised on Windows CI
    import msvcrt
else:
    import fcntl
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from chavanni.core.clock import now_ist
from chavanni.core.config import Config
from chavanni.core.db.backup import (
    BackupBusyError,
    BackupError,
    fsync_dir,
    integrity_problems,
    run_backup,
    write_checked_backup,
)
from chavanni.core.db.connect import SCHEMA_VERSION, connect_rw
from chavanni.core.db.migrate import MigrationError, migrate
from chavanni.core.permissions import ensure_private_dir, open_private_lock_file

LOCK_FILENAME = "database.lock"
RESTORE_JOURNAL_FILENAME = ".restore-journal.json"
PRE_RESTORE_DIRNAME = "pre-restore"
REQUIRED_TABLES = frozenset({"pans", "accounts", "instruments", "ledger_events"})
_SIDECARS = ("-wal", "-shm", "-journal")
_NOTHING_CHANGED = "Nothing was changed."
# How long restore waits for a lock held by a program outside the CLI before giving up.
LOCK_TIMEOUT_SECONDS = 5.0


def _lock_database_file(fh, *, exclusive: bool) -> None:
    """Lock the database for this process; Windows byte-range locks are exclusive only."""
    if os.name == "nt":
        # msvcrt locks one byte at the current file position. Ensure the byte exists first.
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write("\\0")
            fh.flush()
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        return
    operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    fcntl.flock(fh.fileno(), operation | fcntl.LOCK_NB)


def _unlock_database_file(fh) -> None:
    if os.name == "nt":
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class RestoreError(RuntimeError):
    """The backup file was refused or could not be restored."""


class DatabaseInUseError(RuntimeError):
    """Another Chavanni process holds the database lock."""


@dataclass(frozen=True, slots=True)
class RestoreResult:
    source: Path
    source_version: int
    restored_version: int
    # Where the database that was replaced was saved (None if there was none).
    saved_current: Path | None
    saved_current_verified: bool


@contextmanager
def database_access_lock(
    config: Config, *, exclusive: bool = False, recovering: bool = False
) -> Iterator[None]:
    """Hold the data directory's database lock: shared for app processes, exclusive for restore.

    A restore writes its journal only while it holds the lock exclusively. So a journal found after
    getting the lock was left by a restore that was killed, and the files may be a mix of old and
    new: only the recovery itself (`recovering`) may go on.
    """
    ensure_private_dir(config.locks_dir)
    fh = open_private_lock_file(config.locks_dir / LOCK_FILENAME, "a")
    try:
        try:
            _lock_database_file(fh, exclusive=exclusive)
        except (BlockingIOError, OSError) as exc:
            if os.name == "nt":
                raise DatabaseInUseError(
                    "Another Chavanni process is using the database. Windows serializes database "
                    "commands; wait for it to finish, then try again."
                ) from exc
            if exclusive:
                raise DatabaseInUseError(
                    "The database is in use by another Chavanni process (web server, scheduler, MCP "
                    "server, or a running command such as `run`, `import` or `migrate`). Stop them, "
                    f"then run the restore again. {_NOTHING_CHANGED}"
                ) from exc
            raise DatabaseInUseError(
                "A `chavanni restore` is replacing the database right now. Wait for it to finish, "
                "then try again."
            ) from exc
        try:
            if not recovering and os.path.lexists(config.data_dir / RESTORE_JOURNAL_FILENAME):
                raise DatabaseInUseError(
                    "A restore was interrupted just now and has to be finished or undone first. "
                    "Run the command again; that happens automatically at the start."
                )
            yield
        finally:
            _unlock_database_file(fh)
    finally:
        fh.close()


def _sidecar(path: Path, suffix: str) -> Path:
    return path.with_name(path.name + suffix)


def _stamp() -> str:
    return now_ist().strftime("%Y%m%dT%H%M%S")


def _unique(path: Path) -> Path:
    candidate, n = path, 1
    while candidate.exists():
        n += 1
        candidate = path.with_name(f"{path.stem}-{n}{path.suffix}")
    return candidate


def _stage(source: Path, staging_dir: Path) -> Path:
    staged = staging_dir / "staged.db"
    shutil.copyfile(source, staged)
    # A copy of a database that was open may keep recent changes (or an unfinished transaction to
    # roll back) in its -wal / -journal file; SQLite applies it when the staged copy is opened.
    for suffix in ("-wal", "-journal"):
        side = _sidecar(source, suffix)
        if side.is_file():
            shutil.copyfile(side, _sidecar(staged, suffix))
    return staged


def _inspect(staged: Path, source: Path) -> int:
    """Return the staged copy's schema version, or raise RestoreError explaining why it is refused."""
    try:
        conn = sqlite3.connect(str(staged))
        try:
            problems = integrity_problems(conn)
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_NOTADB:
            raise RestoreError(
                f"{source} is not a readable SQLite database ({exc}). {_NOTHING_CHANGED}"
            ) from exc
        raise RestoreError(
            f"{source} failed the SQLite integrity check ({exc}). The file is damaged; choose another "
            f"backup. {_NOTHING_CHANGED}"
        ) from exc

    if problems:
        raise RestoreError(
            f"{source} failed the SQLite integrity check: {'; '.join(problems)}. The file is damaged; "
            f"choose another backup. {_NOTHING_CHANGED}"
        )
    if version > SCHEMA_VERSION:
        raise RestoreError(
            f"{source} has schema version {version}, which was written by a newer version of Chavanni "
            f"than this one (schema version {SCHEMA_VERSION}). Upgrade Chavanni first, then restore. "
            f"{_NOTHING_CHANGED}"
        )
    if version < 1 or not REQUIRED_TABLES <= tables:
        raise RestoreError(
            f"{source} is not a Chavanni database (schema version {version}, missing tables: "
            f"{', '.join(sorted(REQUIRED_TABLES - tables)) or 'none'}). {_NOTHING_CHANGED}"
        )
    return version


def _finish_running_jobs(staged: Path) -> None:
    """Mark jobs that were still running when a backup was taken as interrupted by the restore.

    A backup taken while the backup job (or any other job) was running contains its `running`
    row with no finish time. Restoring that copy must not leave the job looking alive.
    """
    conn = sqlite3.connect(str(staged), isolation_level=None)
    try:
        now = datetime.now(UTC).isoformat()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE job_runs
            SET status = 'failed',
                finished_at = ?,
                error = CASE
                    WHEN error IS NULL OR trim(error) = '' THEN 'Interrupted by restore'
                    ELSE error
                END
            WHERE status = 'running'
            """,
            (now,),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()


def check_backup_file(source: Path) -> None:
    """Check one backup file exactly as restore does, without changing it.

    Stages a private copy (with any `-wal`/`-journal` sidecar) and runs the same `_inspect` that
    `restore_database()` uses, so Data Health accepts only files restore would accept. Raises
    `RestoreError` when the file is missing, damaged, not a Chavanni database or too new.
    """
    source = source.expanduser()
    if not source.is_file():
        raise RestoreError(f"Backup file not found: {source}.")
    with tempfile.TemporaryDirectory(prefix="chavanni-check-") as tmp:
        try:
            staged = _stage(source, Path(tmp))
        except OSError as exc:
            raise RestoreError(f"Could not copy {source} for checking ({exc}).") from exc
        _inspect(staged, source)


def _primary_code(exc: sqlite3.Error) -> int:
    return int(getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF


def _save_current(config: Config) -> tuple[Path | None, bool]:
    """Save the live database before it is replaced. Returns (where, checked).

    Only a live file that SQLite reports as corrupt / not a database, or whose copy fails the
    integrity check, is treated as damaged and copied as found. Anything else (permissions, a full
    disk, a lock held by another program) refuses the restore with nothing changed.
    """
    from chavanni.core.data_mode import guard_sample_write

    live = config.db_path
    if not live.exists():
        return None, False
    pre_dir = guard_sample_write(config, config.backups_dir / PRE_RESTORE_DIRNAME)
    stamp = _stamp()
    try:
        dest = _unique(pre_dir / f"chavanni-pre-restore-{stamp}.db")
        conn = sqlite3.connect(str(live), timeout=LOCK_TIMEOUT_SECONDS)
        try:
            write_checked_backup(conn, dest, busy_timeout=LOCK_TIMEOUT_SECONDS)
        finally:
            conn.close()
        return dest, True
    except BackupBusyError as exc:
        raise RestoreError(
            f"Could not save the current database before restoring: {exc} Is another program using "
            f"{live}? {_NOTHING_CHANGED}"
        ) from exc
    except BackupError:
        pass  # The copy failed its integrity check: the live database is damaged.
    except sqlite3.DatabaseError as exc:
        if _primary_code(exc) not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            raise RestoreError(
                f"Could not save the current database before restoring ({exc}). {_NOTHING_CHANGED}"
            ) from exc
    except OSError as exc:
        raise RestoreError(
            f"Could not save the current database to {pre_dir} ({exc}). {_NOTHING_CHANGED}"
        ) from exc

    # Too damaged for a checked copy: keep the files exactly as found instead.
    try:
        raw_dir = _unique(pre_dir / f"chavanni-pre-restore-{stamp}-unverified")
        raw_dir.mkdir(parents=True)
        for suffix in ("", *_SIDECARS):
            src = _sidecar(live, suffix)
            if src.is_file():
                shutil.copy2(src, raw_dir / src.name)
        fsync_dir(raw_dir)
    except OSError as exc:
        raise RestoreError(
            f"The current database is damaged and could not be copied to {pre_dir} ({exc}). "
            f"{_NOTHING_CHANGED}"
        ) from exc
    return raw_dir, False


def _match_page_size(staged: Path, page_size: int) -> None:
    """Rewrite the private staged copy with `page_size`: SQLite cannot change a WAL database's
    page size through the backup API, so a backup made with another page size is converted first."""
    conn = sqlite3.connect(str(staged), isolation_level=None)
    try:
        if int(conn.execute("PRAGMA page_size").fetchone()[0]) == page_size:
            return
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute(f"PRAGMA page_size = {int(page_size)}")
        conn.execute("VACUUM")  # keeps user_version and every row; only the page layout changes
        conn.execute("PRAGMA journal_mode = WAL")
        got = int(conn.execute("PRAGMA page_size").fetchone()[0])
        if got != page_size:
            raise RestoreError(
                f"Could not convert the backup to the live database's page size ({got} != {page_size}). "
                f"{_NOTHING_CHANGED}"
            )
    finally:
        conn.close()


def _replace_file(staged: Path, live: Path) -> None:
    """Swap the staged file into place when the live file is not a usable SQLite database."""
    conn = sqlite3.connect(str(staged))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    for suffix in _SIDECARS:
        _sidecar(staged, suffix).unlink(missing_ok=True)
    with staged.open("rb+") as fh:
        os.fsync(fh.fileno())
    # Old -wal frames would be replayed onto the new file, so they must go before the rename.
    for suffix in _SIDECARS:
        _sidecar(live, suffix).unlink(missing_ok=True)
    os.replace(staged, live)
    fsync_dir(live.parent)


def _install(staged: Path, live: Path, *, live_existed: bool, live_damaged: bool) -> None:
    if live_damaged:
        # SQLite cannot open it, or it is corrupt: nothing can be using it through SQLite, and its
        # files were already copied aside, so swap the file itself.
        _replace_file(staged, live)
        return
    try:
        dst = sqlite3.connect(str(live), timeout=LOCK_TIMEOUT_SECONDS)
        try:
            if live_existed:
                _match_page_size(staged, int(dst.execute("PRAGMA page_size").fetchone()[0]))
            src = sqlite3.connect(str(staged))
            try:
                run_backup(src, dst, busy_timeout=LOCK_TIMEOUT_SECONDS)
            finally:
                src.close()
            dst.execute("PRAGMA journal_mode = WAL")
            dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            dst.close()
    except (sqlite3.DatabaseError, BackupBusyError) as exc:
        busy = isinstance(exc, BackupBusyError) or (
            isinstance(exc, sqlite3.DatabaseError)
            and _primary_code(exc) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        )
        hint = " Another program is holding a lock on the database." if busy else ""
        raise RestoreError(f"Could not write the backup into {live} ({exc}).{hint} {_NOTHING_CHANGED}") from exc


def restore_database(config: Config, source: Path) -> RestoreResult:
    """Replace the live database with `source` after checking it. See the module docstring."""
    source = source.expanduser()
    if source.is_dir():
        from chavanni.core.db.atomic_restore import restore_bundle_atomically

        return restore_bundle_atomically(config, source)  # type: ignore[return-value]
    if not source.is_file():
        raise RestoreError(f"Backup file not found: {source}. {_NOTHING_CHANGED}")
    live = config.db_path
    if live.exists() and source.resolve() == live.resolve():
        raise RestoreError(f"{source} is the live database itself; choose a backup file. {_NOTHING_CHANGED}")

    config.ensure_dirs()
    with database_access_lock(config, exclusive=True):
        with tempfile.TemporaryDirectory(dir=config.data_dir, prefix=".restore-") as tmp:
            try:
                staged = _stage(source, Path(tmp))
            except OSError as exc:
                raise RestoreError(f"Could not copy {source} for checking ({exc}). {_NOTHING_CHANGED}") from exc
            source_version = _inspect(staged, source)
            if source_version < SCHEMA_VERSION:
                try:
                    migrate(staged, backup=False, report_path=live)
                except MigrationError as exc:
                    raise RestoreError(
                        f"{source} has schema version {source_version} and could not be upgraded to "
                        f"{SCHEMA_VERSION}: {exc} {_NOTHING_CHANGED}"
                    ) from exc
            _finish_running_jobs(staged)

            saved, verified = _save_current(config)
            _install(
                staged,
                live,
                live_existed=saved is not None,
                live_damaged=saved is not None and not verified,
            )

        # The file, its WAL files and the saved copies were written under the caller's umask.
        config.tighten_permissions()
        conn = connect_rw(live)
        try:
            problems = integrity_problems(conn)
            restored_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        finally:
            conn.close()
        if problems:
            raise RestoreError(
                f"The restored database failed its integrity check: {'; '.join(problems)}. "
                f"The database as it was before the restore is saved at {saved}."
            )

    return RestoreResult(
        source=source,
        source_version=source_version,
        restored_version=restored_version,
        saved_current=saved,
        saved_current_verified=verified,
    )
