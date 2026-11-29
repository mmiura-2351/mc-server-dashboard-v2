"""Unit tests for the membership use cases (FR-MEM-1/2/3, role assignment).

Against the in-memory fakes (TESTING.md Section 4). The authorization gate lives
in the route dependency, so these verify only the data behaviour: add validates
the user and stages a membership; remove deletes the membership in this
community while leaving the user's other memberships untouched (FR-MEM-2/3), and
refuses to remove the last Owner-role holder (the membership's grants cascade in
PostgreSQL, pinned by ``tests/integration/test_community_membership.py``); list
returns members with their role names; role assign/unassign validate the role
belongs to *this* community (cross-community assignment must fail — FR-AUTHZ-4).
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest

from mc_server_dashboard_api.community.application.manage_membership import (
    AddMember,
    AssignRole,
    ListMembers,
    RemoveMember,
    UnassignRole,
)
from mc_server_dashboard_api.community.domain.clock import Clock
from mc_server_dashboard_api.community.domain.entities import Community, Role
from mc_server_dashboard_api.community.domain.errors import (
    CommunityNotFoundError,
    LastOwnerRemovalError,
    MembershipNotFoundError,
    MemberUserNotFoundError,
    RoleNotFoundError,
)
from mc_server_dashboard_api.community.domain.permissions import OWNER_ROLE_NAME
from mc_server_dashboard_api.community.domain.user_directory import UserDirectory
from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityId,
    CommunityName,
    Permission,
    RoleId,
    RoleName,
    UserId,
)
from tests.community.fakes import FakeAuthzUnitOfWork

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)


class _FakeClock(Clock):
    def now(self) -> dt.datetime:
        return _NOW


class _FakeUserDirectory(UserDirectory):
    def __init__(
        self,
        *,
        usernames: dict[UserId, str] | None = None,
        by_username: dict[str, UserId] | None = None,
    ) -> None:
        self._usernames = usernames or {}
        self._by_username = by_username or {}
        self.usernames_for_calls: list[list[UserId]] = []

    async def resolve_username(self, username: str) -> UserId | None:
        # Case-insensitive exact match, mirroring the identity uniqueness key.
        for name, uid in self._by_username.items():
            if name.casefold() == username.casefold():
                return uid
        return None

    async def usernames_for(self, user_ids: list[UserId]) -> dict[UserId, str]:
        self.usernames_for_calls.append(list(user_ids))
        return {uid: self._usernames[uid] for uid in user_ids if uid in self._usernames}


def _seed_community(uow: FakeAuthzUnitOfWork, name: str = "guild") -> Community:
    community = Community(
        id=CommunityId.new(),
        name=CommunityName(name),
        created_at=_NOW,
        updated_at=_NOW,
    )
    uow.communities.seed(community)
    return community


def _seed_owner_role(uow: FakeAuthzUnitOfWork, community_id: CommunityId) -> Role:
    role = Role(
        id=RoleId.new(),
        community_id=community_id,
        name=RoleName(OWNER_ROLE_NAME),
        permissions=set(),
        created_at=_NOW,
        updated_at=_NOW,
        is_preset=True,
    )
    uow.roles.seed(role)
    return role


# --- AddMember --------------------------------------------------------------


async def test_add_member_stages_membership_and_commits() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())

    membership = await AddMember(
        uow=uow, users=_FakeUserDirectory(), clock=_FakeClock()
    )(community_id=community.id, user_id=user)

    assert membership.user_id == user
    assert membership.community_id == community.id
    persisted = await uow.memberships.get_by_user_and_community(user, community.id)
    assert persisted is not None
    assert uow.commits == 1


async def test_add_member_unknown_user_is_rejected_and_not_committed() -> None:
    # Checked in the add's own transaction, under the account's hold (#3856).
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    uow.users.absent.add(user)
    with pytest.raises(MemberUserNotFoundError):
        await AddMember(uow=uow, users=_FakeUserDirectory(), clock=_FakeClock())(
            community_id=community.id, user_id=user
        )
    assert await uow.memberships.get_by_user_and_community(user, community.id) is None
    assert uow.commits == 0


async def test_add_member_resolves_username_and_commits() -> None:
    # A non-admin owner names the account directly; the use case resolves it to
    # an id and stages the membership (issue #355).
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    users = _FakeUserDirectory(by_username={"Alice": user})

    membership = await AddMember(uow=uow, users=users, clock=_FakeClock())(
        community_id=community.id, username="alice"
    )

    assert membership.user_id == user
    persisted = await uow.memberships.get_by_user_and_community(user, community.id)
    assert persisted is not None
    assert uow.commits == 1


async def test_add_member_username_of_a_deleted_account_is_rejected() -> None:
    # The name resolved, but the account was deleted before the add's hold on
    # it (#3856): rejected like an unknown user, and nothing is written.
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    uow.users.absent.add(user)
    users = _FakeUserDirectory(by_username={"alice": user})

    with pytest.raises(MemberUserNotFoundError):
        await AddMember(uow=uow, users=users, clock=_FakeClock())(
            community_id=community.id, username="alice"
        )
    assert await uow.memberships.get_by_user_and_community(user, community.id) is None
    assert uow.commits == 0


async def test_add_member_unknown_username_is_rejected_like_unknown_id() -> None:
    # No match resolves to the same MemberUserNotFoundError as an unknown id, so
    # there is no existence differential to enumerate (issue #355).
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    with pytest.raises(MemberUserNotFoundError):
        await AddMember(uow=uow, users=_FakeUserDirectory(), clock=_FakeClock())(
            community_id=community.id, username="ghost"
        )
    assert uow.commits == 0


# --- RemoveMember -----------------------------------------------------------


async def test_remove_member_deletes_membership() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    uow.add_role(user, community.id, {Permission("server:read")})

    await RemoveMember(uow=uow)(community_id=community.id, user_id=user)

    assert await uow.memberships.get_by_user_and_community(user, community.id) is None
    assert uow.commits == 1


async def test_remove_member_keeps_memberships_in_other_communities() -> None:
    # FR-MEM-2/FR-MEM-3 scoping: removing the user from B leaves A intact.
    uow = FakeAuthzUnitOfWork()
    community_a = _seed_community(uow, "a")
    community_b = _seed_community(uow, "b")
    user = UserId(uuid.uuid4())
    uow.add_role(user, community_a.id, {Permission("server:read")})
    uow.add_role(user, community_b.id, {Permission("server:read")})

    await RemoveMember(uow=uow)(community_id=community_b.id, user_id=user)

    assert await uow.memberships.get_by_user_and_community(user, community_b.id) is None
    assert (
        await uow.memberships.get_by_user_and_community(user, community_a.id)
        is not None
    )


async def test_remove_non_member_raises_not_found() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    with pytest.raises(MembershipNotFoundError):
        await RemoveMember(uow=uow)(
            community_id=community.id, user_id=UserId(uuid.uuid4())
        )


async def test_remove_member_of_a_deleted_community_raises_community_not_found() -> (
    None
):
    # The removal holds the community first, and a deletion took it (#4021).
    uow = FakeAuthzUnitOfWork()
    with pytest.raises(CommunityNotFoundError):
        await RemoveMember(uow=uow)(
            community_id=CommunityId.new(), user_id=UserId(uuid.uuid4())
        )
    assert uow.commits == 0


async def test_remove_last_owner_is_rejected() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    owner_role = _seed_owner_role(uow, community.id)
    owner = UserId(uuid.uuid4())
    membership = uow._membership_for(owner, community.id)
    uow.memberships.role_ids.setdefault(membership.id, []).append(owner_role.id)

    with pytest.raises(LastOwnerRemovalError):
        await RemoveMember(uow=uow)(community_id=community.id, user_id=owner)
    # Nothing removed/committed.
    assert (
        await uow.memberships.get_by_user_and_community(owner, community.id) is not None
    )
    assert uow.commits == 0


async def test_remove_owner_allowed_when_another_owner_remains() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    owner_role = _seed_owner_role(uow, community.id)
    first = UserId(uuid.uuid4())
    second = UserId(uuid.uuid4())
    for user in (first, second):
        membership = uow._membership_for(user, community.id)
        uow.memberships.role_ids.setdefault(membership.id, []).append(owner_role.id)

    await RemoveMember(uow=uow)(community_id=community.id, user_id=first)

    assert await uow.memberships.get_by_user_and_community(first, community.id) is None
    assert (
        await uow.memberships.get_by_user_and_community(second, community.id)
        is not None
    )


async def test_remove_member_succeeds_when_no_preset_owner_role() -> None:
    # When the community has no preset Owner role, _guard_last_owner is a no-op
    # and the removal proceeds normally.  Exercises the early-return branch at
    # lines 69-70 of manage_membership.py.
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    uow._membership_for(user, community.id)

    await RemoveMember(uow=uow)(community_id=community.id, user_id=user)

    assert await uow.memberships.get_by_user_and_community(user, community.id) is None
    assert uow.commits == 1


async def test_remove_non_owner_is_allowed_even_as_sole_owner_exists() -> None:
    # A non-owner member can always be removed; the last-Owner guard only bites
    # the Owner-role holder.
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    owner_role = _seed_owner_role(uow, community.id)
    owner = UserId(uuid.uuid4())
    plain = UserId(uuid.uuid4())
    owner_membership = uow._membership_for(owner, community.id)
    uow.memberships.role_ids.setdefault(owner_membership.id, []).append(owner_role.id)
    uow._membership_for(plain, community.id)

    await RemoveMember(uow=uow)(community_id=community.id, user_id=plain)

    assert await uow.memberships.get_by_user_and_community(plain, community.id) is None


# --- ListMembers ------------------------------------------------------------


async def test_list_members_returns_members_with_role_names_and_username() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    uow.add_role(user, community.id, {Permission("server:read")}, name="Editor")
    users = _FakeUserDirectory(usernames={user: "alice"})

    members = await ListMembers(uow=uow, users=users)(community_id=community.id)

    assert len(members) == 1
    assert members[0].user_id == user
    assert members[0].role_names == ["Editor"]
    assert members[0].username == "alice"


async def test_list_members_resolves_usernames_in_one_batch_call() -> None:
    # The directory must be queried once for all members, not once per member.
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    first = UserId(uuid.uuid4())
    second = UserId(uuid.uuid4())
    uow.add_role(first, community.id, {Permission("server:read")}, name="Editor")
    uow._membership_for(second, community.id)
    users = _FakeUserDirectory(usernames={first: "alice", second: "bob"})

    members = await ListMembers(uow=uow, users=users)(community_id=community.id)

    assert len(users.usernames_for_calls) == 1
    assert set(users.usernames_for_calls[0]) == {first, second}
    by_user = {view.user_id: view.username for view in members}
    assert by_user == {first: "alice", second: "bob"}


async def test_list_members_unresolved_username_falls_back_to_none() -> None:
    # Defensive: membership.user_id FK is ON DELETE CASCADE, so a listed member
    # whose username does not resolve is unreachable in normal operation; the use
    # case still degrades gracefully rather than dropping the member.
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    uow._membership_for(user, community.id)
    users = _FakeUserDirectory(usernames={})

    members = await ListMembers(uow=uow, users=users)(community_id=community.id)

    assert len(members) == 1
    assert members[0].user_id == user
    assert members[0].username is None


async def test_list_members_missing_community_raises_not_found() -> None:
    uow = FakeAuthzUnitOfWork()
    with pytest.raises(CommunityNotFoundError):
        await ListMembers(uow=uow, users=_FakeUserDirectory())(
            community_id=CommunityId(uuid.uuid4())
        )


# --- AssignRole / UnassignRole ---------------------------------------------


async def test_assign_role_attaches_role_to_member() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    actor = UserId(uuid.uuid4())
    membership = uow._membership_for(user, community.id)
    role = _seed_owner_role(uow, community.id)
    # The seeded owner role has empty permissions, so any actor passes the ceiling.
    uow._membership_for(actor, community.id)

    await AssignRole(uow=uow)(
        community_id=community.id, user_id=user, role_id=role.id, actor_id=actor
    )

    assert await uow.memberships.list_role_ids(membership.id) == [role.id]
    assert uow.commits == 1


async def test_assign_role_is_idempotent() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    actor = UserId(uuid.uuid4())
    membership = uow._membership_for(user, community.id)
    role = _seed_owner_role(uow, community.id)
    uow.memberships.role_ids.setdefault(membership.id, []).append(role.id)
    uow._membership_for(actor, community.id)

    await AssignRole(uow=uow)(
        community_id=community.id, user_id=user, role_id=role.id, actor_id=actor
    )

    assert await uow.memberships.list_role_ids(membership.id) == [role.id]
    assert uow.commits == 0


async def test_assign_role_holds_only_the_recipient_account() -> None:
    # The recipient's account is held, never also the actor's, as in
    # CreateGrant: two accounts whose lock keys collide share one account write
    # lock, which cannot close a wait cycle only because no transaction takes
    # it for two accounts (#3881).
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    actor = UserId(uuid.uuid4())
    uow._membership_for(user, community.id)
    role = _seed_owner_role(uow, community.id)
    uow._membership_for(actor, community.id)

    await AssignRole(uow=uow)(
        community_id=community.id, user_id=user, role_id=role.id, actor_id=actor
    )

    assert uow.users.checked == [user]


async def test_assign_role_to_non_member_raises_not_found() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    role = _seed_owner_role(uow, community.id)
    actor = UserId(uuid.uuid4())
    uow._membership_for(actor, community.id)
    with pytest.raises(MembershipNotFoundError):
        await AssignRole(uow=uow)(
            community_id=community.id,
            user_id=UserId(uuid.uuid4()),
            role_id=role.id,
            actor_id=actor,
        )


async def test_assign_role_to_a_deleted_account_raises_not_found() -> None:
    # The recipient's account was deleted before the assignment's hold on it
    # (#3217): refused like a non-member's, and nothing is written.
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    actor = UserId(uuid.uuid4())
    membership = uow._membership_for(user, community.id)
    role = _seed_owner_role(uow, community.id)
    uow._membership_for(actor, community.id)
    uow.users.absent.add(user)

    with pytest.raises(MembershipNotFoundError):
        await AssignRole(uow=uow)(
            community_id=community.id, user_id=user, role_id=role.id, actor_id=actor
        )
    assert await uow.memberships.list_role_ids(membership.id) == []
    assert uow.commits == 0


async def test_assign_unknown_role_raises_not_found() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    actor = UserId(uuid.uuid4())
    uow._membership_for(user, community.id)
    uow._membership_for(actor, community.id)
    with pytest.raises(RoleNotFoundError):
        await AssignRole(uow=uow)(
            community_id=community.id,
            user_id=user,
            role_id=RoleId(uuid.uuid4()),
            actor_id=actor,
        )


async def test_assign_role_from_another_community_fails() -> None:
    # Security-critical: the membership_role FK accepts any role id, so the use
    # case must reject a role belonging to a different community (FR-AUTHZ-4).
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow, "mine")
    other = _seed_community(uow, "other")
    foreign_role = _seed_owner_role(uow, other.id)
    user = UserId(uuid.uuid4())
    actor = UserId(uuid.uuid4())
    membership = uow._membership_for(user, community.id)
    uow._membership_for(actor, community.id)

    with pytest.raises(RoleNotFoundError):
        await AssignRole(uow=uow)(
            community_id=community.id,
            user_id=user,
            role_id=foreign_role.id,
            actor_id=actor,
        )
    assert await uow.memberships.list_role_ids(membership.id) == []


async def test_unassign_role_detaches_role() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    membership = uow._membership_for(user, community.id)
    role_id = uow.add_role(user, community.id, {Permission("server:read")})

    await UnassignRole(uow=uow)(
        community_id=community.id, user_id=user, role_id=role_id
    )

    assert await uow.memberships.list_role_ids(membership.id) == []
    assert uow.commits == 1


async def test_unassign_role_in_a_deleted_community_raises_community_not_found() -> (
    None
):
    # The unassignment holds the community first, and a deletion took it (#4021).
    uow = FakeAuthzUnitOfWork()
    with pytest.raises(CommunityNotFoundError):
        await UnassignRole(uow=uow)(
            community_id=CommunityId.new(),
            user_id=UserId(uuid.uuid4()),
            role_id=RoleId.new(),
        )
    assert uow.commits == 0


async def test_unassign_last_owner_is_rejected() -> None:
    # The preset Owner role cannot be stripped from its sole holder, which would
    # orphan the community (same invariant as RemoveMember's last-Owner guard).
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    owner_role = _seed_owner_role(uow, community.id)
    owner = UserId(uuid.uuid4())
    membership = uow._membership_for(owner, community.id)
    uow.memberships.role_ids.setdefault(membership.id, []).append(owner_role.id)

    with pytest.raises(LastOwnerRemovalError):
        await UnassignRole(uow=uow)(
            community_id=community.id, user_id=owner, role_id=owner_role.id
        )
    # Nothing detached/committed.
    assert await uow.memberships.list_role_ids(membership.id) == [owner_role.id]
    assert uow.commits == 0


async def test_unassign_owner_allowed_when_another_owner_remains() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    owner_role = _seed_owner_role(uow, community.id)
    first = UserId(uuid.uuid4())
    second = UserId(uuid.uuid4())
    memberships = {}
    for user in (first, second):
        membership = uow._membership_for(user, community.id)
        uow.memberships.role_ids.setdefault(membership.id, []).append(owner_role.id)
        memberships[user] = membership

    await UnassignRole(uow=uow)(
        community_id=community.id, user_id=first, role_id=owner_role.id
    )

    assert await uow.memberships.list_role_ids(memberships[first].id) == []
    assert await uow.memberships.list_role_ids(memberships[second].id) == [
        owner_role.id
    ]
    assert uow.commits == 1


async def test_unassign_role_from_another_community_fails() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow, "mine")
    other = _seed_community(uow, "other")
    foreign_role = _seed_owner_role(uow, other.id)
    user = UserId(uuid.uuid4())
    uow._membership_for(user, community.id)

    with pytest.raises(RoleNotFoundError):
        await UnassignRole(uow=uow)(
            community_id=community.id, user_id=user, role_id=foreign_role.id
        )
