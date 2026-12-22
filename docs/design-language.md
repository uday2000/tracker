# Design Language

Chavanni is a modern Indian passbook: khadi paper, indigo ink, vermilion and marigold accents, serif figures, square corners and ruled ledger tables. It should read like a financial document, not a SaaS dashboard.

1. **Numbers come first.** Every screen leads with exact, aligned, clearly labeled figures.
2. **Scope is always visible.** The active Family/PAN, asset bucket, and period stay anchored in the top bar.
3. **Review before you commit.** Statement imports show `+ New`, `= Duplicate`, and `! Conflict` counts before writing to the ledger.
4. **Never rely on color alone.** Gains, losses, and reconciliation states always pair color with `▲`, `▼`, or explicit labels.
5. **Private by default.** One key (`P`) masks every rupee amount across tables and charts using fixed-width `₹ •••••` placeholders rather than CSS blur (which leaks digit count). PANs are always masked to `••••••XXXX` (`<PanText>`, `lib/pan.ts`); each shown PAN has an eye button that reveals that one PAN, and privacy mode masks them all with no reveal. Pickers and option lists only ever show the label and the masked PAN. An NPS PRAN is masked the same way by account kind (`******XXXX` in API, logs and API output, `••••••XXXX`/last four in screens) and account labels never show the raw PRAN; fund folios and other account numbers stay as stored, and logs only mask PRANs known from the database or following the word PRAN, never ordinary 12-digit numbers such as times. Tier I NPS holdings carry a visible **Locked** label that stays on one line on phones. On phones the NPS table keeps value and gain visible without sideways scrolling (cost, NAV and XIRR move under the scheme name), and a delete confirmation spans the full width of its row. A holding's Transactions table keeps its delete button in view at 390 px without sideways scrolling (the account moves under Type), and phone holding cards wrap long names at spaces beside Locked and a long quality badge while showing one "X of Y holdings" count while searching. The NPS charge form asks which account to use when several hold the scheme.

## Users, Devices & Accessibility

- **Desktop-first:** Designed for Linux browsers at 1280px+ with full keyboard and pointer ergonomics. Tablets and phones receive a responsive bottom navigation bar and `More` sheet.
- **Accessibility:** WCAG 2.2 AA contrast with visible 2px `--cv-accent` focus rings. Primary navigation and actions support keyboard shortcuts, and masked values announce `"amount hidden"` to screen readers.

## Tokens & Typography

Tokens live in `frontend/src/styles/theme.css` as CSS custom properties (`--cv-*`), read dynamically by ECharts via `frontend/src/charts/theme.ts`. Both light ("Khadi Paper & Indigo Ink") and dark ("Night Passbook") themes are tuned independently—not inverted—with `system` as the default.

| Role | Light | Dark | Use |
| --- | --- | --- | --- |
| `--cv-surface` / `--cv-rail` | `#f3ead8` / `#efe4cf` | `#10131c` / `#131724` | Khadi paper page background & left catalog rail |
| `--cv-surface-raised` / `--cv-surface-sunken` | `#f8f2e4` / `#eadfc8` | `#171c2a` / `#0d1018` | Sheets, table headers, sunken bands |
| `--cv-ink` / `--cv-ink-muted` | `#1b2748` / `#6a6254` | `#ece6d8` / `#9a9586` | Indigo ink & muted labels |
| `--cv-rule` / `--cv-rule-strong` | `#d3c3a5` / `#b3a07e` | `#2b3245` / `#3e475c` | Ruled ledger lines & borders |
| `--cv-accent` / `--cv-gold` | `#a83424` / `#94600c` | `#e0836c` / `#dfa74b` | Vermilion actions/focus & marigold second voice |
| `--cv-gain` / `--cv-loss` | `#1f5d43` / `#a83424` | `#64c99a` / `#e0836c` | Positive/negative deltas (always with `▲`/`▼`) |
| `--cv-warning` / `--cv-error` | `#94600c` / `#a83424` | `#e0aa50` / `#f08d7f` | Stale labels, conflicts, validation errors |
| `--cv-warning-ink` / `--cv-error-ink` | `#fff8ec` / `#fff8ec` | `#161816` / `#161816` | Text on `--cv-warning` / `--cv-error` fills (passes WCAG AA 4.5:1 in both themes) |

