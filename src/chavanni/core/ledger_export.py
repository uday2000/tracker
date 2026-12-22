"""Importable ledger export and its importer (issue #33).

The export is one zip containing a manifest with a format version and CSV files for every table
whose rows make up the portfolio and its history. Column lists and spreadsheet-safe cell escaping
come from `core/export_format.py`, shared with the CSV importer. Importing the same file twice adds
nothing, and an import is only accepted into an empty database; every row is checked before the
single transaction that writes it, so a refused archive leaves nothing behind.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sqlite3
import threading
import zipfile
import zlib
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from chavanni.core.account_labels import account_label
from chavanni.core.clock import today_ist
from chavanni.core.db.connect import SCHEMA_VERSION, write_tx
from chavanni.core.export_format import (
    ARCHIVE_FILES,
    EVENT_COLUMNS,
    EXPORT_FORMAT_VERSION_TEXT,
    EXPORT_PARSER_VERSION,
    EXPORT_SOURCE_KIND,
    MANIFEST_COLUMNS,
    MANIFEST_FILE,
    TABLE_COLUMNS,
    detail_json_value,
    escape_csv_cell,
    scalar_text,
    unescape_csv_cell,
)
from chavanni.core.ingest.models import (
    DiffEvent,
    ImportPreview,
    ImportResult,
    IngestionError,
    ParsedAccount,
    ParsedEvent,
    ParsedInstrument,
    ParsedSnapshot,
)
from chavanni.core.ingest.parsers.chavanni_csv import ALLOWED_EVENT_TYPES, ALLOWED_KINDS
from chavanni.core.ledger.account_links import account_role_of_fields
from chavanni.core.ledger.corporate_actions import (
    MAX_RATIO_PART,
    MIN_RATIO_PART,
    instruments_same_stored_kind,
)
from chavanni.core.ledger.corporate_actions import SUPPORTED_KINDS as SUPPORTED_ACTION_KINDS
from chavanni.core.ledger.user_actions import (
    ACTION_KINDS,
    action_checksum,
    commit_checksum,
    content_checksum,
    record_checksum,
)
from chavanni.core.settings import ALLOWED_SETTING_KEYS, normalize_setting_value

MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
EXPORT_MARKER_PREFIX = "imported_ledger_export:"
_ARCHIVE_EVENT_TYPES = ALLOWED_EVENT_TYPES | {"REVERSAL"}
_ARCHIVE_INSTRUMENT_KINDS = ALLOWED_KINDS | {"benchmark"}

_TABLE_ORDER: dict[str, str] = {
    "pans": "pan",
    "accounts": "id",
    "account_links": "account_id, target_kind, instrument_id, id",
    "instruments": "id",
    "import_files": "id",
    "import_file_coverage": "import_file_id, account_id",
    "skipped_conflicts": "id",
    "column_mappings": "id",
    "statement_snapshots": "id",
    "statement_account_lists": "id",
    "prices": "instrument_id, as_of, source",
    "corporate_actions": "id",
    "instrument_links": "id",
    "scheme_classification": "instrument_id, effective_from",
    "nav_2018_01_31": "instrument_id",
    "mf_portfolio_holdings": "id",
    "dismissed_notes": "note_key",
    "app_settings": "key",
    "import_commits": "seq",
    "user_actions": "seq",
    "saved_records": "scope",
}

# DB table name -> (archive filename, DB columns). `ledger_events` is handled separately because
# its CSV also carries readable account/instrument columns for the shared importer list.
_TABLES: dict[str, tuple[str, tuple[str, ...]]] = {
    "pans": ("pans.csv", TABLE_COLUMNS["pans.csv"]),
    "accounts": ("accounts.csv", TABLE_COLUMNS["accounts.csv"]),
    "account_links": ("account_links.csv", TABLE_COLUMNS["account_links.csv"]),
    "instruments": ("instruments.csv", TABLE_COLUMNS["instruments.csv"]),
    "import_files": ("import_files.csv", TABLE_COLUMNS["import_files.csv"]),
    "import_file_coverage": (
        "import_file_coverage.csv",
        TABLE_COLUMNS["import_file_coverage.csv"],
    ),
    "skipped_conflicts": (
        "skipped_conflicts.csv",
        TABLE_COLUMNS["skipped_conflicts.csv"],
    ),
    "column_mappings": (
        "column_mappings.csv",
        TABLE_COLUMNS["column_mappings.csv"],
    ),
    "statement_snapshots": (
        "statement_snapshots.csv",
        TABLE_COLUMNS["statement_snapshots.csv"],
    ),
    "statement_account_lists": (
        "statement_account_lists.csv",
        TABLE_COLUMNS["statement_account_lists.csv"],
    ),
    "prices": ("prices.csv", TABLE_COLUMNS["prices.csv"]),
    "corporate_actions": ("corporate_actions.csv", TABLE_COLUMNS["corporate_actions.csv"]),
    "instrument_links": ("instrument_links.csv", TABLE_COLUMNS["instrument_links.csv"]),
    "scheme_classification": (
        "scheme_classification.csv",
        TABLE_COLUMNS["scheme_classification.csv"],
    ),
    "nav_2018_01_31": ("nav_2018_01_31.csv", TABLE_COLUMNS["nav_2018_01_31.csv"]),
    "mf_portfolio_holdings": (
        "mf_portfolio_holdings.csv",
        TABLE_COLUMNS["mf_portfolio_holdings.csv"],
    ),
    "dismissed_notes": ("dismissed_notes.csv", TABLE_COLUMNS["dismissed_notes.csv"]),
    "app_settings": ("app_settings.csv", TABLE_COLUMNS["app_settings.csv"]),
    "import_commits": ("import_commits.csv", TABLE_COLUMNS["import_commits.csv"]),
    "user_actions": ("user_actions.csv", TABLE_COLUMNS["user_actions.csv"]),
    "saved_records": ("saved_records.csv", TABLE_COLUMNS["saved_records.csv"]),
}
_DB_COLUMNS_EVENTS = (
    "id",
    "event_type",
    "account_id",
    "instrument_id",
    "trade_date",
    "settle_date",
    "quantity",
    "price",
    "amount",
    "fees",
    "currency",
    "related_event_id",
    "source_kind",
    "import_file_id",
    "dedup_key",
    "occurrence_index",
    "detail",
    "created_at",
    "origin",
)


@dataclass(slots=True)
class ExportArchive:
    format_version: int
    exported_at: str
    schema_version: str
    import_commits_seq: int
    user_actions_seq: int
    tables: dict[str, list[dict[str, Any]]]


_CSV_READ_LOCK = threading.Lock()
_ASCII_DECIMAL_RE = re.compile(r"^[+-]?(?:\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?$")
_SQLITE_INT_MIN = -(2**63)
_SQLITE_INT_MAX = 2**63 - 1


def export_marker_key(file_sha256: str) -> str:
    return f"{EXPORT_MARKER_PREFIX}{file_sha256}"


def _csv_text(columns: tuple[str, ...], rows: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([escape_csv_cell(row.get(c)) for c in columns])
    return buf.getvalue()


def _event_rows(conn: sqlite3.Connection, *, include_save_keys: bool = True) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT le.*, a.owner_pan AS pan, a.external_id AS account, a.kind AS account_kind,
               a.institution AS institution, i.kind AS inst_kind, i.isin AS isin,
               i.amfi_code AS amfi_code, i.exchange AS exchange, i.ticker AS ticker,
               i.name AS name, i.amc AS amc, i.metadata AS metadata
        FROM ledger_events le
        JOIN accounts a ON a.id = le.account_id
        JOIN instruments i ON i.id = le.instrument_id
        ORDER BY le.id ASC
        """
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        detail_text = str(r["detail"] or "{}")
        detail = detail_json_value(detail_text)
        wide: dict[str, Any] = {
            "format_version": EXPORT_FORMAT_VERSION_TEXT,
            "id": r["id"],
            "account_id": r["account_id"],
            "pan": r["pan"] or "",
            "account": r["account"] or "",
            "account_kind": r["account_kind"] or "",
            "institution": r["institution"] or "",
            "kind": r["inst_kind"] or "",
            "isin": r["isin"] or "",
            "amfi_code": r["amfi_code"] or "",
            "exchange": r["exchange"] or "",
            "ticker": r["ticker"] or "",
            "name": r["name"] or "",
            "instrument_id": r["instrument_id"],
            "related_event_id": r["related_event_id"],
            "event_type": r["event_type"],
            "trade_date": r["trade_date"],
            "settle_date": r["settle_date"],
            "quantity": r["quantity"],
            "price": r["price"],
            "amount": r["amount"],
            "fees": r["fees"],
            "currency": r["currency"],
            "source_kind": r["source_kind"],
            "import_file_id": r["import_file_id"],
            "dedup_key": r["dedup_key"],
            "occurrence_index": r["occurrence_index"],
            "detail_json": detail_text,
            "created_at": r["created_at"],
            "origin": r["origin"],
        }
        if not include_save_keys and any(
            key in detail for key in ("save_key", "save_fingerprint", "save_reply")
        ):
            wide["detail_json"] = json.dumps(
                {
                    k: v
                    for k, v in detail.items()
                    if k not in ("save_key", "save_fingerprint", "save_reply")
                },
                sort_keys=True,
            )
        for key in (
            "employee_amount",
            "employer_amount",
            "taxable_corpus",
            "cost_known",
            "acquired_known",
            "original_acq_date",
            "stt",
        ):
            wide[key] = scalar_text(detail[key]) if key in detail else ""
        out.append(wide)
    return out


