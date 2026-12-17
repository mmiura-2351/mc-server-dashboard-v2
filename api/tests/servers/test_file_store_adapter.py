"""Integration tests for the servers FileStore seam over real fs Storage.

Binds :class:`StorageFileStoreAdapter` to a real :class:`FsStorage` (no fakes on
the Storage side) and verifies the at-rest path the file use cases drive: a
versioned edit round-trip (write -> history -> rollback) and the error
translation (missing path -> ServerFileNotFoundError, traversal ->
InvalidFilePathError, FR-FILE-4). The search use case is driven over the real
seam here too, for the one property a fake store cannot express: its per-file
memory cap gates on a LISTED size, so only a real symlink can show whether the
listed size still bounds what a read yields (issue #2418 review).
"""

from __future__ import annotations

import datetime as dt
import io
import logging
import shutil
import uuid
import zipfile
from pathlib import Path

import pytest

from mc_server_dashboard_api.servers.adapters.file_store import StorageFileStoreAdapter
from mc_server_dashboard_api.servers.application.files import (
    DeleteFile,
    DownloadFile,
    RenameFile,
    SearchFiles,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    FileAlreadyExistsError,
    InvalidFilePathError,
    InvalidVersionIdError,
    ServerFileNotFoundError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileEntryKind
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    RelPath,
    VersionId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.servers.fakes import FakeUnitOfWork
from tests.storage.helpers import healthy_region_bytes, publish, snapshot_dir


def _scope() -> tuple[uuid.UUID, uuid.UUID]:
    return uuid.uuid4(), uuid.uuid4()


def _stopped_uow(community: uuid.UUID, server: uuid.UUID) -> FakeUnitOfWork:
    """A uow holding one at-rest server, so the file use cases take the Storage path."""

    now = dt.datetime(2025, 1, 1, tzinfo=dt.UTC)
    uow = FakeUnitOfWork()
    uow.servers.seed(
        Server(
            id=ServerId(server),
            community_id=CommunityId(community),
            name=ServerName("survival"),
            mc_edition="java",
            mc_version="1.21.1",
            server_type=ServerType.VANILLA,
            config={},
            desired_state=DesiredState.STOPPED,
            observed_state=ObservedState.STOPPED,
            observed_at=now,
            assigned_worker_id=None,
            created_at=now,
            updated_at=now,
        )
    )
    return uow


async def _seed(storage: FsStorage, community: uuid.UUID, server: uuid.UUID) -> None:
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"server.properties": b"motd=original"},
    )


async def test_read_returns_published_bytes(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)

    out = await adapter.read_file(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        rel_path="server.properties",
    )
    assert out == b"motd=original"


async def test_open_file_stream_round_trips_bytes(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)

    stream = adapter.open_file_stream(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        rel_path="server.properties",
    )
    out = b"".join([chunk async for chunk in stream])
    assert out == b"motd=original"


async def test_open_file_stream_missing_translates_to_file_not_found(
    tmp_path: Path,
) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)

    stream = adapter.open_file_stream(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        rel_path="nope.txt",
    )
    with pytest.raises(ServerFileNotFoundError):
        await anext(stream)


# 11 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(11 * 10 + 30)
async def test_open_file_stream_delete_racing_the_open_translates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A DELETE landing in the stream's check->open window still translates (#2391).

    The seam translates :class:`NotFoundError` only, so a bare
    ``FileNotFoundError`` from the fs backend escapes it and reaches the edge as
    a 500. The window is staged the way the fs-adapter tests stage it: the file
    is really deleted, then ``Path.is_file`` is pinned to the pre-delete answer.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)

    stream = adapter.open_file_stream(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        rel_path="server.properties",
    )
    await adapter.delete_file(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        rel_path="server.properties",
    )
    monkeypatch.setattr(Path, "is_file", lambda self, *args, **kwargs: True)

    with pytest.raises(ServerFileNotFoundError):
        await anext(stream)


