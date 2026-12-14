"""The servers-side control-plane seam (the lifecycle layer's view of the fleet).

The lifecycle use cases must place a server on a Worker, dispatch lifecycle /
RCON commands to it, and adjust the Worker's placement load — all fleet concerns.
The servers domain and application may not import the fleet context (import-linter
contract), so they depend on this narrow Port; the wiring binds it to a fleet
adapter that drives the real ``WorkerRegistry`` and ``ControlPlane``.

The Port speaks the servers domain's own types: a :class:`WorkerId` value
and a plain :class:`CommandOutcome`. No fleet type crosses the seam.
"""

from __future__ import annotations

import abc
import datetime as dt
import enum
from collections.abc import Sequence
from dataclasses import dataclass

from mc_server_dashboard_api.servers.domain.committed_resources import (
    CommittedResources,
)
from mc_server_dashboard_api.servers.domain.errors import ServerError
from mc_server_dashboard_api.servers.domain.file_store import FileEntryKind
from mc_server_dashboard_api.servers.domain.store_generation import StoreStamp
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
    ServerType,
    WorkerId,
)

# The longest console line a server accepts, in UTF-8 bytes, inclusive (issue
# #3363). The Worker forwards a line as one RCON command packet, and the game
# server reads each packet with a single 1,460-byte read: 14 bytes of framing
# (length, id, type, two NUL terminators) leave 1,446 for the line, and a longer
# packet makes the server drop the connection without answering. The Worker holds
# the same number (``MaxConsoleLineBytes``); both are pinned to
# ``proto/contract/control_plane_limits.json``.
MAX_CONSOLE_LINE_BYTES = 1446


def console_line_bytes(line: str) -> int:
    """The size the Worker measures ``line`` at: its UTF-8 encoding, in bytes.

    ``surrogatepass`` so a lone surrogate is counted, not raised on: what such a
    line does further down is not this bound's question.
    """

    return len(line.encode("utf-8", "surrogatepass"))


class WorkerUnavailableError(ServerError):
    """The assigned Worker has no live session to dispatch a command on.

    Raised by the control-plane seam when the target Worker is not connected
    (never connected, disconnected, or its command timed out). The lifecycle use
    case surfaces this so the edge can return a typed transport error.

    ``upload_may_be_live`` distinguishes the two underlying causes for a data
    transfer (snapshot/hydrate), which the lifecycle layer must treat differently
    without importing the fleet exception types (import-linter contract):

    * ``False`` (default, a worker disconnect): the worker session is gone, so
      its ``serveCtx`` is cancelled and any in-flight transfer died worker-side —
      nothing is still uploading.
    * ``True`` (a command timeout): the worker session is healthy and the API
      deadline only abandoned the pending future; the proto has no command-cancel,
      so the worker keeps uploading to completion and may publish late. The final
      stop snapshot must therefore HOLD the assignment (issue #847) the same way a
      cancellation does, rather than release the row while the upload is in flight.

    ``session_ended_in_flight`` splits the disconnect case by whether the command
    could have run (issue #3781). ``True`` means the Worker's session ended while
    the command awaited its answer: it may have reached the Worker and run, or
    still sat queued, unsent; the API cannot tell. ``False`` means the Worker was
    not connected at dispatch, so nothing was queued, or the cause was a timeout.
    Either way the Worker's transfer, if any, ended with the session, so
    ``upload_may_be_live`` stays ``False`` for it. A body the data plane already
    holds may still be committed: the data plane's count of uploads tracks that,
    not this flag (issue #4004).

    ``worker_state`` is what the lifecycle routes tell the client about the
    Worker (issue #3820), set by whoever knows the cause: never inferred from the
    two flags above, which are about transfers. ``None`` says nothing about the
    Worker, for example a data-plane setting the API lacks.
    """

    def __init__(
        self,
        *args: object,
        upload_may_be_live: bool = False,
        session_ended_in_flight: bool = False,
        worker_state: UnavailableWorkerState | None = None,
    ) -> None:
        super().__init__(*args)
        self.upload_may_be_live = upload_may_be_live
        self.session_ended_in_flight = session_ended_in_flight
        self.worker_state = worker_state


