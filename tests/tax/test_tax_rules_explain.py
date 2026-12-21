"""Issue #23: one rule table with evidence levels and anchors checked against docs/tax-rules.md."""

from __future__ import annotations

import asyncio
import csv
import io
import re
import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from itertools import count
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core.analytics.income import compute_income, export_income_csv
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ledger.engine import load_ledger
from chavanni.core.ledger.mutations import edit_event
from chavanni.core.ledger.quality import SGB_MATURITY_UNKNOWN, TAX_RULE_UNSUPPORTED
from chavanni.core.sgb import effective_sgb_details
from chavanni.core.tax.gains import loss_set_off_note, realized_gains
from chavanni.core.tax.rules import (
    TAX_RULES,
    add_months,
    classify_disposal,
    estimate_leaves_out,
    fy_tax_labels,
    rule_evidence_for,
    rules_payload,
)
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs" / "tax-rules.md"

def _doc_sections() -> dict[str, str]:
    text = DOC.read_text(encoding="utf-8")
    anchors = list(re.finditer(r'<a id="([^"]+)"></a>', text))
    out: dict[str, str] = {}
    for i, m in enumerate(anchors):
        start = m.end()
        end = anchors[i + 1].start() if i + 1 < len(anchors) else len(text)
        out[m.group(1)] = text[start:end]
    return out

def _doc_levels(section: str) -> set[str]:
    low = section.lower()
    levels: set[str] = set()
    if re.search(r"(?<!un)\bverified\b", low):
        levels.add("verified")
    if re.search(r"\bsupported\b", low):
        levels.add("supported")
    if (
        re.search(r"\bunverified\b", low)
        or re.search(r"\bnot verified\b", low)
        or re.search(r"\bnot checked\b", low)
    ):
        levels.add("unverified")
    return levels

def test_every_rule_has_a_doc_anchor_and_the_docs_evidence_level() -> None:
    text = DOC.read_text(encoding="utf-8").replace("**", "").replace("`", "")
    sections = _doc_sections()
    # rule id -> (evidence level, the words in docs/tax-rules.md the level rests on)
    expected: dict[str, tuple[str, str]] = {
        "stcg_111a_pre_2024": ("verified", "Evidence. Verified. Checked. 2026-12-17."),
        "stcg_111a_from_2024": ("verified", "Evidence. Verified. Checked. 2026-12-17."),
        "ltcg_112a_fy2017_18": ("verified", "the FY 2017-18 exemption"),
        "ltcg_112a_pre_2024": ("verified", "rates, exempt amounts, dates"),
        "ltcg_112a_from_2024": ("verified", "rates, exempt amounts, dates"),
        "ltcg_112a_exemption_old": ("verified", "rates, exempt amounts, dates"),
        "ltcg_112a_exemption_fy2024_25": ("verified", "the FY 2024-25 aggregate rule"),
        "ltcg_112a_exemption_order_fy2024_25": (
            "unverified",
            "whether the ₹1.25 L is set against the 10% part or the 12.5% part first",
        ),
        "ltcg_112a_exemption_new": ("verified", "rates, exempt amounts, dates"),
        "ltcg_112a_fy2017_18_loss_bar": (
            "supported",
            "the bar on setting off long-term losses up to 31 Mar 2018",
        ),
        "holding_12m": ("verified", "the periods and the date of change"),
        "holding_listed_unit_pre_2024": ("verified", "the periods and the date of change"),
        "holding_listed_unit_from_2024": (
            "supported",
            'listed mutual fund units are "securities" and so get 12 months from 23 Jul 2024',
        ),
        "holding_unlisted_pre_2024": ("verified", "the periods and the date of change"),
        "holding_unlisted_from_2024": ("verified", "the periods and the date of change"),
        "holding_listed_unit_same_result": (
            "verified",
            "short-term at 12 months or less and long-term after more than 24 months",
        ),
        "holding_undated_units": (
            "unverified",
            "showing that part of a sale as unknown because its FIFO order depends on a missing purchase date",
        ),
        "holding_sgb_listed": (
            "unverified",
            "whether an SGB held as an RBI Certificate of Holding, not in demat, is a",
        ),
        "holding_sgb_not_listed_pre_2024": (
            "unverified",
            "whether an SGB held as an RBI Certificate of Holding, not in demat, is a",
        ),
        "holding_sgb_not_listed": (
            "unverified",
            "whether an SGB held as an RBI Certificate of Holding, not in demat, is a",
        ),
        "holding_split_gain": (
            "unverified",
            "when the holding period of split (or consolidated) shares starts",
        ),
        "holding_split_loss": (
            "unverified",
            "when the holding period of split (or consolidated) shares starts",
        ),
        "holding_guessed_class": ("unverified", "Guesses and losses (not verified)."),
        "grandfathering_112a": (
            "verified",
            'the formula, the "highest price" rule, the no-trade fallback, NAV for unlisted units',
        ),
        "grandfathering_112a_dual_listing": (
            "unverified",
            "which exchange to use for a share listed on both NSE and BSE",
        ),
        "ltcg_112_pre_2024_indexed": (
            "verified",
            "the rates, the 23 Jul 2024 split, the 10% cap for listed securities other than units",
        ),
        "ltcg_112_pre_2024_later_sgb_listed": (
            "unverified",
            "indexation for SGBs of series notified after the 2015 Scheme, for transfers before 23 Jul 2024",
        ),
        "ltcg_112_pre_2024_later_sgb_unlisted": (
            "unverified",
            "indexation for SGBs of series notified after the 2015 Scheme, for transfers before 23 Jul 2024",
        ),
        "ltcg_112_pre_2024_sgb_series_unknown": (
            "unverified",
            "indexation for SGBs of series notified after the 2015 Scheme, for transfers before 23 Jul 2024",
        ),
        "ltcg_112_from_2024": ("verified", "the rates, the 23 Jul 2024 split"),
        "stcg_50aa": (
            "verified",
            "the 1 April 2023 acquisition cutoff, MLD and unlisted-bond scope, both definitions",
        ),
        "stcg_slab": ("verified", "the rates, the 23 Jul 2024 split"),
        "sgb_exempt_2015_pre_2026": (
            "verified",
            "exemption for redemption of 2015-Scheme bonds (series 2015-I) up to 31 March 2026, with no holding condition",
        ),
        "sgb_exempt_issue_to_maturity": (
            "verified",
            "from tax year 2026-27, exemption only for bonds held from original issue to maturity",
        ),
        "sgb_taxable_post_2026": (
            "verified",
            "from tax year 2026-27, exemption only for bonds held from original issue to maturity",
        ),
        "sgb_taxable_later_series_pre_2026": (
            "unverified",
            "redemptions before 1 April 2026 of series notified after the 2015 Scheme",
        ),
        "sgb_taxable_unknown_series_pre_2026": (
            "unverified",
            "redemptions before 1 April 2026 of series notified after the 2015 Scheme",
        ),
        "sgb_loss_not_set_off_pre_2026": (
            "unverified",
            "redemptions before 1 April 2026 of series notified after the 2015 Scheme",
        ),
        "sgb_sale_taxable": ("verified", "exemption for redemption of 2015-Scheme bonds (series 2015-I) up to 31 March 2026"),
        "loss_set_off_order": (
            "unverified",
            "the order across rate buckets, and across the 23 Jul 2024 split in FY 2024-25",
        ),
        "speculative_same_day": ("unverified", "same-day matching before FIFO"),
        "share_merger": (
            "verified",
            "Merger into an Indian company, paid in its shares",
        ),
        "share_demerger": (
            "verified",
            "cost of acquisition of the shares in the resulting company",
        ),
        "fmv_2018_merger_demerger": (
            "unverified",
            "31-Jan-2018 value total moves with the lots",
        ),
        "gift_or_inheritance": (
            "verified",
            "previous owner's cost and holding period",
        ),
        "own_account_transfer": (
            "unverified",
            "moves between one's own accounts (no official text)",
        ),
        "fund_scheme_merger": (
            "verified",
            "mutual fund scheme merger",
        ),
        "segregated_cost_not_split": (
            "unverified",
            "Splitting the main fund's cost by NAV is not done yet",
        ),
        "bonus_stripping": ("unverified", "how to spread the ignored loss over several bonus lots"),
        "dividend_taxable_from_2020": ("verified", "dividends and mutual fund income taxable from 1 April 2020"),
        "dividend_foreign_taxable": ("verified", "the domestic-company limit of s.10(34) before then"),
        "dividend_exempt_10_34": ("verified", "the domestic-company limit of s.10(34) before then"),
        "dividend_exempt_10_35": ("verified", "dividends and mutual fund income taxable from 1 April 2020"),
        "dividend_115bbda": ("verified", "the s.115BBDA exception (over ₹10 lakh, 10%)"),
        "dividend_115bbda_applicability": (
            "unverified",
            "later amendments to whom s.115BBDA applies",
        ),
        "dividend_payer_unknown": (
            "unverified",
            "a pre-April-2020 dividend whose payer cannot be identified is treated as taxable",
        ),
        "dividend_payer_unknown_from_2020": (
            "verified",
            "a dividend from 1 April 2020 is taxable at slab rates whoever paid it",
        ),
        "sgb_interest_taxable": ("verified", "SGB interest taxable"),
        "ppf_interest_exempt": ("supported", "PPF interest exempt under the PPF Scheme, 2019"),
        "epf_interest_taxable": (
            "verified",
            "the ₹2.5 L and ₹5 L thresholds, the 1 April 2021 start, the two-account method",
        ),
        "epf_withdrawal_order": ("unverified", "which account a withdrawal reduces first"),
        "epf_pan_limit": (
            "unverified",
            "one limit is applied for the person (PAN) across all EPF accounts on record",
        ),
        "epf_interest_year_split": (
            "unverified",
            "interest credited in a later financial year is split using the credit date's fund year",
        ),
        "epf_interest_pre_2021_exempt": ("verified", "the 1 April 2021 start"),
        "other_interest_unverified": (
            "unverified",
            "interest on an asset other than PPF, EPF or a Sovereign Gold Bond has no checked rule",
        ),
        "before_fy2017_18_unchecked": (
            "unverified",
            "sales before 1 April 2017 (FY 2016-17 and earlier) are outside the checked rule table",
        ),
        "dividend_periods_itr2_ay2023_24": (
            "verified",
            "the five period boundaries for FY 2022-23 (AY 2023-24) and FY 2025-26 (AY 2026-27)",
        ),
        "dividend_periods_itr2_ay2026_27": (
            "verified",
            "the five period boundaries for FY 2022-23 (AY 2023-24) and FY 2025-26 (AY 2026-27)",
        ),
        "dividend_periods_itr2_unchecked": (
            "unverified",
            "only the AY 2023-24 and AY 2026-27 forms were opened",
        ),
        "custom_asset_tax_by_hand": (
            "unverified",
            "work this out by hand",
        ),
    }
    assert set(expected) == set(TAX_RULES), (
        sorted(set(TAX_RULES) - set(expected)),
        sorted(set(expected) - set(TAX_RULES)),
    )
    for rule in TAX_RULES.values():
        level, words = expected[rule.id]
        assert rule.evidence == level, (rule.id, rule.evidence, level)
        assert rule.anchor in sections, f"{rule.id}: missing anchor #{rule.anchor}"
        assert rule.id and rule.sentence
        if rule.from_date and rule.to_date:
            assert rule.from_date <= rule.to_date
        assert ". " not in rule.sentence[:-1], rule.id
        plain_section = sections[rule.anchor].replace("**", "").replace("`", "")
        assert words in text, f"{rule.id}: words not in doc: {words!r}"
        assert words in plain_section, f"{rule.id}: words not in anchor #{rule.anchor}: {words!r}"

