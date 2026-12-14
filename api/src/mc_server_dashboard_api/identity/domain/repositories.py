"""Persistence Ports for the identity context.

The ``<Entity>Repository`` interfaces (ARCHITECTURE.md Section 5.1) the domain
depends on; concrete async-SQLAlchemy adapters implement them. Lookups return
``None`` when absent rather than raising, so callers decide policy.
"""

from __future__ import annotations

import abc
import datetime as dt
from collections.abc import Sequence

from mc_server_dashboard_api.identity.domain.entities import RefreshToken, User
from mc_server_dashboard_api.identity.domain.value_objects import (
    EmailAddress,
    RotationChainId,
    UserId,
    Username,
)


class UserRepository(abc.ABC):
    """Port: persistence for :class:`User` aggregates."""

    @abc.abstractmethod
    async def add(self, user: User) -> None:
        """Stage a new user for persistence within the current transaction."""

    @abc.abstractmethod
    async def get_by_id(self, user_id: UserId) -> User | None:
        """Return the user with ``user_id``, or ``None`` if absent."""

    @abc.abstractmethod
    async def get_by_username(self, username: Username) -> User | None:
        """Return the user with ``username`` (case-insensitive), or ``None``."""

    @abc.abstractmethod
    async def get_by_email(self, email: EmailAddress) -> User | None:
        """Return the user with ``email``, or ``None`` if absent."""

    @abc.abstractmethod
    async def usernames_by_id(self, user_ids: list[UserId]) -> dict[UserId, Username]:
        """Resolve ``user_ids`` to their usernames in a single indexed query.

        Returns a mapping for the ids that exist; absent ids are omitted. Backs
        the community context's user-directory seam so member listings can be
        enriched with usernames without N+1 lookups (issue #78).
        """

    # The writers below are operation-specific (#3214): each persists only the
    # columns its operation owns, plus ``updated_at``, so a writer acting on a
    # stale read cannot restore columns another operation changed meanwhile (a
    # profile edit resurrecting ``active`` / ``is_platform_admin`` or an old
    # password hash). A writer whose row is gone matches nothing.

    @abc.abstractmethod
    async def update_profile(
        self,
        user_id: UserId,
        *,
        username: Username | None,
        email: EmailAddress | None,
        updated_at: dt.datetime,
    ) -> User | None:
        """Set the supplied profile fields; return the persisted user, or ``None``.

        An omitted (``None``) field is left untouched. The returned user is the
        row as written, so its other columns reflect any concurrently committed
        change rather than the caller's earlier read. A username/email taken by
        another user raises the domain conflict error.
        """

    @abc.abstractmethod
    async def change_password_hash(
        self,
        user_id: UserId,
        *,
        expected_hash: str,
        new_hash: str,
        updated_at: dt.datetime,
    ) -> bool:
        """Replace the hash only if it is still ``expected_hash``; return whether.

        The caller verified the current password against ``expected_hash``; if the
        stored hash changed since, that verification is stale and nothing is
        written.
        """

    @abc.abstractmethod
    async def set_active(
        self, user_id: UserId, *, active: bool, updated_at: dt.datetime
    ) -> bool:
        """Set the account lifecycle flag (issue #278); return whether a row matched."""

    @abc.abstractmethod
    async def set_platform_admin(
        self, user_id: UserId, *, is_platform_admin: bool, updated_at: dt.datetime
    ) -> bool:
        """Set the platform-admin flag (FR-AUTH-6); return whether a row matched."""

    @abc.abstractmethod
    async def delete(self, user_id: UserId) -> None:
        """Delete the user with ``user_id``; cascades remove their dependent rows."""

    @abc.abstractmethod
    async def list_page(self, *, limit: int, offset: int) -> list[User]:
        """Return a page of users ordered by ``created_at`` (admin listing, #278)."""

    @abc.abstractmethod
    async def count_all(self) -> int:
        """Count every user row (the total for the admin listing's pagination, #278)."""

    @abc.abstractmethod
    async def lock_for_bootstrap(self) -> int:
        """Serialize the first-user bootstrap and return the current user count (#909).

        Takes a transaction-scoped advisory lock on a fixed key, then counts the
        user rows under it. The empty-table case cannot be serialized by a
        ``SELECT ... FOR UPDATE`` (there are no rows to lock), so concurrent first
        registrations would each read a count of 0 and both auto-grant
        platform-admin. The advisory lock makes them serialize on the same key:
        the second transaction blocks until the first commits, then re-counts the
        now-incremented set (1) and does not auto-grant. Exactly one user wins the
        bootstrap grant, mirroring the FOR UPDATE last-admin guard's intent (#260).
        The lock is released automatically when the caller's transaction ends.
        """

    @abc.abstractmethod
    async def count_active_platform_admins(self) -> int:
        """Count *active* platform admins (the last-active-admin invariant, #278).

        A deactivated admin cannot act, so it does not count toward the "platform
        must keep at least one administrator" invariant that the delete /
        deactivate / revoke guards enforce.
        """

    @abc.abstractmethod
    async def lock_with_active_admins(self, user_id: UserId) -> tuple[User | None, int]:
        """Lock ``user_id``'s row with the active admins'; return it and their count.

        Returns the target as locked (``None`` if absent) and the number of
        active platform admins among the locked rows, the target included when
        it is one. Every guard of the at-least-one-active-admin invariant (#260)
        -- deactivate, revoke, admin delete, self delete -- decides from this
        result, never from an earlier unlocked read: the target can be granted
        admin, or deactivated, between such a read and the write (#3239).

        Lock order, the same for every caller:

        1. ``user`` rows: the active platform admins and the target, in one
           statement, in ascending id order, ``FOR NO KEY UPDATE``, before any
           other lock in the transaction; then, for a delete, the target's
           account write lock, exclusive, which
           :meth:`CommunityOwnership.owns_any_community` takes to decide whether
           the target owns a community (#3217);
        2. the target's dependent rows: its session lock and refresh tokens (in
           the order :class:`RefreshTokenRepository` documents), then, for a
           delete, the row itself (``FOR UPDATE``) and its ``ON DELETE CASCADE``
           rows.

        One statement, not "admin set, then target": the target can become an
        admin in between, and a competing guard that locked it (a lower id)
        first would then wait on the admin rows held here while this waits on
        the target. ``FOR NO KEY UPDATE`` serializes the guards with each other
        and with every write of these rows (an UPDATE takes it, a DELETE takes
        ``FOR UPDATE``), but not with the ``FOR KEY SHARE`` a foreign-key check
        takes when a row referencing the user is inserted: such an insert does
        not touch the invariant, and a token rotation that holds its old token
        row would otherwise deadlock with the guard revoking that token.

        Only the locked rows are counted, and each stays an active admin until
        the caller's transaction ends; an admin granted while the statement
        waited is not seen, which can only refuse, never allow, a removal.
        Grant and reactivation never reduce the set and take no lock beyond
        their own row's UPDATE, which waits for a guard holding that row.
        """


