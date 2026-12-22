import fs from "node:fs";
import path from "node:path";
import type { Locator, Page } from "@playwright/test";
import {
  disposeServer,
  expect,
  signInWithCreateSession,
  startServer,
  test,
  type AppServer,
} from "./fixtures";
import { ONE_PAN } from "./testData";

const FORBIDDEN_TERMS = [
  "sqlite wal",
  "sqlite",
  "dpc9",
  "append ledger event",
  "idempotent",
  "pan routing",
];

async function expectNoTechnicalTerms(page: Page): Promise<void> {
  const text = (await page.locator("main").textContent())?.toLowerCase() ?? "";
  for (const term of FORBIDDEN_TERMS) {
    expect(text, `main screen should not show "${term}"`).not.toContain(term);
  }
}

function primaryNav(page: Page) {
  return page.getByRole("navigation", { name: "Primary" });
}

async function goTab(page: Page, label: string): Promise<void> {
  await primaryNav(page).getByRole("button", { name: label }).click();
}

async function expectMainReady(page: Page): Promise<void> {
  await expect(page.locator("main")).toBeVisible();
  await expect(page.locator("main").getByRole("heading").first()).toBeVisible();
}

async function expectSampleBanner(page: Page): Promise<Locator> {
  const banner = page.getByRole("status", { name: "Sample data" });
  await expect(banner).toBeVisible();
  await expect(banner.getByRole("button", { name: "Leave", exact: true })).toBeVisible();
  return banner;
}

let emptyServer: AppServer;
let onePanServer: AppServer;
let twoPanServer: AppServer;

test.beforeAll(async () => {
  emptyServer = await startServer({ dataset: "empty" });
  onePanServer = await startServer({ dataset: "one_pan" });
  twoPanServer = await startServer({ dataset: "two_pan" });
});

test.afterAll(async () => {
  for (const server of [emptyServer, onePanServer, twoPanServer]) {
    if (!server) continue;
    try {
      server.assertNoOutside("during the shared browser servers");
    } finally {
      await disposeServer(server);
    }
  }
});

test("empty database: every page renders a neutral empty state", async ({ page }) => {
  await signInWithCreateSession(emptyServer, page.context());
  await page.goto(emptyServer.url);

  // First screen offers the two documented starting choices and links to the CAS sources.
  await expectMainReady(page);
  await expect(page.getByRole("button", { name: "Import statements" }).first()).toBeVisible();
  await expect(page.getByRole("button", { name: "Explore with sample data" })).toBeVisible();
  await expect(page.locator('a[href*="camsonline"]')).toBeVisible();
  await expect(page.locator('a[href*="kfintech"]')).toBeVisible();
  await expect(page.locator('a[href*="mfcentral"]')).toBeVisible();
  await expectNoTechnicalTerms(page);

  await goTab(page, "Holdings");
  await expectMainReady(page);
  await page.getByRole("button", { name: /Open lots \(0\)/ }).click();
  await expectMainReady(page);
  await page.getByRole("button", { name: /Ledger events \(0\)/ }).click();
  await expectMainReady(page);
  await expectNoTechnicalTerms(page);

  await goTab(page, "Quality");
  await expectMainReady(page);
  await expect(page.getByRole("link", { name: "Import statements" })).toBeVisible();
  await expectNoTechnicalTerms(page);

  await goTab(page, "Look-through");
  await expectMainReady(page);
  await expectNoTechnicalTerms(page);

  await goTab(page, "Imports");
  await expectMainReady(page);
  await page.getByRole("button", { name: /Import history \(0\)/ }).click();
  await expectMainReady(page);
  await page.getByRole("button", { name: "Auto-sync & backups" }).click();
  await expectMainReady(page);
  await expectNoTechnicalTerms(page);

  await goTab(page, "Reconcile");
  await expectMainReady(page);
  await expectNoTechnicalTerms(page);

  await goTab(page, "Tax");
  await expectMainReady(page);
  await page.getByRole("button", { name: "Tax harvesting" }).click();
  await expectMainReady(page);
  await page.getByRole("button", { name: /Dividends & Interest/ }).click();
  await expectMainReady(page);
  await expectNoTechnicalTerms(page);

  await goTab(page, "Settings");
  await expect(page.getByRole("button", { name: "Family & PANs" })).toBeVisible();
  await expectMainReady(page);
  await page.getByRole("button", { name: "Security & Secrets" }).click();
  await expectMainReady(page);
  await expectNoTechnicalTerms(page);
});

