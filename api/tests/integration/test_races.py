"""Tests for the shared race-test harness in ``tests/integration/races.py``.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (a real PostgreSQL); skipped
otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import text

from tests.integration.races import race_database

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
