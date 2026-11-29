"""A backup the platform writes at a limit of the upload gate round-trips.

Restore, the health check and the upload gate count the same quantity toward
the same cap: every byte of the archive's decompressed stream (#3859). The
backup writers count it too, as they write, and write no backup past it. So a
backup written at the cap restores, is healthy and uploads again, and one byte
less is refused by all four. The writers count their members toward the gate's
entry cap the same way, the gate holds a backup to the character limits restore
does, and its compressed cap holds what the writers write (#3932). Each test runs
on both backends, under a cap taken from the archive the writer writes for a
small working set.
"""

from __future__ import annotations

import gzip
import io
import random
import tarfile
from pathlib import Path

import pytest

from mc_server_dashboard_api import archive_member
from mc_server_dashboard_api.archive_member import STORAGE_HEADER_LIMITS
from mc_server_dashboard_api.servers.application.backups import (
    MAX_BACKUP_ENTRIES,
    UploadBackup,
    _validate_backup_archive,
)
from mc_server_dashboard_api.servers.application.files import MAX_DECOMPRESSED_BYTES
from mc_server_dashboard_api.servers.domain.errors import InvalidBackupArchiveError
from mc_server_dashboard_api.storage.adapters import fs, object_store
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.errors import (
    ArchiveTooLargeError,
    ArchiveUnreadableError,
)
from mc_server_dashboard_api.storage.domain.port import Storage
from mc_server_dashboard_api.storage.domain.value_objects import (
    BackupKey,
    CommunityId,
    ServerId,
)
from tests.servers.fakes import (
    FakeBackupArchiveStore,
    FakeClock,
    FakeServerRepository,
    FakeUnitOfWork,
)
from tests.servers.test_backups import _COMMUNITY, _NOW, _at_rest
from tests.storage.fake_s3 import FakeS3Store, fake_s3_factory
from tests.storage.helpers import drain, new_scope, read_tar, stream_of, tar_stream

_FILES = {"server.properties": b"k=v", "world/level.dat": b"w" * 30_000}

# Enough random bytes, which gzip cannot shrink, as it cannot a world's region
# files, that gzip adds more to the archive (0.0305%, 20 KiB) than the zeros at the
# tar's end save (a few KiB).
_INCOMPRESSIBLE_BYTES = 64 * 1024 * 1024


class _Store:
    """One backend's store, opened under any cap."""

    def __init__(self, backend: str, root: Path) -> None:
        self._backend = backend
        self._root = root
        self._s3 = FakeS3Store()

    def under(self, cap: int, *, entries: int = MAX_BACKUP_ENTRIES) -> Storage:
        if self._backend == "fs":
            return FsStorage(
                self._root, max_restore_bytes=cap, max_backup_entries=entries
            )
        return ObjectStorage(
            fake_s3_factory(self._s3),
            max_restore_bytes=cap,
            max_backup_entries=entries,
        )


