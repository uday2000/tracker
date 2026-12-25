import React from "react";
import type { components } from "../../api/schema";
import { beforeEpfTaxableStart } from "../../lib/eventEdit";
import {
  chosenAccountId,
  eventTypesForKind,
  manualAccountChoices,
} from "../../lib/manualAccounts";
import {
  instrumentNamePlaceholder,
  manualFieldPlan,
  showsInstrumentIdentifiers,
} from "../../lib/manualEntry";
import { panOptionLabel } from "../../lib/pan";

type PanDto = components["schemas"]["PanDto"];
type AccountDto = components["schemas"]["AccountDto"];

export interface ManualFormState {
  pan: string;
  kind: string;
  name: string;
  ticker: string;
  isin: string;
  event_type: string;
  trade_date: string;
  quantity: string;
  price: string;
  amount: string;
  fees: string;
  employee_amount: string;
  employer_amount: string;
  taxable_corpus: string;
  account_id: string;
  account_external_id: string;
}

const sectionLegend =
  "text-[11px] font-semibold uppercase tracking-wide text-[var(--cv-ink-muted)] mb-1";
const fieldLabel = "text-[12px] font-semibold text-[var(--cv-ink-muted)]";
const fieldInput =
  "mt-1 w-full px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)]";

export const ManualEventFields: React.FC<{
  pans: PanDto[];
  accounts?: AccountDto[];
  mForm: ManualFormState;
  setMForm: React.Dispatch<React.SetStateAction<ManualFormState>>;
  customPanMode: boolean;
  setCustomPanMode: React.Dispatch<React.SetStateAction<boolean>>;
  computedAmount: number | null;
  privacy: boolean;
  searchSlot?: React.ReactNode;
  onKindChange: (nextKind: string) => void;
  kindInputRef?: React.RefObject<HTMLSelectElement | null>;
}> = ({
  pans,
  accounts = [],
  mForm,
  setMForm,
  customPanMode,
  setCustomPanMode,
  computedAmount,
  privacy,
  searchSlot,
  onKindChange,
  kindInputRef,
}) => {
  const choices = manualAccountChoices(accounts, mForm.pan, mForm.kind, mForm.isin);
  const plan = manualFieldPlan(mForm.kind, mForm.event_type);

  const handleEventTypeChange = (nextEvent: string) => {
    setMForm((prev) => ({
      ...prev,
      event_type: nextEvent,
      amount: "",
      employee_amount:
        prev.kind === "epf" && nextEvent === "CONTRIBUTION" ? prev.employee_amount : "",
      employer_amount:
        prev.kind === "epf" && nextEvent === "CONTRIBUTION" ? prev.employer_amount : "",
      taxable_corpus:
        prev.kind === "epf" && nextEvent === "OPENING_LOT" ? prev.taxable_corpus : "",
    }));
  };

  return (
    <>
      <fieldset className="min-w-0 space-y-2 border-0 p-0 m-0">
        <legend className={sectionLegend}>What are you adding?</legend>
        <div className="grid grid-cols-2 gap-2">
          <label className="block">
            <span className={fieldLabel}>Asset kind</span>
            <select
              ref={kindInputRef}
              value={mForm.kind}
              onChange={(e) => onKindChange(e.target.value)}
              className={fieldInput}
            >
              <option value="equity">Indian Stock</option>
              <option value="etf">ETF</option>
              <option value="mutual_fund">Mutual Fund</option>
              <option value="sgb">SGB</option>
              <option value="epf">EPF</option>
              <option value="ppf">PPF</option>
              <option value="custom">Custom Asset</option>
            </select>
          </label>
          <label className="block">
            <span className={fieldLabel}>Event type</span>
            <select
              value={mForm.event_type}
              onChange={(e) => handleEventTypeChange(e.target.value)}
              className={fieldInput}
            >
              {eventTypesForKind(mForm.kind).map((t) => (
                <option key={t} value={t}>
                  {t}
                </option>
              ))}
            </select>
          </label>
        </div>
      </fieldset>

      <fieldset className="min-w-0 space-y-2 border-0 p-0 m-0">
        <legend className={sectionLegend}>Instrument</legend>
        {searchSlot}
        <label className="block">
          <span className={fieldLabel}>Instrument name</span>
          <input
            required
            value={mForm.name}
            onChange={(e) => setMForm({ ...mForm, name: e.target.value })}
            placeholder={instrumentNamePlaceholder(mForm.kind)}
            className={fieldInput}
          />
        </label>

        {showsInstrumentIdentifiers(mForm.kind) && (
          <div className="grid grid-cols-2 gap-2">
            <label className="block">
              <span className={fieldLabel}>ISIN (optional)</span>
              <input
                value={mForm.isin}
                onChange={(e) => {
                  const isin = e.target.value.toUpperCase();
                  setMForm((prev) => {
                    const next = { ...prev, isin };
                    if (!chosenAccountId(accounts, next)) next.account_id = "";
                    return next;
                  });
                }}
                placeholder="INE040A01034"
                className={`${fieldInput} font-mono-code`}
              />
            </label>
            <label className="block">
              <span className={fieldLabel}>Ticker (optional)</span>
              <input
                value={mForm.ticker}
                onChange={(e) =>
                  setMForm({ ...mForm, ticker: e.target.value.toUpperCase() })
                }
                placeholder="HDFCBANK"
                className={`${fieldInput} font-mono-code`}
              />
            </label>
          </div>
        )}
      </fieldset>

      <fieldset className="min-w-0 space-y-2 border-0 p-0 m-0">
        <legend className={sectionLegend}>Owner &amp; account</legend>
        <label className="block">
          <span className={fieldLabel}>Owner PAN</span>
          {pans.length > 0 && !customPanMode ? (
            <select
              value={mForm.pan}
              onChange={(e) => {
                if (e.target.value === "__custom__") {
                  setCustomPanMode(true);
                  setMForm({ ...mForm, pan: "" });
                } else {
                  setMForm({ ...mForm, pan: e.target.value });
                }
              }}
              className={`${fieldInput} text-[13px]`}
            >
              {pans.map((p) => (
                <option key={p.pan} value={p.pan}>
                  {panOptionLabel(p)}
                </option>
              ))}
              <option value="__custom__">Enter another PAN…</option>
            </select>
          ) : (
            <div className="mt-1 flex items-center gap-2">
              <input
                required
                maxLength={10}
                value={mForm.pan}
                onChange={(e) => setMForm({ ...mForm, pan: e.target.value.toUpperCase() })}
                placeholder="ABCDE1234F"
                className="flex-1 px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] font-mono-code"
              />
              {pans.length > 0 && (
                <button
                  type="button"
                  onClick={() => {
                    setCustomPanMode(false);
                    setMForm({ ...mForm, pan: pans[0].pan });
                  }}
                  className="text-[11px] text-[var(--cv-accent)] hover:underline shrink-0"
                >
                  Use saved
                </button>
              )}
            </div>
          )}
        </label>

        {choices.length > 0 && (
          <label className="block">
            <span className={fieldLabel}>Account</span>
            <select
              value={chosenAccountId(accounts, mForm)}
              onChange={(e) => setMForm({ ...mForm, account_id: e.target.value })}
              className={`${fieldInput} text-[13px]`}
            >
              <option value="">Account by name, or a new one</option>
              {choices.map((a) => (
                <option key={a.id} value={String(a.id)}>
                  {a.institution} · {a.external_id}
                </option>
              ))}
            </select>
          </label>
        )}

        {!chosenAccountId(accounts, mForm) && (
          <label className="block">
            <span className={fieldLabel}>Account name (optional)</span>
            <input
              value={mForm.account_external_id}
              onChange={(e) => setMForm({ ...mForm, account_external_id: e.target.value })}
              placeholder="e.g. HOME-1; blank uses MANUAL-<last 4 of PAN>"
              className={fieldInput}
            />
          </label>
        )}
      </fieldset>

      <fieldset className="min-w-0 space-y-2 border-0 p-0 m-0">
        <legend className={sectionLegend}>Transaction details</legend>

        {plan.mode === "units" && (
          <>
            <div className="grid grid-cols-2 gap-2">
              <label className="block">
                <span className={fieldLabel}>Trade date</span>
                <input
                  required
                  type="date"
                  value={mForm.trade_date}
                  onChange={(e) => setMForm({ ...mForm, trade_date: e.target.value })}
                  className={fieldInput}
                />
              </label>
              <label className="block">
                <span className={fieldLabel}>{plan.quantityLabel}</span>
                <input
                  required
                  value={mForm.quantity}
                  onChange={(e) => setMForm({ ...mForm, quantity: e.target.value })}
                  className={fieldInput}
                />
              </label>
            </div>

            <div className="grid grid-cols-2 gap-2">
              <label className="block">
                <span className={fieldLabel}>Price / NAV</span>
                <input
                  required
                  value={mForm.price}
                  onChange={(e) => setMForm({ ...mForm, price: e.target.value })}
                  placeholder="1750.00"
                  className={fieldInput}
                />
              </label>
              <label className="block">
                <span className={fieldLabel}>{plan.amountLabel}</span>
                <input
                  required={plan.amountRequired}
                  value={mForm.amount}
                  onChange={(e) => setMForm({ ...mForm, amount: e.target.value })}
                  placeholder={plan.amountPlaceholder}
                  className={fieldInput}
                />
              </label>
            </div>
          </>
        )}

        {plan.mode === "custom_valuation" && (
          <>
            <div className="grid grid-cols-2 gap-2">
              <label className="block">
                <span className={fieldLabel}>Trade date</span>
                <input
                  required
                  type="date"
                  value={mForm.trade_date}
                  onChange={(e) => setMForm({ ...mForm, trade_date: e.target.value })}
                  className={fieldInput}
                />
              </label>
              <label className="block">
                <span className={fieldLabel}>{plan.quantityLabel}</span>
                <input
                  required
                  value={mForm.quantity}
                  onChange={(e) => setMForm({ ...mForm, quantity: e.target.value })}
                  className={fieldInput}
                />
              </label>
            </div>
            <label className="block">
              <span className={fieldLabel}>{plan.amountLabel}</span>
              <input
                required={plan.amountRequired}
                value={mForm.amount}
                onChange={(e) => setMForm({ ...mForm, amount: e.target.value })}
                placeholder={plan.amountPlaceholder}
                className={fieldInput}
              />
            </label>
          </>
        )}

        {plan.mode === "amount" && (
          <div className="grid grid-cols-2 gap-2">
            <label className="block">
              <span className={fieldLabel}>Trade date</span>
              <input
                required
                type="date"
                value={mForm.trade_date}
                onChange={(e) => setMForm({ ...mForm, trade_date: e.target.value })}
                className={fieldInput}
              />
            </label>
            <label className="block">
              <span className={fieldLabel}>{plan.amountLabel}</span>
              <input
                required={plan.amountRequired}
                value={mForm.amount}
                onChange={(e) => setMForm({ ...mForm, amount: e.target.value })}
                placeholder={plan.amountPlaceholder}
                className={fieldInput}
              />
            </label>
          </div>
        )}

        {plan.showComputedTotal && !mForm.amount && computedAmount !== null && (
          <div className="text-[11px] text-[var(--cv-ink-muted)]">
            Computed total:{" "}
            <span className="font-semibold font-mono-code text-[var(--cv-ink)]">
              {privacy
                ? "₹ •••••"
                : `₹${computedAmount.toLocaleString("en-IN", {
                    minimumFractionDigits: 2,
                    maximumFractionDigits: 2,
                  })}`}
            </span>
          </div>
        )}

        {mForm.kind === "epf" && mForm.event_type === "CONTRIBUTION" && (
          <div className="space-y-1.5">
            <div className="grid grid-cols-2 gap-2">
              <label className="block">
                <span className={fieldLabel}>Employee amount (₹)</span>
                <input
                  value={mForm.employee_amount}
                  onChange={(e) =>
                    setMForm({ ...mForm, employee_amount: e.target.value })
                  }
                  placeholder="Optional"
                  className={fieldInput}
                />
              </label>
              <label className="block">
                <span className={fieldLabel}>Employer amount (₹)</span>
                <input
                  value={mForm.employer_amount}
                  onChange={(e) =>
                    setMForm({ ...mForm, employer_amount: e.target.value })
                  }
                  placeholder="Optional"
                  className={fieldInput}
                />
              </label>
            </div>
            <p className="text-[11px] text-[var(--cv-ink-muted)] leading-snug">
              Employee + employer must add up to the total amount. If missing, the whole
              contribution counts as the employee&apos;s and the interest split is estimated.
            </p>
          </div>
        )}

        {mForm.kind === "epf" && mForm.event_type === "OPENING_LOT" && (
          <div className="space-y-1.5">
            <label className="block">
              <span className={fieldLabel}>
                Part of this balance in the taxable account (₹)
              </span>
              <input
                value={mForm.taxable_corpus}
                onChange={(e) =>
                  setMForm({ ...mForm, taxable_corpus: e.target.value })
                }
                placeholder="Optional; leave blank if unknown"
                className={fieldInput}
              />
            </label>
            <p className="text-[11px] text-[var(--cv-ink-muted)] leading-snug">
              {beforeEpfTaxableStart(mForm.trade_date)
                ? "An opening balance before 1 April 2021 is all non-taxable."
                : "Optional. The part of this opening balance already in the taxable account; leave blank if you don't know, and interest on it will be shown as unknown."}
            </p>
          </div>
        )}
      </fieldset>
    </>
  );
};
