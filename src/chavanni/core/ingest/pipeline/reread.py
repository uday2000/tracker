"""Read an imported file again: undo its import, then import the saved file (issue #37).

Preview does the undo inside a savepoint, runs the ordinary preview on that state and rolls back.
Commit does the undo and the ordinary import in one write transaction. The ledger therefore ends
up exactly as Undo followed by importing the saved file. Nothing here pairs old and new rows: the
saved PANs, linked accounts, conflict answers and depository answers are matched by account key
and row content and used as starting choices only.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from chavanni.core.account_labels import account_label
from chavanni.core.config import Config
from chavanni.core.db.connect import write_tx
from chavanni.core.ingest.conflicts import (
    GENERATED_DETAIL_KEYS,
    active_ledger_row,
    incoming_fingerprint,
    parsed_event_partners,
)
from chavanni.core.ingest.models import (
    ImportPreview,
    ImportResult,
    IngestionError,
    UndoDecision,
)
from chavanni.core.ingest.pipeline.commit import (
    _import_transaction,
    prepare_commit,
)
from chavanni.core.ingest.pipeline.common import VALID_QUESTION_ANSWERS
from chavanni.core.ingest.pipeline.preview import preview_import_with_auto_unlock
from chavanni.core.ingest.pipeline.undo import (
    _load_commit,
    reverse_import_in_transaction,
)
from chavanni.core.ledger.engine import load_ledger, replay_lots
from chavanni.core.ledger.quality import plain_units
from chavanni.core.rounding import without_noise
from chavanni.core.secrets import mask_pan

_FINGERPRINT_TABLES = (
    "pans",
    "accounts",
    "instruments",
    "ledger_events",
    "import_files",
    "import_commits",
    "user_actions",
    "saved_records",
    "skipped_conflicts",
    "column_mappings",
    "statement_snapshots",
    "statement_account_lists",
    "corporate_actions",
    "scheme_classification",
    "nav_2018_01_31",
    "mf_portfolio_holdings",
    "app_settings",
)


@dataclass(frozen=True, slots=True)
class LostEdit:
    kind: str  # edit | delete
    instrument: str
    account: str
    message: str


@dataclass(frozen=True, slots=True)
class HoldingChange:
    person: str
    account: str
    name: str
    units_before: Decimal
    units_after: Decimal


@dataclass(slots=True)
class RereadContext:
    import_file_id: int
    state_fingerprint: str
    confirmations: dict[str, str] = field(default_factory=dict)
    account_overrides: dict[str, int] = field(default_factory=dict)
    account_pins: dict[str, int] = field(default_factory=dict)
    pin_saved_confirmations: dict[str, str] = field(default_factory=dict)
    pin_detected_pans: dict[str, str] = field(default_factory=dict)
    conflict_resolutions: dict[int, str] = field(default_factory=dict)
    depository_answers: dict[str, str] = field(default_factory=dict)
    undo_decisions: tuple[UndoDecision, ...] = ()
    lost_edits: tuple[LostEdit, ...] = ()
    holding_changes: tuple[HoldingChange, ...] = ()
    nothing_changes: bool = True
    # Questions without an answer yet: the units after the re-read aren't known until then.
    unanswered: bool = False


@dataclass(frozen=True, slots=True)
class _LedgerView:
    units: dict[tuple[int, int], Decimal]
    events: dict[tuple[int, int], tuple[tuple[object, ...], ...]]
    # What the rows add up to: purchases still held, then purchases sold.
    lots: dict[tuple[int, int], tuple[tuple[object, ...], ...]]
    snapshots: tuple[tuple[object, ...], ...]
    account_lists: tuple[tuple[object, ...], ...]
    accounts: dict[int, tuple[str | None, str, str, str]]
    instruments: dict[int, str]
    pan_labels: dict[str, str]

    def semantic(self) -> tuple[object, ...]:
        return (
            tuple(sorted((k, v) for k, v in self.events.items())),
            tuple(sorted((k, v) for k, v in self.lots.items())),
            self.snapshots,
            self.account_lists,
            tuple(sorted(self.units.items())),
        )


def _fingerprint_rows(conn: sqlite3.Connection, table: str) -> list[tuple[object, ...]]:
    """The rows a person or an import writes; feed refresh noise is left out.

    Feed syncs write instrument catalogue/classification columns, unused catalogue rows, official
    31-Jan-2018 values, portfolio disclosure rows and feed-state settings. Those never change what
    a re-read of a saved statement means, so they are ignored here. Everything else (including a
    user's own metadata, FMV, class, settings and every imported ledger row) is compared.
    """
    if table == "instruments":
        rows = conn.execute(
            """
            SELECT i.id, i.kind, i.isin, i.exchange, i.name, i.currency, i.metadata
            FROM instruments i
            WHERE EXISTS (SELECT 1 FROM ledger_events le WHERE le.instrument_id = i.id)
               OR EXISTS (SELECT 1 FROM statement_snapshots ss WHERE ss.instrument_id = i.id)
               OR EXISTS (SELECT 1 FROM corporate_actions ca WHERE ca.instrument_id = i.id)
               OR EXISTS (SELECT 1 FROM scheme_classification sc WHERE sc.instrument_id = i.id)
               OR EXISTS (SELECT 1 FROM nav_2018_01_31 n WHERE n.instrument_id = i.id)
               OR EXISTS (SELECT 1 FROM user_actions ua WHERE ua.instrument_id = i.id)
               OR EXISTS (SELECT 1 FROM mf_portfolio_holdings m WHERE m.scheme_id = i.id)
            ORDER BY i.id
            """
        ).fetchall()
        out: list[tuple[object, ...]] = []
        for row in rows:
            meta = row["metadata"]
            try:
                parsed = json.loads(str(meta or "{}"))
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                parsed.pop("amfi_name", None)
                meta = json.dumps(parsed, sort_keys=True, separators=(",", ":"), default=str)
            out.append((row["id"], row["kind"], row["isin"], row["exchange"], row["name"], row["currency"], meta))
        return out
    if table == "nav_2018_01_31":
        return [
            tuple(r)
            for r in conn.execute(
                "SELECT * FROM nav_2018_01_31 WHERE source != 'casparser_isin' ORDER BY rowid"
            ).fetchall()
        ]
    if table == "mf_portfolio_holdings":
        return [
            tuple(r)
            for r in conn.execute(
                "SELECT * FROM mf_portfolio_holdings WHERE source != 'india_mf_info' ORDER BY rowid"
            ).fetchall()
        ]
    if table == "app_settings":
        return [
            tuple(r)
            for r in conn.execute(
                "SELECT * FROM app_settings WHERE key NOT LIKE 'feed_state_%' ORDER BY rowid"
            ).fetchall()
        ]
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()]


def state_fingerprint(conn: sqlite3.Connection) -> str:
    """Stable digest of the ledger data a re-read preview saw (any write since makes it stale)."""
    digest = hashlib.sha256()
    for table in _FINGERPRINT_TABLES:
        try:
            rows = _fingerprint_rows(conn, table)
        except sqlite3.Error:
            continue
        digest.update(table.encode())
        for row in rows:
            try:
                digest.update(json.dumps(tuple(row), default=str).encode())
            except (TypeError, ValueError):
                digest.update(repr(tuple(row)).encode())
            digest.update(b"\n")
    return digest.hexdigest()


def _event_sig(row: sqlite3.Row) -> tuple[object, ...]:
    try:
        detail = json.loads(str(row["detail"] or "{}"))
    except (json.JSONDecodeError, TypeError):
        detail = {}
    if isinstance(detail, dict):
        ignored = GENERATED_DETAIL_KEYS | {"edited_from_event_id"}
        detail = {k: v for k, v in detail.items() if k not in ignored}
    return (
        str(row["event_type"]),
        str(row["trade_date"]),
        str(row["settle_date"] or ""),
        plain_units(Decimal(str(row["quantity"]))),
        plain_units(Decimal(str(row["price"]))),
        plain_units(Decimal(str(row["amount"]))),
        plain_units(Decimal(str(row["fees"]))),
        str(row["currency"]),
        json.dumps(detail, sort_keys=True, separators=(",", ":"), default=str),
    )




def _exact(value: Decimal) -> str:
    return plain_units(without_noise(value))


def _ledger_view(conn: sqlite3.Connection) -> _LedgerView:
    ledger = load_ledger(conn)
    rep = replay_lots(ledger)
    events: dict[tuple[int, int], list[tuple[object, ...]]] = defaultdict(list)
    rows = conn.execute(
        """
        SELECT * FROM ledger_events le
        WHERE le.event_type != 'REVERSAL'
          AND NOT EXISTS (
              SELECT 1 FROM ledger_events rev
              WHERE rev.event_type = 'REVERSAL' AND rev.related_event_id = le.id
          )
        """
    ).fetchall()
    signed = [((int(row["account_id"]), int(row["instrument_id"])), _event_sig(row)) for row in rows]
    for key, sig in signed:
        events[key].append(sig)
    snapshots = tuple(
        sorted(
            (
                int(r["account_id"]),
                int(r["instrument_id"]),
                str(r["as_of"]),
                str(r["reported_units"]),
                str(r["reported_value"] or ""),
                str(r["source_kind"]),
            )
            for r in conn.execute("SELECT * FROM statement_snapshots")
        )
    )
    account_lists = tuple(
        sorted(
            (
                int(r["account_id"]),
                str(r["as_of"]),
                int(r["complete"]),
                str(r["source_kind"]),
            )
            for r in conn.execute("SELECT * FROM statement_account_lists")
        )
    )
    accounts = {
        int(r["id"]): (
            r["owner_pan"],
            str(r["kind"]),
            str(r["institution"] or ""),
            str(r["external_id"] or ""),
        )
        for r in conn.execute("SELECT id, owner_pan, kind, institution, external_id FROM accounts")
    }
    instruments = {
        int(r["id"]): str(r["name"])
        for r in conn.execute("SELECT id, name FROM instruments")
    }
    pan_labels = {
        str(r["pan"]): str(r["label"]) for r in conn.execute("SELECT pan, label FROM pans")
    }
    # Two equal rows can be paired with different partners, which no comparison of rows shows, so
    # compare the replay too: every lot and every sale with the purchase it used, one by one. Which
    # purchase went with which sale can change the taxable gain (the 31 Jan 2018 value, a split,
    # bonus stripping) while the totals of the day stay the same, so nothing is added up here.
    lots: dict[tuple[int, int], list[tuple[object, ...]]] = defaultdict(list)
    for lot in rep.open_lots:
        lots[(lot.account_id, lot.instrument_id)].append(
            (
                "held",
                str(lot.acq_date),
                "",
                plain_units(lot.remaining_units),
                _exact(lot.remaining_cost),
                _exact(lot.remaining_fees),
                lot.cost_known,
                lot.acquired_known,
            )
        )
    for sold in rep.closed_matches:
        lots[(sold.account_id, sold.instrument_id)].append(
            (
                "sold",
                str(sold.acq_date),
                str(sold.sell_date),
                plain_units(sold.units),
                _exact(sold.cost_amount),
                _exact(sold.allocated_acq_fees),
                _exact(sold.sale_amount),
                _exact(sold.allocated_sell_fees),
                _exact(sold.stt),
                sold.cost_known,
                sold.acquired_known,
                sold.sale_price_known,
            )
        )
    for spec in rep.speculative_matches:
        lots[(spec.account_id, spec.instrument_id)].append(
            (
                "speculative",
                str(spec.trade_date),
                "",
                plain_units(spec.units),
                _exact(spec.buy_amount),
                _exact(spec.buy_fees),
                _exact(spec.buy_stt),
                _exact(spec.sale_amount),
                _exact(spec.sale_fees),
                _exact(spec.sale_stt),
            )
        )
    return _LedgerView(
        units=dict(rep.units_by_acc_inst),
        lots={k: tuple(sorted(v)) for k, v in lots.items()},
        # Sorted: the ids of the rows, and so their order, change with every re-read.
        events={k: tuple(sorted(v)) for k, v in events.items()},
        snapshots=snapshots,
        account_lists=account_lists,
        accounts=accounts,
        instruments=instruments,
        pan_labels=pan_labels,
    )


def _account_instrument_text(
    conn: sqlite3.Connection, account_id: int, instrument_id: int
) -> tuple[str, str]:
    acc = conn.execute(
        "SELECT institution, external_id, kind FROM accounts WHERE id = ?", (account_id,)
    ).fetchone()
    inst = conn.execute("SELECT name FROM instruments WHERE id = ?", (instrument_id,)).fetchone()
    account = account_label(acc["institution"], acc["external_id"], acc["kind"]) if acc else f"account #{account_id}"
    instrument = str(inst["name"]) if inst else f"instrument #{instrument_id}"
    return instrument, account


def _edit_effects(conn: sqlite3.Connection) -> dict[int, LostEdit]:
    effects: dict[int, LostEdit] = {}
    for action in conn.execute(
        "SELECT seq, instrument_id FROM user_actions WHERE kind = 'edit' ORDER BY seq"
    ):
        seq = int(action["seq"])
        row = conn.execute(
            """
            SELECT * FROM ledger_events le WHERE le.origin = ? AND le.event_type != 'REVERSAL'
              AND NOT EXISTS (
                  SELECT 1 FROM ledger_events r
                  WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id
              )
            ORDER BY le.id DESC LIMIT 1
            """,
            (f"e{seq}",),
        ).fetchone()
        if row is None:
            continue
        instrument, account = _account_instrument_text(
            conn, int(row["account_id"]), int(row["instrument_id"])
        )
        message = (
            f"Your edit to {instrument} in {account} on {row['trade_date']} "
            f"(quantity {plain_units(Decimal(str(row['quantity'])))}) would be lost: "
            "the file will be imported as parsed again."
        )
        effects[seq] = LostEdit(kind="edit", instrument=instrument, account=account, message=message)
    return effects


def _deletions_at_risk(
    conn: sqlite3.Connection, before: _LedgerView, after: _LedgerView
) -> tuple[LostEdit, ...]:
    """Hand deletions in every instrument to which the re-read adds a row or changes the units.

    Which deleted row a row of the file "is" can't always be told (edits, conflicts answered
    another way, undone files, a parser that now reads the row differently). So nothing is
    matched: a deletion by hand, of a row or of the whole holding, can only be lost where the
    re-read adds something, and there it is listed.
    """
    changed = set(_rows(after) - _rows(before))
    risky = {instrument for _account, instrument, *_row in changed}
    risky |= {
        key[1]
        for key in before.units.keys() | after.units.keys()
        if before.units.get(key, Decimal("0")) != after.units.get(key, Decimal("0"))
    }
    found: dict[str, LostEdit] = {}
    for row in conn.execute(
        """
        SELECT le.* FROM ledger_events le
        JOIN ledger_events rev ON rev.related_event_id = le.id AND rev.event_type = 'REVERSAL'
        WHERE json_extract(rev.detail, '$.user_deleted') = 1
        ORDER BY le.id
        """
    ):
        if int(row["instrument_id"]) not in risky:
            continue
        instrument, account = _account_instrument_text(
            conn, int(row["account_id"]), int(row["instrument_id"])
        )
        message = (
            f"You deleted {instrument} in {account} on {row['trade_date']} "
            f"(quantity {plain_units(Decimal(str(row['quantity'])))}). "
            "Reading the file again can bring it back."
        )
        found[message] = LostEdit(
            kind="delete", instrument=instrument, account=account, message=message
        )
    return tuple(found.values())


def _rows(view: _LedgerView) -> Counter[tuple[object, ...]]:
    """The active rows without their details, which a newer parser can add to."""
    return Counter((*key, *row[:-2]) for key, rows in view.events.items() for row in rows)


def _holding_changes(before: _LedgerView, after: _LedgerView) -> tuple[HoldingChange, ...]:
    keys: set[tuple[int, int]] = set()
    for view in (before, after):
        keys |= view.units.keys() | view.events.keys() | view.lots.keys()
    changes: list[HoldingChange] = []
    for account_id, instrument_id in keys:
        units_before = before.units.get((account_id, instrument_id), Decimal("0"))
        units_after = after.units.get((account_id, instrument_id), Decimal("0"))
        if (
            units_before == units_after
            and before.events.get((account_id, instrument_id), ())
            == after.events.get((account_id, instrument_id), ())
            and before.lots.get((account_id, instrument_id), ())
            == after.lots.get((account_id, instrument_id), ())
        ):
            continue
        meta = after.accounts.get(account_id) or before.accounts.get(account_id)
        pan = meta[0] if meta else None
        if meta:
            account = account_label(meta[2], meta[3], meta[1])
        else:
            account = f"account #{account_id}"
        name = after.instruments.get(instrument_id) or before.instruments.get(
            instrument_id
        ) or f"instrument #{instrument_id}"
        labels = {**before.pan_labels, **after.pan_labels}
        if pan:
            label = labels.get(pan)
            person = f"{label} ({mask_pan(pan)})" if label else str(mask_pan(pan))
        else:
            person = "No PAN"
        changes.append(
            HoldingChange(
                person=person,
                account=account,
                name=name,
                units_before=units_before,
                units_after=units_after,
            )
        )
    changes.sort(key=lambda c: (c.person, c.account, c.name))
    return tuple(changes)


def _lost_edits(conn: sqlite3.Connection, before: Mapping[int, LostEdit]) -> tuple[LostEdit, ...]:
    after = _edit_effects(conn)
    return tuple(value for seq, value in sorted(before.items()) if seq not in after)


def _saved_commit_rows(conn: sqlite3.Connection, import_file_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT c.seq, c.import_file_id, c.instruments, c.content_sha
        FROM import_commits c JOIN import_files f ON f.id = c.import_file_id
        WHERE c.import_file_id = ? AND f.status = 'committed'
        ORDER BY c.seq
        """,
        (import_file_id,),
    ).fetchall()


