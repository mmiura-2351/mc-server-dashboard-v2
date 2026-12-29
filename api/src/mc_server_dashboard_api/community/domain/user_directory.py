"""The ``UserDirectory`` Port: the community context's narrow view of users.

The community domain never imports the identity domain (DEVELOPMENT.md
Section 5), so this Port is implemented by an adapter against the identity user
store: it resolves a full username, case ignored, to its id, so a community owner
can add a member without the platform-admin user listing, and user ids to display
usernames for member listings. It answers outside the caller's transaction and
holds nothing: a write that needs the user to exist checks it through the unit of
work's :class:`~.repositories.UserExistenceChecker`, which holds the user against
account deletion.
"""

from __future__ import annotations

import abc

from mc_server_dashboard_api.community.domain.value_objects import UserId


class UserDirectory(abc.ABC):
    """Port: username lookups for users referenced by the community context."""

    @abc.abstractmethod
    async def resolve_username(self, username: str) -> UserId | None:
        """Resolve a full ``username`` to its user id, or ``None`` if no match.

        Whole-name match only (case-insensitive, mirroring the identity store's
        uniqueness key) — no substring search, no listing — so a holder of
        ``member:add`` cannot list accounts. Callers must treat ``None``
        the same as an unknown user id."""

    @abc.abstractmethod
    async def usernames_for(self, user_ids: list[UserId]) -> dict[UserId, str]:
        """Resolve ``user_ids`` to their display usernames in one batch lookup.

        Ids absent from the identity store are omitted from the result, so callers
        handle a missing username explicitly. Implementations must answer in a
        single indexed query, never one lookup per id.
        """
