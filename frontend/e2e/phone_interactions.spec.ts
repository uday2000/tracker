import type { Page } from "@playwright/test";
import {
  disposeServer,
  expect,
  signInWithCreateSession,
  startServer,
  test,
  type AppServer,
} from "./fixtures";
import { HOLDING, PAN_AND_CONFLICT_CSV } from "./testData";
import { addAxeFailures, addOverflowFailures } from "./uiChecks";

let server: AppServer;

test.beforeAll(async () => {
  server = await startServer({ dataset: "default" });
});

test.afterAll(async () => {
  if (!server) return;
  try {
    server.assertNoOutside("during the interaction tests");
  } finally {
    await disposeServer(server);
  }
});

async function openApp(page: Page, path: string): Promise<void> {
  await signInWithCreateSession(server, page.context());
  await page.goto(`${server.url}${path}`);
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

async function prepareTaxPerson(page: Page): Promise<void> {
  const fy = page.getByLabel("Financial Year");
  if (await fy.count()) await fy.selectOption("2025-26").catch(() => undefined);
  const picker = page.locator("main button").filter({ hasText: /View FY .* tax worksheet/ });
  if ((await picker.count()) > 0) {
    const preferred = picker.filter({ hasText: /Member 789K/ }).first();
    if (await preferred.count()) await preferred.click();
    else await picker.first().click();
    await page.waitForTimeout(150);
  }
}

test("Holdings cards on phones show name, value, gain, warning and open details", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openApp(page, "/holdings");
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  const cards = page.getByTestId("holdings-cards");
  await expect(cards).toBeVisible();
  const holdingCard = cards
    .locator("article")
    .filter({ hasText: HOLDING.name })
    .first();
  await expect(holdingCard).toBeVisible();
  await expect(holdingCard).toContainText("Value");
  await expect(holdingCard).toContainText("Unrealized P&L");
  await expect(holdingCard).toContainText("₹1,200");
  await expect(holdingCard).toContainText("▲ +₹200 (+20.0%)");
  const warningCard = cards
    .locator("article")
    .filter({ hasText: "Larsen & Toubro Ltd" })
    .first();
  await expect(
    warningCard.getByRole("button", { name: /^Explain Larsen & Toubro Ltd: / })
  ).toBeVisible();
  await expect(warningCard).toContainText(/Cost/i);

  // Cards share the table's search and filtered total.
  const cardFilter = page.getByPlaceholder("Filter rows…");
  await cardFilter.fill(HOLDING.name);
  await expect(cards.locator("article")).toHaveCount(1);
  await expect(cards.getByText("Total (1)")).toBeVisible();
  await expect(cards.getByTestId("holdings-cards-total")).toContainText("₹1,200");
  await expect(cards.getByLabel("Sort holdings by")).toBeVisible();
  await cardFilter.fill("");
  await expect(cards.locator("article").first()).toBeVisible();

  // The same figures appear in the desktop table (same rows and Money components).
  await holdingCard.getByRole("button", { name: `View details for ${HOLDING.name}` }).click();
  const panel = page.getByRole("complementary", { name: HOLDING.name });
  await expect(panel).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);

  await page.setViewportSize({ width: 1280, height: 800 });
  await page.goto(`${server.url}/holdings`);
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  const row = page.getByRole("row", { name: new RegExp(HOLDING.name) });
  await expect(row).toContainText("₹1,200");
  await expect(row).toContainText("+₹200");
  await expect(row).toContainText("+20.0%");
});

test("Open lots table scrolls inside its box with an opaque sticky first column and Term reachable", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openApp(page, "/holdings");
  await page.getByRole("button", { name: /^Open lots \(/ }).click();
  await expect(page.getByRole("columnheader", { name: "Acq date" }).first()).toBeVisible();
  const scrollBox = page
    .locator("div.overflow-x-auto")
    .filter({ has: page.getByRole("columnheader", { name: "Term" }) })
    .first();
  await expect(scrollBox).toBeVisible();
  expect(await scrollBox.getAttribute("tabindex")).toBe("0");
  const dims = await scrollBox.evaluate((el) => ({
    scrollWidth: el.scrollWidth,
    clientWidth: el.clientWidth,
  }));
  expect(dims.scrollWidth).toBeGreaterThan(dims.clientWidth);
  const sticky = scrollBox.locator("tbody tr td.cv-sticky-col").first();
  const bg = await sticky.evaluate((el) => getComputedStyle(el).backgroundColor);
  expect(bg).not.toMatch(/rgba\(0, 0, 0, 0\)|transparent/);
  await scrollBox.evaluate((el) => {
    el.scrollLeft = el.scrollWidth;
  });
  const termHeader = scrollBox.getByRole("columnheader", { name: "Term" });
  const box = await scrollBox.boundingBox();
  const termBox = await termHeader.boundingBox();
  const stickyBox = await sticky.boundingBox();
  expect(box).not.toBeNull();
  expect(termBox).not.toBeNull();
  expect(stickyBox).not.toBeNull();
  if (box && termBox && stickyBox) {
    expect(termBox.x + termBox.width).toBeLessThanOrEqual(box.x + box.width + 1);
    expect(termBox.x).toBeGreaterThanOrEqual(box.x - 1);
    expect(termBox.x).toBeGreaterThanOrEqual(stickyBox.x + stickyBox.width - 1);
  }
});

