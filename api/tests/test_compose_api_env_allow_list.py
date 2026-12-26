"""The api service forwards exactly the allow-listed settings.

The bundled Compose deployment mounts no config file, so a setting reaches the API only
if the api service's ``environment:`` block in ``compose.yaml`` names it. Any other key
is inert there, whatever ``.env`` says. Which keys get an entry is a rule
(CONFIGURATION.md Section 2). ``FORWARDED`` lists them and ``NOT_FORWARDED`` lists the
rest, so each setting of the model is in exactly one list. This fails when the block
forwards a key outside ``FORWARDED`` or leaves one out, when either list names a key
that is not a setting, and when a new setting is in neither list.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

from pydantic import BaseModel

from mc_server_dashboard_api.config import Settings

_COMPOSE_FILE = Path(__file__).resolve().parents[2] / "compose.yaml"

FORWARDED = frozenset(
    {
        # Pinned by the deployment: a literal value, not an .env knob.
        "MCD_API_DATABASE__URL",
        "MCD_API_DATABASE__USER",
        "MCD_API_DATABASE__PASSWORD",
        "MCD_API_DATABASE__NAME",
        "MCD_API_WEBUI__DIST_DIR",
        "MCD_API_CONTROL__TLS__INSECURE",
        "MCD_API_STORAGE__FS__ROOT",
        "MCD_API_STORAGE__OBJECT__ENDPOINT",
        "MCD_API_STORAGE__OBJECT__SEAWEEDFS_VOLUME_URL",
        # Secrets.
        "MCD_API_AUTH__TOKEN__SIGNING_KEY",
        "MCD_API_CONTROL__WORKER_CREDENTIAL",
        "MCD_API_STORAGE__OBJECT__ACCESS_KEY",
        "MCD_API_STORAGE__OBJECT__SECRET_KEY",
        "MCD_API_RELAY__CREDENTIAL",
        # The deployment's own values and feature switches.
        "MCD_API_SERVER__HOST",
        "MCD_API_SERVER__HTTP_PORT",
        "MCD_API_SERVER__PUBLIC_BASE_URL",
        "MCD_API_SERVER__DATA_PLANE_BASE_URL",
        "MCD_API_STORAGE__BACKEND",
        "MCD_API_STORAGE__OBJECT__BUCKET",
        "MCD_API_RELAY__ENABLED",
        "MCD_API_RELAY__BASE_DOMAIN",
        "MCD_API_RELAY__BEDROCK_ENABLED",
        "MCD_API_PORTS__RANGE_START",
        "MCD_API_PORTS__RANGE_END",
        "MCD_API_METRICS__ENABLED",
        "MCD_API_METRICS__HOST",
        "MCD_API_METRICS__PORT",
        "MCD_API_DOCS__ENABLED",
        "MCD_API_AUTH__PROXY__TRUST_FORWARDED_HEADERS",
        "MCD_API_AUTH__PROXY__TRUSTED_PROXIES",
        "MCD_API_AUTH__TOKEN__REFRESH_COOKIE_SECURE",
        "MCD_API_AUTH__TOKEN__DOWNLOAD_COOKIE_SECURE",
        # The policies a community picks.
        "MCD_API_LOG__LEVEL",
        "MCD_API_LOG__FORMAT",
        "MCD_API_AUTH__PASSWORD__POLICY",
        "MCD_API_AUTH__REGISTRATION__OPEN",
        "MCD_API_SNAPSHOT__DEFAULT_INTERVAL_SECONDS",
        "MCD_API_SNAPSHOT__MIN_INTERVAL_SECONDS",
        "MCD_API_MEMORY_LIMIT__DEFAULT_MB",
        "MCD_API_MEMORY_LIMIT__MAX_MB",
        "MCD_API_STORAGE__VERSION_RETENTION",
        "MCD_API_RELAY__SESSION_RETENTION_DAYS",
        # Self-heal tuning after an API restart.
        "MCD_API_RECONCILER__INTERVAL_SECONDS",
        "MCD_API_RECONCILER__GRACE_SECONDS",
        "MCD_API_RECONCILER__HELD_START_GRACE_SECONDS",
        "MCD_API_RECONCILER__REFUSED_STOP_GRACE_SECONDS",
        "MCD_API_RECONCILER__BACKOFF_BASE_SECONDS",
        "MCD_API_RECONCILER__BACKOFF_MAX_SECONDS",
    }
)

NOT_FORWARDED = frozenset(
    {
        # The other end is a literal in compose.yaml, or the key needs a mounted
        # file or a stop grace: .env alone cannot change it safely.
        "MCD_API_SERVER__GRPC_PORT",
        "MCD_API_CONTROL__TLS__CERT_FILE",
        "MCD_API_CONTROL__TLS__KEY_FILE",
        "MCD_API_RELAY__GAME_PORT",
        "MCD_API_RELAY__TUNNEL_PORT",
        "MCD_API_RELAY__BEDROCK_TUNNEL_PORT",
        "MCD_API_PORTS__BEDROCK_RANGE_START",
        "MCD_API_PORTS__BEDROCK_RANGE_END",
        "MCD_API_SCHEDULE__SHUTDOWN_DRAIN_SECONDS",
        # Nothing to choose on this deployment.
        "MCD_API_CONTROL__ENABLED",
        "MCD_API_CONTROL__TLS__CLIENT_CA_FILE",
        "MCD_API_AUTH__TOKEN__ALGORITHM",
        # The API checks every stored password with the one hasher this selects,
        # so it is not a knob for a running deployment.
        "MCD_API_AUTH__PASSWORD__HASH",
        # Details of internal mechanisms, sized for the target scale: timeouts,
        # retries, pools, loop cadences and graces, token lifetimes, the cookie
        # name, the password length cap, and the abuse controls with their
        # switches.
        "MCD_API_CONTROL__HEARTBEAT_TIMEOUT_SECONDS",
        "MCD_API_CONTROL__COMMAND_TIMEOUT_SECONDS",
        "MCD_API_CONTROL__HYDRATE_TIMEOUT_SECONDS",
        "MCD_API_CONTROL__SNAPSHOT_TIMEOUT_SECONDS",
        "MCD_API_CONTROL__STOP_TIMEOUT_SECONDS",
        "MCD_API_DATABASE__POOL_SIZE",
        "MCD_API_DATABASE__MAX_OVERFLOW",
        "MCD_API_DATABASE__POOL_TIMEOUT_SECONDS",
        "MCD_API_DATABASE__CONNECT_TIMEOUT_SECONDS",
        "MCD_API_DATABASE__STATEMENT_TIMEOUT_SECONDS",
        "MCD_API_STORAGE__OBJECT__CONNECT_TIMEOUT_SECONDS",
        "MCD_API_STORAGE__OBJECT__READ_TIMEOUT_SECONDS",
        "MCD_API_STORAGE__OBJECT__RETRY_MAX_ATTEMPTS",
        "MCD_API_SCHEDULE__TICK_SECONDS",
        "MCD_API_JAR_GC__INTERVAL_SECONDS",
        "MCD_API_PLUGIN_CACHE_GC__INTERVAL_SECONDS",
        "MCD_API_STORAGE_SWEEP__INTERVAL_SECONDS",
        "MCD_API_STORAGE_SWEEP__ROWLESS_ARCHIVE_GRACE_SECONDS",
        "MCD_API_AUTH__PASSWORD__MAX_LENGTH",
        "MCD_API_AUTH__TOKEN__ACCESS_TTL_SECONDS",
        "MCD_API_AUTH__TOKEN__REFRESH_TTL_SECONDS",
        "MCD_API_AUTH__TOKEN__REFRESH_REUSE_GRACE_SECONDS",
        "MCD_API_AUTH__TOKEN__REFRESH_COOKIE_NAME",
        "MCD_API_AUTH__TOKEN__DOWNLOAD_GRANT_TTL_SECONDS",
        "MCD_API_AUTH__TOKEN__DOWNLOAD_COOKIE_TTL_SECONDS",
        "MCD_API_AUTH__BRUTE_FORCE__ENABLED",
        "MCD_API_AUTH__BRUTE_FORCE__USERNAME_THRESHOLD",
        "MCD_API_AUTH__BRUTE_FORCE__USERNAME_WINDOW_SECONDS",
        "MCD_API_AUTH__BRUTE_FORCE__IP_THRESHOLD",
        "MCD_API_AUTH__BRUTE_FORCE__IP_WINDOW_SECONDS",
        "MCD_API_AUTH__BRUTE_FORCE__LOCKOUT_BASE_SECONDS",
        "MCD_API_AUTH__BRUTE_FORCE__LOCKOUT_MAX_SECONDS",
        "MCD_API_AUTH__BRUTE_FORCE__DELAY_MS",
        "MCD_API_AUTH__BRUTE_FORCE__PRUNE_INTERVAL_SECONDS",
        "MCD_API_AUTH__REGISTRATION__IP_LIMIT_ENABLED",
        "MCD_API_AUTH__REGISTRATION__IP_THRESHOLD",
        "MCD_API_AUTH__REGISTRATION__IP_WINDOW_SECONDS",
    }
)


def _setting_names(model: type[BaseModel], path: tuple[str, ...] = ()) -> Iterator[str]:
    """The environment-variable name of every leaf setting under ``model``."""

    for name, field in model.model_fields.items():
        group = field.annotation
        if isinstance(group, type) and issubclass(group, BaseModel):
            yield from _setting_names(group, (*path, name))
        else:
            yield "MCD_API_" + "__".join((*path, name)).upper()


def _api_forwarded_names() -> set[str]:
    """The ``MCD_API_*`` names the api service's ``environment:`` block sets."""

    lines = _COMPOSE_FILE.read_text().splitlines()
    start = lines.index("  api:")
    names: set[str] = set()
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith("   "):
            break
        match = re.match(r"      (MCD_API_\w+):", line)
        if match:
            names.add(match.group(1))
    return names


def test_compose_forwards_exactly_the_allow_listed_api_settings() -> None:
    assert not FORWARDED & NOT_FORWARDED
    assert FORWARDED | NOT_FORWARDED == set(_setting_names(Settings))
    assert _api_forwarded_names() == FORWARDED
