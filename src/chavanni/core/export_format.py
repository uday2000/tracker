"""Shared format definition for the importable ledger export (issue #33).

Both the exporter (`core/ledger_export.py`) and the importers (`core/ingest/parsers/chavanni_csv.py`
and the archive importer) use the column lists and escaping rules here, so an export column can
never be written with one name and read with another.
"""

from __future__ import annotations

import json
import re

EXPORT_FORMAT_VERSION = 1
EXPORT_FORMAT_VERSION_TEXT = str(EXPORT_FORMAT_VERSION)
EXPORT_PARSER_VERSION = f"chavanni-export-v{EXPORT_FORMAT_VERSION}"
EXPORT_SOURCE_KIND = "chavanni_export"

MANIFEST_FILE = "manifest.csv"
MANIFEST_COLUMNS = (
    "format_version",
    "exported_at",
    "schema_version",
    "import_commits_seq",
    "user_actions_seq",
)

# The one shared event column list used by both the CSV download and `ledger_events.csv` in the
# zip archive. Names follow the universal Chavanni CSV parser (`pan`, `account`, `name`, ...),
# unlike the old ad-hoc export that wrote `owner_pan` and `instrument`.
EVENT_COLUMNS = (
    "format_version",
    "id",
    "account_id",
    "pan",
    "account",
    "account_kind",
    "institution",
    "kind",
    "isin",
    "amfi_code",
    "exchange",
    "ticker",
    "name",
    "instrument_id",
    "related_event_id",
    "event_type",
    "trade_date",
    "settle_date",
    "quantity",
    "price",
    "amount",
    "fees",
    "currency",
    "source_kind",
    "import_file_id",
    "dedup_key",
    "occurrence_index",
    "employee_amount",
    "employer_amount",
    "voluntary_amount",
    "taxable_corpus",
    "scheme_code",
    "pension_fund_manager",
    "asset_class",
    "nps_tier",
    "nps_charge",
    "nps_scheme_change",
    "change_id",
    "cost_known",
    "acquired_known",
    "original_acq_date",
    "stt",
    "detail_json",
    "created_at",
    "origin",
)

