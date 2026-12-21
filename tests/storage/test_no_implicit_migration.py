"""Issue #77: no implicit schema upgrades, confirmation for explicit upgrades, empty env error."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from chavanni.cli import main as cli_main
from chavanni.core.config import Config
from chavanni.core.db import connect as connect_mod
from chavanni.core.db import migrate as migrate_mod
from chavanni.core.db.connect import SCHEMA_VERSION, connect_ro, run_read_only
from chavanni.core.db.migrate import MigrationError, inspect_database, migrate
from chavanni.core.secrets import list_secret_names
from chavanni.core.settings import list_mcp_tokens


def _version(db_path: Path) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    data = tmp_path / "data"
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(data))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(cfg))
    return data, cfg


class _Stdin:
    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty

    def readline(self, *_args: object) -> str:
        return ""


def _pre_migration_files(data: Path) -> list[Path]:
    d = data / "backups" / "pre-migration"
    return sorted(d.glob("*.db")) if d.exists() else []


def _tree_state(root: Path) -> tuple[object, ...]:
    """Full recursive listing plus mode and SHA-256 of every file; detects missing vs empty."""
    if not root.exists() and not root.is_symlink():
        return ("missing",)
    if root.is_symlink() or not root.is_dir():
        return ("not-dir", root.name)
    entries: list[tuple[object, ...]] = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        st = path.lstat()
        mode = stat.S_IMODE(st.st_mode)
        if path.is_symlink():
            entries.append((rel, "link", mode, path.readlink().as_posix()))
        elif path.is_dir():
            entries.append((rel, "dir", mode))
        elif path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            entries.append((rel, "file", mode, st.st_size, digest))
        else:
            entries.append((rel, "other", mode))
    return ("dir", stat.S_IMODE(root.stat().st_mode), tuple(entries))


def _folder_state(data: Path, cfg: Path) -> tuple[tuple[object, ...], tuple[object, ...]]:
    return _tree_state(data), _tree_state(cfg)


@pytest.mark.parametrize(
    ("command", "args"),
    [
        (["pans"], "pans"),
        (["seed-demo"], "seed-demo"),
        (["secret", "list"], "secret list"),
        (["secret", "set", "cas_password_test"], "secret set"),
        (["auth", "bootstrap"], "auth bootstrap"),
        (["auth", "create-session"], "auth create-session"),
        (["mcp-token", "list"], "mcp-token list"),
        (["mcp-token", "create"], "mcp-token create"),
        (["mcp-token", "revoke", "1"], "mcp-token revoke"),
        (["run", "backup"], "run backup"),
        (["run", "sync-nav"], "run sync-nav"),
    ],
)
def test_non_service_commands_refuse_an_older_database_without_touching_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
    args: str,
    next_migration,
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    next_migration.make_older_db(db)
    before_bytes = db.read_bytes()
    before = _folder_state(data, cfg)

    with pytest.raises(SystemExit) as exc:
        cli_main.main(command)
    assert exc.value.code != 0, args
    err = capsys.readouterr().err
    assert "chavanni migrate" in err, (args, err)
    assert _folder_state(data, cfg) == before, args
    assert db.read_bytes() == before_bytes, args
    assert _version(db) == SCHEMA_VERSION, args
    assert _pre_migration_files(data) == [], args
    assert not (data / "locks" / "database.lock").exists(), args


@pytest.mark.parametrize("extra", [[], ["--commit"]])
def test_import_refuses_an_older_database_without_touching_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    next_migration,
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    next_migration.make_older_db(db)
    before_bytes = db.read_bytes()
    before = _folder_state(data, cfg)
    statement = tmp_path / "statement.csv"
    statement.write_bytes(
        b"symbol,isin,trade_date,exchange,trade_type,quantity,price,trade_id\n"
        b"TCS,INE467B01029,2026-10-05,NSE,buy,5,4100.00,Z99\n"
    )

    with pytest.raises(SystemExit) as exc:
        cli_main.main(["import", str(statement), *extra])
    assert exc.value.code != 0
    assert "chavanni migrate" in capsys.readouterr().err
    assert _folder_state(data, cfg) == before
    assert db.read_bytes() == before_bytes
    assert _version(db) == SCHEMA_VERSION
    assert _pre_migration_files(data) == []
    assert not (data / "locks" / "database.lock").exists()


@pytest.mark.parametrize("var", ["CHAVANNI_DATA_DIR", "CHAVANNI_CONFIG_DIR"])
@pytest.mark.parametrize("value", ["", "   \t\n"])
def test_empty_dir_environment_variable_is_an_error_not_a_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    var: str,
    value: str,
) -> None:
    # Even if the fallback were used by a bug, it can only point at this temporary home.
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv(var, value)

    with pytest.raises(Exception, match=var):
        Config.load()

    with pytest.raises(SystemExit) as exc:
        cli_main.main(["migrate"])
    assert exc.value.code != 0
    err = capsys.readouterr().err
    assert var in err and "empty" in err.lower()
    assert not (home / ".local" / "share" / "chavanni").exists()
    assert not (home / ".config" / "chavanni").exists()


def test_migrate_non_tty_without_yes_refuses_and_leaves_database_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], next_migration
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    next_migration.make_older_db(db)
    before_bytes = db.read_bytes()
    before = _folder_state(data, cfg)
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=False))

    with pytest.raises(SystemExit) as exc:
        cli_main.main(["migrate"])
    assert exc.value.code != 0
    captured = capsys.readouterr()
    assert "--yes" in captured.err
    assert "Refusing to upgrade" in captured.err
    assert "Nothing was changed" in captured.err
    # Do not announce an upgrade or backup path when the command is going to refuse.
    assert "upgrading" not in captured.out.lower()
    assert "backup" not in captured.out.lower()
    assert _folder_state(data, cfg) == before
    assert db.read_bytes() == before_bytes
    assert _version(db) == SCHEMA_VERSION
    assert _pre_migration_files(data) == []


def test_migrate_interactive_prompts_shows_versions_and_backup_and_can_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], next_migration
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    next_migration.make_older_db(db)
    before_bytes = db.read_bytes()
    before = _folder_state(data, cfg)
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=True))
    answers = iter(["n"])
    prompts: list[str] = []

    def fake_input(prompt: str = "") -> str:
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr("builtins.input", fake_input)

    with pytest.raises(SystemExit) as exc:
        cli_main.main(["migrate"])
    assert exc.value.code != 0
    assert prompts, "migrate did not ask for confirmation on a TTY"
    combined = capsys.readouterr()
    text = combined.out + combined.err
    assert f"schema version {SCHEMA_VERSION}" in text
    assert f"schema version {next_migration.target_version}" in text
    assert "pre-migration backup" in text.lower()
    old_to_new = f"chavanni-v{SCHEMA_VERSION}-to-v{next_migration.target_version}-"
    assert not re.search(re.escape(old_to_new) + r"[^\s]+\.db", text)
    assert _folder_state(data, cfg) == before
    assert db.read_bytes() == before_bytes
    assert _version(db) == SCHEMA_VERSION
    assert _pre_migration_files(data) == []


def test_migrate_interactive_yes_upgrades_and_prints_backup_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], next_migration
) -> None:
    data, _cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    next_migration.make_older_db(db)
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=True))
    prompts: list[str] = []

    def fake_input(prompt: str = "") -> str:
        prompts.append(prompt)
        return "y"

    monkeypatch.setattr("builtins.input", fake_input)

    cli_main.main(["migrate"])
    assert prompts
    out = capsys.readouterr().out
    assert f"schema version {SCHEMA_VERSION}" in out
    assert f"schema version {next_migration.target_version}" in out
    old_to_new = f"chavanni-v{SCHEMA_VERSION}-to-v{next_migration.target_version}-"
    match = re.search(r"(/\S*" + re.escape(old_to_new) + r"[^\s]+\.db)", out)
    assert match, out
    backup = Path(match.group(1))
    assert backup.is_file()
    assert _version(db) == next_migration.target_version
    assert _version(backup) == SCHEMA_VERSION


def test_migrate_yes_skips_prompt_when_not_a_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], next_migration
) -> None:
    data, _cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    next_migration.make_older_db(db)
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=False))

    def fail_input(_prompt: str = "") -> str:
        raise AssertionError("--yes must not prompt")

    monkeypatch.setattr("builtins.input", fail_input)
    cli_main.main(["migrate", "--yes"])
    out = capsys.readouterr().out
    old_to_new = f"chavanni-v{SCHEMA_VERSION}-to-v{next_migration.target_version}-"
    assert re.search(re.escape(old_to_new) + r"[^\s]+\.db", out)
    assert _version(db) == next_migration.target_version
    assert len(_pre_migration_files(data)) == 1
    assert _version(_pre_migration_files(data)[0]) == SCHEMA_VERSION


def test_migrate_fresh_empty_folder_needs_no_prompt_or_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, _cfg = _env(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=False))

    def fail_input(_prompt: str = "") -> str:
        raise AssertionError("a fresh database must not prompt")

    monkeypatch.setattr("builtins.input", fail_input)
    cli_main.main(["migrate"])
    assert _version(data / "chavanni.db") == SCHEMA_VERSION
    assert _pre_migration_files(data) == []


def test_seed_demo_creates_a_brand_new_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data, _cfg = _env(tmp_path, monkeypatch)
    cli_main.main(["seed-demo"])
    db = data / "chavanni.db"
    assert _version(db) == SCHEMA_VERSION
    assert _pre_migration_files(data) == []
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] > 0
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("command", "patch_target"),
    [
        (["web"], "uvicorn.run"),
        (["mcp", "--http"], "run_mcp_http"),
        (["mcp"], "run_mcp_stdio"),
    ],
)
def test_services_still_upgrade_on_start_without_a_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
    patch_target: str,
    next_migration,
) -> None:
    data, _cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    next_migration.make_older_db(db)
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=False))

    def fail_input(_prompt: str = "") -> str:
        raise AssertionError("services must not prompt")

    monkeypatch.setattr("builtins.input", fail_input)
    if patch_target == "uvicorn.run":
        monkeypatch.setattr(cli_main.uvicorn, "run", lambda *a, **k: None)
    else:
        monkeypatch.setattr(cli_main, patch_target, lambda *a, **k: None)

    cli_main.main(command)
    assert _version(db) == next_migration.target_version
    backups = _pre_migration_files(data)
    assert len(backups) == 1
    assert _version(backups[0]) == SCHEMA_VERSION


def test_pans_on_a_current_database_leaves_no_lock_or_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    migrate(db)
    assert sorted(p.name for p in data.iterdir()) == ["chavanni.db"]
    before_db = db.read_bytes()
    before_cfg = _tree_state(cfg)

    cli_main.main(["pans"])
    assert "No PANs yet" in capsys.readouterr().out
    names = {p.name for p in data.iterdir()}
    assert names - {"chavanni.db", "chavanni.db-wal", "chavanni.db-shm"} == set()
    assert not (data / "locks").exists()
    assert db.read_bytes() == before_db
    assert _tree_state(cfg) == before_cfg


@pytest.mark.parametrize(
    ("command", "tty"),
    [
        (["pans"], False),
        (["secret", "list"], False),
        (["mcp-token", "list"], False),
        (["migrate"], False),
    ],
)
def test_refused_commands_work_cleanly_in_a_read_only_data_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
    tty: bool,
    next_migration,
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    next_migration.make_older_db(db)
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=tty))
    data.chmod(0o500)
    try:
        before = _folder_state(data, cfg)
        with pytest.raises(SystemExit) as exc:
            cli_main.main(command)
        assert exc.value.code != 0
        captured = capsys.readouterr()
        text = captured.out + captured.err
        assert "Traceback" not in text
        assert "chavanni migrate" in text
        assert "readonly" not in text.lower()
        assert _folder_state(data, cfg) == before
    finally:
        data.chmod(0o700)


@pytest.mark.parametrize("kind", ["newer", "corrupt"])
def test_migrate_refuses_newer_or_corrupt_database_without_creating_a_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    if kind == "newer":
        migrate(db)
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
            conn.commit()
        finally:
            conn.close()
    else:
        data.mkdir(parents=True)
        db.write_bytes(b"this is not a sqlite database\n")
    before = _folder_state(data, cfg)
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=False))

    with pytest.raises(SystemExit) as exc:
        cli_main.main(["migrate"])
    assert exc.value.code != 0
    captured = capsys.readouterr()
    assert "Error:" in captured.err
    assert "Traceback" not in captured.out + captured.err
    assert _folder_state(data, cfg) == before
    assert not (data / "locks" / "database.lock").exists()


def test_migrate_ctrl_c_at_prompt_cancels_cleanly_without_changing_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], next_migration
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    next_migration.make_older_db(db)
    before_bytes = db.read_bytes()
    before = _folder_state(data, cfg)
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=True))

    def interrupt(_prompt: str = "") -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupt)

    with pytest.raises(SystemExit) as exc:
        cli_main.main(["migrate"])
    assert exc.value.code != 0
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert "Traceback" not in text
    assert "cancel" in captured.err.lower()
    assert "Nothing was changed" in captured.err
    assert _folder_state(data, cfg) == before
    assert db.read_bytes() == before_bytes
    assert _version(db) == SCHEMA_VERSION


def test_migrate_prints_the_pre_migration_backup_path_actually_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], next_migration
) -> None:
    data, _cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    next_migration.make_older_db(db)
    next_migration.write_migration(
        "CREATE TABLE half_applied (id INTEGER PRIMARY KEY);\n"
        "INSERT INTO no_such_table (x) VALUES (1);\n"
    )
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=False))

    with pytest.raises(SystemExit) as exc:
        cli_main.main(["migrate", "--yes"])
    assert exc.value.code != 0
    failed = capsys.readouterr()
    old_to_new = f"chavanni-v{SCHEMA_VERSION}-to-v{next_migration.target_version}-"
    match = re.search(r"(/\S*" + re.escape(old_to_new) + r"[^\s]+\.db)", failed.out + failed.err)
    assert match, failed.out + failed.err
    first_backup = Path(match.group(1))
    assert first_backup.is_file()
    assert _version(db) == SCHEMA_VERSION

    next_migration.write_migration("CREATE TABLE half_applied (id INTEGER PRIMARY KEY);\n")
    cli_main.main(["migrate", "--yes"])
    out = capsys.readouterr().out
    assert _version(db) == next_migration.target_version
    assert len(_pre_migration_files(data)) == 1
    assert str(first_backup) in out
    shown = [Path(m.group(1)) for m in re.finditer(r"(/\S*" + re.escape(old_to_new) + r"[^\s]+\.db)", out)]
    assert shown and all(path.is_file() for path in shown)


def test_restore_is_not_blocked_while_migrate_waits_at_the_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, next_migration
) -> None:
    data, _cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    next_migration.make_older_db(db)
    backup = tmp_path / "backup.db"
    backup.write_bytes(db.read_bytes())
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=True))
    prompt_entered = threading.Event()
    release = threading.Event()

    def fake_input(_prompt: str = "") -> str:
        prompt_entered.set()
        assert release.wait(timeout=10), "test never released the migrate prompt"
        return "n"

    monkeypatch.setattr("builtins.input", fake_input)
    migrate_exc: list[BaseException] = []

    def run_migrate() -> None:
        try:
            cli_main.main(["migrate"])
        except BaseException as exc:
            migrate_exc.append(exc)

    thread = threading.Thread(target=run_migrate)
    thread.start()
    try:
        assert prompt_entered.wait(timeout=10), "migrate never reached its prompt"
        # Must not raise DatabaseInUseError/SystemExit while the prompt is still open.
        cli_main.main(["restore", str(backup)])
    finally:
        release.set()
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert _version(db) == next_migration.target_version
    assert len(migrate_exc) == 1
    assert isinstance(migrate_exc[0], SystemExit)
    assert migrate_exc[0].code != 0


def test_migrate_after_concurrent_upgrade_while_prompt_waits_reports_already_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], next_migration
) -> None:
    data, _cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    next_migration.make_older_db(db)
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=True))
    prompt_entered = threading.Event()
    release = threading.Event()

    def fake_input(_prompt: str = "") -> str:
        prompt_entered.set()
        assert release.wait(timeout=10), "test never released the migrate prompt"
        return "y"

    monkeypatch.setattr("builtins.input", fake_input)
    migrate_exc: list[BaseException] = []

    def run_migrate() -> None:
        try:
            cli_main.main(["migrate"])
        except BaseException as exc:
            migrate_exc.append(exc)

    thread = threading.Thread(target=run_migrate)
    thread.start()
    try:
        assert prompt_entered.wait(timeout=10), "migrate never reached its prompt"
        cli_main.main(["migrate", "--yes"])
    finally:
        release.set()
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert migrate_exc == []
    out = capsys.readouterr().out
    assert _version(db) == next_migration.target_version
    assert len(_pre_migration_files(data)) == 1
    assert f"already at schema version {next_migration.target_version}" in out


@pytest.mark.parametrize("command", [["secret", "list"], ["mcp-token", "list"]])
@pytest.mark.parametrize("folder", ["missing", "empty"])
def test_read_only_listing_commands_do_not_create_a_missing_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
    folder: str,
) -> None:
    data = tmp_path / "data"
    cfg = tmp_path / "cfg"
    if folder == "empty":
        data.mkdir()
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(data))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(cfg))
    before = _folder_state(data, cfg)

    with pytest.raises(SystemExit) as exc:
        cli_main.main(command)
    assert exc.value.code != 0
    captured = capsys.readouterr()
    assert "No database yet" in captured.err
    assert "chavanni migrate" in captured.err
    assert _folder_state(data, cfg) == before


def test_inspect_database_reads_a_nonempty_wal_without_immutable(
    tmp_path: Path, next_migration
) -> None:
    db = tmp_path / "data" / "chavanni.db"
    next_migration.make_older_db(db)
    holder = sqlite3.connect(str(db), isolation_level=None)
    try:
        holder.execute("PRAGMA wal_autocheckpoint = 0")
        holder.execute(f"PRAGMA user_version = {next_migration.target_version}")
        wal = db.with_name(db.name + "-wal")
        assert wal.is_file() and wal.stat().st_size > 0
        state = inspect_database(db)
        assert state.exists and not state.is_new and state.version == next_migration.target_version
    finally:
        holder.close()


# --- Round-2 data-safety fixes: sidecar/lock-aware reads, listings, hot journals -----------------

_PAN = "ABCDE1234F"


def _seed_current_database(db: Path) -> None:
    migrate(db)
    conn = sqlite3.connect(str(db), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) "
            "VALUES (?, 'Read safety', 1, '2026-01-01T00:00:00+00:00')",
            (_PAN,),
        )
        conn.execute(
            "INSERT INTO secrets (name, nonce, ciphertext, updated_at) VALUES (?, ?, ?, ?)",
            ("initial", b"n", b"c", "2026-01-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO mcp_tokens (label, token_prefix, token_hash, created_at) "
            "VALUES ('test', 'chv_test', 'hash-initial', '2026-01-01T00:00:00+00:00')"
        )
    finally:
        conn.close()


def _insert_secret(conn: sqlite3.Connection, name: str, payload: bytes = b"c") -> None:
    conn.execute(
        "INSERT OR REPLACE INTO secrets (name, nonce, ciphertext, updated_at) VALUES (?, ?, ?, ?)",
        (name, b"n", payload, "2026-01-01T00:00:00+00:00"),
    )


def test_header_only_inspection_reads_a_current_database_without_sqlite_or_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "data" / "chavanni.db"
    migrate(db)
    assert sorted(p.name for p in db.parent.iterdir()) == ["chavanni.db"]
    before = _tree_state(db.parent)

    def forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("inspect_database opened SQLite instead of reading the header")

    monkeypatch.setattr(migrate_mod.sqlite3, "connect", forbidden)
    state = inspect_database(db)
    assert state.exists and not state.is_new and state.version == SCHEMA_VERSION
    assert _tree_state(db.parent) == before


def _record_read_uris(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record SQLite file: URIs opened by the connection helpers (without touching real files)."""
    import chavanni.core.db.connect as connect_mod

    real_connect = connect_mod.sqlite3.connect
    uris: list[str] = []

    def spy(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        if isinstance(database, str) and database.startswith("file:"):
            uris.append(database)
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(connect_mod.sqlite3, "connect", spy)
    return uris


def test_run_read_only_always_tries_plain_mode_on_a_writable_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, _cfg_dir = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    assert sorted(p.name for p in data.iterdir()) == ["chavanni.db"]
    cfg = Config.load()
    from chavanni.core.db.restore import database_access_lock

    uris = _record_read_uris(monkeypatch)
    assert run_read_only(db, list_secret_names)
    assert uris and "immutable=1" not in uris[-1] and "mode=ro" in uris[-1]

    # A held CLI shared lock no longer makes a listing probe it exclusively or skip plain mode.
    with database_access_lock(cfg):
        assert run_read_only(db, list_secret_names)
        assert "immutable=1" not in uris[-1]


def test_run_read_only_never_uses_immutable_on_a_writable_folder_with_live_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, _cfg_dir = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    uris = _record_read_uris(monkeypatch)
    writer = sqlite3.connect(str(db), isolation_level=None)
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        _insert_secret(writer, "wal-live")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert (data / "chavanni.db-wal").is_file()
        assert run_read_only(db, list_secret_names)
        assert "wal-live" in run_read_only(db, list_secret_names)
        assert uris and all("immutable=1" not in uri for uri in uris)
    finally:
        writer.close()


def test_deterministic_wal_checkpoint_truncate_stale_read_repro_is_gone(tmp_path: Path) -> None:
    db = tmp_path / "data" / "chavanni.db"
    _seed_current_database(db)
    writer = sqlite3.connect(str(db), isolation_level=None)
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        _insert_secret(writer, "before")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert (db.parent / "chavanni.db-shm").is_file()
        # Same connection opened under the old immutable=1 path would miss the later commit.
        reader = connect_ro(db)
        try:
            _insert_secret(writer, "after_checkpoint")
            assert "after_checkpoint" in [r[0] for r in reader.execute("SELECT name FROM secrets")]
        finally:
            reader.close()
    finally:
        writer.close()


def test_concurrent_wal_writers_do_not_break_listings_or_inspection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _data, _cfg = _env(tmp_path, monkeypatch)
    db = _data / "chavanni.db"
    _seed_current_database(db)
    stop = threading.Event()
    started = threading.Event()
    committed: list[str] = []
    lock = threading.Lock()
    errors: list[BaseException] = []

    def is_locked(exc: sqlite3.Error) -> bool:
        return "locked" in str(exc).lower() or "busy" in str(exc).lower()

    def per_request_writer() -> None:
        i = 0
        try:
            while not stop.is_set():
                name = f"seen-{i:05d}"
                conn = sqlite3.connect(str(db), isolation_level=None, timeout=5)
                try:
                    conn.execute("PRAGMA busy_timeout = 5000")
                    _insert_secret(conn, name)
                    _insert_secret(conn, "churn", b"x" * 400)
                    conn.execute("UPDATE pans SET label = ? WHERE pan = ?", (f"Run {i}", _PAN))
                except sqlite3.Error as exc:
                    if not is_locked(exc):
                        raise
                else:
                    with lock:
                        committed.append(name)
                finally:
                    conn.close()
                started.set()
                i += 1
        except BaseException as exc:  # noqa: BLE001 - surfaced below by the test assertion
            errors.append(exc)
            started.set()

    def checkpoint_writer() -> None:
        j = 0
        conn = sqlite3.connect(str(db), isolation_level=None, timeout=5)
        try:
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA wal_autocheckpoint = 0")
            while not stop.is_set():
                name = f"chk-{j % 25:02d}"
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    for k in range(15):
                        _insert_secret(conn, f"chk-{k:02d}", bytes([j % 256]) * 500)
                    _insert_secret(conn, name)
                    conn.execute("COMMIT")
                    with lock:
                        committed.append(name)
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error as exc:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    if not is_locked(exc):
                        raise
                started.set()
                j += 1
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
            started.set()
        finally:
            conn.close()

    writers = [threading.Thread(target=per_request_writer), threading.Thread(target=checkpoint_writer)]
    for thread in writers:
        thread.start()
    try:
        assert started.wait(timeout=5)
        for i in range(80):
            with lock:
                must_see = committed[-1] if committed else None
            state = inspect_database(db)
            assert state.exists and not state.is_new and state.version == SCHEMA_VERSION
            names = run_read_only(db, list_secret_names)
            assert must_see is None or must_see in names
            assert run_read_only(db, list_mcp_tokens)
            assert run_read_only(
                db, lambda conn: conn.execute("SELECT pan FROM pans").fetchall()
            )
            if i % 10 == 0:
                for command in (["pans"], ["secret", "list"], ["mcp-token", "list"]):
                    cli_main.main(command)
                capsys.readouterr()
    finally:
        stop.set()
        for thread in writers:
            thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in writers)
    assert errors == []


