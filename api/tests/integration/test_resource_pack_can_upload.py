"""The pack list's ``can_upload`` is the rule the upload enforces.

Drives the real ``GET /resource-packs`` and ``POST /resource-packs`` over real
memberships and roles in PostgreSQL, so the flag is read from the same rows the
upload's gate reads.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncEngine

from mc_server_dashboard_api.app import create_app
from mc_server_dashboard_api.community.adapters.unit_of_work import SqlAlchemyUnitOfWork
from mc_server_dashboard_api.community.domain.value_objects import Permission
from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.dependencies import get_current_user
from mc_server_dashboard_api.identity.domain.entities import User
from tests.identity.fakes import make_user
from tests.integration.test_permission_checker import (
    _community,
    _insert_user,
    _membership,
    _role,
)

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)


async def _seed(engine: AsyncEngine, *, member: User, updater: User) -> None:
    """``member`` holds a role without ``server:update``; ``updater`` holds that
    role in one community and one with ``server:update`` in another."""

    for user in (member, updater):
        await _insert_user(engine, user.id.value, user.username.value)
    factory = create_session_factory(engine)
    first, second = _community("first"), _community("second")
    reader = _role(first.id, {Permission("server:read")}, "Reader")
    editor = _role(second.id, {Permission("server:update")}, "Editor")
    memberships = [
        (_membership(member.id.value, first.id), reader),
        (_membership(updater.id.value, first.id), reader),
        (_membership(updater.id.value, second.id), editor),
    ]
    async with SqlAlchemyUnitOfWork(factory) as uow:
        for community in (first, second):
            await uow.communities.add(community)
        for role in (reader, editor):
            await uow.roles.add(role)
        for membership, _ in memberships:
            await uow.memberships.add(membership)
        await uow.commit()
    async with SqlAlchemyUnitOfWork(factory) as uow:
        for membership, role in memberships:
            await uow.memberships.assign_role(membership.id, role.id)
        await uow.commit()


async def test_can_upload_is_what_the_upload_gate_decides(
    engine: AsyncEngine,
    migrated_database: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", migrated_database)
    member = make_user(username="member", email="member@example.com")
    updater = make_user(username="updater", email="updater@example.com")
    admin = make_user(
        username="admin", email="admin@example.com", is_platform_admin=True
    )
    await _seed(engine, member=member, updater=updater)

    app = create_app()
    with TestClient(app) as client:

        def listed_as(user: User) -> object:
            app.dependency_overrides[get_current_user] = lambda: user
            response = client.get("/api/resource-packs")
            assert response.status_code == 200, response.text
            return response.json()["can_upload"]

        assert listed_as(member) is False
        refused = client.post(
            "/api/resource-packs",
            data={"display_name": "p"},
            files={"file": ("p.zip", b"PK", "application/zip")},
        )
        assert refused.status_code == 403, refused.text
        assert listed_as(updater) is True
        assert listed_as(admin) is True
