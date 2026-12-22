# Development & Verification

Run the full check suite — ruff lint, privacy scan of tracked files, pytest suite, OpenAPI TypeScript schema drift check, TypeScript typecheck, Vitest component tests, Vite production build, first-page JavaScript size check and Playwright browser tests:

```bash
./scripts/check.sh
```

## Frontend checks

```bash
pnpm --dir frontend test               # Vitest component and helper tests
pnpm --dir frontend test:e2e           # build, then Playwright browser tests
pnpm --dir frontend test:e2e:install   # install Chromium into the Playwright cache if missing
pnpm --dir frontend build && node scripts/check_frontend_size.mjs  # first-page size check (limit 250 KB)
```

The browser tests start their own servers on free ports (chosen just before each starts, retried if taken, and confirmed with a CLI session so another process on that port is not mistaken for it). They use temporary databases under temporary `CHAVANNI_DATA_DIR`, `CHAVANNI_CONFIG_DIR`, `HOME` and XDG folders created and checked by the test setup.

Coverage includes:

- Shared servers for an empty database, one PAN, two PANs and the journey dataset; every page is checked in each data set.
- Sample mode opened in two tabs, checked for no outside requests, and left in one click.
- Phone layout at 360, 390, 768 and 1280 px for sideways scrolling or protruding elements (wide tables scroll inside their own box).
- Axe (`@axe-core/playwright`, MPL-2.0, development dependency only) on every page and tab in light and dark themes, plus open panels, dialogs, menus, popups and forms, failing on serious or critical findings.
- A keyboard-only statement import (choose file, answer PAN and conflicts, commit), phone holding cards, dialog and panel focus, command palette and pop-up notes.
- Child Python processes get a test-only `sitecustomize` hook that blocks and records outside network calls; a local proxy watcher checks the server made none. Tests never touch your real data folder or call AMFI, NSE or Yahoo.

Playwright Chromium is a development/CI browser-test dependency only; it is not required by the application or included in the Windows portable bundle. If it is missing from a development machine, run the install command above. No system packages are needed. The size check counts both first-page route chunks (`AuthScreen` and `OverviewPage`) and their static imports/preloads, not dynamically loaded pages or ECharts.

## Test policy

Tests assert behaviour, data, privacy and accessibility contracts. Do not pin prose, docs wording, comments, source strings or CSS class names unless that wording or format is the product (for example the tax disclaimer, privacy masks or export/status codes). Locate UI through roles, labels, URLs and stable `data-testid` hooks rather than copy.

## Privacy scan

`scripts/check_private_data.py` fails if any file tracked by git contains:

- PAN-shaped text in any case, including glued to other letters or digits (such as a PAN + date-of-birth CAS password), other than allow-listed made-up sample PANs
- a home-folder path (`/home/<user>/`, `/Users/<user>/`)
- a private hostname or address (`.lan`, `.local`, `.internal`, `.home.arpa`, `.ts.net`, RFC 1918 and Tailscale IPs)

Findings are printed masked. Sample PANs, public hosts and skipped files go in `scripts/privacy-allowlist.txt`; a single line can carry `privacy-scan: allow`. A personal domain the scan cannot recognise can be listed as a regular expression in the untracked file `.git/info/private-patterns` (in a Git worktree, the main checkout's). Binary files (a NUL byte in the first 8 KB: PDF, XLSX, images, UTF-16 text) are not scanned, so do not rely on this to protect committed statements.

## CI

GitHub Actions (`.github/workflows/ci.yml`) runs the same check script on every pull request and push to `main`, installing Python 3.12 dependencies with `uv sync --locked` and frontend dependencies with `pnpm install --frozen-lockfile`, caching the Playwright browser, and running pytest again beside it with `TZ=Asia/Kolkata` (the main run uses `TZ=UTC`).

`scripts/pytest.sh` runs the suite in parallel and then tests marked `speed` alone, because alongside other tests they measure how busy the machine is rather than the code.

## Releases

Releases are created by pushing a version tag; nothing is published manually from a branch. Add a concise bulleted release section for the version to `CHANGELOG.md` (`## [0.3.2] - YYYY-MM-DD`) covering what changed for users since the last release. Keep the version in sync in `pyproject.toml`, `uv.lock`, `src/chavanni/__init__.py` and `frontend/package.json`, commit the change to `main` after CI passes, then push the tag:

```bash
git tag -a v0.3.2 -m "Chavanni 0.3.2"
git push origin v0.3.2
```

Pushing a `vMAJOR.MINOR.PATCH` tag runs `.github/workflows/release.yml`, which:

1. Refuses the release unless the tag matches all three version declarations and `CHANGELOG.md` has a bulleted section for that version.
2. Creates a GitHub Release with that version's `CHANGELOG.md` highlights.

A failed verification stops the release before the GitHub Release is created.
