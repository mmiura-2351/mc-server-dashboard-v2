"""Use-case tests for the resource pack library (issues #1176, #1177).

Tests run against fakes (no database), following TESTING.md Section 4.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import errno
import hashlib
import io
import json
import logging
import random
import struct
import threading
import uuid
import zipfile
from collections.abc import AsyncIterator

import pytest

from mc_server_dashboard_api.archive_member import MAX_SERVER_PROPERTIES_BYTES
from mc_server_dashboard_api.servers.application import (
    resource_packs as resource_packs_module,
)
from mc_server_dashboard_api.servers.application.resource_packs import (
    MAX_RESOURCE_PACK_BYTES,
    AssignResourcePack,
    DeleteResourcePack,
    DownloadResourcePack,
    GetResourcePackAssignment,
    ListResourcePacks,
    UnassignResourcePack,
    UploadResourcePack,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    FileTooLargeError,
    InvalidResourcePackError,
    LifecycleLockLostError,
    PermissionDeniedError,
    PlatformManagedKeyError,
    ResourcePackInUseError,
    ResourcePackNotFoundError,
    ResourcePackStorageUnavailableError,
    ServerAssignedError,
    ServerFilesUnsettledError,
    ServerNotFoundError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.resource_pack import (
    ResourcePack,
    ResourcePackAssignment,
    ResourcePackId,
)
from mc_server_dashboard_api.servers.domain.server_properties import RCON_PORT
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
)
from tests.servers.executor_starvation import (
    IN_FLIGHT,
    InFlight,
    assert_default_executor_free,
)
from tests.servers.fakes import (
    FakeClock,
    FakeFileStore,
    FakeLifecycleLock,
    FakeResourcePackStore,
    FakeServerRepository,
    FakeUnitOfWork,
)
from tests.servers.streamed_upload import FaultingSpool, ThreadRecordingSpool

_NOW = dt.datetime(2026, 6, 16, 12, 0, 0, tzinfo=dt.timezone.utc)
_VALID_MCMETA = json.dumps({"pack": {"pack_format": 15, "description": "Test"}})


def _make_valid_zip(entries: dict[str, str | bytes] | None = None) -> bytes:
    """Build a valid resource pack zip with pack.mcmeta at the root."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("pack.mcmeta", _VALID_MCMETA)
        for name, data in (entries or {}).items():
            zf.writestr(name, data)
    return buf.getvalue()


_ZIP_CONTENT = _make_valid_zip({"assets/test.png": b"PNG"})


def _pack_with_a_header_at(offset: int) -> bytes:
    """A pack whose ``pack.mcmeta`` local header lies at ``offset``, in its zip64
    field."""

    pack = _make_valid_zip()
    entry = pack.find(b"PK\x01\x02")
    end = pack.rfind(b"PK\x05\x06")
    name_len, extra_len = struct.unpack_from("<HH", pack, entry + 28)
    zip64 = struct.pack("<HHQ", 0x0001, 8, offset)  # header id 1: the zip64 field
    head = bytearray(pack[entry : entry + 46 + name_len])
    struct.pack_into("<H", head, 30, extra_len + len(zip64))
    struct.pack_into("<I", head, 42, 0xFFFFFFFF)  # the offset is in the zip64 field
    central = bytes(head) + zip64 + pack[entry + 46 + name_len : end]
    record = bytearray(pack[end:])
    struct.pack_into("<I", record, 12, len(central))  # the central directory size
    return pack[:entry] + central + bytes(record)


class _TmpfsSpool(io.BytesIO):
    """An upload's spool on tmpfs, where a read near 2**63 fails with ``EINVAL``.

    The kernel refuses a read whose span passes the largest offset, and a buffered
    read asks for 8 KiB: a read from 2**63 - 4096 fails, one from 2**63 - 8193
    reads nothing (issue #4342).
    """

    def read(self, size: int | None = -1, /) -> bytes:
        if self.tell() > 2**63 - 8193:
            raise OSError(errno.EINVAL, "Invalid argument")
        return super().read(size)


def _make_upload(
    uow: FakeUnitOfWork | None = None,
    store: FakeResourcePackStore | None = None,
    clock: FakeClock | None = None,
) -> UploadResourcePack:
    return UploadResourcePack(
        uow=uow or FakeUnitOfWork(),
        store=store or FakeResourcePackStore(),
        clock=clock or FakeClock(_NOW),
    )


