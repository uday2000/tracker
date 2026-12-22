import type { Page } from "@playwright/test";
import {
  disposeServer,
  expect,
  signInWithCreateSession,
  startServer,
  test,
  type AppServer,
} from "./fixtures";
import { HOLDING } from "./testData";

let server: AppServer;

test.beforeAll(async () => {
  server = await startServer({ dataset: "default" });
});

test.afterAll(async () => {
  if (!server) return;
  try {
    server.assertNoOutside("during phone layout browser tests");
  } finally {
    await disposeServer(server);
  }
});

async function openApp(page: Page, path: string): Promise<void> {
  await signInWithCreateSession(server, page.context());
  await page.goto(`${server.url}${path}`);
}

test("manual entry says which account the entry went to", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 850 });
  await openApp(page, "/holdings");
  await page.getByRole("button", { name: "Add transaction / asset" }).click();
  const panel = page.getByRole("complementary", { name: "Add manual transaction or asset" });
  await expect(panel).toBeVisible();
  const accountSelect = panel.locator("select").filter({
    has: page.locator("option", { hasText: "Account by name, or a new one" }),
  });
  const zerodha = accountSelect.locator("option", { hasText: "Zerodha" }).first();
  const zerodhaValue = await zerodha.getAttribute("value");
  expect(zerodhaValue).toBeTruthy();
  await accountSelect.selectOption(zerodhaValue as string);
  await panel.getByLabel("Instrument name").fill("Batch 5 Manual Entry Ltd");
  await panel.getByLabel("Price / NAV").fill("100");
  await panel.getByRole("button", { name: "Save transaction" }).click();
  await expect(panel).toHaveCount(0);
  const status = page.getByRole("status").filter({ hasText: /^Saved in / });
  await expect(status).toBeVisible();
  await expect(status).toContainText("Saved in Zerodha · ZRD-AARAV-01");
});


test("at 390px the holding Transactions delete button stays in view without sideways scroll", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openApp(page, "/holdings");
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  await page
    .getByTestId("holdings-cards")
    .getByRole("button", { name: `View details for ${HOLDING.name}` })
    .click();
  const panel = page.getByRole("complementary", { name: HOLDING.name });
  await expect(panel).toBeVisible();
  const table = panel.locator('table:has(thead th:has-text("Action"))').first();
  const actionHeader = table.getByRole("columnheader", { name: "Action" });
  await actionHeader.scrollIntoViewIfNeeded();
  const wrapper = table.locator("xpath=..");
  const dims = await wrapper.evaluate((el) => ({
    scrollWidth: el.scrollWidth,
    clientWidth: el.clientWidth,
  }));
  expect(dims.scrollWidth).toBeLessThanOrEqual(dims.clientWidth + 1);
  const del = panel.getByRole("button", { name: /^Delete transaction/ }).first();
  await del.scrollIntoViewIfNeeded();
  const box = await wrapper.boundingBox();
  const buttonBox = await del.boundingBox();
  expect(box).not.toBeNull();
  expect(buttonBox).not.toBeNull();
  if (box && buttonBox) {
    expect(buttonBox.x).toBeGreaterThanOrEqual(box.x - 1);
    expect(buttonBox.x + buttonBox.width).toBeLessThanOrEqual(box.x + box.width + 1);
    expect(buttonBox.y).toBeGreaterThanOrEqual(box.y - 1);
    expect(buttonBox.y + buttonBox.height).toBeLessThanOrEqual(box.y + box.height + 1);
  }
  const edit = panel.getByRole("button", { name: /^Edit transaction/ }).first();
  for (const button of [edit, del]) {
    const size = await button.boundingBox();
    expect(size).not.toBeNull();
    if (size) {
      expect(size.width).toBeGreaterThanOrEqual(24);
      expect(size.height).toBeGreaterThanOrEqual(24);
    }
  }
});

for (const width of [390, 1280]) test(`Transactions fit at ${width}px for every sample holding`, async ({ page }) => {
  test.setTimeout(180_000);
  await page.setViewportSize({ width, height: 844 });
  await openApp(page, "/holdings");
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  const holdings = (await page.evaluate(async () => {
    const res = await fetch("/api/holdings");
    return (await res.json()) as Array<{ instrument_id: number; name: string }>;
  })).slice(0, 30);
  expect(holdings.length).toBeGreaterThanOrEqual(5);
  for (const h of holdings) {
    if (width < 1024) {
      await page.getByRole("button", { name: `View details for ${h.name}` }).first().click();
    } else {
      const row = page
        .locator("table.cv-ledger-table tbody tr[tabindex]")
        .filter({ hasText: h.name })
        .first();
      await row.focus();
      await page.keyboard.press("Enter");
    }
    const panel = page.getByRole("complementary", { name: h.name });
    await expect(panel).toBeVisible();
    const table = panel.locator('table:has(thead th:has-text("Action"))').first();
    if (await table.count()) {
      await table.getByRole("columnheader", { name: "Action" }).scrollIntoViewIfNeeded();
      const dims = await table.locator("xpath=..").evaluate((el) => ({
        scrollWidth: el.scrollWidth,
        clientWidth: el.clientWidth,
        cells: Array.from(el.querySelectorAll("thead th")).map((th) => ({
          text: th.textContent,
          width: Math.round(th.getBoundingClientRect().width),
        })),
      }));
      expect(dims.scrollWidth, JSON.stringify({ name: h.name, ...dims })).toBeLessThanOrEqual(
        dims.clientWidth + 1
      );
    }
    await page.keyboard.press("Escape");
    await expect(panel).toHaveCount(0);
  }
});

