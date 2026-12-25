"""DTO builders and presentation helpers shared by the web routes."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal

from fastapi import (
    HTTPException,
)

from chavanni.core.account_labels import account_label as format_account_label
from chavanni.core.config import Config
from chavanni.core.ledger import corporate_actions as corp_actions
from chavanni.core.ledger.engine import (
    fy_bounds,
    latest_price,
    open_lot_tax_context,
    provident_valuation_note,
    scheme_class_on,
)
from chavanni.core.ledger.models import (
    HUNDRED,
    ZERO,
    BonusEffect,
    HoldingSummary,
    Ledger,
    LedgerEvent,
    OpenLot,
    UnmatchedSale,
)
from chavanni.core.ledger.mutations import (
    format_event_decimal,
)
from chavanni.core.ledger.quality import (
    ACQUIRED_ON_KEY,
    CORPORATE_ACTION_SIDE,
    UNMATCHED_SALE_NOTE,
    event_facts_with_replay,
    event_quality,
    holding_quality,
    left_out_note,
    lot_quality,
    plain_units,
    quality_payload,
    statement_balance_note,
    statement_display_amount,
)
from chavanni.core.pans import pan_for_id, pan_ids
from chavanni.core.rounding import to_paisa
from chavanni.core.settings import (
    get_app_settings,
)
from chavanni.core.sgb import (
    effective_sgb_details,
)
from chavanni.web.schemas import (
    AllocationRowDto,
    BreakdownSliceDto,
    CorporateActionDto,
    CorporateActionEffectDto,
    CorporateActionPreviewAccountDto,
    CorporateActionPreviewCompanyDto,
    CorporateActionPreviewResponse,
    FreshnessChipDto,
    HoldingDto,
    MonthlyCashflowDto,
    OverviewHoldingDto,
    OverviewResponse,
    QualityDto,
    RecentEventDto,
    ReturnsLeftOutDto,
    RiskNoteDto,
    SgbDetailsDto,
    TwrPointDto,
    UnmatchedSaleDto,
)

log = logging.getLogger(__name__)

PAN_SHAPED_RE = re.compile(r"[A-Za-z]{5}[0-9]{4}[A-Za-z]")


def _units_text(value: Decimal) -> str:
    """Units with up to 4 decimal places and no trailing zeros, safe for any Decimal."""
    return corp_actions.units_text(value)


def _corporate_action_dtos(
    conn: sqlite3.Connection,
    ledger: Ledger,
    instrument_id: int,
    pan: str | None,
    *,
    include_history: bool,
    effects: Sequence[BonusEffect],
) -> list[CorporateActionDto]:
    """The instrument's saved actions with what each bonus did per account (only `pan`'s, if given)."""
    whole = corp_actions.is_whole_unit_kind(ledger.instruments[instrument_id].effective_kind)
    by_action: dict[int, list[CorporateActionEffectDto]] = defaultdict(list)
    for effect in effects:
        if effect.instrument_id != instrument_id:
            continue
        acc = ledger.accounts.get(effect.account_id)
        if acc is None or (pan is not None and acc.owner_pan != pan):
            continue
        by_action[effect.action_id].append(
            CorporateActionEffectDto(
                account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                units_held=_units_text(effect.units_held),
                exact_units=_units_text(effect.exact_units),
                credited_units=_units_text(effect.credited_units),
                dropped_units=corp_actions.fraction_text(effect.dropped_units),
                credited_on=effect.credited_on.isoformat(),
                credited_on_is_allotment_date=effect.credited_on_is_allotment_date,
                note=corp_actions.bonus_effect_note(effect, whole_units=whole),
            )
        )
    out: list[CorporateActionDto] = []
    for row in corp_actions.stored_actions(conn, instrument_id, include_history=include_history):
        draft = corp_actions.draft_of_row(row)
        is_bonus = draft.action_kind == "BONUS"
        retired = row["retired_at"] is not None
        link = conn.execute(
            "SELECT oi.isin AS old_isin, ni.isin AS new_isin "
            "FROM instrument_links l "
            "JOIN instruments oi ON oi.id = l.old_instrument_id "
            "JOIN instruments ni ON ni.id = l.new_instrument_id "
            "WHERE l.action_id = ? ORDER BY l.id DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        old_isin = str(link["old_isin"]) if link is not None and link["old_isin"] else None
        new_isin = draft.new_isin or (
            str(link["new_isin"]) if link is not None and link["new_isin"] else None
        )
        new_company = (
            ledger.instruments.get(draft.new_instrument_id)
            if draft.new_instrument_id is not None
            else None
        )
        target_row = (
            conn.execute(
                "SELECT isin, name FROM instruments WHERE id = ?", (draft.new_instrument_id,)
            ).fetchone()
            if draft.new_instrument_id is not None
            else None
        )
        new_label = (
            new_company.name
            if new_company is not None
            else (
                draft.new_name
                or (str(target_row["name"]) if target_row is not None and target_row["name"] else None)
            )
        )
        new_isin = new_isin or (
            str(target_row["isin"]) if target_row is not None and target_row["isin"] else None
        )
        out.append(
            CorporateActionDto(
                id=row["id"],
                instrument_id=draft.instrument_id,
                action_kind=draft.action_kind,
                description=corp_actions.describe(
                    draft.action_kind,
                    draft.ratio_num,
                    draft.ratio_den,
                    draft.retained_cost_pct,
                    new_label=new_label,
                    old_isin=old_isin,
                    new_isin=new_isin,
                ),
                ex_date=draft.ex_date.isoformat(),
                record_date=draft.record_date.isoformat() if draft.record_date else None,
                record_date_note=(
                    corp_actions.record_date_note(draft.ex_date, draft.record_date)
                    if is_bonus
                    else None
                ),
                allotment_date=draft.allotment_date.isoformat() if draft.allotment_date else None,
                ratio_num=corp_actions.plain(draft.ratio_num),
                ratio_den=corp_actions.plain(draft.ratio_den),
                retained_cost_pct=(
                    corp_actions.plain(draft.retained_cost_pct)
                    if draft.retained_cost_pct is not None
                    else None
                ),
                new_instrument_id=draft.new_instrument_id,
                new_isin=new_isin if draft.action_kind != "ISIN_CHANGE" else (new_isin or None),
                new_name=new_label,
                new_cost_pct=(
                    corp_actions.plain(HUNDRED - draft.retained_cost_pct)
                    if draft.action_kind == "DEMERGER" and draft.retained_cost_pct is not None
                    else None
                ),
                source=row["source"],
                source_label=corp_actions.SOURCE_LABELS.get(
                    row["source"], f"Imported from {row['source']}"
                ),
                created_at=row["created_at"],
                status=row["retired_reason"] if retired else "live",
                retired_at=row["retired_at"],
                replaces_id=row["replaces_id"],
                date_used=(
                    ("allotment_date" if draft.allotment_date else "ex_date") if is_bonus else None
                ),
                date_used_note=(
                    corp_actions.bonus_date_note(draft.ex_date, draft.allotment_date) if is_bonus else None
                ),
                effects=[] if retired else by_action.get(row["id"], []),
            )
        )
    return out


def _preview_dto(preview: corp_actions.ActionPreview) -> CorporateActionPreviewResponse:
    accounts: list[CorporateActionPreviewAccountDto] = []
    for acc in preview.accounts:
        bonus = acc.bonus
        accounts.append(
            CorporateActionPreviewAccountDto(
                account_label=acc.account_label,
                units_before=_units_text(acc.before.units),
                units_after=_units_text(acc.after.units),
                avg_cost_before=_s(acc.before.avg_cost),
                avg_cost_after=_s(acc.after.avg_cost),
                bonus_credited=(
                    _units_text(bonus.credited_units)
                    if bonus
                    else (
                        _units_text(acc.share_credited)
                        if acc.share_credited is not None
                        else None
                    )
                ),
                fraction_dropped=(
                    corp_actions.fraction_text(bonus.dropped_units)
                    if bonus and bonus.dropped_units > ZERO
                    else (
                        corp_actions.fraction_text(acc.share_fraction_dropped)
                        if acc.share_fraction_dropped is not None
                        else None
                    )
                ),
                fraction_note=(
                    corp_actions.bonus_effect_note(bonus, whole_units=True)
                    if bonus and bonus.dropped_units > ZERO
                    else acc.share_fraction_note
                ),
            )
        )
    multiple = (
        f"{preview.units_after / preview.units_before:.2f}" if preview.units_before > ZERO else None
    )
    companies = [
        CorporateActionPreviewCompanyDto(
            role=c.role,
            name=c.name,
            isin=c.isin,
            units_before=_units_text(c.units_before),
            units_after=_units_text(c.units_after),
            avg_cost_before=_s(c.avg_cost_before),
            avg_cost_after=_s(c.avg_cost_after),
        )
        for c in preview.companies
    ]
    return CorporateActionPreviewResponse(
        description=preview.description,
        units_before=_units_text(preview.units_before),
        units_after=_units_text(preview.units_after),
        multiple=multiple,
        accounts=accounts,
        warnings=preview.warnings,
        date_used=preview.date_used,
        date_used_note=preview.date_used_note,
        record_date=preview.record_date.isoformat() if preview.record_date else None,
        record_date_note=preview.record_date_note,
        companies=companies,
    )


def _validate_fy_param(fy: str) -> str:
    clean = fy.strip()
    try:
        fy_bounds(clean)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return clean


def _safe_filename_part(val: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_-]", "", val)
    return clean or "export"


def _scope_pan(
    conn: sqlite3.Connection, pan_id: str | None, *, required: bool = False
) -> str | None:
    """Resolve the opaque `pan_id` from `/api/meta` after checking the session."""
    if pan_id:
        pan = pan_for_id(conn, pan_id)
        if pan is None:
            raise HTTPException(status_code=404, detail="Unknown PAN id.")
        return pan
    if required:
        raise HTTPException(status_code=422, detail="pan_id is required.")
    return None


_PAN_HEADROOM_KEY = re.compile(r"^tax:headroom:[A-Za-z]{5}[0-9]{4}[A-Za-z]:")


def _validate_note_key(conn: sqlite3.Connection, note_key: str) -> None:
    """Refuse a raw PAN in a headroom key or any known PAN in another key."""
    upper = note_key.upper()
    if _PAN_HEADROOM_KEY.match(note_key) or any(pan in upper for pan in pan_ids(conn)):
        raise HTTPException(status_code=400, detail="Note keys must not contain a PAN.")


def _pan_file_part(conn: sqlite3.Connection, pan: str | None) -> str:
    """A download file-name part for a PAN scope: its label, never the PAN itself."""
    if pan is None:
        return "family"
    row = conn.execute("SELECT label, pan_id FROM pans WHERE pan = ?", (pan,)).fetchone()
    if row is None:
        return "pan"
    label = _safe_filename_part(str(row["label"]).replace(" ", "_"))
    if label == "export" or PAN_SHAPED_RE.search(label):
        return _safe_filename_part(str(row["pan_id"]))
    return label


def _join_notes(*notes: str | None) -> str | None:
    kept = [n for n in notes if n]
    return " ".join(kept) if kept else None


def _s(v: Decimal | None, places: int = 2) -> str | None:
    if v is None:
        return None
    if places == 4:
        return f"{v:.4f}"
    if places == 1:
        return f"{v:.1f}"
    # Money on every screen uses the same paisa rounding as tax and holdings.
    return f"{to_paisa(v):.2f}"


def _pan_id_for(ledger: Ledger, pan: str | None) -> str | None:
    if not pan:
        return None
    info = ledger.pans.get(pan)
    return info.pan_id if info and info.pan_id else None


def _owner_pan_id(ledger: Ledger, owner_pans) -> str | None:
    pans = [p for p in (owner_pans or ()) if p]
    if len(pans) != 1:
        return None
    return _pan_id_for(ledger, pans[0])


def _quality_dto(q, *, pan_id: str | None = None, instrument_id: int | None = None) -> QualityDto:
    return QualityDto(**quality_payload(q, pan_id=pan_id, instrument_id=instrument_id))


def _staleness_limits(conn, cfg: Config) -> dict[str, int]:
    """The live Settings limits, in calendar days, the way the freshness chips read them."""
    prefs = get_app_settings(conn)
    return {
        "amfi_nav": int(prefs.get("staleness_nav_days", cfg.staleness_days.get("amfi_nav", 3))),
        "nse_bhavcopy": int(
            prefs.get("staleness_bhavcopy_days", cfg.staleness_days.get("nse_bhavcopy", 4))
        ),
        "mf_portfolios": int(cfg.staleness_days.get("mf_portfolios", 40)),
    }


def _event_amount_detail(ev: LedgerEvent, key: str) -> str | None:
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    raw = detail.get(key)
    if raw is None:
        return None
    try:
        return format_event_decimal(Decimal(str(raw)), 2)
    except (ValueError, ArithmeticError):
        return str(raw)


def _event_quality(ledger: Ledger, ev: LedgerEvent) -> dict[str, object]:
    """Cost/purchase-date knowledge and data-quality state of RecentEventDto."""
    facts = event_facts_with_replay(ledger, ev)
    acq_on = (
        ev.detail.get(ACQUIRED_ON_KEY)
        if ev.event_type in ("OPENING_LOT", "TRANSFER_IN", "SWITCH_IN_MERGER", "SEGREGATION")
        and facts.acquired_known
        else None
    )
    acc = ledger.accounts.get(ev.account_id)
    inst = ledger.instruments.get(ev.instrument_id)
    pan_id = _pan_id_for(ledger, acc.owner_pan if acc else None)
    return {
        "instrument_kind": inst.kind if inst is not None else None,
        "employee_amount": _event_amount_detail(ev, "employee_amount"),
        "employer_amount": _event_amount_detail(ev, "employer_amount"),
        "taxable_corpus": _event_amount_detail(ev, "taxable_corpus"),
        "cost_known": facts.cost_known,
        "acquired_known": facts.acquired_known,
        "acquired_on": str(acq_on) if acq_on else None,
        "quality_reasons": list(facts.reasons),
        "quality_note": facts.note or provident_valuation_note(ledger, ev),
        "quality": quality_payload(event_quality(ledger, ev, pan_id=pan_id)),
    }


def _statement_fields(ev: LedgerEvent) -> dict[str, object]:
    su = ev.statement_units
    se = ev.statement_explained
    note = statement_balance_note(su, se) if su is not None and se is not None else None
    return {
        "statement_units": plain_units(su) if su is not None else None,
        "statement_explained": plain_units(se) if se is not None else None,
        "statement_note": note,
    }


def _display_event_amount(ev: LedgerEvent) -> Decimal:
    """Amount shown for an event: a statement balance shows the amount for its added units."""
    if ev.event_type == "OPENING_LOT" and ev.statement_units is not None:
        detail = ev.detail if isinstance(ev.detail, dict) else {}
        if detail.get("entered_for_units") is not None or ev.source_kind == "manual_edit":
            return ev.amount
        return statement_display_amount(ev.statement_units, abs(ev.quantity), ev.amount)
    return ev.amount


def _event_dto(ledger: Ledger, ev: LedgerEvent) -> RecentEventDto:
    acc = ledger.accounts[ev.account_id]
    inst = ledger.instruments[ev.instrument_id]
    return RecentEventDto(
        id=ev.id,
        trade_date=ev.trade_date.isoformat(),
        event_type=ev.event_type,
        instrument_id=inst.id,
        instrument_name=inst.name,
        account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
        owner_pan=acc.owner_pan,
        quantity=format_event_decimal(ev.quantity, 4),
        price=format_event_decimal(ev.price, 2),
        amount=format_event_decimal(_display_event_amount(ev), 2),
        fees=format_event_decimal(ev.fees, 2),
        source_kind=ev.source_kind,
        **_event_quality(ledger, ev),
        **_statement_fields(ev),
    )


def _lot_figures(
    ledger: Ledger,
    lot: OpenLot,
    scheme_basis: str,
    price: Decimal | None,
    *,
    price_date=None,
    kind: str | None = None,
    price_source: str | None = None,
    staleness_days=None,
) -> dict[str, object]:
    """LotDto fields that depend on whether the lot's cost and purchase date are known.

    An unknown cost shows no cost or gain, an unknown date no purchase date or term: never a guess.
    """
    inst_lot = ledger.instruments.get(lot.instrument_id)
    if inst_lot is not None and inst_lot.kind == "custom":
        pt = latest_price(
            ledger,
            lot.instrument_id,
            ledger.as_of,
            max_step_back_days=None,
            pan=lot.owner_pan,
            account_id=lot.account_id,
        )
        price = pt.price if pt is not None else None
        price_date = pt.as_of if pt is not None else None
        price_source = pt.source if pt is not None else None
    mv = (lot.remaining_units * price) if price is not None else None
    decision, rule_note, cls = open_lot_tax_context(
        ledger, lot, price=price, scheme_basis=scheme_basis
    )
    known = lot.cost_known
    return {
        "acq_date": lot.acq_date.isoformat() if lot.acquired_known else None,
        "unit_cost": (_s(lot.unit_cost) or "0.00") if known else None,
        "remaining_cost": (_s(lot.remaining_cost) or "0.00") if known else None,
        "remaining_fees": (_s(lot.remaining_fees) or "0.00") if known else None,
        "paid_remaining_cost": (_s(lot.paid_remaining_cost) or "0.00") if known else None,
        "paid_unit_cost": (_s(lot.paid_unit_cost) or "0.00") if known else None,
        "bonus_stripping_adjustment": _s(lot.bonus_stripping_adjustment) or "0.00",
        "bonus_stripping_note": lot.bonus_stripping_note,
        "paid_unrealized_gain": _s(lot.paid_unrealized_gain(mv)),
        "holding_days": decision.holding_days if decision else None,
        "holding_from": decision.holding_from.isoformat() if decision else None,
        "term_status": decision.term if decision else None,
        "rule_note": _join_notes(rule_note, lot.bonus_stripping_note, getattr(lot, "link_note", None)),
        "market_value": _s(mv),
        "unrealized_gain": _s(lot.unrealized_gain(mv)),
        "recorded_on": lot.recorded_on.isoformat() if lot.recorded_on else None,
        "event_id": lot.lot_id if lot.lot_id > 0 else None,
        "cost_known": lot.cost_known,
        "acquired_known": lot.acquired_known,
        "quality_reasons": list(lot.quality_reasons),
        "quality_note": lot.quality_note,
        "quality": quality_payload(
            lot_quality(
                ledger,
                lot,
                price=price,
                price_date=price_date,
                kind=kind,
                price_source=price_source,
                scheme_basis=scheme_basis,
                pan_id=_pan_id_for(ledger, lot.owner_pan),
                classification_guessed=cls.guessed,
                rule_note=rule_note,
                staleness_days=staleness_days,
            ),
            pan_id=_pan_id_for(ledger, lot.owner_pan),
            instrument_id=lot.instrument_id,
        ),
    }


def _holding_quality(
    ledger: Ledger,
    h,
    *,
    replay=None,
    reconcile_rows=(),
    pan: str | None = None,
    bucket: str | None = None,
    staleness_days=None,
    left_out=None,
    event_breakdown_map=None,
) -> dict[str, object]:
    pan_id = _pan_id_for(ledger, pan) or _owner_pan_id(ledger, h.owner_pans)
    return {
        "cost_known": h.cost_known,
        "acquired_known": h.acquired_known,
        "cost_unknown_units": f"{h.cost_unknown_units:.4f}",
        "quality_reasons": list(h.quality_reasons),
        "quality_note": h.quality_note,
        "quality": quality_payload(
            holding_quality(
                ledger,
                h,
                replay=replay,
                reconcile_rows=reconcile_rows,
                pan=pan,
                bucket=bucket,
                pan_id=pan_id,
                staleness_days=staleness_days,
                left_out=left_out,
                event_breakdown_map=event_breakdown_map,
            ),
            pan_id=pan_id,
            instrument_id=h.instrument_id,
        ),
        "unmatched_sales": [_unmatched_sale_dto(s) for s in h.unmatched_sales],
    }


def _unmatched_sale_dto(s: UnmatchedSale) -> UnmatchedSaleDto:
    return UnmatchedSaleDto(
        event_id=s.event_id,
        instrument_id=s.instrument_id,
        instrument_name=s.instrument_name,
        isin=s.instrument_isin,
        kind=s.instrument_kind,
        account_id=s.account_id,
        account_label=s.account_label,
        sell_date=s.sell_date.isoformat(),
        units=f"{s.units:.4f}",
        event_type=s.event_type,
        cause=s.cause,
        still_held=s.still_held,
    )


def _sgb_details_dto(isin: str | None, metadata: dict[str, object]) -> SgbDetailsDto:
    details = effective_sgb_details(isin, metadata)
    return SgbDetailsDto(
        isin=details.isin,
        nse_symbol=details.nse_symbol,
        series_name=details.series_name,
        issue_date=details.issue_date.isoformat() if details.issue_date else None,
        maturity_date=details.maturity_date.isoformat() if details.maturity_date else None,
        face_value=_s(details.face_value),
        coupon_pct=_s(details.coupon_pct),
        source_issue=details.source_issue,
        source_isin=details.source_isin,
        from_builtin_table=details.from_builtin_table,
        can_edit=not details.from_builtin_table,
        has_user_details=details.has_user_details,
    )


def _sgb_details_for_instrument(inst) -> SgbDetailsDto | None:
    if inst is None or inst.kind != "sgb":
        return None
    return _sgb_details_dto(inst.isin, inst.metadata if isinstance(inst.metadata, dict) else {})



def _holding_dto(
    ledger: Ledger,
    h: HoldingSummary,
    *,
    replay=None,
    reconcile_rows=(),
    pan: str | None = None,
    bucket: str | None = None,
    staleness_days=None,
    left_out=None,
    event_breakdown_map=None,
) -> HoldingDto:
    inst = ledger.instruments.get(h.instrument_id)
    xirr_reasons = list(h.xirr_left_out_reasons)
    xirr_note = h.xirr_note
    if CORPORATE_ACTION_SIDE in xirr_reasons:
        from chavanni.core.analytics.returns import returns_left_out

        scope_left = (
            left_out
            if left_out is not None
            else returns_left_out(ledger, replay, pan=pan, bucket=bucket)
        ).reasons.get(h.instrument_id, ())
        if CORPORATE_ACTION_SIDE not in scope_left:
            xirr_reasons = [
                code for code in xirr_reasons if code != CORPORATE_ACTION_SIDE
            ]
            xirr_note = left_out_note(xirr_reasons)
    return HoldingDto(
        instrument_id=h.instrument_id,
        isin=h.isin,
        amfi_code=h.amfi_code,
        ticker=h.ticker,
        name=h.name,
        kind=h.kind,
        bucket=h.bucket,
        amc=h.amc,
        category=h.category,
        sub_category=h.sub_category,
        plan_type=h.plan_type,
        sector=h.sector,
        market_cap=h.market_cap,
        ter=_s(h.ter),
        units=f"{h.units:.4f}",
        avg_cost=_s(h.avg_cost),
        cost_basis=_s(h.cost_basis),
        latest_price=_s(h.latest_price),
        price_date=h.price_date.isoformat() if h.price_date else None,
        price_source=h.price_source,
        market_value=_s(h.market_value),
        day_change=_s(h.day_change),
        day_change_pct=_s(h.day_change_pct, 1),
        unrealized_gain=_s(h.unrealized_gain),
        unrealized_gain_pct=_s(h.unrealized_gain_pct, 1),
        xirr_pct=_s(h.xirr_pct, 1),
        xirr_annualised=h.xirr_annualised,
        xirr_left_out_reasons=xirr_reasons,
        xirr_note=xirr_note,
        owner_pans=list(h.owner_pans),
        scheme_basis=h.scheme_basis,
        scheme_basis_source=h.scheme_basis_source,
        **_holding_quality(
            ledger,
            h,
            replay=replay,
            reconcile_rows=reconcile_rows,
            pan=pan,
            bucket=bucket,
            staleness_days=staleness_days,
            left_out=left_out,
            event_breakdown_map=event_breakdown_map,
        ),
        pending_bonus_units=_units_text(h.pending_bonus_units),
        pending_bonus_due_on=(
            h.pending_bonus_due_on.isoformat() if h.pending_bonus_due_on else None
        ),
        pending_bonus_note=h.pending_bonus_note,
        sgb_details=_sgb_details_for_instrument(inst),
        bonus_stripping_adjustment=_s(h.bonus_stripping_adjustment) or "0.00",
        tax_cost_basis=_s(h.tax_cost_basis),
        paid_avg_cost=_s(h.paid_avg_cost),
        paid_unrealized_gain=_s(h.paid_unrealized_gain),
        paid_unrealized_gain_pct=_s(h.paid_unrealized_gain_pct, 1),
        bonus_stripping_note=h.bonus_stripping_note,
    )


def _sold_out_holding(
    ledger: Ledger,
    instrument_id: int,
    sales: list[UnmatchedSale],
    *,
    pan: str | None = None,
    quality_note: str | None = UNMATCHED_SALE_NOTE,
    left_out_reasons: tuple[str, ...] = (),
) -> HoldingSummary:
    """Summary for the detail panel of an instrument that is fully sold out (no open units)."""
    inst = ledger.instruments[instrument_id]
    sold_out_class = scheme_class_on(ledger, instrument_id, ledger.as_of)
    if sales:
        account_ids = sorted({sale.account_id for sale in sales})
    else:
        account_ids = sorted(
            {
                ev.account_id
                for ev in ledger.listed_events
                if ev.instrument_id == instrument_id
                and (pan is None or ledger.accounts[ev.account_id].owner_pan == pan)
            }
        )
    owner_pans = tuple(
        sorted(
            {
                ledger.accounts[a].owner_pan
                for a in account_ids
                if a in ledger.accounts and ledger.accounts[a].owner_pan
            }
        )
    )
    return HoldingSummary(
        instrument_id=inst.id,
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
        units=ZERO,
        avg_cost=None,
        cost_basis=None,
        latest_price=None,
        price_date=None,
        price_source=None,
        prev_close=None,
        market_value=None,
        day_change=None,
        day_change_pct=None,
        unrealized_gain=None,
        unrealized_gain_pct=None,
        xirr_pct=None,
        xirr_annualised=True,
        account_ids=tuple(account_ids),
        owner_pans=owner_pans,
        scheme_basis=sold_out_class.basis,
        scheme_basis_source=sold_out_class.source,
        cost_known=True,
        acquired_known=True,
        cost_unknown_units=ZERO,
        quality_note=quality_note,
        unmatched_sales=tuple(sales),
        xirr_left_out_reasons=left_out_reasons,
    )


def overview_response(data, ledger: Ledger) -> OverviewResponse:
    """Build the Overview response DTO from the core calculation result."""
    from chavanni.core.analytics.overview import OverviewData

    assert isinstance(data, OverviewData)
    return OverviewResponse(
        as_of=data.as_of,
        scope_label=data.scope_label,
        net_worth=data.net_worth,
        total_invested=data.total_invested,
        total_gain=data.total_gain,
        total_gain_pct=data.total_gain_pct,
        bonus_stripping_adjustment=data.bonus_stripping_adjustment,
        day_change=data.day_change,
        day_change_pct=data.day_change_pct,
        day_change_holdings_count=data.day_change_holdings_count,
        day_change_dates=data.day_change_dates,
        twr_pct=data.twr_pct,
        twr_annualised=data.twr_annualised,
        benchmark_twr_pct=data.benchmark_twr_pct,
        xirr_pct=data.xirr_pct,
        xirr_annualised=data.xirr_annualised,
        xirr_multi_root_warning=data.xirr_multi_root_warning,
        lead_sentence=data.lead_sentence,
        freshness_chips=[
            FreshnessChipDto(
                source_kind=c.source_kind,
                label=c.label,
                last_date=c.last_date,
                age_days=c.age_days,
                stale=c.stale,
                last_checked_at=c.last_checked_at,
            )
            for c in data.freshness_chips
        ],
        allocation_rows=[
            AllocationRowDto(
                label=r.label,
                cost_basis=r.cost_basis,
                market_value=r.market_value,
                pct=r.pct,
                day_change=r.day_change,
                unrealized_gain=r.unrealized_gain,
                unrealized_gain_pct=r.unrealized_gain_pct,
                bonus_stripping_adjustment=r.bonus_stripping_adjustment,
                cost_unknown_count=r.cost_unknown_count,
                cost_unknown_value=r.cost_unknown_value,
                unpriced_count=r.unpriced_count,
                quality=_quality_dto(r.quality, pan_id=data.quality_pan_id),
            )
            for r in data.allocation_rows
        ],
        twr_series=[
            TwrPointDto(
                as_of=p.as_of,
                portfolio_value=p.portfolio_value,
                invested=p.invested,
                twr_pct=p.twr_pct,
                benchmark_pct=p.benchmark_pct,
            )
            for p in data.twr_series
        ],
        recent_events=[_event_dto(ledger, ev) for ev in data.recent_events],
        risk_notes=[
            RiskNoteDto(
                note_key=n.note_key,
                severity=n.severity,
                title=n.title,
                body=n.body,
                link_path=n.link_path,
                link_label=n.link_label,
            )
            for n in data.risk_notes
        ],
        holdings_count=data.holdings_count,
        asset_mix=[
            BreakdownSliceDto(label=s.label, value=s.value, pct=s.pct)
            for s in data.asset_mix
        ],
        market_cap_mix=[
            BreakdownSliceDto(label=s.label, value=s.value, pct=s.pct)
            for s in data.market_cap_mix
        ],
        sector_mix=[
            BreakdownSliceDto(label=s.label, value=s.value, pct=s.pct)
            for s in data.sector_mix
        ],
        top_holdings=[
            OverviewHoldingDto(
                instrument_id=h.instrument_id,
                name=h.name,
                kind=h.kind,
                market_value=h.market_value,
                cost_basis=h.cost_basis,
                weight_pct=h.weight_pct,
                unrealized_gain=h.unrealized_gain,
                unrealized_gain_pct=h.unrealized_gain_pct,
                day_change=h.day_change,
                day_change_pct=h.day_change_pct,
                pending_bonus_note=h.pending_bonus_note,
            )
            for h in data.top_holdings
        ],
        top_gainers=[
            OverviewHoldingDto(
                instrument_id=h.instrument_id,
                name=h.name,
                kind=h.kind,
                market_value=h.market_value,
                cost_basis=h.cost_basis,
                weight_pct=h.weight_pct,
                unrealized_gain=h.unrealized_gain,
                unrealized_gain_pct=h.unrealized_gain_pct,
                day_change=h.day_change,
                day_change_pct=h.day_change_pct,
                pending_bonus_note=h.pending_bonus_note,
            )
            for h in data.top_gainers
        ],
        top_losers=[
            OverviewHoldingDto(
                instrument_id=h.instrument_id,
                name=h.name,
                kind=h.kind,
                market_value=h.market_value,
                cost_basis=h.cost_basis,
                weight_pct=h.weight_pct,
                unrealized_gain=h.unrealized_gain,
                unrealized_gain_pct=h.unrealized_gain_pct,
                day_change=h.day_change,
                day_change_pct=h.day_change_pct,
                pending_bonus_note=h.pending_bonus_note,
            )
            for h in data.top_losers
        ],
        monthly_cashflows=[
            MonthlyCashflowDto(
                month_key=m.month_key,
                label=m.label,
                inflow=m.inflow,
                outflow=m.outflow,
                net=m.net,
                unclear=m.unclear,
                note=m.note,
            )
            for m in data.monthly_cashflows
        ],
        cost_unknown_count=data.cost_unknown_count,
        cost_unknown_value=data.cost_unknown_value,
        unpriced_count=data.unpriced_count,
        xirr_excluded_count=data.xirr_excluded_count,
        pending_bonus_note=data.pending_bonus_note,
        twr_excluded_count=data.twr_excluded_count,
        returns_left_out=[
            ReturnsLeftOutDto(code=code, label=label, count=count, twr=twr)
            for code, label, count, twr in data.returns_left_out
        ],
        net_worth_quality=_quality_dto(data.net_worth_quality, pan_id=data.quality_pan_id),
        day_change_quality=_quality_dto(data.day_change_quality, pan_id=data.quality_pan_id),
        invested_quality=_quality_dto(data.invested_quality, pan_id=data.quality_pan_id),
        gain_quality=_quality_dto(data.gain_quality, pan_id=data.quality_pan_id),
        xirr_quality=_quality_dto(data.xirr_quality, pan_id=data.quality_pan_id),
        twr_quality=_quality_dto(data.twr_quality, pan_id=data.quality_pan_id),
        price_dates=list(data.price_dates),
        statement_dates=dict(data.statement_dates),
        import_dates=dict(data.import_dates),
        look_through_dates=list(data.look_through_dates),
    )
