"""Tests for the request-body size limit (issue #3363).

Nothing in front of a route bounded how much request body it would read: uvicorn
has no limit, and the routes' own caps apply only once the whole body has been
buffered (JSON) or spooled to disk (multipart). ``RequestBodyLimitMiddleware``
bounds what a route can read; these tests pin

- the mechanism, on a small app: the default and a per-route override, exactly at
  the limit and one byte past it, refused by ``Content-Length`` before a byte is
  read and by streamed size as soon as the count crosses the limit;
- the wiring, on the real app: the limit every body-accepting route ends up with
  (the inventory), and that the refusal is an ordinary problem response carrying
  the headers every other response does.

The requests are driven as raw ASGI calls where the point is how much of the body
the app *consumed*, which no HTTP client reports.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import re
import threading
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI, Request, UploadFile
from pydantic import BaseModel
from starlette.responses import StreamingResponse
from starlette.types import Message

import mc_server_dashboard_api
from mc_server_dashboard_api import http_body_limit
from mc_server_dashboard_api.community.domain.permission_checker import (
    MembershipVisibility,
    PermissionChecker,
)
from mc_server_dashboard_api.dependencies import (
    get_current_user,
    get_membership_visibility,
    get_permission_checker,
)
from mc_server_dashboard_api.http_body_limit import (
    ANONYMOUS_MAX_REQUEST_BODY_BYTES,
    DEFAULT_MAX_REQUEST_BODY_BYTES,
    EARLY_ANSWER_DISCARD_BYTES,
    MULTIPART_OVERHEAD_BYTES,
    STATE_ATTRIBUTE,
    RequestBodyLimitMiddleware,
    RequestBodyLimitRoute,
    request_body_limit,
)
from mc_server_dashboard_api.http_problem import install_problem_handlers
from mc_server_dashboard_api.servers.api.files import (
    MAX_EDIT_BASE64_CHARS,
    MAX_WRITE_BODY_BYTES,
)
from mc_server_dashboard_api.servers.application.backups import (
    MAX_BACKUP_UPLOAD_BYTES,
)
from mc_server_dashboard_api.servers.application.export_import import (
    MAX_IMPORT_UPLOAD_BYTES,
)
from mc_server_dashboard_api.servers.application.files import (
    MAX_EDIT_BYTES,
    MAX_UPLOAD_BYTES,
)
from mc_server_dashboard_api.servers.application.plugins import MAX_PLUGIN_BYTES
from mc_server_dashboard_api.servers.application.resource_packs import (
    MAX_RESOURCE_PACK_BYTES,
)
from tests.identity.fakes import make_user

_CHUNK = 64 * 1024


class _Result:
    def __init__(self) -> None:
        self.status = 0
        self.headers: dict[str, str] = {}
        self.body = b""
        # Body bytes the app pulled out of ``receive`` -- what it could have held.
        self.consumed = 0
        # The request scope, as the app left it.
        self.scope: dict[str, Any] = {}

    def json(self) -> Any:
        return json.loads(self.body)


async def _request(
    app: Any,
    method: str,
    path: str,
    chunks: Iterator[bytes],
    *,
    headers: dict[str, str] | None = None,
    query: str = "",
    client_left: bool = False,
) -> _Result:
    """Run one request through ``app`` as a raw ASGI call, feeding ``chunks`` lazily.

    With ``client_left`` the client is gone before any of the body came.
    """

    result = _Result()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [
            (name.lower().encode(), value.encode())
            for name, value in (headers or {}).items()
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }
    done = client_left

    async def receive() -> Message:
        nonlocal done
        if done:
            return {"type": "http.disconnect"}
        chunk = next(chunks, None)
        if chunk is None:
            done = True
            return {"type": "http.request", "body": b"", "more_body": False}
        result.consumed += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": True}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            result.status = message["status"]
            result.headers = {
                name.decode(): value.decode() for name, value in message["headers"]
            }
        elif message["type"] == "http.response.body":
            result.body += message.get("body", b"")

    await app(scope, receive, send)
    result.scope = scope
    return result


def _endless() -> Iterator[bytes]:
    """A body far larger than any limit under test: only a limit stops the read.

    It gives out at 64 MiB with a failure rather than running on, so a missing
    limit is a red test and not a process that eats the host's memory.
    """

    for _ in range(64 * 1024 * 1024 // _CHUNK):
        yield b"x" * _CHUNK
    raise AssertionError("the app read 64 MiB of a body it should have refused")


def _exactly(size: int) -> Iterator[bytes]:
    whole, rest = divmod(size, _CHUNK)
    for _ in range(whole):
        yield b"x" * _CHUNK
    if rest:
        yield b"x" * rest


def _problem(reason: str) -> dict[str, object]:
    return {
        "type": f"urn:mcsd:error:{reason}",
        "title": "Content Too Large",
        "status": 413,
        "reason": reason,
    }


# --- the mechanism ----------------------------------------------------------

_OVERRIDE = 3 * DEFAULT_MAX_REQUEST_BODY_BYTES


class _Echo(BaseModel):
    value: str


async def _credentialled(_request: Request) -> bool:
    # Every request here carries a credential: these are the route limits, which
    # the anonymous limit only lowers (test_http_body_credential.py).
    return True


def _small_app() -> FastAPI:
    app = FastAPI()
    app.router.route_class = RequestBodyLimitRoute
    install_problem_handlers(app)
    app.add_middleware(RequestBodyLimitMiddleware, credentialled=_credentialled)

    @app.post("/default")
    async def default(request: Request) -> dict[str, int]:
        return {"read": len(await request.body())}

    @app.post("/override")
    @request_body_limit(_OVERRIDE, reason="file_too_large")
    async def override(request: Request) -> dict[str, int]:
        return {"read": len(await request.body())}

    @app.post("/json")
    async def parsed(body: _Echo) -> dict[str, int]:
        return {"read": len(body.value)}

    @app.post("/multipart")
    @request_body_limit(_OVERRIDE, reason="too_large")
    async def multipart(file: UploadFile) -> dict[str, int]:
        return {"read": len(await file.read())}

    @app.get("/ignores-body")
    async def ignores_body() -> StreamingResponse:
        async def content() -> Any:
            yield b"ok"

        return StreamingResponse(content())

    @app.get("/plain")
    async def plain() -> dict[str, bool]:
        return {"ok": True}

    @app.delete("/plain")
    async def remove() -> dict[str, bool]:
        return {"ok": True}

    return app


@pytest.mark.parametrize(
    ("path", "limit"),
    [("/default", DEFAULT_MAX_REQUEST_BODY_BYTES), ("/override", _OVERRIDE)],
)
async def test_a_body_of_exactly_the_limit_is_read_whole(path: str, limit: int) -> None:
    result = await _request(_small_app(), "POST", path, _exactly(limit))

    assert result.status == 200
    assert result.json() == {"read": limit}


@pytest.mark.parametrize(
    ("path", "limit", "reason"),
    [
        ("/default", DEFAULT_MAX_REQUEST_BODY_BYTES, "request_too_large"),
        ("/override", _OVERRIDE, "file_too_large"),
    ],
)
async def test_one_byte_past_the_limit_is_413(
    path: str, limit: int, reason: str
) -> None:
    result = await _request(_small_app(), "POST", path, _exactly(limit + 1))

    assert result.status == 413
    assert result.headers["content-type"] == "application/problem+json"
    assert result.json() == _problem(reason)


async def test_a_streamed_body_is_cut_off_as_the_count_crosses_the_limit() -> None:
    # No Content-Length (a chunked upload), and a body that would never end: the
    # route stops reading within one chunk of its limit instead of buffering it.
    result = await _request(_small_app(), "POST", "/default", _endless())

    assert result.status == 413
    assert result.json() == _problem("request_too_large")
    assert result.consumed <= DEFAULT_MAX_REQUEST_BODY_BYTES + _CHUNK


async def test_a_declared_length_past_the_limit_is_refused_unread() -> None:
    result = await _request(
        _small_app(),
        "POST",
        "/default",
        _endless(),
        headers={"content-length": str(EARLY_ANSWER_DISCARD_BYTES + 1)},
    )

    assert result.status == 413
    assert result.json() == _problem("request_too_large")
    assert result.consumed == 0


async def test_a_declared_length_of_exactly_the_limit_is_read() -> None:
    result = await _request(
        _small_app(),
        "POST",
        "/default",
        _exactly(DEFAULT_MAX_REQUEST_BODY_BYTES),
        headers={"content-length": str(DEFAULT_MAX_REQUEST_BODY_BYTES)},
    )

    assert result.status == 200
    assert result.json() == {"read": DEFAULT_MAX_REQUEST_BODY_BYTES}


async def test_a_body_that_under_declares_its_length_is_still_counted() -> None:
    result = await _request(
        _small_app(),
        "POST",
        "/default",
        _endless(),
        headers={"content-length": "10"},
    )

    assert result.status == 413
    assert result.consumed <= DEFAULT_MAX_REQUEST_BODY_BYTES + _CHUNK


async def test_a_json_body_past_the_limit_is_413_not_a_parse_error() -> None:
    # FastAPI reads a declared body itself and turns a failure to do so into a
    # 400; the limit's refusal has to come through that as the 413 it is.
    body = json.dumps({"value": "x" * DEFAULT_MAX_REQUEST_BODY_BYTES}).encode()
    result = await _request(
        _small_app(),
        "POST",
        "/json",
        iter([body]),
        headers={"content-type": "application/json"},
    )

    assert result.status == 413
    assert result.json() == _problem("request_too_large")


async def test_a_json_body_past_the_anonymous_limit_is_parsed_off_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A storm of large bodies parsed on the loop held every other request, a
    # login included, for seconds (issue #4572): the route class parses a body
    # past the anonymous limit on the request-text thread instead.
    parsed_on: list[str] = []
    loads = json.loads

    def recording_loads(text: Any, *args: Any, **kwargs: Any) -> Any:
        if len(text) > ANONYMOUS_MAX_REQUEST_BODY_BYTES:
            parsed_on.append(threading.current_thread().name)
        return loads(text, *args, **kwargs)

    monkeypatch.setattr(json, "loads", recording_loads)
    body = json.dumps({"value": "x" * ANONYMOUS_MAX_REQUEST_BODY_BYTES}).encode()
    result = await _request(
        _small_app(),
        "POST",
        "/json",
        iter([body]),
        headers={"content-type": "application/json"},
    )

    assert result.status == 200
    assert parsed_on == ["request-text_0"]


def _multipart(size: int) -> tuple[dict[str, str], Iterator[bytes]]:
    head = (
        b"--b\r\n"
        b'Content-Disposition: form-data; name="file"; filename="f.bin"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n"
    )
    tail = b"\r\n--b--\r\n"

    def chunks() -> Iterator[bytes]:
        yield head
        yield from _exactly(size)
        yield tail

    return {"content-type": "multipart/form-data; boundary=b"}, chunks()


async def test_a_multipart_upload_within_its_limit_is_parsed() -> None:
    headers, chunks = _multipart(_OVERRIDE - 1024)

    result = await _request(_small_app(), "POST", "/multipart", chunks, headers=headers)

    assert result.status == 200
    assert result.json() == {"read": _OVERRIDE - 1024}


async def test_a_multipart_upload_past_its_limit_stops_being_spooled() -> None:
    headers, _ = _multipart(0)
    head = (
        b'--b\r\nContent-Disposition: form-data; name="file"; filename="f.bin"\r\n\r\n'
    )

    def chunks() -> Iterator[bytes]:
        yield head
        yield from _endless()

    result = await _request(
        _small_app(), "POST", "/multipart", chunks(), headers=headers
    )

    assert result.status == 413
    assert result.json() == _problem("too_large")
    assert result.consumed <= _OVERRIDE + _CHUNK


# --- an answer given before the body was read through --------------------------
#
# A refusal -- over-size, or the route's own answer given before it read its
# body (issue #3365) -- leaves the rest of the body unread, with the client
# possibly still sending it. Either the rest is small enough to read and drop,
# so the client finishes and sees the answer on a connection that stays usable,
# or the answer says the connection is closing and nothing more is read.

_REST = 4 * DEFAULT_MAX_REQUEST_BODY_BYTES


async def test_a_refusal_drops_the_rest_of_a_small_body() -> None:
    result = await _request(
        _small_app(),
        "POST",
        "/default",
        _endless(),
        headers={"content-length": str(_REST)},
    )

    assert result.status == 413
    assert result.json() == _problem("request_too_large")
    # Read to its declared end and no further; none of it reached the route.
    assert _REST <= result.consumed < _REST + _CHUNK
    assert "connection" not in result.headers


async def test_a_refusal_closes_rather_than_read_a_large_rest() -> None:
    result = await _request(
        _small_app(),
        "POST",
        "/default",
        _endless(),
        headers={"content-length": str(EARLY_ANSWER_DISCARD_BYTES + 1)},
    )

    assert result.status == 413
    assert result.consumed == 0
    assert result.headers["connection"] == "close"


async def test_a_refusal_closes_when_the_rest_has_no_declared_end() -> None:
    result = await _request(
        _small_app(),
        "POST",
        "/default",
        _endless(),
        headers={"transfer-encoding": "chunked"},
    )

    assert result.status == 413
    assert result.consumed <= DEFAULT_MAX_REQUEST_BODY_BYTES + _CHUNK
    assert result.headers["connection"] == "close"


async def test_a_refusal_does_not_invite_a_body_the_client_is_holding_back() -> None:
    # ``Expect: 100-continue``: the client sends its body only once the server
    # asks for it, and the first read is what asks.
    result = await _request(
        _small_app(),
        "POST",
        "/default",
        _endless(),
        headers={
            "content-length": str(DEFAULT_MAX_REQUEST_BODY_BYTES + 1),
            "expect": "100-continue",
        },
    )

    assert result.status == 413
    assert result.consumed == 0
    assert result.headers["connection"] == "close"


async def test_a_refusal_stops_waiting_for_a_rest_that_does_not_come(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(http_body_limit, "EARLY_ANSWER_DISCARD_SECONDS", 0.05)
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/default",
        "raw_path": b"/default",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"content-length", str(_REST).encode())],
    }
    start: dict[str, Any] = {}

    async def receive() -> Message:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            start.update(message)

    await _small_app()(scope, receive, send)

    assert start["status"] == 413
    assert (b"connection", b"close") in start["headers"]


async def test_a_body_read_through_is_answered_as_before() -> None:
    result = await _request(
        _small_app(),
        "POST",
        "/default",
        _exactly(1024),
        headers={"content-length": "1024"},
    )

    assert result.status == 200
    assert result.consumed == 1024
    assert "connection" not in result.headers


class _Server(uvicorn.Server):
    """A uvicorn server that leaves the test process's signal handlers alone."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


