"""Unit tests for the session-management use cases (issue #387).

Cover the three use cases against fakes (no DB, NFR-TEST-1):

- :class:`ListSessions` returns only the caller's active sessions.
- :class:`RevokeSession` revokes only the caller's own session and reports a miss
  (so the edge can 404) for an unknown id or one owned by another user.
- :class:`RevokeOtherSessions` keeps the presented session alive and revokes the
  rest, and revoked sessions can no longer refresh.
"""

from __future__ import annotations

import datetime as dt

import pytest

from mc_server_dashboard_api.identity.application.list_sessions import ListSessions
from mc_server_dashboard_api.identity.application.refresh_session import RefreshSession
from mc_server_dashboard_api.identity.application.revoke_other_sessions import (
    RevokeOtherSessions,
)
from mc_server_dashboard_api.identity.application.revoke_session import RevokeSession
from mc_server_dashboard_api.identity.domain.entities import (
    REVOKED_ROTATED,
    REVOKED_SUPERSEDED,
    REVOKED_USER,
    RefreshToken,
)
from mc_server_dashboard_api.identity.domain.errors import RefreshTokenReuseError
from mc_server_dashboard_api.identity.domain.value_objects import (
    RefreshTokenId,
    RotationChainId,
    UserId,
)
from tests.identity.fakes import FakeClock, FakeTokenService, FakeUnitOfWork

_NOW = dt.datetime(2026, 6, 4, tzinfo=dt.timezone.utc)
_TTL = dt.timedelta(days=14)


def _token(
    *,
    user_id: UserId,
    secret: str,
    issued_at: dt.datetime = _NOW,
    expires_at: dt.datetime | None = None,
    revoked_at: dt.datetime | None = None,
    revoked_reason: str | None = None,
    chain_id: RotationChainId | None = None,
) -> RefreshToken:
    return RefreshToken(
        id=RefreshTokenId.new(),
        user_id=user_id,
        chain_id=chain_id or RotationChainId.new(),
        token_hash=f"hash::{secret}",
        issued_at=issued_at,
        expires_at=expires_at or (issued_at + _TTL),
        revoked_at=revoked_at,
        revoked_reason=revoked_reason,
    )


# --- ListSessions ----------------------------------------------------------


async def test_list_returns_only_callers_active_sessions() -> None:
    uow = FakeUnitOfWork()
    alice = UserId.new()
    bob = UserId.new()
    active = _token(user_id=alice, secret="a-active")
    uow.refresh_tokens.seed(active)
    # Excluded: revoked, expired, and another user's token.
    uow.refresh_tokens.seed(_token(user_id=alice, secret="a-revoked", revoked_at=_NOW))
    uow.refresh_tokens.seed(
        _token(
            user_id=alice,
            secret="a-expired",
            issued_at=_NOW - 2 * _TTL,
            expires_at=_NOW - _TTL,
        )
    )
    uow.refresh_tokens.seed(_token(user_id=bob, secret="b-active"))

    use_case = ListSessions(uow=uow, clock=FakeClock(_NOW))
    sessions = await use_case(user_id=alice)

    assert [s.id for s in sessions] == [active.id]


async def test_list_orders_newest_first() -> None:
    uow = FakeUnitOfWork()
    alice = UserId.new()
    older = _token(user_id=alice, secret="older", issued_at=_NOW - dt.timedelta(days=1))
    newer = _token(user_id=alice, secret="newer", issued_at=_NOW)
    uow.refresh_tokens.seed(older)
    uow.refresh_tokens.seed(newer)

    sessions = await ListSessions(uow=uow, clock=FakeClock(_NOW))(user_id=alice)

    assert [s.id for s in sessions] == [newer.id, older.id]


# --- RevokeSession ---------------------------------------------------------


async def test_revoke_one_revokes_only_the_target_with_user_reason() -> None:
    uow = FakeUnitOfWork()
    alice = UserId.new()
    target = _token(user_id=alice, secret="target")
    other = _token(user_id=alice, secret="other")
    uow.refresh_tokens.seed(target)
    uow.refresh_tokens.seed(other)

    revoked = await RevokeSession(uow=uow, clock=FakeClock(_NOW))(
        user_id=alice, session_id=target.chain_id
    )

    assert revoked is True
    assert uow.refresh_tokens.by_hash["hash::target"].revoked_at == _NOW
    assert uow.refresh_tokens.by_hash["hash::target"].revoked_reason == REVOKED_USER
    assert uow.refresh_tokens.by_hash["hash::other"].revoked_at is None
    assert uow.commits == 1


