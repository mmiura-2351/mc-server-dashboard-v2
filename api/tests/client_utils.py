"""Per-test lifespan management for endpoint ``TestClient`` s.

``enter_client`` enters the client's context (running lifespan *startup*) into a
per-test :class:`~contextlib.ExitStack` owned by the ``_client_exit_stack`` autouse
fixture in ``conftest.py``. The client's ``__exit__`` (lifespan shutdown) then runs when
that stack closes at test teardown, AFTER the test body, so requests execute inside the
lifespan window. A generator helper that yields a client from ``with TestClient(app):``
and is advanced with ``next()`` does not do that: CPython finalizes the unreferenced
generator at once, and the shutdown runs before the first request.

The ExitStack is bound as a module global so ``_client`` helpers can stay plain
functions that take per-call arguments, rather than pytest fixtures.

``enter_client`` and ``app_lifespan`` start the lifespan with
``app.dependency_overrides`` emptied, and put the same dict back before the first
request. At startup FastAPI walks every route's dependency tree, and while any override
is set it re-introspects each dependency on the way, which is most of the CPU an
endpoint test spends. The walk calls only dependencies scoped ``"lifespan"``, and
neither the app nor an override here declares one, so the startup does the same work
either way.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, contextmanager
from typing import cast

from fastapi import FastAPI
from fastapi.testclient import TestClient

_exit_stack: ExitStack | None = None


def bind_exit_stack(stack: ExitStack | None) -> None:
    """Bind (or clear) the per-test ExitStack :func:`enter_client` enters into."""
    global _exit_stack
    _exit_stack = stack


@contextmanager
def _overrides_set_aside(app: FastAPI) -> Iterator[None]:
    """Empty ``app.dependency_overrides`` in the block, then put the same dict back."""
    overrides = app.dependency_overrides
    app.dependency_overrides = {}
    try:
        yield
    finally:
        app.dependency_overrides = overrides


def enter_client(client: TestClient) -> TestClient:
    """Enter ``client``'s context (lifespan startup) into the per-test stack."""
    if _exit_stack is None:
        raise RuntimeError(
            "enter_client() called with no active per-test ExitStack; the "
            "_client_exit_stack autouse fixture (conftest.py) must be active."
        )
    with _overrides_set_aside(cast(FastAPI, client.app)):
        return _exit_stack.enter_context(client)


@asynccontextmanager
async def app_lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Run ``app``'s lifespan around the block, for a test that calls the app itself."""
    async with AsyncExitStack() as stack:
        with _overrides_set_aside(app):
            await stack.enter_async_context(app.router.lifespan_context(app))
        yield
