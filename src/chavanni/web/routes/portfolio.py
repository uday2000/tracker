"""Portfolio, holdings, events and instrument routes."""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Request,
)

from chavanni.core.account_labels import account_label as format_account_label
from chavanni.core.analytics.data_health import backup_state_stamp, build_data_health
from chavanni.core.analytics.overview import compute_overview
from chavanni.core.analytics.returns import (
    portfolio_totals,
    returns_left_out,
)
from chavanni.core.clock import today_ist
from chavanni.core.db.connect import write_tx
from chavanni.core.ingest.accounts import normalize_account_name
from chavanni.core.ingest.instrument_kind import kind_for_isin
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ledger import corporate_actions as corp_actions
from chavanni.core.ledger.engine import (
    compute_holdings,
    compute_reconcile,
    compute_unmatched_sales,
    has_scope_events,
    held_instrument_ids,
    indian_fy,
    load_ledger,
)
from chavanni.core.ledger.fmv_2018 import USER_SOURCE as FMV_USER_SOURCE
from chavanni.core.ledger.fmv_2018 import (
    fmv_2018_source_label,
    format_fmv_value,
)
from chavanni.core.ledger.isin_history import (
    clean_isin,
    instrument_group_ids,
    isin_map,
    resolve_isin_row,
    valid_isin_check_digit,
    valid_isin_format,
)
from chavanni.core.ledger.models import (
    ZERO,
    effective_instrument_kind,
)
from chavanni.core.ledger.mutations import (
    QUANTITY_REQUIRED_EVENT_TYPES,
    ShortfallRequiredError,
    check_new_shortfalls,
    custom_valuation_price,
    delete_events_info,
    edit_event,
    format_event_decimal,
    insert_manual_event,
    parse_event_date,
    parse_event_decimal,
    remove_instrument_events,
    unmatched_units_by_key,
    validate_custom_amount_present,
    validate_custom_event,
    validate_epf_amounts,
    validate_epf_opening_balance,
    validate_event_values,
)
from chavanni.core.ledger.quality import (
    UNITS_MISMATCH,
    event_quality,
    event_reason_breakdowns,
    figure_quality,
    fmv_2018_split_label,
    holding_quality,
    instrument_fmv_2018_applicable,
    mismatch_reasons,
    quality_payload,
    reasons_except,
    statement_display_amount,
)
from chavanni.core.ledger.save_keys import (
    SAVE_GONE_MESSAGE,
    SaveKeyConflict,
    SaveKeyGone,
    clean_save_key,
    find_action_row,
    find_event_rows,
    fingerprint_request_body,
    require_event_rows_active,
    with_save_meta,
)
from chavanni.core.log_redaction import redact_text
from chavanni.core.sgb import (
    clean_sgb_exchange_prices,
    tranche_for_isin,
)
from chavanni.core.tax.bonus_stripping import (
    statement_bonus_credit_prefills,
    statement_bonus_difference_notes,
)
from chavanni.web.auth import (
    require_full_session,
)
from chavanni.web.presenters import (
    _corporate_action_dtos,
    _display_event_amount,
    _event_dto,
    _event_quality,
    _holding_dto,
    _lot_figures,
    _pan_id_for,
    _preview_dto,
    _quality_dto,
    _s,
    _scope_pan,
    _sgb_details_dto,
    _sold_out_holding,
    _staleness_limits,
    _statement_fields,
    _units_text,
    _unmatched_sale_dto,
    _validate_note_key,
    overview_response,
)
from chavanni.web.routes.common import (
    DbDep,
    get_config,
    get_ledger_cache,
    schedule_price_refresh_if_needed,
    table_stamp,
)
from chavanni.web.schemas import (
    AccountDematChoiceDto,
    AccountDto,
    AccountFolioLinkDto,
    BonusCreditPrefillDto,
    BulkDeleteEventsRequest,
    BulkDeleteEventsResponse,
    CorporateActionDto,
    CorporateActionPreviewRequest,
    CorporateActionPreviewResponse,
    CorporateActionRequest,
    CorporateActionSavedResponse,
    CorporateActionUpdateRequest,
    DataHealthResponse,
    DeleteEventRequest,
    EventUpdateRequest,
    HoldingDetailResponse,
    HoldingDto,
    HoldingsSummaryResponse,
    InstrumentSearchDto,
    LotDto,
    ManualEventRequest,
    MetaResponse,
    NoteActionRequest,
    OverviewResponse,
    PanDto,
    PendingBonusDto,
    PricePointDto,
    RecentEventDto,
    RemoveInstrumentRequest,
    RemoveInstrumentResponse,
    SgbDetailsDto,
    SgbDetailsUpdateRequest,
    SqliteId,
    UnmatchedSaleDto,
    _check_sqlite_id,
)

log = logging.getLogger(__name__)


router = APIRouter()
actions_router = APIRouter()
notes_router = APIRouter()
search_router = APIRouter()

_PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_ALLOWED_MANUAL_KINDS = frozenset({"equity", "etf", "mutual_fund", "sgb", "epf", "ppf", "custom"})
_ALLOWED_MANUAL_EVENTS = frozenset(
    {
        "OPENING_LOT",
        "BUY",
        "SELL",
        "SWITCH_IN",
        "SWITCH_OUT",
        "REDEMPTION",
        "DIVIDEND",
        "DIVIDEND_REINVEST",
        "INTEREST",
        "CONTRIBUTION",
        "WITHDRAWAL",
        "TRANSFER_IN",
        "TRANSFER_OUT",
        "SGB_ISSUE",
        "RSU_VEST",
        "SWITCH_IN_MERGER",
        "SEGREGATION",
        "VALUATION",
    }
)


def _effective_kind_for_row(row: sqlite3.Row) -> str:
    """The instrument's effective kind from a full instrument row (stored kind + identifiers)."""
    return effective_instrument_kind(
        kind=str(row["kind"]),
        isin=clean_isin(row["isin"]) if row["isin"] else None,
        ticker=str(row["ticker"]) if row["ticker"] else None,
        name=str(row["name"]),
        category=str(row["category"]) if row["category"] else None,
        sub_category=str(row["sub_category"]) if row["sub_category"] else None,
        metadata=json.loads(row["metadata"] or "{}"),
    )


def _find_instrument_by_ticker(
    conn: sqlite3.Connection, ticker: str, kind: str
) -> sqlite3.Row | None:
    """Find an existing instrument by ticker, using effective kind for reclassified rows.

    Callers only use this when no ISIN was supplied (or the ISIN did not resolve): reusing a
    ticker match with a different ISIN would record the entry against the wrong holding.
    """
    direct = conn.execute(
        "SELECT * FROM instruments WHERE ticker = ? AND kind = ? ORDER BY id LIMIT 1",
        (ticker, kind),
    ).fetchone()
    if direct is not None:
        return direct
    candidates = conn.execute(
        "SELECT * FROM instruments WHERE ticker = ? AND kind != 'benchmark' ORDER BY id",
        (ticker,),
    ).fetchall()
    return next((row for row in candidates if _effective_kind_for_row(row) == kind), None)

def _draft_from(body: CorporateActionRequest) -> corp_actions.ActionDraft:
    try:
        return corp_actions.parse_draft(
            instrument_id=body.instrument_id,
            action_kind=body.action_kind,
            ex_date=body.ex_date,
            record_date=body.record_date,
            allotment_date=body.allotment_date,
            ratio_num=body.ratio_num,
            ratio_den=body.ratio_den,
            retained_cost_pct=body.retained_cost_pct,
            new_cost_pct=body.new_cost_pct,
            new_instrument_id=body.new_instrument_id,
            new_isin=body.new_isin,
            new_name=body.new_name,
            cash_consideration=body.cash_consideration,
            other_consideration=body.other_consideration,
            consideration=body.consideration,
        )
    except corp_actions.CorporateActionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/meta", response_model=MetaResponse, tags=["portfolio"])
