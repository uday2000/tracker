"""Column-mapped import for unknown CSV and XLSX files (issue #40).

One more parser: a table plus a saved or chosen column mapping becomes the same ParsedStatement
as the Chavanni CSV parser. Accounts, preview, duplicates, conflicts, commit, undo, re-read and
the ledger archive are the ordinary pipeline. Nothing here guesses: dates, numbers, words and
instrument names are asked about when unclear.
"""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal, DecimalException, localcontext
from typing import Any

from chavanni.core.clock import today_ist
from chavanni.core.ingest.accounts import (
    account_key,
    normalize_account_name,
    normalize_reported_account,
)
from chavanni.core.ingest.instrument_kind import instrument_kind_for_row
from chavanni.core.ingest.models import (
    MAX_FIELD_CHARS,
    IngestionError,
    ParsedAccount,
    ParsedEvent,
    ParsedInstrument,
    ParsedStatement,
    compute_dedup_key,
)
from chavanni.core.ingest.parsers.csv_guard import (
    heading_column_is_strict,
    validate_unquoted_quotes,
)
from chavanni.core.ingest.parsers.interface import Detection, Parser
from chavanni.core.ingest.parsers.mapped_columns import (
    ALLOWED_MEANINGS,
    FIELDS,
    NAME,
    PARSER_VERSION,
    SINGLE_FIELDS,
    SOURCE_KIND,
    TYPE_SOURCES,
    LoadedTable,
    RawRow,
    _as_bool,
    _candidates_for,
    _catalogue_index,
    _CatalogueEntry,
    _cell,
    _classify_date,
    _col_index,
    _date_for_order,
    _DateCell,
    _default_mapping,
    _entry_dict,
    _Errors,
    _format_date_sample,
    _infer_date_cell_is_excel,
    _is_footnote_row,
    _is_total_row,
    _merge_mapping,
    _money_text,
    _norm_key,
    _number_error_message,
    _number_lookup,
    _plain_dec,
    _quoted,
    _resolve_date_order,
    _saved_payload,
    _suggest_fields,
    _suggest_word,
    _type_word_restricted,
    delete_saved_mapping,
    find_saved_mapping,
    list_saved_mappings,
    load_table,
    save_mapping,
)
from chavanni.core.ingest.parsers.mapped_columns import parse_mapped_number as parse_mapped_number
from chavanni.core.ingest.parsers.status_columns import (
    StatusRow,
    detect_status_columns,
)
from chavanni.core.ingest.parsers.status_columns import (
    looks_like_status_heading as _looks_like_status_heading,
)
from chavanni.core.ingest.parsers.status_columns import status_word_known as _status_word_known
from chavanni.core.ingest.parsers.status_columns import (
    status_word_suggestion as _status_word_suggestion,
)
from chavanni.core.ledger.disclosure_rows import valid_isin
from chavanni.core.ledger.mutations import (
    check_event_decimal_bounds,
    validate_event_values,
)


@dataclass(frozen=True, slots=True)
class MappingParseContext:
    """Context passed by the import pipeline to the mapping parser."""

    conn: sqlite3.Connection | None = None
    mapping: Mapping[str, Any] | None = None
    saved_mapping: bool = False


_CUT_MARK = " (text cut)"


def _cut_cell(text: str) -> str:
    if len(text) <= MAX_FIELD_CHARS:
        return text
    if _status_word_known(text):
        # Only a known status word and blanks or punctuation, as after a stray quotation mark:
        # it keeps its meaning.
        return _norm_key(text)
    # The mark keeps the start of a longer text from passing for a known word such as "Complete".
    return text[: MAX_FIELD_CHARS - len(_CUT_MARK)] + _CUT_MARK


class MappingQuestionsError(IngestionError):
    """A saved or supplied mapping still has questions or errors to answer."""

    def __init__(
        self,
        missing: list[str],
        *,
        errors: list[str] | None = None,
        error_count: int = 0,
        from_saved: bool = False,
    ) -> None:
        self.missing = list(missing)
        self.errors = list(errors or [])
        self.error_count = int(error_count or len(self.errors))
        self.from_saved = from_saved
        parts: list[str] = []
        if self.errors:
            parts.extend(self.errors)
            rest = self.error_count - len(self.errors)
            if rest > 0:
                parts.append(f"... and {rest} more error{'' if rest == 1 else 's'}.")
        if self.missing:
            parts.append("Column mapping needs answers:")
            parts.extend(f"  - {m}" for m in self.missing)
        super().__init__("\n".join(parts) or "Column mapping needs answers.")


