# User Guide

Chavanni is an end-of-day portfolio tracking and tax-worksheet workbench. It keeps an immutable, append-only ledger of every transaction and shows how each figure was derived.

## Navigation, scope and privacy

- **Left rail:** **Portfolio** (Overview, Holdings, Data Health, Overlap & Risk), **Operations** (Inbox & Sync, Reconcile), and **Tax & System** (Tax & Income, Settings). Warning badges show items needing attention.
- **Scope bar:** choose **Family** or a specific PAN and an asset bucket (`All`, `MFs`, `Stocks`, `ETFs`, `NPS`, `Fixed/Gold`). The scope stays visible across screens.
- **Privacy:** press `P` or use the Privacy button to mask every rupee amount across tables and charts with fixed-width `₹ •••••` placeholders. PANs are always masked to `••••••XXXX`; each shown PAN has an eye button that reveals that one PAN, while privacy mode hides all of them. Pickers and option lists show only the label and masked PAN. NPS PRANs are masked the same way.
- **Keyboard:** `Ctrl/Cmd+K` opens the command palette, `/` filters the active table, `?` shows shortcuts, `Esc` closes panels and dialogs, and `g` followed by `o/h/d/t/i/r/l/s` jumps to each screen.
- **Holding detail:** selecting a row opens a detail panel. From 1500 px it sits beside the table; on narrower screens it becomes a modal slide-over. It shows tax class, valuation history, and open FIFO lots with cost and acquisition date.

## Importing statements

Supported files:

- Password-protected **CAMS / KFintech mutual-fund CAS PDFs**
- **NSDL / CDSL demat CAS PDFs**
- **HDFC Securities Equity Trade Report / AGTS CSV**\n- **Zerodha Console Tradebook CSV/XLSX**
- **CDSL Easi DPC9 and UDiFF CSV**
- Universal **Chavanni CSV** and column-mapped CSV/Excel files

### Preview and commit

Inbox & Sync previews a file before anything is written. HDFC Securities Equity Trade Report / AGTS CSV files are detected as HDFC Securities tradebooks; the parser reads the report's trade rows and charge columns. The account is identified as HDFC Securities. As with every import, inspect the detected account, PAN routing, dates, quantities, prices and fees before committing. The preview reports `+ New`, `= Duplicate`, `Already counted`, `≈ Settles existing broker trades`, `? Needs answer`, and `! Conflict` rows, plus the account/PAN routing. Commit is refused until required answers are chosen.

- **Passwords:** encrypted saved CAS passwords are stored locally and can unlock later files. PDFs and workbooks are parsed in a bounded child process, so a damaged or oversized file returns a plain error without taking down the server.
- **Duplicates and conflicts:** matching rows are detected across repeated statements and files. Conflicts show the differing old and new values; skipped conflict choices are remembered and shown as "skipped before" on later imports.
- **Account ownership:** a statement or CSV row belongs to the chosen PAN, else the PAN in the file. Folio numbers, demat numbers and NPS PRANs are normalized (spaces, dashes and case ignored where appropriate). A real folio, depository number or PRAN owned by another single holder is refused with masked PANs rather than written to the wrong person; joint-holder rows go into the joint account. Made-up account names held by another PAN get their own `<name>-<last4>` account.
- **Depository statements and broker trades:** CDSL/NSDL rows are matched to broker trades for the same PAN and instrument within five calendar days. Statement balances are solved deterministically and add only units not already explained; a balance adding zero units is not a purchase. A sale with no earlier purchase on record is not treated as a zero-cost gain — it appears as needing a cost, date, price or earlier purchase.
- **Column matching:** unknown CSV/Excel files can be mapped to Chavanni fields with "Match the columns yourself". Saved mappings are reused when the columns match.

### Import history and undo

**Inbox & Sync → Import history** lets you review committed imports, reverse (undo) an import, and re-read a saved file after a parser fix. Undo replays the remaining imports and preserves edits, deletions and manual entries; new unmatched disposal units need confirmation. Imports from an older version or sharing an instrument with another import may not be undoable.

Removing a holding from Holdings does not make the same file re-add it: later imports report it as already imported. Tick **Ignore in future imports** to keep skipping it; restore ignored instruments in **Settings → System & Backups → Ignored Instruments**. Undoing every import holding those rows and importing again (or entering the transaction by hand) brings a removed holding back.

## Holdings, lots and manual entries

**Holdings** has three views:

- **Positions** — current holdings with weight, units, average cost, price/NAV and market value.
- **Open lots** — FIFO lots with acquisition date, units, cost and holding term.
- **Ledger events** — every transaction, edit and reversal in the append-only ledger.

Use **Add transaction / asset** to record buys, sells, opening balances, dividends, interest, splits, bonuses, EPF/PPF deposits and withdrawals, SGB issues, transfers and stated balances. Forms offer only event types valid for the chosen asset kind. Numbers use plain ASCII decimals; trade dates are `YYYY-MM-DD` and not in the future (IST).

If a manual entry, edit or delete would leave a sale larger than the recorded holdings on that date, the app stops and shows the shortfall. You can confirm to store the entry anyway and import the missing purchase later.

