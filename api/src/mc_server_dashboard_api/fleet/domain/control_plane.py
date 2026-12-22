"""The ``ControlPlane`` Port: dispatch commands to a connected Worker.

ARCHITECTURE.md Section 5.1 places the ``ControlPlane`` on the API side: it
reaches Worker behaviour by sending an ``ApiCommand`` over the Worker's live
session stream and awaiting the correlated ``CommandResult`` (CONTROL_PLANE.md
Sections 3, 5). The interface lives in the fleet domain (the worker-facing
context that owns the stream); the gRPC servicer adapter fulfils it by routing
the command to the right outbound stream and matching the result by
``command_id``.

The command and result types here are the domain's own framework-free shapes,
not the generated wire types — the fleet domain never imports the ``mcsd`` stubs
(import-linter contract). The adapter maps these to/from the proto at the
transport edge.
"""

from __future__ import annotations

import abc
import datetime as dt
import enum
from dataclasses import dataclass, field

from mc_server_dashboard_api.fleet.domain.errors import FleetError
from mc_server_dashboard_api.fleet.domain.value_objects import DriverKind, WorkerId

# How much sooner than the API's own deadline a sent command expires on the Worker
# (issue #3305). The Worker answers EXPIRED in place of a command still waiting to
# start when its expires_after runs out; the margin lets that answer arrive while
# the API still waits, and absorbs the stream's transit time. Every awaited
# command's budget must exceed it, or the command is never sent; the configuration
# enforces that for the budget settings (config.py ``ControlSettings``).
EXPIRY_MARGIN_SECONDS = 1.0


class WorkerNotConnectedError(FleetError):
    """The target Worker has no live session to dispatch a command on.

    Raised by :meth:`ControlPlane.dispatch` when ``worker_id`` is unknown to the
    control plane (never connected, or disconnected). The caller maps this to a
    transport error; a server assigned to a gone Worker cannot be commanded
    until it reconnects (FR-WRK-4).
    """


class SessionEndedError(WorkerNotConnectedError):
    """The Worker's session ended while a dispatched command awaited its answer.

    Raised by :meth:`ControlPlane.dispatch` in place of the plain
    :class:`WorkerNotConnectedError` once the command was queued for the session
    (issue #3781). No answer can arrive any more, but the command may have
    reached the Worker and run before the session ended, unlike one dispatched to
    a Worker that was not connected, which was never queued. It may also have
    been still queued, unsent, when the session ended: the API cannot tell.
    """


class CommandTimedOutError(FleetError):
    """A dispatched command was not answered within the deadline.

    The Worker is connected but did not return a ``CommandResult`` for the
    ``command_id`` in time (CONTROL_PLANE.md Section 4.2). The command may or may
    not have taken effect; the caller treats it as a failure.
    """


class CommandResultCode(enum.Enum):
    """The result classification of a dispatched command.

    ``OK`` mirrors a ``CommandResult.success``; the failure codes mirror the
    wire ``CommandErrorCode`` (CONTROL_PLANE.md Section 7) so the caller can map
    a Worker-reported failure to a typed outcome without touching the stubs.
    """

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
    # INVALID_STATE: the in-flight command's outcome is unknown, so the caller
    # keeps its assignment/intent and retries rather than converging a state.
    BUSY = "busy"
    # The game server closed its RCON connection without replying to a console
    # command (issue #3366): the command was dropped, the server was reached.
    COMMAND_DROPPED = "command_dropped"
    # The server's server.properties is not a regular file or is too large for the
    # Worker to read (issue #3347), so a start, a restart's relaunch, a console
    # command or a running snapshot could not use it.
    SERVER_PROPERTIES_UNREADABLE = "server_properties_unreadable"
    # The command's expiry budget ran out while it waited on the Worker to start
    # (issue #3305), so the Worker did not apply it: definitively not applied, the
    # opposite of a timeout's "may have been applied".
    EXPIRED = "expired"
    # The Worker's execution backend did not answer in time, or a container of the
    # server it does not track could not be ended or ruled out (issues #3673,
    # #3678). Retryable, but unlike BUSY no other command holds the id.
    UNAVAILABLE = "unavailable"
    # The Worker refused to launch the server's working set, or to hydrate over
    # it, because a region check of the set at rest found it torn (issue #3204).
    # No retry succeeds until an operator has removed the set.
    WORKING_SET_TORN = "working_set_torn"


