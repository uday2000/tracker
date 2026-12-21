"""Follow-ups to the #31 hardening (issue #73): each test failed before its fix."""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Route

from chavanni.cli import main as cli_main
from chavanni.core import permissions
from chavanni.core.config import Config
from chavanni.core.db.connect import SCHEMA_VERSION, connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.log_redaction import redact_pans, redact_text
from chavanni.core.seed_demo import seed_demo_data
from chavanni.web.app import create_app
from chavanni.web.auth import (
    _generate_recovery_key,
    create_session,
    session_cookie_name,
)
from chavanni.web.rate_limit import FORGET_AFTER_SECONDS, AuthRateLimits, BackoffLimiter
from chavanni.web.routes import spa as spa_mod
from tests.support.speed import fastest

HDRS = {"Origin": "https://localhost"}
PAN_A = "ABCDE1234F"


def _cfg(tmp_path: Path) -> Config:
    return Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")


def _cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(tmp_path / "cfg"))
    cli_main.main(["migrate"])
    cli_main.main(["seed-demo"])


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def env(tmp_path: Path):
    cfg = _cfg(tmp_path)
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    app = create_app(cfg)
    try:
        yield cfg, conn, app
    finally:
        conn.close()


def _client(app, cfg: Config, sid: str | None = None, **kw) -> TestClient:  # noqa: ANN001, ANN003
    c = TestClient(app, base_url="https://localhost", **kw)
    if sid:
        c.cookies.set(session_cookie_name(cfg), sid)
    return c


# --- 1. Headers on every response, including a 500 ---------------------------------------------


def _add_failing_routes(app) -> None:  # noqa: ANN001
    def boom(_request):  # noqa: ANN001
        raise RuntimeError("forced failure for the test")

    # Ahead of the catch-all page route.
    app.router.routes.insert(0, Route("/api/boom", boom))
    app.router.routes.insert(0, Route("/boom-page", boom))


@pytest.mark.parametrize("path", ["/api/boom", "/boom-page"])
def test_an_unhandled_error_still_carries_the_security_headers(env, path: str) -> None:
    cfg, conn, app = env
    _add_failing_routes(app)
    sess = create_session(conn, scope="full")
    c = _client(app, cfg, sid=sess.session_id, raise_server_exceptions=False)
    r = c.get(path)
    assert r.status_code == 500
    h = r.headers
    assert "default-src 'self'" in h["content-security-policy"]
    assert h["x-content-type-options"] == "nosniff"
    assert h["x-frame-options"] == "DENY"
    assert h["referrer-policy"] == "same-origin"
    if path.startswith("/api/"):
        assert h["cache-control"] == "no-store"
    # No traceback or exception text reaches the browser.
    assert "forced failure" not in r.text and "Traceback" not in r.text


# --- 2. Permissions are tightened by create_app(), not only by the CLI -------------------------


def test_create_app_tightens_loose_files_without_the_cli(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    # What an older version, or another ASGI server that never ran the CLI, leaves behind.
    cfg.db_path.chmod(0o644)
    cfg.imports_dir.chmod(0o755)
    raw = cfg.imports_dir / ("a" * 64)
    raw.write_bytes(b"x")
    raw.chmod(0o644)
    cfg.config_dir.chmod(0o755)

    create_app(cfg)

    assert _mode(cfg.db_path) == 0o600
    assert _mode(raw) == 0o600
    assert _mode(cfg.imports_dir) == 0o700
    assert _mode(cfg.config_dir) == 0o700


def test_create_app_creates_missing_folders_privately(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    assert not cfg.data_dir.exists()
    create_app(cfg)
    for d in (cfg.data_dir, cfg.config_dir, cfg.imports_dir, cfg.backups_dir, cfg.locks_dir):
        assert _mode(d) == 0o700, d


def test_create_app_warns_and_still_starts_when_permissions_cannot_be_fixed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = _cfg(tmp_path)

    def fail(self) -> list[str]:  # noqa: ANN001
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Config, "ensure_dirs", fail)
    with caplog.at_level(logging.WARNING):
        app = create_app(cfg)
    assert app is not None
    assert any("private" in r.getMessage() and "Permission denied" in r.getMessage() for r in caplog.records)


def test_create_app_surfaces_a_path_that_could_not_be_tightened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = _cfg(tmp_path)
    cfg.ensure_dirs()
    stuck = cfg.imports_dir / ("b" * 64)
    stuck.write_bytes(b"x")
    stuck.chmod(0o644)
    real_chmod = os.chmod

    def flaky(path, mode, *a, **k):  # noqa: ANN001, ANN002, ANN003
        if Path(path) == stuck:
            raise PermissionError(1, "Operation not permitted")
        return real_chmod(path, mode, *a, **k)

    monkeypatch.setattr(os, "chmod", flaky)
    with caplog.at_level(logging.WARNING):
        create_app(cfg)
    assert any(str(stuck) in r.getMessage() for r in caplog.records)


def test_export_openapi_does_not_touch_the_data_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(tmp_path / "cfg"))
    cli_main.main(["export-openapi", "--output", str(tmp_path / "out" / "openapi.json")])
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "cfg").exists()