async def test_revoke_one_with_a_listed_id_ends_the_session_a_refresh_extended() -> (
    None
):
    # The listed id names the session, not its token row: a refresh after the
    # listing changes nothing about what it ends (issue #4829).
    uow = FakeUnitOfWork()
    alice = UserId.new()
    uow.refresh_tokens.seed(_token(user_id=alice, secret="login"))
    (listed,) = await ListSessions(uow=uow, clock=FakeClock(_NOW))(user_id=alice)
    tokens = FakeTokenService()
    refresh = RefreshSession(
        uow=uow,
        tokens=tokens,
        clock=FakeClock(_NOW),
        refresh_ttl=_TTL,
        reuse_grace=dt.timedelta(seconds=60),
    )
    newest = (await refresh(refresh_token="login")).refresh_token

    revoked = await RevokeSession(uow=uow, clock=FakeClock(_NOW))(
        user_id=alice, session_id=listed.chain_id
    )

    assert revoked is True
    with pytest.raises(RefreshTokenReuseError):
        await refresh(refresh_token=newest)


async def test_revoke_one_unknown_id_reports_miss() -> None:
    uow = FakeUnitOfWork()
    alice = UserId.new()
    uow.refresh_tokens.seed(_token(user_id=alice, secret="alice"))

    revoked = await RevokeSession(uow=uow, clock=FakeClock(_NOW))(
        user_id=alice, session_id=RotationChainId.new()
    )

    assert revoked is False


async def test_revoke_one_other_users_session_reports_miss_and_keeps_it() -> None:
    uow = FakeUnitOfWork()
    alice = UserId.new()
    bob = UserId.new()
    bobs = _token(user_id=bob, secret="bobs")
    uow.refresh_tokens.seed(bobs)

    # Alice tries to revoke Bob's session by its real id: a miss, and Bob's
    # session stays active (cross-user isolation).
    revoked = await RevokeSession(uow=uow, clock=FakeClock(_NOW))(
        user_id=alice, session_id=bobs.chain_id
    )

    assert revoked is False
    assert uow.refresh_tokens.by_hash["hash::bobs"].revoked_at is None


# --- RevokeOtherSessions ---------------------------------------------------


def _revoke_others(uow: FakeUnitOfWork) -> RevokeOtherSessions:
    return RevokeOtherSessions(
        uow=uow, tokens=FakeTokenService(), clock=FakeClock(_NOW)
    )


async def test_revoke_others_keeps_current_and_revokes_rest() -> None:
    uow = FakeUnitOfWork()
    alice = UserId.new()
    bob = UserId.new()
    current = _token(user_id=alice, secret="current")
    other = _token(user_id=alice, secret="other")
    bobs = _token(user_id=bob, secret="bobs")
    for tok in (current, other, bobs):
        uow.refresh_tokens.seed(tok)

    await _revoke_others(uow)(user_id=alice, current_refresh_token="current")

    assert uow.refresh_tokens.by_hash["hash::current"].revoked_at is None
    assert uow.refresh_tokens.by_hash["hash::other"].revoked_at == _NOW
    assert uow.refresh_tokens.by_hash["hash::other"].revoked_reason == REVOKED_USER
    # Another user's session is untouched (cross-user isolation).
    assert uow.refresh_tokens.by_hash["hash::bobs"].revoked_at is None
    assert uow.commits == 1


async def test_revoke_others_without_token_revokes_all_of_callers() -> None:
    uow = FakeUnitOfWork()
    alice = UserId.new()
    one = _token(user_id=alice, secret="one")
    two = _token(user_id=alice, secret="two")
    uow.refresh_tokens.seed(one)
    uow.refresh_tokens.seed(two)

    await _revoke_others(uow)(user_id=alice, current_refresh_token=None)

    assert uow.refresh_tokens.by_hash["hash::one"].revoked_at == _NOW
    assert uow.refresh_tokens.by_hash["hash::two"].revoked_at == _NOW