test("Reconcile Action column is not fixed over account numbers at 390 px", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openApp(page, "/reconcile");
  await expect(
    page.getByRole("heading", { name: "Reconcile statements vs computed ledger" })
  ).toBeVisible();
  const actionHeader = page.getByRole("columnheader", { name: "Action" });
  const actionStyle = await actionHeader.evaluate((el) => {
    const s = getComputedStyle(el);
    return { right: s.right, boxShadow: s.boxShadow };
  });
  expect(actionStyle.right).not.toBe("0px");
  const firstRow = page.locator("tbody tr").first();
  const accountCell = firstRow.locator("td").nth(2);
  const accountBox = await accountCell.boundingBox();
  const actionBox = await actionHeader.boundingBox();
  expect(accountBox).not.toBeNull();
  expect(actionBox).not.toBeNull();
  if (accountBox && actionBox) {
    expect(actionBox.x).toBeGreaterThanOrEqual(accountBox.x + accountBox.width - 1);
  }
  const wrapper = page
    .locator(".overflow-x-auto")
    .filter({ has: page.getByRole("columnheader", { name: "Action" }) })
    .first();
  expect(await wrapper.getAttribute("tabindex")).toBe("0");
});

test("Overview Unrealized P&L stays inside its cell, also for crores", async ({ page }) => {
  await signInWithCreateSession(server, page.context());
  const figures: Array<[string, string] | null> = [
    null, // as the server sends it
    ["12345678", "124.9"],
    ["-224965000", "-90.0"],
    ["1224965000", "1290.5"],
  ];
  let figure: [string, string] | null = null;
  await page.route("**/api/overview*", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    if (figure) [body.total_gain, body.total_gain_pct] = figure;
    await route.fulfill({ response, json: body });
  });
  for (const width of [1024, 1280, 1440]) {
    await page.setViewportSize({ width, height: 800 });
    for (figure of figures) {
      await page.goto(`${server.url}/overview`);
      const cell = page.getByText("Unrealized P&L", { exact: true }).locator("..");
      await expect(cell).toBeVisible();
      if (figure) await expect(cell).toContainText(`${figure[1].replace("-", "")}%`);
      const space = await cell.evaluate((el) => {
        const edge = el.getBoundingClientRect().right;
        const parts = Array.from(el.querySelectorAll("span"));
        return edge - Math.max(...parts.map((part) => part.getBoundingClientRect().right));
      });
      expect(space, `${figure} at ${width} px`).toBeGreaterThanOrEqual(8);
    }
  }
});

