import React, { useEffect, useMemo, useRef, useState } from "react";
import type { components } from "../../api/schema";
import type { Shortfall } from "../../lib/api";
import { eventFormValues, type EventEditPayload, type EventFormValues } from "../../lib/eventEdit";
import type { QualityLike } from "../../lib/quality";
import { QualityUiContext } from "../common/QualityBadge";
import { RightPanel } from "../shell/RightPanel";
import { CorporateActions } from "./CorporateActions";
import { CostEntryForm } from "./CostEntryForm";
import { HoldingDetailDangerZone } from "./HoldingDetailDangerZone";
import { HoldingDetailLots } from "./HoldingDetailLots";
import { HoldingDetailPriceChart } from "./HoldingDetailPriceChart";
import { HoldingDetailSummary } from "./HoldingDetailSummary";
import { HoldingDetailTransactions } from "./HoldingDetailTransactions";

type HoldingDetailResponse = components["schemas"]["HoldingDetailResponse"];
type HoldingDto = components["schemas"]["HoldingDto"];
type PanDto = components["schemas"]["PanDto"];
type AccountDto = components["schemas"]["AccountDto"];

export interface HoldingDetailPanelProps {
  detail: HoldingDetailResponse | null;
  selectedPan?: string;
  privacy: boolean;
  /** The backend's max days after today for a bonus's allotment date. */
  allotmentLeadDays: number;
  themeKey: string;
  onClose: () => void;
  onQuickAddTransaction: (holding: HoldingDto) => void;
  onCorporateActionsChanged: () => Promise<void>;
  onEditEvent: (eventId: number, payload: EventEditPayload) => Promise<void>;
  onDeleteEvent: (eventId: number, confirmShortfall?: boolean) => Promise<void>;
  onRemoveInstrument: (instrumentId: number, ignoreFutureImports: boolean) => Promise<void>;
  /** Reload every figure after the fund's tax class is saved or removed. */
  onTaxClassChanged: () => Promise<void>;
  /** Open the bonus form prefilled from a statement bonus credit with this date (#125). */
  openBonusCreditDate?: string | null;
  onOpenedBonusCredit?: () => void;
  /** Save user-entered issue details for an SGB whose ISIN is not in the built-in table. */
  onSgbDetailsChanged: (instrumentId: number, payload: Record<string, string>) => Promise<void>;
  /** Open this transaction's edit form (a quality fix link from another screen). */
  editEventId?: number | null;
  onEditEventHandled?: () => void;
  /** Open the 31-Jan-2018 value form (from a fix link, for held or sold-out instruments). */
  openFmv?: boolean;
  onFmvOpenHandled?: () => void;
  /** Reload every figure after the 31-Jan-2018 value is saved or removed. */
  onFmvChanged: () => Promise<void>;
  pans?: PanDto[];
  accounts?: AccountDto[];
  returnFocusKey?: unknown;
}


