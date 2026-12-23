"""Integrity-constraint -> domain-error translation for the community adapters.

A PostgreSQL violation is translated to a typed domain error, so a caller that
reaches the constraint gets the route's 409 or 404 instead of a raw
``IntegrityError`` (500).

Shared by two kinds of call site, because *when* a violation surfaces depends on
the statement: a row staged via ``session.add`` is inserted by the flush or the
commit, so
:class:`~mc_server_dashboard_api.community.adapters.unit_of_work.SqlAlchemyUnitOfWork`
translates in ``flush`` and ``commit``; an UPDATE or a DELETE executes -- and
violates -- immediately inside the transaction, so the community and role
repositories translate at their ``update``, and the community one at its
``delete``. The map is a module of its own because the unit of work
imports the repositories, so they cannot import it back.

Each context maps its constraints to its own errors: a shared map would raise one
context's errors into another's use cases, and ``fk_server_community_id_community``
means a different error in each (below).

**The unique constraints** (migration 0004) are ``uq_community_name``,
``uq_role_community_name``, ``uq_membership_user_community`` and
``uq_resource_grant_user_resource``. Only the community name also has a use-case
pre-check; for the others the constraint is the check.

**The parents of a resource grant** (migrations 0039 and 0061):
``fk_resource_grant_membership_id_membership`` and
``fk_resource_grant_resource_id_server`` are ``CreateGrant``'s backstop against
a member removal or server deletion. Its checks hold both parents
``FOR KEY SHARE`` until it commits, so the removal or deletion either
commits before them, and the check fails, or waits and cascades to the grant. An
INSERT whose parent is gone nonetheless fails its FK at commit, and surfaces as
the same typed error the use case's own check raises. The server key is
composite, onto ``server (id, community_id)``, so it also refuses a server of
another community.

**The servers of a community** (migration 0042), in the DELETE direction:
``fk_server_community_id_community`` is ``ON DELETE RESTRICT``, so PostgreSQL
refuses the community DELETE while a ``server`` row references the community.
``DeleteCommunity`` refuses such a community before its DELETE, under the
community lock, so this mapping is the backstop. The same constraint fires in the
other direction on a server INSERT whose community is gone; that statement
belongs to the servers context, which maps it in
``servers/adapters/integrity.py``. No statement of this context inserts a server,
so the entry here has one meaning.

**The community of a membership and of a role** (migration 0004):
``fk_membership_community_id_community`` and ``fk_role_community_id_community``
are violated when the community is deleted after the route's gate admitted the
caller as a member and before the write commits. They surface as
:class:`CommunityNotFoundError`, which the routes answer with the gate's own
non-member 404. The membership key is reached by ``AddMember``, which does not
pre-read the community. The role key is not reachable through ``CreateRole``,
which holds the community row from before its INSERT; it is mapped so that a role
INSERT run after the deletion answers as a member addition does.

**The other keys are not mapped**, because the use cases' locks keep their
parents until the commit: every write that inserts under a ``user`` key first
checks the user under its account write lock (``UserExistenceChecker``), and
``SetMemberRoles`` holds the membership ``FOR UPDATE`` and the roles it assigns
``FOR SHARE``, which also keeps ``pk_membership_role`` from a double assignment.
"""

from __future__ import annotations

from sqlalchemy.exc import IntegrityError

from mc_server_dashboard_api.community.domain.errors import (
    CommunityAlreadyExistsError,
    CommunityHasServersError,
    CommunityNotFoundError,
    GrantResourceNotFoundError,
    GrantTargetNotMemberError,
    MembershipAlreadyExistsError,
    ResourceGrantAlreadyExistsError,
    RoleAlreadyExistsError,
)

_COMMUNITY_NAME_CONSTRAINTS = frozenset({"uq_community_name"})
_ROLE_NAME_CONSTRAINTS = frozenset({"uq_role_community_name"})
_MEMBERSHIP_CONSTRAINTS = frozenset({"uq_membership_user_community"})
_RESOURCE_GRANT_CONSTRAINTS = frozenset({"uq_resource_grant_user_resource"})
_GRANT_MEMBERSHIP_CONSTRAINTS = frozenset(
    {"fk_resource_grant_membership_id_membership"}
)
_GRANT_RESOURCE_CONSTRAINTS = frozenset({"fk_resource_grant_resource_id_server"})
_COMMUNITY_SERVERS_CONSTRAINTS = frozenset({"fk_server_community_id_community"})
_COMMUNITY_MISSING_CONSTRAINTS = frozenset(
    {
        "fk_membership_community_id_community",
        "fk_role_community_id_community",
    }
)


def translate_integrity_error(exc: IntegrityError) -> None:
    """Raise the matching domain error for a known violation, else return.

    An unrecognised violation is left to the caller to re-raise as-is.
    """

    constraint = _constraint_name(exc)
    if constraint in _COMMUNITY_NAME_CONSTRAINTS:
        raise CommunityAlreadyExistsError(str(constraint)) from exc
    if constraint in _ROLE_NAME_CONSTRAINTS:
        raise RoleAlreadyExistsError(str(constraint)) from exc
    if constraint in _MEMBERSHIP_CONSTRAINTS:
        raise MembershipAlreadyExistsError(str(constraint)) from exc
    if constraint in _RESOURCE_GRANT_CONSTRAINTS:
        raise ResourceGrantAlreadyExistsError(str(constraint)) from exc
    if constraint in _GRANT_MEMBERSHIP_CONSTRAINTS:
        raise GrantTargetNotMemberError(str(constraint)) from exc
    if constraint in _GRANT_RESOURCE_CONSTRAINTS:
        raise GrantResourceNotFoundError(str(constraint)) from exc
    if constraint in _COMMUNITY_SERVERS_CONSTRAINTS:
        raise CommunityHasServersError(str(constraint)) from exc
    if constraint in _COMMUNITY_MISSING_CONSTRAINTS:
        raise CommunityNotFoundError(str(constraint)) from exc


def _constraint_name(exc: IntegrityError) -> str | None:
    """Extract the violated constraint name from the driver's error.

    The constraint name lives on the asyncpg ``UniqueViolationError`` (or
    ``ForeignKeyViolationError``) behind the SQLAlchemy wrapper, which SQLAlchemy
    documents as ``driver_exception``. asyncpg does not document the
    ``constraint_name`` attribute.
    """

    name = getattr(exc.driver_exception, "constraint_name", None)
    if name:
        return str(name)
    return None
