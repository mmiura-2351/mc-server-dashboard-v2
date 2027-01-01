"""Greedy worker placement (FR-WRK-3).

A pure function over candidate snapshots, called by the servers control-plane adapter.
The filter keeps only candidates that advertise the required
:class:`DriverKind` and have free capacity; among those it picks the preferred
Worker when the caller names one that passed, and otherwise the least-loaded,
breaking ties by lexicographic worker id so the choice is deterministic. An
empty result is a typed :class:`NoEligibleWorker` value, which names the filter
that left none, not an exception used for flow control.

``load`` is the count of a Worker's assigned servers whose desired state is
``running``, plus its in-flight placement reservations (the registry tracks
it). A stop or a drain takes a server out of it when it flips the desired
state, before the server has stopped. ``capacity`` is the Worker's advertised
``max_servers``, where ``0`` means "no advertised cap".

**Resource-aware placement.** Beyond the count cap, placement considers the per-server
resources servers *declare* (commit-based accounting,
not observed usage) against what a Worker *advertises*. The two dimensions are
deliberately asymmetric, mirroring how they are enforced:

- **Memory gates.** ``memory_limit_mb`` is an OOM-enforced hard ceiling, so a
  host that cannot fit the committed memory of its servers will kill processes.
  A candidate is therefore EXCLUDED when its committed memory plus the new
  request would exceed advertised memory minus a host reserve
  (:data:`MEMORY_RESERVE_MB`-floored fraction). This is advisory/best-effort:
  it avoids GROSS oversubscription, it is not strict admission control.
- **CPU ranks.** ``cpu_millis`` is a soft relative share that oversubscribes
  fine, so CPU never excludes a candidate; instead committed CPU is a tie-break
  preference among the memory-eligible candidates (prefer the host carrying less
  declared CPU).

**Unset resources are unaccounted.** A server (committed or requested) without a
declared ``memory_limit_mb``/``cpu_millis`` contributes ``0`` to the relevant
sum. (A server with no memory limit of its own reaches here as the operator's
``memory_limit.max_mb`` when one is set.) Its real footprint is unknown, and a guessed
placeholder could spuriously exclude hosts. A request whose memory
is unset is likewise not memory-gated (there is nothing to fit). Hosts that
advertise no memory capacity (``0``) are not memory-gated either (no capacity to
reason about).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, replace

from mc_server_dashboard_api.fleet.domain.value_objects import DriverKind, WorkerId

# Memory withheld from each host's advertised total for the OS, the worker agent,
# and per-process JVM off-heap/native overhead that the declared ceilings do not
# capture. The reserve is the LARGER of a flat floor and a fraction of advertised
# memory, so it scales: a small host keeps a meaningful absolute margin while a
# large host keeps proportionally more headroom. Deliberately generous because
# placement is advisory — under-committing a host is cheaper than an OOM kill.
MEMORY_RESERVE_MB = 1024
MEMORY_RESERVE_FRACTION = 0.1


def _reserve_mb(memory_capacity_mb: int) -> int:
    """Host memory withheld from placement: max(flat floor, fraction of total)."""

    return max(MEMORY_RESERVE_MB, int(memory_capacity_mb * MEMORY_RESERVE_FRACTION))


@dataclass(frozen=True)
class PlacementCandidate:
    """A placement-eligible Worker projected to just what the filter needs.

    ``capacity`` is the advertised ``max_servers`` (``0`` = no cap); ``load`` is
    the registry's placement load (module docstring). ``memory_capacity_mb`` is
    the Worker's advertised host memory (``0`` = not advertised);
    ``committed_memory_mb`` is the declared memory of the servers the load
    counts, reservations included, from the registry; ``committed_cpu_millis`` is
    the declared CPU of the Worker's assigned servers whose desired state is
    ``running``, read from the database without reservations (commit-based
    accounting, supplied by the caller at the adapter/application boundary).
    """

    worker_id: WorkerId
    drivers: frozenset[DriverKind]
    capacity: int
    load: int
    memory_capacity_mb: int = 0
    committed_memory_mb: int = 0
    committed_cpu_millis: int = 0

    def can_host(
        self,
        *,
        required_driver: DriverKind,
        needed: int,
        needed_memory_mb: int | None = None,
    ) -> bool:
        if needed <= 0:
            raise ValueError("needed must be positive")
        return (
            required_driver in self.drivers
            and self.has_room(needed)
            and self._fits_memory(needed_memory_mb)
        )

    def has_room(self, needed: int) -> bool:
        """Whether the advertised server cap leaves room for ``needed`` more."""

        return self.capacity == 0 or self.load + needed <= self.capacity

    def fits_memory_when_idle(self, needed_memory_mb: int | None) -> bool:
        """Whether the memory would fit with no server running on the host."""

        return replace(self, committed_memory_mb=0)._fits_memory(needed_memory_mb)

    def _fits_memory(self, needed_memory_mb: int | None) -> bool:
        # Memory is the hard gate (OOM-enforced). Skip it when the request does
        # not declare memory (nothing to fit) or the host advertises none (no
        # capacity to reason about) — both fall back to the count-only filter.
        if not needed_memory_mb or self.memory_capacity_mb == 0:
            return True
        usable_mb = self.memory_capacity_mb - _reserve_mb(self.memory_capacity_mb)
        return self.committed_memory_mb + needed_memory_mb <= usable_mb


class PlacementFilter(enum.Enum):
    """The filter that left :func:`place` no candidate."""

    # No candidate offers the driver, or there was none at all.
    DRIVER = "driver"
    # Every candidate with the driver is at its server cap, and one or more would
    # have the memory with nothing running.
    SERVER_CAP = "server_cap"
    # One or more have a free slot, but none of those the memory. Or none would
    # have the memory with nothing running, whatever their slots.
    MEMORY = "memory"


@dataclass(frozen=True)
class NoEligibleWorker:
    """Typed outcome: no candidate passes the driver, capacity and memory filter."""

    refused_by: PlacementFilter


def place(
    candidates: list[PlacementCandidate],
    *,
    required_driver: DriverKind,
    needed: int = 1,
    needed_memory_mb: int | None = None,
    preferred: WorkerId | None = None,
) -> WorkerId | NoEligibleWorker:
    """Choose a Worker for ``needed`` server unit(s) requiring ``required_driver``.

    Filters to candidates that offer the driver, have free count capacity, and
    can fit ``needed_memory_mb`` (the memory gate). Among those, picks
    ``preferred`` when it is one of them. Otherwise it picks the least-loaded by
    assigned count, then the one carrying the least committed CPU (the soft CPU
    rank), then the lexicographically smallest worker id so the choice is
    deterministic. Returns :class:`NoEligibleWorker` when none qualify.
    """

    eligible = [
        candidate
        for candidate in candidates
        if candidate.can_host(
            required_driver=required_driver,
            needed=needed,
            needed_memory_mb=needed_memory_mb,
        )
    ]
    if not eligible:
        offering = [c for c in candidates if required_driver in c.drivers]
        if not offering:
            return NoEligibleWorker(PlacementFilter.DRIVER)
        if not any(c.has_room(needed) for c in offering) and any(
            c.fits_memory_when_idle(needed_memory_mb) for c in offering
        ):
            return NoEligibleWorker(PlacementFilter.SERVER_CAP)
        return NoEligibleWorker(PlacementFilter.MEMORY)
    if preferred is not None and any(c.worker_id == preferred for c in eligible):
        return preferred
    chosen = min(
        eligible,
        key=lambda c: (c.load, c.committed_cpu_millis, c.worker_id.value),
    )
    return chosen.worker_id
