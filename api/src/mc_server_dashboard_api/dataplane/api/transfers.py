"""Worker-authenticated data-plane HTTP endpoints (issue #106).

The control plane triggers a transfer; the bulk bytes ride here. Two endpoints,
both scoped by ``(community_id, server_id)`` and both authenticated by the shared
Worker credential (Bearer, constant-time compare) — the same credential the
control-plane gRPC stream uses (CONTROL_PLANE.md Section 4.1, NFR-SEC-1). They are
never community-authenticated: a Worker is platform infrastructure, not a member.

- ``GET .../working-set`` streams the authoritative working set as a tar
  (hydrate). The resolved server JAR is injected as a ``server.jar`` tar member
  when the server has one recorded and it is present in the pool (issue #118);
  otherwise the working set is sent alone. A server with neither a published
  snapshot nor a resolved JAR is **204 No Content** (the Worker treats it as an
  empty working set and starts fresh), distinct from a never-existing scope; a
  resolved JAR with no snapshot is a ``200`` tar carrying just ``server.jar``.
- ``POST .../snapshot`` streams the Worker's tar into staging and atomically
  publishes it (snapshot). The "proven complete" gate (STORAGE.md Section 4.1):
  the request MUST carry a ``Content-Length`` and the streamed byte count MUST
  match it, or the staged transfer is aborted and never published — Storage's
  staging guarantees a partial upload is never made authoritative (FR-DATA-6). A
  size cap rejects an implausibly large body before it can fill the disk.

The archive format is the plain, uncompressed stdlib tar stream Storage already
produces/consumes (STORAGE.md Section 7.1 wire-format note); this surface carries
it verbatim.
"""

from __future__ import annotations

import asyncio
import hmac
import io
import logging
import tarfile
import uuid
from collections.abc import AsyncIterator, Awaitable
from typing import Annotated, TypeVar

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Request,
    Response,
    status,
)
from fastapi.responses import StreamingResponse
from starlette.requests import ClientDisconnect
from starlette.types import Message, Receive, Scope, Send

from mc_server_dashboard_api.dataplane.api.condition_order import (
    ConditionWriteOrder,
    ConditionWrites,
)
from mc_server_dashboard_api.dataplane.api.uploads import SnapshotUploads
from mc_server_dashboard_api.dependencies import (
    AssignedWorkerLookup,
    ResolvedJarLookup,
    WorkingSetConditionWriter,
    get_assigned_worker_lookup,
    get_condition_write_order,
    get_resolved_jar_lookup,
    get_snapshot_uploads,
    get_storage,
    get_transfer_semaphore,
    get_worker_credential,
    get_working_set_condition_writer,
)
from mc_server_dashboard_api.fleet.domain.errors import InvalidWorkerIdError
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId
from mc_server_dashboard_api.http_binary import binary_openapi_response
from mc_server_dashboard_api.http_body_limit import (
    RequestBodyLimitRoute,
    request_body_limit,
)
from mc_server_dashboard_api.http_problem import (
    ProblemException,
    problem,
    validation_problem,
)
from mc_server_dashboard_api.http_streaming import (
    ClosingStreamingResponse,
    mark_body_failed,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    MissingRegionDirectory,
    WorkingSetCondition,
    WorkingSetConditionReason,
)
from mc_server_dashboard_api.storage.adapters.object_key import escape_key_name
from mc_server_dashboard_api.storage.domain.errors import (
    IncompleteTransferError,
    IntegrityCheckError,
    MissingRegionsError,
    NotFoundError,
    PathTraversalError,
    PrunedStoreError,
    PublisherFencedError,
    StaleGenerationError,
    StorageUnavailableError,
)
from mc_server_dashboard_api.storage.domain.port import PublisherFence, Storage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId,
    JarKey,
    ServerId,
)

# The conventional relpath the resolved server JAR is injected at in the hydrate
# tar; the StartServer command launches the Worker against this path
# (servers/application/lifecycle.py ``_DEFAULT_JAR_RELPATH``).
_JAR_RELPATH = "server.jar"
_TAR_BLOCK = 512

# The response header carrying the authoritative working-set generation on both
# data-plane transfers (issue #763): the generation served on a hydrate, and the
# new generation published on a snapshot. The Worker records it as the generation
# its local scratch is at. Mirrors the constant the Worker reads (datatransfer.go).
_GENERATION_HEADER = "X-Working-Set-Generation"

# The REQUEST header a publishing Worker stamps with the store generation its
# working set was hydrated from (issue #847). The publish-time generation guard
# (defense-in-depth) refuses a publish whose base generation no longer matches the
# store's current generation: the set this Worker holds was hydrated from a now-
# superseded store state, so committing it would clobber a newer authoritative copy
# with stale progression. Absent (a Worker that never hydrated, or an older Worker
# not sending it) means "no claim to check": only that refusal is skipped. Mirrors
# the constant the Worker sends (datatransfer.go).
_BASE_GENERATION_HEADER = "X-Working-Set-Base-Generation"

# The REQUEST header carrying the Worker's own id. On a publish (issue #847 bug 3)
# it is recorded alongside the generation at commit so the guard can tell a
# same-Worker re-publish (lost-response self-heal) from a different-Worker
# stale-scratch publish (A->B->A). A publish without it skips that check and the
# commit-time assignment fence, but is still refused before the upload while the
# server's assigned Worker is awaiting a hydrate. On a hydrate
# (issue #4005) it is required, and the working set is served only to the Worker
# the server is assigned to. Mirrors the constant the Worker sends
# (datatransfer.go).
_WORKER_ID_HEADER = "X-Worker-Id"

router = APIRouter(prefix="/data-plane", route_class=RequestBodyLimitRoute)

_logger = logging.getLogger(__name__)

_T = TypeVar("_T")

# Cap the per-directory missing-region list surfaced in the 422 extensions and log
# line so a pathologically corrupt working set (every region of many dimensions
# dropped) cannot produce an unbounded problem body / log line. The operator only
# needs enough names to drive the documented recovery (delete the lost names from
# ``current/`` via the file API, then re-publish, STORAGE.md); the truncation flag
# tells them the list is partial so they don't trust it as exhaustive.
_MISSING_REGION_DIR_CAP = 20
_MISSING_REGION_NAME_CAP = 50

# Reject an implausibly large snapshot body before it can exhaust the disk. A
# generous M1 ceiling (a Minecraft working set is well under this); a real-world
# limit can be made configurable when a deployment needs it.
_MAX_SNAPSHOT_BYTES = 50 * 1024 * 1024 * 1024  # 50 GiB

