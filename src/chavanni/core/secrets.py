"""Encrypted secrets storage using AES-256-GCM and a 0600 local master key."""

from __future__ import annotations

import os
import sqlite3
import stat
import time
from datetime import UTC, datetime
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from chavanni.core.config import Config
from chavanni.core.db.connect import write_tx


class SecretKeyError(RuntimeError):
    """Raised when the master key is missing or has unsafe file permissions."""


def _keyfile_path(config: Config) -> Path:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        cred_key = Path(cred_dir) / "chavanni-master-key"
        if cred_key.exists():
            return cred_key
    return config.config_dir / "master.key"


def master_key_path(config: Config) -> Path:
    """Where this install reads and writes its 32-byte master key."""
    return _keyfile_path(config)


def load_master_key(config: Config) -> bytes:
    """Load the 32-byte AES-256 master key, rejecting group/world-readable files."""
    path = _keyfile_path(config)
    if not path.exists():
        raise SecretKeyError(
            f"Master key not found at {path}. Run `chavanni secret set <name>` or create it first."
        )
    mode = stat.S_IMODE(path.stat().st_mode)
    if (mode & 0o077) != 0:
        raise SecretKeyError(
            f"Master key {path} has insecure permissions {oct(mode)}; must be 0600 (no group/other access)."
        )
    key = path.read_bytes()
    if len(key) != 32:
        raise SecretKeyError(f"Master key {path} must be exactly 32 bytes, got {len(key)}.")
    return key


def _wait_for_master_key(config: Config, path: Path, attempts: int = 100) -> bytes:
    """Read the key another process is writing; retry briefly while it is still empty/partial."""
    last: Exception | None = None
    for _ in range(attempts):
        try:
            return load_master_key(config)
        except SecretKeyError as exc:
            last = exc
            # A concurrent winner may have created the file but not finished its write yet.
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            if size == 32:
                # It may have finished just after our read failed; otherwise this is a real
                # problem (bad permissions or contents).
                try:
                    return load_master_key(config)
                except SecretKeyError as second:
                    last = second
                    mode = stat.S_IMODE(path.stat().st_mode)
                    if (mode & 0o077) != 0:
                        raise
                    if path.read_bytes().__len__() != 32:
                        raise
            time.sleep(0.005)
    raise last if last is not None else SecretKeyError(f"Could not read master key {path}.")


def ensure_master_key(config: Config) -> bytes:
    """Return existing master key or generate a new 0600 32-byte keyfile.

    Two processes starting without a key can both try to create it. O_EXCL makes one the winner;
    the loser reads the winner's key and never replaces it.
    """
    path = _keyfile_path(config)
    if path.exists():
        try:
            return load_master_key(config)
        except SecretKeyError:
            return _wait_for_master_key(config, path)
    config.config_dir.mkdir(parents=True, exist_ok=True)
    key = os.urandom(32)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _wait_for_master_key(config, path)
    try:
        view = memoryview(key)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    except BaseException:
        os.close(fd)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    else:
        os.close(fd)
    return key


def encrypt_secret(key: bytes, name: str, plaintext: str) -> tuple[bytes, bytes]:
    """Encrypt secret plaintext with AES-256-GCM and AAD=name."""
    nonce = os.urandom(12)
    aesgcm = AESGCM(key)
    ciphertext = aesgcm.encrypt(nonce, plaintext.encode("utf-8"), name.encode("utf-8"))
    return nonce, ciphertext


def decrypt_secret(key: bytes, name: str, nonce: bytes, ciphertext: bytes) -> str:
    """Decrypt secret ciphertext with AES-256-GCM and AAD=name."""
    aesgcm = AESGCM(key)
    data = aesgcm.decrypt(nonce, ciphertext, name.encode("utf-8"))
    return data.decode("utf-8")


def set_secret(conn: sqlite3.Connection, config: Config, name: str, plaintext: str) -> None:
    """Encrypt and upsert a secret in the secrets table."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("The secret name can't be empty.")
    key = ensure_master_key(config)
    nonce, ciphertext = encrypt_secret(key, name, plaintext)
    now = datetime.now(UTC).isoformat()
    with write_tx(conn):
        conn.execute(
            """
            INSERT INTO secrets (name, nonce, ciphertext, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                nonce = excluded.nonce,
                ciphertext = excluded.ciphertext,
                updated_at = excluded.updated_at
            """,
            (name, nonce, ciphertext, now),
        )


def get_secret(conn: sqlite3.Connection, config: Config, name: str) -> str | None:
    """Fetch and decrypt a secret by name, or return None if not present."""
    row = conn.execute(
        "SELECT nonce, ciphertext FROM secrets WHERE name = ?",
        (name,),
    ).fetchone()
    if row is None:
        return None
    key = load_master_key(config)
    return decrypt_secret(key, name, bytes(row["nonce"]), bytes(row["ciphertext"]))


def list_secret_names(conn: sqlite3.Connection) -> list[str]:
    """Return stored secret names (never values)."""
    rows = conn.execute("SELECT name FROM secrets ORDER BY name").fetchall()
    return [str(r["name"]) for r in rows]


def mask_pan(pan: str | None) -> str:
    """Mask PAN for logs, preserving only the last 4 characters."""
    if not pan:
        return "****"
    cleaned = pan.strip()
    if len(cleaned) <= 4:
        return "****"
    return f"******{cleaned[-4:]}"

