"""Mojang's profile lookup as the :class:`PlayerDirectory`.

``GET https://api.minecraftservices.com/minecraft/profile/lookup/name/{name}``
needs no authentication and ignores case. A 200 carries the account's uuid
without dashes and its own spelling of the name; a 404 means no account has the
name. The endpoint is documented by the community, not published by Mojang, so
every other answer is a lookup failure and the operator types the uuid instead.

It keeps the outbound posture of the catalog fetchers (CONFIGURATION.md
Section 2): HTTPS to a constant host pinned by the SSRF guard, proxy variables
ignored, no redirect followed, and a capped body.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from urllib.parse import quote

import httpx2

from mc_server_dashboard_api import upstream_json
from mc_server_dashboard_api.servers.domain.errors import (
    InvalidPlayerError,
    PlayerLookupFailedError,
)
from mc_server_dashboard_api.servers.domain.groups import Player
from mc_server_dashboard_api.servers.domain.player_directory import PlayerDirectory
from mc_server_dashboard_api.versions.adapters.ssrf_guard import (
    BlockedHostError,
    assert_url_allowed,
)

_LOOKUP_URL = "https://api.minecraftservices.com/minecraft/profile/lookup/name/"
# Mojang asks for no contact address, so the agent names the product only.
_USER_AGENT = "mc-server-dashboard/2.0"
_TIMEOUT = httpx2.Timeout(10.0)
# The whole lookup: the timeouts above start again with each byte.
_DEADLINE_SECONDS = 30.0
_MAX_BODY_BYTES = 64 * 1024
# Every name a Java Edition account can have. Any other name is no account, and
# none reaches the URL.
_JAVA_NAME = re.compile(r"[A-Za-z0-9_]{1,16}")


class MojangPlayerDirectory(PlayerDirectory):
    """Look a Java Edition username up at Mojang."""

    async def find_java_player(self, name: str) -> Player | None:
        if _JAVA_NAME.fullmatch(name) is None:
            return None
        try:
            pinned = await assert_url_allowed(_LOOKUP_URL + quote(name, safe=""))
            async with (
                asyncio.timeout(_DEADLINE_SECONDS),
                httpx2.AsyncClient(
                    timeout=_TIMEOUT,
                    headers={"User-Agent": _USER_AGENT},
                    trust_env=False,
                ) as client,
            ):
                async with client.stream(
                    "GET",
                    pinned.url,
                    headers=pinned.headers,
                    extensions=pinned.extensions,
                    follow_redirects=False,
                ) as response:
                    if response.status_code == 404:
                        return None
                    if response.status_code != 200:
                        raise PlayerLookupFailedError(f"HTTP {response.status_code}")
                    body = await _read_capped(response)
        except BlockedHostError as exc:
            raise PlayerLookupFailedError(str(exc)) from exc
        except httpx2.HTTPError as exc:
            raise PlayerLookupFailedError(str(exc)) from exc
        except TimeoutError as exc:
            raise PlayerLookupFailedError(
                f"no answer within {_DEADLINE_SECONDS:g} s"
            ) from exc
        return _parse_profile(body)


async def _read_capped(response: httpx2.Response) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > _MAX_BODY_BYTES:
            raise PlayerLookupFailedError(f"profile over {_MAX_BODY_BYTES} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_profile(body: bytes) -> Player:
    try:
        profile = upstream_json.loads(body)
    except ValueError as exc:
        raise PlayerLookupFailedError(f"profile is not JSON: {exc}") from exc
    if not isinstance(profile, dict):
        raise PlayerLookupFailedError("profile is not an object")
    player_id = profile.get("id")
    name = profile.get("name")
    if not isinstance(player_id, str) or not isinstance(name, str):
        raise PlayerLookupFailedError("profile has no string id and name")
    try:
        return Player(uuid.UUID(hex=player_id), name)
    except (ValueError, InvalidPlayerError) as exc:
        raise PlayerLookupFailedError(f"profile is malformed: {exc}") from exc
