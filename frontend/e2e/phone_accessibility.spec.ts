import type { Page } from "@playwright/test";
import {
  disposeServer,
  expect,
  signInWithCreateSession,
  startServer,
  test,
  type AppServer,
} from "./fixtures";
import { addAxeFailures, addOverflowFailures } from "./uiChecks";

let defaultServer: AppServer;
let emptyServer: AppServer;
let edgeServer: AppServer;

test.beforeAll(async () => {
  defaultServer = await startServer({ dataset: "default" });
  emptyServer = await startServer({ dataset: "empty" });
  edgeServer = await startServer({ dataset: "edge" });
});

test.afterAll(async () => {
  for (const server of [defaultServer, emptyServer, edgeServer]) {
    if (!server) continue;
    try {
      server.assertNoOutside("during the shared browser servers");
    } finally {
      await disposeServer(server);
    }
  }
});

const VIEWPORTS = [
  { width: 360, height: 800 },
  { width: 390, height: 844 },
  { width: 768, height: 1024 },
  { width: 1280, height: 800 },
];

async function waitLoaded(page: Page, path: string): Promise<void> {
  if (path === "/overview") {
    // The first page each test opens: several tabs may start on a cold server at once.
    await expect(page.locator("main h1").first()).toBeVisible({ timeout: 30_000 });
  } else if (path === "/holdings") {
    await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  } else if (path === "/health") {
    await expect(page.getByRole("heading", { name: "Quality" }).first()).toBeVisible();
  } else if (path === "/overlap") {
    await expect(
      page.getByRole("heading", { name: "Look-through", exact: true })
    ).toBeVisible();
  } else if (path === "/inbox") {
    await expect(page.getByRole("heading", { name: "Imports" })).toBeVisible();
  } else if (path === "/reconcile") {
    await expect(
      page.getByRole("heading", { name: "Reconcile statements vs computed ledger" })
    ).toBeVisible();
  } else if (path === "/tax") {
    await expect(page.getByRole("heading", { name: "Tax & Schedule 112A" })).toBeVisible();
  } else if (path === "/settings") {
    await expect(page.getByRole("heading", { name: "Add or rename family PAN" })).toBeVisible();
  }
}

async function prepareTax(page: Page, preferPerson?: string): Promise<void> {
  const fy = page.getByLabel("Financial Year");
  if (await fy.count()) {
    await fy.selectOption("2025-26").catch(() => undefined);
  }
  const picker = page.locator("main button").filter({ hasText: /View FY .* tax worksheet/ });
  if ((await picker.count()) > 0) {
    const preferred = preferPerson ? picker.filter({ hasText: preferPerson }).first() : null;
    if (preferred && (await preferred.count())) await preferred.click();
    else await picker.first().click();
    await page.waitForTimeout(120);
  }
}

interface TabDef {
  label: string;
  button?: RegExp;
}

interface GroupDef {
  path: string;
  tabId: NavTabId;
  label: string;
  prepare?: (page: Page) => Promise<void>;
  tabs: TabDef[];
}

