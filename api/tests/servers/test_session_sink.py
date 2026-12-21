"""The session sink propagates a database error that is not a malformed event.

``record_start`` drops a start for a deleted server (a foreign-key violation)
and one whose ``player_ip`` the driver refuses, both pinned on a real database in
``tests/integration/test_game_session_repositories.py``, so the relay keeps
advancing past them. A database error that is neither, such as a lost
connection, propagates, so the relay's at-least-once retry runs (issue #957).
Here the session raises the error SQLAlchemy over asyncpg raises
(``tests/core/fakes.py``), no database needed.
"""

from __future__ import annotations

import datetime as dt
import uuid

import asyncpg
import pytest
import sqlalchemy.exc

from mc_server_dashboard_api.fleet.domain.session_sink import SessionStart
from mc_server_dashboard_api.servers.adapters.session_sink import ServersSessionSink
from tests.core.fakes import DBAPI, server_error, wrap_dialect_error

_START = SessionStart(
    session_id=str(uuid.uuid4()),
    server_id=str(uuid.uuid4()),
    hostname="amber-falcon-42",
    player_ip="203.0.113.7",
    username="steve",
    player_uuid=None,
    started_at=dt.datetime(2026, 8, 1, 12, 0, tzinfo=dt.timezone.utc),
)


class _FailingSession:
    """An async session whose ``execute`` raises ``error``."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def __aenter__(self) -> _FailingSession:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def execute(self, statement: object) -> None:
        raise self._error

    async def rollback(self) -> None:
        return None


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            server_error(
                asyncpg.ConnectionDoesNotExistError(
                    "connection was closed in the middle of operation"
                ),
                invalidated=True,
            ),
            id="lost-connection",
        ),
        # The dialect's error with no driver error behind it, as after DDL from
        # another process (InvalidCachedStatementError).
        pytest.param(
            wrap_dialect_error(DBAPI.Error("no driver error")), id="no-driver"
        ),
    ],
)
async def test_a_database_error_that_is_not_bad_data_propagates(
    error: sqlalchemy.exc.DBAPIError,
) -> None:
    sink = ServersSessionSink(lambda: _FailingSession(error))  # type: ignore[arg-type]

    with pytest.raises(sqlalchemy.exc.DBAPIError) as raised:
        await sink.record_start(_START)

    assert raised.value is error
