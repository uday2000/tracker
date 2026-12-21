"""The agreed tax examples run through the app (issue #28).

Each file in `tests/fixtures/tax_cases/` was worked out twice from `docs/tax-rules.md`,
independently of the engine.  This module loads each one into an empty database using the app's own
entry paths (manual rows, corporate actions, classification, 31-Jan-2018 value and SGB details),
runs the normal gains/income reports, and compares every row, total, evidence level and unknown
value with the agreed answer.  All people, PANs, accounts and instruments are made up.
"""

from __future__ import annotations

import asyncio
import csv
import inspect
import io
import json
import re
import sqlite3
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pytest

from chavanni.core import clock
from chavanni.core.analytics.income import compute_income
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.accounts import resolve_manual_account
from chavanni.core.ledger import corporate_actions as corp_actions
from chavanni.core.ledger.engine import load_ledger, replay_lots
from chavanni.core.ledger.fmv_2018 import set_user_fmv_2018
from chavanni.core.ledger.mutations import (
    insert_manual_event,
    parse_event_date,
    parse_event_decimal,
    validate_epf_amounts,
    validate_epf_opening_balance,
    validate_event_values,
)
from chavanni.core.tax.class_override import set_user_override
from chavanni.core.tax.gains import export_schedule_112a_csv, realized_gains
from chavanni.core.tax.rules import RULES_CHECKED_ON, RULES_DISCLAIMER, rules_payload

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "tax_cases"
AS_OF = date(2026, 12, 18)
NOW = datetime(2026, 12, 18, 6, 0, tzinfo=UTC).isoformat()
ZERO = Decimal("0")
HUNDRED = Decimal("100")

@pytest.fixture(autouse=True)
def _pin_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(2026, 12, 18, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)

def fixture_files() -> list[Path]:
    return sorted(FIXTURES.glob("*.json"))

def load_case_file(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))

# ----------------------------------------------------------------------------------------------
# Loading a case through the app's entry paths
# ----------------------------------------------------------------------------------------------

APP_KIND = {
    "equity": "equity",
    "etf": "etf",
    "mutual_fund": "mutual_fund",
    "gold_bond": "sgb",
    "sgb": "sgb",
    "epf": "epf",
    "ppf": "ppf",
    "custom": "custom",
}

APP_EVENT = {
    "BUY": "BUY",
    "SELL": "SELL",
    "SIP": "BUY",
    "REDEMPTION": "REDEMPTION",
    "SWITCH_IN": "SWITCH_IN",
    "SWITCH_OUT": "SWITCH_OUT",
    "TRANSFER_IN": "TRANSFER_IN",
    "TRANSFER_OUT": "TRANSFER_OUT",
    "OPENING_BALANCE": "OPENING_LOT",
    "SGB_ISSUE": "SGB_ISSUE",
    "SGB_MATURITY": "REDEMPTION",
    "SGB_PREMATURE": "REDEMPTION",
    "CONTRIBUTION": "CONTRIBUTION",
    "INTEREST": "INTEREST",
    "DIVIDEND": "DIVIDEND",
    "WITHDRAWAL": "WITHDRAWAL",
}

@dataclass
class LoadedCase:
    cfg: Config
    conn: sqlite3.Connection
    event_to_tx: dict[int, str]
    action_to_ca: dict[int, str]
    tx_to_event: dict[str, int]
    ca_to_action: dict[str, int]
    ledger: object
    replay: object
    support_notes: list[str]

def _split_amfi_category(text: str | None) -> tuple[str | None, str | None]:
    if not text:
        return None, None
    if " - " in text:
        category, sub = text.split(" - ", 1)
        return category.strip(), sub.strip()
    return text.strip(), None

def _fixture_units_before(case: dict, tx: dict[str, object]) -> Decimal:
    """Units the account's own earlier rows explain, for a statement OPENING_BALANCE row."""
    own = ZERO
    when = str(tx["date"])
    for other in case["inputs"].get("transactions", []):
        if other is tx:
            continue
        if other.get("account") != tx.get("account") or other.get("instrument") != tx.get("instrument"):
            continue
        if str(other.get("date")) >= when:
            continue
        qty = Decimal(str(other.get("units") or "0"))
        kind = str(other.get("type"))
        if kind in ("BUY", "SIP", "OPENING_BALANCE", "SGB_ISSUE", "TRANSFER_IN", "SWITCH_IN"):
            own += qty
        elif kind in (
            "SELL",
            "REDEMPTION",
            "SWITCH_OUT",
            "TRANSFER_OUT",
            "SGB_MATURITY",
            "SGB_PREMATURE",
        ):
            own -= qty
    return max(ZERO, own)

def _price_for(qty: Decimal, amount: Decimal) -> Decimal:
    if qty <= ZERO or amount <= ZERO:
        return ZERO
    value = amount / qty
    if value == value.to_integral_value():
        return value
    return value.quantize(Decimal("0.00000001"))

