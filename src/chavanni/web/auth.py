"""WebAuthn passkey authentication, bootstrap tokens, recovery keys, sessions, and CSRF protection."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException, Request, Response, status
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import InvalidAuthenticationResponse, InvalidRegistrationResponse
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from chavanni.core.config import Config
from chavanni.core.db.connect import write_tx
from chavanni.web.rate_limit import AuthRateLimits, auth_limits, client_address, reserve_attempt

SESSION_TTL = timedelta(days=7)
BOOTSTRAP_TTL = timedelta(minutes=15)
CHALLENGE_TTL = timedelta(minutes=5)

_CHALLENGES: dict[str, tuple[bytes, datetime, str, int | None]] = {}
_CHALLENGE_LOCK = Lock()
_MAX_CHALLENGES = 1000
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]+$")


# How often a request may write a session's `last_seen_at`; keeps reads from becoming writes.
LAST_SEEN_INTERVAL = timedelta(seconds=60)


@dataclass(frozen=True, slots=True)
class SessionInfo:
    # The value of the browser's cookie. Only the browser (and this object, for the request that
    # carries it) knows it: the database holds its SHA-256 hash (`token_hash`), so a copy of the
    # `sessions` table or a backup cannot be used to sign in.
    session_id: str
    scope: str  # 'full' | 'passkey_recovery_only'
    expires_at: str
    row_id: int = 0  # `sessions.id`: the handle the session list uses to sign a session out


def session_cookie_name(config: Config) -> str:
    return "__Host-chavanni_session" if config.cookie_secure else "chavanni_session"


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_bootstrap_token(conn: sqlite3.Connection) -> str:
    """Create a 15-minute single-use bootstrap token for first passkey registration."""
    raw = secrets.token_urlsafe(24)
    now = datetime.now(UTC)
    exp = now + BOOTSTRAP_TTL
    with write_tx(conn):
        conn.execute(
            """
            INSERT INTO bootstrap_tokens (token_hash, created_at, expires_at)
            VALUES (?, ?, ?)
            """,
            (_hash_token(raw), now.isoformat(), exp.isoformat()),
        )
    return raw


def _consume_bootstrap_token(conn: sqlite3.Connection, token: str) -> bool:
    th = _hash_token(token.strip())
    now = datetime.now(UTC).isoformat()
    row = conn.execute(
        """
        SELECT token_hash, expires_at, consumed_at FROM bootstrap_tokens
        WHERE token_hash = ?
        """,
        (th,),
    ).fetchone()
    if row is None or row["consumed_at"] is not None or row["expires_at"] < now:
        return False
    conn.execute(
        "UPDATE bootstrap_tokens SET consumed_at = ? WHERE token_hash = ?",
        (now, th),
    )
    return True


def _generate_recovery_key(conn: sqlite3.Connection) -> str:
    """Generate a 128-bit base32 recovery key, store scrypt hash, and return formatted display string."""
    raw_bytes = os.urandom(16)
    b32 = base64.b32encode(raw_bytes).decode("ascii").rstrip("=")
    formatted = "-".join(b32[i : i + 4] for i in range(0, len(b32), 4))
    salt = os.urandom(16)
    digest = hashlib.scrypt(
        b32.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32
    ).hex()
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO recovery_keys (key_hash, salt, created_at) VALUES (?, ?, ?)",
        (digest, salt, now),
    )
    return formatted


def verify_recovery_key(conn: sqlite3.Connection, candidate: str) -> bool:
    """Verify unused recovery key against stored scrypt hash and atomically consume it."""
    cleaned = candidate.strip().replace("-", "").replace(" ", "").upper()
    if not cleaned:
        return False
    rows = conn.execute(
        "SELECT id, key_hash, salt FROM recovery_keys WHERE used_at IS NULL ORDER BY id DESC"
    ).fetchall()
    for r in rows:
        digest = hashlib.scrypt(
            cleaned.encode("utf-8"),
            salt=bytes(r["salt"]),
            n=16384,
            r=8,
            p=1,
            dklen=32,
        ).hex()
        if hmac.compare_digest(digest, str(r["key_hash"])):
            with write_tx(conn):
                cur = conn.execute(
                    "UPDATE recovery_keys SET used_at = ? WHERE id = ? AND used_at IS NULL",
                    (datetime.now(UTC).isoformat(), r["id"]),
                )
            if cur.rowcount == 1:
                return True
    return False


def summarize_user_agent(user_agent: str | None) -> str:
    """A short "Firefox on Linux" for the session list; the raw header is never stored."""
    ua = (user_agent or "").strip()
    if not ua:
        return "Unknown device"
    # Order matters: Edge and Opera also say Chrome, and Chrome also says Safari.
    for needle, name in (
        ("Edg/", "Edge"),
        ("EdgA/", "Edge"),
        ("OPR/", "Opera"),
        ("Firefox/", "Firefox"),
        ("FxiOS/", "Firefox"),
        ("CriOS/", "Chrome"),
        ("Chrome/", "Chrome"),
        ("Chromium/", "Chromium"),
        ("Safari/", "Safari"),
    ):
        if needle in ua:
            browser = name
            break
    else:
        browser = "Unknown browser"
    for needle, name in (
        ("iPhone", "iPhone"),
        ("iPad", "iPad"),
        ("Android", "Android"),
        ("Windows", "Windows"),
        ("Macintosh", "macOS"),
        ("CrOS", "ChromeOS"),
        ("Linux", "Linux"),
    ):
        if needle in ua:
            return f"{browser} on {name}"
    return browser


def hash_session_id(session_id: str) -> str:
    """SHA-256 of a session cookie value. The value is 256 random bits, so no salt or slow hash is needed."""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def create_session(
    conn: sqlite3.Connection,
    *,
    scope: str = "full",
    user_agent: str | None = None,
    device: str | None = None,
) -> SessionInfo:
    """Create a session and return the cookie value (shown once; only its hash is stored).

    `user_agent` is the browser's header, reduced to a short summary; `device` gives the summary
    directly (for example "Command line").
    """
    sid = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    exp = now + SESSION_TTL
    with write_tx(conn):
        conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now.isoformat(),))
        cur = conn.execute(
            """
            INSERT INTO sessions (token_hash, scope, created_at, expires_at, last_seen_at, user_agent)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                hash_session_id(sid),
                scope,
                now.isoformat(),
                exp.isoformat(),
                now.isoformat(),
                device or summarize_user_agent(user_agent),
            ),
        )
        row_id = int(cur.lastrowid)
    return SessionInfo(session_id=sid, scope=scope, expires_at=exp.isoformat(), row_id=row_id)