def test_concurrent_delete_mode_writer_does_not_break_listings_or_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, _cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    # Switch the live database to rollback-journal (DELETE) mode.
    conn = sqlite3.connect(str(db), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
    finally:
        conn.close()

    stop = threading.Event()
    started = threading.Event()
    committed: list[str] = []
    lock = threading.Lock()
    errors: list[BaseException] = []

    def delete_writer() -> None:
        i = 0
        try:
            while not stop.is_set():
                name = f"delete-{i:05d}"
                conn = sqlite3.connect(str(db), isolation_level=None, timeout=5)
                try:
                    conn.execute("PRAGMA busy_timeout = 5000")
                    conn.execute("BEGIN IMMEDIATE")
                    for k in range(8):
                        _insert_secret(conn, f"del-tmp-{k}", b"y" * 300)
                    _insert_secret(conn, name)
                    conn.execute("UPDATE pans SET label = ? WHERE pan = ?", (f"Delete {i}", _PAN))
                    conn.execute("COMMIT")
                    with lock:
                        committed.append(name)
                except sqlite3.Error as exc:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                        raise
                finally:
                    conn.close()
                started.set()
                i += 1
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
            started.set()

    thread = threading.Thread(target=delete_writer)
    thread.start()
    try:
        assert started.wait(timeout=5)
        for _ in range(50):
            with lock:
                must_see = committed[-1] if committed else None
            state = inspect_database(db)
            assert state.exists and not state.is_new and state.version == SCHEMA_VERSION
            names = run_read_only(db, list_secret_names)
            assert must_see is None or must_see in names
            assert run_read_only(db, list_mcp_tokens)
    finally:
        stop.set()
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert errors == []


def _leave_hot_journal(db: Path) -> Path:
    """Kill a writer in the middle of a rollback-journal transaction; returns its journal."""
    conn = sqlite3.connect(str(db), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
    finally:
        conn.close()
    script = f"""
import os, sqlite3
conn = sqlite3.connect({str(db)!r}, isolation_level=None)
conn.execute("PRAGMA cache_size = 1")
conn.execute("BEGIN IMMEDIATE")
for i in range(400):
    conn.execute(
        "INSERT INTO secrets (name, nonce, ciphertext, updated_at) VALUES (?, ?, ?, ?)",
        (f"torn-{{i}}", b"n", b"c", "2026-01-01T00:00:00+00:00"),
    )
os.kill(os.getpid(), 9)
"""
    assert subprocess.run([sys.executable, "-c", script], check=False, timeout=30).returncode != 0
    journal = db.with_name(db.name + "-journal")
    assert journal.is_file()
    return journal


def test_a_journal_that_goes_away_is_waited_for_not_called_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another process's commit has a journal for a moment; that database needs no recovery (#113)."""
    data, _cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    journal = _leave_hot_journal(db)
    waits: list[float] = []

    def other_process_finishes(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 2:
            conn = sqlite3.connect(str(db))
            try:
                conn.execute("SELECT count(*) FROM secrets").fetchone()
            finally:
                conn.close()
            assert not journal.exists()

    monkeypatch.setattr(time, "sleep", other_process_finishes)
    state = inspect_database(db)
    assert state.version == SCHEMA_VERSION and not state.is_new
    assert len(waits) == 2


def test_a_journal_gone_before_it_is_looked_for_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, _cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    real = connect_mod._execute_read
    calls: list[int] = []

    def fails_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            exc = sqlite3.OperationalError("attempt to write a readonly database")
            exc.sqlite_errorcode = sqlite3.SQLITE_READONLY_ROLLBACK
            raise exc
        return real(*args, **kwargs)

    monkeypatch.setattr(connect_mod, "_execute_read", fails_once)
    assert run_read_only(db, list_mcp_tokens) is not None
    assert len(calls) == 2


def test_a_journal_that_stays_is_refused_within_a_second_or_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    _leave_hot_journal(db)
    before = _folder_state(data, cfg)
    waits: list[float] = []
    monkeypatch.setattr(time, "sleep", waits.append)
    with pytest.raises(MigrationError, match="needs recovery.*Nothing was changed"):
        inspect_database(db)
    assert 0 < sum(waits) <= 1
    assert _folder_state(data, cfg) == before


def test_hot_rollback_journal_is_refused_by_inspection_and_recovered_by_migrate_yes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    next_migration,
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    next_migration.make_older_db(db)
    journal = _leave_hot_journal(db)
    before_refusal = _folder_state(data, cfg)

    with pytest.raises(Exception) as exc:
        inspect_database(db)
    text = str(exc.value)
    assert "needs recovery" in text.lower()
    assert "chavanni migrate" in text

    # A read-only listing refuses clearly without reading torn pages or changing anything.
    with pytest.raises(SystemExit) as exit_exc:
        cli_main.main(["pans"])
    assert exit_exc.value.code != 0
    captured = capsys.readouterr()
    assert "needs recovery" in captured.err.lower()
    assert "Traceback" not in captured.out + captured.err
    assert _folder_state(data, cfg) == before_refusal

    cli_main.main(["migrate", "--yes"])
    capsys.readouterr()
    assert not journal.exists()
    check = sqlite3.connect(str(db))
    try:
        assert check.execute("PRAGMA user_version").fetchone()[0] == next_migration.target_version
        assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        # The killed transaction was rolled back, not applied partially.
        assert check.execute("SELECT count(*) FROM secrets").fetchone()[0] == 0
    finally:
        check.close()


@pytest.mark.parametrize("command", [["pans"], ["secret", "list"], ["mcp-token", "list"]])
def test_current_database_listings_create_no_lock_or_folders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    assert sorted(p.name for p in data.iterdir()) == ["chavanni.db"]
    before_db = db.read_bytes()
    before_cfg = _tree_state(cfg)

    cli_main.main(command)
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out + captured.err
    # Plain ?mode=ro may create SQLite sidecars beside a current WAL database on a writable
    # folder (as any Chavanni service does), but never locks/, backups/, imports/ or config files.
    names = {p.name for p in data.iterdir()}
    assert names - {"chavanni.db", "chavanni.db-wal", "chavanni.db-shm"} == set()
    assert not (data / "locks").exists()
    assert not (data / "backups").exists()
    assert not (data / "imports").exists()
    assert db.read_bytes() == before_db
    assert _tree_state(cfg) == before_cfg


@pytest.mark.parametrize("command", [["pans"], ["secret", "list"], ["mcp-token", "list"]])
def test_current_database_listings_work_in_a_0500_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    data.chmod(0o500)
    try:
        before = _folder_state(data, cfg)
        cli_main.main(command)
        captured = capsys.readouterr()
        assert "Traceback" not in captured.out + captured.err
        assert _folder_state(data, cfg) == before
        assert not (data / "locks").exists()
    finally:
        data.chmod(0o700)


@pytest.mark.parametrize("command", [["pans"], ["secret", "list"], ["mcp-token", "list"]])
def test_zero_byte_database_listings_report_no_database_yet_without_creating_a_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    data.mkdir()
    db = data / "chavanni.db"
    db.write_bytes(b"")
    before = _folder_state(data, cfg)

    with pytest.raises(SystemExit) as exc:
        cli_main.main(command)
    assert exc.value.code != 0
    captured = capsys.readouterr()
    assert "No database yet" in captured.err
    assert "chavanni migrate" in captured.err
    assert "Traceback" not in captured.out + captured.err
    assert _folder_state(data, cfg) == before
    assert not (data / "locks").exists()


# --- Round-3 fixes ---------------------------------------------------------------------------

_SQLITE_MAGIC = b"SQLite format 3\x00"


def _hot_journal_database(data: Path) -> Path:
    """Create a current-schema DELETE-mode database with a spilled, uncommitted hot journal."""
    db = data / "chavanni.db"
    _seed_current_database(db)
    conn = sqlite3.connect(str(db), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
    finally:
        conn.close()
    child_script = f"""
import os, sqlite3
conn = sqlite3.connect({str(db)!r}, isolation_level=None)
conn.execute("PRAGMA cache_size = 1")
conn.execute("BEGIN IMMEDIATE")
for i in range(400):
    conn.execute(
        "INSERT INTO secrets (name, nonce, ciphertext, updated_at) VALUES (?, ?, ?, ?)",
        (f"torn-{{i}}", b"n", b"c" * 400, "2026-01-01T00:00:00+00:00"),
    )
os.kill(os.getpid(), 9)
"""
    child = subprocess.run([sys.executable, "-c", child_script], check=False, timeout=30)
    assert child.returncode != 0
    assert (data / "chavanni.db-journal").is_file()
    return db


def test_concurrent_shared_locks_never_cause_spurious_database_in_use_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, _cfg_dir = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    # DELETE mode keeps plain reads from creating sidecars, so every old-style read loop would
    # have probed locks/database.lock on each iteration (the source of the spurious LOCK_EX).
    conn = sqlite3.connect(str(db), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
    finally:
        conn.close()
    cfg = Config.load()
    from chavanni.core.db.restore import database_access_lock

    with database_access_lock(cfg):
        pass
    deadline = time.monotonic() + 1.5
    errors: list[BaseException] = []
    counts = {"locks": 0, "reads": 0}
    counts_lock = threading.Lock()

    def lock_worker() -> None:
        local = 0
        try:
            while time.monotonic() < deadline:
                with database_access_lock(cfg):
                    local += 1
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)
        finally:
            with counts_lock:
                counts["locks"] += local

    def read_worker() -> None:
        local = 0
        try:
            while time.monotonic() < deadline:
                assert run_read_only(db, list_secret_names)
                assert run_read_only(db, list_mcp_tokens)
                run_read_only(db, lambda c: c.execute("SELECT count(*) FROM pans").fetchone()[0])
                local += 1
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            with counts_lock:
                counts["reads"] += local

    threads = [
        threading.Thread(target=lock_worker),
        threading.Thread(target=lock_worker),
        threading.Thread(target=read_worker),
        threading.Thread(target=read_worker),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert counts["locks"] > 100, counts
    assert counts["reads"] > 100, counts


def test_same_mtime_same_size_overwrite_during_listing_does_not_tear_or_go_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, _cfg_dir = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    conn = sqlite3.connect(str(db), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        for i in range(400):
            conn.execute(
                "INSERT INTO secrets (name, nonce, ciphertext, updated_at) VALUES (?, ?, ?, ?)",
                (f"genA-{i:04d}", b"n", b"c" * 200, "2026-01-01T00:00:00+00:00"),
            )
    finally:
        conn.close()
    if (data / "chavanni.db-wal").exists() or (data / "chavanni.db-shm").exists():
        # A clean reconnect checkpoints and removes sidecars, like a closed Chavanni service.
        check = sqlite3.connect(str(db), isolation_level=None)
        try:
            check.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            check.close()
    before = db.stat()
    assert sorted(p.name for p in data.iterdir()) == ["chavanni.db"]

    uris = _record_read_uris(monkeypatch)
    real_connect = sqlite3.connect

    def listing_while_overwritten(reader: sqlite3.Connection) -> list[str]:
        cursor = reader.execute("SELECT name FROM secrets ORDER BY name")
        first = cursor.fetchone()
        writer = real_connect(str(db), isolation_level=None, timeout=5)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                "UPDATE secrets SET name = 'genB-' || substr(name, 6) "
                "WHERE name LIKE 'genA-%'"
            )
            writer.execute("COMMIT")
        finally:
            writer.close()
        rest = cursor.fetchall()
        names = ([first[0]] if first is not None else []) + [r[0] for r in rest]
        # Simulate coarse mtime: same size, inode and mtime as before the overwrite.
        os.utime(db, ns=(before.st_atime_ns, before.st_mtime_ns))
        return names

    names = run_read_only(db, listing_while_overwritten)
    after = db.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )
    generations = {name.split("-", 1)[0] for name in names if name != "initial"}
    assert generations == {"genA"}, generations
    assert len(names) == 401
    # Plain ?mode=ro was the only connection mode used: never immutable=1 on a writable folder.
    assert uris and all("immutable=1" not in uri for uri in uris)

    fresh = real_connect(str(db))
    try:
        committed = [r[0] for r in fresh.execute("SELECT name FROM secrets ORDER BY name")]
        assert fresh.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        fresh.close()
    assert {n.split("-", 1)[0] for n in committed if n != "initial"} == {"genB"}


@pytest.mark.parametrize("command", [["pans"], ["secret", "list"], ["mcp-token", "list"]])
def test_readonly_folder_listing_falls_back_to_immutable_only_after_plain_mode_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    assert sorted(p.name for p in data.iterdir()) == ["chavanni.db"]
    uris = _record_read_uris(monkeypatch)
    data.chmod(0o500)
    try:
        before = _folder_state(data, cfg)
        cli_main.main(command)
        captured = capsys.readouterr()
        assert "Traceback" not in captured.out + captured.err
        assert _folder_state(data, cfg) == before
        assert not (data / "locks").exists()
    finally:
        data.chmod(0o700)
    assert len(uris) >= 2, uris
    assert "mode=ro" in uris[0] and "immutable=1" not in uris[0]
    assert "mode=ro&immutable=1" in uris[1]


@pytest.mark.parametrize(
    "sidecars",
    [
        ("chavanni.db-wal",),
        ("chavanni.db-wal", "chavanni.db-shm"),
        ("chavanni.db-journal",),
    ],
)
@pytest.mark.parametrize("command", [["pans"], ["secret", "list"], ["mcp-token", "list"]])
def test_readonly_folder_with_sidecars_refuses_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
    sidecars: tuple[str, ...],
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    files = [db]
    for name in sidecars:
        sidecar = data / name
        sidecar.write_bytes(b"")
        files.append(sidecar)
    for path in files:
        path.chmod(0o600)
    data.chmod(0o500)
    try:
        before = _folder_state(data, cfg)
        with pytest.raises(SystemExit) as exc:
            cli_main.main(command)
        assert exc.value.code != 0
        captured = capsys.readouterr()
        assert "Traceback" not in captured.out + captured.err
        assert "read-only" in captured.err.lower()
        assert "sidecar" in captured.err.lower()
        # The read-only-folder explanation is passed through, not wrapped in "migrate first" advice.
        assert captured.err.count("Nothing was changed.") == 1
        assert "Make the folder writable" in captured.err
        assert "chavanni migrate" in captured.err
        assert "Could not open database" not in captured.err
        assert "Run `chavanni migrate` first" not in captured.err
        assert "Could not read PANs" not in captured.err
        assert _folder_state(data, cfg) == before
        assert not (data / "locks").exists()
    finally:
        data.chmod(0o700)


@pytest.mark.parametrize("command", [["pans"], ["secret", "list"], ["mcp-token", "list"]])
def test_readonly_folder_with_unreadable_locks_dir_still_lists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    locks = data / "locks"
    locks.mkdir()
    lock_file = locks / "database.lock"
    lock_file.write_bytes(b"")
    lock_file.chmod(0o600)
    locks.chmod(0o000)
    data.chmod(0o500)
    try:
        before_db = db.read_bytes()
        cli_main.main(command)
        captured = capsys.readouterr()
        assert "Traceback" not in captured.out + captured.err
        assert db.read_bytes() == before_db
        assert sorted(p.name for p in data.iterdir()) == ["chavanni.db", "locks"]
    finally:
        data.chmod(0o700)
        locks.chmod(0o700)
    assert lock_file.exists()
    assert _tree_state(cfg) == ("missing",)


def test_hot_journal_interactive_migrate_recovers_only_after_confirmation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = _hot_journal_database(data)
    journal = data / "chavanni.db-journal"
    before = _folder_state(data, cfg)
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=True))
    prompts: list[str] = []

    def cancel(prompt: str = "") -> str:
        prompts.append(prompt)
        # Before confirmation nothing was written and no lock folder was created.
        assert journal.is_file()
        assert _folder_state(data, cfg) == before
        return "n"

    monkeypatch.setattr("builtins.input", cancel)
    with pytest.raises(SystemExit) as exc:
        cli_main.main(["migrate"])
    assert exc.value.code != 0
    assert prompts and "Recover" in prompts[0]
    assert "cancel" in capsys.readouterr().err.lower()
    assert journal.is_file()
    assert _folder_state(data, cfg) == before

    confirmed: list[str] = []

    def confirm(prompt: str = "") -> str:
        confirmed.append(prompt)
        assert journal.is_file()
        assert not (data / "locks").exists()
        assert _folder_state(data, cfg) == before
        return "y"

    monkeypatch.setattr("builtins.input", confirm)
    cli_main.main(["migrate"])
    assert confirmed and "Recover" in confirmed[0]
    assert not journal.exists()
    check = sqlite3.connect(str(db))
    try:
        assert check.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        # Killed transaction rolled back; initial seed row remains.
        assert check.execute("SELECT count(*) FROM secrets").fetchone()[0] == 1
    finally:
        check.close()


def test_hot_journal_non_tty_migrate_without_yes_names_yes_and_changes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    _hot_journal_database(data)
    journal = data / "chavanni.db-journal"
    before = _folder_state(data, cfg)
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=False))

    with pytest.raises(SystemExit) as exc:
        cli_main.main(["migrate"])
    assert exc.value.code != 0
    err = capsys.readouterr().err
    assert "needs recovery" in err.lower()
    assert "chavanni migrate --yes" in err
    assert journal.is_file()
    assert _folder_state(data, cfg) == before


