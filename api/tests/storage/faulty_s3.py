"""An S3 stub whose calls can be answered with a store outage.

Wraps :func:`fake_s3_factory` so a test can pick, per call, where the store stops
answering — by operation name and by the key the call addresses — and so drive
the production adapters through an outage at an exact step of a multi-call
operation. The injected failure, and the one a call whose answer is lost raises, is
by default the type the real object client raises for a backend 5xx; a test that
sets ``Faults.error`` to ``ObjectStoreUnreachableError`` gets its transport failure
instead.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, aclosing
from typing import Any

from mc_server_dashboard_api.storage.adapters.object_store import (
    S3Client,
    S3ClientFactory,
)
from mc_server_dashboard_api.storage.domain.errors import ObjectStoreUnavailableError
from tests.storage.fake_s3 import FakeS3Store, fake_s3_factory

# (operation name, the key it addresses) -> does the store fail this call?
Fault = Callable[[str, str], bool]


def deletes_a_file(op: str, key: str) -> bool:
    """The delete of a stored object, and not of the empty folder the adapter puts at a
    new file's path and removes again before it stores the file."""

    return op == "delete_object" and not key.endswith("/")


class Faults:
    """The outage switch: a predicate over each S3 call the adapter makes."""

    def __init__(self) -> None:
        self.when: Fault = lambda op, key: False
        # What a failed call, or one whose answer is lost, raises: by default the
        # object client's type for a store that answered with a fault of its own.
        # A test sets another to model a store that gave no answer, or a
        # cancelled call.
        self.error: type[BaseException] = ObjectStoreUnavailableError
        # The calls the store APPLIES and then answers with an outage: a write
        # whose response was lost after it landed.
        self.lose_response: Fault = lambda op, key: False
        # Clients currently inside their ``async with``: what a stream that was
        # opened and not yet closed is still holding. Counted down only once the
        # client's exit has run to completion (see :class:`_FaultyContext`).
        self.open_clients = 0
        # The ``get_object`` bodies (by key) that deliver their first chunk and
        # then never answer again: a read that is PENDING, for a test to
        # disconnect into. ``stalled`` is set once a body has reached that point.
        self.stall_body: Callable[[str], bool] = lambda key: False
        self.stalled = asyncio.Event()
        # Set: every client exit from then on waits for ``exits_released``, a
        # release that does not complete on its own. A waiting exit
        # that is abandoned is never counted down.
        self.exits_hang = False
        self.exits_released = asyncio.Event()

    def always(self) -> None:
        self.when = lambda op, key: True

    def clear(self) -> None:
        self.when = lambda op, key: False
        self.lose_response = lambda op, key: False
        self.error = ObjectStoreUnavailableError


class _FaultyClient:
    """An S3 client that answers a chosen call with the store's outage type."""

    def __init__(self, inner: S3Client, faults: Faults) -> None:
        self._inner = inner
        self._faults = faults

    def __getattr__(self, name: str) -> Callable[..., Awaitable[Any]]:
        method = getattr(self._inner, name)

        async def _call(*args: Any, **kwargs: Any) -> Any:
            key = str(args[0]) if args else ""
            if self._faults.when(name, key):
                raise self._faults.error(f"injected outage: {name}")
            result = await method(*args, **kwargs)
            if self._faults.lose_response(name, key):
                raise self._faults.error(f"injected lost response: {name}")
            if name == "get_object" and self._faults.stall_body(str(args[0])):
                return _stalling(result, self._faults)
            return result

        return _call


async def _stalling(
    body: AsyncGenerator[bytes, None], faults: Faults
) -> AsyncIterator[bytes]:
    """Deliver ``body``'s first chunk, then leave the next read pending forever.

    Closing this stream closes ``body``, as closing a real body does.
    """

    async with aclosing(body):
        yield await anext(body)
        faults.stalled.set()
        await asyncio.Event().wait()


class _FaultyContext(AbstractAsyncContextManager[S3Client]):
    """One client's ``async with``, whose exit AWAITS like a real client's does.

    Releasing a real S3 client is asynchronous. The exit here yields to the event
    loop once before it counts the client as released, so cleanup that is
    cancelled partway — an exit running inside an already-cancelled scope — is
    visible as a client that never got counted down.
    """

    def __init__(
        self, inner: AbstractAsyncContextManager[S3Client], faults: Faults
    ) -> None:
        self._inner = inner
        self._faults = faults

    async def __aenter__(self) -> S3Client:
        client = await self._inner.__aenter__()
        self._faults.open_clients += 1
        return _FaultyClient(client, self._faults)  # type: ignore[return-value]

    async def __aexit__(self, *exc_info: Any) -> bool | None:
        await asyncio.sleep(0)
        if self._faults.exits_hang:
            await self._faults.exits_released.wait()
        suppress = await self._inner.__aexit__(*exc_info)
        self._faults.open_clients -= 1
        return suppress


def faulty_s3_factory(backing: FakeS3Store, faults: Faults) -> S3ClientFactory:
    inner = fake_s3_factory(backing)
    return lambda: _FaultyContext(inner(), faults)