@contextlib.asynccontextmanager
async def _served(app: Any) -> AsyncIterator[int]:
    """Serve ``app`` with the production server on a loopback port of the OS's choice.

    What a client receives when the server answers before it has read the body
    is decided by the server's socket handling, which no in-process ASGI call
    shows.
    """

    server = _Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            http="h11",
            ws="none",
            lifespan="off",
            log_config=None,
            # Long, so a connection that closes soon after an answer was closed
            # by the answer and not by idling out.
            timeout_keep_alive=60,
        )
    )
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.01)
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        await task


async def test_a_client_that_closes_after_its_request_receives_the_refusal() -> None:
    # The lost 413 of the issue: a ``Connection: close`` client still writing
    # its body when the server answered and closed was reset, and never saw the
    # answer. The rest of this body is within what the server reads and drops.
    async with _served(_small_app()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"POST /default HTTP/1.1\r\nHost: t\r\nConnection: close\r\n"
            + f"Content-Length: {_REST}\r\n\r\n".encode()
        )
        for _ in range(_REST // _CHUNK):
            writer.write(b"x" * _CHUNK)
            await writer.drain()

        response = await asyncio.wait_for(reader.read(), timeout=10)
        writer.close()

    head, _, body = response.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 413 ")
    assert json.loads(body) == _problem("request_too_large")


async def test_a_refusal_of_a_large_declared_body_closes_the_connection() -> None:
    # The connection used to stay open for as long as the client took to send
    # the length it had declared, all of it read and thrown away.
    async with _served(_small_app()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"POST /default HTTP/1.1\r\nHost: t\r\n"
            + f"Content-Length: {EARLY_ANSWER_DISCARD_BYTES + 1}\r\n\r\n".encode()
        )
        await writer.drain()

        # To end of stream: the server closed, with none of the body sent.
        response = await asyncio.wait_for(reader.read(), timeout=10)
        writer.close()

    head, _, body = response.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 413 ")
    assert b"\r\nconnection: close" in head.lower()
    assert json.loads(body) == _problem("request_too_large")


# --- framing: a transfer-encoded body has no declared length ---------------------
#
# The server frames a request that carries ``Transfer-Encoding`` as chunked
# whatever ``Content-Length`` it also carries (h11 lets the former win), so that
# length says nothing about the body and is not believed anywhere.

_BOTH = {"transfer-encoding": "chunked", "content-length": "0"}


async def test_a_length_beside_a_transfer_encoding_does_not_end_the_body() -> None:
    result = await _request(_small_app(), "POST", "/default", _endless(), headers=_BOTH)

    assert result.status == 413
    assert result.consumed <= DEFAULT_MAX_REQUEST_BODY_BYTES + _CHUNK
    assert result.headers["connection"] == "close"


async def test_a_length_beside_a_transfer_encoding_does_not_refuse_the_body() -> None:
    result = await _request(
        _small_app(),
        "POST",
        "/default",
        iter([b"x"]),
        headers={
            "transfer-encoding": "chunked",
            "content-length": str(2 * DEFAULT_MAX_REQUEST_BODY_BYTES),
        },
    )

    assert result.status == 200
    assert result.json() == {"read": 1}


# --- every method: a body nobody reads -----------------------------------------
#
# GET, HEAD and OPTIONS can carry a body too. No route reads one, but a
# streaming download watches ``receive`` for the client going away for as long
# as it streams, and that watch reads and drops whatever body comes. So a body
# on them is refused before any route runs, and the connection closes. A declared
# length refuses it unread; a chunked body is read up to its first bytes, because
# it may be empty: a proxy in front can send a bodiless GET that way. One with no
# body, which is all ordinary traffic, is untouched.

_UNREAD = [
    ("GET", "/plain", 200),
    ("GET", "/ignores-body", 200),
    ("HEAD", "/plain", 405),
    ("OPTIONS", "/plain", 405),
    ("GET", "/no-such-route", 404),
]
_LARGE = {"content-length": str(EARLY_ANSWER_DISCARD_BYTES + 1)}
_SMALL = {"content-length": "1024"}
_CHUNKED_BODY = {"transfer-encoding": "chunked"}


@pytest.mark.parametrize(("method", "path"), [(m, p) for m, p, _ in _UNREAD])
@pytest.mark.parametrize("headers", [_LARGE, _SMALL, _CHUNKED_BODY, _BOTH])
async def test_a_body_on_a_method_that_reads_none_is_refused(
    method: str, path: str, headers: dict[str, str]
) -> None:
    result = await _request(_small_app(), method, path, _endless(), headers=headers)

    assert result.status == 413
    assert result.json() == _problem("request_too_large")
    assert result.headers["connection"] == "close"
    assert result.consumed == (_CHUNK if "transfer-encoding" in headers else 0)


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("DELETE", "/plain", 200),
        ("POST", "/no-such-route", 404),
        ("POST", "/plain", 405),
    ],
)
@pytest.mark.parametrize(
    ("headers", "closes"),
    [(_LARGE, True), (_CHUNKED_BODY, True), (_BOTH, True), (_SMALL, False)],
)
async def test_an_unread_body_meets_the_policy_whatever_route_answered(
    method: str, path: str, status: int, headers: dict[str, str], closes: bool
) -> None:
    # A route that declares no body, and a request no route matched at all.
    result = await _request(_small_app(), method, path, _endless(), headers=headers)

    assert result.status == status
    assert ("connection" in result.headers) == closes
    if closes:
        assert result.consumed == 0
    else:
        assert 1024 <= result.consumed < 1024 + _CHUNK


