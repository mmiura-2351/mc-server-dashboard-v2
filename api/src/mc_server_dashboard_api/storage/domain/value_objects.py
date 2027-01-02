"""Value objects for the storage context: scope ids, content keys, and rel paths.

Pure, immutable, standard-library only. ``CommunityId`` / ``ServerId`` are
*foreign* references held by id value only — the storage domain never imports the
community or servers domains (STORAGE.md Section 1.1: Storage returns opaque
keys/handles and never queries another context). ``JarKey`` is the content
address of an immutable JAR; ``BackupKey``, ``SnapshotId`` and ``VersionId`` are
opaque blob handles.

``RelPath`` carries the *string-level* half of the traversal defence (STORAGE.md
Section 6): it rejects absolute paths and ``..`` components at construction, with
no filesystem access. The filesystem-level half — canonicalize and verify the
result stays inside the server root, refusing symlink escapes — is the adapter's
job (it needs real I/O), so it lives in :mod:`...adapters.fs`.
"""

from __future__ import annotations

import json
import posixpath
import re
import uuid
from dataclasses import dataclass
from pathlib import PurePosixPath

from mc_server_dashboard_api.storage.domain.errors import PathTraversalError


@dataclass(frozen=True)
class CommunityId:
    """A foreign reference to the owning community, by id value only."""

    value: uuid.UUID


@dataclass(frozen=True)
class ServerId:
    """A foreign reference to the scoped server, by id value only."""

    value: uuid.UUID


# A JAR content key is the lowercase hex SHA-256 of the JAR bytes (STORAGE.md
# Section 3.2): exactly 64 hex characters.
_SHA256_HEX = re.compile(r"\A[0-9a-f]{64}\Z")

# ASCII control characters (C0 range 0x00-0x1F plus DEL 0x7F). A path component
# carrying one is never a legitimate filename and is an injection surface anywhere
# a component is reflected into a header (Content-Disposition) or a log line —
# notably CR/LF, which can split a header. Everything else (quotes, non-ASCII
# unicode) stays allowed: unicode filenames are legitimate, and the quote is
# neutralised at the one reflection point (the RFC 6266 Content-Disposition helper).
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _has_bytes(part: str) -> bool:
    """Whether ``part`` encodes to bytes: UTF-8, where a surrogate escape
    (U+DC80-U+DCFF, as a name that is not UTF-8 decodes) stands for its one byte.
    Any other lone surrogate has none."""

    try:
        part.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return False
    return True


@dataclass(frozen=True)
class JarKey:
    """The content address of a stored JAR: its lowercase-hex SHA-256.

    Identical bytes always yield the same key, so an identical JAR is stored once
    and reused across servers and Communities (STORAGE.md Section 3.2, FR-VER-3).
    """

    sha256: str

    def __post_init__(self) -> None:
        if not _SHA256_HEX.match(self.sha256):
            raise ValueError(
                f"JarKey must be a 64-char lowercase hex digest: {self.sha256!r}"
            )


@dataclass(frozen=True)
class BackupKey:
    """An opaque handle to a retained backup archive (STORAGE.md Section 3.3)."""

    value: str


@dataclass(frozen=True)
class GenerationStamp:
    """The server's generation marker as one read (STORAGE.md Section 2).

    ``generation`` and ``publisher`` are lines 1 and 2. ``base`` (line 3) is the
    base generation the publisher declared, written only by a snapshot commit
    that declared one; every other write of the marker drops it. ``snapshot``
    (line 4) is the snapshot a snapshot commit that names its publisher writes
    the marker for, before it flips ``current`` to it; every other write drops
    it.

    ``flipped`` is not in the marker. :meth:`Storage.settled_stamp` sets it when
    ``current`` names ``snapshot``: the commit that wrote the marker published the
    world ``current`` holds. A commit whose flip failed leaves the marker naming
    its Worker while ``current`` still holds the world from before.
    """

    generation: int
    publisher: str | None = None
    base: int | None = None
    snapshot: str | None = None
    flipped: bool = False


@dataclass(frozen=True)
class SnapshotId:
    """An opaque id naming one published working-set snapshot (STORAGE.md Section 2).

    A fresh, never-before-published name is minted per publish so the staged copy
    moves into ``snapshots/<id>/`` without ever overwriting an authoritative one
    (Section 4.2).
    """

    value: str

    @classmethod
    def new(cls) -> SnapshotId:
        return cls(uuid.uuid4().hex)


# Version ids are minted by _new_version_id (digits + hex), so only
# alphanumerics, hyphens and underscores are legitimate.  Rejecting everything
# else blocks path-traversal payloads (e.g. ``../../../etc/passwd``) before the
# value reaches a filesystem or object-store path join.
_VERSION_ID_RE = re.compile(r"\A[a-zA-Z0-9_-]+\Z")

# The exact format minted by _new_version_id:
# ``f"{time.time_ns():020d}-{uuid4().hex[:8]}"`` — always 29 chars, 20
# digits + hyphen + 8 hex chars.  Used by adapters to distinguish genuine
# ring members from child-directory entries that share the same object-store
# prefix.
_RING_MEMBER_RE = re.compile(r"\A\d{20}-[0-9a-f]{8}\Z")


