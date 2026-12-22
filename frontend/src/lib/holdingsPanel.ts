import type { components } from "../api/schema";

type RecentEventDto = components["schemas"]["RecentEventDto"];

/** Events whose purchase date can differ from the date the statement recorded them. */
export const ACQUIRED_ON_EVENT_TYPES = new Set(["OPENING_LOT", "TRANSFER_IN", "SWITCH_IN_MERGER"]);

/** Whether a stored event still lacks a real cost or purchase date. */
export function needsCostOrDate(ev: Pick<RecentEventDto, "quality_reasons">): boolean {
  return (ev.quality_reasons?.length ?? 0) > 0;
}

/** Whether the Amount column should show a rupee figure rather than an em dash.
 *
 * A matched transfer carries cost from other rows and has no amount of
 * its own; showing ₹0.00 would pretend the cost was zero. A zero-cost purchase that is not a
 * priced entry is already marked cost unknown.
 */
export function showsEventAmount(
  ev: Pick<RecentEventDto, "amount" | "event_type" | "cost_known">
): boolean {
  if (!ev.cost_known) return false;
  if (Number(ev.amount) !== 0) return true;
  // No event with a zero amount shows ₹0.00: a matched transfer, a scheme change and a nil-cost
  // bonus credit (CAS BONUS stored as BUY, or a CDSL bonus row) show "—" alike.
  return false;
}
