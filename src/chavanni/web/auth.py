"""Single-owner password authentication, browser sessions, and CSRF protection."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException, Request, Response, status

from chavanni.core.config import Config
from chavanni.core.db.connect import write_tx

SESSION_TTL = timedelta(days=7)
LAST_SEEN_INTERVAL = timedelta(seconds=60)
OWNER_PASSWORD_MIN_LENGTH = 12
_OWNER_DUMMY_SALT = b"chavanni-owner-login-dummy"
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]+$")


@dataclass(frozen=True, slots=True)
class SessionInfo:
    # The browser alone knows the cookie value; SQLite stores only its SHA-256 hash.
    session_id: str
    scope: str
    expires_at: str
    row_id: int = 0


def session_cookie_name(config: Config) -> str:
    return "__Host-chavanni_session" if config.cookie_secure else "chavanni_session"


def hash_session_id(session_id: str) -> str:
    """SHA-256 of a session cookie value generated from 256 random bits."""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def summarize_user_agent(user_agent: str | None) -> str:
    """Store a short browser/device summary rather than the raw user-agent header."""
    ua = (user_agent or "").strip()
    if not ua:
        return "Unknown device"
    for needle, name in (
        ("Edg/", "Edge"), ("EdgA/", "Edge"), ("OPR/", "Opera"),
        ("Firefox/", "Firefox"), ("FxiOS/", "Firefox"), ("CriOS/", "Chrome"),
        ("Chrome/", "Chrome"), ("Chromium/", "Chromium"), ("Safari/", "Safari"),
    ):
        if needle in ua:
            browser = name
            break
    else:
        browser = "Unknown browser"
    for needle, name in (
        ("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
        ("Windows", "Windows"), ("Macintosh", "macOS"), ("CrOS", "ChromeOS"),
        ("Linux", "Linux"),
    ):
        if needle in ua:
            return f"{browser} on {name}"
    return browser


def create_session(
    conn: sqlite3.Connection,
    *,
    scope: str = "full",
    user_agent: str | None = None,
    device: str | None = None,
) -> SessionInfo:
    """Create a session; return the cookie value while storing only its hash."""
    sid = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    expires = now + SESSION_TTL
    with write_tx(conn):
        conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now.isoformat(),))
        cur = conn.execute(
            """
            INSERT INTO sessions (token_hash, scope, created_at, expires_at, last_seen_at, user_agent)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                hash_session_id(sid), scope, now.isoformat(), expires.isoformat(),
                now.isoformat(), device or summarize_user_agent(user_agent),
            ),
        )
        row_id = int(cur.lastrowid)
    return SessionInfo(sid, scope, expires.isoformat(), row_id)


def list_sessions(conn: sqlite3.Connection, current_row_id: int | None) -> list[dict[str, Any]]:
    """List unexpired sessions, newest activity first, marking the caller's own session."""
    now = datetime.now(UTC).isoformat()
    rows = conn.execute(
        """
        SELECT id, scope, created_at, expires_at, last_seen_at, user_agent
        FROM sessions WHERE expires_at > ?
        ORDER BY last_seen_at DESC, id DESC
        """,
        (now,),
    ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "scope": row["scope"],
            "created_at": row["created_at"],
            "last_seen_at": row["last_seen_at"],
            "expires_at": row["expires_at"],
            "user_agent": row["user_agent"] or "Unknown device",
            "current": int(row["id"]) == current_row_id,
        }
        for row in rows
    ]


def revoke_session(conn: sqlite3.Connection, row_id: int) -> bool:
    with write_tx(conn):
        cur = conn.execute("DELETE FROM sessions WHERE id = ?", (row_id,))
    return cur.rowcount > 0


def revoke_other_sessions(conn: sqlite3.Connection, keep_row_id: int) -> int:
    """Sign out every session except the caller's."""
    with write_tx(conn):
        cur = conn.execute("DELETE FROM sessions WHERE id != ?", (keep_row_id,))
    return cur.rowcount


def set_session_cookie(response: Response, config: Config, session: SessionInfo) -> None:
    response.set_cookie(
        key=session_cookie_name(config),
        value=session.session_id,
        httponly=True,
        secure=config.cookie_secure,
        samesite="strict",
        path="/",
        max_age=int(SESSION_TTL.total_seconds()),
    )


def clear_session_cookie(response: Response, config: Config) -> None:
    response.delete_cookie(
        key=session_cookie_name(config),
        path="/",
        httponly=True,
        secure=config.cookie_secure,
        samesite="strict",
    )