test("Show as table works on the income chart, Overview and holding panel", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openApp(page, "/tax");
  await prepareTaxPerson(page);
  await page.getByRole("button", { name: /^Dividends & Interest/ }).first().click();
  await expect(page.getByText("Monthly Dividend & Interest Cashflow")).toBeVisible();
  const incomeChart = page
    .locator("section.cv-card")
    .filter({ hasText: "Monthly Dividend & Interest Cashflow" })
    .first();
  await incomeChart.getByRole("button", { name: "Show as table" }).click();
  await expect(incomeChart.getByRole("columnheader", { name: "Month" })).toBeVisible();
  await expect(incomeChart.getByText("No data points available for this period yet.")).toHaveCount(0);
  await expect(incomeChart.locator("tbody tr").first()).toBeVisible();

  await page.goto(`${server.url}/overview`);
  await expect(page.getByText("Invested Capital")).toBeVisible();
  const perfChart = page
    .locator("section.cv-card")
    .filter({ hasText: "Time-Weighted Return vs Nifty 50 TRI" })
    .first();
  await perfChart.getByRole("button", { name: "Show as table" }).click();
  await expect(perfChart.getByRole("columnheader", { name: "Date" })).toBeVisible();
  await expect(perfChart.locator("tbody tr").first()).toBeVisible();

  await page.goto(`${server.url}/holdings`);
  await page
    .getByTestId("holdings-cards")
    .getByRole("button", { name: `View details for ${HOLDING.name}` })
    .click();
  const panel = page.getByRole("complementary", { name: HOLDING.name });
  await expect(panel).toBeVisible();
  const priceChart = panel.locator("section.cv-card").filter({ hasText: "Price / NAV history" }).first();
  await expect(priceChart).toBeVisible();
  await priceChart.getByRole("button", { name: "Show as table" }).click();
  await expect(priceChart.getByRole("columnheader", { name: "Price (₹)" })).toBeVisible();
  await expect(priceChart.locator("tbody tr").first()).toBeVisible();
});

test("keyboard focus stays in panels and dialogs, Escape closes and returns focus; palette works", async ({
  page,
}) => {
  test.setTimeout(120_000);
  await page.setViewportSize({ width: 390, height: 844 });
  await openApp(page, "/holdings");
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  const detailsButton = page
    .getByTestId("holdings-cards")
    .getByRole("button", { name: `View details for ${HOLDING.name}` })
    .first();
  await detailsButton.focus();
  await page.keyboard.press("Enter");
  const panel = page.getByRole("complementary", { name: HOLDING.name });
  await expect(panel).toBeVisible();
  await expect(panel.getByRole("button", { name: "Record transaction for this holding" })).toBeVisible();
  const inPanel = () => panel.evaluate((el) => el.contains(document.activeElement));
  await expect.poll(() => inPanel()).toBe(true);
  for (let i = 0; i < 25; i += 1) {
    await page.keyboard.press("Tab");
    expect(await inPanel()).toBe(true);
  }
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  expect(
    await page.evaluate(() => document.activeElement?.getAttribute("aria-label"))
  ).toBe(`View details for ${HOLDING.name}`);

  // Manual panel
  const addButton = page.getByRole("button", { name: "Add transaction / asset" });
  await addButton.focus();
  await page.keyboard.press("Enter");
  const manualPanel = page.getByRole("complementary", {
    name: "Add manual transaction or asset",
  });
  await expect(manualPanel).toBeVisible();
  await expect(manualPanel.getByRole("button", { name: "Save transaction" })).toBeVisible();
  await expect
    .poll(() => manualPanel.evaluate((el) => el.contains(document.activeElement)))
    .toBe(true);
  await page.keyboard.press("Escape");
  await expect(manualPanel).toHaveCount(0);
  expect(await page.evaluate(() => document.activeElement?.textContent)).toContain(
    "Add transaction / asset"
  );

  // Command palette: opens, traps focus, closes and returns focus.
  const opener = page.getByRole("button", { name: "Open quick jump command palette" });
  await opener.focus();
  await page.keyboard.press("Enter");
  const palette = page.getByRole("dialog", { name: "Command palette" });
  await expect(palette).toBeVisible();
  await expect(palette.getByLabel("Search commands, holdings and actions")).toBeFocused();
  for (let i = 0; i < 20; i += 1) {
    await page.keyboard.press("Tab");
    expect(
      await page.evaluate(() =>
        !!document.querySelector('[role="dialog"]')?.contains(document.activeElement)
      )
    ).toBe(true);
  }
  await page.keyboard.press("Escape");
  await expect(palette).toHaveCount(0);
  expect(
    await page.evaluate(() => document.activeElement?.getAttribute("aria-label"))
  ).toBe("Search ⌘K, open quick jump command palette");

  // Palette searches and navigates with the keyboard.
  await page.keyboard.press("Control+k");
  await expect(palette).toBeVisible();
  await page.keyboard.type("Holdings & Ledger");
  await expect(palette.getByText("Holdings & Ledger")).toBeVisible();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();

  // Shortcuts dialog
  await page.keyboard.press("?");
  const shortcuts = page.getByRole("dialog", { name: "Keyboard shortcuts" });
  await expect(shortcuts).toBeVisible();
  await expect
    .poll(() =>
      page.evaluate(() =>
        !!document.querySelector('[role="dialog"]')?.contains(document.activeElement)
      )
    )
    .toBe(true);
  for (let i = 0; i < 10; i += 1) {
    await page.keyboard.press("Tab");
    expect(
      await page.evaluate(() =>
        !!document.querySelector('[role="dialog"]')?.contains(document.activeElement)
      )
    ).toBe(true);
  }
  await page.keyboard.press("Escape");
  await expect(shortcuts).toHaveCount(0);

  // Mobile More menu: opens with keyboard, Escape closes and returns focus.
  const more = page.getByRole("button", { name: "More", exact: true });
  await more.focus();
  await page.keyboard.press("Enter");
  const menu = page.getByRole("menu", { name: "More screens" });
  await expect(menu).toBeVisible();
  await expect(menu.getByRole("menuitem").first()).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(menu).toHaveCount(0);
  expect(await page.evaluate(() => document.activeElement?.textContent)).toContain("More");
});

