import { useCallback, useEffect, useRef, useState } from "react";
import type { components } from "../api/schema";
import type { NavTab } from "../components/shell/AppShell";
import { ApiError, apiJson } from "../lib/api";
import { createLatestOnly, type LatestOnly } from "../lib/dataHealth";
import { ASSET_BUCKETS } from "../lib/buckets";
import { currentFyIst } from "../lib/istDate";

type AuthStatusResponse = components["schemas"]["AuthStatusResponse"];
type MetaResponse = components["schemas"]["MetaResponse"];
type OverviewResponse = components["schemas"]["OverviewResponse"];
type HoldingDto = components["schemas"]["HoldingDto"];
type HoldingsSummaryResponse = components["schemas"]["HoldingsSummaryResponse"];
type LotDto = components["schemas"]["LotDto"];
type RecentEventDto = components["schemas"]["RecentEventDto"];
type UnmatchedSaleDto = components["schemas"]["UnmatchedSaleDto"];
type GainsResponse = components["schemas"]["GainsResponse"];
type TaxHarvestResponse = components["schemas"]["TaxHarvestResponse"];
type ReconcileRowDto = components["schemas"]["ReconcileRowDto"];
type PossibleDoubleCountDto = components["schemas"]["PossibleDoubleCountDto"];
type LookThroughResponse = components["schemas"]["LookThroughResponse"];
type ImportFileDto = components["schemas"]["ImportFileDto"];
type JobRunDto = components["schemas"]["JobRunDto"];
type IncomeResponse = components["schemas"]["IncomeResponse"];
type TaxLabelsResponse = components["schemas"]["TaxLabelsResponse"];
type SettingsSummaryResponse = components["schemas"]["SettingsSummaryResponse"];
type PasskeyDto = components["schemas"]["PasskeyDto"];
type SessionDto = components["schemas"]["SessionDto"];
type RecoveryKeyStatusDto = components["schemas"]["RecoveryKeyStatusDto"];
type DataHealthResponse = components["schemas"]["DataHealthResponse"];

type TabPayload =
  | { tab: "overview"; data: OverviewResponse }
  | {
      tab: "holdings";
      holdings: HoldingDto[];
      lots: LotDto[];
      events: RecentEventDto[];
      unmatchedSales: UnmatchedSaleDto[];
      summary: HoldingsSummaryResponse;
    }
  | { tab: "health"; data: DataHealthResponse }
  | {
      tab: "tax";
      income: IncomeResponse;
      gains: GainsResponse | null;
      harvest: TaxHarvestResponse | null;
      labels: TaxLabelsResponse;
    }
  | {
      tab: "reconcile";
      rows: ReconcileRowDto[];
      doubleCounts: PossibleDoubleCountDto[];
    }
  | { tab: "overlap"; data: LookThroughResponse }
  | {
      tab: "inbox";
      imports: ImportFileDto[];
      jobs: JobRunDto[];
      settingsSummary: SettingsSummaryResponse;
    }
  | {
      tab: "settings";
      settingsSummary: SettingsSummaryResponse;
      passkeys: PasskeyDto[];
      secretNames: string[];
      jobs: JobRunDto[];
      sessions: SessionDto[];
      recoveryKeyStatus: RecoveryKeyStatusDto;
    };

interface CacheEntry {
  payload: TabPayload;
  epoch: number;
  units: number;
}

const MAX_CACHE_ENTRIES = 16;
const MAX_CACHE_UNITS = 40000;
const PREFETCH_BUCKETS = new Set<string>(["all", "mutual_funds", "stocks", "etfs"]);

function estimateUnits(value: unknown, depth = 0): number {
  if (value === null || typeof value !== "object") return 1;
  if (Array.isArray(value)) {
    if (value.length === 0) return 1;
    const sampleCount = Math.min(value.length, 10);
    let sampleUnits = 0;
    for (let i = 0; i < sampleCount; i += 1) {
      sampleUnits += estimateUnits(value[i], depth + 1);
    }
    return 1 + Math.ceil((sampleUnits / sampleCount) * value.length);
  }
  if (depth > 4) return 1;
  let units = 1;
  for (const child of Object.values(value as Record<string, unknown>)) {
    units += estimateUnits(child, depth + 1);
  }
  return units;
}

function ledgerCacheKey(
  dataMode: "real" | "sample",
  tab: NavTab,
  scope: string,
  period: string,
  fy: string
): string {
  const scoped = tab === "inbox" || tab === "settings" ? "" : scope;
  const periodPart = tab === "overview" ? period : "";
  const fyPart = tab === "tax" ? fy : "";
  return `${dataMode}|${tab}|${scoped}|${periodPart}|${fyPart}`;
}

function tabScope(tab: NavTab, qs: string): string {
  return tab === "inbox" || tab === "settings" ? "" : qs;
}

function isBackgroundPrefetchTab(tab: NavTab): tab is Exclude<NavTab, "health"> {
  return (
    tab === "overview" ||
    tab === "holdings" ||
    tab === "tax" ||
    tab === "reconcile" ||
    tab === "overlap"
  );
}

function isIdlePrefetchTab(tab: NavTab): tab is Exclude<NavTab, "health"> {
  return tab === "overview" || tab === "holdings" || tab === "reconcile" || tab === "overlap";
}

function buildScopeQs(pan: string, bucket: string): string {
  const p = new URLSearchParams();
  if (pan) p.set("pan_id", pan);
  if (bucket && bucket !== "all") p.set("bucket", bucket);
  return p.toString();
}

interface ScopeParams {
  pan: string;
  bucket: string;
  period: string;
  fy: string;
  qs: string;
}