def list_sessions(conn: sqlite3.Connection, current_row_id: int | None) -> list[dict[str, Any]]:
    """Unexpired sessions, newest activity first, with the caller's own marked `current`."""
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
            "id": int(r["id"]),
            "scope": r["scope"],
            "created_at": r["created_at"],
            "last_seen_at": r["last_seen_at"],
            "expires_at": r["expires_at"],
            "user_agent": r["user_agent"] or "Unknown device",
            "current": int(r["id"]) == current_row_id,
        }
        for r in rows
    ]


def revoke_session(conn: sqlite3.Connection, row_id: int) -> bool:
    with write_tx(conn):
        cur = conn.execute("DELETE FROM sessions WHERE id = ?", (row_id,))
    return cur.rowcount > 0


def revoke_other_sessions(conn: sqlite3.Connection, keep_row_id: int) -> int:
    """Sign out every session except `keep_row_id`; returns how many were signed out."""
    with write_tx(conn):
        cur = conn.execute("DELETE FROM sessions WHERE id != ?", (keep_row_id,))
    return cur.rowcount


def recovery_key_status(conn: sqlite3.Connection) -> dict[str, Any]:
    """Whether an unused recovery key exists, and when the newest one was made or used."""
    active = conn.execute(
        "SELECT created_at FROM recovery_keys WHERE used_at IS NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if active is not None:
        return {"active": True, "created_at": active["created_at"], "used_at": None}
    row = conn.execute(
        "SELECT created_at, used_at FROM recovery_keys ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return {
        "active": False,
        "created_at": row["created_at"] if row else None,
        "used_at": row["used_at"] if row else None,
    }


def regenerate_recovery_key(conn: sqlite3.Connection) -> tuple[str, str]:
    """Replace any unused recovery key with a new one; returns (key to show once, created_at).

    Used keys stay as an audit trail; only unused ones are removed, so the old key stops working.
    """
    with write_tx(conn):
        conn.execute("DELETE FROM recovery_keys WHERE used_at IS NULL")
        key = _generate_recovery_key(conn)
        created = conn.execute("SELECT created_at FROM recovery_keys ORDER BY id DESC LIMIT 1").fetchone()[0]
    return key, str(created)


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


def has_passkeys(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT count(*) FROM webauthn_credentials").fetchone()
    return int(row[0]) > 0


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
                pass  # a busy database must not sign anyone out; try again on the next request
    return SessionInfo(
        session_id=sid, scope=row["scope"], expires_at=row["expires_at"], row_id=int(row["id"])
    )


def check_origin(request: Request, config: Config) -> None:
    """Enforce Sec-Fetch-Site / Origin / Referer CSRF checks on unsafe HTTP methods."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site == "cross-site":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-site request blocked.",
        )

    allowed = set(config.allowed_origins)
    host = (request.headers.get("host") or "").strip()
    if host and _HOST_RE.match(host):
        allowed.add(f"https://{host}")
        allowed.add(f"http://{host}")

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
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Referer origin is not allowed.",
            )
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
    """Require a full session on the real installation, whatever data set the app is showing.

    Auth, passkeys, sessions and recovery belong to the real database only. A request pinned to
    sample data checks the real session read-only so nothing done in sample mode writes a row to
    the real database, and no security check is skipped or weakened.
    """
    controller = getattr(getattr(request.app, "state", None), "data_mode", None)
    real_config = controller.real_config if controller is not None else config
    ctx = getattr(request.state, "data_context", None)
    if ctx is not None and ctx.mode == "sample":
        from chavanni.core.db.connect import connect_ro

        # Sample mode never writes to the real database, including session last-seen timestamps.
        touch = False
        auth_conn = connect_ro(real_config.db_path)
        try:
            return _require_full_session_on(
                request, auth_conn, real_config, touch=touch
            )
        finally:
            auth_conn.close()
    return _require_full_session_on(request, conn, real_config, touch=touch)


def _require_full_session_on(
    request: Request,
    conn: sqlite3.Connection,
    config: Config,
    *,
    touch: bool,
) -> SessionInfo:
    check_origin(request, config)
    sess = current_session(request, conn, config, touch=touch)
    if sess is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )
    if sess.scope != "full":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Recovery session may only register a new passkey.",
        )
    return sess


def _store_challenge(challenge: bytes, kind: str, *, owner: int | None = None) -> str:
    cid = secrets.token_urlsafe(16)
    exp = datetime.now(UTC) + CHALLENGE_TTL
    with _CHALLENGE_LOCK:
        now = datetime.now(UTC)
        expired = [k for k, (_, t, _, _) in _CHALLENGES.items() if t < now]
        for k in expired:
            _CHALLENGES.pop(k, None)
        while len(_CHALLENGES) >= _MAX_CHALLENGES:
            oldest_key = min(_CHALLENGES, key=lambda k: _CHALLENGES[k][1])
            _CHALLENGES.pop(oldest_key, None)
        _CHALLENGES[cid] = (challenge, exp, kind, owner)
    return cid


def _pop_challenge(cid: str, expected_kind: str, *, owner: int | None = None) -> bytes:
    now = datetime.now(UTC)
    with _CHALLENGE_LOCK:
        entry = _CHALLENGES.get(cid)
        if entry is None:
            raise HTTPException(status_code=400, detail="WebAuthn challenge expired or missing.")
        challenge, exp, kind, entry_owner = entry
        if exp < now:
            _CHALLENGES.pop(cid, None)
            raise HTTPException(status_code=400, detail="WebAuthn challenge expired.")
        if kind != expected_kind:
            raise HTTPException(status_code=400, detail="WebAuthn challenge expired.")
        if entry_owner != owner:
            raise HTTPException(
                status_code=403, detail="WebAuthn challenge does not belong to this session."
            )
        _CHALLENGES.pop(cid, None)
    return challenge


def _valid_port(value: str) -> str | None:
    """Return the port if it is 1-5 ASCII digits in 1..65535 without a leading zero, else None."""
    if not value or not value.isascii() or not value.isdigit():
        return None
    if len(value) > 5 or value.startswith("0"):
        return None
    port = int(value)
    return str(port) if 1 <= port <= 65535 else None


def _parse_host_header(value: str | None) -> tuple[str | None, str | None]:
    """Split a Host header into (lowercase hostname, port), handling IPv6 brackets.

    An unbracketed IPv6 literal (technically not a valid Host header) is kept whole so it is still
    recognized as an IP address rather than split at its first colon. An invalid port is dropped.
    """
    raw = (value or "").strip()
    if not raw:
        return None, None
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            host, rest = raw[1:], ""
        else:
            host, rest = raw[1:end], raw[end + 1 :]
        port = _valid_port(rest[1:]) if rest.startswith(":") else None
        return host.lower().rstrip(".") or None, port
    if raw.count(":") == 1:
        host, port = raw.rsplit(":", 1)
        return host.lower().rstrip(".") or None, _valid_port(port)
    return raw.lower().rstrip(".") or None, None


def _is_ip_address(host: str) -> bool:
    candidate = host.strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    candidate = candidate.rstrip(".").split("%", 1)[0]
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        return False
    return True


def _ip_host_error(port: str | None, configured_domain: str | None) -> str:
    target = f"http://localhost:{port}" if port else "http://localhost"
    where = (
        f"Open {target} on this machine, or your configured address {configured_domain}, instead."
        if configured_domain
        else f"Open {target} instead."
    )
    return (
        "Passkeys cannot be used on an IP address: WebAuthn does not allow an IP address as its "
        f"relying party (RP ID). {where}"
    )


def _configured_rp_id(config: Config) -> tuple[str | None, str | None]:
    """Return (rp_id, error) for CHAVANNI_RP_ID: a bare host name, never an IP or a port."""
    rp_id = config.rp_id.strip().rstrip(".").lower()
    if not rp_id:
        return None, (
            "WebAuthn relying party ID (RP ID) is not configured. Set CHAVANNI_RP_ID to "
            "localhost or your domain name."
        )
    if ":" in rp_id or "/" in rp_id or "[" in rp_id or _is_ip_address(rp_id):
        return None, (
            "WebAuthn relying party ID (RP ID) must be a bare host name, not an IP address and "
            "without a port. Set CHAVANNI_RP_ID to localhost or your domain name."
        )
    return rp_id, None


def _webauthn_rp_id(request: Request, config: Config) -> tuple[str | None, str | None]:
    """Return (rp_id, error) for this request. Never returns an IP address as the RP ID."""
    host, port = _parse_host_header(request.headers.get("host"))
    configured, config_error = _configured_rp_id(config)
    if host is not None and _is_ip_address(host):
        domain = configured if configured not in (None, "localhost") else None
        return None, _ip_host_error(port, domain)
    if host == "localhost":
        return "localhost", None
    if config_error is not None:
        return None, config_error
    return configured, None


def webauthn_status(request: Request, config: Config) -> tuple[str | None, str | None]:
    """The RP ID for this request, or why passkeys cannot be used on this host."""
    return _webauthn_rp_id(request, config)


def _effective_rp_id(request: Request, config: Config) -> str:
    rp_id, error = _webauthn_rp_id(request, config)
    if error is not None or rp_id is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)
    return rp_id


def _expected_origins(request: Request, config: Config) -> list[str]:
    origins = list(config.allowed_origins)
    host = (request.headers.get("host") or "").strip()
    if host and _HOST_RE.match(host):
        for scheme in ("https", "http"):
            cand = f"{scheme}://{host}"
            if cand not in origins:
                origins.append(cand)
    return origins


def begin_registration(
    request: Request,
    conn: sqlite3.Connection,
    config: Config,
    *,
    bootstrap_token: str | None = None,
    label: str = "Primary Passkey",
) -> dict[str, Any]:
    rp_id = _effective_rp_id(request, config)
    sess = current_session(request, conn, config)
    if has_passkeys(conn):
        if sess is None:
            raise HTTPException(status_code=401, detail="Sign in with recovery key or passkey to add another passkey.")
    elif sess is None or sess.scope != "full":
        if not bootstrap_token:
            raise HTTPException(status_code=400, detail="Bootstrap token required for initial passkey registration.")
        # Validate token without consuming until verify succeeds. Count the attempt before the
        # check too, so parallel guesses are refused once the allowance is used.
        reserve_attempt(request, AuthRateLimits.BOOTSTRAP)
        th = _hash_token(bootstrap_token.strip())
        now = datetime.now(UTC).isoformat()
        row = conn.execute(
            "SELECT expires_at, consumed_at FROM bootstrap_tokens WHERE token_hash = ?",
            (th,),
        ).fetchone()
        if row is None or row["consumed_at"] is not None or row["expires_at"] < now:
            raise HTTPException(status_code=403, detail="Bootstrap token invalid or expired.")
        auth_limits(request).succeeded(AuthRateLimits.BOOTSTRAP, client_address(request))

    existing_creds = [
        PublicKeyCredentialDescriptor(id=bytes(r["credential_id"]))
        for r in conn.execute("SELECT credential_id FROM webauthn_credentials").fetchall()
    ]
    opts = generate_registration_options(
        rp_id=rp_id,
        rp_name=config.rp_name,
        user_id=b"chavanni-owner",
        user_name="owner@chavanni.local",
        user_display_name="Chavanni Owner",
        exclude_credentials=existing_creds or None,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.PREFERRED,
        ),
    )
    cid = _store_challenge(
        opts.challenge, "reg", owner=sess.row_id if sess is not None else None
    )
    return {
        "challenge_id": cid,
        "options": json.loads(options_to_json(opts)),
        "label": label,
    }


def complete_registration(
    request: Request,
    response: Response,
    conn: sqlite3.Connection,
    config: Config,
    *,
    challenge_id: str,
    credential: dict[str, Any],
    bootstrap_token: str | None = None,
    label: str = "Primary Passkey",
) -> dict[str, Any]:
    rp_id = _effective_rp_id(request, config)
    sess = current_session(request, conn, config)
    registered = has_passkeys(conn)
    full_session = sess is not None and sess.scope == "full"

    if registered and sess is None:
        raise HTTPException(status_code=401, detail="Session required.")
    if not registered and not full_session:
        reserve_attempt(request, AuthRateLimits.BOOTSTRAP)

    challenge = _pop_challenge(
        challenge_id, "reg", owner=sess.row_id if sess is not None else None
    )
    try:
        verified = verify_registration_response(
            credential=credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id,
            expected_origin=_expected_origins(request, config),
        )
    except (InvalidRegistrationResponse, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid passkey registration: {exc}") from exc

    recovery_key_display: str | None = None
    with write_tx(conn):
        now = datetime.now(UTC).isoformat()
        still_registered = has_passkeys(conn)
        if sess is not None:
            # The session may have expired, changed scope or been revoked during credential verification.
            active = conn.execute(
                "SELECT 1 FROM sessions WHERE id = ? AND token_hash = ? AND scope = ? AND expires_at > ?",
                (sess.row_id, hash_session_id(sess.session_id), sess.scope, now),
            ).fetchone()
            if active is None:
                raise HTTPException(status_code=401, detail="Session required.")
        elif still_registered:
            raise HTTPException(status_code=401, detail="Session required.")

        use_bootstrap = not still_registered and not full_session
        if use_bootstrap:
            if registered:
                # The last passkey was removed after the initial check.
                reserve_attempt(request, AuthRateLimits.BOOTSTRAP)
            if not bootstrap_token or not _consume_bootstrap_token(conn, bootstrap_token):
                raise HTTPException(status_code=403, detail="Bootstrap token invalid or expired.")
        if not still_registered and not recovery_key_status(conn)["active"]:
            recovery_key_display = _generate_recovery_key(conn)

        transports = credential.get("response", {}).get("transports") or []
        conn.execute(
            """
            INSERT INTO webauthn_credentials (
                credential_id, public_key, sign_count, transports, label, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                verified.credential_id,
                verified.credential_public_key,
                verified.sign_count,
                json.dumps(transports),
                label or "Passkey",
                now,
            ),
        )
        if sess is not None and sess.scope == "passkey_recovery_only":
            conn.execute("DELETE FROM sessions WHERE id = ?", (sess.row_id,))

    if use_bootstrap:
        auth_limits(request).succeeded(AuthRateLimits.BOOTSTRAP, client_address(request))
    if not full_session:
        # A recovery-only session was ended above and a bootstrap caller had none; both get a new
        # full session. A valid full session stays in use: no new session row or cookie is made.
        full_sess = create_session(conn, scope="full", user_agent=request.headers.get("user-agent"))
        set_session_cookie(response, config, full_sess)
    return {
        "authenticated": True,
        "credential_id": bytes_to_base64url(verified.credential_id),
        "recovery_key": recovery_key_display,
    }


def begin_authentication(request: Request, conn: sqlite3.Connection, config: Config) -> dict[str, Any]:
    rp_id = _effective_rp_id(request, config)
    rows = conn.execute("SELECT credential_id FROM webauthn_credentials").fetchall()
    if not rows:
        raise HTTPException(status_code=400, detail="No passkeys registered yet.")
    allow = [PublicKeyCredentialDescriptor(id=bytes(r["credential_id"])) for r in rows]
    opts = generate_authentication_options(
        rp_id=rp_id,
        allow_credentials=allow,
        user_verification=UserVerificationRequirement.PREFERRED,
    )
    cid = _store_challenge(opts.challenge, "auth")
    return {"challenge_id": cid, "options": json.loads(options_to_json(opts))}


def complete_authentication(
    request: Request,
    response: Response,
    conn: sqlite3.Connection,
    config: Config,
    *,
    challenge_id: str,
    credential: dict[str, Any],
) -> dict[str, Any]:
    rp_id = _effective_rp_id(request, config)
    challenge = _pop_challenge(challenge_id, "auth")
    raw_id = credential.get("rawId") or credential.get("id")
    if not raw_id:
        raise HTTPException(status_code=400, detail="Missing credential id.")
    try:
        cred_id_bytes = base64url_to_bytes(raw_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Malformed credential id.") from exc
    row = conn.execute(
        "SELECT id, public_key, sign_count FROM webauthn_credentials WHERE credential_id = ?",
        (cred_id_bytes,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=401, detail="Unknown passkey credential.")

    try:
        verified = verify_authentication_response(
            credential=credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id,
            expected_origin=_expected_origins(request, config),
            credential_public_key=bytes(row["public_key"]),
            credential_current_sign_count=int(row["sign_count"]),
        )
    except (InvalidAuthenticationResponse, ValueError) as exc:
        raise HTTPException(status_code=401, detail=f"Passkey verification failed: {exc}") from exc
    now = datetime.now(UTC).isoformat()
    with write_tx(conn):
        conn.execute(
            "UPDATE webauthn_credentials SET sign_count = ?, last_used_at = ? WHERE id = ?",
            (verified.new_sign_count, now, row["id"]),
        )
    sess = create_session(conn, scope="full", user_agent=request.headers.get("user-agent"))
    set_session_cookie(response, config, sess)
    return {"authenticated": True}


# Single-owner username/password authentication. Passwords are never stored in plaintext.
OWNER_PASSWORD_MIN_LENGTH = 12
_OWNER_DUMMY_SALT = b"chavanni-owner-login-dummy"


def owner_setup_required(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM owner_credentials LIMIT 1").fetchone() is None


def _owner_password_digest(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)


def create_owner_credentials(conn: sqlite3.Connection, username: str, password: str) -> str:
    """Create the one permitted owner account; returns its normalized username."""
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