@pytest.mark.parametrize(("method", "path", "status"), _UNREAD)
@pytest.mark.parametrize(
    ("headers", "chunks"),
    [({}, []), (_CHUNKED_BODY, []), (_CHUNKED_BODY, [b""])],
    ids=["no-framing", "empty-chunked", "empty-chunked-in-two-messages"],
)
async def test_a_request_without_a_body_is_answered_as_before(
    method: str, path: str, status: int, headers: dict[str, str], chunks: list[bytes]
) -> None:
    result = await _request(_small_app(), method, path, iter(chunks), headers=headers)

    assert result.status == status
    if path == "/ignores-body":
        assert result.body == b"ok"
    assert "connection" not in result.headers
    assert result.consumed == 0 or path == "/ignores-body"


async def test_a_client_that_leaves_before_its_chunked_body_comes_is_no_error() -> None:
    # As in the real app, a ``BaseHTTPMiddleware`` layer outside the limit: it
    # raises "No response returned." when a stream ends before it has started.
    app = _small_app()

    @app.middleware("http")
    async def layer(request: Request, call_next: Any) -> Any:
        return await call_next(request)

    result = await _request(
        app, "GET", "/ignores-body", iter([]), headers=_CHUNKED_BODY, client_left=True
    )

    assert result.status == 200


