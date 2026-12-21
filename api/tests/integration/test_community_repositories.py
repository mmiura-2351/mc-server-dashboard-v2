"""Integration tests for the community repositories + UnitOfWork on PostgreSQL.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5). The schema is created and torn down per
test via the real migrations so the adapters run against the documented
shape (DATABASE.md Sections 5-6, 10). Users are inserted with raw SQL because the
community context does not own user creation; the FK to ``user.id`` is exercised
through them.
"""

from __future__ import annotations

import datetime as dt
import os
import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from mc_server_dashboard_api.community.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork,
)
from mc_server_dashboard_api.community.domain.entities import (
    Community,
    Membership,
    ResourceGrant,
    Role,
)
from mc_server_dashboard_api.community.domain.errors import (
    CommunityAlreadyExistsError,
    GrantResourceNotFoundError,
    MembershipAlreadyExistsError,
    ResourceGrantAlreadyExistsError,
    RoleAlreadyExistsError,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityId,
    CommunityName,
    MembershipId,
    Permission,
    ResourceGrantId,
    RoleId,
    RoleName,
    UserId,
)
from mc_server_dashboard_api.core.adapters.database import create_session_factory
from tests.integration.migrate import downgrade_base, upgrade_head

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    assert _DB_URL is not None
    await downgrade_base(_DB_URL)
    await upgrade_head(_DB_URL)
    eng = create_async_engine(_DB_URL)
    try:
        yield eng
    finally:
        await eng.dispose()
        await downgrade_base(_DB_URL)


async def _insert_user(engine: AsyncEngine, user_id: uuid.UUID, username: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                'INSERT INTO "user" '
                "(id, username, email, password_hash, is_platform_admin, "
                "created_at, updated_at) VALUES "
                "(:id, :username, :email, 'h', false, now(), now())"
            ),
            {"id": user_id, "username": username, "email": f"{username}@e.com"},
        )


async def _insert_server(
    engine: AsyncEngine, server_id: uuid.UUID, community_id: CommunityId
) -> None:
    """Insert a minimal ``server`` row directly (the community context does not own
    server creation), so the resource-existence checker has a real resource."""

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO server "
                "(id, community_id, name, mc_edition, mc_version, server_type, "
                "config, slug, desired_state, observed_state, "
                "created_at, updated_at) VALUES "
                "(:id, :cid, :name, 'java', '1.21', 'vanilla', "
                "'{}'::jsonb, :slug, 'stopped', 'stopped', now(), now())"
            ),
            {
                "id": server_id,
                "cid": community_id.value,
                "name": f"srv-{server_id}",
                "slug": f"srv-{str(server_id)[:8]}-00",
            },
        )


async def _seed_grant_parents(engine: AsyncEngine, *grants: ResourceGrant) -> None:
    """Insert the membership and server each grant references (issue #3216 FKs).

    A membership the test already added is left as it is.
    """

    memberships = {(g.membership_id, g.user_id, g.community_id) for g in grants}
    async with engine.begin() as conn:
        for membership_id, user_id, community_id in memberships:
            await conn.execute(
                text(
                    "INSERT INTO membership (id, user_id, community_id, created_at) "
                    "VALUES (:id, :uid, :cid, now()) ON CONFLICT DO NOTHING"
                ),
                {
                    "id": membership_id.value,
                    "uid": user_id.value,
                    "cid": community_id.value,
                },
            )
    for grant in grants:
        await _insert_server(engine, grant.resource_id, grant.community_id)


def _community(name: str = "guild") -> Community:
    return Community(
        id=CommunityId.new(),
        name=CommunityName(name),
        created_at=_NOW,
        updated_at=_NOW,
    )


def _role(community_id: CommunityId, name: str = "Owner") -> Role:
    return Role(
        id=RoleId.new(),
        community_id=community_id,
        name=RoleName(name),
        permissions={Permission("server:start"), Permission("server:stop")},
        created_at=_NOW,
        updated_at=_NOW,
        is_preset=True,
    )


# --- round-trips -----------------------------------------------------------


