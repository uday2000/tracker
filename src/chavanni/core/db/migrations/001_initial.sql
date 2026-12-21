-- Chavanni schema v1 (squashed baseline).
--
-- This single migration creates the complete current schema for a new database. Schema changes
-- from here on add a new numbered migration (002_..., 003_...) rather than editing this file.
-- Pre-release databases from the old multi-step migration chain are not upgraded.

CREATE TABLE pans (
    pan TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    is_primary INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    pan_id TEXT
) STRICT;

CREATE TABLE accounts (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    institution TEXT NOT NULL,
    external_id TEXT NOT NULL,
    owner_pan TEXT REFERENCES pans(pan),
    holding_pattern TEXT NOT NULL DEFAULT 'single',
    owner_confirmed_at TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    superseded_by INTEGER REFERENCES accounts(id),
    created_at TEXT NOT NULL
) STRICT;

CREATE TABLE instruments (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    isin TEXT UNIQUE,
    amfi_code TEXT,
    ticker TEXT,
    exchange TEXT,
    name TEXT NOT NULL,
    amc TEXT,
    category TEXT,
    sub_category TEXT,
    plan_type TEXT,
    option_type TEXT,
    sector TEXT,
    market_cap TEXT,
    ter TEXT,
    currency TEXT NOT NULL DEFAULT 'INR',
    metadata TEXT NOT NULL DEFAULT '{}'
) STRICT;

CREATE TABLE import_files (
    id INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL,
    filename TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'committed',
    summary TEXT NOT NULL DEFAULT '{}',
    UNIQUE(sha256, parser_version)
) STRICT;

CREATE TABLE import_file_coverage (
    import_file_id INTEGER NOT NULL REFERENCES import_files(id),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    coverage_start TEXT,
    coverage_end TEXT,
    PRIMARY KEY(import_file_id, account_id)
) STRICT;

CREATE TABLE ledger_events (
    id INTEGER PRIMARY KEY,
    event_type TEXT NOT NULL,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    trade_date TEXT NOT NULL,
    settle_date TEXT,
    quantity TEXT NOT NULL,
    price TEXT NOT NULL,
    amount TEXT NOT NULL,
    fees TEXT NOT NULL DEFAULT '0',
    currency TEXT NOT NULL DEFAULT 'INR',
    related_event_id INTEGER REFERENCES ledger_events(id),
    source_kind TEXT NOT NULL,
    import_file_id INTEGER REFERENCES import_files(id),
    dedup_key TEXT NOT NULL,
    occurrence_index INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    origin TEXT,
    UNIQUE(source_kind, account_id, dedup_key, occurrence_index)
) STRICT;

CREATE TABLE statement_snapshots (
    id INTEGER PRIMARY KEY,
    import_file_id INTEGER NOT NULL REFERENCES import_files(id),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    as_of TEXT NOT NULL,
    reported_units TEXT NOT NULL,
    reported_value TEXT,
    source_kind TEXT NOT NULL
) STRICT;

CREATE TABLE prices (
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    as_of TEXT NOT NULL,
    source TEXT NOT NULL,
    price TEXT NOT NULL,
    prev_close TEXT,
    currency TEXT NOT NULL DEFAULT 'INR',
    PRIMARY KEY(instrument_id, as_of, source)
) STRICT;

CREATE TABLE scheme_classification (
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    basis TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY(instrument_id, effective_from)
) STRICT;

CREATE TABLE job_runs (
    id INTEGER PRIMARY KEY,
    job_name TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    summary TEXT NOT NULL DEFAULT '{}',
    error TEXT
) STRICT;

