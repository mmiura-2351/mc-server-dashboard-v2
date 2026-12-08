"""The capacity Port: how full the store's filesystem is (STORAGE.md Section 7.5).

One read-only measurement, separate from the :class:`~.port.Storage` Port: the
data operations never depend on it, and a backend that cannot measure has no
probe at all rather than a probe that guesses (issue #4151).
"""

from __future__ import annotations

import abc
from dataclasses import dataclass

from mc_server_dashboard_api.storage.domain.errors import StorageError


@dataclass(frozen=True)
class CapacityReading:
    """The size of the store's filesystem and the bytes still free on it.

    ``free_bytes`` is what an unprivileged writer can still use (``df``'s
    ``Avail``), the figure SeaweedFS's ``-volume.minFreeSpace`` is measured on.
    """

    total_bytes: int
    free_bytes: int


class CapacityProbeError(StorageError):
    """The probe could not take a reading (no answer, or one it cannot read)."""


class CapacityProbe(abc.ABC):
    """Port: measure the store's filesystem."""

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """What is measured, as the API reports it: ``fs`` or ``seaweedfs``."""

    @abc.abstractmethod
    async def read(self) -> CapacityReading:
        """Take one reading. Raises :class:`CapacityProbeError` on failure."""
