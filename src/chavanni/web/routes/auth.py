"""Single-owner username/password authentication routes."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response

from chavanni.core.db.connect import write_tx
from chavanni.web.auth import (
    check_origin,
    clear_session_cookie,
    create_owner_credentials,
    create_session,
    current_session,
    owner_setup_required,
    set_session_cookie,
    verify_owner_credentials,
)
from chavanni.web.rate_limit import AuthRateLimits, auth_limits, client_address, reserve_attempt
from chavanni.web.routes.common import RealDbDep, get_real_config
from chavanni.web.schemas import AuthStatusResponse, OwnerCredentialsRequest

router = APIRouter()


@router.get("/api/auth/status", response_model=AuthStatusResponse, tags=["auth"])
def auth_status(request: Request, conn: RealDbDep) -> AuthStatusResponse:
    cfg = get_real_config(request)
    controller = request.app.state.data_mode
    sess = current_session(request, conn, cfg, touch=controller.current_mode() != "sample")
    return AuthStatusResponse(
        authenticated=sess is not None and sess.scope == "full",
        scope=sess.scope if sess else None,
        data_mode=controller.current_mode(),
        has_passkeys=False,
        rp_id=None,
        passkey_count=0,
        webauthn_error=None,
        owner_setup_required=owner_setup_required(conn),
    )


@router.post("/api/auth/setup", tags=["auth"])
def auth_setup(
    body: OwnerCredentialsRequest, request: Request, response: Response, conn: RealDbDep
) -> dict:
    cfg = get_real_config(request)
    check_origin(request, cfg)
    username = create_owner_credentials(conn, body.username, body.password)
    session = create_session(conn, scope="full", user_agent=request.headers.get("user-agent"))
    set_session_cookie(response, cfg, session)
    return {"authenticated": True, "username": username}


@router.post("/api/auth/login", tags=["auth"])
def auth_login(
    body: OwnerCredentialsRequest, request: Request, response: Response, conn: RealDbDep
) -> dict:
    cfg = get_real_config(request)
    check_origin(request, cfg)
    reserve_attempt(request, AuthRateLimits.LOGIN)
    if not verify_owner_credentials(conn, body.username, body.password):
        raise HTTPException(status_code=401, detail="Incorrect username or password.")
    auth_limits(request).succeeded(AuthRateLimits.LOGIN, client_address(request))
    session = create_session(conn, scope="full", user_agent=request.headers.get("user-agent"))
    set_session_cookie(response, cfg, session)
    return {"authenticated": True}


@router.post("/api/auth/logout", tags=["auth"])
def auth_logout(request: Request, response: Response, conn: RealDbDep) -> dict:
    cfg = get_real_config(request)
    check_origin(request, cfg)
    session = current_session(request, conn, cfg)
    if session is not None:
        with write_tx(conn):
            conn.execute("DELETE FROM sessions WHERE id = ?", (session.row_id,))
    clear_session_cookie(response, cfg)
    return {"authenticated": False}