def _match_saved_choices(
    conn: sqlite3.Connection,
    preview: ImportPreview,
    saved_conflicts: dict[tuple[str, str], tuple[str, str | None]],
    saved_answers: dict[str, str],
    saved_event_keys: set[tuple[str, str]],
) -> tuple[dict[int, str], dict[str, str]]:
    resolutions: dict[int, str] = {}
    preview_partners = parsed_event_partners([d.event for d in preview.diff_events])
    for diff in preview.diff_events:
        if diff.status != "conflict":
            continue
        key = (
            diff.event.account_key,
            incoming_fingerprint(diff.event, partner=preview_partners.get(id(diff.event))),
        )
        saved = saved_conflicts.get(key)
        if saved is None:
            continue
        action, partner_origin = saved
        origins = set()
        for event_id in diff.clashing_event_ids:
            row = active_ledger_row(conn, int(event_id))
            if row is not None and row["origin"] is not None:
                origins.add(str(row["origin"]))
        if partner_origin is not None and partner_origin not in origins:
            continue
        resolutions[diff.row_index] = action
    by_row = {d.row_index: d for d in preview.diff_events}
    answers: dict[str, str] = {}
    for group in preview.depository_groups:
        if group.question_kind is None:
            continue
        saved = saved_answers.get(group.group_key)
        if saved not in VALID_QUESTION_ANSWERS:
            continue
        rows = [by_row.get(idx) for idx in group.row_indices]
        if not rows or any(row is None for row in rows):
            continue
        if all(
            row is not None
            and (
                row.event.account_key,
                incoming_fingerprint(row.event, partner=preview_partners.get(id(row.event))),
            )
            in saved_event_keys
            for row in rows
        ):
            answers[group.group_key] = saved
    return resolutions, answers


