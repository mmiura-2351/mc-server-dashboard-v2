"""Grant-only-what-you-hold ceiling enforcement (issue #1595).

When a role or grant is created/updated, the permissions being conferred must
be a subset of the actor's own effective permissions in the community.  This
prevents a ``role:manage`` or ``grant:manage`` holder from escalating to
owner-equivalent control by conferring permissions they do not possess.

The ceiling is read under lock (#3241): the rows it is computed from -- the
actor's membership, their roles, and their grant on the resource -- stay locked
until the conferring write commits. A revocation of any of them (a permission
removed from the role, the role unassigned or deleted, the member removed, the
grant revoked) therefore either commits first, and the ceiling sees it, or waits
until the conferral has committed; a conferral never commits after the authority
it relied on was revoked. A member's role change also share-locks the roles it
assigns, so the set it confers is the one it commits.

The same holds for the conferral's gate (#3245): ``role:manage`` for a role's
creation, a role's permission edit and a role assignment, ``grant:manage`` for a
grant's creation. The route checks it when it admits the request, in a
transaction of its own before the conferral's, so the conferral checks it again
against the actor's locked roles (:func:`check_gate`): a revocation that
committed in between refuses the conferral (``docs/app/SECURITY.md`` Section 8).
The gate is community-level, so the actor's grant on the resource does not
count toward it.

A member's assignments need no lock of their own (#4097): they change only
under a lock on their membership or on their role. A role change and a member
removal lock the membership ``FOR UPDATE``, so both wait for a ceiling that holds
it; a role deletion waits for the role.

Lock order, the same for every transaction that locks through here:

0. the recipient of a role change or a grant creation, held against account
   deletion by its account write lock (``UnitOfWork.users``, issues
   #3217, #3856), before any lock of this context. A grant creation that held
   the recipient's membership first would deadlock with the deletion: the
   deletion's cascade waits for that membership, and the grant's foreign-key
   check waits for the user row the deletion is deleting;
1. the community row (``FOR KEY SHARE``, :func:`hold_community`; issue #4021),
   held by every write that locks a row a community deletion cascades to and
   can then wait for another: a role creation or update, a member's role change,
   a grant creation and a member removal take it before their first other lock
   of this context, and :func:`lock_actor_ceiling` expects it held. A rename is
   one: its UPDATE locks the role row, and its new name's unique entry can then
   wait for a deletion that deleted a role of that name;
2. memberships, in ascending id order: the actor's, and the recipient's a grant
   creation inserts its row under (``FOR KEY SHARE``; the recipient of a role
   change ``FOR UPDATE``, in its place in the order). A use case with a
   recipient takes them before anything else but steps 0 and 1;
3. the grant's resource (``FOR KEY SHARE``, grant creation's existence check);
4. role rows, one at a time in ascending id order (``FOR SHARE``; the role whose
   permissions an update replaces ``FOR UPDATE``, in its place in the order). A
   role change takes the actor's, the ones it assigns and the ones the member
   holds;
5. the community's Owner assignments, in ascending membership id order
   (``FOR UPDATE``): the last-owner guard of a role change that removes the Owner
   role, and of a member removal;
6. the actor's grant on the resource (``FOR SHARE``, grant creation).

Each row is taken at its final strength in one pass, so two actors changing each
other's roles cannot deadlock, and the inserting write's foreign-key checks find
their parents (the memberships, the server, the assigned roles) already held.
The assignments a role change deletes are the last rows it locks, and no other
transaction can hold one by then: it holds the member's membership
``FOR UPDATE`` and the roles, and an Owner assignment since step 5. Against the
deleters:

- a member removal holds the community row, then locks the membership
  (``FOR UPDATE``), then its last-owner guard locks the Owner assignments, then
  its cascade the membership's assignments and grants -- the order above;
- a role deletion locks the role, then its cascade the assignments, in one
  statement;
- a server deletion locks the server, then its cascade the grants;
- an account deletion takes the account write lock (exclusive) right after its
  ``user`` row locks and before any other, and its cascade then locks the
  account's memberships, their assignments and its grants -- the order above.
  A deletion waiting at step 0 holds only ``user`` rows
  (``FOR NO KEY UPDATE``), which no transaction of this context waits for;
- a community deletion locks the community row (``FOR UPDATE``, the lock its
  DELETE takes) and, while the community holds a server, is refused before its
  DELETE runs (issues #3218, #4033). The DELETE then locks the rows it
  cascades to (issue #4021): every table here, though no grant, which names a
  server of the community. The schema does not fix the order of those
  cascades -- a row's run in the order of their trigger names, which embed
  OIDs -- so a write that locks one of those rows and can then wait for another
  holds the community row first (step 1). Whichever of the two locks it first,
  the other waits there holding nothing the first needs. A role deletion takes
  no such hold: a deletion deletes every role before any assignment, so it
  never holds an assignment the role deletion waits for while it waits for the
  role.

A write that waited for the deletion, or began after it committed, finds the
community gone at step 1 and raises :class:`CommunityNotFoundError` (issue
#2967). So does a member addition, whose INSERT is its only lock of this
context: it meets the deletion at its foreign key onto ``community``
(``adapters/integrity.py``).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from mc_server_dashboard_api.community.domain.entities import Membership
from mc_server_dashboard_api.community.domain.errors import (
    CommunityNotFoundError,
    GatePermissionMissingError,
    PermissionCeilingExceededError,
)
from mc_server_dashboard_api.community.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityId,
    Permission,
    RoleId,
    UserId,
)


async def hold_community(uow: UnitOfWork, community_id: CommunityId) -> None:
    """Hold the community against its deletion until the transaction ends.

    Step 1 of the lock order. Raises :class:`CommunityNotFoundError` when the
    community is gone: a deletion committed first, or committed while this
    waited for it.
    """
    if not await uow.communities.hold(community_id):
        raise CommunityNotFoundError(str(community_id.value))


async def lock_actor_ceiling(
    uow: UnitOfWork,
    *,
    actor_id: UserId,
    community_id: CommunityId,
    held: Sequence[Membership] | None = None,
    role_to_update: RoleId | None = None,
    roles_to_share: Sequence[RoleId] = (),
) -> set[Permission]:
    """Return what the actor's roles give, locked until the transaction ends.

    This is the actor's ceiling for a role operation, and the set the gate is
    checked against (:func:`check_gate`). A grant operation's ceiling also
    counts the actor's own grant on the resource, which
    :func:`enforce_permission_ceiling` locks after these (step 6).

    ``role_to_update`` is locked ``FOR UPDATE``, and ``roles_to_share`` share-
    locked, in the same ordered pass as the actor's roles, for a write that
    depends on those roles' current state; they count toward the ceiling only
    if the actor holds them.

    The caller holds the community first (lock order step 1), so an actor
    without a membership is not a member of a community that exists, and gets
    the empty ceiling. A caller that also writes under a recipient's membership
    holds both memberships first too (step 2); the actor's is then already held
    here. One that locks the recipient's ``FOR UPDATE`` passes what that pass
    returned as ``held``: an actor absent from it stays absent, since holding a
    membership added meanwhile would take it out of order. Nothing here checks
    the hold: a new caller takes it, and adds its write to ``_NOT_FOUND_WRITES`` in
    ``tests/integration/test_community_delete_mid_write_races.py``. Without the
    hold, a deleted community gives it the empty ceiling and a ceiling refusal
    instead of the not-found, and the deadlock with the deletion returns.
    """
    if held is None:
        held = await uow.memberships.hold_for_users(community_id, [actor_id])
    membership = next((m for m in held if m.user_id == actor_id), None)
    role_ids = (
        [] if membership is None else await uow.memberships.list_role_ids(membership.id)
    )
    roles = await uow.roles.lock_by_ids(
        community_id, [*role_ids, *roles_to_share], for_update=role_to_update
    )
    # The actor holds every role of theirs the pass returned: the membership's
    # hold keeps its assignments from changing since they were read, but for a
    # deleted role's, and such a role is not returned (#4097).
    ceiling: set[Permission] = set()
    for role in roles:
        if role.id in role_ids:
            ceiling |= role.permissions
    return ceiling


def check_gate(role_permissions: set[Permission], gate: Permission) -> None:
    """Raise :class:`GatePermissionMissingError` unless the roles give ``gate``.

    ``role_permissions`` is what :func:`lock_actor_ceiling` returned, so the
    roles stay locked until the conferral commits.
    """
    if gate not in role_permissions:
        raise GatePermissionMissingError(gate.value)


def check_permission_ceiling(
    ceiling: set[Permission], conferred: set[Permission]
) -> None:
    """Raise :class:`PermissionCeilingExceededError` listing ``conferred - ceiling``."""
    exceeded = conferred - ceiling
    if exceeded:
        raise PermissionCeilingExceededError(sorted(p.value for p in exceeded))


async def enforce_permission_ceiling(
    uow: UnitOfWork,
    *,
    actor_id: UserId,
    community_id: CommunityId,
    gate: Permission,
    conferred: set[Permission],
    resource_type: str | None = None,
    resource_id: uuid.UUID | None = None,
) -> None:
    """Raise unless the actor still holds ``gate`` and every permission conferred.

    Locks the actor's roles as :func:`lock_actor_ceiling` does, the caller
    holding the community first, and checks ``gate`` against them. When
    ``resource_type`` and ``resource_id`` are given (a grant's creation), it
    then locks the actor's own grant on that exact resource, which counts
    toward the ceiling. The write that follows in the same transaction thus
    commits only on authority the actor still holds. Raises
    :class:`GatePermissionMissingError`, then
    :class:`PermissionCeilingExceededError` listing the exceeded codes. A
    conferral of no permission is still checked against its gate.
    """
    ceiling = await lock_actor_ceiling(
        uow, actor_id=actor_id, community_id=community_id
    )
    check_gate(ceiling, gate)
    if resource_type is not None and resource_id is not None:
        actor_grant = await uow.resource_grants.lock_for_user_resource(
            actor_id, community_id, resource_type, resource_id
        )
        if actor_grant is not None:
            ceiling |= actor_grant.permissions
    check_permission_ceiling(ceiling, conferred)
