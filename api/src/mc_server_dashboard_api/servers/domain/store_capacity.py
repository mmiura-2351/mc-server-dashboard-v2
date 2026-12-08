"""The servers-side store-capacity seam (STORAGE.md Section 7.5, issue #4151).

How full the store's filesystem is, as last measured, and what level that is.
The servers domain may not import the storage context (import-linter contract),
so it reads this narrow Port; the wiring binds it to an adapter that watches a
storage capacity probe.
"""

from __future__ import annotations

import abc
import datetime as dt
import enum
from dataclasses import dataclass

# Free space, in percent of the filesystem, below which the level is ``warn``.
# The host check in DEPLOYMENT.md Section 5 uses the same 15%, and both sit above
# SeaweedFS's 5% ``-volume.minFreeSpace``.
WARN_BELOW_PERCENT = 15
# Free space below which the level is ``low`` and a scheduled backup is skipped
# (issue #4151): between the warning and SeaweedFS's 5%.
REFUSE_BELOW_PERCENT = 10


class CapacityLevel(enum.Enum):
    OK = "ok"
    WARN = "warn"
    # Below the refuse threshold: scheduled backups are skipped.
    LOW = "low"
    # No probe, or no reading recent enough to judge by.
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class CapacityStatus:
    """The last reading and its level.

    ``probe`` is ``None`` when the backend has nothing that measures it. The
    figures and ``measured_at`` are the last successful reading's, ``None``
    before there is one; at ``UNKNOWN`` they may be stale.
    """

    level: CapacityLevel
    probe: str | None
    total_bytes: int | None = None
    free_bytes: int | None = None
    measured_at: dt.datetime | None = None


def classify(*, total_bytes: int, free_bytes: int) -> CapacityLevel:
    """The level of a reading.

    ``LOW`` below :data:`REFUSE_BELOW_PERCENT` free, ``WARN`` below
    :data:`WARN_BELOW_PERCENT`, ``OK`` at or above it.
    """

    if free_bytes * 100 < total_bytes * REFUSE_BELOW_PERCENT:
        return CapacityLevel.LOW
    if free_bytes * 100 < total_bytes * WARN_BELOW_PERCENT:
        return CapacityLevel.WARN
    return CapacityLevel.OK


class StoreCapacity(abc.ABC):
    """Port: the store's capacity as last measured. Never waits on a probe."""

    @abc.abstractmethod
    def status(self) -> CapacityStatus:
        """Return the cached status."""
