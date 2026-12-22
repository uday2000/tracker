"""Column-mapping helpers: numbers, dates, columns, catalogue and saved mappings (issue #40)."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import sqlite3
import unicodedata
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from typing import Any

from chavanni.core.ingest.file_guidance import (
    decode_csv_text,
    detect_csv_delimiter,
    find_heading_row,
    mask_column_name,
)
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.parsers.csv_guard import (
    heading_column_is_strict,
    normalize_heading_cells,
    read_csv_strict,
    validate_csv_rows,
)
from chavanni.core.ingest.parsers.status_columns import norm_key as _norm_key
from chavanni.core.ingest.parsers.status_columns import unicode_words as _unicode_words
from chavanni.core.ingest.xlsx_workbook import open_xlsx_checked
from chavanni.core.ledger.mutations import MAX_DECIMAL_PLACES, MAX_INTEGER_DIGITS
from chavanni.core.log_redaction import redact_text

PARSER_VERSION = "column-mapping-v1"
NAME = "column_mapping"
SOURCE_KIND = "column_mapping"
MAX_REPORTED_ERRORS = 20

FIELDS = (
    "date",
    "type",
    "name",
    "isin",
    "ticker",
    "quantity",
    "buy_quantity",
    "sell_quantity",
    "price",
    "amount",
    "fees",
    "stt",
    "transaction_id",
    "account",
)
SINGLE_FIELDS = frozenset(FIELDS) - {"fees"}
ALLOWED_MEANINGS = frozenset({"buy", "sell", "leave_out"})
TYPE_SOURCES = frozenset({"column", "quantity_sign", "buy_sell_columns", "all_purchases"})
MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)

COLUMN_HINTS: dict[str, tuple[str, ...]] = {
    "date": ("date", "dt", "day"),
    "type": ("type", "side", "action", "buysell", "transactiontype", "ordertype"),
    "name": (
        "name",
        "stock",
        "scheme",
        "fund",
        "scrip",
        "security",
        "instrument",
        "company",
        "description",
    ),
    "isin": ("isin", "isincode"),
    "ticker": ("ticker", "symbol", "tradingsymbol", "scripcode", "script"),
    "quantity": ("quantity", "qty", "units", "unit", "shares", "share"),
    "price": ("price", "rate", "nav", "avgprice", "averageprice", "tradeprice", "cost"),
    "amount": (
        "amount",
        "amt",
        "value",
        "total",
        "consideration",
        "proceeds",
        "netamount",
        "grossamount",
    ),
    "fees": (
        "fee",
        "fees",
        "brokerage",
        "commission",
        "charges",
        "charge",
        "gst",
        "stamp",
        "stampduty",
        "sebi",
        "turnover",
        "dp",
        "cgst",
        "sgst",
        "igst",
        "cess",
        "expense",
        "expenses",
    ),
    "stt": ("stt", "securitiestransactiontax"),
    "account": ("folio", "account", "accountno", "demat", "clientid", "pan"),
}
_QTY_WORDS = frozenset({"qty", "quantity", "units", "unit", "shares", "share"})
_ID_WORDS = frozenset({"id", "no", "number", "ref", "reference", "code"})

BUY_WORDS = frozenset({"buy", "b", "purchase", "sip", "subscription", "allotment"})
SELL_WORDS = frozenset({"sell", "s", "redemption", "redeem", "sale"})
RESTRICTED_WORD_PARTS = ("switch", "dividend", "bonus", "split")


@dataclass(slots=True)
class RawRow:
    row_number: int
    cells: list[str]
    cell_types: list[str] = field(default_factory=list)
    unquoted_quotes: tuple[int, ...] = ()


@dataclass(slots=True)
class LoadedTable:
    kind: str  # csv | excel
    kind_label: str
    columns: list[str] = field(default_factory=list)
    rows: list[RawRow] = field(default_factory=list)
    header_row: int | None = None
    sheets: list[dict[str, Any]] = field(default_factory=list)
    selected_sheet: str | None = None
    sheet_question: bool = False
    hidden_sheet: bool = False
    formula_notice: str | None = None


class _Errors:
    """Keep the first 20 errors and count the rest (issue #40)."""

    def __init__(self) -> None:
        self.items: list[str] = []
        self.total = 0

    def add(self, message: str) -> None:
        self.total += 1
        if len(self.items) < MAX_REPORTED_ERRORS:
            self.items.append(redact_text(message))

    def extend(self, messages: list[str]) -> None:
        for message in messages:
            self.add(message)


# --------------------------------------------------------------------------------------
# Safe short values and formatting
# --------------------------------------------------------------------------------------


def _short(value: object, limit: int = 40) -> str:
    text = " ".join(str(value if value is not None else "").split())
    text = redact_text(text)
    if len(text) > limit:
        text = text[: limit - 3] + "..."
    return text


def _quoted(value: object) -> str:
    return f"'{_short(value)}'"


def _format_date_sample(d: date) -> str:
    return f"{d.day} {MONTHS[d.month - 1]} {d.year}"


def _plain_dec(value: Decimal) -> str:
    if value == 0:
        value = Decimal("0")
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _money_text(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.01")), "f")


# --------------------------------------------------------------------------------------
# File reading (CSV encoding/delimiter and XLSX sheets/formulas, shared with file_guidance)
# --------------------------------------------------------------------------------------


def _read_csv(raw_bytes: bytes) -> LoadedTable:
    text = decode_csv_text(raw_bytes).replace("\r\n", "\n").replace("\r", "\n")
    delimiter = detect_csv_delimiter(text)
    records = read_csv_strict(text, delimiter, "CSV")
    raw_rows = [
        RawRow(
            row_number=record.line,
            cells=[str(cell).strip() for cell in record.cells],
            unquoted_quotes=record.unquoted_quotes,
        )
        for record in records
    ]
    return _table_from_raw_rows("csv", "CSV file", raw_rows, csv_delimiter=delimiter)


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        if value.time().isoformat() == "00:00:00":
            return value.date().isoformat()
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return repr(value)
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value).strip()


def _read_xlsx_local(raw_bytes: bytes, sheet: str | None) -> LoadedTable:
    checked = open_xlsx_checked(raw_bytes, sheet=sheet)
    public_sheets = [
        {"name": s["name"], "hidden": bool(s["hidden"])} for s in checked.sheets
    ]
    if checked.needs_sheet_choice:
        return LoadedTable(
            kind="excel",
            kind_label="Excel workbook",
            sheets=public_sheets,
            sheet_question=True,
        )
    found = checked.found
    chosen = checked.selected or ""
    wb = checked.workbook
    assert found is not None and wb is not None
    formula_count = checked.formula_count
    used_col = int((checked.used_columns or {}).get(chosen, 0))
    used_row = int((checked.used_rows or {}).get(chosen, 0))
    try:
        if chosen not in wb.sheetnames:
            raise IngestionError(f"The sheet {_quoted(chosen)} was not found in this workbook.")
        ws = wb[chosen]
        if hasattr(ws, "reset_dimensions"):
            ws.reset_dimensions()
        raw_rows: list[RawRow] = []
        max_used = max(used_col, 1)
        row_iter = (
            ws.iter_rows(
                min_col=1, max_col=max_used, max_row=used_row, values_only=True
            )
            if used_row > 0
            else ()
        )
        for row_number, values in enumerate(row_iter, start=1):
            cells = [_cell_text(v) for v in values]
            if not any(c.strip() for c in cells):
                continue
            kinds = [
                "date" if isinstance(v, (date, datetime)) else "text"
                for v in values
            ]
            raw_rows.append(RawRow(row_number=row_number, cells=cells, cell_types=kinds))
    except IngestionError:
        raise
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001 - damaged sheet gets a plain refusal
        raise IngestionError(f"Could not read the Excel file: {exc}") from exc
    finally:
        wb.close()
    table = _table_from_raw_rows("excel", "Excel workbook", raw_rows)
    table.sheets = public_sheets
    table.selected_sheet = chosen
    table.hidden_sheet = bool(found["hidden"])
    if formula_count:
        table.formula_notice = (
            f"This sheet has {formula_count} formula cell"
            f"{'' if formula_count == 1 else 's'} without a saved value; "
            "those cells were read as blank."
        )
    return table


def _read_xlsx(raw_bytes: bytes, sheet: str | None) -> LoadedTable:
    """Read an Excel workbook in the limited child process (every open goes through the checks)."""
    from chavanni.core.ingest.child_jobs import table_from_jsonable
    from chavanni.core.ingest.limited_child import XLSX_REFUSAL, run_limited_job

    encoded = run_limited_job(
        "xlsx_mapped",
        raw_bytes,
        options={"sheet": sheet},
        refusal_message=XLSX_REFUSAL,
    )
    if not isinstance(encoded, dict):
        raise IngestionError(XLSX_REFUSAL)
    try:
        return table_from_jsonable(encoded, LoadedTable, RawRow)
    except Exception as exc:  # noqa: BLE001 - damaged child reply is one plain refusal
        raise IngestionError(XLSX_REFUSAL) from exc


def _unique_columns(header: RawRow, width: int) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for index in range(width):
        raw = header.cells[index] if index < len(header.cells) else ""
        base = mask_column_name(raw) if raw.strip() else f"Column {index + 1}"
        if len(base) > 120:
            base = base[:117] + "..."
        candidate = base or f"Column {index + 1}"
        if candidate.casefold() in seen:
            n = 2
            while f"{candidate} ({n})".casefold() in seen:
                n += 1
            candidate = f"{candidate} ({n})"
        seen.add(candidate.casefold())
        names.append(candidate)
    return names


def _table_from_raw_rows(
    kind: str,
    label: str,
    raw_rows: list[RawRow],
    *,
    csv_delimiter: str | None = None,
) -> LoadedTable:
    best_index = find_heading_row([row.cells for row in raw_rows])
    if best_index is None:
        return LoadedTable(kind=kind, kind_label=label)
    header = raw_rows[best_index]
    data_rows = raw_rows[best_index + 1 :]
    if csv_delimiter is not None:
        strict_columns = _inferred_strict_columns(header.cells)
        validate_csv_rows(
            header.cells,
            data_rows,
            label="CSV",
            delimiter=csv_delimiter,
            heading_line=header.row_number,
            heading_quote_cells=header.unquoted_quotes,
            strict_columns=strict_columns,
        )
    width = max(
        len(header.cells),
        max((len(r.cells) for r in data_rows), default=0),
    )
    if width <= 0:
        return LoadedTable(kind=kind, kind_label=label)
    normalized_header = RawRow(
        row_number=header.row_number,
        cells=normalize_heading_cells(header.cells),
        cell_types=list(header.cell_types),
        unquoted_quotes=header.unquoted_quotes,
    )
    columns = _unique_columns(normalized_header, width)
    padded_rows: list[RawRow] = []
    for row in data_rows:
        cells = list(row.cells) + [""] * max(0, width - len(row.cells))
        cell_types = list(row.cell_types) + ["text"] * max(0, width - len(row.cell_types))
        if len(cells) > width:
            cells = cells[:width]
            cell_types = cell_types[:width]
        quotes = tuple(idx for idx in row.unquoted_quotes if idx < width)
        padded_rows.append(
            RawRow(
                row_number=row.row_number,
                cells=cells,
                cell_types=cell_types,
                unquoted_quotes=quotes,
            )
        )
    return LoadedTable(
        kind=kind,
        kind_label=label,
        columns=columns,
        rows=padded_rows,
        header_row=header.row_number,
    )


def load_table(raw_bytes: bytes, filename: str, sheet: str | None = None) -> LoadedTable:
    lower = (filename or "").lower()
    head = raw_bytes[:64].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith(b"%PDF-") or lower.endswith(".pdf"):
        raise IngestionError("Only CSV and Excel files can be matched by columns.")
    if head.startswith(b"\xd0\xcf\x11\xe0") or lower.endswith(".xls"):
        raise IngestionError(
            "Legacy .xls format is not supported directly. Please download/save as .xlsx or .csv."
        )
    if head.startswith(b"PK\x03\x04") or lower.endswith(".xlsx"):
        return _read_xlsx(raw_bytes, sheet)
    if lower.endswith((".csv", ".txt")) or any(
        sep in raw_bytes[:4096] for sep in (b",", b"\t", b";")
    ):
        return _read_csv(raw_bytes)
    raise IngestionError("Only CSV and Excel files can be matched by columns.")


# --------------------------------------------------------------------------------------
# Number and date parsing
# --------------------------------------------------------------------------------------


class InvalidNumber(ValueError):
    pass


class AmbiguousNumber(ValueError):
    pass


_GROUPING_WESTERN = re.compile(r"^[0-9]{1,3}(?:,[0-9]{3})+$")
_GROUPING_INDIAN = re.compile(r"^[0-9]{1,3}(?:,[0-9]{2})*,[0-9]{3}$")


def _valid_comma_grouping(text: str) -> bool:
    return bool(_GROUPING_WESTERN.fullmatch(text) or _GROUPING_INDIAN.fullmatch(text))


def parse_mapped_number(raw: object) -> Decimal:
    """Parse one cell's number: Indian/western grouping, ₹, brackets or minus; refuse ambiguity."""
    text = str(raw if raw is not None else "").strip()
    text = text.replace("\u00a0", " ").replace("\u2212", "-")
    if not text:
        raise InvalidNumber("blank")
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    # Rupee sign or Rs./INR before or after the number (also around a sign).
    text = re.sub(r"^(?:₹|rs\.?|inr)\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*(?:₹|rs\.?|inr)$", "", text, flags=re.IGNORECASE)
    text = text.strip()
    if text.startswith("+"):
        text = text[1:].strip()
    elif text.startswith("-"):
        if negative:
            raise InvalidNumber("bad sign")
        negative = True
        text = text[1:].strip()
    text = re.sub(r"^(?:₹|rs\.?|inr)\s*", "", text, flags=re.IGNORECASE)
    text = text.strip()
    if not text or " " in text or any(ch.isspace() for ch in text):
        raise InvalidNumber("not a number")
    if re.fullmatch(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)[eE][+-]?[0-9]+", text):
        try:
            value = Decimal(text)
        except InvalidOperation as exc:
            raise InvalidNumber("not a number") from exc
        if not value.is_finite():
            raise InvalidNumber("not a number")
        if value != 0 and (
            value.adjusted() + 1 > MAX_INTEGER_DIGITS
            or value.as_tuple().exponent < -MAX_DECIMAL_PLACES
        ):
            raise InvalidNumber("is out of range")
        if negative and value != 0:
            value = -value
        if "E" in str(value) or "e" in str(value):
            value = Decimal(format(value, "f"))
        return value
    if not re.fullmatch(r"[0-9.,]+", text):
        raise InvalidNumber("not a number")
    if not any(ch.isdigit() for ch in text):
        raise InvalidNumber("not a number")
    commas = text.count(",")
    dots = text.count(".")
    if dots > 1:
        raise AmbiguousNumber("can be read in two ways")
    if commas and dots:
        comma_pos = [i for i, ch in enumerate(text) if ch == ","]
        dot_pos = text.index(".")
        if any(pos > dot_pos for pos in comma_pos):
            # 1.234,56 is a European decimal/comma form, not Indian or western.
            raise AmbiguousNumber("can be read in two ways")
        int_part, frac_part = text.split(".", 1)
        if not frac_part.isdigit() or not int_part:
            raise InvalidNumber("not a number")
        if not _valid_comma_grouping(int_part):
            raise AmbiguousNumber("can be read in two ways")
        digits = int_part.replace(",", "") + "." + frac_part
    elif commas:
        if not _valid_comma_grouping(text):
            # 1,23 looks like a decimal comma or malformed grouping: cannot be read safely.
            raise AmbiguousNumber("can be read in two ways")
        digits = text.replace(",", "")
    elif dots:
        if not re.fullmatch(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", text):
            raise InvalidNumber("not a number")
        digits = text
    else:
        if not text.isdigit():
            raise InvalidNumber("not a number")
        digits = text
    try:
        value = Decimal(digits)
    except InvalidOperation as exc:
        raise InvalidNumber("not a number") from exc
    if not value.is_finite():
        raise InvalidNumber("not a number")
    if value != 0 and (
        value.adjusted() + 1 > MAX_INTEGER_DIGITS
        or value.as_tuple().exponent < -MAX_DECIMAL_PLACES
    ):
        raise InvalidNumber("is out of range")
    if negative and value != 0:
        value = -value
    return value


@dataclass(frozen=True, slots=True)
class _DateCell:
    raw: str
    kind: str  # fixed | numeric | invalid
    dmy: date | None = None
    mdy: date | None = None
    error: str | None = None


def _expand_two_digit_year(year_text: str) -> int:
    year = int(year_text)
    if len(year_text) == 2:
        return 1900 + year if year >= 70 else 2000 + year
    return year


@lru_cache(maxsize=8192)
def _classify_date_text(text: str) -> _DateCell:
    if not text:
        return _DateCell("", "empty")
    ist = timezone(timedelta(hours=5, minutes=30))
    stamp = re.match(
        r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[T ](\d{1,2}):(\d{2})"
        r"(?::(\d{2})(?:\.(\d+))?)?\s*(?:AM|PM)?\s*(Z|[+-]\d{2}:?\d{2})?)?$",
        text,
        re.IGNORECASE,
    )
    if stamp:
        year, month, day = (int(stamp.group(i)) for i in (1, 2, 3))
        tz: timezone | None = None
        zone = stamp.group(8)
        if zone:
            if zone.upper() == "Z":
                tz = UTC
            else:
                sign = 1 if zone[0] == "+" else -1
                digits = zone[1:].replace(":", "")
                try:
                    tz = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:4])))
                except ValueError:
                    return _DateCell(text, "invalid", error="isn't a date we can read")
        try:
            moment = datetime(
                year,
                month,
                day,
                int(stamp.group(4) or 0),
                int(stamp.group(5) or 0),
                int(stamp.group(6) or 0),
                int((stamp.group(7) or "0").ljust(6, "0")[:6]),
                tzinfo=tz,
            )
        except ValueError:
            return _DateCell(text, "invalid", error="isn't a date we can read")
        if tz is not None:
            d = moment.astimezone(ist).date()
        else:
            d = moment.date()
        return _DateCell(text, "fixed", dmy=d, mdy=d)
    # Numeric dates with an optional time part (no timezone conversion for plain dates).
    candidate = text
    numeric_time = re.match(
        r"^(\d{1,2})[./-](\d{1,2})[./-](\d{2}|\d{4})(?:\s+\d{1,2}:\d{2}"
        r"(?::\d{2}(?:\.\d+)?)?(?:\s*(?:AM|PM))?)?$",
        candidate,
        re.IGNORECASE,
    )
    if numeric_time:
        a, b = int(numeric_time.group(1)), int(numeric_time.group(2))
        year = _expand_two_digit_year(numeric_time.group(3))
        dmy_date: date | None = None
        mdy_date: date | None = None
        try:
            dmy_date = date(year, b, a)
        except ValueError:
            pass
        try:
            mdy_date = date(year, a, b)
        except ValueError:
            pass
        if dmy_date is None and mdy_date is None:
            return _DateCell(text, "invalid", error="isn't a date we can read")
        return _DateCell(text, "numeric", dmy=dmy_date, mdy=mdy_date)
    # Month names: 10 Apr 2026, 10-Apr-26, Apr 10, 2026, 10 April 2026 09:15:00.
    cleaned = text
    cleaned = re.sub(
        r"\s+\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:\s*(?:Z|[+-]\d{2}:?\d{2}))?(?:\s*(?:AM|PM))?$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+", " ", cleaned.replace(",", " ")).strip()
    formats = (
        "%d %b %Y",
        "%d %b %y",
        "%d %B %Y",
        "%d %B %y",
        "%d-%b-%Y",
        "%d-%b-%y",
        "%d-%B-%Y",
        "%d-%B-%y",
        "%d/%b/%Y",
        "%d/%b/%y",
        "%b %d %Y",
        "%b %d %y",
        "%B %d %Y",
        "%B %d %y",
        "%d %b",
        "%d %B",
    )
    for fmt in formats:
        try:
            parsed = datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
        if "%Y" not in fmt and "%y" not in fmt:
            return _DateCell(text, "invalid", error="has no year")
        d = parsed.date()
        return _DateCell(text, "fixed", dmy=d, mdy=d)
    return _DateCell(text, "invalid", error="isn't a date we can read")

