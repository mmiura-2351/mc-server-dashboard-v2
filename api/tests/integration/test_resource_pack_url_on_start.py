"""A start sends the resource-pack URL the current public base URL makes.

Drives the real app on a real database: a pack is assigned while the API runs
with one ``server.public_base_url``, and the server is started by a second app
with another, as after an operator changes the setting and restarts the API.
The Worker is the in-memory control plane, which keeps the seed the start
carries, and the JAR ensure is faked. Everything else is the app's own wiring.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import io
import os
import uuid
import zipfile

import pytest
from fastapi.testclient import TestClient

from mc_server_dashboard_api.app import create_app
from mc_server_dashboard_api.dependencies import (
    get_current_user,
    get_ensure_jar,
    get_resource_pack_store,
    get_servers_control_plane,
    get_version_catalog,
)
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.servers.domain.server_properties import read_values
from mc_server_dashboard_api.servers.domain.value_objects import WorkerId
from mc_server_dashboard_api.versions.application.ensure_jar import EnsuredJar
from tests.client_utils import enter_client
from tests.integration.test_request_bounds import (  # noqa: F401
    _admin,
    _OneVersionCatalog,
)
from tests.servers.fakes import FakeControlPlane, FakeResourcePackStore

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)


async def _ensured_jar(**_: object) -> EnsuredJar:
    return EnsuredJar(key="0" * 64, source_fingerprint=None)


def _api(
    admin: User,
    packs: FakeResourcePackStore,
    control_plane: FakeControlPlane,
    public_base_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> TestClient:
    """One API process, run with ``public_base_url``."""

    monkeypatch.setenv("MCD_API_SERVER__PUBLIC_BASE_URL", public_base_url)
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: admin
    app.dependency_overrides[get_version_catalog] = _OneVersionCatalog
    app.dependency_overrides[get_resource_pack_store] = lambda: packs
    app.dependency_overrides[get_servers_control_plane] = lambda: control_plane
    app.dependency_overrides[get_ensure_jar] = lambda: _ensured_jar
    return enter_client(TestClient(app, raise_server_exceptions=False))


def _pack() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("pack.mcmeta", '{"pack":{"pack_format":34,"description":"x"}}')
    return buf.getvalue()


def test_the_next_start_sends_the_url_the_card_shows(
    _admin: User,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packs = FakeResourcePackStore()
    control_plane = FakeControlPlane(place_to=WorkerId(uuid.uuid4()))

    before = _api(_admin, packs, control_plane, "http://api:8000", monkeypatch)
    response = before.post(
        "/api/communities", json={"name": "c", "owner_user_id": str(_admin.id.value)}
    )
    community = f"/api/communities/{response.json()['id']}"
    response = before.post(
        f"{community}/servers",
        json={
            "name": "s",
            "mc_edition": "java",
            "mc_version": "1.21.1",
            "server_type": "paper",
            "config": {},
        },
    )
    assert response.status_code == 201, response.text
    server = f"{community}/servers/{response.json()['id']}"
    response = before.post(
        "/api/resource-packs",
        data={"display_name": "p"},
        files={"file": ("p.zip", _pack(), "application/zip")},
    )
    assert response.status_code == 201, response.text
    response = before.post(
        f"{server}/resource-pack", json={"resource_pack_id": response.json()["id"]}
    )
    assert response.status_code == 200, response.text
    before.close()

    after = _api(_admin, packs, control_plane, "https://mc.example.com", monkeypatch)
    card = after.get(f"{server}/resource-pack").json()["resource_pack"]["download_url"]
    response = after.post(f"{server}/start", params={"accept_eula": "true"})
    assert response.status_code == 200, response.text

    seed = read_values(control_plane.start_server_properties_seed, utf8=True)
    assert seed["resource-pack"] == card
