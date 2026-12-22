"""Issues #180 and #181: Zerodha status left out, damaged CSV guarded, small fixes."""

from __future__ import annotations

import io

import openpyxl
import pytest

from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.parsers import mapped_columns
from chavanni.core.ingest.parsers.chavanni_csv import parse_chavanni_csv
from chavanni.core.ingest.parsers.zerodha import parse_zerodha_tradebook

HEAD = [
    "symbol", "isin", "trade_date", "exchange", "segment", "series", "trade_type",
    "auction", "quantity", "price", "trade_id", "order_id", "order_execution_time",
]


def _book(rows: list[list[object]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    for row in rows:
        ws.append(row)
    out = io.BytesIO()
    wb.save(out)
    wb.close()
    return out.getvalue()


def _trade(symbol: str, qty: str, trade_id: str, status: str | None = None) -> list[str]:
    row = [
        symbol, "INE002A01018", "2026-04-10", "NSE", "EQ", "EQ", "buy", "false",
        qty, "100", trade_id, "2", "2026-04-10T10:00:00",
    ]
    if status is not None:
        row.append(status)
    return row


# --------------------------------------------------------------------------- #180


def test_zerodha_status_column_leaves_out_closed_orders_and_names_them() -> None:
    for is_xlsx in (False, True):
        with_status = [HEAD + ["Status"]]
        rows = [
            _trade("DAYA", "1", "1", "Complete"),
            _trade("DAYB", "2", "2", "Rejected"),
            _trade("DAYC", "3", "3", "Cancelled"),
            _trade("DAYD", "4", "4", ""),
        ]
        if is_xlsx:
            raw = _book(with_status + rows)
            parsed = parse_zerodha_tradebook(raw, is_xlsx=True, filename="status.xlsx")
        else:
            text = "\n".join(",".join(r) for r in with_status + rows) + "\n"
            raw = text.encode()
            parsed = parse_zerodha_tradebook(raw, is_xlsx=False, filename="status.csv")
        assert [e.description.rsplit(" ", 1)[-1] for e in parsed.events] == ["DAYA", "DAYD"]
        warning = " ".join(parsed.warnings)
        assert "Rejected" in warning and "Cancelled" in warning


@pytest.mark.parametrize("is_xlsx", [False, True])
def test_zerodha_unknown_status_never_becomes_a_trade(is_xlsx: bool) -> None:
    rows = [HEAD + ["Status"], _trade("DAYA", "1", "1", "Complete"), _trade("DAYB", "2", "2", "Partly filled")]
    if is_xlsx:
        raw = _book(rows)
        with pytest.raises(IngestionError, match="Match the columns yourself"):
            parse_zerodha_tradebook(raw, is_xlsx=True, filename="status.xlsx")
    else:
        raw = ("\n".join(",".join(r) for r in rows) + "\n").encode()
        with pytest.raises(IngestionError, match="Match the columns yourself"):
            parse_zerodha_tradebook(raw, is_xlsx=False, filename="status.csv")


def test_zerodha_tradebook_without_status_column_is_unchanged() -> None:
    rows = [HEAD, _trade("DAYA", "1", "1"), _trade("DAYB", "2", "2")]
    raw = ("\n".join(",".join(r) for r in rows) + "\n").encode()
    parsed = parse_zerodha_tradebook(raw, is_xlsx=False, filename="tb.csv")
    assert len(parsed.events) == 2
    assert not any("status" in w.lower() for w in parsed.warnings)


# --------------------------------------------------------------------------- #181 damaged CSV


def test_zerodha_csv_quoted_cell_holding_row_like_text_is_refused() -> None:
    header = HEAD + ["remarks"]
    row = _trade("DAYA", "1", "1") + ["first line"]
    embedded = ",".join(_trade("DAYB", "2", "2")) + ",later"  # same 13 separators as the heading
    lines = [",".join(header), ",".join(row[:-1]) + ',"first line\n' + embedded + '"']
    text = "\n".join(lines) + "\n"
    with pytest.raises(IngestionError, match="spans lines|quoted cell"):
        parse_zerodha_tradebook(text.encode(), is_xlsx=False, filename="tb.csv")


def test_zerodha_csv_ordinary_multiline_remark_is_allowed() -> None:
    header = HEAD + ["remarks"]
    row = _trade("DAYA", "1", "1") + ["first line\nsecond line, with commas"]
    text = ",".join(header) + "\n" + ",".join(row[:13]) + ',"first line\nsecond line, with commas"\n'
    parsed = parse_zerodha_tradebook(text.encode(), is_xlsx=False, filename="tb.csv")
    assert len(parsed.events) == 1


def test_chavanni_csv_quoted_cell_holding_row_like_text_is_refused() -> None:
    header = [
        "account", "kind", "isin", "ticker", "name", "event_type", "trade_date",
        "quantity", "price", "amount", "notes",
    ]
    row = ["A1", "equity", "INE002A01018", "DAYA", "Made Up Ltd", "BUY", "2026-04-01",
           "1", "100", "100", "ok"]
    embedded = "A1,equity,INE002A01018,DAYB,Made Up Ltd,BUY,2026-04-02,2,100,200,ok"
    text = (
        ",".join(header) + "\n"
        + ",".join(row[:10]) + ',"ok\n' + embedded + '"\n'
    )
    with pytest.raises(IngestionError, match="spans lines|quoted cell"):
        parse_chavanni_csv(text.encode())


def test_chavanni_csv_ordinary_multiline_remark_is_allowed() -> None:
    header = [
        "account", "kind", "isin", "ticker", "name", "event_type", "trade_date",
        "quantity", "price", "amount", "notes",
    ]
    row = ["A1", "equity", "INE002A01018", "DAYA", "Made Up Ltd", "BUY", "2026-04-01",
           "1", "100", "100", '"first line\nsecond line"']
    text = ",".join(header) + "\n" + ",".join(row) + "\n"
    parsed = parse_chavanni_csv(text.encode())
    assert len(parsed.events) == 1


def test_matched_csv_quoted_cell_holding_row_like_text_is_refused() -> None:
    header = ["Date", "Name", "Type", "Quantity", "Price", "Status"]
    embedded = "2026-04-03,Made Up Ltd,buy,3,100,Complete"
    text = (
        ",".join(header) + "\n"
        '2026-04-01,Made Up Ltd,buy,1,100,"Complete\n' + embedded + '"\n'
    )
    with pytest.raises(IngestionError, match="spans lines|quoted cell"):
        mapped_columns.load_table(text.encode(), "damaged.csv")


def test_matched_csv_ordinary_multiline_remark_is_allowed() -> None:
    header = ["Date", "Name", "Type", "Quantity", "Price", "Remarks"]
    text = (
        ",".join(header) + "\n"
        '2026-04-01,Made Up Ltd,buy,1,100,"first line\nsecond line"\n'
    )
    table = mapped_columns.load_table(text.encode(), "remarks.csv")
    assert len(table.rows) == 1


# --------------------------------------------------------------------------- #181 small points


def test_chavanni_csv_long_name_error_names_the_row() -> None:
    header = [
        "account", "kind", "isin", "ticker", "name", "event_type", "trade_date",
        "quantity", "price", "amount",
    ]
    long_name = "Q" * 301
    text = ",".join(header) + "\n" + ",".join(
        ["A1", "equity", "INE002A01018", "DAYA", long_name, "BUY", "2026-04-01", "1", "100", "100"]
    ) + "\n"
    with pytest.raises(IngestionError, match="line 2.*name.*more than 300"):
        parse_chavanni_csv(text.encode())


def test_slow_child_slot_gives_a_message_not_a_long_wait(monkeypatch) -> None:
    from chavanni.core.ingest import limited_child

    monkeypatch.setattr(limited_child, "CHILD_WAIT_SECONDS", 0.05)
    held = limited_child._CHILD_LOCK.acquire(timeout=1)
    assert held
    try:
        with pytest.raises(IngestionError, match="Another PDF or Excel file is still being read"):
            limited_child.run_limited_job("xlsx_zerodha", b"", refusal_message="no")
    finally:
        limited_child._CHILD_LOCK.release()


def test_formatted_empty_last_row_in_an_unknown_workbook_is_read_quickly() -> None:
    import time
    import zipfile

    from chavanni.core.ingest.models import IngestionError as IngestError
    from chavanni.core.ingest.pipeline.preview import detect_and_parse

    base = _book([["Date", "Qty", "Price"], ["2026-04-01", "1", "100"]])
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(base)) as src, zipfile.ZipFile(out, "w") as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                text = data.decode("utf-8")
                text = text.replace(
                    "</sheetData>",
                    '<row r="1048576"><c r="A1048576" s="0"/></row></sheetData>',
                )
                data = text.encode("utf-8")
            dst.writestr(item, data)
    started = time.monotonic()
    with pytest.raises(IngestError, match="Match the columns yourself"):
        detect_and_parse(out.getvalue(), "book.xlsx")
    assert time.monotonic() - started < 10



def test_frozen_reader_uses_the_executable_private_entrypoint(monkeypatch) -> None:
    from chavanni.core.ingest import limited_child

    monkeypatch.setattr(limited_child.sys, "frozen", True, raising=False)
    monkeypatch.setattr(limited_child.sys, "executable", r"C:\\Chavanni\\Chavanni.exe")
    assert limited_child._child_command() == [
        r"C:\\Chavanni\\Chavanni.exe",
        "--chavanni-ingest-child",
    ]


def test_source_reader_uses_python_code_mode(monkeypatch) -> None:
    from chavanni.core.ingest import limited_child

    monkeypatch.setattr(limited_child.sys, "frozen", False, raising=False)
    monkeypatch.setattr(limited_child.sys, "executable", "/usr/bin/python")
    assert limited_child._child_command() == [
        "/usr/bin/python", "-P", "-c", limited_child._CHILD_CODE
    ]
