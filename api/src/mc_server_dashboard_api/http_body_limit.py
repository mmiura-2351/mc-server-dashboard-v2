"""A bound on how much request body a route reads (issue #3363).

Nothing in front of the routes limits a request body: uvicorn has no such
setting, and a route's own cap applies only after the framework has buffered the
whole JSON body, or spooled the whole multipart body to disk, to hand it over. So
the size of what one request could make the API hold was the client's choice.

:class:`RequestBodyLimitMiddleware` wraps the ASGI ``receive`` channel and refuses
a body past the route's limit with a 413 problem response:

* by ``Content-Length``, before a byte is read; and
* by streamed size, as soon as the running count crosses the limit — which is
  what bounds a chunked body, or one that under-declares its length.

A request that carries ``Transfer-Encoding`` has no declared length, whatever
``Content-Length`` it also carries: the server (h11) frames such a body as
chunked and ignores the length, so nothing here believes it either.

The limit is :data:`DEFAULT_MAX_REQUEST_BODY_BYTES` unless the route declares its
own with :func:`request_body_limit`. The declaration sits on the endpoint, beside
the cap it derives from. Every router is built with
``route_class=``:class:`RequestBodyLimitRoute` (FastAPI's documented custom
``APIRoute`` class), whose handler puts its endpoint's limit on
``request.state`` (Starlette's documented per-request store) before FastAPI
reads the body; the middleware reads it from there at the first body read (issue
#3562). A request no route matched carries none, and has the default.

It bounds what a route **reads**, and nothing else. A body the route never asks
for is never buffered (uvicorn applies flow control and discards it). ``GET``,
``HEAD`` and ``OPTIONS`` requests — which no route reads a body for — are neither
classified nor limited here: their routes include the streaming downloads, and a
streaming response calls ``receive`` itself, to watch for the client going away,
before its first byte is sent — a call that cannot be told from a route reading
its body. Once a response has started the middleware stands aside.

It is the innermost middleware (``app.py``), and it refuses by raising: the
exception surfaces in the route's own body read, and the problem handlers render
it like any other error, so the 413 leaves through every other middleware with
the headers every response carries.

**A body without a credential is held to a small limit** (issues #3365, #3561).
Routes check their caller in their own dependencies, and FastAPI solves those
only after it has read the declared body. So, at a request's first body read,
the middleware asks the ``credentialled`` check it is given whether the request
carries a valid credential, from its headers alone (in the app,
:func:`mc_server_dashboard_api.dependencies.has_body_credential`: a valid user
access token or the Worker credential). A request that does keeps its route's
limit; one that does not is held to :data:`ANONYMOUS_MAX_REQUEST_BODY_BYTES`, or
the route's limit if that is smaller, and refused past it with a 413 whose
``reason`` is :data:`ANONYMOUS_REASON` (by ``Content-Length`` before a byte is
read, or by running count). Within that, its
body is read and the route answers it as it always has -- the 401, and any 403
or 404, come from the route's dependencies after the read. So a caller without
a credential cannot make the API read more than the anonymous limit, and no
route changes how it receives its request or keeps a list of public routes.

**An answer given before the body was read through** (issue #3365) -- either
refusal above, or any response to a request whose body was not read: a route
that declares none, a request no route matched, any method -- finds the client
possibly still sending. The server would go on reading and
dropping whatever length the client declared, for as long as the client took;
and for a client that asked for the connection to close, it closes with the body
still arriving, which resets the connection and can cost the client the answer.
So, when a response starts:

* an unread rest of at most :data:`EARLY_ANSWER_DISCARD_BYTES` is read and
  dropped first, for at most :data:`EARLY_ANSWER_DISCARD_SECONDS`: the client
  finishes its request, receives the answer, and the connection stays usable;
* a longer rest, one of undeclared length (a transfer-encoded body), one that
  did not arrive in that time, one the client is holding back for a
  ``100 Continue``, or any rest at all on a ``GET``, ``HEAD`` or ``OPTIONS``
  (reading it here would race the streaming response's own watch on ``receive``)
  is not read: the response carries ``Connection: close`` and the server closes
  once it is sent. A client still writing then may see a reset before it reads
  the answer; that is the price of not reading the body, and it is paid only by
  bodies past the discard budget.

A request with no body -- neither ``Content-Length`` nor ``Transfer-Encoding``,
or a length of zero -- has nothing unread, and its response is never touched.

**An upload route's refusals are logged** (issue #3365). A route that declares
its limit with ``upload=True`` -- the six multipart upload routes -- leaves one
INFO line on ``mc_server_dashboard_api.http_body_limit`` for every answer it
raises: the 413 of either limit above, the 401, 403 or 404 of its own
dependencies, a 422, and any other refusal. The line names the method, the
route's path template as its router declares it (without the ``/api`` prefix),
the status and the ``reason``, and nothing else the request carried beyond the
correlation ID every line carries: no path parameter, query string, filename or
problem ``detail``, which can echo an archive member's name. It is INFO, and not
rate-limited, because the server's access log already writes one line for each
request, so a client can make this one no more often than that one; a rate limit
would drop the line an operator looks for to learn why one upload failed.

**A spool that fills the disk is 507** (issue #5056). An upload's multipart
part is spooled to the API's temporary directory as it arrives. When that
directory fills (``ENOSPC``, or ``EDQUOT`` for a quota), the framework answers
its 400 for any body it fails to read. On an upload route the answer is 507
``insufficient_storage`` instead, and one WARNING line names the method, the
path template, the errno and the directory, beside the INFO line above.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import tempfile
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any, TypeVar

from fastapi import status
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mc_server_dashboard_api.http_problem import (
    INSUFFICIENT_STORAGE_REASON,
    ProblemException,
    problem,
    problem_reason,
)
from mc_server_dashboard_api.http_request_text import refusing_unstorable_text

_logger = logging.getLogger(__name__)

# The limit of a route that declares none: every JSON route. The largest
# legitimate JSON body is a server's ``config`` blob, itself capped at 64 KiB
# (``MAX_CONFIG_BYTES``), so 1 MiB is ample.
DEFAULT_MAX_REQUEST_BODY_BYTES = 1024 * 1024
DEFAULT_REASON = "request_too_large"

# The limit of a request without a valid credential (module docstring), sized
# for the routes that take a body from such a caller, as the route table has
# them: registration, login, refresh and logout (``POST /api/auth/session``
# takes none). ``test_http_body_credential.py`` derives that set from the table
# and pins each route's largest legitimate body, every field at its cap in code
# points and each code point at its worst on the wire, 12 bytes (an astral code
# point JSON-escaped as a surrogate pair). The largest is a login of 18,464
# bytes: a 512 username and a 1024 password (``LoginRequest``; the username's
# cap is not the 64-character write cap, issue #3689). A registration is
# 16,138 bytes: a 1024 password, a 64 username and a 254 email,
# all astral but its ``@`` (``RegisterUserRequest``); a refresh or a logout
# carries a 43-character token.
ANONYMOUS_MAX_REQUEST_BODY_BYTES = 64 * 1024
# The 413 ``reason`` past it: not the route's own cap (``request_too_large``)
# but the want of a credential, so a client whose access token has expired can
# tell the two apart, refresh, and send the body again -- as it does on a 401.
ANONYMOUS_REASON = "credential_required_for_body"

# What a multipart upload route allows on top of its file cap for the envelope:
# the boundaries, the part headers and the route's few short text fields. It keeps
# a file of exactly the cap readable, so the route's own check still decides
# there.
MULTIPART_OVERHEAD_BYTES = 1024 * 1024

# How much unread body is read and dropped, and for how long, so that an answer
# given before the body was read through reaches a client still sending it
# (module docstring). 16 MiB covers a refused request to any JSON route, the
# largest being a file edit a little past its 11 MB limit; an upload is larger
# and is answered by closing instead.
EARLY_ANSWER_DISCARD_BYTES = 16 * 1024 * 1024
EARLY_ANSWER_DISCARD_SECONDS = 10.0

_ATTRIBUTE = "__mcsd_request_body_limit__"
# The ``request.state`` attribute a route's limit travels on to the middleware.
STATE_ATTRIBUTE = "request_body_limit"

# Methods no route reads a body for (module docstring): a ``receive`` call on
# them is not a body read, so it is neither classified nor limited, and a body
# they do carry is never read and dropped.
_BODYLESS_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

_Endpoint = TypeVar("_Endpoint", bound=Callable[..., Any])


@dataclass(frozen=True)
class RequestBodyLimit:
    """The most body a route reads, the 413 ``reason`` past it, and whether the
    route takes an upload, whose refusals are logged (module docstring)."""

    max_bytes: int
    reason: str
    upload: bool = False


_DEFAULT = RequestBodyLimit(DEFAULT_MAX_REQUEST_BODY_BYTES, DEFAULT_REASON)
_ANONYMOUS = RequestBodyLimit(ANONYMOUS_MAX_REQUEST_BODY_BYTES, ANONYMOUS_REASON)

# Whether a request carries a valid credential, judged from its headers alone
# (module docstring). It answers, and never raises.
CredentialCheck = Callable[[Request], Awaitable[bool]]


def request_body_limit(
    max_bytes: int, *, reason: str = DEFAULT_REASON, upload: bool = False
) -> Callable[[_Endpoint], _Endpoint]:
    """Declare a route's request-body limit, in place of the default.

    ``reason`` is the problem reason of the 413; a route that already refuses an
    over-size payload names the same reason here, so a client sees one answer
    however far past the cap its body was. ``upload`` marks a route that takes an
    upload, whose refusals are logged (module docstring).
    """

    if max_bytes <= 0:
        raise ValueError("a request body limit must be positive")
    limit = RequestBodyLimit(max_bytes, reason, upload)

    def declare(endpoint: _Endpoint) -> _Endpoint:
        setattr(endpoint, _ATTRIBUTE, limit)
        return endpoint

    return declare


def request_body_limit_of(endpoint: object) -> RequestBodyLimit:
    """The limit ``endpoint`` declared, or the default."""

    limit = getattr(endpoint, _ATTRIBUTE, _DEFAULT)
    assert isinstance(limit, RequestBodyLimit)
    return limit


class RequestBodyLimitRoute(APIRoute):
    """The route class every router is built with (module docstring).

    Its handler puts the endpoint's declared limit on ``request.state`` and then
    hands the request to FastAPI's own handler, which reads the body; that is how
    the limit reaches the middleware. FastAPI's handler is wrapped first in
    :func:`~mc_server_dashboard_api.http_request_text.refusing_unstorable_text`,
    which refuses a NUL or a lone surrogate in a request string (issue #4520).
    Past those two, the route receives its request exactly as without the
    class. FastAPI documents this hook as "Custom Request and
    APIRoute class" (``get_route_handler`` and ``APIRouter(route_class=...)``,
    https://fastapi.tiangolo.com/how-to/custom-request-and-route/).

    ``__init__`` takes the endpoint from its constructor arguments. That relies
    on the constructor shape Starlette documents for ``Route(path, endpoint)``
    (https://www.starlette.io/routing/), which FastAPI's ``APIRoute`` keeps and
    its routers call; FastAPI's page shows only ``get_route_handler``
    overridden. If that shape changes, the routers fail at import with a
    ``TypeError``, never with a wrong limit. The owner accepted this reliance on
    2026-11-16 under the public-API-only premise (#3560, DEPENDENCIES.md
    Section 7).

    FastAPI 0.162.2 marks ``APIRoute.get_route_handler`` (``fastapi/routing.py``,
    around line 1280) with an upstream TODO to replace or deprecate the hook. If
    it does, this class must follow the documented replacement.
    """

    def __init__(self, path: str, endpoint: Callable[..., Any], **kwargs: Any) -> None:
        self._request_body_limit = request_body_limit_of(endpoint)
        super().__init__(path, endpoint, **kwargs)

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        # A body within the anonymous limit is parsed and walked on the loop:
        # 64 KiB of tiny items holds it about 7 ms, where 1 MiB holds it about
        # 120 ms. So a login never waits for the thread a larger body is parsed
        # and walked on.
        handler = refusing_unstorable_text(
            super().get_route_handler(),
            on_loop_max_bytes=ANONYMOUS_MAX_REQUEST_BODY_BYTES,
        )
        limit = self._request_body_limit
        path = self.path

        async def handle(request: Request) -> Response:
            setattr(request.state, STATE_ATTRIBUTE, limit)
            if not limit.upload:
                return await handler(request)
            try:
                return await handler(request)
            except (StarletteHTTPException, RequestValidationError) as exc:
                refusal: StarletteHTTPException | RequestValidationError = exc
                full = _full_spool_errno(exc)
                if full is not None:
                    _logger.warning(
                        "upload spool full: %s %s hit %s writing in %s",
                        request.method,
                        path,
                        full,
                        tempfile.gettempdir(),
                    )
                    refusal = problem(
                        status.HTTP_507_INSUFFICIENT_STORAGE,
                        INSUFFICIENT_STORAGE_REASON,
                    )
                _logger.info(
                    "upload refused: %s %s answered %d %s",
                    request.method,
                    path,
                    _status_of(refusal),
                    problem_reason(refusal),
                )
                if refusal is exc:
                    raise
                raise refusal from exc

        return handle


# The errnos of a full disk and of a full quota (module docstring).
_FULL_DISK_ERRNOS = frozenset({errno.ENOSPC, errno.EDQUOT})


def _full_spool_errno(
    exc: StarletteHTTPException | RequestValidationError,
) -> str | None:
    """The errno's name, when ``exc`` is the framework's 400 for a body whose
    spool filled the disk (module docstring); else ``None``.

    FastAPI raises that 400 ``from`` the exception the body read raised
    (``fastapi/routing.py``, ``raise http_error from e``), which is how the
    ``OSError`` is told apart from a malformed body. FastAPI does not document
    the chaining; the import's full-spool test fails if it stops.
    """

    if (
        not isinstance(exc, StarletteHTTPException)
        or isinstance(exc, ProblemException)
        or exc.status_code != status.HTTP_400_BAD_REQUEST
    ):
        return None
    fault = exc.__cause__
    if not isinstance(fault, OSError) or fault.errno not in _FULL_DISK_ERRNOS:
        return None
    return errno.errorcode[fault.errno]


def _status_of(exc: StarletteHTTPException | RequestValidationError) -> int:
    if isinstance(exc, RequestValidationError):
        return status.HTTP_422_UNPROCESSABLE_CONTENT
    return exc.status_code


def _declared_length(headers: dict[bytes, bytes]) -> int | None:
    """The body's length, if the request's framing declares one."""

    if b"transfer-encoding" in headers:
        return None
    try:
        return int(headers[b"content-length"])
    except (KeyError, ValueError):
        return None


async def _discard(receive: Receive, rest: int | None) -> bool:
    """Read and drop ``rest`` unread body bytes; False if they were left unread."""

    if rest is None or rest > EARLY_ANSWER_DISCARD_BYTES:
        return False
    if rest <= 0:
        # Nothing unread -- nearly every request: no read, and no deadline armed.
        return True
    try:
        async with asyncio.timeout(EARLY_ANSWER_DISCARD_SECONDS):
            while rest > 0:
                message = await receive()
                if message["type"] != "http.request":
                    break
                rest -= len(message.get("body", b""))
                if not message.get("more_body", False):
                    break
    except TimeoutError:
        return False
    return True


class RequestBodyLimitMiddleware:
    """Refuse a request body past its route's limit (module docstring)."""

    def __init__(self, app: ASGIApp, *, credentialled: CredentialCheck) -> None:
        self._app = app
        self._credentialled = credentialled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        reads_a_body = scope["method"] not in _BODYLESS_METHODS
        headers = dict(scope["headers"])
        declared = _declared_length(headers)
        received = 0
        ended = False
        limit: RequestBodyLimit | None = None
        responding = False

        def unread() -> int | None:
            """How much body is still to come; ``None`` when that is not to be read."""

            if ended:
                return 0
            if declared is None:
                return None if b"transfer-encoding" in headers else 0
            if declared == received:
                return 0
            if not reads_a_body:
                return None
            if received == 0 and headers.get(b"expect", b"").lower() == b"100-continue":
                return None
            return declared - received

        async def limited_receive() -> Message:
            nonlocal received, ended, limit
            if responding:
                return await receive()
            if reads_a_body:
                if limit is None:
                    limit = getattr(Request(scope).state, STATE_ATTRIBUTE, _DEFAULT)
                    if limit.max_bytes > _ANONYMOUS.max_bytes and not (
                        await self._credentialled(Request(scope))
                    ):
                        limit = _ANONYMOUS
                if declared is not None and declared > limit.max_bytes:
                    raise problem(status.HTTP_413_CONTENT_TOO_LARGE, limit.reason)
            message = await receive()
            ended = not message.get("more_body", False)
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if limit is not None and received > limit.max_bytes:
                    raise problem(status.HTTP_413_CONTENT_TOO_LARGE, limit.reason)
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal responding
            if message["type"] == "http.response.start" and not responding:
                responding = True
                if not await _discard(receive, unread()):
                    message = {
                        **message,
                        "headers": [
                            *message.get("headers", []),
                            (b"connection", b"close"),
                        ],
                    }
            await send(message)

        await self._app(scope, limited_receive, tracking_send)
