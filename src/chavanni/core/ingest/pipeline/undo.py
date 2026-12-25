"""Import reversal and replay."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import sqlite3
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from chavanni.core.account_labels import account_label
from chavanni.core.clock import today_ist
from chavanni.core.db import migrate as migrations
from chavanni.core.db.connect import write_tx
from chavanni.core.ingest.accounts import REAL_STATEMENT_SOURCES
from chavanni.core.ingest.depository import (
    capture_live_state,
    question_kind_for,
)
from chavanni.core.ingest.models import (
    IngestionError,
    ParsedEvent,
    ParsedStatement,
    ReverseImportResult,
    UndoDecision,
    statement_from_json,
)
from chavanni.core.ingest.pipeline.commit import (
    _import_transaction,
)
from chavanni.core.ingest.pipeline.common import (
    _chunks,
    _copy_rows,
    _detail_dict,
    _find_existing_instrument,
)
from chavanni.core.ingest.pipeline.preview import (
    preview_statement,
)
from chavanni.core.ledger.isin_history import instrument_group_ids
from chavanni.core.ledger.mutations import (
    _save_ignored_instruments,
    delete_events,
    edit_event,
    remove_instrument_events,
)
from chavanni.core.ledger.user_actions import (
    action_checksum,
    commit_checksum,
    commits_scope,
    content_checksum,
    detail_of_row,
    forget_saved,
    row_values,
    saved_sets_off,
)


def _scratch_db(conn: sqlite3.Connection, scope: list[int]) -> sqlite3.Connection:
    """An empty in-memory ledger with the real schema and the rows the import code reads.

    PANs, accounts, instruments and settings come over with their ids, and so do the reference
    rows of the instruments being replayed. Every file starts out undone: the replay commits the
    surviving ones again. No ledger rows, snapshots or stored content are copied.
    """
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    for sql_file in sorted(migrations.MIGRATIONS_DIR.glob("*.sql")):
        for stmt in migrations.split_statements(sql_file.read_text(encoding="utf-8")):
            db.execute(stmt)
    for table in ("pans", "accounts", "app_settings"):
        _copy_rows(conn, db, f"SELECT * FROM {table}", table)
    # Instruments can point at each other (a merged old row names its successor); copy them
    # without checking that order, then turn the check back on for the replay.
    db.execute("PRAGMA foreign_keys = OFF")
    _copy_rows(conn, db, "SELECT * FROM instruments", "instruments")
    db.execute("PRAGMA foreign_keys = ON")
    _copy_rows(
        conn,
        db,
        "SELECT id, sha256, filename, parser_version, source_kind, imported_at, "
        "'reversed' AS status FROM import_files",
        "import_files",
    )
    _copy_rows(conn, db, "SELECT * FROM statement_account_lists", "statement_account_lists")
    for table in ("corporate_actions", "prices", "scheme_classification", "nav_2018_01_31"):
        for part in _chunks(scope):
            marks = ",".join("?" * len(part))
            _copy_rows(
                conn, db, f"SELECT * FROM {table} WHERE instrument_id IN ({marks})", table, part
            )
    db.execute("PRAGMA foreign_keys = OFF")
    _copy_rows(conn, db, "SELECT * FROM instrument_links", "instrument_links")
    db.execute("PRAGMA foreign_keys = ON")
    return db

def _user_flags(reversal: sqlite3.Row) -> tuple[bool, bool] | None:
    detail = _detail_dict(reversal["detail"])
    flags = (bool(detail.get("user_deleted")), bool(detail.get("user_edited")))
    return flags if any(flags) else None


def _kept_rows(rows: Iterable[sqlite3.Row]) -> list[tuple[sqlite3.Row, sqlite3.Row | None]]:
    """Rows that are active, or reversed by the user (`(row, user reversal)`), in id order.

    Other reversed rows are gone: nothing later reads them. A reversal by the user stays, because
    it makes the row count as "deleted or edited" when its file is imported again (#89).
    """
    rows = list(rows)
    reversal_of: dict[int, sqlite3.Row] = {}
    for r in rows:
        if r["event_type"] == "REVERSAL" and r["related_event_id"] is not None:
            reversal_of.setdefault(int(r["related_event_id"]), r)
    kept: list[tuple[sqlite3.Row, sqlite3.Row | None]] = []
    for r in rows:
        if r["event_type"] == "REVERSAL":
            continue
        rev = reversal_of.get(int(r["id"]))
        if rev is None:
            kept.append((r, None))
        elif _user_flags(rev) is not None:
            kept.append((r, rev))
    return kept


def _signature(row: sqlite3.Row, user_reversal: sqlite3.Row | None) -> tuple[object, ...]:
    """What makes a live row and a replayed row one row, whatever their ids are.

    The origin names the row. The rest says it is still the row it was: the file that holds it, its
    values, its settle date, its own detail and whether the user deleted or edited it. A live row
    whose origin is in the replay with other contents is reversed and the replay's appended.
    """
    return (
        row["origin"],
        row["import_file_id"],
        row_values(row),
        row["settle_date"],
        json.dumps(detail_of_row(row["detail"]), sort_keys=True),
        _user_flags(user_reversal) if user_reversal is not None else None,
    )


_OWN_FILE = object()  # `_insert_row_copy`: keep the file the row has


def _insert_row_copy(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    related_event_id: int | None,
    detail: Mapping[str, object],
    created_at: str | None = None,
    import_file_id: int | None | object = _OWN_FILE,
) -> int:
    """Append a copy of a ledger row, on the next free `occurrence_index` of its identity."""
    file_id = row["import_file_id"] if import_file_id is _OWN_FILE else import_file_id
    dedup_key = row["dedup_key"]
    if row["event_type"] == "REVERSAL":
        # A reversal's key is made from the id of the row it reverses, which is another row here.
        dedup_key = hashlib.sha256(f"REVERSAL|{related_event_id}".encode()).hexdigest()[:32]
    occurrence = int(row["occurrence_index"])
    while conn.execute(
        "SELECT 1 FROM ledger_events WHERE source_kind = ? AND account_id = ? "
        "AND dedup_key = ? AND occurrence_index = ?",
        (row["source_kind"], row["account_id"], dedup_key, occurrence),
    ).fetchone():
        occurrence += 1
    cur = conn.execute(
        """
        INSERT INTO ledger_events (
            event_type, account_id, instrument_id, trade_date, settle_date, quantity, price,
            amount, fees, currency, related_event_id, source_kind, import_file_id, dedup_key,
            occurrence_index, detail, created_at, origin
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row["event_type"], row["account_id"], row["instrument_id"], row["trade_date"],
            row["settle_date"], row["quantity"], row["price"], row["amount"], row["fees"],
            row["currency"], related_event_id, row["source_kind"], file_id,
            dedup_key, occurrence, json.dumps(detail), created_at or row["created_at"],
            row["origin"],
        ),
    )
    return int(cur.lastrowid)


