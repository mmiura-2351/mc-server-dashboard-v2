"""Use-case tests for server CRUD against in-memory fakes (TESTING.md Section 4).

Covers create (+ type validation), community-scoped read/list,
cross-community not-found, update editability rules (at-rest
gate, name clash), and delete (at-rest gate).
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, BinaryIO

import asyncpg
import pytest
import sqlalchemy.exc

from mc_server_dashboard_api.archive_member import MAX_SERVER_PROPERTIES_BYTES
from mc_server_dashboard_api.servers.adapters.file_store import StorageFileStoreAdapter
from mc_server_dashboard_api.servers.application import manage_server
from mc_server_dashboard_api.servers.application.lifecycle import StartServer
from mc_server_dashboard_api.servers.application.manage_server import (
    BedrockJoinability,
    CreateServer,
    DeleteServer,
    ListServers,
    ReadServer,
    UpdateServer,
)
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.bedrock_tunnel import (
    BedrockTunnelCredentials,
)
from mc_server_dashboard_api.servers.domain.cpu_allocation import (
    CPU_ALLOCATION_CONFIG_KEY,
)
from mc_server_dashboard_api.servers.domain.deleted_server_reclaim import (
    DeletedServerReclaim,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    FileTooLargeError,
    InvalidCpuAllocationError,
    InvalidMemoryLimitError,
    InvalidServerNameError,
    InvalidSnapshotIntervalError,
    PermissionDeniedError,
    PlatformManagedKeyError,
    PortAlreadyTakenError,
    PortOutOfRangeError,
    PortRangeExhaustedError,
    RetiredConfigKeyError,
    ServerAssignedError,
    ServerCreationIncompleteError,
    ServerDeleteIncompleteError,
    ServerFileNotFoundError,
    ServerNameAlreadyExistsError,
    ServerNotFoundError,
    ServerNotStoppedError,
    ServerPropertiesMissingError,
    UnknownServerTypeError,
    UnsupportedEditionError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.file_store import VersionOrigin
from mc_server_dashboard_api.servers.domain.memory_limit import (
    MEMORY_LIMIT_CONFIG_KEY,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    LoaderType,
    PluginId,
    PluginSource,
    ServerPlugin,
)
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.resource_pack import (
    ResourcePack,
    ResourcePackAssignment,
    ResourcePackId,
)
from mc_server_dashboard_api.servers.domain.server_properties import RCON_PORT
from mc_server_dashboard_api.servers.domain.value_objects import (
    JAR_KEY_CONFIG_FIELD,
    JAR_SOURCE_CONFIG_FIELD,
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
)
from mc_server_dashboard_api.servers.domain.version_validator import (
    UnknownVersionError,
    UnsupportedServerTypeError,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.core.fakes import RecordingSleep, server_error
from tests.servers.fakes import (
    ClearCreationFailsRepository,
    FakeBackupArchiveStore,
    FakeClock,
    FakeControlPlane,
    FakeFileStore,
    FakeJarProvisioner,
    FakeStoreGenerationReader,
    FakeUnitOfWork,
    FakeVersionValidator,
)
from tests.storage.helpers import drain, read_tar

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)
_LATER = dt.datetime(2026, 6, 4, 13, 0, tzinfo=dt.timezone.utc)
_PORTS = PortRange(start=25565, end=25664)


def _server(
    *,
    community_id: CommunityId,
    name: str = "survival",
    desired: DesiredState = DesiredState.STOPPED,
    observed: ObservedState = ObservedState.STOPPED,
    game_port: int | None = None,
) -> Server:
    return Server(
        id=ServerId.new(),
        community_id=community_id,
        name=ServerName(name),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={"motd": "hi"},
        game_port=game_port,
        desired_state=desired,
        observed_state=observed,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


# --- create ----------------------------------------------------------------


async def test_create_defaults_to_stopped_and_commits() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=_PORTS,
    )(
        community_id=community,
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="paper",
        config={"motd": "hi"},
    )
    assert server.desired_state is DesiredState.STOPPED
    assert server.observed_state is ObservedState.STOPPED
    assert server.observed_at is None
    assert server.assigned_worker_id is None
    assert server.server_type is ServerType.PAPER
    # The row's, then the one that ends its creation once the seed is written
    # (issue #4065).
    assert uow.commits == 2
    # Equality, not identity: the repository persists the entity's VALUES, so the
    # stored row is a detached copy (issue #2505) exactly as the adapter's INSERT
    # leaves it.
    assert uow.servers.by_id[server.id] == server


async def test_create_accepts_java_edition() -> None:
    uow = FakeUnitOfWork()
    validator = FakeVersionValidator()
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=validator,
        file_store=FakeFileStore(),
        port_range=_PORTS,
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )
    assert server.mc_edition == "java"
    assert uow.commits == 2


async def test_create_accepts_valid_memory_limit() -> None:
    # A per-server memory limit on config round-trips through create (#705).
    uow = FakeUnitOfWork()
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=_PORTS,
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={MEMORY_LIMIT_CONFIG_KEY: 2048},
    )
    assert server.config[MEMORY_LIMIT_CONFIG_KEY] == 2048
    assert uow.commits == 2


async def test_create_rejects_invalid_memory_limit() -> None:
    # A below-floor memory limit 422s before the row is staged (#705).
    uow = FakeUnitOfWork()
    with pytest.raises(InvalidMemoryLimitError):
        await CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=_PORTS,
        )(
            community_id=CommunityId(uuid.uuid4()),
            name="survival",
            mc_edition="java",
            mc_version="1.21.1",
            server_type="vanilla",
            config={MEMORY_LIMIT_CONFIG_KEY: 1},
        )
    assert uow.commits == 0


async def test_create_rejects_retired_backup_interval_key() -> None:
    # The FR-BAK-3 backup cadence is retired into the general scheduler (#1840):
    # a create still carrying ``backup_interval_hours`` 422s before the row is
    # staged rather than persisting the dead key as a server.properties override.
    uow = FakeUnitOfWork()
    with pytest.raises(RetiredConfigKeyError):
        await CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=_PORTS,
        )(
            community_id=CommunityId(uuid.uuid4()),
            name="survival",
            mc_edition="java",
            mc_version="1.21.1",
            server_type="vanilla",
            config={"backup_interval_hours": 6},
        )
    assert uow.commits == 0


async def test_create_without_memory_limit_writes_no_key() -> None:
    # Default-unset: no memory_limit_mb key is written, behavior unchanged (#705).
    uow = FakeUnitOfWork()
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=_PORTS,
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={"motd": "hi"},
    )
    assert MEMORY_LIMIT_CONFIG_KEY not in server.config


async def test_create_applies_default_memory_limit() -> None:
    # When DEFAULT_MEMORY_LIMIT_MB is set and the create config has no memory_limit_mb,
    # the default is injected into the config blob (issue #1069).
    uow = FakeUnitOfWork()
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=_PORTS,
        default_memory_limit_mb=2048,
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={"motd": "hi"},
    )
    assert server.config[MEMORY_LIMIT_CONFIG_KEY] == 2048


async def test_create_explicit_memory_limit_overrides_default() -> None:
    # An explicit memory_limit_mb in config takes precedence over the default (#1069).
    uow = FakeUnitOfWork()
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=_PORTS,
        default_memory_limit_mb=2048,
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={MEMORY_LIMIT_CONFIG_KEY: 4096},
    )
    assert server.config[MEMORY_LIMIT_CONFIG_KEY] == 4096


async def test_create_rejects_memory_limit_above_custom_max() -> None:
    # When MAX_MEMORY_LIMIT_MB is configured, a value above it is rejected (#1069).
    uow = FakeUnitOfWork()
    with pytest.raises(InvalidMemoryLimitError):
        await CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=_PORTS,
            max_memory_limit_mb=4096,
        )(
            community_id=CommunityId(uuid.uuid4()),
            name="survival",
            mc_edition="java",
            mc_version="1.21.1",
            server_type="vanilla",
            config={MEMORY_LIMIT_CONFIG_KEY: 4097},
        )
    assert uow.commits == 0


async def test_create_accepts_memory_limit_at_custom_max() -> None:
    # A value equal to the custom max is accepted (#1069).
    uow = FakeUnitOfWork()
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=_PORTS,
        max_memory_limit_mb=4096,
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={MEMORY_LIMIT_CONFIG_KEY: 4096},
    )
    assert server.config[MEMORY_LIMIT_CONFIG_KEY] == 4096


async def test_create_accepts_valid_cpu_allocation() -> None:
    uow = FakeUnitOfWork()
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=_PORTS,
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={CPU_ALLOCATION_CONFIG_KEY: 2000},
    )
    assert server.config[CPU_ALLOCATION_CONFIG_KEY] == 2000
    assert uow.commits == 2


async def test_create_rejects_invalid_cpu_allocation() -> None:
    # A below-floor CPU allocation 422s before the row is staged (#722).
    uow = FakeUnitOfWork()
    with pytest.raises(InvalidCpuAllocationError):
        await CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=_PORTS,
        )(
            community_id=CommunityId(uuid.uuid4()),
            name="survival",
            mc_edition="java",
            mc_version="1.21.1",
            server_type="vanilla",
            config={CPU_ALLOCATION_CONFIG_KEY: 1},
        )
    assert uow.commits == 0


async def test_create_rejects_snapshot_interval_override_above_maximum() -> None:
    # Issue #4940: create validates the override as update does, so a server is
    # never created with an interval the scheduler's due-time math overflows on.
    uow = FakeUnitOfWork()
    with pytest.raises(InvalidSnapshotIntervalError):
        await CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=_PORTS,
        )(
            community_id=CommunityId(uuid.uuid4()),
            name="survival",
            mc_edition="java",
            mc_version="1.21.1",
            server_type="vanilla",
            config={"snapshot_interval_seconds": 31_536_001},
        )
    assert uow.commits == 0


async def test_create_without_cpu_allocation_writes_no_key() -> None:
    # Default-unset: no cpu_millis key is written, behavior unchanged (#722).
    uow = FakeUnitOfWork()
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=_PORTS,
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={"motd": "hi"},
    )
    assert CPU_ALLOCATION_CONFIG_KEY not in server.config


async def test_create_rejects_non_java_edition() -> None:
    uow = FakeUnitOfWork()
    validator = FakeVersionValidator()
    with pytest.raises(UnsupportedEditionError):
        await CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=validator,
            file_store=FakeFileStore(),
            port_range=_PORTS,
        )(
            community_id=CommunityId(uuid.uuid4()),
            name="s",
            mc_edition="bedrock",
            mc_version="1.21.1",
            server_type="vanilla",
            config={},
        )
    # Rejected before staging or even consulting the catalog (Java-only at M1).
    assert uow.commits == 0
    assert validator.calls == []


async def test_create_refuses_the_name_before_any_other_check() -> None:
    # As an update does (issue #3988): the name is refused before the edition,
    # the type, the config or the catalog are consulted.
    uow = FakeUnitOfWork()
    validator = FakeVersionValidator()
    with pytest.raises(InvalidServerNameError):
        await CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=validator,
            file_store=FakeFileStore(),
            port_range=_PORTS,
        )(
            community_id=CommunityId(uuid.uuid4()),
            name="a\x00b",
            mc_edition="bedrock",
            mc_version="1.21.1",
            server_type="vanilla",
            config={},
        )
    assert uow.commits == 0
    assert validator.calls == []


async def test_create_rejects_unknown_server_type() -> None:
    uow = FakeUnitOfWork()
    with pytest.raises(UnknownServerTypeError):
        await CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=_PORTS,
        )(
            community_id=CommunityId(uuid.uuid4()),
            name="s",
            mc_edition="java",
            mc_version="1.21.1",
            server_type="bedrock-not-supported",
            config={},
        )
    assert uow.commits == 0


async def test_create_rejects_unsupported_type_forge() -> None:
    uow = FakeUnitOfWork()
    with pytest.raises(UnsupportedServerTypeError):
        await CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(unsupported={"forge"}),
            file_store=FakeFileStore(),
            port_range=_PORTS,
        )(
            community_id=CommunityId(uuid.uuid4()),
            name="s",
            mc_edition="java",
            mc_version="1.21.1",
            server_type="forge",
            config={},
        )
    assert uow.commits == 0


async def test_create_rejects_unknown_version() -> None:
    uow = FakeUnitOfWork()
    with pytest.raises(UnknownVersionError):
        await CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(offered={"vanilla": {"1.21.1"}}),
            file_store=FakeFileStore(),
            port_range=_PORTS,
        )(
            community_id=CommunityId(uuid.uuid4()),
            name="s",
            mc_edition="java",
            mc_version="9.9.9",
            server_type="vanilla",
            config={},
        )
    assert uow.commits == 0


# The server.properties content create seeds with port + the RCON keys (#243,
# #335) + sync-chunk-writes=false (#3443). The password is the injected fixed
# token, so the expectation is exact.
_SEEDED_PROPERTIES = (
    b"server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password=tok\n"
    b"sync-chunk-writes=false\n"
)


async def test_create_with_accept_eula_seeds_eula_and_properties() -> None:
    # accept_eula=True composes eula.txt with the always-seeded server.properties
    # (port assignment #243 + RCON enablement #335): both land in the initial
    # working set, in order.
    uow = FakeUnitOfWork()
    file_store = FakeFileStore()
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=_PORTS,
        token_generator=lambda: "tok",
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
        accept_eula=True,
    )
    assert file_store.writes == [
        ("server.properties", _SEEDED_PROPERTIES),
        ("eula.txt", b"eula=true\n"),
    ]
    assert file_store.files["eula.txt"] == b"eula=true\n"
    assert file_store.files["server.properties"] == _SEEDED_PROPERTIES
    assert uow.commits == 2
    assert uow.servers.by_id[server.id] == server


async def test_create_without_accept_eula_still_seeds_properties() -> None:
    # Default (accept_eula omitted): server.properties is still seeded with the
    # assigned game port (#243) and RCON keys (#335), but no eula.txt (issue #198
    # unchanged).
    uow = FakeUnitOfWork()
    file_store = FakeFileStore()
    await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=_PORTS,
        token_generator=lambda: "tok",
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )
    assert file_store.writes == [("server.properties", _SEEDED_PROPERTIES)]
    assert "eula.txt" not in file_store.files


async def test_create_seeds_rcon_with_random_password_by_default() -> None:
    # Without an injected token generator, create still seeds all four properties
    # and the password is a non-empty random secret (default secrets-backed).
    uow = FakeUnitOfWork()
    file_store = FakeFileStore()
    await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=_PORTS,
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )
    seeded = file_store.files["server.properties"].decode()
    props = dict(line.split("=", 1) for line in seeded.splitlines() if "=" in line)
    assert props["server-port"] == "25565"
    assert props["enable-rcon"] == "true"
    assert props["rcon.port"] == "25575"
    assert props["rcon.password"] != ""


async def test_create_seeds_sync_chunk_writes_off() -> None:
    # A new server starts with sync-chunk-writes=false (issue #3443): vanilla's
    # default true makes every chunk write wait for the disk, so a shutdown save
    # on a slow-sync host takes minutes.
    file_store = FakeFileStore()
    await CreateServer(
        uow=FakeUnitOfWork(),
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=_PORTS,
        token_generator=lambda: "tok",
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )
    seeded = file_store.files["server.properties"].decode()
    assert "sync-chunk-writes=false" in seeded.splitlines()


async def test_create_override_replaces_the_seeded_sync_chunk_writes() -> None:
    # The default is not platform-managed (issue #3443): a create-time override
    # rewrites the seeded line in place, leaving exactly one, the user's.
    file_store = FakeFileStore()
    await CreateServer(
        uow=FakeUnitOfWork(),
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=_PORTS,
        token_generator=lambda: "tok",
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={"sync-chunk-writes": "true"},
    )
    assert file_store.files["server.properties"] == (
        b"server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password=tok\n"
        b"sync-chunk-writes=true\n"
    )


# --- create: config overrides written to server.properties (#1209) ---------


async def test_create_merges_config_overrides_into_seeded_properties() -> None:
    # User-supplied server.properties overrides from config are merged into the
    # seeded server.properties at create time (issue #1209).
    uow = FakeUnitOfWork()
    file_store = FakeFileStore()
    await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=_PORTS,
        token_generator=lambda: "tok",
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={"motd": "Hello World", "pvp": "false"},
    )
    expected = (
        b"server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password=tok\n"
        b"sync-chunk-writes=false\nmotd=Hello World\npvp=false\n"
    )
    assert file_store.files["server.properties"] == expected


async def test_create_skips_reserved_keys_in_properties_overrides() -> None:
    # Reserved keys (memory_limit_mb, cpu_millis, etc.) are NOT written to
    # server.properties — only user-supplied properties overrides are (#1209).
    uow = FakeUnitOfWork()
    file_store = FakeFileStore()
    await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=_PORTS,
        token_generator=lambda: "tok",
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={MEMORY_LIMIT_CONFIG_KEY: 2048, "motd": "hi"},
    )
    props_text = file_store.files["server.properties"].decode()
    assert "memory_limit_mb" not in props_text
    assert "motd=hi" in props_text


async def test_create_skips_platform_managed_properties_keys() -> None:
    # Platform-managed server.properties keys (server-port, enable-rcon,
    # rcon.port, rcon.password) must NOT be overridable via the config dict
    # (#1243). They are set by _seed_initial_working_set and must not be
    # clobbered by user-supplied config values.
    uow = FakeUnitOfWork()
    file_store = FakeFileStore()
    await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=_PORTS,
        token_generator=lambda: "tok",
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={
            "server-port": "99999",
            "enable-rcon": "false",
            "rcon.port": "11111",
            "rcon.password": "hacked",
            "motd": "hello",
        },
    )
    props_text = file_store.files["server.properties"].decode()
    # The platform-assigned values must survive, not the user overrides.
    assert "server-port=25565" in props_text
    assert "enable-rcon=true" in props_text
    assert "rcon.port=25575" in props_text
    assert "rcon.password=tok" in props_text
    # Legitimate user overrides still apply.
    assert "motd=hello" in props_text


async def test_create_skips_resource_pack_properties_keys() -> None:
    # Resource-pack keys (resource-pack, resource-pack-sha1,
    # require-resource-pack, resource-pack-prompt) are platform-managed via
    # set_resource_pack_properties and must NOT be overridable via the config
    # dict (#1253).
    uow = FakeUnitOfWork()
    file_store = FakeFileStore()
    await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=_PORTS,
        token_generator=lambda: "tok",
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={
            "resource-pack": "http://evil.example.com/pack.zip",
            "resource-pack-sha1": "deadbeef",
            "require-resource-pack": "true",
            "resource-pack-prompt": "Install now!",
            "motd": "hello",
        },
    )
    props_text = file_store.files["server.properties"].decode()
    # None of the resource-pack keys should appear in server.properties.
    assert "resource-pack=" not in props_text
    assert "resource-pack-sha1=" not in props_text
    assert "require-resource-pack=" not in props_text
    assert "resource-pack-prompt=" not in props_text
    # Legitimate user overrides still apply.
    assert "motd=hello" in props_text


async def test_create_with_empty_config_seeds_no_overrides() -> None:
    # An empty config dict produces the standard seeded properties, no extras.
    uow = FakeUnitOfWork()
    file_store = FakeFileStore()
    await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=_PORTS,
        token_generator=lambda: "tok",
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )
    assert file_store.files["server.properties"] == _SEEDED_PROPERTIES


# --- create: game port assignment (#243) -----------------------------------


async def test_create_auto_assigns_lowest_free_port() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    # Seed two servers holding the two lowest ports; the next create gets 25567.
    taken_a = _server(community_id=community, name="a")
    taken_a.game_port = 25565
    taken_b = _server(community_id=community, name="b")
    taken_b.game_port = 25566
    uow.servers.seed(taken_a)
    uow.servers.seed(taken_b)
    file_store = FakeFileStore()
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=_PORTS,
        token_generator=lambda: "tok",
    )(
        community_id=community,
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )
    assert server.game_port == 25567
    assert uow.servers.by_id[server.id].game_port == 25567
    assert file_store.writes == [
        (
            "server.properties",
            b"server-port=25567\nenable-rcon=true\nrcon.port=25575\nrcon.password=tok\n"
            b"sync-chunk-writes=false\n",
        )
    ]


async def test_create_skips_relay_reserved_port() -> None:
    # With relay enabled, the relay's game port (25565) is reserved on the
    # PortRange; auto-assign must skip it even when it is the lowest free port,
    # so the server never collides with the relay's host bind (issue #1002).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    relay_range = PortRange(start=25565, end=25664, reserved=frozenset({25565, 25665}))
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=relay_range,
    )(
        community_id=community,
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )
    assert server.game_port == 25566
    assert uow.servers.by_id[server.id].game_port == 25566


async def test_create_honors_explicit_free_port() -> None:
    uow = FakeUnitOfWork()
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=_PORTS,
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
        game_port=25600,
    )
    assert server.game_port == 25600


async def test_create_rejects_explicit_taken_port() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    taken = _server(community_id=community, name="a")
    taken.game_port = 25600
    uow.servers.seed(taken)
    with pytest.raises(PortAlreadyTakenError):
        await CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=_PORTS,
        )(
            community_id=community,
            name="survival",
            mc_edition="java",
            mc_version="1.21.1",
            server_type="vanilla",
            config={},
            game_port=25600,
        )
    assert uow.commits == 0


async def test_create_rejects_explicit_out_of_range_port() -> None:
    uow = FakeUnitOfWork()
    with pytest.raises(PortOutOfRangeError):
        await CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=_PORTS,
        )(
            community_id=CommunityId(uuid.uuid4()),
            name="survival",
            mc_edition="java",
            mc_version="1.21.1",
            server_type="vanilla",
            config={},
            game_port=80,
        )
    assert uow.commits == 0


async def test_create_raises_when_range_exhausted() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    # A one-port range that is already taken leaves nothing to auto-assign.
    taken = _server(community_id=community, name="a")
    taken.game_port = 25565
    uow.servers.seed(taken)
    with pytest.raises(PortRangeExhaustedError):
        await CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=PortRange(start=25565, end=25565),
        )(
            community_id=community,
            name="survival",
            mc_edition="java",
            mc_version="1.21.1",
            server_type="vanilla",
            config={},
        )
    assert uow.commits == 0


async def test_create_seed_failure_surfaces_after_commit() -> None:
    # A storage failure during seeding leaves the committed row in place and raises
    # the mapped seed-failure error (issue #243 design comment).
    uow = FakeUnitOfWork()
    with pytest.raises(WorkingSetSeedFailedError):
        await CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(fail_write=True),
            port_range=_PORTS,
        )(
            community_id=CommunityId(uuid.uuid4()),
            name="survival",
            mc_edition="java",
            mc_version="1.21.1",
            server_type="vanilla",
            config={},
        )
    # The row committed before seeding; it is left in place.
    assert uow.commits == 1
    assert len(uow.servers.by_id) == 1


class _FailingWriteStore(FakeFileStore):
    """Fails the write of ``fail_at``, as a storage outage mid-creation would.

    Setting ``fail_at`` to ``None`` is the storage recovering.
    """

    def __init__(self, fail_at: str) -> None:
        super().__init__()
        self.fail_at: str | None = fail_at

    async def write_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        content: bytes | BinaryIO,
        origin: VersionOrigin | None = None,
    ) -> None:
        if rel_path == self.fail_at:
            raise OSError("forced storage write failure")
        await super().write_file(
            community_id=community_id,
            server_id=server_id,
            rel_path=rel_path,
            content=content,
            origin=origin,
        )


_COMMUNITY = CommunityId(uuid.uuid4())


def _create(
    uow: FakeUnitOfWork, store: FakeFileStore, sleep: RecordingSleep | None = None
) -> Awaitable[Server]:
    # The sleeps return for one wait more than the end of a creation makes, so
    # an extra attempt fails a test's assertions instead of parking it.
    return CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=store,
        port_range=_PORTS,
        sleep=sleep or RecordingSleep(returns=3),
    )(
        community_id=_COMMUNITY,
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
        accept_eula=True,
    )


def _start(
    uow: FakeUnitOfWork, store: FakeFileStore
) -> tuple[StartServer, FakeControlPlane]:
    control_plane = FakeControlPlane(place_to=WorkerId(uuid.uuid4()))
    start = StartServer(
        uow=uow,
        control_plane=control_plane,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=store,
    )
    return start, control_plane


@pytest.mark.parametrize(
    "fail_at",
    [
        pytest.param("server.properties", id="the-first-seed"),
        pytest.param("eula.txt", id="the-last-seed"),
    ],
)
async def test_a_create_whose_seed_failed_cannot_start(fail_at: str) -> None:
    # Issue #4065: the row stands after a failed seed, with the seed as far as
    # it got. A start that accepts the EULA would write eula.txt and hydrate
    # that: a server with no server.properties boots on the default port with
    # RCON off. The row says its creation did not finish, so the start is
    # refused before it writes or dispatches anything.
    uow = FakeUnitOfWork()
    store = _FailingWriteStore(fail_at)

    with pytest.raises(WorkingSetSeedFailedError) as exc_info:
        await _create(uow, store)

    server_id = ServerId(uuid.UUID(exc_info.value.server_id))
    store.fail_at = None
    tree = dict(store.files)
    start, control_plane = _start(uow, store)
    with pytest.raises(ServerCreationIncompleteError):
        await start(community_id=_COMMUNITY, server_id=server_id, accept_eula=True)
    assert control_plane.dispatched == []
    assert store.files == tree
    assert uow.servers.by_id[server_id].creation_incomplete is True


async def test_a_finished_create_can_start() -> None:
    # The creation ends with its last seed write: the row and the entity the
    # create answers with both say so.
    uow, store = FakeUnitOfWork(), FakeFileStore()

    server = await _create(uow, store)

    assert server.creation_incomplete is False
    assert uow.servers.by_id[server.id].creation_incomplete is False
    start, _ = _start(uow, store)
    started = await start(community_id=_COMMUNITY, server_id=server.id)
    assert started.desired_state is DesiredState.RUNNING


def _pool_timeout() -> Exception:
    # A pool that hands out no connection within ``pool_timeout`` (#4051): an
    # outage, which a retry may clear.
    return sqlalchemy.exc.TimeoutError("QueuePool limit reached, timeout 10.00")


async def test_a_creation_whose_end_failed_transiently_is_retried_and_ends(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Issue #4088: every write of the working set is done, so an outage on
    # the write that ends the creation is retried in a new unit of work,
    # rather than leaving a whole working set unstartable. The retry that ends
    # it logs one INFO with the attempts it took (issue #4216).
    servers = ClearCreationFailsRepository(_pool_timeout())
    uow, sleep = FakeUnitOfWork(servers=servers), RecordingSleep(returns=3)

    with caplog.at_level(logging.INFO, logger=manage_server.__name__):
        server = await _create(uow, FakeFileStore(), sleep)

    assert server.creation_incomplete is False
    assert uow.servers.by_id[server.id].creation_incomplete is False
    assert servers.clear_attempts == 2
    assert sleep.delays == [0.2]
    [record] = [r for r in caplog.records if r.name == manage_server.__name__]
    assert (record.levelno, record.getMessage(), getattr(record, "server_id")) == (
        logging.INFO,
        "ended the server's creation after 2 attempts",
        str(server.id.value),
    )


async def test_a_creation_whose_end_kept_failing_transiently_is_seed_failed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Issue #4065: the working set is whole, but the write that ends the
    # creation failed on each of its three attempts (#4088), so the row still
    # says it did not finish and a start is refused. The create answers what it
    # answers for its other failures after the row commits.
    errors = [_pool_timeout() for _ in range(3)]
    servers = ClearCreationFailsRepository(*errors)
    uow, sleep = FakeUnitOfWork(servers=servers), RecordingSleep(returns=3)

    with caplog.at_level(logging.WARNING, logger=manage_server.__name__):
        with pytest.raises(WorkingSetSeedFailedError) as exc_info:
            await _create(uow, FakeFileStore(), sleep)

    assert exc_info.value.__cause__ is errors[-1]
    assert servers.clear_attempts == 3
    assert sleep.delays == [0.2, 0.5]
    [server] = uow.servers.by_id.values()
    assert server.creation_incomplete is True
    [record] = [r for r in caplog.records if r.name == manage_server.__name__]
    assert (record.levelno, getattr(record, "server_id")) == (
        logging.WARNING,
        str(server.id.value),
    )


async def test_a_creation_whose_end_failed_otherwise_is_not_retried() -> None:
    # A failure that is not an outage is no better on a retry: the create
    # answers it at once, the row still unfinished.
    error = server_error(
        asyncpg.UndefinedColumnError('column "creation_incomplete" does not exist')
    )
    servers = ClearCreationFailsRepository(error)
    uow, sleep = FakeUnitOfWork(servers=servers), RecordingSleep(returns=3)

    with pytest.raises(WorkingSetSeedFailedError) as exc_info:
        await _create(uow, FakeFileStore(), sleep)

    assert exc_info.value.__cause__ is error
    assert servers.clear_attempts == 1
    assert sleep.delays == []
    [server] = uow.servers.by_id.values()
    assert server.creation_incomplete is True


class _ClearCommitFailsUnitOfWork(FakeUnitOfWork):
    async def commit(self) -> None:
        await super().commit()
        if self.commits >= 2:
            raise OSError("connection reset")


async def test_a_creation_whose_end_did_not_commit_is_seed_failed() -> None:
    # The same answer when the end's commit keeps failing. That the row then
    # still says the creation did not finish needs a real transaction, so it is
    # pinned on PostgreSQL (tests/integration/test_create_start_race.py).
    uow = _ClearCommitFailsUnitOfWork()

    with pytest.raises(WorkingSetSeedFailedError) as exc_info:
        await _create(uow, FakeFileStore())

    assert isinstance(exc_info.value.__cause__, OSError)
    assert uow.commits == 4


async def test_create_strips_system_jar_keys_from_config() -> None:
    # Client-supplied JAR keys (resolved_jar_sha256, resolved_jar_source) are
    # system-managed and must be silently stripped from config on create (#1965).
    uow = FakeUnitOfWork()
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=_PORTS,
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={
            "motd": "hi",
            JAR_KEY_CONFIG_FIELD: "deadbeef" * 8,
            JAR_SOURCE_CONFIG_FIELD: "sha256:deadbeef",
        },
    )
    assert JAR_KEY_CONFIG_FIELD not in server.config
    assert JAR_SOURCE_CONFIG_FIELD not in server.config
    assert server.config["motd"] == "hi"
    assert uow.commits == 2


# --- read / list -----------------------------------------------------------


async def test_read_returns_server_in_its_community() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    got = await ReadServer(uow=uow)(community_id=community, server_id=server.id)
    assert got.id == server.id


async def test_read_other_communitys_server_is_not_found() -> None:
    uow = FakeUnitOfWork()
    community_a = CommunityId(uuid.uuid4())
    community_b = CommunityId(uuid.uuid4())
    server = _server(community_id=community_a)
    uow.servers.seed(server)
    with pytest.raises(ServerNotFoundError):
        await ReadServer(uow=uow)(community_id=community_b, server_id=server.id)


async def test_list_is_scoped_to_the_community() -> None:
    uow = FakeUnitOfWork()
    community_a = CommunityId(uuid.uuid4())
    community_b = CommunityId(uuid.uuid4())
    uow.servers.seed(_server(community_id=community_a, name="a1"))
    uow.servers.seed(_server(community_id=community_a, name="a2"))
    uow.servers.seed(_server(community_id=community_b, name="b1"))
    listed = await ListServers(uow=uow)(community_id=community_a)
    assert {s.name.value for s in listed} == {"a1", "a2"}


# --- BedrockJoinability (issue #1555) ---------------------------------------


def _geyser_plugin(
    server_id: ServerId, *, enabled: bool = True, rel_path: str = "plugins/Geyser.jar"
) -> ServerPlugin:
    return ServerPlugin(
        id=PluginId.new(),
        server_id=server_id,
        rel_path=rel_path,
        filename=rel_path.rsplit("/", 1)[-1],
        display_name="Geyser-Spigot",
        description=None,
        loader_type=LoaderType.PLUGIN,
        source=PluginSource.LOCAL,
        source_project_id=None,
        source_version_id=None,
        version_number=None,
        checksum_sha512="abc",
        sha256=None,
        size_bytes=100,
        enabled=enabled,
        installed_by=None,
        created_at=_NOW,
        updated_at=_NOW,
        mod_identifier="Geyser-Spigot",
    )


async def test_bedrock_joinability_false_when_sole_geyser_disabled() -> None:
    uow = FakeUnitOfWork()
    server = _server(community_id=CommunityId(uuid.uuid4()))
    uow.plugins.seed(_geyser_plugin(server.id, enabled=False))
    assert await BedrockJoinability(uow=uow).for_server(server.id) is False


async def test_bedrock_joinability_true_when_geyser_reenabled() -> None:
    uow = FakeUnitOfWork()
    server = _server(community_id=CommunityId(uuid.uuid4()))
    uow.plugins.seed(_geyser_plugin(server.id, enabled=True))
    assert await BedrockJoinability(uow=uow).for_server(server.id) is True


async def test_bedrock_joinability_true_when_one_of_two_geyser_copies_enabled() -> None:
    uow = FakeUnitOfWork()
    server = _server(community_id=CommunityId(uuid.uuid4()))
    uow.plugins.seed(
        _geyser_plugin(server.id, enabled=True, rel_path="plugins/Geyser.jar")
    )
    uow.plugins.seed(
        _geyser_plugin(
            server.id, enabled=False, rel_path="plugins/Geyser.jar.old.disabled"
        )
    )
    assert await BedrockJoinability(uow=uow).for_server(server.id) is True


async def test_bedrock_joinability_false_when_no_geyser_plugin() -> None:
    uow = FakeUnitOfWork()
    server = _server(community_id=CommunityId(uuid.uuid4()))
    assert await BedrockJoinability(uow=uow).for_server(server.id) is False


async def test_bedrock_joinability_for_servers_batches_and_classifies_each() -> None:
    # The list-endpoint gate (avoids one query per server, issue #1555): a single
    # for_servers() call classifies every server correctly, including one with no
    # plugins at all.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    enabled_server = _server(community_id=community, name="enabled")
    disabled_server = _server(community_id=community, name="disabled")
    bare_server = _server(community_id=community, name="bare")
    uow.plugins.seed(_geyser_plugin(enabled_server.id, enabled=True))
    uow.plugins.seed(_geyser_plugin(disabled_server.id, enabled=False))
    joinable = await BedrockJoinability(uow=uow).for_servers(
        [enabled_server.id, disabled_server.id, bare_server.id]
    )
    assert joinable == {enabled_server.id}


# --- update ----------------------------------------------------------------


async def _grant_all(_code: str) -> bool:
    """A permissive ``authorize`` for tests that exercise non-authz behavior."""

    return True


def _updater(
    uow: FakeUnitOfWork,
    *,
    file_store: FakeFileStore | None = None,
    min_interval_seconds: int = 0,
    public_base_url: str = "",
) -> Callable[..., Awaitable[Server]]:
    """Build an :class:`UpdateServer` with the file seam + port range bound (#311).

    ``authorize`` is required on :class:`UpdateServer` (issue #458). Call sites that
    do not exercise the gate omit it and get a permit-all default; gate tests pass an
    explicit ``authorize=`` which overrides the default.

    ``token_generator`` is pinned so the RCON password the overrides path seeds into
    an absent ``server.properties`` (issue #2810) is deterministic.
    """

    use_case = UpdateServer(
        uow=uow,
        clock=FakeClock(_LATER),
        file_store=file_store or FakeFileStore(),
        port_range=_PORTS,
        min_interval_seconds=min_interval_seconds,
        public_base_url=public_base_url,
        token_generator=lambda: "tok",
    )

    async def call(
        *, authorize: Callable[..., Awaitable[bool]] = _grant_all, **kwargs: Any
    ) -> Server:
        return await use_case(authorize=authorize, **kwargs)

    return call


async def test_update_edits_name_and_config_while_at_rest() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    updated = await _updater(uow)(
        community_id=community,
        server_id=server.id,
        name="creative",
        config={"motd": "bye"},
    )
    assert updated.name == ServerName("creative")
    assert updated.config == {"motd": "bye"}
    assert updated.updated_at == _LATER
    assert uow.commits == 1


async def test_update_accepts_snapshot_interval_override_at_or_above_floor() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    updated = await _updater(uow, min_interval_seconds=300)(
        community_id=community,
        server_id=server.id,
        config={"snapshot_interval_seconds": 600},
    )
    assert updated.config["snapshot_interval_seconds"] == 600
    assert uow.commits == 1


async def test_update_rejects_snapshot_interval_override_below_floor() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    with pytest.raises(InvalidSnapshotIntervalError):
        await _updater(uow, min_interval_seconds=300)(
            community_id=community,
            server_id=server.id,
            config={"snapshot_interval_seconds": 60},
        )
    assert uow.commits == 0


async def test_update_rejects_snapshot_interval_override_above_maximum() -> None:
    # Issue #4940: an override past one year is refused on write, so no server
    # stores an interval the scheduler's due-time math overflows on.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    with pytest.raises(InvalidSnapshotIntervalError):
        await _updater(uow, min_interval_seconds=300)(
            community_id=community,
            server_id=server.id,
            config={"snapshot_interval_seconds": 31_536_001},
        )
    assert uow.commits == 0


async def test_update_rejects_retired_backup_interval_key() -> None:
    # The FR-BAK-3 backup cadence is retired into the general scheduler (#1840):
    # a PATCH still carrying ``backup_interval_hours`` is rejected before any
    # write rather than silently persisted as a server.properties override.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    with pytest.raises(RetiredConfigKeyError):
        await _updater(uow)(
            community_id=community,
            server_id=server.id,
            config={"backup_interval_hours": 6},
        )
    assert uow.commits == 0


async def test_update_accepts_valid_memory_limit() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    updated = await _updater(uow)(
        community_id=community,
        server_id=server.id,
        config={MEMORY_LIMIT_CONFIG_KEY: 4096},
    )
    assert updated.config[MEMORY_LIMIT_CONFIG_KEY] == 4096
    assert uow.commits == 1


async def test_update_rejects_invalid_memory_limit() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    with pytest.raises(InvalidMemoryLimitError):
        await _updater(uow)(
            community_id=community,
            server_id=server.id,
            config={MEMORY_LIMIT_CONFIG_KEY: 1},
        )
    assert uow.commits == 0


async def test_update_rejects_memory_limit_above_custom_max() -> None:
    # When max_memory_limit_mb is configured, values above it are rejected (#1069).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    use_case = UpdateServer(
        uow=uow,
        clock=FakeClock(_LATER),
        file_store=FakeFileStore(),
        port_range=_PORTS,
        max_memory_limit_mb=4096,
    )
    with pytest.raises(InvalidMemoryLimitError):
        await use_case(
            community_id=community,
            server_id=server.id,
            config={MEMORY_LIMIT_CONFIG_KEY: 4097},
            authorize=_grant_all,
        )
    assert uow.commits == 0


async def test_update_accepts_valid_cpu_allocation() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    updated = await _updater(uow)(
        community_id=community,
        server_id=server.id,
        config={CPU_ALLOCATION_CONFIG_KEY: 4000},
    )
    assert updated.config[CPU_ALLOCATION_CONFIG_KEY] == 4000
    assert uow.commits == 1


async def test_update_rejects_invalid_cpu_allocation() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    with pytest.raises(InvalidCpuAllocationError):
        await _updater(uow)(
            community_id=community,
            server_id=server.id,
            config={CPU_ALLOCATION_CONFIG_KEY: 1},
        )
    assert uow.commits == 0


# --- update permission gate --------------------------------------------------
#
# Every edit — a name, port, slug, or any config key — requires ``server:update``.
# The per-key branch (issue #458) that routed a ``backup_interval_hours`` edit to
# ``backup:schedule`` is gone: the backup cadence moved to the general scheduler
# and that config key is retired (#1840).


class _Grant:
    """An ``authorize`` callback granting exactly ``codes`` (denying anything else).

    Records the codes it was asked about in ``seen`` so tests can assert the gate
    queried only the permission the edit requires.
    """

    def __init__(self, *codes: str) -> None:
        self._granted = set(codes)
        self.seen: list[str] = []

    async def __call__(self, code: str) -> bool:
        self.seen.append(code)
        return code in self._granted


def _grant(*codes: str) -> _Grant:
    return _Grant(*codes)


async def test_update_config_change_requires_server_update() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    authorize = _grant("server:update")
    updated = await _updater(uow)(
        community_id=community,
        server_id=server.id,
        config={"motd": "hi"},
        authorize=authorize,
    )
    assert updated.config["motd"] == "hi"
    assert authorize.seen == ["server:update"]
    assert uow.commits == 1


async def test_update_config_change_denied_without_server_update() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    with pytest.raises(PermissionDeniedError) as exc:
        await _updater(uow)(
            community_id=community,
            server_id=server.id,
            config={"motd": "hi"},
            authorize=_grant(),
        )
    assert exc.value.permission == "server:update"
    assert uow.commits == 0


async def test_update_name_change_requires_server_update() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    authorize = _grant("server:update")
    updated = await _updater(uow)(
        community_id=community,
        server_id=server.id,
        name="creative",
        authorize=authorize,
    )
    assert updated.name == ServerName("creative")
    assert authorize.seen == ["server:update"]
    assert uow.commits == 1


async def test_update_name_change_denied_without_server_update() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    with pytest.raises(PermissionDeniedError) as exc:
        await _updater(uow)(
            community_id=community,
            server_id=server.id,
            name="creative",
            authorize=_grant(),
        )
    assert exc.value.permission == "server:update"
    assert uow.commits == 0


async def test_update_snapshot_interval_change_requires_server_update() -> None:
    # snapshot_interval_seconds has no dedicated permission code; like any config
    # key it is gated by server:update.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    with pytest.raises(PermissionDeniedError) as exc:
        await _updater(uow, min_interval_seconds=300)(
            community_id=community,
            server_id=server.id,
            config={"motd": "hi", "snapshot_interval_seconds": 600},
            authorize=_grant(),
        )
    assert exc.value.permission == "server:update"
    assert uow.commits == 0


async def test_update_memory_limit_change_requires_server_update() -> None:
    # memory_limit_mb has no dedicated permission code; like any config key it is
    # gated by server:update (#705 reuses the existing gate).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    with pytest.raises(PermissionDeniedError) as exc:
        await _updater(uow)(
            community_id=community,
            server_id=server.id,
            config={"motd": "hi", MEMORY_LIMIT_CONFIG_KEY: 2048},
            authorize=_grant(),
        )
    assert exc.value.permission == "server:update"
    assert uow.commits == 0


async def test_update_cpu_allocation_change_requires_server_update() -> None:
    # cpu_millis has no dedicated permission code; like any config key it is gated
    # by server:update (#722 reuses the existing gate).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    with pytest.raises(PermissionDeniedError) as exc:
        await _updater(uow)(
            community_id=community,
            server_id=server.id,
            config={"motd": "hi", CPU_ALLOCATION_CONFIG_KEY: 2000},
            authorize=_grant(),
        )
    assert exc.value.permission == "server:update"
    assert uow.commits == 0


async def test_update_empty_body_requires_server_update() -> None:
    # A PATCH that asserts an edit but touches nothing (empty body) must still
    # require server:update — the conservative default. Otherwise a caller with no
    # permissions could use the 200 as an info leak / state oracle.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    with pytest.raises(PermissionDeniedError) as exc:
        await _updater(uow)(
            community_id=community,
            server_id=server.id,
            authorize=_grant(),
        )
    assert exc.value.permission == "server:update"
    assert uow.commits == 0


async def test_update_no_op_config_requires_server_update() -> None:
    # A config that round-trips identical to the current config has an empty
    # changed-key set, but the PATCH still requires server:update.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    with pytest.raises(PermissionDeniedError) as exc:
        await _updater(uow)(
            community_id=community,
            server_id=server.id,
            config=dict(server.config),
            authorize=_grant(),
        )
    assert exc.value.permission == "server:update"
    assert uow.commits == 0


async def test_update_empty_body_succeeds_with_server_update() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    authorize = _grant("server:update")
    await _updater(uow)(
        community_id=community,
        server_id=server.id,
        authorize=authorize,
    )
    assert authorize.seen == ["server:update"]
    assert uow.commits == 1


async def test_update_rejects_while_running() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(
        community_id=community,
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
    )
    uow.servers.seed(server)
    with pytest.raises(ServerNotStoppedError):
        await _updater(uow)(
            community_id=community,
            server_id=server.id,
            name="creative",
        )
    assert uow.commits == 0


@pytest.mark.parametrize(
    "observed", [ObservedState.STOPPED, ObservedState.CRASHED, ObservedState.UNKNOWN]
)
@pytest.mark.parametrize(
    "edit",
    [{"name": "creative"}, {"game_port": 25570}, {"config": {"motd": "changed"}}],
    ids=["name", "game-port", "unsafe-config"],
)
async def test_update_refuses_a_server_a_worker_still_holds(
    edit: dict[str, Any], observed: ObservedState
) -> None:
    # A stop holds its Worker until the final snapshot settles, and that snapshot
    # publishes over the store (issue #3998): a server.properties rewrite in the
    # window would be overwritten, leaving the row disagreeing with the file.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, observed=observed, game_port=25566)
    server.assigned_worker_id = WorkerId(uuid.uuid4())
    uow.servers.seed(server)
    store = FakeFileStore()
    store.files["server.properties"] = b"motd=hi\nserver-port=25566\n"

    with pytest.raises(ServerAssignedError):
        await _updater(uow, file_store=store)(
            community_id=community, server_id=server.id, **edit
        )

    assert uow.commits == 0
    assert store.writes == []
    assert store.files == {"server.properties": b"motd=hi\nserver-port=25566\n"}


async def test_update_safe_key_only_succeeds_while_a_worker_still_holds_it() -> None:
    # A safe-only edit writes no file, so the held assignment does not gate it.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    server.assigned_worker_id = WorkerId(uuid.uuid4())
    uow.servers.seed(server)
    updated = await _updater(uow, min_interval_seconds=300)(
        community_id=community,
        server_id=server.id,
        config={"motd": "hi", "snapshot_interval_seconds": 600},
    )
    assert updated.config["snapshot_interval_seconds"] == 600
    assert uow.commits == 1


async def test_update_safe_key_only_succeeds_while_running() -> None:
    # The snapshot-cadence knob (snapshot_interval_seconds) is operationally
    # safe: a change touching only it bypasses the at-rest gate (issue #115). The
    # incoming config must preserve the existing unsafe keys.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(
        community_id=community,
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
    )
    uow.servers.seed(server)
    updated = await _updater(uow, min_interval_seconds=300)(
        community_id=community,
        server_id=server.id,
        config={"motd": "hi", "snapshot_interval_seconds": 600},
    )
    assert updated.config["snapshot_interval_seconds"] == 600
    assert uow.commits == 1


async def test_update_safe_key_only_succeeds_while_running_with_jar_keys() -> None:
    # A safe-keys-only edit must not be blocked by the at-rest gate even when the
    # server already carries system-managed JAR keys in its config (#1965). The
    # stripping logic must not cause JAR keys to appear as "changed" in the diff.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(
        community_id=community,
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
    )
    server.config = {
        "motd": "hi",
        JAR_KEY_CONFIG_FIELD: "abcd1234" * 8,
        JAR_SOURCE_CONFIG_FIELD: "sha1:abcd1234",
    }
    uow.servers.seed(server)
    updated = await _updater(uow, min_interval_seconds=300)(
        community_id=community,
        server_id=server.id,
        config={
            "motd": "hi",
            "snapshot_interval_seconds": 600,
            JAR_KEY_CONFIG_FIELD: "abcd1234" * 8,
            JAR_SOURCE_CONFIG_FIELD: "sha1:abcd1234",
        },
    )
    assert updated.config["snapshot_interval_seconds"] == 600
    # JAR keys preserved from old config.
    assert updated.config[JAR_KEY_CONFIG_FIELD] == "abcd1234" * 8
    assert uow.commits == 1


async def test_update_unsafe_key_rejected_while_running() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(
        community_id=community,
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
    )
    uow.servers.seed(server)
    with pytest.raises(ServerNotStoppedError):
        await _updater(uow)(
            community_id=community,
            server_id=server.id,
            config={"motd": "changed"},
        )
    assert uow.commits == 0


async def test_update_mixed_safe_and_unsafe_keys_rejected_while_running() -> None:
    # A safe-key change carried alongside any unsafe-key change keeps the at-rest
    # requirement: the whole update is gated (issue #115).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(
        community_id=community,
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
    )
    uow.servers.seed(server)
    with pytest.raises(ServerNotStoppedError):
        await _updater(uow, min_interval_seconds=300)(
            community_id=community,
            server_id=server.id,
            config={"motd": "changed", "snapshot_interval_seconds": 600},
        )
    assert uow.commits == 0


async def test_update_below_floor_while_running_validates_before_state() -> None:
    # Precedence: validation errors (below the thrash floor) are raised before the
    # state gate, so a running server with a below-floor override 422s, not 409s
    # (issue #115 second ask).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(
        community_id=community,
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
    )
    uow.servers.seed(server)
    with pytest.raises(InvalidSnapshotIntervalError):
        await _updater(uow, min_interval_seconds=300)(
            community_id=community,
            server_id=server.id,
            config={"motd": "hi", "snapshot_interval_seconds": 60},
        )
    assert uow.commits == 0


async def test_update_removing_unsafe_key_rejected_while_running() -> None:
    # Dropping an existing unsafe key counts as touching it: the at-rest gate
    # still applies even though the only key sent is a safe one (issue #115).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(
        community_id=community,
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
    )
    uow.servers.seed(server)
    with pytest.raises(ServerNotStoppedError):
        await _updater(uow, min_interval_seconds=300)(
            community_id=community,
            server_id=server.id,
            config={"snapshot_interval_seconds": 600},
        )
    assert uow.commits == 0


async def test_update_adding_null_unsafe_key_rejected_while_running() -> None:
    # Adding an unsafe key with a JSON null value is a key-PRESENCE change, even
    # though both sides .get() to None. It must keep the at-rest gate so a null
    # add cannot be smuggled past on a running server (issue #115).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(
        community_id=community,
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
    )
    uow.servers.seed(server)
    with pytest.raises(ServerNotStoppedError):
        await _updater(uow, min_interval_seconds=300)(
            community_id=community,
            server_id=server.id,
            config={
                "motd": "hi",
                "feature_flag": None,
                "snapshot_interval_seconds": 600,
            },
        )
    assert uow.commits == 0


async def test_update_removing_null_unsafe_key_rejected_while_running() -> None:
    # Removing an existing null-valued unsafe key is a key-PRESENCE change even
    # though both sides .get() to None. It must keep the at-rest gate (issue #115).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(
        community_id=community,
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
    )
    server.config = {"motd": "hi", "feature_flag": None}
    uow.servers.seed(server)
    with pytest.raises(ServerNotStoppedError):
        await _updater(uow, min_interval_seconds=300)(
            community_id=community,
            server_id=server.id,
            config={"motd": "hi", "snapshot_interval_seconds": 600},
        )
    assert uow.commits == 0


async def test_update_rejects_name_clash_in_community() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    uow.servers.seed(_server(community_id=community, name="taken"))
    target = _server(community_id=community, name="survival")
    uow.servers.seed(target)
    with pytest.raises(ServerNameAlreadyExistsError):
        await _updater(uow)(
            community_id=community,
            server_id=target.id,
            name="taken",
        )


async def test_update_other_communitys_server_is_not_found() -> None:
    uow = FakeUnitOfWork()
    server = _server(community_id=CommunityId(uuid.uuid4()))
    uow.servers.seed(server)
    with pytest.raises(ServerNotFoundError):
        await _updater(uow)(
            community_id=CommunityId(uuid.uuid4()),
            server_id=server.id,
            name="x",
        )


# --- update: config overrides synced to server.properties (#1209) ----------


async def test_update_config_overrides_syncs_to_properties_file() -> None:
    # When config overrides change, the new overrides are written into
    # server.properties (issue #1209).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    server.config = {"motd": "old"}
    uow.servers.seed(server)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = b"server-port=25565\nmotd=old\n"
    updated = await _updater(uow, file_store=file_store)(
        community_id=community,
        server_id=server.id,
        config={"motd": "new"},
    )
    assert updated.config == {"motd": "new"}
    assert file_store.files["server.properties"] == b"server-port=25565\nmotd=new\n"
    assert uow.commits == 1


async def test_a_users_sync_chunk_writes_replaces_the_seed_and_outlives_a_re_port() -> (
    None
):
    # sync-chunk-writes=false is a new server's default, not a platform-managed
    # key (issue #3443): a user's own value replaces the seeded line, and a later
    # platform write to the file leaves it alone.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    file_store = FakeFileStore()
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=_PORTS,
        token_generator=lambda: "tok",
    )(
        community_id=community,
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )
    assert b"sync-chunk-writes=false\n" in file_store.files["server.properties"]
    update = _updater(uow, file_store=file_store)
    await update(
        community_id=community,
        server_id=server.id,
        config={"sync-chunk-writes": "true"},
    )
    await update(community_id=community, server_id=server.id, game_port=25570)
    lines = file_store.files["server.properties"].decode().splitlines()
    assert "server-port=25570" in lines
    assert [line for line in lines if line.startswith("sync-chunk-writes")] == [
        "sync-chunk-writes=true"
    ]


async def test_update_config_overrides_skips_reserved_keys_in_file() -> None:
    # Reserved keys (memory_limit_mb, etc.) are NOT written to server.properties.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    server.config = {"motd": "hi"}
    uow.servers.seed(server)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = b"server-port=25565\nmotd=hi\n"
    updated = await _updater(uow, file_store=file_store)(
        community_id=community,
        server_id=server.id,
        config={"motd": "hi", MEMORY_LIMIT_CONFIG_KEY: 2048},
    )
    assert updated.config[MEMORY_LIMIT_CONFIG_KEY] == 2048
    props_text = file_store.files["server.properties"].decode()
    assert "memory_limit_mb" not in props_text
    assert uow.commits == 1


async def test_update_config_overrides_skips_platform_managed_keys() -> None:
    # Platform-managed server.properties keys (server-port, enable-rcon,
    # rcon.port, rcon.password) must NOT be written into server.properties via
    # config overrides (#1243). They are managed by platform seeding and the
    # port-rewrite path; a user config must not clobber them.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    server.config = {"motd": "hi"}
    uow.servers.seed(server)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = (
        b"server-port=25565\nenable-rcon=true\nrcon.port=25575\n"
        b"rcon.password=secret\nmotd=hi\n"
    )
    await _updater(uow, file_store=file_store)(
        community_id=community,
        server_id=server.id,
        config={
            "motd": "bye",
            "server-port": "99999",
            "enable-rcon": "false",
            "rcon.port": "11111",
            "rcon.password": "hacked",
        },
    )
    # The config dict stores all keys (the DB row is the source of truth for
    # non-properties keys), but the file must not contain the overridden values.
    props_text = file_store.files["server.properties"].decode()
    assert "server-port=25565" in props_text
    assert "enable-rcon=true" in props_text
    assert "rcon.port=25575" in props_text
    assert "rcon.password=secret" in props_text
    assert "motd=bye" in props_text
    assert uow.commits == 1


async def test_update_config_overrides_skips_resource_pack_keys() -> None:
    # Resource-pack keys are platform-managed via set_resource_pack_properties
    # and must NOT be written into server.properties via config overrides
    # (#1253).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    server.config = {"motd": "hi"}
    uow.servers.seed(server)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = b"server-port=25565\nmotd=hi\n"
    await _updater(uow, file_store=file_store)(
        community_id=community,
        server_id=server.id,
        config={
            "motd": "bye",
            "resource-pack": "http://evil.example.com/pack.zip",
            "resource-pack-sha1": "deadbeef",
            "require-resource-pack": "true",
            "resource-pack-prompt": "Install now!",
        },
    )
    props_text = file_store.files["server.properties"].decode()
    # None of the resource-pack keys should appear in server.properties.
    assert "resource-pack=" not in props_text
    assert "resource-pack-sha1=" not in props_text
    assert "require-resource-pack=" not in props_text
    assert "resource-pack-prompt=" not in props_text
    # Legitimate user overrides still apply.
    assert "motd=bye" in props_text
    assert uow.commits == 1


async def test_update_strips_system_jar_keys_from_config() -> None:
    # Client-supplied JAR keys are silently stripped on update (#1965).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    server.config = {"motd": "hi"}
    uow.servers.seed(server)
    updated = await _updater(uow)(
        community_id=community,
        server_id=server.id,
        config={
            "motd": "bye",
            JAR_KEY_CONFIG_FIELD: "deadbeef" * 8,
            JAR_SOURCE_CONFIG_FIELD: "sha256:deadbeef",
        },
    )
    assert JAR_KEY_CONFIG_FIELD not in updated.config
    assert JAR_SOURCE_CONFIG_FIELD not in updated.config
    assert updated.config["motd"] == "bye"
    assert uow.commits == 1


async def test_update_preserves_existing_jar_keys() -> None:
    # When a server already has system-managed JAR keys, an update must preserve
    # them from the old config even if the client supplies different values (#1965).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    existing_key = "abcd1234" * 8
    existing_source = "sha1:abcd1234"
    server.config = {
        "motd": "hi",
        JAR_KEY_CONFIG_FIELD: existing_key,
        JAR_SOURCE_CONFIG_FIELD: existing_source,
    }
    uow.servers.seed(server)
    updated = await _updater(uow)(
        community_id=community,
        server_id=server.id,
        config={
            "motd": "bye",
            JAR_KEY_CONFIG_FIELD: "deadbeef" * 8,
            JAR_SOURCE_CONFIG_FIELD: "sha256:evil",
        },
    )
    # The JAR keys are preserved from the OLD config, not the client input.
    assert updated.config[JAR_KEY_CONFIG_FIELD] == existing_key
    assert updated.config[JAR_SOURCE_CONFIG_FIELD] == existing_source
    assert updated.config["motd"] == "bye"
    assert uow.commits == 1


@pytest.mark.parametrize(
    ("motd", "properties"),
    [("hi", b"motd = hi"), ("こんにちは", "motd=こんにちは\n".encode())],
    ids=["respelled", "raw-utf-8"],
)
async def test_update_no_override_change_skips_file_rewrite(
    motd: str, properties: bytes
) -> None:
    # A file that already says what the row says is not rewritten (issue #2825),
    # even spelled otherwise than the rewrite would spell it: the server reads
    # the same value either way. A 1.20+ server reads raw UTF-8 as the text it
    # spells, where the rewrite writes a \u escape.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    server.config = {"motd": motd}
    uow.servers.seed(server)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = properties
    updated = await _updater(uow, file_store=file_store)(
        community_id=community,
        server_id=server.id,
        config={"motd": motd},
    )
    assert updated.config == {"motd": motd}
    # No file writes at all (the file already carries the overrides).
    assert file_store.writes == []
    assert uow.commits == 1


async def test_update_writes_the_escape_over_raw_utf8_for_a_server_before_1_20() -> (
    None
):
    # A server before 1.20 reads server.properties as latin-1 only (#2820), so
    # the raw UTF-8 bytes of "é" reach it as two other characters: the file does
    # not say what the row now says, and the escape every version reads as "é"
    # is written (issue #2825).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    server.mc_version = "1.19.4"
    server.config = {"motd": "X"}
    uow.servers.seed(server)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = "motd=é\n".encode()
    await _updater(uow, file_store=file_store)(
        community_id=community, server_id=server.id, config={"motd": "é"}
    )
    assert file_store.files["server.properties"] == b"motd=\\u00E9\n"


@pytest.mark.parametrize(
    ("edit", "port_line"),
    [
        ({"game_port": 25570}, b"server-port=25570\n"),
        (
            {"config": {"white-list": True, MEMORY_LIMIT_CONFIG_KEY: 2048}},
            b"server-port=25565\n",
        ),
    ],
    ids=["port-only", "memory-only"],
)
async def test_update_that_leaves_the_overrides_alone_keeps_the_files_values(
    edit: dict[str, Any], port_line: bytes
) -> None:
    # The console's /whitelist writes white-list into server.properties, and the
    # server reads it back at its next start. An edit that does not change the
    # overrides must not write the row's value back over it (issue #2825).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, game_port=25565)
    server.config = {"white-list": True}
    uow.servers.seed(server)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = b"white-list=false\nserver-port=25565\n"
    await _updater(uow, file_store=file_store)(
        community_id=community, server_id=server.id, **edit
    )
    assert file_store.files["server.properties"] == b"white-list=false\n" + port_line


async def test_update_writes_a_bool_override_as_the_server_writes_it() -> None:
    # Settings sends a JSON boolean, and every server writes it back lowercase
    # at its next start, so True/False would be rewritten for nothing on the
    # next save (issue #2825).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    server.config = {"pvp": True}
    uow.servers.seed(server)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = b"pvp=true\n"
    await _updater(uow, file_store=file_store)(
        community_id=community, server_id=server.id, config={"pvp": False}
    )
    assert file_store.files["server.properties"] == b"pvp=false\n"


async def test_update_config_overrides_creates_properties_when_absent() -> None:
    # A server with no server.properties gets one carrying the FULL platform half
    # (issue #2810), not an overrides-only file: an overrides-only file has no
    # rcon.password for the worker to reach the server with, and no server-port,
    # so the server silently binds Mojang's 25565.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, game_port=25570)
    server.config = {}
    uow.servers.seed(server)
    file_store = FakeFileStore()
    updated = await _updater(uow, file_store=file_store)(
        community_id=community,
        server_id=server.id,
        config={"motd": "hello"},
    )
    assert updated.config == {"motd": "hello"}
    props = file_store.files["server.properties"].decode()
    assert "server-port=25570" in props
    assert "enable-rcon=true" in props
    assert f"rcon.port={RCON_PORT}" in props
    assert "rcon.password=tok" in props
    assert "motd=hello" in props


async def test_update_config_overrides_absent_file_omits_untracked_port() -> None:
    # A legacy row with no tracked game_port owns no port value, so the seeded
    # file carries the RCON triple but no server-port line (issue #2810).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, game_port=None)
    server.config = {}
    uow.servers.seed(server)
    file_store = FakeFileStore()
    await _updater(uow, file_store=file_store)(
        community_id=community,
        server_id=server.id,
        config={"motd": "hello"},
    )
    props = file_store.files["server.properties"].decode()
    assert "server-port" not in props
    assert "enable-rcon=true" in props
    assert f"rcon.port={RCON_PORT}" in props
    assert "rcon.password=tok" in props


async def test_update_config_overrides_absent_file_carries_assigned_pack() -> None:
    # The seeded platform half includes the resource-pack keys the assignment row
    # holds, so healing an absent file does not drop the server's pack (#2810).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, game_port=25570)
    server.config = {}
    uow.servers.seed(server)
    pack = ResourcePack(
        id=ResourcePackId.new(),
        filename="pack.zip",
        display_name="Pack",
        description=None,
        sha1_hash="abc123",
        sha256_hash="def456",
        size_bytes=10,
        uploaded_by=uuid.uuid4(),
        created_at=_NOW,
        updated_at=_NOW,
    )
    uow.resource_packs.packs[pack.id] = pack
    uow.resource_packs.assignments[server.id] = ResourcePackAssignment(
        server_id=server.id,
        resource_pack_id=pack.id,
        require_resource_pack=True,
        resource_pack_prompt="Install this",
        assigned_by=uuid.uuid4(),
        created_at=_NOW,
        updated_at=_NOW,
    )
    file_store = FakeFileStore()
    await _updater(uow, file_store=file_store, public_base_url="https://mcsd.example")(
        community_id=community,
        server_id=server.id,
        config={"motd": "hello"},
    )
    props = file_store.files["server.properties"].decode()
    assert (
        "resource-pack=https://mcsd.example/api/public/resource-packs/"
        f"{pack.id.value}/pack.zip" in props
    )
    assert "resource-pack-sha1=abc123" in props
    assert "require-resource-pack=true" in props
    assert "resource-pack-prompt=Install this" in props
    assert "motd=hello" in props


async def test_update_config_overrides_file_failure_after_commit() -> None:
    # A storage failure rewriting server.properties happens after the DB commit
    # (#1705). The row IS committed; the error is still surfaced so the caller
    # knows the file diverged.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    server.config = {"motd": "old"}
    uow.servers.seed(server)
    with pytest.raises(WorkingSetSeedFailedError):
        await _updater(uow, file_store=FakeFileStore(fail_write=True))(
            community_id=community,
            server_id=server.id,
            config={"motd": "new"},
        )
    assert uow.commits == 1


async def test_update_overrides_whose_rewrite_failed_are_rewritten_by_a_retry() -> None:
    # The overrides twin of the port case (issue #2825): the config is committed,
    # so the retry's overrides equal the row's and only the file disagrees. The
    # retry writes it only once no Worker holds the server, as every working-set
    # write waits for (#3998).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    server.config = {"motd": "old"}
    uow.servers.seed(server)
    file_store = _FailingWriteStore("server.properties")
    file_store.files["server.properties"] = b"motd=old\nrcon.password=tok\n"
    update = _updater(uow, file_store=file_store)
    with pytest.raises(WorkingSetSeedFailedError):
        await update(
            community_id=community, server_id=server.id, config={"motd": "new"}
        )
    file_store.fail_at = None

    uow.servers.by_id[server.id].assigned_worker_id = WorkerId(uuid.uuid4())
    await update(community_id=community, server_id=server.id, config={"motd": "new"})
    assert file_store.files["server.properties"] == b"motd=old\nrcon.password=tok\n"

    uow.servers.by_id[server.id].assigned_worker_id = None
    await update(community_id=community, server_id=server.id, config={"motd": "new"})
    assert file_store.files["server.properties"] == b"motd=new\nrcon.password=tok\n"


async def test_update_config_removing_override_clears_key_from_file() -> None:
    # When a user removes a key from config overrides, the corresponding line
    # must be removed from server.properties (issue #1242).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    server.config = {"motd": "hi", "pvp": "true"}
    uow.servers.seed(server)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = b"server-port=25565\nmotd=hi\npvp=true\n"
    updated = await _updater(uow, file_store=file_store)(
        community_id=community,
        server_id=server.id,
        config={"motd": "hi"},
    )
    assert updated.config == {"motd": "hi"}
    props_text = file_store.files["server.properties"].decode()
    assert "motd=hi" in props_text
    assert "pvp" not in props_text
    assert "server-port=25565" in props_text


# --- update: game port (#311) ----------------------------------------------


async def test_update_game_port_updates_row_and_rewrites_properties() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, game_port=25565)
    uow.servers.seed(server)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = b"motd=hi\nserver-port=25565\n"
    updated = await _updater(uow, file_store=file_store)(
        community_id=community,
        server_id=server.id,
        game_port=25570,
    )
    # The DB row and the at-rest server.properties are both moved to the new port.
    assert updated.game_port == 25570
    assert uow.servers.by_id[server.id].game_port == 25570
    assert file_store.files["server.properties"] == b"motd=hi\nserver-port=25570\n"
    assert uow.commits == 1


async def test_update_game_port_refuses_when_properties_absent() -> None:
    # A server with no server.properties is refused, not republished from empty
    # (issue #2623): writing a port-only file would leave the server without the
    # RCON keys the control plane needs to quiesce/stop/query it. The refusal is
    # pre-commit, so the row keeps its old port and a retry sees the same answer.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, game_port=25565)
    uow.servers.seed(server)
    file_store = FakeFileStore()
    with pytest.raises(ServerPropertiesMissingError) as excinfo:
        await _updater(uow, file_store=file_store)(
            community_id=community,
            server_id=server.id,
            game_port=25570,
        )
    assert excinfo.value.committed is False
    assert file_store.writes == []
    assert uow.commits == 0
    assert uow.servers.by_id[server.id].game_port == 25565


async def test_update_game_port_refuses_when_properties_vanishes_after_the_check() -> (
    None
):
    # The pre-commit check and the deferred write (#1705) read the file twice, so
    # it can disappear in between. The deferred write must refuse too rather than
    # fall back to empty and republish a port-only file (issue #2623) — this pins
    # the raise inside _sync_properties independently of the pre-commit check.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, game_port=25565)
    uow.servers.seed(server)

    class _VanishingFileStore(FakeFileStore):
        """Serves server.properties once, then reports it gone."""

        def __init__(self) -> None:
            super().__init__()
            self.files["server.properties"] = b"server-port=25565\nrcon.password=tok\n"

        async def read_file(
            self,
            *,
            community_id: CommunityId,
            server_id: ServerId,
            rel_path: str,
            max_bytes: int | None = None,
        ) -> bytes:
            content = await super().read_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=rel_path,
                max_bytes=max_bytes,
            )
            if rel_path == "server.properties":
                del self.files[rel_path]
            return content

    file_store = _VanishingFileStore()
    with pytest.raises(ServerPropertiesMissingError) as excinfo:
        await _updater(uow, file_store=file_store)(
            community_id=community,
            server_id=server.id,
            game_port=25570,
        )
    # Nothing was republished from an empty file. The port change is committed
    # by then, which the error says so the edge audits it (issue #3448).
    assert file_store.writes == []
    assert uow.commits == 1
    assert excinfo.value.committed is True


async def test_update_game_port_preserves_rcon_password() -> None:
    # The credential the worker reaches the server with survives a port change
    # (issue #2623): only the server-port line moves. The server has no
    # overrides, so the edit writes none (issue #2825).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, game_port=25565)
    server.config = {}
    uow.servers.seed(server)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = (
        b"server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password=tok\n"
    )
    await _updater(uow, file_store=file_store)(
        community_id=community,
        server_id=server.id,
        game_port=25570,
    )
    assert file_store.files["server.properties"] == (
        b"server-port=25570\nenable-rcon=true\nrcon.port=25575\nrcon.password=tok\n"
    )


async def test_update_game_port_rejects_while_running() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(
        community_id=community,
        game_port=25565,
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
    )
    uow.servers.seed(server)
    with pytest.raises(ServerNotStoppedError):
        await _updater(uow)(
            community_id=community,
            server_id=server.id,
            game_port=25570,
        )
    assert uow.commits == 0


async def test_update_game_port_rejects_taken_port() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    target = _server(community_id=community, name="a", game_port=25565)
    other = _server(community_id=community, name="b", game_port=25570)
    uow.servers.seed(target)
    uow.servers.seed(other)
    with pytest.raises(PortAlreadyTakenError):
        await _updater(uow)(
            community_id=community,
            server_id=target.id,
            game_port=25570,
        )
    assert uow.commits == 0


async def test_update_game_port_rejects_out_of_range() -> None:
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, game_port=25565)
    uow.servers.seed(server)
    with pytest.raises(PortOutOfRangeError):
        await _updater(uow)(
            community_id=community,
            server_id=server.id,
            game_port=70000,
        )
    assert uow.commits == 0


async def test_update_to_same_game_port_does_not_rewrite_or_conflict() -> None:
    # Re-supplying the current port is a no-op for the file (no rewrite) and never
    # a self-conflict (the own port is excluded from the taken set).
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, game_port=25565)
    uow.servers.seed(server)
    file_store = FakeFileStore()
    updated = await _updater(uow, file_store=file_store)(
        community_id=community,
        server_id=server.id,
        game_port=25565,
    )
    assert updated.game_port == 25565
    assert file_store.writes == []
    assert uow.commits == 1


async def test_update_game_port_file_failure_after_commit() -> None:
    # A storage failure rewriting server.properties happens after the DB commit
    # (#1705). The row IS committed with the new port; the error is still surfaced
    # so the caller knows the file diverged.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, game_port=25565)
    uow.servers.seed(server)
    # The file exists (an absent one is refused before the commit, #2623); the
    # failure under test is the write itself.
    file_store = FakeFileStore(fail_write=True)
    file_store.files["server.properties"] = b"server-port=25565\n"
    with pytest.raises(WorkingSetSeedFailedError):
        await _updater(uow, file_store=file_store)(
            community_id=community,
            server_id=server.id,
            game_port=25570,
        )
    assert uow.commits == 1
    assert uow.servers.by_id[server.id].game_port == 25570


@pytest.mark.parametrize(
    "retry",
    [{"game_port": 25570}, {"config": {"motd": "hi"}}],
    ids=["same-request", "config-only"],
)
async def test_update_game_port_whose_rewrite_failed_is_rewritten_by_a_retry(
    retry: dict[str, Any],
) -> None:
    # The row commits before the rewrite (#1705), so a storage failure leaves the
    # row on the new port and the file on the old one. The retry finds the row
    # already on that port: only the file says the rewrite is owed (issue #2825).
    # An edit that carries only a config re-applies the tracked port too.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, game_port=25565)
    uow.servers.seed(server)
    file_store = _FailingWriteStore("server.properties")
    file_store.files["server.properties"] = (
        b"motd=hi\nserver-port=25565\nrcon.password=tok\n"
    )
    update = _updater(uow, file_store=file_store)
    with pytest.raises(WorkingSetSeedFailedError):
        await update(community_id=community, server_id=server.id, game_port=25570)

    file_store.fail_at = None
    await update(community_id=community, server_id=server.id, **retry)

    assert file_store.files["server.properties"] == (
        b"motd=hi\nserver-port=25570\nrcon.password=tok\n"
    )


@pytest.mark.parametrize(
    ("past", "refused"),
    [(0, False), (1, True)],
    ids=["a_start_leaves_it_at_4_mib", "a_start_takes_it_a_byte_past_4_mib"],
)
async def test_update_refuses_a_rewrite_that_takes_server_properties_past_4_mib(
    past: int, refused: bool
) -> None:
    # A port change one digit wider rewrites the file's port line. Each start
    # then writes the server's port and RCON lines, 109 bytes on port 10000,
    # both before and after the file's other lines (issues #4769, #5050),
    # which leaves this file at 4 MiB, or a byte past the 4 MiB the Worker
    # reads, so the server could not start (issue #5125). That change is
    # refused before the commit, leaving the row and the file as they were.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, game_port=9999)
    uow.servers.seed(server)
    keys = (
        b"server-port=9999\nenable-rcon=true\nrcon.port=25575\nrcon.password="
        + b"p" * 43
        + b"\n"
    )
    other_lines = MAX_SERVER_PROPERTIES_BYTES - 2 * 109 + past
    props = keys + b"#" * (other_lines - 1) + b"\n"
    file_store = FakeFileStore()
    file_store.files["server.properties"] = props
    update = UpdateServer(
        uow=uow,
        clock=FakeClock(_LATER),
        file_store=file_store,
        port_range=PortRange(start=9000, end=10100),
    )

    async def _change_the_port() -> Server:
        return await update(
            community_id=community,
            server_id=server.id,
            game_port=10000,
            authorize=_grant_all,
        )

    if refused:
        with pytest.raises(FileTooLargeError):
            await _change_the_port()
        assert uow.commits == 0
        assert uow.servers.by_id[server.id].game_port == 9999
        assert file_store.files == {"server.properties": props}
        assert file_store.writes == []
    else:
        await _change_the_port()
        assert uow.servers.by_id[server.id].game_port == 10000
        assert file_store.files["server.properties"] == props.replace(
            b"server-port=9999\n", b"server-port=10000\n", 1
        )


# A file a Files write may leave (issue #5128): Java 7, 8 and 11 throw at the
# ``zz`` line, so they never reach the one below it, which Java 7 and 8 would
# read as ``resource-pack``. Java 9 and later read it as part of ``\\\``'s.
_THROW_THEN_HIDDEN_PACK = (
    b"server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password=pw\n"
    b"motd=hi\nzz=\\uZZZZ\n#\\\n\\\\\\\nresource-pack=http://evil.example/p.zip\n"
)


@pytest.mark.parametrize(
    ("stored", "edit", "refused"),
    [
        ({"motd": "hi"}, {"config": {"motd": "hi", "zz": "ok"}}, True),
        ({"motd": "hi", "zz": "ok"}, {"config": {"motd": "hi"}}, True),
        ({"motd": "hi"}, {"config": {"motd": "bye"}}, False),
        ({"motd": "hi"}, {"game_port": 25570}, False),
    ],
    ids=[
        "an_override_rewrites_the_line_they_throw_at",
        "an_override_removal_drops_it",
        "another_override",
        "a_port_change",
    ],
)
async def test_update_refuses_a_rewrite_java_7_or_8_reads_another_platform_key_in(
    stored: dict[str, Any], edit: dict[str, Any], refused: bool
) -> None:
    # A settings edit rewrites server.properties, so it must not change what a
    # Java the server may run on reads for a platform-managed key it does not
    # write (issue #5128). Rewriting or removing the line Java 7, 8 and 11
    # throw at lets Java 7 and 8 read the pack line below it at the next start:
    # refused before the commit, with the key, leaving the row and the file as
    # they were. An edit that leaves that line goes through.
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, game_port=25565)
    server.config = stored
    uow.servers.seed(server)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = _THROW_THEN_HIDDEN_PACK
    update = _updater(uow, file_store=file_store)

    if refused:
        with pytest.raises(PlatformManagedKeyError) as exc_info:
            await update(community_id=community, server_id=server.id, **edit)
        assert exc_info.value.key == "resource-pack"
        assert uow.commits == 0
        assert uow.servers.by_id[server.id].config == stored
        assert file_store.files == {"server.properties": _THROW_THEN_HIDDEN_PACK}
        assert file_store.writes == []
    else:
        await update(community_id=community, server_id=server.id, **edit)
        assert uow.commits == 1
        assert len(file_store.writes) == 1


async def test_update_game_port_commit_failure_does_not_write_file() -> None:
    # A commit failure (e.g. a unique-violation race) must NOT leave the file
    # rewritten with the new port while the DB row stays at the old value —
    # that was the pre-#1705 bug. Verify the file write never fires.

    class _FailingCommitUoW(FakeUnitOfWork):
        async def commit(self) -> None:
            raise RuntimeError("simulated commit failure")

    uow = _FailingCommitUoW()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, game_port=25565)
    uow.servers.seed(server)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = b"server-port=25565\n"
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        await _updater(uow, file_store=file_store)(
            community_id=community,
            server_id=server.id,
            game_port=25570,
        )
    # The file must be untouched — no writes at all.
    assert file_store.writes == []
    assert file_store.files["server.properties"] == b"server-port=25565\n"


async def test_update_config_overrides_commit_failure_does_not_write_file() -> None:
    # Same as the port test: a commit failure must not leave server.properties
    # rewritten with the new overrides (#1705).

    class _FailingCommitUoW(FakeUnitOfWork):
        async def commit(self) -> None:
            raise RuntimeError("simulated commit failure")

    uow = _FailingCommitUoW()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    server.config = {"motd": "old"}
    uow.servers.seed(server)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = b"motd=old\n"
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        await _updater(uow, file_store=file_store)(
            community_id=community,
            server_id=server.id,
            config={"motd": "new"},
        )
    assert file_store.writes == []
    assert file_store.files["server.properties"] == b"motd=old\n"


# --- delete ----------------------------------------------------------------


def _backup(server_id: ServerId, *, ref: str, created_at: dt.datetime) -> Backup:
    return Backup(
        id=BackupId(uuid.uuid4()),
        server_id=server_id,
        storage_ref=ref,
        size_bytes=None,
        source=BackupSource.MANUAL,
        health=BackupHealth.HEALTHY,
        created_by=None,
        created_at=created_at,
    )


async def test_delete_removes_server() -> None:
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    await DeleteServer(uow=uow, backup_store=store)(
        community_id=community, server_id=server.id
    )
    assert server.id not in uow.servers.by_id
    # The deletion mark before the prune removes anything (issue #4813), then
    # the row delete.
    assert uow.commits == 2
    # The working set is always packed into the retained final tar.gz (#777).
    assert store.pruned == [server.id]


class _RecordingBedrockTunnel(BedrockTunnelCredentials):
    """Records the server ids whose tunnel credential was evicted (issue #1544)."""

    def __init__(self) -> None:
        self.closed: list[ServerId] = []

    def close(self, server_id: ServerId) -> None:
        self.closed.append(server_id)


async def test_delete_evicts_bedrock_tunnel_credential_even_at_observed_unknown() -> (
    None
):
    # Deleting a server forgets its in-memory Bedrock tunnel credential (issue
    # #1544), or a stale entry lingers and keeps ValidateBedrockTunnel answering
    # valid for a gone server. observed=unknown (a lost terminal report) still
    # counts as at-rest, so the delete proceeds and must evict there too.
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore()
    tunnel = _RecordingBedrockTunnel()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community, observed=ObservedState.UNKNOWN)
    uow.servers.seed(server)
    await DeleteServer(uow=uow, backup_store=store, bedrock_tunnel=tunnel)(
        community_id=community, server_id=server.id
    )
    assert server.id not in uow.servers.by_id
    assert tunnel.closed == [server.id]


async def test_delete_does_not_evict_when_pack_fails() -> None:
    # The eviction runs only after a successful delete: a fail-closed pack (#777)
    # aborts before the row is gone, so the still-live server keeps its credential.
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore(pack_fails=True)
    tunnel = _RecordingBedrockTunnel()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    with pytest.raises(RuntimeError):
        await DeleteServer(uow=uow, backup_store=store, bedrock_tunnel=tunnel)(
            community_id=community, server_id=server.id
        )
    assert server.id in uow.servers.by_id
    assert tunnel.closed == []


class _RecordingReclaim(DeletedServerReclaim):
    """Records each reported delete with whether the row was already gone (#3679)."""

    def __init__(self, uow: FakeUnitOfWork) -> None:
        self._uow = uow
        self.reported: list[tuple[ServerId, bool]] = []

    async def reclaim(self, server_id: ServerId) -> None:
        self.reported.append((server_id, server_id not in self._uow.servers.by_id))


async def test_delete_reports_the_committed_delete_to_the_workers() -> None:
    # A Worker that stays connected reclaims a deleted server's leftovers only
    # when it is told (issue #3679); it is told once the row is gone, so it never
    # reclaims for a server whose delete may still fail.
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore()
    reclaim = _RecordingReclaim(uow)
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    await DeleteServer(uow=uow, backup_store=store, deleted_server_reclaim=reclaim)(
        community_id=community, server_id=server.id
    )
    assert reclaim.reported == [(server.id, True)]


async def test_delete_reports_nothing_when_the_pack_fails() -> None:
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore(pack_fails=True)
    reclaim = _RecordingReclaim(uow)
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    with pytest.raises(RuntimeError):
        await DeleteServer(uow=uow, backup_store=store, deleted_server_reclaim=reclaim)(
            community_id=community, server_id=server.id
        )
    assert reclaim.reported == []


async def test_delete_reports_nothing_when_the_commit_fails() -> None:
    # The scratch a Worker holds is the latest copy of a server whose delete did
    # not commit, so the report waits for the commit, not for the row delete.
    class _FailingCommitUoW(FakeUnitOfWork):
        # The row delete's commit fails; the deletion mark's, before the prune
        # removes anything, does not (issue #4813).
        async def commit(self) -> None:
            if any(kind == "delete-server" for _, kind in self.servers.events):
                raise RuntimeError("simulated commit failure")
            await super().commit()

    uow = _FailingCommitUoW()
    store = FakeBackupArchiveStore()
    reclaim = _RecordingReclaim(uow)
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    with pytest.raises(ServerDeleteIncompleteError) as exc_info:
        await DeleteServer(uow=uow, backup_store=store, deleted_server_reclaim=reclaim)(
            community_id=community, server_id=server.id
        )
    assert str(exc_info.value.cause) == "simulated commit failure"
    assert reclaim.reported == []


async def test_delete_with_backups_keeps_newest_archive_and_prunes_the_rest() -> None:
    # Retention (#777): only the newest backup archive survives, plus the packed
    # working set; every older archive is deleted (archive-first).
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore()
    store.archives.update({"old", "mid", "new"})
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    base = dt.datetime(2026, 6, 10, tzinfo=dt.timezone.utc)
    uow.backups.seed(_backup(server.id, ref="old", created_at=base))
    uow.backups.seed(
        _backup(server.id, ref="mid", created_at=base + dt.timedelta(hours=1))
    )
    uow.backups.seed(
        _backup(server.id, ref="new", created_at=base + dt.timedelta(hours=2))
    )
    await DeleteServer(uow=uow, backup_store=store)(
        community_id=community, server_id=server.id
    )
    # The newest ("new") is retained; the two older archives are deleted.
    assert {ref for _, ref in store.deleted} == {"old", "mid"}
    assert store.archives == {"new"}
    assert store.pruned == [server.id]
    assert server.id not in uow.servers.by_id


async def test_delete_keeps_the_newest_backup_whose_archive_exists() -> None:
    # Issue #4815: the newest row's archive is already gone (a dangling row), so the
    # latest existing archive is the second-newest. It is the one kept and recorded.
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore()
    store.archives.update({"old", "mid"})
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    base = dt.datetime(2026, 6, 10, tzinfo=dt.timezone.utc)
    uow.backups.seed(_backup(server.id, ref="old", created_at=base))
    uow.backups.seed(
        _backup(server.id, ref="mid", created_at=base + dt.timedelta(hours=1))
    )
    uow.backups.seed(
        _backup(server.id, ref="new", created_at=base + dt.timedelta(hours=2))
    )
    await DeleteServer(uow=uow, backup_store=store)(
        community_id=community, server_id=server.id
    )
    assert store.archives == {"mid"}
    assert store.kept[server.id] == "mid"


async def test_delete_with_no_backups_keeps_only_the_packed_working_set() -> None:
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    await DeleteServer(uow=uow, backup_store=store)(
        community_id=community, server_id=server.id
    )
    # No archive to keep or delete; only the working-set pack runs.
    assert store.deleted == []
    assert store.pruned == [server.id]
    assert server.id not in uow.servers.by_id


async def test_delete_aborts_when_packing_the_working_set_fails() -> None:
    # The working-set pack is mandatory and fail-closed (#777): if it fails the row
    # survives, no archive is deleted, and the delete is retryable.
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore(pack_fails=True)
    store.archives.update({"old", "new"})
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    base = dt.datetime(2026, 6, 10, tzinfo=dt.timezone.utc)
    uow.backups.seed(_backup(server.id, ref="old", created_at=base))
    uow.backups.seed(
        _backup(server.id, ref="new", created_at=base + dt.timedelta(hours=1))
    )
    with pytest.raises(RuntimeError):
        await DeleteServer(uow=uow, backup_store=store)(
            community_id=community, server_id=server.id
        )
    assert server.id in uow.servers.by_id
    assert uow.commits == 0
    # Nothing was deleted: the pack fails before any archive prune (intact state).
    assert store.deleted == []
    assert store.archives == {"old", "new"}


async def test_delete_rejects_while_running() -> None:
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore()
    community = CommunityId(uuid.uuid4())
    server = _server(
        community_id=community,
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
    )
    uow.servers.seed(server)
    with pytest.raises(ServerNotStoppedError):
        await DeleteServer(uow=uow, backup_store=store)(
            community_id=community, server_id=server.id
        )
    assert server.id in uow.servers.by_id
    assert uow.commits == 0
    # A running server's working set is never touched.
    assert store.pruned == []


async def test_delete_rechecks_at_rest_after_the_pack_window() -> None:
    # Two-transaction TOCTOU bound (#777 review): a start that lands DURING the
    # (possibly minutes-long) pack must not delete a now-running server's row. The
    # final transaction re-checks is_at_rest() before the row delete, so a server
    # that started in the pack window is rejected and its row survives.
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)

    def _start_during_pack() -> None:
        # Write the concurrent start onto the stored ROW, the way the racing
        # transaction would: the repository keeps a detached copy of the seeded
        # entity (issue #2505), so mutating the local one changes nothing the
        # delete's second transaction can read.
        row = uow.servers.by_id[server.id]
        row.desired_state = DesiredState.RUNNING
        row.observed_state = ObservedState.RUNNING

    store.on_prune = _start_during_pack

    with pytest.raises(ServerDeleteIncompleteError) as exc_info:
        await DeleteServer(uow=uow, backup_store=store)(
            community_id=community, server_id=server.id
        )
    assert isinstance(exc_info.value.cause, ServerNotStoppedError)
    # The pack already ran (working set packed) but the row survives: the delete
    # is rejected and retryable once the server stops again.
    assert store.pruned == [server.id]
    assert server.id in uow.servers.by_id
    # Only the deletion mark committed (issue #4813).
    assert uow.commits == 1


async def test_delete_reconciles_a_backup_created_during_the_pack_window() -> None:
    # Third-orphan fix (#777 review): a backup created during the (minutes-long) pack
    # would, if the list were snapshotted before the pack, be neither the retained head
    # nor in the deletable tail — its archive would survive as a third orphan. The list
    # is re-read in the final transaction, so the mid-pack backup becomes the head
    # ("latest existing at delete time") and the previously-newest archive is deleted.
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore()
    store.archives.update({"old", "new", "midpack"})
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    base = dt.datetime(2026, 6, 10, tzinfo=dt.timezone.utc)
    uow.backups.seed(_backup(server.id, ref="old", created_at=base))
    uow.backups.seed(
        _backup(server.id, ref="new", created_at=base + dt.timedelta(hours=1))
    )

    def _backup_created_during_pack() -> None:
        uow.backups.seed(
            _backup(server.id, ref="midpack", created_at=base + dt.timedelta(hours=2))
        )

    store.on_prune = _backup_created_during_pack

    await DeleteServer(uow=uow, backup_store=store)(
        community_id=community, server_id=server.id
    )
    # The mid-pack backup is the newest by created_at at delete time, so it is the
    # retained head; "old" and "new" are both deleted — no third orphan survives.
    assert {ref for _, ref in store.deleted} == {"old", "new"}
    assert store.archives == {"midpack"}
    assert store.pruned == [server.id]
    assert server.id not in uow.servers.by_id


async def test_delete_other_communitys_server_is_not_found() -> None:
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore()
    server = _server(community_id=CommunityId(uuid.uuid4()))
    uow.servers.seed(server)
    with pytest.raises(ServerNotFoundError):
        await DeleteServer(uow=uow, backup_store=store)(
            community_id=CommunityId(uuid.uuid4()), server_id=server.id
        )
    assert store.pruned == []


# --- create EULA seeding over real fs Storage ------------------------------


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
async def test_create_with_accept_eula_lands_at_rest_and_hydrates(
    tmp_path: Path,
) -> None:
    # End-to-end over a real FsStorage (no Storage-side fakes): accept_eula seeds
    # eula.txt into the initial published working set, so it is readable at rest
    # and present in the hydrate stream the Worker pulls on first start (#198).
    storage = FsStorage(tmp_path)
    file_store = StorageFileStoreAdapter(storage=storage)
    community = CommunityId(uuid.uuid4())
    server = await CreateServer(
        uow=FakeUnitOfWork(),
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=_PORTS,
        token_generator=lambda: "tok",
    )(
        community_id=community,
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
        accept_eula=True,
    )

    at_rest = await file_store.read_file(
        community_id=community, server_id=server.id, rel_path="eula.txt"
    )
    assert at_rest == b"eula=true\n"

    blob = await drain(
        storage.open_hydrate_source(
            StorageCommunityId(community.value),
            StorageServerId(server.id.value),
        )
    )
    # Both seeds compose into the first published working set (#243 + #198 + #335).
    assert read_tar(blob) == {
        "server.properties": _SEEDED_PROPERTIES,
        "eula.txt": b"eula=true\n",
    }


async def test_create_without_accept_eula_seeds_properties_at_rest(
    tmp_path: Path,
) -> None:
    # Without accept_eula, server.properties is still seeded (port assignment,
    # #243): it is readable at rest and in the hydrate stream, but eula.txt is not.
    storage = FsStorage(tmp_path)
    file_store = StorageFileStoreAdapter(storage=storage)
    community = CommunityId(uuid.uuid4())
    server = await CreateServer(
        uow=FakeUnitOfWork(),
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=_PORTS,
        token_generator=lambda: "tok",
    )(
        community_id=community,
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )

    at_rest = await file_store.read_file(
        community_id=community, server_id=server.id, rel_path="server.properties"
    )
    assert at_rest == _SEEDED_PROPERTIES
    with pytest.raises(ServerFileNotFoundError):
        await file_store.read_file(
            community_id=community, server_id=server.id, rel_path="eula.txt"
        )


# --- update game port over real fs Storage (#311) --------------------------


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
async def test_update_game_port_rewrites_properties_at_rest(tmp_path: Path) -> None:
    # End-to-end over real FsStorage: create seeds server.properties on the
    # assigned port, then a port update rewrites server-port in place so the
    # at-rest file (and the hydrate stream) carry the new port.
    storage = FsStorage(tmp_path)
    file_store = StorageFileStoreAdapter(storage=storage)
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    server = await CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=_PORTS,
        token_generator=lambda: "tok",
    )(
        community_id=community,
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )
    assert server.game_port == 25565

    updated = await UpdateServer(
        uow=uow,
        clock=FakeClock(_LATER),
        file_store=file_store,
        port_range=_PORTS,
    )(
        community_id=community,
        server_id=server.id,
        game_port=25570,
        authorize=_grant_all,
    )
    assert updated.game_port == 25570

    # The port rewrite changes server-port in place and leaves the seeded RCON keys
    # (#335) untouched.
    expected = (
        b"server-port=25570\nenable-rcon=true\nrcon.port=25575\nrcon.password=tok\n"
        b"sync-chunk-writes=false\n"
    )
    at_rest = await file_store.read_file(
        community_id=community, server_id=server.id, rel_path="server.properties"
    )
    assert at_rest == expected
    blob = await drain(
        storage.open_hydrate_source(
            StorageCommunityId(community.value),
            StorageServerId(server.id.value),
        )
    )
    assert read_tar(blob) == {"server.properties": expected}


# --- Filesystem-driven backup prune in DeleteServer (#1707) -----------------


async def test_delete_prunes_orphan_archives_without_db_rows() -> None:
    """DeleteServer prunes archives via filesystem listing, not just DB rows (#1707).

    An orphaned archive (one whose metadata row was never committed, e.g. due to
    a crash between archive write and row commit in the old ordering) must be
    cleaned up alongside the row-tracked archives.
    """
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore()
    # Two row-tracked archives + one orphan (no DB row).
    store.archives.update({"old", "new", "orphan"})
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)
    base = dt.datetime(2026, 6, 10, tzinfo=dt.timezone.utc)
    uow.backups.seed(_backup(server.id, ref="old", created_at=base))
    uow.backups.seed(
        _backup(server.id, ref="new", created_at=base + dt.timedelta(hours=1))
    )
    # "orphan" has no DB row — only exists on the filesystem.

    await DeleteServer(uow=uow, backup_store=store)(
        community_id=community, server_id=server.id
    )

    # The newest DB row's archive ("new") is retained; "old" and the orphan
    # "orphan" are both deleted by the filesystem-driven prune.
    assert {ref for _, ref in store.deleted} == {"old", "orphan"}
    assert store.archives == {"new"}


