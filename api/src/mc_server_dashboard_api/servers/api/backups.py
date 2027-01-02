"""HTTP edge for server backup management (REQUIREMENTS.md Section 6.11).

Routes live under ``/communities/{community_id}/servers/{server_id}/backups`` and
are *per-resource* gated (``resource_type='server'``,
``resource_id_param='server_id'``) like the server and file routes: a grant on one
server opens exactly that server's backups (FR-AUTHZ-2). The catalog codes are
``backup:create``, ``backup:read`` (list), ``backup:restore``, and
``backup:delete``.

The router is thin: it resolves use cases via DI, runs them, and maps the servers
backup errors to HTTP codes (404 keeps the no-existence-signal posture; a server in
a transitional state for create is 409; restore against a running server is 409
per FR-BAK-4; a worker that cannot be reached on the running create path is 503; a
working set with nothing to archive is 404).
"""

from __future__ import annotations

import logging
import uuid
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
from mc_server_dashboard_api.community.domain.value_objects import AuthUser, Permission
from mc_server_dashboard_api.dependencies import (
    get_archive_upload_admission,
    get_audit_recorder,
    get_clear_backup_retention,
    get_create_backup,
    get_delete_backup,
    get_download_backup,
    get_global_backup_statistics,
    get_list_backups,
    get_restore_backup,
    get_server_backup_statistics,
    get_set_backup_retention,
    get_store_capacity,
    get_token_service,
    get_upload_backup,
    path_uuid,
    require_download_access,
    require_permission,
    require_platform_admin,
)
from mc_server_dashboard_api.http_binary import binary_openapi_response
from mc_server_dashboard_api.http_body_limit import (
    MULTIPART_OVERHEAD_BYTES,
    RequestBodyLimitRoute,
    request_body_limit,
)
from mc_server_dashboard_api.http_content_disposition import content_disposition
from mc_server_dashboard_api.http_datetime import UtcDatetime
from mc_server_dashboard_api.http_head import head_response
from mc_server_dashboard_api.http_problem import (
    ProblemException,
    is_database_outage,
    problem,
)
from mc_server_dashboard_api.http_range import (
    ByteRange,
    RangeNotSatisfiableError,
    parse_byte_range,
)
from mc_server_dashboard_api.http_streaming import (
    ClosingStreamingResponse,
    aclose_stream,
    counted,
    started,
)
from mc_server_dashboard_api.http_upload import (
    FormFile,
    upload_form_openapi,
    uploaded_form,
)
from mc_server_dashboard_api.identity.domain.token_service import TokenService
from mc_server_dashboard_api.identity.domain.value_objects import (
    UserId as IdentityUserId,
)
from mc_server_dashboard_api.servers.api.server_assigned import server_assigned
from mc_server_dashboard_api.servers.application.archive_validation import (
    ArchiveUploadAdmission,
)
from mc_server_dashboard_api.servers.application.backups import (
    MAX_BACKUP_UPLOAD_BYTES,
    ClearBackupRetention,
    CreateBackup,
    DeleteBackup,
    DownloadBackup,
    GlobalBackupStatistics,
    ListBackups,
    ListedBackup,
    RestoreBackup,
    ServerBackupStatistics,
    SetBackupRetention,
    UploadBackup,
    download_grant_resource,
)
from mc_server_dashboard_api.servers.application.command_dispatch import (
    WORKER_UNAVAILABLE_REASON,
)
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupId,
    BackupSource,
    BackupStatistics,
)
from mc_server_dashboard_api.servers.domain.backup_retention import (
    MAX_RETENTION_COUNT,
    RetentionPolicy,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.errors import (
    BackupCorruptError,
    BackupNotFoundError,
    BackupRestoreIncompleteError,
    BackupRestorePartiallyPublishedError,
    BackupRestorePublicationUnknownError,
    BackupStorageUnavailableError,
    BackupTooLargeError,
    BackupUnreadableError,
    BackupUnsettledError,
    CommandDispatchError,
    FileTooLargeError,
    InvalidBackupArchiveError,
    InvalidFilePathError,
    InvalidRetentionPolicyError,
    LifecycleLockLostError,
    PluginReconcileIncompleteError,
    PortAlreadyTakenError,
    PortRangeExhaustedError,
    RetentionAlreadySetError,
    ServerAssignedError,
    ServerBusyError,
    ServerFileStorageUnavailableError,
    ServerNotFoundError,
    ServerNotStoppedError,
    ServerPartlyDeletedError,
    UploadBusyError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.store_capacity import (
    REFUSE_BELOW_PERCENT,
    WARN_BELOW_PERCENT,
    CapacityLevel,
    StoreCapacity,
)
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId

router = APIRouter(route_class=RequestBodyLimitRoute)

_logger = logging.getLogger(__name__)

_SERVER_RESOURCE_TYPE = "server"

# Backups are self-contained gzip tar archives (STORAGE.md Section 2); download
# streams the native bytes with this content type and a ``.tar.gz`` attachment.
_BACKUP_MEDIA_TYPE = "application/gzip"

# Named once because two decorators register it: Starlette does not synthesize
# HEAD from a GET route, so the probe has to be declared. Both
# registrations point at the same endpoint function, so the gate, the headers and
# the error mapping cannot drift apart between the two methods.
_DOWNLOAD_PATH = (
    "/communities/{community_id}/servers/{server_id}/backups/{backup_id}/download"
)


def _grant_resource(request: Request) -> str:
    """Bind a backup download grant to the request's community/server/backup triple."""

    return download_grant_resource(
        path_uuid(request, "community_id"),
        path_uuid(request, "server_id"),
        path_uuid(request, "backup_id"),
    )


class BackupResponse(BaseModel):
    """One backup's metadata (DATABASE.md Section 8)."""

    id: uuid.UUID
    server_id: uuid.UUID
    source: str
    # Health of the archive and its contents: ``healthy`` (gated
    # create path), ``unknown`` (not yet checked), ``quarantined`` (structurally corrupt
    # world, force-restorable), ``unreadable`` (the archive could not be read back at
    # all; not restorable).
    health: str
    size_bytes: int | None
    created_by: uuid.UUID | None
    # The author's display username, resolved server-side at read time.
    # ``None`` when the backup has no actor (scheduled) or the author no longer
    # resolves (deleted user) — the client then falls back to the raw ``created_by``.
    # Only the listing resolves it; the single-create responses leave it ``None``.
    created_by_username: str | None = None
    created_at: UtcDatetime

    @classmethod
    def from_backup(cls, backup: Backup) -> "BackupResponse":
        return cls(
            id=backup.id.value,
            server_id=backup.server_id.value,
            source=backup.source.value,
            health=backup.health.value,
            size_bytes=backup.size_bytes,
            created_by=backup.created_by,
            created_at=backup.created_at,
        )

    @classmethod
    def from_listed(cls, listed: ListedBackup) -> "BackupResponse":
        return cls(
            id=listed.backup.id.value,
            server_id=listed.backup.server_id.value,
            source=listed.backup.source.value,
            health=listed.backup.health.value,
            size_bytes=listed.backup.size_bytes,
            created_by=listed.backup.created_by,
            created_by_username=listed.created_by_username,
            created_at=listed.backup.created_at,
        )


class BackupListResponse(BaseModel):
    backups: list[BackupResponse]


class BackupDownloadGrantResponse(BaseModel):
    """A short-lived, self-authenticating backup download URL.

    ``download_url`` is same-origin relative (WEBUI_SPEC.md Section 7.7) and
    already carries the grant, so a client hands it straight to ``<a download>``.
    ``expires_at`` is when the grant stops verifying; after that the URL is 401.
    """

    download_url: str
    expires_at: UtcDatetime


class BackupStatisticsResponse(BaseModel):
    """Backup usage for a scope (one server, or the whole platform).

    ``total_bytes`` sums only the rows with a recorded ``size_bytes``;
    ``unknown_size_count`` is the number of legacy NULL-size rows excluded from it.
    """

    count: int
    total_bytes: int
    unknown_size_count: int
    newest: UtcDatetime | None
    oldest: UtcDatetime | None

    @classmethod
    def from_stats(cls, stats: BackupStatistics) -> "BackupStatisticsResponse":
        return cls(
            count=stats.count,
            total_bytes=stats.total_bytes,
            unknown_size_count=stats.unknown_size_count,
            newest=stats.newest,
            oldest=stats.oldest,
        )


class StoreCapacityResponse(BaseModel):
    """The store's free space as last measured (STORAGE.md 7.5).

    ``probe`` names what measures it (``fs`` or ``seaweedfs``), ``None`` on a
    backend with nothing to measure it. ``level`` is ``low`` below
    ``refuse_below_percent`` free, where scheduled backups are skipped, ``warn``
    below ``warn_below_percent`` and ``ok`` at or above it; it is ``unknown``
    with no probe, before the first reading, and once the last reading is more
    than five minutes old. The figures are the last reading's, ``None`` before
    there is one.
    """

    level: CapacityLevel
    probe: str | None
    total_bytes: int | None
    free_bytes: int | None
    measured_at: UtcDatetime | None
    warn_below_percent: int
    refuse_below_percent: int


@router.post(
    "/communities/{community_id}/servers/{server_id}/backups",
    status_code=status.HTTP_201_CREATED,
)
async def create_backup(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("backup:create"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[CreateBackup, Depends(get_create_backup)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> BackupResponse:
    """Create a backup, branching on server state (Section 6.9, FR-BAK-2)."""

    try:
        backup = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            source=BackupSource.MANUAL,
            created_by=authorized.user_id.value,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except BackupNotFoundError as exc:
        # Nothing published to archive (no working set yet).
        raise _not_found() from exc
    except BackupUnsettledError as exc:
        await _record_failure(
            recorder,
            ops.BACKUP_CREATE,
            Outcome.DENIED,
            authorized,
            community_id,
            server_id,
        )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker: the archive would lack the
        # final snapshot still in flight.
        await _record_failure(
            recorder,
            ops.BACKUP_CREATE,
            Outcome.DENIED,
            authorized,
            community_id,
            server_id,
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_failure(
            recorder,
            ops.BACKUP_CREATE,
            Outcome.DENIED,
            authorized,
            community_id,
            server_id,
        )
        raise _conflict("deletion_incomplete") from exc
    except ServerBusyError as exc:
        # A concurrent lifecycle op held the per-server lock past the acquire
        # budget: a transient 409 the caller retries.
        await _record_failure(
            recorder,
            ops.BACKUP_CREATE,
            Outcome.DENIED,
            authorized,
            community_id,
            server_id,
        )
        raise _conflict("server_busy") from exc
    except WorkerUnavailableError as exc:
        await _record_failure(
            recorder,
            ops.BACKUP_CREATE,
            Outcome.ERROR,
            authorized,
            community_id,
            server_id,
        )
        raise _service_unavailable("worker_unavailable") from exc
    except BackupStorageUnavailableError as exc:
        # The object store could not serve the archive write: a
        # transient backend fault, not a bug in the request, so it joins the
        # worker-down path as a 503 the client retries rather than a generic 500.
        await _record_failure(
            recorder,
            ops.BACKUP_CREATE,
            Outcome.ERROR,
            authorized,
            community_id,
            server_id,
        )
        raise _service_unavailable("storage_unavailable") from exc
    except LifecycleLockLostError as exc:
        # The lock was lost before the backup row's commit: nothing
        # was created, and a retry takes the lock afresh.
        await _record_failure(
            recorder,
            ops.BACKUP_CREATE,
            Outcome.ERROR,
            authorized,
            community_id,
            server_id,
        )
        raise _service_unavailable("lifecycle_lock_lost") from exc
    except CommandDispatchError as exc:
        # ``worker_unavailable``: the Worker's backend did not answer,
        # or a leftover container may be running against a stopped working set.
        # Transient, so it takes the worker-down path's ERROR and 503.
        unavailable = exc.reason == WORKER_UNAVAILABLE_REASON
        await _record_failure(
            recorder,
            ops.BACKUP_CREATE,
            Outcome.ERROR if unavailable else Outcome.DENIED,
            authorized,
            community_id,
            server_id,
        )
        if unavailable:
            raise _service_unavailable(WORKER_UNAVAILABLE_REASON) from exc
        # Honour the sanitized reason the way the lifecycle routes do: the
        # running-server create dispatches a SnapshotTrigger, and the Worker refuses it
        # with BUSY -> ``worker_busy`` when another mutating command for this id is
        # already in flight, a contention worth a retry.
        # ``server_properties_unreadable`` arrives here too: the Worker refuses a
        # running snapshot it cannot quiesce because RCON's credentials are in a
        # server.properties it will not read. So does ``command_expired``: the snapshot
        # waited past its budget for a slot of the Worker's concurrency cap and was not
        # taken. The raw Worker message is never the reason (log-only), so nothing
        # leaks. ``command_failed`` stays the catch-all for a dispatch failure the
        # Worker did not classify.
        raise _conflict(exc.reason or "command_failed") from exc
    except BackupCorruptError as exc:
        # The working set is structurally corrupt (a crash-during-save truncation): the
        # integrity gate refused to archive it. This is a server-side data integrity
        # failure, not a client error, so it is a 500 with a machine-readable reason;
        # the refusal is logged and audited with the corrupt-file count so an operator
        # can see why no backup was produced.
        _logger.warning(
            "backup create refused: corrupt working set for server %s "
            "(%d corrupt region file(s))",
            server_id,
            exc.corrupt_count,
        )
        await _record_failure(
            recorder,
            ops.BACKUP_CREATE,
            Outcome.ERROR,
            authorized,
            community_id,
            server_id,
        )
        raise _integrity_error("working_set_corrupt") from exc
    except BackupTooLargeError as exc:
        # The working set's archive would be past the decompressed-size cap that
        # restore and the upload gate hold a backup to, or past the
        # upload gate's entry cap, so no backup was written: one
        # past either could not be uploaded again, nor one past the first restored.
        await _record_failure(
            recorder,
            ops.BACKUP_CREATE,
            Outcome.DENIED,
            authorized,
            community_id,
            server_id,
        )
        raise _conflict("working_set_too_large") from exc
    await _record(
        recorder, ops.BACKUP_CREATE, authorized, community_id, backup.id.value
    )
    return BackupResponse.from_backup(backup)


@router.get("/communities/{community_id}/servers/{server_id}/backups")
async def list_backups(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("backup:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ListBackups, Depends(get_list_backups)],
) -> BackupListResponse:
    """List a server's backups newest-first (backup:read)."""

    try:
        backups = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except BackupStorageUnavailableError as exc:
        # The listing's lazy size backfill probes the store, so an outage
        # decides this route's status too — the same transient 503 the other backup
        # routes report.
        raise _service_unavailable("storage_unavailable") from exc
    return BackupListResponse(backups=[BackupResponse.from_listed(b) for b in backups])


class RetentionPolicyBody(BaseModel):
    """The scheduled-backup retention policy.

    Exactly one form: keep-N (``keep_last`` >= 1, tiers omitted) or tiered (``daily`` /
    ``weekly`` / ``monthly`` each >= 0, at least one > 0, ``keep_last`` omitted). The
    use case validates; a violation is 422 ``invalid_retention_policy``. Each count is
    at most 10,000, a sanity bound the schema checks: a larger one is 422
    ``validation_error``. The same shape is the response of a successful PUT.
    """

    keep_last: int | None = Field(default=None, le=MAX_RETENTION_COUNT)
    daily: int | None = Field(default=None, le=MAX_RETENTION_COUNT)
    weekly: int | None = Field(default=None, le=MAX_RETENTION_COUNT)
    monthly: int | None = Field(default=None, le=MAX_RETENTION_COUNT)

    @classmethod
    def from_policy(cls, policy: RetentionPolicy) -> "RetentionPolicyBody":
        if policy.keep_last is not None:
            return cls(keep_last=policy.keep_last)
        return cls(daily=policy.daily, weekly=policy.weekly, monthly=policy.monthly)


class SetRetentionPolicyRequest(RetentionPolicyBody):
    """The retention policy to set, and whether to set it only while unset.

    ``only_if_unset`` sets the policy only while the server has none: when one is set by
    then, such as from another session, the write is refused with 409
    ``retention_already_set`` and changes nothing.
    """

    only_if_unset: bool = False


# NOTE: the retention routes are registered BEFORE the ``/{backup_id}`` routes
# so the literal ``retention`` segment is never captured by the UUID path
# parameter (FastAPI matches in registration order).


@router.put("/communities/{community_id}/servers/{server_id}/backups/retention")
async def set_backup_retention(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    body: SetRetentionPolicyRequest,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("backup:schedule"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[SetBackupRetention, Depends(get_set_backup_retention)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> RetentionPolicyBody:
    """Set the scheduled-backup retention policy (backup:schedule).

    The policy is `{keep_last}` XOR `{daily, weekly, monthly}`; it applies only to
    `source=scheduled` backups — manual/uploaded rows are never auto-deleted. The tiered
    form keeps one backup of each of the most recent `daily` UTC days, `weekly` ISO
    weeks and `monthly` calendar months that hold a scheduled backup; a day, week or
    month that holds none does not count. Backups are chosen as keepers in three ranks:
    first those whose `size_bytes` is recorded and whose `health` is `healthy`,
    `unknown` or `unreadable`, then a `quarantined` one whose `size_bytes` is recorded,
    then one whose `size_bytes` is null, whatever its `health`. A backup keeps a keep-N
    slot only when too few backups of the ranks above it are left to fill the N, and a
    day, week or month only when it holds none of them. Every other scheduled backup is
    deleted, except one whose `size_bytes` stays null because the store reports its
    archive missing: that report can be false, so the prune leaves it. Setting it starts
    a prune at once (best-effort), and every successful scheduled backup run prunes
    thereafter. The prune runs in the background: the answer comes once the policy is
    committed, before the prune ends, so a backup listing read right after it can still
    hold backups the prune has yet to delete. Each pruned backup is audited as
    `backup:delete` with no actor. The write itself is audited as `backup:set_retention`
    with the acting user, so the causal actor behind those actor-less prune rows stays
    recoverable. The policy is readable as `backup_retention` on the server read. An
    invalid shape is 422 `invalid_retention_policy`. A count above 10,000 is 422
    `validation_error`, and nothing is written or pruned. With `only_if_unset` the
    policy is set only while the server has none: a server that has one by then answers
    409 `retention_already_set`, and nothing is written or pruned.
    """

    try:
        policy = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            keep_last=body.keep_last,
            daily=body.daily,
            weekly=body.weekly,
            monthly=body.monthly,
            only_if_unset=body.only_if_unset,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except InvalidRetentionPolicyError as exc:
        raise _unprocessable("invalid_retention_policy") from exc
    except RetentionAlreadySetError as exc:
        raise _conflict("retention_already_set") from exc
    await _record(
        recorder,
        ops.BACKUP_SET_RETENTION,
        authorized,
        community_id,
        server_id,
        target_type=ops.TARGET_SERVER,
    )
    return RetentionPolicyBody.from_policy(policy)


@router.delete(
    "/communities/{community_id}/servers/{server_id}/backups/retention",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def clear_backup_retention(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("backup:schedule"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ClearBackupRetention, Depends(get_clear_backup_retention)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> None:
    """Clear the retention policy (backup:schedule): scheduled backups then
    accumulate unbounded again. Nothing is pruned on clear; the write is
    audited as `backup:clear_retention` with the acting user."""

    try:
        await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    await _record(
        recorder,
        ops.BACKUP_CLEAR_RETENTION,
        authorized,
        community_id,
        server_id,
        target_type=ops.TARGET_SERVER,
    )


@router.post(
    "/communities/{community_id}/servers/{server_id}/backups/{backup_id}/restore",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def restore_backup(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    backup_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("backup:restore"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[RestoreBackup, Depends(get_restore_backup)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    force: bool = False,
) -> None:
    """Restore a backup; requires the server stopped (FR-BAK-4 -> 409 if running).

    The restore validates the extracted backup against the integrity gate: a corrupt
    backup is refused with 500 ``working_set_corrupt`` (the use case has quarantined
    it). ``?force=true`` is the operator override — it publishes a known-corrupt backup
    anyway, records a distinct ``backup:force_restore`` audit entry naming who forced it
    and the corrupt count, and quarantines it. The create-direction gate has no such
    override. An ``unreadable`` backup is refused with 409 ``backup_unreadable``
    whatever ``force`` says: its archive could not be read back, so there is nothing to
    restore. So is one holding a member whose path is past the member-name rule's 847
    bytes, which no object key holds, before anything is published, and one whose root
    ``server.properties`` is over 4 MiB, the most the Worker reads at start, with the
    working set left as it was. That answer carries a ``detail`` saying so, since the
    platform's own backup of a working set holding such a file is one; the restore marks
    the backup ``unreadable``, so a later attempt is refused without one. So is one
    whose root ``server.properties`` would be over 4 MiB once this server's platform
    keys (its port, RCON keys and resource pack) are written to it, as the restore and
    the server's next start write them, before anything is published; its answer carries
    a ``detail`` saying so too, and the backup is not marked, as the cause is this
    server's keys as much as the archive. So is one whose archive is missing from the
    store, which the restore marks ``unreadable``; 404 ``not_found`` is for a backup
    that does not exist.

    The server's stored ``server.properties`` overrides then follow the restored file:
    each takes the value the file holds, and one the file does not set is dropped. The
    other ``config`` keys, such as the memory limit, stay.

    Steps follow the publish: they re-apply the platform-managed ``server.properties``
    keys, reconcile the plugin rows with the restored plugin directory, and take a
    client-only mod's jar out of it. A failure below answers over a working set that IS
    restored, and retrying the restore completes the steps: 503 ``seed_failed`` when
    the keys could not be re-applied, ``plugin_reconcile_incomplete`` when the restored
    plugin directory could not be read, leaving the plugin rows unreconciled. A Geyser
    the restored plugins hold that finds no free Bedrock port leaves them unreconciled
    too, answering the install routes' 503 ``bedrock_port_range_exhausted``, or 409
    ``bedrock_port_taken`` for a concurrent allocation. Any other step that fails on a
    store or database outage, such as the removal of a client-only jar or the write
    that records the steps done, answers ``restore_incomplete``, and so does a
    lifecycle lock lost after the publish, which skips the steps; lost before it,
    nothing is restored and the answer is ``lifecycle_lock_lost``. The store itself can
    also fail after it published, answering ``publish_incomplete``, or fail to confirm
    whether it published, answering ``publish_unknown``; the steps still run over that
    working set, and one of them that then fails on a store or database outage, or a
    lifecycle lock lost after it, answers ``publish_unknown`` too. Any other failure
    after the publish is a 500. Any failure after the publish is audited ``error``,
    under ``backup:force_restore`` when a forced corrupt backup was the one published.
    """

    try:
        result = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            backup_id=BackupId(backup_id),
            force=force,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except BackupNotFoundError as exc:
        raise _not_found() from exc
    except ServerNotStoppedError as exc:
        await _record_failure(
            recorder,
            ops.BACKUP_RESTORE,
            Outcome.DENIED,
            authorized,
            community_id,
            backup_id,
            target_type=ops.TARGET_BACKUP,
        )
        raise _conflict("server_not_stopped") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the restore.
        await _record_failure(
            recorder,
            ops.BACKUP_RESTORE,
            Outcome.DENIED,
            authorized,
            community_id,
            backup_id,
            target_type=ops.TARGET_BACKUP,
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_failure(
            recorder,
            ops.BACKUP_RESTORE,
            Outcome.DENIED,
            authorized,
            community_id,
            backup_id,
            target_type=ops.TARGET_BACKUP,
        )
        raise _conflict("deletion_incomplete") from exc
    except BackupUnreadableError as exc:
        # The backup's recorded verdict is UNREADABLE, or this
        # restore just found its archive unreadable or missing and recorded that:
        # its archive could not be read back, so no
        # override can restore it. A conflict with the backup's state, not a fault
        # of this request — and not retryable unchanged: only a sweep that reads
        # the archive back revises the verdict. Or the platform keys would take
        # its server.properties past 4 MiB, which nothing marks.
        await _record_failure(
            recorder,
            ops.BACKUP_RESTORE,
            Outcome.DENIED,
            authorized,
            community_id,
            backup_id,
            target_type=ops.TARGET_BACKUP,
        )
        if exc.refusal is not None:
            # The causes the answer names: fixed text,
            # never the store's own words.
            raise problem(
                status.HTTP_409_CONFLICT,
                "backup_unreadable",
                extensions={"detail": exc.refusal},
            ) from exc
        raise _conflict("backup_unreadable") from exc
    except ServerBusyError as exc:
        # A concurrent lifecycle op held the per-server lock past the acquire
        # budget: a transient 409 the caller retries.
        await _record_failure(
            recorder,
            ops.BACKUP_RESTORE,
            Outcome.DENIED,
            authorized,
            community_id,
            backup_id,
            target_type=ops.TARGET_BACKUP,
        )
        raise _conflict("server_busy") from exc
    except LifecycleLockLostError as exc:
        # The lifecycle lock was lost before the store published:
        # nothing was restored, and a retry takes the lock afresh.
        await _record_failure(
            recorder,
            ops.BACKUP_RESTORE,
            Outcome.ERROR,
            authorized,
            community_id,
            backup_id,
            target_type=ops.TARGET_BACKUP,
        )
        raise _service_unavailable("lifecycle_lock_lost") from exc
    except BackupCorruptError as exc:
        # The backup's extracted working set is structurally corrupt and force was
        # not set: the restore was refused and the backup quarantined. Like
        # the create-direction gate, this is a server-side data fault, not a
        # client error -> 500 with a machine-readable reason; the refusal is logged
        # and audited with the corrupt-file count.
        _logger.warning(
            "backup restore refused: corrupt backup %s for server %s "
            "(%d corrupt region file(s))",
            backup_id,
            server_id,
            exc.corrupt_count,
        )
        await _record_failure(
            recorder,
            ops.BACKUP_RESTORE,
            Outcome.ERROR,
            authorized,
            community_id,
            backup_id,
            target_type=ops.TARGET_BACKUP,
        )
        raise _integrity_error("working_set_corrupt") from exc
    except BackupStorageUnavailableError as exc:
        # The store could not serve the archive read back, or found no archive while
        # its owner marker does not name this database or cannot be read. No verdict
        # about the backup — unlike BackupCorruptError above, nothing is quarantined
        # — so it is a transient 503 the caller retries, not a generic 500.
        await _record_failure(
            recorder,
            ops.BACKUP_RESTORE,
            Outcome.ERROR,
            authorized,
            community_id,
            backup_id,
            target_type=ops.TARGET_BACKUP,
        )
        raise _service_unavailable("storage_unavailable") from exc
    except BackupRestoreIncompleteError as exc:
        # The archive published, then a later step failed. The
        # restored working set stands, so the audit keeps the restore's identity:
        # a forced corrupt publish is recorded as the force-restore it was.
        await _record_post_publication_failure(
            recorder,
            authorized,
            community_id,
            server_id,
            backup_id,
            forced_corrupt_count=exc.forced_corrupt_count,
        )
        if isinstance(exc.cause, WorkingSetSeedFailedError):
            # Re-applying the platform-managed server.properties keys to the
            # restored file failed. The world data IS restored; what
            # is missing is the DB's own port / RCON / resource-pack values, so the
            # file may bind a stale port. Same posture as the create and port-PATCH
            # seeding failures: a mapped 503 the caller retries (re-running the
            # restore heals it), never an unmapped 500.
            raise _service_unavailable("seed_failed") from exc
        if isinstance(exc.cause, PluginReconcileIncompleteError):
            # The restored plugin directory, or a jar in it, could not be read, so
            # the plugin rows were left as they were instead of being reconciled
            # against it. Answering 204 would claim rows that
            # may describe the pre-restore working set are current, so it is a
            # mapped 503 the caller retries (the reconciliation is idempotent;
            # re-running the restore completes it).
            raise _service_unavailable("plugin_reconcile_incomplete") from exc
        if isinstance(exc.cause, PortRangeExhaustedError):
            # The restored plugins hold Geyser and the Bedrock UDP window has no
            # free port: the plugin rows were rolled back with the
            # allocation. The install routes' answer; a re-run of the restore
            # completes it once a port is free.
            raise _service_unavailable("bedrock_port_range_exhausted") from exc
        if isinstance(exc.cause, PortAlreadyTakenError):
            # The UNIQUE(bedrock_port) backstop fired on a concurrent allocation,
            # as on an install: a re-run re-picks a free port.
            raise _conflict("bedrock_port_taken") from exc
        if isinstance(exc.cause, BackupRestorePublicationUnknownError):
            # The store's flip failed and no read could confirm it:
            # the backup may be live. A mapped 503 the caller retries; a re-run of
            # the restore settles it either way.
            raise _service_unavailable("publish_unknown") from exc
        if isinstance(exc.cause, BackupRestorePartiallyPublishedError) and isinstance(
            exc.cause.cause, BackupStorageUnavailableError
        ):
            # The store failed after it had published the backup.
            # Unlike ``storage_unavailable``, which publishes nothing, the restored
            # working set is live: a mapped 503 the caller retries, since a
            # re-run of the restore completes it.
            raise _service_unavailable("publish_incomplete") from exc
        if isinstance(exc.cause, LifecycleLockLostError):
            # The lock was lost after the publish, so the steps
            # after it were skipped. Unlike ``lifecycle_lock_lost``, which
            # publishes nothing, the restored working set is live: a mapped 503
            # the caller retries, since a re-run of the restore completes it.
            # A lock check fails when its database does, so a publish the store
            # could not confirm keeps its own answer, as for the outage below.
            raise _service_unavailable(
                "publish_unknown" if exc.publication_unknown else "restore_incomplete"
            ) from exc
        if isinstance(
            exc.cause, ServerFileStorageUnavailableError
        ) or is_database_outage(exc.cause):
            # A step after the publish failed on a store or database outage, such
            # as the removal of a client-only jar or the clear of the restore's
            # mark. The restored working set is live, so the lost lock's answer:
            # a re-run of the restore completes what is left. Unless the store
            # could not confirm the publish: then the backup may not be live, and
            # the answer stays the unconfirmed publish's.
            unconfirmed = exc.publication_unknown
            _logger.warning(
                "restore of backup %s: a step after the publish failed; the backup %s",
                backup_id,
                "may not be restored" if unconfirmed else "is restored",
                exc_info=exc.cause,
            )
            raise _service_unavailable(
                "publish_unknown" if unconfirmed else "restore_incomplete"
            ) from exc
        # Any other failure is an unmapped 500, and audited.
        raise
    if result.forced_corrupt:
        # An operator forced the restore of a known-corrupt backup over the gate:
        # it published. Log and audit the deliberate corrupt restore under a
        # distinct operation so it is queryable apart from a routine restore.
        _log_force_restore(authorized, server_id, backup_id, result.corrupt_count)
        await _record(
            recorder, ops.BACKUP_FORCE_RESTORE, authorized, community_id, backup_id
        )
        return
    await _record(recorder, ops.BACKUP_RESTORE, authorized, community_id, backup_id)


@router.delete(
    "/communities/{community_id}/servers/{server_id}/backups/{backup_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_backup(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    backup_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("backup:delete"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[DeleteBackup, Depends(get_delete_backup)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> None:
    """Delete a backup's archive then its metadata row (backup:delete)."""

    try:
        await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            backup_id=BackupId(backup_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except BackupNotFoundError as exc:
        raise _not_found() from exc
    except ServerBusyError as exc:
        # A concurrent lifecycle op held the per-server lock past the acquire
        # budget: a transient 409 the caller retries.
        raise _conflict("server_busy") from exc
    except BackupStorageUnavailableError as exc:
        # The store could not take the archive delete. The row is left
        # in place, so the delete is safe to retry once the store is back.
        raise _service_unavailable("storage_unavailable") from exc
    await _record(recorder, ops.BACKUP_DELETE, authorized, community_id, backup_id)


@router.get(
    _DOWNLOAD_PATH,
    response_class=StreamingResponse,
    # Not a problem+json body, so the 206 is declared here.
    responses={
        status.HTTP_200_OK: binary_openapi_response(_BACKUP_MEDIA_TYPE),
        status.HTTP_206_PARTIAL_CONTENT: {
            "description": "The requested byte range of the archive",
            "content": {_BACKUP_MEDIA_TYPE: {}},
        },
    },
)
@router.head(
    _DOWNLOAD_PATH,
    response_class=StreamingResponse,
    responses={status.HTTP_200_OK: binary_openapi_response(_BACKUP_MEDIA_TYPE)},
)
async def download_backup(
    request: Request,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    backup_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(require_download_access(Permission("backup:read"), _grant_resource)),
    ],
    use_case: Annotated[DownloadBackup, Depends(get_download_backup)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> StreamingResponse:
    """Stream a backup archive in its native ``tar.gz`` format (backup:read).

    No recompression: the exact stored bytes stream out with a ``.tar.gz``
    attachment. An unknown / cross-community backup is 404 (no existence signal).

    The response declares the archive's exact size as ``Content-Length``, so a
    client can show download progress and refuse an over-cap archive up front.

    **Resumable**: the response declares ``Accept-Ranges: bytes`` and an ``ETag``, and a
    single ``Range`` request is served as ``206`` over a ranged read of the stored bytes
    — a multi-GB archive is never re-read from the start to serve its tail. An
    interrupted transfer therefore resumes instead of restarting.

    The caller authenticates with the usual Bearer access token, or — for a browser that
    cannot set a header on a plain navigation — with a short-lived ``?grant=`` minted by
    ``POST .../download-grant``. Redeeming a grant also sets an httpOnly download
    cookie, which is what authenticates the browser's retry once the grant's own short
    window has closed. Whichever credential arrives, the same ``backup:read`` gate
    decides and the response body is identical.

    **Probe**: a ``HEAD`` answers with the ``GET``'s status and headers and no body, so
    a client learns the size and that resumption is offered without starting a transfer.
    It is the same endpoint behind the same gate; only the archive stream and the audit
    record are skipped.
    """

    try:
        # Resolve the backup row ONCE, then read its size. Both the
        # size probe and the stream below read the same immutable ``storage_ref``
        # off this row, so it is loaded a single time while the status is still
        # choosable and carried to both — never re-read per operation.
        backup = await use_case.resolve(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            backup_id=BackupId(backup_id),
        )
        size_bytes = await use_case.archive_size(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            backup=backup,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except BackupNotFoundError as exc:
        raise _not_found() from exc
    except BackupStorageUnavailableError as exc:
        # The size probe runs before any byte is on the wire, so a store outage here
        # can still choose the status: 503 the client retries. An
        # outage that only strikes mid-stream cannot — the status is already
        # committed — and stays the short body the route's byte count already fails.
        raise _service_unavailable("storage_unavailable") from exc
    etag = _archive_etag(backup_id, size_bytes)
    if request.method == "HEAD":
        # Returning before the open is what the probe is for: it
        # must not make the store locate the archive — nor, on the filesystem
        # backend, hold a descriptor to it — for a caller that asked for no bytes.
        #
        # Range is not consulted: RFC 9110 Section 14.2 requires a server to
        # ignore it on any method whose range handling is not defined, and GET is
        # the only method for which it is. So the probe is always answered over
        # the whole archive, including where a GET would have answered 416.
        return head_response(
            media_type=_BACKUP_MEDIA_TYPE,
            headers=_download_headers(backup_id, declared=size_bytes, etag=etag),
        )
    served = _served_range(request, size_bytes, etag)
    try:
        stream = use_case.archive_stream(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            backup=backup,
            byte_range=served,
        )
        # Begin the stream here, so the archive is located while the status can
        # still be chosen. The size probe and the stream resolve the
        # archive independently against the store, and the stream resolves it on its
        # FIRST iteration — the open stays inside the generator so a stream that is
        # never consumed holds no descriptor — while Starlette
        # writes the status and Content-Length before it touches the body iterator. So a
        # delete landing after the probe is a plain 404, not a 200 declaring a length
        # the body cannot deliver. Past that first read the filesystem backend is
        # serving an open descriptor, which a later unlink cannot shorten, so the
        # declared length and the body agree.
        stream = await started(stream)
    except BackupNotFoundError as exc:
        # Deleted between the size read and the open: the archive is removed before
        # the row (archive-first), so the store miss surfaces on the
        # stream's first iteration — still nothing on the wire.
        raise _not_found() from exc
    except BackupStorageUnavailableError as exc:
        # The open reaches the store too, before any byte is on the wire, so an outage
        # that begins after the size probe can still choose the same retryable 503 that
        # probe answers with.
        raise _service_unavailable("storage_unavailable") from exc
    # Only the GET reaches here, and deliberately so: a HEAD returned above
    # unrecorded. A metadata probe is not a download, and recording
    # one identically would inflate the backup:download count.
    try:
        await _record(
            recorder, ops.BACKUP_DOWNLOAD, authorized, community_id, backup_id
        )
    except BaseException:
        # No response will consume the stream now, and a begun stream holds what
        # it opened — a store client or a descriptor. Close it here rather than
        # leave it to be collected.
        await aclose_stream(stream)
        raise
    # The declared value is the archive size from the store, or — for a 206 — the
    # requested range's length; either way it equals the streamed byte count, and
    # a length that disagrees corrupts or hangs the response over HTTP/2.
    declared = size_bytes if served is None else served.length
    headers = _download_headers(backup_id, declared=declared, etag=etag)
    if served is not None:
        headers["Content-Range"] = f"bytes {served.start}-{served.end}/{size_bytes}"
    # Fail the response if the body ends below the declared length.
    # The object backend's length comes from a HEAD and its bytes from a separate GET,
    # so a store serving fewer bytes than it reported ends the body cleanly short, with
    # no exception to notice it by. Counting names the mismatch with both numbers,
    # rather than leaving it to whichever HTTP layer is underneath. A partial response
    # is guarded the same way, against the range's length.
    #
    # The closing response closes the stream, and the client or descriptor it
    # holds, on every way out, a client that goes away mid-download included.
    return ClosingStreamingResponse(
        counted(stream, declared),
        status_code=(
            status.HTTP_200_OK if served is None else status.HTTP_206_PARTIAL_CONTENT
        ),
        media_type=_BACKUP_MEDIA_TYPE,
        headers=headers,
    )


@router.post(
    "/communities/{community_id}/servers/{server_id}/backups/{backup_id}/download-grant",
)
async def issue_backup_download_grant(
    request: Request,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    backup_id: uuid.UUID,
    response: Response,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("backup:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[DownloadBackup, Depends(get_download_backup)],
    tokens: Annotated[TokenService, Depends(get_token_service)],
) -> BackupDownloadGrantResponse:
    """Mint a self-authenticating download URL for one backup (backup:read).

    A multi-GB archive cannot be buffered into a Blob just to attach a Bearer
    header, so the browser needs a URL that authenticates itself. The grant is
    bound to this exact community/server/backup triple and to the caller, expires
    in ``auth.token.download_grant_ttl_seconds``, and proves identity only — the
    download re-runs the full ``backup:read`` gate on redemption.

    The URL is relative because the Web UI is same-origin by design
    (WEBUI_SPEC.md Section 7.7).

    The pre-flight is the download's own: the row lookup, then the archive's size
    from the store, the stat or HEAD the download's ``HEAD`` probe makes.
    So an unknown / cross-server backup is 404 (no existence signal), as is
    a row whose archive is missing, and a store outage is 503
    ``storage_unavailable``; none of them gets a grant. The Web UI mints first, so
    a grant for a download that cannot succeed would have the browser save the
    download's ``problem+json`` under the archive's filename.

    Nothing is audited here: bytes leave the system at redemption, which records
    ``backup:download`` with this same subject as actor.
    """

    try:
        backup = await use_case.resolve(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            backup_id=BackupId(backup_id),
        )
        await use_case.archive_size(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            backup=backup,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except BackupNotFoundError as exc:
        raise _not_found() from exc
    except BackupStorageUnavailableError as exc:
        raise _service_unavailable("storage_unavailable") from exc

    grant = tokens.issue_download_grant(
        IdentityUserId(authorized.user_id.value), _grant_resource(request)
    )
    # The body hands back a credential-bearing URL, so no cache may keep it.
    response.headers["Cache-Control"] = "no-store"
    return BackupDownloadGrantResponse(
        download_url=(
            f"/api/communities/{community_id}/servers/{server_id}"
            f"/backups/{backup_id}/download?grant={quote(grant.token, safe='')}"
        ),
        expires_at=grant.expires_at,
    )


# The upload's multipart form, under the component name FastAPI
# gave it.
class _BackupUploadForm(BaseModel):
    model_config = ConfigDict(
        title=(
            "Body_upload_backup_api_communities__community_id__servers__server_id__"
            "backups_upload_post"
        )
    )

    file: FormFile


@router.post(
    "/communities/{community_id}/servers/{server_id}/backups/upload",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=upload_form_openapi(_BackupUploadForm),
)
@request_body_limit(
    MAX_BACKUP_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES, reason="too_large", upload=True
)
async def upload_backup(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    request: Request,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("backup:create"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[UploadBackup, Depends(get_upload_backup)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    admission: Annotated[ArchiveUploadAdmission, Depends(get_archive_upload_admission)],
) -> BackupResponse:
    """Upload an off-host backup archive as a new restorable backup (backup:create).

    The use case reads the multipart part where it was spooled, a chunk at a time and
    off the event loop: it validates the archive (opens + traversal-safe entries), then
    stores it. An archive over 8 GiB plus 8 MiB is 413 ``too_large``: no backup the
    platform writes is larger. A non-archive / unsafe member is 422 ``invalid_archive``,
    whose ``detail`` names the refusal (for a member, its name and the reason; a name
    over 256 characters is cut to its first 256 and marked ``…(truncated, N chars)``);
    an over-cap archive is 413. An archive of more than 1,000,000 members, files and
    directories, is ``invalid_archive``: no backup the platform writes holds more. The
    archive is read to its gzip end, so a damaged one is ``invalid_archive`` too: a
    header past the first that does not read, no end-of-archive marker, anything but
    zeros past it, a gzip CRC32 or ISIZE that does not match, or bytes after the gzip
    stream that are neither another gzip member nor zero padding. So are more than
    10,000 gzip members, and a gzip member header whose CRC does not match or that sets
    a reserved flag bit. So are a sparse member whose map reaches past its stored data,
    which would make the reader seek back, or has more than 10,000 regions, a chain of
    extended headers too long for the reader, and a walk over the header limits, whose
    ``detail`` names the limit: more than 1 MiB of headers before a member, extended
    headers included, or members that hold more than 32 PAX records each, global ones
    included, or more than 8 Mi characters of names, link names and PAX records plus 16
    Ki a member, or more than 1,000,000 GNU sparse regions in all, the limits restore
    holds a backup to.

    **No directory may stand at the root ``server.properties`` path.** A restore
    republishes the archive's members verbatim as the working set, so a member named
    ``server.properties/…`` would stand that name as a directory, which the platform's
    own writes cannot survive. It is refused here, before the archive is stored, as 422
    ``platform_managed_path`` — the same answer the files-API doors give. Only the ROOT
    name is guarded: a nested ``backups/server.properties/…`` member is ordinary user
    data. A root ``server.properties`` file over 4 MiB, the most the Worker reads at
    start, is 422 ``invalid_archive``, which a restore would refuse too.

    **The generation marker's name is reserved.** A member at a root name starting
    ``.mcsd_generation`` — the Worker's generation marker — or under one is 422
    ``reserved_name``, refused before the archive is stored. A same-named member deeper
    in the tree is ordinary user data.

    **The member-name rule.** A member more than 128 directory levels deep (the root is
    level 0 and only directories count), with a component past 255 bytes in UTF-8 or
    with a path past 847 bytes is 422 ``invalid_archive``, refused before the archive is
    stored; its ``detail`` names the member and the reason (``path_too_deep``,
    ``name_too_long`` or ``path_too_long``). The characters the files-API writes refuse
    are not refused here: a backup the platform wrote of names a running server created
    uploads again.

    **A path is a file or a directory, never both.** An archive with a file member and
    another member at its path or below it, in either order, is 422 ``invalid_archive``,
    refused before it is stored: no restore can hold both. Its ``detail`` names the
    path.

    **Only a few archive uploads at a time.** This route, the files upload's extract,
    the server import and the creation from a modpack validate on one small pool of two
    threads, and admit at most four archive uploads at a time between them. One past
    that is 503 ``upload_busy``, refused before its archive is read, with nothing
    stored; sending it again shortly is the remedy. Once its body is read, an upload
    whose client disconnects still runs to its end and is stored.
    """

    form = uploaded_form(request, _BackupUploadForm)
    try:
        with admission.slot():
            backup = await use_case(
                community_id=CommunityId(community_id),
                server_id=ServerId(server_id),
                content=form.file.file,
                created_by=authorized.user_id.value,
            )
    except UploadBusyError as exc:
        raise _service_unavailable("upload_busy") from exc
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except FileTooLargeError as exc:
        raise _too_large() from exc
    except InvalidBackupArchiveError as exc:
        # The refusal rides as the RFC 9457 ``detail`` so the
        # operator can find the member to fix. Every message is built only from
        # the upload's own member names and fixed reasons, never a server path.
        raise problem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_archive",
            extensions={"detail": str(exc)},
        ) from exc
    except InvalidFilePathError as exc:
        # A member refused by PATH rather than by archive structure: one that would
        # stand a directory at the root server.properties name on restore.
        # exc.reason carries platform_managed_path, so the Web UI's switch
        # on ``reason`` sees the same contract here as on the files-API doors.
        raise _unprocessable(exc.reason) from exc
    except ServerBusyError as exc:
        # A concurrent lifecycle op held the per-server lock past the acquire
        # budget: a transient 409 the caller retries.
        raise _conflict("server_busy") from exc
    except BackupStorageUnavailableError as exc:
        # The archive validated but the store could not take the write:
        # a transient backend fault, so 503 tells the client the upload is
        # worth retrying unchanged. The other upload failures here are verdicts
        # about the submitted body and stay 4xx.
        raise _service_unavailable("storage_unavailable") from exc
    await _record(
        recorder, ops.BACKUP_UPLOAD, authorized, community_id, backup.id.value
    )
    return BackupResponse.from_backup(backup)


@router.get(
    "/communities/{community_id}/servers/{server_id}/backups/statistics",
)
async def server_backup_statistics(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("backup:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ServerBackupStatistics, Depends(get_server_backup_statistics)],
) -> BackupStatisticsResponse:
    """A server's backup usage: count, bytes, newest/oldest (backup:read)."""

    try:
        stats = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except BackupStorageUnavailableError as exc:
        # Statistics shares the listing's backfill, so it shares its answer.
        raise _service_unavailable("storage_unavailable") from exc
    return BackupStatisticsResponse.from_stats(stats)


@router.get("/backups/statistics", dependencies=[Depends(require_platform_admin)])
async def global_backup_statistics(
    use_case: Annotated[GlobalBackupStatistics, Depends(get_global_backup_statistics)],
) -> BackupStatisticsResponse:
    """Platform-wide backup usage (platform-admin axis).

    The smallest honest global shape: total count, summed known bytes, the
    NULL-size (unknown) count, and the newest/oldest timestamps across the whole
    platform. Gated by the platform-admin flag (non-admin -> 403), like /workers.
    """

    stats = await use_case()
    return BackupStatisticsResponse.from_stats(stats)


@router.get("/storage/capacity", dependencies=[Depends(require_platform_admin)])
async def store_capacity(
    capacity: Annotated[StoreCapacity, Depends(get_store_capacity)],
) -> StoreCapacityResponse:
    """The store's capacity for the admin Overview (platform-admin axis).

    Answers from the reading the lifespan's watch took last, so it never waits
    on the store and never fails for want of a reading: that is ``unknown``.
    """

    current = capacity.status()
    return StoreCapacityResponse(
        level=current.level,
        probe=current.probe,
        total_bytes=current.total_bytes,
        free_bytes=current.free_bytes,
        measured_at=current.measured_at,
        warn_below_percent=WARN_BELOW_PERCENT,
        refuse_below_percent=REFUSE_BELOW_PERCENT,
    )


def _download_headers(
    backup_id: uuid.UUID, *, declared: int, etag: str
) -> dict[str, str]:
    """The archive download's headers, shared by the GET and its HEAD probe.

    One source for both, so a probe cannot come to answer with a different header
    set than the download it is probing.

    Starlette populates no ``Content-Length`` for a streaming body, so without the
    explicit header the response would be chunked.
    """

    return {
        "Content-Disposition": content_disposition(f"{backup_id}.tar.gz"),
        "Content-Length": str(declared),
        "Cache-Control": "no-store",
        "Accept-Ranges": "bytes",
        "ETag": etag,
    }


def _archive_etag(backup_id: uuid.UUID, size_bytes: int) -> str:
    """A strong entity-tag for one backup archive.

    ``If-Range`` is compared with the strong function (RFC 9110 Section 13.1.5),
    so a weak validator would make every resume fall back to a full transfer —
    the tag has to be strong to be worth sending. Neither backend can supply one
    for free: an S3 multipart object's ETag is not the content's MD5 (it is a
    digest of the part digests, so it changes with the part layout and says
    nothing about the bytes), and the filesystem has no ETag at all. Hashing a
    multi-GB archive on every request is out of the question.

    So the tag is derived from what already identifies the bytes: the backup id
    and the archive's byte count. A backup's archive is written once under a
    ref generated for that row and is never rewritten — create, upload, and
    restore all leave it immutable (STORAGE.md Section 3.3) — so a given id
    denotes exactly one sequence of bytes for its lifetime, and the length is a
    second, independent term. This is at least as strong as the mtime-size tag
    nginx serves static files with, and it is identical on both backends.
    """

    return f'"{backup_id.hex}-{size_bytes:x}"'


def _served_range(request: Request, size_bytes: int, etag: str) -> ByteRange | None:
    """Resolve the request's ``Range`` against the archive, honouring ``If-Range``.

    Returns ``None`` to serve the whole archive (no usable range, or an
    ``If-Range`` naming a different representation) and raises a 416 carrying
    ``Content-Range: bytes */<size>`` when the range cannot be satisfied.

    ``If-Range`` is compared verbatim: our tag is strong, so a weak tag or an
    HTTP-date (we publish no ``Last-Modified``) never matches and the client
    gets the current archive whole rather than two spliced representations.
    """

    if_range = request.headers.get("if-range")
    if if_range is not None and if_range != etag:
        return None
    try:
        return parse_byte_range(request.headers.get("range"), size=size_bytes)
    except RangeNotSatisfiableError as exc:
        raise problem(
            status.HTTP_416_RANGE_NOT_SATISFIABLE,
            "range_not_satisfiable",
            headers={"Content-Range": f"bytes */{size_bytes}"},
        ) from exc


async def _record(
    recorder: AuditRecorder,
    operation: str,
    authorized: AuthUser,
    community_id: uuid.UUID,
    target_id: uuid.UUID,
    *,
    target_type: str = ops.TARGET_BACKUP,
) -> None:
    """Record a successful backup operation (FR-AUD-1), fire-after-commit.

    Most operations target the backup; the retention policy writes
    target the server the policy hangs on.
    """

    await recorder.record(
        AuditEvent(
            operation=operation,
            outcome=Outcome.SUCCESS,
            actor_id=authorized.user_id.value,
            community_id=community_id,
            target_type=target_type,
            target_id=target_id,
        )
    )


async def _record_failure(
    recorder: AuditRecorder,
    operation: str,
    outcome: Outcome,
    authorized: AuthUser,
    community_id: uuid.UUID,
    target_id: uuid.UUID,
    *,
    target_type: str = ops.TARGET_SERVER,
) -> None:
    """Record a failed privileged backup operation (FR-AUD-1).

    A refused attempt (``DENIED`` — server unsettled / not stopped / dispatch
    refused) or a transient fleet failure (``ERROR`` — worker unreachable). A
    create failure has no backup id yet, so it targets the server; a restore
    failure targets the backup.
    """

    await recorder.record(
        AuditEvent(
            operation=operation,
            outcome=outcome,
            actor_id=authorized.user_id.value,
            community_id=community_id,
            target_type=target_type,
            target_id=target_id,
        )
    )


def _log_force_restore(
    authorized: AuthUser,
    server_id: uuid.UUID,
    backup_id: uuid.UUID,
    corrupt_count: int,
) -> None:
    _logger.warning(
        "backup force-restore: operator %s published known-corrupt backup %s "
        "for server %s (%d corrupt region file(s))",
        authorized.user_id.value,
        backup_id,
        server_id,
        corrupt_count,
    )


async def _record_post_publication_failure(
    recorder: AuditRecorder,
    authorized: AuthUser,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    backup_id: uuid.UUID,
    *,
    forced_corrupt_count: int,
) -> None:
    """Audit a restore that published, then failed a follow-up step.

    A forced corrupt backup is published whatever failed after it, so who forced
    it is recorded under ``backup:force_restore``; any other restore
    under ``backup:restore``. Either way the outcome is the request's ``error``.
    """

    operation = ops.BACKUP_RESTORE
    if forced_corrupt_count > 0:
        _log_force_restore(authorized, server_id, backup_id, forced_corrupt_count)
        operation = ops.BACKUP_FORCE_RESTORE
    await _record_failure(
        recorder,
        operation,
        Outcome.ERROR,
        authorized,
        community_id,
        backup_id,
        target_type=ops.TARGET_BACKUP,
    )


def _service_unavailable(reason: str) -> ProblemException:
    return problem(status.HTTP_503_SERVICE_UNAVAILABLE, reason)


def _integrity_error(reason: str) -> ProblemException:
    # A structurally corrupt working set is a server-side data fault, not a client
    # error: a 500 with a machine-readable reason, not a 4xx.
    return problem(status.HTTP_500_INTERNAL_SERVER_ERROR, reason)


def _conflict(reason: str) -> ProblemException:
    return problem(status.HTTP_409_CONFLICT, reason)


def _not_found() -> ProblemException:
    # Keep the no-existence-signal posture (REQUIREMENTS.md Section 6.4): a
    # server/backup outside this community 404s the same as a wholly unknown one.
    return problem(status.HTTP_404_NOT_FOUND, "not_found")


def _too_large() -> ProblemException:
    return problem(status.HTTP_413_CONTENT_TOO_LARGE, "too_large")


def _unprocessable(reason: str) -> ProblemException:
    return problem(status.HTTP_422_UNPROCESSABLE_CONTENT, reason)
