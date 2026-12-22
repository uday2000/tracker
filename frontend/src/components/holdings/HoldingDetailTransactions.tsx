import { Pencil, Trash2 } from "lucide-react";
import React from "react";
import type { components } from "../../api/schema";
import { ApiError, type Shortfall } from "../../lib/api";
import { eventFormValues, type EventEditPayload, type EventFormValues } from "../../lib/eventEdit";
import { needsCostOrDate, showsEventAmount } from "../../lib/holdingsPanel";
import { QualityBadge } from "../common/QualityBadge";
import { ShortfallNotice } from "../common/ShortfallNotice";
import { Money } from "../money/Money";
import { accountNameWithOwner } from "../../lib/pan";
import { HoldingEventEditForm } from "./HoldingEventEditForm";

type HoldingDetailResponse = components["schemas"]["HoldingDetailResponse"];

export const HoldingDetailTransactions: React.FC<{
  detail: HoldingDetailResponse;
  privacy: boolean;
  mutBusy: boolean;
  setMutBusy: React.Dispatch<React.SetStateAction<boolean>>;
  mutErr: string | null;
  setMutErr: React.Dispatch<React.SetStateAction<string | null>>;
  editingEvId: number | null;
  setEditingEvId: React.Dispatch<React.SetStateAction<number | null>>;
  evDraft: EventFormValues;
  setEvDraft: React.Dispatch<React.SetStateAction<EventFormValues>>;
  editShortfall: {
    shortfalls: Shortfall[];
    message: string;
    eventId: number;
  } | null;
  setEditShortfall: React.Dispatch<React.SetStateAction<{
    shortfalls: Shortfall[];
    message: string;
    eventId: number;
  } | null>>;
  deleteShortfall: {
    shortfalls: Shortfall[];
    message: string;
    eventId: number;
  } | null;
  setDeleteShortfall: React.Dispatch<React.SetStateAction<{
    shortfalls: Shortfall[];
    message: string;
    eventId: number;
  } | null>>;
  confirmDeleteEvId: number | null;
  setConfirmDeleteEvId: React.Dispatch<React.SetStateAction<number | null>>;
  setCostEntryEvId: React.Dispatch<React.SetStateAction<number | null>>;
  onEditEvent: (eventId: number, payload: EventEditPayload) => Promise<void>;
  onDeleteEvent: (eventId: number, confirmShortfall?: boolean) => Promise<void>;
}> = ({
  detail,
  privacy,
  mutBusy,
  setMutBusy,
  mutErr,
  setMutErr,
  editingEvId,
  setEditingEvId,
  evDraft,
  setEvDraft,
  editShortfall,
  setEditShortfall,
  deleteShortfall,
  setDeleteShortfall,
  confirmDeleteEvId,
  setConfirmDeleteEvId,
  setCostEntryEvId,
  onEditEvent,
  onDeleteEvent,
}) => (
          <div className="space-y-1.5">
            <h4 className="font-semibold text-[13px]">Transactions ({detail.events.length})</h4>
            {mutErr && (
              <div
                role="alert"
                className="p-2 rounded-[2px] border border-[var(--cv-error)] bg-[var(--cv-error-soft)] text-[var(--cv-error)] text-[12px]"
              >
                {mutErr}
              </div>
            )}
            {deleteShortfall && (
              <ShortfallNotice
                shortfalls={deleteShortfall.shortfalls}
                message={deleteShortfall.message}
                busy={mutBusy}
                confirmLabel="Delete anyway"
                onConfirm={async () => {
                  setMutBusy(true);
                  setMutErr(null);
                  try {
                    await onDeleteEvent(deleteShortfall.eventId, true);
                    setDeleteShortfall(null);
                    setConfirmDeleteEvId(null);
                  } catch (err) {
                    setMutErr(
                      err instanceof Error ? err.message : "Failed to delete event"
                    );
                  } finally {
                    setMutBusy(false);
                  }
                }}
                onCancel={() => setDeleteShortfall(null)}
              />
            )}

            <HoldingEventEditForm
              detail={detail}
              editingEvId={editingEvId}
              evDraft={evDraft}
              setEvDraft={setEvDraft}
              mutBusy={mutBusy}
              setMutBusy={setMutBusy}
              setMutErr={setMutErr}
              editShortfall={editShortfall}
              setEditShortfall={setEditShortfall}
              onEditEvent={onEditEvent}
              setEditingEvId={setEditingEvId}
            />


            <div className="border border-[var(--cv-rule)] rounded-[2px] overflow-auto max-h-[300px]" tabIndex={0}>
              <table className="cv-ledger-table cv-ledger-table-compact cv-transactions-table w-full text-[10.5px] sm:text-[12px]">
                <thead>
                  <tr>
                    <th>Date</th>
                    <th>Type</th>
                    <th className="num">Qty</th>
                    <th className="num">Amount</th>
                    <th>Action</th>
                  </tr>
                </thead>
                <tbody>
                  {detail.events.map((ev) => (
                    <React.Fragment key={ev.id}>
                      <tr>
                        <td className="font-mono-code text-[10.5px] whitespace-nowrap sm:text-[11px]">
                          {ev.trade_date}
                        </td>
                        <td className="text-[10.5px] sm:text-[11px]">
                          <span className="break-words">{ev.event_type}</span>
                          <span className="block text-[10px] text-[var(--cv-ink-muted)] [overflow-wrap:anywhere]">
                            {accountNameWithOwner(ev.account_label, ev.owner_pan)}
                          </span>
                        </td>
                        <td className="num whitespace-nowrap">
                          <span className="inline-flex flex-col items-end">
                            <span>
                              {Number.isFinite(Number(ev.quantity))
                                ? Number(ev.quantity).toFixed(3)
                                : ev.quantity}
                            </span>
                            {ev.statement_note && (
                              <span className="text-[10px] text-[var(--cv-ink-muted)] text-right max-w-[180px] whitespace-normal leading-tight">
                                {ev.statement_note}
                              </span>
                            )}
                          </span>
                        </td>
                        <td className="num">
                          <span className="inline-flex flex-col items-end gap-0.5">
                            {showsEventAmount(ev) ? (
                              <Money value={ev.amount} privacy={privacy} decimals={2} />
                            ) : (
                              <span className="text-[var(--cv-ink-muted)]">—</span>
                            )}
                            <QualityBadge
                              quality={ev.quality}
                              subject={`${ev.event_type} on ${ev.trade_date}`}
                              compact
                            />
                          </span>
                        </td>
                        <td>
                          <span className="inline-flex flex-wrap items-center gap-0.5 sm:gap-1.5">
                            {needsCostOrDate(ev) && (
                              <button
                                type="button"
                                onClick={() => {
                                  setMutErr(null);
                                  setEditingEvId(null);
                                  setConfirmDeleteEvId(null);
                                  setCostEntryEvId(ev.id);
                                }}
                                className="text-[11px] font-semibold text-[var(--cv-accent)] hover:underline whitespace-nowrap"
                              >
                                Enter cost
                              </button>
                            )}
                            <button
                              type="button"
                              aria-label={`Edit transaction ${ev.id}`}
                              title="Edit transaction"
                              onClick={() => {
                                setMutErr(null);
                                setEditShortfall(null);
                                setConfirmDeleteEvId(null);
                                setCostEntryEvId(null);
                                setEditingEvId(ev.id);
                                setEvDraft(eventFormValues(ev));
                              }}
                              className="inline-flex items-center justify-center min-w-[24px] min-h-[24px] text-[var(--cv-ink-muted)] hover:text-[var(--cv-accent)] disabled:opacity-40 disabled:cursor-not-allowed"
                            >
                              <Pencil className="w-3.5 h-3.5" />
                            </button>
                            <button
                              type="button"
                              aria-label={`Delete transaction ${ev.id}`}
                              title="Delete transaction"
                              onClick={() => {
                                setEditingEvId(null);
                                setConfirmDeleteEvId(ev.id);
                              }}
                              className="inline-flex items-center justify-center min-w-[24px] min-h-[24px] text-[var(--cv-ink-muted)] hover:text-[var(--cv-loss)]"
                            >
                              <Trash2 className="w-3.5 h-3.5" />
                            </button>
                          </span>
                        </td>
                      </tr>
                      {confirmDeleteEvId === ev.id && (
                        <tr>
                          <td colSpan={5} className="bg-[var(--cv-surface-sunken)]">
                            <div className="flex flex-wrap items-center gap-2 py-1 text-[11px]">
                              <span className="font-semibold text-[var(--cv-ink)]">
"Delete this transaction?"
                              </span>
                              <button
                                type="button"
                                disabled={mutBusy}
                                onClick={async () => {
                                  setMutBusy(true);
                                  setMutErr(null);
                                  setDeleteShortfall(null);
                                  try {
                                    await onDeleteEvent(ev.id);
                                    setConfirmDeleteEvId(null);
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
                                        eventId: ev.id,
                                      });
                                    } else {
                                      setMutErr(
                                        err instanceof Error ? err.message : "Failed to delete event"
                                      );
                                    }
                                  } finally {
                                    setMutBusy(false);
                                  }
                                }}
                                className="px-2 py-1 rounded-[2px] bg-[var(--cv-error)] text-white font-semibold"
                              >
                                Delete
                              </button>
                              <button
                                type="button"
                                onClick={() => setConfirmDeleteEvId(null)}
                                className="px-2 py-1 rounded-[2px] border border-[var(--cv-rule)]"
                              >
                                Cancel
                              </button>
                            </div>
                          </td>
                        </tr>
                      )}
                    </React.Fragment>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
  );
