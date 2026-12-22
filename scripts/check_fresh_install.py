#!/usr/bin/env python3
"""Smoke-check a fresh install through the real owner setup and sign-in flow.

Uses only the standard library.
Usage: check_fresh_install.py <base-url>
"""
from __future__ import annotations

import http.cookiejar
import json
import secrets
import sys
import urllib.error
import urllib.request


def main() -> int:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: check_fresh_install.py <base-url>")
    base = sys.argv[1].rstrip("/")
    cookies = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
    username = "ci-owner"
    password = "ci-" + secrets.token_urlsafe(24) + "-OwnerPassword"

    def request(path: str, *, method: str = "GET", payload: object | None = None) -> object:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Origin": base}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{base}{path}", data=data, method=method, headers=headers)
        try:
            with opener.open(req, timeout=15) as response:
                body = response.read().decode("utf-8")
                return json.loads(body) if body else None
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            raise SystemExit(f"{method} {path} failed with HTTP {exc.code}: {body}") from exc

    health = request("/api/health")
    assert health == {"status": "ok"}, health

    status = request("/api/auth/status")
    assert status["authenticated"] is False and status["owner_setup_required"] is True, status

    setup = request(
        "/api/auth/setup",
        method="POST",
        payload={"username": username, "password": password},
    )
    assert setup == {"authenticated": True, "username": username}, setup
    status = request("/api/auth/status")
    assert status["authenticated"] is True and status["owner_setup_required"] is False, status

    holdings = request("/api/holdings")
    assert holdings == [], f"fresh real install should be empty: {holdings}"

    logout = request("/api/auth/logout", method="POST")
    assert logout == {"authenticated": False}, logout
    status = request("/api/auth/status")
    assert status["authenticated"] is False, status

    login = request(
        "/api/auth/login",
        method="POST",
        payload={"username": username, "password": password},
    )
    assert login == {"authenticated": True}, login
    status = request("/api/auth/status")
    assert status["authenticated"] is True, status

    entered = request("/api/sample-data/enter", method="POST")
    assert entered["data_mode"] == "sample", entered
    status = request("/api/auth/status")
    assert status["authenticated"] is True and status["data_mode"] == "sample", status
    holdings = request("/api/holdings")
    assert len(holdings) > 0, "sample data should have holdings"

    left = request("/api/sample-data/leave", method="POST")
    assert left["data_mode"] == "real", left
    holdings = request("/api/holdings")
    assert holdings == [], "leaving sample data should return the empty real data"

    print("Fresh install smoke test passed: owner setup, password sign-in, sample data and sign-out.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
