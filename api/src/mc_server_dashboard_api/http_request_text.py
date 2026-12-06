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
  the body: the route's handler gets a request whose ``json()`` parses the body
  as Starlette's does (``json.loads``) and checks what it parsed (FastAPI's
  documented "Custom Request and APIRoute class", which relies on FastAPI
  parsing a JSON body with ``Request.json()``).

A multipart or binary body is never parsed as JSON, so it is never checked: an
upload's bytes, an archive to extract, and an edit's ``content_base64`` (base64
text, which has neither character) pass as before.

Each refusal names the place in its ``loc`` (``["body", "config", "motd"]``,
``["query", "operation"]``); a bad object key is named by the object holding
it. The offending text never appears in the answer: a lone surrogate cannot be
encoded into it either.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Coroutine, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from mc_server_dashboard_api.http_problem import validation_problem

_Handler = Callable[[Request], Coroutine[Any, Any, Response]]

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")

# The thread a large JSON body is parsed and walked on (issue #4572). A pool of
# its own, as the password KDF's is (issue #1696), so a storm of large bodies
# queues only behind itself: asyncio's default executor runs the fs Storage and
# the sweep, and anyio's limiter every route's sync dependencies, a login's
# included. One thread, so the storm cannot take more of the GIL than one body
# does. The parse holds the GIL throughout, so the loop still waits out the
# parse in hand, but it runs between two bodies rather than behind all of them.
_WALK_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="request-text")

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


def _parse_checked(body: bytes) -> Any:
    value = json.loads(body)
    _refuse_in_json(value)
    return value


class _TextCheckedRequest(Request):
    def __init__(self, request: Request, on_loop_max_bytes: int) -> None:
        super().__init__(request.scope, request.receive)
        self._on_loop_max_bytes = on_loop_max_bytes

    async def json(self) -> Any:
        body = await self.body()
        if len(body) <= self._on_loop_max_bytes:
            return _parse_checked(body)
        return await asyncio.get_running_loop().run_in_executor(
            _WALK_EXECUTOR, _parse_checked, body
        )


def refusing_unstorable_text(handler: _Handler, *, on_loop_max_bytes: int) -> _Handler:
    """Wrap a route handler so it refuses unstorable request text (module doc).

    A JSON body of up to ``on_loop_max_bytes`` is parsed and walked on the event
    loop, a larger one on :data:`_WALK_EXECUTOR`.
    """

    async def handle(request: Request) -> Response:
        _refuse_in_params(request)
        return await handler(_TextCheckedRequest(request, on_loop_max_bytes))

    return handle