def _create_instrument(conn: sqlite3.Connection, inst: dict) -> int:
    facts = inst.get("facts") or {}
    app_kind = APP_KIND.get(str(inst["kind"]).lower(), str(inst["kind"]).lower())
    category, sub_category = _split_amfi_category(facts.get("amfi_category"))
    metadata: dict[str, object] = {}
    if app_kind == "sgb":
        if facts.get("sgb_issue_date"):
            metadata["issue_date"] = str(facts["sgb_issue_date"])
        if facts.get("sgb_maturity_date"):
            metadata["maturity_date"] = str(facts["sgb_maturity_date"])
        if facts.get("sgb_series"):
            metadata["series_name"] = str(facts["sgb_series"])
    with write_tx(conn):
        inst_id = int(
            conn.execute(
                """
                INSERT INTO instruments (
                    kind, isin, ticker, exchange, name, category, sub_category, metadata, currency
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'INR')
                """,
                (
                    app_kind,
                    inst.get("isin"),
                    None,
                    "NSE" if app_kind in ("equity", "etf", "sgb") else None,
                    inst["name"],
                    category,
                    sub_category,
                    json.dumps(metadata, sort_keys=True),
                ),
            ).lastrowid
        )
    if facts.get("fund_class"):
        basis = str(facts["fund_class"])
        set_user_override(conn, inst_id, basis, basis)
    if facts.get("fmv_31_jan_2018") is not None:
        set_user_fmv_2018(conn, inst_id, Decimal(str(facts["fmv_31_jan_2018"])))
    return inst_id

def _create_account(
    conn: sqlite3.Connection, acct: dict, people_by_pan: dict[str, str]
) -> int:
    pan = str(acct["pan"]).upper()
    kind = str(acct.get("kind", "demat"))
    number = str(acct.get("number", ""))
    institution = str(acct.get("institution", ""))
    if kind == "demat":
        inst_kind = "equity"
    elif kind == "broker":
        inst_kind = "equity"
    elif kind == "mf_folio":
        inst_kind = "mutual_fund"
    elif kind == "epf":
        inst_kind = "epf"
    elif kind == "ppf":
        inst_kind = "ppf"
    elif kind == "other":
        # The app has no "other" account kind.  A gold bond held outside demat is entered through
        # the manual SGB account path; the tax rule decides listed/not listed from the event type
        # (SGB_ISSUE/REDEMPTION), not from the account kind.
        inst_kind = "sgb"
    else:
        inst_kind = "custom"
    with write_tx(conn):
        _resolved, row = resolve_manual_account(
            conn,
            pan=pan,
            inst_kind=inst_kind,
            institution=institution,
            external_id=number,
            now=NOW,
        )
    assert row is not None
    return int(row["id"])

def _add_transaction(
    conn: sqlite3.Connection,
    case: dict,
    tx: dict,
    *,
    accounts: dict[str, int],
    instruments: dict[str, int],
    fixture_instruments: dict[str, dict],
) -> int:
    app_type = APP_EVENT[str(tx["type"])]
    trade_d = parse_event_date(str(tx["date"]))
    units = parse_event_decimal("units", str(tx.get("units", "0")))
    amount = parse_event_decimal("amount", str(tx.get("amount", "0")))
    charges = parse_event_decimal("charges", str(tx.get("charges", "0")))
    stt = parse_event_decimal("stt", str(tx.get("stt", "0")))
    facts = tx.get("facts") or {}
    account_id = accounts[str(tx["account"])]
    inst_key = tx.get("instrument")
    instrument_id = instruments[inst_key]

    detail: dict[str, object] = {}
    if stt > ZERO:
        detail["stt"] = format(stt, "f")

    if app_type == "OPENING_LOT":
        own = _fixture_units_before(case, tx)
        qty = own + units
        amount = ZERO
        price = ZERO
        detail["opening_balance_only"] = True
        if "cost_known" in facts:
            detail["cost_known"] = bool(facts["cost_known"])
        if "acquired_known" in facts:
            detail["acquired_known"] = bool(facts["acquired_known"])
        if facts.get("acquired_on"):
            detail["original_acq_date"] = str(facts["acquired_on"])
        # Pass the statement balance Q; load_ledger works out what the account's own rows explain.
        units = qty
    else:
        qty = units
        price = _price_for(qty, amount)
        inst_kind = APP_KIND.get(
            str((fixture_instruments.get(inst_key) or {}).get("kind", "equity")).lower(),
            "equity",
        )
        if app_type == "CONTRIBUTION":
            detail.update(
                validate_epf_amounts(
                    event_type=app_type,
                    instrument_kind=inst_kind,
                    total=amount,
                    employee_amount=(
                        str(facts["employee"]) if facts.get("employee") is not None else None
                    ),
                    employer_amount=(
                        str(facts["employer"]) if facts.get("employer") is not None else None
                    ),
                )
            )
        if app_type == "OPENING_LOT":
            detail.update(
                validate_epf_opening_balance(
                    event_type=app_type,
                    instrument_kind=inst_kind,
                    total=amount,
                    trade_date=trade_d,
                    taxable_corpus=(
                        str(facts["taxable_corpus"])
                        if facts.get("taxable_corpus") is not None
                        else None
                    ),
                )
            )
    validate_event_values(app_type, qty, price, amount)
    with write_tx(conn):
        return int(
            insert_manual_event(
                conn,
                account_id=account_id,
                instrument_id=instrument_id,
                event_type=app_type,
                trade_date=trade_d,
                quantity=qty,
                price=price,
                amount=amount,
                fees=charges,
                now=NOW,
                detail=detail,
                dedup_extra=str(tx["id"]),
            )
        )

