"""Refuse unauthenticated requests and oversized bodies before reading them (#169).

Authentication is checked from the session cookie against the real database before the body is
touched for every method. The short open list is the health check, the sign-in routes and the
public app shell/assets on GET/HEAD. Every other route has a limit chosen by kind, counted from
Content-Length when present and from the bytes that actually arrive (including chunked bodies
with no Content-Length). Bodies of GET, HEAD, DELETE and OPTIONS are limited to a few KB.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from starlette.requests import cookie_parser

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_ro
from chavanni.web.auth import hash_session_id, session_cookie_name

SIGNIN_REQUEST_LIMIT = 16 * 1024
FEW_KB_REQUEST_LIMIT = 16 * 1024
JSON_REQUEST_LIMIT = 4 * 1024 * 1024
# A 50 MiB statement file plus multipart overhead (existing endpoint cap is 50 * 1024 * 1024).
IMPORT_REQUEST_LIMIT = 54_000_000
_REREAD_RE = re.compile(r"^/api/imports/[^/]+/reread$")
_SMALL_BODY_METHODS = frozenset({"GET", "HEAD", "DELETE", "OPTIONS"})
_IMPORT_PATHS = frozenset({"/api/imports/preview", "/api/imports/mapping/plan"})


def request_limit(method: str, path: str) -> int:
    """The body limit for one method and route kind, in bytes."""
    verb = method.upper()
    if path.startswith("/api/auth/"):
        return SIGNIN_REQUEST_LIMIT
    if verb in _SMALL_BODY_METHODS:
        return FEW_KB_REQUEST_LIMIT
    if path in _IMPORT_PATHS or _REREAD_RE.match(path):
        return IMPORT_REQUEST_LIMIT
    return JSON_REQUEST_LIMIT


def _headers_dict(scope: dict[str, Any]) -> dict[bytes, bytes]:
    out: dict[bytes, bytes] = {}
    for key, value in scope.get("headers", []):
        k = bytes(key).lower()
        if k not in out:
            out[k] = bytes(value)
    return out


def _cookie_header(scope: dict[str, Any]) -> str:
    parts = [
        bytes(value).decode("latin1")
        for key, value in scope.get("headers", [])
        if bytes(key).lower() == b"cookie"
    ]
    return "; ".join(parts)


def _session_cookie(scope: dict[str, Any], name: str) -> str | None:
    """Read cookies the way Starlette/FastAPI does: last duplicate wins and quotes are stripped."""
    raw = _cookie_header(scope)
    if not raw:
        return None
    # Starlette's own lenient parser, so an unrelated cookie with JSON in it (e.g. Google's
    # g_state on localhost) cannot hide the session cookie the way SimpleCookie.load() does.
    return cookie_parser(raw).get(name)


def _session_status(config: Config, scope: dict[str, Any]) -> tuple[int, str | None] | None:
    """(error_status, error_message) when the request has no valid full session, else None."""
    token = _session_cookie(scope, session_cookie_name(config))
    if not token:
        return 401, "Authentication required."
    try:
        conn = connect_ro(config.db_path)
    except Exception:  # noqa: BLE001 - a missing database cannot authenticate anyone
        return 401, "Authentication required."
    try:
        row = conn.execute(
            "SELECT scope, expires_at FROM sessions WHERE token_hash = ?",
            (hash_session_id(token),),
        ).fetchone()
    except Exception:  # noqa: BLE001
        row = None
    finally:
        conn.close()
    if row is None or str(row["expires_at"]) <= datetime.now(UTC).isoformat():
        return 401, "Authentication required."
    if str(row["scope"]) != "full":
        return 403, "Recovery session may only register a new passkey."
    return None


def _needs_session(method: str, path: str) -> bool:
    """Whether this method/path needs a full session before its body is read."""
    if path == "/api/health" or path.startswith("/api/auth/"):
        return False
    if path == "/api" or path.startswith("/api/"):
        return True
    # The sign-in shell, hashed assets and page routes are public only to GET/HEAD.
    return method.upper() not in ("GET", "HEAD")


async def _send_json(
    send: Callable[[dict[str, Any]], Awaitable[None]],
    status: int,
    detail: str,
    *,
    close: bool = False,
) -> None:
    body = json.dumps({"detail": detail}).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if close:
        headers.append((b"connection", b"close"))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class RequestLimitsMiddleware:
    """Authenticate first, then enforce the route's body limit before reading the body."""

    def __init__(self, app: Any, config: Config, *, require_session: bool = True) -> None:
        self.app = app
        self.config = config
        self.require_session = require_session

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "") or "/"
        method = str(scope.get("method", "GET")).upper()
        headers = _headers_dict(scope)

        if self.require_session and _needs_session(method, path):
            refused = _session_status(self.config, scope)
            if refused is not None:
                status, detail = refused
                await _send_json(send, status, detail or "Authentication required.", close=True)
                return

        limit = request_limit(method, path)
        raw_cl = headers.get(b"content-length")
        if raw_cl is not None:
            try:
                declared = int(raw_cl.decode("ascii").strip())
            except (ValueError, UnicodeDecodeError):
                await _send_json(send, 400, "Invalid Content-Length header.", close=True)
                return
            if declared < 0:
                await _send_json(send, 400, "Invalid Content-Length header.", close=True)
                return
            if declared > limit:
                await _send_json(send, 413, "Request body is too large.", close=True)
                return

        # Read the body while counting the bytes that actually arrive, up to the route's limit.
        # A body with no Content-Length (chunked) is counted the same way; a body larger than the
        # limit is refused before the app ever sees its first byte.
        chunks: list[bytes] = []
        received = 0
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                break
            if message.get("type") != "http.request":
                continue
            body = message.get("body", b"") or b""
            received += len(body)
            if received > limit:
                await _send_json(send, 413, "Request body is too large.", close=True)
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break

        index = 0

        async def replay_receive() -> dict[str, Any]:
            nonlocal index
            if index < len(chunks):
                body = chunks[index]
                index += 1
                return {
                    "type": "http.request",
                    "body": body,
                    "more_body": index < len(chunks) or (not chunks),
                }
            if index == 0 and not chunks:
                index = 1
                return {"type": "http.request", "body": b"", "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)