# --- 3. Passkey removal ends the other sessions -------------------------------------------------


def _add_passkey(conn: sqlite3.Connection, label: str, raw_id: bytes) -> int:
    with write_tx(conn):
        cur = conn.execute(
            "INSERT INTO webauthn_credentials (credential_id, public_key, label, created_at) "
            "VALUES (?, ?, ?, '2026-12-01T00:00:00+00:00')",
            (raw_id, b"pk" + raw_id, label),
        )
    return int(cur.lastrowid)


def test_removing_a_passkey_signs_out_every_other_session(env) -> None:
    cfg, conn, app = env
    keep = _add_passkey(conn, "Phone", b"\x01" * 8)
    lost = _add_passkey(conn, "Lost laptop", b"\x02" * 8)
    mine = create_session(conn, scope="full")
    thief = create_session(conn, scope="full")
    recovery = create_session(conn, scope="passkey_recovery_only")
    c = _client(app, cfg, mine.session_id)

    r = c.delete(f"/api/settings/passkeys/{lost}", headers=HDRS)
    assert r.status_code == 200, r.text
    assert r.json()["signed_out"] == 2

    assert _client(app, cfg, thief.session_id).get("/api/overview").status_code == 401
    assert _client(app, cfg, recovery.session_id).get("/api/auth/status").json()["authenticated"] is False
    assert c.get("/api/overview").status_code == 200  # the caller stays signed in
    left = [row["id"] for row in conn.execute("SELECT id FROM webauthn_credentials")]
    assert left == [keep]


def test_a_refused_or_missing_passkey_removal_keeps_other_sessions(env) -> None:
    cfg, conn, app = env
    only = _add_passkey(conn, "Only", b"\x03" * 8)
    mine = create_session(conn, scope="full")
    other = create_session(conn, scope="full")
    c = _client(app, cfg, mine.session_id)

    assert c.delete(f"/api/settings/passkeys/{only}", headers=HDRS).status_code == 400  # the last one
    second = _add_passkey(conn, "Second", b"\x04" * 8)
    assert c.delete("/api/settings/passkeys/987654", headers=HDRS).status_code == 404
    assert _client(app, cfg, other.session_id).get("/api/overview").status_code == 200
    assert second  # still registered


# --- 4. Rate limit on recovery and bootstrap login ---------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(env) -> FakeClock:
    _cfg_, _conn, app = env
    fake = FakeClock()
    app.state.auth_limits.set_clock(fake)
    return fake


WRONG_KEY = "AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AA"


def _recovery(c: TestClient, key: str = WRONG_KEY):
    return c.post("/api/auth/recovery/login", json={"recovery_key": key}, headers=HDRS)


def test_repeated_wrong_recovery_keys_are_slowed_then_refused(env, clock: FakeClock) -> None:
    cfg, conn, app = env
    with write_tx(conn):
        good = _generate_recovery_key(conn)
    c = _client(app, cfg)

    # A handful of honest mistakes are answered normally.
    for _ in range(5):
        assert _recovery(c).status_code == 401
    # Then the address is refused for a while, whatever key it sends, even the right one.
    refused = _recovery(c)
    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) >= 1
    assert _recovery(c, good).status_code == 429

    # The wait grows with every failure after that.
    clock.advance(int(refused.headers["retry-after"]) + 1)
    assert _recovery(c).status_code == 401
    longer = _recovery(c)
    assert longer.status_code == 429
    assert int(longer.headers["retry-after"]) > int(refused.headers["retry-after"])

    # After the wait the right key works again, and it clears this address's record.
    clock.advance(int(longer.headers["retry-after"]) + 1)
    ok = _recovery(c, good)
    assert ok.status_code == 200, ok.text
    assert ok.json()["scope"] == "passkey_recovery_only"


def test_the_refusal_is_per_address_and_the_wait_is_capped(env, clock: FakeClock) -> None:
    cfg, conn, app = env
    with write_tx(conn):
        good = _generate_recovery_key(conn)
    attacker = _client(app, cfg, client=("203.0.113.9", 4000))
    for _ in range(5):
        _recovery(attacker)
    assert _recovery(attacker).status_code == 429

    owner = _client(app, cfg, client=("198.51.100.7", 4001))
    assert _recovery(owner, good).status_code == 200  # another address is not locked out

    waits: list[int] = []
    for _ in range(24):
        r = _recovery(attacker)
        if r.status_code == 429:
            waits.append(int(r.headers["retry-after"]))
            clock.advance(waits[-1] + 1)
    # 30 s after the fifth failure, doubling, never more than 15 minutes.
    assert waits[:3] == [30, 60, 120]
    assert max(waits) == 15 * 60
    assert waits == sorted(waits)


def test_many_addresses_hit_a_global_limit(env, clock: FakeClock) -> None:
    cfg, conn, app = env
    with write_tx(conn):
        good = _generate_recovery_key(conn)
    statuses = []
    for i in range(60):
        c = _client(app, cfg, client=(f"203.0.113.{i + 1}", 5000 + i))
        statuses.append(_recovery(c).status_code)
    assert statuses[0] == 401
    assert 429 in statuses  # no single address sent more than a couple, yet the total is refused
    assert statuses.index(429) <= 30
    # Even a fresh address is refused while the global limit holds, then recovers.
    fresh = _client(app, cfg, client=("192.0.2.77", 6000))
    blocked = _recovery(fresh, good)
    assert blocked.status_code == 429
    clock.advance(int(blocked.headers["retry-after"]) + 1)
    assert _recovery(fresh, good).status_code == 200