# What reading a snapshot body raises when its own bytes are not a publishable
# plain tar (issues #3365, #3779, #3786): a ``TarError`` (not a plain tar, a bad
# header, headers past the storage walks' limits or a chain of extended headers
# too long to read (issue #3931), a member the fs extraction refuses), or the
# ``PathTraversalError`` the object backend's member listing raises for an
# escaping, non-canonical or too deep member name (issue #4607), or for a path
# named both as a file and as a directory (issue #4615), its only source inside
# the handler.
# Both backends read the body as a plain tar, never through a decompressor, so
# no decompressor error can reach here. A plain ``OSError`` is deliberately not
# here: the read shares this handler with the staging's disk and object-store
# I/O, whose faults say nothing about the body.
_UNREADABLE_SNAPSHOT_ERRORS: tuple[type[Exception], ...] = (
    tarfile.TarError,
    PathTraversalError,
)

# Per-chunk idle timeout for the snapshot upload stream (issue #1699). If no new
# chunk arrives within this many seconds, the upload is treated as a silently
# partitioned worker and the staging is aborted. Individual chunks should arrive
# well within 120 s even on slow links; the timeout only fires when the TCP
# connection is half-open and no data flows at all (the kernel's TCP keepalive
# would eventually clean it up, but that can take hours).
_CHUNK_IDLE_TIMEOUT: float = 120

# Per-chunk send timeout for the hydrate download stream (issue #1822). If the
# ASGI send (pushing a body chunk to the worker) blocks longer than this, the
# worker is assumed partitioned (TCP buffer full, no reads). The stream is
# aborted and the reader lease released so old-snapshot reclaim is not starved.
_CHUNK_SEND_TIMEOUT: float = 120

_BEARER_PREFIX = "Bearer "


def _bounded_missing_regions(
    exc: MissingRegionsError,
) -> tuple[tuple[MissingRegionDirectory, ...], bool]:
    """Build a BOUNDED per-directory list of lost region names for the 422/log.

    Returns ``(directories, truncated)`` where ``directories`` is at most
    ``_MISSING_REGION_DIR_CAP`` entries, each a directory's posix path and its
    lost names, the name list capped at ``_MISSING_REGION_NAME_CAP``.
    ``truncated`` is True when either cap dropped findings, so the caller can
    flag the list as partial. The report's findings are already sorted by
    directory (region.compare_region_name_sets), giving a stable, deterministic
    prefix.

    A name is bytes, and JSON text must be UTF-8, so each path and name is
    escaped as the Files tab lists it (``escape_key_name``, issue #4586): a
    byte that is not UTF-8 as DEL and two hex digits, a DEL as DEL ``7f``.
    """

    truncated = False
    findings = exc.report.partial_loss
    if len(findings) > _MISSING_REGION_DIR_CAP:
        truncated = True
    directories: list[MissingRegionDirectory] = []
    for finding in findings[:_MISSING_REGION_DIR_CAP]:
        names = tuple(finding.lost)
        if len(names) > _MISSING_REGION_NAME_CAP:
            truncated = True
            names = names[:_MISSING_REGION_NAME_CAP]
        directories.append(
            MissingRegionDirectory(
                directory=escape_key_name(finding.directory.as_posix()),
                missing=tuple(escape_key_name(name) for name in names),
            )
        )
    return tuple(directories), truncated


async def _write_working_set_condition(
    writes: ConditionWrites,
    write: WorkingSetConditionWriter,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    condition: WorkingSetCondition | None,
    *,
    generation: int,
) -> None:
    """Record what the publish's refusal said for the server's page, or clear it
    once a publish committed (issue #900).

    ``generation`` is the store generation the publish was judged at: the one its
    commit made, or the base it was refused against. Of two publishes of the
    server that overlap, the row keeps the later one's condition: the earlier
    one's write is not made once the later one's was (issue #4639,
    ``condition_order.py``).

    A write that fails is logged and changes nothing of the publish's answer: a
    committed publish answered 500 would have the Worker report a failure for a
    world the store holds. The server's page then shows the condition the row
    still holds until a later publish writes it.
    """

    async def _write() -> None:
        try:
            await write(community_id, server_id, condition)
        except Exception:
            _logger.warning(
                "could not %s the working-set condition of server %s",
                "clear" if condition is None else "record",
                server_id,
                exc_info=True,
            )

    await writes.write(generation, refused=condition is not None, write=_write)


