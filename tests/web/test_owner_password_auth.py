"""Tests for the single-owner username/password sign-in flow."""

# ruff: noqa: I001

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw
from chavanni.core.db.migrate import migrate
from chavanni.web.app import create_app


ORIGIN = {"Origin": "https://localhost"}


def _client(tmp_path: Path) -> tuple[TestClient, Config]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return TestClient(create_app(cfg), base_url="https://localhost"), cfg


def test_first_run_creates_the_only_owner_and_sets_a_session(tmp_path: Path) -> None:
    client, cfg = _client(tmp_path)
    status = client.get("/api/auth/status")
    assert status.status_code == 200
    assert status.json()["owner_setup_required"] is True
    assert status.json()["authenticated"] is False

    setup = client.post(
        "/api/auth/setup",
        json={"username": "Primary.Owner", "password": "a-long-owner-password-123"},
        headers=ORIGIN,
    )
    assert setup.status_code == 200, setup.text
    assert setup.json() == {"authenticated": True, "username": "primary.owner"}
    cookie = setup.headers.get("set-cookie", "")
    assert "chavanni_session" in cookie or "__Host-chavanni_session" in cookie

    status = client.get("/api/auth/status")
    assert status.json()["authenticated"] is True
    assert status.json()["owner_setup_required"] is False

    conn = connect_rw(cfg.db_path)
    try:
        row = conn.execute(
            "SELECT username, password_hash, salt FROM owner_credentials"
        ).fetchone()
        assert row["username"] == "primary.owner"
        assert bytes(row["password_hash"]) != b"a-long-owner-password-123"
        assert len(bytes(row["salt"])) == 16
        assert conn.execute("SELECT count(*) FROM owner_credentials").fetchone()[0] == 1
    finally:
        conn.close()

    duplicate = client.post(
        "/api/auth/setup",
        json={"username": "another", "password": "another-long-password-123"},
        headers=ORIGIN,
    )
    assert duplicate.status_code == 409


def test_owner_can_log_out_and_sign_back_in_with_password(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    setup = client.post(
        "/api/auth/setup",
        json={"username": "owner", "password": "a-long-owner-password-123"},
        headers=ORIGIN,
    )
    assert setup.status_code == 200

    logout = client.post("/api/auth/logout", headers=ORIGIN)
    assert logout.status_code == 200
    assert client.get("/api/auth/status").json()["authenticated"] is False

    wrong = client.post(
        "/api/auth/login",
        json={"username": "owner", "password": "wrong-password"},
        headers=ORIGIN,
    )
    assert wrong.status_code == 401

    login = client.post(
        "/api/auth/login",
        json={"username": "OWNER", "password": "a-long-owner-password-123"},
        headers=ORIGIN,
    )
    assert login.status_code == 200, login.text
    assert client.get("/api/auth/status").json()["authenticated"] is True


def test_owner_setup_validates_credentials(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    short_password = client.post(
        "/api/auth/setup",
        json={"username": "owner", "password": "short"},
        headers=ORIGIN,
    )
    assert short_password.status_code == 422

    invalid_username = client.post(
        "/api/auth/setup",
        json={"username": "owner name", "password": "a-long-owner-password-123"},
        headers=ORIGIN,
    )
    assert invalid_username.status_code == 422
    assert client.get("/api/auth/status").json()["owner_setup_required"] is True