def test_failures_are_forgotten_after_a_quiet_hour(env, clock: FakeClock) -> None:
    cfg, _conn, app = env
    c = _client(app, cfg)
    for _ in range(4):
        assert _recovery(c).status_code == 401
    clock.advance(2 * 3600)
    for _ in range(4):
        assert _recovery(c).status_code == 401  # a fresh allowance, not an immediate refusal


def test_limiter_forgets_a_failure_recorded_at_clock_zero() -> None:
    now = [0.0]
    limiter = BackoffLimiter(free_failures=2, clock=lambda: now[0])
    limiter.record_failure("address")
    now[0] = FORGET_AFTER_SECONDS + 1.0
    limiter.record_failure("address")  # a fresh first failure, not a second at the same time
    assert limiter.wait_for("address") == 0.0


def test_bootstrap_token_guesses_are_slowed_then_refused(env, clock: FakeClock) -> None:
    cfg, conn, app = env
    with write_tx(conn):
        conn.execute("DELETE FROM webauthn_credentials")
    c = _client(app, cfg)

    def guess():  # noqa: ANN202
        return c.post(
            "/api/auth/register/options", json={"bootstrap_token": "not-a-token", "label": "x"}, headers=HDRS
        )

    for _ in range(5):
        assert guess().status_code == 403
    refused = guess()
    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) >= 1
    clock.advance(int(refused.headers["retry-after"]) + 1)
    assert guess().status_code == 403


def test_a_real_bootstrap_token_is_not_counted_against_the_limit(env, clock: FakeClock) -> None:
    from chavanni.web.auth import issue_bootstrap_token

    cfg, conn, app = env
    with write_tx(conn):
        conn.execute("DELETE FROM webauthn_credentials")
    c = _client(app, cfg)
    for _ in range(3):
        token = issue_bootstrap_token(conn)
        r = c.post("/api/auth/register/options", json={"bootstrap_token": token, "label": "x"}, headers=HDRS)
        assert r.status_code == 200, r.text


def test_the_limiter_state_is_per_app_not_shared_between_apps(env, tmp_path: Path) -> None:
    cfg, _conn, app = env
    for _ in range(6):
        _recovery(_client(app, cfg))
    other = create_app(cfg)
    assert _recovery(_client(other, cfg)).status_code == 401


def test_backoff_does_not_overflow_after_more_than_1100_failures(env, clock: FakeClock) -> None:
    cfg, _conn, app = env
    limits = app.state.auth_limits
    for _ in range(1100):
        limits.failed(AuthRateLimits.RECOVERY, "testclient")
    refused = _recovery(_client(app, cfg))
    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) == 15 * 60


def test_global_backoff_does_not_overflow_after_more_than_1100_failures(env, clock: FakeClock) -> None:
    cfg, _conn, app = env
    limits = app.state.auth_limits
    for i in range(1100):
        limits.failed(AuthRateLimits.RECOVERY, f"203.0.113.{i % 200}")
    refused = _recovery(_client(app, cfg, client=("192.0.2.88", 7000)))
    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) == 15 * 60


