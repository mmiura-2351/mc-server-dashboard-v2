"""Tests for the edge configuration loader (CONFIGURATION.md Sections 1-3).

Precedence is defaults < TOML file < MCD_API_ env; secrets are env-only and
masked in any config dump; a missing required key fails fast at load.
"""

import json
import os
import subprocess
import sys
from operator import attrgetter
from pathlib import Path
from typing import cast

import pytest
from pydantic import ValidationError
from sqlalchemy import make_url

from mc_server_dashboard_api.config import (
    Settings,
    describe_settings_error,
    load_settings,
)


def _write_toml(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "api.toml"
    path.write_text(body)
    return path


def _section_values(settings: Settings, section: str) -> dict[str, object]:
    return cast(
        "dict[str, object]", attrgetter(section)(settings).model_dump(mode="json")
    )


# The env value deliberately differs from its TOML value so precedence has an
# observable pin.
_SECTION_LOADING_CASES = [
    pytest.param(
        "server",
        {"host": "0.0.0.0", "http_port": 8000, "data_plane_base_url": None},
        {"host": "127.0.0.1", "http_port": 9001},
        {"http_port": "7777"},
        {"http_port": 7777},
        id="server-bind",
    ),
    pytest.param(
        "control",
        {"stop_timeout_seconds": 600},
        {"stop_timeout_seconds": 450},
        {"stop_timeout_seconds": "300"},
        {"stop_timeout_seconds": 300},
        id="control-stop-budget",
    ),
    pytest.param(
        "log",
        {"level": "info", "format": "json"},
        {"level": "debug", "format": "text"},
        {"level": "warning"},
        {"level": "warning"},
        id="logging",
    ),
    pytest.param(
        "metrics",
        {"enabled": False, "host": "0.0.0.0", "port": 9090},
        {"enabled": True, "host": "127.0.0.1", "port": 9900},
        {"port": "9901"},
        {"port": 9901},
        id="metrics-listener",
    ),
    pytest.param(
        "docs",
        {"enabled": False},
        {"enabled": True},
        {"enabled": "false"},
        {"enabled": False},
        id="docs-surface",
    ),
    pytest.param(
        "database",
        {"pool_size": 5, "max_overflow": 10},
        {"pool_size": 20, "max_overflow": 0},
        {"pool_size": "30", "max_overflow": "15"},
        {"pool_size": 30, "max_overflow": 15},
        id="database-pool",
    ),
    pytest.param(
        "database",
        {"pool_timeout_seconds": 10.0},
        {"pool_timeout_seconds": 2.5},
        {"pool_timeout_seconds": "4"},
        {"pool_timeout_seconds": 4.0},
        id="database-pool-timeout",
    ),
    pytest.param(
        "database",
        {"connect_timeout_seconds": 5.0, "statement_timeout_seconds": 60.0},
        {"connect_timeout_seconds": 3.0, "statement_timeout_seconds": 30.0},
        {"statement_timeout_seconds": "45"},
        {"statement_timeout_seconds": 45.0},
        id="database-bounds",
    ),
    pytest.param(
        "storage",
        {"backend": "fs", "version_retention": 10},
        {"backend": "object", "version_retention": 3},
        {"backend": "remote-fs"},
        {"backend": "remote-fs"},
        id="storage-selection",
    ),
    pytest.param(
        "storage.fs",
        {"root": "./data"},
        {"root": "/srv/mcsd-data"},
        {"root": "/data/from/env"},
        {"root": "/data/from/env"},
        id="storage-fs-root",
    ),
    pytest.param(
        "storage.object",
        {
            "endpoint": None,
            "bucket": None,
            "access_key": None,
            "secret_key": None,
            "connect_timeout_seconds": 10.0,
            "read_timeout_seconds": 60.0,
            "retry_max_attempts": 5,
        },
        {
            "endpoint": "https://s3.example:9000",
            "bucket": "mcsd",
            "connect_timeout_seconds": 5,
            "read_timeout_seconds": 120,
            "retry_max_attempts": 8,
        },
        {"read_timeout_seconds": "90"},
        {"read_timeout_seconds": 90.0},
        id="storage-object-transport",
    ),
    pytest.param(
        "snapshot",
        {"default_interval_seconds": 3600, "min_interval_seconds": 300},
        {"default_interval_seconds": 1800, "min_interval_seconds": 60},
        {"default_interval_seconds": "2000"},
        {"default_interval_seconds": 2000},
        id="snapshot-cadence",
    ),
    pytest.param(
        "schedule",
        {"tick_seconds": 20, "shutdown_drain_seconds": 0},
        {"tick_seconds": 30, "shutdown_drain_seconds": 120},
        {"tick_seconds": "40", "shutdown_drain_seconds": "60"},
        {"tick_seconds": 40, "shutdown_drain_seconds": 60},
        id="schedule-tick",
    ),
    pytest.param(
        "reconciler",
        {
            "interval_seconds": 60,
            "grace_seconds": 660,
            "held_start_grace_seconds": 90,
            "refused_stop_grace_seconds": 30,
            "backoff_base_seconds": 30,
            "backoff_max_seconds": 3600,
        },
        {
            "interval_seconds": 30,
            "grace_seconds": 90,
            "held_start_grace_seconds": 45,
            "refused_stop_grace_seconds": 20,
            "backoff_base_seconds": 15,
            "backoff_max_seconds": 1800,
        },
        {"backoff_max_seconds": "1900"},
        {"backoff_max_seconds": 1900},
        id="reconciler-cadence",
    ),
    pytest.param(
        "jar_gc",
        {"interval_seconds": 86400},
        {"interval_seconds": 1800},
        {"interval_seconds": "3600"},
        {"interval_seconds": 3600},
        id="jar-gc",
    ),
    pytest.param(
        "plugin_cache_gc",
        {"interval_seconds": 86400},
        {"interval_seconds": 1800},
        {"interval_seconds": "3600"},
        {"interval_seconds": 3600},
        id="plugin-cache-gc",
    ),
    pytest.param(
        "storage_sweep",
        {"interval_seconds": 86400, "rowless_archive_grace_seconds": 604800},
        {"interval_seconds": 1800, "rowless_archive_grace_seconds": 7200},
        {"interval_seconds": "3600", "rowless_archive_grace_seconds": "5400"},
        {"interval_seconds": 3600, "rowless_archive_grace_seconds": 5400},
        id="storage-sweep",
    ),
    pytest.param(
        "ports",
        {
            "range_start": 25565,
            "range_end": 25664,
            "bedrock_range_start": 19132,
            "bedrock_range_end": 19231,
        },
        {
            "range_start": 30000,
            "range_end": 30010,
            "bedrock_range_start": 20000,
            "bedrock_range_end": 20010,
        },
        {"range_start": "30001"},
        {"range_start": 30001},
        id="game-port-windows",
    ),
    pytest.param(
        "memory_limit",
        {"default_mb": None, "max_mb": None},
        {"default_mb": 4096, "max_mb": 16384},
        {"default_mb": "2048", "max_mb": "8192"},
        {"default_mb": 2048, "max_mb": 8192},
        id="server-memory-limits",
    ),
    pytest.param(
        "relay",
        {
            "enabled": False,
            "credential": None,
            "base_domain": None,
            "game_port": 25565,
            "tunnel_port": 25665,
            "bedrock_enabled": False,
            "bedrock_tunnel_port": 25675,
            "session_retention_days": 90,
        },
        {"bedrock_enabled": True, "bedrock_tunnel_port": 19200},
        {"bedrock_tunnel_port": "19201"},
        {"bedrock_tunnel_port": 19201},
        id="relay-bedrock",
    ),
    pytest.param(
        "auth.password",
        {"hash": "argon2", "policy": "middle", "max_length": 128},
        {"hash": "bcrypt", "policy": "low"},
        {"policy": "high"},
        {"policy": "high"},
        id="password-policy",
    ),
    pytest.param(
        "auth.token",
        {
            "algorithm": "HS256",
            "signing_key": None,
            "access_ttl_seconds": 900,
            "refresh_ttl_seconds": 1209600,
            "refresh_reuse_grace_seconds": 60,
            "refresh_cookie_name": "mcd_refresh",
            "refresh_cookie_secure": True,
        },
        {"refresh_cookie_name": "sess", "refresh_cookie_secure": False},
        {"refresh_cookie_secure": "true"},
        {"refresh_cookie_secure": True},
        id="token-cookie",
    ),
    pytest.param(
        "auth.brute_force",
        {
            "enabled": True,
            "username_threshold": 5,
            "username_window_seconds": 900,
            "ip_threshold": 20,
            "ip_window_seconds": 300,
            "lockout_base_seconds": 900,
            "lockout_max_seconds": 86400,
            "delay_ms": 200,
            "prune_interval_seconds": 3600,
        },
        {"prune_interval_seconds": 60},
        {"prune_interval_seconds": "120"},
        {"prune_interval_seconds": 120},
        id="brute-force-pruning",
    ),
    pytest.param(
        "auth.registration",
        {
            "open": True,
            "ip_limit_enabled": True,
            "ip_threshold": 5,
            "ip_window_seconds": 3600,
        },
        {"open": False, "ip_threshold": 2},
        {"open": "true"},
        {"open": True},
        id="registration",
    ),
    pytest.param(
        "auth.proxy",
        {"trust_forwarded_headers": False, "trusted_proxies": []},
        {"trust_forwarded_headers": True, "trusted_proxies": ["10.0.0.0/8"]},
        {"trust_forwarded_headers": "false"},
        {"trust_forwarded_headers": False},
        id="trusted-proxy",
    ),
]


@pytest.mark.parametrize(
    ("section", "defaults", "file_values", "env_values", "env_expected"),
    _SECTION_LOADING_CASES,
)
def test_section_loading_respects_defaults_file_and_env_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    section: str,
    defaults: dict[str, object],
    file_values: dict[str, object],
    env_values: dict[str, str],
    env_expected: dict[str, object],
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    monkeypatch.delenv("MCD_API_AUTH__TOKEN__SIGNING_KEY", raising=False)
    monkeypatch.delenv("MCD_API_DOCS__ENABLED", raising=False)
    assert set(env_values) <= set(file_values)

    settings = load_settings(config_file=None)
    actual = _section_values(settings, section)
    assert {key: actual[key] for key in defaults} == defaults

    body = f"[{section}]\n" + "".join(
        f"{key} = {json.dumps(value)}\n" for key, value in file_values.items()
    )
    config_file = _write_toml(tmp_path, body)
    settings = load_settings(config_file=config_file)
    actual = _section_values(settings, section)
    assert {key: actual[key] for key in file_values} == file_values

    prefix = "MCD_API_" + section.upper().replace(".", "__") + "__"
    for key, value in env_values.items():
        monkeypatch.setenv(prefix + key.upper(), value)
    settings = load_settings(config_file=config_file)
    actual = _section_values(settings, section)
    assert {key: actual[key] for key in env_expected} == env_expected
    assert {key: actual[key] for key in file_values.keys() - env_values.keys()} == {
        key: value for key, value in file_values.items() if key not in env_values
    }


# Values immediately outside each declared scalar bound, plus unsupported
# selectors. Cross-field rules have separate cases below with valid scalars.
_SCALAR_INVALID_CASES = [
    pytest.param("server", "http_port = -1", "http_port", id="http-port-negative"),
    pytest.param("server", "http_port = 65536", "http_port", id="http-port-too-large"),
    pytest.param("server", "grpc_port = -1", "grpc_port", id="grpc-port-negative"),
    pytest.param("server", "grpc_port = 65536", "grpc_port", id="grpc-port-too-large"),
    pytest.param(
        "control",
        "heartbeat_timeout_seconds = 0",
        "heartbeat_timeout_seconds",
        id="heartbeat-timeout-zero",
    ),
    # A budget at the 1 s expiry margin leaves nothing to send a command with.
    pytest.param(
        "control",
        "command_timeout_seconds = 1",
        "command_timeout_seconds",
        id="command-timeout-at-expiry-margin",
    ),
    # A budget at the 1 s expiry margin leaves nothing to send a command with.
    pytest.param(
        "control",
        "hydrate_timeout_seconds = 1",
        "hydrate_timeout_seconds",
        id="hydrate-timeout-at-expiry-margin",
    ),
    # A budget at the 1 s expiry margin leaves nothing to send a command with.
    pytest.param(
        "control",
        "snapshot_timeout_seconds = 1",
        "snapshot_timeout_seconds",
        id="snapshot-timeout-at-expiry-margin",
    ),
    # A budget at the 1 s expiry margin leaves nothing to send a command with.
    pytest.param(
        "control",
        "stop_timeout_seconds = 1",
        "stop_timeout_seconds",
        id="stop-timeout-at-expiry-margin",
    ),
    pytest.param("log", 'level = "trace"', "level", id="unknown-log-level"),
    pytest.param("log", 'format = "yaml"', "format", id="unknown-log-format"),
    pytest.param("metrics", "port = -1", "port", id="metrics-port-negative"),
    pytest.param("metrics", "port = 65536", "port", id="metrics-port-too-large"),
    pytest.param(
        "database", "pool_size = 0", "pool_size", id="unbounded-database-pool"
    ),
    pytest.param(
        "database", "max_overflow = -1", "max_overflow", id="negative-database-overflow"
    ),
    pytest.param(
        "database",
        "pool_timeout_seconds = 0",
        "pool_timeout_seconds",
        id="zero-database-pool-timeout",
    ),
    pytest.param(
        "database",
        "connect_timeout_seconds = 0",
        "connect_timeout_seconds",
        id="zero-database-connect-timeout",
    ),
    pytest.param(
        "database",
        "statement_timeout_seconds = 0",
        "statement_timeout_seconds",
        id="zero-database-statement-timeout",
    ),
    pytest.param(
        "storage", 'backend = "s3-but-typo"', "backend", id="unknown-storage-backend"
    ),
    pytest.param(
        "storage",
        "version_retention = -1",
        "version_retention",
        id="negative-version-retention",
    ),
    pytest.param(
        "storage.object",
        "connect_timeout_seconds = 0",
        "connect_timeout_seconds",
        id="zero-object-connect-timeout",
    ),
    pytest.param(
        "storage.object",
        "read_timeout_seconds = 0",
        "read_timeout_seconds",
        id="zero-object-read-timeout",
    ),
    pytest.param(
        "storage.object",
        "retry_max_attempts = 0",
        "retry_max_attempts",
        id="zero-object-attempts",
    ),
    pytest.param(
        "snapshot",
        "default_interval_seconds = 0",
        "default_interval_seconds",
        id="zero-default-snapshot-interval",
    ),
    # Above the one-year override maximum the cadence tick's due-time math
    # overflows on every wake.
    pytest.param(
        "snapshot",
        "default_interval_seconds = 31536001",
        "default_interval_seconds",
        id="default-snapshot-interval-above-a-year",
    ),
    pytest.param(
        "snapshot",
        "min_interval_seconds = 0",
        "min_interval_seconds",
        id="zero-min-snapshot-interval",
    ),
    pytest.param(
        "schedule", "tick_seconds = 0", "tick_seconds", id="zero-schedule-tick"
    ),
    # A tick above the runner's 300 s late-run grace makes ordinary runs stale.
    pytest.param(
        "schedule",
        "tick_seconds = 301",
        "tick_seconds",
        id="schedule-tick-exceeds-grace",
    ),
    pytest.param(
        "schedule",
        "shutdown_drain_seconds = -1",
        "shutdown_drain_seconds",
        id="negative-schedule-shutdown-drain",
    ),
    pytest.param(
        "reconciler",
        "interval_seconds = 0",
        "interval_seconds",
        id="zero-reconcile-interval",
    ),
    pytest.param(
        "reconciler", "grace_seconds = 0", "grace_seconds", id="zero-reconcile-grace"
    ),
    pytest.param(
        "reconciler",
        "held_start_grace_seconds = 0",
        "held_start_grace_seconds",
        id="zero-held-start-grace",
    ),
    pytest.param(
        "reconciler",
        "refused_stop_grace_seconds = 0",
        "refused_stop_grace_seconds",
        id="zero-refused-stop-grace",
    ),
    pytest.param(
        "reconciler",
        "backoff_base_seconds = 0",
        "backoff_base_seconds",
        id="zero-backoff-base",
    ),
    pytest.param(
        "reconciler",
        "backoff_max_seconds = 0",
        "backoff_max_seconds",
        id="zero-backoff-max",
    ),
    pytest.param(
        "jar_gc", "interval_seconds = 0", "interval_seconds", id="zero-jar-gc-interval"
    ),
    pytest.param(
        "plugin_cache_gc",
        "interval_seconds = 0",
        "interval_seconds",
        id="zero-plugin-cache-gc-interval",
    ),
    pytest.param(
        "storage_sweep",
        "interval_seconds = 0",
        "interval_seconds",
        id="zero-storage-sweep-interval",
    ),
    pytest.param(
        "storage_sweep",
        "rowless_archive_grace_seconds = 0",
        "rowless_archive_grace_seconds",
        id="zero-rowless-archive-grace",
    ),
    pytest.param("ports", "range_start = 0", "range_start", id="zero-game-range-start"),
    pytest.param(
        "ports", "range_start = 65536", "range_start", id="game-range-start-too-large"
    ),
    pytest.param("ports", "range_end = 0", "range_end", id="zero-game-range-end"),
    pytest.param(
        "ports", "range_end = 65536", "range_end", id="game-range-end-too-large"
    ),
    pytest.param(
        "ports",
        "bedrock_range_start = 0",
        "bedrock_range_start",
        id="zero-bedrock-range-start",
    ),
    pytest.param(
        "ports",
        "bedrock_range_start = 65536",
        "bedrock_range_start",
        id="bedrock-range-start-too-large",
    ),
    pytest.param(
        "ports",
        "bedrock_range_end = 0",
        "bedrock_range_end",
        id="zero-bedrock-range-end",
    ),
    pytest.param(
        "ports",
        "bedrock_range_end = 65536",
        "bedrock_range_end",
        id="bedrock-range-end-too-large",
    ),
    pytest.param("relay", "game_port = 0", "game_port", id="zero-relay-game-port"),
    pytest.param(
        "relay", "game_port = 65536", "game_port", id="relay-game-port-too-large"
    ),
    pytest.param(
        "relay", "tunnel_port = 0", "tunnel_port", id="zero-relay-tunnel-port"
    ),
    pytest.param(
        "relay", "tunnel_port = 65536", "tunnel_port", id="relay-tunnel-port-too-large"
    ),
    pytest.param(
        "relay",
        "bedrock_tunnel_port = 0",
        "bedrock_tunnel_port",
        id="zero-bedrock-tunnel-port",
    ),
    pytest.param(
        "relay",
        "bedrock_tunnel_port = 65536",
        "bedrock_tunnel_port",
        id="bedrock-tunnel-port-too-large",
    ),
    pytest.param(
        "relay",
        "session_retention_days = 0",
        "session_retention_days",
        id="zero-session-retention",
    ),
    pytest.param(
        "auth.password", 'hash = "scrypt"', "hash", id="unknown-password-hash"
    ),
    pytest.param(
        "auth.password", 'policy = "paranoid"', "policy", id="unknown-password-policy"
    ),
    pytest.param(
        "auth.password", "max_length = 0", "max_length", id="zero-password-max-length"
    ),
    pytest.param(
        "auth.token", 'algorithm = "hs256"', "algorithm", id="miscased-token-algorithm"
    ),
    pytest.param(
        "auth.token",
        'algorithm = "RS256"',
        "algorithm",
        id="asymmetric-token-algorithm",
    ),
    pytest.param(
        "auth.token",
        "access_ttl_seconds = 0",
        "access_ttl_seconds",
        id="zero-access-ttl",
    ),
    pytest.param(
        "auth.token",
        "refresh_ttl_seconds = 0",
        "refresh_ttl_seconds",
        id="zero-refresh-ttl",
    ),
    pytest.param(
        "auth.token",
        "refresh_reuse_grace_seconds = 0",
        "refresh_reuse_grace_seconds",
        id="zero-refresh-grace",
    ),
    pytest.param(
        "auth.token",
        'refresh_cookie_name = ""',
        "refresh_cookie_name",
        id="blank-refresh-cookie-name",
    ),
    pytest.param(
        "auth.token",
        "download_grant_ttl_seconds = 0",
        "download_grant_ttl_seconds",
        id="zero-download-grant-ttl",
    ),
    pytest.param(
        "auth.token",
        "download_cookie_ttl_seconds = 0",
        "download_cookie_ttl_seconds",
        id="zero-download-cookie-ttl",
    ),
    pytest.param(
        "auth.brute_force",
        "username_threshold = 0",
        "username_threshold",
        id="zero-username-threshold",
    ),
    pytest.param(
        "auth.brute_force",
        "username_window_seconds = 0",
        "username_window_seconds",
        id="zero-username-window",
    ),
    pytest.param(
        "auth.brute_force", "ip_threshold = 0", "ip_threshold", id="zero-ip-threshold"
    ),
    pytest.param(
        "auth.brute_force",
        "ip_window_seconds = 0",
        "ip_window_seconds",
        id="zero-ip-window",
    ),
    pytest.param(
        "auth.brute_force",
        "lockout_base_seconds = 0",
        "lockout_base_seconds",
        id="zero-lockout-base",
    ),
    pytest.param(
        "auth.brute_force",
        "lockout_max_seconds = 0",
        "lockout_max_seconds",
        id="zero-lockout-max",
    ),
    pytest.param(
        "auth.brute_force", "delay_ms = -1", "delay_ms", id="negative-login-delay"
    ),
    pytest.param(
        "auth.brute_force",
        "prune_interval_seconds = 0",
        "prune_interval_seconds",
        id="zero-login-prune-interval",
    ),
    pytest.param(
        "auth.registration",
        "ip_threshold = 0",
        "ip_threshold",
        id="zero-registration-threshold",
    ),
    pytest.param(
        "auth.registration",
        "ip_window_seconds = 0",
        "ip_window_seconds",
        id="zero-registration-window",
    ),
]


@pytest.mark.parametrize(("section", "assignment", "field"), _SCALAR_INVALID_CASES)
def test_scalar_setting_rejects_invalid_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    section: str,
    assignment: str,
    field: str,
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    config_file = _write_toml(tmp_path, f"[{section}]\n{assignment}\n")
    with pytest.raises(ValidationError, match=field):
        load_settings(config_file=config_file)


def test_a_command_timeout_at_the_expiry_margin_names_the_margin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    config_file = _write_toml(tmp_path, "[control]\ncommand_timeout_seconds = 1\n")
    with pytest.raises(ValidationError, match="expiry margin"):
        load_settings(config_file=config_file)


_SCALAR_VALID_CASES = [
    pytest.param("server", "http_port = 0", "http_port", 0, id="ephemeral-http-port"),
    pytest.param("server", "grpc_port = 0", "grpc_port", 0, id="ephemeral-grpc-port"),
    pytest.param("metrics", "port = 0", "port", 0, id="ephemeral-metrics-port"),
    pytest.param(
        "storage",
        "version_retention = 0",
        "version_retention",
        0,
        id="no-retained-file-versions",
    ),
    pytest.param(
        "database", "max_overflow = 0", "max_overflow", 0, id="no-database-overflow"
    ),
    pytest.param(
        "auth.brute_force",
        "username_threshold = 1",
        "username_threshold",
        1,
        id="first-username-attempt",
    ),
    pytest.param(
        "auth.brute_force",
        "username_window_seconds = 1",
        "username_window_seconds",
        1,
        id="one-second-username-window",
    ),
    pytest.param(
        "auth.brute_force", "ip_threshold = 1", "ip_threshold", 1, id="first-ip-attempt"
    ),
    pytest.param(
        "auth.brute_force",
        "ip_window_seconds = 1",
        "ip_window_seconds",
        1,
        id="one-second-ip-window",
    ),
    pytest.param(
        "auth.brute_force",
        "lockout_base_seconds = 1",
        "lockout_base_seconds",
        1,
        id="one-second-lockout-base",
    ),
    pytest.param(
        "auth.brute_force",
        "lockout_base_seconds = 1\nlockout_max_seconds = 1",
        "lockout_max_seconds",
        1,
        id="fixed-one-second-lockout",
    ),
    pytest.param(
        "auth.brute_force", "delay_ms = 0", "delay_ms", 0, id="disabled-login-delay"
    ),
    pytest.param(
        "auth.token",
        'refresh_cookie_name = "s"',
        "refresh_cookie_name",
        "s",
        id="one-character-cookie-name",
    ),
    pytest.param(
        "schedule",
        "tick_seconds = 300",
        "tick_seconds",
        300,
        id="schedule-tick-at-grace",
    ),
    # No drain, the default: the shutdown cancels a scheduled run at once.
    pytest.param(
        "schedule",
        "shutdown_drain_seconds = 0",
        "shutdown_drain_seconds",
        0,
        id="no-schedule-shutdown-drain",
    ),
    pytest.param(
        "control",
        "command_timeout_seconds = 2",
        "command_timeout_seconds",
        2,
        id="command-timeout-past-expiry-margin",
    ),
    pytest.param(
        "control",
        "hydrate_timeout_seconds = 2",
        "hydrate_timeout_seconds",
        2,
        id="hydrate-timeout-past-expiry-margin",
    ),
    pytest.param(
        "control",
        "snapshot_timeout_seconds = 2",
        "snapshot_timeout_seconds",
        2,
        id="snapshot-timeout-past-expiry-margin",
    ),
    pytest.param(
        "control",
        "stop_timeout_seconds = 2",
        "stop_timeout_seconds",
        2,
        id="stop-timeout-past-expiry-margin",
    ),
    pytest.param(
        "ports",
        "range_start = 1\nrange_end = 1",
        "range_start",
        1,
        id="single-lowest-game-port",
    ),
    pytest.param(
        "ports",
        "bedrock_range_start = 65535\nbedrock_range_end = 65535",
        "bedrock_range_end",
        65535,
        id="single-highest-bedrock-port",
    ),
]


@pytest.mark.parametrize(
    ("section", "assignment", "field", "expected"), _SCALAR_VALID_CASES
)
def test_scalar_setting_accepts_valid_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    section: str,
    assignment: str,
    field: str,
    expected: object,
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    config_file = _write_toml(tmp_path, f"[{section}]\n{assignment}\n")
    assert (
        _section_values(load_settings(config_file=config_file), section)[field]
        == expected
    )


def test_missing_required_database_url_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MCD_API_DATABASE__URL", raising=False)
    with pytest.raises(ValueError):
        load_settings(config_file=None)


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_database_url_fails_fast(
    monkeypatch: pytest.MonkeyPatch, blank: str
) -> None:
    # A blank ``${MCD_API_DATABASE__URL}`` interpolation arrives as "", which is present
    # but gives an engine that cannot connect.
    monkeypatch.setenv("MCD_API_DATABASE__URL", blank)
    with pytest.raises(ValueError, match="url"):
        load_settings(config_file=None)


@pytest.mark.parametrize(
    ("url", "password", "connects_with"),
    [
        ("postgresql+asyncpg://mcsd@db:5432/mcsd", "P@ss%41w0rd", "P@ss%41w0rd"),
        ("postgresql+asyncpg://mcsd@db:5432/mcsd", "Ab+cd/ef==", "Ab+cd/ef=="),
        ("postgresql+asyncpg://mcsd:own@db:5432/mcsd", "P@ss%41w0rd", "own"),
        ("postgresql+asyncpg://mcsd@db:5432/mcsd", "", None),
    ],
    ids=["reserved_characters", "base64", "url_has_its_own", "blank"],
)
def test_database_password_reaches_the_url_as_typed(
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    password: str,
    connects_with: str | None,
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", url)
    monkeypatch.setenv("MCD_API_DATABASE__PASSWORD", password)

    connects_to = make_url(load_settings(config_file=None).database.url)

    assert connects_to.password == connects_with
    assert (connects_to.host, connects_to.port) == ("db", 5432)


def test_a_database_password_without_a_user_in_the_url_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://db/mcsd")
    monkeypatch.setenv("MCD_API_DATABASE__PASSWORD", "typed-password")

    with pytest.raises(ValidationError) as caught:
        load_settings(config_file=None)

    assert describe_settings_error(caught.value) == (
        "database.url: Value error, must name a user before the host, as in "
        "user@host, or database.user must be set, when database.password is set "
        "(1 error)"
    )


def test_a_database_password_with_an_empty_user_in_the_url_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://@db/mcsd?user=me")
    monkeypatch.setenv("MCD_API_DATABASE__PASSWORD", "typed-password")

    url = make_url(load_settings(config_file=None).database.url)

    assert (url.password, url.query["user"]) == ("typed-password", "me")


@pytest.mark.parametrize(
    "command",
    [
        [sys.executable, "-m", "mc_server_dashboard_api.serve"],
        [sys.executable, "-m", "alembic", "upgrade", "head"],
    ],
    ids=["serve", "alembic"],
)
@pytest.mark.parametrize(
    "password",
    # What follows the ``@`` reads as a host and a port that is not a number, or as a
    # host and a connect option.
    ["own@S3ntinel:tail", "own@S3ntinel?tail=x"],
    ids=["port", "option"],
)
def test_a_database_url_that_cannot_be_read_is_refused_without_quoting_it(
    command: list[str], password: str
) -> None:
    url = f"postgresql+asyncpg://mcsd:{password}@127.0.0.1:1/mcsd"

    result = subprocess.run(
        command,
        cwd=Path(__file__).parents[1],
        env={**os.environ, "MCD_API_DATABASE__URL": url},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=60,
    )

    assert result.returncode == 1
    assert result.stdout == (
        "invalid configuration: database.url: Value error, must be a valid database "
        "URL: percent-encode the special characters in it, such as an @ in the "
        "password, or leave the password out and set database.password (1 error)\n"
    )


@pytest.mark.parametrize(
    ("section", "field"),
    [
        pytest.param("auth.token", "signing_key", id="token-signing-key"),
        pytest.param("control", "worker_credential", id="worker-credential"),
        pytest.param("control.tls", "cert_file", id="control-tls-certificate"),
        pytest.param("control.tls", "key_file", id="control-tls-private-key"),
        pytest.param("relay", "credential", id="relay-credential"),
        pytest.param("relay", "base_domain", id="relay-base-domain"),
    ],
)
@pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "whitespace"])
def test_blank_optional_credentials_and_paths_normalize_to_missing(
    monkeypatch: pytest.MonkeyPatch, section: str, field: str, blank: str
) -> None:
    # Compose can interpolate an unset variable as an empty string. The app's
    # required-when-enabled guards must see the same None as a missing value.
    key = "MCD_API_" + section.upper().replace(".", "__") + "__" + field.upper()
    monkeypatch.setenv(key, blank)
    settings = load_settings(config_file=None)
    assert _section_values(settings, section)[field] is None