async def test_a_request_without_a_body_costs_no_read_and_no_timer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The hot path: nearly every request is a GET with no body. Its answer is
    # sent without asking for a body that is not there and without arming the
    # discard deadline for it.
    def no_timer(*_: object) -> None:
        raise AssertionError("a deadline was armed for a request with no body")

    monkeypatch.setattr(asyncio, "timeout", no_timer)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/plain",
        "raw_path": b"/plain",
        "query_string": b"",
        "root_path": "",
        "headers": [],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }
    start: dict[str, Any] = {}

    async def receive() -> Message:
        raise AssertionError("a body was asked for on a request with none")

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            start.update(message)

    await _small_app()(scope, receive, send)

    assert start["status"] == 200
    assert b"connection" not in dict(start["headers"])


async def test_a_stream_ends_when_its_client_leaves() -> None:
    app = _small_app()
    started = asyncio.Event()
    stopped = asyncio.Event()

    @app.get("/endless")
    async def endless() -> StreamingResponse:
        async def content() -> Any:
            try:
                while True:
                    started.set()
                    yield b"x"
                    await asyncio.sleep(0.01)
            finally:
                stopped.set()

        return StreamingResponse(content())

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/endless",
        "raw_path": b"/endless",
        "query_string": b"",
        "root_path": "",
        "headers": [],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }
    body = iter([{"type": "http.request", "body": b"", "more_body": False}])

    async def receive() -> Message:
        message = next(body, None)
        if message is not None:
            return message
        await started.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        pass

    await asyncio.wait_for(app(scope, receive, send), timeout=5)

    assert stopped.is_set()


