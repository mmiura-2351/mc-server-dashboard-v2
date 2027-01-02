"""Fleet-backed adapter for the servers :class:`ControlPlane` seam.

Binds the lifecycle layer's control-plane Port to the real fleet machinery: the
:class:`WorkerRegistry` (placement + load tracking) and the fleet
:class:`fleet ControlPlane <...fleet.domain.control_plane.ControlPlane>` (command
dispatch over the gRPC stream). This is an adapter-layer composition across
bounded contexts (mirroring the servers UnitOfWork reusing the community
resource-grant adapter); the servers *domain* and *application* never import the
fleet context (import-linter contract).

Container is the only execution backend. The adapter hardcodes
``DriverKind.CONTAINER`` for placement and command dispatch.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Sequence
from dataclasses import replace
from typing import assert_never

from mc_server_dashboard_api.fleet.domain.control_plane import (
    EXPIRY_MARGIN_SECONDS,
    CommandResult,
    CommandResultCode,
    CommandTimedOutError,
    EditFileCommand,
    HydrateCommand,
    LaunchMode,
    ListFilesCommand,
    ReadFileCommand,
    RestartServerCommand,
    ServerCommandCommand,
    SessionEndedError,
    SnapshotCommand,
    StartServerCommand,
    StopServerCommand,
    WorkerNotConnectedError,
)
from mc_server_dashboard_api.fleet.domain.control_plane import (
    ControlPlane as FleetControlPlane,
)
from mc_server_dashboard_api.fleet.domain.control_plane import (
    FileAccessReason as FleetFileAccessReason,
)
from mc_server_dashboard_api.fleet.domain.control_plane import (
    FileEntryKind as FleetFileEntryKind,
)
from mc_server_dashboard_api.fleet.domain.control_plane import (
    TransferFailureReason as FleetTransferFailureReason,
)
from mc_server_dashboard_api.fleet.domain.entities import WorkerStatus
from mc_server_dashboard_api.fleet.domain.placement import (
    PlacementCandidate,
    PlacementFilter,
    place,
)
from mc_server_dashboard_api.fleet.domain.registry import WorkerRegistry
from mc_server_dashboard_api.fleet.domain.value_objects import DriverKind
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId as FleetWorkerId
from mc_server_dashboard_api.servers.domain.committed_resources import (
    CommittedResources,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandOutcome,
    CommandStatus,
    ControlPlane,
    FileEdit,
    NoWorkerState,
    PinnedWorkerState,
    UnavailableWorkerState,
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    FileAccessReason as OutcomeFileAccessReason,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    FileEntry as OutcomeFileEntry,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    FileListing as OutcomeFileListing,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    TransferFailureReason as OutcomeTransferFailureReason,
)
from mc_server_dashboard_api.servers.domain.file_store import FileEntryKind
from mc_server_dashboard_api.servers.domain.store_generation import (
    StoreStamp,
    may_skip_hydrate,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
    ServerType,
    WorkerId,
)
from mc_server_dashboard_api.storage.adapters.object_key import unescape_key_name

_logger = logging.getLogger(__name__)

# Map the fleet result code to the servers outcome status (same names, distinct
# enums on either side of the seam).
_STATUS_BY_CODE: dict[CommandResultCode, CommandStatus] = {
    CommandResultCode.OK: CommandStatus.OK,
    CommandResultCode.SERVER_NOT_FOUND: CommandStatus.SERVER_NOT_FOUND,
    CommandResultCode.INVALID_STATE: CommandStatus.INVALID_STATE,
    CommandResultCode.DRIVER_UNAVAILABLE: CommandStatus.DRIVER_UNAVAILABLE,
    CommandResultCode.FILE_ACCESS_DENIED: CommandStatus.FILE_ACCESS_DENIED,
    CommandResultCode.TRANSFER_FAILED: CommandStatus.TRANSFER_FAILED,
    CommandResultCode.INTERNAL: CommandStatus.INTERNAL,
    CommandResultCode.PORT_CONFLICT: CommandStatus.PORT_CONFLICT,
    CommandResultCode.IMAGE_MISSING: CommandStatus.IMAGE_MISSING,
    CommandResultCode.BUSY: CommandStatus.BUSY,
    CommandResultCode.COMMAND_DROPPED: CommandStatus.COMMAND_DROPPED,
    CommandResultCode.SERVER_PROPERTIES_UNREADABLE: (
        CommandStatus.SERVER_PROPERTIES_UNREADABLE
    ),
    CommandResultCode.EXPIRED: CommandStatus.EXPIRED,
    CommandResultCode.UNAVAILABLE: CommandStatus.UNAVAILABLE,
    CommandResultCode.WORKING_SET_TORN: CommandStatus.WORKING_SET_TORN,
}

# Map the fleet file-access reason to the servers outcome reason (same names, distinct
# enums on either side of the seam).
_REASON_BY_FLEET_REASON: dict[FleetFileAccessReason, OutcomeFileAccessReason] = {
    FleetFileAccessReason.UNSPECIFIED: OutcomeFileAccessReason.UNSPECIFIED,
    FleetFileAccessReason.IS_A_DIRECTORY: OutcomeFileAccessReason.IS_A_DIRECTORY,
    FleetFileAccessReason.NOT_A_DIRECTORY: OutcomeFileAccessReason.NOT_A_DIRECTORY,
    FleetFileAccessReason.SYMLINK_REFUSED: OutcomeFileAccessReason.SYMLINK_REFUSED,
    FleetFileAccessReason.PAYLOAD_TOO_LARGE: OutcomeFileAccessReason.PAYLOAD_TOO_LARGE,
}

# The same for a transfer-failure reason.
_TRANSFER_REASON_BY_FLEET_REASON: dict[
    FleetTransferFailureReason, OutcomeTransferFailureReason
] = {
    FleetTransferFailureReason.UNSPECIFIED: OutcomeTransferFailureReason.UNSPECIFIED,
    FleetTransferFailureReason.MEMBER_NAME_REFUSED: (
        OutcomeTransferFailureReason.MEMBER_NAME_REFUSED
    ),
    FleetTransferFailureReason.WORKING_SET_CORRUPT: (
        OutcomeTransferFailureReason.WORKING_SET_CORRUPT
    ),
}

_KIND_BY_FLEET_KIND: dict[FleetFileEntryKind, FileEntryKind] = {
    FleetFileEntryKind.FILE: FileEntryKind.FILE,
    FleetFileEntryKind.DIRECTORY: FileEntryKind.DIRECTORY,
    FleetFileEntryKind.SYMLINK: FileEntryKind.SYMLINK,
    FleetFileEntryKind.OTHER: FileEntryKind.OTHER,
}


def _launch_mode_for(server_type: ServerType) -> LaunchMode:
    """Forge and NeoForge launch via the supervised installer + args file; all
    else via JAR.

    The launch mode is carried explicitly on StartServer; the Worker never infers it
    from the working-set contents (CONTROL_PLANE.md Section 5).
    """

    if server_type is ServerType.FORGE:
        return LaunchMode.FORGE_ARGSFILE
    if server_type is ServerType.NEOFORGE:
        return LaunchMode.NEOFORGE_ARGSFILE
    return LaunchMode.JAR


def _edit_commands(edits: Sequence[FileEdit]) -> tuple[EditFileCommand, ...]:
    return tuple(EditFileCommand(path=e.rel_path, content=e.content) for e in edits)


def _to_outcome(result: CommandResult) -> CommandOutcome:
    listing = None
    if result.file_listing is not None:
        # The Worker sends each name escaped, as an object key holds it, since a proto
        # string must be UTF-8. Its escapes are canonical; a name whose are not is kept
        # as it came.
        listing = OutcomeFileListing(
            entries=tuple(
                OutcomeFileEntry(
                    name=unescape_key_name(e.name) or e.name,
                    kind=_KIND_BY_FLEET_KIND[e.kind],
                    size=e.size,
                )
                for e in result.file_listing.entries
            ),
            truncated=result.file_listing.truncated,
        )
    return CommandOutcome(
        status=_STATUS_BY_CODE[result.code],
        message=result.message,
        output=result.output,
        file_content=result.file_content,
        listing=listing,
        file_access_reason=_REASON_BY_FLEET_REASON[result.file_access_reason],
        held_generation=result.held_generation,
        swap_began=result.swap_began,
        transfer_failure_reason=_TRANSFER_REASON_BY_FLEET_REASON[
            result.transfer_failure_reason
        ],
        answered_at=result.answered_at,
    )


def _fleet_worker(worker_id: WorkerId) -> FleetWorkerId:
    return FleetWorkerId(str(worker_id.value))


def _unavailable_worker_state(
    exc: WorkerNotConnectedError | CommandTimedOutError,
) -> UnavailableWorkerState:
    """Name the Worker state the lifecycle routes report for ``exc``.

    Each fleet error is mapped by its own type, so one added to the dispatch's
    ``except`` tuple fails the type check here instead of being named silently.
    """

    if isinstance(exc, CommandTimedOutError):
        return UnavailableWorkerState.NO_ANSWER
    # SessionEndedError is a WorkerNotConnectedError: the session the command was queued
    # on ended. That is usually a disconnect, but a fast reconnect retires the old
    # session's commands the same way, so the Worker may already be back on a new
    # session. Both are named not_connected: the command's session is gone either way.
    if isinstance(exc, WorkerNotConnectedError):
        return UnavailableWorkerState.NOT_CONNECTED
    assert_never(exc)


def _servers_worker(worker_id: FleetWorkerId) -> WorkerId:
    # The fleet worker id is the registry key string; servers persist it as a plain
    # UUID, with no worker table to reference. Registration refuses a worker id that is
    # not a UUID, so the two sides round-trip.
    return WorkerId(uuid.UUID(worker_id.value))


class FleetControlPlaneAdapter(ControlPlane):
    """Bind the servers control-plane seam to the registry + fleet control plane."""

    def __init__(
        self,
        *,
        registry: WorkerRegistry,
        control_plane: FleetControlPlane,
        data_plane_base_url: str | None = None,
        worker_credential: str | None = None,
        hydrate_timeout_seconds: float | None = None,
        snapshot_timeout_seconds: float | None = None,
        stop_timeout_seconds: float | None = None,
        restart_timeout_seconds: float | None = None,
    ) -> None:
        self._registry = registry
        self._control_plane = control_plane
        # The externally reachable data-plane base URL and the shared Worker
        # credential (the transfer token) are only needed to dispatch a
        # hydrate/snapshot; lifecycle-only callers may leave them unset.
        self._data_plane_base_url = data_plane_base_url
        self._worker_credential = worker_credential
        # The hydrate phase of a start gets its own (longer) command budget so a
        # large-world working-set pull does not time out the start under the general
        # command deadline. ``None`` keeps the default.
        self._hydrate_timeout_seconds = hydrate_timeout_seconds
        # A snapshot gets its own (longer) command budget for the same reason: the
        # dispatch must span a full working-set upload. A stop holds the assignment
        # until its final snapshot settles, and a dispatch that times out sooner keeps
        # that hold until a late answer releases it or, after its grace, the reconciler
        # does. ``None`` keeps the default.
        self._snapshot_timeout_seconds = snapshot_timeout_seconds
        # The graceful-stop command's worker round-trip gets its own (longer) command
        # budget: the worker's save and its escalation to a kill can outlast the general
        # command deadline. A dispatch that times out first answers 503 for a stop the
        # worker completes, and leaves the row assigned until the reconciler clears it.
        # ``None`` keeps the default.
        self._stop_timeout_seconds = stop_timeout_seconds
        # A restart runs that same graceful stop leg and then relaunches, inside one
        # dispatch, so it gets its own budget spanning both legs: under the general
        # command deadline the API would give up mid-stop and answer 503 for a restart
        # the worker goes on to carry out. ``None`` keeps the default.
        self._restart_timeout_seconds = restart_timeout_seconds

    async def place(
        self,
        *,
        server_id: ServerId,
        memory_limit_mb: int | None,
        committed_by_worker: dict[WorkerId, CommittedResources],
        pinned_worker_id: WorkerId | None = None,
        preferred_worker_id: WorkerId | None = None,
    ) -> WorkerId | PinnedWorkerState | NoWorkerState:
        # Re-key the commit-based accounting (servers UUID worker ids) by the registry's
        # fleet worker-id string so it lines up with the advertised candidates, then
        # fold the committed CPU sum onto each candidate before the pure placement
        # filter runs.
        committed_by_fleet_id = {
            _fleet_worker(worker_id): committed
            for worker_id, committed in committed_by_worker.items()
        }
        # Read candidates, decide, and reserve in ONE await-free section: the registry
        # load each candidate carries already includes outstanding reservations (count)
        # and the candidate's committed_memory_mb already sums committed + reserved
        # declared memory registry-side, so a concurrent placement on this single event
        # loop sees the slot AND its memory taken the instant we reserve it and cannot
        # oversubscribe a Worker's last capacity or memory slot. Only the soft CPU
        # tie-break is folded from the DB snapshot below. The reservation is later
        # confirmed by increment_assignment (commit landed) or freed by
        # release_reservation.
        candidates = [
            self._with_committed_cpu(candidate, committed_by_fleet_id)
            for candidate in self._registry.candidates_for_placement()
        ]
        if pinned_worker_id is not None:
            # A pinned server is placed only on its Worker, decided in this same section
            # so the pin cannot reopen the oversubscription above. The candidate list is
            # read first: the registry lookup below reads the clock again, so it only
            # names why the pin is not a candidate.
            pin = _fleet_worker(pinned_worker_id)
            candidates = [c for c in candidates if c.worker_id == pin]
            if not candidates:
                snapshot = self._registry.get(pin)
                if snapshot is not None and snapshot.status is WorkerStatus.DRAINING:
                    return PinnedWorkerState.DRAINING
                return PinnedWorkerState.NOT_CONNECTED
        chosen = place(
            candidates,
            required_driver=DriverKind.CONTAINER,
            needed_memory_mb=memory_limit_mb,
            preferred=(
                None
                if preferred_worker_id is None
                else _fleet_worker(preferred_worker_id)
            ),
        )
        if isinstance(chosen, FleetWorkerId):
            self._registry.reserve(chosen, str(server_id.value), memory_limit_mb or 0)
            return _servers_worker(chosen)
        if pinned_worker_id is not None:
            # The pin is connected and not drained, so the server cap or the
            # memory gate refused it.
            return PinnedWorkerState.FULL
        state = self._no_worker_state(chosen.refused_by)
        _logger.warning(
            "no Worker can take the server: %s; it declares %s MiB, and the Workers "
            "that take placements are: %s",
            state.value,
            memory_limit_mb or 0,
            "; ".join(
                f"{c.worker_id.value} at {c.load} servers of {c.capacity or 'any'}, "
                f"{c.committed_memory_mb} MiB committed of {c.memory_capacity_mb}"
                for c in candidates
            )
            or "none",
            extra={"server_id": str(server_id.value)},
        )
        return state

    def _no_worker_state(self, refused_by: PlacementFilter) -> NoWorkerState:
        if refused_by is PlacementFilter.SERVER_CAP:
            return NoWorkerState.AT_SERVER_CAP
        if refused_by is PlacementFilter.MEMORY:
            return NoWorkerState.INSUFFICIENT_MEMORY
        if any(
            worker.status is WorkerStatus.DRAINING
            for worker in self._registry.list_workers()
        ):
            return NoWorkerState.DRAINING
        return NoWorkerState.NOT_CONNECTED

    def _with_committed_cpu(
        self,
        candidate: PlacementCandidate,
        committed_by_fleet_id: dict[FleetWorkerId, CommittedResources],
    ) -> PlacementCandidate:
        # Committed memory arrives on the candidate from the registry (committed +
        # reserved, read synchronously), so only the soft CPU tie-break is folded from
        # the DB snapshot here. CPU oversubscribes fine (it never excludes a candidate),
        # so its DB-snapshot staleness cannot cause oversubscription — only a
        # momentarily suboptimal tie-break among the memory-eligible hosts.
        committed = committed_by_fleet_id.get(candidate.worker_id)
        if committed is None:
            return candidate
        return replace(candidate, committed_cpu_millis=committed.cpu_millis)

    def is_worker_connected(self, *, worker_id: WorkerId) -> bool:
        # The registry resolves liveness at read time from the heartbeat clock;
        # ONLINE means the Worker has a live, recently-beating session. A DRAINING
        # Worker stays connected (it just declines new placement), so it counts as
        # connected for snapshots of servers already on it.
        snapshot = self._registry.get(_fleet_worker(worker_id))
        return snapshot is not None and snapshot.status in (
            WorkerStatus.ONLINE,
            WorkerStatus.DRAINING,
        )

    def worker_offline_since(self, *, worker_id: WorkerId) -> dt.datetime | None:
        snapshot = self._registry.get(_fleet_worker(worker_id))
        return None if snapshot is None else snapshot.offline_since

    def worker_session_ended_at(self, *, worker_id: WorkerId) -> dt.datetime | None:
        snapshot = self._registry.get(_fleet_worker(worker_id))
        return None if snapshot is None else snapshot.disconnected_at

    def record_held_generation(
        self, *, worker_id: WorkerId, server_id: ServerId, generation: int
    ) -> None:
        # Keeps the held-working-set inventory current within a session; same id
        # bridging as held_generation below.
        self._registry.record_held_generation(
            _fleet_worker(worker_id), str(server_id.value), generation
        )

    def forget_held_generation(
        self, *, worker_id: WorkerId, server_id: ServerId
    ) -> None:
        self._registry.forget_held_generation(
            _fleet_worker(worker_id), str(server_id.value)
        )

    def held_generation_recorded(
        self, *, worker_id: WorkerId, server_id: ServerId
    ) -> bool:
        return self._registry.held_generation_recorded(
            _fleet_worker(worker_id), str(server_id.value)
        )

    def held_generation(
        self, *, worker_id: WorkerId, server_id: ServerId
    ) -> int | None:
        # Read the held-working-set inventory the Worker advertised on Register, as
        # refreshed by record_held_generation. The registry keys it by the fleet
        # worker-id string and the server-id string (the wire spelling); the seam
        # bridges both.
        return self._registry.held_generation(
            _fleet_worker(worker_id), str(server_id.value)
        )

    def holds_fresh_working_set(
        self, *, worker_id: WorkerId, server_id: ServerId, store: StoreStamp
    ) -> bool:
        # Reuse the SAME predicate the lifecycle skip-hydrate decision uses, so the
        # reconciler's short-grace choice and the actual hydrate-skip can never diverge.
        # Nothing held, or a held generation the predicate refuses -> hydrate runs ->
        # full grace.
        return may_skip_hydrate(
            self.held_generation(worker_id=worker_id, server_id=server_id),
            store,
            worker_id,
            held_recorded=self.held_generation_recorded(
                worker_id=worker_id, server_id=server_id
            ),
        )

    def increment_assignment(self, *, worker_id: WorkerId, server_id: ServerId) -> None:
        self._registry.increment_assignment(
            _fleet_worker(worker_id), str(server_id.value)
        )

    def release_reservation(self, *, worker_id: WorkerId, server_id: ServerId) -> None:
        self._registry.release_reservation(
            _fleet_worker(worker_id), str(server_id.value)
        )

    def decrement_assignment(self, *, worker_id: WorkerId, server_id: ServerId) -> None:
        self._registry.decrement_assignment(
            _fleet_worker(worker_id), str(server_id.value)
        )

    async def start(
        self,
        *,
        worker_id: WorkerId,
        server_id: ServerId,
        server_type: ServerType,
        jar_relpath: str,
        minecraft_version: str,
        memory_limit_bytes: int,
        cpu_millis: int,
        edits: Sequence[FileEdit] = (),
        server_properties_seed: bytes = b"",
    ) -> CommandOutcome:
        return await self._dispatch(
            worker_id,
            server_id,
            StartServerCommand(
                driver=DriverKind.CONTAINER,
                jar_relpath=jar_relpath,
                minecraft_version=minecraft_version,
                launch_mode=_launch_mode_for(server_type),
                memory_limit_bytes=memory_limit_bytes,
                cpu_millis=cpu_millis,
                edits_before_launch=_edit_commands(edits),
                server_properties_seed=server_properties_seed,
            ),
        )

    async def stop(
        self, *, worker_id: WorkerId, server_id: ServerId, force: bool = False
    ) -> CommandOutcome:
        return await self._dispatch(
            worker_id,
            server_id,
            StopServerCommand(force=force),
            timeout_override=self._stop_timeout_seconds,
        )

    async def restart(
        self,
        *,
        worker_id: WorkerId,
        server_id: ServerId,
        edits: Sequence[FileEdit] = (),
        server_properties_seed: bytes = b"",
    ) -> CommandOutcome:
        return await self._dispatch(
            worker_id,
            server_id,
            RestartServerCommand(
                edits_before_launch=_edit_commands(edits),
                server_properties_seed=server_properties_seed,
            ),
            timeout_override=self._restart_timeout_seconds,
        )

    async def command(
        self, *, worker_id: WorkerId, server_id: ServerId, line: str
    ) -> CommandOutcome:
        return await self._dispatch(
            worker_id, server_id, ServerCommandCommand(line=line)
        )

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        url = self._working_set_url(community_id, server_id)
        return await self._dispatch(
            worker_id,
            server_id,
            HydrateCommand(transfer_url=url, transfer_token=self._token()),
            timeout_override=(
                self._hydrate_timeout_seconds
                if timeout_seconds is None
                else timeout_seconds
            ),
        )

    def hydrate_timeout_seconds(self) -> float:
        # A start spends this budget on its wait and its hydrate together, so an adapter
        # that dispatches a start's hydrate needs one.
        if self._hydrate_timeout_seconds is None:
            raise RuntimeError("this control plane was built without a hydrate budget")
        return self._hydrate_timeout_seconds

    def snapshot_timeout_seconds(self) -> float:
        # A failed final snapshot waits for the Worker's uploads out of this budget, so
        # an adapter that dispatches one needs it.
        if self._snapshot_timeout_seconds is None:
            raise RuntimeError("this control plane was built without a snapshot budget")
        return self._snapshot_timeout_seconds

    def command_expiry_margin_seconds(self) -> float:
        return EXPIRY_MARGIN_SECONDS

    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        url = self._snapshot_url(community_id, server_id)
        outcome = await self._dispatch(
            worker_id,
            server_id,
            SnapshotCommand(
                transfer_url=url, transfer_token=self._token(), final=final, hold=hold
            ),
            timeout_override=self._snapshot_timeout_seconds,
        )
        # Mirror the Worker's retention declaration into the held inventory. Every
        # snapshot dispatch — the periodic cadence tick, the on-demand backup, and the
        # post-stop final — funnels through here, so this one site covers every answer
        # that comes in time, and it runs with no await between reading the declaration
        # and writing the inventory.
        #
        # ``None`` records nothing, which is what a stopped-id publish reports: that
        # branch DELETES the scratch (``removeScratch``) right after publishing, and
        # recording a generation for a working set the Worker no longer has would make a
        # later start skip the hydrate it needs. A declaration whose answer comes after
        # the dispatch timed out (which raises before this line) is recorded by the
        # fleet control plane as it arrives, unless it is a final snapshot's. Left
        # unrecorded, it would make the next start hydrate over a scratch newer than
        # the store, which after a crash or a failed final save loses the play since
        # the store's copy. One lost with a dropped stream is not recorded; the
        # Worker's next registration advertises the marker it carries instead.
        #
        # A success that declares nothing also forgets the entry from earlier in the
        # session, which named the scratch it packed. That publish declared the entry as
        # its base, and the store's stamp records it, so the same-Worker skip would take
        # the entry for the lineage of the store's generation. Its scratch is gone (the
        # stopped-id branch), or the Worker could not stamp its marker over it, so a
        # start in this session hydrates. A scratch that survives is advertised again at
        # the Worker's next registration, at the marker it still carries. A failure
        # forgets nothing: the Worker still holds the tree it packed, and a lost publish
        # response is the case the stamp exists for. A registration value cannot exceed
        # the store, since the Worker advertises only a marker it signed; should one
        # ever do so, the Worker's launch guard refuses the hydrate-less start over the
        # missing scratch and the API replays it with a hydrate.
        if outcome.held_generation is not None:
            self.record_held_generation(
                worker_id=worker_id,
                server_id=server_id,
                generation=outcome.held_generation,
            )
        elif outcome.success:
            self.forget_held_generation(worker_id=worker_id, server_id=server_id)
        return outcome

    async def read_file(
        self, *, worker_id: WorkerId, server_id: ServerId, rel_path: str
    ) -> CommandOutcome:
        return await self._dispatch(
            worker_id, server_id, ReadFileCommand(path=rel_path)
        )

    async def edit_file(
        self,
        *,
        worker_id: WorkerId,
        server_id: ServerId,
        rel_path: str,
        content: bytes,
    ) -> CommandOutcome:
        return await self._dispatch(
            worker_id, server_id, EditFileCommand(path=rel_path, content=content)
        )

    async def list_files(
        self, *, worker_id: WorkerId, server_id: ServerId, rel_path: str
    ) -> CommandOutcome:
        return await self._dispatch(
            worker_id, server_id, ListFilesCommand(path=rel_path)
        )

    def _base(self) -> str:
        if not self._data_plane_base_url:
            raise WorkerUnavailableError(
                "data-plane transfer requested but neither server.data_plane_base_url "
                "nor server.public_base_url is set"
            )
        return self._data_plane_base_url.rstrip("/")

    def _token(self) -> str:
        if not self._worker_credential:
            raise WorkerUnavailableError(
                "data-plane transfer requested but the Worker credential is unset"
            )
        return self._worker_credential

    def _working_set_url(self, community_id: CommunityId, server_id: ServerId) -> str:
        return (
            f"{self._base()}/api/data-plane/communities/{community_id.value}"
            f"/servers/{server_id.value}/working-set"
        )

    def _snapshot_url(self, community_id: CommunityId, server_id: ServerId) -> str:
        return (
            f"{self._base()}/api/data-plane/communities/{community_id.value}"
            f"/servers/{server_id.value}/snapshot"
        )

    async def _dispatch(
        self,
        worker_id: WorkerId,
        server_id: ServerId,
        command: StartServerCommand
        | StopServerCommand
        | RestartServerCommand
        | ServerCommandCommand
        | HydrateCommand
        | SnapshotCommand
        | ReadFileCommand
        | EditFileCommand
        | ListFilesCommand,
        *,
        timeout_override: float | None = None,
    ) -> CommandOutcome:
        try:
            result = await self._control_plane.dispatch(
                worker_id=_fleet_worker(worker_id),
                server_id=str(server_id.value),
                command=command,
                timeout_override=timeout_override,
            )
        except (WorkerNotConnectedError, CommandTimedOutError) as exc:
            # Thread the cause across the seam without leaking a fleet type into the
            # servers layer: a TIMEOUT means the worker session is healthy and the
            # transfer may still be uploading (only the API future was abandoned), so
            # the final-stop snapshot must HOLD the assignment; a DISCONNECT means the
            # Worker's transfer died with the session's ctx (a body the data plane
            # already holds may still be committed), and the assignment is held too,
            # since the Worker may be back with the working set (``not_connected``). A
            # disconnect that ended the session while this command awaited its answer is
            # flagged apart from a Worker that was not connected at all: the command may
            # have run. The client is told a timeout apart from a session that is gone
            # (``_unavailable_worker_state``).
            raise WorkerUnavailableError(
                str(worker_id.value),
                upload_may_be_live=isinstance(exc, CommandTimedOutError),
                session_ended_in_flight=isinstance(exc, SessionEndedError),
                worker_state=_unavailable_worker_state(exc),
            ) from exc
        return _to_outcome(result)