async function fetchTabPayload(
  targetTab: Exclude<NavTab, "health">,
  scope: ScopeParams,
  reqInit?: RequestInit
): Promise<TabPayload> {
  const { pan, bucket, period, fy, qs } = scope;
  if (targetTab === "overview") {
    const ovQs = new URLSearchParams(qs);
    ovQs.set("period", period);
    const ov = await apiJson<OverviewResponse>(`/api/overview?${ovQs.toString()}`, reqInit);
    return { tab: "overview", data: ov };
  }
  if (targetTab === "holdings") {
    const [hs, ltList, evList, unmatchedList, sum] = await Promise.all([
      apiJson<HoldingDto[]>(`/api/holdings?${qs}`, reqInit),
      apiJson<LotDto[]>(`/api/lots?${qs}`, reqInit),
      apiJson<RecentEventDto[]>(`/api/events?${qs}`, reqInit),
      apiJson<UnmatchedSaleDto[]>(`/api/unmatched-sales?${qs}`, reqInit),
      apiJson<HoldingsSummaryResponse>(`/api/holdings/summary?${qs}`, reqInit),
    ]);
    return {
      tab: "holdings",
      holdings: hs,
      lots: ltList,
      events: evList,
      unmatchedSales: unmatchedList,
      summary: sum,
    };
  }
  if (targetTab === "tax") {
    const bucketQs = bucket && bucket !== "all" ? `&bucket=${encodeURIComponent(bucket)}` : "";
    const incPromise = apiJson<IncomeResponse>(
      `/api/income?fy=${encodeURIComponent(fy)}${pan ? `&pan_id=${encodeURIComponent(pan)}` : ""}${bucketQs}`,
      reqInit
    );
    const labelsPromise = apiJson<TaxLabelsResponse>(
      `/api/tax-labels?fy=${encodeURIComponent(fy)}`,
      reqInit
    );
    if (pan && fy) {
      const [incRes, gRes, hRes, labels] = await Promise.all([
        incPromise,
        apiJson<GainsResponse>(
          `/api/gains?fy=${encodeURIComponent(fy)}&pan_id=${encodeURIComponent(pan)}${bucketQs}`,
          reqInit
        ),
        apiJson<TaxHarvestResponse>(
          `/api/gains/harvest?fy=${encodeURIComponent(fy)}&pan_id=${encodeURIComponent(pan)}${bucketQs}`,
          reqInit
        ),
        labelsPromise,
      ]);
      return { tab: "tax", income: incRes, gains: gRes, harvest: hRes, labels };
    }
    const [incRes, labels] = await Promise.all([incPromise, labelsPromise]);
    return { tab: "tax", income: incRes, gains: null, harvest: null, labels };
  }
  if (targetTab === "inbox") {
    const [impList, jobList, setSum] = await Promise.all([
      apiJson<ImportFileDto[]>("/api/imports", reqInit),
      apiJson<JobRunDto[]>("/api/jobs", reqInit),
      apiJson<SettingsSummaryResponse>("/api/settings/summary", reqInit),
    ]);
    return { tab: "inbox", imports: impList, jobs: jobList, settingsSummary: setSum };
  }
  if (targetTab === "reconcile") {
    const [rec, doubles] = await Promise.all([
      apiJson<ReconcileRowDto[]>(`/api/reconcile${qs ? `?${qs}` : ""}`, reqInit),
      apiJson<PossibleDoubleCountDto[]>(
        `/api/reconcile/possible-double-counts${qs ? `?${qs}` : ""}`,
        reqInit
      ),
    ]);
    return { tab: "reconcile", rows: rec, doubleCounts: doubles };
  }
  if (targetTab === "overlap") {
    const ltRes = await apiJson<LookThroughResponse>(
      `/api/analytics/look-through?${qs}`,
      reqInit
    );
    return { tab: "overlap", data: ltRes };
  }
  const [setSum, pkList, secList, jobList, sessList, recStatus] = await Promise.all([
    apiJson<SettingsSummaryResponse>("/api/settings/summary", reqInit),
    apiJson<PasskeyDto[]>("/api/settings/passkeys", reqInit),
    apiJson<string[]>("/api/settings/secrets", reqInit),
    apiJson<JobRunDto[]>("/api/jobs", reqInit),
    apiJson<SessionDto[]>("/api/settings/sessions", reqInit),
    apiJson<RecoveryKeyStatusDto>("/api/settings/recovery-key", reqInit),
  ]);
  return {
    tab: "settings",
    settingsSummary: setSum,
    passkeys: pkList,
    secretNames: secList,
    jobs: jobList,
    sessions: sessList,
    recoveryKeyStatus: recStatus,
  };
}

export interface UseLedgerDataParams {
  auth: AuthStatusResponse | null;
  tab: NavTab;
  selectedPan: string;
  selectedBucket: string;
  selectedPeriod: string;
  selectedFy: string;
  setSelectedFy: (fy: string) => void;
  setBannerError: (message: string | null) => void;
}

/**
 * All ledger/tab data loading, caching by scope/period/FY and refresh handling.
 * Keeps the fetch signatures and abort/staleness rules that App.tsx used directly.
 */