CREATE TABLE dismissed_notes (
    note_key TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    until_date TEXT,
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE secrets (
    name TEXT PRIMARY KEY,
    nonce BLOB NOT NULL,
    ciphertext BLOB NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE webauthn_credentials (
    id INTEGER PRIMARY KEY,
    credential_id BLOB NOT NULL UNIQUE,
    public_key BLOB NOT NULL,
    sign_count INTEGER NOT NULL DEFAULT 0,
    transports TEXT NOT NULL DEFAULT '[]',
    label TEXT NOT NULL DEFAULT 'Passkey',
    created_at TEXT NOT NULL,
    last_used_at TEXT
) STRICT;

CREATE TABLE sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL DEFAULT 'full',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    user_agent TEXT NOT NULL DEFAULT ''
) STRICT;

CREATE TABLE recovery_keys (
    id INTEGER PRIMARY KEY,
    key_hash TEXT NOT NULL,
    salt BLOB NOT NULL,
    created_at TEXT NOT NULL,
    used_at TEXT
) STRICT;

CREATE TABLE bootstrap_tokens (
    token_hash TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_at TEXT
) STRICT;

CREATE TABLE app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE import_commits (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    import_file_id INTEGER NOT NULL REFERENCES import_files(id),
    -- JSON array of the instrument ids the file touches.
    instruments TEXT NOT NULL,
    content TEXT NOT NULL,
    content_sha TEXT NOT NULL,
    checksum TEXT NOT NULL
) STRICT;

CREATE TABLE saved_records (
    scope TEXT PRIMARY KEY,
    n INTEGER NOT NULL,
    last INTEGER NOT NULL,
    checksum TEXT NOT NULL
) STRICT;

CREATE TABLE corporate_actions (
    id INTEGER PRIMARY KEY,
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    action_kind TEXT NOT NULL,
    ex_date TEXT NOT NULL,
    record_date TEXT,
    allotment_date TEXT,
    ratio_num TEXT NOT NULL DEFAULT '1',
    ratio_den TEXT NOT NULL DEFAULT '1',
    detail TEXT NOT NULL DEFAULT '{}',
    source TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL,
    replaces_id INTEGER REFERENCES corporate_actions(id),
    retired_at TEXT,
    retired_reason TEXT CHECK (retired_reason IN ('edited', 'deleted')),
    new_instrument_id INTEGER REFERENCES instruments(id),
    CHECK ((retired_at IS NULL) = (retired_reason IS NULL))
) STRICT;

CREATE TABLE mf_portfolio_holdings (
    id INTEGER PRIMARY KEY,
    scheme_id INTEGER NOT NULL REFERENCES instruments(id),
    month TEXT NOT NULL,
    holding_isin TEXT NOT NULL,
    holding_name TEXT NOT NULL,
    weight TEXT NOT NULL,
    asset_type TEXT NOT NULL DEFAULT 'equity',
    sector TEXT,
    market_cap TEXT,
    is_hedged INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL
) STRICT;

CREATE TABLE nav_2018_01_31 (
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    fmv TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (instrument_id, source)
) STRICT;

CREATE TABLE statement_account_lists (
    id INTEGER PRIMARY KEY,
    import_file_id INTEGER NOT NULL REFERENCES import_files(id),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    as_of TEXT NOT NULL,
    complete INTEGER NOT NULL DEFAULT 1,
    source_kind TEXT NOT NULL,
    UNIQUE (import_file_id, account_id, as_of)
) STRICT;

CREATE TABLE skipped_conflicts (
    id INTEGER PRIMARY KEY,
    import_file_id INTEGER NOT NULL REFERENCES import_files(id),
    pan TEXT NOT NULL DEFAULT '',
    account_kind TEXT NOT NULL,
    account_institution TEXT NOT NULL,
    account_external_id TEXT NOT NULL,
    incoming_fingerprint TEXT NOT NULL,
    ledger_fingerprint TEXT NOT NULL,
    ledger_origin TEXT,
    created_at TEXT NOT NULL
) STRICT;

CREATE TABLE column_mappings (
    id INTEGER PRIMARY KEY,
    import_file_id INTEGER NOT NULL REFERENCES import_files(id),
    file_kind TEXT NOT NULL,
    signature TEXT NOT NULL,
    mapping_json TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;

CREATE TABLE instrument_links (
    id INTEGER PRIMARY KEY,
    old_instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    new_instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    action_id INTEGER REFERENCES corporate_actions(id),
    old_isin TEXT NOT NULL,
    new_isin TEXT NOT NULL,
    changed_on TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL,
    undone_at TEXT,
    moved_rows TEXT NOT NULL DEFAULT '{}',
    CHECK (old_instrument_id <> new_instrument_id)
) STRICT;

CREATE TABLE price_feed_candidates (
    isin TEXT NOT NULL,
    ticker TEXT NOT NULL,
    name TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    kind TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (isin, trade_date, source)
) STRICT;

CREATE TABLE user_actions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    after_commit INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('edit', 'delete', 'remove', 'add', 'link')),
    instrument_id INTEGER REFERENCES instruments(id),
    content TEXT NOT NULL,
    content_sha TEXT NOT NULL,
    checksum TEXT NOT NULL
) STRICT;

CREATE TABLE account_links (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    target_kind TEXT NOT NULL CHECK (target_kind IN ('demat', 'folio', 'separate')),
    instrument_id INTEGER REFERENCES instruments(id),
    holds_in_account_id INTEGER REFERENCES accounts(id),
    created_at TEXT NOT NULL,
    CHECK (holds_in_account_id IS NULL OR account_id <> holds_in_account_id),
    CHECK (
        (target_kind = 'demat' AND instrument_id IS NULL)
        OR (
            target_kind = 'folio'
            AND instrument_id IS NOT NULL
            AND holds_in_account_id IS NOT NULL
        )
        OR (
            target_kind = 'separate'
            AND instrument_id IS NOT NULL
            AND holds_in_account_id IS NULL
        )
    )
) STRICT;

CREATE UNIQUE INDEX idx_pans_pan_id ON pans(pan_id);

CREATE UNIQUE INDEX uq_accounts_active
    ON accounts(kind, institution, external_id)
    WHERE status = 'active';

CREATE INDEX idx_instruments_amfi ON instruments(amfi_code);

CREATE INDEX idx_instruments_ticker ON instruments(ticker);

CREATE INDEX idx_ledger_events_acc_inst_date
    ON ledger_events(account_id, instrument_id, trade_date, id);

CREATE INDEX idx_ledger_events_import_file
    ON ledger_events(import_file_id);

