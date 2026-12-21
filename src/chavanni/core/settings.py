"""Persistent application settings."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from chavanni.core.db.connect import write_tx
from chavanni.core.feeds.lookups import PER_HOLDING_LOOKUPS_KEY
from chavanni.core.ingest.accounts import normalize_account_name
from chavanni.core.ledger.mutations import IGNORED_INSTRUMENTS_KEY
from chavanni.core.scheduler import SCHEDULED_JOBS, scheduler_setting_keys, validate_cron

if TYPE_CHECKING:
    from chavanni.core.config import Config

DEFAULT_SETTINGS: dict[str, str] = {
    "staleness_cas_days": "35",
    "staleness_broker_days": "35",
    "staleness_nav_days": "3",
    "staleness_bhavcopy_days": "4",
    IGNORED_INSTRUMENTS_KEY: "[]",
    # When "false", feeds never send a request that names a held fund or ticker (mfapi.in per
    # scheme, Yahoo per ticker); only bulk files that are the same for everyone are downloaded.
    PER_HOLDING_LOOKUPS_KEY: "true",
    # Off by default: the Protean CRA terms do not clearly permit a networked server to fetch it.
    "nps_nav_feed_enabled": "false",
    "backup_second_dir": "",
}
for _spec in SCHEDULED_JOBS:
    _en_k, _cron_k = scheduler_setting_keys(_spec)
    DEFAULT_SETTINGS[_en_k] = _spec.default_enabled
    DEFAULT_SETTINGS[_cron_k] = _spec.default_cron

ALLOWED_SETTING_KEYS = frozenset(DEFAULT_SETTINGS.keys())


def _hash_mcp_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def get_app_settings(conn: sqlite3.Connection) -> dict[str, str]:
    """Return all application settings merged with defaults.

    Rows that are not settings (internal feed state such as known market holidays) are left out.
    """
    out = dict(DEFAULT_SETTINGS)
    rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
    for r in rows:
        key = str(r["key"])
        if key in ALLOWED_SETTING_KEYS:
            out[key] = str(r["value"])
    return out


def normalize_setting_value(key: str, value: object) -> str:
    """Check and normalize one setting value; shared by saving and ledger export import."""
    if key not in ALLOWED_SETTING_KEYS:
        raise ValueError(f"Unsupported setting key '{key}'.")
    clean = str(value).strip()
    if key.endswith("_enabled"):
        low = clean.lower()
        if low in ("1", "true", "yes", "on"):
            return "true"
        if low in ("0", "false", "no", "off"):
            return "false"
        raise ValueError(f"Setting '{key}' must be boolean ('true' or 'false').")
    if key.endswith("_cron"):
        return validate_cron(clean)
    if key == IGNORED_INSTRUMENTS_KEY:
        try:
            parsed_ign = json.loads(clean or "[]")
        except json.JSONDecodeError as exc:
            raise ValueError("Setting 'ignored_instruments' must be a JSON array.") from exc
        if not isinstance(parsed_ign, list):
            raise ValueError("Setting 'ignored_instruments' must be a JSON array.")
        return json.dumps(parsed_ign)
    if key == "backup_second_dir":
        if not clean:
            return ""
        if "\x00" in clean or "\n" in clean or "\r" in clean:
            raise ValueError("The second backup folder must be a single folder path.")
        path = Path(clean).expanduser()
        if not path.is_absolute():
            raise ValueError("The second backup folder must be an absolute path.")
        return str(path)
    days = int(clean)
    if days < 1 or days > 3650:
        raise ValueError(f"Setting '{key}' must be between 1 and 3650 days.")
    return str(days)


def set_app_settings(
    conn: sqlite3.Connection,
    updates: Mapping[str, str],
    *,
    config: Config | None = None,
) -> dict[str, str]:
    """Validate and upsert application settings (second-folder marking is a Settings confirmation)."""
    now = datetime.now(UTC).isoformat()
    normalized = {k: normalize_setting_value(k, v) for k, v in updates.items()}
    with write_tx(conn):
        for k, clean in normalized.items():
            conn.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (k, clean, now),
            )
    return get_app_settings(conn)