def _header_bytes(size: int, *, magic: bool = True, version: int = 0) -> bytes:
    data = bytearray(size)
    if magic and size >= len(_SQLITE_MAGIC):
        data[: len(_SQLITE_MAGIC)] = _SQLITE_MAGIC
    if size >= 64:
        data[60:64] = version.to_bytes(4, "big", signed=True)
    return bytes(data)


@pytest.mark.parametrize("size", [1, 64, 100, 256, 511])
@pytest.mark.parametrize("command", [["seed-demo"], ["migrate"], ["migrate", "--yes"]])
def test_truncated_or_bad_header_is_refused_without_creating_folders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    size: int,
    command: list[str],
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    data.mkdir(parents=True)
    db = data / "chavanni.db"
    db.write_bytes(_header_bytes(size, magic=size >= len(_SQLITE_MAGIC)))
    before = _folder_state(data, cfg)
    with pytest.raises(SystemExit) as exc:
        cli_main.main(command)
    assert exc.value.code != 0
    err = capsys.readouterr().err
    assert "not a valid Chavanni database" in err
    assert "Traceback" not in err
    assert _folder_state(data, cfg) == before
    assert not (data / "locks").exists()
    assert not (data / "backups").exists()
    assert not (data / "imports").exists()


def test_bad_magic_file_is_refused_without_creating_folders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    data.mkdir(parents=True)
    db = data / "chavanni.db"
    db.write_bytes(_header_bytes(1024, magic=False, version=SCHEMA_VERSION))
    before = _folder_state(data, cfg)
    with pytest.raises(MigrationError, match="not a valid Chavanni database"):
        inspect_database(db)
    for command in (["seed-demo"], ["migrate"]):
        with pytest.raises(SystemExit) as exc:
            cli_main.main(command)
        assert exc.value.code != 0
        assert "not a valid Chavanni database" in capsys.readouterr().err
        assert _folder_state(data, cfg) == before
        assert not (data / "locks").exists()
        assert not (data / "backups").exists()
        assert not (data / "imports").exists()


