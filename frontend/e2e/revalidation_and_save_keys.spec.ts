import type { Page } from "@playwright/test";
import {
  disposeServer,
  expect,
  signInWithCreateSession,
  startServer,
  test,
  type AppServer,
} from "./fixtures";

let server: AppServer;

test.beforeAll(async () => {
  server = await startServer({ dataset: "default" });
});

test.afterAll(async () => {
  if (!server) return;
  try {
    server.assertNoOutside("during revalidation browser checks");
  } finally {
    await disposeServer(server);
  }
});

async function open(page: Page, path: string): Promise<void> {
  await signInWithCreateSession(server, page.context());
  await page.goto(`${server.url}${path}`);
}

test("opening every page normally shows no alert", async ({ page }) => {
  test.setTimeout(180_000);
  await page.setViewportSize({ width: 1280, height: 900 });
  await open(page, "/overview");
  const pages: Array<[string, () => Promise<void>]> = [
    ["/overview", async () => { await expect(page.getByText("Invested Capital")).toBeVisible(); }],
    ["/holdings", async () => { await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible(); }],
    ["/health", async () => { await expect(page.getByRole("heading", { name: "Quality" }).first()).toBeVisible(); }],
    ["/tax", async () => { await expect(page.getByRole("heading", { name: "Tax & Schedule 112A" })).toBeVisible(); }],
    ["/inbox", async () => { await expect(page.getByRole("heading", { name: "Imports" })).toBeVisible(); }],
    ["/reconcile", async () => { await expect(page.locator("main h1").first()).toBeVisible(); }],
    ["/overlap", async () => { await expect(page.getByRole("heading", { name: "Look-through", exact: true })).toBeVisible(); }],
    ["/settings", async () => { await expect(page.getByRole("heading", { name: "Add or rename family PAN" })).toBeVisible(); }],
  ];
  for (const [path, ready] of pages) {
    await page.goto(`${server.url}${path}`);
    await ready();
    await page.waitForTimeout(450);
    await expect(page.getByRole("alert"), `${path} should show no error alert`).toHaveCount(0);
  }
});

test("a Commit click during Preview diff is never remembered after a PAN change", async ({ page }) => {
  test.setTimeout(120_000);
  await page.setViewportSize({ width: 1280, height: 900 });
  await open(page, "/inbox");
  await expect(page.getByRole("heading", { name: "Imports" })).toBeVisible();
  const commits: string[] = [];
  page.on("request", (req) => {
    if (req.url().endsWith("/api/imports/commit")) commits.push(req.method());
  });
  const csv = [
    "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees",
    "E2E-NEW-ACCOUNT,QQQQQ1111Q,equity,INE009A01021,NEWCO,New First Click Ltd,BUY,2025-01-10,1,100,100,0",
    "",
  ].join("\n");
  await page.locator('input[type="file"]').setInputFiles({
    name: "review-two-tabs.csv",
    mimeType: "text/csv",
    buffer: Buffer.from(csv),
  });
  let previews = 0;
  await page.route("**/api/imports/preview", async (route) => {
    previews += 1;
    if (previews >= 2) await new Promise((resolve) => setTimeout(resolve, 700));
    await route.continue();
  });
  await page.getByRole("button", { name: "Preview diff" }).click();
  await expect(page.getByRole("heading", { name: /Diff preview: review-two-tabs\.csv/ })).toBeVisible();
  // Press Preview diff again, then try the button while it reads. It is disabled and says
  // there is nothing to commit yet, with the reason on screen.
  await page.getByRole("button", { name: "Preview diff" }).click();
  const blocked = page.getByRole("button", { name: "Nothing to commit yet" });
  await expect(blocked).toBeDisabled();
  await expect(page.getByText("Waiting for the preview to finish.")).toBeVisible();
  await blocked.evaluate((el) => (el as HTMLButtonElement).click());
  await expect(page.getByRole("button", { name: /Commit 1 transaction/ })).toBeEnabled();
  // Change the PAN and leave it; the re-preview must never commit by itself.
  const panInput = page.getByLabel(/^PAN for /).first();
  await panInput.focus();
  await page.keyboard.press("Control+a");
  await page.keyboard.type("AAAAA1111A");
  await page.keyboard.press("Tab");
  await expect(page.getByText("Waiting for the preview to finish.")).toBeVisible();
  await page.waitForTimeout(1200);
  expect(commits).toEqual([]);
  await expect(page.getByText(/Committed \d+ file/)).toHaveCount(0);
  await page.unroute("**/api/imports/preview");
});