# 24 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(24 * 10 + 30)
async def test_edit_history_rollback_round_trip(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    # Two edits, each retaining the prior version.
    await adapter.write_file(
        community_id=cid,
        server_id=sid,
        rel_path="server.properties",
        content=b"motd=v1",
    )
    await adapter.write_file(
        community_id=cid,
        server_id=sid,
        rel_path="server.properties",
        content=b"motd=v2",
    )

    current = await adapter.read_file(
        community_id=cid, server_id=sid, rel_path="server.properties"
    )
    assert current == b"motd=v2"

    versions = await adapter.list_versions(
        community_id=cid, server_id=sid, rel_path="server.properties"
    )
    # original + v1 retained before each overwrite (newest-first).
    assert len(versions) == 2

    # Roll back to the oldest retained version (the original content).
    await adapter.rollback(
        community_id=cid,
        server_id=sid,
        rel_path="server.properties",
        version_id=versions[-1].version_id,
    )
    rolled = await adapter.read_file(
        community_id=cid, server_id=sid, rel_path="server.properties"
    )
    assert rolled == b"motd=original"


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
async def test_read_version_returns_retained_bytes(tmp_path: Path) -> None:
    """read_version serves a retained version's exact bytes (preview pre-rollback)."""

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    # Edit once so the original content (b"motd=original") is retained as a version.
    await adapter.write_file(
        community_id=cid,
        server_id=sid,
        rel_path="server.properties",
        content=b"motd=v1",
    )
    versions = await adapter.list_versions(
        community_id=cid, server_id=sid, rel_path="server.properties"
    )
    assert len(versions) == 1

    out = await adapter.read_version(
        community_id=cid,
        server_id=sid,
        rel_path="server.properties",
        version_id=versions[0].version_id,
    )
    assert out == b"motd=original"
    # current/ is untouched by the preview read.
    assert (
        await adapter.read_file(
            community_id=cid, server_id=sid, rel_path="server.properties"
        )
        == b"motd=v1"
    )


async def test_read_version_unknown_version_is_file_not_found(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)

    with pytest.raises(ServerFileNotFoundError):
        await adapter.read_version(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            rel_path="server.properties",
            version_id="00000000000000000000-deadbeef",
        )


async def test_read_version_traversal_is_invalid_path(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)

    with pytest.raises(InvalidFilePathError):
        await adapter.read_version(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            rel_path="../escape",
            version_id="v1",
        )


async def test_read_version_malformed_version_id_is_invalid_version_id(
    tmp_path: Path,
) -> None:
    """A malformed version_id is a mapped InvalidVersionIdError, not a bare ValueError.

    ``VersionId('bad.id')`` raises a plain ``ValueError`` (a char outside
    ``[a-zA-Z0-9_-]``); the seam translates it so the preview route returns 422
    rather than an unhandled 500 (issue #1527).
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)

    with pytest.raises(InvalidVersionIdError):
        await adapter.read_version(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            rel_path="server.properties",
            version_id="bad.id",
        )


async def test_rollback_malformed_version_id_is_invalid_version_id(
    tmp_path: Path,
) -> None:
    """A malformed version_id is a mapped InvalidVersionIdError on rollback too.

    Same seam translation as the preview read: the rollback route carries the raw
    ``version_id`` to the seam, so a bad id must surface as the mapped domain error
    (422), never an unhandled ValueError (500, issue #1527).
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)

    with pytest.raises(InvalidVersionIdError):
        await adapter.rollback(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            rel_path="server.properties",
            version_id="bad.id",
        )


# 16 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(16 * 10 + 30)
async def test_edit_round_trips_against_populated_snapshot(tmp_path: Path) -> None:
    """An at-rest edit on a populated snapshot persists and reads back (issue #542).

    Live verification found that an at-rest write against a real populated
    snapshot store crashed; this exercises the same path end-to-end (write the
    edited bytes, read them back unchanged) so a regression to the IsADirectoryError
    crash is caught.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    await adapter.write_file(
        community_id=cid,
        server_id=sid,
        rel_path="server.properties",
        content=b"motd=edited",
    )
    out = await adapter.read_file(
        community_id=cid, server_id=sid, rel_path="server.properties"
    )
    assert out == b"motd=edited"

    # A brand-new file under the populated snapshot also lands and reads back.
    await adapter.write_file(
        community_id=cid, server_id=sid, rel_path="marker.txt", content=b"hi"
    )
    assert (
        await adapter.read_file(community_id=cid, server_id=sid, rel_path="marker.txt")
        == b"hi"
    )


async def test_write_to_root_is_invalid_path(tmp_path: Path) -> None:
    """Writing the working-set root (``path="."``) is a clean InvalidFilePathError.

    The file route's ``path`` defaults to ``"."`` (the working-set root, a
    directory). An at-rest write there used to reach the atomic rename and raise an
    unhandled IsADirectoryError (the bare-500, issue #542); the seam now surfaces a
    mapped InvalidFilePathError (422 invalid_path) and leaves the snapshot intact.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    for root in (".", ""):
        with pytest.raises(InvalidFilePathError):
            await adapter.write_file(
                community_id=cid, server_id=sid, rel_path=root, content=b"x"
            )
    # The published copy is untouched by the refused write.
    assert (
        await adapter.read_file(
            community_id=cid, server_id=sid, rel_path="server.properties"
        )
        == b"motd=original"
    )


async def test_write_on_never_snapshotted_server_succeeds(tmp_path: Path) -> None:
    """An at-rest edit before any snapshot initializes the first version (issue #205).

    A server that crashed before its first snapshot has no published working set;
    the EULA-repair edit must succeed end-to-end (no unmapped NotFoundError → 500),
    leaving the file readable.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    await adapter.write_file(
        community_id=cid, server_id=sid, rel_path="eula.txt", content=b"eula=true"
    )
    out = await adapter.read_file(community_id=cid, server_id=sid, rel_path="eula.txt")
    assert out == b"eula=true"


async def test_list_dir_on_never_snapshotted_server_is_empty(tmp_path: Path) -> None:
    """An at-rest listing before any snapshot is empty, not an error (issue #205)."""

    storage = FsStorage(tmp_path)
    community, server = _scope()
    adapter = StorageFileStoreAdapter(storage=storage)

    entries = await adapter.list_dir(
        community_id=CommunityId(community), server_id=ServerId(server), rel_path="."
    )
    assert entries == []


async def test_list_dir_browses_root(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"server.properties": b"x", "world/level.dat": b"y"},
    )
    adapter = StorageFileStoreAdapter(storage=storage)

    entries = await adapter.list_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        rel_path=".",
    )
    names = {e.name for e in entries}
    assert names == {"server.properties", "world"}