async def test_revoked_session_can_no_longer_refresh() -> None:
    uow = FakeUnitOfWork()
    alice = UserId.new()
    current = _token(user_id=alice, secret="current")
    other = _token(user_id=alice, secret="other")
    uow.refresh_tokens.seed(current)
    uow.refresh_tokens.seed(other)

    await _revoke_others(uow)(user_id=alice, current_refresh_token="current")

    refresh = RefreshSession(
        uow=uow,
        tokens=FakeTokenService(),
        clock=FakeClock(_NOW),
        refresh_ttl=_TTL,
        reuse_grace=dt.timedelta(seconds=10),
    )
    # The revoked "other" session is user-revoked, never graced: refreshing it is
    # rejected (and trips the theft path, revoking the family).
    try:
        await refresh(refresh_token="other")
    except Exception as exc:  # noqa: BLE001 - assert the type below
        assert "RefreshToken" in type(exc).__name__
    else:  # pragma: no cover - the refresh must be rejected
        raise AssertionError("expected the revoked session to be unrefreshable")


async def test_revoke_others_by_session_id_keeps_that_session() -> None:
    """keep_session_id identifies the session to spare by its id (issue #606)."""
    uow = FakeUnitOfWork()
    alice = UserId.new()
    bob = UserId.new()
    current_id = RotationChainId.new()
    current = _token(user_id=alice, secret="current", chain_id=current_id)
    other = _token(user_id=alice, secret="other")
    bobs = _token(user_id=bob, secret="bobs")
    for tok in (current, other, bobs):
        uow.refresh_tokens.seed(tok)

    await _revoke_others(uow)(
        user_id=alice, current_refresh_token=None, keep_session_id=current_id
    )

    assert uow.refresh_tokens.by_hash["hash::current"].revoked_at is None
    assert uow.refresh_tokens.by_hash["hash::other"].revoked_at == _NOW
    assert uow.refresh_tokens.by_hash["hash::other"].revoked_reason == REVOKED_USER
    # Another user's session is untouched (cross-user isolation).
    assert uow.refresh_tokens.by_hash["hash::bobs"].revoked_at is None
    assert uow.commits == 1


async def test_revoke_others_keep_session_id_without_refresh_token_revokes_rest() -> (
    None
):
    """keep_session_id alone (no refresh token) keeps only the named session."""
    uow = FakeUnitOfWork()
    alice = UserId.new()
    keep_id = RotationChainId.new()
    kept = _token(user_id=alice, secret="kept", chain_id=keep_id)
    gone1 = _token(user_id=alice, secret="gone1")
    gone2 = _token(user_id=alice, secret="gone2")
    for tok in (kept, gone1, gone2):
        uow.refresh_tokens.seed(tok)

    await _revoke_others(uow)(
        user_id=alice, current_refresh_token=None, keep_session_id=keep_id
    )

    assert uow.refresh_tokens.by_hash["hash::kept"].revoked_at is None
    assert uow.refresh_tokens.by_hash["hash::gone1"].revoked_at == _NOW
    assert uow.refresh_tokens.by_hash["hash::gone2"].revoked_at == _NOW


# --- Issue #2172: revoke-others closes the rotated-predecessor grace escape --


async def test_revoke_others_stolen_rotated_predecessor_rejected() -> None:
    """A stolen rotated predecessor cannot replay after revoke-others (#2172).

    Scenario: token A was rotated to B at T0. A is stolen. The user triggers
    "log out other devices" keeping session C at T0+10s. The attacker presents
    A at T0+20s (within the 60s grace window). Because revoke_all_for_user_except
    re-stamps A from 'rotated' to 'user_revoked', the grace check rejects it.
    """
    uow = FakeUnitOfWork()
    alice = UserId.new()
    t0 = _NOW
    grace = dt.timedelta(seconds=60)

    # A was rotated at T0 — the stolen predecessor.
    stolen_a = _token(
        user_id=alice,
        secret="stolen-a",
        revoked_at=t0,
        revoked_reason=REVOKED_ROTATED,
    )
    # B is A's successor, still active.
    successor_b = _token(user_id=alice, secret="successor-b")
    # C is the session the user keeps.
    kept_c = _token(user_id=alice, secret="kept-c")
    for tok in (stolen_a, successor_b, kept_c):
        uow.refresh_tokens.seed(tok)

    # T0+10s: user triggers "log out other devices" keeping C.
    t_revoke = t0 + dt.timedelta(seconds=10)
    await RevokeOtherSessions(
        uow=uow, tokens=FakeTokenService(), clock=FakeClock(t_revoke)
    )(user_id=alice, current_refresh_token="kept-c")

    # T0+20s: attacker presents stolen token A — still within the 60s window
    # since A's original revoked_at (T0), but reason is now 'user_revoked'
    # so the grace check must reject it.
    t_attack = t0 + dt.timedelta(seconds=20)
    refresh = RefreshSession(
        uow=uow,
        tokens=FakeTokenService(),
        clock=FakeClock(t_attack),
        refresh_ttl=_TTL,
        reuse_grace=grace,
    )
    with pytest.raises(RefreshTokenReuseError):
        await refresh(refresh_token="stolen-a")


