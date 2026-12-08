"""Per-server record of a finished stop whose database write failed (issue #3441).

When the Worker confirms a stop, the API writes the result in steps: observed
``stopped``, the final snapshot, then the release of the held assignment. A late
result for an abandoned final snapshot is written the same way, and so is the
stale-assignment release of a row the Worker reported ``stopped`` or ``crashed``
(issue #3619). If one of these writes fails (canonically a database outage), the
row stays diverged and still assigned, and nothing on it says the stop finished. It
is then identical to a stop that may never have been dispatched, so the reconciler
waits the full ``grace_seconds`` (660 s) before it converges the row.

Two floors make up that grace on the stop side, and this record satisfies both:

* #930, ``> stop_timeout_seconds``: never re-send a stop whose first dispatch may
  still be running. Here the Worker answered the stop, so that round trip is over,
  or reported the process gone, so the row owes no stop until a newer report, which
  supersedes the record.
* #847, ``> snapshot_timeout_seconds``: never release an assignment while a final
  snapshot may still be uploading. The record is made only when the Worker can
  send no more of one: before this flow dispatched its final snapshot, after a
  final snapshot that settled, on the late result of an abandoned one, or with
  none dispatched once the Worker's session has ended. Or after a reconnect
  retired one: the
  Worker sends nothing more of it, though the data plane may still commit a body
  of it that it holds, and the snapshot the retry takes waits for that upload if
  it fails (issue #4004).

So the reconciler can take the short ``refused_stop_grace_seconds`` for either
stop-side action (``redispatch_stop`` or ``clear_stale_assignment``), as it does for
a refused stop (``stop_dispatch_refusals.py``, issue #2478). The owed action itself
is unchanged.

A final snapshot the Worker refuses ``BUSY`` or ``UNAVAILABLE`` is recorded here
too, once it is answered (issue #3697). The row stays held, so this is not a stop
whose write failed, but the two floors hold the same way: the Worker answered,
and the retry the short grace allows only re-drives the snapshot, so the row is
released only once a snapshot settles. Each refused retry records it again.

So is a final snapshot that a reconnect retired (issue #4007): the Worker's new
session registered before the API read it disconnected, so it reads connected
with no drop instant. The row stays held, as after any session end. That
registration marked it ``unknown`` first (issue #4463), unless it reads
``crashed``, so the retry sends the stop again, which the #930 floor allows as
the Worker answered the stop or reported the process gone, and takes the
snapshot on its ``SERVER_NOT_FOUND`` answer; a ``crashed`` row gets the snapshot
again. A session end the API saw as a drop is
not recorded: that Worker may be back with the working set, and the row waits
the full grace from the drop.

Like a refusal that was not ``EXPIRED``, the record only counts while
it is the most recent thing known about the row: a newer intent commit or Worker
report supersedes it. The refusal record's ``EXPIRED`` exception (issue #3682) does
not apply here.

:meth:`forget` runs before every stop and every final-snapshot dispatch, so a
recorded entry only ever follows the latest dispatch. A dispatch that then times
out leaves no entry, and the full grace covers it, because the command may still be
running.

Held in memory, deliberately, for the same reasons as the refusal record. The
knowledge is "*this process* saw the stop finish", and an API restart loses it. The
full grace then applies again, which is the conservative answer, and no persisted
marker can go stale across a restart. A write that failed because the database is
down could not have persisted a marker anyway.

Size: one timestamp per server at most. An entry that is never forgotten (the row
converged by some path that dispatched nothing) is unreachable, because the
reconciler only looks up rows it is converging and server ids are never reused,
the same bound as the refusal record.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from mc_server_dashboard_api.servers.domain.value_objects import ServerId


@dataclass
class UnrecordedStops:
    """The instant each server's last unwritten finished stop is recorded at.

    That is the instant :meth:`record` was given: when the API read the Worker's
    answer the record follows, or, after no answer, when the failed write began,
    or when the API took up the loss of a final snapshot a reconnect retired.
    """

    _recorded_at: dict[ServerId, dt.datetime] = field(default_factory=dict)

    def forget(self, server_id: ServerId) -> None:
        """Drop the entry, because a new stop or final snapshot is being dispatched."""

        self._recorded_at.pop(server_id, None)

    def record(self, server_id: ServerId, *, at: dt.datetime) -> None:
        """Record that a finished stop of ``server_id`` failed to be written.

        ``at`` is when the API read the Worker's answer the failed write
        follows (issue #4117), or a refused final snapshot's answer (issue
        #3697). A write that follows no answer, such as the release of a
        disconnected Worker's row, records when it began (issue #3981). A final
        snapshot a reconnect retired records the instant the API took up its
        loss, read before the Worker's connectivity (issue #4007). Callers
        record only when nothing is in flight for the server: the Worker
        answered the stop or reported the process gone, and no final snapshot of
        it can still be uploading.
        """

        self._recorded_at[server_id] = at

    def recorded_at(self, server_id: ServerId) -> dt.datetime | None:
        """Return the instant :meth:`record` was given for this server, if any."""

        return self._recorded_at.get(server_id)
