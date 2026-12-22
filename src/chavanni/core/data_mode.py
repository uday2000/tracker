"""Real versus sample data sets (issue #36).

The real installation lives at the configured data/config folders. Sample data is a disposable
database with its own imports, backups, locks and master key under `<data_dir>/sample/`. Which one
the web app shows is decided by `<data_dir>/active-mode`, a small file outside both databases, so
the choice cannot be confused with a ledger setting and survives a restart. Sign-in, passkeys,
sessions and recovery always stay in the real installation.

Requests pin the mode they started in; switching modes waits for in-flight sample requests to
finish before the sample folder is removed. MCP and the CLI use the real installation unless an
explicit option tells them to use sample data.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import threading
from dataclasses import dataclass, replace
from pathlib import Path

from chavanni.core.config import Config
from chavanni.core.db.connect import SCHEMA_VERSION, connect_rw
from chavanni.core.db.migrate import inspect_database, migrate
from chavanni.core.ledger.cache import LedgerCache
from chavanni.core.permissions import PRIVATE_FILE_MODE, ensure_private_dir

log = logging.getLogger(__name__)

ACTIVE_MODE_FILENAME = "active-mode"
SAMPLE_DIRNAME = "sample"
SAMPLE_DB_FILENAME = "chavanni.db"
SAMPLE_MARKER_FILENAME = ".chavanni-sample"
SAMPLE_MARKER_CONTENT = (
    "chavanni sample data; created by the app; safe to delete by leaving sample mode\n"
)
DATA_MODE_HEADER = "X-Chavanni-Data-Mode"
VALID_MODES = ("real", "sample")


class DataModeError(RuntimeError):
    """Raised when the sample data set cannot be created, switched or removed safely."""


class DataModeConflict(DataModeError):
    """A write declared a different data set from the one the request was pinned to."""


def active_mode_path(config: Config) -> Path:
    return config.data_dir / ACTIVE_MODE_FILENAME


def read_active_mode(config: Config) -> str:
    """The mode saved outside both ledgers; a missing, unreadable or damaged path means real data."""
    path = active_mode_path(config)
    try:
        if path.is_symlink() or not path.is_file():
            return "real"
        mode = path.read_bytes().decode("utf-8", errors="strict").strip().lower()
    except (OSError, UnicodeDecodeError):
        return "real"
    return mode if mode in VALID_MODES else "real"


def _check_active_mode_target(config: Config) -> Path:
    """Refuse an active-mode path that is not a plain file (or a missing path)."""
    path = active_mode_path(config)
    try:
        exists = path.exists() or path.is_symlink()
        is_file = path.is_file() and not path.is_symlink()
    except OSError as exc:
        raise DataModeError(
            f"Cannot use {path} as the active data mode file ({exc}). Nothing was changed."
        ) from exc
    if exists and not is_file:
        raise DataModeError(
            f"Cannot use {path} as the active data mode file: it is in the way and was not "
            "created by Chavanni. Move it aside; nothing was deleted."
        )
    return path


def write_active_mode(config: Config, mode: str) -> None:
    """Atomically save the active web data mode in the data folder (never inside a database)."""
    if mode not in VALID_MODES:
        raise DataModeError(f"Unknown data mode '{mode}'.")
    if config.sample_mode:
        raise DataModeError("The active-mode file belongs to the real installation, not sample data.")
    path = _check_active_mode_target(config)
    tmp = config.data_dir / f".{ACTIVE_MODE_FILENAME}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        ensure_private_dir(config.data_dir)
        fd = os.open(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0),
            PRIVATE_FILE_MODE,
        )
        try:
            os.write(fd, (mode + "\n").encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise DataModeError(
            f"Could not save the active data mode in {path} ({exc}). Nothing was changed."
        ) from exc


def sample_data_dir(config: Config) -> Path:
    if config.sample_mode:
        return config.data_dir
    return config.data_dir / SAMPLE_DIRNAME


def sample_config(config: Config) -> Config:
    """The derived Config for the disposable sample data set, with its own folders and key."""
    if config.sample_mode:
        return config
    sdir = config.data_dir / SAMPLE_DIRNAME
    return replace(
        config,
        data_dir=sdir,
        config_dir=sdir / "config",
        db_path=sdir / SAMPLE_DB_FILENAME,
        imports_dir=sdir / "imports",
        backups_dir=sdir / "backups",
        locks_dir=sdir / "locks",
        sample_mode=True,
    )


def is_sample_config(config: Config) -> bool:
    return bool(config.sample_mode)


def guard_sample_write(config: Config, path: Path) -> Path:
    """The one guard for files written by sample mode: every file must stay under <data>/sample."""
    target = Path(path).expanduser()
    if not config.sample_mode:
        return target
    try:
        root = config.data_dir.resolve()
        resolved = target.resolve()
    except OSError as exc:
        raise DataModeError(f"Not available with sample data: cannot resolve {target} ({exc}).") from exc
    if resolved != root and not resolved.is_relative_to(root):
        raise DataModeError(
            f"Not available with sample data: cannot write to {target} outside {root}."
        )
    return target


def _sample_marker_state(sdir: Path) -> str:
    """The app's marker file: complete, partial (empty/half-written by the app) or foreign."""
    marker = sdir / SAMPLE_MARKER_FILENAME
    try:
        if marker.is_symlink():
            return "foreign"
        if not marker.exists():
            return "missing"
        if not marker.is_file():
            return "foreign"
        text = marker.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return "foreign"
    if text == SAMPLE_MARKER_CONTENT:
        return "complete"
    if SAMPLE_MARKER_CONTENT.startswith(text):
        return "partial"
    return "foreign"


