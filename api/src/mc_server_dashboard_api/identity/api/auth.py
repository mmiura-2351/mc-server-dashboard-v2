"""Auth endpoints: login, token refresh, and logout (FR-AUTH-2, FR-AUTH-3).

Every credential failure surfaces as a uniform 401 whose status and body do not
distinguish the cause (SECURITY.md Section 2). Logout answers 204 whether or not
the token existed (idempotent, no enumeration signal).

Refresh-token transport: login delivers the refresh token solely via an httpOnly
cookie and returns only the access token in the body. Refresh and logout take the
token from the body, for non-browser clients, and *fall back* to the cookie when
the body carries none. They re-set / clear the cookie only when the request itself
carried it, so a body-only request gets no Set-Cookie it never asked for. A refresh
returns the rotated refresh token in the body only to a request that sent one there,
so page script never reads the cookie's successor.

CSRF posture: the cookie is ``SameSite=Strict``, which keeps the browser from
attaching it to cross-site requests, and ``Path=/api/auth`` confines it to the
auth endpoints.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, Request, Response, status
from pydantic import BaseModel, Field, field_validator

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
from mc_server_dashboard_api.config import Settings, TokenSettings
from mc_server_dashboard_api.dependencies import (
    get_audit_recorder,
    get_client_ip,
    get_login,
    get_logout,
    get_refresh_session,
    get_restore_session,
    get_settings,
)
from mc_server_dashboard_api.http_body_limit import RequestBodyLimitRoute
from mc_server_dashboard_api.http_problem import (
    ProblemException,
    problem,
    problem_openapi_response,
)
from mc_server_dashboard_api.identity.api.problems import password_hasher_unavailable
from mc_server_dashboard_api.identity.application.login import Login
from mc_server_dashboard_api.identity.application.logout import Logout
from mc_server_dashboard_api.identity.application.refresh_session import RefreshSession
from mc_server_dashboard_api.identity.application.restore_session import RestoreSession
from mc_server_dashboard_api.identity.application.token_pair import TokenPair
from mc_server_dashboard_api.identity.domain.errors import (
    InvalidCredentialsError,
    InvalidRefreshTokenError,
    InvalidUsernameError,
    PasswordVerificationUnavailableError,
    RefreshTokenReuseError,
)
from mc_server_dashboard_api.identity.domain.value_objects import UserId, Username

router = APIRouter(route_class=RequestBodyLimitRoute)

# Fixed cookie attributes (the security posture, not operator knobs): confine the
# cookie to the auth endpoints and forbid cross-site attachment. See module docstring.
_COOKIE_PATH = "/api/auth"
_COOKIE_SAMESITE: Literal["strict"] = "strict"


def set_refresh_cookie(
    response: Response, token: str, token_cfg: TokenSettings
) -> None:
    response.set_cookie(
        key=token_cfg.refresh_cookie_name,
        value=token,
        max_age=token_cfg.refresh_ttl_seconds,
        path=_COOKIE_PATH,
        httponly=True,
        secure=token_cfg.refresh_cookie_secure,
        samesite=_COOKIE_SAMESITE,
    )


def _clear_refresh_cookie(response: Response, token_cfg: TokenSettings) -> None:
    response.delete_cookie(
        key=token_cfg.refresh_cookie_name,
        path=_COOKIE_PATH,
        httponly=True,
        secure=token_cfg.refresh_cookie_secure,
        samesite=_COOKIE_SAMESITE,
    )


class LoginRequest(BaseModel):
    # The username bound is not the 64-character write cap, so an account whose
    # name was stored before it can still sign in. The login keys
    # its attempt record by the name, and 512 code points are at most 2,048 bytes
    # of UTF-8, which the btree index on ``login_attempt`` (2,704-byte rows)
    # always takes. The password bound is a DoS guard, the one a
    # new password has.
    username: str = Field(min_length=1, max_length=512)
    password: str = Field(min_length=1, max_length=1024)

    @field_validator("username")
    @classmethod
    def _username_not_blank(cls, value: str) -> str:
        # The lookup trims the name, so a blank one is a malformed body, not a
        # refused login.
        try:
            Username(value)
        except InvalidUsernameError as exc:
            raise ValueError(str(exc)) from exc
        return value


class RefreshRequest(BaseModel):
    # Optional so cookie clients can POST an empty body; the cookie supplies the
    # token in that case. The 256 bound is a DoS guard only: an issued token is
    # ``token_urlsafe(32)``, 43 characters.
    refresh_token: str | None = Field(default=None, min_length=1, max_length=256)


class LogoutRequest(BaseModel):
    # The same DoS bound as ``RefreshRequest``.
    refresh_token: str | None = Field(default=None, min_length=1, max_length=256)
    # The user the client is signed in as. The browser's tabs share the cookie, so
    # it may be another user's by now, and that user stays signed in. Taken as
    # given: it can only narrow what the presented token ends.
    user_id: uuid.UUID | None = None


class TokenResponse(BaseModel):
    """An issued access + refresh pair. ``token_type`` is the OAuth2 bearer hint."""

    access_token: str
    refresh_token: str
    token_type: str = "bearer"

    @classmethod
    def from_pair(cls, pair: TokenPair) -> "TokenResponse":
        return cls(access_token=pair.access_token, refresh_token=pair.refresh_token)


class AccessTokenResponse(BaseModel):
    """Access-token-only response: login, session restore, and a refresh by cookie.

    No ``refresh_token``: login and a refresh by cookie deliver it via the httpOnly
    cookie; restore does not rotate, so there is no new refresh secret to hand back.
    """

    access_token: str
    token_type: str = "bearer"


@router.post(
    "/auth/login",
    # The lockout's 401 carries Retry-After.
    responses={
        status.HTTP_401_UNAUTHORIZED: problem_openapi_response(
            "Invalid credentials",
            headers={
                "Retry-After": {
                    "description": "Seconds until a login refused by the "
                    "brute-force lockout or IP throttle may be tried again; "
                    "absent from other refusals.",
                    "schema": {"type": "integer"},
                }
            },
        )
    },
)
async def login(
    body: LoginRequest,
    response: Response,
    use_case: Annotated[Login, Depends(get_login)],
    client_ip: Annotated[str | None, Depends(get_client_ip)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AccessTokenResponse:
    # On SUCCESS the row is actor-attributed (FR-AUD-1); on FAILURE actor_id
    # stays None (enumeration defence, AUTH_API.md Section 6): the username/IP
    # forensic record lives in the login_attempt table.
    try:
        result = await use_case(
            username=body.username, password=body.password, ip=client_ip
        )
    except InvalidCredentialsError as exc:
        # A lockout or the IP throttle refuses before it judges the password, as
        # cheaply as a client can ask, and nothing deletes an audit row. So only a
        # judged login adds one, at a rate the brute-force limits bound.
        if exc.retry_after is None:
            await recorder.record(
                AuditEvent(operation=ops.AUTH_LOGIN, outcome=Outcome.DENIED)
            )
        raise _unauthorized(retry_after=exc.retry_after) from exc
    except PasswordVerificationUnavailableError as exc:
        # The password was never judged (the hasher itself failed): a
        # transient server failure, not a denied login.
        raise password_hasher_unavailable() from exc
    await recorder.record(
        AuditEvent(
            operation=ops.AUTH_LOGIN,
            outcome=Outcome.SUCCESS,
            actor_id=result.user_id,
        )
    )
    # The access token in the body and the refresh cookie on the response are both
    # credentials, so no cache may keep this response.
    response.headers["Cache-Control"] = "no-store"
    set_refresh_cookie(response, result.pair.refresh_token, settings.auth.token)
    return AccessTokenResponse(access_token=result.pair.access_token)


@router.post("/auth/refresh")
async def refresh(
    # A request with no body reads as ``{}``.
    body: Annotated[RefreshRequest, Body(default_factory=RefreshRequest)],
    request: Request,
    response: Response,
    use_case: Annotated[RefreshSession, Depends(get_refresh_session)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> TokenResponse | AccessTokenResponse:
    token_cfg = settings.auth.token
    # Body wins; fall back to the cookie. With neither, return the uniform 401
    # without invoking the use case.
    cookie_token = request.cookies.get(token_cfg.refresh_cookie_name)
    refresh_token = body.refresh_token or cookie_token
    if refresh_token is None:
        raise _unauthorized()
    # Both transports carried a token: the body wins, and the use case revokes the
    # cookie's token, which no client holds once the cookie is overwritten below.
    superseded_token = cookie_token if body.refresh_token is not None else None
    # Reuse of an already-rotated token triggers a family revocation in the use
    # case; record it as a DENIED security event attributed to the affected user
    # (FR-AUD-1). A plain unknown/expired token is not a theft signal, so it is not
    # audited. Both map to the same uniform 401.
    try:
        pair = await use_case(
            refresh_token=refresh_token, superseded_token=superseded_token
        )
    except RefreshTokenReuseError as exc:
        await recorder.record(
            AuditEvent(
                operation=ops.AUTH_REFRESH_REUSE,
                outcome=Outcome.DENIED,
                actor_id=exc.user_id,
                target_type=ops.TARGET_USER,
                target_id=exc.user_id,
            )
        )
        raise _unauthorized() from exc
    except InvalidRefreshTokenError as exc:
        raise _unauthorized() from exc
    await recorder.record(
        AuditEvent(operation=ops.AUTH_REFRESH, outcome=Outcome.SUCCESS)
    )
    # The body carries an access token, so no cache may keep this response.
    response.headers["Cache-Control"] = "no-store"
    # Rotate the cookie only for clients that carried it.
    if cookie_token is not None:
        set_refresh_cookie(response, pair.refresh_token, token_cfg)
    if body.refresh_token is None:
        return AccessTokenResponse(access_token=pair.access_token)
    return TokenResponse.from_pair(pair)


@router.post("/auth/session")
async def session(
    request: Request,
    response: Response,
    use_case: Annotated[RestoreSession, Depends(get_restore_session)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AccessTokenResponse:
    # The Web UI bootstrap: turn the httpOnly refresh cookie into a fresh access
    # token WITHOUT rotating, so a page load cannot leave a torn rotation in the
    # jar. Cookie-only: a client that holds the refresh token itself uses
    # /auth/refresh. A missing or invalid cookie returns the uniform 401.
    cookie_token = request.cookies.get(settings.auth.token.refresh_cookie_name)
    if cookie_token is None:
        raise _unauthorized()
    try:
        result = await use_case(refresh_token=cookie_token)
    except InvalidRefreshTokenError as exc:
        raise _unauthorized() from exc
    # Restore never rotates, so it trips no reuse detection. A SUCCESS row
    # attributed to the session's user stands in for that signal: it lets operators
    # see session-restore activity per user. A failed restore is not audited, as a
    # plain bad token on /refresh is not.
    await recorder.record(
        AuditEvent(
            operation=ops.AUTH_SESSION_RESTORE,
            outcome=Outcome.SUCCESS,
            actor_id=result.user_id,
            target_type=ops.TARGET_USER,
            target_id=result.user_id,
        )
    )
    # The body carries an access token, so no cache may keep it.
    response.headers["Cache-Control"] = "no-store"
    return AccessTokenResponse(access_token=result.access_token)


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    # A request with no body reads as ``{}``.
    body: Annotated[LogoutRequest, Body(default_factory=LogoutRequest)],
    request: Request,
    use_case: Annotated[Logout, Depends(get_logout)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    token_cfg = settings.auth.token
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    cookie_token = request.cookies.get(token_cfg.refresh_cookie_name)
    # Body wins; fall back to the cookie. Logout is idempotent: with no token
    # there is nothing to revoke, a clean 204 is returned (no enumeration signal).
    refresh_token = body.refresh_token or cookie_token
    if refresh_token is None:
        return response
    # Both transports carried a token: revoke the cookie's session too, so logout
    # does not leave it valid server-side with no client holding it.
    superseded_token = cookie_token if body.refresh_token is not None else None
    result = await use_case(
        refresh_token=refresh_token,
        superseded_token=superseded_token,
        user_id=UserId(body.user_id) if body.user_id is not None else None,
    )
    # Clear the cookie only for clients that carried it. Another user whose session
    # goes on keeps it.
    if cookie_token is not None and cookie_token not in result.left_alone:
        _clear_refresh_cookie(response, token_cfg)
    # Nobody signed out when no session ended, and anyone can ask with a made-up
    # token, so a row for it could be added at will. The answer is the same.
    if result.ended:
        await recorder.record(
            AuditEvent(operation=ops.AUTH_LOGOUT, outcome=Outcome.SUCCESS)
        )
    return response


def _unauthorized(*, retry_after: int | None = None) -> ProblemException:
    headers: dict[str, str] = {"WWW-Authenticate": "Bearer"}
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return problem(
        status.HTTP_401_UNAUTHORIZED,
        "invalid_credentials",
        headers=headers,
    )
