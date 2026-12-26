"""Startup sweep that gives Geyser servers a missing Bedrock port.

A server that got a Geyser plugin it loads while ``relay.bedrock_enabled`` was
off has no ``bedrock_port``, so once the operator turns it on and restarts the
API that server is still not Bedrock-joinable. :class:`SweepBedrockPorts` runs at
startup while Bedrock is enabled and allocates the port. Servers that already
have one are skipped, and ``UNIQUE(bedrock_port)`` backstops a concurrent racer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.errors import PortRangeExhaustedError
from mc_server_dashboard_api.servers.domain.ports import (
    PortRange,
    pick_lowest_free_port,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork

_LOG = logging.getLogger(__name__)


@dataclass
class SweepBedrockPorts:
    """Allocate ``bedrock_port`` for every server that loads a Geyser and has none."""

    uow: UnitOfWork
    port_range: PortRange
    clock: Clock

    async def __call__(self) -> int:
        async with self.uow as uow:
            all_servers = await uow.servers.list_all()
            candidates = [s for s in all_servers if s.bedrock_port is None]
            if not candidates:
                return 0
            candidate_ids = [s.id for s in candidates]
            geyser_ids = await uow.plugins.enabled_geyser_server_ids(candidate_ids)
            if not geyser_ids:
                return 0
            taken = await uow.servers.list_bedrock_ports()
            now = self.clock.now()
            count = 0
            for server in candidates:
                if server.id not in geyser_ids:
                    continue
                try:
                    port = pick_lowest_free_port(self.port_range, taken=taken)
                except PortRangeExhaustedError:
                    _LOG.warning(
                        "bedrock gate-flip sweep: port range exhausted after "
                        "allocating %d server(s); remaining servers skipped",
                        count,
                    )
                    break
                server.bedrock_port = port
                server.updated_at = now
                await uow.servers.update(server)
                taken.add(port)
                count += 1
            await uow.commit()
        if count:
            _LOG.info(
                "bedrock gate-flip sweep: allocated bedrock_port for %d server(s)",
                count,
            )
        return count