def test_rule_payload_prints_the_same_sentence_and_section_numbers() -> None:
    rule = TAX_RULES["stcg_111a_from_2024"]
    payload = rules_payload([rule.id], "2026-27")[0]
    assert payload["sentence"] == rule.sentence
    assert payload["anchor"] == f"docs/tax-rules.md#{rule.anchor}"
    assert payload["evidence"] == rule.evidence == "verified"
    assert payload["section_label"] == "s.196 (s.111A)"
    old = rules_payload([rule.id], "2025-26")[0]
    assert old["section_label"] == "s.111A"
    assert rule_evidence_for([rule.id, "holding_guessed_class"]) == "unverified"

def test_leaves_out_keeps_only_the_requested_entries_in_order() -> None:
    texts = estimate_leaves_out(["cess", "surcharge"])
    assert len(texts) == 2
    assert "Surcharge" in texts[0] and "cess" in texts[1].lower()

# ----------------------------------------------------------------------------------------------
# SGB redemption (issue #23; docs/tax-rules.md#sgb-redemption-exemption, using #22/#63 details)
# ---------------------------------------------------------------------------------------------=

_SGB_PAN = "AAAPZ6060Q"
_sgb_seq = count(1)
SGB_2015_I = "IN0020150085"  # 2015-I, issue 2015-11-30, maturity 2023-11-30
SGB_LATER = "IN0020180033"  # 2018-19 Series I, issue 2018-05-04, maturity 2026-05-04

def _sgb_classify(*, isin: str | None, acq: date, sell: date, lot: str, event: str = "REDEMPTION"):
    return classify_disposal(
        kind="sgb",
        scheme_basis="other",
        acq_date=acq,
        sell_date=sell,
        sell_event_type=event,
        lot_event_type=lot,
        sgb_details=effective_sgb_details(isin) if isin else effective_sgb_details(None),
    )

def test_sgb_2015_scheme_exempt_before_april_2026_even_early_or_from_exchange() -> None:
    # Original subscriber, early redemption before 1 April 2026: s.47(viic) had no holding condition.
    d = _sgb_classify(isin=SGB_2015_I, acq=date(2015, 11, 30), sell=date(2022, 1, 1), lot="SGB_ISSUE")
    assert (d.term, d.section) == ("EXEMPT", "EXEMPT")
    # Bought on the exchange and redeemed with RBI before 1 April 2026: also exempt for the 2015 Scheme.
    d = _sgb_classify(isin=SGB_2015_I, acq=date(2019, 1, 1), sell=date(2022, 1, 1), lot="BUY")
    assert (d.term, d.section) == ("EXEMPT", "EXEMPT")

def test_sgb_later_series_before_april_2026_is_taxable_not_verified() -> None:
    details = effective_sgb_details(SGB_LATER)
    d = _sgb_classify(isin=SGB_LATER, acq=details.issue_date, sell=date(2023, 12, 1), lot="SGB_ISSUE")
    assert d.term == "LTCG" and d.section == "112"
    # Later series: no indexation (Unverified); an RBI-certificate bond is not listed -> 20% unindexed.
    assert d.rate_pct == Decimal("20")
    assert d.not_verified_note and "not verified" in d.not_verified_note.lower()
    # A later-series bond bought on the exchange is listed -> 10% unindexed cap before 23 Jul 2024.
    d_buy = _sgb_classify(isin=SGB_LATER, acq=date(2020, 1, 1), sell=date(2023, 12, 1), lot="BUY")
    assert d_buy.section == "112" and d_buy.rate_pct == Decimal("10")
    # Unknown series: treated as taxable with not verified, the reading that does not understate tax.
    d_unknown = _sgb_classify(isin=None, acq=date(2016, 1, 1), sell=date(2022, 1, 1), lot="SGB_ISSUE")
    assert d_unknown.term != "EXEMPT"
    assert d_unknown.not_verified_note and "series" in d_unknown.not_verified_note.lower()