class FileAccessReason(enum.Enum):
    """Refines a ``FILE_ACCESS_DENIED`` result (issue #548).

    The Worker emits ``FILE_ACCESS_DENIED`` for several conditions that are NOT
    path-syntax problems; this mirrors the wire ``FileAccessReason`` so the
    caller can map each to an honest problem reason without touching the stubs.
    ``UNSPECIFIED`` is a non-file failure or a genuine path denial.
    """

    UNSPECIFIED = "unspecified"
    IS_A_DIRECTORY = "is_a_directory"
    NOT_A_DIRECTORY = "not_a_directory"
    SYMLINK_REFUSED = "symlink_refused"
    PAYLOAD_TOO_LARGE = "payload_too_large"


class TransferFailureReason(enum.Enum):
    """Refines a ``TRANSFER_FAILED`` result (issue #3976).

    Mirrors the wire ``TransferFailureReason``. ``UNSPECIFIED`` is a transfer
    failure the Worker did not name, and any other failure.
    """

    UNSPECIFIED = "unspecified"
    # A hydrate refused the stored working set: it holds a member the Worker's
    # snapshot walk would refuse to pack.
    MEMBER_NAME_REFUSED = "member_name_refused"
    # A snapshot refused the working set: its pre-pack region check found
    # corrupt region files (issue #900).
    WORKING_SET_CORRUPT = "working_set_corrupt"


class FileEntryKind(enum.Enum):
    """What a listed entry itself is, mirroring the wire ``FileEntryKind`` (#3359).

    The Worker judges it without following a link. Only a ``FILE`` can be read
    and only a ``DIRECTORY`` listed.
    """

    FILE = "file"
    DIRECTORY = "directory"
    SYMLINK = "symlink"
    OTHER = "other"


@dataclass(frozen=True)
class FileEntry:
    """One child of a listed directory in a running server's working set."""

    name: str
    kind: FileEntryKind
    size: int


@dataclass(frozen=True)
class FileListing:
    """A directory listing returned by a ``ListFiles`` command.

    ``truncated`` is set when the directory held more entries than the Worker's
    per-listing cap and ``entries`` was clipped to that cap.
    """

    entries: tuple[FileEntry, ...] = ()
    truncated: bool = False


@dataclass(frozen=True)
class CommandResult:
    """The Worker's answer to a dispatched command.

    ``code`` is ``OK`` on success; any other value carries the Worker's failure
    classification. ``message`` is the human-readable detail (empty on success).
    ``output`` carries the console/RCON text of a ``ServerCommand``; ``file_content``
    carries the bytes read by a ``ReadFile``; ``file_listing`` carries the directory
    listing of a ``ListFiles`` (all empty/None otherwise, and mutually exclusive,
    mirroring the wire ``CommandResult`` ``result`` oneof).
    """

    code: CommandResultCode
    message: str = ""
    output: str = ""
    file_content: bytes = b""
    file_listing: FileListing | None = None
    # Refines a FILE_ACCESS_DENIED failure (issue #548); UNSPECIFIED for any
    # other code.
    file_access_reason: FileAccessReason = FileAccessReason.UNSPECIFIED
    # The Worker DECLARING it still holds this server's working set locally, at
    # this generation, now the command has finished (issue #2481). Only a
    # snapshot sets it, and only when the Worker's own generation marker was
    # published at that value. ``None`` is "declared nothing" — a snapshot that
    # GC'd the scratch, one whose marker stamp was refused, or a Worker too old
    # to send the field — and the held inventory is then left untouched.
    held_generation: int | None = None
    # Whether a failed hydrate got as far as replacing the Worker's working dir
    # (issue #4041). The Worker says it on every TRANSFER_FAILED of a hydrate:
    # ``False`` when the hydrate failed before its swap, so the working dir is as
    # it was. ``None`` is "not said": any other failure, or a Worker too old to
    # send the field.
    swap_began: bool | None = None
    # Refines a TRANSFER_FAILED failure (issue #3976); UNSPECIFIED for any other
    # code.
    transfer_failure_reason: TransferFailureReason = TransferFailureReason.UNSPECIFIED
    # The instant the API read the Worker's answer off the stream, before any
    # await, as a report is stamped (issues #4117, #4118). A write that converges
    # observed state from the answer is stamped with it, so it orders against the
    # Worker's reports by when the API learned each. ``None`` for a result no
    # Worker sent: a command the API refused to send.
    answered_at: dt.datetime | None = None

    @property
    def success(self) -> bool:
        return self.code is CommandResultCode.OK


