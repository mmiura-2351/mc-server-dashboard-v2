"""HTTP edge for server CRUD (Section 6.5).

Routes live under ``/communities/{community_id}/servers`` (+ ``/{server_id}``),
keeping ``community_id`` as the path param ``require_permission`` reads. Create and
list are gated by the *community-level* ``server:create`` / ``server:read``; read,
update, and delete are *per-resource* (``resource_type='server'``,
``resource_id_param='server_id'``) so a resource grant on one server opens exactly
that server (FR-AUTHZ-2) — a member with only a grant on server X cannot reach
server Y. (List stays community-level: a grant on a single server does not grant
listing the whole community's servers.)

The platform-admin cleanup routes (issue #3275) live here too, under
``/admin/communities/{community_id}/servers``: list, stop and delete, gated by the
platform-admin flag rather than by membership. They run the same ``ListServers``,
``StopServer`` and ``DeleteServer`` as the member routes, through the same error
translation, but answer only :class:`AdminServerResponse` (what a stop and a
delete need) and record their own audit codes. Beside them, the clear of a torn
working set's mark (issue #3204) has no member route, and neither has the count of the
servers observed running in every community (``/admin/servers/statistics``, issue
#4805). Every other server route stays membership-scoped for a platform admin
(docs/app/SECURITY.md Section 7).

The router is thin: it resolves use cases via dependency injection, runs them, and
serialises the result. Domain errors are translated to HTTP codes here.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder

# ``Permission`` is community-context-owned (the catalog lives there); the servers
# routes reference the ``server:*`` codes through it, as the community routes do.
from mc_server_dashboard_api.community.domain.permission_checker import (
    PermissionChecker,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    Permission,
    ResourceRef,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityId as AuthzCommunityId,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    UserId as CommunityUserId,
)
from mc_server_dashboard_api.config import Settings
from mc_server_dashboard_api.dependencies import (
    DeferredAuthz,
    get_archive_upload_admission,
    get_audit_recorder,
    get_bedrock_joinability,
    get_clear_torn_working_set,
    get_count_running_servers,
    get_create_server,
    get_delete_server,
    get_enabled_backup_schedules,
    get_export_server,
    get_import_server,
    get_list_game_sessions,
    get_list_servers,
    get_permission_checker,
    get_read_server,
    get_read_server_worker,
    get_release_held_server,
    get_resolve_server_export,
    get_restart_server,
    get_send_server_command,
    get_set_server_worker,
    get_settings,
    get_start_server,
    get_stop_server,
    get_token_service,
    get_update_server,
    path_uuid,
    require_deferred_authz,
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
from mc_server_dashboard_api.http_offset import QueryOffset
from mc_server_dashboard_api.http_problem import (
    INSUFFICIENT_STORAGE_REASON,
    ProblemException,
    problem,
)
from mc_server_dashboard_api.http_streaming import (
    ClosingStreamingResponse,
    aclose_stream,
    started,
)
from mc_server_dashboard_api.http_upload import (
    FormFile,
    upload_form_openapi,
    uploaded_form,
)
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.identity.domain.token_service import TokenService
from mc_server_dashboard_api.identity.domain.value_objects import (
    UserId as IdentityUserId,
)
from mc_server_dashboard_api.servers.api.console_line import ConsoleLine
from mc_server_dashboard_api.servers.api.server_assigned import server_assigned
from mc_server_dashboard_api.servers.application.archive_validation import (
    ArchiveUploadAdmission,
)
from mc_server_dashboard_api.servers.application.command_dispatch import (
    WORKER_UNAVAILABLE_REASON,
)
from mc_server_dashboard_api.servers.application.export_import import (
    MAX_IMPORT_UPLOAD_BYTES,
    ExportServer,
    ImportServer,
    ResolveServerExport,
    export_download_grant_resource,
)
from mc_server_dashboard_api.servers.application.game_sessions import ListGameSessions
from mc_server_dashboard_api.servers.application.lifecycle import (
    RestartServer,
    SendServerCommand,
    StartServer,
    StopServer,
)
from mc_server_dashboard_api.servers.application.manage_server import (
    BedrockJoinability,
    CountRunningServers,
    CreateServer,
    DeleteServer,
    EnabledBackupSchedules,
    ListServers,
    ReadServer,
    UpdateServer,
)
from mc_server_dashboard_api.servers.application.release_held_server import (
    ReleaseHeldServer,
)
from mc_server_dashboard_api.servers.application.server_worker import (
    ReadServerWorker,
    SetServerWorker,
)
from mc_server_dashboard_api.servers.application.torn_working_set import (
    ClearTornWorkingSet,
)
from mc_server_dashboard_api.servers.domain.config_bounds import (
    ConfigInvalidShapeError,
    ConfigNullValueError,
    ConfigTooLargeError,
    validate_config,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    HeldServerWorkerNotConnectedError,
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.cpu_allocation import (
    cpu_allocation_from_config,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    BackupStorageUnavailableError,
    CommandDispatchError,
    CommunityNotFoundError,
    EulaNotAcceptedError,
    ExportMetadataTooLargeError,
    ExportTooLargeError,
    ExportTooManyFilesError,
    ExportTooManySchedulesError,
    FileTooLargeError,
    FinalSnapshotRefusedError,
    ImportSourceError,
    InsufficientStorageError,
    InvalidCpuAllocationError,
    InvalidExportMetadataError,
    InvalidFilePathError,
    InvalidLifecycleTransitionError,
    InvalidMemoryLimitError,
    InvalidServerNameError,
    InvalidSlugError,
    InvalidSnapshotIntervalError,
    LaunchFileIsADirectoryError,
    LifecycleLockLostError,
    LifecycleTransitionConflictError,
    NoEligibleWorkerError,
    PermissionDeniedError,
    PinnedWorkerUnavailableError,
    PlatformManagedKeyError,
    PortAlreadyTakenError,
    PortOutOfRangeError,
    PortRangeExhaustedError,
    RetiredConfigKeyError,
    ServerAssignedError,
    ServerBusyError,
    ServerCreationIncompleteError,
    ServerDeleteIncompleteError,
    ServerFileNotFoundError,
    ServerFileStorageUnavailableError,
    ServerFilesUnsettledError,
    ServerNameAlreadyExistsError,
    ServerNotFoundError,
    ServerNotRunningError,
    ServerNotStoppedError,
    ServerPartlyDeletedError,
    ServerPropertiesMissingError,
    SlugAlreadyTakenError,
    SlugExhaustedError,
    SnapshotUploadInFlightError,
    UnknownServerTypeError,
    UnnamableImportMemberError,
    UnreadableArchiveError,
    UnsupportedEditionError,
    UploadBusyError,
    WorkerNotYetReconnectedError,
    WorkingSetSeedFailedError,
    WorkingSetTornError,
)
from mc_server_dashboard_api.servers.domain.game_session import GameSession
from mc_server_dashboard_api.servers.domain.jar_provisioner import JarProvisioningError
from mc_server_dashboard_api.servers.domain.memory_limit import (
    MEMORY_LIMIT_CONFIG_KEY,
    memory_limit_from_config,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
    ServerName,
    WorkerId,
)
from mc_server_dashboard_api.servers.domain.version_validator import (
    CatalogUnavailableError,
    UnsupportedServerTypeError,
)
from mc_server_dashboard_api.servers.domain.version_validator import (
    UnknownVersionError as CatalogUnknownVersionError,
)

router = APIRouter(route_class=RequestBodyLimitRoute)

_SERVER_RESOURCE_TYPE = "server"

# A whole-server export is a streamed zip; the HEAD probe declares the same type.
_EXPORT_MEDIA_TYPE = "application/zip"

# Named once because two decorators register it: Starlette does not synthesize
# HEAD from a GET route, so the probe has to be declared (issue #2383). Both
# registrations point at the same endpoint function, so the gate, the headers and
# the error mapping cannot drift apart between the two methods.
_EXPORT_PATH = "/communities/{community_id}/servers/{server_id}/export"


def _export_grant_resource(request: Request) -> str:
    """Bind an export download grant to the request's community/server pair."""

    return export_download_grant_resource(
        path_uuid(request, "community_id"), path_uuid(request, "server_id")
    )


class CreateServerRequest(BaseModel):
    name: str = Field(min_length=1)
    mc_edition: str = Field(min_length=1)
    mc_version: str = Field(min_length=1)
    server_type: str = Field(min_length=1)
    # Typed ``Any`` (not ``dict``) so a non-object top level reaches
    # ``validate_config`` and yields the typed ``config_invalid_shape`` 422 rather
    # than Pydantic's generic validation error.
    config: Any = Field(default_factory=dict)
    # Explicit EULA consent (issue #198). When true, create seeds ``eula.txt`` with
    # ``eula=true`` into the server's initial working set so the first start does
    # not crash on Mojang's default ``eula=false``. Default false keeps today's
    # create behavior (no eula.txt; first start crashes and is repairable).
    accept_eula: bool = False
    # Optional explicit game port (issue #243). Omitted (None) lets create assign
    # the lowest free in-range port; supplied, it is validated against the range
    # (422 out of range) and the taken set (409 taken). Schema bounds it to a valid
    # TCP port so a wildly invalid value is a 422 at parse time.
    game_port: int | None = Field(default=None, gt=0, le=65535)
    # Optional explicit slug (issue #981). Omitted/blank lets create auto-generate a
    # 6-char random slug; supplied, it is validated (422 invalid/reserved) and
    # checked for global uniqueness (409 taken). Blank string is treated as omitted.
    slug: str | None = None
    # Top-level convenience alias for ``config['memory_limit_mb']`` (issue #1849).
    # The response surfaces the value at the top level, so the request accepts it
    # the same way. When set, the value is merged into ``config`` before the use
    # case runs; 422 ``memory_limit_conflict`` when both carry different values.
    memory_limit_mb: int | None = None


class UpdateServerRequest(BaseModel):
    name: str | None = None
    config: Any = None
    # Optional new game port (issue #311). Omitted (None) leaves the port
    # unchanged; supplied, it is validated against the range (422 out of range)
    # and the taken set (409 taken), at rest only, and rewritten into
    # server.properties. Schema-bounded to a valid TCP port so a wildly invalid
    # value is a 422 at parse time.
    game_port: int | None = Field(default=None, gt=0, le=65535)
    # Optional slug rename (issue #955). Omitted (None) leaves the slug unchanged;
    # supplied, it is validated (422 invalid/reserved) and checked for global
    # uniqueness (409 taken). The rename is allowed regardless of run state (the
    # at-rest gate was removed in PR #966); released slugs are immediately reusable
    # (owner decision, RELAY.md Section 16).
    slug: str | None = None
    # Top-level convenience alias for ``config['memory_limit_mb']`` (issue #2148).
    # Merged into ``config`` when the key is absent; 422 ``memory_limit_conflict``
    # when both carry different values. Requires ``config`` to be present — the
    # update path does wholesale config replacement, so alias-only would wipe
    # every other key; 422 ``memory_limit_requires_config`` when ``config`` is
    # omitted.
    memory_limit_mb: int | None = None


class ServerWorkerBody(BaseModel):
    """The Worker the server is pinned to, or ``null`` for automatic (#4096).

    The key is required: ``null`` is a choice, automatic placement, so a body
    that leaves it out is a 422 rather than a clear.
    """

    worker_id: uuid.UUID | None


class ServerCommandRequest(BaseModel):
    line: ConsoleLine = Field(min_length=1)


class ServerCommandResponse(BaseModel):
    output: str


@dataclass(frozen=True)
class JoinHostnameConfig:
    """Relay config needed to build a server's ``join_hostname`` (issue #956).

    ``<slug>.<base_domain>`` when the relay is enabled, else ``None`` — the UI's
    display switch (RELAY.md Section 15). Resolved from the ``[relay]`` settings at
    the edge so the response builder stays free of the config loader.

    ``bedrock_enabled`` (issue #1541) carries the deployment's Bedrock capability
    flag; with the relay on it switches the ``bedrock_address`` / ``bedrock_port``
    response fields.
    """

    enabled: bool
    base_domain: str | None
    bedrock_enabled: bool = False

    def for_slug(self, slug: str) -> str | None:
        if not self.enabled or not self.base_domain:
            return None
        return f"{slug}.{self.base_domain}"

    def bedrock_address(self) -> str | None:
        """The Bedrock join address: the bare base domain, or ``None`` (#1541).

        No slug prefix — RakNet carries no hostname on the wire, so the relay
        routes Bedrock by destination UDP port, not hostname (epic #1540): every
        Bedrock-enabled server shares the base domain and differs only in
        ``bedrock_port``. ``None`` when the deployment gate (relay enabled AND
        Bedrock capability) is off.
        """

        if not self.enabled or not self.bedrock_enabled or not self.base_domain:
            return None
        return self.base_domain


