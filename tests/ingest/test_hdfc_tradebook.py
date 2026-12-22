"""Tests for HDFC Securities Equity Trade Report CSV ingestion."""

import csv
import io

from chavanni.core.ingest.parsers import detect, parse


def _report() -> bytes:
    rows = [
        ["Equity Trade Report/AGTS for the period 01/01/26 to 31/01/26"],
        [],
        ["Name of client", "Test Investor"],
        [],
        [],
        ["Entity Id : 123456"],
        ["Trd", "Trd No.", "Order No.", "Exch", "Sett", "Sett", "Trade", "Order", "Scrip", "Buy", "Qty", "Mkt", "Mkt"],
        ["Dt", "", "", "", "No", "Type", "Time", "Time", "Name", "/Sell", "", "Price", "Value"],
        [],
        [],
        ["01-Jan-26", "", "", "NSE", "", "M", "10:00:00", "10:00:00", "TEST LTD", "B", "10", "100.00", "1000", "D", "1.25", "0.10", "0", "0.02", "0", "0.58", "0", "0", "0", "0", "-1001.95", "Cash", "N", "0"],
        ["02-Jan-26", "", "", "NSE", "", "M", "10:01:00", "10:01:00", "TEST LTD", "S", "2", "110.00", "220", "D", "0.55", "0.05", "0", "0.01", "0", "0", "0", "0", "0", "0", "219.39", "Cash", "N", "0"],
    ]
    out = io.StringIO()
    csv.writer(out).writerows(rows)
    return out.getvalue().encode()


def test_hdfc_report_is_detected_and_parsed_with_its_own_account_identity():
    raw = _report()
    detection = detect(raw, "Equity Trade Details.csv")
    assert detection.parser == "hdfc"
    statement = parse(detection, raw, "Equity Trade Details.csv")
    assert statement.source_kind == "hdfc_tradebook"
    assert statement.accounts[0].institution == "HDFC Securities"
    assert statement.accounts[0].external_id == "HDFC-PRIMARY"
    assert len(statement.events) == 2
    assert {event.event_type for event in statement.events} == {"BUY", "SELL"}
    assert all(event.account_key == statement.accounts[0].account_key for event in statement.events)
    assert [str(event.fees) for event in statement.events] == ["1.95", "0.61"]
