"""RefreshSession use case: rotate a refresh token for a new pair (FR-AUTH-2).

Validates the presented refresh secret against the stored hash, then *rotates*:
the old token is revoked and a fresh access + refresh pair is issued, all in one
transaction (DATABASE.md Section 4 validity rule; rotation atomicity per the
issue). An unknown, expired, or already-revoked token is rejected with
:class:`InvalidRefreshTokenError`.

**Reuse policy.** DATABASE.md and SECURITY.md are silent on what to do when an
*already-revoked* (i.e. previously rotated) token is presented again. Presenting
a rotated token is ambiguous: it may be a legitimate concurrent refresh (two SPA
tabs, or a client retrying a refresh whose response was lost after the server
committed the rotation — issue #369), or a replay of a leaked secret. To
disambiguate, this use case uses a short *reuse grace window* (``reuse_grace``):
within that window of the predecessor's *rotation* the reuse is treated as a
legitimate concurrent refresh and rotated normally (a fresh pair is issued, the
token family is left intact). The server stores only token hashes, so the
successor secret cannot be replayed back; a fresh pair per grace-window reuse is
the accepted design and replay exposure is bounded by the window. Outside the
window the reuse is treated as theft: *all* of that user's still-active tokens
(the token family) are revoked and the request rejected, so a stolen refresh
token cannot outlive the legitimate holder's next refresh.

The grace applies **only** to a predecessor revoked by *rotation*
(``revoked_reason == 'rotated'``). A token revoked by a *family* revoke (the
theft response, or a password change / deactivate / delete) or by *logout* is
never graced: re-presenting it stays on the theft path regardless of how recent
the revocation is. Keying the grace on ``revoked_at`` recency alone would let an
attacker who auto-refreshes within the window escape a family revoke -- the
family revoke stamps the successor's ``revoked_at`` to now, so a recency-only
grace would treat the just-revoked successor as a concurrent refresh and re-issue
a pair (issue #369). The *predecessor* case (a token already revoked by rotation
before the family revoke) is closed by ``revoke_all_for_user`` re-stamping
``'rotated'`` rows to ``'family'`` while preserving their ``revoked_at``
(issue #1960).

The presented token is read under its owner's session lock, so a rotation
serializes with a logout and with every bulk revocation of the user's sessions
(issues #3249, #3251): a rotation that waited for one reads the token as revoked
and takes the theft path above, and a revocation that waited for a rotation
revokes the successor it minted. A both-transports request also locks the
cookie token's owner, in the repository's lock order, and ends the superseded
cookie's session as logout does: its whole rotation chain, so a successor that a
rotation of the cookie minted dies with it (issue #3254).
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
                # A *superseded* token was retired because the body token won
                # precedence on a both-transports request (issue #384); no client
                # holds it and it is NOT evidence of theft. Re-presenting it is
                # plainly invalid -- it must NOT trip reuse/family-wide revocation,
                # which would log out the (benign) device that owned it. Treat it
                # like a dead token, distinct from the rotation-reuse theft path.
                raise InvalidRefreshTokenError
            if stored.revoked_at is not None and not (
                stored.revoked_reason == REVOKED_ROTATED
                and now - stored.revoked_at <= self.reuse_grace
            ):
                # The token is revoked and not a *rotated* predecessor inside the
                # grace window, so it is not a legitimate concurrent refresh:
                # treat as theft and revoke the whole family. This covers a
                # rotated token re-presented past the window AND a family- or
                # logout-revoked token re-presented at any time -- the latter is
                # the security fix: keying the grace on ``revoked_at`` recency
                # alone graced a just-family-revoked successor, letting an
                # attacker escape the theft response (issue #369). Re-revoking an
                # already-dead family is a no-op.
                await self.uow.refresh_tokens.revoke_all_for_user(
                    stored.user_id, revoked_at=now
                )
                await self.uow.commit()
                # Distinguishable from a plain bad token so the route can record
                # the family-revocation as a DENIED security event (FR-AUD-1),
                # attributed to the affected user.
                raise RefreshTokenReuseError(stored.user_id.value)

            # A still-active token, or a reuse within the grace window (a
            # legitimate concurrent refresh / lost-response retry, issue #369):
            # rotate normally. Only an active token needs revoking; re-revoking a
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
            # Both-transports refresh: the cookie-carried token lost precedence to
            # the body token and was overwritten in the browser jar, so no client
            # holds it any more. End its session as a benign *superseded* one --
            # never the reuse/family path -- so it can no longer refresh while the
            # successor just issued above stays active (issue #384). An unknown or
            # expired cookie revokes nothing (issue #4829).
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
        # flight -- dies with it (issue #3254). Tokens revoked for another cause
        # keep it.
        await self.uow.refresh_tokens.revoke_chain(
            superseded.chain_id, revoked_at=now, reason=REVOKED_SUPERSEDED
        )