test("one PAN: every page loads and Tax selects the only person automatically", async ({ page }) => {
  await signInWithCreateSession(onePanServer, page.context());
  await page.goto(onePanServer.url);
  await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();
  // The family view stays available where it exists.
  const scope = page.getByLabel("PAN scope");
  await expect(scope).toHaveValue("");
  await expect(scope.locator("option", { hasText: "Family (All PANs)" })).toHaveCount(1);
  await expect(scope.locator("option", { hasText: ONE_PAN.pan.slice(-4) })).toHaveCount(1);
  await expectMainReady(page);
  await expectNoTechnicalTerms(page);

  await goTab(page, "Holdings");
  const row = page.getByRole("row", { name: new RegExp(ONE_PAN.name) });
  await expect(row).toBeVisible();
  await expect(row).toContainText("5.00");
  await page.getByRole("button", { name: /Open lots \(/ }).click();
  await expect(page.getByText(ONE_PAN.name).first()).toBeVisible();
  await page.getByRole("button", { name: /Ledger events \(/ }).click();
  await expect(page.getByRole("row", { name: new RegExp(ONE_PAN.buyDate) })).toBeVisible();
  await expectNoTechnicalTerms(page);

  await goTab(page, "Quality");
  await expectMainReady(page);
  await expectNoTechnicalTerms(page);

  await goTab(page, "Look-through");
  await expectMainReady(page);
  await expectNoTechnicalTerms(page);

  await goTab(page, "Imports");
  await expectMainReady(page);
  await page.getByRole("button", { name: /Import history \(1\)/ }).click();
  await expect(page.getByRole("row", { name: /one-pan\.csv/ })).toBeVisible();
  await expectNoTechnicalTerms(page);

  await goTab(page, "Reconcile");
  await expectMainReady(page);
  expect((await page.locator("main").textContent())?.toLowerCase()).not.toContain("dpc9");

  await goTab(page, "Tax");
  await expectMainReady(page);
  await page.getByLabel("Financial Year").selectOption("2025-26");
  const saleRow = page.getByRole("row", { name: new RegExp(ONE_PAN.name) });
  await expect(saleRow).toBeVisible();
  await expect(page.getByLabel("PAN scope")).not.toHaveValue("");
  await expectNoTechnicalTerms(page);
  // The asset-type filter narrows the rows for the whole PAN.
  await page.getByRole("button", { name: "Fixed/Gold", exact: true }).first().click();
  await expect(saleRow).toHaveCount(0);
  await page.getByRole("button", { name: "All", exact: true }).first().click();
  await expect(saleRow).toBeVisible();

  await goTab(page, "Settings");
  await expect(page.getByRole("button", { name: "Family & PANs" })).toBeVisible();
  await expect(page.getByRole("cell", { name: new RegExp(ONE_PAN.account) })).toBeVisible();
});

test("two PANs: every page loads and Tax keeps the family picker", async ({ page }) => {
  await signInWithCreateSession(twoPanServer, page.context());
  await page.goto(twoPanServer.url);
  const scope = page.getByLabel("PAN scope");
  await expect(scope).toHaveValue("");
  await expect(scope.locator("option")).toHaveCount(3);
  await expectMainReady(page);
  await expectNoTechnicalTerms(page);

  await goTab(page, "Holdings");
  await expect(page.getByRole("row").filter({ hasText: /HDFCBANK|HDFC Bank/ }).first()).toBeVisible();
  await expectNoTechnicalTerms(page);

  await goTab(page, "Quality");
  await expectMainReady(page);
  await expectNoTechnicalTerms(page);

  await goTab(page, "Look-through");
  await expectMainReady(page);
  await expectNoTechnicalTerms(page);

  await goTab(page, "Imports");
  await expectMainReady(page);
  await page.getByRole("button", { name: /Import history \(/ }).click();
  await expect(page.getByRole("row", { name: /cams_kfintech_family_cas\.pdf/ })).toBeVisible();
  await expectNoTechnicalTerms(page);

  await goTab(page, "Reconcile");
  await expectMainReady(page);
  await expectNoTechnicalTerms(page);

  await goTab(page, "Tax");
  await expectMainReady(page);
  const pickerButtons = page.locator("main button").filter({ hasText: /View FY .* tax worksheet/ });
  await expect(pickerButtons).toHaveCount(2);
  await pickerButtons.first().click();
  await expectMainReady(page);
  await page.getByLabel("Financial Year").selectOption("2025-26");
  await expect(page.locator("main").getByText(/\d/).first()).toBeVisible();
  await expectNoTechnicalTerms(page);

  await goTab(page, "Settings");
  await expect(page.getByRole("button", { name: "Family & PANs" })).toBeVisible();
  await expect(page.getByRole("cell", { name: "Aarav (Primary)", exact: true })).toBeVisible();
  await expect(page.getByRole("cell", { name: "Meera (Spouse)", exact: true })).toBeVisible();
});

test("sample mode is separate, labelled on every page, opens in two tabs and leaves in one click", async ({
  page,
  context,
}) => {
  await signInWithCreateSession(emptyServer, page.context());
  await page.goto(emptyServer.url);
  await expectMainReady(page);
  const realPansBefore = emptyServer.runCli(["pans"]);
  expect(realPansBefore).toContain("No PANs yet");

  await page.getByRole("button", { name: "Explore with sample data" }).click();
  await expectSampleBanner(page);
  await expectMainReady(page);
  await expectNoTechnicalTerms(page);
  const syncFeeds = page.getByRole("button", { name: "Sync feeds" });
  await expect(syncFeeds).toBeDisabled();
  await expect(syncFeeds).toHaveAttribute("title", "Not available with sample data");

  // The same sign-in keeps working and the real installation still has no PANs.
  expect(emptyServer.runCli(["pans"])).toContain("No PANs yet");
  expect(emptyServer.runCli(["--sample", "pans"])).not.toContain("No PANs yet");
  expect(fs.existsSync(path.join(emptyServer.temp.root, "data", "sample", "chavanni.db"))).toBe(true);

  const pages = ["Holdings", "Quality", "Look-through", "Imports", "Reconcile", "Tax", "Settings", "Summary"];
  for (const button of pages) {
    await goTab(page, button);
    await expectMainReady(page);
    await expectSampleBanner(page);
    await expectNoTechnicalTerms(page);
  }

  // A second tab follows the same mode and returns to real data when the first leaves.
  const second = await context.newPage();
  await second.goto(emptyServer.url);
  await expectSampleBanner(second);
  await expect(second.getByText("Invested Capital")).toBeVisible();

  await page.getByRole("button", { name: "Leave", exact: true }).click();
  await expectMainReady(page);
  await expect(page.getByRole("status", { name: "Sample data" })).toHaveCount(0);
  await second.bringToFront();
  await second.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(second.getByRole("status", { name: "Sample data" })).toHaveCount(0, { timeout: 15_000 });
  await expect(second.locator("main").getByRole("heading").first()).toBeVisible({ timeout: 15_000 });
  expect(fs.existsSync(path.join(emptyServer.temp.root, "data", "sample"))).toBe(false);
  expect(emptyServer.runCli(["pans"])).toContain("No PANs yet");
  await second.close();

  emptyServer.assertNoOutside("during sample mode");
});
