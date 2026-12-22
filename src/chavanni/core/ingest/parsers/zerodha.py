"""Zerodha Console Tradebook CSV and XLSX parser."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import openpyxl

from chavanni.core.ingest.accounts import account_key, broker_external_id
from chavanni.core.ingest.instrument_kind import instrument_kind_for_row
from chavanni.core.ingest.models import (
    MAX_FIELD_CHARS,
    ColumnMappingSuggestedError,
    IngestionError,
    ParsedAccount,
    ParsedEvent,
    ParsedInstrument,
    ParsedStatement,
    compute_dedup_key,
)
from chavanni.core.ingest.parsers.csv_guard import (
    CSV_FIX_HELP,
    CsvRecord,
    heading_column_is_strict,
    normalize_heading_cells,
    read_csv_strict,
    validate_csv_rows,
    validate_unquoted_quotes,
)
from chavanni.core.ingest.parsers.interface import Detection, Parser
from chavanni.core.ingest.parsers.status_columns import (
    StatusRow,
    detect_status_columns,
    norm_key,
    status_word_suggestion,
)
from chavanni.core.ingest.xlsx_workbook import open_xlsx_checked

PARSER_VERSION = "zerodha-v2"

_USED_COLUMNS = (
    "symbol",
    "segment",
    "trade_type",
    "type",
    "quantity",
    "price",
    "trade_date",
    "order_execution_time",
    "isin",
    "exchange",
    "series",
    "trade_id",
    "order_id",
)
ALLOWED_SEGMENTS = frozenset({"", "EQ", "MF", "SM", "BE", "BZ", "GB", "SLB"})
CLIENT_ID_FOR_RE = re.compile(
    r"tradebook\s+(?:for|of)\s+((?=[A-Z0-9]*\d)[A-Z]{2,3}[A-Z0-9]{3,5})\b", re.I
)
CLIENT_ID_TOKEN_RE = re.compile(r"\b((?=[A-Z0-9]*\d)[A-Z]{2,3}[A-Z0-9]{3,5})\b")
FILENAME_CLIENT_RE = re.compile(
    r"tradebook[-_]((?=[A-Z0-9]*\d)[A-Z]{2,3}[A-Z0-9]{3,5})\b", re.I
)


def _clean_ref_id(val: object) -> str:
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val or "").strip()


def _parse_date(val: object) -> date:
    if isinstance(val, datetime):
        parsed = val.date()
    elif isinstance(val, date):
        parsed = val
    else:
        s = str(val or "").strip()
        if not s:
            raise ValueError("Empty trade date")
        parsed = None
        if len(s) >= 10 and s[4] in ("-", "/") and s[7] in ("-", "/"):
            date_part = s[:10].replace("/", "-")
            try:
                parsed = date.fromisoformat(date_part)
            except ValueError:
                parsed = None
        if parsed is None:
            for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%d-%b-%Y"):
                try:
                    parsed = datetime.strptime(s[:11].strip(), fmt).date()
                    break
                except ValueError:
                    continue
            if parsed is None:
                parsed = date.fromisoformat(s[:10])
    if parsed < date(1900, 1, 1):
        raise ValueError("Trade date is before 1900")
    return parsed


def _clean_decimal(val: object) -> Decimal | None:
    s = str(val if val is not None else "").replace(",", "").strip()
    if not s:
        return None
    try:
        dec = Decimal(s)
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def _normalize_symbol(symbol: str) -> str:
    sym = symbol.strip().upper()
    for suffix in ("-EQ", "-BE", "-BZ", "-SM"):
        if sym.endswith(suffix) and len(sym) > len(suffix):
            return sym[: -len(suffix)]
    return sym


def _norm_header(cell: object) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(cell or "").strip().lower()).strip("_")


HEADER_ALIASES: dict[str, str] = {
    "symbol": "symbol",
    "scrip": "symbol",
    "scrip_name": "symbol",
    "trading_symbol": "symbol",
    "tradingsymbol": "symbol",
    "stock_symbol": "symbol",
    "scheme_name": "symbol",
    "fund_name": "symbol",
    "security": "symbol",
    "instrument": "symbol",
    "trade_date": "trade_date",
    "date": "trade_date",
    "execution_date": "trade_date",
    "txn_date": "trade_date",
    "transaction_date": "trade_date",
    "order_date": "trade_date",
    "order_execution_time": "order_execution_time",
    "execution_time": "order_execution_time",
    "trade_time": "order_execution_time",
    "order_time": "order_execution_time",
    "trade_type": "trade_type",
    "type": "trade_type",
    "buy_sell": "trade_type",
    "transaction_type": "trade_type",
    "txn_type": "trade_type",
    "action": "trade_type",
    "side": "trade_type",
    "quantity": "quantity",
    "qty": "quantity",
    "units": "quantity",
    "trade_qty": "quantity",
    "traded_qty": "quantity",
    "price": "price",
    "trade_price": "price",
    "avg_price": "price",
    "average_price": "price",
    "rate": "price",
    "nav": "price",
    "execution_price": "price",
    "isin": "isin",
    "isin_code": "isin",
    "exchange": "exchange",
    "exch": "exchange",
    "segment": "segment",
    "market_segment": "segment",
    "series": "series",
    "trade_id": "trade_id",
    "trade_no": "trade_id",
    "trade_number": "trade_id",
    "order_id": "order_id",
    "order_no": "order_id",
    "order_number": "order_id",
}


_KNOWN_TRADEBOOK_COLUMNS = frozenset(HEADER_ALIASES.values()) | frozenset({"auction"})

def _canonical_headers(cells: list[object]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for cell in cells:
        norm = _norm_header(cell)
        canon = HEADER_ALIASES.get(norm, norm)
        # Keep first canonical column if duplicate alias appears later
        if canon and canon in seen:
            out.append("")
            continue
        if canon:
            seen.add(canon)
        out.append(canon)
    return out


def _is_tradebook_header(canon: list[str]) -> bool:
    cols = {c for c in canon if c}
    return (
        {"symbol", "trade_type", "quantity", "price"} <= cols
        and bool({"trade_date", "order_execution_time"} & cols)
    )


def _detect_client_id_in_cells(cells: list[object]) -> str | None:
    non_empty = [str(c).strip() for c in cells if c is not None and str(c).strip()]
    joined = " ".join(non_empty)
    m = CLIENT_ID_FOR_RE.search(joined)
    if m:
        return m.group(1).upper()
    for idx, cell_txt in enumerate(non_empty):
        if "client id" in cell_txt.lower() or "user id" in cell_txt.lower():
            m1 = CLIENT_ID_TOKEN_RE.search(cell_txt)
            if m1:
                return m1.group(1).upper()
            if idx + 1 < len(non_empty):
                m2 = CLIENT_ID_TOKEN_RE.search(non_empty[idx + 1])
                if m2:
                    return m2.group(1).upper()
    return None


def _extract_client_id_from_filename(filename: str | None) -> str | None:
    if not filename:
        return None
    m = FILENAME_CLIENT_RE.search(filename)
    if m:
        return m.group(1).upper()
    return None


def _rows_from_csv(
    data: bytes,
) -> tuple[
    list[tuple[list[str], list[Any]]],
    str | None,
    bool,
    list[str],
]:
    text = data.decode("utf-8-sig", errors="replace")
    records = read_csv_strict(text, ",", "Zerodha tradebook")
    sections: list[tuple[list[str], list[Any]]] = []
    detected_client_id: str | None = None
    sample_rows: list[str] = []
    raw_headers: list[str] | None = None
    raw_headers_line: int | None = None
    raw_headers_quotes: tuple[int, ...] = ()
    data_records: list[Any] = []
    for record in records:
        cells = list(record.cells)
        if raw_headers is None:
            if detected_client_id is None:
                detected_client_id = _detect_client_id_in_cells(cells)
            if record.unquoted_quotes and not _is_tradebook_header(_canonical_headers(cells)):
                # The client ID above the table names the account, and a damaged one can't be told
                # from other text.
                raise IngestionError(
                    f"Zerodha tradebook line {record.line}: a stray quotation mark above the "
                    f"table, where the client ID is. {CSV_FIX_HELP}"
                )
            non_empty = [str(c).strip() for c in cells if str(c or "").strip()]
            if non_empty and len(sample_rows) < 3:
                sample_rows.append(", ".join(non_empty[:8]))
            canon = _canonical_headers(cells)
            if _is_tradebook_header(canon):
                raw_headers = [str(c) for c in cells]
                raw_headers_line = record.line
                raw_headers_quotes = record.unquoted_quotes
            continue
        if not any(str(c).strip() for c in cells):
            continue
        data_records.append(record)
    found = raw_headers is not None
    if found and raw_headers is not None:
        strict_columns = {
            idx for idx, heading in enumerate(raw_headers)
            if _known_heading_position(heading) or heading_column_is_strict(heading)
        }
        validate_csv_rows(
            raw_headers,
            data_records,
            label="Zerodha tradebook",
            delimiter=",",
            heading_line=raw_headers_line,
            heading_quote_cells=raw_headers_quotes,
            strict_columns=strict_columns,
        )
        sections.append((raw_headers, data_records))
    return sections, detected_client_id, found, sample_rows


def _scan_workbook(
    wb: openpyxl.Workbook,
    *,
    read_only: bool,
    used_columns: dict[str, int] | None = None,
    used_rows: dict[str, int] | None = None,
) -> tuple[
    list[tuple[list[str], list[tuple[int, list[Any]]]]],
    str | None,
    bool,
    list[str],
    set[str],
]:
    sections: list[tuple[list[str], list[tuple[int, list[Any]]]]] = []
    detected_client_id: str | None = None
    found_header = False
    sample_rows: list[str] = []
    seen_norm_tokens: set[str] = set()

    for ws in wb.worksheets:
        if read_only and hasattr(ws, "reset_dimensions"):
            ws.reset_dimensions()
        raw_headers: list[str] | None = None
        data_records: list[tuple[int, list[Any]]] = []
        max_col = max((used_columns or {}).get(ws.title, 0), 1)
        max_row = (used_rows or {}).get(ws.title)
        if max_row is not None and max_row <= 0:
            continue
        for row_number, raw in enumerate(
            ws.iter_rows(
                min_col=1,
                max_col=max_col,
                max_row=max_row if max_row is not None else None,
                values_only=True,
            ),
            start=1,
        ):
            cells = list(raw)
            if raw_headers is None:
                if detected_client_id is None:
                    detected_client_id = _detect_client_id_in_cells(cells)
                non_empty = [str(c).strip() for c in cells if c is not None and str(c).strip()]
                if non_empty:
                    for c in non_empty:
                        seen_norm_tokens.add(_norm_header(c))
                    if len(sample_rows) < 5:
                        sample_rows.append(f"[{ws.title}] " + ", ".join(non_empty[:8]))
                canon = _canonical_headers(cells)
                if _is_tradebook_header(canon):
                    raw_headers = ["" if c is None else str(c) for c in cells]
                    found_header = True
                continue
            if not any(cells):
                continue
            data_records.append((row_number, cells))
        if raw_headers is not None:
            sections.append((raw_headers, data_records))

    return sections, detected_client_id, found_header, sample_rows, seen_norm_tokens


def _rows_from_xlsx_local(
    data: bytes,
) -> tuple[
    list[tuple[list[str], list[tuple[int, list[Any]]]]],
    str | None,
    bool,
    list[str],
]:
    sheet_names: list[str] = []
    checked = open_xlsx_checked(data, all_sheets=True, read_only=True)
    wb = checked.workbook
    assert wb is not None
    used_columns = checked.used_columns or {}
    used_rows = checked.used_rows or {}

    try:
        sheet_names = list(wb.sheetnames)
        sections, detected_client_id, found_header, sample_rows, seen_tokens = _scan_workbook(
            wb, read_only=True, used_columns=used_columns, used_rows=used_rows
        )
    except IngestionError:
        raise
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001 - a damaged sheet XML gets a plain read refusal
        raise IngestionError(f"Could not read the Excel file: {exc}") from exc
    finally:
        wb.close()

    if not found_header:
        # Fallback to standard workbook mode in case sparse/custom Console XLSX XML breaks read_only streaming.
        try:
            checked_full = open_xlsx_checked(data, all_sheets=True, read_only=False)
            wb_full = checked_full.workbook
            full_used = checked_full.used_columns or used_columns
            full_rows = checked_full.used_rows or used_rows
        except MemoryError:
            raise
        except Exception:  # noqa: BLE001 - fallback workbook also unreadable
            wb_full = None
            full_used = used_columns
            full_rows = used_rows
        if wb_full is not None:
            try:
                sheet_names = sheet_names or list(wb_full.sheetnames)
                sections2, cid2, found2, samples2, tokens2 = _scan_workbook(
                    wb_full, read_only=False, used_columns=full_used, used_rows=full_rows
                )
                if found2:
                    return sections2, cid2 or detected_client_id, True, samples2
                sample_rows = samples2 or sample_rows
                seen_tokens |= tokens2
            except IngestionError:
                raise
            except MemoryError:
                raise
            except Exception as exc:  # noqa: BLE001 - a damaged sheet XML gets a plain refusal
                raise IngestionError(f"Could not read the Excel file: {exc}") from exc
            finally:
                wb_full.close()

        if {"quantity_available", "average_price", "unrealized_p_l"} & seen_tokens or (
            "present_value" in seen_tokens and "unrealized_p_l_pct" in seen_tokens
        ):
            raise IngestionError(
                "This file looks like a Zerodha Holdings snapshot rather than a Tradebook. "
                "Please export your Tradebook from Zerodha Console → Reports → Tradebook (CSV or XLSX)."
            )
        if ({"entry_date", "exit_date"} <= seen_tokens) or ({"buy_value", "sell_value"} <= seen_tokens):
            raise IngestionError(
                "This file looks like a Zerodha Tax P&L / P&L report rather than a Tradebook. "
                "Please export your Tradebook from Zerodha Console → Reports → Tradebook (CSV or XLSX)."
            )

        diag_parts: list[str] = []
        if sheet_names:
            diag_parts.append(f"sheets={sheet_names}")
        if sample_rows:
            diag_parts.append("found rows: " + " | ".join(sample_rows[:3]))
        return sections, detected_client_id, False, diag_parts

    return sections, detected_client_id, found_header, sample_rows


def _rows_from_xlsx(
    data: bytes,
) -> tuple[
    list[tuple[list[str], list[tuple[int, list[Any]]]]],
    str | None,
    bool,
    list[str],
]:
    """Scan an Excel workbook in the limited child process (both tries use the checked opener)."""
    from chavanni.core.ingest.child_jobs import decode_scalar
    from chavanni.core.ingest.limited_child import XLSX_REFUSAL, run_limited_job

    raw = run_limited_job(
        "xlsx_zerodha",
        data,
        refusal_message=XLSX_REFUSAL,
    )
    value = decode_scalar(raw)
    if not isinstance(value, tuple) or len(value) != 4:
        raise IngestionError(XLSX_REFUSAL)
    return value  # type: ignore[return-value]


@dataclass(slots=True)
class _ZRow:
    line: int
    data: dict[str, Any]
    text_cells: list[str]
    unquoted_quotes: tuple[int, ...] = ()


def _known_heading_position(cell: object) -> bool:
    norm = _norm_header(cell)
    canon = HEADER_ALIASES.get(norm, norm)
    return canon in _KNOWN_TRADEBOOK_COLUMNS


def _is_trade_candidate(row: dict[str, Any]) -> bool:
    raw_symbol = str(row.get("symbol") or "").strip()
    if not raw_symbol:
        return False
    segment = str(row.get("segment") or "").strip().upper()
    if segment not in ALLOWED_SEGMENTS:
        return False
    trade_type = str(row.get("trade_type") or row.get("type") or "").strip().lower()
    if trade_type not in ("buy", "b", "sell", "s"):
        return False
    qty = _clean_decimal(row.get("quantity"))
    price = _clean_decimal(row.get("price"))
    if qty is None or price is None or qty <= Decimal("0") or price < Decimal("0"):
        return False
    try:
        _parse_date(row.get("trade_date") or row.get("order_execution_time"))
    except ValueError:
        return False
    return True


def _row_ref(indices: list[int], word: str) -> str:
    shown = ", ".join(str(i) for i in indices[:10])
    rest = len(indices) - 10
    more = f" and {rest} more" if rest > 0 else ""
    return f"{word}{'s' if len(indices) != 1 else ''} {shown}{more}"


def parse_zerodha_tradebook(
    data: bytes,
    *,
    is_xlsx: bool = False,
    filename: str | None = None,
) -> ParsedStatement:
    """Parse Zerodha Console equity/ETF tradebook CSV or XLSX."""
    if not data.strip():
        raise IngestionError("Zerodha tradebook file is empty.")

    if is_xlsx:
        sections, detected_client_id, found_header, diag = _rows_from_xlsx(data)
    else:
        sections, detected_client_id, found_header, diag = _rows_from_csv(data)

    if not found_header:
        extra = f" ({'; '.join(diag)})" if diag else ""
        raise IngestionError(
            "Zerodha tradebook header row not found (expected columns: symbol, "
            f"trade_date/order_execution_time, trade_type, quantity, price).{extra}"
        )

    if detected_client_id is None:
        detected_client_id = _extract_client_id_from_filename(filename)

    external_id = broker_external_id(
        detected_client_id, prefix="ZERODHA", fallback="ZERODHA-PRIMARY"
    )
    acc_key = account_key("demat", "Zerodha", external_id)

    row_word = "row" if is_xlsx else "line"
    parse_rows: list[tuple[_ZRow, list[int]]] = []
    empty_status_rows: list[tuple[int, str]] = []
    for raw_headers_in, records in sections:
        raw_headers = normalize_heading_cells(raw_headers_in)
        canon_headers = _canonical_headers(raw_headers)
        known_positions = {
            idx for idx, heading in enumerate(raw_headers) if _known_heading_position(heading)
        }
        rows_meta: list[_ZRow] = []
        for record in records:
            if isinstance(record, CsvRecord):
                line = record.line
                cells = list(record.cells)
                quotes = record.unquoted_quotes
            else:
                line, cells = record
                quotes = ()
            if not any(c is not None and str(c).strip() for c in cells):
                continue
            values: list[Any]
            if is_xlsx:
                values = list(cells)
            else:
                values = [str(c or "").strip() for c in cells]
            data: dict[str, Any] = {}
            for idx in range(min(len(canon_headers), len(values))):
                key = canon_headers[idx]
                if key and key not in data:
                    data[key] = values[idx]
            text_cells = ["" if c is None else str(c).strip() for c in cells]
            rows_meta.append(
                _ZRow(
                    line=line,
                    data=data,
                    text_cells=text_cells,
                    unquoted_quotes=quotes,
                )
            )
        status_rows = [
            StatusRow(
                number=row.line,
                cells=row.text_cells,
                trade=_is_trade_candidate(row.data),
            )
            for row in rows_meta
        ]
        status_result = detect_status_columns(
            raw_headers,
            status_rows,
            known_columns=known_positions,
        )
        for issue in status_result.issues:
            if issue.kind == "unknown":
                message = (
                    f"Zerodha tradebook {row_word} {issue.line}: the status "
                    f"{issue.text[:60]!r} in column {issue.column_label!r} is not known. "
                    'Use "Match the columns yourself" in the Inbox to answer what this status means.'
                )
            else:
                message = (
                    f"Zerodha tradebook {row_word} {issue.line}: column "
                    f"{issue.column_label!r} has a closed status next to other text "
                    f"({issue.text[:60]!r}). "
                    'Use "Match the columns yourself" in the Inbox to say whether these rows '
                    "are trades or left out."
                )
            raise ColumnMappingSuggestedError(message)
        status_columns = list(status_result.columns)
        if status_columns and any(row.unquoted_quotes for row in rows_meta):
            quote_rows = [
                CsvRecord(row.line, row.text_cells, row.unquoted_quotes)
                for row in rows_meta
                if row.unquoted_quotes
            ]
            validate_unquoted_quotes(
                raw_headers,
                quote_rows,
                label="Zerodha tradebook",
                strict_columns=set(status_columns),
                row_word=row_word,
            )
        for idx in status_columns:
            trade_rows = [row for row in rows_meta if _is_trade_candidate(row.data)]
            values = [
                (row, row.text_cells[idx] if idx < len(row.text_cells) else "")
                for row in trade_rows
            ]
            if any(value for _row, value in values) and any(
                not value for _row, value in values
            ):
                for row, value in values:
                    if not value:
                        symbol = str(row.data.get("symbol") or "").strip()
                        item = (row.line, symbol)
                        if item not in empty_status_rows:
                            empty_status_rows.append(item)
        for row in rows_meta:
            if str(row.data.get("symbol") or "").strip():
                parse_rows.append((row, status_columns))

    instruments: dict[str, ParsedInstrument] = {}
    staged_events: list[tuple[date, str, int, int, dict[str, Any]]] = []
    warnings: list[str] = []
    min_d: date | None = None
    max_d: date | None = None

    skipped_segments: dict[str, list[int]] = defaultdict(list)
    seen_trade_keys: set[tuple[str, str, str, date, str]] = set()
    intra_dups = 0
    malformed_rows = 0
    zero_price_rows = 0
    missing_isin_symbols: set[tuple[str, str]] = set()
    status_skips: dict[str, tuple[str, list[int]]] = {}

    for idx, (zrow, status_columns) in enumerate(parse_rows, start=1):
        line = zrow.line
        row = zrow.data
        raw_symbol = str(row.get("symbol") or "").strip().upper()
        if not raw_symbol:
            continue
        is_trade = _is_trade_candidate(row)
        closed_status = False
        if is_trade:
            for status_col in status_columns:
                raw_status = (
                    zrow.text_cells[status_col] if status_col < len(zrow.text_cells) else ""
                )
                if not raw_status:
                    continue
                display = " ".join(raw_status.split())
                suggestion = status_word_suggestion(display)
                if suggestion is None:
                    raw_heading = (
                        str(raw_headers[status_col]).strip()
                        if status_col < len(raw_headers)
                        else ""
                    )
                    label = " ".join(raw_heading.split())
                    where = (
                        f"in column {label!r}"
                        if label
                        else f"in column {status_col + 1}"
                    )
                    raise ColumnMappingSuggestedError(
                        f"Zerodha tradebook {row_word} {line}: the status "
                        f"{display[:60]!r} {where} is not known. "
                        'Use "Match the columns yourself" in the Inbox to answer what this status means.'
                    )
                if suggestion == "leave_out":
                    closed_status = True
                    key = norm_key(display)
                    if key not in status_skips:
                        status_skips[key] = (display[:60], [])
                    status_skips[key][1].append(line)
        if closed_status:
            continue
        too_long = next(
            (c for c in _USED_COLUMNS if len(str(row.get(c) or "")) > MAX_FIELD_CHARS), None
        )
        if too_long is not None:
            word = str(row.get("trade_type") or row.get("type") or "").strip().lower()
            if word in ("buy", "b", "sell", "s"):
                raise IngestionError(
                    f"Zerodha tradebook {row_word} {line}: {too_long} has more than "
                    f"{MAX_FIELD_CHARS} characters. Correct it and try again."
                )
            # A note below the table, not a trade.
            malformed_rows += 1
            warnings.append(
                f"{row_word.capitalize()} {line} ({raw_symbol[:40]}): skipped, "
                f"{too_long} is too long for a trade."
            )
            continue
        symbol = _normalize_symbol(raw_symbol)

        segment = str(row.get("segment") or "").strip().upper()
        if segment not in ALLOWED_SEGMENTS:
            skipped_segments[segment].append(line)
            continue

        trade_type = str(row.get("trade_type") or row.get("type") or "").strip().lower()
        if trade_type in ("buy", "b"):
            event_type = "BUY"
        elif trade_type in ("sell", "s"):
            event_type = "SELL"
        else:
            malformed_rows += 1
            warnings.append(
                f"{row_word.capitalize()} {line} ({symbol}): skipped unsupported "
                f"trade_type {trade_type!r}."
            )
            continue

        qty_dec = _clean_decimal(row.get("quantity"))
        price_dec = _clean_decimal(row.get("price"))
        if qty_dec is None or price_dec is None or qty_dec <= Decimal("0") or price_dec < Decimal("0"):
            malformed_rows += 1
            warnings.append(
                f"{row_word.capitalize()} {line} ({symbol}): skipped malformed quantity/price."
            )
            continue
        qty = abs(qty_dec)
        price = abs(price_dec)
        if price == Decimal("0"):
            zero_price_rows += 1

        try:
            t_date = _parse_date(row.get("trade_date") or row.get("order_execution_time"))
        except ValueError as exc:
            if "before 1900" in str(exc):
                raise IngestionError(
                    f"Zerodha tradebook {row_word} {line} ({symbol}): trade_date must be on or "
                    "after 1900-01-01."
                ) from exc
            malformed_rows += 1
            warnings.append(
                f"{row_word.capitalize()} {line} ({symbol}): skipped invalid trade_date."
            )
            continue

        exchange = str(row.get("exchange") or "NSE").strip().upper() or "NSE"
        isin = str(row.get("isin") or "").strip().upper() or None
        if isin is None:
            missing_isin_symbols.add((exchange, symbol))
        series = str(row.get("series") or "").strip().upper()
        trade_id = _clean_ref_id(row.get("trade_id"))
        order_id = _clean_ref_id(row.get("order_id"))
        exec_time = str(row.get("order_execution_time") or "").strip()
        amount = (qty * price).quantize(Decimal("0.01"))

        inst_key = isin or f"{exchange}:{symbol}"
        if trade_id:
            tkey = (exchange, event_type, inst_key, t_date, trade_id)
            if tkey in seen_trade_keys:
                intra_dups += 1
                continue
            seen_trade_keys.add(tkey)

        min_d = t_date if min_d is None or t_date < min_d else min_d
        max_d = t_date if max_d is None or t_date > max_d else max_d

        if inst_key not in instruments:
            kind, _reason = instrument_kind_for_row(
                isin=isin,
                name=symbol,
                ticker=symbol,
                segment=segment,
            )
            inst_exch = "AMFI" if segment == "MF" else exchange
            instruments[inst_key] = ParsedInstrument(
                instrument_key=inst_key,
                kind=kind,
                isin=isin,
                amfi_code=None,
                ticker=symbol,
                exchange=inst_exch,
                name=symbol,
            )

        dkey = compute_dedup_key(
            event_type=event_type,
            instrument_key=inst_key,
            trade_date=t_date,
            quantity=qty,
            amount=amount,
            external_ref=trade_id or None,
        )
        detail: dict[str, Any] = {
            "trade_id": trade_id,
            "order_id": order_id,
            "exchange": exchange,
            "_row_index": idx,
        }
        if segment:
            detail["segment"] = segment
        if series:
            detail["series"] = series
        if exec_time:
            detail["order_execution_time"] = exec_time

        staged_events.append(
            (
                t_date,
                exec_time,
                0 if event_type == "BUY" else 1,
                idx,
                {
                    "inst_key": inst_key,
                    "event_type": event_type,
                    "trade_date": t_date,
                    "quantity": qty,
                    "price": price,
                    "amount": amount,
                    "dedup_key": dkey,
                    "detail": detail,
                    "description": f"Zerodha {event_type} {symbol}",
                },
            )
        )

    # Sort chronologically (and BUY before SELL for same timestamp) before assigning occurrence_index
    staged_events.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
    seen_occ: dict[str, int] = defaultdict(int)
    events: list[ParsedEvent] = []
    for _, _, _, _, payload in staged_events:
        dkey = payload["dedup_key"]
        occ = seen_occ[dkey]
        seen_occ[dkey] += 1
        events.append(
            ParsedEvent(
                account_key=acc_key,
                instrument_key=payload["inst_key"],
                event_type=payload["event_type"],
                trade_date=payload["trade_date"],
                settle_date=None,
                quantity=payload["quantity"],
                price=payload["price"],
                amount=payload["amount"],
                dedup_key=dkey,
                occurrence_index=occ,
                detail=payload["detail"],
                description=payload["description"],
            )
        )

    if status_skips:
        total_skipped = sum(len(indices) for _label, indices in status_skips.values())
        bits = []
        for label, indices in status_skips.values():
            bits.append(f"{label} ({_row_ref(indices, row_word)})")
        warnings.append(
            f"Left out {total_skipped} row(s) with a closed order status: {'; '.join(bits)}."
        )
    if empty_status_rows:
        empty_status_rows.sort()
        shown = ", ".join(
            f"{row_word} {line} ({symbol})" if symbol else f"{row_word} {line}"
            for line, symbol in empty_status_rows[:10]
        )
        rest = len(empty_status_rows) - 10
        more = f" and {rest} more" if rest > 0 else ""
        warnings.append(
            f"Status is empty on {shown}{more}; those rows were imported."
        )
    if skipped_segments:
        seg_txt = ", ".join(
            f"{k}:{len(indices)} {_row_ref(indices, row_word)}"
            for k, indices in sorted(skipped_segments.items())
        )
        total_skip = sum(len(indices) for indices in skipped_segments.values())
        warnings.append(
            f"Skipped {total_skip} non-delivery segment row(s) ({seg_txt}); only EQ/MF/delivery rows are imported."
        )
    if intra_dups:
        warnings.append(f"Skipped {intra_dups} duplicate row(s) sharing an identical trade_id inside the file.")
    if malformed_rows:
        warnings.append(f"Total malformed rows skipped: {malformed_rows}.")
    if zero_price_rows:
        warnings.append(f"{zero_price_rows} row(s) had zero execution price; verify cost basis.")
    if missing_isin_symbols:
        by_exchange: dict[str, list[str]] = defaultdict(list)
        for exchange, symbol in sorted(missing_isin_symbols):
            by_exchange[exchange].append(symbol)
        for exchange, symbols in sorted(by_exchange.items()):
            ticker_list = ", ".join(symbols)
            exchange_tickers = ", ".join(f"{exchange}:{symbol}" for symbol in symbols)
            warnings.append(
                f"No ISIN was supplied for {ticker_list} on {exchange}. Tracker will identify "
                f"the instrument using the {exchange} exchange ticker(s) instead ({exchange_tickers}). "
                "Check the instrument details before committing; ticker matches are less unique "
                "than ISINs."
            )

    accounts = [
        ParsedAccount(
            account_key=acc_key,
            kind="demat",
            institution="Zerodha",
            external_id=external_id,
            detected_pan=None,
            coverage_start=min_d,
            coverage_end=max_d,
        )
    ]
    return ParsedStatement(
        source_kind="zerodha_tradebook",
        parser_version=PARSER_VERSION,
        accounts=accounts,
        instruments=instruments,
        events=events,
        snapshots=[],
        warnings=warnings,
    )


NAME = "zerodha"


def _is_tradebook_csv_head(head: str) -> bool:
    return (
        ("symbol" in head or "trading symbol" in head or "scrip" in head)
        and (
            "trade_date" in head
            or "trade date" in head
            or "trade-date" in head
            or "order_execution_time" in head
            or "execution time" in head
        )
        and (
            "trade_type" in head
            or "trade type" in head
            or "buy/sell" in head
        )
        and ("quantity" in head or "qty" in head)
        and "price" in head
    )


def detect(data: bytes, filename: str, source_kind: str | None = None) -> Detection | None:
    lower = filename.lower()
    if source_kind is not None:
        if source_kind in ("zerodha_xlsx", "zerodha_tradebook"):
            return Detection(NAME, f"source_kind is '{source_kind}'", 1.0)
        return None
    if lower.endswith(".xlsx"):
        return Detection(NAME, "filename ends with .xlsx", 0.8)
    if lower.endswith(".xls"):
        return Detection(NAME, "filename ends with .xls", 0.8)
    if lower.endswith(".csv") or lower.endswith(".txt"):
        head = data[:32768].decode("utf-8-sig", errors="replace").lower()
        if _is_tradebook_csv_head(head):
            return Detection(NAME, "tradebook CSV header found", 0.6)
    return None


def parse(
    data: bytes,
    filename: str | None = None,
    password: str | None = None,
    source_kind: str | None = None,
) -> ParsedStatement:
    lower_name = (filename or "").lower()
    kind = source_kind.strip().lower() if source_kind and source_kind.strip() else None
    if kind == "zerodha_xlsx":
        return parse_zerodha_tradebook(data, is_xlsx=True, filename=filename)
    if kind == "zerodha_tradebook":
        is_xlsx = lower_name.endswith(".xlsx") or data[:4] == b"PK\x03\x04"
        return parse_zerodha_tradebook(data, is_xlsx=is_xlsx, filename=filename)
    if lower_name.endswith(".xlsx"):
        return parse_zerodha_tradebook(data, is_xlsx=True, filename=filename)
    if lower_name.endswith(".xls"):
        if data[:4] == b"PK\x03\x04":
            return parse_zerodha_tradebook(data, is_xlsx=True, filename=filename)
        raise IngestionError(
            "Legacy .xls format is not supported directly. Please download/save as .xlsx or .csv from Zerodha Console."
        )
    return parse_zerodha_tradebook(data, is_xlsx=False, filename=filename)


PARSER = Parser(NAME, detect, parse)