@lru_cache(maxsize=8192)
def _cached_number(raw: str) -> tuple[Decimal | None, str | None]:
    try:
        return parse_mapped_number(raw), None
    except AmbiguousNumber:
        return None, "ambiguous"
    except InvalidNumber:
        return None, "invalid"


def _number_lookup(
    raw: object, cache: dict[str, tuple[Decimal | None, str | None]]
) -> tuple[Decimal | None, str | None]:
    key = str(raw)
    found = cache.get(key)
    if found is not None:
        return found
    found = _cached_number(key)
    cache[key] = found
    return found


def _number_error_message(err: str | None) -> str:
    return "can be read in two ways" if err == "ambiguous" else "isn't a number"


def _classify_date(raw: object) -> _DateCell:
    return _classify_date_text(str(raw if raw is not None else "").strip())


def _date_for_order(cell: _DateCell, order: str | None) -> date | None:
    if cell.kind == "fixed":
        return cell.dmy
    if cell.kind != "numeric":
        return None
    if order == "dmy":
        return cell.dmy
    if order == "mdy":
        return cell.mdy
    return None


# --------------------------------------------------------------------------------------
# Field suggestions and mapping normalization
# --------------------------------------------------------------------------------------


def _suggest_field(name: str) -> str:
    tokens = _unicode_words(name)
    joined = "".join(tokens)
    token_set = set(tokens)
    if not tokens:
        return "ignore"
    if "isin" in tokens or joined.startswith("isin"):
        return "isin"
    if (
        "stt" in tokens or "securitiestransactiontax" in joined
    ):
        return "stt"
    if any(t in _ID_WORDS for t in tokens) and any(
        t in ("trade", "txn", "transaction", "order", "ref", "reference") for t in tokens
    ):
        return "transaction_id"
    if ("buy" in token_set or "purchase" in token_set) and token_set & _QTY_WORDS:
        return "buy_quantity"
    if ("sell" in token_set or "sale" in token_set or "redemption" in token_set) and (
        token_set & _QTY_WORDS
    ):
        return "sell_quantity"
    if token_set & _QTY_WORDS:
        return "quantity"
    if any(t in token_set for t in COLUMN_HINTS["fees"]):
        return "fees"
    if any(t in token_set for t in ("amount", "amt", "value", "total", "consideration", "proceeds")):
        return "amount"
    if any(t in token_set for t in ("price", "rate", "nav", "avgprice", "averageprice", "tradeprice")):
        return "price"
    if any(t in token_set for t in ("date", "dt", "day")):
        return "date"
    if any(t in token_set for t in COLUMN_HINTS["type"]) or joined in (
        "buysell",
        "transactiontype",
        "ordertype",
    ):
        return "type"
    if any(t in token_set for t in COLUMN_HINTS["ticker"]):
        return "ticker"
    if any(t in token_set for t in COLUMN_HINTS["account"]):
        return "account"
    if any(t in token_set for t in COLUMN_HINTS["name"]):
        return "name"
    if any(t in token_set for t in ("cost", "average")):
        return "price"
    return "ignore"