test("a failed refresh hides old figures after a scope change and shows a Try again banner on the same scope", async ({
  page,
}) => {
  test.setTimeout(180_000);
  await page.setViewportSize({ width: 1280, height: 900 });
  await open(page, "/overview");
  await expect(page.getByText("Invested Capital")).toBeVisible();
  const scope = page.getByLabel("PAN scope");
  const aarav = await scope.locator("option").nth(1).getAttribute("value");
  expect(aarav).toBeTruthy();
  await page.route("**/api/**", (route) => route.abort());
  await scope.selectOption(aarav as string);
  await expect(page.getByRole("heading", { name: "Chavanni can't be reached" })).toBeVisible();
  await expect(page.getByText("Invested Capital")).toBeHidden();
  const retry = page.getByRole("button", { name: "Try again" });
  await expect(retry).toBeVisible();
  await page.unroute("**/api/**");
  await retry.click();
  await expect(page.getByText("Invested Capital")).toBeVisible();
  await expect(page.getByRole("heading", { name: "Chavanni can't be reached" })).toHaveCount(0);
  await expect(scope).toHaveValue(aarav as string);

  // Same scope, after a save whose refresh fails: bar stays visible with the old figures.
  await page.goto(`${server.url}/holdings`);
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  await page.route("**/api/holdings**", (route) => route.abort());
  await page.getByRole("button", { name: "Add transaction / asset" }).click();
  const panel = page.getByRole("complementary", { name: "Add manual transaction or asset" });
  await expect(panel).toBeVisible();
  const accountSelect = panel.locator("select").filter({
    has: page.locator("option", { hasText: "Account by name, or a new one" }),
  });
  await accountSelect.selectOption({ index: 1 });
  await panel.getByLabel("Instrument name").fill("Refresh Fail Ltd");
  await panel.getByLabel("Price / NAV").fill("100");
  await panel.getByRole("button", { name: "Save transaction" }).click();
  await expect(page.getByRole("status").filter({ hasText: /^Saved in / })).toBeVisible();
  const banner = page.getByRole("alert").filter({ hasText: /Showing figures from the last successful load/ });
  await expect(banner).toBeVisible();
  await expect(banner.getByRole("button", { name: "Try again" })).toBeVisible();
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  await page.unroute("**/api/holdings**");
  await banner.getByRole("button", { name: "Try again" }).click();
  await expect(page.getByRole("alert").filter({ hasText: /Showing figures from the last successful load/ })).toHaveCount(0);
  await expect(page.locator("table.cv-ledger-table").getByText("Refresh Fail Ltd").first()).toBeVisible();
});

test("Tab reaches every control in the holding panel with an unknown cost", async ({ page }) => {
  test.setTimeout(120_000);
  await page.setViewportSize({ width: 1280, height: 900 });
  await open(page, "/holdings");
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  const holding = await page.evaluate(async () => {
    const res = await fetch("/api/holdings");
    const rows = (await res.json()) as Array<{
      name: string;
      cost_basis: string | null;
      quality?: { reasons?: Array<{ code?: string }> };
    }>;
    return (
      rows.find((h) => (h.quality?.reasons ?? []).some((r) => r.code === "cost_unknown")) ??
      rows.find((h) => h.cost_basis === null)
    );
  });
  expect(holding).toBeTruthy();
  const row = page.locator("table.cv-ledger-table tbody tr[tabindex]").filter({ hasText: holding!.name }).first();
  await row.focus();
  await page.keyboard.press("Enter");
  const panel = page.getByRole("complementary", { name: holding!.name });
  await expect(panel).toBeVisible();
  await expect(panel.getByRole("button", { name: "Record transaction for this holding" })).toBeVisible();
  const sel =
    'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
  const count = await panel.locator(sel).evaluateAll((els) => {
    const visible = (el: Element) => {
      if (el.closest(".sr-only")) return false;
      const r = el.getBoundingClientRect();
      const s = getComputedStyle(el);
      return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden";
    };
    const shown = els.filter(visible);
    shown.forEach((el, i) => el.setAttribute("data-panel-tab", String(i)));
    return shown.length;
  });
  expect(count).toBeGreaterThan(5);
  let reachedLast = false;
  const seen = new Set<number>();
  const firstId = await page.evaluate(() => document.activeElement?.getAttribute("data-panel-tab") ?? null);
  if (firstId !== null) seen.add(Number(firstId));
  for (let i = 0; i < count * 4 + 80; i += 1) {
    await page.keyboard.press("Tab");
    const info = await page.evaluate(() => {
      const el = document.activeElement as HTMLElement | null;
      const tip = el?.closest('[role="tooltip"]') ?? null;
      return {
        id: el?.getAttribute("data-panel-tab") ?? null,
        inTip: !!tip,
      };
    });
    if (info.inTip) {
      // The link inside an explanation is focusable; next Tab continues past it.
      continue;
    }
    if (info.id !== null) {
      seen.add(Number(info.id));
      if (Number(info.id) === count - 1) reachedLast = true;
    }
    if (reachedLast) break;
  }
  expect(reachedLast).toBe(true);
  expect(seen.size).toBeGreaterThan(count - 1);
});


