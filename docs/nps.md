# NPS (National Pension System) holdings

Chavanni keeps NPS schemes in the same append-only ledger as other instruments. No database
migration is needed: the existing tables already hold the facts in the columns and `detail`
JSON described below.

## Model

- **Instrument (`kind = 'nps'`).** One instrument per scheme. `ticker` and
  `metadata.scheme_code` hold the scheme code, `amc` and `metadata.pension_fund_manager` the
  pension fund manager, `metadata.asset_class` is `E`, `C`, `G` or `A` when known (`null`
  otherwise), and `metadata.tier` is `I` or `II`. A scheme is identified by its scheme code
  and tier together. The display name is entered by the user or built from the manager,
  asset class and tier.
- **Account (`kind = 'nps'`).** One account per PRAN and tier. `institution` is `NPS Tier I`
  or `NPS Tier II` and `external_id` is the 12-character PRAN. A PRAN is a personal number:
  screens, previews, logs, errors and API output mask it to `******XXXX` (last four
  characters only); the raw value stays in the database and in the full ledger archive so a
  restore brings the account back.
- **Contributions.** Stored as `BUY` events with units (and an amount equal to units × NAV).
  `detail` carries `employee_amount`, `employer_amount` and `voluntary_amount` when the
  contribution split is entered; when any of the three is entered, all three must add up to
  the total amount. The split is optional, and edits and the Chavanni CSV accept the same
  fields.
- **Scheme changes.** Moving units between schemes (within a tier, or from Tier II to Tier I;
  Tier I → Tier II is refused) is a non-taxable move: exactly two rows share one `change_id`
  and are marked `nps_scheme_change` — a zero-cost `TRANSFER_OUT` for the units that left and
  a zero-cost `TRANSFER_IN` for the units that arrived. No cost, acquisition date, cost-known
  flag or source-lot id is stored on either row. Units leaving and units arriving are separate
  figures because the two schemes' NAVs can differ; the form, API (`units_out`/`units_in`) and
  Chavanni CSV (two rows, each with its own quantity) all take both. The form fills units arriving from the two NAVs on that date when
  both are known (`units_out × NAV_out ÷ NAV_in`) and says the statement's figure is better;
  otherwise the user types it. The source account is the PRAN's account for the source
  scheme's tier and the destination account is the PRAN's account for the destination tier,
  created if missing.
  Replay carries the cost, fees and original purchase dates through the exact `change_id`
  link (`match_nps_scheme_changes` in `core/ledger/moves.py`, the same matched-move mechanism
  own transfers and fund mergers use): the source FIFO lots close and their slices become the
  destination's lots, so a backdated contribution, charge, earlier change, edit, deletion or
  undone import always recomputes the right cost. Chains and same-day changes replay in
  dependency order; a cycle of changes between schemes settles with repeated replay passes.
  Arriving lots' shares are rounded to 8 decimal places and the last share is the exact
  remainder, so they add up to the arriving units with no sub-precision dust; NPS scheme-change
  partial-cost slices are rounded to paise and subtracted exactly from the source lot, so source
  plus destination cost equals what was paid. If the source has fewer units than left, the
  covered slices carry their cost and the missing part arrives with unknown cost (never shown as
  a known cost). Both rows of a change are one thing: deleting any row (single, bulk, removing
  an instrument, undo of an import) reverses both in one transaction, and the confirmation spans
  the row and says so. Editing one row is refused; delete the whole change and enter it again.
  Imports (CSV, conflict answers, archive) and manual transfers cannot bring in half a change; a
  CSV or manual `TRANSFER_OUT`/`TRANSFER_IN` without its complete pair is refused with the way
  to enter a scheme change. Scheme changes and charges use the ordinary shortfall check and
  confirmation as for a mutual fund. Imports check only the rows they insert or replace (and
  the existing rows of the same change), so a shortfall or odd NPS row already in the ledger
  never blocks an unrelated file, and the full ledger archive always exports and re-imports
  what the app can store. Archive validation looks at active rows only: a change whose rows are
  both reversed, or was fully removed, is never treated as half a change. Undo takes in the
  other scheme of every linked change repeatedly (so chains E→C→G are undone whole in either
  order), using both active ledger rows and the rows saved in the imports being replayed; both
  rows of a change are then reversed and restored together. Reassigning one NPS account to
  another PAN in Settings moves all active accounts of that PRAN (Tier I and Tier II) together,
  and the confirmation says so.
