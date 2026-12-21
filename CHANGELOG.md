# Changelog

Notable, user-readable changes for each Chavanni release, newest first. Each version's section is also used as the GitHub Release notes.

## [Unreleased]

### Changed
- Added a Windows x64 portable application bundle with the Python runtime, application dependencies and compiled frontend; no Python/Node.js toolchain is required on the target PC. It is a portable CLI bundle, not yet a graphical installer.
- Redesigned the manual transaction form so asset kind and event type come first, catalog search appears only for market assets, and the fields shown match the selected asset and event.
- Switching portfolio scope keeps the current page and state, caches each scope and prefetches sibling scopes in the background.
- Cached report/lot computations and faster Holdings/Quality loads keep pages responsive, and open tabs revalidate when the server ledger changes.

### Fixed
- Docker builds now install `git`, fixing dependency installation for the pinned `casparser` package.

## [0.3.2] - 2026-12-21

### Fixed
- Import demat CAS statements with the latest `casparser` fixes pinned from upstream: NSDL e-CAS statements no longer lose all demat accounts (and therefore equity holdings) to shifted duplicate text or drop Sovereign Gold Bond holdings.
- Refuse unreadable demat CAS statements with no accounts instead of accepting an empty import, and give NPS-only statements a specific explanation; warn when a CDSL account reports a balance but no holdings rows were read.
- Keep demat ETF and fund-of-funds classifications accurate through import and ledger reload, including truncated depository scheme names.
- On a fresh instance, use the PAN detected in a statement rather than showing a manual PAN field for every account, and when several accounts need a PAN show one shared field that can apply to all of them.

## [0.3.1] - 2026-12-21

### Fixed
- Signed-in API requests no longer return `401` when the browser has an unrelated `localhost` cookie containing JSON, such as Google's `g_state` cookie.
