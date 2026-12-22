"""The migrate service reads the game-port range the api service reads.

A migration moves a server's game port off the RCON port to a free port of
``ports.range_start..range_end``, as the API's allocator picks one. Under
Compose a setting reaches a service only through its ``environment:`` block, so
``migrate`` must forward the two keys exactly as ``api`` does, defaults
included; otherwise it picks from the default range while the API allocates
from the one ``.env`` sets.

Static text parsing, like the other ``compose.yaml`` guards in this suite.
"""

from __future__ import annotations

import re

from tests.test_compose_log_forwarding import _compose_service

_RANGE_KEYS = ("MCD_API_PORTS__RANGE_START", "MCD_API_PORTS__RANGE_END")


def _range_entries(service: str) -> dict[str, str]:
    """The service's ``environment:`` entries for the range keys, as written."""

    entries: dict[str, str] = {}
    for line in _compose_service(service).splitlines():
        match = re.match(r"      (MCD_API_\w+): (.+)$", line)
        if match and match.group(1) in _RANGE_KEYS:
            entries[match.group(1)] = match.group(2)
    return entries


def test_migrate_forwards_the_api_game_port_range() -> None:
    api = _range_entries("api")
    assert set(api) == set(_RANGE_KEYS)
    assert _range_entries("migrate") == api
