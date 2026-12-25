import React, { useContext } from "react";
import type { components } from "../../api/schema";
import { CostEntryForm } from "../holdings/CostEntryForm";
import { QualityBadge, QualityUiContext } from "../common/QualityBadge";
import { Money } from "../money/Money";
import { RuleDetails } from "./RuleDetails";
import type { EventEditPayload } from "../../lib/eventEdit";

type IncompleteGainRowDto = components["schemas"]["IncompleteGainRowDto"];

export const TaxIncompleteSection: React.FC<{
  incompleteRows: IncompleteGainRowDto[];
  privacy: boolean;
  costEntryKey: string | null;
  setCostEntryKey: React.Dispatch<React.SetStateAction<string | null>>;
  costEntryBusy: boolean;
  setCostEntryBusy: React.Dispatch<React.SetStateAction<boolean>>;
  onEditEvent: (eventId: number, payload: EventEditPayload) => Promise<void>;
}> = ({
  incompleteRows,
  privacy,
  costEntryKey,
  setCostEntryKey,
  costEntryBusy,
  setCostEntryBusy,
  onEditEvent,
}) => {
  const qualityUi = useContext(QualityUiContext);
  return (
        <section className="space-y-2" aria-labelledby="needs-cost-heading">
          <h3 id="needs-cost-heading" className="text-[14px] font-semibold">
            Sales needing details ({incompleteRows.length})
          </h3>
          <ul className="cv-card divide-y divide-[var(--cv-rule)]">
            {incompleteRows.map((r: IncompleteGainRowDto, index) => {
              const key = `${r.sell_event_id}-${r.lot_id}-${index}`;
              const open = costEntryKey === key && !!r.lot_event;
              const sgbProblem = (r.quality_reasons ?? []).includes("sgb_maturity_unknown");
              const needsCost =
                r.status === "needs_cost" ||
                r.status === "needs_purchase_date" ||
                r.status === "needs_cost_and_purchase_date" ||
                r.status === "needs_sgb_details_and_cost";
              return (
                <li key={key} className="p-3 space-y-2">
                  <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
                    <div className="min-w-[12rem] flex-1">
                      <div className="font-semibold text-[13px]">{r.instrument_name}</div>
                      <div className="text-[11.5px] text-[var(--cv-ink-muted)]">
                        Sold <span className="font-mono-code">{r.sell_date}</span> · {r.account_label}
                        {r.acq_date ? ` · bought ${r.acq_date}` : ""}
                      </div>

                    </div>
                    <div className="text-[12.5px] tabular-nums text-right">
                      <div>{Number(r.units).toFixed(3)} units</div>
                      <div className="text-[var(--cv-ink-muted)]">
                        Proceeds{" "}
                        {r.sale_consideration == null ? (
                          <span title="No sale price is known">unknown</span>
                        ) : (
                          <Money value={r.sale_consideration} privacy={privacy} decimals={2} />
                        )}
                      </div>
                      {r.status === "work_this_out_by_hand" && (
                        <div className="text-[var(--cv-ink-muted)]">
                          Cost{" "}
                          {r.actual_cost == null ? (
                            <span>unknown</span>
                          ) : (
                            <Money value={r.actual_cost} privacy={privacy} decimals={2} />
                          )}
                          {" · "}Gain{" "}
                          {r.gain == null ? (
                            <span>unknown</span>
                          ) : (
                            <Money value={r.gain} privacy={privacy} decimals={2} signed />
                          )}
                        </div>
                      )}
                    </div>
                    {r.unsupported && r.status !== "work_this_out_by_hand" && (
                      <span className="px-1.5 py-0.5 rounded-[2px] text-[10px] font-semibold border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)] whitespace-nowrap">
                        {`Unsupported${r.upper_limit ? " · upper limit" : ""}`}
                      </span>
                    )}
                    <QualityBadge
                      quality={r.quality}
                      subject={`Sale of ${r.instrument_name} on ${r.sell_date}`}
                    />
                    {r.status === "needs_earlier_purchase" ? (
                      <span className="text-[11.5px] text-[var(--cv-ink-muted)] max-w-[14rem]">
                        Import the earlier statement or add the purchase in Holdings
                      </span>
                    ) : r.status === "needs_sale_price" && !sgbProblem ? (
                      <span className="text-[11.5px] text-[var(--cv-ink-muted)] max-w-[14rem]">
                        Import your broker&apos;s tradebook for the price
                      </span>
                    ) : (
                      <div className="flex flex-wrap items-center gap-2">
                        {sgbProblem && (
                          <button
                            type="button"
                            onClick={() => qualityUi.navigate?.(`/holdings?instrument=${r.instrument_id}`)}
                            className="px-2.5 py-1 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface-raised)] hover:border-[var(--cv-accent)] text-[12px] font-semibold whitespace-nowrap"
                          >
                            Enter SGB details
                          </button>
                        )}
                        {needsCost && r.lot_event && (
                          <button
                            type="button"
                            onClick={() => setCostEntryKey(open ? null : key)}
                            aria-expanded={open}
                            className="px-2.5 py-1 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface-raised)] hover:border-[var(--cv-accent)] text-[12px] font-semibold whitespace-nowrap"
                          >
                            Enter cost &amp; date
                          </button>
                        )}
                        {!sgbProblem && !needsCost && r.status !== "work_this_out_by_hand" && r.lot_event && (
                          <span className="text-[11.5px] text-[var(--cv-ink-muted)]">Check this row</span>
                        )}
                        {!sgbProblem &&
                          !r.lot_event &&
                          r.status !== "needs_earlier_purchase" &&
                          r.status !== "work_this_out_by_hand" && (
                            <span className="text-[11.5px] text-[var(--cv-ink-muted)]">
                              Enter it in Holdings
                            </span>
                          )}
                      </div>
                    )}
                  </div>
                  {r.quality_note && (
                    <p className="text-[12px] leading-snug text-[var(--cv-ink)]">{r.quality_note}</p>
                  )}
                  {open && r.lot_event && (
                    <CostEntryForm
                      event={r.lot_event}
                      privacy={privacy}
                      busy={costEntryBusy}
                      onCancel={() => setCostEntryKey(null)}
                      onSubmit={async (payload) => {
                        setCostEntryBusy(true);
                        try {
                          await onEditEvent(r.lot_event!.id, payload);
                          setCostEntryKey(null);
                        } finally {
                          setCostEntryBusy(false);
                        }
                      }}
                    />
                  )}
                  <details className="text-[12px]">
                    <summary className="cursor-pointer text-[var(--cv-accent)] font-semibold">
                      Rules, cost source &amp; assumptions
                    </summary>
                    <div className="mt-2 p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-raised)]">
                      <RuleDetails
                        rules={r.rules}
                        assumptions={r.assumptions}
                        costSource={r.cost_source}
                        unsupported={r.unsupported}
                        upperLimit={r.upper_limit}
                        unsupportedNote={r.unsupported_note}
                        ruleNote={r.quality_note}
                        quality={r.quality}
                        privacy={privacy}
                      />
                    </div>
                  </details>
                </li>
              );
            })}
          </ul>
        </section>
  );
};