# The Worker's generation marker (worker scratchformat.GenerationMarkerFile). The
# Worker treats every working-set ROOT entry carrying this prefix as its own: a
# snapshot leaves it out and a hydrate does not unpack it.
_GENERATION_MARKER_PREFIX = ".mcsd_generation"


def is_reserved_root_member(name: str) -> bool:
    """True if archive member ``name`` lands at, or under, a reserved root entry.

    The working-set root name carrying the Worker's generation-marker prefix.
    A same-named entry deeper in the tree is world data.

    The decision is on where the member LANDS, normalised the way the restore
    extraction (``tarfile.data_filter``) resolves it: leading slashes stripped and
    in-tree ``..`` collapsed, so ``/.mcsd_generation/x`` and
    ``world/../.mcsd_generation/x`` are reserved too. Call it only on a name the
    caller's traversal check has accepted: a name escaping the root normalises
    to a leading ``..``, which this does not call reserved.
    """

    parts = PurePosixPath(posixpath.normpath(name.lstrip("/") or ".")).parts
    return bool(parts) and parts[0].startswith(_GENERATION_MARKER_PREFIX)


def is_version_ring_member(name: str) -> bool:
    """True if ``name`` matches the version-id format minted by ``_new_version_id``."""

    return _RING_MEMBER_RE.match(name) is not None


@dataclass(frozen=True)
class VersionId:
    """An opaque id naming one retained prior content of a file.

    See STORAGE.md Section 5.
    """

    value: str

    def __post_init__(self) -> None:
        if not _VERSION_ID_RE.match(self.value):
            raise ValueError(f"invalid version id: {self.value!r}")


# The suffix of a version's origin sidecar, ``<version-id>.meta``, beside the
# version in its ring (STORAGE.md Section 5). Not a ring member by the id format.
VERSION_ORIGIN_SUFFIX = ".meta"


@dataclass(frozen=True)
class VersionOrigin:
    """Who changed a file away from a retained version, and how.

    ``actor_id`` is the acting user, ``None`` when no user acted. ``operation``
    is the audit operation code of the change (``file:write`` and the like).
    """

    actor_id: uuid.UUID | None
    operation: str


@dataclass(frozen=True)
class FileVersion:
    """One retained version as listed: its id, its size in bytes, and the
    origin recorded at its capture, ``None`` when none was (STORAGE.md
    Section 5)."""

    version_id: VersionId
    size: int
    origin: VersionOrigin | None


def encode_version_origin(origin: VersionOrigin) -> bytes:
    """The body of a version's origin sidecar."""

    actor = None if origin.actor_id is None else str(origin.actor_id)
    return json.dumps({"actor_id": actor, "operation": origin.operation}).encode()


def decode_version_origin(raw: bytes) -> VersionOrigin | None:
    """Read a sidecar body; one that does not parse is no origin."""

    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):  # RecursionError: nested too deep
        return None
    if not isinstance(body, dict):
        return None
    actor, operation = body.get("actor_id"), body.get("operation")
    if not isinstance(operation, str) or not (actor is None or isinstance(actor, str)):
        return None
    try:
        actor_id = None if actor is None else uuid.UUID(actor)
    except ValueError:
        return None
    return VersionOrigin(actor_id=actor_id, operation=operation)


@dataclass(frozen=True)
class RelPath:
    """A caller-supplied path, validated as relative-and-contained at the string level.

    Construction enforces the string-level traversal rules (STORAGE.md Section 6):
    the path must not be absolute, must not contain a ``..`` component, and no
    component may carry an ASCII control character (C0 0x00-0x1F or DEL 0x7F) —
    the latter is a header/log injection surface (CRLF can split a header). Nor
    may a component carry a lone surrogate other than a surrogate escape: it has
    no bytes, so no backend can hold the name (fs cannot encode it, nor can
    botocore a key). A surrogate escape stands for the byte of a name
    that is not UTF-8, which fs holds, so it stays allowed.
    Quotes and non-ASCII unicode stay allowed (legitimate filenames; the quote is
    handled at the Content-Disposition reflection point). ``.`` components and
    redundant separators are normalised away. ``.`` (or the empty string) denotes
    the server root itself — legal for :meth:`list_dir` (browse the working-set
    root), so :attr:`parts` may be empty. The stored parts are the clean POSIX
    components the adapter joins under the server root; the adapter then performs
    the filesystem-level containment + symlink-escape check.
    """

    parts: tuple[str, ...]

    def __init__(self, raw: str) -> None:
        pure = PurePosixPath(raw)
        if pure.is_absolute():
            raise PathTraversalError(
                f"rel_path must be relative, got absolute: {raw!r}"
            )
        parts: list[str] = []
        for part in pure.parts:
            if part == "..":
                raise PathTraversalError(f"rel_path must not contain '..': {raw!r}")
            if part in ("", "."):
                continue
            if _CONTROL_CHARS.search(part):
                raise PathTraversalError(
                    f"rel_path component has a control character: {raw!r}"
                )
            if not _has_bytes(part):
                raise PathTraversalError(
                    f"rel_path component has a character with no bytes: {raw!r}"
                )
            parts.append(part)
        object.__setattr__(self, "parts", tuple(parts))

    @property
    def value(self) -> str:
        """The normalised POSIX path (``world/level.dat``; ``.`` for the root)."""

        return "/".join(self.parts) if self.parts else "."