test("keyboard focus is visible and not hidden under fixed bars; popup notes are fixed", async ({
  page,
}) => {
  test.setTimeout(120_000);
  await page.setViewportSize({ width: 390, height: 500 });
  await openApp(page, "/overview");
  await expect(page.getByText("Invested Capital")).toBeVisible();

  // Tab to a ? button below the fold: scroll-padding keeps it above the bottom navigation,
  // focus has a visible ring, and the popup stays open.
  const targetLabel = await page.evaluate(() => {
    const visible = (el: Element) => {
      const r = el.getBoundingClientRect();
      const s = getComputedStyle(el);
      return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden";
    };
    const focusableSel =
      'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
    const all = Array.from(document.querySelectorAll<HTMLElement>(focusableSel)).filter(
      (el) => visible(el) && !el.closest(".sr-only") && !el.closest(".hidden")
    );
    const tips = Array.from(
      document.querySelectorAll<HTMLButtonElement>('button[aria-label^="Explain "]')
    ).filter(
      (el) =>
        visible(el) &&
        !el.closest(".overflow-x-auto") &&
        !el.closest(".overflow-auto") &&
        el.getBoundingClientRect().top > window.innerHeight
    );
    const target = tips[tips.length - 1] ?? document.querySelector<HTMLButtonElement>('button[aria-label^="Explain "]');
    if (!target) return "";
    const idx = all.indexOf(target);
    (all[idx - 1] ?? document.body).focus();
    return target.getAttribute("aria-label") || "";
  });
  expect(targetLabel).not.toBe("");
  await page.keyboard.press("Tab");
  expect(
    await page.evaluate(() => document.activeElement?.getAttribute("aria-label"))
  ).toBe(targetLabel);
  const tooltip = page.locator('[role="tooltip"]');
  await expect(tooltip).toHaveCount(1);
  await expect(tooltip).toBeVisible();
  await page.waitForTimeout(250);
  await expect(tooltip).toBeVisible();
  const focusInfo = await page.evaluate(() => {
    const el = document.activeElement as HTMLElement;
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    const header = document.querySelector("header")?.getBoundingClientRect();
    const nav = document.querySelector('nav[aria-label="Mobile navigation"]')?.getBoundingClientRect();
    return {
      top: r.top,
      bottom: r.bottom,
      headerBottom: header?.bottom ?? 0,
      navTop: nav?.top ?? window.innerHeight,
      outlineStyle: s.outlineStyle,
      outlineWidth: s.outlineWidth,
    };
  });
  expect(focusInfo.bottom).toBeLessThanOrEqual(focusInfo.navTop + 0.5);
  expect(focusInfo.top).toBeGreaterThanOrEqual(focusInfo.headerBottom - 0.5);
  expect(focusInfo.outlineStyle).not.toBe("none");
  expect(parseFloat(focusInfo.outlineWidth)).toBeGreaterThanOrEqual(2);

  // Hovering another ? closes the first popup: only one popup at a time.
  await page.keyboard.press("Escape");
  await expect(page.locator('[role="tooltip"]')).toHaveCount(0);
  const tips = page.locator('button[aria-label^="Explain "]');
  await tips.first().scrollIntoViewIfNeeded();
  await tips.first().focus();
  await expect(page.locator('[role="tooltip"]')).toHaveCount(1);
  const secondLabel = await page.evaluate(() => {
    const tip = document.querySelector('[role="tooltip"]')?.getBoundingClientRect();
    const active = document.activeElement;
    for (const el of Array.from(
      document.querySelectorAll<HTMLButtonElement>('button[aria-label^="Explain "]')
    )) {
      if (el === active) continue;
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0 || r.top < 0 || r.bottom > window.innerHeight) continue;
      if (
        tip &&
        !(r.right <= tip.left || r.left >= tip.right || r.bottom <= tip.top || r.top >= tip.bottom)
      ) {
        continue;
      }
      const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      if (hit === el || (hit && el.contains(hit))) return el.getAttribute("aria-label") || "";
    }
    return "";
  });
  expect(secondLabel).not.toBe("");
  const second = page.getByRole("button", { name: secondLabel }).first();
  await second.hover();
  await expect(page.locator('[role="tooltip"]')).toHaveCount(1);

  // Tiny window: popup scrolls, clicking its scrollbar does not close it, and scrolling the
  // button under the top bar closes it.
  await page.setViewportSize({ width: 320, height: 256 });
  await page.goto(`${server.url}/tax`);
  await expect(page.getByRole("heading", { name: "Tax & Schedule 112A" })).toBeVisible();
  await prepareTaxPerson(page);
  const explainLoss = page.getByRole("button", { name: "Explain Loss set-off order" });
  await explainLoss.scrollIntoViewIfNeeded();
  await explainLoss.click();
  const tinyTip = page.locator('[role="tooltip"]');
  await expect(tinyTip).toBeVisible();
  const bodyInfo = await tinyTip.locator("[data-infotip-body]").evaluate((el) => ({
    scrollHeight: el.scrollHeight,
    clientHeight: el.clientHeight,
  }));
  expect(bodyInfo.scrollHeight).toBeGreaterThan(bodyInfo.clientHeight);
  const bodyBox = await tinyTip.locator("[data-infotip-body]").boundingBox();
  expect(bodyBox).not.toBeNull();
  if (bodyBox) {
    await page.mouse.click(bodyBox.x + bodyBox.width - 4, bodyBox.y + bodyBox.height / 2);
    await expect(tinyTip).toBeVisible();
  }
  await page.evaluate(() => window.scrollBy(0, 600));
  await expect(tinyTip).toHaveCount(0);
});