def test_sgb_from_april_2026_exempt_only_original_subscriber_to_maturity() -> None:
    details = effective_sgb_details(SGB_LATER)
    assert details.maturity_date == date(2026, 5, 4)
    # Original subscriber holding from issue to maturity: exempt.
    d = _sgb_classify(isin=SGB_LATER, acq=details.issue_date, sell=details.maturity_date, lot="SGB_ISSUE")
    assert (d.term, d.section) == ("EXEMPT", "EXEMPT")
    assert "sgb_exempt_issue_to_maturity" in d.rule_ids
    # Early redemption after 1 April 2026: taxable, even for the original subscriber.
    early = _sgb_classify(isin=SGB_LATER, acq=details.issue_date, sell=date(2026, 4, 15), lot="SGB_ISSUE")
    assert early.term != "EXEMPT" and "sgb_taxable_post_2026" in early.rule_ids
    # Bought on the exchange and redeemed at maturity after 1 April 2026: taxable.
    bought = _sgb_classify(isin=SGB_LATER, acq=date(2020, 1, 1), sell=details.maturity_date, lot="BUY")
    assert bought.term != "EXEMPT" and "sgb_taxable_post_2026" in bought.rule_ids

def _sgb_db(tmp_path: Path) -> tuple[sqlite3.Connection, int]:
    db = tmp_path / "sgb-explain.db"
    migrate(db)
    conn = connect_rw(db)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test Person', 1, '2016-01-01')",
            (_SGB_PAN,),
        )
        acc = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at)"
            " VALUES ('demat', 'TestBroker', 'SGB1', ?, '2016-01-01')",
            (_SGB_PAN,),
        ).lastrowid
    return conn, int(acc)

def _sgb_event(conn: sqlite3.Connection, acc: int, inst: int, etype: str, d: date, amount: str) -> None:
    conn.execute(
        """
        INSERT INTO ledger_events (
            event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees,
            source_kind, dedup_key, created_at
        ) VALUES (?, ?, ?, ?, '1', ?, ?, '0', 'manual', ?, '2016-01-01')
        """,
        (etype, acc, inst, d.isoformat(), amount, amount, f"sgb-{next(_sgb_seq)}"),
    )

def test_sgb_missing_maturity_date_is_incomplete_never_exempt(tmp_path: Path) -> None:
    conn, acc = _sgb_db(tmp_path)
    with write_tx(conn):
        inst = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, name) VALUES ('sgb', 'IN0020999999', 'Unknown SGB')"
            ).lastrowid
        )
        _sgb_event(conn, acc, inst, "SGB_ISSUE", date(2018, 5, 4), "40000.00")
        _sgb_event(conn, acc, inst, "REDEMPTION", date(2026, 6, 1), "60000.00")
    rep = realized_gains(load_ledger(conn, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    conn.close()
    assert rep.rows == []
    assert len(rep.incomplete_rows) == 1
    row = rep.incomplete_rows[0]
    assert row.section is None and row.term is None
    assert SGB_MATURITY_UNKNOWN in row.reasons
    assert row.status == "needs_sgb_details"
    assert rep.excluded_sales_count == 1 and not rep.totals_complete

def test_pre_2024_section_112_gain_needing_indexation_is_marked_unsupported() -> None:
    # Unlisted non-equity fund bought 2020, sold 2022 (>24 months): section 112 before 23 Jul 2024.
    d = classify_disposal(
        kind="mutual_fund",
        scheme_basis="other",
        acq_date=date(2018, 1, 1),
        sell_date=date(2022, 6, 1),
        sell_event_type="SELL",
        lot_event_type="BUY",
    )
    assert (d.section, d.term, d.rate_pct) == ("112", "LTCG", Decimal("20"))
    assert d.unsupported is True and d.upper_limit is True
    assert "ltcg_112_pre_2024_indexed" in d.rule_ids
    assert d.unsupported_note and "Unsupported" in d.unsupported_note
    assert "upper limit" in d.unsupported_note.lower()

    # A listed gold ETF unit also needs indexation and gets the unindexed 20% upper limit.
    etf = classify_disposal(
        kind="etf",
        scheme_basis="other",
        acq_date=date(2019, 1, 1),
        sell_date=date(2022, 6, 1),
        sell_event_type="SELL",
        lot_event_type="BUY",
    )
    assert etf.term == "LTCG" and etf.rate_pct == Decimal("20")
    assert etf.unsupported is True and etf.upper_limit is True

    # A 2015-Scheme SGB is a listed security other than a unit: the 10% cap on the unindexed gain
    # is a valid upper limit when indexation is not applied.
    sgb = classify_disposal(
        kind="sgb",
        scheme_basis="other",
        acq_date=date(2016, 8, 5),
        sell_date=date(2020, 1, 1),
        sell_event_type="SELL",
        lot_event_type="BUY",
        sgb_details=effective_sgb_details("IN0020150085"),
    )
    assert sgb.section == "112" and sgb.rate_pct == Decimal("10")
    assert sgb.unsupported is True and sgb.upper_limit is True
    assert "ltcg_112_pre_2024_indexed" in sgb.rule_ids

    # A later-Scheme SGB gets no indexation (Unverified): listed pays 10%, not listed 20%,
    # and it is not the unsupported indexation case.
    later = classify_disposal(
        kind="sgb",
        scheme_basis="other",
        acq_date=date(2018, 5, 4),
        sell_date=date(2022, 1, 1),
        sell_event_type="SELL",
        lot_event_type="BUY",
        sgb_details=effective_sgb_details(SGB_LATER),
    )
    assert later.section == "112" and later.rate_pct == Decimal("10")
    assert later.unsupported is False and later.upper_limit is False
    assert "ltcg_112_pre_2024_later_sgb_listed" in later.rule_ids
    assert later.not_verified_note and "not verified" in later.not_verified_note.lower()
    later_cert = classify_disposal(
        kind="sgb",
        scheme_basis="other",
        acq_date=date(2018, 5, 4),
        sell_date=date(2022, 1, 1),
        sell_event_type="REDEMPTION",
        lot_event_type="SGB_ISSUE",
        sgb_details=effective_sgb_details(SGB_LATER),
    )
    assert later_cert.section == "112" and later_cert.rate_pct == Decimal("20")
    assert later_cert.unsupported is False
    assert "ltcg_112_pre_2024_later_sgb_unlisted" in later_cert.rule_ids

def test_fy_2017_18_long_term_equity_is_exempt_under_s10_38_through_tax_calc(tmp_path: Path) -> None:
    db = tmp_path / "fy1718.db"
    migrate(db)
    conn = connect_rw(db)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test Person', 1, '2017-01-01')",
            (_SGB_PAN,),
        )
        acc = int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at)"
                " VALUES ('demat', 'TestBroker', 'EQ1', ?, '2017-01-01')",
                (_SGB_PAN,),
            ).lastrowid
        )
        inst = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, name) VALUES ('equity', 'INE111A01011', 'Test Ltd')"
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source)"
            " VALUES (?, '1990-01-01', 'equity_oriented', 'user')",
            (inst,),
        )
        _sgb_event(conn, acc, inst, "BUY", date(2016, 5, 1), "100000.00")
        _sgb_event(conn, acc, inst, "SELL", date(2017, 11, 1), "250000.00")
    rep = realized_gains(load_ledger(conn, as_of=date(2018, 3, 31)), "2017-18", _SGB_PAN)
    conn.close()
    (row,) = rep.rows
    assert (row.term, row.section, row.gain) == ("EXEMPT", "10(38)", Decimal("150000.00"))
    assert rep.exempt_gain == Decimal("150000.00")
    assert rep.estimated_ltcg_112a_tax == Decimal("0.00")
    assert rep.estimated_ltcg_112_tax == Decimal("0.00")

# ----------------------------------------------------------------------------------------------
# Row explanation: rule ids, cost source, assumptions and evidence (#23)
# ----------------------------------------------------------------------------------------------

_trade_seq = count(1)

def _trade(
    conn: sqlite3.Connection,
    acc: int,
    inst: int,
    etype: str,
    d: date,
    qty: str,
    amount: str,
    *,
    detail: str = "{}",
    source_kind: str = "manual",
) -> int:
    return int(
        conn.execute(
            """
            INSERT INTO ledger_events (
                event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees,
                source_kind, dedup_key, detail, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, '0', ?, ?, ?, '2016-01-01')
            """,
            (
                etype,
                acc,
                inst,
                d.isoformat(),
                qty,
                str(Decimal(amount) / Decimal(qty)),
                amount,
                source_kind,
                f"trade-{next(_trade_seq)}",
                detail,
            ),
        ).lastrowid
    )

