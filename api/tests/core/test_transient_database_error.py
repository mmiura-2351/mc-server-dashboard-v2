"""Unit tests for the transient-database-error classification (#3313, #3995).

A database outage surfaces through SQLAlchemy over asyncpg in several shapes,
depending on when it hits: a refused connect raises the raw ``OSError``, a
connection killed mid-query the generic ``DBAPIError`` with the connection
invalidated, an exhausted pool SQLAlchemy's own ``TimeoutError``, and a server
that is full, starting up or shutting down answers a connect with an error that
reaches the caller as the generic ``DBAPIError``, its SQLSTATE on ``orig``. Each
is "retry later"; a programming or data error, and a server that refuses the
configured credentials or database, are not.
"""

from __future__ import annotations

import asyncpg
import pytest
import sqlalchemy.exc
from sqlalchemy import text
from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi

from mc_server_dashboard_api.core.adapters.database import (
    _TRANSIENT_ERRORS,
    DatabaseConnectError,
    DatabaseTimeoutError,
    create_engine,
    is_database_timeout,
    is_transient_database_error,
    translate_connect_outages,
)
from tests.core.fakes import interface_error, server_error


def _dbapi(cls: type[sqlalchemy.exc.DBAPIError], *, invalidated: bool) -> Exception:
    return cls("SELECT 1", None, Exception("orig"), connection_invalidated=invalidated)


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(ConnectionRefusedError(111, "refused"), id="connect-refused"),
        pytest.param(TimeoutError(), id="connect-timeout"),
        pytest.param(sqlalchemy.exc.TimeoutError("pool"), id="pool-timeout"),
        pytest.param(
            _dbapi(sqlalchemy.exc.DBAPIError, invalidated=True),
            id="connection-invalidated",
        ),
        pytest.param(
            interface_error(
                asyncpg.InterfaceError("connection is closed"), invalidated=True
            ),
            id="interface-connection-closed",
        ),
    ],
)
def test_outage_shapes_are_transient(exc: Exception) -> None:
    assert is_transient_database_error(exc) is True


def test_no_asyncpg_class_is_an_outage_by_type() -> None:
    # The 2.1 dialect raises every asyncpg error as its own ``Error``, so a raw
    # asyncpg class never reaches a caller: a server's outage is read from the
    # SQLSTATE that error carries (issue #4216).
    assert [
        cls for cls in _TRANSIENT_ERRORS if cls.__module__.startswith("asyncpg")
    ] == []


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(
            _dbapi(sqlalchemy.exc.IntegrityError, invalidated=False), id="integrity"
        ),
        pytest.param(
            _dbapi(sqlalchemy.exc.ProgrammingError, invalidated=False),
            id="programming",
        ),
        pytest.param(
            _dbapi(sqlalchemy.exc.DBAPIError, invalidated=False),
            id="dbapi-live-connection",
        ),
        # Neither type is an outage by itself (#4010): the 2.1 dialect maps
        # nothing to ``OperationalError``, and an ``InterfaceError`` on a live
        # connection is a fault of the caller or its configuration.
        pytest.param(
            _dbapi(sqlalchemy.exc.OperationalError, invalidated=False),
            id="operational-live-connection",
        ),
        pytest.param(
            interface_error(
                asyncpg.InterfaceError(
                    "cannot perform operation: another operation is in progress"
                )
            ),
            id="interface-another-operation",
        ),
        pytest.param(ValueError("bug"), id="bug"),
    ],
)
def test_other_errors_are_not_transient(exc: Exception) -> None:
    assert is_transient_database_error(exc) is False


@pytest.mark.parametrize(
    ("error", "sqlstate"),
    [
        pytest.param(asyncpg.PostgresConnectionError("x"), "08000", id="08000"),
        pytest.param(asyncpg.ConnectionDoesNotExistError("x"), "08003", id="08003"),
        pytest.param(asyncpg.ConnectionFailureError("x"), "08006", id="08006"),
        pytest.param(
            asyncpg.AdminShutdownError("terminating connection"), "57P01", id="57P01"
        ),
        pytest.param(asyncpg.CrashShutdownError("crash"), "57P02", id="57P02"),
        pytest.param(
            asyncpg.CannotConnectNowError("the database system is starting up"),
            "57P03",
            id="57P03",
        ),
        pytest.param(
            asyncpg.TooManyConnectionsError("sorry, too many clients already"),
            "53300",
            id="53300",
        ),
    ],
)
def test_an_outage_the_server_reports_is_transient(
    error: asyncpg.PostgresError, sqlstate: str
) -> None:
    assert error.sqlstate == sqlstate
    assert is_transient_database_error(server_error(error)) is True


@pytest.mark.parametrize(
    ("error", "sqlstate"),
    [
        # A protocol violation is a driver or proxy fault, not an outage (#4010).
        pytest.param(asyncpg.ProtocolViolationError("x"), "08P01", id="08P01"),
        # A cancelled or timed-out statement, a dropped database and an idle
        # session timed out are not an outage of the server. The engine's own
        # statement bound is the driver's ``TimeoutError``, never a 57014
        # (#4042).
        pytest.param(asyncpg.QueryCanceledError("x"), "57014", id="57014"),
        pytest.param(asyncpg.DatabaseDroppedError("x"), "57P04", id="57P04"),
        pytest.param(asyncpg.IdleSessionTimeoutError("x"), "57P05", id="57P05"),
        # A serialization failure or a deadlock is the transaction's to retry,
        # not the server being unavailable.
        pytest.param(asyncpg.SerializationError("x"), "40001", id="40001"),
        pytest.param(asyncpg.DeadlockDetectedError("x"), "40P01", id="40P01"),
        # Out of disk or memory is not a full connection table.
        pytest.param(asyncpg.DiskFullError("x"), "53100", id="53100"),
        pytest.param(asyncpg.OutOfMemoryError("x"), "53200", id="53200"),
        # Wrong credentials or database are a configuration fault: retrying
        # does not fix them.
        pytest.param(
            asyncpg.InvalidAuthorizationSpecificationError("x"), "28000", id="28000"
        ),
        pytest.param(
            asyncpg.InvalidPasswordError("password authentication failed"),
            "28P01",
            id="28P01",
        ),
        pytest.param(
            asyncpg.InvalidCatalogNameError("database does not exist"),
            "3D000",
            id="3D000",
        ),
    ],
)
def test_another_error_the_server_reports_is_not_transient(
    error: asyncpg.PostgresError, sqlstate: str
) -> None:
    assert error.sqlstate == sqlstate
    assert is_transient_database_error(server_error(error)) is False


