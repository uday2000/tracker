# Operations, Backups & Security

## Data folders and permissions

| Path | Contents |
| --- | --- |
| `~/.local/share/chavanni/` (`CHAVANNI_DATA_DIR`) | `chavanni.db` and SQLite WAL sidecars, `imports/`, `backups/`, `locks/`, `sample/`, `active-mode` |
| `~/.config/chavanni/` (`CHAVANNI_CONFIG_DIR`) | `config.toml`, `master.key`, `installation_id`, optional `chavanni.env` for systemd |

Folders are created `0700` and files `0600`. Every `chavanni` command sets a `077` umask first, and startup removes group/other permissions from looser files under the database, config, `imports/`, `backups/` and `locks/` without changing the owner's permissions. It never touches unrelated files in a shared folder. A file owned by another user is reported, not modified.

A `CHAVANNI_DATA_DIR` or `CHAVANNI_CONFIG_DIR` set to an empty or whitespace-only value is refused with a clear error instead of falling back to the default.

## What leaves your machine

Your ledger, statements and PANs stay in your local database. Chavanni does download public market data. These are all external services it contacts:

| Service | When | What it receives | Reveals holdings? |
| --- | --- | --- | --- |
| AMFI (`portal.amfiindia.com`) | `sync-nav`; immediate refresh after an action adds an unpriced fund or ETF | Request for `NAVAll.txt`, the same file for everyone | No |
| NSE archives (`nsearchives.nseindia.com`, `niftyindices.com`) | `sync-bhavcopy`, `sync-equity-metadata`; immediate refresh after an action adds an unpriced stock, ETF or SGB | Requests for daily bhavcopy and index constituent lists | No |
| Protean CRA (`www.npscra.proteantech.in`) | **Off by default.** Only after enabling "Download NPS NAVs automatically" in Holdings → NPS: `sync-nav` / `sync-all` when an NPS scheme is held, `sync-nps-nav`, and immediate refresh after adding an unpriced NPS scheme | Plain GET for the daily public `NAV_File_DDMMYYYY.zip`, same file for everyone; no scheme, holding, PAN or PRAN is sent | No |
| GitHub (`api.github.com` and release downloads) | `sync-mf-portfolios`, `sync-historical-nav`; immediate refresh after adding an unpriced fund or ETF | Requests for `captn3m0/india-mutual-funds-info` and `captn3m0/historical-mf-data` archives | No |
| mfapi.in | `sync-benchmark` | One fixed index fund (scheme `120716`, Nifty 50 benchmark proxy), the same request for every user | No |
| Yahoo Finance | `sync-benchmark` fallback | Nifty 50 index (`^NSEI`) | No |
| **mfapi.in** | `sync-historical-nav` (also `sync-all`, and immediate refresh after adding an unpriced fund or ETF) | **AMFI scheme code of each mutual fund or ETF you hold**, one request per fund | **Yes**, unless per-holding lookups are off |
| **Yahoo Finance** | `sync-historical-equity` (also `sync-all`, and immediate refresh after adding an unpriced stock, ETF or SGB) | **Ticker of each stock, ETF or SGB you hold**, one request per ticker | **Yes**, unless per-holding lookups are off |

Every service also sees your IP address and request time. No request carries a PAN, name, amount or quantity. **Sample mode** never runs feeds, scheduled jobs or price refreshes, so it makes no network requests.

### Turning off per-holding lookups

In **Settings → Sync & Backups**, turn off **Per-holding price lookups** (or set `per_holding_lookups_enabled` to `"false"` via `PATCH /api/settings/preferences` with `{"preferences": {"per_holding_lookups_enabled": "false"}}`). Then no request names a fund or ticker you hold: fund history comes only from the bulk `historical-mf-data` archive, stock/ETF/SGB history is not backfilled, and daily prices still fill in from the daily bhavcopy from then on. It is **on by default**.

### PANs in URLs and logs