- **Charges taken by cancelling units.** Stored as a `TRANSFER_OUT` marked `nps_charge`,
  with zero amount. Units are cancelled without a taxable sale or an unvalued transfer, but
  the holding's cost stays on the remaining units, so the gain/loss shows the value lost.
  If cancelled units had an unknown cost, that unknown cost is carried on to the remaining
  holding as well, so a charge can never make an unknown cost look known. When a charge cancels
  every unit, its cost is carried to the next contribution in that scheme and tier (so nothing
  paid in disappears from the total). A charge that creates a shortfall uses the ordinary 409
  confirmation (`confirm_shortfall`).
- **NAV.** NPS scheme NAVs are stored in `prices` (source `protean_nps_nav` from the official
  bulk file, or `manual` when entered by hand). One validator is used by the feed, manual
  entry, CSV and archive: plain ASCII decimal digits, above zero, at most 15 digits before
  the decimal point and 8 after, no exponents or underscores. Feed rows must carry the date
  of the requested file and no future date; otherwise the whole file is refused. Like other
  prices they load for any NPS instrument that has ledger events, and the full ledger archive
  exports and imports them.
- **Returns.** After a scheme change, a scheme's own XIRR is left out with the reason
  "units moved between NPS schemes" (`nps_scheme_change`), shown in the holding, NPS panel,
  API. Person, family and whole NPS bucket returns still count both sides of the
  move. A contribution cannot silently change an existing scheme's manager or asset class;
  `DIVIDEND` and `INTEREST` for NPS are refused; contribution amounts use the same plain
  decimal limits as other event forms, names are length-limited with no control characters,
  and an NPS contribution needs a NAV above zero.
- **Data Health and ledger labels follow the replay.** When the replay carries the cost and
  purchase dates through a scheme change, its two rows show no "Cost unknown", "Purchase date
  unknown" or "Transfer value unknown" label and Data Health adds no such item. If part of a
  change really is unknown (typically too few units in the old scheme), Data Health shows one
  item naming the original old scheme and the missing contribution, with an action that opens
  that scheme to add it (not a second item for a later change in the chain); it never offers an
  edit of a scheme-change row (which is refused) or of a known contribution whose cost was made
  unknown by a charge. The same replay-aware event-quality rule fixes matched own-account
  transfers and linked fund mergers, whose carried cost and date were previously called unknown.
- **PRAN masking.** Masking follows the account kind, never a number's shape: fund folios
  stay exactly as stored. Logs mask PRANs the app knows from the database or that follow the
  word PRAN (including forms such as `PRAN is <12 digits>` and `pran=...`, with spaces or
  dashes); unrelated 12-digit numbers such as timestamps are left alone.

## Tax

NPS withdrawals, exit and annuity tax, and Tier II sales are **not supported**. The app
shows **"NPS tax isn't supported yet"** and never a figure or ₹0 as if it were known. NPS is
left out of realized capital gains, loss set-off, harvesting suggestions and bonus stripping.
Tier I is marked **Locked** and no screen offers to take money out of it. The holding detail,
NPS panel, tax report row and API output carry the same wording.

## Official bulk NAV source (off by default)

The automatic download of the daily NPS NAV bulk file published by **Protean eGov
Technologies Limited (NPS CRA)** is **off by default** and starts switched off (`app_settings
nps_nav_feed_enabled = false`):

`https://www.npscra.proteantech.in/download/NAV_File_DDMMYYYY.zip`

It is switched on only in **Holdings → NPS** with the "Download NPS NAVs automatically"
switch. Nothing is requested before the user switches it on. The switch sits beside one
sentence saying what is downloaded from where and a link to the terms.

### What its terms say

