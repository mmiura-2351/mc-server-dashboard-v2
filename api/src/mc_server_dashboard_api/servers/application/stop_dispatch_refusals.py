"""Per-server record of the last stop dispatch the Worker REFUSED.

The reconciler waits ``grace_seconds`` before replaying a stale stop, because the
previous dispatch may still be running (``grace_seconds > stop_timeout_seconds``).
A refusal ends that round trip, so the reconciler can retry sooner.

**The row cannot tell the two apart.** A stop whose dispatch the Worker refused
and a stop whose dispatch never happened (the API died between the intent commit
and the dispatch) can leave *identical* rows: ``desired=stopped``,
``observed=running``, still assigned, ``updated_at`` at the commit,
``observed_at`` at the last Worker report. ``observed_state``/``observed_at`` are a
cache of Worker REPORTS, so a refusal must not be written there. The distinction
is carried here instead.

Held in memory. The knowledge is "*this process* dispatched and the Worker
answered", and it is lost exactly when that process dies, which is the case the
full grace exists for. So a restart falls back to the full grace, and no persisted
marker can go stale across one.

An ``EXPIRED`` refusal is recorded as such. The Worker answers it in time only once
the server's lane frees, usually as the command ahead of it reports, so a Worker
report lands with the refusal. ``EXPIRED`` proves the stop was never applied, so
the reconciler does not let a later ``running`` report supersede it. An
``EXPIRED`` answer that arrives after the dispatch timed out is recorded too,
flagged ``late``, when it answers the server's latest stop dispatch: the
control-plane state drops a timed-out stop's record when another stop or a final
snapshot of the server is dispatched, at the same points that call :meth:`forget`.
The reconciler credits a late entry only on a row still observed ``running``.

Size: at most one entry per server that had a refused stop during this process's
lifetime. Deleting a server leaves its entry, which is unreachable: the reconciler
only looks up rows that exist, and server ids are never reused.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandOutcome,
    CommandStatus,
)
from mc_server_dashboard_api.servers.domain.value_objects import ServerId


@dataclass(frozen=True)
class _Refusal:
    at: dt.datetime
    expired: bool
    late: bool = False


@dataclass
class StopDispatchRefusals:
    """When each server's last stop dispatch was refused, if it was, and whether
    that refusal was ``EXPIRED``."""

    _refusals: dict[ServerId, _Refusal] = field(default_factory=dict)

    def forget(self, server_id: ServerId) -> None:
        """Drop any recorded verdict, because a new dispatch is being attempted.

        Called BEFORE every stop dispatch, so a recorded refusal only ever
        describes the LATEST attempt. Without it a dispatch that timed out, whose
        stop the Worker may still be executing, would inherit the previous
        attempt's verdict and get the short grace.

        Also called before every final-snapshot dispatch: the process is gone by
        then, so the refused stop no longer describes the row.

        On both stop dispatch paths, nothing awaits between this call and the
        dispatch registering its command, which drops the record of any older
        timed-out stop of the server. So an older stop's late ``EXPIRED`` answer
        cannot land in between and be recorded for the new attempt. The
        final-snapshot path reads the row in between, so one can land there; the
        row is at rest by then, and only a newer intent commit, which supersedes
        the entry, takes it back to ``running``.
        """
        self._refusals.pop(server_id, None)

    def record_refusal(
        self, server_id: ServerId, *, outcome: CommandOutcome, at: dt.datetime
    ) -> None:
        """Record ``outcome`` as the settled verdict of a stop dispatch at ``at``.

        ``at`` is the instant the API read the Worker's answer, so a report read
        after the answer supersedes the verdict, however long the answer waited to
        be handled.

        Recorded only when the outcome PROVES nothing is in flight for the server:

        * The Worker returned a result at all, which ends the dispatch's round
          trip. A timeout or a disconnect, where the command may still be
          executing, never reaches here: the seam raises
          ``WorkerUnavailableError`` instead of answering.
        * The result is not ``BUSY``, by which the Worker says that ANOTHER
          mutating command is in flight for the id, or its own converger resolving
          a failed-stop orphan. A reconciler retry would only collect another
          ``BUSY``.

        Whether the refusal was ``EXPIRED`` is kept with it: that answer proves the
        stop was never applied, which lets the reconciler keep the short grace past
        a Worker report that arrives with it.
        """

        if outcome.success or outcome.status is CommandStatus.BUSY:
            return
        self._refusals[server_id] = _Refusal(
            at=at, expired=outcome.status is CommandStatus.EXPIRED
        )

    def record_late_expired(self, server_id: ServerId, *, at: dt.datetime) -> None:
        """Record an ``EXPIRED`` answer that arrived after the stop timed out.

        Only the answer to the server's latest stop dispatch is passed here. The
        round trip has ended and the stop was never applied, as for an ``EXPIRED``
        answer in time, so it is recorded as one, flagged ``late``. ``at`` is the
        instant the API read the answer.
        """

        self._refusals[server_id] = _Refusal(at=at, expired=True, late=True)

    def refused_at(self, server_id: ServerId) -> dt.datetime | None:
        """Return when this server's last stop dispatch was refused, else ``None``."""

        refusal = self._refusals.get(server_id)
        return None if refusal is None else refusal.at

    def expired(self, server_id: ServerId) -> bool:
        """Return whether this server's last stop dispatch was refused ``EXPIRED``."""

        refusal = self._refusals.get(server_id)
        return refusal is not None and refusal.expired

    def late(self, server_id: ServerId) -> bool:
        """Return whether this server's last stop refusal is a late ``EXPIRED``."""

        refusal = self._refusals.get(server_id)
        return refusal is not None and refusal.late