async def test_add_community_and_read_back(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    community = _community()
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        loaded = await uow.communities.get_by_id(community.id)
        by_name = await uow.communities.get_by_name(CommunityName("guild"))

    assert loaded is not None
    assert loaded.id == community.id
    assert loaded.max_servers is None
    assert loaded.max_members is None
    assert by_name is not None and by_name.id == community.id


async def test_add_role_round_trips_permissions(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    community = _community()
    role = _role(community.id)
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.roles.add(role)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        loaded = await uow.roles.get_by_id(role.id)
        listed = await uow.roles.list_for_community(community.id)

    assert loaded is not None
    assert loaded.permissions == role.permissions
    assert loaded.is_preset is True
    assert [r.id for r in listed] == [role.id]


async def test_get_roles_by_ids_returns_requested_subset(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    community = _community()
    role_a = _role(community.id, name="Alpha")
    role_b = _role(community.id, name="Beta")
    role_c = _role(community.id, name="Gamma")
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.roles.add(role_a)
        await uow.roles.add(role_b)
        await uow.roles.add(role_c)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        # A subset including an unknown id: the unknown id is silently skipped.
        loaded = await uow.roles.get_by_ids(
            [role_a.id, role_c.id, RoleId(uuid.uuid4())]
        )
        # Empty input short-circuits to no rows.
        empty = await uow.roles.get_by_ids([])

    assert {r.id for r in loaded} == {role_a.id, role_c.id}
    assert empty == []


async def test_membership_round_trip_and_lookup(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    user_id = uuid.uuid4()
    await _insert_user(engine, user_id, "alice")
    community = _community()
    membership = Membership(
        id=MembershipId.new(),
        user_id=UserId(user_id),
        community_id=community.id,
        created_at=_NOW,
    )
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.memberships.add(membership)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        by_pair = await uow.memberships.get_by_user_and_community(
            UserId(user_id), community.id
        )
    assert by_pair is not None
    assert by_pair.id == membership.id


async def test_resource_grant_round_trip(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    user_id = uuid.uuid4()
    await _insert_user(engine, user_id, "alice")
    community = _community()
    resource_id = uuid.uuid4()
    grant = ResourceGrant(
        id=ResourceGrantId.new(),
        membership_id=MembershipId.new(),
        user_id=UserId(user_id),
        community_id=community.id,
        resource_type="server",
        resource_id=resource_id,
        permissions={Permission("server:stop")},
        created_at=_NOW,
        updated_at=_NOW,
    )
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.commit()
    await _seed_grant_parents(engine, grant)
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.resource_grants.add(grant)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        loaded = await uow.resource_grants.get_for_user_resource(
            UserId(user_id), community.id, "server", resource_id
        )
    assert loaded is not None
    assert loaded.id == grant.id
    assert loaded.permissions == {Permission("server:stop")}


async def test_resource_grant_on_another_communitys_server_is_refused(
    engine: AsyncEngine,
) -> None:
    # The member and the server both exist, but in different communities: the
    # database refuses the row, and the refusal is the resource's not-found.
    factory = create_session_factory(engine)
    user_id = uuid.uuid4()
    await _insert_user(engine, user_id, "alice")
    community, other = _community("guild"), _community("other")
    membership = Membership(
        id=MembershipId.new(),
        user_id=UserId(user_id),
        community_id=community.id,
        created_at=_NOW,
    )
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.communities.add(other)
        await uow.memberships.add(membership)
        await uow.commit()
    server_id = uuid.uuid4()
    await _insert_server(engine, server_id, other.id)
    grant = ResourceGrant(
        id=ResourceGrantId.new(),
        membership_id=membership.id,
        user_id=UserId(user_id),
        community_id=community.id,
        resource_type="server",
        resource_id=server_id,
        permissions={Permission("server:stop")},
        created_at=_NOW,
        updated_at=_NOW,
    )

    with pytest.raises(GrantResourceNotFoundError):
        async with SqlAlchemyUnitOfWork(factory) as uow:
            await uow.resource_grants.add(grant)
            await uow.commit()
    async with SqlAlchemyUnitOfWork(factory) as uow:
        assert await uow.resource_grants.get_by_id(grant.id) is None


# --- UnitOfWork semantics --------------------------------------------------


async def test_rollback_when_block_not_committed(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    community = _community()
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        # No commit: leaving the block must roll back.

    async with SqlAlchemyUnitOfWork(factory) as uow:
        assert await uow.communities.get_by_id(community.id) is None


# --- uniqueness constraints ------------------------------------------------


async def test_duplicate_community_name_raises(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(_community("dup"))
        await uow.commit()
    with pytest.raises(CommunityAlreadyExistsError):
        async with SqlAlchemyUnitOfWork(factory) as uow:
            await uow.communities.add(_community("dup"))
            await uow.commit()


async def test_duplicate_role_name_in_community_raises(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    community = _community()
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.roles.add(_role(community.id, "Owner"))
        await uow.commit()
    with pytest.raises(RoleAlreadyExistsError):
        async with SqlAlchemyUnitOfWork(factory) as uow:
            await uow.roles.add(_role(community.id, "Owner"))
            await uow.commit()


async def test_role_rename_onto_an_existing_name_raises(engine: AsyncEngine) -> None:
    """``roles.update`` translates ``uq_role_community_name`` at its own execute.

    A rename UPDATE violates at statement end, inside the transaction — before the
    translating ``commit`` is ever reached — so without a wrap at the execute site
    this raises a raw ``IntegrityError`` (issue #2611).
    """

    factory = create_session_factory(engine)
    community = _community()
    renamed = _role(community.id, "Moderator")
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.roles.add(_role(community.id, "Owner"))
        await uow.roles.add(renamed)
        await uow.commit()

    with pytest.raises(RoleAlreadyExistsError):
        async with SqlAlchemyUnitOfWork(factory) as uow:
            await uow.roles.update(
                renamed.id, name=RoleName("Owner"), updated_at=renamed.updated_at
            )
            await uow.commit()


async def test_community_rename_onto_an_existing_name_raises(
    engine: AsyncEngine,
) -> None:
    """``communities.update`` translates ``uq_community_name`` at its own execute.

    ``RenameCommunity`` pre-checks the name, so only a racer reaches this — but it
    reaches the same unwrapped UPDATE the role rename does (issue #2611).
    """

    factory = create_session_factory(engine)
    taken = _community("taken")
    renamed = _community("free")
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(taken)
        await uow.communities.add(renamed)
        await uow.commit()

    renamed.name = CommunityName("taken")
    with pytest.raises(CommunityAlreadyExistsError):
        async with SqlAlchemyUnitOfWork(factory) as uow:
            await uow.communities.update(renamed)
            await uow.commit()


async def test_same_role_name_in_two_communities_is_allowed(
    engine: AsyncEngine,
) -> None:
    factory = create_session_factory(engine)
    a = _community("a")
    b = _community("b")
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(a)
        await uow.communities.add(b)
        await uow.roles.add(_role(a.id, "Owner"))
        await uow.roles.add(_role(b.id, "Owner"))
        await uow.commit()
    async with SqlAlchemyUnitOfWork(factory) as uow:
        assert len(await uow.roles.list_for_community(a.id)) == 1
        assert len(await uow.roles.list_for_community(b.id)) == 1


async def test_duplicate_membership_pair_raises(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    user_id = uuid.uuid4()
    await _insert_user(engine, user_id, "alice")
    community = _community()
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.memberships.add(
            Membership(
                id=MembershipId.new(),
                user_id=UserId(user_id),
                community_id=community.id,
                created_at=_NOW,
            )
        )
        await uow.commit()
    with pytest.raises(MembershipAlreadyExistsError):
        async with SqlAlchemyUnitOfWork(factory) as uow:
            await uow.memberships.add(
                Membership(
                    id=MembershipId.new(),
                    user_id=UserId(user_id),
                    community_id=community.id,
                    created_at=_NOW,
                )
            )
            await uow.commit()


async def test_duplicate_resource_grant_triple_raises(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    user_id = uuid.uuid4()
    await _insert_user(engine, user_id, "alice")
    community = _community()
    resource_id = uuid.uuid4()
    membership_id = MembershipId.new()

    def _grant() -> ResourceGrant:
        return ResourceGrant(
            id=ResourceGrantId.new(),
            membership_id=membership_id,
            user_id=UserId(user_id),
            community_id=community.id,
            resource_type="server",
            resource_id=resource_id,
            permissions={Permission("server:stop")},
            created_at=_NOW,
            updated_at=_NOW,
        )

    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.commit()
    await _seed_grant_parents(engine, _grant())
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.resource_grants.add(_grant())
        await uow.commit()
    with pytest.raises(ResourceGrantAlreadyExistsError):
        async with SqlAlchemyUnitOfWork(factory) as uow:
            await uow.resource_grants.add(_grant())
            await uow.commit()


# --- cascade behavior (DATABASE.md Section 10) -----------------------------


async def test_deleting_community_cascades_to_all_dependents(
    engine: AsyncEngine,
) -> None:
    factory = create_session_factory(engine)
    user_id = uuid.uuid4()
    await _insert_user(engine, user_id, "alice")
    community = _community()
    role = _role(community.id)
    membership = Membership(
        id=MembershipId.new(),
        user_id=UserId(user_id),
        community_id=community.id,
        created_at=_NOW,
    )
    resource_id = uuid.uuid4()
    grant = ResourceGrant(
        id=ResourceGrantId.new(),
        membership_id=membership.id,
        user_id=UserId(user_id),
        community_id=community.id,
        resource_type="server",
        resource_id=resource_id,
        permissions={Permission("server:stop")},
        created_at=_NOW,
        updated_at=_NOW,
    )
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.roles.add(role)
        await uow.memberships.add(membership)
        await uow.commit()
    await _seed_grant_parents(engine, grant)
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.resource_grants.add(grant)
        await uow.commit()
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.memberships.assign_role(membership.id, role.id)
        await uow.commit()

    # A community is deleted only once its servers are gone (issue #3218), and
    # the grant on a server goes with that server.
    async with engine.begin() as conn:
        await conn.execute(
            text("DELETE FROM server WHERE id = :id"), {"id": resource_id}
        )

    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.delete(community.id)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        assert await uow.communities.get_by_id(community.id) is None
        assert await uow.memberships.get_by_id(membership.id) is None
        assert await uow.roles.get_by_id(role.id) is None
        assert await uow.resource_grants.get_by_id(grant.id) is None
        assert await uow.memberships.list_role_ids(membership.id) == []
    # The user is global and must survive the community delete (FR-AUTH-5).
    async with engine.connect() as conn:
        count = (
            await conn.execute(
                text('SELECT count(*) FROM "user" WHERE id = :uid'),
                {"uid": user_id},
            )
        ).scalar_one()
    assert count == 1


async def test_deleting_membership_removes_only_membership_role_rows(
    engine: AsyncEngine,
) -> None:
    factory = create_session_factory(engine)
    user_id = uuid.uuid4()
    await _insert_user(engine, user_id, "alice")
    community = _community()
    role = _role(community.id)
    membership = Membership(
        id=MembershipId.new(),
        user_id=UserId(user_id),
        community_id=community.id,
        created_at=_NOW,
    )
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.roles.add(role)
        await uow.memberships.add(membership)
        await uow.commit()
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.memberships.assign_role(membership.id, role.id)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.memberships.delete(membership.id)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        assert await uow.memberships.get_by_id(membership.id) is None
        # The membership_role row is gone (ON DELETE CASCADE).
        assert await uow.memberships.list_role_ids(membership.id) == []
        # The role definition itself survives — it belongs to the community.
        assert await uow.roles.get_by_id(role.id) is not None


async def test_lock_by_ids_locks_no_role_of_another_community(
    engine: AsyncEngine,
) -> None:
    # The permission ceiling's role pass names the community, so a role a request
    # named in another community is neither returned nor locked, shared or as the
    # update target (issue #4027).
    factory = create_session_factory(engine)
    community, stranger = _community(), _community("strangers")
    shared, target = _role(community.id, "Editor"), _role(community.id, "Viewer")
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.communities.add(stranger)
        await uow.roles.add(shared)
        await uow.roles.add(target)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        assert (
            await uow.roles.lock_by_ids(stranger.id, [shared.id], for_update=target.id)
            == []
        )
        async with engine.connect() as other:
            lockable = await other.execute(
                text("SELECT id FROM role WHERE id IN (:a, :b) FOR UPDATE SKIP LOCKED"),
                {"a": shared.id.value, "b": target.id.value},
            )
            assert set(lockable.scalars().all()) == {shared.id.value, target.id.value}


async def test_update_role_persists_name_and_permissions(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    community = _community()
    role = _role(community.id, "Editor")
    role.is_preset = False
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.roles.add(role)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.roles.update(
            role.id,
            name=RoleName("Operator"),
            permissions={Permission("server:restart")},
            updated_at=role.updated_at,
        )
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        loaded = await uow.roles.get_by_id(role.id)
    assert loaded is not None
    assert loaded.name == RoleName("Operator")
    assert loaded.permissions == {Permission("server:restart")}


async def test_lock_by_id_locks_no_role_of_another_community(
    engine: AsyncEngine,
) -> None:
    # A request whose path names another community gets no role back, and takes
    # no lock on the role it named (issue #4027).
    factory = create_session_factory(engine)
    community, stranger = _community(), _community("strangers")
    role = _role(community.id, "Editor")
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.communities.add(stranger)
        await uow.roles.add(role)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        assert await uow.roles.lock_by_id(stranger.id, role.id) is None
        async with engine.connect() as other:
            lockable = await other.execute(
                text("SELECT id FROM role WHERE id = :id FOR UPDATE SKIP LOCKED"),
                {"id": role.id.value},
            )
            assert lockable.scalars().all() == [role.id.value]


async def test_delete_role_removes_the_row(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    community = _community()
    role = _role(community.id, "Editor")
    role.is_preset = False
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.roles.add(role)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.roles.delete(role.id)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        assert await uow.roles.get_by_id(role.id) is None


async def test_list_grants_for_community_filters_by_user(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    alice = uuid.uuid4()
    bob = uuid.uuid4()
    await _insert_user(engine, alice, "alice")
    await _insert_user(engine, bob, "bob")
    community = _community()
    grant_a = ResourceGrant(
        id=ResourceGrantId.new(),
        membership_id=MembershipId.new(),
        user_id=UserId(alice),
        community_id=community.id,
        resource_type="server",
        resource_id=uuid.uuid4(),
        permissions={Permission("server:start")},
        created_at=_NOW,
        updated_at=_NOW,
    )
    grant_b = ResourceGrant(
        id=ResourceGrantId.new(),
        membership_id=MembershipId.new(),
        user_id=UserId(bob),
        community_id=community.id,
        resource_type="server",
        resource_id=uuid.uuid4(),
        permissions={Permission("server:stop")},
        created_at=_NOW,
        updated_at=_NOW,
    )
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.commit()
    await _seed_grant_parents(engine, grant_a, grant_b)
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.resource_grants.add(grant_a)
        await uow.resource_grants.add(grant_b)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        everyone = await uow.resource_grants.list_for_community(community.id)
        just_alice = await uow.resource_grants.list_for_community(
            community.id, UserId(alice)
        )
    assert {g.id for g in everyone} == {grant_a.id, grant_b.id}
    assert {g.id for g in just_alice} == {grant_a.id}


async def test_delete_grant_by_id_removes_only_that_grant(
    engine: AsyncEngine,
) -> None:
    factory = create_session_factory(engine)
    user_id = uuid.uuid4()
    await _insert_user(engine, user_id, "alice")
    community = _community()
    membership_id = MembershipId.new()
    target = ResourceGrant(
        id=ResourceGrantId.new(),
        membership_id=membership_id,
        user_id=UserId(user_id),
        community_id=community.id,
        resource_type="server",
        resource_id=uuid.uuid4(),
        permissions={Permission("server:start")},
        created_at=_NOW,
        updated_at=_NOW,
    )
    survivor = ResourceGrant(
        id=ResourceGrantId.new(),
        membership_id=membership_id,
        user_id=UserId(user_id),
        community_id=community.id,
        resource_type="server",
        resource_id=uuid.uuid4(),
        permissions={Permission("server:stop")},
        created_at=_NOW,
        updated_at=_NOW,
    )
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.commit()
    await _seed_grant_parents(engine, target, survivor)
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.resource_grants.add(target)
        await uow.resource_grants.add(survivor)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.resource_grants.delete(target.id)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        assert await uow.resource_grants.get_by_id(target.id) is None
        assert await uow.resource_grants.get_by_id(survivor.id) is not None


async def test_resource_checker_finds_a_server_in_the_community(
    engine: AsyncEngine,
) -> None:
    factory = create_session_factory(engine)
    community = _community()
    server_id = uuid.uuid4()
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.commit()
    await _insert_server(engine, server_id, community.id)

    async with SqlAlchemyUnitOfWork(factory) as uow:
        assert await uow.resources.exists(community.id, "server", server_id) is True


async def test_resource_checker_rejects_unknown_and_cross_community(
    engine: AsyncEngine,
) -> None:
    factory = create_session_factory(engine)
    community = _community("guild")
    other = _community("other")
    server_id = uuid.uuid4()
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.communities.add(other)
        await uow.commit()
    await _insert_server(engine, server_id, other.id)

    async with SqlAlchemyUnitOfWork(factory) as uow:
        # Absent id, and a server that exists only in another community, both miss.
        assert await uow.resources.exists(community.id, "server", uuid.uuid4()) is False
        assert await uow.resources.exists(community.id, "server", server_id) is False


# --- admin-wide listing with counts (issue #489) ---------------------------


async def test_list_summaries_page_counts_members_and_servers(
    engine: AsyncEngine,
) -> None:
    factory = create_session_factory(engine)
    busy = Community(
        id=CommunityId.new(),
        name=CommunityName("busy"),
        created_at=dt.datetime(2026, 6, 2, tzinfo=dt.timezone.utc),
        updated_at=_NOW,
    )
    empty = Community(
        id=CommunityId.new(),
        name=CommunityName("empty"),
        created_at=dt.datetime(2026, 6, 1, tzinfo=dt.timezone.utc),
        updated_at=_NOW,
    )
    alice, bob = uuid.uuid4(), uuid.uuid4()
    await _insert_user(engine, alice, "alice")
    await _insert_user(engine, bob, "bob")
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(busy)
        await uow.communities.add(empty)
        for uid in (alice, bob):
            await uow.memberships.add(
                Membership(
                    id=MembershipId.new(),
                    user_id=UserId(uid),
                    community_id=busy.id,
                    created_at=_NOW,
                )
            )
        await uow.commit()
    await _insert_server(engine, uuid.uuid4(), busy.id)

    async with SqlAlchemyUnitOfWork(factory) as uow:
        total = await uow.communities.count_all()
        page = await uow.communities.list_summaries_page(limit=50, offset=0)

    assert total == 2
    # Newest-first: busy (Jun 2) before empty (Jun 1).
    assert [s.name.value for s in page] == ["busy", "empty"]
    assert page[0].member_count == 2
    assert page[0].server_count == 1
    # A community with no members / servers reports zeros, not a missing row.
    assert page[1].member_count == 0
    assert page[1].server_count == 0


async def test_has_servers_reports_only_the_communitys_servers(
    engine: AsyncEngine,
) -> None:
    factory = create_session_factory(engine)
    busy, empty = _community("busy"), _community("empty")
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.communities.add(busy)
        await uow.communities.add(empty)
        await uow.commit()
    await _insert_server(engine, uuid.uuid4(), busy.id)

    async with SqlAlchemyUnitOfWork(factory) as uow:
        assert await uow.communities.has_servers(busy.id) is True
        assert await uow.communities.has_servers(empty.id) is False


async def test_list_summaries_page_paginates(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    async with SqlAlchemyUnitOfWork(factory) as uow:
        for i in range(5):
            await uow.communities.add(
                Community(
                    id=CommunityId.new(),
                    name=CommunityName(f"c{i}"),
                    created_at=dt.datetime(2026, 1, 1 + i, tzinfo=dt.timezone.utc),
                    updated_at=_NOW,
                )
            )
        await uow.commit()

    async with SqlAlchemyUnitOfWork(factory) as uow:
        first = await uow.communities.list_summaries_page(limit=2, offset=0)
        third = await uow.communities.list_summaries_page(limit=2, offset=4)

    assert [s.name.value for s in first] == ["c4", "c3"]
    assert [s.name.value for s in third] == ["c0"]