def reread_import_preview(
    conn: sqlite3.Connection,
    config: Config,
    import_file_id: int,
    *,
    password: str | None = None,
    source_kind: str | None = None,
    pan_confirmations: Mapping[str, str] | None = None,
    account_overrides: Mapping[str, int] | None = None,
    conflict_resolutions: Mapping[int, str] | None = None,
    depository_answers: Mapping[str, str] | None = None,
    answer_key: Callable[[str], str] = str,
    use_saved_choices: bool = True,
) -> tuple[ImportPreview, bytes, RereadContext]:
    """Preview undo-then-import from the bytes saved in the imports folder (nothing is written).

    The units before and after hold for exactly these answers; `commit_reread_import` refuses
    answers that give other units. `answer_key` turns a group key into the key its answer has in
    `depository_answers` (the web app doesn't show group keys, since they contain a PAN).
    """
    if not -(1 << 63) <= int(import_file_id) <= (1 << 63) - 1:
        raise IngestionError("Import not found.")
    row = conn.execute(
        "SELECT id, sha256, filename, status FROM import_files WHERE id = ?",
        (import_file_id,),
    ).fetchone()
    if row is None:
        raise IngestionError(f"Import #{import_file_id} was not found.")
    saved_path = config.imports_dir / str(row["sha256"])
    if saved_path.is_symlink():
        raise IngestionError(
            f"The saved file for import #{import_file_id} ({row['filename']}) is a symbolic link; "
            "it was not read."
        )
    if not saved_path.is_file():
        raise IngestionError(
            f"The saved file for import #{import_file_id} ({row['filename']}) is no longer in the "
            "imports folder. Upload the file again to preview it."
        )
    raw_bytes = saved_path.read_bytes()
    if hashlib.sha256(raw_bytes).hexdigest() != str(row["sha256"]):
        raise IngestionError(
            f"The saved file for import #{import_file_id} ({row['filename']}) has changed since it "
            "was imported (its hash differs). Upload the file again to preview it."
        )

    fingerprint = state_fingerprint(conn)
    now = datetime.now(UTC).isoformat()
    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN IMMEDIATE")
    sp = "chavanni_reread_preview"
    conn.execute(f"SAVEPOINT {sp}")
    try:
        saved_commits = [
            _load_commit(conn, r) for r in _saved_commit_rows(conn, import_file_id)
        ]
        saved_confirmations: dict[str, str] = {}
        saved_overrides: dict[str, int] = {}
        saved_account_ids: dict[str, int] = {}
        saved_detected_pans: dict[str, str] = {}
        saved_conflicts: dict[tuple[str, str], tuple[str, str | None]] = {}
        saved_answers: dict[str, str] = {}
        saved_event_keys: set[tuple[str, str]] = set()
        for commit in saved_commits:
            for key, pack in commit.account_ids.items():
                # A second holder's copy of a joint statement added no rows: match it afresh.
                if str(key) not in commit.joint_copies:
                    saved_account_ids[str(key)] = int(pack)
            for acc in commit.statement.accounts:
                if acc.detected_pan:
                    saved_detected_pans[str(acc.account_key)] = acc.detected_pan.strip().upper()
            for key, pan in commit.confirmations.items():
                saved_confirmations[str(key)] = str(pan).strip().upper()
            active_ids = {
                int(r[0])
                for r in conn.execute("SELECT id FROM accounts WHERE status = 'active'")
            }
            for key, target in commit.account_overrides.items():
                if int(target) in active_ids:
                    saved_overrides[str(key)] = int(target)
            saved_answers.update(
                {
                    str(k): str(v)
                    for k, v in commit.answers.items()
                    if str(v) in VALID_QUESTION_ANSWERS
                }
            )
            saved_partners = parsed_event_partners(list(commit.statement.events))
            for idx, ev in enumerate(commit.statement.events):
                event_key = (
                    ev.account_key,
                    incoming_fingerprint(ev, partner=saved_partners.get(id(ev))),
                )
                saved_event_keys.add(event_key)
                act = commit.resolutions.get(str(idx))
                if act in ("skip", "keep_both", "replace_existing"):
                    saved_conflicts[event_key] = (
                        act,
                        commit.partners.get(str(idx)),
                    )

        saved_mapping: dict[str, object] | None = None
        for commit in saved_commits:
            if commit.mapping:
                saved_mapping = dict(commit.mapping)

        active_rows = {
            int(r["id"]): r
            for r in conn.execute(
                "SELECT id, owner_pan, status, kind, institution, external_id "
                "FROM accounts WHERE status = 'active'"
            )
        }
        user_confirmations = {
            str(k): str(v).strip().upper()
            for k, v in (pan_confirmations or {}).items()
            if str(v).strip()
        }
        user_overrides = {
            str(k): int(v) for k, v in (account_overrides or {}).items() if v is not None
        }
        account_pins: dict[str, int] = {}
        for key, target in saved_account_ids.items():
            pin_row = active_rows.get(int(target))
            if pin_row is None:
                continue
            owner = str(pin_row["owner_pan"]).strip().upper() if pin_row["owner_pan"] else None
            saved_choice = saved_confirmations.get(key)
            detected = saved_detected_pans.get(key)
            explicit_choice = user_confirmations.get(key)
            explicit_override = user_overrides.get(key)
            new_choice = False
            if explicit_override is not None and int(explicit_override) != int(target):
                new_choice = True
            if explicit_choice:
                if owner:
                    if explicit_choice != owner:
                        new_choice = True
                else:
                    allowed = {
                        x
                        for x in (
                            (saved_choice or "").upper(),
                            (detected or "").upper(),
                        )
                        if x
                    }
                    if allowed and explicit_choice not in allowed:
                        new_choice = True
            if new_choice:
                continue
            account_pins[key] = int(target)

        merged_confirmations = dict(saved_confirmations) if use_saved_choices else {}
        for key, value in user_confirmations.items():
            merged_confirmations[key] = value
        for key in account_pins:
            owner = str(active_rows[account_pins[key]]["owner_pan"] or "").strip().upper()
            if owner:
                merged_confirmations[key] = owner
        merged_overrides = dict(saved_overrides) if use_saved_choices else {}
        for key, value in user_overrides.items():
            merged_overrides[key] = value

        before_view = _ledger_view(conn)
        before_edit = _edit_effects(conn)
        undo_result = reverse_import_in_transaction(conn, import_file_id, now=now)

        preview = preview_import_with_auto_unlock(
            conn,
            config,
            raw_bytes,
            str(row["filename"]),
            password=password,
            source_kind=source_kind,
            force_reparse=False,
            pan_confirmations=merged_confirmations or None,
            account_overrides=merged_overrides or None,
            mapping=saved_mapping,
            account_pins=account_pins or None,
        )
        account_keys = {acc.account_key for acc in preview.accounts}
        matched_confirmations = {
            k: v for k, v in merged_confirmations.items() if k in account_keys
        }
        matched_overrides = {k: v for k, v in merged_overrides.items() if k in account_keys}
        matched_pins = {k: v for k, v in account_pins.items() if k in account_keys}
        preview.account_overrides = dict(matched_overrides)
        preview.account_pins = dict(matched_pins)
        starting_resolutions, starting_answers = _match_saved_choices(
            conn, preview, saved_conflicts, saved_answers, saved_event_keys
        )
        conflict_rows = {d.row_index for d in preview.diff_events if d.status == "conflict"}
        for idx, action in (conflict_resolutions or {}).items():
            if int(idx) in conflict_rows and action in ("skip", "keep_both", "replace_existing"):
                starting_resolutions[int(idx)] = action
        question_keys = {
            g.group_key for g in preview.depository_groups if g.question_kind is not None
        }
        for key in question_keys:
            action = (depository_answers or {}).get(answer_key(key))
            if action in VALID_QUESTION_ANSWERS:
                starting_answers[key] = action
        unanswered = not question_keys <= starting_answers.keys()

        # Simulate the ordinary import inside a nested savepoint to know the after state and
        # whether a hand edit or delete would be lost; then roll it back too.
        sim_sp = "chavanni_reread_sim"
        conn.execute(f"SAVEPOINT {sim_sp}")
        try:
            sim_answers = {
                key: starting_answers.get(key, "add") for key in question_keys
            }
            if not preview.already_imported:
                _import_transaction(
                    conn,
                    preview,
                    now=now,
                    pan_confirmations=matched_confirmations,
                    include_conflicts=False,
                    resolutions=dict(starting_resolutions),
                    group_answers=sim_answers,
                    account_overrides=matched_overrides,
                    account_pins=matched_pins,
                    force_reparse=False,
                    record=True,
                )
            after_view = _ledger_view(conn)
            lost_edits = _lost_edits(conn, before_edit) + _deletions_at_risk(
                conn, before_view, after_view
            )
            holding_changes = _holding_changes(before_view, after_view)
            nothing_changes = before_view.semantic() == after_view.semantic()
        except BaseException:
            conn.execute(f"ROLLBACK TO {sim_sp}")
            conn.execute(f"RELEASE {sim_sp}")
            raise
        else:
            conn.execute(f"ROLLBACK TO {sim_sp}")
            conn.execute(f"RELEASE {sim_sp}")

        context = RereadContext(
            import_file_id=import_file_id,
            state_fingerprint=fingerprint,
            confirmations=matched_confirmations,
            account_overrides=matched_overrides,
            account_pins=matched_pins,
            pin_saved_confirmations={
                k: saved_confirmations.get(k, "") for k in matched_pins
            },
            pin_detected_pans={
                k: saved_detected_pans.get(k, "") for k in matched_pins
            },
            conflict_resolutions=starting_resolutions,
            depository_answers=starting_answers,
            undo_decisions=tuple(undo_result.decisions),
            lost_edits=lost_edits,
            holding_changes=holding_changes,
            nothing_changes=nothing_changes,
            unanswered=unanswered,
        )
    except BaseException:
        conn.execute(f"ROLLBACK TO {sp}")
        conn.execute(f"RELEASE {sp}")
        if started:
            conn.execute("ROLLBACK")
        raise
    else:
        conn.execute(f"ROLLBACK TO {sp}")
        conn.execute(f"RELEASE {sp}")
        if started:
            conn.execute("ROLLBACK")
    return preview, raw_bytes, context


