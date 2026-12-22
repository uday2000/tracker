import type { Locator, Page } from "@playwright/test";
import { expect, signInWithCreateSession, test } from "./fixtures";
import {
  ADD_BUY_CSV,
  HOLDING,
  TAX_FY,
  TAX_PEOPLE,
  UNKNOWN_TAX_PERSON,
  holdingCost,
  holdingValue,
  inr,
  panLabel,
  taxEstimate,
  taxGain,
  unitsLabel,
} from "./testData";

async function disableBackgroundPrefetch(page: Page): Promise<void> {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "connection", {
      configurable: true,
      value: { saveData: true },
    });
  });
}

async function selectPan(page: Page, label: string): Promise<void> {
  const select = page.getByLabel("PAN scope");
  const option = select.locator("option", { hasText: label });
  const value = await option.getAttribute("value");
  if (!value) throw new Error(`PAN option ${label} was not found`);
  await select.selectOption(value);
}

/** The cell of one row under the given column header, so a figure from another column can't pass. */
async function cell(page: Page, row: Locator, header: RegExp): Promise<Locator> {
  const headers = await page.getByRole("columnheader").allTextContents();
  const index = headers.findIndex((text) => header.test(text));
  if (index < 0) throw new Error(`Column ${header} was not found in ${headers.join(" | ")}`);
  return row.getByRole("cell").nth(index);
}

async function expectHoldingRow(page: Page, units: number): Promise<void> {
  const row = page.getByRole("row", { name: new RegExp(HOLDING.name) });
  await expect(row).toContainText(unitsLabel(units));
  const gain = holdingValue(units) - holdingCost(units);
  await expect(await cell(page, row, /^Invested/)).toContainText(inr(holdingCost(units)));
  await expect(await cell(page, row, /Market value/)).toHaveText(inr(holdingValue(units)));
  await expect(await cell(page, row, /Unrealized P&L/)).toContainText(inr(gain));
}

/** Plain numbers drawn in a chart, such as the prices on its axis. */
async function chartNumbers(scope: Locator): Promise<string[]> {
  const labels = await scope.locator("svg text").allTextContents();
  return labels.filter((text) => /^[\d,.]+$/.test(text.trim()));
}

function metricCard(page: Page, label: string) {
  return page.getByText(label, { exact: true }).locator("..");
}

async function expectOverview(page: Page, units: number): Promise<void> {
  const value = holdingValue(units);
  const cost = holdingCost(units);
  await expect(page.locator("main h1").first()).toContainText(inr(value));
  await expect(metricCard(page, "Invested Capital")).toContainText(inr(cost));
  await expect(metricCard(page, "Unrealized P&L")).toContainText(`+${inr(value - cost)}`);
}

function primaryNav(page: Page) {
  return page.getByRole("navigation", { name: "Primary" });
}

async function uploadCsv(page: Page, name: string, csv: string): Promise<void> {
  await page.locator('input[type="file"]').setInputFiles({
    name,
    mimeType: "text/csv",
    buffer: Buffer.from(csv),
  });
  await expect(page.getByText(name)).toBeVisible();
  await page.getByRole("button", { name: "Preview diff" }).click();
  await expect(page.getByRole("heading", { name: `Diff preview: ${name}` })).toBeVisible();
  await expect(page.getByText("+1 new", { exact: true }).first()).toBeVisible();
  await page.getByRole("button", { name: /Commit 1 transaction/ }).click();
  await expect(page.getByText(/Committed 1 file: 1 transaction inserted/)).toBeVisible();
}

async function expectNoRupeeAmounts(page: Page) {
  const text = await page.locator("body").textContent();
  expect(text ?? "").not.toMatch(/₹\s*[\d,]/);
}

test("signs in with a CLI session and shows Overview", async ({ page, appServer }) => {
  await signInWithCreateSession(appServer, page.context());
  await page.goto(appServer.url);
  await expect(page.getByText("Invested Capital")).toBeVisible();
  await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();
  await selectPan(page, panLabel(HOLDING.pan));
  await expectOverview(page, HOLDING.initialUnits);
  expect(page.url()).not.toMatch(/[A-Za-z]{5}\d{4}[A-Za-z]/);
});

test("import preview and commit update Holdings and Overview without reloading", async ({
  page,
  appServer,
}) => {
  await signInWithCreateSession(appServer, page.context());
  await page.goto(appServer.url);
  await selectPan(page, panLabel(HOLDING.pan));
  await expectOverview(page, HOLDING.initialUnits);
  // Load Holdings before the import so the test notices a missing refresh after commit.
  await primaryNav(page).getByRole("button", { name: "Holdings" }).click();
  await expectHoldingRow(page, HOLDING.initialUnits);
  await primaryNav(page).getByRole("button", { name: "Summary" }).click();
  await expect(metricCard(page, "Invested Capital")).toContainText(
    inr(holdingCost(HOLDING.initialUnits))
  );

  await primaryNav(page).getByRole("button", { name: "Imports" }).click();
  await expect(page.getByRole("heading", { name: "Imports" })).toBeVisible();
  await page.evaluate(() => {
    (window as unknown as { __chavanniSamePage?: string }).__chavanniSamePage = "kept";
  });
  await uploadCsv(page, "chavanni-e2e-add.csv", ADD_BUY_CSV);
  expect(
    await page.evaluate(
      () => (window as unknown as { __chavanniSamePage?: string }).__chavanniSamePage
    )
  ).toBe("kept");

  const newUnits = HOLDING.initialUnits + HOLDING.addUnits;
  await primaryNav(page).getByRole("button", { name: "Holdings" }).click();
  await expectHoldingRow(page, newUnits);

  await primaryNav(page).getByRole("button", { name: "Summary" }).click();
  await expectOverview(page, newUnits);
  expect(
    await page.evaluate(
      () => (window as unknown as { __chavanniSamePage?: string }).__chavanniSamePage
    )
  ).toBe("kept");
});