def get_meta(request: Request, conn: DbDep) -> MetaResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    pans = [
        PanDto(
            pan=r["pan"],
            pan_id=r["pan_id"],
            label=redact_text(str(r["label"])),
            is_primary=bool(r["is_primary"]),
        )
        for r in conn.execute("SELECT * FROM pans ORDER BY is_primary DESC, label ASC")
    ]
    from chavanni.core.ledger.account_links import account_links, account_role
    ledger_cache = get_ledger_cache(request)
    ledger = ledger_cache.get()
    links = account_links(ledger)
    account_rows = conn.execute(
        "SELECT * FROM accounts WHERE status = 'active' ORDER BY institution, external_id"
    ).fetchall()
    accounts = []
    for r in account_rows:
        model = ledger.accounts.get(int(r["id"]))
        link_info = links.info(int(r["id"])) if model is not None else None
        broker = model is not None and account_role(model) == "broker"
        accounts.append(
            AccountDto(
                id=r["id"],
                kind=r["kind"],
                institution=r["institution"],
                external_id=r["external_id"],
                owner_pan=r["owner_pan"],
                status=r["status"],
                settles_into_account_id=link_info.demat_id if broker and link_info else None,
                settles_into_label=(
                    "A demat that isn't in Chavanni"
                    if broker and link_info and link_info.source == "outside"
                    else links.label(link_info.demat_id)
                    if broker and link_info and link_info.demat_id is not None
                    else None
                ),
                settles_into_source=link_info.source if broker and link_info else None,
                demat_choices=[
                    AccountDematChoiceDto(account_id=a_id, label=links.label(a_id))
                    for a_id in (links.holder_demats(int(r["id"])) if broker else ())
                ],
                stored_link_account_id=(
                    ledger.account_links.get(int(r["id"])) if broker else None
                ),
                stored_link_outside_demat=bool(
                    broker
                    and int(r["id"]) in ledger.account_links
                    and ledger.account_links[int(r["id"])] is None
                ),
                proven_link_account_id=(
                    links.proven_demat(int(r["id"])) if broker else None
                ),
                proven_link_label=(
                    links.label(proven)
                    if broker and (proven := links.proven_demat(int(r["id"]))) is not None
                    else None
                ),
                folio_links=[
                    AccountFolioLinkDto(
                        instrument_id=iid,
                        instrument_name=(
                            ledger.instruments[iid].name
                            if iid in ledger.instruments
                            else str(iid)
                        ),
                        folio_choices=[
                            AccountDematChoiceDto(account_id=fid, label=links.label(fid))
                            for fid in folio_ids
                        ],
                        settles_into_folio_account_id=links.folio_of(int(r["id"]), iid),
                        settles_into_folio_label=(
                            links.label(active)
                            if (active := links.folio_of(int(r["id"]), iid)) is not None
                            else None
                        ),
                        stored_folio_account_id=links.stored_folio(int(r["id"]), iid),
                        separate_units=links.folio_separate(int(r["id"]), iid),
                        blocked=links.folio_choice_blocked(int(r["id"]), iid),
                        blocked_reason=links.folio_choice_block_reason(int(r["id"]), iid),
                    )
                    for iid, folio_ids in (
                        links.folio_pairs(int(r["id"])) if broker else ()
                    )
                ],
            )
        )
    today = today_ist()
    cur_fy = indian_fy(today)
    cur_yr = int(cur_fy.split("-")[0])
    # Every year back to the first recorded transaction, and at least the last five.
    first = conn.execute(
        """
        SELECT MIN(le.trade_date) AS d FROM ledger_events le
        JOIN accounts a ON a.id = le.account_id
        WHERE le.event_type != 'REVERSAL' AND a.status != 'superseded'
          AND NOT EXISTS (
              SELECT 1 FROM ledger_events rev
              WHERE rev.event_type = 'REVERSAL' AND rev.related_event_id = le.id
          )
        """
    ).fetchone()["d"]
    first_yr = cur_yr - 4
    if first:
        first_yr = min(first_yr, int(indian_fy(date.fromisoformat(first)).split("-")[0]))
    fys = [f"{y}-{(y + 1) % 100:02d}" for y in range(cur_yr, first_yr - 1, -1)]
    controller = request.app.state.data_mode
    return MetaResponse(
        pans=pans,
        accounts=accounts,
        available_fys=fys,
        current_fy=cur_fy,
        as_of=today.isoformat(),
        data_mode=controller.current_mode(),
        corporate_action_allotment_lead_days=corp_actions.MAX_ALLOTMENT_LEAD_DAYS,
        ledger_version=ledger_cache.version(),
    )


@router.get("/api/overview", response_model=OverviewResponse, tags=["portfolio"])
def get_overview(
    request: Request,
    conn: DbDep,
    pan_id: str | None = Query(default=None),
    bucket: str = Query(default="all"),
    period: str = Query(default="ALL"),
) -> OverviewResponse:
    cfg = get_config(request)
    ledger_cache = get_ledger_cache(request)
    require_full_session(request, conn, cfg)
    pan = _scope_pan(conn, pan_id)
    today = today_ist()
    ledger = ledger_cache.get(today)
    def key_fn():
        return (
            "overview",
            pan,
            bucket,
            period,
            today.isoformat(),
            table_stamp(conn, ("app_settings", "dismissed_notes", "job_runs")),
            tuple(sorted(cfg.staleness_days.items())),
        )

    key = key_fn()
    data = ledger_cache.derived(
        ledger,
        key,
        lambda: compute_overview(
            ledger,
            conn,
            cfg,
            pan=pan,
            bucket=bucket,
            period=period,
            today=today,
            replay=ledger_cache.replay(ledger),
        ),
        key_check=key_fn,
    )
    return overview_response(data, ledger)


@router.get("/api/data-health", response_model=DataHealthResponse, tags=["portfolio"])
def get_data_health(
    request: Request,
    conn: DbDep,
    pan_id: str | None = Query(default=None),
    bucket: str = Query(default="all"),
) -> DataHealthResponse:
    cfg = get_config(request)
    ledger_cache = get_ledger_cache(request)
    require_full_session(request, conn, cfg)
    pan = _scope_pan(conn, pan_id)
    today = today_ist()
    ledger = ledger_cache.get(today)
    pan_id_value = _pan_id_for(ledger, pan)
    def key_fn():
        return (
            "data-health",
            pan,
            bucket,
            today.isoformat(),
            table_stamp(
                conn,
                ("app_settings", "job_runs", "price_feed_candidates", "candidate_instruments"),
            ),
            backup_state_stamp(conn, cfg),
            tuple(sorted(cfg.staleness_days.items())),
        )

    key = key_fn()
    payload = ledger_cache.derived(
        ledger,
        key,
        lambda: build_data_health(
            ledger,
            conn,
            cfg,
            pan=pan,
            pan_id=pan_id_value,
            bucket=bucket,
            family_scope="Family",
            today=today,
            replay=ledger_cache.replay(ledger),
        ),
        key_check=key_fn,
    )
    return DataHealthResponse(**payload)


def _scope_holdings(ledger_cache, ledger, pan: str | None, bucket: str):
    """Share the core holdings calculation across holdings, lots and summary on one snapshot."""
    pan_key = pan or None
    bucket_key = bucket or "all"
    key = ("holdings-core", pan_key, bucket_key)
    return ledger_cache.derived(
        ledger,
        key,
        lambda: compute_holdings(
            ledger,
            ledger_cache.replay(ledger),
            pan=pan_key,
            bucket=bucket_key,
        ),
    )


@router.get("/api/holdings", response_model=list[HoldingDto], tags=["portfolio"])
def get_holdings(
    request: Request,
    conn: DbDep,
    pan_id: str | None = Query(default=None),
    bucket: str = Query(default="all"),
) -> list[HoldingDto]:
    cfg = get_config(request)
    ledger_cache = get_ledger_cache(request)
    require_full_session(request, conn, cfg)
    pan = _scope_pan(conn, pan_id)
    ledger = ledger_cache.get()
    staleness = _staleness_limits(conn, cfg)

    def key_check():
        return ("holdings", pan, bucket, tuple(sorted(_staleness_limits(conn, cfg).items())))

    key = ("holdings", pan, bucket, tuple(sorted(staleness.items())))

    def build() -> list[HoldingDto]:
        rep = ledger_cache.replay(ledger)
        rows = _scope_holdings(ledger_cache, ledger, pan, bucket)
        rec_rows = compute_reconcile(ledger, pan=pan or None, bucket=bucket)
        left_out = returns_left_out(ledger, rep, pan=pan or None, bucket=bucket) if rows else None
        breakdowns = (
            event_reason_breakdowns(
                ledger, rep, pan=pan or None, bucket=bucket, left_out=left_out
            )
            if rows
            else None
        )
        return [
            _holding_dto(
                ledger,
                h,
                replay=rep,
                reconcile_rows=rec_rows,
                pan=pan or None,
                bucket=bucket,
                staleness_days=staleness,
                left_out=left_out,
                event_breakdown_map=breakdowns,
            )
            for h in rows
        ]

    return ledger_cache.derived(ledger, key, build, key_check=key_check)


