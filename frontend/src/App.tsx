import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { components } from "./api/schema";
import { CommandPalette } from "./components/common/CommandPalette";
import { PageLoadErrorBoundary } from "./components/common/PageLoadError";
import { QualityUiContext } from "./components/common/QualityBadge";
import type { EventEditPayload } from "./lib/eventEdit";
import type { ManualPrefill } from "./components/holdings/ManualEventPanel";
import { AppShell, type NavBadge, type NavTab } from "./components/shell/AppShell";
import { RightPanel } from "./components/shell/RightPanel";
import { hasOpenFocusTrap } from "./hooks/useFocusTrap";
import { useAuthStatus } from "./hooks/useAuthStatus";
import { useHoldingDetail } from "./hooks/useHoldingDetail";
import { useLedgerData } from "./hooks/useLedgerData";
import { useThemeMode } from "./hooks/useThemeMode";
import type { InboxSubTab } from "./pages/InboxPage";
import { bucketLabel } from "./lib/buckets";
import { panById, panOptionLabel, setKnownPans, splitPanFromHash, splitPanFromSearch } from "./lib/pan";
import { buildSameOriginUrl } from "./lib/url";
import { currentFyIst } from "./lib/istDate";
import { apiJson, setApiDataMode } from "./lib/api";

// Each page and the holding panels load only when they are first needed. ECharts loads separately
// when a chart actually renders (see charts/echartsLoader.ts).
const AuthScreen = React.lazy(() =>
  import("./pages/AuthScreen").then((m) => ({ default: m.AuthScreen }))
);
const DataHealthPage = React.lazy(() =>
  import("./pages/DataHealthPage").then((m) => ({ default: m.DataHealthPage }))
);
const HoldingsPage = React.lazy(() =>
  import("./pages/HoldingsPage").then((m) => ({ default: m.HoldingsPage }))
);
const InboxPage = React.lazy(() =>
  import("./pages/InboxPage").then((m) => ({ default: m.InboxPage }))
);
const OverlapRiskPage = React.lazy(() =>
  import("./pages/OverlapRiskPage").then((m) => ({ default: m.OverlapRiskPage }))
);
const OverviewPage = React.lazy(() =>
  import("./pages/OverviewPage").then((m) => ({ default: m.OverviewPage }))
);
const ReconcilePage = React.lazy(() =>
  import("./pages/ReconcilePage").then((m) => ({ default: m.ReconcilePage }))
);
const SettingsPage = React.lazy(() =>
  import("./pages/SettingsPage").then((m) => ({ default: m.SettingsPage }))
);
const TaxPage = React.lazy(() =>
  import("./pages/TaxPage").then((m) => ({ default: m.TaxPage }))
);
const HoldingDetailPanel = React.lazy(() =>
  import("./components/holdings/HoldingDetailPanel").then((m) => ({
    default: m.HoldingDetailPanel,
  }))
);
const ManualEventPanel = React.lazy(() =>
  import("./components/holdings/ManualEventPanel").then((m) => ({
    default: m.ManualEventPanel,
  }))
);

type PreferencesUpdateResponse = components["schemas"]["PreferencesUpdateResponse"];

type ReverseImportDto = components["schemas"]["ReverseImportDto"];
type ImportPreviewResponse = components["schemas"]["ImportPreviewResponse"];
type RecoveryKeyCreatedResponse = components["schemas"]["RecoveryKeyCreatedResponse"];

const TAB_LOADING_LABELS: Record<NavTab, string> = {
  overview: "Loading portfolio & computing returns…",
  holdings: "Loading holdings, lots & transactions…",
  health: "Checking data quality, sources, feeds & backups…",
  tax: "Computing capital gains & income schedules…",
  inbox: "Loading statement imports & sync jobs…",
  reconcile: "Comparing ledger balances against statements…",
  overlap: "Computing fund overlap & look-through exposure…",
  settings: "Loading settings & access configuration…",
};

function scopeLabel(
  panId: string,
  bucket: string,
  pans: Array<{ pan: string; pan_id: string; label: string }>
): string {
  const pan = panById(pans, panId);
  const panLabel = pan ? panOptionLabel(pan) : panId ? "Selected PAN" : "Family (All PANs)";
  return `${panLabel} · ${bucketLabel(bucket)}`;
}

const PageErrorCard: React.FC<{ message: string; onRetry: () => void }> = ({ message, onRetry }) => (
  <div role="alert" className="cv-card p-6 max-w-xl mx-auto space-y-3 text-center">
    <h2 className="text-[17px] font-semibold text-[var(--cv-ink)]">
      {message.includes("can't be reached") ? "Chavanni can't be reached" : "This page could not be loaded"}
    </h2>
    <p className="text-[13px] text-[var(--cv-ink-muted)] leading-relaxed">
      {message.includes("can't be reached")
        ? "Check that the server is running, then try again."
        : message}
    </p>
    <button
      type="button"
      onClick={onRetry}
      className="inline-flex items-center justify-center px-4 py-2 rounded-[2px] bg-[var(--cv-accent)] hover:bg-[var(--cv-accent-hover)] text-[var(--cv-accent-ink)] text-[13px] font-semibold"
    >
      Try again
    </button>
  </div>
);

const LoadingCard: React.FC<{ message: string }> = ({ message }) => (
  <div role="status" aria-live="polite" className="space-y-4 animate-pulse">
    <div className="cv-card p-5 space-y-3">
      <div className="h-3 w-36 rounded bg-[var(--cv-surface-sunken)]" />
      <div className="h-8 w-56 rounded bg-[var(--cv-surface-sunken)]" />
      <div className="h-4 w-full max-w-lg rounded bg-[var(--cv-surface-sunken)]" />
    </div>
    <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
      <div className="cv-card h-24 p-4" />
      <div className="cv-card h-24 p-4" />
      <div className="cv-card h-24 p-4" />
    </div>
    <div className="cv-card p-4 space-y-2">
      <div className="text-center space-y-1 pb-2">
        <div className="text-[13px] font-semibold text-[var(--cv-ink)]">{message}</div>
        <div className="text-[12px] text-[var(--cv-ink-muted)]">
          Calculating directly from your local ledger.
        </div>
      </div>
      {[0, 1, 2, 3].map((row) => (
        <div key={row} className="grid grid-cols-[1fr_6rem_5rem] items-center gap-3">
          <div className="h-3 rounded bg-[var(--cv-surface-sunken)]" />
          <div className="h-3 rounded bg-[var(--cv-surface-sunken)]" />
          <div className="h-3 rounded bg-[var(--cv-surface-sunken)]" />
        </div>
      ))}
    </div>
  </div>
);

