"""Refuse a request string that cannot be stored or encoded (issue #4520).

PostgreSQL refuses a NUL (U+0000) in a ``text`` column and in a JSON value, and
a lone surrogate (U+D800 to U+DFFF, unpaired) has no UTF-8 encoding at all. A
request string carrying either one used to reach a query or an ``encode`` and
answer 500. :func:`refusing_unstorable_text` refuses it first, with the 422
``validation_error`` every other malformed request gets, for every route: the
route class every router is built with
(:class:`~mc_server_dashboard_api.http_body_limit.RequestBodyLimitRoute`)
wraps its handler in it.

What is checked:

* every query and path parameter value, before the route's dependencies run;
* every key and string value of a JSON body, at any depth, as FastAPI parses
  the body: the route's handler gets a request whose ``json()`` checks what it
  parsed (FastAPI's documented "Custom Request and APIRoute class", which
  relies on FastAPI parsing a JSON body with ``Request.json()``).

A multipart or binary body is never parsed as JSON, so it is never checked: an
upload's bytes, an archive to extract, and an edit's ``content_base64`` (base64
text, which has neither character) pass as before.

Each refusal names the place in its ``loc`` (``["body", "config", "motd"]``,
``["query", "operation"]``); a bad object key is named by the object holding
it. The offending text never appears in the answer: a lone surrogate cannot be
encoded into it either.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Coroutine, Iterable, Iterator, Sequence
from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from mc_server_dashboard_api.http_problem import validation_problem

_Handler = Callable[[Request], Coroutine[Any, Any, Response]]

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")

# A JSON body up to this size is walked on the event loop, a larger one in a
# worker thread. A 64 KiB body of tiny items holds the loop about 5 ms, a 1 MiB
# one about 100 ms. It is also the anonymous body limit, so a login is never
# offloaded.
_WALK_ON_LOOP_MAX_BYTES = 64 * 1024

_NUL = ("string_contains_nul", "String should not contain a NUL character")
# Pydantic's own answer to a lone surrogate in a constrained string.
_SURROGATE = (
    "string_unicode",
    "Input should be a valid string, unable to parse raw data as a unicode string",
)


def _fault(text: str) -> tuple[str, str] | None:
    """The error ``type`` and ``msg`` for ``text``, or ``None`` if it is fine."""

    if "\x00" in text:
        return _NUL
    # ``isascii`` first keeps a long ASCII string, such as an edit's base64
    # content, to one cheap pass.
    if not text.isascii() and _LONE_SURROGATE.search(text):
        return _SURROGATE
    return None


def _refuse(loc: Sequence[str | int], texts: Iterable[str]) -> None:
    for text in texts:
        if (fault := _fault(text)) is not None:
            kind, msg = fault
            raise validation_problem([{"type": kind, "loc": list(loc), "msg": msg}])


def _refuse_in_json(value: Any) -> None:
    # Depth first, over a stack of one iterator per open container: no
    # recursion, so a body nested as deep as ``json.loads`` allows cannot
    # exhaust the stack, and memory grows with the depth, not the size. ``loc``
    # is the place of the item in hand.
    loc: list[str | int] = ["body"]
    stack: list[Iterator[tuple[str | int, Any]]] = []
    item = value
    while True:
        if isinstance(item, str):
            _refuse(loc, (item,))
            loc.pop()
        elif isinstance(item, dict):
            # A key is named by the object holding it.
            _refuse(loc, item)
            stack.append(iter(item.items()))
        elif isinstance(item, list):
            stack.append(enumerate(item))
        else:
            loc.pop()
        while stack:
            entry = next(stack[-1], None)
            if entry is not None:
                key, item = entry
                loc.append(key)
                break
            stack.pop()
            loc.pop()
        else:
            return


def _refuse_in_params(request: Request) -> None:
    for where, params in (
        ("path", request.path_params.items()),
        ("query", request.query_params.multi_items()),
    ):
        for name, value in params:
            if isinstance(value, str):
                _refuse((where, name), (value,))


class _TextCheckedRequest(Request):
    async def json(self) -> Any:
        value = await super().json()
        if len(await self.body()) <= _WALK_ON_LOOP_MAX_BYTES:
            _refuse_in_json(value)
        else:
            # Starlette's thread pool, on which FastAPI already runs every sync
            # dependency; not asyncio's default executor, which the fs Storage
            # and the sweep can fill (issue #1696).
            await run_in_threadpool(_refuse_in_json, value)
        return value


def refusing_unstorable_text(handler: _Handler) -> _Handler:
    """Wrap a route handler so it refuses unstorable request text (module doc)."""

    async def handle(request: Request) -> Response:
        _refuse_in_params(request)
        return await handler(_TextCheckedRequest(request.scope, request.receive))

    return handle