function groups(server: AppServer, taxPerson?: string): Array<GroupDef & { base: string }> {
  const taxPrep = (page: Page) => prepareTax(page, taxPerson);
  const base = server.url;
  return [
    { base, path: "/overview", tabId: "overview", label: "Summary", tabs: [{ label: "Summary" }] },
    {
      base,
      path: "/holdings",
      tabId: "holdings",
      label: "Holdings",
      tabs: [
        { label: "positions", button: /^Positions \(/ },
        { label: "open lots", button: /^Open lots \(/ },
        { label: "ledger events", button: /^Ledger events \(/ },
      ],
    },
    { base, path: "/health", tabId: "health", label: "Quality", tabs: [{ label: "Quality" }] },
    { base, path: "/overlap", tabId: "overlap", label: "Look-through", tabs: [{ label: "Look-through" }] },
    {
      base,
      path: "/inbox",
      tabId: "inbox",
      label: "Inbox",
      tabs: [
        { label: "upload", button: /^Import statement$/ },
        { label: "import history", button: /^Import history \(/ },
        { label: "auto-sync", button: /^Auto-sync & backups/ },
      ],
    },
    { base, path: "/reconcile", tabId: "reconcile", label: "Reconcile", tabs: [{ label: "Reconcile" }] },
    {
      base,
      path: "/tax",
      tabId: "tax",
      label: "Tax",
      prepare: taxPrep,
      tabs: [
        { label: "realized", button: /^Realized gains/ },
        { label: "harvest", button: /^Tax harvesting/ },
        { label: "income", button: /^Dividends & Interest/ },
      ],
    },
    {
      base,
      path: "/settings",
      tabId: "settings",
      label: "Settings",
      tabs: [
        { label: "family", button: /^Family & PANs/ },
        { label: "sync", button: /^Sync & Backups/ },
        { label: "security", button: /^Security & Secrets/ },
      ],
    },
  ];
}

async function visitGroup(
  page: Page,
  group: GroupDef & { base?: string },
  onTab: (label: string) => Promise<void>,
  onlyBase = false
): Promise<void> {
  await navigateTo(page, group.tabId);
  await waitLoaded(page, group.path);
  if (group.prepare) await group.prepare(page);
  const tabs = onlyBase ? group.tabs.slice(0, 1) : group.tabs;
  for (const tab of tabs) {
    if (tab.button) {
      await clickFast(page.getByRole("button", { name: tab.button }).first());
      await page.waitForTimeout(30);
    }
    await onTab(`${group.label} ${tab.label}`);
  }
}


type NavTabId = "overview" | "holdings" | "health" | "overlap" | "inbox" | "reconcile" | "tax" | "settings";
const NAV_LABELS: Record<NavTabId, string> = {
  overview: "Summary",
  holdings: "Holdings",
  health: "Quality",
  overlap: "Look-through",
  inbox: "Imports",
  reconcile: "Reconcile",
  tax: "Tax",
  settings: "Settings",
};
const MOBILE_LABELS: Record<NavTabId, string> = {
  overview: "Summary",
  holdings: "Holdings",
  health: "Quality",
  overlap: "Look",
  inbox: "Imports",
  reconcile: "Reconcile",
  tax: "Tax",
  settings: "Settings",
};
const MORE_TABS: NavTabId[] = ["reconcile", "overlap", "settings"];

function escapeRe(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

async function clickFast(locator: import("@playwright/test").Locator): Promise<void> {
  await locator.evaluate((el) => (el as HTMLElement).click());
}

async function navigateTo(page: Page, tab: NavTabId): Promise<void> {
  const width = page.viewportSize()?.width ?? 390;
  if (width >= 768) {
    const nav = page.getByRole("navigation", { name: "Primary" });
    await clickFast(nav.getByRole("button", { name: new RegExp(`^${escapeRe(NAV_LABELS[tab])}`) }));
  } else if (MORE_TABS.includes(tab)) {
    await clickFast(page.getByRole("button", { name: "More", exact: true }));
    await clickFast(
      page
        .getByRole("menu", { name: "More screens" })
        .getByRole("menuitem", { name: NAV_LABELS[tab], exact: true })
    );
  } else {
    const nav = page.getByRole("navigation", { name: "Mobile navigation" });
    await clickFast(
      nav.getByRole("button", { name: new RegExp(`^${escapeRe(MOBILE_LABELS[tab])}`) })
    );
  }
}

async function ensureTheme(page: Page, theme: "light" | "dark"): Promise<void> {
  const button = page.getByRole("button", { name: /^Theme:/ });
  for (let i = 0; i < 6; i += 1) {
    const info = await page.evaluate(() => ({
      resolved: document.documentElement.getAttribute("data-theme"),
      mode: document.querySelector('button[aria-label^="Theme:"]')?.getAttribute("aria-label") || "",
    }));
    if (info.resolved === theme) return;
    await button.click();
    await expect(button).not.toHaveAttribute("aria-label", info.mode);
    await page.evaluate(
      () => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
    );
  }
}

test("no page or tab scrolls sideways at 360, 390, 768 or 1280 px", async ({ page }) => {
  test.setTimeout(240_000);
  await signInWithCreateSession(defaultServer, page.context());
  const failures: string[] = [];
  const pages = [page];
  for (let i = 1; i < VIEWPORTS.length; i += 1) pages.push(await page.context().newPage());
  await Promise.all(
    pages.map(async (p, idx) => {
      const viewport = VIEWPORTS[idx];
      await p.setViewportSize(viewport);
      await p.goto(defaultServer.url);
      await waitLoaded(p, "/overview");
      for (const group of groups(defaultServer)) {
        await visitGroup(p, group, async (label) => {
          await addOverflowFailures(p, `${label} @${viewport.width}`, failures);
        });
      }
    })
  );
  expect(failures, failures.join("\n")).toEqual([]);
});

test("every data state fits: empty, one person, two people, long names and big losses", async ({
  browser,
}) => {
  test.setTimeout(240_000);
  const failures: string[] = [];
  const contexts = [];
  try {
    const tasks: Array<Promise<void>> = [];
    for (const [label, server] of [
      ["empty", emptyServer],
      ["one person (long names, big loss)", edgeServer],
    ] as const) {
      const context = await browser.newContext();
      contexts.push(context);
      await signInWithCreateSession(server, context);
      for (const viewport of [
        { width: 390, height: 844 },
        { width: 1280, height: 800 },
      ]) {
        const page = await context.newPage();
        await page.setViewportSize(viewport);
        tasks.push(
          (async () => {
            await page.goto(server.url);
            await waitLoaded(page, "/overview");
            for (const group of groups(server)) {
              await visitGroup(
                page,
                group,
                async (tabLabel) => {
                  await addOverflowFailures(page, `${label} ${tabLabel} @${viewport.width}`, failures);
                },
                viewport.width === 1280
              );
            }
          })()
        );
      }
    }
    await Promise.all(tasks);
  } finally {
    for (const context of contexts) await context.close();
  }
  expect(failures, failures.join("\n")).toEqual([]);
});

test("axe: every page and tab in light and dark has no serious or critical finding", async ({
  page,
}) => {
  test.setTimeout(240_000);
  await signInWithCreateSession(defaultServer, page.context());
  const failures: string[] = [];
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(defaultServer.url);
  await waitLoaded(page, "/overview");
  for (const group of groups(defaultServer, "Member 789K")) {
    await ensureTheme(page, "light");
    await navigateTo(page, group.tabId);
    await waitLoaded(page, group.path);
    if (group.prepare) await group.prepare(page);
    for (const theme of ["light", "dark"] as const) {
      await ensureTheme(page, theme);
      for (const tab of group.tabs) {
        if (tab.button) {
          await clickFast(page.getByRole("button", { name: tab.button }).first());
          await page.waitForTimeout(30);
        }
        await addAxeFailures(page, `${group.label} ${tab.label} @390 ${theme}`, failures);
      }
    }
  }
  // Desktop shell (left rail and wide toolbar), light and dark, on the screens with the most chrome.
  await ensureTheme(page, "light");
  await page.setViewportSize({ width: 1280, height: 800 });
  for (const group of groups(defaultServer).filter((g) =>
    ["/overview", "/holdings", "/settings"].includes(g.path)
  )) {
    await navigateTo(page, group.tabId);
    await waitLoaded(page, group.path);
    for (const theme of ["light", "dark"] as const) {
      await ensureTheme(page, theme);
      await addAxeFailures(page, `${group.label} @1280 ${theme}`, failures);
    }
  }
  expect(failures, failures.join("\n")).toEqual([]);
});

test("axe: sign-in screen in light and dark at 390 and 1280 px", async ({ browser }) => {
  test.setTimeout(120_000);
  const failures: string[] = [];
  const cases = (["light", "dark"] as const).flatMap((theme) =>
    [
      { width: 390, height: 844 },
      { width: 1280, height: 800 },
    ].map((viewport) => ({ theme, viewport }))
  );
  const contexts = [];
  try {
    await Promise.all(
      cases.map(async ({ theme, viewport }) => {
        const context = await browser.newContext({ viewport });
        contexts.push(context);
        const page = await context.newPage();
        await page.addInitScript((t) => localStorage.setItem("chavanni_theme", t), theme);
        await page.goto(defaultServer.url);
        await expect(
          page.getByRole("heading", { name: "Create your owner account" })
        ).toBeVisible();
        await expect(page.getByLabel("Username")).toBeVisible();
        await expect(page.getByLabel("Password", { exact: true })).toBeVisible();
        await expect(page.getByLabel("Confirm password")).toBeVisible();
        await addOverflowFailures(page, `AuthScreen @${viewport.width} ${theme}`, failures);
        await addAxeFailures(page, `AuthScreen @${viewport.width} ${theme}`, failures);
        const themeButton = page.locator('button[title^="Theme:"]');
        const card = page.locator("section .cv-card");
        const buttonBox = await themeButton.boundingBox();
        const cardBox = await card.boundingBox();
        if (!buttonBox || !cardBox) {
          failures.push(`AuthScreen @${viewport.width} ${theme}: theme button or card missing`);
        } else {
          const overlap =
            buttonBox.x < cardBox.x + cardBox.width &&
            buttonBox.x + buttonBox.width > cardBox.x &&
            buttonBox.y < cardBox.y + cardBox.height &&
            buttonBox.y + buttonBox.height > cardBox.y;
          if (overlap) {
            failures.push(`AuthScreen @${viewport.width} ${theme}: theme button overlaps the card`);
          }
        }
      })
    );
  } finally {
    for (const context of contexts) await context.close();
  }
  expect(failures, failures.join("\n")).toEqual([]);
});

test("sample strip takes one line on a phone and pages still fit", async ({ page }) => {
  test.setTimeout(120_000);
  const failures: string[] = [];
  await signInWithCreateSession(emptyServer, page.context());
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(emptyServer.url);
  await page.getByRole("button", { name: "Explore with sample data" }).click();
  const banner = page.getByRole("status", { name: "Sample data" });
  await expect(banner).toBeVisible();
  for (const width of [360, 390]) {
    await page.setViewportSize({ width, height: 844 });
    const box = await banner.boundingBox();
    if (!box || box.height > 44) {
      failures.push(`sample strip is ${box?.height ?? "missing"}px high at ${width}px`);
    }
    await addOverflowFailures(page, `sample Overview @${width}`, failures);
  }
  await page.setViewportSize({ width: 390, height: 844 });
  for (const tab of ["holdings", "tax", "overview"] as const) {
    await navigateTo(page, tab);
    await waitLoaded(page, tab === "overview" ? "/overview" : `/${tab}`);
    await addOverflowFailures(page, `sample ${tab} @390`, failures);
  }
  await banner.getByRole("button", { name: "Leave", exact: true }).click();
  await expect(page.getByRole("status", { name: "Sample data" })).toHaveCount(0);
  expect(failures, failures.join("\n")).toEqual([]);
});


test("column matching panel with open questions, errors and sample rows fits and passes axe", async ({
  page,
}) => {
  test.setTimeout(120_000);
  await signInWithCreateSession(defaultServer, page.context());
  const failures: string[] = [];
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(defaultServer.url);
  await waitLoaded(page, "/overview");
  await navigateTo(page, "inbox");
  await waitLoaded(page, "/inbox");

  const csv = [
    "Date,Ticker,Type,Qty,Price,Order Status",
    "2026-04-10,CHVNE2E,Buy,1,100,Completed",
    "2026-04-11,CHVNE2E,Buy,1,abc,Completed",
    "2026-04-12,CHVNE2E,Buy,1,100,Pending",
    "",
  ].join("\n");
  await page.locator('input[type="file"]').setInputFiles({
    name: "phone-mapping-errors.csv",
    mimeType: "text/csv",
    buffer: Buffer.from(csv),
  });
  await page.getByRole("button", { name: "Preview diff" }).click();
  await page.getByRole("button", { name: "Match the columns yourself" }).click();
  const panel = page.getByRole("region", { name: "Match the columns yourself" });
  await expect(panel).toBeVisible();
  await expect(panel.getByText("Still needed")).toBeVisible();
  await expect(panel.getByText(/Fix these before importing/)).toBeVisible();
  await expect(panel.getByText("First rows as Chavanni reads them")).toBeVisible();
  const scrollRegion = page.getByRole("region", {
    name: "First rows as Chavanni reads them (scrollable table)",
  });
  await expect(scrollRegion).toBeVisible();
  await scrollRegion.focus();
  await expect(scrollRegion).toBeFocused();

  for (const viewport of [
    { width: 390, height: 844 },
    { width: 1280, height: 800 },
  ]) {
    await page.setViewportSize(viewport);
    for (const theme of ["light", "dark"] as const) {
      await ensureTheme(page, theme);
      await addOverflowFailures(page, `matching panel @${viewport.width} ${theme}`, failures);
      await addAxeFailures(page, `matching panel @${viewport.width} ${theme}`, failures);
    }
  }
  expect(failures, failures.join("\n")).toEqual([]);
});

test("saved column mappings card fits and passes axe in phone and desktop widths", async ({
  page,
}) => {
  test.setTimeout(120_000);
  await signInWithCreateSession(defaultServer, page.context());
  const failures: string[] = [];
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(defaultServer.url);
  await waitLoaded(page, "/overview");
  await navigateTo(page, "inbox");
  await waitLoaded(page, "/inbox");

  const name = "phone-mapping-saved.csv";
  const csv = [
    "Date,Ticker,Type,Qty,Price",
    "2026-04-10,CHVNE2E,Buy,1,100",
    "",
  ].join("\n");
  await page.locator('input[type="file"]').setInputFiles({
    name,
    mimeType: "text/csv",
    buffer: Buffer.from(csv),
  });
  await page.getByRole("button", { name: "Preview diff" }).click();
  await page.getByRole("button", { name: "Match the columns yourself" }).click();
  const panel = page.getByRole("region", { name: "Match the columns yourself" });
  await expect(panel).toBeVisible();
  await page.getByLabel("Account name").fill("Phone Mapping Broker");
  await page.getByLabel("What kind of holdings are in this file?").selectOption("shares_etf");
  await expect(page.getByRole("button", { name: "Continue to preview" })).toBeEnabled();
  await page.getByRole("button", { name: "Continue to preview" }).click();
  await expect(page.getByRole("heading", { name: `Diff preview: ${name}` })).toBeVisible();
  const panSelect = page.getByLabel(/PAN for Phone Mapping Broker/);
  // The list of people is loaded separately.
  await expect(panSelect.locator('option:not([value=""])').first()).toBeAttached();
  const panValue = await panSelect
    .locator("option")
    .evaluateAll((opts) => {
      const opt = opts.find((o) => (o as HTMLOptionElement).value !== "");
      return opt ? (opt as HTMLOptionElement).value : "";
    });
  expect(panValue).not.toBe("");
  await panSelect.selectOption(panValue);
  const commit = page.getByRole("button", { name: /^Commit / });
  await expect(commit).toBeEnabled();
  await commit.click();
  await expect(page.getByText(/Committed 1 file/)).toBeVisible();

  await navigateTo(page, "settings");
  await waitLoaded(page, "/settings");
  await clickFast(page.getByRole("button", { name: /^Sync & Backups/ }).first());
  await expect(page.getByRole("heading", { name: "Saved Column Mappings" })).toBeVisible();
  const card = page.getByRole("heading", { name: "Saved Column Mappings" }).locator("..").locator("..");
  await expect(card).toContainText("Date, Ticker, Type, Qty, Price");

  for (const viewport of [
    { width: 390, height: 844 },
    { width: 1280, height: 800 },
  ]) {
    await page.setViewportSize(viewport);
    for (const theme of ["light", "dark"] as const) {
      await ensureTheme(page, theme);
      await addOverflowFailures(page, `saved mappings card @${viewport.width} ${theme}`, failures);
      await addAxeFailures(page, `saved mappings card @${viewport.width} ${theme}`, failures);
    }
  }
  expect(failures, failures.join("\n")).toEqual([]);
});