def _plain_db(tmp_path: Path, name: str = "plain.db") -> tuple[sqlite3.Connection, int]:
    db = tmp_path / name
    migrate(db)
    conn = connect_rw(db)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Test Person', 1, '2016-01-01')",
            (_SGB_PAN,),
        )
        acc = int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at)"
                " VALUES ('demat', 'TestBroker', ?, ?, '2016-01-01')",
                (name, _SGB_PAN),
            ).lastrowid
        )
    return conn, acc

def _equity(conn: sqlite3.Connection, name: str = "Test Ltd", isin: str = "INE111A01011") -> int:
    inst = int(
        conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('equity', ?, ?)", (isin, name)
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source)"
        " VALUES (?, '1990-01-01', 'equity_oriented', 'user')",
        (inst,),
    )
    return inst

def test_realized_row_cost_source_actual_grandfathering_and_nil_bonus(tmp_path: Path) -> None:
    conn, acc = _plain_db(tmp_path)
    with write_tx(conn):
        inst = _equity(conn)
        conn.execute(
            "INSERT INTO nav_2018_01_31 (instrument_id, fmv, source) VALUES (?, '200', 'nse')",
            (inst,),
        )
        _trade(conn, acc, inst, "BUY", date(2016, 5, 1), "100", "10000")
        _trade(conn, acc, inst, "SELL", date(2026, 7, 1), "100", "30000")
    rep = realized_gains(load_ledger(conn, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    (row,) = rep.rows
    assert row.grandfathered is True
    assert row.cost_source == "31-Jan-2018 value"
    assert "grandfathering_112a" in row.rule_ids
    assert row.section_label == "s.198 (s.112A)"
    assert row.rule_evidence == "verified"
    assert row.assumptions
    assert any("31-Jan-2018" in a for a in row.assumptions)
    # The API prints the same rule sentence from the one rule table.
    payload = rules_payload(row.rule_ids, rep.fy)
    assert {p["id"] for p in payload} == set(row.rule_ids)
    assert all(p["sentence"] for p in payload)

    # A bonus lot's cost source is nil.
    conn2, acc2 = _plain_db(tmp_path, "bonus.db")
    with write_tx(conn2):
        inst2 = _equity(conn2)
        _trade(conn2, acc2, inst2, "BUY", date(2020, 1, 1), "100", "10000")
        conn2.execute(
            """
            INSERT INTO corporate_actions (
                instrument_id, action_kind, ex_date, ratio_num, ratio_den, source, created_at
            ) VALUES (?, 'BONUS', '2021-01-01', '1', '1', 'test', '2026-01-01')
            """,
            (inst2,),
        )
        _trade(conn2, acc2, inst2, "SELL", date(2026, 7, 1), "200", "30000")
    rep2 = realized_gains(load_ledger(conn2, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    conn.close()
    conn2.close()
    assert len(rep2.rows) == 2
    by_source = {r.cost_source: r for r in rep2.rows}
    assert "actual" in by_source and "nil" in by_source
    assert by_source["nil"].cost_of_acquisition == Decimal("0.00")
    assert any("nil cost" in a for a in by_source["nil"].assumptions)

def test_realized_row_cost_source_user_entered_and_unknown(tmp_path: Path) -> None:
    conn, acc = _plain_db(tmp_path, "opening.db")
    with write_tx(conn):
        inst = _equity(conn)
        opening = _trade(
            conn,
            acc,
            inst,
            "OPENING_LOT",
            date(2020, 5, 1),
            "10",
            "0",
            detail='{"demat_opening_balance": true, "cost_known": false, "acquired_known": false}',
        )
        _trade(conn, acc, inst, "SELL", date(2026, 7, 1), "10", "15000")
    rep = realized_gains(load_ledger(conn, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    assert rep.rows == [] and len(rep.incomplete_rows) == 1
    assert rep.incomplete_rows[0].cost_source == "unknown"
    assert rep.incomplete_rows[0].assumptions

    # Entering the cost and date marks the row's cost source user-entered.
    edit_event(
        conn,
        opening,
        amount="6000",
        cost_known=True,
        acquired_on="2020-04-01",
    )
    rep2 = realized_gains(load_ledger(conn, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    conn.close()
    (row,) = rep2.rows
    assert row.cost_source == "user-entered"
    assert any("entered by you" in a.lower() for a in row.assumptions)

def test_unsupported_pre_2024_indexation_marks_row_quality_and_leaves_out(tmp_path: Path) -> None:
    conn, acc = _plain_db(tmp_path, "indexation.db")
    with write_tx(conn):
        fund = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, name) VALUES ('mutual_fund', 'INF111A01012', 'Gold Fund')"
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source)"
            " VALUES (?, '1990-01-01', 'other', 'user')",
            (fund,),
        )
        _trade(conn, acc, fund, "BUY", date(2018, 1, 1), "10", "100000")
        _trade(conn, acc, fund, "SELL", date(2022, 6, 1), "10", "200000")
    ledger = load_ledger(conn, as_of=date(2023, 3, 31))
    rep = realized_gains(ledger, "2022-23", _SGB_PAN)
    conn.close()
    (row,) = rep.rows
    assert row.unsupported is True and row.upper_limit is True
    assert row.unsupported_note and "Unsupported" in row.unsupported_note
    assert row.rule_ids and "ltcg_112_pre_2024_indexed" in row.rule_ids
    assert row.rule_evidence == "verified"
    assert any("Indexation" in t for t in rep.estimate_leaves_out)
    # The shared quality model carries the unsupported reason, not a second warning list.
    from chavanni.core.ledger.quality import realized_row_quality

    q = realized_row_quality(ledger, row)
    assert TAX_RULE_UNSUPPORTED in q.codes
    assert q.state == "estimated"
def test_income_fy_2026_27_uses_2025_act_section_numbers_and_tax_labels_do_too() -> None:
    labels = fy_tax_labels("2026-27")
    assert "196" in labels.stcg_111a_label and "111A" in labels.stcg_111a_label
    assert "198" in labels.ltcg_112a_label and "112A" in labels.ltcg_112a_label
    assert "197" in labels.ltcg_112_label and "112" in labels.ltcg_112_label
    assert "76" in labels.debt_50aa_label and "50AA" in labels.debt_50aa_label
    # Pre-2026-27 labels stay on the 1961 Act.
    old = fy_tax_labels("2025-26")
    assert "111A" in old.stcg_111a_label and "196" not in old.stcg_111a_label

def test_maturity_unknown_incomplete_row_exposes_rule_and_assumptions(tmp_path: Path) -> None:
    conn, acc = _sgb_db(tmp_path)
    with write_tx(conn):
        inst = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, name) VALUES ('sgb', 'IN0020999999', 'Unknown SGB')"
            ).lastrowid
        )
        _sgb_event(conn, acc, inst, "SGB_ISSUE", date(2018, 5, 4), "40000.00")
        _sgb_event(conn, acc, inst, "REDEMPTION", date(2026, 6, 1), "60000.00")
    rep = realized_gains(load_ledger(conn, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    conn.close()
    (row,) = rep.incomplete_rows
    assert row.rule_ids == ("sgb_exempt_issue_to_maturity",)
    assert row.rule_evidence == "verified"
    assert row.cost_source == "actual"
    assert row.assumptions
    assert row.section_label is None
def test_holding_rule_matches_the_calculation_and_is_in_force_for_every_asset_and_date() -> None:
    # (name, kind, basis, sale dates, expected holding rule by date, expected months by rule)
    cases = [
        (
            "equity-share",
            "equity",
            "equity_oriented",
            [date(2017, 5, 1), date(2024, 7, 22), date(2024, 7, 23), date(2026, 5, 1)],
            lambda d, acq: "holding_12m",
            {"holding_12m": 12},
        ),
        (
            "equity-fund",
            "mutual_fund",
            "equity_oriented",
            [date(2017, 5, 1), date(2024, 7, 22), date(2024, 7, 23), date(2026, 5, 1)],
            lambda d, acq: "holding_12m",
            {"holding_12m": 12},
        ),
        (
            "equity-etf",
            "etf",
            "equity_oriented",
            [date(2017, 5, 1), date(2024, 7, 22), date(2024, 7, 23), date(2026, 5, 1)],
            lambda d, acq: "holding_12m",
            {"holding_12m": 12},
        ),
        (
            "listed-gold-etf",
            "etf",
            "other",
            [date(2017, 5, 1), date(2024, 7, 22), date(2024, 7, 23), date(2026, 5, 1)],
            lambda d, acq: (
                "holding_listed_unit_pre_2024"
                if d < date(2024, 7, 23)
                else (
                    "holding_listed_unit_from_2024"
                    if d > add_months(acq, 12) and d <= add_months(acq, 24)
                    else "holding_listed_unit_same_result"
                )
            ),
            {
                "holding_listed_unit_pre_2024": 36,
                "holding_listed_unit_from_2024": 12,
                "holding_listed_unit_same_result": 12,
            },
        ),
        (
            "unlisted-gold-fund",
            "mutual_fund",
            "other",
            [date(2017, 5, 1), date(2024, 7, 22), date(2024, 7, 23), date(2026, 5, 1)],
            lambda d, acq: (
                "holding_unlisted_from_2024" if d >= date(2024, 7, 23) else "holding_unlisted_pre_2024"
            ),
            {"holding_unlisted_pre_2024": 36, "holding_unlisted_from_2024": 24},
        ),
    ]
    for name, kind, basis, sells, expected_rule, months_by_rule in cases:
        for sell in sells:
            for acq in (date(sell.year - 4, sell.month, min(sell.day, 28)), date(sell.year, max(1, sell.month - 1), min(sell.day, 28))):
                if acq >= sell:
                    continue
                d = classify_disposal(
                    kind=kind,
                    scheme_basis=basis,
                    acq_date=acq,
                    sell_date=sell,
                    sell_event_type="SELL",
                    lot_event_type="BUY",
                )
                expected = expected_rule(sell, acq)
                assert expected in d.rule_ids, (name, sell, acq, d.rule_ids)
                for rid in d.rule_ids:
                    rule = TAX_RULES[rid]
                    if rule.from_date is not None:
                        assert rule.from_date <= sell, (name, sell, rid, rule.from_date)
                    if rule.to_date is not None:
                        assert sell <= rule.to_date, (name, sell, rid, rule.to_date)
                if expected in months_by_rule:
                    assert f"{months_by_rule[expected]} months" in TAX_RULES[expected].sentence

    # s.50AA rows have no holding-period rule, whatever the sale date.
    for sell in (date(2023, 12, 5), date(2024, 7, 22), date(2024, 7, 23), date(2026, 5, 1)):
        d = classify_disposal(
            kind="mutual_fund",
            scheme_basis="specified_mf",
            acq_date=date(2023, 4, 3),
            sell_date=sell,
            sell_event_type="SELL",
            lot_event_type="BUY",
        )
        assert d.section == "50AA"
        assert not any(rid.startswith("holding_") for rid in d.rule_ids), d.rule_ids

def test_only_series_2015_i_is_the_2015_scheme() -> None:
    for isin, expected in [
        ("IN0020150085", "EXEMPT"),  # 2015-I
        ("IN0020150101", "TAXABLE"),  # 2016-I / Scheme 2016
        ("IN0020150119", "TAXABLE"),  # 2016-II
    ]:
        details = effective_sgb_details(isin)
        d = classify_disposal(
            kind="sgb",
            scheme_basis="other",
            acq_date=details.issue_date,
            sell_date=details.maturity_date,
            sell_event_type="REDEMPTION",
            lot_event_type="SGB_ISSUE",
            sgb_details=details,
        )
        if expected == "EXEMPT":
            assert (d.term, d.section) == ("EXEMPT", "EXEMPT")
        else:
            assert d.term != "EXEMPT", (isin, d)
            assert d.rule_evidence == "unverified" if hasattr(d, "rule_evidence") else True

def test_sgb_loss_on_unverified_redemption_is_not_set_off_and_does_not_lower_tax(tmp_path: Path) -> None:
    conn, acc = _plain_db(tmp_path, "sgb-loss.db")
    with write_tx(conn):
        # 111A gain: tax 1,00,000 @ 20% = 20,000.
        eq = _equity(conn)
        _trade(conn, acc, eq, "BUY", date(2025, 1, 1), "100", "100000")
        _trade(conn, acc, eq, "SELL", date(2025, 5, 1), "100", "200000")
        # Later series SGB redemption at a loss in FY 2026-27.
        sgb = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, name) VALUES ('sgb', 'IN0020200195', 'SGB 2020-21 VI')"
            ).lastrowid
        )
        _trade(conn, acc, sgb, "SGB_ISSUE", date(2020, 9, 8), "100", "500000")
        _trade(conn, acc, sgb, "REDEMPTION", date(2025, 9, 8), "100", "400000")
    rep = realized_gains(load_ledger(conn, as_of=date(2026, 3, 31)), "2025-26", _SGB_PAN)
    conn.close()
    by_inst = {r.instrument_id: r for r in rep.rows}
    sgb_row = by_inst[sgb]
    assert sgb_row.gain == Decimal("-100000.00")
    assert getattr(sgb_row, "loss_not_set_off", False) is True
    assert sgb_row.rule_note and "not set off" in sgb_row.rule_note.lower()
    assert "sgb_loss_not_set_off" in " ".join(sgb_row.rule_ids)
    assert rep.estimated_stcg_111a_tax == Decimal("20000.00")
    # The loss is not in the slab / capital-gains totals either.
    assert rep.stcg_slab_gain == Decimal("0.00")
    assert rep.ltcg_112_gain == Decimal("0.00")

def test_evidence_level_of_a_row_is_lowest_rule_level() -> None:
    # Gold ETF listed non-equity unit after 23 Jul 2024: Supported holding period.
    gold = classify_disposal(
        kind="etf",
        scheme_basis="other",
        acq_date=date(2025, 4, 3),
        sell_date=date(2026, 6, 23),
        sell_event_type="SELL",
        lot_event_type="BUY",
    )
    assert "holding_listed_unit_from_2024" in gold.rule_ids
    assert TAX_RULES["holding_listed_unit_from_2024"].evidence == "supported"
    from chavanni.core.tax.rules import rule_evidence_for

    assert rule_evidence_for(gold.rule_ids) == "supported"

    # Bonus stripping row: unverified.
    assert TAX_RULES["bonus_stripping"].evidence == "unverified"

    # FY 2017-18 loss bar: supported.
    assert TAX_RULES["ltcg_112a_fy2017_18_loss_bar"].evidence == "supported"

    # Taxable gold-bond rows: unverified.
    later = effective_sgb_details("IN0020200195")
    sgb = classify_disposal(
        kind="sgb",
        scheme_basis="other",
        acq_date=later.issue_date,
        sell_date=date(2026, 6, 20),
        sell_event_type="REDEMPTION",
        lot_event_type="SGB_ISSUE",
        sgb_details=later,
    )
    assert sgb.section == "50AA"
    assert rule_evidence_for(sgb.rule_ids) == "unverified"
    assert "holding_sgb_not_listed" in sgb.rule_ids

def test_sgb_missing_issue_date_is_incomplete_even_with_maturity_entered(tmp_path: Path) -> None:
    conn, acc = _sgb_db(tmp_path)
    with write_tx(conn):
        inst = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, name, metadata) VALUES ('sgb', 'IN0020999999', 'Unknown SGB', ?)",
                ('{"maturity_date": "2026-05-04"}',),
            ).lastrowid
        )
        _sgb_event(conn, acc, inst, "SGB_ISSUE", date(2022, 5, 4), "40000.00")
        _sgb_event(conn, acc, inst, "REDEMPTION", date(2026, 5, 4), "130000.00")
    rep = realized_gains(load_ledger(conn, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    conn.close()
    assert rep.rows == []
    assert len(rep.incomplete_rows) == 1
    assert SGB_MATURITY_UNKNOWN in rep.incomplete_rows[0].reasons
    assert rep.excluded_sales_count == 1 and not rep.totals_complete

def test_sale_before_fy_2017_18_is_not_verified_and_not_exempt(tmp_path: Path) -> None:
    conn, acc = _plain_db(tmp_path, "pre2017.db")
    with write_tx(conn):
        eq = _equity(conn)
        _trade(conn, acc, eq, "BUY", date(2013, 6, 3), "100", "100000")
        _trade(conn, acc, eq, "SELL", date(2016, 2, 2), "100", "250000")
    rep = realized_gains(load_ledger(conn, as_of=date(2017, 3, 31)), "2015-16", _SGB_PAN)
    conn.close()
    (row,) = rep.rows
    assert row.term != "EXEMPT"
    assert row.section == "112A"
    assert row.rule_ids == ("before_fy2017_18_unchecked",)
    assert row.rule_evidence == "unverified"
    assert row.rule_note and "no checked tax rules" in row.rule_note.lower()
    # Main's estimate: 10% above the old ₹1,00,000 exemption.
    assert rep.estimated_ltcg_112a_tax == Decimal("5000.00")

def test_leaves_out_has_no_cess_rate_and_only_shows_2018_bar_when_it_applies(tmp_path: Path) -> None:
    texts = estimate_leaves_out(["cess", "s10_38_loss_bar"])
    assert "%" not in texts[0]
    assert "does not apply" not in texts[1].lower()
    # No 2018 loss in a normal year: no bar entry.
    conn, acc = _plain_db(tmp_path, "leaves.db")
    with write_tx(conn):
        eq = _equity(conn)
        _trade(conn, acc, eq, "BUY", date(2024, 1, 1), "100", "100000")
        _trade(conn, acc, eq, "SELL", date(2026, 7, 1), "100", "300000")
    rep = realized_gains(load_ledger(conn, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    conn.close()
    assert not any("2018" in t for t in rep.estimate_leaves_out)

def test_cost_source_bonus_stripping_unknown_date_only_and_amount_edit(tmp_path: Path) -> None:
    # Bonus lot carrying a stripped loss: own source, not nil.
    conn, acc = _plain_db(tmp_path, "bonus-source.db")
    with write_tx(conn):
        inst = _equity(conn)
        _trade(conn, acc, inst, "BUY", date(2025, 5, 10), "100", "20000")
        conn.execute(
            """
            INSERT INTO corporate_actions (
                instrument_id, action_kind, ex_date, record_date, ratio_num, ratio_den, source, created_at
            ) VALUES (?, 'BONUS', '2025-06-01', '2025-06-01', '1', '1', 'test', '2026-01-01')
            """,
            (inst,),
        )
        _trade(conn, acc, inst, "SELL", date(2025, 7, 1), "100", "10000")  # stripped loss 10,000
        _trade(conn, acc, inst, "SELL", date(2026, 7, 1), "100", "50000")  # bonus lot sale
    rep = realized_gains(load_ledger(conn, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    conn.close()
    (row,) = rep.rows
    assert row.cost_of_acquisition == Decimal("10000.00")
    assert row.cost_source == "Loss moved to the bonus units under the bonus-stripping rule"
    assert all("nil cost" not in a.lower() for a in row.assumptions)

    # Date-only edit leaves the cost source actual; an amount edit without cost_known marks it user-entered.
    conn2, acc2 = _plain_db(tmp_path, "edit-source.db")
    with write_tx(conn2):
        inst2 = _equity(conn2)
        open_id = _trade(
            conn2,
            acc2,
            inst2,
            "OPENING_LOT",
            date(2020, 5, 1),
            "10",
            "5000",
            detail='{"demat_opening_balance": true, "cost_known": true, "acquired_known": false}',
        )
        _trade(conn2, acc2, inst2, "SELL", date(2026, 7, 1), "10", "15000")
    edit_event(conn2, open_id, acquired_on="2020-04-01", amount="5000", cost_known=True)
    rep2 = realized_gains(load_ledger(conn2, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    assert rep2.rows[0].cost_source == "actual"

    # Amount changed without cost_known.
    edit_event(conn2, rep2.rows[0].lot_id, amount="6000")
    rep3 = realized_gains(load_ledger(conn2, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    conn2.close()
    assert rep3.rows[0].cost_source == "user-entered"

def test_grandfathering_says_when_sale_value_is_lower_than_31_jan_value(tmp_path: Path) -> None:
    conn, acc = _plain_db(tmp_path, "cap.db")
    with write_tx(conn):
        inst = _equity(conn)
        conn.execute(
            "INSERT INTO nav_2018_01_31 (instrument_id, fmv, source) VALUES (?, '300', 'nse')", (inst,)
        )
        _trade(conn, acc, inst, "BUY", date(2016, 5, 1), "100", "10000")
        _trade(conn, acc, inst, "SELL", date(2026, 7, 1), "100", "20000")  # fmv 30000, sale 20000
    rep = realized_gains(load_ledger(conn, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    conn.close()
    (row,) = rep.rows
    assert row.grandfathered is True
    assert row.cost_of_acquisition == Decimal("20000.00")
    assert row.cost_source == "31-Jan-2018 value"
    assert any("sale value" in a.lower() and "lower" in a.lower() for a in row.assumptions)

def test_custom_interest_has_a_rule_level_and_ppf_levels_agree(tmp_path: Path) -> None:
    conn, acc = _plain_db(tmp_path, "income-rule.db")
    with write_tx(conn):
        custom = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, name) VALUES ('custom', NULL, 'Custom Asset')"
            ).lastrowid
        )
        ppf = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, name) VALUES ('ppf', NULL, 'PPF')"
            ).lastrowid
        )
        _trade(conn, acc, custom, "INTEREST", date(2026, 6, 1), "1", "1000")
        _trade(conn, acc, ppf, "INTEREST", date(2026, 6, 1), "1", "2000")
    rep = compute_income(load_ledger(conn, as_of=date(2026, 12, 1)), "2026-27", pan=_SGB_PAN)
    conn.close()
    by_inst = {e.instrument_id: e for e in rep.events}
    c = by_inst[custom]
    assert c.rule_ids and c.rule_evidence == "unverified"
    assert c.rule_status == "not_verified"
    p = by_inst[ppf]
    assert p.rule_ids and p.rule_evidence == "supported"
    assert p.rule_status == "supported"

def test_epf_interest_before_april_2021_lists_only_rules_in_force(tmp_path: Path) -> None:
    conn, acc = _plain_db(tmp_path, "epf-old.db")
    with write_tx(conn):
        epf = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, name) VALUES ('epf', NULL, 'EPF')"
            ).lastrowid
        )
        _trade(conn, acc, epf, "INTEREST", date(2020, 3, 31), "1", "60000")
    rep = compute_income(load_ledger(conn, as_of=date(2020, 6, 1)), "2019-20", pan=_SGB_PAN)
    conn.close()
    (event,) = rep.events
    assert event.rule_ids == ("epf_interest_pre_2021_exempt",)
    assert event.rule_evidence == "verified"

def test_guessed_loss_and_incomplete_indexation_are_marked_unsupported(tmp_path: Path) -> None:
    # Guessed fund loss sold Dec 2023: section 112 pre-2024 indexation is unsupported.
    conn, acc = _plain_db(tmp_path, "guessed-loss.db")
    with write_tx(conn):
        fund = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, name) VALUES ('mutual_fund', 'INF111A01098', 'Mystery Fund')"
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source)"
            " VALUES (?, '1990-01-01', 'specified_mf', 'guess')",
            (fund,),
        )
        _trade(conn, acc, fund, "BUY", date(2019, 1, 1), "10", "100000")
        _trade(conn, acc, fund, "SELL", date(2023, 12, 1), "10", "50000")
    ledger = load_ledger(conn, as_of=date(2024, 3, 31))
    rep = realized_gains(ledger, "2023-24", _SGB_PAN)
    assert len(rep.rows) == 1
    assert rep.rows[0].unsupported is True
    from chavanni.core.ledger.quality import realized_row_quality

    assert TAX_RULE_UNSUPPORTED in realized_row_quality(ledger, rep.rows[0]).codes
    conn.close()

    # Incomplete pre-July-2024 debt-fund sale with an unknown cost keeps the unsupported mark.
    conn2, acc2 = _plain_db(tmp_path, "incomplete-index.db")
    with write_tx(conn2):
        fund2 = int(
            conn2.execute(
                "INSERT INTO instruments (kind, isin, name) VALUES ('mutual_fund', 'INF111A01097', 'Debt Fund')"
            ).lastrowid
        )
        conn2.execute(
            "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source)"
            " VALUES (?, '1990-01-01', 'other', 'user')",
            (fund2,),
        )
        _trade(
            conn2,
            acc2,
            fund2,
            "OPENING_LOT",
            date(2019, 1, 1),
            "10",
            "0",
            detail='{"demat_opening_balance": true, "cost_known": false, "acquired_known": true}',
        )
        _trade(conn2, acc2, fund2, "SELL", date(2023, 12, 1), "10", "50000")
    rep2 = realized_gains(load_ledger(conn2, as_of=date(2024, 3, 31)), "2023-24", _SGB_PAN)
    conn2.close()
    (ir,) = rep2.incomplete_rows
    assert ir.unsupported is True
    from chavanni.core.ledger.quality import incomplete_row_quality

    assert TAX_RULE_UNSUPPORTED in incomplete_row_quality(ir).codes