def _is_active(conn: sqlite3.Connection, event_id: int) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM ledger_events le WHERE le.id = ? AND NOT EXISTS ("
            "SELECT 1 FROM ledger_events r "
            "WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id)",
            (event_id,),
        ).fetchone()
        is not None
    )


def _stands(conn: sqlite3.Connection, event_id: int) -> bool:
    """The row is active, or the user edited it and the row the edit made (or its edits) is."""
    if _is_active(conn, event_id):
        return True
    if conn.execute(
        "SELECT 1 FROM ledger_events r WHERE r.event_type = 'REVERSAL' AND r.related_event_id = ? "
        "AND json_extract(r.detail, '$.user_edited') = 1",
        (event_id,),
    ).fetchone() is None:
        return False
    return any(
        _stands(conn, int(r[0]))
        for r in conn.execute(
            "SELECT id FROM ledger_events WHERE json_extract(detail, '$.edited_from_event_id') = ?",
            (event_id,),
        )
    )


@dataclasses.dataclass(frozen=True)
class _StoredCommit:
    """One row of `import_commits`, read: everything a replay needs to commit it again."""

    seq: int
    import_file_id: int
    instruments: frozenset[int]
    statement: ParsedStatement
    instrument_ids: dict[str, int]
    account_ids: dict[str, int]
    confirmations: dict[str, str]  # the PAN given for each statement account when it was committed
    account_states: dict[int, tuple[str | None, str, int | None]]  # account -> PAN, status, superseded_by when it finished
    resolutions: dict[str, str]
    answers: dict[str, str]
    beside: dict[str, frozenset[str]]  # statement row -> origins of the rows beside it
    partners: dict[str, str]  # conflict row -> origin of the row its answer was about
    held: dict[int, str]  # statement row -> origin of the row that already held it
    ignored: list[dict[str, Any]]
    force_reparse: bool
    account_overrides: dict[str, int] = dataclasses.field(default_factory=dict)
    mapping: dict[str, Any] | None = None
    joint_copies: frozenset[str] = frozenset()  # accounts whose rows another holder's file gives


def _parse_states(saved: dict[str, Any]) -> dict[int, tuple[str | None, str, int | None]]:
    return {
        int(k): (None if v[0] is None else str(v[0]), str(v[1]), None if v[2] is None else int(v[2]))
        for k, v in saved.items()
    }


@dataclasses.dataclass(frozen=True)
class _StoredAction:
    """One row of `user_actions`, read."""

    seq: int
    after_commit: int
    kind: str
    instrument_id: int
    origin: str | None  # of the row it was made on (edit, delete) or made (add)
    row: dict[str, Any]  # an added row, whole
    args: dict[str, Any]
    account_states: dict[int, tuple[str | None, str, int | None]]  # the accounts as they were then


def _damaged_commit(import_file_id: int) -> IngestionError:
    return IngestionError(
        f"The saved copy of what import #{import_file_id} contained is damaged, so an undo that "
        "needs it can't be done safely. Nothing was changed."
    )


def _damaged_action() -> IngestionError:
    return IngestionError(
        "A saved record of a change made to the ledger is damaged, so an undo can't be done "
        "safely. Nothing was changed."
    )


def _check_saved_records(conn: sqlite3.Connection) -> None:
    """Check the checksum of every saved import and user action, before any is used or skipped.

    An undo decides from `instruments`, the order and the file which records it reads and which
    it leaves out, so a damaged one anywhere refuses the undo, whatever it is for.
    """
    for r in conn.execute(
        "SELECT seq, import_file_id, instruments, content_sha, checksum FROM import_commits"
    ):
        if r["checksum"] != commit_checksum(
            r["seq"], r["import_file_id"], r["instruments"], r["content_sha"]
        ):
            raise _damaged_commit(int(r["import_file_id"]))
    for r in conn.execute(
        "SELECT seq, after_commit, kind, instrument_id, content_sha, checksum FROM user_actions"
    ):
        if r["checksum"] != action_checksum(
            r["seq"], r["after_commit"], r["kind"], r["instrument_id"], r["content_sha"]
        ):
            raise _damaged_action()
    # Every saved set adds up with its count (see `saved_records`): none has lost a record, in the
    # middle or at the end, or has one that came from elsewhere.
    for scope in saved_sets_off(conn):
        if scope.startswith("commits:"):
            raise _damaged_commit(int(scope.split(":")[1]))
        raise _damaged_action()


def _stored_instruments(row: sqlite3.Row) -> frozenset[int]:
    """The instruments a stored commit touches (its checksum has been checked)."""
    return frozenset(json.loads(row["instruments"]))


def _load_commit(conn: sqlite3.Connection, row: sqlite3.Row) -> _StoredCommit:
    """Read the content of a commit; one that does not match its checksum is refused.

    The one place the stored JSON is parsed. Its own commit is never read.
    """
    file_id = int(row["import_file_id"])
    file_row = conn.execute(
        "SELECT source_kind, parser_version FROM import_files WHERE id = ?", (file_id,)
    ).fetchone()
    content_text = conn.execute(
        "SELECT content FROM import_commits WHERE seq = ?", (row["seq"],)
    ).fetchone()[0]
    if content_checksum(content_text) != row["content_sha"]:
        raise _damaged_commit(file_id)
    try:
        content = json.loads(content_text)
        statement = statement_from_json(
            content["statement"],
            source_kind=file_row["source_kind"],
            parser_version=file_row["parser_version"],
        )
        loaded = _StoredCommit(
            seq=int(row["seq"]),
            import_file_id=file_id,
            instruments=_stored_instruments(row),
            statement=statement,
            instrument_ids=content["instrument_ids"],
            account_ids=content["account_ids"],
            confirmations=content["confirmations"],
            account_states=_parse_states(content["account_states"]),
            resolutions=content["resolutions"],
            answers=content["answers"],
            beside={str(k): frozenset(str(o) for o in v) for k, v in content["beside"].items()},
            partners={str(k): str(v) for k, v in content["partners"].items()},
            held={int(k): str(v) for k, v in content["held"].items()},
            ignored=content["ignored"],
            force_reparse=content["force_reparse"],
            account_overrides={
                str(k): int(v) for k, v in (content.get("account_overrides") or {}).items()
            },
            mapping=(
                dict(content["mapping"])
                if isinstance(content.get("mapping"), dict)
                else None
            ),
            joint_copies=frozenset(str(k) for k in content["joint_copies"]),
        )
    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
        raise _damaged_commit(file_id) from None
    # The accounts and instruments it names may be gone from this database since.
    for table, ids in (
        ("instruments", loaded.instrument_ids.values()),
        ("accounts", loaded.account_ids.values()),
    ):
        wanted = set(ids)
        found = {
            int(r[0])
            for part in _chunks(sorted(wanted))
            for r in conn.execute(
                f"SELECT id FROM {table} WHERE id IN ({','.join('?' * len(part))})", part
            )
        }
        if found != wanted:
            raise IngestionError(
                f"Import #{file_id} names an account or instrument that no longer exists, so this "
                "undo can't be done safely. Nothing was changed."
            )
    return loaded