def test_a_connection_lost_mid_query_is_transient() -> None:
    lost = asyncpg.ConnectionDoesNotExistError("connection was closed")

    assert is_transient_database_error(server_error(lost, invalidated=True)) is True


def test_a_protocol_violation_is_not_transient_in_any_shape() -> None:
    # The server closes the connection after a protocol violation, so it can
    # arrive invalidated too; the fault is still the driver's or a proxy's.
    violation = asyncpg.ProtocolViolationError("invalid message format")

    assert is_transient_database_error(violation) is False
    assert is_transient_database_error(server_error(violation)) is False
    assert (
        is_transient_database_error(server_error(violation, invalidated=True)) is False
    )


def test_an_error_with_no_sqlstate_is_not_transient() -> None:
    # The dialect's ``Error`` always has the attribute; with no server error
    # behind it, it is ``None``.
    orig = AsyncAdapt_asyncpg_dbapi.Error("no server error")  # type: ignore[no-untyped-call]
    wrapped = sqlalchemy.exc.DBAPIError.instance(
        None, None, orig, AsyncAdapt_asyncpg_dbapi.Error
    )

    assert orig.sqlstate is None
    assert is_transient_database_error(wrapped) is False


def test_a_connect_outage_an_engine_translated_is_transient() -> None:
    translated = DatabaseConnectError("ConnectionRefusedError: refused")
    translated.__cause__ = ConnectionRefusedError(111, "refused")

    assert is_transient_database_error(translated) is True


async def test_an_unreachable_database_raises_a_transient_error() -> None:
    # What the driver really raises when nothing listens, not a hand-built one.
    engine = create_engine("postgresql+asyncpg://u:p@127.0.0.1:5/none")
    try:
        with pytest.raises(Exception) as caught:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
    finally:
        await engine.dispose()
    assert is_transient_database_error(caught.value) is True


def _dialect_error(error: asyncpg.PostgresError) -> Exception:
    # What the dialect's connect raises when the server refuses it: its own
    # ``Error``, carrying the SQLSTATE, which SQLAlchemy wraps only after the
    # hook has seen it.
    orig: Exception = AsyncAdapt_asyncpg_dbapi.Error(error.args[0], error)  # type: ignore[no-untyped-call]
    orig.__cause__ = error
    return orig


@pytest.mark.parametrize(
    ("error", "outage"),
    [
        pytest.param(ConnectionRefusedError(111, "refused"), True, id="refused"),
        pytest.param(
            _dialect_error(asyncpg.TooManyConnectionsError("too many clients")),
            True,
            id="53300-full",
        ),
        pytest.param(
            _dialect_error(asyncpg.CannotConnectNowError("starting up")),
            True,
            id="57P03-starting-up",
        ),
        pytest.param(
            _dialect_error(
                asyncpg.InvalidPasswordError("password authentication failed")
            ),
            False,
            id="credentials-refused",
        ),
    ],
)
async def test_the_connect_hook_types_an_outage_alone(
    monkeypatch: pytest.MonkeyPatch, error: Exception, outage: bool
) -> None:
    # The hook raises an outage at connect as DatabaseConnectError, caused by
    # the driver's error, and any other failure as it was (issue #3994). A
    # server's refusal reaches it as the dialect's bare error, so it reads the
    # SQLSTATE there (issue #4216).
    engine = create_engine("postgresql+asyncpg://u:p@127.0.0.1:5/none")
    translate_connect_outages(engine)

    def _connect(*_args: object, **_kwargs: object) -> object:
        raise error

    monkeypatch.setattr(engine.dialect, "connect", _connect)
    try:
        with pytest.raises(Exception) as caught:
            async with engine.connect():
                pass
    finally:
        await engine.dispose()

    if outage:
        assert type(caught.value) is DatabaseConnectError
        assert caught.value.__cause__ is error
    else:
        assert type(caught.value) is sqlalchemy.exc.DBAPIError
        assert caught.value.orig is error


def _connect_error(cause: Exception) -> DatabaseConnectError:
    error = DatabaseConnectError(f"{type(cause).__name__}: {cause}")
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("exc", "timed_out"),
    [
        pytest.param(DatabaseTimeoutError("no answer"), True, id="statement-bound"),
        pytest.param(_connect_error(TimeoutError()), True, id="connect-bound"),
        pytest.param(
            _connect_error(ConnectionRefusedError(111, "refused")),
            False,
            id="connect-refused",
        ),
        # The pool's wait for a free connection (issue #4051).
        pytest.param(sqlalchemy.exc.TimeoutError("pool"), True, id="pool-bound"),
        # Only the engine's own bound is the database's: a bare one may be a
        # store's or a Worker's.
        pytest.param(TimeoutError(), False, id="bare-timeout"),
    ],
)
def test_a_database_timeout_is_the_engines_bound_running_out(
    exc: Exception, timed_out: bool
) -> None:
    assert is_database_timeout(exc) is timed_out