def test_both_cost_and_sgb_maturity_unknown_ask_for_both(tmp_path: Path) -> None:
    conn, acc = _sgb_db(tmp_path)
    with write_tx(conn):
        inst = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, name) VALUES ('sgb', 'IN0020999998', 'Unknown SGB 2')"
            ).lastrowid
        )
        _trade(
            conn,
            acc,
            inst,
            "SGB_ISSUE",
            date(2018, 5, 4),
            "1",
            "0",
            detail='{"cost_known": false, "acquired_known": true}',
        )
        _sgb_event(conn, acc, inst, "REDEMPTION", date(2026, 6, 1), "60000.00")
    rep = realized_gains(load_ledger(conn, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    conn.close()
    (ir,) = rep.incomplete_rows
    assert {"cost_unknown", "sgb_maturity_unknown"} <= set(ir.reasons)
    assert ir.status == "needs_sgb_details_and_cost"
    assert "maturity date" in (ir.note or "").lower() or "issue" in (ir.note or "").lower()

def test_no_nested_brackets_in_section_labels_and_notes() -> None:
    import re

    labels = fy_tax_labels("2026-27")
    for value in (
        labels.stcg_111a_label,
        labels.ltcg_112a_label,
        labels.ltcg_112_label,
        labels.debt_50aa_label,
    ):
        assert not re.search(r"\([^()]*\([^()]*\)", value), value
    from chavanni.core.tax.gains import loss_set_off_note

    assert not re.search(r"\([^()]*\([^()]*\)", loss_set_off_note("2026-27"))

def test_cost_source_survives_split_and_partial_sales(tmp_path: Path) -> None:
    # User-entered opening lot, split, then sold in two partial sales.
    conn, acc = _plain_db(tmp_path, "split-source.db")
    with write_tx(conn):
        inst = _equity(conn)
        open_id = _trade(
            conn,
            acc,
            inst,
            "OPENING_LOT",
            date(2020, 5, 1),
            "10",
            "5000",
            detail='{"demat_opening_balance": true, "cost_known": true, "acquired_known": false}',
        )
        _trade(conn, acc, inst, "SELL", date(2026, 7, 1), "4", "6000")
        _trade(conn, acc, inst, "SELL", date(2026, 7, 2), "6", "9000")
    edit_event(conn, open_id, acquired_on="2020-04-01", amount="6000", cost_known=True)
    with write_tx(conn):
        conn.execute(
            """
            INSERT INTO corporate_actions (
                instrument_id, action_kind, ex_date, ratio_num, ratio_den, source, created_at
            ) VALUES (?, 'SPLIT', '2024-01-01', '2', '1', 'test', '2026-01-01')
            """,
            (inst,),
        )
    # A split rescales the 10 units to 20; the second sale needs 6 units still held (10 -> 4 after first).
    rep = realized_gains(load_ledger(conn, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    conn.close()
    assert len(rep.rows) >= 1
    assert all(r.cost_source == "user-entered" for r in rep.rows)

    # A partial sale of bonus units carrying a stripped loss keeps the bonus-stripping source.
    conn2, acc2 = _plain_db(tmp_path, "bonus-partial.db")
    with write_tx(conn2):
        inst2 = _equity(conn2)
        _trade(conn2, acc2, inst2, "BUY", date(2025, 5, 10), "100", "20000")
        conn2.execute(
            """
            INSERT INTO corporate_actions (
                instrument_id, action_kind, ex_date, record_date, ratio_num, ratio_den, source, created_at
            ) VALUES (?, 'BONUS', '2025-06-01', '2025-06-01', '1', '1', 'test', '2026-01-01')
            """,
            (inst2,),
        )
        _trade(conn2, acc2, inst2, "SELL", date(2025, 7, 1), "100", "10000")
        _trade(conn2, acc2, inst2, "SELL", date(2026, 7, 1), "50", "30000")
    rep2 = realized_gains(load_ledger(conn2, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    conn2.close()
    (row,) = rep2.rows
    assert row.cost_of_acquisition == Decimal("5000.00")
    assert row.cost_source == "Loss moved to the bonus units under the bonus-stripping rule"

def test_opening_balance_sgb_at_maturity_says_first_subscriber_is_not_known(tmp_path: Path) -> None:
    conn, acc = _sgb_db(tmp_path)
    details = effective_sgb_details("IN0020230093")  # 2023-24 Series II, maturity 2031-09-20
    with write_tx(conn):
        inst = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, name) VALUES ('sgb', 'IN0020230093', 'SGB 2023-24 II')"
            ).lastrowid
        )
        _trade(conn, acc, inst, "OPENING_LOT", date(2024, 1, 1), "1", "6000")
        _trade(conn, acc, inst, "REDEMPTION", details.maturity_date, "1", "9000")
    rep = realized_gains(load_ledger(conn, as_of=date(2032, 3, 31)), "2031-32", _SGB_PAN)
    conn.close()
    (row,) = rep.rows
    assert row.term != "EXEMPT"
    assert "sgb_taxable_post_2026" in row.rule_ids
    text = " ".join(row.assumptions) + " " + " ".join(
        p["sentence"] for p in rules_payload(row.rule_ids, rep.fy)
    )
    assert "first subscriber is not known" in text.lower() or "who first subscribed" in text.lower()

def test_ppf_csv_rule_status_and_evidence_agree(tmp_path: Path) -> None:
    conn, acc = _plain_db(tmp_path, "ppf-levels.db")
    with write_tx(conn):
        ppf = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, name) VALUES ('ppf', NULL, 'PPF')"
            ).lastrowid
        )
        _trade(conn, acc, ppf, "INTEREST", date(2026, 6, 1), "1", "2000")
    rep = compute_income(load_ledger(conn, as_of=date(2026, 12, 1)), "2026-27", pan=_SGB_PAN)
    conn.close()
    (row,) = list(csv.DictReader(io.StringIO(export_income_csv(rep))))
    assert row["Rule Status"] == "supported"
    assert row["Rule Evidence"] == "supported"