def commit_reread_import(
    conn: sqlite3.Connection,
    config: Config,
    preview: ImportPreview,
    raw_bytes: bytes,
    context: RereadContext,
    *,
    pan_confirmations: Mapping[str, str] | None = None,
    include_conflicts: bool = False,
    conflict_resolutions: Mapping[int, str] | None = None,
    depository_answers: Mapping[str, str] | None = None,
    account_overrides: Mapping[str, int] | None = None,
    confirm_lost_edits: bool = False,
) -> ImportResult:
    """Undo the import and commit the saved file again in one write transaction."""
    merged_confirmations = dict(context.confirmations)
    for key, value in (pan_confirmations or {}).items():
        if str(value).strip():
            merged_confirmations[str(key)] = str(value).strip().upper()
    merged_resolutions = dict(context.conflict_resolutions)
    for idx, action in (conflict_resolutions or {}).items():
        merged_resolutions[int(idx)] = str(action).strip().lower()
    merged_answers = dict(context.depository_answers)
    for key, action in (depository_answers or {}).items():
        merged_answers[str(key)] = str(action).strip().lower()
    if account_overrides:
        effective_overrides = dict(account_overrides)
    else:
        effective_overrides = dict(context.account_overrides)
    body_confirmations = {
        str(k): str(v).strip().upper()
        for k, v in (pan_confirmations or {}).items()
        if str(v).strip()
    }
    body_overrides = {
        str(k): int(v) for k, v in (account_overrides or {}).items() if v is not None
    }
    effective_pins: dict[str, int] = {}
    for key, target in context.account_pins.items():
        if key in body_overrides and int(body_overrides[key]) != int(target):
            continue
        row = conn.execute(
            "SELECT owner_pan, status FROM accounts WHERE id = ?", (int(target),)
        ).fetchone()
        if row is None or row["status"] != "active":
            continue
        owner = str(row["owner_pan"]).strip().upper() if row["owner_pan"] else None
        explicit = body_confirmations.get(key)
        if explicit:
            if owner:
                if explicit != owner:
                    continue
            else:
                allowed = {
                    x
                    for x in (
                        (context.confirmations.get(key) or "").upper(),
                        (context.pin_saved_confirmations.get(key) or "").upper(),
                        (context.pin_detected_pans.get(key) or "").upper(),
                    )
                    if x
                }
                if allowed and explicit not in allowed:
                    continue
        effective_pins[key] = int(target)

    resolutions, group_answers, overrides, confirmations = prepare_commit(
        conn,
        preview,
        pan_confirmations=merged_confirmations,
        include_conflicts=include_conflicts,
        conflict_resolutions=merged_resolutions,
        depository_answers=merged_answers,
        account_overrides=effective_overrides,
    )

    now = datetime.now(UTC).isoformat()
    with write_tx(conn):
        if state_fingerprint(conn) != context.state_fingerprint:
            raise IngestionError(
                "Commit refused: the ledger changed since this preview. Preview the file again."
            )
        before_view = _ledger_view(conn)
        before_edit = _edit_effects(conn)
        reverse_import_in_transaction(conn, context.import_file_id, now=now)
        outcome = _import_transaction(
            conn,
            preview,
            now=now,
            pan_confirmations=confirmations,
            include_conflicts=include_conflicts,
            resolutions=resolutions,
            group_answers=group_answers,
            account_overrides=overrides,
            account_pins=effective_pins,
            force_reparse=False,
        )
        after_view = _ledger_view(conn)
        if _holding_changes(before_view, after_view) != context.holding_changes:
            raise IngestionError(
                "Commit refused: with these answers the units would differ from the preview. "
                "Preview the file again with the same answers."
            )
        lost = _lost_edits(conn, before_edit) + _deletions_at_risk(conn, before_view, after_view)
        if lost and not confirm_lost_edits:
            points = " ".join(edit.message for edit in lost)
            raise IngestionError(
                f"This re-read would lose changes you made by hand. {points} "
                "Tick to confirm that these changes will be lost."
            )

    from chavanni.core.data_mode import guard_sample_write

    config.ensure_dirs()
    raw_dest = guard_sample_write(config, config.imports_dir / preview.file_sha256)
    if not raw_dest.exists():
        raw_dest.write_bytes(raw_bytes)
    return outcome.result


__all__ = [
    "HoldingChange",
    "LostEdit",
    "RereadContext",
    "commit_reread_import",
    "reread_import_preview",
    "state_fingerprint",
]
