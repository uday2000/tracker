"""HDFC Securities Equity Trade Report / AGTS CSV parser."""

from __future__ import annotations

import csv
import io
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, InvalidOperation

from chavanni.core.ingest.accounts import account_key
from chavanni.core.ingest.models import IngestionError, ParsedStatement
from chavanni.core.ingest.parsers.interface import Detection, Parser
from chavanni.core.ingest.parsers.zerodha import parse_zerodha_tradebook

NAME = "hdfc"
SOURCE_KIND = "hdfc_tradebook"
PARSER_VERSION = "hdfc-v1"

# HDFC's report has a four-line, vertically-combined header and many trailing empty columns.
# The stable positions in its Equity Trade Report are: date=0, exchange=3, scrip=8,
# buy/sell=9, quantity=10, market price=11.
def _is_report(rows: list[list[str]]) -> bool:
    head = " ".join(" ".join(row).lower() for row in rows[:12])
    return (
        "equity trade report" in head
        and all(token in head for token in ("scrip", "buy", "qty", "mkt", "price"))
    )


def _date_iso(value: str) -> str:
    text = value.strip()
    for fmt in ("%d-%b-%y", "%d-%b-%Y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError(f"Unrecognised trade date {text!r}")


def parse_hdfc_tradebook(data: bytes, filename: str | None = None) -> ParsedStatement:
    try:
        text = data.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(text, newline=""), strict=True))
    except (UnicodeDecodeError, csv.Error) as exc:
        raise IngestionError(f"Could not read HDFC trade report CSV: {exc}") from exc
    if not rows or not _is_report(rows):
        raise IngestionError(
            "This is not a recognised HDFC Securities Equity Trade Report / AGTS CSV."
        )

    normalized = io.StringIO()
    writer = csv.writer(normalized, lineterminator="\n")
    writer.writerow([
        "symbol", "exchange", "trade_type", "quantity", "price", "trade_date",
        "order_execution_time",
    ])
    imported = 0
    malformed = 0
    fees_by_row: dict[int, Decimal] = {}
    for line_no, row in enumerate(rows[10:], start=11):
        if len(row) <= 11:
            continue
        symbol = row[8].strip()
        side = row[9].strip().upper()
        quantity = row[10].strip().replace(",", "")
        price = row[11].strip().replace(",", "")
        if not symbol and not side and not quantity and not price:
            continue
        if not symbol or side not in {"B", "S", "BUY", "SELL"}:
            # Header/footer and non-trade lines are ignored; rows that look like a trade
            # but lack required values are counted and surfaced below.
            if symbol or side or quantity or price:
                malformed += 1
            continue
        try:
            trade_date = _date_iso(row[0])
            if not quantity or not price:
                raise ValueError("missing quantity or price")
            qty_value = Decimal(quantity)
            price_value = Decimal(price)
            if (
                not qty_value.is_finite()
                or not price_value.is_finite()
                or qty_value <= 0
                or price_value < 0
            ):
                raise ValueError("invalid quantity or price")
        except InvalidOperation as exc:
            raise IngestionError(f"HDFC trade report line {line_no}: invalid quantity or price") from exc
        except ValueError as exc:
            raise IngestionError(f"HDFC trade report line {line_no}: {exc}") from exc
        fee_values: list[Decimal] = []
        try:
            for raw_fee in row[14:24]:
                fee = Decimal(raw_fee.strip().replace(",", "") or "0")
                if not fee.is_finite() or fee < 0:
                    raise ValueError("invalid charge amount")
                fee_values.append(fee)
        except (InvalidOperation, ValueError) as exc:
            raise IngestionError(f"HDFC trade report line {line_no}: invalid charge amount") from exc
        fees_by_row[imported + 1] = sum(fee_values, Decimal("0"))
        writer.writerow([
            symbol, row[3].strip(), "BUY" if side in {"B", "BUY"} else "SELL",
            quantity, price, trade_date, row[6].strip(),
        ])
        imported += 1

    if not imported:
        raise IngestionError("No equity trade rows were found in the HDFC report.")
    # Reuse the mature trade-row validation, instrument resolution and deduplication logic,
    # then replace the source/account identity so HDFC trades never merge with Zerodha.
    parsed = parse_zerodha_tradebook(normalized.getvalue().encode("utf-8"), filename="hdfc.csv")
    key = account_key("demat", "HDFC Securities", "HDFC-PRIMARY")
    account = replace(
        parsed.accounts[0],
        account_key=key,
        institution="HDFC Securities",
        external_id="HDFC-PRIMARY",
    )
    events = [
        replace(
            event,
            account_key=key,
            fees=fees_by_row.get(int(event.detail.get("_row_index", 0)), Decimal("0")),
            description=f"HDFC Securities {event.event_type} {parsed.instruments[event.instrument_key].name}",
        )
        for event in parsed.events
    ]
    warnings = list(parsed.warnings)
    if malformed:
        warnings.append(f"Ignored {malformed} non-trade or incomplete row(s) in the HDFC report.")
    return replace(
        parsed,
        source_kind=SOURCE_KIND,
        parser_version=PARSER_VERSION,
        accounts=[account],
        events=events,
        warnings=warnings,
    )


def detect(data: bytes, filename: str, source_kind: str | None = None) -> Detection | None:
    if source_kind is not None:
        return Detection(NAME, f"source_kind is '{source_kind}'", 1.0) if source_kind == SOURCE_KIND else None
    if not filename.lower().endswith((".csv", ".txt")):
        return None
    try:
        rows = list(csv.reader(io.StringIO(data[:65536].decode("utf-8-sig"), newline="")))
    except (UnicodeDecodeError, csv.Error):
        return None
    if _is_report(rows):
        return Detection(NAME, "HDFC Equity Trade Report / AGTS heading found", 0.95)
    return None


def parse(data: bytes, filename: str | None = None, password: str | None = None,
          source_kind: str | None = None) -> ParsedStatement:
    return parse_hdfc_tradebook(data, filename)


PARSER = Parser(NAME, detect, parse)
