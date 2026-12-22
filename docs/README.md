# Chavanni Documentation

Chavanni is a local-first Indian portfolio and tax workbench for a multi-PAN household. The Windows quickstart offers both a portable executable bundle (no developer toolchain required) and a native Python + SQLite setup; Linux remains supported. Your ledger is stored in a local SQLite WAL database.

## Start here

- [Beginner’s guide](beginners-guide.md) — a step-by-step first session, from first launch through statement imports, portfolio review and backups.

## User guide

| Guide | What it covers |
| --- | --- |
| [Getting started](getting-started.md) | Windows portable bundle, native install, first run, sample data, passkeys and updating; Linux deployment notes |
| [User guide](user-guide.md) | Imports, holdings and lots, reconciliation, Data Health, analytics, tax and income, settings |
| [Operations, backups & security](operations.md) | Data folders, what leaves your machine, scheduled jobs, backups and restore, privacy and access controls |
| [CLI](cli.md) | CLI commands, job names, setup, maintenance and recovery |
| [FAQ](faq.md) | Common setup, import, privacy and troubleshooting questions |
| [Development](development.md) | Checks, tests, frontend commands, privacy scan and CI |

## Standalone utility

- [PDF anonymizer](../tools/pdf_anonymizer/README.md) — a separate local desktop tool for preparing redacted PDF fixtures; it is not included in the main Windows bundle.

## Technical reference

- [Architecture](architecture.md) — processes, SQLite schema, ingestion pipeline, tax/analytics engine, interfaces and security
- [Tax rules](tax-rules.md) — each Indian tax rule with sources, evidence level and known code differences (not reviewed by a tax professional)
- [Tax examples](tax-examples.md) — worked examples with inputs, expected figures and workings (generated from test fixtures)
- [NPS](nps.md) — NPS holding model, scheme changes, charges, NAV feed terms and tax limits
- [Design language](design-language.md) — UI tokens, typography, number formatting, layout, accessibility and copy
- [AMFI fund class decisions](amfi-fund-class-decisions.md) — evidence behind mutual-fund tax-class classification

## Project

- [GitHub Issues](https://github.com/shantanugoel/chavanni/issues) — bug reports, planned features and enhancements
- [License](../LICENSE) — MIT