def current_session(
    request: Request, conn: sqlite3.Connection, config: Config, *, touch: bool = True
) -> SessionInfo | None:
    sid = request.cookies.get(session_cookie_name(config))
    if not sid:
        return None
    now_dt = datetime.now(UTC)
    now = now_dt.isoformat()
    row = conn.execute(
        "SELECT id, scope, expires_at, last_seen_at FROM sessions WHERE token_hash = ?",
        (hash_session_id(sid),),
    ).fetchone()
    if row is None or row["expires_at"] <= now:
        return None
    if touch:
        try:
            stale = now_dt - datetime.fromisoformat(row["last_seen_at"]) >= LAST_SEEN_INTERVAL
        except ValueError:
            stale = True
        if stale:
            try:
                with write_tx(conn):
                    conn.execute("UPDATE sessions SET last_seen_at = ? WHERE id = ?", (now, row["id"]))
            except sqlite3.OperationalError:
                pass  # A busy database must not sign anyone out.
    return SessionInfo(sid, row["scope"], row["expires_at"], int(row["id"]))


def check_origin(request: Request, config: Config) -> None:
    """Enforce same-origin checks on unsafe methods to protect cookie-authenticated requests."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-site request blocked.")
    allowed = set(config.allowed_origins)
    host = (request.headers.get("host") or "").strip()
    if host and _HOST_RE.match(host):
        allowed.update((f"https://{host}", f"http://{host}"))
    origin = request.headers.get("origin")
    if origin is not None:
        if origin not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Origin '{origin}' is not allowed.",
            )
        return
    referer = request.headers.get("referer")
    if referer is not None:
        parsed = urlparse(referer)
        ref_origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""
        if ref_origin not in allowed:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Referer origin is not allowed.")
        return
    if session_cookie_name(config) in request.cookies:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Origin or Referer header required for cookie-authenticated requests.",
        )


def require_full_session(
    request: Request,
    conn: sqlite3.Connection,
    config: Config,
    *,
    touch: bool = True,
) -> SessionInfo:
    """Require an owner session against the real database, even while sample data is active."""
    controller = getattr(getattr(request.app, "state", None), "data_mode", None)
    real_config = controller.real_config if controller is not None else config
    ctx = getattr(request.state, "data_context", None)
    if ctx is not None and ctx.mode == "sample":
        from chavanni.core.db.connect import connect_ro

        auth_conn = connect_ro(real_config.db_path)
        try:
            return _require_full_session_on(request, auth_conn, real_config, touch=False)
        finally:
            auth_conn.close()
    return _require_full_session_on(request, conn, real_config, touch=touch)


def _require_full_session_on(
    request: Request, conn: sqlite3.Connection, config: Config, *, touch: bool
) -> SessionInfo:
    check_origin(request, config)
    session = current_session(request, conn, config, touch=touch)
    if session is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")
    if session.scope != "full":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Owner session required.")
    return session


def owner_setup_required(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM owner_credentials LIMIT 1").fetchone() is None


def _owner_password_digest(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)


def create_owner_credentials(conn: sqlite3.Connection, username: str, password: str) -> str:
    """Create the one permitted owner account; return its normalized username."""
    normalized = username.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,63}", normalized):
        raise HTTPException(
            status_code=422,
            detail="Username must be 3–64 characters: letters, numbers, dots, underscores or hyphens.",
        )
    if len(password) < OWNER_PASSWORD_MIN_LENGTH or len(password) > 1024:
        raise HTTPException(
            status_code=422,
            detail=f"Password must be between {OWNER_PASSWORD_MIN_LENGTH} and 1024 characters.",
        )
    salt = os.urandom(16)
    digest = _owner_password_digest(password, salt)
    now = datetime.now(UTC).isoformat()
    with write_tx(conn):
        if not owner_setup_required(conn):
            raise HTTPException(status_code=409, detail="Owner account is already configured.")
        conn.execute(
            "INSERT INTO owner_credentials (username, password_hash, salt, created_at) VALUES (?, ?, ?, ?)",
            (normalized, digest, salt, now),
        )
    return normalized


def verify_owner_credentials(conn: sqlite3.Connection, username: str, password: str) -> bool:
    """Verify the sole owner account with a constant-time digest comparison."""
    normalized = username.strip().lower()[:64]
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,63}", normalized):
        _owner_password_digest(password[:1024], _OWNER_DUMMY_SALT)
        return False
    row = conn.execute(
        "SELECT username, password_hash, salt FROM owner_credentials LIMIT 1"
    ).fetchone()
    salt = bytes(row["salt"]) if row is not None else _OWNER_DUMMY_SALT
    digest = _owner_password_digest(password[:1024], salt)
    if row is None:
        return False
    return hmac.compare_digest(normalized, str(row["username"])) and hmac.compare_digest(
        digest, bytes(row["password_hash"])
    )