def _add_action(
    conn: sqlite3.Connection,
    ca: dict,
    instruments: dict[str, int],
    support_notes: list[str],
) -> int | None:
    kind = str(ca["kind"]).upper()
    if kind not in corp_actions.SUPPORTED_KINDS:
        support_notes.append(f"corporate action kind {kind} is not supported by this revision")
        return None
    ratio = str(ca["ratio"])
    num_s, den_s = ratio.split(":", 1)
    instrument_id = instruments[str(ca["instrument"])]
    kwargs: dict[str, object] = {
        "instrument_id": instrument_id,
        "action_kind": kind,
        "ex_date": ca["ex_date"],
        "record_date": ca.get("record_date"),
        "allotment_date": ca.get("allotment_date"),
        "ratio_num": num_s.strip(),
        "ratio_den": den_s.strip(),
    }
    sig = inspect.signature(corp_actions.parse_draft).parameters
    if kind in ("MERGER", "DEMERGER"):
        target = ca.get("resulting_instrument")
        target_id = instruments[str(target)] if target is not None else None
        share = ca.get("cost_share_percent")
        if "new_instrument_id" in sig:
            if target_id is not None:
                kwargs["new_instrument_id"] = target_id
            if kind == "DEMERGER" and share is not None:
                kwargs["new_cost_pct"] = str(share)
        elif kind == "MERGER":
            support_notes.append("MERGER actions are not supported by this revision")
            return None
        elif kind == "DEMERGER" and share is not None:
            # Before #26 the app only knows the share retained by the old shares.
            kwargs["retained_cost_pct"] = str(HUNDRED - Decimal(str(share)))
    draft = corp_actions.parse_draft(**kwargs)
    return int(corp_actions.create_action(conn, draft))

def load_case(case: dict, tmp_path: Path) -> LoadedCase:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    support_notes: list[str] = []

    people = case["inputs"].get("people", [])
    with write_tx(conn):
        for idx, person in enumerate(people):
            conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, ?, ?, ?)",
                (str(person["pan"]).upper(), str(person.get("name", "Person")), 1 if idx == 0 else 0, NOW),
            )
    people_by_pan = {str(p["pan"]).upper(): str(p["name"]) for p in people}

    accounts: dict[str, int] = {}
    for acct in case["inputs"].get("accounts", []):
        accounts[str(acct["id"])] = _create_account(conn, acct, people_by_pan)

    fixture_instruments: dict[str, dict] = {}
    instruments: dict[str, int] = {}
    for inst in case["inputs"].get("instruments", []):
        fixture_instruments[str(inst["id"])] = inst
        instruments[str(inst["id"])] = _create_instrument(conn, inst)
    # A few rows refer to an account-only asset (EPF) with instrument null.
    if any(tx.get("instrument") is None for tx in case["inputs"].get("transactions", [])):
        synthetic = _create_instrument(
            conn,
            {
                "id": "__epf__",
                "kind": "epf",
                "name": "Provident fund",
                "isin": None,
                "facts": {},
            },
        )
        epf_spec = {"id": "__epf__", "kind": "epf", "name": "Provident fund"}
        fixture_instruments["__epf__"] = epf_spec
        fixture_instruments[None] = epf_spec  # type: ignore[index]
        instruments[None] = synthetic  # type: ignore[index]

    tx_to_event: dict[str, int] = {}
    event_to_tx: dict[int, str] = {}
    for tx in case["inputs"].get("transactions", []):
        ev_id = _add_transaction(
            conn,
            case,
            tx,
            accounts=accounts,
            instruments=instruments,  # type: ignore[arg-type]
            fixture_instruments=fixture_instruments,
        )
        tx_to_event[str(tx["id"])] = ev_id
        event_to_tx[ev_id] = str(tx["id"])

    ca_to_action: dict[str, int] = {}
    action_to_ca: dict[int, str] = {}
    for ca in case["inputs"].get("corporate_actions", []):
        action_id = _add_action(conn, ca, instruments, support_notes)
        if action_id is not None:
            ca_to_action[str(ca["id"])] = action_id
            action_to_ca[action_id] = str(ca["id"])

    ledger = load_ledger(conn, as_of=AS_OF)
    rep = replay_lots(ledger)
    return LoadedCase(
        cfg=cfg,
        conn=conn,
        event_to_tx=event_to_tx,
        action_to_ca=action_to_ca,
        tx_to_event=tx_to_event,
        ca_to_action=ca_to_action,
        ledger=ledger,
        replay=rep,
        support_notes=support_notes,
    )

# ----------------------------------------------------------------------------------------------
# Turning the app's reports into the fixture's expected shape
# ----------------------------------------------------------------------------------------------

