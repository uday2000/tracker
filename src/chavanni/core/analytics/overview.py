"""Overview dashboard calculations: totals, returns, allocation, freshness and cashflows."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from chavanni.core.analytics.lookthrough import compute_look_through
from chavanni.core.analytics.returns import (
    INFLOW_TYPES,
    OUTFLOW_TYPES,
    day_change_summary,
    family_gift_match,
    gift_cashflow_outside,
    internal_return_event_ids,
    own_moves_with_uncounted_money,
    portfolio_totals,
    returns_left_out,
    twr_and_series,
)
from chavanni.core.analytics.risk_notes import compute_risk_notes
from chavanni.core.config import Config
from chavanni.core.jobs import latest_feed_check, latest_feed_data_date
from chavanni.core.ledger.engine import (
    CASH_LEDGER_KINDS,
    compute_holdings,
    compute_reconcile,
    event_facts,
    has_scope_events,
    replay_lots,
    scheme_class_on,
)
from chavanni.core.ledger.models import (
    HUNDRED,
    ZERO,
    HoldingSummary,
    Ledger,
    ReplayResult,
    classify_asset_label,
)
from chavanni.core.ledger.quality import (
    COST_UNKNOWN,
    GIFT_MATCH_AMBIGUOUS,
    PURCHASE_DATE_UNKNOWN,
    RETURN_LEFT_OUT_LABELS,
    TWR_LEFT_OUT_REASONS,
    UNITS_MISMATCH,
    figure_quality,
    holding_quality,
    mismatch_reasons,
    provenance_dates,
    reasons_except,
    returns_quality,
)
from chavanni.core.log_redaction import redact_text
from chavanni.core.pans import pan_ids
from chavanni.core.rounding import to_paisa
from chavanni.core.settings import get_app_settings

_MAX_CHART_POINTS = 400


@dataclass(slots=True)
class FreshnessChipData:
    source_kind: str
    label: str
    last_date: str | None
    age_days: int | None
    stale: bool
    last_checked_at: str | None


@dataclass(slots=True)
class AllocationRowData:
    label: str
    cost_basis: str | None
    market_value: str | None
    pct: str | None
    day_change: str | None
    unrealized_gain: str | None
    unrealized_gain_pct: str | None
    bonus_stripping_adjustment: str
    cost_unknown_count: int
    cost_unknown_value: str | None
    unpriced_count: int
    quality: Any


@dataclass(slots=True)
class MonthlyCashflowData:
    month_key: str
    label: str
    inflow: str
    outflow: str
    net: str
    unclear: bool = False
    note: str | None = None


@dataclass(slots=True)
class BreakdownSliceData:
    label: str
    value: str
    pct: str


@dataclass(slots=True)
class TwrPointData:
    as_of: str
    portfolio_value: str
    invested: str
    twr_pct: str | None
    benchmark_pct: str | None


@dataclass(slots=True)
class OverviewHoldingData:
    instrument_id: int
    name: str
    kind: str
    market_value: str
    cost_basis: str | None
    weight_pct: str
    unrealized_gain: str | None
    unrealized_gain_pct: str | None
    day_change: str | None
    day_change_pct: str | None
    pending_bonus_note: str | None


@dataclass(slots=True)
class OverviewData:
    as_of: str
    scope_label: str
    net_worth: str | None
    total_invested: str | None
    total_gain: str | None
    total_gain_pct: str | None
    bonus_stripping_adjustment: str
    day_change: str | None
    day_change_pct: str | None
    day_change_holdings_count: int
    day_change_dates: list[str]
    twr_pct: str | None
    twr_annualised: bool
    benchmark_twr_pct: str | None
    xirr_pct: str | None
    xirr_annualised: bool
    xirr_multi_root_warning: bool
    lead_sentence: str
    freshness_chips: list[FreshnessChipData]
    allocation_rows: list[AllocationRowData]
    twr_series: list[TwrPointData]
    recent_events: list[Any]
    risk_notes: list[Any]
    holdings_count: int
    asset_mix: list[BreakdownSliceData]
    market_cap_mix: list[BreakdownSliceData]
    sector_mix: list[BreakdownSliceData]
    top_holdings: list[OverviewHoldingData]
    top_gainers: list[OverviewHoldingData]
    top_losers: list[OverviewHoldingData]
    monthly_cashflows: list[MonthlyCashflowData]
    cost_unknown_count: int
    cost_unknown_value: str | None
    unpriced_count: int
    xirr_excluded_count: int
    pending_bonus_note: str | None
    twr_excluded_count: int
    returns_left_out: list[tuple[str, str, int, bool]]
    net_worth_quality: Any
    day_change_quality: Any
    invested_quality: Any
    gain_quality: Any
    xirr_quality: Any
    twr_quality: Any
    quality_pan_id: str | None
    price_dates: list[str]
    statement_dates: dict[str, Any]
    import_dates: dict[str, Any]
    look_through_dates: list[str]


def _s(v: Decimal | None, places: int = 2) -> str | None:
    if v is None:
        return None
    if places == 4:
        return f"{v:.4f}"
    if places == 1:
        return f"{v:.1f}"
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


def bucket_label(bucket: str) -> str:
    return {
        "mutual_funds": "Mutual Funds",
        "stocks": "Stocks",
        "etfs": "ETFs",
        "equity": "Stocks & ETFs",
        "fixed_gold": "Fixed & Gold",
    }.get(bucket, bucket.replace("_", " ").title())


def period_start(period: str, today: date) -> date:
    if period == "1M":
        return today - timedelta(days=30)
    if period == "6M":
        return today - timedelta(days=182)
    if period == "1Y":
        return today - timedelta(days=365)
    if period == "5Y":
        return today - timedelta(days=365 * 5)
    if period == "FY":
        yr = today.year if today.month >= 4 else today.year - 1
        return date(yr, 4, 1)
    if period == "CY":
        return date(today.year, 1, 1)
    return date(2000, 1, 1)


def format_inr_lead(val: Decimal) -> str:
    abs_v = abs(val)
    sign = "−" if val < ZERO else ""
    if abs_v >= Decimal("10000000"):
        return f"{sign}₹{(abs_v / Decimal('10000000')):.2f} Cr"
    if abs_v >= Decimal("100000"):
        return f"{sign}₹{(abs_v / Decimal('100000')):.2f} L"
    return f"{sign}₹{abs_v:,.0f}"


def _map_overview_holding(h: HoldingSummary, total_market_value: Decimal) -> OverviewHoldingData:
    mv = h.market_value or ZERO
    wt = (mv / total_market_value * HUNDRED) if total_market_value > ZERO else ZERO
    return OverviewHoldingData(
        instrument_id=h.instrument_id,
        name=h.name,
        kind=h.kind,
        market_value=_s(mv) or "0.00",
        cost_basis=_s(h.cost_basis),
        weight_pct=f"{wt:.1f}",
        unrealized_gain=_s(h.unrealized_gain),
        unrealized_gain_pct=_s(h.unrealized_gain_pct, 1),
        day_change=_s(h.day_change),
        day_change_pct=_s(h.day_change_pct, 1),
        pending_bonus_note=h.pending_bonus_note,
    )


def compute_overview(
    ledger: Ledger,
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    pan: str | None,
    bucket: str,
    period: str,
    today: date,
    replay: ReplayResult | None = None,
) -> OverviewData:
    """Compute every figure the Overview page and API show for one scope and period."""
    rep = replay if replay is not None else replay_lots(ledger)
    holdings_list = compute_holdings(ledger, rep, pan=pan or None, bucket=bucket)

    # Invested, gain and XIRR leave out holdings whose cost or purchase date is unknown
    # (core/ledger/quality.py); net worth still includes their market value.
    totals = portfolio_totals(ledger, holdings_list, pan=pan or None, bucket=bucket, replay=rep)
    net_worth_opt = totals.net_worth
    total_gain = totals.gain
    total_gain_pct = totals.gain_pct
    day_summary = day_change_summary(holdings_list)
    day_change = day_summary.change
    day_chg_pct = day_summary.change_pct

    start_d = period_start(period.upper(), today)
    twr_res = twr_and_series(
        ledger,
        start_d,
        today,
        pan=pan or None,
        bucket=bucket,
        max_points=_MAX_CHART_POINTS,
        replay=rep,
    )
    xirr_res = totals.xirr

    prefs = get_app_settings(conn)
    staleness = {
        "amfi_nav": int(prefs.get("staleness_nav_days", cfg.staleness_days.get("amfi_nav", 3))),
        "nse_bhavcopy": int(
            prefs.get("staleness_bhavcopy_days", cfg.staleness_days.get("nse_bhavcopy", 4))
        ),
        "mf_portfolios": int(cfg.staleness_days.get("mf_portfolios", 40)),
    }
    reconcile_rows_ov = compute_reconcile(ledger, pan=pan or None, bucket=bucket)
    hq_by_inst = {
        h.instrument_id: holding_quality(
            ledger,
            h,
            replay=rep,
            reconcile_rows=reconcile_rows_ov,
            pan=pan or None,
            bucket=bucket,
            pan_id=_pan_id_for(ledger, pan) or _owner_pan_id(ledger, h.owner_pans),
            staleness_days=staleness,
        )
        for h in holdings_list
    }
    ov_pid = _pan_id_for(ledger, pan)
    has_events_ov = has_scope_events(ledger, pan=pan or None, bucket=bucket)
    scope_mismatches = mismatch_reasons(ledger, reconcile_rows_ov, pan=pan or None)
    is_empty_ov = not holdings_list and not has_events_ov and not scope_mismatches
    total_parts = reasons_except(hq_by_inst.values(), {UNITS_MISMATCH}) + scope_mismatches
    net_quality = figure_quality(
        "net_worth",
        total_parts,
        figure_known=net_worth_opt is not None,
        empty=is_empty_ov,
        pan_id=ov_pid,
    )
    day_quality = figure_quality(
        "day_change",
        total_parts,
        figure_known=day_change is not None,
        empty=is_empty_ov,
        pan_id=ov_pid,
    )
    invested_quality = figure_quality(
        "invested",
        hq_by_inst.values(),
        figure_known=totals.invested is not None,
        empty=is_empty_ov,
        pan_id=ov_pid,
    )
    gain_quality = figure_quality(
        "unrealized_gain",
        total_parts,
        figure_known=total_gain is not None,
        empty=is_empty_ov,
        pan_id=ov_pid,
    )
    ov_left_out = returns_left_out(ledger, rep, pan=pan or None, bucket=bucket)
    xirr_quality = returns_quality(
        ov_left_out,
        holdings_list,
        hq_by_inst,
        ledger=ledger,
        reconcile_rows=reconcile_rows_ov,
        pan=pan or None,
        mode="xirr",
        figure_known=xirr_res.rate_pct is not None,
        empty=is_empty_ov,
        pan_id=ov_pid,
        has_events=has_events_ov,
    )
    twr_quality = returns_quality(
        ov_left_out,
        holdings_list,
        hq_by_inst,
        ledger=ledger,
        reconcile_rows=reconcile_rows_ov,
        pan=pan or None,
        mode="twr",
        figure_known=twr_res.twr_pct is not None,
        empty=is_empty_ov,
        pan_id=ov_pid,
        has_events=has_events_ov,
    )
    provenance = provenance_dates(ledger, holdings_list, pan=pan or None)

    scope_label = (
        f"PAN {redact_text(ledger.pans[pan].label)}" if pan and pan in ledger.pans else "Family"
    )
    if bucket != "all":
        scope_label = f"{scope_label} · {bucket_label(bucket)}"

    if is_empty_ov:
        lead = f"{scope_label} has no holdings yet."
    elif net_worth_opt is None:
        lead = f"{scope_label} has no priced holdings yet. Sync AMFI NAVs or NSE Bhavcopy to value positions."
    else:
        twr_txt = (
            f"{twr_res.twr_pct:.1f}%{' p.a.' if twr_res.annualised else ''}"
            if twr_res.twr_pct is not None
            else "—"
        )
        xirr_txt = (
            f"{xirr_res.rate_pct:.1f}%{' p.a.' if xirr_res.annualised else ''}"
            if xirr_res.rate_pct is not None
            else "—"
        )
        if total_gain_pct is not None:
            gain_word = "up" if total_gain_pct >= ZERO else "down"
            cost_txt = f"{gain_word} {abs(total_gain_pct):.1f}% on cost"
        elif total_gain is not None:
            cost_txt = f"gain is {format_inr_lead(total_gain)}"
        else:
            cost_txt = "gain unknown until costs are entered"
        lead = (
            f"{scope_label} net worth is {format_inr_lead(net_worth_opt)}, {cost_txt}. "
            f"TWR · portfolio is {twr_txt}; XIRR · your money is {xirr_txt}"
        )
        if not lead.endswith("."):
            lead += "."
    if totals.cost_unknown_count:
        unknown_cost = [
            h for h in holdings_list if h.market_value is not None and h.cost_basis is None
        ]
        left_out_unknown = sum(
            1 for h in unknown_cost if ov_left_out.reasons.get(h.instrument_id)
        )
        included_unknown = max(0, len(unknown_cost) - left_out_unknown)
        if included_unknown == 0:
            n_unknown = totals.cost_unknown_count
            lead += (
                f" {n_unknown} holding{'s' if n_unknown != 1 else ''} with an unknown cost "
                f"{'are' if n_unknown != 1 else 'is'} left out of invested, gain and XIRR."
            )
        elif left_out_unknown == 0:
            lead += (
                f" {included_unknown} holding{'s' if included_unknown != 1 else ''} with an "
                f"unknown cost {'are' if included_unknown != 1 else 'is'} left out of invested "
                "and gain."
            )
        else:
            lead += (
                f" {left_out_unknown} holding{'s' if left_out_unknown != 1 else ''} with an "
                f"unknown cost {'are' if left_out_unknown != 1 else 'is'} left out of invested, "
                f"gain and XIRR; {included_unknown} more "
                f"{'are' if included_unknown != 1 else 'is'} left out of invested and gain."
            )
    if totals.unpriced_count:
        n_unpriced = totals.unpriced_count
        lead += (
            f" {n_unpriced} holding{'s' if n_unpriced != 1 else ''} with no price "
            f"{'are' if n_unpriced != 1 else 'is'} left out of invested and gain."
        )
    # Holdings whose open lots have a known cost but whose history does not (issue #84 review).
    # Count what the family/person return actually leaves out, not a holding's own return: a linked
    # merger's single-fund return is left out, while the portfolio return includes it.
    portfolio_left = ov_left_out.reasons
    n_date_only = sum(
        1
        for h in holdings_list
        if h.cost_basis is not None
        and PURCHASE_DATE_UNKNOWN in portfolio_left.get(h.instrument_id, ())
    )
    n_sold_cost = sum(
        1
        for h in holdings_list
        if h.cost_basis is not None
        and COST_UNKNOWN in portfolio_left.get(h.instrument_id, ())
        and PURCHASE_DATE_UNKNOWN not in portfolio_left.get(h.instrument_id, ())
    )
    if n_date_only > 0:
        lead += (
            f" XIRR also leaves out {n_date_only} holding{'s' if n_date_only != 1 else ''} "
            "with an unknown purchase date."
        )
    if n_sold_cost > 0:
        lead += (
            f" XIRR also leaves out {n_sold_cost} holding{'s' if n_sold_cost != 1 else ''} "
            "with an unknown cost for units already sold."
        )
    n_price_missing = sum(n for code, n in totals.left_out_counts if code == "price_missing")
    n_provident = sum(
        n for code, n in totals.left_out_counts if code == "provident_invested_unknown"
    )
    n_gift_ambiguous = sum(
        n for code, n in totals.left_out_counts if code == GIFT_MATCH_AMBIGUOUS
    )
    n_sales = max(
        0,
        totals.twr_excluded_count - n_price_missing - n_provident - n_gift_ambiguous,
    )
    if n_sales > 0:
        lead += (
            f" XIRR and TWR leave out {n_sales} instrument{'s' if n_sales != 1 else ''} "
            "with a sale or transfer out whose price, value or earlier purchase is unknown."
        )
    if n_provident > 0:
        lead += (
            f" XIRR and TWR also leave out {n_provident} provident fund holding"
            f"{'s' if n_provident != 1 else ''} whose stated balance does not match the rows."
        )
    if n_gift_ambiguous > 0:
        lead += (
            f" XIRR and TWR also leave out {n_gift_ambiguous} instrument"
            f"{'s' if n_gift_ambiguous != 1 else ''} whose transfers between family members "
            "could not be matched clearly."
        )
    if n_price_missing > 0:
        lead += (
            f" XIRR and TWR also leave out {n_price_missing} instrument"
            f"{'s' if n_price_missing != 1 else ''} with no price."
        )

    # Freshness chips (honoring live app_settings staleness overrides)
    cas_thresh = int(prefs.get("staleness_cas_days", cfg.staleness_days.get("cas_cams", 35)))
    brk_thresh = int(
        prefs.get("staleness_broker_days", cfg.staleness_days.get("zerodha_tradebook", 35))
    )
    nav_thresh = int(prefs.get("staleness_nav_days", cfg.staleness_days.get("amfi_nav", 3)))
    bhav_thresh = int(
        prefs.get("staleness_bhavcopy_days", cfg.staleness_days.get("nse_bhavcopy", 4))
    )

    chips: list[FreshnessChipData] = []
    cas_last = max(
        (
            d
            for d in (
                ledger.import_latest_dates.get(k)
                for k in ("cas_cams", "cas_kfintech", "cas_nsdl", "cas_cdsl")
            )
            if d is not None
        ),
        default=None,
    )
    if cas_last is not None:
        cas_age = (today - cas_last).days
        chips.append(
            FreshnessChipData(
                source_kind="cas_cams",
                label="CAMS/KFintech CAS",
                last_date=cas_last.isoformat(),
                age_days=cas_age,
                stale=(cas_age > cas_thresh),
                last_checked_at=None,
            )
        )
    for sk, label, thresh in [
        ("zerodha_tradebook", "Zerodha", brk_thresh),
        ("cdsl_dpc9", "CDSL transaction file", brk_thresh),
    ]:
        last_d = ledger.import_latest_dates.get(sk)
        if last_d is not None:
            age = (today - last_d).days
            chips.append(
                FreshnessChipData(
                    source_kind=sk,
                    label=label,
                    last_date=last_d.isoformat(),
                    age_days=age,
                    stale=(age > thresh),
                    last_checked_at=None,
                )
            )
    # Feed freshness chips: age is the date of the data fetched, not when the job last ran, so a
    # job that succeeds but only finds old prices still shows as old.
    for jname, label, thresh in [
        ("sync-nav", "AMFI NAV", nav_thresh),
        ("sync-bhavcopy", "NSE Bhavcopy", bhav_thresh),
    ]:
        check = latest_feed_check(conn, jname)
        ld = latest_feed_data_date(conn, jname)
        age = (today - ld).days if ld else None
        chips.append(
            FreshnessChipData(
                source_kind=jname,
                label=label,
                last_date=ld.isoformat() if ld else None,
                age_days=age,
                stale=(age is None or age > thresh),
                last_checked_at=check.last_checked_at,
            )
        )
    bld = latest_feed_data_date(conn, "sync-benchmark")
    bage = (today - bld).days if bld else None
    chips.append(
        FreshnessChipData(
            source_kind="sync-benchmark",
            label="Nifty 50 TRI",
            last_date=bld.isoformat() if bld else None,
            age_days=bage,
            stale=(bage is None or bage > max(nav_thresh, 5)),
            last_checked_at=latest_feed_check(conn, "sync-benchmark").last_checked_at,
        )
    )

    # Allocation table and look-through coverage
    lt = compute_look_through(
        ledger,
        pan=pan or None,
        bucket=bucket,
        holdings_list=holdings_list,
        staleness_days=staleness,
        replay=rep,
    )
    scope_mismatches_by_label: dict[str, list] = {}
    for r in reconcile_rows_ov:
        if r.status != "mismatch":
            continue
        hm = next((h for h in holdings_list if h.instrument_id == r.instrument_id), None)
        if hm is not None:
            lbl = classify_asset_label(
                hm.kind,
                hm.scheme_basis,
                name=hm.name,
                category=hm.category,
                sub_category=hm.sub_category,
                ticker=hm.ticker,
            )
        else:
            inst = ledger.instruments.get(r.instrument_id)
            if inst is None:
                continue
            lbl = classify_asset_label(
                inst.kind,
                scheme_class_on(ledger, inst.id, ledger.as_of).basis,
                name=inst.name,
                category=inst.category,
                sub_category=inst.sub_category,
                ticker=inst.ticker,
            )
        scope_mismatches_by_label.setdefault(lbl, []).extend(
            mismatch_reasons(ledger, [r], pan=pan or None)
        )
    alloc_map: dict[str, dict[str, Decimal]] = {}
    alloc_holdings: dict[str, list] = {}
    for h in holdings_list:
        lbl = classify_asset_label(
            h.kind,
            h.scheme_basis,
            name=h.name,
            category=h.category,
            sub_category=h.sub_category,
            ticker=h.ticker,
            guessed=h.scheme_basis_source == "guess",
        )
        alloc_holdings.setdefault(lbl, []).append(h)
        entry = alloc_map.setdefault(
            lbl,
            {
                "cost": ZERO,
                "adj": ZERO,
                "known_val": ZERO,
                "val": ZERO,
                "day": ZERO,
                "known": ZERO,
                "unknown": ZERO,
                "unknown_val": ZERO,
                "unpriced": ZERO,
                "priced": ZERO,
                "day_has": ZERO,
            },
        )
        if h.market_value is None:
            # A holding with no price counts only as unpriced, whatever its cost.
            entry["unpriced"] += Decimal("1")
        else:
            entry["priced"] += Decimal("1")
            entry["val"] += h.market_value
            if h.cost_basis is None:
                entry["unknown"] += Decimal("1")
                entry["unknown_val"] += h.market_value
            else:
                entry["known"] += Decimal("1")
                entry["cost"] += h.cost_basis
                entry["adj"] += h.bonus_stripping_adjustment
                entry["known_val"] += h.market_value
        if h.market_value is not None and h.day_change is not None:
            entry["day_has"] += Decimal("1")
            entry["day"] += h.day_change

    # Cost and gain per row cover only priced holdings whose cost is known, as the headline
    # invested does, so the rows add up to it; the rest is reported per row as
    # cost_unknown_* (priced) and unpriced_count (no price).
    alloc_rows: list[AllocationRowData] = []
    tot_v = sum((v["val"] for v in alloc_map.values()), ZERO)
    for lbl, d in sorted(alloc_map.items(), key=lambda x: x[1]["val"], reverse=True):
        any_known = d["known"] > ZERO
        tax_cost = d["cost"] + d["adj"]
        ug = (d["known_val"] - tax_cost) if any_known else None
        ug_pct = (ug / tax_cost * HUNDRED) if ug is not None and tax_cost > ZERO else None
        pct = (d["val"] / tot_v * HUNDRED) if d["priced"] > ZERO and tot_v > ZERO else None
        row_quality = figure_quality(
            "allocation",
            reasons_except(
                (hq_by_inst[h.instrument_id] for h in alloc_holdings.get(lbl, ())),
                {UNITS_MISMATCH},
            )
            + scope_mismatches_by_label.get(lbl, []),
            figure_known=bool(alloc_holdings.get(lbl))
            and any(h.market_value is not None for h in alloc_holdings.get(lbl, ())),
            pan_id=ov_pid,
        )
        alloc_rows.append(
            AllocationRowData(
                label=lbl,
                cost_basis=(_s(d["cost"]) or "0.00") if any_known else None,
                market_value=_s(d["val"]) if d["priced"] > ZERO else None,
                pct=f"{pct:.1f}" if pct is not None else None,
                day_change=_s(d["day"]) if d["day_has"] > ZERO else None,
                unrealized_gain=_s(ug),
                unrealized_gain_pct=_s(ug_pct, 1),
                bonus_stripping_adjustment=_s(d["adj"]) or "0.00",
                cost_unknown_count=int(d["unknown"]),
                cost_unknown_value=_s(d["unknown_val"]) if d["unknown"] > ZERO else None,
                unpriced_count=int(d["unpriced"]),
                quality=row_quality,
            )
        )

    # Recent events (top 12)
    recent = []
    for ev in reversed(ledger.listed_events):
        ev = ledger.settlement_remainders.get(ev.id, ev)
        acc = ledger.accounts[ev.account_id]
        inst = ledger.instruments[ev.instrument_id]
        if pan and acc.owner_pan != pan:
            continue
        if not inst.matches_bucket(bucket):
            continue
        recent.append(ev)
        if len(recent) >= 12:
            break

    dismissed = {
        r["note_key"]: (r["action"], r["until_date"])
        for r in conn.execute("SELECT * FROM dismissed_notes")
    }
    notes = compute_risk_notes(
        ledger,
        cfg,
        dismissed=dismissed,
        pan_ids=pan_ids(conn),
        pan=pan or None,
        holdings_list=holdings_list,
        lookthrough=lt,
        replay=rep,
    )

    # Visual dashboard slices: top holdings, gainers, losers, 12M cashflow pace
    priced_h = [h for h in holdings_list if h.market_value is not None and h.market_value > ZERO]
    tot_mv_h = sum((h.market_value for h in priced_h if h.market_value is not None), ZERO)
    top_holdings = [_map_overview_holding(h, tot_mv_h) for h in priced_h[:8]]
    gainers = sorted(
        [
            h
            for h in priced_h
            if h.unrealized_gain_pct is not None and h.unrealized_gain_pct > ZERO
        ],
        key=lambda h: h.unrealized_gain_pct or ZERO,
        reverse=True,
    )[:5]
    losers = sorted(
        [
            h
            for h in priced_h
            if h.unrealized_gain_pct is not None and h.unrealized_gain_pct < ZERO
        ],
        key=lambda h: h.unrealized_gain_pct or ZERO,
    )[:5]

    # Last 12 calendar months external inflows vs outflows
    month_keys: list[tuple[int, int, str, str]] = []
    y0, m0 = today.year, today.month
    for offset in range(11, -1, -1):
        total_m = (y0 * 12 + (m0 - 1)) - offset
        yy, mm0 = divmod(total_m, 12)
        mm = mm0 + 1
        m_date = date(yy, mm, 1)
        month_keys.append((yy, mm, m_date.strftime("%Y-%m"), m_date.strftime("%b %y")))
    cf_map: dict[str, dict[str, Decimal]] = {
        mk: {"in": ZERO, "out": ZERO} for _, _, mk, _ in month_keys
    }
    first_month_start = date(month_keys[0][0], month_keys[0][1], 1)
    from chavanni.core.ledger.engine import acquisition_date

    internal_ids = internal_return_event_ids(
        ledger, today, pan=pan, bucket=bucket
    ) - own_moves_with_uncounted_money(ledger, today)
    gift_match = family_gift_match(ledger, today) if pan is None else None
    gift_inside = gift_match.inside_units if gift_match is not None else {}
    gift_unclear = gift_match.unclear_event_ids if gift_match is not None else frozenset()
    unclear_months: set[str] = set()
    for ev in ledger.events:
        if ev.id in internal_ids:
            continue
        acc = ledger.accounts.get(ev.account_id)
        if acc is None or acc.status == "superseded":
            continue
        if pan and acc.owner_pan != pan:
            continue
        inst = ledger.instruments[ev.instrument_id]
        if not inst.matches_bucket(bucket):
            continue
        if ev.id in gift_unclear:
            mk_unclear = f"{ev.trade_date.year:04d}-{ev.trade_date.month:02d}"
            if mk_unclear in cf_map:
                unclear_months.add(mk_unclear)
            continue
        inflow_details = event_facts(ledger, ev) if ev.event_type in INFLOW_TYPES else None
        if inflow_details is not None:
            if not (inflow_details.cost_known and inflow_details.acquired_known):
                # Unknown cost, or cost entered without its purchase date: not money put in.
                continue
            flow_date = acquisition_date(ev)
        else:
            flow_date = ev.trade_date
        if flow_date < first_month_start or flow_date > today:
            continue
        mk = f"{flow_date.year:04d}-{flow_date.month:02d}"
        if mk not in cf_map:
            continue
        inside = gift_inside.get(ev.id, ZERO)
        if inside > ZERO and inside >= abs(ev.quantity):
            continue
        if ev.event_type in INFLOW_TYPES:
            amount = ev.amount + ev.fees
            cf_map[mk]["in"] += (
                gift_cashflow_outside(amount, ev, inside) if inside > ZERO else amount
            )
        elif ev.event_type in OUTFLOW_TYPES:
            amount = max(ZERO, ev.amount - ev.fees)
            cf_map[mk]["out"] += (
                gift_cashflow_outside(amount, ev, inside) if inside > ZERO else amount
            )
        elif ev.event_type == "INTEREST" and inst.kind not in CASH_LEDGER_KINDS and ev.amount > ZERO:
            cf_map[mk]["out"] += max(ZERO, ev.amount - ev.fees)

    monthly_cfs = [
        MonthlyCashflowData(
            month_key=mk,
            label=lbl,
            inflow=_s(cf_map[mk]["in"]) or "0.00",
            outflow=_s(cf_map[mk]["out"]) or "0.00",
            net=_s(cf_map[mk]["in"] - cf_map[mk]["out"]) or "0.00",
            unclear=mk in unclear_months,
            note=(
                "Transfers between family members in this month could not be matched; their amounts are left out."
                if mk in unclear_months
                else None
            ),
        )
        for _, _, mk, lbl in month_keys
    ]

    asset_mix_slices = [
        BreakdownSliceData(label=s.label, value=_s(s.value) or "0.00", pct=f"{s.pct:.1f}")
        for s in lt.asset_allocation
    ]
    if not asset_mix_slices and alloc_rows:
        asset_mix_slices = [
            BreakdownSliceData(label=r.label, value=r.market_value, pct=r.pct)
            for r in alloc_rows
            if r.market_value is not None and r.pct is not None
        ]

    return OverviewData(
        as_of=today.isoformat(),
        scope_label=scope_label,
        net_worth=_s(net_worth_opt),
        total_invested=_s(totals.invested),
        total_gain=_s(total_gain),
        total_gain_pct=_s(total_gain_pct, 1),
        bonus_stripping_adjustment=_s(totals.bonus_stripping_adjustment) or "0.00",
        day_change=_s(day_change),
        day_change_pct=_s(day_chg_pct, 1),
        day_change_holdings_count=day_summary.holdings_count,
        day_change_dates=[d.isoformat() for d in day_summary.dates],
        twr_pct=_s(twr_res.twr_pct, 1),
        twr_annualised=twr_res.annualised,
        benchmark_twr_pct=_s(twr_res.benchmark_twr_pct, 1),
        xirr_pct=_s(xirr_res.rate_pct, 1),
        xirr_annualised=xirr_res.annualised,
        xirr_multi_root_warning=xirr_res.multi_root_warning,
        lead_sentence=lead,
        freshness_chips=chips,
        allocation_rows=alloc_rows,
        twr_series=[
            TwrPointData(
                as_of=p.as_of.isoformat(),
                portfolio_value=_s(p.portfolio_value) or "0.00",
                invested=_s(p.invested) or "0.00",
                twr_pct=_s(p.twr_pct, 1),
                benchmark_pct=_s(p.benchmark_pct, 1),
            )
            for p in twr_res.points
        ],
        recent_events=recent,
        risk_notes=list(notes),
        holdings_count=len(holdings_list),
        asset_mix=asset_mix_slices,
        market_cap_mix=[
            BreakdownSliceData(label=s.label, value=_s(s.value) or "0.00", pct=f"{s.pct:.1f}")
            for s in lt.market_cap_allocation
        ],
        sector_mix=[
            BreakdownSliceData(label=s.label, value=_s(s.value) or "0.00", pct=f"{s.pct:.1f}")
            for s in lt.sector_allocation[:8]
        ],
        top_holdings=top_holdings,
        top_gainers=[_map_overview_holding(h, tot_mv_h) for h in gainers],
        top_losers=[_map_overview_holding(h, tot_mv_h) for h in losers],
        monthly_cashflows=monthly_cfs,
        cost_unknown_count=totals.cost_unknown_count,
        cost_unknown_value=_s(totals.cost_unknown_value) if totals.cost_unknown_count else None,
        unpriced_count=totals.unpriced_count,
        xirr_excluded_count=totals.xirr_excluded_count,
        pending_bonus_note=(
            " ".join(h.pending_bonus_note for h in holdings_list if h.pending_bonus_note) or None
        ),
        twr_excluded_count=totals.twr_excluded_count,
        returns_left_out=[
            (code, RETURN_LEFT_OUT_LABELS[code], n, code in TWR_LEFT_OUT_REASONS)
            for code, n in totals.left_out_counts
        ],
        net_worth_quality=net_quality,
        day_change_quality=day_quality,
        invested_quality=invested_quality,
        gain_quality=gain_quality,
        xirr_quality=xirr_quality,
        twr_quality=twr_quality,
        quality_pan_id=ov_pid,
        price_dates=list(provenance["price_dates"]),
        statement_dates=dict(provenance["statement_dates"]),
        import_dates=dict(provenance["import_dates"]),
        look_through_dates=list(provenance["look_through_dates"]),
    )