def _sequence_high_water(conn: sqlite3.Connection, table: str) -> int:
    row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)).fetchone()
    seq_val = int(row[0]) if row is not None else 0
    present = int(conn.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {table}").fetchone()[0])
    return max(seq_val, present)


def export_ledger_archive(conn: sqlite3.Connection) -> bytes:
    """Build the complete importable ledger zip in memory and verify its own read-back."""
    manifest = _csv_text(
        MANIFEST_COLUMNS,
        [
            {
                "format_version": EXPORT_FORMAT_VERSION_TEXT,
                "exported_at": datetime.now(UTC).isoformat(),
                "schema_version": str(SCHEMA_VERSION),
                "import_commits_seq": str(_sequence_high_water(conn, "import_commits")),
                "user_actions_seq": str(_sequence_high_water(conn, "user_actions")),
            }
        ],
    )
    files: dict[str, str] = {MANIFEST_FILE: manifest}
    event_rows = _event_rows(conn)
    files["ledger_events.csv"] = _csv_text(EVENT_COLUMNS, event_rows)
    for table, (filename, columns) in _TABLES.items():
        if table == "app_settings":
            allowed = sorted(ALLOWED_SETTING_KEYS)
            placeholders = ",".join("?" for _ in allowed)
            rows = conn.execute(
                f"SELECT {', '.join(columns)} FROM app_settings "
                f"WHERE key IN ({placeholders}) ORDER BY {_TABLE_ORDER[table]}",
                allowed,
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {', '.join(columns)} FROM {table} ORDER BY {_TABLE_ORDER[table]}"
            ).fetchall()
        files[filename] = _csv_text(columns, [dict(r) for r in rows])

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in (MANIFEST_FILE, "ledger_events.csv", *[f for f, _ in _TABLES.values() if f not in ("ledger_events.csv",)]):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, files.get(name, ""))
    data = buf.getvalue()
    try:
        parse_ledger_export(data)
    except IngestionError as exc:
        raise RuntimeError(f"The exported ledger archive failed its read-back check: {exc}") from exc
    return data


def export_ledger_csv(conn: sqlite3.Connection, pan: str | None = None) -> str:
    """Events-only CSV download with the same shared columns and cell escaping as the archive."""
    rows = _event_rows(conn, include_save_keys=False)
    if pan is not None:
        rows = [r for r in rows if str(r["pan"]) == pan]
    reversed_ids = {
        int(r["related_event_id"])
        for r in rows
        if r["event_type"] == "REVERSAL" and r["related_event_id"] is not None
    }
    active = [
        r for r in rows if r["event_type"] != "REVERSAL" and int(r["id"]) not in reversed_ids
    ]
    # The download is a current-state event CSV; keep the same shared column list so the universal
    # CSV importer can read it back (including formula-escaped cells).
    return _csv_text(EVENT_COLUMNS, active)


def _opt(value: str) -> str | None:
    return value if value != "" else None


def _parse_archive_csv(
    zf: zipfile.ZipFile,
    filename: str,
    columns: tuple[str, ...],
) -> list[dict[str, str]]:
    if filename not in {i.filename for i in zf.infolist()}:
        raise IngestionError(f"The ledger archive is missing {filename}.")
    try:
        with zf.open(filename) as fh:
            raw = fh.read(MAX_UNCOMPRESSED_BYTES + 1)
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, OSError) as exc:
        raise IngestionError(
            f"The ledger archive is damaged and {filename} could not be read ({exc}). Nothing was saved."
        ) from exc
    if len(raw) > MAX_UNCOMPRESSED_BYTES:
        raise IngestionError(
            f"The ledger archive expands to more than {MAX_UNCOMPRESSED_BYTES // (1024 * 1024)} MB; "
            "it was refused. Nothing was saved."
        )
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise IngestionError(f"{filename} in the ledger archive is not valid UTF-8.") from exc
    out: list[dict[str, str]] = []
    # import_commits.content can be a whole statement in one cell; keep the limit bounded by
    # the archive's own unpacked size limit and restore it afterwards.
    with _CSV_READ_LOCK:
        old_limit = csv.field_size_limit()
        try:
            csv.field_size_limit(max(old_limit, MAX_UNCOMPRESSED_BYTES))
            reader = csv.reader(io.StringIO(text, newline=""))
            try:
                header = next(reader)
            except StopIteration as exc:
                raise IngestionError(f"{filename} has no column header row.") from exc
            except csv.Error as exc:
                raise IngestionError(
                    f"{filename} could not be read ({exc}). Nothing was saved."
                ) from exc
            if tuple(header) != columns:
                missing = [c for c in columns if c not in header]
                unknown = [c for c in header if c not in columns]
                parts = []
                if missing:
                    parts.append("missing column(s): " + ", ".join(missing))
                if unknown:
                    parts.append("unknown column(s): " + ", ".join(unknown))
                if not parts:
                    parts.append("the columns are in a different order")
                raise IngestionError(f"{filename} has the wrong columns ({'; '.join(parts)}).")
            try:
                for line_no, row in enumerate(reader, start=2):
                    if not row or not any(cell != "" for cell in row):
                        continue
                    if len(row) != len(columns):
                        raise IngestionError(
                            f"{filename} line {line_no}: expected {len(columns)} columns, got {len(row)}."
                        )
                    out.append(
                        {col: unescape_csv_cell(cell) for col, cell in zip(columns, row, strict=True)}
                    )
            except csv.Error as exc:
                raise IngestionError(
                    f"{filename} in the ledger archive could not be read ({exc}). Nothing was saved."
                ) from exc
            except (UnicodeError, OverflowError, MemoryError) as exc:
                raise IngestionError(
                    f"{filename} in the ledger archive could not be read ({exc}). Nothing was saved."
                ) from exc
        finally:
            csv.field_size_limit(old_limit)
    return out

def _need_int(file: str, line: int, col: str, value: str, *, nullable: bool = False) -> int | None:
    if value == "" and nullable:
        return None
    if not value.isascii() or not value.lstrip("+-").isdigit():
        raise IngestionError(f"{file} line {line}: {col} must be a whole number.")
    try:
        number = int(value)
    except ValueError as exc:
        raise IngestionError(f"{file} line {line}: {col} must be a whole number.") from exc
    if number < _SQLITE_INT_MIN or number > _SQLITE_INT_MAX:
        raise IngestionError(
            f"{file} line {line}: {col} is too large for the database (outside 64-bit range)."
        )
    return number


def _need_decimal(file: str, line: int, col: str, value: str, *, nullable: bool = False) -> str | None:
    if value == "" and nullable:
        return None
    if not value.isascii() or not _ASCII_DECIMAL_RE.match(value):
        raise IngestionError(f"{file} line {line}: {col} is not a decimal number.")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise IngestionError(f"{file} line {line}: {col} is not a decimal number.") from exc
    if not number.is_finite():
        raise IngestionError(f"{file} line {line}: {col} is not a finite number.")
    if abs(number) > Decimal("1000000000000000"):
        raise IngestionError(f"{file} line {line}: {col} is too large for the app.")
    return value


def _need_nonnegative_decimal(
    file: str, line: int, col: str, value: str, *, nullable: bool = False
) -> str | None:
    text = _need_decimal(file, line, col, value, nullable=nullable)
    if text is None:
        return None
    if Decimal(text) < 0:
        raise IngestionError(f"{file} line {line}: {col} cannot be negative.")
    return text


def _need_positive_decimal(
    file: str, line: int, col: str, value: str, *, nullable: bool = False
) -> str | None:
    text = _need_decimal(file, line, col, value, nullable=nullable)
    if text is None:
        return None
    if Decimal(text) <= 0:
        raise IngestionError(f"{file} line {line}: {col} must be greater than zero.")
    return text


def _need_date(file: str, line: int, col: str, value: str, *, nullable: bool = False) -> str | None:
    if value == "" and nullable:
        return None
    # Dates are stored and compared as text, so another valid form (20250131) would sort wrongly.
    try:
        exact = date.fromisoformat(value).isoformat() == value
    except ValueError:
        exact = False
    if not exact or date.fromisoformat(value) < date(1900, 1, 1):
        raise IngestionError(f"{file} line {line}: {col} must be a date written YYYY-MM-DD (1900 or later).")
    return value


def _need_month(file: str, line: int, value: str) -> str:
    try:
        exact = (
            bool(re.fullmatch(r"\d{4}-\d{2}", value))
            and date.fromisoformat(f"{value}-01").isoformat()[:7] == value
        )
    except ValueError:
        exact = False
    if not exact:
        raise IngestionError(f"{file} line {line}: month must be written YYYY-MM.")
    return value


def _need_timestamp(file: str, line: int, col: str, value: str, *, nullable: bool = False) -> str | None:
    if value == "" and nullable:
        return None
    if (
        not value
        or not value.isascii()
        or not re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}(?:$|[T ])", value)
    ):
        raise IngestionError(f"{file} line {line}: {col} must be an ISO date/time.")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise IngestionError(
            f"{file} line {line}: {col} must be an ISO date/time."
        ) from exc
    return value


def _need_json(file: str, line: int, col: str, value: str, *, kind: type | None = None) -> str:
    try:
        parsed = json.loads(value or "null")
    except json.JSONDecodeError as exc:
        raise IngestionError(f"{file} line {line}: {col} is not valid JSON.") from exc
    if kind is not None and not isinstance(parsed, kind):
        raise IngestionError(f"{file} line {line}: {col} has the wrong JSON shape.")
    return value


def _parse_manifest(zf: zipfile.ZipFile) -> tuple[int, str, str, int, int]:
    rows = _parse_archive_csv(zf, MANIFEST_FILE, MANIFEST_COLUMNS)
    if len(rows) != 1:
        raise IngestionError("The ledger archive manifest must contain exactly one row.")
    row = rows[0]
    version_text = row["format_version"]
    if version_text != EXPORT_FORMAT_VERSION_TEXT:
        raise IngestionError(
            f"Unknown ledger export format version '{version_text}'. This version of Chavanni "
            f"reads format version {EXPORT_FORMAT_VERSION_TEXT}."
        )
    schema_text = row["schema_version"]
    if not schema_text.isascii() or not schema_text.lstrip("-").isdigit():
        raise IngestionError(f"The ledger archive manifest has an invalid schema_version '{schema_text}'.")
    schema_version = int(schema_text)
    if schema_version > SCHEMA_VERSION:
        raise IngestionError(
            f"The ledger archive was written for schema version {schema_version}, which is newer "
            f"than this version of Chavanni supports ({SCHEMA_VERSION}). Nothing was saved."
        )
    if schema_version != SCHEMA_VERSION:
        raise IngestionError(
            f"The ledger archive was written for schema version {schema_version}; this version "
            f"reads schema version {SCHEMA_VERSION}. Export it again with this version. Nothing was saved."
        )
    commit_seq = _need_int(MANIFEST_FILE, 2, "import_commits_seq", row["import_commits_seq"])
    action_seq = _need_int(MANIFEST_FILE, 2, "user_actions_seq", row["user_actions_seq"])
    if commit_seq < 0 or action_seq < 0:
        raise IngestionError("The ledger archive manifest has a negative sequence number.")
    return int(version_text), row["exported_at"], schema_text, commit_seq, action_seq


