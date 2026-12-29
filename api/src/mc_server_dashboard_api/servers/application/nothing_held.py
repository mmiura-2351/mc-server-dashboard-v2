"""Per-server record that a Worker holds nothing for the server.

A Worker can be known to hold nothing for a server in two ways. The periodic
scheduler's crash-time capture published for a row observed ``crashed``: the
Worker took its at-rest branch, which drops the scratch once the publish is
committed. Or the Worker answered a snapshot trigger ``working_set_absent``. Only
a start puts a working set back on the scratch, and the Worker reports every start
it runs. So the Worker still holds nothing while the row carries the same last
report (``observed_at``) and no start of the server has been enqueued since.

Two readers ask that question of the same record:

* :class:`RunSnapshotCadenceTick` sends no trigger to the server meanwhile: it
  would only be refused ``working_set_absent``.
* ``StopServer``'s stale-stop release with the Worker gone records no
  ``not_connected`` failure: the store already holds everything the Worker had, so
  the "final save could not be confirmed" notice would be false.

The record names the Worker as well as the report, because it outlives a stop
and its release, so the row may have been placed on another Worker since. A start
forgets it as the start is enqueued (``StartServer``), before the Worker can run
it. That covers a start whose launch fails without a report, which can leave a
container writing the working set. A restart needs no such step: the Worker
relaunches only an instance it tracks as running, and any such instance came from
a start, which forgot the record.

In-process: the API is a single instance (REQUIREMENTS.md NFR-SCALE-1). After an
API restart the record is empty, so the scheduler sends one trigger that is
refused, and a release records ``not_connected``. Any newer report has the same
effect, as does a disconnect that stamps the row anew. Each of these fails closed.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from mc_server_dashboard_api.servers.domain.value_objects import ServerId, WorkerId


@dataclass
class NothingHeld:
    """Which Worker holds nothing for each server, as of which report."""

    # At most one entry per server this process has seen. None is dropped for a
    # deleted server, as in ``StopIntentCounter``.
    _marks: dict[ServerId, tuple[WorkerId, dt.datetime | None]] = field(
        default_factory=dict
    )

    def record(
        self,
        server_id: ServerId,
        *,
        worker_id: WorkerId,
        observed_at: dt.datetime | None,
    ) -> None:
        """Note that ``worker_id`` holds nothing for the server as of ``observed_at``.

        ``observed_at`` is the row's last report as read before the trigger was
        sent, so a report that lands meanwhile already moved past it.
        """

        self._marks[server_id] = (worker_id, observed_at)

    def forget(self, server_id: ServerId) -> None:
        """Drop the server's record: a start of it is being enqueued."""

        self._marks.pop(server_id, None)

    def holds_nothing(
        self,
        server_id: ServerId,
        *,
        worker_id: WorkerId,
        observed_at: dt.datetime | None,
    ) -> bool:
        """Whether ``worker_id`` holds nothing for the server as of ``observed_at``."""

        return self._marks.get(server_id) == (worker_id, observed_at)