def _sample_marker_ok(sdir: Path) -> bool:
    return _sample_marker_state(sdir) == "complete"


_SAMPLE_MARKER_TMP_RE = re.compile(
    rf"^\.{re.escape(SAMPLE_MARKER_FILENAME)}\.\d+\.\d+\.tmp$"
)


def _is_own_marker_temp(path: Path) -> bool:
    """A marker temp file this app wrote before an interrupted write.

    Its name is the app's temp pattern and its content is empty or a prefix of the marker, so a
    write that stopped halfway is still recognised. A file with any other content is foreign.
    """
    try:
        if path.is_symlink() or not path.is_file() or not _SAMPLE_MARKER_TMP_RE.match(path.name):
            return False
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return SAMPLE_MARKER_CONTENT.startswith(text)


def _folder_is_empty(path: Path) -> bool:
    try:
        return path.is_dir() and not path.is_symlink() and next(path.iterdir(), None) is None
    except OSError:
        return False


def _sample_folder_is_ours(sdir: Path) -> bool:
    """Whether the sample folder is safe to rebuild/delete as this app's own.

    A complete marker owns the folder as before. An empty or half-written marker owns it only
    when nothing else is there except this app's own marker temp files: if anything else is
    present we cannot be certain the app made it, so it is refused and never touched.
    """
    state = _sample_marker_state(sdir)
    if state == "complete":
        return True
    try:
        entries = list(sdir.iterdir())
    except OSError:
        return False
    if not entries:
        return True
    if state == "partial":
        return all(
            entry.name == SAMPLE_MARKER_FILENAME or _is_own_marker_temp(entry)
            for entry in entries
        )
    return all(_is_own_marker_temp(entry) for entry in entries)


def _offending_sample_entry(sdir: Path) -> Path:
    """The file that made us refuse a sample folder, to name it in the message."""
    if _sample_marker_state(sdir) == "foreign":
        return sdir / SAMPLE_MARKER_FILENAME
    try:
        entries = sorted(sdir.iterdir(), key=lambda p: p.name)
    except OSError:
        return sdir
    for entry in entries:
        if entry.name == SAMPLE_MARKER_FILENAME:
            continue
        if _is_own_marker_temp(entry):
            continue
        return entry
    marker = sdir / SAMPLE_MARKER_FILENAME
    return marker if marker.exists() or marker.is_symlink() else entries[0]


def _write_sample_marker(sdir: Path) -> None:
    ensure_private_dir(sdir)
    marker = sdir / SAMPLE_MARKER_FILENAME
    tmp = sdir / f".{SAMPLE_MARKER_FILENAME}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        fd = os.open(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0),
            PRIVATE_FILE_MODE,
        )
        try:
            os.write(fd, SAMPLE_MARKER_CONTENT.encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, marker)
    except OSError:
        try:
            if _is_own_marker_temp(tmp):
                tmp.unlink()
        except OSError:
            pass
        raise