async def _exchange(port: int, request: bytes) -> tuple[bytes, bytes]:
    """Send ``request`` and read to the end of the stream: (head, body)."""

    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request)
    await writer.drain()
    # To end of stream: the server closed the connection, with no body sent.
    response = await asyncio.wait_for(reader.read(), timeout=5)
    writer.close()
    head, _, body = response.partition(b"\r\n\r\n")
    return head, body


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", "/plain"), ("GET", "/ignores-body"), ("OPTIONS", "/plain")],
)
async def test_a_large_body_declared_on_a_bodiless_method_closes_the_connection(
    method: str, path: str
) -> None:
    # The round-1 review's probes: these used to leave the connection open for
    # as long as the client took over the 16 MiB + 1 it had declared.
    async with _served(_small_app()) as port:
        head, _ = await _exchange(
            port,
            f"{method} {path} HTTP/1.1\r\nHost: t\r\n".encode()
            + f"Content-Length: {EARLY_ANSWER_DISCARD_BYTES + 1}\r\n\r\n".encode(),
        )

    assert head.startswith(b"HTTP/1.1 413 ")
    assert b"\r\nconnection: close" in head.lower()


async def test_a_chunked_body_with_a_length_beside_it_closes_the_connection() -> None:
    # The round-1 review's probe: ``Content-Length: 0`` beside the transfer
    # encoding was believed, so the refusal neither closed nor timed out.
    async with _served(_small_app()) as port:
        head, body = await _exchange(
            port,
            b"POST /no-such-route HTTP/1.1\r\nHost: t\r\n"
            b"Transfer-Encoding: chunked\r\nContent-Length: 0\r\n\r\n1\r\nx\r\n",
        )

    assert head.startswith(b"HTTP/1.1 404 ")
    assert b"\r\nconnection: close" in head.lower()


