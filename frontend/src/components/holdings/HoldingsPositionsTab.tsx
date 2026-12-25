import { ChevronRight } from "lucide-react";
import { EmptyState } from "../common/EmptyState";
import { InfoTip } from "../common/InfoTip";
import { LedgerTable } from "../common/LedgerTable";
import { QualityBadge } from "../common/QualityBadge";
import { Money, ReturnBadge } from "../money/Money";
import React, { useMemo } from "react";
import type { ColumnDef } from "@tanstack/react-table";
import type { components } from "../../api/schema";
import { holdingTotals } from "../../lib/holdingsTotals";
import { unmatchedBadgeLabel, unmatchedSectionTitle, unmatchedUnitVerb } from "../../lib/unmatched";
import { accountNameWithOwner } from "../../lib/pan";

type HoldingDto = components["schemas"]["HoldingDto"];
type UnmatchedSaleDto = components["schemas"]["UnmatchedSaleDto"];
type HoldingsSummaryResponse = components["schemas"]["HoldingsSummaryResponse"];

export type PosFilter = "all" | "profit" | "loss" | "regular";

export const HoldingsPositionsTab: React.FC<{
  holdings: HoldingDto[];
  unmatchedSales: UnmatchedSaleDto[];
  selectedInstrumentId?: number | null;
  privacy: boolean;
  onSelectInstrument: (id: number | null) => void;
  posFilter: PosFilter;
  onPosFilter: (filter: PosFilter) => void;
  summary?: HoldingsSummaryResponse | null;
  ownerByAccount?: Map<number, string | null>;
}> = ({
  holdings,
  unmatchedSales,
  selectedInstrumentId = null,
  privacy,
  onSelectInstrument,
  posFilter,
  onPosFilter,
  summary = null,
  ownerByAccount = new Map(),
}) => {
  const accountName = (s: UnmatchedSaleDto): string =>
    accountNameWithOwner(s.account_label, ownerByAccount.get(s.account_id));
  const costTotals = useMemo(() => holdingTotals(holdings), [holdings]);
  const totalValue = costTotals.netWorth;
  const totalCost = costTotals.invested;
  const totalGain = costTotals.gain;
  const totalGainPct = costTotals.gainPct;
  const soldOutSales = useMemo(
    () => unmatchedSales.filter((s) => !s.still_held),
    [unmatchedSales]
  );
  const hasRegularPlans = useMemo(
    () => holdings.some((h) => h.plan_type === "regular"),
    [holdings]
  );
  const filteredHoldings = useMemo(() => {
    if (posFilter === "profit") {
      return holdings.filter((h) => h.unrealized_gain !== null && Number(h.unrealized_gain) > 0);
    }
    if (posFilter === "loss") {
      return holdings.filter((h) => h.unrealized_gain !== null && Number(h.unrealized_gain) < 0);
    }
    if (posFilter === "regular") {
      return holdings.filter((h) => h.plan_type === "regular");
    }
    return holdings;
  }, [holdings, posFilter]);

  const posColumns = useMemo<ColumnDef<HoldingDto, unknown>[]>(
    () => [
      {
        accessorKey: "name",
        header: "Holding",
        cell: ({ row }) => {
          const h = row.original;
          const unmatchedSales = h.unmatched_sales ?? [];
          return (
            <div className="min-w-[165px]">
              <div className="font-semibold text-[var(--cv-ink)] flex items-center gap-1.5">
                <span className="truncate max-w-[215px]">{h.name}</span>
                {h.plan_type === "regular" && (
                  <span className="px-1.5 py-0.5 rounded-[2px] text-[10px] font-semibold border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)] shrink-0">
                    Regular
                  </span>
                )}
                {unmatchedSales.length > 0 && (
                  <span
                    title={unmatchedSales
                      .map(
                        (s) =>
                          `${s.units} units ${unmatchedUnitVerb([s])} on ${s.sell_date} (${accountName(s)}) — ${s.cause}`
                      )
                      .join("\n")}
                    className="px-1.5 py-0.5 rounded-[2px] text-[10px] font-semibold border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)] shrink-0"
                  >
                    {unmatchedBadgeLabel(unmatchedSales)}
                  </span>
                )}
                <QualityBadge quality={h.quality} subject={h.name} compact />
              </div>
              <div className="text-[11px] text-[var(--cv-ink-muted)] font-mono-code">
                {h.isin || h.ticker || h.kind.toUpperCase()}
                {h.sub_category ? ` · ${h.sub_category}` : ""}
              </div>
              {h.pending_bonus_note && (
                <div className="text-[10.5px] text-[var(--cv-warning)] leading-snug mt-0.5">
                  {h.pending_bonus_note}
                </div>
              )}
            </div>
          );
        },
      },
      {
        id: "weight",
        accessorFn: (r) =>
          totalValue !== null && totalValue > 0 && r.market_value !== null
            ? (Number(r.market_value) / totalValue) * 100
            : -1,
        header: "Weight",
        cell: ({ row }) => {
          if (totalValue === null || totalValue <= 0 || row.original.market_value === null) {
            return (
              <span className="text-[var(--cv-ink-muted)]" title={row.original.market_value === null ? "Needs a price: share unavailable" : "The total value is ₹0"}>
                —
              </span>
            );
          }
          const wt = (Number(row.original.market_value) / totalValue) * 100;
          return (
            <div className="inline-flex items-center justify-end gap-1.5">
              <div className="w-6 h-1.5 rounded-full bg-[var(--cv-surface-sunken)] overflow-hidden hidden min-[1400px]:block">
                <div
                  className="h-full rounded-full bg-[var(--cv-accent)]"
                  style={{ width: `${Math.min(100, wt * 4)}%` }}
                />
              </div>
              <span className="text-[12px] font-medium w-10 text-right">{wt.toFixed(1)}%</span>
            </div>
          );
        },
      },
      {
        id: "units",
        accessorFn: (r) => Number(r.units),
        header: "Units",
        cell: ({ row }) =>
          row.original.kind === "epf" || row.original.kind === "ppf"
            ? "—"
            : Number(row.original.units).toLocaleString("en-IN", {
                minimumFractionDigits: 2,
                maximumFractionDigits: 3,
              }),
      },
      {
        id: "avg_cost",
        accessorFn: (r) => (r.avg_cost !== null ? Number(r.avg_cost) : -1),
        header: "Avg cost",
        cell: ({ row }) =>
          row.original.kind === "epf" || row.original.kind === "ppf" || row.original.avg_cost === null ? (
            <span className="text-[var(--cv-ink-muted)]">—</span>
          ) : (
            <Money value={row.original.avg_cost} privacy={privacy} decimals={2} />
          ),
      },
      {
        id: "latest_price",
        accessorFn: (r) => (r.latest_price !== null ? Number(r.latest_price) : -1),
        header: "Price / NAV",
        cell: ({ row }) =>
          row.original.kind === "epf" || row.original.kind === "ppf" ? (
            <span className="text-[var(--cv-ink-muted)]">—</span>
          ) : (
            <div>
              <Money value={row.original.latest_price} privacy={privacy} decimals={2} />
              {row.original.price_date && (
                <div className="text-[10px] text-[var(--cv-ink-muted)]">
                  {row.original.price_date}
                </div>
              )}
            </div>
          ),
      },
      {
        id: "cost_basis",
        accessorFn: (r) => (r.cost_basis !== null ? Number(r.cost_basis) : -1),
        header: "Invested",
        cell: ({ row }) => {
          const h = row.original;
          return (
            <span className="inline-flex flex-col items-end">
              <Money value={h.cost_basis} privacy={privacy} />
              {Number(h.bonus_stripping_adjustment ?? "0") > 0 && (
                <span
                  className="text-[10px] text-[var(--cv-ink-muted)]"
                  title={h.bonus_stripping_note ?? "Bonus-stripping adjustment added to tax cost"}
                >
                  +<Money value={h.bonus_stripping_adjustment} privacy={privacy} decimals={2} /> tax
                  adjustment
                </span>
              )}
            </span>
          );
        },
      },
      {
        id: "market_value",
        accessorFn: (r) => (r.market_value !== null ? Number(r.market_value) : -1),
        header: "Market value",
        cell: ({ row }) => (
          <span className="font-semibold">
            <Money value={row.original.market_value} privacy={privacy} />
          </span>
        ),
      },
      {
        id: "unrealized_gain",
        accessorFn: (r) => (r.unrealized_gain !== null ? Number(r.unrealized_gain) : -999999999),
        header: "Unrealized P&L",
        cell: ({ row }) =>
          row.original.cost_basis === null || row.original.market_value === null ? (
            <span
              className="text-[var(--cv-ink-muted)]"
              title={
                row.original.market_value === null
                  ? "Needs a price: not guessed"
                  : "Needs the cost: not guessed"
              }
            >
              —
            </span>
          ) : (
          <Money
            value={row.original.unrealized_gain}
            privacy={privacy}
            signed
            showArrow
            pct={row.original.unrealized_gain_pct}
          />
          ),
      },
      {
        id: "xirr_pct",
        accessorFn: (r) => (r.xirr_pct !== null ? Number(r.xirr_pct) : -999),
        header: () => (
          <span className="inline-flex items-center gap-1">
            <span>XIRR</span>
            <InfoTip term="XIRR" />
          </span>
        ),
        cell: ({ row }) => (
          <div className="inline-flex items-center justify-end gap-1.5">
            <ReturnBadge
              kind="XIRR"
              ratePct={row.original.xirr_pct}
              annualised={row.original.xirr_annualised}
              leftOutNote={row.original.xirr_note}
              compact
            />
            <ChevronRight className="w-3.5 h-3.5 text-[var(--cv-ink-muted)]" />
          </div>
        ),
      },
    ],
    [privacy, totalValue, ownerByAccount]
  );

  if (holdings.length === 0 && soldOutSales.length === 0) {
    return (
      <EmptyState title="No holdings yet">
        <p>
          Import a statement or add a transaction to see units, cost, value and returns here.
        </p>
      </EmptyState>
    );
  }

  return (
    <>
      {holdings.length > 0 && (
        <div className="cv-card px-4 py-3 space-y-2 text-[13px]">
          <div className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3">
            <div className="min-w-[130px]">
              <div className="text-[11px] uppercase tracking-wider font-semibold text-[var(--cv-ink-muted)]">
                Invested
              </div>
              <div className="text-[16px] font-semibold mt-0.5 flex flex-wrap items-center gap-1.5">
                <Money value={totalCost} privacy={privacy} />
                {summary && (
                  <QualityBadge
                    quality={summary.invested_quality}
                    subject="Holdings invested"
                    compact
                  />
                )}
              </div>
            </div>
            <div className="min-w-[130px]">
              <div className="text-[11px] uppercase tracking-wider font-semibold text-[var(--cv-ink-muted)]">
                Current Value
              </div>
              <div className="text-[16px] font-semibold mt-0.5 flex flex-wrap items-center gap-1.5">
                <Money value={totalValue} privacy={privacy} />
                {summary && (
                  <QualityBadge
                    quality={summary.market_value_quality}
                    subject="Holdings current value"
                    compact
                  />
                )}
              </div>
            </div>
            <div className="min-w-[180px]">
              <div className="text-[11px] uppercase tracking-wider font-semibold text-[var(--cv-ink-muted)]">
                Unrealized P&amp;L
              </div>
              <div className="text-[16px] font-semibold mt-0.5 flex flex-wrap items-center gap-1.5">
                <Money value={totalGain} privacy={privacy} signed showArrow pct={totalGainPct} />
                {summary && (
                  <QualityBadge
                    quality={summary.gain_quality}
                    subject="Holdings unrealized P&L"
                    compact
                  />
                )}
              </div>
            </div>
            <div className="min-w-[130px]">
              <div className="text-[11px] uppercase tracking-wider font-semibold text-[var(--cv-ink-muted)]">
                Positions
              </div>
              <div className="text-[16px] font-semibold mt-0.5">
                {holdings.length}{" "}
                <span className="text-[12px] font-normal text-[var(--cv-ink-muted)]">
                  · click row
                </span>
              </div>
            </div>
          </div>

        </div>
      )}

        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="inline-flex flex-wrap items-center border border-[var(--cv-rule)] rounded-[2px] bg-[var(--cv-surface-raised)] p-0.5 text-[12px] max-w-full">
            {(
              [
                ["all", "All"],
                ["profit", "In profit"],
                ["loss", "In loss"],
                ...(hasRegularPlans ? [["regular", "Regular plans"] as const] : []),
              ] as Array<[PosFilter, string]>
            ).map(([id, lbl]) => (
              <button
                key={id}
                type="button"
                aria-pressed={posFilter === id}
                onClick={() => onPosFilter(id)}
                className={`px-2.5 py-1 rounded-[2px] transition-colors ${
                  posFilter === id
                    ? "bg-[var(--cv-accent)] text-[var(--cv-accent-ink)] font-semibold"
                    : "text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)]"
                }`}
              >
                {lbl}
              </button>
            ))}
          </div>
        </div>

        <LedgerTable
          data={filteredHoldings}
          columns={posColumns}
          emptyMessage={
            holdings.length === 0
              ? "No holdings yet. Import a statement or add a transaction."
              : "No holdings match this filter."
          }
          getRowId={(r) => r.instrument_id}
          selectedRowId={selectedInstrumentId}
          numericColumnIds={[
            "weight",
            "units",
            "avg_cost",
            "latest_price",
            "cost_basis",
            "market_value",
            "unrealized_gain",
            "xirr_pct",
          ]}
          onRowClick={(h) => onSelectInstrument(h.instrument_id)}
          footerRow={(rows) => {
            if (rows.length === 0) return undefined;
            const totals = holdingTotals(rows);
            return (
              <tr>
                <td>Total ({rows.length})</td>
                <td className="num">
                  {posFilter === "all" && (totals.netWorth ?? 0) > 0 ? "100.0%" : "—"}
                </td>
                <td className="num">—</td>
                <td className="num">—</td>
                <td className="num">—</td>
                <td className="num">
                  <Money value={totals.invested} privacy={privacy} />
                </td>
                <td className="num">
                  <Money value={totals.netWorth} privacy={privacy} />
                </td>
                <td className="num">
                  <Money
                    value={totals.gain}
                    privacy={privacy}
                    signed
                    showArrow
                    pct={totals.gainPct}
                  />
                </td>
                <td className="num">—</td>
              </tr>
            );
          }}
          renderCards={(rows, table) => {
            const totals = holdingTotals(rows);
            const currentSort = table.getState().sorting[0];
            const sortValue = currentSort
              ? `${currentSort.id}:${currentSort.desc ? "desc" : "asc"}`
              : "";
            const sortOptions: Array<[string, string]> = [
              ["", "Default order"],
              ["name:asc", "Holding (A–Z)"],
              ["name:desc", "Holding (Z–A)"],
              ["weight:desc", "Weight (high to low)"],
              ["weight:asc", "Weight (low to high)"],
              ["units:desc", "Units (high to low)"],
              ["units:asc", "Units (low to high)"],
              ["avg_cost:desc", "Avg cost (high to low)"],
              ["avg_cost:asc", "Avg cost (low to high)"],
              ["latest_price:desc", "Price / NAV (high to low)"],
              ["latest_price:asc", "Price / NAV (low to high)"],
              ["cost_basis:desc", "Invested (high to low)"],
              ["cost_basis:asc", "Invested (low to high)"],
              ["market_value:desc", "Market value (high to low)"],
              ["market_value:asc", "Market value (low to high)"],
              ["unrealized_gain:desc", "Unrealized P&L (high to low)"],
              ["unrealized_gain:asc", "Unrealized P&L (low to high)"],
              ["xirr_pct:desc", "XIRR (high to low)"],
              ["xirr_pct:asc", "XIRR (low to high)"],
            ];
            const sortKnown = sortOptions.some(([value]) => value === sortValue);
            return (
              <div className="space-y-2.5" data-testid="holdings-cards">
                <div className="flex flex-wrap items-center gap-2">
                  <label className="inline-flex items-center gap-1.5 text-[12px] text-[var(--cv-ink-muted)]">
                    <span>Sort</span>
                    <select
                      aria-label="Sort holdings by"
                      value={sortKnown ? sortValue : ""}
                      onChange={(e) => {
                        const value = e.target.value;
                        if (!value) {
                          table.setSorting([]);
                          return;
                        }
                        const [id, dir] = value.split(":");
                        table.setSorting([{ id, desc: dir === "desc" }]);
                      }}
                      className="min-h-7 px-2 py-1 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-raised)] text-[12px] text-[var(--cv-ink)]"
                    >
                      {sortOptions.map(([value, label]) => (
                        <option key={value} value={value}>
                          {label}
                        </option>
                      ))}
                    </select>
                  </label>
                  <span className="ml-auto text-[12px] text-[var(--cv-ink-muted)]">
                    {rows.length} of {holdings.length} holdings
                  </span>
                </div>
                {rows.length > 0 && (
                  <div
                    className="cv-card px-3.5 py-2.5 space-y-1.5 text-[12px]"
                    data-testid="holdings-cards-total"
                  >
                    <div className="font-semibold text-[var(--cv-ink)]">
                      Total ({rows.length})
                    </div>
                    <div className="grid grid-cols-3 gap-2">
                      <div className="min-w-0">
                        <div className="text-[10.5px] uppercase tracking-wider font-semibold text-[var(--cv-ink-muted)]">
                          Invested
                        </div>
                        <div className="font-semibold break-words">
                          <Money value={totals.invested} privacy={privacy} />
                        </div>
                      </div>
                      <div className="min-w-0">
                        <div className="text-[10.5px] uppercase tracking-wider font-semibold text-[var(--cv-ink-muted)]">
                          Market value
                        </div>
                        <div className="font-semibold break-words">
                          <Money value={totals.netWorth} privacy={privacy} />
                        </div>
                      </div>
                      <div className="min-w-0">
                        <div className="text-[10.5px] uppercase tracking-wider font-semibold text-[var(--cv-ink-muted)]">
                          Unrealized P&amp;L
                        </div>
                        <div className="font-semibold break-words">
                          <Money
                            value={totals.gain}
                            privacy={privacy}
                            signed
                            showArrow
                            pct={totals.gainPct}
                            className="!whitespace-normal break-words"
                          />
                        </div>
                      </div>
                    </div>
                  </div>
                )}
                {rows.length === 0 ? (
                  <div className="cv-card p-4 text-[12.5px] text-[var(--cv-ink-muted)] leading-relaxed">
                    {holdings.length === 0
                      ? "No holdings yet. Import a statement or add a transaction."
                      : "No holdings match this filter."}
                  </div>
                ) : (
                  rows.map((h) => {
                    const unknownGain = h.cost_basis === null || h.market_value === null;
                    return (
                      <article
                        key={h.instrument_id}
                        data-selected={selectedInstrumentId === h.instrument_id ? "true" : undefined}
                        onClick={() => onSelectInstrument(h.instrument_id)}
                        className={`cv-card p-3.5 space-y-2.5 cursor-pointer transition-colors ${
                          selectedInstrumentId === h.instrument_id ? "border-[var(--cv-accent)]" : ""
                        }`}
                      >
                        <div className="flex flex-wrap items-start justify-between gap-x-2 gap-y-1">
                          <div className="min-w-0 flex-1 basis-[12rem] space-y-0.5">
                            <div className="font-semibold text-[13.5px] leading-snug text-[var(--cv-ink)] break-words">
                              {h.name}
                            </div>
                            <div className="text-[11px] text-[var(--cv-ink-muted)] font-mono-code break-all">
                              {h.isin || h.ticker || h.kind.toUpperCase()}
                              {h.sub_category ? ` · ${h.sub_category}` : ""}
                            </div>
                          </div>
                          <div className="flex max-w-full min-w-0 flex-wrap items-center justify-end gap-1">
                            {h.plan_type === "regular" && (
                              <span className="px-1.5 py-0.5 rounded-[2px] text-[10px] font-semibold border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)]">
                                Regular
                              </span>
                            )}
                            <QualityBadge quality={h.quality} subject={h.name} compact />
                          </div>
                        </div>
                        {(h.unmatched_sales ?? []).length > 0 && (
                          <div className="text-[11px] text-[var(--cv-warning)] leading-snug">
                            {unmatchedBadgeLabel(h.unmatched_sales ?? [])}:{" "}
                            {(h.unmatched_sales ?? [])
                              .map(
                                (s) =>
                                  `${s.units} units ${unmatchedUnitVerb([s])} on ${s.sell_date} (${accountName(s)}) — ${s.cause}`
                              )
                              .join(" ")}
                          </div>
                        )}
                        {h.pending_bonus_note && (
                          <div className="text-[11px] text-[var(--cv-warning)] leading-snug">
                            {h.pending_bonus_note}
                          </div>
                        )}
                        <div className="grid grid-cols-2 gap-2 border-t border-[var(--cv-rule)] pt-2 text-[12px]">
                          <div className="min-w-0">
                            <div className="text-[10.5px] uppercase tracking-wider font-semibold text-[var(--cv-ink-muted)]">
                              Value
                            </div>
                            <div className="font-semibold text-[14px] text-[var(--cv-ink)] break-words">
                              <Money value={h.market_value} privacy={privacy} className="!whitespace-normal break-words" />
                            </div>
                          </div>
                          <div className="min-w-0 text-right">
                            <div className="text-[10.5px] uppercase tracking-wider font-semibold text-[var(--cv-ink-muted)]">
                              Unrealized P&amp;L
                            </div>
                            <div className="font-semibold text-[13px] break-words">
                              {unknownGain ? (
                                <span
                                  className="text-[var(--cv-ink-muted)]"
                                  title={
                                    h.market_value === null
                                      ? "Needs a price: not guessed"
                                      : "Needs the cost: not guessed"
                                  }
                                >
                                  —
                                </span>
                              ) : (
                                <Money
                                  value={h.unrealized_gain}
                                  privacy={privacy}
                                  signed
                                  showArrow
                                  pct={h.unrealized_gain_pct}
                                  wrapPct
                                  className="break-words"
                                />
                              )}
                            </div>
                          </div>
                        </div>
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-[11px] text-[var(--cv-ink-muted)]">
                            {h.kind === "epf" || h.kind === "ppf"
                              ? "Tap for details"
                              : `${Number(h.units).toLocaleString("en-IN", {
                                  minimumFractionDigits: 2,
                                  maximumFractionDigits: 3,
                                })} units · tap for details`}
                          </span>
                          <button
                            type="button"
                            aria-label={`View details for ${h.name}`}
                            onClick={(e) => {
                              e.stopPropagation();
                              onSelectInstrument(h.instrument_id);
                            }}
                            className="shrink-0 text-[11.5px] font-semibold text-[var(--cv-accent)] hover:underline"
                          >
                            Details →
                          </button>
                        </div>
                      </article>
                    );
                  })
                )}
              </div>
            );
          }}
        />

      {soldOutSales.length > 0 && (
        <div className="cv-card p-3.5 space-y-2">
          <div>
            <h3 className="text-[13px] font-semibold text-[var(--cv-ink)]">
              {unmatchedSectionTitle(soldOutSales)}
            </h3>
            <p className="text-[11.5px] text-[var(--cv-ink-muted)] leading-snug">
              Sold-out instruments whose units have no earlier purchase on record. They are left
              out of positions, totals and allocation until the earlier purchase is added.
            </p>
          </div>
          <div className="border border-[var(--cv-rule)] rounded-[2px] overflow-x-auto" tabIndex={0}>
            <table className="cv-ledger-table cv-ledger-table-compact">
              <thead>
                <tr>
                  <th>Sold-out instrument</th>
                  <th>Date</th>
                  <th className="num">Units</th>
                  <th>Account</th>
                  <th>Why</th>
                </tr>
              </thead>
              <tbody>
                {soldOutSales.map((sale) => (
                  <tr
                    key={`${sale.event_id}-${sale.instrument_id}`}
                    className="cursor-pointer"
                    onClick={() => onSelectInstrument(sale.instrument_id)}
                  >
                    <td>
                      <div className="font-semibold">{sale.instrument_name}</div>
                      <div className="text-[10.5px] text-[var(--cv-ink-muted)] font-mono-code">
                        {sale.isin || sale.kind?.toUpperCase() || ""}
                      </div>
                    </td>
                    <td>
                      <div className="font-mono-code text-[11.5px] whitespace-nowrap">
                        {sale.sell_date}
                      </div>
                      <div className="text-[10px] text-[var(--cv-ink-muted)]">
                        {sale.event_type}
                      </div>
                    </td>
                    <td className="num">
                      {Number(sale.units).toLocaleString("en-IN", {
                        maximumFractionDigits: 4,
                      })}
                    </td>
                    <td className="text-[11.5px]">{accountName(sale)}</td>
                    <td className="text-[11px] text-[var(--cv-ink-muted)]">{sale.cause}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </>
  );
};