class RefreshTokenRepository(abc.ABC):
    """Port: persistence for :class:`RefreshToken` session records.

    **Session lock.** Every write that creates a session or must also cover the
    successors of one -- a login, a rotation, a logout, a single-session or bulk
    revocation -- first takes the *session lock* of the token's owner: one
    transaction-scoped lock per user, held until the transaction ends (issues
    #3249, #3251, #3254). A row lock cannot do this, because a login's token and
    a rotation's successor are new rows that an ``UPDATE`` which already chose
    its rows never sees. Under the lock a rotation reads its token as the
    previous holder committed it, a login reads its user as the previous holder
    committed it, and a revocation sees every session committed before it.

    The one lock order of the identity context; a transaction that takes more
    than one of these takes them in this order:

    1. ``user`` rows: the last-admin guards' ``FOR NO KEY UPDATE``
       (:meth:`UserRepository.lock_with_active_admins`), or the ``UPDATE`` of the
       user row itself (password change, deactivation); a deletion then takes
       its target's account write lock
       (:meth:`CommunityOwnership.owns_any_community`, #3217);
    2. session locks, in ascending lock-key order when there are several
       (:meth:`lock_sessions_by_token_hashes`, :meth:`lock_sessions`;
       :meth:`revoke_by_id`, :meth:`revoke_all_for_user` and
       :meth:`revoke_all_for_user_except` take their user's themselves);
    3. ``refresh_token`` rows (the revoking and rotating ``UPDATE`` statements),
       then a user ``DELETE`` and its ``ON DELETE CASCADE`` rows.

    A login's or a rotation's token ``INSERT`` takes ``FOR KEY SHARE`` on its
    user row after step 2. That conflicts only with ``FOR UPDATE``, which a
    guard does not take and a user ``DELETE`` takes only in step 3, under that
    user's session lock -- so it cannot close a wait cycle. A login reads its
    user row after step 2 with a plain ``SELECT``, which takes no row lock and
    so waits for no step-1 holder. Taking a session lock the transaction
    already holds (a rotation's theft response) does not block.

    The expiry sweep (:meth:`delete_expired`) stands outside this order: it
    takes no session lock and skips a row another transaction holds rather than
    wait for it, so it never waits and cannot close a wait cycle.
    """

    @abc.abstractmethod
    async def add(self, token: RefreshToken) -> None:
        """Stage a new refresh token for persistence in the current transaction."""

    @abc.abstractmethod
    async def get_by_token_hash(self, token_hash: str) -> RefreshToken | None:
        """Return the token with ``token_hash``, or ``None`` if absent."""

    @abc.abstractmethod
    async def lock_sessions_by_token_hashes(
        self, token_hashes: Sequence[str]
    ) -> dict[str, RefreshToken]:
        """Take the session locks of the tokens' owners; return the tokens by hash.

        A rotation, a logout and a revocation of one user's sessions thus
        serialize: whichever comes second waits for the first to commit, then
        reads the tokens as the first left them -- a rotation sees a revoked
        token, a revocation sees every successor the rotation minted. An unknown
        hash is absent from the result and locks nothing. Several owners (a
        both-transports request whose two tokens belong to different users) are
        locked in the class's order, so no two such requests can deadlock.
        """

    @abc.abstractmethod
    async def lock_sessions(self, user_id: UserId) -> None:
        """Take ``user_id``'s session lock (a login, issue #3254).

        A login takes it before it re-reads its user and stores the new session,
        so a password change, deactivation or deletion of the user either
        committed first -- and the login, re-reading the user, refuses -- or
        waits for the login and then revokes or deletes its session too.
        """

    @abc.abstractmethod
    async def revoke(
        self, token_hash: str, *, revoked_at: dt.datetime, reason: str
    ) -> None:
        """Set ``revoked_at`` / ``revoked_reason`` on the ``token_hash`` row.

        ``reason`` records *why* (a ``REVOKED_*`` code) so the reuse grace window
        can grace only ``rotated`` predecessors (issue #369). A no-op if no such
        row exists; callers establish existence first.
        """

    @abc.abstractmethod
    async def revoke_chain(
        self, chain_id: RotationChainId, *, revoked_at: dt.datetime, reason: str
    ) -> None:
        """Revoke every still-active token of the rotation chain ``chain_id``.

        Ends one sign-in session as a whole, including a successor minted by a
        rotation whose response has not reached the client yet (issue #3249);
        the user's other chains are untouched. The caller holds the owner's
        session lock (:meth:`lock_sessions_by_token_hashes`), so no successor of
        the chain is still being minted. Like :meth:`revoke_all_for_user`
        it also re-stamps the chain's ``'rotated'`` predecessors to ``reason``,
        preserving their ``revoked_at``, so none stays graceable in the reuse
        window. Tokens revoked for another cause keep it.
        """

    @abc.abstractmethod
    async def revoke_all_for_user(
        self, user_id: UserId, *, revoked_at: dt.datetime
    ) -> None:
        """Revoke every still-active token of ``user_id`` (family revoke).

        Takes the user's session lock first, so the revocation also covers a
        successor that a concurrent rotation is minting (issue #3251).

        Also re-stamps any already-revoked ``'rotated'`` predecessors to
        ``'family'``, preserving their original ``revoked_at`` via COALESCE, so
        they are no longer eligible for the reuse grace window (issue #1960).

        Stamps ``revoked_reason = 'family'`` so none of the revoked tokens is
        graceable in the reuse window: a family revoke is the theft response (or
        a password change / deactivate / delete), never a rotation (issue #369).
        """

    @abc.abstractmethod
    async def list_active_for_user(
        self, user_id: UserId, *, now: dt.datetime
    ) -> list[RefreshToken]:
        """Return ``user_id``'s active (unrevoked, unexpired) tokens (issue #387).

        Backs the session listing. Ordered newest-first by ``issued_at``.
        """

    @abc.abstractmethod
    async def revoke_by_id(
        self,
        session_id: RotationChainId,
        user_id: UserId,
        *,
        revoked_at: dt.datetime,
        reason: str,
    ) -> bool:
        """End ``user_id``'s session ``session_id`` (issues #387, #3254, #4829).

        A session's id is its rotation chain's id, stable across every rotation.
        The chain is revoked as :meth:`revoke_chain` does, under ``user_id``'s
        session lock, so a successor a rotation is minting ends with it.

        A hit only when ``user_id`` has an active token in the chain at
        ``revoked_at`` (unrevoked and unexpired): exactly the sessions
        :meth:`list_active_for_user` reports. Scoped to ``user_id`` so a caller
        can only revoke their own session: another user's chain matches no row.
        Returns whether it was a hit, so the caller maps a miss to 404 (the id is
        unknown, belongs to someone else, or its session already ended or
        expired — no existence leak).

        ``user_id``'s rows of the chain are revoked on a miss too, as on a hit.
        A refresh that read its clock before they expired may be waiting on the
        session lock, and must find the session ended rather than rotate it on
        (#4829). So a miss still ends what is left of the named session: its
        expired tokens are stamped, and a ``'rotated'`` predecessor still inside
        the reuse grace window is re-stamped and can no longer be graced.
        Another user's rows are untouched.
        """

    @abc.abstractmethod
    async def revoke_all_for_user_except(
        self,
        user_id: UserId,
        *,
        keep_token_hash: str | None,
        keep_session_id: RotationChainId | None = None,
        revoked_at: dt.datetime,
        reason: str,
    ) -> None:
        """Revoke ``user_id``'s active tokens except the kept one (issue #387, #606).

        Takes the user's session lock first, like :meth:`revoke_all_for_user`.

        Also re-stamps any already-revoked ``'rotated'`` predecessors to
        ``reason``, preserving their original ``revoked_at`` via COALESCE, so
        they are no longer eligible for the reuse grace window (mirroring the
        ``revoke_all_for_user`` fix from issue #1960; see issue #2172).

        The session to keep can be identified two ways (at most one should be set):

        - ``keep_token_hash`` — the hash of the refresh token the caller presented
          (original mechanism). Only that row is spared: a successor that a
          rotation of it minted is another row, and is revoked.
        - ``keep_session_id`` — the id of the session to spare, its rotation
          chain's (issues #606, #4829), usable by clients that know their
          session id but cannot present the refresh token (e.g. the SPA whose
          cookie is ``/api/auth``-confined). The whole chain is spared, tokens a
          rotation minted after the listing included (issue #4534). A chain
          that is not the user's matches none of their rows, so it spares
          nothing.

        With both ``None`` no row is spared (the caller could not identify its
        current session).
        """

    @abc.abstractmethod
    async def delete_expired(self, *, now: dt.datetime, limit: int) -> int:
        """Delete at most ``limit`` tokens with ``expires_at <= now`` (#4829).

        Revoked or not: every reader treats such a token as unknown. Refresh and
        restore refuse it, logout and a superseded cookie revoke nothing for it,
        the session list shows only active tokens, and :meth:`revoke_by_id`
        decides a hit from them alone. So deleting it changes no answer.

        Takes no session lock, and skips a row another transaction holds locked
        instead of waiting for it; a later call deletes it. Returns the number
        of rows deleted.
        """