def test_inspect_header_decodes_user_version_as_signed_32_bit(tmp_path: Path) -> None:
    db = tmp_path / "data" / "chavanni.db"
    _seed_current_database(db)
    conn = sqlite3.connect(str(db), isolation_level=None)
    try:
        conn.execute("PRAGMA user_version = -1")
    finally:
        conn.close()
    assert sorted(p.name for p in db.parent.iterdir()) == ["chavanni.db"]
    state = inspect_database(db)
    assert state.exists and not state.is_new and state.version == -1


def test_inspect_header_rechecks_after_v0_schema_count_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "data" / "chavanni.db"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("CREATE TABLE stray (x TEXT) STRICT")
        conn.execute("INSERT INTO stray VALUES ('y')")
    finally:
        conn.close()
    real_run_read_only = migrate_mod.run_read_only
    raced = []

    def racing_run_read_only(path: Path, operation: object, **kwargs: object) -> object:
        result = real_run_read_only(path, operation, **kwargs)
        if not raced:
            raced.append(True)
            other = sqlite3.connect(str(db), isolation_level=None)
            try:
                other.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            finally:
                other.close()
        return result

    monkeypatch.setattr(migrate_mod, "run_read_only", racing_run_read_only)
    state = inspect_database(db)
    assert state.exists and not state.is_new and state.version == SCHEMA_VERSION


