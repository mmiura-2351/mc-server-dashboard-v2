"""Proportionate bounds for the client-supplied server ``config`` blob.

The config column stores ``server.properties``-style key/value settings (plus a
few per-server overrides, DATABASE.md Section 7). Without a guard a client could
write megabytes of arbitrary JSON into the row, so create/update apply cheap,
standard-library-only checks before staging:

- a serialized-size ceiling (:data:`MAX_CONFIG_BYTES`), generous for any real
  server configuration but small enough that the column cannot be abused as bulk
  storage. It is measured so that a server's export imports again on any
  deployment (:func:`check_config_size`): with the memory limit counted at its widest,
  present or not, as an import may add this deployment's default to a config or drop a
  value this deployment refuses;
- a shape sanity rule: the top level must be a JSON object, and the structure may
  not nest deeper than :data:`MAX_CONFIG_DEPTH` — a flat-ish settings blob never
  approaches that, while a pathologically nested payload is rejected — and every
  number must be finite: ``NaN`` and ``Infinity``, and a number too large for a
  float such as ``1e999``, are no JSON value the column stores;
- a no-null rule: a JSON ``null`` is never a meaningful ``server.properties``-style
  value, so any ``null`` (at any depth) is rejected.

An override sent as anything but text is kept as text, and trimmed
(:func:`overrides_as_text`).

Every string handed in has a UTF-8 encoding: the request rule refuses a lone
surrogate in any request string before a route runs.

Pure (no I/O, no framework types) so the bound is deterministic and unit-testable
in isolation (TESTING.md Section 4). The edge maps the errors to a typed 422.
"""

from __future__ import annotations

import json
import math
from typing import Any

from mc_server_dashboard_api.servers.domain.cpu_allocation import (
    CPU_ALLOCATION_CONFIG_KEY,
)
from mc_server_dashboard_api.servers.domain.errors import ServerError
from mc_server_dashboard_api.servers.domain.memory_limit import (
    MEMORY_LIMIT_CEILING_MB,
    MEMORY_LIMIT_CONFIG_KEY,
)
from mc_server_dashboard_api.servers.domain.server_properties import (
    PLATFORM_MANAGED_KEYS,
)
from mc_server_dashboard_api.servers.domain.snapshot_cadence import (
    SNAPSHOT_INTERVAL_CONFIG_KEY,
)

# 64 KiB: a real server.properties-style config is a few KiB at most, so this is
# generous headroom while still bounding the row against bulk-storage abuse.
MAX_CONFIG_BYTES = 64 * 1024

# A flat-ish settings blob nests one or two levels; 8 is comfortable headroom and
# the recursive check below is cheap (linear in the node count, bounded depth).
MAX_CONFIG_DEPTH = 8

# The digits the memory limit is counted at, at the least: the built-in 1 TiB
# ceiling's 7, which hold every default under 10,000,000 MiB.
_WIDEST_MEMORY_LIMIT_DIGITS = len(str(MEMORY_LIMIT_CEILING_MB))

# The server.properties keys whose surrounding spaces count: the MOTD's show in the
# server list, and the level name's are part of the world folder's name.
_UNTRIMMED_KEYS = frozenset({"motd", "level-name"})

# The platform's own settings that are numbers. Every other key's value is text.
_NUMBER_KEYS = frozenset(
    {MEMORY_LIMIT_CONFIG_KEY, CPU_ALLOCATION_CONFIG_KEY, SNAPSHOT_INTERVAL_CONFIG_KEY}
)


class ConfigTooLargeError(ServerError):
    """The serialized ``config`` exceeds :data:`MAX_CONFIG_BYTES`."""


class ConfigInvalidShapeError(ServerError):
    """The ``config`` is not a top-level object, nests beyond the depth cap, or
    holds a number that is not finite."""


class ConfigNullValueError(ServerError):
    """The ``config`` contains a JSON ``null`` value (at any depth)."""