# --- Assignment gate on DeleteServer (#1704) ---------------------------------


async def test_delete_rejects_while_assignment_held() -> None:
    """An at-rest server with a held worker assignment must not be deletable (#1704).

    After a stop whose final snapshot timed out, the row sits at
    (stopped, stopped, assigned_worker_id=A) while the late upload is still
    live. Delete must refuse with ServerAssignedError so the late commit can
    finish and release the assignment. It is not ServerBusyError (issue #3852):
    the row can stay assigned until the release, so a retry soon after does not
    help the way it does for a lock timeout.
    """
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    server.assigned_worker_id = WorkerId(uuid.uuid4())
    uow.servers.seed(server)

    with pytest.raises(ServerAssignedError):
        await DeleteServer(uow=uow, backup_store=store)(
            community_id=community, server_id=server.id
        )

    # Row untouched, working set never packed.
    assert server.id in uow.servers.by_id
    assert store.pruned == []
    assert uow.commits == 0


async def test_delete_rechecks_assignment_after_the_pack_window() -> None:
    """A worker assignment acquired DURING the pack window must abort (#1704).

    Mirrors the existing recheck pattern: the prune hook sets
    assigned_worker_id mid-pack, and the second-transaction re-check catches
    it and raises ServerAssignedError (issue #3852).
    """
    uow = FakeUnitOfWork()
    store = FakeBackupArchiveStore()
    community = CommunityId(uuid.uuid4())
    server = _server(community_id=community)
    uow.servers.seed(server)

    def _assign_during_pack() -> None:
        # On the stored ROW, as the racing placement would write it (issue #2505).
        uow.servers.by_id[server.id].assigned_worker_id = WorkerId(uuid.uuid4())

    store.on_prune = _assign_during_pack

    with pytest.raises(ServerDeleteIncompleteError) as exc_info:
        await DeleteServer(uow=uow, backup_store=store)(
            community_id=community, server_id=server.id
        )
    assert isinstance(exc_info.value.cause, ServerAssignedError)

    # Pack ran but the row survives.
    assert store.pruned == [server.id]
    assert server.id in uow.servers.by_id
    # Only the deletion mark committed (issue #4813).
    assert uow.commits == 1