async def require_worker_credential(
    expected: Annotated[str | None, Depends(get_worker_credential)],
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    """Authenticate a data-plane request by the shared Worker credential.

    Mirrors the control-plane auth model (CONTROL_PLANE.md Section 4.1): a
    ``Authorization: Bearer <credential>`` header compared constant-time against
    ``control.worker_credential``, injected via ``Depends(get_worker_credential)``
    so a test can substitute it through ``dependency_overrides`` (issue #1753). A
    missing/wrong credential is a uniform 401. The credential is required to mount
    the data plane, enforced at app startup (the app factory fails fast); it is
    non-None here. The compare is over the UTF-8 bytes, as ``has_body_credential``
    compares (issue #3690): ``compare_digest`` refuses a non-ASCII ``str``, and a
    header value is one whenever it carries a non-ASCII byte.
    """

    presented = _bearer(authorization)
    if (
        expected is None
        or presented is None
        or not _credential_matches(presented, expected)
    ):
        raise problem(
            status.HTTP_401_UNAUTHORIZED,
            "worker_credential_rejected",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _credential_matches(presented: str, expected: str) -> bool:
    # A value with no UTF-8 encoding (a lone surrogate, as an undecodable
    # environment byte becomes) matches nothing: the request fails closed with
    # the uniform 401 rather than a 500.
    try:
        return hmac.compare_digest(presented.encode(), expected.encode())
    except UnicodeEncodeError:
        return False


def _bearer(authorization: str | None) -> str | None:
    if authorization is None or not authorization.startswith(_BEARER_PREFIX):
        return None
    return authorization[len(_BEARER_PREFIX) :]


# Declare ``Cache-Control: no-store`` on the data-plane transfers (issue #2593),
# as the browser-facing downloads do (issue #2491). #2519 originally declined the
# header, resting on two legs: (1) every request carries the Bearer credential
# (``require_worker_credential`` above; the Worker sets it, datatransfer.go), so
# RFC 9111 Section 3.5 bars a *conforming* shared cache from reusing it; and (2)
# the shipped compose topology pins the Worker-facing base URL to the internal
# address (issue #1549), so no intermediary is present. Leg (2) weakened once
# #2591 documented a cross-host topology in which an operator may terminate TLS in
# front of the data plane — deliberately inviting an intermediary. Section 3.5
# does not bind an operator-configured or non-conforming cache, and the hydrate
# bodies are mutable per-server working sets whose generation advances: a cache
# serving generation N after N+1 published would roll a world back (a correctness
# failure, worse than #2491's privacy leak). ``no-store`` is cheap and removes the
# reliance on leg (2). Both header dicts below (the generation-0 branch and the
# streaming branch) carry it, feeding all four transfer responses.
@router.get(
    "/communities/{community_id}/servers/{server_id}/working-set",
    dependencies=[Depends(require_worker_credential)],
    response_class=StreamingResponse,
    # Not a problem+json body, so the 204 is declared here (issue #2883).
    responses={
        status.HTTP_200_OK: binary_openapi_response("application/x-tar"),
        status.HTTP_204_NO_CONTENT: {
            "description": "No published working set and no resolved JAR"
        },
    },
)
async def hydrate_working_set(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    storage: Annotated[Storage, Depends(get_storage)],
    resolved_jar: Annotated[ResolvedJarLookup, Depends(get_resolved_jar_lookup)],
    assigned_worker: Annotated[
        AssignedWorkerLookup, Depends(get_assigned_worker_lookup)
    ],
    transfer_semaphore: Annotated[asyncio.Semaphore, Depends(get_transfer_semaphore)],
    worker_header: Annotated[str, Header(alias=_WORKER_ID_HEADER)],
) -> StreamingResponse:
    """Stream the authoritative working set + resolved JAR as a tar (hydrate).

    Closes the M1 JAR slot (STORAGE.md Section 8, ARCHITECTURE.md Section 7.3): when
    the server has a resolved JAR recorded (start ensured it into the pool), it is
    injected into the hydrate tar at the conventional ``server.jar`` relpath so the
    Worker launches against it without ever fetching JARs itself (FR-VER-3). The
    JAR is serialised as one EOF-less tar member and prepended before the working
    set, which keeps its own trailing end-of-archive marker, so the concatenation
    is a single valid archive.

    The 204 posture is preserved only when there is *nothing* to send — no
    published snapshot and no resolved JAR. With a resolved JAR but no snapshot
    (e.g. a never-started-then-started fresh server), the body is a tar carrying
    just ``server.jar`` so the Worker can still launch.

    The working set is served only to the Worker the server is assigned to
    (issue #4005), named by the required ``X-Worker-Id`` header: absent or not a
    UUID is 422, and another Worker, or a server with no assignment, is 409
    ``worker_not_assigned``. A start sends its hydrate to the Worker it placed the
    server on. ``awaiting_hydrate`` is not checked: the hydrate is what clears it.
    The check runs before the transfer slot is taken, so a refused GET holds no
    slot and no lease.
    """

    worker = _canonical_publisher(worker_header)
    assigned = await assigned_worker(community_id, server_id)
    if assigned is None or assigned.worker_id != worker:
        _logger.warning(
            "hydrate refused: worker %s is not the assigned worker of server %s "
            "(assigned %s)",
            worker,
            server_id,
            None if assigned is None else assigned.worker_id,
        )
        raise problem(status.HTTP_409_CONFLICT, "worker_not_assigned")

    await transfer_semaphore.acquire()
    try:
        scope = (CommunityId(community_id), ServerId(server_id))
        jar_member = await _outage_as_503(
            _jar_member(storage, resolved_jar, community_id, server_id),
            "hydrate",
            server_id,
        )

        # When a resolved JAR is being injected, exclude the working set's embedded
        # copy so the stale jar cannot overwrite the freshly injected one (the Worker
        # unpacks last-wins). Issue #1942.
        exclude = frozenset({_JAR_RELPATH}) if jar_member is not None else frozenset()
        stream = storage.open_hydrate_source(*scope, exclude=exclude)
        # The hydrate stream resolves + leases the snapshot on its FIRST iteration,
        # so a NotFoundError (no published snapshot) only surfaces once we pull a
        # chunk. Peek the first chunk here, before sending response headers, so an
        # unpublished server becomes a clean 204 rather than a stream that aborts
        # mid-body with headers already committed.
        #
        # The generation is read atomically with the snapshot lease inside the stream
        # (issue #1954): after priming, ``stream.generation`` carries the marker value
        # that corresponds to the leased snapshot. On the 204/JAR-only path (no
        # published snapshot) the stream never leased, so fall back to
        # ``current_generation`` (which returns 0 for an unpublished server).
        try:
            primed = await _outage_as_503(_prime(stream), "hydrate", server_id)
        except NotFoundError:
            # NotFoundError from the lazy lease proves the pointer is absent (no
            # published snapshot) — the generation is definitionally 0. Stamping a
            # literal avoids re-reading current_generation, which would reintroduce
            # the mislabel race if a publish lands between the NotFoundError and the
            # read (issue #1954).
            headers = {_GENERATION_HEADER: "0", "Cache-Control": "no-store"}
            if jar_member is None:
                transfer_semaphore.release()
                return StreamingResponse(
                    _empty(),
                    status_code=status.HTTP_204_NO_CONTENT,
                    media_type="application/x-tar",
                    headers=headers,
                )
            # No published working set, but a JAR is resolved: send a tar with only the
            # JAR member so the Worker can still launch.
            return StreamingResponse(
                _releasing(transfer_semaphore, _single_member_tar(jar_member)),
                media_type="application/x-tar",
                headers=headers,
            )
        # The generation was stamped atomically with the lease on first iteration.
        headers = {
            _GENERATION_HEADER: str(stream.generation),
            "Cache-Control": "no-store",
        }
        if jar_member is None:
            return _DeadlineStreamingResponse(
                _releasing(transfer_semaphore, primed),
                server_id=server_id,
                media_type="application/x-tar",
                headers=headers,
            )
        return _DeadlineStreamingResponse(
            _releasing(transfer_semaphore, _with_jar_member(primed, jar_member)),
            server_id=server_id,
            media_type="application/x-tar",
            headers=headers,
        )
    except BaseException:
        transfer_semaphore.release()
        raise


async def _releasing(
    semaphore: asyncio.Semaphore, inner: AsyncIterator[bytes]
) -> AsyncIterator[bytes]:
    """Wrap *inner* so the semaphore is released when iteration ends (#1696)."""
    try:
        async for chunk in inner:
            yield chunk
    finally:
        semaphore.release()
        aclose = getattr(inner, "aclose", None)
        if aclose is not None:
            await aclose()


async def _jar_member(
    storage: Storage,
    resolved_jar: ResolvedJarLookup,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
) -> bytes | None:
    """Build the ``server.jar`` tar member bytes (header + content, no EOF).

    Returns ``None`` when the server has no resolved JAR recorded, or the recorded
    JAR is no longer in the pool (then the working set is sent alone, the prior
    posture). The JAR is read fully here: an M1 server JAR is tens of MB, within
    memory, which keeps the splice simple; the working set itself still streams.
    """

    sha256 = await resolved_jar(community_id, server_id)
    if sha256 is None:
        return None
    key = JarKey(sha256)
    if not await storage.has_jar(key):
        return None
    data = b"".join([chunk async for chunk in storage.open_jar(key)])
    return _tar_member_bytes(_JAR_RELPATH, data)


def _canonical_publisher(raw: str | None) -> str | None:
    """The ``X-Worker-Id`` in its canonical form (issue #3542).

    Parsed exactly as registration parses the Worker's id, so every spelling a
    Worker can register under compares equal to the assigned worker id (read back
    from a uuid column). A value registration would refuse is a 422 in the shape
    of the framework's own header validation.
    """

    if raw is None:
        return None
    try:
        return WorkerId.parse(raw).value
    except InvalidWorkerIdError:
        raise validation_problem(
            [
                {
                    "loc": ["header", _WORKER_ID_HEADER],
                    "msg": "worker id must be a UUID",
                    "type": "uuid_parsing",
                }
            ]
        ) from None


def _storage_unavailable(
    transfer: str, server_id: uuid.UUID, exc: StorageUnavailableError
) -> ProblemException:
    """Log a store outage under a *transfer* and build its 503 (#4443, #4675).

    The transient 503 the restore route answers: the store failed, not the body,
    and a 500 would log it as an unhandled error.
    """

    _logger.warning(
        "%s failed: storage unavailable for server %s (%s)",
        transfer,
        server_id,
        exc,
    )
    return problem(status.HTTP_503_SERVICE_UNAVAILABLE, "storage_unavailable")


async def _outage_as_503(
    call: Awaitable[_T], transfer: str, server_id: uuid.UUID
) -> _T:
    """Await a store call a *transfer* makes before it holds anything to undo.

    Used before a snapshot's upload (#4443), where nothing is staged yet, and
    before a hydrate's headers (#4675), where nothing is sent yet.
    """

    try:
        return await call
    except StorageUnavailableError as exc:
        raise _storage_unavailable(transfer, server_id, exc) from None


@router.post(
    "/communities/{community_id}/servers/{server_id}/snapshot",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_worker_credential)],
)
@request_body_limit(_MAX_SNAPSHOT_BYTES, reason="snapshot_too_large")
async def publish_snapshot(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    request: Request,
    response: Response,
    storage: Annotated[Storage, Depends(get_storage)],
    assigned_worker: Annotated[
        AssignedWorkerLookup, Depends(get_assigned_worker_lookup)
    ],
    transfer_semaphore: Annotated[asyncio.Semaphore, Depends(get_transfer_semaphore)],
    uploads: Annotated[SnapshotUploads, Depends(get_snapshot_uploads)],
    working_set_condition: Annotated[
        WorkingSetConditionWriter, Depends(get_working_set_condition_writer)
    ],
    condition_order: Annotated[ConditionWriteOrder, Depends(get_condition_write_order)],
    content_length: Annotated[int | None, Header()] = None,
    base_generation: Annotated[
        int | None, Header(alias=_BASE_GENERATION_HEADER)
    ] = None,
    publisher_header: Annotated[str | None, Header(alias=_WORKER_ID_HEADER)] = None,
) -> None:
    """Stage and atomically publish the Worker's working set (snapshot, FR-DATA-4).

    The "proven complete" gate: a missing Content-Length is 411, an oversized one
    is 413, a streamed-byte count that does not match Content-Length is 400 (as is
    a Worker that disconnects mid-upload), a body that does not read as a plain,
    uncompressed tar is 422 ``invalid_archive``, and a body that stages zero files
    (an empty working set) is 400 ``empty_snapshot`` — in every reject path the
    staged transfer is aborted, so ``current/`` keeps the prior authoritative copy
    (FR-DATA-6, STORAGE.md Section 4.1).

    The cap and the declared length are both enforced *during* streaming, not only
    against the header: an under-declaring client (small Content-Length, longer
    body) or one that over-runs the cap is aborted as soon as the counted bytes
    cross the boundary, so a misdeclared length cannot spool the whole body to disk
    before the mismatch is caught.

    A publish-time generation guard (issue #847) refuses, BEFORE staging, a publish
    whose declared base generation (the store generation this Worker hydrated from)
    is OLDER than the store's current generation AND whose current was published by a
    DIFFERENT Worker: the set it holds was hydrated from a now-superseded state that
    another Worker has already advanced past, so committing it would clobber that
    newer authoritative copy with stale progression (the A->B->A stale-scratch case).

    Publisher identity is what keeps the guard from wedging a lost publish-response
    (issue #847 bug 3): a Worker that published generation N+1 but lost the HTTP
    response keeps its local marker at base N, so its next publish declares base
    N < current N+1 — but it is the SAME Worker that produced current, so the guard
    ALLOWS it and the publish self-heals (advancing the store again) instead of
    refusing forever. An absent base-generation header (never hydrated / older
    Worker), a base at or ahead of current, or an unknown current-publisher (an older
    publish that recorded no id) all skip the refusal — the guard stays permissive,
    and #847's primary fix (the API holds the assignment across the final snapshot)
    already prevents the genuine stale cross-worker publish from arising. The guard is
    defense-in-depth on the data plane, where the only prior protection was the
    Worker-side per-stream ctx cancel.

    The pre-stream guard runs ONCE, before the (multi-minute) upload stream, so an
    at-rest edit (issue #889) or a backup restore (issue #873) can land AFTER it
    passes and the commit would silently clobber that just-bumped ``current`` (issue
    #899). To close the upload window, the base the guard validated against — the
    store's ``current`` at guard time — is threaded into ``commit_snapshot`` as
    ``expected_base``; the commit re-reads the generation under the same per-server
    serialization the bump uses and refuses (409 ``stale_generation``, the same
    contract as the pre-stream refusal) when it advanced past that base. The staging
    is discarded and the newer ``current`` is kept, so the Worker re-bases on its next
    start — the same convergence as the pre-stream refusal. One re-check outcome is
    NOT an advance: a concurrent delete's retention prune (issue #777) can run under
    the same per-server lock during the upload window, advancing the generation and
    removing the live snapshot, so the re-check finds the generation moved and no
    working set left. That case is refused with a DISTINCT 409 ``deleted_during_upload``
    (issue #921) so the outcome names the concurrent delete rather than the misleading
    "generation advanced"; the staging is discarded and the delete wins.

    An assignment-aware fence (issue #1703) adds a second input: the server's
    currently-assigned worker id. The pre-stream guard ALLOWS a stale-base publish
    from a different publisher when that publisher IS the assigned worker. Its
    original case, an old worker's late final snapshot advancing the store behind a
    re-placed one, is closed by the fences below (issue #3544) and by the start's
    settled read of the generation (issue #3552). The live case is adoption (issue
    #3865): a start writes ``eula.txt`` or owed group files, stamping an
    ``api-edit`` ``current``, then adopts the instance its placed worker already
    runs instead of hydrating it, and that instance's base lags the sentinel. A
    restore or an at-rest edit reaches the allowance only through that same
    adoption: the doors refuse a server still assigned to a worker
    (``Server.is_quiescent``, issue #3998), so none lands under a stop's final
    snapshot, but one made after the release is still published over when a start
    then adopts a live instance from before it, which a start whose own hydrate
    is refused records as a ``server:adopt_instance`` audit row (issue #4004). A
    commit-time fence re-reads the assignment AFTER the
    upload stream and refuses when the publisher is NOT the currently-assigned worker
    (409 ``publisher_not_assigned``): this prevents a late commit from a re-placed
    worker from wedging the new session. The commit runs the same fence again under
    the per-server publish lock, immediately before the publish (issue #3544), so a
    commit that stalls past a release and re-placement is refused there too. The
    fence is permissive when no worker is assigned (``None``): the held-assignment
    final-snapshot window and the post-clear no-replacement case must still land.

    A placement whose Worker is not known to hold the store's working set
    (``awaiting_hydrate``: it has not hydrated the server under this assignment,
    issue #3890, or a re-sent start marked it for a new hydrate that has not cleared
    the mark, issue #4024) accepts no publish from that Worker at all, before the
    upload (409 ``publisher_awaiting_hydrate``): its scratch may be a leftover older
    than the store, whatever base it declares. No base (a scratch whose generation
    marker reads 0), a stale base, one whose ``current`` it published itself and the
    current one are all refused, and so is a publish that does not name its Worker,
    which cannot be told from it. A late final snapshot of that Worker's previous
    assignment that starts uploading after the placement is refused the same way:
    its scratch stays on the Worker, and the store wins. An upload that passed this
    check before the placement was marked still commits, since the commit-time fence
    stays keyed on the Worker id.

    A publish that names its Worker counts as in flight from the moment it
    arrives until it has committed or been refused (issue #3950). A start that
    hydrates that Worker waits for it first, so the hydrate serves what it
    publishes: a Worker's command can end before the commit of its upload does,
    and a Worker hydrated in between would run on the older generation while the
    commit published a world that run does not contain.

    The content-integrity gate uses the single region rule set (issue #927): a
    non-4096-aligned tail is the normal on-disk shape of a 26.x world, not a tear, on
    every snapshot source. The earlier source-keyed strict/live split (issue #923)
    relied on a ``stopped => 4096-padded`` invariant that does not survive a
    sweep-stop timeout, SIGKILL, OOM, or crash — so the strict rule refused the
    stop-leg checkpoint exactly when it is the last chance to capture the world. The
    byte-precise check still catches realistic tears (a referenced chunk overrunning
    EOF, an entry past EOF, a severed prefix).
    """

    publisher = _canonical_publisher(publisher_header)
    if content_length is None:
        raise problem(status.HTTP_411_LENGTH_REQUIRED, "content_length_required")
    if content_length > _MAX_SNAPSHOT_BYTES:
        raise problem(status.HTTP_413_CONTENT_TOO_LARGE, "snapshot_too_large")

    # Counted as in flight before the transfer-slot wait and the first read below
    # (issue #3950), until the commit has published or the upload has given up:
    # a start that hydrates this Worker waits for it, so the hydrate serves what
    # it publishes. See ``uploads.py``. The working-set condition writes of the
    # server's publishes in flight are ordered (issue #4639, ``condition_order.py``).
    async with (
        uploads.track(server_id, publisher),
        transfer_semaphore,
        condition_order.publishing(server_id) as condition_writes,
    ):
        scope = (CommunityId(community_id), ServerId(server_id))
        # Nothing publishes from a Worker not known to hold the store's working
        # set (issues #3890 and #4024), whatever the base header says; see the
        # docstring.
        assigned = await assigned_worker(community_id, server_id)
        if (
            assigned is not None
            and assigned.awaiting_hydrate
            and (publisher is None or publisher == assigned.worker_id)
        ):
            _logger.warning(
                "snapshot publish refused: worker %s is not known to hold the "
                "store's working set of server %s (publisher %s)",
                assigned.worker_id,
                server_id,
                publisher,
            )
            raise problem(status.HTTP_409_CONFLICT, "publisher_awaiting_hydrate")
        # Read the store's ``current`` once here (guard time) and ALWAYS
        # thread it into ``commit_snapshot`` as ``expected_base`` (issue
        # #899/#920): the commit re-checks it AFTER the upload stream, so
        # an at-rest edit (issue #889) or backup restore (issue #873) that
        # advances the store during the (multi-minute) upload window is
        # caught at publish time. This re-check is derived purely
        # server-side, so it applies even to a publish that declares no
        # base generation (older Worker / never hydrated) -- previously
        # that path skipped the re-check and left the clobber window open
        # (#920 review). The port still accepts ``expected_base=None`` for
        # callers genuinely outside this upload guard (e.g. an initial
        # publish / restore performed by storage internals, which read
        # ``current`` under the same lock themselves).
        #
        # The read is ``settled_generation``, taken under the per-server
        # lock (issue #3564). Every mutation of the published working set
        # (a commit's or a restore's bump and flip, an at-rest edit's bump
        # and write, a prune) runs whole under that lock, so this
        # observation can never land inside one: it waits for a mutation in
        # progress and sees it complete. Any mutation that completes after
        # it advances the generation, which the commit's locked re-check
        # refuses. An unlocked read could see a restore's or a commit's bump
        # without its flip, or an edit's bump without its write, and adopt a
        # base that still matches once that mutation finishes.
        current = await _outage_as_503(
            storage.settled_generation(*scope), "snapshot publish", server_id
        )
        expected_base: int | None = current
        if base_generation is not None:
            if base_generation < current:
                # The publisher's working set was hydrated from
                # generation ``base_generation`` but the store has since
                # moved to ``current``. Refuse ONLY when the store's marker
                # names a DIFFERENT Worker as publisher -- that is the A->B->A
                # stale-scratch case where committing would clobber
                # another Worker's newer authoritative copy. When it names
                # the SAME Worker (or an unknown publisher), the publish is
                # allowed (issue #847 bug 3). For the same Worker that is
                # safe while its scratch descends from the world current/
                # holds, which holds unless a hydrate of an older generation
                # replaced the scratch since (issue #3950). The lags that
                # reach it: a lost publish response, whose scratch is the
                # tree it published; its own upload committed after its
                # command ended, which a start's hydrate of this Worker
                # waits for, so the hydrate serves it; and its own commit
                # whose bump landed and whose flip failed (issue #4495),
                # which left current/ at the world its scratch descends
                # from. A restore or an at-rest edit never does: they
                # stamp an API publisher. What stays uncovered is in
                # CONTROL_PLANE.md Section 5. Nothing was staged yet, so a
                # refused ``current/`` is untouched.
                current_publisher = await _outage_as_503(
                    storage.current_publisher(*scope), "snapshot publish", server_id
                )
                if (
                    current_publisher is not None
                    and publisher is not None
                    and current_publisher != publisher
                ):
                    # The publisher differs from the last recorder of current. Before
                    # refusing, check whether the publisher is the CURRENTLY-ASSIGNED
                    # worker (issue #1703): it is the authoritative session, and
                    # refusing it would wedge the server. The case that reaches here
                    # is an instance a start adopted instead of hydrating (#3865),
                    # whose base lags the ``api-edit`` of that start's EULA or group
                    # write. A restore or an at-rest edit reaches here only that way:
                    # one made after the release, then a start that adopts a live
                    # instance from before it, which a start whose own hydrate is
                    # refused audits (issue #4004). Those doors refuse a server
                    # still assigned (issue #3998), so none lands under a stop's
                    # final snapshot.
                    # That holds only once the worker has hydrated the server under
                    # its assignment (issue #3890). The check above refused a
                    # marked assigned worker, but this read is a second one: a
                    # placement that committed since is marked, and still refused.
                    assigned = await assigned_worker(community_id, server_id)
                    if (
                        assigned is None
                        or assigned.worker_id != publisher
                        or assigned.awaiting_hydrate
                    ):
                        _logger.warning(
                            "snapshot publish refused: stale base "
                            "generation for server %s from a worker that "
                            "is not the assigned one or is not known to hold "
                            "its working set (publisher %s held %d, store at "
                            "%d published by %s)",
                            server_id,
                            publisher,
                            base_generation,
                            current,
                            current_publisher,
                        )
                        raise problem(
                            status.HTTP_409_CONFLICT,
                            "stale_generation",
                            extensions={
                                "base_generation": base_generation,
                                "current": current,
                            },
                        )
        # A begin that fails stages nothing: fs leases its staging only once the
        # one mkdir that creates it returned, and the object backend calls no store.
        handle = await _outage_as_503(
            storage.begin_snapshot(*scope), "snapshot publish", server_id
        )
        counter = _ByteCounter(request.stream(), declared=content_length)
        try:
            await storage.write_snapshot(
                handle, counter.stream(), expected_base=expected_base
            )
            if counter.count != content_length:
                # The transfer was truncated (or over-long): refuse to publish. Storage
                # only made staging authoritative on commit, so an abort leaves the
                # prior snapshot intact.
                await storage.abort_snapshot(handle)
                raise problem(status.HTTP_400_BAD_REQUEST, "length_mismatch")
            # Commit-time assignment fence (issue #1703): after the (multi-minute)
            # upload stream completes, re-read the server's assignment. If the
            # publisher is known AND a different worker is now assigned, this is the
            # late final snapshot from an old worker whose assignment was cleared and
            # the server was re-placed — committing it would wedge the new session.
            # Abort the staging and refuse. Cases that still pass: the publisher IS
            # the assigned worker (normal); no assignment exists (post-clear with no
            # replacement yet, or the held-assignment final-snapshot window); absent
            # publisher header (older worker, permissive).
            #
            # This check is the cheap early refusal. The commit's own slow steps
            # (the fs staging fsync, the object copy) can stall past a release and
            # re-placement, so the commit runs the same fence again under the
            # per-server publish lock, immediately before the publish (issue #3544).
            publisher_fence: PublisherFence | None = None
            if publisher is not None:
                publisher_fence = _assignment_fence(
                    assigned_worker, community_id, server_id, publisher
                )
                if not await publisher_fence():
                    await storage.abort_snapshot(handle)
                    raise problem(
                        status.HTTP_409_CONFLICT,
                        "publisher_not_assigned",
                    )
            # The declared base rides in the store's stamp (issue #4005): a start
            # on this Worker reads it to tell that the Worker holds the lineage
            # this publish came from, should this answer be lost.
            generation = await storage.commit_snapshot(
                handle,
                publisher=publisher,
                expected_base=expected_base,
                publisher_fence=publisher_fence,
                declared_base=base_generation,
            )
            # Stamp the new authoritative generation on the response (issue #763): the
            # Worker records the header as the generation its scratch is now at (the
            # source of this published snapshot). The reconciler reads the authoritative
            # value back from Storage directly, so there is no DB mirror to write here.
            response.headers[_GENERATION_HEADER] = str(generation)
        except HTTPException:
            raise
        except _CapExceeded:
            # Counted bytes ran past the 50 GiB cap mid-stream: abort and reject before
            # the disk fills. (An over-run that stays under the cap surfaces as the
            # length mismatch above.)
            await storage.abort_snapshot(handle)
            raise problem(
                status.HTTP_413_CONTENT_TOO_LARGE, "snapshot_too_large"
            ) from None
        except _DeclaredLengthExceeded:
            # An under-declaring client streamed more than its Content-Length: abort
            # mid-stream rather than spooling the whole over-long body first.
            await storage.abort_snapshot(handle)
            raise problem(status.HTTP_400_BAD_REQUEST, "length_mismatch") from None
        except _ChunkIdleTimeout:
            # No new chunk arrived within the per-chunk idle deadline (issue #1699):
            # the worker is likely silently partitioned. Abort the staging so it does
            # not pin the staging directory (and block sweep reclamation) for hours.
            _logger.warning(
                "snapshot upload aborted: no chunk received within %ds for server %s",
                _CHUNK_IDLE_TIMEOUT,
                server_id,
            )
            await storage.abort_snapshot(handle)
            raise problem(
                status.HTTP_408_REQUEST_TIMEOUT, "chunk_idle_timeout"
            ) from None
        except ClientDisconnect:
            # The Worker went away mid-upload (issue #3365): an operational event,
            # not a fault here, so a line and no traceback. Nobody is left to read
            # the answer; it is the truncated transfer's, for the access log.
            await storage.abort_snapshot(handle)
            _logger.warning(
                "snapshot upload aborted: worker disconnected after %d of %d "
                "bytes for server %s",
                counter.count,
                content_length,
                server_id,
            )
            raise problem(status.HTTP_400_BAD_REQUEST, "length_mismatch") from None
        except _UNREADABLE_SNAPSHOT_ERRORS as exc:
            # The byte-complete body does not read as a plain tar, or carries a
            # member the ingest refuses (issues #3365, #3779, #3786): the body is at
            # fault, as an uploaded backup's is (422 ``invalid_archive``), not the API.
            await storage.abort_snapshot(handle)
            _logger.warning(
                "snapshot publish refused: body is not a readable tar for "
                "server %s (%s)",
                server_id,
                exc,
            )
            raise problem(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_archive"
            ) from None
        except PrunedStoreError as exc:
            # A concurrent delete pruned the store DURING the upload window
            # (issue #921): the delete-retention prune ran under the same
            # per-server lock the commit takes, advanced the generation, and
            # discarded the working set — so the commit's re-check found the
            # generation moved and no live snapshot. This is NOT the generic
            # "generation advanced" case (the working set is gone), so
            # surface a DISTINCT 409 that names the concurrent delete and log it
            # accurately, rather than the misleading "advanced during upload".
            # Caught BEFORE StaleGenerationError because it is a subclass of it.
            # commit_snapshot already discarded the staging (the delete wins).
            _logger.warning(
                "snapshot publish refused: working set was deleted by a "
                "concurrent delete during upload for server %s "
                "(guard base %d, store pruned to generation %d)",
                server_id,
                exc.expected_base,
                exc.current,
            )
            raise problem(
                status.HTTP_409_CONFLICT,
                "deleted_during_upload",
                extensions={
                    "base_generation": exc.expected_base,
                    "current": exc.current,
                },
            ) from None
        except StaleGenerationError as exc:
            # The store advanced past the base the pre-stream guard
            # validated against DURING the upload window (issue #899):
            # an at-rest edit or a backup restore landed after the guard
            # passed, so committing the just-uploaded staging would
            # clobber that newer authoritative copy with stale
            # progression. commit_snapshot already discarded the staging
            # (the prior ``current`` keeps the newer copy, no bump),
            # exactly as the pre-stream guard leaves it untouched.
            # Surface the SAME 409 stale_generation contract the
            # pre-stream refusal uses so the Worker re-bases on its
            # next start, and log the refusal in the same shape.
            # NOTE: unlike the pre-stream refusal (whose
            # ``base_generation`` is the Worker's DECLARED base), here
            # ``base_generation`` carries the guard-time ``current``
            # (= ``expected_base``) the commit re-checked against. Same
            # field, subtly different semantics: there is no
            # worker-declared base on the no-base path, and the value
            # the Worker needs to re-base on is ``current`` anyway.
            _logger.warning(
                "snapshot publish refused: working-set generation "
                "advanced during upload for server %s "
                "(guard base %d, store now at %d)",
                server_id,
                exc.expected_base,
                exc.current,
            )
            raise problem(
                status.HTTP_409_CONFLICT,
                "stale_generation",
                extensions={
                    "base_generation": exc.expected_base,
                    "current": exc.current,
                },
            ) from None
        except PublisherFencedError:
            # The publisher stopped being the assigned worker while the commit's
            # slow steps ran (issue #3544): the fence under the publish lock refused
            # it, and commit_snapshot already discarded the staging. The same 409
            # as the pre-commit fence.
            raise problem(
                status.HTTP_409_CONFLICT,
                "publisher_not_assigned",
            ) from None
        except IncompleteTransferError:
            # The body cleared the length gate but staged zero files: an empty working
            # set is not a publishable snapshot (STORAGE.md Section 4.1). A worker
            # packing an empty working dir is a bug signal, so reject it loudly; the
            # abort leaves the prior authoritative copy intact.
            await storage.abort_snapshot(handle)
            raise problem(status.HTTP_400_BAD_REQUEST, "empty_snapshot") from None
        except IntegrityCheckError as exc:
            # The byte-complete body staged a structurally corrupt working set (a
            # crash-during-save truncation, #703): the content-integrity gate (#739)
            # refused to publish it, so ``current`` keeps the prior good snapshot.
            # commit_snapshot already cleaned the corrupt staging area. Surface a clear
            # non-2xx with a machine-readable reason and the corrupt-file count so the
            # worker/operator sees *why* the publish was refused, and log the refusal.
            corrupt = len(exc.report.corrupt)
            _logger.warning(
                "snapshot publish refused: corrupt working set for server %s "
                "(%d corrupt region file(s))",
                server_id,
                corrupt,
            )
            # The server's page shows the refusal, as it does the Worker's own
            # check's (issue #900). The check ran before the lock, so the refusal
            # is placed by the base the guard read (``condition_order.py``).
            await _write_working_set_condition(
                condition_writes,
                working_set_condition,
                community_id,
                server_id,
                WorkingSetCondition(reason=WorkingSetConditionReason.CORRUPT),
                generation=current,
            )
            raise problem(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "working_set_corrupt",
                extensions={"corrupt_count": corrupt},
            ) from None
        except MissingRegionsError as exc:
            # The byte-complete, structurally-clean body DROPPED region
            # files from a dimension that still exists (issue #854): MC
            # would silently regenerate the missing chunks, so the
            # missing-region gate refused to publish and ``current``
            # keeps the prior good snapshot. commit_snapshot already
            # cleaned the staging area. A legitimate full-dimension
            # delete is not flagged; this is a partial-loss corruption
            # signature, so surface it loudly and log it. The documented
            # recovery (STORAGE.md) requires the LOST NAMES -- delete
            # them from ``current/`` via the file API at-rest, then
            # re-publish -- so carry a bounded per-directory list in the
            # extensions and the log line (capped so a pathologically
            # corrupt set cannot produce an unbounded body, flagged when
            # truncated).
            directories, truncated = _bounded_missing_regions(exc)
            condition = WorkingSetCondition(
                reason=WorkingSetConditionReason.INCOMPLETE,
                affected_count=len(exc.report.partial_loss),
                directories=directories,
                truncated=truncated,
            )
            named = condition.to_json()
            _logger.warning(
                "snapshot publish refused: incomplete working set for server %s "
                "(%d dimension(s) lost region files; missing=%s%s)",
                server_id,
                condition.affected_count,
                named["directories"],
                " [truncated]" if truncated else "",
            )
            # The server's page shows the refusal and the names (issue #900):
            # only this Worker reads the answer. The gate ran under the lock once
            # the store was re-checked at the base the guard read.
            await _write_working_set_condition(
                condition_writes,
                working_set_condition,
                community_id,
                server_id,
                condition,
                generation=current,
            )
            raise problem(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "working_set_incomplete",
                extensions={
                    "affected_count": condition.affected_count,
                    "directories": named["directories"],
                    "truncated": truncated,
                },
            ) from None
        except StorageUnavailableError as exc:
            # The store failed under the upload or the commit (issue #4443). The
            # same outage usually fails the abort too, which must not turn the
            # answer back into a 500.
            outage = _storage_unavailable("snapshot publish", server_id, exc)
            try:
                await storage.abort_snapshot(handle)
            except StorageUnavailableError as abort_exc:
                _logger.warning(
                    "could not discard the snapshot staging of server %s (%s)",
                    server_id,
                    abort_exc,
                )
            raise outage from None
        except BaseException:
            # Any failure mid-transfer (client disconnect, extraction error) discards
            # staging; the authoritative copy is never touched.
            await storage.abort_snapshot(handle)
            raise
        # The publish committed, so the refusal the server's page shows, if any,
        # is over (issue #900).
        await _write_working_set_condition(
            condition_writes,
            working_set_condition,
            community_id,
            server_id,
            None,
            generation=generation,
        )


