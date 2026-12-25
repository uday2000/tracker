import React, { useCallback, useEffect, useRef, useState } from "react";
import { apiJson } from "../../lib/api";
import type { ColumnMappingPlan } from "../../lib/inbox";

interface InstrumentChoice {
  isin?: string | null;
  ticker?: string | null;
  name?: string | null;
  kind?: string | null;
  existing?: boolean;
  [key: string]: unknown;
}

interface MappingDraft {
  file_kind?: string;
  columns?: string[];
  fields: string[];
  sheet?: string | null;
  kind: string | null;
  account_name: string;
  date_order: string | null;
  type_source: string | null;
  words: Record<string, string>;
  status_words: Record<string, Record<string, string>>;
  instruments: Record<string, InstrumentChoice>;
  amount_basis: string | null;
  charges_are_credits: boolean;
  [key: string]: unknown;
}

const DRAFT_KEYS = [
  "fields",
  "kind",
  "account_name",
  "date_order",
  "type_source",
  "words",
  "status_words",
  "instruments",
  "amount_basis",
  "charges_are_credits",
] as const;

const FIELD_OPTIONS: Array<[string, string]> = [
  ["ignore", "Not used"],
  ["date", "Date"],
  ["type", "Buy or Sell (type)"],
  ["name", "Name"],
  ["isin", "ISIN"],
  ["ticker", "Ticker"],
  ["quantity", "Quantity"],
  ["buy_quantity", "Buy quantity"],
  ["sell_quantity", "Sell quantity"],
  ["price", "Price"],
  ["amount", "Amount"],
  ["fees", "Fees or charges (added together)"],
  ["stt", "STT (securities transaction tax)"],
  ["transaction_id", "Transaction ID"],
  ["account", "Folio or account"],
];

function asDraft(plan: ColumnMappingPlan): MappingDraft {
  const raw = (plan.mapping ?? {}) as Record<string, unknown>;
  const statusRaw =
    raw.status_words && typeof raw.status_words === "object"
      ? (raw.status_words as Record<string, unknown>)
      : {};
  const statusWords: Record<string, Record<string, string>> = {};
  for (const [col, val] of Object.entries(statusRaw)) {
    if (val && typeof val === "object") {
      statusWords[col] = { ...(val as Record<string, string>) };
    }
  }
  return {
    ...raw,
    fields: Array.isArray(raw.fields) ? [...(raw.fields as string[])] : [],
    kind: typeof raw.kind === "string" ? raw.kind : null,
    account_name: typeof raw.account_name === "string" ? raw.account_name : "",
    date_order: typeof raw.date_order === "string" ? raw.date_order : null,
    type_source: typeof raw.type_source === "string" ? raw.type_source : null,
    words: (raw.words && typeof raw.words === "object"
      ? { ...(raw.words as Record<string, string>) }
      : {}) as Record<string, string>,
    status_words: statusWords,
    instruments: (raw.instruments && typeof raw.instruments === "object"
      ? { ...(raw.instruments as Record<string, InstrumentChoice>) }
      : {}) as Record<string, InstrumentChoice>,
    amount_basis: typeof raw.amount_basis === "string" ? raw.amount_basis : null,
    charges_are_credits: Boolean(raw.charges_are_credits),
  };
}

