"""FastAPI application factory for the Chavanni Ledger Workbench."""

from __future__ import annotations

import contextlib
import logging
import math
import os

if os.name == "nt":  # pragma: no cover - exercised on Windows CI
    import msvcrt
else:
    import fcntl

from fastapi import (
    FastAPI,
    Request,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from chavanni import __version__
from chavanni.core.config import Config
from chavanni.core.data_mode import DataModeController
from chavanni.core.ledger.cache import LedgerCache
from chavanni.core.permissions import (
    ensure_private_dir,
    open_private_lock_file,
)
from chavanni.mcp.server import create_http_mcp_asgi, create_mcp_server
from chavanni.web.rate_limit import AuthRateLimits
from chavanni.web.request_limits import RequestLimitsMiddleware
from chavanni.web.routes import (
    analytics,
    auth,
    exports,
    health,
    imports,
    jobs,
    nps,
    portfolio,
    reconcile,
    sample,
    settings,
    spa,
    tax,
)
from chavanni.web.security_headers import (
    RejectPanQueryMiddleware,
    SecurityHeadersMiddleware,
    internal_error_response,
)

log = logging.getLogger(__name__)


WEB_LOCK_FILENAME = "web.lock"


@contextlib.contextmanager
def _single_web_process_lock(cfg: Config):
    """Refuse a second web server on the same data folder (the rate limits are in memory)."""
    ensure_private_dir(cfg.locks_dir)
    fh = open_private_lock_file(cfg.locks_dir / WEB_LOCK_FILENAME, "a")
    try:
        try:
            if os.name == "nt":
                # msvcrt locks a byte range from the current file position.
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write("0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError) as exc:
            raise RuntimeError(
                "Another Chavanni web server is already using this data folder. Run only one web "
                "server process per data folder: the recovery-key and bootstrap-token rate limits "
                "are kept in memory, so separate workers would not share them."
            ) from exc
        try:
            yield
        finally:
            if os.name == "nt":
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def _tighten_data_permissions(cfg: Config) -> None:
    try:
        cfg.ensure_dirs()  # logs one warning per path it could not change
    except OSError as exc:
        log.warning(
            "Could not make Chavanni's data folder (%s) or config folder (%s) private (%s). Other "
            "users on this machine may be able to read them; fix the folder permissions (chmod 700).",
            cfg.data_dir,
            cfg.config_dir,
            exc.strerror or exc,
        )


_MAX_ERROR_VALUE_DEPTH = 12


def _json_safe_error_value(value: object, *, depth: int = 0) -> object:
    """Make FastAPI validation details JSON-safe even for non-finite or deeply nested JSON input."""
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return value
    if isinstance(value, dict):
        if depth >= _MAX_ERROR_VALUE_DEPTH:
            return "[nested value truncated]"
        return {str(k): _json_safe_error_value(v, depth=depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        if depth >= _MAX_ERROR_VALUE_DEPTH:
            return "[nested value truncated]"
        return [_json_safe_error_value(v, depth=depth + 1) for v in value]
    if isinstance(value, str):
        from chavanni.core.log_redaction import redact_text

        return redact_text(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        from chavanni.core.log_redaction import redact_text

        text = str(value)
        return redact_text(text) if len(text) == 12 and text.isdigit() else value
    if value is None:
        return value
    from chavanni.core.log_redaction import redact_text

    return redact_text(str(value))


def create_app(
    config: Config | None = None,
    *,
    tighten_permissions: bool = True,
    startup_sync: bool = False,
) -> FastAPI:
    """Build the web app.

    Unless `tighten_permissions` is False (used to export the OpenAPI schema, which must not touch
    anyone's data folders), the data and config folders are created private and any group/other
    access on Chavanni's own files is removed, so this holds also when the app is served by
    something other than `chavanni web`. A failure only logs a warning (issue #73).
    """
    if config is None:
        cfg = Config.load_paths() if tighten_permissions else Config.load()
    else:
        cfg = config
    if tighten_permissions:
        from chavanni.core.db.atomic_restore import recover_restore_journal

        recovered = recover_restore_journal(cfg)
        if recovered or config is None:
            cfg = Config.load(data_dir=cfg.data_dir, config_dir=cfg.config_dir)
        _tighten_data_permissions(cfg)
    ledger_cache = LedgerCache(cfg.db_path)
    # The real cache also serves MCP (which always reads the real installation). The controller
    # owns a separate cache for sample data.
    data_mode = DataModeController(
        cfg, ledger_cache, prepare_sample=tighten_permissions
    )
    mcp_server = create_mcp_server(cfg, ledger_cache=ledger_cache)
    mcp_asgi = create_http_mcp_asgi(cfg, mcp_server)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        with _single_web_process_lock(cfg):
            if startup_sync:
                import threading

                from chavanni.core.scheduler import start_startup_sync

                def _startup_sync() -> None:
                    try:
                        start_startup_sync(cfg)
                    except Exception as exc:  # background catch-up must not crash the app
                        log.warning("Startup sync failed: %s", exc)

                threading.Thread(
                    target=_startup_sync, name="startup-sync", daemon=True
                ).start()
            async with mcp_server.session_manager.run():
                yield
            data_mode.close()
            _app.state.ledger_cache.close()

    # No interactive API docs and no public schema: Swagger UI and ReDoc load scripts from a CDN,
    # which the Content-Security-Policy (and a private household app) rightly refuses. The OpenAPI
    # schema for the frontend types comes from `chavanni export-openapi`, not from the server.
    app = FastAPI(
        title="Chavanni API",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    app.add_exception_handler(Exception, internal_error_response)
    @app.exception_handler(RequestValidationError)
    async def _request_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"detail": _json_safe_error_value(exc.errors())},
        )

    app.state.config = cfg
    app.state.real_config = cfg
    app.state.data_mode = data_mode
    app.state.auth_limits = AuthRateLimits()
    app.state.ledger_cache = ledger_cache

    @app.middleware("http")
    async def _mcp_exact_path(request: Request, call_next):
        if request.scope.get("path") == "/mcp":
            request.scope["path"] = "/mcp/"
        return await call_next(request)

    # Authentication and body-size limits run before anything reads the body (#169); a forbidden
    # PAN query is refused first, before authentication or routing, as before.
    app.add_middleware(RequestLimitsMiddleware, config=cfg)
    app.add_middleware(RejectPanQueryMiddleware)
    # Added last so it is outermost: every response gets the headers, including the static files,
    # the mounted /mcp app and refusals from the request-limits middleware.
    app.add_middleware(SecurityHeadersMiddleware, config=cfg)

    # --- Routers ---
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(sample.router)
    app.include_router(portfolio.router)
    app.include_router(nps.router)
    app.include_router(tax.instrument_router)
    app.include_router(reconcile.router)
    app.include_router(tax.router)
    app.include_router(analytics.router)
    app.include_router(imports.router)
    app.include_router(portfolio.actions_router)
    app.include_router(jobs.router)
    app.include_router(portfolio.notes_router)
    app.include_router(tax.income_router)
    app.include_router(portfolio.search_router)
    app.include_router(settings.router)
    app.include_router(exports.router)

    # --- Network Streamable HTTP MCP (/mcp, Bearer-token protected) ---
    app.mount("/mcp", mcp_asgi)

    # --- Static SPA & fallback ---
    spa.mount_spa(app)

    return app