def test_parallel_wrong_recovery_keys_are_limited_before_the_slow_check(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading
    import time

    import httpx

    from chavanni.web.routes import auth as auth_routes

    cfg, _conn, app = env
    calls = 0
    calls_lock = threading.Lock()

    def slow_verify(_conn, _candidate):  # noqa: ANN001, ANN202
        nonlocal calls
        with calls_lock:
            calls += 1
        time.sleep(0.25)
        return False

    monkeypatch.setattr(auth_routes, "verify_recovery_key", slow_verify)

    async def hammer():  # noqa: ANN202
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://localhost") as c:
            posts = [
                c.post(
                    "/api/auth/recovery/login",
                    json={"recovery_key": WRONG_KEY},
                    headers=HDRS,
                )
                for _ in range(20)
            ]
            return await asyncio.gather(*posts)

    responses = asyncio.run(hammer())
    statuses = [r.status_code for r in responses]
    assert statuses.count(401) == 5
    assert statuses.count(429) == 15
    assert calls == 5


# --- 5. /docs cannot be left blank by the CSP, so it is not served ------------------------------


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
def test_no_interactive_api_docs_that_load_scripts_from_a_cdn(env, path: str) -> None:
    cfg, _conn, app = env
    r = _client(app, cfg).get(path)
    text = r.text.lower()
    assert "swagger" not in text and "redoc" not in text
    assert "cdn.jsdelivr.net" not in text and "unpkg.com" not in text
    assert '"openapi"' not in text  # the schema itself is not published either


def test_the_openapi_schema_is_still_exportable_for_the_frontend_types(tmp_path: Path) -> None:
    app = create_app(_cfg(tmp_path))
    schema = app.openapi()
    assert schema["info"]["title"] == "Chavanni API"
    assert "/api/settings/passkeys/{cred_id}" in schema["paths"]


# --- 6. The CSP allows inline style attributes only --------------------------------------------


def test_csp_blocks_inline_style_elements_but_allows_style_attributes(env) -> None:
    cfg, _conn, app = env
    csp = _client(app, cfg).get("/api/health").headers["content-security-policy"]
    parts = {p.split()[0]: p.split()[1:] for p in csp.split(";") if p.strip()}
    assert "'unsafe-inline'" not in parts["style-src"]
    assert parts["style-src-attr"] == ["'unsafe-inline'"]
    assert "style-src-elem" not in parts or "'unsafe-inline'" not in parts["style-src-elem"]


# --- 2 (comment). The permission fix-up only removes group/other access ------------------------


def test_fixup_keeps_owner_bits_and_only_clears_group_and_other(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.ensure_dirs()
    script = cfg.imports_dir / "run.sh"
    script.write_bytes(b"#!/bin/sh\n")
    script.chmod(0o755)
    ro = cfg.imports_dir / "readonly"
    ro.write_bytes(b"x")
    ro.chmod(0o444)
    ro_group = cfg.backups_dir / "readonly-group"
    ro_group.write_bytes(b"x")
    ro_group.chmod(0o640)

    cfg.ensure_dirs()

    assert _mode(script) == 0o700  # still executable by the owner
    assert _mode(ro) == 0o400  # still not writable
    assert _mode(ro_group) == 0o600  # group/other removed, owner bits as they were
    assert _mode(cfg.imports_dir) == 0o700


def test_fixup_does_not_touch_files_chavanni_does_not_own(tmp_path: Path) -> None:
    """A CHAVANNI_CONFIG_DIR / CHAVANNI_DATA_DIR that points at a shared folder must not be rewritten."""
    cfg = Config.load(data_dir=tmp_path / "home" / "share", config_dir=tmp_path / "home" / "config")
    cfg.ensure_dirs()
    bystanders = [
        cfg.config_dir / "git" / "config",
        cfg.config_dir / "other-app.toml",
        cfg.data_dir / "notes.txt",
        cfg.data_dir / "photos" / "a.jpg",
    ]
    for f in bystanders:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
        f.chmod(0o644)
        if f.parent not in (cfg.config_dir, cfg.data_dir):
            f.parent.chmod(0o755)
    # What Chavanni does own is still repaired.
    toml = cfg.config_dir / "config.toml"
    toml.write_text("[web]\n")
    toml.chmod(0o644)
    key = cfg.config_dir / "master.key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o640)
    cfg.db_path.write_bytes(b"x")
    cfg.db_path.chmod(0o644)
    sidecar = cfg.db_path.with_name("chavanni.db-wal")
    sidecar.write_bytes(b"x")
    sidecar.chmod(0o644)

    cfg.ensure_dirs()

    for f in bystanders:
        assert _mode(f) == 0o644, f
        assert _mode(f.parent) in (0o755, 0o700) if f.parent not in (cfg.config_dir, cfg.data_dir) else True
    assert _mode(bystanders[0].parent) == 0o755
    assert _mode(bystanders[3].parent) == 0o755
    for f in (toml, key, cfg.db_path, sidecar):
        assert _mode(f) == 0o600, f


def test_fixup_never_follows_symlinks_out_of_the_folder(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.ensure_dirs()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    victim = outside / "file.txt"
    victim.write_bytes(b"x")
    victim.chmod(0o644)
    outside.chmod(0o755)
    (cfg.imports_dir / "link-file").symlink_to(victim)
    (cfg.backups_dir / "link-dir").symlink_to(outside, target_is_directory=True)

    cfg.ensure_dirs()

    assert _mode(victim) == 0o644
    assert _mode(outside) == 0o755


def test_fixup_does_not_try_to_change_a_file_owned_by_someone_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = _cfg(tmp_path)
    cfg.ensure_dirs()
    theirs = cfg.imports_dir / ("c" * 64)
    theirs.write_bytes(b"x")
    theirs.chmod(0o644)
    real = os.chmod
    called: list[Path] = []

    def spy(path, mode, *a, **k):  # noqa: ANN001, ANN002, ANN003
        called.append(Path(path))
        return real(path, mode, *a, **k)

    monkeypatch.setattr(permissions, "_effective_uid", lambda: os.geteuid() + 1)
    monkeypatch.setattr(os, "chmod", spy)
    with caplog.at_level(logging.WARNING):
        warnings = cfg.ensure_dirs()
    assert theirs not in called
    assert _mode(theirs) == 0o644
    assert any(str(theirs) in w for w in warnings)


# --- 2. Encoded control characters cannot forge log lines; PANs remain masked ---------------


def test_redaction_does_not_turn_encoded_control_characters_into_log_lines() -> None:
    line = 'GET /x?a=%0aINFO:%20forged%0d&pan=ABCDE%31234F HTTP/1.1'
    out = redact_text(line)
    assert "\\n" not in out and "\\r" not in out
    assert "%0a" in out and "%0d" in out
    assert "ABCDE" not in out and "******234F" in out

    double = redact_text("GET /x?a=%250aFORGED HTTP/1.1")
    assert "\\n" not in double and "%250a" in double



def test_pan_after_percent_prefix_is_masked() -> None:
    cases = {
        "GET /?x=10%ABCDE1234F": "GET /?x=10%******234F",
        "GET /?x=%25ABCDE1234F": "GET /?x=%25******234F",
        "GET /?x=%3ABCDE1234F": "GET /?x=%3******234F",
    }
    for raw, expected in cases.items():
        out = redact_text(raw)
        assert out == expected
        assert "ABCDE1234F" not in out


@pytest.mark.parametrize(
    "prefix",
    ["%EF%BF%BD", "%EF%BF%BD" * 5, "%E2%82", "%E0%A0", "%F0%90%80", "%F0%90%80" * 5],
)
def test_utf8_replacement_and_ill_formed_prefixes_do_not_shift_pan_masking(prefix: str) -> None:
    encoded_pan = "".join(f"%{ord(ch):02X}" for ch in PAN_A)
    pan_out = redact_text(f"GET /?x={prefix}{encoded_pan}")
    assert pan_out.endswith("******234F"), pan_out
    assert "ABCDE" not in pan_out and "1234F" not in pan_out



# --- 3. PAN ids can be found from the command line --------------------------------------------



# --- 7 (comment). PAN ids can be found from the command line ------------------------------------


def test_cli_lists_pan_ids_without_the_full_pan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cli_env(tmp_path, monkeypatch)
    conn = connect_rw(Config.load().db_path)
    ids = {r["pan"]: r["pan_id"] for r in conn.execute("SELECT pan, pan_id FROM pans")}
    labels = [r["label"] for r in conn.execute("SELECT label FROM pans")]
    conn.close()
    capsys.readouterr()

    cli_main.main(["pans"])
    out = capsys.readouterr().out
    for pan, pan_id in ids.items():
        assert pan_id in out
        assert pan not in out  # never the full PAN
        assert "******" + pan[-4:] in out
    for label in labels:
        assert label in out



def test_cli_pans_refuses_a_missing_database_without_creating_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(tmp_path / "cfg"))
    with pytest.raises(SystemExit) as exc:
        cli_main.main(["pans"])
    assert exc.value.code != 0
    assert "chavanni migrate" in capsys.readouterr().err
    assert not (tmp_path / "data" / "chavanni.db").exists()


def test_cli_pans_leaves_a_missing_or_existing_data_folder_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(data))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(tmp_path / "cfg"))
    with pytest.raises(SystemExit):
        cli_main.main(["pans"])
    assert not data.exists()

    data.mkdir()
    keep = data / "keep.txt"
    keep.write_text("keep", encoding="utf-8")
    before = sorted(str(p.relative_to(data)) for p in data.rglob("*"))
    with pytest.raises(SystemExit):
        cli_main.main(["pans"])
    after = sorted(str(p.relative_to(data)) for p in data.rglob("*"))
    assert after == before
    assert keep.read_text(encoding="utf-8") == "keep"