# --- Issue #82 follow-ups: sidecar advice, immutable fallback gate, v0 edge cases ---------------


def test_readonly_sidecar_error_advises_making_folder_writable_not_deleting(tmp_path: Path) -> None:
    import chavanni.core.db.connect as connect_mod

    message = str(connect_mod._readonly_folder_sidecars_error(tmp_path / "chavanni.db"))
    lowered = message.lower()
    assert "writable" in lowered
    assert "start the app" in lowered or "chavanni migrate" in lowered
    assert "chavanni migrate" in lowered
    assert "remove" not in lowered
    assert "delete" not in lowered
    assert "stale" not in lowered


@pytest.mark.parametrize("code", [sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY])
def test_run_read_only_refuses_sqlite_error_on_writable_folder_without_immutable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    import chavanni.core.db.connect as connect_mod

    data, _cfg_dir = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    assert os.access(data, os.W_OK)
    calls: list[str] = []
    real_connect = sqlite3.connect

    def failing_connect(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        if isinstance(database, str) and database.startswith("file:"):
            calls.append(database)
            exc = sqlite3.OperationalError("simulated SQLite open error on a writable folder")
            exc.sqlite_errorcode = code
            raise exc
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(connect_mod.sqlite3, "connect", failing_connect)
    with pytest.raises(sqlite3.OperationalError) as exc_info:
        run_read_only(db, list_secret_names)

    message = str(exc_info.value)
    assert "writable" in message.lower()
    assert "immutable" in message.lower()
    assert "Nothing was changed." in message
    assert calls, "run_read_only did not attempt to open SQLite"
    assert all("immutable=1" not in uri for uri in calls), calls
    assert len(calls) == 1, calls


def _make_v0_wal_database(db_path: Path, *, with_table: bool) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        if with_table:
            conn.execute("CREATE TABLE stray (x TEXT) STRICT")
            conn.execute("INSERT INTO stray VALUES ('made-up')")
    finally:
        conn.close()
    assert sorted(p.name for p in db_path.parent.iterdir()) == [db_path.name]
    assert db_path.stat().st_size >= 512


@pytest.mark.parametrize("command", [["pans"], ["seed-demo"]])
def test_synthetic_v0_wal_file_with_stray_tables_is_refused_without_sidecars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _make_v0_wal_database(db, with_table=True)
    before = _folder_state(data, cfg)

    state = inspect_database(db)
    assert state.exists and not state.is_new and state.version == 0
    assert _folder_state(data, cfg) == before

    with pytest.raises(SystemExit) as exc:
        cli_main.main(command)
    assert exc.value.code != 0
    err = capsys.readouterr().err
    assert "schema version 0" in err
    assert "chavanni migrate" in err
    assert "Traceback" not in err
    assert _folder_state(data, cfg) == before
    assert sorted(p.name for p in data.iterdir()) == ["chavanni.db"]
    assert not (data / "locks").exists()
    assert not (data / "backups").exists()
    assert not (data / "imports").exists()


@pytest.mark.parametrize("command", [["pans"], ["secret", "list"], ["mcp-token", "list"]])
def test_zero_table_v0_file_reports_no_database_yet_without_sidecars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _make_v0_wal_database(db, with_table=False)
    assert db.stat().st_size >= 512
    before = _folder_state(data, cfg)

    state = inspect_database(db)
    assert state.exists and state.is_new and state.version == 0
    assert _folder_state(data, cfg) == before

    with pytest.raises(SystemExit) as exc:
        cli_main.main(command)
    assert exc.value.code != 0
    err = capsys.readouterr().err
    assert "No database yet" in err
    assert "chavanni migrate" in err
    assert "user_version is 0" not in err
    assert "Traceback" not in err
    assert _folder_state(data, cfg) == before
    assert sorted(p.name for p in data.iterdir()) == ["chavanni.db"]


@pytest.mark.parametrize(
    ("error", "wants_migrate_advice"),
    [
        (
            "Could not read /x/chavanni.db: SQLite could not open the database read-only (unable "
            "to open database file), but the data folder is writable, so the immutable fallback "
            "was not used. Nothing was changed.",
            False,
        ),
        ("no such table: pans", True),
        ("disk I/O error", False),
    ],
)
def test_pans_read_errors_keep_the_right_advice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: str,
    wants_migrate_advice: bool,
) -> None:
    """`pans` passes run_read_only's own explanation through and only suggests `migrate` when
    the schema itself looks wrong (missing table or column)."""
    data, _cfg = _env(tmp_path, monkeypatch)
    _seed_current_database(data / "chavanni.db")

    def failing_read(*_args: object, **_kwargs: object) -> object:
        raise sqlite3.OperationalError(error)

    monkeypatch.setattr(cli_main, "run_read_only", failing_read)
    with pytest.raises(SystemExit) as exc:
        cli_main.main(["pans"])
    assert exc.value.code != 0
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out + captured.err
    assert error in captured.err
    assert ("Run `chavanni migrate` first" in captured.err) is wants_migrate_advice
    if error.startswith("Could not read "):
        assert "Could not read PANs" not in captured.err