URLs, API filters, note keys and links identify a PAN only by the opaque `pan_id` from `/api/meta`. `chavanni web` refuses any request whose query contains a `pan`-like key or a PAN-shaped key/value, returning a plain `400` with no-store cache headers before authentication. The SPA strips such query parameters on load. Logs redact PAN-shaped text, including encoded forms. Criteria for which query forms are refused are in [Architecture](architecture.md#security).

## Scheduled jobs and price data

Job times and enablement live in **Settings → Sync & Backups** and are stored in the database with IST cron expressions. `chavanni scheduler` is the only scheduler (Docker Compose `scheduler` service or `chavanni-scheduler.service`); there are no cron timers.

- **Impossible schedules are refused.** A schedule that can never run within the next eight years (for example `0 0 30 2 *`) is rejected and the previous schedule kept. `0 0 29 2 *` is accepted and shows its next leap-year run.
- **Missed runs are made up once.** On startup, each enabled job whose scheduled time came after its last successful run runs once, one after another. A machine off for five days runs each job once. Changing a time to one already passed today does not start it immediately. A queued or running job is not started again.
- **NSE price gaps are filled.** `sync-bhavcopy` fetches the latest bhavcopy, then missing weekdays in the last 14 days (never before your first trade) for stocks, ETFs and SGBs in the ledger. Market holidays are recorded as no-data and not fetched again; temporary errors retry on the next run.
- **Data dates:** each feed run records the date of the data it fetched (`data_date`). Overview, Inbox and Settings show it as "Prices as of 16 Dec · Last checked 23:30" (IST), and staleness uses the data date, not the run time. A run that succeeds but returns only old prices is shown as old.
- **Only holdings and benchmarks keep daily prices.** Daily prices are stored and loaded for instruments with ledger events (including sold-out and bought-again holdings), benchmarks, and instruments needed by a calculation. After a web import, manual add, edit or undo leaves a holding unpriced, one background refresh fetches its current price and available history; if the network is down, the action still succeeds and the nightly sync fills gaps later. `chavanni import --commit` runs the refresh in the foreground after committing and reports failures in one line without changing the exit code.
- **NPS NAV feed:** off by default. When enabled, `sync-nav` also fetches the Protean bulk file for held NPS schemes; `sync-nps-nav` is skipped while disabled. See [NPS](nps.md).

## Backups and restore

Backups live under `<data_dir>/backups/`:

| Folder | Written by | Kept |
| --- | --- | --- |
| `daily/`, `monthly/` | `chavanni run backup` or a due-job catch-up when the web app starts | 14 daily, 12 monthly |
| optional second backup folder (`backup_second_dir`) | the same backup job, copied after the local copy | 14 daily, 12 monthly; old files pruned only when this installation wrote them (verified by metadata and content hash) |
| `pre-migration/` | `chavanni migrate` or a service upgrading an older schema, named `chavanni-v<old>-to-v<new>-<time>.db` | all |
| `pre-restore/` | `chavanni restore`, holding the database, master key, config, installation id and raw statements as they were before restore | all |

Every local copy uses SQLite's online backup API and passes `PRAGMA integrity_check` before being kept. Daily, monthly and second-folder copies are **database copies only** — they do not include the master key (so saved CAS passwords will not work), `config.toml` or raw statements. Use an encrypted full backup to move or fully recover those.

If the database being replaced by a restore is itself damaged, its files are copied unchecked into `pre-restore/chavanni-pre-restore-<time>-unverified/` and listed with a warning and no restore command. A failing migration retry reuses an unchanged checked pre-migration copy; a damaged copy is replaced.

### Restoring a local backup

Settings → Sync & Backups → **Database & Backups** lists copies from all four folders with a copyable restore command. To restore:

1. Stop the web server and any running CLI jobs. If you are using the legacy Docker Compose deployment, stop both `web` and `scheduler` services before restoring. Restore refuses while another `chavanni` process holds the database, and other commands refuse to start during a restore.
2. Run the restore:

   ```bash
   uv run chavanni restore ~/.local/share/chavanni/backups/daily/chavanni-2026-12-01.db
   ```

   Docker Compose:

   ```bash
   docker compose stop web
   docker compose run --rm web chavanni restore /data/backups/daily/chavanni-2026-12-01.db
   docker compose up -d
   ```

   The same command works for a `pre-migration` file (run `chavanni migrate` afterwards if older than the current schema) or a `pre-restore` bundle folder (to undo a restore). Use `uv run chavanni` outside Docker and `docker compose run --rm web chavanni` inside Docker.
3. Start the app again.

Before changing anything, `restore` checks that the file is readable SQLite, passes `PRAGMA integrity_check`, is a Chavanni database, and is not from a newer version of Chavanni. An older backup is upgraded on staging. Restoring replaces the database, master key, config, installation id and statements as one all-or-nothing operation: the current state is saved to `pre-restore/`, then files are swapped by rename. A failure or Ctrl-C rolls the swap back; if the process is killed, the next startup finishes or undoes the journal before opening the database. A refused file leaves everything unchanged, and the original backup file is never modified.

### Second backup folder

Set **second backup folder** in Settings → Sync & Backups (or `backup_second_dir` with `confirm_backup_second_dir` via `PATCH /api/settings/preferences`). It is unavailable while sample data is shown, and sample backups never write to a second folder.

A `.chavanni-backup-folder` marker carrying this installation's id is written **only once** when you save and confirm the folder. Afterwards, a missing marker is always a failure regardless of device or mount, so an unmounted drive's mount point cannot silently receive copies. To mark a new drive, save the folder setting again and confirm. The data folder, config folder, `backups/` and folders inside them are refused; folders on the same drive or missing folders are accepted with a visible warning. If another installation already marked the folder, it is refused unless you explicitly choose **Use this folder for this installation**; the other installation's copies remain untouched. Old copies are pruned only when their metadata and content hash belong to this installation. If the folder is unavailable, missing its marker, full or read-only, the local backup still succeeds and Settings/Data Health show the warning and the newest good copy.

### Raw statements

Raw statement files are kept unencrypted (owner-only, `0600`) under `<data_dir>/imports/`, named by SHA-256. They are never deleted or expired automatically. Settings shows the path, count and size. They are included in encrypted full backups, but not in the plain ledger CSV export.

### Complete encrypted backup and recovery on a new machine

`uv run chavanni backup-encrypted <file>` (alias `backup-full`), or **Download encrypted full backup** in Settings → Sync & Backups, writes one passphrase-protected file containing:

- a consistent copy of the database
- the master key
- `config.toml`
- the installation id
- every raw statement under `imports/` (subfolders included; symbolic links refused)

It refuses an existing destination unless `--overwrite` is given. The passphrase is never accepted as a command-line argument: the CLI prompts twice or reads one line from stdin, requires at least 12 plain UTF-8 characters, and never logs or stores it. The file uses authenticated AES-GCM chunks with a scrypt-derived key; a wrong passphrase, modified byte, reordered chunk or truncated file is refused without changing anything. The master key and unencrypted archive are never written to disk during backup, and the finished file is read back and verified before success is reported. Uncompressed size is capped at 2 GiB when creating or restoring the backup.

```bash
uv run chavanni backup-encrypted ~/chavanni-full-2026-12-19.chavanni-backup
```

To restore on a new machine, install Chavanni, point it at the desired data/config folders (or defaults), and run restore with the encrypted file; it prompts for the passphrase:

```bash
uv run chavanni restore ~/chavanni-full-2026-12-19.chavanni-backup
```

Docker Compose:

```bash
docker compose stop web scheduler
docker compose run --rm -it web chavanni restore /data/chavanni-full-2026-12-19.chavanni-backup
# add --yes after the file path if the new machine already has data to replace
docker compose up -d
```

Everything is decrypted and checked (database integrity/schema, manifest, master key, statement names, size) before touching the live data or config folders. Existing data is refused unless `--yes` is given; with `--yes` the current state is first saved to `backups/pre-restore/`, so the restore can be undone. Raw statements are restored with private modes (`0700` folders, `0600` files). Restoring the master key makes saved CAS passwords work again.

Passkeys depend on the WebAuthn relying party (`localhost` or your configured hostname in `config.toml`). Restored at the same address they work as before; after a hostname change they do not, so use the recovery key under Settings → Security & Secrets, or from a host shell run `uv run chavanni auth create-session` to register a new passkey.

## Security and access

- **Passkeys and recovery:** WebAuthn passkeys with a 128-bit base32 recovery key shown once. Recovery-key login grants a restricted session that can register a replacement passkey; the first passkey can also be registered from a full session created by `chavanni auth create-session`. Without a full session, registration needs a 15-minute single-use `chavanni auth bootstrap` token.
- **Sessions:** only SHA-256 session hashes are stored in the database. Settings lists active sessions (sign-in time, last seen, browser summary) and can sign out one or all others. Removing a passkey signs out every other session. The session cookie is `__Host-chavanni_session` (`Secure; HttpOnly; SameSite=Strict`) when `CHAVANNI_COOKIE_SECURE=1`.
- **Brute-force slowing:** wrong recovery keys and bootstrap tokens are counted per address and globally. After 5 failures from one address (25 overall), each further failure adds a wait doubling from 30 seconds to 15 minutes, answering `429` with `Retry-After` even for a correct secret during the wait. Failures are forgotten after an hour without any. Counters live in memory in one web process; a second web server on the same data folder refuses to start. The global wait means an attacker who can reach the app from any address can keep recovery login refused for everyone while guessing; the owner can still sign in from a host shell with `uv run chavanni auth create-session` or restart the server.
- **Proxy rate-limit caveat:** the Docker image and Compose file set `CHAVANNI_FORWARDED_ALLOW_IPS="*"`, so uvicorn trusts `X-Forwarded-For` from any peer and the per-address key uses the **leftmost** entry. A proxy that appends to the header (such as nginx's `$proxy_add_x_forwarded_for`) lets a client choose that key. Use a proxy that overwrites the header (Caddy does by default) or narrow `CHAVANNI_FORWARDED_ALLOW_IPS` to the proxy addresses. The global limit still applies either way.
- **Recovery key regeneration:** Settings → Security & Secrets can create a new recovery key at any time, including after the old one was used. The new key replaces the old one; it is shown once.
- **Browser protections:** every response carries a Content-Security-Policy (same-origin scripts, styles, fonts and connections; no framing; inline `style` attributes allowed for charts, no `<style>` elements or outside stylesheets), `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin`, and cross-origin isolation headers. API responses are `Cache-Control: no-store`; hashed assets are immutable and the SPA shell is `no-cache`. The server exposes no `/docs`, `/redoc` or `/openapi.json`; use `chavanni export-openapi` to export the schema.
- **Request limits:** sign-in routes are capped at 16 KB, JSON at 4 MB, statement imports at 54 MB, and GET/HEAD/DELETE/OPTIONS bodies at 16 KB. Requests over the limit get `413` and the connection closes; unauthenticated requests get `401` without reading the body. `deploy/Caddyfile` sets the matching body limit and a 60-second read timeout; plain uvicorn has no upload read timeout.
- **Excel/PDF parsing limits:** workbooks are opened in a memory- and time-limited child process (1 GiB, 60 seconds; 100 MB unpacked, 200,000 rows and 16,384 columns checked before reading), and PDFs in the same shared child (300 seconds). Password is passed over stdin, never arguments or environment; at most one child runs at a time, and other reads wait up to 60 seconds before returning a plain busy message. Results are JSON, never pickle.
- **Safe retries for manual saves:** each manual form makes a random idempotency key when opened; retries after a lost connection return the same saved result instead of adding duplicates, and a conflicting reuse of the key is refused. After a lost connection the message says the entry may already be saved and pressing Save again is safe.
