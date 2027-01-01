"""A directory zip that its server's delete overtakes fails, on both backends.

The export and the folder download read the working set through a view whose lease
holds it against a publish, a restore and the sweep, but not against the delete's
prune, which removes it file by file. The walk skips a file that is gone, as it must
for one file a user deleted. Each test opens the zip through the servers seam over the
real store, runs the real prune or a delete of one file while the zip is being sent or
before it pins its snapshot, and then reads the rest.

A zip stream that fails once its response has started ends the transfer unfinished
(``test_download_mid_body_abort``). One that fails before its first chunk answers a
status instead.
"""

from __future__ import annotations

import io
import zipfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from mc_server_dashboard_api.servers.adapters.file_store import StorageFileStoreAdapter
from mc_server_dashboard_api.servers.application.export_import import (
    EXPORT_METADATA_FILENAME,
)
from mc_server_dashboard_api.servers.domain.errors import ServerFileNotFoundError
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.storage.conftest import BACKENDS, StorageHarness, build_harness
from tests.storage.helpers import new_scope

_FILES = {
    "server.properties": b"motd=x\n",
    "world/a.dat": b"A" * 64,
    "world/b.dat": b"B" * 64,
    "world/c.dat": b"C" * 64,
}
_DESCRIPTOR = b"{}"


@pytest.fixture(params=BACKENDS)
def harness(request: pytest.FixtureRequest, tmp_path: Path) -> StorageHarness:
    return build_harness(request.param, tmp_path)


@dataclass(frozen=True)
class _Server:
    """One published server, named for the store and for the servers seam."""

    harness: StorageHarness
    community: StorageCommunityId
    server: StorageServerId

    @property
    def seam(self) -> StorageFileStoreAdapter:
        return StorageFileStoreAdapter(storage=self.harness.storage)

    def zip(self, route: str) -> AsyncIterator[bytes]:
        community = CommunityId(self.community.value)
        server = ServerId(self.server.value)
        if route == "export":
            return self.seam.export_dir(
                community_id=community,
                server_id=server,
                rel_path=".",
                extra=[(EXPORT_METADATA_FILENAME, _DESCRIPTOR)],
            )
        return self.seam.download_dir(
            community_id=community, server_id=server, rel_path="."
        )


async def _published(harness: StorageHarness) -> _Server:
    community, server = new_scope()
    await harness.publish(community, server, _FILES)
    return _Server(harness, community, server)


@pytest.mark.parametrize("moment", ["mid-walk", "before the pin"])
@pytest.mark.parametrize("route", ["export", "folder"])
async def test_a_zip_whose_server_is_deleted_midway_fails(
    harness: StorageHarness, route: str, moment: str
) -> None:
    subject = await _published(harness)
    stream = subject.zip(route)
    received = b""
    if moment == "mid-walk":
        # The first chunk is the first member's, a root file, so the rest are unread.
        received = await anext(stream)

    await harness.storage.prune_to_final_snapshot(subject.community, subject.server)

    with pytest.raises(ServerFileNotFoundError):
        async for chunk in stream:
            received += chunk
    # No central directory, so no unzip takes it for an archive.
    with pytest.raises(zipfile.BadZipFile):
        zipfile.ZipFile(io.BytesIO(received))


async def test_an_export_of_which_one_file_is_deleted_midway_is_a_whole_zip(
    harness: StorageHarness,
) -> None:
    subject = await _published(harness)
    stream = subject.zip("export")
    received = b""
    # Until the first world file's entry starts: the world is listed, and the
    # others in it are unread, so the delete makes one listed file miss.
    while b"world/" not in received:
        received += await anext(stream)
    gone = next(name for name in _FILES if name.encode() not in received)

    await subject.seam.delete_file(
        community_id=CommunityId(subject.community.value),
        server_id=ServerId(subject.server.value),
        rel_path=gone,
    )

    async for chunk in stream:
        received += chunk
    with zipfile.ZipFile(io.BytesIO(received)) as zf:
        assert zf.testzip() is None
        contents = {name: zf.read(name) for name in zf.namelist()}
    expected = {name: data for name, data in _FILES.items() if name != gone}
    assert contents == {**expected, EXPORT_METADATA_FILENAME: _DESCRIPTOR}
