"""The bundled deployment counts the client behind the tunnel (issue #4533).

Behind the Cloudflare Tunnel every request reaches the API from the cloudflared
container. With the API's own ``auth.proxy`` defaults (trust off) the per-IP
login lockout and registration cap counted that one peer, so they applied to
the whole site. ``compose.yaml`` therefore pins cloudflared at a fixed address
on a network it shares with the api alone, and gives the api a default that
trusts ``X-Forwarded-For`` from that address and from nothing else
(CONFIGURATION.md Section 7.3, SECURITY.md Section 4).

Static text parsing, like the other ``compose.yaml`` guards in this suite
(``test_compose_image_names``): the api has no YAML dependency, and
``docker compose config`` would need the docker CLI.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from mc_server_dashboard_api.config import load_settings
from mc_server_dashboard_api.dependencies import get_client_ip

_COMPOSE_FILE = Path(__file__).resolve().parents[2] / "compose.yaml"
_TRUST = "MCD_API_AUTH__PROXY__TRUST_FORWARDED_HEADERS"
_PROXIES = "MCD_API_AUTH__PROXY__TRUSTED_PROXIES"
# A client that sent its own X-Forwarded-For: Cloudflare appends the address
# that connected to it on the right.
_FORWARDED_FOR = "198.51.100.9, 203.0.113.7"
# What a connection through the published host port arrives from.
_BRIDGE_GATEWAY = "172.18.0.1"


def _top_level_block(key: str) -> dict[str, str]:
    """Each entry under the top-level ``key`` of ``compose.yaml``, by name."""

    lines = _COMPOSE_FILE.read_text().splitlines(keepends=True)
    start = lines.index(f"{key}:\n") + 1
    end = next(
        (
            i
            for i in range(start, len(lines))
            if lines[i].strip() and not lines[i].startswith(" ")
        ),
        len(lines),
    )
    blocks: dict[str, list[str]] = {}
    body: list[str] = []
    for line in lines[start:end]:
        header = re.fullmatch(r"  ([\w.-]+):\n", line)
        if header:
            body = blocks.setdefault(header.group(1), [])
        else:
            body.append(line)
    return {name: "".join(body) for name, body in blocks.items()}


def _cloudflared_address() -> str:
    """cloudflared's ``ipv4_address`` on the tunnel network, its only network."""

    match = re.search(
        r"^    networks:\n      tunnel:\n        ipv4_address: (\S+)\n(?!      )",
        _top_level_block("services")["cloudflared"],
        re.MULTILINE,
    )
    assert match, "cloudflared is not pinned on the tunnel network alone"
    return match.group(1)


def _api_default(name: str) -> str:
    """The ``${name:-default}`` default the api service gives ``name``."""

    match = re.search(
        rf"^      {name}: [\"']\$\{{{name}:-(.*)\}}[\"']$",
        _top_level_block("services")["api"],
        re.MULTILINE,
    )
    assert match, f"the api service gives {name} no default"
    return match.group(1)


def _rendered(value: str) -> str:
    """``value`` as compose renders it when ``.env`` sets nothing."""

    return re.sub(r"\$\{\w+:-([^}]*)\}", r"\1", value)


def test_compose_trusts_exactly_cloudflareds_fixed_address() -> None:
    address = _cloudflared_address()
    prefix = address.removesuffix(".2")
    assert prefix != address
    assert _api_default(_TRUST) == "true"
    assert _api_default(_PROXIES) == f'["{address}"]'
    tunnel = _top_level_block("networks")["tunnel"]
    assert "    name: ${COMPOSE_PROJECT_NAME:-mcsd}-tunnel\n" in tunnel
    assert f"        - subnet: {prefix}.0/29\n" in tunnel
    assert f"          gateway: {prefix}.1\n" in tunnel
    # Docker hands out .4 to .6 only, so nothing else can take .2 first.
    assert f"          ip_range: {prefix}.4/30\n" in tunnel
    members = sorted(
        name
        for name, block in _top_level_block("services").items()
        if re.search(r"^      tunnel:", block, re.MULTILINE)
    )
    assert members == ["api", "cloudflared"]


@pytest.mark.parametrize(
    ("from_cloudflared", "counted"),
    [
        pytest.param(True, "203.0.113.7", id="from-cloudflared"),
        pytest.param(False, _BRIDGE_GATEWAY, id="from-any-other-peer"),
    ],
)
def test_forwarded_client_ip_is_counted_only_from_cloudflared(
    monkeypatch: pytest.MonkeyPatch, from_cloudflared: bool, counted: str
) -> None:
    # Through the environment, as the container gets it: the JSON-array form
    # of the trusted list is where a mistake would stop the API.
    monkeypatch.setenv(_TRUST, _rendered(_api_default(_TRUST)))
    monkeypatch.setenv(_PROXIES, _rendered(_api_default(_PROXIES)))
    settings = load_settings(None)
    peer = _rendered(_cloudflared_address()) if from_cloudflared else _BRIDGE_GATEWAY
    request = Request(
        {
            "type": "http",
            "app": SimpleNamespace(state=SimpleNamespace(settings=settings)),
            "client": (peer, 40000),
            "headers": [(b"x-forwarded-for", _FORWARDED_FOR.encode())],
        }
    )
    assert get_client_ip(request) == counted