export const HoldingDetailPanel: React.FC<HoldingDetailPanelProps> = ({
  detail,
  selectedPan,
  privacy,
  allotmentLeadDays,
  themeKey,
  onClose,
  onQuickAddTransaction,
  onCorporateActionsChanged,
  onEditEvent,
  onDeleteEvent,
  onRemoveInstrument,
  onTaxClassChanged,
  openBonusCreditDate = null,
  onOpenedBonusCredit,
  onSgbDetailsChanged,
  editEventId = null,
  onEditEventHandled,
  openFmv = false,
  onFmvOpenHandled,
  onFmvChanged,
  pans,
  accounts = [],
  returnFocusKey,
}) => {
  const ownerByAccount = useMemo(
    () => new Map(accounts.map((a) => [a.id, a.owner_pan])),
    [accounts]
  );
  const [editingEvId, setEditingEvId] = useState<number | null>(null);
  const [evDraft, setEvDraft] = useState<EventFormValues>({
    event_type: "BUY",
    trade_date: "",
    quantity: "",
    price: "",
    amount: "",
    fees: "0",
    employee_amount: "",
    employer_amount: "",
    taxable_corpus: "",
  });
  const [confirmDeleteEvId, setConfirmDeleteEvId] = useState<number | null>(null);
  const [costEntryEvId, setCostEntryEvId] = useState<number | null>(null);
  const [dangerOpen, setDangerOpen] = useState(false);
  const [removeConfirmOpen, setRemoveConfirmOpen] = useState(false);
  const [ignoreOnImport, setIgnoreOnImport] = useState(true);
  const [mutBusy, setMutBusy] = useState(false);
  const [mutErr, setMutErr] = useState<string | null>(null);
  const [editShortfall, setEditShortfall] = useState<{
    shortfalls: Shortfall[];
    message: string;
    eventId: number;
  } | null>(null);
  const [deleteShortfall, setDeleteShortfall] = useState<{
    shortfalls: Shortfall[];
    message: string;
    eventId: number;
  } | null>(null);
  const [panelBonusCreditDate, setPanelBonusCreditDate] = useState<string | null>(null);
  const taxClassRef = useRef<HTMLDivElement | null>(null);
  const fmvRef = useRef<HTMLDivElement | null>(null);
  const [fmvEditSignal, setFmvEditSignal] = useState(0);

  useEffect(() => {
    setEditingEvId(null);
    setConfirmDeleteEvId(null);
    setCostEntryEvId(null);
    setDangerOpen(false);
    setRemoveConfirmOpen(false);
    setPanelBonusCreditDate(null);
    setIgnoreOnImport(true);
    setMutErr(null);
    setEditShortfall(null);
    setDeleteShortfall(null);
  }, [detail?.holding.instrument_id]);

  useEffect(() => {
    if (!detail || editEventId === null) return;
    const ev = detail.events.find((e) => e.id === editEventId);
    if (!ev) return;
    setMutErr(null);
    setCostEntryEvId(null);
    setEditShortfall(null);
    setEditingEvId(ev.id);
    setEvDraft(eventFormValues(ev));
    onEditEventHandled?.();
  }, [detail, editEventId, onEditEventHandled]);

  useEffect(() => {
    if (!detail || !openFmv) return;
    setMutErr(null);
    setCostEntryEvId(null);
    setEditingEvId(null);
    fmvRef.current?.scrollIntoView({ block: "start", behavior: "smooth" });
    setFmvEditSignal((n) => n + 1);
    onFmvOpenHandled?.();
  }, [detail, openFmv, onFmvOpenHandled]);

  // Any change to the edit form while a shortfall notice is open clears the notice, so
  // confirming can never submit an older payload.
  useEffect(() => {
    setEditShortfall(null);
  }, [evDraft]);

  const unmatchedSales = detail?.holding.unmatched_sales ?? [];
  const isSoldOut =
    detail !== null &&
    Number(detail.holding.units) === 0 &&
    Number(detail.holding.pending_bonus_units || 0) === 0;
  const fmvMissing = (d: HoldingDetailResponse): boolean =>
    (d.holding.quality.reasons ?? []).some((r) => r.code === "fmv_2018_missing") ||
    d.lots.some((l) => (l.quality.reasons ?? []).some((r) => r.code === "fmv_2018_missing"));

  const canHandlePanelFix = (q: QualityLike): boolean => {
    if (!detail) return false;
    const codes = new Set((q.reasons ?? []).map((r) => r.code));
    if (codes.has("cost_unknown") || codes.has("purchase_date_unknown")) {
      return detail.lots.some(
        (l) =>
          l.event_id !== null &&
          (l.quality.reasons ?? []).some(
            (r) => r.code === "cost_unknown" || r.code === "purchase_date_unknown"
          )
      );
    }
    if (codes.has("classification_guessed")) {
      return detail.holding.kind === "mutual_fund" || detail.holding.kind === "etf";
    }
    if (codes.has("disposal_value_unknown")) {
      return detail.events.some(
        (e) => e.event_type === "TRANSFER_OUT" && Number(e.amount) === 0
      );
    }
    if (codes.has("bonus_stripping")) {
      return (detail.bonus_credit_prefills ?? []).length > 0;
    }
    if (codes.has("epf_employee_amount_missing")) {
      const reason = (q.reasons ?? []).find((r) => r.code === "epf_employee_amount_missing");
      const match = reason?.link_path?.match(/[?&]edit_event=(\d+)/);
      return match ? detail.events.some((e) => e.id === Number(match[1])) : true;
    }
    if (codes.has("fmv_2018_missing")) {
      return detail.fmv_2018_applicable || detail.fmv_2018_01_31 !== null || fmvMissing(detail);
    }
    return false;
  };
  const handlePanelFix = (q: QualityLike): boolean => {
    if (!detail) return false;
    const codes = new Set((q.reasons ?? []).map((r) => r.code));
    if (codes.has("cost_unknown") || codes.has("purchase_date_unknown")) {
      const lot = detail.lots.find(
        (l) =>
          l.event_id !== null &&
          !l.cost_unknown_from_charge &&
          !schemeChangeEventIds.has(String(l.event_id)) &&
          (l.quality.reasons ?? []).some(
            (r) => r.code === "cost_unknown" || r.code === "purchase_date_unknown"
          )
      );
      if (lot?.event_id != null) {
        setMutErr(null);
        setEditingEvId(null);
        setCostEntryEvId(lot.event_id);
        return true;
      }
      return false;
    }
    if (codes.has("classification_guessed")) {
      if (detail.holding.kind !== "mutual_fund" && detail.holding.kind !== "etf") return false;
      taxClassRef.current?.scrollIntoView({ block: "start", behavior: "smooth" });
      (taxClassRef.current as HTMLElement | null)?.focus();
      return true;
    }
    if (codes.has("disposal_value_unknown")) {
      const ev = detail.events.find(
        (e) => e.event_type === "TRANSFER_OUT" && Number(e.amount) === 0
      );
      if (!ev) return false;
      setMutErr(null);
      setCostEntryEvId(null);
      setEditingEvId(ev.id);
      setEvDraft(eventFormValues(ev));
      return true;
    }
    if (codes.has("bonus_stripping")) {
      if ((detail.bonus_credit_prefills ?? []).length === 0) return false;
      const match = /[?&]bonus_credit=([^&]+)/.exec(q.link_path ?? "");
      setPanelBonusCreditDate(match ? decodeURIComponent(match[1]) : null);
      return true;
    }
    if (codes.has("epf_employee_amount_missing")) {
      const reason = (q.reasons ?? []).find((r) => r.code === "epf_employee_amount_missing");
      const match = reason?.link_path?.match(/[?&]edit_event=(\d+)/);
      const ev = match ? detail.events.find((e) => e.id === Number(match[1])) : undefined;
      if (!ev) return false;
      setMutErr(null);
      setCostEntryEvId(null);
      setEditingEvId(ev.id);
      setEvDraft(eventFormValues(ev));
      return true;
    }
    if (codes.has("fmv_2018_missing")) {
      fmvRef.current?.scrollIntoView({ block: "start", behavior: "smooth" });
      (fmvRef.current as HTMLElement | null)?.focus();
      setFmvEditSignal((n) => n + 1);
      return true;
    }
    return false;
  };
  const panelQualityUi = {
    privacy,
    fix: (q: QualityLike, _path: string) => handlePanelFix(q),
    hideLink: (q: QualityLike) => !canHandlePanelFix(q),
  };

  return (
    <QualityUiContext.Provider value={panelQualityUi}>
    <RightPanel
      open={detail !== null}
      title={detail?.holding.name || ""}
      subtitle={
        detail
          ? `${detail.holding.kind.toUpperCase()} · ${
              detail.holding.isin || detail.holding.ticker || "Manual"
            }`
          : undefined
      }
      onClose={onClose}
      returnFocusKey={returnFocusKey}
    >
      {detail && (
        <div className="space-y-4 text-[13px]">
          <HoldingDetailSummary
            detail={detail}
            privacy={privacy}
            isSoldOut={isSoldOut}
            unmatchedSales={unmatchedSales}
            fmvMissingDetail={fmvMissing(detail)}
            selectedPan={selectedPan}
            pans={pans}
            taxClassRef={taxClassRef}
            fmvRef={fmvRef}
            fmvEditSignal={fmvEditSignal}
            onSgbDetailsChanged={onSgbDetailsChanged}
            onTaxClassChanged={onTaxClassChanged}
            onFmvChanged={onFmvChanged}
            onQuickAddTransaction={onQuickAddTransaction}
            ownerByAccount={ownerByAccount}
          />

          <HoldingDetailPriceChart detail={detail} privacy={privacy} themeKey={themeKey} />

          <CorporateActions
            instrumentId={detail.holding.instrument_id}
            actions={detail.corporate_actions}
            canAdd={
              detail.holding.kind === "equity" ||
              detail.holding.kind === "etf" ||
              detail.holding.kind === "mutual_fund"
            }
            wholeUnits={detail.holding.kind === "equity" || detail.holding.kind === "etf"}
            allotmentLeadDays={allotmentLeadDays}
            selectedPan={selectedPan}
            privacy={privacy}
            bonusCreditPrefills={detail.bonus_credit_prefills ?? []}
            bonusCreditNotes={detail.bonus_credit_notes ?? []}
            openBonusCreditDate={openBonusCreditDate ?? panelBonusCreditDate}
            onOpenedBonusCredit={() => {
              setPanelBonusCreditDate(null);
              onOpenedBonusCredit?.();
            }}
            onChanged={onCorporateActionsChanged}
          />

          <HoldingDetailLots
            detail={detail}
            privacy={privacy}
            onEnterCost={(eventId) => {
              setMutErr(null);
              setEditingEvId(null);
              setCostEntryEvId(eventId);
            }}
          />

          {costEntryEvId !== null &&
            (() => {
              const ev = detail.events.find((e) => e.id === costEntryEvId);
              if (!ev) return null;
              return (
                <CostEntryForm
                  key={ev.id}
                  event={ev}
                  privacy={privacy}
                  busy={mutBusy}
                  onCancel={() => {
                    setMutErr(null);
                    setCostEntryEvId(null);
                  }}
                  onSubmit={async (payload) => {
                    setMutBusy(true);
                    try {
                      await onEditEvent(ev.id, payload);
                      setCostEntryEvId(null);
                    } finally {
                      setMutBusy(false);
                    }
                  }}
                />
              );
            })()}

          <HoldingDetailTransactions
            detail={detail}
            privacy={privacy}
            mutBusy={mutBusy}
            setMutBusy={setMutBusy}
            mutErr={mutErr}
            setMutErr={setMutErr}
            editingEvId={editingEvId}
            setEditingEvId={setEditingEvId}
            evDraft={evDraft}
            setEvDraft={setEvDraft}
            editShortfall={editShortfall}
            setEditShortfall={setEditShortfall}
            deleteShortfall={deleteShortfall}
            setDeleteShortfall={setDeleteShortfall}
            confirmDeleteEvId={confirmDeleteEvId}
            setConfirmDeleteEvId={setConfirmDeleteEvId}
            setCostEntryEvId={setCostEntryEvId}
            onEditEvent={onEditEvent}
            onDeleteEvent={onDeleteEvent}
          />

          <HoldingDetailDangerZone
            detail={detail}
            selectedPan={selectedPan}
            dangerOpen={dangerOpen}
            setDangerOpen={setDangerOpen}
            removeConfirmOpen={removeConfirmOpen}
            setRemoveConfirmOpen={setRemoveConfirmOpen}
            ignoreOnImport={ignoreOnImport}
            setIgnoreOnImport={setIgnoreOnImport}
            mutBusy={mutBusy}
            setMutBusy={setMutBusy}
            setMutErr={setMutErr}
            onRemoveInstrument={onRemoveInstrument}
          />
        </div>
      )}
    </RightPanel>
    </QualityUiContext.Provider>
  );
};
