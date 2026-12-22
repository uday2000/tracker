# Windows development workflow

Use this workflow while changing and testing Chavanni. The portable ZIP is intended for release testing; it is not the development workflow.

## One-time setup

1. Install [Git for Windows](https://git-scm.com/download/win).
2. Install [Python 3.12](https://www.python.org/downloads/) (enable the Python launcher if offered).
3. Install [uv](https://docs.astral.sh/uv/getting-started/installation/).
4. Install [Node.js 24 LTS](https://nodejs.org/).
5. Install [Visual Studio Code](https://code.visualstudio.com/) if you want an editor. It is recommended but not required.
6. Open PowerShell and clone the repository once:

   ```powershell
   git clone https://github.com/uday2000/tracker.git
   cd tracker
   ```

7. Run the setup script:

   ```powershell
   Set-ExecutionPolicy -Scope Process Bypass
   .\scripts\dev-setup.ps1
   ```

The setup script installs the locked Python and frontend dependencies. It does not create, reset, or overwrite your portfolio database.

## Daily development

1. Open the tracker folder in Visual Studio Code (or your preferred editor).
2. Start the app by double-clicking dev.bat, or run .\dev.bat from PowerShell.
3. The script opens two terminals:
   - API: http://127.0.0.1:8765
   - Frontend: http://localhost:5173 (opens automatically)
4. Edit frontend files and Vite updates the browser through Hot Module Replacement. Python/backend changes require restarting the API terminal (Ctrl+C, then rerun its command).
5. Close both server windows when finished.

The Vite development server proxies /api requests to the local FastAPI server. Use the frontend URL (localhost:5173) while developing so browser requests and authentication cookies remain on the same origin.

## Updating your checkout

From the repository folder:

```powershell
git pull
```

If dependency files changed, rerun:

```powershell
uv sync --python 3.12 --dev
pnpm --dir frontend install --frozen-lockfile
```

You do not need to download or extract a ZIP for ordinary code changes.

## Tests and release checks

Run focused backend tests:

```powershell
uv run pytest tests/path/to/test_file.py -q
```

Run the backend suite:

```powershell
uv run pytest
```

Run frontend checks:

```powershell
pnpm --dir frontend typecheck
pnpm --dir frontend test
```

Build the frontend and portable Windows bundle only when you need to verify release packaging. Continue to use the workflow's Windows artifact for testing the packaged application.

## Data safety

The development server uses the same normal user-profile data/config locations as the portable application (%LOCALAPPDATA%\Chavanni and %APPDATA%\Chavanni unless overridden). This is deliberate so you can work with your existing local data without copying it into the repository.

- Stop the portable application before starting the development server; Chavanni permits only one web server per data folder.
- Do not run two Chavanni server instances against the same data folder.
- Back up your data before testing schema migrations or import changes.
- Never commit database files, secrets, raw statements, or personal portfolio data.
- CHAVANNI_COOKIE_SECURE=0 is set only for the local HTTP development server. Do not use this setting for a network-facing deployment.