@router.get("/api/holdings/summary", response_model=HoldingsSummaryResponse, tags=["portfolio"])
def get_holdings_summary(
    request: Request,
    conn: DbDep,
    pan_id: str | None = Query(default=None),
    bucket: str = Query(default="all"),
) -> HoldingsSummaryResponse:
    """Quality of the Holdings ribbon totals, from the same model/table as Overview."""
    cfg = get_config(request)
    ledger_cache = get_ledger_cache(request)
    require_full_session(request, conn, cfg)
    pan = _scope_pan(conn, pan_id)
    ledger = ledger_cache.get()
    staleness = _staleness_limits(conn, cfg)

    def key_check():
        return (
            "holdings-summary",
            pan,
            bucket,
            tuple(sorted(_staleness_limits(conn, cfg).items())),
        )

    key = ("holdings-summary", pan, bucket, tuple(sorted(staleness.items())))

    def build() -> HoldingsSummaryResponse:
        rep = ledger_cache.replay(ledger)
        rows = _scope_holdings(ledger_cache, ledger, pan, bucket)
        rec_rows = compute_reconcile(ledger, pan=pan or None, bucket=bucket)
        left_out = returns_left_out(ledger, rep, pan=pan or None, bucket=bucket) if rows else None
        breakdowns = (
            event_reason_breakdowns(
                ledger, rep, pan=pan or None, bucket=bucket, left_out=left_out
            )
            if rows
            else None
        )
        hq = {
            h.instrument_id: holding_quality(
                ledger,
                h,
                replay=rep,
                reconcile_rows=rec_rows,
                pan=pan or None,
                bucket=bucket,
                staleness_days=staleness,
                left_out=left_out,
                event_breakdown_map=breakdowns,
            )
            for h in rows
        }
        tot = portfolio_totals(ledger, rows, pan=pan or None, bucket=bucket, replay=rep)
        mismatches = mismatch_reasons(ledger, rec_rows, pan=pan or None)
        has_events = has_scope_events(ledger, pan=pan or None, bucket=bucket)
        is_empty = not rows and not has_events and not mismatches
        parts = reasons_except(hq.values(), {UNITS_MISMATCH}) + mismatches
        pid = _pan_id_for(ledger, pan)
        return HoldingsSummaryResponse(
            invested_quality=_quality_dto(
                figure_quality(
                    "invested",
                    hq.values(),
                    figure_known=tot.invested is not None,
                    empty=is_empty,
                    pan_id=pid,
                ),
                pan_id=pid,
            ),
            market_value_quality=_quality_dto(
                figure_quality(
                    "net_worth",
                    parts,
                    figure_known=tot.net_worth is not None,
                    empty=is_empty,
                    pan_id=pid,
                ),
                pan_id=pid,
            ),
            gain_quality=_quality_dto(
                figure_quality(
                    "unrealized_gain",
                    parts,
                    figure_known=tot.gain is not None,
                    empty=is_empty,
                    pan_id=pid,
                ),
                pan_id=pid,
            ),
        )

    return ledger_cache.derived(ledger, key, build, key_check=key_check)


@router.get("/api/unmatched-sales", response_model=list[UnmatchedSaleDto], tags=["portfolio"])
def get_unmatched_sales(
    request: Request,
    conn: DbDep,
    pan_id: str | None = Query(default=None),
    bucket: str = Query(default="all"),
) -> list[UnmatchedSaleDto]:
    cfg = get_config(request)
    ledger_cache = get_ledger_cache(request)
    require_full_session(request, conn, cfg)
    pan = _scope_pan(conn, pan_id)
    ledger = ledger_cache.get()
    key = ("unmatched-sales", pan, bucket)
    return ledger_cache.derived(
        ledger,
        key,
        lambda: [
            _unmatched_sale_dto(s)
            for s in compute_unmatched_sales(
                ledger,
                ledger_cache.replay(ledger),
                pan=pan or None,
                bucket=bucket,
            )
        ],
    )