def test_storage_object_values_load_from_file_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_file = _write_toml(
        tmp_path,
        '[storage]\nbackend = "object"\n'
        '[storage.object]\nendpoint = "https://s3.example:9000"\nbucket = "mcsd"\n',
    )
    monkeypatch.setenv("MCD_API_STORAGE__OBJECT__ACCESS_KEY", "ak")
    monkeypatch.setenv("MCD_API_STORAGE__OBJECT__SECRET_KEY", "sk")
    settings = load_settings(config_file=config_file)
    assert settings.storage.backend == "object"
    assert settings.storage.object.endpoint == "https://s3.example:9000"
    assert settings.storage.object.bucket == "mcsd"
    assert settings.storage.object.access_key == "ak"
    assert settings.storage.object.secret_key == "sk"


def test_relay_values_load_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCD_API_RELAY__ENABLED", "true")
    monkeypatch.setenv("MCD_API_RELAY__CREDENTIAL", "relay-secret")
    monkeypatch.setenv("MCD_API_RELAY__BASE_DOMAIN", "mc.example.com")
    settings = load_settings(config_file=None)
    assert settings.relay.enabled is True
    assert settings.relay.credential == "relay-secret"
    assert settings.relay.base_domain == "mc.example.com"


_SECRET_PATHS = {
    ("database", "url"),
    ("database", "password"),
    ("control", "worker_credential"),
    ("control", "tls", "key_file"),
    ("storage", "object", "access_key"),
    ("storage", "object", "secret_key"),
    ("auth", "token", "signing_key"),
    ("relay", "credential"),
}


