"""The servers-backed ``ServerRouteResolver`` against PostgreSQL."""

from __future__ import annotations

import dataclasses
import datetime as dt
import os
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from mc_server_dashboard_api.community.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as CommunityUnitOfWork,
)
from mc_server_dashboard_api.community.domain.entities import Community
from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityId as CommunityCommunityId,
)
from mc_server_dashboard_api.community.domain.value_objects import CommunityName
from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.servers.adapters.server_route_resolver import (
    ServersServerRouteResolver,
)
from mc_server_dashboard_api.servers.adapters.unit_of_work import SqlAlchemyUnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId
from tests.contracts.server_repositories import server

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")
_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.UTC)

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)


async def test_route_carries_the_motd_override(engine: AsyncEngine) -> None:
    # The relay shows this MOTD for the stopped server (RELAY.md Section 7).
    community_id = CommunityId(uuid.uuid4())
    async with CommunityUnitOfWork(create_session_factory(engine)) as uow:
        await uow.communities.add(
            Community(
                id=CommunityCommunityId(community_id.value),
                name=CommunityName("motd"),
                created_at=_NOW,
                updated_at=_NOW,
            )
        )
        await uow.commit()
    with_motd = dataclasses.replace(
        server(community_id, name="with-motd"),
        config={"motd": "§aSakura SMP\n§7survival", "memory_limit_mb": 2048},
    )
    without_motd = dataclasses.replace(
        server(community_id, name="without-motd"),
        config={"memory_limit_mb": 2048},
        game_port=25566,
        bedrock_port=19133,
    )
    async with SqlAlchemyUnitOfWork(
        create_session_factory(engine), InProcessRealTimeEvents()
    ) as uow:
        await uow.servers.add(with_motd)
        await uow.servers.add(without_motd)
        await uow.commit()

    resolver = ServersServerRouteResolver(create_session_factory(engine))
    route = await resolver.resolve_slug(with_motd.slug)
    assert route is not None
    assert route.motd == "§aSakura SMP\n§7survival"
    route = await resolver.resolve_slug(without_motd.slug)
    assert route is not None
    assert route.motd == ""
