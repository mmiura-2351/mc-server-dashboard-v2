"""Unit tests for the pure config-bounds validator."""

from __future__ import annotations

import pytest

from mc_server_dashboard_api.servers.domain.config_bounds import (
    MAX_CONFIG_BYTES,
    MAX_CONFIG_DEPTH,
    ConfigInvalidShapeError,
    ConfigNullValueError,
    ConfigTooLargeError,
    validate_config,
)
from mc_server_dashboard_api.servers.domain.memory_limit import (
    MEMORY_LIMIT_CEILING_MB,
    MEMORY_LIMIT_CONFIG_KEY,
)


def test_flat_config_passes_unchanged() -> None:
    config = {"motd": "hi", "max-players": 20}
    assert validate_config(config) is config


@pytest.mark.parametrize(
    ("sent", "stored"),
    [
        (1234567890123456789, "1234567890123456789"),
        (-4172144997902289642, "-4172144997902289642"),
        ("1.0", "1.0"),
        (True, True),
    ],
)
def test_a_level_seed_sent_as_a_number_is_kept_as_its_digits(
    sent: object, stored: object
) -> None:
    assert validate_config({"level-seed": sent, "max-players": 20}) == {
        "level-seed": stored,
        "max-players": 20,
    }


def test_non_object_top_level_is_invalid_shape() -> None:
    for value in (["a"], "x", 1, None):
        with pytest.raises(ConfigInvalidShapeError):
            validate_config(value)


def test_at_depth_cap_passes() -> None:
    # ``{"leaf": 1}`` is depth 2; wrapping MAX_CONFIG_DEPTH - 2 times lands on the
    # cap exactly.
    node: dict[str, object] = {"leaf": 1}
    for _ in range(MAX_CONFIG_DEPTH - 2):
        node = {"nested": node}
    assert validate_config(node) is node


def test_beyond_depth_cap_is_invalid_shape() -> None:
    node: dict[str, object] = {"leaf": 1}
    for _ in range(MAX_CONFIG_DEPTH - 1):
        node = {"nested": node}
    with pytest.raises(ConfigInvalidShapeError):
        validate_config(node)


def test_at_size_bound_passes() -> None:
    # One key whose value pads the serialization to exactly the ceiling, with
    # the widest memory limit counted in.
    widest = f', "{MEMORY_LIMIT_CONFIG_KEY}": {MEMORY_LIMIT_CEILING_MB}'
    overhead = len('{"k": ""}') + len(widest)
    value = "a" * (MAX_CONFIG_BYTES - overhead)
    config = {"k": value}
    assert validate_config(config) is config


def test_over_size_bound_is_too_large() -> None:
    value = "a" * (MAX_CONFIG_BYTES + 1)
    with pytest.raises(ConfigTooLargeError):
        validate_config({"k": value})


def test_top_level_null_value_is_rejected() -> None:
    with pytest.raises(ConfigNullValueError):
        validate_config({"motd": None})


def test_nested_null_value_is_rejected() -> None:
    with pytest.raises(ConfigNullValueError):
        validate_config({"outer": {"inner": None}})


def test_null_inside_list_is_rejected() -> None:
    with pytest.raises(ConfigNullValueError):
        validate_config({"items": [1, None]})


def test_astral_character_passes() -> None:
    # Non-BMP text is acceptable: an emoji encodes to UTF-8 fine.
    config = {"motd": "\U0001f600"}
    assert validate_config(config) is config
