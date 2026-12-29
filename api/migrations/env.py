"""Alembic environment: async engine, URL from the app's configuration.

The connection string is a secret (CONFIGURATION.md Section 3), so it is read
from the same ``MCD_API_`` configuration the service uses rather than from
``alembic.ini``. ``target_metadata`` comes from ``model_registry``, which imports
each context's ORM models so their tables register on the shared ``Base.metadata``.
"""

from __future__ import annotations

import asyncio
import sys

from alembic import context

# Registers every ORM model's table on the metadata it exposes.
from model_registry import target_metadata
from sqlalchemy.engine import Connection

from mc_server_dashboard_api.app import _resolve_config_file
from mc_server_dashboard_api.config import describe_settings_error, load_settings
from mc_server_dashboard_api.core.adapters.database import create_engine


def _database_url() -> str:
    # ``_resolve_config_file`` is the app's own ``MCD_API_CONFIG_FILE`` lookup.
    # Without it, Alembic would ignore a configuration file and could run against
    # a different database than the API.
    try:
        settings = load_settings(_resolve_config_file())
    except (ValueError, OSError) as exc:
        # One line, as ``serve`` writes it: pydantic's own message echoes a failed
        # section check's input, the database URL included.
        sys.exit(f"invalid configuration: {describe_settings_error(exc)}")
    return settings.database.url


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def _do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    # Without the configured database bounds: a migration may rewrite a whole
    # table, and the one connection below never waits for the pool.
    engine = create_engine(_database_url())
    async with engine.connect() as connection:
        await connection.run_sync(_do_run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
