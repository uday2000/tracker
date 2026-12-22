"""Private file permissions for everything Chavanni stores (issues #31 and #73).

The database, raw statements, backups, lock files and config hold a household's financial data, so
only the user running the app may read them: folders are 0700 and files 0600 when Chavanni creates
them.

Fixing up what already exists is deliberately gentler than creating: it only *clears the group and
other bits* (`mode & ~0o077`) and leaves the owner's bits as they were, so a file that is
executable by its owner stays executable and a read-only file stays read-only. It also only touches
paths Chavanni owns: the data and config folders themselves, the database and its `-wal`/`-shm`
files, `config.toml`, `master.key`, and everything under `imports/`, `backups/` and `locks/`. A
`CHAVANNI_CONFIG_DIR` or `CHAVANNI_DATA_DIR` that points at a shared folder such as `~/.config` has
its own mode tightened but none of its other files or sub-folders changed. A file owned by another
user is reported, never chmod-ed.

Three layers keep that true:

- every CLI command tightens the process umask to 077 first (`restrict_process_umask`), so files
  that any code creates, such as the raw statement `commit_import` writes, start out private;
- code that creates files or folders itself uses `ensure_private_dir` / `private_file` instead of
  relying on the umask, and the migration runner, backups and restore finish with a fix-up pass;
- `harden_owned_paths` (and `harden_permissions` for a single Chavanni-owned tree) clears the group
  and other bits on what is looser, which repairs databases, backups and raw statements that have
  wider modes. `Config.ensure_dirs()` runs it at every startup, and so does `create_app()`, so it
  also happens when the app is served by something other than the CLI. Failures (for example a file
  owned by another user) are returned as warnings and logged; they never stop the app.
"""

from __future__ import annotations

import errno
import logging
import os
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import IO

PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
PRIVATE_UMASK = 0o077
_GROUP_OTHER = 0o077
_DB_SIDECARS = ("-wal", "-shm", "-journal")

log = logging.getLogger(__name__)


def restrict_process_umask() -> int:
    """Make everything this process creates private to the user. Returns the previous umask."""
    return os.umask(PRIVATE_UMASK)


def ensure_private_dir(path: Path) -> None:
    """Create `path` (and missing parents) as 0700 and clear group/other access if it already exists.

    Only the leaf is changed; parents created on the way keep the default mode, because they may be
    shared locations such as `~/.local/share`.
    """
    path.mkdir(mode=PRIVATE_DIR_MODE, parents=True, exist_ok=True)
    _tighten(path)


def private_file(path: Path) -> None:
    """Clear group/other access on an existing file (no-op if it is missing or already private)."""
    if path.is_file() and not path.is_symlink():
        _tighten(path)


def open_private_lock_file(path: Path, mode: str = "a") -> IO[str]:
    """Open a lock file for `flock`, creating it as 0600 and clearing group/other access on an old one."""
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if mode == "w" else os.O_APPEND)
    fd = os.open(path, flags, PRIVATE_FILE_MODE)
    try:
        _tighten_fd(fd)
    except OSError as exc:
        log.warning("Could not make %s private (%s).", path, exc.strerror or exc)
    return os.fdopen(fd, mode)


def _tighten_fd(fd: int) -> None:
    # Windows uses inherited NTFS ACLs rather than POSIX mode bits. Keep the data
    # under the current user's profile and let Windows enforce those ACLs.
    if os.name == "nt":
        return
    st = os.fstat(fd)
    mode = stat.S_IMODE(st.st_mode)
    if mode & _GROUP_OTHER:
        _require_owner(st)
        os.fchmod(fd, mode & ~_GROUP_OTHER)


def database_files(db_path: Path) -> list[Path]:
    """A SQLite database file and the `-wal`, `-shm` and `-journal` files that sit beside it."""
    return [db_path, *(db_path.with_name(db_path.name + suffix) for suffix in _DB_SIDECARS)]


def private_database_files(db_path: Path) -> None:
    """Clear group/other access on a SQLite database and its `-wal`, `-shm` and `-journal` files."""
    for f in database_files(db_path):
        private_file(f)


def _effective_uid() -> int:
    return os.geteuid()


def _require_owner(st: os.stat_result) -> None:
    if st.st_uid != _effective_uid():
        raise PermissionError(errno.EPERM, "owned by another user")


def _tighten(path: Path) -> None:
    """Clear POSIX group/other bits; Windows relies on the containing folder's NTFS ACLs.

    Raises OSError on POSIX if tightening is needed but not possible, including for a path
    owned by someone else. Windows does not expose equivalent POSIX ownership/mode semantics.
    """
    if os.name == "nt":
        return
    st = path.stat()
    current = stat.S_IMODE(st.st_mode)
    if current & _GROUP_OTHER:
        _require_owner(st)
        os.chmod(path, current & ~_GROUP_OTHER)


def harden_permissions(*roots: Path) -> list[str]:
    """Clear group/other access on each root folder and everything under it.

    Only for trees Chavanni owns (`imports/`, `backups/`, `locks/`). Use `harden_owned_paths` for
    the data and config folders, which may be shared with other programs. Symbolic links are
    skipped, not followed. Returns one human-readable warning per path that could not be changed;
    each is also logged. Never raises for a file-system problem.
    """
    return harden_owned_paths(trees=roots)


def harden_owned_paths(
    *,
    dirs: Sequence[Path] = (),
    files: Sequence[Path] = (),
    trees: Sequence[Path] = (),
    skip: Sequence[Path] = (),
) -> list[str]:
    """Clear group/other access on exactly the paths given, and nothing else.

    `dirs` and `files` are changed individually; each `tree` is walked, folders and files alike.
    Missing paths and symbolic links are skipped. Returns one warning per path that could not be
    changed (also logged); never raises for a file-system problem.
    """
    warnings: list[str] = []
    skip_set = {Path(p) for p in skip}

    def fix(path: Path) -> None:
        if path in skip_set:
            return
        try:
            _tighten(path)
        except FileNotFoundError:
            pass  # removed by another process meanwhile
        except OSError as exc:
            want = "700" if path.is_dir() else "600"
            msg = (
                f"Could not make {path} private ({exc.strerror or exc}). Other users on this machine "
                f"may be able to read it. Fix it with: chmod {want} {path}"
            )
            warnings.append(msg)
            log.warning(msg)

    for d in dirs:
        if d.is_dir() and not d.is_symlink():
            fix(d)
    for f in files:
        if f.is_file() and not f.is_symlink():
            fix(f)
    for root in trees:
        if not root.is_dir() or root.is_symlink():
            continue
        fix(root)
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            base = Path(dirpath)
            for name in dirnames:
                p = base / name
                if not p.is_symlink():
                    fix(p)
            for name in filenames:
                p = base / name
                if not p.is_symlink():
                    fix(p)
    return warnings