def _inferred_strict_columns(cells: list[str]) -> set[int]:
    """Columns whose heading names a used/code/number field, before the user maps them."""
    strict: set[int] = set()
    for idx, cell in enumerate(cells):
        field_name = _suggest_field(str(cell))
        if field_name not in ("name", "ignore") or heading_column_is_strict(cell):
            strict.add(idx)
    return strict


def _suggest_fields(columns: list[str]) -> list[str]:
    fields: list[str] = []
    used: set[str] = set()
    for name in columns:
        field_name = _suggest_field(name)
        if field_name == "fees":
            fields.append(field_name)
            continue
        if field_name in SINGLE_FIELDS and field_name in used:
            fields.append("ignore")
            continue
        if field_name != "ignore":
            used.add(field_name)
        fields.append(field_name)
    return fields


def _mapping_signature(file_kind: str, columns: list[str]) -> str:
    normalized = [" ".join(str(c).split()).casefold() for c in columns]
    payload = file_kind + "\n" + "\x1f".join(normalized)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _saved_payload(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    try:
        payload = json.loads(str(row["mapping_json"]))
    except (json.JSONDecodeError, TypeError, KeyError):
        return None
    return payload if isinstance(payload, dict) else None


def find_saved_mapping(
    conn: sqlite3.Connection, file_kind: str, columns: list[str]
) -> sqlite3.Row | None:
    signature = _mapping_signature(file_kind, columns)
    try:
        return conn.execute(
            """
            SELECT cm.*, f.filename
            FROM column_mappings cm
            JOIN import_files f ON f.id = cm.import_file_id
            WHERE cm.signature = ? AND f.status = 'committed'
            ORDER BY cm.id DESC LIMIT 1
            """,
            (signature,),
        ).fetchone()
    except sqlite3.Error:
        return None


def list_saved_mappings(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        rows = conn.execute(
            """
            SELECT cm.id, cm.import_file_id, cm.file_kind, cm.signature, cm.mapping_json,
                   cm.created_at
            FROM column_mappings cm
            JOIN import_files f ON f.id = cm.import_file_id
            WHERE f.status = 'committed'
            ORDER BY cm.id DESC
            """
        ).fetchall()
    except sqlite3.Error:
        return []
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        sig = str(row["signature"])
        if sig in seen:
            continue
        seen.add(sig)
        payload = _saved_payload(row) or {}
        out.append(
            {
                "id": int(row["id"]),
                "file_kind": str(row["file_kind"]),
                "columns": list(payload.get("columns") or []),
                "kind": payload.get("kind"),
                "created_at": str(row["created_at"]),
            }
        )
    return out


def save_mapping(
    conn: sqlite3.Connection,
    import_file_id: int,
    column_mapping: Mapping[str, Any],
) -> int:
    columns = [str(c) for c in column_mapping.get("columns") or []]
    file_kind = str(column_mapping.get("file_kind") or "csv")
    payload = {
        key: value
        for key, value in column_mapping.items()
        if not str(key).startswith("_") and key != "used_saved_mapping"
    }
    payload["file_kind"] = file_kind
    payload["columns"] = columns
    signature = _mapping_signature(file_kind, columns)
    cur = conn.execute(
        """
        INSERT INTO column_mappings (import_file_id, file_kind, signature, mapping_json, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            int(import_file_id),
            file_kind,
            signature,
            json.dumps(payload, sort_keys=True),
            datetime.now().astimezone().isoformat(),
        ),
    )
    return int(cur.lastrowid)


def delete_saved_mapping(conn: sqlite3.Connection, mapping_id: int) -> int:
    row = conn.execute(
        "SELECT signature FROM column_mappings WHERE id = ?", (int(mapping_id),)
    ).fetchone()
    if row is None:
        return 0
    cur = conn.execute(
        "DELETE FROM column_mappings WHERE signature = ?", (str(row["signature"]),)
    )
    return int(cur.rowcount or 0)


def _default_mapping(table: LoadedTable) -> dict[str, Any]:
    fields = _suggest_fields(table.columns)
    return {
        "file_kind": table.kind,
        "columns": list(table.columns),
        "fields": fields,
        "sheet": table.selected_sheet,
        "kind": None,
        "account_name": "",
        "date_order": None,
        "type_source": None,
        "words": {},
        "status_words": {},
        "instruments": {},
        "amount_basis": None,
        "charges_are_credits": False,
    }


def _merge_mapping(
    table: LoadedTable,
    saved: dict[str, Any] | None,
    supplied: Mapping[str, Any] | None,
    *,
    from_saved: bool = False,
) -> dict[str, Any]:
    base = _default_mapping(table)
    if saved is not None:
        saved_fields = saved.get("fields")
        if (
            isinstance(saved_fields, list)
            and len(saved_fields) == len(table.columns)
            and all(isinstance(f, str) for f in saved_fields)
        ):
            base["fields"] = list(saved_fields)
        for key in (
            "kind",
            "account_name",
            "date_order",
            "type_source",
            "words",
            "status_words",
            "instruments",
            "amount_basis",
            "charges_are_credits",
        ):
            if key in saved:
                value = saved.get(key)
                if isinstance(value, dict):
                    if key == "status_words":
                        base[key] = {str(k): dict(v) if isinstance(v, Mapping) else {} for k, v in value.items()}
                    else:
                        base[key] = dict(value)
                else:
                    base[key] = value
        base["_date_order_from_saved"] = bool(saved.get("date_order")) and from_saved
        base["_amount_basis_supplied"] = bool(base.get("amount_basis"))
    else:
        base["_date_order_from_saved"] = False
        base["_amount_basis_supplied"] = False
    if supplied is not None:
        if "fields" in supplied and isinstance(supplied["fields"], list):
            base["fields"] = list(supplied["fields"])
        for key in (
            "kind",
            "account_name",
            "date_order",
            "type_source",
            "words",
            "status_words",
            "instruments",
            "amount_basis",
            "charges_are_credits",
        ):
            if key in supplied:
                value = supplied.get(key)
                if key in ("words", "instruments"):
                    base[key] = dict(value) if isinstance(value, Mapping) else {}
                elif key == "status_words":
                    base[key] = {
                        str(col): dict(v) if isinstance(v, Mapping) else {}
                        for col, v in (value.items() if isinstance(value, Mapping) else ())
                    }
                else:
                    base[key] = value
        base["_date_order_from_saved"] = False
        base["_amount_basis_supplied"] = bool(base.get("amount_basis"))
    return base


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _type_word_restricted(word: str) -> bool:
    low = word.casefold().strip()
    return any(part in low for part in RESTRICTED_WORD_PARTS)


def _suggest_word(word: str) -> str | None:
    low = " ".join(unicodedata.normalize("NFKC", word).casefold().split())
    compact = _norm_key(low)
    if _type_word_restricted(word):
        return "leave_out"
    if low in BUY_WORDS or compact in BUY_WORDS:
        return "buy"
    if low in SELL_WORDS or compact in SELL_WORDS:
        return "sell"
    return None


# --------------------------------------------------------------------------------------
# Catalogue and instrument choices
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _CatalogueEntry:
    kind: str
    isin: str | None
    amfi_code: str | None
    ticker: str | None
    exchange: str | None
    name: str
    amc: str | None = None
    category: str | None = None
    sub_category: str | None = None
    plan_type: str | None = None
    option_type: str | None = None
    currency: str = "INR"


@dataclass(slots=True)
class _CatalogueIndex:
    entries: list[_CatalogueEntry]
    by_isin: dict[str, _CatalogueEntry]
    by_ticker: dict[str, list[_CatalogueEntry]]
    by_name: dict[str, list[_CatalogueEntry]]
    token_index: dict[str, set[int]]


def _catalogue_index(
    conn: sqlite3.Connection | None, file_kind: str | None
) -> _CatalogueIndex:
    """One catalogue query and token index per request (never a scan for each name)."""
    if conn is None:
        return _CatalogueIndex([], {}, {}, {}, {})
    if file_kind == "mutual_fund":
        kinds = ("mutual_fund",)
    elif file_kind == "shares_etf":
        kinds = ("equity", "etf", "sgb", "mutual_fund")
    else:
        kinds = ("equity", "etf", "mutual_fund")
    marks = ",".join("?" for _ in kinds)
    try:
        rows = conn.execute(
            f"""
            SELECT kind, isin, amfi_code, ticker, exchange, name, amc, category,
                   sub_category, plan_type, option_type, currency
            FROM instruments WHERE kind IN ({marks}) ORDER BY id
            """,
            kinds,
        ).fetchall()
    except sqlite3.Error:
        return _CatalogueIndex([], {}, {}, {}, {})
    entries: list[_CatalogueEntry] = []
    by_isin: dict[str, _CatalogueEntry] = {}
    by_ticker: dict[str, list[_CatalogueEntry]] = defaultdict(list)
    by_name: dict[str, list[_CatalogueEntry]] = defaultdict(list)
    token_index: dict[str, set[int]] = defaultdict(set)
    for r in rows:
        entry = _CatalogueEntry(
            kind=str(r["kind"]),
            isin=(str(r["isin"]).upper() if r["isin"] else None),
            amfi_code=(str(r["amfi_code"]) if r["amfi_code"] else None),
            ticker=(str(r["ticker"]).upper() if r["ticker"] else None),
            exchange=(str(r["exchange"]) if r["exchange"] else None),
            name=str(r["name"]),
            amc=(str(r["amc"]) if r["amc"] else None),
            category=(str(r["category"]) if r["category"] else None),
            sub_category=(str(r["sub_category"]) if r["sub_category"] else None),
            plan_type=(str(r["plan_type"]) if r["plan_type"] else None),
            option_type=(str(r["option_type"]) if r["option_type"] else None),
            currency=str(r["currency"] or "INR"),
        )
        idx = len(entries)
        entries.append(entry)
        if entry.isin:
            by_isin[entry.isin] = entry
        ticker_key = _norm_key(entry.ticker or "")
        if ticker_key:
            by_ticker[ticker_key].append(entry)
        name_key = _norm_key(entry.name)
        if name_key:
            by_name[name_key].append(entry)
        for token in set(_unicode_words(entry.name)) | set(_unicode_words(entry.ticker or "")):
            token_index[token].add(idx)
    return _CatalogueIndex(
        entries=entries,
        by_isin=by_isin,
        by_ticker=dict(by_ticker),
        by_name=dict(by_name),
        token_index=dict(token_index),
    )


def _entry_dict(entry: _CatalogueEntry) -> dict[str, Any]:
    return {
        "isin": entry.isin,
        "ticker": entry.ticker,
        "name": entry.name,
        "kind": entry.kind,
        "existing": True,
        **({"category": entry.category} if entry.category else {}),
        **({"sub_category": entry.sub_category} if entry.sub_category else {}),
    }


def _candidates_for(
    key_text: str, index: _CatalogueIndex, exact: list[_CatalogueEntry]
) -> list[dict[str, Any]]:
    if exact:
        return [_entry_dict(e) for e in exact[:20]]
    key_norm = _norm_key(key_text)
    if not key_norm:
        return []
    key_tokens = _unicode_words(key_text)
    candidate_ids: set[int] = set()
    postings = [index.token_index[t] for t in key_tokens if t in index.token_index]
    postings.sort(key=len)
    for posting in postings[:4]:
        candidate_ids.update(posting)
        if len(candidate_ids) >= 600:
            break
    scored: list[tuple[float, _CatalogueEntry]] = []
    for idx in sorted(candidate_ids)[:800]:
        entry = index.entries[idx]
        name_norm = _norm_key(entry.name)
        ticker_norm = _norm_key(entry.ticker or "")
        score = 0.0
        if key_norm and (key_norm in name_norm or name_norm in key_norm):
            score += 0.8
        if key_norm and ticker_norm and (key_norm in ticker_norm or ticker_norm in key_norm):
            score += 0.9
        entry_tokens = set(_unicode_words(entry.name))
        key_set = set(key_tokens)
        if key_set and entry_tokens:
            score += len(key_set & entry_tokens) / max(len(key_set), 1) * 0.7
        score += difflib.SequenceMatcher(None, key_norm, name_norm).ratio() * 0.4
        if score >= 0.45:
            scored.append((score, entry))
    scored.sort(key=lambda item: (-item[0], item[1].name, item[1].isin or ""))
    return [_entry_dict(e) for _, e in scored[:10]]


# --------------------------------------------------------------------------------------
# Evaluation (plan + parse)
# --------------------------------------------------------------------------------------




def _col_index(fields: list[str], field_name: str) -> list[int]:
    return [i for i, f in enumerate(fields) if f == field_name]


def _cell(row: RawRow, index: int | None) -> str:
    if index is None or index < 0 or index >= len(row.cells):
        return ""
    return row.cells[index].strip()


def _is_total_row(row: RawRow, date_col: int | None) -> str | None:
    nonempty = [c.strip() for c in row.cells if c.strip()]
    if not nonempty:
        return None
    date_text = _cell(row, date_col)
    date_looks_real = bool(date_text) and _classify_date(date_text).kind != "invalid"
    first = nonempty[0].casefold()
    joined = " ".join(nonempty).casefold()
    if date_looks_real:
        return None
    if re.match(r"^(grand\s+)?net\s+total\b", first) or re.match(
        r"^(grand\s+)?net\s+total\b", joined
    ):
        return "Net Total row"
    if re.match(r"^(grand\s+)?sub\s*[- ]?total\b", first) or re.match(
        r"^(grand\s+)?sub\s*[- ]?total\b", joined
    ):
        return "Subtotal row"
    if re.match(r"^(grand\s+)?total\b", first) or re.match(r"^(grand\s+)?total\b", joined):
        return "Total row"
    return None


def _resolve_date_order(
    table: LoadedTable,
    rows: list[RawRow],
    date_col: int | None,
    date_heading: str,
    requested: str | None,
    from_saved: bool,
    errors: _Errors,
    date_cache: Mapping[int, _DateCell] | None = None,
) -> tuple[str | None, dict[str, Any], list[str]]:
    missing: list[str] = []
    question: dict[str, Any] = {
        "needed": False,
        "value": None,
        "reason": None,
    }
    if date_col is None:
        return None, question, missing
    evidence: dict[str, list[tuple[RawRow, _DateCell]]] = {"dmy": [], "mdy": []}
    ambiguous_rows: list[tuple[RawRow, _DateCell]] = []
    fixed_rows: list[tuple[RawRow, _DateCell]] = []
    for row in rows:
        raw = _cell(row, date_col)
        if not raw:
            continue
        cell = (
            date_cache.get(row.row_number)
            if date_cache is not None
            else None
        ) or _classify_date(raw)
        if cell.kind == "empty":
            continue
        if cell.kind == "invalid":
            errors.add(
                f"Row {row.row_number}, {date_heading}: {_quoted(raw)} {cell.error or 'isn\'t a date we can read'}."
            )
            continue
        if cell.kind == "fixed":
            fixed_rows.append((row, cell))
        elif cell.dmy is not None and cell.mdy is None:
            evidence["dmy"].append((row, cell))
        elif cell.mdy is not None and cell.dmy is None:
            evidence["mdy"].append((row, cell))
        else:
            ambiguous_rows.append((row, cell))
    if evidence["dmy"] and evidence["mdy"]:
        d_row, d_cell = evidence["dmy"][0]
        m_row, m_cell = evidence["mdy"][0]
        errors.add(
            f"Row {d_row.row_number}, {date_heading}: {_quoted(d_cell.raw)} is day/month/year, "
            f"but Row {m_row.row_number}, {date_heading}: {_quoted(m_cell.raw)} is "
            "month/day/year. Check the date order."
        )
        return None, question, missing
    evidence_order: str | None = None
    evidence_row: tuple[RawRow, _DateCell] | None = None
    if evidence["dmy"]:
        evidence_order = "dmy"
        evidence_row = evidence["dmy"][0]
    elif evidence["mdy"]:
        evidence_order = "mdy"
        evidence_row = evidence["mdy"][0]
    requested_order = requested if requested in ("dmy", "mdy") else None
    if evidence_order is not None:
        if requested_order is not None and requested_order != evidence_order:
            if from_saved:
                question = {
                    "needed": True,
                    "value": None,
                    "reason": (
                        "The saved date order is contradicted by this file; choose the order again."
                    ),
                }
                missing.append(
                    f"Choose the date order for the {date_heading} column: day/month/year or "
                    "month/day/year (the saved order contradicts this file)."
                )
                return None, question, missing
            row0, cell0 = evidence_row or (ambiguous_rows[0] if ambiguous_rows else fixed_rows[0])
            errors.add(
                f"Row {row0.row_number}, {date_heading}: {_quoted(cell0.raw)} doesn't fit the "
                f"chosen {'month/day/year' if requested_order == 'mdy' else 'day/month/year'} "
                "date order."
            )
            return requested_order, question, missing
        # An unambiguous date settles the column, even if the saved order was empty.
        return evidence_order, question, missing
    if requested_order is not None:
        # Validate every numeric date under the chosen order. Keep the question on screen while
        # the file has dates that can be read both ways, so the choice stays changeable.
        if ambiguous_rows:
            question = {"needed": True, "value": requested_order, "reason": None}
        for row, cell in ambiguous_rows:
            if cell.dmy is None and requested_order == "dmy":
                errors.add(
                    f"Row {row.row_number}, {date_heading}: {_quoted(cell.raw)} isn't a valid "
                    "date in day/month/year order."
                )
            elif cell.mdy is None and requested_order == "mdy":
                errors.add(
                    f"Row {row.row_number}, {date_heading}: {_quoted(cell.raw)} isn't a valid "
                    "date in month/day/year order."
                )
        return requested_order, question, missing
    if ambiguous_rows:
        reason = None
        if from_saved:
            reason = "The saved date order is contradicted by this file; choose the order again."
        question = {"needed": True, "value": None, "reason": reason}
        missing.append(
            f"Choose the date order for the {date_heading} column: day/month/year or month/day/year."
        )
        if reason:
            missing[-1] = (
                f"Choose the date order for the {date_heading} column: day/month/year or "
                "month/day/year (the saved order contradicts this file)."
            )
        return None, question, missing
    return None, question, missing


def _is_footnote_row(row: RawRow, date_col: int | None, seen_data: bool) -> bool:
    nonempty = [c.strip() for c in row.cells if c.strip()]
    if not nonempty:
        return False
    date_text = _cell(row, date_col)
    if date_text and _classify_date(date_text).kind != "invalid":
        return False
    first = nonempty[0].casefold()
    if first.startswith(("*", "#", "†", "‡")):
        return True
    if re.match(
        r"^(?:notes?|footnotes?|disclaimer|source|all amounts|this report|figures? in|values in)\b",
        first,
    ):
        return True
    return bool(seen_data and len(nonempty) == 1)


def _infer_date_cell_is_excel(row: RawRow, date_col: int) -> bool:
    return (
        bool(row.cell_types)
        and date_col < len(row.cell_types)
        and row.cell_types[date_col] == "date"
    )


