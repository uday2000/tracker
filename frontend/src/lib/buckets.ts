export const ASSET_BUCKETS = [
  { id: "all", label: "All" },
  { id: "mutual_funds", label: "MFs" },
  { id: "stocks", label: "Stocks" },
  { id: "etfs", label: "ETFs" },
  { id: "fixed_gold", label: "Fixed/Gold" },
] as const;

export function bucketLabel(id: string): string {
  return ASSET_BUCKETS.find((b) => b.id === id)?.label ?? id;
}
