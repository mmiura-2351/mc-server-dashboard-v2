"""Endpoint test for GET /api/version, the version the API image was built from.

Exercised in-process via FastAPI's TestClient with the current user faked. The
version comes from the environment variable the image's Dockerfile sets from its
``VERSION`` build arg.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mc_server_dashboard_api.dependencies import get_current_user
from tests.client_utils import enter_client
from tests.identity.fakes import make_user


def test_version_answers_a_platform_admin_and_refuses_anyone_else(
    shared_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCSD_VERSION", "v9.9.9")
    client = enter_client(TestClient(shared_app))

    shared_app.dependency_overrides[get_current_user] = lambda: make_user(
        is_platform_admin=True
    )
    resp = client.get("/api/version")
    assert resp.status_code == 200
    assert resp.json() == {"version": "v9.9.9"}

    shared_app.dependency_overrides[get_current_user] = lambda: make_user()
    resp = client.get("/api/version")
    assert resp.status_code == 403
    assert resp.json()["reason"] == "forbidden"
