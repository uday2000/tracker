"""SQLite WAL connection helpers for Chavanni."""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

SCHEMA_VERSION = 2
_SIDECARS = ("-wal", "-shm", "-journal")
# How often, and how far apart, a read is tried again before a `-journal` counts as left over. A
# writer in rollback-journal mode has one beside the database for a moment during every commit.
_JOURNAL_RETRIES = 10
_JOURNAL_RETRY_SECONDS = 0.05


class SchemaVersionError(RuntimeError):
    """Raised when the database user_version does not match code expectations."""


class DatabaseNeedsRecoveryError(RuntimeError):
    """Raised when a rollback journal needs a read-write connection to recover the database."""


def _configure_common(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")


def verify_schema_version(conn: sqlite3.Connection) -> None:
    row = conn.execute("PRAGMA user_version").fetchone()
    version = int(row[0]) if row is not None else 0
    if version == SCHEMA_VERSION:
        return
    if version > SCHEMA_VERSION:
        raise SchemaVersionError(
            f"Database user_version is {version}, which is newer than this version of Chavanni "
            f"supports ({SCHEMA_VERSION}). Upgrade Chavanni, or recreate the database."
        )
    raise SchemaVersionError(
        f"Database user_version is {version}, expected {SCHEMA_VERSION}. Run `chavanni migrate`."
    )


def connect_rw(db_path: Path, *, check_version: bool = True) -> sqlite3.Connection:
    """Open a read-write SQLite connection with explicit transaction management."""
    # check_same_thread=False is safe here because each request/job owns its connection
    # exclusively, even when AnyIO dispatches FastAPI dependency setup & handler across pool threads.
    conn = sqlite3.connect(
        str(db_path),
        isolation_level=None,
        timeout=5.0,
        check_same_thread=False,
    )
    _configure_common(conn)
    if check_version:
        verify_schema_version(conn)
    return conn


def _sidecar(db_path: Path, suffix: str) -> Path:
    return db_path.with_name(db_path.name + suffix)


def _sidecar_exists(db_path: Path, suffix: str) -> bool:
    try:
        return os.path.lexists(_sidecar(db_path, suffix))
    except OSError:
        return True


def has_sidecars(db_path: Path) -> bool:
    """Whether a `-wal`, `-shm` or `-journal` file exists beside the database."""
    return any(_sidecar_exists(db_path, suffix) for suffix in _SIDECARS)


def _uri_for(db_path: Path, *, immutable: bool) -> str:
    encoded = quote(str(db_path.resolve()), safe="/")
    if immutable:
        return f"file:{encoded}?mode=ro&immutable=1"
    return f"file:{encoded}?mode=ro"


def connect_ro(db_path: Path, *, check_version: bool = True) -> sqlite3.Connection:
    """Open a DB-enforced read-only SQLite connection (?mode=ro + PRAGMA query_only=ON).

    Always uses SQLite locking (`?mode=ro`), so live WAL frames, hot journals and restore locking
    are seen.
    """
    conn = sqlite3.connect(
        _uri_for(db_path, immutable=False), uri=True, isolation_level=None, timeout=5.0
    )
    _configure_common(conn)
    conn.execute("PRAGMA query_only = ON")
    if check_version:
        verify_schema_version(conn)
    return conn


def _execute_read[T](
    db_path: Path,
    operation: Callable[[sqlite3.Connection], T],
    *,
    immutable: bool,
    check_version: bool,
) -> T:
    conn = sqlite3.connect(
        _uri_for(db_path, immutable=immutable),
        uri=True,
        isolation_level=None,
        timeout=5.0,
    )
    try:
        _configure_common(conn)
        conn.execute("PRAGMA query_only = ON")
        if check_version:
            verify_schema_version(conn)
        return operation(conn)
    finally:
        conn.close()


def _primary_error_code(exc: sqlite3.Error) -> int:
    code = getattr(exc, "sqlite_errorcode", None)
    return int(code) & 0xFF if code is not None else 0


def _is_readonly_folder_error(exc: sqlite3.Error) -> bool:
    """Whether plain read-only SQLite failed because its data folder cannot be written."""
    return _primary_error_code(exc) in (sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN)


def _is_hot_journal_error(exc: sqlite3.Error) -> bool:
    """Whether read-only SQLite refused because a rollback journal must be rolled back first."""
    return getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_READONLY_ROLLBACK


def _readonly_folder_sidecars_error(db_path: Path) -> sqlite3.OperationalError:
    return sqlite3.OperationalError(
        f"Could not read {db_path}: the data folder is read-only and SQLite sidecar files exist "
        "beside the database. Make the folder writable, then start the app or run "
        "`chavanni migrate`. Nothing was changed."
    )


def _writable_folder_sqlite_error(db_path: Path, exc: sqlite3.Error) -> sqlite3.OperationalError:
    return sqlite3.OperationalError(
        f"Could not read {db_path}: SQLite could not open the database read-only ({exc}), but the "
        "data folder is writable, so the immutable fallback was not used. Nothing was changed."
    )


def _read_past_a_passing_journal[T](
    db_path: Path, operation: Callable[[sqlite3.Connection], T], *, check_version: bool
) -> T:
    """Plain `?mode=ro` read, tried again while a rollback journal that may go away is the cause."""
    for attempt in range(_JOURNAL_RETRIES + 1):
        try:
            return _execute_read(db_path, operation, immutable=False, check_version=check_version)
        except sqlite3.DatabaseError as exc:
            # The journal may be gone again by now, so its own error code counts as well.
            passing = _sidecar_exists(db_path, "-journal") or _is_hot_journal_error(exc)
            if attempt == _JOURNAL_RETRIES or not passing:
                raise
        time.sleep(_JOURNAL_RETRY_SECONDS)
    raise AssertionError("unreachable")


def run_read_only[T](
    db_path: Path,
    operation: Callable[[sqlite3.Connection], T],
    *,
    check_version: bool = True,
    allow_immutable: bool = True,
    immutable_if_clean: bool = False,
) -> T:
    """Run a one-shot read with plain `?mode=ro` (SQLite's own locking) first.

    Opening a current WAL database with plain `?mode=ro` in a writable folder may create or leave
    `-shm`/`-wal` sidecars beside it. That is intentional: SQLite needs them to lock and read a
    live WAL database, and a read-only connection cannot checkpoint or unlink them on close.
    Using `immutable=1` on a writable folder instead risks stale or torn reads while a writer or a
    checkpoint is active, so sidecars are accepted there (the same files any Chavanni service
    leaves beside a current database). Refused and invalid files never reach this path because
    `inspect_database()` reads their 100-byte header first.

    SQLite's locking makes plain `?mode=ro` see live writers, pending WAL frames, hot journals and
    restore locking, so it is always tried first on a writable folder. Only when it fails because
    the data folder itself is read-only (`SQLITE_READONLY`/`SQLITE_CANTOPEN`, for example a `0500`
    folder), the folder is confirmed not writable (`not os.access(db_path.parent, os.W_OK)`), and
    no `-wal`/`-shm`/`-journal` exists is `immutable=1` used as a fallback: no SQLite writer can be
    creating WAL files in a read-only folder. An error in a writable folder (for example running
    out of file descriptors) is refused cleanly and never falls back to immutable mode. If a
    sidecar exists beside a read-only folder, the read is refused with a clear message instead of
    reading stale or torn pages. With a `-journal` present, plain read-only cannot roll a hot
    journal back, so that failure is reported as `DatabaseNeedsRecoveryError` instead of returning
    partially recovered data. Another process that is committing in rollback-journal mode has that
    file for a moment too, so the read is tried again for about half a second first.

    `immutable_if_clean=True` is only for callers that already confirmed no sidecar exists and will
    re-check the file header and stat after the read (currently `_inspect_header()` counting
    `sqlite_master` on a version-0 file): it reads with `immutable=1` without creating sidecars.
    """
    if immutable_if_clean and not has_sidecars(db_path):
        return _execute_read(db_path, operation, immutable=True, check_version=check_version)
    if has_sidecars(db_path) and not os.access(db_path.parent, os.W_OK):
        raise _readonly_folder_sidecars_error(db_path)
    try:
        return _read_past_a_passing_journal(db_path, operation, check_version=check_version)
    except sqlite3.DatabaseError as exc:
        if _sidecar_exists(db_path, "-journal"):
            raise DatabaseNeedsRecoveryError(
                f"Could not read {db_path}: the database needs recovery; start the app or run "
                "`chavanni migrate` (add `--yes` in non-interactive scripts). Nothing was changed."
            ) from exc
        if not _is_readonly_folder_error(exc):
            raise
        if os.access(db_path.parent, os.W_OK):
            raise _writable_folder_sqlite_error(db_path, exc) from exc
        if has_sidecars(db_path):
            raise _readonly_folder_sidecars_error(db_path) from exc
        if not allow_immutable:
            raise sqlite3.OperationalError(
                f"Could not read {db_path}: the data folder is read-only and the immutable fallback "
                "is disabled for this read. Nothing was changed."
            ) from exc
        return _execute_read(db_path, operation, immutable=True, check_version=check_version)


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Execute a single atomic write transaction using BEGIN IMMEDIATE.

    Inside an already-open transaction (a savepoint preview) a nested SAVEPOINT is used so the
    caller can roll the whole preview back.
    """
    if conn.in_transaction:
        conn.execute("SAVEPOINT chavanni_write")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK TO chavanni_write")
            conn.execute("RELEASE chavanni_write")
            raise
        else:
            conn.execute("RELEASE chavanni_write")
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
