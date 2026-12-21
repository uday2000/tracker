"""Sample mode isolation and real-data safety across web, CLI and API."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from chavanni.cli.main import main as cli_main
from chavanni.core.config import Config
from chavanni.core.data_mode import (
    SAMPLE_MARKER_CONTENT,
    SAMPLE_MARKER_FILENAME,
    DataModeController,
    read_active_mode,
    write_active_mode,
)
from chavanni.core.db.connect import connect_rw
from chavanni.core.db.migrate import migrate
from chavanni.core.scheduler import SchedulerLoop
from chavanni.core.seed_demo import seed_demo_data
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name
from chavanni.web.routes.common import get_data_context

ORIGIN = {"Origin": "https://localhost"}

def _cfg(tmp_path: Path, name: str = "t") -> Config:
    cfg = Config.load(data_dir=tmp_path / name / "data", config_dir=tmp_path / name / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg

def _seed(cfg: Config) -> str:
    conn = connect_rw(cfg.db_path)
    try:
        seed_demo_data(conn)
        return create_session(conn, scope="full").session_id
    finally:
        conn.close()

def _client(cfg: Config, session: str) -> TestClient:
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), session)
    return client

def _manual_body(name: str) -> bytes:
    return json.dumps(
        {
            "pan": "ABCDE1234F",
            "kind": "ppf",
            "name": name,
            "event_type": "CONTRIBUTION",
            "trade_date": "2025-06-01",
            "quantity": "1",
            "price": "1",
            "amount": "1000",
        }
    ).encode()

def _db_has_event(db_path: Path, name: str) -> bool:
    if not db_path.exists():
        return False
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT 1 FROM ledger_events le JOIN instruments i ON i.id = le.instrument_id "
            "WHERE i.name = ? LIMIT 1",
            (name,),
        ).fetchone()
        return row is not None
    finally:
        conn.close()

def _real_files(cfg: Config) -> tuple[object, ...]:
    def tree(root: Path) -> tuple[object, ...]:
        if not root.exists():
            return ()
        return tuple(
            (p.relative_to(root).as_posix(), p.read_bytes() if p.is_file() else None)
            for p in sorted(root.rglob("*"))
        )

    return (tree(cfg.imports_dir), tree(cfg.backups_dir), tree(cfg.data_dir / "outside"))

# --- 1. Second backup folder and write guard in sample mode --------------------------------

def test_sample_mode_refuses_second_backup_folder_and_never_writes_outside(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _seed(cfg)
    before = _real_files(cfg)
    outside = tmp_path / "outside"
    outside.mkdir()
    with _client(cfg, session) as client:
        assert (
            client.post(
                "/api/sample-data/enter",
                headers={**ORIGIN, "X-Chavanni-Data-Mode": "real"},
            ).status_code
            == 200
        )
        headers = {**ORIGIN, "X-Chavanni-Data-Mode": "sample"}

        # Real backups folder as the second backup folder is refused with the binding message.
        refused = client.patch(
            "/api/settings/preferences",
            json={"preferences": {"backup_second_dir": str(cfg.backups_dir)}, "confirm_backup_second_dir": True},
            headers=headers,
        )
        assert refused.status_code == 400, refused.text
        assert "Not available with sample data" in refused.json()["detail"]

        # Even settings written directly into the sample DB cannot make a sample backup use it.
        sample_cfg = cfg.data_dir / "sample"
        conn = connect_rw(sample_cfg / "chavanni.db")
        try:
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES ('backup_second_dir', ?, '2025-01-01') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(outside),),
            )
        finally:
            conn.close()
        backup = client.post("/api/jobs/backup/run", headers=headers)
        assert backup.status_code == 200, backup.text
        assert not any(outside.iterdir())
        assert not (tmp_path / "outside" / ".chavanni-backup-folder").exists()
        assert not any((cfg.data_dir / "sample" / "backups").rglob("*sample*"))
        # Nothing in the real data folder was touched by the sample backup.
        assert _real_files(cfg) == before

        # A sample-mode CLI full backup cannot write outside <data>/sample either.
        dest = outside / "sample-full.chavanni-backup"
        import io
        import sys

        old_stdin = sys.stdin
        sys.stdin = io.StringIO("a-long-enough-passphrase\n")
        try:
            with pytest.raises(SystemExit):
                cli_main(["--sample", "backup-encrypted", str(dest)])
        finally:
            sys.stdin = old_stdin
        assert not dest.exists()
        assert not any(outside.iterdir())

# --- 2. One place decides the data set -------------------------------------------------------

def _depends_on_data_context(dependant: object) -> bool:
    call = getattr(dependant, "call", None) or getattr(dependant, "dependency", None)
    if call is get_data_context or getattr(call, "__name__", "") == "get_data_context":
        return True
    return any(
        _depends_on_data_context(child)
        for child in getattr(dependant, "dependencies", ())
    )

def test_every_state_changing_route_uses_data_context_dependency(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    app = create_app(cfg)
    exceptions = {
        ("POST", "/api/auth/register/options"),
        ("POST", "/api/auth/register/verify"),
        ("POST", "/api/auth/login/options"),
        ("POST", "/api/auth/login/verify"),
        ("POST", "/api/auth/recovery/login"),
        ("POST", "/api/auth/logout"),
        ("POST", "/api/sample-data/enter"),
        ("POST", "/api/sample-data/leave"),
    }
    missing: list[str] = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        methods = {m for m in route.methods if m in {"POST", "PUT", "PATCH", "DELETE"}}
        if not methods:
            continue
        if all((m, route.path) in exceptions for m in methods):
            continue
        if not _depends_on_data_context(route.dependant):
            missing.append(f"{sorted(methods)} {route.path}")
    assert missing == []

async def _raw_manual_request(
    app: object,
    cfg: Config,
    session: str,
    header_mode: str,
    body: bytes,
    *,
    before_body=None,
    first_receive_event: asyncio.Event | None = None,
) -> tuple[int, dict]:
    headers = [
        (b"host", b"localhost"),
        (b"origin", b"https://localhost"),
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cookie", f"{session_cookie_name(cfg)}={session}".encode("ascii")),
        (b"x-chavanni-data-mode", header_mode.encode("ascii")),
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/api/manual-events",
        "raw_path": b"/api/manual-events",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 1234),
        "server": ("localhost", 443),
        "state": {},
    }
    state = {"calls": 0}
    messages: list[dict] = []

    async def receive() -> dict:
        state["calls"] += 1
        if state["calls"] == 1:
            if first_receive_event is not None:
                first_receive_event.set()
            return {"type": "http.request", "body": b"", "more_body": True}
        if before_body is not None:
            await before_body()
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict) -> None:
        messages.append(message)

    await app(scope, receive, send)  # type: ignore[operator]
    status = next(m["status"] for m in messages if m["type"] == "http.response.start")
    raw_body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except Exception:
        parsed = {"raw": raw_body.decode("utf-8", "replace")}
    return status, parsed

def _race_app(cfg: Config, name: str):
    app = create_app(cfg)
    session = _seed(cfg)
    return app, session

def test_switch_between_headers_and_body_is_refused_both_ways(tmp_path: Path) -> None:
    # Sample header, Leave between headers and body: must not write the real ledger.
    cfg = _cfg(tmp_path, "a")
    app, session = _race_app(cfg, "a")
    controller: DataModeController = app.state.data_mode

    async def case_sample_then_leave() -> None:
        controller.enter_sample()
        status, payload = await _raw_manual_request(
            app,
            cfg,
            session,
            "sample",
            _manual_body("Race sample to real"),
            before_body=lambda: asyncio.sleep(0, result=controller.leave_sample()),
        )
        assert status == 409, payload
        assert not _db_has_event(cfg.db_path, "Race sample to real")

    asyncio.run(case_sample_then_leave())

    # Real header, Explore between headers and body: must not write the sample ledger.
    cfg_b = _cfg(tmp_path, "b")
    app_b, session_b = _race_app(cfg_b, "b")
    controller_b: DataModeController = app_b.state.data_mode

    async def case_real_then_enter() -> None:
        status, payload = await _raw_manual_request(
            app_b,
            cfg_b,
            session_b,
            "real",
            _manual_body("Race real to sample"),
            before_body=lambda: asyncio.sleep(0, result=controller_b.enter_sample()),
        )
        assert status == 409, payload
        assert not _db_has_event(cfg_b.data_dir / "sample" / "chavanni.db", "Race real to sample")
        assert not _db_has_event(cfg_b.db_path, "Race real to sample")

    asyncio.run(case_real_then_enter())

def test_concurrent_writes_around_leave_and_explore_never_cross_databases(tmp_path: Path) -> None:
    async def run_case(cfg: Config, app: object, session: str, start_mode: str, switch) -> None:
        controller: DataModeController = app.state.data_mode  # type: ignore[attr-defined]
        if start_mode == "sample":
            controller.enter_sample()
        else:
            write_active_mode(cfg, "real")
            # make sure controller state is real (fresh app)
        count = 10
        first_events = [asyncio.Event() for _ in range(count)]
        release = asyncio.Event()

        async def one(i: int):
            name = f"Concurrent {start_mode} write {i}"
            body = _manual_body(name)

            async def wait() -> None:
                await release.wait()

            return await _raw_manual_request(
                app,
                cfg,
                session,
                start_mode,
                body,
                before_body=wait,
                first_receive_event=first_events[i],
            )

        tasks = [asyncio.create_task(one(i)) for i in range(count)]
        await asyncio.gather(*(e.wait() for e in first_events))
        switch()
        release.set()
        results = await asyncio.gather(*tasks)
        assert all(status == 409 for status, _ in results), results
        for i in range(count):
            name = f"Concurrent {start_mode} write {i}"
            assert not _db_has_event(cfg.db_path, name)
            sample_db = cfg.data_dir / "sample" / "chavanni.db"
            assert not _db_has_event(sample_db, name)

    # Sample writes racing with Leave.
    cfg_a = _cfg(tmp_path, "a")
    app_a = create_app(cfg_a)
    session_a = _seed(cfg_a)
    asyncio.run(
        run_case(
            cfg_a,
            app_a,
            session_a,
            "sample",
            app_a.state.data_mode.leave_sample,
        )
    )

    # Real writes racing with Explore.
    cfg_b = _cfg(tmp_path, "b")
    app_b = create_app(cfg_b)
    session_b = _seed(cfg_b)
    asyncio.run(
        run_case(
            cfg_b,
            app_b,
            session_b,
            "real",
            app_b.state.data_mode.enter_sample,
        )
    )

# --- 4. Only delete a sample folder the app made --------------------------------------------

def test_enter_sample_refuses_an_unowned_sample_folder_and_keeps_its_files(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _seed(cfg)
    sample_dir = cfg.data_dir / "sample"
    sample_dir.mkdir()
    note = sample_dir / "my-notes.txt"
    note.write_text("precious", encoding="utf-8")
    with _client(cfg, session) as client:
        refused = client.post("/api/sample-data/enter", headers=ORIGIN)
        assert refused.status_code == 400, refused.text
        assert str(sample_dir) in refused.json()["detail"]
        assert note.read_text(encoding="utf-8") == "precious"
        assert cfg.data_dir.joinpath("active-mode").read_text() == "real\n" if cfg.data_dir.joinpath("active-mode").exists() else True
        assert not (sample_dir / SAMPLE_MARKER_FILENAME).exists()

    # An empty sample folder is fine and gets the marker; leaving removes it.
    note.unlink()
    with _client(cfg, session) as client:
        entered = client.post("/api/sample-data/enter", headers=ORIGIN)
        assert entered.status_code == 200, entered.text
        marker = sample_dir / SAMPLE_MARKER_FILENAME
        assert marker.is_file() and marker.read_text(encoding="utf-8") == SAMPLE_MARKER_CONTENT
        left = client.post("/api/sample-data/leave", headers={**ORIGIN, "X-Chavanni-Data-Mode": "sample"})
        assert left.status_code == 200, left.text
        assert not sample_dir.exists()

# --- 5. Damaged active-mode file means real everywhere --------------------------------------
def test_cli_sample_pans_without_sample_data_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(cfg.data_dir))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(cfg.config_dir))
    with pytest.raises(SystemExit) as exc:
        cli_main(["--sample", "pans"])
    assert exc.value.code != 0
    out = capsys.readouterr()
    assert "no sample data" in (out.out + out.err).lower()
    assert not (cfg.data_dir / "sample").exists()

def test_cli_sample_run_sync_nav_fails_plainly_without_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(cfg.data_dir))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(cfg.config_dir))
    # A sample database to run against.
    from chavanni.core.data_mode import ensure_sample_database

    ensure_sample_database(cfg, fresh=True)
    with pytest.raises(SystemExit):
        cli_main(["--sample", "run", "sync-nav"])
    captured = capsys.readouterr()
    text = (captured.out + captured.err).lower()
    assert "sample" in text and "traceback" not in text

def test_sample_mode_export_file_names_include_sample(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _seed(cfg)
    with _client(cfg, session) as client:
        real_csv = client.get("/api/export/ledger.csv")
        assert "chavanni_ledger.csv" in real_csv.headers["content-disposition"]
        assert client.post("/api/sample-data/enter", headers=ORIGIN).status_code == 200
        headers = {**ORIGIN, "X-Chavanni-Data-Mode": "sample"}
        for path in ("/api/export/ledger.csv", "/api/export/ledger.zip"):
            r = client.get(path)
            assert r.status_code == 200
            assert "sample" in r.headers["content-disposition"].lower()
        meta = client.get("/api/meta").json()
        pan_id = meta["pans"][0]["pan_id"]
        for path in (
            f"/api/gains/schedule-112a.csv?fy=2026-27&pan_id={pan_id}",
            f"/api/income.csv?fy=2026-27&pan_id={pan_id}",
        ):
            r = client.get(path)
            assert r.status_code == 200
            assert "sample" in r.headers["content-disposition"].lower()
        full = client.post(
            "/api/backup/full", json={"passphrase": "a-long-enough-passphrase"}, headers=headers
        )
        assert full.status_code == 200, full.text
        assert "sample" in full.headers["content-disposition"].lower()