def _assignment_fence(
    assigned_worker: AssignedWorkerLookup,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    publisher: str,
) -> PublisherFence:
    """The commit-time assignment fence (issues #1703, #3544) for one publish.

    Passes unless a worker other than ``publisher`` is assigned the server.
    """

    async def _fence() -> bool:
        assigned = await assigned_worker(community_id, server_id)
        if assigned is not None and assigned.worker_id != publisher:
            _logger.warning(
                "snapshot publish refused: publisher %s is not the assigned "
                "worker (%s) for server %s at commit time",
                publisher,
                assigned.worker_id,
                server_id,
            )
            return False
        return True

    return _fence


class _CapExceeded(Exception):
    """Counted bytes ran past the absolute snapshot cap mid-stream."""


class _DeclaredLengthExceeded(Exception):
    """Counted bytes ran past the client's declared Content-Length mid-stream."""


class _ChunkIdleTimeout(Exception):
    """No new chunk arrived within the per-chunk idle deadline (issue #1699)."""


class _ChunkSendTimeout(Exception):
    """Worker did not accept a response chunk within the send deadline (#1822)."""


class _ByteCounter:
    """Tee a request body stream, tallying the bytes that pass through.

    The tally is checked against the absolute cap and the client's declared length
    on every chunk: an under-declaring (or runaway) client is stopped as soon as it
    crosses a boundary, before the over-long body can be spooled to disk in full.

    A per-chunk idle timeout (issue #1699) aborts the stream when no new chunk
    arrives within ``chunk_idle_timeout`` seconds: a silently partitioned worker
    leaves ``request.stream()`` awaiting the next chunk indefinitely (uvicorn/h11
    has no mid-body read timeout), pinning the staging directory and the request
    task until kernel TCP keepalive gives up (potentially hours).
    """

    def __init__(
        self,
        source: AsyncIterator[bytes],
        declared: int,
        chunk_idle_timeout: float | None = None,
    ) -> None:
        self._source = source
        self._declared = declared
        self._chunk_idle_timeout = (
            chunk_idle_timeout
            if chunk_idle_timeout is not None
            else _CHUNK_IDLE_TIMEOUT
        )
        self.count = 0

    async def stream(self) -> AsyncIterator[bytes]:
        iterator = self._source.__aiter__()
        while True:
            try:
                chunk = await asyncio.wait_for(
                    iterator.__anext__(), timeout=self._chunk_idle_timeout
                )
            except StopAsyncIteration:
                break
            except TimeoutError:
                raise _ChunkIdleTimeout from None
            self.count += len(chunk)
            if self.count > _MAX_SNAPSHOT_BYTES:
                raise _CapExceeded
            if self.count > self._declared:
                raise _DeclaredLengthExceeded
            yield chunk