def _assert_masked_parity(
    source: dict[str, object], masked: dict[str, object], path: tuple[str, ...] = ()
) -> None:
    assert source.keys() == masked.keys(), path
    for key, value in source.items():
        field_path = (*path, key)
        observed = masked[key]
        if isinstance(value, dict):
            assert isinstance(observed, dict), field_path
            _assert_masked_parity(value, observed, field_path)
        elif field_path in _SECRET_PATHS and value is not None:
            assert observed == "***", field_path
        else:
            assert observed == value, field_path


@pytest.mark.parametrize("with_secrets", [False, True], ids=["unset", "configured"])
def test_masked_dump_recursively_matches_settings(
    monkeypatch: pytest.MonkeyPatch, with_secrets: bool
) -> None:
    monkeypatch.setenv(
        "MCD_API_DATABASE__URL", "postgresql+asyncpg://user:hunter2pw@host/db"
    )
    monkeypatch.delenv("MCD_API_AUTH__TOKEN__SIGNING_KEY", raising=False)
    monkeypatch.setenv("MCD_API_DATABASE__POOL_SIZE", "10")
    monkeypatch.setenv("MCD_API_DATABASE__MAX_OVERFLOW", "20")
    monkeypatch.setenv("MCD_API_STORAGE__OBJECT__ENDPOINT", "https://s3.example:9000")
    monkeypatch.setenv("MCD_API_STORAGE__OBJECT__BUCKET", "mcsd")
    sentinels = ["hunter2pw"]
    if with_secrets:
        secrets = {
            "MCD_API_DATABASE__PASSWORD": "database-password-sentinel",
            "MCD_API_CONTROL__WORKER_CREDENTIAL": "worker-secret-sentinel",
            "MCD_API_CONTROL__TLS__KEY_FILE": "/private/key-sentinel",
            "MCD_API_STORAGE__OBJECT__ACCESS_KEY": "access-key-sentinel",
            "MCD_API_STORAGE__OBJECT__SECRET_KEY": "secret-key-sentinel",
            "MCD_API_AUTH__TOKEN__SIGNING_KEY": "signing-key-sentinel-of-32-bytes!",
            "MCD_API_RELAY__CREDENTIAL": "relay-secret-sentinel",
        }
        for key, value in secrets.items():
            monkeypatch.setenv(key, value)
            sentinels.append(value)
    settings = load_settings(config_file=None)
    dump = settings.masked_dump()
    _assert_masked_parity(settings.model_dump(), dump)
    assert all(sentinel not in repr(dump) for sentinel in sentinels)