class LaunchMode(enum.Enum):
    """How the Worker launches a server's process (CONTROL_PLANE.md Section 5).

    ``JAR`` is the historical ``java -jar <jar> nogui`` launch (vanilla / Paper /
    Fabric). ``FORGE_ARGSFILE`` runs the supervised Forge installer on first start
    then launches via the generated args file (issue #305/#306/#307).
    ``NEOFORGE_ARGSFILE`` does the same for NeoForge, through the args file
    NeoForge generates (issue #4986). The mode is carried explicitly on the
    command, never inferred from the working-set contents.
    """

    JAR = "jar"
    FORGE_ARGSFILE = "forge_argsfile"
    NEOFORGE_ARGSFILE = "neoforge_argsfile"


@dataclass(frozen=True)
class StartServerCommand:
    """Launch a server on the Worker (CONTROL_PLANE.md Section 5)."""

    driver: DriverKind
    jar_relpath: str
    minecraft_version: str
    launch_mode: LaunchMode = LaunchMode.JAR
    # The per-server memory ceiling in bytes (the operator-declared limit, issue
    # #706). 0 means "unset" — the Worker driver picks a default heap, preserving
    # the pre-#706 launch. The Worker derives ``-Xmx`` from this limit; it is not a
    # pre-computed JVM flag.
    memory_limit_bytes: int = 0
    # The per-server CPU allocation in millicores (the operator-declared soft share,
    # issue #723). 0 means "unset" — the Worker driver applies its default weight.
    # Carried as-is; there is no derivation step (unlike ``-Xmx``).
    cpu_millis: int = 0
    # Files the Worker writes into the working set right before the launch
    # (issue #3271).
    edits_before_launch: tuple[EditFileCommand, ...] = ()
    # The server.properties seed the Worker applies before the launch, and before
    # the relaunch of a restart that carries none (issues #2826, #4769); empty
    # writes nothing. It holds the RCON password, so it is kept out of the repr.
    server_properties_seed: bytes = field(default=b"", repr=False)


@dataclass(frozen=True)
class StopServerCommand:
    """Stop a running server; ``force`` skips the graceful path."""

    force: bool = False


@dataclass(frozen=True)
class RestartServerCommand:
    """Stop then start the server in place.

    ``edits_before_launch`` are written into the working set between the stop and
    the relaunch (issue #3271).
    """

    edits_before_launch: tuple[EditFileCommand, ...] = ()
    # The server.properties seed the relaunch applies instead of its start's
    # (issue #4769); empty applies the start's. It holds the RCON password, so it
    # is kept out of the repr.
    server_properties_seed: bytes = field(default=b"", repr=False)


@dataclass(frozen=True)
class ServerCommandCommand:
    """Forward an RCON/console line; the output rides the result (FR-SRV-5)."""

    line: str


@dataclass(frozen=True)
class HydrateCommand:
    """Trigger the Worker to pull its working set from the data plane (FR-DATA-4).

    Carries the API-terminated HTTP transfer URL and a short-lived token; the
    bulk bytes never traverse the control-plane stream (CONTROL_PLANE.md Section 5).
    """

    transfer_url: str
    transfer_token: str


@dataclass(frozen=True)
class SnapshotCommand:
    """Trigger the Worker to push its working set to the data plane (FR-DATA-4).

    ``final`` marks a stop's final snapshot. On the wire it has the Worker first
    end the containers its failed starts left running for a stopped server, then
    pack what their shutdown saves left (issue #4053). The dispatcher also keys on
    it (issue #891): only a final snapshot wedges the row at (stopped, stopped,
    assigned), so only its timeout may promote a late-result record. Periodic and
    on-demand snapshots leave it ``False``: they end nothing, and a stale late
    result of theirs must never clear a later final snapshot's hold.

    ``hold`` names the hold a final snapshot settles: the server row's
    ``updated_at`` as the stop read it before the dispatch (issue #4081). It never
    goes on the wire. The dispatcher keeps it with a late result's record, so a
    held retry of that result cannot release a newer hold of the server.
    """

    transfer_url: str
    transfer_token: str
    final: bool = False
    hold: dt.datetime | None = None


@dataclass(frozen=True)
class ReadFileCommand:
    """Read ``path`` from a running server's live working set (Section 6.9, 7.2).

    The bytes ride the result's ``file_content``; the small, latency-sensitive
    read stays on the control-plane stream (ARCHITECTURE.md Section 7.2), not the
    bulk data plane. Path-traversal protection is enforced on the Worker side.
    """

    path: str


@dataclass(frozen=True)
class EditFileCommand:
    """Write ``content`` to ``path`` in a running server's live working set."""

    path: str
    content: bytes