class _DeadlineStreamingResponse(ClosingStreamingResponse):
    """ClosingStreamingResponse with a per-chunk send deadline (issue #1822).

    Wraps the ASGI ``send`` callable with ``asyncio.wait_for``: if pushing a
    body chunk back-pressures longer than ``send_timeout`` seconds (the TCP
    send buffer is full because the worker stopped reading), the stream is
    aborted and :class:`_ChunkSendTimeout` raised so the generator's
    ``finally`` releases the reader lease.

    A store read that fails after the headers, or a send stall, ends the body
    without its chunked terminator (issue #4812), so the Worker sees an
    incomplete transfer rather than a tar that ends cleanly short of the
    working set. The closing response marks a failure of the body; the stall
    happens in ``send``, and :meth:`__call__` marks it.
    """

    def __init__(
        self,
        content: object,
        *,
        server_id: object,
        send_timeout: float | None = None,
        **kwargs: object,
    ) -> None:
        super().__init__(content, **kwargs)  # type: ignore[arg-type]
        self._send_timeout = (
            send_timeout if send_timeout is not None else _CHUNK_SEND_TIMEOUT
        )
        self._server_id = server_id

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except _ChunkSendTimeout:
            mark_body_failed(scope)
            raise

    async def stream_response(self, send: Send) -> None:
        async def _timed_send(message: Message) -> None:
            try:
                await asyncio.wait_for(send(message), timeout=self._send_timeout)
            except TimeoutError:
                raise _ChunkSendTimeout from None

        try:
            await super().stream_response(_timed_send)
        except _ChunkSendTimeout:
            _logger.warning(
                "hydrate download aborted: send stall for server %s",
                self._server_id,
            )
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                await aclose()
            raise


