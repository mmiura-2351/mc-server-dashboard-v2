"""A request string Postgres cannot store is refused 422 (issue #4520).

Drives the real app against PostgreSQL, which refuses a NUL in a text column:
without the request rule, both requests below reach a query and answer 500.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator

import pytest
from fastapi.testclient import TestClient

from mc_server_dashboard_api.app import create_app
from mc_server_dashboard_api.dependencies import get_current_user
from tests.identity.fakes import make_user
from tests.integration.migrate import downgrade_base, upgrade_head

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


@pytest.mark.usefixtures("_database")
def test_an_anonymous_login_with_a_nul_in_the_username_is_422() -> None:
    with TestClient(create_app()) as client:
        response = client.post(
            "/api/auth/login",
            content=json.dumps({"username": "a\x00b", "password": "x"}),
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == 422, response.text
    body = response.json()
    assert body["reason"] == "validation_error"
    assert [error["loc"] for error in body["errors"]] == [["body", "username"]]


@pytest.mark.usefixtures("_database")
def test_a_nul_in_the_audit_operation_query_is_422() -> None:
    app = create_app()
    admin = make_user(is_platform_admin=True)
    app.dependency_overrides[get_current_user] = lambda: admin
    with TestClient(app) as client:
        response = client.get("/api/audit", params={"operation": "a\x00b"})

    assert response.status_code == 422, response.text
    body = response.json()
    assert body["reason"] == "validation_error"
    assert [error["loc"] for error in body["errors"]] == [["query", "operation"]]
