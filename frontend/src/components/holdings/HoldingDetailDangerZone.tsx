import { AlertTriangle, ChevronDown, ChevronRight, Trash2 } from "lucide-react";
import React from "react";
import type { components } from "../../api/schema";

type HoldingDetailResponse = components["schemas"]["HoldingDetailResponse"];

export const HoldingDetailDangerZone: React.FC<{
  detail: HoldingDetailResponse;
  selectedPan?: string;
  dangerOpen: boolean;
  setDangerOpen: React.Dispatch<React.SetStateAction<boolean>>;
  removeConfirmOpen: boolean;
  setRemoveConfirmOpen: React.Dispatch<React.SetStateAction<boolean>>;
  ignoreOnImport: boolean;
  setIgnoreOnImport: React.Dispatch<React.SetStateAction<boolean>>;
  mutBusy: boolean;
  setMutBusy: React.Dispatch<React.SetStateAction<boolean>>;
  setMutErr: React.Dispatch<React.SetStateAction<string | null>>;
  onRemoveInstrument: (instrumentId: number, ignoreFutureImports: boolean) => Promise<void>;
}> = ({
  detail,
  selectedPan,
  dangerOpen,
  setDangerOpen,
  removeConfirmOpen,
  setRemoveConfirmOpen,
  ignoreOnImport,
  setIgnoreOnImport,
  mutBusy,
  setMutBusy,
  setMutErr,
  onRemoveInstrument,
}) => (
  <>
          {/* Collapsible Danger Zone */}
          <div className="pt-2 border-t border-[var(--cv-rule)] space-y-2">
            <button
              type="button"
              onClick={() => setDangerOpen((v) => !v)}
              className="flex items-center gap-1.5 text-[12px] font-semibold text-[var(--cv-ink-muted)] hover:text-[var(--cv-loss)]"
            >
              {dangerOpen ? (
                <ChevronDown className="w-3.5 h-3.5" />
              ) : (
                <ChevronRight className="w-3.5 h-3.5" />
              )}
              <span>Danger zone · Remove holding</span>
            </button>

            {dangerOpen &&
              (!removeConfirmOpen ? (
                <button
                  type="button"
                  onClick={() => setRemoveConfirmOpen(true)}
                  className="w-full inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-[2px] border border-[var(--cv-loss)] text-[var(--cv-loss)] text-[12px] font-semibold hover:bg-[var(--cv-loss-soft)]"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                  <span>Remove holding &amp; all transactions</span>
                </button>
              ) : (
                <div className="p-2.5 rounded-[2px] border border-[var(--cv-loss)] bg-[var(--cv-loss-soft)] space-y-2 text-[12px]">
                  <div className="font-semibold flex items-center gap-1.5 text-[var(--cv-loss)]">
                    <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                    <span>
                      Remove all {detail.events.length} transaction
                      {detail.events.length === 1 ? "" : "s"} for {detail.holding.name}?
                    </span>
                  </div>
                  <p className="text-[11px] text-[var(--cv-ink-muted)]">
                    Clears this holding{selectedPan ? " for the PAN in scope" : ""} from
                    calculations and reconciliation snapshots. The old row stays in your history
                    and a correcting entry is added instead of overwriting it.
                  </p>
                  <label className="flex items-center gap-1.5 text-[11px]">
                    <input
                      type="checkbox"
                      checked={ignoreOnImport}
                      onChange={(e) => setIgnoreOnImport(e.target.checked)}
                    />
                    <span>Ignore in future CAS / broker imports</span>
                  </label>
                  <p className="text-[11px] text-[var(--cv-ink-muted)] leading-snug">
                    {ignoreOnImport
                      ? "Future imports will skip this holding. To get it back, restore it in Settings → System & Backups → Ignored Instruments, then undo every import that holds these rows (Inbox → Import history) and import the files again, or enter the transactions by hand. A holding entered by hand has no import to undo."
                      : "Importing the same file again will say Already imported; these rows do not come back. To get them back, undo every import that holds these rows (Inbox → Import history) and import the files again, or enter the transactions by hand. A holding entered by hand has no import to undo."}
                  </p>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      disabled={mutBusy}
                      onClick={async () => {
                        setMutBusy(true);
                        setMutErr(null);
                        try {
                          await onRemoveInstrument(detail.holding.instrument_id, ignoreOnImport);
                          setRemoveConfirmOpen(false);
                        } catch (err) {
                          setMutErr(
                            err instanceof Error ? err.message : "Failed to remove holding"
                          );
                        } finally {
                          setMutBusy(false);
                        }
                      }}
                      className="px-2.5 py-1 rounded-[2px] bg-[var(--cv-loss)] text-white font-semibold disabled:opacity-50"
                    >
                      {mutBusy ? "Removing…" : `Remove all ${detail.events.length}`}
                    </button>
                    <button
                      type="button"
                      onClick={() => setRemoveConfirmOpen(false)}
                      className="px-2 py-1 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)]"
                    >
                      Cancel
                    </button>
                  </div>
                </div>
              ))}
          </div>
  </>
  );