async def test_download_dir_skips_a_member_it_cannot_read(tmp_path: Path) -> None:
    """One unreadable member is dropped, not allowed to abort the whole zip.

    A listing describes every dirent, including ones no read will serve: a
    dangling symlink is listed (issue #2418) but its read is refused (issue #2432),
    and a member deleted between the listing and its read is the miss. Aborting the
    stream would make one broken link cost the operator the entire directory
    download, so the member is skipped either way and the zip stays valid.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"d/keep.txt": b"KEEP"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    (live / "d" / "broken").symlink_to("nowhere")
    adapter = StorageFileStoreAdapter(storage=storage)

    stream = adapter.download_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        rel_path="d",
    )
    blob = b"".join([chunk async for chunk in stream])

    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        contents = {name: zf.read(name) for name in zf.namelist()}
    assert contents == {"keep.txt": b"KEEP"}


async def test_download_dir_skips_a_name_that_is_not_utf8(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A member whose name, or a directory name above it, is not UTF-8 is skipped.

    A zip names a member in UTF-8 only, so such a name raised
    ``UnicodeEncodeError`` mid-stream and tore the download (issue #4586). It is
    skipped and logged as a refused member is, and the rest is zipped.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {
            "d/keep.txt": b"KEEP",
            "d/a\udcffb.dat": b"LEAF",
            "d/sub\udcff/inner.txt": b"INNER",
        },
    )
    adapter = StorageFileStoreAdapter(storage=storage)

    with caplog.at_level(logging.WARNING):
        stream = adapter.download_dir(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            rel_path="d",
        )
        blob = b"".join([chunk async for chunk in stream])

    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        contents = {name: zf.read(name) for name in zf.namelist()}
    assert contents == {"keep.txt": b"KEEP"}
    assert len([r for r in caplog.records if "is not UTF-8" in r.getMessage()]) == 2


async def test_download_dir_skips_a_directory_whose_name_has_a_control_character(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A directory no ``RelPath`` can spell is skipped with all below it.

    A running server can create such a name, and the snapshot carries it. The
    walk's listing of it raised ``InvalidFilePathError`` mid-stream and tore the
    download (issue #4991). It is skipped and logged as a refused directory is.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"d/keep.txt": b"KEEP", "d/tab\tdir/inner.txt": b"INNER"},
    )
    adapter = StorageFileStoreAdapter(storage=storage)

    with caplog.at_level(logging.WARNING):
        stream = adapter.download_dir(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            rel_path="d",
        )
        blob = b"".join([chunk async for chunk in stream])

    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        assert zf.testzip() is None
        contents = {name: zf.read(name) for name in zf.namelist()}
    assert contents == {"keep.txt": b"KEEP"}
    assert [
        record
        for record in caplog.records
        if record.levelname == "WARNING" and repr("d/tab\tdir") in record.getMessage()
    ]


async def test_download_dir_skips_a_subdirectory_that_vanishes_mid_walk(
    tmp_path: Path,
) -> None:
    """A subdirectory deleted mid-walk is skipped, not allowed to abort the zip.

    The reader lease pins the snapshot as a whole, not the subtrees inside it, so
    a delete of a listed directory races the walk's descent into it and surfaces
    as the modelled miss (issue #2394). Aborting there would tear the download
    mid-stream over one directory that went away, so the walk skips it and the
    rest of the subtree is still zipped.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"keep.txt": b"KEEP", "gone/inner.txt": b"INNER"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    adapter = StorageFileStoreAdapter(storage=storage)

    stream = adapter.download_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        rel_path=".",
    )
    chunks = []
    async for chunk in stream:
        # The first chunk is the root file's zip entry, so the root listing has
        # happened and the walk has not yet descended: delete the subdirectory
        # exactly in that window.
        if (live / "gone").exists():
            shutil.rmtree(live / "gone")
        chunks.append(chunk)

    with zipfile.ZipFile(io.BytesIO(b"".join(chunks))) as zf:
        contents = {name: zf.read(name) for name in zf.namelist()}
    assert contents == {"keep.txt": b"KEEP"}