def test_nonservice_commands_inspect_the_database_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data, _cfg_dir = _env(tmp_path, monkeypatch)
    calls = 0
    real_inspect = inspect_database

    def counting_inspect(db_path: Path):
        nonlocal calls
        calls += 1
        return real_inspect(db_path)

    monkeypatch.setattr(cli_main, "inspect_database", counting_inspect)

    cli_main.main(["seed-demo"])
    capsys.readouterr()
    assert calls == 1

    statement = tmp_path / "statement.csv"
    statement.write_bytes(
        b"symbol,isin,trade_date,exchange,trade_type,quantity,price,trade_id\n"
        b"TCS,INE467B01029,2026-10-05,NSE,buy,5,4100.00,Z99\n"
    )
    calls = 0
    cli_main.main(["import", str(statement)])
    capsys.readouterr()
    assert calls == 1

    calls = 0
    cli_main.main(["run", "backup"])
    capsys.readouterr()
    assert calls == 1

    monkeypatch.setattr("getpass.getpass", lambda _prompt="": "made-up-secret")
    calls = 0
    cli_main.main(["secret", "set", "cas_password_test"])
    capsys.readouterr()
    assert calls == 1


# --- Issue #90: inspection follow-ups: doubled error text, v0 torn-read fallback, one inspect ---


