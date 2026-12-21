"""All-or-nothing state restore with a journal and recovery (issue #33 review B).

A restore replaces several files that cannot be renamed in one operation: the database, the raw
statements, and the config files (master key, config.toml, installation id). We stage the new state
on the data folder's filesystem, save the old state as one pre-restore bundle, write a small journal
naming the files, and then only rename files. If a step fails or is interrupted with Ctrl-C the
journal is rolled back immediately; if the process is killed, the next start (web, scheduler, CLI)
sees the journal and rolls the unfinished restore back before opening the database. A committed
journal is only cleaned up.

Both the restore and the recovery hold the database lock exclusively, so a starting process never
touches the journal of a restore that is still running, and two starting processes never recover the
same journal together.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from chavanni.core.clock import now_ist
from chavanni.core.config import Config
from chavanni.core.db.backup import BackupError, fsync_dir, integrity_problems, write_checked_backup
from chavanni.core.db.connect import SCHEMA_VERSION
from chavanni.core.db.migrate import MigrationError, migrate
from chavanni.core.db.restore import (
    LOCK_FILENAME,
    REQUIRED_TABLES,
    RESTORE_JOURNAL_FILENAME,
    DatabaseInUseError,
    RestoreError,
    _finish_running_jobs,
    _inspect,
    database_access_lock,
)
from chavanni.core.permissions import (
    PRIVATE_DIR_MODE,
    PRIVATE_FILE_MODE,
    ensure_private_dir,
)

JOURNAL_FORMAT = 1
MANAGED_CONFIG_FILES = ("master.key", "config.toml", "installation_id")
_ID_RE = re.compile(r"^[0-9a-f]{12,32}$")
_DB_SUFFIXES = ("", "-wal", "-shm", "-journal")
# How long a starting process waits for another one that is recovering the same journal.
RECOVERY_WAIT_SECONDS = 5.0


@dataclass(slots=True)
class StateToInstall:
    db_bytes: bytes
    imports: dict[str, bytes] = field(default_factory=dict)
    config_files: dict[str, bytes | None] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AtomicRestoreResult:
    source: Path
    source_version: int
    restored_version: int
    saved_current: Path | None
    saved_current_verified: bool
    master_key_restored: bool
    statements_restored: int
    config_restored: bool
    saved_master_key: Path | None
    saved_config: Path | None


def safe_import_relpath(name: str) -> str:
    """Accept ordinary relative names (spaces, brackets, leading dot, non-English); reject paths."""
    if not isinstance(name, str) or not name or "\x00" in name or "\\" in name:
        raise RestoreError(
            "The backup contains an unsafe statement name (empty, NUL or backslash) and was refused."
        )
    if name.startswith("/") or name.endswith("/"):
        raise RestoreError("The backup contains an absolute or trailing-slash statement name.")
    parts = name.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise RestoreError(
                "The backup contains a dangerous statement path ('.' or '..') and was refused."
            )
    return "/".join(parts)


def validate_db_bytes(db_bytes: bytes, label: str) -> tuple[int, int]:
    """Check database bytes fully in memory; returns (schema_version, secret_count)."""
    if not db_bytes:
        raise RestoreError(f"{label} has an empty database. Nothing was changed.")
    try:
        conn = sqlite3.connect(":memory:")
        try:
            memory_bytes = db_bytes
            if (
                len(db_bytes) >= 20
                and db_bytes.startswith(b"SQLite format 3\x00")
                and (db_bytes[18] == 2 or db_bytes[19] == 2)
            ):
                # A memory copy of a WAL database keeps the WAL header flags; deserialize needs
                # rollback-journal flags when there is no -wal beside the memory database.
                patched = bytearray(db_bytes)
                patched[18] = 1
                patched[19] = 1
                memory_bytes = bytes(patched)
            conn.deserialize(memory_bytes)
            problems = integrity_problems(conn)
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            secret_count = (
                int(conn.execute("SELECT count(*) FROM secrets").fetchone()[0])
                if "secrets" in tables
                else 0
            )
        finally:
            conn.close()
    except (sqlite3.DatabaseError, OverflowError, ValueError) as exc:
        raise RestoreError(
            f"{label} is not a readable SQLite database ({exc}). Nothing was changed."
        ) from exc
    if problems:
        raise RestoreError(
            f"{label} failed the SQLite integrity check: {'; '.join(problems)}. Nothing was changed."
        )
    if version > SCHEMA_VERSION:
        raise RestoreError(
            f"{label} has schema version {version}, which was written by a newer version of "
            f"Chavanni than this one (schema version {SCHEMA_VERSION}). Upgrade Chavanni first. "
            "Nothing was changed."
        )
    if version < 1 or not REQUIRED_TABLES <= tables:
        raise RestoreError(
            f"{label} is not a Chavanni database (schema version {version}, missing tables: "
            f"{', '.join(sorted(REQUIRED_TABLES - tables)) or 'none'}). Nothing was changed."
        )
    return version, secret_count


def _existing_data_present(config: Config) -> bool:
    if config.db_path.exists() and config.db_path.stat().st_size > 0:
        return True
    if (config.config_dir / "master.key").exists():
        return True
    if (config.config_dir / "config.toml").exists():
        return True
    try:
        if config.imports_dir.is_dir() and any(config.imports_dir.iterdir()):
            return True
    except OSError:
        return True
    return False


def _free_bytes(path: Path) -> int:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return int(shutil.disk_usage(probe).free)
    except OSError:
        return 1 << 62


def _write_private_file(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE_MODE)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_journal(config: Config, journal: dict[str, Any]) -> None:
    data = (json.dumps(journal, sort_keys=True) + "\n").encode("utf-8")
    target = config.data_dir / RESTORE_JOURNAL_FILENAME
    tmp = config.data_dir / f"{RESTORE_JOURNAL_FILENAME}.tmp"
    tmp.unlink(missing_ok=True)  # only the holder of the exclusive lock writes here
    try:
        _write_private_file(tmp, data)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    fsync_dir(config.data_dir)


def _remove_path(path: Path) -> None:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        elif path.is_dir():
            shutil.rmtree(path)
    except OSError:
        pass


def _read_config_files(config: Config) -> dict[str, bytes | None]:
    out: dict[str, bytes | None] = {}
    for name in MANAGED_CONFIG_FILES:
        path = config.config_dir / name
        try:
            out[name] = path.read_bytes() if path.exists() else None
        except OSError as exc:
            raise RestoreError(
                f"Could not read {path} to save it before restoring ({exc}). Nothing was changed."
            ) from exc
    return out


def _live_db_file(config: Config, suffix: str) -> Path:
    return config.db_path.with_name(config.db_path.name + suffix)


def _refuse_links(config: Config) -> None:
    """Refuse to restore over files that are symbolic links.

    The restore moves files aside and back by renaming them. A renamed link can stop pointing at
    its file, so neither the undo nor the saved copy could be trusted.
    """
    paths = [_live_db_file(config, suffix) for suffix in _DB_SUFFIXES]
    paths.append(config.imports_dir)
    paths += [config.config_dir / name for name in MANAGED_CONFIG_FILES]
    for path in paths:
        if path.is_symlink():
            raise RestoreError(
                f"{path} is a symbolic link, and a restore can only replace real files and folders. "
                "Put the file or folder itself there, or link the whole data or config folder "
                "instead, then run the restore again. Nothing was changed."
            )


def _current_statements(config: Config) -> list[tuple[str, Path]]:
    """Every file under imports/, refusing what the saved copy could not bring back."""
    root = config.imports_dir
    if not root.exists():
        return []
    if not root.is_dir():
        raise RestoreError(f"{root} is not a folder. Nothing was changed.")

    def unreadable(exc: OSError) -> None:
        raise RestoreError(
            f"Could not read {exc.filename} to save it before restoring ({exc}). Nothing was changed."
        ) from exc

    found: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=unreadable, followlinks=False):
        for name in (*dirnames, *filenames):
            path = Path(dirpath) / name
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                raise RestoreError(
                    f"{path} is a link or special file, so it can't be saved before the restore. "
                    "Move it out of the statements folder and try again. Nothing was changed."
                )
            if path.is_file():
                rel = path.relative_to(root).as_posix()
                try:
                    safe_import_relpath(rel)
                except RestoreError as exc:
                    raise RestoreError(
                        f"{path} has a name that can't be restored later. Rename it and try again. "
                        "Nothing was changed."
                    ) from exc
                found.append((rel, path))
    return found


def _fsync_folders(root: Path) -> None:
    for dirpath, _dirs, _files in os.walk(root, topdown=False):
        fsync_dir(Path(dirpath))


def _create_bundle(
    config: Config,
    temp_dir: Path,
    old_config: dict[str, bytes | None],
) -> bool:
    """Copy the current state into a pre-restore bundle; returns whether its database was verified.

    Everything is copied, never moved: an undo doesn't depend on the bundle, and `backups/` may be
    on another drive.
    """
    temp_dir.mkdir(mode=PRIVATE_DIR_MODE, parents=False, exist_ok=False)
    os.chmod(temp_dir, PRIVATE_DIR_MODE)
    verified = True
    live = config.db_path
    if live.exists():
        try:
            conn = sqlite3.connect(str(live), isolation_level=None, timeout=5.0)
            try:
                write_checked_backup(conn, temp_dir / "chavanni.db", busy_timeout=5.0)
            finally:
                conn.close()
        except BackupError:
            verified = False
        except sqlite3.DatabaseError as exc:
            code = int(getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF
            if code not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                raise RestoreError(
                    f"Could not save the current database before restoring ({exc}). "
                    "Nothing was changed."
                ) from exc
            verified = False
        if not verified:
            for suffix in _DB_SUFFIXES:
                src = live if suffix == "" else live.with_name(live.name + suffix)
                if src.is_file():
                    _write_private_file(temp_dir / src.name, src.read_bytes())
    for name, content in old_config.items():
        if content is not None:
            _write_private_file(temp_dir / name, content)
    if config.imports_dir.exists():
        ensure_private_dir(temp_dir / "imports")
    for rel, path in _current_statements(config):
        dest = temp_dir / "imports" / rel
        ensure_private_dir(dest.parent)
        _write_private_file(dest, path.read_bytes())
    manifest = {
        "format": 1,
        "verified": verified,
        "created_at": datetime.now(UTC).isoformat(),
    }
    _write_private_file(
        temp_dir / "bundle.json",
        (json.dumps(manifest, sort_keys=True) + "\n").encode("utf-8"),
    )
    _fsync_folders(temp_dir)
    return verified


def _cleanup_temp_paths(config: Config, journal: dict[str, Any]) -> None:
    rid = str(journal["id"])
    stage = config.data_dir / str(journal["stage_dir"])
    _remove_path(stage)
    for name in MANAGED_CONFIG_FILES:
        (config.config_dir / f".restore-{rid}.old.{name}").unlink(missing_ok=True)
        (config.config_dir / f".restore-{rid}.new.{name}").unlink(missing_ok=True)
    pre_restore = config.backups_dir / "pre-restore"
    for key in ("bundle_tmp", "bundle_final"):
        name = journal.get(key)
        if name:
            _remove_path(pre_restore / str(name))


def _remove_journal(config: Config) -> None:
    (config.data_dir / RESTORE_JOURNAL_FILENAME).unlink(missing_ok=True)
    fsync_dir(config.data_dir)


def _rollback_journal(config: Config, journal: dict[str, Any]) -> bool:
    """Put the old database, config files and statements back. Idempotent."""
    try:
        rid = str(journal["id"])
        stage = config.data_dir / str(journal["stage_dir"])
        old_dir = stage / "old"

        # Config files first.
        for name in MANAGED_CONFIG_FILES:
            old_tmp = config.config_dir / f".restore-{rid}.old.{name}"
            new_tmp = config.config_dir / f".restore-{rid}.new.{name}"
            target = config.config_dir / name
            if old_tmp.exists():
                os.replace(old_tmp, target)
            elif not bool(journal["had_old_config"].get(name)):
                target.unlink(missing_ok=True)
            # If the old file existed and was not moved yet, it is still in place.
            new_tmp.unlink(missing_ok=True)

        # Database files. While the old main file is still in the stage folder, a live main file is
        # the new one and goes first with its side files. Once it is gone, side files next to the
        # live path are old ones an earlier, interrupted rollback already put back. The main file
        # comes back last, so that its presence means everything is back.
        old_db = old_dir / "chavanni.db"
        if old_db.exists():
            if config.db_path.exists():
                for suffix in reversed(_DB_SUFFIXES):
                    _live_db_file(config, suffix).unlink(missing_ok=True)
            for suffix in reversed(_DB_SUFFIXES):
                src = old_dir / ("chavanni.db" + suffix)
                if src.exists():
                    os.replace(src, _live_db_file(config, suffix))
        elif not bool(journal["had_old_db"]):
            for suffix in _DB_SUFFIXES:
                _live_db_file(config, suffix).unlink(missing_ok=True)

        # Statements.
        old_imports = old_dir / "imports"
        if old_imports.is_dir():
            _remove_path(config.imports_dir)
            os.replace(old_imports, config.imports_dir)
        elif not bool(journal["had_old_imports"]):
            _remove_path(config.imports_dir)

        fsync_dir(config.config_dir)
        fsync_dir(config.data_dir)
        _cleanup_temp_paths(config, journal)
        _remove_journal(config)
        config.tighten_permissions()
        fsync_dir(config.data_dir)
        fsync_dir(config.config_dir)
        return True
    except OSError:
        return False


def _cleanup_committed(config: Config, journal: dict[str, Any]) -> None:
    rid = str(journal["id"])
    pre_restore = config.backups_dir / "pre-restore"
    bundle_tmp = pre_restore / str(journal["bundle_tmp"]) if journal.get("bundle_tmp") else None
    bundle_final = (
        pre_restore / str(journal["bundle_final"]) if journal.get("bundle_final") else None
    )
    if bundle_tmp is not None and bundle_tmp.exists() and bundle_final is not None and not bundle_final.exists():
        os.replace(bundle_tmp, bundle_final)
    stage = config.data_dir / str(journal["stage_dir"])
    _remove_path(stage)
    for name in MANAGED_CONFIG_FILES:
        (config.config_dir / f".restore-{rid}.old.{name}").unlink(missing_ok=True)
        (config.config_dir / f".restore-{rid}.new.{name}").unlink(missing_ok=True)
    _remove_journal(config)


def _read_journal(config: Config) -> dict[str, Any] | None:
    """The journal on disk, or None when there is none."""
    path = config.data_dir / RESTORE_JOURNAL_FILENAME
    if path.is_symlink():
        raise RestoreError(
            f"An interrupted restore journal at {path} is a symbolic link and will not be followed. "
            "Nothing was opened."
        )
    try:
        journal = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise RestoreError(
            f"An interrupted restore journal at {path} is damaged and could not be recovered "
            f"({exc}). Nothing was opened."
        ) from exc
    if (
        not isinstance(journal, dict)
        or journal.get("format") != JOURNAL_FORMAT
        or not isinstance(journal.get("id"), str)
        or not _ID_RE.match(str(journal.get("id")))
        or not isinstance(journal.get("stage_dir"), str)
        or "/" in str(journal.get("stage_dir"))
        or "\\" in str(journal.get("stage_dir"))
    ):
        raise RestoreError(
            f"An interrupted restore journal at {path} is damaged and could not be recovered. "
            "Nothing was opened."
        )
    return journal


def _refuse_recovery_links(config: Config, journal: dict[str, Any]) -> None:
    """Refuse links in anything the undo would read, rename or delete."""
    _refuse_links(config)
    rid = str(journal["id"])
    stage = config.data_dir / str(journal["stage_dir"])
    old_dir = stage / "old"
    paths = [stage, old_dir, stage / "new", old_dir / "imports"]
    for kind in ("old", "new"):
        for name in MANAGED_CONFIG_FILES:
            paths.append(config.config_dir / f".restore-{rid}.{kind}.{name}")
    for suffix in _DB_SUFFIXES:
        paths.append(old_dir / ("chavanni.db" + suffix))
    for key in ("bundle_tmp", "bundle_final"):
        name = journal.get(key)
        if name:
            paths.append(config.backups_dir / "pre-restore" / str(name))
    old_imports = old_dir / "imports"
    if old_imports.is_dir() and not old_imports.is_symlink():
        for dirpath, dirnames, filenames in os.walk(old_imports, followlinks=False):
            base = Path(dirpath)
            for name in (*dirnames, *filenames):
                candidate = base / name
                if candidate.is_symlink():
                    paths.append(candidate)
    for path in paths:
        if path.is_symlink():
            raise RestoreError(
                f"{path} is a symbolic link, and an interrupted restore recovery will not follow "
                "or replace linked files. Put the real file or folder there, then try again. "
                "Nothing was opened."
            )


def recover_restore_journal(config: Config) -> bool:
    """Finish or undo an interrupted restore before anything opens the database.

    Returns True when there was a journal and it has been dealt with (here or by another process
    that was starting too), so `config.toml` may have changed; False when there was none.

    The journal may also belong to a restore that is still running. Only the database lock tells the
    two apart, so nothing is touched without holding it exclusively. A process that finds no journal
    still waits, bounded, while another process holds the exclusive lock (for example one that has
    just removed the journal and is finishing the undo).
    """
    path = config.data_dir / RESTORE_JOURNAL_FILENAME
    lock_path = config.locks_dir / LOCK_FILENAME
    had_journal = os.path.lexists(path)
    if not had_journal:
        # Windows byte-range locks are exclusive only. We cannot distinguish an ordinary
        # database user from a restore by probing the lock, so treating every held lock as
        # a restore causes false positives on a freshly-created lock file (and after any
        # previous CLI command). The command acquires database_access_lock before it opens
        # the database; if a restore races this check, that lock acquisition safely refuses
        # access. A journal, when present, is still recovered under the exclusive lock below.
        if os.name == "nt" or not os.path.lexists(lock_path):
            return False
    deadline = time.monotonic() + RECOVERY_WAIT_SECONDS
    changed = had_journal
    while True:
        if os.path.lexists(path):
            changed = True
            try:
                with database_access_lock(config, exclusive=True, recovering=True):
                    _recover_locked(config)
                return True
            except DatabaseInUseError as exc:
                if time.monotonic() >= deadline:
                    raise RestoreError(
                        "A restore is running, or an interrupted one has to be undone while another "
                        "Chavanni process has the database open. Wait for the restore to finish or stop "
                        "the other process, then try again. Nothing was opened."
                    ) from exc
                time.sleep(0.05)
                continue
        if not os.path.lexists(lock_path):
            return changed
        try:
            with database_access_lock(config, exclusive=False):
                return changed
        except DatabaseInUseError as exc:
            changed = True
            if time.monotonic() >= deadline:
                raise RestoreError(
                    "A restore is running, or another Chavanni process is finishing an interrupted "
                    "restore. Wait for it to finish, then try again. Nothing was opened."
                ) from exc
            time.sleep(0.05)
        except OSError:
            return changed


def _recover_locked(config: Config) -> None:
    journal = _read_journal(config)
    if journal is None:
        return
    _refuse_recovery_links(config, journal)
    if journal.get("state") == "committed":
        try:
            _cleanup_committed(config, journal)
        except OSError as exc:
            raise RestoreError(
                f"Could not clean up a completed restore ({exc}). Try starting again."
            ) from exc
        config.tighten_permissions()
        return
    if not _rollback_journal(config, journal):
        raise RestoreError(
            "An interrupted restore could not be rolled back automatically. Check free disk space "
            "and file permissions in the data folder, then start again."
        )


def _is_committed(config: Config) -> bool:
    try:
        journal = _read_journal(config)
    except RestoreError:
        return False
    return journal is not None and journal.get("state") == "committed"


def _journal_document(
    config: Config,
    rid: str,
    stage_dir: str,
    *,
    state: str,
    bundle_planned: bool,
    bundle_tmp: str | None,
    bundle_final: str | None,
    had_old_db: bool,
    had_old_imports: bool,
    had_old_config: dict[str, bool],
    new_config: dict[str, bool],
) -> dict[str, Any]:
    return {
        "format": JOURNAL_FORMAT,
        "id": rid,
        "state": state,
        "stage_dir": stage_dir,
        "bundle_planned": bundle_planned,
        "bundle_tmp": bundle_tmp,
        "bundle_final": bundle_final,
        "had_old_db": had_old_db,
        "had_old_imports": had_old_imports,
        "had_old_config": had_old_config,
        "new_config": new_config,
        "created_at": datetime.now(UTC).isoformat(),
    }


def install_state_atomically(
    config: Config,
    state: StateToInstall,
    *,
    source: Path | str,
    allow_overwrite: bool,
    _step_hook: Callable[[str], None] | None = None,
) -> AtomicRestoreResult:
    """Replace database, statements and config files as one journaled all-or-nothing operation."""
    label = str(source)
    _refuse_links(config)
    for name in state.config_files:
        if name not in MANAGED_CONFIG_FILES:
            raise RestoreError(f"The restore contains an unexpected config file '{name}'.")
    if state.config_files.get("master.key") is not None and len(state.config_files["master.key"] or b"") != 32:
        raise RestoreError(
            "The backup file's master key is damaged (it must be 32 bytes). Nothing was changed."
        )
    imports: dict[str, bytes] = {}
    for rel, content in state.imports.items():
        safe_rel = safe_import_relpath(rel)
        imports[safe_rel] = content
    source_version, secret_count = validate_db_bytes(state.db_bytes, label)
    if secret_count and state.config_files.get("master.key") is None:
        raise RestoreError(
            "The backup contains encrypted secrets but no master key, so they could not be read. "
            "Nothing was changed."
        )
    if _existing_data_present(config) and not allow_overwrite:
        raise RestoreError(
            f"Existing Chavanni data was found in {config.data_dir} or {config.config_dir}. "
            "Refusing to overwrite it without --yes. Nothing was changed."
        )

    # Room check before writing anything (including the pre-restore copy and stage).
    needed = len(state.db_bytes) + sum(len(v) for v in imports.values())
    needed += sum(len(v) for v in state.config_files.values() if v)
    try:
        if config.db_path.is_file():
            needed += config.db_path.stat().st_size * 2
        needed += sum(path.stat().st_size for _rel, path in _current_statements(config))
        if (config.config_dir / "master.key").is_file():
            needed += 4096
    except OSError:
        pass
    needed += 1024 * 1024
    free = _free_bytes(config.data_dir)
    if free < needed:
        raise RestoreError(
            f"Not enough free space to restore safely: about {needed / (1024 * 1024):.1f} MB is "
            f"needed but only {free / (1024 * 1024):.1f} MB is free. Nothing was changed."
        )

    config.ensure_dirs()
    with database_access_lock(config, exclusive=True):
        _refuse_links(config)
        old_data_present = _existing_data_present(config)
        if old_data_present and not allow_overwrite:
            raise RestoreError(
                f"Existing Chavanni data was found in {config.data_dir} or {config.config_dir}. "
                "Refusing to overwrite it without --yes. Nothing was changed."
            )
        rid = uuid.uuid4().hex[:16]
        stage_dir_name = f".restore-{rid}"
        stage = config.data_dir / stage_dir_name
        had_old_db = config.db_path.exists()
        had_old_imports = config.imports_dir.exists()
        old_config_bytes = _read_config_files(config)
        had_old_config = {name: (config.config_dir / name).exists() for name in MANAGED_CONFIG_FILES}
        new_config = {name: (state.config_files.get(name) is not None) for name in MANAGED_CONFIG_FILES}
        bundle_planned = old_data_present
        stamp = now_ist().strftime("%Y%m%dT%H%M%S")
        bundle_tmp_name = f".tmp-chavanni-pre-restore-{stamp}-{rid}" if bundle_planned else None
        bundle_final_name = f"chavanni-pre-restore-{stamp}-{rid}" if bundle_planned else None
        journal = _journal_document(
            config,
            rid,
            stage_dir_name,
            state="preparing",
            bundle_planned=bundle_planned,
            bundle_tmp=bundle_tmp_name,
            bundle_final=bundle_final_name,
            had_old_db=had_old_db,
            had_old_imports=had_old_imports,
            had_old_config=had_old_config,
            new_config=new_config,
        )
        def hook(name: str) -> None:
            if _step_hook is not None:
                _step_hook(name)

        # Before the journal exists, a failure here touches only new temporary paths we clean up.
        try:
            _write_journal(config, journal)
            hook("journal-written")

            ensure_private_dir(stage)
            old_dir = stage / "old"
            new_dir = stage / "new"
            ensure_private_dir(old_dir)
            ensure_private_dir(new_dir)
            staged_db = new_dir / "chavanni.db"
            _write_private_file(staged_db, state.db_bytes)
            if source_version < SCHEMA_VERSION:
                try:
                    migrate(staged_db, backup=False, report_path=config.db_path)
                except MigrationError as exc:
                    raise RestoreError(
                        f"{label} has schema version {source_version} and could not be upgraded to "
                        f"{SCHEMA_VERSION}: {exc} Nothing was changed."
                    ) from exc
            _inspect(staged_db, Path(label) if label else staged_db)
            _finish_running_jobs(staged_db)
            conn = sqlite3.connect(str(staged_db), isolation_level=None)
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()
            for suffix in ("-wal", "-shm", "-journal"):
                staged_db.with_name(staged_db.name + suffix).unlink(missing_ok=True)
            staged_imports = new_dir / "imports"
            ensure_private_dir(staged_imports)
            for rel, content in imports.items():
                rel_path = Path(*rel.split("/"))
                dest = staged_imports / rel_path
                ensure_private_dir(dest.parent)
                _write_private_file(dest, content)
            _fsync_folders(stage)
            hook("staged")

            for name, content in state.config_files.items():
                if content is None:
                    continue
                tmp_cfg = config.config_dir / f".restore-{rid}.new.{name}"
                _write_private_file(tmp_cfg, content)
            fsync_dir(config.config_dir)
            hook("config-staged")

            bundle_verified = True
            bundle_tmp_path: Path | None = None
            bundle_final_path: Path | None = None
            if bundle_planned and bundle_tmp_name and bundle_final_name:
                ensure_private_dir(config.backups_dir / "pre-restore")
                bundle_tmp_path = config.backups_dir / "pre-restore" / bundle_tmp_name
                bundle_final_path = config.backups_dir / "pre-restore" / bundle_final_name
                bundle_verified = _create_bundle(
                    config, bundle_tmp_path, old_config_bytes
                )
                hook("pre-restore-saved")

            journal["state"] = "prepared"
            _write_journal(config, journal)
            hook("prepared")

            # 1. Move old database files aside.
            for suffix in _DB_SUFFIXES:
                src = config.db_path if suffix == "" else config.db_path.with_name(
                    config.db_path.name + suffix
                )
                if src.exists():
                    dst = old_dir / ("chavanni.db" + suffix)
                    os.replace(src, dst)
            hook("old-db-moved")

            # 2. Move old statements aside (the pre-restore bundle has its own copy).
            if config.imports_dir.exists():
                os.replace(config.imports_dir, old_dir / "imports")
            hook("old-imports-moved")

            # 3. Move new database and statements in.
            os.replace(stage / "new" / "chavanni.db", config.db_path)
            hook("new-db-moved")
            os.replace(stage / "new" / "imports", config.imports_dir)
            hook("new-imports-moved")

            # 4. Move old config files aside and new ones in.
            for name in MANAGED_CONFIG_FILES:
                src = config.config_dir / name
                if src.exists():
                    os.replace(src, config.config_dir / f".restore-{rid}.old.{name}")
            hook("old-config-moved")
            for name in MANAGED_CONFIG_FILES:
                new_tmp = config.config_dir / f".restore-{rid}.new.{name}"
                if new_tmp.exists():
                    os.replace(new_tmp, config.config_dir / name)
            hook("new-config-moved")

            # 5. Publish the pre-restore bundle as one entry.
            if bundle_tmp_path is not None and bundle_final_path is not None:
                os.replace(bundle_tmp_path, bundle_final_path)
                fsync_dir(config.backups_dir / "pre-restore")
            hook("bundle-finalized")

            # The renames must be on disk before the journal says they are done.
            fsync_dir(config.config_dir)
            fsync_dir(config.data_dir)
            journal["state"] = "committed"
            _write_journal(config, journal)
            hook("committed")
        except (Exception, KeyboardInterrupt) as exc:
            # Once the journal on disk says "committed" the new state is complete and the next
            # start would keep it, so it is too late to undo: finish instead.
            if not _is_committed(config):
                rolled_back = _rollback_journal(config, journal)
                if isinstance(exc, KeyboardInterrupt):
                    if rolled_back:
                        raise RestoreError("Restore cancelled. Nothing was changed.") from None
                    raise RestoreError(
                        "Restore cancelled and could not be fully rolled back; it will be recovered "
                        "on the next start."
                    ) from None
                if rolled_back:
                    raise RestoreError(
                        f"Could not restore {label} ({exc}). Nothing was changed."
                    ) from exc
                raise RestoreError(
                    f"Restore of {label} failed ({exc}) and could not be fully rolled back; it will "
                    "be recovered automatically on the next start."
                ) from exc
        try:
            _cleanup_committed(config, journal)
        except OSError:
            pass  # the journal is committed; the next start finishes the cleanup
        config.tighten_permissions()
        bundle_final_path = (
            config.backups_dir / "pre-restore" / bundle_final_name
            if bundle_planned and bundle_final_name
            else None
        )
        try:
            conn = sqlite3.connect(str(config.db_path))
            try:
                problems = integrity_problems(conn)
                restored_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            finally:
                conn.close()
        except sqlite3.DatabaseError as exc:
            raise RestoreError(
                f"The restored database could not be opened ({exc})."
            ) from exc
        if problems:
            raise RestoreError(
                f"The restored database failed its integrity check: {'; '.join(problems)}."
            )
        return AtomicRestoreResult(
            source=Path(source),
            source_version=source_version,
            restored_version=restored_version,
            saved_current=bundle_final_path,
            saved_current_verified=bundle_verified if bundle_planned else False,
            master_key_restored=state.config_files.get("master.key") is not None,
            statements_restored=len(imports),
            config_restored=state.config_files.get("config.toml") is not None,
            saved_master_key=(
                bundle_final_path / "master.key"
                if bundle_final_path is not None and (bundle_final_path / "master.key").exists()
                else None
            ),
            saved_config=(
                bundle_final_path / "config.toml"
                if bundle_final_path is not None and (bundle_final_path / "config.toml").exists()
                else None
            ),
        )


def read_bundle_state(bundle_dir: Path, label: str) -> StateToInstall:
    """Read a pre-restore bundle folder (database, key, config and statements) into memory."""
    if not bundle_dir.is_dir():
        raise RestoreError(f"Restore bundle {bundle_dir} is not a folder. Nothing was changed.")
    db_file = bundle_dir / "chavanni.db"
    if not db_file.is_file() or db_file.is_symlink():
        raise RestoreError(
            f"Restore bundle {bundle_dir} has no regular chavanni.db. Nothing was changed."
        )
    try:
        db_bytes = db_file.read_bytes()
    except OSError as exc:
        raise RestoreError(
            f"Could not read {db_file} ({exc}). Nothing was changed."
        ) from exc
    config_files: dict[str, bytes | None] = {}
    for name in MANAGED_CONFIG_FILES:
        path = bundle_dir / name
        if path.is_symlink():
            raise RestoreError(
                f"Restore bundle {bundle_dir} contains a symbolic link {name}. Nothing was changed."
            )
        if path.is_file():
            config_files[name] = path.read_bytes()
        else:
            config_files[name] = None
    imports: dict[str, bytes] = {}
    imports_dir = bundle_dir / "imports"
    if imports_dir.exists():
        if imports_dir.is_symlink() or not imports_dir.is_dir():
            raise RestoreError(
                f"Restore bundle {bundle_dir} has an invalid imports entry. Nothing was changed."
            )
        for dirpath, dirnames, filenames in os.walk(imports_dir, followlinks=False):
            base = Path(dirpath)
            for dname in list(dirnames):
                if (base / dname).is_symlink():
                    raise RestoreError(
                        "The restore bundle contains a symbolic link in imports; refused. "
                        "Nothing was changed."
                    )
            for fname in filenames:
                p = base / fname
                if p.is_symlink() or not p.is_file():
                    raise RestoreError(
                        "The restore bundle contains a link or special file in imports; refused. "
                        "Nothing was changed."
                    )
                rel = str(p.relative_to(imports_dir)).replace(os.sep, "/")
                imports[safe_import_relpath(rel)] = p.read_bytes()
    return StateToInstall(db_bytes=db_bytes, imports=imports, config_files=config_files)


def restore_bundle_atomically(
    config: Config,
    source: Path,
    *,
    _step_hook: Callable[[str], None] | None = None,
) -> AtomicRestoreResult:
    state = read_bundle_state(source, str(source))
    return install_state_atomically(
        config,
        state,
        source=source,
        allow_overwrite=True,
        _step_hook=_step_hook,
    )


__all__ = [
    "JOURNAL_FORMAT",
    "MANAGED_CONFIG_FILES",
    "RESTORE_JOURNAL_FILENAME",
    "AtomicRestoreResult",
    "StateToInstall",
    "install_state_atomically",
    "read_bundle_state",
    "recover_restore_journal",
    "restore_bundle_atomically",
    "safe_import_relpath",
    "validate_db_bytes",
]
