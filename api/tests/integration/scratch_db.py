"""Per-run scratch database for the DB-gated integration tests.

``MCD_TEST_DATABASE_URL`` is treated as a *maintenance/base* connection, not the
database the tests run against. Before collection, the test session creates a fresh
``<dbname>_<short-uuid>`` database off that base URL, points ``MCD_TEST_DATABASE_URL``
at it, and drops it on teardown. Two sessions sharing one base URL therefore get
disjoint databases, so the migrations and resets of one cannot race the other's or leave
it orphan tables. A test that needs the schema at head gets the scratch database
recreated as a copy of a template that is migrated once per test process
(``tests/integration/conftest.py``).

``CREATE DATABASE`` / ``DROP DATABASE`` cannot run inside a transaction, so we
talk to the cluster's ``postgres`` maintenance database over a raw ``asyncpg``
connection (which autocommits each statement). The create and drop helpers are
driven from the synchronous pytest session hooks and the template fixture, where no
event loop is running, so they wrap the asyncpg coroutines in ``asyncio.run``. The
per-test reset runs in the test's own loop.

Every database made here is created with ``synchronous_commit`` off, a copy of the
template included: a copy does not take its template's database-level settings. A COMMIT
normally waits for its WAL flush; on a host under writeback pressure that fsync queues
behind every other process's dirty pages, so a migration chain of a few dozen commits
could approach the per-test timeout. Nothing in a database that is dropped at the end of
the run needs to survive a crash. Setting it on the database, not on an engine, covers
every session that connects to it -- the Alembic environment's engine and each test's
own -- whatever flags the cluster was started with.

This is the part the suite can do for itself, and it is partial: a commit that
drops a relation's files (every ``downgrade``, any table rewrite) flushes
synchronously regardless of the setting, and the cluster's own fsyncs still
hold the WAL lock that other commits queue on. Only ``fsync=off`` removes those,
and it is a server-wide setting that no database or session can change for
itself, which is why the README recipe and CI's service carry it.
"""

from __future__ import annotations

import asyncio

import asyncpg
from sqlalchemy.engine.url import make_url


def derive_scratch_url(base_url: str, token: str) -> str:
    """Return ``base_url`` with its database name suffixed by ``_<token>``."""
    url = make_url(base_url)
    return url.set(database=f"{url.database}_{token}").render_as_string(
        hide_password=False
    )


def _asyncpg_dsn(url_str: str, *, database: str) -> str:
    """A libpq DSN for ``database`` on the cluster ``url_str`` points at."""
    url = make_url(url_str).set(drivername="postgresql", database=database)
    return url.render_as_string(hide_password=False)


async def _create(base_url: str, name: str, *, template: str | None = None) -> None:
    source = "" if template is None else f' TEMPLATE "{template}"'
    conn = await asyncpg.connect(_asyncpg_dsn(base_url, database="postgres"))
    try:
        await conn.execute(f'CREATE DATABASE "{name}"{source}')
        await conn.execute(f'ALTER DATABASE "{name}" SET synchronous_commit = off')
    finally:
        await conn.close()


async def _drop(base_url: str, name: str) -> None:
    conn = await asyncpg.connect(_asyncpg_dsn(base_url, database="postgres"))
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await conn.close()


def create_scratch_database(base_url: str, scratch_url: str) -> None:
    """Create the scratch database named in ``scratch_url``."""
    name = make_url(scratch_url).database
    assert name is not None
    asyncio.run(_create(base_url, name))


def drop_scratch_database(base_url: str, scratch_url: str) -> None:
    """Drop the scratch database, evicting any lingering backends first.

    Best-effort: teardown must not mask a test failure, so connection or drop
    errors are swallowed. ``WITH (FORCE)`` (PostgreSQL 13+) evicts open
    connections so an aborted async cleanup cannot pin the database open.
    """
    name = make_url(scratch_url).database
    assert name is not None
    try:
        asyncio.run(_drop(base_url, name))
    except (asyncpg.PostgresError, OSError):
        pass


async def recreate_database(
    base_url: str, url: str, *, template: str | None = None
) -> None:
    """Drop the database ``url`` names and create it again, empty or as a copy of
    ``template``.

    ``WITH (FORCE)`` ends every session still on it, so a transaction a test left
    open cannot hold the drop up. The template must have no session of its own.
    """
    name = make_url(url).database
    assert name is not None
    await _drop(base_url, name)
    await _create(base_url, name, template=template)