test("the ISIN link button confirms a link and reloads Quality", async ({ page }) => {
  test.setTimeout(120_000);
  await page.setViewportSize({ width: 1280, height: 900 });
  await open(page, "/holdings");
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  const oldIsin = "INE123A01012";
  const newIsin = "INE124A01010";
  const created = { oldId: 1, newId: 2 };
  let posted: Record<string, unknown> | null = null;
  await page.route("**/api/corporate-actions", async (route) => {
    if (route.request().method() === "POST") {
      posted = JSON.parse(route.request().postData() || "{}") as Record<string, unknown>;
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ id: 99, status: "saved" }) });
      return;
    }
    await route.continue();
  });
  const baseHealth = (await page.evaluate(async () => {
    const res = await fetch("/api/data-health");
    return (await res.json()) as Record<string, unknown>;
  })) as Record<string, unknown>;
  let inject = true;
  await page.route("**/api/data-health*", async (route) => {
    if (!inject) {
      await route.continue();
      return;
    }
    const body = structuredClone(baseHealth);
    const linkPath =
      `/holdings?isin_link_old=${oldIsin}&isin_link_old_id=${created.oldId}` +
      `&isin_link_new=${newIsin}&isin_link_new_id=${created.newId}` +
      `&isin_link_new_name=${encodeURIComponent("ISIN Link Test Ltd")}&isin_link_on=2026-12-18`;
    body.items = [
      ...((body.items as unknown[]) ?? []),
      {
        key: "isin-link-browser",
        category: "holding",
        code: "isin_link_suggestion",
        label: "Suggested ISIN link",
        state: "incomplete",
        subject: "ISIN Link Test Ltd",
        subject_kind: "instrument",
        instrument_id: created.oldId,
        count: 1,
        value: "100.00",
        value_unknown: false,
        explanation: "A share with a new ISIN now appears in the price file.",
        detail: "Link the old ISIN to the new instrument if this is an ISIN change.",
        link_path: linkPath,
        link_label: "Link old ISIN to new",
      },
    ];
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.goto(`${server.url}/health`);
  await expect(page.getByRole("heading", { name: "Quality" })).toBeVisible();
  await page.getByRole("button", { name: "Link old ISIN to new" }).click();
  await expect(page.getByRole("group", { name: "Confirm ISIN link" })).toBeVisible();
  inject = false;
  await page.getByRole("button", { name: "Confirm link" }).click();
  await expect(page.getByRole("button", { name: "Link old ISIN to new" })).toHaveCount(0);
  expect(posted).toMatchObject({
    action_kind: "ISIN_CHANGE",
    new_isin: newIsin,
    new_instrument_id: created.newId,
  });
  expect(typeof posted?.save_key).toBe("string");
});