def test_cli_pans_does_not_migrate_an_older_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    next_migration,
) -> None:
    data = tmp_path / "data"
    db = data / "chavanni.db"
    next_migration.make_older_db(db)
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(data))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(tmp_path / "cfg"))
    with pytest.raises(SystemExit) as exc:
        cli_main.main(["pans"])
    assert exc.value.code != 0
    assert "chavanni migrate" in capsys.readouterr().err
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    finally:
        conn.close()
    assert not (data / "backups" / "pre-migration").exists()



# --- 4 (comment). Session ids are never reused -------------------------------------------------


def test_a_deleted_session_id_is_never_handed_out_again(env) -> None:
    _cfg_, conn, _app = env
    first = create_session(conn, scope="full")
    second = create_session(conn, scope="full")
    assert second.row_id > first.row_id
    with write_tx(conn):
        conn.execute("DELETE FROM sessions WHERE id = ?", (second.row_id,))  # the newest one is signed out
    third = create_session(conn, scope="full")
    assert third.row_id > second.row_id, "the id of a signed-out session was reused"


def test_a_stale_sign_out_cannot_end_a_newer_session(env) -> None:
    cfg, conn, app = env
    mine = create_session(conn, scope="full")
    old = create_session(conn, scope="full")
    c = _client(app, cfg, mine.session_id)
    stale_id = next(s["id"] for s in c.get("/api/settings/sessions").json() if not s["current"])
    assert c.delete(f"/api/settings/sessions/{stale_id}", headers=HDRS).status_code == 200
    newer = create_session(conn, scope="full")  # a new sign-in after the list was loaded
    assert newer.row_id != stale_id
    # The stale tab's button is pressed again: it finds nothing, and the new session survives.
    assert c.delete(f"/api/settings/sessions/{stale_id}", headers=HDRS).status_code == 404
    assert _client(app, cfg, newer.session_id).get("/api/overview").status_code == 200
    assert old  # the signed-out one stays signed out
    assert _client(app, cfg, old.session_id).get("/api/overview").status_code == 401


# --- 8. One folder that cannot be tightened does not stop the rest -----------------------------


