"""Guards for streaming response bodies that declare a ``Content-Length``.

A download endpoint that streams stored bytes declares the size it read from the
store up front, so a client can show progress and refuse an over-cap transfer
(issues #2312, #2317). The declared length is correct for every non-racing case —
the storage port contract pins ``size(ref) == len(open(ref))``, and a stored
archive is immutable per storage ref.

The one way the two can disagree is a delete underneath an open stream: a
``DeleteBackup`` or the retention prune removes the archive (issue #2318), or a
delete removes a resource pack blob (issue #2337), while the body is on the wire.
Either the read raises, or the stream simply ends early; both deliver fewer bytes
than the header promised.

The client-observable outcome is already correct in both cases, and this module
does not change it: an exception propagates out of the ASGI app and tears the
connection down, and a body that ends below its declared ``Content-Length`` is
rejected by the HTTP layer itself (measured on uvicorn + h11: ``curl`` reports
``transfer closed with N bytes remaining``, exit 18, with and without this
guard).

What :func:`counted` adds is an *attributable* server-side failure in place of a
generic protocol error raised by whichever HTTP implementation happens to be
underneath: it tallies the bytes that pass through and fails at exhaustion when
the total falls below the declared length, naming both numbers. That also makes
the invariant hold on its own terms rather than depending on the ASGI server and
protocol version to notice.

:func:`started` guards the same invariant from the other end, before the header
is written (issues #2415, #2455). A store's read stream locates what it reads on
its FIRST iteration — the open lives inside the generator so a stream that is
never consumed holds no descriptor (issues #2341, #2390) — and Starlette sends
``http.response.start`` before it touches the body iterator. A delete landing
between the size probe and the body therefore surfaced as a ``200`` carrying a
``Content-Length`` the body could never deliver. Beginning the stream while the
status is still choosable turns that into the miss it is. Both downloads named
above now do so, so neither delete case reaches the wire as a short body any
more: it is a clean ``404`` instead. It also takes the backup download's
filesystem body out of the delete case entirely — past that first read the bytes
come from an open descriptor, which an unlink cannot shorten.

The object backend is not covered by that descriptor argument, and is what
:func:`counted` still earns its place for: its length comes from a ``HEAD`` and
its bytes from a separate ``GET``, so a store serving fewer bytes than it
reported ends the body cleanly short, with no exception to notice it by. The
resource pack blob store is object storage only, so on those two routes that is
the whole of what remains to guard.

A body that fails once it is flowing must also reach the client as an
incomplete transfer (issue #3321). A response without a ``Content-Length`` is
chunked, and every ``BaseHTTPMiddleware`` layer of the app ends the body it
relays with the final, empty body message when the app under it stops, whether
it returned or raised. The server then writes the chunked terminator
``0\\r\\n\\r\\n``, and the client saves a truncated archive as a complete one. So
:class:`ClosingStreamingResponse` marks a body that failed, and
:class:`AbortFailedBodyMiddleware`, outside every ``BaseHTTPMiddleware`` layer,
holds back the final message of a marked response. The exception reaches the
server, which closes the connection with the body unfinished. The data plane's
hydrate takes the same path (issue #4812), and :func:`mark_body_failed` marks
its send stall, a failure that happens outside the body.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterable, AsyncIterator

from fastapi.responses import StreamingResponse
from starlette.responses import Content
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mc_server_dashboard_api.shielded_cleanup import shielded_cleanup

_logger = logging.getLogger(__name__)


class ShortResponseBodyError(Exception):
    """A streamed body ended without delivering its declared ``Content-Length``."""


async def started(source: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """Begin ``source`` now, returning an equivalent stream over the same bytes.

    Pulls the first chunk, so everything the source does to locate what it reads
    happens here — while the caller can still choose a status — rather than after
    the response has started. The returned stream replays that chunk and then
    yields the rest, so the body is unchanged and the declared length still
    matches it.

    Nothing is resolved twice: this is the source's own single resolution, moved
    ahead of the headers. What it buys beyond the status is that the resolution
    now outlives them — a filesystem source is holding an open descriptor a later
    unlink cannot shorten, and an object source has its ``GET`` in flight — so the
    length declared from the probe and the body served after it can no longer be
    separated by a delete.

    The started source is handed straight to the returned generator, which closes
    it exactly as before. Nothing is held by a stream that was never begun: the
    only stream that now holds a descriptor is one that has, by definition,
    started — and asyncio finalizes an abandoned started async generator, which is
    not true of one that never ran.
    """

    try:
        first: bytes | None = await anext(source)
    except StopAsyncIteration:
        # An empty source is already exhausted and has closed itself; the stream
        # below then yields nothing, which is the body a zero-length declaration
        # asks for.
        first = None
    return _Replaying(first, source)


class _Replaying(AsyncIterator[bytes]):
    """The already-pulled ``first`` chunk, then the remainder of the source.

    A class rather than an async generator because of what closing it has to do
    (issue #3234). The source is ALREADY begun when this is built, so it holds
    what it opened from this moment on — and closing a generator that has never
    been iterated does not enter its body, so a ``finally`` in one would be
    skipped in exactly the case that matters: a response that fails or is
    disconnected before its first body chunk. :meth:`aclose` here closes the
    source whether or not a chunk was ever taken.
    """

    def __init__(self, first: bytes | None, rest: AsyncIterator[bytes]) -> None:
        self._first = first
        self._rest = rest

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self

    async def __anext__(self) -> bytes:
        if self._first is not None:
            first, self._first = self._first, None
            return first
        return await anext(self._rest)

    async def aclose(self) -> None:
        await aclose_stream(self._rest)


async def aclose_stream(stream: object) -> None:
    """Close ``stream`` now if it can be closed; a no-op for ``None``.

    For a begun stream that nothing is going to consume. A begun store stream
    holds what it opened — a descriptor, a client, a snapshot's reader lease —
    and releases it only when it is exhausted or closed.

    Shielded: this runs on the way out of a response, which may be a response
    being cancelled, and a cancel scope that is already cancelled re-cancels
    every further ``await`` inside it — the close would be abandoned halfway.
    The shield has a budget, so a close that never completes is abandoned
    rather than waited on for good (issue #3318).
    """

    aclose = getattr(stream, "aclose", None)
    if aclose is not None:
        with shielded_cleanup(f"closing {stream!r}"):
            await aclose()


class ClosingStreamingResponse(StreamingResponse):
    """A :class:`StreamingResponse` that closes its body stream when it is done.

    Starlette iterates the body and, when the client goes away mid-transfer,
    simply stops: the generator is left suspended at its ``yield``, and whatever
    it holds stays held until the interpreter finalizes it. Closing the iterator
    on every way out of the response — completion, disconnect, a failure in the
    body, a failure before the first chunk — releases it at once instead (issue
    #3234).

    This close covers a body that was left SUSPENDED. A disconnect that lands
    while the body is mid-read is a different case: the cancellation is thrown
    into the read, the generators unwind right there, and nothing is left for
    this close to do. What they release on that path is made cancellation-safe
    where it is released (the seams' and the store's shielded cleanup), not here.

    A body that raises once the headers are sent has no status left to choose
    (issue #3321). The response logs it once at ERROR, naming the request, and
    marks it for :class:`AbortFailedBodyMiddleware`, so the client sees the
    transfer end incomplete instead of as a well-formed body. The exception
    still propagates.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.body_iterator = _FailureMarking(self.body_iterator, scope)
        try:
            await super().__call__(scope, receive, send)
        finally:
            await aclose_stream(self.body_iterator)


# Where :class:`AbortFailedBodyMiddleware` hands a response the marker it reads.
_BODY_FAILURE_KEY = "mc_server_dashboard_api.body_failure"


class _BodyFailure:
    """Whether the response body of one request failed after its headers."""

    failed = False


def mark_body_failed(scope: Scope) -> None:
    """Mark the response to ``scope`` as one whose body failed after its headers.

    :class:`AbortFailedBodyMiddleware` then holds back its final body message.
    For a failure the body stream does not raise, such as the hydrate's send
    stall (issue #4812); :class:`ClosingStreamingResponse` marks one it raises.
    """

    failure = scope.get(_BODY_FAILURE_KEY)
    if isinstance(failure, _BodyFailure):
        failure.failed = True


class _FailureMarking(AsyncIterator[Content]):
    """A response body that marks and logs its own failure (issue #3321).

    A class that forwards :meth:`aclose`, for the reason :class:`_Replaying` is
    one: a generator closed before its first iteration would not close the
    source. The body is iterated only after Starlette has sent the headers, so
    any failure here is one the status can no longer report.
    """

    def __init__(self, source: AsyncIterable[Content], scope: Scope) -> None:
        self._source = source
        self._iterator = aiter(source)
        self._scope = scope

    def __aiter__(self) -> AsyncIterator[Content]:
        return self

    async def __anext__(self) -> Content:
        try:
            return await anext(self._iterator)
        except StopAsyncIteration:
            raise
        except Exception as exc:
            mark_body_failed(self._scope)
            # :class:`_Counted` already logs its short body, with both numbers.
            if not isinstance(exc, ShortResponseBodyError):
                _logger.error(
                    "%s %s: the response body failed after its headers were "
                    "sent (%r); the connection is closed with the body "
                    "unfinished, so the client sees an incomplete transfer",
                    self._scope.get("method"),
                    self._scope.get("path"),
                    exc,
                )
            raise

    async def aclose(self) -> None:
        await aclose_stream(self._source)


class AbortFailedBodyMiddleware:
    """Hold back the final body message of a response whose body failed (#3321).

    Must sit outside every ``BaseHTTPMiddleware`` layer: each of them sends that
    message when the app under it stops, even when it stopped by raising. With
    the message held back the chunked body never gets its terminator, and the
    exception that follows makes the server close the connection. A response
    whose body did not fail passes through unchanged.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        failure = _BodyFailure()
        scope[_BODY_FAILURE_KEY] = failure

        async def send_unless_failed(message: Message) -> None:
            if (
                failure.failed
                and message["type"] == "http.response.body"
                and not message.get("more_body", False)
            ):
                return
            await send(message)

        await self.app(scope, receive, send_unless_failed)


def counted(source: AsyncIterator[bytes], declared: int) -> AsyncIterator[bytes]:
    """Yield ``source`` unchanged, failing if it ends below ``declared`` bytes.

    The failure can only be raised after the last chunk, since the headers are
    long since on the wire by then; it fails the response rather than reporting
    anything to the client.

    Only the short direction is guarded: a body that runs *past* its declared
    length is already a protocol error the ASGI server rejects, and nothing here
    could stop it after the excess chunk has been yielded.

    Closing the returned stream closes ``source`` (issue #3318).
    """

    return _Counted(source, declared)


class _Counted(AsyncIterator[bytes]):
    """``source``'s chunks, tallied against the declared length.

    A class rather than an async generator for the reason :class:`_Replaying` is
    one: the source is usually a begun stream, and a generator that is closed
    before its first iteration never enters its body, so it could not close the
    source in exactly the case that needs it, a response disconnected before its
    first body chunk. :meth:`aclose` closes the source whether or not a chunk was
    ever taken. A failure of the source passes through unchanged.
    """

    def __init__(self, source: AsyncIterator[bytes], declared: int) -> None:
        self._source = source
        self._declared = declared
        self._total = 0

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self

    async def __anext__(self) -> bytes:
        try:
            chunk = await anext(self._source)
        except StopAsyncIteration:
            if self._total >= self._declared:
                raise
        else:
            self._total += len(chunk)
            return chunk
        # The attributable diagnosis, at the point of failure, so both byte
        # counts are logged however the exception travels on (issue #2385).
        # Without AbortFailedBodyMiddleware in front, the terminal empty-body
        # message reaches h11, which raises its own generic protocol error in
        # place of this exception. The closing response logs no line of its own
        # for this error.
        _logger.error(
            "streaming response body short: streamed %d bytes, "
            "declared Content-Length %d",
            self._total,
            self._declared,
        )
        raise ShortResponseBodyError(
            f"streamed {self._total} bytes, declared Content-Length {self._declared}"
        )

    async def aclose(self) -> None:
        await aclose_stream(self._source)