def test_explain_table_all_asset_classes_dates_exchange_and_rule_dates_in_force() -> None:
    """Issue #23 fix round: every rule cited is in force, its level matches, and months match."""
    levels = {
        "verified": {"verified", "supported", "unverified"},
        "supported": {"supported", "unverified"},
        "unverified": {"unverified"},
    }
    classes = [
        ("equity-share", "equity", "equity_oriented", "BUY", "SELL", None),
        ("equity-fund", "mutual_fund", "equity_oriented", "BUY", "SELL", None),
        ("equity-etf", "etf", "equity_oriented", "BUY", "SELL", None),
        ("gold-etf", "etf", "other", "BUY", "SELL", None),
        ("gold-fund", "mutual_fund", "other", "BUY", "SELL", None),
        ("specified-fund", "mutual_fund", "specified_mf", "BUY", "SELL", None),
        ("sgb-sale", "sgb", "other", "BUY", "BUY", "IN0020150085"),
        ("sgb-later-redemption", "sgb", "other", "SGB_ISSUE", "REDEMPTION", "IN0020200195"),
        ("sgb-2015-redemption", "sgb", "other", "SGB_ISSUE", "REDEMPTION", "IN0020150085"),
    ]
    dates = [
        date(2016, 6, 1),
        date(2017, 4, 1),
        date(2018, 2, 1),
        date(2018, 4, 1),
        date(2023, 4, 2),
        date(2024, 7, 22),
        date(2024, 7, 23),
        date(2026, 3, 31),
        date(2026, 4, 1),
    ]
    for name, kind, basis, lot, ev_type, isin in classes:
        for sell in dates:
            if kind == "sgb" and ev_type == "REDEMPTION":
                det = effective_sgb_details(isin)
                if det is None:
                    continue
                # Redemption dates only exist after the issue date; use matching acquisition dates.
                acqs = [det.issue_date]
                if det.issue_date >= sell:
                    continue
            else:
                det = effective_sgb_details(isin) if isin else None
                acqs = [sell - timedelta(days=400), sell - timedelta(days=30)]
            for acq in acqs:
                if acq >= sell:
                    continue
                d = classify_disposal(
                    kind=kind,
                    scheme_basis=basis,
                    acq_date=acq,
                    sell_date=sell,
                    sell_event_type=ev_type,
                    lot_event_type=lot,
                    sgb_details=det,
                )
                assert d.rule_ids, (name, sell, acq)
                for rid in d.rule_ids:
                    rule = TAX_RULES[rid]
                    if rule.from_date is not None:
                        assert rule.from_date <= sell, (name, sell, rid, rule.from_date)
                    if rule.to_date is not None:
                        assert sell <= rule.to_date, (name, sell, rid, rule.to_date)
                    assert d.rule_evidence in levels[rule.evidence], (
                        name,
                        sell,
                        rid,
                        d.rule_evidence,
                        rule.evidence,
                    )
                if sell < date(2017, 4, 1):
                    assert d.rule_ids == ("before_fy2017_18_unchecked",)
                    assert d.rule_evidence == "unverified"
                    assert d.term != "EXEMPT" or kind == "sgb"
                # s.50AA rows for a specified fund carry no holding-period rule.
                if basis == "specified_mf" and kind == "mutual_fund" and acq >= date(2023, 4, 1):
                    assert d.section == "50AA"
                    assert not any(rid.startswith("holding_") for rid in d.rule_ids)
                # Every taxable SGB row is unverified (listed / certificate reading is not settled).
                if kind == "sgb" and d.term != "EXEMPT":
                    assert d.rule_evidence == "unverified", (name, sell, d.rule_ids)
                # Listed non-equity units after 23 Jul 2024: the Supported 12-month reading is
                # cited only when 12-24 months; up to 12 or over 24 months the general 24-month
                # rule is cited and the result is Verified.
                if name == "gold-etf" and sell >= date(2024, 7, 23):
                    over_12 = sell > add_months(acq, 12)
                    over_24 = sell > add_months(acq, 24)
                    if over_12 and not over_24:
                        assert "holding_listed_unit_from_2024" in d.rule_ids
                        assert d.rule_evidence == "supported"
                    else:
                        assert "holding_listed_unit_same_result" in d.rule_ids
                        assert d.rule_evidence == "verified"