def get_join_hostname_config(
    settings: Annotated[Settings, Depends(get_settings)],
) -> JoinHostnameConfig:
    """Resolve the relay ``join_hostname`` config from settings (issue #956)."""

    return JoinHostnameConfig(
        enabled=settings.relay.enabled,
        base_domain=settings.relay.base_domain,
        bedrock_enabled=settings.relay.bedrock_enabled,
    )


class MissingRegionDirectoryResponse(BaseModel):
    """The lost region files of one region directory (issue #900)."""

    directory: str
    missing: list[str]


class WorkingSetConditionResponse(BaseModel):
    """The snapshot last refused for the server's working set (issue #900).

    ``working_set_incomplete`` carries the body of the data plane's ``422``
    (STORAGE.md Section 4.5): ``directories`` names the lost region files, both
    lists capped by the data plane, and ``truncated`` says a cap dropped some.
    ``working_set_corrupt`` names no files, so those three are ``None``.
    """

    reason: str
    affected_count: int | None
    directories: list[MissingRegionDirectoryResponse] | None
    truncated: bool | None


class ServerResponse(BaseModel):
    """Public view of a server (DATABASE.md Section 7)."""

    id: str
    community_id: str
    name: str
    mc_edition: str
    mc_version: str
    server_type: str
    config: dict[str, Any]
    # The per-server memory limit in mebibytes (#705), surfaced as a typed field
    # for clients that should not parse the reserved config key themselves. It is
    # derived from ``config['memory_limit_mb']`` (None when unset: the server then
    # runs under the operator's ``memory_limit.max_mb`` when set, #4772); the full
    # blob still carries the raw key for round-tripping.
    memory_limit_mb: int | None
    # The per-server CPU allocation in millicores (#722; 1000 = one core), surfaced
    # as a typed field for clients that should not parse the reserved config key
    # themselves. It is derived from ``config['cpu_millis']`` (None when unset); the
    # full blob still carries the raw key for round-tripping. A soft relative share,
    # not a hard cap (owner decision).
    cpu_millis: int | None
    game_port: int | None
    # The relay slug (issue #955): auto-assigned at create, renameable via PATCH.
    slug: str
    # The player join hostname ``<slug>.<base_domain>`` when the relay is enabled,
    # else ``None`` — the UI's display switch (issue #956, RELAY.md Section 15).
    join_hostname: str | None
    # The Bedrock join surface (issue #1541): the relay base domain (no slug —
    # Bedrock routes by port, not hostname) and the server's public UDP port.
    # Both are set only when the deployment's Bedrock gate is on (relay enabled +
    # Bedrock capability) AND the server holds a port (Geyser installed) AND at
    # least one Geyser copy on the server is enabled (issue #1555 — a disabled
    # Geyser keeps the port allocated but is not listening); both ``None``
    # otherwise, so non-None is the UI's "Bedrock joinable" switch.
    bedrock_address: str | None
    bedrock_port: int | None
    desired_state: str
    observed_state: str
    observed_at: UtcDatetime | None
    assigned_worker_id: str | None
    # The last crash's reason (``forge_install_failed`` /
    # ``forge_install_out_of_memory`` / ``forge_install_java_incompatible`` /
    # ``java_incompatible`` / ``out_of_memory``) and the Worker's detail
    # (issue #3281). Both are ``None`` unless the
    # server reads ``crashed``; the reason is ``None`` for an unclassified
    # crash too. ``crash_not_restarted`` says the reconciler leaves the crash
    # alone, as the next attempt fails the same way
    # (``Server.crash_not_restarted``); it is ``False`` under a stopped intent,
    # which is owed no restart.
    crash_reason: str | None
    crash_detail: str | None
    crash_not_restarted: bool
    # Why the assigned Worker refused the stop's final snapshot (issue #4054):
    # ``busy`` / ``unavailable`` while a stop holds its Worker for that reason,
    # ``None`` otherwise. Required, so a client reads ``None`` as "not held"
    # rather than "not reported" (issue #4057).
    final_snapshot_refusal: str | None
    # How the final snapshot of the last stop failed (issue #3977), and the Worker
    # that still holds the working set: both ``None`` unless that stop was
    # released without it. The reason is the status the Worker answered, or
    # ``not_sent`` / ``not_connected`` where no Worker answered. A stop still
    # held whose final snapshot keeps meeting a session end reads
    # ``session_ended`` (issue #4007).
    final_snapshot_failure: str | None
    final_snapshot_failed_worker_id: str | None
    # The snapshot last refused for the server's working set (issue #900),
    # ``None`` once a publish commits.
    working_set_condition: WorkingSetConditionResponse | None
    # Whether the server's create seed or import has yet to finish (issue
    # #4065): ``True`` while the creation runs, and for good once it failed or
    # was interrupted, when a start is refused ``creation_incomplete``.
    creation_incomplete: bool
    # The Worker that holds the server's working set torn (issue #3204), or
    # ``None``: while it is set, a start is refused ``working_set_torn`` until a
    # platform admin has recovered the set and cleared it.
    working_set_torn_worker_id: str | None
    # The scheduled-backup retention policy (issue #1841): the raw stored shape
    # (``{"keep_last": N}`` or ``{"daily": D, "weekly": W, "monthly": M}``), or
    # ``None`` while unconfigured. Written via the backups retention endpoints
    # (backup:schedule), surfaced here so the read path carries the policy.
    backup_retention: dict[str, Any] | None = None
    # Whether the server has an enabled ``backup`` schedule (issue #4167),
    # derived from its schedules at read time. With ``backup_retention`` null
    # it keeps every scheduled backup: the WebUI warns any ``backup:read``
    # holder from this, as the schedules themselves need ``schedule:read``.
    has_enabled_backup_schedule: bool

    @classmethod
    def from_entity(
        cls,
        server: Server,
        join_hostname_config: JoinHostnameConfig,
        *,
        has_enabled_geyser: bool,
        has_enabled_backup_schedule: bool,
    ) -> "ServerResponse":
        bedrock_address = (
            join_hostname_config.bedrock_address()
            if server.bedrock_port is not None and has_enabled_geyser
            else None
        )
        return cls(
            id=str(server.id.value),
            community_id=str(server.community_id.value),
            name=server.name.value,
            mc_edition=server.mc_edition,
            mc_version=server.mc_version,
            server_type=server.server_type.value,
            config=server.config,
            memory_limit_mb=memory_limit_from_config(server.config),
            cpu_millis=cpu_allocation_from_config(server.config),
            game_port=server.game_port,
            slug=server.slug,
            join_hostname=join_hostname_config.for_slug(server.slug),
            bedrock_address=bedrock_address,
            bedrock_port=server.bedrock_port if bedrock_address is not None else None,
            desired_state=server.desired_state.value,
            observed_state=server.observed_state.value,
            observed_at=server.observed_at,
            assigned_worker_id=(
                None
                if server.assigned_worker_id is None
                else str(server.assigned_worker_id.value)
            ),
            crash_reason=(
                None if server.crash_reason is None else server.crash_reason.value
            ),
            crash_detail=server.crash_detail,
            crash_not_restarted=server.crash_not_restarted(),
            final_snapshot_refusal=(
                None
                if server.final_snapshot_refusal is None
                else server.final_snapshot_refusal.value
            ),
            final_snapshot_failure=(
                None
                if server.final_snapshot_failure is None
                else server.final_snapshot_failure.reason
            ),
            final_snapshot_failed_worker_id=(
                None
                if server.final_snapshot_failure is None
                else str(server.final_snapshot_failure.worker_id.value)
            ),
            working_set_condition=(
                None
                if server.working_set_condition is None
                else WorkingSetConditionResponse.model_validate(
                    server.working_set_condition.to_json()
                )
            ),
            creation_incomplete=server.creation_incomplete,
            working_set_torn_worker_id=(
                None
                if server.working_set_torn_worker_id is None
                else str(server.working_set_torn_worker_id.value)
            ),
            backup_retention=server.backup_retention,
            has_enabled_backup_schedule=has_enabled_backup_schedule,
        )


async def _has_enabled_geyser(
    server: Server,
    join_hostname_config: JoinHostnameConfig,
    bedrock: BedrockJoinability,
) -> bool:
    """Resolve the Geyser gate for a single server's response (issue #1555).

    Skips the plugin query entirely when the response's Bedrock fields would
    already be ``None`` for a reason unrelated to Geyser -- no port ever
    allocated, or the deployment's Bedrock gate (relay + capability) is off. The
    plugin lookup only runs for a server that could otherwise show non-null
    fields.
    """

    if server.bedrock_port is None or join_hostname_config.bedrock_address() is None:
        return False
    return await bedrock.for_server(server.id)


