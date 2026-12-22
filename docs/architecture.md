# Architecture

> New to Chavanni? Start with the [Documentation index](README.md) and the [User guide](user-guide.md).

Chavanni is a local-first portfolio and Indian tax workbench for a multi-PAN household. The browser application and command-line tools share one Python domain library backed by a local SQLite WAL database. There is no separate database server, broker connection or cloud ledger.

## System overview

```mermaid
flowchart LR
  owner["Owner"] --> browser["Browser on this PC"]
  browser -->|"localhost + passkey"| web["FastAPI web app"]
  caddy["Optional Caddy TLS proxy"] --> web
  scheduler["Optional scheduler"] --> cli["Chavanni CLI"]
  web & cli --> core["Python domain library"]
  core --> db[("Local SQLite WAL database")]
  core -. optional public feeds .-> feeds["AMFI / NSE / public data"]
```

## Processes and repository layout

| Process | Entry point | Purpose |
| --- | --- | --- |
| Web workbench | `chavanni web` | Serves the compiled React application and authenticated `/api/*` endpoints. Binds to loopback by default. |
| CLI | `chavanni <command>` | Setup, migrations, imports, backups, restore, authentication bootstrap, diagnostics and one-shot jobs. |
| Scheduler | `chavanni scheduler` | Optional background runner for scheduled sync and backup jobs. |

- `src/chavanni/core/` contains SQLite access, the ledger, imports, feeds, analytics, tax calculations, jobs, settings and secrets.
- `src/chavanni/web/` contains the FastAPI application, authentication, request limits, security headers, schemas and API routes.
- `src/chavanni/cli/main.py` is the standard-library `argparse` entry point.
- `frontend/` contains the React/Vite single-page application. Node and pnpm are build-time tools; the compiled static files are served by the Python app.
- `src/chavanni/core/db/migrations/` contains the SQL schema baseline and future numbered migrations.
- `tests/` and `scripts/check.sh` cover backend, frontend, privacy and packaging checks.

## Data and runtime

### SQLite and migrations

SQLite is used directly through Python's standard library. Connections enable foreign keys and a busy timeout; writes use explicit transactions. The database runs in WAL mode.

Run `chavanni migrate` to initialize a new database or explicitly upgrade an existing one. The `web` service also ensures the schema is current at startup. Other CLI commands inspect the schema read-only and refuse to operate on an older database rather than silently changing it. Explicit migration creates a checked pre-migration backup before applying changes.

### Real and sample data

The real installation stores the database, raw imports, backups and lock files in the configured data directory. Sample mode uses a separate disposable database and its own folders. Authentication, passkeys, sessions and recovery always use the real installation; sample mode never redirects sign-in state into the disposable database.

### Ledger and calculations

Statement readers normalize source files into a common import preview. The preview exposes account matching, duplicates, conflicts and unresolved depository rows before the user commits anything. Committed events are append-only and undoable; imports are replayed through the same ledger rules as manual entries.

The ledger is the source for holdings, FIFO lots, realized gains, income, tax schedules, reconciliation and portfolio analytics. Financial arithmetic uses decimal values. Missing or uncertain cost, date and price information is represented explicitly rather than silently treated as zero.

### Cache and background work

`LedgerCache` shares parsed ledger snapshots across concurrent web requests. It checks SQLite's data version and the tables that affect ledger results, so writes from another process invalidate stale calculations. The web process performs a due-job catch-up when it starts; foreground `chavanni run <job>` commands use the same core job implementations. Outcomes are recorded in `job_runs`. The Windows-first workflow does not run a separate continuously polling scheduler process.

## Security boundaries

- The web server binds to `127.0.0.1` by default. Do not expose plain HTTP on a network; use a stable hostname and HTTPS reverse proxy for remote access.
- Passkey authentication protects API routes. Session cookies are hashed in the database, and recovery access is restricted to registering a replacement passkey.
- Data and configuration folders are private to the current OS user. The master key protects saved secrets with authenticated encryption.
- PANs are masked in UI and logs. URLs use opaque `pan_id` values, not raw PANs. Request middleware rejects PAN-shaped query keys and values before routing.
- Request-body limits are enforced before the application reads uploads. Statement parsing runs in a constrained child process with memory and time limits.
- Restore takes an exclusive database lock, validates the backup and stages the replacement before changing the live database. Encrypted full backups include the database, key, configuration and raw statements.

## Windows packaging

The Windows portable bundle freezes the Python application and its dependencies and includes the compiled frontend. It does not bundle Python, Node.js, uv, pnpm, Docker, Chromium or Playwright on the target machine. The user opens the app in an already-installed browser. The CLI remains available inside the same executable for setup and maintenance.

See [Getting started](getting-started.md), [CLI](cli.md) and [Operations](operations.md) for the practical workflows.
