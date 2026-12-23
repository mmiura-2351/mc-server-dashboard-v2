"""The servers-context Ports to the Bedrock relay tunnels.

The API keeps a per-server Bedrock relay tunnel credential in memory (the fleet
``BedrockTunnelTable``) that the relay validates a Worker's QUIC dial-out against.
:class:`BedrockTunnelSync` opens or closes a server's tunnel as its observed state
changes. :class:`BedrockTunnelCredentials` forgets the credential of a deleted server:
``validate`` matches on ``(server_id, bedrock_port, token)`` alone, so a stale entry
would keep answering valid for a server that is gone.

The servers domain/application may not import the fleet context (import-linter), so they
depend on these abstractions; the wiring binds them to fleet-backed adapters.
"""

from __future__ import annotations

import abc

from mc_server_dashboard_api.servers.domain.value_objects import ServerId, WorkerId


class BedrockTunnelSync(abc.ABC):
    """Port: open/close a Bedrock tunnel to match observed state.

    The lifecycle's convergences write the observed state through the repository
    directly, so the control-plane sink, which syncs the tunnel for a Worker's report,
    does not see them. This Port lets the application layer invoke the tunnel open/close
    without importing the adapters or fleet context (import-linter).
    """

    @abc.abstractmethod
    async def sync_observed(
        self,
        *,
        server_id: ServerId,
        worker_id: WorkerId,
        bedrock_port: int | None,
        running: bool,
    ) -> None:
        """Open or close the tunnel for ``server_id`` based on ``running``."""


class NullBedrockTunnelSync(BedrockTunnelSync):
    """No-op :class:`BedrockTunnelSync` for callers that never exercise the path."""

    async def sync_observed(
        self,
        *,
        server_id: ServerId,
        worker_id: WorkerId,
        bedrock_port: int | None,
        running: bool,
    ) -> None:
        return None


class BedrockTunnelCredentials(abc.ABC):
    """Port: forget a server's in-memory Bedrock tunnel credential."""

    @abc.abstractmethod
    def close(self, server_id: ServerId) -> None:
        """Forget ``server_id``'s tunnel credential; idempotent if none is held."""


class NullBedrockTunnelCredentials(BedrockTunnelCredentials):
    """No-op :class:`BedrockTunnelCredentials`: forgets nothing.

    The default ``DeleteServer`` carries so its construction sites (and the unit
    tests that do not exercise the relay path) need not wire the real table. The
    application factory injects the fleet-backed adapter when the relay is wired.
    """

    def close(self, server_id: ServerId) -> None:
        return None
