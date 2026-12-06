"""Per-server count of a hold's final snapshots that met a session end (issue #4007).

A stop keeps its Worker assigned while the final snapshot is owed. A snapshot
that fails because the Worker's session ended keeps the row held, so a Worker
back on a new session still takes it (issue #3981). The hold has no bound (owner
decision on #3701), so a Worker that comes back but loses its session at every
final snapshot keeps the row held, and the server can be neither started nor
deleted.

So ``StopServer._final_snapshot`` counts the session ends in a row of one hold
here, and once they reach a few it records the hold on the row
(``final_snapshot_failure`` = ``session_ended``), which the server's page shows.
Any other answer forgets the count: the snapshot was answered, timed out, refused,
not sent, or not owed. The count is per hold, which the row's ``updated_at``
names: a session end of another Worker, or under another ``updated_at``, starts
it again at one. A new stop or start writes ``updated_at``, and so does an edit
of the server that the hold allows (a slug or safe-keys-only ``UpdateServer``),
so such an edit restarts the count too.

A COMMIT of the record that fails, or whose caller is cancelled at its await,
may have landed with its answer lost (issue #4507). The row then holds the
record and no frame was published, and every later session end of the hold
reads the record and writes nothing. So that write is noted here, apart from
the count, which other answers forget, and the next session end that reaches
the record writes it again, which publishes the frame, as
``unannounced_refusals.py`` does for a refusal. The note is dropped once a
COMMIT of the record returns. A release keeps it: the release clears or
replaces the record, so the next one is written anyway, and drops it.

In memory, like ``unannounced_refusals.py``: the API is a single instance
(REQUIREMENTS.md NFR-SCALE-1). An API restart loses the count, so the record
comes later. A record already written stays on the row. A restart loses the
note too, and the frame is then not published: a reload shows the record.

Size: one count and one note per server at most.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from mc_server_dashboard_api.servers.domain.value_objects import ServerId, WorkerId


@dataclass
class FinalSnapshotSessionEnds:
    """How many final snapshots in a row of each server's hold met a session end."""

    _counts: dict[ServerId, tuple[WorkerId, dt.datetime | None, int]] = field(
        default_factory=dict
    )
    _unannounced: set[ServerId] = field(default_factory=set)

    def record(
        self, server_id: ServerId, *, worker_id: WorkerId, hold: dt.datetime | None
    ) -> int:
        """Count a session end of ``worker_id``'s hold ``hold``; return the count.

        ``hold`` is the row's ``updated_at`` as read before the snapshot.
        """

        entry = self._counts.get(server_id)
        count = 1
        if entry is not None and entry[:2] == (worker_id, hold):
            count = entry[2] + 1
        self._counts[server_id] = (worker_id, hold, count)
        return count

    def forget(self, server_id: ServerId) -> None:
        """Drop the count: the final snapshot ended otherwise."""

        self._counts.pop(server_id, None)

    def record_unannounced(self, server_id: ServerId) -> None:
        """Note that a COMMIT of ``server_id``'s record went unanswered."""

        self._unannounced.add(server_id)

    def announced(self, server_id: ServerId) -> None:
        """Drop the note: a COMMIT of the record returned."""

        self._unannounced.discard(server_id)

    def unannounced(self, server_id: ServerId) -> bool:
        """Whether the next record of ``server_id`` must be written again."""

        return server_id in self._unannounced