def _load_actions(conn: sqlite3.Connection, scope: list[int]) -> list[_StoredAction]:
    """The user actions on these instruments, read (their checksums have been checked)."""
    found: list[_StoredAction] = []
    for part in _chunks(scope):
        for r in conn.execute(
            f"SELECT * FROM user_actions WHERE instrument_id IN ({','.join('?' * len(part))}) "
            "ORDER BY seq",
            part,
        ):
            if content_checksum(r["content"]) != r["content_sha"]:
                raise _damaged_action()
            try:
                content = json.loads(r["content"])
                states = _parse_states(content.pop("states"))
                found.append(
                    _StoredAction(
                        seq=int(r["seq"]),
                        after_commit=int(r["after_commit"]),
                        kind=str(r["kind"]),
                        instrument_id=int(r["instrument_id"]),
                        origin=content.get("origin"),
                        row=dict(content["row"]) if "row" in content else {},
                        args=dict(content["args"]) if "args" in content else dict(content),
                        account_states=states,
                    )
                )
            except (ValueError, KeyError, TypeError, AttributeError):
                raise _damaged_action() from None
    return found


def _sentence(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    return text if text[-1] in ".!?" else text + "."


def _plain(value: object) -> str:
    """A number as a person writes it: no trailing zeros."""
    text = format(Decimal(str(value)), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


_NOT_ASKED = "Nothing in your other files explains them now, so you were not asked."

# What an undo says about a depository group that now needs an answer nobody gave, by what the
# file asked about: (decision kind, what was done, what to do if it is wrong). Every way out is
# one the app has: edit or delete a row in Holdings -> Ledger events.
_GROUP_DECISIONS: dict[str, tuple[str, str, str]] = {
    "credit": (
        "units_added",
        "{units} units of {name} were added with the cost unknown. " + _NOT_ASKED,
        "If you don't hold these units, delete the row in Holdings → Ledger events. If you do, "
        "edit it there to enter their cost and purchase date.",
    ),
    "bonus": (
        "bonus_added",
        "{units} bonus units of {name} were added at zero cost. " + _NOT_ASKED,
        "If they are not bonus units, edit the row in Holdings → Ledger events to enter their "
        "cost and purchase date, or delete it if you don't hold them.",
    ),
    "debit": (
        "units_removed",
        "{units} units of {name} were taken out of your holding by a debit in the statement. "
        + _NOT_ASKED,
        "If you still hold these units, delete the row in Holdings → Ledger events.",
    ),
    "market_sale": (
        "sale_price_unknown",
        "{units} units of {name} were recorded as sold on the exchange with the sale price "
        "unknown, so the sale is left out of capital gains. " + _NOT_ASKED,
        "To count the sale, edit the row in Holdings → Ledger events: change its type to SELL and "
        "enter the sale price (or import the broker's tradebook that has it). If you did not "
        "sell these units, delete the row there.",
    ),
}


def _group_decision(
    c: _StoredCommit, filename: str, instrument: str, units: Decimal, question_kind: str
) -> UndoDecision:
    kind, what, wrong = _GROUP_DECISIONS[question_kind]
    return UndoDecision(
        import_file_id=c.import_file_id,
        filename=filename,
        instrument=instrument,
        kind=kind,
        what_was_done=f"{filename}: " + what.format(units=_plain(units), name=instrument),
        if_wrong=wrong,
    )


def _conflict_decision(
    c: _StoredCommit,
    filename: str,
    parsed: ParsedStatement,
    event: ParsedEvent,
    partner: sqlite3.Row,
    *,
    kept_both: bool,
) -> UndoDecision:
    name = parsed.instruments[event.instrument_key].name
    other = partner["filename"] or "an entry made by hand"
    mine = f"{filename}'s {event.event_type.lower()} of {_plain(event.quantity)} on {event.trade_date}"
    theirs = f"{other}'s {partner['event_type'].lower()} of {_plain(partner['quantity'])} on {partner['trade_date']}"
    if kept_both:
        what = f"Kept both {name} rows: {mine} and {theirs}. They look like one trade; you were not asked."
        wrong = "If they are one trade, delete one of the two rows in Holdings → Ledger events."
    else:
        what = (
            f"{name}: {mine} replaced {theirs}. The two clash and you were not asked which to keep."
        )
        wrong = (
            f"If both are real, undo {filename} and import it again, choosing to keep both rows."
        )
    return UndoDecision(
        import_file_id=c.import_file_id,
        filename=filename,
        instrument=name,
        kind="kept_both" if kept_both else "replaced",
        what_was_done=what,
        if_wrong=wrong,
    )


class _Replay:
    """The imports and user actions of some instruments, run again on a scratch ledger."""

    def __init__(self, conn: sqlite3.Connection, target: int, scope: list[int], now: str) -> None:
        self.conn = conn
        self.target = target
        self.scope = set(scope)
        self.now = now
        self.db = _scratch_db(conn, scope)
        self.db.execute(
            "DELETE FROM statement_account_lists WHERE import_file_id = ?", (target,)
        )
        # What was decided where nobody was ever asked, until the replay is over and it is known
        # whether the result still stands: (file, row or group, what it was, the rows it is about).
        self._decided: list[tuple[int, str, Callable[[Decimal], UndoDecision], list[int], list[int]]] = []
        self.unasked: list[tuple[int, str]] = []  # (file, row or group) of each decision that stands
        # (commit, row or group, answer) of everything answered where nobody was asked, told or not
        self.defaults: list[tuple[int, str, str]] = []
        # (commit, statement row, answer, origin of the row it is about) of each answer made here: it
        # is saved with the commit, so that the next undo answers the same
        self.revised: list[tuple[int, str, str, str]] = []
        self.decisions: list[UndoDecision] = []  # what was done about each, in words
        self._same: dict[str, list[str]] = {}  # origin -> the origins that are the same row
        self._edited_from: dict[int, str | None] = {}  # edit number -> origin of the row it was made on
        self._joint_primary_account_ids: set[int] = set()

    def run(self, commits: list[_StoredCommit], actions: list[_StoredAction]) -> None:
        """Replay the commits and user actions in the order they happened.

        An action comes after every commit up to the one it was made after, and after the
        actions made before it. A row that a commit found already held by another file's row is
        the same row as that one: when the file that made it is gone, a change made on it goes to
        the row of the file that is left.
        """
        parent: dict[str, str] = {}

        def root(origin: str) -> str:
            while parent.setdefault(origin, origin) != origin:
                parent[origin] = parent[parent[origin]]
                origin = parent[origin]
            return origin

        for c in commits:
            for row, held in c.held.items():
                parent[root(f"c{c.seq}:{row}")] = root(held)
        group: dict[str, list[str]] = defaultdict(list)
        for origin in list(parent):
            group[root(origin)].append(origin)
        self._same = {origin: members for members in group.values() for origin in members}
        self._edited_from = {a.seq: a.origin for a in actions if a.kind == "edit"}
        timeline: list[tuple[tuple[int, int, int], _StoredCommit | _StoredAction]] = [
            ((c.seq, 0, 0), c) for c in commits
        ]
        timeline += [((a.after_commit, 1, a.seq), a) for a in actions]
        for _, item in sorted(timeline, key=lambda t: t[0]):
            if isinstance(item, _StoredCommit):
                self._commit(item)
            else:
                self._act(item)
        self.finish()

    def _commit(self, c: _StoredCommit) -> None:
        full = c.statement
        # Storage keeps the instrument each row was filed under, even while an ISIN link makes
        # both read as one share (issue #26).
        ids = {key: int(iid) for key, iid in c.instrument_ids.items()}
        keep = [i for i, e in enumerate(full.events) if ids[e.instrument_key] in self.scope]
        snapshots = [s for s in full.snapshots if ids[s.instrument_key] in self.scope]
        has_account_lists = (
            full.source_kind in ("cas_cdsl", "cas_nsdl")
            and any(a.kind == "demat" for a in full.accounts)
        )
        if not keep and not snapshots and not has_account_lists:
            return
        parsed = dataclasses.replace(
            full, events=[full.events[i] for i in keep], snapshots=snapshots
        )
        file_row = self.db.execute(
            "SELECT sha256, filename FROM import_files WHERE id = ?", (c.import_file_id,)
        ).fetchone()
        _save_ignored_instruments(self.db, c.ignored, now=self.now)
        # Each instrument is found again by what the statement says of it; if that is now another
        # instrument (or none), the rows would be filed to the wrong one.
        for key, inst in parsed.instruments.items():
            if ids[key] in self.scope:
                found = _find_existing_instrument(self.db, inst)
                if found is None or int(found["id"]) != int(ids[key]):
                    raise IngestionError(
                        f"Import #{c.import_file_id} would have to be imported again for this undo, "
                        f"and {inst.name} is no longer the same instrument it was filed to. "
                        f"Undo import #{c.import_file_id} first, then undo this one. "
                        "Nothing was changed."
                    )
        self._restore_accounts(c.account_states)
        active = {
            int(r[0]) for r in self.db.execute("SELECT id FROM accounts WHERE status = 'active'")
        }
        preview = preview_statement(
            self.db,
            parsed,
            file_row["sha256"],
            file_row["filename"],
            force_reparse=c.force_reparse,
            pan_confirmations=c.confirmations,
            ask_depository=False,
            # The accounts it was filed to, whoever owns them now; a second holder's copy of a
            # joint statement is matched afresh, so that it stays one.
            account_pins={
                key: target
                for key, target in c.account_ids.items()
                if key not in c.joint_copies and int(target) in active
            },
            joint_primary_account_ids=self._joint_primary_account_ids,
        )
        resolutions: dict[int, str] = {}
        promoted_joint = [
            u
            for u in preview.unconfirmed_accounts
            if u.account_key in c.joint_copies and not u.is_secondary_joint_copy
        ]
        # (row or group, what was done given the units still added, its preview rows, other rows of
        # the replay it is about)
        pending: list[tuple[str, str, Callable[[Decimal], UndoDecision], tuple[int, ...], list[int]]] = []
        for n, diff in enumerate(preview.diff_events):
            if diff.status != "conflict":
                continue
            original = str(keep[diff.row_index])
            action = c.resolutions.get(original)
            # An answer was about one row: it applies to that row (or one that is the same row), also
            # when another clashing row comes before it now, and to nothing else.
            about = self._answered_row(c.partners.get(original), diff.clashing_event_ids)
            if action is not None and about is not None:
                preview.diff_events[n] = dataclasses.replace(diff, conflicting_event_id=about)
                resolutions[diff.row_index] = action
                continue
            # Against another row nobody was asked.
            partner = self.db.execute(
                "SELECT le.origin, le.event_type, le.trade_date, le.quantity, "
                "f.filename FROM ledger_events le LEFT JOIN import_files f ON f.id = le.import_file_id "
                "WHERE le.id = ?",
                (diff.conflicting_event_id,),
            ).fetchone()
            # A duplicate then, a conflict now (or a conflict with another row): it only replaces a row
            # that was not beside it when the import finished, and never when the user had chosen to
            # keep both. The partner is beside the row if it is, or is the same row as, one that was.
            kept = action == "keep_both" or bool(
                c.beside.get(original, frozenset())
                & {partner["origin"], *self._same.get(partner["origin"], ())}
            )
            action = "keep_both" if kept else "replace_existing"
            self.revised.append((c.seq, original, action, partner["origin"]))
            pending.append(
                (
                    original,
                    action,
                    lambda _left, event=diff.event, partner=partner, kept=kept: _conflict_decision(
                        c, file_row["filename"], parsed, event, partner, kept_both=kept
                    ),
                    (diff.row_index,),
                    [int(diff.conflicting_event_id)] if kept else [],
                )
            )
            resolutions[diff.row_index] = action
        # A group that was never asked, or no longer needs an answer, keeps its rows ("add"). What was
        # done is told for each kind of row (credits and sales are not one number of units).
        for g in preview.depository_groups:
            if g.needs_answer and g.group_key not in c.answers:
                by_kind: dict[str, list[int]] = defaultdict(list)
                for i in g.row_indices:
                    by_kind[question_kind_for(parsed.events[i])].append(i)
                for kind, rows in sorted(by_kind.items()):
                    pending.append(
                        (
                            g.group_key,
                            "add",
                            lambda left, name=g.instrument_name, kind=kind: _group_decision(
                                c, file_row["filename"], name, left, kind
                            ),
                            tuple(rows),
                            [],
                        )
                    )
        joint_pending: list[
            tuple[str, str, Callable[[Decimal], UndoDecision], tuple[int, ...]]
        ] = []
        if promoted_joint:
            for u in promoted_joint:
                label = account_label(u.institution, u.external_id, u.kind)
                by_inst: dict[str, list[int]] = defaultdict(list)
                for d in preview.diff_events:
                    if (
                        d.account_key == u.account_key
                        and d.status in ("new", "conflict")
                    ):
                        by_inst[d.instrument_key].append(d.row_index)
                for inst_key, row_indices in by_inst.items():
                    inst_obj = preview.instruments.get(inst_key)
                    inst_name = inst_obj.name if inst_obj is not None else inst_key

                    def _joint_decision(
                        left: Decimal,
                        *,
                        filename: str = file_row["filename"],
                        name: str = inst_name,
                        account: str = label,
                    ) -> UndoDecision:
                        units = f"{_plain(left)} units of " if left > 0 else ""
                        return UndoDecision(
                            import_file_id=c.import_file_id,
                            filename=filename,
                            instrument=name,
                            kind="joint_copy",
                            what_was_done=(
                                f"{filename}: {units}{name} stay counted from this "
                                f"joint-holder copy, in the joint account {account}, because the "
                                "file that first supplied them was undone."
                            ),
                            if_wrong=(
                                "If these units are not right, import the first holder's statement "
                                "again or delete the rows in Holdings → Ledger events."
                            ),
                        )

                    joint_pending.append(
                        (
                            f"joint:{u.account_key}:{inst_key}",
                            "joint_copy",
                            _joint_decision,
                            tuple(row_indices),
                        )
                    )
        answers = {g.group_key: c.answers.get(g.group_key, "add") for g in preview.depository_groups}
        try:
            with write_tx(self.db):
                outcome = _import_transaction(
                    self.db,
                    preview,
                    now=self.now,
                    pan_confirmations=c.confirmations,
                    include_conflicts=False,
                    resolutions=resolutions,
                    group_answers=answers,
                    account_overrides=c.account_ids,
                    force_reparse=c.force_reparse,
                    record=False,
                    capture_live=False,
                    asked=frozenset(c.answers),
                    origin_of=lambda row: f"c{c.seq}:{keep[row]}",
                )
        except IngestionError as exc:
            # A file filed to an account chosen after its preview: the preview cannot see that
            # account, so with the other imports gone it can disagree with the commit.
            raise IngestionError(
                f"Import #{c.import_file_id} would have to be imported again for this undo, and it "
                f"can no longer be imported the way it was: {_sentence(exc)} "
                f"Undo import #{c.import_file_id} first, then undo this one. Nothing was changed."
            ) from exc
        if c.statement.source_kind in REAL_STATEMENT_SOURCES:
            for key, target in c.account_ids.items():
                if key not in c.joint_copies and int(target) in active:
                    self._joint_primary_account_ids.add(int(target))
        for key, answer, decision, rows, others in pending:
            made = [outcome.inserted_event_ids[i] for i in rows if i in outcome.inserted_event_ids]
            self._decided.append((c.import_file_id, key, decision, made, others))
            self.defaults.append((c.seq, key, answer))
        for key, _kind, decision, rows in joint_pending:
            made = [outcome.inserted_event_ids[i] for i in rows if i in outcome.inserted_event_ids]
            if made:
                self._decided.append((c.import_file_id, key, decision, made, []))

    def finish(self) -> None:
        """Keep the decisions that still stand once every commit and action has been replayed.

        Units added for a credit can be explained by trades of a later file, or deleted by the user,
        and a row kept beside another can be gone: then there is nothing to say about it.
        """
        pending = [d for d in self._decided if d[3] or d[4]]
        if not pending:
            return
        matches = capture_live_state(self.db, sorted(self.scope), as_of=today_ist()).matches
        for file_id, key, make, made, beside in pending:
            active = [e for e in made if _is_active(self.db, e)]
            left = sum(
                (
                    abs(Decimal(self.db.execute("SELECT quantity FROM ledger_events WHERE id = ?", (e,)).fetchone()[0]))
                    - (matches[e].settled if e in matches else Decimal("0"))
                    for e in active
                ),
                Decimal("0"),
            )
            decision = make(left)
            # A row kept beside another stands while that one is held (or is the row the user made of
            # it by an edit); it is held only because of the choice, even if the user has deleted the
            # new row since.
            if (decision.kind not in ("kept_both", "replaced") and left <= 0) or not all(
                _stands(self.db, e) for e in beside
            ):
                continue
            self.unasked.append((file_id, key))
            self.decisions.append(decision)

    def _act(self, a: _StoredAction) -> None:
        """Do again what the user did, on the row that is the same row here. Without one: nothing."""
        self._restore_accounts(a.account_states)
        try:
            if a.kind == "remove":
                # The ignore list is the commits' to set (each carries the list it saw).
                remove_instrument_events(
                    self.db,
                    a.instrument_id,
                    pan=a.args["pan"],
                    ignore_future_imports=False,
                    clear_snapshots=bool(a.args["clear_snapshots"]),
                    record=False,
                )
            elif a.kind == "add":
                _insert_row_copy(
                    self.db,
                    {**a.row, "origin": a.origin},
                    related_event_id=None,
                    detail=_detail_dict(a.row["detail"]),
                    import_file_id=None,
                )
            elif (found := self._resolve(a.origin)) is not None:
                if a.kind == "delete":
                    delete_events(
                        self.db, [found], reason=a.args["reason"], confirm_shortfall=True, record=False
                    )
                else:
                    edit_event(
                        self.db, found, **a.args, confirm_shortfall=True, origin=f"e{a.seq}"
                    )
        except (ValueError, KeyError, TypeError) as exc:
            raise IngestionError(
                "A change made to the ledger earlier can't be made again for this undo: "
                f"{_sentence(exc)} Nothing was changed."
            ) from exc

    def _restore_accounts(self, states: dict[int, tuple[str | None, str, int | None]]) -> None:
        """The accounts as they were when a file was imported or the user did something (PAN, active
        or superseded): which rows are beside which was decided then, and a PAN the user has moved an
        account to since, or an account retired, is no reason for another answer."""
        for account_id, (pan, status, superseded_by) in states.items():
            self.db.execute(
                "UPDATE accounts SET owner_pan = ?, status = ?, superseded_by = ? WHERE id = ?",
                (pan, status, superseded_by, account_id),
            )

    def _answered_row(self, saved: str | None, clashing: tuple[int, ...]) -> int | None:
        """Which of the clashing rows an answer was about: the row itself, else one that is the same."""
        if saved is None:
            return None
        origins = {
            e: self.db.execute("SELECT origin FROM ledger_events WHERE id = ?", (e,)).fetchone()[0]
            for e in clashing
        }
        for wanted in ({saved}, set(self._same.get(saved, ()))):
            for e, origin in origins.items():
                if origin in wanted:
                    return e
        return None

    def _resolve(self, origin: str | None) -> int | None:
        """The active row of the replay that has this origin, or is recorded as the same row.

        A row made by an edit that was not done again here (its own row was not there) is looked
        for as the row the edit started from, and so on back. A row that replaced another file's
        row is not that row: a change made on it goes with its file, and nothing is found.
        """
        seen: set[str] = set()
        while origin is not None and origin not in seen:
            seen.add(origin)
            for same in (origin, *(o for o in self._same.get(origin, ()) if o != origin)):
                row = self.db.execute(
                    "SELECT le.id FROM ledger_events le WHERE le.origin = ? AND NOT EXISTS ("
                    "SELECT 1 FROM ledger_events r "
                    "WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id) ORDER BY le.id",
                    (same,),
                ).fetchone()
                if row is not None:
                    return int(row[0])
            if not origin.startswith("e") or self.db.execute(
                "SELECT 1 FROM ledger_events WHERE origin = ?", (origin,)
            ).fetchone():
                return None  # not an edit, or an edit that was done here and is not active now
            origin = self._edited_from.get(int(origin[1:]))
        return None


def _save_answers(conn: sqlite3.Connection, revised: list[tuple[int, str, str, str]]) -> None:
    """Keep what an undo answered where nobody was asked, with the commit it is about.

    The user was told; a later undo must not answer the same row another way because the rows it
    clashes with are others by then. The commit's checksums are made again.
    """
    for seq in sorted({r[0] for r in revised}):
        row = conn.execute(
            "SELECT import_file_id, instruments, content FROM import_commits WHERE seq = ?", (seq,)
        ).fetchone()
        content = json.loads(row["content"])
        for _, original, action, partner in (r for r in revised if r[0] == seq):
            content["resolutions"][original] = action
            content["partners"][original] = partner
        text = json.dumps(content)
        sha = content_checksum(text)
        conn.execute(
            "UPDATE import_commits SET content = ?, content_sha = ?, checksum = ? WHERE seq = ?",
            (text, sha, commit_checksum(seq, int(row["import_file_id"]), row["instruments"], sha), seq),
        )


def _apply_replay(
    conn: sqlite3.Connection,
    replay: _Replay,
    scope: list[int],
    now: str,
) -> tuple[int, int]:
    """Make the live ledger hold what the replay holds, by appending. Returns (reversed, restored).

    Rows that are the same (same file and values) stay untouched. A live row the replay does not
    have is reversed; a replay row the ledger does not have is appended under the file that owns
    it. Id order decides the order of same-day rows, so a day whose rows would end up in a
    different order is reversed and appended again from its first row that is out of place.
    """
    target = replay.target
    rows = sorted(
        (
            r
            for part in _chunks(scope)
            for r in conn.execute(
                f"SELECT * FROM ledger_events WHERE instrument_id IN ({','.join('?' * len(part))})",
                part,
            )
        ),
        key=lambda r: r["id"],
    )
    by_id = {int(r["id"]): r for r in rows}
    # A delete or edit made before its file was last committed no longer suppresses that file's row
    # (see `_user_suppressed_events_for_dedup`), so it cannot stand in for the replay's own.
    floors: dict[int, int] = {}
    released: dict[int, set[int]] = {}
    for f in conn.execute("SELECT id, summary FROM import_files"):
        summary = _detail_dict(f["summary"])
        floors[int(f["id"])] = int(summary.get("ledger_id_floor") or 0)
        released[int(f["id"])] = {int(i) for i in summary.get("ledger_released", ())}
    live = [
        (r, rev)
        for r, rev in _kept_rows(rows)
        if rev is None
        or (
            int(r["id"]) > floors.get(r["import_file_id"], 0)
            and int(r["id"]) not in released.get(r["import_file_id"], ())
        )
    ]
    wanted = _kept_rows(replay.db.execute("SELECT * FROM ledger_events ORDER BY id"))

    spare: dict[tuple[object, ...], deque[tuple[sqlite3.Row, sqlite3.Row | None]]] = defaultdict(deque)
    for r, rev in live:
        spare[_signature(r, rev)].append((r, rev))
    same: dict[int, int] = {}  # replay row id -> live row id
    for r, rev in wanted:
        queue = spare.get(_signature(r, rev))
        if queue:
            same[int(r["id"])] = int(queue.popleft()[0]["id"])

    # A row the user deleted or edited, of a file that stays, that the replay does not have: the
    # file is not importing that row any more, so what the user did to it is about nothing.
    for queue in spare.values():
        for r, rev in queue:
            if rev is not None and r["import_file_id"] not in (None, target):
                file_id = int(r["import_file_id"])
                released[file_id].add(int(r["id"]))
                summary = _detail_dict(
                    conn.execute("SELECT summary FROM import_files WHERE id = ?", (file_id,)).fetchone()[0]
                )
                summary["ledger_released"] = sorted(released[file_id])
                conn.execute(
                    "UPDATE import_files SET summary = ? WHERE id = ?", (json.dumps(summary), file_id)
                )

    by_day: dict[tuple[int, str], list[int]] = defaultdict(list)
    for r, rev in wanted:
        if rev is None:
            by_day[(int(r["instrument_id"]), r["trade_date"])].append(int(r["id"]))
    moved: set[int] = set()  # replay rows whose live twin is in the wrong place
    for ids in by_day.values():
        last, in_place = 0, True
        for sid in ids:
            lid = same.get(sid)
            if in_place and lid is not None and lid > last:
                last = lid
                continue
            in_place = False
            if lid is not None:
                moved.add(sid)
    stale = [(r, "import_undone") for queue in spare.values() for r, rev in queue if rev is None]
    stale += [(by_id[same[sid]], "reordered") for sid in moved]

    reversed_count = 0
    for r, reason in stale:
        key = hashlib.sha256(f"REVERSAL|{r['id']}|UNDO|{target}".encode()).hexdigest()[:32]
        conn.execute(
            """
            INSERT INTO ledger_events (
                event_type, account_id, instrument_id, trade_date, settle_date, quantity, price,
                amount, fees, currency, related_event_id, source_kind, import_file_id, dedup_key,
                occurrence_index, detail, created_at
            ) VALUES ('REVERSAL', ?, ?, ?, ?, ?, ?, ?, '0', ?, ?, 'reversal', ?, ?, 0, ?, ?)
            """,
            (
                r["account_id"], r["instrument_id"], r["trade_date"], r["settle_date"],
                r["quantity"], r["price"], r["amount"], r["currency"], r["id"],
                r["import_file_id"], key,
                json.dumps(
                    {
                        "reversed_event_id": r["id"],
                        "reason": reason,
                        "undone_import_file_id": target,
                    }
                ),
                now,
            ),
        )
        reversed_count += r["import_file_id"] == target

    restored = 0
    live_id = {sid: lid for sid, lid in same.items() if sid not in moved}
    for r, rev in wanted:
        sid = int(r["id"])
        if sid in live_id:
            continue
        detail = _detail_dict(r["detail"])
        if "edited_from_event_id" in detail:
            detail["edited_from_event_id"] = live_id[detail["edited_from_event_id"]]
        related = live_id.get(r["related_event_id"]) if r["related_event_id"] is not None else None
        live_id[sid] = new_id = _insert_row_copy(
            conn, r, related_event_id=related, detail=detail, created_at=now
        )
        if rev is not None:
            _insert_row_copy(
                conn,
                rev,
                related_event_id=new_id,
                detail={**_detail_dict(rev["detail"]), "reversed_event_id": new_id},
                created_at=now,
            )
        elif sid not in moved:
            restored += 1

    for part in _chunks(scope):
        conn.execute(
            f"DELETE FROM statement_snapshots WHERE instrument_id IN ({','.join('?' * len(part))})",
            part,
        )
    for s in replay.db.execute("SELECT * FROM statement_snapshots ORDER BY id"):
        conn.execute(
            """
            INSERT INTO statement_snapshots (
                import_file_id, account_id, instrument_id, as_of, reported_units, reported_value,
                source_kind
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                s["import_file_id"], s["account_id"], s["instrument_id"], s["as_of"],
                s["reported_units"], s["reported_value"], s["source_kind"],
            ),
        )
    # Account lists are account-level facts, not instrument-level: refresh only the undone file
    # and the commits that were replayed for it; other files keep their rows.
    account_list_files = getattr(replay, "account_list_files", None)
    if account_list_files:
        for part in _chunks(sorted(account_list_files)):
            marks = ",".join("?" * len(part))
            conn.execute(f"DELETE FROM statement_account_lists WHERE import_file_id IN ({marks})", part)
            for r in replay.db.execute(
                f"""
                SELECT l.account_id, l.as_of, l.complete, l.source_kind, l.import_file_id
                FROM statement_account_lists l
                JOIN import_files f ON f.id = l.import_file_id
                WHERE f.status = 'committed' AND l.import_file_id IN ({marks})
                ORDER BY l.id
                """,
                part,
            ):
                conn.execute(
                    """
                    INSERT INTO statement_account_lists (
                        import_file_id, account_id, as_of, complete, source_kind
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(import_file_id, account_id, as_of) DO UPDATE SET
                        complete = excluded.complete, source_kind = excluded.source_kind
                    """,
                    (
                        r["import_file_id"], r["account_id"], r["as_of"], r["complete"],
                        r["source_kind"],
                    ),
                )
    return reversed_count, restored


def _no_copy_message(conn: sqlite3.Connection, file_id: int, *, shared_with: int | None = None) -> str:
    """Why an import with no saved copy of what it contained blocks an undo."""
    summary = conn.execute("SELECT summary FROM import_files WHERE id = ?", (file_id,)).fetchone()[0]
    demo = bool(_detail_dict(summary).get("demo"))
    if shared_with is None:
        if demo:
            return "Demo data can't be undone. Nothing was changed."
        return (
            "This import was saved before Chavanni kept a copy of what each import contained, "
            "so it can't be undone safely. Nothing was changed."
        )
    if demo:
        return (
            "This import shares an instrument with demo data, and demo data can't be undone, so "
            "this undo can't be done safely. Nothing was changed."
        )
    return (
        "Another import that shares an instrument with this one was saved before "
        "Chavanni kept a copy of what each import contained, so this undo can't be "
        "done safely. Nothing was changed."
    )


class _SnapshotMoved(Exception):
    """The ledger changed while an undo was replayed on a read snapshot: it must be done again."""


@contextmanager
def _read_then_write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """A transaction that reads first and takes the write lock at its first write.

    The replay of an undo can take seconds and needs no lock: it only reads. If another writer
    committed meanwhile, the first write of the undo is refused (SQLite will not move a read
    snapshot to a newer ledger) and the undo is done again under `write_tx`.
    """
    conn.execute("BEGIN")
    try:
        yield conn
    except sqlite3.OperationalError as exc:
        conn.execute("ROLLBACK")
        if "locked" in str(exc) or "busy" in str(exc).lower():
            raise _SnapshotMoved from exc
        raise
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def reverse_import(conn: sqlite3.Connection, import_file_id: int) -> ReverseImportResult:
    """Undo an import: the ledger ends up as if the file had never been imported.

    The replay (seconds, for a big instrument) runs on a read snapshot, so other writers are not
    held up by it; the write lock is taken only to append the result. If the ledger changed
    meanwhile, the whole undo is done again under the write lock.
    """
    try:
        return _reverse_import(conn, import_file_id, _read_then_write_tx)
    except _SnapshotMoved:
        return _reverse_import(conn, import_file_id, write_tx)




def _reverse_import(
    conn: sqlite3.Connection, import_file_id: int, tx: Any
) -> ReverseImportResult:
    """Undo an import in one transaction: the ledger ends up as if the file had never been imported."""
    with tx(conn):
        return reverse_import_in_transaction(conn, import_file_id)


def reverse_import_in_transaction(
    conn: sqlite3.Connection, import_file_id: int, *, now: str | None = None
) -> ReverseImportResult:
    """Undo an import inside the caller's transaction or savepoint (no nested transaction).

    The imports that are still committed, and the user's manual entries, edits and deletes, are
    run again on a scratch copy for the instruments the file touches, and the live ledger is
    brought to that result by appending reversals and rows (it is never updated or deleted from).
    An import saved before Chavanni kept what each import contained is refused. Undoing an undone
    import writes nothing.
    """
    now = now or datetime.now(UTC).isoformat()
    file_row = conn.execute(
        "SELECT status FROM import_files WHERE id = ?", (import_file_id,)
    ).fetchone()
    if file_row is None or file_row["status"] == "reversed":
        return ReverseImportResult(import_file_id=import_file_id, reversed_events=0, restored_events=0)
    _check_saved_records(conn)
    commits = conn.execute(
        """
        SELECT c.seq, c.import_file_id, c.instruments, c.content_sha
        FROM import_commits c JOIN import_files f ON f.id = c.import_file_id
        WHERE f.status = 'committed' ORDER BY c.seq
        """
    ).fetchall()
    own = [c for c in commits if c["import_file_id"] == import_file_id]
    if not own:
        raise IngestionError(_no_copy_message(conn, import_file_id))
    touches = {int(c["seq"]): _stored_instruments(c) for c in commits}
    scope = {i for c in own for i in touches[int(c["seq"])]}
    scope |= {
        int(r[0])
        for q in (
            "SELECT DISTINCT instrument_id FROM ledger_events WHERE import_file_id = ?",
            "SELECT DISTINCT instrument_id FROM statement_snapshots WHERE import_file_id = ?",
            "SELECT DISTINCT le.instrument_id FROM ledger_events le "
            "JOIN statement_account_lists l ON l.account_id = le.account_id "
            "WHERE l.import_file_id = ?",
            "SELECT DISTINCT s.instrument_id FROM statement_snapshots s "
            "JOIN statement_account_lists l ON l.account_id = s.account_id "
            "WHERE l.import_file_id = ?",
        )
        for r in conn.execute(q, (import_file_id,))
    }
    # A linked ISIN group is one instrument when reading, so undo the whole group together and
    # keep each row's own stored instrument id (issue #26).
    expanded: set[int] = set()
    for iid in scope:
        expanded.update(instrument_group_ids(conn, int(iid)))
    scope = expanded
    ids = sorted(scope)
    saved = {int(c["import_file_id"]) for c in commits}
    # A file with no rows at all (every row was a duplicate) is on no instrument to look at,
    # so one that has lost its saved copy is found here.
    for r in conn.execute(
        """
        SELECT f.id FROM import_files f
        WHERE f.status = 'committed'
          AND NOT EXISTS (SELECT 1 FROM import_commits c WHERE c.import_file_id = f.id)
          AND NOT EXISTS (SELECT 1 FROM ledger_events e WHERE e.import_file_id = f.id)
          AND NOT EXISTS (SELECT 1 FROM statement_snapshots s WHERE s.import_file_id = f.id)
          AND COALESCE(json_extract(f.summary, '$.demo'), 0) = 0
        """
    ):
        raise IngestionError(
            f"Import #{r[0]} has no saved copy of what it contained, so no undo can be done "
            "safely. Nothing was changed."
        )
    for part in _chunks(ids):
        marks = ",".join("?" * len(part))
        for r in conn.execute(
            f"""
            SELECT DISTINCT x.import_file_id FROM (
                SELECT import_file_id, instrument_id FROM ledger_events
                UNION ALL SELECT import_file_id, instrument_id FROM statement_snapshots
            ) x JOIN import_files f ON f.id = x.import_file_id
            WHERE x.instrument_id IN ({marks}) AND f.status = 'committed'
            """,
            part,
        ):
            if int(r[0]) not in saved:
                raise IngestionError(_no_copy_message(conn, int(r[0]), shared_with=import_file_id))
    others = [
        _load_commit(conn, c)
        for c in commits
        if c["import_file_id"] != import_file_id and scope & touches[int(c["seq"])]
    ]
    actions = _load_actions(conn, ids)
    # A row with no origin was written before Chavanni kept where rows came from.
    for part in _chunks(ids):
        if conn.execute(
            "SELECT 1 FROM ledger_events WHERE origin IS NULL AND event_type != 'REVERSAL' "
            f"AND instrument_id IN ({','.join('?' * len(part))}) LIMIT 1",
            part,
        ).fetchone():
            raise IngestionError(
                "A row on one of this import's instruments was entered before Chavanni kept a "
                "copy of what you did, so this undo can't be done safely. Nothing was changed."
            )
    replay = _Replay(conn, import_file_id, ids, now)
    try:
        replay.run(others, actions)
        replay.account_list_files = {import_file_id} | {
            c["import_file_id"] for c in commits if c["import_file_id"] != import_file_id
            and scope & touches[int(c["seq"])]
        }
        reversed_count, restored = _apply_replay(conn, replay, ids, now)
        _save_answers(conn, replay.revised)
    finally:
        replay.db.close()
    conn.execute("DELETE FROM import_commits WHERE import_file_id = ?", (import_file_id,))
    conn.execute("DELETE FROM skipped_conflicts WHERE import_file_id = ?", (import_file_id,))
    conn.execute("DELETE FROM column_mappings WHERE import_file_id = ?", (import_file_id,))
    forget_saved(conn, commits_scope(import_file_id))
    conn.execute("UPDATE import_files SET status = 'reversed' WHERE id = ?", (import_file_id,))
    return ReverseImportResult(
        import_file_id=import_file_id,
        reversed_events=reversed_count,
        restored_events=restored,
        decisions=tuple(replay.decisions),
    )

