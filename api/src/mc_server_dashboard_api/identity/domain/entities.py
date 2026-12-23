"""Entities for the identity context: ``User`` and ``RefreshToken``.

Pure data with their invariants, standard-library only. ``User`` is a global
identity (FR-AUTH-5) carrying the platform-admin flag (FR-AUTH-6).
``RefreshToken`` is the server-side revocation/expiry record for a persisted
session (FR-AUTH-2); its validity rule mirrors DATABASE.md Section 4.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from mc_server_dashboard_api.identity.domain.value_objects import (
    EmailAddress,
    RefreshTokenId,
    RotationChainId,
    UserId,
    Username,
)


@dataclass
class User:
    """A global user account (DATABASE.md ``user``).

    ``is_platform_admin`` is the admin axis (FR-AUTH-6), not a separate table.
    The password is held only as its hash (FR-AUTH-3).

    ``active`` is the account lifecycle flag: a deactivated account keeps its
    row, and with it its username and email, but login refuses it with the
    uniform 401 and ``AuthenticateRequest`` rejects its access tokens.
    """

    id: UserId
    username: Username
    email: EmailAddress
    password_hash: str
    created_at: dt.datetime
    updated_at: dt.datetime
    is_platform_admin: bool = False
    active: bool = True


# Why a refresh token was revoked (``refresh_token.revoked_reason``).
#
# Only a ``ROTATED`` predecessor is eligible for the reuse grace window: a
# re-presented rotated token can be a concurrent refresh or a retry after a lost
# response. A ``FAMILY`` token (theft response, password change, deactivation,
# deletion), a ``LOGOUT`` or a ``USER`` one is never graced, so re-presenting it
# stays on the theft path and an attacker cannot escape a family revoke by
# re-presenting a just-revoked successor within the window. For the same reason
# ``revoke_all_for_user`` re-stamps ``ROTATED`` predecessors to ``FAMILY``.
REVOKED_ROTATED = "rotated"
REVOKED_FAMILY = "family"
REVOKED_LOGOUT = "logout"
# A session the user ended through the session-management API
# (``DELETE /users/me/sessions[/{id}]``).
REVOKED_USER = "user_revoked"
# The cookie's session on a refresh or logout that also carried a body token, which
# takes precedence (the cookie's token alone when a refresh finds both in one
# session). The response overwrites or clears the cookie, so no client holds the
# token any more; revoking it keeps it from staying valid unheld. It is never
# graced, but re-presenting it to a refresh is not theft either: the refresh is
# refused as a plain invalid token (``InvalidRefreshTokenError``) and revokes
# nothing.
REVOKED_SUPERSEDED = "superseded"


@dataclass
class RefreshToken:
    """A persisted refresh-token session (DATABASE.md ``refresh_token``).

    The token is stored hashed, never in plaintext. A token is valid iff it is
    unrevoked and unexpired; :meth:`is_active` encodes exactly that rule.
    ``revoked_reason`` records *why* a revoked token was revoked (one of the
    ``REVOKED_*`` codes); it is ``None`` exactly when ``revoked_at`` is ``None``.
    ``chain_id`` names the sign-in session the token belongs to: login starts a
    chain and every rotation's successor inherits it, so logout can end the whole
    session, successors included.
    """

    id: RefreshTokenId
    user_id: UserId
    chain_id: RotationChainId
    token_hash: str
    issued_at: dt.datetime
    expires_at: dt.datetime
    revoked_at: dt.datetime | None = None
    revoked_reason: str | None = None

    def is_active(self, *, now: dt.datetime) -> bool:
        """Return whether the token is usable at ``now``.

        Mirrors the DATABASE.md validity rule:
        ``revoked_at IS NULL AND expires_at > now()``.
        """

        return self.revoked_at is None and self.expires_at > now