def _evaluate(
    conn: sqlite3.Connection | None,
    table: LoadedTable,
    mapping: dict[str, Any],
    *,
    from_saved: bool = False,
    saved_fit: bool = False,
) -> tuple[dict[str, Any], ParsedStatement | None]:
    """Work out questions, errors, sample rows, and (when complete) the ParsedStatement."""
    errors = _Errors()
    missing: list[str] = []
    warnings: list[str] = []
    columns = list(table.columns)
    declared_columns = mapping.get("columns")
    if isinstance(declared_columns, list) and declared_columns and [
        str(c) for c in declared_columns
    ] != columns:
        errors.add("This column mapping was made for different columns. Match the columns again.")
    fields_raw = mapping.get("fields")
    fields: list[str] = []
    if not isinstance(fields_raw, list) or len(fields_raw) != len(columns):
        errors.add("The column mapping does not cover every column in this file.")
        fields = ["ignore"] * len(columns)
    else:
        for idx, raw_field in enumerate(fields_raw):
            value = str(raw_field or "").strip().lower()
            if value in ("", "none", "not used", "ignore"):
                value = "ignore"
            if value not in FIELDS and value != "ignore":
                errors.add(f"Column {_quoted(columns[idx])}: unknown meaning.")
                value = "ignore"
            fields.append(value)
    counts = Counter(f for f in fields if f != "ignore")
    for field_name, count in counts.items():
        if field_name in SINGLE_FIELDS and count > 1:
            errors.add(
                f"The {field_name.replace('_', ' ').title()} meaning is given to more than one column."
            )
    col = {
        name: _col_index(fields, name)[0] if _col_index(fields, name) else None
        for name in FIELDS
    }
    fee_cols = _col_index(fields, "fees")
    date_col = col["date"]
    date_heading = columns[date_col] if date_col is not None else "Date"
    type_col = col["type"]
    name_col = col["name"]
    isin_col = col["isin"]
    ticker_col = col["ticker"]
    quantity_col = col["quantity"]
    buy_qty_col = col["buy_quantity"]
    sell_qty_col = col["sell_quantity"]
    price_col = col["price"]
    amount_col = col["amount"]
    stt_col = col["stt"]
    txn_col = col["transaction_id"]
    account_col = col["account"]

    # Names and codes are repeated in questions, messages and entries, so cut very long ones before
    # anything uses them, also in columns without a meaning (an order status is read from those).
    # A cut cell of a column with a meaning blocks the import below if its row is one to import.
    cut_cells: dict[int, int] = {}
    rows: list[RawRow] = []
    for row in table.rows:
        long_cols = [idx for idx, text in enumerate(row.cells) if len(text) > MAX_FIELD_CHARS]
        if long_cols:
            used = [idx for idx in long_cols if idx < len(fields) and fields[idx] != "ignore"]
            if used:
                cut_cells[row.row_number] = used[0]
            row = replace(row, cells=[_cut_cell(text) for text in row.cells])
        rows.append(row)
    table = replace(table, rows=rows)

    # Required mappings.
    if date_col is None:
        missing.append("Choose the Date column.")
    if name_col is None and isin_col is None and ticker_col is None:
        missing.append("Choose a Name, ISIN or Ticker column.")
    if price_col is None and amount_col is None:
        missing.append("Choose a Price or Amount column.")
    if not str(mapping.get("account_name") or "").strip():
        missing.append("Enter an account name.")
    else:
        try:
            normalize_account_name(mapping.get("account_name"))
        except IngestionError as exc:
            errors.add(str(exc))
    requested_kind = str(mapping.get("kind") or "").strip().lower() or None
    if requested_kind not in ("shares_etf", "mutual_fund"):
        missing.append("Choose the kind of holdings in this file: shares or ETFs, or mutual funds.")
        requested_kind = None

    requested_type_source = str(mapping.get("type_source") or "").strip().lower() or None
    type_source: str | None
    if type_col is not None:
        type_source = "column"
    elif requested_type_source in ("quantity_sign", "buy_sell_columns", "all_purchases"):
        type_source = requested_type_source
    else:
        type_source = None
        missing.append(
            "Choose how to tell a buy from a sell: the sign of the Quantity column, separate "
            "Buy and Sell quantity columns, or that all rows are purchases."
        )
    if type_source == "buy_sell_columns":
        if buy_qty_col is None or sell_qty_col is None:
            missing.append("Choose both a Buy quantity and a Sell quantity column.")
    elif quantity_col is None:
        missing.append("Choose the Quantity column.")

    today = today_ist()
    row_left_cache: dict[int, str | None] = {}
    date_cell_cache: dict[int, _DateCell] = {}
    date_cell_is_excel: dict[int, bool] = {}
    date_text_cache: dict[str, _DateCell] = {}
    number_cache: dict[str, tuple[Decimal | None, str | None]] = {}
    seen_data = False

    def _qty_has_value(raw: str) -> bool:
        if not raw or not raw.strip():
            return False
        parsed, err = _number_lookup(raw, number_cache)
        return not (err is None and parsed is not None and parsed == 0)
    for row in table.rows:
        n = row.row_number
        nonempty = [c.strip() for c in row.cells if c.strip()]
        if not nonempty:
            row_left_cache[n] = "Empty row"
            continue
        total_kind = _is_total_row(row, date_col)
        if total_kind is not None:
            row_left_cache[n] = total_kind
            continue
        if _is_footnote_row(row, date_col, seen_data):
            row_left_cache[n] = "Footnote"
            continue
        row_left_cache[n] = None
        seen_data = True
        if date_col is not None:
            raw_date_cache = _cell(row, date_col)
            if raw_date_cache:
                date_cell_cache[n] = date_text_cache.setdefault(
                    raw_date_cache, _classify_date(raw_date_cache)
                )
            date_cell_is_excel[n] = _infer_date_cell_is_excel(row, date_col)

    # Order-status columns that would otherwise be silently ignored.
    supplied_status_raw = (
        mapping.get("status_words")
        if isinstance(mapping.get("status_words"), Mapping)
        else {}
    )
    status_rows = [
        StatusRow(
            number=row.row_number,
            cells=[_cell(row, idx) for idx in range(len(columns))],
            trade=row_left_cache.get(row.row_number) is None,
        )
        for row in table.rows
    ]
    status_result = detect_status_columns(
        columns,
        status_rows,
        known_columns={idx for idx, field in enumerate(fields) if field != "ignore"},
    )
    for issue in status_result.issues:
        if issue.kind == "mixed" and not _looks_like_status_heading(
            columns[issue.column_index]
        ):
            where = (
                f"CSV line {issue.line}" if table.kind == "csv" else f"Excel row {issue.line}"
            )
            errors.add(
                f"{where}: column {_quoted(issue.column_label)} has a closed status next to "
                f"other text in this cell ({_quoted(issue.text)}). "
                'Use "Match the columns yourself" to say whether these rows are trades or '
                "left out."
            )
    status_columns = list(status_result.columns)
    strict_scan = {
        idx for idx, field_name in enumerate(fields) if field_name not in ("ignore", "name")
    }
    strict_scan |= {
        idx for idx, heading in enumerate(columns) if heading_column_is_strict(heading)
    }
    strict_scan |= set(status_columns)
    validate_unquoted_quotes(
        columns,
        table.rows,
        label="CSV" if table.kind == "csv" else "Excel",
        strict_columns=strict_scan,
        row_word="line" if table.kind == "csv" else "row",
    )
    status_questions: list[dict[str, Any]] = []
    status_meaning: dict[tuple[int, str], str | None] = {}
    status_word_display: dict[tuple[int, str], str] = {}
    output_status_words: dict[str, dict[str, str]] = {}
    for idx in status_columns:
        heading = columns[idx]
        counts_words: Counter[str] = Counter()
        display_words: dict[str, str] = {}
        for row in table.rows:
            if row_left_cache.get(row.row_number) is not None:
                continue
            raw_word = _cell(row, idx)
            if not raw_word:
                continue
            key = " ".join(raw_word.split()).casefold()
            counts_words[key] += 1
            display_words.setdefault(key, " ".join(raw_word.split()))
        supplied_col_raw = supplied_status_raw.get(heading)
        supplied_col: dict[str, Any] = {}
        if isinstance(supplied_col_raw, Mapping):
            for k, v in supplied_col_raw.items():
                supplied_col[" ".join(str(k).split()).casefold()] = v
        word_list: list[dict[str, Any]] = []
        out_words: dict[str, str] = {}
        for key, count in counts_words.items():
            display = display_words[key]
            status_word_display[(idx, key)] = display
            suggested = _status_word_suggestion(display)
            if key in supplied_col:
                value = str(supplied_col[key]).strip().lower()
                if value not in ("use", "leave_out"):
                    value = None
                if from_saved and suggested == "leave_out" and value == "use":
                    # A saved "use" answer must never turn a closed word into a trade silently.
                    value = None
            else:
                value = suggested
            if value is None:
                missing.append(
                    f"Choose whether {_quoted(display)} in column {_quoted(heading)} means "
                    "use these rows or leave these rows out."
                )
            else:
                out_words[display] = value
            status_meaning[(idx, key)] = value
            word_list.append(
                {
                    "word": display,
                    "count": count,
                    "value": value,
                    "suggested": suggested,
                    "allowed": ["use", "leave_out"],
                }
            )
        if out_words:
            output_status_words[heading] = out_words
        status_questions.append(
            {"column_index": idx, "column": heading, "words": word_list}
        )
    row_status_action: dict[int, str | None] = {}
    row_status_reason: dict[int, str] = {}
    for row in table.rows:
        n = row.row_number
        if row_left_cache.get(n) is not None:
            continue
        pending = False
        skip_reasons: list[str] = []
        for idx in status_columns:
            raw_word = _cell(row, idx)
            if not raw_word:
                continue
            key = " ".join(raw_word.split()).casefold()
            meaning = status_meaning.get((idx, key))
            if meaning is None:
                pending = True
            elif meaning == "leave_out":
                display = status_word_display.get((idx, key), raw_word)
                skip_reasons.append(f"Order status: {display}")
        row_status_action[n] = "pending" if pending else ("skip" if skip_reasons else None)
        if skip_reasons:
            row_status_reason[n] = skip_reasons[0]

    empty_status_rows: list[int] = []
    for idx in status_columns:
        filled = []
        for row in table.rows:
            if row_left_cache.get(row.row_number) is not None:
                continue
            filled.append((row.row_number, bool(_cell(row, idx))))
        if any(has for _n, has in filled) and any(not has for _n, has in filled):
            for number, has in filled:
                if not has and number not in empty_status_rows:
                    empty_status_rows.append(number)
    if empty_status_rows:
        empty_status_rows.sort()
        word = "line" if table.kind == "csv" else "row"
        shown = ", ".join(str(n) for n in empty_status_rows[:10])
        rest = len(empty_status_rows) - 10
        more = f" and {rest} more" if rest > 0 else ""
        warnings.append(
            f"Status is empty on {word}{'s' if len(empty_status_rows) != 1 else ''} "
            f"{shown}{more}; those rows were imported."
        )

    # Word questions from the type column.
    word_counts: Counter[str] = Counter()
    word_display: dict[str, str] = {}
    if type_col is not None:
        for row in table.rows:
            n = row.row_number
            if row_left_cache.get(n) is not None or row_status_action.get(n) is not None:
                continue
            raw_word = _cell(row, type_col)
            if raw_word:
                key = " ".join(raw_word.split()).casefold()
                word_counts[key] += 1
                word_display.setdefault(key, " ".join(raw_word.split()))
    supplied_words_raw = mapping.get("words") if isinstance(mapping.get("words"), Mapping) else {}
    supplied_words: dict[str, tuple[str, Any]] = {}
    for k, v in supplied_words_raw.items():
        nk = " ".join(str(k).split()).casefold()
        supplied_words[nk] = (str(k), v)
    effective_words: dict[str, str] = {}
    word_questions: list[dict[str, Any]] = []
    restricted_present = False
    if type_col is not None:
        for key, count in word_counts.items():
            display = word_display.get(key, key)
            restricted = _type_word_restricted(display)
            suggested = _suggest_word(display)
            if key in supplied_words:
                value = supplied_words[key][1]
                value = str(value).strip().lower() if value is not None else None
                if value not in ALLOWED_MEANINGS:
                    value = None
            else:
                value = suggested
            if restricted:
                restricted_present = True
                if value is not None and value != "leave_out":
                    errors.add(
                        f"Type word {_quoted(display)} can only be left out; add it by hand under "
                        "Holdings → Add transaction or as a corporate action."
                    )
                    value = None
            if value is None:
                missing.append(
                    f"Choose what the type word {_quoted(display)} means: Buy, Sell, or leave "
                    "these rows out."
                )
            else:
                effective_words[display] = value
            note = None
            if restricted:
                note = (
                    "Switches, dividends, bonuses and splits can only be left out. Add switches "
                    "and dividends by hand under Holdings → Add transaction, and bonuses or "
                    "splits as corporate actions."
                )
            word_questions.append(
                {
                    "word": display,
                    "count": count,
                    "value": value,
                    "suggested": suggested,
                    "restricted": restricted,
                    "allowed": ["leave_out"] if restricted else ["buy", "sell", "leave_out"],
                    "note": note,
                }
            )
    word_meaning_by_key = {
        key: effective_words.get(word_display.get(key, key)) for key in word_counts
    }

    # Row categories and early left-out counts.
    total_counts: dict[str, int] = {}

    def _bump(reason: str, count: int = 1) -> None:
        if count:
            total_counts[reason] = total_counts.get(reason, 0) + count

    active_rows: list[tuple[RawRow, str | None, int | None, int | None]] = []
    for row in table.rows:
        n = row.row_number
        left_reason = row_left_cache.get(n, "Empty row")
        if left_reason is not None:
            _bump(left_reason)
            continue
        status_action = row_status_action.get(n)
        if status_action == "skip":
            _bump(row_status_reason.get(n, "Order status left out"))
            continue
        if status_action == "pending":
            continue
        if type_col is not None:
            raw_word = _cell(row, type_col)
            if not raw_word:
                errors.add(f"Row {n}, {columns[type_col]}: the type is blank.")
                continue
            key = " ".join(raw_word.split()).casefold()
            meaning = word_meaning_by_key.get(key)
            if meaning is None:
                continue
            if meaning == "leave_out":
                _bump(word_display.get(key, raw_word))
                continue
            active_rows.append((row, "BUY" if meaning == "buy" else "SELL", None, None))
        else:
            if type_source is None:
                continue
            active_rows.append((row, None, None, None))

    for row, _ft, _q, _b in active_rows:
        if row.row_number in cut_cells:
            errors.add(
                f"Row {row.row_number}, {columns[cut_cells[row.row_number]]}: the text has more "
                f"than {MAX_FIELD_CHARS} characters."
            )

    # Date order resolution uses rows that are not already left out.
    date_rows: list[RawRow] = []
    for row in table.rows:
        n = row.row_number
        if row_left_cache.get(n) is not None:
            continue
        if row_status_action.get(n) is not None:
            continue
        if type_col is not None:
            raw_word = _cell(row, type_col)
            key = " ".join(raw_word.split()).casefold() if raw_word else ""
            if key and word_meaning_by_key.get(key) == "leave_out":
                continue
        date_rows.append(row)
    requested_order = mapping.get("date_order")
    requested_order = str(requested_order).lower() if requested_order else None
    date_order, date_question, date_missing = _resolve_date_order(
        table,
        date_rows,
        date_col,
        date_heading,
        requested_order,
        bool(mapping.get("_date_order_from_saved")),
        errors,
        date_cell_cache,
    )
    missing.extend(date_missing)
    if not date_question.get("needed"):
        date_question["value"] = date_order
    if table.kind == "excel" and date_col is not None:
        real_dates = [
            row
            for row in date_rows
            if date_cell_is_excel.get(row.row_number)
            and date_cell_cache.get(row.row_number)
            and date_cell_cache[row.row_number].kind != "invalid"
        ]
        text_dates = [
            row
            for row in date_rows
            if not date_cell_is_excel.get(row.row_number)
            and date_cell_cache.get(row.row_number)
            and date_cell_cache[row.row_number].kind != "invalid"
        ]
        if real_dates and text_dates:
            r1, r2 = real_dates[0], text_dates[0]
            warnings.append(
                f"The {date_heading} column has both Excel dates (row {r1.row_number}: "
                f"{_quoted(_cell(r1, date_col))}) and dates stored as text (row "
                f"{r2.row_number}: {_quoted(_cell(r2, date_col))}); check the day and month order."
            )

    # One catalogue index per request.
    index = _catalogue_index(conn, requested_kind)
    effective_instruments: dict[str, dict[str, Any]] = {}

    # Only a share known under a different ISIN conflicts; one held without an ISIN is the same one.
    def _ticker_conflicts(ticker: str, clean_isin: str) -> bool:
        if not ticker or not clean_isin:
            return False
        return any(
            entry.isin and entry.isin != clean_isin
            for entry in index.by_ticker.get(_norm_key(ticker), [])
        )

    def _name_conflicts(name: str, clean_isin: str) -> bool:
        if not name or not clean_isin:
            return False
        return any(
            entry.isin and entry.isin != clean_isin
            for entry in index.by_name.get(_norm_key(name), [])
        )
    supplied_instruments_raw = (
        mapping.get("instruments") if isinstance(mapping.get("instruments"), Mapping) else {}
    )
    for k, v in supplied_instruments_raw.items():
        if isinstance(v, Mapping):
            effective_instruments[str(k)] = dict(v)

    # Register every non-ISIN instrument question, even when it already has an answer.
    instrument_questions: dict[str, dict[str, Any]] = {}
    row_instrument_key: dict[int, str] = {}
    if name_col is not None or ticker_col is not None:
        for row, _ft, _q, _b in active_rows:
            n = row.row_number
            row_isin = _cell(row, isin_col).upper() if isin_col is not None else ""
            if row_isin:
                continue
            row_ticker = _cell(row, ticker_col).upper() if ticker_col is not None else ""
            row_name = _cell(row, name_col) if name_col is not None else ""
            if not row_ticker and not row_name:
                continue
            if row_ticker:
                source, label = "ticker", row_ticker
                key_core = _norm_key(row_ticker)
            else:
                source, label = "name", row_name
                key_core = _norm_key(row_name)
            key = f"{source}:{key_core}" if key_core else f"{source}:raw:{label.casefold()}"
            row_instrument_key[n] = key
            q = instrument_questions.get(key)
            if q is None:
                q = {
                    "key": key,
                    "label": label,
                    "source": source,
                    "count": 0,
                    "candidates": [],
                    "value": None,
                }
                instrument_questions[key] = q
            q["count"] += 1
    for key, q in instrument_questions.items():
        label = q["label"]
        source = q["source"]
        supplied = effective_instruments.get(key)
        value: dict[str, Any] | None = None
        exact_matches: list[_CatalogueEntry] = []
        if isinstance(supplied, Mapping) and (
            supplied.get("isin") or supplied.get("existing")
        ):
            value = dict(supplied)
            effective_instruments[key] = value
        elif not saved_fit and requested_kind is not None:
            norm = _norm_key(label)
            if source == "ticker":
                exact_matches = index.by_ticker.get(norm, [])
            else:
                exact_matches = index.by_name.get(norm, [])
            if len(exact_matches) == 1:
                value = _entry_dict(exact_matches[0])
                effective_instruments[key] = value
        q["value"] = value
        q["candidates"] = _candidates_for(label, index, exact_matches)
        raw_isin = str((value or {}).get("isin") or "").strip().upper()
        if value is None:
            missing.append(f"Choose the instrument for {_quoted(label)} or enter its ISIN.")
        elif raw_isin and len(raw_isin) < 12:
            # A half-typed ISIN is not an error; keep the partial value and ask for the rest.
            value = {**value, "isin": raw_isin}
            q["value"] = value
            effective_instruments[key] = value
            missing.append(
                f"Enter the full 12-character ISIN for {_quoted(label)} or choose a candidate."
            )
        elif raw_isin:
            clean_isin = valid_isin(raw_isin)
            if clean_isin is None:
                errors.add(
                    f"ISIN for {_quoted(label)}: {_quoted(raw_isin)} isn't a valid ISIN."
                )
            else:
                value = {**value, "isin": clean_isin}
                q["value"] = value
                effective_instruments[key] = value
        elif not value.get("existing"):
            missing.append(f"Choose the instrument for {_quoted(label)} or enter its ISIN.")
    instrument_questions_list = list(instrument_questions.values())

    # Amount basis is inferred from the raw table before instrument/account resolution so the
    # panel can preselect it on the first request, even while other questions are still open.
    has_charge_columns = bool(fee_cols) or stt_col is not None
    amount_basis = (
        mapping.get("amount_basis")
        if mapping.get("amount_basis") in ("before_charges", "after_charges")
        else None
    )
    basis_supplied = bool(mapping.get("_amount_basis_supplied")) and amount_basis is not None
    charges_are_credits = _as_bool(mapping.get("charges_are_credits"))

    def _any_nonzero_charge() -> bool:
        for row, _forced, _q, _b in active_rows:
            for charge_col in (*fee_cols, *((stt_col,) if stt_col is not None else ())):
                raw_charge = _cell(row, charge_col)
                if not raw_charge:
                    continue
                value, _err = _number_lookup(raw_charge, number_cache)
                if value is None or value != 0:
                    return True
        return False

    basis_needed = (
        amount_col is not None and has_charge_columns and _any_nonzero_charge()
    )
    basis_error = False

    def _tolerance(qty_v: Decimal, price_v: Decimal) -> Decimal:
        return qty_v * Decimal("0.00005") + price_v * Decimal("0.0005") + Decimal("0.01")

    def _rounding_tolerance(qty_v: Decimal, price_v: Decimal) -> Decimal:
        exponent = price_v.as_tuple().exponent
        if not isinstance(exponent, int):
            exponent = -2
        step = Decimal(1).scaleb(exponent)
        return qty_v * (step / 2) + Decimal("0.01")

    def _negative_sales_convention(
        rows: list[dict[str, Any]],
    ) -> bool:
        """Whether this file proves its negative sale amounts are gross, not net below zero.

        A minus is the normal sign for sales only when there are at least two sales, every sale
        with an amount is negative, and at least one sale has an amount bigger than its charges
        (so it cannot be a net amount that went below zero). Otherwise each row is read as main
        does. With a price column the price decides between the two readings anyway.
        """
        sales = [
            r
            for r in rows
            if r["event_type"] == "SELL" and r.get("amount") is not None
        ]
        return (
            len(sales) >= 2
            and all(r["amount"] < 0 for r in sales)
            and any(abs(r["amount"]) > Decimal(str(r.get("charges", 0))) for r in sales)
        )

    def _trade_for_basis(
        event_type: str,
        amount_v: Decimal,
        charges_v: Decimal,
        basis: str,
        *,
        sales_negative: bool = False,
    ) -> Decimal:
        """The trade value. Many files show purchases (or sales) as negative amounts, so the sign
        only counts for a sale whose charges were more than its value, or when another sale in the
        file shows the negative-sales convention.
        """
        if basis != "after_charges":
            return abs(amount_v)
        if event_type == "BUY":
            return abs(amount_v) - charges_v
        if sales_negative and amount_v < 0:
            return abs(amount_v) + charges_v
        return amount_v + charges_v if amount_v + charges_v > 0 else abs(amount_v) + charges_v

    def _trade_matches_price(
        event_type: str,
        qty_v: Decimal,
        price_v: Decimal,
        trade: Decimal,
        tol: Decimal,
    ) -> bool:
        expected = qty_v * price_v
        if abs(trade - expected) <= tol:
            return True
        return bool(
            requested_kind == "mutual_fund"
            and event_type == "BUY"
            and expected <= trade <= expected + (expected * Decimal("0.00005")) + tol
        )

    def _fits_basis_row(
        event_type: str,
        qty_v: Decimal,
        price_v: Decimal,
        amount_v: Decimal,
        charges_v: Decimal,
        basis: str,
        *,
        sales_negative: bool = False,
    ) -> bool:
        tol = _rounding_tolerance(qty_v, price_v)
        readings = {
            _trade_for_basis(
                event_type, amount_v, charges_v, basis, sales_negative=False
            ),
            _trade_for_basis(
                event_type, amount_v, charges_v, basis, sales_negative=sales_negative
            ),
        }
        return any(
            _trade_matches_price(event_type, qty_v, price_v, trade, tol)
            for trade in readings
        )

    qty_heading_for_col = columns[quantity_col] if quantity_col is not None else "Quantity"
    price_heading_for_col = columns[price_col] if price_col is not None else "Price"
    amount_heading_for_col = columns[amount_col] if amount_col is not None else "Amount"
    if basis_needed and amount_basis is None and not basis_supplied:
        fit_rows: list[dict[str, Any]] = []
        for row, forced_type, _q, _b in active_rows:
            event_type = forced_type
            qty_v: Decimal | None = None
            if event_type is None:
                if type_source == "quantity_sign":
                    raw_q = _cell(row, quantity_col)
                    parsed_q, err = _number_lookup(raw_q, number_cache) if raw_q else (None, "invalid")
                    if parsed_q is None or parsed_q == 0:
                        continue
                    event_type = "SELL" if parsed_q < 0 else "BUY"
                    qty_v = abs(parsed_q)
                elif type_source == "buy_sell_columns":
                    buy_raw = _cell(row, buy_qty_col)
                    sell_raw = _cell(row, sell_qty_col)
                    buy_present = _qty_has_value(buy_raw)
                    sell_present = _qty_has_value(sell_raw)
                    if buy_present == sell_present:
                        continue
                    raw_q = buy_raw if buy_present else sell_raw
                    parsed_q, err = _number_lookup(raw_q, number_cache)
                    if parsed_q is None or parsed_q == 0:
                        continue
                    event_type = "BUY" if buy_present else "SELL"
                    if buy_present and parsed_q < 0:
                        continue
                    qty_v = abs(parsed_q)
                elif type_source == "all_purchases":
                    event_type = "BUY"
                else:
                    continue
            if qty_v is None:
                raw_q = _cell(row, quantity_col)
                if not raw_q:
                    continue
                parsed_q, _err = _number_lookup(raw_q, number_cache)
                if parsed_q is None or parsed_q <= 0:
                    continue
                qty_v = parsed_q
            charges_v = Decimal("0")
            bad = False
            for fee_col in fee_cols:
                raw_fee = _cell(row, fee_col)
                if not raw_fee:
                    continue
                val, _err = _number_lookup(raw_fee, number_cache)
                if val is None or (val < 0 and not charges_are_credits):
                    bad = True
                    break
                charges_v += val
            if bad:
                continue
            if stt_col is not None:
                raw_stt = _cell(row, stt_col)
                if raw_stt:
                    val, _err = _number_lookup(raw_stt, number_cache)
                    if val is None or (val < 0 and not charges_are_credits):
                        continue
                    charges_v += val
            amount_v: Decimal | None = None
            price_v: Decimal | None = None
            if price_col is not None:
                raw_price = _cell(row, price_col)
                if raw_price:
                    val, _err = _number_lookup(raw_price, number_cache)
                    if val is not None:
                        price_v = abs(val)
            if amount_col is not None:
                raw_amount = _cell(row, amount_col)
                if raw_amount:
                    val, _err = _number_lookup(raw_amount, number_cache)
                    if val is not None:
                        amount_v = val
            if amount_v is None or price_v is None:
                continue
            fit_rows.append(
                {
                    "row": row,
                    "row_number": row.row_number,
                    "event_type": event_type or "BUY",
                    "qty": qty_v,
                    "price": price_v,
                    "amount": amount_v,
                    "charges": charges_v,
                    "qty_heading": qty_heading_for_col,
                    "price_heading": price_heading_for_col,
                    "amount_heading": amount_heading_for_col,
                    "amount_col": amount_col,
                }
            )
        if fit_rows:
            fit_sales_negative = _negative_sales_convention(fit_rows)
            row_fits = [
                (
                    r,
                    _fits_basis_row(
                        r["event_type"], r["qty"], r["price"], r["amount"], r["charges"], "before_charges",
                        sales_negative=fit_sales_negative,
                    ),
                    _fits_basis_row(
                        r["event_type"], r["qty"], r["price"], r["amount"], r["charges"], "after_charges",
                        sales_negative=fit_sales_negative,
                    ),
                )
                for r in fit_rows
            ]
            all_before = all(b for _r, b, _a in row_fits)
            all_after = all(a for _r, _b, a in row_fits)
            if all_before and not all_after:
                amount_basis = "before_charges"
            elif all_after and not all_before:
                amount_basis = "after_charges"
            elif all_before and all_after:
                # Both readings fit within rounding: leave it unanswered and ask.
                amount_basis = None
            elif not all_before and not all_after:
                neither = [r for r, b, a in row_fits if not b and not a]
                pool = neither or fit_rows

                def _misfit(r: dict[str, Any]) -> Decimal:
                    expected = r["qty"] * r["price"]
                    return min(
                        abs(
                            _trade_for_basis(
                                r["event_type"], r["amount"], r["charges"], "before_charges"
                            )
                            - expected
                        ),
                        abs(
                            _trade_for_basis(
                                r["event_type"], r["amount"], r["charges"], "after_charges"
                            )
                            - expected
                        ),
                    )

                bad_row = max(pool, key=_misfit)
                before_v = abs(bad_row["amount"])
                after_v = _trade_for_basis(
                    bad_row["event_type"],
                    bad_row["amount"],
                    bad_row["charges"],
                    "after_charges",
                    sales_negative=fit_sales_negative,
                )
                expected = bad_row["qty"] * bad_row["price"]
                raw_amount = _cell(bad_row["row"], bad_row["amount_col"])
                errors.add(
                    f"Row {bad_row['row_number']}, {bad_row['amount_heading']}: "
                    f"{_quoted(raw_amount)} doesn't match {bad_row['qty_heading']} × "
                    f"{bad_row['price_heading']} ({_plain_dec(bad_row['qty'])} × "
                    f"{_plain_dec(bad_row['price'])} = {_money_text(expected)}). Before charges "
                    f"it reads {_money_text(before_v)}; after charges it reads "
                    f"{_money_text(after_v)}. Check which column is Quantity, Price and Amount, "
                    "or choose the amount basis. For a fund purchase, a little more than Units × "
                    "NAV by stamp duty (0.005%) is allowed."
                )
                basis_error = True
                amount_basis = None
            else:
                # One reading is only better in total; it does not fit every row within rounding.
                amount_basis = None
    if basis_needed:
        if amount_basis is None:
            missing.append(
                "Choose whether the Amount column is before charges or after charges."
            )
        amount_question = {"needed": True, "value": amount_basis, "reason": None}
    else:
        amount_question = {"needed": False, "value": amount_basis, "reason": None}

    # Process rows into records first so the amount basis can be checked across every row.
    records: list[dict[str, Any]] = []
    events_instruments: dict[str, ParsedInstrument] = {}
    accounts: dict[str, ParsedAccount] = {}
    try:
        account_name = normalize_account_name(mapping.get("account_name") or "")
    except IngestionError:
        account_name = str(mapping.get("account_name") or "").strip()
    charges_are_credits = _as_bool(mapping.get("charges_are_credits"))
    negative_charges_seen = False
    for row, forced_type, _q, _b in active_rows:
        row_number = row.row_number
        event_type = forced_type
        qty: Decimal | None = None
        qty_heading = columns[quantity_col] if quantity_col is not None else "Quantity"
        if event_type is None:
            if type_source == "quantity_sign":
                raw_qty = _cell(row, quantity_col)
                if not raw_qty:
                    errors.add(f"Row {row_number}, {qty_heading}: the quantity is blank.")
                    continue
                signed_qty, num_err = _number_lookup(raw_qty, number_cache)
                if signed_qty is None:
                    errors.add(
                        f"Row {row_number}, {qty_heading}: {_quoted(raw_qty)} "
                        f"{_number_error_message(num_err)}."
                    )
                    continue
                if signed_qty == 0:
                    errors.add(f"Row {row_number}, {qty_heading}: the quantity must not be zero.")
                    continue
                event_type = "SELL" if signed_qty < 0 else "BUY"
                qty = abs(signed_qty)
            elif type_source == "buy_sell_columns":
                buy_heading = columns[buy_qty_col] if buy_qty_col is not None else "Buy quantity"
                sell_heading = columns[sell_qty_col] if sell_qty_col is not None else "Sell quantity"
                buy_raw = _cell(row, buy_qty_col)
                sell_raw = _cell(row, sell_qty_col)
                buy_present = _qty_has_value(buy_raw)
                sell_present = _qty_has_value(sell_raw)
                if buy_present and sell_present:
                    errors.add(
                        f"Row {row_number}, {buy_heading} and {sell_heading}: fill in the buy "
                        "quantity or the sell quantity, not both."
                    )
                    continue
                if not buy_present and not sell_present:
                    errors.add(
                        f"Row {row_number}, {buy_heading} and {sell_heading}: both quantities "
                        "are blank."
                    )
                    continue
                if buy_present:
                    buy_val, num_err = _number_lookup(buy_raw, number_cache)
                    if buy_val is None:
                        errors.add(
                            f"Row {row_number}, {buy_heading}: {_quoted(buy_raw)} "
                            f"{_number_error_message(num_err)}."
                        )
                        continue
                    if buy_val < 0:
                        errors.add(
                            f"Row {row_number}, {buy_heading}: {_quoted(buy_raw)} is negative; "
                            "a buy quantity can't be negative."
                        )
                        continue
                    if buy_val == 0:
                        errors.add(
                            f"Row {row_number}, {buy_heading}: the quantity must be greater than zero."
                        )
                        continue
                    event_type, qty = "BUY", buy_val
                else:
                    sell_val, num_err = _number_lookup(sell_raw, number_cache)
                    if sell_val is None:
                        errors.add(
                            f"Row {row_number}, {sell_heading}: {_quoted(sell_raw)} "
                            f"{_number_error_message(num_err)}."
                        )
                        continue
                    # A minus in the sell column is the ordinary sign for a sale.
                    qty_val = abs(sell_val)
                    if qty_val == 0:
                        errors.add(
                            f"Row {row_number}, {sell_heading}: the quantity must be greater than zero."
                        )
                        continue
                    event_type, qty = "SELL", qty_val
            elif type_source == "all_purchases":
                event_type = "BUY"
            else:
                continue
        if qty is None:
            raw_qty = _cell(row, quantity_col)
            if not raw_qty:
                errors.add(f"Row {row_number}, {qty_heading}: the quantity is blank.")
                continue
            qty_val, num_err = _number_lookup(raw_qty, number_cache)
            if qty_val is None:
                errors.add(
                    f"Row {row_number}, {qty_heading}: {_quoted(raw_qty)} "
                    f"{_number_error_message(num_err)}."
                )
                continue
            if qty_val <= 0:
                extra = (
                    " Use the sign of Quantity for sells, or separate Buy and Sell columns."
                    if type_source != "quantity_sign"
                    else ""
                )
                errors.add(
                    f"Row {row_number}, {qty_heading}: the quantity must be greater than zero.{extra}"
                )
                continue
            qty = qty_val

        raw_date = _cell(row, date_col)
        if not raw_date:
            errors.add(f"Row {row_number}, {date_heading}: the date is blank.")
            continue
        date_cell = date_cell_cache.get(row_number) or _classify_date(raw_date)
        if date_cell.kind == "invalid":
            continue
        if date_cell.kind == "numeric" and date_order is None:
            continue
        trade_date = _date_for_order(date_cell, date_order)
        if trade_date is None:
            errors.add(
                f"Row {row_number}, {date_heading}: {_quoted(raw_date)} doesn't fit the date order."
            )
            continue
        if trade_date > today:
            errors.add(
                f"Row {row_number}, {date_heading}: the trade date can't be after today."
            )
            continue

        # Fees and STT (several fee columns are added together; a negative is an error unless
        # the person says the column's negative values are credits).
        fees_total = Decimal("0")
        row_bad = False
        for fee_col in fee_cols:
            raw_fee = _cell(row, fee_col)
            if not raw_fee:
                continue
            raw_fee_value, num_err = _number_lookup(raw_fee, number_cache)
            if raw_fee_value is None:
                errors.add(
                    f"Row {row_number}, {columns[fee_col]}: {_quoted(raw_fee)} "
                    f"{_number_error_message(num_err)}."
                )
                row_bad = True
                continue
            if raw_fee_value < 0:
                negative_charges_seen = True
                if not charges_are_credits:
                    errors.add(
                        f"Row {row_number}, {columns[fee_col]}: {_quoted(raw_fee)} is a negative "
                        'charge. Tick "Negative charges are credits" if it is a credit.'
                    )
                    row_bad = True
                    continue
            fees_total += raw_fee_value
        stt_value = Decimal("0")
        if stt_col is not None:
            raw_stt = _cell(row, stt_col)
            if raw_stt:
                raw_stt_value, num_err = _number_lookup(raw_stt, number_cache)
                if raw_stt_value is None:
                    errors.add(
                        f"Row {row_number}, {columns[stt_col]}: {_quoted(raw_stt)} "
                        f"{_number_error_message(num_err)}."
                    )
                    row_bad = True
                elif raw_stt_value < 0:
                    negative_charges_seen = True
                    if not charges_are_credits:
                        errors.add(
                            f"Row {row_number}, {columns[stt_col]}: {_quoted(raw_stt)} is a negative "
                            'charge. Tick "Negative charges are credits" if it is a credit.'
                        )
                        row_bad = True
                    else:
                        stt_value = raw_stt_value
                else:
                    stt_value = raw_stt_value
        if row_bad:
            continue

        price_heading = columns[price_col] if price_col is not None else "Price"
        amount_heading = columns[amount_col] if amount_col is not None else "Amount"
        price: Decimal | None = None
        amount_value: Decimal | None = None
        if price_col is not None:
            raw_price = _cell(row, price_col)
            if raw_price:
                raw_price_value, num_err = _number_lookup(raw_price, number_cache)
                if raw_price_value is None:
                    errors.add(
                        f"Row {row_number}, {price_heading}: {_quoted(raw_price)} "
                        f"{_number_error_message(num_err)}."
                    )
                    continue
                price = abs(raw_price_value)
        if amount_col is not None:
            raw_amount = _cell(row, amount_col)
            if raw_amount:
                raw_amount_value, num_err = _number_lookup(raw_amount, number_cache)
                if raw_amount_value is None:
                    errors.add(
                        f"Row {row_number}, {amount_heading}: {_quoted(raw_amount)} "
                        f"{_number_error_message(num_err)}."
                    )
                    continue
                amount_value = raw_amount_value
        if price is None and amount_value is None:
            errors.add(f"Row {row_number}, {amount_heading}: enter a price or an amount.")
            continue

        # Instrument resolution.
        row_isin = _cell(row, isin_col).upper() if isin_col is not None else ""
        row_name = _cell(row, name_col) if name_col is not None else ""
        row_ticker = _cell(row, ticker_col).upper() if ticker_col is not None else ""
        instrument: ParsedInstrument | None = None
        provisional = False
        if row_isin:
            isin_heading = columns[isin_col] if isin_col is not None else "ISIN"
            clean_isin = valid_isin(row_isin)
            if clean_isin is None:
                errors.add(
                    f"Row {row_number}, {isin_heading}: {_quoted(row_isin)} isn't a valid ISIN."
                )
                continue
            existing = index.by_isin.get(clean_isin)
            safe_row_ticker = row_ticker
            if existing is None and row_ticker and _ticker_conflicts(row_ticker, clean_isin):
                safe_row_ticker = ""
            kind, kind_err = instrument_kind_for_row(
                isin=clean_isin,
                name=row_name or (existing.name if existing else None),
                ticker=safe_row_ticker or (existing.ticker if existing else None),
                file_kind=requested_kind,
                existing_kind=existing.kind if existing else None,
                category=existing.category if existing else None,
                sub_category=existing.sub_category if existing else None,
            )
            if kind_err:
                errors.add(
                    f"Row {row_number}, {isin_heading}: {_quoted(clean_isin)} {kind_err}."
                )
                continue
            if existing is not None:
                instrument = ParsedInstrument(
                    instrument_key=clean_isin,
                    kind=kind,
                    isin=existing.isin,
                    amfi_code=existing.amfi_code,
                    ticker=existing.ticker or safe_row_ticker or None,
                    exchange=existing.exchange,
                    name=existing.name,
                    amc=existing.amc,
                    category=existing.category,
                    sub_category=existing.sub_category,
                    plan_type=existing.plan_type,
                    option_type=existing.option_type,
                    currency=existing.currency,
                )
            else:
                instrument = ParsedInstrument(
                    instrument_key=clean_isin,
                    kind=kind,
                    isin=clean_isin,
                    amfi_code=None,
                    ticker=safe_row_ticker or None,
                    exchange="NSE" if kind in ("equity", "etf", "sgb") else None,
                    name=row_name or safe_row_ticker or clean_isin,
                )
        else:
            key = row_instrument_key.get(row_number)
            if key is None:
                heading = (
                    columns[ticker_col]
                    if ticker_col is not None
                    else (columns[name_col] if name_col is not None else "Name")
                )
                errors.add(f"Row {row_number}, {heading}: enter a ticker, name or ISIN.")
                continue
            spec = effective_instruments.get(key)
            provisional = False
            spec_isin = (
                str(spec.get("isin") or "").strip().upper()
                if isinstance(spec, Mapping)
                else ""
            )
            if not isinstance(spec, Mapping) or (spec_isin and len(spec_isin) < 12):
                # Still show the sample row while the instrument question is open or a partial
                # ISIN is being typed; the missing/answer list blocks preview and commit.
                q_label = (
                    instrument_questions.get(key, {}).get("label")
                    or row_name
                    or row_ticker
                )
                instrument = ParsedInstrument(
                    instrument_key=f"pending:{key}",
                    kind="mutual_fund" if requested_kind == "mutual_fund" else "equity",
                    isin=None,
                    amfi_code=None,
                    ticker=row_ticker or None,
                    exchange=None,
                    name=q_label,
                )
                provisional = True
                spec = None
            if provisional:
                pass
            else:
                assert isinstance(spec, Mapping)
                if spec_isin:
                    clean_isin = valid_isin(spec_isin)
                    if clean_isin is None:
                        continue  # Question validation already reported it.
                else:
                    clean_isin = None
                existing = index.by_isin.get(clean_isin) if clean_isin else None
                existing_by_ticker: _CatalogueEntry | None = None
                existing_by_name: _CatalogueEntry | None = None
                # A row/choice with an ISIN is matched by ISIN only, never by a ticker or name
                # belonging to another ISIN.
                if existing is None and clean_isin is None and spec.get("existing"):
                    if row_ticker:
                        opts = index.by_ticker.get(_norm_key(row_ticker), [])
                        if len(opts) == 1:
                            existing_by_ticker = opts[0]
                    if existing_by_ticker is None and row_name:
                        opts = index.by_name.get(_norm_key(row_name), [])
                        if len(opts) == 1:
                            existing_by_name = opts[0]
                base_existing = existing or existing_by_ticker or existing_by_name
                spec_name = str(spec.get("name") or "").strip()
                spec_ticker = str(spec.get("ticker") or "").strip().upper()
                safe_row_ticker = row_ticker
                if clean_isin:
                    if spec_name and _name_conflicts(spec_name, clean_isin):
                        spec_name = ""
                    if spec_ticker and _ticker_conflicts(spec_ticker, clean_isin):
                        spec_ticker = ""
                    if row_ticker and _ticker_conflicts(row_ticker, clean_isin):
                        safe_row_ticker = ""
                kind, kind_err = instrument_kind_for_row(
                    isin=clean_isin,
                    name=spec_name or row_name or (base_existing.name if base_existing else ""),
                    ticker=spec_ticker
                    or safe_row_ticker
                    or (base_existing.ticker if base_existing else ""),
                    file_kind=requested_kind,
                    existing_kind=(
                        base_existing.kind
                        if base_existing is not None
                        else (str(spec.get("kind")) if spec.get("existing") and spec.get("kind") else None)
                    ),
                    category=base_existing.category if base_existing else spec.get("category"),
                    sub_category=(
                        base_existing.sub_category if base_existing else spec.get("sub_category")
                    ),
                )
                if kind_err:
                    heading = "ISIN" if clean_isin else (
                        columns[ticker_col] if ticker_col is not None else "Name"
                    )
                    errors.add(
                        f"Row {row_number}, {heading}: {_quoted(clean_isin or spec.get('name') or key)} "
                        f"{kind_err}."
                    )
                    continue
                if base_existing is not None:
                    if existing is not None:
                        instrument_ticker = existing.ticker or spec_ticker or safe_row_ticker or None
                    else:
                        instrument_ticker = spec_ticker or base_existing.ticker or safe_row_ticker or None
                    instrument = ParsedInstrument(
                        instrument_key=(
                            clean_isin
                            or base_existing.isin
                            or f"{kind.upper()}:{(base_existing.ticker or base_existing.name).upper()}"
                        ),
                        kind=kind,
                        isin=base_existing.isin,
                        amfi_code=base_existing.amfi_code,
                        ticker=instrument_ticker,
                        exchange=base_existing.exchange,
                        name=base_existing.name,
                        amc=base_existing.amc,
                        category=base_existing.category,
                        sub_category=base_existing.sub_category,
                        plan_type=base_existing.plan_type,
                        option_type=base_existing.option_type,
                        currency=base_existing.currency,
                    )
                else:
                    inst_ticker = (spec_ticker or safe_row_ticker or "").strip().upper() or None
                    inst_name = str(spec_name or row_name or inst_ticker or clean_isin or "").strip()
                    instrument = ParsedInstrument(
                        instrument_key=clean_isin or f"{kind.upper()}:{inst_ticker or inst_name.upper()}",
                        kind=kind,
                        isin=clean_isin,
                        amfi_code=None,
                        ticker=inst_ticker,
                        exchange="NSE" if kind in ("equity", "etf", "sgb") else None,
                        name=inst_name or inst_ticker or clean_isin or "Instrument",
                    )
                effective_instruments[key] = {
                    "isin": instrument.isin,
                    "ticker": instrument.ticker,
                    "name": instrument.name,
                    "kind": instrument.kind,
                    **({"existing": True} if instrument.isin is None else {}),
                }
        assert instrument is not None

        raw_row_account = _cell(row, account_col) if account_col is not None else ""
        try:
            row_account = normalize_account_name(raw_row_account) if raw_row_account else ""
        except IngestionError as exc:
            errors.add(f"Row {row_number}, {columns[account_col]}: {exc}")
            continue
        if requested_kind == "mutual_fund":
            acc_kind = "mf_folio"
            ext_id = row_account or account_name
            institution = account_name or "Mutual Fund"
        else:
            acc_kind = "demat"
            ext_id = row_account or account_name
            institution = account_name or "Broker"
        ext_id = normalize_reported_account(acc_kind, ext_id)
        acc_key = account_key(acc_kind, institution, ext_id)
        if acc_key not in accounts:
            accounts[acc_key] = ParsedAccount(
                account_key=acc_key,
                kind=acc_kind,
                institution=institution,
                external_id=ext_id,
                detected_pan=None,
            )
        if not provisional and instrument.instrument_key not in events_instruments:
            events_instruments[instrument.instrument_key] = instrument
        txn_id = _cell(row, txn_col) if txn_col is not None else ""
        records.append(
            {
                "row": row,
                "row_number": row_number,
                "event_type": event_type or "BUY",
                "qty": qty,
                "trade_date": trade_date,
                "fees_total": fees_total,
                "stt_value": stt_value,
                "price": price,
                "amount_value": amount_value,
                "instrument": instrument,
                "provisional": provisional,
                "account_key": acc_key,
                "txn_id": txn_id,
                "qty_heading": qty_heading,
                "price_heading": price_heading,
                "amount_heading": amount_heading,
                "amount_heading_idx": amount_col,
                "price_heading_idx": price_col,
            }
        )

    # Add events from the records once the amount basis is known.
    events: list[ParsedEvent] = []
    sample_rows: list[dict[str, Any]] = []
    seen_occ: dict[tuple[str, str], int] = defaultdict(int)
    can_finalize = not basis_error and (not basis_needed or amount_basis is not None)
    records_sales_negative = _negative_sales_convention(
        [
            {
                "event_type": rec["event_type"],
                "amount": rec["amount_value"],
                "charges": rec["fees_total"] + rec["stt_value"],
            }
            for rec in records
        ]
    )
    if can_finalize:
        for rec in records:
            row = rec["row"]
            row_number = rec["row_number"]
            event_type = rec["event_type"]
            qty = rec["qty"]
            price = rec["price"]
            amount_value = rec["amount_value"]
            fees_total = rec["fees_total"]
            stt_value = rec["stt_value"]
            charges = fees_total + stt_value
            price_heading = rec["price_heading"]
            amount_heading = rec["amount_heading"]
            qty_heading = rec["qty_heading"]
            price_final: Decimal
            amount_final: Decimal
            stamp_accepted = False
            if amount_value is not None:
                chosen_basis = (
                    "after_charges" if basis_needed and amount_basis == "after_charges" else ""
                )
                trade_main = _trade_for_basis(
                    event_type,
                    amount_value,
                    charges,
                    chosen_basis,
                    sales_negative=False,
                )
                trade_negative = _trade_for_basis(
                    event_type,
                    amount_value,
                    charges,
                    chosen_basis,
                    sales_negative=True,
                )
                if price is not None:
                    tol = _tolerance(qty, price)
                    main_ok = _trade_matches_price(event_type, qty, price, trade_main, tol)
                    negative_ok = _trade_matches_price(
                        event_type, qty, price, trade_negative, tol
                    )
                    if negative_ok and not main_ok:
                        trade_amount = trade_negative
                    elif main_ok and not negative_ok:
                        trade_amount = trade_main
                    else:
                        trade_amount = (
                            trade_negative if records_sales_negative else trade_main
                        )
                else:
                    trade_amount = (
                        trade_negative if records_sales_negative else trade_main
                    )
                if trade_amount < 0:
                    errors.add(
                        f"Row {row_number}, {amount_heading}: "
                        f"{_quoted(_cell(row, rec['amount_heading_idx']))} gives a negative trade "
                        f"value of {_money_text(trade_amount)} after charges."
                    )
                    continue
                if price is not None:
                    expected = qty * price
                    tol = _tolerance(qty, price)
                    stamp_ok = (
                        requested_kind == "mutual_fund"
                        and event_type == "BUY"
                        and trade_amount >= expected
                        and trade_amount <= expected + (expected * Decimal("0.00005")) + tol
                    )
                    if not stamp_ok and abs(trade_amount - expected) > tol:
                        before_v = abs(amount_value)
                        after_v = _trade_for_basis(
                            event_type,
                            amount_value,
                            charges,
                            "after_charges",
                            sales_negative=records_sales_negative,
                        )
                        raw_amount = _cell(row, rec["amount_heading_idx"])
                        extra = (
                            " For a fund purchase, a little more than Units × NAV by stamp duty "
                            "(0.005%) is allowed; check the Units, NAV and Amount columns."
                            if requested_kind in ("mutual_fund", None) and event_type == "BUY"
                            else " Change the Quantity, Price or Amount column so they agree."
                        )
                        results = (
                            f" Before charges it reads {_money_text(before_v)};"
                            f" after charges it reads {_money_text(after_v)}."
                            if basis_needed
                            else ""
                        )
                        errors.add(
                            f"Row {row_number}, {amount_heading}: "
                            f"{_quoted(raw_amount)} doesn't match {qty_heading} × {price_heading} "
                            f"({_plain_dec(qty)} × {_plain_dec(price)} = {_money_text(expected)})."
                            f"{results}{extra}"
                        )
                        continue
                    price_final = price
                    amount_final = trade_amount
                    stamp_accepted = stamp_ok
                else:
                    if qty == 0:
                        errors.add(
                            f"Row {row_number}, {qty_heading}: the quantity must be greater than zero."
                        )
                        continue
                    try:
                        with localcontext() as ctx:
                            ctx.prec = 60
                            price_final = check_event_decimal_bounds(
                                "price",
                                (trade_amount / qty).quantize(
                                    Decimal("0.00000001"), rounding=ROUND_HALF_UP
                                ),
                            )
                    except (DecimalException, ValueError) as exc:
                        errors.add(f"Row {row_number}, {amount_heading}: {exc}")
                        continue
                    if price_final == 0 and trade_amount > 0:
                        errors.add(
                            f"Row {row_number}, {amount_heading}: the price would round to zero; "
                            "check the quantity and amount."
                        )
                        continue
                    amount_final = trade_amount
            else:
                assert price is not None
                try:
                    with localcontext() as ctx:
                        ctx.prec = 60
                        amount_final = check_event_decimal_bounds(
                            "amount", (qty * price).quantize(Decimal("0.01"))
                        )
                except (DecimalException, ValueError) as exc:
                    errors.add(f"Row {row_number}, {price_heading}: {exc}")
                    continue
                price_final = price
            if not stamp_accepted:
                try:
                    validate_event_values(event_type, qty, price_final, amount_final)
                except ValueError as exc:
                    errors.add(f"Row {row_number}, {qty_heading}: {exc}")
                    continue
            else:
                if amount_final > 0 and price_final <= 0:
                    errors.add(
                        f"Row {row_number}, {price_heading}: the price must be greater than zero."
                    )
                    continue
            instrument = rec["instrument"]
            if rec.get("provisional"):
                if len(sample_rows) < 5:
                    sample_rows.append(
                        {
                            "date": _format_date_sample(rec["trade_date"]),
                            "event_type": "Buy" if event_type == "BUY" else "Sell",
                            "name": instrument.name,
                            "quantity": _plain_dec(qty),
                            "price": _plain_dec(price_final),
                            "amount": _money_text(amount_final),
                            "fees": _money_text(fees_total),
                            "stt": _money_text(stt_value) if stt_value != 0 else None,
                        }
                    )
                continue
            detail: dict[str, Any] = {}
            if stt_value != 0:
                detail["stt"] = format(stt_value, "f")
            if rec["txn_id"]:
                detail["transaction_id"] = rec["txn_id"]
            dedup = compute_dedup_key(
                event_type=event_type,
                instrument_key=instrument.instrument_key,
                trade_date=rec["trade_date"],
                quantity=qty,
                amount=amount_final,
                external_ref=rec["txn_id"] or None,
            )
            occ = seen_occ[(rec["account_key"], dedup)]
            seen_occ[(rec["account_key"], dedup)] += 1
            event = ParsedEvent(
                account_key=rec["account_key"],
                instrument_key=instrument.instrument_key,
                event_type=event_type,
                trade_date=rec["trade_date"],
                settle_date=None,
                quantity=qty,
                price=price_final,
                amount=amount_final,
                fees=fees_total,
                dedup_key=dedup,
                occurrence_index=occ,
                detail=detail,
                description=f"Mapped {event_type} {instrument.name}",
            )
            events.append(event)
            if len(sample_rows) < 5:
                sample_rows.append(
                    {
                        "date": _format_date_sample(rec["trade_date"]),
                        "event_type": "Buy" if event_type == "BUY" else "Sell",
                        "name": instrument.name,
                        "quantity": _plain_dec(qty),
                        "price": _plain_dec(price_final),
                        "amount": _money_text(amount_final),
                        "fees": _money_text(fees_total),
                        "stt": _money_text(stt_value) if stt_value != 0 else None,
                    }
                )

    # Left-out summaries and warnings.
    left_out: list[dict[str, Any]] = [
        {"reason": reason, "count": count}
        for reason, count in total_counts.items()
        if count
    ]
    total_left = sum(total_counts.values())
    if total_left:
        bits = []
        for reason, count in total_counts.items():
            if not count:
                continue
            bits.append(f"{reason} ({count} row{'' if count == 1 else 's'})")
        warnings.append(
            f"Left out {total_left} row{'' if total_left == 1 else 's'}: {', '.join(bits)}."
        )
    if restricted_present:
        warnings.append(
            "Switches, dividends, bonuses and splits are not imported as transactions. Add "
            "switches and dividends by hand under Holdings → Add transaction, and bonuses or "
            "splits as corporate actions."
        )
    if table.hidden_sheet and table.selected_sheet:
        warnings.append(
            f"The sheet {_quoted(table.selected_sheet)} is hidden in this workbook; it was read "
            "because you chose it."
        )
    if table.formula_notice:
        warnings.append(table.formula_notice)
    if from_saved:
        warnings.append("Used the saved column mapping for these columns.")

    output_words: dict[str, str] = {}
    for key in word_counts:
        display = word_display.get(key, key)
        meaning = word_meaning_by_key.get(key)
        if meaning:
            output_words[display] = meaning
    output_mapping: dict[str, Any] = {
        "file_kind": table.kind,
        "columns": columns,
        "fields": fields,
        "sheet": table.selected_sheet,
        "kind": requested_kind,
        "account_name": account_name,
        "date_order": date_order,
        "type_source": type_source,
        "words": output_words,
        "status_words": output_status_words,
        "instruments": dict(effective_instruments),
        "amount_basis": amount_basis,
        "charges_are_credits": charges_are_credits,
    }
    plan: dict[str, Any] = {
        "file_kind": table.kind,
        "file_kind_label": table.kind_label,
        "columns": [
            {
                "index": index_i,
                "name": name,
                "field": fields[index_i],
                "suggested_field": _suggest_fields(columns)[index_i],
            }
            for index_i, name in enumerate(columns)
        ],
        "sheets": table.sheets,
        "selected_sheet": table.selected_sheet,
        "sheet_question": table.sheet_question,
        "hidden_sheet_notice": (
            f"The sheet {_quoted(table.selected_sheet)} is hidden in this workbook; it was read "
            "because you chose it."
            if table.hidden_sheet and table.selected_sheet
            else None
        ),
        "formula_notice": table.formula_notice,
        "mapping": output_mapping,
        "questions": {
            "kind": {"needed": requested_kind is None, "value": requested_kind},
            "date_order": date_question,
            "type_source": {
                "needed": type_source is None,
                "value": type_source if type_source in TYPE_SOURCES else None,
                "options": ["quantity_sign", "buy_sell_columns", "all_purchases"],
            },
            "amount_basis": amount_question,
            "charges_are_credits": {
                "needed": has_charge_columns,
                "value": charges_are_credits,
                "reason": (
                    "Negative Fees or STT values are an error unless they are credits."
                    if negative_charges_seen and not charges_are_credits
                    else None
                ),
            },
            "words": word_questions,
            "status_columns": status_questions,
            "instruments": instrument_questions_list,
        },
        "sample_rows": sample_rows,
        "left_out": left_out,
        "errors": list(errors.items),
        "error_count": errors.total,
        "missing": list(dict.fromkeys(missing)),
    }
    plan["can_preview"] = (
        not plan["errors"] and not plan["missing"] and not table.sheet_question
    )
    statement: ParsedStatement | None = None
    if plan["can_preview"]:
        statement = ParsedStatement(
            source_kind=SOURCE_KIND,
            parser_version=PARSER_VERSION,
            accounts=list(accounts.values()),
            instruments=events_instruments,
            events=events,
            snapshots=[],
            warnings=warnings,
            column_mapping={
                **output_mapping,
                "used_saved_mapping": bool(from_saved),
            },
        )
    plan["warnings"] = warnings
    return plan, statement


