"""Every provider hands its use case the real lifecycle lock and finish step.

A use case defaults ``lifecycle_lock`` to :class:`NullLifecycleLock` and
``finish`` / ``finish_restore`` to ``None``, so a provider in ``dependencies.py``
that leaves one out still builds a working use case: one that no longer excludes a
concurrent start, or no longer finishes the steps an interrupted operation owes.
The test finds these use cases by their constructor signatures, resolves each
route provider that yields one through FastAPI on the real app, and names every
such parameter left at its default.
"""

from __future__ import annotations

import inspect
import typing
from collections.abc import Callable, Iterator

from fastapi import Depends
from fastapi.testclient import TestClient

from mc_server_dashboard_api import dependencies
from mc_server_dashboard_api.app import create_app
from mc_server_dashboard_api.servers.domain.lifecycle_lock import NullLifecycleLock
from tests.servers.fakes import FakePluginCacheStore

_FINISH_PARAMS = frozenset({"finish", "finish_restore"})


def _defaulted_params(cls: type) -> list[str]:
    """The constructor parameters of ``cls`` that default to no lock or no finish."""
    try:
        params = inspect.signature(cls).parameters.values()
    except (TypeError, ValueError):  # a builtin type has no signature
        return []
    return [
        p.name
        for p in params
        if isinstance(p.default, NullLifecycleLock)
        or (p.name in _FINISH_PARAMS and p.default is None)
    ]


def _dependencies_functions() -> Iterator[tuple[str, Callable[..., object]]]:
    for name, value in vars(dependencies).items():
        if inspect.isfunction(value) and value.__module__ == dependencies.__name__:
            yield name, value


def _returned_class(function: Callable[..., object]) -> type | None:
    returned = typing.get_type_hints(function).get("return")
    return returned if inspect.isclass(returned) else None


def _route_providers() -> list[Callable[..., object]]:
    """The providers whose use case has such a parameter, or holds one that has.

    A private helper is not a route dependency: the provider that embeds the use
    case the helper builds yields it, as a field of its own use case.
    """
    providers = []
    for name, function in _dependencies_functions():
        returned = _returned_class(function)
        if name.startswith("_") or returned is None:
            continue
        held = typing.get_type_hints(returned).values()
        if _defaulted_params(returned) or any(
            inspect.isclass(field) and _defaulted_params(field) for field in held
        ):
            providers.append(function)
    return providers


def _use_cases_in(result: object) -> Iterator[object]:
    """``result`` if it has such a parameter, and each such use case it holds."""
    if _defaulted_params(type(result)):
        yield result
    for name in inspect.signature(type(result)).parameters:
        value = getattr(result, name)
        if _defaulted_params(type(value)):
            yield from _use_cases_in(value)


def _probe(
    provider: Callable[..., object], yielded: dict[str, object]
) -> Callable[..., None]:
    def probe(use_case: object = Depends(provider)) -> None:
        yielded[provider.__name__] = use_case

    return probe


def test_every_provider_passes_the_real_lock_and_finish() -> None:
    app = create_app()
    # The test app stores on the filesystem, which has no plugin cache, so the
    # plugin providers would answer 503 without this stand-in.
    app.dependency_overrides[dependencies.get_plugin_cache_store] = FakePluginCacheStore
    providers = _route_providers()
    yielded: dict[str, object] = {}
    for provider in providers:
        app.add_api_route(f"/probe/{provider.__name__}", _probe(provider, yielded))

    with TestClient(app) as client:
        for provider in providers:
            assert client.get(f"/probe/{provider.__name__}").status_code == 200

    left_at_default = [
        f"{provider}: {type(use_case).__name__}.{param}"
        for provider, result in yielded.items()
        for use_case in _use_cases_in(result)
        for param in _defaulted_params(type(use_case))
        if getattr(use_case, param) is None
        or isinstance(getattr(use_case, param), NullLifecycleLock)
    ]
    assert left_at_default == []
    # Every such use case a function in dependencies.py builds was checked, so a
    # provider that discovery misses fails here rather than passing unchecked.
    reached = {type(u) for result in yielded.values() for u in _use_cases_in(result)}
    built = {
        returned
        for _, function in _dependencies_functions()
        if (returned := _returned_class(function)) and _defaulted_params(returned)
    }
    assert built - reached == set()