The Protean CRA Terms of Use (<https://www.npscra.proteantech.in/terms-of-use.php>, checked 19
December 2026) include:

> You may use information on the services purposely made available on the Website for
> downloading, provided that You (1) use such information only for your personal,
> non-commercial informational purpose and do not copy or post such information on any
> networked computer or broadcast it in any media, (2) make no modifications to any such
> information, and (3) do not make any additional representations or warranties relating to
> such documents.

The same terms reserve copying, reproduction, republication and distribution of the site's
content without prior written consent, and say:

> Without the prior written consent of the owner, modification of the materials, use of the
> materials on any other website or networked computer environment or use of the materials
> for any purpose other than personal, non-commercial use is a violation of the copyrights,
> trademarks and other proprietary rights, and is prohibited.

Those clauses mean the terms **do not clearly allow** a self-hosted server connected to a
network to fetch this file automatically: "do not copy … on any networked computer" and the
"networked computer environment" clause may conflict with a server's automatic download.
That is why the feed is off until the user chooses to turn it on. Chavanni does not claim the
terms allow it. A user who switches it on should make their
own choice about those terms; for a commercial use, or if unsure, leave it off and enter
NAVs by hand or import a full ledger archive with prices. When switched on, Chavanni sends
plain `GET` requests with the generic `User-Agent: Mozilla/5.0`, no cookies, no
authentication, nothing about the user or the project, and sends no holding, scheme, PAN or
PRAN list: it matches the downloaded file to local schemes by scheme code in the local
database and leaves its content unmodified locally. A sync makes at most a few requests (one
per recent weekday, looking back at most 7 calendar days for the latest published file).
HTTP 429/5xx answers are treated as errors and retried on the next run; a night with no
published file does not invent a NAV.

### Format and how stable it looks

The ZIP contains `NAV_File_DDMMYYYY.out`, a headerless comma-separated text file with six
columns:

```
NAV date (MM/DD/YYYY), PFM ID, PFM name, scheme ID, scheme name, NAV
```

A file observed on 17 December 2026 (`NAV_File_17122026.zip`, fetched 19 December 2026)
contained 295 rows, including a `__MACOSX/._...` metadata entry in the ZIP (ignored) and
values such as `12/17/2026,PFM001,SBI PENSION FUNDS PRIVATE LIMITED,SM001003,SBI PENSION
FUND SCHEME E - TIER I POP,59.0291`. The file for 18 December 2026 was not yet published
when checked on the morning of 19 December 2026 (HTTP 404), so the sync falls back over the
last few weekdays. The date-in-filename URL pattern appears stable (public references use it
for earlier dates), but it is an undocumented website download rather than a published API;
a change to it is detected as a failed sync and reported in Data Health. Parsing is strict:
a wrong number of columns, an invalid date, a future date, a row date that does not match
the requested file, an invalid PFM ID, scheme code, name or NAV (plain decimal, above zero,
at most 8 decimals), a duplicate conflicting row, or a damaged/empty ZIP refuses the whole
file before any price is written, so a bad file changes nothing. Only schemes already in the
ledger get prices; the catalogue is not created from the feed.

### Alternative not shipped

NPS Trust publishes `https://npstrust.org.in/nav-report-excel` (a tab-separated file, about
35 KB and 282 rows on 18 December 2026, columns `ID`, `DATE OF NAV`, `PFM NAME`,
`SCHEME ID`, `SCHEME NAME`, `NAV VALUE`). It is not used: the NPS Trust site has a
Disclaimer and Privacy Policy but no terms allowing automated downloading or reuse, and its
footer says "All rights reserved". Without a clear permission for a private user to download
it automatically, Chavanni does not fetch it.

### Entering a NAV without the feed

Use **Holdings → NPS → Enter NAV** (`POST /api/nps/schemes/{instrument_id}/nav`, stored with
source `manual`), or leave the switch off and import a full ledger archive whose `prices.csv`
carries `protean_nps_nav`/`manual` price rows. Missing or old NPS NAVs appear in Data Health
as `price_missing` / `price_stale` through the same quality model as other holdings.
