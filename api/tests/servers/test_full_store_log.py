"""A write that a full store refuses leaves its cause in the log.

The fs store leaves a full disk (``ENOSPC``) as the raw ``OSError``, and the
``FileStore`` seam passes it through. A create, an import and a port change each
answer it 503 ``seed_failed``, a reason that names no cause, so their WARNING is
the one line that can name it.

Driven through the use cases over the servers fakes, with the file store's write
of one file raising what the fs store raises for a full disk.
"""

from __future__ import annotations

import datetime as dt
import errno
import io
import json
import logging
import os
import uuid
import zipfile
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from mc_server_dashboard_api.servers.adapters.cronsim_next_run_calculator import (
    CronsimNextRunCalculator,
)
from mc_server_dashboard_api.servers.application.export_import import (
    EXPORT_FORMAT_VERSION,
    EXPORT_METADATA_FILENAME,
    ImportServer,
)
from mc_server_dashboard_api.servers.application.manage_server import (
    CreateServer,
    UpdateServer,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import WorkingSetSeedFailedError
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from tests.servers.fakes import (
    FakeClock,
    FakeFileStore,
    FakeUnitOfWork,
    FakeVersionValidator,
)

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.UTC)
_PORTS = PortRange(start=25565, end=25664)
# Where the fs store stages a file it writes.
_STAGE = "/data/storage/communities/c/servers/s/incoming/write-0"


class _FullStore(FakeFileStore):
    """Writes succeed except the one of ``full_at``, which the disk refuses."""

    def __init__(self, full_at: str) -> None:
        super().__init__()
        self.full_at = full_at

    async def write_file(self, **kwargs: Any) -> None:
        if kwargs["rel_path"] == self.full_at:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), _STAGE)
        await super().write_file(**kwargs)


async def _grant_all(*_args: object, **_kwargs: object) -> bool:
    return True


def _create_server(uow: FakeUnitOfWork, store: FakeFileStore) -> CreateServer:
    return CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=store,
        port_range=_PORTS,
    )


async def _create(uow: FakeUnitOfWork, community: CommunityId) -> None:
    await _create_server(uow, _FullStore("server.properties"))(
        community_id=community,
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )


async def _import(uow: FakeUnitOfWork, community: CommunityId) -> None:
    # The creation's own seed lands; the disk fills during the archive's files.
    store = _FullStore("world/level.dat")
    metadata = {
        "format": EXPORT_FORMAT_VERSION,
        "name": "exported",
        "mc_edition": "java",
        "mc_version": "1.21.1",
        "server_type": "vanilla",
        "exported_at": _NOW.isoformat(),
    }
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, mode="w") as zf:
        zf.writestr(EXPORT_METADATA_FILENAME, json.dumps(metadata))
        zf.writestr("world/level.dat", b"\x00")
    await ImportServer(
        create_server=_create_server(uow, store),
        file_store=store,
        calculator=CronsimNextRunCalculator(),
    )(community_id=community, name="imported", content=io.BytesIO(archive.getvalue()))


async def _change_port(uow: FakeUnitOfWork, community: CommunityId) -> None:
    server = Server(
        id=ServerId.new(),
        community_id=community,
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        game_port=25565,
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )
    uow.servers.seed(server)
    store = _FullStore("server.properties")
    store.files["server.properties"] = b"server-port=25565\n"
    await UpdateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        file_store=store,
        port_range=_PORTS,
        min_interval_seconds=0,
        token_generator=lambda: "tok",
    )(
        community_id=community,
        server_id=server.id,
        game_port=25570,
        authorize=_grant_all,
    )


@pytest.mark.parametrize(
    "operation",
    [_create, _import, _change_port],
    ids=["create", "import", "port-change"],
)
async def test_a_full_store_leaves_one_line_naming_enospc_and_the_path(
    operation: Callable[[FakeUnitOfWork, CommunityId], Awaitable[None]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO):
        with pytest.raises(WorkingSetSeedFailedError):
            await operation(FakeUnitOfWork(), CommunityId(uuid.uuid4()))

    naming = [
        record.getMessage()
        for record in caplog.records
        if os.strerror(errno.ENOSPC) in record.getMessage()
    ]
    assert len(naming) == 1, [record.getMessage() for record in caplog.records]
    assert _STAGE in naming[0]
