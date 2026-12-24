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
"""

from __future__ import annotations

from contextlib import ExitStack

from fastapi.testclient import TestClient

_exit_stack: ExitStack | None = None


def bind_exit_stack(stack: ExitStack | None) -> None:
    """Bind (or clear) the per-test ExitStack :func:`enter_client` enters into."""
    global _exit_stack
    _exit_stack = stack


def enter_client(client: TestClient) -> TestClient:
    """Enter ``client``'s context (lifespan startup) into the per-test stack."""
    if _exit_stack is None:
        raise RuntimeError(
            "enter_client() called with no active per-test ExitStack; the "
            "_client_exit_stack autouse fixture (conftest.py) must be active."
        )
    return _exit_stack.enter_context(client)