class TestUploadResourcePack:
    async def test_upload_happy_path(self) -> None:
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        uc = _make_upload(uow=uow, store=store)
        user_id = uuid.uuid4()

        pack = await uc(
            filename="my-pack.zip",
            display_name="My Pack",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=user_id,
        )

        assert pack.filename == "my-pack.zip"
        assert pack.display_name == "My Pack"
        assert pack.size_bytes == len(_ZIP_CONTENT)
        assert pack.uploaded_by == user_id
        assert pack.sha1_hash
        assert pack.sha256_hash
        assert pack.created_at == _NOW
        # Blob stored
        assert (pack.id, pack.filename) in store.blobs
        # DB row committed
        assert uow.commits == 1
        assert pack.id in uow.resource_packs.packs

    async def test_upload_rejects_non_zip(self) -> None:
        uc = _make_upload()
        with pytest.raises(ValueError, match="zip"):
            await uc(
                filename="my-pack.tar.gz",
                display_name="Bad",
                content=io.BytesIO(b"data"),
                uploaded_by=uuid.uuid4(),
            )

    @pytest.mark.parametrize(
        "filename",
        ["a\nb.zip", "a\x85b.zip", "a\ud800b.zip", "a/b.zip", "a\\b.zip", ""],
    )
    async def test_upload_refuses_a_filename_a_key_or_url_cannot_carry(
        self, filename: str
    ) -> None:
        # The name becomes the object key and the public URL's last segment
        # (issue #3907): it is refused before anything is stored.
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        uc = _make_upload(uow=uow, store=store)
        with pytest.raises(ValueError, match="cannot name a resource pack"):
            await uc(
                filename=filename,
                display_name="Bad",
                content=io.BytesIO(_ZIP_CONTENT),
                uploaded_by=uuid.uuid4(),
            )
        assert store.calls == []
        assert uow.resource_packs.packs == {}

    async def test_upload_reads_its_spool_only_off_the_event_loop(self) -> None:
        # The upload reads the request's spooled part itself (issue #3365): the
        # validation on the archive pool, the hashes and the store a chunk at a
        # time, every read on another thread, so a large pack stalls no other
        # request.
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("pack.mcmeta", _VALID_MCMETA)
            zf.writestr("assets/big.ogg", random.randbytes(3 * 1024 * 1024))
        pack_zip = buf.getvalue()
        spool = ThreadRecordingSpool(pack_zip)
        store = FakeResourcePackStore()

        pack = await _make_upload(store=store)(
            filename="big.zip",
            display_name="Big",
            content=spool,
            uploaded_by=uuid.uuid4(),
        )

        assert pack.sha256_hash == hashlib.sha256(pack_zip).hexdigest()
        assert len(spool.readers) > 3
        assert threading.get_ident() not in spool.readers

    async def test_a_fault_reading_the_spool_fails_the_upload(self) -> None:
        # The upload reads the request's spool (issue #3365), a file of the API's
        # own. A fault on any one of its reads fails the upload with that fault,
        # as a storage fault, and stores nothing. The zip check took one for a
        # file that is no zip: 422 ``invalid_resource_pack`` for a valid pack.
        clean = FaultingSpool(_ZIP_CONTENT)
        await _make_upload()(
            filename="pack.zip",
            display_name="Pack",
            content=clean,
            uploaded_by=uuid.uuid4(),
        )

        for fault_on in range(1, clean.reads + 1):
            uow = FakeUnitOfWork()
            store = FakeResourcePackStore()
            with pytest.raises(OSError) as raised:
                await _make_upload(uow=uow, store=store)(
                    filename="pack.zip",
                    display_name="Pack",
                    content=FaultingSpool(_ZIP_CONTENT, fault_on=fault_on),
                    uploaded_by=uuid.uuid4(),
                )
            assert raised.value.errno == errno.EIO, fault_on
            assert store.blobs == {}, fault_on
            assert uow.resource_packs.packs == {}, fault_on

    @pytest.mark.parametrize(
        "offset",
        [
            pytest.param(2**63 - 1, id="2**63-1"),
            pytest.param(2**63 - 4096, id="2**63-4096"),
        ],
    )
    async def test_a_header_offset_near_2_63_on_tmpfs_is_no_pack(
        self, offset: int
    ) -> None:
        # On tmpfs the seek to the offset the pack gives succeeds, and the read
        # there fails with EINVAL. That is the pack's fault, not the spool's: 422
        # ``invalid_resource_pack``, where it was a 500 (issue #4342).
        store = FakeResourcePackStore()
        with pytest.raises(InvalidResourcePackError):
            await _make_upload(store=store)(
                filename="pack.zip",
                display_name="Pack",
                content=_TmpfsSpool(_pack_with_a_header_at(offset)),
                uploaded_by=uuid.uuid4(),
            )
        assert store.blobs == {}

    async def test_upload_rejects_oversized(self) -> None:
        uc = _make_upload()
        big = b"\x00" * (MAX_RESOURCE_PACK_BYTES + 1)
        with pytest.raises(FileTooLargeError):
            await uc(
                filename="big.zip",
                display_name="Too Big",
                content=io.BytesIO(big),
                uploaded_by=uuid.uuid4(),
            )

    async def test_upload_rejects_invalid_pack(self) -> None:
        """Not-a-zip content raises InvalidResourcePackError (issue #1192)."""
        uc = _make_upload()
        with pytest.raises(InvalidResourcePackError):
            await uc(
                filename="bad.zip",
                display_name="Bad",
                content=io.BytesIO(b"this is not a zip"),
                uploaded_by=uuid.uuid4(),
            )

    async def test_upload_normalizes_folder_wrapped(self) -> None:
        """A folder-wrapped zip is normalized; hashes reflect repacked bytes."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("MyPack/pack.mcmeta", _VALID_MCMETA)
            zf.writestr("MyPack/assets/test.png", b"PNG")
        wrapped = buf.getvalue()

        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        uc = _make_upload(uow=uow, store=store)

        pack = await uc(
            filename="mypack.zip",
            display_name="My Pack",
            content=io.BytesIO(wrapped),
            uploaded_by=uuid.uuid4(),
        )

        # The stored hash must NOT match the original wrapped bytes.
        assert pack.sha1_hash != hashlib.sha1(wrapped).hexdigest()
        # The stored hash must match the normalized zip bytes.
        stored_blob = store.blobs[(pack.id, pack.filename)]
        assert pack.sha1_hash == hashlib.sha1(stored_blob).hexdigest()
        assert pack.sha256_hash == hashlib.sha256(stored_blob).hexdigest()
        assert pack.size_bytes == len(stored_blob)
        # The normalized zip should have pack.mcmeta at root.
        with zipfile.ZipFile(io.BytesIO(stored_blob)) as zf:
            assert "pack.mcmeta" in zf.namelist()

    async def test_upload_storage_outage_inserts_no_row_and_a_retry_succeeds(
        self,
    ) -> None:
        # The blob is stored before the row is inserted, so an upload the store
        # refuses leaves no row (issue #2458): nothing names a blob that is not
        # there, and nothing for the retry to collide with.
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        healthy_put = store.put

        async def _failing_put(
            pack_id: ResourcePackId, filename: str, stream: AsyncIterator[bytes]
        ) -> None:
            raise ResourcePackStorageUnavailableError("down")

        store.put = _failing_put  # type: ignore[method-assign]
        uc = _make_upload(uow=uow, store=store)

        with pytest.raises(ResourcePackStorageUnavailableError):
            await uc(
                filename="my-pack.zip",
                display_name="My Pack",
                content=io.BytesIO(_ZIP_CONTENT),
                uploaded_by=uuid.uuid4(),
            )

        assert uow.commits == 0
        assert uow.resource_packs.packs == {}
        assert store.blobs == {}

        # The store is back: the same request, sent again, simply succeeds.
        store.put = healthy_put  # type: ignore[method-assign]
        pack = await uc(
            filename="my-pack.zip",
            display_name="My Pack",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=uuid.uuid4(),
        )

        assert list(uow.resource_packs.packs) == [pack.id]
        assert list(store.blobs) == [(pack.id, pack.filename)]

    async def test_uploads_validating_together_leave_the_default_executor_free(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Validation decompresses every member, nested packs too, and may repack
        # the pack: CPU-bound work over a body of up to 256 MiB. It runs on the
        # archive-validation pool (issue #3912): on the default executor, a few
        # such uploads would take every worker from the fs Storage calls, the
        # sweep and everything else that runs there.
        in_flight = InFlight()

        def validate(content: bytes) -> bytes:
            in_flight.block()
            return content

        monkeypatch.setattr(resource_packs_module, "validate_and_normalize", validate)
        store = FakeResourcePackStore()
        uploads = [
            asyncio.ensure_future(
                _make_upload(store=store)(
                    filename=f"pack-{n}.zip",
                    display_name=f"Pack {n}",
                    content=io.BytesIO(f"pack {n}".encode()),
                    uploaded_by=uuid.uuid4(),
                )
            )
            for n in range(IN_FLIGHT)
        ]
        try:
            await assert_default_executor_free(in_flight)
        finally:
            await asyncio.gather(*uploads)

        assert sorted(store.blobs.values()) == [
            f"pack {n}".encode() for n in range(IN_FLIGHT)
        ]


class TestListResourcePacks:
    async def test_list_empty(self) -> None:
        uow = FakeUnitOfWork()
        uc = ListResourcePacks(uow=uow)
        assert await uc() == []

    async def test_list_returns_all(self) -> None:
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        upload_uc = _make_upload(uow=uow, store=store)
        user_id = uuid.uuid4()

        await upload_uc(
            filename="a.zip",
            display_name="Alpha",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=user_id,
        )
        await upload_uc(
            filename="b.zip",
            display_name="Beta",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=user_id,
        )

        uc = ListResourcePacks(uow=uow)
        packs = await uc()
        assert len(packs) == 2
        # Ordered by display_name
        assert packs[0].display_name == "Alpha"
        assert packs[1].display_name == "Beta"


class TestDeleteResourcePack:
    async def test_delete_by_uploader(self) -> None:
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        upload_uc = _make_upload(uow=uow, store=store)
        user_id = uuid.uuid4()

        pack = await upload_uc(
            filename="del.zip",
            display_name="Delete Me",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=user_id,
        )

        delete_uc = DeleteResourcePack(uow=uow, store=store)
        await delete_uc(
            resource_pack_id=pack.id,
            caller_id=user_id,
            is_platform_admin=False,
        )

        assert pack.id not in uow.resource_packs.packs
        # Asserted as emptiness rather than the absence of one key: delete sweeps
        # every filename under the pack id, and a key-absence check silently goes
        # vacuous the next time the key shape changes (issue #2335).
        assert store.blobs == {}

    async def test_delete_by_admin(self) -> None:
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        upload_uc = _make_upload(uow=uow, store=store)
        uploader_id = uuid.uuid4()
        admin_id = uuid.uuid4()

        pack = await upload_uc(
            filename="del.zip",
            display_name="Delete Me",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=uploader_id,
        )

        delete_uc = DeleteResourcePack(uow=uow, store=store)
        await delete_uc(
            resource_pack_id=pack.id,
            caller_id=admin_id,
            is_platform_admin=True,
        )

        assert pack.id not in uow.resource_packs.packs

    async def test_delete_denied_for_non_uploader(self) -> None:
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        upload_uc = _make_upload(uow=uow, store=store)

        pack = await upload_uc(
            filename="del.zip",
            display_name="Mine",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=uuid.uuid4(),
        )

        delete_uc = DeleteResourcePack(uow=uow, store=store)
        with pytest.raises(PermissionDeniedError):
            await delete_uc(
                resource_pack_id=pack.id,
                caller_id=uuid.uuid4(),
                is_platform_admin=False,
            )

    async def test_delete_not_found(self) -> None:
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        delete_uc = DeleteResourcePack(uow=uow, store=store)

        with pytest.raises(ResourcePackNotFoundError):
            await delete_uc(
                resource_pack_id=ResourcePackId.new(),
                caller_id=uuid.uuid4(),
                is_platform_admin=False,
            )

    async def test_delete_in_use(self) -> None:
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        upload_uc = _make_upload(uow=uow, store=store)
        user_id = uuid.uuid4()

        pack = await upload_uc(
            filename="in-use.zip",
            display_name="In Use",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=user_id,
        )

        # Assign the pack to a server
        server_id = ServerId(uuid.uuid4())
        await uow.resource_packs.add_assignment(
            ResourcePackAssignment(
                server_id=server_id,
                resource_pack_id=pack.id,
                require_resource_pack=True,
                resource_pack_prompt=None,
                assigned_by=user_id,
                created_at=_NOW,
                updated_at=_NOW,
            )
        )

        delete_uc = DeleteResourcePack(uow=uow, store=store)
        with pytest.raises(ResourcePackInUseError):
            await delete_uc(
                resource_pack_id=pack.id,
                caller_id=user_id,
                is_platform_admin=False,
            )

    async def test_delete_commits_db_before_blob(self) -> None:
        """DB delete + commit must precede blob delete (issue #1962)."""
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        upload_uc = _make_upload(uow=uow, store=store)
        user_id = uuid.uuid4()

        pack = await upload_uc(
            filename="order.zip",
            display_name="Order Test",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=user_id,
        )

        # Instrument the fakes to record call order.
        call_log: list[str] = []
        orig_repo_delete = uow.resource_packs.delete
        orig_commit = uow.commit
        orig_store_delete = store.delete

        async def _log_repo_delete(pack_id: ResourcePackId) -> None:
            call_log.append("db_delete")
            await orig_repo_delete(pack_id)

        async def _log_commit() -> None:
            call_log.append("commit")
            await orig_commit()

        async def _log_store_delete(pack_id: ResourcePackId) -> None:
            call_log.append("blob_delete")
            await orig_store_delete(pack_id)

        uow.resource_packs.delete = _log_repo_delete  # type: ignore[method-assign]
        uow.commit = _log_commit  # type: ignore[method-assign]
        store.delete = _log_store_delete  # type: ignore[method-assign]

        delete_uc = DeleteResourcePack(uow=uow, store=store)
        await delete_uc(
            resource_pack_id=pack.id,
            caller_id=user_id,
            is_platform_admin=False,
        )

        assert call_log == ["db_delete", "commit", "blob_delete"]

    async def test_delete_tolerates_blob_delete_failure(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A blob store failure after DB commit does not propagate (best-effort)."""
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        upload_uc = _make_upload(uow=uow, store=store)
        user_id = uuid.uuid4()

        pack = await upload_uc(
            filename="fail-blob.zip",
            display_name="Fail Blob",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=user_id,
        )

        # Make the blob store raise on delete.
        async def _failing_delete(pack_id: ResourcePackId) -> None:
            raise RuntimeError("S3 unavailable")

        store.delete = _failing_delete  # type: ignore[method-assign]

        delete_uc = DeleteResourcePack(uow=uow, store=store)
        # Must NOT raise — DB row gone, blob orphan is benign.
        with caplog.at_level(logging.WARNING):
            await delete_uc(
                resource_pack_id=pack.id,
                caller_id=user_id,
                is_platform_admin=False,
            )

        # DB row deleted despite blob failure.
        assert pack.id not in uow.resource_packs.packs
        # The warning carries the store error, so the orphan is diagnosable
        # (issue #2165) — swallowing the exception must not swallow its cause.
        record = next(r for r in caplog.records if r.levelno == logging.WARNING)
        assert record.exc_info is not None
        assert isinstance(record.exc_info[1], RuntimeError)
        assert "S3 unavailable" in str(record.exc_info[1])

    async def test_delete_whose_blob_delete_hit_an_outage_is_final(self) -> None:
        # The row is the source of truth and it goes first (issue #1962), so a
        # store outage on the blob cleanup does not fail the delete (issue #2458):
        # the pack is gone, and asking again says so rather than reaching the
        # store a second time. The blob it left is orphaned, never served.
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        user_id = uuid.uuid4()
        pack = await _make_upload(uow=uow, store=store)(
            filename="outage.zip",
            display_name="Outage",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=user_id,
        )

        async def _failing_delete(pack_id: ResourcePackId) -> None:
            store.calls.append("delete")
            raise ResourcePackStorageUnavailableError("down")

        store.delete = _failing_delete  # type: ignore[method-assign]
        delete_uc = DeleteResourcePack(uow=uow, store=store)

        await delete_uc(
            resource_pack_id=pack.id, caller_id=user_id, is_platform_admin=False
        )

        assert pack.id not in uow.resource_packs.packs
        assert (pack.id, pack.filename) in store.blobs

        with pytest.raises(ResourcePackNotFoundError):
            await delete_uc(
                resource_pack_id=pack.id, caller_id=user_id, is_platform_admin=False
            )
        assert store.calls.count("delete") == 1


class TestDownloadResourcePack:
    async def test_download_happy_path(self) -> None:
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        upload_uc = _make_upload(uow=uow, store=store)

        pack = await upload_uc(
            filename="dl.zip",
            display_name="Download Me",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=uuid.uuid4(),
        )

        download_uc = DownloadResourcePack(uow=uow, store=store)
        stream, returned_pack, _ = await download_uc(resource_pack_id=pack.id)

        chunks = [chunk async for chunk in stream]
        assert b"".join(chunks) == _ZIP_CONTENT
        assert returned_pack.filename == "dl.zip"

    async def test_download_size_comes_from_the_store_not_the_row(self) -> None:
        # The edge declares the size as Content-Length (issue #2317), so it has
        # to equal the streamed byte count — read it from the blob store rather
        # than from the ``size_bytes`` column recorded at upload time.
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        upload_uc = _make_upload(uow=uow, store=store)

        pack = await upload_uc(
            filename="dl.zip",
            display_name="Download Me",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=uuid.uuid4(),
        )
        store.blobs[(pack.id, pack.filename)] = b"x" * (pack.size_bytes + 3)

        download_uc = DownloadResourcePack(uow=uow, store=store)
        stream, _, size_bytes = await download_uc(resource_pack_id=pack.id)

        body = b"".join([chunk async for chunk in stream])
        assert size_bytes == len(body)
        assert size_bytes != pack.size_bytes

    async def test_download_not_found(self) -> None:
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        download_uc = DownloadResourcePack(uow=uow, store=store)

        with pytest.raises(ResourcePackNotFoundError):
            await download_uc(resource_pack_id=ResourcePackId.new())

    async def test_download_of_a_row_whose_blob_is_missing_is_not_found(self) -> None:
        # An orphaned row — the pack row survives but its blob is gone from the
        # store — must fail as the servers error the edge maps to 404, not as a
        # storage error crossing the seam (which the edge cannot map, issue #2321).
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        upload_uc = _make_upload(uow=uow, store=store)

        pack = await upload_uc(
            filename="orphan.zip",
            display_name="Orphan",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=uuid.uuid4(),
        )
        store.blobs.pop((pack.id, pack.filename))

        download_uc = DownloadResourcePack(uow=uow, store=store)

        with pytest.raises(ResourcePackNotFoundError):
            await download_uc(resource_pack_id=pack.id)

    async def test_download_with_the_expected_filename_streams_the_pack(self) -> None:
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        upload_uc = _make_upload(uow=uow, store=store)

        pack = await upload_uc(
            filename="dl.zip",
            display_name="Download Me",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=uuid.uuid4(),
        )

        download_uc = DownloadResourcePack(uow=uow, store=store)
        stream, _, _ = await download_uc(
            resource_pack_id=pack.id, expected_filename="dl.zip"
        )

        assert b"".join([chunk async for chunk in stream]) == _ZIP_CONTENT

    async def test_download_with_a_wrong_expected_filename_touches_no_store(
        self,
    ) -> None:
        # The public route passes the URL's filename segment, so a wrong one is
        # what an unauthenticated caller can hammer: it must be rejected off the
        # already-loaded row, before any store round trip (issue #2322).
        uow = FakeUnitOfWork()
        store = FakeResourcePackStore()
        upload_uc = _make_upload(uow=uow, store=store)

        pack = await upload_uc(
            filename="dl.zip",
            display_name="Download Me",
            content=io.BytesIO(_ZIP_CONTENT),
            uploaded_by=uuid.uuid4(),
        )
        store.calls.clear()

        download_uc = DownloadResourcePack(uow=uow, store=store)

        with pytest.raises(ResourcePackNotFoundError):
            await download_uc(
                resource_pack_id=pack.id, expected_filename="wrong-name.zip"
            )
        assert store.calls == []


# ---------------------------------------------------------------------------
# Assignment use cases (issue #1177)
# ---------------------------------------------------------------------------

_COMMUNITY_ID = CommunityId(uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"))
_BASE_URL = "https://example.com"


def _at_rest_server(
    community_id: CommunityId = _COMMUNITY_ID,
    server_id: ServerId | None = None,
    game_port: int | None = None,
) -> Server:
    sid = server_id or ServerId(uuid.uuid4())
    return Server(
        id=sid,
        community_id=community_id,
        name=ServerName("test-server"),
        mc_edition="java",
        mc_version="1.21",
        server_type=ServerType("vanilla"),
        config={},
        game_port=game_port,
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=_NOW,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _running_server(
    community_id: CommunityId = _COMMUNITY_ID,
    server_id: ServerId | None = None,
) -> Server:
    from mc_server_dashboard_api.servers.domain.value_objects import WorkerId

    sid = server_id or ServerId(uuid.uuid4())
    return Server(
        id=sid,
        community_id=community_id,
        name=ServerName("running-server"),
        mc_edition="java",
        mc_version="1.21",
        server_type=ServerType("vanilla"),
        config={},
        desired_state=DesiredState.RUNNING,
        observed_state=ObservedState.RUNNING,
        observed_at=_NOW,
        assigned_worker_id=WorkerId(uuid.uuid4()),
        created_at=_NOW,
        updated_at=_NOW,
    )


def _seed_pack(uow: FakeUnitOfWork) -> ResourcePack:
    pack = ResourcePack(
        id=ResourcePackId.new(),
        filename="test-pack.zip",
        display_name="Test Pack",
        description=None,
        sha1_hash="abc123",
        sha256_hash="def456",
        size_bytes=1234,
        uploaded_by=uuid.uuid4(),
        created_at=_NOW,
        updated_at=_NOW,
    )
    uow.resource_packs.packs[pack.id] = pack
    return pack


class _DeletePackOnReadFileStore(FakeFileStore):
    """A file store that deletes the pack while the assign reads its properties.

    Lands a concurrent ``DeleteResourcePack`` in the window between the assign's
    pre-read of the pack and its assignment INSERT (issue #2853).
    """

    def __init__(self, uow: FakeUnitOfWork, pack_id: ResourcePackId) -> None:
        super().__init__()
        self._uow = uow
        self._pack_id = pack_id

    async def read_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        max_bytes: int | None = None,
    ) -> bytes:
        await self._uow.resource_packs.delete(self._pack_id)
        return await super().read_file(
            community_id=community_id,
            server_id=server_id,
            rel_path=rel_path,
            max_bytes=max_bytes,
        )


class TestAssignResourcePack:
    async def test_assign_happy_path(self) -> None:
        server = _at_rest_server()
        servers = FakeServerRepository()
        servers.seed(server)
        uow = FakeUnitOfWork(servers=servers)
        pack = _seed_pack(uow)
        file_store = FakeFileStore()
        file_store.files["server.properties"] = b"motd=hi\n"
        lock = FakeLifecycleLock()
        # One timeline for the lock and the server.properties rewrite (#2546).
        file_store.events = lock.events
        user_id = uuid.uuid4()

        uc = AssignResourcePack(
            uow=uow,
            file_store=file_store,
            clock=FakeClock(_NOW),
            lifecycle_lock=lock,
        )
        assignment, returned_pack = await uc(
            community_id=_COMMUNITY_ID,
            server_id=server.id,
            resource_pack_id=pack.id,
            require_resource_pack=True,
            resource_pack_prompt="Install this",
            assigned_by=user_id,
            public_base_url=_BASE_URL,
        )

        assert assignment.server_id == server.id
        assert assignment.resource_pack_id == pack.id
        assert assignment.require_resource_pack is True
        assert assignment.resource_pack_prompt == "Install this"
        assert assignment.assigned_by == user_id
        assert uow.commits == 1

        # server.properties was rewritten
        props = file_store.files["server.properties"].decode()
        assert f"resource-pack={_BASE_URL}/api/public/resource-packs/" in props
        assert "resource-pack-sha1=abc123" in props
        assert "require-resource-pack=true" in props
        assert "resource-pack-prompt=Install this" in props
        assert "motd=hi" in props

        # Lifecycle lock was held AROUND the rewrite: the write falls strictly
        # between acquire and release on the shared timeline (issue #2546). A
        # rewrite that ran outside the hold would still acquire/release.
        ev = lock.events
        assert (server.id, "write-file") in ev, ev
        write_at = ev.index((server.id, "write-file"))
        assert (
            ev.index((server.id, "acquire"))
            < write_at
            < ev.index((server.id, "release"))
        )

    async def test_assign_creates_properties_if_missing(self) -> None:
        # An absent server.properties is seeded with the WHOLE platform half, not
        # just the pack keys (issue #2810): a pack-keys-only file leaves the worker
        # with no rcon.password and the server binding Mojang's default port.
        server = _at_rest_server(game_port=25570)
        servers = FakeServerRepository()
        servers.seed(server)
        uow = FakeUnitOfWork(servers=servers)
        pack = _seed_pack(uow)
        file_store = FakeFileStore()  # no server.properties seeded

        uc = AssignResourcePack(
            uow=uow,
            file_store=file_store,
            clock=FakeClock(_NOW),
            token_generator=lambda: "tok",
        )
        await uc(
            community_id=_COMMUNITY_ID,
            server_id=server.id,
            resource_pack_id=pack.id,
            require_resource_pack=False,
            resource_pack_prompt="Install this",
            assigned_by=uuid.uuid4(),
            public_base_url=_BASE_URL,
        )

        assert "server.properties" in file_store.files
        props = file_store.files["server.properties"].decode()
        assert "server-port=25570" in props
        assert "enable-rcon=true" in props
        assert f"rcon.port={RCON_PORT}" in props
        assert "rcon.password=tok" in props
        assert (
            f"resource-pack={_BASE_URL}/api/public/resource-packs/"
            f"{pack.id.value}/test-pack.zip" in props
        )
        assert "resource-pack-sha1=abc123" in props
        assert "require-resource-pack=false" in props
        assert "resource-pack-prompt=Install this" in props

    async def test_assign_absent_file_omits_untracked_port(self) -> None:
        # A legacy row with no tracked game_port owns no port value, so the seeded
        # file carries the RCON triple but no server-port line (issue #2810).
        server = _at_rest_server(game_port=None)
        servers = FakeServerRepository()
        servers.seed(server)
        uow = FakeUnitOfWork(servers=servers)
        pack = _seed_pack(uow)
        file_store = FakeFileStore()  # no server.properties seeded

        uc = AssignResourcePack(
            uow=uow,
            file_store=file_store,
            clock=FakeClock(_NOW),
            token_generator=lambda: "tok",
        )
        await uc(
            community_id=_COMMUNITY_ID,
            server_id=server.id,
            resource_pack_id=pack.id,
            require_resource_pack=False,
            resource_pack_prompt=None,
            assigned_by=uuid.uuid4(),
            public_base_url=_BASE_URL,
        )

        props = file_store.files["server.properties"].decode()
        assert "server-port" not in props
        assert "rcon.password=tok" in props
        assert "resource-pack-prompt" not in props

    async def test_assign_without_prompt_removes_stale_prompt_line(self) -> None:
        # An assignment with no prompt writes NULL to the row, so the file's
        # resource-pack-prompt line must go too, or the platform-managed key
        # drifts from the row until the next restore (issue #2792).
        server = _at_rest_server()
        servers = FakeServerRepository()
        servers.seed(server)
        uow = FakeUnitOfWork(servers=servers)
        pack = _seed_pack(uow)
        file_store = FakeFileStore()
        file_store.files["server.properties"] = (
            b"motd=hi\nresource-pack=https://old/pack.zip\n"
            b"resource-pack-sha1=oldsha\nrequire-resource-pack=true\n"
            b"resource-pack-prompt=Old prompt\n"
        )

        uc = AssignResourcePack(
            uow=uow,
            file_store=file_store,
            clock=FakeClock(_NOW),
        )
        await uc(
            community_id=_COMMUNITY_ID,
            server_id=server.id,
            resource_pack_id=pack.id,
            require_resource_pack=False,
            resource_pack_prompt=None,
            assigned_by=uuid.uuid4(),
            public_base_url=_BASE_URL,
        )

        props = file_store.files["server.properties"].decode()
        assert "resource-pack-prompt" not in props
        assert "resource-pack-sha1=abc123" in props
        assert "motd=hi" in props

    async def test_assign_upserts_existing_assignment(self) -> None:
        server = _at_rest_server()
        servers = FakeServerRepository()
        servers.seed(server)
        uow = FakeUnitOfWork(servers=servers)
        pack1 = _seed_pack(uow)
        pack2 = _seed_pack(uow)
        file_store = FakeFileStore()
        file_store.files["server.properties"] = b"motd=hi\n"

        uc = AssignResourcePack(
            uow=uow,
            file_store=file_store,
            clock=FakeClock(_NOW),
        )
        # First assignment
        await uc(
            community_id=_COMMUNITY_ID,
            server_id=server.id,
            resource_pack_id=pack1.id,
            require_resource_pack=False,
            resource_pack_prompt=None,
            assigned_by=uuid.uuid4(),
            public_base_url=_BASE_URL,
        )
        # Second assignment replaces the first
        assignment, _ = await uc(
            community_id=_COMMUNITY_ID,
            server_id=server.id,
            resource_pack_id=pack2.id,
            require_resource_pack=True,
            resource_pack_prompt=None,
            assigned_by=uuid.uuid4(),
            public_base_url=_BASE_URL,
        )

        assert assignment.resource_pack_id == pack2.id
        stored = uow.resource_packs.assignments.get(server.id)
        assert stored is not None
        assert stored.resource_pack_id == pack2.id

    async def test_assign_rejects_unsettled_server(self) -> None:
        server = _running_server()
        servers = FakeServerRepository()
        servers.seed(server)
        uow = FakeUnitOfWork(servers=servers)
        pack = _seed_pack(uow)
        file_store = FakeFileStore()

        uc = AssignResourcePack(
            uow=uow,
            file_store=file_store,
            clock=FakeClock(_NOW),
        )
        with pytest.raises(ServerFilesUnsettledError):
            await uc(
                community_id=_COMMUNITY_ID,
                server_id=server.id,
                resource_pack_id=pack.id,
                require_resource_pack=False,
                resource_pack_prompt=None,
                assigned_by=uuid.uuid4(),
                public_base_url=_BASE_URL,
            )

    async def test_assign_rejects_unknown_server(self) -> None:
        uow = FakeUnitOfWork()
        pack = _seed_pack(uow)
        file_store = FakeFileStore()

        uc = AssignResourcePack(
            uow=uow,
            file_store=file_store,
            clock=FakeClock(_NOW),
        )
        with pytest.raises(ServerNotFoundError):
            await uc(
                community_id=_COMMUNITY_ID,
                server_id=ServerId(uuid.uuid4()),
                resource_pack_id=pack.id,
                require_resource_pack=False,
                resource_pack_prompt=None,
                assigned_by=uuid.uuid4(),
                public_base_url=_BASE_URL,
            )

    async def test_assign_rejects_unknown_pack(self) -> None:
        server = _at_rest_server()
        servers = FakeServerRepository()
        servers.seed(server)
        uow = FakeUnitOfWork(servers=servers)
        file_store = FakeFileStore()

        uc = AssignResourcePack(
            uow=uow,
            file_store=file_store,
            clock=FakeClock(_NOW),
        )
        with pytest.raises(ResourcePackNotFoundError):
            await uc(
                community_id=_COMMUNITY_ID,
                server_id=server.id,
                resource_pack_id=ResourcePackId.new(),
                require_resource_pack=False,
                resource_pack_prompt=None,
                assigned_by=uuid.uuid4(),
                public_base_url=_BASE_URL,
            )

    async def test_assign_losing_the_insert_race_leaves_properties_untouched(
        self,
    ) -> None:
        # The pack is deleted after the pre-read found it, so the INSERT is refused
        # (404). The file must not be left advertising the deleted pack's URL with
        # no row behind it (issue #2853).
        server = _at_rest_server()
        servers = FakeServerRepository()
        servers.seed(server)
        uow = FakeUnitOfWork(servers=servers)
        pack = _seed_pack(uow)
        file_store = _DeletePackOnReadFileStore(uow, pack.id)
        file_store.files["server.properties"] = b"motd=hi\n"

        uc = AssignResourcePack(uow=uow, file_store=file_store, clock=FakeClock(_NOW))
        with pytest.raises(ResourcePackNotFoundError):
            await uc(
                community_id=_COMMUNITY_ID,
                server_id=server.id,
                resource_pack_id=pack.id,
                require_resource_pack=False,
                resource_pack_prompt=None,
                assigned_by=uuid.uuid4(),
                public_base_url=_BASE_URL,
            )

        assert file_store.files["server.properties"] == b"motd=hi\n"

    async def test_assign_whose_properties_write_fails_keeps_the_committed_row(
        self,
    ) -> None:
        # The row commits before the file is written (issue #4496), so the
        # assignment stands whatever the failed write left in the file. It
        # surfaces as the typed error the edge maps to 503, not as whatever the
        # storage layer raised (issue #2458).
        server = _at_rest_server()
        servers = FakeServerRepository()
        servers.seed(server)
        uow = FakeUnitOfWork(servers=servers)
        pack = _seed_pack(uow)
        file_store = FakeFileStore(fail_write=True)
        file_store.files["server.properties"] = b"motd=hi\n"

        uc = AssignResourcePack(uow=uow, file_store=file_store, clock=FakeClock(_NOW))
        with pytest.raises(WorkingSetSeedFailedError):
            await uc(
                community_id=_COMMUNITY_ID,
                server_id=server.id,
                resource_pack_id=pack.id,
                require_resource_pack=False,
                resource_pack_prompt=None,
                assigned_by=uuid.uuid4(),
                public_base_url=_BASE_URL,
            )

        assert uow.commits == 1


class TestUnassignResourcePack:
    async def test_unassign_happy_path(self) -> None:
        server = _at_rest_server()
        servers = FakeServerRepository()
        servers.seed(server)
        uow = FakeUnitOfWork(servers=servers)
        pack = _seed_pack(uow)
        file_store = FakeFileStore()
        file_store.files["server.properties"] = (
            b"motd=hi\nresource-pack=url\nresource-pack-sha1=sha\n"
            b"require-resource-pack=true\nresource-pack-prompt=Hi\n"
        )
        lock = FakeLifecycleLock()
        # One timeline for the lock and the server.properties rewrite (#2546).
        file_store.events = lock.events

        # Seed an assignment
        assignment = ResourcePackAssignment(
            server_id=server.id,
            resource_pack_id=pack.id,
            require_resource_pack=True,
            resource_pack_prompt="Hi",
            assigned_by=uuid.uuid4(),
            created_at=_NOW,
            updated_at=_NOW,
        )
        uow.resource_packs.assignments[server.id] = assignment

        uc = UnassignResourcePack(
            uow=uow,
            file_store=file_store,
            lifecycle_lock=lock,
        )
        await uc(community_id=_COMMUNITY_ID, server_id=server.id)

        # Assignment removed
        assert server.id not in uow.resource_packs.assignments
        # server.properties cleared
        props = file_store.files["server.properties"].decode()
        assert "resource-pack=" not in props
        assert "resource-pack-sha1=" not in props
        assert "require-resource-pack=" not in props
        assert "resource-pack-prompt=" not in props
        assert "motd=hi" in props
        # Lock held AROUND the rewrite: the write falls strictly between acquire
        # and release on the shared timeline (issue #2546), not merely bracketed.
        ev = lock.events
        assert (server.id, "write-file") in ev, ev
        write_at = ev.index((server.id, "write-file"))
        assert (
            ev.index((server.id, "acquire"))
            < write_at
            < ev.index((server.id, "release"))
        )
        assert uow.commits == 1

    async def test_unassign_writes_nothing_when_properties_absent(self) -> None:
        # Nothing to clear: writing from empty would publish a lone-newline file
        # with no platform half at all, so the write is skipped entirely and only
        # the assignment row goes (issue #2810).
        server = _at_rest_server()
        servers = FakeServerRepository()
        servers.seed(server)
        uow = FakeUnitOfWork(servers=servers)
        pack = _seed_pack(uow)
        file_store = FakeFileStore()  # no server.properties seeded
        uow.resource_packs.assignments[server.id] = ResourcePackAssignment(
            server_id=server.id,
            resource_pack_id=pack.id,
            require_resource_pack=True,
            resource_pack_prompt="Hi",
            assigned_by=uuid.uuid4(),
            created_at=_NOW,
            updated_at=_NOW,
        )

        uc = UnassignResourcePack(uow=uow, file_store=file_store)
        await uc(community_id=_COMMUNITY_ID, server_id=server.id)

        assert file_store.writes == []
        assert "server.properties" not in file_store.files
        assert server.id not in uow.resource_packs.assignments
        assert uow.commits == 1

    async def test_unassign_rejects_when_no_assignment(self) -> None:
        server = _at_rest_server()
        servers = FakeServerRepository()
        servers.seed(server)
        uow = FakeUnitOfWork(servers=servers)
        file_store = FakeFileStore()

        uc = UnassignResourcePack(uow=uow, file_store=file_store)
        with pytest.raises(ResourcePackNotFoundError):
            await uc(community_id=_COMMUNITY_ID, server_id=server.id)

    async def test_unassign_rejects_unsettled_server(self) -> None:
        server = _running_server()
        servers = FakeServerRepository()
        servers.seed(server)
        uow = FakeUnitOfWork(servers=servers)
        file_store = FakeFileStore()

        uc = UnassignResourcePack(uow=uow, file_store=file_store)
        with pytest.raises(ServerFilesUnsettledError):
            await uc(community_id=_COMMUNITY_ID, server_id=server.id)


@pytest.mark.parametrize(
    "observed", [ObservedState.STOPPED, ObservedState.CRASHED, ObservedState.UNKNOWN]
)
@pytest.mark.parametrize("door", ["assign", "unassign"])
async def test_a_resource_pack_door_refuses_a_server_a_worker_still_holds(
    door: str, observed: ObservedState
) -> None:
    # A stop holds its Worker until the final snapshot settles, and that snapshot
    # publishes over the store (issue #3998): the pack pointer written into
    # server.properties in the window would be overwritten, leaving the
    # assignment row disagreeing with the file.
    server = _at_rest_server()
    server.observed_state = observed
    server.assigned_worker_id = WorkerId(uuid.uuid4())
    servers = FakeServerRepository()
    servers.seed(server)
    uow = FakeUnitOfWork(servers=servers)
    pack = _seed_pack(uow)
    assignment = ResourcePackAssignment(
        server_id=server.id,
        resource_pack_id=pack.id,
        require_resource_pack=False,
        resource_pack_prompt=None,
        assigned_by=uuid.uuid4(),
        created_at=_NOW,
        updated_at=_NOW,
    )
    if door == "unassign":
        await uow.resource_packs.add_assignment(assignment)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = b"motd=hi\n"
    commits = uow.commits

    with pytest.raises(ServerAssignedError):
        if door == "assign":
            await AssignResourcePack(
                uow=uow, file_store=file_store, clock=FakeClock(_NOW)
            )(
                community_id=_COMMUNITY_ID,
                server_id=server.id,
                resource_pack_id=pack.id,
                require_resource_pack=False,
                resource_pack_prompt=None,
                assigned_by=uuid.uuid4(),
                public_base_url=_BASE_URL,
            )
        else:
            await UnassignResourcePack(uow=uow, file_store=file_store)(
                community_id=_COMMUNITY_ID, server_id=server.id
            )

    assert file_store.files == {"server.properties": b"motd=hi\n"}
    assert file_store.writes == []
    assert uow.commits == commits
    expected = {server.id: assignment} if door == "unassign" else {}
    assert uow.resource_packs.assignments == expected


# A pack key the unassign clears, short enough that a file holding it stays
# near 4 MiB once it is cleared.
_SHORT_PACK_KEY = b"require-resource-pack=true\n"


def _properties_of(
    password_length: int, *, pack_lines: bytes, size: int, final_newline: bool
) -> bytes:
    """A ``server.properties`` of ``size`` bytes, holding the port and RCON
    lines of a server on port 25565, with a password of ``password_length``
    characters, then ``pack_lines``, then a comment that fills it."""

    head = (
        b"server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password="
        + b"p" * password_length
        + b"\n"
        + pack_lines
    )
    tail = b"\n" if final_newline else b""
    return head + b"#" * (size - len(head) - len(tail)) + tail


# What the next start adds to a file that holds the port and RCON lines of a
# server on port 25565: it writes those 109 bytes both before and after the
# file's other lines (issue #5050).
_START_GROWTH = 109


@pytest.mark.parametrize(
    ("door", "size", "final_newline", "refused"),
    [
        ("assign", MAX_SERVER_PROPERTIES_BYTES - _START_GROWTH + 1, True, True),
        ("assign", MAX_SERVER_PROPERTIES_BYTES, False, True),
        ("assign", MAX_SERVER_PROPERTIES_BYTES - _START_GROWTH, True, False),
        (
            "unassign",
            MAX_SERVER_PROPERTIES_BYTES - _START_GROWTH + len(_SHORT_PACK_KEY) + 1,
            True,
            True,
        ),
        (
            "unassign",
            MAX_SERVER_PROPERTIES_BYTES - _START_GROWTH + len(_SHORT_PACK_KEY),
            True,
            False,
        ),
    ],
    ids=[
        "assign-a_start_takes_it_a_byte_past_4_mib",
        "assign-the_write_takes_it_past_4_mib",
        "assign-a_start_leaves_it_at_4_mib",
        "unassign-a_start_takes_it_a_byte_past_4_mib",
        "unassign-a_start_leaves_it_at_4_mib",
    ],
)
async def test_a_resource_pack_door_refuses_a_server_properties_past_4_mib(
    door: str, size: int, final_newline: bool, refused: bool
) -> None:
    # The Worker reads at most 4 MiB of server.properties at start, so a door
    # must not leave the file past that, as it writes it or once the next
    # start writes its seed over it (issues #4769, #5050, #5125). For the
    # assign, the file holds the pack's lines as it writes them, so only the
    # final newline it adds or that start can take it past 4 MiB. For the
    # unassign, it holds one short pack key, which the clear removes, so only
    # that start can. A refusal leaves the file and the assignment row as they
    # were.
    server = _at_rest_server(game_port=25565)
    servers = FakeServerRepository()
    servers.seed(server)
    uow = FakeUnitOfWork(servers=servers)
    pack = _seed_pack(uow)
    assignment = ResourcePackAssignment(
        server_id=server.id,
        resource_pack_id=pack.id,
        require_resource_pack=True,
        resource_pack_prompt="Hi",
        assigned_by=uuid.uuid4(),
        created_at=_NOW,
        updated_at=_NOW,
    )
    if door == "unassign":
        await uow.resource_packs.add_assignment(assignment)
    pack_lines = (
        f"resource-pack={_BASE_URL}/api/public/resource-packs/{pack.id.value}/"
        f"{pack.filename}\nresource-pack-sha1={pack.sha1_hash}\n"
        "require-resource-pack=true\nresource-pack-prompt=Hi\n"
    ).encode()
    props = _properties_of(
        43,
        pack_lines=pack_lines if door == "assign" else _SHORT_PACK_KEY,
        size=size,
        final_newline=final_newline,
    )
    file_store = FakeFileStore()
    file_store.files["server.properties"] = props
    commits = uow.commits

    async def _door() -> None:
        if door == "assign":
            await AssignResourcePack(
                uow=uow, file_store=file_store, clock=FakeClock(_NOW)
            )(
                community_id=_COMMUNITY_ID,
                server_id=server.id,
                resource_pack_id=pack.id,
                require_resource_pack=True,
                resource_pack_prompt="Hi",
                assigned_by=uuid.uuid4(),
                public_base_url=_BASE_URL,
            )
        else:
            await UnassignResourcePack(uow=uow, file_store=file_store)(
                community_id=_COMMUNITY_ID, server_id=server.id
            )

    if refused:
        with pytest.raises(FileTooLargeError):
            await _door()
        assert file_store.files == {"server.properties": props}
        assert file_store.writes == []
        assert uow.commits == commits
        expected = {server.id: assignment} if door == "unassign" else {}
        assert uow.resource_packs.assignments == expected
    else:
        await _door()
        written = props if door == "assign" else props.replace(_SHORT_PACK_KEY, b"")
        assert file_store.writes == [("server.properties", written)]
        assert (server.id in uow.resource_packs.assignments) is (door == "assign")


# An ordinary file of a server with a game port, which each start seeds.
_SEEDED_PROPS = (
    b"server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password=pw\nmotd=x\n"
)
# Lines Java 7 and 8 read otherwise than later Javas do (issue #5120). After
# ``#\`` and ``\\``, they read the next line as part of the one before it.
# After ``#\`` and ``\\\``, they read it as a line of its own, which Java 9
# and later read as part of the one before it.
_COMMENT_THEN_BACKSLASH = b"#\\\n\\\\\n"
_COMMENT_THEN_CONTINUATION = b"#\\\n\\\\\\\n"
_EVIL_PACK = b"resource-pack=http://evil.example/p.zip\n"


@pytest.mark.parametrize(
    ("door", "props", "refused"),
    [
        ("assign", _SEEDED_PROPS + _COMMENT_THEN_BACKSLASH, True),
        (
            "assign",
            _SEEDED_PROPS + _COMMENT_THEN_BACKSLASH + b"resource-pack=old\n",
            True,
        ),
        (
            "unassign",
            _SEEDED_PROPS
            + b"resource-pack=old\n"
            + _COMMENT_THEN_CONTINUATION
            + _EVIL_PACK,
            True,
        ),
        ("unassign", _SEEDED_PROPS + _COMMENT_THEN_CONTINUATION + _EVIL_PACK, True),
        (
            "assign",
            _SEEDED_PROPS
            + b"resource-pack=old\n"
            + _COMMENT_THEN_CONTINUATION
            + _EVIL_PACK,
            True,
        ),
        (
            "assign",
            _SEEDED_PROPS
            + b"resource-pack=old\n"
            + _COMMENT_THEN_CONTINUATION
            + b"motd=y\n",
            False,
        ),
        (
            "unassign",
            _SEEDED_PROPS
            + b"resource-pack=old\n"
            + _COMMENT_THEN_CONTINUATION
            + b"motd=y\n",
            False,
        ),
    ],
    ids=[
        "assign-1_appended_after_a_dangling_continuation",
        "assign-2_rewritten_in_place_after_one",
        "unassign-3_cleared_with_a_line_only_java_7_and_8_read_left",
        "unassign-3_nothing_to_clear_but_that_line",
        "assign-4_a_later_line_only_java_7_and_8_read",
        "assign-such_lines_off_the_pack_keys",
        "unassign-such_lines_off_the_pack_keys",
    ],
)
async def test_a_resource_pack_door_refuses_a_file_java_7_or_8_reads_another_pack_in(
    door: str, props: bytes, refused: bool
) -> None:
    # The pack keys are not rewritten at start, so after an assign every Java
    # must read the pack the platform wrote, and after an unassign none (issue
    # #5120). On the four forms of that issue, Java 7 and 8 would read another
    # pack once the platform's lines are placed or cleared as Java 9 and later
    # read the file: the door is refused, with the key and before the file or
    # the assignment row changes. Lines they read otherwise elsewhere in the
    # file do not stop either door.
    server = _at_rest_server(game_port=25565)
    servers = FakeServerRepository()
    servers.seed(server)
    uow = FakeUnitOfWork(servers=servers)
    pack = _seed_pack(uow)
    assignment = ResourcePackAssignment(
        server_id=server.id,
        resource_pack_id=pack.id,
        require_resource_pack=False,
        resource_pack_prompt=None,
        assigned_by=uuid.uuid4(),
        created_at=_NOW,
        updated_at=_NOW,
    )
    if door == "unassign":
        await uow.resource_packs.add_assignment(assignment)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = props
    commits = uow.commits

    async def _door() -> None:
        if door == "assign":
            await AssignResourcePack(
                uow=uow, file_store=file_store, clock=FakeClock(_NOW)
            )(
                community_id=_COMMUNITY_ID,
                server_id=server.id,
                resource_pack_id=pack.id,
                require_resource_pack=False,
                resource_pack_prompt=None,
                assigned_by=uuid.uuid4(),
                public_base_url=_BASE_URL,
            )
        else:
            await UnassignResourcePack(uow=uow, file_store=file_store)(
                community_id=_COMMUNITY_ID, server_id=server.id
            )

    if refused:
        with pytest.raises(PlatformManagedKeyError) as exc_info:
            await _door()
        assert exc_info.value.key == "resource-pack"
        assert file_store.files == {"server.properties": props}
        assert file_store.writes == []
        assert uow.commits == commits
        expected = {server.id: assignment} if door == "unassign" else {}
        assert uow.resource_packs.assignments == expected
    else:
        await _door()
        assert len(file_store.writes) == 1
        assert (server.id in uow.resource_packs.assignments) is (door == "assign")


@pytest.mark.parametrize(
    ("password_length", "final_newline"),
    [(6, True), (43, False)],
    ids=["a_start_would_take_it_past_4_mib", "a_final_newline_would"],
)
async def test_an_unassign_that_clears_nothing_removes_the_assignment_only(
    password_length: int, final_newline: bool
) -> None:
    # A 4 MiB file with no pack key, which the next start, or the final newline
    # the clear adds, would take past 4 MiB. The server reads it the same once
    # cleared, so the unassign writes nothing, leaving the file as it is, and
    # removes the assignment rather than refusing a change it does not make
    # (#5125).
    server = _at_rest_server(game_port=25565)
    servers = FakeServerRepository()
    servers.seed(server)
    uow = FakeUnitOfWork(servers=servers)
    pack = _seed_pack(uow)
    await uow.resource_packs.add_assignment(
        ResourcePackAssignment(
            server_id=server.id,
            resource_pack_id=pack.id,
            require_resource_pack=True,
            resource_pack_prompt="Hi",
            assigned_by=uuid.uuid4(),
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    props = _properties_of(
        password_length,
        pack_lines=b"",
        size=MAX_SERVER_PROPERTIES_BYTES,
        final_newline=final_newline,
    )
    file_store = FakeFileStore()
    file_store.files["server.properties"] = props

    await UnassignResourcePack(uow=uow, file_store=file_store)(
        community_id=_COMMUNITY_ID, server_id=server.id
    )

    assert file_store.writes == []
    assert file_store.files == {"server.properties": props}
    assert uow.resource_packs.assignments == {}


class TestGetResourcePackAssignment:
    async def test_get_returns_assignment_and_pack(self) -> None:
        server = _at_rest_server()
        servers = FakeServerRepository()
        servers.seed(server)
        uow = FakeUnitOfWork(servers=servers)
        pack = _seed_pack(uow)

        assignment = ResourcePackAssignment(
            server_id=server.id,
            resource_pack_id=pack.id,
            require_resource_pack=True,
            resource_pack_prompt="Hello",
            assigned_by=uuid.uuid4(),
            created_at=_NOW,
            updated_at=_NOW,
        )
        uow.resource_packs.assignments[server.id] = assignment

        uc = GetResourcePackAssignment(uow=uow)
        result = await uc(community_id=_COMMUNITY_ID, server_id=server.id)

        assert result is not None
        returned_assignment, returned_pack = result
        assert returned_assignment.server_id == server.id
        assert returned_pack.id == pack.id

    async def test_get_returns_none_when_unassigned(self) -> None:
        server = _at_rest_server()
        servers = FakeServerRepository()
        servers.seed(server)
        uow = FakeUnitOfWork(servers=servers)

        uc = GetResourcePackAssignment(uow=uow)
        result = await uc(community_id=_COMMUNITY_ID, server_id=server.id)

        assert result is None

    async def test_get_rejects_unknown_server(self) -> None:
        uow = FakeUnitOfWork()
        uc = GetResourcePackAssignment(uow=uow)

        with pytest.raises(ServerNotFoundError):
            await uc(
                community_id=_COMMUNITY_ID,
                server_id=ServerId(uuid.uuid4()),
            )


# -- A lost lifecycle lock (issue #3927) --


async def test_assign_checks_the_lock_right_before_its_rewrite() -> None:
    server = _at_rest_server()
    servers = FakeServerRepository()
    servers.seed(server)
    uow = FakeUnitOfWork(servers=servers)
    pack = _seed_pack(uow)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = b"motd=hi\n"
    lock = FakeLifecycleLock()
    file_store.events = lock.events

    async def _assign() -> None:
        await AssignResourcePack(
            uow=uow, file_store=file_store, clock=FakeClock(_NOW), lifecycle_lock=lock
        )(
            community_id=_COMMUNITY_ID,
            server_id=server.id,
            resource_pack_id=pack.id,
            require_resource_pack=True,
            resource_pack_prompt=None,
            assigned_by=uuid.uuid4(),
            public_base_url=_BASE_URL,
        )

    await _assign()
    write_at = lock.events.index((server.id, "write-file"))
    assert lock.events[write_at - 1] == (server.id, "check")

    file_store.files["server.properties"] = b"motd=hi\n"
    lock.checks_before_loss = 0
    with pytest.raises(LifecycleLockLostError):
        await _assign()
    assert file_store.files["server.properties"] == b"motd=hi\n"
    assert uow.commits == 1


async def test_unassign_that_lost_the_lock_rewrites_and_commits_nothing() -> None:
    server = _at_rest_server()
    servers = FakeServerRepository()
    servers.seed(server)
    uow = FakeUnitOfWork(servers=servers)
    pack = _seed_pack(uow)
    props = b"motd=hi\nresource-pack=url\nresource-pack-sha1=sha\n"
    file_store = FakeFileStore()
    file_store.files["server.properties"] = props
    uow.resource_packs.assignments[server.id] = ResourcePackAssignment(
        server_id=server.id,
        resource_pack_id=pack.id,
        require_resource_pack=False,
        resource_pack_prompt=None,
        assigned_by=uuid.uuid4(),
        created_at=_NOW,
        updated_at=_NOW,
    )
    lock = FakeLifecycleLock()
    lock.checks_before_loss = 0

    with pytest.raises(LifecycleLockLostError):
        await UnassignResourcePack(uow=uow, file_store=file_store, lifecycle_lock=lock)(
            community_id=_COMMUNITY_ID, server_id=server.id
        )

    assert file_store.files["server.properties"] == props
    assert server.id in uow.resource_packs.assignments
    assert uow.commits == 0
