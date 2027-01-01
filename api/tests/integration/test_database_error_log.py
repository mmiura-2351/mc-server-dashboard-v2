"""A failed insert is logged with its statement and without its bound values.

Drives the real app against PostgreSQL. A trigger fails each insert of a user and
of a refresh token with a full disk's error (SQLSTATE 53100), which is not an
outage, so the request answers 500 and its traceback is logged at ERROR. The
values bound to those inserts include a password hash and a refresh token's hash,
which a log must not carry (REQUIREMENTS.md NFR-OBS-1).

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import dataclasses
import logging
import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import bcrypt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import create_async_engine

from mc_server_dashboard_api.app import create_app
from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.dependencies import get_current_user
from mc_server_dashboard_api.identity.adapters.unit_of_work import SqlAlchemyUnitOfWork
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.logging import TextFormatter
from tests.client_utils import enter_client
from tests.identity.fakes import make_user
from tests.integration.migrate import downgrade_base, upgrade_head

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_PASSWORD = "Wm7!qz#Lp2vT"
_DISK_FULL = "could not extend file: No space left on device"
_FAIL_INSERTS = (
    "CREATE OR REPLACE FUNCTION disk_full() RETURNS trigger LANGUAGE plpgsql AS "
    f"$$ BEGIN RAISE EXCEPTION '{_DISK_FULL}' USING ERRCODE = '53100'; END $$",
    'CREATE TRIGGER disk_full BEFORE INSERT ON "user" '
    "FOR EACH ROW EXECUTE FUNCTION disk_full()",
    "CREATE TRIGGER disk_full BEFORE INSERT ON refresh_token "
    "FOR EACH ROW EXECUTE FUNCTION disk_full()",
)


async def _execute(*statements: str) -> None:
    assert _DB_URL is not None
    engine = create_async_engine(_DB_URL)
    try:
        async with engine.begin() as conn:
            for statement in statements:
                await conn.execute(text(statement))
    finally:
        await engine.dispose()


@pytest.fixture
async def admin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[User]:
    """A platform admin and ``alice``, after which every user and refresh-token
    insert fails."""

    assert _DB_URL is not None
    monkeypatch.setenv("MCD_API_DATABASE__URL", _DB_URL)
    monkeypatch.setenv("MCD_API_STORAGE__BACKEND", "fs")
    monkeypatch.setenv("MCD_API_STORAGE__FS__ROOT", str(tmp_path / "store"))
    # bcrypt rather than argon2: the login verifies alice's password, and an
    # argon2 verify fails now and then on this suite's hosts (docs/dev/AGENTS.md
    # Section 3).
    monkeypatch.setenv("MCD_API_AUTH__PASSWORD__HASH", "bcrypt")
    await downgrade_base(_DB_URL)
    await upgrade_head(_DB_URL)
    admin = make_user(username="root", email="root@example.com", is_platform_admin=True)
    alice = dataclasses.replace(
        make_user(),
        password_hash=bcrypt.hashpw(_PASSWORD.encode(), bcrypt.gensalt()).decode(),
    )
    engine = create_async_engine(_DB_URL)
    try:
        async with SqlAlchemyUnitOfWork(create_session_factory(engine)) as uow:
            await uow.users.add(admin)
            await uow.users.add(alice)
            await uow.commit()
    finally:
        await engine.dispose()
    await _execute(*_FAIL_INSERTS)
    try:
        yield admin
    finally:
        await _execute("DROP FUNCTION disk_full() CASCADE")
        await downgrade_base(_DB_URL)


def _bound_to_inserts(app: FastAPI) -> list[tuple[str, Any]]:
    """Each insert the app's engine sends from now on, with its bound values."""

    sent: list[tuple[str, Any]] = []

    def _record(
        _conn: object,
        _cursor: object,
        statement: str,
        parameters: Any,
        *_args: object,
    ) -> None:
        if statement.startswith("INSERT INTO"):
            sent.append((statement, parameters))

    event.listen(app.state.engine.sync_engine, "before_cursor_execute", _record)
    return sent


def _assert_logged_without_values(
    caplog: pytest.LogCaptureFixture, table: str, sent: list[tuple[str, Any]]
) -> None:
    __tracebackhide__ = True
    [record] = [
        r
        for r in caplog.records
        if r.name == "mc_server_dashboard_api.http_problem"
        and r.levelno == logging.ERROR
    ]
    logged = TextFormatter().format(record)
    insert = f"INSERT INTO {table} "
    [values] = [
        parameters for statement, parameters in sent if statement.startswith(insert)
    ]
    assert _DISK_FULL in logged
    assert insert in logged
    assert "[parameters:" not in logged
    for value in values:
        if isinstance(value, str | uuid.UUID):
            assert str(value) not in logged, f"{table} insert logged a bound value"


def test_a_failed_insert_logs_its_statement_and_no_bound_value(
    admin: User, caplog: pytest.LogCaptureFixture
) -> None:
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: admin
    client = enter_client(TestClient(app, raise_server_exceptions=False))
    sent = _bound_to_inserts(app)

    created = client.post(
        "/api/admin/users",
        json={"username": "carol", "email": "carol@example.com", "password": _PASSWORD},
    )
    assert created.status_code == 500, created.text
    _assert_logged_without_values(caplog, '"user"', sent)

    caplog.clear()
    logged_in = client.post(
        "/api/auth/login", json={"username": "alice", "password": _PASSWORD}
    )
    assert logged_in.status_code == 500, logged_in.text
    _assert_logged_without_values(caplog, "refresh_token", sent)