test("one manual form open in two tabs saves one entry per tab with different keys", async ({ browser, page }) => {
  test.setTimeout(120_000);
  await page.setViewportSize({ width: 1280, height: 900 });
  await open(page, "/holdings");
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  const page2 = await page.context().newPage();
  await page2.setViewportSize({ width: 1280, height: 900 });
  await page2.goto(`${server.url}/holdings`);
  await expect(page2.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  const keys: string[] = [];
  for (const p of [page, page2]) {
    p.on("request", (req) => {
      if (req.url().endsWith("/api/manual-events") && req.method() === "POST") {
        try {
          const body = JSON.parse(req.postData() || "{}") as { save_key?: string };
          if (body.save_key) keys.push(body.save_key);
        } catch {
          // ignore
        }
      }
    });
  }
  const unitsOf = async (p: Page) =>
    await p.evaluate(async () => {
      const res = await fetch("/api/holdings");
      const rows = (await res.json()) as Array<{ name: string; units: string }>;
      return Number(rows.find((h) => h.name === "Infosys Ltd")?.units ?? "0");
    });
  const beforeUnits = await unitsOf(page);
  for (const [idx, p] of [page, page2].entries()) {
    await p.getByRole("button", { name: "Add transaction / asset" }).click();
    const panel = p.getByRole("complementary", { name: "Add manual transaction or asset" });
    await expect(panel).toBeVisible();
    const accountSelect = panel.locator("select").filter({
      has: p.locator("option", { hasText: "Account by name, or a new one" }),
    });
    await accountSelect.selectOption({ index: 1 });
    await panel.getByLabel("Instrument name").fill("Infosys Ltd");
    await panel.getByLabel("ISIN").fill("INE009A01021");
    await panel.getByLabel("Ticker").fill("INFY");
    await panel.getByLabel("Price / NAV").fill("100");
    await panel.getByRole("button", { name: "Save transaction" }).click();
    await expect(panel).toHaveCount(0, { timeout: 15_000 });
    await expect(p.getByRole("status").filter({ hasText: /^Saved in / })).toBeVisible();
    if (idx === 0) await p.waitForTimeout(100);
  }
  await page2.close();
  expect(keys.length).toBeGreaterThanOrEqual(2);
  const unique = new Set(keys);
  expect(unique.size).toBe(keys.length);
  expect(await unitsOf(page)).toBe(beforeUnits + 2);
});

test("a PAN glued inside a file name is masked in the upload list and preview", async ({ page }) => {
  test.setTimeout(120_000);
  await page.setViewportSize({ width: 1280, height: 900 });
  await open(page, "/inbox");
  await expect(page.getByRole("heading", { name: "Imports" })).toBeVisible();
  const csv = [
    "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees",
    "MASK-FILE-ACCT,QQQQQ1111Q,equity,INE009A01021,NEWCO,Masking Ltd,BUY,2025-01-10,1,100,100,0",
    "",
  ].join("\n");
  await page.locator('input[type="file"]').setInputFiles({
    name: "idAAAPZ5454Q01011990.csv",
    mimeType: "text/csv",
    buffer: Buffer.from(csv),
  });
  const queue = page.getByText(/Queued files/).locator("..").locator("..");
  await expect(queue).toBeVisible();
  await expect(queue.getByText(/id••••••454Q01011990\.csv/).first()).toBeVisible();
  await expect(page.locator("body")).not.toContainText("AAAPZ5454Q");
  await page.getByRole("button", { name: "Preview diff" }).click();
  await expect(page.getByRole("heading", { name: /Diff preview: id••••••454Q01011990\.csv/ })).toBeVisible();
  await expect(page.locator("body")).not.toContainText("AAAPZ5454Q");
});

test("new person, lost answer, data refresh, save again adds one purchase", async ({ page }) => {
  test.setTimeout(120_000);
  await page.setViewportSize({ width: 1500, height: 900 });
  await open(page, "/holdings");
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  let manualPosts = 0;
  await page.route("**/api/manual-events", async (route) => {
    if (route.request().method() !== "POST") {
      await route.continue();
      return;
    }
    manualPosts += 1;
    if (manualPosts === 1) {
      await route.fetch();
      await route.abort("failed");
      return;
    }
    await route.continue();
  });
  await page.route("**/api/jobs/sync-all/run", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ summary: {} }) })
  );
  await page.getByRole("button", { name: "Add transaction / asset" }).click();
  const panel = page.getByRole("complementary", { name: "Add manual transaction or asset" });
  await expect(panel).toBeVisible();
  const panSelect = panel.getByLabel("Owner PAN");
  await panSelect.selectOption("__custom__");
  await panel.getByLabel("Owner PAN").fill("QQQQQ1111Q");
  await panel.getByLabel("Instrument name").fill("New Person Ltd");
  await panel.getByLabel("Price / NAV").fill("100");
  await panel.getByRole("button", { name: "Save transaction" }).click();
  await expect(panel.getByText(/may already be saved/)).toBeVisible();
  // Refresh all app data while the form stays open beside the page (non-modal at 1500px).
  await page.keyboard.press("Control+k");
  await page.getByRole("dialog").getByRole("button", { name: /Sync feeds/ }).click();
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  await expect(panel).toBeVisible();
  await panel.getByRole("button", { name: "Save transaction" }).click();
  await expect(panel).toHaveCount(0, { timeout: 15_000 });
  await expect(page.getByRole("status").filter({ hasText: /^Saved in / })).toBeVisible();
  const holdings = await page.evaluate(async () => {
    const res = await fetch("/api/holdings");
    return (await res.json()) as Array<{ name: string; units: string }>;
  });
  const row = holdings.find((h) => h.name === "New Person Ltd");
  expect(row?.units).toBe("1.0000");
});