class UnavailableWorkerState(enum.Enum):
    """What the API knows about a Worker that gave no answer (issue #3820).

    The value is the ``worker_state`` member of a lifecycle route's 503
    ``worker_unavailable`` (AUTH_API.md Section 2). The two need different
    recovery: the reconciler skips the servers of a Worker that is not
    connected until it returns, while one that did not answer in time is
    connected and may still finish the command.
    """

    # Not connected at dispatch, or its session ended while the command waited.
    NOT_CONNECTED = "not_connected"
    # Connected, but the command was not answered within its deadline, or a
    # final snapshot it answered as failed still had its upload committed when
    # the deadline ran out (issue #4004).
    NO_ANSWER = "no_answer"


class PinnedWorkerState(enum.Enum):
    """Why a server's pinned Worker cannot take it (issue #4096).

    The value is the ``worker_state`` member of a start's 409
    ``pinned_worker_unavailable`` (AUTH_API.md Section 2). A pinned server is
    placed only on its Worker, so each of these refuses the start.
    """

    # Not registered with this API process, its registration not yet past the
    # rebuild of its assignments (issue #4799), or its session gone.
    NOT_CONNECTED = "not_connected"
    # Connected, but drained: it takes no placement.
    DRAINING = "draining"
    # Connected, but at its advertised server cap or without the memory the
    # server declares.
    FULL = "full"


class HeldServerWorkerNotConnectedError(WorkerUnavailableError):
    """A stop of a server held by a refused final snapshot found its Worker gone.

    The server is ``desired=stopped`` and still assigned, with the refusal
    recorded (``final_snapshot_refusal``), so the snapshot it is held for is
    still owed (issue #4111). Without its Worker the stop can neither retry it
    nor release the server without it, so it changes nothing. The release
    comes from the Worker's return, the disconnected-Worker grace, or the
    explicit release without the snapshot, which the edge names in the 503.
    """

    def __init__(self, *args: object) -> None:
        super().__init__(*args, worker_state=UnavailableWorkerState.NOT_CONNECTED)


class CommandStatus(enum.Enum):
    """The outcome class of a dispatched command (mirrors the wire result code)."""

    OK = "ok"
    SERVER_NOT_FOUND = "server_not_found"
    INVALID_STATE = "invalid_state"
    DRIVER_UNAVAILABLE = "driver_unavailable"
    FILE_ACCESS_DENIED = "file_access_denied"
    TRANSFER_FAILED = "transfer_failed"
    INTERNAL = "internal"
    # Sanitized start-failure categories the Worker classifies (issue #225).
    PORT_CONFLICT = "port_conflict"
    IMAGE_MISSING = "image_missing"
    # Another mutating lifecycle command is already in flight for the server, so
    # the Worker refused this one without applying it (issue #824). Distinct from
    # INVALID_STATE: the in-flight command's outcome is unknown, so the lifecycle
    # layer keeps the assignment/intent and retries rather than converging a state.
    BUSY = "busy"
    # The game server closed its RCON connection without replying to a console
    # command (issue #3366): the command was dropped, the server was reached.
    COMMAND_DROPPED = "command_dropped"
    # The server's server.properties is not a regular file or is too large for the
    # Worker to read (issue #3347), so a start, a restart's relaunch, a console
    # command or a running snapshot could not use it.
    SERVER_PROPERTIES_UNREADABLE = "server_properties_unreadable"
    # The command waited on the Worker past its expiry budget and was not applied
    # (issue #3305): definitively not applied, unlike a timeout, which may have
    # been.
    EXPIRED = "expired"
    # The Worker's execution backend did not answer in time, or a container of the
    # server it does not track could not be ended or ruled out (issues #3673,
    # #3678): the command did not complete successfully (a start the bound cut
    # short may still have run its container, which the Worker then removes or
    # records as a leftover), and unlike BUSY no other command holds the id, so a
    # retry is backed off rather than sent at once.
    UNAVAILABLE = "unavailable"
    # The Worker refused to launch the server's working set, or to hydrate over
    # it, because a region check of the set at rest found it torn (issue #3204).
    # The Worker wrote nothing to the set but its verdict, and no retry succeeds
    # until an operator has removed the set.
    WORKING_SET_TORN = "working_set_torn"