async def test_download_dir_does_not_descend_into_a_symlinked_directory(
    tmp_path: Path,
) -> None:
    """A link to a directory is a listed FILE, so the walk neither recurses nor zips it.

    The other side of describing the link rather than its target (issue #2418):
    the walk branches on ``is_dir``, so a directory link stops being recursed —
    which is what makes an unbounded walk of a cyclic link impossible — and its
    own read is refused (issue #2432), so it is skipped like any other unreadable
    member. The target's files are still in the zip under their real path.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"real/inner.txt": b"INNER"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    (live / "alias").symlink_to("real")
    adapter = StorageFileStoreAdapter(storage=storage)

    stream = adapter.download_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        rel_path=".",
    )
    blob = b"".join([chunk async for chunk in stream])

    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        contents = {name: zf.read(name) for name in zf.namelist()}
    assert contents == {"real/inner.txt": b"INNER"}


def _plant_escaping_links(live: Path, outside: Path) -> None:
    """Plant a live and a dangling escaping symlink between two healthy members.

    Both links resolve out of the working set, so the Port refuses to read either
    one (containment runs before the symlink answer, so it is the traversal
    refusal rather than a miss). The healthy members sort either side of them
    (``a-first`` < ``escape`` < ``escape-dangling`` < ``z-last``, and a listing is
    sorted by name), so a walk that aborted on the refusal could not have zipped
    or matched ``z-last``.
    """

    outside.mkdir(exist_ok=True)
    (outside / "secret.txt").write_bytes(b"NEEDLE-secret")
    (live / "escape").symlink_to(outside / "secret.txt")
    (live / "escape-dangling").symlink_to(outside / "vanished.txt")


async def test_download_dir_skips_a_member_whose_link_escapes_the_root(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An escaping link among the children must not tear the zip mid-stream.

    Reading such an entry is the traversal refusal, not the miss the vanished
    member skip catches, so it aborted the whole download *after* the response
    headers were on the wire — the client got a truncated archive (issue #2427).
    The member is skipped like any other unreadable one: it is unreadable through
    the Port under any design, so the archive omits nothing that was ever
    servable.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"a-first.txt": b"FIRST", "z-last.txt": b"LAST"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    _plant_escaping_links(live, tmp_path / "outside")
    adapter = StorageFileStoreAdapter(storage=storage)

    stream = adapter.download_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        rel_path=".",
    )
    with caplog.at_level("WARNING"):
        blob = b"".join([chunk async for chunk in stream])

    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        assert zf.testzip() is None
        contents = {name: zf.read(name) for name in zf.namelist()}
    assert contents == {"a-first.txt": b"FIRST", "z-last.txt": b"LAST"}
    # Skipped, but not silently: the operator needs the path to go remove it.
    logged = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING" and "is refused" in record.getMessage()
    ]
    assert [message for message in logged if "'escape'" in message]
    assert [message for message in logged if "'escape-dangling'" in message]


async def test_export_dir_skips_a_member_whose_link_escapes_the_root(
    tmp_path: Path,
) -> None:
    """The export zip shares the walk, so it must not tear on one either (#2427)."""

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"a-first.txt": b"FIRST", "z-last.txt": b"LAST"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    _plant_escaping_links(live, tmp_path / "outside")
    adapter = StorageFileStoreAdapter(storage=storage)

    stream = adapter.export_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        rel_path=".",
        extra=[("export_metadata.json", b'{"format": 1}')],
    )
    blob = b"".join([chunk async for chunk in stream])

    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        assert zf.testzip() is None
        contents = {name: zf.read(name) for name in zf.namelist()}
    assert contents == {
        "a-first.txt": b"FIRST",
        "z-last.txt": b"LAST",
        "export_metadata.json": b'{"format": 1}',
    }


async def test_download_dir_skips_a_subdirectory_replaced_by_an_escaping_link(
    tmp_path: Path,
) -> None:
    """The walk's own listing is refused the same way a member's read is (#2427).

    A listed directory can become an escaping link before the walk descends into
    it — the lease pins the snapshot as a whole, not the subtrees inside it. That
    refusal tore the zip exactly like the member one, so it is skipped too.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"a-first.txt": b"FIRST", "swapped/inner.txt": b"INNER"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "loot.txt").write_bytes(b"LOOT")
    adapter = StorageFileStoreAdapter(storage=storage)

    stream = adapter.download_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        rel_path=".",
    )
    chunks = []
    async for chunk in stream:
        # The first chunk is the root file's zip entry, so the root listing has
        # happened and the walk has not yet descended: swap the subdirectory for
        # a link out of the working set exactly in that window.
        if (live / "swapped").is_dir() and not (live / "swapped").is_symlink():
            shutil.rmtree(live / "swapped")
            (live / "swapped").symlink_to(outside)
        chunks.append(chunk)

    with zipfile.ZipFile(io.BytesIO(b"".join(chunks))) as zf:
        assert zf.testzip() is None
        contents = {name: zf.read(name) for name in zf.namelist()}
    assert contents == {"a-first.txt": b"FIRST"}


async def test_download_dir_refuses_a_requested_root_that_escapes(
    tmp_path: Path,
) -> None:
    """The per-member skip must not soften the REQUESTED root's refusal (#2427).

    An escaping path asked for by the client is a traversal attempt, not an
    unreadable child found while walking: it is refused before the stream starts,
    so the edge answers 422 rather than an empty zip.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"a-first.txt": b"FIRST"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    (live / "escape").symlink_to(outside)
    adapter = StorageFileStoreAdapter(storage=storage)

    for requested in ("../..", "escape"):
        stream = adapter.download_dir(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            rel_path=requested,
        )
        with pytest.raises(InvalidFilePathError):
            await anext(aiter(stream))


async def test_search_skips_a_member_whose_link_escapes_the_root(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An escaping link among the children must not 500 the whole search (#2427).

    Same refusal, same treatment as the zip walk: the entry matches nothing and
    every other match is still reported.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"a-first.txt": b"NEEDLE-first", "z-last.txt": b"NEEDLE-last"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    _plant_escaping_links(live, tmp_path / "outside")
    use_case = SearchFiles(
        uow=_stopped_uow(community, server),
        file_store=StorageFileStoreAdapter(storage=storage),
    )

    with caplog.at_level("WARNING"):
        result = await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            query="NEEDLE",
            by="content",
            max_results=100,
        )

    assert set(result.paths) == {"a-first.txt", "z-last.txt"}
    logged = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING" and "is refused" in record.getMessage()
    ]
    assert [message for message in logged if "'escape'" in message]
    assert [message for message in logged if "'escape-dangling'" in message]


