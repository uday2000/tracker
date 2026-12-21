"""FY 2024-25 exemption-order rule is attached to the totals, not to the rows (issue #28).

The order in which the single ₹1,25,000 exemption is set against the 10% and 12.5% s.112A
gains matters only when the year has net s.112A gains at both rates and the exemption does not
cover all of them.  Rows stay verified for their own figures; the note and its "Not verified"
label belong beside the exemption and estimated tax.  All data is made up.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi.testclient import TestClient

from chavanni.core.tax.gains import realized_gains
from chavanni.core.tax.rules import EXEMPTION_ORDER_RULE_ID
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name
from tests.tax.test_tax_cases import FIXTURES, load_case, load_case_file

FY = "2024-25"
PAN = "ABCDE1234F"

def _both_rates_under_exemption() -> dict:
    """Both FY 2024-25 rates have gains, but ₹1,25,000 covers everything (no tax to split)."""
    return {
        "id": "both-rates-covered",
        "financial_year": FY,
        "inputs": {
            "people": [{"pan": PAN, "name": "Asha Example"}],
            "accounts": [
                {
                    "id": "demat",
                    "pan": PAN,
                    "kind": "demat",
                    "institution": "CDSL",
                    "number": "1201",
                }
            ],
            "instruments": [
                {
                    "id": "PRE",
                    "kind": "equity",
                    "name": "Before July Ltd",
                    "isin": "INE000A01040",
                    "facts": {"listed": True},
                },
                {
                    "id": "POST",
                    "kind": "equity",
                    "name": "From July Ltd",
                    "isin": "INE000A01041",
                    "facts": {"listed": True},
                },
            ],
            "transactions": [
                {
                    "id": "b1", "date": "2022-01-10", "account": "demat", "instrument": "PRE",
                    "type": "BUY", "units": "100", "amount": "50000.00",
                    "charges": "0.00", "stt": "50.00", "facts": {},
                },
                {
                    "id": "s1", "date": "2024-07-22", "account": "demat", "instrument": "PRE",
                    "type": "SELL", "units": "100", "amount": "70000.00",
                    "charges": "0.00", "stt": "70.00", "facts": {},
                },
                {
                    "id": "b2", "date": "2022-02-10", "account": "demat", "instrument": "POST",
                    "type": "BUY", "units": "100", "amount": "50000.00",
                    "charges": "0.00", "stt": "50.00", "facts": {},
                },
                {
                    "id": "s2", "date": "2024-07-23", "account": "demat", "instrument": "POST",
                    "type": "SELL", "units": "100", "amount": "80000.00",
                    "charges": "0.00", "stt": "80.00", "facts": {},
                },
            ],
            "corporate_actions": [],
        },
        "expected": {"rows": [], "totals": {}},
    }

def _report(case: dict, tmp_path: Path) -> tuple[object, object]:
    loaded = load_case(case, tmp_path)
    try:
        rep = realized_gains(loaded.ledger, FY, PAN, replay=loaded.replay)
    finally:
        loaded.conn.close()
    return rep, loaded
def test_not_shown_when_only_one_rate_has_net_112a_gains(tmp_path: Path) -> None:
    case = load_case_file(FIXTURES / "equity-fund-ltcg.json")
    rep, _ = _report(case, tmp_path)
    assert rep.rows and all(r.rule_evidence == "verified" for r in rep.rows)
    assert rep.exemption_order_rule_ids == ()
    assert rep.exemption_order_rule_evidence is None
    assert rep.exemption_order_note is None

def test_not_shown_when_the_exemption_covers_both_rate_sides(tmp_path: Path) -> None:
    rep, _ = _report(_both_rates_under_exemption(), tmp_path)
    assert len(rep.rows) == 2
    assert all(r.rule_evidence == "verified" for r in rep.rows)
    assert rep.ltcg_112a_taxable == 0
    assert rep.exemption_order_rule_ids == ()
    assert rep.exemption_order_rule_evidence is None
    assert rep.exemption_order_note is None

def test_rows_never_cite_the_exemption_order_rule() -> None:
    for path in sorted(FIXTURES.glob("*.json")):
        if json.loads(path.read_text(encoding="utf-8")).get("financial_year") != FY:
            continue
        # Static guard: the rule belongs to the formula, not to any row's own evidence.
        text = path.read_text(encoding="utf-8")
        assert EXEMPTION_ORDER_RULE_ID not in text, path
