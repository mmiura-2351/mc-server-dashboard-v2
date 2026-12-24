"""Benchmark: domain value-object validation.

Measures the construction cost of community-context value objects that carry
validation logic: ``Permission``, built on every permission-checked request, and
``CommunityName``, built when a community is created or renamed.

To add a new validation benchmark, add a ``test_bench_<model>`` function
that calls ``benchmark(constructor, *args)``.
"""

from __future__ import annotations

from typing import Any

from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityName,
    Permission,
)


def test_bench_community_name(benchmark: Any) -> None:
    """Construction + whitespace-trim of CommunityName."""
    benchmark(CommunityName, "  My Community  ")


def test_bench_permission(benchmark: Any) -> None:
    """Construction + shape validation of Permission."""
    benchmark(Permission, "server:create")