test("resizing across 1500px keeps focus, even in a form field, and Esc returns it to the row", async ({
  page,
}) => {
  test.setTimeout(120_000);
  await page.setViewportSize({ width: 1500, height: 900 });
  await openApp(page, "/holdings");
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  const table = page
    .locator("table.cv-ledger-table")
    .filter({ has: page.getByRole("columnheader", { name: "Unrealized P&L" }) })
    .first();
  const row = table.locator("tbody tr").first();
  await row.focus();
  await page.keyboard.press("Enter");
  const panel = page.locator("aside.cv-panel-slide");
  await expect(
    panel.getByRole("button", { name: "Add corporate action" })
  ).toBeVisible();
  await panel.getByRole("button", { name: "Add corporate action" }).click();
  const form = panel.getByRole("form", { name: "Add corporate action" });
  const field = form.getByLabel(/^(New shares|New units)( received)?$/).first();
  await field.focus();
  await expect(field).toBeFocused();
  await page.setViewportSize({ width: 1200, height: 900 });
  await expect(field).toBeFocused();
  await page.setViewportSize({ width: 1500, height: 900 });
  await expect(field).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  expect(await row.evaluate((el) => el === document.activeElement)).toBe(true);
});

test("opening a second row with the keyboard and pressing Esc returns focus to the second row", async ({
  page,
}) => {
  test.setTimeout(120_000);
  await page.setViewportSize({ width: 1600, height: 900 });
  await openApp(page, "/holdings");
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  const table = page
    .locator("table.cv-ledger-table")
    .filter({ has: page.getByRole("columnheader", { name: "Unrealized P&L" }) })
    .first();
  const rows = table.locator("tbody tr");
  expect(await rows.count()).toBeGreaterThan(1);
  const first = rows.nth(0);
  const second = rows.nth(1);
  const secondName =
    (await second.locator("td").first().locator("span.truncate").first().textContent())?.trim() ||
    "";
  await first.focus();
  await page.keyboard.press("Enter");
  const panel = page.getByRole("complementary", { name: secondName });
  await expect(
    page.getByRole("complementary").filter({ has: page.getByRole("button", { name: "Add corporate action" }) })
  ).toBeVisible();
  await second.focus();
  await page.keyboard.press("Enter");
  await expect(panel).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  expect(await second.evaluate((el) => el === document.activeElement)).toBe(true);
});

test("phone holdings card keeps long names whole beside a quality badge and shows one search count", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const longName = "Long Company Holding Name Without Broken Words";
  await page.route("**/api/holdings*", async (route) => {
    const response = await route.fetch();
    const url = route.request().url();
    if (/\/api\/holdings(\?|$)/.test(url)) {
      const body = (await response.json()) as Array<Record<string, unknown>>;
      const holding = body.find((h) => h.kind === "equity");
      if (holding) {
        holding.name = longName;
        holding.quality = {
          state: "incomplete",
          label: "Holding period not verified",
          note: "Holding period not verified yet.",
          reasons: [
            {
              code: "holding_period_unverified",
              label: "Holding period not verified",
              note: "Holding period not verified yet.",
            },
          ],
        };
      }
      await route.fulfill({ response, json: body });
      return;
    }
    await route.fulfill({ response });
  });
  await openApp(page, "/holdings");
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  const cards = page.getByTestId("holdings-cards");
  const card = cards.locator("article").filter({ hasText: longName }).first();
  await expect(card).toBeVisible();
  await expect(card.getByText("Holding period not verified")).toBeVisible();
  const title = card.locator("div.font-semibold").filter({ hasText: longName }).first();
  const brokenWords = await title.evaluate((el, name) => {
    const nodes: Text[] = [];
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    let node = walker.nextNode();
    while (node) {
      if (node.textContent && node.textContent.includes(name)) nodes.push(node as Text);
      node = walker.nextNode();
    }
    const textNode = nodes[0];
    if (!textNode) return ["<missing title text>"];
    const text = textNode.textContent || "";
    const broken: string[] = [];
    const range = document.createRange();
    for (const match of text.matchAll(/\S+/g)) {
      const start = match.index ?? 0;
      range.setStart(textNode, start);
      range.setEnd(textNode, start + match[0].length);
      const tops = new Set(
        Array.from(range.getClientRects())
          .filter((r) => r.width > 0 && r.height > 0)
          .map((r) => Math.round(r.top))
      );
      if (tops.size > 1) broken.push(match[0]);
    }
    return broken;
  }, longName);
  expect(brokenWords).toEqual([]);
  await page.getByPlaceholder("Filter rows…").fill("Long Name");
  await expect(cards.locator("article")).toHaveCount(1);
  await expect(page.getByText(/of \d+ holdings/)).toHaveCount(1);
  await expect(cards.getByText(/^1 of \d+ holdings$/)).toBeVisible();
  await expect(page.getByText(/^Showing \d+ of \d+$/)).toBeHidden();
});