CREATE INDEX idx_ledger_events_related
    ON ledger_events(related_event_id);

CREATE INDEX idx_statement_snapshots_lookup
    ON statement_snapshots(account_id, instrument_id, as_of DESC);

CREATE INDEX idx_prices_inst_date
    ON prices(instrument_id, as_of DESC);

CREATE INDEX idx_job_runs_name_started
    ON job_runs(job_name, started_at DESC);

CREATE INDEX idx_import_commits_file ON import_commits(import_file_id);

CREATE INDEX idx_ledger_events_instrument
    ON ledger_events(instrument_id, trade_date);

CREATE INDEX idx_ledger_events_origin ON ledger_events(origin);

CREATE INDEX idx_corporate_actions_instrument ON corporate_actions(instrument_id);

CREATE INDEX idx_mf_portfolio_scheme_month ON mf_portfolio_holdings(scheme_id, month DESC);

CREATE INDEX idx_statement_account_lists_lookup
    ON statement_account_lists(account_id, as_of DESC);

CREATE INDEX idx_skipped_conflicts_lookup
    ON skipped_conflicts(pan, account_kind, account_institution, account_external_id, incoming_fingerprint);

CREATE INDEX idx_skipped_conflicts_file
    ON skipped_conflicts(import_file_id);

CREATE INDEX idx_column_mappings_lookup ON column_mappings(signature);

CREATE INDEX idx_column_mappings_file ON column_mappings(import_file_id);

CREATE INDEX idx_ledger_events_account_dedup
    ON ledger_events(account_id, dedup_key, occurrence_index);

CREATE INDEX idx_instrument_links_old ON instrument_links(old_instrument_id);

CREATE INDEX idx_instrument_links_new ON instrument_links(new_instrument_id);

CREATE INDEX idx_instrument_links_action ON instrument_links(action_id);

CREATE UNIQUE INDEX uq_instrument_links_active_old
    ON instrument_links(old_instrument_id)
    WHERE undone_at IS NULL;

CREATE UNIQUE INDEX uq_corporate_actions_live
    ON corporate_actions(instrument_id, action_kind, ex_date, COALESCE(new_instrument_id, 0))
    WHERE retired_at IS NULL;

CREATE INDEX idx_price_feed_candidates_ticker ON price_feed_candidates(ticker);

CREATE INDEX idx_user_actions_instrument ON user_actions(instrument_id);

CREATE UNIQUE INDEX idx_account_links_demat
    ON account_links(account_id) WHERE target_kind = 'demat';

CREATE UNIQUE INDEX idx_account_links_folio
    ON account_links(account_id, instrument_id) WHERE target_kind IN ('folio', 'separate');

CREATE INDEX idx_account_links_target ON account_links(holds_in_account_id);

CREATE TRIGGER pans_assign_pan_id
AFTER INSERT ON pans
WHEN NEW.pan_id IS NULL
BEGIN
    UPDATE pans SET pan_id = ('p' || printf('%012d', (random() & 9223372036854775807) % 1000000000000)) WHERE pan = NEW.pan;
END;

CREATE TRIGGER trg_ledger_events_no_update
BEFORE UPDATE ON ledger_events
BEGIN
    SELECT RAISE(ABORT, 'ledger_events is append-only; use REVERSAL events');
END;

CREATE TRIGGER trg_ledger_events_no_delete
BEFORE DELETE ON ledger_events
BEGIN
    SELECT RAISE(ABORT, 'ledger_events is append-only; use REVERSAL events');
END;

CREATE TRIGGER trg_corporate_actions_keep_user_changes
BEFORE INSERT ON corporate_actions
WHEN NEW.source <> 'manual'
 AND NEW.replaces_id IS NULL
 AND EXISTS (
    SELECT 1 FROM corporate_actions
    WHERE instrument_id = NEW.instrument_id
      AND action_kind = NEW.action_kind
      AND ex_date = NEW.ex_date
      AND retired_at IS NOT NULL
 )
BEGIN
    SELECT RAISE(IGNORE);
END;

CREATE TRIGGER trg_account_links_account_changed
AFTER UPDATE OF owner_pan, status, superseded_by ON accounts
WHEN NEW.owner_pan IS NOT OLD.owner_pan
  OR (NEW.status = 'superseded' AND OLD.status <> 'superseded')
  OR NEW.superseded_by IS NOT OLD.superseded_by
BEGIN
    DELETE FROM account_links WHERE account_id = NEW.id OR holds_in_account_id = NEW.id;
END;

CREATE TRIGGER trg_account_links_instrument_deleted
AFTER DELETE ON instruments
BEGIN
    DELETE FROM account_links WHERE instrument_id = OLD.id;
END;

INSERT OR IGNORE INTO app_settings (key, value, updated_at) VALUES
    ('staleness_cas_days', '35', '2026-01-01T00:00:00+00:00'),
    ('staleness_broker_days', '35', '2026-01-01T00:00:00+00:00'),
    ('staleness_nav_days', '3', '2026-01-01T00:00:00+00:00'),
    ('staleness_bhavcopy_days', '4', '2026-01-01T00:00:00+00:00');
