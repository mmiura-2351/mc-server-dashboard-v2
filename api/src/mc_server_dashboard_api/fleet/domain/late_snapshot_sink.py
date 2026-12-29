"""The ``LateSnapshotResultSink`` Port: late final-snapshot results into state.

A final-snapshot dispatch that TIMED OUT or was cancelled abandons its pending future,
leaving the stopped or crashed server assigned and held for the reconciler's stale-stop
arm to clear once grace lapses. When the Worker later
reports the snapshot's outcome — a failure, canonically a ``TRANSFER_FAILED`` once
the worker's transfer bound aborts the upload but potentially any
failure, or a late SUCCESS when the publish landed but the response was slow —
that ``CommandResult`` arrives unmatched (no pending future). Rather than drop it
and wait out grace, the control-plane state hands it — the Worker's failure detail
included — to this Port, which can release the held assignment minutes earlier.

The servicer is a fleet adapter and must not reach into the servers domain, so it
depends on this fleet-domain Port (mirroring :class:`ServerStateSink`); the wiring
binds it to a servers-backed adapter that runs the guarded clear.

The Port speaks in plain values (worker id string, server id string) so the fleet
domain stays free of the servers domain's types; the adapter translates them at
the seam.
"""

from __future__ import annotations

import abc
import datetime as dt

from mc_server_dashboard_api.fleet.domain.control_plane import (
    CommandResultCode,
    TransferFailureReason,
)


class LateSnapshotResultSink(abc.ABC):
    """Port: settle a held assignment on a late final-snapshot result."""

    @abc.abstractmethod
    async def clear_held_assignment_on_late_snapshot(
        self,
        *,
        server_id: str,
        worker_id: str,
        code: CommandResultCode,
        message: str | None,
        transfer_failure_reason: TransferFailureReason,
        received_at: dt.datetime,
        retry: bool = False,
        hold: dt.datetime | None = None,
    ) -> None:
        """Settle ``server_id``'s held assignment on a late snapshot result.

        Invoked only for an unmatched ``CommandResult`` that the control-plane
        state recognises as a snapshot it dispatched to ``worker_id`` whose future was
        already abandoned (a dispatch timeout or cancellation). The adapter runs the
        same
        guarded clear the final-snapshot path uses: it matches only a still
        desired=stopped row still assigned to ``worker_id`` — so a report from a
        worker that no longer owns the server clears nothing (the guarded UPDATE
        enforces it), and a row a racing start re-placed
        is left untouched.

        ``code`` is the result's code: ``OK`` for a late SUCCESS (the publish
        landed; the clear is the same release the on-time success would have run),
        any other for a failure, which leaves publication unconfirmed and means a
        later cross-worker re-placement may lose progression since the last periodic
        snapshot. A failure releases nothing while the data plane still commits an
        upload of the server from ``worker_id``, nor does any result while another stop
        convergence of the server is in flight. A late ``BUSY`` or
        ``UNAVAILABLE`` releases nothing: the Worker refused the snapshot and still
        holds the working set it owes, so the row stays held and records the
        refusal.

        ``message`` is the Worker's failure detail, the only text that names WHY the
        snapshot failed (a misconfigured data-plane URL, an auth error, a storage
        outage), falling back to the result's error code when the
        Worker sent no text; ``None`` on a late SUCCESS, which has no failure to
        explain. The caller resolves it, so a failed result always carries something to
        log.

        ``transfer_failure_reason`` is the result's reason, ``UNSPECIFIED`` when
        it names none. A ``WORKING_SET_CORRUPT`` is the Worker's verdict that the
        set it still holds is torn, so the release marks the row with that
        Worker, as the stop's own answer would have.

        ``received_at`` is the instant the API read the result off the stream,
        which each held retry of it carries too. A failed write
        of the release, and a refusal, are recorded for the reconciler with it,
        so a report the API read after the result supersedes the record.

        ``retry`` marks a retry of a result whose earlier attempt failed. That
        attempt may have committed the release with its answer lost, so a retry
        that finds the row already released under the stopped intent announces
        and logs the release, as that attempt would have.

        ``hold`` is the hold the snapshot was dispatched to settle: the row's
        ``updated_at`` as the stop read it before the dispatch, ``None`` when the
        row was gone. Between a failed attempt and its retry, a
        start can place the server on the same Worker again and a stop hold it
        there. So a retry that finds the row held by ``worker_id`` under another
        stamp leaves it: that hold waits on its own snapshot.
        """
