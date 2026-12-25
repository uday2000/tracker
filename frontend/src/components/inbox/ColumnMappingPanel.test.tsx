import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ColumnMappingPlan } from "../../lib/inbox";
import { ColumnMappingPanel } from "./ColumnMappingPanel";

const apiJson = vi.fn();

vi.mock("../../lib/api", () => ({
  apiJson: (...args: unknown[]) => apiJson(...args),
}));

function plan(overrides: Partial<ColumnMappingPlan> = {}): ColumnMappingPlan {
  return {
    file_kind: "csv",
    file_kind_label: "CSV file",
    columns: [
      { index: 0, name: "Trade Date", field: "date", suggested_field: "date" },
      { index: 1, name: "Type", field: "type", suggested_field: "type" },
      { index: 2, name: "Stock Name", field: "name", suggested_field: "name" },
      { index: 3, name: "Qty", field: "quantity", suggested_field: "quantity" },
      { index: 4, name: "Rate", field: "price", suggested_field: "price" },
    ],
    sheets: [],
    selected_sheet: null,
    sheet_question: false,
    hidden_sheet_notice: null,
    formula_notice: null,
    mapping: {
      file_kind: "csv",
      columns: ["Trade Date", "Type", "Stock Name", "Qty", "Rate"],
      fields: ["date", "type", "name", "quantity", "price"],
      kind: "shares_etf",
      account_name: "Made Up Broker",
      date_order: null,
      type_source: "column",
      words: { Buy: "buy" },
      instruments: {},
      amount_includes_fees: false,
    },
    questions: {
      kind: { needed: false, value: "shares_etf" },
      date_order: { needed: true, value: null, reason: null },
      type_source: { needed: false, value: "column", options: [] },
      words: [
        {
          word: "Buy",
          count: 2,
          value: "buy",
          suggested: "buy",
          restricted: false,
          allowed: ["buy", "sell", "leave_out"],
          note: null,
        },
      ],
      instruments: [],
    },
    sample_rows: [
      {
        date: "10 Apr 2026",
        event_type: "Buy",
        name: "Made Up Ltd",
        quantity: "10",
        price: "100",
        amount: "1000.00",
        fees: "0.00",
        stt: null,
      },
    ],
    left_out: [{ reason: "Total row", count: 1 }],
    errors: [],
    error_count: 0,
    missing: ["Choose the date order for the Trade Date column: day/month/year or month/day/year."],
    can_preview: false,
    warnings: [],
    saved_mapping: null,
    ...overrides,
  } as ColumnMappingPlan;
}

describe("ColumnMappingPanel", () => {
  beforeEach(() => {
    apiJson.mockReset();
  });

  it("shows labelled column selects, questions and sample rows", async () => {
    apiJson.mockResolvedValue(plan());
    render(
      <ColumnMappingPanel
        file={new File(["a,b\n1,2\n"], "unknown.csv", { type: "text/csv" })}
        fileName="unknown.csv"
        onContinue={vi.fn()}
        onClose={vi.fn()}
      />
    );
    await waitFor(() => expect(screen.getByLabelText("Meaning for Trade Date")).toBeTruthy());
    expect((screen.getByLabelText("Meaning for Trade Date") as HTMLSelectElement).value).toBe(
      "date"
    );
    expect((screen.getByLabelText("Meaning for Stock Name") as HTMLSelectElement).value).toBe(
      "name"
    );
    expect(screen.getByLabelText("Account name")).toBeTruthy();
    expect(screen.getByLabelText("Date order")).toBeTruthy();
    expect(screen.getByLabelText("Meaning of Buy")).toBeTruthy();
    expect(screen.getByText("First rows as Chavanni reads them")).toBeTruthy();
    expect(screen.getByText("10 Apr 2026")).toBeTruthy();
    expect(screen.getByText(/Total row \(1 row\)/)).toBeTruthy();
    expect(
      (screen.getByRole("button", { name: "Continue to preview" }) as HTMLButtonElement).disabled
    ).toBe(true);
  });

  it("sends a changed column meaning back to the plan and enables Continue when ready", async () => {
    apiJson.mockResolvedValueOnce(plan());
    const ready = plan({
      questions: {
        ...plan().questions,
        date_order: { needed: false, value: "dmy", reason: null },
      },
      missing: [],
      can_preview: true,
      mapping: { ...plan().mapping, date_order: "dmy" },
    });
    apiJson.mockResolvedValueOnce(ready);
    const onContinue = vi.fn().mockResolvedValue(undefined);
    render(
      <ColumnMappingPanel
        file={new File(["a,b\n1,2\n"], "unknown.csv", { type: "text/csv" })}
        fileName="unknown.csv"
        onContinue={onContinue}
        onClose={vi.fn()}
      />
    );
    await waitFor(() => expect(screen.getByLabelText("Meaning for Qty")).toBeTruthy());
    fireEvent.change(screen.getByLabelText("Meaning for Stock Name"), {
      target: { value: "ticker" },
    });
    await waitFor(() => expect(apiJson).toHaveBeenCalledTimes(2));
    const sent = JSON.parse(
      (apiJson.mock.calls[1][1] as RequestInit).body instanceof FormData
        ? String(((apiJson.mock.calls[1][1] as RequestInit).body as FormData).get("mapping"))
        : "{}"
    );
    expect(sent.fields[2]).toBe("ticker");
    await waitFor(() =>
      expect(
        (screen.getByRole("button", { name: "Continue to preview" }) as HTMLButtonElement).disabled
      ).toBe(false)
    );
    fireEvent.click(screen.getByRole("button", { name: "Continue to preview" }));
    await waitFor(() => expect(onContinue).toHaveBeenCalled());
  });
});