def test_permission_fixup_continues_when_one_folder_fails_and_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = _cfg(tmp_path)
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    cfg.data_dir.chmod(0o755)
    cfg.db_path.chmod(0o644)
    cfg.imports_dir.chmod(0o755)
    raw = cfg.imports_dir / ("d" * 64)
    raw.write_bytes(b"x")
    raw.chmod(0o644)
    real_chmod = os.chmod

    def flaky(path, mode, *a, **k):  # noqa: ANN001, ANN002, ANN003
        if Path(path) == cfg.data_dir:
            raise PermissionError(1, "Operation not permitted")
        return real_chmod(path, mode, *a, **k)

    monkeypatch.setattr(os, "chmod", flaky)
    with caplog.at_level(logging.WARNING):
        create_app(cfg)
    assert _mode(cfg.db_path) == 0o600
    assert _mode(cfg.imports_dir) == 0o700
    assert _mode(raw) == 0o600
    assert any(str(cfg.data_dir) in r.getMessage() for r in caplog.records)


def test_failing_top_level_folder_chmod_is_warned_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = _cfg(tmp_path)
    cfg.ensure_dirs()
    cfg.data_dir.chmod(0o755)
    cfg.config_dir.chmod(0o755)
    real_chmod = os.chmod

    def flaky(path, mode, *a, **k):  # noqa: ANN001, ANN002, ANN003
        if Path(path) in (cfg.data_dir, cfg.config_dir):
            raise PermissionError(1, "Operation not permitted")
        return real_chmod(path, mode, *a, **k)

    monkeypatch.setattr(os, "chmod", flaky)
    with caplog.at_level(logging.WARNING):
        warnings = cfg.ensure_dirs()
    for folder in (cfg.data_dir, cfg.config_dir):
        assert sum(str(folder) in w for w in warnings) == 1
        assert sum(str(folder) in r.getMessage() for r in caplog.records) == 1


# --- 9. Passkey removal confirm does not squeeze the Created column ---------------------------


def test_passkey_removal_confirm_is_a_full_width_row() -> None:
    root = Path(__file__).resolve().parents[2]
    source = (root / "frontend" / "src" / "components" / "settings" / "SettingsPasskeysCard.tsx").read_text(encoding="utf-8")
    passkeys = source[source.index("passkeys.map"):]
    assert "<td colSpan={4}" in passkeys
    assert "whitespace-nowrap" in passkeys
    assert "max-w-[calc(100vw-92px)]" in passkeys
    assert "break-words" in passkeys


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("<!doctype html><title>x</title><div id=root></div>")
    (static / "assets" / "app.js").write_text("console.log(1)")
    (static / "assets" / "app.css").write_text("body{color:red}")
    monkeypatch.setattr(spa_mod, "STATIC_DIR", static)
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    try:
        seed_demo_data(conn)
        sess = create_session(conn, scope="full")
    finally:
        conn.close()
    c = TestClient(create_app(cfg), base_url="https://localhost")
    c.cookies.set(session_cookie_name(cfg), sess.session_id)
    return c


def _csp(resp) -> dict[str, list[str]]:  # noqa: ANN001
    raw = resp.headers["content-security-policy"]
    out: dict[str, list[str]] = {}
    for part in raw.split(";"):
        bits = part.split()
        if bits:
            out[bits[0]] = bits[1:]
    return out


def _assert_browser_headers(resp) -> None:  # noqa: ANN001
    h = resp.headers
    csp = _csp(resp)
    assert csp["default-src"] == ["'self'"]
    assert csp["script-src"] == ["'self'"]  # no inline scripts, no eval
    assert csp["object-src"] == ["'none'"]
    assert csp["base-uri"] == ["'self'"]
    assert csp["form-action"] == ["'self'"]
    assert csp["frame-ancestors"] == ["'none'"]
    assert "'self'" in csp["connect-src"]
    assert "'unsafe-eval'" not in h["content-security-policy"]
    assert h["x-content-type-options"] == "nosniff"
    assert h["x-frame-options"] == "DENY"
    assert h["referrer-policy"] in ("no-referrer", "same-origin", "strict-origin-when-cross-origin")


def test_page_has_security_headers(client: TestClient) -> None:
    for path in ("/", "/holdings", "/some/spa/route"):
        r = client.get(path)
        assert r.status_code == 200
        assert "<div id=root>" in r.text
        _assert_browser_headers(r)


def test_api_has_security_headers_and_is_not_cacheable(client: TestClient) -> None:
    for path in ("/api/health", "/api/overview", "/api/holdings", "/api/meta", "/api/auth/status"):
        r = client.get(path)
        assert r.status_code == 200, path
        _assert_browser_headers(r)
        assert "no-store" in r.headers["cache-control"], path


def test_api_errors_and_downloads_are_not_cacheable(client: TestClient) -> None:
    missing = client.get("/api/does-not-exist")
    assert missing.status_code == 404
    assert "no-store" in missing.headers["cache-control"]
    _assert_browser_headers(missing)

    csv = client.get("/api/export/ledger.csv")
    assert csv.status_code == 200
    assert "no-store" in csv.headers["cache-control"]
    assert csv.headers["x-content-type-options"] == "nosniff"

    anon = TestClient(client.app, base_url="https://localhost")
    denied = anon.get("/api/overview")
    assert denied.status_code == 401
    assert "no-store" in denied.headers["cache-control"]
    _assert_browser_headers(denied)