- **Chart palette:** `--cv-chart-1` … `--cv-chart-6` and `--cv-chart-area-from` / `--cv-chart-area-to` in `theme.css` are the only chart series colours, with a light and dark set chosen for contrast on both surfaces.
- **Self-hosted fonts (no CDN):** `@fontsource/inter` (UI labels and body), `@fontsource/source-serif-4` (figures, headings and the `¼` coin mark), and `@fontsource/ibm-plex-mono` (metadata, ISINs, folios, PANs, recovery keys, keyboard badges), using weights `400` and `600` only. Corners are square: `.cv-card` uses a 2px radius, a 1px rule and no shadow.
- **Motion:** Short transitions (110–200ms ease-out) for hover states and the slide-over panel; disabled under `prefers-reduced-motion`. Numbers never animate.

## Numbers & Money

All monetary figures and return rates render through `<Money>` and `<ReturnBadge>` (`frontend/src/components/money/Money.tsx`):

| Case | Format |
| --- | --- |
| INR in tables & detail panels | Indian grouping (`₹4,21,38,560`), whole rupees in dense tables, exact figures in detail/exports |
| INR in Summary figures & chart axes | Compact `₹1.25 L`, `₹4.21 Cr` |
| Change / delta | `▲ +₹12,430 (+2.4%)` / `▼ −₹12,430 (−2.4%)` using true minus `−` |
| Returns | Always labeled `TWR · portfolio` or `XIRR · your money` to 1 decimal place (`p.a.` when annualised) |
| Unavailable data | `—`, never `₹0` |
| Bonus-stripping tax adjustment | Shown separately from paid cost/invested: "Bonus-stripping adjustment" with the "Not verified" note on the holding, lot and Tax rows; paid cost stays "Invested" / cost basis, tax cost and average cost include the adjustment |
| Data quality | One shared `<QualityBadge>` (`components/common/QualityBadge.tsx`) reads the API's `quality` object from `core/ledger/quality.py` (states `exact`, `estimated`, `unknown`, `incomplete`). It names the reason in plain words, says how many items and how much value are affected (or that the amount is not known), and links to the screen that fixes it. Keyboard focus, hover and touch all open the explanation. Exact figures show no badge; unknown values render as `—`, never `₹0`. Never show a statement value or date as a known cost or purchase date |
| Feed freshness | `Prices as of 16 Dec · Last checked 23:30` (IST; the time alone when it is today). Staleness follows the data date, not the run time |
| Privacy mask active | Fixed-width `₹ •••••` (percentages stay visible) |

## Layout, Navigation & Shortcuts

```mermaid
flowchart LR
  rail["Left rail: Portfolio, Operations, Tax & System"] --- main["Top scope bar + main ledger area"] --- panel["Slide-over right panel: detail / manual entry"]
```