@dataclass(frozen=True)
class ListFilesCommand:
    """List a directory in a running server's live working set (Section 6.9, 7.2).

    The listing rides the result's ``file_listing``; ``path == "."`` lists the
    working-set root. Path-traversal protection is enforced on the Worker side
    (FR-FILE-4), and the listing is read-only.
    """

    path: str


@dataclass(frozen=True)
class TunnelDialCommand:
    """Tell the Worker to dial back the relay's tunnel listener (RELAY.md Section 5).

    Dispatched as a side effect of a TUNNEL ``ResolveJoin`` decision, fire-and-
    forget: the Worker's "result" is the dial-back arriving at the relay, so the
    API does not block on the ``CommandResult`` (it is logged for diagnostics).
    Everything the Worker needs arrives in-band so it requires zero new config.
    """

    endpoint: str
    token: str
    tls_ca_pem: str


@dataclass(frozen=True)
class OpenBedrockTunnelCommand:
    """Tell the Worker to open a Bedrock relay tunnel for one server (issue #1544).

    Dispatched fire-and-forget, like ``TunnelDialCommand``, but from a different
    trigger: not a relay-initiated ``ResolveJoin``, but the API's own observation
    that a Bedrock-enabled server (non-null ``server.bedrock_port``) reached
    running state, or a relay ``Register`` that changed the stored registration
    while it runs (issue #5212). ``token`` is the credential the Worker presents
    on its future QUIC dial-out (issue #1546); unlike ``TunnelDialCommand.token``
    (single-use, 10 s TTL, matched locally by the relay because it minted the
    waiter itself), this token is valid for the tunnel's whole lifetime -- until
    a matching ``CloseBedrockTunnelCommand`` or this process's exit -- and the
    relay validates it, at the dial's handshake only, against the API
    (``RelayService.ValidateBedrockTunnel``) rather than matching it locally,
    since the relay has no prior waiter to match an API-initiated open against.
    """

    relay_endpoint: str
    bedrock_port: int
    token: str
    tls_ca_pem: str


@dataclass(frozen=True)
class CloseBedrockTunnelCommand:
    """Tell the Worker to close a server's Bedrock relay tunnel (issue #1544).

    Dispatched fire-and-forget when the server's observed state leaves running
    (stop, crash, or restart) -- the mirror image of
    :class:`OpenBedrockTunnelCommand`.
    """


@dataclass(frozen=True)
class ReclaimDeletedServerCommand:
    """Tell a Worker the server was deleted, so it reclaims what it holds (#3679).

    Dispatched fire-and-forget to every connected Worker once a delete has
    committed. The Worker reclaims the server's leftover container and scratch as
    it does for an id its ``RegisterAck`` reports deleted; that registration-time
    reclaim stays the backstop for a Worker this one does not reach.
    """


# The union of commands the lifecycle layer dispatches. File access (ReadFile /
# EditFile / ListFiles) rides this stream for running servers (ARCHITECTURE.md
# Section 7.2). TunnelDial rides it for a relay join (RELAY.md Section 5).
# OpenBedrockTunnel/CloseBedrockTunnel ride it for the Bedrock relay tunnel
# lifecycle (issue #1544). ReclaimDeletedServer rides it for a delete (#3679).
Command = (
    StartServerCommand
    | StopServerCommand
    | RestartServerCommand
    | ServerCommandCommand
    | HydrateCommand
    | SnapshotCommand
    | ReadFileCommand
    | EditFileCommand
    | ListFilesCommand
    | TunnelDialCommand
    | OpenBedrockTunnelCommand
    | CloseBedrockTunnelCommand
    | ReclaimDeletedServerCommand
)


class ControlPlane(abc.ABC):
    """Port: send an ``ApiCommand`` to a Worker and await its ``CommandResult``."""

    @abc.abstractmethod
    async def dispatch(
        self,
        *,
        worker_id: WorkerId,
        server_id: str,
        command: Command,
        timeout_override: float | None = None,
    ) -> CommandResult:
        """Send ``command`` for ``server_id`` to ``worker_id`` and await the result.

        Raises :class:`WorkerNotConnectedError` if the Worker has no live
        session, its :class:`SessionEndedError` subclass if the session ends
        while the command awaits its result, and :class:`CommandTimedOutError` if
        no correlated result arrives before the deadline. Otherwise returns the
        :class:`CommandResult` (success or a typed failure).

        ``timeout_override`` replaces the adapter's default command deadline for
        this one dispatch (issue #822): the hydrate phase of a start gets a longer
        budget than the general command timeout because pulling a large working set
        routinely outlasts it. ``None`` keeps the default.
        """