@pytest.fixture(params=["fs", "object"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> _Store:
    return _Store(request.param, tmp_path)


async def _backup_at_the_cap(
    store: _Store, files: dict[str, bytes] = _FILES
) -> tuple[CommunityId, ServerId, BackupKey, bytes, int]:
    """Publish ``files`` and back them up: the scope, the backup, its archive,
    and the length of its decompressed stream, which is the cap."""

    storage = store.under(1 << 30)
    community, server = new_scope()
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream(files, chunk=64 * 1024))
    await storage.commit_snapshot(handle)
    key = await storage.create_backup_from_current(community, server)
    archive = await drain(storage.open_backup(community, server, key))
    return community, server, key, archive, len(gzip.decompress(archive))


async def test_a_backup_written_at_the_cap_restores_and_uploads_again(
    store: _Store,
) -> None:
    community, server, _, _, cap = await _backup_at_the_cap(store)
    storage = store.under(cap)

    key = await storage.create_backup_from_current(community, server)
    archive = await drain(storage.open_backup(community, server, key))

    assert len(gzip.decompress(archive)) == cap
    assert (await storage.check_backup_health(community, server, key)).healthy
    await storage.restore_backup(community, server, key)
    assert read_tar(await drain(storage.open_hydrate_source(community, server))) == (
        _FILES
    )
    _validate_backup_archive(
        io.BytesIO(archive), max_entries=MAX_BACKUP_ENTRIES, max_decompressed_bytes=cap
    )


async def test_one_byte_under_the_cap_refuses_it_everywhere(store: _Store) -> None:
    community, server, _, archive, cap = await _backup_at_the_cap(store)
    storage = store.under(cap - 1)

    # The writer writes no such backup...
    with pytest.raises(ArchiveTooLargeError):
        await storage.create_backup_from_current(community, server)
    # ...and restore, the health check and the upload gate each refuse one.
    key = await storage.put_backup(community, server, stream_of(archive, chunk=8192))
    with pytest.raises(ArchiveTooLargeError):
        await storage.restore_backup(community, server, key)
    with pytest.raises(ArchiveTooLargeError):
        await storage.check_backup_health(community, server, key)
    with pytest.raises(InvalidBackupArchiveError, match="decompressed size"):
        _validate_backup_archive(
            io.BytesIO(archive),
            max_entries=MAX_BACKUP_ENTRIES,
            max_decompressed_bytes=cap - 1,
        )


async def test_a_backup_longer_than_its_tar_uploads_again(store: _Store) -> None:
    # gzip writes a tar of incompressible data longer than the tar, so the
    # backup the writer writes at the cap is longer than the cap. The gate's
    # compressed cap allows for that: under its production caps scaled to this
    # working set's, the backup uploads again.
    files = {
        "server.properties": b"k=v",
        "world/noise.bin": random.Random(3932).randbytes(_INCOMPRESSIBLE_BYTES),
    }
    community, server, _, _, cap = await _backup_at_the_cap(store, files)
    storage = store.under(cap)
    key = await storage.create_backup_from_current(community, server)
    archive = await drain(storage.open_backup(community, server, key))
    assert len(archive) > cap
    target = _at_rest()
    servers = FakeServerRepository()
    servers.seed(target)
    upload = UploadBackup(
        uow=FakeUnitOfWork(servers=servers),
        backup_store=FakeBackupArchiveStore(),
        clock=FakeClock(_NOW),
        max_bytes=cap * UploadBackup.max_bytes // UploadBackup.max_decompressed_bytes,
        max_decompressed_bytes=cap,
    )

    backup = await upload(
        community_id=_COMMUNITY, server_id=target.id, content=io.BytesIO(archive)
    )

    assert backup.size_bytes == len(archive)


def _members(archive: bytes) -> list[tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        return tar.getmembers()


async def test_a_backup_written_at_the_entry_cap_restores_and_uploads_again(
    store: _Store,
) -> None:
    # The entry cap counts the members the writer adds, as the gate counts the
    # members it walks: the fs writer adds a member for each directory too.
    community, server, _, archive, _ = await _backup_at_the_cap(store)
    entries = len(_members(archive))
    storage = store.under(1 << 30, entries=entries)

    key = await storage.create_backup_from_current(community, server)
    archive = await drain(storage.open_backup(community, server, key))

    assert len(_members(archive)) == entries
    assert (await storage.check_backup_health(community, server, key)).healthy
    await storage.restore_backup(community, server, key)
    assert read_tar(await drain(storage.open_hydrate_source(community, server))) == (
        _FILES
    )
    _validate_backup_archive(io.BytesIO(archive), max_entries=entries)


async def test_one_entry_under_the_cap_refuses_it_at_create_and_at_upload(
    store: _Store,
) -> None:
    community, server, _, archive, _ = await _backup_at_the_cap(store)
    entries = len(_members(archive))

    with pytest.raises(ArchiveTooLargeError):
        await store.under(1 << 30, entries=entries - 1).create_backup_from_current(
            community, server
        )
    with pytest.raises(InvalidBackupArchiveError, match="too many entries"):
        _validate_backup_archive(io.BytesIO(archive), max_entries=entries - 1)


def _held(archive: bytes) -> list[int]:
    """The characters each member of ``archive`` adds to what a walk counts the
    members holding (``EndCheckedReader.members``)."""

    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        return [
            len(member.name)
            + len(member.linkname)
            + sum(
                len(key) + len(value)
                for key, value in {**tar.pax_headers, **member.pax_headers}.items()
            )
            for member in tar
        ]


async def test_the_gate_holds_a_backup_to_the_character_limits_restore_does(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Under a character base patched down to what this backup's members hold:
    # a base one character short of that, which the base alone refuses, and the
    # least base the allowance a member takes, are accepted by restore, the
    # probe and the gate alike, and one character less is refused by all three.
    community, server, key, archive, _ = await _backup_at_the_cap(store)
    storage = store.under(1 << 30)
    held = _held(archive)
    least = max(
        sum(held[:count]) - count * STORAGE_HEADER_LIMITS.characters_a_member
        for count in range(1, len(held) + 1)
    )

    for base in (sum(held) - 1, least):
        monkeypatch.setattr(archive_member, "_HELD_CHARACTERS", base)
        assert (await storage.check_backup_health(community, server, key)).healthy
        await storage.restore_backup(community, server, key)
        _validate_backup_archive(io.BytesIO(archive), max_entries=len(held))

    monkeypatch.setattr(archive_member, "_HELD_CHARACTERS", least - 1)
    with pytest.raises(ArchiveUnreadableError):
        await storage.check_backup_health(community, server, key)
    with pytest.raises(ArchiveUnreadableError):
        await storage.restore_backup(community, server, key)
    with pytest.raises(InvalidBackupArchiveError, match="characters of names"):
        _validate_backup_archive(io.BytesIO(archive), max_entries=len(held))


def test_the_upload_gate_and_both_backends_hold_backups_to_one_cap() -> None:
    # What the tests above show under an injected cap holds in production only
    # while the gate's caps are the ones both backends restore and write under.
    assert (
        MAX_DECOMPRESSED_BYTES
        == fs._DEFAULT_MAX_RESTORE_BYTES
        == object_store._DEFAULT_MAX_RESTORE_BYTES
    )
    assert (
        UploadBackup.max_entries
        == MAX_BACKUP_ENTRIES
        == fs._DEFAULT_MAX_BACKUP_ENTRIES
        == object_store._DEFAULT_MAX_BACKUP_ENTRIES
    )
