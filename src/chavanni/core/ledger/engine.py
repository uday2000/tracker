"""Pure-Python Decimal ledger loader, FIFO lot replay, holdings valuation, and reconciliation."""

from __future__ import annotations

import json
import re
import sqlite3
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import (
    ROUND_FLOOR,
    ROUND_HALF_UP,
    Decimal,
    InvalidOperation,
    localcontext,
)
from fractions import Fraction
from typing import Any, cast

from chavanni.core.account_labels import account_label as format_account_label
from chavanni.core.clock import to_ist_date, today_ist
from chavanni.core.ledger.account_links import (
    AccountLinks,
    LinkReplayPlan,
    account_links,
    link_replay_plan,
)
from chavanni.core.ledger.account_links import account_role as _account_role
from chavanni.core.ledger.action_rows import ACTION_WORDS_RE, settle_replaced_share_rows
from chavanni.core.ledger.fmv_2018 import listed_fmv_for_isin
from chavanni.core.ledger.isin_history import link_resolution
from chavanni.core.ledger.models import (
    HUNDRED,
    ONE,
    ZERO,
    Account,
    BonusEffect,
    CashBalanceState,
    ClosedLotMatch,
    CorporateAction,
    FyInterestSplit,
    HoldingSummary,
    ImportCoverage,
    Instrument,
    Ledger,
    LedgerEvent,
    MfHoldingRow,
    OpenLot,
    PanInfo,
    PricePoint,
    ReconcileAccountPart,
    ReconcileRow,
    ReplayResult,
    SchemeClassRow,
    ShareActionEffect,
    SpeculativeMatch,
    StatementAccountList,
    StatementSnapshot,
    UnmatchedDisposal,
    UnmatchedSale,
    bonus_lot_id,
    is_demat_security,
)
from chavanni.core.ledger.moves import (
    CarriedSlice,
    EventPairMatches,
    acquisition_transfer_rules,
    build_matched_moves,
    carried_incoming_lots,
    incoming_main_lot,
    lot_order_key,
    lot_queue_date,
    lot_sell_order_key,
    move_matches,
    order_replay_groups,
)
from chavanni.core.ledger.moves import match_fund_mergers as match_fund_mergers
from chavanni.core.ledger.moves import match_own_transfers as match_own_transfers
from chavanni.core.ledger.quality import (
    ACQUIRED_ON_KEY,
    COST_KNOWN_KEY,
    CUSTOM_VALUE_ORDER_KEY,
    ENTERED_FOR_UNITS_KEY,
    KNOWN,
    OPENING_BONUS_UNVERIFIED_NOTE,
    OPENING_PARTIAL_NOTE,
    SEGREGATION_COST_RULE_ID,
    UNKNOWN_ORDER_BEFORE_STATEMENT_NOTE,
    UNMATCHED_SALE_NOTE,
    USER_ENTERED_COST_KEY,
    AcquisitionFacts,
    acquisition_facts,
    entered_units_mismatch_note,
    fmv_2018_value_for_instrument,
    folio_broker_overlaps,
    folio_covers,
    folio_exactness,
    is_opening_balance,
    segregation_inherited_date,
    segregation_parent_instrument,
    validated_custom_value_order,
    validated_detail_number,
)
from chavanni.core.ledger.sale_order import (
    Companies,
    InDoubt,
    SaleBook,
    SaleSlice,
    StatementUnits,
    _split,
    _unknown,
    arrival_id,
    join_slices,
    keep_sold_units_undated,
    mark_sales_before_statements,
    mark_undated_still_held,
    put_oldest_first,
    statement_not_before,
)
from chavanni.core.ledger.scope import instruments_that_matter
from chavanni.core.ledger.settlement import (
    DEPOSITORY_ACCOUNT_KINDS,
    DEPOSITORY_TXN_KEY,
    KIND_MARKET,
    KIND_UNKNOWN,
    SETTLEMENT_WINDOW_DAYS,
    account_order_key,
    apply_settlement,
    classify_narration,
    default_lot_key,
    depository_side,
    event_content_hash,
    event_source_natural_key,
    is_depository_row,
    is_market_sale,
    produced_lot_key,
    safe_row_index,
)
from chavanni.core.sgb import EXCHANGE_PRICE_SOURCES, clean_sgb_exchange_prices
from chavanni.core.tax.bonus_stripping import (
    BonusTransferTracker,
    PendingBonusUpdate,
    StatementBonusCredit,
    _claim_statement_credit,
    add_months,
    apply_bonus_stripping_day,
    bonus_cost_adjustment_note,
    effective_record_date,
    is_statement_bonus_credit_event,
    statement_bonus_credit_action,
    updated_bonus_cost_adjustment_note,
)
from chavanni.core.tax.fund_class import (
    SOURCE_GUESS,
    SOURCE_KIND,
    SOURCE_USER,
    FundClass,
    automatic_class,
    requires_manual_tax,
)

# See docs/tax-rules.md#epf-taxable-interest
EPF_TAXABLE_THRESHOLD = Decimal("250000")
# The second proviso to s.10(12) / Rule 277(3)(d): ₹5,00,000 where the employer makes no
# contribution to the fund in that year. Used only when every contribution of the fund year has
# both amounts recorded and the employer part is zero in all of them (issue #63).
EPF_TAXABLE_THRESHOLD_NO_EMPLOYER = Decimal("500000")
# Only the person's own contributions made on or after 1 April 2021 enter the threshold and the
# taxable account; earlier contributions are wholly in the non-taxable account.
EPF_TAXABLE_START = date(2021, 4, 1)
EPF_EMPLOYEE_KEY = "employee_amount"
EPF_EMPLOYER_KEY = "employer_amount"
EPF_TAXABLE_CORPUS_KEY = "taxable_corpus"


def _epf_nonneg_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = Decimal(text)
    except InvalidOperation:
        return None
    if not parsed.is_finite() or parsed < ZERO:
        return None
    return parsed


def _epf_contribution_parts(ev: LedgerEvent) -> tuple[Decimal, Decimal, bool]:
    """(employee, employer, employee_recorded) for one EPF contribution.

    Where the split is incomplete, the whole amount is treated as the person's own contribution
    (the reading that does not understate tax); the data-quality model marks such a split as
    estimated. No arbitrary employee/employer split is invented.
    """
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    emp = _epf_nonneg_decimal(detail.get(EPF_EMPLOYEE_KEY)) if EPF_EMPLOYEE_KEY in detail else None
    emplr = (
        _epf_nonneg_decimal(detail.get(EPF_EMPLOYER_KEY))
        if EPF_EMPLOYER_KEY in detail
        else None
    )
    total = ev.amount
    if emp is not None and emplr is not None:
        return emp, emplr, True
    if emp is not None:
        return emp, max(ZERO, total - emp), True
    if emplr is not None:
        return max(ZERO, total - emplr), emplr, False
    return total, ZERO, False


def _epf_fund_year_has_no_employer(evs: Sequence[LedgerEvent]) -> dict[str, bool]:
    """Whether every contribution of each fund year says both amounts and employer part is 0.

    Only fund years from FY 2021-22 on are considered. A contribution without both amounts
    recorded, or with any employer part, makes the whole year use the ₹2,50,000 threshold. The
    scan sees the whole year before replay so a later contribution changes the year's earlier
    entries too (docs/tax-rules.md#epf-taxable-interest, issue #63).
    """
    out: dict[str, bool] = {}
    for ev in evs:
        if ev.event_type not in ("CONTRIBUTION", "BUY") or ev.trade_date < EPF_TAXABLE_START:
            continue
        fy = indian_fy(ev.trade_date)
        detail = ev.detail if isinstance(ev.detail, dict) else {}
        emp = _epf_nonneg_decimal(detail.get(EPF_EMPLOYEE_KEY)) if EPF_EMPLOYEE_KEY in detail else None
        emplr = (
            _epf_nonneg_decimal(detail.get(EPF_EMPLOYER_KEY))
            if EPF_EMPLOYER_KEY in detail
            else None
        )
        both = emp is not None and emplr is not None
        zero = both and emplr == ZERO
        out[fy] = out.get(fy, True) and zero
    return out

def _epf_phase(ev: LedgerEvent) -> int:
    """Same-day EPF order: opening, contribution, interest credit, withdrawal, valuation."""
    if ev.event_type == "OPENING_LOT":
        return 0
    if ev.event_type in ("CONTRIBUTION", "BUY"):
        return 1
    if ev.event_type == "INTEREST":
        return 2
    if ev.event_type in ("WITHDRAWAL", "SELL", "REDEMPTION"):
        return 3
    if ev.event_type == "VALUATION":
        return 4
    return 5


def _epf_local_order_key(ledger: Ledger, ev: LedgerEvent) -> tuple[object, ...]:
    """Same-day order for one EPF/PPF account.

    Contributions, interest and withdrawals keep their content order. Two stated balances
    (`VALUATION`) on one day count in the order they were entered or imported: the last one is
    the balance on that day (issue #138).
    """
    acc = ledger.accounts.get(ev.account_id)
    phase = _epf_phase(ev)
    if phase == 4:
        return (ev.trade_date, phase, 0, ev.id, "")
    return (ev.trade_date, phase, 1, 0, event_content_hash(ev, acc))


def _provident_same_day_note(day: date, rows: Sequence[LedgerEvent]) -> str:
    ordered = sorted(rows, key=lambda e: e.id)
    winner = ordered[-1]
    losers = ", ".join(_plain_decimal_text(e.amount) for e in ordered[:-1])
    return (
        f"Stated balances on {day.isoformat()}: {_plain_decimal_text(winner.amount)} "
        f"(last entered or imported) counts; {losers} "
        f"{'is' if len(ordered) == 2 else 'are'} ignored."
    )


def provident_valuation_note(ledger: Ledger, ev: LedgerEvent) -> str | None:
    """The note on one of two or more stated EPF/PPF balances on the same day."""
    if ev.event_type != "VALUATION":
        return None
    inst = ledger.instruments.get(ev.instrument_id)
    if inst is None or inst.kind not in ("epf", "ppf"):
        return None
    rows = [
        e
        for e in ledger.events
        if e.event_type == "VALUATION"
        and e.account_id == ev.account_id
        and e.instrument_id == ev.instrument_id
        and e.trade_date == ev.trade_date
        and e.trade_date <= ledger.as_of
    ]
    if len(rows) < 2:
        return None
    return _provident_same_day_note(ev.trade_date, rows)


def _epf_account_content(ledger: Ledger, key: tuple[int, int]) -> tuple[object, ...]:
    account_id, instrument_id = key
    acc = ledger.accounts.get(account_id)
    inst = ledger.instruments.get(instrument_id)
    return (
        acc.kind if acc is not None else "",
        acc.institution if acc is not None else "",
        acc.external_id if acc is not None else "",
        acc.owner_pan if acc is not None else "",
        inst.kind if inst is not None else "",
        inst.name if inst is not None else "",
        inst.isin if inst is not None else "",
        inst.ticker if inst is not None else "",
    )


def _epf_person_key(ledger: Ledger, key: tuple[int, int]) -> tuple[str, object]:
    """EPF limit is per person (PAN), across every EPF account on record."""
    account_id, _instrument_id = key
    acc = ledger.accounts.get(account_id)
    pan = acc.owner_pan if acc is not None else None
    if pan:
        return ("pan", pan)
    return ("account", account_id)


def _epf_precompute(
    ledger: Ledger, keys: Sequence[tuple[int, int]], grouped: Mapping[tuple[int, int], list[LedgerEvent]]
) -> tuple[
    dict[int, tuple[Decimal, Decimal, Decimal]],
    dict[tuple[int, int], set[int]],
]:
    """Allocate the per-person annual employee threshold and find missing employee amounts.

    Runs once over every EPF account of a person in a date/phase/content order that does not depend
    on entry order, so a later contribution changes the same year's earlier threshold headroom and
    two accounts share one limit (docs/tax-rules.md#epf-taxable-interest).
    """
    by_person: dict[tuple[str, object], list[tuple[LedgerEvent, tuple[int, int]]]] = defaultdict(list)
    for key in keys:
        person = _epf_person_key(ledger, key)
        for ev in grouped[key]:
            by_person[person].append((ev, key))
    parts: dict[int, tuple[Decimal, Decimal, Decimal]] = {}
    missing_by_person: dict[tuple[str, object], set[int]] = {}
    for person, items in by_person.items():
        items.sort(
            key=lambda item: (
                item[0].trade_date,
                _epf_phase(item[0]),
                _epf_account_content(ledger, item[1]),
                event_content_hash(item[0], ledger.accounts.get(item[0].account_id)),
            )
        )
        employer_none_by_fy = _epf_fund_year_has_no_employer([ev for ev, _key in items])
        used: dict[str, Decimal] = {}
        missing: set[int] = set()
        for ev, _key in items:
            if ev.event_type not in ("CONTRIBUTION", "BUY"):
                continue
            if ev.trade_date < EPF_TAXABLE_START:
                parts[ev.id] = (ev.amount, ZERO, ZERO)
                continue
            detail = ev.detail if isinstance(ev.detail, dict) else {}
            if _epf_nonneg_decimal(detail.get(EPF_EMPLOYEE_KEY)) is None:
                missing.add(ev.id)
            emp, emplr, _recorded = _epf_contribution_parts(ev)
            fy = indian_fy(ev.trade_date)
            threshold = (
                EPF_TAXABLE_THRESHOLD_NO_EMPLOYER
                if employer_none_by_fy.get(fy, False)
                else EPF_TAXABLE_THRESHOLD
            )
            prev = used.get(fy, ZERO)
            headroom = max(ZERO, threshold - prev)
            emp_exempt = min(emp, headroom)
            emp_taxable = emp - emp_exempt
            used[fy] = prev + emp
            parts[ev.id] = (emp_exempt, emp_taxable, emplr)
        missing_by_person[person] = missing
    missing_by_key: dict[tuple[int, int], set[int]] = {}
    for key in keys:
        missing_by_key[key] = set(missing_by_person.get(_epf_person_key(ledger, key), set()))
    return parts, missing_by_key


ACQUISITION_EVENTS = frozenset(
    {
        "OPENING_LOT",
        "BUY",
        "DIVIDEND_REINVEST",
        "SWITCH_IN",
        "SWITCH_IN_MERGER",
        "SEGREGATION",
        "SGB_ISSUE",
        "TRANSFER_IN",
        "RSU_VEST",
    }
)
DISPOSAL_EVENTS = frozenset(
    {
        "SELL",
        "SWITCH_OUT",
        "SWITCH_OUT_MERGER",
        "REDEMPTION",
        "TRANSFER_OUT",
    }
)
# Events whose price is what the market (or the fund house) asked that day. A dividend's price is the
# amount per share, and an opening balance or transfer carries a cost, so neither values a holding.
MARKET_PRICE_EVENTS = frozenset(
    {
        "BUY",
        "SELL",
        "SWITCH_IN",
        "SWITCH_OUT",
        "REDEMPTION",
        "DIVIDEND_REINVEST",
        "SGB_ISSUE",
        "RSU_VEST",
    }
)
CASH_LEDGER_KINDS = frozenset({"epf", "ppf"})
# A custom asset is counted in units and valued from the newest price the person or a statement
# gave (a buy or sale price, a stated value or a statement price), never from money left over.
_CUSTOM_PRICE_EVENTS = frozenset({"BUY", "SELL", "REDEMPTION", "OPENING_LOT", "VALUATION"})
FY_RE = re.compile(r"^(\d{4})-(\d{2})$")


def indian_fy(d: date) -> str:
    """Return Indian FY string e.g. '2026-27' for a date."""
    start_year = d.year if d.month >= 4 else d.year - 1
    end_short = (start_year + 1) % 100
    return f"{start_year}-{end_short:02d}"


def fy_bounds(fy: str) -> tuple[date, date]:
    """Return (start_date, end_date) for an Indian FY like '2026-27'."""
    m = FY_RE.match(fy.strip())
    if not m:
        raise ValueError(f"Invalid Indian FY '{fy}'; expected YYYY-YY (e.g. 2026-27).")
    start_year = int(m.group(1))
    end_short = int(m.group(2))
    if end_short != (start_year + 1) % 100:
        raise ValueError(f"Invalid Indian FY '{fy}'; end year does not follow start year.")
    return date(start_year, 4, 1), date(start_year + 1, 3, 31)


def _dec(val: str | None, default: Decimal = ZERO) -> Decimal:
    if val is None or val == "":
        return default
    return Decimal(val)


def _json_obj(raw: str | None) -> dict[str, Any]:
    if not raw or raw == "{}":
        return {}
    return json.loads(raw)


def load_ledger(
    conn: sqlite3.Connection,
    as_of: date | None = None,
    *,
    instrument_ids: list[int] | tuple[int, ...] | set[int] | None = None,
) -> Ledger:
    """Load all facts and reference data as of `as_of` in a single read transaction.

    ISIN links are resolved here, once: every stored instrument in a link group is read as its
    surviving instrument. Ledger rows, snapshots, prices, 2018 values, actions and classification
    entries stay where they were stored; this function maps them to the survivor.

    `instrument_ids` is an optional internal filter for snapshot captures; it never changes the
    result for the selected instruments.
    """
    effective_as_of = as_of or today_ist()
    as_of_iso = effective_as_of.isoformat()
    resolution = link_resolution(conn)

    has_target_actions = (
        conn.execute(
            "SELECT 1 FROM corporate_actions WHERE retired_at IS NULL "
            "AND new_instrument_id IS NOT NULL LIMIT 1"
        ).fetchone()
        is not None
    )

    def _expand(ids: set[int]) -> set[int]:
        expanded: set[int] = set()
        for iid in ids:
            if iid is not None:
                expanded.update(resolution.group_of(int(iid)))
        if not has_target_actions:
            return expanded
        # A corporate action names both its instrument and target; load both sides so replay and
        # preview always see the whole action, even when only one side was requested.
        changed = True
        while changed:
            changed = False
            if not expanded:
                break
            marks = ",".join("?" for _ in expanded)
            params = tuple(sorted(expanded))
            rows = conn.execute(
                f"""
                SELECT instrument_id, new_instrument_id FROM corporate_actions
                WHERE retired_at IS NULL
                  AND (instrument_id IN ({marks}) OR new_instrument_id IN ({marks}))
                """,
                (*params, *params),
            ).fetchall()
            for r in rows:
                for raw in (r["instrument_id"], r["new_instrument_id"]):
                    if raw is None:
                        continue
                    for member in resolution.group_of(int(raw)):
                        if member not in expanded:
                            expanded.add(member)
                            changed = True
        return expanded

    def _canon(iid: int) -> int:
        return resolution.survivor(int(iid))

    if instrument_ids is not None:
        requested = {int(i) for i in instrument_ids}
        expanded_ids = _expand(requested)
        loaded_ids = sorted(expanded_ids)
        price_ids = loaded_ids
    else:
        matter = instruments_that_matter(conn)
        loaded_ids = sorted(_expand(set(matter.loaded)))
        price_ids = sorted(_expand(set(matter.priced)))

    def _in(column: str, ids: list[int]) -> tuple[str, tuple[object, ...]]:
        if not ids:
            return " AND 0", ()
        return f" AND {column} IN ({','.join('?' for _ in ids)})", tuple(ids)

    inst_where, inst_params = _in("instrument_id", loaded_ids)

    pans: dict[str, PanInfo] = {}
    for r in conn.execute("SELECT pan, pan_id, label, is_primary FROM pans"):
        pans[r["pan"]] = PanInfo(
            pan=r["pan"],
            label=r["label"],
            is_primary=bool(r["is_primary"]),
            pan_id=str(r["pan_id"] or ""),
        )

    accounts: dict[int, Account] = {}
    for r in conn.execute("SELECT * FROM accounts"):
        accounts[r["id"]] = Account(
            id=r["id"],
            kind=r["kind"],
            institution=r["institution"],
            external_id=r["external_id"],
            owner_pan=r["owner_pan"],
            holding_pattern=r["holding_pattern"],
            owner_confirmed_at=r["owner_confirmed_at"],
            status=r["status"],
            superseded_by=r["superseded_by"],
        )

    all_rows: dict[int, sqlite3.Row] = {}
    if loaded_ids:
        inst_query = (
            f"SELECT * FROM instruments WHERE id IN ({','.join('?' for _ in loaded_ids)})"
        )
        for r in conn.execute(inst_query, tuple(loaded_ids)):
            all_rows[int(r["id"])] = r
    survivors = {_canon(iid) for iid in all_rows} | {
        _canon(iid) for iid in loaded_ids
    }
    instruments: dict[int, Instrument] = {}
    for sid in sorted(survivors):
        r = all_rows.get(sid)
        if r is None:
            r = conn.execute("SELECT * FROM instruments WHERE id = ?", (sid,)).fetchone()
        if r is None:
            continue
        instruments[sid] = Instrument(
            id=int(r["id"]),
            kind=r["kind"],
            isin=r["isin"],
            amfi_code=r["amfi_code"],
            ticker=r["ticker"],
            exchange=r["exchange"],
            name=r["name"],
            amc=r["amc"],
            category=r["category"],
            sub_category=r["sub_category"],
            plan_type=r["plan_type"],
            option_type=r["option_type"],
            sector=r["sector"],
            market_cap=r["market_cap"],
            ter=_dec(r["ter"]) if r["ter"] is not None else None,
            currency=r["currency"],
            metadata=_json_obj(r["metadata"]),
        )

    raw_events = conn.execute(
        f"""
        SELECT * FROM ledger_events
        WHERE trade_date <= ?{inst_where}
        ORDER BY trade_date ASC, id ASC
        """,
        (as_of_iso, *inst_params),
    ).fetchall()

    reversed_ids: set[int] = set()
    for r in raw_events:
        if r["event_type"] == "REVERSAL" and r["related_event_id"] is not None:
            reversed_ids.add(int(r["related_event_id"]))

    live_events: list[LedgerEvent] = []
    for r in raw_events:
        if r["event_type"] == "REVERSAL":
            continue
        if int(r["id"]) in reversed_ids:
            continue
        stored_iid = int(r["instrument_id"])
        live_events.append(
            LedgerEvent(
                id=r["id"],
                event_type=r["event_type"],
                account_id=r["account_id"],
                instrument_id=_canon(stored_iid),
                trade_date=date.fromisoformat(r["trade_date"]),
                settle_date=date.fromisoformat(r["settle_date"]) if r["settle_date"] else None,
                quantity=Decimal(r["quantity"]),
                price=Decimal(r["price"]),
                amount=Decimal(r["amount"]),
                fees=Decimal(r["fees"]),
                currency=r["currency"],
                related_event_id=r["related_event_id"],
                source_kind=r["source_kind"],
                import_file_id=r["import_file_id"],
                dedup_key=r["dedup_key"],
                occurrence_index=r["occurrence_index"],
                detail=_json_obj(r["detail"]),
                stored_instrument_id=stored_iid,
            )
        )

    # Settlement is derived from the live source rows (issue #14): matched depository quantities
    # are hidden from lot replay and partial remainders become in-memory remainder rows.
    settled = apply_settlement(live_events, accounts)
    events = settled.events
    live_event_ids = {ev.id for ev in events}
    skipped_folio_purchases: list[tuple[int, int, int]] = []
    paired_folio_sales: list[tuple[int, int, int | None, int]] = []
    sale_types = ("SELL", "REDEMPTION", "SWITCH_OUT", "SWITCH_OUT_MERGER")
    folio_roles = ("numbered_folio", "unnumbered_folio")
    loaded_id_set = set(loaded_ids)

    def _raw_event_row(event_id: int) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT id, event_type, account_id, instrument_id, trade_date, quantity, detail, origin "
            "FROM ledger_events WHERE id = ?",
            (int(event_id),),
        ).fetchone()

    edit_children: dict[int, list[int]] | None = None

    def _edits_of(event_id: int) -> list[int]:
        """Rows entered as an edit of this one (read once, for all chains)."""
        nonlocal edit_children
        if edit_children is None:
            edit_children = defaultdict(list)
            for child in conn.execute(
                "SELECT id, json_extract(detail, '$.edited_from_event_id') AS source "
                "FROM ledger_events WHERE event_type != 'REVERSAL' "
                "AND detail LIKE '%\"edited_from_event_id\"%' ORDER BY id"
            ):
                if child["source"] is not None:
                    edit_children[int(child["source"])].append(int(child["id"]))
        return edit_children.get(event_id, [])

    def _live_successor(start_id: int) -> sqlite3.Row | None:
        """The active row an edit chain leads to, or None when the row was deleted."""
        seen: set[int] = set()
        frontier = [int(start_id)]
        live: list[sqlite3.Row] = []
        while frontier:
            cur = frontier.pop()
            if cur in seen:
                continue
            seen.add(cur)
            row = _raw_event_row(cur)
            if row is None or str(row["event_type"]) == "REVERSAL":
                continue
            if str(row["trade_date"]) > as_of_iso:
                continue
            if int(row["instrument_id"]) not in loaded_id_set:
                continue
            reversed_row = conn.execute(
                "SELECT 1 FROM ledger_events WHERE event_type = 'REVERSAL' "
                "AND related_event_id = ? LIMIT 1",
                (cur,),
            ).fetchone()
            if reversed_row is None:
                live.append(row)
                continue
            frontier.extend(_edits_of(cur))
        if not live:
            return None
        if len(live) == 1:
            return live[0]
        return max(live, key=lambda r: int(r["id"]))

    def _same_trade_shape(baseline: sqlite3.Row, live_row: sqlite3.Row) -> bool:
        return (
            str(live_row["trade_date"]) == str(baseline["trade_date"])
            and abs(Decimal(str(live_row["quantity"]))) == abs(Decimal(str(baseline["quantity"])))
            and int(live_row["account_id"]) == int(baseline["account_id"])
            and int(live_row["instrument_id"]) == int(baseline["instrument_id"])
        )

    def _current_row(baseline: sqlite3.Row, id_key: str) -> sqlite3.Row | None:
        live_row = _live_successor(int(baseline[id_key]))
        if live_row is None or not _same_trade_shape(baseline, live_row):
            return None
        return live_row

    try:
        skipped_rows = conn.execute(
            """
            SELECT sc.pan, sc.account_kind, sc.account_institution, sc.account_external_id,
                   le.id AS ledger_event_id, le.account_id, le.instrument_id, le.event_type,
                   le.trade_date, le.quantity
            FROM skipped_conflicts sc
            JOIN import_files f ON f.id = sc.import_file_id AND f.status = 'committed'
            JOIN ledger_events le ON le.origin = sc.ledger_origin
            WHERE sc.ledger_origin IS NOT NULL
              AND le.event_type IN ('BUY', 'SELL', 'REDEMPTION', 'SWITCH_OUT', 'SWITCH_OUT_MERGER')
              AND le.trade_date <= ?
            """,
            (as_of_iso,),
        ).fetchall()
    except sqlite3.Error:
        skipped_rows = []
    for row in skipped_rows:
        live_row = _current_row(row, "ledger_event_id")
        if live_row is None:
            continue
        live_event_id = int(live_row["id"])
        if live_event_id not in live_event_ids:
            continue
        ledger_acc = accounts.get(int(live_row["account_id"]))
        if ledger_acc is None:
            continue
        incoming = next(
            (
                acc
                for acc in accounts.values()
                if acc.owner_pan == str(row["pan"] or "")
                and acc.kind == str(row["account_kind"] or "")
                and (acc.institution or "") == str(row["account_institution"] or "")
                and (acc.external_id or "") == str(row["account_external_id"] or "")
                and acc.status == "active"
                and acc.superseded_by is None
            ),
            None,
        )
        if incoming is None:
            continue
        live_role = _account_role(ledger_acc)
        incoming_role = _account_role(incoming)
        if not ledger_acc.owner_pan or ledger_acc.owner_pan != incoming.owner_pan:
            continue
        instrument_id = _canon(int(live_row["instrument_id"]))
        baseline_type = str(row["event_type"])
        live_type = str(live_row["event_type"])
        if baseline_type == "BUY":
            if live_type != "BUY" or live_role != "broker" or incoming_role not in folio_roles:
                continue
            skipped_folio_purchases.append((live_event_id, incoming.id, instrument_id))
            continue
        if baseline_type not in sale_types or live_type not in sale_types:
            continue
        inst = instruments.get(instrument_id)
        if inst is None or inst.kind != "mutual_fund":
            continue
        if live_role == "broker" and incoming_role in folio_roles:
            paired_folio_sales.append(
                (live_event_id, ledger_acc.id, incoming.id, instrument_id)
            )
        elif live_role in folio_roles and incoming_role == "broker":
            paired_folio_sales.append(
                (live_event_id, ledger_acc.id, incoming.id, instrument_id)
            )
    try:
        replaced_rows = conn.execute(
            """
            SELECT old.account_id AS old_account_id, old.instrument_id AS old_instrument_id,
                   old.event_type AS old_event_type,
                   ne.id AS new_event_id, ne.account_id, ne.instrument_id, ne.event_type,
                   ne.trade_date, ne.quantity
            FROM ledger_events rev
            JOIN ledger_events old ON old.id = rev.related_event_id
            JOIN ledger_events ne
              ON ne.origin = json_extract(rev.detail, '$.replaced_by_origin')
            WHERE rev.event_type = 'REVERSAL'
              AND json_extract(rev.detail, '$.reason') = 'replace_existing'
              AND json_extract(rev.detail, '$.replaced_by_origin') IS NOT NULL
              AND ne.event_type != 'REVERSAL'
              AND old.trade_date <= ? AND ne.trade_date <= ?
            """,
            (as_of_iso, as_of_iso),
        ).fetchall()
    except sqlite3.Error:
        replaced_rows = []
    for row in replaced_rows:
        live_row = _current_row(row, "new_event_id")
        if live_row is None:
            continue
        new_id = int(live_row["id"])
        if new_id not in live_event_ids:
            continue
        old_type = str(row["old_event_type"])
        new_type = str(row["event_type"])
        live_type = str(live_row["event_type"])
        old_acc = accounts.get(int(row["old_account_id"]))
        new_acc = accounts.get(int(live_row["account_id"]))
        if old_acc is None or new_acc is None:
            continue
        old_role = _account_role(old_acc)
        new_role = _account_role(new_acc)
        if old_acc.owner_pan and new_acc.owner_pan and old_acc.owner_pan != new_acc.owner_pan:
            continue
        instrument_id = _canon(int(live_row["instrument_id"]))
        if old_type == "BUY" and new_type == "BUY" and live_type == "BUY":
            if new_role == "broker" and old_role in folio_roles:
                skipped_folio_purchases.append((new_id, old_acc.id, instrument_id))
            continue
        if (
            old_type not in sale_types
            or new_type not in sale_types
            or live_type not in sale_types
        ):
            continue
        if not (old_role in folio_roles and new_role == "broker") and not (
            old_role == "broker" and new_role in folio_roles
        ):
            continue
        inst = instruments.get(instrument_id)
        if inst is None or inst.kind != "mutual_fund":
            continue
        paired_folio_sales.append((new_id, new_acc.id, old_acc.id, instrument_id))
    try:
        kept_rows = conn.execute(
            """
            SELECT ne.id AS kept_event_id, ne.account_id, ne.instrument_id, ne.event_type,
                   ne.trade_date, ne.quantity,
                   json_extract(ne.detail, '$.kept_both_conflict_origin') AS other_origin
            FROM ledger_events ne
            WHERE ne.event_type != 'REVERSAL'
              AND json_extract(ne.detail, '$.kept_both_conflict') = 1
              AND json_extract(ne.detail, '$.kept_both_conflict_origin') IS NOT NULL
              AND ne.trade_date <= ?
            """,
            (as_of_iso,),
        ).fetchall()
    except sqlite3.Error:
        kept_rows = []
    for row in kept_rows:
        live_kept = _current_row(row, "kept_event_id")
        if live_kept is None:
            continue
        other = conn.execute(
            "SELECT id, event_type, account_id, instrument_id, trade_date, quantity, detail, origin "
            "FROM ledger_events WHERE origin = ? AND event_type != 'REVERSAL' "
            "AND trade_date <= ? ORDER BY id DESC LIMIT 1",
            (str(row["other_origin"]), as_of_iso),
        ).fetchone()
        if other is None:
            continue
        live_other = _current_row(other, "id")
        if live_other is None:
            continue
        other_acc = accounts.get(int(live_other["account_id"]))
        kept_acc = accounts.get(int(live_kept["account_id"]))
        if other_acc is None or kept_acc is None:
            continue
        other_role = _account_role(other_acc)
        kept_role = _account_role(kept_acc)
        instrument_id = _canon(int(live_other["instrument_id"]))
        if instrument_id != _canon(int(live_kept["instrument_id"])):
            continue
        if str(live_other["event_type"]) not in sale_types or str(live_kept["event_type"]) not in sale_types:
            continue
        if not (other_role in folio_roles and kept_role == "broker") and not (
            other_role == "broker" and kept_role in folio_roles
        ):
            continue
        inst = instruments.get(instrument_id)
        if inst is None or inst.kind != "mutual_fund":
            continue
        # Keep-both keeps both sales; the existing row is already used by that pair, so replay
        # must not pair it with another visible row.
        paired_folio_sales.append(
            (int(live_other["id"]), other_acc.id, kept_acc.id, instrument_id)
        )

    corporate_actions: dict[int, list[CorporateAction]] = defaultdict(list)
    # Edited and deleted actions stay in the table as history (`retired_at`); they are never replayed.
    if loaded_ids and has_target_actions:
        action_where = (
            f" AND (instrument_id IN ({','.join('?' for _ in loaded_ids)}) "
            f"OR new_instrument_id IN ({','.join('?' for _ in loaded_ids)}))"
        )
        action_params: tuple[object, ...] = (*loaded_ids, *loaded_ids)
    elif loaded_ids:
        action_where = f" AND instrument_id IN ({','.join('?' for _ in loaded_ids)})"
        action_params = tuple(loaded_ids)
    else:
        action_where = " AND 0"
        action_params = ()
    for r in conn.execute(
        f"SELECT * FROM corporate_actions WHERE ex_date <= ? AND retired_at IS NULL{action_where}",
        (as_of_iso, *action_params),
    ):
        stored_src = int(r["instrument_id"])
        stored_target = int(r["new_instrument_id"]) if r["new_instrument_id"] is not None else None
        ca = CorporateAction(
            id=r["id"],
            instrument_id=_canon(stored_src),
            action_kind=r["action_kind"],
            ex_date=date.fromisoformat(r["ex_date"]),
            record_date=date.fromisoformat(r["record_date"]) if r["record_date"] else None,
            ratio_num=Decimal(r["ratio_num"]),
            ratio_den=Decimal(r["ratio_den"]),
            detail=_json_obj(r["detail"]),
            source=r["source"],
            allotment_date=(
                date.fromisoformat(r["allotment_date"]) if r["allotment_date"] else None
            ),
            new_instrument_id=_canon(stored_target) if stored_target is not None else None,
            stored_instrument_id=stored_src,
            stored_new_instrument_id=stored_target,
        )
        corporate_actions[ca.instrument_id].append(ca)
    for actions_of_instrument in corporate_actions.values():
        actions_of_instrument.sort(key=corporate_action_order)

    # Prices: old and new instruments are one share. When both have a price on one day the
    # survivor's price wins; otherwise the newest linked instrument with a price that day is used.
    raw_price_series: dict[int, dict[date, dict[int, list[PricePoint]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
    if price_ids:
        price_where_sql = f" AND instrument_id IN ({','.join('?' for _ in price_ids)})"
        for r in conn.execute(
            f"""
            SELECT * FROM prices WHERE as_of <= ?{price_where_sql}
            ORDER BY instrument_id ASC, as_of ASC,
                     CASE source
                         WHEN 'amfi_nav' THEN 3
                         WHEN 'nse_bhavcopy' THEN 3
                         WHEN 'mfapi_nifty50_tri' THEN 2
                         ELSE 1
                     END ASC,
                     source ASC
            """,
            (as_of_iso, *price_ids),
        ):
            stored_iid = int(r["instrument_id"])
            canon = _canon(stored_iid)
            raw_price_series[canon][date.fromisoformat(r["as_of"])][stored_iid].append(
                PricePoint(
                    instrument_id=canon,
                    as_of=date.fromisoformat(r["as_of"]),
                    source=r["source"],
                    price=Decimal(r["price"]),
                    prev_close=Decimal(r["prev_close"]) if r["prev_close"] is not None else None,
                    currency=r["currency"],
                )
            )
    prices_by_inst: dict[int, list[PricePoint]] = defaultdict(list)
    for canon, by_date in raw_price_series.items():
        for day in sorted(by_date):
            by_stored = by_date[day]
            chosen_stored = canon if canon in by_stored else max(by_stored)
            prices_by_inst[canon].extend(by_stored[chosen_stored])

    # SGB exchange prices are published dirty (accrued coupon included). Clean them in one place
    # when loaded for use, using the ISIN tranche table or later-entered user details, so stored
    # prices stay exactly as published and details saved later apply without another sync.
    for inst_id, series in list(prices_by_inst.items()):
        inst = instruments.get(inst_id)
        if inst is None or inst.kind != "sgb" or not series:
            continue
        raw_points = [(p.as_of, p.source, p.price, p.prev_close) for p in series]
        cleaned, estimated = clean_sgb_exchange_prices(inst.isin, inst.metadata, raw_points)
        prices_by_inst[inst_id] = [
            replace(
                p,
                price=clean_price,
                prev_close=clean_prev,
                sgb_price_estimated=(estimated and p.source in EXCHANGE_PRICE_SOURCES),
            )
            for p, (clean_price, clean_prev) in zip(series, cleaned, strict=True)
        ]

    # Scheme classification: read the rows of every linked instrument as the survivor's.
    scheme_classes: dict[int, list[SchemeClassRow]] = defaultdict(list)
    if loaded_ids:
        marks = ",".join("?" for _ in loaded_ids)
        for r in conn.execute(
            f"""
            SELECT rowid AS _rowid, * FROM scheme_classification
            WHERE instrument_id IN ({marks}) AND source = 'user'
            ORDER BY instrument_id ASC, effective_from ASC, rowid ASC
            """,
            tuple(loaded_ids),
        ):
            canon = _canon(int(r["instrument_id"]))
            row_obj = SchemeClassRow(
                instrument_id=canon,
                effective_from=date.fromisoformat(r["effective_from"]),
                effective_to=date.fromisoformat(r["effective_to"]) if r["effective_to"] else None,
                basis=r["basis"],
                source=r["source"],
            )
            existing = scheme_classes[canon]
            replaced = False
            for idx, old in enumerate(existing):
                if old.effective_from == row_obj.effective_from:
                    # Survivor's own row wins over an old instrument's row.
                    if int(r["instrument_id"]) == canon or existing[idx].instrument_id != canon:
                        existing[idx] = row_obj
                    replaced = True
                    break
            if not replaced:
                existing.append(row_obj)
    for rows in scheme_classes.values():
        rows.sort(key=lambda x: x.effective_from)

    # 31-Jan-2018 values: the survivor's own row wins; otherwise the first old row.
    nav_candidates: dict[int, list[tuple[int, int, int, Decimal, str]]] = defaultdict(list)
    per_stored_nav: dict[int, tuple[Decimal, str]] = {}
    if loaded_ids:
        marks = ",".join("?" for _ in loaded_ids)
        for r in conn.execute(
            f"""
            SELECT rowid AS _rowid, instrument_id, fmv, source FROM nav_2018_01_31
            WHERE instrument_id IN ({marks})
            ORDER BY CASE WHEN source = 'user' THEN 0 ELSE 1 END, rowid ASC
            """,
            tuple(loaded_ids),
        ):
            stored = int(r["instrument_id"])
            canon = _canon(stored)
            if stored not in per_stored_nav:
                per_stored_nav[stored] = (Decimal(r["fmv"]), str(r["source"]))
            nav_candidates[canon].append(
                (
                    0 if r["source"] == "user" else 1,
                    0 if stored == canon else 1,
                    int(r["_rowid"]),
                    Decimal(r["fmv"]),
                    str(r["source"]),
                )
            )
    nav_2018: dict[int, Decimal] = {}
    nav_2018_source: dict[int, str] = {}
    for canon, candidates in nav_candidates.items():
        _user_rank, _survivor_rank, _rowid, fmv, source = min(candidates)
        nav_2018[canon] = fmv
        nav_2018_source[canon] = source
    # Listed shares and equity ETFs/units come from the compact official exchange list shipped
    # inside the package (issue #24). A stored row (a user entry or a feed/demo value) always wins.
    # Exact ISIN only; non-exchange-traded mutual funds use their stored NAV, never this list.
    for iid in survivors:
        inst = instruments.get(iid)
        if inst is None or iid in nav_2018:
            continue
        if inst.effective_kind not in ("equity", "etf"):
            continue
        listed = listed_fmv_for_isin(inst.isin)
        if listed is not None:
            fmv, source = listed
            nav_2018[iid] = fmv
            nav_2018_source[iid] = source
    # The 31-Jan-2018 value of each stored ISIN itself (issue #26, B3): a lot recorded under the
    # old ISIN with a link dated after 31 Jan 2018 keeps the old ISIN's value, even though the
    # survivor's own value wins for the holding panel.
    fmv_by_stored: dict[int, tuple[Decimal, str | None]] = {}
    for stored in loaded_ids:
        if stored in per_stored_nav:
            fmv_by_stored[stored] = per_stored_nav[stored]
            continue
        row = all_rows.get(stored)
        if row is None:
            continue
        if str(row["kind"]) not in ("equity", "etf"):
            continue
        listed = listed_fmv_for_isin(row["isin"])
        if listed is not None:
            fmv_by_stored[stored] = listed

    snapshots: list[StatementSnapshot] = []
    if loaded_ids:
        marks = ",".join("?" for _ in loaded_ids)
        for r in conn.execute(
            f"""
            SELECT s.* FROM statement_snapshots s
            JOIN import_files f ON f.id = s.import_file_id
            WHERE f.status = 'committed' AND s.as_of <= ?
              AND s.instrument_id IN ({marks})
            ORDER BY s.as_of DESC, s.id DESC
            """,
            (as_of_iso, *loaded_ids),
        ):
            snapshots.append(
                StatementSnapshot(
                    id=r["id"],
                    import_file_id=r["import_file_id"],
                    account_id=r["account_id"],
                    instrument_id=_canon(int(r["instrument_id"])),
                    as_of=date.fromisoformat(r["as_of"]),
                    reported_units=Decimal(r["reported_units"]),
                    reported_value=(
                        Decimal(r["reported_value"]) if r["reported_value"] is not None else None
                    ),
                    source_kind=r["source_kind"],
                )
            )

    account_lists: list[StatementAccountList] = []
    for r in conn.execute(
        """
        SELECT * FROM statement_account_lists
        WHERE as_of <= ?
        ORDER BY as_of ASC, id ASC
        """,
        (as_of_iso,),
    ):
        account_lists.append(
            StatementAccountList(
                id=int(r["id"]),
                import_file_id=int(r["import_file_id"]),
                account_id=int(r["account_id"]),
                as_of=date.fromisoformat(r["as_of"]),
                complete=bool(r["complete"]),
                source_kind=str(r["source_kind"]),
            )
        )

    mf_holdings: dict[int, list[MfHoldingRow]] = defaultdict(list)
    if loaded_ids:
        marks = ",".join("?" for _ in loaded_ids)
        for r in conn.execute(
            f"SELECT * FROM mf_portfolio_holdings WHERE scheme_id IN ({marks}) "
            "ORDER BY scheme_id, month DESC, id",
            tuple(loaded_ids),
        ):
            canon = _canon(int(r["scheme_id"]))
            mf_holdings[canon].append(
                MfHoldingRow(
                    scheme_id=canon,
                    month=r["month"],
                    holding_isin=r["holding_isin"],
                    holding_name=r["holding_name"],
                    weight=Decimal(r["weight"]),
                    asset_type=r["asset_type"],
                    sector=r["sector"],
                    market_cap=r["market_cap"],
                    is_hedged=bool(r["is_hedged"]),
                    source=r["source"],
                )
            )

    import_latest_dates: dict[str, date] = {}
    for r in conn.execute(
        """
        SELECT source_kind, imported_at
        FROM import_files WHERE status = 'committed'
        """
    ):
        # imported_at is a UTC timestamp; its business date is the IST date.
        if r["imported_at"]:
            d = to_ist_date(r["imported_at"])
            prev_d = import_latest_dates.get(r["source_kind"])
            if prev_d is None or d > prev_d:
                import_latest_dates[r["source_kind"]] = d
    import_coverage: list[ImportCoverage] = []
    for r in conn.execute(
        """
        SELECT f.source_kind, c.account_id, c.coverage_start, c.coverage_end, f.imported_at,
               c.import_file_id
        FROM import_file_coverage c JOIN import_files f ON f.id = c.import_file_id
        WHERE f.status = 'committed'
        """
    ):
        import_coverage.append(
            ImportCoverage(
                source_kind=r["source_kind"],
                account_id=int(r["account_id"]),
                coverage_start=(
                    date.fromisoformat(r["coverage_start"]) if r["coverage_start"] else None
                ),
                coverage_end=date.fromisoformat(r["coverage_end"]) if r["coverage_end"] else None,
                import_date=to_ist_date(r["imported_at"]) if r["imported_at"] else None,
                import_file_id=int(r["import_file_id"]),
            )
        )

    resolution_links = conn.execute(
        """
        SELECT old_instrument_id, new_instrument_id, changed_on
        FROM instrument_links WHERE undone_at IS NULL ORDER BY changed_on, id
        """
    ).fetchall()
    account_links_map: dict[int, int | None] = {}
    folio_links_map: dict[tuple[int, int], int] = {}
    folio_separate: set[tuple[int, int]] = set()
    answered: set[tuple[int, int]] = set()
    for r in conn.execute(
        "SELECT account_id, target_kind, instrument_id, holds_in_account_id "
        "FROM account_links ORDER BY created_at DESC, id DESC"
    ):
        aid = int(r["account_id"])
        if str(r["target_kind"]) != "demat":
            # An ISIN change can join two funds that each have an answer: the latest one counts.
            fund = (aid, _canon(int(r["instrument_id"])))
            if fund in answered:
                continue
            answered.add(fund)
            if str(r["target_kind"]) == "separate":
                folio_separate.add(fund)
            else:
                folio_links_map[fund] = int(r["holds_in_account_id"])
        else:
            account_links_map[aid] = (
                None if r["holds_in_account_id"] is None else int(r["holds_in_account_id"])
            )
    ledger = Ledger(
        as_of=effective_as_of,
        pans=pans,
        accounts=accounts,
        instruments=instruments,
        events=events,
        corporate_actions=corporate_actions,
        prices_by_inst=prices_by_inst,
        scheme_classes=scheme_classes,
        nav_2018=nav_2018,
        nav_2018_source=nav_2018_source,
        snapshots=snapshots,
        mf_holdings=mf_holdings,
        import_latest_dates=import_latest_dates,
        import_coverage=import_coverage,
        statement_account_lists=account_lists,
        source_events={ev.id: ev for ev in live_events},
        settlement_matches=settled.matches,
        link_resolution=resolution,
        instrument_links=tuple(
            (int(r["old_instrument_id"]), int(r["new_instrument_id"]), str(r["changed_on"]))
            for r in resolution_links
        ),
        instrument_isins={
            int(iid): (row["isin"] if row is not None else None)
            for iid, row in all_rows.items()
        } | {
            int(r["id"]): r["isin"]
            for r in conn.execute(
                "SELECT id, isin FROM instruments WHERE id IN ("
                + ",".join("?" for _ in set(instruments))
                + ")"
                if instruments
                else "SELECT id, isin FROM instruments WHERE 0",
                tuple(set(instruments)),
            )
        },
        fmv_2018_by_stored=fmv_by_stored,
        memo={},
        settlement_remainders=settled.remainders,
        account_links=account_links_map,
        folio_links=dict(folio_links_map),
        folio_separate=folio_separate,
        skipped_folio_purchases=tuple(skipped_folio_purchases),
        paired_folio_sales=tuple(dict.fromkeys(paired_folio_sales)),
    )
    # For a linked share the holding panel's value belongs to the ISIN it had on 31 Jan 2018.
    for survivor in survivors:
        group = resolution.group_of(survivor)
        if len(group) <= 1:
            continue
        source_iid = _isin_instrument_on_reference(ledger, survivor)
        if source_iid in fmv_by_stored:
            fmv, src = fmv_by_stored[source_iid]
            nav_2018[survivor] = fmv
            nav_2018_source[survivor] = src or "recorded"
        else:
            nav_2018.pop(survivor, None)
            nav_2018_source.pop(survivor, None)
    settle_replaced_share_rows(ledger, _units_at_day_end)
    adjustments: dict[int, tuple[Decimal, Decimal]] = {}
    _replay(ledger, effective_as_of, None, opening_adjustments=adjustments, verify_links=False)
    if adjustments:
        adjusted_by_id: dict[int, LedgerEvent] = {}
        new_events: list[LedgerEvent] = []
        for ev in ledger.events:
            if ev.id in adjustments:
                added, explained = adjustments[ev.id]
                original_q = abs(ev.quantity)
                new_ev = replace(
                    ev,
                    quantity=added,
                    statement_units=original_q,
                    statement_explained=explained,
                )
                adjusted_by_id[ev.id] = new_ev
                new_events.append(new_ev)
            else:
                new_events.append(ev)
        ledger.events = new_events
        if ledger.source_events:
            ledger.source_events = {
                eid: adjusted_by_id.get(int(eid), ev)
                for eid, ev in ledger.source_events.items()
            }
    return ledger


def _units_at_day_end(
    ledger: Ledger, instrument_id: int, day: date
) -> tuple[dict[int, Decimal], set[int]]:
    """Units of one share in every account at the end of `day`, and which accounts are brokers."""
    rep, _ = _replay_core(ledger, day, None, carry_moves=False)
    held: dict[int, Decimal] = defaultdict(Decimal)
    for lot in rep.open_lots:
        if lot.instrument_id == instrument_id:
            held[lot.account_id] += lot.remaining_units
    return held, {aid for aid in held if _account_role(ledger.accounts[aid]) == "broker"}


def ledger_instrument_id(ledger: Ledger, instrument_id: int) -> int:
    """The surviving instrument id a stored instrument is read as in this loaded ledger."""
    resolution = ledger.link_resolution or ledger.memo.get("_link_resolution")
    if resolution is not None:
        return int(resolution.survivor(int(instrument_id)))
    return int(instrument_id)


def isin_for_sale(
    ledger: Ledger, instrument_id: int, sell_event_id: int | None, sell_date: date
) -> str | None:
    """The ISIN a sale is listed under on its sale date (old ISIN before an ISIN change)."""
    inst_isins = ledger.instrument_isins or ledger.memo.get("_instrument_isins") or {}
    links = ledger.instrument_links or ledger.memo.get("_instrument_links") or []
    stored: int | None = None
    if sell_event_id is not None:
        for ev in ledger.events:
            if ev.id == sell_event_id and ev.stored_instrument_id is not None:
                stored = int(ev.stored_instrument_id)
                break
    current = stored if stored is not None else int(instrument_id)
    # Follow active links forward up to the sale date.
    seen: set[int] = set()
    while current not in seen:
        seen.add(current)
        edge = next(
            (
                (new_id, changed_on)
                for old_id, new_id, changed_on in links
                if old_id == current
            ),
            None,
        )
        if edge is not None and date.fromisoformat(edge[1]) <= sell_date:
            current = edge[0]
            continue
        break
    isin = inst_isins.get(current)
    if isin:
        return str(isin)
    inst = ledger.instruments.get(instrument_id)
    return inst.isin if inst is not None else None


def statement_balance_adds_nothing(ev: LedgerEvent) -> bool:
    """A statement balance whose added units are zero is a fact for the date, not an acquisition."""
    return (
        ev.event_type == "OPENING_LOT"
        and ev.statement_units is not None
        and abs(ev.quantity) <= ZERO
    )


def event_facts(_ledger: Ledger, ev: LedgerEvent) -> AcquisitionFacts:
    """Whether an acquisition event's cost and purchase date are known."""
    if ev.event_type not in ACQUISITION_EVENTS:
        return KNOWN
    if ev.event_type == "OPENING_LOT" and ev.statement_units is not None:
        added = abs(ev.quantity)
        if added <= ZERO:
            # A balance that adds nothing is not a purchase: no cost, no date, no cashflow.
            return KNOWN
        raw_entered = ev.detail.get(ENTERED_FOR_UNITS_KEY)
        if raw_entered is not None:
            try:
                entered = Decimal(str(raw_entered))
            except InvalidOperation:
                entered = None
            if entered is not None and entered != added:
                return AcquisitionFacts(
                    cost_known=False,
                    acquired_known=False,
                    note=entered_units_mismatch_note(ev.amount, entered, added),
                )
        elif added < ev.statement_units:
            # Only part of the statement balance was new, and no cost was entered for those units.
            return AcquisitionFacts(
                cost_known=False, acquired_known=False, note=OPENING_PARTIAL_NOTE
            )
    return acquisition_facts(ev.event_type, ev.detail, ev.amount, ev.fees)


def acquisition_date(ev: LedgerEvent) -> date:
    """Date the units were acquired: the recorded original date if there is one, else the trade date."""
    if ev.event_type in _ORIGINAL_DATE_EVENTS:
        orig = ev.detail.get(ACQUIRED_ON_KEY)
        if orig:
            return date.fromisoformat(str(orig))
    return ev.trade_date


_ORIGINAL_DATE_EVENTS = frozenset({"SWITCH_IN_MERGER", "TRANSFER_IN", "SEGREGATION", "OPENING_LOT"})
# Parts of a whole number of new shares are kept to this many places; the last part takes the rest.
_UNIT_PART = Decimal("1E-18")


# Shares and ETFs are credited whole shares; funds keep fractions of a unit.
# See docs/tax-rules.md#corporate-actions-and-transfers (bonus) and #25.
BONUS_WHOLE_UNIT_KINDS = frozenset({"equity", "etf"})
SHARE_CORPORATE_ACTION_KINDS = frozenset({"MERGER", "DEMERGER"})
def is_statement_share_credit_event(ev: LedgerEvent) -> bool:
    """A statement credit of a new company that a merger/demerger action may explain."""
    if ev.event_type not in ("TRANSFER_IN", "BUY") or abs(ev.quantity) <= ZERO:
        return False
    if ev.event_type == "BUY" and (ev.amount != ZERO or ev.fees != ZERO):
        return False
    if is_statement_bonus_credit_event(ev):
        return False
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    text = " ".join(
        str(detail.get(key) or "")
        for key in ("description", "narration", "transfer_reason")
    )
    if text and ACTION_WORDS_RE.search(text):
        return True
    if ev.event_type == "TRANSFER_IN":
        # A CDSL/NSDL credit with no market-sale words is a statement credit the action can
        # explain; an off-market gift or transfer with its own words is not.
        narration = classify_narration(detail)
        if detail.get(DEPOSITORY_TXN_KEY) and narration == KIND_UNKNOWN:
            return True
        if ev.source_kind in ("cdsl_dpc9", "cas_cdsl", "cas_nsdl") and ev.amount == ZERO:
            return True
        return False
    # A broker or CAS purchase row at nil value can be the allotment itself; a priced purchase is
    # a real trade and stays.
    return ev.amount == ZERO and ev.fees == ZERO and ev.source_kind != "manual"


def _split_new_part(total: Decimal, fraction: Decimal) -> Decimal:
    """The paisa-rounded part of `total` that goes to the new company, never above or below it."""
    if total <= ZERO or fraction <= ZERO:
        return ZERO
    if fraction >= ONE:
        return total
    with localcontext() as ctx:
        ctx.prec = 60
        part = (total * fraction).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if part < ZERO:
        return ZERO
    if part > total:
        return total
    return part


def _share_ratio_units(units: Decimal, ca: CorporateAction) -> Decimal:
    if ca.ratio_den <= ZERO or ca.ratio_num <= ZERO or units <= ZERO:
        return ZERO
    with localcontext() as ctx:
        ctx.prec = 60
        return units * ca.ratio_num / ca.ratio_den


def statement_share_credit_action(
    *,
    credit_date: date,
    credit_units: Decimal,
    account_id: int,
    instrument_id: int,
    actions: Sequence[CorporateAction],
    effect_units: Mapping[tuple[int, int], Decimal],
    explained: dict[tuple[int, int], Fraction],
    broker_accounts: Sequence[int] = (),
) -> tuple[CorporateAction | None, Decimal, Decimal, dict[int, Decimal]]:
    """The one link from a statement credit of a new company to its merger/demerger action.

    The account that held the old share is the only one the action can explain (an account that
    held none gets no credit from the action). A credit of exactly the expected whole shares
    counts up to 365 days after the ex-date; any other credit counts up to 60 days. A remainder
    under one share is rounding; a larger remainder stays as an unlinked credit.
    """
    eligible = (account_id, *broker_accounts)
    candidates: list[tuple[tuple[date, int], CorporateAction]] = []
    for action in actions:
        if action.action_kind in SHARE_CORPORATE_ACTION_KINDS:
            if action.new_instrument_id != instrument_id:
                continue
        elif action.action_kind == "SPLIT":
            if action.instrument_id != instrument_id or not any(
                (action.id, aid) in effect_units for aid in eligible
            ):
                continue
        else:
            continue
        if action.ex_date > credit_date:
            continue
        expected = sum(
            (effect_units.get((action.id, aid), ZERO) for aid in eligible), ZERO
        )
        if expected <= ZERO:
            continue
        window_days = 365 if credit_units == expected else 60
        if credit_date > action.ex_date + timedelta(days=window_days):
            continue
        candidates.append(((action.ex_date, action.id), action))
    if not candidates:
        return None, ZERO, credit_units, {}
    _, action = max(candidates, key=lambda item: item[0])
    linked, remaining, compared = _claim_statement_credit(
        action=action,
        credit_units=credit_units,
        account_id=account_id,
        broker_accounts=broker_accounts,
        effect_units=effect_units,
        explained=explained,
    )
    return action, linked, remaining, compared


def corporate_action_order(ca: CorporateAction) -> tuple[date, int, int]:
    """Replay order of the actions of one instrument: by ex-date, then splits, demergers, the rest."""
    kind_rank = {"SPLIT": 0, "DEMERGER": 1}.get(ca.action_kind, 2)
    return (ca.ex_date, kind_rank, ca.id)


@dataclass(frozen=True, slots=True)
class _ActionStep:
    """One moment of a corporate action in a replay.

    A bonus with an allotment date after its ex-date has two: `entitle` at the ex-date (what each
    account is owed is fixed by what it held) and `credit` at the allotment date (the lot arrives).
    Every other action has one `apply` step at its ex-date.
    """

    on: date
    phase: str  # apply | entitle | credit
    action: CorporateAction


def _action_steps(actions: Sequence[CorporateAction], cutoff: date) -> list[_ActionStep]:
    """The steps of `actions` up to `cutoff`, in the order a replay runs them."""
    steps: list[_ActionStep] = []
    for ca in actions:
        deferred = (
            ca.action_kind == "BONUS"
            and ca.allotment_date is not None
            and ca.allotment_date > ca.ex_date
        )
        steps.append(_ActionStep(ca.ex_date, "entitle" if deferred else "apply", ca))
        if deferred and ca.allotment_date is not None and ca.allotment_date <= cutoff:
            steps.append(_ActionStep(ca.allotment_date, "credit", ca))
    # Stable: steps of one date keep the order of `actions` (splits, demergers, then the rest), except
    # that a credit comes last: shares entitled before a split's ex-date are scaled by it even when
    # they arrive on that very day (`_rescale_pending`), and arriving shares are not split twice.
    steps.sort(key=lambda step: (step.on, step.phase == "credit"))
    return steps


# How far a quotient may be from a whole number and still be it: the drift of 28-digit arithmetic,
# which grows with the size of the number, and nothing a real fraction can be.
BONUS_ROUNDING_TOLERANCE = Decimal("1e-12")
BONUS_RELATIVE_TOLERANCE = Decimal("1e-24")


def _bonus_amounts(scaled: Decimal, den: Decimal, instrument_kind: str) -> tuple[Decimal, Decimal]:
    """(credited, dropped) units for `scaled / den` new units: whole shares for shares and ETFs.

    One function for replay, preview and dropped fractions. Exact arithmetic can drift by the
    last digits of a repeating split/consolidation (10 x 1/3 x 3 is 9.999...); a quotient
    that close to a whole number is that whole number, and no share is lost. A real fraction
    (0.999999 of a share) is never rounded up. `scaled` and `den` stay
    separate so the rounding is exact (3 x 1/3 is 1, not 0.999...).
    """
    if den <= ZERO or scaled <= ZERO:
        return ZERO, ZERO
    with localcontext() as ctx:
        ctx.prec = max(60, scaled.adjusted() - den.adjusted() + 44)
        quotient = scaled / den
        if instrument_kind in BONUS_WHOLE_UNIT_KINDS:
            nearest = quotient.to_integral_value(rounding=ROUND_HALF_UP)
            tolerance = max(BONUS_ROUNDING_TOLERANCE, nearest * BONUS_RELATIVE_TOLERANCE)
            if abs(quotient - nearest) <= tolerance:
                return nearest, ZERO
            credited = quotient.to_integral_value(rounding=ROUND_FLOOR)
            remainder = scaled - credited * den
            dropped = remainder / den if remainder > ZERO else ZERO
            return credited, dropped
        return quotient, ZERO


def _fraction_decimal(value: Fraction, max_places: int = 8) -> Decimal | None:
    """Exact Decimal for a Fraction up to `max_places`, or None when it does not terminate."""
    if value == 0:
        return ZERO
    negative = value < 0
    value = abs(value)
    den = value.denominator
    twos = fives = 0
    while den % 2 == 0:
        den //= 2
        twos += 1
    while den % 5 == 0:
        den //= 5
        fives += 1
    if den != 1 or max(twos, fives) > max_places:
        return None
    places = max(twos, fives)
    scaled = value.numerator * (10**places) // value.denominator
    out = Decimal(scaled).scaleb(-places)
    return -out if negative else out


def _split_scale_between(
    actions: Sequence[CorporateAction], start: date, end: date
) -> Fraction:
    factor = Fraction(1)
    for ca in actions:
        if (
            ca.action_kind == "SPLIT"
            and ca.ratio_num > ZERO
            and ca.ratio_den > ZERO
            and start < ca.ex_date <= end
        ):
            factor *= Fraction(ca.ratio_num) / Fraction(ca.ratio_den)
    return factor


def _inverse_opening_actions(
    actions: Sequence[CorporateAction],
    kind: str,
    units: Decimal,
    acq_date: date,
    day: date,
) -> tuple[
    Decimal,
    list[tuple[CorporateAction, Decimal, Decimal, Decimal, date]],
    list[tuple[CorporateAction, Decimal, date]],
] | None:
    """Undo the bonuses and splits between an entered purchase date and a statement.

    Returns (original units now, bonus lots [(action, pre-split bonus units, bonus units now,
    units held before the bonus, credited date)], pending bonuses later [(action, units held
    now, credited date)]), or None when the units before a bonus cannot be told.
    """
    applied: list[tuple[date, int, int, CorporateAction, date]] = []
    pending: list[tuple[CorporateAction, date]] = []
    for ca in actions:
        if ca.action_kind not in ("SPLIT", "BONUS"):
            continue
        if ca.ex_date <= acq_date or ca.ex_date > day:
            continue
        if ca.ratio_num <= ZERO or ca.ratio_den <= ZERO:
            continue
        credited_on = ca.allotment_date or ca.ex_date
        if ca.action_kind == "SPLIT":
            applied.append((ca.ex_date, 0, ca.id, ca, ca.ex_date))
        elif credited_on <= day:
            applied.append((credited_on, 1, ca.id, ca, credited_on))
        else:
            pending.append((ca, credited_on))
    applied.sort()
    total = Fraction(units)
    bonuses: list[tuple[CorporateAction, Fraction, Fraction, date]] = []
    for _when, _rank, _cid, ca, credited_on in reversed(applied):
        if ca.action_kind == "SPLIT":
            total = total * Fraction(ca.ratio_den) / Fraction(ca.ratio_num)
            continue
        num = Fraction(ca.ratio_num)
        den = Fraction(ca.ratio_den)
        if kind in BONUS_WHOLE_UNIT_KINDS:
            if total.denominator != 1:
                return None
            after = total.numerator
            lo, hi = 0, after
            before_int = None
            while lo <= hi:
                mid = (lo + hi) // 2
                value = mid + (mid * num) // den
                if value < after:
                    lo = mid + 1
                elif value > after:
                    hi = mid - 1
                else:
                    before_int = mid
                    break
            if before_int is None:
                return None
            before = Fraction(before_int)
            bonus = total - before
        else:
            before = total * den / (den + num)
            bonus = total - before
        if before < 0 or bonus < 0:
            return None
        bonuses.append((ca, bonus, before, credited_on))
        total = before
    if total <= 0:
        return None
    original_current = total * _split_scale_between(actions, acq_date, day)
    original_dec = _fraction_decimal(original_current)
    if original_dec is None or original_dec <= ZERO:
        return None
    bonus_lots: list[tuple[CorporateAction, Decimal, Decimal, Decimal, date]] = []
    for ca, bonus_pre, before, credited_on in sorted(
        bonuses, key=lambda item: (item[3], item[0].id)
    ):
        bonus_current = bonus_pre * _split_scale_between(actions, credited_on, day)
        bonus_current_dec = _fraction_decimal(bonus_current)
        bonus_pre_dec = _fraction_decimal(bonus_pre)
        before_dec = _fraction_decimal(before)
        if bonus_current_dec is None or bonus_pre_dec is None or before_dec is None:
            return None
        bonus_lots.append((ca, bonus_pre_dec, bonus_current_dec, before_dec, credited_on))
    pending_lots = [
        (ca, original_dec, credited_on) for ca, credited_on in sorted(
            pending, key=lambda item: (item[0].ex_date, item[0].id)
        )
    ]
    return original_dec, bonus_lots, pending_lots


@dataclass(frozen=True, slots=True)
class _PendingBonus:
    """A bonus entitled at its ex-date and not yet credited: its exact numerator and denominator.

    A split before the allotment multiplies them (`_rescale_pending`), so the whole shares are worked
    out again from exact numbers rather than from an already rounded result.
    """

    effect: BonusEffect
    scaled: Decimal
    den: Decimal


def _rescale_pending(
    awaiting_credit: dict[tuple[int, int], _PendingBonus],
    account_id: int,
    split: CorporateAction,
    instrument_kind: str,
    effects: list[BonusEffect],
) -> None:
    """A split (or consolidation) scales the bonus still waiting to be credited to one account.

    Entitlement was fixed before the split's ex-date and the new shares do not exist yet, so they
    are issued on the split basis: both the credited and the dropped units scale, and shares and
    ETFs round down again on the account's total. A bonus whose ex-date is the split's ex-date is
    not here (the split runs first, so its entitlement already counts the split shares), and one
    credited on the split's ex-date still is (a split runs before a credit of the same day).
    """
    if split.ratio_den <= ZERO or split.ratio_num <= ZERO:
        return
    for key, pending in list(awaiting_credit.items()):
        if key[1] != account_id:
            continue
        scaled = pending.scaled * split.ratio_num
        den = pending.den * split.ratio_den
        credited, dropped = _bonus_amounts(scaled, den, instrument_kind)
        effect = replace(
            pending.effect,
            exact_units=credited + dropped,
            credited_units=credited,
            dropped_units=dropped,
        )
        effects[effects.index(pending.effect)] = effect
        awaiting_credit[key] = _PendingBonus(effect, scaled, den)


def _bonus_effect(
    lots: deque[OpenLot], ca: CorporateAction, account_id: int, instrument_kind: str
) -> BonusEffect | None:
    """What a bonus gives one account, worked out from its lots held before the ex-date.

    The account's total is rounded, not each lot, so the whole shares add up exactly to the credited
    lot. Nothing is changed here; see `_credit_bonus`.
    """
    if ca.ratio_den <= ZERO or ca.ratio_num <= ZERO:
        return None
    held = sum((lot.remaining_units for lot in lots if lot.acq_date < ca.ex_date), ZERO)
    if held <= ZERO:
        return None
    credited, dropped = _bonus_amounts(held * ca.ratio_num, ca.ratio_den, instrument_kind)
    has_allotment = ca.allotment_date is not None
    return BonusEffect(
        action_id=ca.id,
        account_id=account_id,
        instrument_id=ca.instrument_id,
        units_held=held,
        exact_units=credited + dropped,
        credited_units=credited,
        dropped_units=dropped,
        credited_on=ca.allotment_date if ca.allotment_date is not None else ca.ex_date,
        credited_on_is_allotment_date=has_allotment,
    )


def _credit_bonus(
    lots: deque[OpenLot],
    effect: BonusEffect,
    owner_pan: str | None,
    *,
    fmv_source: int | None = None,
) -> None:
    """Credit one bonus lot, carrying any bonus-stripping cost or unknown-cost mark from pending."""
    if effect.credited_units <= ZERO:
        return
    adjustment = effect.bonus_stripping_adjustment
    cost_known = not effect.bonus_stripping_cost_unknown
    lots.append(
        OpenLot(
            lot_id=bonus_lot_id(effect.action_id, effect.account_id),
            account_id=effect.account_id,
            instrument_id=effect.instrument_id,
            owner_pan=owner_pan,
            acq_date=effect.credited_on,
            event_type="BONUS",
            original_units=effect.credited_units,
            remaining_units=effect.credited_units,
            unit_cost=(adjustment / effect.credited_units if adjustment > ZERO else ZERO),
            remaining_cost=(adjustment if cost_known else ZERO),
            remaining_fees=ZERO,
            cost_known=cost_known,
            quality_note=(effect.bonus_stripping_note if not cost_known else None),
            fifo_key=produced_lot_key(effect.credited_on, effect.action_id),
            bonus_action_id=effect.action_id,
            bonus_stripping_adjustment=(adjustment if cost_known else ZERO),
            bonus_stripping_note=effect.bonus_stripping_note,
            fmv_2018_source_instrument_id=fmv_source,
        )
    )


def _retained_pct(ca: CorporateAction) -> Decimal | None:
    raw_pct = ca.detail.get("retained_cost_pct", "100")
    try:
        pct_val = Decimal(str(raw_pct if raw_pct not in (None, "") else "100"))
    except InvalidOperation:
        return None
    if not pct_val.is_finite() or pct_val < ZERO or pct_val > HUNDRED:
        return None
    return pct_val / HUNDRED


def _scale_pending_demerger(
    awaiting_credit: dict[tuple[int, int], _PendingBonus],
    account_id: int,
    ca: CorporateAction,
    effects: list[BonusEffect],
) -> None:
    pct = _retained_pct(ca)
    if pct is None or pct == ONE:
        return
    for key, pending in list(awaiting_credit.items()):
        if key[1] != account_id or pending.effect.bonus_stripping_adjustment <= ZERO:
            continue
        new_adj = pending.effect.bonus_stripping_adjustment * pct
        effect = replace(
            pending.effect,
            bonus_stripping_adjustment=new_adj,
            bonus_stripping_note=(
                bonus_cost_adjustment_note(new_adj)
                if pending.effect.bonus_stripping_note
                else pending.effect.bonus_stripping_note
            ),
        )
        effects[effects.index(pending.effect)] = effect
        awaiting_credit[key] = _PendingBonus(effect, pending.scaled, pending.den)


def _apply_pending_updates(
    awaiting_credit: dict[tuple[int, int], _PendingBonus],
    effects: list[BonusEffect],
    updates: Sequence[PendingBonusUpdate],
) -> None:
    for upd in updates:
        key = (upd.action_id, upd.account_id)
        pending = awaiting_credit.get(key)
        if pending is None:
            continue
        effect = pending.effect
        if (
            upd.add_amount == ZERO
            and not upd.add_note
            and not upd.cost_unknown_note
        ):
            continue
        new_effect = replace(
            effect,
            bonus_stripping_adjustment=effect.bonus_stripping_adjustment + upd.add_amount,
            bonus_stripping_note=_join_notes(
                effect.bonus_stripping_note, upd.add_note, upd.cost_unknown_note
            ),
            bonus_stripping_cost_unknown=(
                effect.bonus_stripping_cost_unknown or bool(upd.cost_unknown_note)
            ),
        )
        try:
            effects[effects.index(effect)] = new_effect
        except ValueError:
            pass
        awaiting_credit[key] = _PendingBonus(new_effect, pending.scaled, pending.den)


FMV_REFERENCE_DATE = date(2018, 1, 31)


def _isin_instrument_on_reference(ledger: Ledger, stored_iid: int) -> int:
    """The stored instrument id whose ISIN the share had on 31-Jan-2018 (issue #26, B3).

    Starts from the instrument the lot/row was recorded under and follows active links whose
    changed_on is on or before the reference date forward, or those dated after it backward, so
    a lot recorded under the old ISIN with a later link keeps the old ISIN's own value, and a lot
    recorded under the new ISIN with an earlier link uses the new ISIN's value.
    """
    links = ledger.instrument_links or ledger.memo.get("_instrument_links")
    if not links:
        return int(stored_iid)
    parsed: list[tuple[int, int, date]] = []
    for old_id, new_id, changed_on in links:
        try:
            changed = (
                changed_on
                if isinstance(changed_on, date)
                else date.fromisoformat(str(changed_on))
            )
        except ValueError:
            continue
        parsed.append((int(old_id), int(new_id), changed))
    current = int(stored_iid)
    for _ in range(len(parsed) + 2):
        moved = False
        for old_id, new_id, changed in parsed:
            if new_id == current and changed > FMV_REFERENCE_DATE:
                current = old_id
                moved = True
                break
        if moved:
            continue
        for old_id, new_id, changed in parsed:
            if old_id == current and changed <= FMV_REFERENCE_DATE:
                current = new_id
                moved = True
                break
        if not moved:
            break
    return current


def _lot_fmv_total(
    ledger: Ledger, lot: OpenLot, source_id: int
) -> tuple[Decimal | None, int]:
    """(total 31-Jan-2018 value on this lot, source instrument id that supplied it)."""
    source = lot.fmv_2018_source_instrument_id or _isin_instrument_on_reference(
        ledger, source_id
    )
    if lot.fmv_2018_carried:
        if lot.fmv_2018_per_unit is None:
            return None, source
        return lot.fmv_2018_per_unit * lot.remaining_units, source
    # A lot that has not carried a value uses the value of the ISIN it had on 31-Jan-2018.
    value = fmv_2018_value_for_instrument(ledger, source)
    if value is None:
        return None, source
    return value[0] * lot.remaining_units, source


def _share_out_units(eligible: Sequence[OpenLot], credited: Decimal) -> dict[int, Decimal]:
    """Each purchase's part of the `credited` new units, in proportion to its old units.

    The parts may be fractions of a share, as after a split: only the account as a whole is
    credited in whole shares. No purchase is rounded away, so each keeps its own cost and date.
    The parts add up to `credited` exactly; the last purchase takes what rounding leaves over.
    """
    ordered = sorted(
        eligible, key=lambda lot: ( _lot_fifo_key(lot), lot.lot_id)
    )
    out: dict[int, Decimal] = {}
    with localcontext() as ctx:
        ctx.prec = 60
        total_old = sum((lot.remaining_units for lot in ordered), ZERO)
        left = credited
        for lot in ordered[:-1]:
            part = (credited * lot.remaining_units / total_old).quantize(
                _UNIT_PART, rounding=ROUND_FLOOR
            )
            out[lot.lot_id] = part
            left -= part
        out[ordered[-1].lot_id] = left
    return out


def _share_units_for_account(
    lots: Sequence[OpenLot], ca: CorporateAction, target_kind: str
) -> tuple[Decimal, Decimal | None]:
    """(units credited to the account, fraction left out as cash, not counted)."""
    total_old = sum((lot.remaining_units for lot in lots), ZERO)
    if total_old <= ZERO or ca.ratio_den <= ZERO or ca.ratio_num <= ZERO:
        return ZERO, None
    with localcontext() as ctx:
        ctx.prec = 60
        scaled = total_old * ca.ratio_num
    if target_kind in BONUS_WHOLE_UNIT_KINDS:
        credited, dropped = _bonus_amounts(scaled, ca.ratio_den, target_kind)
        return credited, (dropped if dropped > ZERO else None)
    with localcontext() as ctx:
        ctx.prec = 60
        return scaled / ca.ratio_den, None


def _fraction_note(dropped: Decimal, action_word: str) -> str:
    shown = dropped.quantize(Decimal("0.0001"), rounding=ROUND_FLOOR)
    text = format(shown.normalize(), "f") if shown else "Less than 0.0001"
    return (
        f"{text} of a share was left out of the {action_word}; the company normally pays cash "
        "for it. Chavanni does not know the amount and has not counted it."
    )


def _synthetic_merger_event_id(ca: CorporateAction, account_id: int) -> int:
    """A negative event id for the closed lots of a merger that credited no whole share."""
    return -(4_000_000_000 + int(ca.id) * 1_000_000 + int(account_id))


def _apply_share_transition(
    lots: deque[OpenLot],
    ca: CorporateAction,
    account_id: int,
    owner_pan: str | None,
    ledger: Ledger | None,
    source_instrument_id: int,
    produced_lots: dict[tuple[int, int], list[tuple[date, OpenLot, int, int]]] | None,
    share_effects: list[ShareActionEffect] | None,
    next_corporate_lot_id: list[int] | None,
    closed_matches: list[ClosedLotMatch] | None = None,
) -> None:
    """Move lots to the resulting company of a share merger, or create them for a demerger.

    Shares and ETFs are credited whole per account, rounded down on the account's total (as for
    a bonus); each purchase keeps its own part of them, its cost and its date. Cost and fees are
    conserved to the paisa; the fraction's cost stays with the whole shares, and no cash is
    invented for it. A merger that credits less than one share closes the
    old lots as an unknown-price disposal instead of dropping their cost.
    """
    target_id = ca.new_instrument_id
    if target_id is None or ledger is None or produced_lots is None or share_effects is None:
        return
    if ca.ratio_den <= ZERO or ca.ratio_num <= ZERO or not lots:
        return
    target_inst = ledger.instruments.get(target_id)
    target_kind = target_inst.effective_kind if target_inst is not None else "equity"
    before_reference = ca.ex_date <= FMV_REFERENCE_DATE
    target_stored_id = (
        int(ca.stored_new_instrument_id)
        if ca.stored_new_instrument_id is not None
        else int(target_id)
    )
    source_stored_id = (
        int(ca.stored_instrument_id)
        if ca.stored_instrument_id is not None
        else int(source_instrument_id)
    )
    if ca.action_kind == "MERGER":
        eligible = [lot for lot in lots if lot.remaining_units > ZERO and lot.acq_date < ca.ex_date]
        if not eligible:
            return
        units_before = sum((lot.remaining_units for lot in eligible), ZERO)
        cost_before = sum((lot.cost_with_fees for lot in eligible), ZERO)
        credited, dropped = _share_units_for_account(eligible, ca, target_kind)
        fraction_note = _fraction_note(dropped, "merger") if dropped else None
        if credited <= ZERO:
            # Less than one new share: close the old lots at the effective date with an unknown
            # sale price so cost and gain stay visible as unknown and disappear from nowhere.
            if closed_matches is not None:
                for lot in eligible:
                    lots.remove(lot)
                    closed_matches.append(
                        ClosedLotMatch(
                            sell_event_id=_synthetic_merger_event_id(ca, account_id),
                            sell_event_type="MERGER",
                            lot_id=lot.lot_id,
                            lot_event_type=lot.event_type,
                            account_id=account_id,
                            instrument_id=source_instrument_id,
                            owner_pan=owner_pan,
                            acq_date=lot.acq_date,
                            sell_date=ca.ex_date,
                            units=lot.remaining_units,
                            cost_amount=lot.remaining_cost,
                            allocated_acq_fees=lot.remaining_fees,
                            sale_amount=ZERO,
                            allocated_sell_fees=ZERO,
                            stt=ZERO,
                            is_sgb_primary=lot.is_sgb_primary,
                            cost_known=lot.cost_known,
                            acquired_known=lot.acquired_known,
                            quality_note=lot.quality_note,
                            sale_price_known=False,
                            split_date=lot.split_date,
                            bonus_action_id=lot.bonus_action_id,
                            lot_account_id=lot.account_id,
                            bonus_stripping_adjustment=lot.bonus_stripping_adjustment,
                            bonus_stripping_note=lot.bonus_stripping_note,
                            statement_bonus_credit_id=lot.statement_bonus_credit_id,
                            fmv_2018_per_unit=lot.fmv_2018_per_unit,
                            fmv_2018_carried=lot.fmv_2018_carried,
                            fmv_2018_source_instrument_id=lot.fmv_2018_source_instrument_id,
                            origin_event_id=(
                                lot.origin_event_id
                                if lot.origin_event_id is not None
                                else lot.lot_id
                            ),
                            transfer_rule_ids=lot.transfer_rule_ids,
                            fifo_key=_lot_fifo_key(lot),
                        )
                    )
            share_effects.append(
                ShareActionEffect(
                    action_id=ca.id,
                    action_kind="MERGER",
                    account_id=account_id,
                    source_instrument_id=source_instrument_id,
                    new_instrument_id=target_id,
                    ex_date=ca.ex_date,
                    units_before=units_before,
                    units_after=ZERO,
                    cost_before=cost_before,
                    cost_after=ZERO,
                    dropped_units=dropped or ZERO,
                    fraction_note=fraction_note,
                )
            )
            return
        allocations = _share_out_units(eligible, credited)
        for lot in eligible:
            lots.remove(lot)
        new_total_units = ZERO
        target_source = _isin_instrument_on_reference(ledger, target_stored_id)
        for lot in sorted(eligible, key=lambda x: (x.acq_date, x.lot_id)):
            units = allocations.get(lot.lot_id, ZERO)
            if before_reference:
                fmv_total = None
                fmv_source = target_source
            else:
                fmv_total, fmv_source = _lot_fmv_total(ledger, lot, source_instrument_id)
            fmv_unit = (
                fmv_total / units if fmv_total is not None and units > ZERO else None
            )
            # After 31 Jan 2018 a missing value stays missing (carried True with no value);
            # on or before that date nothing is carried and the resulting company's own value applies.
            carried_fmv = not before_reference
            rule_parts = [*lot.transfer_rule_ids, "share_merger"]
            if not before_reference and fmv_total is not None:
                rule_parts.append("fmv_2018_merger_demerger")
            rules = tuple(dict.fromkeys(rule_parts))
            assert next_corporate_lot_id is not None
            new_id = next_corporate_lot_id[0]
            next_corporate_lot_id[0] -= 1
            new_lot = replace(
                lot,
                lot_id=new_id,
                instrument_id=target_id,
                event_type=lot.event_type,
                original_units=(_share_ratio_units(lot.original_units, ca) or units),
                remaining_units=units,
                remaining_cost=lot.remaining_cost,
                remaining_fees=lot.remaining_fees,
                unit_cost=(
                    (lot.remaining_cost + lot.remaining_fees) / units if units > ZERO else ZERO
                ),
                bonus_stripping_adjustment=lot.bonus_stripping_adjustment,
                queue_date=ca.ex_date,
                fmv_2018_per_unit=fmv_unit if not before_reference else None,
                fmv_2018_carried=carried_fmv,
                fmv_2018_source_instrument_id=(
                    fmv_source if not before_reference else target_source
                ),
                transfer_rule_ids=rules,
                fifo_key=_lot_fifo_key(lot),
                fraction_note=fraction_note,
            )
            # Re-bind the target ISIN source for an action on or before 31 Jan 2018.
            if before_reference:
                new_lot = replace(new_lot, fmv_2018_source_instrument_id=target_source)
            produced_lots[(target_id, account_id)].append(
                (ca.ex_date, new_lot, ca.id, source_instrument_id)
            )
            new_total_units += units
        share_effects.append(
            ShareActionEffect(
                action_id=ca.id,
                action_kind="MERGER",
                account_id=account_id,
                source_instrument_id=source_instrument_id,
                new_instrument_id=target_id,
                ex_date=ca.ex_date,
                units_before=units_before,
                units_after=new_total_units,
                cost_before=cost_before,
                cost_after=cost_before,
                dropped_units=dropped or ZERO,
                fraction_note=fraction_note,
            )
        )
        return
    # Demerger: split each lot's cost and 2018 value exactly by the cost share; the parent keeps
    # the remainder. Whole new shares are credited per account rounded down; the cost of the
    # fraction stays with those whole shares (never invented cash, never lost paise).
    pct = _retained_pct(ca)
    if pct is None:
        return
    new_fraction = ONE - pct
    eligible = [lot for lot in lots if lot.remaining_units > ZERO and lot.acq_date < ca.ex_date]
    if not eligible:
        return
    units_before = sum((lot.remaining_units for lot in eligible), ZERO)
    cost_before = sum((lot.cost_with_fees for lot in eligible), ZERO)
    credited, dropped = _share_units_for_account(eligible, ca, target_kind)
    fraction_note = _fraction_note(dropped, "demerger") if dropped else None
    if credited <= ZERO:
        # Less than one new share: the parent keeps the whole cost; the action says so.
        share_effects.append(
            ShareActionEffect(
                action_id=ca.id,
                action_kind="DEMERGER",
                account_id=account_id,
                source_instrument_id=source_instrument_id,
                new_instrument_id=target_id,
                ex_date=ca.ex_date,
                units_before=units_before,
                units_after=ZERO,
                cost_before=cost_before,
                cost_after=ZERO,
                dropped_units=dropped or ZERO,
                fraction_note=fraction_note,
            )
        )
        return
    allocations = _share_out_units(eligible, credited)
    new_total_units = ZERO
    new_cost_total = ZERO
    parent_source = _isin_instrument_on_reference(ledger, source_stored_id)
    child_source = _isin_instrument_on_reference(ledger, target_stored_id)
    for lot in sorted(eligible, key=lambda x: (x.acq_date, x.lot_id)):
        old_units = lot.remaining_units
        units = allocations.get(lot.lot_id, ZERO)
        old_cost = lot.remaining_cost
        old_fees = lot.remaining_fees
        old_adj = lot.bonus_stripping_adjustment
        if before_reference:
            fmv_total = None
            fmv_source = parent_source
            new_fmv_total: Decimal | None = None
        else:
            fmv_total, fmv_source = _lot_fmv_total(ledger, lot, source_instrument_id)
            new_fmv_total = (
                _split_new_part(fmv_total, new_fraction)
                if fmv_total is not None and fmv_total > ZERO
                else (ZERO if fmv_total is not None else None)
            )
        new_cost = _split_new_part(old_cost, new_fraction)
        new_fees = _split_new_part(old_fees, new_fraction)
        new_adj = _split_new_part(old_adj, new_fraction)
        # The parent keeps the retained share of cost, fees, adjustment and 2018 value.
        lot.remaining_cost = old_cost - new_cost
        lot.remaining_fees = old_fees - new_fees
        lot.bonus_stripping_adjustment = old_adj - new_adj
        if old_adj > ZERO and lot.bonus_stripping_note:
            lot.bonus_stripping_note = bonus_cost_adjustment_note(
                lot.bonus_stripping_adjustment
            )
        lot.unit_cost = (
            lot.remaining_cost / lot.remaining_units if lot.remaining_units > ZERO else ZERO
        )
        if before_reference:
            lot.fmv_2018_per_unit = None
            lot.fmv_2018_carried = False
            lot.fmv_2018_source_instrument_id = parent_source
        elif fmv_total is not None and new_fmv_total is not None:
            parent_fmv_total = fmv_total - new_fmv_total
            lot.fmv_2018_per_unit = parent_fmv_total / old_units if old_units > ZERO else None
            lot.fmv_2018_carried = True
            lot.fmv_2018_source_instrument_id = fmv_source
            lot.transfer_rule_ids = tuple(
                dict.fromkeys((*lot.transfer_rule_ids, "fmv_2018_merger_demerger"))
            )
        assert next_corporate_lot_id is not None
        new_id = next_corporate_lot_id[0]
        next_corporate_lot_id[0] -= 1
        if before_reference:
            child_fmv_unit = None
            child_carried = False
            child_source = _isin_instrument_on_reference(ledger, target_stored_id)
            child_rules = tuple(dict.fromkeys((*lot.transfer_rule_ids, "share_demerger")))
        elif fmv_total is not None and new_fmv_total is not None:
            child_fmv_unit = new_fmv_total / units if units > ZERO else None
            child_carried = True
            child_source = fmv_source
            child_rules = tuple(
                dict.fromkeys(
                    (*lot.transfer_rule_ids, "share_demerger", "fmv_2018_merger_demerger")
                )
            )
        else:
            # The parent's 2018 value is missing: it stays missing and never becomes zero.
            child_fmv_unit = None
            child_carried = True
            child_source = fmv_source if not before_reference else child_source
            child_rules = tuple(
                dict.fromkeys((*lot.transfer_rule_ids, "share_demerger"))
            )
        new_bonus_note = (
            bonus_cost_adjustment_note(new_adj)
            if new_adj > ZERO and lot.bonus_stripping_note
            else None
        )
        new_lot = replace(
            lot,
            lot_id=new_id,
            instrument_id=target_id,
            original_units=(_share_ratio_units(lot.original_units, ca) or units),
            remaining_units=units,
            unit_cost=(new_cost / units if units > ZERO else ZERO),
            remaining_cost=new_cost,
            remaining_fees=new_fees,
            bonus_stripping_adjustment=new_adj,
            bonus_stripping_note=new_bonus_note,
            fmv_2018_per_unit=child_fmv_unit,
            fmv_2018_carried=child_carried,
            fmv_2018_source_instrument_id=child_source,
            transfer_rule_ids=child_rules,
            queue_date=ca.ex_date,
            fifo_key=_lot_fifo_key(lot),
            fraction_note=fraction_note,
        )
        produced_lots[(target_id, account_id)].append(
            (ca.ex_date, new_lot, ca.id, source_instrument_id)
        )
        new_total_units += units
        new_cost_total += new_cost + new_fees
    share_effects.append(
        ShareActionEffect(
            action_id=ca.id,
            action_kind="DEMERGER",
            account_id=account_id,
            source_instrument_id=source_instrument_id,
            new_instrument_id=target_id,
            ex_date=ca.ex_date,
            units_before=units_before,
            units_after=new_total_units,
            cost_before=cost_before,
            cost_after=new_cost_total,
            new_cost_total=new_cost_total,
            dropped_units=dropped or ZERO,
            fraction_note=fraction_note,
        )
    )


def _convert_pending_bonus_on_merger(
    *,
    account_id: int,
    owner_pan: str | None,
    ca: CorporateAction,
    ledger: Ledger,
    source_instrument_id: int,
    target_id: int,
    target_stored_id: int,
    awaiting_credit: dict[tuple[int, int], _PendingBonus],
    effects: list[BonusEffect],
    produced_lots: dict[tuple[int, int], list[tuple[date, OpenLot, int, int]]] | None,
    next_corporate_lot_id: list[int] | None,
    cutoff: date | None,
) -> None:
    """Move a bonus still due on the old company across a merger (review note 8).

    The entitlement was fixed before the merger; each old bonus share becomes target shares at
    the merger ratio (whole shares, rounded down per account). If it cannot be converted to whole
    target shares the effect stays recorded with zero units and its dropped fraction note, never
    as old-company shares that no longer exist.
    """
    target_inst = ledger.instruments.get(target_id)
    target_kind = target_inst.effective_kind if target_inst is not None else "equity"
    for key, pending in list(awaiting_credit.items()):
        if key[1] != account_id:
            continue
        effect = pending.effect
        if int(effect.instrument_id) != int(source_instrument_id):
            continue
        converted, dropped = _bonus_amounts(
            effect.credited_units * ca.ratio_num, ca.ratio_den, target_kind
        )
        awaiting_credit.pop(key, None)
        adjustment = effect.bonus_stripping_adjustment
        cost_known = not effect.bonus_stripping_cost_unknown
        new_effect = replace(
            effect,
            instrument_id=target_id,
            units_held=(
                effect.units_held * ca.ratio_num / ca.ratio_den
                if ca.ratio_den > ZERO
                else effect.units_held
            ),
            exact_units=converted + dropped,
            credited_units=converted,
            dropped_units=dropped,
            bonus_stripping_adjustment=(adjustment if cost_known else ZERO),
        )
        try:
            effects[effects.index(effect)] = new_effect
        except ValueError:
            effects.append(new_effect)
        if converted <= ZERO or produced_lots is None:
            continue
        if cutoff is not None and effect.credited_on > cutoff:
            continue
        if next_corporate_lot_id is None:
            continue
        new_id = next_corporate_lot_id[0]
        next_corporate_lot_id[0] -= 1
        new_lot = OpenLot(
            lot_id=new_id,
            account_id=account_id,
            instrument_id=target_id,
            owner_pan=owner_pan,
            acq_date=effect.credited_on,
            event_type="BONUS",
            original_units=converted,
            remaining_units=converted,
            unit_cost=(adjustment / converted if adjustment > ZERO else ZERO),
            remaining_cost=(adjustment if cost_known else ZERO),
            remaining_fees=ZERO,
            cost_known=cost_known,
            quality_note=(effect.bonus_stripping_note if not cost_known else None),
            fifo_key=produced_lot_key(effect.credited_on, effect.action_id),
            bonus_action_id=effect.action_id,
            bonus_stripping_adjustment=(adjustment if cost_known else ZERO),
            bonus_stripping_note=effect.bonus_stripping_note,
            fmv_2018_source_instrument_id=_isin_instrument_on_reference(
                ledger, target_stored_id
            ),
        )
        produced_lots.setdefault((target_id, account_id), []).append(
            (effect.credited_on, new_lot, ca.id, source_instrument_id)
        )


def _run_action_step(
    step: _ActionStep,
    account_ids: Sequence[int],
    lots_by_acc: dict[int, deque[OpenLot]],
    owner_pan: str | None,
    instrument_kind: str,
    awaiting_credit: dict[tuple[int, int], _PendingBonus],
    effects: list[BonusEffect],
    *,
    ledger: Ledger | None = None,
    source_instrument_id: int | None = None,
    produced_lots: dict[tuple[int, int], list[tuple[date, OpenLot, int, int]]] | None = None,
    share_effects: list[ShareActionEffect] | None = None,
    next_corporate_lot_id: list[int] | None = None,
    split_credit_units: dict[tuple[int, int], Decimal] | None = None,
    closed_matches: list[ClosedLotMatch] | None = None,
    cutoff: date | None = None,
) -> None:
    """Run one step of a corporate action on every account of the instrument."""
    ca = step.action
    if (
        ca.action_kind in SHARE_CORPORATE_ACTION_KINDS
        and source_instrument_id is not None
        and not (ca.action_kind == "DEMERGER" and ca.new_instrument_id is None)
    ):
        for aid in account_ids:
            if ca.action_kind == "MERGER" and ca.new_instrument_id is not None and ledger is not None:
                _convert_pending_bonus_on_merger(
                    account_id=aid,
                    owner_pan=owner_pan,
                    ca=ca,
                    ledger=ledger,
                    source_instrument_id=source_instrument_id,
                    target_id=int(ca.new_instrument_id),
                    target_stored_id=(
                        int(ca.stored_new_instrument_id)
                        if ca.stored_new_instrument_id is not None
                        else int(ca.new_instrument_id)
                    ),
                    awaiting_credit=awaiting_credit,
                    effects=effects,
                    produced_lots=produced_lots,
                    next_corporate_lot_id=next_corporate_lot_id,
                    cutoff=cutoff,
                )
            _apply_share_transition(
                lots_by_acc[aid],
                ca,
                aid,
                owner_pan,
                ledger,
                source_instrument_id,
                produced_lots,
                share_effects,
                next_corporate_lot_id,
                closed_matches,
            )
        return
    resolution = (ledger.link_resolution or ledger.memo.get("_link_resolution")) if ledger is not None else None
    linked_split = bool(
        resolution is not None
        and source_instrument_id is not None
        and len(resolution.group_of(source_instrument_id)) > 1
    )
    for aid in account_ids:
        if ca.action_kind != "BONUS":
            before_split = ZERO
            if ca.action_kind == "SPLIT" and linked_split:
                before_split = sum(
                    (
                        lot.remaining_units
                        for lot in lots_by_acc[aid]
                        if lot.acq_date < ca.ex_date
                    ),
                    ZERO,
                )
            _apply_corporate_action(lots_by_acc[aid], ca, owner_pan, aid)
            if ca.action_kind == "SPLIT":
                if linked_split and split_credit_units is not None and before_split > ZERO:
                    after_split = sum(
                        (
                            lot.remaining_units
                            for lot in lots_by_acc[aid]
                            if lot.acq_date < ca.ex_date
                        ),
                        ZERO,
                    )
                    if after_split > ZERO:
                        key = (ca.id, aid)
                        split_credit_units[key] = split_credit_units.get(key, ZERO) + after_split
                _rescale_pending(awaiting_credit, aid, ca, instrument_kind, effects)
            elif ca.action_kind == "DEMERGER":
                _scale_pending_demerger(awaiting_credit, aid, ca, effects)
        elif step.phase == "credit":
            pending = awaiting_credit.pop((ca.id, aid), None)
            if pending is not None:
                _credit_bonus(
                    lots_by_acc[aid],
                    pending.effect,
                    owner_pan,
                    fmv_source=(
                        _isin_instrument_on_reference(
                            ledger,
                            int(ca.stored_instrument_id)
                            if ca.stored_instrument_id is not None
                            else int(ca.instrument_id),
                        )
                        if ledger is not None
                        else None
                    ),
                )
        else:
            effect = _bonus_effect(lots_by_acc[aid], ca, aid, instrument_kind)
            if effect is None:
                continue
            effects.append(effect)
            if step.phase == "entitle":
                held = effect.units_held
                awaiting_credit[(ca.id, aid)] = _PendingBonus(
                    effect, held * ca.ratio_num, ca.ratio_den
                )
            else:
                _credit_bonus(
                    lots_by_acc[aid],
                    effect,
                    owner_pan,
                    fmv_source=(
                        _isin_instrument_on_reference(
                            ledger,
                            int(ca.stored_instrument_id)
                            if ca.stored_instrument_id is not None
                            else int(ca.instrument_id),
                        )
                        if ledger is not None
                        else None
                    ),
                )


def _run_action_step_guarded(
    step: _ActionStep,
    account_ids: Sequence[int],
    lots_by_acc: dict[int, deque[OpenLot]],
    *,
    produced_lots: dict[tuple[int, int], list[tuple[date, OpenLot, int, int]]] | None,
    closed_matches: list[ClosedLotMatch] | None,
    **kwargs,
) -> None:
    """Run one action step and keep a last-guard check on total cost.

    If known cost disappears (more than a paise, after allowing for the action's closed
    disposals and produced target lots), the affected lots are marked cost-unknown with a reason
    instead of silently losing the cost (issue #26, B6).
    """
    before_known = True
    before_cost = ZERO
    for aid in account_ids:
        for lot in lots_by_acc[aid]:
            if lot.remaining_units <= ZERO:
                continue
            if not lot.cost_known:
                before_known = False
            else:
                before_cost += lot.remaining_cost + lot.remaining_fees
    produced_counts = {
        key: len(entries) for key, entries in (produced_lots or {}).items()
    }
    closed_before = len(closed_matches or ())
    _run_action_step(
        step,
        account_ids,
        lots_by_acc,
        produced_lots=produced_lots,
        closed_matches=closed_matches,
        **kwargs,
    )
    ca = step.action
    if (
        ca.action_kind not in ("SPLIT", "BONUS", "MERGER", "DEMERGER")
        or not before_known
        or (ca.action_kind == "DEMERGER" and ca.new_instrument_id is None)
    ):
        return
    after_known = True
    after_cost = ZERO
    touched_lots: list[OpenLot] = []
    for aid in account_ids:
        for lot in lots_by_acc[aid]:
            if lot.remaining_units <= ZERO:
                continue
            touched_lots.append(lot)
            if not lot.cost_known:
                after_known = False
            else:
                after_cost += lot.remaining_cost + lot.remaining_fees
    new_produced: list[tuple[date, OpenLot, int, int]] = []
    for key, entries in (produced_lots or {}).items():
        start = produced_counts.get(key, 0)
        for entry in entries[start:]:
            lot = entry[1]
            new_produced.append(entry)
            if lot.remaining_units <= ZERO:
                continue
            if not lot.cost_known:
                after_known = False
            else:
                after_cost += lot.remaining_cost + lot.remaining_fees
    new_closed = list((closed_matches or [])[closed_before:])
    for match in new_closed:
        if not match.cost_known:
            after_known = False
        else:
            after_cost += match.cost_amount + match.allocated_acq_fees
    if after_known and after_cost + Decimal("0.01") < before_cost:
        note = (
            "The action's total cost check did not add up, so this cost is shown as unknown "
            "instead of losing it."
        )
        for lot in touched_lots:
            lot.cost_known = False
            lot.quality_note = f"{lot.quality_note} {note}".strip() if lot.quality_note else note
        for _idx, (day, lot, aid, sid) in enumerate(new_produced):
            if lot in touched_lots:
                continue
            repl = replace(
                lot,
                cost_known=False,
                quality_note=f"{lot.quality_note} {note}".strip()
                if lot.quality_note
                else note,
            )
            for key, entries in (produced_lots or {}).items():
                for eidx in range(produced_counts.get(key, 0), len(entries)):
                    if entries[eidx][1] is lot:
                        entries[eidx] = (day, repl, aid, sid)
                        break
        for idx, match in enumerate(closed_matches or []):
            if idx >= closed_before:
                closed_matches[idx] = replace(
                    match,
                    cost_known=False,
                    quality_note=(
                        f"{match.quality_note} {note}".strip()
                        if match.quality_note
                        else note
                    ),
                )


def _apply_corporate_action(
    lots: deque[OpenLot], ca: CorporateAction, owner_pan: str | None, account_id: int
) -> None:
    """Apply a split or demerger to existing open lots in place (a bonus: `_bonus_effect`).

    See docs/tax-rules.md#corporate-actions-and-transfers and
    docs/tax-rules.md#grandfathering-31-jan-2018 (no 31-Jan-2018 value after a later split).
    """
    if not lots:
        return
    if ca.action_kind == "SPLIT":
        # A split lot keeps its original `acq_date` and its cost; `split_date` records the latest
        # split. Which of the two dates a sale counts from depends on gain or loss, and the
        # grandfathering test, so it is decided where the sale is classified, not here
        # (docs/tax-rules.md#corporate-actions-and-transfers, decision 1, #68).
        if ca.ratio_den <= ZERO or ca.ratio_num <= ZERO:
            return
        factor = ca.ratio_num / ca.ratio_den
        for lot in lots:
            if lot.acq_date < ca.ex_date:
                lot.remaining_units *= factor
                lot.original_units *= factor
                lot.unit_cost = (
                    lot.remaining_cost / lot.remaining_units
                    if lot.remaining_units > ZERO
                    else ZERO
                )
                lot.split_date = ca.ex_date
    elif ca.action_kind == "DEMERGER":
        pct = _retained_pct(ca)
        if pct is None:
            return
        for lot in lots:
            if lot.acq_date < ca.ex_date:
                old_adj = lot.bonus_stripping_adjustment
                lot.remaining_cost = lot.remaining_cost * pct
                lot.remaining_fees = lot.remaining_fees * pct
                lot.bonus_stripping_adjustment = old_adj * pct
                if old_adj > ZERO and lot.bonus_stripping_note:
                    lot.bonus_stripping_note = bonus_cost_adjustment_note(
                        lot.bonus_stripping_adjustment
                    )
                lot.unit_cost = (
                    lot.remaining_cost / lot.remaining_units
                    if lot.remaining_units > ZERO
                    else ZERO
                )


def _event_sort_key(ev: LedgerEvent) -> tuple[date, int, str, int]:
    # Same-day buys sort before sells. Intraday matching (match_same_day_trades) owns the
    # speculative rule; see docs/tax-rules.md#intraday-speculative
    if ev.event_type == "OPENING_LOT":
        prio = 0
    elif ev.event_type in ACQUISITION_EVENTS:
        prio = 1
    elif ev.event_type in DISPOSAL_EVENTS:
        prio = 2
    else:
        prio = 3
    exec_time = str(ev.detail.get("order_execution_time") or "")
    return (ev.trade_date, prio, exec_time, ev.id)


def _event_keys_map(
    ledger: Ledger, events: Sequence[LedgerEvent]
) -> dict[int, tuple[object, ...]]:
    """Compute the one source key of every event once for this set of rows."""
    keys: dict[int, tuple[object, ...]] = {}
    acc_cache: dict[int, tuple[object, ...]] = {}
    accounts = ledger.accounts
    memo = ledger.memo
    cache_key = ("_event_natural_keys", id(ledger.events), len(ledger.events))
    cached = memo.get(cache_key)
    if not isinstance(cached, dict):
        cached = {}
        memo[cache_key] = cached
    for ev in events:
        aid = ev.account_id
        acc_key = acc_cache.get(aid)
        if acc_key is None:
            acc = accounts.get(aid)
            if acc is None:
                acc_key = ("", "", "", 0)
            else:
                acc_key = (str(acc.kind), str(acc.institution), str(acc.external_id), int(acc.id))
            acc_cache[aid] = acc_key
        key = cached.get(ev.id)
        if key is None:
            key = event_source_natural_key(ev, None, account_key=acc_key)
            if ev.id > 0:
                cached[ev.id] = key
        keys[ev.id] = key
    return keys


def _sort_events_unified(
    ledger: Ledger, events: Sequence[LedgerEvent]
) -> list[LedgerEvent]:
    rows = list(events)
    if not rows:
        return rows
    keys = _event_keys_map(ledger, rows)
    pairs = [(keys[ev.id], ev) for ev in rows]
    pairs.sort(key=lambda item: item[0])
    return [ev for _key, ev in pairs]


def _lot_fifo_key(lot: OpenLot) -> tuple[object, ...]:
    return lot.fifo_key or default_lot_key(lot.acq_date, lot.lot_id)


def _event_lot_fifo_key(
    ev: LedgerEvent,
    acc: Account | None,
    *,
    acq_date: date,
) -> tuple[object, ...]:
    """FIFO key of a lot opened by an event: same key shape as the event, keyed by acq date."""
    return event_source_natural_key(ev, acc, date_override=acq_date)

PAISE = Decimal("0.01")


def _stt_from_detail(detail: Mapping[str, object]) -> Decimal:
    raw = detail.get("stt")
    if raw is None or raw == "":
        return ZERO
    return Decimal(str(raw))


@dataclass(frozen=True, slots=True)
class FillRemainder:
    """The part of a BUY or SELL fill that is not matched same-day (issue #16)."""

    units: Decimal
    amount: Decimal
    fees: Decimal
    stt: Decimal


@dataclass(frozen=True, slots=True)
class SameDayMatchResult:
    """Speculative same-day matches plus the delivered remainder of every matched fill."""

    matches: tuple[SpeculativeMatch, ...] = ()
    remainders: dict[int, FillRemainder] = field(default_factory=dict)


def _split_fill_value(total: Decimal, slice_units: Sequence[Decimal]) -> list[Decimal]:
    """Split a fill amount/fee/STT across slices by quantity, losing no paise.

    Every slice except the last is rounded to paise; the last slice (the delivered remainder when
    there is one, otherwise the last intraday pair slice) takes the rounding difference, so the
    slices always add up to ``total`` exactly.
    """
    total_qty = sum(slice_units, ZERO)
    if not slice_units:
        return []
    if len(slice_units) == 1:
        return [total]
    out: list[Decimal] = []
    allocated = ZERO
    for units in slice_units[:-1]:
        part = (total * units / total_qty).quantize(PAISE)
        out.append(part)
        allocated += part
    out.append(total - allocated)
    return out


# See docs/tax-rules.md#intraday-speculative
def match_same_day_trades(
    events: Sequence[LedgerEvent],
    *,
    instrument_kind: str,
    accounts: Mapping[int, Account],
) -> SameDayMatchResult:
    """Match a day's BUY and SELL fills in the same account and instrument (issue #16).

    # See docs/tax-rules.md#intraday-speculative

    The rule lives here so it can be changed in one place:

    - Only equity and ETF instruments, by ``effective_kind``, take part. Mutual funds, SGBs and
      everything else stay on plain FIFO.
    - For one account, one instrument and one trade date, the day's BUY fills and SELL fills are
      matched up to the smaller total quantity, whatever their order. Matched units are
      speculative / intraday and never touch older lots or become a lot.
    - Only the net remainder goes through normal FIFO: a net sell consumes the oldest lots, and a
      net buy becomes a new lot dated that trade day at the day's remaining buy cost.
    - It never matches across accounts or brokers.

    Within a day both sides are taken in ``_event_sort_key`` order (execution time, then position,
    then id). The earliest buy fills and earliest sell fills are matched first, so when buys exceed
    sells the intraday cost comes from the earliest buy fills and the latest buy fill(s) — including
    the remainder of a partly matched fill — become the new lot. Each fill's amount, fees and STT
    are split across its intraday slices and its delivered remainder in that order; non-last slices
    are rounded to paise and the last slice takes the rounding difference (see
    ``_split_fill_value``). Every matched event gets a remainder entry, with zero units when fully
    matched, so the replay skips it for FIFO.
    """
    if instrument_kind not in ("equity", "etf"):
        return SameDayMatchResult()

    by_day: dict[tuple[int, int, date], list[LedgerEvent]] = defaultdict(list)
    for ev in events:
        # A depository row the user priced (a BUY or SELL with the marker) is the depository's
        # own row, never a broker's intraday trade.
        if (
            ev.event_type in ("BUY", "SELL")
            and not is_depository_row(ev)
            and abs(ev.quantity) > ZERO
        ):
            by_day[(ev.account_id, ev.instrument_id, ev.trade_date)].append(ev)

    matches: list[SpeculativeMatch] = []
    remainders: dict[int, FillRemainder] = {}
    for (account_id, instrument_id, day), day_events in sorted(
        by_day.items(), key=lambda item: (item[0][2], item[0][0], item[0][1])
    ):
        def _fill_key(ev: LedgerEvent) -> tuple[object, ...]:
            return event_source_natural_key(ev, accounts.get(ev.account_id))

        buys = _sort_event_part(
            [ev for ev in day_events if ev.event_type == "BUY"], _fill_key
        )
        sells = _sort_event_part(
            [ev for ev in day_events if ev.event_type == "SELL"], _fill_key
        )
        if not buys or not sells:
            continue
        total_buy = sum((abs(ev.quantity) for ev in buys), ZERO)
        total_sell = sum((abs(ev.quantity) for ev in sells), ZERO)
        match_qty = min(total_buy, total_sell)
        if match_qty <= ZERO:
            continue

        # Earliest fills on each side are matched first.
        buy_match: dict[int, Decimal] = {}
        remaining = match_qty
        for ev in buys:
            take = min(abs(ev.quantity), remaining)
            if take > ZERO:
                buy_match[ev.id] = take
            remaining -= take
            if remaining <= ZERO:
                break
        sell_match: dict[int, Decimal] = {}
        remaining = match_qty
        for ev in sells:
            take = min(abs(ev.quantity), remaining)
            if take > ZERO:
                sell_match[ev.id] = take
            remaining -= take
            if remaining <= ZERO:
                break

        buy_ids = [ev.id for ev in buys if ev.id in buy_match]
        sell_ids = [ev.id for ev in sells if ev.id in sell_match]
        buy_by_id = {ev.id: ev for ev in buys}
        sell_by_id = {ev.id: ev for ev in sells}
        pairs: list[tuple[LedgerEvent, LedgerEvent, Decimal]] = []
        bi = si = 0
        buy_left = buy_match[buy_ids[0]]
        sell_left = sell_match[sell_ids[0]]
        while bi < len(buy_ids) and si < len(sell_ids):
            units = min(buy_left, sell_left)
            pairs.append((buy_by_id[buy_ids[bi]], sell_by_id[sell_ids[si]], units))
            buy_left -= units
            sell_left -= units
            if buy_left <= ZERO:
                bi += 1
                if bi < len(buy_ids):
                    buy_left = buy_match[buy_ids[bi]]
            if sell_left <= ZERO:
                si += 1
                if si < len(sell_ids):
                    sell_left = sell_match[sell_ids[si]]

        buy_parts: dict[int, list[tuple[int, Decimal]]] = defaultdict(list)
        sell_parts: dict[int, list[tuple[int, Decimal]]] = defaultdict(list)
        for pair_idx, (buy_ev, sell_ev, units) in enumerate(pairs):
            buy_parts[buy_ev.id].append((pair_idx, units))
            sell_parts[sell_ev.id].append((pair_idx, units))

        def allocate_side(
            fills: Sequence[LedgerEvent],
            parts: Mapping[int, list[tuple[int, Decimal]]],
        ) -> tuple[
            dict[int, tuple[Decimal, Decimal, Decimal, Decimal]],
            dict[int, FillRemainder],
        ]:
            allocations: dict[int, tuple[Decimal, Decimal, Decimal, Decimal]] = {}
            side_remainders: dict[int, FillRemainder] = {}
            for fill in fills:
                entries = parts.get(fill.id)
                if not entries:
                    continue
                slice_units = [units for _, units in entries]
                delivered = abs(fill.quantity) - sum(slice_units, ZERO)
                if delivered > ZERO:
                    slice_units.append(delivered)
                amounts = _split_fill_value(fill.amount, slice_units)
                fees = _split_fill_value(fill.fees, slice_units)
                stts = _split_fill_value(_stt_from_detail(fill.detail), slice_units)
                for i, (pair_idx, units) in enumerate(entries):
                    allocations[pair_idx] = (units, amounts[i], fees[i], stts[i])
                if delivered > ZERO:
                    side_remainders[fill.id] = FillRemainder(
                        units=delivered,
                        amount=amounts[-1],
                        fees=fees[-1],
                        stt=stts[-1],
                    )
                else:
                    side_remainders[fill.id] = FillRemainder(ZERO, ZERO, ZERO, ZERO)
            return allocations, side_remainders

        buy_alloc, buy_remainders = allocate_side(buys, buy_parts)
        sell_alloc, sell_remainders = allocate_side(sells, sell_parts)
        remainders.update(buy_remainders)
        remainders.update(sell_remainders)

        account = accounts.get(account_id)
        owner_pan = account.owner_pan if account is not None else None
        for pair_idx, (buy_ev, sell_ev, units) in enumerate(pairs):
            bq, ba, bf, bstt = buy_alloc[pair_idx]
            sq, sa, sf, sstt = sell_alloc[pair_idx]
            assert bq == sq == units
            matches.append(
                SpeculativeMatch(
                    buy_event_id=buy_ev.id,
                    sell_event_id=sell_ev.id,
                    account_id=account_id,
                    instrument_id=instrument_id,
                    owner_pan=owner_pan,
                    trade_date=day,
                    units=units,
                    buy_amount=ba,
                    buy_fees=bf,
                    buy_stt=bstt,
                    sale_amount=sa,
                    sale_fees=sf,
                    sale_stt=sstt,
                )
            )

    return SameDayMatchResult(matches=tuple(matches), remainders=remainders)


Checkpoint = tuple[Decimal, Decimal, Decimal | None, Decimal, Decimal]
"""(units, remaining cost incl. fees, cash-ledger value or None, remaining cost of lots whose cost
is known, bonus units due but not credited) for one (account, instrument).

The first four fields are credited units/lots only; the last is the value of shares entitled at an
earlier ex-date and credited later, valued alongside units from that ex-date on."""


def connected_shares(ledger: Ledger, instrument_ids: Iterable[int]) -> set[int]:
    """These shares and all that saved mergers and demergers join to them, in either direction."""
    connected = set(instrument_ids)
    joined: dict[int, set[int]] = defaultdict(set)
    for iid, actions in ledger.corporate_actions.items():
        for ca in actions:
            if ca.action_kind in SHARE_CORPORATE_ACTION_KINDS and ca.new_instrument_id is not None:
                joined[iid].add(int(ca.new_instrument_id))
                joined[int(ca.new_instrument_id)].add(iid)
    todo = list(connected)
    while todo:
        for other in joined.get(todo.pop(), ()):
            if other in ledger.instruments and other not in connected:
                connected.add(other)
                todo.append(other)
    return connected


def replay_with_actions(
    ledger: Ledger,
    instrument_id: int,
    actions: list[CorporateAction],
    *,
    as_of: date | None = None,
    extra_instrument_ids: Sequence[int] = (),
) -> ReplayResult:
    """Replay one instrument with `actions`, working out statement balances again from their Q.

    A merger or demerger also brings in its resulting company's events and saved actions, so the
    preview shows both sides of the transition.
    """
    target_ids = {
        int(ca.new_instrument_id)
        for ca in actions
        if ca.action_kind in SHARE_CORPORATE_ACTION_KINDS
        and ca.new_instrument_id is not None
    } | {
        int(iid) for iid in extra_instrument_ids if int(iid) in ledger.instruments
    }
    connected = connected_shares(ledger, {instrument_id} | target_ids)
    raw_events: list[LedgerEvent] = []
    # The actions decide again which rows name a share that was replaced by then.
    for ev in ledger.listed_events:
        if ev.instrument_id not in connected:
            continue
        if ev.event_type == "OPENING_LOT" and ev.statement_units is not None:
            ev = replace(
                ev,
                quantity=ev.statement_units,
                statement_units=None,
                statement_explained=None,
            )
        raw_events.append(ev)
    action_map = {
        iid: sorted(cas, key=corporate_action_order)
        for iid, cas in ledger.corporate_actions.items()
        if iid in connected and iid != instrument_id
    }
    action_map[instrument_id] = sorted(actions, key=corporate_action_order)
    scoped = replace(
        ledger,
        events=raw_events,
        corporate_actions=action_map,
        memo={},
    )
    settle_replaced_share_rows(scoped, _units_at_day_end)
    rep, _ = _replay(scoped, as_of or ledger.as_of, None)
    return rep


def replay_lots(
    ledger: Ledger, as_of: date | None = None, *, carry_moves: bool = True
) -> ReplayResult:
    """Replay FIFO lots per (account_id, instrument_id) up to `as_of`.

    `carry_moves=False` is the test-only comparison replay with matched moves not carrying facts.
    """
    return _replay(ledger, as_of or ledger.as_of, None, carry_moves=carry_moves)[0]


def replay_checkpoints(
    ledger: Ledger, dates: list[date], *, carry_moves: bool = True
) -> dict[tuple[int, int], list[Checkpoint]]:
    """Return per-(account, instrument) state at each date in ONE forward FIFO pass.

    `dates` must be sorted ascending and unique; each returned list is index-aligned with it.
    State at date d is identical to `replay_lots(ledger, as_of=d)` (events with trade_date <= d and
    corporate actions with ex_date <= d applied).
    """
    if not dates:
        return {}
    if any(dates[i] >= dates[i + 1] for i in range(len(dates) - 1)):
        raise ValueError("replay_checkpoints requires sorted, unique dates")
    return _replay(ledger, dates[-1], dates, carry_moves=carry_moves)[1]


def _lots_checkpoint(lots: deque[OpenLot], pending_units: Decimal = ZERO) -> Checkpoint:
    units = ZERO
    cost = ZERO
    known_cost = ZERO
    for lot in lots:
        if lot.remaining_units > ZERO:
            units += lot.remaining_units
            cost += lot.paid_cost_with_fees
            if lot.cost_known:
                known_cost += lot.paid_cost_with_fees
    return (units, cost, None, known_cost, pending_units)


def pending_bonus_units(effects: Iterable[BonusEffect]) -> Decimal:
    """The one place that adds up shares due but not yet credited (issue #25)."""
    return sum((e.credited_units for e in effects if e.credited_units > ZERO), ZERO)


def due_bonuses(ledger: Ledger, rep: ReplayResult, pan: str | None = None) -> list[BonusEffect]:
    """Bonuses due but not yet credited to the accounts in scope (issue #25)."""
    out: list[BonusEffect] = []
    for effect in rep.pending_bonus_credits:
        acc = ledger.accounts.get(effect.account_id)
        if acc is None or (pan and acc.owner_pan != pan):
            continue
        if acc.status == "superseded" or acc.superseded_by is not None:
            continue
        out.append(effect)
    return out


def _pending_units_for(
    awaiting_credit: Mapping[tuple[int, int], _PendingBonus], account_id: int
) -> Decimal:
    """Shares due for one account at a checkpoint: entitled, not yet credited (issue #25)."""
    return pending_bonus_units(
        pending.effect for (_, aid), pending in awaiting_credit.items() if aid == account_id
    )


def _join_notes(*notes: str | None) -> str | None:
    kept = list(dict.fromkeys(n for n in notes if n))
    return " ".join(kept) if kept else None


def _plain_decimal_text(value: Decimal) -> str:
    """Plain decimal text without exponent or trailing fractional zeros (no context rounding)."""
    if value == ZERO:
        return "0"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text if text not in ("-0", "") else "0"


def _bonus_unit_noun(count: Decimal, whole_units: bool) -> str:
    base = "share" if whole_units else "unit"
    return base if count == 1 else f"{base}s"


def pending_bonus_summary(effects: Sequence[BonusEffect], *, whole_units: bool) -> str | None:
    """One sentence for a holding with shares due: "Includes 100 bonus shares due on 15 Dec 2026."""
    by_date: dict[date, Decimal] = {}
    for effect in effects:
        if effect.credited_units > ZERO:
            by_date[effect.credited_on] = by_date.get(effect.credited_on, ZERO) + effect.credited_units
    if not by_date:
        return None
    parts: list[str] = []
    for due in sorted(by_date):
        count = by_date[due]
        noun = _bonus_unit_noun(count, whole_units)
        parts.append(
            f"{_plain_decimal_text(count)} bonus {noun} due on {due.day} {due:%b} {due.year}"
        )
    return "Includes " + " and ".join(parts) + "."


def _account_order_key(ledger: Ledger, account_id: int) -> tuple[int, str, str, str, int]:
    acc = ledger.accounts[account_id]
    broker = acc.kind == "broker" or acc.institution == "Zerodha"
    return (0 if broker else 1, acc.kind, acc.institution, acc.external_id, account_id)


def _merge_pool_events(
    ledger: Ledger,
    keys: list[tuple[int, int]],
    grouped_events: dict[tuple[int, int], list[LedgerEvent]],
    account_ids: list[int],
) -> list[LedgerEvent]:
    """Sort every event in a pool with the one source key (never merge differently sorted lists)."""
    _ = account_ids
    all_events: list[LedgerEvent] = []
    for key in keys:
        all_events.extend(grouped_events[key])
    return all_events

def _units_in_lots(lots: Iterable[OpenLot]) -> Decimal:
    return sum((lot.remaining_units for lot in lots), ZERO)


_OPENING_ROLE_ORDER = {
    "broker": 0,
    "numbered_folio": 1,
    "demat": 2,
    "unnumbered_folio": 3,
}


def _is_statement_opening(ev: LedgerEvent) -> bool:
    return ev.event_type == "OPENING_LOT" and is_opening_balance(ev.detail)


def _opening_cost_known(ev: LedgerEvent) -> bool:
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    return bool(detail.get("cost_known"))


def _opening_sort_key(ledger: Ledger, ev: LedgerEvent) -> tuple[object, ...]:
    acc = ledger.accounts[ev.account_id]
    return (
        ev.trade_date,
        0 if _opening_cost_known(ev) else 1,
        _OPENING_ROLE_ORDER.get(_account_role(acc), 4),
        acc.external_id or "",
        acc.institution or "",
        acc.kind,
        abs(ev.quantity),
        ev.amount,
        ev.price,
        ev.dedup_key,
        ev.source_kind,
        ev.occurrence_index,
    )


def _folio_opening_sort_key(ledger: Ledger, ev: LedgerEvent) -> tuple[object, ...]:
    acc = ledger.accounts[ev.account_id]
    return (
        0 if _opening_cost_known(ev) else 1,
        folio_exactness(acc.external_id),
        acc.external_id or "",
        acc.institution or "",
        acc.kind or "",
        _opening_q(ev),
        ev.amount,
        ev.dedup_key,
        ev.source_kind,
        ev.occurrence_index,
    )


def _opening_q(ev: LedgerEvent) -> Decimal:
    if ev.statement_units is not None:
        return abs(ev.statement_units)
    return abs(ev.quantity)


def _event_day_category(ledger: Ledger, ev: LedgerEvent) -> int:
    """Order inside a day: depository rows, statement balances, broker trades, folio balances.

    Rows printed later that name a share replaced on the next day come last.
    """
    if ev.printed_date is not None:
        return 4
    if _is_statement_opening(ev):
        role = _account_role(ledger.accounts[ev.account_id])
        return 1 if role in ("demat", "broker") else 3
    if is_depository_row(ev) or ev.event_type in ("BONUS", "SPLIT"):
        return 0
    return 2


def _reorder_matched_day(
    day_events: list[LedgerEvent],
    matches: EventPairMatches,
    same_day_ids: set[int],
) -> list[LedgerEvent]:
    """Reorder matched rows: out after the sender's own purchases, before any same-day credit.

    An outgoing row whose credit is on a later day also runs after the purchases of its account
    that day, so it finds the units in its own demat instead of leaving an unmatched disposal.
    """
    day_ids = {ev.id for ev in day_events}
    by_id = {ev.id: ev for ev in day_events}
    moving: set[int] = set()
    links: list[tuple[int, int]] = []
    for out_id, in_id in matches.out_to_in.items():
        if out_id not in day_ids:
            continue
        if out_id in same_day_ids and in_id in day_ids:
            moving.update((out_id, in_id))
            links.append((out_id, in_id))
        elif in_id not in day_ids:
            moving.add(out_id)
    if not moving:
        return day_events
    original_pos = {ev.id: i for i, ev in enumerate(day_events)}
    rest = [ev for ev in day_events if ev.id not in moving]
    adj: dict[int, list[int]] = defaultdict(list)
    indeg = {ev.id: 0 for ev in day_events}

    def reaches(start: int, target: int) -> bool:
        seen = {start}
        stack = [start]
        while stack:
            cur = stack.pop()
            for nxt in adj.get(cur, ()):
                if nxt == target:
                    return True
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return False

    def add_edge(u: int, v: int) -> None:
        if u == v or reaches(u, v) or reaches(v, u):
            return
        adj[u].append(v)
        indeg[v] += 1

    for out_id, in_id in links:
        add_edge(out_id, in_id)
    incoming = {in_id: out_id for out_id, in_id in links}
    for in_id, paired_out in incoming.items():
        in_ev = by_id[in_id]
        for out_id in day_ids.intersection(matches.out_to_in):
            out_ev = by_id[out_id]
            if (
                out_id in moving
                and out_id != paired_out
                and out_ev.account_id == in_ev.account_id
                and out_ev.instrument_id == in_ev.instrument_id
            ):
                add_edge(in_id, out_id)
    for out_id in moving:
        out_acc = by_id[out_id].account_id
        for ev in rest:
            if (
                ev.account_id == out_acc
                and ev.event_type in ACQUISITION_EVENTS
                and not _is_statement_opening(ev)
            ):
                add_edge(ev.id, out_id)
    for ev in rest:
        if (
            matches.in_to_out
            and ev.id in matches.in_to_out
            and ev.event_type in ACQUISITION_EVENTS
        ):
            for other in rest:
                if (
                    other.id != ev.id
                    and other.account_id == ev.account_id
                    and other.event_type in ACQUISITION_EVENTS
                    and not _is_statement_opening(other)
                    and not (matches.in_to_out and other.id in matches.in_to_out)
                ):
                    add_edge(other.id, ev.id)
    for ev in rest:
        if ev.event_type in DISPOSAL_EVENTS:
            for moved_id in moving:
                add_edge(moved_id, ev.id)

    ready = sorted((eid for eid, deg in indeg.items() if deg == 0), key=original_pos.__getitem__)
    ordered: list[int] = []
    done: set[int] = set()
    while ready:
        eid = ready.pop(0)
        ordered.append(eid)
        done.add(eid)
        for nxt in adj.get(eid, ()):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
                ready.sort(key=original_pos.__getitem__)
    ordered.extend(ev.id for ev in day_events if ev.id not in done)
    return [by_id[eid] for eid in ordered]


def _subset_for_sum(rows: list[tuple[int, Decimal]], target: Decimal) -> tuple[int, ...] | None:
    """Indices of a deterministic subset (at least two rows) adding up to target, if any."""
    if len(rows) < 2 or target <= ZERO:
        return None
    reachable: dict[Decimal, tuple[int, ...]] = {ZERO: ()}
    for idx, (_row_id, qty) in enumerate(rows):
        additions: dict[Decimal, tuple[int, ...]] = {}
        for total, chosen in reachable.items():
            new_total = total + qty
            if new_total > target:
                continue
            candidate = (*chosen, idx)
            if new_total == target:
                return candidate
            if new_total not in reachable and new_total not in additions:
                additions[new_total] = candidate
        for total, chosen in additions.items():
            reachable.setdefault(total, chosen)
        if len(reachable) > 4096:
            break
    return None


def _fast_row_index(ev: LedgerEvent) -> int:
    detail = ev.detail if isinstance(ev.detail, dict) else None
    if detail is not None:
        raw = detail.get("_row_index", detail.get("row_index"))
        if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw <= 10_000_000:
            return raw
        if raw is not None:
            parsed = safe_row_index(detail)
            if parsed is not None:
                return parsed
    return 10**9


def _sort_event_part(
    events: list[LedgerEvent], key_fn
) -> list[LedgerEvent]:
    """Sort by the unified key; row index only breaks ties inside one file."""
    if len(events) < 2:
        return list(events)
    decorated = [(key_fn(ev), ev) for ev in events]
    decorated.sort(key=lambda item: item[0])
    out: list[LedgerEvent] = []
    i = 0
    while i < len(decorated):
        j = i + 1
        while j < len(decorated) and decorated[j][0] == decorated[i][0]:
            j += 1
        group = [item[1] for item in decorated[i:j]]
        if len(group) > 1:
            file_ids = {ev.import_file_id for ev in group}
            if len(file_ids) == 1 and next(iter(file_ids)) is not None:
                rows = [_fast_row_index(ev) for ev in group]
                if any(rows[k] > rows[k + 1] for k in range(len(rows) - 1)):
                    group = [ev for _r, ev in sorted(zip(rows, group, strict=True), key=lambda x: x[0])]
        out.extend(group)
        i = j
    return out


def _ordered_replay_events(
    ledger: Ledger,
    events_all: list[LedgerEvent],
    matches: EventPairMatches | None = None,
    same_day_ids: set[int] | None = None,
    *,
    keys: Mapping[int, tuple[object, ...]] | None = None,
) -> list[LedgerEvent]:
    by_day: dict[date, list[LedgerEvent]] = defaultdict(list)
    for ev in events_all:
        by_day[ev.trade_date].append(ev)
    if keys is None:
        keys = _event_keys_map(ledger, events_all)
    out: list[LedgerEvent] = []
    for day in sorted(by_day):
        day_rows = by_day[day]
        cats: dict[int, list[LedgerEvent]] = {0: [], 1: [], 2: [], 3: [], 4: []}
        for ev in day_rows:
            cats[_event_day_category(ledger, ev)].append(ev)
        # Statement balances keep their own established order (known-cost balances first),
        # never the row source key.
        cats[1] = sorted(cats[1], key=lambda e: _opening_sort_key(ledger, e))
        for cat in (0, 2):
            cats[cat] = _sort_event_part(cats[cat], lambda e: keys[e.id])
        cats[3] = sorted(cats[3], key=lambda e: _folio_opening_sort_key(ledger, e))
        cats[4] = _sort_event_part(
            cats[4], lambda e, day=day: (e.printed_date or day, keys[e.id])
        )
        for part in ([*cats[0], *cats[1], *cats[2], *cats[3]], cats[4]):
            if matches is not None:
                part = _reorder_matched_day(part, matches, same_day_ids or set())
            out.extend(part)
    return out


def _move_oldest_lots(
    ledger: Ledger,
    lots_by_acc: dict[int, deque[OpenLot]],
    donor_limits: dict[int, Decimal],
    recipient_aid: int,
    amount: Decimal,
    account_rank: dict[int, int],
    next_lot_id: list[int],
) -> Decimal:
    """Move up to amount units from donor accounts (oldest lots first) to recipient. Returns moved."""
    remaining = amount
    moved_lots: list[OpenLot] = []
    moved_total = ZERO
    while remaining > ZERO:
        best: tuple[tuple[object, ...], int, OpenLot, int] | None = None
        for donor_aid, limit in donor_limits.items():
            if limit <= ZERO or donor_aid == recipient_aid:
                continue
            for idx, lot in enumerate(lots_by_acc[donor_aid]):
                if lot.remaining_units <= ZERO:
                    continue
                key = (
                    lot_queue_date(lot),
                    account_rank.get(donor_aid, 999999),
                    idx,
                    lot.recorded_on or lot.acq_date,
                    lot.event_type,
                    lot.original_units,
                    lot.remaining_units,
                    lot.unit_cost,
                    lot.fifo_key,
                )
                if best is None or key < best[0]:
                    best = (key, donor_aid, lot, idx)
        if best is None:
            break
        _, donor_aid, lot, _idx = best
        take = min(remaining, lot.remaining_units, donor_limits[donor_aid])
        if take <= ZERO:
            break
        if take == lot.remaining_units:
            lots_by_acc[donor_aid].remove(lot)
            moved = replace(lot, account_id=recipient_aid)
        else:
            frac = take / lot.remaining_units
            cost_amt = lot.remaining_cost * frac
            fee_amt = lot.remaining_fees * frac
            adj_amt = lot.bonus_stripping_adjustment * frac
            old_note = lot.bonus_stripping_note
            lot.remaining_units -= take
            lot.remaining_cost -= cost_amt
            lot.remaining_fees -= fee_amt
            lot.bonus_stripping_adjustment -= adj_amt
            if adj_amt > ZERO and old_note:
                lot.bonus_stripping_note = updated_bonus_cost_adjustment_note(
                    old_note, lot.bonus_stripping_adjustment
                )
                moved_note = updated_bonus_cost_adjustment_note(old_note, adj_amt)
            else:
                moved_note = old_note
            new_id = next_lot_id[0]
            next_lot_id[0] -= 1
            moved = replace(
                lot,
                lot_id=new_id,
                account_id=recipient_aid,
                original_units=take,
                remaining_units=take,
                remaining_cost=cost_amt,
                remaining_fees=fee_amt,
                bonus_stripping_adjustment=adj_amt,
                bonus_stripping_note=moved_note,
            )
        moved_lots.append(moved)
        donor_limits[donor_aid] -= take
        remaining -= take
        moved_total += take
    if moved_lots:
        rebuilt = list(lots_by_acc[recipient_aid]) + moved_lots
        rebuilt.sort(key=lot_queue_date)
        lots_by_acc[recipient_aid] = deque(rebuilt)
    return moved_total


_AssignedState = tuple[dict[int, Decimal], dict[int, Decimal], dict[int, Decimal]]


@dataclass(slots=True)
class _BrokerAssignments:
    """Broker units promised to each demat's statement (total, and the unknown-link part).

    `away` counts, per demat, the units of its linked brokers that its own last statement no longer
    showed: they left it, so another demat's statement may explain them like unknown-link units.
    """

    total: dict[int, Decimal] = field(default_factory=dict)
    unknown: dict[int, Decimal] = field(default_factory=dict)
    away: dict[int, Decimal] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.total)

    def snapshot(self) -> _AssignedState:
        return dict(self.total), dict(self.unknown), dict(self.away)

    def set(self, aid: int, total: Decimal, unknown: Decimal) -> None:
        self.total[aid] = total
        self.unknown[aid] = unknown

    def lower_every(self, qty: Decimal) -> None:
        for aid, assigned in list(self.total.items()):
            new = max(ZERO, assigned - qty)
            self.total[aid] = new
            self.unknown[aid] = min(self.unknown.get(aid, ZERO), new)


def _has_second_demat(ledger: Ledger, owner_pan: str | None) -> bool:
    if not owner_pan:
        return False
    count = 0
    for acc in ledger.accounts.values():
        if (
            acc.owner_pan == owner_pan
            and acc.status == "active"
            and acc.superseded_by is None
            and _account_role(acc) == "demat"
        ):
            count += 1
            if count > 1:
                return True
    return False


def _broker_link_target(links: AccountLinks, account_id: int) -> tuple[str, int | None]:
    """("demat", id), ("unknown", None) or ("outside", None) for one broker account."""
    info = links.info(account_id)
    if info.outside:
        return "outside", None
    if info.demat_id is not None:
        return "demat", int(info.demat_id)
    return "unknown", None


def _linked_broker_units(
    ledger: Ledger, lots_by_acc: Mapping[int, deque[OpenLot]], links: AccountLinks
) -> dict[int, Decimal]:
    """Units per demat at the brokers linked to it."""
    linked: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for bid, lots in lots_by_acc.items():
        if _account_role(ledger.accounts[bid]) == "broker":
            target = _broker_link_target(links, bid)[1]
            if target is not None:
                linked[target] += _units_in_lots(lots)
    return linked


def _broker_units_by_link(
    links: AccountLinks, broker_units: Mapping[int, Decimal], away: Mapping[int, Decimal]
) -> tuple[dict[int, Decimal], Decimal]:
    """Broker units in each linked demat, and the units whose demat isn't known.

    Units that left their linked demat (`away`) count as not known; brokers linked to a demat
    outside the app count nowhere.
    """
    known: dict[int, Decimal] = defaultdict(lambda: ZERO)
    unknown = ZERO
    for bid, units in broker_units.items():
        kind, target = _broker_link_target(links, bid)
        if kind == "demat" and target is not None:
            known[target] += units
        elif kind == "unknown":
            unknown += units
    for target, units in list(known.items()):
        gone = min(units, away.get(target, ZERO))
        known[target] = units - gone
        unknown += gone
    return known, unknown


def _purchases_by_instrument(ledger: Ledger) -> dict[int, list[LedgerEvent]]:
    found = ledger.memo.get("purchases_by_instrument")
    if found is None:
        found = defaultdict(list)
        for ev in ledger.events:
            if ev.event_type == "BUY" and ev.quantity:
                found[ledger_instrument_id(ledger, ev.instrument_id)].append(ev)
        ledger.memo["purchases_by_instrument"] = found
    return found


def _broker_purchase_settlement_day(ev: LedgerEvent) -> date:
    """The first day a broker purchase can have settled, allowing for holidays and stated dates."""
    settled = _weekday_settlement_date(ev.trade_date)
    if ev.settle_date is not None and ev.settle_date > settled:
        settled = ev.settle_date
    return settled


def _purchase_settlement_ranges(
    ledger: Ledger, instrument_id: int
) -> dict[int, tuple[list[date], list[date]]]:
    """Per broker account, sorted purchase dates and the latest settlement seen up to each."""
    key = ("purchase_settlement_ranges", int(instrument_id))
    found = ledger.memo.get(key)
    if found is not None:
        return found
    grouped: dict[int, list[tuple[date, date]]] = defaultdict(list)
    for ev in _purchases_by_instrument(ledger).get(int(instrument_id), ()):
        grouped[ev.account_id].append((ev.trade_date, _broker_purchase_settlement_day(ev)))
    ranges: dict[int, tuple[list[date], list[date]]] = {}
    for account_id, items in grouped.items():
        items.sort(key=lambda item: item[0])
        dates: list[date] = []
        prefix: list[date] = []
        latest: date | None = None
        for traded, settled in items:
            dates.append(traded)
            latest = settled if latest is None or settled > latest else latest
            prefix.append(latest)
        ranges[account_id] = (dates, prefix)
    ledger.memo[key] = ranges
    return ranges


def _unsettled_purchase_checker(ledger: Ledger, instrument_id: int | None):
    """Whether any purchase of a broker account was still settling on a given day."""
    cached: dict[str, dict[int, tuple[list[date], list[date]]]] = {}

    def unsettled(account_ids: Iterable[int], day: date) -> bool:
        ranges = cached.get("ranges")
        if ranges is None:
            if instrument_id is None:
                ranges = {}
            else:
                ranges = _purchase_settlement_ranges(
                    ledger, ledger_instrument_id(ledger, instrument_id)
                )
            cached["ranges"] = ranges
        for account_id in account_ids:
            found = ranges.get(int(account_id))
            if found is None:
                continue
            dates, prefix = found
            idx = bisect_right(dates, day) - 1
            if idx >= 0 and prefix[idx] >= day:
                return True
        return False

    return unsettled


def _bonus_shares_of_lots(
    ledger: Ledger, lots: Iterable[OpenLot], provisional: Sequence[OpenLot]
) -> dict[int, list[tuple[OpenLot, Decimal]]]:
    """Per provisional lot: the bonus lots its units earned, with the bonus units per unit (#195)."""
    bonus_lots = [
        lot
        for lot in lots
        if lot.event_type == "BONUS" and lot.bonus_action_id is not None and lot.remaining_units > ZERO
    ]
    if not bonus_lots:
        return {}
    actions = {ca.id: ca for group in ledger.corporate_actions.values() for ca in group}
    earned: list[tuple[CorporateAction, OpenLot]] = sorted(
        (
            (action, lot)
            for lot in bonus_lots
            if (action := actions.get(int(lot.bonus_action_id or 0))) is not None
            and action.ratio_num > ZERO
            and action.ratio_den > ZERO
        ),
        key=lambda pair: (pair[0].ex_date, pair[0].id),
    )
    shares: dict[int, list[tuple[OpenLot, Decimal]]] = {}
    for lot in provisional:
        # A later bonus is also earned on the units of an earlier one.
        parts: list[tuple[OpenLot, Decimal]] = [(lot, ONE)]
        for action, bonus in earned:
            weight = sum((w for part, w in parts if part.acq_date < action.ex_date), ZERO)
            if weight > ZERO:
                parts.append((bonus, weight * action.ratio_num / action.ratio_den))
        shares[id(lot)] = parts[1:]
    return shares


def _plan_release(
    provisional: Sequence[OpenLot],
    bonus_shares: Mapping[int, Sequence[tuple[OpenLot, Decimal]]],
    amount: Decimal,
    effects: Sequence[BonusEffect],
) -> dict[int, Decimal] | None:
    """Units to take from each lot (by `id`) so that they add up to `amount`, or None.

    Statement-added lots go newest first, each with the bonus units it earned. Whole shares stay
    whole: an account's bonus was rounded on its total, so a bonus lot can give up to one bonus share
    more or less than the exact part (a later split makes that share several units).
    """
    lots_by_key = {id(lot): lot for lot in provisional}
    for parts in bonus_shares.values():
        lots_by_key.update((id(bonus), bonus) for bonus, _share in parts)
    whole = all(
        units == units.to_integral_value()
        for units in (amount, *(lot.remaining_units for lot in lots_by_key.values()))
    )
    takes: dict[int, Decimal] = {}
    exact_bonus: dict[int, Decimal] = {}
    remaining = amount
    for lot in sorted(
        provisional,
        key=lambda item: (item.recorded_on or item.acq_date, item.lot_id),
        reverse=True,
    ):
        if remaining <= ZERO:
            break
        parts = bonus_shares.get(id(lot), ())
        per_unit = ONE + sum((share for _bonus, share in parts), ZERO)
        take = min(lot.remaining_units, remaining / per_unit)
        if whole:
            take = min(lot.remaining_units, take.to_integral_value(rounding=ROUND_HALF_UP))
        takes[id(lot)] = take
        remaining -= take * per_unit
        for bonus, share in parts:
            exact_bonus[id(bonus)] = exact_bonus.get(id(bonus), ZERO) + take * share
    left = amount - sum(takes.values(), ZERO)
    for key, exact in exact_bonus.items():
        take = exact.to_integral_value(rounding=ROUND_FLOOR) if whole else exact
        takes[key] = max(ZERO, min(take, lots_by_key[key].remaining_units, left))
        left -= takes[key]
    credited = {(e.action_id, e.account_id): e.credited_units for e in effects}
    for key in exact_bonus:
        bonus = lots_by_key[key]
        shares = credited.get((int(bonus.bonus_action_id or 0), bonus.account_id), ZERO)
        one_share = bonus.original_units / shares if shares > ZERO else ONE
        extra = min(max(ONE, one_share) if whole else left, left, lots_by_key[key].remaining_units - takes[key])
        takes[key] += extra
        left -= extra
    for lot in provisional:
        # What a rounded-down bonus lot can't give comes from the statement's own units.
        extra = max(ZERO, min(left, lot.remaining_units - takes.get(id(lot), ZERO)))
        takes[id(lot)] = takes.get(id(lot), ZERO) + extra
        left -= extra
    return takes if abs(left) <= BONUS_ROUNDING_TOLERANCE else None


def _take_units(
    lots_by_acc: dict[int, deque[OpenLot]], aid: int, takes: Mapping[int, Decimal]
) -> None:
    """Take the given units (by `id` of the lot) out of one account's lots, with their cost."""
    rebuilt: deque[OpenLot] = deque()
    for lot in lots_by_acc[aid]:
        take = takes.get(id(lot), ZERO)
        if take <= ZERO:
            rebuilt.append(lot)
            continue
        if take >= lot.remaining_units:
            continue
        frac = take / lot.remaining_units
        lot.remaining_units -= take
        lot.remaining_cost -= lot.remaining_cost * frac
        lot.remaining_fees -= lot.remaining_fees * frac
        lot.bonus_stripping_adjustment -= lot.bonus_stripping_adjustment * frac
        rebuilt.append(lot)
    lots_by_acc[aid] = rebuilt


def _reduce_bonus_effects(
    ledger: Ledger,
    aid: int,
    lots: Iterable[OpenLot],
    takes: Mapping[int, Decimal],
    awaiting_credit: dict[tuple[int, int], _PendingBonus],
    effects: list[BonusEffect],
) -> None:
    """Released units never earned a bonus: correct what is recorded, and what is still due."""
    actions = {ca.id: ca for group in ledger.corporate_actions.values() for ca in group}
    taken = [(lot, takes[id(lot)]) for lot in lots if takes.get(id(lot), ZERO) > ZERO]
    credited = {
        int(lot.bonus_action_id): lot
        for lot in lots
        if lot.event_type == "BONUS" and lot.bonus_action_id is not None
    }
    for index, effect in reversed(list(enumerate(effects))):
        action = actions.get(effect.action_id)
        if effect.account_id != aid or action is None or action.ratio_den <= ZERO:
            continue
        released = sum((units for lot, units in taken if lot.acq_date < action.ex_date), ZERO)
        if released <= ZERO:
            continue
        pending = awaiting_credit.get((effect.action_id, aid))
        if pending is not None:
            kind = ledger.instruments[effect.instrument_id].kind
            scaled = pending.scaled - released * action.ratio_num * (pending.den / action.ratio_den)
            if scaled <= ZERO:
                del awaiting_credit[(effect.action_id, aid)]
                del effects[index]
                continue
            new_units, dropped = _bonus_amounts(scaled, pending.den, kind)
            held = effect.units_held * scaled / pending.scaled
            changed = replace(
                effect,
                units_held=held,
                exact_units=new_units + dropped,
                credited_units=new_units,
                dropped_units=dropped,
            )
            awaiting_credit[(effect.action_id, aid)] = _PendingBonus(changed, scaled, pending.den)
            effects[index] = changed
            continue
        bonus = credited.get(effect.action_id)
        if bonus is None or bonus.original_units <= ZERO:
            continue
        # Units of the ex-date: a later split scaled the lots, not the recorded effect.
        scale = effect.credited_units / bonus.original_units
        held = effect.units_held - released * scale
        new_units = effect.credited_units - takes.get(id(bonus), ZERO) * scale
        if held <= ZERO or new_units <= ZERO:
            del effects[index]
            continue
        exact = held * action.ratio_num / action.ratio_den
        effects[index] = replace(
            effect,
            units_held=held,
            exact_units=exact,
            credited_units=new_units,
            dropped_units=max(ZERO, exact - new_units),
        )


def _release_part_settled_units(
    ledger: Ledger,
    lots_by_acc: dict[int, deque[OpenLot]],
    own: dict[int, Decimal],
    qmap: Mapping[int, Decimal],
    broker_units: Mapping[int, Decimal],
    broker_ids_by_aid: Mapping[int, Iterable[int]],
    statement_dates: Mapping[int, date],
    unsettled,
    awaiting_credit: dict[tuple[int, int], _PendingBonus],
    effects: list[BonusEffect],
) -> None:
    """Release earlier statement units that a linked broker purchase is now proven to explain.

    Nothing is released when the statement is smaller than the broker units, or when recorded
    buys are part of the excess; only provisional statement-added lots can go, with the bonus units
    they earned since.
    """
    for aid in qmap:
        q = qmap[aid]
        b = broker_units.get(aid, ZERO)
        if q < b:
            continue
        provisional: list[OpenLot] = []
        broker_ids = list(broker_ids_by_aid.get(aid, ()))
        if broker_ids:
            for lot in lots_by_acc[aid]:
                if lot.remaining_units <= ZERO or lot.event_type != "OPENING_LOT":
                    continue
                added_on = statement_dates.get(lot.lot_id)
                if added_on is None or not unsettled(broker_ids, added_on):
                    continue
                provisional.append(lot)
        provisional_units = sum((lot.remaining_units for lot in provisional), ZERO)
        if provisional_units <= ZERO:
            continue
        excess = own[aid] + b - q
        if excess <= ZERO:
            continue
        takes = _plan_release(
            provisional,
            _bonus_shares_of_lots(ledger, lots_by_acc[aid], provisional),
            excess,
            effects,
        )
        if takes is None:
            continue
        _reduce_bonus_effects(
            ledger, aid, list(lots_by_acc[aid]), takes, awaiting_credit, effects
        )
        _take_units(lots_by_acc, aid, takes)
        own[aid] -= excess


def _empty_linked_demats(
    ledger: Ledger, links: AccountLinks, pairs: Iterable[tuple[int, int]], cutoff: date
) -> list[tuple[int, int]]:
    """(demat, instrument) pairs without a row that a complete CAS list still says are empty.

    When a broker's linked demat never had a row of a share, its 0 on a complete list is the only
    sign that the broker's units went to the person's other demat (issue #183).
    """
    listed = {
        item.account_id
        for item in ledger.statement_account_lists
        if item.complete and item.as_of <= cutoff and item.source_kind in ("cas_cdsl", "cas_nsdl")
    }
    if not listed:
        return []
    have = set(pairs)
    found: dict[tuple[int, int], None] = {}
    for aid, iid in sorted(have):
        if _account_role(ledger.accounts[aid]) != "broker":
            continue
        target = _broker_link_target(links, aid)[1]
        if target is None or target not in listed or (target, iid) in have:
            continue
        demat = ledger.accounts.get(target)
        if (
            demat is not None
            and demat.status == "active"
            and demat.superseded_by is None
            and demat.owner_pan == ledger.accounts[aid].owner_pan
            and is_demat_security(ledger.instruments.get(iid))
            and _has_second_demat(ledger, demat.owner_pan)
        ):
            found[(target, iid)] = None
    return list(found)


def _solve_demat_balances(
    ledger: Ledger,
    day_events: list[LedgerEvent],
    lots_by_acc: dict[int, deque[OpenLot]],
    all_account_ids: list[int],
    broker_assigned: _BrokerAssignments,
    account_rank: dict[int, int],
    next_lot_id: list[int],
    links: AccountLinks,
    awaiting_credit: dict[tuple[int, int], _PendingBonus],
    effects: list[BonusEffect],
    statement_dates: Mapping[int, date] | None = None,
) -> dict[int, tuple[Decimal, Decimal, Decimal]]:
    """Work out every demat statement balance on one day together."""
    decisions: dict[int, tuple[Decimal, Decimal, Decimal]] = {}
    by_account: dict[int, list[LedgerEvent]] = defaultdict(list)
    for ev in day_events:
        if not _is_statement_opening(ev):
            continue
        if _account_role(ledger.accounts[ev.account_id]) != "demat":
            continue
        inst = ledger.instruments.get(ev.instrument_id)
        if inst is not None and inst.kind == "custom" and not is_demat_security(inst):
            continue
        by_account[ev.account_id].append(ev)
    if not by_account:
        return decisions
    primary: dict[int, tuple[LedgerEvent, Decimal, list[LedgerEvent]]] = {}
    for aid, evs in by_account.items():
        ordered = sorted(evs, key=lambda e: _opening_sort_key(ledger, e))
        known = [ev for ev in ordered if _opening_cost_known(ev)]
        candidates = known or ordered
        best = candidates[0]
        best_q = _opening_q(best)
        for ev in candidates[1:]:
            if _opening_q(ev) > best_q:
                best, best_q = ev, _opening_q(ev)
        primary[aid] = (best, best_q, ordered)
        for ev in ordered:
            if ev is not best:
                q_other = _opening_q(ev)
                decisions[ev.id] = (ZERO, q_other, q_other)
    s_aids = sorted(primary, key=lambda aid: _account_order_key(ledger, aid))
    qmap = {aid: primary[aid][1] for aid in s_aids}
    own = {aid: _units_in_lots(lots_by_acc[aid]) for aid in s_aids}
    demat_ids = {
        aid for aid in all_account_ids if _account_role(ledger.accounts[aid]) == "demat"
    }
    restrict = any(
        _has_second_demat(ledger, ledger.accounts[aid].owner_pan) for aid in s_aids
    )
    broker_used: dict[int, Decimal] = {}
    broker_used_unknown: dict[int, Decimal] = {}
    raw_instrument_id = day_events[0].instrument_id if day_events else None
    instrument_id = (
        ledger_instrument_id(ledger, raw_instrument_id)
        if raw_instrument_id is not None
        else None
    )
    statement_day_map = statement_dates or {}
    unsettled_check = _unsettled_purchase_checker(ledger, instrument_id)
    linked_bids_by_aid = {
        aid: [
            bid
            for bid in all_account_ids
            if _account_role(ledger.accounts[bid]) == "broker"
            and _broker_link_target(links, bid) == ("demat", aid)
        ]
        for aid in s_aids
    }
    if not restrict:
        total_broker = sum(
            (
                _units_in_lots(lots_by_acc[bid])
                for bid in all_account_ids
                if _account_role(ledger.accounts[bid]) == "broker"
                and _broker_link_target(links, bid)[0] != "outside"
            ),
            ZERO,
        )
        assigned_outside = sum(
            (broker_assigned.total.get(aid, ZERO) for aid in demat_ids if aid not in primary),
            ZERO,
        )
        available_broker = max(ZERO, total_broker - assigned_outside)
        _release_part_settled_units(
            ledger,
            lots_by_acc,
            own,
            qmap,
            {
                aid: sum((_units_in_lots(lots_by_acc[bid]) for bid in bids), ZERO)
                for aid, bids in linked_bids_by_aid.items()
            },
            linked_bids_by_aid,
            statement_day_map,
            unsettled_check,
            awaiting_credit,
            effects,
        )
        needs = {aid: max(ZERO, qmap[aid] - own[aid]) for aid in s_aids}
        surplus = {aid: max(ZERO, own[aid] - qmap[aid]) for aid in s_aids}
        for aid in s_aids:
            take = min(available_broker, needs[aid])
            broker_used[aid] = take
            broker_used_unknown[aid] = take
            needs[aid] -= take
            available_broker -= take
    else:
        known_broker, unknown_broker = _broker_units_by_link(
            links,
            {
                bid: _units_in_lots(lots_by_acc[bid])
                for bid in all_account_ids
                if _account_role(ledger.accounts[bid]) == "broker"
            },
            broker_assigned.away,
        )
        _release_part_settled_units(
            ledger,
            lots_by_acc,
            own,
            qmap,
            known_broker,
            linked_bids_by_aid,
            statement_day_map,
            unsettled_check,
            awaiting_credit,
            effects,
        )
        needs = {aid: max(ZERO, qmap[aid] - own[aid]) for aid in s_aids}
        surplus = {aid: max(ZERO, own[aid] - qmap[aid]) for aid in s_aids}
        unknown_assigned_outside = sum(
            (
                broker_assigned.unknown.get(aid, ZERO)
                for aid in demat_ids
                if aid not in primary
            ),
            ZERO,
        )
        for aid in s_aids:
            take = min(known_broker.get(aid, ZERO), needs[aid])
            needs[aid] -= take
            broker_used[aid] = take
            left = known_broker.get(aid, ZERO) - take
            if left > ZERO:
                best_ev = primary[aid][0]
                statement_day = statement_day_map.get(best_ev.id, best_ev.trade_date)
                if not unsettled_check(linked_bids_by_aid.get(aid, ()), statement_day):
                    # This demat's own statement says these units are no longer in it.
                    broker_assigned.away[aid] = broker_assigned.away.get(aid, ZERO) + left
                    unknown_broker += left
        unknown_available = max(ZERO, unknown_broker - unknown_assigned_outside)
        for aid in s_aids:
            take = min(unknown_available, needs[aid])
            needs[aid] -= take
            unknown_available -= take
            broker_used[aid] += take
            broker_used_unknown[aid] = take
    donor_limits = {aid: surplus[aid] for aid in s_aids if surplus[aid] > ZERO}
    for aid in s_aids:
        if needs[aid] > ZERO and donor_limits:
            moved = _move_oldest_lots(
                ledger, lots_by_acc, donor_limits, aid, needs[aid], account_rank, next_lot_id
            )
            needs[aid] -= moved
        best_ev, q, _ordered = primary[aid]
        added = needs[aid]
        decisions[best_ev.id] = (added, q - added, q)
        broker_assigned.set(
            aid, broker_used.get(aid, ZERO), broker_used_unknown.get(aid, ZERO)
        )
    return decisions


def _folio_balance_decision(
    ledger: Ledger,
    ev: LedgerEvent,
    lots_by_acc: dict[int, deque[OpenLot]],
    all_account_ids: list[int],
    account_rank: dict[int, int],
    next_lot_id: list[int],
    linked_other: Mapping[int, Sequence[int]] | None = None,
) -> tuple[Decimal, Decimal, Decimal]:
    aid = ev.account_id
    acc = ledger.accounts[aid]
    q = _opening_q(ev)
    own = _units_in_lots(lots_by_acc[aid])
    exact = folio_exactness(acc.external_id)
    covered_ids: list[int] = []
    linked_ids = [
        oid for oid in (linked_other or {}).get(aid, ()) if oid in all_account_ids
    ]
    has_link_choice = linked_other is not None and aid in linked_other
    if exact == 0:
        for oid in all_account_ids:
            if oid == aid:
                continue
            other = ledger.accounts[oid]
            role = _account_role(other)
            if role in ("numbered_folio", "unnumbered_folio"):
                if folio_covers(acc.external_id, other.external_id):
                    covered_ids.append(oid)
            elif role in ("demat", "broker") and not has_link_choice:
                covered_ids.append(oid)
    elif exact == 1:
        for oid in all_account_ids:
            if oid == aid:
                continue
            other = ledger.accounts[oid]
            if _account_role(other) == "numbered_folio" and folio_covers(
                acc.external_id, other.external_id
            ):
                covered_ids.append(oid)
    linked_units = sum((_units_in_lots(lots_by_acc[oid]) for oid in linked_ids), ZERO)
    # The statement total decides whether the linked broker's units are the same units: when
    # the statement shows fewer units than the linked broker holds, they cannot be inside it.
    # Both records' units stay, and Reconcile shows the mismatch.
    if q >= linked_units:
        for oid in linked_ids:
            if oid not in covered_ids:
                covered_ids.append(oid)
    covered = sum((_units_in_lots(lots_by_acc[oid]) for oid in covered_ids), ZERO)
    need = max(ZERO, q - own - covered)
    moved = ZERO
    if need > ZERO and exact > 0:
        donors = [
            oid
            for oid in all_account_ids
            if oid != aid
            and _account_role(ledger.accounts[oid]) in ("numbered_folio", "unnumbered_folio")
            and folio_exactness(ledger.accounts[oid].external_id) < exact
            and folio_covers(ledger.accounts[oid].external_id, acc.external_id)
        ]
        if donors:
            donor_limits = {oid: _units_in_lots(lots_by_acc[oid]) for oid in donors}
            moved = _move_oldest_lots(
                ledger, lots_by_acc, donor_limits, aid, need, account_rank, next_lot_id
            )
            need -= moved
    if ev.detail.get("replay_snapshot_balance"):
        # A detailed CAS lists its own transactions, so its closing balance only moves units
        # between folios. Units it can't explain are a difference for Reconcile, never a new lot.
        need = ZERO
    added = need
    return added, q - added, q


def _lower_broker_assignments(
    ledger: Ledger,
    broker_assigned: _BrokerAssignments,
    lots_by_acc: dict[int, deque[OpenLot]],
    all_account_ids: list[int],
    links: AccountLinks,
) -> None:
    total_broker = ZERO
    for bid in all_account_ids:
        if _account_role(ledger.accounts[bid]) != "broker":
            continue
        if _broker_link_target(links, bid)[0] == "outside":
            continue
        total_broker += _units_in_lots(lots_by_acc[bid])
    if broker_assigned.away:
        linked = _linked_broker_units(ledger, lots_by_acc, links)
        for target, gone in broker_assigned.away.items():
            broker_assigned.away[target] = min(gone, linked[target])
    assigned_total = sum(broker_assigned.total.values(), ZERO)
    excess = assigned_total - total_broker
    if excess <= ZERO:
        return
    for aid in sorted(
        (aid for aid, val in broker_assigned.total.items() if val > ZERO),
        key=lambda a: _account_order_key(ledger, a),
    ):
        if excess <= ZERO:
            break
        cut = min(broker_assigned.total[aid], excess)
        new = broker_assigned.total[aid] - cut
        broker_assigned.total[aid] = new
        broker_assigned.unknown[aid] = min(
            broker_assigned.unknown.get(aid, ZERO), new
        )
        excess -= cut


@dataclass(slots=True)
class _CutDayMeta:
    accounts: set[int]
    q_by_account: dict[int, Decimal]


@dataclass(slots=True)
class _CutGroupMeta:
    accounts: set[int]
    demat_accounts: set[int]
    broker_accounts: set[int]
    broker_trades: list[LedgerEvent]
    depository_rows: dict[int, list[tuple[date, Decimal]]]
    split_bonus_ex: list[date]
    days: dict[date, _CutDayMeta]
    needed_dates: set[date]


@dataclass(slots=True)
class _CutPlan:
    schedule: dict[tuple[object, date], date]
    groups: dict[object, _CutGroupMeta]
    links: dict[int, date]
    # Statement days that only fit if recent sales had not settled yet: the sale days and the older
    # units that would be missing if they had. No file proves either reading.
    assumed: dict[tuple[object, date], tuple[tuple[date, ...], Decimal]] = field(
        default_factory=dict
    )


# The longest run of weekdays without settlement the holiday rule accepts. Two in a row happen
# (Diwali, or Good Friday and the banks' closing on 1 April); a longer run is no holiday.
MAX_HOLIDAYS_IN_A_ROW = 2


def _could_be_unsettled(trades: Iterable[LedgerEvent], links: Mapping[int, date], on: date) -> bool:
    """Whether holidays alone could have kept every one of these trades out of a statement."""
    for ev in trades:
        if ev.id in links:
            if links[ev.id] <= on:
                return False  # the depository's rows show that it had settled
            continue
        day, weekdays = _weekday_settlement_date(ev.trade_date), 0
        while day <= on:
            weekdays += day.weekday() < 5
            day += timedelta(days=1)
        if weekdays > MAX_HOLIDAYS_IN_A_ROW:
            return False
    return True


def _weekday_settlement_date(trade_date: date) -> date:
    """Earliest possible equity settlement date with Monday-Friday only."""
    lag = 1 if trade_date >= date(2023, 1, 27) else 2
    d = trade_date
    remaining = lag
    while remaining > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            remaining -= 1
    return d


def _proven_late_settlements(
    trades: Sequence[LedgerEvent], rows: Sequence[LedgerEvent]
) -> dict[int, date]:
    """Trades that the depository's rows show to have settled later than the weekday rule says.

    The rule gives the earliest possible date, and a holiday can only move it later. Each trade day
    is expected in the first row of its direction on or after that date. That is proof only when
    the rows of that date add up to exactly the trade days expected there: a file that starts or
    ends in between, or lacks a row, proves nothing. The matcher's pairing is not used here: it
    also pairs rows that don't add up, which is good enough to count units but not to date one.
    """
    if not rows:
        return {}
    net: dict[date, Decimal] = defaultdict(lambda: ZERO)
    by_day: dict[date, list[int]] = defaultdict(list)
    for ev in trades:
        net[ev.trade_date] += abs(ev.quantity) if ev.event_type == "BUY" else -abs(ev.quantity)
        by_day[ev.trade_date].append(ev.id)
    delivered: dict[tuple[str, date], Decimal] = defaultdict(lambda: ZERO)
    for ev in rows:
        delivered[(depository_side(ev), ev.trade_date)] += abs(ev.quantity)
    expected: dict[tuple[str, date], list[date]] = defaultdict(list)
    for day, qty in net.items():
        if qty == ZERO:
            continue
        side = "in" if qty > ZERO else "out"
        earliest = _weekday_settlement_date(day)
        latest = day + timedelta(days=SETTLEMENT_WINDOW_DAYS)
        arrived = [d for s, d in delivered if s == side and earliest <= d <= latest]
        if arrived:
            expected[(side, min(arrived))].append(day)
    out: dict[int, date] = {}
    for (side, arrived_on), days in expected.items():
        if sum((abs(net[day]) for day in days), ZERO) != delivered[(side, arrived_on)]:
            continue
        for day in days:
            for trade_id in by_day[day]:
                out[trade_id] = arrived_on
    return out


def _build_statement_cut_plan(
    ledger: Ledger, cutoff: date, account_links_found: AccountLinks
) -> _CutPlan:
    """Work out the initial weekday settlement cut point for every demat statement day.

    The holiday fallback (an earlier cut point whose units equal the statement) is resolved by
    replaying once and refining the schedule in `_replay`.
    """
    links: dict[int, date] = {}
    events_by_inst: dict[int, list[LedgerEvent]] = defaultdict(list)
    for ev in ledger.events:
        if ev.trade_date <= cutoff:
            events_by_inst[ev.instrument_id].append(ev)
    # The depository's own rows before any of them was settled against a broker trade.
    source_map = ledger.source_events
    source_rows: dict[int, list[LedgerEvent]] = defaultdict(list)
    if isinstance(source_map, Mapping):
        for ev in source_map.values():
            if is_depository_row(ev) and classify_narration(ev.detail) in (
                KIND_MARKET,
                KIND_UNKNOWN,
            ):
                source_rows[ev.instrument_id].append(ev)

    grouped: dict[tuple[int, int], list[LedgerEvent]] = defaultdict(list)
    for ev in ledger.events:
        if ev.trade_date > cutoff:
            continue
        acc = ledger.accounts.get(ev.account_id)
        if acc is None or acc.status == "superseded" or acc.superseded_by is not None:
            continue
        grouped[(ev.account_id, ev.instrument_id)].append(ev)
    for snap in ledger.snapshots:
        if snap.as_of > cutoff:
            continue
        acc = ledger.accounts.get(snap.account_id)
        if acc is None or acc.status == "superseded" or acc.superseded_by is not None:
            continue
        keyword = (snap.account_id, snap.instrument_id)
        if keyword not in grouped:
            grouped[keyword] = []
    for keyword in _empty_linked_demats(ledger, account_links_found, grouped, cutoff):
        grouped[keyword] = []

    group_accounts: dict[tuple[object], set[int]] = defaultdict(set)
    group_instrument: dict[tuple[object], int] = {}
    for (aid, iid) in grouped:
        acc = ledger.accounts.get(aid)
        inst = ledger.instruments.get(iid)
        if acc is None or inst is None or inst.kind in CASH_LEDGER_KINDS:
            continue
        owner = acc.owner_pan if acc.owner_pan else f"account:{aid}"
        gkey = (iid, owner)
        group_accounts[gkey].add(aid)
        group_instrument[gkey] = iid

    groups: dict[object, _CutGroupMeta] = {}
    schedule: dict[tuple[object, date], date] = {}
    for gkey, accounts in group_accounts.items():
        iid = group_instrument[gkey]
        demat_accounts = {aid for aid in accounts if _account_role(ledger.accounts[aid]) == "demat"}
        broker_accounts = {aid for aid in accounts if _account_role(ledger.accounts[aid]) == "broker"}
        inst_events = events_by_inst[iid]
        broker_trades = [
            ev
            for ev in inst_events
            if ev.account_id in broker_accounts
            and ev.event_type in ("BUY", "SELL")
            and not is_depository_row(ev)
        ]
        links.update(
            _proven_late_settlements(
                broker_trades, [ev for ev in source_rows[iid] if ev.account_id in accounts]
            )
        )
        depository_rows: dict[int, list[tuple[date, Decimal]]] = defaultdict(list)
        for ev in inst_events:
            if ev.account_id not in accounts or not is_depository_row(ev):
                continue
            signed = abs(ev.quantity) if depository_side(ev) == "in" else -abs(ev.quantity)
            depository_rows[ev.account_id].append((ev.trade_date, signed))
        split_bonus_ex = sorted(
            {
                ca.ex_date
                for ca in ledger.corporate_actions.get(iid, ())
                if ca.action_kind in ("SPLIT", "BONUS") and ca.ex_date <= cutoff
            }
        )
        days: dict[date, _CutDayMeta] = {}
        real_keys: set[tuple[int, int, date]] = set()
        for ev in inst_events:
            if ev.account_id not in demat_accounts or not _is_statement_opening(ev):
                continue
            real_keys.add((ev.account_id, iid, ev.printed_date or ev.trade_date))
            if ev.printed_date is not None:
                continue  # after every other row of its day, so nothing is unsettled
            day_meta = days.setdefault(ev.trade_date, _CutDayMeta(set(), {}))
            day_meta.accounts.add(ev.account_id)
            q = _opening_q(ev)
            prev_q = day_meta.q_by_account.get(ev.account_id)
            if prev_q is None or q > prev_q:
                day_meta.q_by_account[ev.account_id] = q
        for listed in ledger.statement_account_lists:
            if (
                not listed.complete
                or listed.as_of > cutoff
                or listed.source_kind not in ("cas_cdsl", "cas_nsdl")
                or listed.account_id not in demat_accounts
            ):
                continue
            if (listed.account_id, iid, listed.as_of) in real_keys:
                continue
            day_meta = days.setdefault(listed.as_of, _CutDayMeta(set(), {}))
            day_meta.accounts.add(listed.account_id)
            day_meta.q_by_account.setdefault(listed.account_id, ZERO)
        if not days:
            groups[gkey] = _CutGroupMeta(
                accounts=accounts,
                demat_accounts=demat_accounts,
                broker_accounts=broker_accounts,
                broker_trades=broker_trades,
                depository_rows=depository_rows,
                split_bonus_ex=split_bonus_ex,
                days=days,
                needed_dates=set(),
            )
            continue
        needed: set[date] = set()
        prev_eff: date | None = None
        for D in sorted(days):
            window = [
                ev for ev in broker_trades if D - timedelta(days=6) <= ev.trade_date <= D
            ]
            unsettled = []
            for ev in window:
                settle = links.get(ev.id) or _weekday_settlement_date(ev.trade_date)
                if settle > D:
                    unsettled.append(ev.trade_date)
            cut = min(unsettled) if unsettled else D
            ex_le = [ex for ex in split_bonus_ex if ex <= D]
            if ex_le and cut < max(ex_le):
                cut = max(ex_le)
            if prev_eff is not None and cut < prev_eff:
                cut = prev_eff
            schedule[(gkey, D)] = cut
            prev_eff = cut
            needed.add(D)
            needed.add(cut)
            needed.update(ev.trade_date for ev in window)
            needed.update(ex_le)
        groups[gkey] = _CutGroupMeta(
            accounts=accounts,
            demat_accounts=demat_accounts,
            broker_accounts=broker_accounts,
            broker_trades=broker_trades,
            depository_rows=depository_rows,
            split_bonus_ex=split_bonus_ex,
            days=days,
            needed_dates=needed,
        )
    return _CutPlan(schedule=schedule, groups=groups, links=links)


def _refine_statement_cut_schedule(
    plan: _CutPlan,
    schedule: dict[tuple[object, date], date],
    pre_sink: Mapping[tuple[object, date], tuple[dict[int, Decimal], object]],
    post_sink: Mapping[tuple[object, date], tuple[dict[int, Decimal], object]],
    ledger: Ledger,
    links: AccountLinks,
) -> dict[tuple[object, date], date]:
    """Apply the holiday rule: an earlier broker-trade cut point that exactly explains the statement.

    Statement days are settled in date order, one change per pass and share. The units before a
    later day depend on the cut points of the days before it, so after a change the later days
    start again from the weekday rule. A day that has moved stays where it is: the units at its
    weekday cut point now include its own balance and can't be compared with it again. So every
    pass settles at least one more day, and the search always ends.
    """
    new_schedule: dict[tuple[object, date], date] = {}
    for gkey, meta in plan.groups.items():
        if not meta.days:
            continue
        group_pan = (
            ledger.accounts[next(iter(meta.demat_accounts))].owner_pan
            if meta.demat_accounts
            else None
        )
        restrict = _has_second_demat(ledger, group_pan)
        prev: date | None = None
        changed = False
        for D in sorted(meta.days):
            day_meta = meta.days[D]
            S = day_meta.accounts
            current = schedule[(gkey, D)]
            window = [
                ev for ev in meta.broker_trades if D - timedelta(days=6) <= ev.trade_date <= D
            ]
            unsettled = []
            for ev in window:
                settle = plan.links.get(ev.id) or _weekday_settlement_date(ev.trade_date)
                if settle > D:
                    unsettled.append(ev.trade_date)
            baseline = min(unsettled) if unsettled else D
            ex_le = [ex for ex in meta.split_bonus_ex if ex <= D]
            if ex_le and baseline < max(ex_le):
                baseline = max(ex_le)
            if prev is not None and baseline < prev:
                baseline = prev

            def _states(
                t: date, _gkey=gkey, _prev=prev, _D=baseline
            ) -> tuple[dict[int, Decimal], dict[int, Decimal]] | None:
                # At the previous statement's own cut point that balance comes first.
                sink = post_sink if t == _prev and t < _D else pre_sink
                return sink.get((_gkey, t))

            def _units(
                t: date,
                _states_fn=_states,
                _S=frozenset(S),
                _meta=meta,
                _restrict=restrict,
                _links=links,
            ) -> Decimal | None:
                state = _states_fn(t)
                if state is None:
                    return None
                units_map, assigned_state = state
                assigned, assigned_unknown, away = assigned_state
                own = sum(
                    (units_map.get(aid, ZERO) for aid in _S if aid in _meta.demat_accounts), ZERO
                )
                if not _restrict:
                    total_broker = sum(
                        (
                            units_map.get(aid, ZERO)
                            for aid in _meta.broker_accounts
                            if _broker_link_target(_links, aid)[0] != "outside"
                        ),
                        ZERO,
                    )
                    outside = sum(
                        (
                            assigned.get(aid, ZERO)
                            for aid in _meta.demat_accounts
                            if aid not in _S
                        ),
                        ZERO,
                    )
                    return own + max(ZERO, total_broker - outside)
                known, unknown_broker = _broker_units_by_link(
                    _links,
                    {bid: units_map.get(bid, ZERO) for bid in _meta.broker_accounts},
                    away,
                )
                outside_unknown = sum(
                    (
                        assigned_unknown.get(aid, ZERO)
                        for aid in _meta.demat_accounts
                        if aid not in _S
                    ),
                    ZERO,
                )
                eligible = sum((known.get(aid, ZERO) for aid in _S), ZERO) + max(
                    ZERO, unknown_broker - outside_unknown
                )
                return own + eligible

            def _statement_total(
                t: date,
                _S=frozenset(S),
                _meta=meta,
                _day_meta=day_meta,
                _D=D,
            ) -> Decimal:
                total = ZERO
                for aid in _S:
                    q = _day_meta.q_by_account.get(aid, ZERO)
                    net = sum(
                        (
                            signed
                            for dep_date, signed in _meta.depository_rows.get(aid, ())
                            if t < dep_date <= _D
                        ),
                        ZERO,
                    )
                    total += max(ZERO, q - net)
                return total

            target = baseline
            if changed:
                pass
            elif current != baseline:
                target = current
            elif _units(baseline) != _statement_total(baseline):
                candidates = sorted(
                    {
                        ev.trade_date
                        for ev in window
                        if ev.trade_date < baseline
                        and (not ex_le or ev.trade_date >= max(ex_le))
                        and (prev is None or ev.trade_date >= prev)
                    },
                    reverse=True,
                )
                for t in candidates:
                    moved = [ev for ev in window if t <= ev.trade_date < baseline]
                    if not _could_be_unsettled(moved, plan.links, D):
                        break  # an earlier point would leave out the same trades and more
                    units_t = _units(t)
                    if units_t is not None and units_t == _statement_total(t):
                        target = t
                        missing = _statement_total(baseline) - (_units(baseline) or ZERO)
                        if missing > ZERO:
                            plan.assumed[(gkey, D)] = (
                                tuple(
                                    sorted({ev.trade_date for ev in moved if ev.event_type == "SELL"})
                                ),
                                missing,
                            )
                        break
            new_schedule[(gkey, D)] = target
            changed = changed or target != current
            prev = target
    return new_schedule


def _insert_lots(
    lots_by_acc: dict[int, deque[OpenLot]],
    aid: int,
    new_lots: Sequence[OpenLot],
    *,
    pooled_flag: bool,
    has_dep: bool,
) -> None:
    """Add newly acquired lots in queue-date order, keeping main's tie rules for single lots."""
    lots = lots_by_acc[aid]
    new_has_key = any(lot.fifo_key for lot in new_lots)
    if not lots:
        lots.extend(new_lots)
    elif not new_has_key and not (lots[0].fifo_key or lots[-1].fifo_key):
        # Ordinary rows keep main's tie rules exactly (and stay O(1) on the append path).
        if len(new_lots) == 1 and lot_queue_date(new_lots[0]) >= lot_queue_date(lots[-1]):
            lots.append(new_lots[0])
        else:
            key = lot_queue_date if len(new_lots) > 1 or pooled_flag or has_dep else (
                lambda lot: (lot_queue_date(lot), lot.lot_id)
            )
            lots_by_acc[aid] = deque(sorted([*lots, *new_lots], key=key))
    elif (
        len(new_lots) == 1
        and lot_order_key(new_lots[0]) >= lot_order_key(lots[-1])
    ):
        lots.append(new_lots[0])
    else:
        lots_by_acc[aid] = deque(sorted([*lots, *new_lots], key=lot_order_key))


def _group_statement_opening_days(
    ledger: Ledger,
    instrument_id: int,
    account_ids: list[int],
    cutoff: date,
    gkey: tuple,
    schedule: Mapping[tuple[object, date], date] | None,
) -> set[date]:
    """Statement opening-balance dates a replay group sees (after its cut-point date shifts)."""
    aids = set(account_ids)
    group_events = [
        ev
        for ev in ledger.events
        if ev.instrument_id == instrument_id
        and ev.account_id in aids
        and ev.trade_date <= cutoff
    ]
    existing = {
        (ev.account_id, instrument_id, ev.printed_date or ev.trade_date)
        for ev in group_events
        if _is_statement_opening(ev)
    }
    found: list[tuple[date, int, dict]] = [
        (ev.trade_date, ev.account_id, ev.detail if isinstance(ev.detail, dict) else {})
        for ev in group_events
        if _is_statement_opening(ev) and ev.printed_date is None
    ]
    seen: set[tuple[int, date]] = set()
    for snap in ledger.snapshots:
        if snap.instrument_id != instrument_id or snap.account_id not in aids or snap.as_of > cutoff:
            continue
        acc = ledger.accounts.get(snap.account_id)
        if acc is None or _account_role(acc) not in ("numbered_folio", "unnumbered_folio"):
            continue
        key = (snap.account_id, snap.as_of)
        if (snap.account_id, instrument_id, snap.as_of) in existing or key in seen:
            continue
        seen.add(key)
        found.append(
            (
                snap.as_of,
                snap.account_id,
                {"opening_balance_only": True, "replay_snapshot_balance": True},
            )
        )
    for listed in ledger.statement_account_lists:
        if (
            not listed.complete
            or listed.as_of > cutoff
            or listed.source_kind not in ("cas_cdsl", "cas_nsdl")
            or listed.account_id not in aids
        ):
            continue
        acc = ledger.accounts.get(listed.account_id)
        if acc is None or _account_role(acc) != "demat":
            continue
        if (listed.account_id, instrument_id, listed.as_of) in existing:
            continue
        found.append(
            (
                listed.as_of,
                listed.account_id,
                {
                    "opening_balance_only": True,
                    "demat_opening_balance": True,
                    "listed_zero": True,
                },
            )
        )
    days: set[date] = set()
    for day, aid, detail in found:
        if detail.get("replay_snapshot_balance"):
            continue
        effective = day
        if (
            schedule
            and _account_role(ledger.accounts[aid]) == "demat"
            and (cut := schedule.get((gkey, day))) is not None
        ):
            effective = cut
        days.add(effective)
    return days


def _corporate_action_cycle_ids(ledger: Ledger) -> tuple[set[int], set[int]]:
    """(action ids and instruments taking part in a merger/demerger circle)."""
    edges: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for src_iid, cas in ledger.corporate_actions.items():
        for ca in cas:
            if (
                ca.action_kind in SHARE_CORPORATE_ACTION_KINDS
                and ca.new_instrument_id is not None
            ):
                edges[int(src_iid)].append((int(ca.new_instrument_id), ca.id))
    cycle_actions: set[int] = set()
    cycle_nodes: set[int] = set()

    def reaches(start: int, target: int) -> bool:
        seen: set[int] = set()
        stack = [start]
        while stack:
            cur = stack.pop()
            if cur == target:
                return True
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(dst for dst, _aid in edges.get(cur, ()))
        return False

    for src, outs in edges.items():
        for dst, aid in outs:
            if reaches(dst, src):
                cycle_actions.add(aid)
                cycle_nodes.add(src)
                cycle_nodes.add(dst)
    return cycle_actions, cycle_nodes


def _incoming_slices(
    in_id: int,
    fresh: Mapping[int, list[CarriedSlice]],
) -> list[CarriedSlice]:
    """Slices for one matched incoming event."""
    return fresh.get(in_id, [])


def _mark_sale_books(
    sale_books: list[SaleBook],
    book_matches: list[int],
    books_by_person: Mapping[str, list[SaleBook]],
    companies: Companies,
    closed_matches: list[ClosedLotMatch],
    moves: Mapping[int, tuple[int, int]],
) -> None:
    """Mark the sales that a later statement puts in doubt, once every company is replayed."""
    for book, start in zip(sale_books, book_matches, strict=True):
        # Bonus stripping worked on the rows after they were made.
        rows = iter(closed_matches[start:])
        book.slices = [replace(sl, match=next(rows)) for sl in book.slices]
    for books in books_by_person.values():
        mark_sales_before_statements(books, companies, moves)
    closed_matches[:] = [sl.match for book in sale_books for sl in book.slices]


def _split_opening_bonus_lots(
    ledger: Ledger,
    ev: LedgerEvent,
    actions: Sequence[CorporateAction],
    instrument_kind: str,
    opening_added: Decimal,
    new_lots: list[OpenLot],
    acq_date: date,
    aid: int,
    instrument_id: int,
    group_owner_pan: str,
    lots_by_acc: Mapping[int, list[OpenLot]],
    corporate_action_effects: list[BonusEffect],
    awaiting_credit: dict[tuple[int, int], _PendingBonus],
) -> list[OpenLot]:
    """Split an entered opening balance only when the bonus split is certain (#138).

    Otherwise keep main's result (all statement units get the entered cost and date) and mark it
    not verified with the reason.
    """
    bonus_between = [
        ca
        for ca in actions
        if ca.action_kind == "BONUS" and acq_date < ca.ex_date <= ev.trade_date
    ]
    if not bonus_between:
        return new_lots
    base_lot = new_lots[0]

    def unverified() -> list[OpenLot]:
        note = base_lot.quality_note
        if note and OPENING_BONUS_UNVERIFIED_NOTE in note:
            return new_lots
        return [
            replace(
                base_lot,
                quality_note=_join_notes(note, OPENING_BONUS_UNVERIFIED_NOTE),
            )
        ]

    if any(ca.ratio_num <= ZERO or ca.ratio_den <= ZERO for ca in bonus_between):
        return unverified()
    # The credit date must be known and on or before the statement; something else changed
    # the holding between the entered purchase date and the statement; or a credit row for
    # this bonus is already on record. Any of these falls back to main's result with the note.
    if any(
        ca.allotment_date is None or ca.allotment_date > ev.trade_date
        for ca in bonus_between
    ):
        return unverified()
    if any(
        ca.action_kind not in ("SPLIT", "BONUS")
        and acq_date < ca.ex_date <= ev.trade_date
        for ca in actions
    ):
        return unverified()
    for other in ledger.events:
        if other.id == ev.id or other.instrument_id != instrument_id:
            continue
        if is_statement_bonus_credit_event(other):
            other_acc = ledger.accounts.get(other.account_id)
            if other.account_id == aid or (
                other_acc is not None
                and group_owner_pan
                and other_acc.owner_pan == group_owner_pan
            ):
                return unverified()
        if other.account_id == aid and acq_date < other.trade_date <= ev.trade_date:
            if abs(other.quantity) > ZERO:
                return unverified()
    plan = _inverse_opening_actions(
        actions,
        instrument_kind,
        opening_added,
        acq_date,
        ev.trade_date,
    )
    if plan is None:
        return unverified()
    orig_units, bonus_plan, pending_plan = plan
    if pending_plan or {item[0].id for item in bonus_plan} != {ca.id for ca in bonus_between}:
        return unverified()
    if orig_units + sum((item[2] for item in bonus_plan), ZERO) != opening_added:
        return unverified()
    original_lot = replace(
        base_lot,
        original_units=orig_units,
        remaining_units=orig_units,
        unit_cost=(
            base_lot.remaining_cost / orig_units
            if orig_units > ZERO
            else ZERO
        ),
    )
    rebuilt_lots = [original_lot]
    for (
        ca,
        _bonus_pre,
        bonus_current,
        before_units,
        credited_on,
    ) in bonus_plan:
        if bonus_current <= ZERO:
            continue
        credited_pre, dropped = _bonus_amounts(
            before_units * ca.ratio_num,
            ca.ratio_den,
            instrument_kind,
        )
        effect_idx = next(
            (
                i
                for i, eff in enumerate(corporate_action_effects)
                if eff.action_id == ca.id
                and eff.account_id == aid
                and eff.instrument_id == instrument_id
            ),
            None,
        )
        if effect_idx is not None:
            eff = corporate_action_effects[effect_idx]
            corporate_action_effects[effect_idx] = replace(
                eff,
                units_held=eff.units_held + before_units,
                exact_units=eff.exact_units + credited_pre + dropped,
                credited_units=eff.credited_units + credited_pre,
                dropped_units=eff.dropped_units + dropped,
            )
        else:
            corporate_action_effects.append(
                BonusEffect(
                    action_id=ca.id,
                    account_id=aid,
                    instrument_id=instrument_id,
                    units_held=before_units,
                    exact_units=credited_pre + dropped,
                    credited_units=credited_pre,
                    dropped_units=dropped,
                    credited_on=credited_on,
                    credited_on_is_allotment_date=(ca.allotment_date is not None),
                )
            )
        existing_bonus = next(
            (
                lot
                for lot in lots_by_acc[aid]
                if lot.lot_id == bonus_lot_id(ca.id, aid)
                and lot.event_type == "BONUS"
            ),
            None,
        )
        if existing_bonus is not None:
            existing_bonus.original_units += bonus_current
            existing_bonus.remaining_units += bonus_current
            existing_bonus.unit_cost = (
                existing_bonus.remaining_cost / existing_bonus.remaining_units
                if existing_bonus.remaining_units > ZERO
                else ZERO
            )
        else:
            bonus_split = max(
                (
                    sp.ex_date
                    for sp in actions
                    if (
                        sp.action_kind == "SPLIT"
                        and sp.ratio_num > ZERO
                        and sp.ratio_den > ZERO
                        and credited_on < sp.ex_date <= ev.trade_date
                    )
                ),
                default=None,
            )
            rebuilt_lots.append(
                OpenLot(
                    lot_id=bonus_lot_id(ca.id, aid),
                    account_id=aid,
                    instrument_id=instrument_id,
                    owner_pan=group_owner_pan,
                    acq_date=credited_on,
                    event_type="BONUS",
                    original_units=bonus_current,
                    remaining_units=bonus_current,
                    unit_cost=ZERO,
                    remaining_cost=ZERO,
                    remaining_fees=ZERO,
                    cost_known=True,
                    acquired_known=True,
                    split_date=bonus_split,
                    bonus_action_id=ca.id,
                    fifo_key=produced_lot_key(credited_on, ca.id),
                    fmv_2018_source_instrument_id=(
                        _isin_instrument_on_reference(
                            ledger,
                            (
                                int(ca.stored_instrument_id)
                                if ca.stored_instrument_id is not None
                                else int(instrument_id)
                            ),
                        )
                    ),
                )
            )
    if sum((lot.remaining_units for lot in rebuilt_lots), ZERO) != opening_added:
        return unverified()
    return rebuilt_lots


def _replay_core(
    ledger: Ledger,
    cutoff: date,
    checkpoints: list[date] | None,
    *,
    opening_adjustments: dict[int, tuple[Decimal, Decimal]] | None = None,
    cut_plan: _CutPlan | None = None,
    schedule: Mapping[tuple[object, date], date] | None = None,
    pre_boundary_sink: dict[tuple[object, date], tuple[dict[int, Decimal], dict[int, Decimal]]] | None = None,
    post_boundary_sink: dict[tuple[object, date], tuple[dict[int, Decimal], dict[int, Decimal]]] | None = None,
    carry_moves: bool = True,
    forced_unknown: Mapping[tuple[int, int, int | None, int], tuple[Decimal, int, str]] | None = None,
    links: object | None = None,
) -> tuple[ReplayResult, dict[tuple[int, int], list[Checkpoint]]]:
    if links is None:
        links = account_links(ledger)
    cps = checkpoints or []
    n_cps = len(cps)
    cps_set = set(cps)
    cp_out: dict[tuple[int, int], list[Checkpoint]] = {}
    cycle_action_ids, cycle_instrument_ids = _corporate_action_cycle_ids(ledger)
    matches = move_matches(ledger, cutoff) if carry_moves else EventPairMatches()
    statement_action_mismatches = list(ledger.statement_action_records)
    grouped_events: dict[tuple[int, int], list[LedgerEvent]] = defaultdict(list)
    for ev in ledger.events:
        if ev.trade_date > cutoff:
            continue
        acc = ledger.accounts.get(ev.account_id)
        if acc is not None and (acc.status == "superseded" or acc.superseded_by is not None):
            continue
        grouped_events[(ev.account_id, ev.instrument_id)].append(ev)
    # Accounts with a statement snapshot but no event yet (a detailed CAS balance) still take part
    # in the group: replaying their balance lets covering folios move lots.
    for snap in ledger.snapshots:
        if snap.as_of > cutoff:
            continue
        acc = ledger.accounts.get(snap.account_id)
        if acc is None or acc.status == "superseded" or acc.superseded_by is not None:
            continue
        key = (snap.account_id, snap.instrument_id)
        if key not in grouped_events:
            grouped_events[key] = []
    for key in _empty_linked_demats(ledger, links, grouped_events, cutoff):
        grouped_events[key] = []

    # A share merger or demerger moves lots into the new company on its ex-date, even when that
    # company has no rows yet. Create a replay group for every account that can receive them.
    cross_action_edges: list[tuple[int, int]] = []
    for source_iid, source_actions in ledger.corporate_actions.items():
        for ca in source_actions:
            if (
                ca.action_kind in SHARE_CORPORATE_ACTION_KINDS
                and ca.new_instrument_id is not None
                and ca.id not in cycle_action_ids
                and int(ca.new_instrument_id) in ledger.instruments
            ):
                cross_action_edges.append((source_iid, int(ca.new_instrument_id)))
    changed_groups = True
    while changed_groups:
        changed_groups = False
        for source_iid, target_iid in cross_action_edges:
            for aid, iid in list(grouped_events):
                if iid != source_iid:
                    continue
                target_key = (aid, target_iid)
                if target_key not in grouped_events:
                    grouped_events[target_key] = []
                    changed_groups = True

    open_lots: list[OpenLot] = []
    closed_matches: list[ClosedLotMatch] = []
    speculative_matches: list[SpeculativeMatch] = []
    corporate_action_effects: list[BonusEffect] = []
    pending_bonus_credits: list[BonusEffect] = []
    matched_statement_bonus_credits: dict[int, int] = {}
    statement_bonus_credit_linked_units: dict[int, Decimal] = {}
    statement_bonus_credit_remaining_units: dict[int, Decimal] = {}
    statement_bonus_credit_totals_by_action: dict[tuple[int, int], Decimal] = {}
    share_action_effects: list[ShareActionEffect] = []
    matched_statement_share_credits: dict[int, int] = {}
    statement_share_credit_linked_units: dict[int, Decimal] = {}
    statement_share_credit_remaining_units: dict[int, Decimal] = {}
    statement_share_credit_totals_by_action: dict[tuple[int, int], Decimal] = {}
    produced_lots: dict[tuple[int, int], list[tuple[date, OpenLot, int, int]]] = defaultdict(list)
    next_corporate_lot_id = [-10_000_000_000]
    cash_balances: dict[tuple[int, int], CashBalanceState] = {}
    units_by_acc_inst: dict[tuple[int, int], Decimal] = {}
    unmatched_disposals: list[UnmatchedDisposal] = []
    events_by_id = {ev.id: ev for ev in ledger.events}
    carried_slices: dict[int, list[CarriedSlice]] = {}

    # All accounts of one PAN and instrument are replayed on one timeline, so a statement
    # balance can see the PAN's units in its other accounts at its date. FIFO lots stay per account;
    # a disposal only draws on another demat/broker account when the PAN has more than one live
    # depository account for the instrument (issue #14).
    cash_keys: list[tuple[int, int]] = []
    pools: dict[tuple[str, object, int], list[tuple[int, int]]] = defaultdict(list)
    pan_candidates: dict[tuple[str, int], list[tuple[int, int]]] = defaultdict(list)
    for key in grouped_events:
        account_id, instrument_id = key
        inst = ledger.instruments[instrument_id]
        if inst.kind in CASH_LEDGER_KINDS:
            cash_keys.append(key)
            continue
        acc = ledger.accounts[account_id]
        if (
            inst.kind == "custom"
            and acc.status == "active"
            and acc.owner_pan
        ) or (
            acc.kind in DEPOSITORY_ACCOUNT_KINDS
            and acc.status == "active"
            and acc.owner_pan
            and is_demat_security(inst)
        ):
            pan_candidates[(acc.owner_pan, instrument_id)].append(key)
        else:
            pools[("account", account_id, instrument_id)].append(key)
    for (pan, instrument_id), original_keys in pan_candidates.items():
        keys = list(original_keys)
        if ledger.instruments[instrument_id].kind == "mutual_fund":
            # A chosen broker-folio link is its own queue: the chosen folio and only the
            # broker accounts that chose it for this fund. Other (unlinked) brokers and demats
            # keep their own pan pool and never draw from, or give units to, that folio.
            by_folio: dict[int, list[tuple[int, int]]] = defaultdict(list)
            linked_brokers: set[int] = set()
            for aid, iid in keys:
                if _account_role(ledger.accounts[aid]) != "broker":
                    continue
                folio_id = links.folio_of(aid, instrument_id)
                if folio_id is not None:
                    by_folio[folio_id].append((aid, iid))
                    linked_brokers.add(aid)
            linked_folios = set(by_folio)
            for folio_id, link_keys in by_folio.items():
                pool_keys = list(link_keys)
                fkey = (folio_id, instrument_id)
                if fkey in grouped_events and fkey not in pool_keys:
                    pool_keys.append(fkey)
                pools[("folio_link", folio_id, pan, instrument_id)] = pool_keys
                own_pool = pools.pop(("account", folio_id, instrument_id), None)
                if own_pool:
                    own_pool = [k for k in own_pool if k != fkey]
                    if own_pool:
                        pools[("account", folio_id, instrument_id)] = own_pool
            keys = [
                key
                for key in keys
                if key[0] not in linked_brokers and key[0] not in linked_folios
            ]
        if not keys:
            continue
        if len(keys) > 1:
            pools[("pan", pan, instrument_id)] = keys
        else:
            account_id = keys[0][0]
            pools[("account", account_id, instrument_id)] = keys

    epf_cash_keys = [key for key in cash_keys if ledger.instruments[key[1]].kind == "epf"]
    epf_parts, epf_missing_by_key = _epf_precompute(ledger, epf_cash_keys, grouped_events)

    for key in cash_keys:
        account_id, instrument_id = key
        raw_evs = grouped_events[key]
        inst = ledger.instruments[instrument_id]
        acc = ledger.accounts[account_id]
        owner_pan = acc.owner_pan
        # Two or more stated balances on one day: decide once here which counts (the last entered
        # or imported) and replay only that one everywhere (value, invested, gain, returns, split).
        val_by_day: dict[date, list[LedgerEvent]] = defaultdict(list)
        for v in raw_evs:
            if v.event_type == "VALUATION":
                val_by_day[v.trade_date].append(v)
        if inst.kind in CASH_LEDGER_KINDS:
            winner_by_day = {
                day: max(rows, key=lambda e: e.id) for day, rows in val_by_day.items()
            }
            evs = [
                ev
                for ev in raw_evs
                if ev.event_type != "VALUATION"
                or winner_by_day[ev.trade_date].id == ev.id
            ]
        else:
            evs = list(raw_evs)
        if inst.kind in ("epf", "ppf"):
            # Interest credited on the day of a withdrawal was in the balance that was withdrawn.
            evs.sort(key=lambda ev: _epf_local_order_key(ledger, ev))
        else:
            evs = _sort_events_unified(ledger, evs)

        state = CashBalanceState(
            account_id=account_id,
            instrument_id=instrument_id,
            owner_pan=owner_pan,
        )
        exempt_corpus = ZERO
        taxable_corpus = ZERO
        unknown_corpus = ZERO
        # True while a contribution or opening balance still backs the fund. Interest alone, however
        # old, says nothing about what later interest is earned on.
        has_base = False
        # EPF: a stated balance that rows do not explain has unknown composition, so later
        # interest cannot be split into taxable and exempt.
        epf_composition_unknown = False
        # Two or more stated balances on one day: say which one counts (ignored rows are not
        # replayed, so they have no effect on any figure).
        val_notes = [
            _provident_same_day_note(day, rows)
            for day, rows in sorted(val_by_day.items())
            if len(rows) > 1
        ]
        if val_notes:
            state.valuation_note = " ".join(val_notes)
        if inst.kind == "epf":
            state.epf_missing_employee_events = set(epf_missing_by_key.get(key, set()))
        cash_cps: list[Checkpoint] = []
        for ev in evs:
            while len(cash_cps) < n_cps and cps[len(cash_cps)] < ev.trade_date:
                bal = state.balance
                net_in = state.net_invested
                cash_cps.append((bal, net_in, bal, net_in, ZERO))
            if ev.event_type in ("CONTRIBUTION", "OPENING_LOT", "BUY"):
                state.total_contributions += ev.amount
                if state.invested_known:
                    state.invested += ev.amount
                if ev.amount > ZERO:
                    has_base = True
                if inst.kind == "epf":
                    # See docs/tax-rules.md#epf-taxable-interest
                    detail = ev.detail if isinstance(ev.detail, dict) else {}
                    if ev.event_type == "OPENING_LOT":
                        if ev.trade_date < EPF_TAXABLE_START:
                            # A balance before 1 April 2021 is all in the non-taxable account.
                            exempt_corpus += ev.amount
                        elif EPF_TAXABLE_CORPUS_KEY in detail and _epf_nonneg_decimal(
                            detail.get(EPF_TAXABLE_CORPUS_KEY)
                        ) is not None:
                            tax_c = min(
                                ev.amount,
                                _epf_nonneg_decimal(detail.get(EPF_TAXABLE_CORPUS_KEY)) or ZERO,
                            )
                            taxable_corpus += tax_c
                            exempt_corpus += ev.amount - tax_c
                        else:
                            # Post-2021 opening balance whose taxable part was not given: the
                            # composition is unknown, so interest on it cannot be split.
                            unknown_corpus += ev.amount
                    elif ev.trade_date < EPF_TAXABLE_START:
                        # Contributions before 1 April 2021 belong to the non-taxable account.
                        exempt_corpus += ev.amount
                    else:
                        emp_ex, emp_tax, emplr_amt = epf_parts.get(
                            ev.id, (ev.amount, ZERO, ZERO)
                        )
                        exempt_corpus += emp_ex + emplr_amt
                        taxable_corpus += emp_tax
                        fy = indian_fy(ev.trade_date)
                        state.fy_employee_contrib[fy] = (
                            state.fy_employee_contrib.get(fy, ZERO) + emp_ex + emp_tax
                        )
            elif ev.event_type in ("WITHDRAWAL", "SELL", "REDEMPTION"):
                balance_before = state.balance
                over_withdrawn = ev.amount > balance_before
                if over_withdrawn and inst.kind in ("epf", "ppf"):
                    state.over_withdrawn_event_ids.add(ev.id)
                # A withdrawal can't take out more than the balance on its day: the excess does not
                # make a later deposit smaller (issue #138). It is still flagged as over-withdrawn.
                effective_withdrawal = (
                    max(ZERO, balance_before) if over_withdrawn else ev.amount
                )
                state.total_withdrawals += effective_withdrawal
                if ev.amount > ZERO:
                    if over_withdrawn:
                        state.invested_known = False
                        if inst.kind in ("epf", "ppf"):
                            state.returns_unknown = True
                    elif state.invested_known and balance_before > ZERO:
                        taken = state.invested * ev.amount / balance_before
                        state.invested = max(ZERO, state.invested - taken)
                if inst.kind == "epf":
                    # Unverified reading chosen so tax is not understated: withdrawals reduce the
                    # non-taxable account first, then unknown composition, then taxable
                    # (docs/tax-rules.md#epf-taxable-interest).
                    w = min(ev.amount, exempt_corpus + unknown_corpus + taxable_corpus)
                    if w > ZERO:
                        from_exempt = min(exempt_corpus, w)
                        exempt_corpus -= from_exempt
                        w -= from_exempt
                        if w > ZERO:
                            from_unknown = min(unknown_corpus, w)
                            unknown_corpus -= from_unknown
                            w -= from_unknown
                        if w > ZERO:
                            taxable_corpus = max(ZERO, taxable_corpus - min(taxable_corpus, w))
                    if state.balance <= ZERO or exempt_corpus + unknown_corpus + taxable_corpus <= ZERO:
                        # Nothing of the old money is left: its unknown composition ends here
                        # (issue #175 review). New contributions start a fresh, known corpus.
                        exempt_corpus = ZERO
                        taxable_corpus = ZERO
                        unknown_corpus = ZERO
                        has_base = False
                        epf_composition_unknown = False
            elif ev.event_type == "INTEREST":
                if inst.kind == "epf":
                    fy = indian_fy(ev.trade_date)
                    tot_c = exempt_corpus + taxable_corpus + unknown_corpus
                    if ev.trade_date >= EPF_TAXABLE_START and (
                        not has_base
                        or tot_c <= ZERO
                        or unknown_corpus > ZERO
                        or epf_composition_unknown
                    ):
                        # No balance/composition to split by, or a full withdrawal before this
                        # credit: the split is unknown, never 0 taxable (issue #22 fix round).
                        state.epf_unknown_interest_events.add(ev.id)
                        state.unknown_interest += ev.amount
                        unknown_corpus += ev.amount
                    else:
                        if taxable_corpus > ZERO:
                            tax_int = (ev.amount * taxable_corpus / tot_c).quantize(
                                Decimal("0.01")
                            )
                            tax_int = max(ZERO, min(ev.amount, tax_int))
                        else:
                            tax_int = ZERO
                        ex_int = ev.amount - tax_int
                        state.epf_interest_splits[ev.id] = FyInterestSplit(
                            taxable=tax_int, exempt=ex_int
                        )
                        state.taxable_interest += tax_int
                        state.exempt_interest += ex_int
                        taxable_corpus += tax_int
                        exempt_corpus += ex_int
                        prev = state.fy_interest.get(fy, FyInterestSplit(ZERO, ZERO))
                        state.fy_interest[fy] = FyInterestSplit(
                            taxable=prev.taxable + tax_int, exempt=prev.exempt + ex_int
                        )
                else:
                    state.exempt_interest += ev.amount
                    fy = indian_fy(ev.trade_date)
                    prev = state.fy_interest.get(fy, FyInterestSplit(ZERO, ZERO))
                    state.fy_interest[fy] = FyInterestSplit(
                        taxable=prev.taxable, exempt=prev.exempt + ev.amount
                    )
            elif ev.event_type == "VALUATION":
                # A stated balance is the balance on its day. Every later row counts from it,
                # and rows entered later with an earlier date are behind this baseline.
                state.valuation_offset = ev.amount - state.row_balance
                state.valuation_date = ev.trade_date
                # A stated balance is known for invested only when the rows before it add up exactly
                # to it; a difference (higher or lower) is money of unknown origin (or missing).
                if state.valuation_offset != ZERO:
                    state.invested_known = False
                    state.returns_unknown = True
                    state.valuation_mismatch = True
                if inst.kind == "epf":
                    # The unexplained part of a stated balance has unknown composition
                    # (docs/tax-rules.md#epf-taxable-interest). A pre-2021 balance is all
                    # non-taxable, the same as an opening balance. A balance of 0 ends any old
                    # unknown composition: new contributions start a fresh, known corpus.
                    if ev.amount <= ZERO:
                        exempt_corpus = ZERO
                        taxable_corpus = ZERO
                        unknown_corpus = ZERO
                        has_base = False
                        epf_composition_unknown = False
                    elif ev.trade_date < EPF_TAXABLE_START:
                        exempt_corpus = ev.amount
                        taxable_corpus = ZERO
                        unknown_corpus = ZERO
                        epf_composition_unknown = False
                        has_base = True
                    else:
                        corpus_total = exempt_corpus + taxable_corpus + unknown_corpus
                        delta = ev.amount - corpus_total
                        if delta > ZERO:
                            unknown_corpus += delta
                        elif delta < ZERO:
                            w = -delta
                            from_exempt = min(exempt_corpus, w)
                            exempt_corpus -= from_exempt
                            w -= from_exempt
                            if w > ZERO:
                                from_unknown = min(unknown_corpus, w)
                                unknown_corpus -= from_unknown
                                w -= from_unknown
                            if w > ZERO:
                                taxable_corpus = max(
                                    ZERO, taxable_corpus - min(taxable_corpus, w)
                                )
                        if delta != ZERO:
                            epf_composition_unknown = True
                        if ev.amount > ZERO:
                            has_base = True
                        elif exempt_corpus + taxable_corpus + unknown_corpus <= ZERO:
                            has_base = False
        while len(cash_cps) < n_cps:
            bal = state.balance
            net_in = state.net_invested
            cash_cps.append((bal, net_in, bal, net_in, ZERO))
        if n_cps:
            cp_out[key] = cash_cps
        cash_balances[key] = state
        units_by_acc_inst[key] = state.balance

    # Group pools by (instrument, owner PAN or account) so bonus stripping sees all of a
    # person's accounts for one instrument at the end of each day, while FIFO pool boundaries
    # stay exactly as built above (RTA/CAS folios never pool; demat/broker accounts of one PAN
    # keep their existing pooling).
    pool_groups: dict[tuple, list[tuple[tuple, list[tuple[int, int]]]]] = defaultdict(list)
    for pkey, keys in pools.items():
        instrument_id = keys[0][1]
        acc0 = ledger.accounts[keys[0][0]]
        owner = acc0.owner_pan
        gkey = (instrument_id, owner) if owner else (instrument_id, f"account:{keys[0][0]}")
        pool_groups[gkey].append((pkey, keys))

    if matches.out_to_in:
        gkey_for_pair: dict[tuple[int, int], tuple] = {}
        opening_days_by_group: dict[tuple, set[date]] = {}
        for gk, entries in pool_groups.items():
            group_accounts = [aid for _pkey, keys in entries for aid, _iid in keys]
            for _pkey, keys in entries:
                for aid, iid in keys:
                    gkey_for_pair[(aid, iid)] = gk
            opening_days_by_group[gk] = _group_statement_opening_days(
                ledger,
                gk[0],
                group_accounts,
                cutoff,
                gk,
                schedule,
            )
        blocked: set[int] = set()
        for out_id, in_id in matches.out_to_in.items():
            out_ev = events_by_id.get(out_id)
            in_ev = events_by_id.get(in_id)
            if (
                out_ev is None
                or in_ev is None
                or out_ev.trade_date != in_ev.trade_date
                or (out_ev.printed_date is not None and in_ev.printed_date is not None)
            ):
                continue
            day = out_ev.trade_date
            out_gk = gkey_for_pair.get((out_ev.account_id, out_ev.instrument_id))
            in_gk = gkey_for_pair.get((in_ev.account_id, in_ev.instrument_id))
            if (
                day in opening_days_by_group.get(out_gk, set())
                or day in opening_days_by_group.get(in_gk, set())
            ):
                blocked.add(out_id)
        if blocked:
            pairs = {
                out_id: in_id
                for out_id, in_id in matches.out_to_in.items()
                if out_id not in blocked
            }
            matches = EventPairMatches(
                out_to_in=pairs,
                in_to_out={in_id: out_id for out_id, in_id in pairs.items()},
                kinds={
                    out_id: matches.kinds.get(out_id, "own_transfer") for out_id in pairs
                },
            )
    matched_out_ids = set(matches.out_to_in)
    matched_in_ids = set(matches.in_to_out)
    same_day_ids: set[int] = set()
    same_day_receivers: dict[int, int] = {}
    for out_id, in_id in matches.out_to_in.items():
        out_ev = events_by_id.get(out_id)
        in_ev = events_by_id.get(in_id)
        if out_ev is None or in_ev is None or out_ev.trade_date != in_ev.trade_date:
            continue
        same_day_ids.update((out_id, in_id))
        if matches.kinds.get(out_id) == "own_transfer":
            same_day_receivers[out_id] = in_ev.account_id
    ordered_gkeys = order_replay_groups(
        pool_groups, matches, events_by_id, cross_action_edges
    )
    companies = Companies(ledger, cycle_action_ids)
    sale_books: list[SaleBook] = []
    book_matches: list[int] = []  # where each book's rows start in `closed_matches`
    books_by_person: dict[str, list[SaleBook]] = defaultdict(list)
    for gkey in ordered_gkeys:
        pool_entries = pool_groups[gkey]
        instrument_id = gkey[0]
        inst = ledger.instruments[instrument_id]
        instrument_kind = inst.effective_kind
        all_account_ids = sorted(
            {aid for _pkey, keys in pool_entries for aid, _iid in keys},
            key=lambda aid: _account_order_key(ledger, aid),
        )
        group_owner_pan = (
            ledger.accounts[all_account_ids[0]].owner_pan if all_account_ids else None
        )
        owner_pan = group_owner_pan
        pool_by_account: dict[int, tuple[bool, list[int], bool]] = {}
        group_events_by_pool: list[tuple[tuple, list[int], bool, list]] = []
        for pkey, keys in pool_entries:
            p_account_ids = sorted(
                {aid for aid, _iid in keys}, key=lambda aid: _account_order_key(ledger, aid)
            )
            pooled = pkey[0] in ("pan", "folio_link")
            if pooled:
                events_pool = _merge_pool_events(ledger, keys, grouped_events, p_account_ids)
            else:
                events_pool = []
                for key in keys:
                    events_pool.extend(grouped_events[key])
            has_dep = any(is_depository_row(ev) for ev in events_pool)
            for aid in p_account_ids:
                pool_by_account[aid] = (pooled, p_account_ids, has_dep)
            group_events_by_pool.append((pkey, p_account_ids, pooled, events_pool))

        # Same-day matching owns the speculative/intraday rule (issue #16). It is per account
        # and per pool, so #14 pan pooling does not net trades across accounts or brokers.
        remainders: dict[int, FillRemainder] = {}
        for _pkey, _p_acc, _pooled, events_pool in group_events_by_pool:
            intraday = match_same_day_trades(
                events_pool,
                instrument_kind=instrument_kind,
                accounts=ledger.accounts,
            )
            speculative_matches.extend(intraday.matches)
            remainders.update(intraday.remainders)

        if len(group_events_by_pool) == 1:
            events_all = list(group_events_by_pool[0][3])
        else:
            # Merge pools day by day without changing the order inside any pool: a depository
            # row in one account must not change another account's same-day FIFO order.
            by_day: dict[date, list[LedgerEvent]] = defaultdict(list)
            for _pkey, _p_acc, _pooled, events_pool in group_events_by_pool:
                for ev in events_pool:
                    by_day[ev.trade_date].append(ev)
            events_all = [
                ev
                for day in sorted(by_day)
                for ev in by_day[day]
            ]
        # Detailed CAS statements have closing balance snapshots but no opening-balance events.
        # Replay those balances too (only in memory) so covering folios move lots to the more
        # exact folio and a duplicate transaction does not depend on which file came first
        #. Summary balances already have their opening event and are skipped.
        existing_statement_keys = {
            (ev.account_id, ev.instrument_id, ev.printed_date or ev.trade_date)
            for ev in events_all
            if _is_statement_opening(ev)
        }
        seen_replay_balances: set[tuple[int, date]] = set()
        for snap in ledger.snapshots:
            if (
                snap.instrument_id != instrument_id
                or snap.account_id not in all_account_ids
                or snap.as_of > cutoff
            ):
                continue
            snap_acc = ledger.accounts[snap.account_id]
            if _account_role(snap_acc) not in ("numbered_folio", "unnumbered_folio"):
                continue
            key = (snap.account_id, snap.as_of)
            if (snap.account_id, instrument_id, snap.as_of) in existing_statement_keys:
                continue
            if key in seen_replay_balances:
                continue
            seen_replay_balances.add(key)
            q = abs(snap.reported_units)
            amt = abs(snap.reported_value) if snap.reported_value is not None else ZERO
            events_all.append(
                LedgerEvent(
                    id=-(1_000_000_000 + snap.id),
                    event_type="OPENING_LOT",
                    account_id=snap.account_id,
                    instrument_id=instrument_id,
                    trade_date=snap.as_of,
                    settle_date=None,
                    quantity=q,
                    price=(amt / q if q > ZERO else ZERO),
                    amount=amt,
                    fees=ZERO,
                    currency="INR",
                    related_event_id=None,
                    source_kind=snap.source_kind,
                    import_file_id=snap.import_file_id,
                    dedup_key=f"replay_snapshot:{snap.id}",
                    occurrence_index=0,
                    detail={
                        "opening_balance_only": True,
                        "replay_snapshot_balance": True,
                    },
                    statement_units=q,
                )
            )
        # A complete depository CAS lists every share of every demat account in it; an account in
        # the list without this share has a balance of 0 on that date. The zero
        # participates in the same-day solve and never removes units by itself.
        for listed in ledger.statement_account_lists:
            if (
                not listed.complete
                or listed.as_of > cutoff
                or listed.source_kind not in ("cas_cdsl", "cas_nsdl")
                or listed.account_id not in all_account_ids
            ):
                continue
            declared = ledger.accounts.get(listed.account_id)
            if declared is None or _account_role(declared) != "demat":
                continue
            if (listed.account_id, instrument_id, listed.as_of) in existing_statement_keys:
                continue
            events_all.append(
                LedgerEvent(
                    id=-(2_000_000_000 + listed.id),
                    event_type="OPENING_LOT",
                    account_id=listed.account_id,
                    instrument_id=instrument_id,
                    trade_date=listed.as_of,
                    settle_date=None,
                    quantity=ZERO,
                    price=ZERO,
                    amount=ZERO,
                    fees=ZERO,
                    currency="INR",
                    related_event_id=None,
                    source_kind=listed.source_kind,
                    import_file_id=listed.import_file_id,
                    dedup_key=f"listed_zero:{listed.id}",
                    occurrence_index=0,
                    detail={
                        "opening_balance_only": True,
                        "demat_opening_balance": True,
                        "listed_zero": True,
                    },
                    statement_units=ZERO,
                )
            )
        cut_meta = cut_plan.groups.get(gkey) if cut_plan is not None else None
        if cut_meta is not None and schedule:
            transformed: list[LedgerEvent] = []
            for ev in events_all:
                if (
                    _is_statement_opening(ev)
                    and ev.printed_date is None
                    and _account_role(ledger.accounts[ev.account_id]) == "demat"
                    and (cut_date := schedule.get((gkey, ev.trade_date))) is not None
                ):
                    original_day = ev.trade_date
                    if cut_date != original_day:
                        net_dep = sum(
                            (
                                signed
                                for dep_date, signed in cut_meta.depository_rows.get(
                                    ev.account_id, ()
                                )
                                if cut_date < dep_date <= original_day
                            ),
                            ZERO,
                        )
                        adjusted_q = max(ZERO, _opening_q(ev) - net_dep)
                        detail = dict(ev.detail)
                        detail["_statement_date"] = original_day.isoformat()
                        ev = replace(
                            ev,
                            trade_date=cut_date,
                            quantity=adjusted_q,
                            statement_units=adjusted_q,
                            detail=detail,
                        )
                transformed.append(ev)
            events_all = transformed
        event_keys = _event_keys_map(ledger, events_all)
        events_all = _ordered_replay_events(
            ledger, events_all, matches, same_day_ids, keys=event_keys
        )
        actions = [
            ca
            for ca in ledger.corporate_actions.get(instrument_id, [])
            if ca.ex_date <= cutoff and ca.id not in cycle_action_ids
        ]
        # Two demergers of one share on the same day each take its own stated share of the
        # original cost; the parent keeps the rest, not a share of what the first left.
        if sum(1 for ca in actions if ca.action_kind == "DEMERGER") > 1:
            remaining_by_day: dict[date, Decimal] = {}
            adjusted_actions: list[CorporateAction] = []
            for ca in actions:
                if ca.action_kind == "DEMERGER":
                    remaining = remaining_by_day.get(ca.ex_date, ONE)
                    pct = _retained_pct(ca)
                    if pct is not None and pct < ONE and remaining > ZERO:
                        new_abs = ONE - pct
                        eff_new = min(ONE, new_abs / remaining)
                        remaining = max(ZERO, remaining - new_abs)
                        detail = dict(ca.detail)
                        detail["retained_cost_pct"] = _plain_decimal_text((ONE - eff_new) * HUNDRED)
                        ca = replace(ca, detail=detail)
                    remaining_by_day[ca.ex_date] = remaining
                adjusted_actions.append(ca)
            actions = adjusted_actions
        action_steps = _action_steps(actions, cutoff)
        link_resolution = ledger.link_resolution or ledger.memo.get("_link_resolution")
        linked_here = bool(
            link_resolution is not None and len(link_resolution.group_of(instrument_id)) > 1
        )
        targeting_share_actions = [
            ca
            for inst_actions in ledger.corporate_actions.values()
            for ca in inst_actions
            if (
                (
                    ca.action_kind in SHARE_CORPORATE_ACTION_KINDS
                    and ca.new_instrument_id == instrument_id
                )
                or (
                    linked_here
                    and ca.action_kind == "SPLIT"
                    and ca.instrument_id == instrument_id
                )
            )
            and ca.ex_date <= cutoff
            and ca.id not in cycle_action_ids
        ]
        targeting_share_actions.sort(key=lambda ca: (ca.ex_date, ca.id))
        share_effect_units: dict[tuple[int, int], Decimal] = {}
        for eff in share_action_effects:
            if eff.new_instrument_id != instrument_id:
                continue
            key = (eff.action_id, eff.account_id)
            share_effect_units[key] = share_effect_units.get(key, ZERO) + eff.units_after
        explained_share_by_action_account: dict[tuple[int, int], Fraction] = {}
        connected_credit_instruments = connected_shares(ledger, {instrument_id})
        if connected_credit_instruments <= {instrument_id}:
            credit_events = events_all
        else:
            credit_events = [
                ev
                for ev in ledger.events
                if ev.instrument_id in connected_credit_instruments
                and ev.trade_date <= cutoff
                and (acc := ledger.accounts.get(ev.account_id)) is not None
                and acc.status != "superseded"
                and acc.superseded_by is None
            ]
        statement_credits = [
            StatementBonusCredit(
                event_id=ev.id,
                account_id=ev.account_id,
                instrument_id=ev.instrument_id,
                credit_date=ev.trade_date,
                units=abs(ev.quantity),
            )
            for ev in credit_events
            if is_statement_bonus_credit_event(ev)
        ]
        explained_by_action_account: dict[tuple[int, int], Fraction] = {}
        group_produced = sorted(
            (
                entry
                for aid in all_account_ids
                for entry in produced_lots.get((instrument_id, aid), [])
            ),
            key=lambda item: (
                item[0],
                _lot_fifo_key(item[1]),
            ),
        )
        # What each account was entitled to at the ex-date of a bonus not credited yet.
        awaiting_credit: dict[tuple[int, int], _PendingBonus] = {}
        transfer_tracker = BonusTransferTracker()
        transfer_rows = [
            (ev, (ev.trade_date, ev.account_id, abs(ev.quantity)))
            for ev in events_all
            if ev.event_type == "TRANSFER_IN"
            and abs(ev.quantity) > ZERO
            and not is_statement_bonus_credit_event(ev)
            and not is_statement_share_credit_event(ev)
        ]
        all_transfer_in_events = [item for _ev, item in transfer_rows]
        transfer_in_events = [
            item
            for ev, item in transfer_rows
            if not (carry_moves and ev.id in matched_in_ids)
        ]

        ca_idx = 0
        lots_by_acc: dict[int, deque[OpenLot]] = {aid: deque() for aid in all_account_ids}
        lot_cps: dict[int, list[Checkpoint]] = {aid: [] for aid in all_account_ids}
        broker_assigned = _BrokerAssignments()
        account_rank = {
            aid: i
            for i, aid in enumerate(
                sorted(all_account_ids, key=lambda a: _account_order_key(ledger, a))
            )
        }
        broker_account_ids = [
            aid
            for aid in sorted(all_account_ids, key=account_rank.__getitem__)
            if _account_role(ledger.accounts[aid]) == "broker"
        ]
        next_lot_id = [-1]
        known_group_of: dict[int, tuple[str, int]] = {}
        group_members: dict[tuple[str, int], list[int]] = {}
        unknown_brokers_here: list[int] = []
        if is_demat_security(inst):
            linked_folio_of_broker: dict[int, int] = {}
            linked_folios_in_pool: set[int] = set()
            if instrument_kind == "mutual_fund":
                for aid in all_account_ids:
                    if _account_role(ledger.accounts[aid]) == "broker":
                        folio_id = links.folio_of(aid, instrument_id)
                        if folio_id is not None and folio_id in all_account_ids:
                            linked_folio_of_broker[aid] = folio_id
                            linked_folios_in_pool.add(folio_id)
            for aid in all_account_ids:
                acc_role = _account_role(ledger.accounts[aid])
                if aid in linked_folios_in_pool:
                    gkey_a = ("folio", aid)
                    known_group_of[aid] = gkey_a
                    group_members.setdefault(gkey_a, []).append(aid)
                elif acc_role == "demat":
                    gkey_a = ("demat", aid)
                    known_group_of[aid] = gkey_a
                    group_members.setdefault(gkey_a, []).append(aid)
                elif acc_role == "broker":
                    if aid in linked_folio_of_broker:
                        gkey_a = ("folio", linked_folio_of_broker[aid])
                        known_group_of[aid] = gkey_a
                        group_members.setdefault(gkey_a, []).append(aid)
                    else:
                        demat = links.demat_of(aid)
                        if demat is not None:
                            gkey_a = ("demat", demat)
                            known_group_of[aid] = gkey_a
                            group_members.setdefault(gkey_a, []).append(aid)
                        elif links.info(aid).outside:
                            # Its demat isn't in Chavanni: a queue of its own.
                            gkey_a = ("broker", aid)
                            known_group_of[aid] = gkey_a
                            group_members[gkey_a] = [aid]
                        elif links.info(aid).unknown:
                            unknown_brokers_here.append(aid)
        # A folio sale and the broker tradebook's sale of the same day and units are one sale
        # (issue #138), even when the rows were kept by the import. Equal rows pair one-to-one
        # first; what remains of one day/direction is one sale when several rows on one side add
        # up to one row on the other, or both sides' totals are equal. Keep-both rows stay apart,
        # and every row is used at most once.
        if instrument_kind == "mutual_fund":
            sale_types = ("SELL", "REDEMPTION", "SWITCH_OUT", "SWITCH_OUT_MERGER")

            def _is_kept_both(ev: LedgerEvent) -> bool:
                return isinstance(ev.detail, dict) and bool(ev.detail.get("kept_both_conflict"))

            drop_ids: set[int] = set()
            paired_ids = {
                int(item[0])
                for item in ledger.paired_folio_sales
                if int(item[3]) == instrument_id
            }
            for gk, members in group_members.items():
                if gk[0] != "folio":
                    continue
                folio_id = gk[1]
                broker_ids = [
                    m for m in members if _account_role(ledger.accounts[m]) == "broker"
                ]
                if not broker_ids:
                    continue
                broker_sales = [
                    ev
                    for ev in events_all
                    if ev.account_id in broker_ids
                    and ev.event_type in sale_types
                    and abs(ev.quantity) > ZERO
                    and ev.id not in paired_ids
                    and not _is_kept_both(ev)
                ]
                folio_sales = [
                    ev
                    for ev in events_all
                    if ev.account_id == folio_id
                    and ev.event_type in sale_types
                    and abs(ev.quantity) > ZERO
                    and ev.id not in paired_ids
                    and not _is_kept_both(ev)
                ]
                used_b: set[int] = set()
                used_f: set[int] = set()
                # Equal rows pair one-to-one first.
                for bev in broker_sales:
                    if bev.id in used_b:
                        continue
                    for fev in folio_sales:
                        if fev.id in used_f:
                            continue
                        if (
                            bev.trade_date == fev.trade_date
                            and abs(bev.quantity) == abs(fev.quantity)
                        ):
                            used_b.add(bev.id)
                            used_f.add(fev.id)
                            drop_ids.add(fev.id)
                            break
                remaining_b = [ev for ev in broker_sales if ev.id not in used_b]
                remaining_f = [ev for ev in folio_sales if ev.id not in used_f]
                sale_days = sorted(
                    {ev.trade_date for ev in remaining_b} & {ev.trade_date for ev in remaining_f}
                )
                for sale_day in sale_days:
                    bs = [ev for ev in remaining_b if ev.trade_date == sale_day]
                    fs = [ev for ev in remaining_f if ev.trade_date == sale_day]
                    if not bs or not fs:
                        continue
                    total_b = sum((abs(ev.quantity) for ev in bs), ZERO)
                    total_f = sum((abs(ev.quantity) for ev in fs), ZERO)
                    if total_b == total_f:
                        for fev in fs:
                            used_f.add(fev.id)
                            drop_ids.add(fev.id)
                        for bev in bs:
                            used_b.add(bev.id)
                        continue
                    for bev in list(bs):
                        if bev.id in used_b:
                            continue
                        avail = [ev for ev in fs if ev.id not in used_f]
                        picked = _subset_for_sum(
                            [(ev.id, abs(ev.quantity)) for ev in avail],
                            abs(bev.quantity),
                        )
                        if picked is not None:
                            used_b.add(bev.id)
                            for idx in picked:
                                fev = avail[idx]
                                used_f.add(fev.id)
                                drop_ids.add(fev.id)
                    for fev in list(fs):
                        if fev.id in used_f:
                            continue
                        avail = [ev for ev in bs if ev.id not in used_b]
                        picked = _subset_for_sum(
                            [(ev.id, abs(ev.quantity)) for ev in avail],
                            abs(fev.quantity),
                        )
                        if picked is not None:
                            used_f.add(fev.id)
                            drop_ids.add(fev.id)
                            for idx in picked:
                                used_b.add(avail[idx].id)
            if drop_ids:
                events_all = [ev for ev in events_all if ev.id not in drop_ids]
        timeline_dates = sorted(
            {ev.trade_date for ev in events_all}
            | {step.on for step in action_steps}
            | {entry[0] for entry in group_produced}
            | (cps_set if n_cps else set())
            | (cut_meta.needed_dates if cut_meta is not None else set())
        )
        folio_link_members: dict[int, list[int]] = {
            aid: [m for m in group_members.get(("folio", aid), ()) if m != aid]
            for aid in all_account_ids
            if ("folio", aid) in group_members
        }
        statement_original_dates: dict[int, date] = {}
        for stmt_ev in events_all:
            if not _is_statement_opening(stmt_ev):
                continue
            stmt_day = stmt_ev.trade_date
            raw_stmt_day = (
                stmt_ev.detail.get("_statement_date")
                if isinstance(stmt_ev.detail, dict)
                else None
            )
            if raw_stmt_day:
                try:
                    stmt_day = date.fromisoformat(str(raw_stmt_day))
                except ValueError:
                    pass
            statement_original_dates[stmt_ev.id] = stmt_day
        split_credit_units: dict[tuple[int, int], Decimal] = {}
        # What sale_order.py needs to say which lots a sale used (issue #129).
        held_so_far: set[int] = set()
        has_undated = False
        statement_units: list[StatementUnits] = []
        not_before: dict[int, date | None] = {}
        in_doubt = InDoubt()
        group_match_start = len(closed_matches)
        group_slices: list[SaleSlice] = []

        def _slices_for_closed_rows(_slices=group_slices, _start=group_match_start) -> None:
            """Rows that an action closed itself (no whole share left) come as they are."""
            _slices.extend(
                SaleSlice(m, m.acq_date, full_lot=True, recorded_on=None, carried=False)
                for m in closed_matches[_start + len(_slices) :]
            )

        def _same_demat(
            one: int, two: int, _kind=inst.kind, _isin=inst.isin, _iid=instrument_id
        ) -> bool:
            """Whether two accounts may be one demat queue (conservative for undated units)."""
            return links.possibly_same_demat(
                one,
                two,
                instrument_kind=_kind,
                instrument_isin=_isin,
                instrument_id=_iid,
            )

        capture_dates = cut_meta.needed_dates if cut_meta is not None else set()

        def _capture_boundary(
            _lots=lots_by_acc,
            _aids=all_account_ids,
            _assigned=broker_assigned,
        ) -> tuple[dict[int, Decimal], _AssignedState]:
            return (
                {aid: _units_in_lots(_lots[aid]) for aid in _aids},
                _assigned.snapshot(),
            )

        sale_books.append(SaleBook(instrument_id, group_slices, statement_units, _same_demat))
        books_by_person[group_owner_pan or f"account:{all_account_ids[0]}"].append(sale_books[-1])
        book_matches.append(group_match_start)
        person_books = books_by_person[group_owner_pan or f"account:{all_account_ids[0]}"]

        ev_idx = 0
        produced_idx = 0

        def _run_action_step(
            step: object,
            *,
            _all_account_ids: list[int] = all_account_ids,
            _lots_by_acc: dict[int, deque[OpenLot]] = lots_by_acc,
            _group_owner_pan: str | None = group_owner_pan,
            _instrument_kind: str = instrument_kind,
            _awaiting_credit: dict[tuple[int, int], _PendingBonus] = awaiting_credit,
            _instrument_id: int = instrument_id,
            _split_credit_units: dict[tuple[int, int], Decimal] = split_credit_units,
            _assigned: _BrokerAssignments = broker_assigned,
        ) -> None:
            before = (
                _linked_broker_units(ledger, _lots_by_acc, links)
                if _assigned.away and step.action.action_kind in ("SPLIT", "BONUS")
                else {}
            )
            _run_action_step_guarded(
                step,
                _all_account_ids,
                _lots_by_acc,
                owner_pan=_group_owner_pan,
                instrument_kind=_instrument_kind,
                awaiting_credit=_awaiting_credit,
                effects=corporate_action_effects,
                ledger=ledger,
                source_instrument_id=_instrument_id,
                produced_lots=produced_lots,
                share_effects=share_action_effects,
                next_corporate_lot_id=next_corporate_lot_id,
                split_credit_units=_split_credit_units,
                closed_matches=closed_matches,
                cutoff=cutoff,
            )
            if before:
                # A split or bonus changes the units that left a demat like all the others.
                after = _linked_broker_units(ledger, _lots_by_acc, links)
                for target, gone in _assigned.away.items():
                    if before.get(target, ZERO) > ZERO:
                        _assigned.away[target] = gone * after[target] / before[target]

        for day in timeline_dates:
            day_end = ev_idx
            while day_end < len(events_all) and events_all[day_end].trade_date == day:
                day_end += 1
            day_events = events_all[ev_idx:day_end]
            day_opening_decisions: dict[int, tuple[Decimal, Decimal, Decimal]] = {}
            demat_solved = False
            # On one day: first the target's own splits/bonuses (older actions never touch
            # shares arriving from a merger/demerger), then the arriving shares of a merger or
            # demerger (an event on the target's own timeline), then the company's own mergers
            # and demergers that take shares out (which depend on shares arriving into it), then
            # that day's rows.
            due_steps = []
            while ca_idx < len(action_steps) and action_steps[ca_idx].on <= day:
                due_steps.append(action_steps[ca_idx])
                ca_idx += 1
                in_doubt.clear()
            for step in due_steps:
                if step.action.action_kind not in SHARE_CORPORATE_ACTION_KINDS:
                    _run_action_step(step)
            while produced_idx < len(group_produced) and group_produced[produced_idx][0] <= day:
                arrived_on, incoming_lot, _aid, _sid = group_produced[produced_idx]
                produced_idx += 1
                if incoming_lot.remaining_units > ZERO:
                    # What arrives on one day keeps the old purchases' order, like a move's parts.
                    incoming_lot.moved_in = arrival_id(instrument_id, arrived_on)
                    has_undated = has_undated or not incoming_lot.acquired_known
                    held_so_far.add(incoming_lot.account_id)
                    lots = lots_by_acc[incoming_lot.account_id]
                    lots.append(incoming_lot)
                    # The arrival joins the FIFO queue on its effective date; among lots of one
                    # day the older purchase comes first.
                    lots_by_acc[incoming_lot.account_id] = deque(
                        sorted(lots, key=lot_order_key)
                    )
            for step in due_steps:
                if step.action.action_kind in SHARE_CORPORATE_ACTION_KINDS:
                    _run_action_step(step)
            match_start = len(closed_matches)
            pre_taken = False
            post_taken = False
            while ev_idx < day_end:
                ev = events_all[ev_idx]
                ev_idx += 1
                aid = ev.account_id
                ev_cat = _event_day_category(ledger, ev)
                if not pre_taken and ev_cat >= 1:
                    if day in capture_dates and pre_boundary_sink is not None:
                        pre_boundary_sink[(gkey, day)] = _capture_boundary()
                    pre_taken = True
                if not post_taken and ev_cat >= 2:
                    if day in capture_dates and post_boundary_sink is not None:
                        post_boundary_sink[(gkey, day)] = _capture_boundary()
                    post_taken = True
                if not demat_solved and ev_cat >= 1:
                    day_opening_decisions.update(
                        _solve_demat_balances(
                            ledger,
                            [row for row in day_events if row.printed_date is None],
                            lots_by_acc,
                            all_account_ids,
                            broker_assigned,
                            account_rank,
                            next_lot_id,
                            links,
                            awaiting_credit,
                            corporate_action_effects,
                            statement_original_dates,
                        )
                    )
                    demat_solved = True
                opening_added: Decimal | None = None
                opening_q: Decimal | None = None
                opening_explained: Decimal | None = None
                if _is_statement_opening(ev):
                    if ev.printed_date is not None and ev.id not in day_opening_decisions:
                        day_opening_decisions.update(
                            _solve_demat_balances(
                                ledger,
                                [row for row in day_events if row.printed_date == ev.printed_date],
                                lots_by_acc,
                                all_account_ids,
                                broker_assigned,
                                account_rank,
                                next_lot_id,
                                links,
                                awaiting_credit,
                                corporate_action_effects,
                                statement_original_dates,
                            )
                        )
                    if ev.id not in day_opening_decisions:
                        role = _account_role(ledger.accounts[aid])
                        if role in ("numbered_folio", "unnumbered_folio"):
                            day_opening_decisions[ev.id] = _folio_balance_decision(
                                ledger,
                                ev,
                                lots_by_acc,
                                all_account_ids,
                                account_rank,
                                next_lot_id,
                                folio_link_members,
                            )
                        else:
                            q_bal = _opening_q(ev)
                            own_units = _units_in_lots(lots_by_acc[aid])
                            added_bal = max(ZERO, q_bal - own_units)
                            day_opening_decisions[ev.id] = (added_bal, q_bal - added_bal, q_bal)
                    opening_added, opening_explained, opening_q = day_opening_decisions[ev.id]
                    if opening_adjustments is not None and ev.id > 0:
                        opening_adjustments[ev.id] = (opening_added, opening_explained)
                if ev.event_type in ACQUISITION_EVENTS:
                    lots = lots_by_acc[aid]
                    remainder = remainders.get(ev.id) if ev.event_type == "BUY" else None
                    if opening_added is not None:
                        qty = opening_added
                        amount = ev.amount
                        fees = ev.fees
                    elif remainder is not None:
                        qty = remainder.units
                        amount = remainder.amount
                        fees = remainder.fees
                    else:
                        qty = abs(ev.quantity)
                        amount = ev.amount
                        fees = ev.fees
                    if qty <= ZERO:
                        continue
                    is_statement_bonus = is_statement_bonus_credit_event(ev)
                    if is_statement_bonus:
                        effect_units = {
                            (eff.action_id, eff.account_id): eff.credited_units
                            for eff in corporate_action_effects
                            if eff.instrument_id == instrument_id
                        }
                        linked_action, linked_units, remaining_units, compared_units = (
                            statement_bonus_credit_action(
                                credit_date=ev.trade_date,
                                credit_units=abs(ev.quantity),
                                account_id=aid,
                                instrument_id=instrument_id,
                                actions=actions,
                                effect_units=effect_units,
                                explained=explained_by_action_account,
                                broker_accounts=(
                                    broker_account_ids
                                    if _account_role(ledger.accounts[aid]) == "demat"
                                    else ()
                                ),
                            )
                        )
                        if linked_action is not None:
                            matched_statement_bonus_credits[ev.id] = linked_action.id
                            statement_bonus_credit_linked_units[ev.id] = linked_units
                            statement_bonus_credit_remaining_units[ev.id] = remaining_units
                            for compared_aid, compared_qty in compared_units.items():
                                key = (linked_action.id, compared_aid)
                                statement_bonus_credit_totals_by_action[key] = (
                                    statement_bonus_credit_totals_by_action.get(key, ZERO)
                                    + compared_qty
                                )
                            if remaining_units <= ZERO:
                                continue
                            qty = remaining_units
                    elif (
                        targeting_share_actions
                        and ev.id not in matched_in_ids
                        and is_statement_share_credit_event(ev)
                    ):
                        credit_effect_units = {
                            **share_effect_units,
                            **split_credit_units,
                        }
                        linked_action, linked_units, remaining_units, compared_units = (
                            statement_share_credit_action(
                                credit_date=ev.trade_date,
                                credit_units=abs(ev.quantity),
                                account_id=aid,
                                instrument_id=instrument_id,
                                actions=targeting_share_actions,
                                effect_units=credit_effect_units,
                                explained=explained_share_by_action_account,
                                broker_accounts=(
                                    broker_account_ids
                                    if _account_role(ledger.accounts[aid]) == "demat"
                                    else ()
                                ),
                            )
                        )
                        if linked_action is not None:
                            matched_statement_share_credits[ev.id] = linked_action.id
                            statement_share_credit_linked_units[ev.id] = linked_units
                            statement_share_credit_remaining_units[ev.id] = remaining_units
                            for compared_aid, compared_qty in compared_units.items():
                                key = (linked_action.id, compared_aid)
                                statement_share_credit_totals_by_action[key] = (
                                    statement_share_credit_totals_by_action.get(key, ZERO)
                                    + compared_qty
                                )
                            eligible_expected = sum(
                                (
                                    credit_effect_units.get((linked_action.id, b_aid), ZERO)
                                    for b_aid in (
                                        aid,
                                        *(
                                            broker_account_ids
                                            if _account_role(ledger.accounts[aid]) == "demat"
                                            else ()
                                        ),
                                    )
                                ),
                                ZERO,
                            )
                            expected_here = eligible_expected
                            if expected_here > ZERO and abs(ev.quantity) != expected_here:
                                mismatch_key = (
                                    int(linked_action.new_instrument_id)
                                    if linked_action.new_instrument_id is not None
                                    else int(instrument_id)
                                )
                                statement_action_mismatches.append(
                                    (
                                        aid,
                                        mismatch_key,
                                        str(linked_action.action_kind).lower(),
                                        abs(ev.quantity),
                                        expected_here,
                                    )
                                )
                            if remaining_units <= ZERO:
                                continue
                            qty = remaining_units
                    # An original acquisition date (a merger or transfer, or a purchase date the
                    # user entered for an opening balance) replaces the trade date for FIFO and term.
                    facts_event = ev
                    if opening_added is not None:
                        facts_event = replace(
                            ev,
                            quantity=qty,
                            statement_units=opening_q if opening_q is not None else qty,
                            statement_explained=opening_explained or ZERO,
                        )
                    acq_date = acquisition_date(facts_event)
                    facts = event_facts(ledger, facts_event)
                    if ev.event_type == "SEGREGATION" and not facts.acquired_known:
                        inherited_date = segregation_inherited_date(ledger, ev)
                        if inherited_date is not None:
                            acq_date = inherited_date
                            facts = AcquisitionFacts(
                                cost_known=facts.cost_known,
                                acquired_known=True,
                                note=facts.note if not facts.cost_known else None,
                            )
                    statement_original_date: date | None = None
                    if opening_added is not None:
                        raw_statement_date = ev.detail.get("_statement_date")
                        if raw_statement_date:
                            try:
                                statement_original_date = date.fromisoformat(
                                    str(raw_statement_date)
                                )
                            except ValueError:
                                statement_original_date = None
                    if opening_added is not None and not facts.acquired_known:
                        acq_date = statement_original_date or ev.trade_date
                    split_date: date | None = None
                    # See docs/tax-rules.md#corporate-actions-and-transfers
                    if ev.event_type in _ORIGINAL_DATE_EVENTS:
                        # Units carried in after a split (a move between own accounts, a merger, an
                        # opening balance with its original date) are already post-split, so the
                        # corporate action is not applied to them again: record it here instead.
                        for ca in actions:
                            if (
                                ca.action_kind == "SPLIT"
                                and acq_date < ca.ex_date <= ev.trade_date
                                and ca.ratio_den > ZERO
                                and ca.ratio_num > ZERO
                            ):
                                split_date = ca.ex_date
                    base_key = event_keys.get(ev.id)
                    if base_key is None:
                        base_key = _event_lot_fifo_key(
                            ev,
                            ledger.accounts.get(aid),
                            acq_date=acq_date,
                        )
                    elif acq_date != base_key[0]:
                        base_key = (acq_date, *base_key[1:])
                    new_lots: list[OpenLot]
                    if carry_moves and ev.id in matched_in_ids:
                        out_id = matches.in_to_out[ev.id]
                        out_ev = events_by_id.get(out_id)
                        if out_ev is not None:
                            new_lots = carried_incoming_lots(
                                ledger,
                                ev,
                                instrument_id=instrument_id,
                                account_id=aid,
                                owner_pan=group_owner_pan,
                                qty=qty,
                                amount=amount,
                                fees=fees,
                                facts=facts,
                                acq_date=acq_date,
                                split_date=split_date,
                                out_ev=out_ev,
                                out_qty=abs(out_ev.quantity),
                                slices=_incoming_slices(ev.id, carried_slices),
                                match_kind=matches.kinds.get(out_id, "own_transfer"),
                                next_lot_id=next_lot_id,
                            )
                        else:
                            new_lots = []
                    else:
                        new_lots = []
                    if not new_lots:
                        new_lots = [
                            incoming_main_lot(
                                ev,
                                instrument_id=instrument_id,
                                account_id=aid,
                                owner_pan=group_owner_pan,
                                qty=qty,
                                amount=amount,
                                fees=fees,
                                facts=facts,
                                acq_date=acq_date,
                                split_date=split_date,
                                lot_id=ev.id,
                                transfer_rule_ids=acquisition_transfer_rules(
                                    ev, ledger=ledger
                                ),
                                statement_bonus_credit_id=(
                                    ev.id if is_statement_bonus else None
                                ),
                                recorded_on=statement_original_date,
                                queue_by_credit=carry_moves,
                                fifo_key=base_key,
                            )
                        ]
                    if new_lots and (
                        not new_lots[0].fifo_key
                        or (len(new_lots) > 1 and not all(lot.fifo_key for lot in new_lots))
                    ):
                        new_lots = [
                            lot if lot.fifo_key else replace(lot, fifo_key=base_key)
                            for lot in new_lots
                        ]
                    if (
                        opening_added is not None
                        and len(new_lots) == 1
                        and facts.cost_known
                        and facts.acquired_known
                        and acq_date < ev.trade_date
                    ):
                        new_lots = _split_opening_bonus_lots(
                            ledger,
                            ev,
                            actions,
                            instrument_kind,
                            opening_added,
                            new_lots,
                            acq_date,
                            aid,
                            instrument_id,
                            group_owner_pan,
                            lots_by_acc,
                            corporate_action_effects,
                            awaiting_credit,
                        )
                    if (ledger.instrument_links or ledger.memo.get("_instrument_links")) or any(
                        lot.fmv_2018_source_instrument_id is not None for lot in new_lots
                    ):
                        lot_source_stored = (
                            int(ev.stored_instrument_id)
                            if ev.stored_instrument_id is not None
                            else int(instrument_id)
                        )
                        lot_fmv_source = _isin_instrument_on_reference(
                            ledger, lot_source_stored
                        )
                        new_lots = [
                            lot
                            if lot.fmv_2018_source_instrument_id is not None
                            else replace(lot, fmv_2018_source_instrument_id=lot_fmv_source)
                            for lot in new_lots
                        ]
                    if opening_added is not None and opening_added > ZERO:
                        statement_day = statement_original_date or ev.trade_date
                        not_before[ev.id] = statement_not_before(
                            ledger, aid, instrument_id, statement_day
                        )
                        extra = StatementUnits(
                            account_id=aid,
                            event_id=ev.id,
                            statement_day=statement_day,
                            units=opening_added,
                            sales_before=len(group_slices),
                            entered_on=acq_date if facts.acquired_known else None,
                            not_before=not_before[ev.id],
                        )
                        statement_units.append(extra)
                        if facts.acquired_known and any(book.slices for book in person_books):
                            new_lots = [
                                part
                                for lot in new_lots
                                for part in keep_sold_units_undated(
                                    lot, extra, person_books, companies, next_lot_id
                                )
                            ]
                    has_undated = has_undated or any(not lot.acquired_known for lot in new_lots)
                    held_so_far.add(aid)
                    if carry_moves and ev.id in matched_in_ids:
                        for lot in new_lots:
                            lot.moved_in = ev.id
                    pooled_flag, _pool_aids, has_dep = pool_by_account[aid]
                    _insert_lots(
                        lots_by_acc, aid, new_lots, pooled_flag=pooled_flag, has_dep=has_dep
                    )
                elif ev.event_type in DISPOSAL_EVENTS:
                    remainder = remainders.get(ev.id) if ev.event_type == "SELL" else None
                    if remainder is not None:
                        qty_to_close = remainder.units
                        total_sell_qty = qty_to_close
                        total_sale_amt = remainder.amount
                        total_sell_fees = remainder.fees
                        total_stt = remainder.stt
                    else:
                        qty_to_close = abs(ev.quantity)
                        total_sell_qty = qty_to_close
                        total_sale_amt = ev.amount
                        total_sell_fees = ev.fees
                        total_stt = _stt_from_detail(ev.detail)
                    if qty_to_close <= ZERO:
                        continue
                    if broker_assigned and _account_role(ledger.accounts[aid]) == "broker":
                        # The sold units may have come out of any demat, so each one's last
                        # statement promises that many fewer units now.
                        broker_assigned.lower_every(qty_to_close)
                    # A depository market-sale debit has no price: it is a sale, not a transfer.
                    sale_price_known = not is_market_sale(ev.event_type, ev.detail)

                    # FIFO per account first, then this pool's other live accounts when pooled
                    # (broker before demat) if the disposal exceeds its own account's units.
                    sale_amt_rem = total_sale_amt
                    sell_fees_rem = total_sell_fees
                    stt_rem = total_stt
                    source_aids = [aid]
                    receiver_aid = same_day_receivers.get(ev.id)
                    same_day_own_move = receiver_aid is not None
                    pooled_flag, pool_account_ids, _has_dep = pool_by_account[aid]
                    if same_day_own_move:
                        # A same-day own move takes units from the sender, and broker lots that
                        # main's own pooled disposal path would include for a depository row,
                        # but never from the receiving account or another demat.
                        if pooled_flag and is_depository_row(ev):
                            source_aids.extend(
                                other
                                for other in pool_account_ids
                                if other != aid
                                and other != receiver_aid
                                and _account_role(ledger.accounts[other]) == "broker"
                            )
                    elif pooled_flag and (
                        ev.event_type in ("SELL", "REDEMPTION") or is_depository_row(ev)
                    ):
                        source_aids.extend(
                            other for other in pool_account_ids if other != aid
                        )
                    elif _account_role(ledger.accounts[aid]) in (
                        "numbered_folio",
                        "unnumbered_folio",
                    ) and ev.event_type in (
                        "SELL",
                        "REDEMPTION",
                        "SWITCH_OUT",
                        "SWITCH_OUT_MERGER",
                    ):
                        # A redemption or switch-out in a more exact folio can use the lots of the
                        # less exact folios that cover it.
                        target_acc = ledger.accounts[aid]
                        target_exact = folio_exactness(target_acc.external_id)
                        donors = [
                            oid
                            for oid in all_account_ids
                            if oid != aid
                            and _account_role(ledger.accounts[oid])
                            in ("numbered_folio", "unnumbered_folio")
                            and folio_exactness(ledger.accounts[oid].external_id)
                            < target_exact
                            and folio_covers(
                                ledger.accounts[oid].external_id, target_acc.external_id
                            )
                        ]
                        donors.sort(key=lambda oid: account_rank.get(oid, 999999))
                        source_aids.extend(donors)
                    if ev.id in matched_out_ids:
                        carried_slices[matches.out_to_in[ev.id]] = []
                    sale_slices: list[SaleSlice] = []
                    group_accounts: list[int] = []
                    legacy_today = False
                    if pooled_flag and is_demat_security(inst):
                        aid_role = _account_role(ledger.accounts[aid])
                        known_key = known_group_of.get(aid)
                        if links.only_queue(group_owner_pan) and not (
                            known_key is not None and known_key[0] == "folio"
                        ):
                            # One demat and one broker are main's single queue, with its exact
                            # units, moves and same-day tie order.
                            legacy_today = True
                        elif known_key is None:
                            # A broker whose link is unknown: today's order.
                            legacy_today = True
                        elif aid_role == "demat" and unknown_brokers_here:
                            # A demat when a broker of this share has an unknown link: today's order.
                            legacy_today = True
                        else:
                            group_accounts = list(group_members.get(known_key, ()))
                    if (
                        legacy_today
                        and len(source_aids) > 1
                        and ev.id not in matched_out_ids
                        and not same_day_own_move
                    ):
                        # Main's one-demat-and-one-broker queue exchange, kept so a sale with an
                        # unknown link keeps today's figures and units per account.
                        live = [
                            oid
                            for oid in pool_account_ids
                            if oid == aid
                            or (oid in held_so_far and not links.info(oid).outside)
                            or _account_role(ledger.accounts[oid]) == "demat"
                        ]
                        if len(live) == 2 and {
                            _account_role(ledger.accounts[oid]) for oid in live
                        } == {"broker", "demat"}:
                            twin = live[0] if live[1] == aid else live[1]
                            lots_by_acc[aid], lots_by_acc[twin] = put_oldest_first(
                                lots_by_acc[aid], lots_by_acc[twin], qty_to_close, next_lot_id
                            )
                    fallback_index = 0
                    group_queue = list(group_accounts)
                    while qty_to_close > ZERO:
                        source_aid: int | None = None
                        if group_queue:
                            best_day = None
                            best_lot = None
                            for oid in group_queue:
                                queue = lots_by_acc[oid]
                                if not queue:
                                    continue
                                lot = queue[0]
                                qday = lot.queue_date or lot.acq_date
                                if source_aid is None or qday < best_day:
                                    source_aid = oid
                                    best_day = qday
                                    best_lot = lot
                                elif qday == best_day:
                                    assert best_lot is not None
                                    # One comparable key: queue day, own account first on a
                                    # same-day tie (#154), then the unified source/content key,
                                    # then account order. Never a mixed-type fallback.
                                    cand_key = (
                                        *lot_sell_order_key(lot, aid),
                                        account_rank.get(oid, 999999),
                                    )
                                    best_key = (
                                        *lot_sell_order_key(best_lot, aid),
                                        account_rank.get(source_aid, 999999),
                                    )
                                    take = cand_key < best_key
                                    if take:
                                        source_aid = oid
                                        best_lot = lot
                            if source_aid is None:
                                group_queue = []
                        if source_aid is None:
                            while fallback_index < len(source_aids):
                                cand = source_aids[fallback_index]
                                if (
                                    lots_by_acc[cand]
                                    and lots_by_acc[cand][0].remaining_units > ZERO
                                ):
                                    source_aid = cand
                                    break
                                fallback_index += 1
                            if source_aid is None:
                                break
                        source_lots = lots_by_acc[source_aid]
                        lot = source_lots[0]
                        take = min(qty_to_close, lot.remaining_units)
                        if take <= ZERO:
                            source_lots.popleft()
                            if group_queue and source_aid in group_queue:
                                continue
                            fallback_index += 1
                            continue
                        full_lot = take == lot.remaining_units
                        source_bonus_note = lot.bonus_stripping_note

                        if full_lot:
                            cost_amt = lot.remaining_cost
                            acq_fee = lot.remaining_fees
                            adj_amt = lot.bonus_stripping_adjustment
                            lot.remaining_units = ZERO
                            lot.remaining_cost = ZERO
                            lot.remaining_fees = ZERO
                            lot.bonus_stripping_adjustment = ZERO
                            source_lots.popleft()
                        else:
                            frac = take / lot.remaining_units
                            cost_amt = lot.remaining_cost * frac
                            acq_fee = lot.remaining_fees * frac
                            adj_amt = lot.bonus_stripping_adjustment * frac
                            lot.remaining_units -= take
                            lot.remaining_cost -= cost_amt
                            lot.remaining_fees -= acq_fee
                            lot.bonus_stripping_adjustment -= adj_amt
                            if adj_amt > ZERO and lot.bonus_stripping_note:
                                # The note quotes what is left on this lot, not what was sold,
                                # even when the lot's cost is unknown (issue #125).
                                lot.bonus_stripping_note = updated_bonus_cost_adjustment_note(
                                    lot.bonus_stripping_note,
                                    lot.bonus_stripping_adjustment,
                                )
                        if full_lot or adj_amt <= ZERO or not source_bonus_note:
                            slice_bonus_note = source_bonus_note
                        else:
                            slice_bonus_note = updated_bonus_cost_adjustment_note(
                                source_bonus_note, adj_amt
                            )

                        if take == qty_to_close:
                            slice_sale = sale_amt_rem
                            slice_sell_fee = sell_fees_rem
                            slice_stt = stt_rem
                        else:
                            sell_frac = take / total_sell_qty
                            slice_sale = total_sale_amt * sell_frac
                            slice_sell_fee = total_sell_fees * sell_frac
                            slice_stt = total_stt * sell_frac
                            sale_amt_rem -= slice_sale
                            sell_fees_rem -= slice_sell_fee
                            stt_rem -= slice_stt

                        match_obj = ClosedLotMatch(
                            sell_event_id=ev.id,
                            sell_event_type=ev.event_type,
                            lot_id=lot.lot_id,
                            lot_event_type=lot.event_type,
                            account_id=aid,
                            instrument_id=instrument_id,
                            owner_pan=group_owner_pan,
                            acq_date=lot.acq_date,
                            sell_date=ev.trade_date,
                            units=take,
                            cost_amount=cost_amt,
                            allocated_acq_fees=acq_fee,
                            sale_amount=slice_sale,
                            allocated_sell_fees=slice_sell_fee,
                            stt=slice_stt,
                            is_sgb_primary=lot.is_sgb_primary,
                            cost_known=lot.cost_known,
                            acquired_known=lot.acquired_known,
                            quality_note=lot.quality_note,
                            sale_price_known=sale_price_known,
                            split_date=lot.split_date,
                            bonus_action_id=lot.bonus_action_id,
                            lot_account_id=lot.account_id,
                            bonus_stripping_adjustment=adj_amt,
                            bonus_stripping_note=slice_bonus_note,
                            statement_bonus_credit_id=lot.statement_bonus_credit_id,
                            fmv_2018_per_unit=lot.fmv_2018_per_unit,
                            fmv_2018_carried=lot.fmv_2018_carried,
                            fmv_2018_source_instrument_id=lot.fmv_2018_source_instrument_id,
                            origin_event_id=(
                                lot.origin_event_id
                                if lot.origin_event_id is not None
                                else lot.lot_id
                            ),
                            transfer_rule_ids=lot.transfer_rule_ids,
                            fifo_key=_lot_fifo_key(lot),
                            # The row to enter the date on, also after the units moved.
                            order_source_event_id=(
                                None if lot.acquired_known else lot.origin_event_id
                            ),
                        )
                        sale_slices.append(
                            SaleSlice(
                                match=match_obj,
                                queued_on=lot_queue_date(lot),
                                full_lot=full_lot,
                                recorded_on=lot.recorded_on,
                                # Units that a short sender takes from another demat (as main
                                # does) are not the ones that moved: their cost and date stay
                                # behind.
                                carried=ev.id in matched_out_ids
                                and (
                                    source_aid == aid
                                    or _account_role(ledger.accounts[source_aid]) != "demat"
                                    or (bool(group_accounts) and source_aid in group_accounts)
                                ),
                                moved_in=lot.moved_in,
                            )
                        )
                        qty_to_close -= take

                    if len(sale_slices) > 1:
                        sale_slices = join_slices(sale_slices)
                    if forced_unknown:
                        forced_slices: list[SaleSlice] = []
                        for sl in sale_slices:
                            fm = sl.match
                            spec = forced_unknown.get(
                                (fm.sell_event_id, fm.lot_id, fm.lot_account_id, fm.account_id)
                            )
                            if spec is None or spec[0] <= ZERO:
                                forced_slices.append(sl)
                                continue
                            unknown_units, source_id, note = spec
                            if fm.units - unknown_units <= Decimal("0.00005"):
                                forced_slices.append(
                                    replace(
                                        sl,
                                        match=_unknown(fm, source_id, note),
                                    )
                                )
                            else:
                                rest_match, part_match = _split(fm, unknown_units)
                                forced_slices.append(
                                    replace(sl, match=rest_match, full_lot=False)
                                )
                                forced_slices.append(
                                    replace(
                                        sl,
                                        match=_unknown(part_match, source_id, note),
                                        full_lot=False,
                                    )
                                )
                        sale_slices = forced_slices
                    if has_undated:
                        sale_slices = mark_undated_still_held(
                            sale_slices,
                            (lot for oid in all_account_ids for lot in lots_by_acc[oid]),
                            _same_demat,
                            not_before,
                            in_doubt,
                        )
                    _slices_for_closed_rows()
                    for sl in sale_slices:
                        closed_matches.append(sl.match)
                        group_slices.append(sl)
                        if sl.carried:
                            carried_slices[matches.out_to_in[ev.id]].append(
                                CarriedSlice.from_match(
                                    sl.match,
                                    full_lot=sl.full_lot,
                                    recorded_on=sl.recorded_on,
                                    out_event_id=ev.id,
                                )
                            )

                    if qty_to_close > ZERO:
                        # Non-taxable transfers and mergers still show as unmatched units for the
                        # holding, but only taxable sales make the tax year incomplete (issue #15).
                        taxable = (
                            ev.event_type not in ("TRANSFER_OUT", "SWITCH_OUT_MERGER")
                            or not sale_price_known
                        )
                        unmatched_disposals.append(
                            UnmatchedDisposal(
                                account_id=aid,
                                instrument_id=instrument_id,
                                date=ev.trade_date,
                                units=qty_to_close,
                                event_id=ev.id,
                                event_type=ev.event_type,
                                taxable=taxable,
                                sale_price_known=sale_price_known,
                                sale_amount=sale_amt_rem,
                                sell_fees=sell_fees_rem,
                                stt=stt_rem,
                            )
                        )

            if day in capture_dates:
                boundary = _capture_boundary()
                if not pre_taken and pre_boundary_sink is not None:
                    pre_boundary_sink[(gkey, day)] = boundary
                if not post_taken and post_boundary_sink is not None:
                    post_boundary_sink[(gkey, day)] = boundary

            _lower_broker_assignments(
                ledger, broker_assigned, lots_by_acc, all_account_ids, links
            )
            # End of the day: every event of the day is applied, so bonus stripping sees the
            # bonus units still held at the end of the day (whatever order sales were entered).
            day_match_indices = list(range(match_start, len(closed_matches)))
            pending_effects = [p.effect for p in awaiting_credit.values()]
            carried_bonus_ids = {
                lot.bonus_action_id
                for aid in all_account_ids
                for lot in lots_by_acc[aid]
                if lot.bonus_action_id is not None
            } | {
                m.bonus_action_id for m in closed_matches[match_start:] if m.bonus_action_id is not None
            }
            own_action_ids = {ca.id for ca in actions}
            carried_bonus_actions = [
                ca
                for inst_actions in ledger.corporate_actions.values()
                for ca in inst_actions
                if ca.action_kind == "BONUS"
                and ca.id in carried_bonus_ids
                and ca.id not in own_action_ids
            ]
            updates = apply_bonus_stripping_day(
                ledger,
                instrument_id=instrument_id,
                owner_pan=group_owner_pan,
                day=day,
                actions=actions,
                extra_bonus_actions=carried_bonus_actions,
                closed_matches=closed_matches,
                day_match_indices=day_match_indices,
                lots_by_acc=lots_by_acc,
                account_ids=all_account_ids,
                pending_effects=pending_effects,
                tracker=transfer_tracker,
                transfer_in_events=transfer_in_events,
                all_transfer_in_events=all_transfer_in_events,
                scheme_class_fn=scheme_class_on,
                statement_credits=statement_credits,
                statement_credit_remaining=statement_bonus_credit_remaining_units,
                matched_out_event_ids=(matched_out_ids if carry_moves else ()),
            )
            if updates:
                _apply_pending_updates(awaiting_credit, corporate_action_effects, updates)

            if n_cps and day in cps_set:
                for aid in all_account_ids:
                    lot_cps[aid].append(
                        _lots_checkpoint(
                            lots_by_acc[aid], _pending_units_for(awaiting_credit, aid)
                        )
                    )

        while ca_idx < len(action_steps):
            _run_action_step_guarded(
                action_steps[ca_idx],
                all_account_ids,
                lots_by_acc,
                owner_pan=group_owner_pan,
                instrument_kind=instrument_kind,
                awaiting_credit=awaiting_credit,
                effects=corporate_action_effects,
                ledger=ledger,
                source_instrument_id=instrument_id,
                produced_lots=produced_lots,
                share_effects=share_action_effects,
                next_corporate_lot_id=next_corporate_lot_id,
                closed_matches=closed_matches,
            )
            ca_idx += 1
        _slices_for_closed_rows()
        # Entitled at an ex-date on or before the cutoff, allotted after it: not in any lot yet.
        pending_bonus_credits.extend(
            p.effect for p in awaiting_credit.values() if p.effect.credited_units > ZERO
        )

        for aid in all_account_ids:
            lots = lots_by_acc[aid]
            key = (aid, instrument_id)
            units_by_acc_inst[key] = sum((lot.remaining_units for lot in lots), ZERO)
            if n_cps:
                cp_out[key] = lot_cps[aid]
            open_lots.extend(lots)

    if any(book.added for book in sale_books):
        # A trial sale replays one share with the moves found for the whole ledger (issue #202).
        moves = {
            out_id: (in_id, events_by_id[in_id].account_id)
            for out_id, in_id in (matches.out_to_in if carry_moves else {}).items()
            if in_id in events_by_id
        }
        _mark_sale_books(
            sale_books, book_matches, books_by_person, companies, closed_matches, moves
        )

    segregation_links: dict[tuple[int, int], date] = {}
    for seg_ev in ledger.events:
        if (
            seg_ev.event_type != "SEGREGATION"
            or seg_ev.trade_date > cutoff
        ):
            continue
        seg_acc = ledger.accounts.get(seg_ev.account_id)
        if seg_acc is None or seg_acc.status == "superseded" or seg_acc.superseded_by is not None:
            continue
        parent_id = segregation_parent_instrument(ledger, seg_ev)
        if parent_id is None:
            continue
        link_key = (seg_ev.account_id, parent_id)
        prev = segregation_links.get(link_key)
        if prev is None or seg_ev.trade_date < prev:
            segregation_links[link_key] = seg_ev.trade_date
    if segregation_links:
        for lot in open_lots:
            link_day = segregation_links.get((lot.account_id, lot.instrument_id))
            if link_day is not None:
                lot.transfer_rule_ids = tuple(
                    dict.fromkeys((*lot.transfer_rule_ids, SEGREGATION_COST_RULE_ID))
                )
        for idx, match in enumerate(closed_matches):
            link_day = segregation_links.get((match.account_id, match.instrument_id))
            if link_day is not None and match.sell_date >= link_day:
                closed_matches[idx] = replace(
                    match,
                    transfer_rule_ids=tuple(
                        dict.fromkeys((*match.transfer_rule_ids, SEGREGATION_COST_RULE_ID))
                    ),
                )

    ledger.memo["_statement_action_mismatches"] = tuple(statement_action_mismatches)
    if cycle_instrument_ids:
        cycle_note = (
            "The merger/demerger actions between these companies form a circle, so this holding "
            "can't be worked out yet. Nothing was changed."
        )
        for idx, lot in enumerate(open_lots):
            if lot.instrument_id in cycle_instrument_ids:
                open_lots[idx] = replace(
                    lot,
                    cost_known=False,
                    acquired_known=False,
                    quality_note=cycle_note,
                )

    matched_moves = build_matched_moves(matches, events_by_id, carried_slices, carry_moves)
    if carry_moves:
        ledger.memo[("matched_moves", cutoff)] = matched_moves
    else:
        ledger.memo.pop(("matched_moves", cutoff), None)
    return (
        ReplayResult(
            open_lots=open_lots,
            closed_matches=closed_matches,
            cash_balances=cash_balances,
            units_by_acc_inst=units_by_acc_inst,
            unmatched_disposals=unmatched_disposals,
            speculative_matches=speculative_matches,
            corporate_action_effects=corporate_action_effects,
            pending_bonus_credits=pending_bonus_credits,
            share_action_effects=share_action_effects,
            matched_moves=matched_moves,
            matched_statement_bonus_credits=matched_statement_bonus_credits,
            statement_bonus_credit_linked_units=statement_bonus_credit_linked_units,
            statement_bonus_credit_remaining_units=statement_bonus_credit_remaining_units,
            statement_bonus_credit_totals_by_action=statement_bonus_credit_totals_by_action,
            matched_statement_share_credits=matched_statement_share_credits,
            statement_share_credit_linked_units=statement_share_credit_linked_units,
            statement_share_credit_remaining_units=statement_share_credit_remaining_units,
            statement_share_credit_totals_by_action=statement_share_credit_totals_by_action,
        ),
        cp_out,
    )

def _replay_with_links(
    ledger: Ledger,
    cutoff: date,
    checkpoints: list[date] | None,
    *,
    links: AccountLinks,
    opening_adjustments: dict[int, tuple[Decimal, Decimal]] | None = None,
    carry_moves: bool = True,
) -> tuple[ReplayResult, dict[tuple[int, int], list[Checkpoint]]]:
    """Replay with statement cut points resolved against settlement and holidays."""
    plan = _build_statement_cut_plan(ledger, cutoff, links)
    schedule = dict(plan.schedule)
    while True:
        temp_adj: dict[int, tuple[Decimal, Decimal]] = {}
        pre_sink: dict[
            tuple[object, date], tuple[dict[int, Decimal], dict[int, Decimal]]
        ] = {}
        post_sink: dict[
            tuple[object, date], tuple[dict[int, Decimal], dict[int, Decimal]]
        ] = {}
        rep, cp = _replay_core(
            ledger,
            cutoff,
            checkpoints,
            opening_adjustments=temp_adj,
            cut_plan=plan,
            schedule=schedule,
            pre_boundary_sink=pre_sink,
            post_boundary_sink=post_sink,
            carry_moves=carry_moves,
            links=links,
        )
        refined = _refine_statement_cut_schedule(
            plan, schedule, pre_sink, post_sink, ledger, links
        )
        if refined == schedule:
            break
        schedule = refined
    # A later statement can mark part of an earlier sale's cost/date unknown after bonus
    # stripping already ran on that day. Replay once with those slices marked unknown from the
    # start, so the rule uses no known loss and says that it can't be worked out (#138).
    bonus_instruments = {
        iid
        for iid, actions in ledger.corporate_actions.items()
        if any(ca.action_kind == "BONUS" for ca in actions)
    }
    if bonus_instruments:
        forced: dict[tuple[int, int, int | None, int], tuple[Decimal, int, str]] = {}
        for m in rep.closed_matches:
            if (
                m.instrument_id not in bonus_instruments
                or not m.order_uncertain
                or m.order_source_event_id is None
                or not m.quality_note
                or UNKNOWN_ORDER_BEFORE_STATEMENT_NOTE not in m.quality_note
            ):
                continue
            key = (m.sell_event_id, m.lot_id, m.lot_account_id, m.account_id)
            note = UNKNOWN_ORDER_BEFORE_STATEMENT_NOTE
            prev = forced.get(key)
            if prev is None:
                forced[key] = (m.units, m.order_source_event_id, note)
            else:
                forced[key] = (prev[0] + m.units, prev[1], prev[2])
        if forced:
            rep, cp = _replay_core(
                ledger,
                cutoff,
                checkpoints,
                opening_adjustments=temp_adj,
                cut_plan=plan,
                schedule=schedule,
                carry_moves=carry_moves,
                forced_unknown=forced,
                links=links,
            )
    if opening_adjustments is not None:
        opening_adjustments.clear()
        opening_adjustments.update(temp_adj)
    ledger.memo[("statement_schedule", cutoff)] = schedule
    ledger.memo[("statement_assumed_unsettled", cutoff)] = plan.assumed
    ledger.memo[("statement_boundary_checkpoints", cutoff)] = post_sink
    return rep, cp


_SIG_PAISE = Decimal("0.01")


def _sig_paisa(value: Decimal) -> Decimal:
    return value.quantize(_SIG_PAISE, rounding=ROUND_HALF_UP)


def _closed_match_sig_key(
    acq_date: date,
    acquired_known: bool,
    cost_known: bool,
    split_date: date | None,
    lot_event_type: str,
    bonus_action_id: int | None,
    fmv_2018_per_unit: Decimal | None,
    fmv_2018_carried: bool,
    fmv_2018_source_instrument_id: int | None,
    is_sgb_primary: bool,
    sale_price_known: bool,
    transfer_rule_ids: tuple[str, ...],
    statement_bonus_credit_id: int | None,
    quality_note: str | None,
    order_uncertain: bool,
    order_source_event_id: int | None,
) -> tuple[object, ...]:
    """What must match for a sale: its lot dates, flags and term inputs (never amounts)."""
    return (
        acq_date.toordinal() if acquired_known else 0,
        acquired_known,
        cost_known,
        split_date.toordinal() if split_date is not None else 0,
        lot_event_type,
        bonus_action_id or 0,
        str(fmv_2018_per_unit) if fmv_2018_per_unit is not None else "",
        fmv_2018_carried,
        fmv_2018_source_instrument_id or 0,
        is_sgb_primary,
        sale_price_known,
        tuple(transfer_rule_ids),
        statement_bonus_credit_id or 0,
        quality_note or "",
        order_uncertain,
        order_source_event_id or 0,
    )


def _sale_signatures(rep: ReplayResult) -> dict[int, tuple[object, ...]]:
    """Each sale's lot dates/flags, units and cost per date, and totals rounded to the paisa."""
    grouped: dict[int, dict[tuple[object, ...], list[Decimal]]] = defaultdict(dict)
    totals: dict[int, list[Decimal]] = defaultdict(lambda: [ZERO, ZERO, ZERO])
    for m in rep.closed_matches:
        if m.sell_event_type in ("TRANSFER_OUT", "SWITCH_OUT_MERGER") and m.sale_price_known:
            continue
        key = _closed_match_sig_key(
            m.acq_date,
            m.acquired_known,
            m.cost_known,
            m.split_date,
            m.lot_event_type,
            m.bonus_action_id,
            m.fmv_2018_per_unit,
            m.fmv_2018_carried,
            # The share's own id says the same as no id.
            (
                m.fmv_2018_source_instrument_id
                if m.fmv_2018_source_instrument_id != m.instrument_id
                else None
            ),
            m.is_sgb_primary,
            m.sale_price_known,
            tuple(m.transfer_rule_ids),
            m.statement_bonus_credit_id,
            m.quality_note,
            m.order_uncertain,
            m.order_source_event_id,
        )
        bucket = grouped[m.sell_event_id].setdefault(key, [ZERO, ZERO])
        bucket[0] += m.units
        bucket[1] += m.cost_amount + m.allocated_acq_fees
        total = totals[m.sell_event_id]
        total[0] += m.sale_amount
        total[1] += m.allocated_sell_fees
        total[2] += m.stt
    out: dict[int, tuple[object, ...]] = {}
    for sale, buckets in grouped.items():
        total = totals[sale]
        total_cost = sum((values[1] for values in buckets.values()), ZERO)
        bucket_sig = tuple(
            sorted(
                (key, str(values[0]), _sig_paisa(values[1]))
                for key, values in buckets.items()
            )
        )
        out[sale] = (
            bucket_sig,
            _sig_paisa(total[0]),
            _sig_paisa(total[1]),
            _sig_paisa(total[2]),
            _sig_paisa(total[0] - total[1] - total_cost),
        )
    return out


def _held_signatures(rep: ReplayResult) -> dict[tuple[str, int], tuple[object, ...]]:
    """Each holding's remaining units and paid/tax cost (rounded to the paisa)."""
    grouped: dict[tuple[str, int], dict[str, object]] = {}
    for lot in rep.open_lots:
        if lot.remaining_units <= ZERO:
            continue
        key = (lot.owner_pan or "", lot.instrument_id)
        slot = grouped.setdefault(
            key,
            {
                "units": ZERO,
                "paid": ZERO,
                "tax": ZERO,
                "adj": ZERO,
                "cost_known": True,
                "acquired_known": True,
            },
        )
        slot["units"] = Decimal(slot["units"]) + lot.remaining_units  # type: ignore[arg-type]
        slot["paid"] = Decimal(slot["paid"]) + lot.paid_cost_with_fees  # type: ignore[arg-type]
        slot["tax"] = Decimal(slot["tax"]) + lot.cost_with_fees  # type: ignore[arg-type]
        slot["adj"] = Decimal(slot["adj"]) + lot.bonus_stripping_adjustment  # type: ignore[arg-type]
        if not lot.cost_known:
            slot["cost_known"] = False
        if not lot.acquired_known:
            slot["acquired_known"] = False
    return {
        key: (
            str(slot["units"]),
            _sig_paisa(Decimal(slot["paid"])),  # type: ignore[arg-type]
            _sig_paisa(Decimal(slot["tax"])),  # type: ignore[arg-type]
            _sig_paisa(Decimal(slot["adj"])),  # type: ignore[arg-type]
            bool(slot["cost_known"]),
            bool(slot["acquired_known"]),
        )
        for key, slot in grouped.items()
    }


def _prepare_simple_group(
    ledger: Ledger,
    cutoff: date,
    instruments: frozenset[int],
    owner_pan: str,
    group_events: list[LedgerEvent],
) -> tuple[list[LedgerEvent], list[int], dict[int, FillRemainder], list[CorporateAction]] | None:
    """Validate a simple BUY/SELL share group (bonuses allowed); None when a full replay is needed."""
    bonus_actions = []
    for iid in instruments:
        for ca in ledger.corporate_actions.get(iid, ()):
            if (
                ca.action_kind != "BONUS"
                or ca.allotment_date is not None
                or ca.ratio_num <= ZERO
                or ca.ratio_den <= ZERO
            ):
                return None
            bonus_actions.append(ca)
    if any(snap.instrument_id in instruments for snap in ledger.snapshots):
        return None
    if (
        len(instruments) != 1
        or ledger.statement_account_lists
        or ledger.instrument_links
        or ledger.memo.get("_instrument_links")
    ):
        return None
    live_events: list[LedgerEvent] = []
    for ev in group_events:
        if ev.trade_date > cutoff or ev.instrument_id not in instruments:
            continue
        if ev.event_type == "REVERSAL":
            continue
        acc = ledger.accounts.get(ev.account_id)
        inst = ledger.instruments.get(ev.instrument_id)
        if (
            acc is None
            or inst is None
            or not acc.owner_pan
            or acc.owner_pan != owner_pan
            or acc.status == "superseded"
            or acc.superseded_by is not None
            or acc.kind not in DEPOSITORY_ACCOUNT_KINDS
            or not is_demat_security(inst)
        ):
            continue
        if ev.event_type not in ("BUY", "SELL"):
            return None
        if ev.quantity <= ZERO:
            return None
        detail = ev.detail if isinstance(ev.detail, dict) else {}
        stt_raw = detail.get("stt")
        if stt_raw not in (None, ""):
            try:
                if Decimal(str(stt_raw)) < ZERO:
                    return None
            except (ArithmeticError, ValueError):
                return None
        if detail.get(DEPOSITORY_TXN_KEY):
            return None
        if ev.event_type == "BUY":
            facts = event_facts(ledger, ev)
            if not (facts.cost_known and facts.acquired_known):
                return None
        live_events.append(ev)
    if not live_events:
        return [], [], {}, []
    if bonus_actions:
        # A bonus stripping loss needs the full replay; use the fast path only when no sale in
        # a bonus's window can be at a loss (the benchmark's rising prices).
        for ca in bonus_actions:
            record, _ = effective_record_date(ca)
            buy_start = add_months(record, -3)
            sale_end = add_months(record, 9)
            buy_costs: list[Decimal] = []
            sale_nets: list[Decimal] = []
            for ev in live_events:
                detail = ev.detail if isinstance(ev.detail, dict) else {}
                if (
                    ev.event_type == "BUY"
                    and buy_start <= ev.trade_date < record
                    and ev.trade_date < ca.ex_date
                    and ev.quantity > ZERO
                ):
                    buy_costs.append((ev.amount + ev.fees) / ev.quantity)
                elif (
                    ev.event_type == "SELL"
                    and record < ev.trade_date <= sale_end
                    and ev.quantity > ZERO
                ):
                    stt_raw = detail.get("stt")
                    stt = Decimal(str(stt_raw)) if stt_raw not in (None, "") else ZERO
                    sale_nets.append((ev.amount - ev.fees - stt) / ev.quantity)
            if buy_costs and sale_nets and min(sale_nets) < max(buy_costs):
                return None
    live_events = _sort_events_unified(ledger, live_events)
    account_ids = sorted(
        {ev.account_id for ev in live_events}, key=lambda aid: _account_order_key(ledger, aid)
    )
    instrument_id = next(iter(instruments))
    remainders = match_same_day_trades(
        live_events,
        instrument_kind=ledger.instruments[instrument_id].effective_kind,
        accounts=ledger.accounts,
    ).remainders
    bonus_actions.sort(key=lambda ca: (ca.ex_date, ca.id))
    return live_events, account_ids, remainders, bonus_actions


def _simple_link_outcomes(
    ledger: Ledger,
    base_links: AccountLinks,
    forced: dict[int, int | None],
    prepared: tuple[
        list[LedgerEvent], list[int], dict[int, FillRemainder], list[CorporateAction]
    ],
    instruments: frozenset[int],
    owner_pan: str,
) -> tuple[
    dict[int, tuple[object, ...]],
    dict[tuple[str, int], tuple[tuple[object, ...], ...]],
]:
    """Sale and held-lot signatures for a simple BUY/SELL ledger group (no replays)."""
    live_events, account_ids, same_day_remainders, bonus_actions = prepared
    account_rank = {aid: i for i, aid in enumerate(account_ids)}
    instrument_id = next(iter(instruments))
    instrument_kind = ledger.instruments[instrument_id].effective_kind
    with localcontext() as ctx:
        ctx.prec = 60
        group_of: dict[int, tuple[str, int]] = {}
        for aid in account_ids:
            acc = ledger.accounts[aid]
            if _account_role(acc) == "demat":
                group_of[aid] = ("demat", aid)
            else:
                demat = forced[aid] if aid in forced else base_links.demat_of(aid)
                if demat is not None:
                    group_of[aid] = ("demat", demat)
        group_accounts: dict[tuple[str, int], list[int]] = defaultdict(list)
        for aid, gk in group_of.items():
            group_accounts[gk].append(aid)
        queues: dict[int, deque[list[object]]] = {aid: deque() for aid in account_ids}
        sales_sig: dict[int, tuple[object, ...]] = {}
        events_by_day: dict[date, list[LedgerEvent]] = defaultdict(list)
        for ev in live_events:
            events_by_day[ev.trade_date].append(ev)
        action_index = 0
        all_days = sorted(
            set(events_by_day) | {ca.ex_date for ca in bonus_actions}
        )
        for current_day in all_days:
            while (
                action_index < len(bonus_actions)
                and bonus_actions[action_index].ex_date == current_day
            ):
                ca = bonus_actions[action_index]
                action_index += 1
                for aid in account_ids:
                    held = sum(
                        (
                            lot[1]
                            for lot in queues[aid]
                            if lot[0] < ca.ex_date and lot[1] > ZERO
                        ),
                        ZERO,
                    )
                    if held <= ZERO:
                        continue
                    credited, _dropped = _bonus_amounts(
                        held * ca.ratio_num, ca.ratio_den, instrument_kind
                    )
                    if credited > ZERO:
                        queues[aid].append(
                            [
                                ca.ex_date,
                                credited,
                                ZERO,
                                ZERO,
                                -ca.id,
                                "BONUS",
                                ca.id,
                                (ca.ex_date, -1, ca.id),
                            ]
                        )
            for ev in events_by_day.get(current_day, ()):
                aid = ev.account_id
                remainder = same_day_remainders.get(ev.id)
                qty = remainder.units if remainder is not None else abs(ev.quantity)
                amount = remainder.amount if remainder is not None else ev.amount
                fees = remainder.fees if remainder is not None else ev.fees
                if qty <= ZERO:
                    continue
                if ev.event_type == "BUY":
                    queues[aid].append(
                        [ev.trade_date, qty, amount, fees, ev.id, "BUY", None, ()]
                    )
                    continue
                detail = ev.detail if isinstance(ev.detail, dict) else {}
                stt = (
                    remainder.stt
                    if remainder is not None
                    else Decimal(str(detail.get("stt") or "0"))
                )
                left = qty
                slices: list[tuple[date, Decimal, Decimal, str, int | None]] = []

                def take_lot(
                    source_aid: int,
                    _slices: list[tuple[date, Decimal, Decimal, str, int | None]] = slices,
                ) -> None:
                    nonlocal left
                    queue = queues[source_aid]
                    while left > ZERO and queue:
                        (
                            lot_day,
                            lot_units,
                            lot_cost,
                            lot_fees,
                            ev_id,
                            lot_event_type,
                            bonus_action_id,
                            fifo_key,
                        ) = queue[0]
                        piece = min(left, lot_units)
                        if piece >= lot_units:
                            queue.popleft()
                            cost_piece = lot_cost
                            fee_piece = lot_fees
                        else:
                            frac = piece / lot_units
                            cost_piece = lot_cost * frac
                            fee_piece = lot_fees * frac
                            queue[0] = [
                                lot_day,
                                lot_units - piece,
                                lot_cost - cost_piece,
                                lot_fees - fee_piece,
                                ev_id,
                                lot_event_type,
                                bonus_action_id,
                                fifo_key,
                            ]
                        _slices.append(
                            (
                                lot_day,
                                piece,
                                cost_piece + fee_piece,
                                lot_event_type,
                                bonus_action_id,
                            )
                        )
                        left -= piece

                gk = group_of.get(aid)
                fallback = [aid, *[x for x in account_ids if x != aid]]
                if gk is not None:
                    group_aids = group_accounts.get(gk, [aid])
                    while left > ZERO:
                        candidates = [a for a in group_aids if queues[a]]
                        if not candidates:
                            break
                        best_aid = candidates[0]
                        best_lot = queues[best_aid][0]
                        for cand_aid in candidates[1:]:
                            cand_lot = queues[cand_aid][0]
                            cand_fk = cand_lot[7]
                            best_fk = best_lot[7]
                            if cand_lot[0] != best_lot[0]:
                                take = cand_lot[0] < best_lot[0]
                            elif cand_fk and best_fk and cand_fk != best_fk:
                                take = cand_fk < best_fk
                            else:
                                cand_own = 0 if cand_aid == aid else 1
                                best_own = 0 if best_aid == aid else 1
                                rank = account_rank.get(cand_aid, 999999)
                                best_rank = account_rank.get(best_aid, 999999)
                                if cand_own != best_own:
                                    take = cand_own < best_own
                                elif rank != best_rank:
                                    take = rank < best_rank
                                else:
                                    tail = cand_fk or (cand_lot[0], 0, cand_lot[4])
                                    best_tail = best_fk or (
                                        best_lot[0],
                                        0,
                                        best_lot[4],
                                    )
                                    take = tail < best_tail
                            if take:
                                best_aid = cand_aid
                                best_lot = cand_lot
                        queue = queues[best_aid]
                        (
                            lot_day,
                            lot_units,
                            lot_cost,
                            lot_fees,
                            ev_id,
                            lot_event_type,
                            bonus_action_id,
                            fifo_key,
                        ) = queue[0]
                        piece = min(left, lot_units)
                        if piece >= lot_units:
                            queue.popleft()
                            cost_piece = lot_cost
                            fee_piece = lot_fees
                        else:
                            frac = piece / lot_units
                            cost_piece = lot_cost * frac
                            fee_piece = lot_fees * frac
                            queue[0] = [
                                lot_day,
                                lot_units - piece,
                                lot_cost - cost_piece,
                                lot_fees - fee_piece,
                                ev_id,
                                lot_event_type,
                                bonus_action_id,
                                fifo_key,
                            ]
                        slices.append(
                            (
                                lot_day,
                                piece,
                                cost_piece + fee_piece,
                                lot_event_type,
                                bonus_action_id,
                            )
                        )
                        left -= piece
                if left > ZERO:
                    # Other accounts as today: source account first, then account order.
                    for source_aid in fallback:
                        if left <= ZERO:
                            break
                        take_lot(source_aid)
                buckets: dict[tuple[object, ...], list[Decimal]] = {}
                cost_total = ZERO
                for lot_day, piece, cost, lot_event_type, bonus_action_id in slices:
                    key = _closed_match_sig_key(
                        lot_day,
                        True,
                        True,
                        None,
                        lot_event_type,
                        bonus_action_id,
                        None,
                        False,
                        None,
                        False,
                        True,
                        (),
                        None,
                        None,
                        False,
                        None,
                    )
                    bucket = buckets.setdefault(key, [ZERO, ZERO])
                    bucket[0] += piece
                    bucket[1] += cost
                    cost_total += cost
                bucket_sig = tuple(
                    sorted(
                        (key, str(values[0]), _sig_paisa(values[1]))
                        for key, values in buckets.items()
                    )
                )
                sale_q = _sig_paisa(amount)
                fees_q = _sig_paisa(fees)
                stt_q = _sig_paisa(stt)
                sales_sig[ev.id] = (
                    bucket_sig,
                    sale_q,
                    fees_q,
                    stt_q,
                    _sig_paisa(amount - fees - cost_total),
                )
        held_units = ZERO
        held_cost = ZERO
        for aid in account_ids:
            for lot in queues[aid]:
                lot_units, lot_cost, lot_fees = lot[1], lot[2], lot[3]
                if lot_units <= ZERO:
                    continue
                held_units += lot_units
                held_cost += lot_cost + lot_fees
        held_key = (owner_pan, instrument_id)
        held_sig = {
            held_key: (
                str(held_units),
                _sig_paisa(held_cost),
                _sig_paisa(held_cost),
                ZERO,
                True,
                True,
            )
        }
        return sales_sig, held_sig


def _scope_ledger_for_shares(
    ledger: Ledger,
    instruments: frozenset[int],
    events: list[LedgerEvent] | None = None,
) -> Ledger:
    """A copy with only these shares' rows/actions/snapshots, keeping every proof field."""
    if events is None:
        events = [ev for ev in ledger.events if ev.instrument_id in instruments]
    snapshots = [sn for sn in ledger.snapshots if sn.instrument_id in instruments]
    actions = {
        iid: list(acts)
        for iid, acts in ledger.corporate_actions.items()
        if iid in instruments
    }
    return replace(
        ledger,
        events=events,
        snapshots=snapshots,
        corporate_actions=actions,
        moved_rows={
            eid: ev for eid, ev in ledger.moved_rows.items() if ev.instrument_id in instruments
        },
        settlement_remainders={
            eid: ev
            for eid, ev in ledger.settlement_remainders.items()
            if ev.instrument_id in instruments
        },
        statement_action_records=tuple(
            rec for rec in ledger.statement_action_records if rec[1] in instruments
        ),
        memo={},
    )


def _broker_for_sale(
    ledger: Ledger,
    base_links: AccountLinks,
    group,
    sale_account: int,
    sale_demat: int | None = None,
) -> int:
    acc = ledger.accounts.get(sale_account)
    if acc is not None:
        role = _account_role(acc)
        if role == "broker" and sale_account in group.brokers:
            return sale_account
        if sale_demat is None:
            sale_demat = base_links.demat_of(sale_account)
        if sale_demat is not None:
            for broker_id in group.brokers:
                if sale_demat in base_links.info(broker_id).possible_demats:
                    return broker_id
    return group.brokers[0]


def _mark_link_uncertainty(
    ledger: Ledger,
    cutoff: date,
    baseline: ReplayResult,
    plan: LinkReplayPlan,
    base_links: AccountLinks,
) -> None:
    """Mark each sale/held lot whose outcome differs under another possible demat link."""
    baseline.link_notes = {}
    base_sales = _sale_signatures(baseline)
    base_held = _held_signatures(baseline)
    notes: dict[int, tuple[str, int]] = {}
    events_by_key: dict[tuple[str, int], list[LedgerEvent]] = defaultdict(list)
    for ev in ledger.events:
        if ev.trade_date > cutoff or ev.event_type == "REVERSAL":
            continue
        acc = ledger.accounts.get(ev.account_id)
        if acc is not None and acc.owner_pan:
            events_by_key[(acc.owner_pan, ev.instrument_id)].append(ev)

    def note_sales(group, sale_account, uncertain) -> None:
        for sid in uncertain:
            aid = sale_account.get(sid)
            if aid is None:
                continue
            broker = _broker_for_sale(ledger, base_links, group, aid)
            notes[sid] = (base_links.reason_for(broker), broker)

    def mark_held(held_keys, broker: int, reason: str) -> None:
        for key in held_keys:
            for lot in baseline.open_lots:
                if lot.remaining_units > ZERO and (
                    (lot.owner_pan or "", lot.instrument_id) == key
                ):
                    lot.link_note = reason
                    lot.link_account_id = broker

    # Non-simple groups that need real replays share one scoped replay when they have the same
    # owner and brokers and the same combinations (e.g. many holdings held by the same accounts).
    batch_entries: dict[tuple[object, ...], list[tuple]] = defaultdict(list)
    for group in plan.groups:
        group_matches = [
            m
            for m in baseline.closed_matches
            if m.instrument_id in group.instruments and m.owner_pan == group.owner_pan
        ]
        sale_ids = {m.sell_event_id for m in group_matches}
        sale_account = {m.sell_event_id: m.account_id for m in group_matches}
        held_keys = {
            key
            for key in base_held
            if key[0] == group.owner_pan and key[1] in group.instruments
        }
        if group.too_many:
            broker = group.brokers[0]
            note_sales(group, sale_account, sale_ids)
            if held_keys:
                mark_held(held_keys, broker, base_links.holding_reason_for(broker))
            # note_sales used its own broker choice; consistent with the first unlinked broker.
            for sid in sale_ids:
                notes[sid] = (base_links.reason_for(broker), broker)
            continue
        if not group.combos:
            continue
        group_events = [
            ev for iid in group.instruments for ev in events_by_key.get((group.owner_pan, iid), ())
        ]
        prepared = _prepare_simple_group(
            ledger, cutoff, group.instruments, group.owner_pan, group_events
        )
        if prepared is not None:
            uncertain: set[int] = set()
            held_uncertain = False
            for combo in group.combos:
                alt_sales, alt_held = _simple_link_outcomes(
                    ledger,
                    base_links,
                    dict(combo),
                    prepared,
                    group.instruments,
                    group.owner_pan,
                )
                for sid in sale_ids:
                    if base_sales.get(sid) != alt_sales.get(sid):
                        uncertain.add(sid)
                for key in held_keys:
                    if base_held.get(key) != alt_held.get(key):
                        held_uncertain = True
                if len(uncertain) >= len(sale_ids) and (not held_keys or held_uncertain):
                    break
            note_sales(group, sale_account, uncertain)
            if held_uncertain and held_keys:
                broker = group.brokers[0]
                mark_held(held_keys, broker, base_links.holding_reason_for(broker))
            continue
        combos_key = tuple(
            tuple(sorted(combo.items(), key=lambda item: item[0])) for combo in group.combos
        )
        key = (group.owner_pan, group.brokers, combos_key)
        batch_entries[key].append(
            (group, sale_ids, sale_account, held_keys, group_events)
        )

    for entries in batch_entries.values():
        first = entries[0][0]
        union_instruments = frozenset().union(*(entry[0].instruments for entry in entries))
        union_events = [ev for entry in entries for ev in entry[4]]
        scoped = _scope_ledger_for_shares(
            ledger, union_instruments, events=union_events
        )
        state = [
            [set(), False]  # uncertain sales, held uncertain
            for _entry in entries
        ]
        for combo in first.combos:
            forced = dict(combo)
            alt_links = AccountLinks(scoped, forced)
            alt_rep, _ = _replay_with_links(
                scoped,
                cutoff,
                None,
                links=alt_links,
                opening_adjustments=None,
                carry_moves=True,
            )
            alt_sales = _sale_signatures(alt_rep)
            alt_held = _held_signatures(alt_rep)
            for idx, (_group, sale_ids, _sale_account, held_keys, _events) in enumerate(entries):
                uncertain, held_uncertain = state[idx]
                for sid in sale_ids:
                    if base_sales.get(sid) != alt_sales.get(sid):
                        uncertain.add(sid)
                if not held_uncertain:
                    for key in held_keys:
                        if base_held.get(key) != alt_held.get(key):
                            held_uncertain = True
                            break
                state[idx][1] = held_uncertain
            if all(
                len(state[idx][0]) >= len(entries[idx][1])
                and (not entries[idx][3] or state[idx][1])
                for idx in range(len(entries))
            ):
                break
        for idx, (group, _sale_ids, sale_account, held_keys, _events) in enumerate(entries):
            uncertain, held_uncertain = state[idx]
            note_sales(group, sale_account, uncertain)
            if held_uncertain and held_keys:
                broker = group.brokers[0]
                mark_held(held_keys, broker, base_links.holding_reason_for(broker))
    baseline.link_notes = notes


def _replay(
    ledger: Ledger,
    cutoff: date,
    checkpoints: list[date] | None,
    *,
    opening_adjustments: dict[int, tuple[Decimal, Decimal]] | None = None,
    carry_moves: bool = True,
    verify_links: bool = True,
) -> tuple[ReplayResult, dict[tuple[int, int], list[Checkpoint]]]:
    """Replay with statement cut points and unknown demat links (issue #154)."""
    base_links = account_links(ledger)
    baseline, baseline_cp = _replay_with_links(
        ledger,
        cutoff,
        checkpoints,
        links=base_links,
        opening_adjustments=opening_adjustments,
        carry_moves=carry_moves,
    )
    if verify_links and checkpoints is None:
        plan = link_replay_plan(ledger, cutoff)
        if plan is not None:
            _mark_link_uncertainty(ledger, cutoff, baseline, plan, base_links)
            if carry_moves:
                ledger.memo[("matched_moves", cutoff)] = baseline.matched_moves
    return baseline, baseline_cp


# Long weekends can leave a 4-day gap between successive NAV dates. An earlier stored NAV older
# than this is not a day change: a month-old NAV must not show a month's move as one day.
DAY_CHANGE_MAX_PREVIOUS_DAYS = 5


def _price_dates(ledger: Ledger, instrument_id: int, series: list[PricePoint]) -> list[date]:
    memo_key = ("price_dates", instrument_id)
    dates = ledger.memo.get(memo_key)
    if dates is None or len(dates) != len(series):
        dates = [p.as_of for p in series]
        ledger.memo[memo_key] = dates
    return dates


def _custom_candidates(
    ledger: Ledger, instrument_id: int
) -> dict[int, dict[date, dict[str, list]]]:
    """Custom asset price candidates by account and day, before choosing the day's price.

    A stated value (VALUATION, or a depository statement's opening value) wins over purchase
    and sale prices; of two stated values the one entered last wins. Editing a row keeps its
    place because `CUSTOM_VALUE_ORDER_KEY` carries the original entry order across edits.
    Without a stated value the day uses the highest purchase/sale price (never an average), so
    import order cannot decide it.
    """
    key = ("custom_price_candidates", instrument_id)
    cached = ledger.memo.get(key)
    if cached is not None:
        return cached
    inst = ledger.instruments[instrument_id]
    by_acc: dict[int, dict[date, dict[str, list]]] = defaultdict(
        lambda: defaultdict(lambda: {"stated": [], "trade": []})
    )
    snap_by_key: dict[tuple[int, date], StatementSnapshot] = {}
    for sn in ledger.snapshots:
        if sn.instrument_id == instrument_id:
            cur = snap_by_key.get((sn.account_id, sn.as_of))
            if cur is None or sn.id > cur.id:
                snap_by_key[(sn.account_id, sn.as_of)] = sn

    def order_of(detail: Mapping[str, object], ev: LedgerEvent) -> tuple[int, int]:
        raw = detail.get(CUSTOM_VALUE_ORDER_KEY)
        if raw is not None:
            try:
                return (validated_custom_value_order(raw), int(ev.id))
            except (TypeError, ValueError, OverflowError):
                pass
        return (int(ev.id), int(ev.id))

    for ev in ledger.events:
        if ev.instrument_id != instrument_id:
            continue
        if inst.kind != "custom":
            continue
        acc = ledger.accounts.get(ev.account_id)
        if acc is None or acc.status == "superseded" or acc.superseded_by is not None:
            continue
        detail = ev.detail if isinstance(ev.detail, dict) else {}
        day = ev.trade_date
        entry = by_acc[ev.account_id][day]
        units = abs(ev.quantity)
        if ev.event_type == "VALUATION":
            if units <= ZERO:
                continue
            with localcontext() as ctx:
                ctx.prec = 60
                price = ev.amount / units
            if price < ZERO:
                continue
            entry["stated"].append((order_of(detail, ev), price))
            continue
        if ev.event_type == "OPENING_LOT" and (
            detail.get("demat_opening_balance")
            or (
                ev.source_kind in ("cas_cdsl", "cas_nsdl")
                and detail.get("opening_balance_only")
            )
        ):
            q = abs(ev.statement_units) if ev.statement_units is not None else units
            if q <= ZERO:
                continue
            stated_price: Decimal | None = None
            raw_value = detail.get("statement_value")
            if raw_value not in (None, ""):
                try:
                    raw_number = Decimal(str(raw_value))
                    stated_price = (
                        raw_number / q
                        if raw_number.is_finite() and raw_number >= ZERO
                        else None
                    )
                except (ArithmeticError, ValueError):
                    stated_price = None
            if stated_price is None:
                snap = snap_by_key.get((ev.account_id, day))
                if snap is not None and snap.reported_value is not None:
                    stated_price = abs(snap.reported_value) / q
            if stated_price is None:
                raw_price = detail.get("statement_price")
                if raw_price not in (None, ""):
                    try:
                        raw_number = Decimal(str(raw_price))
                        stated_price = (
                            raw_number
                            if raw_number.is_finite() and raw_number >= ZERO
                            else None
                        )
                    except (ArithmeticError, ValueError):
                        stated_price = None
            if stated_price is None and not detail.get(USER_ENTERED_COST_KEY):
                # An old statement row without the stored statement value: its initial amount
                # was the statement value, or its price was the statement price.
                if detail.get(COST_KNOWN_KEY) is False and ev.amount > ZERO:
                    stated_price = abs(ev.amount) / q
                elif ev.price > ZERO:
                    stated_price = ev.price
            if stated_price is not None and stated_price >= ZERO:
                entry["stated"].append((order_of(detail, ev), stated_price))
            continue
        if ev.event_type in _CUSTOM_PRICE_EVENTS and ev.event_type != "VALUATION":
            if ev.price > ZERO:
                entry["trade"].append(ev.price)
    cleaned: dict[int, dict[date, dict[str, list]]] = {}
    for aid, days in by_acc.items():
        kept = {d: e for d, e in days.items() if e["stated"] or e["trade"]}
        if kept:
            cleaned[aid] = kept
    ledger.memo[key] = cleaned
    return cleaned


def _resolve_custom_day(
    instrument_id: int, day: date, entry: Mapping[str, list]
) -> PricePoint | None:
    stated = entry.get("stated") or []
    if stated:
        _order, price = max(stated, key=lambda item: item[0])
    else:
        trades = entry.get("trade") or []
        if not trades:
            return None
        # No stated value: one fixed choice among the day's purchases and sales, the highest
        # price, never an average and never dependent on import order.
        price = max(trades)
    return PricePoint(
        instrument_id=instrument_id,
        as_of=day,
        source="custom",
        price=price,
        prev_close=None,
        currency="INR",
    )


def _custom_transfer_sources(
    ledger: Ledger, instrument_id: int
) -> list[tuple[LedgerEvent, LedgerEvent]]:
    """Unique incoming/outgoing custom transfer pairs (own moves and gifts) for price inheritance."""
    key = ("custom_transfer_sources", instrument_id)
    cached = ledger.memo.get(key)
    if cached is not None:
        return cached
    ins: list[LedgerEvent] = []
    outs: list[LedgerEvent] = []
    for ev in ledger.events:
        if ev.instrument_id != instrument_id or ev.event_type not in ("TRANSFER_IN", "TRANSFER_OUT"):
            continue
        if abs(ev.quantity) <= ZERO:
            continue
        acc = ledger.accounts.get(ev.account_id)
        if acc is None or acc.status == "superseded" or acc.superseded_by is not None:
            continue
        (outs if ev.event_type == "TRANSFER_OUT" else ins).append(ev)

    def out_day(ev: LedgerEvent) -> date:
        return ev.printed_date or ev.trade_date

    out_candidates: dict[int, list[LedgerEvent]] = {}
    in_candidates: dict[int, list[LedgerEvent]] = {}
    for in_ev in ins:
        in_d = out_day(in_ev)
        matches = [
            out_ev
            for out_ev in outs
            if out_ev.account_id != in_ev.account_id
            and abs(out_ev.quantity) == abs(in_ev.quantity)
            and 0 <= (in_d - out_day(out_ev)).days <= 3
        ]
        if matches:
            in_candidates[in_ev.id] = matches
    for out_ev in outs:
        out_d = out_day(out_ev)
        matches = [
            in_ev
            for in_ev in ins
            if in_ev.account_id != out_ev.account_id
            and abs(in_ev.quantity) == abs(out_ev.quantity)
            and 0 <= (out_day(in_ev) - out_d).days <= 3
        ]
        if matches:
            out_candidates[out_ev.id] = matches
    pairs: list[tuple[LedgerEvent, LedgerEvent]] = []
    for in_ev in ins:
        candidates = in_candidates.get(in_ev.id, [])
        if len(candidates) != 1:
            continue
        out_ev = candidates[0]
        if out_candidates.get(out_ev.id) != [in_ev]:
            continue
        pairs.append((in_ev, out_ev))
    pairs.sort(key=lambda pair: (out_day(pair[0]), pair[0].id, pair[1].id))
    ledger.memo[key] = pairs
    return pairs


def _custom_price_series(
    ledger: Ledger,
    instrument_id: int,
    account_id: int | None = None,
    pan: str | None = None,
) -> list[PricePoint]:
    """Custom price points for one holding scope.

    A custom asset without an ISIN is priced per account holding. One with an ISIN shares its
    price across the accounts of one person, never across people.
    """
    inst = ledger.instruments.get(instrument_id)
    if inst is None or inst.kind != "custom":
        return []
    by_isin = bool(inst.isin)
    if not by_isin:
        if account_id is None:
            return []
        scope_key: object = ("account", int(account_id))
    else:
        if pan is None and account_id is not None:
            acc = ledger.accounts.get(account_id)
            pan = acc.owner_pan if acc is not None else None
        if pan is None:
            return []
        scope_key = ("pan", pan)
    memo_key = ("custom_price_series", instrument_id, scope_key)
    cached = ledger.memo.get(memo_key)
    if cached is not None:
        return cached
    candidates = _custom_candidates(ledger, instrument_id)

    # Every account's own day entries, merged per scope (per account without an ISIN, per
    # person with one) before choosing each day's stated value or trade price.
    scope_accounts: dict[object, list[int]] = defaultdict(list)
    for aid in candidates:
        acc = ledger.accounts.get(aid)
        owner = acc.owner_pan if acc is not None else None
        if by_isin:
            if owner is None:
                continue
            key_scope: object = ("pan", owner)
        else:
            key_scope = ("account", aid)
        scope_accounts[key_scope].append(aid)
    stored_series = (
        list(ledger.prices_by_inst.get(instrument_id) or []) if by_isin else []
    )
    stored_by_day: dict[date, PricePoint] = {}
    for pt in stored_series:
        stored_by_day[pt.as_of] = pt
    own: dict[object, list[PricePoint]] = {}
    for key_scope, aids in scope_accounts.items():
        merged: dict[date, dict[str, list]] = defaultdict(
            lambda: {"stated": [], "trade": []}
        )
        for aid in aids:
            for day, entry in candidates.get(aid, {}).items():
                merged[day]["stated"].extend(entry["stated"])
                merged[day]["trade"].extend(entry["trade"])
        pts = [
            point
            for day in sorted(merged)
            if (point := _resolve_custom_day(instrument_id, day, merged[day])) is not None
        ]
        if pts:
            own[key_scope] = pts

    inherited: dict[object, list[PricePoint]] = defaultdict(list)
    pairs = _custom_transfer_sources(ledger, instrument_id)
    if pairs:
        def scope_for_account(aid: int) -> object | None:
            if not by_isin:
                return ("account", aid)
            acc = ledger.accounts.get(aid)
            return ("pan", acc.owner_pan) if acc is not None and acc.owner_pan else None

        for _ in range(len(pairs) + 2):
            changed = False
            for in_ev, out_ev in pairs:
                rec = scope_for_account(in_ev.account_id)
                src = scope_for_account(out_ev.account_id)
                if rec is None or src is None or own.get(rec):
                    continue  # the receiver has a price of its own and keeps it
                src_points = own.get(src) or inherited.get(src) or []
                if not src_points:
                    continue
                transfer_day = in_ev.printed_date or in_ev.trade_date
                dates = [p.as_of for p in src_points]
                idx = bisect_right(dates, transfer_day) - 1
                if idx < 0:
                    continue
                pt = src_points[idx]
                current = inherited[rec]
                if not any(p.as_of == pt.as_of and p.price == pt.price for p in current):
                    current.append(pt)
                    current.sort(key=lambda p: p.as_of)
                    changed = True
            if not changed:
                break
    series = own.get(scope_key) or inherited.get(scope_key) or []
    if by_isin and stored_by_day:
        # A stored instrument price (main's manual/feed price for a custom ISIN) shares the
        # instrument across its accounts; a stated event on the same day wins over it.
        existing_days = {p.as_of for p in series}
        additions = [
            PricePoint(
                instrument_id=instrument_id,
                as_of=pt.as_of,
                source=pt.source,
                price=pt.price,
                prev_close=pt.prev_close,
                currency=pt.currency,
            )
            for day, pt in sorted(stored_by_day.items())
            if day not in existing_days
        ]
        if additions:
            series = sorted([*series, *additions], key=lambda p: p.as_of)
        if not series:
            series = [
                PricePoint(
                    instrument_id=instrument_id,
                    as_of=pt.as_of,
                    source=pt.source,
                    price=pt.price,
                    prev_close=pt.prev_close,
                    currency=pt.currency,
                )
                for pt in sorted(stored_by_day.values(), key=lambda p: p.as_of)
            ]
    ledger.memo[memo_key] = series
    return series


def _custom_price_on(
    ledger: Ledger,
    instrument_id: int,
    target: date,
    account_id: int | None,
    *,
    pan: str | None = None,
    after: bool = False,
) -> PricePoint | None:
    series = _custom_price_series(ledger, instrument_id, account_id, pan=pan)
    if not series:
        return None
    dates = [p.as_of for p in series]
    if after:
        idx = bisect_right(dates, target)
        return series[idx] if idx < len(series) else None
    idx = bisect_right(dates, target) - 1
    if idx < 0:
        return None
    return _per_unit_on(ledger, series[idx], target)


def latest_price(
    ledger: Ledger,
    instrument_id: int,
    on_date: date | None = None,
    *,
    max_step_back_days: int | None = 30,
    pan: str | None = None,
    account_id: int | None = None,
) -> PricePoint | None:
    """Deterministic step-back price lookup. Returns None if no price within window (None = any age).

    A price from before a split, consolidation or bonus is given per unit as they are on the date asked for.
    A custom asset's price comes from its own rows: a custom asset without an ISIN is per account
    holding (pass `account_id`), one with an ISIN is per person (pass `pan` or `account_id`). Its
    price is used however old it is and its date is shown with it.
    """
    target = on_date or ledger.as_of
    inst = ledger.instruments.get(instrument_id)
    if inst is not None and inst.kind == "custom":
        return _custom_price_on(ledger, instrument_id, target, account_id, pan=pan)
    stored_pt: PricePoint | None = None
    series = ledger.prices_by_inst.get(instrument_id)
    if series:
        dates = _price_dates(ledger, instrument_id, series)
        idx = bisect_right(dates, target) - 1
        if idx >= 0:
            pt = series[idx]
            if (
                max_step_back_days is None
                or target - pt.as_of <= timedelta(days=max_step_back_days)
            ):
                stored_pt = _per_unit_on(ledger, pt, target)
    statement_pt: PricePoint | None = None
    found_stmt = _statement_price_on(ledger, instrument_id, target)
    if found_stmt is not None and (
        max_step_back_days is None
        or target - found_stmt.as_of <= timedelta(days=max_step_back_days)
    ):
        statement_pt = _per_unit_on(ledger, found_stmt, target)
    if statement_pt is not None and (
        stored_pt is None or statement_pt.as_of > stored_pt.as_of
    ):
        return statement_pt
    return stored_pt


def per_unit_factor(ledger: Ledger, instrument_id: int, start: date, target: date) -> Decimal:
    """Turns a price per unit on `start` into one per unit on `target`, after splits and bonuses.

    A number of units goes the other way: divide it by this. A demerger leaves the price as it is:
    how the value was divided isn't in the price.
    """
    factor = ONE
    for ca in ledger.corporate_actions.get(instrument_id, []):
        if ca.ex_date <= start or ca.ex_date > target or ca.ratio_den <= ZERO:
            continue
        if ca.action_kind == "SPLIT" and ca.ratio_num > ZERO:
            factor = factor * ca.ratio_den / ca.ratio_num
        elif ca.action_kind == "BONUS" and ca.ratio_den + ca.ratio_num > ZERO:
            factor = factor * ca.ratio_den / (ca.ratio_den + ca.ratio_num)
    return factor


def _per_unit_on(ledger: Ledger, pt: PricePoint, target: date) -> PricePoint:
    factor = per_unit_factor(ledger, pt.instrument_id, pt.as_of, target)
    if factor == ONE:
        return pt
    return replace(
        pt,
        price=pt.price * factor,
        prev_close=pt.prev_close * factor if pt.prev_close is not None else None,
    )


def _statement_price_points(ledger: Ledger, instrument_id: int) -> list[PricePoint]:
    """Prices of a bond in a statement when the app keeps the bond as a share (issue #174).

    Only the statement's bond section stores them. SGBs, ETFs and funds have their own prices.
    """
    key = ("statement_price_points", instrument_id)
    cached = ledger.memo.get(key)
    if cached is not None:
        return cached
    inst = ledger.instruments.get(instrument_id)
    if inst is None or inst.kind != "equity":
        ledger.memo[key] = []
        return []
    by_day: dict[date, PricePoint] = {}
    for ev in ledger.events:
        if ev.instrument_id != instrument_id:
            continue
        acc = ledger.accounts.get(ev.account_id)
        if acc is None or acc.status == "superseded":
            continue
        detail = ev.detail if isinstance(ev.detail, dict) else {}
        raw_value = detail.get("statement_value")
        raw_price = detail.get("statement_price")
        if raw_value in (None, "") and raw_price in (None, ""):
            continue
        q = abs(ev.statement_units) if ev.statement_units is not None else abs(ev.quantity)
        price: Decimal | None = None
        if raw_value not in (None, ""):
            try:
                value = validated_detail_number("statement_value", raw_value)
            except ValueError:
                value = None
            if value is not None and q > ZERO:
                price = value / q
        if price is None and raw_price not in (None, ""):
            try:
                stated = validated_detail_number("statement_price", raw_price)
            except ValueError:
                stated = None
            if stated is not None:
                price = stated
        if price is not None and price >= ZERO:
            by_day[ev.trade_date] = PricePoint(
                instrument_id=instrument_id,
                as_of=ev.trade_date,
                source="statement",
                price=price,
                prev_close=None,
                currency="INR",
            )
    points = [by_day[d] for d in sorted(by_day)]
    ledger.memo[key] = points
    return points


def _statement_price_on(ledger: Ledger, instrument_id: int, target: date) -> PricePoint | None:
    points = _statement_price_points(ledger, instrument_id)
    dates = [p.as_of for p in points]
    idx = bisect_right(dates, target) - 1
    return points[idx] if idx >= 0 else None


def _statement_price_after(ledger: Ledger, instrument_id: int, target: date) -> PricePoint | None:
    points = _statement_price_points(ledger, instrument_id)
    dates = [p.as_of for p in points]
    idx = bisect_right(dates, target)
    return points[idx] if idx < len(points) else None


def _trade_price_pairs(
    ledger: Ledger, instrument_id: int, pan: str | None
) -> list[tuple[date, Decimal]]:
    key = ("trade_price_series", instrument_id, pan)
    pairs = ledger.memo.get(key)
    if pairs is None:
        totals: dict[date, tuple[Decimal, Decimal]] = {}
        for ev in ledger.events:
            if (
                ev.instrument_id != instrument_id
                or ev.event_type not in MARKET_PRICE_EVENTS
                or ev.price <= ZERO
            ):
                continue
            acc = ledger.accounts.get(ev.account_id)
            if acc is None or acc.status == "superseded":
                continue
            if pan and acc.owner_pan != pan:
                continue
            weight = abs(ev.quantity)
            if weight <= ZERO:
                continue
            prev = totals.get(ev.trade_date)
            if prev is None:
                totals[ev.trade_date] = (ev.price * weight, weight)
            else:
                totals[ev.trade_date] = (
                    prev[0] + ev.price * weight,
                    prev[1] + weight,
                )
        by_day = {d: amount / weight for d, (amount, weight) in totals.items()}
        pairs = sorted(by_day.items())
        ledger.memo[key] = pairs
    return pairs


def _trade_price_on(
    ledger: Ledger, instrument_id: int, target: date, pan: str | None
) -> tuple[date, Decimal] | None:
    """Latest trade price on or before target, from live accounts in scope.

    Several trade prices on one date are averaged weighted by units, so the chosen price comes
    from the trades themselves and not from import or event-id order (issue #79, from #110).
    """
    pairs = _trade_price_pairs(ledger, instrument_id, pan)
    days = [p[0] for p in pairs]
    idx = bisect_right(days, target) - 1
    return pairs[idx] if idx >= 0 else None


def _trade_price_after(
    ledger: Ledger, instrument_id: int, target: date, pan: str | None
) -> tuple[date, Decimal] | None:
    """Earliest trade price strictly after target, from live accounts in scope."""
    pairs = _trade_price_pairs(ledger, instrument_id, pan)
    days = [p[0] for p in pairs]
    idx = bisect_right(days, target)
    return pairs[idx] if idx < len(pairs) else None


def price_on(
    ledger: Ledger,
    instrument_id: int,
    on_date: date,
    *,
    pan: str | None = None,
    account_id: int | None = None,
) -> PricePoint | None:
    """One price for a past date (TWR and the wealth chart).

    The newest stored or trade price on or before `on_date`, however old; a stored price wins on
    the same date. Split/consolidation and bonus ex-dates after the price's date and on or before
    `on_date` adjust the per-unit price. A demerger in between keeps main's behaviour (a trade
    price across it is not used; a stored price is left unadjusted). None only when there is no
    price at all on or before the date.
    """
    target = on_date
    inst = ledger.instruments.get(instrument_id)
    if inst is not None and inst.kind == "custom":
        return _custom_price_on(ledger, instrument_id, target, account_id, pan=pan)
    series = ledger.prices_by_inst.get(instrument_id) or []
    stored: PricePoint | None = None
    if series:
        dates = _price_dates(ledger, instrument_id, series)
        idx = bisect_right(dates, target) - 1
        if idx >= 0:
            stored = series[idx]
    trade = _trade_price_on(ledger, instrument_id, target, pan)
    statement = _statement_price_on(ledger, instrument_id, target)
    candidates: list[tuple[date, int, PricePoint, bool]] = []
    if stored is not None:
        candidates.append((stored.as_of, 3, stored, False))
    if statement is not None:
        candidates.append((statement.as_of, 2, statement, False))
    if trade is not None:
        candidates.append(
            (
                trade[0],
                1,
                PricePoint(
                    instrument_id=instrument_id,
                    as_of=trade[0],
                    source="trade",
                    price=trade[1],
                    prev_close=None,
                    currency="INR",
                ),
                True,
            )
        )
    if not candidates:
        return None
    _day, _rank, chosen, is_trade = max(candidates, key=lambda item: (item[0], item[1]))
    if is_trade and any(
        ca.action_kind == "DEMERGER" and chosen.as_of < ca.ex_date <= target
        for ca in ledger.corporate_actions.get(instrument_id, [])
    ):
        return None
    return _per_unit_on(ledger, chosen, target)


def price_after(
    ledger: Ledger,
    instrument_id: int,
    on_date: date,
    *,
    pan: str | None = None,
    account_id: int | None = None,
) -> PricePoint | None:
    """Earliest stored or trade price strictly after `on_date`, for arrivals with no day price."""
    inst = ledger.instruments.get(instrument_id)
    if inst is not None and inst.kind == "custom":
        return _custom_price_on(
            ledger, instrument_id, on_date, account_id, pan=pan, after=True
        )
    series = ledger.prices_by_inst.get(instrument_id) or []
    stored: PricePoint | None = None
    if series:
        dates = _price_dates(ledger, instrument_id, series)
        idx = bisect_right(dates, on_date)
        if idx < len(dates):
            stored = series[idx]
    trade = _trade_price_after(ledger, instrument_id, on_date, pan)
    statement = _statement_price_after(ledger, instrument_id, on_date)
    candidates: list[tuple[date, int, PricePoint]] = []
    if stored is not None:
        candidates.append((stored.as_of, 3, stored))
    if statement is not None:
        candidates.append((statement.as_of, 2, statement))
    if trade is not None:
        candidates.append(
            (
                trade[0],
                1,
                PricePoint(
                    instrument_id=instrument_id,
                    as_of=trade[0],
                    source="trade",
                    price=trade[1],
                    prev_close=None,
                    currency="INR",
                ),
            )
        )
    if not candidates:
        return None
    _day, _rank, chosen = min(candidates, key=lambda item: (item[0], -item[1]))
    return chosen


def previous_distinct_price(
    ledger: Ledger, instrument_id: int, latest: PricePoint
) -> PricePoint | None:
    """Latest stored price on a strictly earlier date than `latest`, for a previous-day value.

    Multiple rows on the latest date (for example two NAV sources) are all skipped, and the last
    row of the latest earlier date is used, matching `latest_price`'s source ordering. The earlier
    date must also be within `DAY_CHANGE_MAX_PREVIOUS_DAYS` calendar days of `latest`; otherwise
    there is no day change.
    """
    series = ledger.prices_by_inst.get(instrument_id)
    if not series:
        return None
    dates = _price_dates(ledger, instrument_id, series)
    pos = bisect_left(dates, latest.as_of)
    if pos <= 0:
        return None
    prev = series[pos - 1]
    if (latest.as_of - prev.as_of).days > DAY_CHANGE_MAX_PREVIOUS_DAYS:
        return None
    return _per_unit_on(ledger, prev, ledger.as_of)


@dataclass(frozen=True, slots=True)
class ClassDecision:
    """A fund's tax class on a date and who decided it: user | amfi | guess | kind."""

    basis: str  # equity_oriented | specified_mf | other
    source: str

    @property
    def guessed(self) -> bool:
        return self.source == SOURCE_GUESS


def automatic_fund_class(ledger: Ledger, instrument_id: int) -> FundClass:
    """The class worked out from the instrument alone, ignoring any choice the user stored."""
    key = ("auto_class", instrument_id)
    found = ledger.memo.get(key)
    if found is None:
        inst = ledger.instruments[instrument_id]
        # The NAV sync stores AMFI's official scheme name in metadata, keeping the displayed name
        # the importer gave it. Mixed-category headings read that official name.
        official = inst.metadata.get("amfi_name") if isinstance(inst.metadata, dict) else None
        name = official.strip() if isinstance(official, str) and official.strip() else inst.name
        found = automatic_class(
            kind=inst.effective_kind,
            name=name,
            category=inst.category,
            sub_category=inst.sub_category,
            ticker=inst.ticker,
            isin=inst.isin,
        )
        ledger.memo[key] = found
    return found


def scheme_class_on(ledger: Ledger, instrument_id: int, on_date: date) -> ClassDecision:
    """The tax class of an instrument for a sale (or valuation) on `on_date`, and who decided it.

    A class the user set wins. Otherwise it is worked out from the instrument (AMFI category and
    name) by `chavanni.core.tax.fund_class`, which is the only place that decides.
    See docs/tax-rules.md#equity-oriented-fund and docs/tax-rules.md#section-50aa-specified-mutual-fund.
    """
    for row in reversed(ledger.scheme_classes.get(instrument_id, ())):
        if row.effective_from <= on_date and (row.effective_to is None or on_date <= row.effective_to):
            return ClassDecision(row.basis, SOURCE_USER)
    auto = automatic_fund_class(ledger, instrument_id)
    return ClassDecision(auto.basis_on(on_date), auto.source_on(on_date))


def scheme_basis_on(ledger: Ledger, instrument_id: int, on_date: date) -> str:
    """The tax class ('equity_oriented', 'specified_mf', 'other') on a date; see `scheme_class_on`."""
    return scheme_class_on(ledger, instrument_id, on_date).basis


def open_lot_tax_context(
    ledger: Ledger,
    lot: OpenLot,
    *,
    price: Decimal | None = None,
    on_date: date | None = None,
    scheme_basis: str | None = None,
) -> tuple[object | None, str | None, ClassDecision]:
    """One place for an open lot's term decision, scheme class and "not verified" note.

    Used by Holdings, Lots, MCP, tax harvesting and the data-quality model so a lot's tax reading
    and quality reason are the same everywhere (#17, #68, #21).
    """
    from chavanni.core.tax.fund_class import GUESSED_NOTE
    from chavanni.core.tax.rules import (
        guessed_term_unknown_note,
        open_lot_term,
        split_term_unknown_note,
    )

    day = on_date or ledger.as_of
    cls = scheme_class_on(ledger, lot.instrument_id, day)
    basis = scheme_basis if scheme_basis is not None else cls.basis
    inst = ledger.instruments[lot.instrument_id]
    if requires_manual_tax(inst.kind, inst.isin):
        # The app has no tax rule for custom assets or bonds; no term or rate is shown for them.
        return None, None, cls
    mv = lot.remaining_units * price if price is not None else None
    cost = lot.cost_with_fees if lot.cost_known else None
    decision = (
        open_lot_term(
            kind=inst.effective_kind,
            scheme_basis=basis,
            acq_date=lot.acq_date,
            on_date=day,
            split_date=lot.split_date,
            market_value=mv,
            cost=cost,
            guessed=cls.guessed,
            in_demat=(
                ledger.accounts.get(lot.account_id).kind in ("demat", "broker")
                if ledger.accounts.get(lot.account_id) is not None
                else None
            ),
        )
        if lot.acquired_known
        else None
    )
    if decision is not None:
        not_verified = decision.not_verified_note
        if not_verified is None and cls.guessed:
            not_verified = GUESSED_NOTE
    elif lot.split_date is not None and lot.acquired_known:
        not_verified = split_term_unknown_note(lot.split_date)
    elif cls.guessed and lot.acquired_known:
        not_verified = guessed_term_unknown_note()
    else:
        not_verified = None
    return decision, not_verified, cls


CHARGE_UNKNOWN_NOTE = (
    "A charge cancelled units whose cost was unknown, so the cost of these units is unknown too."
)


# An instrument whose open units sum to no more than this is treated as sold out (dust left by
# fractional redemptions). Holdings and the unmatched-sales read model share this one rule.
HELD_UNITS_MIN = Decimal("0.0001")


def has_scope_events(
    ledger: Ledger, *, pan: str | None = None, bucket: str | None = None
) -> bool:
    """Whether there is any live ledger event in this PAN and bucket scope (not just holdings)."""
    for ev in ledger.events:
        if ev.trade_date > ledger.as_of:
            continue
        acc = ledger.accounts.get(ev.account_id)
        if acc is None or acc.status == "superseded" or acc.superseded_by is not None:
            continue
        if pan and acc.owner_pan != pan:
            continue
        inst = ledger.instruments.get(ev.instrument_id)
        if inst is None or not inst.matches_bucket(bucket):
            continue
        return True
    return False


def held_instrument_ids(rep: ReplayResult, *, pan: str | None = None) -> set[int]:
    """Instruments that `compute_holdings` lists as open positions for this PAN scope."""
    units_by_inst: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for lot in rep.open_lots:
        if pan and lot.owner_pan != pan:
            continue
        if lot.remaining_units <= ZERO:
            continue
        units_by_inst[lot.instrument_id] += lot.remaining_units
    held = {inst_id for inst_id, units in units_by_inst.items() if units > HELD_UNITS_MIN}
    for (_account_id, inst_id), state in rep.cash_balances.items():
        if pan and state.owner_pan != pan:
            continue
        if state.balance > ZERO:
            held.add(inst_id)
    return held


def compute_unmatched_sales(
    ledger: Ledger,
    replay: ReplayResult | None = None,
    *,
    pan: str | None = None,
    bucket: str | None = None,
) -> list[UnmatchedSale]:
    """Every unmatched disposal/sale in scope, including sold-out instruments (issue #15).

    Built from the same replay result as holdings; no second FIFO pass runs. `still_held`
    reports whether an open position for the instrument remains in this PAN/bucket scope.
    """
    rep = replay or replay_lots(ledger)
    open_inst_ids = held_instrument_ids(rep, pan=pan)

    rows: list[UnmatchedSale] = []
    for ud in rep.unmatched_disposals:
        acc = ledger.accounts.get(ud.account_id)
        if acc is None or (pan and acc.owner_pan != pan):
            continue
        if acc.status == "superseded" or acc.superseded_by is not None:
            continue
        inst = ledger.instruments.get(ud.instrument_id)
        if inst is None or not inst.matches_bucket(bucket):
            continue
        rows.append(
            UnmatchedSale(
                event_id=ud.event_id,
                instrument_id=ud.instrument_id,
                instrument_name=inst.name,
                instrument_isin=inst.isin,
                instrument_kind=inst.effective_kind,
                instrument_bucket=inst.bucket,
                account_id=acc.id,
                account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                sell_date=ud.date,
                units=ud.units,
                event_type=ud.event_type,
                cause=UNMATCHED_SALE_NOTE,
                still_held=ud.instrument_id in open_inst_ids,
            )
        )
    rows.sort(key=lambda s: (s.sell_date, s.event_id, s.instrument_id, s.account_id))
    return rows


def compute_holdings(
    ledger: Ledger,
    replay: ReplayResult | None = None,
    *,
    pan: str | None = None,
    bucket: str | None = None,
) -> list[HoldingSummary]:
    """Aggregate open lots and cash balances into per-instrument holdings."""
    from chavanni.core.analytics.returns import XirrResult, returns_left_out, xirr_for_instrument

    rep = replay or replay_lots(ledger)
    lots_by_inst: dict[int, list[OpenLot]] = defaultdict(list)
    for lot in rep.open_lots:
        if pan and lot.owner_pan != pan:
            continue
        if lot.remaining_units <= ZERO:
            continue
        lots_by_inst[lot.instrument_id].append(lot)

    unmatched_by_inst: dict[int, list[UnmatchedSale]] = defaultdict(list)
    for sale in compute_unmatched_sales(ledger, rep, pan=pan, bucket=bucket):
        unmatched_by_inst[sale.instrument_id].append(sale)

    cash_by_inst: dict[int, list[CashBalanceState]] = defaultdict(list)
    for (_, inst_id), state in rep.cash_balances.items():
        if pan and state.owner_pan != pan:
            continue
        if state.balance <= ZERO:
            continue
        cash_by_inst[inst_id].append(state)

    # Shares entitled at an ex-date but not yet credited are valued from the ex-date on (issue #25)
    # while staying out of lots, units and tax. Group them here in one place.
    pending_by_inst: dict[int, list[BonusEffect]] = defaultdict(list)
    for effect in due_bonuses(ledger, rep, pan):
        pending_by_inst[effect.instrument_id].append(effect)

    inst_ids = sorted(
        set(lots_by_inst.keys()) | set(cash_by_inst.keys()) | set(pending_by_inst.keys())
    )
    results: list[HoldingSummary] = []

    for inst_id in inst_ids:
        inst = ledger.instruments[inst_id]
        if not inst.matches_bucket(bucket):
            continue

        pending_effects = pending_by_inst.get(inst_id, [])
        pending_units = pending_bonus_units(pending_effects)
        pending_due_on = min((e.credited_on for e in pending_effects), default=None)
        pending_note = pending_bonus_summary(
            pending_effects,
            whole_units=inst.effective_kind in BONUS_WHOLE_UNIT_KINDS,
        ) if pending_units > ZERO else None

        own_left = returns_left_out(
            ledger, rep, pan=pan, bucket=bucket, instrument_id=inst_id
        ).reasons.get(inst_id, ())
        if inst_id in cash_by_inst:
            states = cash_by_inst[inst_id]
            total_val = sum((s.balance for s in states), ZERO)
            cost_known = all(s.invested_known for s in states)
            cost: Decimal | None = (
                sum((s.invested for s in states), ZERO) if cost_known else None
            )
            gain = (total_val - cost) if cost is not None else None
            gain_pct = (
                (gain / cost * HUNDRED)
                if gain is not None and cost is not None and cost > ZERO
                else None
            )
            xirr_res = (
                XirrResult(rate_pct=None, annualised=True)
                if own_left
                else xirr_for_instrument(ledger, inst_id, pan=pan, current_value=total_val)
            )
            results.append(
                HoldingSummary(
                    instrument_id=inst_id,
                    isin=inst.isin,
                    amfi_code=inst.amfi_code,
                    ticker=inst.ticker,
                    name=inst.name,
                    kind=inst.effective_kind,
                    bucket=inst.bucket,
                    amc=inst.amc,
                    category=inst.category,
                    sub_category=inst.sub_category,
                    plan_type=inst.plan_type,
                    sector=inst.sector,
                    market_cap=inst.market_cap,
                    ter=inst.ter,
                    units=ONE,
                    avg_cost=cost,
                    cost_basis=cost,
                    tax_cost_basis=cost,
                    latest_price=total_val,
                    price_date=ledger.as_of,
                    price_source="ledger",
                    prev_close=None,
                    market_value=total_val,
                    day_change=None,
                    day_change_pct=None,
                    unrealized_gain=gain,
                    unrealized_gain_pct=gain_pct,
                    xirr_pct=xirr_res.rate_pct,
                    xirr_annualised=xirr_res.annualised,
                    account_ids=tuple(sorted({s.account_id for s in states})),
                    owner_pans=tuple(sorted({s.owner_pan for s in states if s.owner_pan})),
                    scheme_basis="other",
                    scheme_basis_source=SOURCE_KIND,
                    cost_known=cost_known,
                    acquired_known=True,
                    quality_note=_join_notes(
                        UNMATCHED_SALE_NOTE if unmatched_by_inst.get(inst_id) else None,
                        (
                            (
                                (
                                    "This stated value has no purchase cost behind it, so invested and gain are unknown. Enter the purchase cost or correct the stated value."
                                    if inst.kind == "custom"
                                    else "A stated balance does not match the rows, so invested and gain are unknown. Enter the missing interest or correct the stated balance."
                                )
                                if any(s.valuation_mismatch for s in states)
                                else (
                                    "A withdrawal is more than the value on its date, so invested and gain are unknown. Correct the withdrawal or the value."
                                    if inst.kind == "custom"
                                    else "A withdrawal is more than the balance on its date, so invested and gain are unknown. Enter the missing interest or correct the balance."
                                )
                            )
                            if not cost_known
                            else None
                        ),
                        *(s.valuation_note for s in states if s.valuation_note),
                    ),
                    unmatched_sales=tuple(unmatched_by_inst.get(inst_id, ())),
                    pending_bonus_units=pending_units,
                    pending_bonus_due_on=pending_due_on,
                    pending_bonus_note=pending_note,
                    xirr_left_out_reasons=own_left,
                )
            )
            continue

        inst_lots = lots_by_inst[inst_id]
        units = sum((lot.remaining_units for lot in inst_lots), ZERO)
        unmatched = tuple(unmatched_by_inst.get(inst_id, ()))
        if units <= HELD_UNITS_MIN and pending_units <= ZERO:
            continue
        # A holding's cost is only known when every open lot's cost (and every pending bonus
        # effect that could carry an unknown ignored loss) is known; never total a guess.
        unknown_cost_lots = [lot for lot in inst_lots if not lot.cost_known]
        pending_unknown = [e for e in pending_effects if e.bonus_stripping_cost_unknown]
        cost_known = not unknown_cost_lots and not pending_unknown
        acquired_known = all(lot.acquired_known for lot in inst_lots)
        quality_note = _join_notes(
            *list(
                dict.fromkeys(
                    n
                    for n in (
                        [
                            lot.quality_note
                            for lot in inst_lots
                            if lot.quality_note
                            and not (lot.cost_known and lot.acquired_known)
                        ]
                        + [
                            e.bonus_stripping_note
                            for e in pending_unknown
                            if e.bonus_stripping_note
                        ]
                        + [lot.fraction_note for lot in inst_lots if lot.fraction_note]
                        + [
                            note
                            for _broker_id, note in folio_broker_overlaps(
                                ledger, rep, inst_id
                            )
                        ]
                    )
                    if n
                )
            )
        )
        if unmatched and quality_note is None:
            quality_note = UNMATCHED_SALE_NOTE
        cost_basis: Decimal | None = (
            sum((lot.paid_cost_with_fees for lot in inst_lots), ZERO) if cost_known else None
        )
        pending_adjustment = sum(
            (e.bonus_stripping_adjustment for e in pending_effects), ZERO
        )
        bonus_adjustment = (
            sum((lot.bonus_stripping_adjustment for lot in inst_lots), ZERO)
            + pending_adjustment
        )
        tax_cost_basis: Decimal | None = (
            sum((lot.cost_with_fees for lot in inst_lots), ZERO) + pending_adjustment
            if cost_known
            else None
        )
        valued_units = units + pending_units
        tax_cost_units = valued_units if valued_units > ZERO else units
        paid_avg_cost = cost_basis / units if cost_basis is not None and units > ZERO else None
        avg_cost = (
            tax_cost_basis / tax_cost_units
            if tax_cost_basis is not None and tax_cost_units > ZERO
            else None
        )
        link_lots = [lot for lot in inst_lots if getattr(lot, "link_note", None)]
        link_note = link_lots[0].link_note if link_lots else None
        link_account_id = (
            getattr(link_lots[0], "link_account_id", None) if link_lots else None
        )
        bonus_note = _join_notes(
            *list(
                dict.fromkeys(
                    n
                    for n in (
                        [
                            lot.bonus_stripping_note
                            for lot in inst_lots
                            if lot.bonus_stripping_note
                        ]
                        + [
                            e.bonus_stripping_note
                            for e in pending_effects
                            if e.bonus_stripping_note
                        ]
                    )
                    if n
                )
            )
        )

        basis_now = scheme_class_on(ledger, inst_id, ledger.as_of)
        display_pt: PricePoint | None = None
        price_display_date: date | None = None
        price_display_source: str | None = None
        market_val: Decimal | None
        if inst.kind == "custom":
            # Price every holding in its own scope: per account without an ISIN, per person with
            # one. A family value is the sum of those holdings' values and never one person's
            # price applied to another person's units.
            scopes: dict[tuple[str, object], list[object]] = defaultdict(list)
            for lot in inst_lots:
                aid = lot.account_id
                acc = ledger.accounts.get(aid)
                if inst.isin:
                    owner = lot.owner_pan or (acc.owner_pan if acc is not None else None)
                    skey: tuple[str, object] = ("pan", owner or f"account:{aid}")
                else:
                    skey = ("account", aid)
                scopes[skey].append((lot.remaining_units, aid, owner if inst.isin else None))
            for e in pending_effects:
                aid = e.account_id
                acc = ledger.accounts.get(aid)
                if inst.isin:
                    owner = acc.owner_pan if acc is not None else None
                    skey = ("pan", owner or f"account:{aid}")
                else:
                    skey = ("account", aid)
                scopes[skey].append((e.credited_units, aid, owner if inst.isin else None))
            scope_pts: list[PricePoint] = []
            total_market: Decimal | None = ZERO
            for (_skind, _sval), entries in scopes.items():
                scope_units = sum((u for u, _aid, _owner in entries), ZERO)
                if scope_units <= ZERO:
                    continue
                first_aid = entries[0][1]
                first_pan = entries[0][2]
                pt_scope = latest_price(
                    ledger,
                    inst_id,
                    ledger.as_of,
                    max_step_back_days=None,
                    pan=first_pan,
                    account_id=first_aid,
                )
                if pt_scope is None:
                    total_market = None
                    break
                scope_pts.append(pt_scope)
                total_market += scope_units * pt_scope.price
            market_val = total_market
            if scope_pts:
                oldest_pt = min(scope_pts, key=lambda p: p.as_of)
                price_display_date = oldest_pt.as_of
                price_display_source = oldest_pt.source
            if scope_pts and all(
                p.as_of == scope_pts[0].as_of and p.price == scope_pts[0].price
                for p in scope_pts
            ):
                display_pt = scope_pts[0]
            else:
                display_pt = None
        else:
            display_pt = latest_price(
                ledger, inst_id, ledger.as_of, max_step_back_days=None, pan=pan
            )
            market_val = (
                valued_units * display_pt.price if display_pt is not None else None
            )
            price_display_date = display_pt.as_of if display_pt is not None else None
            price_display_source = display_pt.source if display_pt is not None else None
        price_val = display_pt.price if display_pt is not None else None
        day_chg: Decimal | None = None
        day_chg_pct: Decimal | None = None
        prev_price: Decimal | None = None
        if display_pt is not None:
            # AMFI NAVs carry no previous close: a fund's previous price is its last stored NAV on
            # a different date within DAY_CHANGE_MAX_PREVIOUS_DAYS. Stocks/ETFs use only the feed's
            # previous close; without it there is no day change (an older stored price could be
            # from before a split or bonus, or a hand-entered/statement price).
            is_fund = inst.effective_kind == "mutual_fund" or display_pt.source == "amfi_nav"
            if is_fund:
                prev_pt = previous_distinct_price(ledger, inst_id, display_pt)
                if prev_pt is not None and prev_pt.price > ZERO:
                    prev_price = prev_pt.price
            elif display_pt.prev_close is not None and display_pt.prev_close > ZERO:
                prev_price = display_pt.prev_close
            if prev_price is not None:
                day_chg = (display_pt.price - prev_price) * valued_units
                day_chg_pct = (display_pt.price - prev_price) / prev_price * HUNDRED

        unrealized = (
            (market_val - tax_cost_basis)
            if market_val is not None and tax_cost_basis is not None
            else None
        )
        unrealized_pct = (
            (unrealized / tax_cost_basis * HUNDRED)
            if unrealized is not None
            and tax_cost_basis is not None
            and tax_cost_basis > ZERO
            else None
        )
        paid_unrealized = (
            (market_val - cost_basis)
            if market_val is not None and cost_basis is not None
            else None
        )
        paid_unrealized_pct = (
            (paid_unrealized / cost_basis * HUNDRED)
            if paid_unrealized is not None and cost_basis is not None and cost_basis > ZERO
            else None
        )
        # XIRR needs every amount and date the money went in, including lots already sold, and a
        # known price for every sale (`returns_left_out`).
        xirr_res = (
            xirr_for_instrument(ledger, inst_id, pan=pan, current_value=market_val)
            if market_val is not None and not own_left
            else None
        )

        results.append(
            HoldingSummary(
                instrument_id=inst_id,
                isin=inst.isin,
                amfi_code=inst.amfi_code,
                ticker=inst.ticker,
                name=inst.name,
                kind=inst.effective_kind,
                bucket=inst.bucket,
                amc=inst.amc,
                category=inst.category,
                sub_category=inst.sub_category,
                plan_type=inst.plan_type,
                sector=inst.sector,
                market_cap=inst.market_cap,
                ter=inst.ter,
                units=units,
                avg_cost=avg_cost,
                cost_basis=cost_basis,
                latest_price=price_val,
                price_date=price_display_date,
                price_source=price_display_source,
                prev_close=prev_price,
                market_value=market_val,
                day_change=day_chg,
                day_change_pct=day_chg_pct,
                unrealized_gain=unrealized,
                unrealized_gain_pct=unrealized_pct,
                xirr_pct=xirr_res.rate_pct if xirr_res else None,
                xirr_annualised=xirr_res.annualised if xirr_res else True,
                account_ids=tuple(
                    sorted(
                        {lot.account_id for lot in inst_lots}
                        | {e.account_id for e in pending_effects}
                    )
                ),
                owner_pans=tuple(
                    sorted(
                        {
                            ledger.accounts[aid].owner_pan
                            for aid in ({lot.account_id for lot in inst_lots} | {e.account_id for e in pending_effects})
                            if aid in ledger.accounts and ledger.accounts[aid].owner_pan
                        }
                    )
                ),
                scheme_basis=basis_now.basis,
                scheme_basis_source=basis_now.source,
                cost_known=cost_known,
                acquired_known=acquired_known,
                cost_unknown_units=sum((lot.remaining_units for lot in unknown_cost_lots), ZERO),
                quality_note=quality_note,
                unmatched_sales=unmatched,
                pending_bonus_units=pending_units,
                pending_bonus_due_on=pending_due_on,
                pending_bonus_note=pending_note,
                xirr_left_out_reasons=own_left,
                bonus_stripping_adjustment=bonus_adjustment,
                tax_cost_basis=tax_cost_basis,
                paid_avg_cost=paid_avg_cost,
                paid_unrealized_gain=paid_unrealized,
                paid_unrealized_gain_pct=paid_unrealized_pct,
                bonus_stripping_note=bonus_note,
                demat_link_note=link_note,
                demat_link_account_id=link_account_id,
            )
        )

    results.sort(key=lambda h: (h.market_value if h.market_value is not None else ZERO), reverse=True)
    return results


def compute_reconcile(
    ledger: Ledger,
    *,
    pan: str | None = None,
    bucket: str | None = None,
    carry_moves: bool = True,
) -> list[ReconcileRow]:
    """Compare the latest statement closing balances with the units the ledger computes.

    A mutual fund folio is compared on its own. Demat and broker statements with the same statement
    date are compared by PAN and instrument (issue #14): their balances are added up and compared
    with all units the ledger holds across that PAN's live demat and broker accounts at that date. A
    depository statement lists the same shares as the broker's tradebook, so a per-account check lets
    a double count look like a match. When such accounts have statements of different dates, let S be
    the accounts with a statement and R the rest: if R's units are the same at every statement date,
    one row compares the sum of the statements' balances with each account in S at its own statement
    date plus R's units, showing the dates; otherwise status is "can't compare". A second broker
    account whose demat has no statement therefore shows up as a difference because its units are in
    R. Balances from different dates are never summed silently (issue #79). A broker linked to a demat
    that isn't in Chavanni is left out, because no statement here can show its units (issue #191).
    """
    latest_by_key: dict[tuple[int, int], StatementSnapshot] = {}
    for snap in ledger.snapshots:
        key = (snap.account_id, snap.instrument_id)
        if key not in latest_by_key:
            latest_by_key[key] = snap

    def _live(acc: Account | None) -> bool:
        return acc is not None and acc.status != "superseded" and acc.superseded_by is None

    # A complete depository CAS listing a demat account without a share gives that account a
    # balance of 0 on the statement date. Use it as the account's latest
    # balance when it is not older than the snapshot already known.
    touched_pairs: set[tuple[int, int]] = {
        (sn.account_id, sn.instrument_id) for sn in ledger.snapshots
    }
    touched_pairs.update((ev.account_id, ev.instrument_id) for ev in ledger.events)
    same_file_snaps = {
        (sn.import_file_id, sn.account_id, sn.instrument_id, sn.as_of)
        for sn in ledger.snapshots
    }
    for listed in ledger.statement_account_lists:
        if not listed.complete or listed.source_kind not in ("cas_cdsl", "cas_nsdl"):
            continue
        acc = ledger.accounts.get(listed.account_id)
        if not _live(acc) or acc is None or acc.kind != "demat":
            continue
        for aid, inst_id in touched_pairs:
            if aid != listed.account_id:
                continue
            if (listed.import_file_id, aid, inst_id, listed.as_of) in same_file_snaps:
                continue
            key = (aid, inst_id)
            cur = latest_by_key.get(key)
            if cur is not None and cur.as_of > listed.as_of:
                continue
            latest_by_key[key] = StatementSnapshot(
                id=-listed.id,
                import_file_id=listed.import_file_id,
                account_id=aid,
                instrument_id=inst_id,
                as_of=listed.as_of,
                reported_units=ZERO,
                reported_value=ZERO,
                source_kind=listed.source_kind,
            )

    # Complete CAS files of a person/depository, to tell when an older balance's demat is not in
    # the later statement at all: such a row cannot say "match".
    cas_files: dict[int, tuple[date, set[int]]] = {}
    for listed in ledger.statement_account_lists:
        if not listed.complete or listed.source_kind not in ("cas_cdsl", "cas_nsdl"):
            continue
        prev = cas_files.get(listed.import_file_id)
        if prev is None:
            cas_files[listed.import_file_id] = (listed.as_of, {listed.account_id})
        else:
            cas_files[listed.import_file_id] = (
                max(prev[0], listed.as_of),
                prev[1] | {listed.account_id},
            )

    def _missing_later_cas(snap: StatementSnapshot) -> tuple[date, str] | None:
        acc = ledger.accounts.get(snap.account_id)
        if acc is None or acc.kind != "demat" or not acc.owner_pan:
            return None
        inst = (acc.institution or "").strip().upper()
        latest: tuple[date, str] | None = None
        for fid, (file_as_of, file_accounts) in cas_files.items():
            if fid == snap.import_file_id or file_as_of <= snap.as_of:
                continue
            if snap.account_id in file_accounts:
                continue
            same_person = any(
                (other := ledger.accounts.get(aid)) is not None
                and other.owner_pan == acc.owner_pan
                and (other.institution or "").strip().upper() == inst
                for aid in file_accounts
            )
            if not same_person:
                continue
            label = format_account_label(acc.institution, acc.external_id, acc.kind)
            if latest is None or file_as_of > latest[0]:
                latest = (
                    file_as_of,
                    f"{label} isn't in the later statement ({file_as_of.isoformat()}); "
                    f"its {snap.as_of.isoformat()} balance cannot be compared.",
                )
        return latest

    def _unsettled_note(snap: StatementSnapshot) -> str | None:
        acc = ledger.accounts[snap.account_id]
        owner = acc.owner_pan or f"account:{acc.id}"
        found = assumed_unsettled.get(((snap.instrument_id, owner), snap.as_of))
        if found is None:
            return None
        days, missing = found
        sold = ", ".join(d.isoformat() for d in days)
        return (
            f"The {snap.as_of.isoformat()} statement fits only if the sale of {sold} had not settled "
            f"yet because of a market holiday. If it had, {_plain_decimal_text(missing)} older units "
            "are missing from your records. A later statement settles it."
        )

    def _with_open_questions(row: ReconcileRow, sns_list: list[StatementSnapshot]) -> ReconcileRow:
        notes: list[str] = []
        seen: set[tuple[int, date]] = set()
        for sn in sns_list:
            ak = (sn.account_id, sn.as_of)
            if ak in seen:
                continue
            seen.add(ak)
            miss = _missing_later_cas(sn)
            if miss is not None and miss[1] not in notes:
                notes.append(miss[1])
            unsettled = _unsettled_note(sn)
            if unsettled is not None and unsettled not in notes:
                notes.append(unsettled)
        if not notes:
            return row
        extra = " ".join(notes)
        return replace(
            row,
            status="can't compare",
            note=(f"{row.note} {extra}" if row.note else extra),
        )

    # Snapshots of one group: ("pan", pan, instrument) for demat/broker accounts with a known owner,
    # otherwise ("account", account, instrument).
    groups: dict[tuple[str, object, int], list[StatementSnapshot]] = defaultdict(list)
    for (acc_id, inst_id), snap in latest_by_key.items():
        acc = ledger.accounts.get(acc_id)
        inst = ledger.instruments.get(inst_id)
        if inst is None or not _live(acc):
            continue
        assert acc is not None
        if pan and acc.owner_pan != pan:
            continue
        if not inst.matches_bucket(bucket):
            continue
        if acc.kind == "mf_folio" and acc.owner_pan:
            groups[("folio", acc.owner_pan, inst_id)].append(snap)
        elif acc.owner_pan and acc.kind in DEPOSITORY_ACCOUNT_KINDS:
            groups[("pan", acc.owner_pan, inst_id)].append(snap)
        else:
            groups[("account", acc_id, inst_id)].append(snap)

    # Reconcile each group at its statement date(s) using one forward replay pass.
    group_dates = {gk: max(sn.as_of for sn in sns) for gk, sns in groups.items()}
    snap_dates = sorted({sn.as_of for sns in groups.values() for sn in sns})
    date_idx = {d: i for i, d in enumerate(snap_dates)}
    cps = replay_checkpoints(ledger, snap_dates, carry_moves=carry_moves)
    reconcile_cutoff = snap_dates[-1] if snap_dates else ledger.as_of
    boundary_schedule = ledger.memo.get(("statement_schedule", reconcile_cutoff), {})
    boundary_states = ledger.memo.get(("statement_boundary_checkpoints", reconcile_cutoff), {})
    assumed_unsettled = cast(
        "dict[tuple[object, date], tuple[tuple[date, ...], Decimal]]",
        ledger.memo.get(("statement_assumed_unsettled", reconcile_cutoff), {}),
    )

    depository_rows: dict[tuple[int, int], list[LedgerEvent]] = defaultdict(list)
    for ev in ledger.events:
        if is_depository_row(ev):
            depository_rows[(ev.account_id, ev.instrument_id)].append(ev)

    def _computed(acc_id: int, inst_id: int, as_of: date) -> Decimal:
        acc = ledger.accounts.get(acc_id)
        owner = acc.owner_pan if acc is not None and acc.owner_pan else f"account:{acc_id}"
        gkey = (inst_id, owner)
        cut = boundary_schedule.get((gkey, as_of)) if isinstance(boundary_schedule, Mapping) else None
        if cut is not None and isinstance(boundary_states, Mapping):
            state = boundary_states.get((gkey, cut))
            if state is not None:
                units_map, _assigned = state
                units = units_map.get(acc_id, ZERO)
                # The statement quantity was taken back by its own depository rows between the
                # cut point and D before solving; add those settled rows back when comparing at D.
                for ev in depository_rows.get((acc_id, inst_id), ()):
                    if cut < ev.trade_date <= as_of:
                        signed = (
                            abs(ev.quantity) if depository_side(ev) == "in" else -abs(ev.quantity)
                        )
                        units += signed
                return units
        key_cps = cps.get((acc_id, inst_id))
        return key_cps[date_idx[as_of]][0] if key_cps else ZERO

    links_now = account_links(ledger)

    def _held_outside(acc: Account, with_statement: Mapping[int, object]) -> bool:
        """A broker whose demat isn't in Chavanni: no statement here can show its units."""
        return (
            acc.id not in with_statement
            and _account_role(acc) == "broker"
            and links_now.info(acc.id).outside
        )

    rows: list[ReconcileRow] = []
    for gk, sns in groups.items():
        kind, owner, inst_id = gk
        inst = ledger.instruments[inst_id]
        as_of = group_dates[gk]
        sns = sorted(
            sns,
            key=lambda sn: (-sn.as_of.toordinal(), account_order_key(ledger.accounts[sn.account_id])),
        )
        top = sns[0]
        snap_by_account = {sn.account_id: sn for sn in sns}
        dates = sorted({sn.as_of for sn in sns})
        if kind == "folio":
            live_accounts = sorted(
                (a for a in ledger.accounts.values() if a.owner_pan == owner and _live(a)),
                key=account_order_key,
            )
            folio_links_now = account_links(ledger)
            for sn in sorted(sns, key=lambda x: account_order_key(ledger.accounts[x.account_id])):
                acc = ledger.accounts[sn.account_id]
                exact = folio_exactness(acc.external_id)
                computed_units = _computed(acc.id, inst_id, sn.as_of)
                covered_labels: list[str] = []
                linked_brokers = {
                    other.id
                    for other in live_accounts
                    if other.id != acc.id
                    and _account_role(other) == "broker"
                    and folio_links_now.folio_of(other.id, inst_id) == acc.id
                }
                for other in live_accounts:
                    if other.id == acc.id:
                        continue
                    role = _account_role(other)
                    if other.id in linked_brokers:
                        # A linked broker settles into this fund folio: its units are the same
                        # statement's units (issue #138).
                        computed_units += _computed(other.id, inst_id, sn.as_of)
                        covered_labels.append(format_account_label(other.institution, other.external_id, other.kind))
                    elif exact == 0:
                        if role in ("numbered_folio", "unnumbered_folio"):
                            if folio_covers(acc.external_id, other.external_id):
                                computed_units += _computed(other.id, inst_id, sn.as_of)
                                covered_labels.append(format_account_label(other.institution, other.external_id, other.kind))
                        elif role in ("demat", "broker") and not linked_brokers:
                            computed_units += _computed(other.id, inst_id, sn.as_of)
                            covered_labels.append(format_account_label(other.institution, other.external_id, other.kind))
                    elif exact == 1:
                        if (
                            role == "numbered_folio"
                            and folio_exactness(other.external_id) > exact
                            and folio_covers(acc.external_id, other.external_id)
                        ):
                            computed_units += _computed(other.id, inst_id, sn.as_of)
                            covered_labels.append(format_account_label(other.institution, other.external_id, other.kind))
                diff_units = computed_units - sn.reported_units
                status = "match" if abs(diff_units) <= Decimal("0.005") else "mismatch"
                note = (
                    "Compared with its own units and the folios it covers: " + ", ".join(covered_labels)
                    if covered_labels
                    else ""
                )
                elsewhere = [
                    (other, units)
                    for other in live_accounts
                    if _account_role(other) in ("demat", "broker")
                    and other.id not in linked_brokers
                    and (units := _computed(other.id, inst_id, sn.as_of)) > ZERO
                ]
                if status == "match" and elsewhere:
                    # A folio balance and a broker/demat holding of the same fund cannot be proved
                    # to be different units: do not call it a match or change any units.
                    status = "can't compare"
                    folio_label = format_account_label(
                        acc.institution, acc.external_id, acc.kind
                    )
                    note = (f"{note}. " if note else "") + (
                        "This folio's units match its statement, but the same fund is also held in "
                        + ", ".join(
                            f"{format_account_label(other.institution, other.external_id, other.kind)} "
                            f"({_plain_decimal_text(units)} units)"
                            for other, units in elsewhere
                        )
                        + f". {folio_label} and the other account may hold the same units; they may "
                        "be counted twice. Those units may be the same ones; the records can't tell "
                        "them apart."
                    )
                if status == "mismatch" and diff_units < ZERO and exact > 0:
                    # An import skips a purchase the broker's tradebook already has, so the units
                    # can be counted there instead. The records can't prove it is the same purchase,
                    # and a broker holding smaller than the shortage cannot explain it all.
                    if elsewhere and sum((units for _other, units in elsewhere), ZERO) >= -diff_units:
                        status = "can't compare"
                        note = (f"{note}. " if note else "") + (
                            f"This folio has {_plain_decimal_text(-diff_units)} units less here than "
                            "in the statement, but the same fund is also held in "
                            + ", ".join(
                                format_account_label(other.institution, other.external_id, other.kind) + " "
                                f"({_plain_decimal_text(units)} units)"
                                for other, units in elsewhere
                            )
                            + ". If that is the same purchase, nothing is missing."
                        )
                rows.append(
                    ReconcileRow(
                        account_id=acc.id,
                        account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                        owner_pan=owner,
                        instrument_id=inst_id,
                        instrument_name=inst.name,
                        isin=inst.isin,
                        as_of=sn.as_of,
                        source_kind=sn.source_kind,
                        reported_units=sn.reported_units,
                        computed_units=computed_units,
                        diff_units=diff_units,
                        reported_value=sn.reported_value,
                        status=status,
                        scope="account",
                        breakdown=(),
                        note=note,
                    )
                )
            continue
        if kind == "pan" and len(dates) > 1:
            pan_accounts = sorted(
                (
                    a
                    for a in ledger.accounts.values()
                    if a.owner_pan == owner
                    and a.kind in DEPOSITORY_ACCOUNT_KINDS
                    and _live(a)
                    and not _held_outside(a, snap_by_account)
                ),
                key=lambda a: account_order_key(a),
            )
            non_statement = [a for a in pan_accounts if a.id not in snap_by_account]
            r_totals = {
                d: sum((_computed(a.id, inst_id, d) for a in non_statement), ZERO)
                for d in dates
            }
            r_same = len(set(r_totals.values())) == 1
            if r_same:
                reported_by_acc = {sn.account_id: sn.reported_units for sn in sns}
                parts_list: list[ReconcileAccountPart] = []
                changed_between_dates: list[str] = []
                for acc in pan_accounts:
                    snap = snap_by_account.get(acc.id)
                    if snap is not None:
                        computed_acc = _computed(acc.id, inst_id, snap.as_of)
                        latest_acc = _computed(acc.id, inst_id, dates[-1])
                        if abs(computed_acc - latest_acc) > Decimal("0.005"):
                            # A change explained by this account's own recorded purchases and
                            # sales in the gap is not a hidden move between demats; only an
                            # unexplained difference or a move/transfer can be one.
                            gap_delta = latest_acc - computed_acc
                            recorded_trade_delta = ZERO
                            gap_has_move = False
                            for ev in ledger.events:
                                if (
                                    ev.account_id != acc.id
                                    or ev.instrument_id != inst_id
                                    or not (snap.as_of < ev.trade_date <= dates[-1])
                                    or ev.event_type == "REVERSAL"
                                    or abs(ev.quantity) <= ZERO
                                ):
                                    continue
                                if ev.event_type in ACQUISITION_EVENTS:
                                    sign = ONE
                                elif ev.event_type in DISPOSAL_EVENTS:
                                    sign = -ONE
                                else:
                                    continue
                                if is_depository_row(ev):
                                    is_move = classify_narration(ev.detail) != KIND_MARKET
                                else:
                                    is_move = ev.event_type in (
                                        "TRANSFER_IN",
                                        "TRANSFER_OUT",
                                        "SWITCH_IN_MERGER",
                                        "SWITCH_OUT_MERGER",
                                    ) or _is_statement_opening(ev)
                                if is_move:
                                    gap_has_move = True
                                    continue
                                recorded_trade_delta += sign * abs(ev.quantity)
                            if gap_has_move or abs(gap_delta - recorded_trade_delta) > Decimal("0.005"):
                                changed_between_dates.append(
                                    format_account_label(acc.institution, acc.external_id, acc.kind)
                                )
                        parts_list.append(
                            ReconcileAccountPart(
                                account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                                computed_units=computed_acc,
                                reported_units=snap.reported_units,
                                as_of=snap.as_of,
                            )
                        )
                    elif (acc.id, inst_id) in cps:
                        parts_list.append(
                            ReconcileAccountPart(
                                account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                                computed_units=_computed(acc.id, inst_id, dates[-1]),
                                reported_units=None,
                                as_of=None,
                            )
                        )
                parts = tuple(parts_list)
                computed = sum((pt.computed_units for pt in parts), ZERO)
                reported = sum((sn.reported_units for sn in sns), ZERO)
                values = [sn.reported_value for sn in sns]
                reported_value = (
                    sum((v for v in values if v is not None), ZERO)
                    if all(v is not None for v in values)
                    else None
                )
                diff = computed - reported
                status = "match" if abs(diff) <= Decimal("0.005") else "mismatch"
                note = (
                    "Statements have different dates ("
                    + ", ".join(d.isoformat() for d in dates)
                    + "); each is compared at its own date and the other accounts' units are the same at every date."
                )
                unexplained_by_statement = False
                ambiguous_move = False
                earliest_statement_date = dates[0]
                for sn in sns:
                    for ev in ledger.events:
                        if ev.account_id != sn.account_id or ev.instrument_id != inst_id:
                            continue
                        if (
                            _is_statement_opening(ev)
                            and ev.statement_units is not None
                            and abs(ev.quantity) > ZERO
                        ):
                            ev_day = ev.trade_date
                            raw_day = (
                                ev.detail.get("_statement_date")
                                if isinstance(ev.detail, dict)
                                else None
                            )
                            if raw_day:
                                try:
                                    ev_day = date.fromisoformat(str(raw_day))
                                except ValueError:
                                    pass
                            if ev_day == sn.as_of:
                                unexplained_by_statement = True
                        if (
                            ev.event_type in ACQUISITION_EVENTS
                            and abs(ev.quantity) > ZERO
                            and earliest_statement_date <= ev.trade_date <= sn.as_of
                        ):
                            purchase_explained = ev.event_type == "BUY" or (
                                is_depository_row(ev)
                                and ev.event_type == "TRANSFER_IN"
                                and classify_narration(ev.detail) == KIND_MARKET
                            ) or ev.event_type in (
                                "BONUS",
                                "DIVIDEND_REINVEST",
                                "RSU_VEST",
                                "SGB_ISSUE",
                                "SPLIT",
                            )
                            if not purchase_explained:
                                ambiguous_move = True
                    if unexplained_by_statement and ambiguous_move:
                        break
                if status == "match" and (
                    changed_between_dates or unexplained_by_statement or ambiguous_move
                ):
                    # A statement of an earlier date includes units that may have moved to the
                    # other account before its later statement. The same files can fit another
                    # answer, so do not call this a match (issue #138).
                    status = "can't compare"
                    parts_note: list[str] = []
                    if changed_between_dates:
                        parts_note.append(
                            "the units of "
                            + ", ".join(sorted(set(changed_between_dates)))
                            + " changed between them"
                        )
                    if unexplained_by_statement or ambiguous_move:
                        parts_note.append(
                            "a statement shows units or an incoming move that no purchase on "
                            "record explains, so those units may have moved from the earlier "
                            "statement's account"
                        )
                    note = (
                        "This can't be compared: the statements have different dates ("
                        + ", ".join(d.isoformat() for d in dates)
                        + ") and "
                        + "; ".join(parts_note)
                        + ". Statements of the same date would settle it."
                    )
                rows.append(_with_open_questions(
                    ReconcileRow(
                        account_id=top.account_id,
                        account_label=" + ".join(
                            pt.account_label for pt in parts if pt.reported_units is not None
                        ),
                        owner_pan=ledger.accounts[top.account_id].owner_pan,
                        instrument_id=inst_id,
                        instrument_name=inst.name,
                        isin=inst.isin,
                        as_of=dates[-1],
                        source_kind=top.source_kind,
                        reported_units=reported,
                        computed_units=computed,
                        diff_units=diff,
                        reported_value=reported_value,
                        status=status,
                        scope="pan",
                        breakdown=parts,
                        note=note,
                    ),
                    sns,
                ))
            else:
                parts = tuple(
                    ReconcileAccountPart(
                        account_label=format_account_label(ledger.accounts[sn.account_id].institution, ledger.accounts[sn.account_id].external_id, ledger.accounts[sn.account_id].kind),
                        computed_units=_computed(sn.account_id, inst_id, sn.as_of),
                        reported_units=sn.reported_units,
                        as_of=sn.as_of,
                    )
                    for sn in sns
                )
                reported = sum((sn.reported_units for sn in sns), ZERO)
                computed = sum((pt.computed_units for pt in parts), ZERO)
                values = [sn.reported_value for sn in sns]
                reported_value = (
                    sum((v for v in values if v is not None), ZERO)
                    if all(v is not None for v in values)
                    else None
                )
                detail_text = "; ".join(
                    f"{sn.as_of.isoformat()}: {sn.reported_units.normalize():f}"
                    for sn in sorted(sns, key=lambda x: x.as_of)
                )
                note = (
                    "This can't be compared: the statements have different dates ("
                    + detail_text
                    + ") and the other accounts' units changed between them; statements of the same date would settle it."
                )
                rows.append(_with_open_questions(
                    ReconcileRow(
                        account_id=top.account_id,
                        account_label=" + ".join(pt.account_label for pt in parts),
                        owner_pan=ledger.accounts[top.account_id].owner_pan,
                        instrument_id=inst_id,
                        instrument_name=inst.name,
                        isin=inst.isin,
                        as_of=dates[-1],
                        source_kind=top.source_kind,
                        reported_units=reported,
                        computed_units=computed,
                        diff_units=computed - reported,
                        reported_value=reported_value,
                        status="can't compare",
                        scope="pan",
                        breakdown=parts,
                        note=note,
                    ),
                    sns,
                ))
            continue
        if kind == "pan":
            parts_accounts = sorted(
                {
                    a.id
                    for a in ledger.accounts.values()
                    if a.owner_pan == owner and a.kind in DEPOSITORY_ACCOUNT_KINDS and _live(a)
                    and ((a.id, inst_id) in cps or a.id in snap_by_account)
                    and not _held_outside(a, snap_by_account)
                },
                key=lambda aid: account_order_key(ledger.accounts[aid]),
            )
        else:
            parts_accounts = [int(owner)]  # type: ignore[call-overload]
        reported_by_acc = {sn.account_id: sn.reported_units for sn in sns}
        parts = tuple(
            ReconcileAccountPart(
                account_label=format_account_label(ledger.accounts[a].institution, ledger.accounts[a].external_id, ledger.accounts[a].kind),
                computed_units=_computed(a, inst_id, as_of),
                reported_units=reported_by_acc.get(a),
                as_of=(reported_by_acc.get(a) is not None and as_of or None),
            )
            for a in parts_accounts
        )
        computed = sum((pt.computed_units for pt in parts), ZERO)
        reported = sum((sn.reported_units for sn in sns), ZERO)
        values = [sn.reported_value for sn in sns]
        reported_value = sum((v for v in values if v is not None), ZERO) if all(v is not None for v in values) else None
        diff = computed - reported
        status = "match" if abs(diff) <= Decimal("0.005") else "mismatch"
        acc_top = ledger.accounts[top.account_id]
        row = ReconcileRow(
            account_id=top.account_id,
            account_label=(
                " + ".join(pt.account_label for pt in parts if pt.reported_units is not None)
                if kind == "pan"
                else format_account_label(acc_top.institution, acc_top.external_id, acc_top.kind)
            ),
            owner_pan=acc_top.owner_pan,
            instrument_id=inst_id,
            instrument_name=inst.name,
            isin=inst.isin,
            as_of=as_of,
            source_kind=top.source_kind,
            reported_units=reported,
            computed_units=computed,
            diff_units=diff,
            reported_value=reported_value,
            status=status,
            scope=kind,
            breakdown=parts,
        )
        rows.append(_with_open_questions(row, sns) if kind == "pan" else row)

    def _fractional_corporate_action(instrument_id: int) -> bool:
        for iid, actions in ledger.corporate_actions.items():
            for ca in actions:
                if (
                    ca.action_kind in (*SHARE_CORPORATE_ACTION_KINDS, "SPLIT")
                    and (iid == instrument_id or ca.new_instrument_id == instrument_id)
                    and ca.ratio_den > ZERO
                    and ca.ratio_num > ZERO
                ):
                    quotient = ca.ratio_num / ca.ratio_den
                    if quotient != quotient.to_integral_value():
                        return True
        return False

    # One person's statement says nothing about the units of another.
    action_mismatches: dict[tuple[object, int], list[tuple[str, Decimal, Decimal]]] = defaultdict(
        list
    )
    for aid, iid, kind_word, got, expected in ledger.memo.get("_statement_action_mismatches", ()):
        owner_key = ledger.accounts[aid].owner_pan or aid
        action_mismatches[(owner_key, iid)].append((kind_word, got, expected))
    adjusted_rows: list[ReconcileRow] = []
    for row in rows:
        row_key = (row.owner_pan or row.account_id, row.instrument_id)
        if row.status in ("mismatch", "match") and row_key in action_mismatches:
            bits = []
            for kind_word, got, expected in action_mismatches[row_key]:
                bits.append(
                    f"the statement gives {_plain_decimal_text(got)} whole shares while the "
                    f"{kind_word} action gives {_plain_decimal_text(expected)}"
                )
            note = (
                "Can't compare: " + "; ".join(dict.fromkeys(bits)) + ". The action's units are "
                "kept once; no cash is guessed."
            )
            row = replace(
                row,
                status="can't compare",
                note=(f"{row.note} {note}" if row.note else note),
            )
        elif (
            row.status == "mismatch"
            and row.diff_units > ZERO
            and row.diff_units < ONE
            and _fractional_corporate_action(row.instrument_id)
        ):
            note = (
                f"The statement shows {_plain_decimal_text(row.reported_units)} whole shares while "
                f"the corporate action gives {_plain_decimal_text(row.computed_units)}. A fraction "
                "of a share may have been paid in cash; Chavanni does not know that amount and "
                "has not counted it."
            )
            row = replace(
                row,
                status="can't compare",
                note=(f"{row.note} {note}" if row.note else note),
            )
        adjusted_rows.append(row)
    rows = adjusted_rows
    rows.sort(
        key=lambda r: (
            0 if r.status == "mismatch" else 1 if r.status == "can't compare" else 2,
            -abs(r.diff_units),
            r.instrument_name,
        )
    )
    return rows
