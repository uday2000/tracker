"""CAMS / KFintech MF CAS and NSDL / CDSL Demat CAS PDF parser powered by casparser."""

from __future__ import annotations

import io
import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import casparser
from casparser.enums import TransactionType
from casparser.exceptions import CASParseError, IncorrectPasswordError, ParserException
from casparser_isin import MFISINDb

from chavanni.core.clock import today_ist
from chavanni.core.ingest.accounts import (
    account_key,
    clean_pan,
    merge_folio_account,
    normalize_demat_account,
    normalize_folio,
)
from chavanni.core.ingest.instrument_kind import kind_for_isin
from chavanni.core.ingest.models import (
    IngestionError,
    ParsedAccount,
    ParsedEvent,
    ParsedInstrument,
    ParsedSnapshot,
    ParsedStatement,
    PasswordRequiredError,
    compute_dedup_key,
)
from chavanni.core.ingest.parsers.interface import Detection, Parser
from chavanni.core.ledger.disclosure_rows import isin_security_kind
from chavanni.core.ledger.models import is_etf_instrument

PARSER_VERSION = "cas-v3"
_FOF_NAME_RE = re.compile(r"\b(?:fof|fund\s+of\s+funds?|fund-of-funds?|feeder)\b", re.IGNORECASE)

TXN_MAP: dict[str, str] = {
    "PURCHASE": "BUY",
    "PURCHASE_SIP": "BUY",
    "REDEMPTION": "SELL",
    "DIVIDEND_REINVEST": "DIVIDEND_REINVEST",
    "DIVIDEND_PAYOUT": "DIVIDEND",
    "SWITCH_IN": "SWITCH_IN",
    "SWITCH_IN_MERGER": "SWITCH_IN_MERGER",
    "SWITCH_OUT": "SWITCH_OUT",
    "SWITCH_OUT_MERGER": "TRANSFER_OUT",  # Section 47(xviii) tax-exempt MF merger
    "SEGREGATION": "SEGREGATION",
    "BONUS": "BUY",
    "GIFT_IN": "TRANSFER_IN",
    "GIFT_OUT": "TRANSFER_OUT",
    "TRANSMISSION_IN": "TRANSFER_IN",
    "TRANSMISSION_OUT": "TRANSFER_OUT",
}


def _real_total_cost(raw: object) -> Decimal | None:
    """The statement's total cost, or None when it gives none (zero is treated as none)."""
    if raw is None:
        return None
    cost = abs(_dec(raw))
    return cost if cost > Decimal("0") else None


def _merge_isin_rows(rows: list[dict], *, qty_key: str, value_key: str, price_key: str | None = None, cost_key: str | None = None) -> list[dict]:
    merged: list[dict] = []
    pos: dict[str, int] = {}
    for raw in rows or []:
        if not isinstance(raw, dict):
            continue
        row = dict(raw)
        isin = str(row.get("isin") or "").strip().upper()
        if not isin:
            merged.append(row)
            continue
        if isin not in pos:
            pos[isin] = len(merged)
            merged.append(row)
            continue
        prev = merged[pos[isin]]
        q_prev = _dec(prev.get(qty_key)) or Decimal("0")
        q_new = _dec(row.get(qty_key)) or Decimal("0")
        q = q_prev + q_new
        v_prev = _dec(prev.get(value_key))
        v_new = _dec(row.get(value_key))
        v = (abs(v_prev) if v_prev is not None else Decimal("0")) + (
            abs(v_new) if v_new is not None else Decimal("0")
        )
        prev[qty_key] = str(q)
        if v_prev is not None or v_new is not None:
            prev[value_key] = str(v)
        if price_key is not None and q > Decimal("0") and v > Decimal("0"):
            prev[price_key] = str(v / q)
        if cost_key is not None:
            c_prev = _real_total_cost(prev.get(cost_key))
            c_new = _real_total_cost(row.get(cost_key))
            if c_prev is not None and c_new is not None:
                prev[cost_key] = str(c_prev + c_new)
            else:
                prev.pop(cost_key, None)
    return merged


def _holding_rows_complete(rows: object, qty_key: str) -> bool:
    """Whether every holding row casparser gave us can be read (so a missing share is a real 0)."""
    if not rows:
        return True
    if not isinstance(rows, list):
        return False
    for raw in rows:
        if not isinstance(raw, dict):
            return False
        if not str(raw.get("isin") or "").strip():
            return False
        qty_raw = raw.get(qty_key)
        if qty_raw is None or qty_raw == "":
            return False
        try:
            qty = Decimal(str(qty_raw))
        except InvalidOperation:
            return False
        if not qty.is_finite():
            return False
    return True


def _merge_scheme_rows(schemes: list[dict]) -> list[dict]:
    merged: list[dict] = []
    pos: dict[str, int] = {}
    for raw in schemes or []:
        if not isinstance(raw, dict):
            continue
        row = dict(raw)
        val_obj = row.get("valuation")
        row["valuation"] = dict(val_obj) if isinstance(val_obj, dict) else val_obj
        isin = str(row.get("isin") or "").strip().upper()
        if not isin:
            merged.append(row)
            continue
        if isin not in pos:
            pos[isin] = len(merged)
            merged.append(row)
            continue
        prev = merged[pos[isin]]
        for field in ("open", "close", "close_calculated"):
            a = _dec(prev.get(field))
            b = _dec(row.get(field))
            if a is not None or b is not None:
                prev[field] = str((abs(a) if a is not None else Decimal("0")) + (abs(b) if b is not None else Decimal("0")))
        pv = prev.get("valuation") if isinstance(prev.get("valuation"), dict) else {}
        nv = row.get("valuation") if isinstance(row.get("valuation"), dict) else {}
        for field in ("cost", "value"):
            a = pv.get(field)
            b = nv.get(field)
            da = _real_total_cost(a) if field == "cost" else _dec(a)
            db = _real_total_cost(b) if field == "cost" else _dec(b)
            if da is not None and db is not None:
                pv[field] = str(da + db)
            elif field == "cost":
                pv.pop(field, None)
            elif da is not None or db is not None:
                pv[field] = str((da or Decimal("0")) + (db or Decimal("0")))
        if isinstance(prev.get("valuation"), dict):
            prev["valuation"] = pv
        if row.get("transactions"):
            prev["transactions"] = list(prev.get("transactions") or []) + list(row.get("transactions") or [])
    return merged