def overrides_as_text(config: dict[str, Any]) -> dict[str, Any]:
    """``config``, with each override that is not text made its JSON text, and each but
    the MOTD and the level name without surrounding whitespace, in place.

    ``server.properties`` holds text: a boolean is ``true`` / ``false`` there, and
    ``generator-settings`` a JSON object. A browser also reads a JSON number as a
    double, which rounds a 64-bit ``level-seed``, so a client that sends the config back
    it read would change the world's seed.

    The server does not trim every value: it reads ``white-list`` as off when ``true``
    has a space after it, and takes the default for a number that has one.
    """

    for key, value in config.items():
        if key in _NUMBER_KEYS:
            continue
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        config[key] = value if key in _UNTRIMMED_KEYS else value.strip()
    return config


def config_as_read(stored: dict[str, Any]) -> dict[str, Any]:
    """A row's ``config`` as a save would take it: its overrides as trimmed text
    (:func:`overrides_as_text`), without the keys the platform manages, which a save
    refuses and nothing writes into ``server.properties``.
    """

    return overrides_as_text(
        {k: v for k, v in stored.items() if k not in PLATFORM_MANAGED_KEYS}
    )


def validate_config(config: Any) -> dict[str, Any]:
    """Validate a client-supplied config blob, returning it if sound, with its
    overrides as trimmed text (:func:`overrides_as_text`) and otherwise unchanged.

    Raises :class:`ConfigInvalidShapeError` when the top level is not an object,
    the structure nests beyond :data:`MAX_CONFIG_DEPTH`, or a number is not finite,
    :class:`ConfigNullValueError` when any value is ``null``, and
    :class:`ConfigTooLargeError` when its JSON serialization exceeds
    :data:`MAX_CONFIG_BYTES` (:func:`check_config_size`).
    """

    if not isinstance(config, dict):
        raise ConfigInvalidShapeError("config must be a JSON object")
    if _depth(config) > MAX_CONFIG_DEPTH:
        raise ConfigInvalidShapeError("config nests too deeply")
    if _has_non_finite(config):
        raise ConfigInvalidShapeError("config numbers must be finite")
    if _has_null(config):
        raise ConfigNullValueError("config may not contain a null value")
    check_config_size(overrides_as_text(config))
    return config


def check_config_size(config: dict[str, Any]) -> None:
    """Raise :class:`ConfigTooLargeError` when ``config``, with its memory limit at its
    widest, is past :data:`MAX_CONFIG_BYTES`.
    """

    # ``ensure_ascii=False`` so multibyte values are sized by their real UTF-8
    # byte length rather than escaped ASCII, matching what the column stores.
    size = len(json.dumps(config, ensure_ascii=False).encode("utf-8"))
    size += _memory_limit_short_of_widest(config)
    if size > MAX_CONFIG_BYTES:
        raise ConfigTooLargeError("config exceeds the size limit")


def _memory_limit_short_of_widest(config: dict[str, Any]) -> int:
    """How many bytes ``config``'s ``memory_limit_mb`` entry is short of its
    widest, :data:`_WIDEST_MEMORY_LIMIT_DIGITS` digits: the whole entry when
    ``config`` has none.

    A create or an update adds no limit to a config without one, and an import
    adds this deployment's default to it, as it does once it drops a limit this
    deployment refuses. Counted at its widest, present or not, the entry takes
    as many bytes after either as before, so a config that fits here fits
    there.
    """

    if MEMORY_LIMIT_CONFIG_KEY in config:
        value = json.dumps(config[MEMORY_LIMIT_CONFIG_KEY], ensure_ascii=False)
        return max(0, _WIDEST_MEMORY_LIMIT_DIGITS - len(value.encode("utf-8")))
    entry = len(f'"{MEMORY_LIMIT_CONFIG_KEY}": ') + _WIDEST_MEMORY_LIMIT_DIGITS
    # ``, `` joins it to the other keys.
    return entry + 2 if config else entry


def _has_null(value: Any) -> bool:
    """True if ``value`` is ``None`` or contains a ``None`` at any depth."""

    if value is None:
        return True
    if isinstance(value, dict):
        return any(_has_null(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_null(v) for v in value)
    return False


def _has_non_finite(value: Any) -> bool:
    """True if ``value`` is or holds a float that is ``NaN`` or infinite."""

    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, dict):
        return any(_has_non_finite(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_non_finite(v) for v in value)
    return False


def _depth(value: Any) -> int:
    """Maximum nesting depth of a JSON-like value (a scalar is depth 1)."""

    if isinstance(value, dict):
        return 1 + max((_depth(v) for v in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((_depth(v) for v in value), default=0)
    return 1