def test_reconciler_backoff_max_below_base_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A backoff max below the base would clamp the first retry below its base.
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        "[reconciler]\nbackoff_base_seconds = 60\nbackoff_max_seconds = 30\n",
    )
    with pytest.raises(ValidationError):
        load_settings(config_file=cfg)


def test_reconciler_backoff_max_equal_base_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        "[reconciler]\nbackoff_base_seconds = 600\nbackoff_max_seconds = 600\n",
    )
    settings = load_settings(config_file=cfg)
    assert settings.reconciler.backoff_max_seconds == 600


def test_reconciler_backoff_max_below_slack_floor_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # backoff_max_seconds doubles as the expiry slack that keeps crash-loop
    # damping alive across a slow boot's starting window. A slack below the
    # plausible-boot floor lets a still-diverged server expire and reset its
    # failure count, re-arming the boot-crash loop.
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        "[reconciler]\nbackoff_base_seconds = 30\nbackoff_max_seconds = 599\n",
    )
    with pytest.raises(ValidationError):
        load_settings(config_file=cfg)


def test_reconciler_backoff_max_at_slack_floor_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        "[reconciler]\nbackoff_base_seconds = 30\nbackoff_max_seconds = 600\n",
    )
    settings = load_settings(config_file=cfg)
    assert settings.reconciler.backoff_max_seconds == 600


