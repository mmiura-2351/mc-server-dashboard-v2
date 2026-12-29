"""retire FR-BAK-3 backup_interval_hours into a backup schedule

Data only. Replaces the ``backup_interval_hours`` key of ``server.config``
(FR-BAK-3) with an equivalent row of the ``schedule`` table, so that one scheduler
runs every backup.

**Upgrade.** For every server whose config holds the key:

- An invalid value is logged at WARNING and creates no schedule. A server create
  did not validate the key, so any JSON value can be stored, and the runner could
  not load a schedule made from an invalid one. Aborting the upgrade for it would
  be worse than losing it.
- A valid value becomes an enabled ``backup`` schedule with that interval. Its name
  is ``"Scheduled backup"``, or ``"Scheduled backup N"`` where the server already
  has a schedule of that name (``UNIQUE(server_id, name)``).
- ``next_run_at`` is set to a random time within the first hour: the runner never
  picks up an enabled schedule whose ``next_run_at`` is NULL, and the randomness
  keeps the servers from all backing up at once. The offset is computed in Python,
  because the same arithmetic in SQL fails on asyncpg's untyped parameters.
- The key is removed from the config.

**Downgrade.** Lossy. Every enabled ``backup`` schedule whose interval is a whole
number of hours becomes the key again and is deleted, also one that was created as
a schedule. Its name and run history are lost, and of several on one server only
the last one's interval is kept. A schedule with any other interval stays, and a
value the upgrade dropped does not return.

Revision ID: 0031_retire_backup_interval
Revises: 0030_schedule_permissions
Create Date: 2026-07-12
"""

from __future__ import annotations

import logging
import random
import uuid
from collections.abc import Sequence
from decimal import Decimal

import sqlalchemy as sa
from alembic import op

revision: str = "0031_retire_backup_interval"
down_revision: str | None = "0030_schedule_permissions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOG = logging.getLogger(__name__)

_SECONDS_PER_HOUR = 3600
_BASE_NAME = "Scheduled backup"
# ``interval_seconds`` is int4, and a value past it would abort the migration.
_MAX_HOURS = (2**31 - 1) // _SECONDS_PER_HOUR

_INSERT_SCHEDULE = sa.text(
    "INSERT INTO schedule (id, server_id, name, action, payload, cron, "
    "interval_seconds, timezone, enabled, next_run_at, last_run_at, created_by, "
    "created_at, updated_at) VALUES "
    "(:id, :server_id, :name, 'backup', '{}'::jsonb, NULL, :interval_seconds, "
    "'UTC', true, "
    "now() + make_interval(secs => CAST(:offset_seconds AS double precision)), "
    "NULL, NULL, now(), now())"
)


def _valid_hours(raw: str | None, typ: str | None) -> int | None:
    """The value as a whole number of hours, or ``None`` if invalid.

    Valid is a JSON number, integral, from 1 to ``_MAX_HOURS``.
    """

    if typ != "number" or raw is None:
        return None
    value = Decimal(raw)
    if value < 1 or value > _MAX_HOURS or value != value.to_integral_value():
        return None
    return int(value)


def _unique_name(conn: sa.engine.Connection, server_id: uuid.UUID) -> str:
    """A ``"Scheduled backup"`` name that no schedule of this server has."""

    existing = {
        row[0]
        for row in conn.execute(
            sa.text("SELECT name FROM schedule WHERE server_id = :sid"),
            {"sid": server_id},
        )
    }
    if _BASE_NAME not in existing:
        return _BASE_NAME
    suffix = 2
    while f"{_BASE_NAME} {suffix}" in existing:
        suffix += 1
    return f"{_BASE_NAME} {suffix}"


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT id, config->>'backup_interval_hours' AS raw, "
            "jsonb_typeof(config->'backup_interval_hours') AS typ "
            "FROM server WHERE jsonb_exists(config, 'backup_interval_hours') "
            "ORDER BY created_at"
        )
    ).fetchall()
    for server_id, raw, typ in rows:
        hours = _valid_hours(raw, typ)
        if hours is None:
            _LOG.warning(
                "server %s carried an invalid backup_interval_hours value %r; "
                "stripping the key WITHOUT creating a backup schedule — "
                "recreate the cadence as a schedule manually if it was wanted",
                server_id,
                raw,
            )
        else:
            interval_seconds = hours * _SECONDS_PER_HOUR
            offset_seconds = random.random() * min(  # noqa: S311 - jitter, not crypto
                interval_seconds, _SECONDS_PER_HOUR
            )
            conn.execute(
                _INSERT_SCHEDULE,
                {
                    "id": uuid.uuid4(),
                    "server_id": server_id,
                    "name": _unique_name(conn, server_id),
                    "interval_seconds": interval_seconds,
                    "offset_seconds": offset_seconds,
                },
            )
        conn.execute(
            sa.text(
                "UPDATE server SET config = config - 'backup_interval_hours', "
                "updated_at = now() WHERE id = :id"
            ),
            {"id": server_id},
        )


def downgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT id, server_id, interval_seconds FROM schedule "
            "WHERE action = 'backup' AND enabled = true AND cron IS NULL "
            "AND mod(interval_seconds, :hour) = 0 "
            "ORDER BY created_at"
        ),
        {"hour": _SECONDS_PER_HOUR},
    ).fetchall()
    for schedule_id, server_id, interval_seconds in rows:
        conn.execute(
            sa.text(
                "UPDATE server SET config = jsonb_set("
                "config, '{backup_interval_hours}', "
                "to_jsonb(CAST(:hours AS integer))), "
                "updated_at = now() WHERE id = :sid"
            ),
            {"hours": interval_seconds // _SECONDS_PER_HOUR, "sid": server_id},
        )
        conn.execute(
            sa.text("DELETE FROM schedule WHERE id = :id"),
            {"id": schedule_id},
        )
