"""The ``LoginAttemptStore`` Port: brute-force / lockout runtime state.

SECURITY.md Section 3 decides this auth-hardening state lives in the relational
database in two tables (``login_attempt``, one row per attempt, and
``account_lockout``, one row per username) kept separate from the core entity
model, reached only through this Port (NFR-PORT-1). The brute-force use case
depends on the Port; the M1 adapter is the DB-backed implementation, bound at
the edge.

The Port exposes exactly what the Section 2 algorithm needs: fold a username into
the key its state is kept under, record an attempt and later settle or withdraw
it, count failures over the per-username and per-IP sliding windows, read and
write the per-account lockout/back-off record, clear it on a successful login,
and prune attempts older than the longest window (the Section 3 cleanup story).
:meth:`LoginAttemptStore.serialized` runs a check and the record it decides on
as one step, so concurrent attempts cannot all pass a threshold (issue #4534).
"""

from __future__ import annotations

import abc
import datetime as dt
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

from mc_server_dashboard_api.identity.domain.value_objects import Username


@dataclass(frozen=True)
class Lockout:
    """The ``account_lockout`` record: active lockout + historic count.

    ``locked_until`` is the instant the active lockout expires; an expired value
    (in the past) means the account is no longer locked but keeps its row so the
    historic count survives. ``clear_lockout`` deletes the row outright, so a
    successful login leaves no row rather than a ``None`` ``locked_until``.
    ``lockout_count`` is the back-off tier, saturated at the cap computed by
    :func:`~.brute_force.backoff_cap_count` (SECURITY.md Section 2 step 4).
    """

    locked_until: dt.datetime | None
    lockout_count: int


class LoginAttemptStore(abc.ABC):
    """Port: persists and queries brute-force / lockout state (SECURITY.md 3)."""

    @abc.abstractmethod
    async def username_key(self, username: Username) -> str:
        """The key this store keeps ``username``'s per-username state under.

        The name folded as the account lookup folds it, so every spelling that
        reaches one account shares its counter and its lockout (issue #4759). It
        depends on the name alone, never on whether an account has it.
        """

    @abc.abstractmethod
    def serialized(
        self, *, username: str | None, ip: str | None
    ) -> AbstractAsyncContextManager[LoginAttemptStore]:
        """This store, for calls that must decide and record as one step.

        Every call made through the yielded store runs in one transaction that
        first waits for the source ``ip``'s turn, then for the ``username``'s
        (either skipped when ``None``), and commits when the block ends; a block
        that raises writes nothing. Two blocks that share the IP or the username
        run one after the other, so what one block counts and reads stays as it
        is until it has written. The block holds a pooled connection, so nothing
        slow, such as a password check, may run inside it.
        """

    @abc.abstractmethod
    async def record_attempt(
        self,
        *,
        username: str,
        ip: str | None,
        success: bool,
        failure_reason: str | None,
        at: dt.datetime,
    ) -> int:
        """Record one authentication attempt in ``login_attempt``; return its id.

        ``failure_reason`` records *why* a failed attempt was rejected (one of the
        :data:`~..application.login` reason constants); it is ``None`` for a
        successful attempt. It is stored for audit/forensics only and never
        surfaced to the caller (the failure response stays uniform). An attempt
        recorded before its password is checked is recorded as a failure, and
        :meth:`settle_attempt` or :meth:`withdraw_attempt` gives it its outcome.
        """

    @abc.abstractmethod
    async def settle_attempt(
        self, attempt_id: int, *, success: bool, failure_reason: str | None
    ) -> None:
        """Replace the recorded outcome of attempt ``attempt_id`` with this one."""

    @abc.abstractmethod
    async def withdraw_attempt(self, attempt_id: int) -> None:
        """Delete attempt ``attempt_id``: its password could not be checked."""

    @abc.abstractmethod
    async def count_username_failures(
        self, username: str, *, since: dt.datetime
    ) -> int:
        """Count failed attempts for ``username`` at or after ``since``."""

    @abc.abstractmethod
    async def count_ip_failures(self, ip: str, *, since: dt.datetime) -> int:
        """Count failed attempts from source ``ip`` at or after ``since``."""

    @abc.abstractmethod
    async def record_registration(self, *, ip: str, at: dt.datetime) -> None:
        """Append one registration attempt from source ``ip`` (issue #362).

        Registration rows reuse the ``login_attempt`` table but are stored as a
        distinct kind so they never feed the per-username/per-IP *login* failure
        counts; :meth:`count_ip_registrations` queries them back, and
        :meth:`prune_attempts` ages them out like any other row.
        """

    @abc.abstractmethod
    async def count_ip_registrations(self, ip: str, *, since: dt.datetime) -> int:
        """Count registration attempts from source ``ip`` at or after ``since``."""

    @abc.abstractmethod
    async def get_lockout(self, username: str) -> Lockout | None:
        """Return the account's lockout record, or ``None`` if it has none."""

    @abc.abstractmethod
    async def lock(
        self, username: str, *, locked_until: dt.datetime, lockout_count: int
    ) -> None:
        """Upsert the account's lockout to ``locked_until`` with ``lockout_count``."""

    @abc.abstractmethod
    async def clear_lockout(self, username: str) -> None:
        """Clear the active lockout and reset the back-off count for the account.

        Called on a successful authentication (SECURITY.md Section 2 final note).
        """

    @abc.abstractmethod
    async def prune_attempts(self, *, older_than: dt.datetime) -> None:
        """Delete ``login_attempt`` rows older than ``older_than`` (Section 3)."""
