"""A request value past what the API can hold is refused 422.

Drives the real app against PostgreSQL. Without the bounds on numbers and instants, the
requests below that carry one past them would answer 500: an ``offset`` past
PostgreSQL's ``bigint``, an audit instant with no UTC equivalent, a non-finite number in
a server's config, an interval past the ``integer`` column or ``timedelta``, and a cron
number past the 4300 digits ``int()`` reads would each reach a query or a computation
that cannot take it. A name longer than 100 characters is refused as a server name is; a
few thousand would overflow the name's unique index.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine

from mc_server_dashboard_api.app import create_app
from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.dependencies import get_current_user, get_version_catalog
from mc_server_dashboard_api.identity.adapters.unit_of_work import SqlAlchemyUnitOfWork
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.versions.domain.catalog import VersionCatalog
from mc_server_dashboard_api.versions.domain.value_objects import (
    JarSource,
    ServerType,
    VersionRef,
)
from tests.client_utils import enter_client
from tests.identity.fakes import make_user
from tests.integration.migrate import downgrade_base, upgrade_head

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

# One past each bound.
_PAST_BIGINT = 2**63
_PAST_INT32 = 2**31
_NAME_101 = "n" * 101
_CRON_5000_DIGITS = f"{'9' * 5000} * * * *"


class _OneVersionCatalog(VersionCatalog):
    """A catalog that offers every type at ``1.21.1`` and resolves nothing."""

    async def list_versions(self, server_type: ServerType) -> list[VersionRef]:
        return [VersionRef(server_type=server_type, version="1.21.1")]

    async def resolve(self, server_type: ServerType, version: str) -> JarSource:
        raise NotImplementedError


@dataclass(frozen=True)
class _Seeded:
    """A platform admin's client, and the paths of what it created."""

    client: TestClient
    admin: User
    community: str
    server: str
    role: str
    group: str
    schedule: str

    def path(self, template: str) -> str:
        return template.format(
            c=self.community,
            s=self.server,
            r=self.role,
            g=self.group,
            sch=self.schedule,
        )


@pytest.fixture
async def _admin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[User]:
    """The real test DB at head, holding one platform admin."""

    assert _DB_URL is not None
    monkeypatch.setenv("MCD_API_DATABASE__URL", _DB_URL)
    monkeypatch.setenv("MCD_API_STORAGE__BACKEND", "fs")
    monkeypatch.setenv("MCD_API_STORAGE__FS__ROOT", str(tmp_path / "store"))
    await downgrade_base(_DB_URL)
    await upgrade_head(_DB_URL)
    admin = make_user(is_platform_admin=True)
    engine = create_async_engine(_DB_URL)
    try:
        async with SqlAlchemyUnitOfWork(create_session_factory(engine)) as uow:
            await uow.users.add(admin)
            await uow.commit()
    finally:
        await engine.dispose()
    try:
        yield admin
    finally:
        await downgrade_base(_DB_URL)


@pytest.fixture
def seeded(_admin: User) -> _Seeded:
    """A community the admin owns, with a server, a role, a group and a schedule."""

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: _admin
    app.dependency_overrides[get_version_catalog] = _OneVersionCatalog
    client = enter_client(TestClient(app, raise_server_exceptions=False))

    def created(path: str, body: dict[str, Any]) -> str:
        response = client.post(path, json=body)
        assert response.status_code == 201, response.text
        return f"{path}/{response.json()['id']}"

    community = created(
        "/api/communities", {"name": "c", "owner_user_id": str(_admin.id.value)}
    )
    server = created(
        f"{community}/servers",
        {
            "name": "s",
            "mc_edition": "java",
            "mc_version": "1.21.1",
            "server_type": "paper",
            "config": {},
        },
    )
    return _Seeded(
        client=client,
        admin=_admin,
        community=community,
        server=server,
        role=created(f"{community}/roles", {"name": "r", "permissions": []}),
        group=created(f"{community}/groups", {"name": "g", "kind": "op"}),
        schedule=created(
            f"{server}/schedules",
            {"name": "sc", "action": "backup", "interval_seconds": 3600},
        ),
    )


@pytest.mark.parametrize(
    "path",
    [
        "/api/audit",
        "{c}/audit",
        "/api/admin/users",
        "/api/admin/communities",
        "{s}/sessions",
    ],
)
def test_an_offset_past_a_bigint_is_422(seeded: _Seeded, path: str) -> None:
    response = seeded.client.get(seeded.path(path), params={"offset": _PAST_BIGINT})

    assert response.status_code == 422, response.text
    body = response.json()
    assert body["reason"] == "validation_error"
    assert [error["loc"] for error in body["errors"]] == [["query", "offset"]]


