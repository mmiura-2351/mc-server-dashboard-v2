"""Domain errors for the identity context.

They carry no framework type; the edge translates them to transport errors.
"""

from __future__ import annotations

import uuid


class IdentityError(Exception):
    """Base class for the identity context's domain errors."""


class InvalidUsernameError(IdentityError):
    """A username failed its validation rules (e.g. blank)."""


class InvalidEmailError(IdentityError):
    """An email address failed its validation rules (e.g. no ``@``)."""


class PasswordPolicyError(IdentityError):
    """A password failed the policy (SECURITY.md Section 1).

    ``reason`` names the rule that failed (a stable, machine-readable code) so
    the edge can report *which* rule failed without ever echoing the password.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class UsernameAlreadyExistsError(IdentityError):
    """The username is taken (uniqueness is case-insensitive)."""


class EmailAlreadyExistsError(IdentityError):
    """The email address is taken."""


class RegistrationDisabledError(IdentityError):
    """Open self-registration is turned off by the operator.

    Raised only once a user exists: the flag does not close the first registration.
    Accounts created through the admin surface are unaffected.
    """


class RegistrationThrottledError(IdentityError):
    """Too many registrations from one source IP within the window."""


class InvalidCredentialsError(IdentityError):
    """The credentials were refused.

    Deliberately one error for an unknown user, a wrong password, a deactivated
    account, a locked account and a throttled IP, so the edge returns a uniform
    401 that cannot be used to tell "no such user" from "wrong password"
    (SECURITY.md Section 2; username-enumeration defence).

    ``retry_after`` is the number of seconds until the client should retry (the
    ``Retry-After`` header, RFC 9110 Section 10.2.3). It is set only when a lockout
    or the IP throttle refused the login, never for an unknown user, a wrong
    password or a deactivated account.
    """

    def __init__(self, retry_after: int | None = None) -> None:
        super().__init__()
        self.retry_after = retry_after


class PasswordVerificationUnavailableError(IdentityError):
    """The password hashing service is unavailable: the hasher itself failed.

    Raised when checking a password or hashing a new one fails on the server's
    side, such as the KDF running out of memory or threads; it is not a verdict
    on the password. A login that hits it leaves no record and no lockout of its
    own, and the edge answers a transient 503 instead of the uniform 401. While
    it was being checked, though, it counted like any other login in flight, so a
    lockout another login set on that count stays (SECURITY.md Section 2).
    """


class UserNotFoundError(IdentityError):
    """A user referenced by id was not found (e.g. deleted concurrently)."""


class CommunityOwnedError(IdentityError):
    """Account deletion refused: the user still owns at least one community.

    Raised for the user's own deletion and for a platform administrator's
    deletion of the account alike, whenever the user holds the Owner role in a
    community, even beside another Owner there. The deletion would take the
    user's memberships and role assignments with it. The user must give up the
    Owner role in every community (handing it to another member where they are
    its only Owner), or have those communities deleted, first.
    """


class LastPlatformAdminError(IdentityError):
    """The change would leave the platform without an active administrator.

    Raised when the last active platform administrator would be deleted,
    deactivated or lose the flag, by themselves or by another administrator.
    """


class SelfTargetError(IdentityError):
    """An administrator tried to deactivate or delete their own account.

    The platform-admin user-administration routes refuse both; the edge maps this
    to 409. Revoking one's own platform-admin flag is allowed, unless the caller
    is the last active administrator.
    """


class InvalidAccessTokenError(IdentityError):
    """An access token was refused.

    Bad signature, malformed, expired, not an access token, or its user is gone
    or deactivated.
    """


class InvalidDownloadGrantError(IdentityError):
    """A download grant was refused.

    Bad signature, malformed, expired, not a download grant, bound to a different
    resource, or its user is gone or deactivated. Distinct from
    :class:`InvalidAccessTokenError`: the two credential kinds are not
    interchangeable, so neither verifier may accept the other's token.
    """


class InvalidDownloadCookieError(IdentityError):
    """A download cookie was refused.

    Bad signature, malformed, expired, not a download cookie, bound to a different
    resource, or its user is gone or deactivated. Distinct from
    :class:`InvalidDownloadGrantError` because the cookie outlives the grant's
    query-string window, so neither verifier may accept the other's token.
    """


class InvalidRefreshTokenError(IdentityError):
    """A presented refresh token is unknown, revoked, or expired (FR-AUTH-2)."""


class RefreshTokenReuseError(InvalidRefreshTokenError):
    """An already-rotated refresh token was presented again (token reuse).

    A subclass of :class:`InvalidRefreshTokenError` so the edge still maps it to
    the same uniform 401 (no signal that distinguishes reuse from a plain bad
    token to the client). It carries ``user_id`` so the route can attribute the
    family-revocation audit record to the affected user (a security event).
    """

    def __init__(self, user_id: "uuid.UUID") -> None:
        super().__init__()
        self.user_id = user_id