test("undo removes the trade from Ledger events and restores Holdings units", async ({
  page,
  appServer,
}) => {
  await signInWithCreateSession(appServer, page.context());
  await page.goto(appServer.url);
  await selectPan(page, panLabel(HOLDING.pan));
  await primaryNav(page).getByRole("button", { name: "Holdings" }).click();
  let holdingRow = page.getByRole("row", { name: new RegExp(HOLDING.name) });
  await expect(holdingRow).toContainText(unitsLabel(HOLDING.initialUnits));

  await primaryNav(page).getByRole("button", { name: "Imports" }).click();
  await expect(page.getByRole("heading", { name: "Imports" })).toBeVisible();
  await uploadCsv(page, "chavanni-e2e-add.csv", ADD_BUY_CSV);

  await primaryNav(page).getByRole("button", { name: "Holdings" }).click();
  holdingRow = page.getByRole("row", { name: new RegExp(HOLDING.name) });
  const newUnits = HOLDING.initialUnits + HOLDING.addUnits;
  await expect(holdingRow).toContainText(unitsLabel(newUnits));

  await primaryNav(page).getByRole("button", { name: "Imports" }).click();
  await page.getByRole("button", { name: /Import history/ }).click();
  const importRow = page.getByRole("row", { name: /chavanni-e2e-add\.csv/ });
  await expect(importRow).toContainText("committed");
  await importRow.getByRole("button", { name: "Reverse" }).click();
  await importRow.getByRole("button", { name: "Reverse import" }).click();
  await expect(importRow).toContainText("reversed");

  await primaryNav(page).getByRole("button", { name: "Holdings" }).click();
  holdingRow = page.getByRole("row", { name: new RegExp(HOLDING.name) });
  await expect(holdingRow).toContainText(unitsLabel(HOLDING.initialUnits));
  await page.getByRole("button", { name: /Ledger events \(/ }).click();
  await expect(page.getByRole("button", { name: "Ledger events (1)" })).toBeVisible();
  await expect(page.getByRole("row", { name: new RegExp(HOLDING.buyDate) })).toBeVisible();
  await expect(page.getByRole("row", { name: new RegExp(HOLDING.addDate) })).toHaveCount(0);
});

test("a skipped conflict is remembered and shown as skipped before", async ({
  page,
  appServer,
}) => {
  await signInWithCreateSession(appServer, page.context());
  await page.goto(appServer.url);
  await selectPan(page, panLabel(HOLDING.pan));
  await primaryNav(page).getByRole("button", { name: "Imports" }).click();
  await expect(page.getByRole("heading", { name: "Imports" })).toBeVisible();

  const header = "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees";
  const conflictRow = `${HOLDING.account},${HOLDING.pan},equity,,${HOLDING.ticker},${HOLDING.name},BUY,${HOLDING.buyDate},${HOLDING.initialUnits},105.00,${(
    HOLDING.initialUnits * 105
  ).toFixed(2)},0`;
  const newRow = `${HOLDING.account},${HOLDING.pan},equity,,${HOLDING.ticker},${HOLDING.name},BUY,2025-08-01,1,100.00,100.00,0`;

  const uploadConflict = async (name: string, csv: string) => {
    await page.locator('input[type="file"]').setInputFiles({
      name,
      mimeType: "text/csv",
      buffer: Buffer.from(csv),
    });
    await expect(page.getByText(name)).toBeVisible();
    await page.getByRole("button", { name: "Preview diff" }).click();
    await expect(page.getByRole("heading", { name: `Diff preview: ${name}` })).toBeVisible();
  };

  await uploadConflict("overlap.csv", [header, conflictRow, ""].join("\n"));
  await expect(page.getByText("! 1 conflict").first()).toBeVisible();
  await expect(page.getByText("(skip preselected)").first()).toBeVisible();
  await page.getByRole("button", { name: /Commit 0 transactions/ }).click();
  await expect(page.getByText(/Committed 1 file: 0 transactions inserted/)).toBeVisible();

  // A different overlapping file with the same row shows it as skipped before.
  await uploadConflict("overlap-again.csv", [header, conflictRow, newRow, ""].join("\n"));
  await expect(page.getByText("Skipped before").first()).toBeVisible();
  await expect(page.getByText("! 0 conflict").first()).toBeVisible();
  await expect(page.getByText("Before you can commit:")).toHaveCount(0);
  await page.getByRole("button", { name: /Commit 1 transaction/ }).click();
  await expect(page.getByText(/Committed 1 file: 1 transaction inserted/)).toBeVisible();
});

test("reading a file again shows the new units as soon as an answer changes", async ({
  page,
  appServer,
}) => {
  await signInWithCreateSession(appServer, page.context());
  await page.goto(appServer.url);
  await selectPan(page, panLabel(HOLDING.pan));
  await primaryNav(page).getByRole("button", { name: "Imports" }).click();

  const name = "read-again.csv";
  const csv = [
    "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees",
    `${HOLDING.account},${HOLDING.pan},equity,,${HOLDING.ticker},${HOLDING.name},BUY,${HOLDING.buyDate},${HOLDING.initialUnits},105.00,${(
      HOLDING.initialUnits * 105
    ).toFixed(2)},0`,
    "",
  ].join("\n");
  await page
    .locator('input[type="file"]')
    .setInputFiles({ name, mimeType: "text/csv", buffer: Buffer.from(csv) });
  await page.getByRole("button", { name: "Preview diff" }).click();
  await page.getByRole("button", { name: /Commit 0 transactions/ }).click();
  await expect(page.getByText(/Committed 1 file: 0 transactions inserted/)).toBeVisible();

  await page.getByRole("button", { name: /Import history/ }).click();
  await page
    .getByRole("row", { name: new RegExp(name) })
    .getByRole("button", { name: /Read .*again/ })
    .click();
  await expect(page.getByText("Nothing changes in your holdings.")).toBeVisible();
  await page.getByLabel(/Conflict resolution for row/).selectOption("keep_both");
  const before = HOLDING.initialUnits;
  const change = page.getByRole("row", { name: new RegExp(`${HOLDING.name}.* ${before} ${2 * before}$`) });
  await expect(change).toBeVisible();
  await expect(page.getByText("Nothing changes in your holdings.")).toHaveCount(0);

  // The numbers that matter are on screen on a phone without scrolling the table sideways.
  const desktop = page.viewportSize();
  await page.setViewportSize({ width: 390, height: 844 });
  await expect
    .poll(async () => {
      const cell = await change.getByRole("cell").last().boundingBox();
      const frame = await change.locator("xpath=ancestor::table/..").boundingBox();
      return cell && frame ? cell.x + cell.width - (frame.x + frame.width) : Infinity;
    })
    .toBeLessThanOrEqual(1);
  if (desktop) await page.setViewportSize(desktop);

  await page.getByRole("button", { name: /^Commit/ }).click();
  await expect(page.getByText(/Committed 1 file/)).toBeVisible();
  await primaryNav(page).getByRole("button", { name: "Holdings" }).click();
  await expect(page.getByRole("row", { name: new RegExp(HOLDING.name) })).toContainText(
    unitsLabel(2 * before)
  );
});

test("matches the columns of an unknown CSV by keyboard and imports it", async ({
  page,
  appServer,
}) => {
  await signInWithCreateSession(appServer, page.context());
  await page.goto(appServer.url);
  const nav = primaryNav(page);
  await nav.getByRole("button", { name: "Imports" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { name: "Imports" })).toBeVisible();

  const name = "mapped-e2e.csv";
  const csv = [
    "Made Up Broker Export",
    "Trade Date,Type,Stock Name,Ticker,Qty,Rate,Amount,Fees,STT",
    `05/06/2026,Purchase,${HOLDING.name},${HOLDING.ticker},1,100.00,100.00,1.00,0.10`,
    `07/06/2026,Redemption,${HOLDING.name},${HOLDING.ticker},1,110.00,110.00,0.50,0.11`,
    "Total,,,,,,210.00,1.50,0.21",
    "",
  ].join("\n");
  await page.locator('input[type="file"]').setInputFiles({
    name,
    mimeType: "text/csv",
    buffer: Buffer.from(csv),
  });
  await expect(page.getByText(name)).toBeVisible();
  await page.getByRole("button", { name: "Preview diff" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByText("Match the columns yourself").first()).toBeVisible();
  await page.getByRole("button", { name: "Match the columns yourself" }).focus();
  await page.keyboard.press("Enter");

  const panel = page.getByRole("region", { name: "Match the columns yourself" });
  await expect(panel).toBeVisible();
  await page.getByLabel("Account name").focus();
  await page.keyboard.type("Made Up Broker");
  const kind = page.getByLabel("What kind of holdings are in this file?");
  await kind.focus();
  await page.keyboard.press("ArrowDown");
  await expect(kind).toHaveValue("shares_etf");
  const dateOrder = page.getByLabel("Date order");
  await dateOrder.focus();
  await page.keyboard.press("ArrowDown");
  await expect(dateOrder).toHaveValue("dmy");

  await expect(page.getByText("First rows as Chavanni reads them")).toBeVisible();
  await expect(panel).toContainText("5 Jun 2026");
  await expect(panel).toContainText("Buy");
  await expect(panel).toContainText("Sell");
  await expect(panel).toContainText(HOLDING.name);
  await expect(panel).toContainText("Total row (1 row)");

  await page.getByRole("button", { name: "Continue to preview" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { name: `Diff preview: ${name}` })).toBeVisible();
  await expect(page.getByText("+2 new").first()).toBeVisible();
  // The app moves the focus to the preview heading two frames after the panel closes. Wait for it,
  // or the next key press can land there instead of on the button.
  await expect(page.locator("#inbox-preview-heading")).toBeFocused();
  // Reopening the matching panel keeps the answers just given, and can be changed.
  await page.getByRole("button", { name: "Change the column matching" }).focus();
  await page.keyboard.press("Enter");
  const reopened = page.getByRole("region", { name: "Match the columns yourself" });
  await expect(reopened).toBeVisible();
  await expect(page.getByLabel("Account name")).toHaveValue("Made Up Broker");
  await expect(page.getByLabel("What kind of holdings are in this file?")).toHaveValue(
    "shares_etf"
  );
  await reopened.getByRole("button", { name: "Close" }).focus();
  await page.keyboard.press("Enter");
  await expect(reopened).toHaveCount(0);
  // Choose a PAN by keyboard; the mapping is kept when the preview refreshes.
  const panSelect = page.getByLabel(/PAN for Made Up Broker/);
  await panSelect.focus();
  await page.keyboard.press("ArrowDown");
  await expect(panSelect).not.toHaveValue("");
  await expect(page.getByText("Before you can commit:")).toHaveCount(0);

  const commit = page.getByRole("button", { name: /Commit 2 transactions/ });
  await expect(commit).toBeEnabled();
  await commit.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByText(/Committed 1 file: 2 transactions inserted/)).toBeVisible();

  await nav.getByRole("button", { name: "Holdings" }).focus();
  await page.keyboard.press("Enter");
  await page.getByRole("button", { name: /Ledger events \(/ }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("row", { name: /2026-06-07/ })).toBeVisible();

  // Undo the mapped import from Import history, by keyboard.
  await nav.getByRole("button", { name: "Imports" }).focus();
  await page.keyboard.press("Enter");
  await page.getByRole("button", { name: /Import history/ }).focus();
  await page.keyboard.press("Enter");
  const importRow = page.getByRole("row", { name: new RegExp(name) });
  await expect(importRow).toContainText("committed");
  await importRow.getByRole("button", { name: "Reverse" }).focus();
  await page.keyboard.press("Enter");
  await expect(importRow.getByRole("button", { name: "Reverse import" })).toBeVisible();
  await importRow.getByRole("button", { name: "Reverse import" }).focus();
  await page.keyboard.press("Enter");
  await expect(importRow).toContainText("reversed");
  await nav.getByRole("button", { name: "Holdings" }).focus();
  await page.keyboard.press("Enter");
  await page.getByRole("button", { name: /Ledger events \(/ }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("row", { name: /2026-06-07/ })).toHaveCount(0);
});

test("shows the tax worksheet for one PAN and switches to another", async ({
  page,
  appServer,
}) => {
  await signInWithCreateSession(appServer, page.context());
  await page.goto(`${appServer.url}/tax`);
  await expect(page.getByLabel("Financial Year")).toBeVisible();
  await page.getByLabel("Financial Year").selectOption(TAX_FY);
  await expect(page.getByRole("heading", { name: /Select a Family Member/ })).toBeVisible();

  const [first, second] = TAX_PEOPLE;
  const firstGain = taxGain(first);
  const firstTax = taxEstimate(first);
  const secondGain = taxGain(second);
  const secondTax = taxEstimate(second);

  await page.getByRole("button", { name: new RegExp(panLabel(first.pan)) }).click();
  const firstRow = page.getByRole("row", { name: new RegExp(first.name) });
  await expect(firstRow).toBeVisible();
  await expect(firstRow).toContainText(inr(firstGain, 2));
  await expect(firstRow).toContainText(`+${inr(firstGain, 2)}`);
  const taxCard = page.getByTestId("estimated-tax-card");
  await expect(taxCard).toContainText(inr(firstTax));
  await expect(page.getByText(second.name)).toHaveCount(0);
  const packLink = page.getByRole("link", { name: /Download tax pack/ });
  await expect(packLink).toBeVisible();
  expect(await packLink.getAttribute("href")).toContain("pan_id=");
  expect(await packLink.getAttribute("href")).not.toMatch(/[A-Za-z]{5}\d{4}[A-Za-z]/);
  await expect(page.getByTestId("tax-pack-status")).toHaveText("Complete");

  await selectPan(page, panLabel(second.pan));
  const secondRow = page.getByRole("row", { name: new RegExp(second.name) });
  await expect(secondRow).toBeVisible();
  await expect(secondRow).toContainText(inr(secondGain, 2));
  await expect(secondRow).toContainText(`+${inr(secondGain, 2)}`);
  await expect(taxCard).toContainText(inr(secondTax));
  await expect(page.getByText(first.name)).toHaveCount(0);
  await expect(page.getByTestId("tax-pack-status")).toHaveText("Complete");

  // A person whose only sale has an unknown cost shows unknown tax as —, never ₹0.
  await selectPan(page, panLabel(UNKNOWN_TAX_PERSON.pan));
  await expect(page.getByText(UNKNOWN_TAX_PERSON.name).first()).toBeVisible();
  await expect(taxCard).toContainText("—");
  await expect(taxCard).not.toContainText("₹0");
  await expect(page.getByTestId("tax-pack-status")).toHaveText("Incomplete: 1 thing missing");
  expect(page.url()).not.toMatch(/[A-Za-z]{5}\d{4}[A-Za-z]/);
});

test.describe("phone width", () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test("shows Overview net worth and Invested Capital at phone width", async ({
    page,
    appServer,
  }) => {
    await signInWithCreateSession(appServer, page.context());
    await page.goto(appServer.url);
    await selectPan(page, panLabel(HOLDING.pan));
    const expectedNetWorth = holdingValue(HOLDING.initialUnits);
    const expectedInvested = holdingCost(HOLDING.initialUnits);
    await expect(page.locator("main h1").first()).toContainText(inr(expectedNetWorth));
    await expect(page.locator("main h1").first()).not.toContainText(inr(expectedNetWorth * 2));
    const investedCard = metricCard(page, "Invested Capital");
    await expect(investedCard).toBeVisible();
    await expect(investedCard).toContainText(inr(expectedInvested));
    await expect(investedCard).not.toContainText(inr(expectedInvested * 2));
    await expect(page.getByRole("navigation", { name: "Mobile navigation" })).toBeVisible();
    await expect(
      page.locator('[role="img"][aria-label*="Chart comparing portfolio performance"] svg')
    ).toBeVisible();
  });
});

test("privacy mode hides amounts on Overview, Holdings and the holding panel", async ({
  page,
  appServer,
}) => {
  await signInWithCreateSession(appServer, page.context());
  await page.goto(appServer.url);
  await selectPan(page, panLabel(HOLDING.pan));
  await expect(metricCard(page, "Invested Capital")).toContainText(
    inr(holdingCost(HOLDING.initialUnits))
  );

  await page.getByRole("button", { name: "Privacy" }).click();
  await expect(page.getByRole("button", { name: "Masked" })).toHaveAttribute(
    "aria-pressed",
    "true"
  );
  await expectNoRupeeAmounts(page);
  await expect(page.getByLabel("amount hidden").first()).toBeVisible();

  await primaryNav(page).getByRole("button", { name: "Holdings" }).click();
  const holdingRow = page.getByRole("row", { name: new RegExp(HOLDING.name) });
  await expect(holdingRow).toBeVisible();
  await expectNoRupeeAmounts(page);
  await expect(page.getByLabel("amount hidden").first()).toBeVisible();
  await holdingRow.click();
  const panel = page.getByRole("complementary", { name: HOLDING.name });
  await expect(panel.getByRole("button", { name: "Record transaction for this holding" })).toBeVisible();
  // The price chart is drawn, but shows no price: units are visible, so a price gives the value away.
  await expect(panel.locator("svg text").filter({ hasText: "₹••••" }).first()).toBeVisible();
  expect(await chartNumbers(panel)).toEqual([]);
  await expectNoRupeeAmounts(page);
});

test("privacy mode hides amounts on the Tax page", async ({ page, appServer }) => {
  await signInWithCreateSession(appServer, page.context());
  await page.goto(`${appServer.url}/tax`);
  await page.getByLabel("Financial Year").selectOption(TAX_FY);
  const [person] = TAX_PEOPLE;
  await page.getByRole("button", { name: new RegExp(panLabel(person.pan)) }).click();
  const taxCard = page.getByTestId("estimated-tax-card");
  await expect(taxCard).toContainText(inr(taxEstimate(person)));
  await page.getByRole("button", { name: "Privacy" }).click();
  await expect(taxCard.getByLabel("amount hidden").first()).toBeVisible();
  for (const amount of [taxGain(person), taxEstimate(person)]) {
    await expect(page.locator("main")).not.toContainText(inr(amount));
  }
});

test("opens the panel to add a transaction", async ({ page, appServer }) => {
  await signInWithCreateSession(appServer, page.context());
  await page.goto(`${appServer.url}/holdings`);
  await page.getByRole("button", { name: "Add transaction / asset" }).click();
  const panel = page.getByRole("complementary", { name: "Add manual transaction or asset" });
  await expect(panel.getByLabel(/Quantity|Units/).first()).toBeVisible();
});

test("opens a holding panel with its values", async ({ page, appServer }) => {
  await signInWithCreateSession(appServer, page.context());
  await page.goto(appServer.url);
  await selectPan(page, panLabel(HOLDING.pan));
  await primaryNav(page).getByRole("button", { name: "Holdings" }).click();
  const holdingRow = page.getByRole("row", { name: new RegExp(HOLDING.name) });
  await expect(holdingRow).toBeVisible();
  await holdingRow.click();
  const panel = page.getByRole("complementary", { name: HOLDING.name });
  await expect(panel).toBeVisible();
  // Each amount beside its own label, so swapped figures can't pass.
  const value = holdingValue(HOLDING.initialUnits);
  const cost = holdingCost(HOLDING.initialUnits);
  const figure = (label: string) => panel.getByText(label, { exact: true }).first().locator("..");
  await expect(figure("Market value")).toHaveText(`Market value${inr(value, 2)}`);
  await expect(figure("Cost basis")).toHaveText(`Cost basis${inr(cost, 2)}`);
  await expect(figure("Unrealized P&L")).toContainText(`+${inr(value - cost, 2)}`);
  await expect.poll(async () => (await chartNumbers(panel)).length).toBeGreaterThan(0);
  await expect(
    panel.getByRole("button", { name: "Record transaction for this holding" })
  ).toBeVisible();
});

test("creates the owner account, signs out and signs back in with a password", async ({
  page,
  appServer,
}) => {
  const username = "e2e-owner";
  const password = "correct-horse-battery-staple-2026";

  await page.goto(appServer.url);
  await expect(page.getByRole("heading", { name: "Create your owner account" })).toBeVisible();
  await page.getByLabel("Username").fill(username);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await page.getByLabel("Confirm password").fill(password);
  await page.getByRole("button", { name: "Create owner account" }).click();
  await expect(page.getByText("Invested Capital")).toBeVisible();
  await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();

  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Unlock your ledger" })).toBeVisible();
  await page.getByLabel("Username").fill(username);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByText("Invested Capital")).toBeVisible();
});

test("loads pages and ECharts only when needed", async ({ page, appServer }) => {
  await signInWithCreateSession(appServer, page.context());
  const requested: string[] = [];
  page.on("request", (request) => {
    if (request.url().includes("/assets/") && request.url().endsWith(".js")) {
      requested.push(new URL(request.url()).pathname);
    }
  });

  await page.goto(`${appServer.url}/reconcile`);
  await expect(
    page.getByRole("heading", { name: "Reconcile statements vs computed ledger" })
  ).toBeVisible();
  expect(requested.some((path) => path.includes("/ReconcilePage-"))).toBe(true);
  expect(requested.some((path) => path.includes("/OverviewPage-"))).toBe(false);
  expect(requested.some((path) => path.includes("/echarts-"))).toBe(false);

  const echartsResponse = page.waitForResponse(
    (res) => res.url().includes("/assets/echarts-") && res.status() === 200
  );
  await primaryNav(page).getByRole("button", { name: "Summary" }).click();
  await echartsResponse;
  await expect(page.getByText("Invested Capital")).toBeVisible();
  expect(requested.some((path) => path.includes("/OverviewPage-"))).toBe(true);
  expect(requested.some((path) => path.includes("/echarts-"))).toBe(true);
});

test("loads every page from the navigation", async ({ page, appServer }) => {
  await signInWithCreateSession(appServer, page.context());
  await page.goto(appServer.url);
  await expect(page.getByText("Invested Capital")).toBeVisible();
  const nav = primaryNav(page);
  const pages: Array<[string, string]> = [
    ["Holdings", "Positions ("],
    ["Quality", "Quality"],
    ["Imports", "Imports"],
    ["Tax", "Tax & Schedule 112A"],
    ["Reconcile", "Reconcile statements vs computed ledger"],
    ["Look-through", "Look-through"],
    ["Settings", "Family & PANs"],
    ["Summary", "Invested Capital"],
  ];
  for (const [button, text] of pages) {
    await nav.getByRole("button", { name: button }).click();
    await expect(page.getByText(text).first()).toBeVisible();
  }
});

test("shows a reload message when a page chunk cannot be loaded", async ({
  page,
  appServer,
}) => {
  await signInWithCreateSession(appServer, page.context());
  await page.goto(appServer.url);
  await expect(page.getByText("Invested Capital")).toBeVisible();

  await page.route("**/assets/*.js", (route) =>
    route.fulfill({ status: 404, contentType: "text/plain", body: "Not found" })
  );
  await primaryNav(page).getByRole("button", { name: "Holdings" }).click();
  const alert = page.getByRole("alert").filter({ hasText: "This page could not be loaded" });
  await expect(alert).toBeVisible();
  await expect(alert.getByRole("button", { name: "Reload page" })).toBeVisible();

  await page.unroute("**/assets/*.js");
  await alert.getByRole("button", { name: "Reload page" }).click();
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
});

test("saves, edits and deletes a share merger from either company's page", async ({
  page,
  appServer,
}) => {
  test.setTimeout(120_000);
  await page.setViewportSize({ width: 1280, height: 800 });
  await signInWithCreateSession(appServer, page.context());
  await page.goto(`${appServer.url}/holdings`);
  await selectPan(page, panLabel(HOLDING.pan));
  const oldRow = page.getByRole("row", { name: new RegExp(HOLDING.name) });
  await expect(oldRow).toBeVisible();
  await oldRow.click();
  let panel = page.getByRole("complementary", { name: HOLDING.name });
  await expect(panel).toBeVisible();

  await panel.getByRole("button", { name: "Add corporate action" }).click();
  const addForm = panel.getByRole("form", { name: "Add corporate action" });
  await expect(addForm).toBeVisible();
  await addForm.getByLabel("What happened").selectOption("MERGER");
  await addForm.getByLabel("New company ISIN").fill("INE000A01099");
  await addForm.getByLabel("New company name").fill("Chavanni E2E Result Ltd");
  await expect(addForm.getByText("What this will do")).toBeVisible();
  const saveAdd = addForm.getByRole("button", { name: "Save corporate action" });
  await expect(saveAdd).toBeEnabled();
  await saveAdd.click();
  await expect(addForm).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);

  const newRow = page.getByRole("row", { name: /Chavanni E2E Result Ltd/ });
  await expect(newRow).toBeVisible();
  await expect(newRow).toContainText(unitsLabel(HOLDING.initialUnits));
  await newRow.click();
  panel = page.getByRole("complementary", { name: "Chavanni E2E Result Ltd" });
  await expect(panel).toBeVisible();
  await expect(panel.getByText(/Merger:/)).toBeVisible();

  await panel.getByRole("button", { name: /^Edit Merger:/ }).click();
  const editForm = panel.getByRole("form", { name: "Edit corporate action" });
  await expect(editForm).toBeVisible();
  await expect(editForm.getByLabel("New company ISIN")).toHaveValue("INE000A01099");
  await expect(editForm.getByLabel("New company name")).toHaveValue("Chavanni E2E Result Ltd");
  await editForm.getByLabel("Old shares").fill("1");
  await editForm.getByLabel("New shares").fill("2");
  await expect(editForm.getByText("What this will do")).toBeVisible();
  const saveEdit = editForm.getByRole("button", { name: "Save changes" });
  await expect(saveEdit).toBeEnabled();
  await saveEdit.click();
  await expect(editForm).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  await expect(newRow).toContainText(unitsLabel(HOLDING.initialUnits * 2));

  await newRow.click();
  panel = page.getByRole("complementary", { name: "Chavanni E2E Result Ltd" });
  await expect(panel).toBeVisible();
  await panel.getByRole("button", { name: /^Delete Merger:/ }).click();
  const confirm = panel.getByRole("group", { name: "Confirm delete" });
  await expect(confirm).toBeVisible();
  const del = confirm.getByRole("button", { name: "Delete", exact: true });
  await expect(del).toBeEnabled();
  await del.click();
  await expect(confirm).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  await expect(newRow).toHaveCount(0);
  await expect(oldRow).toBeVisible();
  await expect(oldRow).toContainText(unitsLabel(HOLDING.initialUnits));
});