def test_unknown_key_in_toml_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(tmp_path, "[server]\nbogus_key = 1\n")
    with pytest.raises(ValueError):
        load_settings(config_file=cfg)


def test_an_unknown_key_is_described_on_one_escaped_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A quoted TOML key can hold a line break or a terminal escape; an operator
    # command echoes the key, so it must not start a line or colour the terminal.
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(tmp_path, '[server]\n"a\\nINFO b\\u001b[31m" = 1\n')
    with pytest.raises(ValidationError) as caught:
        load_settings(config_file=cfg)

    assert describe_settings_error(caught.value) == (
        "server.a\\nINFO b\\x1b[31m: Extra inputs are not permitted (1 error)"
    )


@pytest.mark.parametrize("entry", ["cloudflared", "10.0.0.0/33"])
def test_a_trusted_proxy_that_is_not_an_ip_or_cidr_fails_fast(
    monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    # The resolver would skip such an entry on every request, so with no valid entry
    # left every tunnelled client would be counted as the proxy.
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    monkeypatch.setenv("MCD_API_AUTH__PROXY__TRUSTED_PROXIES", json.dumps([entry]))
    with pytest.raises(ValidationError) as caught:
        load_settings(config_file=None)

    assert describe_settings_error(caught.value).startswith(
        "auth.proxy.trusted_proxies: "
    )


@pytest.mark.parametrize("algorithm", ["RS256", "ES256", "PS256", "EdDSA"])
def test_asymmetric_token_algorithm_fails_fast_with_a_clear_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, algorithm: str
) -> None:
    # PyJWT signs these only with the optional ``cryptography`` package, which the API
    # does not ship; admitting one would boot an API whose first token issue raises. The
    # error must say what is accepted and why.
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(tmp_path, f'[auth.token]\nalgorithm = "{algorithm}"\n')
    with pytest.raises(
        ValidationError, match="must be HS256.*asymmetric algorithms are not supported"
    ):
        load_settings(config_file=cfg)