def _check_sample_folder_for_creation(config: Config) -> Path:
    sdir = config.data_dir / SAMPLE_DIRNAME
    if not sdir.exists() and not sdir.is_symlink():
        return sdir
    try:
        parent = config.data_dir.resolve()
        resolved = sdir.resolve()
    except OSError as exc:
        raise DataModeError(
            f"Could not check the sample data folder {sdir} ({exc}). Nothing was deleted."
        ) from exc
    if sdir.is_symlink() or resolved.parent != parent or resolved.name != SAMPLE_DIRNAME:
        raise DataModeError(
            f"Cannot enter sample mode: {sdir} is not the sample data folder. Nothing was deleted."
        )
    if not sdir.is_dir():
        raise DataModeError(
            f"Cannot enter sample mode: {sdir} is in the way and was not created by Chavanni. "
            "Move it aside; nothing was deleted."
        )
    if _sample_folder_is_ours(sdir) or _folder_is_empty(sdir):
        return sdir
    offending = _offending_sample_entry(sdir)
    raise DataModeError(
        f"Cannot enter sample mode: {sdir} already exists and has no Chavanni sample marker "
        f"it can use ({SAMPLE_MARKER_FILENAME}); {offending} is in the way. Chavanni can't tell "
        "whether that file is its own, so it left everything as it was. Move it aside yourself "
        "if you no longer need it."
    )


def _drop_sample_folder(config: Config) -> None:
    """Remove only `<data_dir>/sample` when the app made it, and never follow a symlink."""
    if config.sample_mode:
        raise DataModeError("Refusing to remove the active config folder as a sample folder.")
    sdir = config.data_dir / SAMPLE_DIRNAME
    try:
        parent = config.data_dir.resolve()
        resolved = sdir.resolve()
    except OSError as exc:
        raise DataModeError(f"Could not check the sample data folder ({exc}).") from exc
    if sdir.is_symlink() or resolved.parent != parent or sdir.name != SAMPLE_DIRNAME:
        if sdir.exists() or sdir.is_symlink():
            raise DataModeError(f"Refusing to remove {sdir}: it is not the sample data folder.")
        return
    if not sdir.exists():
        return
    if not sdir.is_dir():
        raise DataModeError(f"Refusing to remove {sdir}: it is not a sample data folder.")
    if not _sample_folder_is_ours(sdir) and not _folder_is_empty(sdir):
        offending = _offending_sample_entry(sdir)
        raise DataModeError(
            f"Refusing to delete {sdir}: it has no Chavanni sample marker it can use "
            f"({SAMPLE_MARKER_FILENAME}); {offending} is in the way. Chavanni can't tell "
            "whether that file is its own, so it left everything as it was. Move it aside if "
            "you no longer need it."
        )
    shutil.rmtree(sdir)


def drop_sample_database(config: Config) -> None:
    """Delete the sample database and every derived sample file, only when the app made it."""
    _drop_sample_folder(config)


def _sample_is_usable(config: Config) -> bool:
    cfg = sample_config(config)
    if not _sample_marker_ok(cfg.data_dir):
        return False
    try:
        state = inspect_database(cfg.db_path)
    except Exception:
        return False
    if not state.exists or state.is_new or state.version != SCHEMA_VERSION:
        return False
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(cfg.db_path))
        problems = conn.execute("PRAGMA integrity_check(1)").fetchone()[0]
        has_ledger = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger_events'"
            ).fetchone()
            is not None
        )
        return str(problems) == "ok" and has_ledger
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            conn.close()


def ensure_sample_database(config: Config, *, fresh: bool = False) -> Config:
    """Create a fresh seeded sample database, or keep a valid existing one.

    Only ever writes inside `<data_dir>/sample/`; the real database, backups and imports are never
    touched. A non-empty folder without the app's marker is refused and never deleted.
    """
    real_cfg = config if not config.sample_mode else replace(
        config, data_dir=config.data_dir.parent, sample_mode=False
    )
    cfg = sample_config(real_cfg)
    if not fresh and _sample_is_usable(real_cfg):
        cfg.ensure_dirs()
        return cfg
    _check_sample_folder_for_creation(real_cfg)
    _drop_sample_folder(real_cfg)
    try:
        # Write the marker before any subfolder, so a crash in between leaves a folder the app
        # recognises as its own and can rebuild, not an unmarked folder it has to refuse.
        _write_sample_marker(real_cfg.data_dir / SAMPLE_DIRNAME)
        cfg.ensure_dirs()
        migrate(cfg.db_path)
        from chavanni.core.seed_demo import seed_demo_data

        conn = connect_rw(cfg.db_path)
        try:
            seed_demo_data(conn)
        finally:
            conn.close()
    except Exception:
        try:
            _drop_sample_folder(real_cfg)
        except Exception:
            pass
        raise
    return cfg