test("theme tokens and chart colours stay readable in light and dark", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openApp(page, "/overview");
  await expect(page.getByText("Invested Capital")).toBeVisible();
  const failures: string[] = [];
  for (const theme of ["light", "dark"] as const) {
    await ensureTheme(page, theme);
    const results = await page.evaluate(() => {
      const parse = (value: string): [number, number, number] => {
        const v = value.trim();
        if (v.startsWith("#")) {
          const hex = v.length === 4 ? v.slice(1).split("").map((c) => c + c).join("") : v.slice(1);
          return [parseInt(hex.slice(0, 2), 16), parseInt(hex.slice(2, 4), 16), parseInt(hex.slice(4, 6), 16)];
        }
        const m = v.match(/rgba?\(([^)]+)\)/);
        if (!m) return [0, 0, 0];
        const parts = m[1].split(",").map((x) => Number(x.trim()));
        return [parts[0], parts[1], parts[2]];
      };
      const luminance = (rgb: [number, number, number]) => {
        const f = (c: number) => {
          const s = c / 255;
          return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
        };
        return 0.2126 * f(rgb[0]) + 0.7152 * f(rgb[1]) + 0.0722 * f(rgb[2]);
      };
      const ratio = (a: string, b: string) => {
        const la = luminance(parse(a));
        const lb = luminance(parse(b));
        const [hi, lo] = la >= lb ? [la, lb] : [lb, la];
        return (hi + 0.05) / (lo + 0.05);
      };
      const styles = getComputedStyle(document.documentElement);
      const token = (name: string) => styles.getPropertyValue(name).trim();
      const raised = token("--cv-surface-raised");
      return {
        charts: [1, 2, 3, 4, 5, 6].map((n) => ({
          token: `--cv-chart-${n}`,
          ratio: ratio(token(`--cv-chart-${n}`), raised),
        })),
        warning: ratio(token("--cv-warning"), token("--cv-warning-soft")),
        gold: ratio(token("--cv-gold"), token("--cv-gold-soft")),
        muted: ratio(token("--cv-ink-muted"), raised),
      };
    });
    for (const c of results.charts) {
      if (c.ratio < 3) failures.push(`${theme} ${c.token} contrast ${c.ratio.toFixed(2)} < 3`);
    }
    if (results.warning < 4.5) failures.push(`${theme} warning contrast ${results.warning.toFixed(2)} < 4.5`);
    if (results.gold < 4.5) failures.push(`${theme} gold contrast ${results.gold.toFixed(2)} < 4.5`);
    if (results.muted < 4.5) failures.push(`${theme} muted contrast ${results.muted.toFixed(2)} < 4.5`);
  }
  expect(failures, failures.join("\n")).toEqual([]);
});