@pytest.mark.parametrize("algorithm", ["hs256", "HS512"])
def test_wrong_symmetric_token_algorithm_does_not_blame_asymmetric_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, algorithm: str
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(tmp_path, f'[auth.token]\nalgorithm = "{algorithm}"\n')
    with pytest.raises(ValidationError, match="must be HS256") as exc_info:
        load_settings(config_file=cfg)
    assert "asymmetric" not in str(exc_info.value)


def test_short_hs256_signing_key_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # CONFIGURATION.md Section 5.3.
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    monkeypatch.setenv("MCD_API_AUTH__TOKEN__SIGNING_KEY", "x" * 31)
    with pytest.raises(ValidationError, match="signing_key"):
        load_settings(config_file=None)


def test_hs256_signing_key_at_32_bytes_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    monkeypatch.setenv("MCD_API_AUTH__TOKEN__SIGNING_KEY", "x" * 32)
    settings = load_settings(config_file=None)
    assert settings.auth.token.signing_key == "x" * 32


# Pairs that pass their individual field bounds but are semantically
# inconsistent (e.g. a min above its max). Each validator names both fields and
# accepts the equal-values boundary where ``<=`` allows it; the access/refresh
# TTL pair is strict (``<``) since equal lifetimes defeat the refresh mechanism.