class FileAccessReason(enum.Enum):
    """Refines a ``FILE_ACCESS_DENIED`` outcome (issue #548).

    The Worker collapses several distinct conditions into ``FILE_ACCESS_DENIED``;
    this carries which one so the file use cases map each to an honest problem
    reason instead of a blanket ``invalid_path``. Same names as the wire/fleet
    enum, a distinct type on this side of the seam. ``UNSPECIFIED`` is a genuine
    path denial (the historical 422 ``invalid_path``).
    """

    UNSPECIFIED = "unspecified"
    IS_A_DIRECTORY = "is_a_directory"
    NOT_A_DIRECTORY = "not_a_directory"
    SYMLINK_REFUSED = "symlink_refused"
    PAYLOAD_TOO_LARGE = "payload_too_large"


class TransferFailureReason(enum.Enum):
    """Refines a ``TRANSFER_FAILED`` outcome (issue #3976).

    Same names as the wire/fleet enum, a distinct type on this side of the seam.
    ``UNSPECIFIED`` is a transfer failure the Worker did not name.
    """

    UNSPECIFIED = "unspecified"
    # A hydrate refused the stored working set: it holds a member the Worker's
    # snapshot walk would refuse to pack, past the member-name rule's depth or
    # path bound.
    MEMBER_NAME_REFUSED = "member_name_refused"
    # A snapshot refused the working set: the Worker's pre-pack region check
    # found corrupt region files (issue #900).
    WORKING_SET_CORRUPT = "working_set_corrupt"


@dataclass(frozen=True)
class FileEntry:
    """One child of a running server's directory listing (file:read).

    The shape is the file layer's listing entry (name / kind / size) so a
    running-server listing unifies with an at-rest one (Section 6.9).
    """

    name: str
    kind: FileEntryKind
    size: int


@dataclass(frozen=True)
class FileListing:
    """A directory listing returned by a ``list_files`` dispatch.

    ``truncated`` is set when the directory held more entries than the Worker's
    per-listing cap and ``entries`` was clipped to that cap.
    """

    entries: tuple[FileEntry, ...] = ()
    truncated: bool = False


@dataclass(frozen=True)
class CommandOutcome:
    """The Worker's answer to a dispatched command.

    ``status`` is ``OK`` on success; any other value carries the Worker's failure
    classification. ``message`` is the human-readable detail; ``output`` is the
    console/RCON text of a ``server_command`` (empty otherwise); ``file_content``
    is the bytes read by a ``read_file`` (empty otherwise); ``listing`` is the
    directory listing of a ``list_files`` (``None`` otherwise). The payload fields
    are mutually exclusive per command, mirroring the wire ``CommandResult``
    ``result`` oneof.
    """

    status: CommandStatus
    message: str = ""
    output: str = ""
    file_content: bytes = b""
    listing: FileListing | None = None
    # Refines a FILE_ACCESS_DENIED status (issue #548); UNSPECIFIED otherwise.
    file_access_reason: FileAccessReason = FileAccessReason.UNSPECIFIED
    # The Worker DECLARING it still holds this server's working set locally, at
    # this generation (issue #2481). Set by a snapshot outcome only, and only
    # when the Worker's own generation marker was published at that value;
    # ``None`` is "declared nothing". See :meth:`ControlPlane.record_held_generation`.
    held_generation: int | None = None
    # Whether a failed hydrate got as far as replacing the Worker's working dir
    # (issue #4041): ``False`` when it failed before its swap, so the working dir
    # is as it was. ``None`` is "not said", which a caller must read as "it may
    # have": the Worker says it on a hydrate's TRANSFER_FAILED only, and an older
    # Worker never does.
    swap_began: bool | None = None
    # Refines a TRANSFER_FAILED status (issue #3976); UNSPECIFIED otherwise.
    transfer_failure_reason: TransferFailureReason = TransferFailureReason.UNSPECIFIED
    # The instant the API read the Worker's answer, before any await, as it
    # stamps a Worker's report (issues #4117, #4118). The observed state a
    # lifecycle operation converges from the answer is stamped with it, so a
    # report read after the answer wins over the convergence and one read before
    # it loses, whichever is written first. ``None`` for an outcome no Worker
    # sent.
    answered_at: dt.datetime | None = None

    @property
    def success(self) -> bool:
        return self.status is CommandStatus.OK


