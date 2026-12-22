import React, { useMemo, useState } from "react";
import { Download, Plus, Upload } from "lucide-react";
import type { components } from "../api/schema";
import { HoldingsEventsTab } from "../components/holdings/HoldingsEventsTab";
import { HoldingsLotsTab } from "../components/holdings/HoldingsLotsTab";
import { HoldingsPositionsTab, type PosFilter } from "../components/holdings/HoldingsPositionsTab";
import { useHoldingsEvents } from "../hooks/useHoldingsEvents";
import { ShortfallNotice } from "../components/common/ShortfallNotice";
import type { EventEditPayload } from "../lib/eventEdit";

type RecentEventDto = components["schemas"]["RecentEventDto"];
type LotDto = components["schemas"]["LotDto"];
type HoldingDto = components["schemas"]["HoldingDto"];
type UnmatchedSaleDto = components["schemas"]["UnmatchedSaleDto"];
type HoldingsSummaryResponse = components["schemas"]["HoldingsSummaryResponse"];
type AccountDto = components["schemas"]["AccountDto"];

export interface HoldingsPageProps {
  holdings: HoldingDto[];
  lots: LotDto[];
  events: RecentEventDto[];
  unmatchedSales: UnmatchedSaleDto[];
  selectedPan?: string;
  selectedInstrumentId?: number | null;
  bucket?: string;
  privacy: boolean;
  sampleMode?: boolean;
  onSelectInstrument: (id: number | null) => void;
  onOpenManualPanel: () => void;
  onOpenInbox: () => void;
  onEditEvent: (eventId: number, payload: EventEditPayload) => Promise<void>;
  onDeleteEvent: (eventId: number, confirmShortfall?: boolean) => Promise<void>;
  onBulkDeleteEvents: (eventIds: number[], confirmShortfall?: boolean) => Promise<void>;
  onRemoveInstrument: (instrumentId: number, ignoreFutureImports: boolean) => Promise<void>;
  summary?: HoldingsSummaryResponse | null;
  accounts?: AccountDto[];
  onDataChanged?: () => Promise<void>;
  notice?: string | null;
}

