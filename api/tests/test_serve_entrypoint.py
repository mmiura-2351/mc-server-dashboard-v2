"""The server entry point binds from configuration (issue #2585).

``api/Dockerfile`` used to run ``uvicorn ... --host 0.0.0.0 --port 8000``, which
made ``server.host`` and ``server.http_port`` — declared, typed and documented
settings (CONFIGURATION.md Section 5.1) — dead config in the container image, the
only way this project is deployed. Setting ``MCD_API_SERVER__HTTP_PORT`` produced
no error, no warning and no effect.

These pin the three halves of the fixed shape: the entry point takes the bind
from the settings, the image's ``CMD`` carries no bind arguments of its own, and
``compose.yaml`` derives everything container-side from the same key instead of
restating ``8000``.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from fastapi import Depends, FastAPI

from mc_server_dashboard_api import serve
from mc_server_dashboard_api.dependencies import get_client_ip

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DOCKERFILE = _REPO_ROOT / "api" / "Dockerfile"
_COMPOSE_FILE = _REPO_ROOT / "compose.yaml"


def _capture_uvicorn_run(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Run ``serve.main()`` with ``uvicorn.run`` stubbed, returning its call."""

    captured: dict[str, Any] = {}

    def fake_run(app: Any, **kwargs: Any) -> None:
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setattr(uvicorn, "run", fake_run)
    serve.main()
    return captured


def test_main_binds_the_configured_host_and_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCD_API_SERVER__HOST", "127.0.0.1")
    monkeypatch.setenv("MCD_API_SERVER__HTTP_PORT", "18585")

    captured = _capture_uvicorn_run(monkeypatch)

    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 18585


def test_main_hands_uvicorn_a_working_app_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bind values and the app must come from ONE settings load.

    ``serve.main`` closes over the settings it took the bind from, so uvicorn
    builds the app from exactly those values. It is passed as a *factory* on
    purpose: uvicorn configures logging in ``Config.__init__`` and calls the
    factory later (``Config.load``), so ``create_app``'s own
    ``configure_logging`` still lands last — the ordering the ``uvicorn`` CLI
    form gave. Building the app here and passing the instance would invert it.
    """

    captured = _capture_uvicorn_run(monkeypatch)

    assert captured["factory"] is True
    assert isinstance(captured["app"](), FastAPI)


def test_main_defaults_to_the_image_bind(monkeypatch: pytest.MonkeyPatch) -> None:
    """With nothing set the entry binds ``0.0.0.0:8000``.

    This is what keeps the compose publish working out of the box: the published
    port below targets the container-side port, and a default of loopback would
    leave it unreachable from the host.
    """

    monkeypatch.delenv("MCD_API_SERVER__HOST", raising=False)
    monkeypatch.delenv("MCD_API_SERVER__HTTP_PORT", raising=False)

    captured = _capture_uvicorn_run(monkeypatch)

    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 8000


def test_a_loopback_peer_cannot_name_its_client_ip_in_x_forwarded_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``auth.proxy.*`` is the only list of trusted proxies (issue #4767).

    uvicorn keeps a trust list of its own: unless told otherwise, it replaces
    the peer address with the ``X-Forwarded-For`` hop when the peer is
    ``127.0.0.1`` or ``::1``, before the app sees the request. Under the default
    ``auth.proxy`` the per-IP login throttle then counted whatever address a
    loopback caller wrote in the header (SECURITY.md Section 4). Served by a
    real uvicorn with the options ``serve.main`` passes.
    """

    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    captured = _capture_uvicorn_run(monkeypatch)
    options = {k: v for k, v in captured.items() if k not in ("app", "host", "port")}
    resolved: list[str | None] = []

    def factory() -> FastAPI:
        app: FastAPI = captured["app"]()

        def probe(client_ip: str | None = Depends(get_client_ip)) -> None:
            resolved.append(client_ip)

        app.add_api_route("/probe", probe)
        return app

    sock = socket.create_server(("127.0.0.1", 0))
    # log_config=None: uvicorn's own dictConfig would outlive this test.
    server = uvicorn.Server(uvicorn.Config(factory, **options, log_config=None))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not server.started:
            assert thread.is_alive(), "the API server did not start"
            assert time.monotonic() < deadline, "the API server did not start"
            time.sleep(0.01)
        httpx2.get(
            f"http://127.0.0.1:{sock.getsockname()[1]}/probe",
            headers={"X-Forwarded-For": "203.0.113.1"},
            timeout=10.0,
        )
    finally:
        server.should_exit = True
        thread.join(timeout=30)
        sock.close()
    assert not thread.is_alive(), "the API server did not stop"

    assert resolved == ["127.0.0.1"]