describe("ColumnMappingPanel edge cases", () => {
  beforeEach(() => {
    apiJson.mockReset();
  });

  it("keeps a partial ISIN visible and editable", async () => {
    const partial = plan({
      mapping: {
        ...plan().mapping,
        instruments: {
          "name:new fund": { isin: "INE111", name: "New Fund", ticker: null, kind: "mutual_fund" },
        },
      },
      questions: {
        ...plan().questions,
        instruments: [
          {
            key: "name:new fund",
            label: "New Fund",
            source: "name",
            count: 1,
            candidates: [],
            value: { isin: "INE111", name: "New Fund", ticker: null, kind: "mutual_fund" },
          },
        ],
      },
      missing: ["Enter the full 12-character ISIN for 'New Fund' or choose a candidate."],
    });
    apiJson.mockResolvedValue(partial);
    render(
      <ColumnMappingPanel
        file={new File(["a"], "unknown.csv", { type: "text/csv" })}
        fileName="unknown.csv"
        onContinue={vi.fn()}
        onClose={vi.fn()}
      />
    );
    const input = await screen.findByLabelText("ISIN for New Fund");
    expect((input as HTMLInputElement).value).toBe("INE111");
    fireEvent.change(input, { target: { value: "INE11122233" } });
    await waitFor(() => expect((input as HTMLInputElement).value).toBe("INE11122233"));
  });

  it("does not overwrite typing when an older answer arrives late", async () => {
    const deferred: { resolve?: (value: unknown) => void } = {};
    const late = new Promise((resolve) => {
      deferred.resolve = resolve;
    });
    apiJson.mockResolvedValueOnce(plan());
    apiJson.mockImplementationOnce(() => late);
    apiJson.mockResolvedValueOnce(
      plan({
        mapping: { ...plan().mapping, account_name: "Second name" },
        questions: {
          ...plan().questions,
          date_order: { needed: false, value: "dmy", reason: null },
        },
        missing: [],
        can_preview: true,
      })
    );
    render(
      <ColumnMappingPanel
        file={new File(["a"], "unknown.csv", { type: "text/csv" })}
        fileName="unknown.csv"
        onContinue={vi.fn()}
        onClose={vi.fn()}
      />
    );
    const input = await screen.findByLabelText("Account name");
    fireEvent.change(input, { target: { value: "First name" } });
    await new Promise((resolve) => setTimeout(resolve, 380));
    fireEvent.change(input, { target: { value: "Second name" } });
    deferred.resolve?.(plan({ mapping: { ...plan().mapping, account_name: "First name" } }));
    await waitFor(() => expect(apiJson.mock.calls.length).toBeGreaterThanOrEqual(2));
    expect((input as HTMLInputElement).value).toBe("Second name");
    await waitFor(() => expect(apiJson).toHaveBeenCalledTimes(3));
    expect((input as HTMLInputElement).value).toBe("Second name");
  });

  it("sends the answers it was opened with and lists amount, status and credit questions", async () => {
    apiJson.mockResolvedValue(
      plan({
        questions: {
          ...plan().questions,
          amount_basis: { needed: true, value: "after_charges", reason: null },
          charges_are_credits: {
            needed: true,
            value: false,
            reason: "Negative Fees or STT values are an error unless they are credits.",
          },
          status_columns: [
            {
              column_index: 5,
              column: "Order Status",
              words: [
                {
                  word: "Rejected",
                  count: 1,
                  value: "leave_out",
                  suggested: "leave_out",
                  allowed: ["use", "leave_out"],
                },
              ],
            },
          ],
        },
        mapping: {
          ...plan().mapping,
          amount_basis: "after_charges",
          charges_are_credits: false,
          status_words: { "Order Status": { Rejected: "leave_out" } },
        },
      })
    );
    render(
      <ColumnMappingPanel
        file={new File(["a"], "unknown.csv", { type: "text/csv" })}
        fileName="unknown.csv"
        initialMapping={{
          ...plan().mapping,
          account_name: "Kept Account",
          amount_basis: "after_charges",
        }}
        onContinue={vi.fn()}
        onClose={vi.fn()}
      />
    );
    await waitFor(() => expect(screen.getByLabelText("The amount is")).toBeTruthy());
    expect((screen.getByLabelText("The amount is") as HTMLSelectElement).value).toBe(
      "after_charges"
    );
    expect(screen.getByLabelText("Negative charges are credits")).toBeTruthy();
    expect(screen.getByLabelText("Meaning of status Rejected in Order Status")).toBeTruthy();
    const firstBody = (apiJson.mock.calls[0][1] as RequestInit).body as FormData;
    const sent = JSON.parse(String(firstBody.get("mapping")));
    expect(sent.account_name).toBe("Kept Account");
    expect(sent.amount_basis).toBe("after_charges");
  });

  it("drops the chosen name and ticker when a different ISIN is typed", async () => {
    const chosen = {
      isin: "INE009A01021",
      name: "Infosys Ltd",
      ticker: "INFY",
      kind: "shares_etf",
    };
    apiJson.mockResolvedValue(
      plan({
        mapping: { ...plan().mapping, instruments: { "name:infotech": chosen } },
        questions: {
          ...plan().questions,
          date_order: { needed: false, value: "dmy", reason: null },
          instruments: [
            {
              key: "name:infotech",
              label: "Info Tech Ltd",
              source: "name",
              count: 1,
              candidates: [
                {
                  isin: "INE009A01021",
                  name: "Infosys Ltd",
                  ticker: "INFY",
                  kind: "equity",
                },
              ],
              value: chosen,
            },
          ],
        },
        missing: [],
        can_preview: true,
      })
    );
    const onContinue = vi.fn().mockResolvedValue(undefined);
    render(
      <ColumnMappingPanel
        file={new File(["a"], "unknown.csv", { type: "text/csv" })}
        fileName="unknown.csv"
        onContinue={onContinue}
        onClose={vi.fn()}
      />
    );
    const input = await screen.findByLabelText("ISIN for Info Tech Ltd");
    expect((input as HTMLInputElement).value).toBe("INE009A01021");
    fireEvent.change(input, { target: { value: "INE860A01027" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue to preview" }));
    await waitFor(() => expect(onContinue).toHaveBeenCalled());
    const sent = onContinue.mock.calls[0][0] as {
      instruments: Record<string, Record<string, unknown>>;
    };
    expect(sent.instruments["name:infotech"].isin).toBe("INE860A01027");
    expect(sent.instruments["name:infotech"].name).toBeUndefined();
    expect(sent.instruments["name:infotech"].ticker).toBeUndefined();
  });
});


describe("ColumnMappingPanel while the columns are checked", () => {
  it("keeps the matching fields usable and focused while a new answer is checked", async () => {
    let resolveSecond: ((value: unknown) => void) | undefined;
    const second = new Promise((resolve) => {
      resolveSecond = resolve;
    });
    apiJson.mockReset();
    apiJson.mockResolvedValueOnce(plan());
    apiJson.mockImplementationOnce(() => second);
    render(
      <ColumnMappingPanel
        file={new File(["a"], "unknown.csv", { type: "text/csv" })}
        fileName="unknown.csv"
        onContinue={vi.fn()}
        onClose={vi.fn()}
      />
    );
    const select = await screen.findByLabelText("Meaning for Stock Name") as HTMLSelectElement;
    expect(select.disabled).toBe(false);
    select.focus();
    fireEvent.change(select, { target: { value: "ticker" } });
    await waitFor(() => expect(apiJson).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(select.disabled).toBe(false));
    expect(document.activeElement).toBe(select);
    expect((screen.getByLabelText("Date order") as HTMLSelectElement).disabled).toBe(false);
    resolveSecond?.(
      plan({
        mapping: { ...plan().mapping, fields: ["date", "type", "ticker", "quantity", "price"] },
        questions: { ...plan().questions, date_order: { needed: false, value: "dmy", reason: null } },
        missing: [],
        can_preview: true,
      })
    );
    await waitFor(() => expect(select.value).toBe("ticker"));
    expect(select.disabled).toBe(false);
    expect(document.activeElement).toBe(select);
  });
});

describe("ColumnMappingPanel failed plan read", () => {
  it("does not show the old Still needed list as current after a failed column read", async () => {
    apiJson.mockReset();
    apiJson.mockResolvedValueOnce(plan());
    apiJson.mockRejectedValueOnce(new Error("Chavanni can't be reached."));
    apiJson.mockResolvedValueOnce(
      plan({
        missing: ["Choose the kind of holdings in this file."],
      })
    );
    render(
      <ColumnMappingPanel
        file={new File(["a"], "unknown.csv", { type: "text/csv" })}
        fileName="unknown.csv"
        onContinue={vi.fn()}
        onClose={vi.fn()}
      />
    );
    const select = (await screen.findByLabelText("Meaning for Stock Name")) as HTMLSelectElement;
    expect(screen.getByText("Still needed")).toBeTruthy();
    fireEvent.change(select, { target: { value: "ticker" } });
    await waitFor(() => expect(screen.getByText("Chavanni can't be reached.")).toBeTruthy());
    expect(screen.queryByText("Still needed")).toBeNull();
    expect(
      screen.queryByText(
        "Choose the date order for the Trade Date column: day/month/year or month/day/year."
      )
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(screen.getByText("Still needed")).toBeTruthy());
    expect(screen.getByText("Choose the kind of holdings in this file.")).toBeTruthy();
  });
});

describe("ColumnMappingPanel one plan read at a time", () => {
  it("keeps only the newest answers while a plan read is running and shows its result", async () => {
    let resolveOld: ((value: unknown) => void) | undefined;
    const oldPlan = new Promise((resolve) => {
      resolveOld = resolve;
    });
    apiJson.mockReset();
    apiJson.mockResolvedValueOnce(plan());
    apiJson.mockImplementationOnce(() => oldPlan);
    const finalPlan = plan({
      mapping: {
        ...plan().mapping,
        fields: ["date", "type", "ticker", "price", "quantity"],
        date_order: "dmy",
      },
      questions: { ...plan().questions, date_order: { needed: false, value: "dmy", reason: null } },
      missing: [],
      can_preview: true,
    });
    apiJson.mockResolvedValueOnce(finalPlan);
    render(
      <ColumnMappingPanel
        file={new File(["a"], "unknown.csv", { type: "text/csv" })}
        fileName="unknown.csv"
        onContinue={vi.fn()}
        onClose={vi.fn()}
      />
    );
    const name = (await screen.findByLabelText("Meaning for Stock Name")) as HTMLSelectElement;
    fireEvent.change(name, { target: { value: "ticker" } });
    await waitFor(() => expect(apiJson).toHaveBeenCalledTimes(2));
    const qty = screen.getByLabelText("Meaning for Qty") as HTMLSelectElement;
    const price = screen.getByLabelText("Meaning for Rate") as HTMLSelectElement;
    fireEvent.change(qty, { target: { value: "price" } });
    fireEvent.change(price, { target: { value: "quantity" } });
    // No extra request starts while the first one is running.
    expect(apiJson).toHaveBeenCalledTimes(2);
    resolveOld?.(plan({ mapping: { ...plan().mapping, fields: ["date", "type", "ticker", "quantity", "price"] } }));
    await waitFor(() => expect(apiJson).toHaveBeenCalledTimes(3));
    const sent = JSON.parse(
      String(((apiJson.mock.calls[2][1] as RequestInit).body as FormData).get("mapping"))
    );
    expect(sent.fields).toEqual(["date", "type", "ticker", "price", "quantity"]);
    await waitFor(() =>
      expect(
        (screen.getByRole("button", { name: "Continue to preview" }) as HTMLButtonElement).disabled
      ).toBe(false)
    );
    expect((screen.getByLabelText("Meaning for Stock Name") as HTMLSelectElement).value).toBe(
      "ticker"
    );
  });
});