@dataclass(frozen=True, slots=True)
class DataContext:
    """One request's pinned view of the active data set."""

    mode: str
    config: Config
    ledger_cache: LedgerCache
    generation: int


class DataModeController:
    """Process-wide mode state with request pinning and a safe switch/drop handshake."""

    def __init__(
        self, real_config: Config, real_cache: LedgerCache, *, prepare_sample: bool = True
    ) -> None:
        self.real_config = real_config
        self.real_cache = real_cache
        self._cond = threading.Condition()
        self._mode = read_active_mode(real_config)
        self._generation = 0
        self._active = {"real": 0, "sample": 0}
        self._switching = False
        self._sample_cache: LedgerCache | None = None
        if self._mode == "sample" and prepare_sample:
            try:
                ensure_sample_database(real_config)
            except Exception:
                log.exception("Could not prepare sample data; switching back to real data")
                write_active_mode(real_config, "real")
                self._mode = "real"

    def current_mode(self) -> str:
        with self._cond:
            return self._mode

    def current_generation(self) -> int:
        with self._cond:
            return self._generation

    def _cache_for(self, mode: str) -> LedgerCache:
        if mode != "sample":
            return self.real_cache
        if self._sample_cache is None:
            self._sample_cache = LedgerCache(sample_config(self.real_config).db_path)
        return self._sample_cache

    def current_config(self) -> Config:
        with self._cond:
            return sample_config(self.real_config) if self._mode == "sample" else self.real_config

    def current_cache(self) -> LedgerCache:
        with self._cond:
            return self._cache_for(self._mode)

    def pin(
        self, declared_mode: str | None = None, *, is_write: bool = False
    ) -> DataContext:
        with self._cond:
            mode = self._mode
            declared = (declared_mode or "").strip().lower()
            if declared not in VALID_MODES:
                declared = None
            if declared is not None and declared != mode:
                raise DataModeConflict(
                    "The data changed in another tab or window. Reload the page to continue."
                )
            if is_write and declared is None and mode != "real":
                # A write without the header counts as a real-data write, so it is refused
                # while the app is showing sample data.
                raise DataModeConflict(
                    "The data changed in another tab or window. Reload the page to continue."
                )
            cfg = sample_config(self.real_config) if mode == "sample" else self.real_config
            cache = self._cache_for(mode)
            self._active[mode] += 1
            return DataContext(mode, cfg, cache, self._generation)

    def unpin(self, ctx: DataContext) -> None:
        with self._cond:
            self._active[ctx.mode] = max(0, self._active[ctx.mode] - 1)
            self._cond.notify_all()

    def enter_sample(self) -> str:
        with self._cond:
            while self._switching:
                self._cond.wait()
            if self._mode == "sample":
                return "sample"
            self._switching = True
        try:
            # Check the mode file before creating the sample folder, so a folder named
            # active-mode is refused with a clear 400 and no sample folder is left behind.
            _check_active_mode_target(self.real_config)
            ensure_sample_database(self.real_config, fresh=True)
            try:
                with self._cond:
                    write_active_mode(self.real_config, "sample")
                    self._mode = "sample"
                    self._generation += 1
                    self._sample_cache = LedgerCache(
                        sample_config(self.real_config).db_path
                    )
            except Exception:
                try:
                    _drop_sample_folder(self.real_config)
                except Exception:
                    pass
                raise
            return "sample"
        finally:
            with self._cond:
                self._switching = False
                self._cond.notify_all()

    def leave_sample(self) -> str:
        with self._cond:
            while self._switching:
                self._cond.wait()
            if self._mode != "sample":
                return "real"
            self._switching = True
            try:
                # New requests see real data immediately; existing sample requests keep their pin.
                write_active_mode(self.real_config, "real")
                self._mode = "real"
                self._generation += 1
                self._cond.notify_all()
                while self._active["sample"] > 0:
                    self._cond.wait()
                cache = self._sample_cache
                self._sample_cache = None
            except Exception:
                with self._cond:
                    self._switching = False
                    self._cond.notify_all()
                raise
        try:
            if cache is not None:
                cache.close()
            drop_sample_database(self.real_config)
            return "real"
        finally:
            with self._cond:
                self._switching = False
                self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            cache = self._sample_cache
            self._sample_cache = None
        if cache is not None:
            cache.close()