def test_a_limit_must_be_positive() -> None:
    with pytest.raises(ValueError, match="positive"):
        request_body_limit(0)


# --- the wiring: every body-accepting route's limit ---------------------------

# The routes whose limit is not the default, as (method, path) -> (bytes, reason,
# upload). Each is the route's own cap plus what its envelope adds, so the route's
# own check still decides at the cap; the limit only stops a body far past it from
# being buffered or spooled first. The six multipart upload routes are uploads,
# whose refusals are logged (issue #3365).
_API = "/api/communities/{community_id}/servers"
_UPLOAD_LIMIT = MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES
_IMPORT_LIMIT = MAX_IMPORT_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES
_EXPECTED_OVERRIDES: dict[tuple[str, str], tuple[int, str, bool]] = {
    ("PUT", f"{_API}/{{server_id}}/files"): (
        MAX_WRITE_BODY_BYTES,
        "file_too_large",
        False,
    ),
    ("POST", f"{_API}/{{server_id}}/files/upload"): (
        _UPLOAD_LIMIT,
        "file_too_large",
        True,
    ),
    ("POST", f"{_API}/import"): (_IMPORT_LIMIT, "file_too_large", True),
    ("POST", f"{_API}/modpack"): (_UPLOAD_LIMIT, "file_too_large", True),
    ("POST", f"{_API}/{{server_id}}/backups/upload"): (
        MAX_BACKUP_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES,
        "too_large",
        True,
    ),
    ("POST", f"{_API}/{{server_id}}/plugins"): (
        MAX_PLUGIN_BYTES + MULTIPART_OVERHEAD_BYTES,
        "file_too_large",
        True,
    ),
    ("POST", "/api/resource-packs"): (
        MAX_RESOURCE_PACK_BYTES + MULTIPART_OVERHEAD_BYTES,
        "too_large",
        True,
    ),
    (
        "POST",
        "/api/data-plane/communities/{community_id}/servers/{server_id}/snapshot",
    ): (
        50 * 1024 * 1024 * 1024,
        "snapshot_too_large",
        False,
    ),
}


