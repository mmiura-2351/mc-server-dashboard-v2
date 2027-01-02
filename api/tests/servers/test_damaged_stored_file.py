"""Replacing a stored file that the object store has damaged (issue #6446).

SeaweedFS 4.59 answers ``CopyObject`` with a 500 for an object that lost a chunk,
and keeps answering the rest of the store. An edit copies the content it replaces
into the file's history first, so that copy failing must not keep a good copy
from replacing the file. A store that is out fails the edit as before.

Each test drives the real use case over the real seam and the real
:class:`ObjectStorage`, on the in-memory S3 stub with the fault injected; only the
database is a fake. The damaged object answers ``HEAD`` and answers ``CopyObject``
with a 5xx. Its ``GET`` fails, as it does once the lost chunk is the first one the
file reads, except for the delete: the delete reads the first chunk to tell a file
from a folder, so it gets past that read only while that chunk is intact.
"""

from __future__ import annotations

import datetime as dt
import io
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from mc_server_dashboard_api.servers.adapters.file_store import (
    StorageFileStoreAdapter,
)
from mc_server_dashboard_api.servers.application.files import (
    DeleteFile,
    RenameFile,
    UploadFile,
    WriteFile,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    ServerFileNotFoundError,
    ServerFileStorageUnavailableError,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.errors import (
    ObjectStoreUnavailableError,
    ObjectStoreUnreachableError,
)
from tests.servers.fakes import FakeControlPlane, FakeUnitOfWork
from tests.storage.fake_s3 import FakeS3Store
from tests.storage.faulty_s3 import Fault, Faults, faulty_s3_factory

_NOW = dt.datetime(2027, 1, 2, 12, 0, tzinfo=dt.timezone.utc)
_FILE = "config/a.txt"
_OLD = b"old content"
_GOOD = b"a good copy"


class _Rig:
    """An at-rest server holding ``_FILE``, its store behind the fault switch."""

    def __init__(self) -> None:
        self.faults = Faults()
        self.backing = FakeS3Store()
        self.files = StorageFileStoreAdapter(
            storage=ObjectStorage(faulty_s3_factory(self.backing, self.faults))
        )
        self.uow = FakeUnitOfWork()
        self.server = Server(
            id=ServerId.new(),
            community_id=CommunityId(uuid.uuid4()),
            name=ServerName("survival"),
            mc_edition="java",
            mc_version="1.21.1",
            server_type=ServerType.VANILLA,
            config={},
            desired_state=DesiredState.STOPPED,
            observed_state=ObservedState.STOPPED,
            observed_at=_NOW,
            assigned_worker_id=None,
            created_at=_NOW,
            updated_at=_NOW,
        )
        self.uow.servers.seed(self.server)

    @property
    def scope(self) -> dict[str, Any]:
        return {"community_id": self.server.community_id, "server_id": self.server.id}

    async def read(self, rel_path: str) -> bytes:
        return await self.files.read_file(**self.scope, rel_path=rel_path)


async def _rig() -> _Rig:
    rig = _Rig()
    await rig.files.write_file(**rig.scope, rel_path=_FILE, content=_OLD)
    return rig


def _is_the_file(key: str) -> bool:
    return "/snapshots/" in key and key.endswith("/" + _FILE)


def _damaged(op: str, key: str) -> bool:
    """The file's copy is answered with a fault, and its read fails."""

    return op in ("copy_object", "get_object") and _is_the_file(key)


def _damaged_past_its_first_chunk(op: str, key: str) -> bool:
    """The file's copy is answered with a fault, and it reads."""

    return op == "copy_object" and _is_the_file(key)


def _upload(rig: _Rig) -> Awaitable[object]:
    return UploadFile(uow=rig.uow, file_store=rig.files)(
        **rig.scope,
        dir_path="config",
        filename="a.txt",
        content=io.BytesIO(_GOOD),
        extract=False,
    )


def _save(rig: _Rig) -> Awaitable[object]:
    save = WriteFile(
        uow=rig.uow, control_plane=FakeControlPlane(), file_store=rig.files
    )
    return save(**rig.scope, rel_path=_FILE, content=_GOOD)


def _delete(rig: _Rig) -> Awaitable[object]:
    return DeleteFile(uow=rig.uow, file_store=rig.files)(**rig.scope, rel_path=_FILE)


def _rename(rig: _Rig) -> Awaitable[object]:
    return RenameFile(uow=rig.uow, file_store=rig.files)(
        **rig.scope, from_path=_FILE, to_path="config/b.txt"
    )


def _not_kept(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The WARNINGs that name the file as one whose old content was not kept."""

    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "file history" in record.getMessage()
        and repr(_FILE) in record.getMessage()
    ]


async def test_uploading_a_good_copy_over_a_damaged_file_replaces_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rig = await _rig()
    rig.faults.when = _damaged

    with caplog.at_level(logging.WARNING):
        await _upload(rig)

    rig.faults.clear()
    assert await rig.read(_FILE) == _GOOD
    assert await rig.files.list_versions(**rig.scope, rel_path=_FILE) == []
    assert len(_not_kept(caplog)) == 1


@pytest.mark.parametrize(
    ("edit", "damage"),
    [
        pytest.param(_save, _damaged, id="save"),
        pytest.param(_delete, _damaged_past_its_first_chunk, id="delete"),
    ],
)
async def test_a_damaged_file_can_be_saved_over_and_deleted(
    edit: Callable[[_Rig], Awaitable[object]],
    damage: Fault,
    caplog: pytest.LogCaptureFixture,
) -> None:
    rig = await _rig()
    rig.faults.when = damage

    with caplog.at_level(logging.WARNING):
        await edit(rig)

    rig.faults.clear()
    if edit is _save:
        assert await rig.read(_FILE) == _GOOD
    else:
        with pytest.raises(ServerFileNotFoundError):
            await rig.read(_FILE)
    assert await rig.files.list_versions(**rig.scope, rel_path=_FILE) == []
    assert len(_not_kept(caplog)) == 1


def _out_from_the_first_copy(fails: Fault) -> Fault:
    """The store goes out at the edit's first copy: from then on, each call that
    ``fails`` picks fails."""

    out = False

    def _fault(op: str, key: str) -> bool:
        nonlocal out
        out = out or op == "copy_object"
        return out and fails(op, key)

    return _fault


# As measured on SeaweedFS 4.59.
_OUTAGES: dict[str, tuple[type[Exception], Fault]] = {
    # Stopped, restarting or frozen: no answer to any call.
    "stopped": (ObjectStoreUnreachableError, lambda op, key: True),
    # Its filer down: every call is answered with a 5xx.
    "filer-down": (ObjectStoreUnavailableError, lambda op, key: True),
    # Its volume server down: every call that reads or writes data fails, while
    # HEAD, LIST and DELETE still answer.
    "volume-down": (
        ObjectStoreUnavailableError,
        lambda op, key: (
            op in ("copy_object", "get_object", "put_object", "upload_multipart")
        ),
    ),
    # A full disk: every call that writes data is answered with a 5xx.
    "disk-full": (
        ObjectStoreUnavailableError,
        lambda op, key: op in ("copy_object", "put_object", "upload_multipart"),
    ),
}


@pytest.mark.parametrize("outage", list(_OUTAGES))
@pytest.mark.parametrize("edit", ["upload", "save", "delete", "rename"])
async def test_with_the_store_out_an_edit_answers_the_outage_and_replaces_nothing(
    edit: str, outage: str, caplog: pytest.LogCaptureFixture
) -> None:
    rig = await _rig()
    rig.faults.error, fails = _OUTAGES[outage]
    rig.faults.when = _out_from_the_first_copy(fails)

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(ServerFileStorageUnavailableError),
    ):
        await {"upload": _upload, "save": _save, "delete": _delete, "rename": _rename}[
            edit
        ](rig)

    rig.faults.clear()
    assert await rig.read(_FILE) == _OLD
    with pytest.raises(ServerFileNotFoundError):
        await rig.read("config/b.txt")
    assert _not_kept(caplog) == []
