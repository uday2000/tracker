"""Process-wide ledger cache that only rebuilds when a ledger-affecting table changes.

`load_ledger` parses every event and price into Decimals. Overview, holdings, reconcile, look-through,
income and gains requests all need the same ledger.

Invalidation is table-aware (issue #29). SQLite `PRAGMA data_version` changes when ANY connection,
in this process or another (for example the scheduler), commits to the database. Writes to tables
that cannot change a cached ledger result (sessions, job_runs, app_settings, dismissed_notes,
secrets, tokens, passkeys, recovery keys, bootstrap tokens) therefore do not clear the entries.
When `data_version` changes, a fingerprint of exactly the tables `load_ledger` reads is compared:
the entries are cleared only when that content changed. `derived()` keeps report results beside a
ledger snapshot and drops them with the same invalidation.

Tables whose content can change a cached ledger result (all read by `load_ledger`):
`pans`, `accounts`, `account_links`, `instruments`, `ledger_events`, `corporate_actions`,
`prices`, `scheme_classification`, `nav_2018_01_31`, `statement_snapshots`, `import_files`,
`import_file_coverage`, `skipped_conflicts`, `mf_portfolio_holdings`, `statement_account_lists`,
`instrument_links`.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable
from datetime import date
from pathlib import Path
from typing import Any, TypeVar

from chavanni.core.clock import today_ist
from chavanni.core.db.connect import connect_rw
from chavanni.core.ledger.engine import load_ledger, replay_lots
from chavanni.core.ledger.models import Ledger, ReplayResult
from chavanni.core.ledger.scope import instruments_that_matter

_MAX_ENTRIES = 4
_MAX_DERIVED = 128
T = TypeVar("T")

# Exactly the tables load_ledger() reads. Keep sorted for a stable fingerprint.
RESULT_TABLES: tuple[str, ...] = (
    "accounts",
    "account_links",
    "corporate_actions",
    "import_file_coverage",
    "import_files",
    "instruments",
    "instrument_links",
    "ledger_events",
    "mf_portfolio_holdings",
    "nav_2018_01_31",
    "pans",
    "prices",
    "scheme_classification",
    "skipped_conflicts",
    "statement_snapshots",
    "statement_account_lists",
)


def _hash_query(
    h: Any, conn: sqlite3.Connection, table: str, sql: str, params: tuple[object, ...]
) -> None:
    h.update(table.encode("utf-8"))
    h.update(b"\x00")
    for row in conn.execute(sql, params):
        h.update(repr(tuple(row)).encode("utf-8", "backslashreplace"))
        h.update(b"\x1e")
    h.update(b"\x1f")


def _fingerprint(conn: sqlite3.Connection) -> bytes:
    """A content fingerprint of the tables that can change a cached ledger result.

    Row content is hashed (not only row counts or max ids) so an UPDATE that changes a price,
    label, status or metadata is detected. For instrument-keyed tables only the rows load_ledger
    can read are hashed: a price for an unheld instrument cannot change a cached figure, and
    keeping it out lets a large legacy database's unheld prices be skipped cheaply.
    """
    matter = instruments_that_matter(conn)
    loaded = sorted(matter.loaded)
    priced = sorted(matter.priced)
    loaded_in = f"({','.join('?' for _ in loaded)})" if loaded else "(NULL)"
    priced_in = f"({','.join('?' for _ in priced)})" if priced else "(NULL)"
    loaded_p = tuple(loaded)
    priced_p = tuple(priced)
    h = hashlib.sha256()
    _hash_query(h, conn, "accounts", 'SELECT * FROM "accounts" ORDER BY rowid', ())
    _hash_query(h, conn, "account_links", 'SELECT * FROM "account_links" ORDER BY rowid', ())
    _hash_query(
        h, conn, "corporate_actions",
        f'SELECT * FROM "corporate_actions" WHERE instrument_id IN {loaded_in} ORDER BY rowid',
        loaded_p,
    )
    _hash_query(
        h, conn, "import_file_coverage",
        'SELECT * FROM "import_file_coverage" ORDER BY rowid',
        (),
    )
    _hash_query(h, conn, "import_files", 'SELECT * FROM "import_files" ORDER BY rowid', ())
    _hash_query(
        h, conn, "instruments",
        f'SELECT * FROM "instruments" WHERE id IN {loaded_in} ORDER BY rowid',
        loaded_p,
    )
    _hash_query(
        h, conn, "instrument_links", 'SELECT * FROM "instrument_links" ORDER BY rowid', ()
    )
    _hash_query(h, conn, "ledger_events", 'SELECT * FROM "ledger_events" ORDER BY rowid', ())
    _hash_query(
        h, conn, "mf_portfolio_holdings",
        f'SELECT * FROM "mf_portfolio_holdings" WHERE scheme_id IN {loaded_in} ORDER BY rowid',
        loaded_p,
    )
    _hash_query(
        h, conn, "nav_2018_01_31",
        f'SELECT * FROM "nav_2018_01_31" WHERE instrument_id IN {loaded_in} ORDER BY rowid',
        loaded_p,
    )
    _hash_query(h, conn, "pans", 'SELECT * FROM "pans" ORDER BY rowid', ())
    _hash_query(
        h, conn, "prices",
        f'SELECT * FROM "prices" WHERE instrument_id IN {priced_in} ORDER BY rowid',
        priced_p,
    )
    _hash_query(
        h, conn, "scheme_classification",
        f'SELECT * FROM "scheme_classification" WHERE instrument_id IN {loaded_in} ORDER BY rowid',
        loaded_p,
    )
    _hash_query(h, conn, "skipped_conflicts", 'SELECT * FROM "skipped_conflicts" ORDER BY rowid', ())
    _hash_query(
        h, conn, "statement_snapshots",
        f'SELECT * FROM "statement_snapshots" WHERE instrument_id IN {loaded_in} ORDER BY rowid',
        loaded_p,
    )
    _hash_query(
        h, conn, "statement_account_lists",
        'SELECT * FROM "statement_account_lists" ORDER BY rowid',
        (),
    )
    return h.digest()


def _stat_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino)


class _Inflight:
    """One in-progress derived computation that concurrent callers can wait on."""

    __slots__ = ("event", "value", "error", "owner_thread")

    def __init__(self, owner_thread: int) -> None:
        self.event = threading.Event()
        self.value: Any = None
        self.error: BaseException | None = None
        self.owner_thread = owner_thread


class LedgerCache:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._file_identity: tuple[int, int] | None = None
        self._version: int | None = None
        self._fingerprint: bytes | None = None
        self._entries: dict[date, Ledger] = {}
        # Derived report results keyed by (id(ledger), caller key); cleared with the ledger.
        self._derived: OrderedDict[tuple[int, Hashable], Any] = OrderedDict()
        # One in-progress computation per derived key, so concurrent cold requests share it.
        self._inflight: dict[tuple[int, Hashable], _Inflight] = {}

    def _reset_connection(self) -> None:
        conn = self._conn
        self._conn = None
        self._file_identity = None
        self._version = None
        self._fingerprint = None
        self._entries.clear()
        self._derived.clear()
        if conn is not None:
            conn.close()

    def _connection(self) -> sqlite3.Connection:
        identity = _stat_identity(self._db_path)
        if identity is None:
            self._reset_connection()
            raise FileNotFoundError(self._db_path)
        if self._conn is not None and identity != self._file_identity:
            self._reset_connection()
        if self._conn is None:
            self._conn = connect_rw(self._db_path)
            self._file_identity = identity
        return self._conn

    def _refresh_fingerprint(self, conn: sqlite3.Connection) -> None:
        """Rehash the ledger inputs when SQLite reports a commit since the last check."""
        version = int(conn.execute("PRAGMA data_version").fetchone()[0])
        if version != self._version:
            fingerprint = _fingerprint(conn)
            if fingerprint != self._fingerprint:
                self._entries.clear()
                self._derived.clear()
                self._fingerprint = fingerprint
            self._version = version

    def version(self) -> str:
        """Return a cheap content token for the current ledger snapshot.

        The token changes only when a table read by `load_ledger` changes, so a polling client
        can detect writes from another tab or the scheduler without loading the ledger.
        """
        with self._lock:
            conn = self._connection()
            conn.execute("BEGIN")
            try:
                self._refresh_fingerprint(conn)
                return self._fingerprint.hex() if self._fingerprint is not None else ""
            finally:
                conn.execute("COMMIT")

    def get(self, as_of: date | None = None) -> Ledger:
        """Return a shared, read-only Ledger for `as_of` (default today in IST)."""
        key = as_of or today_ist()
        with self._lock:
            conn = self._connection()
            # One consistent snapshot across the version check, fingerprint and load_ledger.
            conn.execute("BEGIN")
            try:
                self._refresh_fingerprint(conn)
                cached = self._entries.get(key)
                if cached is None:
                    cached = load_ledger(conn, as_of=key)
                    if len(self._entries) >= _MAX_ENTRIES:
                        old_ledger = self._entries.pop(next(iter(self._entries)))
                        old_id = id(old_ledger)
                        self._derived = OrderedDict(
                            (k, v) for k, v in self._derived.items() if k[0] != old_id
                        )
                    self._entries[key] = cached
            finally:
                conn.execute("COMMIT")
            return cached

    def replay(self, ledger: Ledger) -> ReplayResult:
        """Return the replay for a ledger snapshot, sharing it across derived reports.

        Replay is independent of PAN, bucket, FY and period, so reports on the same snapshot
        can reuse it. Cached and dropped with the ledger snapshot like any other derived result.
        Concurrent first misses may each compute once (see `derived`). The returned value is
        shared and must be treated as read-only.
        """
        return self.derived(ledger, ("replay",), lambda: replay_lots(ledger))

    def derived(
        self,
        ledger: Ledger,
        key: Hashable,
        compute: Callable[[], T],
        *,
        key_check: Callable[[], Hashable] | None = None,
    ) -> T:
        """Return a cached result for one ledger snapshot and caller key.

        The cache lives only while that exact ledger object is cached. A ledger write clears the
        entries and their derived results; callers include any non-ledger inputs (settings, job
        runs, backup files) in `key`. Concurrent misses for the same key share one computation;
        failures propagate to waiters and the next call retries. Compute callbacks must not call
        `derived` recursively with the same key on the same thread. When non-ledger inputs are
        read from the database, `key_check` recomputes them after the build and skips storing a
        result whose inputs changed mid-computation.
        """
        full = (id(ledger), key)
        reentrant = False
        with self._lock:
            if full in self._derived:
                self._derived.move_to_end(full)
                return self._derived[full]
            flight = self._inflight.get(full)
            if flight is None:
                flight = _Inflight(threading.get_ident())
                self._inflight[full] = flight
                owner = True
            elif flight.owner_thread == threading.get_ident():
                # Same-thread re-entry on one key must not wait on itself.
                reentrant = True
                owner = False
            else:
                owner = False
        if reentrant:
            value = compute()
            if key_check is not None and key_check() != key:
                return value
            with self._lock:
                if any(entry is ledger for entry in self._entries.values()):
                    self._derived[full] = value
                    self._derived.move_to_end(full)
                    while len(self._derived) > _MAX_DERIVED:
                        self._derived.popitem(last=False)
            return value
        if not owner:
            flight.event.wait()
            if flight.error is not None:
                try:
                    raise type(flight.error)(*flight.error.args) from flight.error
                except TypeError:
                    raise flight.error from None
            return flight.value
        try:
            value = compute()
            if key_check is not None and key_check() != key:
                flight.value = value
                return value
            with self._lock:
                if any(entry is ledger for entry in self._entries.values()):
                    self._derived[full] = value
                    self._derived.move_to_end(full)
                    while len(self._derived) > _MAX_DERIVED:
                        self._derived.popitem(last=False)
            flight.value = value
            return value
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._lock:
                if self._inflight.get(full) is flight:
                    self._inflight.pop(full, None)
            flight.event.set()

    def close(self) -> None:
        with self._lock:
            self._reset_connection()
