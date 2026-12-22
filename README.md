# Chavanni

**Chavanni** is a local-first portfolio and Indian tax workbench for a multi-PAN household — stocks, mutual funds, SGBs, EPF/PPF and NPS, with no paid APIs and your ledger kept on your own machine.

## Showcase

![Chavanni demo walkthrough](docs/assets/demo.gif)

| Overview | Holdings & Lot Detail |
| --- | --- |
| ![Overview](docs/assets/overview.png) | ![Holdings](docs/assets/holdings.png) |

| Overlap & Look-Through | Tax & Schedule 112A (Dark Theme) |
| --- | --- |
| ![Overlap and Risk](docs/assets/overlap.png) | ![Tax and Schedule 112A](docs/assets/tax-dark.png) |

## Features

- **Multi-PAN family ledger** — family or per-PAN scope, immutable append-only SQLite WAL history, manual entries and undoable imports.
- **Statement imports** — password-protected CAMS/KFintech and NSDL/CDSL CAS PDFs, HDFC Securities Equity Trade Report / AGTS CSV, Zerodha tradebooks, CDSL Easi DPC9/UDiFF and Chavanni CSV, with preview, duplicate/conflict handling and reconciliation.
- **Portfolio analytics** — TWR vs Nifty 50 (percentage points), XIRR, look-through company exposure, fund overlap, fee drag, Data Health and margin notes.
- **Tax & income** — Schedule 112A, realized gains, harvesting, dividends/interest and a downloadable tax pack; estimates are clearly marked and are not tax advice.
- **Private by default** — passkey sign-in, masked PANs and amounts, encrypted secrets, encrypted full backups, and a CLI for setup and maintenance.

## Quickstart (Windows)

**No developer tools needed:** download the latest successful [Windows portable bundle](https://github.com/uday2000/tracker/actions/workflows/windows-bundle.yml) from its workflow run artifacts, extract the ZIP to a writable folder, and follow [the Windows bundle instructions](packaging/windows/README.md). It includes the runtime, Python dependencies and compiled frontend; Python, Node.js, uv, pnpm, Chromium or Playwright are not needed on the target PC. This is a portable command-line application folder, not yet a signed graphical installer.

For a source checkout or development setup, Chavanni also runs locally on Windows. See the [Windows development workflow](docs/windows-development.md) for a one-time setup script, a double-click launcher, hot reload and daily update instructions. Install Python 3.12, [uv](https://docs.astral.sh/uv/), and Node.js 24 with pnpm, then open PowerShell:

```powershell
git clone https://github.com/uday2000/tracker.git
cd tracker
uv sync --python 3.12
corepack enable
corepack prepare pnpm@12.29.0 --activate
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend build
uv run chavanni migrate
uv run chavanni auth bootstrap
$env:CHAVANNI_COOKIE_SECURE = "0"
uv run chavanni web --host 127.0.0.1 --port 8765
```

Open [http://localhost:8765](http://localhost:8765) and paste the one-time bootstrap token to register your passkey. Your database and configuration are stored under your Windows user profile (`%LOCALAPPDATA%\\Chavanni` and `%APPDATA%\\Chavanni` by default). You can override these locations with `CHAVANNI_DATA_DIR` and `CHAVANNI_CONFIG_DIR`.

Import HDFC Securities Equity Trade Report / AGTS CSV files, CAMS/KFintech CAS PDFs, and NSDL/CDSL statements from the Inbox. Imports are previewed before they are committed; repeated rows are deduplicated. No broker login or live trading connection is required.

## Documentation

- [Beginner’s guide](docs/beginners-guide.md) — a step-by-step first-day walkthrough.
- [Documentation index](docs/README.md) — getting started, user guide, backups, security, CLI and FAQ.
- [PDF anonymizer](tools/pdf_anonymizer/README.md) — separate local desktop utility for preparing synthetic/redacted PDF fixtures.
- [Changelog](CHANGELOG.md)
- [Architecture](docs/architecture.md) · [Tax rules](docs/tax-rules.md) · [Tax examples](docs/tax-examples.md) · [Design language](docs/design-language.md) · [NPS](docs/nps.md) · [AMFI fund class decisions](docs/amfi-fund-class-decisions.md)
- [GitHub Issues](https://github.com/shantanugoel/chavanni/issues)

## License

MIT — see [LICENSE](LICENSE).
