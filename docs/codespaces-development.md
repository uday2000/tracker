# Cloud development with GitHub Codespaces

This is the recommended development workflow if you do not want Python, Node.js, package managers, build dependencies, or a desktop IDE installed on your Windows computer.

## Start a cloud workspace

1. Open the Tracker repository on GitHub.
2. Select **Code** → **Codespaces** → **Create codespace on main** (or choose your feature branch).
3. Wait for the first build. The repository's `.devcontainer` configuration installs Python 3.12, Node.js 24, uv, pnpm and the locked project dependencies in the cloud workspace.
4. The workspace starts the API and Vite frontend. Open the forwarded **Tracker development preview** port (5173) from the Ports panel.

All editing, terminals, dependency installation, and test execution happen in the browser-hosted Codespace. Nothing beyond a browser is required on Windows.

## Daily workflow

- Open the Codespace from the repository's **Code** menu.
- Edit files in the browser editor. Vite provides frontend hot reload.
- The API and frontend logs are in `.codespace-logs/api.log` and `.codespace-logs/frontend.log`.
- Backend code changes currently require restarting the API process. Stop it with `kill $(cat .codespace-logs/api.pid)` and start it again with `CHAVANNI_COOKIE_SECURE=0 uv run chavanni web --host 0.0.0.0 --port 8765`.
- Run focused backend tests with `uv run pytest tests/path/to/test_file.py -q`; run the full backend suite with `uv run pytest`.
- Run frontend checks with `pnpm --dir frontend typecheck` and `pnpm --dir frontend test`.
- Commit and push your branch from the integrated terminal, then open a PR on GitHub.

## Data isolation and safety

A Codespace is a separate cloud machine. It does not automatically contain the SQLite database or portfolio data on your Windows PC. This is intentional: use sample/demo data for development and testing. Do not upload real statements, database files, passkeys, encryption keys, or other personal portfolio data to a development Codespace.

The preview is for development only. Keep the forwarded port private. Do not use this environment as a public or production Tracker deployment.

The app's normal user-profile data paths are local to the Codespace, so test data created there is separate from the data on your Windows computer. Codespaces storage persists between stop/start cycles, but should not be treated as the only backup of any data.

## Cost and cleanup

GitHub Codespaces includes a monthly allowance for personal accounts, with additional usage billed if enabled. Stop the Codespace when you are not using it; deleting it removes its cloud workspace and local uncommitted files. Check your GitHub billing settings and usage before extended sessions.

See [GitHub Codespaces billing](https://docs.github.com/en/billing/concepts/product-billing/github-codespaces) and [forwarding ports](https://docs.github.com/en/codespaces/developing-in-a-codespace/forwarding-ports-in-your-codespace).
