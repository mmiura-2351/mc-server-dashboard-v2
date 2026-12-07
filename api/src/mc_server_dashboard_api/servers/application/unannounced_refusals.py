"""Per-server record of a final-snapshot refusal written unannounced (issue #4152).

A stop whose final snapshot the Worker refuses ``BUSY`` or ``UNAVAILABLE`` writes
the refusal on the row (``final_snapshot_refusal``, issue #3697), and the unit of
work publishes the ``{final_snapshot_refusal}`` status frame once the COMMIT
answers. A COMMIT that lands with its answer lost (the #4062 shape) fails the
write as an outage, so the row holds the refusal and no frame was published. The
next refused attempt then reads the refusal as recorded and writes nothing, so
live subscribers would miss the hold until a reload.

So that write is recorded here, and the next refused attempt of the server, in
time or late, writes the refusal as a retry (``retry=True``). A retry stages its
frame even when the row already holds the value, so one frame is published. The
entry is forgotten once a write of the refusal is confirmed, and when the server
is released, since a release publishes its own frame and clears the refusal.

Only a failed COMMIT is recorded for that retry, or one whose caller was
cancelled at its await. A write that fails before its COMMIT was sent changed
nothing, and the next attempt reads the row as it is. A COMMIT that failed
without landing is recorded all the same, since its caller cannot tell the two
apart, and costs at most one frame that repeats the value the row already held.

A write of a refusal answered in time that fails, before or at its COMMIT, is
also recorded apart (issue #4627): the row may lack that refusal. A row awaiting
its hydrate takes no final snapshot, so after a stop the Worker refused
``UNAVAILABLE`` over a leftover, the refusal on the row is what keeps it held
while its Worker is connected (issue #4621). ``held_awaiting_hydrate`` reads
this record as well. With it, ``StopServer``'s release of a stale assignment
sends that row the stop again until a later write of the refusal is confirmed or
the server is released, as it does for a refusal the row records, and
``ReleaseHeldServer`` releases the row (issue #4635). The stop sent again writes
that refusal before it is sent, whatever the Worker answers (issue #4643), so once
the database is back the row records it, and the server read offers the release.
Both records are forgotten at the same points. A late refusal's write is not
recorded apart: only its failed COMMIT is recorded, for the retry above.

Held in memory, like ``unrecorded_stops.py``. An API restart loses the entry, and
the frame is then not published. That is accepted: the hold is the row, so a
reload shows it. A row whose write failed records no refusal, so after a restart
nothing holds it that way.

Size: one entry per server in each record at most, kept only until the server's
next confirmed write of a refusal or its release.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.value_objects import ServerId


@dataclass
class UnannouncedRefusals:
    """The servers whose last write of a refusal may have landed unannounced,
    or failed."""

    _servers: set[ServerId] = field(default_factory=set)
    _failed: set[ServerId] = field(default_factory=set)

    def record(self, server_id: ServerId) -> None:
        """Record that a COMMIT of ``server_id``'s refusal went unanswered."""

        self._servers.add(server_id)

    def record_failed(self, server_id: ServerId) -> None:
        """Record that a write of ``server_id``'s refusal failed (issue #4627)."""

        self._failed.add(server_id)

    def forget(self, server_id: ServerId) -> None:
        """Drop the entry: the refusal was announced, or the server released."""

        self._servers.discard(server_id)
        self._failed.discard(server_id)

    def pending(self, server_id: ServerId) -> bool:
        """Whether the next write of ``server_id``'s refusal must be a retry."""

        return server_id in self._servers

    def unconfirmed(self, server_id: ServerId) -> bool:
        """Whether the row may lack ``server_id``'s last refusal (issue #4627)."""

        return server_id in self._servers or server_id in self._failed

    def held_awaiting_hydrate(self, server: Server) -> bool:
        """Whether a refusal of its stop holds ``server``, a row awaiting its
        hydrate: the row records one (issue #4621), or the last write of one may
        not have landed (issue #4627). The one test of that hold, for
        ``StopServer``'s release of a stale assignment and for
        ``ReleaseHeldServer`` (issue #4635)."""

        return server.awaiting_hydrate and (
            server.final_snapshot_refusal is not None or self.unconfirmed(server.id)
        )