def _opening_quality(*, cost_known: bool) -> dict[str, bool]:
    """Flags for an opening balance (see core/ledger/quality.py).

    The amount stored is the statement's market value unless it reported a real total cost
    (including for an ETF listed under mutual funds), and the trade date is the statement date,
    never the purchase date.
    """
    return {"cost_known": cost_known, "acquired_known": False}


def _normalize_amc(amc: str | None) -> str:
    collapsed = " ".join(str(amc or "").split()).strip()
    if not collapsed or collapsed.upper() == "UNKNOWN":
        return "Mutual Fund"
    return collapsed


def _parse_date(val: str | date | None) -> date | None:
    if val is None:
        return None
    if isinstance(val, date):
        return val
    s = str(val).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return date.fromisoformat(s)


def _dec(val: object, default: Decimal = Decimal("0")) -> Decimal:
    if val is None or val == "":
        return default
    try:
        d = Decimal(str(val))
    except InvalidOperation:
        return default
    return d if d.is_finite() else default


def _infer_plan_option(name: str) -> tuple[str, str]:
    low = name.lower()
    plan = "direct" if "direct" in low else ("regular" if "regular" in low else "direct")
    option = "idcw" if ("idcw" in low or "dividend" in low) else "growth"
    return plan, option


def _allocate_proportional(total: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Allocate `total` across `weights` quantized to 0.01 with exact remainder conservation."""
    n = len(weights)
    if n == 0 or total <= Decimal("0"):
        return [Decimal("0")] * n
    weight_sum = sum(weights, Decimal("0"))
    out: list[Decimal] = []
    rem = total
    for idx, w in enumerate(weights):
        if idx == n - 1:
            out.append(rem.quantize(Decimal("0.01")))
        else:
            share = (
                (total * w / weight_sum).quantize(Decimal("0.01"))
                if weight_sum > Decimal("0")
                else (total / Decimal(n)).quantize(Decimal("0.01"))
            )
            share = min(share, rem)
            out.append(share)
            rem -= share
    return out


def _as_dict(raw_obj: Any) -> dict[str, Any]:
    if isinstance(raw_obj, dict):
        return raw_obj
    if hasattr(raw_obj, "model_dump"):
        return raw_obj.model_dump(by_alias=True)
    return dict(raw_obj)


def _enum_name(val: Any) -> str:
    if hasattr(val, "name"):
        return str(val.name).upper()
    return str(val or "").split(".")[-1].upper()


def _parse_demat_cas(cas_data: dict[str, Any], file_type: str) -> ParsedStatement:
    """Parse NSDL or CDSL consolidated demat CAS PDF data."""
    source_kind = "cas_cdsl" if "CDSL" in file_type else "cas_nsdl"
    stmt_period = cas_data.get("statement_period") or {}
    cov_start = _parse_date(stmt_period.get("from") or stmt_period.get("from_"))
    cov_end = _parse_date(stmt_period.get("to")) or today_ist()
    inv_info = cas_data.get("investor_info") or {}
    inv_name = str(inv_info.get("name") or "").strip()

    accounts_by_key: dict[str, ParsedAccount] = {}
    instruments: dict[str, ParsedInstrument] = {}
    events: list[ParsedEvent] = []
    snapshots: list[ParsedSnapshot] = []
    warnings: list[str] = list(cas_data.get("parse_warnings") or [])
    seen_occ_by_acc: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    with MFISINDb() as isin_db:
        for acc in cas_data.get("accounts") or []:
            dp_id = str(acc.get("dp_id") or "").strip()
            client_id = str(acc.get("client_id") or "").strip()
            acc_name = str(acc.get("name") or "").strip()
            acc_type = str(acc.get("type") or file_type or "NSDL").upper()
            raw_equities = acc.get("equities") or []
            raw_mutual_funds = acc.get("mutual_funds") or []
            raw_bonds = acc.get("bonds") or []
            equities = _merge_isin_rows(
                raw_equities,
                qty_key="num_shares",
                value_key="value",
                price_key="price",
            )
            mutual_funds = _merge_isin_rows(
                raw_mutual_funds,
                qty_key="balance",
                value_key="value",
                price_key="nav",
                cost_key="total_cost",
            )
            bonds = _merge_isin_rows(
                raw_bonds,
                qty_key="num_bonds",
                value_key="value",
                price_key="market_price",
            )
            listing_complete = (
                not cas_data.get("parse_warnings")
                and _holding_rows_complete(raw_equities, "num_shares")
                and _holding_rows_complete(raw_mutual_funds, "balance")
                and _holding_rows_complete(raw_bonds, "num_bonds")
            )

            owners = acc.get("owners") or []
            holder_names = tuple(str(o.get("name") or "").strip() for o in owners if o.get("name"))
            if not holder_names and inv_name:
                holder_names = (inv_name,)
            first_pan = (
                clean_pan(owners[0].get("PAN"), warnings)
                if owners and owners[0].get("PAN")
                else None
            )
            owner_pans = tuple(
                dict.fromkeys(
                    pan
                    for pan in (clean_pan(o.get("PAN")) for o in owners)
                    if pan
                )
            )
            holding_pattern = "joint" if len(owners) > 1 else "single"

            is_mf_folios_pseudo = (
                "MUTUAL FUND FOLIO" in acc_type
                or "MUTUAL FUND FOLIO" in acc_name.upper()
                or (not dp_id and not client_id and not equities and not bonds and bool(mutual_funds))
            )

            if is_mf_folios_pseudo:
                for mf in mutual_funds:
                    isin = str(mf.get("isin") or "").strip().upper()
                    if not isin:
                        continue
                    name = str(mf.get("name") or isin).strip()
                    amfi = str(mf.get("amfi") or "").strip() or None
                    scheme_type = mf.get("type") or None
                    rows = isin_db.direct_isin_lookup(isin)
                    etf_name = name
                    known_fof = False
                    if rows:
                        amfi = amfi or str(rows[0]["amfi_code"] or "") or None
                        scheme_type = scheme_type or rows[0]["type"]
                        local_name = str(rows[0]["name"] or name)
                        known_fof = bool(_FOF_NAME_RE.search(local_name))
                        etf_name = f"{local_name} {name}" if name and name != local_name else local_name
                    plan_t, opt_t = _infer_plan_option(name)
                    if isin not in instruments:
                        inst_kind = kind_for_isin(
                            "etf"
                            if is_etf_instrument(
                                kind="mutual_fund",
                                name=etf_name,
                                category=scheme_type,
                                isin=isin,
                                allow_plain_index_name=not rows,
                            )
                            else "mutual_fund",
                            isin,
                        )
                        instruments[isin] = ParsedInstrument(
                            instrument_key=isin,
                            kind=inst_kind,
                            isin=isin,
                            amfi_code=amfi,
                            ticker=None,
                            exchange="AMFI",
                            name=name,
                            category=scheme_type,
                            plan_type=plan_t,
                            option_type=opt_t,
                            metadata={"fund_of_funds": True} if known_fof else {},
                        )

                    folio_ext = normalize_folio(str(mf.get("folio") or "")) or "SOA-MF"
                    mf_acc_key = account_key("mf_folio", "Mutual Fund", folio_ext)
                    if mf_acc_key not in accounts_by_key:
                        accounts_by_key[mf_acc_key] = ParsedAccount(
                            account_key=mf_acc_key,
                            kind="mf_folio",
                            institution="Mutual Fund",
                            external_id=folio_ext,
                            detected_pan=first_pan,
                            holding_pattern=holding_pattern,
                            holder_names=holder_names,
                            holder_pans=owner_pans,
                            coverage_start=cov_start,
                            coverage_end=cov_end,
                        )

                    qty = abs(_dec(mf.get("balance")))
                    nav = abs(_dec(mf.get("nav")))
                    val = abs(_dec(mf.get("value")))
                    cost_given = _real_total_cost(mf.get("total_cost"))
                    cost = cost_given if cost_given is not None else val
                    avg_c = abs(_dec(mf.get("avg_cost"))) if mf.get("avg_cost") is not None else nav
                    if qty > Decimal("0"):
                        snapshots.append(
                            ParsedSnapshot(
                                account_key=mf_acc_key,
                                instrument_key=isin,
                                as_of=cov_end,
                                reported_units=qty,
                                reported_value=val if val > Decimal("0") else None,
                            )
                        )
                        dkey = compute_dedup_key(
                            event_type="OPENING_LOT",
                            instrument_key=isin,
                            trade_date=cov_end,
                            quantity=qty,
                            amount=cost,
                        )
                        occ = seen_occ_by_acc[mf_acc_key][dkey]
                        seen_occ_by_acc[mf_acc_key][dkey] += 1
                        events.append(
                            ParsedEvent(
                                account_key=mf_acc_key,
                                instrument_key=isin,
                                event_type="OPENING_LOT",
                                trade_date=cov_end,
                                settle_date=None,
                                quantity=qty,
                                price=avg_c,
                                amount=cost,
                                dedup_key=dkey,
                                occurrence_index=occ,
                                detail={
                                    "opening_balance_only": True,
                                    "demat_opening_balance": True,
                                    "soa_mf_from_demat_cas": True,
                                    **_opening_quality(cost_known=cost_given is not None),
                                },
                                description=f"SOA MF holding {name} (folio {folio_ext})",
                            )
                        )
                continue

            inst_label = "CDSL" if "CDSL" in acc_type or "CDSL" in file_type else "NSDL"
            ext_id = (
                normalize_demat_account(f"{dp_id}{client_id}")
                if (dp_id or client_id)
                else (acc_name or "DEMAT")
            )
            holdings_sum = (
                sum((abs(_dec(row.get("value"))) for row in equities), Decimal("0"))
                + sum((abs(_dec(row.get("value"))) for row in mutual_funds), Decimal("0"))
                + sum((abs(_dec(row.get("value"))) for row in bonds), Decimal("0"))
            )
            reported_balance = abs(_dec(acc.get("balance")))
            if source_kind == "cas_nsdl" or inst_label == "NSDL":
                if reported_balance - holdings_sum > Decimal("1.00"):
                    warnings.append(
                        f"{inst_label} Demat Account ({acc_name or ext_id}): the holdings read "
                        f"add up to ₹{holdings_sum} but the statement total is ₹{reported_balance}. "
                        "A holding row or a whole section may not have been read."
                    )
            elif (
                not equities
                and not mutual_funds
                and not bonds
                and reported_balance > Decimal("1.00")
            ):
                warnings.append(
                    f"{inst_label} Demat Account ({acc_name or ext_id}): the statement reports "
                    f"₹{reported_balance} but no holdings rows were read. "
                    "A holding row or a whole section may not have been read."
                )
            acc_key = account_key("demat", inst_label, ext_id)
            if acc_key not in accounts_by_key:
                accounts_by_key[acc_key] = ParsedAccount(
                    account_key=acc_key,
                    kind="demat",
                    institution=inst_label,
                    external_id=ext_id,
                    detected_pan=first_pan,
                    holding_pattern=holding_pattern,
                    holder_names=holder_names,
                    holder_pans=owner_pans,
                    coverage_start=cov_start,
                    coverage_end=cov_end,
                    listing_complete=listing_complete,
                )
            seen_occ = seen_occ_by_acc[acc_key]

            # 1. Demat Equities & ETFs
            for eq in equities:
                isin = str(eq.get("isin") or "").strip().upper()
                if not isin:
                    continue
                symbol = str(eq.get("symbol") or "").strip().upper() or None
                name = str(eq.get("name") or symbol or isin).strip()
                qty = abs(_dec(eq.get("num_shares")))
                price = abs(_dec(eq.get("price")))
                val = abs(_dec(eq.get("value")))
                kind = kind_for_isin(
                    "etf"
                    if is_etf_instrument(kind="equity", name=name, ticker=symbol, isin=isin)
                    else "equity",
                    isin,
                )

                if isin not in instruments:
                    instruments[isin] = ParsedInstrument(
                        instrument_key=isin,
                        kind=kind,
                        isin=isin,
                        amfi_code=None,
                        ticker=symbol,
                        exchange=str(eq.get("exchange") or "NSE").upper(),
                        name=name,
                    )
                if qty > Decimal("0"):
                    snapshots.append(
                        ParsedSnapshot(
                            account_key=acc_key,
                            instrument_key=isin,
                            as_of=cov_end,
                            reported_units=qty,
                            reported_value=val if val > Decimal("0") else None,
                        )
                    )
                    dkey = compute_dedup_key(
                        event_type="OPENING_LOT",
                        instrument_key=isin,
                        trade_date=cov_end,
                        quantity=qty,
                        amount=val,
                    )
                    occ = seen_occ[dkey]
                    seen_occ[dkey] += 1
                    events.append(
                        ParsedEvent(
                            account_key=acc_key,
                            instrument_key=isin,
                            event_type="OPENING_LOT",
                            trade_date=cov_end,
                            settle_date=None,
                            quantity=qty,
                            price=price,
                            amount=val,
                            dedup_key=dkey,
                            occurrence_index=occ,
                            detail={
                                "opening_balance_only": True,
                                "demat_opening_balance": True,
                                "broker_name": acc_name,
                                **_opening_quality(cost_known=False),
                            },
                            description=f"{inst_label} demat holding {name}",
                        )
                    )

            # 2. Demat-held Mutual Funds
            for mf in mutual_funds:
                isin = str(mf.get("isin") or "").strip().upper()
                if not isin:
                    continue
                name = str(mf.get("name") or isin).strip()
                amfi = str(mf.get("amfi") or "").strip() or None
                scheme_type = mf.get("type") or None
                rows = isin_db.direct_isin_lookup(isin)
                etf_name = name
                known_fof = False
                if rows:
                    amfi = amfi or str(rows[0]["amfi_code"] or "") or None
                    scheme_type = scheme_type or rows[0]["type"]
                    local_name = str(rows[0]["name"] or name)
                    known_fof = bool(_FOF_NAME_RE.search(local_name))
                    etf_name = f"{local_name} {name}" if name and name != local_name else local_name
                plan_t, opt_t = _infer_plan_option(name)
                if isin not in instruments:
                    inst_kind = kind_for_isin(
                        "etf"
                        if is_etf_instrument(
                            kind="mutual_fund",
                            name=etf_name,
                            category=scheme_type,
                            isin=isin,
                            allow_plain_index_name=not rows,
                        )
                        else "mutual_fund",
                        isin,
                    )
                    instruments[isin] = ParsedInstrument(
                        instrument_key=isin,
                        kind=inst_kind,
                        isin=isin,
                        amfi_code=amfi,
                        ticker=None,
                        exchange="AMFI",
                        name=name,
                        category=scheme_type,
                        plan_type=plan_t,
                        option_type=opt_t,
                        metadata={"fund_of_funds": True} if known_fof else {},
                    )
                qty = abs(_dec(mf.get("balance")))
                nav = abs(_dec(mf.get("nav")))
                val = abs(_dec(mf.get("value")))
                cost_given = _real_total_cost(mf.get("total_cost"))
                cost = cost_given if cost_given is not None else val
                avg_c = abs(_dec(mf.get("avg_cost"))) if mf.get("avg_cost") is not None else nav
                if qty > Decimal("0"):
                    snapshots.append(
                        ParsedSnapshot(
                            account_key=acc_key,
                            instrument_key=isin,
                            as_of=cov_end,
                            reported_units=qty,
                            reported_value=val if val > Decimal("0") else None,
                        )
                    )
                    dkey = compute_dedup_key(
                        event_type="OPENING_LOT",
                        instrument_key=isin,
                        trade_date=cov_end,
                        quantity=qty,
                        amount=cost,
                    )
                    occ = seen_occ[dkey]
                    seen_occ[dkey] += 1
                    events.append(
                        ParsedEvent(
                            account_key=acc_key,
                            instrument_key=isin,
                            event_type="OPENING_LOT",
                            trade_date=cov_end,
                            settle_date=None,
                            quantity=qty,
                            price=avg_c,
                            amount=cost,
                            dedup_key=dkey,
                            occurrence_index=occ,
                            detail={
                                "opening_balance_only": True,
                                "demat_opening_balance": True,
                                "broker_name": acc_name,
                                **_opening_quality(cost_known=cost_given is not None),
                            },
                            description=f"{inst_label} demat MF holding {name}",
                        )
                    )

            # 3. Demat Bonds / SGBs
            for bnd in bonds:
                isin = str(bnd.get("isin") or "").strip().upper()
                if not isin:
                    continue
                name = str(bnd.get("name") or isin).strip()
                qty = abs(_dec(bnd.get("num_bonds")))
                val = abs(_dec(bnd.get("value")))
                px = abs(_dec(bnd.get("market_price"))) or (
                    val / qty if qty > Decimal("0") else Decimal("0")
                )
                is_sgb = (
                    "SGB" in name.upper()
                    or "SOVEREIGN GOLD" in name.upper()
                    or isin.startswith("IN0020")
                )
                # A share or trust unit by its ISIN stays one in whatever section it is listed.
                is_share = isin_security_kind(isin) in ("share", "trust")
                if isin not in instruments:
                    instruments[isin] = ParsedInstrument(
                        instrument_key=isin,
                        kind=kind_for_isin(
                            "sgb" if is_sgb else "equity" if is_share else "custom", isin
                        ),
                        isin=isin,
                        amfi_code=None,
                        ticker=None,
                        exchange="NSE" if is_sgb or is_share else None,
                        name=name,
                    )
                if qty > Decimal("0"):
                    snapshots.append(
                        ParsedSnapshot(
                            account_key=acc_key,
                            instrument_key=isin,
                            as_of=cov_end,
                            reported_units=qty,
                            reported_value=val if val > Decimal("0") else None,
                        )
                    )
                    dkey = compute_dedup_key(
                        event_type="OPENING_LOT",
                        instrument_key=isin,
                        trade_date=cov_end,
                        quantity=qty,
                        amount=val,
                    )
                    occ = seen_occ[dkey]
                    seen_occ[dkey] += 1
                    events.append(
                        ParsedEvent(
                            account_key=acc_key,
                            instrument_key=isin,
                            event_type="OPENING_LOT",
                            trade_date=cov_end,
                            settle_date=None,
                            quantity=qty,
                            price=px,
                            amount=val,
                            dedup_key=dkey,
                            occurrence_index=occ,
                            detail={
                                "opening_balance_only": True,
                                "demat_opening_balance": True,
                                "broker_name": acc_name,
                                # The statement's own value/price, kept apart from any cost the
                                # user enters later (entering a cost never changes a price).
                                "statement_value": str(val) if val > Decimal("0") else "",
                                "statement_price": str(px) if px > Decimal("0") else "",
                                **_opening_quality(cost_known=False),
                            },
                            description=f"{inst_label} bond/SGB holding {name}",
                        )
                    )

    nps = cas_data.get("nps") or {}
    nps_schemes = nps.get("schemes") if isinstance(nps, dict) else None
    if not accounts_by_key:
        issuer = "CDSL" if source_kind == "cas_cdsl" else "NSDL"
        if nps_schemes:
            raise IngestionError(
                f"This {issuer} CAS PDF contains only NPS holdings. "
                "NPS holdings in a depositary CAS are not supported yet."
            )
        raise IngestionError(
            f"Could not read any accounts or holdings from this {issuer} CAS PDF. "
            "Its layout may not be supported, or its holdings pages could not be read. "
            "Download the statement again or import a CSV/tradebook instead."
        )

    if isinstance(nps, dict) and (nps.get("schemes") or []):
        warnings.append(
            f"NPS holdings ({len(nps['schemes'])} schemes) detected in Demat CAS; "
            "NPS ledger tracking is not yet supported and was skipped."
        )

    if any(e.detail.get("demat_opening_balance") for e in events):
        warnings.append(
            "Demat CAS statements contain closing holdings (no trade dates). "
            "A closing balance adds only the units not already explained by your other records and updates Reconcile."
        )

    return ParsedStatement(
        source_kind=source_kind,
        parser_version=PARSER_VERSION,
        accounts=list(accounts_by_key.values()),
        instruments=instruments,
        events=events,
        snapshots=snapshots,
        warnings=warnings,
    )


_ORIGINAL_READ_CAS_PDF = casparser.read_cas_pdf
_PASSWORD_MESSAGE = (
    "Incorrect or missing CAS PDF password. Enter the password or save it in Settings."
)


def parse_cas_pdf(data: bytes, *, password: str | None = None) -> ParsedStatement:
    """Parse CAMS/KFintech MF CAS or NSDL/CDSL Demat CAS PDF bytes in the limited child."""
    from chavanni.core.ingest.child_jobs import statement_from_jsonable
    from chavanni.core.ingest.limited_child import (
        PDF_CHILD_MEMORY_LIMIT,
        PDF_CHILD_MIN_MEMORY_LIMIT,
        PDF_CHILD_WALL_SECONDS,
        PDF_REFUSAL,
        run_limited_job,
    )

    if casparser.read_cas_pdf is not _ORIGINAL_READ_CAS_PDF:
        # Unit tests replace the CAS reader with a made-up model; no real PDF is read here.
        return _parse_cas_pdf_local(data, password=password)
    encoded = run_limited_job(
        "cas_pdf",
        data,
        password=password,
        refusal_message=PDF_REFUSAL,
        timeout=PDF_CHILD_WALL_SECONDS,
        memory_limit=PDF_CHILD_MEMORY_LIMIT,
        minimum_memory_limit=PDF_CHILD_MIN_MEMORY_LIMIT,
    )
    if not isinstance(encoded, dict):
        raise IngestionError(PDF_REFUSAL)
    try:
        return statement_from_jsonable(encoded)
    except Exception as exc:  # noqa: BLE001 - damaged child reply is one plain refusal
        raise IngestionError(PDF_REFUSAL) from exc


NAME = "cas_pdf"
_EXPLICIT_KINDS = frozenset({"cas", "cas_cams", "cas_kfintech", "cas_nsdl", "cas_cdsl"})


def detect(data: bytes, filename: str, source_kind: str | None = None) -> Detection | None:
    if source_kind is not None:
        if source_kind in _EXPLICIT_KINDS:
            return Detection(NAME, f"source_kind is '{source_kind}'", 1.0)
        return None
    if filename.lower().endswith(".pdf"):
        return Detection(NAME, "filename ends with .pdf", 0.9)
    if data.lstrip()[:5] == b"%PDF-":
        return Detection(NAME, "file starts with %PDF-", 0.9)
    return None


def parse(
    data: bytes,
    filename: str | None = None,
    password: str | None = None,
    source_kind: str | None = None,
) -> ParsedStatement:
    return parse_cas_pdf(data, password=password)


PARSER = Parser(NAME, detect, parse)


def _parse_cas_pdf_local(data: bytes, *, password: str | None = None) -> ParsedStatement:
    """Parse the PDF bytes inside the limited child process."""
    if password and "\x00" in password:
        raise PasswordRequiredError(_PASSWORD_MESSAGE)
    try:
        raw_obj = casparser.read_cas_pdf(io.BytesIO(data), password=password or "", output="dict")
    except IncorrectPasswordError as exc:
        raise PasswordRequiredError(_PASSWORD_MESSAGE) from exc
    except (CASParseError, ParserException, ValueError, RuntimeError) as exc:
        raise IngestionError(f"Could not parse CAS PDF: {exc}") from exc
    cas_data = _as_dict(raw_obj)
    file_type = _enum_name(cas_data.get("file_type") or "CAMS")

    if "accounts" in cas_data or file_type in ("NSDL", "CDSL"):
        return _parse_demat_cas(cas_data, file_type)

    source_kind = "cas_kfintech" if "KFIN" in file_type else "cas_cams"
    cas_type = _enum_name(cas_data.get("cas_type") or "")
    is_summary = "SUMMARY" in cas_type

    stmt_period = cas_data.get("statement_period") or {}
    cov_start = _parse_date(stmt_period.get("from") or stmt_period.get("from_"))
    cov_end = _parse_date(stmt_period.get("to"))
    inv_info = cas_data.get("investor_info") or {}
    inv_name = str(inv_info.get("name") or "").strip()

    accounts_by_key: dict[str, ParsedAccount] = {}
    instruments: dict[str, ParsedInstrument] = {}
    events: list[ParsedEvent] = []
    snapshots: list[ParsedSnapshot] = []
    warnings: list[str] = list(cas_data.get("parse_warnings") or [])
    seen_occ_by_acc: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    if is_summary:
        warnings.append(
            "This is a SUMMARY CAS (closing balances only, no transaction history). "
            "A closing balance adds only the units not already explained by your other records and updates Reconcile; upload a DETAILED CAS for accurate FIFO lots and capital gains."
        )

    folios = cas_data.get("folios") or []
    with MFISINDb() as isin_db:
        for folio in folios:
            folio_no = normalize_folio(str(folio.get("folio") or ""))
            if not folio_no:
                continue
            amc = _normalize_amc(folio.get("amc"))
            pan = clean_pan(folio.get("PAN"), warnings)
            folio_holder = str(folio.get("name") or inv_name or "").strip()
            holder_names = (folio_holder,) if folio_holder else ()
            raw_folio_owners = folio.get("owners") or []
            folio_pans = tuple(
                dict.fromkeys(
                    p
                    for p in [
                        pan,
                        *(
                            clean_pan(o.get("PAN"))
                            for o in raw_folio_owners
                            if isinstance(o, dict)
                        ),
                    ]
                    if p
                )
            )
            joint_hint = (
                "joint"
                if (
                    "joint" in folio_holder.lower()
                    or "either or survivor" in folio_holder.lower()
                    or len(folio.get("owners") or []) > 1
                )
                else "single"
            )

            acc_key = account_key("mf_folio", amc, folio_no)
            if acc_key not in accounts_by_key:
                accounts_by_key[acc_key] = ParsedAccount(
                    account_key=acc_key,
                    kind="mf_folio",
                    institution=amc,
                    external_id=folio_no,
                    detected_pan=pan,
                    holding_pattern=joint_hint,
                    holder_names=holder_names,
                    holder_pans=folio_pans,
                    coverage_start=cov_start,
                    coverage_end=cov_end,
                )
            else:
                accounts_by_key[acc_key] = merge_folio_account(
                    accounts_by_key[acc_key],
                    detected_pan=pan,
                    holding_pattern=joint_hint,
                    holder_names=holder_names,
                    holder_pans=folio_pans,
                    coverage_start=cov_start,
                    coverage_end=cov_end,
                )
            seen_occ = seen_occ_by_acc[acc_key]

            for scheme in _merge_scheme_rows(folio.get("schemes") or []):
                scheme_name = " ".join(str(scheme.get("scheme") or "").split()).strip()
                isin = (str(scheme.get("isin") or "").strip().upper() or None)
                amfi = str(scheme.get("amfi")).strip() if scheme.get("amfi") else None
                scheme_type = scheme.get("type") or None

                rows = isin_db.direct_isin_lookup(isin) if isin else []
                etf_name = scheme_name
                known_fof = False
                if rows:
                    amfi = amfi or str(rows[0]["amfi_code"] or "") or None
                    scheme_type = scheme_type or rows[0]["type"]
                    local_name = str(rows[0]["name"] or scheme_name)
                    known_fof = bool(_FOF_NAME_RE.search(local_name))
                    etf_name = (
                        f"{local_name} {scheme_name}"
                        if scheme_name and scheme_name != local_name
                        else local_name
                    )

                if not isin and not amfi and not scheme_name:
                    warnings.append(f"Skipped unnamed scheme without ISIN/AMFI in folio {folio_no}.")
                    continue
                inst_key = isin or f"MF:{amfi or re.sub(r'\s+', '_', scheme_name.upper())}"
                plan_type, option_type = _infer_plan_option(scheme_name)
                if inst_key not in instruments:
                    inst_kind = kind_for_isin(
                        "etf"
                        if is_etf_instrument(
                            kind="mutual_fund",
                            name=etf_name,
                            category=scheme_type,
                            isin=isin,
                            allow_plain_index_name=not rows,
                        )
                        else "mutual_fund",
                        isin,
                    )
                    instruments[inst_key] = ParsedInstrument(
                        instrument_key=inst_key,
                        kind=inst_kind,
                        isin=isin,
                        amfi_code=amfi,
                        ticker=None,
                        exchange="AMFI",
                        name=scheme_name,
                        amc=amc,
                        category=scheme_type,
                        plan_type=plan_type,
                        option_type=option_type,
                        metadata={"fund_of_funds": True} if known_fof else {},
                    )

                txns = scheme.get("transactions") or []
                stamp_by_date: dict[date, Decimal] = defaultdict(Decimal)
                stt_by_date: dict[date, Decimal] = defaultdict(Decimal)
                # Entries: [txn_dict, mapped_event_type, raw_type, trade_date, signed_units, signed_amt, cancelled]
                staged: list[list[Any]] = []

                for txn in txns:
                    t_date = _parse_date(txn.get("date"))
                    if t_date is None:
                        continue
                    raw_type = txn.get("type") or "UNKNOWN"
                    if isinstance(raw_type, TransactionType):
                        raw_type_str = raw_type.name
                    else:
                        raw_type_str = _enum_name(raw_type)

                    signed_units = _dec(txn.get("units"))
                    signed_amt = _dec(txn.get("amount"))
                    abs_amt = abs(signed_amt)

                    if raw_type_str == "STAMP_DUTY_TAX":
                        stamp_by_date[t_date] += abs_amt
                        continue
                    if raw_type_str == "STT_TAX":
                        stt_by_date[t_date] += abs_amt
                        continue
                    if raw_type_str in ("TDS_TAX", "MISC", "UNKNOWN"):
                        continue

                    if raw_type_str == "REVERSAL" or (
                        TXN_MAP.get(raw_type_str)
                        in ("BUY", "DIVIDEND_REINVEST", "SWITCH_IN", "SWITCH_IN_MERGER")
                        and signed_units < Decimal("0")
                    ):
                        matched_idx: int | None = None
                        for idx in range(len(staged) - 1, -1, -1):
                            prev = staged[idx]
                            if prev[6]:
                                continue
                            prev_raw = prev[2]
                            prev_units: Decimal = prev[4]
                            prev_amt: Decimal = prev[5]
                            if prev_units == -signed_units and (
                                abs(prev_amt) == abs_amt
                                or (prev_raw == "BONUS" and abs_amt == Decimal("0"))
                            ):
                                matched_idx = idx
                                break
                        if matched_idx is not None:
                            staged[matched_idx][6] = True
                            warnings.append(
                                f"Matched and cancelled {raw_type_str} on {t_date.isoformat()} in folio {folio_no} ({scheme_name})."
                            )
                        else:
                            rev_mapped = "TRANSFER_OUT" if signed_units < Decimal("0") else "TRANSFER_IN"
                            warnings.append(
                                f"Unmatched {raw_type_str} ({signed_units} units) on {t_date.isoformat()} in folio {folio_no} "
                                f"recorded as non-taxable {rev_mapped}."
                            )
                            staged.append(
                                [txn, rev_mapped, "REVERSAL", t_date, signed_units, signed_amt, False]
                            )
                        continue

                    mapped = TXN_MAP.get(raw_type_str)
                    if not mapped:
                        warnings.append(
                            f"Skipped unsupported CAS transaction type {raw_type_str} in folio {folio_no}"
                        )
                        continue
                    if raw_type_str == "SWITCH_IN_MERGER":
                        warnings.append(
                            f"Scheme merger allotment (SWITCH_IN_MERGER) on {t_date.isoformat()} in folio {folio_no}: "
                            "verify original acquisition date/cost if merging from a pre-existing scheme."
                        )
                    staged.append(
                        [txn, mapped, raw_type_str, t_date, signed_units, signed_amt, False]
                    )

                active_txns = [s for s in staged if not s[6]]

                # Group indices by date for proportional stamp duty & STT allocation
                buy_indices_by_date: dict[date, list[int]] = defaultdict(list)
                sell_indices_by_date: dict[date, list[int]] = defaultdict(list)
                for idx, entry in enumerate(active_txns):
                    _, mapped, _, t_date, signed_units, _, _ = entry
                    if abs(signed_units) == Decimal("0") and mapped != "DIVIDEND":
                        continue
                    if mapped in ("BUY", "DIVIDEND_REINVEST", "SWITCH_IN", "SWITCH_IN_MERGER"):
                        buy_indices_by_date[t_date].append(idx)
                    elif mapped in ("SELL", "SWITCH_OUT"):
                        sell_indices_by_date[t_date].append(idx)

                stamp_alloc: dict[int, Decimal] = {}
                for t_date, total_stamp in stamp_by_date.items():
                    idxs = buy_indices_by_date.get(t_date, [])
                    if total_stamp > Decimal("0") and idxs:
                        weights = [abs(_dec(active_txns[i][0].get("amount"))) for i in idxs]
                        for i, share in zip(idxs, _allocate_proportional(total_stamp, weights), strict=True):
                            stamp_alloc[i] = share

                stt_alloc: dict[int, Decimal] = {}
                for t_date, total_stt in stt_by_date.items():
                    idxs = sell_indices_by_date.get(t_date, [])
                    if total_stt > Decimal("0") and idxs:
                        weights = [abs(_dec(active_txns[i][0].get("amount"))) for i in idxs]
                        for i, share in zip(idxs, _allocate_proportional(total_stt, weights), strict=True):
                            stt_alloc[i] = share

                emitted_for_scheme = 0
                for idx, (txn, mapped, raw_type_str, t_date, signed_units, signed_amt, _) in enumerate(active_txns):
                    units = abs(signed_units)
                    amt = abs(signed_amt)
                    nav = abs(_dec(txn.get("nav")))
                    if mapped == "DIVIDEND":
                        if signed_amt < Decimal("0"):
                            warnings.append(
                                f"Skipped negative dividend payout ({signed_amt}) on {t_date.isoformat()} in folio {folio_no}."
                            )
                            continue
                        if amt == Decimal("0") and units == Decimal("0"):
                            continue
                    elif units == Decimal("0"):
                        if amt > Decimal("0") and raw_type_str == "REVERSAL":
                            warnings.append(
                                f"Skipped zero-unit cash-only reversal ({signed_amt}) on {t_date.isoformat()} in folio {folio_no}."
                            )
                        continue

                    fees = stamp_alloc.get(idx, Decimal("0"))
                    detail: dict[str, Any] = {"description": str(txn.get("description") or "")}
                    if raw_type_str == "BONUS":
                        detail["bonus_credit"] = True
                    if raw_type_str == "SWITCH_OUT_MERGER":
                        detail["merger"] = True
                    if raw_type_str == "SWITCH_IN_MERGER":
                        detail.update(cost_known=False, acquired_known=False)
                    if raw_type_str == "SEGREGATION":
                        # The old cost is split between the main and segregated units by NAV, which
                        # the app does not do yet; without an amount the cost is unknown, and the
                        # purchase date is inherited from the main fund in replay when it is known.
                        detail["acquired_known"] = False
                        if amt <= Decimal("0"):
                            detail["cost_known"] = False
                    if raw_type_str in ("GIFT_IN", "GIFT_OUT"):
                        detail["transfer_reason"] = "gift"
                    elif raw_type_str in ("TRANSMISSION_IN", "TRANSMISSION_OUT"):
                        detail["transfer_reason"] = "transmission"
                    if raw_type_str in ("GIFT_IN", "TRANSMISSION_IN"):
                        # A gift/transmission is acquired from the previous owner: the statement
                        # amount and date are not their cost and holding period (#24).
                        detail.update(cost_known=False, acquired_known=False)
                        warnings.append(
                            f"{raw_type_str} on {t_date.isoformat()} in folio {folio_no}: the cost and purchase date belong to the previous owner; enter them until then they are unknown."
                        )
                    if raw_type_str == "REVERSAL":
                        detail["cas_reversal"] = True
                    if idx in stt_alloc and stt_alloc[idx] > Decimal("0"):
                        detail["stt"] = str(stt_alloc[idx])

                    dkey = compute_dedup_key(
                        event_type=mapped,
                        instrument_key=inst_key,
                        trade_date=t_date,
                        quantity=units,
                        amount=amt,
                    )
                    occ = seen_occ[dkey]
                    seen_occ[dkey] += 1
                    events.append(
                        ParsedEvent(
                            account_key=acc_key,
                            instrument_key=inst_key,
                            event_type=mapped,
                            trade_date=t_date,
                            settle_date=None,
                            quantity=units,
                            price=nav,
                            amount=amt,
                            fees=fees,
                            dedup_key=dkey,
                            occurrence_index=occ,
                            detail=detail,
                            description=detail["description"],
                        )
                    )
                    emitted_for_scheme += 1

                close_units = scheme.get("close")
                val_obj = scheme.get("valuation") or {}
                raw_val_date = _parse_date(val_obj.get("date"))
                if raw_val_date == date(1970, 1, 1) and cov_end is not None:
                    raw_val_date = cov_end
                snap_date = raw_val_date or cov_end

                if is_summary and emitted_for_scheme == 0 and close_units is not None and snap_date is not None:
                    close_dec = abs(_dec(close_units))
                    if close_dec > Decimal("0"):
                        val_amt = abs(_dec(val_obj.get("value")))
                        summary_cost = _real_total_cost(val_obj.get("cost"))
                        cost_amt = summary_cost if summary_cost is not None else val_amt
                        nav_val = abs(_dec(val_obj.get("nav"))) or (
                            (cost_amt / close_dec) if close_dec > Decimal("0") else Decimal("0")
                        )
                        dkey = compute_dedup_key(
                            event_type="OPENING_LOT",
                            instrument_key=inst_key,
                            trade_date=snap_date,
                            quantity=close_dec,
                            amount=cost_amt,
                        )
                        occ = seen_occ[dkey]
                        seen_occ[dkey] += 1
                        events.append(
                            ParsedEvent(
                                account_key=acc_key,
                                instrument_key=inst_key,
                                event_type="OPENING_LOT",
                                trade_date=snap_date,
                                settle_date=None,
                                quantity=close_dec,
                                price=nav_val,
                                amount=cost_amt,
                                dedup_key=dkey,
                                occurrence_index=occ,
                                detail={
                                    "opening_balance_only": True,
                                    "summary_cas": True,
                                    **_opening_quality(cost_known=summary_cost is not None),
                                },
                                description=f"Summary CAS opening balance {scheme_name}",
                            )
                        )

                if close_units is not None and snap_date is not None:
                    snapshots.append(
                        ParsedSnapshot(
                            account_key=acc_key,
                            instrument_key=inst_key,
                            as_of=snap_date,
                            reported_units=abs(_dec(close_units)),
                            reported_value=(
                                abs(_dec(val_obj.get("value")))
                                if val_obj.get("value") is not None
                                else None
                            ),
                        )
                    )

    return ParsedStatement(
        source_kind=source_kind,
        parser_version=PARSER_VERSION,
        accounts=list(accounts_by_key.values()),
        instruments=instruments,
        events=events,
        snapshots=snapshots,
        warnings=warnings,
    )