@pytest.mark.parametrize(
    ("path", "param", "value"),
    [
        ("/api/audit", "since", "0001-01-01T00:00:00+14:00"),
        ("/api/audit", "until", "9999-12-31T23:59:59-14:00"),
        ("{c}/audit", "since", "0001-01-01T00:00:00+14:00"),
        ("{c}/audit", "until", "9999-12-31T23:59:59-14:00"),
        # No offset: the driver reads it as local time, which Python cannot
        # resolve on the first or the last day of its range.
        ("/api/audit", "since", "0001-01-01T12:00:00"),
        ("/api/audit", "until", "9999-12-31T23:59:59"),
        ("{c}/audit", "since", "0001-01-01T12:00:00"),
        ("{c}/audit", "until", "9999-12-31T23:59:59"),
    ],
)
def test_an_audit_instant_with_no_utc_equivalent_is_422(
    seeded: _Seeded, path: str, param: str, value: str
) -> None:
    response = seeded.client.get(seeded.path(path), params={param: value})

    assert response.status_code == 422, response.text
    body = response.json()
    assert body["reason"] == "validation_error"
    assert [error["loc"] for error in body["errors"]] == [["query", param]]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        (
            "POST",
            "{c}/servers",
            '{"name": "n", "mc_edition": "java", "mc_version": "1.21.1",'
            ' "server_type": "paper", "config": {"motd": NaN}}',
        ),
        (
            "POST",
            "{c}/servers",
            '{"name": "n", "mc_edition": "java", "mc_version": "1.21.1",'
            ' "server_type": "paper", "config": {"motd": -Infinity}}',
        ),
        ("PATCH", "{s}", '{"config": {"motd": [1e999]}}'),
    ],
)
def test_a_non_finite_config_number_is_422(
    seeded: _Seeded, method: str, path: str, body: str
) -> None:
    response = seeded.client.request(
        method,
        seeded.path(path),
        content=body,
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422, response.text
    assert response.json()["reason"] == "config_invalid_shape"


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        (
            "POST",
            "{s}/schedules",
            {"name": "n", "action": "backup", "interval_seconds": _PAST_INT32},
        ),
        ("PATCH", "{sch}", {"interval_seconds": _PAST_INT32}),
        # Preview stores nothing: its five steps overflow ``timedelta`` instead.
        ("POST", "{s}/schedules/preview", {"interval_seconds": 300_000_000_000}),
    ],
)
def test_an_interval_past_an_integer_column_is_422(
    seeded: _Seeded, method: str, path: str, body: dict[str, Any]
) -> None:
    response = seeded.client.request(method, seeded.path(path), json=body)

    assert response.status_code == 422, response.text
    body = response.json()
    assert body["reason"] == "validation_error"
    assert [error["loc"] for error in body["errors"]] == [["body", "interval_seconds"]]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        (
            "POST",
            "{s}/schedules",
            {"name": "n", "action": "backup", "cron": _CRON_5000_DIGITS},
        ),
        ("PATCH", "{sch}", {"cron": _CRON_5000_DIGITS}),
        ("POST", "{s}/schedules/preview", {"cron": _CRON_5000_DIGITS}),
    ],
)
def test_a_cron_number_of_5000_digits_is_422(
    seeded: _Seeded, method: str, path: str, body: dict[str, Any]
) -> None:
    response = seeded.client.request(method, seeded.path(path), json=body)

    # Past the cron's length bound too, which refuses it first.
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["reason"] == "validation_error"
    assert [error["loc"] for error in body["errors"]] == [["body", "cron"]]


@pytest.mark.parametrize(
    ("method", "path", "body", "reason"),
    [
        ("POST", "/api/communities", {"name": _NAME_101}, "invalid_name"),
        ("PATCH", "{c}", {"name": _NAME_101}, "invalid_name"),
        (
            "POST",
            "{c}/roles",
            {"name": _NAME_101, "permissions": []},
            "invalid_name",
        ),
        ("PATCH", "{r}", {"name": _NAME_101}, "invalid_name"),
        (
            "POST",
            "{c}/groups",
            {"name": _NAME_101, "kind": "op"},
            "invalid_group_name",
        ),
        ("PATCH", "{g}", {"name": _NAME_101}, "invalid_group_name"),
        (
            "POST",
            "{s}/schedules",
            {"name": _NAME_101, "action": "backup", "interval_seconds": 3600},
            "invalid_schedule_name",
        ),
        ("PATCH", "{sch}", {"name": _NAME_101}, "invalid_schedule_name"),
    ],
)
def test_a_name_over_100_characters_is_422(
    seeded: _Seeded, method: str, path: str, body: dict[str, Any], reason: str
) -> None:
    if path == "/api/communities":
        body = {**body, "owner_user_id": str(seeded.admin.id.value)}

    response = seeded.client.request(method, seeded.path(path), json=body)

    assert response.status_code == 422, response.text
    assert response.json()["reason"] == reason