@router.get("/api/holdings/{instrument_id}", response_model=HoldingDetailResponse, tags=["portfolio"])
def get_holding_detail(
    instrument_id: SqliteId,
    request: Request,
    conn: DbDep,
    pan_id: str | None = Query(default=None),
) -> HoldingDetailResponse:
    cfg = get_config(request)
    ledger_cache = get_ledger_cache(request)
    require_full_session(request, conn, cfg)
    pan = _scope_pan(conn, pan_id)
    ledger = ledger_cache.get()
    if instrument_id not in ledger.instruments:
        raise HTTPException(status_code=404, detail="Instrument not found.")
    staleness = _staleness_limits(conn, cfg)

    def key_check():
        return (
            "holding-detail",
            pan,
            instrument_id,
            tuple(sorted(_staleness_limits(conn, cfg).items())),
        )

    key = (
        "holding-detail",
        pan,
        instrument_id,
        tuple(sorted(staleness.items())),
    )

    def build() -> HoldingDetailResponse:
        rep = ledger_cache.replay(ledger)
        rec_rows = compute_reconcile(ledger, pan=pan or None)
        hs = [
            h
            for h in _scope_holdings(ledger_cache, ledger, pan, "all")
            if h.instrument_id == instrument_id
        ]
        if hs:
            h = hs[0]
        else:
            sales = [
                s
                for s in compute_unmatched_sales(ledger, rep, pan=pan or None)
                if s.instrument_id == instrument_id
            ]
            left_out = returns_left_out(
                ledger, rep, pan=pan or None, instrument_id=instrument_id
            ).reasons.get(instrument_id, ())
            if sales:
                h = _sold_out_holding(
                    ledger, instrument_id, sales, pan=pan, left_out_reasons=left_out
                )
            elif any(
                m.instrument_id == instrument_id
                and (pan is None or m.owner_pan == pan)
                for m in rep.closed_matches
            ) or any(
                ev.instrument_id == instrument_id
                and (
                    pan is None
                    or (
                        (acc := ledger.accounts.get(ev.account_id)) is not None
                        and acc.owner_pan == pan
                    )
                )
                for ev in ledger.listed_events
            ):
                # Fully sold out with matched sales, or an emptied cash-ledger fund (EPF/PPF with
                # a full withdrawal): reachable so its events and tax class can still be opened.
                h = _sold_out_holding(
                    ledger,
                    instrument_id,
                    [],
                    pan=pan,
                    quality_note=None,
                    left_out_reasons=left_out,
                )
            else:
                raise HTTPException(
                    status_code=404,
                    detail="No active holding for this instrument in current scope.",
                )
        cur_px = h.latest_price
        held_ids = held_instrument_ids(rep, pan=pan or None)
        lots_out: list[LotDto] = []
        for lot in rep.open_lots:
            if lot.instrument_id != instrument_id or instrument_id not in held_ids:
                continue
            if lot.remaining_units <= ZERO:
                continue
            if pan and lot.owner_pan != pan:
                continue
            acc = ledger.accounts[lot.account_id]
            lots_out.append(
                LotDto(
                    lot_id=lot.lot_id,
                    account_id=lot.account_id,
                    account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                    owner_pan=lot.owner_pan,
                    instrument_id=instrument_id,
                    instrument_name=h.name,
                    isin=h.isin,
                    kind=h.kind,
                    event_type=lot.event_type,
                    original_units=f"{lot.original_units:.4f}",
                    remaining_units=f"{lot.remaining_units:.4f}",
                    **_lot_figures(
                        ledger,
                        lot,
                        h.scheme_basis,
                        cur_px,
                        price_date=h.price_date,
                        kind=h.kind,
                        price_source=h.price_source,
                        staleness_days=staleness,
                    ),
                )
            )

        evs_out: list[RecentEventDto] = []
        for ev in reversed(ledger.listed_events):
            if ev.instrument_id != instrument_id:
                continue
            ev = ledger.settlement_remainders.get(ev.id, ev)
            acc = ledger.accounts[ev.account_id]
            if pan and acc.owner_pan != pan:
                continue
            evs_out.append(
                RecentEventDto(
                    id=ev.id,
                    trade_date=ev.trade_date.isoformat(),
                    event_type=ev.event_type,
                    instrument_id=instrument_id,
                    instrument_name=h.name,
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
            )

        px_hist = [
            PricePointDto(
                as_of=p.as_of.isoformat(),
                price=_s(p.price) or "0.00",
                source=p.source,
                sgb_price_estimated=p.sgb_price_estimated,
            )
            for p in ledger.prices_by_inst.get(instrument_id, [])[-120:]
        ]
        cas = _corporate_action_dtos(
            conn,
            ledger,
            instrument_id,
            pan or None,
            include_history=False,
            effects=rep.corporate_action_effects,
        )
        pending: list[PendingBonusDto] = []
        whole = corp_actions.is_whole_unit_kind(ledger.instruments[instrument_id].effective_kind)
        for due in rep.pending_bonus_credits:
            acc = ledger.accounts.get(due.account_id)
            if due.instrument_id != instrument_id or acc is None:
                continue
            if pan and acc.owner_pan != pan:
                continue
            pending.append(
                PendingBonusDto(
                    account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                    action_id=due.action_id,
                    units=_units_text(due.credited_units),
                    due_on=due.credited_on.isoformat(),
                    note=corp_actions.pending_bonus_note(due, whole_units=whole),
                    bonus_stripping_adjustment=_s(due.bonus_stripping_adjustment) or "0.00",
                    bonus_stripping_note=due.bonus_stripping_note,
                )
            )
        fmv18 = ledger.nav_2018.get(instrument_id)
        prefill_dtos: list[BonusCreditPrefillDto] = []
        for prefill in statement_bonus_credit_prefills(
            ledger, rep, instrument_id=instrument_id, pan=pan or None
        ):
            prefill_dtos.append(
                BonusCreditPrefillDto(
                    credit_date=prefill.credit_date.isoformat(),
                    ex_date=prefill.ex_date.isoformat() if prefill.ex_date else "",
                    record_date=(
                        prefill.record_date.isoformat() if prefill.record_date else None
                    ),
                    allotment_date=prefill.allotment_date.isoformat(),
                    ratio_num=prefill.ratio_num,
                    ratio_den=prefill.ratio_den,
                    units=_units_text(prefill.units),
                    account_labels=[
                        format_account_label(ledger.accounts[aid].institution, ledger.accounts[aid].external_id, ledger.accounts[aid].kind)
                        for aid in prefill.account_ids
                        if aid in ledger.accounts
                    ],
                )
            )
        fmv18_source = ledger.nav_2018_source.get(instrument_id) if fmv18 is not None else None
        bonus_notes = statement_bonus_difference_notes(
            ledger, rep, pan=pan or None
        )

        return HoldingDetailResponse(
            holding=_holding_dto(
                ledger,
                h,
                replay=rep,
                reconcile_rows=rec_rows,
                pan=pan or None,
                staleness_days=staleness,
            ),
            lots=lots_out,
            events=evs_out,
            price_history=px_hist,
            corporate_actions=cas,
            pending_bonus=pending,
            bonus_credit_prefills=prefill_dtos,
            bonus_credit_notes=bonus_notes,
            fmv_2018_01_31=format_fmv_value(fmv18) if fmv18 is not None else None,
            fmv_2018_source=fmv18_source,
            fmv_2018_source_label=fmv_2018_source_label(fmv18_source),
            fmv_2018_entered_by_user=fmv18_source == FMV_USER_SOURCE,
            fmv_2018_applicable=instrument_fmv_2018_applicable(ledger, rep, instrument_id),
            fmv_2018_split=fmv_2018_split_label(ledger, instrument_id),
        )

    return ledger_cache.derived(ledger, key, build, key_check=key_check)


@router.patch(
    "/api/instruments/{instrument_id}/sgb-details",
    response_model=SgbDetailsDto,
    tags=["portfolio"],
)
def patch_sgb_details(
    instrument_id: SqliteId,
    body: SgbDetailsUpdateRequest,
    request: Request,
    conn: DbDep,
) -> SgbDetailsDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    row = conn.execute(
        "SELECT id, kind, isin, metadata FROM instruments WHERE id = ?", (instrument_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Instrument not found.")
    if str(row["kind"]) != "sgb":
        raise HTTPException(
            status_code=400, detail="SGB issue details apply only to Sovereign Gold Bonds."
        )
    isin = str(row["isin"]).strip().upper() if row["isin"] else None
    if tranche_for_isin(isin) is not None:
        raise HTTPException(
            status_code=400,
            detail=(
                "This ISIN's issue details come from the built-in SGB table and can't be "
                "changed. The table has the issue date, maturity date, nominal issue price "
                "and coupon."
            ),
        )
    try:
        metadata = json.loads(row["metadata"] or "{}")
    except (TypeError, ValueError):
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    try:
        date_re = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", re.ASCII)
        for field, label in (
            ("issue_date", "issue date"),
            ("maturity_date", "maturity date"),
        ):
            value = getattr(body, field)
            if value is None:
                continue
            text = str(value).strip()
            if not text:
                metadata.pop(field, None)
                continue
            if not date_re.match(text):
                raise ValueError(f"The {label} must be YYYY-MM-DD.")
            try:
                parsed_date = date.fromisoformat(text)
            except ValueError as exc:
                raise ValueError(f"The {label} must be a valid date in YYYY-MM-DD.") from exc
            metadata[field] = parsed_date.isoformat()
        for field, label in (("face_value", "face value"), ("coupon_pct", "coupon percent")):
            value = getattr(body, field)
            if value is None:
                continue
            text = str(value).strip()
            if not text:
                metadata.pop(field, None)
                continue
            parsed_dec = parse_event_decimal(label, text)
            if parsed_dec < ZERO:
                raise ValueError(f"The {label} can't be negative.")
            if field == "face_value" and parsed_dec == ZERO:
                raise ValueError("The face value must be more than 0.")
            if field == "coupon_pct" and parsed_dec > Decimal("20"):
                raise ValueError("The coupon percent can't be more than 20.")
            metadata[field] = format(parsed_dec, "f")
        issue_s = metadata.get("issue_date")
        maturity_s = metadata.get("maturity_date")
        if issue_s and maturity_s:
            if date.fromisoformat(str(issue_s)) >= date.fromisoformat(str(maturity_s)):
                raise ValueError("The issue date must be before the maturity date.")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    with write_tx(conn):
        conn.execute(
            "UPDATE instruments SET metadata = ? WHERE id = ?",
            (json.dumps(metadata, sort_keys=True), instrument_id),
        )
    return _sgb_details_dto(isin, metadata)


@router.get("/api/lots", response_model=list[LotDto], tags=["portfolio"])
def get_lots(
    request: Request,
    conn: DbDep,
    pan_id: str | None = Query(default=None),
    bucket: str = Query(default="all"),
) -> list[LotDto]:
    cfg = get_config(request)
    ledger_cache = get_ledger_cache(request)
    require_full_session(request, conn, cfg)
    pan = _scope_pan(conn, pan_id)
    ledger = ledger_cache.get()
    staleness = _staleness_limits(conn, cfg)

    def key_check():
        return ("lots", pan, bucket, tuple(sorted(_staleness_limits(conn, cfg).items())))

    key = ("lots", pan, bucket, tuple(sorted(staleness.items())))

    def build() -> list[LotDto]:
        rep = ledger_cache.replay(ledger)
        holdings_map = {
            h.instrument_id: h
            for h in _scope_holdings(ledger_cache, ledger, pan, bucket)
        }
        out: list[LotDto] = []
        for lot in rep.open_lots:
            if pan and lot.owner_pan != pan:
                continue
            if lot.remaining_units <= ZERO:
                continue
            h = holdings_map.get(lot.instrument_id)
            if h is None:
                continue
            acc = ledger.accounts[lot.account_id]
            out.append(
                LotDto(
                    lot_id=lot.lot_id,
                    account_id=lot.account_id,
                    account_label=format_account_label(acc.institution, acc.external_id, acc.kind),
                    owner_pan=lot.owner_pan,
                    instrument_id=lot.instrument_id,
                    instrument_name=h.name,
                    isin=h.isin,
                    kind=h.kind,
                    event_type=lot.event_type,
                    original_units=f"{lot.original_units:.4f}",
                    remaining_units=f"{lot.remaining_units:.4f}",
                    **_lot_figures(
                        ledger,
                        lot,
                        h.scheme_basis,
                        h.latest_price,
                        price_date=h.price_date,
                        kind=h.kind,
                        price_source=h.price_source,
                        staleness_days=staleness,
                    ),
                )
            )
        # Lots with an unknown purchase date sort by the date they were recorded.
        out.sort(key=lambda r: (r.acq_date or r.recorded_on or "", r.instrument_name))
        return out

    return ledger_cache.derived(ledger, key, build, key_check=key_check)


@router.get("/api/events", response_model=list[RecentEventDto], tags=["portfolio"])
def get_events(
    request: Request,
    conn: DbDep,
    pan_id: str | None = Query(default=None),
    bucket: str = Query(default="all"),
    limit: int = Query(default=1000, ge=1, le=5000),
) -> list[RecentEventDto]:
    cfg = get_config(request)
    ledger_cache = get_ledger_cache(request)
    require_full_session(request, conn, cfg)
    pan = _scope_pan(conn, pan_id)
    ledger = ledger_cache.get()
    key = ("events", pan, bucket, limit)

    def build() -> list[RecentEventDto]:
        out: list[RecentEventDto] = []
        for ev in reversed(ledger.listed_events):
            ev = ledger.settlement_remainders.get(ev.id, ev)
            acc = ledger.accounts[ev.account_id]
            inst = ledger.instruments[ev.instrument_id]
            if pan and acc.owner_pan != pan:
                continue
            if not inst.matches_bucket(bucket):
                continue
            out.append(
                RecentEventDto(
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
            )
            if len(out) >= limit:
                break
        return out

    return ledger_cache.derived(ledger, key, build)


@router.patch("/api/events/{event_id}", response_model=RecentEventDto, tags=["portfolio"])
def patch_event(
    event_id: str,
    body: EventUpdateRequest,
    request: Request,
    conn: DbDep,
) -> RecentEventDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        event_id_int = _check_sqlite_id(event_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=f"Active event #{event_id} not found.") from exc
    if event_id_int <= 0:
        raise HTTPException(status_code=404, detail=f"Active event #{event_id} not found.")
    event_id = event_id_int
    try:
        save_key = clean_save_key(body.save_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    save_fp = fingerprint_request_body(body) if save_key else None
    ledger = load_ledger(conn)
    if save_key:
        try:
            prior = find_event_rows(conn, save_key, save_fp or "")
        except SaveKeyConflict as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if prior:
            prior_id = int(prior[0]["id"])
            active = next((ev for ev in ledger.listed_events if ev.id == prior_id), None)
            if active is not None:
                return _event_dto(ledger, active)
            raise HTTPException(
                status_code=409,
                detail="That entry was already changed or deleted; repeating this form won't add it again.",
            )
    shown = next((ev for ev in ledger.listed_events if ev.id == event_id), None)
    patch_quantity = body.quantity
    patch_amount = body.amount
    display_units = None
    if (
        shown is not None
        and shown.event_type == "OPENING_LOT"
        and shown.statement_units is not None
    ):
        shown_units = abs(shown.quantity)
        display_units = shown_units
        if patch_amount is not None and body.cost_known is not True:
            # The screen shows the amount for the units this balance adds. Sending that amount
            # back unchanged is a no-op, not a change to the stored full statement amount.
            try:
                sent_amt = parse_event_decimal("amount", patch_amount)
            except ValueError:
                sent_amt = None
            shown_amt = statement_display_amount(
                shown.statement_units, shown_units, shown.amount
            )
            if sent_amt is not None and sent_amt == shown_amt:
                patch_amount = None
        if (
            patch_quantity is not None
            and (body.event_type is None or body.event_type.strip().upper() == "OPENING_LOT")
        ):
            # The screen shows the units this statement balance adds. Sending that number back
            # means "unchanged": keep the stored statement balance Q so the replay still explains
            # the same units. A different added number is saved as Q = added + already explained.
            try:
                sent_qty = parse_event_decimal("quantity", patch_quantity)
            except ValueError:
                sent_qty = None
            if sent_qty is not None:
                display_units = sent_qty
                if sent_qty == shown_units:
                    patch_quantity = None
                else:
                    explained = shown.statement_explained or ZERO
                    patch_quantity = str(sent_qty + explained)
    try:
        updated = edit_event(
            conn,
            event_id,
            event_type=body.event_type,
            trade_date=body.trade_date,
            quantity=patch_quantity,
            price=body.price,
            amount=patch_amount,
            fees=body.fees,
            cost_known=body.cost_known,
            acquired_on=body.acquired_on,
            display_units=display_units,
            employee_amount=body.employee_amount,
            employer_amount=body.employer_amount,
            taxable_corpus=body.taxable_corpus,
            confirm_shortfall=body.confirm_shortfall,
            save_key=save_key,
            save_fingerprint=save_fp,
        )
    except KeyError as exc:
        detail = str(exc.args[0]) if exc.args else str(exc)
        existed = conn.execute(
            "SELECT 1 FROM ledger_events WHERE id = ?", (event_id,)
        ).fetchone()
        if existed is not None:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Entry #{event_id} was changed or deleted in another tab. "
                    "Reload the page and check the entry before editing it again."
                ),
            ) from exc
        raise HTTPException(status_code=404, detail=detail) from exc
    except ShortfallRequiredError as exc:
        raise HTTPException(status_code=409, detail=exc.detail()) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    schedule_price_refresh_if_needed(cfg, conn)
    updated = dict(updated)
    after = load_ledger(conn)
    updated_id = int(updated["id"])
    fresh = next((ev for ev in after.listed_events if ev.id == updated_id), None)
    source_event = after.source_events.get(updated_id)
    ev = fresh or source_event
    if fresh is not None:
        return _event_dto(after, fresh)
    if ev is not None:
        acc = after.accounts.get(ev.account_id)
        updated["quality"] = quality_payload(
            event_quality(after, ev, pan_id=_pan_id_for(after, acc.owner_pan if acc else None)),
            pan_id=_pan_id_for(after, acc.owner_pan if acc else None),
            instrument_id=ev.instrument_id,
        )
    return RecentEventDto(**updated)


@router.delete("/api/events/{event_id}", response_model=BulkDeleteEventsResponse, tags=["portfolio"])
def remove_single_event(
    event_id: str,
    request: Request,
    conn: DbDep,
    confirm_shortfall: bool = Query(default=False),
    body: DeleteEventRequest | None = None,
) -> BulkDeleteEventsResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        event_id_int = _check_sqlite_id(event_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=f"Active event #{event_id} not found.") from exc
    if event_id_int <= 0:
        raise HTTPException(status_code=404, detail=f"Active event #{event_id} not found.")
    event_id = event_id_int
    confirm = bool(
        (body.confirm_shortfall if body is not None else False) or confirm_shortfall
    )
    try:
        cnt, change_ids = delete_events_info(conn, [event_id], confirm_shortfall=confirm)
    except ShortfallRequiredError as exc:
        raise HTTPException(status_code=409, detail=exc.detail()) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if cnt == 0:
        raise HTTPException(status_code=404, detail=f"Active event #{event_id} not found.")
    message = (
        None
    )
    return BulkDeleteEventsResponse(reversed_events=cnt, message=message)


@router.post("/api/events/bulk-delete", response_model=BulkDeleteEventsResponse, tags=["portfolio"])
def bulk_remove_events(
    body: BulkDeleteEventsRequest,
    request: Request,
    conn: DbDep,
) -> BulkDeleteEventsResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        cnt, change_ids = delete_events_info(
            conn,
            body.event_ids,
            reason=body.reason,
            confirm_shortfall=body.confirm_shortfall,
        )
    except ShortfallRequiredError as exc:
        raise HTTPException(status_code=409, detail=exc.detail()) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    message = (
        None
    )
    return BulkDeleteEventsResponse(reversed_events=cnt, message=message)



def _keep_unchanged_new_company(conn: sqlite3.Connection, row: sqlite3.Row, payload: dict) -> None:
    """Keep the saved new company when an edit leaves its ISIN as it is.

    Looking the ISIN up again would give the other side of an ISIN link made after the action.
    """
    if row["new_instrument_id"] is None or payload.get("new_instrument_id") is not None:
        return
    target = conn.execute(
        "SELECT isin FROM instruments WHERE id = ?", (row["new_instrument_id"],)
    ).fetchone()
    requested = clean_isin(payload.get("new_isin"))
    if target is not None and requested and requested == clean_isin(target["isin"]):
        payload["new_instrument_id"] = row["new_instrument_id"]


@router.post(
    "/api/instruments/{instrument_id}/remove",
    response_model=RemoveInstrumentResponse,
    tags=["portfolio"],
)
def remove_instrument(
    instrument_id: SqliteId,
    body: RemoveInstrumentRequest,
    request: Request,
    conn: DbDep,
) -> RemoveInstrumentResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        res = remove_instrument_events(
            conn,
            instrument_id,
            pan=body.pan,
            ignore_future_imports=body.ignore_future_imports,
            clear_snapshots=body.clear_snapshots,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RemoveInstrumentResponse(**res)


@actions_router.post("/api/manual-events", tags=["portfolio"])
def add_manual_event(body: ManualEventRequest, request: Request, conn: DbDep) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        save_key = clean_save_key(body.save_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    save_fp = fingerprint_request_body(body) if save_key else None
    now = datetime.now(UTC).isoformat()
    pan = body.pan.strip().upper()
    if not _PAN_RE.match(pan):
        raise HTTPException(status_code=400, detail="PAN must match format ABCDE1234F.")
    kind = body.kind.strip().lower()
    if kind not in _ALLOWED_MANUAL_KINDS:
        raise HTTPException(status_code=400, detail=f"Unsupported instrument kind '{body.kind}'.")
    kind = kind_for_isin(kind, clean_isin(body.isin) if body.isin else None)
    ev_type = body.event_type.strip().upper()
    if ev_type not in _ALLOWED_MANUAL_EVENTS:
        raise HTTPException(status_code=400, detail=f"Unsupported event_type '{body.event_type}'.")
    if ev_type == "VALUATION" and kind not in ("custom", "epf", "ppf"):
        raise HTTPException(
            status_code=400,
            detail="A valuation is only for EPF, PPF and custom assets.",
        )
    raw_name = str(body.name or "").strip()
    raw_isin = clean_isin(body.isin) if body.isin else None
    raw_ticker = str(body.ticker or "").strip().upper() or None
    existing_inst_id: int | None = None
    existing_inst_row = None
    try:
        if raw_isin:
                existing_inst_row = resolve_isin_row(conn, raw_isin)
        if existing_inst_row is None and raw_ticker and not raw_isin:
                existing_inst_row = _find_instrument_by_ticker(conn, raw_ticker, kind)
        if existing_inst_row is None and not raw_isin and not raw_ticker and raw_name:
                existing_inst_row = conn.execute(
                    "SELECT * FROM instruments WHERE kind = ? AND lower(name) = lower(?) "
                    "AND isin IS NULL AND ticker IS NULL ORDER BY id LIMIT 1",
                    (kind, raw_name),
                ).fetchone()
                if existing_inst_row is None:
                    candidates = conn.execute(
                        "SELECT * FROM instruments WHERE kind != 'benchmark' "
                        "AND lower(name) = lower(?) AND isin IS NULL AND ticker IS NULL ORDER BY id",
                        (raw_name,),
                    ).fetchall()
                    existing_inst_row = next(
                        (row for row in candidates if _effective_kind_for_row(row) == kind),
                        None,
                    )
        if existing_inst_row is not None:
            existing_inst_id = int(existing_inst_row["id"])
        if existing_inst_id is not None:
            # Adding to an existing imported holding keeps its stored name/ISIN/ticker; validation
            # rules for a new holding do not refuse an old imported name or ISIN.
            inst_name = raw_name or str(existing_inst_row["name"] or "")
            isin_value = raw_isin or clean_isin(existing_inst_row["isin"])
            ticker_value = raw_ticker or (
                str(existing_inst_row["ticker"]).upper() if existing_inst_row["ticker"] else None
            )
        else:
            inst_name = normalize_account_name(raw_name, field="Holding name")
            isin_value = raw_isin
            ticker_value = (
                normalize_account_name(raw_ticker, field="Ticker").upper() if raw_ticker else None
            )
    except IngestionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not inst_name:
        raise HTTPException(status_code=400, detail="Instrument name is required.")
    try:
        trade_d = parse_event_date(body.trade_date)
        if kind in ("epf", "ppf") and ev_type in ("TRANSFER_IN", "TRANSFER_OUT"):
            raise ValueError(
                "EPF and PPF accounts don't support transfers. Enter a WITHDRAWAL or an "
                "OPENING_LOT balance instead."
            )
        if kind in ("epf", "ppf") and ev_type in ("DIVIDEND", "DIVIDEND_REINVEST"):
            raise ValueError(
                "EPF and PPF accounts don't support dividends. Enter INTEREST or a "
                "CONTRIBUTION instead."
            )
        if kind == "custom" and ev_type in ("CONTRIBUTION", "WITHDRAWAL"):
            validate_custom_event(
                event_type=ev_type, instrument_kind=kind, quantity=ZERO, amount=ZERO
            )
        if (
            kind == "custom"
            and (ev_type in QUANTITY_REQUIRED_EVENT_TYPES or ev_type == "VALUATION")
            and (
                "quantity" not in body.model_fields_set
                or not str(body.quantity or "").strip()
            )
        ):
            if ev_type == "VALUATION":
                raise ValueError(
                    "Enter the number of units this stated value is for. A custom asset is counted "
                    "in units; for a one-off asset such as a plot, enter 1."
                )
            raise ValueError(
                "Enter the number of units for this custom asset. For a one-off asset such as a "
                "plot, enter 1."
            )
        qty_d = parse_event_decimal("quantity", body.quantity)
        costly_acq = ev_type in {
            "OPENING_LOT",
            "SWITCH_IN",
            "SWITCH_IN_MERGER",
            "DIVIDEND_REINVEST",
            "SGB_ISSUE",
            "RSU_VEST",
            "SEGREGATION",
        }
        raw_amount_text = (body.amount or "").strip()
        if kind == "custom":
            validate_custom_amount_present(
                event_type=ev_type, instrument_kind=kind, amount_text=body.amount
            )
        if (costly_acq and not raw_amount_text) or (
            kind == "custom"
            and ev_type in ("TRANSFER_IN", "TRANSFER_OUT")
            and not raw_amount_text
        ):
            amt_d = ZERO
        else:
            amt_d = parse_event_decimal("amount", body.amount)
        amount_missing_or_zero = amt_d == ZERO
        if kind == "custom":
            validate_custom_event(
                event_type=ev_type, instrument_kind=kind, quantity=qty_d, amount=amt_d
            )
        if costly_acq and amount_missing_or_zero and (
            not body.price.strip() or "price" not in body.model_fields_set
        ):
            # A zero or missing amount means cost unknown; an omitted/blank price is not a
            # positive price to refuse against it (#165).
            px_d = ZERO
        elif kind == "custom" and ev_type == "VALUATION":
            px_d = custom_valuation_price(amt_d, qty_d)
        else:
            px_d = parse_event_decimal("price", body.price)
        fees_d = parse_event_decimal("fees", body.fees.strip() or "0")
        validate_event_values(ev_type, qty_d, px_d, amt_d)
        epf_detail = validate_epf_amounts(
            event_type=ev_type,
            instrument_kind=kind,
            total=amt_d,
            employee_amount=body.employee_amount,
            employer_amount=body.employer_amount,
        )
        epf_detail.update(
            validate_epf_opening_balance(
                event_type=ev_type,
                instrument_kind=kind,
                total=amt_d,
                trade_date=trade_d,
                taxable_corpus=body.taxable_corpus,
            )
        )
        if body.cost_known is not None:
            epf_detail["cost_known"] = bool(body.cost_known)
        if (
            kind == "custom"
            and amt_d == ZERO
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
            and "cost_known" not in epf_detail
        ):
            # Entering 0 in the amount field says nothing was paid: a known zero cost.
            epf_detail["cost_known"] = True
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        with write_tx(conn):
            existing = find_event_rows(conn, save_key, save_fp or "")
            if existing:
                require_event_rows_active(conn, existing)
                first = existing[0]
                detail_obj = json.loads(first["detail"] or "{}")
                reply = dict(detail_obj.get("save_reply") or {})
                reply["event_id"] = int(first["id"])
                return reply
            if conn.execute("SELECT 1 FROM pans WHERE pan = ?", (pan,)).fetchone() is None:
                is_first = conn.execute("SELECT count(*) FROM pans").fetchone()[0] == 0
                conn.execute(
                    "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, ?, ?, ?)",
                    (pan, f"Member {pan[-4:]}", 1 if is_first else 0, now),
                )
            from chavanni.core.ingest.accounts import resolve_manual_account

            account_isins: tuple[str, ...] | None = None
            if existing_inst_id is not None and existing_inst_row is not None:
                stored_isin = clean_isin(existing_inst_row["isin"])
                if stored_isin:
                    account_isins = (stored_isin,)
            elif isin_value and valid_isin_format(isin_value):
                account_isins = (isin_value,)
            _resolved, acc_row = resolve_manual_account(
                conn,
                pan=pan,
                inst_kind=kind,
                institution=body.account_institution,
                external_id=body.account_external_id,
                account_id=body.account_id,
                file_isins=account_isins,
                inst_isin=account_isins[0] if account_isins else None,
                now=now,
                confirm_shared_folio=body.confirm_shared_folio,
            )
            assert acc_row is not None
            acc_id = int(acc_row["id"])

            inst = None
            if existing_inst_id is not None:
                inst = conn.execute(
                    "SELECT id FROM instruments WHERE id = ?", (existing_inst_id,)
                ).fetchone()
            if inst is None and isin_value:
                inst = resolve_isin_row(conn, isin_value)
            if inst is None and ticker_value and not isin_value:
                inst = _find_instrument_by_ticker(conn, ticker_value, kind)
            if inst is None and not isin_value and not ticker_value:
                # Manual EPF/PPF/custom entries have no ISIN or ticker; reuse the same
                # unnamed-identifier instrument by kind and name so later contributions and
                # interest land on the same fund.
                inst = conn.execute(
                    "SELECT id FROM instruments WHERE kind = ? AND lower(name) = lower(?) "
                    "AND isin IS NULL AND ticker IS NULL",
                    (kind, inst_name),
                ).fetchone()
            if inst is None:
                if isin_value:
                    if not valid_isin_format(isin_value):
                        raise ValueError(
                            "ISIN must be 12 letters or digits (for example INE040A01034)."
                        )
                    if not valid_isin_check_digit(isin_value):
                        raise ValueError(
                            "ISIN has a wrong check digit. Check the ISIN and try again."
                        )
                inst_id = int(
                    conn.execute(
                        """
                        INSERT INTO instruments (kind, isin, ticker, exchange, name, currency)
                        VALUES (?, ?, ?, ?, ?, 'INR')
                        """,
                        (
                            kind,
                            isin_value,
                            ticker_value,
                            "NSE" if kind in ("equity", "etf", "sgb") else None,
                            inst_name,
                        ),
                    ).lastrowid
                )
            else:
                inst_id = int(inst["id"])

            acc_row = conn.execute(
                "SELECT kind, institution, external_id FROM accounts WHERE id = ?",
                (acc_id,),
            ).fetchone()
            assert acc_row is not None
            account_label_out = format_account_label(
                acc_row["institution"], acc_row["external_id"], acc_row["kind"]
            )
            account_external_out = str(acc_row["external_id"])
            account_institution_out = str(acc_row["institution"])
            account_kind_out = str(acc_row["kind"])
            save_reply = {
                "instrument_id": inst_id,
                "account_id": acc_id,
                "account_label": account_label_out,
                "account_external_id": account_external_out,
                "account_institution": account_institution_out,
                "account_kind": account_kind_out,
            }
            if save_key:
                epf_detail = with_save_meta(epf_detail, save_key, save_fp)
                epf_detail["save_reply"] = save_reply
            before_unmatched: dict[tuple[int, int, date], Decimal] | None = (
                None
                if body.confirm_shortfall
                else unmatched_units_by_key(conn, [inst_id])
            )
            ev_id = insert_manual_event(
                conn,
                account_id=acc_id,
                instrument_id=inst_id,
                event_type=ev_type,
                trade_date=trade_d,
                quantity=qty_d,
                price=px_d,
                amount=amt_d,
                fees=fees_d,
                now=now,
                detail=epf_detail,
            )
            if before_unmatched is not None:
                check_new_shortfalls(conn, [inst_id], before_unmatched)
    except ShortfallRequiredError as exc:
        raise HTTPException(status_code=409, detail=exc.detail()) from exc
    except SaveKeyGone as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        from chavanni.core.ingest.models import SharedFolioConfirmationRequired

        if isinstance(exc, SharedFolioConfirmationRequired):
            raise HTTPException(
                status_code=409,
                detail={"code": "shared_folio", "message": str(exc)},
            ) from exc
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        raise
    schedule_price_refresh_if_needed(cfg, conn)
    return {"event_id": ev_id, **save_reply}


@actions_router.get("/api/corporate-actions", response_model=list[CorporateActionDto], tags=["portfolio"])
def list_corporate_actions(
    request: Request,
    conn: DbDep,
    instrument_id: SqliteId,
    include_history: bool = Query(default=False),
    pan_id: str | None = Query(default=None),
) -> list[CorporateActionDto]:
    cfg = get_config(request)
    ledger_cache = get_ledger_cache(request)
    require_full_session(request, conn, cfg)
    pan = _scope_pan(conn, pan_id)
    ledger = ledger_cache.get()
    if instrument_id not in ledger.instruments:
        raise HTTPException(status_code=404, detail="Instrument not found.")
    return _corporate_action_dtos(
        conn,
        ledger,
        instrument_id,
        pan or None,
        include_history=include_history,
        effects=corp_actions.effects_for_instrument(ledger, instrument_id),
    )


@actions_router.post("/api/corporate-actions", response_model=CorporateActionSavedResponse, tags=["portfolio"])
def add_corporate_action(
    body: CorporateActionRequest, request: Request, conn: DbDep
) -> CorporateActionSavedResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        save_key = clean_save_key(body.save_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    save_fp = fingerprint_request_body(body) if save_key else None
    draft = dataclasses.replace(
        _draft_from(body), save_key=save_key, save_fingerprint=save_fp
    )
    try:
        with write_tx(conn):
            existing = find_action_row(conn, save_key, save_fp or "")
            if existing is not None:
                if existing["retired_at"] is not None:
                    raise HTTPException(status_code=409, detail=SAVE_GONE_MESSAGE)
                return CorporateActionSavedResponse(id=int(existing["id"]), status="saved")
            new_id = corp_actions.create_action(conn, draft)
    except SaveKeyConflict as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except corp_actions.CorporateActionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except corp_actions.CorporateActionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except corp_actions.CorporateActionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return CorporateActionSavedResponse(id=new_id, status="saved")


@actions_router.put(
    "/api/corporate-actions/{action_id}",
    response_model=CorporateActionSavedResponse,
    tags=["portfolio"],
)
def update_corporate_action(
    action_id: SqliteId, body: CorporateActionUpdateRequest, request: Request, conn: DbDep
) -> CorporateActionSavedResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        save_key = clean_save_key(body.save_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    save_fp = fingerprint_request_body(body) if save_key else None
    if save_key:
        try:
            existing = find_action_row(conn, save_key, save_fp or "")
        except SaveKeyConflict as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if existing is not None:
            if existing["retired_at"] is not None:
                raise HTTPException(status_code=409, detail=SAVE_GONE_MESSAGE)
            return CorporateActionSavedResponse(id=int(existing["id"]), status="saved")
    row = conn.execute("SELECT * FROM corporate_actions WHERE id = ?", (action_id,)).fetchone()
    if row is None or row["retired_at"] is not None:
        raise HTTPException(status_code=404, detail=f"Corporate action #{action_id} not found.")
    merged_body = body.model_dump()
    if (
        row["action_kind"] in ("MERGER", "DEMERGER")
        and row["new_instrument_id"] is not None
        and merged_body.get("new_instrument_id") is None
        and not str(merged_body.get("new_isin") or "").strip()
    ):
        raise HTTPException(
            status_code=400,
            detail="The new company needs an ISIN. An edit can't clear it; delete this action "
            "and add it again.",
        )
    if (
        row["action_kind"] == "ISIN_CHANGE"
        and not str(merged_body.get("new_isin") or "").strip()
        and merged_body.get("new_instrument_id") is None
    ):
        raise HTTPException(
            status_code=400,
            detail="An ISIN change needs the new ISIN. An edit can't clear it; delete this "
            "action and add it again.",
        )
    _keep_unchanged_new_company(conn, row, merged_body)
    merged_body.pop("save_key", None)
    draft = dataclasses.replace(
        _draft_from(
            CorporateActionRequest(
                instrument_id=row["instrument_id"],
                action_kind=row["action_kind"],
                **merged_body,
            )
        ),
        save_key=save_key,
        save_fingerprint=save_fp,
    )
    try:
        with write_tx(conn):
            new_id = corp_actions.edit_action(conn, action_id, draft)
    except corp_actions.CorporateActionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except corp_actions.CorporateActionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except corp_actions.CorporateActionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return CorporateActionSavedResponse(id=new_id, status="saved")


@actions_router.delete(
    "/api/corporate-actions/{action_id}",
    response_model=CorporateActionSavedResponse,
    tags=["portfolio"],
)
def remove_corporate_action(
    action_id: SqliteId, request: Request, conn: DbDep
) -> CorporateActionSavedResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        corp_actions.delete_action(conn, action_id)
    except corp_actions.CorporateActionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except corp_actions.CorporateActionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return CorporateActionSavedResponse(id=action_id, status="deleted")


@actions_router.post(
    "/api/corporate-actions/preview",
    response_model=CorporateActionPreviewResponse,
    tags=["portfolio"],
)
def preview_corporate_action(
    body: CorporateActionPreviewRequest,
    request: Request,
    conn: DbDep,
    pan_id: str | None = Query(default=None),
) -> CorporateActionPreviewResponse:
    """Units and average cost before and after, by the same replay that saving uses.

    The save runs inside a transaction that is always rolled back, so every refusal and every
    figure come from the real save/replay path (issue #26, B4).
    """
    cfg = get_config(request)
    ledger_cache = get_ledger_cache(request)
    require_full_session(request, conn, cfg)
    pan = _scope_pan(conn, pan_id)
    replacing_id = body.replaces_id
    if replacing_id is not None:
        old = conn.execute(
            "SELECT * FROM corporate_actions WHERE id = ? AND retired_at IS NULL",
            (replacing_id,),
        ).fetchone()
        if old is None:
            raise HTTPException(
                status_code=404, detail=f"Corporate action #{replacing_id} not found."
            )
        old_source = int(old["instrument_id"])
        source_group = set(instrument_group_ids(conn, old_source))
        body_group = set(instrument_group_ids(conn, int(body.instrument_id)))
        same_inst = bool(source_group & body_group)
        from_target = False
        if not same_inst and old["new_instrument_id"] is not None:
            target_group = set(instrument_group_ids(conn, int(old["new_instrument_id"])))
            from_target = bool(target_group & body_group)
        if not (same_inst or from_target) or str(old["action_kind"]).upper() != str(body.action_kind or "").strip().upper():
            raise HTTPException(
                status_code=400,
                detail="An action's kind and instrument cannot be changed.",
            )
        payload = body.model_dump()
        if from_target:
            payload["instrument_id"] = old_source
        if (
            old["action_kind"] in ("MERGER", "DEMERGER")
            and old["new_instrument_id"] is not None
            and payload.get("new_instrument_id") is None
            and not str(payload.get("new_isin") or "").strip()
        ):
            raise HTTPException(
                status_code=400,
                detail="The new company needs an ISIN. An edit can't clear it; delete this "
                "action and add it again.",
            )
        if (
            old["action_kind"] == "ISIN_CHANGE"
            and not str(payload.get("new_isin") or "").strip()
            and payload.get("new_instrument_id") is None
        ):
            raise HTTPException(
                status_code=400,
                detail="An ISIN change needs the new ISIN. An edit can't clear it; delete this "
                "action and add it again.",
            )
        _keep_unchanged_new_company(conn, old, payload)
        body = CorporateActionPreviewRequest(**payload)
    draft = _draft_from(body)
    as_of = ledger_cache.get().as_of
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            before_ledger = load_ledger(conn, as_of=as_of)
            if replacing_id is not None:
                saved_id = corp_actions.edit_action(conn, replacing_id, draft)
            else:
                saved_id = corp_actions.create_action(conn, draft)
            after_ledger = load_ledger(conn, as_of=as_of)
            result = corp_actions.preview_from_saved_change(
                conn,
                before_ledger,
                after_ledger,
                action_id=saved_id,
                replaced_action_id=replacing_id,
                pan=pan or None,
            )
        finally:
            conn.execute("ROLLBACK")
    except corp_actions.CorporateActionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except corp_actions.CorporateActionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except corp_actions.CorporateActionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _preview_dto(result)


@actions_router.get(
    "/api/corporate-actions/{action_id}/delete-preview",
    response_model=CorporateActionPreviewResponse,
    tags=["portfolio"],
)
def preview_corporate_action_delete(
    action_id: SqliteId,
    request: Request,
    conn: DbDep,
    pan_id: str | None = Query(default=None),
) -> CorporateActionPreviewResponse:
    """What the holdings look like before and after deleting the action. Writes nothing."""
    cfg = get_config(request)
    ledger_cache = get_ledger_cache(request)
    require_full_session(request, conn, cfg)
    pan = _scope_pan(conn, pan_id)
    as_of = ledger_cache.get().as_of
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            before_ledger = load_ledger(conn, as_of=as_of)
            corp_actions.delete_action(conn, action_id)
            after_ledger = load_ledger(conn, as_of=as_of)
            result = corp_actions.preview_from_saved_change(
                conn,
                before_ledger,
                after_ledger,
                action_id=None,
                replaced_action_id=action_id,
                pan=pan or None,
            )
        finally:
            conn.execute("ROLLBACK")
    except corp_actions.CorporateActionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except corp_actions.CorporateActionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _preview_dto(result)


@notes_router.post("/api/notes/{note_key:path}/dismiss", tags=["portfolio"])
def dismiss_note(note_key: str, body: NoteActionRequest, request: Request, conn: DbDep) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    _validate_note_key(conn, note_key)
    if body.action not in ("dismiss", "snooze"):
        raise HTTPException(status_code=400, detail="action must be 'dismiss' or 'snooze'.")
    if body.action == "snooze" and (body.snooze_days < 1 or body.snooze_days > 3650):
        raise HTTPException(status_code=400, detail="snooze_days must be between 1 and 3650.")
    now = datetime.now(UTC).isoformat()
    until = (
        (today_ist() + timedelta(days=body.snooze_days)).isoformat()
        if body.action == "snooze"
        else None
    )
    with write_tx(conn):
        conn.execute(
            """
            INSERT INTO dismissed_notes (note_key, action, until_date, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(note_key) DO UPDATE SET
                action = excluded.action,
                until_date = excluded.until_date,
                updated_at = excluded.updated_at
            """,
            (note_key, body.action, until, now),
        )
    return {"note_key": note_key, "action": body.action, "until_date": until}


@search_router.get("/api/instruments/search", response_model=list[InstrumentSearchDto], tags=["portfolio"])
def search_instruments(
    request: Request,
    conn: DbDep,
    q: str = Query(default="", max_length=100),
    kind: str = Query(default="", max_length=32),
) -> list[InstrumentSearchDto]:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    kind_filter = kind.strip().lower()

    def _search_price(r: sqlite3.Row, effective_kind: str) -> str | None:
        if r["latest_price"] is None:
            return None
        price = Decimal(r["latest_price"])
        if effective_kind == "sgb":
            # The same clean price the holding shows, without the accrued coupon (#22).
            cleaned, _estimated = clean_sgb_exchange_prices(
                r["isin"],
                json.loads(r["metadata"] or "{}"),
                [(date.fromisoformat(r["price_as_of"]), r["price_source"], price, None)],
            )
            price = cleaned[0][0]
        return str(price)

    like = f"%{q.strip()}%"
    qn = q.strip().upper()
    # An old ISIN search finds the linked surviving instrument, one row only.
    aliases = isin_map(conn)
    alias_ids = sorted(
        {
            int(row["id"])
            for code, row in aliases.items()
            if qn and qn in code
        }
    )
    alias_sql = ""
    params: list[object] = [like, like, like, like]
    if alias_ids:
        alias_sql = " OR i.id IN (" + ",".join("?" for _ in alias_ids) + ")"
        params.extend(alias_ids)
    kind_sql = ""
    if kind_filter:
        if kind_filter == "sgb":
            # An SGB ISIN can be stored under equity, ETF, fund or custom; effective kind is SGB.
            kind_sql = " AND i.kind IN ('sgb', 'equity', 'etf', 'mutual_fund', 'custom')"
        elif kind_filter in ("equity", "etf", "mutual_fund"):
            # ETF/ETF-vs-fund-of-funds classification can change a stored market row's kind, so
            # fetch the whole market family and filter on the computed kind below.
            kind_sql = " AND i.kind IN ('equity', 'etf', 'mutual_fund')"
        else:
            kind_sql = " AND i.kind = ?"
            params.append(kind_filter)
    query_sql = f"""
        SELECT i.id, i.kind, i.isin, i.amfi_code, i.ticker, i.exchange, i.name, i.plan_type,
               i.category, i.sub_category, i.metadata,
               p.price AS latest_price, p.as_of AS price_as_of, p.source AS price_source
        FROM instruments i
        LEFT JOIN prices p ON p.rowid = (
            SELECT q.rowid FROM prices q
            WHERE q.instrument_id = i.id
            ORDER BY q.as_of DESC LIMIT 1
        )
        WHERE i.kind != 'benchmark'
          AND NOT EXISTS (
              SELECT 1 FROM instrument_links l
              WHERE l.old_instrument_id = i.id AND l.undone_at IS NULL
          )
          AND (
              ? = '%%' OR i.name LIKE ? OR i.isin LIKE ? OR i.ticker LIKE ? OR i.amfi_code LIKE ?
              {alias_sql}
          )
          {kind_sql}
        ORDER BY (CASE WHEN latest_price IS NOT NULL THEN 0 ELSE 1 END), i.name ASC, i.id ASC
        LIMIT ? OFFSET ?
        """
    results: list[InstrumentSearchDto] = []
    chunk_size = 250 if kind_filter else 25
    offset = 0
    while len(results) < 25:
        rows = conn.execute(
            query_sql,
            (like, *params, chunk_size, offset),
        ).fetchall()
        if not rows:
            break
        for r in rows:
            row_kind = _effective_kind_for_row(r)
            if kind_filter and row_kind != kind_filter:
                continue
            results.append(
                InstrumentSearchDto(
                    id=int(r["id"]),
                    kind=row_kind,
                    isin=r["isin"],
                    amfi_code=r["amfi_code"],
                    ticker=r["ticker"],
                    exchange=r["exchange"],
                    name=r["name"],
                    plan_type=r["plan_type"],
                    latest_price=_search_price(r, row_kind),
                )
            )
            if len(results) >= 25:
                break
        if len(rows) < chunk_size:
            break
        offset += chunk_size
    return results
