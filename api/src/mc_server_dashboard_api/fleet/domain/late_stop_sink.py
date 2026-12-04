"""The ``LateStopResultSink`` Port: a late ``EXPIRED`` stop answer into state.

A stop dispatch that TIMED OUT or was cancelled abandons its pending future. Its
stop may still be waiting in the server's lane on the Worker, behind a long
hydrate or snapshot. Once the lane frees, the Worker answers ``EXPIRED`` without
running it (issue #3305), and that ``CommandResult`` arrives unmatched. The
control-plane state hands it to this Port, so the stop counts as refused and the
reconciler replays it after the short refused-stop grace rather than the full one
(issue #3736).

Only the answer to the server's LATEST stop dispatch reaches here. Once another
stop or a final snapshot of the server is dispatched, an older stop's late answer
says nothing about what is in flight, and the state drops it.

The servicer is a fleet adapter and must not reach into the servers context, so
it depends on this fleet-domain Port (mirroring :class:`LateSnapshotResultSink`);
the wiring binds it to a servers-backed adapter over the refusal journal. The Port
speaks in plain values, so the fleet domain stays free of the servers types.
"""

from __future__ import annotations

import abc
import datetime as dt


class LateStopResultSink(abc.ABC):
    """Port: record a late ``EXPIRED`` answer to a server's latest stop dispatch."""

    @abc.abstractmethod
    def record_late_expired_stop(
        self, *, server_id: str, received_at: dt.datetime
    ) -> None:
        """Record that ``server_id``'s latest stop dispatch expired unapplied.

        ``received_at`` is the instant the API read the answer off the stream
        (issue #4117). It is in-memory work on the inbound stream and awaits
        nothing.
        """
