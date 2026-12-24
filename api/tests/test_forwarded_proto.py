"""The request scheme follows a trusted proxy's ``X-Forwarded-Proto``.

``serve.py`` turns off uvicorn's own reading of the proxy headers, so ``auth.proxy.*``
decides alone which peer may name the client, and the scheme is one of the things it
names (SECURITY.md Section 4).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from mc_server_dashboard_api.app import create_app


@pytest.mark.parametrize(
    ("trust", "location"),
    [
        ("true", "https://testserver/api/healthz"),
        ("false", "http://testserver/api/healthz"),
    ],
)
def test_a_redirect_takes_the_scheme_a_trusted_proxy_forwards(
    monkeypatch: pytest.MonkeyPatch, trust: str, location: str
) -> None:
    monkeypatch.setenv("MCD_API_AUTH__PROXY__TRUST_FORWARDED_HEADERS", trust)
    monkeypatch.setenv("MCD_API_AUTH__PROXY__TRUSTED_PROXIES", '["127.0.0.1"]')

    with TestClient(create_app(), client=("127.0.0.1", 50000)) as client:
        resp = client.get(
            "/api/healthz/",
            headers={"X-Forwarded-Proto": "https"},
            follow_redirects=False,
        )

    assert resp.status_code == 307
    assert resp.headers["location"] == location