@pytest.mark.parametrize("code", [sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY])
@pytest.mark.parametrize("command", [["pans"], ["secret", "list"], ["mcp-token", "list"]])
def test_sqlite_open_error_on_writable_folder_is_reported_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    code: int,
    command: list[str],
) -> None:
    import chavanni.core.db.connect as connect_mod

    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    # A sidecar makes inspection use SQLite even though the schema is current.
    (data / "chavanni.db-wal").write_bytes(b"")
    before = _folder_state(data, cfg)
    real_connect = sqlite3.connect

    def failing_connect(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        if isinstance(database, str) and database.startswith("file:"):
            exc = sqlite3.OperationalError("simulated SQLite open error on a writable folder")
            exc.sqlite_errorcode = code
            raise exc
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(connect_mod.sqlite3, "connect", failing_connect)
    with pytest.raises(SystemExit) as exc_info:
        cli_main.main(command)
    assert exc_info.value.code != 0
    err = capsys.readouterr().err
    assert err.count("Nothing was changed.") == 1
    assert "Could not read" in err
    assert "writable" in err.lower()
    assert "immutable" in err.lower()
    assert "Could not open database" not in err
    assert _folder_state(data, cfg) == before


def _make_v0_delete_database(db_path: Path, *, with_table: bool) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("CREATE TABLE stray (x TEXT) STRICT")
        if with_table:
            conn.execute("INSERT INTO stray VALUES ('made-up')")
        else:
            conn.execute("DROP TABLE stray")
    finally:
        conn.close()
    assert db_path.stat().st_size >= 512
    assert sorted(p.name for p in db_path.parent.iterdir()) == [db_path.name]


@pytest.mark.parametrize("with_table", [False, True])
def test_v0_schema_count_database_error_falls_back_to_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_table: bool
) -> None:
    db = tmp_path / "data" / "chavanni.db"
    _make_v0_delete_database(db, with_table=with_table)
    before = _tree_state(db.parent)
    real_run_read_only = migrate_mod.run_read_only
    calls: list[dict[str, object]] = []

    def flaky_run_read_only(path: Path, operation: object, **kwargs: object) -> object:
        calls.append(kwargs)
        if kwargs.get("immutable_if_clean"):
            raise sqlite3.DatabaseError("simulated torn v0 read")
        return real_run_read_only(path, operation, **kwargs)

    monkeypatch.setattr(migrate_mod, "run_read_only", flaky_run_read_only)
    state = inspect_database(db)
    assert state.exists and state.version == 0
    assert state.is_new is (not with_table)
    assert len(calls) == 2
    assert calls[0].get("immutable_if_clean") is True
    assert not calls[1].get("immutable_if_clean")
    assert _tree_state(db.parent) == before