async def test_revoke_others_restamps_rotated_preserving_revoked_at() -> None:
    """After revoke-others: rotated predecessor's reason changes, revoked_at stays;
    superseded rows untouched; other users untouched (#2172)."""
    uow = FakeUnitOfWork()
    alice = UserId.new()
    bob = UserId.new()
    t_rotated = _NOW - dt.timedelta(seconds=30)

    rotated_pred = _token(
        user_id=alice,
        secret="rotated-pred",
        revoked_at=t_rotated,
        revoked_reason=REVOKED_ROTATED,
    )
    superseded_tok = _token(
        user_id=alice,
        secret="superseded-tok",
        revoked_at=t_rotated,
        revoked_reason=REVOKED_SUPERSEDED,
    )
    active_other = _token(user_id=alice, secret="active-other")
    kept = _token(user_id=alice, secret="kept")
    bobs = _token(user_id=bob, secret="bobs")
    for tok in (rotated_pred, superseded_tok, active_other, kept, bobs):
        uow.refresh_tokens.seed(tok)

    await _revoke_others(uow)(user_id=alice, current_refresh_token="kept")

    # Rotated predecessor: reason changed to 'user_revoked', revoked_at preserved.
    rp = uow.refresh_tokens.by_hash["hash::rotated-pred"]
    assert rp.revoked_at == t_rotated
    assert rp.revoked_reason == REVOKED_USER

    # Superseded: untouched (not in the WHERE clause).
    sp = uow.refresh_tokens.by_hash["hash::superseded-tok"]
    assert sp.revoked_at == t_rotated
    assert sp.revoked_reason == REVOKED_SUPERSEDED

    # Active other: newly revoked.
    ao = uow.refresh_tokens.by_hash["hash::active-other"]
    assert ao.revoked_at == _NOW
    assert ao.revoked_reason == REVOKED_USER

    # Kept session: untouched.
    assert uow.refresh_tokens.by_hash["hash::kept"].revoked_at is None

    # Other user: untouched.
    assert uow.refresh_tokens.by_hash["hash::bobs"].revoked_at is None


async def test_revoke_others_kept_sessions_rotated_predecessor_restamped() -> None:
    """Tradeoff: the kept session C's own rotated predecessor P is re-stamped;
    retrying with P raises RefreshTokenReuseError (#2172).

    This is an accepted regression vs. the predecessor being graceable -- the
    security fix (closing the grace escape) takes priority over preserving
    retry semantics for the kept session's predecessor chain.
    """
    uow = FakeUnitOfWork()
    alice = UserId.new()
    grace = dt.timedelta(seconds=60)

    # P was rotated to C at T0.
    t0 = _NOW
    predecessor_p = _token(
        user_id=alice,
        secret="predecessor-p",
        revoked_at=t0,
        revoked_reason=REVOKED_ROTATED,
    )
    kept_c = _token(user_id=alice, secret="kept-c")
    other = _token(user_id=alice, secret="other")
    for tok in (predecessor_p, kept_c, other):
        uow.refresh_tokens.seed(tok)

    # T0+5s: user revokes other sessions, keeping C.
    t_revoke = t0 + dt.timedelta(seconds=5)
    await RevokeOtherSessions(
        uow=uow, tokens=FakeTokenService(), clock=FakeClock(t_revoke)
    )(user_id=alice, current_refresh_token="kept-c")

    # P is re-stamped to 'user_revoked' (no longer graceable).
    p = uow.refresh_tokens.by_hash["hash::predecessor-p"]
    assert p.revoked_reason == REVOKED_USER
    assert p.revoked_at == t0  # preserved

    # T0+10s: retry with P (within the original 60s window) is rejected.
    t_retry = t0 + dt.timedelta(seconds=10)
    refresh = RefreshSession(
        uow=uow,
        tokens=FakeTokenService(),
        clock=FakeClock(t_retry),
        refresh_ttl=_TTL,
        reuse_grace=grace,
    )
    with pytest.raises(RefreshTokenReuseError):
        await refresh(refresh_token="predecessor-p")
