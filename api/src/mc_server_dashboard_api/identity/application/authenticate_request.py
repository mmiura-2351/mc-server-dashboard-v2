"""AuthenticateRequest use case: resolve the current user from an access token.

Verifies the access token via the :class:`TokenService` and loads the referenced
user. A bad token, a token whose subject no longer exists, or a token for a
*deactivated* account raises :class:`InvalidAccessTokenError`, so all three answer
the same 401 and a deactivation makes an outstanding access token unusable at
once.

The result carries the token's expiry alongside the user because an events
WebSocket outlives a request: it ends its session at that instant rather than
outliving the credential it was opened with.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.identity.domain.errors import InvalidAccessTokenError
from mc_server_dashboard_api.identity.domain.token_service import TokenService
from mc_server_dashboard_api.identity.domain.unit_of_work import UnitOfWork


@dataclass(frozen=True)
class Authentication:
    """The user behind a verified access token, and when that token lapses."""

    user: User
    expires_at: dt.datetime


@dataclass(frozen=True)
class AuthenticateRequest:
    """Verify an access token and return its user and expiry."""

    uow: UnitOfWork
    tokens: TokenService

    async def __call__(self, *, access_token: str) -> Authentication:
        verified = self.tokens.verify_access_token(access_token)
        async with self.uow:
            user = await self.uow.users.get_by_id(verified.user_id)
        if user is None or not user.active:
            raise InvalidAccessTokenError
        return Authentication(user=user, expires_at=verified.expires_at)
