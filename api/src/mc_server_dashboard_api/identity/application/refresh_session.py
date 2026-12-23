"""RefreshSession use case: rotate a refresh token for a new pair (FR-AUTH-2).

The presented token is revoked and a fresh access + refresh pair is issued, all in
one transaction. An unknown or expired token is rejected with
:class:`InvalidRefreshTokenError`.

**Reuse policy** (AUTH_API.md Section 4). Re-presenting a *rotated* token is
ambiguous: it may be a concurrent refresh (two SPA tabs, or a client retrying a
refresh whose response was lost after the server committed the rotation), or a
replay of a leaked secret. Within ``reuse_grace`` of the rotation it is taken for
the former: a fresh pair is issued and the user's other tokens are left alone. The
server stores only token hashes, so it cannot hand back the successor it already
issued. Outside the window it is treated as theft: *all* of that user's
still-active tokens (the token family) are revoked and the request rejected.

The grace applies **only** to a token revoked by *rotation*. One revoked by a
*family* revoke (the theft response, a password change, a deactivation), by
*logout* or by the user is never graced, however recent the revocation: with the
grace keyed on ``revoked_at`` recency alone, an attacker could re-present the
successor a family revoke had just ended and get a new pair. A token that was
rotated before the revoke is covered too, because the revoke re-stamps it.

The presented token is read under its owner's session lock, so a rotation
serializes with a logout and with every bulk revocation of the user's sessions: a
rotation that waited for one reads the token as revoked and takes the theft path
above, and a revocation that waited for a rotation revokes the successor it
minted. A both-transports request also locks the cookie token's owner, in the
repository's lock order, and ends the superseded cookie's session as logout does.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from mc_server_dashboard_api.identity.application.issue_tokens import issue_token_pair
from mc_server_dashboard_api.identity.application.token_pair import TokenPair
from mc_server_dashboard_api.identity.domain.clock import Clock
from mc_server_dashboard_api.identity.domain.entities import (
    REVOKED_ROTATED,
    REVOKED_SUPERSEDED,
    RefreshToken,
)
from mc_server_dashboard_api.identity.domain.errors import (
    InvalidRefreshTokenError,
    RefreshTokenReuseError,
)
from mc_server_dashboard_api.identity.domain.token_service import TokenService
from mc_server_dashboard_api.identity.domain.unit_of_work import UnitOfWork


@dataclass(frozen=True)
class RefreshSession:
    """Rotate a valid refresh token into a new access + refresh pair."""

    uow: UnitOfWork
    tokens: TokenService
    clock: Clock
    refresh_ttl: dt.timedelta
    reuse_grace: dt.timedelta

    async def __call__(
        self, *, refresh_token: str, superseded_token: str | None = None
    ) -> TokenPair:
        token_hash = self.tokens.hash_refresh_token(refresh_token)
        superseded_hash = (
            self.tokens.hash_refresh_token(superseded_token)
            if superseded_token is not None
            else None
        )
        locked_hashes = [token_hash]
        if superseded_hash is not None:
            locked_hashes.append(superseded_hash)
        now = self.clock.now()
        async with self.uow:
            locked = await self.uow.refresh_tokens.lock_sessions_by_token_hashes(
                locked_hashes
            )
            stored = locked.get(token_hash)
            if stored is None or stored.expires_at <= now:
                raise InvalidRefreshTokenError
            if stored.revoked_reason == REVOKED_SUPERSEDED:
                # Retired because the body token won precedence on a
                # both-transports request: no client holds it, so re-presenting it
                # is NOT evidence of theft and must NOT trip the family
                # revocation, which would log its user out everywhere.
                raise InvalidRefreshTokenError
            if stored.revoked_at is not None and not (
                stored.revoked_reason == REVOKED_ROTATED
                and now - stored.revoked_at <= self.reuse_grace
            ):
                # Not a concurrent refresh: a rotated token re-presented past the
                # window, or one revoked for another cause re-presented at any
                # time. Treat it as theft and revoke the whole family. Re-revoking
                # an already-dead family is a no-op.
                await self.uow.refresh_tokens.revoke_all_for_user(
                    stored.user_id, revoked_at=now
                )
                await self.uow.commit()
                # Distinguishable from a plain bad token so the route can record
                # the family-revocation as a DENIED security event (FR-AUD-1),
                # attributed to the affected user.
                raise RefreshTokenReuseError(stored.user_id.value)

            # A still-active token, or a reuse within the grace window: rotate
            # normally. Only an active token needs revoking; re-revoking a
            # grace-window predecessor would push its revocation time forward and
            # roll the window, letting repeated reuse keep a leaked token alive.
            if stored.revoked_at is None:
                await self.uow.refresh_tokens.revoke(
                    token_hash, revoked_at=now, reason=REVOKED_ROTATED
                )
            pair = await issue_token_pair(
                uow=self.uow,
                tokens=self.tokens,
                user_id=stored.user_id,
                chain_id=stored.chain_id,
                now=now,
                refresh_ttl=self.refresh_ttl,
            )
            # Both-transports refresh: the body token took precedence and the
            # response overwrites the cookie, so no client holds the cookie's
            # token any more. End its session as a benign *superseded* one, never
            # through the family path, so the successor just issued stays active.
            # An unknown or expired cookie revokes nothing.
            superseded = (
                locked.get(superseded_hash) if superseded_hash is not None else None
            )
            if superseded is not None and superseded.expires_at > now:
                await self._revoke_superseded(superseded, stored, now)
            await self.uow.commit()
        return pair

    async def _revoke_superseded(
        self, superseded: RefreshToken, used: RefreshToken, now: dt.datetime
    ) -> None:
        if superseded.token_hash == used.token_hash:
            return  # Same token in both transports: already rotated above, no-op.
        if superseded.chain_id == used.chain_id:
            # The cookie belongs to the body token's own session, which goes on
            # in the successor just issued: retire the cookie token alone.
            if superseded.is_active(now=now):
                await self.uow.refresh_tokens.revoke(
                    superseded.token_hash, revoked_at=now, reason=REVOKED_SUPERSEDED
                )
            return
        # Another session: revoke its whole chain, as logout does, so a successor
        # that a rotation of the cookie minted -- its response perhaps still in
        # flight -- dies with it. Tokens revoked for another cause keep it.
        await self.uow.refresh_tokens.revoke_chain(
            superseded.chain_id, revoked_at=now, reason=REVOKED_SUPERSEDED
        )