def test_static_files_have_security_headers(client: TestClient) -> None:
    for path, kind in (("/assets/app.js", "javascript"), ("/assets/app.css", "css")):
        r = client.get(path)
        assert r.status_code == 200
        assert kind in r.headers["content-type"]
        _assert_browser_headers(r)
        # Hashed build output may be cached forever; only the API must not be.
        assert r.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert "no-store" not in r.headers.get("cache-control", "")


def test_spa_shell_revalidates_and_missing_scripts_are_404(client: TestClient) -> None:
    for path in ("/", "/holdings", "/tax?pan_id=p123456789012"):
        r = client.get(path)
        assert r.status_code == 200
        assert "<div id=root>" in r.text
        assert r.headers["cache-control"] == "no-cache"
        _assert_browser_headers(r)
    head = client.head("/")
    assert head.status_code == 200
    assert head.headers["cache-control"] == "no-cache"

    # An old tab asking for a chunk the new build replaced gets 404, not the HTML shell.
    for path in ("/assets/index-old.js", "/assets/missing-chunk.css", "/assets", "/old-entry.js"):
        for method in ("GET", "HEAD"):
            r = client.request(method, path)
            assert r.status_code == 404, (method, path, r.status_code)
            if method == "GET":
                assert "<div id=root>" not in r.text
            _assert_browser_headers(r)


def test_missing_assets_without_a_built_assets_folder_are_still_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<!doctype html><title>x</title><div id=root></div>")
    monkeypatch.setattr(spa_mod, "STATIC_DIR", static)
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    c = TestClient(create_app(cfg), base_url="https://localhost")
    assert c.get("/").status_code == 200
    missing = c.get("/assets/index-old.js")
    assert missing.status_code == 404
    assert "<div id=root>" not in missing.text



def test_csp_allows_what_the_built_app_needs(client: TestClient) -> None:
    csp = _csp(client.get("/"))
    # Charts and Tailwind set inline style attributes (allowed), but no <style> element (#73);
    # fonts are served from the same origin.
    assert csp["style-src-attr"] == ["'unsafe-inline'"]
    assert csp["style-src"] == ["'self'"]
    assert "'self'" in csp["font-src"]
    assert "data:" in csp["img-src"]


def _redaction_cfg(tmp_path: Path) -> Config:
    return Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")


# --- 1. Double-encoded PANs in a request path are already masked by #73 -------------------------


@pytest.mark.parametrize(
    "line",
    [
        "GET /%2541BCDE1234F HTTP/1.1",
        "GET /%2541BCDE%2531234F HTTP/1.1",
        "GET /api/holdings?pan=ABCDE%2531234F HTTP/1.1",
        "GET /%252541BCDE1234F HTTP/1.1",
        # Mixed-case hex escapes and mixed-case PAN letters, double- and triple-encoded.
        "GET /%2561bCdE%2531234f HTTP/1.1",
        "GET /%252541bCdE1234f HTTP/1.1",
    ],
)
def test_double_encoded_pan_in_a_request_path_is_masked(line: str) -> None:
    out = redact_pans(line)
    assert "ABCDE" not in out.upper()
    assert "234F" not in out.replace("******234F", "")
    assert "******234F" in out


# --- 2. One web process per data folder (in-memory rate limits cannot split) --------------------


def test_a_second_web_server_on_the_same_data_folder_is_refused(tmp_path: Path) -> None:
    cfg = _redaction_cfg(tmp_path)
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    with TestClient(create_app(cfg)):
        with pytest.raises(RuntimeError, match="one web|Another Chavanni web"):
            with TestClient(create_app(cfg)):
                pass
    # Once the first server stops, the lock is released and a new one can start.
    with TestClient(create_app(cfg)):
        pass


# --- 3. Every passkey Remove button has its own accessible name ---------------------------------


def test_each_passkey_remove_button_has_its_own_accessible_name() -> None:
    root = Path(__file__).resolve().parents[2]
    source = (root / "frontend" / "src" / "components" / "settings" / "SettingsPasskeysCard.tsx").read_text(encoding="utf-8")
    passkeys = source[source.index("passkeys.map"):]
    label = (
        "aria-label={`Remove passkey ${pk.label}, "
        "created ${formatIst(pk.created_at, { seconds: true })}`}"
    )
    assert passkeys.count(label) == 2


# --- 4. Percent decoding is linear on large invalid input ---------------------------------------


@pytest.mark.speed
def test_a_large_line_of_invalid_percent_escapes_is_fast() -> None:
    line = "GET /?x=" + "%80" * (500_000 // 3)
    out = redact_pans(line)
    elapsed = fastest(lambda: redact_pans(line), 3.0)
    assert len(out) == len(line)
    assert elapsed < 3.0, f"redacting {len(line)} chars took {elapsed:.2f}s"


# --- 5. `chavanni pans` reports a SELECT failure cleanly ----------------------------------------


def test_cli_pans_reports_a_query_error_without_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    db = data / "chavanni.db"
    conn = sqlite3.connect(str(db))
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.close()
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(data))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(tmp_path / "cfg"))

    with pytest.raises(SystemExit) as exc:
        cli_main.main(["pans"])
    assert exc.value.code != 0
    err = capsys.readouterr().err
    assert "Error:" in err and "Could not read PANs" in err
    assert "chavanni migrate" in err
    assert "Traceback" not in err


