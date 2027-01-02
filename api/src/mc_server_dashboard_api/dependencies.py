"""The request-scoped wiring: providers that bind adapters to Ports.

Edge wiring (ARCHITECTURE.md Section 2.1); ``app.py`` builds the process-wide
adapters these read off app state. Routers depend on the provider functions here via
FastAPI's ``Depends``; tests override the providers to inject fakes.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache, partial
from typing import Annotated, Any, NamedTuple

from fastapi import Depends, Request, WebSocket, WebSocketException, status
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from starlette.requests import HTTPConnection

from mc_server_dashboard_api.audit.adapters.clock import (
    SystemClock as AuditSystemClock,
)
from mc_server_dashboard_api.audit.adapters.name_resolver import SqlAlchemyNameResolver
from mc_server_dashboard_api.audit.adapters.query import SqlAlchemyAuditQuery
from mc_server_dashboard_api.audit.adapters.recorder import LoggingAuditRecorder
from mc_server_dashboard_api.audit.adapters.writer import SqlAlchemyAuditWriter
from mc_server_dashboard_api.audit.application.list_audit_log import ListAuditLog
from mc_server_dashboard_api.audit.domain.name_resolver import NameResolver
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
from mc_server_dashboard_api.community.adapters.clock import (
    SystemClock as CommunitySystemClock,
)
from mc_server_dashboard_api.community.adapters.permission_checker import (
    RepositoryMembershipVisibility,
    RoleGrantPermissionChecker,
)
from mc_server_dashboard_api.community.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as CommunityUnitOfWork,
)
from mc_server_dashboard_api.community.adapters.user_directory import (
    IdentityUserDirectory,
)
from mc_server_dashboard_api.community.application.list_all_communities import (
    ListAllCommunities,
)
from mc_server_dashboard_api.community.application.list_my_communities import (
    ListMyCommunities,
)
from mc_server_dashboard_api.community.application.manage_community import (
    DeleteCommunity,
    ReadCommunity,
    RenameCommunity,
)
from mc_server_dashboard_api.community.application.manage_grant import (
    CreateGrant,
    ListGrants,
    RevokeGrant,
)
from mc_server_dashboard_api.community.application.manage_membership import (
    AddMember,
    ListMembers,
    RemoveMember,
    SetMemberRoles,
)
from mc_server_dashboard_api.community.application.manage_role import (
    CreateRole,
    DeleteRole,
    ListRoles,
    ReadRole,
    UpdateRole,
)
from mc_server_dashboard_api.community.application.provision_community import (
    ProvisionCommunity,
)
from mc_server_dashboard_api.community.application.read_my_permissions import (
    ReadMyEffectivePermissions,
)
from mc_server_dashboard_api.community.domain.permission_checker import (
    MembershipVisibility,
    PermissionChecker,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    CommunityId,
    Permission,
    ResourceRef,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    UserId as CommunityUserId,
)
from mc_server_dashboard_api.config import (
    BruteForceSettings,
    PasswordSettings,
    RegistrationSettings,
    Settings,
    TokenSettings,
)
from mc_server_dashboard_api.core.adapters.database import (
    SqlAlchemyDatabasePing,
    create_session_factory,
    is_transient_database_error,
)
from mc_server_dashboard_api.core.adapters.readiness import (
    FlagControlPlaneReadiness,
)
from mc_server_dashboard_api.core.domain.health import DatabasePing
from mc_server_dashboard_api.core.domain.readiness import ControlPlaneReadiness
from mc_server_dashboard_api.dataplane.api.condition_order import ConditionWriteOrder
from mc_server_dashboard_api.dataplane.api.uploads import SnapshotUploads
from mc_server_dashboard_api.download_cookie import (
    DOWNLOAD_COOKIE_NAME,
    remember_download_cookie,
)
from mc_server_dashboard_api.fleet.adapters.assigned_server_stopper import (
    ServersAssignedServerStopper,
)
from mc_server_dashboard_api.fleet.adapters.clock import (
    SystemClock as FleetSystemClock,
)
from mc_server_dashboard_api.fleet.adapters.credential import credential_matches
from mc_server_dashboard_api.fleet.adapters.drain_store import (
    SqlAlchemyWorkerDrainStore,
)
from mc_server_dashboard_api.fleet.application.list_workers import ListWorkers
from mc_server_dashboard_api.fleet.application.set_worker_drain import SetWorkerDrain
from mc_server_dashboard_api.fleet.domain.control_plane import (
    ControlPlane as FleetControlPlane,
)
from mc_server_dashboard_api.fleet.domain.real_time_events import RealTimeEvents
from mc_server_dashboard_api.fleet.domain.registry import WorkerRegistry
from mc_server_dashboard_api.http_problem import ProblemException, problem
from mc_server_dashboard_api.identity.adapters.client_ip import (
    resolve_client_ip,
)
from mc_server_dashboard_api.identity.adapters.clock import SystemClock
from mc_server_dashboard_api.identity.adapters.common_passwords import (
    load_common_passwords,
)
from mc_server_dashboard_api.identity.adapters.login_attempt_store import (
    SqlAlchemyLoginAttemptStore,
)
from mc_server_dashboard_api.identity.adapters.login_failure_delay import (
    FixedLoginFailureDelay,
)
from mc_server_dashboard_api.identity.adapters.password_hasher import (
    Argon2PasswordHasher,
    BcryptPasswordHasher,
)
from mc_server_dashboard_api.identity.adapters.sleeper import AsyncioSleeper
from mc_server_dashboard_api.identity.adapters.token_service import JwtTokenService
from mc_server_dashboard_api.identity.adapters.unit_of_work import SqlAlchemyUnitOfWork
from mc_server_dashboard_api.identity.application.admin_create_user import (
    AdminCreateUser,
)
from mc_server_dashboard_api.identity.application.admin_delete_user import (
    AdminDeleteUser,
)
from mc_server_dashboard_api.identity.application.authenticate_download_grant import (
    AuthenticateDownloadGrant,
)
from mc_server_dashboard_api.identity.application.authenticate_request import (
    AuthenticateRequest,
    Authentication,
)
from mc_server_dashboard_api.identity.application.change_password import ChangePassword
from mc_server_dashboard_api.identity.application.delete_account import DeleteAccount
from mc_server_dashboard_api.identity.application.list_sessions import ListSessions
from mc_server_dashboard_api.identity.application.list_users import ListUsers
from mc_server_dashboard_api.identity.application.login import DummyPasswordHash, Login
from mc_server_dashboard_api.identity.application.logout import Logout
from mc_server_dashboard_api.identity.application.refresh_session import RefreshSession
from mc_server_dashboard_api.identity.application.register_user import RegisterUser
from mc_server_dashboard_api.identity.application.restore_session import RestoreSession
from mc_server_dashboard_api.identity.application.revoke_other_sessions import (
    RevokeOtherSessions,
)
from mc_server_dashboard_api.identity.application.revoke_session import RevokeSession
from mc_server_dashboard_api.identity.application.set_platform_admin import (
    SetPlatformAdmin,
)
from mc_server_dashboard_api.identity.application.set_user_active import SetUserActive
from mc_server_dashboard_api.identity.application.update_profile import UpdateProfile
from mc_server_dashboard_api.identity.domain.brute_force import BruteForceConfig
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.identity.domain.errors import (
    InvalidAccessTokenError,
    InvalidDownloadCookieError,
    InvalidDownloadGrantError,
)
from mc_server_dashboard_api.identity.domain.password_hasher import PasswordHasher
from mc_server_dashboard_api.identity.domain.password_policy import (
    PRESETS,
    PasswordPolicy,
)
from mc_server_dashboard_api.identity.domain.registration import RegistrationConfig
from mc_server_dashboard_api.identity.domain.token_service import TokenService
from mc_server_dashboard_api.identity.domain.value_objects import (
    UserId as IdentityUserId,
)
from mc_server_dashboard_api.servers.adapters.author_directory import (
    IdentityAuthorDirectory,
)
from mc_server_dashboard_api.servers.adapters.backup_store import (
    StorageBackupStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.bedrock_tunnel_credentials import (
    FleetBedrockTunnelCredentials,
)
from mc_server_dashboard_api.servers.adapters.clock import (
    SystemClock as ServersSystemClock,
)
from mc_server_dashboard_api.servers.adapters.control_plane import (
    FleetControlPlaneAdapter,
)
from mc_server_dashboard_api.servers.adapters.cronsim_next_run_calculator import (
    CronsimNextRunCalculator,
)
from mc_server_dashboard_api.servers.adapters.deleted_server_reclaim import (
    FleetDeletedServerReclaim,
)
from mc_server_dashboard_api.servers.adapters.file_store import (
    StorageFileStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.jar_provisioner import (
    CatalogJarProvisioner,
)
from mc_server_dashboard_api.servers.adapters.lifecycle_lock import PgLifecycleLock
from mc_server_dashboard_api.servers.adapters.loader_versions import (
    CatalogLoaderVersions,
)
from mc_server_dashboard_api.servers.adapters.mojang_player_directory import (
    MojangPlayerDirectory,
)
from mc_server_dashboard_api.servers.adapters.store_generation import (
    StorageGenerationReader,
)
from mc_server_dashboard_api.servers.adapters.store_ownership import (
    StorageStoreOwnership,
)
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.adapters.version_validator import (
    CatalogVersionValidator,
)
from mc_server_dashboard_api.servers.application.archive_validation import (
    ADMITTED_PLUGIN_AND_PACK_UPLOADS,
    ArchiveUploadAdmission,
)
from mc_server_dashboard_api.servers.application.backups import (
    ClearBackupRetention,
    CreateBackup,
    DeleteBackup,
    DownloadBackup,
    GlobalBackupStatistics,
    ListBackups,
    PruneScheduledBackups,
    RestoreBackup,
    ServerBackupStatistics,
    SetBackupRetention,
    UploadBackup,
)
from mc_server_dashboard_api.servers.application.catalog import (
    CheckPluginUpdate,
    CheckUpdates,
    GetCatalogProject,
    InstallFromCatalog,
    ListPluginDependencies,
    SearchCatalog,
    UpdatePlugin,
)
from mc_server_dashboard_api.servers.application.client_modpack import (
    DownloadClientModpack,
    DownloadClientMrpack,
    ListClientMods,
)
from mc_server_dashboard_api.servers.application.export_import import (
    ExportServer,
    ImportServer,
    ResolveServerExport,
)
from mc_server_dashboard_api.servers.application.files import (
    DeleteFile,
    DownloadFile,
    ListDir,
    ListFileVersions,
    MakeDir,
    ReadFile,
    ReadFileVersion,
    RenameFile,
    RollbackFile,
    SearchFiles,
    UploadFile,
    WriteFile,
)
from mc_server_dashboard_api.servers.application.game_sessions import (
    ListGameSessions,
)
from mc_server_dashboard_api.servers.application.groups import (
    AddPlayer,
    AttachGroup,
    CreateGroup,
    DeleteGroup,
    DetachGroup,
    ListGroups,
    ListGroupServers,
    ListServerGroups,
    LookUpPlayer,
    ReadGroup,
    RemovePlayer,
    RenameGroup,
)
from mc_server_dashboard_api.servers.application.lifecycle import (
    RestartServer,
    SendServerCommand,
    StartServer,
    StopServer,
    StopServersAssignedToWorker,
)
from mc_server_dashboard_api.servers.application.manage_server import (
    BedrockJoinability,
    CountRunningServers,
    CreateServer,
    DeleteServer,
    EnabledBackupSchedules,
    ListServers,
    LookupServerCommunity,
    ReadServer,
    UpdateServer,
)
from mc_server_dashboard_api.servers.application.modpack import (
    CreateServerFromModpack,
    GetModpackProject,
    SearchModpacks,
)
from mc_server_dashboard_api.servers.application.plugin_resolution import (
    ApplyPluginResolution,
    ResolvePluginDependencies,
)
from mc_server_dashboard_api.servers.application.plugins import (
    GetPlugin,
    InstallPlugin,
    ListPlugins,
    RemovePlugin,
    SetPluginSide,
    TogglePlugin,
    ValidatePluginSet,
)
from mc_server_dashboard_api.servers.application.port_availability import (
    CheckPort,
    ListAvailablePorts,
)
from mc_server_dashboard_api.servers.application.release_held_server import (
    ReleaseHeldServer,
)
from mc_server_dashboard_api.servers.application.resource_packs import (
    AssignResourcePack,
    DeleteResourcePack,
    DownloadResourcePack,
    GetResourcePackAssignment,
    ListResourcePacks,
    UnassignResourcePack,
    UploadResourcePack,
)
from mc_server_dashboard_api.servers.application.schedules import (
    CreateSchedule,
    DeleteSchedule,
    ListScheduleRuns,
    ListSchedules,
    PreviewSchedule,
    ReadSchedule,
    UpdateSchedule,
)
from mc_server_dashboard_api.servers.application.server_worker import (
    ReadServerWorker,
    SetServerWorker,
)
from mc_server_dashboard_api.servers.application.snapshot_scheduler import (
    SnapshotServer,
)
from mc_server_dashboard_api.servers.application.torn_working_set import (
    ClearTornWorkingSet,
)
from mc_server_dashboard_api.servers.domain.backup_store import (
    BackupArchiveStore,
)
from mc_server_dashboard_api.servers.domain.bedrock_tunnel import (
    BedrockTunnelCredentials,
    BedrockTunnelSync,
    NullBedrockTunnelCredentials,
    NullBedrockTunnelSync,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogProvider,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    ControlPlane as ServersControlPlane,
)
from mc_server_dashboard_api.servers.domain.file_store import (
    FileStore as ServersFileStore,
)
from mc_server_dashboard_api.servers.domain.plugin_cache_store import (
    PluginCacheStore,
)
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.resource_pack_store import (
    ResourcePackStore,
)
from mc_server_dashboard_api.servers.domain.server_properties import RCON_PORT
from mc_server_dashboard_api.servers.domain.store_capacity import StoreCapacity
from mc_server_dashboard_api.servers.domain.value_objects import WorkingSetCondition
from mc_server_dashboard_api.storage.domain.port import Storage
from mc_server_dashboard_api.versions.adapters.clock import (
    SystemClock as VersionsSystemClock,
)
from mc_server_dashboard_api.versions.adapters.http_jar_fetcher import HttpxJarFetcher
from mc_server_dashboard_api.versions.adapters.server_jar_references import (
    ServerJarReferences,
)
from mc_server_dashboard_api.versions.adapters.storage_jar_pool import StorageJarPool
from mc_server_dashboard_api.versions.application.catalog_refresh import CatalogRefresh
from mc_server_dashboard_api.versions.application.ensure_jar import EnsureJar
from mc_server_dashboard_api.versions.application.jar_gc import RunJarPoolGc
from mc_server_dashboard_api.versions.application.jar_pool_stats import GetJarPoolStats
from mc_server_dashboard_api.versions.application.list_versions import (
    ListServerTypes,
    ListVersions,
)
from mc_server_dashboard_api.versions.domain.cache import CacheInvalidator
from mc_server_dashboard_api.versions.domain.catalog import VersionCatalog
from mc_server_dashboard_api.versions.domain.value_objects import (
    ServerType as CatalogServerType,
)

_logger = logging.getLogger(__name__)


def get_engine(connection: HTTPConnection) -> AsyncEngine:
    """Return the async engine the app factory stored on application state.

    Typed as :class:`HTTPConnection` (the shared base of ``Request`` and
    ``WebSocket``) so the same dependency injects on both HTTP and WebSocket
    routes: the engine lives on ``app.state``, which is connection-scoped and
    reachable identically over either transport.
    """

    engine: AsyncEngine = connection.app.state.engine
    return engine


def get_lifecycle_lock(request: Request) -> PgLifecycleLock:
    """Assemble the per-server :class:`LifecycleLock`.

    Backed by a PostgreSQL session-level advisory lock on a dedicated connection
    from the shared engine, so it serializes a start against an at-rest-gated
    operation in any process on the same database.
    """

    return PgLifecycleLock(engine=get_engine(request))


def get_settings(request: Request) -> Settings:
    """Return the resolved settings the app factory stored on application state."""

    settings: Settings = request.app.state.settings
    return settings


def get_worker_credential(request: Request) -> str | None:
    """Return the shared Worker credential the data plane authenticates against.

    The secret from ``control.worker_credential`` (CONFIGURATION.md Section 5.1),
    resolved from app state so ``require_worker_credential`` can inject it via
    ``Depends`` rather than reading settings itself — a test can then substitute it
    through ``dependency_overrides`` like any other provider. ``None``
    when no credential is configured (the control plane is disabled).
    """

    return get_settings(request).control.worker_credential


def get_storage(request: Request) -> Storage:
    """Return the process-wide :class:`Storage` Port adapter from app state.

    Bound to the config-selected backend by the app factory; the data-plane
    endpoints stream hydrate/snapshot bytes through it.
    """

    storage: Storage = request.app.state.storage
    return storage


_MAX_CONCURRENT_TRANSFERS = 4


def get_transfer_semaphore(request: Request) -> asyncio.Semaphore:
    """Return the per-process transfer admission semaphore.

    Caps the number of concurrent data-plane transfers (hydrate downloads +
    snapshot uploads) so a transfer storm cannot saturate the event loop and
    starve latency-sensitive paths (login, file reads).
    """

    state = request.app.state
    sem: asyncio.Semaphore | None = getattr(state, "transfer_semaphore", None)
    if sem is None:
        sem = asyncio.Semaphore(_MAX_CONCURRENT_TRANSFERS)
        state.transfer_semaphore = sem
    return sem


def get_snapshot_uploads(request: Request) -> SnapshotUploads:
    """Return the per-process count of snapshot uploads in flight.

    The data plane counts each upload in it, and every start that hydrates a
    Worker waits in it for that Worker's uploads, so both must get this one
    instance. The app factory creates it; this falls back to creating it only for
    an app that was not built by the factory.
    """

    state = request.app.state
    uploads: SnapshotUploads | None = getattr(state, "snapshot_uploads", None)
    if uploads is None:
        uploads = SnapshotUploads()
        state.snapshot_uploads = uploads
    return uploads


def get_condition_write_order(request: Request) -> ConditionWriteOrder:
    """Return the per-process order of the working-set condition writes.

    Every snapshot publish of a server must get this one instance, or it orders
    nothing. The app factory creates it; this falls back to creating it only for
    an app that was not built by the factory.
    """

    state = request.app.state
    order: ConditionWriteOrder | None = getattr(state, "condition_write_order", None)
    if order is None:
        order = ConditionWriteOrder()
        state.condition_write_order = order
    return order


def get_archive_upload_admission(request: Request) -> ArchiveUploadAdmission:
    """Return the per-process archive-upload admission.

    One instance for the four archive upload doors -- the backup upload, the
    files upload with ``extract``, the server import and the
    creation from a modpack -- so the limit counts their archive
    uploads together, as one pool validates them all.
    """

    state = request.app.state
    admission: ArchiveUploadAdmission | None = getattr(
        state, "archive_upload_admission", None
    )
    if admission is None:
        admission = ArchiveUploadAdmission()
        state.archive_upload_admission = admission
    return admission


def get_plugin_and_pack_upload_admission(request: Request) -> ArchiveUploadAdmission:
    """Return the per-process plugin and resource-pack upload admission.

    One instance for the plugin upload and the resource-pack upload, so the limit
    counts their uploads together, as the archive-validation pool reads them all.
    It is not the archive uploads' admission, so neither kind takes the other's
    slots.
    """

    state = request.app.state
    admission: ArchiveUploadAdmission | None = getattr(
        state, "plugin_and_pack_upload_admission", None
    )
    if admission is None:
        admission = ArchiveUploadAdmission(ADMITTED_PLUGIN_AND_PACK_UPLOADS)
        state.plugin_and_pack_upload_admission = admission
    return admission


def get_version_catalog(request: Request) -> VersionCatalog:
    """Return the process-wide :class:`VersionCatalog` from app state.

    Built once by the app factory (with its in-process manifest cache, FR-VER-2);
    the catalog endpoints and the ensure-on-start use case read it.
    """

    catalog: VersionCatalog = request.app.state.version_catalog
    return catalog


def get_list_versions(
    catalog: Annotated[VersionCatalog, Depends(get_version_catalog)],
) -> ListVersions:
    """Assemble the :class:`ListVersions` use case (catalog read, FR-VER-1)."""

    return ListVersions(catalog=catalog)


def get_list_server_types() -> ListServerTypes:
    """Assemble the :class:`ListServerTypes` use case (catalog read, FR-VER-1)."""

    return ListServerTypes()


def get_ensure_jar(
    request: Request,
    catalog: Annotated[VersionCatalog, Depends(get_version_catalog)],
) -> EnsureJar:
    """Assemble the :class:`EnsureJar` use case (ensure-on-start, FR-VER-3).

    Binds the catalog, the httpx2 JAR downloader, and the versions ``JarPool`` seam
    bound to the process-wide storage ``JarStore`` (content-addressed reuse).
    """

    return EnsureJar(
        catalog=catalog,
        fetcher=HttpxJarFetcher(),
        pool=StorageJarPool(jars=get_storage(request)),
    )


def get_catalog_refresh(request: Request) -> CatalogRefresh:
    """Assemble the :class:`CatalogRefresh` use case (manual refresh).

    Binds the catalog's manifest-cache invalidator and the per-type source-prefix
    map the app factory stored on app state; the route is platform-admin gated.
    """

    invalidator: CacheInvalidator = request.app.state.version_cache_invalidator
    prefixes: dict[CatalogServerType, str] = request.app.state.version_source_prefixes
    return CatalogRefresh(invalidator=invalidator, prefixes=prefixes)


def get_jar_pool_stats(request: Request) -> GetJarPoolStats:
    """Assemble the :class:`GetJarPoolStats` use case (JAR-pool stats)."""

    return GetJarPoolStats(pool=StorageJarPool(jars=get_storage(request)))


def get_jar_pool_gc(request: Request) -> RunJarPoolGc:
    """Assemble the :class:`RunJarPoolGc` use case (JAR-pool GC).

    The pool seam over storage's ``JarStore`` (list + delete) plus the live
    reference set read from server rows (the ``ServerJarReferences`` adapter over
    the servers repository). The same use case the periodic loop drives, gated on
    the same store owner marker the lifespan claimed, and starting
    where the last pass of either ended.
    """

    session_factory = create_session_factory(get_engine(request))
    return RunJarPoolGc(
        pool=StorageJarPool(jars=get_storage(request)),
        references=ServerJarReferences(uow=ServersUnitOfWork(session_factory)),
        clock=VersionsSystemClock(),
        ownership=request.app.state.store_ownership,
        resume_point=request.app.state.jar_gc_resume_point,
    )


# An async lookup of a server's recorded resolved-JAR content key (SHA-256), or
# None if unset. The data-plane hydrate endpoint uses it to inject ``server.jar``
# into the working-set tar.
ResolvedJarLookup = Callable[[uuid.UUID, uuid.UUID], Awaitable[str | None]]


def get_resolved_jar_lookup(request: Request) -> ResolvedJarLookup:
    """Provide a lookup of a server's recorded resolved-JAR content key.

    Reads the server row's ``config`` blob for the JAR reference StartServer
    recorded (``JAR_KEY_CONFIG_FIELD``). Returns ``None`` when the server is unknown
    or has no resolved JAR yet, so the hydrate endpoint sends the working set alone.
    """

    from mc_server_dashboard_api.servers.domain.value_objects import (
        JAR_KEY_CONFIG_FIELD,
    )
    from mc_server_dashboard_api.servers.domain.value_objects import (
        ServerId as ServersServerId,
    )

    session_factory = create_session_factory(get_engine(request))

    async def _lookup(community_id: uuid.UUID, server_id: uuid.UUID) -> str | None:
        async with ServersUnitOfWork(session_factory) as uow:
            server = await uow.servers.get_by_id(ServersServerId(server_id))
        if server is None or server.community_id.value != community_id:
            return None
        value = server.config.get(JAR_KEY_CONFIG_FIELD)
        return value if isinstance(value, str) else None

    return _lookup


@dataclass(frozen=True)
class WorkerAssignment:
    """A server's assigned Worker, as the data plane reads it.

    ``awaiting_hydrate`` is the row's mark that this Worker is not known to hold
    the store's working set: it has not hydrated the server under the assignment
    yet, or a re-sent start marked it for a new hydrate that has
    not cleared the mark. Its scratch may be older than the store.
    """

    worker_id: str
    awaiting_hydrate: bool


# An async lookup of a server's current assignment, or None if unassigned. The
# data-plane snapshot endpoint uses it to refuse a publish from a worker other than
# the assigned one, to let the assigned one publish on a stale base, and to refuse
# every publish that names the assigned worker, or no worker, while that worker is
# not known to hold the server's working set (``awaiting_hydrate``).
AssignedWorkerLookup = Callable[
    [uuid.UUID, uuid.UUID], Awaitable[WorkerAssignment | None]
]


def get_assigned_worker_lookup(request: Request) -> AssignedWorkerLookup:
    """Provide a lookup of a server's current assignment.

    Returns the ``assigned_worker_id`` value (as a string) and the row's
    ``awaiting_hydrate`` mark when the server exists and belongs to the given
    community, or ``None`` when the server is unknown, belongs to a different
    community, or has no assignment. One read, so the two agree.

    Reads through the app's dedicated assignment-fence engine, not the shared
    pool: the snapshot commit runs this lookup while it holds the
    storage per-server publish lock, and a lifecycle operation can hold the
    shared pool's connections while it waits on that lock (a start holds its
    lifecycle-lock and unit-of-work connections across a storage write).
    """

    from mc_server_dashboard_api.servers.domain.value_objects import (
        ServerId as ServersServerId,
    )

    engine: AsyncEngine = request.app.state.assignment_fence_engine
    session_factory = create_session_factory(engine)

    async def _lookup(
        community_id: uuid.UUID, server_id: uuid.UUID
    ) -> WorkerAssignment | None:
        async with ServersUnitOfWork(session_factory) as uow:
            server = await uow.servers.get_by_id(ServersServerId(server_id))
        if server is None or server.community_id.value != community_id:
            return None
        if server.assigned_worker_id is None:
            return None
        return WorkerAssignment(
            worker_id=str(server.assigned_worker_id.value),
            awaiting_hydrate=server.awaiting_hydrate,
        )

    return _lookup


# An async write of a server's working-set condition: what the
# data plane's refusal of a snapshot publish said, or ``None`` once a publish
# committed.
WorkingSetConditionWriter = Callable[
    [uuid.UUID, uuid.UUID, WorkingSetCondition | None], Awaitable[None]
]


def get_working_set_condition_writer(request: Request) -> WorkingSetConditionWriter:
    """Provide the write of a server's working-set condition.

    One transaction per write, on the shared engine, built with the real-time
    event bus so a row it changes is announced once it commits. The snapshot
    publish calls it once ``commit_snapshot`` has returned or raised, so it
    holds no storage lock, and the uploads a start or a stop waits for hold no
    unit of work (``uploads.py``): the reason for the fence's own engine does not apply.
    """

    from mc_server_dashboard_api.servers.domain.value_objects import (
        CommunityId as ServersCommunityId,
    )
    from mc_server_dashboard_api.servers.domain.value_objects import (
        ServerId as ServersServerId,
    )

    session_factory = create_session_factory(get_engine(request))
    real_time_events = request.app.state.real_time_events

    async def _write(
        community_id: uuid.UUID,
        server_id: uuid.UUID,
        condition: WorkingSetCondition | None,
    ) -> None:
        async with ServersUnitOfWork(session_factory, real_time_events) as uow:
            await uow.servers.set_working_set_condition(
                ServersCommunityId(community_id), ServersServerId(server_id), condition
            )
            await uow.commit()

    return _write


def get_worker_registry(request: Request) -> WorkerRegistry:
    """Return the process-wide WorkerRegistry stored on application state.

    The same instance is fed by the control-plane gRPC server and read by the
    platform-admin endpoint, so both observe one live view of the fleet.
    """

    registry: WorkerRegistry = request.app.state.worker_registry
    return registry


def get_real_time_events(websocket: WebSocket) -> RealTimeEvents:
    """Return the process-wide in-process real-time event bus from app state.

    The same instance the control-plane gRPC servicer publishes onto; the
    WebSocket events endpoint subscribes through it (FR-MON-1..4). Injected from
    the ``WebSocket`` connection, the only consumer of this Port.
    """

    bus: RealTimeEvents = websocket.app.state.real_time_events
    return bus


ServerCommunityLookup = Callable[..., Awaitable[uuid.UUID | None]]


def get_server_community_lookup(websocket: WebSocket) -> ServerCommunityLookup:
    """Provide a lookup of which community a server belongs to, by id.

    The community-scoped events stream reads a firehose of every server's status
    events and routes each by community; this resolves a worker-reported server
    id (the UUID's text form) to its owning community UUID, or ``None`` when the
    id is unknown or not a UUID. Injected from the ``WebSocket`` connection (the
    only consumer); the endpoint caches results per connection to bound queries.
    """

    from mc_server_dashboard_api.servers.domain.value_objects import (
        ServerId as ServersServerId,
    )

    engine: AsyncEngine = websocket.app.state.engine
    session_factory = create_session_factory(engine)
    use_case = LookupServerCommunity(uow=ServersUnitOfWork(session_factory))

    async def _lookup(*, server_id: str) -> uuid.UUID | None:
        try:
            sid = ServersServerId(uuid.UUID(server_id))
        except ValueError:
            return None
        community = await use_case(server_id=sid)
        return community.value if community is not None else None

    return _lookup


def get_list_workers(
    registry: Annotated[WorkerRegistry, Depends(get_worker_registry)],
) -> ListWorkers:
    """Assemble the :class:`ListWorkers` use case (platform-admin only)."""

    return ListWorkers(registry=registry)


def get_set_worker_drain(
    request: Request,
    registry: Annotated[WorkerRegistry, Depends(get_worker_registry)],
    control_plane: Annotated[ServersControlPlane, Depends(get_servers_control_plane)],
) -> SetWorkerDrain:
    """Assemble the :class:`SetWorkerDrain` use case (platform-admin only)."""

    session_factory = create_session_factory(get_engine(request))
    return SetWorkerDrain(
        registry=registry,
        stopper=ServersAssignedServerStopper(
            stop_servers=StopServersAssignedToWorker(
                uow=ServersUnitOfWork(
                    session_factory, request.app.state.real_time_events
                ),
                clock=ServersSystemClock(),
                control_plane=control_plane,
                stop_intents=request.app.state.stop_intents,
                start_intent_lock=request.app.state.start_intent_lock,
            )
        ),
        drain_store=SqlAlchemyWorkerDrainStore(
            session_factory, clock=FleetSystemClock()
        ),
        locks=request.app.state.worker_drain_locks,
    )


def get_database_ping(request: Request) -> DatabasePing:
    """Bind the :class:`DatabasePing` Port to its SQLAlchemy adapter."""

    return SqlAlchemyDatabasePing(get_engine(request))


def get_control_plane_readiness(request: Request) -> ControlPlaneReadiness:
    """Bind the :class:`ControlPlaneReadiness` Port from the enabled+started flags.

    Enabled is config; started is the ``grpc_started`` flag the app factory sets
    on app state once the control-plane gRPC server has started. When
    the control plane is disabled the component is trivially ready.
    """

    enabled = get_settings(request).control.enabled
    started = bool(getattr(request.app.state, "grpc_started", False))
    return FlagControlPlaneReadiness(enabled=enabled, started=started)


def get_metrics_session_factory(
    request: Request,
) -> async_sessionmaker[AsyncSession]:
    """Provide a short-lived session factory for the /metrics scrape query."""

    return create_session_factory(get_engine(request))


def get_audit_recorder(request: Request) -> AuditRecorder:
    """Bind the must-not-raise :class:`AuditRecorder` (FR-AUD-2).

    Wraps the SQLAlchemy ``AuditWriter`` (own short transaction per write,
    independent of any business UoW) in the logging recorder that swallows write
    failures. Routes inject this and call it *after* their UoW commit with a typed
    :class:`AuditEvent`.
    """

    session_factory = create_session_factory(get_engine(request))
    return LoggingAuditRecorder(
        SqlAlchemyAuditWriter(session_factory, clock=AuditSystemClock())
    )


def get_list_audit_log(request: Request) -> ListAuditLog:
    """Assemble the :class:`ListAuditLog` use case (audit query, FR-AUD-3)."""

    session_factory = create_session_factory(get_engine(request))
    return ListAuditLog(query=SqlAlchemyAuditQuery(session_factory))


def get_audit_name_resolver(request: Request) -> NameResolver:
    """Assemble the audit read-time :class:`NameResolver`.

    Resolves the audit page's actor/target/community ids to display names against
    the live user/server/community tables.
    """

    session_factory = create_session_factory(get_engine(request))
    return SqlAlchemyNameResolver(session_factory)


def _build_password_hasher(password: PasswordSettings) -> PasswordHasher:
    """Construct the PasswordHasher adapter named by ``auth.password.hash``."""

    if password.hash == "bcrypt":
        return BcryptPasswordHasher()
    return Argon2PasswordHasher()


# A throwaway value to derive the dummy verification hash from. Verifying a real
# password against this hash always fails; its only purpose is to give the
# unknown-user login path the same cost as a wrong-password verify.
_DUMMY_VERIFY_PLAINTEXT = "dummy-password-for-timing-equalization"

# One dummy hash per algorithm, shared by every login of the process. Created
# here rather than on first use so concurrent first logins cannot each get their
# own; the KDF work waits for the first login.
_DUMMY_PASSWORD_HASHES = {
    "argon2": DummyPasswordHash(Argon2PasswordHasher(), _DUMMY_VERIFY_PLAINTEXT),
    "bcrypt": DummyPasswordHash(BcryptPasswordHasher(), _DUMMY_VERIFY_PLAINTEXT),
}


@lru_cache(maxsize=1)
def _common_passwords() -> frozenset[str]:
    """Load the common-password blocklist once and reuse it across requests."""

    return load_common_passwords()


def _build_password_policy(password: PasswordSettings) -> PasswordPolicy:
    """Build the pure :class:`PasswordPolicy` from the selected strength preset."""

    preset = PRESETS[password.policy]
    common = _common_passwords() if preset.check_common_list else frozenset()
    # bcrypt ignores bytes past 72; cap the effective byte length so two passwords
    # sharing a 72-byte prefix cannot collide. argon2 has no such limit.
    max_bytes = 72 if password.hash == "bcrypt" else None
    return PasswordPolicy(
        min_length=preset.min_length,
        max_length=password.max_length,
        max_bytes=max_bytes,
        require_complexity=preset.require_complexity,
        complexity_classes=preset.complexity_classes,
        check_common_list=preset.check_common_list,
        forbid_user_info=preset.forbid_user_info,
        forbid_simple_patterns=preset.forbid_simple_patterns,
        common_passwords=common,
    )


def build_registration_config(
    registration: RegistrationSettings,
) -> RegistrationConfig:
    """Map the ``auth.registration.*`` knobs to the domain config value."""

    return RegistrationConfig(
        open=registration.open,
        ip_limit_enabled=registration.ip_limit_enabled,
        ip_threshold=registration.ip_threshold,
        ip_window=dt.timedelta(seconds=registration.ip_window_seconds),
    )


def get_register_user(request: Request) -> RegisterUser:
    """Assemble the :class:`RegisterUser` use case from config-selected adapters.

    Binds the per-IP registration cap to the same ``login_attempt``-backed store
    FR-AUTH-4's login throttle uses.
    """

    settings = get_settings(request)
    session_factory = create_session_factory(get_engine(request))
    return RegisterUser(
        uow=SqlAlchemyUnitOfWork(session_factory),
        hasher=_build_password_hasher(settings.auth.password),
        clock=SystemClock(),
        policy=_build_password_policy(settings.auth.password),
        attempts=SqlAlchemyLoginAttemptStore(session_factory),
        registration=build_registration_config(settings.auth.registration),
    )


def get_change_password(request: Request) -> ChangePassword:
    """Assemble the :class:`ChangePassword` use case from config-selected adapters."""

    settings = get_settings(request)
    session_factory = create_session_factory(get_engine(request))
    clock = SystemClock()
    return ChangePassword(
        uow=SqlAlchemyUnitOfWork(session_factory),
        hasher=_build_password_hasher(settings.auth.password),
        clock=clock,
        policy=_build_password_policy(settings.auth.password),
        tokens=_build_token_service(settings.auth.token, clock),
        refresh_ttl=dt.timedelta(seconds=settings.auth.token.refresh_ttl_seconds),
    )


def get_update_profile(request: Request) -> UpdateProfile:
    """Assemble the :class:`UpdateProfile` use case from config-selected adapters."""

    session_factory = create_session_factory(get_engine(request))
    return UpdateProfile(
        uow=SqlAlchemyUnitOfWork(session_factory),
        clock=SystemClock(),
    )


def get_delete_account(request: Request) -> DeleteAccount:
    """Assemble the :class:`DeleteAccount` use case from config-selected adapters.

    The unit of work binds the community-ownership seam on its own session, so
    the self-delete guard can refuse a community owner without identity
    importing community.
    """

    session_factory = create_session_factory(get_engine(request))
    settings = get_settings(request)
    return DeleteAccount(
        uow=SqlAlchemyUnitOfWork(session_factory),
        hasher=_build_password_hasher(settings.auth.password),
        clock=SystemClock(),
    )


def get_list_users(request: Request) -> ListUsers:
    """Assemble the :class:`ListUsers` use case (platform-admin only)."""

    session_factory = create_session_factory(get_engine(request))
    return ListUsers(uow=SqlAlchemyUnitOfWork(session_factory))


def get_set_user_active(request: Request) -> SetUserActive:
    """Assemble the :class:`SetUserActive` use case (platform-admin only)."""

    session_factory = create_session_factory(get_engine(request))
    return SetUserActive(
        uow=SqlAlchemyUnitOfWork(session_factory),
        clock=SystemClock(),
    )


def get_admin_delete_user(request: Request) -> AdminDeleteUser:
    """Assemble the :class:`AdminDeleteUser` use case (platform-admin only).

    The unit of work binds the community-ownership seam on its own session, so
    the admin delete refuses a community owner, the same as the self-delete
    guard.
    """

    session_factory = create_session_factory(get_engine(request))
    return AdminDeleteUser(
        uow=SqlAlchemyUnitOfWork(session_factory),
        clock=SystemClock(),
    )


def get_set_platform_admin(request: Request) -> SetPlatformAdmin:
    """Assemble the :class:`SetPlatformAdmin` use case (platform-admin only)."""

    session_factory = create_session_factory(get_engine(request))
    return SetPlatformAdmin(
        uow=SqlAlchemyUnitOfWork(session_factory),
        clock=SystemClock(),
    )


def get_admin_create_user(request: Request) -> AdminCreateUser:
    """Assemble the :class:`AdminCreateUser` use case (platform-admin only).

    Reuses the same password policy and hasher as open registration, but carries
    none of its abuse controls: the admin path is exempt from the open flag and
    never touches the per-IP registration cap.
    """

    settings = get_settings(request)
    session_factory = create_session_factory(get_engine(request))
    return AdminCreateUser(
        uow=SqlAlchemyUnitOfWork(session_factory),
        hasher=_build_password_hasher(settings.auth.password),
        clock=SystemClock(),
        policy=_build_password_policy(settings.auth.password),
    )


def _build_token_service(token: TokenSettings, clock: SystemClock) -> TokenService:
    """Construct the JWT TokenService adapter from ``auth.token.*``.

    The signing key is required to mount the auth endpoints; the app factory
    enforces that at startup, so it is non-None here.
    """

    assert token.signing_key is not None
    return JwtTokenService(
        signing_key=token.signing_key,
        algorithm=token.algorithm,
        access_ttl=dt.timedelta(seconds=token.access_ttl_seconds),
        download_grant_ttl=dt.timedelta(seconds=token.download_grant_ttl_seconds),
        download_cookie_ttl=dt.timedelta(seconds=token.download_cookie_ttl_seconds),
        clock=clock,
    )


def build_brute_force_config(brute_force: BruteForceSettings) -> BruteForceConfig:
    """Map the ``auth.brute_force.*`` knobs to the domain config value."""

    return BruteForceConfig(
        enabled=brute_force.enabled,
        username_threshold=brute_force.username_threshold,
        username_window=dt.timedelta(seconds=brute_force.username_window_seconds),
        ip_threshold=brute_force.ip_threshold,
        ip_window=dt.timedelta(seconds=brute_force.ip_window_seconds),
        lockout_base=dt.timedelta(seconds=brute_force.lockout_base_seconds),
        lockout_max=dt.timedelta(seconds=brute_force.lockout_max_seconds),
        delay=dt.timedelta(milliseconds=brute_force.delay_ms),
    )


def get_login(request: Request) -> Login:
    """Assemble the :class:`Login` use case from config-selected adapters."""

    settings = get_settings(request)
    clock = SystemClock()
    session_factory = create_session_factory(get_engine(request))
    brute_force = build_brute_force_config(settings.auth.brute_force)
    return Login(
        uow=SqlAlchemyUnitOfWork(session_factory),
        attempts=SqlAlchemyLoginAttemptStore(session_factory),
        brute_force=brute_force,
        hasher=_build_password_hasher(settings.auth.password),
        dummy_password_hash=_DUMMY_PASSWORD_HASHES[settings.auth.password.hash],
        tokens=_build_token_service(settings.auth.token, clock),
        clock=clock,
        failure_delay=FixedLoginFailureDelay(
            delay=brute_force.delay, sleeper=AsyncioSleeper()
        ),
        refresh_ttl=dt.timedelta(seconds=settings.auth.token.refresh_ttl_seconds),
        registration=build_registration_config(settings.auth.registration),
    )


def get_client_ip(request: Request) -> str | None:
    """Resolve the trustworthy client IP for the request (SECURITY.md Section 4).

    Honors the forwarded-for header only from configured trusted peers; otherwise
    the immediate socket peer. Feeds the per-IP brute-force counter.
    """

    proxy = get_settings(request).auth.proxy
    peer_ip = request.client.host if request.client is not None else None
    return resolve_client_ip(
        peer_ip=peer_ip,
        # Every header line, in order: the right-most untrusted hop counts.
        forwarded_for=",".join(request.headers.getlist("x-forwarded-for")),
        trust_forwarded_headers=proxy.trust_forwarded_headers,
        trusted_proxies=proxy.trusted_proxies,
    )


def get_refresh_session(request: Request) -> RefreshSession:
    """Assemble the :class:`RefreshSession` use case from config-selected adapters."""

    settings = get_settings(request)
    clock = SystemClock()
    session_factory = create_session_factory(get_engine(request))
    return RefreshSession(
        uow=SqlAlchemyUnitOfWork(session_factory),
        tokens=_build_token_service(settings.auth.token, clock),
        clock=clock,
        refresh_ttl=dt.timedelta(seconds=settings.auth.token.refresh_ttl_seconds),
        reuse_grace=dt.timedelta(
            seconds=settings.auth.token.refresh_reuse_grace_seconds
        ),
    )


def get_restore_session(request: Request) -> RestoreSession:
    """Assemble the :class:`RestoreSession` use case (non-rotating bootstrap)."""

    settings = get_settings(request)
    clock = SystemClock()
    session_factory = create_session_factory(get_engine(request))
    return RestoreSession(
        uow=SqlAlchemyUnitOfWork(session_factory),
        tokens=_build_token_service(settings.auth.token, clock),
        clock=clock,
    )


def get_logout(request: Request) -> Logout:
    """Assemble the :class:`Logout` use case from config-selected adapters."""

    settings = get_settings(request)
    clock = SystemClock()
    session_factory = create_session_factory(get_engine(request))
    return Logout(
        uow=SqlAlchemyUnitOfWork(session_factory),
        tokens=_build_token_service(settings.auth.token, clock),
        clock=clock,
    )


def get_list_sessions(request: Request) -> ListSessions:
    """Assemble the :class:`ListSessions` use case (session listing)."""

    session_factory = create_session_factory(get_engine(request))
    return ListSessions(
        uow=SqlAlchemyUnitOfWork(session_factory),
        clock=SystemClock(),
    )


def get_revoke_session(request: Request) -> RevokeSession:
    """Assemble the :class:`RevokeSession` use case (revoke one)."""

    session_factory = create_session_factory(get_engine(request))
    return RevokeSession(
        uow=SqlAlchemyUnitOfWork(session_factory),
        clock=SystemClock(),
    )


def get_revoke_other_sessions(request: Request) -> RevokeOtherSessions:
    """Assemble the :class:`RevokeOtherSessions` use case (everywhere-else)."""

    settings = get_settings(request)
    clock = SystemClock()
    session_factory = create_session_factory(get_engine(request))
    return RevokeOtherSessions(
        uow=SqlAlchemyUnitOfWork(session_factory),
        tokens=_build_token_service(settings.auth.token, clock),
        clock=clock,
    )


def get_authenticate_request(request: Request) -> AuthenticateRequest:
    """Assemble the :class:`AuthenticateRequest` use case (current-user lookup)."""

    settings = get_settings(request)
    session_factory = create_session_factory(get_engine(request))
    return AuthenticateRequest(
        uow=SqlAlchemyUnitOfWork(session_factory),
        tokens=_build_token_service(settings.auth.token, SystemClock()),
    )


def get_token_service(request: Request) -> TokenService:
    """The :class:`TokenService` Port, for routes that mint a download grant."""

    return _build_token_service(get_settings(request).auth.token, SystemClock())


def get_authenticate_download_grant(request: Request) -> AuthenticateDownloadGrant:
    """Assemble the :class:`AuthenticateDownloadGrant` use case."""

    settings = get_settings(request)
    session_factory = create_session_factory(get_engine(request))
    return AuthenticateDownloadGrant(
        uow=SqlAlchemyUnitOfWork(session_factory),
        tokens=_build_token_service(settings.auth.token, SystemClock()),
    )


# Extracts the ``Authorization: Bearer <token>`` header. ``auto_error=False`` hands
# a missing/blank header to this module, so every refusal is the same 401.
_bearer_scheme = HTTPBearer(auto_error=False)


# The ``request.state`` attribute :func:`has_body_credential` leaves the user it
# authenticated under, for :func:`get_current_user` to take instead of verifying
# the same token again. ``request.state`` is Starlette's documented store for a
# request's own data (https://www.starlette.io/requests/#other-state); it lives
# in the request scope, so the body-limit middleware and the route read one store.
_AUTHENTICATED_USER_STATE = "mcsd_authenticated_user"


async def has_body_credential(request: Request) -> bool:
    """Whether ``request`` carries a valid credential, from its headers alone.

    The body-limit middleware's check (``http_body_limit``): a
    request that does keeps its route's body limit, one that does not is held to
    the anonymous limit. It decides nothing else -- the route's own dependencies
    still answer the request -- and it never raises.

    A valid credential is the Worker credential (compared as
    :func:`~mc_server_dashboard_api.dataplane.api.transfers.require_worker_credential`
    compares it) or a user access token that :class:`AuthenticateRequest`
    accepts, whose user is then left on ``request.state`` for
    :func:`get_current_user`. A token it rejects, of any kind, is no credential.

    A token whose user could not be looked up because the database is
    unavailable (``is_transient_database_error``) counts as a
    credential: the use case verifies the token's signature and expiry before it
    looks the user up, so only the holder of a token this API signed gets there,
    and holding that caller to the anonymous limit would answer a legitimate
    upload 413 for an outage. The route's own authentication meets the outage
    after the read and answers it as it always has. Any other failure is logged
    and is no credential.
    """

    credentials = await _bearer_scheme(request)
    if credentials is None:
        return False
    try:
        worker_credential = get_worker_credential(request)
        if worker_credential is not None and credential_matches(
            credentials.credentials, worker_credential
        ):
            return True
        authentication = await _authenticate_body_token(
            request, credentials.credentials
        )
    except InvalidAccessTokenError:
        return False
    except Exception as exc:
        if is_transient_database_error(exc):
            _logger.warning(
                "body limit: the database is unavailable to look up a signed "
                "token's user (%s); its route's limit applies",
                type(exc).__name__,
            )
            return True
        _logger.exception("body limit: could not check the request's credential")
        return False
    setattr(request.state, _AUTHENTICATED_USER_STATE, authentication.user)
    return True


async def _authenticate_body_token(request: Request, token: str) -> Authentication:
    """Verify ``token`` as :func:`get_current_user` does, outside injection.

    :func:`has_body_credential` runs in the body-limit middleware, at the request's
    first body read and outside dependency injection, so it
    builds the use case itself, and the ``dependency_overrides`` a test gives
    the route do not reach it; such a test substitutes this instead, as the
    events socket's tests do ``_authenticate_ws``.
    """

    return await get_authenticate_request(request)(access_token=token)


async def get_current_user(
    request: Request,
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)
    ],
    use_case: Annotated[AuthenticateRequest, Depends(get_authenticate_request)],
) -> User:
    """FastAPI dependency: the authenticated user behind a Bearer access token.

    Every protected endpoint depends on this. A missing, malformed, or expired
    token is a uniform 401 (no detail that aids enumeration).

    A request whose body was read had its token verified then
    (:func:`has_body_credential`); its user is taken from there rather than
    verified a second time. Any other request -- a GET, a route that reads its
    body itself after its dependencies -- is verified here.
    """

    authenticated: User | None = getattr(request.state, _AUTHENTICATED_USER_STATE, None)
    if authenticated is not None:
        return authenticated
    if credentials is None:
        raise _unauthenticated()
    try:
        return (await use_case(access_token=credentials.credentials)).user
    except InvalidAccessTokenError as exc:
        raise _unauthenticated() from exc


def _unauthenticated() -> ProblemException:
    return problem(
        status.HTTP_401_UNAUTHORIZED,
        "invalid_token",
        headers={"WWW-Authenticate": "Bearer"},
    )


_WS_TOKEN_SUBPROTOCOL = "access_token"


def _ws_access_token(websocket: WebSocket) -> str | None:
    """Resolve the Bearer access token from a WebSocket handshake.

    Browsers cannot set ``Authorization`` on a WebSocket upgrade, so the token
    is carried in the ``Sec-WebSocket-Protocol`` subprotocol header as the
    element following the ``access_token`` marker (RFC 6455 compliant).  The
    ``Authorization: Bearer`` header is also honoured for non-browser clients
    (and the test client).
    """

    header = websocket.headers.get("authorization")
    if header is not None and header.startswith("Bearer "):
        return header[len("Bearer ") :]
    subprotocols: list[str] = websocket.scope.get("subprotocols", [])
    try:
        idx = subprotocols.index(_WS_TOKEN_SUBPROTOCOL)
    except ValueError:
        return None
    if idx + 1 < len(subprotocols):
        return subprotocols[idx + 1]
    return None


def ws_accept_subprotocol(websocket: WebSocket) -> str | None:
    """Return ``access_token`` if the client offered it, else ``None``.

    Called at accept time so the server echoes the marker subprotocol back to
    the client (RFC 6455 requires the accepted subprotocol to be one of those
    offered by the client).
    """

    subprotocols: list[str] = websocket.scope.get("subprotocols", [])
    if _WS_TOKEN_SUBPROTOCOL in subprotocols:
        return _WS_TOKEN_SUBPROTOCOL
    return None


# How long one database read of an open events socket may take before the
# socket is closed ``1013``: the relay's re-checks, snapshots and
# membership lookups. Each is a few indexed queries that answer in
# milliseconds; one still waiting after this long is waiting on a frozen
# database. Unbounded, an open socket would deliver nothing for as long as the
# freeze lasts. It bounds the wait, not the abandoned read's cleanup
# (:func:`ws_database_read`). The reads before accept are bounded by
# :data:`WS_HANDSHAKE_DEADLINE_SECONDS` instead.
WS_DATABASE_TIMEOUT_SECONDS = 10.0

# How long an events socket's handshake may take, from its start to accept,
# before it is refused ``1013``. Every database read before accept —
# the authentication, then the gate — shares this one budget, and the accept
# re-checks it. It is the app's own bound on the handshake before accept, kept
# below the 10 s ``open_timeout`` of uvicorn's legacy ``websockets`` backend
# (``ws="websockets"``), so the refusal reaches the client before that backend
# drops the connection, and the app never accepts a connection it has already
# given up on. The backend ``serve.py``'s ``ws="auto"`` selects,
# websockets-sansio, has no such server-side open timeout.
WS_HANDSHAKE_DEADLINE_SECONDS = 8.0


@dataclass(frozen=True)
class WsHandshakeDeadline:
    """The instant an events socket's handshake runs out of time.

    ``expires_at`` is on ``clock``, a monotonic clock in seconds.
    """

    expires_at: float
    clock: Callable[[], float] = time.monotonic

    def remaining(self) -> float:
        """The seconds left before the deadline, never negative."""

        return max(0.0, self.expires_at - self.clock())

    def expired(self) -> bool:
        """Whether the deadline has passed."""

        return self.clock() >= self.expires_at


def get_ws_handshake_deadline() -> WsHandshakeDeadline:
    """Start the deadline of an events socket's handshake.

    Resolved once per connection — FastAPI caches a dependency for the
    connection — and first by :func:`get_current_user_ws`, so the deadline
    starts as the handshake does and every phase before accept shares it.
    """

    return WsHandshakeDeadline(time.monotonic() + WS_HANDSHAKE_DEADLINE_SECONDS)


class WsDatabaseUnavailableError(Exception):
    """An events socket's database read could not be answered; already logged.

    The socket is refused (at the handshake) or closed (mid-stream) ``1013``.
    """


async def ws_database_read[T](
    read: Callable[[], Awaitable[T]],
    *,
    outcome: str,
    deadline: WsHandshakeDeadline | None = None,
) -> T:
    """Await an events socket's database ``read``, bounded and outage-aware.

    A transient database failure, or no answer within
    :data:`WS_DATABASE_TIMEOUT_SECONDS` — or, for a read before accept, before
    the handshake's ``deadline`` — raises
    :class:`WsDatabaseUnavailableError` after one WARNING line with no
    traceback: an outage says nothing about the user's access and is not a bug. Any
    other error propagates. ``outcome`` names what the ``1013``
    does.

    The read runs as its own task, abandoned at the bound — cancelled, not
    awaited — and so is it when the caller is cancelled. Against a frozen
    database a cancelled query does not end: the driver's cleanup (a cancel
    request, a rollback) waits on the same database, so awaiting it would last
    as long as the freeze does. Only the caller's wait is bounded, not
    the cleanup: the abandoned task, and the pooled connection it holds, live
    on until the database answers or the connection's transport fails, which
    for a database that stays unreachable can be indefinitely.
    """

    timeout = WS_DATABASE_TIMEOUT_SECONDS if deadline is None else deadline.remaining()
    task = asyncio.ensure_future(read())
    try:
        done, _pending = await asyncio.wait({task}, timeout=timeout)
    except BaseException:
        _abandon(task)
        raise
    if not done:
        _abandon(task)
        if deadline is None:
            _logger.warning(
                "events socket %s (1013): no answer within %g s",
                outcome,
                WS_DATABASE_TIMEOUT_SECONDS,
            )
        else:
            log_handshake_deadline_passed(outcome)
        raise WsDatabaseUnavailableError
    try:
        return task.result()
    except Exception as exc:
        if not is_transient_database_error(exc):
            raise
        _logger.warning(
            "events socket %s (1013): database unavailable (%s)",
            outcome,
            type(exc).__name__,
        )
        raise WsDatabaseUnavailableError from None


# Abandoned reads still running (:func:`ws_database_read`). The event loop keeps
# only weak references to tasks, so nothing else is guaranteed to keep one alive
# until it finishes; each is removed once its outcome has been consumed.
_abandoned_reads: set[asyncio.Future[Any]] = set()


def _abandon(task: asyncio.Future[Any]) -> None:
    """Cancel ``task`` without awaiting it; hold it until it finishes."""

    task.cancel()
    _abandoned_reads.add(task)
    task.add_done_callback(_forget_abandoned)


def _forget_abandoned(task: asyncio.Future[Any]) -> None:
    """Release a finished abandoned read, discarding its outcome.

    Retrieving it keeps the event loop from logging an error the abandoned
    read raised on its way out as never retrieved.
    """

    _abandoned_reads.discard(task)
    if not task.cancelled():
        task.exception()


def log_handshake_deadline_passed(outcome: str) -> None:
    """Log the one WARNING line of a handshake out of time."""

    _logger.warning(
        "events socket %s (1013): the %g s handshake deadline passed",
        outcome,
        WS_HANDSHAKE_DEADLINE_SECONDS,
    )


async def get_current_user_ws(
    websocket: WebSocket,
    deadline: Annotated[WsHandshakeDeadline, Depends(get_ws_handshake_deadline)],
) -> Authentication | None:
    """The authentication behind a WebSocket handshake, or ``None``.

    Returns ``None`` for a missing/malformed/expired token rather than raising:
    a WebSocket route must reject by closing the connection with a policy code
    (it cannot return an HTTP status once the upgrade is in flight), so the route
    decides the close, not an exception (REQUIREMENTS.md Section 6.13). The result
    carries the token's expiry, at which the route ends the session.

    The one exception is a database that cannot answer while loading the user
    — a transient failure or no answer before the handshake's
    ``deadline``: it says nothing about the
    token, so it is not ``None`` (``4401``) but a refusal with ``1013`` (Try
    Again Later), logged as one line rather than surfacing as an
    unhandled-exception traceback. It is raised as ``WebSocketException``,
    which the framework turns into a close before accept — the route body
    never runs.
    """

    try:
        return await ws_database_read(
            partial(_authenticate_ws, websocket),
            outcome="handshake refused",
            deadline=deadline,
        )
    except WsDatabaseUnavailableError:
        raise WebSocketException(code=status.WS_1013_TRY_AGAIN_LATER) from None


async def _authenticate_ws(websocket: WebSocket) -> Authentication | None:
    """Authenticate the token a WebSocket was opened with, as REST does per request."""

    token = _ws_access_token(websocket)
    if token is None:
        return None
    settings: Settings = websocket.app.state.settings
    engine: AsyncEngine = websocket.app.state.engine
    use_case = AuthenticateRequest(
        uow=SqlAlchemyUnitOfWork(create_session_factory(engine)),
        tokens=_build_token_service(settings.auth.token, SystemClock()),
    )
    try:
        return await use_case(access_token=token)
    except InvalidAccessTokenError:
        return None


WsReauthentication = Callable[[], Awaitable[Authentication | None]]


def get_ws_reauthentication(websocket: WebSocket) -> WsReauthentication:
    """Provide a re-run of the handshake's authentication, for mid-stream use.

    REST authenticates every request, so a deactivated or deleted account is
    rejected on its next call; an events WebSocket outlives its handshake, so
    it calls this on every re-authorization to apply the very same check to
    the token it was opened with. ``None`` is REST's 401. A database
    failure propagates as raised: the relay decides what it means mid-stream.
    """

    return partial(_authenticate_ws, websocket)


def get_membership_visibility(connection: HTTPConnection) -> MembershipVisibility:
    """Bind the Layer-1 :class:`MembershipVisibility` Port to its evaluator.

    Typed as :class:`HTTPConnection` so it injects on both HTTP and WebSocket
    routes; the WebSocket events endpoints gate on this Port.
    """

    session_factory = create_session_factory(get_engine(connection))
    return RepositoryMembershipVisibility(CommunityUnitOfWork(session_factory))


def get_permission_checker(connection: HTTPConnection) -> PermissionChecker:
    """Bind the Layer-2 :class:`PermissionChecker` Port to the role+grant evaluator.

    Typed as :class:`HTTPConnection` so it injects on both HTTP and WebSocket
    routes; the WebSocket events endpoints gate on this Port.
    """

    session_factory = create_session_factory(get_engine(connection))
    return RoleGrantPermissionChecker(CommunityUnitOfWork(session_factory))


def get_provision_community(request: Request) -> ProvisionCommunity:
    """Assemble the :class:`ProvisionCommunity` use case (platform-admin only)."""

    session_factory = create_session_factory(get_engine(request))
    return ProvisionCommunity(
        uow=CommunityUnitOfWork(session_factory),
        clock=CommunitySystemClock(),
    )


def get_read_community(request: Request) -> ReadCommunity:
    """Assemble the :class:`ReadCommunity` use case."""

    session_factory = create_session_factory(get_engine(request))
    return ReadCommunity(uow=CommunityUnitOfWork(session_factory))


def get_rename_community(request: Request) -> RenameCommunity:
    """Assemble the :class:`RenameCommunity` use case."""

    session_factory = create_session_factory(get_engine(request))
    return RenameCommunity(
        uow=CommunityUnitOfWork(session_factory),
        clock=CommunitySystemClock(),
    )


def get_delete_community(request: Request) -> DeleteCommunity:
    """Assemble the :class:`DeleteCommunity` use case."""

    session_factory = create_session_factory(get_engine(request))
    return DeleteCommunity(uow=CommunityUnitOfWork(session_factory))


def get_list_my_communities(request: Request) -> ListMyCommunities:
    """Assemble the :class:`ListMyCommunities` use case (FR-MEM-4)."""

    session_factory = create_session_factory(get_engine(request))
    return ListMyCommunities(uow=CommunityUnitOfWork(session_factory))


def get_list_all_communities(request: Request) -> ListAllCommunities:
    """Assemble the :class:`ListAllCommunities` use case (platform-admin)."""

    session_factory = create_session_factory(get_engine(request))
    return ListAllCommunities(uow=CommunityUnitOfWork(session_factory))


def get_read_my_effective_permissions(request: Request) -> ReadMyEffectivePermissions:
    """Assemble the :class:`ReadMyEffectivePermissions` use case."""

    session_factory = create_session_factory(get_engine(request))
    return ReadMyEffectivePermissions(uow=CommunityUnitOfWork(session_factory))


def get_add_member(request: Request) -> AddMember:
    """Assemble the :class:`AddMember` use case (FR-MEM-1)."""

    session_factory = create_session_factory(get_engine(request))
    return AddMember(
        uow=CommunityUnitOfWork(session_factory),
        users=IdentityUserDirectory(SqlAlchemyUnitOfWork(session_factory)),
        clock=CommunitySystemClock(),
    )


def get_remove_member(request: Request) -> RemoveMember:
    """Assemble the :class:`RemoveMember` use case (FR-MEM-3)."""

    session_factory = create_session_factory(get_engine(request))
    return RemoveMember(uow=CommunityUnitOfWork(session_factory))


def get_list_members(request: Request) -> ListMembers:
    """Assemble the :class:`ListMembers` use case (member:read).

    Binds the user-directory seam so the listing is enriched with usernames in one
    batch lookup against the identity store.
    """

    session_factory = create_session_factory(get_engine(request))
    return ListMembers(
        uow=CommunityUnitOfWork(session_factory),
        users=IdentityUserDirectory(SqlAlchemyUnitOfWork(session_factory)),
    )


def get_set_member_roles(request: Request) -> SetMemberRoles:
    """Assemble the :class:`SetMemberRoles` use case (role:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return SetMemberRoles(uow=CommunityUnitOfWork(session_factory))


def get_list_roles(request: Request) -> ListRoles:
    """Assemble the :class:`ListRoles` use case (role:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ListRoles(uow=CommunityUnitOfWork(session_factory))


def get_read_role(request: Request) -> ReadRole:
    """Assemble the :class:`ReadRole` use case (role:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ReadRole(uow=CommunityUnitOfWork(session_factory))


def get_create_role(request: Request) -> CreateRole:
    """Assemble the :class:`CreateRole` use case (role:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return CreateRole(
        uow=CommunityUnitOfWork(session_factory),
        clock=CommunitySystemClock(),
    )


def get_update_role(request: Request) -> UpdateRole:
    """Assemble the :class:`UpdateRole` use case (role:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return UpdateRole(
        uow=CommunityUnitOfWork(session_factory),
        clock=CommunitySystemClock(),
    )


def get_delete_role(request: Request) -> DeleteRole:
    """Assemble the :class:`DeleteRole` use case (role:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return DeleteRole(uow=CommunityUnitOfWork(session_factory))


def get_list_grants(request: Request) -> ListGrants:
    """Assemble the :class:`ListGrants` use case (grant:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ListGrants(uow=CommunityUnitOfWork(session_factory))


def get_create_grant(request: Request) -> CreateGrant:
    """Assemble the :class:`CreateGrant` use case (grant:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return CreateGrant(
        uow=CommunityUnitOfWork(session_factory),
        clock=CommunitySystemClock(),
    )


def get_revoke_grant(request: Request) -> RevokeGrant:
    """Assemble the :class:`RevokeGrant` use case (grant:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return RevokeGrant(uow=CommunityUnitOfWork(session_factory))


def get_create_server(
    request: Request,
    catalog: Annotated[VersionCatalog, Depends(get_version_catalog)],
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> CreateServer:
    """Assemble the :class:`CreateServer` use case (server:create).

    Binds the version-validation seam to the global catalog so create rejects an
    unsupported type / unoffered version before staging the row (FR-VER-1), the
    file seam to Storage so create can seed the initial working set (server.properties
    + eula.txt), and the configured port range for game-port
    auto-assignment. The shared lifecycle lock is held from before
    the row commits until the last create-time write, so a start racing the
    creation cannot hydrate it half-written. The unit of work
    publishes the new server on the community stream.
    """

    session_factory = create_session_factory(get_engine(request))
    mem_cfg = get_settings(request).memory_limit
    return CreateServer(
        uow=ServersUnitOfWork(session_factory, request.app.state.real_time_events),
        clock=ServersSystemClock(),
        version_validator=CatalogVersionValidator(catalog=catalog),
        file_store=file_store,
        port_range=_port_range(request),
        default_memory_limit_mb=mem_cfg.default_mb,
        max_memory_limit_mb=mem_cfg.max_mb,
        # A snapshot-interval override on config is validated against the
        # configured floor, as on update.
        min_interval_seconds=get_settings(request).snapshot.min_interval_seconds,
        lifecycle_lock=get_lifecycle_lock(request),
    )


def get_read_server(connection: HTTPConnection) -> ReadServer:
    """Assemble the :class:`ReadServer` use case (server:read).

    Typed as :class:`HTTPConnection` so it injects on both HTTP and WebSocket
    routes; the per-server WebSocket events endpoint uses it to enforce the
    no-cross-community-existence-signal posture.
    """

    session_factory = create_session_factory(get_engine(connection))
    return ReadServer(uow=ServersUnitOfWork(session_factory))


def get_read_server_worker(request: Request) -> ReadServerWorker:
    """Assemble the :class:`ReadServerWorker` use case."""

    session_factory = create_session_factory(get_engine(request))
    return ReadServerWorker(uow=ServersUnitOfWork(session_factory))


def get_set_server_worker(request: Request) -> SetServerWorker:
    """Assemble the :class:`SetServerWorker` use case.

    It holds the per-server lifecycle lock a start takes, so no start places the
    server between its quiescence check and its write.
    """

    session_factory = create_session_factory(get_engine(request))
    return SetServerWorker(
        uow=ServersUnitOfWork(session_factory),
        lifecycle_lock=get_lifecycle_lock(request),
    )


def get_clear_torn_working_set(request: Request) -> ClearTornWorkingSet:
    """Assemble the :class:`ClearTornWorkingSet` use case.

    Its unit of work carries the bus: the clear publishes a status frame.
    """

    session_factory = create_session_factory(get_engine(request))
    return ClearTornWorkingSet(
        uow=ServersUnitOfWork(session_factory, request.app.state.real_time_events)
    )


def get_list_servers(connection: HTTPConnection) -> ListServers:
    """Assemble the :class:`ListServers` use case (server:read).

    Typed as :class:`HTTPConnection` so it injects on both HTTP and WebSocket
    routes; the community WebSocket events endpoint reads its on-subscribe status
    snapshot through it.
    """

    session_factory = create_session_factory(get_engine(connection))
    return ListServers(uow=ServersUnitOfWork(session_factory))


def get_count_running_servers(request: Request) -> CountRunningServers:
    """Assemble the :class:`CountRunningServers` use case."""

    session_factory = create_session_factory(get_engine(request))
    return CountRunningServers(uow=ServersUnitOfWork(session_factory))


def get_bedrock_joinability(request: Request) -> BedrockJoinability:
    """Assemble the :class:`BedrockJoinability` gate.

    Used by the servers response builders to decide whether
    ``bedrock_address``/``bedrock_port`` should be surfaced: only when the server
    also loads a Geyser copy, not merely an allocated port.
    """

    session_factory = create_session_factory(get_engine(request))
    return BedrockJoinability(uow=ServersUnitOfWork(session_factory))


def get_enabled_backup_schedules(connection: HTTPConnection) -> EnabledBackupSchedules:
    """Assemble the :class:`EnabledBackupSchedules` read.

    Typed as :class:`HTTPConnection` so it injects on both HTTP and WebSocket
    routes: the server responses carry ``has_enabled_backup_schedule``, and so
    does the events endpoints' status snapshot.
    """

    session_factory = create_session_factory(get_engine(connection))
    return EnabledBackupSchedules(uow=ServersUnitOfWork(session_factory))


def get_update_server(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
    restore_backup: Annotated[RestoreBackup, Depends(get_restore_backup)],
) -> UpdateServer:
    """Assemble the :class:`UpdateServer` use case (server:update).

    Binds the file seam to Storage and the configured port range so an at-rest
    game-port change can validate the new port and rewrite ``server-port`` in
    ``server.properties``, keeping the DB and bind port in sync.

    ``public_base_url`` is what the ``resource-pack`` line points at when a config
    overrides edit seeds the platform half of an absent ``server.properties`` — the same
    value :func:`get_restore_backup` hands the restore.
    """

    session_factory = create_session_factory(get_engine(request))
    settings = get_settings(request)
    return UpdateServer(
        uow=ServersUnitOfWork(session_factory),
        clock=ServersSystemClock(),
        file_store=file_store,
        port_range=_port_range(request),
        # The per-server snapshot-interval override carried on config is validated
        # against the configured floor here (CONFIGURATION.md Section 5.4).
        min_interval_seconds=settings.snapshot.min_interval_seconds,
        lifecycle_lock=get_lifecycle_lock(request),
        max_memory_limit_mb=settings.memory_limit.max_mb,
        public_base_url=settings.server.public_base_url or "",
        finish=restore_backup.finish,
    )


def get_create_group(request: Request) -> CreateGroup:
    """Assemble the :class:`CreateGroup` use case (group:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return CreateGroup(uow=ServersUnitOfWork(session_factory))


def get_list_groups(request: Request) -> ListGroups:
    """Assemble the :class:`ListGroups` use case (group:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ListGroups(uow=ServersUnitOfWork(session_factory))


def get_read_group(request: Request) -> ReadGroup:
    """Assemble the :class:`ReadGroup` use case (group:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ReadGroup(uow=ServersUnitOfWork(session_factory))


def get_rename_group(request: Request) -> RenameGroup:
    """Assemble the :class:`RenameGroup` use case (group:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return RenameGroup(uow=ServersUnitOfWork(session_factory))


def get_delete_group(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> DeleteGroup:
    """Assemble the :class:`DeleteGroup` use case (group:manage).

    Binds the file seam so deleting a group resyncs the at-rest servers it was
    attached to (its players leave their ops.json / whitelist.json).
    """

    session_factory = create_session_factory(get_engine(request))
    return DeleteGroup(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        lifecycle_lock=get_lifecycle_lock(request),
    )


def get_add_player(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> AddPlayer:
    """Assemble the :class:`AddPlayer` use case (group:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return AddPlayer(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        lifecycle_lock=get_lifecycle_lock(request),
    )


def get_remove_player(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> RemovePlayer:
    """Assemble the :class:`RemovePlayer` use case (group:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return RemovePlayer(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        lifecycle_lock=get_lifecycle_lock(request),
    )


def get_attach_group(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> AttachGroup:
    """Assemble the :class:`AttachGroup` use case (group:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return AttachGroup(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        lifecycle_lock=get_lifecycle_lock(request),
    )


def get_detach_group(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> DetachGroup:
    """Assemble the :class:`DetachGroup` use case (group:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return DetachGroup(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        lifecycle_lock=get_lifecycle_lock(request),
    )


def get_list_group_servers(request: Request) -> ListGroupServers:
    """Assemble the :class:`ListGroupServers` use case (group:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ListGroupServers(uow=ServersUnitOfWork(session_factory))


def get_list_server_groups(request: Request) -> ListServerGroups:
    """Assemble the :class:`ListServerGroups` use case (group:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ListServerGroups(uow=ServersUnitOfWork(session_factory))


def get_look_up_player() -> LookUpPlayer:
    """Assemble the :class:`LookUpPlayer` use case (group:manage).

    Binds Mojang's profile lookup. No unit of work: the lookup is a read that
    holds no transaction.
    """

    return LookUpPlayer(directory=MojangPlayerDirectory())


def get_create_schedule(request: Request) -> CreateSchedule:
    """Assemble the :class:`CreateSchedule` use case (schedule:manage).

    Binds the clock (``next_run_at`` anchor) and the cronsim next-run calculator
    (cron syntax validation + next-occurrence math). The unit of work publishes
    whether the server has an enabled backup schedule in its status frame.
    """

    session_factory = create_session_factory(get_engine(request))
    return CreateSchedule(
        uow=ServersUnitOfWork(session_factory, request.app.state.real_time_events),
        clock=ServersSystemClock(),
        calculator=CronsimNextRunCalculator(),
    )


def get_list_schedules(request: Request) -> ListSchedules:
    """Assemble the :class:`ListSchedules` use case (schedule:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ListSchedules(uow=ServersUnitOfWork(session_factory))


def get_read_schedule(request: Request) -> ReadSchedule:
    """Assemble the :class:`ReadSchedule` use case (schedule:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ReadSchedule(uow=ServersUnitOfWork(session_factory))


def get_update_schedule(request: Request) -> UpdateSchedule:
    """Assemble the :class:`UpdateSchedule` use case (schedule:manage).

    The unit of work publishes whether the server has an enabled backup
    schedule in its status frame.
    """

    session_factory = create_session_factory(get_engine(request))
    return UpdateSchedule(
        uow=ServersUnitOfWork(session_factory, request.app.state.real_time_events),
        clock=ServersSystemClock(),
        calculator=CronsimNextRunCalculator(),
    )


def get_delete_schedule(request: Request) -> DeleteSchedule:
    """Assemble the :class:`DeleteSchedule` use case (schedule:manage).

    The unit of work publishes whether the server has an enabled backup
    schedule in its status frame.
    """

    session_factory = create_session_factory(get_engine(request))
    return DeleteSchedule(
        uow=ServersUnitOfWork(session_factory, request.app.state.real_time_events)
    )


def get_list_schedule_runs(request: Request) -> ListScheduleRuns:
    """Assemble the :class:`ListScheduleRuns` use case (schedule:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ListScheduleRuns(uow=ServersUnitOfWork(session_factory))


def get_preview_schedule() -> PreviewSchedule:
    """Assemble the :class:`PreviewSchedule` use case (schedule:read)."""

    return PreviewSchedule(
        clock=ServersSystemClock(), calculator=CronsimNextRunCalculator()
    )


def _port_range(request: Request) -> PortRange:
    settings = get_settings(request)
    ports = settings.ports
    relay = settings.relay
    # When relay is enabled, exclude its published host binds (game/tunnel) from
    # the assignable range so a server is never assigned a port the relay already
    # holds on the host. ``PortRange`` ignores out-of-range entries,
    # so the tunnel port is inert unless it falls inside [range_start, range_end].
    # The in-container RCON port every server's server.properties carries is
    # always excluded, so no server's game port equals its RCON port.
    reserved = frozenset({RCON_PORT}) | (
        frozenset({relay.game_port, relay.tunnel_port})
        if relay.enabled
        else frozenset()
    )
    return PortRange(start=ports.range_start, end=ports.range_end, reserved=reserved)


def _bedrock_port_range(request: Request) -> PortRange | None:
    """The assignable Bedrock UDP window, or ``None`` when the gate is off.

    The deployment gate is ``relay.enabled`` AND ``relay.bedrock_enabled``: a
    public Bedrock UDP port only exists on the relay's ingress, so without that
    path a Geyser install must not allocate one. When on, the relay's Bedrock
    tunnel UDP listener port is excluded from the window like the relay's TCP
    binds in :func:`_port_range`; ``PortRange`` ignores it
    when it falls outside the window.
    """

    settings = get_settings(request)
    relay = settings.relay
    if not (relay.enabled and relay.bedrock_enabled):
        return None
    ports = settings.ports
    return PortRange(
        start=ports.bedrock_range_start,
        end=ports.bedrock_range_end,
        reserved=frozenset({relay.bedrock_tunnel_port}),
    )


def get_check_port(request: Request) -> CheckPort:
    """Assemble the :class:`CheckPort` read use case."""

    session_factory = create_session_factory(get_engine(request))
    return CheckPort(
        uow=ServersUnitOfWork(session_factory), port_range=_port_range(request)
    )


def get_list_available_ports(request: Request) -> ListAvailablePorts:
    """Assemble the :class:`ListAvailablePorts` read use case."""

    session_factory = create_session_factory(get_engine(request))
    return ListAvailablePorts(
        uow=ServersUnitOfWork(session_factory), port_range=_port_range(request)
    )


def get_fleet_control_plane(request: Request) -> FleetControlPlane:
    """Return the process-wide fleet ``ControlPlane`` adapter from app state.

    The same instance the control-plane gRPC servicer dispatches through; the
    lifecycle use cases reach it via the servers control-plane seam below.
    """

    control_plane: FleetControlPlane = request.app.state.control_plane
    return control_plane


def get_servers_control_plane(
    request: Request,
    registry: Annotated[WorkerRegistry, Depends(get_worker_registry)],
    fleet_control_plane: Annotated[FleetControlPlane, Depends(get_fleet_control_plane)],
) -> ServersControlPlane:
    """Bind the servers control-plane seam to the registry + fleet control plane.

    The data-plane base URL and the shared Worker credential (the transfer token)
    are passed so the seam can build hydrate/snapshot transfer URLs.
    """

    settings = get_settings(request)
    return FleetControlPlaneAdapter(
        registry=registry,
        control_plane=fleet_control_plane,
        data_plane_base_url=settings.server.effective_data_plane_base_url,
        worker_credential=settings.control.worker_credential,
        hydrate_timeout_seconds=settings.control.hydrate_timeout_seconds,
        snapshot_timeout_seconds=settings.control.snapshot_timeout_seconds,
        stop_timeout_seconds=settings.control.stop_timeout_seconds,
        restart_timeout_seconds=settings.control.restart_timeout_seconds,
    )


def get_start_server(
    request: Request,
    control_plane: Annotated[ServersControlPlane, Depends(get_servers_control_plane)],
    ensure_jar: Annotated[EnsureJar, Depends(get_ensure_jar)],
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    restore_backup: Annotated[RestoreBackup, Depends(get_restore_backup)],
) -> StartServer:
    """Assemble the :class:`StartServer` use case (server:start).

    Binds the JAR-provisioning seam to the versions ``EnsureJar`` use case so start
    ensures the resolved JAR is pooled before placement (FR-VER-3), and the
    route's audit recorder so a start that adopts a live instance records it.
    """

    session_factory = create_session_factory(get_engine(request))
    return StartServer(
        uow=ServersUnitOfWork(session_factory, request.app.state.real_time_events),
        control_plane=control_plane,
        clock=ServersSystemClock(),
        jar_provisioner=CatalogJarProvisioner(ensure_jar=ensure_jar),
        store_generation=StorageGenerationReader(
            storage=get_storage(request),
            uploads=get_snapshot_uploads(request),
        ),
        file_store=file_store,
        lifecycle_lock=get_lifecycle_lock(request),
        bedrock_tunnel_sync=get_bedrock_tunnel_sync(request),
        stop_intents=request.app.state.stop_intents,
        start_intent_lock=request.app.state.start_intent_lock,
        nothing_held=request.app.state.nothing_held,
        audit=recorder,
        max_memory_limit_mb=get_settings(request).memory_limit.max_mb,
        finish_restore=restore_backup.finish,
        public_base_url=get_settings(request).server.public_base_url or "",
    )


def get_stop_server(
    request: Request,
    control_plane: Annotated[ServersControlPlane, Depends(get_servers_control_plane)],
) -> StopServer:
    """Assemble the :class:`StopServer` use case (server:stop).

    The process-wide stop-refusal journal comes from app state so a
    stop the Worker refuses on THIS request is visible to the reconciler's replay,
    which is what lets it converge on the short grace instead of the full one.
    """

    session_factory = create_session_factory(get_engine(request))
    return StopServer(
        uow=ServersUnitOfWork(session_factory, request.app.state.real_time_events),
        control_plane=control_plane,
        clock=ServersSystemClock(),
        store_generation=StorageGenerationReader(
            storage=get_storage(request),
            uploads=get_snapshot_uploads(request),
        ),
        bedrock_tunnel_sync=get_bedrock_tunnel_sync(request),
        stop_refusals=request.app.state.stop_dispatch_refusals,
        unrecorded_stops=request.app.state.unrecorded_stops,
        unannounced_refusals=request.app.state.unannounced_refusals,
        final_snapshot_session_ends=request.app.state.final_snapshot_session_ends,
        stop_convergence=request.app.state.stop_convergence,
        stop_intents=request.app.state.stop_intents,
        nothing_held=request.app.state.nothing_held,
        listener_started_at=request.app.state.listener_started_at,
        grace_seconds=get_settings(request).reconciler.grace_seconds,
    )


def get_release_held_server(request: Request) -> ReleaseHeldServer:
    """Assemble the :class:`ReleaseHeldServer` use case (server:stop).

    It shares the process-wide stop-convergence exclusion with every stop, so it
    refuses while one of them or a final snapshot is in flight, and publishes
    its release on the app's event bus. It forgets the release's server in the
    stops' record of a refusal written unannounced. It reads the
    app's one count of snapshot uploads, so it refuses while the data plane
    still commits an upload of the server from its Worker. It closes the
    server's Bedrock tunnel through the app's one syncer.
    """

    session_factory = create_session_factory(get_engine(request))
    return ReleaseHeldServer(
        uow=ServersUnitOfWork(session_factory, request.app.state.real_time_events),
        stop_convergence=request.app.state.stop_convergence,
        unannounced_refusals=request.app.state.unannounced_refusals,
        store_generation=StorageGenerationReader(
            storage=get_storage(request),
            uploads=get_snapshot_uploads(request),
        ),
        bedrock_tunnel_sync=get_bedrock_tunnel_sync(request),
    )


def get_restart_server(
    request: Request,
    control_plane: Annotated[ServersControlPlane, Depends(get_servers_control_plane)],
) -> RestartServer:
    """Assemble the :class:`RestartServer` use case (server:restart)."""

    session_factory = create_session_factory(get_engine(request))
    return RestartServer(
        uow=ServersUnitOfWork(session_factory, request.app.state.real_time_events),
        control_plane=control_plane,
        clock=ServersSystemClock(),
        store_generation=StorageGenerationReader(
            storage=get_storage(request),
            uploads=get_snapshot_uploads(request),
        ),
        public_base_url=get_settings(request).server.public_base_url or "",
    )


def get_send_server_command(
    request: Request,
    control_plane: Annotated[ServersControlPlane, Depends(get_servers_control_plane)],
) -> SendServerCommand:
    """Assemble the :class:`SendServerCommand` use case (server:command)."""

    session_factory = create_session_factory(get_engine(request))
    return SendServerCommand(
        uow=ServersUnitOfWork(session_factory),
        control_plane=control_plane,
    )


def get_servers_file_store(
    storage: Annotated[Storage, Depends(get_storage)],
) -> ServersFileStore:
    """Bind the servers file seam to the authoritative Storage file slices."""

    return StorageFileStoreAdapter(storage=storage)


def get_plugin_cache_store(request: Request) -> PluginCacheStore:
    """Return the content-addressed plugin cache store from app state.

    Built by the app factory from the storage config; ``None`` unless the storage
    backend is ``object``. A missing store is a 503.
    """

    store: PluginCacheStore | None = getattr(
        request.app.state, "plugin_cache_store", None
    )
    if store is None:
        raise problem(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "plugin_cache_store_unavailable",
        )
    return store


def get_read_file(
    request: Request,
    control_plane: Annotated[ServersControlPlane, Depends(get_servers_control_plane)],
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> ReadFile:
    """Assemble the :class:`ReadFile` use case (file:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ReadFile(
        uow=ServersUnitOfWork(session_factory),
        control_plane=control_plane,
        file_store=file_store,
    )


def get_list_dir(
    request: Request,
    control_plane: Annotated[ServersControlPlane, Depends(get_servers_control_plane)],
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> ListDir:
    """Assemble the :class:`ListDir` use case (file:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ListDir(
        uow=ServersUnitOfWork(session_factory),
        control_plane=control_plane,
        file_store=file_store,
    )


def get_write_file(
    request: Request,
    control_plane: Annotated[ServersControlPlane, Depends(get_servers_control_plane)],
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> WriteFile:
    """Assemble the :class:`WriteFile` use case (file:edit)."""

    session_factory = create_session_factory(get_engine(request))
    return WriteFile(
        uow=ServersUnitOfWork(session_factory),
        control_plane=control_plane,
        file_store=file_store,
        lifecycle_lock=get_lifecycle_lock(request),
        public_base_url=get_settings(request).server.public_base_url or "",
    )


def get_list_file_versions(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> ListFileVersions:
    """Assemble the :class:`ListFileVersions` use case (file:history)."""

    session_factory = create_session_factory(get_engine(request))
    return ListFileVersions(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        users=IdentityAuthorDirectory(SqlAlchemyUnitOfWork(session_factory)),
    )


def get_read_file_version(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> ReadFileVersion:
    """Assemble the :class:`ReadFileVersion` use case (file:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ReadFileVersion(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
    )


def get_rollback_file(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> RollbackFile:
    """Assemble the :class:`RollbackFile` use case (file:rollback)."""

    session_factory = create_session_factory(get_engine(request))
    return RollbackFile(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        lifecycle_lock=get_lifecycle_lock(request),
        public_base_url=get_settings(request).server.public_base_url or "",
    )


def get_upload_file(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> UploadFile:
    """Assemble the :class:`UploadFile` use case (file:edit)."""

    session_factory = create_session_factory(get_engine(request))
    return UploadFile(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        lifecycle_lock=get_lifecycle_lock(request),
        public_base_url=get_settings(request).server.public_base_url or "",
    )


def get_download_file(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> DownloadFile:
    """Assemble the :class:`DownloadFile` use case (file:read)."""

    session_factory = create_session_factory(get_engine(request))
    return DownloadFile(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
    )


def get_export_server(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
    restore_backup: Annotated[RestoreBackup, Depends(get_restore_backup)],
) -> ExportServer:
    """Assemble the :class:`ExportServer` use case (file:read).

    Binds the file seam to Storage (the export source is the authoritative working
    set) and the clock seam so ``export_metadata.json``'s ``exported_at`` comes
    from the time Port, never a direct wall-clock read. The plugin cache, ``None``
    unless the storage backend is ``object``, holds the client-only mods' jars.
    """

    session_factory = create_session_factory(get_engine(request))
    cache: PluginCacheStore | None = getattr(
        request.app.state, "plugin_cache_store", None
    )
    return ExportServer(
        uow=ServersUnitOfWork(session_factory),
        clock=ServersSystemClock(),
        file_store=file_store,
        cache=cache,
        finish=restore_backup.finish,
    )


def get_resolve_server_export(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
    restore_backup: Annotated[RestoreBackup, Depends(get_restore_backup)],
) -> ResolveServerExport:
    """Assemble the :class:`ResolveServerExport` use case (grant mint).

    The clock is the export's, for the descriptor the pre-flight builds.
    """

    session_factory = create_session_factory(get_engine(request))
    cache: PluginCacheStore | None = getattr(
        request.app.state, "plugin_cache_store", None
    )
    return ResolveServerExport(
        uow=ServersUnitOfWork(session_factory),
        clock=ServersSystemClock(),
        file_store=file_store,
        cache=cache,
        finish=restore_backup.finish,
    )


def get_import_server(
    request: Request,
    create_server: Annotated[CreateServer, Depends(get_create_server)],
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> ImportServer:
    """Assemble the :class:`ImportServer` use case (server:create).

    Composes :class:`CreateServer` so import reuses the SAME validation (version
    validator, edition, name uniqueness) and the port auto-assign, and binds
    the file seam so the archive contents publish as the new working set through
    the hardened extraction. ``bedrock_port_range`` wires the same Bedrock
    deployment gate as the two install paths, so a re-created
    Geyser plugin allocates the imported server's ``bedrock_port``. The cronsim
    calculator checks each imported schedule's cron expression, as a schedule
    create checks one. The plugin cache, ``None`` unless the storage backend is
    ``object``, takes the jars of an archive with no descriptor, as a restore's
    reconcile takes them.
    """

    cache: PluginCacheStore | None = getattr(
        request.app.state, "plugin_cache_store", None
    )
    return ImportServer(
        create_server=create_server,
        file_store=file_store,
        calculator=CronsimNextRunCalculator(),
        bedrock_port_range=_bedrock_port_range(request),
        cache=cache,
        facts=request.app.state.plugin_facts,
    )


def get_create_server_from_modpack(
    request: Request,
    cache: Annotated[PluginCacheStore, Depends(get_plugin_cache_store)],
    create_server: Annotated[CreateServer, Depends(get_create_server)],
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
    catalog: Annotated[CatalogProvider, Depends(get_catalog_provider)],
) -> CreateServerFromModpack:
    """Assemble :class:`CreateServerFromModpack` (server:create).

    Composes :class:`CreateServer`, as the import does, with the catalog the
    pack's files are looked up on and fetched from, and the plugin cache its
    jars go into: on a backend with no plugin cache the creation is 503
    ``plugin_cache_store_unavailable``, as every plugin install is.
    """

    return CreateServerFromModpack(
        create_server=create_server,
        file_store=file_store,
        catalog=catalog,
        cache=cache,
        bedrock_port_range=_bedrock_port_range(request),
    )


def get_search_modpacks(
    catalog: Annotated[CatalogProvider, Depends(get_catalog_provider)],
) -> SearchModpacks:
    """Assemble :class:`SearchModpacks` (server:create)."""

    return SearchModpacks(catalog=catalog)


def get_get_modpack_project(
    catalog: Annotated[CatalogProvider, Depends(get_catalog_provider)],
) -> GetModpackProject:
    """Assemble :class:`GetModpackProject` (server:create)."""

    return GetModpackProject(catalog=catalog)


def get_delete_file(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> DeleteFile:
    """Assemble the :class:`DeleteFile` use case (file:edit)."""

    session_factory = create_session_factory(get_engine(request))
    return DeleteFile(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        lifecycle_lock=get_lifecycle_lock(request),
    )


def get_make_dir(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> MakeDir:
    """Assemble the :class:`MakeDir` use case (file:edit)."""

    session_factory = create_session_factory(get_engine(request))
    return MakeDir(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        lifecycle_lock=get_lifecycle_lock(request),
    )


def get_rename_file(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> RenameFile:
    """Assemble the :class:`RenameFile` use case (file:edit)."""

    session_factory = create_session_factory(get_engine(request))
    return RenameFile(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        lifecycle_lock=get_lifecycle_lock(request),
        public_base_url=get_settings(request).server.public_base_url or "",
    )


def get_search_files(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> SearchFiles:
    """Assemble the :class:`SearchFiles` use case (file:read)."""

    session_factory = create_session_factory(get_engine(request))
    return SearchFiles(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
    )


def get_servers_backup_store(
    storage: Annotated[Storage, Depends(get_storage)],
) -> BackupArchiveStore:
    """Bind the servers backup seam to the authoritative Storage backup slice."""

    return StorageBackupStoreAdapter(storage=storage)


def get_bedrock_tunnel_credentials(request: Request) -> BedrockTunnelCredentials:
    """Bind the delete-time tunnel-credential eviction to the fleet table.

    Reads the process-local ``BedrockTunnelTable`` the app factory stored on app
    state. Falls back to a no-op if it is absent (a minimal test app that never
    built the relay state), so the delete path never fails on a missing table.
    """

    table = getattr(request.app.state, "bedrock_tunnel_table", None)
    if table is None:
        return NullBedrockTunnelCredentials()
    return FleetBedrockTunnelCredentials(table)


def get_bedrock_tunnel_sync(request: Request) -> BedrockTunnelSync:
    """Bind the lifecycle tunnel sync to the fleet-backed syncer.

    Reads the ``BedrockTunnelSyncer`` the app factory stored on app state.
    Falls back to a no-op if absent (tests/minimal apps without relay state).
    """

    syncer: BedrockTunnelSync | None = getattr(
        request.app.state, "bedrock_tunnel_sync", None
    )
    if syncer is None:
        return NullBedrockTunnelSync()
    return syncer


def get_delete_server(
    request: Request,
    backup_store: Annotated[BackupArchiveStore, Depends(get_servers_backup_store)],
) -> DeleteServer:
    """Assemble the :class:`DeleteServer` use case (server:delete).

    Binds the Storage backup seam so the delete can prune the server's archives and
    pack its working set into the retained final tar.gz, the store owner marker the
    lifespan claimed, which the delete asks before its prune, the
    fleet tunnel-credential table so the delete forgets the server's Bedrock
    tunnel credential, and the fleet control plane so the delete is
    reported to the connected Workers, which reclaim what they hold for the server. The
    unit of work publishes the deletion on the community
    stream.
    """

    session_factory = create_session_factory(get_engine(request))
    return DeleteServer(
        uow=ServersUnitOfWork(session_factory, request.app.state.real_time_events),
        backup_store=backup_store,
        ownership=StorageStoreOwnership(request.app.state.store_ownership),
        lifecycle_lock=get_lifecycle_lock(request),
        bedrock_tunnel=get_bedrock_tunnel_credentials(request),
        deleted_server_reclaim=FleetDeletedServerReclaim(
            registry=get_worker_registry(request),
            control_plane=request.app.state.control_plane,
        ),
    )


def get_create_backup(
    request: Request,
    control_plane: Annotated[ServersControlPlane, Depends(get_servers_control_plane)],
    backup_store: Annotated[BackupArchiveStore, Depends(get_servers_backup_store)],
) -> CreateBackup:
    """Assemble the :class:`CreateBackup` use case (backup:create).

    Binds the snapshot seam (running path) and the Storage backup seam; the
    on-demand snapshot hook is the :class:`SnapshotServer` use case.
    """

    session_factory = create_session_factory(get_engine(request))
    return CreateBackup(
        uow=ServersUnitOfWork(session_factory),
        backup_store=backup_store,
        snapshot_server=SnapshotServer(
            uow=ServersUnitOfWork(session_factory, request.app.state.real_time_events),
            control_plane=control_plane,
        ),
        clock=ServersSystemClock(),
        store_capacity=get_store_capacity(request),
        lifecycle_lock=get_lifecycle_lock(request),
    )


def get_list_backups(
    request: Request,
    backup_store: Annotated[BackupArchiveStore, Depends(get_servers_backup_store)],
) -> ListBackups:
    """Assemble the :class:`ListBackups` use case (backup:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ListBackups(
        uow=ServersUnitOfWork(session_factory),
        backup_store=backup_store,
        users=IdentityAuthorDirectory(SqlAlchemyUnitOfWork(session_factory)),
    )


def get_list_game_sessions(request: Request) -> ListGameSessions:
    """Assemble the :class:`ListGameSessions` use case (session:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ListGameSessions(uow=ServersUnitOfWork(session_factory))


def get_restore_backup(
    request: Request,
    backup_store: Annotated[BackupArchiveStore, Depends(get_servers_backup_store)],
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> RestoreBackup:
    """Assemble the :class:`RestoreBackup` use case (backup:restore).

    ``public_base_url`` is what the re-applied ``resource-pack`` line points at
    after a restore — the same value the assign route hands
    :class:`AssignResourcePack`. ``bedrock_port_range`` wires the same Bedrock
    deployment gate as the install paths and import, so a Geyser
    the restore brings back allocates the server's ``bedrock_port``.
    """

    session_factory = create_session_factory(get_engine(request))
    cache: PluginCacheStore | None = getattr(
        request.app.state, "plugin_cache_store", None
    )
    return RestoreBackup(
        uow=ServersUnitOfWork(session_factory),
        backup_store=backup_store,
        ownership=StorageStoreOwnership(request.app.state.store_ownership),
        lifecycle_lock=get_lifecycle_lock(request),
        file_store=file_store,
        cache=cache,
        clock=ServersSystemClock(),
        bedrock_port_range=_bedrock_port_range(request),
        public_base_url=get_settings(request).server.public_base_url or "",
        facts=request.app.state.plugin_facts,
    )


def get_delete_backup(
    request: Request,
    backup_store: Annotated[BackupArchiveStore, Depends(get_servers_backup_store)],
) -> DeleteBackup:
    """Assemble the :class:`DeleteBackup` use case (backup:delete)."""

    session_factory = create_session_factory(get_engine(request))
    return DeleteBackup(
        uow=ServersUnitOfWork(session_factory),
        backup_store=backup_store,
        lifecycle_lock=get_lifecycle_lock(request),
    )


def _prune_scheduled_backups(
    request: Request, backup_store: BackupArchiveStore
) -> PruneScheduledBackups:
    """Assemble the :class:`PruneScheduledBackups` use case.

    Not a route dependency itself: the policy-write trigger
    (:func:`get_set_backup_retention`) embeds it, and the runner trigger is
    wired in the app factory. Audits each pruned backup post-commit
    (``backup:delete``, actor ``None``) and holds the per-server lifecycle
    lock, so a candidate can never be deleted mid-restore.
    """

    session_factory = create_session_factory(get_engine(request))
    return PruneScheduledBackups(
        uow=ServersUnitOfWork(session_factory),
        backup_store=backup_store,
        audit=get_audit_recorder(request),
        lifecycle_lock=get_lifecycle_lock(request),
    )


def get_set_backup_retention(
    request: Request,
    backup_store: Annotated[BackupArchiveStore, Depends(get_servers_backup_store)],
) -> SetBackupRetention:
    """Assemble the :class:`SetBackupRetention` use case (backup:schedule).

    The unit of work publishes the policy in the server's status frame. The prune runs
    in the app's background set, which the lifespan
    cancels at shutdown.
    """

    session_factory = create_session_factory(get_engine(request))
    return SetBackupRetention(
        uow=ServersUnitOfWork(session_factory, request.app.state.real_time_events),
        prune=_prune_scheduled_backups(request, backup_store),
        prunes=request.app.state.retention_prunes,
    )


def get_clear_backup_retention(request: Request) -> ClearBackupRetention:
    """Assemble the :class:`ClearBackupRetention` use case (backup:schedule).

    The unit of work publishes the cleared policy in the server's status frame.
    """

    session_factory = create_session_factory(get_engine(request))
    return ClearBackupRetention(
        uow=ServersUnitOfWork(session_factory, request.app.state.real_time_events)
    )


def get_download_backup(
    request: Request,
    backup_store: Annotated[BackupArchiveStore, Depends(get_servers_backup_store)],
) -> DownloadBackup:
    """Assemble the :class:`DownloadBackup` use case (backup:read)."""

    session_factory = create_session_factory(get_engine(request))
    return DownloadBackup(
        uow=ServersUnitOfWork(session_factory),
        backup_store=backup_store,
    )


def get_upload_backup(
    request: Request,
    backup_store: Annotated[BackupArchiveStore, Depends(get_servers_backup_store)],
) -> UploadBackup:
    """Assemble the :class:`UploadBackup` use case (backup:create)."""

    session_factory = create_session_factory(get_engine(request))
    return UploadBackup(
        uow=ServersUnitOfWork(session_factory),
        backup_store=backup_store,
        clock=ServersSystemClock(),
        lifecycle_lock=get_lifecycle_lock(request),
    )


def get_server_backup_statistics(
    request: Request,
    backup_store: Annotated[BackupArchiveStore, Depends(get_servers_backup_store)],
) -> ServerBackupStatistics:
    """Assemble the per-server :class:`ServerBackupStatistics` (backup:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ServerBackupStatistics(
        uow=ServersUnitOfWork(session_factory), backup_store=backup_store
    )


def get_global_backup_statistics(request: Request) -> GlobalBackupStatistics:
    """Assemble the platform-wide :class:`GlobalBackupStatistics` use case."""

    session_factory = create_session_factory(get_engine(request))
    return GlobalBackupStatistics(uow=ServersUnitOfWork(session_factory))


def get_store_capacity(request: Request) -> StoreCapacity:
    """The store's capacity as the lifespan's watch last read it."""

    capacity: StoreCapacity = request.app.state.store_capacity
    return capacity


def get_list_plugins(request: Request) -> ListPlugins:
    """Assemble the :class:`ListPlugins` use case (plugin:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ListPlugins(uow=ServersUnitOfWork(session_factory))


def get_get_plugin(request: Request) -> GetPlugin:
    """Assemble the :class:`GetPlugin` use case (plugin:read)."""

    session_factory = create_session_factory(get_engine(request))
    return GetPlugin(uow=ServersUnitOfWork(session_factory))


def get_validate_plugin_set(request: Request) -> ValidatePluginSet:
    """Assemble the :class:`ValidatePluginSet` use case (plugin:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ValidatePluginSet(uow=ServersUnitOfWork(session_factory))


def get_install_plugin(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
    cache: Annotated[PluginCacheStore, Depends(get_plugin_cache_store)],
    restore_backup: Annotated[RestoreBackup, Depends(get_restore_backup)],
) -> InstallPlugin:
    """Assemble the :class:`InstallPlugin` use case (plugin:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return InstallPlugin(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        cache=cache,
        clock=ServersSystemClock(),
        lifecycle_lock=get_lifecycle_lock(request),
        finish=restore_backup.finish,
        bedrock_port_range=_bedrock_port_range(request),
    )


def get_remove_plugin(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
    restore_backup: Annotated[RestoreBackup, Depends(get_restore_backup)],
) -> RemovePlugin:
    """Assemble the :class:`RemovePlugin` use case (plugin:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return RemovePlugin(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        clock=ServersSystemClock(),
        lifecycle_lock=get_lifecycle_lock(request),
        finish=restore_backup.finish,
    )


def get_toggle_plugin(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
    cache: Annotated[PluginCacheStore, Depends(get_plugin_cache_store)],
    restore_backup: Annotated[RestoreBackup, Depends(get_restore_backup)],
) -> TogglePlugin:
    """Assemble the :class:`TogglePlugin` use case (plugin:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return TogglePlugin(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        cache=cache,
        clock=ServersSystemClock(),
        lifecycle_lock=get_lifecycle_lock(request),
        finish=restore_backup.finish,
        bedrock_port_range=_bedrock_port_range(request),
    )


def get_set_plugin_side(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
    cache: Annotated[PluginCacheStore, Depends(get_plugin_cache_store)],
    restore_backup: Annotated[RestoreBackup, Depends(get_restore_backup)],
) -> SetPluginSide:
    """Assemble the :class:`SetPluginSide` use case (plugin:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return SetPluginSide(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        cache=cache,
        clock=ServersSystemClock(),
        lifecycle_lock=get_lifecycle_lock(request),
        finish=restore_backup.finish,
        bedrock_port_range=_bedrock_port_range(request),
    )


def get_list_client_mods(request: Request) -> ListClientMods:
    """Assemble the :class:`ListClientMods` use case (plugin:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ListClientMods(uow=ServersUnitOfWork(session_factory))


def get_download_client_modpack(
    request: Request,
    cache: Annotated[PluginCacheStore, Depends(get_plugin_cache_store)],
) -> DownloadClientModpack:
    """Assemble the :class:`DownloadClientModpack` use case (plugin:read)."""

    session_factory = create_session_factory(get_engine(request))
    return DownloadClientModpack(
        uow=ServersUnitOfWork(session_factory),
        cache=cache,
    )


def get_catalog_provider() -> CatalogProvider:
    """Provide a per-request :class:`CatalogProvider`.

    A router over Modrinth (the default catalog) and GeyserMC's download API,
    which serves the Floodgate-Spigot build Modrinth lacks. Every
    project except ``geysermc-floodgate`` resolves from Modrinth. Stateless
    adapters; each request creates a fresh httpx2 client per call.
    """

    from mc_server_dashboard_api.servers.adapters.catalog_router import RoutingCatalog
    from mc_server_dashboard_api.servers.adapters.geysermc_catalog import (
        GeyserMcCatalog,
    )
    from mc_server_dashboard_api.servers.adapters.modrinth_catalog import (
        ModrinthCatalog,
    )

    return RoutingCatalog(default=ModrinthCatalog(), geyser=GeyserMcCatalog())


def get_download_client_mrpack(
    request: Request,
    cache: Annotated[PluginCacheStore, Depends(get_plugin_cache_store)],
    catalog: Annotated[CatalogProvider, Depends(get_catalog_provider)],
    versions: Annotated[VersionCatalog, Depends(get_version_catalog)],
) -> DownloadClientMrpack:
    """Assemble the :class:`DownloadClientMrpack` use case (plugin:read).

    Binds the loader-version seam to the global version catalog, so the pack
    names the loader build a start resolves.
    """

    session_factory = create_session_factory(get_engine(request))
    return DownloadClientMrpack(
        uow=ServersUnitOfWork(session_factory),
        cache=cache,
        catalog=catalog,
        loader_versions=CatalogLoaderVersions(catalog=versions),
        clock=ServersSystemClock(),
    )


def get_search_catalog(
    request: Request,
    catalog: Annotated[CatalogProvider, Depends(get_catalog_provider)],
) -> SearchCatalog:
    """Assemble the :class:`SearchCatalog` use case (plugin:read)."""

    session_factory = create_session_factory(get_engine(request))
    return SearchCatalog(
        uow=ServersUnitOfWork(session_factory),
        catalog=catalog,
    )


def get_get_catalog_project(
    request: Request,
    catalog: Annotated[CatalogProvider, Depends(get_catalog_provider)],
) -> GetCatalogProject:
    """Assemble the :class:`GetCatalogProject` use case (plugin:read)."""

    session_factory = create_session_factory(get_engine(request))
    return GetCatalogProject(
        uow=ServersUnitOfWork(session_factory),
        catalog=catalog,
    )


def get_install_from_catalog(
    request: Request,
    catalog: Annotated[CatalogProvider, Depends(get_catalog_provider)],
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
    cache: Annotated[PluginCacheStore, Depends(get_plugin_cache_store)],
    restore_backup: Annotated[RestoreBackup, Depends(get_restore_backup)],
) -> InstallFromCatalog:
    """Assemble :class:`InstallFromCatalog` (plugin:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return InstallFromCatalog(
        uow=ServersUnitOfWork(session_factory),
        catalog=catalog,
        file_store=file_store,
        cache=cache,
        clock=ServersSystemClock(),
        lifecycle_lock=get_lifecycle_lock(request),
        finish=restore_backup.finish,
        bedrock_port_range=_bedrock_port_range(request),
    )


def get_resolve_plugin_dependencies(
    request: Request,
    catalog: Annotated[CatalogProvider, Depends(get_catalog_provider)],
) -> ResolvePluginDependencies:
    """Assemble :class:`ResolvePluginDependencies` (plugin:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ResolvePluginDependencies(
        uow=ServersUnitOfWork(session_factory),
        catalog=catalog,
    )


def get_apply_plugin_resolution(
    request: Request,
    catalog: Annotated[CatalogProvider, Depends(get_catalog_provider)],
    install_from_catalog: Annotated[
        InstallFromCatalog, Depends(get_install_from_catalog)
    ],
) -> ApplyPluginResolution:
    """Assemble :class:`ApplyPluginResolution` (plugin:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return ApplyPluginResolution(
        uow=ServersUnitOfWork(session_factory),
        catalog=catalog,
        install_from_catalog=install_from_catalog,
        finish=install_from_catalog.finish,
    )


def get_resource_pack_store(request: Request) -> ResourcePackStore:
    """Return the :class:`ResourcePackStore` adapter from app state.

    Built by the app factory from the storage config; ``None`` unless the storage
    backend is ``object``. A missing store is a 503.
    """

    store: ResourcePackStore | None = getattr(
        request.app.state, "resource_pack_store", None
    )
    if store is None:
        raise problem(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "resource_pack_store_unavailable",
        )
    return store


def get_upload_resource_pack(
    request: Request,
    store: Annotated[ResourcePackStore, Depends(get_resource_pack_store)],
) -> UploadResourcePack:
    """Assemble the :class:`UploadResourcePack` use case."""

    session_factory = create_session_factory(get_engine(request))
    return UploadResourcePack(
        uow=ServersUnitOfWork(session_factory),
        store=store,
        clock=ServersSystemClock(),
    )


def get_list_resource_packs(request: Request) -> ListResourcePacks:
    """Assemble the :class:`ListResourcePacks` use case."""

    session_factory = create_session_factory(get_engine(request))
    return ListResourcePacks(uow=ServersUnitOfWork(session_factory))


def get_delete_resource_pack(
    request: Request,
    store: Annotated[ResourcePackStore, Depends(get_resource_pack_store)],
) -> DeleteResourcePack:
    """Assemble the :class:`DeleteResourcePack` use case."""

    session_factory = create_session_factory(get_engine(request))
    return DeleteResourcePack(
        uow=ServersUnitOfWork(session_factory),
        store=store,
    )


def get_download_resource_pack(
    request: Request,
    store: Annotated[ResourcePackStore, Depends(get_resource_pack_store)],
) -> DownloadResourcePack:
    """Assemble the :class:`DownloadResourcePack` use case."""

    session_factory = create_session_factory(get_engine(request))
    return DownloadResourcePack(
        uow=ServersUnitOfWork(session_factory),
        store=store,
    )


def get_assign_resource_pack(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> AssignResourcePack:
    """Assemble the :class:`AssignResourcePack` use case."""

    session_factory = create_session_factory(get_engine(request))
    return AssignResourcePack(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        clock=ServersSystemClock(),
        lifecycle_lock=get_lifecycle_lock(request),
    )


def get_check_updates(
    request: Request,
    catalog: Annotated[CatalogProvider, Depends(get_catalog_provider)],
) -> CheckUpdates:
    """Assemble :class:`CheckUpdates` (plugin:read)."""

    session_factory = create_session_factory(get_engine(request))
    return CheckUpdates(
        uow=ServersUnitOfWork(session_factory),
        catalog=catalog,
    )


def get_check_plugin_update(
    request: Request,
    catalog: Annotated[CatalogProvider, Depends(get_catalog_provider)],
) -> CheckPluginUpdate:
    """Assemble :class:`CheckPluginUpdate` (plugin:read)."""

    session_factory = create_session_factory(get_engine(request))
    return CheckPluginUpdate(
        uow=ServersUnitOfWork(session_factory),
        catalog=catalog,
    )


def get_update_plugin(
    request: Request,
    catalog: Annotated[CatalogProvider, Depends(get_catalog_provider)],
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
    cache: Annotated[PluginCacheStore, Depends(get_plugin_cache_store)],
    restore_backup: Annotated[RestoreBackup, Depends(get_restore_backup)],
) -> UpdatePlugin:
    """Assemble :class:`UpdatePlugin` (plugin:manage)."""

    session_factory = create_session_factory(get_engine(request))
    return UpdatePlugin(
        uow=ServersUnitOfWork(session_factory),
        catalog=catalog,
        file_store=file_store,
        cache=cache,
        clock=ServersSystemClock(),
        lifecycle_lock=get_lifecycle_lock(request),
        finish=restore_backup.finish,
    )


def get_unassign_resource_pack(
    request: Request,
    file_store: Annotated[ServersFileStore, Depends(get_servers_file_store)],
) -> UnassignResourcePack:
    """Assemble the :class:`UnassignResourcePack` use case."""

    session_factory = create_session_factory(get_engine(request))
    return UnassignResourcePack(
        uow=ServersUnitOfWork(session_factory),
        file_store=file_store,
        lifecycle_lock=get_lifecycle_lock(request),
        public_base_url=get_settings(request).server.public_base_url or "",
    )


def get_list_plugin_dependencies(
    request: Request,
    catalog: Annotated[CatalogProvider, Depends(get_catalog_provider)],
) -> ListPluginDependencies:
    """Assemble :class:`ListPluginDependencies` (plugin:read)."""

    session_factory = create_session_factory(get_engine(request))
    return ListPluginDependencies(
        uow=ServersUnitOfWork(session_factory),
        catalog=catalog,
    )


def get_get_resource_pack_assignment(request: Request) -> GetResourcePackAssignment:
    """Assemble the :class:`GetResourcePackAssignment` use case."""

    session_factory = create_session_factory(get_engine(request))
    return GetResourcePackAssignment(uow=ServersUnitOfWork(session_factory))


async def holds_server_update_in_any_community(
    user: Annotated[User, Depends(get_current_user)],
    request: Request,
) -> bool:
    """Dependency: whether the caller holds ``server:update`` in at least one community.

    This is the non-standard upload rule for resource packs: not
    community-scoped (resource packs are global) and not per-resource, but
    "exists any community where user has server:update" through a role; a
    per-server grant does not count. Platform admins pass unconditionally.
    :func:`require_server_update_in_any_community` enforces it, and the pack
    list reports it so the Web UI offers the upload only to a caller it admits.
    """

    if user.is_platform_admin:
        return True

    session_factory = create_session_factory(get_engine(request))
    community_uow = CommunityUnitOfWork(session_factory)

    auth_user = _to_auth_user(user)
    target_permission = Permission("server:update")

    async with community_uow as uow:
        memberships = await uow.memberships.list_for_user(auth_user.user_id)
        for membership in memberships:
            role_ids = await uow.memberships.list_role_ids(membership.id)
            for role in await uow.roles.get_by_ids(role_ids):
                if target_permission in role.permissions:
                    return True

    return False


async def require_server_update_in_any_community(
    user: Annotated[User, Depends(get_current_user)],
    allowed: Annotated[bool, Depends(holds_server_update_in_any_community)],
) -> User:
    """Dependency: refuse the caller unless it holds ``server:update`` in a community.

    The rule is :func:`holds_server_update_in_any_community`.
    """

    if not allowed:
        raise _forbidden(Permission("server:update"))
    return user


def _to_auth_user(user: User) -> AuthUser:
    """Project the identity ``User`` onto the community-domain authorization subject."""

    return AuthUser(
        user_id=CommunityUserId(user.id.value),
        is_platform_admin=user.is_platform_admin,
    )


def require_permission(
    operation: Permission,
    *,
    resource_type: str | None = None,
    resource_id_param: str | None = None,
    allow_platform_admin: bool = False,
) -> Callable[..., Awaitable[AuthUser]]:
    """Build a dependency enforcing the two-layer check for ``operation``.

    The dependency reads ``community_id`` from the path, runs Layer-1 visibility
    (non-member -> 404, no existence signal), then Layer-2 ``can`` for
    ``operation`` (member without the permission -> 403). For per-resource
    operations, pass ``resource_type`` and the path-parameter name carrying the
    resource id (``resource_id_param``) so the grant lookup is scoped to the
    exact resource (FR-AUTHZ-2). Returns the authorized :class:`AuthUser`.

    ``resource_type`` and ``resource_id_param`` are both-or-neither: pass both
    for a per-resource check or neither for a community-level check. Passing
    exactly one is a wiring mistake that would silently degrade a per-resource
    operation to a community-level grant lookup, so it raises here at
    dependency-construction time (fail-fast, before any request).

    ``allow_platform_admin`` is one of the two deliberate exceptions to the
    isolation posture (docs/app/SECURITY.md Section 7): when set, a platform admin
    passes the gate for *any* community — member or not — instead of getting the
    non-member 404. The admin axis does not pierce community isolation in general
    (read/rename stay membership-scoped); the one operation that opts in is
    community *deletion*, so an admin can clean up an orphaned
    community no one is left to administer (WEBUI_SPEC.md Section 3). The second
    exception does not use this flag: a community deletion is refused while the
    community holds a server, so a platform admin lists, stops and
    deletes those servers through the admin routes under
    ``/admin/communities/{community_id}/servers``, gated by
    ``require_platform_admin``. The member server routes keep this flag off, as
    their answers carry the server's configuration; the admin routes answer only
    the id, name and states a stop and a delete need.

    Route convention: the community path segment must be named ``community_id``
    (see ``_dependency`` below).
    """

    if (resource_type is None) != (resource_id_param is None):
        raise ValueError(
            "require_permission: resource_type and resource_id_param are "
            "both-or-neither; pass both for a per-resource check or neither "
            f"for a community-level check (got resource_type={resource_type!r}, "
            f"resource_id_param={resource_id_param!r})"
        )

    async def _dependency(
        request: Request,
        user: Annotated[User, Depends(get_current_user)],
        visibility: Annotated[MembershipVisibility, Depends(get_membership_visibility)],
        checker: Annotated[PermissionChecker, Depends(get_permission_checker)],
    ) -> AuthUser:
        return await authorize_two_layer(
            request=request,
            user=user,
            visibility=visibility,
            checker=checker,
            operation=operation,
            resource_type=resource_type,
            resource_id_param=resource_id_param,
            allow_platform_admin=allow_platform_admin,
        )

    return _dependency


async def authorize_two_layer(
    *,
    request: Request,
    user: User,
    visibility: MembershipVisibility,
    checker: PermissionChecker,
    operation: Permission,
    resource_type: str | None = None,
    resource_id_param: str | None = None,
    allow_platform_admin: bool = False,
) -> AuthUser:
    """Run the two-layer check for ``operation`` against an already-resolved user.

    The body of :func:`require_permission`'s dependency, lifted to module level so
    a dependency that resolves its subject some other way than the ``Authorization``
    header can reuse the identical decision instead of restating it.
    """

    auth_user = _to_auth_user(user)
    community = CommunityId(_community_id_from_path(request))

    if allow_platform_admin and auth_user.is_platform_admin:
        return auth_user

    if not await visibility.is_member(
        user_id=auth_user.user_id, community_id=community
    ):
        raise _not_found()

    resource_id = _resource_id_from_path(request, resource_id_param)
    resource = ResourceRef(
        community_id=community,
        resource_type=resource_type,
        resource_id=resource_id,
    )
    if not await checker.can(user=auth_user, operation=operation, resource=resource):
        raise _forbidden(operation)
    return auth_user


def require_download_access(
    operation: Permission,
    resource_from_request: Callable[[Request], str],
) -> Callable[..., Awaitable[AuthUser]]:
    """Build a download gate on ``operation``: Bearer token, grant, or cookie.

    A browser cannot put an ``Authorization`` header on a plain navigation, so a
    multi-GB body is fetched from a URL carrying a short-lived ``?grant=``
    instead. ``resource_from_request`` builds the opaque resource
    string the grant must be bound to, straight off the request, so the *same*
    callable can build it at issuance and at redemption — a binding that cannot
    drift.

    Three transports, tried in order, all resolving the same thing — *who* is
    asking:

    1. **``Authorization: Bearer``** wins whenever it is present, and a bad one is
       a 401 rather than a fall-through: the other two are the browser's fallback
       transports, never an escalation path around a rejected session token.
    2. **``?grant=``** — valid for its short ``download_grant_ttl_seconds`` window.
    3. **The download cookie** — tried when the grant is absent or no
       longer verifies, which is exactly the browser's retry of an interrupted
       transfer: it re-requests the original URL, whose grant has expired. A
       successful grant redemption mints that cookie
       (:mod:`mc_server_dashboard_api.download_cookie`), so the credential that
       outlives the transfer is one no access log ever saw. Falling through from a
       rejected grant to the cookie widens nothing: the cookie is verified against
       this request's resource on its own, and the holder of a leaked grant URL has
       no cookie to present.

    Whichever transport resolves the subject, the same two-layer check runs — none
    of the three proves *authority*, so none survives a permission revocation or a
    membership removal within its TTL.

    Every download this gates is server-scoped, so the Layer-2 lookup is fixed to
    ``resource_type='server'`` / ``resource_id_param='server_id'`` (FR-AUTHZ-2);
    only the permission and the resource string vary per download.

    Closing over the two values is safe under PEP 563 (``from __future__ import
    annotations``, top of this module): they are plain runtime values used in the
    body, never annotations — FastAPI resolves the ``Annotated[...]`` strings
    below against the module globals, where every name they use is defined.
    """

    async def _dependency(
        request: Request,
        credentials: Annotated[
            HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)
        ],
        authenticate: Annotated[AuthenticateRequest, Depends(get_authenticate_request)],
        authenticate_grant: Annotated[
            AuthenticateDownloadGrant, Depends(get_authenticate_download_grant)
        ],
        visibility: Annotated[MembershipVisibility, Depends(get_membership_visibility)],
        checker: Annotated[PermissionChecker, Depends(get_permission_checker)],
        tokens: Annotated[TokenService, Depends(get_token_service)],
        settings: Annotated[Settings, Depends(get_settings)],
        grant: str | None = None,
    ) -> AuthUser:
        # The resource a successful grant redemption should mint a cookie for;
        # ``None`` on every other path, which is every path that must not mint one.
        mint_for_resource: str | None = None
        if credentials is not None:
            try:
                user = (await authenticate(access_token=credentials.credentials)).user
            except InvalidAccessTokenError as exc:
                raise _unauthenticated() from exc
        else:
            cookie = request.cookies.get(DOWNLOAD_COOKIE_NAME)
            if grant is None and cookie is None:
                # No credential at all, answered before the resource is composed
                # so a malformed path id still reports whatever it reported before.
                raise _unauthenticated()
            resource = resource_from_request(request)
            redeemed = await _redeem_download_grant(
                authenticate_grant, grant=grant, resource=resource
            )
            if redeemed is not None:
                user = redeemed
                mint_for_resource = resource
            else:
                user = await _redeem_download_cookie(
                    authenticate_grant, cookie=cookie, resource=resource
                )

        auth_user = await authorize_two_layer(
            request=request,
            user=user,
            visibility=visibility,
            checker=checker,
            operation=operation,
            resource_type="server",
            resource_id_param="server_id",
        )
        if mint_for_resource is not None:
            # After the two-layer check, so a 403/404 mints nothing; the middleware
            # additionally withholds it from a non-2xx the route itself chooses.
            # Only a grant redemption mints: a cookie-authenticated retry does NOT
            # renew, so a cookie's life is bounded by the redemption that made it.
            token_cfg = settings.auth.token
            remember_download_cookie(
                request,
                value=tokens.issue_download_cookie(
                    IdentityUserId(auth_user.user_id.value), mint_for_resource
                ),
                path=request.url.path,
                max_age=token_cfg.download_cookie_ttl_seconds,
                secure=token_cfg.download_cookie_secure,
            )
        return auth_user

    return _dependency


async def _redeem_download_grant(
    authenticate_grant: AuthenticateDownloadGrant, *, grant: str | None, resource: str
) -> User | None:
    """The grant's subject, or ``None`` so the caller can try the cookie."""

    if grant is None:
        return None
    try:
        return await authenticate_grant(grant=grant, resource=resource)
    except InvalidDownloadGrantError:
        return None


async def _redeem_download_cookie(
    authenticate_grant: AuthenticateDownloadGrant, *, cookie: str | None, resource: str
) -> User:
    """The cookie's subject; 401 when it is missing or does not verify.

    The last transport, so this is where the request runs out of credentials.
    """

    if cookie is None:
        raise _unauthenticated()
    try:
        return await authenticate_grant.from_cookie(cookie=cookie, resource=resource)
    except InvalidDownloadCookieError as exc:
        raise _unauthenticated() from exc


def path_uuid(request: Request, param: str) -> uuid.UUID:
    """The named path segment, parsed the way FastAPI would coerce a UUID param.

    Lets a ``resource_from_request`` callable bind a grant to canonical id text
    without re-declaring the segments as typed parameters — a second typed
    declaration makes FastAPI validate and report a malformed id twice.
    A malformed id still raises the framework's own path 422.
    """

    value = _resource_id_from_path(request, param)
    assert value is not None
    return value


class DeferredAuthz(NamedTuple):
    """A deferred per-resource authorization bundle.

    Some write gates cannot be a fixed-operation :func:`require_permission`
    because the required code depends on the request: the schedule write gate
    requires ``schedule:manage`` *plus* the permission for the schedule's action — known
    only to the use case. So the dependency runs Layer-1
    membership at the edge and hands the route the authorized :class:`AuthUser`
    plus an ``authorize(code)`` callable bound to the target resource; the use
    case calls it per required code and raises on the first the caller lacks.
    The server PATCH uses the bundle to check the single ``server:update`` code
    inside the use case.
    """

    auth_user: AuthUser
    authorize: Callable[[str], Awaitable[bool]]


def require_deferred_authz(
    *, resource_type: str, resource_id_param: str
) -> Callable[..., Awaitable[DeferredAuthz]]:
    """Build a deferred per-resource authorization dependency.

    Runs the same Layer-1 membership check as :func:`require_permission`
    (non-member -> 404, no existence signal), then returns the
    :class:`DeferredAuthz` bundle. The per-operation Layer-2 ``can`` decision is
    deferred to the bound ``authorize`` callable, scoped to the named resource so
    a per-resource grant applies (FR-AUTHZ-2). The use case decides *which*
    codes to require (see :class:`DeferredAuthz`); the edge maps its denial to a
    403 carrying the missing code.
    """

    async def _dependency(
        request: Request,
        user: Annotated[User, Depends(get_current_user)],
        visibility: Annotated[MembershipVisibility, Depends(get_membership_visibility)],
        checker: Annotated[PermissionChecker, Depends(get_permission_checker)],
    ) -> DeferredAuthz:
        auth_user = _to_auth_user(user)
        community = CommunityId(_community_id_from_path(request))
        if not await visibility.is_member(
            user_id=auth_user.user_id, community_id=community
        ):
            raise _not_found()
        resource_id = _resource_id_from_path(request, resource_id_param)
        resource = ResourceRef(
            community_id=community,
            resource_type=resource_type,
            resource_id=resource_id,
        )

        async def authorize(code: str) -> bool:
            return await checker.can(
                user=auth_user, operation=Permission(code), resource=resource
            )

        return DeferredAuthz(auth_user=auth_user, authorize=authorize)

    return _dependency


async def require_platform_admin(
    user: Annotated[User, Depends(get_current_user)],
) -> User:
    """Dependency requiring the platform-admin axis (FR-AUTHZ-5).

    This axis lives outside any Community, so it is decided directly on the
    user's ``is_platform_admin`` flag; a non-admin gets 403.
    """

    if not user.is_platform_admin:
        raise _forbidden()
    return user


# Parses a raw path id the same way FastAPI coerces a ``uuid.UUID`` route param,
# so a malformed id raises pydantic's ``uuid_parsing`` error rather than a bare
# ``ValueError``.
_UUID_PATH_ADAPTER: TypeAdapter[uuid.UUID] = TypeAdapter(uuid.UUID)


def _resource_id_from_path(request: Request, param: str | None) -> uuid.UUID | None:
    if param is None:
        return None
    if param not in request.path_params:
        # Fail-closed by design: a per-resource check whose route does not
        # declare the named path param is a server-side misconfiguration. Raise
        # a diagnosable RuntimeError (-> 500) instead of an opaque KeyError.
        raise RuntimeError(
            f"require_permission: path param {param!r} is not declared by route "
            f"{request.url.path!r}; the route must include a "
            f"{{{param}}} path segment"
        )
    raw = request.path_params[param]
    if isinstance(raw, uuid.UUID):
        return raw
    try:
        return _UUID_PATH_ADAPTER.validate_python(str(raw))
    except ValidationError as exc:
        # A malformed (non-UUID) path id must yield the same 422 FastAPI emits
        # when a ``server_id: uuid.UUID`` route param fails to coerce -- this
        # auth dependency runs first, so without re-raising as a validation
        # error the bare ValueError would surface as a 500. Stamp
        # the parse error with the ``("path", param)`` loc so the body matches
        # the framework's native path-validation 422.
        errors = [
            {**err, "loc": ("path", param)} for err in exc.errors(include_url=False)
        ]
        raise RequestValidationError(errors) from exc


def _community_id_from_path(request: Request) -> uuid.UUID:
    # Read ``community_id`` from the request path rather than declaring it as a
    # typed parameter on the auth dependency: the route handler already declares
    # it, and a second typed declaration here makes FastAPI validate + report a
    # malformed id twice in the 422 errors array. Reusing the shared
    # helper keeps the malformed-id -> 422 (reported once) behavior; the
    # ``community_id`` segment is always present by route convention, so the
    # ``None`` case (no param) cannot occur here.
    community_id = _resource_id_from_path(request, "community_id")
    assert community_id is not None
    return community_id


def _not_found() -> ProblemException:
    # Layer-1: non-members get no existence signal (FR-COMM-3, REQUIREMENTS.md 6.4).
    return problem(status.HTTP_404_NOT_FOUND, "not_found")


def _forbidden(operation: Permission | None = None) -> ProblemException:
    # ``reason`` stays the stable ``"forbidden"`` code; when the denial is gated
    # on a specific operation, carry its code as the ``permission`` extension
    # member so the Web UI can name the missing permission in its toast.
    # This leaks only which permission a known endpoint requires — static,
    # documented catalog data (WEBUI_SPEC.md 2.2) — not resource existence.
    extensions = {"permission": operation.value} if operation is not None else None
    return problem(status.HTTP_403_FORBIDDEN, "forbidden", extensions=extensions)