async def test_every_route_has_the_limit_the_inventory_says(
    shared_app: FastAPI,
) -> None:
    # Every operation the app publishes (``app.openapi()``: public, and the same
    # on every FastAPI version) that a body is read for is sent once, and the
    # limit its route handed the middleware on ``request.state`` is read back.
    # So a route whose router lacks ``RequestBodyLimitRoute`` -- whose declared
    # limit would never apply -- fails here too. The request carries no
    # credential and a body past the anonymous limit, declared past what a
    # refusal reads and drops: a route that reads its body first is refused 413
    # before a byte is read, and every other one is answered 401 by its own
    # authentication. Any other answer, or a byte read, means a route did work.
    declared = EARLY_ANSWER_DISCARD_BYTES + 1
    assert declared > ANONYMOUS_MAX_REQUEST_BODY_BYTES
    limits: dict[tuple[str, str], tuple[int, str, bool] | None] = {}
    worked: list[tuple[str, str, int, int]] = []
    async with shared_app.router.lifespan_context(shared_app):
        for path, operations in shared_app.openapi()["paths"].items():
            for method in operations.keys() & {"post", "put", "patch", "delete"}:
                result = await _request(
                    shared_app,
                    method.upper(),
                    re.sub(r"\{[^}]+\}", "00000000-0000-0000-0000-000000000001", path),
                    _exactly(declared),
                    headers={"content-length": str(declared)},
                )
                if result.status not in (401, 413) or result.consumed:
                    worked.append((method, path, result.status, result.consumed))
                limit = getattr(Request(result.scope).state, STATE_ATTRIBUTE, None)
                limits[(method.upper(), path)] = (
                    None
                    if limit is None
                    else (limit.max_bytes, limit.reason, limit.upload)
                )

    assert worked == []
    assert [operation for operation, limit in limits.items() if limit is None] == []
    overrides = {
        operation: limit
        for operation, limit in limits.items()
        if limit != (DEFAULT_MAX_REQUEST_BODY_BYTES, "request_too_large", False)
    }
    assert overrides == _EXPECTED_OVERRIDES


def test_every_router_hands_its_routes_limits_to_the_middleware() -> None:
    # The inventory above sees only the routes in the schema; this sees every
    # ``APIRouter(...)`` call in the source. ``api_router`` (app.py) is exempt:
    # it only includes the other routers and defines no route of its own.
    source = Path(mc_server_dashboard_api.__file__).parent
    exempt = {("app.py", "api_router")}
    missing: list[str] = []
    for file in sorted(source.rglob("*.py")):
        tree = ast.parse(file.read_text(), filename=str(file))
        exempt_calls = {
            id(node.value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Name)
            and (file.relative_to(source).as_posix(), target.id) in exempt
        }
        for node in ast.walk(tree):
            if (
                not (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "APIRouter"
                )
                or id(node) in exempt_calls
            ):
                continue
            if not any(
                keyword.arg == "route_class"
                and isinstance(keyword.value, ast.Name)
                and keyword.value.id == "RequestBodyLimitRoute"
                for keyword in node.keywords
            ):
                missing.append(f"{file.relative_to(source)}:{node.lineno}")

    assert missing == []


class _Visibility(MembershipVisibility):
    def __init__(self, *, member: bool) -> None:
        self._member = member

    async def is_member(self, **_: Any) -> bool:
        return self._member


