"""Shared test doubles for the core context's tests."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import socket
import socketserver
import threading
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from typing import Any

import asyncpg
import sqlalchemy.exc
from sqlalchemy import event, make_url
from sqlalchemy.ext.asyncio import AsyncEngine

from mc_server_dashboard_api.core.adapters.database import create_engine


class RecordingSleep:
    """Fake ``asyncio.sleep``: records each delay, and returns at once for the
    first ``returns`` calls.

    A call past them raises ``AssertionError``. With ``park``, it parks until its
    task is cancelled instead, and sets ``parked``, for a test that stops a loop
    at its next sleep. Parking is opt-in: a park inside a ``TestClient`` request
    outlives pytest-timeout's signal, and the run has to be killed.
    """

    def __init__(self, *, returns: int, park: bool = False) -> None:
        self.delays: list[float] = []
        self.parked = asyncio.Event()
        self._returns = returns
        self._park = park

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        if len(self.delays) <= self._returns:
            return
        if not self._park:
            raise AssertionError(
                f"unexpected sleep #{len(self.delays)} ({delay}s), past the "
                f"{self._returns} scripted"
            )
        self.parked.set()
        await asyncio.Event().wait()


# The asyncpg dialect's DB-API module, through the documented
# ``URL.get_dialect`` and ``Dialect.import_dbapi``: production reaches the same
# module as ``dialect.loaded_dbapi``.
DBAPI = make_url("postgresql+asyncpg://").get_dialect().import_dbapi()

# The dialect's error class for each SQLSTATE class the tests raise. Since
# SQLAlchemy 2.1.10 (sqlalchemy/sqlalchemy#13636) it maps an SQLSTATE class to
# the PEP 249 class psycopg uses, and a real server gives these
# (tests/integration/test_transient_database_error.py): a connection exception
# (08), a refused login (28), a rolled-back transaction (40), a full server (53)
# and an operator's intervention (57) are ``OperationalError``; an unknown
# database (3D) and an unknown column (42) are ``ProgrammingError``.
_DIALECT_ERRORS: dict[str, type[Exception]] = {
    "08": DBAPI.OperationalError,
    "28": DBAPI.OperationalError,
    "3D": DBAPI.ProgrammingError,
    "40": DBAPI.OperationalError,
    "42": DBAPI.ProgrammingError,
    "53": DBAPI.OperationalError,
    "57": DBAPI.OperationalError,
}

# The SQLAlchemy class that wraps each of the dialect's error classes. SQLAlchemy
# documents it as the ``DBAPIError`` subclass of the same name, and
# ``DBAPIError`` itself for ``Error``.
_WRAPPERS: dict[type[Exception], type[sqlalchemy.exc.DBAPIError]] = {
    DBAPI.Error: sqlalchemy.exc.DBAPIError,
    DBAPI.InterfaceError: sqlalchemy.exc.InterfaceError,
    DBAPI.OperationalError: sqlalchemy.exc.OperationalError,
    DBAPI.ProgrammingError: sqlalchemy.exc.ProgrammingError,
}


def wrap_dialect_error(
    orig: Exception,
    *,
    statement: str | None = None,
    params: Sequence[object] | None = None,
    invalidated: bool = False,
) -> sqlalchemy.exc.DBAPIError:
    """What SQLAlchemy raises over the dialect's error ``orig``.

    Its class for ``orig`` (``_WRAPPERS``), built through its documented
    constructor, with the statement and its parameters when one failed.
    """

    return _WRAPPERS[type(orig)](
        statement, params, orig, connection_invalidated=invalidated
    )


def dialect_error(error: asyncpg.PostgresError) -> Exception:
    """What the 2.1 dialect makes of ``error`` before SQLAlchemy wraps it.

    Built the way the dialect builds it: asyncpg's error becomes the
    dialect's error class for its SQLSTATE's class (``_DIALECT_ERRORS``), which
    has asyncpg's error as its cause and its driver exception.
    """

    orig = _DIALECT_ERRORS[error.sqlstate[:2]](error.args[0], error)
    orig.__cause__ = error
    return orig


def server_error(
    error: asyncpg.PostgresError, *, invalidated: bool = False
) -> sqlalchemy.exc.DBAPIError:
    """What SQLAlchemy over asyncpg raises when the server answers with ``error``.

    SQLAlchemy wraps the dialect's error (:func:`dialect_error`) in its own class
    of the same name: ``OperationalError`` over the dialect's ``OperationalError``
    for a full server. A real server refusing a connect gives this shape, the
    connection not invalidated (tests/integration/test_transient_database_error.py).
    A connection lost mid-query is the same shape with ``invalidated``.
    """

    return wrap_dialect_error(dialect_error(error), invalidated=invalidated)


def interface_error(
    error: asyncpg.InterfaceError, *, invalidated: bool = False
) -> sqlalchemy.exc.InterfaceError:
    """What SQLAlchemy over asyncpg raises when the driver itself refuses ``error``.

    The 2.1 dialect maps asyncpg's ``InterfaceError`` to its own, which has no
    SQLSTATE, and SQLAlchemy wraps that in ``sqlalchemy.exc.InterfaceError``.
    "another operation is in progress" on a live connection is a
    concurrency bug; "connection is closed" comes with ``invalidated``.
    """

    orig = DBAPI.InterfaceError(error.args[0], error)
    orig.__cause__ = error
    wrapped = wrap_dialect_error(orig, invalidated=invalidated)
    assert type(wrapped) is sqlalchemy.exc.InterfaceError
    return wrapped


# How long a stalled-server test waits before it gives up: far below the
# driver's own 60 s connect timeout, so a bound that is not applied fails the test
# in seconds rather than hanging it for a minute.
_STALL_GUARD_SECONDS = 3.0


async def first_failure(
    query: Callable[[], Awaitable[object]],
) -> tuple[Exception, float]:
    """What ``query`` raised against a stalled server, and how long it took.

    The guard's own expiry is not returned: it escapes as the ``TimeoutError`` of
    ``asyncio.timeout``, which the driver's bound also raises, so a test cannot
    mistake the guard for the bound it checks.

    The garbage collector is held off meanwhile: late in the suite a worker holds
    millions of objects, and one full collection stops the event loop for over a
    second, which is no part of the wait.
    """

    gc.disable()
    try:
        started = time.monotonic()
        async with asyncio.timeout(_STALL_GUARD_SECONDS):
            try:
                await query()
            except Exception as exc:
                return exc, time.monotonic() - started
        raise AssertionError("the stalled server answered")
    finally:
        gc.enable()


@contextlib.contextmanager
def black_hole_database() -> Iterator[str]:
    """The URL of a server that accepts a connection and never answers it.

    The socket listens but never accepts: the kernel completes the TCP handshake
    from the backlog, and the driver then waits for an answer to its startup that
    never comes, as it does when the database host stops responding.
    """

    with socket.create_server(("127.0.0.1", 0)) as listener:
        yield f"postgresql+asyncpg://u:p@127.0.0.1:{listener.getsockname()[1]}/none"


_SSL_REQUEST = 80877103
_CANCEL_REQUEST = 80877102


def _backend_message(kind: bytes, body: bytes) -> bytes:
    return kind + (len(body) + 4).to_bytes(4, "big") + body


# AuthenticationOk, the parameters asyncpg reads at connect, a cancel key, then
# ReadyForQuery: a startup PostgreSQL completes without asking for a password.
_STARTUP_ANSWER = (
    _backend_message(b"R", (0).to_bytes(4, "big"))
    + b"".join(
        _backend_message(b"S", name + b"\0" + value + b"\0")
        for name, value in (
            (b"server_version", b"18.0"),
            (b"server_encoding", b"UTF8"),
            (b"client_encoding", b"UTF8"),
            (b"DateStyle", b"ISO, MDY"),
            (b"integer_datetimes", b"on"),
            (b"standard_conforming_strings", b"on"),
            (b"TimeZone", b"UTC"),
        )
    )
    + _backend_message(b"K", (1).to_bytes(4, "big") + (2).to_bytes(4, "big"))
    + _backend_message(b"Z", b"I")
)


class _SilentHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        sock: socket.socket = self.request
        with sock.makefile("rb") as stream:
            while len(head := stream.read(4)) == 4:
                body = stream.read(int.from_bytes(head, "big") - 4)
                code = int.from_bytes(body[:4], "big")
                if code == _SSL_REQUEST:
                    sock.sendall(b"N")
                elif code == _CANCEL_REQUEST:
                    return
                else:
                    sock.sendall(_STARTUP_ANSWER)
                    # Read every query, answer none, until the client hangs up.
                    while stream.read1(65536):
                        pass
                    return


@contextlib.contextmanager
def silent_database() -> Iterator[str]:
    """The URL of a server that completes the startup, then answers no query.

    A connection that went silent, as one to a frozen server does: the startup
    succeeds, and every query after it waits for an answer that never comes. A
    cancel request is read and ignored. The server runs on threads, so it serves
    any event loop, a ``TestClient``'s included.
    """

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _SilentHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"postgresql+asyncpg://u:p@127.0.0.1:{server.server_address[1]}/none"
    finally:
        server.shutdown()
        server.server_close()


class RecordingEngines:
    """Stands in for ``create_engine`` where a command builds its own engines: it
    builds each one and keeps it, so a test can read what each was given."""

    def __init__(self) -> None:
        self.engines: list[AsyncEngine] = []
        self._kwargs: list[dict[str, Any]] = []

    def __call__(self, url: str, **kwargs: Any) -> AsyncEngine:
        engine = create_engine(url, **kwargs)
        self.engines.append(engine)
        self._kwargs.append(kwargs)
        return engine

    def pool_timeouts(self) -> list[object]:
        """Each engine's wait for a free connection, in order.

        The ``pool_timeout`` it was built with: ``create_engine`` hands it to
        SQLAlchemy (tests/core/test_create_engine_pool.py), which documents no
        way to read it back from the pool.
        """

        return [kwargs.get("pool_timeout") for kwargs in self._kwargs]


class CheckedOutConnections:
    """How many connections ``engine``'s pool has handed out and not had back.

    Counted from when this is made, by the pool's documented ``checkout`` and
    ``checkin`` events, so make it while no connection is out.
    """

    def __init__(self, engine: AsyncEngine) -> None:
        self.count = 0
        event.listen(engine.sync_engine, "checkout", self._checked_out)
        event.listen(engine.sync_engine, "checkin", self._checked_in)

    def _checked_out(self, *_: object) -> None:
        self.count += 1

    def _checked_in(self, *_: object) -> None:
        self.count -= 1
