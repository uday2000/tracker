"""Authentication routes: simple owner credentials plus legacy passkey API compatibility."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response

from chavanni.core.db.connect import write_tx
from chavanni.web.auth import (
    begin_authentication,
    begin_registration,
    check_origin,
    clear_session_cookie,
    complete_authentication,
    complete_registration,
    create_owner_credentials,
    create_session,
    current_session,
    owner_setup_required,
    set_session_cookie,
    verify_owner_credentials,
    verify_recovery_key,
    webauthn_status,
)
from chavanni.web.rate_limit import AuthRateLimits, auth_limits, client_address, reserve_attempt
from chavanni.web.routes.common import RealDbDep, get_real_config
from chavanni.web.schemas import (
    AuthStatusResponse,
    LoginVerifyRequest,
    OwnerCredentialsRequest,
    RecoveryLoginRequest,
    RegisterOptionsRequest,
    RegisterVerifyRequest,
)

router = APIRouter()


@router.get("/api/auth/status", response_model=AuthStatusResponse, tags=["auth"])
def auth_status(request: Request, conn: RealDbDep) -> AuthStatusResponse:
    cfg = get_real_config(request)
    controller = request.app.state.data_mode
    sess = current_session(request, conn, cfg, touch=controller.current_mode() != "sample")
    cnt = int(conn.execute("SELECT count(*) FROM webauthn_credentials").fetchone()[0])
    rp_id, webauthn_error = webauthn_status(request, cfg)
    return AuthStatusResponse(
        authenticated=sess is not None and sess.scope == "full",
        scope=sess.scope if sess else None,
        data_mode=controller.current_mode(),
        has_passkeys=cnt > 0,
        rp_id=rp_id,
        passkey_count=cnt,
        webauthn_error=webauthn_error,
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


# The legacy passkey endpoints remain available for API/backwards compatibility, but are no
# longer used by the startup UI. New installations use the owner username/password routes above.
@router.post("/api/auth/register/options", tags=["auth"])
def auth_register_options(body: RegisterOptionsRequest, request: Request, conn: RealDbDep) -> dict:
    cfg = get_real_config(request)
    check_origin(request, cfg)
    return begin_registration(
        request, conn, cfg, bootstrap_token=body.bootstrap_token, label=body.label
    )


@router.post("/api/auth/register/verify", tags=["auth"])
def auth_register_verify(
    body: RegisterVerifyRequest, request: Request, response: Response, conn: RealDbDep
) -> dict:
    cfg = get_real_config(request)
    check_origin(request, cfg)
    return complete_registration(
        request, response, conn, cfg,
        challenge_id=body.challenge_id,
        credential=body.credential,
        bootstrap_token=body.bootstrap_token,
        label=body.label,
    )


@router.post("/api/auth/login/options", tags=["auth"])
def auth_login_options(request: Request, conn: RealDbDep) -> dict:
    cfg = get_real_config(request)
    check_origin(request, cfg)
    return begin_authentication(request, conn, cfg)


@router.post("/api/auth/login/verify", tags=["auth"])
def auth_login_verify(
    body: LoginVerifyRequest, request: Request, response: Response, conn: RealDbDep
) -> dict:
    cfg = get_real_config(request)
    check_origin(request, cfg)
    return complete_authentication(
        request, response, conn, cfg,
        challenge_id=body.challenge_id,
        credential=body.credential,
    )


@router.post("/api/auth/recovery/login", tags=["auth"])
def auth_recovery_login(
    body: RecoveryLoginRequest, request: Request, response: Response, conn: RealDbDep
) -> dict:
    cfg = get_real_config(request)
    check_origin(request, cfg)
    _, webauthn_error = webauthn_status(request, cfg)
    if webauthn_error is not None:
        raise HTTPException(status_code=400, detail=webauthn_error)
    reserve_attempt(request, AuthRateLimits.RECOVERY)
    if not verify_recovery_key(conn, body.recovery_key):
        raise HTTPException(status_code=401, detail="Invalid recovery key.")
    auth_limits(request).succeeded(AuthRateLimits.RECOVERY, client_address(request))
    session = create_session(
        conn, scope="passkey_recovery_only", user_agent=request.headers.get("user-agent")
    )
    set_session_cookie(response, cfg, session)
    return {
        "authenticated": True,
        "scope": "passkey_recovery_only",
        "message": "Recovery key accepted. Register a new passkey now.",
    }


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
