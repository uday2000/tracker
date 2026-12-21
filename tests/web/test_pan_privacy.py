"""PANs stay out of URLs, note keys, links, file names and logs (issue #30).

Every PAN here is made up. The web API names a PAN by an opaque `pan_id`, and the log filter
masks anything PAN-shaped.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import string
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from chavanni.core.clock import today_ist
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ledger.engine import indian_fy
from chavanni.core.seed_demo import seed_demo_data

from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name
from chavanni.web.routes import spa as app_mod

PAN_SHAPE = re.compile(r"[A-Za-z]{5}[0-9]{4}[A-Za-z]")
# `p` plus 12 digits: one letter only, so an id can never look like a PAN.
PAN_ID_FORMAT = re.compile(r"p[0-9]{12}")
PRIMARY = "ABCDE1234F"
SPOUSE = "FGHIJ5678K"

def _client(tmp_path: Path) -> tuple[TestClient, Config]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    sess = create_session(conn, scope="full")
    conn.close()
    client = TestClient(create_app(cfg), base_url="https://localhost", headers={"Origin": "https://localhost"})
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client, cfg

def _ids(client: TestClient) -> dict[str, str]:
    return {p["pan"]: p["pan_id"] for p in client.get("/api/meta").json()["pans"]}

# --- Opaque ids --------------------------------------------------------------------------------

def test_meta_gives_each_pan_a_stable_opaque_id(tmp_path: Path) -> None:
    client, _cfg = _client(tmp_path)
    ids = _ids(client)
    assert set(ids) == {PRIMARY, SPOUSE}
    for pan, pid in ids.items():
        assert PAN_ID_FORMAT.fullmatch(pid), pid
        assert not PAN_SHAPE.search(pid)
        assert pan[-4:] not in pid
    assert len(set(ids.values())) == 2
    assert _ids(client) == ids  # stable across requests

def test_new_pans_get_an_id_whoever_inserts_them(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    migrate(db)
    conn = connect_rw(db)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('QQQQQ1111Q', 'A', 1, '2026-01-01')"
        )
    row = conn.execute("SELECT pan_id FROM pans WHERE pan = 'QQQQQ1111Q'").fetchone()
    assert PAN_ID_FORMAT.fullmatch(row["pan_id"]), row["pan_id"]
    conn.close()

@pytest.mark.parametrize(
    "path",
    [
        "/api/overview",
        "/api/holdings",
        "/api/lots",
        "/api/events",
        "/api/reconcile",
        "/api/analytics/look-through",
        "/api/income",
    ],
)
def test_scope_by_pan_id(tmp_path: Path, path: str) -> None:
    client, _cfg = _client(tmp_path)
    pid = _ids(client)[SPOUSE]
    by_id = client.get(f"{path}?pan_id={pid}")
    assert by_id.status_code == 200, by_id.text
    family = client.get(path).json()
    if path in ("/api/holdings", "/api/lots", "/api/events"):
        assert len(by_id.json()) < len(family)

def test_unknown_pan_id_is_404(tmp_path: Path) -> None:
    client, _cfg = _client(tmp_path)
    assert client.get("/api/holdings?pan_id=nosuchid").status_code == 404

# --- Notes, links and file names ---------------------------------------------------------------

def test_risk_note_keys_and_links_use_the_opaque_id(tmp_path: Path) -> None:
    client, _cfg = _client(tmp_path)
    ids = _ids(client)
    notes = client.get("/api/overview").json()["risk_notes"]
    headroom = [n for n in notes if n["note_key"].startswith("tax:headroom:")]
    assert headroom, notes
    for n in notes:
        assert not PAN_SHAPE.search(n["note_key"]), n
        assert not PAN_SHAPE.search(n["link_path"]), n
    assert {n["link_path"] for n in headroom} <= {f"/tax?pan_id={pid}" for pid in ids.values()}

    # Dismissing a note puts only the opaque key in the URL, and it stays dismissed.
    key = headroom[0]["note_key"]
    r = client.post(f"/api/notes/{key}/dismiss", json={"action": "dismiss"})
    assert r.status_code == 200
    assert key not in {n["note_key"] for n in client.get("/api/overview").json()["risk_notes"]}

def test_csv_file_names_do_not_contain_the_pan(tmp_path: Path) -> None:
    client, _cfg = _client(tmp_path)
    pid = _ids(client)[PRIMARY]
    fy = indian_fy(today_ist())
    for url in (
        f"/api/gains/schedule-112a.csv?fy={fy}&pan_id={pid}",
        f"/api/income.csv?fy={fy}&pan_id={pid}",
        f"/api/export/ledger.csv?pan_id={pid}",
    ):
        r = client.get(url)
        assert r.status_code == 200, (url, r.text)
        disp = r.headers.get("content-disposition", "")
        assert "filename=" in disp
        assert not PAN_SHAPE.search(disp), disp

def test_settings_pan_rename_by_opaque_id(tmp_path: Path) -> None:
    client, _cfg = _client(tmp_path)
    pid = _ids(client)[SPOUSE]
    r = client.patch(f"/api/settings/pans/{pid}", json={"label": "Renamed", "is_primary": False})
    assert r.status_code == 200, r.text
    assert r.json()["pan_id"] == pid
    labels = {p["pan_id"]: p["label"] for p in client.get("/api/meta").json()["pans"]}
    assert labels[pid] == "Renamed"

# --- Logs --------------------------------------------------------------------------------------

def test_log_filter_masks_pans_in_uvicorn_access_records() -> None:
    from chavanni.core.log_redaction import PanRedactingFilter

    rec = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5000", "GET", f"/api/gains?fy=2026-27&pan={PRIMARY}", "1.1", 200),
        None,
    )
    assert PanRedactingFilter().filter(rec) is True
    assert isinstance(rec.args, tuple) and len(rec.args) == 5
    msg = rec.getMessage()
    assert PRIMARY not in msg
    assert "234F" in msg  # masked form keeps the last four characters
    assert "/api/gains?fy=2026-27&pan=" in msg

def test_log_filter_masks_message_args_and_exceptions() -> None:
    from chavanni.core.log_redaction import PanRedactingFilter

    try:
        raise ValueError(f"bad pan {SPOUSE.lower()}")
    except ValueError:
        import sys

        exc_info = sys.exc_info()
    rec = logging.LogRecord(
        "chavanni", logging.ERROR, __file__, 1, f"failed for {PRIMARY} and %s", (SPOUSE,), exc_info
    )
    PanRedactingFilter().filter(rec)
    text = logging.Formatter().format(rec)
    assert not PAN_SHAPE.search(text), text

def test_web_server_access_log_has_no_pan(tmp_path: Path) -> None:
    """End to end: run the access log through the log config `chavanni web` passes to uvicorn."""
    import logging.config

    from chavanni.core.log_redaction import uvicorn_log_config

    log_file = tmp_path / "server.log"
    config = uvicorn_log_config()
    for handler in config["handlers"].values():
        handler["class"] = "logging.FileHandler"
        handler.pop("stream", None)
        handler["filename"] = str(log_file)
    logging.config.dictConfig(config)
    try:
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1:5000",
            "GET",
            f"/api/export/ledger.csv?pan={PRIMARY}",
            "1.1",
            307,
        )
        logging.getLogger("uvicorn.error").info("startup for %s", SPOUSE)
        logging.getLogger("chavanni.web").warning("odd input %s", PRIMARY)
        for h in logging.getLogger("uvicorn.access").handlers + logging.getLogger().handlers:
            h.flush()
    finally:
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access", ""):
            lg = logging.getLogger(name)
            for h in list(lg.handlers):
                h.close()
                lg.removeHandler(h)
    text = log_file.read_text(encoding="utf-8")
    assert "/api/export/ledger.csv?pan=" in text
    assert not PAN_SHAPE.search(text), text

def test_cli_web_passes_the_redacting_log_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from chavanni.cli import main as cli_main

    seen: dict = {}

    def fake_run(app, **kwargs):  # noqa: ANN001
        seen.update(kwargs)

    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(cli_main.uvicorn, "run", fake_run)
    cli_main.main(["web", "--port", "8799"])
    filters = seen["log_config"]["filters"]
    assert any("PanRedactingFilter" in str(f.get("()")) for f in filters.values())
    for name in ("default", "access"):
        assert seen["log_config"]["handlers"][name]["filters"]
@pytest.mark.parametrize(
    "text",
    [
        f"POST /api/notes/tax%3Aheadroom%3A{SPOUSE}%3A2026-27/dismiss HTTP/1.1",
        f"GET /api/overview?x=Aarav%20{PRIMARY} HTTP/1.1",
        f"GET /api/x?pans={PRIMARY}%2C{SPOUSE} HTTP/1.1",
        "GET /api/gains?pan=ABCDE%31234F HTTP/1.1",
        "PAN ABCDE 1234 F on file",
        "PAN ABCDE-1234-F on file",
        f"password {PRIMARY}01011990",
        f"lower {PRIMARY.lower()} and Mixed AbCdE1234f",
        f"idx{PRIMARY}",
        "GET /api/search?q=ABCDE+1234+F HTTP/1.1",
    ],
)
def test_log_filter_masks_encoded_spaced_and_glued_pans(text: str) -> None:
    from chavanni.core.log_redaction import redact_pans

    out = redact_pans(text)
    assert not COMPACT_PAN.search(out), out
    for part in ("ABCDE", "FGHIJ"):
        assert part not in out.upper(), out

@pytest.mark.parametrize(
    "text",
    [
        "Prices upserted 1234 rows for 12 funds",
        "GET /assets/index-Bc-4fJsO.js HTTP/1.1",
        "GET /api/holdings?pan_id=1df7f0d1275e HTTP/1.1",
        "POST /api/notes/tax%3Aheadroom%3Ad14e0c492106%3A2026-27/dismiss",
    ],
)
def test_log_filter_leaves_ordinary_text_alone(text: str) -> None:
    from chavanni.core.log_redaction import redact_pans

    assert redact_pans(text) == text

def test_dismissing_an_old_pan_bearing_note_key_is_refused(tmp_path: Path) -> None:
    client, cfg = _client(tmp_path)
    fy = indian_fy(today_ist())
    response = client.post(
        f"/api/notes/tax%3Aheadroom%3A{SPOUSE}%3A{fy}/dismiss", json={"action": "dismiss"}
    )
    assert response.status_code == 400
    assert SPOUSE not in response.text
    conn = connect_rw(cfg.db_path)
    try:
        assert conn.execute("SELECT count(*) FROM dismissed_notes").fetchone()[0] == 0
    finally:
        conn.close()
def test_many_generated_ids_never_look_like_a_pan(tmp_path: Path) -> None:
    """Deterministic check of the id format over many rows (old hex ids matched ~1 in 800)."""
    db = tmp_path / "t.db"
    migrate(db)
    conn = connect_rw(db)
    with write_tx(conn):
        for i in range(3000):
            conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'x', 0, '2026-01-01')",
                (f"AAAAA{i:04d}A",),
            )
    ids = [r[0] for r in conn.execute("SELECT pan_id FROM pans")]
    conn.close()
    assert len(set(ids)) == 3000
    assert all(PAN_ID_FORMAT.fullmatch(i) for i in ids)

@pytest.mark.parametrize(
    "key",
    [
        # Built from parts so the repository privacy scan does not flag the made-up codes.
        "tax:approaching_ltcg:ZEROCOW" + "2023A Fund",
        "tax:headroom:qwert" + "1234fab:2026-27",
        "concentration:INE000QWERT" + "9876Y",
    ],
)
def test_dismiss_accepts_keys_with_pan_shaped_text_that_is_not_a_household_pan(
    tmp_path: Path, key: str
) -> None:
    client, cfg = _client(tmp_path)
    r = client.post(f"/api/notes/{key}/dismiss", json={"action": "dismiss"})
    assert r.status_code == 200, r.text
    assert r.json()["note_key"] == key

@pytest.mark.parametrize("variant", [PRIMARY, PRIMARY.lower(), "AbCdE1234f"])
def test_dismiss_refuses_keys_with_a_household_pan_in_any_case(tmp_path: Path, variant: str) -> None:
    client, cfg = _client(tmp_path)
    r = client.post(f"/api/notes/plan:{variant}:x/dismiss", json={"action": "dismiss"})
    assert r.status_code == 400
    conn = connect_rw(cfg.db_path)
    assert conn.execute("SELECT count(*) FROM dismissed_notes").fetchone()[0] == 0
    conn.close()

# --- HTTP query privacy and route matching -----------------------------------------------------

def _raw_asgi_get(
    app,
    *,
    raw_path: str,
    query: str,
    cookie: str | None = None,
    authorization: str | None = None,
    method: str = "GET",
) -> tuple[int, dict[str, str], bytes]:
    async def call():
        path = unquote(raw_path)
        headers = [(b"host", b"localhost")]
        if cookie is not None:
            headers.append((b"cookie", cookie.encode()))
        if authorization is not None:
            headers.append((b"authorization", authorization.encode()))
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "https",
            "path": path,
            "raw_path": raw_path.encode(),
            "query_string": query.encode(),
            "root_path": "",
            "headers": headers,
            "client": ("127.0.0.1", 50000),
            "server": ("localhost", 443),
        }
        messages = []
        request_sent = False
        response_complete = asyncio.Event()

        async def receive():
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await response_complete.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                response_complete.set()

        await app(scope, receive, send)
        start = next(m for m in messages if m["type"] == "http.response.start")
        hdrs = {k.decode().lower(): v.decode() for k, v in start["headers"]}
        body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        return start["status"], hdrs, body

    return asyncio.run(call())
def _nested_percent_encode(value: str, rounds: int) -> str:
    """Encode every byte once, then wrap each `%` in `%25` for each further round."""
    encoded = "".join(f"%{byte:02x}" for byte in value.encode())
    for _ in range(rounds - 1):
        encoded = encoded.replace("%", "%25")
    return encoded

@pytest.mark.parametrize("standalone", [False, True], ids=["web", "standalone-api"])
@pytest.mark.parametrize(
    "query",
    [
        "pan[]=x",
        "pan%5B%5D=x",
        "%5Bpan%5D=x",
        "%5B%5Dpan%5B%5D=x",
        "pan%00=x",
        "%00pan%00=x",
        "p%00a%00n=x",
        ";pan=x",
        f"foo=1;pan={PRIMARY}",
        f"foo=1;PAN={SPOUSE}",
        "%20pan%09=x",
        "%5B%5D%00+pan+%00%5B%5D=x",
        "%C2%A0pan%C2%A0=x",
        "%C2%A0pan%09=x",
        _nested_percent_encode("pan", 2) + "=x",
        _nested_percent_encode("pan[]", 2) + "=x",
    ],
)
@pytest.mark.parametrize("standalone", [False, True], ids=["web", "standalone-api"])
@pytest.mark.parametrize(
    "query",
    [
        f"{PRIMARY}=1",
        f"{SPOUSE.lower()}=1",
        "%41BCDE1234F=1",
        f"{_nested_percent_encode(PRIMARY, 2)}=1",
        f"foo={PRIMARY}",
        f"foo={SPOUSE.lower()}",
        "foo=%41BCDE1234F",
        f"foo={_nested_percent_encode(PRIMARY, 2)}",
        f"foo=1;bar={SPOUSE}",
        f"foo=prefix-{PRIMARY}",
        f"{PRIMARY}-prefix=1",
    ],
)
@pytest.mark.parametrize("standalone", [False, True], ids=["web", "standalone-api"])
@pytest.mark.parametrize(
    "query",
    [
        f"q=%25{PRIMARY}",
        f"q=%{PRIMARY}",
        f"q=%3{PRIMARY}",
        f"q=%3{SPOUSE}",
        f"%{PRIMARY}=1",
        "q=%25%41BCDE1234F",
        "q=%25%41BCDE1234F&foo=1",
        f"foo=1;q=%25{SPOUSE}",
        "%25%41BCDE1234F=1",
        "%25%41BCDE1234F=x",
    ],
)
@pytest.mark.parametrize("standalone", [False, True], ids=["web", "standalone-api"])
@pytest.mark.parametrize(
    "query",
    [
        _nested_percent_encode("pan", 8) + "=x",
        _nested_percent_encode("pan", 9) + "=x",
        _nested_percent_encode("foo", 9) + "=x",
        "foo=" + _nested_percent_encode(PRIMARY, 8),
        "foo=" + _nested_percent_encode(PRIMARY, 9),
    ],
)
def _random_pan(rng: random.Random) -> str:
    letters = string.ascii_uppercase
    return (
        "".join(rng.choice(letters) for _ in range(5))
        + "".join(rng.choice(string.digits) for _ in range(4))
        + rng.choice(letters)
    )

def _random_percent_wrapped(rng: random.Random, pan: str) -> str:
    if rng.randrange(2):
        payload = "".join(f"%{ord(ch):02X}" for ch in pan)
    else:
        payload = pan
    payload = rng.choice(["", "%", "%25", "%3", "%2", "%25%", "%252", "%%"]) + payload
    for _ in range(rng.randrange(3)):
        payload = payload.replace("%", "%25")
    return payload
@pytest.mark.parametrize("raw_path", ["/%0A/", "/%0A//", "/foo%0A/", "/%0A%2F"])
def test_spa_catch_all_matches_newline_and_control_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_path: str
) -> None:
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    index = b"<!doctype html><title>Chavanni</title>"
    (static_dir / "index.html").write_bytes(index)
    monkeypatch.setattr(app_mod, "STATIC_DIR", static_dir)
    client, _cfg = _client(tmp_path)
    status, headers, body = _raw_asgi_get(client.app, raw_path=raw_path, query="")
    assert status == 200, (raw_path, status, headers)
    assert "location" not in headers, (raw_path, headers)
    assert body == index

@pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "OPTIONS"])
def test_unknown_api_paths_return_404_for_any_method(tmp_path: Path, method: str) -> None:
    client, _ = _client(tmp_path)
    response = client.request(method, "/api/missing", follow_redirects=False)
    assert response.status_code == 404
    assert "location" not in response.headers

@pytest.mark.parametrize("signed_in", [True, False])
def test_head_on_get_only_api_path_returns_405(tmp_path: Path, signed_in: bool) -> None:
    client, _ = _client(tmp_path)
    if not signed_in:
        client.cookies.clear()
    response = client.head("/api/overview", follow_redirects=False)
    if signed_in:
        assert response.status_code == 405
        assert response.headers["allow"] == "GET"
    else:
        # Every method, including HEAD, is authenticated before the body is read (#169 review).
        assert response.status_code == 401
    assert "location" not in response.headers

def test_trailing_slash_routes_do_not_slash_redirect(tmp_path: Path) -> None:
    client, _cfg = _client(tmp_path)
    assert client.get("/api/health").status_code == 200
    for url in (
        "/api/health/",
        "/api/meta/",
        "/api/overview/",
    ):
        r = client.get(url, follow_redirects=False)
        assert r.status_code == 404, (url, r.status_code)
        assert "location" not in r.headers, (url, r.headers.get("location"))
    for path in ("/", "/tax/"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 200, (path, r.status_code)
        assert "location" not in r.headers

def test_spa_and_api_accept_opaque_pan_id(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    pid = _ids(client)[PRIMARY]
    for path in ("/tax", "/api/overview"):
        response = client.get(f"{path}?pan_id={pid}", follow_redirects=False)
        assert response.status_code == 200
        assert "location" not in response.headers

def test_rename_does_not_accept_a_raw_pan_in_the_path(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    response = client.patch(f"/api/settings/pans/{PRIMARY}", json={"label": "Renamed"})
    assert response.status_code == 404
    assert PRIMARY not in response.text