// Clean the URL once before rendering and save any opaque PAN scope for sign-in. Normalize
// paths such as `//tax` before calling history.replaceState.
const INITIAL_URL_STATE = (() => {
  if (typeof window === "undefined") {
    return { panRef: null as string | null, hash: "" };
  }
  const fromSearch = splitPanFromSearch(window.location.search);
  const fromHash = splitPanFromHash(window.location.hash);
  const panRef = fromSearch.panRef || fromHash.panRef;
  const cleaned = buildSameOriginUrl(window.location.pathname, fromSearch.search, fromHash.hash);
  const current = `${window.location.pathname}${window.location.search}${window.location.hash}`;
  if (cleaned !== current) {
    try {
      window.history.replaceState(null, "", cleaned);
    } catch {
      // Never crash on a hostile pathname; the safe URL builder already normalized it.
    }
  }
  return { panRef, hash: fromHash.hash };
})();

const NAV_TABS: readonly NavTab[] = [
  "overview",
  "holdings",
  "health",
  "tax",
  "inbox",
  "reconcile",
  "overlap",
  "settings",
];

type SettingsSubTab = "family" | "system" | "security";

function settingsPathParts(hash: string): {
  tab: SettingsSubTab | null;
  account: number | null;
  instrument: number | null;
} {
  if (typeof window === "undefined") return { tab: null, account: null, instrument: null };
  const search = new URLSearchParams(window.location.search);
  const hashQuery = hash.includes("?") ? new URLSearchParams(hash.split("?")[1]) : null;
  const tabParam = search.get("tab") ?? hashQuery?.get("tab");
  const account = search.get("account") ?? hashQuery?.get("account");
  const instrument = search.get("instrument") ?? hashQuery?.get("instrument");
  return {
    tab:
      tabParam === "family" || tabParam === "system" || tabParam === "security"
        ? tabParam
        : null,
    account: account && /^\d+$/.test(account) ? Number(account) : null,
    instrument: instrument && /^\d+$/.test(instrument) ? Number(instrument) : null,
  };
}

function initialTab(): NavTab {
  const fromHash = INITIAL_URL_STATE.hash.replace("#", "").split("?")[0] as NavTab;
  if (NAV_TABS.includes(fromHash)) return fromHash;
  const fromPath =
    typeof window !== "undefined"
      ? (window.location.pathname.replace(/^\/+/, "").split("/")[0] as NavTab)
      : null;
  return fromPath && NAV_TABS.includes(fromPath) ? fromPath : "overview";
}