def test_preset_min_length_above_max_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        '[auth.password]\npolicy = "high"\nmax_length = 8\n',
    )
    with pytest.raises(ValidationError, match="min_length"):
        load_settings(config_file=cfg)


def test_preset_min_length_equal_to_max_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        '[auth.password]\npolicy = "high"\nmax_length = 12\n',
    )
    settings = load_settings(config_file=cfg)
    assert settings.auth.password.policy == "high"
    assert settings.auth.password.max_length == 12


def test_lockout_base_above_max_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        "[auth.brute_force]\nlockout_base_seconds = 1000\nlockout_max_seconds = 900\n",
    )
    with pytest.raises(ValidationError, match="lockout_base_seconds"):
        load_settings(config_file=cfg)


def test_lockout_base_equal_to_max_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        "[auth.brute_force]\nlockout_base_seconds = 900\nlockout_max_seconds = 900\n",
    )
    settings = load_settings(config_file=cfg)
    assert settings.auth.brute_force.lockout_base_seconds == 900
    assert settings.auth.brute_force.lockout_max_seconds == 900


def test_snapshot_min_above_default_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        "[snapshot]\ndefault_interval_seconds = 300\nmin_interval_seconds = 600\n",
    )
    with pytest.raises(ValidationError, match="min_interval_seconds"):
        load_settings(config_file=cfg)


def test_snapshot_min_equal_to_default_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        "[snapshot]\ndefault_interval_seconds = 300\nmin_interval_seconds = 300\n",
    )
    settings = load_settings(config_file=cfg)
    assert settings.snapshot.default_interval_seconds == 300
    assert settings.snapshot.min_interval_seconds == 300


def test_database_pool_below_two_connections_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A lifecycle-locked operation holds the lock on one pooled connection and
    # opens its unit of work on another; a one-connection pool deadlocks it
    # until ``pool_timeout``.
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(tmp_path, "[database]\npool_size = 1\nmax_overflow = 0\n")
    with pytest.raises(ValidationError) as excinfo:
        load_settings(config_file=cfg)
    message = str(excinfo.value)
    assert "database.pool_size" in message
    assert "database.max_overflow" in message
    assert ">= 2" in message


@pytest.mark.parametrize(
    ("pool_size", "max_overflow"),
    [pytest.param(1, 1, id="overflow-second"), pytest.param(2, 0, id="pool-second")],
)
def test_database_pool_of_two_connections_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pool_size: int, max_overflow: int
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        f"[database]\npool_size = {pool_size}\nmax_overflow = {max_overflow}\n",
    )
    settings = load_settings(config_file=cfg)
    assert settings.database.pool_size == pool_size
    assert settings.database.max_overflow == max_overflow


def test_token_access_ttl_not_below_refresh_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        "[auth.token]\naccess_ttl_seconds = 1000\nrefresh_ttl_seconds = 900\n",
    )
    with pytest.raises(ValidationError, match="access_ttl_seconds"):
        load_settings(config_file=cfg)


def test_token_access_ttl_equal_to_refresh_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The refresh token would expire no later than the access token, defeating the
    # refresh mechanism.
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        "[auth.token]\naccess_ttl_seconds = 900\nrefresh_ttl_seconds = 900\n",
    )
    with pytest.raises(ValidationError, match="access_ttl_seconds"):
        load_settings(config_file=cfg)


def test_token_access_ttl_below_refresh_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        "[auth.token]\naccess_ttl_seconds = 900\nrefresh_ttl_seconds = 901\n",
    )
    settings = load_settings(config_file=cfg)
    assert settings.auth.token.access_ttl_seconds == 900
    assert settings.auth.token.refresh_ttl_seconds == 901