async def _prime(stream: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """Pull the first chunk now (surfacing NotFoundError), then replay the rest."""

    iterator = stream.__aiter__()
    first = await iterator.__anext__()

    async def _replay() -> AsyncIterator[bytes]:
        try:
            yield first
            async for chunk in iterator:
                yield chunk
        finally:
            aclose = getattr(iterator, "aclose", None)
            if aclose is not None:
                await aclose()

    return _replay()


async def _empty() -> AsyncIterator[bytes]:
    return
    yield  # pragma: no cover - makes this an async generator


def _tar_member_bytes(name: str, data: bytes) -> bytes:
    """Serialise one tar member (header + content + padding), WITHOUT the EOF marker.

    A complete archive ends with at least two zero blocks; this returns just the
    member so it can be concatenated *before* the working-set tar (which carries its
    own EOF), yielding a single valid archive without having to strip the working
    set's trailing zero blocks (which could collide with a member's zero content).
    """

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name=name)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    raw = buf.getvalue()
    # tarfile appends two zero blocks (EOF) plus record padding after the member;
    # the member itself occupies one header block + its content rounded up to a
    # block boundary. Slice to exactly that so no EOF marker lands mid-archive.
    member_len = _TAR_BLOCK + _round_up(len(data), _TAR_BLOCK)
    return raw[:member_len]


def _round_up(value: int, block: int) -> int:
    return ((value + block - 1) // block) * block


async def _single_member_tar(member: bytes) -> AsyncIterator[bytes]:
    """Emit a complete tar carrying one pre-serialised member (member + EOF)."""

    yield member
    yield b"\x00" * (_TAR_BLOCK * 2)


async def _with_jar_member(
    working_set: AsyncIterator[bytes], jar_member: bytes
) -> AsyncIterator[bytes]:
    """Prepend the JAR member, then stream the working-set tar verbatim.

    The JAR member carries no EOF, and the working-set tar keeps its own, so the
    concatenation is a single valid archive: ``server.jar`` first, then the working
    set's members, then one end-of-archive marker.
    """

    try:
        yield jar_member
        async for chunk in working_set:
            yield chunk
    finally:
        aclose = getattr(working_set, "aclose", None)
        if aclose is not None:
            await aclose()