async def test_download_of_a_directory_link_answers_what_the_listing_showed(
    tmp_path: Path,
) -> None:
    """One request path must not answer "is this a directory?" twice, differently.

    The download endpoint picks the single-file or the directory-zip branch from
    ``DownloadFile.is_dir``, which probes ``list_dir`` on the entry's own path.
    That probe used to follow the link and succeed, so a download zipped the
    target's subtree for an entry the file browser draws as a FILE (issue #2426).

    The probe now agrees with the listing: the entry is not a directory, and the
    probe's own listing refuses a symlink dirent (issues #2418, #2432), so the
    download is that refusal -- a 422 ``symlink_refused`` at the edge, decided
    before any byte is streamed. Visible in the browser, not downloadable: the
    same answer a link to a FILE already gives, and the same reason the Worker
    gives for a running server.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"real/inner.txt": b"INNER"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    (live / "alias").symlink_to("real")
    adapter = StorageFileStoreAdapter(storage=storage)
    use_case = DownloadFile(uow=_stopped_uow(community, server), file_store=adapter)

    entries = await adapter.list_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        rel_path=".",
    )

    listed = next(entry for entry in entries if entry.name == "alias")
    assert listed.kind is FileEntryKind.FILE
    with pytest.raises(InvalidFilePathError) as caught:
        await use_case.is_dir(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            rel_path="alias",
        )
    assert caught.value.reason == "symlink_refused"


async def test_at_rest_reads_through_a_link_carry_the_worker_s_reason(
    tmp_path: Path,
) -> None:
    """The at-rest branch mints the reason the running branch already returns.

    This is the whole point of issue #2432 at the seam: ``?path=alias/inner.txt``
    used to return the real bytes at rest and 422 ``symlink_refused`` while running,
    so one browser click answered two different things depending on server state.
    Storage now refuses the same path, and the seam labels it with the very reason
    the Worker's ``FileAccessReasonSymlinkRefused`` maps to -- so the browser shows
    one sentence (``files.error.symlinkRefused``) in either state, with no new i18n
    key.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"real/inner.txt": b"INNER", "real/sub/f.txt": b"F"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    (live / "alias").symlink_to("real")
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    with pytest.raises(InvalidFilePathError) as read_refusal:
        await adapter.read_file(
            community_id=cid, server_id=sid, rel_path="alias/inner.txt"
        )
    assert read_refusal.value.reason == "symlink_refused"

    with pytest.raises(InvalidFilePathError) as list_refusal:
        await adapter.list_dir(community_id=cid, server_id=sid, rel_path="alias/sub")
    assert list_refusal.value.reason == "symlink_refused"

    stream = adapter.open_file_stream(
        community_id=cid, server_id=sid, rel_path="alias/inner.txt"
    )
    with pytest.raises(InvalidFilePathError) as stream_refusal:
        await anext(aiter(stream))
    assert stream_refusal.value.reason == "symlink_refused"

    # An ESCAPING link keeps its own reason: containment outranks the symlink rule,
    # so the two verdicts stay distinguishable at the edge as well.
    (live / "escape").symlink_to(tmp_path / "outside.txt")
    with pytest.raises(InvalidFilePathError) as escape_refusal:
        await adapter.read_file(community_id=cid, server_id=sid, rel_path="escape")
    assert escape_refusal.value.reason == "invalid_path"


# --- what the file ops do with a symlink DESTINATION / TARGET (issue #2426) --
#
# Refusing to follow a symlink leaf on every read moves the branch the file ops
# pick for such an entry, because they pick it from the same listing. These pin
# the rename-DESTINATION branch (the never-clobber 409); what a mutation acts on
# when the leaf is a link is settled in #2429 (delete unlinks the dirent, every
# other mutation refuses) and pinned in test_files_and_traversal.py.
#
# The rename destination is the one that must not be answered from a read at all:
# "is something already here?" is a question about the DIRENT, so it is answered
# from the parent listing, which describes dirents (``lstat``, issue #2418). A
# link is something, whatever it points at.


async def test_rename_onto_a_directory_link_is_refused(tmp_path: Path) -> None:
    """A name the browser shows as taken is taken, so the rename is the 409.

    ``rename_file`` resolves its destination with a realpath, so proceeding here
    would rename onto the link's TARGET DIRECTORY and raise a bare
    ``IsADirectoryError`` -- an untranslated 500 for a path the never-clobber
    pre-check is supposed to have refused.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"real/inner.txt": b"INNER", "f.txt": b"F"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    (live / "alias").symlink_to("real")
    adapter = StorageFileStoreAdapter(storage=storage)
    use_case = RenameFile(uow=_stopped_uow(community, server), file_store=adapter)

    with pytest.raises(FileAlreadyExistsError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            from_path="f.txt",
            to_path="alias",
        )

    assert (live / "real" / "inner.txt").read_bytes() == b"INNER"
    assert (live / "f.txt").read_bytes() == b"F"


async def test_rename_onto_a_file_link_does_not_overwrite_its_target(
    tmp_path: Path,
) -> None:
    """The same rule closes the silent variant: the link's TARGET was clobbered.

    Reading a symlink dirent became a miss in #2418, which is what made the
    existence pre-check answer "nothing here" for a link to a FILE -- and the
    rename then landed on the realpath, overwriting the target's bytes while the
    link kept pointing at them. Answering from the listing refuses the name
    instead, which is the same answer the directory-link case gets.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"big.bin": b"TARGET", "g.txt": b"G"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    (live / "link.bin").symlink_to("big.bin")
    adapter = StorageFileStoreAdapter(storage=storage)
    use_case = RenameFile(uow=_stopped_uow(community, server), file_store=adapter)

    with pytest.raises(FileAlreadyExistsError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            from_path="g.txt",
            to_path="link.bin",
        )

    assert (live / "big.bin").read_bytes() == b"TARGET"