test("switching asset filter keeps page state and handles a failed load", async ({
  page,
  appServer,
}) => {
  await disableBackgroundPrefetch(page);
  await signInWithCreateSession(appServer, page.context());
  await page.goto(appServer.url);
  await selectPan(page, panLabel(HOLDING.pan));
  await primaryNav(page).getByRole("button", { name: "Holdings" }).click();
  await expectHoldingRow(page, HOLDING.initialUnits);
  const profitFilter = page.getByRole("button", { name: "In profit", exact: true });
  await profitFilter.click();
  await expect(profitFilter).toHaveAttribute("aria-pressed", "true");

  let mode: "pass" | "hold" | "fail" = "pass";
  let release: (() => void) | null = null;
  let holdStarted: (() => void) | null = null;
  const beginHold = () => {
    mode = "hold";
    return new Promise<void>((resolve) => {
      holdStarted = resolve;
    });
  };
  await page.route("**/api/holdings?*", async (route) => {
    if (mode === "hold") {
      holdStarted?.();
      holdStarted = null;
      await new Promise<void>((resolve) => {
        release = resolve;
      });
    }
    if (mode === "fail") {
      mode = "pass";
      await route.fulfill({
        status: 500,
        contentType: "application/json",
        body: JSON.stringify({ detail: "Simulated failure" }),
      });
      return;
    }
    await route.continue();
  });

  // While the new scope loads, the page and its filters stay put and say what is shown.
  const holdStartedPromise = beginHold();
  await page.getByRole("button", { name: "Stocks", exact: true }).click();
  await holdStartedPromise;
  const staleStatus = page.getByRole("status").filter({ hasText: "Showing" });
  await expect(staleStatus).toBeVisible();
  await expect(staleStatus).toContainText("All");
  await expect(staleStatus).toContainText("Stocks");
  await expect(profitFilter).toHaveAttribute("aria-pressed", "true");
  await expectHoldingRow(page, HOLDING.initialUnits);
  mode = "pass";
  release?.();
  await expect(staleStatus).toHaveCount(0);
  await expect(profitFilter).toHaveAttribute("aria-pressed", "true");
  await expectHoldingRow(page, HOLDING.initialUnits);

  // Keep the Open lots sub-tab across a failed switch: the error replaces the old figures,
  // and Try again restores the page with the chosen sub-tab still open.
  const lotsTab = page.getByRole("button", { name: /Open lots/ });
  await lotsTab.click();
  await expect(lotsTab).toHaveAttribute("aria-pressed", "true");
  mode = "fail";
  const mfResponse = page.waitForResponse(
    (response) =>
      response.url().includes("/api/holdings?") &&
      response.url().includes("bucket=mutual_funds") &&
      response.status() === 200
  );
  await page.getByRole("button", { name: "MFs", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("This page could not be loaded");
  await expect(staleStatus).toHaveCount(0);
  await expect(lotsTab).toBeHidden();
  await expect(page.getByRole("row", { name: new RegExp(HOLDING.name) })).toBeHidden();
  await page.getByRole("button", { name: "Try again" }).click();
  await mfResponse;
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(staleStatus).toHaveCount(0);
  await expect(lotsTab).toBeVisible();
  await expect(lotsTab).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByText("No open lots yet")).toBeVisible();
});

test("switching asset filter clears selected ledger events", async ({ page, appServer }) => {
  await disableBackgroundPrefetch(page);
  await signInWithCreateSession(appServer, page.context());
  await page.goto(appServer.url);
  await selectPan(page, panLabel(HOLDING.pan));
  await primaryNav(page).getByRole("button", { name: "Holdings" }).click();
  await expectHoldingRow(page, HOLDING.initialUnits);
  await page.getByRole("button", { name: /Ledger events/ }).click();
  const checkbox = page.getByRole("checkbox", { name: /Select transaction/ }).first();
  await expect(checkbox).toBeVisible();
  await checkbox.check();
  await expect(checkbox).toBeChecked();

  const stocksResponse = page.waitForResponse(
    (response) =>
      response.url().includes("/api/holdings?") &&
      response.url().includes("bucket=stocks") &&
      response.status() === 200
  );
  await page.getByRole("button", { name: "Stocks", exact: true }).click();
  await stocksResponse;
  await expect(page.getByRole("status").filter({ hasText: "Showing" })).toHaveCount(0);
  await expect(page.getByRole("checkbox", { name: /Select transaction/ }).first()).not.toBeChecked();
});

test("returning to a visited asset filter uses cached data without refetching", async ({
  page,
  appServer,
}) => {
  await disableBackgroundPrefetch(page);
  await signInWithCreateSession(appServer, page.context());
  await page.goto(appServer.url);
  await selectPan(page, panLabel(HOLDING.pan));
  await primaryNav(page).getByRole("button", { name: "Holdings" }).click();
  await expectHoldingRow(page, HOLDING.initialUnits);

  const holdingsRequests: string[] = [];
  page.on("request", (request) => {
    if (request.url().includes("/api/holdings?")) holdingsRequests.push(request.url());
  });

  const stocksResponse = page.waitForResponse(
    (response) =>
      response.url().includes("/api/holdings?") &&
      response.url().includes("bucket=stocks") &&
      response.status() === 200
  );
  await page.getByRole("button", { name: "Stocks", exact: true }).click();
  await stocksResponse;
  await expectHoldingRow(page, HOLDING.initialUnits);
  const afterStocks = holdingsRequests.length;

  await page.getByRole("group", { name: "Asset type" }).getByRole("button", { name: "All" }).click();
  await expectHoldingRow(page, HOLDING.initialUnits);
  await expect(page.getByRole("status").filter({ hasText: "Showing" })).toHaveCount(0);
  await page.waitForTimeout(200);
  expect(holdingsRequests.length).toBe(afterStocks);
});

test("prefetches sibling asset filters in the background", async ({ page, appServer }) => {
  await signInWithCreateSession(appServer, page.context());
  const holdingsRequests: string[] = [];
  page.on("request", (request) => {
    if (request.url().includes("/api/holdings?")) holdingsRequests.push(request.url());
  });
  await page.goto(appServer.url);
  await selectPan(page, panLabel(HOLDING.pan));
  await primaryNav(page).getByRole("button", { name: "Holdings" }).click();
  await expectHoldingRow(page, HOLDING.initialUnits);

  // The idle prefetch warms the other asset filters for this person and tab.
  const stocksRequests = () =>
    holdingsRequests.filter((url) => url.includes("bucket=stocks")).length;
  await expect.poll(() => stocksRequests(), { timeout: 10_000 }).toBeGreaterThan(0);
  const beforeClick = stocksRequests();

  await page.getByRole("button", { name: "Stocks", exact: true }).click();
  await expectHoldingRow(page, HOLDING.initialUnits);
  await expect(page.getByRole("status").filter({ hasText: "Showing" })).toHaveCount(0);
  await page.waitForTimeout(200);
  expect(stocksRequests()).toBe(beforeClick);
});
test("prefetches a bucket on hover and keyboard focus", async ({ page, appServer }) => {
  await signInWithCreateSession(appServer, page.context());
  const holdingsRequests: string[] = [];
  page.on("request", (request) => {
    if (request.url().includes("/api/holdings?")) holdingsRequests.push(request.url());
  });
  await page.goto(appServer.url);
  await selectPan(page, panLabel(HOLDING.pan));
  await primaryNav(page).getByRole("button", { name: "Holdings" }).click();
  await expectHoldingRow(page, HOLDING.initialUnits);
  const bucketGroup = page.getByRole("group", { name: "Asset type" });
  const requestsFor = (bucket: string) =>
    holdingsRequests.filter((url) => url.includes(`bucket=${bucket}`)).length;

  // NPS is not in the idle prefetch set, so hovering it is what warms its data.
  // Leaving before the 100 ms intent delay must cancel the prefetch.
  await bucketGroup.getByRole("button", { name: "NPS", exact: true }).hover();
  await page.mouse.move(5, 5);
  await page.waitForTimeout(300);
  expect(requestsFor("nps")).toBe(0);
  await bucketGroup.getByRole("button", { name: "NPS", exact: true }).hover();
  await expect.poll(() => requestsFor("nps"), { timeout: 5000 }).toBeGreaterThan(0);
  const beforeNpsClick = requestsFor("nps");
  await bucketGroup.getByRole("button", { name: "NPS", exact: true }).click();
  await expect(page.getByText("No holdings yet")).toBeVisible();
  await expect(page.getByRole("status").filter({ hasText: "Showing" })).toHaveCount(0);
  await page.waitForTimeout(200);
  expect(requestsFor("nps")).toBe(beforeNpsClick);

  const fixed = bucketGroup.getByRole("button", { name: "Fixed/Gold", exact: true });
  await fixed.focus();
  await expect.poll(() => requestsFor("fixed_gold"), { timeout: 5000 }).toBeGreaterThan(0);
  const beforeFixedClick = requestsFor("fixed_gold");
  await fixed.click();
  await expect(page.getByText("No holdings yet")).toBeVisible();
  await expect(page.getByRole("status").filter({ hasText: "Showing" })).toHaveCount(0);
  await page.waitForTimeout(200);
  expect(requestsFor("fixed_gold")).toBe(beforeFixedClick);
});