def parse_ledger_export(raw_bytes: bytes) -> ExportArchive:
    """Validate and parse an export zip completely, before any database write."""
    if not raw_bytes:
        raise IngestionError("The ledger archive is empty.")
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise IngestionError(
            "The ledger archive is damaged or not a valid zip file. Nothing was saved."
        ) from exc
    with zf:
        infos = zf.infolist()
        names: set[str] = set()
        total = 0
        for info in infos:
            name = info.filename
            if (
                not name
                or "/" in name
                or "\\" in name
                or name in (".", "..", ".." + name)
                or Path(name).name != name
            ):
                raise IngestionError(
                    f"The ledger archive contains an unsafe entry name '{name}' and was refused."
                )
            if name not in ARCHIVE_FILES:
                raise IngestionError(
                    f"The ledger archive contains an unexpected entry '{name}' and was refused."
                )
            if name in names:
                raise IngestionError(f"The ledger archive contains duplicate entry '{name}'.")
            names.add(name)
            if info.flag_bits & 0x1:
                raise IngestionError(
                    f"The ledger archive entry '{name}' is password-protected; exports are plain zip files."
                )
            if info.file_size < 0 or info.file_size > MAX_UNCOMPRESSED_BYTES:
                raise IngestionError(
                    f"The ledger archive entry '{name}' is too large; it was refused. Nothing was saved."
                )
            total += info.file_size
            if total > MAX_UNCOMPRESSED_BYTES:
                raise IngestionError(
                    f"The ledger archive expands to more than {MAX_UNCOMPRESSED_BYTES // (1024 * 1024)} MB; "
                    "it was refused. Nothing was saved."
                )
        missing_files = sorted(ARCHIVE_FILES - names)
        if missing_files:
            raise IngestionError(
                "The ledger archive is missing file(s): "
                + ", ".join(missing_files)
                + ". It may be damaged or from another program."
            )
        try:
            version, exported_at, schema_version, commit_seq, action_seq = _parse_manifest(zf)
            tables: dict[str, list[dict[str, Any]]] = {}
            for table, (filename, columns) in _TABLES.items():
                raw_rows = _parse_archive_csv(zf, filename, columns)
                tables[table] = _convert_table(table, filename, raw_rows)
            event_source = _parse_archive_csv(zf, "ledger_events.csv", EVENT_COLUMNS)
            tables["ledger_events"] = _convert_events(event_source)
        except IngestionError:
            raise
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, OSError) as exc:
            raise IngestionError(
                f"The ledger archive is damaged and could not be read ({exc}). Nothing was saved."
            ) from exc
        except Exception as exc:  # noqa: BLE001 - every reading error must be a clear refusal
            raise IngestionError(
                f"The ledger archive could not be read ({type(exc).__name__}: {exc}). "
                "Nothing was saved."
            ) from exc
    _validate_archive_references(tables)
    _validate_archive_custom(tables)
    return ExportArchive(
        format_version=version,
        exported_at=exported_at,
        schema_version=schema_version,
        import_commits_seq=commit_seq,
        user_actions_seq=action_seq,
        tables=tables,
    )