- **Navigation (`AppShell.tsx`):** A numbered contents spine on the left rail—**01 Summary**, **02 Holdings**, **03 Quality**, **04 Look-through**, **05 Imports**, **06 Reconcile**, **07 Tax**, **08 Settings**—with plain-text counts beside `Quality` (items to fix, readable at 390 px), `Imports` (stale feeds/statements) and `Reconcile` (unit mismatches). No icons on desktop; the ¼ coin seal and serif wordmark head the rail.
- **Scope bar:** Anchored at the top on portfolio, quality, tax, reconcile, and look-through views (`Family` or individual PAN + bucket filter `All`, `MFs`, `Stocks`, `ETFs`, `NPS`, `Fixed/Gold`), alongside privacy toggle, theme switcher, command palette trigger, shortcuts help, and sign-out.
- **Non-modal right panel (`RightPanel.tsx`):** From 1500 px, houses `HoldingDetailPanel` and `ManualEventPanel` without obscuring the underlying table or trapping Tab: focus stays on the page, Tab follows page order, Esc still closes the panel and returns focus to the row. Resizing across 1500 px keeps focus where it is, even in a form field; opening another row's panel while one is open makes Esc return to that second row. Below 1500 px it is a modal slide-over that traps focus. The command palette sits above an open panel, and only the topmost layer handles Tab and Escape. Deep-linked via URL hash (`#holdings?instrument=<id>`). A saved manual entry shows a status banner naming the account it went to, for example "Saved in Zerodha · HOME-1-111Q".
- **Keyboard shortcuts:** `⌘/Ctrl+K` opens `CommandPalette`, `P` toggles privacy masking, `/` filters the active `LedgerTable`, `?` opens the shortcut reference, `Esc` closes drawers/dialogs, and `g` + `o / h / d / t / i / r / l / s` jumps directly to each screen. Tab past an "Explain …" button with a fix link goes to the link, the next Tab goes on to the next page control (not back to the top), and Shift+Tab returns to the button; tabbing through Summary, Holdings, Look-through, Tax and an open holding panel reaches every control, including modal panel controls. While a PAN change re-previews, Commit is disabled and says "Checking…" rather than remembering the click. When Chavanni cannot be reached the page says "Chavanni can't be reached" and offers Try again instead of staying on Loading.

## Components, States & Copy

- **Custom UI primitives (`frontend/src/components/`):** `LedgerTable` (TanStack Table 8 with sticky headers, sticky first column, sorting, `/` filtering, and double-ruled totals footer; phone card views use the same filtered, sorted rows and totals), `LedgerChart` (ECharts 6), `CommandPalette`, `InfoTip`, and `ToggleSwitch`. Quality states are dotted-underlined mono labels, never boxed pills; the mutable cost warning appears once as an exception line under net worth.
- **Loading & errors:** Skeleton cards appear while loading tabs; errors render inline next to their cause with a top banner reserved for app-wide or sync faults. A read that cannot reach the server shows "Chavanni can't be reached" with a Try again button. A failed refresh on an open page shows the error and Try again beside the last figures with a note they are from the last successful load, and hides them when the person or scope changed so figures never stand under another person's name; the message clears when loading succeeds. A failed save form request with a save key says the entry may already be saved and pressing Save again is safe; other failed writes just say the server can't be reached.
- **Voice & disclaimers:** Say it once, where it changes a decision. Sentence-case, direct, action-oriented labels (`Commit`, `Export Schedule 112A CSV`); labels, not narration. One visible caveat per screen; full legal detail stays in the metric's explanation or a Basis disclosure. The `Tax` screen carries a persistent footer from `rules_disclaimer` in the API: *"Estimate, not tax advice. Rules checked against published sources on <date>. Not reviewed by a tax professional."* The date comes from `RULES_CHECKED_ON` beside the rule table, never from the frontend. Plain-language copy describes imports, balances and history; technical format names stay beside a plain description only where users need to recognise their files.
- **Phones:** Uncovered holdings on Look-through use cards at phone width (name, value, class, reason full width, disclosure) while the desktop table keeps all columns; the reason is never squeezed into a narrow column.
- **First run, empty states & sample data:** Every screen with no data shows what will appear there and what to do next; a neutral state such as Reconcile's "Nothing checked yet" never uses green or looks like a passed check. An empty installation opens with two starting choices (import a statement or explore sample data), with the detailed CAMS/KFintech CAS recommended and short steps included. While sample data is open, a permanent "Sample data" banner with a **Leave** button stays visible on every page, including phone width and dark/light themes, and every page shows the same layout as real data with made-up figures.
