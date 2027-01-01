"""The bundled deployment keeps the tunnel token off cloudflared's command line.

Every local user of the host can read a process's command line (``ps``), and the
token lets its holder run the tunnel. ``compose.yaml`` therefore hands the token
from ``.env`` to cloudflared in the ``TUNNEL_TOKEN`` environment variable, which
cloudflared reads in place of ``--token``.

Static text parsing, like the other ``compose.yaml`` guards in this suite
(``test_compose_tunnel_proxy_trust``): the api has no YAML dependency, and
``docker compose config`` would need the docker CLI.
"""

from __future__ import annotations

import re
from pathlib import Path

_COMPOSE_FILE = Path(__file__).resolve().parents[2] / "compose.yaml"
_ENV = {"CLOUDFLARE_TUNNEL_TOKEN": "fake-tunnel-token"}


def _cloudflared_setting(key: str) -> str:
    """The value of ``key`` in the cloudflared service, as written."""

    service = re.search(
        r"^  cloudflared:\n((?:    .*\n|\n)+)", _COMPOSE_FILE.read_text(), re.MULTILINE
    )
    assert service, "compose.yaml has no cloudflared service"
    match = re.search(rf"^ +{key}: (.+)$", service.group(1), re.MULTILINE)
    assert match, f"the cloudflared service sets no {key}"
    return match.group(1).strip("\"'")


def _rendered(value: str) -> str:
    """``value`` as compose renders it with ``_ENV`` as ``.env``."""

    return re.sub(
        r"\$\{(\w+)(?::-([^}]*))?\}",
        lambda m: _ENV.get(m.group(1)) or m.group(2) or "",
        value,
    )


def test_the_token_reaches_cloudflared_through_its_environment_only() -> None:
    token = _ENV["CLOUDFLARE_TUNNEL_TOKEN"]
    assert token not in _rendered(_cloudflared_setting("command"))
    assert _rendered(_cloudflared_setting("TUNNEL_TOKEN")) == token
