# FAQ

### Is Chavanni fully offline?

Your ledger, statements and PANs stay local, and there are no paid APIs. Chavanni downloads public market data from AMFI, NSE, mfapi.in, Yahoo Finance and GitHub; two history backfills can ask for your individual fund codes or stock tickers unless per-holding lookups are turned off. NPS bulk NAV download is off by default. Sample mode makes no network requests. See [What leaves your machine](operations.md#what-leaves-your-machine).

### Why can't I create a passkey on `127.0.0.1` or `http://192.168.x.x`?

WebAuthn only allows `localhost` or a domain name as the relying party, never an IP address. Open `http://localhost:<port>` locally, or configure a hostname and HTTPS as described in [Getting Started](getting-started.md#https-hostname-and-passkeys).

### The bootstrap token expired or I'm locked out of recovery login.

Run `uv run chavanni auth bootstrap` (or `Chavanni.exe auth bootstrap` with the portable bundle; inside Docker: `docker compose exec web chavanni auth bootstrap`) for a new 15-minute token. If the app is rate-limiting sign-in attempts, the owner can still get in from a host shell with `uv run chavanni auth create-session` (or restart the web server).

### Passkeys stopped working after a hostname change or restore.

Passkeys are tied to the WebAuthn relying party (`localhost` or your configured hostname). Sign in with the recovery key under Settings → Security & Secrets to register a new passkey, or create a full session from a host shell with `uv run chavanni auth create-session` and register one there. Restoring at the same address keeps passkeys working.

### Which statement files can I import? My summary CAS has no dates or prices.

Supported: detailed CAMS/KFintech CAS PDFs, NSDL/CDSL demat CAS PDFs, Zerodha Console Tradebook CSV/XLSX, CDSL Easi DPC9/UDiFF CSV, and Chavanni CSV or column-mapped files. Use the **detailed** CAS with transactions and folio dates; a summary CAS lacks dates and prices, so purchase dates and gains cannot be known from it.

### A figure says "Incomplete", "Cost unknown", "Purchase date unknown" or "can't compare". What do I do?

Chavanni never guesses a missing cost or purchase date; it marks the affected sales or units as unknown and excludes them from gains and tax rather than treating them as zero. Open **Data Health** to see the item, amount affected and the screen that fixes it, or **Reconcile** for statement differences. You can enter missing cost/date from Holdings when you know it, or import an earlier statement that contains the purchase.

### Why is a sale not counted as a gain?

A sale with no earlier purchase on record (for example because an earlier statement is missing) is listed under "Sales that need a cost, date, price or earlier purchase" instead of being treated as a zero-cost gain. Import the missing purchase or statement, or enter it manually, then review again.

### What is the difference between the Overview's TWR and XIRR?

**TWR · portfolio** measures portfolio performance against **Nifty 50**; the difference is shown in percentage points (`pp`). **XIRR · your money** reflects the timing and size of your own cashflows. Both are shown to one decimal place, with `p.a.` when annualised.

### Why is my PAN shown as `••••••XXXX`? How do I see it?

PANs are masked by default in screens and logs. Each shown PAN has an eye button that reveals that one PAN; privacy mode (`P`) masks all PANs and rupee amounts. URLs and API filters use opaque `pan_id`s rather than raw PANs.

### Is the tax estimate my actual tax liability?

No. It is a worksheet estimate, not tax advice or a filed return. The Tax & Income screen states the date rules were checked and lists what the estimate leaves out (for example surcharge, cess, slab-dependent gains, some loss set-off and TDS). Rules and evidence are in [Tax rules](tax-rules.md); worked examples are in [Tax examples](tax-examples.md).

### Does Chavanni support NPS tax or withdrawals?

NPS withdrawals, exit/annuity tax and Tier II sales are not supported. NPS is left out of realized gains, harvesting and set-off; Tier I is marked **Locked**. Contributions, scheme changes, charges and NAVs are supported. See [NPS](nps.md).

### Where is my data stored, and how do I move or back it up?

On Windows, data is in `%LOCALAPPDATA%\\Chavanni` and settings in `%APPDATA%\\Chavanni` by default. On Linux, data is in `~/.local/share/chavanni` and settings in `~/.config/chavanni`. Use **Settings → Sync & Backups** for daily/monthly backups, a second backup folder and encrypted full backups. A complete move to a new machine needs `chavanni backup-encrypted` (which includes the master key and raw statements) followed by `chavanni restore`. See [Backups and restore](operations.md#backups-and-restore).

### Delete the sample data — does it touch my real portfolio?

No. Sample data lives in its own folder with its own database, master key and backups. Click **Leave** in the sample banner; only the sample folder is deleted. The CLI uses real data unless `--sample` is passed.

### Why does a command say "run `chavanni migrate`"?

Only `chavanni migrate` and the long-running `web` service may upgrade the database schema. Other commands refuse an out-of-date database and leave it untouched. Run `uv run chavanni migrate` (or restart the web service) as described in [Updating](getting-started.md#updating).

### The server fails to start because port 8765 is in use.

Choose another port with `--port <number>` and open that URL. Ensure only one web server runs against a data folder; a second web server refuses to start so in-memory rate limits cannot be split across workers.

### How do I develop or run the test suite?

Run `./scripts/check.sh`. See [Development](development.md) for individual frontend, browser and privacy-scan commands.