export const App: React.FC = () => {
  const [tab, setTab] = useState<NavTab>(initialTab);
  // The PAN scope is held as the opaque `pan_id` from /api/meta, never the PAN, so it can go in
  // query strings without reaching access logs or browser history.
  const [selectedPan, setSelectedPan] = useState("");
  // Apply the URL's opaque scope after loading the PAN list.
  const pendingPanRefFromUrl = useRef<string | null>(INITIAL_URL_STATE.panRef);
  const [selectedBucket, setSelectedBucket] = useState("all");
  const [selectedPeriod, setSelectedPeriod] = useState("1Y");
  const [selectedFy, setSelectedFy] = useState("");
  const [selectedInstrumentId, setSelectedInstrumentId] = useState<number | null>(() => {
    if (typeof window === "undefined") return null;
    const m =
      INITIAL_URL_STATE.hash.match(/instrument=(\d+)/) ||
      window.location.search.match(/[?&]instrument=(\d+)/);
    return m ? Number(m[1]) : null;
  });
  const [bonusCreditOpen, setBonusCreditOpen] = useState<{
    instrumentId: number | null;
    date: string;
  } | null>(() => {
    if (typeof window === "undefined") return null;
    const search = new URLSearchParams(window.location.search);
    const hashQuery = window.location.hash.includes("?")
      ? new URLSearchParams(window.location.hash.split("?")[1])
      : null;
    const date = search.get("bonus_credit") || hashQuery?.get("bonus_credit");
    if (!date) return null;
    const instTxt = search.get("instrument") || hashQuery?.get("instrument");
    return {
      instrumentId: instTxt && /^\d+$/.test(instTxt) ? Number(instTxt) : null,
      date,
    };
  });
  const [inboxSubTab, setInboxSubTab] = useState<InboxSubTab>(() => {
    if (typeof window === "undefined") return "upload";
    const search = new URLSearchParams(window.location.search);
    const hashQuery = window.location.hash.includes("?")
      ? new URLSearchParams(window.location.hash.split("?")[1])
      : null;
    if (search.get("job") || hashQuery?.get("job")) return "jobs";
    const tab = search.get("tab") ?? hashQuery?.get("tab");
    if (tab === "upload" || tab === "history" || tab === "jobs") return tab;
    return "upload";
  });
  const [inboxJob, setInboxJob] = useState<string | null>(() => {
    if (typeof window === "undefined") return null;
    const hashQuery = window.location.hash.includes("?")
      ? new URLSearchParams(window.location.hash.split("?")[1])
      : null;
    return new URLSearchParams(window.location.search).get("job") ?? hashQuery?.get("job") ?? null;
  });
  const [settingsSubTabRequest, setSettingsSubTabRequest] = useState<SettingsSubTab | null>(
    () => settingsPathParts(typeof window === "undefined" ? "" : window.location.hash).tab
  );
  const [settingsAccountRequest, setSettingsAccountRequest] = useState<number | null>(
    () => settingsPathParts(typeof window === "undefined" ? "" : window.location.hash).account
  );
  const [settingsInstrumentRequest, setSettingsInstrumentRequest] = useState<number | null>(
    () => settingsPathParts(typeof window === "undefined" ? "" : window.location.hash).instrument
  );
  const [manualPanelOpen, setManualPanelOpen] = useState(false);
  const [manualPrefill, setManualPrefill] = useState<ManualPrefill | null>(null);
  const [holdingsNotice, setHoldingsNotice] = useState<string | null>(null);
  const [pendingEditEventId, setPendingEditEventId] = useState<number | null>(null);
  const [pendingFmvOpen, setPendingFmvOpen] = useState<boolean>(() => {
    if (typeof window === "undefined") return false;
    return [INITIAL_URL_STATE.hash, window.location.search].some((u) =>
      /[?&]fmv=1(?:&|$)/.test(u)
    );
  });

  const [paletteOpen, setPaletteOpen] = useState(false);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);

  const [privacy, setPrivacy] = useState(false);
  const [bannerError, setBannerErrorState] = useState<string | null>(null);
  const setBannerError = useCallback((message: string | null) => setBannerErrorState(message), []);
  const { themeMode, resolvedTheme, cycleTheme } = useThemeMode();
  const { auth, authError, loadAuth } = useAuthStatus(setBannerError);
  const dataMode = auth?.data_mode === "sample" ? "sample" : "real";
  useEffect(() => {
    setApiDataMode(dataMode);
  }, [dataMode]);

  const {
    meta,
    overview,
    dataHealth,
    holdings,
    holdingsSummary,
    lots,
    events,
    unmatchedSales,
    gains,
    harvest,
    income,
    taxLabels,
    reconcileRows,
    doubleCounts,
    lookThrough,
    imports,
    jobs,
    settingsSummary,
    passkeys,
    sessions,
    recoveryKeyStatus,
    secretNames,
    syncing,
    tabLoading,
    tabError,
    tabDataStaleForChoice,
    loadedScope,
    dataEpoch,
    loadedTabs,
    refreshData,
    refreshAfterWrite,
    noteLedgerVersion,
    prefetchBucket,
    cancelBucketPrefetch,
    prefetchPanChoices,
    cancelPanPrefetch,
    handleSyncAll,
    hasPan,
    resetData,
  } = useLedgerData({
    auth,
    tab,
    selectedPan,
    selectedBucket,
    selectedPeriod,
    selectedFy,
    setSelectedFy,
    setBannerError,
  });
  const noteLedgerVersionRef = useRef(noteLedgerVersion);
  noteLedgerVersionRef.current = noteLedgerVersion;

  // Another tab, a scheduled job or a restart can change the data set or ledger. Ask when
  // this tab regains focus and otherwise at most every 30 s; the server refuses a stale write too.
  useEffect(() => {
    if (!auth?.authenticated || auth.scope !== "full") return;
    let stopped = false;
    let checking = false;
    const check = async () => {
      if (checking) return;
      checking = true;
      try {
        const res = await apiJson<{ data_mode: string; ledger_version?: string }>(
          "/api/data-mode"
        );
        if (!stopped && res.data_mode !== dataMode) {
          window.location.reload();
          return;
        }
        if (!stopped && res.ledger_version) {
          noteLedgerVersionRef.current(res.ledger_version);
        }
      } catch {
        // The next poll or focus event tries again.
      } finally {
        checking = false;
      }
    };
    void check();
    const onFocus = () => void check();
    const onVisibility = () => {
      if (document.visibilityState === "visible") void check();
    };
    const timer = window.setInterval(() => void check(), 30_000);
    window.addEventListener("focus", onFocus);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      stopped = true;
      window.clearInterval(timer);
      window.removeEventListener("focus", onFocus);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [auth?.authenticated, auth?.scope, dataMode]);
  useEffect(() => {
    setKnownPans((meta?.pans || []).map((p) => p.pan));
  }, [meta]);
  const { holdingDetail, setHoldingDetail } = useHoldingDetail(
    auth,
    selectedInstrumentId,
    selectedPan,
    dataEpoch
  );
  const gChordRef = useRef<number>(0);

  // Sync URL hash for deep-linking right panel & screen
  useEffect(() => {
    const base = `#${tab}`;
    // Keep a deep-linked instrument, inbox sub-tab or focused sync job in the hash across reloads.
    const params: string[] = [];
    if (selectedInstrumentId) params.push(`instrument=${selectedInstrumentId}`);
    if (tab === "inbox") {
      params.push(`tab=${inboxSubTab}`);
      if (inboxJob) params.push(`job=${encodeURIComponent(inboxJob)}`);
    }
    const nextHash = params.length > 0 ? `${base}?${params.join("&")}` : base;
    // Never carry a stale `pan=`/`pan_id=` query forward; migrate Inbox's query state to the hash.
    const { search } = splitPanFromSearch(window.location.search);
    const cleanSearch = new URLSearchParams(search);
    if (tab === "inbox") {
      cleanSearch.delete("tab");
      cleanSearch.delete("job");
    }
    const searchText = cleanSearch.toString() ? `?${cleanSearch.toString()}` : "";
    const nextUrl = buildSameOriginUrl(window.location.pathname, searchText, nextHash);
    const current = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    if (current !== nextUrl) {
      try {
        window.history.replaceState(null, "", nextUrl);
      } catch {
        // Keep the current URL rather than crashing the app.
      }
    }
  }, [tab, selectedInstrumentId, inboxSubTab, inboxJob]);

  // Clean pasted fragments and apply any opaque scope they carry.
  const [hashPanTick, setHashPanTick] = useState(0);
  useEffect(() => {
    const onHashChange = () => {
      const { panRef, hash } = splitPanFromHash(window.location.hash);
      const { search } = splitPanFromSearch(window.location.search);
      const nextUrl = buildSameOriginUrl(window.location.pathname, search, hash);
      const current = `${window.location.pathname}${window.location.search}${window.location.hash}`;
      if (nextUrl !== current) {
        try {
          window.history.replaceState(null, "", nextUrl);
        } catch {
          // Keep the current URL rather than crashing the app.
        }
      }
      if (panRef) {
        pendingPanRefFromUrl.current = panRef;
      }
      const inst = hash.match(/[?&]instrument=(\d+)/);
      if (inst) setSelectedInstrumentId(Number(inst[1]));
      const nextTab = hash.replace("#", "").split("?")[0] as NavTab;
      const hashQuery = hash.includes("?") ? new URLSearchParams(hash.split("?")[1]) : null;
      if (nextTab === "inbox") {
        const hashJob = hashQuery?.get("job") ?? null;
        const hashTab = hashQuery?.get("tab");
        setInboxJob(hashJob);
        if (hashJob) setInboxSubTab("jobs");
        else if (hashTab === "upload" || hashTab === "history" || hashTab === "jobs") {
          setInboxSubTab(hashTab);
        }
      }
      if (
        ["overview", "holdings", "health", "tax", "inbox", "reconcile", "overlap", "settings"].includes(nextTab)
      ) {
        setTab(nextTab);
      }
      if (nextTab === "settings") {
        const parts = settingsPathParts(hash);
        setSettingsSubTabRequest(parts.tab);
        setSettingsAccountRequest(parts.account);
        setSettingsInstrumentRequest(parts.instrument);
      }
      setHashPanTick((n) => n + 1);
    };
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  // Resolve the opaque scope after sign-in and clear it if the PAN was removed.
  useEffect(() => {
    if (!meta) return;
    const pending = pendingPanRefFromUrl.current;
    if (pending) {
      pendingPanRefFromUrl.current = null;
      const hit = panById(meta.pans, pending);
      if (hit) {
        setSelectedPan(hit.pan_id);
        return;
      }
    }
    if (selectedPan && !meta.pans.some((p) => p.pan_id === selectedPan)) setSelectedPan("");
  }, [meta, selectedPan, hashPanTick]);

  // Global keyboard shortcuts: Cmd/Ctrl+K, P privacy, ? shortcuts, g+<key> nav chords
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setShortcutsOpen(false);
        setPaletteOpen((v) => !v);
        return;
      }

      const tag = document.activeElement?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") {
        return;
      }
      if (e.metaKey || e.ctrlKey || e.altKey) return;

      if (e.key === "p" || e.key === "P") {
        setPrivacy((v) => !v);
        return;
      }
      if (e.key === "?") {
        e.preventDefault();
        setPaletteOpen(false);
        setShortcutsOpen((v) => !v);
        return;
      }

      const now = Date.now();
      if (e.key === "g") {
        gChordRef.current = now;
        return;
      }
      if (now - gChordRef.current < 900) {
        const map: Record<string, NavTab> = {
          o: "overview",
          h: "holdings",
          d: "health",
          t: "tax",
          i: "inbox",
          r: "reconcile",
          l: "overlap",
          s: "settings",
        };
        const target = map[e.key.toLowerCase()];
        if (target) {
          e.preventDefault();
          gChordRef.current = 0;
          setTab(target);
          if (target !== "holdings") {
            setSelectedInstrumentId(null);
            setManualPanelOpen(false);
          }
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const handleEditEvent = useCallback(
    async (eventId: number, payload: EventEditPayload) => {
      await apiJson(`/api/events/${eventId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      await refreshData();
    },
    [refreshData]
  );

  const handleDeleteEvent = useCallback(
    async (eventId: number, confirmShortfall = false) => {
      await apiJson(`/api/events/${eventId}`, {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirm_shortfall: confirmShortfall }),
      });
      await refreshData();
    },
    [refreshData]
  );

  const handleBulkDeleteEvents = useCallback(
    async (eventIds: number[], confirmShortfall = false) => {
      await apiJson("/api/events/bulk-delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ event_ids: eventIds, confirm_shortfall: confirmShortfall }),
      });
      await refreshData();
    },
    [refreshData]
  );

  const handleRemoveInstrument = useCallback(
    async (instrumentId: number, ignoreFutureImports: boolean) => {
      await apiJson(`/api/instruments/${instrumentId}/remove`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          // The request body (not the URL) carries the PAN itself.
          pan: panById(meta?.pans || [], selectedPan)?.pan || null,
          ignore_future_imports: ignoreFutureImports,
          clear_snapshots: true,
        }),
      });
      if (selectedInstrumentId === instrumentId) {
        setSelectedInstrumentId(null);
      }
      await refreshData();
    },
    [refreshData, selectedInstrumentId, selectedPan, meta]
  );

  const navigateQualityPath = useCallback((path: string) => {
    const [beforeHash, hashPart = ""] = path.split("#", 2);
    const [pathPart, queryPart = ""] = beforeHash.split("?", 2);
    const clean = pathPart.replace(/^\/+/, "");
    const map: Record<string, NavTab> = {
      overview: "overview",
      holdings: "holdings",
      health: "health",
      tax: "tax",
      inbox: "inbox",
      reconcile: "reconcile",
      overlap: "overlap",
      settings: "settings",
    };
    const target = map[clean];
    if (!target) return;
    const params = new URLSearchParams(queryPart || hashPart);
    const pid = params.get("pan_id");
    if (pid && hasPan(pid)) setSelectedPan(pid);
    const tabParam = params.get("tab");
    if (target === "inbox") {
      const jobParam = params.get("job");
      if (jobParam) setInboxSubTab("jobs");
      else if (tabParam === "upload" || tabParam === "history" || tabParam === "jobs") {
        setInboxSubTab(tabParam);
      }
      setInboxJob(jobParam);
    } else {
      setInboxJob(null);
    }
    if (target === "settings") {
      if (
        tabParam === "family" ||
        tabParam === "system" ||
        tabParam === "security"
      ) {
        setSettingsSubTabRequest(tabParam);
      } else {
        setSettingsSubTabRequest(null);
      }
      const account = params.get("account");
      setSettingsAccountRequest(account && /^\d+$/.test(account) ? Number(account) : null);
      const fundInstrument = params.get("instrument");
      setSettingsInstrumentRequest(
        fundInstrument && /^\d+$/.test(fundInstrument) ? Number(fundInstrument) : null
      );
    } else {
      setSettingsAccountRequest(null);
      setSettingsInstrumentRequest(null);
    }
    if (target === "holdings" || target === "tax") {
      const inst = params.get("instrument");
      const instId = inst && /^\d+$/.test(inst) ? Number(inst) : null;
      setSelectedInstrumentId(instId);
      const editEvent = params.get("edit_event");
      setPendingEditEventId(
        target === "holdings" && editEvent && /^\d+$/.test(editEvent)
          ? Number(editEvent)
          : null
      );
      setPendingFmvOpen(target === "holdings" && instId !== null && params.get("fmv") === "1");
      setManualPanelOpen(false);
      const bonusCredit = target === "holdings" ? params.get("bonus_credit") : null;
      setBonusCreditOpen(
        target === "holdings" && instId !== null && bonusCredit
          ? { instrumentId: instId, date: bonusCredit }
          : null
      );
    } else {
      setSelectedInstrumentId(null);
      setPendingEditEventId(null);
      setPendingFmvOpen(false);
      setManualPanelOpen(false);
      setBonusCreditOpen(null);
    }
    setTab(target);
  }, [hasPan]);

  const handleSgbDetailsChanged = useCallback(
    async (instrumentId: number, payload: Record<string, string>) => {
      await apiJson(`/api/instruments/${instrumentId}/sgb-details`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      await refreshData();
    },
    [refreshData]
  );

  const qualityUi = useMemo(
    () => ({ privacy, navigate: navigateQualityPath }),
    [privacy, navigateQualityPath]
  );

  const handleEnterSample = useCallback(async () => {
    try {
      await apiJson("/api/sample-data/enter", { method: "POST" });
      window.location.reload();
    } catch (e) {
      setBannerError(e instanceof Error ? e.message : "Could not open sample data");
    }
  }, [setBannerError]);

  const handleLeaveSample = useCallback(async () => {
    try {
      await apiJson("/api/sample-data/leave", { method: "POST" });
      window.location.reload();
    } catch (e) {
      setBannerError(e instanceof Error ? e.message : "Could not leave sample data");
    }
  }, [setBannerError]);

  const navBadges = useMemo<Partial<Record<NavTab, NavBadge>>>(() => {
    const out: Partial<Record<NavTab, NavBadge>> = {};
    const staleCount = overview?.freshness_chips.filter((c) => c.stale).length || 0;
    if (staleCount > 0) {
      out.inbox = { count: staleCount, tone: "warning" };
    }
    const reconcileMismatches = loadedTabs.reconcile
      ? reconcileRows.filter((r) => r.status === "mismatch").length
      : overview?.risk_notes.some((n) => n.note_key.includes("reconcile"))
      ? 1
      : 0;
    if (reconcileMismatches > 0) {
      out.reconcile = { count: reconcileMismatches, tone: "warning" };
    }
    const healthCount = dataHealth?.summary.attention_count || 0;
    if (healthCount > 0) {
      out.health = { count: healthCount, tone: "warning" };
    }
    return out;
  }, [overview, reconcileRows, loadedTabs.reconcile, dataHealth]);

  // Escape closes a panel even while its holding detail is still loading (before the panel's
  // focus trap is mounted). When a trap is mounted it handles Escape itself as the topmost trap.
  useEffect(() => {
    if (selectedInstrumentId === null && !manualPanelOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented || hasOpenFocusTrap()) return;
      e.preventDefault();
      if (manualPanelOpen) {
        setManualPanelOpen(false);
        setManualPrefill(null);
        return;
      }
      setSelectedInstrumentId(null);
      setBonusCreditOpen(null);
      setPendingEditEventId(null);
      setPendingFmvOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [selectedInstrumentId, manualPanelOpen]);

  // Close a holding detail panel when the person or asset filter changes: it belonged to the
  // old scope and must not stay interactive while the new scope loads. A deep-link that opens a
  // panel together with the new scope (previous panel closed) is kept.
  const prevScopePanelRef = useRef({ scope: `${selectedPan}|${selectedBucket}`, instrument: selectedInstrumentId });
  useEffect(() => {
    const prev = prevScopePanelRef.current;
    const next = { scope: `${selectedPan}|${selectedBucket}`, instrument: selectedInstrumentId };
    prevScopePanelRef.current = next;
    if (prev.scope === next.scope) return;
    if (prev.instrument === null && next.instrument !== null) return;
    setSelectedInstrumentId(null);
    setPendingEditEventId(null);
    setPendingFmvOpen(false);
    setBonusCreditOpen(null);
  }, [selectedPan, selectedBucket, selectedInstrumentId]);

  if (auth === null) {
    if (authError) {
      return (
        <div className="min-h-screen flex items-center justify-center bg-[var(--cv-surface)] p-4">
          <div role="alert" className="cv-card p-6 max-w-md w-full space-y-3 text-center">
            <h1 className="text-[18px] font-semibold text-[var(--cv-ink)]">
              {authError}
            </h1>
            <p className="text-[13px] text-[var(--cv-ink-muted)] leading-relaxed">
              Chavanni could not be reached. Check that the server is running, then try again.
            </p>
            <button
              type="button"
              onClick={() => void loadAuth()}
              className="inline-flex items-center justify-center px-4 py-2 rounded-[2px] bg-[var(--cv-accent)] hover:bg-[var(--cv-accent-hover)] text-[var(--cv-accent-ink)] text-[13px] font-semibold"
            >
              Try again
            </button>
          </div>
        </div>
      );
    }
    return (
      <div className="min-h-screen flex items-center justify-center bg-[var(--cv-surface)] text-[var(--cv-ink-muted)] text-[14px]">
        Loading Chavanni…
      </div>
    );
  }

  if (!auth.authenticated || auth.scope !== "full") {
    return (
      <PageLoadErrorBoundary resetKey="auth">
        <React.Suspense
          fallback={
            <div className="min-h-screen flex items-center justify-center bg-[var(--cv-surface)] text-[var(--cv-ink-muted)] text-[14px]">
              Loading Chavanni…
            </div>
          }
        >
          <AuthScreen
            hasPasskeys={auth.has_passkeys}
            rpId={auth.rp_id ?? ""}
            webauthnError={auth.webauthn_error ?? null}
            scope={auth.scope}
            dataMode={dataMode}
            themeMode={themeMode}
            onCycleTheme={cycleTheme}
            onAuthenticated={loadAuth}
          />
        </React.Suspense>
      </PageLoadErrorBoundary>
    );
  }

  const pans = meta?.pans || [];

  const closeRightPanel = () => {
    if (manualPanelOpen) {
      setManualPanelOpen(false);
      setManualPrefill(null);
      return;
    }
    setSelectedInstrumentId(null);
    setBonusCreditOpen(null);
    setPendingEditEventId(null);
    setPendingFmvOpen(false);
  };
  const rightPanelTitle = manualPanelOpen
    ? "Add manual transaction or asset"
    : holdingDetail?.holding.name || "Holding details";

  const panelContent =
    tab === "holdings" && manualPanelOpen ? (
      <ManualEventPanel
        open={true}
        pans={pans}
        accounts={meta?.accounts || []}
        prefill={manualPrefill}
        privacy={privacy}
        onClose={closeRightPanel}
        onSaved={(message) => setHoldingsNotice(message)}
        onAddManualEvent={async (payload) => {
          const result = await apiJson<{ account_label?: string | null }>(
            "/api/manual-events",
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(payload),
            }
          );
          await refreshData();
          return result;
        }}
      />
    ) : (tab === "holdings" || tab === "tax") && holdingDetail !== null ? (
      <HoldingDetailPanel
        detail={holdingDetail}
        selectedPan={selectedPan}
        privacy={privacy}
        allotmentLeadDays={meta?.corporate_action_allotment_lead_days ?? 0}
        themeKey={resolvedTheme}
        onClose={closeRightPanel}
        openBonusCreditDate={
          bonusCreditOpen &&
          (bonusCreditOpen.instrumentId === null ||
            bonusCreditOpen.instrumentId === holdingDetail?.holding.instrument_id)
            ? bonusCreditOpen.date
            : null
        }
        onOpenedBonusCredit={() => setBonusCreditOpen(null)}
        onQuickAddTransaction={(holding) => {
          setSelectedInstrumentId(null);
          setBonusCreditOpen(null);
          setPendingFmvOpen(false);
          setManualPrefill({
            kind: holding.kind,
            name: holding.name,
            isin: holding.isin || "",
            ticker: holding.ticker || "",
            price: holding.latest_price || "",
          });
          setManualPanelOpen(true);
        }}
        onCorporateActionsChanged={refreshData}
        onEditEvent={handleEditEvent}
        onDeleteEvent={handleDeleteEvent}
        onRemoveInstrument={handleRemoveInstrument}
        onTaxClassChanged={refreshData}
        onSgbDetailsChanged={handleSgbDetailsChanged}
        editEventId={pendingEditEventId}
        onEditEventHandled={() => setPendingEditEventId(null)}
        // While the linked holding loads, the panel still shows the previous one.
        openFmv={
          pendingFmvOpen && holdingDetail.holding.instrument_id === selectedInstrumentId
        }
        onFmvOpenHandled={() => setPendingFmvOpen(false)}
        onFmvChanged={refreshData}
        pans={pans}
        accounts={meta?.accounts || []}
        returnFocusKey={selectedInstrumentId}
      />
    ) : undefined;

  const activeRightPanel = panelContent ? (
    <PageLoadErrorBoundary
      resetKey={`panel-${tab}-${selectedInstrumentId ?? "manual"}`}
      panel={{ title: rightPanelTitle, onClose: closeRightPanel }}
    >
      <React.Suspense
        fallback={
          <RightPanel open title={rightPanelTitle} onClose={closeRightPanel}>
            <div role="status" className="cv-card p-4 text-[13px] text-[var(--cv-ink-muted)]">
              Loading…
            </div>
          </RightPanel>
        }
      >
        {panelContent}
      </React.Suspense>
    </PageLoadErrorBoundary>
  ) : undefined;

  const loadedScopeParams = new URLSearchParams(loadedScope || "");
  const loadedScopePan = loadedScopeParams.get("pan_id") || "";
  const loadedScopeBucket = loadedScopeParams.get("bucket") || "all";
  const staleScopeName = tabDataStaleForChoice
    ? scopeLabel(loadedScopePan, loadedScopeBucket, pans)
    : "";
  const currentScopeName = scopeLabel(selectedPan, selectedBucket, pans);
  const pagePan = tabDataStaleForChoice ? loadedScopePan : selectedPan;
  const pageBucket = tabDataStaleForChoice ? loadedScopeBucket : selectedBucket;

  return (
    <QualityUiContext.Provider value={qualityUi}>
    <AppShell
      activeTab={tab}
      onSelectTab={(t) => {
        setSettingsSubTabRequest(null);
        setInboxJob(null);
        setTab(t);
        if (t !== "holdings") {
          setSelectedInstrumentId(null);
          setPendingEditEventId(null);
          setPendingFmvOpen(false);
          setManualPanelOpen(false);
          setHoldingsNotice(null);
        }
      }}
      pans={pans}
      selectedPan={selectedPan}
      onSelectPan={setSelectedPan}
      selectedBucket={selectedBucket}
      onSelectBucket={setSelectedBucket}
      sampleMode={dataMode === "sample"}
      privacy={privacy}
      onTogglePrivacy={() => setPrivacy((v) => !v)}
      themeMode={themeMode}
      onCycleTheme={cycleTheme}
      onOpenCommandPalette={() => {
        setShortcutsOpen(false);
        setPaletteOpen(true);
      }}
      onOpenShortcuts={() => {
        setPaletteOpen(false);
        setShortcutsOpen(true);
      }}
      onPrefetchBucket={prefetchBucket}
      onCancelPrefetchBucket={cancelBucketPrefetch}
      onPrefetchPanChoices={prefetchPanChoices}
      onCancelPrefetchPanChoices={cancelPanPrefetch}
      badges={navBadges}
      onLogout={async () => {
        try {
          await fetch("/api/auth/logout", { method: "POST" });
        } finally {
          resetData();
          setSettingsSubTabRequest(null);
          setHoldingDetail(null);
          setBannerError(null);
          await loadAuth();
        }
      }}
      loading={tabLoading}
      dataMode={dataMode}
      onLeaveSample={handleLeaveSample}
      rightPanel={tabDataStaleForChoice ? undefined : activeRightPanel}
    >
      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        shortcutsOpen={shortcutsOpen}
        onCloseShortcuts={() => setShortcutsOpen(false)}
        pans={pans}
        selectedPan={selectedPan}
        privacy={privacy}
        themeMode={themeMode}
        holdings={holdings}
        onNavigate={(nextTab, extra) => {
          setTab(nextTab);
          if (extra?.instrumentId) {
            setManualPanelOpen(false);
            setSelectedInstrumentId(extra.instrumentId);
          } else if (nextTab !== "holdings") {
            setSelectedInstrumentId(null);
            setManualPanelOpen(false);
          }
        }}
        onSelectPan={setSelectedPan}
        onOpenManual={() => {
          setTab("holdings");
          setSelectedInstrumentId(null);
          setManualPrefill(null);
          setHoldingsNotice(null);
          setManualPanelOpen(true);
        }}
        onSyncAll={handleSyncAll}
        onTogglePrivacy={() => setPrivacy((v) => !v)}
        onCycleTheme={cycleTheme}
        sampleMode={dataMode === "sample"}
      />

      {bannerError && (
        <div
          role="alert"
          className="mb-4 p-3 rounded-[2px] border border-[var(--cv-error)] bg-[var(--cv-error-soft)] text-[var(--cv-error)] text-[13px]"
        >
          {bannerError}
        </div>
      )}

      <PageLoadErrorBoundary resetKey={tab}>
        <React.Suspense fallback={<LoadingCard message={TAB_LOADING_LABELS[tab]} />}>
          {!loadedTabs[tab] ? (
            tabError ? (
              <PageErrorCard message={tabError} onRetry={() => void refreshData()} />
            ) : (
              <LoadingCard message={TAB_LOADING_LABELS[tab]} />
            )
          ) : (
            <>
          {tabDataStaleForChoice && tabError ? (
            <PageErrorCard message={tabError} onRetry={() => void refreshData()} />
          ) : null}
          {tabDataStaleForChoice && !tabError && (
            <div
              role="status"
              aria-live="polite"
              className="mb-4 p-2.5 rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[12px] text-[var(--cv-ink)] flex items-center gap-2"
            >
              <span
                aria-hidden="true"
                className="inline-block w-3 h-3 shrink-0 rounded-full border-2 border-[var(--cv-accent)] border-t-transparent animate-spin"
              />
              <span>
                Showing <strong>{staleScopeName}</strong> — loading <strong>{currentScopeName}</strong>…
              </span>
            </div>
          )}
          {tabError && !tabDataStaleForChoice && (
            <div
              role="alert"
              className="mb-4 p-3 rounded-[2px] border border-[var(--cv-error)] bg-[var(--cv-error-soft)] text-[var(--cv-error)] text-[13px] flex flex-wrap items-center justify-between gap-3"
            >
              <div>
                <div className="font-semibold">
                  {tabError.includes("can't be reached")
                    ? "Chavanni can't be reached"
                    : "Could not refresh this page"}
                </div>
                <div className="text-[12px] mt-0.5">
                  {tabError.includes("can't be reached")
                    ? "Showing figures from the last successful load; check that the server is running."
                    : `${tabError} Showing figures from the last successful load.`}
                </div>
              </div>
              <button
                type="button"
                onClick={() => void refreshData()}
                className="inline-flex items-center justify-center px-3 py-1.5 rounded-[2px] bg-[var(--cv-accent)] hover:bg-[var(--cv-accent-hover)] text-[var(--cv-accent-ink)] text-[12px] font-semibold"
              >
                Try again
              </button>
            </div>
          )}
          <div
            hidden={tabDataStaleForChoice && Boolean(tabError)}
            inert={tabDataStaleForChoice && !tabError ? true : undefined}
            aria-busy={tabDataStaleForChoice && !tabError ? true : undefined}
            className={
              tabDataStaleForChoice && !tabError
                ? "opacity-60 pointer-events-none transition-opacity"
                : undefined
            }
          >
          {tab === "overview" && overview && (
            <OverviewPage
              data={overview}
              privacy={privacy}
              themeKey={resolvedTheme}
              syncing={syncing}
              selectedPeriod={selectedPeriod}
              onSelectPeriod={setSelectedPeriod}
              sampleMode={dataMode === "sample"}
              onOpenManual={() => {
                setTab("holdings");
                setSelectedInstrumentId(null);
                setManualPrefill(null);
                setHoldingsNotice(null);
                setManualPanelOpen(true);
              }}
              onEnterSample={handleEnterSample}
              onNavigate={(nextTab, extra) => {
                if (extra?.panId) setSelectedPan(extra.panId);
                if (extra?.instrumentId) setSelectedInstrumentId(extra.instrumentId);
                if (extra?.inboxTab) setInboxSubTab(extra.inboxTab);
                setInboxJob(extra?.inboxJob ?? null);
                setTab(nextTab);
              }}
              onDismissNote={async (noteKey, action) => {
                try {
                  await apiJson(`/api/notes/${encodeURIComponent(noteKey)}/dismiss`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ action, snooze_days: 14 }),
                  });
                  await refreshData();
                } catch (e) {
                  setBannerError(e instanceof Error ? e.message : "Failed to update note");
                }
              }}
              onSyncAll={handleSyncAll}
            />
          )}

          {tab === "health" && dataHealth && (
            <DataHealthPage
              data={dataHealth}
              privacy={privacy}
              accounts={meta?.accounts || []}
              onNavigate={navigateQualityPath}
              onChanged={refreshData}
            />
          )}

          {tab === "holdings" && (
            <HoldingsPage
              holdings={holdings}
              lots={lots}
              events={events}
              unmatchedSales={unmatchedSales}
              selectedPan={pagePan}
              selectedInstrumentId={selectedInstrumentId}
              bucket={pageBucket}
              privacy={privacy}
              sampleMode={dataMode === "sample"}
              onSelectInstrument={(id) => {
                setManualPanelOpen(false);
                setPendingFmvOpen(false);
                setSelectedInstrumentId(id);
              }}
              onOpenManualPanel={() => {
                setSelectedInstrumentId(null);
                setPendingFmvOpen(false);
                setManualPrefill(null);
                setHoldingsNotice(null);
                setManualPanelOpen(true);
              }}
              onOpenInbox={() => {
                setSelectedInstrumentId(null);
                setPendingFmvOpen(false);
                setManualPanelOpen(false);
                setTab("inbox");
              }}
              onEditEvent={handleEditEvent}
              onDeleteEvent={handleDeleteEvent}
              onBulkDeleteEvents={handleBulkDeleteEvents}
              onRemoveInstrument={handleRemoveInstrument}
              summary={holdingsSummary}
              accounts={meta?.accounts || []}
              onDataChanged={refreshData}
              notice={holdingsNotice}
            />
          )}

          {tab === "tax" && (
            <TaxPage
              pans={pans}
              selectedPan={pagePan}
              onSelectPan={setSelectedPan}
              availableFys={
                meta?.available_fys && meta.available_fys.length > 0
                  ? meta.available_fys
                  : [currentFyIst()]
              }
              selectedFy={selectedFy || meta?.current_fy || currentFyIst()}
              onSelectFy={setSelectedFy}
              gains={gains}
              harvest={harvest}
              income={income}
              taxLabels={taxLabels}
              privacy={privacy}
              sampleMode={dataMode === "sample"}
              themeKey={resolvedTheme}
              onEditEvent={handleEditEvent}
              onOpenTaxClass={(instrumentId) => {
                setManualPanelOpen(false);
                setPendingFmvOpen(false);
                setSelectedInstrumentId(instrumentId);
              }}
              onError={(message) => setBannerError(message)}
            />
          )}

          {tab === "inbox" && (
            <InboxPage
              imports={imports}
              jobs={jobs}
              pans={pans}
              accounts={meta?.accounts || []}
              scheduledJobs={settingsSummary?.scheduled_jobs || []}
              staleChips={overview?.freshness_chips.filter((c) => c.stale) || []}
              activeSubTab={inboxSubTab}
              focusJob={inboxJob}
              onChangeSubTab={(next) => {
                setInboxSubTab(next);
                setInboxJob(null);
              }}
              privacy={privacy}
              sampleMode={dataMode === "sample"}
              onNavigateSettings={() => setTab("settings")}
              onPreview={async (fd) =>
                apiJson<ImportPreviewResponse>("/api/imports/preview", {
                  method: "POST",
                  body: fd,
                })
              }
              onRereadImport={async (id, fd) =>
                apiJson<ImportPreviewResponse>(`/api/imports/${id}/reread`, {
                  method: "POST",
                  body: fd,
                })
              }
              onCommit={async (
                token,
                panConfirmations,
                includeConflicts,
                conflictResolutions,
                depositoryAnswers,
                accountOverrides,
                confirmLostEdits,
                skipRefresh
              ) => {
                const res = await apiJson<{
                  already_imported: boolean;
                  inserted_events: number;
                  skipped_duplicates: number;
                  inserted_snapshots: number;
                  settled_events?: number;
                  settled_stored_rows?: number;
                }>("/api/imports/commit", {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({
                    preview_token: token,
                    pan_confirmations: panConfirmations,
                    include_conflicts: includeConflicts,
                    conflict_resolutions: conflictResolutions,
                    depository_answers: depositoryAnswers,
                    account_overrides: accountOverrides,
                    confirm_lost_edits: confirmLostEdits ?? false,
                  }),
                });
                if (!skipRefresh) {
                  await refreshAfterWrite();
                }
                return res;
              }}
              onBatchComplete={async () => {
                await refreshAfterWrite();
              }}
              onReverseImport={async (id) => {
                const res = await apiJson<ReverseImportDto>(`/api/imports/${id}/reverse`, {
                  method: "POST",
                });
                await refreshAfterWrite();
                return res;
              }}
              onRunJob={async (jobName) => {
                await apiJson(`/api/jobs/${encodeURIComponent(jobName)}/run`, { method: "POST" });
                await refreshAfterWrite();
                setInboxJob(null);
              }}
            />
          )}

          {tab === "reconcile" && (
            <ReconcilePage
              rows={reconcileRows}
              doubleCounts={doubleCounts}
              privacy={privacy}
              onFixOpeningLot={(row) => {
                setSelectedInstrumentId(row.instrument_id);
                setTab("holdings");
              }}
            />
          )}

          {tab === "overlap" && lookThrough && (
            <OverlapRiskPage
              data={lookThrough}
              privacy={privacy}
              sampleMode={dataMode === "sample"}
              themeKey={resolvedTheme}
              onRunJob={async (jobName) => {
                await apiJson(`/api/jobs/${encodeURIComponent(jobName)}/run`, { method: "POST" });
                await refreshData();
              }}
            />
          )}

          {tab === "settings" && (
            <SettingsPage
              summary={settingsSummary}
              passkeys={passkeys}
              sessions={sessions}
              recoveryKeyStatus={recoveryKeyStatus}
              secretNames={secretNames}
              pans={pans}
              accounts={meta?.accounts || []}
              privacy={privacy}
              dataMode={dataMode}
              initialSubTab={settingsSubTabRequest ?? undefined}
              initialAccountId={settingsAccountRequest}
              initialInstrumentId={settingsInstrumentRequest}
              onUpdatePreferences={async (prefs, confirmBackupSecondDir = false) => {
                const res = await apiJson<PreferencesUpdateResponse>("/api/settings/preferences", {
                  method: "PATCH",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({
                    preferences: prefs,
                    confirm_backup_second_dir: confirmBackupSecondDir,
                  }),
                });
                await refreshData();
                return res;
              }}
              onUpsertPan={async (pan, label, isPrimary) => {
                await apiJson("/api/settings/pans", {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({ pan, label, is_primary: isPrimary }),
                });
                await refreshData();
              }}
              onReassignAccountPan={async (accountId, ownerPan) => {
                await apiJson(`/api/settings/accounts/${accountId}/reassign-pan`, {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({ owner_pan: ownerPan }),
                });
                await refreshData();
              }}
              onSetAccountLink={async (accountId, holdsInAccountId, targetKind, instrumentId) => {
                await apiJson(`/api/settings/accounts/${accountId}/link`, {
                  method: "PUT",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({
                    holds_in_account_id: holdsInAccountId,
                    ...(targetKind ? { target_kind: targetKind } : {}),
                    ...(instrumentId != null ? { instrument_id: instrumentId } : {}),
                  }),
                });
                await refreshData();
              }}
              onSignOutSession={async (id) => {
                await apiJson(`/api/settings/sessions/${id}`, { method: "DELETE" });
                await refreshData();
              }}
              onSignOutOtherSessions={async () => {
                const res = await apiJson<{ signed_out: number }>(
                  "/api/settings/sessions/sign-out-others",
                  { method: "POST" }
                );
                await refreshData();
                return res.signed_out;
              }}
              onCreateRecoveryKey={async () => {
                const res = await apiJson<RecoveryKeyCreatedResponse>(
                  "/api/settings/recovery-key",
                  { method: "POST" }
                );
                await refreshData();
                return res;
              }}
              onDeletePasskey={async (id) => {
                const res = await apiJson<{ signed_out: number }>(
                  `/api/settings/passkeys/${id}`,
                  { method: "DELETE" }
                );
                await refreshData();
                return res.signed_out;
              }}
              onSaveSecret={async (name, value) => {
                await apiJson("/api/settings/secrets", {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({ name, value }),
                });
                await refreshData();
              }}
              onDeleteSecret={async (name) => {
                await apiJson(`/api/settings/secrets/${encodeURIComponent(name)}`, {
                  method: "DELETE",
                });
                await refreshData();
              }}
              onUpdateSchedule={async (jobName, enabled, cron) => {
                await apiJson(`/api/settings/schedules/${encodeURIComponent(jobName)}`, {
                  method: "PUT",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({ enabled, cron }),
                });
                await refreshData();
              }}
              onRunJob={async (jobName) => {
                await apiJson(`/api/jobs/${encodeURIComponent(jobName)}/run`, { method: "POST" });
                await refreshData();
              }}
              onRestoreIgnoredInstrument={async (instrumentId) => {
                await apiJson(`/api/settings/ignored-instruments/${instrumentId}`, {
                  method: "DELETE",
                });
                await refreshData();
              }}
              onRunBackup={async () => {
                await apiJson("/api/jobs/backup/run", { method: "POST" });
                await refreshData();
              }}
              onResetNotes={async () => {
                await apiJson("/api/settings/notes/reset", { method: "POST" });
                await refreshData();
              }}
              onRefresh={refreshData}
            />
          )}
          </div>
            </>
          )}
        </React.Suspense>
      </PageLoadErrorBoundary>
    </AppShell>
    </QualityUiContext.Provider>
  );
};