class _Checker(PermissionChecker):
    def __init__(self, *, allow: bool) -> None:
        self._allow = allow

    async def can(self, **_: Any) -> bool:
        return self._allow


def _sign_in(app: FastAPI, *, member: bool = True, allow: bool = True) -> None:
    """Make every request to ``app`` an authenticated one, allowed as given.

    A test of what a route does with a body has to get past the route's own
    checks of its caller. Over the anonymous body limit it also needs a
    credential the body limit counts (``body_credential``, issue #3561).
    """

    app.dependency_overrides[get_current_user] = make_user
    app.dependency_overrides[get_membership_visibility] = lambda: _Visibility(
        member=member
    )
    app.dependency_overrides[get_permission_checker] = lambda: _Checker(allow=allow)


def test_the_write_body_limit_carries_a_file_at_the_edit_cap() -> None:
    # 4 * ceil(n / 3) characters of base64 for n bytes. On the wire each is one
    # byte, or two where an encoder escapes "/" as "\/" -- at worst all of them
    # -- plus 64 KiB for the JSON around the string (test_file_endpoints.py
    # drives both serializations through the route).
    assert MAX_EDIT_BASE64_CHARS == 4 * -(-MAX_EDIT_BYTES // 3) == 5_592_408
    assert MAX_WRITE_BODY_BYTES == 2 * 5_592_408 + 64 * 1024 == 11_250_352


async def test_the_real_app_refuses_an_endless_file_write_within_its_limit(
    shared_app: FastAPI, body_credential: dict[str, str]
) -> None:
    # The memory-shaped case of the issue: PUT .../files used to buffer and parse
    # whatever it was sent before checking MAX_EDIT_BYTES.
    _sign_in(shared_app)
    path = (
        "/api/communities/00000000-0000-0000-0000-000000000001"
        "/servers/00000000-0000-0000-0000-000000000002/files"
    )

    # The lifespan open: the body limit's credential check reads ``app.state``.
    async with shared_app.router.lifespan_context(shared_app):
        result = await _request(
            shared_app,
            "PUT",
            path,
            _endless(),
            headers={"content-type": "application/json", **body_credential},
        )

    assert result.status == 413
    assert result.headers["content-type"] == "application/problem+json"
    assert result.json() == _problem("file_too_large")
    assert result.consumed <= MAX_WRITE_BODY_BYTES + _CHUNK
    # An ordinary response: it went out through every middleware.
    assert result.headers["x-correlation-id"]
    assert result.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize(
    ("declared", "status", "reason"),
    [
        pytest.param(_IMPORT_LIMIT, 422, "invalid_archive", id="at-the-limit"),
        pytest.param(_IMPORT_LIMIT + 1, 413, "file_too_large", id="one-byte-past"),
    ],
)
async def test_the_real_app_reads_an_import_declared_at_its_limit(
    shared_app: FastAPI,
    body_credential: dict[str, str],
    declared: int,
    status: int,
    reason: str,
) -> None:
    # The import takes an export of up to 8 GiB (issue #4988). A body declared
    # at its limit is read, and answered by the import itself, which finds no
    # zip in it; one byte past is refused before a byte is read.
    _sign_in(shared_app)
    boundary = "import-limit"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="name"\r\n\r\n'
        f"imported\r\n--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="export.zip"\r\n'
        "Content-Type: application/zip\r\n\r\n"
        f"not a zip\r\n--{boundary}--\r\n"
    ).encode()

    async with shared_app.router.lifespan_context(shared_app):
        result = await _request(
            shared_app,
            "POST",
            "/api/communities/00000000-0000-0000-0000-000000000001/servers/import",
            iter([body]),
            headers={
                "content-type": f"multipart/form-data; boundary={boundary}",
                "content-length": str(declared),
                **body_credential,
            },
        )

    assert (result.status, result.json()["reason"]) == (status, reason)
    assert result.consumed == (len(body) if status == 422 else 0)


async def test_the_real_app_refuses_an_endless_anonymous_json_body(
    shared_app: FastAPI,
) -> None:
    # Login takes a body from a caller with no credential: the anonymous limit.
    result = await _request(
        shared_app,
        "POST",
        "/api/auth/login",
        _endless(),
        headers={"content-type": "application/json"},
    )

    assert result.status == 413
    assert result.json() == _problem("credential_required_for_body")
    assert result.consumed <= ANONYMOUS_MAX_REQUEST_BODY_BYTES + _CHUNK
