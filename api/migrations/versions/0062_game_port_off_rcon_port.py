"""server: move a game port off the RCON port

Every server's ``server.properties`` carries ``rcon.port=25575``, and
``server-port`` is the row's ``game_port``. A row whose ``game_port`` is 25575
puts the game listener and RCON on one port. The allocator no longer assigns
that port, but a row that got it earlier keeps it.

The upgrade moves that row (``UNIQUE(game_port)`` admits at most one) by the
allocator's rule: the lowest port of ``ports.range_start`` ..
``ports.range_end``, read from the configuration as the API reads it, that no
other server holds and that is neither 25575 nor one of the relay's host binds
``relay.game_port`` and ``relay.tunnel_port``. The relay binds are skipped
whether or not the relay is enabled: the bundled ``migrate`` service is not
given ``relay.enabled``, and a skipped port only narrows the choice. The port
and the rule are written out here, so the migration does not change when the
app's do. When no port is free the upgrade raises and changes nothing. It logs
a WARNING naming the server and both ports. The server's next start or restart
writes the new port into its ``server.properties``.

Downgrade changes nothing: putting the server back on 25575 would restore the
conflict.

Revision ID: 0062_game_port_off_rcon_port
Revises: 0061_grant_server_community
Create Date: 2026-12-21
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from alembic import op
from sqlalchemy import text

revision: str = "0062_game_port_off_rcon_port"
down_revision: str | None = "0061_grant_server_community"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOG = logging.getLogger(__name__)

_RCON_PORT = 25575


def upgrade() -> None:
    # What env.py imports to read the database URL. Imported here, not at
    # module level: every Alembic command loads every revision file.
    from mc_server_dashboard_api.app import _resolve_config_file
    from mc_server_dashboard_api.config import load_settings

    bind = op.get_bind()
    row = bind.execute(
        text("SELECT id, name FROM server WHERE game_port = :port"),
        {"port": _RCON_PORT},
    ).one_or_none()
    if row is None:
        return
    server_id, name = row
    settings = load_settings(_resolve_config_file())
    start, end = settings.ports.range_start, settings.ports.range_end
    reserved = {_RCON_PORT, settings.relay.game_port, settings.relay.tunnel_port}
    taken = set(
        bind.execute(
            text("SELECT game_port FROM server WHERE game_port IS NOT NULL")
        ).scalars()
    )
    port = next(
        (p for p in range(start, end + 1) if p not in taken and p not in reserved),
        None,
    )
    if port is None:
        raise RuntimeError(
            f"Cannot move server {name!r} ({server_id}) off game port "
            f"{_RCON_PORT}, the RCON port: no free port in {start}-{end}"
        )
    bind.execute(
        text("UPDATE server SET game_port = :port, updated_at = now() WHERE id = :id"),
        {"port": port, "id": server_id},
    )
    _LOG.warning(
        "Moved server %r (%s) from game port %d, the RCON port, to %d; it "
        "listens there from its next start or restart",
        name,
        server_id,
        _RCON_PORT,
        port,
    )


def downgrade() -> None:
    pass
