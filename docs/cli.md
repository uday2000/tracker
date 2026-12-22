# Command-line interface

For a source installation, run commands from the repository with `uv run chavanni ...`. For the Windows portable bundle, run `Chavanni.exe ...` from its extracted folder. Existing Docker deployments can use `docker compose exec web chavanni ...` / `docker compose run --rm web chavanni ...`.

Data commands accept `--sample` to use the disposable sample data set. Without it they use your real data and print `Data source: real data (...)` at the start. Read-only `--sample pans` and `--sample secret list` do not create sample data; if none exists they print `No sample data yet. Open the app and choose Explore with sample data first` and create nothing. Authentication and recovery always belong to the real installation and refuse `--sample`.

| Command | Purpose |
| --- | --- |
| `chavanni migrate [--yes]` | Apply SQLite migrations and enable WAL mode. Existing older databases print the from/to versions and `backups/pre-migration` folder and ask for confirmation; non-interactive runs need `--yes`. Fresh empty data folders need no prompt. |
| `chavanni web [--host 127.0.0.1] [--port 8765] [--forwarded-allow-ips ...]` | Serve the browser application and `/api/*`; prints the local URL. Passkeys require `localhost` or a domain name. |
| `chavanni scheduler [--poll-seconds 20]` | Run the database-backed IST scheduler for sync and backup jobs. |
| `chavanni pans` | List each PAN's label, opaque `pan_id` and masked PAN (never the full PAN). Read-only. |
| `chavanni import <file> [--source ...] [--password ...] [--pan ...] [--include-conflicts] [--unmatched-depository add\|skip] [--force-reparse] [--commit]` | Preview (default) or commit a statement file. `--commit` prints the committed line and runs a foreground price refresh. |
| `chavanni run <job>` | Run one job: `sync-nav`, `sync-nps-nav`, `sync-bhavcopy`, `sync-historical-nav`, `sync-historical-equity`, `sync-equity-metadata`, `sync-mf-portfolios`, `sync-benchmark`, `sync-all`, or `backup`. |
| `chavanni secret set <name>` / `chavanni secret list` | Store a secret from an interactive prompt (AES-256-GCM encrypted) or list secret names. `list` is read-only. |
| `chavanni auth bootstrap` / `chavanni auth create-session` | Issue a 15-minute single-use passkey bootstrap token or create a local full session ID. |
| `chavanni export-openapi --output <path>` | Write the FastAPI OpenAPI JSON schema without opening the database. |
| `chavanni seed-demo` | Seed a realistic two-PAN family demo portfolio into the **real** ledger unless `--sample` is passed. |
| `chavanni restore <file> [--yes]` | Replace the database with a checked backup (or decrypt an encrypted full backup, prompting for its passphrase). The current state is saved first. |
| `chavanni backup-encrypted <file> [--overwrite]` | Write one complete encrypted backup containing database, master key, config, installation id and raw statements. Alias: `backup-full`. |

**Schema upgrades:** `migrate` and the long-running `web` service upgrade the schema on start. Every other command refuses an out-of-date existing database, exits non-zero, and points you to `chavanni migrate`. Read-only listings (`pans`, `secret list`) read only an existing current-schema database and create nothing when it is missing or older. `restore` is the explicit recovery path for older backups.

Use `chavanni run --help` (or `Chavanni.exe run --help`) to list the exact one-shot job names. The normal Windows workflow does not expose a standalone scheduler command. The web app performs a due-job catch-up when it starts; it is not a continuously running scheduler. See [Operations](operations.md#scheduled-jobs-and-price-data) for the practical implications.\n\nFor more detail, see [Getting Started](getting-started.md), [Operations](operations.md), and [Development](development.md).
