"""Shared fixtures for ``tests/integration``.

``migrated_database`` hands a test the run's scratch database at head without running
the migration chain: it copies a template that is migrated once per test process.
``engine`` is an engine on it. The tests of a migration, and the others that call
``upgrade_to``, run the real chain instead.

``assert_max_queries`` lets a DB-integration test pin a repository's or endpoint's SQL
query budget directly, rather than only through call-shape assertions against a stubbed
repository.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractContextManager, contextmanager

import pytest
from sqlalchemy import event, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from tests.integration.migrate import upgrade_head
from tests.integration.scratch_db import (
    create_scratch_database,
    derive_scratch_url,
    drop_scratch_database,
    recreate_database,
)


@pytest.fixture(scope="session")
def migrated_template() -> Iterator[str]:
    """The name of a database at head, migrated once per test process.

    A copy fails while its template has a session, so the Alembic URL that the
    migration sets is put back, and nothing in this process dials the template
    afterwards. The template is dropped at the end of the session.
    """
    base_url = os.environ["MCD_TEST_DATABASE_URL_BASE"]
    template_url = derive_scratch_url(os.environ["MCD_TEST_DATABASE_URL"], "template")
    create_scratch_database(base_url, template_url)
    try:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setenv("MCD_API_DATABASE__URL", template_url)
            asyncio.run(upgrade_head(template_url))
        name = make_url(template_url).database
        assert name is not None
        yield name
    finally:
        drop_scratch_database(base_url, template_url)


@pytest.fixture
async def migrated_database(migrated_template: str) -> AsyncIterator[str]:
    """The URL of the run's scratch database, made a fresh copy of the template.

    It is left empty afterwards: a test on the real chain starts with
    ``downgrade base``, which the rows another test left can refuse.
    """
    base_url = os.environ["MCD_TEST_DATABASE_URL_BASE"]
    url = os.environ["MCD_TEST_DATABASE_URL"]
    await recreate_database(base_url, url, template=migrated_template)
    yield url
    await recreate_database(base_url, url)


@pytest.fixture
async def engine(migrated_database: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(migrated_database)
    try:
        yield eng
    finally:
        await eng.dispose()


@pytest.fixture
def assert_max_queries(
    engine: AsyncEngine,
) -> Callable[[int], AbstractContextManager[None]]:
    """Context-manager factory: fail if the wrapped block runs too many queries.

    Counts SQL statements via the ``before_cursor_execute`` event registered on
    ``engine``'s underlying sync engine (the documented way to hook SQLAlchemy
    events onto an :class:`AsyncEngine`) -- the actual statements the DB driver
    executes, so it cannot be fooled by call-count stubbing at the repository
    boundary. The listener is scoped to this one engine and torn down when the
    block exits, so it does not leak across tests. Usage::

        async with ServersUnitOfWork(factory) as uow:
            with assert_max_queries(1):
                await uow.plugins.enabled_geyser_server_ids(server_ids)
    """

    @contextmanager
    def _assert_max_queries(limit: int) -> Iterator[None]:
        count = 0

        def _count(*_args: object, **_kwargs: object) -> None:
            nonlocal count
            count += 1

        sync_engine = engine.sync_engine
        event.listen(sync_engine, "before_cursor_execute", _count)
        try:
            yield
        finally:
            event.remove(sync_engine, "before_cursor_execute", _count)
        assert count <= limit, f"expected at most {limit} queries, executed {count}"

    return _assert_max_queries
