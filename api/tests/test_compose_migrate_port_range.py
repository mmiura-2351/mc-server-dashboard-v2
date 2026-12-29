"""The migrate service reads the allocator's settings the api service reads.

A migration moves a server's game port off the RCON port to a free port of
``ports.range_start..range_end``, skipping the relay's binds when
``relay.enabled``, as the API's allocator picks one. Under Compose a setting
reaches a service only through its ``environment:`` block, so ``migrate`` must
forward the three keys exactly as ``api`` does, defaults included; otherwise
it picks by the defaults while the API allocates by what ``.env`` sets.

Static text parsing, like the other ``compose.yaml`` guards in this suite.
"""

from __future__ import annotations

import re

from tests.test_compose_log_forwarding import _compose_service

_ALLOCATOR_KEYS = (
    "MCD_API_PORTS__RANGE_START",
    "MCD_API_PORTS__RANGE_END",
    "MCD_API_RELAY__ENABLED",
)


def _allocator_entries(service: str) -> dict[str, str]:
    """The service's ``environment:`` entries for the allocator keys, as written."""

    entries: dict[str, str] = {}
    for line in _compose_service(service).splitlines():
        match = re.match(r"      (MCD_API_\w+): (.+)$", line)
        if match and match.group(1) in _ALLOCATOR_KEYS:
            entries[match.group(1)] = match.group(2)
    return entries


def test_migrate_forwards_the_api_allocator_settings() -> None:
    api = _allocator_entries("api")
    assert set(api) == set(_ALLOCATOR_KEYS)
    assert _allocator_entries("migrate") == api