def _plain_unit(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"

def _plain_decimal(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return "0" if text in ("-0", "") else text

def _money(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"

def _evidence(value: str | None) -> str | None:
    if value is None:
        return None
    return {"verified": "Verified", "supported": "Supported", "unverified": "Unverified"}.get(
        value, value
    )

def _section(value: str | None) -> str | None:
    if value == "50AA":
        return "SLAB"
    return value

def _match_map(loaded: LoadedCase) -> dict[tuple[int, int], object]:
    out: dict[tuple[int, int], object] = {}
    for m in loaded.replay.closed_matches:
        out.setdefault((m.sell_event_id, m.lot_id), m)
    return out

def _bought_by_for_match(
    loaded: LoadedCase, m: object | None, lot_id: int | None
) -> str | None:
    if m is not None:
        bonus_id = getattr(m, "bonus_action_id", None)
        if bonus_id is not None:
            return loaded.action_to_ca.get(int(bonus_id))
        origin = getattr(m, "origin_event_id", None)
        if origin is not None and int(origin) in loaded.event_to_tx:
            return loaded.event_to_tx[int(origin)]
        if getattr(m, "order_uncertain", False):
            return None
        if m.lot_id > 0:
            return loaded.event_to_tx.get(int(m.lot_id))
    if lot_id is not None:
        if lot_id > 0:
            return loaded.event_to_tx.get(int(lot_id))
        if lot_id < 0:
            action_id = (-lot_id) // 1_000_000
            return loaded.action_to_ca.get(action_id)
    return None

def _actual_rows(loaded: LoadedCase, case: dict) -> list[dict]:
    rows: list[dict] = []
    matches = _match_map(loaded)
    for fy in _case_fys(case):
        for person in case["inputs"].get("people", []):
            pan = str(person["pan"]).upper()
            rep = realized_gains(loaded.ledger, fy, pan, replay=loaded.replay)
            for r in rep.rows:
                m = matches.get((r.sell_event_id, r.lot_id))
                row = {
                    "sale": loaded.event_to_tx.get(r.sell_event_id, f"#{r.sell_event_id}"),
                    "units": _plain_unit(r.units),
                    "acquired": r.acq_date.isoformat() if r.acq_date else None,
                    "bought_by": _bought_by_for_match(loaded, m, r.lot_id),
                    "term": r.term,
                    "section": _section(r.section),
                    "sale_amount": _money(r.sale_consideration - r.transfer_expenses),
                    "cost": _money(r.cost_of_acquisition),
                    "gain": _money(r.gain),
                    "rate_percent": (
                        _plain_decimal(r.tax_rate_pct) if r.tax_rate_pct is not None else None
                    ),
                    "evidence": _evidence(r.rule_evidence),
                    "held_from": r.holding_from.isoformat(),
                    "loss_ignored": _money(r.bonus_stripping_loss_ignored),
                    "cost_adjustment": _money(r.bonus_stripping_cost_adjustment),
                }
                rows.append(row)
            for r in rep.speculative_rows:
                rows.append(
                    {
                        "sale": loaded.event_to_tx.get(r.sell_event_id, f"#{r.sell_event_id}"),
                        "units": _plain_unit(r.units),
                        "acquired": r.sell_date.isoformat(),
                        "bought_by": loaded.event_to_tx.get(r.buy_event_id, f"#{r.buy_event_id}"),
                        "term": "SPECULATIVE",
                        "section": None,
                        "sale_amount": _money(r.sale_amount - r.sale_fees),
                        "cost": _money(r.buy_amount + r.buy_fees),
                        "gain": _money(r.gain),
                        "rate_percent": None,
                        "evidence": _evidence(r.rule_evidence),
                        "held_from": r.sell_date.isoformat(),
                        "loss_ignored": "0.00",
                        "cost_adjustment": "0.00",
                    }
                )
            for r in rep.incomplete_rows:
                rows.append(
                    {
                        "sale": loaded.event_to_tx.get(r.sell_event_id, f"#{r.sell_event_id}"),
                        "units": _plain_unit(r.units),
                        "acquired": r.acq_date.isoformat() if r.acq_date else None,
                        "bought_by": _bought_by_for_match(loaded, None, r.lot_id)
                        if not getattr(r, "order_uncertain", False)
                        else None,
                        "term": r.term if r.term is not None else "UNKNOWN",
                        "section": _section(r.section),
                        "sale_amount": (
                            _money(r.sale_consideration - r.transfer_expenses)
                            if r.sale_consideration is not None
                            else None
                        ),
                        "cost": _money(r.actual_cost) if r.actual_cost is not None else None,
                        "gain": None,
                        "rate_percent": (
                            _plain_decimal(r.tax_rate_pct)
                            if getattr(r, "tax_rate_pct", None) is not None
                            else None
                        ),
                        "evidence": _evidence(r.rule_evidence),
                        "held_from": r.acq_date.isoformat() if r.acq_date else None,
                        "loss_ignored": "0.00",
                        "cost_adjustment": "0.00",
                    }
                )
    return rows

def _case_fys(case: dict) -> list[str]:
    raw = str(case["financial_year"])
    if " to " in raw:
        return [part.strip() for part in raw.split(" to ")]
    return [raw]

def _carried_forward(rep: object) -> Decimal:
    """Losses left after the documented netting and set-off, from the app's rows."""
    rows = [r for r in rep.rows if not getattr(r, "loss_not_set_off", False)]
    groups: dict[tuple[str, Decimal | None], Decimal] = defaultdict(lambda: ZERO)
    for r in rows:
        bucket = "SLAB" if r.section in ("50AA", "SLAB") else r.section
        if bucket not in ("111A", "112A", "112", "SLAB"):
            continue
        key = (bucket, None if bucket == "SLAB" else r.tax_rate_pct)
        groups[key] += r.gain
    # Net a 112A gain with a 112 loss at the same rate first, as Form ITR-2 does.
    for key in list(groups):
        bucket, rate = key
        if bucket == "112A":
            other = ("112", rate)
            a, b = groups[key], groups.get(other, ZERO)
            if (a > ZERO) != (b > ZERO):
                used = min(abs(a), abs(b))
                groups[key] -= used if a > ZERO else -used
                groups[other] -= used if b > ZERO else -used
    short_loss = sum((-g for (b, _), g in groups.items() if g < 0 and b in ("111A", "SLAB")), ZERO)
    long_loss = sum((-g for (b, _), g in groups.items() if g < 0 and b in ("112A", "112")), ZERO)
    positives = {k: g for k, g in groups.items() if g > 0}

    def leftover(order: list[tuple[Decimal, tuple[str, ...]]]) -> Decimal:
        left = dict(positives)
        unused = ZERO
        for loss, buckets in order:
            remaining = loss
            for pool in sorted(
                left,
                key=lambda p: (
                    p[0] != "112A",
                    Decimal("999") if p[1] is None else p[1],
                    p[0] not in ("112A", "112"),
                ),
            ):
                if remaining <= ZERO:
                    break
                if pool[0] not in buckets:
                    continue
                used = min(remaining, left[pool])
                left[pool] -= used
                remaining -= used
            unused += remaining
        return unused

    short_first = leftover([(short_loss, ("111A", "SLAB", "112A", "112")), (long_loss, ("112A", "112"))])
    long_first = leftover([(long_loss, ("112A", "112")), (short_loss, ("111A", "SLAB", "112A", "112"))])
    return max(short_first, long_first)

def _income_value(rep: object, key: str) -> Decimal | None:
    mapping = {
        "epf_taxable_interest": rep.taxable_interest,
        "epf_exempt_interest": rep.exempt_interest,
        "exempt_dividend": rep.exempt_dividend,
        "taxable_dividend": rep.taxable_dividend,
    }
    return mapping.get(key)  # type: ignore[return-value]

def _gain_totals_for_report(rep: object) -> dict[str, object]:
    return {
        "ltcg_112a": _money(rep.ltcg_112a_gain),
        "stcg_111a": _money(rep.stcg_111a_gain),
        "ltcg_112": _money(rep.ltcg_112_gain),
        "slab_gains": _money(rep.stcg_slab_gain),
        "speculative": _money(rep.speculative_gain),
        "exemption_used": _money(rep.ltcg_112a_exemption_used),
        "exemption_left": _money(rep.ltcg_112a_exemption_limit - rep.ltcg_112a_exemption_used),
        "loss_carried_forward": _money(_carried_forward(rep)),
        "estimated_tax": _money(
            rep.estimated_stcg_111a_tax
            + rep.estimated_ltcg_112a_tax
            + rep.estimated_ltcg_112_tax
        ),
    }

def _units_and_cost_held(loaded: LoadedCase) -> dict[str, str | None]:
    lots = loaded.replay.open_lots
    units = sum((lot.remaining_units for lot in lots), ZERO)
    cost: str | None
    if any(not lot.cost_known for lot in lots):
        cost = None
    else:
        cost = _money(sum((lot.cost_with_fees for lot in lots), ZERO))
    return {"units_held": _plain_unit(units), "cost_held": cost}

def _income_totals_for_fys(loaded: LoadedCase, case: dict, fys: list[str]) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    keys = ("exempt_dividend", "taxable_dividend", "epf_taxable_interest", "epf_exempt_interest")
    for key in keys:
        out[key] = ZERO
    for fy in fys:
        for person in case["inputs"].get("people", []):
            pan = str(person["pan"]).upper()
            rep = compute_income(loaded.ledger, fy, pan=pan, replay=loaded.replay)
            for key in keys:
                val = _income_value(rep, key)
                if val is not None:
                    out[key] += val
    return out

def _actual_totals(
    loaded: LoadedCase, case: dict, keys: list[str], *, pan_filter: str | None = None
) -> dict[str, object]:
    fys = _case_fys(case)
    people = [
        p
        for p in case["inputs"].get("people", [])
        if pan_filter is None or str(p["pan"]).upper() == pan_filter
    ]
    income_keys = (
        "exempt_dividend",
        "taxable_dividend",
        "epf_taxable_interest",
        "epf_exempt_interest",
    )
    need_income = any(k in keys for k in income_keys) or "by_financial_year" in keys
    income_fy: dict[str, dict[str, str]] = {}
    if need_income:
        for fy in fys:
            fy_vals = _income_totals_for_fys(loaded, case, [fy])
            income_fy[fy] = {k: _money(fy_vals[k]) for k in income_keys}
        vals = _income_totals_for_fys(loaded, case, fys)
    else:
        vals = {k: ZERO for k in income_keys}

    gain_by_pan: dict[str, dict[str, object]] = {}
    if len(fys) == 1:
        for person in people:
            pan = str(person["pan"]).upper()
            rep = realized_gains(loaded.ledger, fys[0], pan, replay=loaded.replay)
            gain_by_pan[pan] = _gain_totals_for_report(rep)
    gain_sum: dict[str, object] = {}
    if gain_by_pan:
        gain_keys = list(next(iter(gain_by_pan.values())).keys())
        if len(gain_by_pan) == 1:
            gain_sum = dict(next(iter(gain_by_pan.values())))
        else:
            gain_sum = {
                k: _money(
                    sum((Decimal(str(rep[k])) for rep in gain_by_pan.values()), ZERO)
                )
                for k in gain_keys
            }

    held = _units_and_cost_held(loaded)
    result: dict[str, object] = {}
    for key in keys:
        if key in ("by_pan", "by_financial_year"):
            continue
        if key in gain_sum:
            result[key] = gain_sum[key]
        elif key in ("units_held", "cost_held"):
            result[key] = held[key]
        elif key in income_keys:
            result[key] = _money(vals[key])
    if "by_pan" in keys:
        pan_keys = sorted(
            {
                k
                for entry in case.get("expected", {}).get("totals", {}).get("by_pan", {}).values()
                for k in entry
            }
        )
        result["by_pan"] = {
            str(p["pan"]).upper(): _actual_totals(
                loaded,
                case,
                pan_keys,
                pan_filter=str(p["pan"]).upper(),
            )
            for p in people
        }
    if "by_financial_year" in keys:
        fy_keys = sorted(
            {
                k
                for entry in case.get("expected", {})
                .get("totals", {})
                .get("by_financial_year", {})
                .values()
                for k in entry
            }
        )
        result["by_financial_year"] = {
            fy: {k: income_fy[fy][k] for k in fy_keys}
            for fy in fys
        }
    return result

def _all_pan_keys(case: dict) -> list[str]:
    out: set[str] = set()
    by_pan = case.get("expected", {}).get("totals", {}).get("by_pan", {})
    for entry in by_pan.values():
        out.update(entry.keys())
    for key in case.get("expected", {}).get("totals", {}):
        if key not in ("by_pan", "by_financial_year"):
            out.add(key)
    return sorted(out)

def _expected_by_fy_keys(case: dict) -> list[str]:
    out: set[str] = set()
    for entry in case.get("expected", {}).get("totals", {}).get("by_financial_year", {}).values():
        out.update(entry.keys())
    return sorted(out)

def observe_app(case: dict, tmp_path: Path, totals_keys: list[str] | None = None) -> dict:
    loaded = load_case(case, tmp_path)
    try:
        rows = _actual_rows(loaded, case)
        expected_totals = case.get("expected", {}).get("totals", {})
        keys = list(expected_totals.keys()) if totals_keys is None else list(totals_keys)
        totals = _actual_totals(loaded, case, keys) if keys else {}
        return {"rows": rows, "totals": totals, "support_notes": loaded.support_notes}
    finally:
        loaded.conn.close()

# ----------------------------------------------------------------------------------------------
# Comparison helpers
# ----------------------------------------------------------------------------------------------

def _canonical_value(field: str | None, value: object) -> object:
    if value is None:
        return None
    if field in ("units",):
        return _plain_unit(Decimal(str(value)))
    if field in ("sale_amount", "cost", "gain", "loss_ignored", "cost_adjustment"):
        return _money(Decimal(str(value)))
    if field == "rate_percent":
        return _plain_decimal(Decimal(str(value)))
    if field == "evidence":
        return _evidence(str(value))
    return value

def _canonical_row(row: dict, fields: list[str]) -> dict:
    return {f: _canonical_value(f, row.get(f)) for f in fields}

def _core_fields() -> list[str]:
    return [
        "sale",
        "units",
        "acquired",
        "bought_by",
        "term",
        "section",
        "sale_amount",
        "cost",
        "gain",
        "rate_percent",
        "evidence",
    ]

def _canonical_actual_row(row: dict) -> dict:
    fields = [*_core_fields(), "held_from", "loss_ignored", "cost_adjustment"]
    return _canonical_row(row, fields)

def _rows_diff(
    case_id: str, expected_rows: list[dict], actual_rows: list[dict], fields: list[str] | None = None
) -> str | None:
    exp = [_canonical_row(r, list(r.keys())) for r in expected_rows]
    act = [_canonical_actual_row(r) for r in actual_rows]
    def row_matches(e: dict, a: dict) -> bool:
        return all(a.get(k) == v for k, v in e.items())

    used: set[int] = set()
    pairs: list[tuple[dict, dict | None, int | None]] = []
    for e in exp:
        idx = next(
            (
                i
                for i, a in enumerate(act)
                if i not in used
                and (a["sale"], a["units"]) == (e["sale"], e["units"])
                and row_matches(e, a)
            ),
            None,
        )
        if idx is None:
            idx = next(
                (
                    i
                    for i, a in enumerate(act)
                    if i not in used and (a["sale"], a["units"]) == (e["sale"], e["units"])
                ),
                None,
            )
        if idx is not None:
            used.add(idx)
        pairs.append((e, act[idx] if idx is not None else None, idx))
    unmatched_actual = [a for i, a in enumerate(act) if i not in used]
    if all(a is not None and row_matches(e, a) for e, a, _ in pairs) and not unmatched_actual:
        return None
    lines = [
        f"{case_id}: rows differ",
        "",
        "EXPECTED:",
        *[json.dumps(r, sort_keys=True) for r in exp],
        "",
        "ACTUAL:",
        *[json.dumps(r, sort_keys=True) for r in act],
    ]
    for e, a, _idx in pairs:
        if a is None:
            lines.append(f"\nrow {e['sale']} ({e['units']}): missing from app; expected {e}")
            continue
        diffs = [
            f"{f}: expected {e.get(f)!r} | actual {a.get(f)!r}"
            for f in e
            if e.get(f) != a.get(f)
        ]
        if diffs:
            lines.append(f"\nrow {e['sale']} ({e['units']}):")
            lines.extend(f"  {d}" for d in diffs)
    for a in unmatched_actual:
        lines.append(f"\nunexpected app row: {a}")
    return "\n".join(lines)

def _canonical_totals(totals: dict, expected_totals: dict) -> dict:
    out: dict[str, object] = {}
    for key, expected in expected_totals.items():
        if key == "by_pan":
            out[key] = {
                pan: _canonical_totals(entry, expected.get(pan, {}))
                for pan, entry in totals.get(key, {}).items()
                if pan in expected
            }
            for pan in expected:
                if pan not in out[key]:
                    out[key][pan] = None
        elif key == "by_financial_year":
            out[key] = {
                fy: _canonical_totals(entry, expected.get(fy, {}))
                for fy, entry in totals.get(key, {}).items()
                if fy in expected
            }
            for fy in expected:
                if fy not in out[key]:
                    out[key][fy] = None
        elif isinstance(expected, dict):
            out[key] = _canonical_totals(totals.get(key, {}), expected)
        elif isinstance(expected, str):
            if key in ("units_held",):
                out[key] = _canonical_value("units", totals.get(key))
            elif key == "cost_held":
                out[key] = _canonical_value("cost", totals.get(key))
            elif key in ("estimated_tax", "ltcg_112a", "ltcg_112", "stcg_111a", "slab_gains", "speculative", "exemption_used", "exemption_left", "loss_carried_forward", "exempt_dividend", "taxable_dividend", "epf_taxable_interest", "epf_exempt_interest"):
                out[key] = _canonical_value("sale_amount", totals.get(key))
            else:
                out[key] = totals.get(key)
        else:
            out[key] = totals.get(key)
    return out

def _totals_diff(case_id: str, expected: dict, actual: dict) -> str | None:
    if expected == actual:
        return None
    lines = [f"{case_id}: totals differ", "", "EXPECTED:", json.dumps(expected, indent=2, sort_keys=True), "", "ACTUAL:", json.dumps(actual, indent=2, sort_keys=True), "", "field differences:"]
    def walk(prefix: str, e: object, a: object) -> None:
        if isinstance(e, dict) and isinstance(a, dict):
            for k in sorted(set(e) | set(a)):
                walk(f"{prefix}.{k}" if prefix else str(k), e.get(k), a.get(k))
        elif e != a:
            lines.append(f"  {prefix}: expected {e!r} | actual {a!r}")
    walk("", expected, actual)
    return "\n".join(lines)

# ----------------------------------------------------------------------------------------------
# Tests: one per agreed example
# ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", fixture_files(), ids=lambda p: p.stem)
def test_tax_example(path: Path, tmp_path: Path) -> None:
    case = load_case_file(path)
    observed = observe_app(case, tmp_path)
    expected_rows = case["expected"].get("rows", [])
    actual_rows = observed["rows"]
    row_diff = _rows_diff(case["id"], expected_rows, actual_rows)
    assert row_diff is None, row_diff + (
        "\n\nsetup notes: " + "; ".join(observed["support_notes"])
        if observed["support_notes"]
        else ""
    )

    expected_totals = case["expected"].get("totals", {})
    actual_totals = _canonical_totals(observed["totals"], expected_totals)
    totals_diff = _totals_diff(case["id"], expected_totals, actual_totals)
    assert totals_diff is None, totals_diff + (
        "\n\nsetup notes: " + "; ".join(observed["support_notes"])
        if observed["support_notes"]
        else ""
    )

@pytest.mark.parametrize("path", fixture_files(), ids=lambda p: p.stem)
def test_unverified_rule_is_listed_beside_each_affected_figure(path: Path, tmp_path: Path) -> None:
    """Every row whose agreed evidence is Unverified has that rule listed with the row."""
    case = load_case_file(path)
    loaded = load_case(case, tmp_path)
    try:
        expected_rows = case["expected"].get("rows", [])
        if not expected_rows:
            return
        for fy in _case_fys(case):
            for person in case["inputs"].get("people", []):
                pan = str(person["pan"]).upper()
                rep = realized_gains(loaded.ledger, fy, pan, replay=loaded.replay)
                for expected in expected_rows:
                    if expected.get("evidence") not in ("Unverified", "Supported"):
                        continue
                    sale_id = loaded.tx_to_event[expected["sale"]]
                    expected_term = expected["term"]
                    if expected_term == "SPECULATIVE":
                        candidates = [r for r in rep.speculative_rows if r.sell_event_id == sale_id]
                    elif expected_term == "UNKNOWN":
                        candidates = [
                            r
                            for r in rep.incomplete_rows
                            if r.sell_event_id == sale_id
                            and _plain_unit(r.units) == _canonical_value("units", expected["units"])
                        ]
                    else:
                        candidates = [
                            r
                            for r in rep.rows
                            if r.sell_event_id == sale_id
                            and _plain_unit(r.units) == _canonical_value("units", expected["units"])
                        ]
                    assert candidates, (case["id"], expected, "no app row to check")
                    row = candidates[0]
                    assert _evidence(row.rule_evidence) == expected["evidence"], (
                        case["id"], expected, row
                    )
                    rule_ids = tuple(row.rule_ids)
                    if not rule_ids:
                        # A row that cites no rule at all (a sale with no purchase) is still
                        # reported as not verified; there is no rule id to list with it.
                        assert expected["evidence"] == "Unverified", (case["id"], expected)
                        continue
                    rules = rules_payload(rule_ids, fy)
                    assert any(
                        (r["evidence"] == "unverified" and expected["evidence"] == "Unverified")
                        or (r["evidence"] == "supported" and expected["evidence"] == "Supported")
                        for r in rules
                    ), (case["id"], expected, rule_ids, rules)
    finally:
        loaded.conn.close()

def test_tax_rules_disclaimer_is_the_permanent_footer() -> None:
    """The footer text comes from one constant beside the rule table."""
    from chavanni.core.tax.rules import RULES_CHECKED_ON

    expected = (
        "Estimate, not tax advice. Rules checked against published sources on "
        f"{RULES_CHECKED_ON.isoformat()}. Not reviewed by a tax professional."
    )
    assert RULES_DISCLAIMER == expected

def test_fixtures_match_the_requested_people_and_pans() -> None:
    allowed = {"ABCDE1234F", "FGHIJ5678K", "AAAPZ5454Q", "AAAPZ9999Q"}
    for path in fixture_files():
        case = load_case_file(path)
        assert case["id"] == path.stem
        for person in case["inputs"].get("people", []):
            assert person["pan"] in allowed

def test_tax_examples_doc_is_up_to_date() -> None:
    """docs/tax-examples.md is generated; a stale page fails CI."""
    script = ROOT / "scripts" / "tax_cases_doc.py"
    res = subprocess.run(
        [sys.executable, str(script), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr

def test_fixture_rule_links_exist_in_tax_rules_doc() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("tax_cases_doc", ROOT / "scripts" / "tax_cases_doc.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    RULE_ALIASES = mod.RULE_ALIASES

    anchors = set(re.findall(r'<a id="([^"]+)"></a>', (ROOT / "docs" / "tax-rules.md").read_text(encoding="utf-8")))
    for path in fixture_files():
        case = load_case_file(path)
        for rule in case["rules"]:
            target = RULE_ALIASES.get(rule, (rule, ""))[0]
            assert target in anchors, (case["id"], rule, target)
def test_frontend_footer_has_no_hardcoded_date() -> None:
    source = (ROOT / "frontend" / "src" / "pages" / "TaxPage.tsx").read_text(encoding="utf-8")
    assert "Estimate only. Known gaps" not in source
    assert "2026-12-18" not in source
    assert "rules_disclaimer" in source

def test_same_day_and_undated_unverified_rows_show_in_estimate_note_and_csv(tmp_path: Path) -> None:
    cases = [
        ("same-day-buy-sell-beside-old-holding", "same-day"),
        ("unknown-date-with-undated-units", "missing purchase date"),
    ]
    for name, phrase in cases:
        case = load_case_file(FIXTURES / f"{name}.json")
        loaded = load_case(case, tmp_path / name)
        try:
            rep = realized_gains(loaded.ledger, str(case["financial_year"]), "ABCDE1234F", replay=loaded.replay)
            assert phrase in (rep.estimate_note or ""), (name, rep.estimate_note)
            csv_rows = list(csv.DictReader(io.StringIO(export_schedule_112a_csv(rep))))
            assert any(
                row["Rule Evidence"] == "unverified" and row["Status"] == "Complete, not verified"
                for row in csv_rows
            ), (name, csv_rows)
        finally:
            loaded.conn.close()

def test_rules_checked_on_is_the_latest_checked_date_in_the_tax_rules() -> None:
    text = (ROOT / "docs" / "tax-rules.md").read_text(encoding="utf-8")
    dates = [
        date.fromisoformat(m.group(1))
        for m in re.finditer(r"Checked[^\n]{0,30}?(\d{4}-\d{2}-\d{2})", text)
    ]
    assert dates, "no Checked dates found"
    assert RULES_CHECKED_ON == max(dates)

def test_rows_diff_fails_when_an_expected_row_is_missing() -> None:
    row = {
        "sale": "t1",
        "units": "10",
        "acquired": "2020-01-01",
        "bought_by": "b1",
        "term": "LTCG",
        "section": "112A",
        "sale_amount": "1000.00",
        "cost": "500.00",
        "gain": "500.00",
        "rate_percent": "12.5",
        "evidence": "Verified",
    }
    diff = _rows_diff("x", [row], [])
    assert diff is not None and "missing from app" in diff

def test_money_format_rounds_half_paisa_up() -> None:
    assert _money(Decimal("7.675")) == "7.68"
    assert _money(Decimal("-7.675")) == "-7.68"