@router.post(
    "/communities/{community_id}/servers",
    status_code=status.HTTP_201_CREATED,
)
async def create_server(
    community_id: uuid.UUID,
    body: CreateServerRequest,
    authorized: Annotated[
        AuthUser, Depends(require_permission(Permission("server:create")))
    ],
    use_case: Annotated[CreateServer, Depends(get_create_server)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    join_config: Annotated[JoinHostnameConfig, Depends(get_join_hostname_config)],
    bedrock: Annotated[BedrockJoinability, Depends(get_bedrock_joinability)],
) -> ServerResponse:
    """Create a server in the community.

    **A name is at most 100 characters (issue #3915).** They are counted as code
    points, once the name is trimmed. A longer name is 422
    ``invalid_server_name``, the reason the rest of the server-name rule gives.

    **A null config (issue #3063).** ``config`` is ``{}`` when left out, and
    whatever is sent is checked as the blob, so ``"config": null`` is refused
    with 422 ``config_invalid_shape``. The update PATCH reads the same ``null``
    as ``config`` left out (DATABASE.md Section 7).
    """

    config = _validated_config(body.config)
    # Merge the top-level convenience field into config (issue #1849). When
    # both locations carry different values, reject the ambiguity (#2148).
    config = _merge_memory_limit_alias(body.memory_limit_mb, config)
    try:
        server = await use_case(
            community_id=CommunityId(community_id),
            name=body.name,
            mc_edition=body.mc_edition,
            mc_version=body.mc_version,
            server_type=body.server_type,
            config=config,
            accept_eula=body.accept_eula,
            game_port=body.game_port,
            slug=body.slug,
        )
    except UnsupportedEditionError as exc:
        # The catalog is Java-only at M1 (FR-VER-1): a non-java edition is rejected
        # before staging the row, distinct from an invalid type/version.
        raise _unprocessable("unsupported_edition") from exc
    except UnknownServerTypeError as exc:
        raise _unprocessable("invalid_server_type") from exc
    except UnsupportedServerTypeError as exc:
        # A schema-valid type the catalog cannot resolve: rejected as
        # unsupported, distinct from a wholly invalid type (FR-VER-1).
        raise _unprocessable("unsupported_server_type") from exc
    except CatalogUnknownVersionError as exc:
        raise _unprocessable("unknown_version") from exc
    except CatalogUnavailableError as exc:
        # The catalog source is down with no usable cache: create cannot validate
        # the version, so fail transiently (FR-VER-2) rather than 500.
        raise _service_unavailable("catalog_unavailable") from exc
    except InvalidServerNameError as exc:
        raise _unprocessable("invalid_server_name") from exc
    except ConfigTooLargeError as exc:
        # The config fits as sent, but not with a memory limit of more than 7
        # digits added, from the memory_limit_mb alias or the default (issue
        # #5082).
        raise _unprocessable("config_too_large") from exc
    except RetiredConfigKeyError as exc:
        # The request carried a retired platform key (``backup_interval_hours``,
        # #1840): the backup cadence moved to the general scheduler.
        raise _unprocessable("retired_config_key") from exc
    except InvalidSnapshotIntervalError as exc:
        # A snapshot-interval override outside the floor/maximum or not an
        # integer, refused as on update (issue #4940).
        raise _unprocessable("invalid_snapshot_interval") from exc
    except InvalidMemoryLimitError as exc:
        # A per-server memory limit outside the accepted shape/range (#705).
        raise _unprocessable("invalid_memory_limit") from exc
    except InvalidCpuAllocationError as exc:
        # A per-server CPU allocation outside the accepted shape/range (#722).
        raise _unprocessable("invalid_cpu_allocation") from exc
    except PortOutOfRangeError as exc:
        # An explicit game_port outside the configured range (issue #243).
        raise _unprocessable("port_out_of_range") from exc
    except PortAlreadyTakenError as exc:
        # An explicit game_port already held by another server (issue #243), or
        # an auto-assigned one lost to a racer's commit on both tries (issue
        # #4544).
        raise _conflict("port_taken") from exc
    except PortRangeExhaustedError as exc:
        # Auto-assign found no free port; a transient capacity condition that a
        # delete frees up, so 503 (not a client-state 409). Issue #243.
        raise _service_unavailable("port_range_exhausted") from exc
    except ServerNameAlreadyExistsError as exc:
        raise _conflict("server_name_exists") from exc
    except InvalidSlugError as exc:
        # An explicit slug at create time failed the DNS-label format check or is a
        # reserved word (issue #981).
        raise _unprocessable("invalid_slug") from exc
    except SlugAlreadyTakenError as exc:
        # An explicit slug at create time is already held by another server (issue
        # #981).
        raise _conflict("slug_taken") from exc
    except SlugExhaustedError as exc:
        # Auto-generation could not find a unique slug within the retry budget
        # (extremely unlikely in practice); a transient capacity condition (issue
        # #955). Surface 503 so the caller can retry.
        raise _service_unavailable("slug_exhausted") from exc
    except CommunityNotFoundError as exc:
        # A racer deleted the community between the gate's membership read and the
        # commit that emits the INSERT (issue #2940); answer what the gate itself
        # would have.
        raise _not_found() from exc
    except WorkingSetSeedFailedError as exc:
        # The row committed but seeding the working set failed (issue #243). The
        # server is left unable to start (issue #4065): the remedy is to delete it
        # and create it again. The use case WARN-logged it. Surface a mapped 503
        # rather than an unmapped 500. The row was created, so it is audited as
        # the success path does (issue #3483); the 503 tells the caller the
        # seeding failed. It names the server only while the row still exists: a
        # delete that took a lost lifecycle lock can remove it (issue #4416).
        await _record(
            recorder,
            ops.SERVER_CREATE,
            authorized,
            community_id,
            uuid.UUID(exc.server_id),
        )
        raise _seed_failed_with_server(exc) from exc
    await _record(
        recorder, ops.SERVER_CREATE, authorized, community_id, server.id.value
    )
    return ServerResponse.from_entity(
        server,
        join_config,
        has_enabled_geyser=await _has_enabled_geyser(server, join_config, bedrock),
        # A server just created or imported has no schedule (issue #4167).
        has_enabled_backup_schedule=False,
    )


# The import's multipart form (issue #5056), under the component name FastAPI
# gave it.
class _ImportServerForm(BaseModel):
    model_config = ConfigDict(
        title="Body_import_server_api_communities__community_id__servers_import_post"
    )

    file: FormFile
    name: str = Field(min_length=1)
    server_type: str | None = None
    mc_version: str | None = None


@router.post(
    "/communities/{community_id}/servers/import",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=upload_form_openapi(_ImportServerForm),
)
@request_body_limit(
    MAX_IMPORT_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES,
    reason="file_too_large",
    upload=True,
)
async def import_server(
    community_id: uuid.UUID,
    request: Request,
    authorized: Annotated[
        AuthUser, Depends(require_permission(Permission("server:create")))
    ],
    use_case: Annotated[ImportServer, Depends(get_import_server)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    join_config: Annotated[JoinHostnameConfig, Depends(get_join_hostname_config)],
    bedrock: Annotated[BedrockJoinability, Depends(get_bedrock_joinability)],
    admission: Annotated[ArchiveUploadAdmission, Depends(get_archive_upload_admission)],
) -> ServerResponse:
    """Import a whole server from a ZIP export, or from a ZIP of a server folder
    or a world (server:create, issues #274, #4988).

    Multipart: the ``file`` is the zip; ``name`` comes from the request (the
    name is NOT taken from the metadata, so the usual uniqueness 409 applies). The
    archive's ``export_metadata.json`` is parsed and validated (wrong/missing format
    or malformed -> 422 ``invalid_export_metadata``; the server_type/version run the
    SAME create-path validator). A row is created with an auto-assigned game port
    (#243); ``accept_eula`` is never implied. The archive contents then publish as
    the initial working set through the hardened extraction (zip-slip / size / entry
    caps -> 413 / 422). A publish failure after the row commits is 503
    ``seed_failed``: the row cannot start, as its working set is only what was
    written (issue #4065); delete it and import again. The 503 carries a
    ``server_id`` only while the row still exists: once the import's lifecycle
    lock is lost, a delete can remove the server, which leaves nothing to delete
    (issue #4416).

    **Where the server is in the archive (issue #4988).** It is read from R:
    the archive's root, or its single top-level directory when the root holds
    no file and exactly one directory other than ``__MACOSX`` (a directory
    entry counts). Members outside R are left out, and every member below it is
    written at its path relative to R. The descriptor is the
    ``export_metadata.json`` at R, so an export extracted and zipped again
    inside a folder still imports as an export, and is never written.

    **An archive with no descriptor (issue #4988).** It is a server folder or a
    world from elsewhere, and the optional ``server_type`` and ``mc_version``
    fields name what it is: the edition is ``java``, and both pass the create's
    validators (422 ``invalid_server_type``, 422 ``unknown_version``, 503
    ``catalog_unavailable``). A field left out is detected from the archive,
    and passes the same validators: the type from the names of a server
    folder's files below R (forge, fabric or paper by the files their
    installers or first start write, vanilla with no jar in ``mods/`` or
    ``plugins/``; a world, and a NeoForge or Quilt folder, give none), and the
    version from ``Data.Version.Name`` in the ``level.dat`` of the world
    ``level-name`` names (``world`` without one), read within bounds: 16 MiB,
    512 levels of nesting and 1,000,000 tags. A field sent is used as it is.
    One neither sent nor detected is 422 ``missing_server_type`` or 422
    ``missing_mc_version``. An archive with a descriptor sent with either field
    is 422 ``descriptor_present``: the descriptor names them. With
    ``server.properties`` at R it is a server folder, written as it is; else
    with ``level.dat`` at R a world, each member written under ``world/``, the
    default ``level-name``; else 422 ``unrecognized_archive_layout``. Either
    way a root ``__MACOSX/`` is left out. The server.properties gets this
    server's port and RCON keys as an export's does, and a world gets one that
    holds only the platform keys. Each ``.jar`` or ``.jar.disabled`` directly in
    the type's content directory gets a plugin row from its own bytes, as a
    backup restore gives one, and one over 512 MiB, the plugin upload's cap, is
    413 ``file_too_large``. An empty field is taken as an absent one. Each of
    these is refused before the row is created. The answers come in this
    order: an archive that does not read, the descriptor and the fields, the
    layout, the type, every member, then the version, which is read from the
    members once they are judged.

    **The caps (issue #4988).** An archive whose members decompress to more than
    8 GiB in all, the size a backup is held to, or that holds more than 10,000
    members, directories and ``export_metadata.json`` included, is 413
    ``file_too_large``, refused before the row is created. So is a file part over
    8,618,803,200 bytes, which is what the export writes of a working set at both
    caps whose data deflate cannot shrink: 8 GiB, plus 8 MiB, plus 2 KiB for each
    member. The request body limit is that plus 1 MiB of multipart envelope. A
    zip directory larger than 10,000 members' (2 KiB each) is refused the same
    way, before the archive is opened, and so is a root ``server.properties``
    over 4 MiB, the most the Worker reads, or one the platform keys would take
    over 4 MiB, as the import and the server's first start write them (issue
    #5115).

    **The source's settings (issue #4988).** The metadata's ``config`` and
    ``backup_retention`` become the new server's; an archive without them gets
    this deployment's defaults. A ``config`` that is not an object, breaks the
    bounds a create's is held to (64 KiB, 8 levels, no ``null``, finite
    numbers) or carries a NUL or a lone surrogate, and a ``backup_retention``
    that is no retention policy, are 422 ``invalid_export_metadata``, refused
    before the row is created. The keys only a start writes
    (``resolved_jar_sha256``, ``resolved_jar_source``,
    ``delivered_jar_sha256``) are dropped, as a create drops them. A value a
    create would refuse with 422 -- ``backup_interval_hours``, and a
    ``snapshot_interval_seconds``, ``memory_limit_mb`` or ``cpu_millis`` of a
    bad shape or out of range, such as a memory limit over this deployment's
    ``memory_limit.max_mb`` -- is dropped instead, with a ``WARNING`` naming
    the key, and this deployment's default applies. So is a
    ``backup_retention`` with a count over 10,000, which leaves no policy.

    **The source's schedules (issue #4988).** Each of the metadata's
    ``schedules`` becomes one of the new server's, created **disabled**, so the
    copy runs nothing on the source's timetable until someone enables it. Each
    is held to every rule a schedule create holds its request to: the cadence,
    the cron expression in its timezone, the action and its payload, the
    name's length, and no two with one name. An entry that fails, or more than
    1,000 entries, is 422 ``invalid_export_metadata``, refused before the row is
    created. The schedules are added in the transaction that adds the row, so
    a failure leaves neither. An entry's ``enabled``, and any id, author or run
    time it carries, are not read. The caller needs ``server:create`` only: the
    schedules are the new server's own, and disabled.

    **An archive that does not read (issue #3769).** A body the zip reader fails
    on — not a zip at all, cut short, damage the reader detects in a member, or an
    encrypted member, the metadata included — is 422 ``invalid_archive``, refused
    before the row is created, so nothing is left behind.

    **No directory may stand at the root ``server.properties`` path (issue
    #2869).** A member named ``server.properties/…`` would publish that name as a
    directory, which the platform's own writes cannot survive; it is 422
    ``platform_managed_path``, the same answer the files-API doors give. Like every
    other archive rejection it fires before the row is created, so nothing is left
    behind. Only the ROOT name is guarded: a nested
    ``backups/server.properties/…`` member is ordinary user data.

    **The generation marker's name is reserved (issue #3433).** A member at a
    root name starting ``.mcsd_generation`` — the Worker's generation marker — or
    under one is 422 ``reserved_name``, refused before the row is created rather
    than dropped. A same-named member deeper in the tree is ordinary user data.

    **The member-name rule (issue #3973).** A member more than 128 directory
    levels deep (the root is level 0 and only directories count) is 422
    ``path_too_deep``, one with a component past 255 bytes in UTF-8
    ``name_too_long`` and one with a path past 847 bytes ``path_too_long``,
    refused before the row is created. The characters the files-API writes refuse
    are not refused here: an export carries the names its working set held,
    except that it leaves out a file or directory whose own name carries a C0
    control character or DEL, and a name that is not UTF-8 (a directory with
    everything below it, either way), and logs a ``WARNING`` naming each
    (issues #4814, #4991, #4586). A
    member whose name carries a C0 control character or DEL, which the write that
    publishes the member refuses (STORAGE.md Section 6), is 422
    ``invalid_archive``, refused before the row is created too (issue #4008),
    and so is a member that names the working-set
    root, ``.`` say (issue #4002), or one below a path another member is the file
    at, ``a/b`` beside ``a`` (issue #4255).

    A racer taking the auto-assigned game port between the assignment and the
    commit that inserts the row makes the import pick a port again, once (issue
    #4544); a second loss is 409 ``port_taken``. A racer taking the slug there is
    409 ``slug_taken``, and an exhausted slug retry budget is 503
    ``slug_exhausted`` (issue #3022) — the same answers create gives for the same
    conditions.

    **Only a few archive uploads at a time (issue #3912).** This route reads the
    archive on the small pool the backup upload, the files upload's extract and
    the creation from a modpack validate on, and counts toward the limit they
    share: at most four archive uploads at a time across the four routes. One
    past that is 503
    ``upload_busy``, refused before its body is read, with no server
    created; sending it again shortly is the remedy.

    **A full temporary directory (issue #5056).** The archive's members are
    decompressed to the API's temporary directory before the server is
    created. When that directory fills (``ENOSPC``, or ``EDQUOT`` for a quota)
    there, the import is 507 ``insufficient_storage``, with no server created,
    and the API logs a WARNING naming the errno and the directory. The upload
    is spooled there first: a directory that fills then is still 400
    ``bad_request``. Freeing space is the remedy.

    **The name is checked first (issue #3988).** A ``name`` the server-name rule
    refuses, one over 100 characters included (issue #3915), is 422
    ``invalid_server_name``, before a slot is taken or the archive is read.

    **Plugin entries are checked (issue #3988).** A plugin entry of the metadata
    whose ``filename`` the plugin upload's rule refuses once sanitized, such as
    one over 246 bytes in UTF-8 (issue #4232), or whose ``rel_path`` is no safe
    relative path, is 422 ``invalid_export_metadata``, refused before the row is
    created. So is one whose ``rel_path`` is not ``<content dir>/<name>`` for the
    archive's server type (``mods/`` or ``plugins/``; a vanilla archive carries
    none), whose ``<name>``, less the ``.disabled`` a disabled plugin's carries,
    is over 246 bytes (issue #4232), whose ``rel_path`` is another entry's, whose
    ``loader_type``, ``source`` or ``side`` is not one of its values, or which
    carries a NUL or a lone surrogate in a field stored as it is given, at any
    depth (issue #4002); the file name and the display name are made to fit
    instead. An entry's ``"display_name": null`` is taken as a missing one. An
    entry whose ``size_bytes`` is neither ``null`` nor a 64-bit integer, whose
    ``sha256`` is over 64 characters, whose ``checksum_sha512`` is over 2,692 bytes
    in UTF-8, or which carries a NaN or an infinity in a JSON field, at any depth,
    is refused the same way (issue #4262), and so is one with a field nested more
    than 8 levels deep, a scalar counted as one level and each list or object
    around it as one more (issue #4332). So is one whose ``source_project_id``,
    or a ``project_id`` in its ``catalog_dependencies`` or ``dependencies``, is
    over 64 characters, the most a catalog route takes (issue #5108).
    """

    form = uploaded_form(request, _ImportServerForm)
    try:
        ServerName(form.name)
        with admission.slot():
            server = await use_case(
                community_id=CommunityId(community_id),
                name=form.name,
                content=form.file.file,
                server_type=form.server_type,
                mc_version=form.mc_version,
            )
    except UploadBusyError as exc:
        raise _service_unavailable("upload_busy") from exc
    except InvalidExportMetadataError as exc:
        raise _unprocessable("invalid_export_metadata") from exc
    except ConfigTooLargeError as exc:
        # The descriptor's config fits, but not with this deployment's default
        # memory limit of more than 7 digits added (issue #5082).
        raise _unprocessable("invalid_export_metadata") from exc
    except ImportSourceError as exc:
        # The archive and the fields do not say what to import (issue #4988).
        raise _unprocessable(exc.reason) from exc
    except UnreadableArchiveError as exc:
        # The zip reader failed on the body's own bytes (issue #3769): the reason
        # the files upload gives the same verdict.
        raise _unprocessable("invalid_archive") from exc
    except UnnamableImportMemberError as exc:
        # A member no write can name (issue #4008), or one beside the file it would
        # be below (issue #4255): a verdict about the archive's contents, the
        # reason the backup upload gives a member it refuses.
        raise _unprocessable("invalid_archive") from exc
    except UnsupportedEditionError as exc:
        raise _unprocessable("unsupported_edition") from exc
    except UnknownServerTypeError as exc:
        raise _unprocessable("invalid_server_type") from exc
    except UnsupportedServerTypeError as exc:
        raise _unprocessable("unsupported_server_type") from exc
    except CatalogUnknownVersionError as exc:
        raise _unprocessable("unknown_version") from exc
    except CatalogUnavailableError as exc:
        raise _service_unavailable("catalog_unavailable") from exc
    except InvalidServerNameError as exc:
        raise _unprocessable("invalid_server_name") from exc
    except InvalidFilePathError as exc:
        # An archive member the pre-commit validate pass refused by PATH: a
        # zip-slip entry (``invalid_path``), or one that would stand a directory at
        # the root server.properties name (``platform_managed_path``, issue #2869).
        # exc.reason, not a hardcoded value, so import answers the Web UI's switch
        # on ``reason`` exactly as the files-API doors do.
        raise _unprocessable(exc.reason) from exc
    except FileTooLargeError as exc:
        # The uploaded archive, its zip directory, its cumulative extracted size,
        # its entry count or its root server.properties, as it is or with the
        # platform keys, exceeded the import's caps (issues #262, #4988, #5115).
        raise _too_large() from exc
    except InsufficientStorageError as exc:
        # The temporary directory filled while the members were spilled, before
        # the row (issue #5056); the use case logged it.
        raise problem(
            status.HTTP_507_INSUFFICIENT_STORAGE, INSUFFICIENT_STORAGE_REASON
        ) from exc
    except PortAlreadyTakenError as exc:
        # Import assigns the game port itself (#243), but the assignment is a
        # taken-set read inside the create transaction while the INSERT lands at
        # the commit, so a racer taking that port in between violates
        # uq_server_game_port (issue #3022). It is the same race create's own
        # auto-assign path runs, which picks again once (issue #4544), hence the
        # same 409 when that loses too: a retry picks another free port, where 503
        # would claim the deployment has none left.
        raise _conflict("port_taken") from exc
    except PortRangeExhaustedError as exc:
        raise _service_unavailable("port_range_exhausted") from exc
    except ServerNameAlreadyExistsError as exc:
        raise _conflict("server_name_exists") from exc
    except SlugAlreadyTakenError as exc:
        # The auto-generated slug (#955) has the identical window one constraint
        # over: uq_server_slug fires at the same commit (issue #3022).
        raise _conflict("slug_taken") from exc
    except SlugExhaustedError as exc:
        # Auto-generation found no unique slug within the retry budget. Import
        # always auto-generates, so this is as reachable here as on create; a
        # transient capacity condition the caller retries (issue #3022).
        #
        # With this arm the route maps every typed error the composed CreateServer
        # can raise; the remainder are unreachable from here rather than unmapped,
        # which is the audit #3022 asked for after #2940 and #2924 each found the
        # same gap one error over. Import supplies the archive's config with
        # ``drop_refused_config`` (issue #4988), so CreateServer drops a retired
        # key, a snapshot interval, a memory limit or a CPU allocation it would
        # refuse instead of raising -- the operator-configured memory default
        # it then applies is bounded at startup by MemoryLimitSettings to the
        # very range memory_limit_from_config re-checks, so it cannot fail that
        # re-check -- and it supplies neither an explicit port nor an explicit
        # slug, so PortOutOfRange and InvalidSlug cannot fire. A config or a
        # backup retention no row can hold is InvalidExportMetadataError, above.
        # A new CreateServer error needs an arm here as well as on create.
        raise _service_unavailable("slug_exhausted") from exc
    except CommunityNotFoundError as exc:
        # Import composes CreateServer, so it stages the same row and reaches the
        # same commit-time FK to community (issue #2940); same racer, same answer.
        raise _not_found() from exc
    except WorkingSetSeedFailedError as exc:
        # The row committed but publishing the working set failed mid-way: the
        # server cannot start, and the remedy is to delete it and import again
        # (same posture as create's seeding failure, #243/#252, #4065). Surface a
        # mapped 503. Every raise of this error on import follows the create
        # commit, so the row was created and is audited as the success path does
        # (issue #3483). It stands, unless a delete that took a lost lifecycle
        # lock removed it (issues #3065, #4416).
        await _record(
            recorder,
            ops.SERVER_IMPORT,
            authorized,
            community_id,
            uuid.UUID(exc.server_id),
        )
        raise _seed_failed_with_server(exc) from exc
    await _record(
        recorder, ops.SERVER_IMPORT, authorized, community_id, server.id.value
    )
    return ServerResponse.from_entity(
        server,
        join_config,
        has_enabled_geyser=await _has_enabled_geyser(server, join_config, bedrock),
        # A server just created or imported has no schedule (issue #4167).
        has_enabled_backup_schedule=False,
    )


@router.get("/communities/{community_id}/servers")
async def list_servers(
    community_id: uuid.UUID,
    _authorized: Annotated[
        object, Depends(require_permission(Permission("server:read")))
    ],
    use_case: Annotated[ListServers, Depends(get_list_servers)],
    join_config: Annotated[JoinHostnameConfig, Depends(get_join_hostname_config)],
    bedrock: Annotated[BedrockJoinability, Depends(get_bedrock_joinability)],
    backup_schedules: Annotated[
        EnabledBackupSchedules, Depends(get_enabled_backup_schedules)
    ],
) -> list[ServerResponse]:
    servers = await use_case(community_id=CommunityId(community_id))
    # Batched Geyser-enabled check (issue #1555): one query for the whole list,
    # not one per server. Skipped outright when the deployment's Bedrock gate is
    # off (every response would show null fields regardless of Geyser state).
    bedrock_ids = (
        await bedrock.for_servers(
            [server.id for server in servers if server.bedrock_port is not None]
        )
        if join_config.bedrock_address() is not None
        else frozenset[ServerId]()
    )
    # One query for the whole list too (issue #4167).
    backup_ids = await backup_schedules.for_servers([server.id for server in servers])
    return [
        ServerResponse.from_entity(
            server,
            join_config,
            has_enabled_geyser=server.id in bedrock_ids,
            has_enabled_backup_schedule=server.id in backup_ids,
        )
        for server in servers
    ]


@router.get("/communities/{community_id}/servers/{server_id}")
async def read_server(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("server:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ReadServer, Depends(get_read_server)],
    join_config: Annotated[JoinHostnameConfig, Depends(get_join_hostname_config)],
    bedrock: Annotated[BedrockJoinability, Depends(get_bedrock_joinability)],
    backup_schedules: Annotated[
        EnabledBackupSchedules, Depends(get_enabled_backup_schedules)
    ],
) -> ServerResponse:
    try:
        server = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    return ServerResponse.from_entity(
        server,
        join_config,
        has_enabled_geyser=await _has_enabled_geyser(server, join_config, bedrock),
        has_enabled_backup_schedule=await backup_schedules.for_server(server.id),
    )


class GameSessionResponse(BaseModel):
    """One recorded game session (RELAY.md Sections 8, 14, 15).

    ``username`` / ``player_uuid`` are the identity **claimed** in Login Start —
    pre-authentication values, not a verified identity (RELAY.md Section 8). A
    session of meaningful duration implies the claim survived Mojang auth, but the
    fields themselves are unverified; the UI labels them as claimed. ``hostname``
    / ``player_ip`` / ``started_at`` may be ``null`` on a not-yet-reconciled
    end-before-start placeholder row.
    """

    id: uuid.UUID
    # The slug the player joined on, recorded at join time (slugs are renameable).
    hostname: str | None
    # The player's source address as the relay saw it (PII; session:read-gated).
    player_ip: str | None
    # Claimed (pre-auth) Login Start identity — see the class docstring.
    username: str | None
    player_uuid: uuid.UUID | None
    started_at: UtcDatetime | None
    ended_at: UtcDatetime | None
    # The relay ingress path: ``"java"`` / ``"bedrock"``, or ``"unspecified"`` for a
    # legacy row recorded before the discriminator existed (issue #1912). Lets the
    # UI label a Bedrock flow-session honestly rather than as an identity-less Java
    # row.
    source: str

    @classmethod
    def from_entity(cls, session: GameSession) -> "GameSessionResponse":
        return cls(
            id=session.id,
            hostname=session.hostname,
            player_ip=session.player_ip,
            username=session.username,
            player_uuid=session.player_uuid,
            started_at=session.started_at,
            ended_at=session.ended_at,
            source=session.source.value,
        )


class GameSessionListResponse(BaseModel):
    sessions: list[GameSessionResponse]


@router.get("/communities/{community_id}/servers/{server_id}/sessions")
async def list_sessions(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _authorized: Annotated[
        object, Depends(require_permission(Permission("session:read")))
    ],
    use_case: Annotated[ListGameSessions, Depends(get_list_game_sessions)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: QueryOffset = 0,
) -> GameSessionListResponse:
    """List a server's recorded game sessions newest-first (``session:read``).

    Player IPs are PII, so this is gated by ``session:read`` (community-level)
    rather than ``server:read`` (RELAY.md Section 8). The identity fields are the
    *claimed* pre-auth Login Start values. Paginated by ``limit``/``offset``.
    """

    try:
        sessions = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            limit=limit,
            offset=offset,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    return GameSessionListResponse(
        sessions=[GameSessionResponse.from_entity(s) for s in sessions]
    )


async def _reads_schedules(
    checker: PermissionChecker,
    user: AuthUser,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
) -> bool:
    """Whether ``user`` holds ``schedule:read`` on the server (issue #4988).

    An export carries the server's schedules only then: they hold console
    commands and warning text, which the schedule routes show only behind that
    permission, and the ``file:read`` the export needs does not imply it.
    """

    return await checker.can(
        user=user,
        operation=Permission("schedule:read"),
        resource=ResourceRef(
            community_id=AuthzCommunityId(community_id),
            resource_type=_SERVER_RESOURCE_TYPE,
            resource_id=server_id,
        ),
    )


@router.get(
    _EXPORT_PATH,
    response_class=StreamingResponse,
    responses={status.HTTP_200_OK: binary_openapi_response(_EXPORT_MEDIA_TYPE)},
)
@router.head(
    _EXPORT_PATH,
    response_class=StreamingResponse,
    responses={status.HTTP_200_OK: binary_openapi_response(_EXPORT_MEDIA_TYPE)},
)
async def export_server(
    request: Request,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_download_access(Permission("file:read"), _export_grant_resource)
        ),
    ],
    use_case: Annotated[ExportServer, Depends(get_export_server)],
    checker: Annotated[PermissionChecker, Depends(get_permission_checker)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> StreamingResponse:
    """Export a whole server as a streamed ZIP at rest (issue #274).

    Gated by ``file:read``: an export is a bulk read of the whole working set, so
    it reuses the file-read permission (and the per-resource grant) rather than a
    dedicated code -- the same permission the directory download uses. At rest only
    (Section 6.9): a running server is 409 ``server_unsettled`` (the authoritative
    copy is only well-defined at rest). A server whose create seed or import did
    not finish is 409 ``creation_incomplete`` (issue #4069): its archive would
    import as a whole server that can start. The zip carries the working set plus
    an ``export_metadata.json`` descriptor, which holds the server's ``config``,
    less the keys only a start writes, and its ``backup_retention`` (issue
    #4988). It holds the server's schedules, which an import creates disabled,
    only when the caller also holds ``schedule:read`` on the server: they carry
    console commands and warning text. Without it the descriptor has none, and
    the import creates none (issue #4988). One the import
    would refuse as past its 2 MiB cap is 409 ``export_metadata_too_large``,
    before any byte is sent (issue #5025), and one of more than the 1,000
    schedules an import re-creates is 409 ``export_too_many_schedules`` (issue
    #4988). So is a zip past the import's archive caps (issue #4988): more
    than 10,000 members, the descriptor among them, so more than 9,999 files, is
    409 ``export_too_many_files``, and members that decompress to more than 8 GiB,
    the descriptor's bytes included, are 409 ``export_too_large``. The working set
    is listed to count them, and no file is read. Recorded under
    ``server:export``.

    The zip is built incrementally, so it carries no ``Content-Length`` and a
    browser cannot cap it up front; a multi-GB export is therefore fetched as a
    plain navigation to a URL carrying a short-lived ``?grant=`` minted by
    ``POST .../export/download-grant`` instead of being buffered into a Blob to
    attach a Bearer header (issue #2352). Redeeming a grant also sets an httpOnly
    download cookie, which authenticates the browser's retry of an interrupted
    transfer once the grant's own window has closed (issue #2373). Every
    credential runs the same ``file:read`` gate, and the response is identical.

    A file of 2 GiB or more is written in zip64 form, and so is one up to about
    a twentieth smaller, which deflate could take past 2 GiB; every smaller one
    is written as before. Without it the zip broke off once such a file was
    sent (issue #4988).

    The response names itself ``{server name}.zip`` via ``Content-Disposition``
    (issue #2357), so a client that navigates the URL without supplying a filename
    -- a pasted grant link, a CLI fetch -- does not save the last path segment,
    ``export``. A server name is free-form, so the header is built by the shared
    hardened helper (RFC 5987 ``filename*``, no traversal, no injection).

    **Probe** (issue #2383): a ``HEAD`` answers with the ``GET``'s status and
    headers and no body -- notably *no* ``Content-Length``, since the ``GET``
    declares none either. It is the same endpoint behind the same gate; only the
    zip stream and the audit record are skipped.

    **Status before bytes** (issue #3317): the ``GET`` begins its zip stream
    before the response headers are written, so a storage outage is a 503
    ``storage_unavailable``, not a 200 whose body never arrives. The count of the
    archive's members runs before that, and answers the same 503 (issue #4988).
    A failure once the body is flowing closes the connection with the body
    unfinished (issue #3321).
    """

    probing = request.method == "HEAD"
    try:
        export = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            with_schedules=await _reads_schedules(
                checker, authorized, community_id, server_id
            ),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ServerCreationIncompleteError as exc:
        # Its working set is only what was written (issue #4069).
        if not probing:
            await _record_denied(
                recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
            )
        raise _conflict("creation_incomplete") from exc
    except ServerPartlyDeletedError as exc:
        # Mapped here, as at every door that refuses it, to keep the audit row
        # (issues #5013, #5045).
        if not probing:
            await _record_denied(
                recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
            )
        raise _conflict("deletion_incomplete") from exc
    except ServerFilesUnsettledError as exc:
        if not probing:
            await _record_denied(
                recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
            )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker: the export would lack the
        # final snapshot still in flight (issue #3998).
        if not probing:
            await _record_denied(
                recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
            )
        raise server_assigned() from exc
    except ExportMetadataTooLargeError as exc:
        # Its descriptor would pass the cap the import reads (issue #5025).
        if not probing:
            await _record_denied(
                recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
            )
        raise _conflict("export_metadata_too_large") from exc
    except ExportTooManySchedulesError as exc:
        # The import would refuse its schedules (issue #4988).
        if not probing:
            await _record_denied(
                recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
            )
        raise _conflict("export_too_many_schedules") from exc
    except ExportTooManyFilesError as exc:
        # Its zip would pass the import's member cap (issue #4988).
        if not probing:
            await _record_denied(
                recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
            )
        raise _conflict("export_too_many_files") from exc
    except ExportTooLargeError as exc:
        # Its zip would pass the import's decompressed cap (issue #4988).
        if not probing:
            await _record_denied(
                recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
            )
        raise _conflict("export_too_large") from exc
    except ServerFileNotFoundError as exc:
        # The count of the zip's members lists the working set (issue #4988).
        raise _not_found() from exc
    except ServerFileStorageUnavailableError as exc:
        raise _service_unavailable("storage_unavailable") from exc
    headers = {
        "Content-Disposition": content_disposition(f"{export.server_name}.zip"),
        # A per-user body is never stored, whichever credential fetched it
        # (issue #2491): a cookie-authenticated request carries no
        # ``Authorization``, so RFC 9111 Section 3.5's default protection from
        # shared caches does not cover it.
        "Cache-Control": "no-store",
    }
    if probing:
        # ``export.stream`` is a lazy generator -- the zip's own walk, its sink
        # and snapshot lease, and every read of a file live inside its body --
        # so leaving it unconsumed spares the probe the archive. The use case
        # has already pinned and listed the whole working set once, to count
        # the archive's members and bytes (issue #4988), so the probe costs that
        # listing and answers the refusals the GET would.
        return head_response(media_type=_EXPORT_MEDIA_TYPE, headers=headers)
    try:
        # Begun here, as the directory download's zip is (issue #3317): the zip
        # pins its snapshot and lists the working set on its first iteration,
        # which used to run after the 200 was sent. A store that fails there now
        # still chooses a status. A failure deeper in the walk has none left to
        # choose and aborts the body (issue #3321).
        stream = await started(export.stream)
    except ServerFileNotFoundError as exc:
        raise _not_found() from exc
    except ServerFileStorageUnavailableError as exc:
        raise _service_unavailable("storage_unavailable") from exc
    # Only the GET reaches here, and deliberately so: a HEAD returned above
    # unrecorded (issue #2383). A metadata probe is not an export -- neither a
    # successful one nor, in the branch above, a refused one -- and recording it
    # identically would inflate the server:export counts.
    try:
        await _record(recorder, ops.SERVER_EXPORT, authorized, community_id, server_id)
    except BaseException:
        # No response will consume the stream now, and a begun stream holds the
        # snapshot's reader lease. Close it here rather than leave it to be
        # collected (issue #4263).
        await aclose_stream(stream)
        raise
    # The closing response closes the zip stream on every way out, so a client
    # that goes away mid-export does not leave the snapshot's reader lease and
    # the open member's client to the garbage collector (issue #3318).
    return ClosingStreamingResponse(
        stream,
        media_type=_EXPORT_MEDIA_TYPE,
        headers=headers,
    )


class ServerExportDownloadGrantResponse(BaseModel):
    """A short-lived, self-authenticating server-export download URL (issue #2352).

    ``download_url`` is same-origin relative (WEBUI_SPEC.md Section 7.7) and
    already carries the grant, so a client hands it straight to ``<a download>``.
    ``expires_at`` is when the grant stops verifying; after that the URL is 401.
    """

    download_url: str
    expires_at: UtcDatetime


@router.post("/communities/{community_id}/servers/{server_id}/export/download-grant")
async def issue_export_download_grant(
    request: Request,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    response: Response,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("file:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ResolveServerExport, Depends(get_resolve_server_export)],
    checker: Annotated[PermissionChecker, Depends(get_permission_checker)],
    tokens: Annotated[TokenService, Depends(get_token_service)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> ServerExportDownloadGrantResponse:
    """Mint a self-authenticating download URL for a server export (file:read, #2352).

    A multi-GB export cannot be buffered into a Blob just to attach a Bearer
    header, so the browser needs a URL that authenticates itself. The grant is
    bound to this exact community/server pair and to the caller, expires in
    ``auth.token.download_grant_ttl_seconds``, and proves identity only — the
    export re-runs the full ``file:read`` gate on redemption.

    The pre-flight is not optional: an export at rest is the *precondition*, and a
    running server is the common failure. Minting regardless would have the
    browser save the download's ``problem+json`` under the export filename, so the
    same 404 / 409 the download returns is returned here instead, and the 409
    records the DENIED ``server:export`` row the download would have recorded —
    once the Web UI mints first the download is never reached, and the denial
    would otherwise vanish from the audit log. The pre-flight also builds the
    descriptor, so one the import would refuse is the download's 409
    ``export_metadata_too_large`` (issue #5025), and one of more schedules
    than the import re-creates is the download's 409
    ``export_too_many_schedules`` (issue #4988). It holds the schedules, as the
    download's does, only when the caller holds ``schedule:read`` on the server.
    It also counts the zip's
    members, so one past the import's archive caps is the download's 409
    ``export_too_many_files`` or ``export_too_large`` (issue #4988). The count
    lists the working set, which the zip does first, so a store outage is the
    download's 503 ``storage_unavailable`` (issue #4758).

    Nothing is audited on success: bytes leave the system at redemption, which
    records ``server:export`` with this same subject as actor.
    """

    try:
        await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            with_schedules=await _reads_schedules(
                checker, authorized, community_id, server_id
            ),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ServerCreationIncompleteError as exc:
        # The pre-flight answers what the export would (issue #4069).
        await _record_denied(
            recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
        )
        raise _conflict("creation_incomplete") from exc
    except ServerPartlyDeletedError as exc:
        # The pre-flight answers what the export would (issue #5013).
        await _record_denied(
            recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
        )
        raise _conflict("deletion_incomplete") from exc
    except ServerFilesUnsettledError as exc:
        await _record_denied(
            recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
        )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # The pre-flight answers what the export would (issue #3998).
        await _record_denied(
            recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
        )
        raise server_assigned() from exc
    except ExportMetadataTooLargeError as exc:
        # The pre-flight answers what the export would (issue #5025).
        await _record_denied(
            recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
        )
        raise _conflict("export_metadata_too_large") from exc
    except ExportTooManySchedulesError as exc:
        # The pre-flight answers what the export would (issue #4988).
        await _record_denied(
            recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
        )
        raise _conflict("export_too_many_schedules") from exc
    except ExportTooManyFilesError as exc:
        # The pre-flight answers what the export would (issue #4988).
        await _record_denied(
            recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
        )
        raise _conflict("export_too_many_files") from exc
    except ExportTooLargeError as exc:
        # The pre-flight answers what the export would (issue #4988).
        await _record_denied(
            recorder, ops.SERVER_EXPORT, authorized, community_id, server_id
        )
        raise _conflict("export_too_large") from exc
    except ServerFileNotFoundError as exc:
        raise _not_found() from exc
    except ServerFileStorageUnavailableError as exc:
        raise _service_unavailable("storage_unavailable") from exc

    grant = tokens.issue_download_grant(
        IdentityUserId(authorized.user_id.value), _export_grant_resource(request)
    )
    # The body hands back a credential-bearing URL, so no cache may keep it
    # (issue #2491).
    response.headers["Cache-Control"] = "no-store"
    return ServerExportDownloadGrantResponse(
        download_url=(
            f"/api/communities/{community_id}/servers/{server_id}"
            f"/export?grant={quote(grant.token, safe='')}"
        ),
        expires_at=grant.expires_at,
    )


@router.patch("/communities/{community_id}/servers/{server_id}")
async def update_server(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    body: UpdateServerRequest,
    authz: Annotated[
        DeferredAuthz,
        Depends(
            require_deferred_authz(
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[UpdateServer, Depends(get_update_server)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    join_config: Annotated[JoinHostnameConfig, Depends(get_join_hostname_config)],
    bedrock: Annotated[BedrockJoinability, Depends(get_bedrock_joinability)],
    backup_schedules: Annotated[
        EnabledBackupSchedules, Depends(get_enabled_backup_schedules)
    ],
) -> ServerResponse:
    """Edit a server's name/config/game port.

    **Permission gate.** Every edit requires ``server:update`` (a missing
    permission is 403 carrying it in the ``permission`` member, #425/#555;
    Layer-1 membership is checked at the edge — non-member -> 404). The former
    per-key branch (issue #458) that routed a ``backup_interval_hours`` edit to
    ``backup:schedule`` is gone: the backup cadence moved to the general
    scheduler (its own ``schedule:*`` surface), so that config key is retired
    (#1840).

    **A name is at most 100 characters (issue #3915)**, counted as create counts
    them; a longer one is 422 ``invalid_server_name``. The check is on the name
    sent, even when it equals the stored one: a server stored with a longer name
    keeps it, and a PATCH that leaves ``name`` out still edits the rest.

    **A null field is not sent (issue #3063).** Every field of this PATCH reads
    ``null`` as left out, so ``"config": null`` leaves the stored config
    unchanged; beside it, ``memory_limit_mb`` is 422
    ``memory_limit_requires_config``. A sent ``config`` replaces the stored one,
    so ``"config": {}`` clears every key except the system-written
    ``resolved_jar_*`` ones, which keep the row's values (DATABASE.md Section 7).

    **Error precedence (issue #115).** Validation runs first: config-bounds
    (``config_too_large`` / ``config_invalid_shape`` / ``config_null_value``),
    a retired config key (``retired_config_key``), the cadence-override
    floor/maximum/shape (``invalid_snapshot_interval``; the maximum is one year,
    31536000 seconds, issue #4940), and the game-port range
    (``port_out_of_range``) are 422 and are evaluated before any state gating.
    Only then does the state gate apply: an edit that requires the server to be at
    rest but finds it running is 409 (``server_not_stopped``). So a below-floor
    override (or an out-of-range port) on a running server is a 422, not a 409. A
    PATCH still carrying the retired ``backup_interval_hours`` key is
    ``retired_config_key`` (422).

    **Cadence-knob split (issue #115).** A config update that touches only the
    operationally-safe ``snapshot_interval_seconds`` key bypasses the at-rest gate
    and is accepted while the server runs; the snapshot scheduler picks up the new
    value on its next tick. Any other config change — a name change, or a
    game-port change — keeps the at-rest requirement.

    **Game port (issue #311).** A new ``game_port`` is at rest only, validated
    like create (422 ``port_out_of_range`` / 409 ``port_taken``), and rewrites
    ``server-port`` in the at-rest ``server.properties`` so the DB and bind port
    stay in sync. The rewrite preserves every other key in the file, so a server
    with no ``server.properties`` at all is refused with 409
    ``server_properties_missing`` before the commit (issue #2623) — republishing a
    port-only file would drop ``rcon.password`` and leave the control plane unable
    to quiesce, stop, query, or send commands to the server. If the file vanishes
    after that check, the deferred write answers the same 409 over a committed
    port change, which is audited as a success (issue #3448). A storage failure
    during the rewrite itself is 503 ``seed_failed``; that write is deferred to
    after the commit (#1705), so the row carries the new port while the file may
    not.

    **Size (issue #5125).** The Worker reads at most 4 MiB of
    ``server.properties`` at start. An edit whose rewrite would leave the file
    past that, as written or once the next start writes its port and RCON
    settings over it (before and after the file's other lines, with a
    43-character password), is 413
    ``file_too_large``, before the commit, so nothing changes. It is measured
    with the new port for a port change. A store outage on that read, before
    the commit, is 503 ``storage_unavailable``, with nothing changed.

    **Platform keys (issue #5128).** Java 7 and 8 read some crafted lines of
    ``server.properties`` otherwise than later Javas do, so rewriting or
    removing an override's line can change which line they read as a key the
    platform manages. An edit whose rewrite would leave a file that a Java the
    server may run on reads, once the next start writes its port and RCON
    settings over it, with a ``server-port`` other than the row's, or with
    another platform-managed key otherwise than before, is 422
    ``platform_managed_key`` naming the key, before the commit, so nothing
    changes. The files API repairs such a file.

    **Repair (issue #2825).** On a server at rest that no Worker holds, an edit
    rewrites ``server.properties`` to what the row says for what the edit
    carries, wherever the file says otherwise, changed or not: a ``game_port``
    or a ``config`` the tracked port, and a ``config`` the overrides when it
    changes them or equals the stored config. A ``config`` that changes only
    other keys, such as the memory limit, leaves the file's overrides alone.
    So re-sending the request that answered 503 ``seed_failed`` writes what it
    did not, unless a ``config`` edit in between changed only such other keys:
    the re-sent ``config`` then neither changes the overrides nor equals the
    stored config, so it writes no overrides into ``server.properties``, though
    it still commits and undoes that edit. Send the stored config then. An
    override the failed request removed stays in the file, where the files API
    can remove it.
    """

    authorized = authz.auth_user
    config = None if body.config is None else _validated_config(body.config)
    # Merge the top-level convenience alias into config (issue #2148). The
    # update path does wholesale config replacement, so alias-only (no config)
    # would silently wipe every other key — reject it explicitly.
    if body.memory_limit_mb is not None:
        if config is None:
            raise _unprocessable("memory_limit_requires_config")
        config = _merge_memory_limit_alias(body.memory_limit_mb, config)
    try:
        server = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            name=body.name,
            config=config,
            game_port=body.game_port,
            slug=body.slug,
            authorize=authz.authorize,
        )
    except PermissionDeniedError as exc:
        # The caller lacks a permission the changed-key set requires (issue #458);
        # carry the missing code in the 403 ``permission`` member (#425/#555).
        raise _forbidden(exc.permission) from exc
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ServerNotStoppedError as exc:
        await _record_denied(
            recorder, ops.SERVER_UPDATE, authorized, community_id, server_id
        )
        raise _conflict("server_not_stopped") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the server.properties rewrite (issue #3998).
        await _record_denied(
            recorder, ops.SERVER_UPDATE, authorized, community_id, server_id
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_denied(
            recorder, ops.SERVER_UPDATE, authorized, community_id, server_id
        )
        raise _conflict("deletion_incomplete") from exc
    except ServerBusyError as exc:
        # A concurrent lifecycle op held the per-server lock past the acquire
        # budget (issue #876): a transient 409 the caller retries.
        raise _conflict("server_busy") from exc
    except InvalidServerNameError as exc:
        raise _unprocessable("invalid_server_name") from exc
    except InvalidSnapshotIntervalError as exc:
        raise _unprocessable("invalid_snapshot_interval") from exc
    except ConfigTooLargeError as exc:
        # The config fits as sent, but not with a memory_limit_mb alias of more
        # than 7 digits merged in (issue #5082).
        raise _unprocessable("config_too_large") from exc
    except RetiredConfigKeyError as exc:
        # The PATCH carried a retired platform key (``backup_interval_hours``,
        # #1840): the backup cadence moved to the general scheduler.
        raise _unprocessable("retired_config_key") from exc
    except InvalidMemoryLimitError as exc:
        # A per-server memory limit outside the accepted shape/range (#705).
        raise _unprocessable("invalid_memory_limit") from exc
    except InvalidCpuAllocationError as exc:
        # A per-server CPU allocation outside the accepted shape/range (#722).
        raise _unprocessable("invalid_cpu_allocation") from exc
    except PortOutOfRangeError as exc:
        # A new game_port outside the configured range (issue #311).
        raise _unprocessable("port_out_of_range") from exc
    except PortAlreadyTakenError as exc:
        # A new game_port already held by another server (issue #311).
        raise _conflict("port_taken") from exc
    except ServerPropertiesMissingError as exc:
        # The port rewrite found no server.properties to preserve (issue #2623).
        # Working-set state that is not what the platform expects — the same 409
        # posture as eula_not_accepted, not a 404 (the server itself exists) and
        # not a 422 (the request shape is fine). Normally raised by the pre-commit
        # check, so the row still holds its old port; the same 409 also covers the
        # narrow race where the file vanishes before the deferred write, and there
        # the committed row already carries the new port. That change stands, so
        # it is audited as the success path does (issue #3448); the audit row has
        # no detail column to mark the unwritten file, and the 409 tells the caller.
        if exc.committed:
            await _record(
                recorder, ops.SERVER_UPDATE, authorized, community_id, server_id
            )
        raise _conflict("server_properties_missing") from exc
    except FileTooLargeError as exc:
        # The server.properties rewrite would leave the file past 4 MiB, as
        # written or after the next start (issue #5125): refused before the
        # commit, so nothing changed and nothing is audited.
        raise _too_large() from exc
    except PlatformManagedKeyError as exc:
        # The rewrite would leave a file a Java the server may run on reads with
        # another platform key (issue #5128): refused before the commit, as the
        # 413 above, so nothing changed and nothing is audited.
        raise _platform_managed_key(exc) from exc
    except ServerFileStorageUnavailableError as exc:
        # The store failed the server.properties read before the commit (issue
        # #5125), as the resource-pack assign's read does (#3233): nothing
        # changed, so nothing is audited and the same request can be sent again.
        # A failure after the commit is WorkingSetSeedFailedError instead.
        raise _service_unavailable("storage_unavailable") from exc
    except ServerNameAlreadyExistsError as exc:
        raise _conflict("server_name_exists") from exc
    except InvalidSlugError as exc:
        # Slug failed the DNS-label format check or is a reserved word (issue #955).
        raise _unprocessable("invalid_slug") from exc
    except SlugAlreadyTakenError as exc:
        # Slug is already held by another server (issue #955).
        raise _conflict("slug_taken") from exc
    except WorkingSetSeedFailedError as exc:
        # Rewriting server.properties for the port or the overrides hit a storage
        # failure, or the lifecycle lock was lost before that rewrite (issue
        # #3927), surfaced as a mapped 503 (issue #311). That write is deferred to
        # after the commit (#1705), so the row already carries the change while
        # the file may not; re-issuing the update rewrites the file wherever it
        # still disagrees with the row (issue #2825). The overrides are the
        # exception once a config edit in between changed only other keys, such
        # as the memory limit: the re-issued config then neither changes them nor
        # equals the row's, so it does not write them; sending the stored config
        # does. The committed change stands, so it is audited as the success path
        # does (issue #3483).
        await _record(recorder, ops.SERVER_UPDATE, authorized, community_id, server_id)
        raise _service_unavailable("seed_failed") from exc
    await _record(
        recorder, ops.SERVER_UPDATE, authorized, community_id, server.id.value
    )
    return ServerResponse.from_entity(
        server,
        join_config,
        has_enabled_geyser=await _has_enabled_geyser(server, join_config, bedrock),
        has_enabled_backup_schedule=await backup_schedules.for_server(server.id),
    )


_SERVER_WORKER_PATH = "/communities/{community_id}/servers/{server_id}/worker"


@router.get(_SERVER_WORKER_PATH)
async def read_server_worker(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    authz: Annotated[
        DeferredAuthz,
        Depends(
            require_deferred_authz(
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ReadServerWorker, Depends(get_read_server_worker)],
) -> ServerWorkerBody:
    """The Worker the server is pinned to, or `null` for automatic (issue #4096).

    Needs `server:read` and `worker:manage`, which only the platform-admin flag
    gives: a member without it gets 403 naming the permission it lacks. A
    non-member, a platform admin included, gets 404, as does another
    community's server. The server read does not carry the pin.
    """

    try:
        worker_id = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            authorize=authz.authorize,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except PermissionDeniedError as exc:
        raise _forbidden(exc.permission) from exc
    return ServerWorkerBody(worker_id=None if worker_id is None else worker_id.value)


@router.put(_SERVER_WORKER_PATH)
async def set_server_worker(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    body: ServerWorkerBody,
    authz: Annotated[
        DeferredAuthz,
        Depends(
            require_deferred_authz(
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[SetServerWorker, Depends(get_set_server_worker)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> ServerWorkerBody:
    """Pin the server to a Worker, or back to automatic with `null` (issue #4096).

    A pinned server is placed only on that Worker: a start it cannot take is
    409 `pinned_worker_unavailable`, with `worker_state` `not_connected`,
    `draining` or `full`. Any well-formed id is accepted, a Worker that has not
    registered included. Needs `server:update` and `worker:manage`, which only
    the platform-admin flag gives (403 naming the one missing); a non-member
    gets 404. The server must be stopped and released: 409
    `server_not_stopped`, or 409 `server_assigned` while a stop still holds its
    Worker. Audited as `server:set_worker`.
    """

    try:
        await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            worker_id=None if body.worker_id is None else WorkerId(body.worker_id),
            authorize=authz.authorize,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except PermissionDeniedError as exc:
        raise _forbidden(exc.permission) from exc
    except ServerNotStoppedError as exc:
        await _record_denied(
            recorder, ops.SERVER_SET_WORKER, authz.auth_user, community_id, server_id
        )
        raise _conflict("server_not_stopped") from exc
    except ServerAssignedError as exc:
        await _record_denied(
            recorder, ops.SERVER_SET_WORKER, authz.auth_user, community_id, server_id
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_denied(
            recorder, ops.SERVER_SET_WORKER, authz.auth_user, community_id, server_id
        )
        raise _conflict("deletion_incomplete") from exc
    except ServerBusyError as exc:
        raise _conflict("server_busy") from exc
    await _record(
        recorder, ops.SERVER_SET_WORKER, authz.auth_user, community_id, server_id
    )
    return ServerWorkerBody(worker_id=body.worker_id)


@router.delete(
    "/communities/{community_id}/servers/{server_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_server(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("server:delete"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[DeleteServer, Depends(get_delete_server)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> None:
    await _delete(
        use_case, recorder, ops.SERVER_DELETE, authorized, community_id, server_id
    )
    await _record(recorder, ops.SERVER_DELETE, authorized, community_id, server_id)


async def _delete(
    use_case: DeleteServer,
    recorder: AuditRecorder,
    operation: str,
    authorized: AuthUser,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
) -> None:
    """Run ``DeleteServer``, translating its refusals (member and admin routes).

    A delete that failed after it began to remove Storage is audited as an
    ``error`` of ``operation`` (issue #3961).
    """

    try:
        try:
            await use_case(
                community_id=CommunityId(community_id),
                server_id=ServerId(server_id),
            )
        except ServerDeleteIncompleteError as exc:
            # The row stays, but the server's Storage changed, so the attempt is
            # recorded. The recorder writes in its own transaction, outside the
            # failed one and without the lifecycle lock. The failed step's error
            # then answers, as it does when nothing was removed.
            await recorder.record(
                AuditEvent(
                    operation=operation,
                    outcome=Outcome.ERROR,
                    actor_id=authorized.user_id.value,
                    community_id=community_id,
                    target_type=ops.TARGET_SERVER,
                    target_id=server_id,
                )
            )
            raise exc.cause
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ServerNotStoppedError as exc:
        await _record_denied(recorder, operation, authorized, community_id, server_id)
        raise _conflict("server_not_stopped") from exc
    except ServerAssignedError as exc:
        # At rest, but the stop still holds its Worker until the final snapshot
        # and the release (#1704). Not the retry-soon ``server_busy``: the hold can
        # last until the reconciler's release, so the detail names the remedy
        # (issue #3852).
        await _record_denied(recorder, operation, authorized, community_id, server_id)
        raise server_assigned() from exc
    except ServerBusyError as exc:
        # A concurrent lifecycle op held the per-server lock past the acquire
        # budget (issue #876): a transient 409 the caller retries.
        raise _conflict("server_busy") from exc
    except BackupStorageUnavailableError as exc:
        # The mandatory final-snapshot pack (#777) and the archive enumeration that
        # follows both drive the object store. The delete is fail-closed — the row is
        # untouched — so a store outage is a transient 503 the caller retries once the
        # store is back, not a generic 500 (issue #2378).
        raise _service_unavailable("storage_unavailable") from exc


@router.post("/communities/{community_id}/servers/{server_id}/start")
async def start_server(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("server:start"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[StartServer, Depends(get_start_server)],
    read_server: Annotated[ReadServer, Depends(get_read_server)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    join_config: Annotated[JoinHostnameConfig, Depends(get_join_hostname_config)],
    bedrock: Annotated[BedrockJoinability, Depends(get_bedrock_joinability)],
    backup_schedules: Annotated[
        EnabledBackupSchedules, Depends(get_enabled_backup_schedules)
    ],
    accept_eula: Annotated[bool, Query()] = False,
) -> ServerResponse:
    try:
        server = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            accept_eula=accept_eula,
            # The actor of the audit row the use case writes when the start adopts
            # a live instance (issue #4004).
            actor_id=authorized.user_id.value,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except _LIFECYCLE_FAILURES as exc:
        await _record_op_failure(
            recorder, ops.SERVER_START, authorized, community_id, server_id, exc
        )
        raise _lifecycle_http_error(exc, name_worker_state=True) from exc
    await _record(recorder, ops.SERVER_START, authorized, community_id, server.id.value)
    # Answer with the row as the launch left it (issue #3740): the use case
    # returns the entity it read before the launch, which lacks the JAR the
    # launch recorded as delivered and the Worker's reports of the start. The
    # read is here, not in the use case, so that its failure fails only this
    # response, not a scheduled start the Worker ran.
    server = await read_server(
        community_id=CommunityId(community_id), server_id=ServerId(server_id)
    )
    return ServerResponse.from_entity(
        server,
        join_config,
        has_enabled_geyser=await _has_enabled_geyser(server, join_config, bedrock),
        has_enabled_backup_schedule=await backup_schedules.for_server(server.id),
    )


@router.post("/communities/{community_id}/servers/{server_id}/stop")
async def stop_server(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("server:stop"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[StopServer, Depends(get_stop_server)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    join_config: Annotated[JoinHostnameConfig, Depends(get_join_hostname_config)],
    bedrock: Annotated[BedrockJoinability, Depends(get_bedrock_joinability)],
    backup_schedules: Annotated[
        EnabledBackupSchedules, Depends(get_enabled_backup_schedules)
    ],
    # Default false = today's graceful stop; ?force=true skips the Worker's
    # graceful path and kills the process immediately (issue #270).
    force: Annotated[bool, Query()] = False,
) -> ServerResponse:
    server = await _stop(
        use_case,
        recorder,
        ops.SERVER_STOP,
        authorized,
        community_id,
        server_id,
        force=force,
    )
    return ServerResponse.from_entity(
        server,
        join_config,
        has_enabled_geyser=await _has_enabled_geyser(server, join_config, bedrock),
        has_enabled_backup_schedule=await backup_schedules.for_server(server.id),
    )


async def _stop(
    use_case: StopServer,
    recorder: AuditRecorder,
    operation: str,
    authorized: AuthUser,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    *,
    force: bool,
) -> Server:
    """Run ``StopServer`` and audit it as ``operation`` (member and admin routes)."""

    try:
        server = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            force=force,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except _LIFECYCLE_FAILURES as exc:
        await _record_op_failure(
            recorder, operation, authorized, community_id, server_id, exc
        )
        raise _lifecycle_http_error(exc, name_worker_state=True) from exc
    await _record(recorder, operation, authorized, community_id, server.id.value)
    return server


@router.post("/communities/{community_id}/servers/{server_id}/release-without-snapshot")
async def release_server_without_snapshot(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("server:stop"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ReleaseHeldServer, Depends(get_release_held_server)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    join_config: Annotated[JoinHostnameConfig, Depends(get_join_hostname_config)],
    bedrock: Annotated[BedrockJoinability, Depends(get_bedrock_joinability)],
    backup_schedules: Annotated[
        EnabledBackupSchedules, Depends(get_enabled_backup_schedules)
    ],
) -> ServerResponse:
    """Release a server its Worker holds after refusing the final snapshot (#4055).

    Or one whose final snapshot keeps meeting the end of the Worker's session
    (``final_snapshot_failure`` = ``session_ended``, #4007).

    Not a ``/stop`` parameter: ``force`` means "kill now" only, and this gives up
    the progression since the last snapshot, so it has its own route, audit
    operation and confirmation. It sends the Worker nothing.
    """

    try:
        server = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except _LIFECYCLE_FAILURES as exc:
        await _record_op_failure(
            recorder,
            ops.SERVER_RELEASE_WITHOUT_SNAPSHOT,
            authorized,
            community_id,
            server_id,
            exc,
        )
        raise _lifecycle_http_error(exc) from exc
    await _record(
        recorder,
        ops.SERVER_RELEASE_WITHOUT_SNAPSHOT,
        authorized,
        community_id,
        server.id.value,
    )
    return ServerResponse.from_entity(
        server,
        join_config,
        has_enabled_geyser=await _has_enabled_geyser(server, join_config, bedrock),
        has_enabled_backup_schedule=await backup_schedules.for_server(server.id),
    )


@router.post("/communities/{community_id}/servers/{server_id}/restart")
async def restart_server(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("server:restart"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[RestartServer, Depends(get_restart_server)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    join_config: Annotated[JoinHostnameConfig, Depends(get_join_hostname_config)],
    bedrock: Annotated[BedrockJoinability, Depends(get_bedrock_joinability)],
    backup_schedules: Annotated[
        EnabledBackupSchedules, Depends(get_enabled_backup_schedules)
    ],
) -> ServerResponse:
    try:
        server = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except _LIFECYCLE_FAILURES as exc:
        await _record_op_failure(
            recorder, ops.SERVER_RESTART, authorized, community_id, server_id, exc
        )
        raise _lifecycle_http_error(exc, name_worker_state=True) from exc
    await _record(
        recorder, ops.SERVER_RESTART, authorized, community_id, server.id.value
    )
    return ServerResponse.from_entity(
        server,
        join_config,
        has_enabled_geyser=await _has_enabled_geyser(server, join_config, bedrock),
        has_enabled_backup_schedule=await backup_schedules.for_server(server.id),
    )


@router.post("/communities/{community_id}/servers/{server_id}/command")
async def send_server_command(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    body: ServerCommandRequest,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("server:command"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[SendServerCommand, Depends(get_send_server_command)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> ServerCommandResponse:
    try:
        output = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            line=body.line,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except _LIFECYCLE_FAILURES as exc:
        await _record_op_failure(
            recorder, ops.SERVER_COMMAND, authorized, community_id, server_id, exc
        )
        raise _lifecycle_http_error(exc) from exc
    await _record(recorder, ops.SERVER_COMMAND, authorized, community_id, server_id)
    return ServerCommandResponse(output=output)


# --- platform-admin cleanup (issue #3275) ------------------------------------


class AdminServerResponse(BaseModel):
    """What a platform admin sees of a server: enough to stop and delete it.

    ``name`` identifies the server to the admin and is the delete's typed
    confirmation. The two states and ``worker_assigned`` decide whether a stop or
    a delete applies: a delete needs the server at rest (``desired_state``
    ``stopped``, ``observed_state`` stopped, crashed or unknown) with no Worker
    still holding it, and under a stopped intent a stop applies only while one
    does. ``final_snapshot_refusal`` is the member read's: it says a refused
    final snapshot holds the server, so a stop that finds its Worker gone is
    worded as one that releases nothing (#4344). ``working_set_torn_worker_id``
    names the Worker that holds the server's working set torn, which holds the
    server until the admin clears it (#3204). Nothing of the server's content
    (configuration, join address, crash detail, backups) is here.
    """

    id: str
    name: str
    desired_state: str
    observed_state: str
    worker_assigned: bool
    final_snapshot_refusal: str | None
    working_set_torn_worker_id: str | None

    @classmethod
    def from_entity(cls, server: Server) -> "AdminServerResponse":
        return cls(
            id=str(server.id.value),
            name=server.name.value,
            desired_state=server.desired_state.value,
            observed_state=server.observed_state.value,
            worker_assigned=server.assigned_worker_id is not None,
            final_snapshot_refusal=(
                None
                if server.final_snapshot_refusal is None
                else server.final_snapshot_refusal.value
            ),
            working_set_torn_worker_id=(
                None
                if server.working_set_torn_worker_id is None
                else str(server.working_set_torn_worker_id.value)
            ),
        )


@router.get("/admin/communities/{community_id}/servers")
async def admin_list_servers(
    community_id: uuid.UUID,
    _admin: Annotated[User, Depends(require_platform_admin)],
    use_case: Annotated[ListServers, Depends(get_list_servers)],
) -> list[AdminServerResponse]:
    """List a community's servers for a platform admin, member or not (#3275).

    A read, so it records no audit event, like the other admin reads.
    """

    servers = await use_case(community_id=CommunityId(community_id))
    return [AdminServerResponse.from_entity(server) for server in servers]


class AdminServerStatisticsResponse(BaseModel):
    """The servers across every community, for the admin Overview (#4805).

    ``running`` counts the servers whose observed state is ``running``: what the
    Workers reported, not the placement load.
    """

    running: int


@router.get("/admin/servers/statistics")
async def admin_server_statistics(
    _admin: Annotated[User, Depends(require_platform_admin)],
    use_case: Annotated[CountRunningServers, Depends(get_count_running_servers)],
) -> AdminServerStatisticsResponse:
    """Count the servers observed running, in every community (#4805).

    A read, so it records no audit event, like the other admin reads.
    """

    return AdminServerStatisticsResponse(running=await use_case())


@router.post("/admin/communities/{community_id}/servers/{server_id}/stop")
async def admin_stop_server(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    admin: Annotated[User, Depends(require_platform_admin)],
    use_case: Annotated[StopServer, Depends(get_stop_server)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> AdminServerResponse:
    """Stop a community's server for a platform admin, member or not (#3275).

    The member route's graceful stop, with its answers and its stop budget: one
    server per request, recorded as ``server:admin_stop``.
    """

    server = await _stop(
        use_case,
        recorder,
        ops.SERVER_ADMIN_STOP,
        _admin_actor(admin),
        community_id,
        server_id,
        force=False,
    )
    return AdminServerResponse.from_entity(server)


@router.delete(
    "/admin/communities/{community_id}/servers/{server_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def admin_delete_server(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    admin: Annotated[User, Depends(require_platform_admin)],
    use_case: Annotated[DeleteServer, Depends(get_delete_server)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> None:
    """Delete a community's server for a platform admin, member or not (#3275).

    The member route's ``DeleteServer``, so the at-rest check and the storage
    retention of STORAGE.md Section 2.1 apply unchanged; recorded as
    ``server:admin_delete``.
    """

    await _delete(
        use_case,
        recorder,
        ops.SERVER_ADMIN_DELETE,
        _admin_actor(admin),
        community_id,
        server_id,
    )
    await _record(
        recorder,
        ops.SERVER_ADMIN_DELETE,
        _admin_actor(admin),
        community_id,
        server_id,
    )


@router.post(
    "/admin/communities/{community_id}/servers/{server_id}/clear-torn-working-set",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def admin_clear_torn_working_set(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    admin: Annotated[User, Depends(require_platform_admin)],
    use_case: Annotated[ClearTornWorkingSet, Depends(get_clear_torn_working_set)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> None:
    """Clear the mark that holds a server whose working set is torn (#3204).

    For a platform admin, member or not, once the set is recovered (STORAGE.md
    Section 4.7). Idempotent; recorded as ``server:admin_clear_torn_working_set``.
    """

    try:
        await use_case(
            community_id=CommunityId(community_id), server_id=ServerId(server_id)
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    await _record(
        recorder,
        ops.SERVER_ADMIN_CLEAR_TORN_WORKING_SET,
        _admin_actor(admin),
        community_id,
        server_id,
    )


def _admin_actor(admin: User) -> AuthUser:
    """The admin as the audit trail's actor (only its id is recorded)."""

    return AuthUser(
        user_id=CommunityUserId(admin.id.value),
        is_platform_admin=admin.is_platform_admin,
    )


async def _record(
    recorder: AuditRecorder,
    operation: str,
    authorized: AuthUser,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
) -> None:
    """Record a successful server operation (FR-AUD-1), fire-after-commit."""

    await recorder.record(
        AuditEvent(
            operation=operation,
            outcome=Outcome.SUCCESS,
            actor_id=authorized.user_id.value,
            community_id=community_id,
            target_type=ops.TARGET_SERVER,
            target_id=server_id,
        )
    )


async def _record_denied(
    recorder: AuditRecorder,
    operation: str,
    authorized: AuthUser,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
) -> None:
    """Record a refused server operation (DENIED), e.g. an export of a live server."""

    await recorder.record(
        AuditEvent(
            operation=operation,
            outcome=Outcome.DENIED,
            actor_id=authorized.user_id.value,
            community_id=community_id,
            target_type=ops.TARGET_SERVER,
            target_id=server_id,
        )
    )


# Failed lifecycle/command attempts worth a row (issue #131): a refused state
# transition (DENIED) or a transient fleet/provisioning failure (ERROR). Each
# entry maps the typed domain error to its audit outcome and HTTP rendering, so
# the four lifecycle/command routes share one classification and stay thin.
# ``ServerNotFoundError`` is excluded on purpose (a 404 keeps the
# no-existence-signal posture; it is not a security-relevant refusal of a real
# resource).
_LIFECYCLE_CLASSIFICATION: dict[type[Exception], tuple[Outcome, str]] = {
    InvalidLifecycleTransitionError: (Outcome.DENIED, "invalid_transition"),
    LifecycleTransitionConflictError: (Outcome.DENIED, "transition_conflict"),
    EulaNotAcceptedError: (Outcome.DENIED, "eula_not_accepted"),
    # A server whose create seed or import did not finish (issue #4065): its
    # working set is only what was written. No retry clears it; deleting the
    # server and creating or importing it again does.
    ServerCreationIncompleteError: (Outcome.DENIED, "creation_incomplete"),
    # A server whose delete got past its prune and whose row stayed (issue
    # #4813): only deleting it again clears it.
    ServerPartlyDeletedError: (Outcome.DENIED, "deletion_incomplete"),
    # A Worker holds the server's working set torn (issue #3204): no start is
    # sent until a platform admin recovers the set and clears the mark. The
    # reason is the one the Worker's own refusal answers.
    WorkingSetTornError: (Outcome.DENIED, "working_set_torn"),
    # StartServer holds the per-server lifecycle lock for its flip; if a gated op
    # holds it past the acquire budget the start is refused as a transient 409
    # ``server_busy`` (issue #876), the same retry-able conflict the gated routes
    # surface. Only start takes the lock, so stop/restart never raise this.
    ServerBusyError: (Outcome.DENIED, "server_busy"),
    # StartServer did not hydrate its Worker while that Worker's snapshot upload
    # of the server was still in flight (issue #3950). The start keeps its intent
    # and the Worker, and the reconciler retries it there: a start that is
    # pending, as after a refused hydrate.
    SnapshotUploadInFlightError: (Outcome.DENIED, "upload_in_flight"),
    # The start lost that lock before its flip (issue #3927): nothing started,
    # and the retry takes the lock afresh.
    LifecycleLockLostError: (Outcome.ERROR, "lifecycle_lock_lost"),
    CommandDispatchError: (Outcome.DENIED, "command_failed"),
    # A stop of a held server retried its final snapshot, and the Worker refused
    # it BUSY or UNAVAILABLE again (issue #3697): the server stays assigned, the
    # reconciler keeps retrying, and the operator may release it without the
    # snapshot instead.
    FinalSnapshotRefusedError: (Outcome.DENIED, "final_snapshot_refused"),
    ServerNotRunningError: (Outcome.DENIED, "server_not_running"),
    NoEligibleWorkerError: (Outcome.ERROR, "no_eligible_worker"),
    # The Worker a pinned server is placed on cannot take it (issue #4096): a
    # refusal, since the server runs nowhere else until the pin changes.
    PinnedWorkerUnavailableError: (Outcome.DENIED, "pinned_worker_unavailable"),
    WorkerUnavailableError: (Outcome.ERROR, "worker_unavailable"),
    # A stop of a server held by a refused final snapshot whose Worker is not
    # connected (issue #4111): it releases nothing, and the 503 says what does.
    HeldServerWorkerNotConnectedError: (Outcome.ERROR, "worker_unavailable"),
    # A stop that would release a server from a Worker that has not registered
    # with this process, within a grace of the listener's start (issue #3966):
    # it releases nothing, and the 503's Retry-After says when that grace ends.
    WorkerNotYetReconnectedError: (Outcome.ERROR, "worker_not_yet_reconnected"),
    JarProvisioningError: (Outcome.ERROR, "jar_unavailable"),
    # StartServer could not regenerate a player file a group change left stale
    # (issue #3223). Raised before the desired-state flip, so nothing started; a
    # storage failure is transient, and the retry makes the write again.
    WorkingSetSeedFailedError: (Outcome.ERROR, "seed_failed"),
    # ...unless a directory is at the file's name (issue #4608): no retry clears
    # that, so the start answers the reason the Worker's refusal of the same write
    # answers (issue #3299), and the user deletes the directory.
    LaunchFileIsADirectoryError: (Outcome.DENIED, "launch_file_is_a_directory"),
    # StartServer's EULA read or ``accept_eula`` write hit a store outage (issue
    # #3233). Both run before the desired-state flip, in a transaction that is
    # then rolled back, so nothing started and the retry repeats the same read or
    # rewrites the same ``eula.txt``.
    ServerFileStorageUnavailableError: (Outcome.ERROR, "storage_unavailable"),
}
_LIFECYCLE_FAILURES = tuple(_LIFECYCLE_CLASSIFICATION)
# The transient (ERROR) reasons render as 503; the refusals (DENIED) as 409.
_SERVICE_UNAVAILABLE_REASONS = {
    "lifecycle_lock_lost",
    "no_eligible_worker",
    WORKER_UNAVAILABLE_REASON,
    "worker_not_yet_reconnected",
    "jar_unavailable",
    "seed_failed",
    "storage_unavailable",
}


def _lifecycle_classification(exc: Exception) -> tuple[Outcome, str]:
    outcome, reason = _LIFECYCLE_CLASSIFICATION[type(exc)]
    # A failure the Worker classified into a sanitized category (issue #225)
    # carries its own reason (e.g. port_conflict / image_missing), surfacing it in
    # place of the generic command_failed. The raw daemon text is never the reason
    # (log-only), so no Worker internals leak. One of them, worker_unavailable
    # (issue #3673), is transient like a Worker that did not answer, so it takes
    # that reason's ERROR outcome and its 503.
    if isinstance(exc, CommandDispatchError) and exc.reason is not None:
        reason = exc.reason
        if reason in _SERVICE_UNAVAILABLE_REASONS:
            outcome = Outcome.ERROR
    return outcome, reason


HELD_SERVER_WORKER_NOT_CONNECTED_DETAIL = (
    "The server's Worker refused the stop or its final snapshot and is not "
    "connected, so the stop released nothing and the server stays held. It is "
    "released when the Worker returns and the stop completes there, when the "
    "Worker has stayed away for the reconciler's full grace, or when someone "
    "allowed to stop it releases it without the snapshot."
)


def _lifecycle_http_error(
    exc: Exception, *, name_worker_state: bool = False
) -> ProblemException:
    _, reason = _lifecycle_classification(exc)
    if isinstance(exc, PinnedWorkerUnavailableError):
        # Names why the pinned Worker cannot take the server (issue #4096).
        return problem(
            status.HTTP_409_CONFLICT,
            reason,
            extensions={"worker_state": exc.worker_state.value},
        )
    if isinstance(exc, WorkerNotYetReconnectedError):
        return problem(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            reason,
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )
    if reason in _SERVICE_UNAVAILABLE_REASONS:
        # Start, stop and restart name what the API knows about the Worker
        # (issue #3820): the reconciler skips the servers of one that is not
        # connected, while one that did not answer in time may still finish the
        # command, so the client words the two apart. The console keeps the
        # plain 503.
        if (
            name_worker_state
            and isinstance(exc, WorkerUnavailableError)
            and exc.worker_state is not None
        ):
            extensions = {"worker_state": exc.worker_state.value}
            if isinstance(exc, HeldServerWorkerNotConnectedError):
                extensions["detail"] = HELD_SERVER_WORKER_NOT_CONNECTED_DETAIL
            return problem(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                reason,
                extensions=extensions,
            )
        return _service_unavailable(reason)
    return _conflict(reason)


async def _record_op_failure(
    recorder: AuditRecorder,
    operation: str,
    authorized: AuthUser,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    exc: Exception,
) -> None:
    """Record a failed privileged server op (FR-AUD-1): DENIED or ERROR per ``exc``."""

    outcome, _ = _lifecycle_classification(exc)
    await recorder.record(
        AuditEvent(
            operation=operation,
            outcome=outcome,
            actor_id=authorized.user_id.value,
            community_id=community_id,
            target_type=ops.TARGET_SERVER,
            target_id=server_id,
        )
    )


def _validated_config(config: Any) -> dict[str, Any]:
    """Bound the client config blob before it is staged (issue #94)."""

    try:
        return validate_config(config)
    except ConfigTooLargeError as exc:
        raise _unprocessable("config_too_large") from exc
    except ConfigNullValueError as exc:
        raise _unprocessable("config_null_value") from exc
    except ConfigInvalidShapeError as exc:
        raise _unprocessable("config_invalid_shape") from exc


def _merge_memory_limit_alias(
    top_level: int | None, config: dict[str, Any]
) -> dict[str, Any]:
    """Merge the top-level ``memory_limit_mb`` alias into *config* (#1849/#2148).

    When both the alias and ``config['memory_limit_mb']`` are present with
    *different* values, raise 422 ``memory_limit_conflict``; identical values
    are harmless and accepted silently.
    """

    if top_level is None:
        return config
    if MEMORY_LIMIT_CONFIG_KEY in config:
        if config[MEMORY_LIMIT_CONFIG_KEY] != top_level:
            raise _unprocessable("memory_limit_conflict")
        return config
    config[MEMORY_LIMIT_CONFIG_KEY] = top_level
    return config


def _unprocessable(reason: str) -> ProblemException:
    return problem(status.HTTP_422_UNPROCESSABLE_CONTENT, reason)


def _platform_managed_key(exc: PlatformManagedKeyError) -> ProblemException:
    # The reason and ``key`` member the files API answers for a write of
    # server.properties that changes a platform-managed key (issue #5128).
    return problem(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        "platform_managed_key",
        extensions={"key": exc.key},
    )


def _service_unavailable(reason: str) -> ProblemException:
    # Placement found no Worker, or the assigned Worker is gone / timed out: a
    # transient fleet-capacity condition, not a client-state conflict. 503 tells
    # the client to retry once the fleet has capacity again (FR-WRK-3/4).
    return problem(status.HTTP_503_SERVICE_UNAVAILABLE, reason)


def _seed_failed_with_server(exc: WorkingSetSeedFailedError) -> ProblemException:
    # A create or import whose row committed (issue #4068): the 503 names the
    # server it created, which the caller can open and delete, as its 201 would
    # have returned it. A server a delete removed before the creation ended is
    # not named: there is nothing left to open (issue #4416).
    if exc.server_deleted:
        return _service_unavailable("seed_failed")
    return problem(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "seed_failed",
        extensions={"server_id": exc.server_id},
    )


def _conflict(reason: str) -> ProblemException:
    return problem(status.HTTP_409_CONFLICT, reason)


def _forbidden(permission: str) -> ProblemException:
    # The update gate denied a specific permission (issue #458); carry its code in
    # the ``permission`` extension member so the Web UI can name what is missing
    # (#425/#555). ``reason`` stays the stable ``"forbidden"`` code.
    return problem(
        status.HTTP_403_FORBIDDEN, "forbidden", extensions={"permission": permission}
    )


def _too_large() -> ProblemException:
    # The uploaded import archive (or its cumulative extracted size / entry count)
    # exceeded the caps reused from the upload path (issue #262).
    return problem(status.HTTP_413_CONTENT_TOO_LARGE, "file_too_large")


def _not_found() -> ProblemException:
    # Keep the no-existence-signal posture (Section 6.4): a server outside this
    # community 404s the same as a wholly unknown one.
    return problem(status.HTTP_404_NOT_FOUND, "not_found")