# Columns exported for every other table in the zip archive, in one place for writer and reader.
TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "pans.csv": ("pan", "label", "is_primary", "created_at", "pan_id"),
    "accounts.csv": (
        "id",
        "kind",
        "institution",
        "external_id",
        "owner_pan",
        "holding_pattern",
        "owner_confirmed_at",
        "status",
        "superseded_by",
        "created_at",
    ),
    "account_links.csv": ("id", "account_id", "target_kind", "instrument_id", "holds_in_account_id", "created_at"),
    "instruments.csv": (
        "id",
        "kind",
        "isin",
        "amfi_code",
        "ticker",
        "exchange",
        "name",
        "amc",
        "category",
        "sub_category",
        "plan_type",
        "option_type",
        "sector",
        "market_cap",
        "ter",
        "currency",
        "metadata",
    ),
    "import_files.csv": (
        "id",
        "sha256",
        "filename",
        "parser_version",
        "source_kind",
        "imported_at",
        "status",
        "summary",
    ),
    "import_file_coverage.csv": (
        "import_file_id",
        "account_id",
        "coverage_start",
        "coverage_end",
    ),
    "skipped_conflicts.csv": (
        "id",
        "import_file_id",
        "pan",
        "account_kind",
        "account_institution",
        "account_external_id",
        "incoming_fingerprint",
        "ledger_fingerprint",
        "ledger_origin",
        "created_at",
    ),
    "column_mappings.csv": (
        "id",
        "import_file_id",
        "file_kind",
        "signature",
        "mapping_json",
        "created_at",
    ),
    "ledger_events.csv": EVENT_COLUMNS,
    "statement_snapshots.csv": (
        "id",
        "import_file_id",
        "account_id",
        "instrument_id",
        "as_of",
        "reported_units",
        "reported_value",
        "source_kind",
    ),
    "statement_account_lists.csv": (
        "id",
        "import_file_id",
        "account_id",
        "as_of",
        "complete",
        "source_kind",
    ),
    "prices.csv": ("instrument_id", "as_of", "source", "price", "prev_close", "currency"),
    "corporate_actions.csv": (
        "id",
        "instrument_id",
        "action_kind",
        "ex_date",
        "record_date",
        "allotment_date",
        "ratio_num",
        "ratio_den",
        "detail",
        "source",
        "created_at",
        "replaces_id",
        "retired_at",
        "retired_reason",
        "new_instrument_id",
    ),
    "instrument_links.csv": (
        "id",
        "old_instrument_id",
        "new_instrument_id",
        "action_id",
        "old_isin",
        "new_isin",
        "changed_on",
        "source",
        "created_at",
        "undone_at",
        "moved_rows",
    ),
    "scheme_classification.csv": (
        "instrument_id",
        "effective_from",
        "effective_to",
        "basis",
        "source",
    ),
    "nav_2018_01_31.csv": ("instrument_id", "fmv", "source"),
    "mf_portfolio_holdings.csv": (
        "id",
        "scheme_id",
        "month",
        "holding_isin",
        "holding_name",
        "weight",
        "asset_type",
        "sector",
        "market_cap",
        "is_hedged",
        "source",
    ),
    "dismissed_notes.csv": ("note_key", "action", "until_date", "updated_at"),
    "app_settings.csv": ("key", "value", "updated_at"),
    "import_commits.csv": (
        "seq",
        "import_file_id",
        "instruments",
        "content",
        "content_sha",
        "checksum",
    ),
    "user_actions.csv": (
        "seq",
        "after_commit",
        "kind",
        "instrument_id",
        "content",
        "content_sha",
        "checksum",
    ),
    "saved_records.csv": ("scope", "n", "last", "checksum"),
}

ARCHIVE_FILES = frozenset({MANIFEST_FILE, *TABLE_COLUMNS})

# Every table in the schema is in exactly one of these lists; a test checks that a new migration
# cannot add a table that is not classified here.
EXPORTED_TABLES = frozenset(
    {
        "pans",
        "accounts",
        "account_links",
        "instruments",
        "import_files",
        "import_file_coverage",
        "skipped_conflicts",
        "column_mappings",
        "ledger_events",
        "statement_snapshots",
        "statement_account_lists",
        "prices",
        "corporate_actions",
        "instrument_links",
        "scheme_classification",
        "nav_2018_01_31",
        "mf_portfolio_holdings",
        "dismissed_notes",
        "app_settings",
        "import_commits",
        "user_actions",
        "saved_records",
    }
)
# Columns of an exported table that are not written under the same name in the archive, each with
# its reason. The schema guard test fails if a table gets a column that is neither in its archive
# column list nor listed here.
LEFT_OUT_COLUMNS: dict[str, dict[str, str]] = {
    "ledger_events": {
        "detail": (
            "Written as detail_json; its named fields (employee_amount, employer_amount, "
            "taxable_corpus, cost_known, acquired_known, original_acq_date and stt) are also "
            "written as their own columns."
        ),
    },
}
# Feed rows are exported too, so a reloaded portfolio keeps identical figures without a sync.
REBUILT_FROM_FEED_TABLES: frozenset[str] = frozenset()
LEFT_OUT_TABLES: dict[str, str] = {
    "job_runs": "Operational job history; feeds and backups rebuild their own runs after import.",
    "secrets": (
        "Saved CAS passwords are encrypted with the master key; use the encrypted full backup "
        "(database, master key and raw statements) to restore them, not the plain ledger export."
    ),
    "webauthn_credentials": (
        "Passkeys are authentication state tied to the address the app runs at; the encrypted full "
        "backup includes them."
    ),
    "owner_credentials": "Owner login credentials are authentication secrets and are never included in a plain ledger export.",
    "sessions": "Browser sessions are temporary authentication state and are not exported.",
    "recovery_keys": "Recovery keys are authentication state; the encrypted full backup includes them.",
    "bootstrap_tokens": "One-time bootstrap tokens are temporary authentication state.",
    "price_feed_candidates": (
        "Price-file hints for Data Health suggestions; rebuilt from the next price sync and not "
        "part of the user's ledger."
    ),
}