# --- 6. Partly percent-encoded secrets: closed won't-fix per the #76 decision -------------------

# Rule (option (a) from the third-agent decision on #76): mask a token or PAN that appears in the
# raw text or after any full percent-decoding round (0-4). Do not split an escape across a secret
# boundary, so partially encoded prefixes such as `%4chv%5f...` and `%2BBCDE%31234F` are left
# unchanged: they decode to `Lhv_...` and `+BCDE1234F`, not to a token or PAN.

MUST_MASK_CASES = [
    (
        "GET /api/holdings?pan=ABCDE1234F HTTP/1.1",
        "GET /api/holdings?pan=******234F HTTP/1.1",
    ),
    (
        "GET /api/holdings?pan=ABCDE%31234F HTTP/1.1",
        "GET /api/holdings?pan=******234F HTTP/1.1",
    ),
    (
        "GET /%2541BCDE%2531234F HTTP/1.1",
        "GET /******234F HTTP/1.1",
    ),
    (
        "GET /%25%34%31BCDE%25%33%31234F HTTP/1.1",
        "GET /******234F HTTP/1.1",
    ),
    (
        "GET /%252541BCDE1234F HTTP/1.1",
        "GET /******234F HTTP/1.1",
    ),
    (
        "GET /%2561bCdE%2531234f HTTP/1.1",
        "GET /******234F HTTP/1.1",
    ),
    (
        "GET /api/holdings?pan=ABCDE%201234%20F HTTP/1.1",
        "GET /api/holdings?pan=******234F HTTP/1.1",
    ),
    (
        "GET /api/holdings?pan=ABCDE%25201234%2520F HTTP/1.1",
        "GET /api/holdings?pan=******234F HTTP/1.1",
    ),
    (
        "GET /api/holdings?pan=%2BBBBBB%32222B HTTP/1.1",
        "GET /api/holdings?pan=%2B******222B HTTP/1.1",
    ),
    (
        "GET /api/holdings?pan=%2BBBBBB%202222%20B HTTP/1.1",
        "GET /api/holdings?pan=%2B******222B HTTP/1.1",
    ),
    (
        "GET /api/holdings?pan=10%ABCDE%201234%20F HTTP/1.1",
        "GET /api/holdings?pan=10%******234F HTTP/1.1",
    ),
    (
        "GET /api/holdings?pan=%2BBBBB2222B HTTP/1.1",
        "GET /api/holdings?pan=%2******222B HTTP/1.1",
    ),
]

MUST_NOT_MASK_LINES = [
    "GET /?x=%2BBCDE%31234F HTTP/1.1",
    "GET /?x=%2BBCDE%2531234F HTTP/1.1",
    "GET /?x=%2BBCDE%201234%20F HTTP/1.1",
    "GET /api/holdings?pan_id=p000000000001 HTTP/1.1",
    "GET /api/holdings?isin=INE467B01029 HTTP/1.1",
    "GET /api/x?a=%2B&b=%31 HTTP/1.1",
]


@pytest.mark.parametrize(("line", "expected"), MUST_MASK_CASES)
def test_redaction_rule_masks_raw_and_fully_decoded_secrets(line: str, expected: str) -> None:
    assert redact_text(line) == expected


@pytest.mark.parametrize("line", MUST_NOT_MASK_LINES)
def test_redaction_rule_leaves_ordinary_and_partial_escape_lines_alone(line: str) -> None:
    assert redact_text(line) == line



# --- 7. Passkey confirmation stays visible while the table is scrolled sideways -----------------


def test_passkey_confirmation_row_sticks_to_the_left_edge() -> None:
    root = Path(__file__).resolve().parents[2]
    source = (root / "frontend" / "src" / "components" / "settings" / "SettingsPasskeysCard.tsx").read_text(encoding="utf-8")
    passkeys = source[source.index("passkeys.map"):]
    assert "sticky left-3" in passkeys
    assert "<td colSpan={4}" in passkeys
    assert "max-w-[calc(100vw-92px)]" in passkeys


def test_guarded_decode_pass_is_skipped_when_only_one_round_decodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A literal `%` followed by many invalid escapes decodes in one round, so the guarded pass
    (which can only differ from round 2 on) must not run again over the whole line."""
    from chavanni.core import log_redaction

    calls: list[bool] = []
    real = log_redaction._decode_rounds_with_spans

    def spy(text: str, *, guard_literal_percent: bool = False):  # type: ignore[no-untyped-def]
        calls.append(guard_literal_percent)
        return real(text, guard_literal_percent=guard_literal_percent)

    monkeypatch.setattr(log_redaction, "_decode_rounds_with_spans", spy)
    line = "GET /?x=10%" + "%80" * 2000 + " HTTP/1.1"
    assert redact_text(line) == line
    assert True not in calls