def test_a_settings_error_at_startup_prints_no_part_of_a_secret() -> None:
    """A section-level check names the key and the rule, not the input (#4763).

    pydantic prints a failed section check with ``input_value=`` set to the whole
    section, cut to its first 25 and last 24 characters, so the tail of a
    database password at the end of ``database`` reached the container log. The
    entry point runs as its own process, as the image runs it, with the URL set
    last: the order of the variables is the order of the section.
    """

    password = "Zx9QvLmT4rWb7KpN"
    env = {
        "PATH": os.environ["PATH"],
        "MCD_API_DATABASE__POOL_SIZE": "1",
        "MCD_API_DATABASE__MAX_OVERFLOW": "0",
        "MCD_API_DATABASE__URL": f"postgresql+asyncpg://mcsd:{password}@db:5432/mcsd",
    }

    result = subprocess.run(
        [sys.executable, "-m", "mc_server_dashboard_api.serve"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "database.pool_size + database.max_overflow must be >= 2" in output
    assert "input_value" not in output
    assert not [
        password[i : i + 4]
        for i in range(len(password) - 3)
        if password[i : i + 4] in output
    ], output


def test_image_entry_command_carries_no_bind_arguments() -> None:
    """The image's ``CMD`` must not restate the bind (the #2585 defect itself)."""

    cmd = next(
        line for line in _DOCKERFILE.read_text().splitlines() if line.startswith("CMD ")
    )

    assert "--host" not in cmd
    assert "--port" not in cmd
    assert "mc_server_dashboard_api.serve" in cmd


def _compose_api_service() -> str:
    """The ``api`` service block of the shipped ``compose.yaml``.

    Scoped to that service so a same-named key under another service can never
    be picked up by a whole-file search (the reason given in issue #2596).
    """

    lines = _COMPOSE_FILE.read_text().splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if line.startswith("  api:"))
    end = next(
        (
            i
            for i in range(start + 1, len(lines))
            if lines[i].strip() and not lines[i].startswith("   ")
        ),
        len(lines),
    )
    return "".join(lines[start:end])


def test_compose_forwards_the_server_bind_settings() -> None:
    """Both keys reach the container, defaulted to the image bind.

    Unforwarded is the same failure as hardcoded: the operator sets the
    documented variable in ``.env`` and nothing happens. Mirrors the metrics
    listener's own forwarding (issue #2565).
    """

    api = _compose_api_service()

    assert 'MCD_API_SERVER__HOST: "${MCD_API_SERVER__HOST:-0.0.0.0}"' in api
    assert 'MCD_API_SERVER__HTTP_PORT: "${MCD_API_SERVER__HTTP_PORT:-8000}"' in api


def test_compose_derives_the_container_side_port_from_the_setting() -> None:
    """Nothing container-side may restate ``8000`` independently.

    The publish target, the healthcheck probe and the two internal base URLs all
    address the port the app binds; a literal in any of them turns a changed
    ``MCD_API_SERVER__HTTP_PORT`` into an unreachable, unhealthy or
    unreachable-to-the-worker API.
    """

    api = _compose_api_service()
    container_port = "${MCD_API_SERVER__HTTP_PORT:-8000}"

    publish = (
        f'"${{API_HTTP_BIND_IP:-127.0.0.1}}:${{API_HTTP_PORT:-8000}}:{container_port}"'
    )
    assert publish in api
    assert f"http://localhost:{container_port}/api/healthz" in api
    assert (
        f"MCD_API_SERVER__PUBLIC_BASE_URL: "
        f"${{MCD_API_SERVER__PUBLIC_BASE_URL:-http://api:{container_port}}}" in api
    )
    assert (
        f"MCD_API_SERVER__DATA_PLANE_BASE_URL: "
        f"${{MCD_API_SERVER__DATA_PLANE_BASE_URL:-http://api:{container_port}}}" in api
    )