async def test_rename_onto_a_name_under_a_directory_link_is_refused(
    tmp_path: Path,
) -> None:
    """A destination under a link parent is refused rather than clobber-checked.

    While an intermediate link resolved, ``alias/inner.txt`` was a real file every
    read streamed, so the name was TAKEN and the rename had to be the 409 — the one
    shape no parent listing could see. Refusing a symlink at every component (issue
    #2432) removes the hazard instead of pre-checking it: nothing can reach that
    name any more, so the destination resolve refuses it outright with the same
    422 ``symlink_refused`` the Worker's running path answers with.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"real/inner.txt": b"INNER", "g.txt": b"G"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    (live / "alias").symlink_to("real")
    adapter = StorageFileStoreAdapter(storage=storage)
    use_case = RenameFile(uow=_stopped_uow(community, server), file_store=adapter)

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            from_path="g.txt",
            to_path="alias/inner.txt",
        )
    assert caught.value.reason == "symlink_refused"

    assert (live / "real" / "inner.txt").read_bytes() == b"INNER"
    assert (live / "g.txt").read_bytes() == b"G"


async def test_rename_onto_a_directory_under_a_directory_link_is_refused(
    tmp_path: Path,
) -> None:
    """The same shape whose destination is a DIRECTORY: a 4xx, never a crash.

    Following the link would rename onto a directory and raise a bare
    ``IsADirectoryError`` that no route maps — a 500 for a destination that must be
    refused. It was refused as the never-clobber 409; since issue #2432 the
    destination resolve refuses the link component itself, one step earlier.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"real/sub/f.txt": b"F", "g.txt": b"G"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    (live / "alias").symlink_to("real")
    adapter = StorageFileStoreAdapter(storage=storage)
    use_case = RenameFile(uow=_stopped_uow(community, server), file_store=adapter)

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            from_path="g.txt",
            to_path="alias/sub",
        )
    assert caught.value.reason == "symlink_refused"

    assert (live / "real" / "sub" / "f.txt").read_bytes() == b"F"


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
async def test_delete_of_a_directory_link_removes_the_link_not_its_target(
    tmp_path: Path,
) -> None:
    """DELETE end-to-end on a directory link removes the dirent, not the target.

    ``DeleteFile`` picks file-vs-directory from the same probe the download uses,
    and that probe refuses a symlink dirent (issue #2432). The DELETE route treats
    that refusal as "not a directory" and dispatches to ``delete_file`` (issue
    #2429), which unlinks the LINK itself under lstat semantics. So the operator
    can remove a link the browser shows, the real subtree survives, and the old
    behaviour -- ``delete_dir`` rmtree-ing the link's TARGET -- is gone.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"real/inner.txt": b"INNER"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    (live / "alias").symlink_to("real")
    adapter = StorageFileStoreAdapter(storage=storage)
    use_case = DeleteFile(uow=_stopped_uow(community, server), file_store=adapter)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        rel_path="alias",
    )

    assert not (live / "alias").exists(follow_symlinks=False)
    assert (live / "real" / "inner.txt").read_bytes() == b"INNER"


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
async def test_delete_file_removes_and_retains_version(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"a.txt": b"gone", "b.txt": b"stays"},
    )
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    await adapter.delete_file(community_id=cid, server_id=sid, rel_path="a.txt")

    with pytest.raises(ServerFileNotFoundError):
        await adapter.read_file(community_id=cid, server_id=sid, rel_path="a.txt")
    assert (
        await adapter.read_file(community_id=cid, server_id=sid, rel_path="b.txt")
        == b"stays"
    )
    # The deleted content is retained as a version (reversible delete).
    versions = await adapter.list_versions(
        community_id=cid, server_id=sid, rel_path="a.txt"
    )
    assert len(versions) == 1


async def test_retain_if_changed_dedups_repeated_identical_snapshots(
    tmp_path: Path,
) -> None:
    # The running-edit authoritative snapshot (#351): repeated retain_if_changed
    # calls on an UNCHANGED current/ file retain exactly one version, not one per
    # call, so the bounded ring is not churned with identical copies.
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    for _ in range(5):
        await adapter.retain_if_changed(
            community_id=cid, server_id=sid, rel_path="server.properties"
        )

    versions = await adapter.list_versions(
        community_id=cid, server_id=sid, rel_path="server.properties"
    )
    assert len(versions) == 1
    # The retained version is the authoritative content, and current/ is untouched.
    assert (
        await adapter.read_file(
            community_id=cid, server_id=sid, rel_path="server.properties"
        )
        == b"motd=original"
    )


# 16 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(16 * 10 + 30)
async def test_retain_if_changed_retains_again_when_authoritative_changes(
    tmp_path: Path,
) -> None:
    # A genuinely changed authoritative copy retains a NEW version (the dedup is
    # only against the newest retained version, #351).
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    await adapter.retain_if_changed(
        community_id=cid, server_id=sid, rel_path="server.properties"
    )
    # Change current/ at rest (write_file retains the prior + publishes new bytes),
    # then snapshot again: the new authoritative bytes differ from the newest
    # retained version, so a fresh version is retained.
    await adapter.write_file(
        community_id=cid,
        server_id=sid,
        rel_path="server.properties",
        content=b"motd=v2",
    )
    await adapter.retain_if_changed(
        community_id=cid, server_id=sid, rel_path="server.properties"
    )

    version_ids = await adapter.list_versions(
        community_id=cid, server_id=sid, rel_path="server.properties"
    )
    # The newest retained version is the now-current b"motd=v2" the second snapshot
    # captured (versions are newest-first), proving a changed copy is re-retained.
    newest = await storage.read_file_version(
        StorageCommunityId(community),
        StorageServerId(server),
        RelPath("server.properties"),
        VersionId(version_ids[0].version_id),
    )
    assert newest == b"motd=v2"


async def test_retain_if_changed_missing_file_is_noop(tmp_path: Path) -> None:
    # A file created while running has no authoritative copy yet, so retaining is a
    # no-op (no error, no version) — the edit proceeds unversioned (#351/#344).
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    await adapter.retain_if_changed(
        community_id=cid, server_id=sid, rel_path="created-while-running.txt"
    )
    versions = await adapter.list_versions(
        community_id=cid, server_id=sid, rel_path="created-while-running.txt"
    )
    assert versions == []


async def test_retain_if_changed_traversal_is_invalid_path(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)

    with pytest.raises(InvalidFilePathError):
        await adapter.retain_if_changed(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            rel_path="../escape",
        )


async def test_delete_missing_file_is_file_not_found(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)

    with pytest.raises(ServerFileNotFoundError):
        await adapter.delete_file(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            rel_path="nope.txt",
        )


# 13 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(13 * 10 + 30)
async def test_delete_dir_removes_subtree(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"world/level.dat": b"a", "world/region/r.dat": b"b", "keep.txt": b"k"},
    )
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    await adapter.delete_dir(community_id=cid, server_id=sid, rel_path="world")

    with pytest.raises(ServerFileNotFoundError):
        await adapter.list_dir(community_id=cid, server_id=sid, rel_path="world")
    assert (
        await adapter.read_file(community_id=cid, server_id=sid, rel_path="keep.txt")
        == b"k"
    )


async def test_make_dir_creates_empty_directory(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    await adapter.make_dir(community_id=cid, server_id=sid, rel_path="plugins")
    entries = await adapter.list_dir(
        community_id=cid, server_id=sid, rel_path="plugins"
    )
    assert entries == []


async def test_delete_traversal_is_invalid_path(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)

    with pytest.raises(InvalidFilePathError):
        await adapter.delete_file(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            rel_path="../escape",
        )


async def test_read_missing_is_file_not_found(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)

    with pytest.raises(ServerFileNotFoundError):
        await adapter.read_file(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            rel_path="nope.txt",
        )


async def test_read_traversal_is_invalid_path(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)

    for bad in ("../escape", "/etc/passwd", "a/../../escape"):
        with pytest.raises(InvalidFilePathError):
            await adapter.read_file(
                community_id=CommunityId(community),
                server_id=ServerId(server),
                rel_path=bad,
            )


def test_validate_rel_path_rejects_traversal(tmp_path: Path) -> None:
    # The running branch pre-rejects through the seam (no Storage I/O); the
    # adapter applies the storage string-level rule, keeping RelPath behind the
    # seam (issue #122).
    adapter = StorageFileStoreAdapter(storage=FsStorage(tmp_path))

    for bad in ("../escape", "/etc/passwd", "a/../../escape"):
        with pytest.raises(InvalidFilePathError):
            adapter.validate_rel_path(bad)


# 11 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(11 * 10 + 30)
async def test_rename_file_moves_without_version_capture(tmp_path: Path) -> None:
    """rename_file moves a file atomically without version retention (#1164)."""
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"mods/test.jar": b"jar-bytes", "server.properties": b"keep"},
    )
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    await adapter.rename_file(
        community_id=cid,
        server_id=sid,
        from_path="mods/test.jar",
        to_path="mods/test.jar.disabled",
    )

    # The file is at the new path.
    out = await adapter.read_file(
        community_id=cid, server_id=sid, rel_path="mods/test.jar.disabled"
    )
    assert out == b"jar-bytes"
    # The old path is gone.
    with pytest.raises(ServerFileNotFoundError):
        await adapter.read_file(
            community_id=cid, server_id=sid, rel_path="mods/test.jar"
        )
    # No version was captured on either path.
    versions_old = await adapter.list_versions(
        community_id=cid, server_id=sid, rel_path="mods/test.jar"
    )
    assert versions_old == []
    versions_new = await adapter.list_versions(
        community_id=cid, server_id=sid, rel_path="mods/test.jar.disabled"
    )
    assert versions_new == []


