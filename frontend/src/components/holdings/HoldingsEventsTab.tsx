import { Trash2 } from "lucide-react";
import React from "react";
import { ApiError } from "../../lib/api";
import { EmptyState } from "../common/EmptyState";
import { LedgerTable } from "../common/LedgerTable";
import { HoldingsEventEditForm } from "./HoldingsEventEditForm";
import type { HoldingsEventsState } from "../../hooks/useHoldingsEvents";
import type { EventEditPayload } from "../../lib/eventEdit";

export const HoldingsEventsTab: React.FC<{
  ev: HoldingsEventsState;
  onEditEvent: (eventId: number, payload: EventEditPayload) => Promise<void>;
  onSelectInstrument: (id: number | null) => void;
  onBulkDeleteEvents: (eventIds: number[], confirmShortfall?: boolean) => Promise<void>;
}> = ({ ev, onEditEvent, onSelectInstrument, onBulkDeleteEvents }) => {
  const {
    evFilter,
    setEvFilter,
    selectedEventIds,
    setSelectedEventIds,
    confirmBulkDelete,
    setConfirmBulkDelete,
    actionBusy,
    setActionBusy,
    setActionErr,
    setActionMsg,
    setDeleteShortfall,
    filteredEvents,
    eventColumns,
    confirmDeleteEvId,
    setConfirmDeleteEvId,
    onDeleteEvent,
  } = ev;
  if (ev.evFilter === "all" && filteredEvents.length === 0) {
    return (
      <EmptyState title="No transactions yet">
        <p>
          Imported statements and manual entries will be listed here as buys, sells, dividends,
          interest, contributions and transfers, with their dates, amounts and quality checks.
        </p>
        <p className="mt-2">
          Import a statement or add a transaction from Holdings to get started.
        </p>
      </EmptyState>
    );
  }

  return (
    <div className="space-y-3">
      <HoldingsEventEditForm ev={ev} onEditEvent={onEditEvent} />
          <LedgerTable
            data={filteredEvents}
            columns={eventColumns}
            emptyMessage={
              evFilter === "all"
                ? "No transactions yet. Imported statements and manual entries will be listed here as buys, sells, dividends and contributions."
                : "No transactions match this filter."
            }
            getRowId={(r) => r.id}
            numericColumnIds={["quantity", "price", "amount"]}
            onRowClick={(e) => onSelectInstrument(e.instrument_id)}
            isRowExpanded={(r) => confirmDeleteEvId === r.id}
            renderExpandedRow={(evRow) => (
              <div className="flex flex-wrap items-center gap-2 text-[12px]">
                <span className="font-semibold text-[var(--cv-ink)]">
"Delete this transaction?"
                </span>
                <button
                  type="button"
                  disabled={actionBusy}
                  onClick={async () => {
                    setActionBusy(true);
                    setActionErr(null);
                    setDeleteShortfall(null);
                    try {
                      await onDeleteEvent(evRow.id);
                      setConfirmDeleteEvId(null);
                      setSelectedEventIds((prev) => {
                        const next = new Set(prev);
                        next.delete(evRow.id);
                        return next;
                      });
                      setActionMsg(
                        `Deleted transaction #${evRow.id}.`
                      );
                    } catch (err) {
                      if (
                        err instanceof ApiError &&
                        err.status === 409 &&
                        err.shortfalls.length > 0
                      ) {
                        setConfirmDeleteEvId(null);
                        setDeleteShortfall({
                          shortfalls: err.shortfalls,
                          message: err.message,
                          eventId: evRow.id,
                        });
                      } else {
                        setActionErr(
                          err instanceof Error ? err.message : "Failed to delete transaction"
                        );
                      }
                    } finally {
                      setActionBusy(false);
                    }
                  }}
                  className="px-2 py-1 rounded-[2px] bg-[var(--cv-error)] text-white font-semibold disabled:opacity-50"
                >
                  {actionBusy ? "Deleting…" : "Confirm"}
                </button>
                <button
                  type="button"
                  onClick={() => setConfirmDeleteEvId(null)}
                  className="px-2 py-1 rounded-[2px] border border-[var(--cv-rule)]"
                >
                  Cancel
                </button>
              </div>
            )}
            renderToolbar={(filtered) => (
              <div className="flex flex-wrap items-center gap-2 text-[12px]">
                <div className="inline-flex items-center border border-[var(--cv-rule)] rounded-[2px] bg-[var(--cv-surface-raised)] p-0.5">
                  {(
                    [
                      ["all", "All"],
                      ["buys", "Buys"],
                      ["sells", "Sells"],
                      ["income", "Div & Int"],
                      ["other", "PF / Other"],
                    ] as const
                  ).map(([id, lbl]) => (
                    <button
                      key={id}
                      type="button"
                      onClick={() => setEvFilter(id)}
                      className={`px-2 py-0.5 rounded-[2px] ${
                        evFilter === id
                          ? "bg-[var(--cv-accent)] text-[var(--cv-accent-ink)] font-semibold"
                          : "text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)]"
                      }`}
                    >
                      {lbl}
                    </button>
                  ))}
                </div>

                {filtered.length > 0 && (
                  <button
                    type="button"
                    onClick={() => {
                      setConfirmBulkDelete(false);
                      setSelectedEventIds(new Set(filtered.map((r) => r.id)));
                    }}
                    className="px-2.5 py-1 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-raised)] hover:border-[var(--cv-accent)]"
                  >
                    Select visible ({filtered.length})
                  </button>
                )}
                {selectedEventIds.size > 0 && (
                  <>
                    <button
                      type="button"
                      onClick={() => {
                        setConfirmBulkDelete(false);
                        setSelectedEventIds(new Set());
                      }}
                      className="px-2.5 py-1 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-raised)]"
                    >
                      Clear
                    </button>
                    {!confirmBulkDelete ? (
                      <button
                        type="button"
                        onClick={() => setConfirmBulkDelete(true)}
                        className="inline-flex items-center gap-1 px-2.5 py-1 rounded-[2px] border border-[var(--cv-loss)] bg-[var(--cv-loss-soft)] text-[var(--cv-loss)] font-semibold"
                      >
                        <Trash2 className="w-3 h-3" />
                        <span>Delete selected ({selectedEventIds.size})</span>
                      </button>
                    ) : (
                      <span className="inline-flex flex-wrap items-center gap-1">
                        <button
                          type="button"
                          disabled={actionBusy}
                          onClick={async () => {
                            setActionBusy(true);
                            setActionErr(null);
                            setDeleteShortfall(null);
                            try {
                              const ids = Array.from(selectedEventIds);
                              await onBulkDeleteEvents(ids);
                              setSelectedEventIds(new Set());
                              setConfirmBulkDelete(false);
                              setActionMsg(
                                `Deleted ${ids.length} selected transaction(s).`
                              );
                            } catch (err) {
                              if (
                                err instanceof ApiError &&
                                err.status === 409 &&
                                err.shortfalls.length > 0
                              ) {
                                setConfirmBulkDelete(false);
                                setDeleteShortfall({
                                  shortfalls: err.shortfalls,
                                  message: err.message,
                                  eventIds: Array.from(selectedEventIds),
                                });
                              } else {
                                setActionErr(
                                  err instanceof Error
                                    ? err.message
                                    : "Failed to delete selected transactions"
                                );
                              }
                            } finally {
                              setActionBusy(false);
                            }
                          }}
                          className="px-2.5 py-1 rounded-[2px] bg-[var(--cv-loss)] text-white font-semibold disabled:opacity-50"
                        >
                          {actionBusy ? "Deleting…" : `Confirm delete (${selectedEventIds.size})`}
                        </button>
                        <button
                          type="button"
                          onClick={() => setConfirmBulkDelete(false)}
                          className="px-2 py-1 rounded-[2px] border border-[var(--cv-rule)]"
                        >
                          Cancel
                        </button>
                      </span>
                    )}
                  </>
                )}
              </div>
            )}
          />
    </div>
  );
};