# Cell values in CSV exports that a spreadsheet could run as a formula are prefixed with one
# apostrophe, and a value that already starts with one gets another so the import can reverse it
# without losing anything.
_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def escape_csv_cell(value: object) -> str:
    """Make a CSV cell spreadsheet-safe while keeping a lossless inverse for the importer."""
    text = "" if value is None else str(value)
    if not text:
        return text
    if text.startswith("'"):
        return "'" + text
    if text[0] in _FORMULA_STARTS or text.lstrip(" ").startswith(tuple("=+-@")):
        return "'" + text
    return text


def unescape_csv_cell(value: str) -> str:
    """Inverse of `escape_csv_cell`."""
    return value[1:] if value.startswith("'") else value



LEDGER_CSV_SPREADSHEET_MESSAGE = (
    "This file is a copy for spreadsheets. To move your data, use Export → Full ledger archive."
)


def _decode_csv_head(raw_bytes: bytes) -> str | None:
    """Decode the start of a CSV file saved as UTF-8 (with or without BOM) or UTF-16."""
    head = raw_bytes[:16384]
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return head.decode("utf-16", errors="strict")
        except UnicodeDecodeError:
            return None
    # UTF-16 without a byte-order mark is valid UTF-8 bytes with NULs, so check it first.
    if b"\x00" in head[:200]:
        for encoding in ("utf-16-le", "utf-16-be"):
            try:
                decoded = head[: len(head) - (len(head) % 2)].decode(encoding, errors="strict")
            except UnicodeDecodeError:
                continue
            if "format_version" in decoded.lower():
                return decoded
    try:
        return head.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        return None


def looks_like_exported_ledger_csv(raw_bytes: bytes) -> bool:
    """Recognise the exported events CSV by its format_version header, before other formats.

    Spreadsheets can save the same file again with semicolons or tabs, or as UTF-16; the first
    header row is checked for the marker and one of the event columns between those delimiters.
    """
    if not raw_bytes:
        return False
    head = _decode_csv_head(raw_bytes)
    if head is None:
        return False
    line = head.replace("\r\n", "\n").replace("\r", "\n").split("\n", 1)[0]
    cells = set()
    for cell in re.split(r"[,;\t]", line):
        cleaned = cell.strip().strip('"').strip("'").strip().lower()
        if cleaned:
            cells.add(cleaned)
    return "format_version" in cells and any(
        col in cells for col in ("event_type", "trade_date", "pan", "detail_json")
    )

def detail_json_value(detail_text: str | None) -> dict[str, object]:
    """Parse a stored event detail object for the explicit export columns."""
    try:
        parsed = json.loads(detail_text or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def scalar_text(value: object) -> str:
    """A detail value as CSV text: booleans as true/false, null/absent as empty, others plain."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int)):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


__all__ = [
    "ARCHIVE_FILES",
    "EVENT_COLUMNS",
    "EXPORTED_TABLES",
    "EXPORT_FORMAT_VERSION",
    "EXPORT_FORMAT_VERSION_TEXT",
    "EXPORT_PARSER_VERSION",
    "EXPORT_SOURCE_KIND",
    "LEDGER_CSV_SPREADSHEET_MESSAGE",
    "LEFT_OUT_COLUMNS",
    "LEFT_OUT_TABLES",
    "MANIFEST_COLUMNS",
    "MANIFEST_FILE",
    "REBUILT_FROM_FEED_TABLES",
    "TABLE_COLUMNS",
    "detail_json_value",
    "escape_csv_cell",
    "looks_like_exported_ledger_csv",
    "scalar_text",
    "unescape_csv_cell",
]
