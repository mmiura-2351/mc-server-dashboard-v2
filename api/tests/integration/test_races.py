"""Tests for the shared race-test harness in ``tests/integration/races.py``.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (a real PostgreSQL); skipped
otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import text

from tests.integration.races import race_database
from tests.integration.scratch_db import recreate_database

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)


async def test_race_engine_commits_do_not_wait_for_the_wal_flush() -> None:
    # A commit that waits for its fsync can take tens of seconds on a host under
    # writeback pressure, far past the harness's bounds.
    assert _DB_URL is not None
    async with race_database(_DB_URL) as engine, engine.connect() as conn:
        setting = (await conn.execute(text("SHOW synchronous_commit"))).scalar_one()

    assert setting == "off"


async def test_the_reset_ends_a_transaction_a_failed_test_left_open(
    migrated_database: str,
) -> None:
    # A race test that fails before resuming its paused transaction leaves it
    # open with its locks held. The reset after the test must go through it.
    async with race_database(migrated_database) as engine:
        leftover = await engine.connect()
        await leftover.execute(text('LOCK TABLE "user" IN ACCESS SHARE MODE'))
        pid = (await leftover.execute(text("SELECT pg_backend_pid()"))).scalar_one()

        await recreate_database(
            os.environ["MCD_TEST_DATABASE_URL_BASE"], migrated_database
        )

        async with engine.connect() as conn:
            alive = (
                await conn.execute(
                    text("SELECT count(*) FROM pg_stat_activity WHERE pid = :pid"),
                    {"pid": pid},
                )
            ).scalar_one()
        await leftover.invalidate()

    assert alive == 0
