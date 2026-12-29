"""Logout use case: end the presented refresh token's session (FR-AUTH-3).

Revokes the presented token's whole rotation chain -- the sign-in session it
belongs to. Revoking only the presented token would leave a successor valid when a
refresh had rotated it but its response was still in flight: the late
``Set-Cookie`` would then install a live session in a browser that had logged out,
over the next user's cookie. The owner's session lock serializes logout with a
rotation, so a successor still being minted is revoked too. The user's other
sessions (other chains) are untouched.

Logout is idempotent and does not leak whether the token existed: an unknown or
already-revoked token is accepted silently. A token past its ``expires_at`` is an
unknown one, as on refresh, and revokes nothing even when its session went on in a
successor. So is a session of another user than the one the caller names: a browser's
tabs share the cookie, so a tab whose user was replaced in another tab holds that
user's. Access tokens are short-lived and not persisted, so nothing else needs
revoking here.
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.identity.domain.clock import Clock
from mc_server_dashboard_api.identity.domain.entities import (
    REVOKED_LOGOUT,
    REVOKED_SUPERSEDED,
)
from mc_server_dashboard_api.identity.domain.token_service import TokenService
from mc_server_dashboard_api.identity.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.identity.domain.value_objects import UserId


@dataclass(frozen=True)
class LogoutResult:
    """What a logout did with the presented tokens."""

    # Whether it ended a session.
    ended: bool
    # The presented tokens left alone as another user's.
    left_alone: frozenset[str]


@dataclass(frozen=True)
class Logout:
    """Revoke a refresh token, ending its session."""

    uow: UnitOfWork
    tokens: TokenService
    clock: Clock

    async def __call__(
        self,
        *,
        refresh_token: str,
        superseded_token: str | None = None,
        user_id: UserId | None = None,
    ) -> LogoutResult:
        """End the sessions of the presented tokens, ``user_id``'s alone if given."""

        now = self.clock.now()
        token_hash = self.tokens.hash_refresh_token(refresh_token)
        superseded_hash = (
            self.tokens.hash_refresh_token(superseded_token)
            if superseded_token is not None and superseded_token != refresh_token
            else None
        )
        locked_hashes = [token_hash]
        if superseded_hash is not None:
            locked_hashes.append(superseded_hash)
        ended = False
        async with self.uow:
            locked = await self.uow.refresh_tokens.lock_sessions_by_token_hashes(
                locked_hashes
            )
            others = {
                hashed
                for hashed, token in locked.items()
                if user_id is not None and token.user_id != user_id
            }
            stored = locked.get(token_hash) if token_hash not in others else None
            if stored is not None and stored.expires_at > now:
                ended = await self.uow.refresh_tokens.revoke_chain(
                    stored.chain_id, revoked_at=now, reason=REVOKED_LOGOUT
                )
            # Both-transports logout: the body token wins, but the cookie-carried
            # token's session must end too, otherwise it stays valid server-side
            # while no client holds it. Its whole chain is revoked, so a successor
            # that a rotation of the cookie is minting dies with it. An unknown or
            # expired cookie revokes nothing, and a cookie of the body token's own
            # chain finds it already revoked above.
            superseded = (
                locked.get(superseded_hash)
                if superseded_hash is not None and superseded_hash not in others
                else None
            )
            if superseded is not None and superseded.expires_at > now:
                ended |= await self.uow.refresh_tokens.revoke_chain(
                    superseded.chain_id, revoked_at=now, reason=REVOKED_SUPERSEDED
                )
            await self.uow.commit()
        left_alone = frozenset(
            token
            for token, hashed in (
                (refresh_token, token_hash),
                (superseded_token, superseded_hash),
            )
            if token is not None and hashed in others
        )
        return LogoutResult(ended=ended, left_alone=left_alone)
