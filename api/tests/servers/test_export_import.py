"""Use-case tests for whole-server ZIP export / import.

Exercises :mod:`servers.application.export_import` against the servers fakes (no DB)
and, where the store's own path handling matters, against real Storage.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import errno
import hashlib
import io
import json
import logging
import random
import struct
import threading
import tracemalloc
import uuid
import warnings
import zipfile
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any, BinaryIO

import pytest

from mc_server_dashboard_api.servers.adapters.cronsim_next_run_calculator import (
    CronsimNextRunCalculator,
)
from mc_server_dashboard_api.servers.adapters.file_store import StorageFileStoreAdapter
from mc_server_dashboard_api.servers.application import export_import, files
from mc_server_dashboard_api.servers.application.export_import import (
    EXPORT_FORMAT_VERSION,
    EXPORT_METADATA_FILENAME,
    ExportServer,
    ImportServer,
    ResolveServerExport,
)
from mc_server_dashboard_api.servers.application.files import (
    MAX_EDIT_BYTES,
    _archive_entries,
)
from mc_server_dashboard_api.servers.application.lifecycle import StartServer
from mc_server_dashboard_api.servers.application.manage_server import (
    CreateServer,
    UpdateServer,
)
from mc_server_dashboard_api.servers.application.plugins import (
    InstallPlugin,
    TogglePlugin,
)
from mc_server_dashboard_api.servers.domain.config_bounds import (
    MAX_CONFIG_BYTES,
    ConfigTooLargeError,
)
from mc_server_dashboard_api.servers.domain.display_name import checked_display_name
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CreationWithoutBedrockPortError,
    ExportTooLargeError,
    ExportTooManyFilesError,
    FileTooLargeError,
    ImportSourceError,
    InvalidExportMetadataError,
    InvalidFilePathError,
    InvalidServerNameError,
    LifecycleLockLostError,
    PortAlreadyTakenError,
    ServerAssignedError,
    ServerCreationIncompleteError,
    ServerFilesUnsettledError,
    UnnamableImportMemberError,
    UnreadableArchiveError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileStore, VersionOrigin
from mc_server_dashboard_api.servers.domain.memory_limit import (
    MEMORY_LIMIT_CEILING_MB,
    MEMORY_LIMIT_CONFIG_KEY,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    LoaderType,
    PluginId,
    PluginSource,
    ServerPlugin,
)
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.schedule import (
    MAX_CRON_LENGTH,
    Cadence,
    Schedule,
    ScheduleAction,
    ScheduleId,
    WarningStep,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from tests.servers.executor_starvation import (
    IN_FLIGHT,
    InFlight,
    assert_default_executor_free,
)
from tests.servers.fakes import (
    FakeClock,
    FakeControlPlane,
    FakeFileStore,
    FakeJarProvisioner,
    FakeLifecycleLock,
    FakePluginCacheStore,
    FakeServerRepository,
    FakeStoreGenerationReader,
    FakeUnitOfWork,
    FakeVersionValidator,
)
from tests.servers.streamed_upload import FaultingSpool, ThreadRecordingSpool
from tests.servers.test_files import (
    _INFLATING_METHODS,
    _compressed_zip,
    _with_a_damaged_member,
    _with_its_last_member_encrypted,
    _zeros_zip,
)
from tests.servers.test_plugin_manifest import (
    _ISSUE_5020_SERVERS,
    _fabric_jar_filled_by_its_id,
    _issue_5020_jars,
)
from tests.storage.fake_s3 import FakeS3Store, fake_s3_factory

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)
_PORT_RANGE = PortRange(start=25565, end=25600)
_BEDROCK_RANGE = PortRange(start=19132, end=19141)


def _server(
    *,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    server_type: ServerType = ServerType.VANILLA,
) -> Server:
    return Server(
        id=ServerId(server_id),
        community_id=CommunityId(community_id),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=server_type,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=_NOW,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
        game_port=25565,
    )


def _create_server(
    uow: FakeUnitOfWork,
    store: FileStore,
    port_range: PortRange = _PORT_RANGE,
) -> CreateServer:
    return CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=store,
        port_range=port_range,
    )


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w") as zf:
        for name, content in members.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _metadata(
    *, server_type: str = "vanilla", mc_version: str = "1.21.1", **overrides: object
) -> bytes:
    body: dict[str, object] = {
        "format": EXPORT_FORMAT_VERSION,
        "name": "exported-name",
        "mc_edition": "java",
        "mc_version": mc_version,
        "server_type": server_type,
        "exported_at": _NOW.isoformat(),
    }
    body.update(overrides)
    return json.dumps(body).encode("utf-8")


def _parse_properties(content: bytes) -> dict[str, str]:
    return dict(
        line.split("=", 1)
        for line in content.decode().splitlines()
        if "=" in line and not line.startswith("#")
    )


async def _drain(stream: AsyncIterator[bytes]) -> bytes:
    out = bytearray()
    async for chunk in stream:
        out += chunk
    return bytes(out)


async def test_export_streams_working_set_plus_metadata() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    store = FakeFileStore()
    store.files["server.properties"] = b"motd=hi"
    store.files["world/level.dat"] = b"\x00\x01"
    use_case = ExportServer(uow=uow, clock=FakeClock(_NOW), file_store=store)

    export = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    data = await _drain(export.stream)

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = set(zf.namelist())
        assert "server.properties" in names
        assert "world/level.dat" in names
        assert EXPORT_METADATA_FILENAME in names
        meta = json.loads(zf.read(EXPORT_METADATA_FILENAME))
    assert meta["format"] == EXPORT_FORMAT_VERSION
    assert meta["server_type"] == "vanilla"
    assert meta["mc_version"] == "1.21.1"
    # The canonical RFC 3339 ``Z`` form, not the ``+00:00`` offset that
    # ``datetime.isoformat()`` emits for UTC.
    assert meta["exported_at"] == "2026-06-04T12:00:00Z"


async def test_export_running_is_unsettled() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    running = _server(community_id=community, server_id=server_id)
    running.desired_state = DesiredState.RUNNING
    running.observed_state = ObservedState.RUNNING
    from mc_server_dashboard_api.servers.domain.value_objects import WorkerId

    running.assigned_worker_id = WorkerId(worker)
    uow.servers.seed(running)
    use_case = ExportServer(uow=uow, clock=FakeClock(_NOW), file_store=FakeFileStore())

    with pytest.raises(ServerFilesUnsettledError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )


@pytest.mark.parametrize(
    "observed", [ObservedState.STOPPED, ObservedState.CRASHED, ObservedState.UNKNOWN]
)
@pytest.mark.parametrize("door", ["export", "resolve"])
async def test_export_refuses_a_server_a_worker_still_holds(
    door: str, observed: ObservedState
) -> None:
    # A stop holds its Worker until the final snapshot settles: an export of ``current``
    # in that window would lack the snapshot still in flight. The download grant's
    # pre-flight answers what the export would.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    held = _server(community_id=community, server_id=server_id)
    held.observed_state = observed
    held.assigned_worker_id = WorkerId(uuid.uuid4())
    uow.servers.seed(held)
    store = FakeFileStore()
    store.files["world/level.dat"] = b"w"

    with pytest.raises(ServerAssignedError):
        if door == "export":
            await ExportServer(uow=uow, clock=FakeClock(_NOW), file_store=store)(
                community_id=CommunityId(community), server_id=ServerId(server_id)
            )
        else:
            await ResolveServerExport(uow=uow, clock=FakeClock(_NOW), file_store=store)(
                community_id=CommunityId(community), server_id=ServerId(server_id)
            )


async def test_export_then_import_round_trips_files_and_metadata() -> None:
    community = uuid.uuid4()
    src_id = uuid.uuid4()

    src_uow = FakeUnitOfWork()
    src_uow.servers.seed(_server(community_id=community, server_id=src_id))
    src_store = FakeFileStore()
    src_store.files["server.properties"] = b"motd=hi"
    src_store.files["world/level.dat"] = b"\x00\x01\x02"
    export = ExportServer(uow=src_uow, clock=FakeClock(_NOW), file_store=src_store)
    archive = await _drain(
        (
            await export(
                community_id=CommunityId(community), server_id=ServerId(src_id)
            )
        ).stream
    )

    dst_uow = FakeUnitOfWork()
    dst_store = FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )

    # The metadata-driven fields match the source; the name comes from the request.
    assert server.name.value == "imported"
    assert server.mc_version == "1.21.1"
    assert server.server_type is ServerType.VANILLA
    assert server.game_port is not None
    # The working set is published identically except that import enforces the RCON keys
    # on server.properties; the metadata file is excluded.
    props = dst_store.files["server.properties"].decode()
    assert "motd=hi" in props
    assert "enable-rcon=true" in props
    assert "rcon.port=25575" in props
    assert dst_store.files["world/level.dat"] == b"\x00\x01\x02"
    assert EXPORT_METADATA_FILENAME not in dst_store.files


async def _import_descriptor(
    metadata: bytes,
    *,
    calculator: CronsimNextRunCalculator | None = None,
    **create_fields: Any,
) -> tuple[Server | None, FakeUnitOfWork]:
    """Import an archive of ``metadata`` alone, ``create_fields`` set on its
    :class:`CreateServer`: the server, or ``None`` when the import refuses it as
    :class:`InvalidExportMetadataError`."""

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=replace(_create_server(dst_uow, dst_store), **create_fields),
        file_store=dst_store,
        calculator=calculator or CronsimNextRunCalculator(),
    )
    try:
        server = await imp(
            community_id=CommunityId(uuid.uuid4()),
            name="imported",
            content=io.BytesIO(_zip({EXPORT_METADATA_FILENAME: metadata})),
        )
    except InvalidExportMetadataError:
        return None, dst_uow
    return server, dst_uow


async def test_export_then_import_carries_config_and_backup_retention() -> None:
    community, src_id = uuid.uuid4(), uuid.uuid4()
    source = _server(community_id=community, server_id=src_id)
    carried = {
        "memory_limit_mb": 2048,
        "cpu_millis": 1500,
        "snapshot_interval_seconds": 900,
        "motd": "hi",
    }
    # The keys only the start path writes are left out of the descriptor.
    source.config = {
        **carried,
        "resolved_jar_sha256": "a" * 64,
        "resolved_jar_source": "mojang:1.21.1",
        "delivered_jar_sha256": "a" * 64,
    }
    source.backup_retention = {"daily": 7, "weekly": 4, "monthly": 6}
    src_uow = FakeUnitOfWork()
    src_uow.servers.seed(source)
    src_store = FakeFileStore()
    src_store.files["server.properties"] = b"motd=hi\n"
    export = ExportServer(uow=src_uow, clock=FakeClock(_NOW), file_store=src_store)
    archive = await _drain(
        (
            await export(
                community_id=CommunityId(community), server_id=ServerId(src_id)
            )
        ).stream
    )
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        meta = json.loads(zf.read(EXPORT_METADATA_FILENAME))
    assert meta["config"] == carried

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )

    stored = dst_uow.servers.by_id[server.id]
    assert stored.config == carried
    assert stored.backup_retention == {"daily": 7, "weekly": 4, "monthly": 6}


# A ``config`` no row can hold, or a ``backup_retention`` the policy's shape
# refuses, refuses the whole import before the row is created.
@pytest.mark.parametrize(
    "metadata",
    [
        _metadata(config=[]),
        _metadata(config=None),
        _metadata(config={"motd": "x" * (64 * 1024)}),
        # 9 levels: the object, then 7 lists around a string.
        _metadata(config={"k": [[[[[[["a"]]]]]]]}),
        # Deeper than the bound's own walk recurses.
        _metadata(config={"k": "DEEP"}).replace(b'"DEEP"', b"[" * 1000 + b"]" * 1000),
        _metadata(config={"motd": {"a": None}}),
        _metadata(config={"motd": "a\x00b"}),
        _metadata(config={"motd\x00": "a"}),
        _metadata(config={"motd": "\ud800"}),
        _metadata(config={"k": float("nan")}),
        _metadata(backup_retention={"keep_last": 0}),
        _metadata(backup_retention={"keep_last": 3, "daily": 1}),
        _metadata(backup_retention=[3]),
    ],
)
async def test_import_refuses_a_config_or_retention_no_row_can_hold(
    metadata: bytes,
) -> None:
    server, dst_uow = await _import_descriptor(metadata)

    assert server is None
    assert len(dst_uow.servers.by_id) == 0


async def test_import_strips_the_system_jar_keys_from_the_descriptors_config() -> None:
    # A crafted descriptor cannot pin a pooled JAR.
    server, _ = await _import_descriptor(
        _metadata(
            config={
                "motd": "hi",
                "resolved_jar_sha256": "a" * 64,
                "resolved_jar_source": "mojang:1.21.1",
                "delivered_jar_sha256": "a" * 64,
            }
        )
    )

    assert server is not None
    assert server.config == {"motd": "hi"}


# A value this deployment refuses is dropped, so its default applies, and the import
# goes on.
@pytest.mark.parametrize(
    ("fields", "dropped"),
    [
        # Over this deployment's memory_limit.max_mb.
        ({"config": {"memory_limit_mb": 8192, "motd": "hi"}}, "memory_limit_mb"),
        # Under its snapshot floor.
        (
            {"config": {"snapshot_interval_seconds": 60, "motd": "hi"}},
            "snapshot_interval_seconds",
        ),
        ({"config": {"cpu_millis": 50, "motd": "hi"}}, "cpu_millis"),
        # A retired key.
        (
            {"config": {"backup_interval_hours": 6, "motd": "hi"}},
            "backup_interval_hours",
        ),
        # A platform-managed key.
        ({"config": {"resource-pack": "x", "motd": "hi"}}, "resource-pack"),
        # Past the 10,000 a retention write takes.
        (
            {"config": {"motd": "hi"}, "backup_retention": {"keep_last": 10_001}},
            "backup_retention",
        ),
    ],
)
async def test_import_drops_a_value_this_deployment_refuses(
    fields: dict[str, Any], dropped: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        server, _ = await _import_descriptor(
            _metadata(**fields),
            default_memory_limit_mb=2048,
            max_memory_limit_mb=4096,
            min_interval_seconds=300,
        )

    assert server is not None
    assert server.config == {"memory_limit_mb": 2048, "motd": "hi"}
    assert server.backup_retention is None
    warned = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warned) == 1
    assert dropped in warned[0].getMessage()


async def test_a_config_a_patch_takes_imports_where_a_default_applies() -> None:
    # A PATCH adds no default memory limit, and the import adds this deployment's, as
    # wide as the built-in ceiling's 7 digits allows. So a config without one is
    # measured as if it carried the widest, and the export of the widest a PATCH takes
    # still imports.
    community, src_id = uuid.uuid4(), uuid.uuid4()
    src_uow = FakeUnitOfWork()
    src_uow.servers.seed(_server(community_id=community, server_id=src_id))
    src_store = FakeFileStore()
    src_store.files["server.properties"] = b"motd=hi\n"
    widest = len(f', "{MEMORY_LIMIT_CONFIG_KEY}": {MEMORY_LIMIT_CEILING_MB}')
    fill = MAX_CONFIG_BYTES - len('{"pad": ""}') - widest

    async def patch(pad: int) -> None:
        async def allow(_permission: str) -> bool:
            return True

        await UpdateServer(
            uow=src_uow,
            clock=FakeClock(_NOW),
            file_store=src_store,
            port_range=_PORT_RANGE,
        )(
            community_id=CommunityId(community),
            server_id=ServerId(src_id),
            config={"pad": "a" * pad},
            authorize=allow,
        )

    with pytest.raises(ConfigTooLargeError):
        await patch(fill + 1)
    await patch(fill)
    export = ExportServer(uow=src_uow, clock=FakeClock(_NOW), file_store=src_store)
    archive = await _drain(
        (
            await export(
                community_id=CommunityId(community), server_id=ServerId(src_id)
            )
        ).stream
    )

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    server = await ImportServer(
        create_server=replace(
            _create_server(dst_uow, dst_store),
            default_memory_limit_mb=MEMORY_LIMIT_CEILING_MB,
        ),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )

    assert dst_uow.servers.by_id[server.id].config == {
        "pad": "a" * fill,
        MEMORY_LIMIT_CONFIG_KEY: MEMORY_LIMIT_CEILING_MB,
    }


def _schedule(server_id: uuid.UUID, name: str, **fields: Any) -> Schedule:
    return Schedule(
        id=ScheduleId.new(),
        server_id=ServerId(server_id),
        name=name,
        created_at=_NOW,
        updated_at=_NOW,
        **{"action": ScheduleAction.START, "enabled": False, **fields},
    )


async def test_export_then_import_carries_schedules_disabled() -> None:
    community, src_id = uuid.uuid4(), uuid.uuid4()
    src_uow = FakeUnitOfWork()
    src_uow.servers.seed(_server(community_id=community, server_id=src_id))
    for schedule in (
        _schedule(
            src_id,
            "nightly restart",
            action=ScheduleAction.RESTART,
            cadence=Cadence.from_cron("0 4 * * *"),
            timezone="Asia/Tokyo",
            enabled=True,
            next_run_at=_NOW + dt.timedelta(hours=1),
            warning_steps=(WarningStep(offset_minutes=5, message="restart in 5"),),
            last_run_at=_NOW,
            created_by=uuid.uuid4(),
        ),
        _schedule(
            src_id,
            "backup",
            action=ScheduleAction.BACKUP,
            cadence=Cadence.from_interval(3600),
            enabled=True,
            next_run_at=_NOW + dt.timedelta(hours=1),
            only_when_running=False,
        ),
        _schedule(
            src_id,
            "greet",
            action=ScheduleAction.COMMAND,
            cadence=Cadence.from_cron("*/30 * * * *"),
            command="say hello",
        ),
    ):
        src_uow.schedules.seed(schedule)
    export = ExportServer(
        uow=src_uow, clock=FakeClock(_NOW), file_store=FakeFileStore()
    )
    archive = await _drain(
        (
            await export(
                community_id=CommunityId(community),
                server_id=ServerId(src_id),
                with_schedules=True,
            )
        ).stream
    )

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    server = await ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )(community_id=CommunityId(community), name="imported", content=io.BytesIO(archive))

    def carried(schedule: Schedule) -> tuple[object, ...]:
        return (
            schedule.name,
            schedule.action,
            schedule.cadence,
            schedule.timezone,
            schedule.command,
            schedule.warning_steps,
            schedule.only_when_running,
        )

    copies = await dst_uow.schedules.list_for_server(server.id)
    sources = await src_uow.schedules.list_for_server(ServerId(src_id))
    assert [carried(s) for s in copies] == [carried(s) for s in sources]
    for copy in copies:
        assert (copy.enabled, copy.next_run_at, copy.last_run_at) == (False, None, None)
        assert copy.created_by is None


def _schedule_entry(name: object = "nightly", **fields: object) -> dict[str, object]:
    return {"name": name, "action": "restart", "cron": "0 4 * * *", **fields}


# One schedule entry that a schedule create would refuse refuses the whole import,
# before the row is created.
@pytest.mark.parametrize(
    "entries",
    [
        pytest.param([_schedule_entry(cron="not a cron")], id="bad cron"),
        pytest.param([_schedule_entry(action="explode")], id="unknown action"),
        pytest.param([_schedule_entry(timezone="Mars/Olympus")], id="unknown zone"),
        pytest.param([_schedule_entry(command="say hi")], id="command on a restart"),
        pytest.param(
            [_schedule_entry(cron=None, interval_seconds=2**31)], id="interval too long"
        ),
        pytest.param(
            [_schedule_entry(action="command", command="x" * 1447)],
            id="command past a console line",
        ),
        pytest.param([_schedule_entry(name="a\x00b")], id="NUL in name"),
        pytest.param([_schedule_entry(name=7)], id="name not a string"),
        pytest.param(
            [_schedule_entry(), _schedule_entry(" nightly ")], id="one name twice"
        ),
    ],
)
async def test_import_refuses_a_schedule_the_schedule_rules_refuse(
    entries: object,
) -> None:
    server, dst_uow = await _import_descriptor(_metadata(schedules=entries))

    assert server is None
    assert dst_uow.servers.by_id == {}
    assert dst_uow.schedules.by_id == {}


@pytest.mark.parametrize(("count", "imports"), [(1000, True), (1001, False)])
async def test_import_takes_at_most_1000_schedules(count: int, imports: bool) -> None:
    server, dst_uow = await _import_descriptor(
        _metadata(schedules=[_schedule_entry(f"restart {i}") for i in range(count)])
    )

    if imports:
        assert server is not None
        assert len(await dst_uow.schedules.list_for_server(server.id)) == count
    else:
        assert server is None
        assert dst_uow.servers.by_id == {}
        assert dst_uow.schedules.by_id == {}


class _RecordingCalculator(CronsimNextRunCalculator):
    """Records each cron expression it is asked to validate."""

    def __init__(self) -> None:
        self.validated: list[str] = []

    def validate(self, expr: str, tz: str, after: dt.datetime) -> None:
        self.validated.append(expr)
        super().validate(expr, tz, after)


@pytest.mark.parametrize(
    ("length", "imports"), [(MAX_CRON_LENGTH, True), (MAX_CRON_LENGTH + 1, False)]
)
async def test_import_takes_a_cron_of_at_most_the_bound(
    length: int, imports: bool
) -> None:
    # A cron that parses, of ``length`` characters.
    cron = "0" * (length - len(" * * * *")) + " * * * *"
    calculator = _RecordingCalculator()

    server, dst_uow = await _import_descriptor(
        _metadata(schedules=[_schedule_entry(cron=cron)]), calculator=calculator
    )

    if imports:
        assert server is not None
        [schedule] = await dst_uow.schedules.list_for_server(server.id)
        assert schedule.cadence.cron == cron
    else:
        assert server is None
        assert dst_uow.servers.by_id == {}
        # Refused before the cron is parsed.
        assert calculator.validated == []


async def test_import_enforces_rcon_on_disabled_properties() -> None:
    # An archive whose server.properties has RCON off / a stray port gets RCON
    # enabled and the port corrected, with a generated password filled in.
    community = uuid.uuid4()
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip(
        {
            EXPORT_METADATA_FILENAME: _metadata(),
            "server.properties": b"enable-rcon=false\nrcon.port=1234\nmotd=hi\n",
        }
    )
    await imp(
        community_id=CommunityId(community),
        name="fresh",
        content=io.BytesIO(archive),
    )
    props = dict(
        line.split("=", 1)
        for line in dst_store.files["server.properties"].decode().splitlines()
        if "=" in line
    )
    assert props["enable-rcon"] == "true"
    assert props["rcon.port"] == "25575"
    assert props["rcon.password"] != ""
    assert props["motd"] == "hi"


async def test_import_preserves_existing_non_empty_rcon_password() -> None:
    # The publish keeps the archive's non-empty rcon.password, and still enforces
    # enable-rcon and rcon.port.
    community = uuid.uuid4()
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip(
        {
            EXPORT_METADATA_FILENAME: _metadata(),
            "server.properties": (
                b"enable-rcon=false\nrcon.password=known-secret\nrcon.port=1234\n"
            ),
        }
    )
    await imp(
        community_id=CommunityId(community),
        name="fresh",
        content=io.BytesIO(archive),
    )
    props = dict(
        line.split("=", 1)
        for line in dst_store.files["server.properties"].decode().splitlines()
        if "=" in line
    )
    assert props["enable-rcon"] == "true"
    assert props["rcon.port"] == "25575"
    assert props["rcon.password"] == "known-secret"


async def test_import_seeds_rcon_when_archive_has_no_properties() -> None:
    # An archive with no server.properties still ends up with one carrying the server's
    # port and the enforced RCON keys.
    community = uuid.uuid4()
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip({EXPORT_METADATA_FILENAME: _metadata(), "world/level.dat": b"\x00"})
    server = await imp(
        community_id=CommunityId(community),
        name="fresh",
        content=io.BytesIO(archive),
    )
    props = dict(
        line.split("=", 1)
        for line in dst_store.files["server.properties"].decode().splitlines()
        if "=" in line
    )
    assert props["server-port"] == str(server.game_port)
    assert props["enable-rcon"] == "true"
    assert props["rcon.port"] == "25575"
    assert props["rcon.password"] != ""


@pytest.mark.parametrize(
    "members",
    [
        pytest.param({"server.properties": b"motd=hi\n"}, id="archive-properties"),
        pytest.param({"world/level.dat": b"\x00"}, id="no-properties"),
    ],
)
async def test_import_does_not_add_the_new_server_sync_chunk_writes(
    members: dict[str, bytes],
) -> None:
    # sync-chunk-writes=false is what a NEW server starts with. An imported server keeps
    # the settings its archive carries, so the key is added neither to the archive's
    # file nor to the platform keys seeded when the archive has no file.
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip({EXPORT_METADATA_FILENAME: _metadata(), **members})
    await imp(
        community_id=CommunityId(uuid.uuid4()),
        name="fresh",
        content=io.BytesIO(archive),
    )
    assert "sync-chunk-writes" not in _parse_properties(
        dst_store.files["server.properties"]
    )


async def test_import_republishes_the_db_game_port_over_the_archives() -> None:
    # An archive carrying server-port=25565, imported as a server whose auto-assigned
    # game_port is 26590, must publish the DB's port, or the file would disagree with
    # the DB until the server's first start.
    community = uuid.uuid4()
    src_id = uuid.uuid4()
    src_uow = FakeUnitOfWork()
    src_uow.servers.seed(_server(community_id=community, server_id=src_id))
    src_store = FakeFileStore()
    src_store.files["server.properties"] = b"server-port=25565\nmotd=hi\n"
    export = ExportServer(uow=src_uow, clock=FakeClock(_NOW), file_store=src_store)
    archive = await _drain(
        (
            await export(
                community_id=CommunityId(community), server_id=ServerId(src_id)
            )
        ).stream
    )

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(
            dst_uow, dst_store, port_range=PortRange(start=26590, end=26600)
        ),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )

    assert server.game_port == 26590
    props = _parse_properties(dst_store.files["server.properties"])
    assert props["server-port"] == "26590"
    # A key the platform does NOT own survives verbatim.
    assert props["motd"] == "hi"


async def test_import_clears_the_archives_resource_pack_keys() -> None:
    # The imported server carries no resource-pack assignment, so the DB-owned value of
    # every resource-pack key is "unset": the archive's pointer at the source
    # deployment's pack must not survive into the new server's file.
    community = uuid.uuid4()
    src_id = uuid.uuid4()
    src_uow = FakeUnitOfWork()
    src_uow.servers.seed(_server(community_id=community, server_id=src_id))
    src_store = FakeFileStore()
    src_store.files["server.properties"] = (
        b"resource-pack=https://source/pack.zip\n"
        b"resource-pack-sha1=0123456789abcdef\n"
        b"require-resource-pack=true\n"
        b"resource-pack-prompt=install it\n"
        b"motd=hi\n"
    )
    export = ExportServer(uow=src_uow, clock=FakeClock(_NOW), file_store=src_store)
    archive = await _drain(
        (
            await export(
                community_id=CommunityId(community), server_id=ServerId(src_id)
            )
        ).stream
    )

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )

    props = _parse_properties(dst_store.files["server.properties"])
    assert "resource-pack" not in props
    assert "resource-pack-sha1" not in props
    assert "require-resource-pack" not in props
    assert "resource-pack-prompt" not in props
    assert props["motd"] == "hi"


def _storage_file_store(backend: str, tmp_path: Path) -> StorageFileStoreAdapter:
    storage = (
        FsStorage(tmp_path, version_retention=10)
        if backend == "fs"
        else ObjectStorage(fake_s3_factory(FakeS3Store()), version_retention=10)
    )
    return StorageFileStoreAdapter(storage=storage)


@pytest.mark.parametrize("backend", ["fs", "object"])
async def test_import_reapplies_the_platform_keys_to_a_dot_slash_properties_member(
    backend: str, tmp_path: Path
) -> None:
    # The store writes ``./server.properties`` to the root server.properties, so
    # the platform's keys are re-applied to it as to the plain spelling.
    store = _storage_file_store(backend, tmp_path)
    community = CommunityId(uuid.uuid4())
    archive = _zip(
        {
            EXPORT_METADATA_FILENAME: _metadata(),
            "./server.properties": b"server-port=1\nenable-rcon=false\nmotd=hi\n",
        }
    )
    server = await ImportServer(
        create_server=_create_server(FakeUnitOfWork(), store),
        file_store=store,
        calculator=CronsimNextRunCalculator(),
    )(community_id=community, name="fresh", content=io.BytesIO(archive))

    props = _parse_properties(
        await store.read_file(
            community_id=community, server_id=server.id, rel_path="server.properties"
        )
    )
    assert props["server-port"] == str(server.game_port)
    assert props["enable-rcon"] == "true"
    assert props["rcon.port"] == "25575"
    assert props["rcon.password"] != ""
    assert props["motd"] == "hi"


@pytest.mark.parametrize("backend", ["fs", "object"])
async def test_import_does_not_publish_a_dot_slash_metadata_member(
    backend: str, tmp_path: Path
) -> None:
    # ``./export_metadata.json`` lands where the metadata member would, which is
    # never written into the working set.
    store = _storage_file_store(backend, tmp_path)
    community = CommunityId(uuid.uuid4())
    archive = _zip(
        {
            EXPORT_METADATA_FILENAME: _metadata(),
            f"./{EXPORT_METADATA_FILENAME}": _metadata(),
        }
    )
    server = await ImportServer(
        create_server=_create_server(FakeUnitOfWork(), store),
        file_store=store,
        calculator=CronsimNextRunCalculator(),
    )(community_id=community, name="fresh", content=io.BytesIO(archive))

    assert not await store.path_exists(
        community_id=community, server_id=server.id, rel_path=EXPORT_METADATA_FILENAME
    )


async def _export_from(
    store: StorageFileStoreAdapter, community: CommunityId, members: dict[str, bytes]
) -> bytes:
    """Export a fresh server whose working set holds ``members``."""

    server_id = ServerId(uuid.uuid4())
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community.value, server_id=server_id.value))
    for path, content in members.items():
        await store.write_file(
            community_id=community, server_id=server_id, rel_path=path, content=content
        )
    export = await ExportServer(uow=uow, clock=FakeClock(_NOW), file_store=store)(
        community_id=community, server_id=server_id
    )
    return await _drain(export.stream)


@pytest.mark.parametrize("backend", ["fs", "object"])
async def test_an_export_holding_stale_marker_entries_imports(
    backend: str, tmp_path: Path
) -> None:
    # Root entries at the Worker's marker name are left out, as a restore leaves them
    # out: the import refuses an archive holding one. The same name deeper in the tree
    # is world data, and travels.
    store = _storage_file_store(backend, tmp_path)
    community = CommunityId(uuid.uuid4())
    archive = await _export_from(
        store,
        community,
        {
            ".mcsd_generation": b"7",
            ".mcsd_generation-1234/stale": b"s",
            "world/.mcsd_generation": b"w",
        },
    )

    server = await ImportServer(
        create_server=_create_server(FakeUnitOfWork(), store),
        file_store=store,
        calculator=CronsimNextRunCalculator(),
    )(community_id=community, name="fresh", content=io.BytesIO(archive))

    assert (
        await store.read_file(
            community_id=community,
            server_id=server.id,
            rel_path="world/.mcsd_generation",
        )
        == b"w"
    )


@pytest.mark.parametrize("backend", ["fs", "object"])
async def test_an_export_leaves_out_a_root_metadata_file_of_its_own_and_says_so(
    backend: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The descriptor takes that name, and the import publishes no member at it,
    # so the working set's own file cannot travel. It is left out with a warning,
    # rather than zipped as a second member of that name the import drops unseen.
    store = _storage_file_store(backend, tmp_path)

    with caplog.at_level(logging.WARNING):
        archive = await _export_from(
            store,
            CommunityId(uuid.uuid4()),
            {EXPORT_METADATA_FILENAME: b'{"mine": true}', "world/level.dat": b"w"},
        )

    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        assert zf.namelist().count(EXPORT_METADATA_FILENAME) == 1
        meta = json.loads(zf.read(EXPORT_METADATA_FILENAME))
    assert meta["format"] == EXPORT_FORMAT_VERSION
    assert [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and EXPORT_METADATA_FILENAME in record.getMessage()
    ]


# A small ``zipfile.ZIP64_LIMIT``, so a small file stands for one of 2 GiB.
_ZIP64_TEST_LIMIT = 64 * 1024


@pytest.mark.parametrize("backend", ["fs", "object"])
@pytest.mark.parametrize(
    ("size", "incompressible"),
    [
        pytest.param(_ZIP64_TEST_LIMIT + 1, False, id="past-the-limit"),
        pytest.param(_ZIP64_TEST_LIMIT - 1, True, id="incompressible-short-of-it"),
    ],
)
async def test_an_export_holding_a_file_of_2_gib_or_more_reads_back(
    backend: str,
    size: int,
    incompressible: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ``zipfile`` refuses at its close a streamed member past ZIP64_LIMIT (2 GiB less a
    # byte) that was not opened in zip64 form, or one deflate took past it, by when the
    # export's headers have been sent.
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", _ZIP64_TEST_LIMIT)
    store = _storage_file_store(backend, tmp_path)
    content = random.randbytes(size) if incompressible else bytes(size)

    archive = await _export_from(
        store,
        CommunityId(uuid.uuid4()),
        {"a.txt": b"small", "world/big.bin": content},
    )

    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        assert zf.getinfo("world/big.bin").file_size == size
        assert zf.read("world/big.bin") == content
        small = zf.getinfo("a.txt")
    # The smaller member, written first, carries no zip64 field, in its
    # directory record or in its local header.
    assert small.extra == b""
    assert struct.unpack_from("<H", archive, small.header_offset + 28) == (0,)


# Exports whose bytes do not read back as a zip. A body that is not a zip at all fails
# as the metadata is read; a damaged or encrypted metadata member fails there too, and a
# damaged working-set member fails in the validate-first pass over the whole archive.
# Each is refused before the row is created.
_UNREADABLE_IMPORTS = [
    pytest.param(b"not a zip", id="not-a-zip"),
    pytest.param(
        _with_a_damaged_member(
            _compressed_zip(
                {EXPORT_METADATA_FILENAME: _metadata(), "world/level.dat": b"L" * 64}
            ),
            "world/level.dat",
        ),
        id="damaged-member",
    ),
    pytest.param(
        _with_a_damaged_member(
            _compressed_zip({EXPORT_METADATA_FILENAME: _metadata()}),
            EXPORT_METADATA_FILENAME,
        ),
        id="damaged-metadata",
    ),
    pytest.param(
        # The metadata is written last: the helper encrypts the last member.
        _with_its_last_member_encrypted(
            _compressed_zip(
                {"world/level.dat": b"L" * 64, EXPORT_METADATA_FILENAME: _metadata()}
            )
        ),
        id="encrypted-metadata",
    ),
]


@pytest.mark.parametrize("content", _UNREADABLE_IMPORTS)
async def test_import_of_an_unreadable_archive_creates_nothing(content: bytes) -> None:
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    with pytest.raises(UnreadableArchiveError):
        await imp(
            community_id=CommunityId(uuid.uuid4()),
            name="x",
            content=io.BytesIO(content),
        )
    assert len(dst_uow.servers.by_id) == 0
    assert dst_store.files == {}


@pytest.mark.parametrize(
    ("members", "fields", "reason"),
    [
        # A world does not say what ran it, though it says its version.
        (
            {
                "level.dat": (
                    Path(__file__).parent / "import_fixtures" / "level-1.20.4.dat"
                ).read_bytes(),
                "region/r.0.0.mca": b"r",
            },
            {},
            "missing_server_type",
        ),
        (
            {"server.properties": b"motd=hi"},
            {"server_type": "paper"},
            "missing_mc_version",
        ),
        # An export names its type and version itself, however its descriptor's
        # name spells the root.
        (
            {EXPORT_METADATA_FILENAME: _metadata(), "a.txt": b"A"},
            {"server_type": "paper", "mc_version": "1.21.1"},
            "descriptor_present",
        ),
        (
            {f"./{EXPORT_METADATA_FILENAME}": _metadata()},
            {"mc_version": "1.21.1"},
            "descriptor_present",
        ),
    ],
)
async def test_import_refuses_an_archive_its_fields_do_not_match(
    members: dict[str, bytes], fields: dict[str, str], reason: str
) -> None:
    # An archive with no descriptor needs the type and version from the request when it
    # does not show them, and one with a descriptor takes neither.
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    with pytest.raises(ImportSourceError) as raised:
        await imp(
            community_id=CommunityId(uuid.uuid4()),
            name="x",
            content=io.BytesIO(_zip(members)),
            **fields,
        )
    assert raised.value.reason == reason
    assert dst_uow.servers.by_id == {}
    assert dst_store.files == {}


async def _import_with_fields(
    members: dict[str, bytes],
    *,
    server_type: str = "vanilla",
    mc_version: str = "1.21.1",
    **import_fields: Any,
) -> tuple[Server, FakeUnitOfWork, FakeFileStore]:
    """Import an archive of ``members`` with ``server_type`` and ``mc_version``."""

    uow, store = FakeUnitOfWork(), FakeFileStore()
    server = await ImportServer(
        create_server=_create_server(uow, store),
        file_store=store,
        calculator=CronsimNextRunCalculator(),
        **import_fields,
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="fresh",
        content=io.BytesIO(_zip(members)),
        server_type=server_type,
        mc_version=mc_version,
    )
    return server, uow, store


_SERVER_FOLDER = {
    "server.properties": b"server-port=1\nenable-rcon=false\nmotd=hi\n",
    "world/level.dat": b"level",
    "world/region/r.0.0.mca": b"region",
    "config/a.toml": b"a=1",
}


async def test_a_server_folder_in_one_folder_imports_to_the_same_paths() -> None:
    # macOS's archiver zips a folder with its directory entries, and adds a
    # root __MACOSX/ beside it: the import reads the server from the folder,
    # and leaves __MACOSX/ out. It leaves it out of a server folder zipped
    # from inside too.
    _, _, flat = await _import_with_fields(
        {**_SERVER_FOLDER, "__MACOSX/._server.properties": b"\x00\x05\x16\x07"}
    )
    wrapped = {
        "survival/": b"",
        "survival/world/": b"",
        **{f"survival/{path}": data for path, data in _SERVER_FOLDER.items()},
        "__MACOSX/": b"",
        "__MACOSX/survival/._server.properties": b"\x00\x05\x16\x07",
        "__MACOSX/._survival": b"\x00\x05\x16\x07",
    }

    _, _, store = await _import_with_fields(wrapped)

    assert sorted(store.files) == sorted(flat.files)
    assert sorted(store.files) == sorted(_SERVER_FOLDER)
    for path, data in _SERVER_FOLDER.items():
        if path != "server.properties":
            assert store.files[path] == data
    assert _parse_properties(store.files["server.properties"])["motd"] == "hi"


@pytest.mark.parametrize("top", ["", "New World/"])
async def test_a_world_imports_under_world(top: str) -> None:
    world = {
        "level.dat": b"level",
        "region/r.0.0.mca": b"region",
        "data/raids.dat": b"raids",
    }

    server, _, store = await _import_with_fields(
        {f"{top}{path}": data for path, data in world.items()}
    )

    assert sorted(store.files) == sorted(
        ["server.properties", *(f"world/{path}" for path in world)]
    )
    for path, data in world.items():
        assert store.files[f"world/{path}"] == data
    # The one a create seeds: this server's port and RCON keys.
    props = _parse_properties(store.files["server.properties"])
    assert props["server-port"] == str(server.game_port)
    assert props["enable-rcon"] == "true"


async def test_an_export_zipped_again_in_one_folder_imports_as_an_export() -> None:
    # An export extracted and zipped again inside a folder keeps its
    # descriptor there: its plugin rows come from it, not from the jars, and
    # its files land at their paths without the folder or the descriptor.
    community = uuid.uuid4()
    src_id = uuid.uuid4()
    src_uow = FakeUnitOfWork()
    src_uow.servers.seed(
        _server(community_id=community, server_id=src_id, server_type=ServerType.FABRIC)
    )
    src_uow.plugins.seed(_plugin(server_id=src_id))
    src_store = FakeFileStore()
    src_store.files["mods/fabric-api.jar"] = b"\x00jar"
    src_store.files["world/level.dat"] = b"level"
    export = ExportServer(uow=src_uow, clock=FakeClock(_NOW), file_store=src_store)
    archive = await _drain(
        (
            await export(
                community_id=CommunityId(community), server_id=ServerId(src_id)
            )
        ).stream
    )
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        wrapped = {f"survival/{info.filename}": zf.read(info) for info in zf.infolist()}
    wrapped["__MACOSX/survival/._world"] = b"\x00\x05\x16\x07"

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    server = await ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(_zip(wrapped)),
    )

    assert server.server_type is ServerType.FABRIC
    assert sorted(dst_store.files) == [
        "mods/fabric-api.jar",
        "server.properties",
        "world/level.dat",
    ]
    assert dst_store.files["world/level.dat"] == b"level"
    [row] = await dst_uow.plugins.list_for_server(server.id)
    assert (row.rel_path, row.source, row.source_project_id) == (
        "mods/fabric-api.jar",
        PluginSource.MODRINTH,
        "proj-1",
    )


@pytest.mark.parametrize(("size", "refused"), [(1024, False), (1025, True)])
async def test_a_jar_the_reconcile_reads_whole_is_held_to_the_plugin_cap(
    size: int, refused: bool
) -> None:
    # The jars of an archive with no descriptor get their rows from their own
    # bytes, read whole, so one is held to the plugin upload's cap, injected
    # small here; a jar below the content directory is not read.
    members = {
        "server.properties": b"motd=hi",
        "mods/big.jar": b"\x00" * size,
        "mods/sub/bigger.jar": b"\x00" * 4096,
    }
    if refused:
        uow, store = FakeUnitOfWork(), FakeFileStore()
        with pytest.raises(FileTooLargeError):
            await ImportServer(
                create_server=_create_server(uow, store),
                file_store=store,
                calculator=CronsimNextRunCalculator(),
                max_jar_bytes=1024,
            )(
                community_id=CommunityId(uuid.uuid4()),
                name="fresh",
                content=io.BytesIO(_zip(members)),
                server_type="fabric",
                mc_version="1.21.1",
            )
        assert uow.servers.by_id == {}
        assert store.files == {}
        return
    server, uow, _ = await _import_with_fields(
        members, server_type="fabric", max_jar_bytes=1024
    )
    rows = await uow.plugins.list_for_server(server.id)
    assert [row.rel_path for row in rows] == ["mods/big.jar"]


async def test_import_rejects_wrong_format_version() -> None:
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    bad = _zip({EXPORT_METADATA_FILENAME: _metadata(format=99)})
    with pytest.raises(InvalidExportMetadataError):
        await imp(
            community_id=CommunityId(uuid.uuid4()),
            name="x",
            content=io.BytesIO(bad),
        )


async def test_import_rejects_malformed_json() -> None:
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    bad = _zip({EXPORT_METADATA_FILENAME: b"{not json"})
    with pytest.raises(InvalidExportMetadataError):
        await imp(
            community_id=CommunityId(uuid.uuid4()),
            name="x",
            content=io.BytesIO(bad),
        )


@pytest.mark.parametrize(
    ("size", "refused"), [(2 * 1024 * 1024, False), (2 * 1024 * 1024 + 1, True)]
)
async def test_import_reads_a_descriptor_up_to_2_mib(size: int, refused: bool) -> None:
    # The cap DEPLOYMENT.md Section 11 states. The padding is whitespace after the JSON
    # value, so only the size can refuse it.
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip({EXPORT_METADATA_FILENAME: _metadata().ljust(size)})
    if refused:
        with pytest.raises(InvalidExportMetadataError, match="metadata too large"):
            await imp(
                community_id=CommunityId(uuid.uuid4()),
                name="x",
                content=io.BytesIO(archive),
            )
        assert len(dst_uow.servers.by_id) == 0
    else:
        await imp(
            community_id=CommunityId(uuid.uuid4()),
            name="x",
            content=io.BytesIO(archive),
        )
        assert len(dst_uow.servers.by_id) == 1


@pytest.mark.parametrize(("rows", "refused"), [(4000, False), (4001, True)])
async def test_import_reads_up_to_4000_plugin_entries(rows: int, refused: bool) -> None:
    # The cap DEPLOYMENT.md Section 11 states.
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    entries = [
        _plugin_entry(rel_path=f"mods/{i}.jar", filename=f"{i}.jar")
        for i in range(rows)
    ]
    archive = _zip(
        {EXPORT_METADATA_FILENAME: _metadata(server_type="fabric", plugins=entries)}
    )
    if refused:
        with pytest.raises(InvalidExportMetadataError, match="too many plugin entries"):
            await imp(
                community_id=CommunityId(uuid.uuid4()),
                name="x",
                content=io.BytesIO(archive),
            )
        assert len(dst_uow.servers.by_id) == 0
    else:
        server = await imp(
            community_id=CommunityId(uuid.uuid4()),
            name="x",
            content=io.BytesIO(archive),
        )
        assert len(await dst_uow.plugins.list_for_server(server.id)) == rows


@pytest.mark.parametrize("method", _INFLATING_METHODS)
def test_metadata_read_refuses_a_bzip2_or_lzma_member_in_bounded_memory(
    method: int,
) -> None:
    # ``zipfile`` inflates a bzip2 or LZMA member whole on one read, which here would
    # take 64 MiB before the 2 MiB cap could refuse the descriptor.
    content = io.BytesIO(_zeros_zip(EXPORT_METADATA_FILENAME, method))

    tracemalloc.start()
    try:
        with pytest.raises(InvalidExportMetadataError, match="metadata too large"):
            export_import._parse_metadata(content)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 16 * 1024 * 1024


async def test_import_assigns_game_port() -> None:
    community = uuid.uuid4()
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip({EXPORT_METADATA_FILENAME: _metadata()})
    server = await imp(
        community_id=CommunityId(community),
        name="fresh",
        content=io.BytesIO(archive),
    )
    assert _PORT_RANGE.start <= server.game_port <= _PORT_RANGE.end  # type: ignore[operator]


async def test_import_reads_its_spool_only_off_the_event_loop() -> None:
    # The import reads the request's spooled part itself, every read on the archive
    # pool, so a large import stalls no other request.
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    region = random.randbytes(3 * 1024 * 1024)
    spool = ThreadRecordingSpool(
        _zip({EXPORT_METADATA_FILENAME: _metadata(), "world/region.bin": region})
    )

    await imp(community_id=CommunityId(uuid.uuid4()), name="fresh", content=spool)

    assert ("world/region.bin", region) in dst_store.writes
    assert spool.readers
    assert threading.get_ident() not in spool.readers


async def test_a_fault_reading_the_spool_fails_the_import() -> None:
    # The import reads the request's spool, a file of the API's own. A fault on any one
    # of its reads fails the import with that fault, as a storage fault, before the
    # server row is created, and is not taken for an archive that does not read (422
    # invalid_archive).
    archive = _zip({EXPORT_METADATA_FILENAME: _metadata(), "world/level.dat": b"level"})
    clean = FaultingSpool(archive)
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    await ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )(community_id=CommunityId(uuid.uuid4()), name="fresh", content=clean)

    for fault_on in range(1, clean.reads + 1):
        dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
        imp = ImportServer(
            create_server=_create_server(dst_uow, dst_store),
            file_store=dst_store,
            calculator=CronsimNextRunCalculator(),
        )
        with pytest.raises(OSError) as raised:
            await imp(
                community_id=CommunityId(uuid.uuid4()),
                name="fresh",
                content=FaultingSpool(archive, fault_on=fault_on),
            )
        assert raised.value.errno == errno.EIO, fault_on
        assert len(dst_uow.servers.by_id) == 0, fault_on


async def test_an_export_at_the_import_caps_imports_and_one_byte_more_does_not(
    tmp_path: Path,
) -> None:
    # The upload cap follows from the decompressed and entry caps by one rule, so the
    # export of a working set at both, in data deflate cannot shrink and under the
    # longest names the member-name rule admits, uploads again. Small caps are injected;
    # the defaults follow the same rule. One byte more is refused by the decompressed
    # cap, before the row is created.
    max_decompressed, max_entries = 256 * 1024, 4
    store = _storage_file_store("fs", tmp_path)
    community = CommunityId(uuid.uuid4())
    names = [_exactly(847)[:-1] + str(i) for i in range(max_entries - 1)]
    # The descriptor is a member too, the same in every export here.
    with zipfile.ZipFile(
        io.BytesIO(await _export_from(store, community, dict.fromkeys(names, b"")))
    ) as zf:
        descriptor = zf.getinfo(EXPORT_METADATA_FILENAME).file_size

    async def export(total: int) -> bytes:
        rng = random.Random(4988)
        data = total - descriptor
        sizes = [data // len(names)] * len(names)
        sizes[-1] += data % len(names)
        return await _export_from(
            store,
            community,
            {
                name: rng.randbytes(size)
                for name, size in zip(names, sizes, strict=True)
            },
        )

    def importer(uow: FakeUnitOfWork) -> ImportServer:
        return ImportServer(
            create_server=_create_server(uow, store),
            file_store=store,
            max_decompressed_bytes=max_decompressed,
            max_entries=max_entries,
            calculator=CronsimNextRunCalculator(),
        )

    at_caps = await export(max_decompressed)
    assert len(at_caps) > max_decompressed
    uow = FakeUnitOfWork()
    await importer(uow)(
        community_id=community, name="fresh", content=io.BytesIO(at_caps)
    )
    assert len(uow.servers.by_id) == 1

    past = await export(max_decompressed + 1)
    uow = FakeUnitOfWork()
    with pytest.raises(FileTooLargeError):
        await importer(uow)(
            community_id=community, name="fresh", content=io.BytesIO(past)
        )
    assert len(uow.servers.by_id) == 0


@pytest.mark.parametrize("backend", ["fs", "object"])
async def test_an_export_at_its_limits_imports_and_one_past_either_is_refused(
    backend: str, tmp_path: Path
) -> None:
    # The descriptor is a member, so the export's limits are the import's caps less it:
    # one file fewer than the member cap, and the byte cap less the descriptor's bytes.
    # Small caps are injected into both doors and the import. At the limits the export
    # goes ahead and imports; one file or one byte more is refused by both doors.
    max_decompressed, max_entries = 64 * 1024, 4
    store = _storage_file_store(backend, tmp_path)
    community = CommunityId(uuid.uuid4())
    server_id = ServerId(uuid.uuid4())
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community.value, server_id=server_id.value))
    resolve = ResolveServerExport(
        uow=uow,
        clock=FakeClock(_NOW),
        file_store=store,
        max_decompressed_bytes=max_decompressed,
        max_entries=max_entries,
    )
    export = ExportServer(
        uow=uow,
        clock=FakeClock(_NOW),
        file_store=store,
        max_decompressed_bytes=max_decompressed,
        max_entries=max_entries,
    )

    async def exported() -> bytes:
        started = await export(community_id=community, server_id=server_id)
        return await _drain(started.stream)

    async def write(path: str, size: int) -> None:
        await store.write_file(
            community_id=community,
            server_id=server_id,
            rel_path=path,
            content=bytes(size),
        )

    with zipfile.ZipFile(io.BytesIO(await exported())) as zf:
        descriptor = zf.getinfo(EXPORT_METADATA_FILENAME).file_size

    # Nested, so the count descends as the zip's walk does.
    data = max_decompressed - descriptor
    await write("a.txt", data - 2)
    await write("world/b.dat", 1)
    await write("world/region/c.mca", 1)
    await resolve(community_id=community, server_id=server_id)
    archive = await exported()
    dst_uow = FakeUnitOfWork()
    await ImportServer(
        create_server=_create_server(dst_uow, store),
        file_store=store,
        max_decompressed_bytes=max_decompressed,
        max_entries=max_entries,
        calculator=CronsimNextRunCalculator(),
    )(community_id=community, name="fresh", content=io.BytesIO(archive))
    assert len(dst_uow.servers.by_id) == 1

    await write("a.txt", data - 1)
    with pytest.raises(ExportTooLargeError):
        await resolve(community_id=community, server_id=server_id)
    with pytest.raises(ExportTooLargeError):
        await export(community_id=community, server_id=server_id)

    await write("a.txt", data - 2)
    await write("world/d.txt", 0)
    with pytest.raises(ExportTooManyFilesError):
        await resolve(community_id=community, server_id=server_id)
    with pytest.raises(ExportTooManyFilesError):
        await export(community_id=community, server_id=server_id)


async def test_an_export_holds_a_folder_whose_first_key_a_cut_off_write_left() -> None:
    # The object store leaves an empty folder at a new file's path when it stops between
    # two of the write's requests.
    backing = FakeS3Store()
    store = StorageFileStoreAdapter(storage=ObjectStorage(fake_s3_factory(backing)))
    community, server_id = CommunityId(uuid.uuid4()), ServerId(uuid.uuid4())
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community.value, server_id=server_id.value))
    for path in ("server.properties", "mods/b.jar"):
        await store.write_file(
            community_id=community, server_id=server_id, rel_path=path, content=b"x"
        )
    (jar,) = [key for key in backing.objects if key.endswith("/mods/b.jar")]
    backing.objects[jar.removesuffix("b.jar") + "a.jar/"] = b""

    root = await store.list_dir(
        community_id=community, server_id=server_id, rel_path="."
    )
    assert "mods" in [entry.name for entry in root]
    export = ExportServer(uow=uow, clock=FakeClock(_NOW), file_store=store)
    started = await export(community_id=community, server_id=server_id)
    with zipfile.ZipFile(io.BytesIO(await _drain(started.stream))) as zf:
        names = zf.namelist()
    assert sorted(names) == sorted(
        [EXPORT_METADATA_FILENAME, "mods/b.jar", "server.properties"]
    )
    # The check before the download counts the same members.
    with pytest.raises(ExportTooManyFilesError):
        await ResolveServerExport(
            uow=uow,
            clock=FakeClock(_NOW),
            file_store=store,
            max_entries=len(names) - 1,
        )(community_id=community, server_id=server_id)


async def test_import_refuses_a_zip_directory_larger_than_its_members_take() -> None:
    # Opening a zip reads its directory whole and builds an entry for each of its
    # records. A directory past 2 KiB for each member the cap admits is refused before
    # the archive is opened, though it holds no more records than the cap.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w") as zf:
        for name, content in {
            EXPORT_METADATA_FILENAME: _metadata(),
            "a.txt": b"A",
        }.items():
            info = zipfile.ZipInfo(name)
            info.comment = b"c" * 8 * 1024
            zf.writestr(info, content)
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        max_entries=4,
        calculator=CronsimNextRunCalculator(),
    )

    with pytest.raises(FileTooLargeError):
        await imp(
            community_id=CommunityId(uuid.uuid4()),
            name="fresh",
            content=io.BytesIO(buf.getvalue()),
        )
    assert len(dst_uow.servers.by_id) == 0


def _at_4_mib_with_keys(password_length: int) -> bytes:
    """A 4 MiB server.properties holding the platform keys an import gives a
    server from ``_PORT_RANGE`` with no other server, and a password of its
    own of ``password_length`` characters, which the import keeps."""

    keys = (
        b"server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password="
        + b"p" * password_length
        + b"\n"
    )
    return keys + b"#" * (MAX_EDIT_BYTES - len(keys) - 1) + b"\n"


def _at_4_mib_after_a_start(past: int) -> bytes:
    """A server.properties holding the platform keys an import gives a server from
    ``_PORT_RANGE`` with no other server, which its first start leaves ``past`` bytes
    past 4 MiB: it writes the same lines, 109 bytes, before and after the file's other
    lines."""

    keys = (
        b"server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password="
        + b"p" * 43
        + b"\n"
    )
    return keys + b"#" * (MAX_EDIT_BYTES - 2 * len(keys) - 1 + past) + b"\n"


@pytest.mark.parametrize(
    ("properties", "imported"),
    [
        (_at_4_mib_after_a_start(0), True),
        (_at_4_mib_after_a_start(1), False),
        (_at_4_mib_with_keys(42), False),
        (b"#" * (MAX_EDIT_BYTES - 1) + b"\n", False),
        (b"#" * MAX_EDIT_BYTES + b"\n", False),
    ],
    ids=[
        "a_start_leaves_it_at_4_mib",
        "a_start_takes_it_a_byte_past_4_mib",
        "start_seed_takes_it_past_4_mib",
        "keys_take_it_past_4_mib",
        "past_4_mib",
    ],
)
async def test_import_refuses_a_root_server_properties_over_4_mib(
    properties: bytes, imported: bool
) -> None:
    # One past 4 MiB, the most the Worker reads, is refused before the row is created.
    # So is one that the platform keys would take past it, and one the first start
    # would: it writes its port and RCON lines, a 43-character password among them,
    # before and after the file's other lines. One that start leaves at 4 MiB is
    # published.
    archive = _zip(
        {EXPORT_METADATA_FILENAME: _metadata(), "server.properties": properties}
    )
    uow, store = FakeUnitOfWork(), FakeFileStore()
    use_case = ImportServer(
        create_server=_create_server(uow, store),
        file_store=store,
        calculator=CronsimNextRunCalculator(),
    )

    if imported:
        await use_case(
            community_id=CommunityId(uuid.uuid4()),
            name="fresh",
            content=io.BytesIO(archive),
        )
        assert len(uow.servers.by_id) == 1
        assert store.writes[-1] == ("server.properties", properties)
    else:
        with pytest.raises(FileTooLargeError):
            await use_case(
                community_id=CommunityId(uuid.uuid4()),
                name="fresh",
                content=io.BytesIO(archive),
            )
        assert len(uow.servers.by_id) == 0
        assert store.writes == []


async def test_import_reads_only_the_last_of_several_root_server_properties() -> None:
    # Members of one name are admitted, and the last one wins, as on the files upload's
    # extract. The import parses only the one it publishes: an 8 GiB archive can hold
    # about 2,000 copies at 4 MiB.
    buf = io.BytesIO()
    with warnings.catch_warnings():
        # zipfile warns of a duplicate name, and writes it.
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(buf, mode="w") as zf:
            zf.writestr(EXPORT_METADATA_FILENAME, _metadata())
            for motd in ("first", "second", "last"):
                zf.writestr("server.properties", f"motd={motd}\n")
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    server = await ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )(community_id=CommunityId(uuid.uuid4()), name="fresh", content=buf)

    published = [
        _parse_properties(content)
        for path, content in dst_store.writes
        if path == "server.properties"
    ]
    # The create's seed, then the archive's last copy, its keys re-applied.
    assert [props.get("motd") for props in published][1:] == ["last"]
    assert published[-1]["server-port"] == str(server.game_port)


async def test_import_counts_directory_members_toward_the_entry_cap() -> None:
    # A directory member is not written, but it is a member all the same, so it counts
    # toward the entry cap: two files and four directories are six members, one past the
    # cap.
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    archive = _zip(
        {
            EXPORT_METADATA_FILENAME: _metadata(),
            **{f"world/d{i}/": b"" for i in range(4)},
            "world/region.bin": b"x",
        }
    )
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        max_entries=5,
        calculator=CronsimNextRunCalculator(),
    )
    with pytest.raises(FileTooLargeError):
        await imp(
            community_id=CommunityId(uuid.uuid4()),
            name="fresh",
            content=io.BytesIO(archive),
        )
    assert len(dst_uow.servers.by_id) == 0


async def test_import_zip_slip_entry_creates_no_row() -> None:
    # A zip-slip member (422) is a property of the archive and is rejected by the
    # pre-commit validate pass, so no server row is created.
    community = uuid.uuid4()
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip({EXPORT_METADATA_FILENAME: _metadata(), "../escape.txt": b"pwned"})
    with pytest.raises(InvalidFilePathError):
        await imp(
            community_id=CommunityId(community),
            name="fresh",
            content=io.BytesIO(archive),
        )
    assert len(dst_uow.servers.by_id) == 0
    assert dst_store.files == {}


async def test_import_publish_failure_is_seed_failed() -> None:
    community = uuid.uuid4()
    dst_uow = FakeUnitOfWork()

    class _FailWorldStore(FakeFileStore):
        # Let create's own seeding (server.properties / eula.txt) succeed, but fail
        # the import publish of a working-set file, so the failure exercises the
        # import publish posture rather than create's seeding posture.
        async def write_file(  # type: ignore[no-untyped-def]
            self,
            *,
            community_id,
            server_id,
            rel_path,
            content,
            origin=None,
            keep_version=True,
        ):
            if rel_path.startswith("world/"):
                raise RuntimeError("forced storage write failure")
            await super().write_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=rel_path,
                content=content,
                origin=origin,
                keep_version=keep_version,
            )

    failing_store = _FailWorldStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, failing_store),
        file_store=failing_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip({EXPORT_METADATA_FILENAME: _metadata(), "world/level.dat": b"\x00"})
    with pytest.raises(WorkingSetSeedFailedError):
        await imp(
            community_id=CommunityId(community),
            name="fresh",
            content=io.BytesIO(archive),
        )
    # The row was created before the publish failed, and it stays.
    assert len(dst_uow.servers.by_id) == 1


class _FailingWriteStore(FakeFileStore):
    """Fails the write of ``fail_at``, as a storage outage mid-creation would."""

    def __init__(self, fail_at: str) -> None:
        super().__init__()
        self._fail_at = fail_at

    async def write_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        content: bytes | BinaryIO,
        origin: VersionOrigin | None = None,
        keep_version: bool = True,
    ) -> None:
        if rel_path == self._fail_at:
            raise OSError("forced storage write failure")
        await super().write_file(
            community_id=community_id,
            server_id=server_id,
            rel_path=rel_path,
            content=content,
            origin=origin,
            keep_version=keep_version,
        )


def _start_server(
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


# The archive of an import a start would launch as soon as it read it: it
# carries an accepted EULA, written first.
_STARTABLE_ARCHIVE = {
    EXPORT_METADATA_FILENAME: _metadata(),
    "eula.txt": b"eula=true\n",
    "server.properties": b"motd=imported\n",
    "world/level.dat": b"level",
    "world/region/r.0.0.mca": b"region",
}


@pytest.mark.parametrize(
    "fail_at",
    [
        pytest.param("world/level.dat", id="a-member"),
        pytest.param("world/region/r.0.0.mca", id="the-last-member"),
    ],
)
async def test_an_import_whose_publish_failed_cannot_start(fail_at: str) -> None:
    # The row stands after a failed publish, but its working set is the archive as far
    # as the publish got. A start would hydrate that, and Minecraft would generate the
    # chunks the missing region files held. The row says its creation did not finish, so
    # the start is refused with nothing dispatched and nothing written.
    community = CommunityId(uuid.uuid4())
    uow = FakeUnitOfWork()
    store = _FailingWriteStore(fail_at)
    imp = ImportServer(
        create_server=_create_server(uow, store),
        file_store=store,
        calculator=CronsimNextRunCalculator(),
    )

    with pytest.raises(WorkingSetSeedFailedError) as exc_info:
        await imp(
            community_id=community,
            name="fresh",
            content=io.BytesIO(_zip(_STARTABLE_ARCHIVE)),
        )

    server_id = ServerId(uuid.UUID(exc_info.value.server_id))
    tree = dict(store.files)
    start, control_plane = _start_server(uow, store)
    with pytest.raises(ServerCreationIncompleteError):
        await start(community_id=community, server_id=server_id)
    assert control_plane.dispatched == []
    assert store.files == tree
    row = uow.servers.by_id[server_id]
    assert (row.desired_state, row.assigned_worker_id) == (DesiredState.STOPPED, None)
    assert row.creation_incomplete is True


async def test_a_cancelled_import_cannot_start() -> None:
    # A request cancelled mid-publish raises no seed failure and answers nothing, and
    # the process can as well die there. The row was created saying its creation had not
    # finished, so it still says so.
    community = CommunityId(uuid.uuid4())
    uow = FakeUnitOfWork()
    parked = asyncio.Event()

    class _ParkingStore(FakeFileStore):
        async def write_file(
            self,
            *,
            community_id: CommunityId,
            server_id: ServerId,
            rel_path: str,
            content: bytes | BinaryIO,
            origin: VersionOrigin | None = None,
            keep_version: bool = True,
        ) -> None:
            if rel_path == "world/region/r.0.0.mca":
                parked.set()
                await asyncio.Event().wait()
            await super().write_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=rel_path,
                content=content,
                origin=origin,
                keep_version=keep_version,
            )

    store = _ParkingStore()
    imp = ImportServer(
        create_server=_create_server(uow, store),
        file_store=store,
        calculator=CronsimNextRunCalculator(),
    )
    importing = asyncio.create_task(
        imp(
            community_id=community,
            name="fresh",
            content=io.BytesIO(_zip(_STARTABLE_ARCHIVE)),
        )
    )
    await parked.wait()
    importing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await importing

    [server] = uow.servers.by_id.values()
    start, control_plane = _start_server(uow, store)
    with pytest.raises(ServerCreationIncompleteError):
        await start(community_id=community, server_id=server.id)
    assert control_plane.dispatched == []
    assert uow.servers.by_id[server.id].creation_incomplete is True


async def test_an_import_cut_off_before_its_plugin_rows_cannot_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    community = uuid.uuid4()
    archive = await _export_archive(community=community, mod_identifier="sodium")
    uow, store = FakeUnitOfWork(), FakeFileStore()

    async def cut_off(_: ServerPlugin) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(uow.plugins, "add", cut_off)
    imp = ImportServer(
        create_server=_create_server(uow, store),
        file_store=store,
        calculator=CronsimNextRunCalculator(),
    )
    with pytest.raises(asyncio.CancelledError):
        await imp(
            community_id=CommunityId(community),
            name="fresh",
            content=io.BytesIO(archive),
        )

    [server] = uow.servers.by_id.values()
    assert server.creation_incomplete is True


@pytest.mark.parametrize("plugins", [None, "Geyser-Spigot"], ids=["bare", "plugins"])
async def test_a_finished_import_can_start(plugins: str | None) -> None:
    # The creation ends once the last member is written: the row and the
    # entity the import answers with both say so, with plugin rows or without.
    community = uuid.uuid4()
    archive = await _export_archive(community=community, mod_identifier=plugins)
    uow, store = FakeUnitOfWork(), FakeFileStore(seed_eula=True)
    imp = ImportServer(
        create_server=_create_server(uow, store),
        file_store=store,
        bedrock_port_range=_BEDROCK_RANGE,
        calculator=CronsimNextRunCalculator(),
    )

    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )

    assert server.creation_incomplete is False
    assert uow.servers.by_id[server.id].creation_incomplete is False
    start, _ = _start_server(uow, store)
    started = await start(community_id=CommunityId(community), server_id=server.id)
    assert started.desired_state is DesiredState.RUNNING


@pytest.mark.parametrize(
    ("module", "reader"),
    [
        pytest.param(export_import, "_parse_metadata", id="the-metadata-read"),
        pytest.param(export_import, "_archive_entries", id="the-dry-run"),
        # The read of the entries to publish spills them.
        pytest.param(
            files, "_archive_entries", id="the-read-of-the-entries-to-publish"
        ),
    ],
)
async def test_imports_reading_together_leave_the_default_executor_free(
    monkeypatch: pytest.MonkeyPatch, module: ModuleType, reader: str
) -> None:
    # An import reads the archive three times: the metadata, the dry run before the row
    # is created, and the read of the entries to publish. A crafted archive costs as
    # much in each, so all three run on the archive-validation pool: on the default
    # executor, a few such imports would take every worker from the fs Storage calls,
    # the sweep and everything else that runs there.
    in_flight = InFlight()
    real = getattr(module, reader)

    def read(*args: object, **kwargs: object) -> object:
        in_flight.block()
        return real(*args, **kwargs)

    monkeypatch.setattr(module, reader, read)
    stores = [FakeFileStore() for _ in range(IN_FLIGHT)]
    imports = []
    for n, store in enumerate(stores):
        use_case = ImportServer(
            create_server=_create_server(FakeUnitOfWork(), store),
            file_store=store,
            calculator=CronsimNextRunCalculator(),
        )
        archive = _zip(
            {EXPORT_METADATA_FILENAME: _metadata(), "a.txt": f"world {n}".encode()}
        )
        imports.append(
            asyncio.ensure_future(
                use_case(
                    community_id=CommunityId(uuid.uuid4()),
                    name=f"imported-{n}",
                    content=io.BytesIO(archive),
                )
            )
        )
    try:
        await assert_default_executor_free(in_flight)
    finally:
        await asyncio.gather(*imports)

    assert [store.files["a.txt"] for store in stores] == [
        f"world {n}".encode() for n in range(IN_FLIGHT)
    ]


def _plugin(
    *, server_id: uuid.UUID, mod_identifier: str = "fabric-api"
) -> ServerPlugin:
    return ServerPlugin(
        id=PluginId.new(),
        server_id=ServerId(server_id),
        rel_path=f"mods/{mod_identifier}.jar",
        filename=f"{mod_identifier}.jar",
        display_name=mod_identifier.title(),
        description="A test plugin",
        loader_type=LoaderType.MOD,
        source=PluginSource.MODRINTH,
        source_project_id="proj-1",
        source_version_id="ver-1",
        version_number="1.0.0",
        checksum_sha512="abc123",
        sha256="def456",
        size_bytes=1024,
        enabled=True,
        installed_by=None,
        created_at=_NOW,
        updated_at=_NOW,
        mod_identifier=mod_identifier,
        provides=["fabric-api-base"],
        aliases={mod_identifier: ["fabric-api-base"]},
        provided_versions={mod_identifier: ["1.0.0"], "fabric-api-base": ["1.0.0"]},
        dependencies=[
            {
                "mod_identifier": "minecraft",
                "version_range": ">=1.21",
                "required": True,
                "conflict": False,
            }
        ],
        mc_versions=["1.21.1"],
        side="both",
        mod_sides={"fabric-api": "client"},
        catalog_dependencies=[
            {
                "project_id": "P7dR8mSH",
                "required": True,
                "slug": "fabric-api",
                "title": "Fabric API",
            }
        ],
    )


async def test_export_includes_plugin_metadata() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    plugin = _plugin(server_id=server_id)
    uow.plugins.seed(plugin)
    store = FakeFileStore()
    store.files["mods/fabric-api.jar"] = b"\x00jar"
    use_case = ExportServer(uow=uow, clock=FakeClock(_NOW), file_store=store)

    export = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    data = await _drain(export.stream)

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        meta = json.loads(zf.read(EXPORT_METADATA_FILENAME))
    assert "plugins" in meta
    assert len(meta["plugins"]) == 1
    p = meta["plugins"][0]
    assert p["mod_identifier"] == "fabric-api"
    assert p["rel_path"] == "mods/fabric-api.jar"
    assert p["loader_type"] == "mod"
    assert p["source"] == "modrinth"
    assert p["side"] == "both"
    assert p["provides"] == ["fabric-api-base"]
    assert p["catalog_dependencies"] == plugin.catalog_dependencies


async def test_export_no_plugins_has_empty_list() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    store = FakeFileStore()
    store.files["server.properties"] = b"motd=hi"
    use_case = ExportServer(uow=uow, clock=FakeClock(_NOW), file_store=store)

    export = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    data = await _drain(export.stream)

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        meta = json.loads(zf.read(EXPORT_METADATA_FILENAME))
    assert meta["plugins"] == []


async def test_import_recreates_plugin_records_from_metadata() -> None:
    community = uuid.uuid4()
    src_id = uuid.uuid4()

    src_uow = FakeUnitOfWork()
    src_uow.servers.seed(
        _server(community_id=community, server_id=src_id, server_type=ServerType.FABRIC)
    )
    plugin = _plugin(server_id=src_id)
    src_uow.plugins.seed(plugin)
    src_store = FakeFileStore()
    src_store.files["mods/fabric-api.jar"] = b"\x00jar"
    export = ExportServer(uow=src_uow, clock=FakeClock(_NOW), file_store=src_store)
    archive = await _drain(
        (
            await export(
                community_id=CommunityId(community), server_id=ServerId(src_id)
            )
        ).stream
    )

    dst_uow = FakeUnitOfWork()
    dst_store = FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )

    imported_plugins = await dst_uow.plugins.list_for_server(server.id)
    assert len(imported_plugins) == 1
    p = imported_plugins[0]
    assert p.mod_identifier == "fabric-api"
    assert p.rel_path == "mods/fabric-api.jar"
    assert p.display_name == plugin.display_name
    assert p.loader_type is LoaderType.MOD
    assert p.source is PluginSource.MODRINTH
    assert p.source_project_id == "proj-1"
    assert p.provides == ["fabric-api-base"]
    assert p.aliases == {"fabric-api": ["fabric-api-base"]}
    assert p.provided_versions == {
        "fabric-api": ["1.0.0"],
        "fabric-api-base": ["1.0.0"],
    }
    assert p.side == "both"
    assert p.mod_sides == plugin.mod_sides
    assert p.catalog_dependencies == plugin.catalog_dependencies
    assert p.dependencies == plugin.dependencies
    assert p.id != plugin.id
    assert p.server_id == server.id


async def test_import_stores_the_jars_of_an_export_in_the_plugin_cache() -> None:
    # The source's cache is another instance's, or its blob is collected by now.
    community, src_id = uuid.uuid4(), uuid.uuid4()
    src_uow, src_store = FakeUnitOfWork(), FakeFileStore()
    src_uow.servers.seed(
        _server(community_id=community, server_id=src_id, server_type=ServerType.FABRIC)
    )
    src_uow.plugins.seed(_plugin(server_id=src_id))
    src_store.files["mods/fabric-api.jar"] = b"\x00jar"
    export = ExportServer(uow=src_uow, clock=FakeClock(_NOW), file_store=src_store)
    archive = await _drain(
        (
            await export(
                community_id=CommunityId(community), server_id=ServerId(src_id)
            )
        ).stream
    )

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    cache = FakePluginCacheStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
        cache=cache,
    )
    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )

    [plugin] = await dst_uow.plugins.list_for_server(server.id)
    assert plugin.sha256 == hashlib.sha256(b"\x00jar").hexdigest()
    assert cache.blobs == {plugin.sha256: b"\x00jar"}


@pytest.mark.parametrize("jar", [b"other bytes", None])
@pytest.mark.parametrize("cached", [True, False])
async def test_an_import_keeps_no_hash_the_archive_claims(
    jar: bytes | None, cached: bool
) -> None:
    # The catalog install finds a cached jar by any community's row, so a row's
    # hashes are those of the jar stored, and none without one.
    community, src_id = uuid.uuid4(), uuid.uuid4()
    src_uow, src_store = FakeUnitOfWork(), FakeFileStore()
    src_uow.servers.seed(
        _server(community_id=community, server_id=src_id, server_type=ServerType.FABRIC)
    )
    src_uow.plugins.seed(
        dataclasses.replace(
            _plugin(server_id=src_id),
            checksum_sha512=hashlib.sha512(b"published").hexdigest(),
            sha256=hashlib.sha256(b"uploaded elsewhere").hexdigest(),
        )
    )
    src_store.files["server.properties"] = b"motd=hi"
    if jar is not None:
        src_store.files["mods/fabric-api.jar"] = jar
    export = ExportServer(uow=src_uow, clock=FakeClock(_NOW), file_store=src_store)
    archive = await _drain(
        (
            await export(
                community_id=CommunityId(community), server_id=ServerId(src_id)
            )
        ).stream
    )

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
        cache=FakePluginCacheStore() if cached else None,
    )
    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )

    [plugin] = await dst_uow.plugins.list_for_server(server.id)
    assert plugin.checksum_sha512 == (
        None if jar is None else hashlib.sha512(jar).hexdigest()
    )
    assert plugin.sha256 == (
        None if jar is None or not cached else hashlib.sha256(jar).hexdigest()
    )


async def test_a_client_only_mod_keeps_its_jar_through_an_export() -> None:
    # The jar is no file of the source's working set, nor of the copy's: a server
    # would load it from there.
    community, src_id = uuid.uuid4(), uuid.uuid4()
    src_uow, src_store = FakeUnitOfWork(), FakeFileStore()
    src_uow.servers.seed(
        _server(community_id=community, server_id=src_id, server_type=ServerType.FABRIC)
    )
    src_cache, dst_cache = FakePluginCacheStore(), FakePluginCacheStore()
    jar = b"\x00client jar"
    sha256 = hashlib.sha256(jar).hexdigest()
    src_cache.blobs[sha256] = jar
    src_uow.plugins.seed(
        dataclasses.replace(_plugin(server_id=src_id), side="client", sha256=sha256)
    )
    src_store.files["server.properties"] = b"motd=hi"
    export = ExportServer(
        uow=src_uow, clock=FakeClock(_NOW), file_store=src_store, cache=src_cache
    )
    archive = await _drain(
        (
            await export(
                community_id=CommunityId(community), server_id=ServerId(src_id)
            )
        ).stream
    )

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
        cache=dst_cache,
    )
    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )

    [plugin] = await dst_uow.plugins.list_for_server(server.id)
    assert (plugin.side, plugin.sha256) == ("client", sha256)
    assert dst_cache.blobs == {sha256: jar}
    assert set(dst_store.files) == {"server.properties"}


def _modrinth_mod(*, server_id: uuid.UUID, i: int) -> ServerPlugin:
    # A row shaped like a real Modrinth mod's: full digests, two manifest dependencies
    # and one catalog dependency.
    name = f"example-mod-{i:02d}"
    jar = f"{name}-fabric-1.4.{i}+1.20.4.jar"
    return replace(
        _plugin(server_id=server_id, mod_identifier=name),
        rel_path=f"mods/{jar}",
        filename=jar,
        description="A one-sentence Modrinth summary of what this mod adds to a game.",
        source_project_id=f"Pr0j{i:04d}",
        source_version_id=f"Ver5{i:04d}",
        version_number=f"1.4.{i}+1.20.4",
        checksum_sha512="a" * 128,
        sha256="b" * 64,
        size_bytes=400_000,
        mc_versions=["~1.20.4"],
        dependencies=[
            {
                "mod_identifier": dep,
                "version_range": rng,
                "required": True,
                "conflict": False,
            }
            for dep, rng in (("fabric-api", ">=0.91.0"), ("cloth-config", ">=13.0.0"))
        ],
    )


async def test_an_export_of_60_modrinth_mods_imports() -> None:
    # Its descriptor passes 64 KiB, and is within the import's 2 MiB cap.
    community, src_id = uuid.uuid4(), uuid.uuid4()
    src_uow, src_store = FakeUnitOfWork(), FakeFileStore()
    src_uow.servers.seed(
        _server(community_id=community, server_id=src_id, server_type=ServerType.FABRIC)
    )
    for i in range(60):
        row = _modrinth_mod(server_id=src_id, i=i)
        src_uow.plugins.seed(row)
        src_store.files[row.rel_path] = b"\x00jar"
    export = ExportServer(uow=src_uow, clock=FakeClock(_NOW), file_store=src_store)
    archive = await _drain(
        (
            await export(
                community_id=CommunityId(community), server_id=ServerId(src_id)
            )
        ).stream
    )
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        assert zf.getinfo(EXPORT_METADATA_FILENAME).file_size > 64 * 1024

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )

    imported = await dst_uow.plugins.list_for_server(server.id)
    assert len(imported) == 60


async def test_the_export_of_a_server_given_a_jar_with_a_2_mib_id_imports() -> None:
    # A row that stored the id whole would take the export's descriptor past the
    # import's 2 MiB cap.
    community, src_id = uuid.uuid4(), uuid.uuid4()
    src_uow, src_store = FakeUnitOfWork(), FakeFileStore()
    src_uow.servers.seed(
        _server(community_id=community, server_id=src_id, server_type=ServerType.FABRIC)
    )
    install = InstallPlugin(
        uow=src_uow,
        file_store=src_store,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    await install(
        community_id=CommunityId(community),
        server_id=ServerId(src_id),
        filename="long-id.jar",
        display_name="long-id",
        content=io.BytesIO(_fabric_jar_filled_by_its_id(32)),
    )
    export = ExportServer(uow=src_uow, clock=FakeClock(_NOW), file_store=src_store)
    archive = await _drain(
        (
            await export(
                community_id=CommunityId(community), server_id=ServerId(src_id)
            )
        ).stream
    )

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )

    [plugin] = await dst_uow.plugins.list_for_server(server.id)
    assert plugin.display_name == "long-id"


@pytest.mark.parametrize("name", _ISSUE_5020_SERVERS)
async def test_the_export_of_a_server_given_the_crafted_jars_imports(name: str) -> None:
    # Up to 2 MiB in one manifest field, or 20 jars of 128 KB each: rows that stored
    # them whole would take the export past the import's 2 MiB cap.
    community, src_id = uuid.uuid4(), uuid.uuid4()
    src_uow, src_store = FakeUnitOfWork(), FakeFileStore()
    src_uow.servers.seed(
        _server(community_id=community, server_id=src_id, server_type=ServerType.FABRIC)
    )
    install = InstallPlugin(
        uow=src_uow,
        file_store=src_store,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    jars = _issue_5020_jars(name)
    for i, jar in enumerate(jars):
        await install(
            community_id=CommunityId(community),
            server_id=ServerId(src_id),
            filename=f"probe-{i:02d}.jar",
            display_name="probe",
            content=io.BytesIO(jar),
        )
    export = ExportServer(uow=src_uow, clock=FakeClock(_NOW), file_store=src_store)
    archive = await _drain(
        (
            await export(
                community_id=CommunityId(community), server_id=ServerId(src_id)
            )
        ).stream
    )

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )

    source = await src_uow.plugins.list_for_server(ServerId(src_id))
    copied = await dst_uow.plugins.list_for_server(server.id)
    ids = sorted(p.mod_identifier or "" for p in source)
    assert len(ids) == len(jars)
    assert all(ids)
    assert sorted(p.mod_identifier or "" for p in copied) == ids


async def test_import_old_archive_without_plugins_succeeds() -> None:
    # An archive whose descriptor has no "plugins" key imports with no plugin rows.
    community = uuid.uuid4()
    dst_uow = FakeUnitOfWork()
    dst_store = FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip({EXPORT_METADATA_FILENAME: _metadata(), "world/level.dat": b"\x00"})
    server = await imp(
        community_id=CommunityId(community),
        name="fresh",
        content=io.BytesIO(archive),
    )
    imported_plugins = await dst_uow.plugins.list_for_server(server.id)
    assert imported_plugins == []


async def test_import_refuses_the_name_before_reading_the_archive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def read(*args: object, **kwargs: object) -> object:
        raise AssertionError("the archive was read")

    monkeypatch.setattr(export_import, "run_archive_validation", read)
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    with pytest.raises(InvalidServerNameError):
        await imp(
            community_id=CommunityId(uuid.uuid4()),
            name="a\x00b",
            content=io.BytesIO(_zip({EXPORT_METADATA_FILENAME: _metadata()})),
        )
    assert len(dst_uow.servers.by_id) == 0


def _plugin_entry(**overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "rel_path": "mods/fabric-api.jar",
        "filename": "fabric-api.jar",
        "display_name": "Fabric API",
    }
    entry.update(overrides)
    return entry


async def _imported_plugin(entry: dict[str, object]) -> ServerPlugin:
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    server = await imp(
        community_id=CommunityId(uuid.uuid4()),
        name="imported",
        content=io.BytesIO(
            _zip(
                {
                    EXPORT_METADATA_FILENAME: _metadata(
                        server_type="fabric", plugins=[entry]
                    )
                }
            )
        ),
    )
    [plugin] = await dst_uow.plugins.list_for_server(server.id)
    return plugin


# The archive's display name is not one the importing user typed, so a name the
# display-name rule refuses is made to fit it rather than refused: each character
# the rule refuses is replaced with ``_``, the result is cut to 200 characters,
# and a blank one gives way to the file's name less its extension.
@pytest.mark.parametrize(
    ("overrides", "stored"),
    [
        pytest.param({"display_name": "Fabric\nAPI"}, "Fabric_API", id="c0"),
        pytest.param({"display_name": "Fabric\x85API"}, "Fabric_API", id="c1"),
        pytest.param(
            {"display_name": "Fabric\ud800API"}, "Fabric_API", id="lone-surrogate"
        ),
        pytest.param({"display_name": "Fabric\u2028API"}, "Fabric_API", id="u+2028"),
        pytest.param({"display_name": "Fabric\u2029API"}, "Fabric_API", id="u+2029"),
        pytest.param({"display_name": "  Fabric API  "}, "Fabric API", id="stripped"),
        pytest.param({"display_name": "x" * 250}, "x" * 200, id="cut-to-200"),
        pytest.param(
            {"display_name": "x" * 199 + " y"}, "x" * 199, id="cut-then-stripped"
        ),
        pytest.param({"display_name": ""}, "fabric-api", id="empty"),
        pytest.param({"display_name": " \t "}, "fabric-api", id="blank"),
        # One that renders as empty gives way the same way.
        pytest.param({"display_name": "\u200b"}, "fabric-api", id="renders-empty"),
        pytest.param(
            {"display_name": "", "filename": "a\x85b.jar"},
            "a_b",
            id="stem-of-the-sanitised-filename",
        ),
        pytest.param(
            {"display_name": "", "filename": "  .jar"}, ".jar", id="blank-stem"
        ),
    ],
)
async def test_import_fits_a_plugin_display_name_to_the_rule(
    overrides: dict[str, object], stored: str
) -> None:
    plugin = await _imported_plugin(_plugin_entry(**overrides))
    assert plugin.display_name == stored
    assert checked_display_name(plugin.display_name) == plugin.display_name


async def test_import_fits_a_missing_plugin_display_name_to_the_rule() -> None:
    entry = _plugin_entry()
    del entry["display_name"]
    plugin = await _imported_plugin(entry)
    assert plugin.display_name == "fabric-api"


async def test_import_treats_a_null_plugin_display_name_as_missing() -> None:
    # Not the text ``None``.
    plugin = await _imported_plugin(_plugin_entry(display_name=None))
    assert plugin.display_name == "fabric-api"


# The archive's file name gets the catalog's treatment: the basename, with each
# character the upload rule refuses replaced with ``_``. Its ``rel_path`` names
# the archive member the file is, so it is kept as it is.
@pytest.mark.parametrize(
    ("filename", "stored"),
    [
        pytest.param("a\x85b.jar", "a_b.jar", id="c1"),
        pytest.param("a\ud800b.jar", "a_b.jar", id="lone-surrogate"),
        pytest.param("a\uffffb.jar", "a_b.jar", id="u+ffff"),
        pytest.param("a\u2028b.jar", "a_b.jar", id="u+2028"),
        pytest.param("../../evil.jar", "evil.jar", id="traversal"),
        pytest.param("a\\..\\evil.jar", "evil.jar", id="backslash"),
    ],
)
async def test_import_sanitises_a_plugin_filename(filename: str, stored: str) -> None:
    plugin = await _imported_plugin(_plugin_entry(filename=filename))
    assert plugin.filename == stored
    assert plugin.rel_path == "mods/fabric-api.jar"


def _nested(levels: int) -> object:
    """A value ``levels`` levels deep, a string in lists, the string one level."""

    value: object = "a"
    for _ in range(levels - 1):
        value = [value]
    return value


# A plugin entry whose file name is still refused once sanitised, or whose
# ``rel_path`` is no safe relative path, refuses the whole import before the row
# is created.
@pytest.mark.parametrize(
    "entry",
    [
        # 247 bytes, in the file name or in the path a disable renames, leave no room
        # for the ``.disabled`` it adds.
        pytest.param(_plugin_entry(filename="a" * 243 + ".jar"), id="filename-247"),
        pytest.param(
            _plugin_entry(rel_path="mods/" + "a" * 243 + ".jar"), id="rel-path-247"
        ),
        pytest.param(_plugin_entry(filename=".."), id="dotdot"),
        pytest.param(_plugin_entry(filename=""), id="empty-filename"),
        pytest.param(_plugin_entry(filename="   "), id="blank-filename"),
        pytest.param(_plugin_entry(filename=5), id="filename-not-a-string"),
        pytest.param(
            {"rel_path": "mods/fabric-api.jar", "display_name": "x"},
            id="no-filename",
        ),
        pytest.param(_plugin_entry(rel_path="../escape.jar"), id="rel-path-dotdot"),
        pytest.param(_plugin_entry(rel_path="/mods/a.jar"), id="rel-path-absolute"),
        pytest.param(_plugin_entry(rel_path="mods/a\nb.jar"), id="rel-path-c0"),
        pytest.param(_plugin_entry(rel_path=["mods"]), id="rel-path-not-a-string"),
        pytest.param(
            {"filename": "fabric-api.jar", "display_name": "x"}, id="no-rel-path"
        ),
        pytest.param("mods/fabric-api.jar", id="not-an-object"),
        # A plugin's file is one directly in the server's content directory, so a plugin
        # row names no other path: a remove or a toggle deletes or renames the path it
        # names.
        pytest.param(_plugin_entry(rel_path=""), id="rel-path-empty"),
        pytest.param(_plugin_entry(rel_path="."), id="rel-path-the-root"),
        pytest.param(_plugin_entry(rel_path="server.properties"), id="outside"),
        pytest.param(_plugin_entry(rel_path="mods"), id="the-content-dir"),
        pytest.param(_plugin_entry(rel_path="mods/"), id="empty-segment"),
        pytest.param(_plugin_entry(rel_path="mods/."), id="dot-segment"),
        pytest.param(_plugin_entry(rel_path="mods/.."), id="dotdot-segment"),
        pytest.param(_plugin_entry(rel_path="mods/sub/a.jar"), id="nested"),
        pytest.param(_plugin_entry(rel_path="./mods/a.jar"), id="dot-prefix"),
        pytest.param(_plugin_entry(rel_path="mods//a.jar"), id="double-slash"),
        pytest.param(_plugin_entry(rel_path="plugins/a.jar"), id="paper-dir"),
        # A lone surrogate has no UTF-8 encoding, so the row could not be stored.
        pytest.param(_plugin_entry(rel_path="mods/a\ud800b.jar"), id="rel-path-cs"),
        # Each enum field must hold one of its values.
        pytest.param(_plugin_entry(loader_type="shader"), id="loader-type"),
        pytest.param(_plugin_entry(source="curseforge"), id="source"),
        pytest.param(_plugin_entry(side="neither"), id="side"),
        pytest.param(_plugin_entry(side=None), id="side-null"),
        # Every other string is stored as it is, so it must be one that can be: no NUL,
        # which no stored text may carry, and no lone surrogate, at any depth.
        pytest.param(_plugin_entry(description="a\x00b"), id="nul"),
        pytest.param(_plugin_entry(mod_identifier="a\ud800"), id="cs"),
        pytest.param(_plugin_entry(provides=["a\x00"]), id="nul-in-a-list"),
        pytest.param(_plugin_entry(mc_versions=["\ud800"]), id="cs-in-a-list"),
        pytest.param(
            _plugin_entry(dependencies=[{"mod_identifier": "a\ud800b"}]),
            id="cs-in-a-dependency",
        ),
        pytest.param(
            _plugin_entry(catalog_dependencies=[{"title\x00": "x"}]),
            id="nul-in-a-key",
        ),
        pytest.param(_plugin_entry(source_project_id=5), id="not-a-string"),
        # A catalog id goes into the catalog's URL, so one longer than any catalog route
        # takes refuses the entry.
        pytest.param(
            _plugin_entry(source="modrinth", source_project_id="a" * 65),
            id="source-project-id-65",
        ),
        pytest.param(
            _plugin_entry(catalog_dependencies=[{"project_id": "a" * 65}]),
            id="catalog-dependency-project-id-65",
        ),
        pytest.param(
            _plugin_entry(
                dependencies=[{"mod_identifier": "lib", "project_id": "a" * 65}]
            ),
            id="dependency-project-id-65",
        ),
        # A JSON field nests at most 8 levels.
        pytest.param(
            _plugin_entry(dependencies=[{"a": _nested(7)}]), id="nests-9-levels"
        ),
        # Each JSON field is a list of what the plugin validation reads in it.
        pytest.param(_plugin_entry(dependencies="a"), id="dependencies-a-string"),
        pytest.param(_plugin_entry(dependencies=[1]), id="dependencies-of-numbers"),
        pytest.param(_plugin_entry(provides=5), id="provides-a-number"),
        pytest.param(_plugin_entry(mc_versions=[5]), id="mc-versions-of-numbers"),
        pytest.param(
            _plugin_entry(catalog_dependencies=5), id="catalog-dependencies-a-number"
        ),
        # ...and provided_versions an object of the lists of versions it compares.
        pytest.param(_plugin_entry(provided_versions=["a"]), id="versions-a-list"),
        pytest.param(
            _plugin_entry(provided_versions={"a": [1]}), id="versions-of-numbers"
        ),
        pytest.param(
            _plugin_entry(provided_versions={"a": "1.0"}), id="versions-not-lists"
        ),
        # A display name is fitted from the file's name when the entry's shows
        # nothing, so a file's name that shows nothing either refuses the entry.
        pytest.param(
            _plugin_entry(filename="\u200b", display_name=""),
            id="no-display-name",
        ),
    ],
)
async def test_import_refuses_an_unsafe_plugin_entry(entry: object) -> None:
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    with pytest.raises(InvalidExportMetadataError):
        await imp(
            community_id=CommunityId(uuid.uuid4()),
            name="imported",
            content=io.BytesIO(
                _zip(
                    {
                        EXPORT_METADATA_FILENAME: _metadata(
                            server_type="fabric", plugins=[entry]
                        )
                    }
                )
            ),
        )
    assert len(dst_uow.servers.by_id) == 0
    assert dst_uow.plugins.by_id == {}
    assert dst_store.files == {}


# A plugin row's file is a jar, the name the Files tab leaves to the Plugin API alone,
# so a ``rel_path`` that names no jar refuses the import.
@pytest.mark.parametrize("rel_path", ["plugins/Foo.zip", "plugins/Foo"])
async def test_import_refuses_a_plugin_rel_path_that_names_no_jar(
    rel_path: str,
) -> None:
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    with pytest.raises(InvalidExportMetadataError):
        await imp(
            community_id=CommunityId(uuid.uuid4()),
            name="imported",
            content=io.BytesIO(
                _zip(
                    {
                        EXPORT_METADATA_FILENAME: _metadata(
                            server_type="paper",
                            plugins=[_plugin_entry(rel_path=rel_path)],
                        )
                    }
                )
            ),
        )
    assert len(dst_uow.servers.by_id) == 0
    assert dst_uow.plugins.by_id == {}


async def test_import_refuses_metadata_nested_deeper_than_the_parser_goes() -> None:
    # ``json.loads`` raises RecursionError for these 40,000 bytes of brackets, under the
    # metadata cap.
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    metadata = _metadata(
        server_type="fabric", plugins=[_plugin_entry(provides="DEEP")]
    ).replace(b'"DEEP"', b"[" * 20_000 + b"]" * 20_000)
    with pytest.raises(InvalidExportMetadataError):
        await imp(
            community_id=CommunityId(uuid.uuid4()),
            name="imported",
            content=io.BytesIO(_zip({EXPORT_METADATA_FILENAME: metadata})),
        )
    assert len(dst_uow.servers.by_id) == 0
    assert dst_store.files == {}


async def test_import_refuses_two_plugin_entries_with_one_rel_path() -> None:
    # The second row would break UNIQUE(server_id, rel_path) after the server row had
    # committed, so the entries are refused before it.
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    entries = [_plugin_entry(), _plugin_entry(filename="other.jar")]
    with pytest.raises(InvalidExportMetadataError):
        await imp(
            community_id=CommunityId(uuid.uuid4()),
            name="imported",
            content=io.BytesIO(
                _zip(
                    {
                        EXPORT_METADATA_FILENAME: _metadata(
                            server_type="fabric", plugins=entries
                        )
                    }
                )
            ),
        )
    assert len(dst_uow.servers.by_id) == 0
    assert dst_store.files == {}


async def test_import_refuses_plugin_entries_on_a_server_type_without_plugins() -> None:
    # A vanilla server has no content directory, so no plugin entry names a file in it.
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    with pytest.raises(InvalidExportMetadataError):
        await imp(
            community_id=CommunityId(uuid.uuid4()),
            name="imported",
            content=io.BytesIO(
                _zip(
                    {
                        EXPORT_METADATA_FILENAME: _metadata(
                            server_type="vanilla", plugins=[_plugin_entry()]
                        )
                    }
                )
            ),
        )
    assert len(dst_uow.servers.by_id) == 0


# The entries an export of a plugin-capable server carries import as they are.
@pytest.mark.parametrize(
    ("server_type", "overrides"),
    [
        pytest.param(
            "fabric",
            {"rel_path": "mods/fabric-api.jar.disabled", "enabled": False},
            id="disabled",
        ),
        pytest.param("paper", {"rel_path": "plugins/fabric-api.jar"}, id="paper"),
        pytest.param(
            "fabric",
            {"loader_type": "plugin", "source": "geyser", "side": "client"},
            id="enums",
        ),
    ],
)
async def test_import_takes_a_plugin_entry_as_exported(
    server_type: str, overrides: dict[str, object]
) -> None:
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    entry = _plugin_entry(**overrides)
    server = await imp(
        community_id=CommunityId(uuid.uuid4()),
        name="imported",
        content=io.BytesIO(
            _zip(
                {
                    EXPORT_METADATA_FILENAME: _metadata(
                        server_type=server_type, plugins=[entry]
                    )
                }
            )
        ),
    )
    [plugin] = await dst_uow.plugins.list_for_server(server.id)
    assert plugin.rel_path == entry["rel_path"]
    assert plugin.enabled is entry.get("enabled", True)
    assert plugin.loader_type.value == entry.get("loader_type", "mod")
    assert plugin.source.value == entry.get("source", "local")
    assert plugin.side == entry.get("side", "both")


async def test_an_imported_plugin_row_keeps_at_most_128_dependency_entries() -> None:
    # The descriptor's entries are not parsed from a jar, so a crafted one can list more
    # than the parse of a jar keeps.
    dependencies = [
        {"mod_identifier": f"dep-{i}", "version_range": "", "required": True}
        for i in range(3189)
    ]

    plugin = await _imported_plugin(
        _plugin_entry(mod_identifier="evil", dependencies=dependencies)
    )

    assert plugin.dependencies == dependencies[:128]


async def test_an_imported_entry_with_a_mod_id_past_the_cap_has_no_manifest() -> None:
    # An install of a jar whose id is past the cap stores no manifest field, so its row
    # names no conflict and provides nothing; nor does the import of its entry. Its
    # catalog fields are not the manifest's.
    plugin = await _imported_plugin(
        _plugin_entry(
            mod_identifier="a" * 129,
            provides=["lib"],
            provided_versions={"a" * 129: ["1.0"], "lib": ["1.0"]},
            dependencies=[
                {
                    "mod_identifier": "lithium",
                    "version_range": "",
                    "required": False,
                    "conflict": True,
                }
            ],
            mc_versions=["1.21.1"],
            source_project_id="Pr0j0001",
        )
    )

    manifest_fields = (
        plugin.mod_identifier,
        plugin.provides,
        plugin.provided_versions,
        plugin.dependencies,
        plugin.mc_versions,
    )
    assert manifest_fields == (None, [], {}, [], [])
    assert plugin.source_project_id == "Pr0j0001"


async def test_a_plugin_imported_at_the_name_bound_can_be_disabled() -> None:
    # 246 bytes, the longest name the plugin rule admits, so the disabled file's is 255.
    # The export of the disabled plugin, whose ``rel_path`` carries the suffix, imports
    # again.
    community = CommunityId(uuid.uuid4())
    filename = "a" * 242 + ".jar"
    path = f"mods/{filename}"
    archive = _zip(
        {
            EXPORT_METADATA_FILENAME: _metadata(
                server_type="fabric",
                plugins=[_plugin_entry(filename=filename, rel_path=path)],
            ),
            path: b"jar",
        }
    )
    uow, store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(uow, store),
        file_store=store,
        calculator=CronsimNextRunCalculator(),
    )
    server = await imp(
        community_id=community, name="imported", content=io.BytesIO(archive)
    )
    [plugin] = await uow.plugins.list_for_server(server.id)

    disabled = await TogglePlugin(
        uow=uow, file_store=store, cache=FakePluginCacheStore(), clock=FakeClock(_NOW)
    )(community_id=community, server_id=server.id, plugin_id=plugin.id, enable=False)

    assert disabled.rel_path == f"{path}.disabled"
    assert store.files[f"{path}.disabled"] == b"jar"
    assert path not in store.files

    export = await ExportServer(uow=uow, clock=FakeClock(_NOW), file_store=store)(
        community_id=community, server_id=server.id
    )
    again_uow, again_store = FakeUnitOfWork(), FakeFileStore()
    again = await ImportServer(
        create_server=_create_server(again_uow, again_store),
        file_store=again_store,
        calculator=CronsimNextRunCalculator(),
    )(
        community_id=community,
        name="again",
        content=io.BytesIO(await _drain(export.stream)),
    )
    [plugin] = await again_uow.plugins.list_for_server(again.id)
    assert plugin.filename == filename
    assert plugin.rel_path == f"{path}.disabled"
    assert plugin.enabled is False


async def _export_archive(
    *, community: uuid.UUID, mod_identifier: str | None = None
) -> bytes:
    """Build an export archive from a fresh source server.

    ``mod_identifier`` seeds a single plugin row on the source server (e.g.
    ``"Geyser-Spigot"``); ``None`` (the default) exports with no plugins.
    """

    src_id = uuid.uuid4()
    src_uow = FakeUnitOfWork()
    src_uow.servers.seed(
        _server(community_id=community, server_id=src_id, server_type=ServerType.FABRIC)
    )
    if mod_identifier is not None:
        src_uow.plugins.seed(_plugin(server_id=src_id, mod_identifier=mod_identifier))
    export = ExportServer(
        uow=src_uow, clock=FakeClock(_NOW), file_store=FakeFileStore()
    )
    return await _drain(
        (
            await export(
                community_id=CommunityId(community), server_id=ServerId(src_id)
            )
        ).stream
    )


async def test_import_with_geyser_allocates_bedrock_port() -> None:
    community = uuid.uuid4()
    archive = await _export_archive(community=community, mod_identifier="Geyser-Spigot")

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        bedrock_port_range=_BEDROCK_RANGE,
        calculator=CronsimNextRunCalculator(),
    )
    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )
    assert dst_uow.servers.by_id[server.id].bedrock_port == 19132


async def test_import_without_geyser_does_not_allocate_bedrock_port() -> None:
    community = uuid.uuid4()
    archive = await _export_archive(community=community, mod_identifier="fabric-api")

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        bedrock_port_range=_BEDROCK_RANGE,
        calculator=CronsimNextRunCalculator(),
    )
    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )
    assert dst_uow.servers.by_id[server.id].bedrock_port is None


async def test_import_geyser_without_gate_leaves_port_unset() -> None:
    # bedrock_port_range None = the deployment gate is off (relay disabled or no
    # Bedrock capability): a re-created Geyser plugin must not allocate, but the
    # import itself still succeeds.
    community = uuid.uuid4()
    archive = await _export_archive(community=community, mod_identifier="Geyser-Spigot")

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )
    assert dst_uow.servers.by_id[server.id].bedrock_port is None
    imported_plugins = await dst_uow.plugins.list_for_server(server.id)
    assert len(imported_plugins) == 1


async def test_import_geyser_exhausted_bedrock_window_is_its_own_seed_failure() -> None:
    # Window exhaustion during the plugin-metadata import is a post-commit failure (the
    # server row and its working set already committed): it is a seed failure, which
    # names the server, since -- unlike an install-time abort -- a row already exists
    # here.
    community = uuid.uuid4()
    archive = await _export_archive(community=community, mod_identifier="Geyser-Spigot")

    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    other = _server(community_id=community, server_id=uuid.uuid4())
    other.bedrock_port = 19132
    dst_uow.servers.seed(other)
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        bedrock_port_range=PortRange(start=19132, end=19132),
        calculator=CronsimNextRunCalculator(),
    )
    with pytest.raises(CreationWithoutBedrockPortError):
        await imp(
            community_id=CommunityId(community),
            name="imported",
            content=io.BytesIO(archive),
        )
    # The row and its working set are already committed by the time the plugin
    # import runs (one commit, from create_server: the row); the plugin-import
    # transaction itself never reaches its own commit, nor does the end of the
    # creation behind it -- the abort signal is that the commit
    # count stops at 1 (the real UoW rolls the failed transaction back; the fake's
    # staged plugin add is not transactional, mirroring the install-path
    # exhaustion test's same caveat).
    [server] = [s for s in dst_uow.servers.by_id.values() if s.name.value == "imported"]
    assert server.bedrock_port is None
    assert dst_uow.commits == 1
    # Its jars have no plugin rows, so it cannot start.
    assert server.creation_incomplete is True


async def test_import_geyser_port_racer_is_seed_failed() -> None:
    # A concurrent allocation racer hitting the UNIQUE(bedrock_port) backstop (the
    # adapter translates the constraint violation to PortAlreadyTakenError at the UPDATE
    # execute site) is the same post-commit seed failure as exhaustion -- 503
    # ``seed_failed``, never an unmapped 500 -- since the server row is already
    # committed here, unlike the install paths' pre-commit 409 ``bedrock_port_taken``.
    class _RacerServerRepository(FakeServerRepository):
        # On this path ``update`` is called only by the Bedrock allocation write
        # (CreateServer uses ``add``), so raising here models the backstop firing.
        async def update(self, server: Server) -> None:
            raise PortAlreadyTakenError(str(server.bedrock_port))

    community = uuid.uuid4()
    archive = await _export_archive(community=community, mod_identifier="Geyser-Spigot")

    dst_uow = FakeUnitOfWork(servers=_RacerServerRepository())
    dst_store = FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        bedrock_port_range=_BEDROCK_RANGE,
        calculator=CronsimNextRunCalculator(),
    )
    with pytest.raises(WorkingSetSeedFailedError):
        await imp(
            community_id=CommunityId(community),
            name="imported",
            content=io.BytesIO(archive),
        )
    # Same abort signal as the exhaustion test: the plugin-import transaction
    # never reaches its own commit (count stays at 1, from create_server); the
    # real UoW rolls back the staged plugin rows and the failed port UPDATE
    # together (the fake's staged in-memory state is not transactional).
    assert dst_uow.commits == 1
    [server] = dst_uow.servers.by_id.values()
    assert server.creation_incomplete is True


async def test_import_geyser_does_not_clobber_concurrent_patch() -> None:
    """A concurrent PATCH between create-commit and plugin-import must survive.

    ``_import_plugins`` re-creates the exported Geyser plugin and calls
    ``allocate_bedrock_port_if_geyser``, which writes the whole server entity
    back to the DB. Without a re-fetch under the lifecycle lock, the stale
    server snapshot from create time clobbers a concurrent PATCH's changes
    to ``config`` or ``name``.
    """

    patched_config = {"memory": "4G", "patched": True}

    class _ConcurrentPatchUoW(FakeUnitOfWork):
        async def commit(self) -> None:
            await super().commit()
            if self.commits == 1:
                # Simulate a concurrent PATCH landing after the create commit
                # but before _import_plugins runs: overwrite the stored server's
                # config with the PATCH's payload, using replace() so the held
                # create-time snapshot stays stale.
                for sid, stored in list(self.servers.by_id.items()):
                    self.servers.by_id[sid] = replace(stored, config=patched_config)

    community = uuid.uuid4()
    archive = await _export_archive(community=community, mod_identifier="Geyser-Spigot")

    dst_uow = _ConcurrentPatchUoW()
    dst_store = FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        bedrock_port_range=_BEDROCK_RANGE,
        calculator=CronsimNextRunCalculator(),
    )
    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )

    stored = dst_uow.servers.by_id[server.id]
    assert stored.config == patched_config
    assert stored.bedrock_port == 19132
    # The returned server must carry the current state (API response fidelity):
    # __call__ returns the re-fetched entity, not the stale create-time snapshot.
    assert server.config == patched_config
    assert server.bedrock_port == 19132


async def test_import_plugins_takes_lifecycle_lock() -> None:
    """_import_plugins runs inside the per-server lifecycle lock: the hold the composed
    CreateServer takes."""

    community = uuid.uuid4()
    archive = await _export_archive(community=community, mod_identifier="Geyser-Spigot")

    dst_uow = FakeUnitOfWork()
    dst_store = FakeFileStore()
    lock = FakeLifecycleLock()
    # One timeline for the lock and the plugin-row insert: the rows are re-created
    # inside the hold so a concurrent PATCH's whole-entity write-back cannot clobber
    # them. Asserting only [acquire, release] cannot see where the insert lands.
    dst_uow.plugins.events = lock.events
    imp = ImportServer(
        create_server=replace(_create_server(dst_uow, dst_store), lifecycle_lock=lock),
        file_store=dst_store,
        bedrock_port_range=_BEDROCK_RANGE,
        calculator=CronsimNextRunCalculator(),
    )
    server = await imp(
        community_id=CommunityId(community),
        name="imported",
        content=io.BytesIO(archive),
    )

    # The plugin insert falls strictly between acquire and release: a mutation
    # that ran the inserts outside the hold would still acquire/release and pass
    # an endpoint-only assert.
    ev = lock.events
    assert (server.id, "add-plugin") in ev, ev
    insert_at = ev.index((server.id, "add-plugin"))
    assert (
        ev.index((server.id, "acquire")) < insert_at < ev.index((server.id, "release"))
    )


async def test_import_plugins_that_lost_the_lock_commits_no_plugin_rows() -> None:
    # The plugin rows (and a Geyser's port) are committed under the lifecycle lock,
    # which can be lost before the commit. The server already exists by then, so the
    # loss is the seed failure the port errors are: a retry would only meet the name the
    # first attempt took.
    community = uuid.uuid4()
    archive = await _export_archive(community=community, mod_identifier="Geyser-Spigot")

    async def _import(dst_uow: FakeUnitOfWork, lock: FakeLifecycleLock) -> None:
        dst_store = FakeFileStore()
        await ImportServer(
            create_server=replace(
                _create_server(dst_uow, dst_store), lifecycle_lock=lock
            ),
            file_store=dst_store,
            bedrock_port_range=_BEDROCK_RANGE,
            calculator=CronsimNextRunCalculator(),
        )(
            community_id=CommunityId(community),
            name="imported",
            content=io.BytesIO(archive),
        )

    held_uow = FakeUnitOfWork()
    await _import(held_uow, FakeLifecycleLock())
    lost_uow = FakeUnitOfWork()
    lost = FakeLifecycleLock()
    # The row commit's and the seed's checks pass (the archive has no member to
    # publish); the plugin commit's is lost.
    lost.checks_before_loss = 2
    with pytest.raises(WorkingSetSeedFailedError) as exc_info:
        await _import(lost_uow, lost)

    assert isinstance(exc_info.value.__cause__, LifecycleLockLostError)
    # The loss stops the plugin rows' commit, and the end of the creation after it.
    assert lost_uow.commits == held_uow.commits - 2


async def test_import_publishes_inside_the_lock_its_create_took() -> None:
    # Each member's write publishes on its own, so a start admitted mid-publish would
    # hydrate the archive half-written. The publish runs in the hold the composed
    # CreateServer took before its row committed, with no release in between, and
    # confirms the lock before each write.
    community = uuid.uuid4()
    dst_uow = FakeUnitOfWork()
    dst_store = FakeFileStore()
    lock = FakeLifecycleLock()
    dst_uow.servers.events = lock.events
    dst_store.events = lock.events
    imp = ImportServer(
        create_server=replace(_create_server(dst_uow, dst_store), lifecycle_lock=lock),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip(
        {
            EXPORT_METADATA_FILENAME: _metadata(),
            "world/level.dat": b"level",
            "world/region/r.0.0.mca": b"region",
        }
    )

    server = await imp(
        community_id=CommunityId(community), name="fresh", content=io.BytesIO(archive)
    )

    ev = lock.events
    assert [e for e in ev if e[1] in {"acquire", "release"}] == [
        (server.id, "acquire"),
        (server.id, "release"),
    ], ev
    acquire_at = ev.index((server.id, "acquire"))
    release_at = ev.index((server.id, "release"))
    assert acquire_at < ev.index((server.id, "add-server")), ev
    writes = [i for i, e in enumerate(ev) if e == (server.id, "write-file")]
    # The create's server.properties seed, then the two members.
    assert len(writes) == 3, ev
    assert writes[-1] < release_at, ev
    assert all(ev[i - 1] == (server.id, "check") for i in writes), ev


async def test_import_reads_its_entries_before_the_lock_and_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The read of the entries to publish can wait for the archive-validation pool, so it
    # runs before the creation takes the lifecycle lock and its pooled connection, and a
    # failure of it leaves no row. Each read of the entries notes how far the lock's
    # timeline had got when it finished.
    community = uuid.uuid4()
    dst_uow = FakeUnitOfWork()
    dst_store = FakeFileStore()
    lock = FakeLifecycleLock()
    dst_uow.servers.events = lock.events
    reads_done_at: list[int] = []

    def entries(*args: Any, **kwargs: Any) -> Iterator[tuple[str, int]]:
        yield from _archive_entries(*args, **kwargs)
        reads_done_at.append(len(lock.events))

    # The dry run, and the read that spills the entries.
    monkeypatch.setattr(export_import, "_archive_entries", entries)
    monkeypatch.setattr(files, "_archive_entries", entries)
    imp = ImportServer(
        create_server=replace(_create_server(dst_uow, dst_store), lifecycle_lock=lock),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip({EXPORT_METADATA_FILENAME: _metadata(), "world/level.dat": b"x"})

    server = await imp(
        community_id=CommunityId(community), name="fresh", content=io.BytesIO(archive)
    )

    # The dry run and the read of the entries to publish, both before acquire.
    acquire_at = lock.events.index((server.id, "acquire"))
    assert len(reads_done_at) == 2, reads_done_at
    assert all(at <= acquire_at for at in reads_done_at), (reads_done_at, lock.events)


async def test_import_that_lost_the_lock_before_its_publish_writes_no_member() -> None:
    # A lock lost after the seed stops the publish before its first member's write; the
    # row stands, so it is the seed failure.
    community = uuid.uuid4()
    dst_uow = FakeUnitOfWork()
    dst_store = FakeFileStore()
    lock = FakeLifecycleLock()
    # The row commit's and the seed's checks pass; the first member's is lost.
    lock.checks_before_loss = 2
    imp = ImportServer(
        create_server=replace(_create_server(dst_uow, dst_store), lifecycle_lock=lock),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip({EXPORT_METADATA_FILENAME: _metadata(), "world/level.dat": b"x"})

    with pytest.raises(WorkingSetSeedFailedError) as exc_info:
        await imp(
            community_id=CommunityId(community),
            name="fresh",
            content=io.BytesIO(archive),
        )

    assert isinstance(exc_info.value.__cause__, LifecycleLockLostError)
    assert set(dst_store.files) == {"server.properties"}
    assert len(dst_uow.servers.by_id) == 1


# The archive publishes verbatim, so a member named ``server.properties/x`` would stand
# a DIRECTORY where the platform publishes a file. It is refused as the files-API doors
# refuse it, 422 ``platform_managed_path``, in the pre-commit validate pass, so a
# hostile archive leaves NO server row behind.


async def test_import_member_under_root_properties_creates_no_row() -> None:
    community = uuid.uuid4()
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip(
        {
            EXPORT_METADATA_FILENAME: _metadata(),
            "server.properties/notes.txt": b"X",
        }
    )

    with pytest.raises(InvalidFilePathError) as caught:
        await imp(
            community_id=CommunityId(community),
            name="fresh",
            content=io.BytesIO(archive),
        )
    assert caught.value.reason == "platform_managed_path"
    # Refused BEFORE the row is created: no row, nothing written.
    assert len(dst_uow.servers.by_id) == 0
    assert dst_store.files == {}


async def test_import_member_under_a_nested_properties_dir_is_published() -> None:
    # Only the ROOT name is guarded. The archive root IS the server root, so the
    # member path is already the joined target; a member under a NESTED
    # ``server.properties`` directory is ordinary user data and still imports.
    community = uuid.uuid4()
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip(
        {
            EXPORT_METADATA_FILENAME: _metadata(),
            "backups/server.properties/notes.txt": b"X",
        }
    )

    await imp(
        community_id=CommunityId(community),
        name="fresh",
        content=io.BytesIO(archive),
    )
    assert dst_store.files["backups/server.properties/notes.txt"] == b"X"


# ``.mcsd_generation`` is the Worker's generation marker. A member at that root
# name -- or under it, or carrying its prefix -- would publish a Worker-private
# entry into the new server's store, and as a directory it fails every hydrate.
# The archive is refused with 422 ``reserved_name`` in the pre-commit validate
# pass rather than the member being dropped silently, so no row is left behind.


@pytest.mark.parametrize(
    "member", [".mcsd_generation", ".mcsd_generation/stray.txt", ".mcsd_generation-1"]
)
async def test_import_member_at_the_reserved_marker_name_creates_no_row(
    member: str,
) -> None:
    community = uuid.uuid4()
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip({EXPORT_METADATA_FILENAME: _metadata(), member: b"X"})

    with pytest.raises(InvalidFilePathError) as caught:
        await imp(
            community_id=CommunityId(community),
            name="fresh",
            content=io.BytesIO(archive),
        )
    assert caught.value.reason == "reserved_name"
    assert len(dst_uow.servers.by_id) == 0
    assert dst_store.files == {}


@pytest.mark.parametrize("member", [".mcsd_generation/", "./.mcsd_generation-cache/"])
async def test_import_directory_member_at_the_reserved_marker_name_creates_no_row(
    member: str,
) -> None:
    # A zip directory header carries no bytes and the write pass skips it, so it
    # never reaches the per-file guard; it is refused all the same, not dropped.
    community = uuid.uuid4()
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip({EXPORT_METADATA_FILENAME: _metadata(), member: b""})

    with pytest.raises(InvalidFilePathError) as caught:
        await imp(
            community_id=CommunityId(community),
            name="fresh",
            content=io.BytesIO(archive),
        )
    assert caught.value.reason == "reserved_name"
    assert len(dst_uow.servers.by_id) == 0
    assert dst_store.files == {}


async def test_import_nested_directory_member_with_the_marker_name_is_accepted() -> (
    None
):
    community = uuid.uuid4()
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip(
        {
            EXPORT_METADATA_FILENAME: _metadata(),
            "world/.mcsd_generation/": b"",
            "world/level.dat": b"L",
        }
    )

    await imp(
        community_id=CommunityId(community),
        name="fresh",
        content=io.BytesIO(archive),
    )
    assert len(dst_uow.servers.by_id) == 1
    assert dst_store.files["world/level.dat"] == b"L"


async def test_import_member_under_a_nested_marker_name_is_published() -> None:
    community = uuid.uuid4()
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip(
        {EXPORT_METADATA_FILENAME: _metadata(), "world/.mcsd_generation": b"X"}
    )

    await imp(
        community_id=CommunityId(community),
        name="fresh",
        content=io.BytesIO(archive),
    )
    assert dst_store.files["world/.mcsd_generation"] == b"X"


# An import publishes every member as a name of the new working set, so a member the
# Worker could not snapshot, or a name no backend can hold, is refused in the pre-commit
# validate pass and no row is left behind. Of the characters a files-API door refuses,
# only the control characters no write can name are refused here: an export carries
# whatever names its working set held, and importing it again must take them.


def _deep(directories: int) -> str:
    return "/".join(["d"] * directories + ["f"])


def _exactly(size: int) -> str:
    parts: list[str] = []
    while size > 201:
        parts.append("p" * 200)
        size -= 201
    return "/".join([*parts, "p" * size])


@pytest.mark.parametrize(
    ("member", "reason"),
    [
        (_deep(129), "path_too_deep"),
        ("world/" + "n" * 256, "name_too_long"),
        (_exactly(848), "path_too_long"),
    ],
)
async def test_import_member_the_rule_refuses_creates_no_row(
    member: str, reason: str
) -> None:
    community = uuid.uuid4()
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip({EXPORT_METADATA_FILENAME: _metadata(), member: b"X"})

    with pytest.raises(InvalidFilePathError) as caught:
        await imp(
            community_id=CommunityId(community),
            name="fresh",
            content=io.BytesIO(archive),
        )
    assert caught.value.reason == reason
    assert len(dst_uow.servers.by_id) == 0
    assert dst_store.files == {}


# A member that names the working-set root is no file the publish can write, so
# it is refused before the row is created, with no row and no file left behind.
@pytest.mark.parametrize("member", [".", "./."])
async def test_import_member_naming_the_root_creates_no_row(member: str) -> None:
    community = uuid.uuid4()
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip({EXPORT_METADATA_FILENAME: _metadata(), "a.txt": b"A", member: b"X"})

    with pytest.raises(UnnamableImportMemberError):
        await imp(
            community_id=CommunityId(community),
            name="fresh",
            content=io.BytesIO(archive),
        )
    assert len(dst_uow.servers.by_id) == 0
    assert dst_store.files == {}


@pytest.mark.parametrize(
    "member", [_deep(128), "world/" + "n" * 255, _exactly(847), "a\\b", "a\x85b"]
)
async def test_import_member_the_rule_admits_is_published(member: str) -> None:
    community = uuid.uuid4()
    dst_uow, dst_store = FakeUnitOfWork(), FakeFileStore()
    imp = ImportServer(
        create_server=_create_server(dst_uow, dst_store),
        file_store=dst_store,
        calculator=CronsimNextRunCalculator(),
    )
    archive = _zip({EXPORT_METADATA_FILENAME: _metadata(), member: b"X"})

    await imp(
        community_id=CommunityId(community), name="fresh", content=io.BytesIO(archive)
    )
    assert dst_store.files[member] == b"X"