export function useLedgerData({
  auth,
  tab,
  selectedPan,
  selectedBucket,
  selectedPeriod,
  selectedFy,
  setSelectedFy,
  setBannerError,
}: UseLedgerDataParams) {
  const dataMode: "real" | "sample" = auth?.data_mode === "sample" ? "sample" : "real";
  const [stateDataMode, setStateDataMode] = useState(dataMode);
  const [meta, setMeta] = useState<MetaResponse | null>(null);
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [dataHealth, setDataHealth] = useState<DataHealthResponse | null>(null);
  const [holdings, setHoldings] = useState<HoldingDto[]>([]);
  const [holdingsSummary, setHoldingsSummary] = useState<HoldingsSummaryResponse | null>(null);
  const [lots, setLots] = useState<LotDto[]>([]);
  const [events, setEvents] = useState<RecentEventDto[]>([]);
  const [unmatchedSales, setUnmatchedSales] = useState<UnmatchedSaleDto[]>([]);
  const [gains, setGains] = useState<GainsResponse | null>(null);
  const [harvest, setHarvest] = useState<TaxHarvestResponse | null>(null);
  const [income, setIncome] = useState<IncomeResponse | null>(null);
  const [taxLabels, setTaxLabels] = useState<TaxLabelsResponse | null>(null);
  const [reconcileRows, setReconcileRows] = useState<ReconcileRowDto[]>([]);
  const [doubleCounts, setDoubleCounts] = useState<PossibleDoubleCountDto[]>([]);
  const [lookThrough, setLookThrough] = useState<LookThroughResponse | null>(null);
  const [imports, setImports] = useState<ImportFileDto[]>([]);
  const [jobs, setJobs] = useState<JobRunDto[]>([]);
  const [settingsSummary, setSettingsSummary] = useState<SettingsSummaryResponse | null>(null);
  const [passkeys, setPasskeys] = useState<PasskeyDto[]>([]);
  const [sessions, setSessions] = useState<SessionDto[]>([]);
  const [recoveryKeyStatus, setRecoveryKeyStatus] = useState<RecoveryKeyStatusDto | null>(null);
  const [secretNames, setSecretNames] = useState<string[]>([]);
  const [syncing, setSyncing] = useState(false);
  const [prefetchAllowedByViewport, setPrefetchAllowedByViewport] = useState(() =>
    typeof document === "undefined" || typeof window === "undefined"
      ? true
      : document.visibilityState !== "hidden" && window.innerWidth >= 640
  );
  const [tabLoading, setTabLoading] = useState(false);
  const [tabErrorState, setTabErrorState] = useState<{ key: string; message: string } | null>(null);
  const [dataEpoch, setDataEpoch] = useState(0);
  const [loadedTabs, setLoadedTabs] = useState<Partial<Record<NavTab, boolean>>>({});
  const [loadedScopes, setLoadedScopes] = useState<Partial<Record<NavTab, string>>>({});

  const epochRef = useRef(0);
  const metaEpochRef = useRef(-1);
  const metaRef = useRef<MetaResponse | null>(null);
  const dataModeRef = useRef(dataMode);
  dataModeRef.current = dataMode;
  const ledgerVersionRef = useRef<string | null>(null);
  const cacheRef = useRef<Map<string, CacheEntry>>(new Map());
  const cacheUnitsRef = useRef(0);
  const resetDataRef = useRef<() => void>(() => {});
  const loadGenerationRef = useRef(0);
  const activeControllersRef = useRef<Set<AbortController>>(new Set());
  const prefetchAbortRef = useRef<AbortController | null>(null);
  const idlePrefetchKeyRef = useRef<string | null>(null);
  const hoverPrefetchRef = useRef<Map<string, AbortController>>(new Map());
  const panPrefetchRef = useRef<{
    controller: AbortController;
    cancelRequested: boolean;
    currentKey: string | null;
  } | null>(null);
  const prefetchPausedRef = useRef(false);
  const prefetchInflightRef = useRef<
    Map<string, { promise: Promise<TabPayload>; controller: AbortController; epoch: number; mode: string }>
  >(new Map());
  const liveActiveKeyRef = useRef("");
  const inflightTabPromiseRef = useRef<
    Map<string, { promise: Promise<void>; hasSignal: boolean }>
  >(new Map());
  const requestSeqRef = useRef(0);
  const answeredRequestRef = useRef<Map<string, number>>(new Map());
  const healthPromiseRef = useRef<Map<string, Promise<DataHealthResponse>>>(new Map());
  const healthAbortRef = useRef<AbortController | null>(null);
  const liveHealthKeyRef = useRef("");
  const healthLatestRef = useRef<LatestOnly<DataHealthResponse>>(createLatestOnly(() => {}));
  const activeLoadCountRef = useRef(0);
  const activeTabRef = useRef(tab);
  activeTabRef.current = tab;

  const cacheGet = useCallback((key: string): CacheEntry | undefined => {
    const entry = cacheRef.current.get(key);
    if (!entry) return undefined;
    // Refresh recency for the LRU.
    cacheRef.current.delete(key);
    cacheRef.current.set(key, entry);
    return entry;
  }, []);

  const cacheStore = useCallback((key: string, payload: TabPayload, epoch: number) => {
    const units = estimateUnits(payload);
    const existing = cacheRef.current.get(key);
    if (existing) {
      cacheUnitsRef.current -= existing.units;
      cacheRef.current.delete(key);
    }
    if (units > MAX_CACHE_UNITS) {
      // One very large payload must not evict every useful cached scope, and an older entry
      // for the same scope must not keep overriding the freshly applied state.
      return;
    }
    // Keep the active scope fresh in LRU order so background prefetch cannot evict it first.
    const activeKey = liveActiveKeyRef.current;
    if (activeKey && cacheRef.current.has(activeKey)) {
      const activeEntry = cacheRef.current.get(activeKey)!;
      cacheRef.current.delete(activeKey);
      cacheRef.current.set(activeKey, activeEntry);
    }
    cacheRef.current.set(key, { payload, epoch, units });
    cacheUnitsRef.current += units;
    while (
      cacheRef.current.size > 0 &&
      (cacheRef.current.size > MAX_CACHE_ENTRIES || cacheUnitsRef.current > MAX_CACHE_UNITS)
    ) {
      const oldestKey = cacheRef.current.keys().next().value as string | undefined;
      if (oldestKey === undefined) break;
      const oldest = cacheRef.current.get(oldestKey);
      cacheRef.current.delete(oldestKey);
      if (oldest) cacheUnitsRef.current -= oldest.units;
    }
  }, []);

  const applyPayload = useCallback(
    (targetTab: NavTab, payload: TabPayload, scope: string) => {
      switch (payload.tab) {
        case "overview":
          setOverview(payload.data);
          break;
        case "holdings":
          setHoldings(payload.holdings);
          setLots(payload.lots);
          setEvents(payload.events);
          setUnmatchedSales(payload.unmatchedSales);
          setHoldingsSummary(payload.summary);
          break;
        case "health":
          setDataHealth(payload.data);
          break;
        case "tax":
          setIncome(payload.income);
          setGains(payload.gains);
          setHarvest(payload.harvest);
          setTaxLabels(payload.labels);
          break;
        case "reconcile":
          setReconcileRows(payload.rows);
          setDoubleCounts(payload.doubleCounts);
          break;
        case "overlap":
          setLookThrough(payload.data);
          break;
        case "inbox":
          setImports(payload.imports);
          setJobs(payload.jobs);
          setSettingsSummary(payload.settingsSummary);
          break;
        case "settings":
          setSettingsSummary(payload.settingsSummary);
          setPasskeys(payload.passkeys);
          setSecretNames(payload.secretNames);
          setJobs(payload.jobs);
          setSessions(payload.sessions);
          setRecoveryKeyStatus(payload.recoveryKeyStatus);
          break;
      }
      setLoadedScopes((prev) => (prev[targetTab] === scope ? prev : { ...prev, [targetTab]: scope }));
      setLoadedTabs((prev) => (prev[targetTab] ? prev : { ...prev, [targetTab]: true }));
    },
    []
  );

  const scopeQs = useCallback(
    () => buildScopeQs(selectedPan, selectedBucket),
    [selectedPan, selectedBucket]
  );

  // The scope/epoch this render is showing; a response for any other key is stale even if the
  // next effect has not started its request yet.
  liveHealthKeyRef.current = `${dataMode}|${dataEpoch}|${scopeQs()}`;
  const liveScopeRef = useRef(scopeQs());
  liveScopeRef.current = scopeQs();
  const liveContextRef = useRef({
    qs: scopeQs(),
    period: selectedPeriod,
    fy: selectedFy,
  });
  liveContextRef.current = { qs: scopeQs(), period: selectedPeriod, fy: selectedFy };

  // One shared fetch per epoch/scope for the nav count and the Data Health page, so a fix that
  // calls refreshData() updates both without a manual reload. Only the newest request may update
  // the page and badge; older in-flight ones are aborted and their late answers are ignored.
  const loadHealth = useCallback(
    async (epoch: number): Promise<DataHealthResponse> => {
      const qs = scopeQs();
      const key = ledgerCacheKey(dataMode, "health", qs, "", "");
      const cached = cacheGet(key);
      if (cached && cached.payload.tab === "health") {
        applyPayload("health", cached.payload, qs);
        if (cached.epoch === epoch) return cached.payload.data;
      }
      const promiseKey = `${key}|${epoch}`;
      let p = healthPromiseRef.current.get(promiseKey);
      if (!p) {
        healthAbortRef.current?.abort();
        healthPromiseRef.current.clear();
        const controller = new AbortController();
        healthAbortRef.current = controller;
        const accepted = healthLatestRef.current.accept(
          apiJson<DataHealthResponse>(`/api/data-health${qs ? `?${qs}` : ""}`, {
            signal: controller.signal,
          })
        );
        p = accepted
          .then((data) => {
            if (data === null || `${dataMode}|${epoch}|${qs}` !== liveHealthKeyRef.current) {
              const err = new Error("Aborted");
              err.name = "AbortError";
              throw err;
            }
            const payload: TabPayload = { tab: "health", data };
            cacheStore(key, payload, epoch);
            applyPayload("health", payload, qs);
            return data;
          })
          .finally(() => {
            healthPromiseRef.current.delete(promiseKey);
            if (healthAbortRef.current === controller) healthAbortRef.current = null;
          });
        healthPromiseRef.current.set(promiseKey, p);
      }
      return p;
    },
    [scopeQs, dataMode, cacheGet, cacheStore, applyPayload]
  );

  useEffect(() => {
    if (stateDataMode === dataMode) return;
    setStateDataMode(dataMode);
    // Real and sample data must never share metadata, loaded flags or displayed figures.
    resetDataRef.current();
  }, [dataMode, stateDataMode]);

  useEffect(() => {
    if (stateDataMode !== dataMode) return;
    if (!auth?.authenticated || auth.scope !== "full") return;
    void loadHealth(dataEpoch).catch(() => {
      // The page shows an inline error when Data Health is the active tab.
    });
  }, [auth, dataEpoch, loadHealth, stateDataMode, dataMode]);

  useEffect(() => {
    if (auth && (!auth.authenticated || auth.scope !== "full")) {
      healthLatestRef.current.cancel();
      healthAbortRef.current?.abort();
      healthAbortRef.current = null;
      healthPromiseRef.current.clear();
      resetDataRef.current();
    }
  }, [auth]);

  useEffect(() => {
    prefetchPausedRef.current = false;
  }, [auth]);

  const fetchForTab = useCallback(
    async (targetTab: NavTab, epoch: number, signal?: AbortSignal) => {
      if (!auth?.authenticated || auth.scope !== "full") return;
      if (stateDataMode !== dataMode) return;
      const qs = scopeQs();
      const scope = tabScope(targetTab, qs);
      const knownFy = selectedFy || metaRef.current?.current_fy || "";
      const provisionalFy = knownFy || currentFyIst();
      // Tax needs the server's FY from /api/meta before its cache key is trustworthy.
      let key =
        targetTab === "tax" && !knownFy
          ? ""
          : ledgerCacheKey(dataMode, targetTab, qs, selectedPeriod, provisionalFy);

      const cached = key ? cacheGet(key) : undefined;
      const cachedFresh = Boolean(cached && cached.epoch === epoch);
      if (cached) {
        applyPayload(targetTab, cached.payload, scope);
        if (cachedFresh && metaRef.current && metaEpochRef.current === epoch) {
          if (targetTab === activeTabRef.current) setTabErrorState(null);
          return;
        }
      }

      const pendingPrefetch = key ? prefetchInflightRef.current.get(key) : undefined;
      let joinedPrefetch =
        pendingPrefetch && pendingPrefetch.epoch === epoch && pendingPrefetch.mode === dataMode
          ? pendingPrefetch
          : undefined;

      const provisionalSig = `${dataMode}|${targetTab}|${qs}|${selectedPeriod}|${provisionalFy}|${epoch}`;
      const existing = inflightTabPromiseRef.current.get(provisionalSig);
      // A refresh and the data effect can ask for the same page together; wait for the request
      // already running. A new effect with an abort signal still starts when the old request had
      // one, because that older effect was aborted.
      if (existing && (!signal || !existing.hasSignal)) {
        await existing.promise;
        return;
      }

      const entry: { promise: Promise<void>; hasSignal: boolean } = {
        promise: Promise.resolve(),
        hasSignal: Boolean(signal),
      };
      const run = async () => {
        const runGeneration = loadGenerationRef.current;
        const runPeriod = selectedPeriod;
        let effectiveRunFy = selectedFy;
        const stillCurrent = () => {
          const live = liveContextRef.current;
          const scoped = targetTab !== "inbox" && targetTab !== "settings";
          if (scoped && qs !== live.qs) return false;
          if (targetTab === "overview" && runPeriod !== live.period) return false;
          if (targetTab === "tax" && live.fy && live.fy !== effectiveRunFy) return false;
          return true;
        };
        const requestId = ++requestSeqRef.current;
        let requestKey = key || provisionalSig;
        const canApply = () => {
          if (epoch !== epochRef.current || dataMode !== dataModeRef.current) return false;
          if (runGeneration !== loadGenerationRef.current) return false;
          if (!stillCurrent()) return false;
          const answered = answeredRequestRef.current.get(requestKey) ?? 0;
          return requestId >= answered;
        };
        const markAnswered = () => {
          const answered = answeredRequestRef.current.get(requestKey) ?? 0;
          if (requestId > answered) answeredRequestRef.current.set(requestKey, requestId);
        };
        const controller = new AbortController();
        const abortFromCaller = () => controller.abort();
        if (signal) {
          if (signal.aborted) controller.abort();
          else signal.addEventListener("abort", abortFromCaller, { once: true });
        }
        activeControllersRef.current.add(controller);
        if (controller.signal.aborted) {
          activeControllersRef.current.delete(controller);
          signal?.removeEventListener("abort", abortFromCaller);
          return;
        }
        setBannerError(null);
        if (targetTab === activeTabRef.current) setTabErrorState(null);
        activeLoadCountRef.current += 1;
        setTabLoading(true);
        const reqInit: RequestInit = { signal: controller.signal };
        let detachJoinedAbort: (() => void) | null = null;
        try {
          let m = metaRef.current;
          if (!m || metaEpochRef.current !== epoch) {
            m = await apiJson<MetaResponse>("/api/meta", reqInit);
            if (signal?.aborted || !canApply()) return;
            metaRef.current = m;
            metaEpochRef.current = epoch;
            if (m.ledger_version) ledgerVersionRef.current = m.ledger_version;
            setMeta(m);
          }

          const fyToUse = selectedFy || m.current_fy || currentFyIst();
          effectiveRunFy = fyToUse;
          if (!selectedFy) setSelectedFy(fyToUse);

          if (targetTab === "tax") {
            const finalKey = ledgerCacheKey(dataMode, targetTab, qs, selectedPeriod, fyToUse);
            if (finalKey !== key) {
              key = finalKey;
              requestKey = finalKey;
              const cachedTax = cacheGet(finalKey);
              if (cachedTax) {
                applyPayload("tax", cachedTax.payload, scope);
                if (cachedTax.epoch === epoch) {
                  markAnswered();
                  if (targetTab === activeTabRef.current) setTabErrorState(null);
                  return;
                }
              }
              const pending = prefetchInflightRef.current.get(finalKey);
              joinedPrefetch =
                pending && pending.epoch === epoch && pending.mode === dataMode
                  ? pending
                  : undefined;
            }
          }

          if (cachedFresh) {
            const fresh = key ? cacheRef.current.get(key) : undefined;
            if (fresh && fresh.epoch === epoch) {
              applyPayload(targetTab, fresh.payload, scope);
              markAnswered();
              if (targetTab === activeTabRef.current) setTabErrorState(null);
              return;
            }
          }

          if (targetTab === "health") {
            await loadHealth(epoch);
            if (signal?.aborted || !canApply()) return;
            markAnswered();
            if (targetTab === activeTabRef.current) setTabErrorState(null);
            return;
          }

          let payload: TabPayload | null = null;
          if (joinedPrefetch) {
            const joinedController = joinedPrefetch.controller;
            const abortJoined = () => joinedController.abort();
            if (controller.signal.aborted) joinedController.abort();
            else controller.signal.addEventListener("abort", abortJoined, { once: true });
            detachJoinedAbort = () => controller.signal.removeEventListener("abort", abortJoined);
            try {
              payload = await joinedPrefetch.promise;
              if (signal?.aborted || !canApply()) return;
            } catch (err) {
              if (signal?.aborted || !canApply()) return;
              if (epoch !== epochRef.current || dataMode !== dataModeRef.current) return;
              if ((err as { name?: string } | null)?.name === "AbortError") {
                payload = null;
              } else {
                throw err;
              }
            }
          }
          if (!payload) {
            payload = await fetchTabPayload(
              targetTab,
              { pan: selectedPan, bucket: selectedBucket, period: selectedPeriod, fy: fyToUse, qs },
              reqInit
            );
            if (signal?.aborted || !canApply()) return;
          }
          cacheStore(key, payload, epoch);
          applyPayload(targetTab, payload, scope);

          markAnswered();
          if (targetTab === activeTabRef.current) setTabErrorState(null);
        } catch (err) {
          controller.abort();
          if ((err as { name?: string })?.name === "AbortError") return;
          if (!canApply()) return;
          markAnswered();
          const message =
            err instanceof Error ? err.message : "Chavanni can't be reached.";
          // A background refresh for another tab must not put its error over the open page.
          if (targetTab === activeTabRef.current) {
            const errorKey = `${targetTab}|${qs}|${selectedPeriod}|${
              selectedFy || metaRef.current?.current_fy || currentFyIst()
            }`;
            setTabErrorState({ key: errorKey, message });
          }
        } finally {
          detachJoinedAbort?.();
          signal?.removeEventListener("abort", abortFromCaller);
          activeControllersRef.current.delete(controller);
          if (inflightTabPromiseRef.current.get(provisionalSig) === entry) {
            inflightTabPromiseRef.current.delete(provisionalSig);
          }
          if (runGeneration === loadGenerationRef.current) {
            activeLoadCountRef.current = Math.max(0, activeLoadCountRef.current - 1);
            setTabLoading(activeLoadCountRef.current > 0);
          }
        }
      };

      const p = run();
      entry.promise = p;
      inflightTabPromiseRef.current.set(provisionalSig, entry);
      await p;
    },
    [
      auth,
      dataMode,
      stateDataMode,
      scopeQs,
      selectedPeriod,
      selectedPan,
      selectedBucket,
      selectedFy,
      setSelectedFy,
      setBannerError,
      loadHealth,
      cacheGet,
      cacheStore,
      applyPayload,
    ]
  );

  const backgroundPrefetchAllowed = useCallback(() => {
    if (!auth?.authenticated || auth.scope !== "full") return false;
    if (stateDataMode !== dataMode) return false;
    if (!prefetchAllowedByViewport) return false;
    if (prefetchPausedRef.current) return false;
    if (typeof navigator !== "undefined") {
      const connection = (
        navigator as Navigator & {
          connection?: { saveData?: boolean; effectiveType?: string };
        }
      ).connection;
      if (
        connection?.saveData ||
        connection?.effectiveType === "slow-2g" ||
        connection?.effectiveType === "2g"
      ) {
        return false;
      }
    }
    return true;
  }, [auth, stateDataMode, dataMode, prefetchAllowedByViewport]);

  const cancelBucketPrefetch = useCallback(
    (bucketId: string) => {
      if (!isBackgroundPrefetchTab(tab)) return;
      const qs = buildScopeQs(selectedPan, bucketId);
      const fy = selectedFy || metaRef.current?.current_fy || currentFyIst();
      const key = ledgerCacheKey(dataMode, tab, qs, selectedPeriod, fy);
      if (key === liveActiveKeyRef.current) return;
      const controller = hoverPrefetchRef.current.get(key);
      if (!controller) return;
      controller.abort();
      hoverPrefetchRef.current.delete(key);
      activeControllersRef.current.delete(controller);
      const entry = prefetchInflightRef.current.get(key);
      if (entry && entry.controller === controller) prefetchInflightRef.current.delete(key);
    },
    [tab, selectedPan, selectedPeriod, selectedFy, dataMode]
  );

  const prefetchBucket = useCallback(
    (bucketId: string) => {
      if (!isBackgroundPrefetchTab(tab)) return;
      if (bucketId === selectedBucket || !backgroundPrefetchAllowed()) return;
      const qs = buildScopeQs(selectedPan, bucketId);
      const fy = selectedFy || metaRef.current?.current_fy || currentFyIst();
      const key = ledgerCacheKey(dataMode, tab, qs, selectedPeriod, fy);
      const cached = cacheRef.current.get(key);
      if (cached && cached.epoch === epochRef.current) return;
      if (prefetchInflightRef.current.has(key) || hoverPrefetchRef.current.has(key)) return;

      const controller = new AbortController();
      const startEpoch = epochRef.current;
      const startGeneration = loadGenerationRef.current;
      const startMode = dataMode;
      hoverPrefetchRef.current.set(key, controller);
      activeControllersRef.current.add(controller);
      const promise = fetchTabPayload(
        tab,
        { pan: selectedPan, bucket: bucketId, period: selectedPeriod, fy, qs },
        { signal: controller.signal }
      );
      prefetchInflightRef.current.set(key, {
        promise,
        controller,
        epoch: startEpoch,
        mode: startMode,
      });
      void promise
        .then((payload) => {
          if (controller.signal.aborted) return;
          if (
            epochRef.current !== startEpoch ||
            dataModeRef.current !== startMode ||
            loadGenerationRef.current !== startGeneration
          ) {
            return;
          }
          cacheStore(key, payload, startEpoch);
        })
        .catch((err) => {
          controller.abort();
          if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
            prefetchPausedRef.current = true;
          }
        })
        .finally(() => {
          const entry = prefetchInflightRef.current.get(key);
          if (entry && entry.promise === promise) prefetchInflightRef.current.delete(key);
          if (hoverPrefetchRef.current.get(key) === controller) {
            hoverPrefetchRef.current.delete(key);
          }
          activeControllersRef.current.delete(controller);
        });
    },
    [
      tab,
      selectedPan,
      selectedBucket,
      selectedPeriod,
      selectedFy,
      dataMode,
      backgroundPrefetchAllowed,
      cacheStore,
    ]
  );

  const cancelPanPrefetch = useCallback(() => {
    const batch = panPrefetchRef.current;
    if (!batch) return;
    batch.cancelRequested = true;
    // If the user picked the PAN that is currently loading, let it finish for the active loader
    // to join; only stop the rest of the batch.
    if (batch.currentKey && batch.currentKey === liveActiveKeyRef.current) {
      panPrefetchRef.current = null;
      return;
    }
    if (batch.currentKey) {
      const entry = prefetchInflightRef.current.get(batch.currentKey);
      if (entry && entry.controller === batch.controller) {
        prefetchInflightRef.current.delete(batch.currentKey);
      }
    }
    batch.controller.abort();
    panPrefetchRef.current = null;
    activeControllersRef.current.delete(batch.controller);
  }, []);

  const prefetchPanChoices = useCallback(() => {
    if (!isBackgroundPrefetchTab(tab) || !backgroundPrefetchAllowed()) return;
    const m = metaRef.current;
    if (!m) return;
    const targets = ["", ...m.pans.map((p) => p.pan_id)]
      .filter((panId) => panId !== selectedPan)
      .slice(0, 2);
    if (targets.length === 0) return;
    if (panPrefetchRef.current) return;
    const controller = new AbortController();
    const batch = { controller, cancelRequested: false, currentKey: null as string | null };
    panPrefetchRef.current = batch;
    activeControllersRef.current.add(controller);
    const startEpoch = epochRef.current;
    const startGeneration = loadGenerationRef.current;
    const startMode = dataMode;
    const run = async () => {
      for (const targetPan of targets) {
        if (
          controller.signal.aborted ||
          prefetchPausedRef.current ||
          batch.cancelRequested
        ) {
          break;
        }
        const qs = buildScopeQs(targetPan, selectedBucket);
        const fy = selectedFy || metaRef.current?.current_fy || currentFyIst();
        const key = ledgerCacheKey(dataMode, tab, qs, selectedPeriod, fy);
        const cached = cacheRef.current.get(key);
        if (cached && cached.epoch === startEpoch) continue;
        if (prefetchInflightRef.current.has(key)) continue;
        batch.currentKey = key;
        const promise = fetchTabPayload(
          tab,
          { pan: targetPan, bucket: selectedBucket, period: selectedPeriod, fy, qs },
          { signal: controller.signal }
        );
        prefetchInflightRef.current.set(key, {
          promise,
          controller,
          epoch: startEpoch,
          mode: startMode,
        });
        try {
          const payload = await promise;
          if (controller.signal.aborted) break;
          if (
            epochRef.current !== startEpoch ||
            dataModeRef.current !== startMode ||
            loadGenerationRef.current !== startGeneration
          ) {
            break;
          }
          cacheStore(key, payload, startEpoch);
        } catch (err) {
          controller.abort();
          if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
            prefetchPausedRef.current = true;
          }
          break;
        } finally {
          const entry = prefetchInflightRef.current.get(key);
          if (entry && entry.promise === promise) prefetchInflightRef.current.delete(key);
          if (batch.currentKey === key) batch.currentKey = null;
        }
      }
    };
    void run().finally(() => {
      activeControllersRef.current.delete(controller);
      if (panPrefetchRef.current === batch) panPrefetchRef.current = null;
    });
  }, [
    tab,
    selectedPan,
    selectedBucket,
    selectedPeriod,
    selectedFy,
    dataMode,
    backgroundPrefetchAllowed,
    cacheStore,
  ]);

  // Cancel intent prefetches when auth, data set, epoch or the active tab changes.
  useEffect(() => {
    return () => {
      cancelPanPrefetch();
      for (const [key, controller] of hoverPrefetchRef.current) {
        if (key === liveActiveKeyRef.current) continue;
        controller.abort();
        activeControllersRef.current.delete(controller);
        const entry = prefetchInflightRef.current.get(key);
        if (entry && entry.controller === controller) prefetchInflightRef.current.delete(key);
      }
      for (const key of Array.from(hoverPrefetchRef.current.keys())) {
        if (key !== liveActiveKeyRef.current) hoverPrefetchRef.current.delete(key);
      }
    };
  }, [
    auth,
    dataMode,
    dataEpoch,
    tab,
    selectedPan,
    selectedBucket,
    selectedPeriod,
    selectedFy,
    cancelPanPrefetch,
  ]);

  useEffect(() => {
    return () => cancelPanPrefetch();
  }, [selectedPan, selectedBucket, selectedPeriod, selectedFy, cancelPanPrefetch]);

  useEffect(() => {
    const onContextChange = () => {
      const allowed =
        document.visibilityState !== "hidden" && window.innerWidth >= 640;
      setPrefetchAllowedByViewport((prev) => (prev === allowed ? prev : allowed));
      if (!allowed) {
        if (!idlePrefetchKeyRef.current || idlePrefetchKeyRef.current !== liveActiveKeyRef.current) {
          const controller = prefetchAbortRef.current;
          if (controller) {
            const key = idlePrefetchKeyRef.current;
            if (key) {
              const entry = prefetchInflightRef.current.get(key);
              if (entry && entry.controller === controller) prefetchInflightRef.current.delete(key);
            }
            controller.abort();
          }
        }
        cancelPanPrefetch();
        for (const [key, controller] of hoverPrefetchRef.current) {
          if (key === liveActiveKeyRef.current) continue;
          controller.abort();
          activeControllersRef.current.delete(controller);
          const entry = prefetchInflightRef.current.get(key);
          if (entry && entry.controller === controller) prefetchInflightRef.current.delete(key);
          hoverPrefetchRef.current.delete(key);
        }
      }
    };
    document.addEventListener("visibilitychange", onContextChange);
    window.addEventListener("resize", onContextChange);
    return () => {
      document.removeEventListener("visibilitychange", onContextChange);
      window.removeEventListener("resize", onContextChange);
    };
  }, [cancelPanPrefetch]);

  const refreshData = useCallback(async () => {
    const nextEpoch = epochRef.current + 1;
    epochRef.current = nextEpoch;
    setDataEpoch(nextEpoch);
    await fetchForTab(tab, nextEpoch);
    // A local write changed the server ledger too; remember its new token so the next poll does
    // not trigger a duplicate revalidation of the page we just refreshed.
    void apiJson<{ data_mode: string; ledger_version?: string }>("/api/data-mode")
      .then((res) => {
        if (res.ledger_version) ledgerVersionRef.current = res.ledger_version;
      })
      .catch(() => {
        // The next poll will catch up; a failed version refresh must not affect the page.
      });
  }, [fetchForTab, tab]);

  const refreshAfterWrite = useCallback(async () => {
    await refreshData();
    void fetchForTab("overview", epochRef.current);
  }, [refreshData, fetchForTab]);

  const noteLedgerVersion = useCallback(
    (version: string | null | undefined) => {
      if (!version) return;
      if (ledgerVersionRef.current === null) {
        ledgerVersionRef.current = version;
        return;
      }
      if (ledgerVersionRef.current === version) return;
      ledgerVersionRef.current = version;
      // Another tab or a scheduled job changed the ledger: mark every cached scope stale
      // and revalidate the open page (and the overview badge data).
      void refreshAfterWrite();
    },
    [refreshAfterWrite]
  );

  useEffect(() => {
    if (stateDataMode !== dataMode) return;
    const ac = new AbortController();
    void fetchForTab(tab, dataEpoch, ac.signal);
    return () => ac.abort();
  }, [fetchForTab, tab, dataEpoch, stateDataMode, dataMode]);

  const handleSyncAll = useCallback(async () => {
    setSyncing(true);
    setBannerError(null);
    try {
      const res = await apiJson<{ summary?: { sync_benchmark?: { error?: string } } }>(
        "/api/jobs/sync-all/run",
        { method: "POST" }
      );
      await refreshData();
      if (res?.summary?.sync_benchmark?.error) {
        setBannerError(
          `AMFI & NSE synced, but Nifty 50 benchmark failed: ${res.summary.sync_benchmark.error}`
        );
      }
    } catch (e) {
      setBannerError(e instanceof Error ? e.message : "Sync failed");
    } finally {
      setSyncing(false);
    }
  }, [refreshData, setBannerError]);

  const hasPan = useCallback(
    (panId: string) => !!metaRef.current?.pans.some((p) => p.pan_id === panId),
    []
  );

  const resetData = useCallback(() => {
    const nextEpoch = epochRef.current + 1;
    epochRef.current = nextEpoch;
    loadGenerationRef.current += 1;
    activeControllersRef.current.forEach((controller) => controller.abort());
    activeControllersRef.current.clear();
    metaEpochRef.current = -1;
    metaRef.current = null;
    ledgerVersionRef.current = null;
    cacheRef.current.clear();
    cacheUnitsRef.current = 0;
    prefetchAbortRef.current = null;
    idlePrefetchKeyRef.current = null;
    hoverPrefetchRef.current.clear();
    panPrefetchRef.current = null;
    prefetchInflightRef.current.clear();
    inflightTabPromiseRef.current.clear();
    answeredRequestRef.current.clear();
    activeLoadCountRef.current = 0;
    healthLatestRef.current.cancel();
    healthAbortRef.current?.abort();
    healthAbortRef.current = null;
    healthPromiseRef.current.clear();
    setDataEpoch(nextEpoch);
    setLoadedTabs({});
    setLoadedScopes({});
    setTabLoading(false);
    setTabErrorState(null);
    setSyncing(false);
    setMeta(null);
    setOverview(null);
    setDataHealth(null);
    setHoldings([]);
    setHoldingsSummary(null);
    setLots([]);
    setEvents([]);
    setUnmatchedSales([]);
    setGains(null);
    setHarvest(null);
    setIncome(null);
    setTaxLabels(null);
    setReconcileRows([]);
    setDoubleCounts([]);
    setLookThrough(null);
    setImports([]);
    setJobs([]);
    setSettingsSummary(null);
    setPasskeys([]);
    setSessions([]);
    setRecoveryKeyStatus(null);
    setSecretNames([]);
  }, []);
  resetDataRef.current = resetData;

  const currentQscope = scopeQs();
  const effectiveFy = selectedFy || meta?.current_fy || currentFyIst();
  const modeChanged = stateDataMode !== dataMode;
  const currentKey = ledgerCacheKey(dataMode, tab, currentQscope, selectedPeriod, effectiveFy);
  const activeEntry = modeChanged ? undefined : cacheRef.current.get(currentKey);
  const activePayload = activeEntry?.payload;
  const loadedScope = modeChanged
    ? null
    : activePayload
    ? tab === "inbox" || tab === "settings"
      ? ""
      : currentQscope
    : loadedScopes[tab] !== undefined
    ? loadedScopes[tab]!
    : null;
  // When the person or scope changed, old figures must never stand under the new scope.
  // Period/FY changes keep the page (marked as earlier choice if that load fails) so controls
  // such as the Tax year and person pickers stay usable while the new answer loads.
  const scopedTab = tab !== "inbox" && tab !== "settings";
  const effectiveLoadedTabs = modeChanged
    ? {}
    : activePayload && !loadedTabs[tab]
    ? { ...loadedTabs, [tab]: true }
    : loadedTabs;
  const tabDataStaleForChoice =
    scopedTab &&
    effectiveLoadedTabs[tab] === true &&
    loadedScope !== null &&
    loadedScope !== currentQscope;
  const currentErrorKey = `${tab}|${currentQscope}|${selectedPeriod}|${effectiveFy}`;
  const tabError =
    modeChanged
      ? null
      : tabErrorState && tabErrorState.key === currentErrorKey
      ? tabErrorState.message
      : null;
  liveActiveKeyRef.current = currentKey;
  const canPrefetch =
    !modeChanged &&
    isIdlePrefetchTab(tab) &&
    backgroundPrefetchAllowed() &&
    effectiveLoadedTabs[tab] === true &&
    !tabDataStaleForChoice &&
    !tabLoading;

  useEffect(() => {
    if (!canPrefetch) return;
    if (typeof window !== "undefined" && window.innerWidth < 640) return;
    const isHidden = () => typeof document !== "undefined" && document.visibilityState === "hidden";
    if (isHidden()) return;

    const targetTab = tab as Exclude<NavTab, "health">;
    const startEpoch = dataEpoch;
    const startMode = dataMode;
    if (
      prefetchAbortRef.current &&
      idlePrefetchKeyRef.current &&
      idlePrefetchKeyRef.current === liveActiveKeyRef.current
    ) {
      return;
    }
    const controller = new AbortController();
    prefetchAbortRef.current?.abort();
    prefetchAbortRef.current = controller;
    idlePrefetchKeyRef.current = null;
    activeControllersRef.current.add(controller);
    let cancelled = false;
    let currentKey: string | null = null;
    let idleId: number | null = null;
    let timeoutId: number | null = null;
    let yieldIdleId: number | null = null;
    let yieldTimeoutId: number | null = null;
    let yieldResolve: (() => void) | null = null;
    const cancelYield = () => {
      if (yieldIdleId !== null) {
        (
          window as Window & { cancelIdleCallback?: (id: number) => void }
        ).cancelIdleCallback?.(yieldIdleId);
        yieldIdleId = null;
      }
      if (yieldTimeoutId !== null) {
        window.clearTimeout(yieldTimeoutId);
        yieldTimeoutId = null;
      }
      const resolve = yieldResolve;
      yieldResolve = null;
      resolve?.();
    };

    const run = async () => {
      if (cancelled || controller.signal.aborted || prefetchPausedRef.current) return;
      if (isHidden()) return;
      let firstBucket = true;
      const yieldToIdle = () =>
        new Promise<void>((resolve) => {
          yieldResolve = resolve;
          const done = () => {
            yieldIdleId = null;
            yieldTimeoutId = null;
            yieldResolve = null;
            resolve();
          };
          const idleFn = (
            window as Window & {
              requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
            }
          ).requestIdleCallback;
          if (typeof idleFn === "function") yieldIdleId = idleFn(done, { timeout: 1000 });
          else yieldTimeoutId = window.setTimeout(done, 100);
        });
      for (const b of ASSET_BUCKETS) {
        if (!PREFETCH_BUCKETS.has(b.id)) continue;
        if (b.id === selectedBucket) continue;
        if (cancelled || controller.signal.aborted || prefetchPausedRef.current) break;
        if (isHidden()) break;
        if (!firstBucket) {
          await yieldToIdle();
          if (cancelled || controller.signal.aborted || prefetchPausedRef.current) break;
          if (isHidden()) break;
        }
        firstBucket = false;
        const qs = buildScopeQs(selectedPan, b.id);
        const key = ledgerCacheKey(dataMode, targetTab, qs, selectedPeriod, effectiveFy);
        const cached = cacheRef.current.get(key);
        if (cached && cached.epoch === startEpoch) continue;
        if (prefetchInflightRef.current.has(key)) continue;
        currentKey = key;
        idlePrefetchKeyRef.current = key;
        const promise = fetchTabPayload(
          targetTab,
          { pan: selectedPan, bucket: b.id, period: selectedPeriod, fy: effectiveFy, qs },
          { signal: controller.signal }
        );
        prefetchInflightRef.current.set(key, {
          promise,
          controller,
          epoch: startEpoch,
          mode: startMode,
        });
        try {
          const payload = await promise;
          if (cancelled || controller.signal.aborted) break;
          if (epochRef.current !== startEpoch || dataModeRef.current !== startMode) break;
          cacheStore(key, payload, startEpoch);
        } catch (err) {
          controller.abort();
          if ((err as { name?: string } | null)?.name === "AbortError") break;
          if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
            prefetchPausedRef.current = true;
            break;
          }
          break;
        } finally {
          const entry = prefetchInflightRef.current.get(key);
          if (entry && entry.promise === promise) prefetchInflightRef.current.delete(key);
          if (idlePrefetchKeyRef.current === key) idlePrefetchKeyRef.current = null;
          currentKey = null;
        }
      }
    };

    const runAndCleanup = () => {
      void run().finally(() => {
        activeControllersRef.current.delete(controller);
        if (prefetchAbortRef.current === controller) {
          prefetchAbortRef.current = null;
          idlePrefetchKeyRef.current = null;
        }
      });
    };
    const idle = (
      window as Window & {
        requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
      }
    ).requestIdleCallback;
    if (typeof idle === "function") {
      idleId = idle(runAndCleanup, { timeout: 1500 });
    } else {
      timeoutId = window.setTimeout(runAndCleanup, 200);
    }

    return () => {
      cancelled = true;
      cancelYield();
      // If the user just chose the bucket we are already fetching, let that request finish so
      // the active loader can join it instead of issuing a duplicate.
      if (!currentKey || currentKey !== liveActiveKeyRef.current) {
        if (currentKey) {
          const entry = prefetchInflightRef.current.get(currentKey);
          if (entry && entry.controller === controller) {
            prefetchInflightRef.current.delete(currentKey);
          }
        }
        controller.abort();
        activeControllersRef.current.delete(controller);
        if (prefetchAbortRef.current === controller) prefetchAbortRef.current = null;
        if (idlePrefetchKeyRef.current === currentKey) idlePrefetchKeyRef.current = null;
      }
      if (idleId !== null) {
        (
          window as Window & { cancelIdleCallback?: (id: number) => void }
        ).cancelIdleCallback?.(idleId);
      }
      if (timeoutId !== null) window.clearTimeout(timeoutId);
    };
  }, [
    canPrefetch,
    tab,
    selectedPan,
    selectedBucket,
    selectedPeriod,
    effectiveFy,
    dataMode,
    dataEpoch,
    auth,
    cacheStore,
    backgroundPrefetchAllowed,
  ]);

  const healthKey = ledgerCacheKey(dataMode, "health", currentQscope, "", "");
  const healthEntry = cacheRef.current.get(healthKey);
  const shownHealth = modeChanged
    ? null
    : healthEntry?.payload.tab === "health"
    ? healthEntry.payload.data
    : tab === "health" || loadedScopes.health === currentQscope
    ? dataHealth
    : null;
  let shownOverview = overview;
  let shownHoldings = holdings;
  let shownLots = lots;
  let shownEvents = events;
  let shownUnmatchedSales = unmatchedSales;
  let shownHoldingsSummary = holdingsSummary;
  let shownGains = gains;
  let shownHarvest = harvest;
  let shownIncome = income;
  let shownTaxLabels = taxLabels;
  let shownReconcileRows = reconcileRows;
  let shownDoubleCounts = doubleCounts;
  let shownLookThrough = lookThrough;
  let shownImports = imports;
  let shownJobs = jobs;
  let shownSettingsSummary = settingsSummary;
  let shownPasskeys = passkeys;
  let shownSessions = sessions;
  let shownRecoveryKeyStatus = recoveryKeyStatus;
  let shownSecretNames = secretNames;
  if (activePayload) {
    switch (activePayload.tab) {
      case "overview":
        shownOverview = activePayload.data;
        break;
      case "holdings":
        shownHoldings = activePayload.holdings;
        shownLots = activePayload.lots;
        shownEvents = activePayload.events;
        shownUnmatchedSales = activePayload.unmatchedSales;
        shownHoldingsSummary = activePayload.summary;
        break;
      case "health":
        break;
      case "tax":
        shownIncome = activePayload.income;
        shownGains = activePayload.gains;
        shownHarvest = activePayload.harvest;
        shownTaxLabels = activePayload.labels;
        break;
      case "reconcile":
        shownReconcileRows = activePayload.rows;
        shownDoubleCounts = activePayload.doubleCounts;
        break;
      case "overlap":
        shownLookThrough = activePayload.data;
        break;
      case "inbox":
        shownImports = activePayload.imports;
        shownJobs = activePayload.jobs;
        shownSettingsSummary = activePayload.settingsSummary;
        break;
      case "settings":
        shownSettingsSummary = activePayload.settingsSummary;
        shownPasskeys = activePayload.passkeys;
        shownSecretNames = activePayload.secretNames;
        shownJobs = activePayload.jobs;
        shownSessions = activePayload.sessions;
        shownRecoveryKeyStatus = activePayload.recoveryKeyStatus;
        break;
    }
  }

  if (modeChanged) {
    shownOverview = null;
    shownHoldings = [];
    shownLots = [];
    shownEvents = [];
    shownUnmatchedSales = [];
    shownHoldingsSummary = null;
    shownGains = null;
    shownHarvest = null;
    shownIncome = null;
    shownTaxLabels = null;
    shownReconcileRows = [];
    shownDoubleCounts = [];
    shownLookThrough = null;
    shownImports = [];
    shownJobs = [];
    shownSettingsSummary = null;
    shownPasskeys = [];
    shownSessions = [];
    shownRecoveryKeyStatus = null;
    shownSecretNames = [];
  }

  return {
    meta: modeChanged ? null : meta,
    overview: shownOverview,
    dataHealth: shownHealth,
    holdings: shownHoldings,
    holdingsSummary: shownHoldingsSummary,
    lots: shownLots,
    events: shownEvents,
    unmatchedSales: shownUnmatchedSales,
    gains: shownGains,
    harvest: shownHarvest,
    income: shownIncome,
    taxLabels: shownTaxLabels,
    reconcileRows: shownReconcileRows,
    doubleCounts: shownDoubleCounts,
    lookThrough: shownLookThrough,
    imports: shownImports,
    jobs: shownJobs,
    settingsSummary: shownSettingsSummary,
    passkeys: shownPasskeys,
    sessions: shownSessions,
    recoveryKeyStatus: shownRecoveryKeyStatus,
    secretNames: shownSecretNames,
    syncing,
    tabLoading: modeChanged ? false : tabLoading,
    tabError,
    tabDataStaleForChoice,
    loadedScope,
    dataEpoch,
    loadedTabs: effectiveLoadedTabs,
    refreshData,
    refreshAfterWrite,
    noteLedgerVersion,
    fetchTab: fetchForTab,
    prefetchBucket,
    cancelBucketPrefetch,
    prefetchPanChoices,
    cancelPanPrefetch,
    handleSyncAll,
    hasPan,
    resetData,
  };
}
