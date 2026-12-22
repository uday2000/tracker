# Beginner’s Guide: Your First Chavanni Session

This guide takes you from a fresh Windows download to a checked portfolio and a safe backup. Chavanni is a local, end-of-day portfolio and Indian tax workbench. It is not a broker, trading terminal, tax-filing service or cloud account.

## 1. Get the Windows app running

For the simplest setup, use the **Windows x64 portable bundle**:

1. Open the [Windows portable bundle workflow](https://github.com/uday2000/tracker/actions/workflows/windows-bundle.yml).
2. Open the latest successful run and download its `Chavanni-Windows-x64` artifact.
3. Extract the ZIP into a folder you can write to. Keep the extracted folder together; do not run the executable from inside the ZIP.
4. Open PowerShell in that folder and follow [the first-run commands](../packaging/windows/README.md).
5. Open `http://localhost:8765` in your browser and complete passkey registration with the one-time token printed by the bootstrap command.
6. Save the recovery key somewhere safe. It is shown once and is needed if you lose access to your passkey.

The bundle includes the runtime, dependencies and compiled frontend. You do not need Python, Node.js, uv, pnpm, Docker or Chromium on the target PC. You do need a modern browser. The bundle is a portable command-line application folder, not a signed graphical installer or an auto-starting desktop app.

Keep the PowerShell window running while you use Chavanni. Closing it stops the local web server. Your portfolio data is stored separately from the extracted app:

- Database, imports and backups: `%LOCALAPPDATA%\\Chavanni`
- Configuration and encryption key: `%APPDATA%\\Chavanni`

Do not delete these folders when replacing or updating the application bundle. See [Getting Started](getting-started.md) for a source/developer installation.

## 2. Understand the first screen and household scope

Chavanni supports a household with more than one PAN.

- Use the **Family** scope to see the combined household portfolio.
- Choose an individual PAN when reviewing one person's holdings or tax position.
- Use the asset bucket selector to narrow the view to mutual funds, stocks, ETFs, NPS or fixed/gold assets.
- PANs and rupee amounts are masked in privacy mode. Use the privacy control when sharing or screen-sharing the app.

If this is a brand-new installation, you can explore **sample data** before importing real statements. Sample mode uses a separate disposable database and does not modify your real ledger. Leave sample mode using its banner before importing your own files.

**Important:** Do not run `Chavanni.exe seed-demo` (or `uv run chavanni seed-demo`) in a real installation just to explore. The CLI demo command seeds the real ledger. Use the browser's sample-data option instead.

## 3. Prepare your statements

Start with the most complete, detailed statements you have. Depending on your holdings, Chavanni can read:

- CAMS and KFintech mutual-fund CAS PDFs (password-protected PDFs are supported).
- NSDL and CDSL demat CAS PDFs.
- HDFC Securities Equity Trade Report / AGTS CSV.
- Zerodha Console tradebook CSV/XLSX.
- CDSL Easi DPC9 and UDiFF CSV.
- Chavanni CSV and column-mapped CSV/Excel files.

For mutual funds, prefer a **detailed CAS with transaction dates and amounts**, not a summary-only statement. Summary statements may show current units or value without enough history to establish acquisition dates and costs.

Keep original statements private. They can contain PANs, addresses, account identifiers and transaction details. Chavanni stores imported source files locally so imports can be reviewed and re-read; they are included in encrypted full backups.

## 4. Import safely: preview first, then commit

1. Open **Inbox & Sync** and choose the statement import action.
2. Select one file. For a password-protected CAS, enter its password when prompted. You may save CAS passwords as encrypted local secrets if you choose.
3. Review the preview before committing:
   - **New** rows are proposed ledger events.
   - **Duplicate / already counted** rows have already been represented.
   - **Needs answer** means Chavanni needs a PAN, account or matching decision.
   - **Conflict** means the new statement disagrees with an existing record; inspect both values rather than blindly accepting it.
   - Depository rows may settle or explain broker trades already in the ledger.
4. Confirm the correct household member (PAN) and account for each statement. Check the masked PAN and account label carefully.
5. Commit only when the preview looks right. Repeat for other files.

For HDFC Securities, use the Equity Trade Report / AGTS CSV export. Confirm that the preview identifies HDFC Securities and that the buy/sell rows, dates, quantities, prices and charges look plausible. A trade report is not a substitute for a demat statement: import the corresponding NSDL/CDSL CAS as well when you need statement balances and holdings reconciliation.

Importing the same statement again should identify previously counted rows. If you see a conflict or an unexpected account, stop and investigate before committing.

## 5. Check holdings and data quality

After importing:

- **Holdings → Positions** shows current positions, units, cost and market value.
- **Open lots** shows the FIFO acquisition lots that drive realized gains and holding periods.
- **Ledger events** is the transaction history, including edits and reversals.
- **Reconcile** compares statement balances with the ledger at the statement date.
- **Data Health** highlights missing prices, unknown costs/dates, stale feeds, unmatched links and other gaps.

Do not interpret a missing value as zero. Chavanni deliberately marks information as unknown or incomplete rather than inventing a cost, acquisition date or gain. If a sale is missing its earlier purchase, import the earlier statement or enter the missing details only when you can substantiate them.

Use **Import history** to review a committed import or reverse it if needed. Reversal is not guaranteed for every older or interdependent import; read the confirmation and warnings before proceeding.

## 6. Review performance and tax worksheets

- **Overview** summarizes household net worth, invested capital, portfolio return (TWR), XIRR and freshness.
- **Overlap & Risk** estimates look-through company exposure from available fund and ETF disclosures. Review the coverage notes; partial disclosures do not describe the entire portfolio.
- **Tax & Income** is scoped to one PAN and financial year. Review realized gains, Schedule 112A, harvesting suggestions, dividends and interest.
- Download the tax pack when useful, then inspect its summary and incomplete-data notes.

Tax figures are worksheets and estimates, not tax advice or a filed return. Rules, exceptions and known limitations are described in [Tax rules](tax-rules.md). Do not use a worksheet as a substitute for checking the current law and your complete source records.

## 7. Protect your data and make a backup

Your local database is only one part of a recoverable installation. The configuration folder also contains the key used to protect saved secrets.

- Use **Settings → Sync & Backups** to inspect backups and configure an optional second backup folder.
- Use **Download encrypted full backup** (or `Chavanni.exe backup-encrypted <file>`) for a move to another PC. It includes the database, key, configuration and raw statements.
- Keep the backup passphrase separate from the backup file. It cannot be recovered if lost.
- Test your recovery plan before relying on it. Restore replaces current data; read the restore instructions and keep a current backup first.
- Keep your recovery key and passkey available. After changing the app's hostname, passkeys may need to be registered again.

The local app does download public market/NAV data. Optional per-holding lookups can disclose the fund scheme code or stock ticker to the relevant public data provider. See [What leaves your machine](operations.md#what-leaves-your-machine) and the setting to turn off per-holding price lookups.

## 8. Where to go next

- [Full user guide](user-guide.md) — imports, accounts, lots, reconciliation, analytics, tax and settings.
- [Operations, backups and security](operations.md) — data locations, network access, restore and privacy.
- [CLI reference](cli.md) — maintenance and one-shot jobs.
- [FAQ](faq.md) — common setup and import issues.
- [Architecture](architecture.md) — how the browser, Python library and SQLite ledger fit together.
- [PDF anonymizer guide](../tools/pdf_anonymizer/README.md) — a separate local desktop utility for creating redacted PDF fixtures. It is not included in the Chavanni Windows bundle; parser compatibility is not proof of complete anonymization.
