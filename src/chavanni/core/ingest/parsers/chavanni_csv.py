"""Universal Chavanni CSV parser for Indian stocks, MFs, SGB, EPF, PPF, and opening lots."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal, DecimalException, localcontext

from chavanni.core.export_format import (
    LEDGER_CSV_SPREADSHEET_MESSAGE,
    looks_like_exported_ledger_csv,
)
from chavanni.core.ingest.accounts import (
    PAN_RE,
    account_key,
    manual_account_identity,
)
from chavanni.core.ingest.instrument_kind import kind_for_isin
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
    CSV_FIX_HELP,
    normalize_heading_cells,
    read_csv_strict,
    validate_csv_rows,
)
from chavanni.core.ingest.parsers.interface import Detection, Parser
from chavanni.core.ledger.mutations import (
    QUANTITY_REQUIRED_EVENT_TYPES,
    check_event_decimal_bounds,
    parse_event_date,
    parse_event_decimal,
    validate_custom_amount_present,
    validate_custom_event,
    validate_epf_amounts,
    validate_epf_opening_balance,
    validate_event_values,
)

PARSER_VERSION = "chavanni-csv-v6"

ALLOWED_KINDS = frozenset({"equity", "etf", "mutual_fund", "sgb", "epf", "ppf", "custom"})
ALLOWED_EVENT_TYPES = frozenset(
    {
        "OPENING_LOT",
        "BUY",
        "SELL",
        "DIVIDEND",
        "DIVIDEND_REINVEST",
        "SWITCH_IN",
        "SWITCH_IN_MERGER",
        "SWITCH_OUT",
        "SWITCH_OUT_MERGER",
        "SEGREGATION",
        "REDEMPTION",
        "SGB_ISSUE",
        "CONTRIBUTION",
        "WITHDRAWAL",
        "INTEREST",
        "VALUATION",
        "TRANSFER_IN",
        "TRANSFER_OUT",
        "RSU_VEST",
    }
)


def parse_chavanni_csv(data: bytes) -> ParsedStatement:
    """Parse universal Chavanni CSV (account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees)."""
    if looks_like_exported_ledger_csv(data):
        raise IngestionError(LEDGER_CSV_SPREADSHEET_MESSAGE)
    try:
        text = data.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise IngestionError("Chavanni CSV is not valid UTF-8 text.") from exc
    records = read_csv_strict(text, ",", "Chavanni CSV")
    if not records:
        raise IngestionError("Chavanni CSV is empty or missing a header row.")
    raw_header_original = [str(h) for h in records[0].cells]
    if not raw_header_original or not any(h.strip() for h in raw_header_original):
        raise IngestionError("Chavanni CSV is empty or missing a header row.")
    raw_header = normalize_heading_cells(raw_header_original)
    data_records = records[1:]
    fieldnames = [h.strip().lower() for h in raw_header]
    headers = {h for h in fieldnames if h}
    if "format_version" in headers:
        raise IngestionError(LEDGER_CSV_SPREADSHEET_MESSAGE)
    if "trade_date" not in headers:
        raise IngestionError("Chavanni CSV missing required 'trade_date' column.")
    if not (headers & {"name", "ticker", "isin"}):
        raise IngestionError("Chavanni CSV must contain at least one of 'name', 'ticker', or 'isin'.")
    used_fields = {
        "account", "amfi_code", "amount", "employee_amount",
        "employer_amount", "event_type", "exchange", "fees", "institution", "isin", "kind",
        "name", "pan",
        "price", "quantity", "taxable_corpus",
        "ticker", "trade_date", "original_acq_date",
        "cost_known", "acquired_known",
    }
    strict_columns = {
        idx for idx, name in enumerate(fieldnames) if name in used_fields and name != "name"
    }
    validate_csv_rows(
        raw_header_original,
        data_records,
        label="Chavanni CSV",
        delimiter=",",
        heading_line=records[0].line,
        heading_quote_cells=records[0].unquoted_quotes,
        strict_columns=strict_columns,
    )

    accounts_map: dict[str, ParsedAccount] = {}
    instruments: dict[str, ParsedInstrument] = {}
    events: list[ParsedEvent] = []
    warnings: list[str] = []
    seen_occ: dict[tuple[str, str], int] = defaultdict(int)

    name_columns = {idx for idx, name in enumerate(fieldnames) if name == "name"}
    quoted_name_rows = {
        record.line for record in data_records if name_columns.intersection(record.unquoted_quotes)
    }
    parsed_rows: list[tuple[int, dict[str, str]]] = []
    for record in data_records:
        row_num = record.line
        cells = record.cells
        if not cells or not any(str(cell).strip() for cell in cells):
            continue
        if len(cells) < len(fieldnames):
            raise IngestionError(
                f"Chavanni CSV line {row_num}: has fewer columns than the header."
            )
        if len(cells) > len(fieldnames):
            raise IngestionError(
                f"Chavanni CSV line {row_num}: has more columns than the header."
            )
        row = {
            fieldnames[idx]: str(cell or "").strip()
            for idx, cell in enumerate(cells)
            if fieldnames[idx]
        }
        if not any(row.values()):
            continue
        for field_name in ("name", "ticker", "account", "institution"):
            if len(row.get(field_name) or "") > MAX_FIELD_CHARS:
                raise IngestionError(
                    f"Chavanni CSV line {row_num}: {field_name} has more than "
                    f"{MAX_FIELD_CHARS} characters. Correct it and try again."
                )
        parsed_rows.append((row_num, row))

    def _group_key(row: dict[str, str]) -> tuple[str, str, str] | None:
        kind = (row.get("kind") or "equity").lower()
        if kind not in ALLOWED_KINDS:
            return None
        # The account these rows are filed under, so differently written cells are one account.
        return manual_account_identity(
            pan=None,
            account=row.get("account") or "",
            inst_kind=kind,
            institution=row.get("institution") or "",
            inst_isin=(row.get("isin") or "").strip().upper() or None,
        )

    group_pans: dict[tuple[str, str, str], list[tuple[int, str | None]]] = defaultdict(list)
    for row_num, row in parsed_rows:
        try:
            key = _group_key(row)
        except IngestionError as exc:
            raise IngestionError(f"Chavanni CSV line {row_num}: {exc}") from exc
        if key is None:
            continue
        pan_val = (row.get("pan") or "").strip().upper() or None
        if pan_val is not None and not PAN_RE.match(pan_val):
            pan_val = None
        group_pans[key].append((row_num, pan_val))
    inferred_group_pan: dict[tuple[str, str, str], str] = {}
    ambiguous_groups: set[tuple[str, str, str]] = set()
    for key, entries in group_pans.items():
        distinct = {pan for _n, pan in entries if pan}
        if len(distinct) == 1:
            inferred_group_pan[key] = next(iter(distinct))
        elif len(distinct) > 1:
            ambiguous_groups.add(key)

    for row_num, row in parsed_rows:
        ev_type = (row.get("event_type") or "BUY").upper()
        if ev_type not in ALLOWED_EVENT_TYPES:
            raise IngestionError(f"Chavanni CSV line {row_num}: unsupported event_type '{ev_type}'.")

        inst_kind = (row.get("kind") or "equity").lower()
        if inst_kind not in ALLOWED_KINDS:
            raise IngestionError(f"Chavanni CSV line {row_num}: unsupported asset kind '{inst_kind}'.")
        inst_kind = kind_for_isin(inst_kind, row.get("isin"))
        if inst_kind in ("epf", "ppf") and ev_type in ("TRANSFER_IN", "TRANSFER_OUT"):
            raise IngestionError(
                f"Chavanni CSV line {row_num}: EPF and PPF accounts don't support transfers. "
                "Enter a WITHDRAWAL or an OPENING_LOT balance instead."
            )
        if inst_kind in ("epf", "ppf") and ev_type in ("DIVIDEND", "DIVIDEND_REINVEST"):
            raise IngestionError(
                f"Chavanni CSV line {row_num}: EPF and PPF accounts don't support dividends. "
                "Enter INTEREST or a CONTRIBUTION instead."
            )
        if ev_type == "VALUATION" and inst_kind not in ("epf", "ppf", "custom"):
            raise IngestionError(
                f"Chavanni CSV line {row_num}: VALUATION is only for EPF, PPF and custom assets."
            )

        isin = row.get("isin", "").upper() or None
        ticker = row.get("ticker", "").upper() or None
        name = row.get("name") or ticker or isin or ""
        if not name:
            raise IngestionError(f"Chavanni CSV line {row_num}: missing instrument name, ticker, and isin.")
        if row_num in quoted_name_rows and not isin and not ticker:
            # The name alone says which holding this is, so a stray mark would make a second one.
            raise IngestionError(
                f"Chavanni CSV line {row_num}: a stray quotation mark in a cell in column 'name'. "
                f"{CSV_FIX_HELP}"
            )

        pan = row.get("pan", "").upper() or None
        if pan is not None and not PAN_RE.match(pan):
            raise IngestionError(f"Chavanni CSV line {row_num}: invalid PAN format '{pan}'.")
        group_key = _group_key(row)
        if pan is None and group_key is not None:
            if group_key in ambiguous_groups:
                label = f"{inst_kind} account {row.get('account') or '(no account name)'}"
                raise IngestionError(
                    f"Chavanni CSV line {row_num}: {label} has rows for more than one PAN; "
                    "add the PAN to this row."
                )
            pan = inferred_group_pan.get(group_key)

        acc_kind, institution, ext_acc = manual_account_identity(
            pan=pan,
            account=row.get("account") or "",
            inst_kind=inst_kind,
            institution=row.get("institution") or "",
            inst_isin=(row.get("isin") or "").strip().upper() or None,
        )
        acc_key = f"{account_key(acc_kind, institution, ext_acc)}@{pan or ''}"

        if acc_key not in accounts_map:
            accounts_map[acc_key] = ParsedAccount(
                account_key=acc_key,
                kind=acc_kind,
                institution=institution,
                external_id=ext_acc,
                detected_pan=pan,
            )

        inst_key = isin or f"{inst_kind.upper()}:{ticker or name.upper()}"
        if inst_key not in instruments:
            instruments[inst_key] = ParsedInstrument(
                instrument_key=inst_key,
                kind=inst_kind,
                isin=isin,
                amfi_code=row.get("amfi_code") or None,
                ticker=ticker,
                exchange=row.get("exchange") or ("NSE" if inst_kind in ("equity", "etf") else None),
                name=name,
                amc=None,
                category=None,
                sub_category=None,
                metadata={},
            )

        try:
            t_date = parse_event_date(row.get("trade_date", ""))
            qty_raw = row.get("quantity", "").strip()
            if inst_kind == "custom" and ev_type in ("CONTRIBUTION", "WITHDRAWAL"):
                validate_custom_event(
                    event_type=ev_type, instrument_kind=inst_kind, quantity=Decimal("0")
                )
            if not qty_raw and (
                ev_type in QUANTITY_REQUIRED_EVENT_TYPES
                or (inst_kind == "custom" and ev_type == "VALUATION")
            ):
                if inst_kind == "custom":
                    if ev_type == "VALUATION":
                        raise ValueError(
                            "Enter the number of units this stated value is for. A custom asset is "
                            "counted in units; for a one-off asset such as a plot, enter 1."
                        )
                    raise ValueError(
                        "Enter the number of units for this custom asset. For a one-off asset such "
                        "as a plot, enter 1."
                    )
                raise ValueError("Fill in the quantity: it is missing or blank.")
            qty = parse_event_decimal("quantity", qty_raw or "0")
            if inst_kind == "custom":
                validate_custom_amount_present(
                    event_type=ev_type,
                    instrument_kind=inst_kind,
                    amount_text=row.get("amount", ""),
                )
            price_raw = row.get("price", "").strip() or "0"
            price = parse_event_decimal("price", price_raw)
            amount_raw = row.get("amount", "").strip()
            amount_derived = not amount_raw
            if amount_raw:
                amount = parse_event_decimal("amount", amount_raw)
            else:
                try:
                    with localcontext() as ctx:
                        ctx.prec = 60
                        amount = (qty * price).quantize(Decimal("0.01"))
                except DecimalException as exc:
                    raise ValueError(
                        "Could not calculate the amount from quantity × price. Check the numbers."
                    ) from exc
                amount = check_event_decimal_bounds("amount", amount)
            fees = parse_event_decimal("fees", row.get("fees", "").strip() or "0")
            validate_event_values(
                ev_type,
                qty,
                price,
                amount,
                amount_derived=amount_derived,
            )
            detail = validate_epf_amounts(
                event_type=ev_type,
                instrument_kind=inst_kind,
                total=amount,
                employee_amount=row.get("employee_amount") or None,
                employer_amount=row.get("employer_amount") or None,
            )
            detail.update(
                validate_epf_opening_balance(
                    event_type=ev_type,
                    instrument_kind=inst_kind,
                    total=amount,
                    trade_date=t_date,
                    taxable_corpus=row.get("taxable_corpus") or None,
                )
            )
            for optional_key in ("original_acq_date", "cost_known", "acquired_known"):
                if row.get(optional_key):
                    detail[optional_key] = row[optional_key].strip()
                    if optional_key == "original_acq_date":
                        try:
                            date.fromisoformat(detail[optional_key])
                        except ValueError as exc:
                            raise ValueError("original_acq_date must be YYYY-MM-DD.") from exc
                    else:
                        low = str(detail[optional_key]).strip().lower()
                        if low not in ("true", "false"):
                            raise ValueError(f"{optional_key} must be true or false.")
                        detail[optional_key] = low == "true"
            if (
                inst_kind == "custom"
                and amount == 0
                and ev_type
                in (
                    "BUY",
                    "OPENING_LOT",
                    "SWITCH_IN",
                    "DIVIDEND_REINVEST",
                    "SGB_ISSUE",
                    "RSU_VEST",
                    "SEGREGATION",
                )
                and "cost_known" not in detail
            ):
                detail["cost_known"] = True
        except ValueError as exc:
            raise IngestionError(f"Chavanni CSV line {row_num}: {exc}") from exc

        dkey = compute_dedup_key(
            event_type=ev_type,
            instrument_key=inst_key,
            trade_date=t_date,
            quantity=qty,
            amount=amount,
        )
        occ = seen_occ[(acc_key, dkey)]
        seen_occ[(acc_key, dkey)] += 1
        events.append(
            ParsedEvent(
                account_key=acc_key,
                instrument_key=inst_key,
                event_type=ev_type,
                trade_date=t_date,
                settle_date=None,
                quantity=qty,
                price=price,
                amount=amount,
                fees=fees,
                dedup_key=dkey,
                occurrence_index=occ,
                detail=detail,
                description=f"CSV {ev_type} {name}",
            )
        )
    if not events:
        warnings.append("Chavanni CSV contained no transaction rows.")

    return ParsedStatement(
        source_kind="chavanni_csv",
        parser_version=PARSER_VERSION,
        accounts=list(accounts_map.values()),
        instruments=instruments,
        events=events,
        snapshots=[],
        warnings=warnings,
    )




NAME = "chavanni_csv"


def detect(data: bytes, filename: str, source_kind: str | None = None) -> Detection | None:
    if source_kind is not None:
        if source_kind == NAME:
            return Detection(NAME, f"source_kind is '{source_kind}'", 1.0)
        return None
    lower = filename.lower()
    if lower.endswith(".csv") or lower.endswith(".txt"):
        return Detection(NAME, "CSV/text file fallback", 0.2)
    return None


def parse(
    data: bytes,
    filename: str | None = None,
    password: str | None = None,
    source_kind: str | None = None,
) -> ParsedStatement:
    return parse_chavanni_csv(data)


PARSER = Parser(NAME, detect, parse)