def analyze_mapping(
    conn: sqlite3.Connection | None,
    raw_bytes: bytes,
    filename: str,
    *,
    sheet: str | None = None,
    mapping: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Inspect a CSV/XLSX table and return the mapping panel's columns, questions and samples."""
    if not raw_bytes:
        raise IngestionError("Uploaded file is empty.")
    table = load_table(raw_bytes, filename, sheet)
    if table.sheet_question:
        plan = {
            "file_kind": table.kind,
            "file_kind_label": table.kind_label,
            "columns": [],
            "sheets": table.sheets,
            "selected_sheet": None,
            "sheet_question": True,
            "hidden_sheet_notice": None,
            "formula_notice": None,
            "mapping": {
                **_default_mapping(table),
                "fields": [],
                "columns": [],
            },
            "questions": {
                "kind": {"needed": True, "value": None},
                "date_order": {"needed": False, "value": None, "reason": None},
                "type_source": {
                    "needed": False,
                    "value": None,
                    "options": ["quantity_sign", "buy_sell_columns", "all_purchases"],
                },
                "amount_basis": {"needed": False, "value": None, "reason": None},
                "charges_are_credits": {"needed": False, "value": False, "reason": None},
                "words": [],
                "status_columns": [],
                "instruments": [],
            },
            "sample_rows": [],
            "left_out": [],
            "errors": [],
            "error_count": 0,
            "missing": ["Choose the sheet to read from this workbook."],
            "can_preview": False,
            "warnings": [],
        }
        return plan
    if not table.columns:
        raise IngestionError(
            "No column headings were found in this file. Add a row of column headings and try again."
        )
    saved_row = find_saved_mapping(conn, table.kind, table.columns) if conn else None
    saved_payload = _saved_payload(saved_row)
    from_saved = mapping is None and saved_payload is not None
    effective = _merge_mapping(
        table,
        saved_payload if mapping is None else None,
        mapping,
        from_saved=from_saved,
    )
    plan, _ = _evaluate(
        conn,
        table,
        effective,
        from_saved=from_saved,
        saved_fit=saved_row is not None,
    )
    if saved_row is not None:
        plan["saved_mapping"] = {
            "id": int(saved_row["id"]),
            "created_at": str(saved_row["created_at"]),
            "file_kind": str(saved_row["file_kind"]),
            "columns": list(table.columns),
            "kind": saved_payload.get("kind") if saved_payload else None,
        }
    else:
        plan["saved_mapping"] = None
    return plan


def parse_mapped(
    conn: sqlite3.Connection | None,
    raw_bytes: bytes,
    filename: str,
    mapping: Mapping[str, Any],
    *,
    from_saved: bool = False,
) -> ParsedStatement:
    """Parse with a complete mapping or refuse with the same missing list the panel shows."""
    if not raw_bytes:
        raise IngestionError("Uploaded file is empty.")
    table = load_table(raw_bytes, filename, str(mapping.get("sheet") or "") or None)
    if table.sheet_question:
        raise MappingQuestionsError(
            ["Choose the sheet to read from this workbook."],
            from_saved=from_saved,
        )
    if not table.columns:
        raise IngestionError(
            "No column headings were found in this file. Add a row of column headings and try again."
        )
    effective = _merge_mapping(table, None, mapping, from_saved=from_saved)
    plan, statement = _evaluate(
        conn,
        table,
        effective,
        from_saved=from_saved,
        saved_fit=False,
    )
    if plan["errors"] or plan["missing"] or not plan["can_preview"] or statement is None:
        raise MappingQuestionsError(
            plan["missing"],
            errors=plan["errors"],
            error_count=plan["error_count"],
            from_saved=from_saved,
        )
    return statement


def parse_with_saved_mapping(
    conn: sqlite3.Connection,
    raw_bytes: bytes,
    filename: str,
) -> ParsedStatement | None:
    """Use the newest saved mapping whose column signature fits this CSV/XLSX file."""
    from chavanni.core.ingest.models import ChildBusyError, ChildTimeoutError

    try:
        table = load_table(raw_bytes, filename)
    except (ChildBusyError, ChildTimeoutError):
        raise
    except IngestionError:
        return None
    if table.sheet_question or not table.columns:
        return None
    row = find_saved_mapping(conn, table.kind, table.columns)
    if row is None:
        return None
    payload = _saved_payload(row)
    if payload is None:
        return None
    effective = _merge_mapping(table, payload, None, from_saved=True)
    plan, statement = _evaluate(
        conn,
        table,
        effective,
        from_saved=True,
        saved_fit=True,
    )
    if plan["errors"] or plan["missing"] or not plan["can_preview"] or statement is None:
        raise MappingQuestionsError(
            plan["missing"],
            errors=plan["errors"],
            error_count=plan["error_count"],
            from_saved=True,
        )
    return statement


def parse(
    data: bytes,
    filename: str | None = None,
    password: str | None = None,
    source_kind: str | None = None,
    *,
    context: MappingParseContext | None = None,
) -> ParsedStatement:
    if context is None or context.mapping is None:
        raise IngestionError(
            "A column mapping is needed to read this file. In the Inbox, choose "
            '"Match the columns yourself".'
        )
    return parse_mapped(
        context.conn,
        data,
        filename or "upload.csv",
        context.mapping,
        from_saved=bool(context.saved_mapping),
    )


def detect(
    data: bytes, filename: str, source_kind: str | None = None
) -> Detection | None:
    if source_kind == NAME or source_kind == SOURCE_KIND:
        return Detection(NAME, f"source_kind is '{source_kind}'", 1.0)
    return None


PARSER = Parser(NAME, detect, parse)


__all__ = [
    "FIELDS",
    "NAME",
    "PARSER",
    "PARSER_VERSION",
    "SOURCE_KIND",
    "MappingParseContext",
    "MappingQuestionsError",
    "analyze_mapping",
    "delete_saved_mapping",
    "find_saved_mapping",
    "list_saved_mappings",
    "load_table",
    "parse_mapped",
    "parse_with_saved_mapping",
    "save_mapping",
]
