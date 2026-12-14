"""FastAPI application factory — the process edge / wiring entry point.

Loads configuration, installs structured logging and the correlation-ID
middleware, builds the async engine, and mounts the routers. This is the only
place (with :mod:`dependencies`) that reads configuration and constructs
adapters (ARCHITECTURE.md Section 2.1, CONFIGURATION.md Section 1).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import logging
import os
import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Request, status
from fastapi.responses import JSONResponse

from mc_server_dashboard_api.audit.adapters.clock import (
    SystemClock as AuditSystemClock,
)
from mc_server_dashboard_api.audit.adapters.recorder import LoggingAuditRecorder
from mc_server_dashboard_api.audit.adapters.writer import SqlAlchemyAuditWriter
from mc_server_dashboard_api.audit.api import audit
from mc_server_dashboard_api.community.api import (
    admin_communities,
    communities,
    grants,
    me,
    members,
    roles,
)
from mc_server_dashboard_api.config import (
    Settings,
    describe_settings_error,
    load_settings,
)
from mc_server_dashboard_api.core.adapters.api_process_lock import (
    take_api_process_lock,
)
from mc_server_dashboard_api.core.adapters.database import (
    SqlAlchemyDatabasePing,
    create_engine,
    create_session_factory,
    translate_connect_outages,
)
from mc_server_dashboard_api.core.adapters.installation import read_installation_id
from mc_server_dashboard_api.core.adapters.metrics import HTTP_TELEMETRY
from mc_server_dashboard_api.core.api import health, meta, readiness
from mc_server_dashboard_api.dataplane.api import transfers
from mc_server_dashboard_api.dataplane.api.condition_order import ConditionWriteOrder
from mc_server_dashboard_api.dataplane.api.uploads import SnapshotUploads
from mc_server_dashboard_api.dependencies import (
    build_brute_force_config,
    build_registration_config,
    has_body_credential,
)
from mc_server_dashboard_api.docs import mount_docs
from mc_server_dashboard_api.download_cookie import download_cookie_middleware
from mc_server_dashboard_api.fleet.adapters.clock import SystemClock as FleetSystemClock
from mc_server_dashboard_api.fleet.adapters.control_plane import (
    ControlPlaneState,
    GrpcControlPlane,
)
from mc_server_dashboard_api.fleet.adapters.drain_store import (
    SqlAlchemyWorkerDrainStore,
)
from mc_server_dashboard_api.fleet.adapters.grpc_server import (
    WorkerSessionServicer,
    make_grpc_server,
)
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.fleet.adapters.registry import InMemoryWorkerRegistry
from mc_server_dashboard_api.fleet.adapters.relay_server import register_relay_service
from mc_server_dashboard_api.fleet.adapters.relay_state import (
    BedrockTunnelTable,
    JoinTokenTable,
    RelayRegistration,
)
from mc_server_dashboard_api.fleet.api import events as server_events
from mc_server_dashboard_api.fleet.api import workers
from mc_server_dashboard_api.fleet.application.set_worker_drain import (
    WorkerDrainLocks,
)
from mc_server_dashboard_api.fleet.domain.value_objects import (
    WorkerId as FleetWorkerId,
)
from mc_server_dashboard_api.gc_pass import ResumePoint
from mc_server_dashboard_api.http_body_limit import RequestBodyLimitMiddleware
from mc_server_dashboard_api.http_problem import (
    install_problem_handlers,
    install_problem_openapi,
    problem_openapi_response,
    problem_response,
    unhandled_exception_middleware,
)
from mc_server_dashboard_api.http_streaming import AbortFailedBodyMiddleware
from mc_server_dashboard_api.identity.adapters.clock import (
    SystemClock as IdentitySystemClock,
)
from mc_server_dashboard_api.identity.adapters.login_attempt_store import (
    SqlAlchemyLoginAttemptStore,
)
from mc_server_dashboard_api.identity.adapters.prune_login_attempts_loop import (
    run_prune_login_attempts_loop,
)
from mc_server_dashboard_api.identity.adapters.sweep_refresh_tokens_loop import (
    run_sweep_refresh_tokens_loop,
)
from mc_server_dashboard_api.identity.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as IdentityUnitOfWork,
)
from mc_server_dashboard_api.identity.api import admin_users, auth, users
from mc_server_dashboard_api.identity.application.prune_login_attempts import (
    PruneLoginAttempts,
)
from mc_server_dashboard_api.identity.application.sweep_refresh_tokens import (
    SweepRefreshTokens,
)
from mc_server_dashboard_api.logging import configure_logging, route_uvicorn_logging
from mc_server_dashboard_api.middleware import (
    CorrelationIdMiddleware,
    ForwardedSchemeMiddleware,
    security_headers_middleware,
    strip_no_content_body_headers_middleware,
)
from mc_server_dashboard_api.observability import (
    create_observability_app,
    start_observability_listener,
)
from mc_server_dashboard_api.servers.adapters.backup_store import (
    StorageBackupStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.bedrock_tunnel_sync import (
    BedrockTunnelSyncer,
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
from mc_server_dashboard_api.servers.adapters.file_store import (
    StorageFileStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.game_session_prune_loop import (
    run_game_session_prune_loop,
)
from mc_server_dashboard_api.servers.adapters.jar_provisioner import (
    CatalogJarProvisioner,
)
from mc_server_dashboard_api.servers.adapters.late_snapshot_result_sink import (
    ServersLateSnapshotResultSink,
)
from mc_server_dashboard_api.servers.adapters.late_stop_result_sink import (
    ServersLateStopResultSink,
)
from mc_server_dashboard_api.servers.adapters.lifecycle_lock import PgLifecycleLock
from mc_server_dashboard_api.servers.adapters.notifier import RealTimeEventsNotifier
from mc_server_dashboard_api.servers.adapters.plugin_cache_gc_loop import (
    run_plugin_cache_gc_loop,
)
from mc_server_dashboard_api.servers.adapters.plugin_cache_references import (
    PluginCacheReferences,
)
from mc_server_dashboard_api.servers.adapters.plugin_cache_store import (
    ObjectPluginCacheStore,
)
from mc_server_dashboard_api.servers.adapters.reconciler_loop import (
    run_reconciler_loop,
)
from mc_server_dashboard_api.servers.adapters.resource_pack_gc_loop import (
    run_resource_pack_gc_loop,
)
from mc_server_dashboard_api.servers.adapters.resource_pack_store import (
    ObjectResourcePackStore,
)
from mc_server_dashboard_api.servers.adapters.schedule_loop import (
    drain_schedule_loop,
    run_schedule_loop,
)
from mc_server_dashboard_api.servers.adapters.server_route_resolver import (
    ServersServerRouteResolver,
)
from mc_server_dashboard_api.servers.adapters.server_state_sink import (
    ServersServerStateSink,
)
from mc_server_dashboard_api.servers.adapters.session_sink import ServersSessionSink
from mc_server_dashboard_api.servers.adapters.snapshot_loop import run_snapshot_loop
from mc_server_dashboard_api.servers.adapters.store_capacity import (
    UnmeasuredStoreCapacity,
    WatchedStoreCapacity,
    run_store_capacity_loop,
)
from mc_server_dashboard_api.servers.adapters.store_generation import (
    StorageGenerationReader,
)
from mc_server_dashboard_api.servers.adapters.store_references import (
    SqlAlchemyStoreDatabase,
)
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.api import backups as server_backups
from mc_server_dashboard_api.servers.api import catalog as server_catalog
from mc_server_dashboard_api.servers.api import files as server_files
from mc_server_dashboard_api.servers.api import groups as server_groups
from mc_server_dashboard_api.servers.api import modpacks as server_modpacks
from mc_server_dashboard_api.servers.api import plugins as server_plugins
from mc_server_dashboard_api.servers.api import ports as server_ports
from mc_server_dashboard_api.servers.api import resource_packs as server_resource_packs
from mc_server_dashboard_api.servers.api import schedules as server_schedules
from mc_server_dashboard_api.servers.api import servers
from mc_server_dashboard_api.servers.application.backups import (
    CreateBackup,
    PruneScheduledBackups,
    RetentionPrunes,
)
from mc_server_dashboard_api.servers.application.bedrock_sweep import (
    SweepBedrockPorts,
)
from mc_server_dashboard_api.servers.application.final_snapshot_session_ends import (
    FinalSnapshotSessionEnds,
)
from mc_server_dashboard_api.servers.application.game_sessions import PruneGameSessions
from mc_server_dashboard_api.servers.application.lifecycle import (
    RestartServer,
    SendServerCommand,
    StartServer,
    StopServer,
)
from mc_server_dashboard_api.servers.application.nothing_held import NothingHeld
from mc_server_dashboard_api.servers.application.plugin_cache_gc import (
    RunPluginCacheGc,
)
from mc_server_dashboard_api.servers.application.reconciler import RunReconcilerTick
from mc_server_dashboard_api.servers.application.resource_pack_gc import (
    RunResourcePackGc,
)
from mc_server_dashboard_api.servers.application.rowless_archive_gc import (
    ReclaimRowlessBackupArchives,
)
from mc_server_dashboard_api.servers.application.schedule_runner import (
    ExecuteScheduleAction,
    RunScheduleTick,
    effective_warning_grace,
)
from mc_server_dashboard_api.servers.application.snapshot_scheduler import (
    RunSnapshotCadenceTick,
    SnapshotServer,
)
from mc_server_dashboard_api.servers.application.start_intent_lock import (
    StartIntentLock,
)
from mc_server_dashboard_api.servers.application.startup_reset import (
    ResetUnverifiableObservedStates,
)
from mc_server_dashboard_api.servers.application.stop_convergence import (
    StopConvergenceGuard,
)
from mc_server_dashboard_api.servers.application.stop_dispatch_refusals import (
    StopDispatchRefusals,
)
from mc_server_dashboard_api.servers.application.stop_intents import (
    StopIntentCounter,
)
from mc_server_dashboard_api.servers.application.unannounced_refusals import (
    UnannouncedRefusals,
)
from mc_server_dashboard_api.servers.application.unrecorded_stops import (
    UnrecordedStops,
)
from mc_server_dashboard_api.servers.application.warn_missing_ports import (
    WarnLegacyMissingPorts,
)
from mc_server_dashboard_api.servers.domain.errors import (
    LifecycleLockLostError,
    ServerPartlyDeletedError,
)
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.store_capacity import StoreCapacity
from mc_server_dashboard_api.storage.adapters.capacity import (
    SeaweedVolumeCapacityProbe,
    StatvfsCapacityProbe,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_client import (
    make_s3_client_factory,
)
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.adapters.ownership import (
    FsStoreOwnership,
    ObjectStoreOwnership,
)
from mc_server_dashboard_api.storage.adapters.sweep_loop import (
    run_storage_sweep_loop,
)
from mc_server_dashboard_api.storage.domain.capacity import CapacityProbe
from mc_server_dashboard_api.versions.adapters.clock import (
    SystemClock as VersionsSystemClock,
)
from mc_server_dashboard_api.versions.adapters.composite import CompositeCatalog
from mc_server_dashboard_api.versions.adapters.fabric import FabricCatalog
from mc_server_dashboard_api.versions.adapters.forge import ForgeCatalog
from mc_server_dashboard_api.versions.adapters.http_fetcher import HttpxJsonFetcher
from mc_server_dashboard_api.versions.adapters.http_jar_fetcher import HttpxJarFetcher
from mc_server_dashboard_api.versions.adapters.jar_gc_loop import run_jar_gc_loop
from mc_server_dashboard_api.versions.adapters.paper import PaperCatalog
from mc_server_dashboard_api.versions.adapters.retry_cache import RetryCachingFetcher
from mc_server_dashboard_api.versions.adapters.server_jar_references import (
    ServerJarReferences,
)
from mc_server_dashboard_api.versions.adapters.storage_jar_pool import StorageJarPool
from mc_server_dashboard_api.versions.adapters.vanilla import VanillaCatalog
from mc_server_dashboard_api.versions.api import versions as versions_api
from mc_server_dashboard_api.versions.application.ensure_jar import EnsureJar
from mc_server_dashboard_api.versions.application.jar_gc import RunJarPoolGc
from mc_server_dashboard_api.versions.domain.catalog import VersionCatalog
from mc_server_dashboard_api.versions.domain.value_objects import (
    ServerType as CatalogServerType,
)
from mc_server_dashboard_api.webui import mount_webui

# Optional TOML config file location, overridable per deployment.
_CONFIG_FILE_ENV = "MCD_API_CONFIG_FILE"

# Margin added to the larger API transfer budget to form the Worker-side
# transfer deadline advertised in RegisterAck (issue #874). It keeps the Worker
# bound strictly above the API budget so the API-side dispatch timeout always
# fires first and the Worker bound stays a cleanup backstop, never the primary
# deadline that could kill a transfer the API still considers in flight. It must
# also exceed the 30 s the Worker holds back from a running snapshot's phases for
# its save-on restore (CONTROL_PLANE.md Section 5.2, issue #3511).
_TRANSFER_DEADLINE_MARGIN_SECONDS = 60

# How often the game_session retention prune loop wakes (RELAY.md Section 8, issue
# #957). The window is configured in *days* (relay.session_retention_days), so an
# hourly resolution is far finer than needed while keeping the table bounded.
_SESSION_PRUNE_TICK_SECONDS = 3600.0

# How often the refresh_token expiry sweep wakes (DATABASE.md Section 4, issue
# #4829). No endpoint's answer depends on it, so the cadence bounds only how long
# an expired row stays in the table.
_REFRESH_TOKEN_SWEEP_TICK_SECONDS = 3600.0


def _resolve_config_file() -> Path | None:
    raw = os.environ.get(_CONFIG_FILE_ENV)
    return Path(raw) if raw else None


def _build_storage(
    settings: Settings,
) -> tuple[FsStorage | ObjectStorage, FsStoreOwnership | ObjectStoreOwnership]:
    """Bind the :class:`Storage` Port to the config-selected adapter.

    Backend selection follows STORAGE.md Section 7. ``fs`` is the M1 default and
    ``remote-fs`` reuses it via a POSIX mount (Section 7.2). ``object`` binds the
    S3-compatible adapter (Section 7.3); its endpoint/bucket/credentials are
    required and a missing one fails fast at boot rather than starting with an
    unusable store (CONFIGURATION.md Section 3).

    Returned with it is the store's owner marker (Section 4.3, issue #3870), which
    gates the adapter's sweep and every GC on the store belonging to this
    database. The lifespan claims it at startup.
    """

    if settings.storage.backend in ("fs", "remote-fs"):
        root = Path(settings.storage.fs.root)
        fs_ownership = FsStoreOwnership(root)
        fs_storage = FsStorage(
            root,
            version_retention=settings.storage.version_retention,
            ownership=fs_ownership,
        )
        return fs_storage, fs_ownership
    obj = settings.storage.object
    # Treat empty/whitespace as missing, not just None: compose interpolates an unset
    # ``${MCD_API_STORAGE__OBJECT__ACCESS_KEY}`` to "" rather than dropping it, so an
    # `is None`-only guard would boot a silently-unauthenticated deployment against
    # SeaweedFS (which accepts blank-credential clients). Fail fast instead (#702).
    missing = [
        name
        for name in ("endpoint", "bucket", "access_key", "secret_key")
        if not (getattr(obj, name) or "").strip()
    ]
    if missing:
        raise ValueError(
            "storage.backend 'object' requires non-empty "
            + ", ".join(f"storage.object.{name}" for name in missing)
        )
    assert obj.endpoint is not None
    assert obj.bucket is not None
    assert obj.access_key is not None
    assert obj.secret_key is not None
    client_factory = make_s3_client_factory(
        endpoint=obj.endpoint,
        bucket=obj.bucket,
        access_key=obj.access_key,
        secret_key=obj.secret_key,
        connect_timeout=obj.connect_timeout_seconds,
        read_timeout=obj.read_timeout_seconds,
        retry_max_attempts=obj.retry_max_attempts,
    )
    object_ownership = ObjectStoreOwnership(client_factory, bucket=obj.bucket)
    object_storage = ObjectStorage(
        client_factory,
        version_retention=settings.storage.version_retention,
        ownership=object_ownership,
    )
    return object_storage, object_ownership


def _build_capacity_probe(settings: Settings) -> CapacityProbe | None:
    """Bind the capacity probe that measures the store's filesystem (issue #4151).

    ``fs`` and ``remote-fs`` read their root's filesystem. ``object`` reads the
    SeaweedFS volume server when ``storage.object.seaweedfs_volume_url`` is set,
    and has no probe otherwise: a generic S3 store reports no capacity
    (STORAGE.md Section 7.5).
    """

    if settings.storage.backend in ("fs", "remote-fs"):
        return StatvfsCapacityProbe(Path(settings.storage.fs.root))
    url = (settings.storage.object.seaweedfs_volume_url or "").strip()
    return SeaweedVolumeCapacityProbe(url) if url else None


def _build_resource_pack_store(
    settings: Settings,
) -> ObjectResourcePackStore | None:
    """Build the :class:`ResourcePackStore` adapter (issue #1176).

    Only available for the ``object`` storage backend; returns ``None`` for
    ``fs``/``remote-fs`` (the fs adapter is not implemented yet). The dependency
    layer raises 503 when the store is ``None``.
    """

    if settings.storage.backend in ("fs", "remote-fs"):
        return None
    obj = settings.storage.object
    assert obj.endpoint is not None
    assert obj.bucket is not None
    assert obj.access_key is not None
    assert obj.secret_key is not None
    return ObjectResourcePackStore(
        make_s3_client_factory(
            endpoint=obj.endpoint,
            bucket=obj.bucket,
            access_key=obj.access_key,
            secret_key=obj.secret_key,
            connect_timeout=obj.connect_timeout_seconds,
            read_timeout=obj.read_timeout_seconds,
            retry_max_attempts=obj.retry_max_attempts,
        )
    )


def _build_plugin_cache_store(
    settings: Settings,
) -> ObjectPluginCacheStore | None:
    """Build the content-addressed plugin cache store (issue #1306).

    Only available for the ``object`` storage backend; returns ``None`` for
    ``fs``/``remote-fs`` (no fs adapter yet). The dependency layer raises 503 when
    the store is ``None``.
    """

    if settings.storage.backend in ("fs", "remote-fs"):
        return None
    obj = settings.storage.object
    assert obj.endpoint is not None
    assert obj.bucket is not None
    assert obj.access_key is not None
    assert obj.secret_key is not None
    return ObjectPluginCacheStore(
        make_s3_client_factory(
            endpoint=obj.endpoint,
            bucket=obj.bucket,
            access_key=obj.access_key,
            secret_key=obj.secret_key,
            connect_timeout=obj.connect_timeout_seconds,
            read_timeout=obj.read_timeout_seconds,
            retry_max_attempts=obj.retry_max_attempts,
        )
    )


# Per-type source-host prefixes for the manual refresh (issue #286). The shared
# manifest cache is keyed by URL; a per-type refresh drops
# the cached last-good entries whose URL starts with that type's source host.
# Vanilla also fetches per-version detail JSON from a different host, which a
# host-prefix match does not cover — the per-type refresh targets the type's source
# manifest (the listing), and an all-types refresh clears the whole cache. Forge is
# the same shape: the prefix targets the maven-metadata listing host; the
# promotions feed (files.minecraftforge.net) and the per-build .sha1 are cleared by
# an all-types refresh (issue #307).
_CATALOG_SOURCE_PREFIXES: dict[CatalogServerType, str] = {
    CatalogServerType.VANILLA: "https://launchermeta.mojang.com",
    CatalogServerType.PAPER: "https://fill.papermc.io",
    CatalogServerType.FABRIC: "https://meta.fabricmc.net",
    CatalogServerType.FORGE: "https://maven.minecraftforge.net",
}


def _build_version_catalog() -> tuple[VersionCatalog, RetryCachingFetcher]:
    """Build the process-wide :class:`VersionCatalog` (ARCHITECTURE.md Section 7.3).

    One httpx2 fetcher wrapped in the retry + in-process TTL cache
    (FR-VER-2), shared by the vanilla (Mojang), Paper (PaperMC), Fabric
    (meta.fabricmc.net), and Forge (Forge Maven) catalogs so the last-good
    manifest cache is process-wide. A
    jittered, asyncio-backed backoff spaces retries; the cache TTL keeps the catalog
    serving through a transient source outage. The cache lives for the process
    lifetime, so this is built once and stored on app state. The fetcher is returned
    alongside the catalog so the manual-refresh seam (issue #286) can invalidate it
    and the lifespan can end its background refreshes (issue #4097).
    """

    fetcher = RetryCachingFetcher(
        inner=HttpxJsonFetcher(),
        sleep=asyncio.sleep,
        jitter=lambda: random.uniform(0.5, 1.5),
    )
    catalog = CompositeCatalog(
        by_type={
            CatalogServerType.VANILLA: VanillaCatalog(fetcher=fetcher),
            CatalogServerType.PAPER: PaperCatalog(fetcher=fetcher),
            CatalogServerType.FABRIC: FabricCatalog(fetcher=fetcher),
            CatalogServerType.FORGE: ForgeCatalog(fetcher=fetcher),
        }
    )
    return catalog, fetcher


def _validate_control_tls(settings: Settings) -> None:
    """Enforce the control-channel required-unless-insecure TLS rule (NFR-SEC-1).

    The gRPC listener serves over TLS when ``control.tls.cert_file`` and
    ``control.tls.key_file`` are both set. ``control.tls.insecure=true`` opts in
    to a plaintext listener (local/dev only). Exactly one posture must be
    chosen: with neither the cert/key pair nor ``insecure=true`` set, or with
    only one of cert/key set, startup fails fast. Mirrors the Worker's
    ``api.tls`` precedent (CONFIGURATION.md Section 6.1).
    """

    tls = settings.control.tls
    has_cert, has_key = tls.cert_file is not None, tls.key_file is not None
    if has_cert != has_key:
        raise ValueError(
            "control.tls.cert_file and control.tls.key_file must be set together"
        )
    if not has_cert and not tls.insecure:
        raise ValueError(
            "control.tls.cert_file and control.tls.key_file are required "
            "(or set control.tls.insecure=true for a plaintext dev listener)"
        )


def _warn_reconciler_grace_floor(settings: Settings) -> None:
    """Warn (not fatal) when the reconciler grace is too small to be safe (#822).

    Duplicate-start safety (issue #774/#812) hinges on the reconciler not racing
    an in-flight original dispatch: it must wait out the longest a started server's
    FIRST dispatch round-trip can still be in flight before it re-dispatches. A
    start's dispatch is hydrate-then-start, so that round-trip is bounded by the
    hydrate budget plus the start command deadline. The grace floor is therefore::

        grace_seconds > hydrate_timeout_seconds + command_timeout_seconds

    (Pre-#822 both phases shared ``command_timeout_seconds``, giving the historical
    ``grace > 2 × command_timeout_seconds``.) Below the floor, a slow first start
    can still be converging on the assigned Worker when the reconciler's orphan path
    re-places it elsewhere and starts a second live instance. This is a warning, not
    a hard failure, because the window only opens on a crash/timeout mid-start and
    operators may knowingly accept it. The stock ``grace_seconds=660`` exceeds the
    stock floor (600 + 30), so no warning fires by default. Operators who lower
    ``grace_seconds`` below the floor are warned.

    The stop-side final-snapshot budget (``snapshot_timeout_seconds``, issue #847)
    also bounds the floor. That budget bounds the SECOND dispatch of a stop (the
    held final snapshot), recovered by the reconciler's stale-stop arm. The arm has
    its own safety constraint, ``grace_seconds > snapshot_timeout_seconds`` (so the
    arm never clears a still-healthy snapshot hold mid-upload — which would reopen
    the #847 race the hold exists to close, now that the timeout path leans on the
    arm). With the stock values the duplicate-start bound (630) dominates the
    snapshot bound (600), but an operator who raises ``snapshot_timeout_seconds``
    above ``hydrate + command`` makes the snapshot bound binding — so the floor is
    ``max(hydrate + command, snapshot_timeout, stop_timeout)`` to enforce all
    constraints.

    The stop command's own worker round-trip budget (``stop_timeout_seconds``,
    issue #930) is the third term. It bounds the FIRST dispatch of a stale stop the
    reconciler replays (``redispatch_stop`` on an observed=running row): the row
    stays diverged while that dispatch is in flight, so grace must exceed it or the
    reconciler re-selects and re-dispatches the same stop before the first settles.
    With the stock 600 it sits under the duplicate-start bound (630), but an
    operator who raises it must keep grace above it.

    ``held_start_grace_seconds`` (issue #999) is the SHORTER grace for a
    ``redispatch_start`` that will skip hydrate (the assigned Worker is connected and
    holds a fresh working set), so it is bounded only by the start COMMAND deadline,
    not the hydrate budget: its floor is ``> command_timeout_seconds``. The full
    ``grace_seconds`` floor above is unchanged — every hydrating start and every
    stop-side action still waits it out, so the #822/#847 safety is intact.

    ``refused_stop_grace_seconds`` (issue #2478) is the SHORTER grace for a
    ``redispatch_stop`` whose previous stop dispatch the Worker REFUSED, and it has
    no floor here on purpose. Every floor above budgets for a round trip that may
    still be running; this grace is taken only once the Worker has ANSWERED, which is
    that round trip ending. Concretely, the only term of the floor that governs
    ``redispatch_stop`` is ``stop_timeout_seconds`` (#930) — do not replay a stop
    whose first dispatch may still be in flight — and a returned refusal settles it.
    ``BUSY`` is excluded from what counts as a refusal precisely because it is the
    Worker reporting that something else IS in flight for the id. The other two terms
    are untouched: #822 belongs to the hydrating start paths and #847 to
    ``clear_stale_assignment``, and a refusal lets neither take this grace. A stop
    that finished but whose write failed (issue #3441) lets ``clear_stale_assignment``
    take it too, and still meets #847: that record is made only while no final
    snapshot can be uploading, and dropped before the next one is dispatched. A stop
    divergence with neither record — including every one that survives a restart —
    keeps the full ``grace_seconds``.
    """

    floor = max(
        settings.control.hydrate_timeout_seconds
        + settings.control.command_timeout_seconds,
        settings.control.snapshot_timeout_seconds,
        settings.control.stop_timeout_seconds,
    )
    if settings.reconciler.grace_seconds <= floor:
        logging.getLogger(__name__).warning(
            "reconciler.grace_seconds (%d) <= max("
            "control.hydrate_timeout_seconds (%d) + "
            "control.command_timeout_seconds (%d), "
            "control.snapshot_timeout_seconds (%d), "
            "control.stop_timeout_seconds (%d)); a slow start re-dispatched by "
            "the reconciler before its first round-trip settles can spawn a "
            "duplicate live instance (issue #822), the stale-stop arm can clear "
            "a still-healthy final-snapshot hold mid-upload (issue #847), or a "
            "stale stop can be re-dispatched before its first round-trip settles "
            "(issue #930). Raise grace_seconds above %d.",
            settings.reconciler.grace_seconds,
            settings.control.hydrate_timeout_seconds,
            settings.control.command_timeout_seconds,
            settings.control.snapshot_timeout_seconds,
            settings.control.stop_timeout_seconds,
            floor,
        )
    # The held-start short grace (issue #999) only covers a command-only
    # redispatch_start (hydrate skipped), so its floor is the start COMMAND deadline,
    # not the hydrate budget. The full grace_seconds floor above is unchanged.
    if (
        settings.reconciler.held_start_grace_seconds
        <= settings.control.command_timeout_seconds
    ):
        logging.getLogger(__name__).warning(
            "reconciler.held_start_grace_seconds (%d) <= "
            "control.command_timeout_seconds (%d); a held-server start re-dispatched "
            "by the reconciler before its command round-trip settles can race the "
            "in-flight start (issue #999). Raise held_start_grace_seconds above %d.",
            settings.reconciler.held_start_grace_seconds,
            settings.control.command_timeout_seconds,
            settings.control.command_timeout_seconds,
        )


def _warn_data_plane_base_url_fallback(settings: Settings) -> None:
    """Warn when the Worker-facing data-plane URL is only the public URL (#2564).

    ``server.data_plane_base_url`` is optional; left unset it resolves to
    ``server.public_base_url`` (``effective_data_plane_base_url``, issue #1549), so
    Workers are handed the public URL for hydrate/snapshot transfers. That is
    correct when the public URL is directly reachable, and silently wrong when it
    routes through a body-size-capped edge (Cloudflare Tunnel, ~100 MB): the
    snapshot upload 413s and world progression is lost on every stop. Nothing
    reports it at boot — the Worker registers fine and the control plane looks
    healthy — so it first appears at the first snapshot of a non-trivial server,
    and for a cross-host Worker (DEPLOYMENT.md Section 8) on a different machine
    from the API, with nothing connecting it back to the unset setting.

    A warning, not a hard failure: the API cannot tell whether the public URL is
    behind a capped edge, so this condition is a proxy for the fault rather than
    the fault itself, and the fallback is the documented correct default for a
    deployment with no edge proxy (CONFIGURATION.md Section 5.1). The fail-fast
    guards in ``create_app`` are reserved for configs that are broken under every
    topology. Setting ``data_plane_base_url`` explicitly — including to the same
    value as ``public_base_url`` — states the intent and silences this, which is
    why the check is on the fallback and not on the two URLs being equal.

    Silent for the shipped ``compose.yaml``: it always sets
    ``MCD_API_SERVER__DATA_PLANE_BASE_URL``, pinned to the internal compose address
    regardless of ``PUBLIC_BASE_URL`` (issue #1549).
    """

    # Mirrors the ``or`` in ``effective_data_plane_base_url``, so a blank-collapsed
    # value counts as unset here exactly as it does there.
    if settings.server.data_plane_base_url or not settings.server.public_base_url:
        return
    logging.getLogger(__name__).warning(
        "server.data_plane_base_url is unset; Workers will be handed "
        "server.public_base_url (%s) for hydrate/snapshot transfers (issue #1549). "
        "That is correct only if Workers can reach that URL directly. If it routes "
        "through a body-size-capped edge (e.g. Cloudflare Tunnel, ~100 MB) every "
        "working-set upload above the cap is rejected and world progression is lost "
        "on every stop — a failure that first surfaces at snapshot time, not here. "
        "Set server.data_plane_base_url to an address Workers can reach that is not "
        "behind that edge (DEPLOYMENT.md Section 8); set it explicitly to the same "
        "value to confirm the fallback is intended and silence this.",
        settings.server.public_base_url,
    )


async def _lifecycle_lock_lost(_request: Request, _exc: Exception) -> JSONResponse:
    """Answer an operation that lost its per-server lifecycle lock (issue #3927).

    It stopped before its next write that relied on the lock, so retrying it is
    the remedy: a transient 503. Every route that runs a lock holder can meet it.
    The routes that audit their failures map it themselves to keep the audit row;
    the rest are answered here once.
    """

    return problem_response(status.HTTP_503_SERVICE_UNAVAILABLE, "lifecycle_lock_lost")


async def _deletion_incomplete(_request: Request, _exc: Exception) -> JSONResponse:
    """Answer an operation on a server whose delete did not finish (issue #4813).

    The delete got past its working-set prune and the row stayed, so deleting
    the server again is the one thing left to do. Every route that refuses it
    maps it itself, to record its ``denied`` audit row (issue #5031); this
    answers the same 409 for a caller that does not.
    """

    return problem_response(status.HTTP_409_CONFLICT, "deletion_incomplete")


def create_app(settings: Settings | None = None) -> FastAPI:
    if settings is None:
        try:
            settings = load_settings(_resolve_config_file())
        except (ValueError, OSError) as exc:
            # pydantic's own message echoes a failed section check's input, the
            # section's secrets included (issue #4763). ``from None`` keeps it out
            # of the traceback too.
            raise ValueError(
                f"invalid configuration: {describe_settings_error(exc)}"
            ) from None

    # Install the configured log handler/formatter BEFORE any validation that
    # logs, so warnings (bedrock_enabled-without-relay, reconciler grace-floor)
    # respect log.format=json instead of falling through to logging.lastResort
    # as plain text (issue #1992).
    configure_logging(settings.log.level, settings.log.format)

    # The token signing key is a required secret whenever the auth endpoints are
    # mounted (CONFIGURATION.md Section 5.3); fail fast at boot rather than
    # starting unable to issue or verify tokens (Section 3).
    if settings.auth.token.signing_key is None:
        raise ValueError("auth.token.signing_key is required to mount auth endpoints")

    # The Worker credential is a required secret whenever the control plane is
    # enabled (CONFIGURATION.md Section 5.1); fail fast rather than starting a
    # control-plane server that would admit any Worker (Section 3, NFR-SEC-1).
    if settings.control.enabled and not settings.control.worker_credential:
        raise ValueError(
            "control.worker_credential is required when control.enabled is true"
        )

    # The relay credential and base domain are required whenever the game-ingress
    # relay is enabled (RELAY.md Section 13); fail fast rather than serving a
    # RelayService that would admit any relay (NFR-SEC-1) or building a
    # ``join_hostname`` with no base domain. Mirrors the Worker-credential guard,
    # and ``not <secret>`` treats a blank-collapsed-to-None as missing (#943).
    if settings.relay.enabled:
        if not settings.relay.credential:
            raise ValueError("relay.credential is required when relay.enabled is true")
        if not settings.relay.base_domain:
            raise ValueError("relay.base_domain is required when relay.enabled is true")
        # The RelayService is served on the *same* gRPC listener as WorkerService
        # (RELAY.md Section 6), which only starts when control.enabled. With the
        # control plane off there is no listener to attach RelayService to, so the
        # relay would be silently unserved while join_hostname is still exposed
        # (PR #973 review). Fail fast rather than half-enabling the relay.
        if not settings.control.enabled:
            raise ValueError(
                "relay.enabled requires control.enabled "
                "(the RelayService shares the control-plane gRPC listener)"
            )

    # bedrock_enabled has no effect without relay.enabled: the deployment gate is
    # relay.enabled AND relay.bedrock_enabled (RelaySettings docstring), so with
    # the relay off no bedrock_port is ever allocated and the flag is silently
    # inert (issue #1552). Warn (not fatal) rather than leaving the contradictory
    # config undiagnosed.
    if settings.relay.bedrock_enabled and not settings.relay.enabled:
        logging.getLogger(__name__).warning(
            "relay.bedrock_enabled is true but relay.enabled is false; "
            "bedrock_enabled has no effect without the relay (the deployment gate "
            "is relay.enabled AND relay.bedrock_enabled). Set relay.enabled=true "
            "or drop relay.bedrock_enabled."
        )

    # The control channel must be authenticated AND encrypted (NFR-SEC-1). The
    # gRPC listener serves over TLS when control.tls.cert_file/key_file are both
    # set; control.tls.insecure=true opts in to a plaintext listener for
    # local/dev only. Require one or the other — fail fast rather than silently
    # binding plaintext. Mirrors the Worker's api.tls required-unless-insecure
    # rule (CONFIGURATION.md Section 6.1).
    if settings.control.enabled:
        _validate_control_tls(settings)
        # Warn (not fatal) if the reconciler grace is too small to keep the
        # duplicate-start window closed against the start's hydrate+command budget
        # (issue #822). Only meaningful when the control plane — and thus the
        # reconciler — is enabled.
        _warn_reconciler_grace_floor(settings)
        # Warn (not fatal) if Workers will be handed the public URL for
        # hydrate/snapshot transfers because data_plane_base_url is unset (issue
        # #2564). Gated on the control plane like the grace floor: with no Worker
        # channel the data-plane URL is never advertised to anyone.
        _warn_data_plane_base_url_fallback(settings)

    # Bind the Storage Port to the config-selected backend now, so an unsupported
    # backend (or, by construction, a missing fs root) fails fast at boot rather
    # than on first use (CONFIGURATION.md Section 3; STORAGE.md Section 7).
    storage, store_ownership = _build_storage(settings)

    # The store's capacity (issue #4151): watched once a minute on a lifespan task
    # below, when the backend has a probe.
    capacity_probe = _build_capacity_probe(settings)

    # Build the resource pack store (issue #1176): only available for the object
    # backend; None for fs/remote-fs.
    resource_pack_store = _build_resource_pack_store(settings)

    # Build the content-addressed plugin cache store (issue #1306): same backend
    # gating as the resource pack store.
    plugin_cache_store = _build_plugin_cache_store(settings)

    # Build the process-wide version catalog now so its in-process manifest cache
    # is shared across requests (FR-VER-2). No external secret is required, so it
    # cannot fail at boot; it is stored on app state below.
    version_catalog, version_fetcher = _build_version_catalog()

    heartbeat_timeout = dt.timedelta(seconds=settings.control.heartbeat_timeout_seconds)
    # Worker-side data-plane transfer bound advertised in RegisterAck (issue #874):
    # the larger of the two API transfer budgets plus a margin, so it is always
    # >= the API budget. The API-side dispatch timeout (hydrate/snapshot_timeout)
    # fires first; this Worker bound is the cleanup backstop that structurally
    # closes the unbounded-upload case (#869). Deriving it API-side keeps the
    # Worker on one source — no operator coordination across the two processes.
    transfer_deadline = dt.timedelta(
        seconds=max(
            settings.control.hydrate_timeout_seconds,
            settings.control.snapshot_timeout_seconds,
        )
        + _TRANSFER_DEADLINE_MARGIN_SECONDS
    )

    @asynccontextmanager
    async def serve(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(
            settings.database.url,
            pool_size=settings.database.pool_size,
            max_overflow=settings.database.max_overflow,
            pool_timeout=settings.database.pool_timeout_seconds,
            connect_timeout=settings.database.connect_timeout_seconds,
            statement_timeout=settings.database.statement_timeout_seconds,
        )
        # A refused connect is then typed, not the bare ``OSError`` a disk fault
        # raises too, so the problem handler answers it 503 (issue #4010).
        translate_connect_outages(engine)
        app.state.engine = engine
        # The data plane reads a server's assignment on this engine: the snapshot
        # publish's fence, which reads the row while holding the storage
        # per-server publish lock (issue #3544), and the hydrate's check that it
        # serves the assigned Worker (issue #4005). The fence gets its own
        # connection rather than a slot in the pool that operations waiting on
        # that lock can hold. One is enough: each read is a single short query.
        assignment_fence_engine = create_engine(
            settings.database.url,
            pool_size=1,
            max_overflow=0,
            pool_timeout=settings.database.pool_timeout_seconds,
            connect_timeout=settings.database.connect_timeout_seconds,
            statement_timeout=settings.database.statement_timeout_seconds,
        )
        translate_connect_outages(assignment_fence_engine)
        app.state.assignment_fence_engine = assignment_fence_engine
        app.state.settings = settings
        app.state.storage = storage
        # The snapshot uploads in flight (issue #3950): the data plane counts each
        # one in it, and every start that hydrates a Worker waits in it for that
        # Worker's uploads first, so each start below reads it from here.
        app.state.snapshot_uploads = SnapshotUploads()
        # The order of the working-set condition writes of a server's publishes
        # that overlap (issue #4639).
        app.state.condition_write_order = ConditionWriteOrder()
        # The retention prunes policy writes start after they commit (issue
        # #4168), cancelled at shutdown below.
        retention_prunes = RetentionPrunes()
        app.state.retention_prunes = retention_prunes
        app.state.resource_pack_store = resource_pack_store
        app.state.plugin_cache_store = plugin_cache_store
        app.state.version_catalog = version_catalog
        # The catalog's manifest-cache invalidator + per-type source prefixes, for
        # the platform-admin manual refresh (issue #286).
        app.state.version_cache_invalidator = version_fetcher
        app.state.version_source_prefixes = _CATALOG_SOURCE_PREFIXES
        # Readiness flag for /readyz (issue #282): the control-plane gRPC server
        # has not started yet; flipped True once start() returns below.
        app.state.grpc_started = False
        # When the control-plane listener started (issue #3966), set below once it
        # has; ``None`` while no listener runs.
        app.state.listener_started_at = None
        # Boot-time reachability probe for object storage (issue #945): a
        # misconfigured or unreachable S3 endpoint must fail fast with a clear
        # diagnostic rather than degrading silently at the first runtime op.
        if isinstance(storage, ObjectStorage):
            obj = settings.storage.object
            assert obj.endpoint is not None
            assert obj.bucket is not None
            await storage.check_reachable(endpoint=obj.endpoint, bucket=obj.bucket)
        # Claim the store for this database before anything destructive runs
        # (STORAGE.md Section 4.3, issue #3870): write the owner marker naming
        # this database's installation id if the store has none, but only on
        # evidence that the store is this database's (issue #3886): it is empty,
        # or the communities and resource packs its keys name are rows here, or
        # it holds only JARs and plugin blobs and this database is not a fresh
        # one. Every GC and sweep below re-reads it and refuses to run unless it
        # names this installation, so a store shared with another database is
        # never diffed against this one. A store this API did not claim does not
        # stop the app: serving and uploads go on, only the destructive passes
        # refuse.
        session_factory = create_session_factory(engine)
        await store_ownership.claim(
            await read_installation_id(session_factory),
            database=SqlAlchemyStoreDatabase(session_factory),
        )
        app.state.store_ownership = store_ownership
        # Where the JAR-pool GC's next pass starts (issue #3934). The periodic
        # pass and the manual trigger share it, so either resumes past a JAR at
        # which the other ended on an unreachable store. Set here, not under the
        # control plane, because the manual trigger runs without it.
        app.state.jar_gc_resume_point = ResumePoint()
        # Crash-recovery orphan sweep on startup (STORAGE.md Section 4.3, epic #8
        # note): reclaim any staging dir/prefix or superseded snapshot left by a
        # crash before this process serves. Idempotent and keyed off the live
        # pointer, so it never reclaims authoritative data. The fs sweep is
        # blocking I/O run off the event loop; the object sweep is async (S3 calls).
        if inspect.iscoroutinefunction(storage.sweep):
            await storage.sweep()
        else:
            await asyncio.to_thread(storage.sweep)
        # Then reclaim the backup archives no row names (issue #4106), which the
        # sweep cannot see: it reads no rows. The storage sweep loop below runs it
        # after each of its passes too, so a failure here is logged and the API
        # still starts.
        reclaim_rowless_archives = ReclaimRowlessBackupArchives(
            uow=ServersUnitOfWork(create_session_factory(engine)),
            backup_store=StorageBackupStoreAdapter(storage=storage),
            clock=ServersSystemClock(),
            ownership=store_ownership,
            lifecycle_lock=PgLifecycleLock(engine=engine),
            grace=dt.timedelta(
                seconds=settings.storage_sweep.rowless_archive_grace_seconds
            ),
        )
        try:
            await reclaim_rowless_archives()
        except Exception:  # noqa: BLE001 - the loop retries; the API must start
            logging.getLogger(__name__).exception(
                "row-less backup archive reclaim at startup failed; the storage "
                "sweep loop runs it again"
            )
        # Bedrock gate-flip sweep (issue #1588): when the Bedrock deployment
        # gate is on, allocate bedrock_port for every server that already has
        # an installed, enabled Geyser but no port (installed while the gate
        # was off). Idempotent and runs once at startup; a no-op when every
        # Geyser server already carries a port.
        if settings.relay.enabled and settings.relay.bedrock_enabled:
            bedrock_range = PortRange(
                start=settings.ports.bedrock_range_start,
                end=settings.ports.bedrock_range_end,
                reserved=frozenset({settings.relay.bedrock_tunnel_port}),
            )
            await SweepBedrockPorts(
                uow=ServersUnitOfWork(create_session_factory(engine)),
                port_range=bedrock_range,
                clock=ServersSystemClock(),
            )()
        # Drain intent outlives an API restart (issue #3535): seed the registry
        # with the persisted drained set before the gRPC server below can accept
        # a registration, so a drained Worker re-registers DRAINING. Workers
        # register only over the control plane, so with it disabled there is
        # nothing to restore.
        drained: frozenset[FleetWorkerId] = frozenset()
        if settings.control.enabled:
            drained = await SqlAlchemyWorkerDrainStore(
                create_session_factory(engine), clock=FleetSystemClock()
            ).drained()
        registry = InMemoryWorkerRegistry(
            clock=FleetSystemClock(),
            heartbeat_timeout=heartbeat_timeout,
            drained=drained,
        )
        app.state.worker_registry = registry
        # Process-wide per-Worker serialisation of drain toggles (issue #3535):
        # every request-scoped SetWorkerDrain shares it.
        app.state.worker_drain_locks = WorkerDrainLocks()
        # Process-wide record of which servers' last stop dispatch the Worker refused
        # (issue #2478). Shared by every StopServer that dispatches a stop — the HTTP
        # path, the schedule runner, and the reconciler's own replay — because it is
        # the reconciler that reads it, to tell a stop the Worker ANSWERED apart from
        # one that may never have been sent and so may still be in flight.
        app.state.stop_dispatch_refusals = StopDispatchRefusals()
        # Process-wide record of finished stops whose write failed (issue #3441),
        # shared the same way and for the same reader: without it the reconciler
        # cannot tell such a stop from one that may still be in flight.
        app.state.unrecorded_stops = UnrecordedStops()
        # Process-wide record of final-snapshot refusals whose write's COMMIT
        # failed (issue #4152), shared by every StopServer and ReleaseHeldServer:
        # the next refused attempt, whichever flow makes it, announces the
        # refusal, and a release by any of them forgets it.
        app.state.unannounced_refusals = UnannouncedRefusals()
        # Process-wide count of a hold's final snapshots that met a session end
        # (issue #4007), shared by every StopServer that takes a final snapshot:
        # the reconciler builds one per retry, so a private count never passes 1.
        app.state.final_snapshot_session_ends = FinalSnapshotSessionEnds()
        # Shared control-plane command-routing state: the servicer registers
        # sessions and resolves results on it; the GrpcControlPlane adapter
        # dispatches through it. The lifecycle use cases reach it via the adapter.
        # An EXPIRED answer to a server's latest stop that arrives after the
        # dispatch timed out goes into the shared refusal journal, so the
        # reconciler replays that stop on the short grace (issue #3736).
        control_plane_state = ControlPlaneState(
            late_stop_sink=ServersLateStopResultSink(app.state.stop_dispatch_refusals)
        )
        # Process-wide per-server exclusion over the stop convergence flows (issue
        # #3491): every StopServer — HTTP, schedule runner, reconciler, and the
        # late-snapshot sink — shares it, so one flow's release cannot land while
        # another flow's final snapshot of the same server is still unsettled. The
        # outstanding final snapshots are the control-plane state's own records.
        app.state.stop_convergence = StopConvergenceGuard(
            outstanding=lambda server_id: (
                control_plane_state.final_snapshot_outstanding(str(server_id.value))
            )
        )
        # Process-wide count of withdrawn start intents (issue #3739): every
        # StartServer reads it, and the HTTP and schedule-runner StopServers and
        # the drain bump it, so a stop of an intent is either seen by its start
        # before the start is sent or enqueued after that start. Every StopServer's
        # stop convergence (the reconciler's included) bumps it too, and reads the
        # starts sent that no stop has run behind yet (issue #3766). The
        # late-snapshot sink's StopServer keeps a private one by design: its
        # release neither bumps nor reads it.
        app.state.stop_intents = StopIntentCounter()
        # Process-wide record of which Worker holds nothing for each server
        # (issues #3387, #4312): the snapshot scheduler writes it and skips such
        # a server, every StartServer forgets a server's mark as it enqueues a
        # start, and every StopServer's release with the Worker gone reads it.
        app.state.nothing_held = NothingHeld()
        # Process-wide per-server lock over a start intent's commit and a failed
        # start's revert of it (issue #3741): every StartServer takes it, so a
        # revert's check and write cannot straddle a newer start's commit.
        app.state.start_intent_lock = StartIntentLock()
        app.state.control_plane = GrpcControlPlane(
            control_plane_state,
            clock=FleetSystemClock(),
            timeout_seconds=settings.control.command_timeout_seconds,
        )
        # Bedrock relay tunnel dispatch (issue #1544) shares the relay's
        # registration and its own tunnel-token table with the RelayService
        # servicer registered below (only when relay.enabled). Constructed
        # unconditionally here -- cheap, in-memory, and harmless when the relay
        # is off, since a server never carries a bedrock_port unless the relay
        # Bedrock gate was on at allocation time (issue #1541) -- so the sink
        # can dispatch OpenBedrockTunnel/CloseBedrockTunnel regardless of
        # construction order relative to the relay.enabled block.
        relay_registration = RelayRegistration()
        bedrock_tunnel_table = BedrockTunnelTable()
        # Exposed on app state so the request-scoped DeleteServer use case can
        # evict a deleted server's tunnel credential (issue #1544).
        app.state.bedrock_tunnel_table = bedrock_tunnel_table
        # Bedrock tunnel syncer (issue #1602): shared by the sink (status-change
        # path) and the lifecycle use cases (INVALID_STATE convergence path).
        # Built unconditionally; the Port's sync_observed returns early when
        # bedrock_port is None, so it is harmless when the relay is off.
        bedrock_tunnel_syncer = BedrockTunnelSyncer(
            create_session_factory(engine),
            control_plane=app.state.control_plane,
            relay_registration=relay_registration,
            bedrock_tunnel_table=bedrock_tunnel_table,
            bedrock_tunnel_port=settings.relay.bedrock_tunnel_port,
        )
        app.state.bedrock_tunnel_sync = bedrock_tunnel_syncer
        # Process-wide in-process real-time event bus (FR-MON-1..4): the gRPC
        # servicer publishes log/metrics events onto it, every committed
        # observed-state write publishes its status event onto it (the state
        # sink for a Worker's report or disconnect, the lifecycle units of work
        # for the API's own writes; issue #3212), and the WebSocket endpoint
        # subscribes per server. Best-effort and decoupled from REST — if it is
        # empty, clients simply miss live events (graceful degradation).
        real_time_events = InProcessRealTimeEvents()
        app.state.real_time_events = real_time_events
        # The control-plane event path writes back observed server state through
        # this sink (its own session per call; the servicer has no request UoW).
        state_sink = ServersServerStateSink(
            create_session_factory(engine),
            clock=ServersSystemClock(),
            real_time_events=real_time_events,
            control_plane=app.state.control_plane,
            relay_registration=relay_registration,
            bedrock_tunnel_table=bedrock_tunnel_table,
            bedrock_tunnel_port=settings.relay.bedrock_tunnel_port,
            # Stops a Worker's live instance of a stopped server it does not
            # own (issue #3740), on the stop command's own budget.
            stop_control_plane=FleetControlPlaneAdapter(
                registry=registry,
                control_plane=app.state.control_plane,
                stop_timeout_seconds=settings.control.stop_timeout_seconds,
            ),
            # A running report that adopts a live instance records it, with no
            # actor (issue #4728).
            audit=LoggingAuditRecorder(
                SqlAlchemyAuditWriter(
                    create_session_factory(engine), clock=AuditSystemClock()
                )
            ),
            # A server with no memory limit of its own (#4772), or one above the
            # operator's max (#5042), counts at that max in the tally a
            # reconnecting Worker is rebuilt from.
            max_memory_limit_mb=settings.memory_limit.max_mb,
        )
        # A final-snapshot result that arrives after its dispatch timed out — a
        # failure, canonically a TRANSFER_FAILED once the worker's transfer bound
        # aborts the upload (#874/#890) but potentially any failure, or a late
        # SUCCESS — releases the held assignment immediately instead of waiting out
        # the reconciler grace (issue #891). The sink runs the same guarded
        # clear the final-snapshot path uses; its control-plane dependency is only
        # the StopServer constructor's (the clear dispatches no command). A late
        # failure releases nothing while the data plane still commits an upload
        # of the server from that Worker (issue #4004), which the sink reads in the
        # count the data plane keeps. Injected
        # after construction because the state, the GrpcControlPlane adapter, and
        # this sink form a construction chain.
        control_plane_state.set_late_snapshot_sink(
            ServersLateSnapshotResultSink(
                create_session_factory(engine),
                control_plane=FleetControlPlaneAdapter(
                    registry=registry,
                    control_plane=app.state.control_plane,
                ),
                clock=ServersSystemClock(),
                store_generation=StorageGenerationReader(
                    storage=storage, uploads=app.state.snapshot_uploads
                ),
                real_time_events=real_time_events,
                stop_convergence=app.state.stop_convergence,
                unrecorded_stops=app.state.unrecorded_stops,
                unannounced_refusals=app.state.unannounced_refusals,
            )
        )
        logging.getLogger(__name__).info(
            "api starting", extra={"config": settings.masked_dump()}
        )
        grpc_server = None
        worker_sessions: WorkerSessionServicer | None = None
        snapshot_task: asyncio.Task[None] | None = None
        schedule_task: asyncio.Task[None] | None = None
        schedule_stopping = asyncio.Event()
        reconciler_task: asyncio.Task[None] | None = None
        jar_gc_task: asyncio.Task[None] | None = None
        plugin_cache_gc_task: asyncio.Task[None] | None = None
        resource_pack_gc_task: asyncio.Task[None] | None = None
        storage_sweep_task: asyncio.Task[None] | None = None
        store_capacity_task: asyncio.Task[None] | None = None
        session_prune_task: asyncio.Task[None] | None = None
        # Periodic login_attempt prune (SECURITY.md Section 3). Ungated on the
        # control plane: unlike the snapshot/schedule loops it drives only the
        # database, so it must run on every API process to keep the append-only
        # table bounded against a failures-only attack — which never triggers the
        # on-success prune in the login use case (FR-AUTH-4).
        prune_attempts_task = asyncio.create_task(
            run_prune_login_attempts_loop(
                PruneLoginAttempts(
                    attempts=SqlAlchemyLoginAttemptStore(
                        create_session_factory(engine)
                    ),
                    brute_force=build_brute_force_config(settings.auth.brute_force),
                    clock=IdentitySystemClock(),
                    registration=build_registration_config(settings.auth.registration),
                ),
                tick_seconds=settings.auth.brute_force.prune_interval_seconds,
            )
        )
        logging.getLogger(__name__).info("login_attempt prune loop started")
        # Expired refresh_token rows (DATABASE.md Section 4, issue #4829).
        # Ungated on the control plane for the same reason as the prune above.
        refresh_token_sweep_task = asyncio.create_task(
            run_sweep_refresh_tokens_loop(
                SweepRefreshTokens(
                    uow=IdentityUnitOfWork(create_session_factory(engine)),
                    clock=IdentitySystemClock(),
                ),
                tick_seconds=_REFRESH_TOKEN_SWEEP_TICK_SECONDS,
            )
        )
        logging.getLogger(__name__).info("refresh_token sweep loop started")
        # Watch the store's capacity (issue #4151): a reading at once and then
        # every minute, for the admin Overview and the scheduled-backup guard,
        # so it starts before the scheduler. Not gated on the control plane: the
        # store fills from uploads and backups too.
        store_capacity: StoreCapacity
        if capacity_probe is None:
            store_capacity = UnmeasuredStoreCapacity()
        else:
            watched_capacity = WatchedStoreCapacity(
                capacity_probe, clock=ServersSystemClock()
            )
            store_capacity = watched_capacity
            store_capacity_task = asyncio.create_task(
                run_store_capacity_loop(watched_capacity)
            )
            logging.getLogger(__name__).info("store capacity watch started")
        app.state.store_capacity = store_capacity
        if settings.control.enabled:
            # Run the control-plane gRPC server as a lifespan task on the same
            # asyncio event loop as FastAPI (grpc.aio): one process, one loop,
            # the registry shared in-memory between the two surfaces.
            assert settings.control.worker_credential is not None
            grpc_server, worker_sessions = make_grpc_server(
                registry=registry,
                clock=FleetSystemClock(),
                worker_credential=settings.control.worker_credential,
                heartbeat_timeout=heartbeat_timeout,
                transfer_deadline=transfer_deadline,
                control_plane=control_plane_state,
                state_sink=state_sink,
                real_time_events=real_time_events,
                database_ping=SqlAlchemyDatabasePing(engine),
                host=settings.server.host,
                port=settings.server.grpc_port,
                cert_file=settings.control.tls.cert_file,
                key_file=settings.control.tls.key_file,
                insecure=settings.control.tls.insecure,
            )
            # Game-ingress relay control surface (RELAY.md Sections 4, 6, 13,
            # issue #956): served on the SAME gRPC listener as WorkerService, only
            # when relay.enabled. The relay dispatches TunnelDial over the existing
            # Worker stream, so it shares the control plane and registry built
            # above; its registration + join-token state are process-local
            # in-memory adapters like the rest of the control plane. The
            # required-when-enabled credential/base_domain are validated at the top
            # of the factory.
            if settings.relay.enabled:
                assert settings.relay.credential is not None
                assert settings.relay.base_domain is not None
                register_relay_service(
                    grpc_server,
                    credential=settings.relay.credential,
                    base_domain=settings.relay.base_domain,
                    registration=relay_registration,
                    token_table=JoinTokenTable(),
                    bedrock_tunnel_table=bedrock_tunnel_table,
                    resolver=ServersServerRouteResolver(create_session_factory(engine)),
                    registry=registry,
                    control_plane=app.state.control_plane,
                    session_sink=ServersSessionSink(create_session_factory(engine)),
                    clock=FleetSystemClock(),
                )
                logging.getLogger(__name__).info(
                    "relay service registered on the gRPC listener",
                    extra={"base_domain": settings.relay.base_domain},
                )
                # Game-session retention prune (RELAY.md Section 8, issue #957):
                # delete game_session rows older than relay.session_retention_days.
                # Runs only when relay.enabled (the relay is what populates the
                # table); a fixed hourly resolution is fine for a days-wide window.
                session_pruner = PruneGameSessions(
                    uow=ServersUnitOfWork(create_session_factory(engine)),
                    clock=ServersSystemClock(),
                    retention=dt.timedelta(days=settings.relay.session_retention_days),
                )
                session_prune_task = asyncio.create_task(
                    run_game_session_prune_loop(
                        session_pruner,
                        tick_seconds=_SESSION_PRUNE_TICK_SECONDS,
                    )
                )
                logging.getLogger(__name__).info("game_session prune loop started")
            await grpc_server.start()
            # No Worker can have registered with this process before now, so the
            # reconciler measures a disconnected Worker's releases from no earlier
            # than this (issue #3916), and an operator stop releases a Worker's
            # server without the final snapshot only once a grace has passed since
            # it, or once the Worker has registered (issue #3966).
            listener_started_at = ServersSystemClock().now()
            app.state.listener_started_at = listener_started_at
            app.state.grpc_server = grpc_server
            app.state.grpc_started = True
            logging.getLogger(__name__).info(
                "control-plane gRPC server started",
                extra={"port": settings.server.grpc_port},
            )
            # Run the periodic snapshot scheduler as a lifespan task (FR-DATA-7),
            # alongside the gRPC server: it dispatches snapshot triggers to the
            # running servers via the same registry + control-plane state. Only
            # started when the control plane is enabled — with no Worker channel
            # there is nothing to snapshot. The tick resolution is the snapshot
            # floor (CONFIGURATION.md Section 5.4).
            scheduler = RunSnapshotCadenceTick(
                uow=ServersUnitOfWork(create_session_factory(engine), real_time_events),
                # Each Worker's servers run beside the other Workers' (issue
                # #4798), so each group gets a fresh UnitOfWork (#871 pattern).
                make_uow=lambda: ServersUnitOfWork(
                    create_session_factory(engine), real_time_events
                ),
                control_plane=FleetControlPlaneAdapter(
                    registry=registry,
                    control_plane=app.state.control_plane,
                    data_plane_base_url=settings.server.effective_data_plane_base_url,
                    worker_credential=settings.control.worker_credential,
                    snapshot_timeout_seconds=settings.control.snapshot_timeout_seconds,
                ),
                clock=ServersSystemClock(),
                default_interval_seconds=settings.snapshot.default_interval_seconds,
                min_interval_seconds=settings.snapshot.min_interval_seconds,
                nothing_held=app.state.nothing_held,
            )
            snapshot_task = asyncio.create_task(
                run_snapshot_loop(
                    scheduler,
                    tick_seconds=settings.snapshot.min_interval_seconds,
                )
            )
            logging.getLogger(__name__).info("snapshot scheduler started")
            # Run the general scheduler runner as a lifespan task (epic #649,
            # issue #1838), alongside the snapshot scheduler. It subsumes the
            # retired FR-BAK-3 backup cadence, now a first-class ``backup``
            # schedule (#1840). Gated on the control plane like the snapshot loop:
            # it dispatches only through the existing lifecycle/command/backup use
            # cases, which need a Worker channel. Each use case gets its own
            # UnitOfWork (fresh session) so concurrent
            # actions never share a session (the reconciler's #871 pattern); the
            # control-plane adapter, clock, JAR, and Storage seams are stateless
            # and reused. Failure notifications go through the servers ServerNotifier
            # Port bound to the same in-process real-time bus the gRPC session
            # publishes onto (issue #1836).
            schedule_control_plane = FleetControlPlaneAdapter(
                registry=registry,
                control_plane=app.state.control_plane,
                data_plane_base_url=settings.server.effective_data_plane_base_url,
                worker_credential=settings.control.worker_credential,
                hydrate_timeout_seconds=settings.control.hydrate_timeout_seconds,
                snapshot_timeout_seconds=settings.control.snapshot_timeout_seconds,
                stop_timeout_seconds=settings.control.stop_timeout_seconds,
                restart_timeout_seconds=settings.control.restart_timeout_seconds,
            )

            def _make_schedule_execute() -> ExecuteScheduleAction:
                return ExecuteScheduleAction(
                    uow=ServersUnitOfWork(create_session_factory(engine)),
                    send_command=SendServerCommand(
                        uow=ServersUnitOfWork(create_session_factory(engine)),
                        control_plane=schedule_control_plane,
                    ),
                    start_server=StartServer(
                        uow=ServersUnitOfWork(
                            create_session_factory(engine), real_time_events
                        ),
                        control_plane=schedule_control_plane,
                        clock=ServersSystemClock(),
                        jar_provisioner=CatalogJarProvisioner(
                            ensure_jar=EnsureJar(
                                catalog=version_catalog,
                                fetcher=HttpxJarFetcher(),
                                pool=StorageJarPool(jars=storage),
                            )
                        ),
                        store_generation=StorageGenerationReader(
                            storage=storage,
                            uploads=app.state.snapshot_uploads,
                        ),
                        file_store=StorageFileStoreAdapter(storage=storage),
                        lifecycle_lock=PgLifecycleLock(engine=engine),
                        bedrock_tunnel_sync=bedrock_tunnel_syncer,
                        stop_intents=app.state.stop_intents,
                        start_intent_lock=app.state.start_intent_lock,
                        nothing_held=app.state.nothing_held,
                        # A scheduled start that adopts a live instance records
                        # it, with no actor (issue #4004).
                        audit=LoggingAuditRecorder(
                            SqlAlchemyAuditWriter(
                                create_session_factory(engine),
                                clock=AuditSystemClock(),
                            )
                        ),
                        max_memory_limit_mb=settings.memory_limit.max_mb,
                    ),
                    stop_server=StopServer(
                        uow=ServersUnitOfWork(
                            create_session_factory(engine), real_time_events
                        ),
                        control_plane=schedule_control_plane,
                        clock=ServersSystemClock(),
                        store_generation=StorageGenerationReader(
                            storage=storage,
                            uploads=app.state.snapshot_uploads,
                        ),
                        bedrock_tunnel_sync=bedrock_tunnel_syncer,
                        stop_refusals=app.state.stop_dispatch_refusals,
                        unrecorded_stops=app.state.unrecorded_stops,
                        unannounced_refusals=app.state.unannounced_refusals,
                        final_snapshot_session_ends=(
                            app.state.final_snapshot_session_ends
                        ),
                        stop_convergence=app.state.stop_convergence,
                        stop_intents=app.state.stop_intents,
                        nothing_held=app.state.nothing_held,
                    ),
                    restart_server=RestartServer(
                        uow=ServersUnitOfWork(
                            create_session_factory(engine), real_time_events
                        ),
                        control_plane=schedule_control_plane,
                        clock=ServersSystemClock(),
                    ),
                    create_backup=CreateBackup(
                        uow=ServersUnitOfWork(create_session_factory(engine)),
                        backup_store=StorageBackupStoreAdapter(storage=storage),
                        snapshot_server=SnapshotServer(
                            uow=ServersUnitOfWork(
                                create_session_factory(engine), real_time_events
                            ),
                            control_plane=schedule_control_plane,
                        ),
                        clock=ServersSystemClock(),
                        # Skips the backup while the store is low (issue #4151).
                        store_capacity=store_capacity,
                        # Take the per-server lifecycle lock like the HTTP backup
                        # path (dependencies.get_create_backup): it serializes the
                        # archive against a concurrent restore republishing
                        # ``current`` mid-tar (the #827 tear).
                        lifecycle_lock=PgLifecycleLock(engine=engine),
                    ),
                )

            schedule_runner = RunScheduleTick(
                uow=ServersUnitOfWork(create_session_factory(engine)),
                # Player warnings broadcast a fixed ``say <message>`` before a
                # stop/restart occurrence — its own SendServerCommand (fresh UoW),
                # kept out of the trigger-agnostic ExecuteScheduleAction (#653).
                send_command=SendServerCommand(
                    uow=ServersUnitOfWork(create_session_factory(engine)),
                    control_plane=schedule_control_plane,
                ),
                # The warning pass runs beside the tick (issue #4531), so it
                # reads the schedules through a unit of work of its own.
                warning_uow=ServersUnitOfWork(create_session_factory(engine)),
                make_execute=_make_schedule_execute,
                calculator=CronsimNextRunCalculator(),
                audit=LoggingAuditRecorder(
                    SqlAlchemyAuditWriter(
                        create_session_factory(engine), clock=AuditSystemClock()
                    )
                ),
                notifier=RealTimeEventsNotifier(real_time_events),
                clock=ServersSystemClock(),
                # A backup on a server a stop still holds waits at most the
                # reconciler's grace, which outlasts the stop's own final
                # snapshot (issue #4047), then is recorded as skipped.
                deferral_bound=dt.timedelta(seconds=settings.reconciler.grace_seconds),
                # A due warning stays sendable for at least one full tick, so a
                # coarse loop cannot let a whole send window fall between wakes.
                warning_grace=effective_warning_grace(settings.schedule.tick_seconds),
                # Retention prune after each successful backup run (issue
                # #1841): deletes the scheduled backups the server's
                # ``backup_retention`` policy no longer keeps, under the same
                # per-server lifecycle lock the backup/restore/delete paths
                # hold. Failures are isolated inside the runner — a prune error
                # never fails the successful backup run.
                prune_backups=PruneScheduledBackups(
                    uow=ServersUnitOfWork(create_session_factory(engine)),
                    backup_store=StorageBackupStoreAdapter(storage=storage),
                    audit=LoggingAuditRecorder(
                        SqlAlchemyAuditWriter(
                            create_session_factory(engine), clock=AuditSystemClock()
                        )
                    ),
                    clock=ServersSystemClock(),
                    lifecycle_lock=PgLifecycleLock(engine=engine),
                ),
            )
            schedule_task = asyncio.create_task(
                run_schedule_loop(
                    schedule_runner,
                    tick_seconds=settings.schedule.tick_seconds,
                    stopping=schedule_stopping,
                )
            )
            logging.getLogger(__name__).info("schedule runner started")
            # Run the periodic divergence reconciler as a lifespan task (issue
            # #101), alongside the snapshot/backup schedulers. Gated on the control
            # plane like them: it re-dispatches durable-but-unsent lifecycle intent
            # (a start/stop committed before a crash, or a compensation-failure
            # orphan), which needs a Worker channel to act on. It reuses the same
            # StartServer/StopServer use cases and control-plane adapter as the HTTP
            # path so the re-dispatch is identical to a normal lifecycle command.
            reconciler_control_plane = FleetControlPlaneAdapter(
                registry=registry,
                control_plane=app.state.control_plane,
                data_plane_base_url=settings.server.effective_data_plane_base_url,
                worker_credential=settings.control.worker_credential,
                hydrate_timeout_seconds=settings.control.hydrate_timeout_seconds,
                snapshot_timeout_seconds=settings.control.snapshot_timeout_seconds,
                stop_timeout_seconds=settings.control.stop_timeout_seconds,
                restart_timeout_seconds=settings.control.restart_timeout_seconds,
            )
            # Build a fresh StartServer/StopServer (each with its own UnitOfWork)
            # per reconcile action so concurrent actions never share a session
            # (#871). The control plane, clock, and JAR seams are stateless and
            # reused across the per-action use cases.
            reconciler = RunReconcilerTick(
                uow=ServersUnitOfWork(create_session_factory(engine), real_time_events),
                make_start_server=lambda: StartServer(
                    uow=ServersUnitOfWork(
                        create_session_factory(engine), real_time_events
                    ),
                    control_plane=reconciler_control_plane,
                    clock=ServersSystemClock(),
                    jar_provisioner=CatalogJarProvisioner(
                        ensure_jar=EnsureJar(
                            catalog=version_catalog,
                            fetcher=HttpxJarFetcher(),
                            pool=StorageJarPool(jars=storage),
                        )
                    ),
                    store_generation=StorageGenerationReader(
                        storage=storage,
                        uploads=app.state.snapshot_uploads,
                    ),
                    file_store=StorageFileStoreAdapter(storage=storage),
                    # Carry the real per-server lock as insurance for future locked
                    # reconciler paths (issue #876): a tick that eventually acquires
                    # the lock will contend correctly against HTTP-path holders.
                    lifecycle_lock=PgLifecycleLock(engine=engine),
                    bedrock_tunnel_sync=bedrock_tunnel_syncer,
                    stop_intents=app.state.stop_intents,
                    start_intent_lock=app.state.start_intent_lock,
                    nothing_held=app.state.nothing_held,
                    # A placement that adopts a live instance records it, with
                    # no actor (issue #4004).
                    audit=LoggingAuditRecorder(
                        SqlAlchemyAuditWriter(
                            create_session_factory(engine), clock=AuditSystemClock()
                        )
                    ),
                    max_memory_limit_mb=settings.memory_limit.max_mb,
                ),
                make_stop_server=lambda: StopServer(
                    uow=ServersUnitOfWork(
                        create_session_factory(engine), real_time_events
                    ),
                    control_plane=reconciler_control_plane,
                    clock=ServersSystemClock(),
                    store_generation=StorageGenerationReader(
                        storage=storage,
                        uploads=app.state.snapshot_uploads,
                    ),
                    bedrock_tunnel_sync=bedrock_tunnel_syncer,
                    stop_refusals=app.state.stop_dispatch_refusals,
                    unrecorded_stops=app.state.unrecorded_stops,
                    unannounced_refusals=app.state.unannounced_refusals,
                    final_snapshot_session_ends=app.state.final_snapshot_session_ends,
                    stop_convergence=app.state.stop_convergence,
                    stop_intents=app.state.stop_intents,
                    nothing_held=app.state.nothing_held,
                ),
                control_plane=reconciler_control_plane,
                store_generation=StorageGenerationReader(
                    storage=storage,
                    uploads=app.state.snapshot_uploads,
                ),
                clock=ServersSystemClock(),
                stop_refusals=app.state.stop_dispatch_refusals,
                unrecorded_stops=app.state.unrecorded_stops,
                grace_seconds=settings.reconciler.grace_seconds,
                held_start_grace_seconds=settings.reconciler.held_start_grace_seconds,
                refused_stop_grace_seconds=(
                    settings.reconciler.refused_stop_grace_seconds
                ),
                restart_timeout_seconds=settings.control.restart_timeout_seconds,
                heartbeat_timeout_seconds=settings.control.heartbeat_timeout_seconds,
                backoff_base_seconds=settings.reconciler.backoff_base_seconds,
                backoff_max_seconds=settings.reconciler.backoff_max_seconds,
                listener_started_at=listener_started_at,
            )
            # Invalidate the stale observed-state cache before the reconciler's
            # first tick (issue #224), run from inside the loop as its first
            # action (issue #230). A full-stack restart kills the API before it
            # can observe a worker's heartbeat lapse, so an assigned, in-flight
            # row can persist as observed=running with no live instance — which
            # the reconciler reads as converged. Marking such rows
            # observed=unknown (assignment kept) lets the reconciler converge
            # truthfully once workers re-report. The loop gates ticking on this
            # reset succeeding and retries it on failure, so a DB that is briefly
            # unreachable at startup does not crash the boot (it did when this
            # ran inline in the lifespan body).
            reconciler_reset = ResetUnverifiableObservedStates(
                uow=ServersUnitOfWork(create_session_factory(engine), real_time_events),
                clock=ServersSystemClock(),
            )
            # Surface legacy NULL-game_port rows on startup (issue #310): such
            # rows predate port tracking (#243) and are invisible to port
            # auto-assignment, so a new server can collide on the host port a
            # legacy server already binds. The WARN lists them so an operator can
            # backfill them (DEPLOYMENT.md Section 7). Run from inside the loop's
            # startup-once section (after the reset) — read-only and failure-
            # tolerant, so it never gates ticking nor crashes the boot.
            reconciler_warn_missing_ports = WarnLegacyMissingPorts(
                uow=ServersUnitOfWork(create_session_factory(engine)),
            )
            reconciler_task = asyncio.create_task(
                run_reconciler_loop(
                    reconciler,
                    reset=reconciler_reset,
                    warn_missing_ports=reconciler_warn_missing_ports,
                    tick_seconds=settings.reconciler.interval_seconds,
                )
            )
            logging.getLogger(__name__).info("divergence reconciler started")
            # Run the periodic reference-counted JAR-pool GC as a lifespan task
            # (D4, issue #293), alongside the other schedulers. Gated on the
            # control plane like them: it reclaims pooled JARs no live server row
            # references, and a deployment with no control plane runs no servers,
            # so the pool has nothing to reclaim. It reuses the same pool seam over
            # Storage's JarStore (list + delete) and the live-reference scan over
            # the servers repository as the manual HTTP trigger.
            jar_gc = RunJarPoolGc(
                pool=StorageJarPool(jars=storage),
                references=ServerJarReferences(
                    uow=ServersUnitOfWork(create_session_factory(engine))
                ),
                clock=VersionsSystemClock(),
                ownership=store_ownership,
                resume_point=app.state.jar_gc_resume_point,
            )
            jar_gc_task = asyncio.create_task(
                run_jar_gc_loop(
                    jar_gc,
                    tick_seconds=settings.jar_gc.interval_seconds,
                )
            )
            logging.getLogger(__name__).info("jar-pool GC started")
        # Run the periodic plugin-cache GC as a lifespan task (issue #1332,
        # #1403). Gated on the plugin cache store being available (object
        # backend only), NOT on control.enabled — plugin installs work
        # regardless of the control plane, so the GC must too. Reclaims
        # cached plugin/mod blobs not referenced by any server_plugin row.
        if plugin_cache_store is not None:
            plugin_cache_gc = RunPluginCacheGc(
                cache=plugin_cache_store,
                references=PluginCacheReferences(
                    uow=ServersUnitOfWork(create_session_factory(engine))
                ),
                clock=ServersSystemClock(),
                ownership=store_ownership,
                resume_point=ResumePoint(),
            )
            plugin_cache_gc_task = asyncio.create_task(
                run_plugin_cache_gc_loop(
                    plugin_cache_gc,
                    tick_seconds=settings.plugin_cache_gc.interval_seconds,
                )
            )
            logging.getLogger(__name__).info("plugin-cache GC started")
        # Run the periodic resource-pack GC as a lifespan task (issue #3277).
        # Gated on the resource pack store (object backend only), NOT on
        # control.enabled -- uploads and deletes work without the control plane,
        # and so do the orphan blobs they leave. Reclaims stored packs no
        # resource_packs row names, on the storage sweep's cadence.
        if resource_pack_store is not None:
            resource_pack_gc = RunResourcePackGc(
                uow=ServersUnitOfWork(create_session_factory(engine)),
                store=resource_pack_store,
                clock=ServersSystemClock(),
                ownership=store_ownership,
                resume_point=ResumePoint(),
            )
            resource_pack_gc_task = asyncio.create_task(
                run_resource_pack_gc_loop(
                    resource_pack_gc,
                    tick_seconds=settings.storage_sweep.interval_seconds,
                )
            )
            logging.getLogger(__name__).info("resource-pack GC started")
        # Run the crash-recovery storage sweep on an interval (issue #2252), not
        # just the one-shot startup sweep above. Started unconditionally for both
        # backends — like the startup sweep, and NOT gated on control.enabled —
        # so orphan staging/snapshot prefixes and orphan in-progress multipart
        # parts are reclaimed without a restart. Dispatched sync/async by the
        # loop exactly as the startup hook does. Each pass then runs the row-less
        # backup archive reclaim built above (issue #4106).
        storage_sweep_task = asyncio.create_task(
            run_storage_sweep_loop(
                storage.sweep,
                reclaim_rowless_archives=reclaim_rowless_archives,
                tick_seconds=settings.storage_sweep.interval_seconds,
            )
        )
        logging.getLogger(__name__).info("storage sweep loop started")
        # The Prometheus exposition is served on its OWN listener, never on the
        # public HTTP port (issue #2565): ``cloudflared`` forwards the whole
        # public hostname to ``api:8000``, so a route there is a route on the
        # internet. Off by default, like the relay's metrics endpoint (RELAY.md
        # Section 13). Started last, so everything it observes already exists.
        metrics_listener = None
        if settings.metrics.enabled:
            observability_app = create_observability_app()
            observability_app.state.engine = engine
            observability_app.state.worker_registry = registry
            metrics_listener = start_observability_listener(
                observability_app,
                host=settings.metrics.host,
                port=settings.metrics.port,
            )
        app.state.metrics_listener = metrics_listener
        # A uvicorn ``Config`` built since create_app with its default
        # ``log_config`` has taken uvicorn's loggers off the app handler again
        # (route_uvicorn_logging); serve with them routed back (issue #3939).
        route_uvicorn_logging()
        try:
            yield
        finally:
            # Drained first (issue #4109): the schedule loop takes no further
            # tick, and the tick in flight, a scheduled backup for one, gets the
            # drain to finish while the engine, the storage and the Worker
            # sessions it uses are still up. One still running after the drain
            # is cancelled; the default drain, 0, cancels it at once.
            if schedule_task is not None:
                await drain_schedule_loop(
                    schedule_task,
                    schedule_stopping,
                    drain_seconds=settings.schedule.shutdown_drain_seconds,
                )
            # Stopped next: scrapes must stop before the engine and registry
            # they read are torn down below.
            if metrics_listener is not None:
                await metrics_listener.stop()
            prune_attempts_task.cancel()
            with suppress(asyncio.CancelledError):
                await prune_attempts_task
            refresh_token_sweep_task.cancel()
            with suppress(asyncio.CancelledError):
                await refresh_token_sweep_task
            if session_prune_task is not None:
                session_prune_task.cancel()
                with suppress(asyncio.CancelledError):
                    await session_prune_task
            if storage_sweep_task is not None:
                storage_sweep_task.cancel()
                with suppress(asyncio.CancelledError):
                    await storage_sweep_task
            if store_capacity_task is not None:
                store_capacity_task.cancel()
                with suppress(asyncio.CancelledError):
                    await store_capacity_task
            if plugin_cache_gc_task is not None:
                plugin_cache_gc_task.cancel()
                with suppress(asyncio.CancelledError):
                    await plugin_cache_gc_task
            if resource_pack_gc_task is not None:
                resource_pack_gc_task.cancel()
                with suppress(asyncio.CancelledError):
                    await resource_pack_gc_task
            if jar_gc_task is not None:
                jar_gc_task.cancel()
                with suppress(asyncio.CancelledError):
                    await jar_gc_task
            if reconciler_task is not None:
                reconciler_task.cancel()
                with suppress(asyncio.CancelledError):
                    await reconciler_task
            if snapshot_task is not None:
                snapshot_task.cancel()
                with suppress(asyncio.CancelledError):
                    await snapshot_task
            # A policy write's prune still running is cancelled, not drained:
            # the next run deletes what it left (issue #4168).
            await retention_prunes.aclose()
            if grpc_server is not None:
                await grpc_server.stop(grace=None)
                # Drop the stopped server (issue #3775): grpc.aio keeps its
                # process-wide poller thread alive while any server object is.
                app.state.grpc_server = None
            # A Session teardown can outlive its cancelled RPC, so the stop above
            # does not wait for it; it writes through the engine disposed below.
            if worker_sessions is not None:
                await worker_sessions.drain_teardowns()
            await version_fetcher.aclose()
            await assignment_fence_engine.dispose()
            await engine.dispose()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # One API process per database and store (STORAGE.md Section 4.3, issue
        # #3903). The lock is taken before ``serve`` touches the store (the
        # object-store probe, the claim, the startup sweep) and released only
        # after all of it is torn down, a failed startup included, so another
        # API process never overlaps this one's claim, sweeps or drain. The
        # watcher is stopped first, so a check cannot stop this process mid-drain.
        api_process_lock = await take_api_process_lock(settings.database)
        lock_watch_task = asyncio.create_task(api_process_lock.watch())
        try:
            async with serve(app):
                try:
                    yield
                finally:
                    lock_watch_task.cancel()
        finally:
            lock_watch_task.cancel()
            with suppress(asyncio.CancelledError):
                await lock_watch_task
            await api_process_lock.release()

    # The entire HTTP API is namespaced under ``/api`` (issue #498) so it can
    # never collide with an SPA client-side route: the SPA is served from this
    # same origin (WEBUI_SPEC 7.7), and three of its deep-links shared paths
    # with API GET routes, returning JSON on a hard reload. With every route
    # (REST, WebSocket, and the OpenAPI schema + docs) under ``/api``, the rule
    # becomes absolute — any non-``/api`` path falls through to the SPA. The
    # health and readiness probes move under ``/api`` too so there is no
    # carve-out in the fallback (DEPLOYMENT.md, SECURITY.md). The Prometheus
    # exposition is not served here at all: it has its own listener (issue
    # #2565, ``observability.py``). The schema and docs pages are mounted only
    # when ``docs.enabled`` (issue #2568, off by default): every route on this
    # port is on the internet under the tunnel topology (SECURITY.md Section 5).
    app = FastAPI(
        title="mc-server-dashboard API",
        lifespan=lifespan,
        # HTTP request metrics come from FastAPI's own OpenTelemetry telemetry
        # (issue #3563), labelled by the full route template, ``/api`` prefix
        # included; tracing, logs and OTLP auto-configuration are off.
        telemetry=HTTP_TELEMETRY,
        openapi_url="/api/openapi.json" if settings.docs.enabled else None,
        # Docs routes are self-hosted (issue #1990): the default CDN-backed
        # routes are disabled; mount_docs() below adds same-origin equivalents.
        docs_url=None,
        redoc_url=None,
    )
    if settings.docs.enabled:
        mount_docs(app)
    # Render every error response as RFC 9457 problem+json (issue #371): one body
    # shape for application errors, framework HTTPExceptions, and 422 validation.
    install_problem_handlers(app)
    # The OpenAPI document declares that one shape (issue #2883).
    install_problem_openapi(app)
    app.add_exception_handler(LifecycleLockLostError, _lifecycle_lock_lost)
    app.add_exception_handler(ServerPartlyDeletedError, _deletion_incomplete)
    # Bound how much request body a route reads (issue #3363), and how much a
    # request without a valid credential can make it read (issue #3561).
    # Registered before everything below so it sits inside all of it, next to
    # routing: it refuses by raising into the route's own body read, where the
    # problem handlers above render the 413 as an ordinary response that leaves
    # through every middleware.
    app.add_middleware(RequestBodyLimitMiddleware, credentialled=has_body_credential)
    # Middleware is applied outermost-last: the catch-all exception middleware is
    # registered FIRST of the ``http`` middlewares, so it is the innermost of them.
    # An unhandled exception caught here returns a problem+json 500 that flows
    # outward through correlation-ID and security-headers middleware —
    # unlike the belt-and-braces add_exception_handler(Exception, ...) path, which
    # Starlette attaches to ServerErrorMiddleware outside all user middleware
    # (issue #1951).
    app.middleware("http")(unhandled_exception_middleware)
    # Stamp the download cookie a redeemed grant minted (issue #2373). Registered
    # right outside the catch-all so it sees the download route's own response:
    # the three download routes RETURN their StreamingResponse, which is the one
    # case FastAPI does not merge a dependency sub-response's headers into, so the
    # gate cannot set the cookie itself.
    app.middleware("http")(download_cookie_middleware)
    # Defence-in-depth security headers (issue #635): CSP, X-Frame-Options,
    # nosniff, Referrer-Policy, Permissions-Policy and HSTS.
    app.middleware("http")(security_headers_middleware)
    # Strip the spurious Content-Type/Content-Length the default JSONResponse
    # stamps onto a 204 No Content (issue #633). Registered last of the ``http``
    # middlewares so it is their outermost wrapper and sees the final response of
    # every route.
    app.middleware("http")(strip_no_content_body_headers_middleware)
    # End a download whose body failed after its headers as an incomplete
    # transfer (issue #3321). Each ``http`` middleware above ends a body it relays
    # with the final message even when the app under it raised, so this one is
    # registered after all of them, to wrap them all.
    app.add_middleware(AbortFailedBodyMiddleware)
    # Take the scheme from a trusted proxy's X-Forwarded-Proto (issue #4909).
    # Outside every layer above, so each of them and the router's redirects see
    # the scheme the client used.
    app.add_middleware(ForwardedSchemeMiddleware, proxy=settings.auth.proxy)
    # Bind the request's correlation ID (NFR-OBS-1). Registered last, so it wraps
    # every layer above: the catch-all's 500 carries the ID, and the ID is still
    # bound when uvicorn writes the access line (issue #4766).
    app.add_middleware(CorrelationIdMiddleware)
    # One ``/api`` prefix carried by a parent router that includes every other
    # router, so the prefix lives in one place and the generated openapi.json
    # paths are honest (issue #498). Sub-router order is preserved (e.g. the
    # exact ``/users/me`` paths still register before templated
    # ``/users/{user_id}``).
    api_router = APIRouter(prefix="/api")
    # Every route of a router included with this requires a credential, and
    # answers 401 without a valid one (issue #2883).
    unauthorized: dict[int | str, dict[str, Any]] = {
        status.HTTP_401_UNAUTHORIZED: problem_openapi_response("No valid credential")
    }
    api_router.include_router(health.router)
    api_router.include_router(readiness.router)
    api_router.include_router(meta.router, responses=unauthorized)
    api_router.include_router(users.registration_router)
    api_router.include_router(users.router, responses=unauthorized)
    api_router.include_router(admin_users.router, responses=unauthorized)
    api_router.include_router(auth.router)
    api_router.include_router(communities.router, responses=unauthorized)
    api_router.include_router(admin_communities.router, responses=unauthorized)
    api_router.include_router(me.router, responses=unauthorized)
    api_router.include_router(members.router, responses=unauthorized)
    api_router.include_router(roles.router, responses=unauthorized)
    api_router.include_router(grants.router, responses=unauthorized)
    api_router.include_router(servers.router, responses=unauthorized)
    api_router.include_router(server_modpacks.router, responses=unauthorized)
    api_router.include_router(server_ports.router, responses=unauthorized)
    api_router.include_router(server_files.router, responses=unauthorized)
    api_router.include_router(server_backups.router, responses=unauthorized)
    api_router.include_router(server_groups.router, responses=unauthorized)
    api_router.include_router(server_schedules.router, responses=unauthorized)
    api_router.include_router(server_plugins.router, responses=unauthorized)
    api_router.include_router(server_catalog.router, responses=unauthorized)
    api_router.include_router(server_resource_packs.router, responses=unauthorized)
    api_router.include_router(server_resource_packs.public_router)
    api_router.include_router(
        server_resource_packs.assignment_router, responses=unauthorized
    )
    api_router.include_router(workers.router, responses=unauthorized)
    api_router.include_router(server_events.router)
    api_router.include_router(transfers.router, responses=unauthorized)
    api_router.include_router(versions_api.router, responses=unauthorized)
    api_router.include_router(audit.router, responses=unauthorized)
    app.include_router(api_router)
    # Serve the built Web UI from the same origin when a dist dir is configured
    # (WEBUI_SPEC 7.7, issue #490). Mounted last so the ``/api`` router and the
    # WebSocket endpoints above take strict precedence; the SPA fallback covers
    # every other path. Unset (dev + tests) → no mount.
    if settings.webui.dist_dir is not None:
        mount_webui(app, settings.webui.dist_dir)
    return app