### NPS holdings

The Holdings page has a dedicated **NPS (National Pension System)** panel for Tier I and Tier II schemes:

- Contributions are purchases with units, NAV and an optional employee/employer/voluntary split.
- Scheme changes move units between schemes within a tier or from Tier II to Tier I (Tier I → Tier II is refused); cost and purchase dates carry through.
- Charges cancel units without a taxable sale and keep the remaining cost structure.
- Tier I is marked **Locked**. NPS withdrawals, exit/annuity tax and Tier II sales are not supported, and NPS is left out of gains, harvesting and set-off.
- Automatic NPS NAV download is **off by default**. Turn it on under the NPS panel to fetch Protean eGov's daily bulk NAV file, or enter NAVs manually. See [NPS reference](nps.md) for format, terms and limits.

## Reconcile and Data Health

- **Reconcile** compares statement balances with the replayed ledger at the statement date. It shows matches, mismatches, and "can't compare" where multiple explanations exist (for example two demats with different dates or missing purchases). A neutral "Nothing checked yet" shows before any statements exist.
- **Data Health** collects issues that make a figure estimated, unknown or incomplete: missing prices, stale feeds, unknown cost or purchase date, statement mismatches, missing broker/demat links, unreadable statements and similar. Each item says how many items and how much value are affected and links to the screen that fixes it.
- Figures use a shared quality model: `exact`, `estimated`, `unknown`, `incomplete`. Unavailable values show `—`, never `₹0`; a statement value or date is never presented as a known cost or purchase date.

## Portfolio analytics and overlap

- **Overview:** net worth, invested capital, unrealized P&L, **TWR · portfolio** against **Nifty 50** (shown as a percentage-point difference), **XIRR · your money**, asset and market-cap mix, freshness and timing notes.
- **Margins and notes:** proactive notes flag look-through coverage, regular-plan fee drag, tax-harvesting room and lots approaching long-term treatment. Notes can be snoozed and reappear if the issue grows or changes.
- **Overlap & Risk:** look-through company exposure combines direct shares with fund and ETF disclosures. Coverage covers only what a disclosure lists: base is shares, ETFs and funds at market value; SGB, EPF, PPF, bonds and other assets are excluded and listed as uncovered. Partial disclosure stays uncovered rather than being called cash or debt. The page also shows effective stock count (`1 / Σw²`), top-10 concentration, SEBI Feb-2026 pairwise fund overlap (`Σ min(wA, wB)`, hedged equity excluded), regular-plan fee drag, uncovered holdings with reasons, and fund/ETF look-through rows.
- **Fee audit:** compares regular-plan and direct-plan holdings to estimate annual commission drag and lists regular-plan funds detected.

## Tax & Income

The **Tax & Income** screen is per person and financial year:

- **Realized gains / Schedule 112A:** FIFO gains by section and rate (equity LTCG/STCG, debt and specified funds, other assets), with grandfathering at 31 Jan 2018 and split by the 23 July 2024 rate change. Shows `Cost & date unknown` and other incomplete warnings when a figure cannot be known.
- **Tax harvesting:** lists gains and losses available to realize, with suggestions for offsetting and exemption headroom. Restricted/unverified items are marked.
- **Dividends & Interest:** dividend and interest income by quarter, including EPF/PPF interest handling.
- **Download tax pack:** creates one zip for the selected PAN and FY containing a printable `summary.html`, `capital_gains.csv`, `capital_gains_totals.csv`, `schedule_112a.csv`, `income`, dividend-by-quarter and rules CSVs. It is downloadable even when incomplete; missing items are named in the summary. The in-app page also exports the Schedule 112A CSV directly.
- **Disclaimer:** the screen permanently shows the rules-checked date and: *"Estimate, not tax advice. Rules checked against published sources on <date>. Not reviewed by a tax professional."* Estimated tax leaves out surcharge, cess, slab-dependent gains, loss carry-forward and some other adjustments unless shown.
- Chavanni does not file returns, fetch emails, connect broker OAuth, execute trades or stream intraday ticks.

Tax rules, evidence levels and known differences are documented in [Tax rules](tax-rules.md); worked examples are in [Tax examples](tax-examples.md).

## Settings

- **Family:** add or edit PANs and labels, choose the primary PAN, and manage account ownership.
- **Accounts and links:** each account shows its owner's masked PAN. Broker accounts can be assigned to a demat ("Settles into"), and mutual-fund broker-to-folio links can be chosen per broker account and fund, or explicitly marked "these are separate units". Chavanni never guesses these links where doing so would change figures; Data Health asks only when a choice matters.
- **Sync & Backups:** per-feed schedule and enable/disable controls, feed staleness thresholds, per-holding price lookups toggle, backup and restore, second backup folder, encrypted full backup download, raw statement storage info, and ignored instruments.
- **Security & Secrets:** passkeys, recovery key regeneration, active sessions (sign out one or all others), encrypted secrets.
- **Appearance:** light, dark or system theme. The design system is documented in [Design language](design-language.md).
