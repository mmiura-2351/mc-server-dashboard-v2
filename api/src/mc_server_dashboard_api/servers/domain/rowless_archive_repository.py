"""Persistence Port for when a backup archive was first seen with no row (#4171).

The row-less archive reclaim counts its grace from the first pass that saw an
archive no backup row names, not from the archive's store time: an archive as
old as its backup can lose its row, and must still get the grace. The time is
held in the database so that it survives a restart (DATABASE.md Section 8).
"""

from __future__ import annotations

import abc
import datetime as dt
from collections.abc import Collection

from mc_server_dashboard_api.servers.domain.value_objects import ServerId


class RowlessArchiveRepository(abc.ABC):
    """Port: the first time a pass saw each of a server's archives with no row."""

    @abc.abstractmethod
    async def record(
        self, server_id: ServerId, storage_refs: Collection[str], now: dt.datetime
    ) -> dict[str, dt.datetime]:
        """Record that ``storage_refs`` are the server's archives no row names.

        Each one already recorded keeps its time, and the rest are recorded at
        ``now``. The server's records of every other archive are removed: a row
        names it again, or it is gone. Returns the time each of ``storage_refs``
        was first seen with no row. Staged in the current transaction.
        """
