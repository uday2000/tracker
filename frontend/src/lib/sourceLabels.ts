/** Plain-language names for the statement source kinds the API returns. */
export function sourceKindLabel(kind: string): string {
  const k = (kind || "").trim().toLowerCase();
  if (k.startsWith("cas_cams")) return "CAMS mutual fund statement";
  if (k.startsWith("cas_kfintech")) return "KFintech mutual fund statement";
  if (k.startsWith("cas_nsdl")) return "NSDL demat statement";
  if (k.startsWith("cas_cdsl")) return "CDSL demat statement";
  if (k.startsWith("zerodha")) return "Zerodha tradebook";
  if (k === "hdfc_tradebook") return "HDFC Securities tradebook";
  if (k.startsWith("cdsl")) return "CDSL transaction file";
  if (k === "chavanni_csv") return "Chavanni CSV";
  if (k === "manual") return "Entered by hand";
  if (k === "manual_edit") return "Edited by hand";
  if (k === "imported_ledger_export") return "Ledger archive";
  return k.replace(/_/g, " ") || "Statement";
}

/** File picker filter and API source-kind values for statement formats. */
export const STATEMENT_FILE_ACCEPT = ".pdf,.csv,.xlsx,.txt,.dpc9";
export const CDSL_TILDE_SOURCE_KIND = "cdsl_dpc9";
export const CDSL_CSV_SOURCE_KIND = "cdsl_csv";
export const HDFC_SOURCE_KIND = "hdfc_tradebook";