export const HoldingsPage: React.FC<HoldingsPageProps> = ({
  holdings,
  lots,
  events,
  unmatchedSales,
  selectedPan,
  selectedInstrumentId = null,
  bucket = "all",
  privacy,
  sampleMode = false,
  onSelectInstrument,
  onOpenManualPanel,
  onOpenInbox,
  onEditEvent,
  onDeleteEvent,
  onBulkDeleteEvents,
  summary = null,
  accounts = [],
  onDataChanged,
  notice = null,
}) => {
  const ownerByAccount = useMemo(
    () => new Map(accounts.map((a) => [a.id, a.owner_pan])),
    [accounts]
  );
  const [subTab, setSubTab] = useState<"positions" | "lots" | "events">("positions");
  // Kept here so the chosen filter is still set after a visit to another tab.
  const [posFilter, setPosFilter] = useState<PosFilter>("all");
  const ev = useHoldingsEvents({
    events,
    subTab,
    privacy,
    scopeKey: `${selectedPan ?? ""}|${bucket}`,
    onDeleteEvent,
  });
  const {
    actionMsg,
    actionErr,
    deleteShortfall,
    setDeleteShortfall,
    actionBusy,
    setActionBusy,
    setActionErr,
    setActionMsg,
    setSelectedEventIds,
    setConfirmBulkDelete,
  } = ev;

  return (
    <div className="space-y-4">
      <h1 className="sr-only">Holdings</h1>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-1 border border-[var(--cv-rule)] rounded-[2px] bg-[var(--cv-surface-raised)] p-1 shadow-[var(--cv-shadow-card)]">
          {(["positions", "lots", "events"] as const).map((t) => (
            <button
              key={t}
              type="button"
              aria-pressed={subTab === t}
              onClick={() => setSubTab(t)}
              className={`px-3 py-1 rounded-[2px] text-[13px] transition-colors ${
                subTab === t
                  ? "bg-[var(--cv-accent)] text-[var(--cv-accent-ink)] font-semibold"
                  : "text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)]"
              }`}
            >
              {t === "positions"
                ? `Positions (${holdings.length})`
                : t === "lots"
                ? `Open lots (${lots.length})`
                : `Ledger events (${events.length})`}
            </button>
          ))}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={onOpenManualPanel}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-[2px] bg-[var(--cv-accent)] hover:bg-[var(--cv-accent-hover)] text-[var(--cv-accent-ink)] text-[13px] font-semibold transition-colors"
          >
            <Plus className="w-3.5 h-3.5" />
            <span>Add transaction / asset</span>
          </button>
          <button
            type="button"
            onClick={onOpenInbox}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface-raised)] text-[13px] hover:border-[var(--cv-accent)]"
          >
            <Upload className="w-3.5 h-3.5" />
            <span>Import CAS / Excel</span>
          </button>
          <a
            href="/api/export/ledger.zip"
            download={sampleMode ? "chavanni_sample_ledger.zip" : "chavanni_ledger.zip"}
            title="Complete importable ledger archive: portfolio, history, corporate actions, tax-class choices and settings"
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface-raised)] text-[13px] hover:border-[var(--cv-accent)]"
          >
            <Download className="w-3.5 h-3.5" />
            <span>Full ledger archive</span>
          </a>
          <a
            href={
              selectedPan
                ? `/api/export/ledger.csv?pan_id=${encodeURIComponent(selectedPan)}`
                : "/api/export/ledger.csv"
            }
            download={sampleMode ? "chavanni_sample_ledger.csv" : "chavanni_ledger.csv"}
            title="Current ledger events as CSV"
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface-raised)] text-[13px] hover:border-[var(--cv-accent)]"
          >
            <Download className="w-3.5 h-3.5" />
            <span>Export CSV</span>
          </a>
        </div>
      </div>

      {notice && (
        <div
          role="status"
          className="p-2.5 rounded-[2px] border border-[var(--cv-gain)] bg-[var(--cv-gain-soft)] text-[var(--cv-gain)] text-[13px] font-semibold"
        >
          {notice}
        </div>
      )}
      {actionMsg && (
        <div
          role="status"
          className="p-2.5 rounded-[2px] border border-[var(--cv-gain)] bg-[var(--cv-gain-soft)] text-[var(--cv-gain)] text-[13px] font-semibold"
        >
          {actionMsg}
        </div>
      )}
      {actionErr && (
        <div
          role="alert"
          className="p-2.5 rounded-[2px] border border-[var(--cv-error)] bg-[var(--cv-error-soft)] text-[var(--cv-error)] text-[13px]"
        >
          {actionErr}
        </div>
      )}
      {deleteShortfall && (
        <ShortfallNotice
          shortfalls={deleteShortfall.shortfalls}
          message={deleteShortfall.message}
          busy={actionBusy}
          confirmLabel="Delete anyway"
          onConfirm={async () => {
            setActionBusy(true);
            setActionErr(null);
            try {
              if (deleteShortfall.eventId !== undefined) {
                await onDeleteEvent(deleteShortfall.eventId, true);
                setSelectedEventIds((prev) => {
                  const next = new Set(prev);
                  next.delete(deleteShortfall.eventId as number);
                  return next;
                });
                setActionMsg(`Deleted transaction #${deleteShortfall.eventId}.`);
              } else {
                const ids = deleteShortfall.eventIds ?? [];
                await onBulkDeleteEvents(ids, true);
                setSelectedEventIds(new Set());
                setConfirmBulkDelete(false);
                setActionMsg(`Deleted ${ids.length} selected transaction(s).`);
              }
              setDeleteShortfall(null);
            } catch (err) {
              setActionErr(
                err instanceof Error ? err.message : "Failed to delete transaction"
              );
            } finally {
              setActionBusy(false);
            }
          }}
          onCancel={() => setDeleteShortfall(null)}
        />
      )}

      {subTab === "positions" && (
        <HoldingsPositionsTab
          holdings={holdings}
          unmatchedSales={unmatchedSales}
          selectedInstrumentId={selectedInstrumentId}
          privacy={privacy}
          onSelectInstrument={onSelectInstrument}
          posFilter={posFilter}
          onPosFilter={setPosFilter}
          summary={summary}
          ownerByAccount={ownerByAccount}
        />
      )}

      {subTab === "lots" && (
        <HoldingsLotsTab lots={lots} privacy={privacy} onSelectInstrument={onSelectInstrument} />
      )}

      {subTab === "events" && (
        <HoldingsEventsTab
          ev={ev}
          onEditEvent={onEditEvent}
          onSelectInstrument={onSelectInstrument}
          onBulkDeleteEvents={onBulkDeleteEvents}
        />
      )}
    </div>
  );
};