def _convert_table(
    table: str, file: str, raw_rows: list[dict[str, str]]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for index, row in enumerate(raw_rows, start=2):
        def i(col: str, nullable: bool = False, _n: int = index, _row: dict[str, str] = row) -> int | None:
            return _need_int(file, _n, col, _row[col], nullable=nullable)

        def d(col: str, nullable: bool = False, _n: int = index, _row: dict[str, str] = row) -> str | None:
            return _need_date(file, _n, col, _row[col], nullable=nullable)

        def dec(col: str, nullable: bool = False, _n: int = index, _row: dict[str, str] = row) -> str | None:
            return _need_decimal(file, _n, col, _row[col], nullable=nullable)

        def nonneg(col: str, nullable: bool = False, _n: int = index, _row: dict[str, str] = row) -> str | None:
            return _need_nonnegative_decimal(file, _n, col, _row[col], nullable=nullable)

        def pos(col: str, nullable: bool = False, _n: int = index, _row: dict[str, str] = row) -> str | None:
            return _need_positive_decimal(file, _n, col, _row[col], nullable=nullable)

        if table == "pans":
            is_primary = i("is_primary")
            if is_primary not in (0, 1):
                raise IngestionError(f"{file} line {index}: is_primary must be 0 or 1.")
            rec = {
                "pan": row["pan"],
                "label": row["label"],
                "is_primary": is_primary,
                "created_at": _need_timestamp(file, index, "created_at", row["created_at"]),
                "pan_id": _opt(row["pan_id"]),
            }
        elif table == "accounts":
            rec = {
                "id": i("id"),
                "kind": row["kind"],
                "institution": row["institution"],
                "external_id": row["external_id"],
                "owner_pan": _opt(row["owner_pan"]),
                "holding_pattern": row["holding_pattern"],
                "owner_confirmed_at": _need_timestamp(file, index, "owner_confirmed_at", row["owner_confirmed_at"], nullable=True),
                "status": row["status"],
                "superseded_by": i("superseded_by", nullable=True),
                "created_at": _need_timestamp(file, index, "created_at", row["created_at"]),
            }
        elif table == "account_links":
            kind = str(row["target_kind"] or "")
            if kind not in ("demat", "folio", "separate"):
                raise IngestionError(
                    f"{file} line {index}: target_kind must be 'demat', 'folio' or 'separate'."
                )
            inst_id = i("instrument_id", nullable=True)
            holds_id = i("holds_in_account_id", nullable=True)
            if kind in ("folio", "separate") and inst_id is None:
                raise IngestionError(
                    f"{file} line {index}: a folio link or separate-units answer must name its mutual fund instrument."
                )
            if kind == "demat" and inst_id is not None:
                raise IngestionError(
                    f"{file} line {index}: a demat link must not name an instrument."
                )
            if kind == "separate" and holds_id is not None:
                raise IngestionError(
                    f"{file} line {index}: a separate-units answer must not name a fund folio account."
                )
            rec = {
                "id": i("id"),
                "account_id": i("account_id"),
                "target_kind": kind,
                "instrument_id": inst_id,
                "holds_in_account_id": holds_id,
                "created_at": _need_timestamp(file, index, "created_at", row["created_at"]),
            }
        elif table == "instruments":
            kind = row["kind"]
            if kind not in _ARCHIVE_INSTRUMENT_KINDS:
                raise IngestionError(
                    f"{file} line {index}: kind is an unknown instrument kind '{kind}'."
                )
            from chavanni.core.ingest.instrument_kind import kind_for_isin

            kind = kind_for_isin(kind, row["isin"])
            metadata = _need_json(file, index, "metadata", row["metadata"], kind=dict)
            rec = {
                "id": i("id"),
                "kind": kind,
                "isin": _opt(row["isin"]),
                "amfi_code": _opt(row["amfi_code"]),
                "ticker": _opt(row["ticker"]),
                "exchange": _opt(row["exchange"]),
                "name": row["name"],
                "amc": _opt(row["amc"]),
                "category": _opt(row["category"]),
                "sub_category": _opt(row["sub_category"]),
                "plan_type": _opt(row["plan_type"]),
                "option_type": _opt(row["option_type"]),
                "sector": _opt(row["sector"]),
                "market_cap": _opt(row["market_cap"]),
                "ter": dec("ter", nullable=True),
                "currency": row["currency"],
                "metadata": metadata,
            }
        elif table == "import_files":
            rec = {
                "id": i("id"),
                "sha256": row["sha256"],
                "filename": row["filename"],
                "parser_version": row["parser_version"],
                "source_kind": row["source_kind"],
                "imported_at": _need_timestamp(file, index, "imported_at", row["imported_at"]),
                "status": row["status"],
                "summary": _need_json(file, index, "summary", row["summary"], kind=dict),
            }
        elif table == "import_file_coverage":
            rec = {
                "import_file_id": i("import_file_id"),
                "account_id": i("account_id"),
                "coverage_start": d("coverage_start", nullable=True),
                "coverage_end": d("coverage_end", nullable=True),
            }
        elif table == "skipped_conflicts":
            rec = {
                "id": i("id"),
                "import_file_id": i("import_file_id"),
                "pan": row["pan"],
                "account_kind": row["account_kind"],
                "account_institution": row["account_institution"],
                "account_external_id": row["account_external_id"],
                "incoming_fingerprint": row["incoming_fingerprint"],
                "ledger_fingerprint": row["ledger_fingerprint"],
                "ledger_origin": _opt(row["ledger_origin"]),
                "created_at": _need_timestamp(file, index, "created_at", row["created_at"]),
            }
        elif table == "column_mappings":
            rec = {
                "id": i("id"),
                "import_file_id": i("import_file_id"),
                "file_kind": row["file_kind"],
                "signature": row["signature"],
                "mapping_json": _need_json(file, index, "mapping_json", row["mapping_json"], kind=dict),
                "created_at": _need_timestamp(file, index, "created_at", row["created_at"]),
            }
        elif table == "statement_snapshots":
            rec = {
                "id": i("id"),
                "import_file_id": i("import_file_id"),
                "account_id": i("account_id"),
                "instrument_id": i("instrument_id"),
                "as_of": d("as_of"),
                "reported_units": nonneg("reported_units"),
                "reported_value": nonneg("reported_value", nullable=True),
                "source_kind": row["source_kind"],
            }
        elif table == "statement_account_lists":
            complete = i("complete")
            if complete not in (0, 1):
                raise IngestionError(f"{file} line {index}: complete must be 0 or 1.")
            if row["source_kind"] not in ("cas_cdsl", "cas_nsdl"):
                raise IngestionError(
                    f"{file} line {index}: source_kind must be cas_cdsl or cas_nsdl."
                )
            rec = {
                "id": i("id"),
                "import_file_id": i("import_file_id"),
                "account_id": i("account_id"),
                "as_of": d("as_of"),
                "complete": complete,
                "source_kind": row["source_kind"],
            }
        elif table == "prices":
            rec = {
                "instrument_id": i("instrument_id"),
                "as_of": d("as_of"),
                "source": row["source"],
                "price": nonneg("price"),
                "prev_close": nonneg("prev_close", nullable=True),
                "currency": row["currency"],
            }
        elif table == "corporate_actions":
            action_kind = row["action_kind"]
            if action_kind not in SUPPORTED_ACTION_KINDS:
                raise IngestionError(
                    f"{file} line {index}: action_kind is unknown '{action_kind}'."
                )
            detail = _need_json(file, index, "detail", row["detail"], kind=dict)
            detail_obj = json.loads(detail or "{}")
            retained = detail_obj.get("retained_cost_pct")
            new_instrument_id = i("new_instrument_id", nullable=True)
            names_company = new_instrument_id is not None or any(
                detail_obj.get(key) not in (None, "")
                for key in ("new_instrument_id", "new_isin", "new_name")
            )
            if names_company and action_kind not in ("MERGER", "DEMERGER", "ISIN_CHANGE"):
                raise IngestionError(
                    f"{file} line {index}: a {action_kind} action must not name a new company."
                )
            if retained not in (None, "") and action_kind != "DEMERGER":
                raise IngestionError(
                    f"{file} line {index}: detail.retained_cost_pct applies to a DEMERGER only."
                )
            for part in ("ratio_num", "ratio_den"):
                if not MIN_RATIO_PART <= Decimal(pos(part)) <= MAX_RATIO_PART:
                    raise IngestionError(
                        f"{file} line {index}: {part} must be between {MIN_RATIO_PART} and "
                        f"{MAX_RATIO_PART}."
                    )
            if action_kind == "MERGER" and new_instrument_id is None:
                new_isin = detail_obj.get("new_isin")
                detail_instrument = detail_obj.get("new_instrument_id")
                if detail_instrument in (None, "") and new_isin in (None, ""):
                    raise IngestionError(
                        f"{file} line {index}: a MERGER action must name the new company."
                    )
            if action_kind == "DEMERGER" and retained in (None, "") and (
                new_instrument_id is not None or detail_obj.get("new_instrument_id")
            ):
                raise IngestionError(
                    f"{file} line {index}: a DEMERGER with a new company must give "
                    "detail.retained_cost_pct."
                )
            if retained not in (None, ""):
                try:
                    if isinstance(retained, bool):
                        raise InvalidOperation
                    pct = Decimal(str(retained))
                except InvalidOperation as exc:
                    raise IngestionError(
                        f"{file} line {index}: detail.retained_cost_pct must be a number "
                        "between 0 and 100."
                    ) from exc
                if not pct.is_finite() or pct < 0 or pct > 100:
                    raise IngestionError(
                        f"{file} line {index}: detail.retained_cost_pct must be between 0 and 100."
                    )
            rec = {
                "id": i("id"),
                "instrument_id": i("instrument_id"),
                "action_kind": action_kind,
                "ex_date": d("ex_date"),
                "record_date": d("record_date", nullable=True),
                "allotment_date": d("allotment_date", nullable=True),
                "ratio_num": pos("ratio_num"),
                "ratio_den": pos("ratio_den"),
                "detail": detail,
                "source": row["source"],
                "created_at": _need_timestamp(file, index, "created_at", row["created_at"]),
                "replaces_id": i("replaces_id", nullable=True),
                "retired_at": _need_timestamp(file, index, "retired_at", row["retired_at"], nullable=True),
                "retired_reason": _opt(row["retired_reason"]),
                "new_instrument_id": new_instrument_id,
            }
        elif table == "instrument_links":
            moved = _need_json(file, index, "moved_rows", row["moved_rows"] or "{}", kind=dict)
            if json.loads(moved or "{}"):
                raise IngestionError(
                    f"{file} line {index}: a link must not move rows; moved_rows must be empty."
                )
            old_isin = row["old_isin"].strip().upper()
            new_isin = row["new_isin"].strip().upper()
            if not old_isin or not new_isin or old_isin == new_isin:
                raise IngestionError(
                    f"{file} line {index}: a link must name two different old and new ISINs."
                )
            rec = {
                "id": i("id"),
                "old_instrument_id": i("old_instrument_id"),
                "new_instrument_id": i("new_instrument_id"),
                "action_id": i("action_id", nullable=True),
                "old_isin": old_isin,
                "new_isin": new_isin,
                "changed_on": d("changed_on"),
                "source": row["source"],
                "created_at": _need_timestamp(file, index, "created_at", row["created_at"]),
                "undone_at": _need_timestamp(file, index, "undone_at", row["undone_at"], nullable=True),
                "moved_rows": moved,
            }
        elif table == "scheme_classification":
            rec = {
                "instrument_id": i("instrument_id"),
                "effective_from": d("effective_from"),
                "effective_to": d("effective_to", nullable=True),
                "basis": row["basis"],
                "source": row["source"],
            }
        elif table == "nav_2018_01_31":
            rec = {
                "instrument_id": i("instrument_id"),
                "fmv": nonneg("fmv"),
                "source": row["source"],
            }
        elif table == "mf_portfolio_holdings":
            is_hedged = i("is_hedged")
            if is_hedged not in (0, 1):
                raise IngestionError(f"{file} line {index}: is_hedged must be 0 or 1.")
            rec = {
                "id": i("id"),
                "scheme_id": i("scheme_id"),
                "month": _need_month(file, index, row["month"]),
                "holding_isin": row["holding_isin"],
                "holding_name": row["holding_name"],
                "weight": dec("weight"),
                "asset_type": row["asset_type"],
                "sector": _opt(row["sector"]),
                "market_cap": _opt(row["market_cap"]),
                "is_hedged": is_hedged,
                "source": row["source"],
            }
        elif table == "dismissed_notes":
            rec = {
                "note_key": row["note_key"],
                "action": row["action"],
                "until_date": d("until_date", nullable=True),
                "updated_at": _need_timestamp(file, index, "updated_at", row["updated_at"]),
            }
        elif table == "app_settings":
            key = row["key"]
            if key not in ALLOWED_SETTING_KEYS:
                raise IngestionError(
                    f"{file} line {index}: unsupported setting key '{key}' in the archive."
                )
            try:
                clean_value = normalize_setting_value(key, row["value"])
            except ValueError as exc:
                raise IngestionError(f"{file} line {index}: {exc}") from exc
            rec = {
                "key": key,
                "value": clean_value,
                "updated_at": _need_timestamp(file, index, "updated_at", row["updated_at"]),
            }
        elif table == "import_commits":
            content = _need_json(file, index, "content", row["content"])
            if content_checksum(content) != row["content_sha"]:
                raise IngestionError(f"{file} line {index}: content_sha does not match content.")
            seq = i("seq")
            file_id = i("import_file_id")
            if commit_checksum(seq, file_id, row["instruments"], row["content_sha"]) != row["checksum"]:
                raise IngestionError(f"{file} line {index}: checksum does not match the row.")
            rec = {
                "seq": seq,
                "import_file_id": file_id,
                "instruments": row["instruments"],
                "content": content,
                "content_sha": row["content_sha"],
                "checksum": row["checksum"],
            }
        elif table == "user_actions":
            kind = row["kind"]
            if kind not in ACTION_KINDS:
                raise IngestionError(f"{file} line {index}: unknown user action kind '{kind}'.")
            content = _need_json(file, index, "content", row["content"])
            if content_checksum(content) != row["content_sha"]:
                raise IngestionError(f"{file} line {index}: content_sha does not match content.")
            seq = i("seq")
            after = i("after_commit")
            instrument_id = i("instrument_id", nullable=True)
            if kind == "link" and instrument_id is not None:
                raise IngestionError(
                    f"{file} line {index}: a link user action does not name an instrument."
                )
            if kind != "link" and instrument_id is None:
                raise IngestionError(
                    f"{file} line {index}: a user action must name an instrument."
                )
            if (
                action_checksum(seq, after, kind, instrument_id, row["content_sha"])
                != row["checksum"]
            ):
                raise IngestionError(f"{file} line {index}: checksum does not match the row.")
            rec = {
                "seq": seq,
                "after_commit": after,
                "kind": kind,
                "instrument_id": instrument_id,
                "content": content,
                "content_sha": row["content_sha"],
                "checksum": row["checksum"],
            }
        elif table == "saved_records":
            scope = row["scope"]
            n = i("n")
            last = i("last")
            if record_checksum("count", scope, n, last) != row["checksum"]:
                raise IngestionError(f"{file} line {index}: checksum does not match the row.")
            rec = {"scope": scope, "n": n, "last": last, "checksum": row["checksum"]}
        else:  # pragma: no cover - guarded by the table list
            raise IngestionError(f"Unsupported table {table}.")
        out.append(rec)
    return out


def _convert_events(rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    file = "ledger_events.csv"
    out: list[dict[str, Any]] = []
    for index, row in enumerate(rows, start=2):
        if row["format_version"] != EXPORT_FORMAT_VERSION_TEXT:
            raise IngestionError(
                f"{file} line {index}: unknown format version '{row['format_version']}'."
            )
        event_type = row["event_type"]
        if event_type not in _ARCHIVE_EVENT_TYPES:
            raise IngestionError(
                f"{file} line {index}: event_type is unknown '{event_type}'."
            )
        kind = row["kind"]
        if kind not in _ARCHIVE_INSTRUMENT_KINDS:
            raise IngestionError(
                f"{file} line {index}: kind is an unknown instrument kind '{kind}'."
            )
        detail_text = row["detail_json"] or "{}"
        _need_json(file, index, "detail_json", detail_text, kind=dict)
        detail_obj = json.loads(detail_text)
        acquired_on = detail_obj.get("original_acq_date")
        if acquired_on not in (None, ""):
            try:
                acquired_exact = (
                    isinstance(acquired_on, str)
                    and date.fromisoformat(acquired_on).isoformat() == acquired_on
                )
            except ValueError:
                acquired_exact = False
            if not acquired_exact:
                raise IngestionError(
                    f"{file} line {index}: detail_json.original_acq_date must be a date "
                    "written YYYY-MM-DD."
                )
        for key in (
            "stt",
            "employee_amount",
            "employer_amount",
            "taxable_corpus",
            "entered_for_units",
        ):
            raw_value = detail_obj.get(key)
            if raw_value in (None, ""):
                continue
            try:
                if isinstance(raw_value, bool):
                    raise InvalidOperation
                number = Decimal(str(raw_value))
            except InvalidOperation as exc:
                raise IngestionError(
                    f"{file} line {index}: detail_json.{key} must be a non-negative decimal number."
                ) from exc
            if not number.is_finite() or number < 0 or number > Decimal("1000000000000000"):
                raise IngestionError(
                    f"{file} line {index}: detail_json.{key} must be a non-negative decimal number."
                )
        _need_date(file, index, "original_acq_date", row["original_acq_date"], nullable=True)
        qty = _need_nonnegative_decimal(file, index, "quantity", row["quantity"])
        price = _need_nonnegative_decimal(file, index, "price", row["price"])
        amount = _need_nonnegative_decimal(file, index, "amount", row["amount"])
        fees = _need_decimal(file, index, "fees", row["fees"])
        rec = {
            "id": _need_int(file, index, "id", row["id"]),
            "event_type": event_type,
            "account_id": _need_int(file, index, "account_id", row["account_id"]),
            "instrument_id": _need_int(file, index, "instrument_id", row["instrument_id"]),
            "trade_date": _need_date(file, index, "trade_date", row["trade_date"]),
            "settle_date": _need_date(file, index, "settle_date", row["settle_date"], nullable=True),
            "quantity": qty,
            "price": price,
            "amount": amount,
            "fees": fees,
            "currency": row["currency"],
            "related_event_id": _need_int(
                file, index, "related_event_id", row["related_event_id"], nullable=True
            ),
            "source_kind": row["source_kind"],
            "import_file_id": _need_int(
                file, index, "import_file_id", row["import_file_id"], nullable=True
            ),
            "dedup_key": row["dedup_key"],
            "occurrence_index": _need_int(file, index, "occurrence_index", row["occurrence_index"]),
            "detail": detail_text,
            "created_at": _need_timestamp(file, index, "created_at", row["created_at"]),
            "origin": _opt(row["origin"]),
        }
        if rec["event_type"] == "REVERSAL" and rec["related_event_id"] is None:
            raise IngestionError(f"{file} line {index}: a REVERSAL row needs related_event_id.")
        out.append(rec)
    return out


def _validate_archive_custom(tables: dict[str, list[dict[str, Any]]]) -> None:
    """Custom assets are counted in units: refuse an archive row that is only an amount."""
    from chavanni.core.ledger.mutations import (
        custom_valuation_price,
        validate_custom_amount_present,
        validate_custom_event,
    )
    from chavanni.core.ledger.quality import (
        CUSTOM_VALUE_ORDER_KEY,
        STATEMENT_DETAIL_NUMBER_KEYS,
        validated_custom_value_order,
        validated_detail_number,
    )

    inst_kind = {int(r["id"]): str(r["kind"]) for r in tables["instruments"]}
    active_accounts = {
        int(r["id"])
        for r in tables["accounts"]
        if str(r.get("status") or "active") == "active"
        and r.get("superseded_by") in (None, "")
    }
    reversed_ids = {
        int(row["related_event_id"])
        for row in tables["ledger_events"]
        if str(row.get("event_type") or "") == "REVERSAL"
        and row.get("related_event_id") is not None
    }
    for row in tables["ledger_events"]:
        event_type = str(row.get("event_type") or "")
        if event_type == "REVERSAL" or int(row["id"]) in reversed_ids:
            continue
        if int(row["account_id"]) not in active_accounts:
            continue
        try:
            raw_detail = row.get("detail_json")
            if raw_detail is None:
                raw_detail = row.get("detail")
            try:
                detail_obj = json.loads(raw_detail or "{}")
            except (TypeError, ValueError) as exc:
                raise ValueError(f"detail_json is not valid JSON: {exc}") from exc
            if isinstance(detail_obj, dict):
                if CUSTOM_VALUE_ORDER_KEY in detail_obj:
                    validated_custom_value_order(detail_obj[CUSTOM_VALUE_ORDER_KEY])
                for key in STATEMENT_DETAIL_NUMBER_KEYS:
                    if key in detail_obj:
                        validated_detail_number(key, detail_obj[key])
        except (ValueError, ArithmeticError) as exc:
            raise IngestionError(
                f"ledger_events.csv: row #{row['id']} ({event_type}): {exc}"
            ) from exc
        if inst_kind.get(int(row["instrument_id"])) != "custom":
            if str(event_type).strip().upper() == "VALUATION" and inst_kind.get(
                int(row["instrument_id"])
            ) not in ("epf", "ppf"):
                raise IngestionError(
                    f"ledger_events.csv: row #{row['id']} ({event_type}): a valuation is only for "
                    "EPF, PPF and custom assets."
                )
            continue
        try:
            validate_custom_amount_present(
                event_type=event_type,
                instrument_kind="custom",
                amount_text=row.get("amount"),
            )
            qty = Decimal(str(row["quantity"]))
            amt = Decimal(str(row["amount"]))
            validate_custom_event(
                event_type=event_type,
                instrument_kind="custom",
                quantity=qty,
                amount=amt,
            )
            if str(event_type).strip().upper() == "VALUATION":
                expected = custom_valuation_price(amt, qty)
                stored = Decimal(str(row["price"]))
                if abs(stored - expected) > Decimal("0.00000001"):
                    raise ValueError(
                        "a VALUATION's price must equal its amount divided by its units. "
                        "Edit the amount, units or price so they agree."
                    )
        except (ValueError, ArithmeticError) as exc:
            raise IngestionError(
                f"ledger_events.csv: custom asset row #{row['id']} ({event_type}): {exc}"
            ) from exc




def _validate_archive_references(tables: dict[str, list[dict[str, Any]]]) -> None:
    pans = {r["pan"] for r in tables["pans"]}
    accounts = {r["id"] for r in tables["accounts"]}
    instruments = {r["id"] for r in tables["instruments"]}
    import_files = {r["id"] for r in tables["import_files"]}
    events = {r["id"] for r in tables["ledger_events"]}
    for acc in tables["accounts"]:
        if acc["owner_pan"] is not None and acc["owner_pan"] not in pans:
            raise IngestionError(
                "The ledger archive is damaged: an account names an unknown owner_pan."
            )
        if acc["superseded_by"] is not None and acc["superseded_by"] not in accounts:
            raise IngestionError(
                "The ledger archive is damaged: an account names an unknown superseded_by."
            )
    account_rows = {r["id"]: r for r in tables["accounts"]}
    instrument_rows = {r["id"]: r for r in tables["instruments"]}
    seen_links: set[int] = set()
    seen_fund_links: set[tuple[int, int]] = set()
    seen_link_ids: set[int] = set()
    for link in tables["account_links"]:
        link_id = link["id"]
        if link_id in seen_link_ids:
            raise IngestionError(
                "The ledger archive is damaged: an account link id is repeated."
            )
        seen_link_ids.add(link_id)
        broker = link["account_id"]
        target = link["holds_in_account_id"]
        kind = str(link.get("target_kind") or "demat")
        inst_id = link.get("instrument_id")
        if broker not in accounts:
            raise IngestionError(
                "The ledger archive is damaged: an account link names an unknown broker account."
            )
        if kind == "demat":
            if broker in seen_links:
                raise IngestionError(
                    "The ledger archive is damaged: a broker account has more than one link."
                )
            seen_links.add(broker)
        if kind in ("folio", "separate"):
            if target is None and kind == "folio":
                raise IngestionError(
                    "The ledger archive is damaged: a folio link must name a fund folio account."
                )
            if target is not None and kind == "separate":
                raise IngestionError(
                    "The ledger archive is damaged: a separate-units answer must not name a folio account."
                )
            if inst_id is None:
                raise IngestionError(
                    "The ledger archive is damaged: a folio link or separate-units answer must name its mutual fund instrument."
                )
            if (broker, inst_id) in seen_fund_links:
                raise IngestionError(
                    "The ledger archive is damaged: a broker account links the same fund twice (a folio or separate-units answer)."
                )
            seen_fund_links.add((broker, inst_id))
            if inst_id not in instruments or str(instrument_rows[inst_id]["kind"]) != "mutual_fund":
                raise IngestionError(
                    "The ledger archive is damaged: a folio link or separate-units answer must name a mutual fund instrument."
                )
        elif kind == "demat" and inst_id is not None:
            raise IngestionError(
                "The ledger archive is damaged: a demat link must not name an instrument."
            )
        elif kind != "demat":
            raise IngestionError(
                "The ledger archive is damaged: unknown account link kind."
            )
        b_row = account_rows[broker]
        if account_role_of_fields(b_row["kind"], b_row["institution"], b_row["external_id"]) != "broker":
            raise IngestionError(
                "The ledger archive is damaged: an account link must start at a broker account."
            )
        if b_row["status"] != "active" or b_row["superseded_by"] is not None:
            raise IngestionError(
                "The ledger archive is damaged: an account link names a superseded or inactive account."
            )
        if target is None:
            if kind == "folio":
                raise IngestionError(
                    "The ledger archive is damaged: a folio link must name a fund folio account."
                )
            if not b_row["owner_pan"]:
                raise IngestionError(
                    "The ledger archive is damaged: an account link must join accounts of the same holder."
                )
            continue
        if target not in accounts:
            raise IngestionError(
                "The ledger archive is damaged: an account link names an unknown demat or fund folio account."
            )
        d_row = account_rows[target]
        target_role = account_role_of_fields(
            d_row["kind"], d_row["institution"], d_row["external_id"]
        )
        if kind == "folio":
            if target_role not in ("numbered_folio", "unnumbered_folio"):
                raise IngestionError(
                    "The ledger archive is damaged: a fund folio link must point to a fund folio account."
                )
        elif target_role != "demat":
            raise IngestionError(
                "The ledger archive is damaged: an account link must point to a demat account."
            )
        if broker == target:
            raise IngestionError(
                "The ledger archive is damaged: an account link joins an account to itself."
            )
        if d_row["status"] != "active" or d_row["superseded_by"] is not None:
            raise IngestionError(
                "The ledger archive is damaged: an account link names a superseded or inactive account."
            )
        if not b_row["owner_pan"] or b_row["owner_pan"] != d_row["owner_pan"]:
            raise IngestionError(
                "The ledger archive is damaged: an account link must join accounts of the same holder."
            )
    for ev in tables["ledger_events"]:
        if ev["account_id"] not in accounts:
            raise IngestionError(
                "The ledger archive is damaged: a ledger event names an unknown account_id."
            )
        if ev["instrument_id"] not in instruments:
            raise IngestionError(
                "The ledger archive is damaged: a ledger event names an unknown instrument_id."
            )
        if ev["import_file_id"] is not None and ev["import_file_id"] not in import_files:
            raise IngestionError(
                "The ledger archive is damaged: a ledger event names an unknown import_file_id."
            )
        if ev["related_event_id"] is not None and ev["related_event_id"] not in events:
            raise IngestionError(
                "The ledger archive is damaged: a reversal names an unknown related_event_id."
            )
        raw_detail = ev.get("detail")
        try:
            detail_obj = (
                raw_detail
                if isinstance(raw_detail, dict)
                else json.loads(str(raw_detail or "{}"))
            )
        except (TypeError, ValueError):
            detail_obj = {}
        if isinstance(detail_obj, dict):
            for key in ("_row_index", "row_index"):
                if key in detail_obj:
                    val = detail_obj[key]
                    ok = False
                    if isinstance(val, int) and not isinstance(val, bool):
                        ok = 0 <= val <= 10_000_000
                    elif isinstance(val, str):
                        text = val.strip()
                        ok = (
                            bool(text)
                            and text.isascii()
                            and text.isdigit()
                            and len(text) <= 9
                            and int(text) <= 10_000_000
                        )
                    if not ok:
                        raise IngestionError(
                            "The ledger archive is damaged: a row index must be digits."
                        )
    for row in tables["skipped_conflicts"]:
        if row["import_file_id"] not in import_files:
            raise IngestionError(
                "The ledger archive is damaged: a skipped conflict names an unknown import_file_id."
            )
        if row["pan"] and row["pan"] not in pans:
            raise IngestionError(
                "The ledger archive is damaged: a skipped conflict names an unknown PAN."
            )
    for row in tables["column_mappings"]:
        if row["import_file_id"] not in import_files:
            raise IngestionError(
                "The ledger archive is damaged: a column mapping names an unknown import_file_id."
            )
        if row["file_kind"] not in ("csv", "excel"):
            raise IngestionError(
                "The ledger archive is damaged: a column mapping has an unknown file kind."
            )
    for snap in tables["statement_snapshots"]:
        if (
            snap["account_id"] not in accounts
            or snap["instrument_id"] not in instruments
            or snap["import_file_id"] not in import_files
        ):
            raise IngestionError(
                "The ledger archive is damaged: a statement snapshot names a missing row."
            )
    for row in tables["statement_account_lists"]:
        if row["account_id"] not in accounts or row["import_file_id"] not in import_files:
            raise IngestionError(
                "The ledger archive is damaged: a statement's account list names a missing row."
            )
    action_ids = {r["id"] for r in tables["corporate_actions"]}
    instrument_by_id = {r["id"]: r for r in tables["instruments"]}
    today = today_ist()
    linked: dict[int, set[int]] = defaultdict(set)  # also links undone since
    for row in tables["instrument_links"]:
        linked[row["old_instrument_id"]].add(row["new_instrument_id"])
        linked[row["new_instrument_id"]].add(row["old_instrument_id"])

    def linked_isins(instrument_id: int) -> set[str]:
        seen, todo = {instrument_id}, [instrument_id]
        while todo:
            more = linked.get(todo.pop(), set()) - seen
            seen |= more
            todo += more
        return {
            str(instrument_by_id[iid]["isin"] or "").strip().upper()
            for iid in seen
            if iid in instrument_by_id
        }

    for row in tables["corporate_actions"]:
        if row["instrument_id"] not in instruments:
            raise IngestionError(
                "The ledger archive is damaged: a corporate action names an unknown instrument."
            )
        a_kind = row["action_kind"]
        new_id = row["new_instrument_id"]
        try:
            ex_d = date.fromisoformat(str(row["ex_date"]))
        except ValueError as exc:
            raise IngestionError(
                "The ledger archive is damaged: a corporate action has a bad ex-date."
            ) from exc
        if ex_d > today:
            raise IngestionError(
                "The ledger archive is damaged: a corporate action has a future ex-date."
            )
        for date_field in ("record_date", "allotment_date"):
            raw_d = row.get(date_field)
            if raw_d in (None, ""):
                continue
            try:
                dd = date.fromisoformat(str(raw_d))
            except ValueError as exc:
                raise IngestionError(
                    f"The ledger archive is damaged: a corporate action has a bad {date_field}."
                ) from exc
            if dd > today + timedelta(days=30):
                raise IngestionError(
                    f"The ledger archive is damaged: a corporate action's {date_field} is in the future."
                )
        if a_kind in ("MERGER", "DEMERGER") and new_id is not None:
            if new_id not in instruments or new_id == row["instrument_id"]:
                raise IngestionError(
                    "The ledger archive is damaged: a merger/demerger names the same or an unknown new company."
                )
        if a_kind == "MERGER" and new_id is None:
            raise IngestionError(
                "The ledger archive is damaged: a merger must name the resulting company."
            )
        if a_kind == "ISIN_CHANGE" and (new_id is None or new_id not in instruments):
            raise IngestionError(
                "The ledger archive is damaged: an ISIN change must name the resulting instrument."
            )
        if a_kind == "ISIN_CHANGE" and new_id == row["instrument_id"]:
            raise IngestionError(
                "The ledger archive is damaged: an ISIN change cannot link an instrument to itself."
            )
        detail_obj = json.loads(row["detail"] or "{}")
        named_isin = str(detail_obj.get("new_isin") or "").strip().upper()
        if (
            a_kind == "DEMERGER"
            and new_id is None
            and (named_isin or detail_obj.get("new_instrument_id") not in (None, ""))
        ):
            raise IngestionError(
                "The ledger archive is damaged: a demerger names a new company in its detail only."
            )
        if a_kind == "MERGER" and new_id is None:
            raise IngestionError(
                "The ledger archive is damaged: a merger names a new company in its detail only."
            )
        if a_kind == "DEMERGER" and new_id is not None:
            retained = detail_obj.get("retained_cost_pct")
            if retained in (None, ""):
                raise IngestionError(
                    "The ledger archive is damaged: a demerger with a new company must give "
                    "detail.retained_cost_pct."
                )
        if (
            a_kind in ("MERGER", "DEMERGER")
            and new_id is not None
            and named_isin
            and named_isin not in linked_isins(new_id)
        ):
            raise IngestionError(
                "The ledger archive is damaged: a merger or demerger names a different company "
                "than its ISIN."
            )
        if a_kind == "ISIN_CHANGE":
            target_row = instrument_by_id.get(new_id)
            detail_isin = str(detail_obj.get("new_isin") or "").strip().upper()
            if target_row is not None:
                row_isin = str(target_row["isin"] or "").strip().upper()
                if detail_isin and detail_isin != row_isin:
                    raise IngestionError(
                        "The ledger archive is damaged: an ISIN change names a different target ISIN."
                    )
        if (
            a_kind in ("MERGER", "DEMERGER", "ISIN_CHANGE")
            and row["retired_at"] is None
        ):
            src_row = instrument_by_id.get(row["instrument_id"])
            tgt_row = instrument_by_id.get(new_id) if new_id is not None else None
            if src_row is not None and tgt_row is not None:
                # Only the stored kind is checked here: names and AMFI categories can change
                # after the action was accepted and saved, so the archive must not refuse it.
                if not instruments_same_stored_kind(src_row, tgt_row):
                    raise IngestionError(
                        "The ledger archive is damaged: a corporate action joins different kinds of instrument."
                    )
    # Links must match the forms: known different instruments of the same kind, no circles, no
    # branching from one old instrument and no link whose action is not an ISIN change.
    active_edges: dict[int, int] = {}
    active_link_actions: set[int] = set()
    for row in tables["instrument_links"]:
        old_id = row["old_instrument_id"]
        new_id = row["new_instrument_id"]
        if old_id not in instruments or new_id not in instruments or old_id == new_id:
            raise IngestionError(
                "The ledger archive is damaged: an instrument link names an unknown or the same instrument."
            )
        try:
            changed_on_d = date.fromisoformat(str(row["changed_on"]))
        except ValueError as exc:
            raise IngestionError(
                "The ledger archive is damaged: an instrument link has a bad changed_on date."
            ) from exc
        if changed_on_d > today:
            raise IngestionError(
                "The ledger archive is damaged: an instrument link date is in the future."
            )
        if row["undone_at"] is None and not instruments_same_stored_kind(
            instrument_by_id[old_id], instrument_by_id[new_id]
        ):
            raise IngestionError(
                "The ledger archive is damaged: an instrument link joins different kinds of instrument."
            )
        if row["undone_at"] is None and row["action_id"] is None:
            raise IngestionError(
                "The ledger archive is damaged: an active instrument link must name its ISIN change action."
            )
        if row["action_id"] is not None:
            if row["action_id"] not in action_ids:
                raise IngestionError(
                    "The ledger archive is damaged: an instrument link names an unknown action."
                )
            action_row = next(
                r for r in tables["corporate_actions"] if r["id"] == row["action_id"]
            )
            if action_row["action_kind"] != "ISIN_CHANGE":
                raise IngestionError(
                    "The ledger archive is damaged: an instrument link names a non-ISIN action."
                )
            if (
                action_row["instrument_id"] != old_id
                or action_row["new_instrument_id"] != new_id
            ):
                raise IngestionError(
                    "The ledger archive is damaged: an instrument link does not match its action."
                )
            try:
                action_ex = date.fromisoformat(str(action_row["ex_date"]))
            except (TypeError, ValueError) as exc:
                raise IngestionError(
                    "The ledger archive is damaged: a corporate action has a bad ex-date."
                ) from exc
            if changed_on_d != action_ex:
                raise IngestionError(
                    "The ledger archive is damaged: an instrument link date differs from its "
                    "ISIN change action's ex-date."
                )
            if row["undone_at"] is None:
                if action_row["retired_at"] is not None:
                    raise IngestionError(
                        "The ledger archive is damaged: an active instrument link names a deleted action."
                    )
                active_link_actions.add(int(row["action_id"]))
        old_row = instrument_by_id[old_id]
        new_row = instrument_by_id[new_id]
        if (
            str(old_row["isin"] or "").strip().upper() != row["old_isin"]
            or str(new_row["isin"] or "").strip().upper() != row["new_isin"]
        ):
            raise IngestionError(
                "The ledger archive is damaged: an instrument link names a different ISIN from "
                "its instruments."
            )
        if row["undone_at"] is None:
            if old_id in active_edges:
                raise IngestionError(
                    "The ledger archive is damaged: one instrument has two live links."
                )
            active_edges[old_id] = new_id
    for start in active_edges:
        seen: set[int] = set()
        cur = start
        while cur in active_edges:
            if cur in seen:
                raise IngestionError(
                    "The ledger archive is damaged: the ISIN links form a circle."
                )
            seen.add(cur)
            cur = active_edges[cur]
    for row in tables["corporate_actions"]:
        if (
            row["action_kind"] == "ISIN_CHANGE"
            and row["retired_at"] is None
            and int(row["id"]) not in active_link_actions
        ):
            raise IngestionError(
                "The ledger archive is damaged: an ISIN change has no active link."
            )

    def _link_root(iid: int) -> int:
        seen_local: set[int] = set()
        current = int(iid)
        while current in active_edges and current not in seen_local:
            seen_local.add(current)
            current = active_edges[current]
        return current

    # The forms also refuse a merger/demerger circle between companies, including through links.
    action_edges: dict[int, set[int]] = {}
    demerger_shares: dict[tuple[int, str], Decimal] = {}
    for row in tables["corporate_actions"]:
        if row["retired_at"] is not None:
            continue
        src_root = _link_root(int(row["instrument_id"]))
        if row["action_kind"] in ("MERGER", "DEMERGER") and row["new_instrument_id"] is not None:
            dst_root = _link_root(int(row["new_instrument_id"]))
            if src_root == dst_root:
                raise IngestionError(
                    "The ledger archive is damaged: the merger/demerger actions and links form a circle, and the app can't work this out yet. Nothing was saved."
                )
            action_edges.setdefault(src_root, set()).add(dst_root)
        if row["action_kind"] == "DEMERGER" and row["new_instrument_id"] is not None:
            try:
                detail = json.loads(row["detail"] or "{}")
                retained = Decimal(str(detail.get("retained_cost_pct")))
            except (InvalidOperation, ValueError):
                continue
            if retained.is_finite():
                key = (src_root, str(row["ex_date"]))
                demerger_shares[key] = demerger_shares.get(key, Decimal(0)) + (Decimal(100) - retained)
    for (_root_id, _ex_text), total_new in demerger_shares.items():
        if total_new > Decimal(100):
            raise IngestionError(
                "The ledger archive is damaged: demergers of one share on one day give away more than 100% of the cost."
            )
    for start in action_edges:
        stack = list(action_edges[start])
        seen2: set[int] = set()
        while stack:
            cur = stack.pop()
            if cur == start:
                raise IngestionError(
                    "The ledger archive is damaged: the merger/demerger actions form a circle, and the app can't work this out yet. Nothing was saved."
                )
            if cur in seen2:
                continue
            seen2.add(cur)
            stack.extend(action_edges.get(cur, ()))
    for row in tables["scheme_classification"]:
        if row["instrument_id"] not in instruments:
            raise IngestionError(
                "The ledger archive is damaged: a tax class override names an unknown instrument."
            )
    for row in tables["nav_2018_01_31"]:
        if row["instrument_id"] not in instruments:
            raise IngestionError(
                "The ledger archive is damaged: a 2018 FMV names an unknown instrument."
            )
    for row in tables["mf_portfolio_holdings"]:
        if row["scheme_id"] not in instruments:
            raise IngestionError(
                "The ledger archive is damaged: a portfolio row names an unknown scheme."
            )
    for row in tables["prices"]:
        if row["instrument_id"] not in instruments:
            raise IngestionError(
                "The ledger archive is damaged: a price names an unknown instrument."
            )


def build_export_preview(
    conn: sqlite3.Connection,
    archive: ExportArchive,
    raw_bytes: bytes,
    filename: str,
) -> ImportPreview:
    """An ImportPreview for a ledger archive, with rows ready for a single import commit."""
    sha = hashlib.sha256(raw_bytes).hexdigest()
    existing = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?", (export_marker_key(sha),)
    ).fetchone()
    already = existing is not None

    acc_by_id = {int(r["id"]): r for r in archive.tables["accounts"]}
    inst_by_id = {int(r["id"]): r for r in archive.tables["instruments"]}
    ledger_rows = archive.tables["ledger_events"]
    reversal_targets = {
        int(r["related_event_id"])
        for r in ledger_rows
        if r["event_type"] == "REVERSAL" and r["related_event_id"] is not None
    }
    active_rows = [
        r
        for r in ledger_rows
        if r["event_type"] != "REVERSAL" and int(r["id"]) not in reversal_targets
    ]
    diff_events: list[DiffEvent] = []
    for row_index, row in enumerate(active_rows):
        acc = acc_by_id[int(row["account_id"])]
        inst = inst_by_id[int(row["instrument_id"])]
        account_key = f"{acc['kind']}:{acc['institution']}:{acc['external_id']}:{acc['id']}"
        instrument_key = str(inst["isin"] or inst["ticker"] or inst["name"])
        detail = json.loads(row["detail"] or "{}")
        parsed_event = ParsedEvent(
            account_key=account_key,
            instrument_key=instrument_key,
            event_type=row["event_type"],
            trade_date=date.fromisoformat(row["trade_date"]),
            settle_date=date.fromisoformat(row["settle_date"]) if row["settle_date"] else None,
            quantity=Decimal(row["quantity"]),
            price=Decimal(row["price"]),
            amount=Decimal(row["amount"]),
            fees=Decimal(row["fees"]),
            currency=row["currency"],
            dedup_key=row["dedup_key"],
            occurrence_index=int(row["occurrence_index"]),
            detail=detail if isinstance(detail, dict) else {},
            description=str(detail.get("description", "")) if isinstance(detail, dict) else "",
        )
        diff_events.append(
            DiffEvent(
                status="new",
                reason="From ledger export archive",
                account_key=account_key,
                account_label=account_label(
                    acc["institution"], acc["external_id"], acc.get("kind")
                ),
                instrument_key=instrument_key,
                instrument_name=inst["name"],
                isin=inst["isin"],
                event_type=row["event_type"],
                trade_date=parsed_event.trade_date,
                quantity=parsed_event.quantity,
                price=parsed_event.price,
                amount=parsed_event.amount,
                fees=parsed_event.fees,
                dedup_key=parsed_event.dedup_key,
                occurrence_index=parsed_event.occurrence_index,
                event=parsed_event,
                row_index=row_index,
                conflicting_event_id=None,
            )
        )

    accounts = [
        ParsedAccount(
            account_key=f"{r['kind']}:{r['institution']}:{r['external_id']}:{r['id']}",
            kind=r["kind"],
            institution=r["institution"],
            external_id=r["external_id"],
            detected_pan=r["owner_pan"],
            holding_pattern=r["holding_pattern"],
        )
        for r in archive.tables["accounts"]
    ]
    instruments = {
        str(r["id"]): ParsedInstrument(
            instrument_key=str(r["isin"] or r["ticker"] or r["name"]),
            kind=r["kind"],
            isin=r["isin"],
            amfi_code=r["amfi_code"],
            ticker=r["ticker"],
            exchange=r["exchange"],
            name=r["name"],
            amc=r["amc"],
            category=r["category"],
            sub_category=r["sub_category"],
            plan_type=r["plan_type"],
            option_type=r["option_type"],
            currency=r["currency"],
            metadata=(
                json.loads(r["metadata"])
                if isinstance(r.get("metadata"), str) and r["metadata"].strip()
                else dict(r.get("metadata") or {})
            ),
        )
        for r in archive.tables["instruments"]
    }
    snapshots = [
        ParsedSnapshot(
            account_key=f"{acc_by_id[int(r['account_id'])]['kind']}:"
            f"{acc_by_id[int(r['account_id'])]['institution']}:"
            f"{acc_by_id[int(r['account_id'])]['external_id']}:{r['account_id']}",
            instrument_key=str(r["instrument_id"]),
            as_of=date.fromisoformat(r["as_of"]),
            reported_units=Decimal(r["reported_units"]),
            reported_value=Decimal(r["reported_value"]) if r["reported_value"] is not None else None,
        )
        for r in archive.tables["statement_snapshots"]
    ]
    counts = {table: len(rows) for table, rows in archive.tables.items()}
    warnings = [
        f"Chavanni ledger archive format v{archive.format_version}: "
        f"{len(active_rows)} current events, {counts['accounts']} accounts, "
        f"{counts['instruments']} instruments, {counts['corporate_actions']} corporate actions, "
        f"{counts['scheme_classification']} tax-class rows. It can only be imported into a "
        "database with no user-entered or imported data (feed-only instruments, prices, job runs "
        "and changed settings do not count). The archive's settings replace the current settings "
        "and any feed-only instruments and prices are cleared."
    ]
    return ImportPreview(
        file_sha256=sha,
        filename=filename,
        source_kind=EXPORT_SOURCE_KIND,
        parser_version=EXPORT_PARSER_VERSION,
        already_imported=already,
        existing_import_id=None,
        accounts=accounts,
        instruments=instruments,
        unconfirmed_accounts=[],
        diff_events=diff_events,
        snapshots=snapshots,
        warnings=warnings,
        settled_depository=[],
        depository_groups=[],
        export_archive=archive,
    )


_FEED_METADATA_KEYS = frozenset({"amfi_name"})


def _is_empty_database(conn: sqlite3.Connection) -> bool:
    """No user-entered or imported data; feed instruments/prices, jobs and settings do not count."""
    checks = (
        ("pans", ""),
        ("accounts", ""),
        ("account_links", ""),
        ("ledger_events", ""),
        ("statement_snapshots", ""),
        ("statement_account_lists", ""),
        ("corporate_actions", ""),
        ("instrument_links", ""),
        ("scheme_classification", "WHERE source = 'user'"),
        ("import_files", ""),
        ("import_file_coverage", ""),
        ("skipped_conflicts", ""),
        ("column_mappings", ""),
        ("dismissed_notes", ""),
        ("import_commits", ""),
        ("user_actions", ""),
        ("saved_records", ""),
        ("nav_2018_01_31", "WHERE source = 'user'"),
    )
    for table, where in checks:
        if conn.execute(f"SELECT 1 FROM {table} {where} LIMIT 1").fetchone() is not None:
            return False
    # `sync-nav` saves AMFI's name on every fund in its list. Any other detail was entered.
    for (raw,) in conn.execute(
        "SELECT DISTINCT metadata FROM instruments WHERE metadata NOT IN ('{}', '', 'null')"
    ):
        try:
            details = json.loads(raw)
        except ValueError:
            return False
        if not isinstance(details, dict) or details.keys() - _FEED_METADATA_KEYS:
            return False
    return True


def _insert_rows(
    conn: sqlite3.Connection, table: str, columns: tuple[str, ...], rows: list[dict[str, Any]]
) -> None:
    if not rows:
        return
    sql = (
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' for _ in columns)})"
    )
    conn.executemany(sql, [tuple(row[c] for c in columns) for row in rows])


def commit_ledger_export(
    conn: sqlite3.Connection,
    preview: ImportPreview,
    archive: ExportArchive,
) -> ImportResult:
    """Write a validated ledger archive into an empty database in one transaction."""
    marker = export_marker_key(preview.file_sha256)
    existing = conn.execute("SELECT value FROM app_settings WHERE key = ?", (marker,)).fetchone()
    if existing is not None or preview.already_imported:
        return ImportResult(
            import_file_id=0,
            file_sha256=preview.file_sha256,
            already_imported=True,
            inserted_events=0,
            skipped_duplicates=len(preview.diff_events),
            inserted_snapshots=0,
            warnings=preview.warnings,
        )
    now = datetime.now(UTC).isoformat()
    tables = archive.tables
    inserted_events = len(tables["ledger_events"])
    inserted_snapshots = len(tables["statement_snapshots"])
    try:
        with write_tx(conn):
            if not _is_empty_database(conn):
                raise IngestionError(
                    "This ledger archive can only be imported into a database that has no "
                    "user-entered or imported data (feed-only instruments, prices, job runs and "
                    "changed settings do not count). Nothing was saved."
                )
            # Settings from the archive win, and feed-only rows are cleared so the archive's ids fit.
            conn.execute("DELETE FROM prices")
            conn.execute("DELETE FROM nav_2018_01_31")
            conn.execute("DELETE FROM mf_portfolio_holdings")
            conn.execute("DELETE FROM price_feed_candidates")
            conn.execute("DELETE FROM scheme_classification")
            conn.execute("DELETE FROM instruments")
            conn.execute("DELETE FROM app_settings")
            _insert_rows(conn, "pans", TABLE_COLUMNS["pans.csv"], tables["pans"])
            accounts = [dict(r) for r in tables["accounts"]]
            for row in accounts:
                row["superseded_by"] = None
            _insert_rows(conn, "accounts", TABLE_COLUMNS["accounts.csv"], accounts)
            for row in tables["accounts"]:
                if row["superseded_by"] is not None:
                    conn.execute(
                        "UPDATE accounts SET superseded_by = ? WHERE id = ?",
                        (row["superseded_by"], row["id"]),
                    )
            instruments_rows = [dict(r) for r in tables["instruments"]]
            _insert_rows(conn, "instruments", TABLE_COLUMNS["instruments.csv"], instruments_rows)
            _insert_rows(
                conn,
                "account_links",
                TABLE_COLUMNS["account_links.csv"],
                tables["account_links"],
            )
            _insert_rows(conn, "import_files", TABLE_COLUMNS["import_files.csv"], tables["import_files"])
            _insert_rows(
                conn,
                "import_file_coverage",
                TABLE_COLUMNS["import_file_coverage.csv"],
                tables["import_file_coverage"],
            )
            _insert_rows(
                conn,
                "skipped_conflicts",
                TABLE_COLUMNS["skipped_conflicts.csv"],
                tables["skipped_conflicts"],
            )
            _insert_rows(
                conn,
                "column_mappings",
                TABLE_COLUMNS["column_mappings.csv"],
                tables["column_mappings"],
            )
            _insert_rows(conn, "ledger_events", _DB_COLUMNS_EVENTS, tables["ledger_events"])
            _insert_rows(
                conn,
                "statement_snapshots",
                TABLE_COLUMNS["statement_snapshots.csv"],
                tables["statement_snapshots"],
            )
            _insert_rows(
                conn,
                "statement_account_lists",
                TABLE_COLUMNS["statement_account_lists.csv"],
                tables["statement_account_lists"],
            )
            _insert_rows(conn, "prices", TABLE_COLUMNS["prices.csv"], tables["prices"])
            _insert_rows(
                conn,
                "corporate_actions",
                TABLE_COLUMNS["corporate_actions.csv"],
                tables["corporate_actions"],
            )
            _insert_rows(
                conn,
                "instrument_links",
                TABLE_COLUMNS["instrument_links.csv"],
                tables["instrument_links"],
            )
            _insert_rows(
                conn,
                "scheme_classification",
                TABLE_COLUMNS["scheme_classification.csv"],
                tables["scheme_classification"],
            )
            _insert_rows(
                conn,
                "nav_2018_01_31",
                TABLE_COLUMNS["nav_2018_01_31.csv"],
                tables["nav_2018_01_31"],
            )
            _insert_rows(
                conn,
                "mf_portfolio_holdings",
                TABLE_COLUMNS["mf_portfolio_holdings.csv"],
                tables["mf_portfolio_holdings"],
            )
            _insert_rows(
                conn,
                "dismissed_notes",
                TABLE_COLUMNS["dismissed_notes.csv"],
                tables["dismissed_notes"],
            )
            for row in tables["app_settings"]:
                conn.execute(
                    """
                    INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (row["key"], row["value"], row["updated_at"]),
                )
            _insert_rows(
                conn, "import_commits", TABLE_COLUMNS["import_commits.csv"], tables["import_commits"]
            )
            _insert_rows(
                conn, "user_actions", TABLE_COLUMNS["user_actions.csv"], tables["user_actions"]
            )
            _insert_rows(
                conn, "saved_records", TABLE_COLUMNS["saved_records.csv"], tables["saved_records"]
            )
            # Never reuse an import or action number, including numbers of rows since undone and
            # deleted (carried in the manifest by the exporter).
            for table, exported_high_water in (
                ("import_commits", archive.import_commits_seq),
                ("user_actions", archive.user_actions_seq),
            ):
                row = conn.execute(
                    f"SELECT COALESCE(MAX(seq), 0) FROM {table}"
                ).fetchone()
                max_present = int(row[0]) if row is not None else 0
                target_seq = max(max_present, int(exported_high_water))
                if target_seq <= 0:
                    continue
                seq_row = conn.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)
                ).fetchone()
                if seq_row is None:
                    conn.execute(
                        "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, target_seq)
                    )
                elif int(seq_row[0]) < target_seq:
                    conn.execute(
                        "UPDATE sqlite_sequence SET seq = ? WHERE name = ?", (target_seq, table)
                    )
            conn.execute(
                """
                INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (marker, str(archive.format_version), now),
            )
    except IngestionError:
        raise
    except sqlite3.IntegrityError as exc:
        raise IngestionError(
            f"The ledger archive is inconsistent and was refused ({exc}). Nothing was saved."
        ) from exc
    except sqlite3.DatabaseError as exc:
        raise IngestionError(
            f"The ledger archive could not be imported ({exc}). Nothing was saved."
        ) from exc
    except (ValueError, OverflowError) as exc:
        raise IngestionError(
            f"The ledger archive contains a value that cannot be stored ({exc}). Nothing was saved."
        ) from exc
    return ImportResult(
        import_file_id=0,
        file_sha256=preview.file_sha256,
        already_imported=False,
        inserted_events=inserted_events,
        skipped_duplicates=0,
        inserted_snapshots=inserted_snapshots,
        warnings=preview.warnings,
    )


def is_export_zip(raw_bytes: bytes, filename: str = "") -> bool:
    """True when the bytes look like the ledger export zip (not an xlsx or other zip)."""
    if not raw_bytes.startswith(b"PK\x03\x04"):
        return False
    if filename.lower().endswith(".xlsx"):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            names = set(zf.namelist())
        return MANIFEST_FILE in names and "ledger_events.csv" in names
    except (zipfile.BadZipFile, OSError, ValueError):
        return False


__all__ = [
    "EXPORT_MARKER_PREFIX",
    "MAX_UNCOMPRESSED_BYTES",
    "ExportArchive",
    "build_export_preview",
    "commit_ledger_export",
    "export_ledger_archive",
    "export_ledger_csv",
    "export_marker_key",
    "is_export_zip",
    "parse_ledger_export",
]
