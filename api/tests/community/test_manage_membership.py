"""Unit tests for the membership use cases (FR-MEM-1/2/3, role assignment).

Against the in-memory fakes (TESTING.md Section 4). The authorization gate lives
in the route dependency, so these verify only the data behaviour: add validates
the user and stages a membership; remove deletes the membership in this
community while leaving the user's other memberships untouched (FR-MEM-2/3), and
refuses to remove the last Owner-role holder (the membership's grants cascade in
PostgreSQL, pinned by ``tests/integration/test_community_membership.py``); list
returns members with their roles; a role change replaces the member's set, all or
nothing, and validates that the roles belong to *this* community (cross-community
assignment must fail — FR-AUTHZ-4).
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest

from mc_server_dashboard_api.community.application.manage_membership import (
    AddMember,
    ListMembers,
    RemoveMember,
    SetMemberRoles,
)
from mc_server_dashboard_api.community.domain.clock import Clock
from mc_server_dashboard_api.community.domain.entities import (
    Community,
    Membership,
    Role,
)
from mc_server_dashboard_api.community.domain.errors import (
    CommunityNotFoundError,
    LastOwnerRemovalError,
    MemberRolesChangedError,
    MembershipNotFoundError,
    MemberUserNotFoundError,
    RoleNotFoundError,
)
from mc_server_dashboard_api.community.domain.permissions import (
    COMMUNITY_PERMISSIONS,
    OWNER_ROLE_NAME,
)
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
        permissions=set(COMMUNITY_PERMISSIONS),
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


async def test_list_members_returns_members_with_roles_and_username() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    uow.add_role(user, community.id, {Permission("server:read")}, name="Editor")
    users = _FakeUserDirectory(usernames={user: "alice"})

    members = await ListMembers(uow=uow, users=users)(community_id=community.id)

    assert len(members) == 1
    assert members[0].user_id == user
    assert [role.name.value for role in members[0].roles] == ["Editor"]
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


# --- SetMemberRoles --------------------------------------------------------


def _hold(uow: FakeAuthzUnitOfWork, membership: Membership, *roles: Role) -> None:
    uow.memberships.role_ids.setdefault(membership.id, []).extend(r.id for r in roles)


async def test_set_member_roles_swaps_roles_in_one_commit() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    actor = UserId(uuid.uuid4())
    membership = uow._membership_for(user, community.id)
    kept = uow.add_role(user, community.id, {Permission("server:read")})
    lost = uow.add_role(user, community.id, {Permission("server:read")})
    uow.add_role(
        actor, community.id, {Permission("role:manage"), Permission("server:read")}
    )
    gained = uow.add_role(actor, community.id, {Permission("server:read")})

    change = await SetMemberRoles(uow=uow)(
        community_id=community.id,
        user_id=user,
        role_ids={kept, gained},
        expected_role_ids={kept, lost},
        actor_id=actor,
    )

    assert set(await uow.memberships.list_role_ids(membership.id)) == {kept, gained}
    assert (change.assigned, change.unassigned) == ({gained}, {lost})
    assert uow.commits == 1


async def test_set_member_roles_already_held_commits_nothing() -> None:
    # A request sent again after its answer was lost: the member holds the roles
    # already, and no longer the ones expected.
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    actor = UserId(uuid.uuid4())
    membership = uow._membership_for(user, community.id)
    role_id = uow.add_role(user, community.id, {Permission("server:read")})
    uow._membership_for(actor, community.id)

    change = await SetMemberRoles(uow=uow)(
        community_id=community.id,
        user_id=user,
        role_ids={role_id},
        expected_role_ids=set(),
        actor_id=actor,
    )

    assert await uow.memberships.list_role_ids(membership.id) == [role_id]
    assert (change.assigned, change.unassigned) == (set(), set())
    assert uow.commits == 0


async def test_set_member_roles_from_a_stale_set_is_rejected() -> None:
    # Another change gave the member a role this one does not know of: replacing
    # the set would take it away unseen (#4097).
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    actor = UserId(uuid.uuid4())
    membership = uow._membership_for(user, community.id)
    first = uow.add_role(user, community.id, {Permission("server:read")})
    meanwhile = uow.add_role(user, community.id, {Permission("server:read")})
    wanted = uow.add_role(actor, community.id, {Permission("server:read")})

    with pytest.raises(MemberRolesChangedError):
        await SetMemberRoles(uow=uow)(
            community_id=community.id,
            user_id=user,
            role_ids={first, wanted},
            expected_role_ids={first},
            actor_id=actor,
        )
    assert await uow.memberships.list_role_ids(membership.id) == [first, meanwhile]
    assert uow.commits == 0


async def test_set_member_roles_holds_only_the_recipient_account() -> None:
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
    _hold(uow, uow._membership_for(actor, community.id), role)

    await SetMemberRoles(uow=uow)(
        community_id=community.id,
        user_id=user,
        role_ids={role.id},
        expected_role_ids=set(),
        actor_id=actor,
    )

    assert uow.users.checked == [user]


async def test_set_member_roles_of_a_non_member_raises_not_found() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    role = _seed_owner_role(uow, community.id)
    actor = UserId(uuid.uuid4())
    uow._membership_for(actor, community.id)
    with pytest.raises(MembershipNotFoundError):
        await SetMemberRoles(uow=uow)(
            community_id=community.id,
            user_id=UserId(uuid.uuid4()),
            role_ids={role.id},
            expected_role_ids=set(),
            actor_id=actor,
        )


async def test_set_member_roles_of_a_deleted_account_raises_not_found() -> None:
    # The recipient's account was deleted before the change's hold on it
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
        await SetMemberRoles(uow=uow)(
            community_id=community.id,
            user_id=user,
            role_ids={role.id},
            expected_role_ids=set(),
            actor_id=actor,
        )
    assert await uow.memberships.list_role_ids(membership.id) == []
    assert uow.commits == 0


async def test_set_member_roles_to_an_unknown_role_raises_not_found() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    user = UserId(uuid.uuid4())
    actor = UserId(uuid.uuid4())
    uow._membership_for(user, community.id)
    uow._membership_for(actor, community.id)
    with pytest.raises(RoleNotFoundError):
        await SetMemberRoles(uow=uow)(
            community_id=community.id,
            user_id=user,
            role_ids={RoleId(uuid.uuid4())},
            expected_role_ids=set(),
            actor_id=actor,
        )


async def test_set_member_roles_to_a_role_of_another_community_fails() -> None:
    # Security-critical: the membership_role FK accepts any role id, so the use
    # case must reject a role belonging to a different community (FR-AUTHZ-4).
    # The role it would unassign stays.
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow, "mine")
    other = _seed_community(uow, "other")
    foreign_role = _seed_owner_role(uow, other.id)
    user = UserId(uuid.uuid4())
    actor = UserId(uuid.uuid4())
    membership = uow._membership_for(user, community.id)
    held = uow.add_role(user, community.id, {Permission("server:read")})
    uow._membership_for(actor, community.id)

    with pytest.raises(RoleNotFoundError):
        await SetMemberRoles(uow=uow)(
            community_id=community.id,
            user_id=user,
            role_ids={foreign_role.id},
            expected_role_ids={held},
            actor_id=actor,
        )
    assert await uow.memberships.list_role_ids(membership.id) == [held]


async def test_set_member_roles_in_a_deleted_community_raises_community_not_found() -> (
    None
):
    # The change holds the community first, and a deletion took it (#4021).
    uow = FakeAuthzUnitOfWork()
    with pytest.raises(CommunityNotFoundError):
        await SetMemberRoles(uow=uow)(
            community_id=CommunityId.new(),
            user_id=UserId(uuid.uuid4()),
            role_ids=set(),
            expected_role_ids=set(),
            actor_id=UserId(uuid.uuid4()),
        )
    assert uow.commits == 0


async def test_set_member_roles_without_owner_of_the_last_owner_is_rejected() -> None:
    # The preset Owner role cannot be stripped from its sole holder, which would
    # orphan the community (same invariant as RemoveMember's last-Owner guard).
    # The role the change would assign is not assigned either.
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    owner_role = _seed_owner_role(uow, community.id)
    owner = UserId(uuid.uuid4())
    membership = uow._membership_for(owner, community.id)
    _hold(uow, membership, owner_role)
    other_member = UserId(uuid.uuid4())
    other = uow.add_role(other_member, community.id, set())

    with pytest.raises(LastOwnerRemovalError):
        await SetMemberRoles(uow=uow)(
            community_id=community.id,
            user_id=owner,
            role_ids={other},
            expected_role_ids={owner_role.id},
            actor_id=owner,
        )
    # Nothing changed/committed.
    assert await uow.memberships.list_role_ids(membership.id) == [owner_role.id]
    assert uow.commits == 0


async def test_set_member_roles_without_owner_allowed_when_another_remains() -> None:
    uow = FakeAuthzUnitOfWork()
    community = _seed_community(uow)
    owner_role = _seed_owner_role(uow, community.id)
    first = UserId(uuid.uuid4())
    second = UserId(uuid.uuid4())
    memberships = {}
    for user in (first, second):
        memberships[user] = uow._membership_for(user, community.id)
        _hold(uow, memberships[user], owner_role)

    await SetMemberRoles(uow=uow)(
        community_id=community.id,
        user_id=first,
        role_ids=set(),
        expected_role_ids={owner_role.id},
        actor_id=first,
    )

    assert await uow.memberships.list_role_ids(memberships[first].id) == []
    assert await uow.memberships.list_role_ids(memberships[second].id) == [
        owner_role.id
    ]
    assert uow.commits == 1
