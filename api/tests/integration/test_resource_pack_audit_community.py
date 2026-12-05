"""Resource-pack assign and unassign show in the community audit (issue #4537).

Drives the real assign and unassign routes with their use cases faked (the
route builds the audit event), then reads the trail through the real
``GET /communities/{cid}/audit``. The real recorder writes to PostgreSQL and the
real query reads it back, so an event recorded without the path community is
missing from the answer.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest
from fastapi.testclient import TestClient

from mc_server_dashboard_api.app import create_app
from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.community.domain.permission_checker import (
    MembershipVisibility,
    PermissionChecker,
)
from mc_server_dashboard_api.dependencies import (
    get_assign_resource_pack,
    get_current_user,
    get_membership_visibility,
    get_permission_checker,
    get_unassign_resource_pack,
)
from tests.identity.fakes import make_user
from tests.integration.migrate import downgrade_base, upgrade_head
from tests.servers.test_resource_pack_endpoints import (
    _ASSIGN_PATH,
    _COMMUNITY_ID,
    _PACK_ID,
    _assignment_result,
    _FakeUseCase,
)

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)


@pytest.fixture
async def _database(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Point the app at the real test DB and bring the schema to head."""

    assert _DB_URL is not None
    monkeypatch.setenv("MCD_API_DATABASE__URL", _DB_URL)
    await downgrade_base(_DB_URL)
    await upgrade_head(_DB_URL)
    try:
        yield
    finally:
        await downgrade_base(_DB_URL)


class _AlwaysMember(MembershipVisibility):
    async def is_member(self, *, user_id: object, community_id: object) -> bool:
        return True


class _AlwaysAllow(PermissionChecker):
    async def can(self, *, user: object, operation: object, resource: object) -> bool:
        return True


async def test_assign_and_unassign_show_in_the_community_audit(
    _database: None,
) -> None:
    app = create_app()
    user = make_user()
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_membership_visibility] = _AlwaysMember
    app.dependency_overrides[get_permission_checker] = _AlwaysAllow
    app.dependency_overrides[get_assign_resource_pack] = lambda: _FakeUseCase(
        result=_assignment_result()
    )
    app.dependency_overrides[get_unassign_resource_pack] = lambda: _FakeUseCase()

    with TestClient(app) as client:
        assigned = client.post(
            _ASSIGN_PATH, json={"resource_pack_id": str(_PACK_ID.value)}
        )
        assert assigned.status_code == 200, assigned.text
        unassigned = client.delete(_ASSIGN_PATH)
        assert unassigned.status_code == 204, unassigned.text
        audit = client.get(f"/api/communities/{_COMMUNITY_ID}/audit")
        assert audit.status_code == 200, audit.text

    assert sorted(
        (record["operation"], record["community_id"])
        for record in audit.json()["records"]
    ) == [
        (ops.RESOURCE_PACK_ASSIGN, str(_COMMUNITY_ID)),
        (ops.RESOURCE_PACK_UNASSIGN, str(_COMMUNITY_ID)),
    ]