async def test_rename_file_missing_is_file_not_found(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)

    with pytest.raises(ServerFileNotFoundError):
        await adapter.rename_file(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            from_path="nope.txt",
            to_path="dest.txt",
        )


async def test_rename_file_traversal_is_invalid_path(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)

    with pytest.raises(InvalidFilePathError):
        await adapter.rename_file(
            community_id=CommunityId(community),
            server_id=ServerId(server),
            from_path="../escape",
            to_path="dest.txt",
        )


def test_validate_rel_path_accepts_clean_path(tmp_path: Path) -> None:
    adapter = StorageFileStoreAdapter(storage=FsStorage(tmp_path))

    adapter.validate_rel_path("world/level.dat")


# 16 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(16 * 10 + 30)
async def test_download_dir_pins_snapshot_across_concurrent_publish(
    tmp_path: Path,
) -> None:
    """Regression #1966: a concurrent publish mid-stream must not tear the zip.

    Seed a tree, start draining download_dir, publish a completely different tree
    mid-stream, finish draining, and assert the zip contains the ORIGINAL tree.
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    original = {
        "world/level.dat": b"LEVEL_OLD",
        "world/region/r.0.0.mca": healthy_region_bytes(),
        "server.properties": b"PROPS_OLD",
    }
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        original,
    )
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    stream = adapter.download_dir(community_id=cid, server_id=sid, rel_path=".")
    # Pull the first chunk to start the stream (pins the snapshot).
    chunks: list[bytes] = []
    async for chunk in stream:
        chunks.append(chunk)
        if len(chunks) == 1:
            # Mid-stream: publish a completely different tree.
            await publish(
                storage,
                StorageCommunityId(community),
                StorageServerId(server),
                {"totally_different.txt": b"NEW_CONTENT"},
            )

    blob = b"".join(chunks)
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        contents = {name: zf.read(name) for name in zf.namelist()}
    assert contents == {
        "world/level.dat": b"LEVEL_OLD",
        "world/region/r.0.0.mca": healthy_region_bytes(),
        "server.properties": b"PROPS_OLD",
    }


async def test_search_per_file_cap_is_not_bypassed_by_a_symlink(
    tmp_path: Path,
) -> None:
    """The listed size must bound what reading the entry can pull into memory.

    The content search gates on the entry's LISTED size before reading, so the
    cap is only real if a listing never under-states what the read yields. A
    symlink broke exactly that: the link lists at 7 bytes (its target string) and
    slips under any cap, while following it read the whole target. Reading a
    symlink dirent is refused, so the oversized bytes are never pulled in — and
    the needle they contain is never reported through the link (issues #2418,
    #2432).
    """

    storage = FsStorage(tmp_path)
    community, server = _scope()
    await publish(
        storage,
        StorageCommunityId(community),
        StorageServerId(server),
        {"big.bin": b"NEEDLE" + b"x" * 4000, "small.txt": b"NEEDLE"},
    )
    live = snapshot_dir(
        tmp_path, StorageCommunityId(community), StorageServerId(server)
    )
    (live / "link.bin").symlink_to("big.bin")
    use_case = SearchFiles(
        uow=_stopped_uow(community, server),
        file_store=StorageFileStoreAdapter(storage=storage),
        max_file_bytes=100,  # far below big.bin, far above the link's listed size
    )

    result = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        query="NEEDLE",
        by="content",
        max_results=100,
    )

    assert set(result.paths) == {"small.txt"}


# --- a mutation's raw fs errno becomes an edge outcome at the seam (issue #2433) ---
#
# The fs adapter models the raw errnos (over-long name, a file blocking a needed
# parent); these pin that the seam then maps them onto the edge vocabulary so none
# reaches the edge as a bare 500. Over-long DESTINATION -> 422 InvalidFilePathError
# (reason ``name_too_long``); over-long SOURCE -> 404 ServerFileNotFoundError; a
# non-directory blocking a component -> 409 FileAlreadyExistsError.

_TOO_LONG = "x" * 300  # past NAME_MAX (255) on every mainstream filesystem


async def test_over_long_destination_is_invalid_path_with_name_too_long(
    tmp_path: Path,
) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    with pytest.raises(InvalidFilePathError) as write_exc:
        await adapter.write_file(
            community_id=cid, server_id=sid, rel_path=_TOO_LONG, content=b"x"
        )
    assert write_exc.value.reason == "name_too_long"
    with pytest.raises(InvalidFilePathError) as mkdir_exc:
        await adapter.make_dir(community_id=cid, server_id=sid, rel_path=_TOO_LONG)
    assert mkdir_exc.value.reason == "name_too_long"
    with pytest.raises(InvalidFilePathError) as rename_exc:
        await adapter.rename_file(
            community_id=cid,
            server_id=sid,
            from_path="server.properties",
            to_path=_TOO_LONG,
        )
    assert rename_exc.value.reason == "name_too_long"


async def test_over_long_source_is_file_not_found(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)

    with pytest.raises(ServerFileNotFoundError):
        await adapter.delete_file(community_id=cid, server_id=sid, rel_path=_TOO_LONG)
    with pytest.raises(ServerFileNotFoundError):
        await adapter.rename_file(
            community_id=cid, server_id=sid, from_path=_TOO_LONG, to_path="moved"
        )


async def test_a_file_occupied_parent_is_a_conflict(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = _scope()
    await _seed(storage, community, server)
    adapter = StorageFileStoreAdapter(storage=storage)
    cid, sid = CommunityId(community), ServerId(server)
    # ``server.properties`` is a regular file; a path under it reaches its leaf
    # through a non-directory.
    under_file = "server.properties/child"

    with pytest.raises(FileAlreadyExistsError):
        await adapter.write_file(
            community_id=cid, server_id=sid, rel_path=under_file, content=b"x"
        )
    with pytest.raises(FileAlreadyExistsError):
        await adapter.make_dir(community_id=cid, server_id=sid, rel_path=under_file)
    with pytest.raises(FileAlreadyExistsError):
        await adapter.rename_file(
            community_id=cid,
            server_id=sid,
            from_path="server.properties",
            to_path=under_file,
        )