test("open panels, dialogs, menus, popups and forms fit and pass axe", async ({ page }) => {
  test.setTimeout(180_000);
  await page.setViewportSize({ width: 390, height: 844 });
  await openApp(page, "/holdings");
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  const failures: string[] = [];

  const runTheme = async (p: Page, theme: "light" | "dark") => {
    const check = async (label: string, withAxe = true) => {
      await addOverflowFailures(p, label, failures);
      if (withAxe) await addAxeFailures(p, label, failures);
    };
    await p.goto(`${server.url}/holdings`);
    await expect(p.getByRole("button", { name: /Positions \(/ })).toBeVisible();
    await ensureTheme(p, theme);
    // Holding panel and its corporate-action form.
    await p
      .getByTestId("holdings-cards")
      .getByRole("button", { name: `View details for ${HOLDING.name}` })
      .click();
    const panel = p.getByRole("complementary", { name: HOLDING.name });
    await expect(panel).toBeVisible();
    await check(`holding panel ${theme}`);
    await panel.getByRole("button", { name: "Add corporate action" }).click();
    await expect(panel.getByRole("form", { name: "Add corporate action" })).toBeVisible();
    await check(`corporate action form ${theme}`);
    await p.keyboard.press("Escape");
    await expect(panel).toHaveCount(0);

    // Manual entry panel.
    await p.getByRole("button", { name: "Add transaction / asset" }).click();
    const manualPanel = p.getByRole("complementary", {
      name: "Add manual transaction or asset",
    });
    await expect(manualPanel).toBeVisible();
    await check(`manual panel ${theme}`);
    await p.keyboard.press("Escape");
    await expect(manualPanel).toHaveCount(0);

    // Command palette and shortcuts dialog.
    await p.getByRole("button", { name: "Open quick jump command palette" }).click();
    const palette = p.getByRole("dialog", { name: "Command palette" });
    await expect(palette).toBeVisible();
    await check(`command palette ${theme}`);
    await p.keyboard.press("Escape");
    await expect(palette).toHaveCount(0);
    await p.keyboard.press("?");
    const shortcuts = p.getByRole("dialog", { name: "Keyboard shortcuts" });
    await expect(shortcuts).toBeVisible();
    await check(`shortcuts dialog ${theme}`);
    await p.keyboard.press("Escape");
    await expect(shortcuts).toHaveCount(0);

    // Mobile More menu.
    await p.getByRole("button", { name: "More", exact: true }).click();
    const menu = p.getByRole("menu", { name: "More screens" });
    await expect(menu).toBeVisible();
    await check(`more menu ${theme}`);
    await p.keyboard.press("Escape");
    await expect(menu).toHaveCount(0);

    // InfoTip popup.
    await p.goto(`${server.url}/overview`);
    await expect(p.getByText("Invested Capital")).toBeVisible();
    await ensureTheme(p, theme);
    await p.locator('button[aria-label^="Explain "]').first().click();
    const tip = p.locator('[role="tooltip"]');
    await expect(tip).toBeVisible();
    await check(`info popup ${theme}`);
    await p.keyboard.press("Escape");
    await expect(tip).toHaveCount(0);

    // Import preview with PAN question and conflict select.
    await p.goto(`${server.url}/inbox`);
    await expect(p.getByRole("heading", { name: "Imports" })).toBeVisible();
    await ensureTheme(p, theme);
    await p.locator('input[type="file"]').setInputFiles({
      name: "pan-and-conflict.csv",
      mimeType: "text/csv",
      buffer: Buffer.from(PAN_AND_CONFLICT_CSV),
    });
    await p.getByRole("button", { name: "Preview diff" }).click();
    await expect(p.getByRole("heading", { name: "Diff preview: pan-and-conflict.csv" })).toBeVisible();
    await expect(p.getByText("Whose account is this?")).toBeVisible();
    await expect(p.getByRole("combobox", { name: /Conflict resolution for row/ })).toBeVisible();
    await check(`import preview ${theme}`);
  };

  const second = await page.context().newPage();
  await second.setViewportSize({ width: 390, height: 844 });
  await Promise.all([runTheme(page, "light"), runTheme(second, "dark")]);
  await second.close();
  expect(failures, failures.join("\n")).toEqual([]);
});

interface ActiveInfo {
  tag: string;
  text: string;
  aria: string;
  type: string;
  value: string;
}

async function activeInfo(page: Page): Promise<ActiveInfo> {
  return await page.evaluate(() => {
    const el = document.activeElement as HTMLElement | null;
    return {
      tag: el?.tagName || "",
      text: (el?.textContent || "").replace(/\s+/g, " ").trim().slice(0, 120),
      aria: el?.getAttribute("aria-label") || "",
      type: el?.getAttribute("type") || "",
      value: (el as HTMLInputElement | HTMLSelectElement | null)?.value || "",
    };
  });
}

async function tabUntil(
  page: Page,
  predicate: (info: ActiveInfo) => boolean,
  { reverse = false, max = 160 }: { reverse?: boolean; max?: number } = {}
): Promise<ActiveInfo> {
  for (let i = 0; i < max; i += 1) {
    await page.keyboard.press(reverse ? "Shift+Tab" : "Tab");
    const info = await activeInfo(page);
    if (predicate(info)) return info;
  }
  throw new Error(`No matching focused element after ${max} ${reverse ? "Shift+Tab" : "Tab"} presses`);
}

test("a whole import (choose file, answer PAN and conflicts, commit) works with the keyboard alone", async ({
  page,
}) => {
  test.setTimeout(120_000);
  await openApp(page, "/inbox");
  await expect(page.getByRole("heading", { name: "Imports" })).toBeVisible();
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());

  // Choose a file with the keyboard only (Enter on the upload button opens the file chooser).
  await tabUntil(page, (info) => info.tag === "BUTTON" && info.text.includes("Drop statement files"));
  const chooserPromise = page.waitForEvent("filechooser");
  await page.keyboard.press("Enter");
  const chooser = await chooserPromise;
  await chooser.setFiles({
    name: "pan-and-conflict.csv",
    mimeType: "text/csv",
    buffer: Buffer.from(PAN_AND_CONFLICT_CSV),
  });
  await expect(page.getByText("pan-and-conflict.csv")).toBeVisible();

  await tabUntil(page, (info) => info.tag === "BUTTON" && info.text === "Preview diff");
  await page.keyboard.press("Enter");
  await expect(
    page.getByRole("heading", { name: "Diff preview: pan-and-conflict.csv" })
  ).toBeVisible();
  await expect(page.getByText("Whose account is this?")).toBeVisible();
  // Focus moves to the first missing point, or to the preview heading when nothing is missing.
  await expect
    .poll(() =>
      page.evaluate(() => {
        const el = document.activeElement;
        return el ? `${el.tagName}:${(el.textContent || "").trim().slice(0, 80)}` : "";
      })
    )
    .toMatch(/^(LI|H2):/);

  // Answer the new account's PAN (a text input for an unknown PAN).
  const panField = await tabUntil(
    page,
    (info) => info.tag === "INPUT" && info.aria.startsWith("PAN for ")
  );
  expect(panField.tag).toBe("INPUT");
  await page.keyboard.press("Control+a");
  await page.keyboard.type("WWWWW1234W");
  const repreview = page.waitForResponse(
    (res) => res.url().includes("/api/imports/preview") && res.request().method() === "POST"
  );
  await page.keyboard.press("Tab");
  await repreview;
  await page.waitForTimeout(100);

  // Answer the conflict by choosing "Keep both".
  const conflict = await tabUntil(
    page,
    (info) => info.tag === "SELECT" && info.aria.startsWith("Conflict resolution for row")
  );
  expect(conflict.value).toBe("skip");
  await page.keyboard.press("ArrowDown");
  expect(await activeInfo(page)).toMatchObject({ value: "keep_both" });

  // Go back to the commit button in the preview header and commit with Enter.
  const commit = await tabUntil(
    page,
    (info) => info.tag === "BUTTON" && /^Commit \d+ transaction/.test(info.text),
    { reverse: true, max: 200 }
  );
  expect(commit.text).toBe("Commit 2 transactions");
  await page.keyboard.press("Enter");
  await expect(
    page.getByText(/Committed 1 file: 2 transactions inserted/)
  ).toBeVisible();
  await expect
    .poll(() =>
      page.evaluate(() => (document.activeElement?.textContent || "").trim())
    )
    .toContain("Committed 1 file: 2 transactions inserted");
});

