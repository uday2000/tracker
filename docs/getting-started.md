# Getting Started

Chavanni is designed to run locally on your Windows desktop. The basic setup uses a Python web server, a local SQLite database and a browser. A separate database server, broker credentials and administrator access are not required.

## Windows portable executable

A Windows x64 portable bundle is built by the **Windows portable bundle** GitHub Actions
workflow. When that workflow completes successfully, download the
`Chavanni-Windows-x64` artifact from its run page. Extract the ZIP to a folder you can
write to; the bundle includes the Python runtime, application dependencies and compiled
frontend, so Python, Node.js, uv and pnpm are not needed on the target PC.

This first version is a portable application folder with a command-line executable,
not yet a graphical installer. Follow [the bundle instructions](../packaging/windows/README.md)
for first-time database migration, passkey bootstrap and startup. Your data and encryption
key remain in the normal Windows user-profile folders, separate from the extracted app.

New to the app? Follow the [Beginner’s Guide](beginners-guide.md) for a complete first session, including statement import, portfolio checks and backups.

## What you need

Install these once:

- **Git for Windows** — to clone and update the source.
- **Python 3.12 (64-bit)** — the application runtime.
- **uv** — manages a project-local Python environment and installs Python packages.
- **Node.js 24** — used to build the browser frontend.
- **Corepack + pnpm 12.29.0** — installs frontend packages and runs the build.

Use the official installers/documentation for [Git](https://git-scm.com/download/win), [Python](https://www.python.org/downloads/windows/), [uv](https://docs.astral.sh/uv/getting-started/installation/), and [Node.js](https://nodejs.org/). No separate SQLite download is needed: Python includes SQLite support.

## Install and run (PowerShell)

Open PowerShell (a normal user terminal is sufficient):

```powershell
git clone https://github.com/uday2000/tracker.git
cd tracker

# Create the project-local .venv and install the locked Python dependencies
uv sync --python 3.12

# Enable Corepack and activate the pinned pnpm version
corepack enable
corepack prepare pnpm@12.29.0 --activate

# Install frontend packages and compile the production UI
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend build

# Initialise the local database and create the first passkey bootstrap token
uv run chavanni migrate
uv run chavanni auth bootstrap

# Local plain HTTP only; use http://localhost in your browser
$env:CHAVANNI_COOKIE_SECURE = "0"
uv run chavanni web --host 127.0.0.1 --port 8765
```

Keep that PowerShell window open while using Chavanni. Visit [http://localhost:8765](http://localhost:8765), paste the one-time bootstrap token and register a passkey. Save the recovery key shown during setup. Stop the server with **Ctrl+C**.

To start it again later, open PowerShell in the repository folder and run:

```powershell
$env:CHAVANNI_COOKIE_SECURE = "0"
uv run chavanni web --host 127.0.0.1 --port 8765
```

If port 8765 is busy, choose another port and use the same port in the browser URL. The bootstrap command is normally needed only for first setup; rerun it if the token expires before registration.

`CHAVANNI_COOKIE_SECURE=0` is for this localhost-only HTTP setup. Do not use it for a server exposed to another device. For LAN access, configure a hostname and HTTPS reverse proxy as described in [HTTPS, hostname and passkeys](#https-hostname-and-passkeys).

## Where your files live

By default on Windows:

- Data and SQLite database: `%LOCALAPPDATA%\Chavanni`
- Configuration and encryption key: `%APPDATA%\Chavanni`
- Python virtual environment: `.venv\` inside the cloned repository
- Frontend packages/build inputs: `frontend
ode_modules\` and `frontend\`

Set custom locations before running **every** Chavanni command and the server:

```powershell
$env:CHAVANNI_DATA_DIR = "D:\ChavanniData"
$env:CHAVANNI_CONFIG_DIR = "D:\ChavanniConfig"
```

Keep these folders private to your Windows account. The database contains your portfolio ledger; the config folder contains the master key used to protect saved secrets.

## First run and sample data

After signing in, an empty installation offers:

- **Import statements** — preview your statements before committing them.
- **Explore with sample data** — opens a made-up portfolio in a separate disposable database. A Sample data banner is shown; Leave returns to the real ledger.

Sample data lives under `<data_dir>\sample\` with its own database, imports, backups, locks and master key. Leaving removes only that verified sample folder. It does not change your real ledger. Sample mode does not run network feeds, scheduled jobs or price refreshes.

Avoid `uv run chavanni seed-demo` on an installation containing real data: that command seeds the **real** ledger. Use the browser's sample-data option instead.

## External data and network access

No broker login, trading API, paid API or cloud account is needed. The app can download public market/NAV/benchmark data when sync jobs run. Some optional per-holding price lookups request the ticker or mutual-fund scheme code for a holding; turn off **Per-holding price lookups** in Settings → Sync & Backups if you do not want those identifiers sent. See [Operations — What leaves your machine](operations.md#what-leaves-your-machine).

The basic web server binds to `127.0.0.1`, so other computers on your network cannot connect. It does not install itself as a Windows service or start at login. It runs only while the terminal process is running. Scheduled sync and backup jobs are checked for catch-up when the web server starts. Linux deployments can additionally run the native polling scheduler under systemd; see [Operations](operations.md#scheduled-jobs-and-price-data).

## HTTPS, hostname and passkeys

Passkeys are tied to the site address. WebAuthn supports `localhost` for a local HTTP trial; for access from another device use a stable DNS hostname and HTTPS. Do not expose plain HTTP or change the bind address to `0.0.0.0` on an untrusted network. See the [operations guide](operations.md) and [Caddy example](../deploy/Caddyfile).

## Updating

**Portable bundle:** there is no in-app updater. Download the latest successful `Chavanni-Windows-x64` artifact from the [Windows portable bundle workflow](https://github.com/uday2000/tracker/actions/workflows/windows-bundle.yml). Stop the running server with Ctrl+C, extract the new ZIP to a folder you can write to, and launch `Chavanni.exe` from that folder. Keep the existing data and configuration folders (`%LOCALAPPDATA%\\Chavanni` and `%APPDATA%\\Chavanni`) intact; they are separate from the application bundle. The app applies any required database migration when it starts. Keep a recent backup before upgrading.

**Source installation:** stop the server with Ctrl+C, open PowerShell in the repository, then:

```powershell
git pull --ff-only
uv sync --python 3.12
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend build
uv run chavanni migrate
```

Start the server again using the command above. Keep a recent backup; the app creates a checked pre-migration backup before upgrading an existing database. See [Backups and restore](operations.md#backups-and-restore).

## Linux direct installs, Caddy and systemd notes remain available for advanced deployments; this guide focuses on the Windows desktop workflow.
