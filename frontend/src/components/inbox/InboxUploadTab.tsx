import { BookOpen, ChevronDown, ChevronRight, Download, Upload, X } from "lucide-react";
import React, { useEffect, useRef } from "react";
import { InboxErrorBanner } from "./InboxErrorBanner";
import { InboxPreview } from "./InboxPreview";
import type { InboxImportState } from "../../hooks/useInboxImport";
import { fileId, type AccountDto, type PanDto } from "../../lib/inbox";
import { maskPanText } from "../../lib/pan";
import { CDSL_CSV_SOURCE_KIND, CDSL_TILDE_SOURCE_KIND, HDFC_SOURCE_KIND, STATEMENT_FILE_ACCEPT } from "../../lib/sourceLabels";

export const InboxUploadTab: React.FC<{
  s: InboxImportState;
  pans: PanDto[];
  accounts: AccountDto[];
  privacy: boolean;
}> = ({ s, pans, accounts, privacy }) => {
  const { files, dragActive, setDragActive, fileInputRef, password, setPassword, sourceKind, setSourceKind, stepText, batchItems, commitResult, previewing, previewSlow, committing, error, guideOpen, setGuideOpen, addFiles, removeFile, clearAllFiles, handlePreview, downloadCsvTemplate, currentStep } = s;
  const commitResultRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    if (commitResult) commitResultRef.current?.focus();
  }, [commitResult]);
  return (
    <div className="space-y-4">
          {/* 3-Step Import Progress Header */}
          <div className="cv-card px-4 py-2.5 flex flex-wrap items-center gap-3 text-[12px]">
            {(
              [
                [1, "Select files"],
                [2, "Review changes & account owners"],
                [3, "Add to ledger"],
              ] as const
            ).map(([stepNum, label], idx) => {
              const active = currentStep === stepNum;
              const done = currentStep > stepNum;
              return (
                <React.Fragment key={stepNum}>
                  {idx > 0 && <span className="text-[var(--cv-rule-strong)]">→</span>}
                  <div
                    className={`inline-flex items-center gap-1.5 ${
                      active
                        ? "font-semibold text-[var(--cv-accent)]"
                        : done
                        ? "text-[var(--cv-gain)] font-semibold"
                        : "text-[var(--cv-ink-muted)]"
                    }`}
                  >
                    <span
                      className={`w-5 h-5 rounded-full inline-flex items-center justify-center text-[11px] font-semibold ${
                        active
                          ? "bg-[var(--cv-accent)] text-[var(--cv-accent-ink)]"
                          : done
                          ? "bg-[var(--cv-gain-soft)] text-[var(--cv-gain)] border border-[var(--cv-gain)]/40"
                          : "bg-[var(--cv-surface-sunken)] text-[var(--cv-ink-muted)]"
                      }`}
                    >
                      {done ? "✓" : stepNum}
                    </span>
                    <span>{label}</span>
                  </div>
                </React.Fragment>
              );
            })}
          </div>

          <form onSubmit={handlePreview} className="cv-card p-5 space-y-4">
            <div className="text-[13px] text-[var(--cv-ink-muted)] leading-relaxed">
              Drop one or multiple statements (e.g. yearly Zerodha Console CSV/XLSX exports,
              CAMS/KFintech CAS PDFs, HDFC Securities AGTS trade reports, CDSL Easi transaction files or CSV, or Chavanni CSV). Preview
              shows{" "}
              <span className="font-semibold text-[var(--cv-gain)]">+ New</span>,{" "}
              <span className="font-semibold text-[var(--cv-accent)]">≈ Settles broker trades</span>,{" "}
              <span className="font-semibold text-[var(--cv-warning)]">? Needs answer</span>,{" "}
              <span className="font-semibold">= Duplicate</span>, and{" "}
              <span className="font-semibold text-[var(--cv-warning)]">! Conflict</span> before
              writing anything to your ledger.
            </div>

            <input
              ref={fileInputRef}
              type="file"
              multiple
              accept={STATEMENT_FILE_ACCEPT}
              onChange={(e) => {
                if (e.target.files?.length) addFiles(e.target.files);
                e.target.value = "";
              }}
              className="sr-only"
              tabIndex={-1}
              aria-hidden="true"
            />
            <button
              type="button"
              onDragOver={(e) => {
                e.preventDefault();
                setDragActive(true);
              }}
              onDragLeave={() => setDragActive(false)}
              onDrop={(e) => {
                e.preventDefault();
                setDragActive(false);
                if (e.dataTransfer.files?.length) {
                  addFiles(e.dataTransfer.files);
                }
              }}
              onClick={() => fileInputRef.current?.click()}
              className={`w-full p-6 rounded-[2px] border border-dashed cursor-pointer text-center transition-colors ${
                dragActive
                  ? "border-[var(--cv-accent)] bg-[var(--cv-accent-soft)]"
                  : "border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] hover:border-[var(--cv-accent)]"
              }`}
            >
              <Upload className="w-5 h-5 mx-auto mb-2 text-[var(--cv-accent)]" aria-hidden="true" />
              {files.length > 0 ? (
                <span className="block text-[13px]">
                  <span className="font-semibold text-[var(--cv-ink)]">
                    {files.length} file{files.length === 1 ? "" : "s"} queued
                  </span>{" "}
                  <span className="text-[var(--cv-ink-muted)]">— click or drop to add more</span>
                </span>
              ) : (
                <span className="block text-[13px] text-[var(--cv-ink-muted)] space-y-1">
                  <span className="block font-semibold text-[var(--cv-accent)]">
                    Drop statement files here or click to browse (single or multiple)
                  </span>
                  <span className="block text-[11px]">
                    Supports: CAMS / KFintech MF CAS PDF · NSDL / CDSL Demat CAS PDF · Zerodha
                    Console CSV / XLSX · HDFC Securities AGTS CSV · CDSL Easi transaction file or CSV · Chavanni CSV
                  </span>
                </span>
              )}
            </button>

            {files.length > 0 && (
              <div className="border border-[var(--cv-rule)] rounded-[2px] bg-[var(--cv-surface)] p-2.5 space-y-2">
                <div className="flex items-center justify-between text-[11px] text-[var(--cv-ink-muted)] px-1">
                  <span>Queued files ({files.length}, sorted by filename)</span>
                  <button
                    type="button"
                    onClick={clearAllFiles}
                    className="inline-flex items-center justify-center min-h-6 px-1 text-[var(--cv-loss)] font-semibold hover:underline"
                  >
                    Clear all
                  </button>
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {files.map((f) => {
                    const id = fileId(f);
                    return (
                      <span
                        key={id}
                        className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-raised)] text-[12px]"
                      >
                        <span className="font-semibold max-w-[220px] truncate">{maskPanText(f.name)}</span>
                        <span className="text-[11px] text-[var(--cv-ink-muted)]">
                          ({(f.size / 1024).toFixed(1)} KB)
                        </span>
                        <button
                          type="button"
                          aria-label={`Remove ${maskPanText(f.name)}`}
                          onClick={() => removeFile(id)}
                          className="inline-flex items-center justify-center min-w-6 min-h-6 text-[var(--cv-ink-muted)] hover:text-[var(--cv-loss)]"
                        >
                          <X className="w-3.5 h-3.5" />
                        </button>
                      </span>
                    );
                  })}
                </div>
              </div>
            )}

            <div className="grid grid-cols-1 md:grid-cols-2 gap-3 items-end">
              <label className="block">
                <span className="text-[12px] font-semibold text-[var(--cv-ink-muted)]">
                  CAS PDF password (if any)
                </span>
                <input
                  type="password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  placeholder="Leave blank to try saved CAS passwords from Settings"
                  className="mt-1 w-full px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[13px]"
                />
              </label>

              <label className="block">
                <span className="text-[12px] font-semibold text-[var(--cv-ink-muted)]">
                  Format override
                </span>
                <select
                  value={sourceKind}
                  onChange={(e) => setSourceKind(e.target.value)}
                  className="mt-1 w-full px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[13px]"
                >
                  <option value="">Auto-detect</option>
                  <option value="cas">CAS PDF (CAMS / KFintech / NSDL / CDSL)</option>
                  <option value="zerodha_tradebook">Zerodha Tradebook CSV</option>
                  <option value="zerodha_xlsx">Zerodha Tradebook XLSX</option>
                  <option value={HDFC_SOURCE_KIND}>HDFC Securities Equity Trade Report (AGTS CSV)</option>
                  <option value={CDSL_TILDE_SOURCE_KIND}>CDSL Easi transaction file (tilde-delimited)</option>
                  <option value={CDSL_CSV_SOURCE_KIND}>CDSL Easi Transaction-cum-Holding CSV</option>
                  <option value="chavanni_csv">Chavanni Universal CSV</option>
                </select>
              </label>
            </div>

            <div className="flex flex-wrap items-center gap-3">
              <button
                type="submit"
                disabled={files.length === 0 || previewing || committing}
                className={`inline-flex items-center gap-1.5 px-4 py-2 rounded-[2px] text-[13px] font-semibold disabled:opacity-45 transition-colors ${
                  files.length > 0 && batchItems.length === 0
                    ? "bg-[var(--cv-accent)] hover:bg-[var(--cv-accent-hover)] text-[var(--cv-accent-ink)]"
                    : "border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[var(--cv-ink)] hover:border-[var(--cv-accent)]"
                }`}
              >
                <Upload className="w-3.5 h-3.5" />
                <span>
                  {previewing
                    ? "Previewing…"
                    : files.length > 1
                    ? `Preview ${files.length} files`
                    : "Preview diff"}
                </span>
              </button>
              <button
                type="button"
                onClick={downloadCsvTemplate}
                className="inline-flex items-center gap-1.5 px-3 py-2 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[12px] text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)]"
              >
                <Download className="w-3.5 h-3.5" />
                <span>Download CSV template</span>
              </button>
              {stepText && (
                <span className="text-[12px] text-[var(--cv-ink-muted)]">
                  {stepText}
                  {previewing && previewSlow
                    ? " Still reading, or waiting for another file to finish…"
                    : ""}
                </span>
              )}
            </div>
          </form>

          {/* Collapsible Statement Export Guide */}
          <div className="cv-card overflow-hidden">
            <button
              type="button"
              onClick={() => setGuideOpen((v) => !v)}
              className="w-full px-4 py-3 flex items-center justify-between gap-2 text-left hover:bg-[var(--cv-surface-sunken)] transition-colors"
            >
              <span className="inline-flex items-center gap-2 text-[13px] font-semibold">
                <BookOpen className="w-4 h-4 text-[var(--cv-accent)]" />
                <span>How to export statements from CAMS, Zerodha &amp; CDSL</span>
              </span>
              {guideOpen ? (
                <ChevronDown className="w-4 h-4 text-[var(--cv-ink-muted)]" />
              ) : (
                <ChevronRight className="w-4 h-4 text-[var(--cv-ink-muted)]" />
              )}
            </button>
            {guideOpen && (
              <div className="px-4 pb-4 pt-2 border-t border-[var(--cv-rule)] grid grid-cols-1 md:grid-cols-2 gap-3 text-[12px]">
                <div className="p-3 rounded-[2px] bg-[var(--cv-surface)] border border-[var(--cv-rule)] space-y-1">
                  <div className="font-semibold text-[var(--cv-ink)]">
                    CAMS / KFintech / MFCentral (Mutual Funds)
                  </div>
                  <p className="text-[var(--cv-ink-muted)] leading-relaxed">
                    Request a <strong>Detailed CAS PDF</strong> (not Summary) covering your full
                    transaction history since inception: a Summary CAS has no dates or prices, so
                    returns and tax cannot be worked out from it. Save your PDF password in
                    Settings → Security &amp; Secrets for automatic unlocking.
                  </p>
                </div>
                <div className="p-3 rounded-[2px] bg-[var(--cv-surface)] border border-[var(--cv-rule)] space-y-1">
                  <div className="font-semibold text-[var(--cv-ink)]">
                    Zerodha Console (Stocks &amp; ETFs)
                  </div>
                  <p className="text-[var(--cv-ink-muted)] leading-relaxed">
                    Go to <strong>Console → Reports → Tradebook</strong>, select Segment: Equity,
                    and export XLSX or CSV. You can drop multiple financial-year files at once —
                    Chavanni sorts and deduplicates automatically.
                  </p>
                </div>
                <div className="p-3 rounded-[2px] bg-[var(--cv-surface)] border border-[var(--cv-rule)] space-y-1">
                  <div className="font-semibold text-[var(--cv-ink)]">
                    NSDL / CDSL Demat CAS &amp; CDSL Easi
                  </div>
                  <p className="text-[var(--cv-ink-muted)] leading-relaxed">
                    Drop your monthly NSDL/CDSL consolidated demat CAS PDF or CDSL Easi{" "}
                    transaction file or Transaction-cum-Holding CSV to record closing balances for
                    statement reconciliation. Credits and debits that match your broker&apos;s
                    trades settle them instead of adding units; anything else is asked about before
                    adding the rows.
                  </p>
                </div>
                <div className="p-3 rounded-[2px] bg-[var(--cv-surface)] border border-[var(--cv-rule)] space-y-1">
                  <div className="font-semibold text-[var(--cv-ink)]">
                    EPF, PPF, NPS &amp; Other Brokers
                  </div>
                  <p className="text-[var(--cv-ink-muted)] leading-relaxed">
                    Use the <strong>Chavanni CSV template</strong> above for bulk imports
                    (including NPS scheme columns), or add contributions and interest payouts
                    directly from Holdings → Add transaction or the NPS panel.
                  </p>
                </div>
              </div>
            )}
          </div>

          <InboxErrorBanner error={error} />

          {commitResult && (
            <div
              ref={commitResultRef}
              role="status"
              tabIndex={-1}
              className="p-3 rounded-[2px] border border-[var(--cv-gain)] bg-[var(--cv-gain-soft)] text-[var(--cv-gain)] text-[13px] font-semibold outline-none"
            >
              {commitResult}
            </div>
          )}

      {batchItems.length > 0 && (
        <InboxPreview s={s} pans={pans} accounts={accounts} privacy={privacy} />
      )}
    </div>
  );
};
