"""The ``BedrockTunnelReopener`` Port: re-send the open of every live Bedrock tunnel.

The API keeps Bedrock tunnel tokens in process memory only, and it can send an
``OpenBedrockTunnel`` only while a relay registration is stored, which a
restarted API process lacks. A Worker's status resync that lands before the
relay's first ``Register`` therefore opens nothing, and nothing would re-send
the open later. So on each ``Register`` until a call completes for the stored
registration, the RelayService servicer asks this Port to re-send the open of
every server observed running with a Bedrock port: with a token the process
knows, and with the relay endpoint and CA it just stored.

The servicer is a fleet adapter and must not reach into the servers domain, so
it depends on this fleet-domain Port; the wiring binds it to the servers-backed
Bedrock tunnel syncer.
"""

from __future__ import annotations

import abc


class BedrockTunnelReopener(abc.ABC):
    """Port: re-send ``OpenBedrockTunnel`` for every running Bedrock server."""

    @abc.abstractmethod
    async def reopen_running(self) -> None:
        """Send the open of each server observed running with a Bedrock port.

        A server whose row changed since it was listed (no longer running, or
        moved to another Worker or port) is skipped: the write that changed it
        drives its own open or close. Returns only when every listed server
        was handled; raises when the listing or any server failed, so that
        the caller calls it again. The caller may also cancel a call that
        takes too long, and calls it again later. A call for the same relay
        registration as one that raised or was cancelled skips the servers
        that one handled, so successive calls cut short each get further.
        """


class NullBedrockTunnelReopener(BedrockTunnelReopener):
    """No-op :class:`BedrockTunnelReopener` for callers that never exercise it."""

    async def reopen_running(self) -> None:
        return None