def test_v0_schema_count_database_error_after_concurrent_upgrade_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "data" / "chavanni.db"
    _make_v0_delete_database(db, with_table=True)
    real_run_read_only = migrate_mod.run_read_only

    def racing_run_read_only(path: Path, operation: object, **kwargs: object) -> object:
        if kwargs.get("immutable_if_clean"):
            other = sqlite3.connect(str(db), isolation_level=None)
            try:
                other.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            finally:
                other.close()
            raise sqlite3.DatabaseError("database disk image is malformed")
        return real_run_read_only(path, operation, **kwargs)

    monkeypatch.setattr(migrate_mod, "run_read_only", racing_run_read_only)
    state = inspect_database(db)
    assert state.exists and not state.is_new and state.version == SCHEMA_VERSION


@pytest.mark.parametrize("command", [["pans"], ["secret", "list"], ["mcp-token", "list"]])
def test_v0_schema_count_database_error_listing_falls_back_and_refuses_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    data, cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _make_v0_delete_database(db, with_table=True)
    before = _folder_state(data, cfg)
    real_run_read_only = migrate_mod.run_read_only

    def flaky_run_read_only(path: Path, operation: object, **kwargs: object) -> object:
        if kwargs.get("immutable_if_clean"):
            raise sqlite3.DatabaseError("simulated torn v0 read")
        return real_run_read_only(path, operation, **kwargs)

    monkeypatch.setattr(migrate_mod, "run_read_only", flaky_run_read_only)
    with pytest.raises(SystemExit) as exc_info:
        cli_main.main(command)
    assert exc_info.value.code != 0
    err = capsys.readouterr().err
    assert "schema version 0" in err
    assert "chavanni migrate" in err
    assert "Could not open database" not in err
    assert _folder_state(data, cfg) == before


def test_v0_schema_count_error_when_fallback_also_fails_refuses_once_without_changing_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "data" / "chavanni.db"
    _make_v0_delete_database(db, with_table=True)
    before = _tree_state(db.parent)

    def always_failing_run_read_only(path: Path, operation: object, **kwargs: object) -> object:
        if kwargs.get("immutable_if_clean"):
            raise sqlite3.DatabaseError("simulated torn v0 read")
        raise sqlite3.DatabaseError("disk I/O error")

    monkeypatch.setattr(migrate_mod, "run_read_only", always_failing_run_read_only)
    with pytest.raises(MigrationError) as exc_info:
        inspect_database(db)
    message = str(exc_info.value)
    assert message.count("Nothing was changed.") == 1
    assert "disk I/O error" in message
    assert _tree_state(db.parent) == before


@pytest.mark.parametrize("command", [["pans"], ["secret", "list"], ["mcp-token", "list"]])
def test_current_schema_listing_inspects_the_database_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    data, _cfg = _env(tmp_path, monkeypatch)
    db = data / "chavanni.db"
    _seed_current_database(db)
    calls: list[Path] = []
    real_inspect = cli_main.inspect_database

    def counting_inspect(path: Path) -> object:
        calls.append(path)
        return real_inspect(path)

    monkeypatch.setattr(cli_main, "inspect_database", counting_inspect)
    cli_main.main(command)
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out + captured.err
    assert calls == [db]


@pytest.mark.parametrize("with_table", [False, True])
def test_v0_wal_schema_count_error_without_a_race_refuses_without_creating_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_table: bool
) -> None:
    """A SQLite error on an unchanged WAL-mode v0 file is not a race: refuse, create nothing.

    Falling back to plain `?mode=ro` would leave `-shm`/`-wal` beside it (PR #105 review).
    """
    db = tmp_path / "data" / "chavanni.db"
    _make_v0_wal_database(db, with_table=with_table)
    before = _tree_state(db.parent)
    calls: list[dict[str, object]] = []

    def failing_run_read_only(path: Path, operation: object, **kwargs: object) -> object:
        calls.append(kwargs)
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(migrate_mod, "run_read_only", failing_run_read_only)
    with pytest.raises(MigrationError) as exc_info:
        inspect_database(db)
    message = str(exc_info.value)
    assert "database disk image is malformed" in message
    assert message.count("Nothing was changed.") == 1
    assert len(calls) == 1 and calls[0].get("immutable_if_clean") is True
    assert _tree_state(db.parent) == before
    assert sorted(p.name for p in db.parent.iterdir()) == [db.name]


def test_corrupt_v0_wal_file_in_writable_folder_is_refused_without_sidecars(tmp_path: Path) -> None:
    """A real corrupt page 1 behind a valid v0 WAL header: refused, folder byte-identical."""
    db = tmp_path / "data" / "chavanni.db"
    _make_v0_wal_database(db, with_table=True)
    raw = bytearray(db.read_bytes())
    for i in range(100, 512):
        raw[i] = 0xA5
    db.write_bytes(bytes(raw))
    before = _tree_state(db.parent)
    with pytest.raises(MigrationError) as exc_info:
        inspect_database(db)
    assert str(exc_info.value).count("Nothing was changed.") == 1
    assert _tree_state(db.parent) == before
    assert sorted(p.name for p in db.parent.iterdir()) == [db.name]
