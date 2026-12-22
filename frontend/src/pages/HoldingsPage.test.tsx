import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { components } from "../api/schema";
import { HoldingsPage } from "./HoldingsPage";

type HoldingDto = components["schemas"]["HoldingDto"];

const exact = { state: "exact", reasons: [] };
const holding = (id: number, name: string, gain: string) =>
  ({
    instrument_id: id,
    name,
    isin: null,
    ticker: null,
    kind: "stock",
    units: "10",
    cost_basis: "1000",
    market_value: String(1000 + Number(gain)),
    unrealized_gain: gain,
    quality: exact,
  }) as unknown as HoldingDto;

const page = (
  holdings: HoldingDto[],
  {
    lots = [],
    events = [],
    accounts = [],
    bucket = "all",
  }: {
    lots?: components["schemas"]["LotDto"][];
    events?: components["schemas"]["RecentEventDto"][];
    accounts?: components["schemas"]["AccountDto"][];
    bucket?: string;
  } = {}
) => {
  const done = vi.fn().mockResolvedValue(undefined);
  return render(
    <HoldingsPage
      holdings={holdings}
      lots={lots}
      events={events}
      unmatchedSales={[]}
      accounts={accounts}
      bucket={bucket}
      privacy={false}
      onSelectInstrument={vi.fn()}
      onOpenManualPanel={vi.fn()}
      onOpenInbox={vi.fn()}
      onEditEvent={done}
      onDeleteEvent={done}
      onBulkDeleteEvents={done}
      onRemoveInstrument={done}
    />
  );
};

describe("HoldingsPage positions", () => {
  it("shows the owner next to same-named accounts in open lots and ledger events", () => {
    const lot = (lotId: number, accountId: number, ownerPan: string) =>
      ({
        lot_id: lotId,
        account_id: accountId,
        account_label: "Manual · HOME-1",
        owner_pan: ownerPan,
        instrument_id: 1,
        instrument_name: "Winner Ltd",
        isin: null,
        kind: "equity",
        acq_date: "2026/04/10",
        event_type: "BUY",
        original_units: "10",
        remaining_units: "10",
        unit_cost: "100",
        remaining_cost: "1000",
        remaining_fees: "0",
        holding_days: 10,
        term_status: "STCG",
        market_value: "1200",
        unrealized_gain: "200",
        quality: exact,
      }) as unknown as components["schemas"]["LotDto"];
    const event = (id: number, ownerPan: string) =>
      ({
        id,
        trade_date: "2026/04/10",
        event_type: "BUY",
        instrument_id: 1,
        instrument_name: "Winner Ltd",
        account_label: "Manual · HOME-1",
        owner_pan: ownerPan,
        quantity: "10",
        price: "100",
        amount: "1000",
        fees: "0",
        source_kind: "manual",
        quality: exact,
      }) as unknown as components["schemas"]["RecentEventDto"];
    page([], {
      lots: [lot(1, 1, "ABCDE1234F"), lot(2, 2, "QQQQQ1111Q")],
      events: [event(1, "ABCDE1234F"), event(2, "QQQQQ1111Q")],
    });
    fireEvent.click(screen.getByRole("button", { name: /Open lots/ }));
    expect(screen.getByText("Manual · HOME-1 (••••••234F)")).toBeTruthy();
    expect(screen.getByText("Manual · HOME-1 (••••••111Q)")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Ledger events/ }));
    expect(screen.getByText("Manual · HOME-1 (••••••234F)")).toBeTruthy();
    expect(screen.getByText("Manual · HOME-1 (••••••111Q)")).toBeTruthy();
  });

  it("keeps the chosen filter after a visit to another tab", () => {
    page([holding(1, "Winner Ltd", "200"), holding(2, "Loser Ltd", "-100")]);
    expect(screen.getAllByText("Winner Ltd").length).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole("button", { name: "In loss" }));
    expect(screen.queryAllByText("Winner Ltd")).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: /Open lots/ }));
    fireEvent.click(screen.getByRole("button", { name: /^Positions/ }));
    expect(screen.getAllByText("Loser Ltd").length).toBeGreaterThan(0);
    expect(screen.queryAllByText("Winner Ltd")).toHaveLength(0);
  });

  it("shows the same name, value, gain and data warning in the phone cards and the table", () => {
    const warn = {
      state: "incomplete",
      label: "Cost unknown",
      reasons: [{ code: "cost_unknown", label: "Cost unknown", note: "Cost is not known yet." }],
    };
    const winner = { ...holding(1, "Winner Ltd", "200"), quality: warn } as unknown as HoldingDto;
    const { container } = page([winner]);
    const cards = screen.getByTestId("holdings-cards");
    expect(cards.textContent).toContain("Winner Ltd");
    expect(cards.textContent).toContain("₹1,200");
    expect(cards.textContent).toContain("+₹200");
    expect(cards.textContent).toContain("Cost unknown");
    const table = container.querySelector("table.cv-ledger-table");
    expect(table?.textContent).toContain("Winner Ltd");
    expect(table?.textContent).toContain("₹1,200");
    expect(table?.textContent).toContain("+₹200");
  });


  it("shows only one count while searching the phone cards", () => {
    const many = [holding(1, "Winner Ltd", "200")];
    for (let i = 2; i <= 31; i += 1) many.push(holding(i, `Holding ${i}`, "10"));
    page(many);
    fireEvent.change(screen.getByPlaceholderText("Filter rows…"), {
      target: { value: "Winner" },
    });
    const counts = screen.getAllByText(/of 31 holdings/);
    expect(counts).toHaveLength(1);
    expect(counts[0].textContent).toBe("1 of 31 holdings");
  });

  it("shows the totals only when something is held", () => {
    const { unmount } = page([holding(1, "Winner Ltd", "200")]);
    expect(screen.getByText("· click row")).toBeTruthy();
    unmount();
    page([]);
    expect(screen.queryByText("· click row")).toBeNull();
  });
});