def test_ports_start_above_end_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(tmp_path, "[ports]\nrange_start = 30000\nrange_end = 29999\n")
    with pytest.raises(ValidationError, match="range_start"):
        load_settings(config_file=cfg)


def test_ports_start_equal_to_end_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(tmp_path, "[ports]\nrange_start = 25565\nrange_end = 25565\n")
    settings = load_settings(config_file=cfg)
    assert settings.ports.range_start == 25565
    assert settings.ports.range_end == 25565


def test_bedrock_ports_start_above_end_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        "[ports]\nbedrock_range_start = 20000\nbedrock_range_end = 19999\n",
    )
    with pytest.raises(ValidationError, match="bedrock_range_start"):
        load_settings(config_file=cfg)


def test_memory_limit_default_below_floor_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(tmp_path, "[memory_limit]\ndefault_mb = 256\n")
    with pytest.raises(ValidationError):
        load_settings(config_file=cfg)


def test_memory_limit_max_below_floor_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(tmp_path, "[memory_limit]\nmax_mb = 256\n")
    with pytest.raises(ValidationError):
        load_settings(config_file=cfg)


def test_memory_limit_default_above_max_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        "[memory_limit]\ndefault_mb = 8192\nmax_mb = 4096\n",
    )
    with pytest.raises(ValidationError):
        load_settings(config_file=cfg)


def test_memory_limit_default_above_ceiling_without_max_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(tmp_path, "[memory_limit]\ndefault_mb = 1048577\n")
    with pytest.raises(ValidationError):
        load_settings(config_file=cfg)


def test_memory_limit_default_equal_to_max_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(
        tmp_path,
        "[memory_limit]\ndefault_mb = 4096\nmax_mb = 4096\n",
    )
    settings = load_settings(config_file=cfg)
    assert settings.memory_limit.default_mb == 4096
    assert settings.memory_limit.max_mb == 4096


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("server", "public_base_url", "mc.example.com"),
        ("server", "public_base_url", "http//mc.example.com"),
        ("server", "public_base_url", "https://mc.example.com/dashboard"),
        ("server", "public_base_url", "https://mc.example.com:99999"),
        ("server", "data_plane_base_url", "10.0.0.5:8000"),
        ("server", "data_plane_base_url", "api:8000"),
        ("server", "data_plane_base_url", "not a url"),
        ("relay", "base_domain", "*.mc.example.com"),
        ("relay", "base_domain", "https://mc.example.com"),
        ("relay", "base_domain", "mc.example.com:25565"),
        ("control", "worker_credential", "合言葉"),
        ("relay", "credential", "pässwörd"),
    ],
)
def test_an_address_or_credential_that_cannot_work_is_refused_by_name(
    monkeypatch: pytest.MonkeyPatch, section: str, key: str, value: str
) -> None:
    monkeypatch.setenv(f"MCD_API_{section}__{key}".upper(), value)

    with pytest.raises(ValidationError) as excinfo:
        load_settings(None)

    line = describe_settings_error(excinfo.value)
    assert line.startswith(f"{section}.{key}: ")
    if "credential" in key:
        assert value not in line


@pytest.mark.parametrize(
    ("section", "key", "value", "loaded"),
    [
        (
            "server",
            "public_base_url",
            "https://mc.example.com/",
            "https://mc.example.com",
        ),
        ("server", "data_plane_base_url", "http://api:8000", "http://api:8000"),
        (
            "server",
            "data_plane_base_url",
            "http://[fd00::5]:8000",
            "http://[fd00::5]:8000",
        ),
        ("relay", "base_domain", ".mc.example.com", "mc.example.com"),
        ("relay", "base_domain", "MC.Example.com.", "MC.Example.com"),
    ],
)
def test_an_address_loads_as_an_origin_or_a_bare_hostname(
    monkeypatch: pytest.MonkeyPatch,
    section: str,
    key: str,
    value: str,
    loaded: str,
) -> None:
    monkeypatch.setenv(f"MCD_API_{section}__{key}".upper(), value)

    settings = getattr(load_settings(None), section)

    assert getattr(settings, key) == loaded


def test_effective_data_plane_base_url_falls_back_to_public_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A split deployment with no edge proxy sets only public_base_url.
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    monkeypatch.setenv("MCD_API_SERVER__PUBLIC_BASE_URL", "https://api.example.com")
    settings = load_settings(config_file=None)
    assert settings.server.effective_data_plane_base_url == "https://api.example.com"


def test_effective_data_plane_base_url_overrides_public_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A single-host deployment behind a body-size-capped edge proxy (e.g.
    # Cloudflare Tunnel, ~100 MB) sets data_plane_base_url to an internal
    # address so worker-facing snapshot/hydrate transfers bypass the edge.
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    monkeypatch.setenv("MCD_API_SERVER__PUBLIC_BASE_URL", "https://api.example.com")
    monkeypatch.setenv("MCD_API_SERVER__DATA_PLANE_BASE_URL", "http://api:8000")
    settings = load_settings(config_file=None)
    assert settings.server.data_plane_base_url == "http://api:8000"
    assert settings.server.effective_data_plane_base_url == "http://api:8000"


def test_effective_data_plane_base_url_none_when_both_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    settings = load_settings(config_file=None)
    assert settings.server.effective_data_plane_base_url is None


def test_restart_budget_spans_the_stop_leg_and_the_relaunch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A RestartServer is ONE dispatch carrying the graceful stop leg (the stop
    # budget's job: the flush and the stop escalation) followed by the relaunch (what
    # a StartServer dispatch does under the command budget). Its deadline is the
    # sum of the two; either budget alone falls short by the other leg.
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    monkeypatch.setenv("MCD_API_CONTROL__STOP_TIMEOUT_SECONDS", "300")
    monkeypatch.setenv("MCD_API_CONTROL__COMMAND_TIMEOUT_SECONDS", "45")
    settings = load_settings(config_file=None)
    assert settings.control.restart_timeout_seconds == 345


def test_storage_sweep_rejects_unknown_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_DATABASE__URL", "postgresql+asyncpg://u:p@h/db")
    cfg = _write_toml(tmp_path, "[storage_sweep]\nbogus_key = 1\n")
    with pytest.raises(ValueError):
        load_settings(config_file=cfg)
