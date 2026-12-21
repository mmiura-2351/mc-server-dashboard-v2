"""Value objects for the servers context: ids, names, and the state/backend enums.

Pure, immutable, standard-library only. ``ServerId`` wraps the application-
generated UUID primary key (DATABASE.md Section 2). ``CommunityId`` /
``WorkerId`` are *foreign* references held by id value only: the servers domain
never imports the community or fleet domains (the FKs live at the persistence
layer, DATABASE.md Section 7). The enums mirror DATABASE.md's CHECK-constrained
``server`` columns exactly.
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass

from mc_server_dashboard_api.name_characters import (
    MAX_NAME_LENGTH,
    has_visible_character,
    is_refused_name_character,
)
from mc_server_dashboard_api.servers.domain.errors import InvalidServerNameError

# The reserved ``config`` key under which a server's resolved JAR content address
# (its SHA-256, the storage ``JarKey``) is recorded (issue #118). DATABASE.md
# Section 7 has no dedicated JAR column, so the resolved reference lives in the
# ``config`` JSONB blob, which the doc designates for server configuration. Start
# writes it after ensuring the JAR is pooled; the hydrate data plane reads it to
# inject ``server.jar`` into the working-set tar.
JAR_KEY_CONFIG_FIELD = "resolved_jar_sha256"

# The source fingerprint recorded alongside the pool key for update detection
# (issue #1676). On each start, the catalog is resolved and the new fingerprint
# compared to this stored value; a mismatch triggers a re-download.
JAR_SOURCE_CONFIG_FIELD = "resolved_jar_source"

# The pool key of the JAR known to be on the Worker (issue #3891): recorded only
# once a hydrate that carried the resolved JAR succeeds. ``JAR_KEY_CONFIG_FIELD``
# is the JAR to serve, written before the dispatch; a start that skips the
# hydrate, or whose hydrate fails, runs whatever ``server.jar`` the Worker's set
# holds, so the #1676 JAR-change check compares against this key instead.
JAR_DELIVERED_CONFIG_FIELD = "delivered_jar_sha256"

# The config keys only the start path writes (issue #1965). An edit never writes
# them: the update strips them from the config it is sent, and the repository's
# ``update`` leaves them as the row holds them when it writes (issue #4801).
SYSTEM_JAR_CONFIG_FIELDS = frozenset(
    {JAR_KEY_CONFIG_FIELD, JAR_SOURCE_CONFIG_FIELD, JAR_DELIVERED_CONFIG_FIELD}
)


@dataclass(frozen=True)
class ServerId:
    """The identity of a :class:`~.entities.Server` (a UUID primary key)."""

    value: uuid.UUID

    @classmethod
    def new(cls) -> ServerId:
        """Generate a fresh, random server id."""

        return cls(uuid.uuid4())


@dataclass(frozen=True)
class CommunityId:
    """A foreign reference to the owning community, by id value only.

    The servers domain never imports the community domain (DATABASE.md Section 6):
    the community is referenced here purely as a UUID. The persistence-layer FK to
    ``community.id`` enforces referential integrity and the delete cascade.
    """

    value: uuid.UUID


@dataclass(frozen=True)
class WorkerId:
    """A foreign reference to the assigned Worker, by id value only (nullable).

    Set on placement, cleared when a stop releases the server or a failed start is
    undone; a Worker disconnect keeps it (FR-WRK-4). Held here as a plain UUID; the
    servers domain never imports the fleet domain.
    """

    value: uuid.UUID


@dataclass(frozen=True)
class ServerName:
    """A server's name, unique within its community (DATABASE.md Section 7).

    Surrounding whitespace is trimmed. A blank name is rejected, and so is one
    with no character outside the format characters (Unicode ``Cf``) and the
    spaces and separators (``Zs``, ``Zl``, ``Zp``), which shows as empty (issue
    #4002), and one that carries a control character (``Cc``) or a lone
    surrogate (issue #3957), or a line or paragraph separator (issue #3988):
    the name is shown in every list and names its export's file, and a lone
    surrogate has no UTF-8 encoding to store. So is one longer than
    :data:`~mc_server_dashboard_api.name_characters.MAX_NAME_LENGTH` characters
    once trimmed (issue #3915); the column itself has no limit. The schema's
    ``UNIQUE(community_id, name)`` handles uniqueness exactly.

    A name read back from a row is built with :meth:`stored` instead, which
    checks nothing, so a row stored before the rule keeps its name.
    """

    value: str

    def __init__(self, value: str) -> None:
        trimmed = value.strip()
        if not has_visible_character(trimmed):
            raise InvalidServerNameError("server name must not be blank")
        if len(trimmed) > MAX_NAME_LENGTH:
            raise InvalidServerNameError(
                f"server name must be at most {MAX_NAME_LENGTH} characters"
            )
        if any(is_refused_name_character(c) for c in trimmed):
            raise InvalidServerNameError(
                "server name must carry no control character, line separator "
                "or lone surrogate"
            )
        object.__setattr__(self, "value", trimmed)

    @classmethod
    def stored(cls, value: str) -> ServerName:
        """The name a server row holds, exactly as it holds it."""

        name = object.__new__(cls)
        object.__setattr__(name, "value", value)
        return name


class ServerType(enum.Enum):
    """Supported Minecraft server distributions (DATABASE.md Section 7 CHECK enum).

    The persisted set; new types extend both this enum and the schema CHECK
    together. ``forge`` and ``neoforge`` need a worker-side installer step but
    are catalogued and validate normally (issue #307).
    """

    VANILLA = "vanilla"
    PAPER = "paper"
    FABRIC = "fabric"
    FORGE = "forge"
    NEOFORGE = "neoforge"


class DesiredState(enum.Enum):
    """What the operator wants (DATABASE.md Section 7 CHECK enum, FR-SRV-3).

    Source of truth for *intent*, mutated only by API operations. A freshly
    created server defaults to ``STOPPED``.
    """

    RUNNING = "running"
    STOPPED = "stopped"


class ObservedState(enum.Enum):
    """Last reported or inferred instance state (DATABASE.md Section 7 CHECK enum).

    A cache of reality, written by the control-plane event handler from Worker
    reports (FR-SRV-4) and by the API on the paths DATABASE.md Section 7 lists.
    Every value mirrors the control-plane
    ``ServerState`` enum (CONTROL_PLANE.md Section 6), ``UNKNOWN`` included as of
    issue #2474. DATABASE.md Section 7 lists every producer of ``UNKNOWN``. It
    stands for an instance whose fate nobody can currently confirm (a failed-stop
    orphan under an unreachable daemon, for one) — writing ``STOPPED`` or
    ``RUNNING`` there would record a guess as fact.
    """

    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    RESTARTING = "restarting"
    CRASHED = "crashed"
    UNKNOWN = "unknown"


class CrashReason(enum.Enum):
    """Why the Worker says a server crashed (DATABASE.md Section 7 CHECK enum).

    Mirrors the control-plane ``CrashReason`` (CONTROL_PLANE.md Section 6): the
    ``FORGE_INSTALL_*`` values are crashes of the supervised Forge or NeoForge
    install, the others crashes of the server process itself (issue #3283). An
    unclassified crash has no reason (``None``), not a value of its own. Stored
    with the observed state as the last crash's reason while the server reads
    ``crashed`` (issue #3281).
    """

    FORGE_INSTALL_FAILED = "forge_install_failed"
    FORGE_INSTALL_OUT_OF_MEMORY = "forge_install_out_of_memory"
    FORGE_INSTALL_JAVA_INCOMPATIBLE = "forge_install_java_incompatible"
    JAVA_INCOMPATIBLE = "java_incompatible"
    OUT_OF_MEMORY = "out_of_memory"


class FinalSnapshotRefusal(enum.Enum):
    """Why the assigned Worker refused a stop's final snapshot (issue #4054).

    The two refusals that keep the Worker assigned (#3697, the owner decision
    on #3701): the control-plane ``BUSY`` and ``UNAVAILABLE``. Stored on a
    stopped row still assigned to that Worker, and cleared with the assignment
    (DATABASE.md Section 7 CHECK enum). A stop the Worker refuses
    ``UNAVAILABLE``, over a container of the server it could not end, stores
    ``UNAVAILABLE`` too: the final snapshot would be refused for the same
    container (issue #4596).
    """

    BUSY = "busy"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class FinalSnapshotFailure:
    """A stop's final snapshot that failed, as its release records it (issue #3977).

    ``reason`` is the status the Worker answered (a ``CommandStatus`` value), or
    one of two the API gives where no Worker answered: ``not_sent`` (the API has
    no data-plane URL or Worker credential to send it with) and ``not_connected``
    (the Worker was gone when the server was released). It is an open set, as the
    control plane's statuses are. ``worker_id`` is the Worker whose working set
    was not captured.

    One reason is recorded on a row still held instead:
    ``FINAL_SNAPSHOT_SESSION_ENDED``, once several final snapshots in a row of
    that hold met the end of ``worker_id``'s session (issue #4007). Every release
    replaces or clears it.
    """

    reason: str
    worker_id: WorkerId


class WorkingSetConditionReason(enum.Enum):
    """Why a snapshot of the server was refused for its working set (issue #900).

    ``INCOMPLETE`` is the data plane's ``422`` (STORAGE.md Section 4.5): the
    staged working set dropped some, not all, region files of a dimension that
    still exists, so Minecraft would regenerate the lost chunks as new terrain.
    ``CORRUPT`` is a region check that found corrupt region files: the Worker's
    before it packs, or the data plane's ``422`` (STORAGE.md Section 8).
    """

    INCOMPLETE = "working_set_incomplete"
    CORRUPT = "working_set_corrupt"


@dataclass(frozen=True)
class MissingRegionDirectory:
    """The lost region files of one region directory, as a refusal named them."""

    directory: str
    missing: tuple[str, ...]


@dataclass(frozen=True)
class WorkingSetCondition:
    """The snapshot of the server last refused for its working set (#900).

    For ``INCOMPLETE``, what the ``422 working_set_incomplete`` answer said:
    ``affected_count`` region directories lost region files, ``directories``
    names the lost files of each, both lists capped by the data plane, and
    ``truncated`` says a cap dropped some. The operator needs the names for the
    recovery in STORAGE.md Section 4.5. A ``CORRUPT`` refusal names no files,
    so all three are ``None``.
    """

    reason: WorkingSetConditionReason
    affected_count: int | None = None
    directories: tuple[MissingRegionDirectory, ...] | None = None
    truncated: bool | None = None

    def to_json(self) -> dict[str, object]:
        """The condition as the server read and the status frames carry it."""

        return {
            "reason": self.reason.value,
            "affected_count": self.affected_count,
            "directories": (
                None
                if self.directories is None
                else [
                    {"directory": entry.directory, "missing": list(entry.missing)}
                    for entry in self.directories
                ]
            ),
            "truncated": self.truncated,
        }


FINAL_SNAPSHOT_SESSION_ENDED = "session_ended"


# The crash reasons the reconciler does not restart (issue #3281): the ones the
# Worker reports at once instead of retrying the install, because the next
# attempt fails the same way (CONTROL_PLANE.md Section 6). The same memory limit
# exhausts the installer again, and the same Java runtime refuses the same
# classes. ``FORGE_INSTALL_FAILED`` is not among them: the Worker retries that
# failure itself (a failed download is the usual cause) and gives the reason to
# every install crash it cannot attribute, so a restart may still succeed. The
# Web UI keeps a copy (``webui/src/pages/serverState.ts``), which
# ``tests/servers/test_entities.py`` pins to this one.
NOT_RESTARTED_CRASH_REASONS = frozenset(
    {
        CrashReason.FORGE_INSTALL_OUT_OF_MEMORY,
        CrashReason.FORGE_INSTALL_JAVA_INCOMPATIBLE,
    }
)


# The bound on a Worker report's free-text ``detail`` (issue #3281), in UTF-8
# bytes, marker included. The last crash's detail is stored with the observed
# state; a Worker's detail is a sentence or an error chain, so 4 KiB keeps all of
# it while the column cannot grow with whatever a Worker sends.
MAX_STATUS_DETAIL_BYTES = 4 * 1024
STATUS_DETAIL_TRUNCATION_MARKER = " … [truncated]"


def bound_status_detail(detail: str) -> str:
    """Return ``detail`` as it is stored and relayed (issue #3281).

    NUL is dropped: a PostgreSQL ``text`` column refuses it, and the write that
    stores the detail also records the observed state. A detail longer than
    :data:`MAX_STATUS_DETAIL_BYTES` is cut on a character boundary and ends with
    :data:`STATUS_DETAIL_TRUNCATION_MARKER`.
    """

    detail = detail.replace("\x00", "")
    encoded = detail.encode()
    if len(encoded) <= MAX_STATUS_DETAIL_BYTES:
        return detail
    budget = MAX_STATUS_DETAIL_BYTES - len(STATUS_DETAIL_TRUNCATION_MARKER.encode())
    # A cut inside a multi-byte character leaves an incomplete tail, which the
    # decode drops.
    return encoded[:budget].decode(errors="ignore") + STATUS_DETAIL_TRUNCATION_MARKER