@pytest.mark.parametrize("sell", [date(2017, 4, 3), date(2017, 11, 1), date(2018, 1, 31), date(2018, 3, 28)])
def test_long_term_equity_loss_in_fy_2017_18_is_never_set_off(tmp_path: Path, sell: date) -> None:
    """The gains were exempt under s.10(38), so a loss in any month of the year sets off nothing."""
    conn, acc = _plain_db(tmp_path, "bar.db")
    with write_tx(conn):
        loser = _equity(conn)
        fund = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, name) VALUES ('mutual_fund', 'INF111A01012', 'Gold Fund')"
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO scheme_classification (instrument_id, effective_from, basis, source)"
            " VALUES (?, '1990-01-01', 'other', 'user')",
            (fund,),
        )
        _trade(conn, acc, loser, "BUY", date(2015, 1, 5), "100", "100000")
        _trade(conn, acc, loser, "SELL", sell, "100", "40000")
        _trade(conn, acc, fund, "BUY", date(2013, 1, 5), "10", "100000")
        _trade(conn, acc, fund, "SELL", date(2017, 12, 1), "10", "200000")
    rep = realized_gains(load_ledger(conn, as_of=date(2018, 3, 31)), "2017-18", _SGB_PAN)
    conn.close()
    row = next(r for r in rep.rows if r.gain < 0)
    assert (row.section, row.term, row.loss_not_set_off) == ("10(38)", "EXEMPT", True)
    assert "ltcg_112a_fy2017_18_loss_bar" in row.rule_ids
    # 20% of the whole 1,00,000 gain: the 60,000 loss reduces nothing.
    assert rep.estimated_ltcg_112_tax == Decimal("20000.00")
    assert any("31 March 2018" in text for text in rep.estimate_leaves_out)

