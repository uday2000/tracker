-- Add the single owner credential record. Existing sessions remain valid until they expire or are signed out.
CREATE TABLE owner_credentials (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash BLOB NOT NULL,
    salt BLOB NOT NULL,
    created_at TEXT NOT NULL
) STRICT;
