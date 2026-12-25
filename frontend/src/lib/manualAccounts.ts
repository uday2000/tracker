import type { components } from "../api/schema";

type AccountDto = components["schemas"]["AccountDto"];

/** The kinds of account each asset can be entered in by hand; the server checks the same. */
function accountKinds(assetKind: string, isin?: string): string[] {
  if (assetKind === "custom") {
    return isin && isin.trim() ? ["demat", "broker"] : ["fixed_income"];
  }
  if (["epf", "ppf"].includes(assetKind)) return ["fixed_income"];
  return assetKind === "mutual_fund" ? ["mf_folio", "demat", "broker"] : ["demat", "broker"];
}

/** The accounts of this person that can hold this kind of asset. */
export function manualAccountChoices(
  accounts: AccountDto[],
  pan: string,
  assetKind: string,
  isin?: string
): AccountDto[] {
  const kinds = accountKinds(assetKind, isin);
  return accounts.filter((a) => a.owner_pan === pan && kinds.includes(a.kind));
}

/** The picked account, or "" when it no longer fits the chosen person and asset kind. */
export function chosenAccountId(
  accounts: AccountDto[],
  form: { pan: string; kind: string; account_id: string; isin?: string }
): string {
  const kinds = accountKinds(form.kind, form.isin);
  const fits = accounts
    .filter((a) => a.owner_pan === form.pan && kinds.includes(a.kind))
    .some(
    (a) => String(a.id) === form.account_id
  );
  return fits ? form.account_id : "";
}


const EVENT_TYPES_BY_KIND: Record<string, string[]> = {
  equity: ["BUY", "SELL", "OPENING_LOT", "DIVIDEND", "TRANSFER_IN", "TRANSFER_OUT"],
  etf: ["BUY", "SELL", "OPENING_LOT", "DIVIDEND", "TRANSFER_IN", "TRANSFER_OUT"],
  mutual_fund: ["BUY", "SELL", "OPENING_LOT", "DIVIDEND", "TRANSFER_IN", "TRANSFER_OUT"],
  custom: ["BUY", "SELL", "OPENING_LOT", "DIVIDEND", "VALUATION"],
  sgb: ["SGB_ISSUE", "BUY", "SELL", "OPENING_LOT", "INTEREST", "TRANSFER_IN", "TRANSFER_OUT"],
  epf: ["CONTRIBUTION", "INTEREST", "VALUATION", "OPENING_LOT", "WITHDRAWAL"],
  ppf: ["CONTRIBUTION", "INTEREST", "VALUATION", "OPENING_LOT", "WITHDRAWAL"],
};

/** The event types the entry form offers for one asset kind (all accepted by the server). */
export function eventTypesForKind(kind: string): string[] {
  return EVENT_TYPES_BY_KIND[kind] ?? EVENT_TYPES_BY_KIND.equity;
}

/** The event type for a kind: keep the current one when it fits, otherwise use that kind's default. */
export function eventTypeForKind(kind: string, current: string): string {
  if (kind === "sgb") return "SGB_ISSUE";
  const allowed = eventTypesForKind(kind);
  if (allowed.includes(current)) return current;
  if (kind === "epf" || kind === "ppf") return "CONTRIBUTION";
  return "BUY";
}

const EDIT_EVENT_TYPES = [
  "OPENING_LOT",
  "BUY",
  "SELL",
  "SWITCH_IN",
  "SWITCH_IN_MERGER",
  "SEGREGATION",
  "SWITCH_OUT",
  "REDEMPTION",
  "DIVIDEND",
  "DIVIDEND_REINVEST",
  "INTEREST",
  "CONTRIBUTION",
  "WITHDRAWAL",
  "TRANSFER_IN",
  "TRANSFER_OUT",
  "SGB_ISSUE",
  "RSU_VEST",
];

/**
 * Event types the edit form offers for one asset kind; keeps the row's current type visible. A
 * statement's opening balance keeps its type: it adds only the units no other record explains.
 */
export function editEventTypesForKind(
  kind: string | null | undefined,
  current: string,
  baseTypes: readonly string[] = EDIT_EVENT_TYPES,
  statementBalance = false
): string[] {
  if (statementBalance) return ["OPENING_LOT"];
  const k = (kind ?? "").toLowerCase();
  const usesValuation = ["epf", "ppf", "custom"].includes(k);
  const cash = ["epf", "ppf", "custom"].includes(k);
  const provident = k === "epf" || k === "ppf";
  const types = baseTypes.filter(
    (t) =>
      !(cash && (t === "TRANSFER_IN" || t === "TRANSFER_OUT")) &&
      !(provident && (t === "DIVIDEND" || t === "DIVIDEND_REINVEST"))
  );
  if (usesValuation) types.push("VALUATION");
  if (current && !types.includes(current)) types.push(current);
  return types;
}
