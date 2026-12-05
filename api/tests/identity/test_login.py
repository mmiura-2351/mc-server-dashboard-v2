"""Unit tests for the Login use case against faked Ports.

Covers the success path (a pair is issued and the refresh row persisted), and
the uniform-failure posture: unknown-user and wrong-password are the same error,
both run the artificial-delay hook, and neither commits a token row.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Callable
from dataclasses import replace

import pytest

from mc_server_dashboard_api.identity.application.login import DummyPasswordHash, Login
from mc_server_dashboard_api.identity.domain.brute_force import backoff_cap_count
from mc_server_dashboard_api.identity.domain.errors import (
    InvalidCredentialsError,
    PasswordVerificationUnavailableError,
)
from mc_server_dashboard_api.identity.domain.login_attempt_store import Lockout
from tests.identity.fakes import (
    FakeClock,
    FakeLoginAttemptStore,
    FakeTokenService,
    FakeUnitOfWork,
    RecordingFailureDelay,
    StubHasher,
    make_brute_force_config,
    make_user,
)

_NOW = dt.datetime(2026, 6, 4, tzinfo=dt.timezone.utc)
_PASSWORD = "Wm7!qz#Lp2vT"
_REFRESH_TTL = dt.timedelta(days=14)


def _login(
    uow: FakeUnitOfWork,
    delay: RecordingFailureDelay,
    attempts: FakeLoginAttemptStore | None = None,
    *,
    now: dt.datetime = _NOW,
    hasher: StubHasher | None = None,
) -> Login:
    return Login(
        uow=uow,
        attempts=attempts or FakeLoginAttemptStore(),
        brute_force=make_brute_force_config(),
        hasher=hasher or StubHasher(),
        dummy_password_hash=DummyPasswordHash(StubHasher(), "__dummy__"),
        tokens=FakeTokenService(),
        clock=FakeClock(now),
        failure_delay=delay,
        refresh_ttl=_REFRESH_TTL,
    )


async def test_login_success_issues_pair_and_persists_refresh() -> None:
    user = make_user(password=_PASSWORD)
    uow = FakeUnitOfWork()
    uow.users.seed(user)
    delay = RecordingFailureDelay()

    result = await _login(uow, delay)(username="alice", password=_PASSWORD)

    assert result.user_id == user.id.value
    pair = result.pair
    assert pair.access_token == f"access::{user.id.value}"
    assert pair.refresh_token == "refresh-secret-1"
    stored = uow.refresh_tokens.by_hash["hash::refresh-secret-1"]
    assert stored.user_id == user.id
    assert stored.issued_at == _NOW
    assert stored.expires_at == _NOW + _REFRESH_TTL
    assert uow.commits == 1
    assert delay.calls == 0


async def test_each_login_starts_its_own_rotation_chain() -> None:
    # Two sign-ins are two sessions: logging one out must not reach the other
    # (issue #3249).
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    login = _login(uow, RecordingFailureDelay())

    await login(username="alice", password=_PASSWORD)
    await login(username="alice", password=_PASSWORD)

    first = uow.refresh_tokens.by_hash["hash::refresh-secret-1"]
    second = uow.refresh_tokens.by_hash["hash::refresh-secret-2"]
    assert first.chain_id != second.chain_id


async def test_login_wrong_password_is_uniform_failure() -> None:
    user = make_user(password=_PASSWORD)
    uow = FakeUnitOfWork()
    uow.users.seed(user)
    delay = RecordingFailureDelay()

    with pytest.raises(InvalidCredentialsError):
        await _login(uow, delay)(username="alice", password="wrong-password")

    assert uow.refresh_tokens.by_hash == {}
    assert uow.commits == 0
    assert delay.calls == 1


async def test_login_unknown_user_is_same_error_as_wrong_password() -> None:
    uow = FakeUnitOfWork()  # no users seeded
    delay = RecordingFailureDelay()

    with pytest.raises(InvalidCredentialsError):
        await _login(uow, delay)(username="ghost", password=_PASSWORD)

    assert uow.refresh_tokens.by_hash == {}
    assert uow.commits == 0
    assert delay.calls == 1


async def test_login_deactivated_user_is_uniform_failure() -> None:
    # A deactivated account, even with the right password, fails with the same
    # uniform error and the same artificial delay as a wrong password -- no
    # response/timing oracle distinguishing the two (#278). The check runs after
    # the password verify (asserted by the delay being applied), so a deactivated
    # account is indistinguishable from a wrong password to a probing caller.
    user = make_user(password=_PASSWORD, active=False)
    uow = FakeUnitOfWork()
    uow.users.seed(user)
    delay = RecordingFailureDelay()

    with pytest.raises(InvalidCredentialsError):
        await _login(uow, delay)(username="alice", password=_PASSWORD)

    assert uow.refresh_tokens.by_hash == {}
    assert uow.commits == 0
    assert delay.calls == 1


async def test_login_deactivated_failure_records_deactivated_reason() -> None:
    # The forensic reason on the attempt row is "deactivated" (never surfaced).
    user = make_user(password=_PASSWORD, active=False)
    uow = FakeUnitOfWork()
    uow.users.seed(user)
    attempts = FakeLoginAttemptStore()
    delay = RecordingFailureDelay()

    with pytest.raises(InvalidCredentialsError):
        await _login(uow, delay, attempts)(username="alice", password=_PASSWORD)

    assert [a[3] for a in attempts.attempts] == ["deactivated"]


class _ChangingHasher(StubHasher):
    """Lets a concurrent change of the user commit while the password verifies."""

    def __init__(self, change: Callable[[], None]) -> None:
        super().__init__()
        self._change = change

    async def verify(self, plaintext: str, password_hash: str) -> bool:
        verified = await super().verify(plaintext, password_hash)
        self._change()
        return verified


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("password", "wrong_password"),
        ("deactivate", "deactivated"),
        ("delete", "unknown_user"),
    ],
)
async def test_credentials_changed_while_verifying_refuse_the_login(
    change: str, reason: str
) -> None:
    # A password change, deactivation or deletion that commits after the
    # password verified, but before the session is stored, has already revoked
    # the user's sessions; the login re-checks under the session lock and must
    # not store one the revocation never saw (issue #3254).
    user = make_user(password=_PASSWORD)
    uow = FakeUnitOfWork()
    uow.users.seed(user)
    attempts = FakeLoginAttemptStore()

    def concurrent_change() -> None:
        if change == "password":
            uow.users.seed(replace(user, password_hash="hashed::Np4@xZ#Lq9wR"))
        elif change == "deactivate":
            uow.users.seed(replace(user, active=False))
        else:
            del uow.users.by_id[user.id]

    login = _login(
        uow,
        RecordingFailureDelay(),
        attempts,
        hasher=_ChangingHasher(concurrent_change),
    )
    with pytest.raises(InvalidCredentialsError):
        await login(username="alice", password=_PASSWORD)

    assert uow.refresh_tokens.by_hash == {}
    assert uow.commits == 0
    assert [a[3] for a in attempts.attempts] == [reason]


class _FailingHasher(StubHasher):
    """A hasher whose verifier itself fails, as argon2 does out of memory."""

    async def verify(self, plaintext: str, password_hash: str) -> bool:
        await super().verify(plaintext, password_hash)
        raise PasswordVerificationUnavailableError


@pytest.mark.parametrize(
    "prior",
    [None, Lockout(locked_until=_NOW - dt.timedelta(seconds=1), lockout_count=2)],
)
@pytest.mark.parametrize("username", ["alice", "ghost"])
async def test_verifier_failure_is_no_failed_attempt(
    username: str, prior: Lockout | None
) -> None:
    # The password was never judged, so the attempt is not a credential failure:
    # nothing is recorded, no lockout advances, and no failure delay runs; the
    # error propagates for the edge to answer 503 (issue #3749). "ghost" is the
    # unknown-user path, which verifies against the dummy hash. One failure
    # short of the threshold, recording the attempt locked the account before
    # the check (#4534); the failed check puts the prior lockout state back.
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    attempts = FakeLoginAttemptStore()
    earlier = [(username, "203.0.113.7", False, "wrong_password", _NOW)] * (
        make_brute_force_config().username_threshold - 1
    )
    for name, ip, success, reason, at in earlier:
        await attempts.record_attempt(
            username=name, ip=ip, success=success, failure_reason=reason, at=at
        )
    if prior is not None:
        attempts.lockouts[username] = prior
    delay = RecordingFailureDelay()
    login = _login(uow, delay, attempts, hasher=_FailingHasher())

    with pytest.raises(PasswordVerificationUnavailableError):
        await login(username=username, password=_PASSWORD, ip="203.0.113.7")

    assert attempts.attempts == earlier
    assert attempts.lockouts == ({} if prior is None else {username: prior})
    assert delay.calls == 0
    assert uow.refresh_tokens.by_hash == {}


class _CountingHasher(StubHasher):
    """Counts ``hash`` calls; the first ``failures`` fail, as argon2 out of memory."""

    def __init__(self, failures: int = 0) -> None:
        super().__init__()
        self.hash_calls = 0
        self._failures = failures

    async def hash(self, plaintext: str) -> str:
        self.hash_calls += 1
        # Yield to the loop, as the real adapter does while its KDF runs off it,
        # so concurrent callers overlap.
        await asyncio.sleep(0)
        if self.hash_calls <= self._failures:
            raise PasswordVerificationUnavailableError
        return await super().hash(plaintext)


@pytest.mark.parametrize("username", ["alice", "ghost"])
async def test_dummy_hash_build_failure_is_no_failed_attempt(username: str) -> None:
    # Failing to build the dummy hash is a hasher failure like any other (a 503
    # with nothing recorded, #3832). The known user "alice" fails too: had only
    # the unknown-user path needed the dummy, the status would tell them apart.
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    attempts = FakeLoginAttemptStore()
    delay = RecordingFailureDelay()
    login = replace(
        _login(uow, delay, attempts),
        dummy_password_hash=DummyPasswordHash(_CountingHasher(failures=1), "x"),
    )

    with pytest.raises(PasswordVerificationUnavailableError):
        await login(username=username, password=_PASSWORD, ip="203.0.113.7")

    assert attempts.attempts == []
    assert attempts.lockouts == {}
    assert delay.calls == 0
    assert uow.refresh_tokens.by_hash == {}


async def test_a_blocked_login_does_not_build_the_dummy_hash() -> None:
    # A blocked login verifies nothing, so it needs no dummy hash: it keeps its
    # uniform 401 and Retry-After even while the hasher cannot build one.
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    attempts = FakeLoginAttemptStore()
    await attempts.lock(
        "alice", locked_until=_NOW + dt.timedelta(minutes=10), lockout_count=1
    )
    hasher = _CountingHasher(failures=1)
    login = replace(
        _login(uow, RecordingFailureDelay(), attempts),
        dummy_password_hash=DummyPasswordHash(hasher, "x"),
    )

    with pytest.raises(InvalidCredentialsError) as exc_info:
        await login(username="alice", password=_PASSWORD, ip="198.51.100.1")

    assert exc_info.value.retry_after == 600
    assert hasher.hash_calls == 0


async def test_a_failed_dummy_hash_build_is_not_kept() -> None:
    hasher = _CountingHasher(failures=1)
    dummy = DummyPasswordHash(hasher, "__dummy__")

    with pytest.raises(PasswordVerificationUnavailableError):
        await dummy.get()
    assert await dummy.get() == "hashed::__dummy__"
    assert await dummy.get() == "hashed::__dummy__"

    # Built again after the failure, then kept.
    assert hasher.hash_calls == 2


async def test_concurrent_first_gets_build_the_dummy_hash_once() -> None:
    hasher = _CountingHasher()
    dummy = DummyPasswordHash(hasher, "__dummy__")

    hashes = await asyncio.gather(*(dummy.get() for _ in range(4)))

    assert hashes == ["hashed::__dummy__"] * 4
    assert hasher.hash_calls == 1


async def test_failure_records_attempt_with_username_and_ip() -> None:
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    attempts = FakeLoginAttemptStore()

    with pytest.raises(InvalidCredentialsError):
        await _login(uow, RecordingFailureDelay(), attempts)(
            username="alice", password="wrong", ip="203.0.113.7"
        )

    assert attempts.attempts == [
        ("alice", "203.0.113.7", False, "wrong_password", _NOW)
    ]


async def test_success_records_attempt_and_clears_lockout() -> None:
    uow = FakeUnitOfWork()
    user = make_user(password=_PASSWORD)
    uow.users.seed(user)
    attempts = FakeLoginAttemptStore()
    await attempts.lock(
        "alice", locked_until=_NOW - dt.timedelta(seconds=1), lockout_count=2
    )

    await _login(uow, RecordingFailureDelay(), attempts)(
        username="alice", password=_PASSWORD, ip="203.0.113.7"
    )

    assert attempts.attempts == [("alice", "203.0.113.7", True, None, _NOW)]
    assert await attempts.get_lockout("alice") is None


async def test_username_threshold_locks_with_base_duration() -> None:
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    attempts = FakeLoginAttemptStore()
    login = _login(uow, RecordingFailureDelay(), attempts)

    # Five failures (default threshold) inside the window.
    for _ in range(5):
        with pytest.raises(InvalidCredentialsError):
            await login(username="alice", password="wrong", ip="198.51.100.1")

    lockout = await attempts.get_lockout("alice")
    assert lockout is not None
    assert lockout.lockout_count == 1
    # First lockout uses the base duration (15 minutes).
    assert lockout.locked_until == _NOW + dt.timedelta(minutes=15)


async def test_below_threshold_does_not_lock() -> None:
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    attempts = FakeLoginAttemptStore()
    login = _login(uow, RecordingFailureDelay(), attempts)

    for _ in range(4):
        with pytest.raises(InvalidCredentialsError):
            await login(username="alice", password="wrong", ip="198.51.100.1")

    assert await attempts.get_lockout("alice") is None


async def test_active_lockout_rejects_correct_password_uniformly() -> None:
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    attempts = FakeLoginAttemptStore()
    await attempts.lock(
        "alice", locked_until=_NOW + dt.timedelta(minutes=10), lockout_count=1
    )
    delay = RecordingFailureDelay()

    # Even the *correct* password is rejected while locked, and the delay runs —
    # a locked account is indistinguishable from a wrong password.
    with pytest.raises(InvalidCredentialsError):
        await _login(uow, delay, attempts)(
            username="alice", password=_PASSWORD, ip="198.51.100.1"
        )

    assert uow.commits == 0
    assert delay.calls == 1


async def test_expired_lockout_allows_login() -> None:
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    attempts = FakeLoginAttemptStore()
    await attempts.lock(
        "alice", locked_until=_NOW - dt.timedelta(seconds=1), lockout_count=1
    )

    result = await _login(uow, RecordingFailureDelay(), attempts)(
        username="alice", password=_PASSWORD, ip="198.51.100.1"
    )

    assert result.pair.access_token


async def test_repeat_lockout_backoff_doubles() -> None:
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    attempts = FakeLoginAttemptStore()
    # Account previously locked twice; the next lockout is the 3rd event.
    await attempts.lock(
        "alice", locked_until=_NOW - dt.timedelta(seconds=1), lockout_count=2
    )
    login = _login(uow, RecordingFailureDelay(), attempts)

    for _ in range(5):
        with pytest.raises(InvalidCredentialsError):
            await login(username="alice", password="wrong", ip="198.51.100.1")

    lockout = await attempts.get_lockout("alice")
    assert lockout is not None
    assert lockout.lockout_count == 3
    # base * 2**2 = 15min * 4 = 60min.
    assert lockout.locked_until == _NOW + dt.timedelta(minutes=60)


async def test_lockout_count_saturates_at_backoff_cap() -> None:
    # Past the back-off cap every further lockout already lasts lockout_max, so
    # the persisted count must saturate there instead of growing without bound
    # under a sustained failed-login campaign (issue #2033).
    cap = backoff_cap_count(base=dt.timedelta(minutes=15), maximum=dt.timedelta(days=1))
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    attempts = FakeLoginAttemptStore()
    # Already locked up to the cap, with the active lockout expired.
    await attempts.lock(
        "alice", locked_until=_NOW - dt.timedelta(seconds=1), lockout_count=cap
    )
    login = _login(uow, RecordingFailureDelay(), attempts)

    for _ in range(5):
        with pytest.raises(InvalidCredentialsError):
            await login(username="alice", password="wrong", ip="198.51.100.1")

    lockout = await attempts.get_lockout("alice")
    assert lockout is not None
    # Saturated at the cap, not cap + 1.
    assert lockout.lockout_count == cap
    # And the back-off is still pinned to the maximum.
    assert lockout.locked_until == _NOW + dt.timedelta(days=1)


async def test_ip_threshold_blocks_before_password_check() -> None:
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    attempts = FakeLoginAttemptStore()
    # Seed the IP at its threshold (20) from *other* usernames in-window.
    for i in range(20):
        await attempts.record_attempt(
            username=f"victim{i}",
            ip="198.51.100.9",
            success=False,
            failure_reason="wrong_password",
            at=_NOW,
        )
    delay = RecordingFailureDelay()

    # Correct password, but the source IP is over its threshold -> uniform fail.
    with pytest.raises(InvalidCredentialsError):
        await _login(uow, delay, attempts)(
            username="alice", password=_PASSWORD, ip="198.51.100.9"
        )

    assert uow.commits == 0
    assert delay.calls == 1


async def test_disabled_brute_force_skips_store() -> None:
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    attempts = FakeLoginAttemptStore()
    login = Login(
        uow=uow,
        attempts=attempts,
        brute_force=make_brute_force_config(enabled=False),
        hasher=StubHasher(),
        dummy_password_hash=DummyPasswordHash(StubHasher(), "__dummy__"),
        tokens=FakeTokenService(),
        clock=FakeClock(_NOW),
        failure_delay=RecordingFailureDelay(),
        refresh_ttl=_REFRESH_TTL,
    )

    with pytest.raises(InvalidCredentialsError):
        await login(username="alice", password="wrong", ip="198.51.100.1")
    await login(username="alice", password=_PASSWORD, ip="198.51.100.1")

    # No attempts recorded when protection is disabled.
    assert attempts.attempts == []


async def test_failures_across_casing_variants_aggregate_and_lock() -> None:
    # The account exists as "alice"; an attacker spreads failures across casing
    # variants. Because brute-force state keys on the case-folded name, the
    # variants share one counter and the account locks at the threshold.
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(username="alice", password=_PASSWORD))
    attempts = FakeLoginAttemptStore()
    login = _login(uow, RecordingFailureDelay(), attempts)

    variants = ["Alice", "ALICE", "aLiCe", "alice", "AlIcE"]
    for variant in variants:
        with pytest.raises(InvalidCredentialsError):
            await login(username=variant, password="wrong", ip="198.51.100.1")

    # All five aggregate under the folded key, crossing the threshold of 5.
    lockout = await attempts.get_lockout("alice")
    assert lockout is not None
    assert lockout.lockout_count == 1

    # A correct-password attempt under yet another casing is now rejected.
    with pytest.raises(InvalidCredentialsError):
        await login(username="ALicE", password=_PASSWORD, ip="198.51.100.1")


async def test_unknown_user_and_wrong_password_both_verify() -> None:
    # Both failure paths must invoke the hasher so neither is faster (timing
    # enumeration defence). The unknown-user path verifies the dummy hash: a
    # real hasher refuses any other string without doing the KDF work.
    user = make_user(username="alice", password=_PASSWORD)

    def build(hasher: StubHasher, uow: FakeUnitOfWork) -> Login:
        return Login(
            uow=uow,
            attempts=FakeLoginAttemptStore(),
            brute_force=make_brute_force_config(),
            hasher=hasher,
            dummy_password_hash=DummyPasswordHash(StubHasher(), "__dummy__"),
            tokens=FakeTokenService(),
            clock=FakeClock(_NOW),
            failure_delay=RecordingFailureDelay(),
            refresh_ttl=_REFRESH_TTL,
        )

    wrong_hasher = StubHasher()
    wrong_uow = FakeUnitOfWork()
    wrong_uow.users.seed(user)
    with pytest.raises(InvalidCredentialsError):
        await build(wrong_hasher, wrong_uow)(username="alice", password="wrong")

    unknown_hasher = StubHasher()
    with pytest.raises(InvalidCredentialsError):
        await build(unknown_hasher, FakeUnitOfWork())(
            username="ghost", password=_PASSWORD
        )

    assert wrong_hasher.verified == [("wrong", user.password_hash)]
    assert unknown_hasher.verified == [(_PASSWORD, "hashed::__dummy__")]


async def test_locked_account_raises_with_retry_after_seconds() -> None:
    # A locked account should carry ``retry_after`` on the exception so the
    # HTTP layer can emit a Retry-After header (RFC 9110 Section 10.2.3, issue #637).
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    attempts = FakeLoginAttemptStore()
    # Lock the account for 10 minutes from now.
    await attempts.lock(
        "alice", locked_until=_NOW + dt.timedelta(minutes=10), lockout_count=1
    )

    with pytest.raises(InvalidCredentialsError) as exc_info:
        await _login(uow, RecordingFailureDelay(), attempts)(
            username="alice", password=_PASSWORD, ip="198.51.100.1"
        )

    assert exc_info.value.retry_after == 600  # 10 minutes in seconds


async def test_ip_throttled_raises_with_retry_after_window() -> None:
    # When blocked by the IP threshold, ``retry_after`` is the IP window
    # duration (the safe upper bound for when failures age out, issue #637).
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    attempts = FakeLoginAttemptStore()
    for i in range(20):
        await attempts.record_attempt(
            username=f"victim{i}",
            ip="198.51.100.9",
            success=False,
            failure_reason="wrong_password",
            at=_NOW,
        )

    with pytest.raises(InvalidCredentialsError) as exc_info:
        await _login(uow, RecordingFailureDelay(), attempts)(
            username="alice", password=_PASSWORD, ip="198.51.100.9"
        )

    # Default IP window is 5 minutes = 300 seconds.
    assert exc_info.value.retry_after == 300


async def test_wrong_password_raises_without_retry_after() -> None:
    # A plain wrong-password failure (not locked, not IP-throttled) carries no
    # retry_after — there is no throttle in effect to report.
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))

    with pytest.raises(InvalidCredentialsError) as exc_info:
        await _login(uow, RecordingFailureDelay())(username="alice", password="wrong")

    assert exc_info.value.retry_after is None


async def test_ip_throttle_checked_before_username_lockout() -> None:
    # When both an IP throttle and a username lockout are active, the IP
    # throttle takes precedence (IP-first ordering, issue #637). Verified by
    # the retry_after value matching the IP window, not the lockout duration.
    uow = FakeUnitOfWork()
    uow.users.seed(make_user(password=_PASSWORD))
    attempts = FakeLoginAttemptStore()
    # Lock the account for 10 minutes.
    await attempts.lock(
        "alice", locked_until=_NOW + dt.timedelta(minutes=10), lockout_count=1
    )
    # Also push the IP over its threshold.
    for i in range(20):
        await attempts.record_attempt(
            username=f"victim{i}",
            ip="198.51.100.9",
            success=False,
            failure_reason="wrong_password",
            at=_NOW,
        )

    with pytest.raises(InvalidCredentialsError) as exc_info:
        await _login(uow, RecordingFailureDelay(), attempts)(
            username="alice", password=_PASSWORD, ip="198.51.100.9"
        )

    # IP window (300s) wins over lockout duration (600s) — IP checked first.
    assert exc_info.value.retry_after == 300


async def test_a_username_stored_past_the_write_cap_still_logs_in() -> None:
    # The 64-character cap (issue #3689) applies to writes only: a row stored
    # before it keeps working.
    legacy = "a" * 100
    user = make_user(username=legacy, password=_PASSWORD)
    uow = FakeUnitOfWork()
    uow.users.seed(user)

    result = await _login(uow, RecordingFailureDelay())(
        username=legacy, password=_PASSWORD
    )

    assert result.user_id == user.id.value
