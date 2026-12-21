"""Chavanni CLI entry point using stdlib argparse."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import sqlite3
import sys
import warnings
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path

import httpx
import uvicorn

from chavanni.core.clock import now_utc, to_ist_date
from chavanni.core.config import Config, ConfigError
from chavanni.core.data_mode import DataModeError
from chavanni.core.db.backup import BackupError
from chavanni.core.db.connect import (
    SCHEMA_VERSION,
    DatabaseNeedsRecoveryError,
    SchemaVersionError,
    connect_rw,
    run_read_only,
)
from chavanni.core.db.full_backup import (
    PassphraseError,
    create_full_backup_file,
    is_encrypted_full_backup_file,
    restore_full_backup,
)
from chavanni.core.db.migrate import (
    PRE_MIGRATION_DIRNAME,
    DatabaseInspection,
    MigrationError,
    inspect_database,
    migrate,
    recover_hot_journal,
)
from chavanni.core.db.restore import (
    DatabaseInUseError,
    RestoreError,
    database_access_lock,
    restore_database,
)
from chavanni.core.feeds import immediate as import_prices
from chavanni.core.ingest.models import CommitBlockedError, IngestionError
from chavanni.core.ingest.pipeline import commit_import, preview_import_with_auto_unlock
from chavanni.core.ingest.pipeline.common import commit_blockers
from chavanni.core.jobs import JOBS, run_job
from chavanni.core.log_redaction import redact_text, redact_text_keep_example, uvicorn_log_config
from chavanni.core.permissions import harden_permissions, restrict_process_umask
from chavanni.core.secrets import list_secret_names, mask_pan, set_secret
from chavanni.core.seed_demo import seed_demo_data
from chavanni.core.settings import (
    MCP_TOKEN_MAX_DAYS,
    create_mcp_token,
    list_mcp_tokens,
    revoke_mcp_token,
)
from chavanni.mcp.server import run_mcp_http, run_mcp_stdio
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, issue_bootstrap_token


def _port_number(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("the port must be a whole number between 1 and 65535") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("the port must be between 1 and 65535")
    return port



def main(argv: list[str] | None = None) -> None:
    # Everything this process creates (the raw statement `import` saves, WAL files, lock files) is
    # readable only by this user, whatever the shell's umask is.
    restrict_process_umask()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_sample = "--sample" in raw_argv
    clean_argv = [arg for arg in raw_argv if arg != "--sample"]
    parser = argparse.ArgumentParser(prog="chavanni", description="Chavanni portfolio & tax workbench")
    parser.add_argument(
        "--sample",
        action="store_true",
        help="Use the sample data set instead of the real installation (where supported)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_migrate = sub.add_parser("migrate", help="Apply SQLite schema migrations and enable WAL mode")
    p_migrate.add_argument(
        "--yes",
        action="store_true",
        help="Upgrade an existing database without asking for confirmation (for scripts)",
    )

    p_web = sub.add_parser("web", help="Run FastAPI web workbench server")
    p_web.add_argument("--host", default="127.0.0.1")
    p_web.add_argument("--port", type=_port_number, default=8765)
    p_web.add_argument(
        "--forwarded-allow-ips",
        default=os.environ.get("CHAVANNI_FORWARDED_ALLOW_IPS", "127.0.0.1"),
        help="Trusted reverse-proxy IPs for X-Forwarded-* headers (or CHAVANNI_FORWARDED_ALLOW_IPS)",
    )

    p_mcp = sub.add_parser("mcp", help="Run read-only MCP server (stdio by default, or --http)")
    p_mcp.add_argument("--http", action="store_true", help="Serve Streamable HTTP MCP over network")
    p_mcp.add_argument(
        "--host",
        default="127.0.0.1",
        help="Address to bind (default 127.0.0.1). Plain HTTP: use a TLS reverse proxy for anything else",
    )
    p_mcp.add_argument("--port", type=_port_number, default=8766)

    p_tok = sub.add_parser("mcp-token", help="Manage Bearer tokens for network MCP")
    tok_sub = p_tok.add_subparsers(dest="tok_cmd", required=True)
    p_tok_c = tok_sub.add_parser("create", help="Create a new MCP Bearer token")
    p_tok_c.add_argument("--label", default="Remote AI Agent")
    p_tok_exp = p_tok_c.add_mutually_exclusive_group()
    p_tok_exp.add_argument(
        "--expires-in-days",
        type=int,
        default=90,
        help=f"Days until the token stops working, 1 to {MCP_TOKEN_MAX_DAYS} (default 90)",
    )
    p_tok_exp.add_argument(
        "--no-expiry", action="store_true", help="Create a token that never expires"
    )
    p_tok_c.add_argument(
        "--pan-id",
        action="append",
        default=None,
        metavar="PAN_ID",
        help="Limit the token to this PAN, by its opaque pan_id (list them with `chavanni pans`); repeat for several",
    )
    tok_sub.add_parser("list", help="List MCP Bearer tokens")
    p_tok_r = tok_sub.add_parser("revoke", help="Revoke an MCP Bearer token by ID")
    p_tok_r.add_argument("token_id", type=int)

    sub.add_parser("pans", help="List each PAN's label, opaque pan_id and masked PAN (for mcp-token --pan-id)")

    p_run = sub.add_parser("run", help="Execute a background sync or backup job")
    p_run.add_argument("job", choices=sorted(JOBS.keys()))


    p_imp = sub.add_parser("import", help="Preview or commit a statement file")
    p_imp.add_argument("file", type=Path)
    p_imp.add_argument("--source", default=None)
    p_imp.add_argument("--password", default=None)
    p_imp.add_argument("--pan", default=None, help="PAN confirmation for unconfirmed accounts")
    p_imp.add_argument("--include-conflicts", action="store_true")
    p_imp.add_argument(
        "--unmatched-depository",
        choices=("add", "skip"),
        help=(
            "What to do with every (PAN, instrument) group of CDSL rows that no broker trade "
            "explains (off-market transfers, IPO allotments, bonus, sales). Applies to every "
            "group in the file. There is no default: the import is refused until you choose."
        ),
    )
    p_imp.add_argument("--force-reparse", action="store_true")
    p_imp.add_argument("--commit", action="store_true")

    p_sec = sub.add_parser("secret", help="Manage encrypted secrets")
    sec_sub = p_sec.add_subparsers(dest="secret_cmd", required=True)
    p_sec_set = sec_sub.add_parser("set", help="Set a secret value from interactive prompt")
    p_sec_set.add_argument("name")
    sec_sub.add_parser("list", help="List stored secret names")

    p_auth = sub.add_parser("auth", help="Passkey bootstrap & session management")
    auth_sub = p_auth.add_subparsers(dest="auth_cmd", required=True)
    auth_sub.add_parser("bootstrap", help="Issue a 15-minute passkey registration token")
    auth_sub.add_parser("create-session", help="Create a local full session ID (for QA/automation)")

    p_oa = sub.add_parser("export-openapi", help="Write FastAPI OpenAPI JSON schema")
    p_oa.add_argument("--output", type=Path, required=True)

    sub.add_parser("seed-demo", help="Seed realistic 2-PAN Indian family demo portfolio")

    p_restore = sub.add_parser(
        "restore",
        help=(
            "Replace the database with a backup file (checked first; the current database is saved). "
            "An encrypted full backup asks for its passphrase."
        ),
    )
    p_restore.add_argument(
        "file", type=Path, help="Backup .db file, e.g. from backups/daily/, or an encrypted full backup"
    )
    p_restore.add_argument(
        "--yes",
        action="store_true",
        help="Overwrite existing data when restoring an encrypted full backup (the old data is saved first)",
    )

    p_full_backup = sub.add_parser(
        "backup-encrypted",
        aliases=["backup-full"],
        help=(
            "Write one complete passphrase-protected backup (database, master key, config and raw "
            "statements); the passphrase is prompted for or read from stdin"
        ),
    )
    p_full_backup.add_argument("file", type=Path, help="Destination file for the encrypted backup")
    p_full_backup.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace the destination file if it already exists",
    )

    args = parser.parse_args((["--sample"] if want_sample else []) + clean_argv)
    try:
        if args.command == "export-openapi":
            cfg = Config.load()
        else:
            # Resolve the paths without reading config.toml first: a killed restore may have left a
            # damaged config.toml from the backup in place, and the undo must run before it is read.
            from chavanni.core.db.atomic_restore import recover_restore_journal

            cfg = Config.load_paths()
            recover_restore_journal(cfg)
            cfg = Config.load()  # the recovery may have put another config.toml in place
    except (RestoreError, ConfigError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    if args.sample:
        if args.command in ("auth", "mcp-token"):
            print(
                "Error: sign-in, sessions, recovery and MCP tokens belong to the real installation; "
                "--sample cannot be used with this command.",
                file=sys.stderr,
            )
            raise SystemExit(1)
        if args.command in ("web", "migrate", "export-openapi"):
            print(
                f"Error: --sample cannot be used with `chavanni {args.command}`. "
                "Use it with data commands such as pans, import, run, secret, mcp, restore and backup.",
                file=sys.stderr,
            )
            raise SystemExit(1)
        from chavanni.core.data_mode import (
            SAMPLE_MARKER_FILENAME,
            DataModeError,
            ensure_sample_database,
            sample_config,
        )

        scfg = sample_config(cfg)
        wants_existing_only = (
            args.command in ("pans", "mcp")
            or (args.command == "secret" and getattr(args, "secret_cmd", None) == "list")
        )
        sample_ready = (
            (scfg.data_dir / SAMPLE_MARKER_FILENAME).is_file() and scfg.db_path.is_file()
        )
        if wants_existing_only and not sample_ready:
            print(
                "No sample data yet. Open the app and choose Explore with sample data first; "
                "nothing was created.",
                file=sys.stderr,
            )
            raise SystemExit(1)
        if not wants_existing_only:
            try:
                ensure_sample_database(cfg, fresh=False)
            except DataModeError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                raise SystemExit(1) from exc
        cfg = scfg

    if args.command == "restore":
        _print_data_source(cfg)
        if is_encrypted_full_backup_file(args.file):
            _restore_full(cfg, args.file, allow_overwrite=args.yes)
        else:
            _restore(cfg, args.file)
        return
    if args.command == "export-openapi":
        _run_command(args, cfg)
        return
    if args.command == "migrate":
        # `_run_migrate` takes the shared lock only after its refusals and confirmation prompt.
        try:
            _run_migrate(args, cfg)
        except (
            MigrationError,
            SchemaVersionError,
            DatabaseInUseError,
            DatabaseNeedsRecoveryError,
        ) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        return
    if args.command == "pans" or _is_readonly_listing(args):
        # Read-only listings must not create lock folders or files, even when the data folder is
        # missing. They never take the shared database lock and refuse a missing database first.
        try:
            _require_existing_database(cfg)
            _run_command(args, cfg)
        except (
            MigrationError,
            SchemaVersionError,
            DatabaseNeedsRecoveryError,
            sqlite3.Error,
        ) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        return

    # Commands that are not a long-running service never upgrade an existing database. Check the
    # schema read-only before taking the lock, so a refusal creates no lock file, migration backup
    # or other change.
    initial_state: DatabaseInspection | None = None
    if args.command not in _UPGRADE_COMMANDS:
        try:
            initial_state = _refuse_an_existing_older_schema(cfg)
        except (MigrationError, SchemaVersionError, DatabaseNeedsRecoveryError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc

    # Every other command may open the database: hold the shared lock so `restore` cannot swap the
    # file underneath it, and so this command does not start while a restore is running.
    with ExitStack() as stack:
        try:
            stack.enter_context(database_access_lock(cfg))
        except DatabaseInUseError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        try:
            _run_command(args, cfg, initial_state)
        except (
            MigrationError,
            SchemaVersionError,
            DatabaseNeedsRecoveryError,
            RuntimeError,
        ) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc


# Long-running services are the only commands besides `migrate` that may upgrade the schema.
_UPGRADE_COMMANDS = frozenset({"web", "mcp"})


def _existing_schema_error(cfg: Config, version: int) -> SchemaVersionError:
    if version < SCHEMA_VERSION:
        return SchemaVersionError(
            f"Database at {cfg.db_path} is at schema version {version}, but this version of Chavanni "
            f"needs schema version {SCHEMA_VERSION}. Run `chavanni migrate` to upgrade it. "
            "Nothing was changed."
        )
    return SchemaVersionError(
        f"Database at {cfg.db_path} is at schema version {version}, which is newer than this "
        f"version of Chavanni supports ({SCHEMA_VERSION}). Upgrade Chavanni. Nothing was changed."
    )


def _refuse_an_existing_older_schema(cfg: Config) -> DatabaseInspection:
    """Refuse a non-service command on an existing database that is not at this schema version."""
    state = inspect_database(cfg.db_path)
    if state.exists and not state.is_new and state.version != SCHEMA_VERSION:
        raise _existing_schema_error(cfg, state.version)
    return state


def _is_readonly_listing(args: argparse.Namespace) -> bool:
    return (args.command == "secret" and getattr(args, "secret_cmd", None) == "list") or (
        args.command == "mcp-token" and getattr(args, "tok_cmd", None) == "list"
    )


def _require_existing_database(cfg: Config) -> None:
    """Refuse a listing unless an existing database is at the current schema (one inspection)."""
    state = inspect_database(cfg.db_path)
    if not state.exists or state.is_new:
        raise SchemaVersionError(
            f"No database yet at {cfg.db_path}; run `chavanni migrate` first."
        )
    if state.version != SCHEMA_VERSION:
        raise _existing_schema_error(cfg, state.version)


def _prepare_nonservice_database(
    cfg: Config, *, state: DatabaseInspection | None = None
) -> None:
    """Initialize a brand-new database if needed; never upgrade an existing one."""
    if state is None:
        state = inspect_database(cfg.db_path)
    if state.exists and not state.is_new and state.version != SCHEMA_VERSION:
        raise _existing_schema_error(cfg, state.version)
    cfg.ensure_dirs()
    if state.is_new:
        migrate(cfg.db_path)


def _recover_hot_journal_for_migrate(
    args: argparse.Namespace, cfg: Config, cause: MigrationError
) -> None:
    """Recover a hot rollback journal only after `--yes` or an explicit interactive confirmation.

    Nothing is written and the shared lock is not taken before the user confirms.
    """
    if not args.yes:
        if not sys.stdin.isatty():
            raise MigrationError(
                f"Database {cfg.db_path} needs recovery: an incomplete transaction must be rolled "
                "back before it can be read. Run `chavanni migrate --yes` to recover it. "
                "Nothing was changed."
            ) from cause
        print(
            f"Database {cfg.db_path} needs recovery: an incomplete transaction must be rolled back "
            "before it can be read."
        )
        try:
            answer = input(
                f"Recover {cfg.db_path} by rolling back the incomplete transaction? [y/N]: "
            )
        except EOFError:
            answer = ""
        except KeyboardInterrupt as exc:
            print(file=sys.stderr)
            raise MigrationError("Migration cancelled. Nothing was changed.") from exc
        if answer.strip().lower() not in ("y", "yes"):
            raise MigrationError("Migration cancelled. Nothing was changed.")
    # SQLite rolls the journal back on the first read-write open, under the shared lock so a
    # restore cannot swap the database while recovery runs.
    with database_access_lock(cfg):
        recover_hot_journal(cfg.db_path)


def _run_migrate(args: argparse.Namespace, cfg: Config) -> None:
    try:
        state = inspect_database(cfg.db_path)
    except MigrationError as exc:
        if not isinstance(exc.__cause__, DatabaseNeedsRecoveryError):
            raise
        _recover_hot_journal_for_migrate(args, cfg, exc)
        state = inspect_database(cfg.db_path)
    started_current = state.exists and not state.is_new and state.version == SCHEMA_VERSION
    if state.exists and not state.is_new and state.version > SCHEMA_VERSION:
        raise MigrationError(
            f"Database schema version {state.version} is newer than this version of Chavanni "
            f"supports ({SCHEMA_VERSION}). Upgrade Chavanni, or restore a backup made by this version."
        )
    old: int | None = None
    if state.exists and not state.is_new and state.version < SCHEMA_VERSION:
        old = state.version
        new = SCHEMA_VERSION
        if not args.yes:
            if not sys.stdin.isatty():
                raise MigrationError(
                    f"Refusing to upgrade the database from schema version {old} to schema version "
                    f"{new} without a terminal to confirm. Run `chavanni migrate --yes` to upgrade it "
                    "non-interactively. Nothing was changed."
                )
            print(f"Database {cfg.db_path} is at schema version {old}; upgrading to schema version {new}.")
            print(
                "A checked pre-migration backup will be written under "
                f"{cfg.backups_dir / PRE_MIGRATION_DIRNAME}."
            )
            try:
                answer = input(f"Upgrade {cfg.db_path} from schema version {old} to {new}? [y/N]: ")
            except EOFError:
                answer = ""
            except KeyboardInterrupt as exc:
                print(file=sys.stderr)
                raise MigrationError("Migration cancelled. Nothing was changed.") from exc
            if answer.strip().lower() not in ("y", "yes"):
                raise MigrationError("Migration cancelled. Nothing was changed.")

    # Take the shared lock only after every refusal and the prompt, so a refused or cancelled run
    # creates no locks folder/file and a waiting prompt does not block `chavanni restore`.
    with database_access_lock(cfg):
        current = inspect_database(cfg.db_path)
        if current.exists and not current.is_new and current.version > SCHEMA_VERSION:
            raise MigrationError(
                f"Database schema version {current.version} is newer than this version of Chavanni "
                f"supports ({SCHEMA_VERSION}). Upgrade Chavanni, or restore a backup made by this version."
            )
        if (
            current.exists
            and not current.is_new
            and current.version == SCHEMA_VERSION
            and not started_current
        ):
            # An upgrade we were about to run (or a fresh database) became current while this
            # process waited, e.g. a service upgraded it before we took the lock.
            print(f"Database {cfg.db_path} is already at schema version {SCHEMA_VERSION}.")
            return
        if (
            old is None
            and current.exists
            and not current.is_new
            and current.version < SCHEMA_VERSION
        ):
            raise _existing_schema_error(cfg, current.version)
        cfg.ensure_dirs()
        used_backups: list[Path] = []
        ver = migrate(cfg.db_path, used_backup=used_backups)
        if old is not None and not used_backups:
            # Another process (e.g. a service) upgraded between our inspection and migrate()'s
            # write lock, so this run had nothing to migrate or back up.
            print(f"Database {cfg.db_path} is already at schema version {ver}.")
            return
        if old is not None:
            print(
                f"Database upgraded from schema version {old} to schema version {ver} at {cfg.db_path}."
            )
        else:
            print(f"Database migrated to schema version {ver} at {cfg.db_path}")
        if used_backups:
            print(f"Pre-migration backup: {used_backups[0]}")


def _print_saved_state(saved: Path | None, *, verified: bool) -> None:
    """Say what a restore saved of the state before it: one database file, or a whole bundle."""
    if saved is None:
        print("There was no existing database to save.")
    elif saved.is_dir() and not (saved / "chavanni.db").exists():
        print(
            "There was no existing database to save. The other files from before the restore "
            f"(master key, config, statements) were saved to {saved}"
        )
    elif not verified:
        print(
            "The previous database could not be read as a valid database; its files were copied "
            f"unchecked to {saved}"
        )
    elif saved.is_dir():
        print(
            "The database, master key, config and statements as they were before the restore "
            f"were saved as one pre-restore entry at {saved}"
        )
    else:
        print(f"The database as it was before the restore was saved to {saved}")


def _restore(cfg: Config, file: Path) -> None:
    try:
        res = restore_database(cfg, file)
    except (RestoreError, DatabaseInUseError) as exc:
        print(f"Restore refused: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    except DataModeError as exc:
        print(f"Restore refused: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    upgraded = (
        f", upgraded from schema version {res.source_version}"
        if res.source_version != res.restored_version
        else ""
    )
    print(f"Restored {res.source} into {cfg.db_path} (schema version {res.restored_version}{upgraded}).")
    if getattr(res, "master_key_restored", False):
        print("The master key, config and statements were restored with the database.")
    _print_saved_state(res.saved_current, verified=res.saved_current_verified)


def _read_passphrase(prompt: str, *, confirm: bool = False) -> str:
    """Ask for a passphrase on the terminal or read one line from stdin; never a CLI argument."""
    if sys.stdin.isatty():
        try:
            first = getpass.getpass(prompt)
        except (EOFError, KeyboardInterrupt) as exc:
            raise PassphraseError("Passphrase entry was cancelled. Nothing was changed.") from exc
        if confirm:
            try:
                second = getpass.getpass("Confirm passphrase: ")
            except (EOFError, KeyboardInterrupt) as exc:
                raise PassphraseError(
                    "Passphrase entry was cancelled. Nothing was changed."
                ) from exc
            if first != second:
                raise PassphraseError("The passphrases did not match. Nothing was changed.")
        return first
    line = sys.stdin.readline()
    if not line:
        raise PassphraseError(
            "No passphrase was provided. Run interactively or write the passphrase on stdin."
        )
    return line.rstrip("\r\n")


def _restore_full(cfg: Config, file: Path, *, allow_overwrite: bool) -> None:
    try:
        passphrase = _read_passphrase("Passphrase for the encrypted backup: ")
        res = restore_full_backup(cfg, file, passphrase, allow_overwrite=allow_overwrite)
    except (RestoreError, DatabaseInUseError, PassphraseError) as exc:
        print(f"Restore refused: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    except DataModeError as exc:
        print(f"Restore refused: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(
        f"Restored full backup {res.source} into {cfg.data_dir} "
        f"(schema version {res.restored_version})."
    )
    _print_saved_state(res.saved_current, verified=res.saved_current_verified)
    if res.master_key_restored:
        print("The master key was restored; saved CAS passwords and other secrets work again.")
    if res.statements_restored:
        print(f"Restored {res.statements_restored} raw statement file(s) into {cfg.imports_dir}.")
    if res.config_restored:
        print("config.toml was restored.")
    if res.saved_master_key:
        print(f"The previous master key was saved to {res.saved_master_key}")
    if res.saved_config:
        print(f"The previous config.toml was saved to {res.saved_config}")


def _web_lock_held(cfg: Config) -> bool:
    """Whether another process holds the web server lock for this data folder."""
    from chavanni.core.permissions import ensure_private_dir, open_private_lock_file
    from chavanni.web.app import WEB_LOCK_FILENAME

    try:
        ensure_private_dir(cfg.locks_dir)
        fh = open_private_lock_file(cfg.locks_dir / WEB_LOCK_FILENAME, "a")
    except OSError:
        return False
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            # Windows byte-range locks require a real byte and are exclusive per process.
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write("0")
                fh.flush()
            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            locked = True
            return False
        import fcntl

        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        locked = True
        return False
    finally:
        if locked:
            with contextlib.suppress(OSError):
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def _browser_url(host: str, port: int) -> str:
    """The URL to open in a browser; loopback and wildcard binds are reached through localhost."""
    normalized = host.strip().strip("[]").lower()
    if normalized in ("", "127.0.0.1", "localhost", "::1", "0.0.0.0", "::"):
        return f"http://localhost:{port}"
    if ":" in host and not host.startswith("["):
        return f"http://[{host}]:{port}"
    return f"http://{host}:{port}"


def _print_data_source(cfg: Config, *, to_stderr: bool = False) -> None:
    """Say plainly which data set this command uses (issue #36)."""
    stream = sys.stderr if to_stderr else sys.stdout
    if cfg.sample_mode:
        where = cfg.db_path
        print(
            f"Data source: sample data ({where}; real data is not used)",
            file=stream,
            flush=True,
        )
    else:
        print(f"Data source: real data ({cfg.db_path})", file=stream, flush=True)


def _run_command(
    args: argparse.Namespace, cfg: Config, db_state: DatabaseInspection | None = None
) -> None:
    if args.command == "migrate":
        _run_migrate(args, cfg)
        return

    if args.command == "export-openapi":
        # Only describes the API: it must not create or change anyone's data folders.
        if args.output.exists() and args.output.is_dir():
            print(
                f"Error: {args.output} is a folder; choose a file path such as "
                f"{args.output / 'openapi.json'}.",
                file=sys.stderr,
            )
            raise SystemExit(1)
        try:
            app = create_app(cfg, tighten_permissions=False)
            schema = app.openapi()
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(schema, indent=2), encoding="utf-8")
        except OSError as exc:
            print(f"Error: Could not write the OpenAPI schema to {args.output}: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        print(f"Wrote OpenAPI schema to {args.output}")
        return

    if args.command == "mcp":
        _print_data_source(cfg, to_stderr=True)
    else:
        _print_data_source(cfg)

    if args.command in ("backup-encrypted", "backup-full"):
        _prepare_nonservice_database(cfg, state=db_state)
        destination = args.file.expanduser()
        if destination.exists() and destination.is_dir():
            print(
                f"Error: {destination} is a folder; choose a file path for the encrypted backup.",
                file=sys.stderr,
            )
            raise SystemExit(1)
        if destination.exists() and not args.overwrite:
            print(
                f"Error: {destination} already exists. Choose another file or pass --overwrite "
                "to replace it. Nothing was changed.",
                file=sys.stderr,
            )
            raise SystemExit(1)
        try:
            passphrase = _read_passphrase("Passphrase for the encrypted backup: ", confirm=True)
            conn = connect_rw(cfg.db_path)
            try:
                size = create_full_backup_file(
                    cfg, conn, passphrase, args.file, overwrite=args.overwrite
                )
            finally:
                conn.close()
        except (PassphraseError, BackupError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        except DataModeError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        print(
            f"Wrote encrypted full backup to {args.file} ({size} bytes). "
            "Keep the passphrase safe: it cannot be recovered."
        )
        return

    if args.command == "web":
        cfg.ensure_dirs()
        migrate(cfg.db_path)
        if _web_lock_held(cfg):
            print(
                "Error: Another Chavanni web server is already using this data folder. Run only "
                "one web server process per data folder.",
                file=sys.stderr,
            )
            raise SystemExit(1)
        app = create_app(cfg, startup_sync=True)
        url = _browser_url(args.host, args.port)
        print(f"Chavanni web: open {url} in your browser", flush=True)
        if not url.startswith("http://localhost:"):
            print(
                "Passkeys require localhost or a domain name, never an IP address: set "
                "CHAVANNI_HOSTNAME/CHAVANNI_RP_ID and use a reverse proxy for remote access.",
                flush=True,
            )
        uvicorn.run(
            app,
            host=args.host,
            port=args.port,
            forwarded_allow_ips=args.forwarded_allow_ips,
            log_config=uvicorn_log_config(localhost_startup_url=True),
        )
        return

    if args.command == "mcp":
        cfg.ensure_dirs()
        migrate(cfg.db_path)
        if args.http:
            run_mcp_http(cfg, host=args.host, port=args.port)
        else:
            run_mcp_stdio(cfg)
        return

    if args.command == "mcp-token":
        if args.tok_cmd == "list":
            rows = run_read_only(cfg.db_path, list_mcp_tokens)
            for r in rows:
                status = "REVOKED" if r["revoked_at"] else "ACTIVE"
                expires = r["expires_at"] or "no expiry"
                if status == "ACTIVE" and r["expires_at"] and r["expires_at"] <= now_utc().isoformat():
                    status = "EXPIRED"
                pans = ", ".join(r["allowed_pan_ids"]) if r["allowed_pan_ids"] is not None else "all PANs"
                print(
                    f"#{r['id']} [{status}] {r['label']} ({r['token_prefix']}...) "
                    f"created={r['created_at']} expires={expires} pans={pans}"
                )
            return
        _prepare_nonservice_database(cfg, state=db_state)
        conn = connect_rw(cfg.db_path)
        try:
            if args.tok_cmd == "create":
                expires_at = None
                if not args.no_expiry:
                    if not 1 <= args.expires_in_days <= MCP_TOKEN_MAX_DAYS:
                        print(
                            f"Error: --expires-in-days must be between 1 and {MCP_TOKEN_MAX_DAYS} "
                            f"(got {args.expires_in_days}). Use --no-expiry for a token that never expires.",
                            file=sys.stderr,
                        )
                        raise SystemExit(1)
                    expires_at = now_utc() + timedelta(days=args.expires_in_days)
                try:
                    tid, prefix, raw = create_mcp_token(
                        conn, args.label, expires_at=expires_at, allowed_pan_ids=args.pan_id
                    )
                except ValueError as exc:
                    hint = " List the PAN ids with: chavanni pans" if args.pan_id else ""
                    print(f"Error: {exc}{hint}", file=sys.stderr)
                    raise SystemExit(1) from exc
                print(f"Created MCP token #{tid} ({prefix}...):")
                print(raw)
                print(
                    # IST, like the date Settings shows for the same token.
                    f"Expires: {to_ist_date(expires_at).isoformat() + ' IST' if expires_at else 'never'}. "
                    f"PANs: {'only ' + ', '.join(args.pan_id) if args.pan_id else 'all'}."
                )
            elif args.tok_cmd == "revoke":
                try:
                    ok = revoke_mcp_token(conn, args.token_id)
                except (OverflowError, sqlite3.Error):
                    ok = False
                if ok:
                    print("Revoked.")
                else:
                    print("Active token not found.", file=sys.stderr)
                    raise SystemExit(1)
        finally:
            conn.close()
        return

    if args.command == "pans":
        # A listing command never upgrades the schema (or creates a missing database); main()
        # already checked the schema with one inspection before calling this.
        try:
            rows = run_read_only(
                cfg.db_path,
                lambda conn: conn.execute(
                    "SELECT pan, pan_id, label FROM pans ORDER BY is_primary DESC, label"
                ).fetchall(),
            )
        except sqlite3.Error as exc:
            message = str(exc)
            if message.startswith("Could not read "):
                # run_read_only already explains the cause and the safe next step.
                raise SchemaVersionError(message) from exc
            if "no such table" in message or "no such column" in message:
                raise SchemaVersionError(
                    f"Could not read PANs from {cfg.db_path}: {exc}. Run `chavanni migrate` first."
                ) from exc
            raise SchemaVersionError(f"Could not read PANs from {cfg.db_path}: {exc}") from exc
        if not rows:
            print("No PANs yet. Import a statement or run `chavanni seed-demo`.")
        for r in rows:
            # Never the full PAN: the id is what `mcp-token create --pan-id` takes.
            print(f"{r['pan_id']}  {mask_pan(r['pan'])}  {redact_text(str(r['label']))}")
        return

    if args.command == "run":
        _prepare_nonservice_database(cfg, state=db_state)
        try:
            res = run_job(cfg, args.job)
        except (
            RuntimeError,
            DataModeError,
            BackupError,
            httpx.HTTPError,
            ValueError,
            OSError,
            sqlite3.Error,
        ) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        print(json.dumps({"job": res.job_name, "status": res.status, "summary": res.summary}, indent=2))
        return


    if args.command == "import":
        _prepare_nonservice_database(cfg, state=db_state)
        try:
            raw = args.file.read_bytes()
        except OSError as exc:
            print(f"Error reading {args.file}: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        conn = connect_rw(cfg.db_path)
        try:
            prev = preview_import_with_auto_unlock(
                conn,
                cfg,
                raw,
                args.file.name,
                password=args.password,
                source_kind=args.source,
                force_reparse=args.force_reparse,
            )
            if args.pan and prev.unconfirmed_accounts:
                prev = preview_import_with_auto_unlock(
                    conn,
                    cfg,
                    raw,
                    args.file.name,
                    password=args.password,
                    source_kind=args.source,
                    force_reparse=args.force_reparse,
                    pan_confirmations={u.account_key: args.pan for u in prev.unconfirmed_accounts},
                )
            if prev.used_saved_mapping:
                print("Using saved column mapping.")
            print(
                f"Preview {prev.source_kind} ({prev.parser_version}): +{prev.new_count} new, "
                f"={prev.duplicate_count} duplicate, !{prev.conflict_count} conflict, "
                f"~{prev.settles_count} settle broker trades, ?{prev.question_count} unmatched"
                + (" [already imported]" if prev.already_imported else "")
            )
            if prev.already_imported:
                print(
                    "This file is already imported. Importing it again does not bring back rows "
                    "removed with Remove holding; to bring them back, undo every import that "
                    "holds those rows in Inbox → Import history and import the files again, or "
                    "enter the transactions by hand. A holding entered by hand has no import to undo."
                )
            for g in prev.depository_groups:
                group_label = (
                    f"{g.instrument_name} ({mask_pan(g.pan)})" if g.pan else g.instrument_name
                )
                if g.needs_answer:
                    suggested = (
                        f", suggested {g.suggested_answer}" if g.suggested_answer else ""
                    )
                    print(
                        redact_text(
                            f"  question {group_label}: {g.reason} "
                            f"(add {g.add_units:+f}, skip {g.skip_units:+f}{suggested})"
                        )
                    )
                else:
                    print(
                        redact_text(
                            f"  group {group_label}: "
                            f"(add {g.add_units:+f}, skip {g.skip_units:+f})"
                        )
                    )
            for d in prev.diff_events:
                if d.status in ("settles", "question") or (
                    d.skipped_before
                    or (d.status == "duplicate" and "split" in d.reason.lower())
                ):
                    print(redact_text(f"  {d.status} row {d.row_index}: {d.reason}"))
            for st in prev.settled_depository:
                print(redact_text(f"  settles stored #{st.event_id}: {st.reason}"))
            for w in prev.warnings:
                print(redact_text(f"  warning: {w}"))
            confs = (
                {u.account_key: args.pan for u in prev.unconfirmed_accounts}
                if args.pan
                else {}
            )
            dep_answers = (
                {
                    g.group_key: args.unmatched_depository
                    for g in prev.depository_groups
                    if g.needs_answer
                }
                if args.unmatched_depository
                else {}
            )
            missing = commit_blockers(
                prev, pan_confirmations=confs, depository_answers=dep_answers
            )
            if missing:
                print("Missing before commit:")
                for point in missing:
                    print(redact_text_keep_example(f"  - {point}"))
            if args.commit:
                if prev.already_imported and args.include_conflicts and not args.force_reparse:
                    print(
                        "Import not done: this file was already imported and was not read again. "
                        "Add --force-reparse to re-read it and include conflicts.",
                        file=sys.stderr,
                    )
                    raise SystemExit(1)
                res = commit_import(
                    conn,
                    cfg,
                    prev,
                    raw,
                    pan_confirmations=confs,
                    include_conflicts=args.include_conflicts,
                    depository_answers=dep_answers or None,
                    force_reparse=args.force_reparse,
                )
                harden_permissions(cfg.imports_dir)
                print(
                    f"Committed import #{res.import_file_id}: "
                    f"inserted={res.inserted_events}, snapshots={res.inserted_snapshots}"
                )
                if not cfg.sample_mode:
                    try:
                        if import_prices.instruments_needing_prices(conn):
                            print("Fetching prices…")
                            refreshed = import_prices.refresh_missing_prices(conn, cfg)
                            if refreshed["errors"]:
                                detail = "; ".join(
                                    " ".join(str(v).split()) for v in refreshed["errors"].values()
                                )
                                print(f"Price fetch failed: {detail}", file=sys.stderr)
                    except Exception as exc:
                        message = " ".join(str(exc).split()) or type(exc).__name__
                        print(f"Price fetch failed: {message}", file=sys.stderr)
        except CommitBlockedError as exc:
            print(f"Import failed: {exc}", file=sys.stderr)
            for point in exc.missing:
                print(redact_text_keep_example(f"  - {point}"), file=sys.stderr)
            raise SystemExit(1) from exc
        except IngestionError as exc:
            print(f"Import failed: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        finally:
            conn.close()
        return

    if args.command == "secret":
        if args.secret_cmd == "list":
            for name in run_read_only(cfg.db_path, list_secret_names):
                print(name)
            return
        secret_name = args.name.strip()
        if not secret_name:
            print("Error: The secret name can't be empty.", file=sys.stderr)
            raise SystemExit(1)
        _prepare_nonservice_database(cfg, state=db_state)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", getpass.GetPassWarning)
                val = getpass.getpass(f"Enter value for secret '{secret_name}': ")
        except (EOFError, KeyboardInterrupt) as exc:
            if isinstance(exc, EOFError):
                print("", file=sys.stderr)
            print("Error: No secret value was provided. Nothing was changed.", file=sys.stderr)
            raise SystemExit(1) from exc
        conn = connect_rw(cfg.db_path)
        try:
            try:
                set_secret(conn, cfg, secret_name, val)
            except (ValueError, OSError) as exc:
                print(f"Error: {exc}", file=sys.stderr)
                raise SystemExit(1) from exc
            print(f"Stored encrypted secret '{secret_name}'.")
        finally:
            conn.close()
        return

    if args.command == "auth":
        _prepare_nonservice_database(cfg, state=db_state)
        conn = connect_rw(cfg.db_path)
        try:
            if args.auth_cmd == "bootstrap":
                token = issue_bootstrap_token(conn)
                print("One-time passkey bootstrap token (expires in 15 minutes):")
                print(token)
            elif args.auth_cmd == "create-session":
                sess = create_session(conn, scope="full", device="Command line")
                print(sess.session_id)
        finally:
            conn.close()
        return

    if args.command == "seed-demo":
        _prepare_nonservice_database(cfg, state=db_state)
        conn = connect_rw(cfg.db_path)
        try:
            res = seed_demo_data(conn)
            print(json.dumps(res))
        finally:
            conn.close()
        return