export const ColumnMappingPanel: React.FC<{
  file: File;
  fileName: string;
  initialMapping?: Record<string, unknown> | null;
  onContinue: (mapping: Record<string, unknown>) => Promise<unknown>;
  onClose: () => void;
  previewBusy?: boolean;
}> = ({ file, fileName, initialMapping, onContinue, onClose, previewBusy = false }) => {
  const [plan, setPlan] = useState<ColumnMappingPlan | null>(null);
  const [draft, setDraft] = useState<MappingDraft | null>(null);
  const [sheet, setSheet] = useState<string>("");
  const [loading, setLoading] = useState(false);
  const [slow, setSlow] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [stalePlan, setStalePlan] = useState(false);
  const seqRef = useRef(0);
  const timerRef = useRef<number | null>(null);
  const draftRef = useRef<MappingDraft | null>(null);
  const sheetRef = useRef<string>("");
  const inFlightRef = useRef(false);
  const queuedPlanRef = useRef<{
    sheet: string;
    draft: MappingDraft | null;
    keepSheet: boolean;
  } | null>(null);
  const sectionRef = useRef<HTMLElement | null>(null);
  const errorRef = useRef<HTMLDivElement | null>(null);
  const firstFocusDoneRef = useRef(false);
  const focusAfterLoadRef = useRef(false);

  const applyDraft = (next: MappingDraft | null) => {
    draftRef.current = next;
    setDraft(next);
  };

  const draftDiffers = (sent: MappingDraft | null) => {
    const current = draftRef.current;
    if (!current) return false;
    if (!sent) return true;
    return DRAFT_KEYS.some(
      (key) => JSON.stringify(current[key]) !== JSON.stringify(sent[key])
    );
  };

  const queuePlan = useCallback(
    (
      nextSheet: string,
      nextDraft: MappingDraft | null,
      opts: { keepSheet?: boolean } = {}
    ) => {
      queuedPlanRef.current = {
        sheet: nextSheet,
        draft: nextDraft ? ({ ...nextDraft } as MappingDraft) : null,
        keepSheet: Boolean(opts.keepSheet),
      };
      if (inFlightRef.current) return;
      inFlightRef.current = true;
      void (async () => {
        setLoading(true);
        try {
          while (queuedPlanRef.current) {
            const job = queuedPlanRef.current;
            queuedPlanRef.current = null;
            const seq = ++seqRef.current;
            const sentDraft = job.draft;
            setError(null);
            try {
              const fd = new FormData();
              fd.append("file", file);
              if (job.sheet) fd.append("sheet", job.sheet);
              if (sentDraft) fd.append("mapping", JSON.stringify(sentDraft));
              const res = await apiJson<ColumnMappingPlan>("/api/imports/mapping/plan", {
                method: "POST",
                body: fd,
              });
              if (seq !== seqRef.current) continue;
              if (queuedPlanRef.current || draftDiffers(sentDraft)) {
                // Answers changed while this read ran: show only the result for the newest ones.
                queuedPlanRef.current = {
                  sheet: sheetRef.current,
                  draft: draftRef.current ? ({ ...draftRef.current } as MappingDraft) : null,
                  keepSheet: true,
                };
                continue;
              }
              const incoming = asDraft(res);
              applyDraft(incoming);
              setPlan(res);
              setStalePlan(false);
              if (!job.keepSheet) {
                const selected = res.selected_sheet ?? job.sheet ?? "";
                setSheet(selected);
                sheetRef.current = selected;
              }
            } catch (err) {
              if (seq !== seqRef.current) continue;
              if (queuedPlanRef.current || draftDiffers(sentDraft)) {
                queuedPlanRef.current = {
                  sheet: sheetRef.current,
                  draft: draftRef.current ? ({ ...draftRef.current } as MappingDraft) : null,
                  keepSheet: true,
                };
                continue;
              }
              setError(err instanceof Error ? err.message : "Could not read this file");
              setStalePlan(true);
            }
          }
        } finally {
          inFlightRef.current = false;
          setLoading(false);
        }
      })();
    },
    [file]
  );

  useEffect(() => {
    if (!loading) {
      setSlow(false);
      return;
    }
    const timer = window.setTimeout(() => setSlow(true), 2000);
    return () => window.clearTimeout(timer);
  }, [loading]);

  useEffect(() => {
    const firstSheet =
      typeof initialMapping?.sheet === "string" ? initialMapping.sheet : "";
    setSheet(firstSheet);
    sheetRef.current = firstSheet;
    const initial = initialMapping ? asDraft({ mapping: initialMapping } as ColumnMappingPlan) : null;
    queuePlan(firstSheet, initial);
    return () => {
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [queuePlan]);

  useEffect(() => {
    if (plan && !firstFocusDoneRef.current) {
      firstFocusDoneRef.current = true;
      window.setTimeout(() => {
        if (!sectionRef.current?.contains(document.activeElement)) {
          sectionRef.current?.focus();
        }
      }, 0);
    }
  }, [plan]);

  useEffect(() => {
    if (error) {
      window.setTimeout(() => errorRef.current?.focus(), 0);
    }
  }, [error]);

  useEffect(() => {
    if (!loading && plan && focusAfterLoadRef.current) {
      focusAfterLoadRef.current = false;
      window.setTimeout(() => sectionRef.current?.focus(), 0);
    }
  }, [loading, plan]);

  const refresh = (next: MappingDraft, delay = 0) => {
    applyDraft(next);
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    const run = () =>
      queuePlan(sheetRef.current, draftRef.current, { keepSheet: true });
    if (delay > 0) {
      timerRef.current = window.setTimeout(run, delay);
    } else {
      run();
    }
  };

  if (!plan && loading) {
    return (
      <div className="mt-3 p-3 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[12px] text-[var(--cv-ink-muted)]">
        {slow
          ? "Still reading the columns, or waiting for another file to finish…"
          : "Reading the columns…"}
      </div>
    );
  }
  if (!plan || !draft) {
    return (
      <div className="mt-3 p-3 rounded-[2px] border border-[var(--cv-error)] bg-[var(--cv-error-soft)] text-[12px] text-[var(--cv-error)] space-y-2">
        <div role="alert">{error ?? "Could not read the columns of this file."}</div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => queuePlan(sheetRef.current, draftRef.current, { keepSheet: true })}
            className="px-2.5 py-1 rounded-[2px] bg-[var(--cv-accent)] text-[var(--cv-accent-ink)] font-semibold"
          >
            Try again
          </button>
          <button
            type="button"
            onClick={onClose}
            className="px-2.5 py-1 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[var(--cv-ink)]"
          >
            Close
          </button>
        </div>
      </div>
    );
  }

  const setField = (index: number, value: string) => {
    const current = draftRef.current ?? draft;
    const fields = [...current.fields];
    while (fields.length < plan.columns.length) fields.push("ignore");
    fields[index] = value;
    refresh({ ...current, fields });
  };

  const setInstrumentIsin = (key: string, label: string, source: string, value: string) => {
    const current = draftRef.current ?? draft;
    const previous = current.instruments[key] ?? {};
    const nextIsin = value.trim().toUpperCase();
    const previousIsin = String(previous.isin ?? "").trim().toUpperCase();
    const changedInstrument = Boolean(nextIsin) && nextIsin !== previousIsin;
    const instruments = {
      ...current.instruments,
      [key]: changedInstrument
        ? { isin: nextIsin, kind: current.kind }
        : {
            ...previous,
            isin: nextIsin,
            name: previous.name || label,
            ticker: previous.ticker ?? (source === "ticker" ? label : null),
            kind: current.kind,
          },
    };
    refresh({ ...current, instruments }, 400);
  };

  const deleteSaved = async () => {
    if (!plan.saved_mapping) return;
    setBusy(true);
    setError(null);
    try {
      await apiJson(`/api/imports/mapping/saved/${plan.saved_mapping.id}`, {
        method: "DELETE",
      });
      focusAfterLoadRef.current = true;
      queuePlan(sheetRef.current, draftRef.current, { keepSheet: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not delete the saved mapping");
    } finally {
      setBusy(false);
    }
  };

  const continueToPreview = async () => {
    setBusy(true);
    setError(null);
    try {
      const current = draftRef.current ?? draft;
      await onContinue({
        ...current,
        file_kind: plan.file_kind,
        columns: plan.columns.map((c) => c.name),
        sheet: plan.selected_sheet ?? (sheetRef.current || null),
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not read this file with these columns");
    } finally {
      setBusy(false);
    }
  };

  const amountQuestion = plan.questions.amount_basis ?? {
    needed: false,
    value: null,
    reason: null,
  };
  const creditQuestion = plan.questions.charges_are_credits ?? {
    needed: false,
    value: false,
    reason: null,
  };
  const statusColumns = plan.questions.status_columns ?? [];
  const dateQuestion = plan.questions.date_order;
  const typeQuestion = plan.questions.type_source;
  const setStatusMeaning = (column: string, word: string, value: string) => {
    const current = draftRef.current ?? draft;
    const statusWords = {
      ...current.status_words,
      [column]: { ...(current.status_words[column] ?? {}), [word]: value },
    };
    refresh({ ...current, status_words: statusWords });
  };

  return (
    <section
      ref={sectionRef}
      tabIndex={-1}
      aria-label="Match the columns yourself"
      className="mt-3 p-3.5 sm:p-4 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] space-y-5"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h3 className="text-[14px] font-semibold">Match the columns yourself</h3>
          <p className="text-[12px] text-[var(--cv-ink-muted)]">
            {fileName}. Nothing is written to the ledger until you review the normal preview.
          </p>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="px-2.5 py-1 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-raised)] text-[12px]"
        >
          Close
        </button>
      </div>

      <fieldset className="border-0 p-0 m-0 min-w-0 space-y-5">
      {plan.sheets.length > 1 && (
        <label className="block max-w-[420px]">
          <span className="text-[12px] font-semibold text-[var(--cv-ink-muted)]">
            Which sheet should I read?
          </span>
          <select
                        aria-label="Which sheet should I read?"
            value={sheet}
            onChange={(e) => {
              const next = e.target.value;
              setSheet(next);
              sheetRef.current = next;
              queuePlan(next, null);
            }}
            className="mt-2 w-full px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-raised)] text-[13px]"
          >
            <option value="">Choose a sheet…</option>
            {plan.sheets.map((s) => (
              <option key={s.name} value={s.name}>
                {s.name}
                {s.hidden ? " (hidden)" : ""}
              </option>
            ))}
          </select>
        </label>
      )}

      {plan.hidden_sheet_notice && (
        <div
          role="note"
          className="p-2.5 rounded-[2px] border border-[var(--cv-warning)] bg-[var(--cv-warning-soft)] text-[12px] text-[var(--cv-warning)]"
        >
          {plan.hidden_sheet_notice}
        </div>
      )}
      {plan.formula_notice && (
        <div
          role="note"
          className="p-2.5 rounded-[2px] border border-[var(--cv-warning)] bg-[var(--cv-warning-soft)] text-[12px] text-[var(--cv-warning)]"
        >
          {plan.formula_notice}
        </div>
      )}

      {plan.columns.length === 0 ? (
        <div className="text-[12px] text-[var(--cv-ink-muted)]">
          {plan.sheet_question
            ? "Choose which sheet to read to see its columns."
            : "No column headings were found."}
        </div>
      ) : (
        <>
          <div className="space-y-2.5">
            <h4 className="text-[13px] font-semibold">Columns</h4>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              {plan.columns.map((c) => (
                <label
                  key={c.index}
                  className="block p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-raised)]"
                >
                  <span className="block text-[12px] font-semibold break-words">
                    {c.name}
                  </span>
                  <span className="block text-[11px] text-[var(--cv-ink-muted)] mt-0.5">
                    What this column means
                  </span>
                  <select
                                        aria-label={`Meaning for ${c.name}`}
                    value={draft.fields[c.index] ?? "ignore"}
                    onChange={(e) => setField(c.index, e.target.value)}
                    className="mt-2 w-full px-2 py-1 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[12px]"
                  >
                    {FIELD_OPTIONS.map(([value, label]) => (
                      <option key={value} value={value}>
                        {label}
                      </option>
                    ))}
                  </select>
                </label>
              ))}
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <label className="block">
              <span className="text-[12px] font-semibold text-[var(--cv-ink-muted)]">
                What kind of holdings are in this file?
              </span>
              <select
                                aria-label="What kind of holdings are in this file?"
                value={draft.kind ?? ""}
                onChange={(e) => {
                  const next = e.target.value || null;
                  const current = draftRef.current ?? draft;
                  const instruments: Record<string, InstrumentChoice> = {};
                  for (const [key, value] of Object.entries(current.instruments)) {
                    instruments[key] = { ...value, kind: next };
                  }
                  refresh({ ...current, kind: next, instruments });
                }}
                className="mt-2 w-full px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface-raised)] text-[13px]"
              >
                <option value="">Choose…</option>
                <option value="shares_etf">Shares or ETFs</option>
                <option value="mutual_fund">Mutual funds</option>
              </select>
            </label>
            <label className="block">
              <span className="text-[12px] font-semibold text-[var(--cv-ink-muted)]">
                Account name
              </span>
              <input
                                type="text"
                aria-label="Account name"
                value={draft.account_name}
                onChange={(e) =>
                  refresh({ ...(draftRef.current ?? draft), account_name: e.target.value }, 350)
                }
                placeholder="For example Groww, or my folio"
                className="mt-2 w-full px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface-raised)] text-[13px]"
              />
            </label>
          </div>

          {amountQuestion.needed && (
            <label className="block max-w-[460px]">
              <span className="text-[12px] font-semibold text-[var(--cv-ink-muted)]">
                The amount is:
              </span>
              <select
                                aria-label="The amount is"
                value={draft.amount_basis ?? ""}
                onChange={(e) =>
                  refresh({
                    ...(draftRef.current ?? draft),
                    amount_basis: e.target.value || null,
                  })
                }
                className="mt-2 w-full px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface-raised)] text-[13px]"
              >
                <option value="">Choose…</option>
                <option value="before_charges">Before charges</option>
                <option value="after_charges">After charges</option>
              </select>
              {amountQuestion.reason && (
                <span className="block mt-1 text-[11px] text-[var(--cv-warning)]">
                  {amountQuestion.reason}
                </span>
              )}
            </label>
          )}

          {creditQuestion.needed && (
            <label className="flex items-start gap-2 text-[12px]">
              <input
                                type="checkbox"
                aria-label="Negative charges are credits"
                checked={draft.charges_are_credits}
                onChange={(e) =>
                  refresh({
                    ...(draftRef.current ?? draft),
                    charges_are_credits: e.target.checked,
                  })
                }
                className="mt-0.5"
              />
              <span>
                Negative charges are credits
                {creditQuestion.reason ? (
                  <span className="block text-[11px] text-[var(--cv-warning)]">
                    {creditQuestion.reason}
                  </span>
                ) : null}
              </span>
            </label>
          )}

          {(dateQuestion.needed || dateQuestion.value) && (
            <label className="block max-w-[460px]">
              <span className="text-[12px] font-semibold text-[var(--cv-ink-muted)]">
                How are dates written in this file?
              </span>
              <select
                                aria-label="Date order"
                value={draft.date_order ?? ""}
                onChange={(e) =>
                  refresh({
                    ...(draftRef.current ?? draft),
                    date_order: e.target.value || null,
                  })
                }
                className="mt-2 w-full px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface-raised)] text-[13px]"
              >
                <option value="">Choose the date order…</option>
                <option value="dmy">Day / Month / Year (10/04/2026 is 10 Apr 2026)</option>
                <option value="mdy">Month / Day / Year (04/10/2026 is 10 Apr 2026)</option>
              </select>
              {dateQuestion.reason && (
                <span className="block mt-1 text-[11px] text-[var(--cv-warning)]">
                  {dateQuestion.reason}
                </span>
              )}
            </label>
          )}

          {typeQuestion.needed && (
            <label className="block max-w-[460px]">
              <span className="text-[12px] font-semibold text-[var(--cv-ink-muted)]">
                How do we tell a buy from a sell?
              </span>
              <select
                                aria-label="How do we tell a buy from a sell?"
                value={draft.type_source ?? ""}
                onChange={(e) =>
                  refresh({
                    ...(draftRef.current ?? draft),
                    type_source: e.target.value || null,
                  })
                }
                className="mt-2 w-full px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface-raised)] text-[13px]"
              >
                <option value="">Choose…</option>
                <option value="quantity_sign">
                  The sign of the Quantity column (a negative quantity is a sell)
                </option>
                <option value="buy_sell_columns">
                  Separate Buy and Sell quantity columns
                </option>
                <option value="all_purchases">All rows are purchases</option>
              </select>
            </label>
          )}

          {plan.questions.words.length > 0 && (
            <div className="space-y-2.5">
              <h4 className="text-[13px] font-semibold">Words in the type column</h4>
              <div className="space-y-2.5">
                {plan.questions.words.map((w) => (
                  <div
                    key={w.word}
                    className="p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-raised)] space-y-1.5"
                  >
                    <label className="block">
                      <span className="block text-[12px] font-semibold">
                        What does “{w.word}” mean? ({w.count} row
                        {w.count === 1 ? "" : "s"})
                      </span>
                      <select
                                                aria-label={`Meaning of ${w.word}`}
                        value={draft.words[w.word] ?? ""}
                        onChange={(e) => {
                          const value = e.target.value;
                          const current = draftRef.current ?? draft;
                          const words = { ...current.words };
                          if (value) words[w.word] = value;
                          else delete words[w.word];
                          refresh({ ...current, words });
                        }}
                        className="block mt-2 w-full max-w-[420px] px-2 py-1 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[12px]"
                      >
                        {!w.restricted && <option value="">Choose a meaning…</option>}
                        {w.allowed.includes("buy") && <option value="buy">Buy</option>}
                        {w.allowed.includes("sell") && <option value="sell">Sell</option>}
                        <option value="leave_out">Leave these rows out</option>
                      </select>
                    </label>
                    {w.restricted && (
                      <div className="text-[11px] text-[var(--cv-ink-muted)]">{w.note}</div>
                    )}
                  </div>
                ))}
              </div>
            </div>
          )}

          {statusColumns.length > 0 && (
            <div className="space-y-2.5">
              <h4 className="text-[13px] font-semibold">Order status columns</h4>
              {statusColumns.map((col) => (
                <div
                  key={col.column_index}
                  className="p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-raised)] space-y-2.5"
                >
                  <div className="text-[12px] font-semibold">{col.column}</div>
                  {col.words.map((w) => (
                    <label key={w.word} className="block">
                      <span className="block text-[12px]">
                        What does “{w.word}” mean in {col.column}? ({w.count} row
                        {w.count === 1 ? "" : "s"})
                      </span>
                      <select
                                                aria-label={`Meaning of status ${w.word} in ${col.column}`}
                        value={draft.status_words[col.column]?.[w.word] ?? ""}
                        onChange={(e) =>
                          setStatusMeaning(col.column, w.word, e.target.value)
                        }
                        className="block mt-2 w-full max-w-[420px] px-2 py-1 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[12px]"
                      >
                        <option value="">Choose a meaning…</option>
                        <option value="use">Use these rows</option>
                        <option value="leave_out">Leave these rows out</option>
                      </select>
                    </label>
                  ))}
                </div>
              ))}
            </div>
          )}

          {plan.questions.instruments.length > 0 && (
            <div className="space-y-2.5">
              <h4 className="text-[13px] font-semibold">Instruments</h4>
              <div className="space-y-2.5">
                {plan.questions.instruments.map((q) => {
                  const current = draft.instruments[q.key];
                  const chosenIsin = current?.isin ?? "";
                  const candidateValue = (c: {
                    isin?: string | null;
                    ticker?: string | null;
                    name: string;
                  }) => c.isin ?? `__existing__:${c.ticker ?? c.name}`;
                  const chosenExistingValue =
                    !chosenIsin && current?.existing
                      ? `__existing__:${current.ticker ?? current.name}`
                      : "";
                  const candidateMatch = q.candidates.some(
                    (c) => c.isin === chosenIsin || candidateValue(c) === chosenExistingValue
                  );
                  const selectedValue = candidateMatch
                    ? chosenIsin || chosenExistingValue
                    : chosenIsin || current?.existing
                    ? "__new__"
                    : "";
                  return (
                    <div
                      key={q.key}
                      className="p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-raised)] space-y-2.5"
                    >
                      <div className="text-[12px] font-semibold">
                        Which instrument is “{q.label}”? ({q.count} row
                        {q.count === 1 ? "" : "s"})
                      </div>
                      {q.candidates.length > 0 && (
                        <label className="block">
                          <span className="block text-[11px] text-[var(--cv-ink-muted)]">
                            Closest matches in your catalogue
                          </span>
                          <select
                                                        aria-label={`Instrument for ${q.label}`}
                            value={selectedValue}
                            onChange={(e) => {
                              const value = e.target.value;
                              const currentDraft = draftRef.current ?? draft;
                              const instruments = { ...currentDraft.instruments };
                              if (!value) {
                                delete instruments[q.key];
                              } else if (value === "__new__") {
                                instruments[q.key] = {
                                  isin: "",
                                  name: q.label,
                                  ticker: q.source === "ticker" ? q.label : null,
                                  kind: currentDraft.kind,
                                };
                              } else if (value.startsWith("__existing__:")) {
                                const candidate = q.candidates.find(
                                  (c) => candidateValue(c) === value
                                );
                                instruments[q.key] = {
                                  isin: candidate?.isin ?? null,
                                  name: candidate?.name ?? q.label,
                                  ticker: candidate?.ticker ?? null,
                                  kind: candidate?.kind ?? currentDraft.kind,
                                  existing: true,
                                };
                              } else {
                                const candidate = q.candidates.find(
                                  (c) => c.isin === value
                                );
                                instruments[q.key] = {
                                  isin: candidate?.isin ?? value,
                                  name: candidate?.name ?? q.label,
                                  ticker:
                                    candidate?.ticker ??
                                    (q.source === "ticker" ? q.label : null),
                                  kind: candidate?.kind ?? currentDraft.kind,
                                };
                              }
                              refresh({ ...currentDraft, instruments });
                            }}
                            className="block mt-2 w-full px-2 py-1 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[12px]"
                          >
                            <option value="">Choose an instrument…</option>
                            {q.candidates.map((c) => (
                              <option key={`${c.isin ?? c.name}`} value={candidateValue(c)}>
                                {c.name}
                                {c.ticker ? ` (${c.ticker})` : ""}
                                {c.isin ? ` · ${c.isin}` : ""}
                              </option>
                            ))}
                            <option value="__new__">Enter an ISIN instead…</option>
                          </select>
                        </label>
                      )}
                      <label className="block">
                        <span className="block text-[11px] text-[var(--cv-ink-muted)]">
                          {q.candidates.length > 0
                            ? "Or enter its ISIN"
                            : "Enter its ISIN (a new instrument is saved with that ISIN)"}
                        </span>
                        <input
                                                    type="text"
                          aria-label={`ISIN for ${q.label}`}
                          value={chosenIsin}
                          onChange={(e) =>
                            setInstrumentIsin(q.key, q.label, q.source, e.target.value)
                          }
                          placeholder="For example INF123A01010"
                          className="block mt-2 w-full max-w-[260px] px-2 py-1 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] font-mono-code text-[12px]"
                        />
                      </label>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </>
      )}

      {plan.left_out.length > 0 && (
        <div className="text-[12px] text-[var(--cv-ink-muted)]">
          <span className="font-semibold text-[var(--cv-ink)]">Left out: </span>
          {plan.left_out
            .map(
              (r) => `${r.reason} (${r.count} row${r.count === 1 ? "" : "s"})`
            )
            .join(", ")}
          .
        </div>
      )}

      {plan.sample_rows.length > 0 && (
        <div className="space-y-1.5">
          <h4 className="text-[13px] font-semibold">First rows as Chavanni reads them</h4>
          <div
            tabIndex={0}
            role="region"
            aria-label="First rows as Chavanni reads them (scrollable table)"
            className="border border-[var(--cv-rule)] rounded-[2px] overflow-x-auto"
          >
            <table className="cv-ledger-table">
              <thead>
                <tr>
                  <th>Date</th>
                  <th>Type</th>
                  <th>Name</th>
                  <th className="num">Quantity</th>
                  <th className="num">Price</th>
                  <th className="num">Amount</th>
                  <th className="num">Fees</th>
                </tr>
              </thead>
              <tbody>
                {plan.sample_rows.map((row, idx) => (
                  <tr key={idx}>
                    <td className="whitespace-nowrap">{row.date}</td>
                    <td>{row.event_type}</td>
                    <td className="whitespace-normal">{row.name}</td>
                    <td className="num">{row.quantity}</td>
                    <td className="num">{row.price}</td>
                    <td className="num">{row.amount}</td>
                    <td className="num">{row.fees}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {plan.errors.length > 0 && (
        <div
          role="alert"
          className="p-2.5 rounded-[2px] border border-[var(--cv-error)] bg-[var(--cv-error-soft)] text-[12px] text-[var(--cv-error)] space-y-1"
        >
          <div className="font-semibold">
            Fix these before importing ({plan.error_count} error
            {plan.error_count === 1 ? "" : "s"})
          </div>
          <ul className="list-disc pl-5 space-y-0.5">
            {plan.errors.map((e, idx) => (
              <li key={idx}>{e}</li>
            ))}
          </ul>
          {plan.error_count > plan.errors.length && (
            <div>and {plan.error_count - plan.errors.length} more errors.</div>
          )}
        </div>
      )}

      {!stalePlan && plan.missing.length > 0 && (
        <div
          role="status"
          aria-live="polite"
          aria-atomic="true"
          className="p-2.5 rounded-[2px] border border-[var(--cv-warning)] bg-[var(--cv-warning-soft)] text-[12px] text-[var(--cv-warning)] space-y-1"
        >
          <div className="font-semibold">Still needed</div>
          <ul className="list-disc pl-5 space-y-0.5">
            {plan.missing.map((m, idx) => (
              <li key={idx}>{m}</li>
            ))}
          </ul>
        </div>
      )}

      {error && (
        <div
          ref={errorRef}
          tabIndex={-1}
          role="alert"
          className="p-2.5 rounded-[2px] border border-[var(--cv-error)] bg-[var(--cv-error-soft)] text-[12px] text-[var(--cv-error)] space-y-2"
        >
          <div>{error}</div>
          <button
            type="button"
            disabled={loading}
            onClick={() => queuePlan(sheetRef.current, draftRef.current, { keepSheet: true })}
            className="px-2.5 py-1 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[var(--cv-ink)] disabled:opacity-50"
          >
            Try again
          </button>
        </div>
      )}

      {plan.saved_mapping && (
        <div className="flex flex-wrap items-center justify-between gap-2 p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-raised)] text-[12px]">
          <span>Saved mapping for these columns is filled in. Change anything you need.</span>
          <button
            type="button"
            disabled={busy || loading || previewBusy}
            onClick={() => void deleteSaved()}
            className="px-2.5 py-1 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[12px] disabled:opacity-50"
          >
            Delete saved mapping
          </button>
        </div>
      )}

      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          disabled={!plan.can_preview || busy || loading || previewBusy}
          onClick={() => void continueToPreview()}
          className="px-4 py-2 rounded-[2px] bg-[var(--cv-accent)] hover:bg-[var(--cv-accent-hover)] text-[var(--cv-accent-ink)] text-[13px] font-semibold disabled:opacity-50"
        >
          {busy ? "Reading…" : "Continue to preview"}
        </button>
        {loading && (
          <span className="text-[12px] text-[var(--cv-ink-muted)]">
            {slow
              ? "Still reading the columns, or waiting for another file to finish…"
              : "Checking the columns…"}
          </span>
        )}
      </div>
      </fieldset>
    </section>
  );
};