test("Esc on a phone closes a panel even when pressed right after opening it", async ({ page }) => {
  test.setTimeout(120_000);
  await page.setViewportSize({ width: 390, height: 844 });
  await openApp(page, "/holdings");
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  const details = page
    .getByTestId("holdings-cards")
    .getByRole("button", { name: `View details for ${HOLDING.name}` })
    .first();
  await details.focus();
  await page.keyboard.press("Enter");
  // Press Escape immediately, before the holding detail response paints the panel.
  await page.keyboard.press("Escape");
  await page.waitForTimeout(350);
  await expect(page.getByRole("complementary", { name: HOLDING.name })).toHaveCount(0);
  await expect(details).toBeFocused();
});

test("at 1500px the holding panel is non-modal; below 1500 it still traps focus", async ({ page }) => {
  test.setTimeout(120_000);
  await page.setViewportSize({ width: 1500, height: 900 });
  await openApp(page, "/holdings");
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  const positionsTable = page
    .locator("table.cv-ledger-table")
    .filter({ has: page.getByRole("columnheader", { name: "Unrealized P&L" }) })
    .first();
  const tableRows = positionsTable.locator("tbody tr");
  expect(await tableRows.count()).toBeGreaterThan(1);
  let row = tableRows.first();
  await row.focus();
  await page.keyboard.press("Enter");
  let panel = page
    .getByRole("complementary")
    .filter({ has: page.getByRole("button", { name: "Record transaction for this holding" }) });
  await expect(panel).toBeVisible();
  const inPanel = (p: typeof panel) => p.evaluate((el) => el.contains(document.activeElement));
  expect(await inPanel(panel)).toBe(false);
  expect(await row.evaluate((el) => el === document.activeElement)).toBe(true);
  await page.keyboard.press("Tab");
  expect(await inPanel(panel)).toBe(false);
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  expect(await row.evaluate((el) => el === document.activeElement)).toBe(true);

  // Just below the non-modal width, Tab still stays inside the panel.
  await page.setViewportSize({ width: 1499, height: 900 });
  await page.goto(`${server.url}/holdings`);
  await expect(page.getByRole("button", { name: /Positions \(/ })).toBeVisible();
  row = page.getByRole("row", { name: new RegExp(HOLDING.name) });
  await row.focus();
  await page.keyboard.press("Enter");
  panel = page.getByRole("complementary", { name: HOLDING.name });
  await expect(panel).toBeVisible();
  // Tab counts only once the panel's own code has loaded.
  await expect(
    panel.getByRole("button", { name: "Record transaction for this holding" })
  ).toBeVisible();
  await expect.poll(() => inPanel(panel)).toBe(true);
  for (let i = 0; i < 8; i += 1) {
    await page.keyboard.press("Tab");
    expect(await inPanel(panel)).toBe(true);
  }
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  expect(await row.evaluate((el) => el === document.activeElement)).toBe(true);
});

test("command palette over an open panel keeps Tab inside and Escape closes one layer at a time", async ({
  page,
}) => {
  test.setTimeout(120_000);
  await page.setViewportSize({ width: 390, height: 844 });
  await openApp(page, "/holdings");
  const details = page
    .getByTestId("holdings-cards")
    .getByRole("button", { name: `View details for ${HOLDING.name}` })
    .first();
  await details.focus();
  await page.keyboard.press("Enter");
  const panel = page.getByRole("complementary", { name: HOLDING.name });
  await expect(panel).toBeVisible();
  await expect(
    panel.getByRole("button", { name: "Record transaction for this holding" })
  ).toBeVisible();
  await expect
    .poll(() => panel.evaluate((el) => el.contains(document.activeElement)))
    .toBe(true);
  await expect(page.getByRole("button", { name: "Open quick jump command palette" })).toBeVisible();
  await page.keyboard.press("Control+k");
  const palette = page.getByRole("dialog", { name: "Command palette" });
  await expect(palette).toBeVisible();
  await expect(palette.getByLabel("Search commands, holdings and actions")).toBeFocused();
  for (let i = 0; i < 8; i += 1) {
    await page.keyboard.press("Tab");
    expect(await palette.evaluate((el) => el.contains(document.activeElement))).toBe(true);
  }
  await page.keyboard.press("Escape");
  await expect(palette).toHaveCount(0);
  await expect(panel).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  expect(await details.evaluate((el) => el === document.activeElement)).toBe(true);
});