def test_gold_bond_issue_entry_long_after_the_issue_date_is_not_an_original_subscription() -> None:
    details = effective_sgb_details(SGB_LATER)
    maturity = details.maturity_date
    # An allotment shown a few days late is still the original subscription.
    near = _sgb_classify(
        isin=SGB_LATER, acq=details.issue_date + timedelta(days=7), sell=maturity, lot="SGB_ISSUE"
    )
    assert near.term == "EXEMPT"
    for late_by in (8, 365, 2000):
        late = _sgb_classify(
            isin=SGB_LATER,
            acq=details.issue_date + timedelta(days=late_by),
            sell=maturity,
            lot="SGB_ISSUE",
        )
        assert late.term != "EXEMPT", late_by
        assert "sgb_taxable_post_2026" in late.rule_ids

@pytest.mark.parametrize(
    ("isin", "currency", "rule"),
    [
        ("INE111A01011", "INR", "dividend_taxable_from_2020"),
        ("US0000000001", "USD", "dividend_foreign_taxable"),
        (None, "INR", "dividend_payer_unknown_from_2020"),
    ],
)
def test_dividend_after_april_2020_cites_the_rule_for_its_payer(
    tmp_path: Path, isin: str | None, currency: str, rule: str
) -> None:
    conn, acc = _plain_db(tmp_path, "payer.db")
    with write_tx(conn):
        inst = int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, name, currency) VALUES ('equity', ?, 'Payer', ?)",
                (isin, currency),
            ).lastrowid
        )
        _trade(conn, acc, inst, "DIVIDEND", date(2026, 6, 1), "1", "1000")
    rep = compute_income(load_ledger(conn, as_of=date(2026, 12, 1)), "2026-27", pan=_SGB_PAN)
    conn.close()
    (ev,) = rep.events
    assert ev.rule_ids == (rule,)
    assert ev.taxable_amount == Decimal("1000.00")
    assert rep.not_verified is False

def test_dual_listed_2018_value_makes_the_row_unverified_and_names_the_rule(tmp_path: Path) -> None:
    conn, acc = _plain_db(tmp_path, "dual.db")
    with write_tx(conn):
        inst = _equity(conn, isin="INE002A01018")  # listed on both NSE and BSE
        _trade(conn, acc, inst, "BUY", date(2016, 5, 2), "10", "1000")
        _trade(conn, acc, inst, "SELL", date(2026, 7, 1), "10", "30000")
    rep = realized_gains(load_ledger(conn, as_of=date(2026, 12, 1)), "2026-27", _SGB_PAN)
    conn.close()
    (row,) = rep.rows
    assert row.grandfathered is True and row.fmv_2018_source == "nse_bse_low"
    assert "grandfathering_112a_dual_listing" in row.rule_ids
    assert row.rule_evidence == "unverified"

def test_loss_order_note_names_each_bucket_once() -> None:
    note = loss_set_off_note("2025-26")
    assert note.count("equity LTCG") == 1
    assert "equity LTCG s.112A, then lower rates" in note

def test_listed_unit_same_result_rule_does_not_talk_about_unlisted_units() -> None:
    rule = TAX_RULES["holding_listed_unit_same_result"]
    assert "Unlisted" not in rule.sentence
    assert "12 months or less" in rule.sentence
    assert "more than 24 months" in rule.sentence