@dataclass(frozen=True)
class FileEdit:
    """A file a launch writes into the working set before it starts (#3271).

    ``rel_path`` is relative to the working-set root. The Worker writes it as an
    ``edit_file`` does, after a restart's stop and before the process starts.
    """

    rel_path: str
    content: bytes


class ControlPlane(abc.ABC):
    """Port: the lifecycle layer's seam to placement + command dispatch."""

    @abc.abstractmethod
    async def place(
        self,
        *,
        server_id: ServerId,
        memory_limit_mb: int | None,
        committed_by_worker: dict[WorkerId, CommittedResources],
        pinned_worker_id: WorkerId | None = None,
    ) -> WorkerId | PinnedWorkerState | None:
        """Choose an eligible Worker, or ``None`` if none.

        Resource-aware placement (#710): ``memory_limit_mb`` is the new server's
        declared memory request (``None`` = unset, not memory-gated), and
        ``committed_by_worker`` is the commit-based per-worker accounting the
        application layer summed from the assigned servers (it owns the DB read;
        this seam stays free of persistence). The adapter merges these with the
        registry's advertised capacity and feeds the pure ``place`` function.

        On a successful choice the adapter RESERVES ``server_id`` on the chosen
        Worker atomically (#778), in the same await-free section that read the
        candidates' load, so a concurrent placement sees the slot taken and two
        starts cannot both claim a Worker's last capacity slot. The caller MUST
        later either confirm the reservation (:meth:`increment_assignment` after
        the lifecycle commit) or release it (:meth:`release_reservation` if the
        commit is lost).

        ``None`` is the typed no-eligible-worker outcome (FR-WRK-3); the use case
        maps it to a transport error rather than treating placement failure as
        an exception. No reservation is made when ``None`` is returned.

        ``pinned_worker_id`` is the server's pin (issue #4096). When it is set,
        only that Worker is considered, in the same await-free section, and a
        :class:`PinnedWorkerState` says why it cannot take the server; nothing
        is reserved then either. ``None`` is never returned for a pinned server.
        """

    @abc.abstractmethod
    def is_worker_connected(self, *, worker_id: WorkerId) -> bool:
        """Return whether ``worker_id`` currently has a live session (FR-WRK-2).

        The snapshot scheduler skips a server whose assigned Worker is gone
        rather than dispatching a doomed snapshot trigger; the server is
        re-evaluated on a later tick once the Worker reconnects (FR-DATA-5/7).
        """

    @abc.abstractmethod
    def worker_offline_since(self, *, worker_id: WorkerId) -> dt.datetime | None:
        """The instant from which ``worker_id`` has read not connected (issue #3963).

        The earlier of the end of its session and the lapse of its heartbeats,
        so the first instant :meth:`is_worker_connected` answered ``False``.
        ``None`` while the Worker is connected, and for a Worker that has not
        registered with this process. The reconciler releases a disconnected
        Worker's server no sooner than a grace after it.
        """

    @abc.abstractmethod
    def worker_session_ended_at(self, *, worker_id: WorkerId) -> dt.datetime | None:
        """The instant ``worker_id``'s current session ended (issue #4130).

        Set as the session's teardown, or the refusal of its registration,
        marks the Worker disconnected, which comes after every report of that
        session. ``None`` while that session is current, a Worker whose
        heartbeats have lapsed included, and for a Worker that has not
        registered with this process. The reconciler marks the servers of a
        Worker whose session ended a grace ago ``unknown``, stamped with this
        instant, in case the teardown's own write did not land.
        """

    @abc.abstractmethod
    def record_held_generation(
        self, *, worker_id: WorkerId, server_id: ServerId, generation: int
    ) -> None:
        """Record that ``worker_id`` now holds ``server_id`` at ``generation`` (#2477).

        The held-working-set inventory is seeded by the Worker's registration
        advertisement, which says nothing about a server placed since — so without
        this the inventory is permanently ``None`` for those servers and both the
        skip-hydrate decision (#763) and the reconciler's short held-start grace
        (#999) degrade to "always hydrate, always wait the full grace".

        ``generation`` MUST NOT be newer than the working set the Worker actually
        holds. Understating it only costs an unnecessary hydrate; overstating it makes
        a later start skip a hydrate it needs and boot a stale/absent working set — a
        #696-class world rollback. The bar for a caller is therefore not "the Worker
        probably holds this" but "the API can PROVE the Worker holds at least this".

        Two events clear that bar, and each proves retention differently:

        - A SUCCESSFUL hydrate. Prefer the generation the WORKER DECLARED it served
          (#2500, ``CommandOutcome.held_generation``): it stamps that field from its own
          marker write at hydrate completion, the same on-disk fact the snapshot case
          below states. Fall back to the store generation read immediately BEFORE the
          transfer was dispatched (#2477) only when the Worker declared nothing — an
          older Worker that predates the field. The pre-read can only understate (the
          data plane serves the store's generation at pull time, at or after that read,
          and a publish landing between the read and the hydrate's completion leaves it
          further behind), so a declared value is always >= it: preferring the
          declaration when present and the pre-read otherwise records the greater of the
          two, never worse than #2477 and safe against a downlevel Worker.
        - A snapshot publish on which the WORKER DECLARED the generation it still
          holds (#2481, ``CommandOutcome.held_generation``). The API cannot derive
          this one itself: whether the Worker still holds what it published depends
          on which branch it took Worker-side — a running-id snapshot keeps the
          scratch, a stopped-id one GCs it (``removeScratch``, #762/#841) and holds
          nothing afterwards, and a server observed CRASHED under ``desired=running``
          reaches the stopped-id branch with no race at all. So the Worker states it:
          it sets the field from the result of writing its own generation marker, the
          same on-disk fact it re-advertises in ``Register.held_servers``, and leaves
          it unset on both branches that end with no marker at that generation. Pass
          the declared value through unchanged; never substitute an API-side reading
          of the store, which cannot tell the two branches apart.
        """

    @abc.abstractmethod
    def forget_held_generation(
        self, *, worker_id: WorkerId, server_id: ServerId
    ) -> None:
        """Drop ``worker_id``'s entry for ``server_id`` (issue #4005).

        Called on a successful snapshot that declared nothing: the Worker deleted
        the scratch (the stopped-id branch), or could not stamp its marker over the
        tree it packed. The entry recorded earlier in the session is that publish's
        base, which the store's stamp records, so if kept it would let a start skip
        the hydrate over a scratch that is gone. The forget lasts until the
        Worker's next registration, which advertises whatever scratch survives at
        the marker it carries. A failed snapshot forgets nothing: the Worker still
        holds the tree it packed.
        """

    @abc.abstractmethod
    def held_generation_recorded(
        self, *, worker_id: WorkerId, server_id: ServerId
    ) -> bool:
        """Whether the API recorded ``worker_id``'s held entry itself (issue #4005).

        True when :meth:`record_held_generation` wrote the entry for
        ``server_id`` in the Worker's current registration: from a hydrate the
        API served or a snapshot on which the Worker declared what it holds.
        False for a generation the Worker advertised at registration, and for no
        entry. A re-registration resets it. :func:`may_skip_hydrate` takes the
        store stamp's base only for a recorded entry.
        """

    @abc.abstractmethod
    def held_generation(
        self, *, worker_id: WorkerId, server_id: ServerId
    ) -> int | None:
        """Return the generation ``worker_id`` reported holding for ``server_id``.

        Answers from the held-working-set inventory the Worker advertised on its
        current registration, kept current within that session by
        :meth:`record_held_generation` (issue #2477). The lifecycle layer consults it on
        a same-worker restart (``redispatch_start``): it skips the destructive hydrate
        only when the held generation is at least the authoritative store generation
        (the Worker's scratch is at least as fresh as the store, so hydrating would
        clobber the newer scratch with the last snapshot), or is the base the store's
        stamp records for that Worker's own publish and was recorded in the
        Worker's current registration (issue #4005). ``None`` for a
        disconnected/unknown Worker, and ``None`` once the Worker re-registers
        without that id (e.g. its scratch was wiped or GC'd) — so the start hydrates
        rather than booting an empty/absent working set. A held generation older than
        the store generation likewise hydrates (presence at a stale generation, e.g.
        an A->B->A leftover scratch).
        """

    @abc.abstractmethod
    def holds_fresh_working_set(
        self, *, worker_id: WorkerId, server_id: ServerId, store: StoreStamp
    ) -> bool:
        """Return whether ``worker_id`` holds a working set a start may skip-hydrate.

        ``True`` exactly when :func:`may_skip_hydrate`, the test the lifecycle layer
        uses to skip the destructive hydrate on a same-worker restart (issues #763,
        #4005), holds for the held generation — i.e. the Worker reports holding a
        generation at least as fresh as the authoritative store, or, recorded in
        its current registration, the one the store's stamp names as the base of
        its own publish, so the start is command-only (no hydrate). ``False``
        when nothing is held (``held_generation`` is ``None``) or the held
        generation is stale.

        The reconciler consults this to pick the SHORT held-start grace for a
        ``redispatch_start`` that will skip hydrate, versus the full grace for one
        that will hydrate (issue #999). It does not re-check connectivity — the
        caller has already confirmed the Worker is connected via
        :meth:`is_worker_connected`.
        """

    @abc.abstractmethod
    def increment_assignment(self, *, worker_id: WorkerId, server_id: ServerId) -> None:
        """Confirm ``server_id``'s reservation as a committed placement (#778).

        Called after the lifecycle commit lands. Converts the reservation that
        :meth:`place` made into a committed assignment; placement load is unchanged
        (the reservation already counted it). A no-op if the reservation is gone
        because a reconnect rebuild already counted the committed row.
        """

    @abc.abstractmethod
    def release_reservation(self, *, worker_id: WorkerId, server_id: ServerId) -> None:
        """Release ``server_id``'s reservation when its commit is lost (#778).

        Called when the placement fails BEFORE the lifecycle commit (a lost
        compare-and-set), freeing the tentatively-held slot without it ever
        counting as a committed assignment.
        """

    @abc.abstractmethod
    def decrement_assignment(self, *, worker_id: WorkerId, server_id: ServerId) -> None:
        """Record ``server_id`` removed from ``worker_id`` (load--, committed mem--).

        Carries ``server_id`` so the registry sheds that assignment's declared memory
        with its count (#843), keeping the committed-memory axis in step.
        """

    @abc.abstractmethod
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
        """Dispatch StartServer to ``worker_id`` and await the result (FR-SRV-2).

        ``server_type`` selects the Worker launch mode: ``forge`` launches via the
        supervised installer + args file, every other type via the historical JAR
        launch (issue #307).

        ``memory_limit_bytes`` is the per-server memory ceiling (issue #706); 0
        means unset, so the Worker driver picks a default heap.

        ``cpu_millis`` is the per-server CPU allocation in millicores (issue #723);
        0 means unset, so the Worker driver applies its default weight.

        ``edits`` are written into the working set right before the launch, and a
        write that fails fails the start without launching (issue #3271).

        ``server_properties_seed`` is applied before the launch, and before a
        restart's relaunch when the restart carries none of its own: written
        whole when the working set has no ``server.properties``, and as its port
        and RCON lines over a regular one, and the launch container publishes its
        ports (issues #2826, #4769). Empty writes nothing. It holds the RCON
        password and is never logged.

        The command is queued for the Worker before the first suspension. The
        start's last check is synchronous with that enqueue, so a stop sent later
        is queued behind this start (issue #3739).
        """

    @abc.abstractmethod
    async def stop(
        self, *, worker_id: WorkerId, server_id: ServerId, force: bool = False
    ) -> CommandOutcome:
        """Dispatch StopServer (graceful unless ``force``) and await the result."""

    @abc.abstractmethod
    async def restart(
        self,
        *,
        worker_id: WorkerId,
        server_id: ServerId,
        edits: Sequence[FileEdit] = (),
        server_properties_seed: bytes = b"",
    ) -> CommandOutcome:
        """Dispatch RestartServer to ``worker_id`` and await the result.

        ``edits`` are written into the working set after the stop and before the
        relaunch. A write that fails fails the restart, and the server is left
        stopped rather than relaunched (issue #3271).

        ``server_properties_seed`` is applied before the relaunch as a start's is,
        instead of the seed its start carried, and replaces that seed for a later
        restart that carries none (issue #4769). Empty applies the start's. It
        holds the RCON password and is never logged.
        """

    @abc.abstractmethod
    async def command(
        self, *, worker_id: WorkerId, server_id: ServerId, line: str
    ) -> CommandOutcome:
        """Forward an RCON/console line and await the output (FR-SRV-5)."""

    @abc.abstractmethod
    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        """Trigger a working-set hydrate before launch and await it (FR-DATA-4).

        The adapter addresses the data-plane endpoint for ``(community_id,
        server_id)`` and hands the Worker the URL + a short-lived token; the bulk
        bytes move off the control-plane stream (CONTROL_PLANE.md Section 5).

        ``timeout_seconds`` is how long the hydrate may take, ``None`` the whole
        :meth:`hydrate_timeout_seconds`. A start passes what its wait for the
        Worker's uploads left of that budget (issue #3950).
        """

    @abc.abstractmethod
    def hydrate_timeout_seconds(self) -> float:
        """The budget of a start's hydrate (issue #822).

        A start that waits for the Worker's uploads first spends it on the wait
        and the hydrate together (issue #3950), so its hydrate phase takes no
        longer than the budget.
        """

    @abc.abstractmethod
    def snapshot_timeout_seconds(self) -> float:
        """The budget of a stop's final snapshot (issue #847).

        A final snapshot that fails then waits for the Worker's uploads of the
        server out of what the dispatch left of it (issue #4004), so the stop
        takes no longer than the budget.
        """

    @abc.abstractmethod
    def command_expiry_margin_seconds(self) -> float:
        """How much of an awaited command's budget the Worker never gets (#3305).

        A command handed no more than this is dropped unsent, so a start whose
        wait for the Worker's uploads leaves its hydrate no more than this has
        used the whole budget (issue #3950).
        """

    @abc.abstractmethod
    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        """Trigger a working-set snapshot and await it (FR-DATA-4, FR-DATA-7).

        ``final`` marks the stop-flow final snapshot (issue #891): only it holds the
        stop at (stopped, stopped, assigned), so only its dispatch timeout may
        promote a late-result record that clears the held assignment. It also
        reaches the Worker, which then first ends the containers its failed starts
        left running for a stopped server (issue #4053). Periodic and on-demand
        snapshots leave ``final=False``: they end nothing, and a stale late result of
        theirs can never clear a subsequent final-snapshot hold.

        ``hold`` names the hold a final snapshot settles: the row's ``updated_at``
        as read before the dispatch (issue #4081). It stays in the API, with a late
        result's record, so a held retry of that result releases only that hold.
        """

    @abc.abstractmethod
    async def read_file(
        self, *, worker_id: WorkerId, server_id: ServerId, rel_path: str
    ) -> CommandOutcome:
        """Read ``rel_path`` from a running server's live working set (Section 6.9).

        The bytes ride the result's ``file_content``; path-traversal protection is
        enforced on the Worker side (FR-FILE-4), so a rejected path comes back as
        a ``FILE_ACCESS_DENIED`` outcome rather than an exception.
        """

    @abc.abstractmethod
    async def edit_file(
        self,
        *,
        worker_id: WorkerId,
        server_id: ServerId,
        rel_path: str,
        content: bytes,
    ) -> CommandOutcome:
        """Write ``content`` to ``rel_path`` in a running server's working set."""

    @abc.abstractmethod
    async def list_files(
        self, *, worker_id: WorkerId, server_id: ServerId, rel_path: str
    ) -> CommandOutcome:
        """List ``rel_path`` in a running server's live working set (Section 6.9).

        The entries ride the outcome's ``listing``; path-traversal protection is
        enforced on the Worker side (FR-FILE-4), so a rejected path comes back as
        a ``FILE_ACCESS_DENIED`` outcome rather than an exception. The listing is
        read-only.
        """
