"""The ``BedrockTunnelReopener`` Port: re-send the open of every live Bedrock tunnel.

The API keeps Bedrock tunnel tokens in process memory only, and it can send an
``OpenBedrockTunnel`` only while a relay registration is stored, which a
restarted API process lacks. A Worker's status resync that lands before the
relay's first ``Register`` therefore opens nothing, and nothing would re-send
the open later. So from each change of the stored registration until a call
completes, the RelayService servicer asks this Port, on each ``Register``, to
re-send the open of every server observed running with a Bedrock port that no
earlier call since the change has handled: with a token the process knows, and
with the relay endpoint and CA it stored.

The servicer is a fleet adapter and must not reach into the servers domain, so
it depends on this fleet-domain Port; the wiring binds it to the servers-backed
Bedrock tunnel syncer.
"""

from __future__ import annotations

import abc


class BedrockTunnelReopener(abc.ABC):
    """Port: re-send ``OpenBedrockTunnel`` for every running Bedrock server."""

    @abc.abstractmethod
    async def reopen_running(self, handled: set[str]) -> None:
        """Send the open of each server observed running with a Bedrock port.

        Skips each server whose id is in ``handled``, and adds a server's id
        to it once that server is handled. A server whose row changed since
        it was listed (no longer running, or moved to another Worker or port)
        is skipped: the write that changed it drives its own open or close.
        Returns only when every listed server was handled; raises when the
        listing or any server failed, so that the caller calls it again. The
        caller may also cancel a call that takes too long, and calls it again
        later. The caller passes the same set to each call for one change of
        the relay registration and a new set after each change, so that
        successive calls cut short each get further.
        """


class NullBedrockTunnelReopener(BedrockTunnelReopener):
    """No-op :class:`BedrockTunnelReopener` for callers that never exercise it."""

    async def reopen_running(self, handled: set[str]) -> None:
        return None
