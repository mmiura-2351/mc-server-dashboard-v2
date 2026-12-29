"""RestoreSession use case: turn a valid refresh token into an access token.

The Web UI bootstrap needs only a fresh access token, so it does *not* rotate the
refresh token. Rotating on page load would let a load that races an in-flight
rotation leave a revoked predecessor cookie in the jar; replaying it outside the
reuse grace would revoke the whole token family and send the user to /login.

Rotation and reuse detection stay on :class:`RefreshSession`. Restore never
revokes the family: a re-presented rotated predecessor is simply an invalid token
here, not a theft signal. An unknown, expired, or revoked token is rejected with
:class:`InvalidRefreshTokenError`, which the edge maps to the uniform 401.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from mc_server_dashboard_api.identity.domain.clock import Clock
from mc_server_dashboard_api.identity.domain.errors import InvalidRefreshTokenError
from mc_server_dashboard_api.identity.domain.token_service import TokenService
from mc_server_dashboard_api.identity.domain.unit_of_work import UnitOfWork


@dataclass(frozen=True)
class RestoreResult:
    """A successful restore: the issued access token plus the session's user id.

    The ``user_id`` lets the route attribute the ``auth:session_restore`` SUCCESS
    audit row to the actor (FR-AUD-1). Restore never rotates, so it has no
    *incidental* theft signal; this audit row is the explicit one, surfacing
    session-restore activity per user for operators.
    """

    access_token: str
    user_id: uuid.UUID


@dataclass(frozen=True)
class RestoreSession:
    """Validate a refresh token and mint a fresh access token without rotating."""

    uow: UnitOfWork
    tokens: TokenService
    clock: Clock

    async def __call__(self, *, refresh_token: str) -> RestoreResult:
        token_hash = self.tokens.hash_refresh_token(refresh_token)
        now = self.clock.now()
        async with self.uow:
            stored = await self.uow.refresh_tokens.get_by_token_hash(token_hash)
        if stored is None or not stored.is_active(now=now):
            raise InvalidRefreshTokenError
        access_token = self.tokens.issue_access_token(stored.user_id)
        return RestoreResult(access_token=access_token, user_id=stored.user_id.value)
