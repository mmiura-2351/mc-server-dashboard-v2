"""Endpoint tests for /auth/* and GET /users/me, with the use cases faked."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Callable
from typing import Literal

import argon2
import bcrypt
import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mc_server_dashboard_api.audit.domain.events import Outcome
from mc_server_dashboard_api.dependencies import (
    get_audit_recorder,
    get_authenticate_request,
    get_login,
    get_logout,
    get_refresh_session,
    get_restore_session,
)
from mc_server_dashboard_api.identity.adapters.password_hasher import (
    Argon2PasswordHasher,
    BcryptPasswordHasher,
)
from mc_server_dashboard_api.identity.adapters.token_service import JwtTokenService
from mc_server_dashboard_api.identity.application.login import (
    DummyPasswordHash,
    Login,
    LoginResult,
)
from mc_server_dashboard_api.identity.application.logout import Logout, LogoutResult
from mc_server_dashboard_api.identity.application.restore_session import RestoreResult
from mc_server_dashboard_api.identity.application.token_pair import TokenPair
from mc_server_dashboard_api.identity.domain.entities import (
    REVOKED_LOGOUT,
    RefreshToken,
    User,
)
from mc_server_dashboard_api.identity.domain.errors import (
    InvalidAccessTokenError,
    InvalidCredentialsError,
    InvalidRefreshTokenError,
)
from mc_server_dashboard_api.identity.domain.value_objects import (
    EmailAddress,
    RefreshTokenId,
    RotationChainId,
    UserId,
    Username,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.client_utils import enter_client
from tests.identity.fakes import (
    FakeClock,
    FakeLoginAttemptStore,
    FakeTokenService,
    FakeUnitOfWork,
    RecordingFailureDelay,
    make_authentication,
    make_brute_force_config,
    make_user,
)

# What a logout that ended a session returns.
_LOGGED_OUT = LogoutResult(ended=True, left_alone=frozenset())


class _Fake:
    def __init__(self, result: object = None, error: Exception | None = None) -> None:
        self._result = result
        self._error = error
        self.calls: list[dict[str, str]] = []

    async def __call__(self, **kwargs: str) -> object:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._result


def _provider(value: object) -> Callable[[], object]:
    # A zero-parameter provider: FastAPI must not treat a captured default as a
    # request field (which happens with ``lambda v=value: v``).
    def _provide() -> object:
        return value

    return _provide


def _set_cookie_header(resp: httpx2.Response, name: str) -> str:
    # The TestClient runs over plain HTTP, so a Secure cookie is never stored in
    # the jar; inspect the raw Set-Cookie header(s) instead.
    headers: list[str] = resp.headers.get_list("set-cookie")
    for header in headers:
        if header.startswith(f"{name}="):
            return header
    raise AssertionError(f"no Set-Cookie for {name!r} in {headers!r}")


def _assert_no_set_cookie(resp: httpx2.Response, name: str) -> None:
    headers: list[str] = resp.headers.get_list("set-cookie")
    assert not any(header.startswith(f"{name}=") for header in headers), (
        f"unexpected Set-Cookie for {name!r} in {headers!r}"
    )


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


def _client(**overrides: object) -> TestClient:
    app = _shared_app
    app.dependency_overrides.clear()
    for dependency, value in overrides.items():
        app.dependency_overrides[_PROVIDERS[dependency]] = _provider(value)
    return enter_client(TestClient(app))


_PROVIDERS = {
    "login": get_login,
    "refresh": get_refresh_session,
    "restore": get_restore_session,
    "logout": get_logout,
    "authenticate": get_authenticate_request,
    "recorder": get_audit_recorder,
}


def test_login_returns_access_token() -> None:
    fake = _Fake(
        result=LoginResult(
            pair=TokenPair(access_token="acc", refresh_token="ref"),
            user_id=uuid.uuid4(),
        )
    )
    client = _client(login=fake)
    resp = client.post("/api/auth/login", json={"username": "alice", "password": "pw"})
    assert resp.status_code == 200
    assert resp.json() == {
        "access_token": "acc",
        "token_type": "bearer",
    }


def test_login_sets_refresh_cookie_with_security_attributes() -> None:
    fake = _Fake(
        result=LoginResult(
            pair=TokenPair(access_token="acc", refresh_token="ref"),
            user_id=uuid.uuid4(),
        )
    )
    client = _client(login=fake)
    resp = client.post("/api/auth/login", json={"username": "alice", "password": "pw"})
    cookie = _set_cookie_header(resp, "mcd_refresh")
    assert "mcd_refresh=ref" in cookie
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    # Starlette renders the SameSite value lowercase.
    assert "SameSite=strict" in cookie
    assert "Path=/api/auth" in cookie
    assert "Max-Age=1209600" in cookie


def test_login_declares_no_store() -> None:
    # The body carries an access token and the response a refresh cookie, so no
    # cache may store either.
    fake = _Fake(
        result=LoginResult(
            pair=TokenPair(access_token="acc", refresh_token="ref"),
            user_id=uuid.uuid4(),
        )
    )
    client = _client(login=fake)
    resp = client.post("/api/auth/login", json={"username": "alice", "password": "pw"})
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"


def test_login_passes_resolved_client_ip_to_use_case() -> None:
    # With proxy trust off (default), the resolved IP is the immediate peer; the
    # endpoint must forward it to the use case for the per-IP counter.
    fake = _Fake(
        result=LoginResult(
            pair=TokenPair(access_token="acc", refresh_token="ref"),
            user_id=uuid.uuid4(),
        )
    )
    client = _client(login=fake)
    client.post("/api/auth/login", json={"username": "alice", "password": "pw"})
    assert fake.calls == [{"username": "alice", "password": "pw", "ip": "testclient"}]


def test_login_invalid_credentials_returns_401() -> None:
    fake = _Fake(error=InvalidCredentialsError())
    client = _client(login=fake)
    resp = client.post("/api/auth/login", json={"username": "alice", "password": "bad"})
    assert resp.status_code == 401
    # RFC 9457 problem+json end-to-end through the real app factory: the content
    # type and type URI are part of the contract, and the 401 still carries
    # WWW-Authenticate.
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.headers["www-authenticate"] == "Bearer"
    # No detail that distinguishes unknown-user from wrong-password.
    assert resp.json()["reason"] == "invalid_credentials"
    assert resp.json()["type"] == "urn:mcsd:error:invalid_credentials"


def test_login_locked_returns_retry_after_header() -> None:
    # When the use case raises InvalidCredentialsError with a retry_after
    # value, the endpoint must emit a Retry-After header.
    fake = _Fake(error=InvalidCredentialsError(retry_after=600))
    client = _client(login=fake)
    resp = client.post("/api/auth/login", json={"username": "alice", "password": "pw"})
    assert resp.status_code == 401
    assert resp.headers["retry-after"] == "600"
    # The uniform 401 posture is preserved.
    assert resp.json()["reason"] == "invalid_credentials"
    assert resp.headers["www-authenticate"] == "Bearer"


def test_login_plain_failure_has_no_retry_after_header() -> None:
    # A normal failure (no lockout/throttle) must not emit Retry-After.
    fake = _Fake(error=InvalidCredentialsError())
    client = _client(login=fake)
    resp = client.post("/api/auth/login", json={"username": "alice", "password": "bad"})
    assert resp.status_code == 401
    assert "retry-after" not in resp.headers


def test_login_over_72_byte_password_under_bcrypt_returns_uniform_401() -> None:
    # A >72-byte login password under a bcrypt-configured hasher must not 500: the
    # adapter's verify() returns False instead of raising. Wires the real Login +
    # real BcryptPasswordHasher so the actual verify() path runs end to end.
    hasher = BcryptPasswordHasher()
    now = dt.datetime(2026, 6, 4, tzinfo=dt.timezone.utc)
    user = User(
        id=UserId.new(),
        username=Username("alice"),
        email=EmailAddress("alice@example.com"),
        password_hash=bcrypt.hashpw(b"Wm7!qz#Lp2vT", bcrypt.gensalt()).decode(),
        created_at=now,
        updated_at=now,
    )
    uow = FakeUnitOfWork()
    uow.users.seed(user)
    login = Login(
        uow=uow,
        attempts=FakeLoginAttemptStore(),
        brute_force=make_brute_force_config(),
        hasher=hasher,
        dummy_password_hash=DummyPasswordHash(hasher, "dummy"),
        tokens=FakeTokenService(),
        clock=FakeClock(now),
        failure_delay=RecordingFailureDelay(),
        refresh_ttl=dt.timedelta(days=14),
    )
    client = _client(login=login)

    resp = client.post(
        "/api/auth/login", json={"username": "alice", "password": "A1!" + "x" * 100}
    )

    assert resp.status_code == 401
    assert resp.json()["reason"] == "invalid_credentials"


class _OutOfMemoryArgon2(argon2.PasswordHasher):
    """argon2-cffi whose libargon2 call fails to allocate its memory."""

    def verify(self, hash: str | bytes, password: str | bytes) -> Literal[True]:
        raise argon2.exceptions.VerificationError("Memory allocation error")


def test_login_answers_503_when_argon2_runs_out_of_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # argon2 failing to allocate memory while verifying a well-formed hash is a
    # server failure. The correct password must not be refused with the uniform 401
    # and counted as a failed attempt; the route answers a transient 503. Wires the
    # real Login + real Argon2PasswordHasher.
    hasher = Argon2PasswordHasher()
    monkeypatch.setattr(hasher, "_hasher", _OutOfMemoryArgon2())
    now = dt.datetime(2026, 6, 4, tzinfo=dt.timezone.utc)
    user = User(
        id=UserId.new(),
        username=Username("alice"),
        email=EmailAddress("alice@example.com"),
        password_hash=argon2.PasswordHasher().hash("Wm7!qz#Lp2vT"),
        created_at=now,
        updated_at=now,
    )
    uow = FakeUnitOfWork()
    uow.users.seed(user)
    attempts = FakeLoginAttemptStore()
    login = Login(
        uow=uow,
        attempts=attempts,
        brute_force=make_brute_force_config(),
        hasher=hasher,
        dummy_password_hash=DummyPasswordHash(hasher, "dummy"),
        tokens=FakeTokenService(),
        clock=FakeClock(now),
        failure_delay=RecordingFailureDelay(),
        refresh_ttl=dt.timedelta(days=14),
    )
    client = _client(login=login)

    resp = client.post(
        "/api/auth/login", json={"username": "alice", "password": "Wm7!qz#Lp2vT"}
    )

    assert resp.status_code == 503
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["reason"] == "password_verification_unavailable"
    assert attempts.attempts == []


# A cookie client may send no body at all, or an empty JSON object.
_EMPTY_BODIES = pytest.mark.parametrize(
    "body", [None, {}], ids=["no-body", "empty-object"]
)


def test_refresh_returns_new_pair() -> None:
    fake = _Fake(result=TokenPair(access_token="acc2", refresh_token="ref2"))
    client = _client(refresh=fake)
    resp = client.post("/api/auth/refresh", json={"refresh_token": "ref1"})
    assert resp.status_code == 200
    assert resp.json() == {
        "access_token": "acc2",
        "refresh_token": "ref2",
        "token_type": "bearer",
    }


@_EMPTY_BODIES
def test_refresh_by_cookie_returns_access_token_only(
    body: dict[str, str] | None,
) -> None:
    # The rotated refresh token rides the httpOnly cookie alone, so a script on the
    # page cannot read it from the body.
    fake = _Fake(result=TokenPair(access_token="acc2", refresh_token="ref2"))
    client = _client(refresh=fake)
    client.cookies.set("mcd_refresh", "ref1")
    resp = client.post("/api/auth/refresh", json=body)
    assert resp.status_code == 200
    assert resp.json() == {"access_token": "acc2", "token_type": "bearer"}
    assert "mcd_refresh=ref2" in _set_cookie_header(resp, "mcd_refresh")


def test_refresh_declares_no_store() -> None:
    # The rotated pair rides in the body.
    fake = _Fake(result=TokenPair(access_token="acc2", refresh_token="ref2"))
    client = _client(refresh=fake)
    resp = client.post("/api/auth/refresh", json={"refresh_token": "ref1"})
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"


@_EMPTY_BODIES
def test_refresh_reads_token_from_cookie_when_body_omits_it(
    body: dict[str, str] | None,
) -> None:
    # The refresh token is read from the cookie and the rotated token re-set on
    # it.
    fake = _Fake(result=TokenPair(access_token="acc2", refresh_token="ref2"))
    client = _client(refresh=fake)
    client.cookies.set("mcd_refresh", "ref1")
    resp = client.post("/api/auth/refresh", json=body)
    assert resp.status_code == 200
    assert fake.calls == [{"refresh_token": "ref1", "superseded_token": None}]
    cookie = _set_cookie_header(resp, "mcd_refresh")
    assert "mcd_refresh=ref2" in cookie
    assert "HttpOnly" in cookie


def test_refresh_prefers_body_token_over_cookie() -> None:
    # The body token wins when both are present, and
    # the superseded cookie token is forwarded for revocation.
    fake = _Fake(result=TokenPair(access_token="acc2", refresh_token="ref2"))
    client = _client(refresh=fake)
    client.cookies.set("mcd_refresh", "cookie-token")
    resp = client.post("/api/auth/refresh", json={"refresh_token": "body-token"})
    assert resp.status_code == 200
    assert fake.calls == [
        {"refresh_token": "body-token", "superseded_token": "cookie-token"}
    ]


def test_refresh_body_only_passes_no_superseded_token() -> None:
    # Single transport (body only): nothing to supersede, so the use case is called
    # without a superseded token.
    fake = _Fake(result=TokenPair(access_token="acc2", refresh_token="ref2"))
    client = _client(refresh=fake)
    resp = client.post("/api/auth/refresh", json={"refresh_token": "body-token"})
    assert resp.status_code == 200
    assert fake.calls == [{"refresh_token": "body-token", "superseded_token": None}]


def test_refresh_cookie_only_passes_no_superseded_token() -> None:
    # Single transport (cookie only): the cookie is the used token, not a
    # superseded one.
    fake = _Fake(result=TokenPair(access_token="acc2", refresh_token="ref2"))
    client = _client(refresh=fake)
    client.cookies.set("mcd_refresh", "cookie-token")
    resp = client.post("/api/auth/refresh", json={})
    assert resp.status_code == 200
    assert fake.calls == [{"refresh_token": "cookie-token", "superseded_token": None}]


def test_refresh_body_only_emits_no_set_cookie() -> None:
    # Body-only clients carried no cookie, so the rotated token must
    # not ride a Set-Cookie they never asked for.
    fake = _Fake(result=TokenPair(access_token="acc2", refresh_token="ref2"))
    client = _client(refresh=fake)
    resp = client.post("/api/auth/refresh", json={"refresh_token": "ref1"})
    assert resp.status_code == 200
    _assert_no_set_cookie(resp, "mcd_refresh")


def test_refresh_with_cookie_rotates_cookie_even_when_body_token_wins() -> None:
    # The body token is used, but because the request carried the cookie, the
    # rotated token is re-set on it so a browser session does not go stale.
    fake = _Fake(result=TokenPair(access_token="acc2", refresh_token="ref2"))
    client = _client(refresh=fake)
    client.cookies.set("mcd_refresh", "cookie-token")
    resp = client.post("/api/auth/refresh", json={"refresh_token": "body-token"})
    assert resp.status_code == 200
    assert fake.calls == [
        {"refresh_token": "body-token", "superseded_token": "cookie-token"}
    ]
    cookie = _set_cookie_header(resp, "mcd_refresh")
    assert "mcd_refresh=ref2" in cookie
    # The client sent a token in the body, so it gets that token's successor there.
    assert resp.json()["refresh_token"] == "ref2"


def test_refresh_without_body_or_cookie_returns_401() -> None:
    # No transport carries a token: uniform 401, use case not invoked.
    fake = _Fake(result=TokenPair(access_token="x", refresh_token="y"))
    client = _client(refresh=fake)
    resp = client.post("/api/auth/refresh", json={})
    assert resp.status_code == 401
    assert fake.calls == []


def test_refresh_invalid_token_returns_401() -> None:
    fake = _Fake(error=InvalidRefreshTokenError())
    client = _client(refresh=fake)
    resp = client.post("/api/auth/refresh", json={"refresh_token": "stale"})
    assert resp.status_code == 401


def test_session_returns_access_token_only() -> None:
    # A valid refresh cookie is exchanged for an access token. No refresh_token
    # in the body, no rotation.
    fake = _Fake(result=RestoreResult(access_token="acc3", user_id=uuid.uuid4()))
    client = _client(restore=fake)
    client.cookies.set("mcd_refresh", "live-cookie")
    resp = client.post("/api/auth/session")
    assert resp.status_code == 200
    assert resp.json() == {"access_token": "acc3", "token_type": "bearer"}
    assert fake.calls == [{"refresh_token": "live-cookie"}]


def test_session_declares_no_store() -> None:
    # The body carries an access token, so it is a credential too.
    fake = _Fake(result=RestoreResult(access_token="acc3", user_id=uuid.uuid4()))
    client = _client(restore=fake)
    client.cookies.set("mcd_refresh", "live-cookie")
    resp = client.post("/api/auth/session")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"


def test_session_emits_no_set_cookie() -> None:
    # Restore never rotates, so it must never re-set the refresh cookie: a page
    # load cannot leave a torn rotation in the jar.
    fake = _Fake(result=RestoreResult(access_token="acc3", user_id=uuid.uuid4()))
    client = _client(restore=fake)
    client.cookies.set("mcd_refresh", "live-cookie")
    resp = client.post("/api/auth/session")
    assert resp.status_code == 200
    _assert_no_set_cookie(resp, "mcd_refresh")


def test_session_without_cookie_returns_401() -> None:
    # No cookie carried: uniform 401, use case not invoked.
    fake = _Fake(result="acc3")
    client = _client(restore=fake)
    resp = client.post("/api/auth/session")
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == "Bearer"
    assert resp.json()["reason"] == "invalid_credentials"
    assert fake.calls == []


def test_session_invalid_token_returns_uniform_401() -> None:
    # An unknown / expired / revoked cookie is rejected with the same uniform 401.
    fake = _Fake(error=InvalidRefreshTokenError())
    client = _client(restore=fake)
    client.cookies.set("mcd_refresh", "stale-cookie")
    resp = client.post("/api/auth/session")
    assert resp.status_code == 401
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.headers["www-authenticate"] == "Bearer"
    assert resp.json()["reason"] == "invalid_credentials"


def test_logout_returns_204() -> None:
    fake = _Fake(result=_LOGGED_OUT)
    client = _client(logout=fake)
    resp = client.post("/api/auth/logout", json={"refresh_token": "ref"})
    assert resp.status_code == 204
    assert fake.calls == [
        {"refresh_token": "ref", "superseded_token": None, "user_id": None}
    ]


@_EMPTY_BODIES
def test_logout_reads_token_from_cookie_and_clears_it(
    body: dict[str, str] | None,
) -> None:
    fake = _Fake(result=_LOGGED_OUT)
    client = _client(logout=fake)
    client.cookies.set("mcd_refresh", "ref")
    resp = client.post("/api/auth/logout", json=body)
    assert resp.status_code == 204
    assert fake.calls == [
        {"refresh_token": "ref", "superseded_token": None, "user_id": None}
    ]
    cookie = _set_cookie_header(resp, "mcd_refresh")
    # Cleared: empty value plus an immediate expiry.
    assert 'mcd_refresh=""' in cookie or "mcd_refresh=;" in cookie
    assert "Path=/api/auth" in cookie


def test_logout_both_transports_forwards_superseded_cookie_token() -> None:
    # Both transports present: the body token is revoked and the superseded cookie
    # token is forwarded for revocation too.
    fake = _Fake(result=_LOGGED_OUT)
    client = _client(logout=fake)
    client.cookies.set("mcd_refresh", "cookie-token")
    resp = client.post("/api/auth/logout", json={"refresh_token": "body-token"})
    assert resp.status_code == 204
    assert fake.calls == [
        {
            "refresh_token": "body-token",
            "superseded_token": "cookie-token",
            "user_id": None,
        }
    ]


def test_logout_body_only_emits_no_clearing_set_cookie() -> None:
    # Body-only clients carried no cookie, so logout must not emit a
    # clearing Set-Cookie they never asked for.
    fake = _Fake(result=_LOGGED_OUT)
    client = _client(logout=fake)
    resp = client.post("/api/auth/logout", json={"refresh_token": "ref"})
    assert resp.status_code == 204
    assert fake.calls == [
        {"refresh_token": "ref", "superseded_token": None, "user_id": None}
    ]
    _assert_no_set_cookie(resp, "mcd_refresh")


@pytest.mark.parametrize(
    ("body_token", "left_alone", "cleared", "recorded"),
    [
        (None, {"cookie"}, False, False),
        ("body", {"cookie"}, False, True),
        ("body", {"body"}, True, True),
        ("body", {"body", "cookie"}, False, False),
    ],
    ids=["cookie-theirs", "body-own-cookie-theirs", "body-theirs-cookie-own", "both"],
)
def test_logout_leaves_another_users_cookie_and_records_what_it_ended(
    body_token: str | None, left_alone: set[str], cleared: bool, recorded: bool
) -> None:
    fake = _Fake(result=LogoutResult(ended=recorded, left_alone=frozenset(left_alone)))
    recorder = RecordingAuditRecorder()
    client = _client(logout=fake, recorder=recorder)
    client.cookies.set("mcd_refresh", "cookie")
    user_id = uuid.uuid4()
    body = {"user_id": str(user_id)}
    if body_token is not None:
        body["refresh_token"] = body_token
    resp = client.post("/api/auth/logout", json=body)
    assert resp.status_code == 204
    assert fake.calls == [
        {
            "refresh_token": body_token or "cookie",
            "superseded_token": "cookie" if body_token else None,
            "user_id": UserId(user_id),
        }
    ]
    assert ("set-cookie" in resp.headers) is cleared
    assert [e.operation for e in recorder.events] == ["auth:logout"] * recorded


def test_logout_without_body_or_cookie_returns_204() -> None:
    # Idempotent: nothing to revoke, still a clean 204, use case not invoked.
    fake = _Fake(result=_LOGGED_OUT)
    client = _client(logout=fake)
    resp = client.post("/api/auth/logout", json={})
    assert resp.status_code == 204
    assert fake.calls == []
    # No cookie was carried, so none is cleared.
    _assert_no_set_cookie(resp, "mcd_refresh")


@pytest.mark.parametrize("transport", ["body", "cookie"])
@pytest.mark.parametrize(
    ("token", "recorded"),
    [("live", True), ("unknown", False), ("expired", False), ("logged-out", False)],
)
def test_logout_is_audited_only_when_it_ends_a_session(
    token: str, recorded: bool, transport: str
) -> None:
    now = dt.datetime(2026, 6, 4, tzinfo=dt.timezone.utc)
    uow = FakeUnitOfWork()
    for secret, issued_at, revoked_at in (
        ("live", now, None),
        ("expired", now - dt.timedelta(days=15), None),
        ("logged-out", now, now),
    ):
        uow.refresh_tokens.seed(
            RefreshToken(
                id=RefreshTokenId.new(),
                user_id=UserId.new(),
                chain_id=RotationChainId.new(),
                token_hash=f"hash::{secret}",
                issued_at=issued_at,
                expires_at=issued_at + dt.timedelta(days=14),
                revoked_at=revoked_at,
                revoked_reason=REVOKED_LOGOUT if revoked_at is not None else None,
            )
        )
    recorder = RecordingAuditRecorder()
    logout = Logout(uow=uow, tokens=FakeTokenService(), clock=FakeClock(now))
    client = _client(logout=logout, recorder=recorder)
    if transport == "cookie":
        client.cookies.set("mcd_refresh", token)

    resp = client.post(
        "/api/auth/logout",
        json={"refresh_token": token} if transport == "body" else {},
    )

    # The same answer for every token.
    assert (resp.status_code, resp.content) == (204, b"")
    assert ("set-cookie" in resp.headers) is (transport == "cookie")
    assert [(e.operation, e.outcome) for e in recorder.events] == [
        ("auth:logout", Outcome.SUCCESS)
    ] * recorded


def test_me_returns_user_with_valid_bearer() -> None:
    user = make_user()
    fake = _Fake(result=make_authentication(user))
    client = _client(authenticate=fake)
    resp = client.get("/api/users/me", headers={"Authorization": "Bearer good-token"})
    assert resp.status_code == 200
    assert resp.json()["username"] == "alice"
    assert fake.calls == [{"access_token": "good-token"}]


def test_me_declares_no_store() -> None:
    # Per-user data rather than a credential, but the same rule: never stored
    # by a cache that a second user could read it from.
    fake = _Fake(result=make_authentication())
    client = _client(authenticate=fake)
    resp = client.get("/api/users/me", headers={"Authorization": "Bearer good-token"})
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"


def test_me_without_bearer_returns_401() -> None:
    fake = _Fake(result=make_authentication())
    client = _client(authenticate=fake)
    resp = client.get("/api/users/me")
    assert resp.status_code == 401


def test_me_with_invalid_token_returns_401() -> None:
    fake = _Fake(error=InvalidAccessTokenError())
    client = _client(authenticate=fake)
    resp = client.get("/api/users/me", headers={"Authorization": "Bearer bad"})
    assert resp.status_code == 401
    assert resp.json()["reason"] == "invalid_token"


# The username's cap is 512, not the 64-character write cap, so a username stored
# before that cap can still sign in, and a name the attempt store's index always
# takes. The password's is a DoS bound of 1024.


@pytest.mark.parametrize(("field", "cap"), [("username", 512), ("password", 1024)])
def test_login_accepts_a_field_at_the_cap(field: str, cap: int) -> None:
    fake = _Fake(error=InvalidCredentialsError())
    client = _client(login=fake)
    resp = client.post(
        "/api/auth/login",
        json={"username": "alice", "password": "pw", field: "x" * cap},
    )
    assert resp.status_code == 401
    assert fake.calls[0][field] == "x" * cap


@pytest.mark.parametrize(("field", "cap"), [("username", 512), ("password", 1024)])
def test_login_rejects_a_field_past_the_cap(field: str, cap: int) -> None:
    fake = _Fake(error=InvalidCredentialsError())
    client = _client(login=fake)
    resp = client.post(
        "/api/auth/login",
        json={"username": "alice", "password": "pw", field: "x" * (cap + 1)},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "validation_error"
    assert fake.calls == []


# U+001C is whitespace to str.strip(), which the account lookup trims with.
@pytest.mark.parametrize("username", ["   ", "\t\n", "\x1c"])
def test_login_rejects_a_whitespace_only_username(username: str) -> None:
    # The lookup trims the name to nothing: a malformed body, not a refused
    # login.
    fake = _Fake(error=InvalidCredentialsError())
    client = _client(login=fake)
    resp = client.post("/api/auth/login", json={"username": username, "password": "pw"})
    assert resp.status_code == 422
    assert resp.json()["reason"] == "validation_error"
    assert fake.calls == []


# A DoS bound of 256 characters on the body's refresh token; a real one is 43.


def _real_refresh_token() -> str:
    """A refresh secret exactly as the adapter issues it."""

    hour = dt.timedelta(hours=1)
    service = JwtTokenService(
        signing_key="0123456789abcdef0123456789abcdef",
        algorithm="HS256",
        access_ttl=hour,
        download_grant_ttl=hour,
        download_cookie_ttl=hour,
        clock=FakeClock(dt.datetime(2026, 6, 4, tzinfo=dt.timezone.utc)),
    )
    return service.issue_refresh_token().secret


@pytest.mark.parametrize("route", ["refresh", "logout"])
@pytest.mark.parametrize(
    "token", [_real_refresh_token(), "A" * 256], ids=["real", "at-cap"]
)
def test_refresh_and_logout_accept_a_token_within_the_cap(
    route: str, token: str
) -> None:
    pair = TokenPair(access_token="acc2", refresh_token="ref2")
    fake = _Fake(result=pair if route == "refresh" else _LOGGED_OUT)
    client = _client(**{route: fake})
    resp = client.post(f"/api/auth/{route}", json={"refresh_token": token})
    assert resp.status_code in (200, 204)
    assert fake.calls[0]["refresh_token"] == token


@pytest.mark.parametrize("route", ["refresh", "logout"])
def test_refresh_and_logout_reject_a_token_past_the_cap(route: str) -> None:
    fake = _Fake(result=TokenPair(access_token="acc2", refresh_token="ref2"))
    client = _client(**{route: fake})
    resp = client.post(f"/api/auth/{route}", json={"refresh_token": "A" * 257})
    assert resp.status_code == 422
    assert resp.json()["reason"] == "validation_error"
    assert fake.calls == []
