"""Live object-backend contract tests against a real S3-compatible endpoint.

The adapter's behaviour is otherwise proven against the in-memory stub; this
module exercises the load-bearing STORAGE.md Section 4.2/7.3 assumptions against
a *real* endpoint
so a backend that violates one is caught before it ships as the default:

1. **Read-after-write on overwrite PUT** of the single ``current.json`` pointer
   object — the atomic publish flip depends on last-writer-wins + read-after-write.
2. **Server-side CopyObject** — both publish and file-version retention copy
   objects server-side; a copy that round-trips bytes would still pass here, but a
   copy that silently no-ops or corrupts would not.
3. **Multipart upload + prefix ListObjectsV2** — every working-set member is
   uploaded via multipart and listed by prefix. So is a file past one 8 MiB part
   written from an upload's spool.

4. **Backup readability probe** — the sweep's per-backup health check pulls every
   archive byte back out of the store, so a sound archive must read
   back sound against a real endpoint, and a bit-rotted one must be flagged.

It also exercises the startup ``sweep`` path against the real endpoint: SeaweedFS's
ListMultipartUploads omits the optional ``Initiated`` timestamp, so the adapter
age-gates uploads via ``ListParts`` (per-part ``LastModified``) instead — a recent
orphan is left alone, an old one is reclaimed (see ``object_client``).

Gated on ``MCD_TEST_S3_ENDPOINT`` (with ``MCD_TEST_S3_BUCKET`` /
``MCD_TEST_S3_ACCESS_KEY`` / ``MCD_TEST_S3_SECRET_KEY``); skipped cleanly when
unset so ``make check`` / CI stay green without an S3 instance. Run locally with a
throwaway SeaweedFS — see ``docs/dev/DEPLOYMENT.md`` "Running the live SeaweedFS
contract tests".
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

import aioboto3
import pytest
from botocore.exceptions import ClientError

from mc_server_dashboard_api.member_name import MAX_PATH_BYTES, member_name_refusal
from mc_server_dashboard_api.storage.adapters.object_client import (
    make_s3_client_factory,
)
from mc_server_dashboard_api.storage.adapters.object_store import (
    ObjectStorage,
    S3Client,
    S3ClientFactory,
)
from mc_server_dashboard_api.storage.adapters.ownership import (
    OWNER_MARKER,
    ObjectStoreOwnership,
)
from mc_server_dashboard_api.storage.domain.errors import (
    ArchiveUnreadableError,
    NotFoundError,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    BackupKey,
    CommunityId,
    RelPath,
    ServerId,
)
from tests.storage.helpers import (
    drain,
    healthy_region_bytes,
    new_scope,
    read_tar,
    region_targz,
    tar_stream,
)
from tests.store_ownership import UnaskedStoreDatabase

# One healthy region body, reused by the readability-probe archives below.
_REGION = healthy_region_bytes()

_ENDPOINT = os.environ.get("MCD_TEST_S3_ENDPOINT")
_BUCKET = os.environ.get("MCD_TEST_S3_BUCKET", "mcsd")
_ACCESS_KEY = os.environ.get("MCD_TEST_S3_ACCESS_KEY", "mcsdaccess")
_SECRET_KEY = os.environ.get("MCD_TEST_S3_SECRET_KEY", "mcsdsecret")

pytestmark = pytest.mark.skipif(
    _ENDPOINT is None,
    reason="MCD_TEST_S3_ENDPOINT not set (no live S3 endpoint)",
)


def _factory(bucket: str = _BUCKET) -> S3ClientFactory:
    assert _ENDPOINT is not None
    return make_s3_client_factory(
        endpoint=_ENDPOINT,
        bucket=bucket,
        access_key=_ACCESS_KEY,
        secret_key=_SECRET_KEY,
        connect_timeout=10.0,
        read_timeout=60.0,
        retry_max_attempts=5,
    )


def _scope() -> tuple[CommunityId, ServerId]:
    # A fresh scope per test so concurrent/repeated runs against one bucket are
    # disjoint (mirroring the per-run scratch DB pattern).
    return new_scope()


async def test_pointer_overwrite_put_is_read_after_write() -> None:
    # Hard requirement 1: a single-object overwrite PUT of the pointer object is
    # immediately visible (last-writer-wins + read-after-write). This is the one
    # atomic step the publish flip relies on.
    factory = _factory()
    key = f"communities/{uuid.uuid4().hex}/current.json"
    async with factory() as client:
        await client.put_object(key, b'{"snapshot":"A"}')
        assert await _read(client, key) == b'{"snapshot":"A"}'
        await client.put_object(key, b'{"snapshot":"B"}')
        assert await _read(client, key) == b'{"snapshot":"B"}'
        await client.delete_object(key)


async def test_copy_object_is_server_side_and_faithful() -> None:
    # Hard requirement 2: server-side CopyObject produces a byte-identical object
    # under the destination key (the publish + version-retention primitive).
    factory = _factory()
    base = f"communities/{uuid.uuid4().hex}/"
    src, dst = base + "src/r.0.0.mca", base + "dst/r.0.0.mca"
    body = healthy_region_bytes()
    async with factory() as client:
        await client.put_object(src, body)
        await client.copy_object(src, dst)
        assert await _read(client, dst) == body
        await client.delete_object(src)
        await client.delete_object(dst)


async def test_multipart_upload_and_prefix_list() -> None:
    # Hard requirement 3: a multipart upload (>= 2 parts) round-trips faithfully and
    # the object is found by a prefix ListObjectsV2 scan.
    factory = _factory()
    prefix = f"communities/{uuid.uuid4().hex}/snap/"
    key = prefix + "big.bin"
    chunks = [b"a" * (6 * 1024 * 1024), b"b" * (3 * 1024 * 1024)]

    async def parts() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    async with factory() as client:
        await client.upload_multipart(key, parts())
        assert await _read(client, key) == b"".join(chunks)
        listed = await client.list_objects(prefix)
        assert any(obj.key == key for obj in listed)
        await client.delete_object(key)


async def test_full_publish_hydrate_cycle() -> None:
    # The end-to-end Port path against the real endpoint: stage a working set,
    # publish it through the pointer flip, hydrate it back, and read a file. This
    # exercises CopyObject + multipart + pointer-flip together as the adapter wires
    # them.
    storage = ObjectStorage(_factory())
    community, server = _scope()
    files = {
        "server.properties": b"x=1\n",
        "world/region/r.0.0.mca": healthy_region_bytes(),
    }
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream(files))
    await storage.commit_snapshot(handle)

    hydrated = read_tar(await drain(storage.open_hydrate_source(community, server)))
    assert hydrated == files
    assert (
        await storage.read_file(community, server, RelPath("server.properties"))
        == b"x=1\n"
    )

    await storage.prune_to_final_snapshot(community, server)


async def test_a_file_written_from_a_spool_reads_back() -> None:
    # The plugin install writes its jar from the upload's spool, which the
    # adapter uploads in 8 MiB parts. A file past one part reads
    # back whole, written on a server never published and then over itself.
    storage = ObjectStorage(_factory())
    community, server = _scope()
    data = os.urandom(9 * 1024 * 1024)
    for _ in range(2):
        with tempfile.TemporaryFile() as spool:
            spool.write(data)
            spool.seek(0)
            await storage.write_file(community, server, RelPath("plugins/a.jar"), spool)
        assert (
            await storage.read_file(community, server, RelPath("plugins/a.jar")) == data
        )

    await storage.prune_to_final_snapshot(community, server)


async def _create_orphan_part(factory: S3ClientFactory, key: str) -> str:
    # Manufacture a real crash-leftover: a multipart upload with one uploaded part
    # left in-progress (never completed/aborted). SeaweedFS lists it WITHOUT
    # ``Initiated`` but DOES return the part's ``LastModified`` via ListParts.
    #
    # ``client._client`` is the raw aioboto3 client behind the adapter. The adapter's
    # public surface (the S3Client Port) deliberately exposes no "create a multipart
    # upload and leave it dangling" operation — completing/aborting is the only sane
    # public contract — so reaching the private client is the only way to FABRICATE
    # the crash-orphan state this test needs to verify the sweep against.
    async with factory() as client:
        created = await client._client.create_multipart_upload(  # type: ignore[attr-defined]
            Bucket=_BUCKET, Key=key
        )
        upload_id = created["UploadId"]
        await client._client.upload_part(  # type: ignore[attr-defined]
            Bucket=_BUCKET,
            Key=key,
            UploadId=upload_id,
            PartNumber=1,
            Body=b"z" * (6 * 1024 * 1024),
        )
    return str(upload_id)


async def test_startup_sweep_leaves_recent_orphan_multipart_upload() -> None:
    # A crash-leftover in-progress multipart upload is listed by SeaweedFS WITHOUT an
    # ``Initiated`` timestamp. The startup sweep must complete (not crash on the
    # missing field) and must NOT abort a RECENT upload: its effective age, derived
    # from its newest part's ``LastModified`` (ListParts), is below the 1h threshold.
    factory = _factory()
    storage = ObjectStorage(factory)
    community, server = _scope()
    key = (
        f"communities/{community.value}/servers/{server.value}/"
        "incoming/orphan/region/r.0.0.mca"
    )
    upload_id = await _create_orphan_part(factory, key)
    try:
        # Must not raise on the missing ``Initiated``.
        await storage.sweep()
        async with factory() as client:
            uploads = await client.list_multipart_uploads(
                f"communities/{community.value}/"
            )
        assert any(u.upload_id == upload_id for u in uploads)
    finally:
        async with factory() as client:
            await client.abort_multipart_upload(key, upload_id)


async def test_startup_sweep_reclaims_old_orphan_multipart_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A genuinely OLD orphan upload on SeaweedFS IS aborted by the sweep, its age
    # read from ListParts. We cannot make a live
    # store backdate a part's ``LastModified``, so we pin the OTHER half honestly —
    # drop the age threshold to 0 so the sweep treats the freshly-uploaded part
    # (real ListParts ``LastModified``, a moment in the past) as past-threshold. This
    # demonstrates the ListParts-derived age actually drives an abort end-to-end on
    # SeaweedFS; the 1h cutoff itself is pinned by the unit tests.
    from mc_server_dashboard_api.storage.adapters import object_store

    monkeypatch.setattr(object_store, "_MULTIPART_SWEEP_MIN_AGE_S", 0)
    factory = _factory()
    storage = ObjectStorage(factory)
    community, server = _scope()
    key = (
        f"communities/{community.value}/servers/{server.value}/"
        "incoming/orphan/region/r.0.0.mca"
    )
    upload_id = await _create_orphan_part(factory, key)
    aborted = False
    try:
        await storage.sweep()
        async with factory() as client:
            uploads = await client.list_multipart_uploads(
                f"communities/{community.value}/"
            )
        assert not any(u.upload_id == upload_id for u in uploads)
        aborted = True
    finally:
        if not aborted:
            async with factory() as client:
                await client.abort_multipart_upload(key, upload_id)


async def _drop_bucket(bucket: str) -> None:
    """Delete ``bucket`` from the endpoint, tolerating its absence.

    Deleting a bucket is outside the object-store Port, which is bucket-scoped by
    construction, so this talks to the endpoint directly rather than through
    ``_factory``. SeaweedFS's ``DeleteBucket`` drops the bucket's *collection*
    along with it, which is what returns the volumes it held (below). The bucket
    is legitimately absent both before the first run and after a run that failed
    before its first write, so ``NoSuchBucket`` is swallowed — a teardown that
    raised would mask the failure that caused it.
    """
    assert _ENDPOINT is not None
    session = aioboto3.Session(
        aws_access_key_id=_ACCESS_KEY, aws_secret_access_key=_SECRET_KEY
    )
    async with session.client("s3", endpoint_url=_ENDPOINT) as client:
        try:
            await client.delete_bucket(Bucket=bucket)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchBucket":
                raise


# The bucketless-store test's bucket. Fixed, not per-run unique, and dropped on
# both sides of the test — because SeaweedFS cannot be made to give a per-run
# bucket's storage back. It backs each bucket with a collection and
# grows a batch of up to 7 volumes into it out of the server's ``-volume.max``
# budget (10 by default on 4.56, 8 through 4.55), asynchronously: the first
# write returns as soon as ONE volume exists while the rest of the batch keeps
# landing. ``DeleteBucket`` deletes the collection, but only reclaims the
# volumes the master has by then: the rest land orphaned under a bucket that no
# longer exists, unreachable over S3. A unique name per run leaks that batch every
# run and exhausts the budget within a few runs; a fixed name bounds the leak to one
# batch, because the next run writes into the volumes the last one left instead
# of growing new ones, and its own teardown then reclaims them. The name is
# therefore load-bearing, not cosmetic.
#
# The cost is that two runs against ONE store must not overlap on this test —
# unlike the ``mcsd``-bucket tests above, which stay disjoint via ``new_scope``.
# A store is one developer's throwaway (DEPLOYMENT.md) or one CI job's container,
# so nothing shares one today.
_FRESH_BUCKET = "mcsdfresh"


async def test_fresh_bucketless_store_reads_as_empty_then_write_creates_it() -> None:
    # SeaweedFS auto-creates the bucket on first WRITE, not on read. A
    # fresh deployment's FastAPI lifespan runs the startup sweep before any write has
    # created the bucket, so every read raises NoSuchBucket. The full sweep() and the
    # representative reads (list/head/get) must all succeed as EMPTY against such a
    # bucketless store — otherwise the api crash-loops at boot on the shipped default.
    # The bucketless precondition is ESTABLISHED rather than assumed: whatever an
    # earlier run left under this name is dropped first.
    await _drop_bucket(_FRESH_BUCKET)
    factory = _factory(_FRESH_BUCKET)
    storage = ObjectStorage(factory)

    try:
        # Boot probes the store before it sweeps, and a bucketless store passes
        # the probe.
        assert _ENDPOINT is not None
        await storage.check_reachable(endpoint=_ENDPOINT, bucket=_FRESH_BUCKET)
        # The exact path that crash-looped: the startup sweep over a bucketless store.
        await storage.sweep()

        async with factory() as client:
            assert await client.list_objects("communities/") == []
            assert await client.first_key("communities/") is None
            assert await client.list_multipart_uploads("communities/") == []
            assert await client.head_object("communities/missing") is None
            with pytest.raises(NotFoundError):
                await _read(client, "communities/missing")

        # On a fresh deployment the first write is the claim's conditional put of
        # the store owner marker, so it is what creates the bucket.
        # A bucketless store holds no object, so a fresh database claims it
        # without being asked whether it names any.
        ownership = ObjectStoreOwnership(factory, bucket=_FRESH_BUCKET)
        await ownership.claim(uuid.UUID(int=1), database=UnaskedStoreDatabase())
        assert await ownership.refusal() is None

        async with factory() as client:
            await client.delete_object(OWNER_MARKER)
            # A plain write to the bucket the claim created; the just-written
            # object is then visible.
            key = "communities/probe.json"
            await client.put_object(key, b"{}")
            assert await client.head_object(key) == 2
            assert await _read(client, key) == b"{}"
            assert any(
                obj.key == key for obj in await client.list_objects("communities/")
            )
            await client.delete_object(key)
    finally:
        # Hand the collection's volumes back so the store stays runnable.
        await _drop_bucket(_FRESH_BUCKET)


async def test_backup_readability_probe_passes_a_sound_archive() -> None:
    # The object backend's health probe pulls every archive byte back out of the
    # store. Against a REAL endpoint, an archive that was just written must read
    # back sound — otherwise the sweep would mark healthy backups unreadable on the
    # deployment's own storage.
    storage = ObjectStorage(_factory())
    community, server = _scope()
    key = await _put_backup(
        storage, community, server, region_targz({"world/region/r.0.0.mca": _REGION})
    )

    report = await storage.check_backup_health(community, server, key)

    assert report.healthy


async def test_backup_readability_probe_flags_a_bit_rotted_archive() -> None:
    # The other half: bytes the store DOES produce in full, but which no longer
    # decompress to a matching gzip trailer. HEAD still declares the right length —
    # exactly why a length comparison alone cannot catch this class.
    factory = _factory()
    storage = ObjectStorage(factory)
    community, server = _scope()
    archive = region_targz({"world/region/r.0.0.mca": _REGION})
    key = await _put_backup(storage, community, server, archive)
    rotted = bytearray(archive)
    rotted[-5] ^= 0xFF  # inside the CRC32 + ISIZE trailer; the length is unchanged.
    object_key = storage._backup_key(community, server, key)
    async with factory() as client:
        await client.put_object(object_key, bytes(rotted))
        assert await client.head_object(object_key) == len(archive)

    with pytest.raises(ArchiveUnreadableError):
        await storage.check_backup_health(community, server, key)


async def test_ranged_backup_read_returns_only_the_requested_bytes() -> None:
    # A resumed download is served by a ranged GET. That the backend
    # honours ``Range`` is load-bearing — one that ignored it would return the whole
    # object while the 206 declares only the range's length, corrupting the
    # response. Proven here against the real endpoint, not just the stub.
    storage = ObjectStorage(_factory())
    community, server = _scope()
    key = await _put_backup(
        storage, community, server, region_targz({"world/region/r.0.0.mca": _REGION})
    )

    full = await drain(storage.open_backup(community, server, key))
    last = len(full) - 1
    tail = await drain(
        storage.open_backup(community, server, key, byte_range=(last - 9, last))
    )
    single = await drain(storage.open_backup(community, server, key, byte_range=(5, 5)))

    assert tail == full[-10:]
    assert single == full[5:6]


async def test_a_backup_member_named_with_a_backslash_restores_at_that_name() -> None:
    # The upload gate reads `\` as an ordinary name character, so a backup may
    # hold `world\..\x.dat`. A store that rewrote it to
    # `world/../x.dat` would refuse every restore of that backup.
    storage = ObjectStorage(_factory())
    community, server = _scope()
    members = {"server.properties": b"x=1\n", "world\\..\\x.dat": b"from-backup"}
    key = await _put_backup(storage, community, server, region_targz(members))

    await storage.restore_backup(community, server, key)

    hydrated = read_tar(await drain(storage.open_hydrate_source(community, server)))
    assert hydrated == members
    assert (
        await storage.read_file(community, server, RelPath("world\\..\\x.dat"))
        == b"from-backup"
    )

    await storage.prune_to_final_snapshot(community, server)


async def test_names_that_are_not_utf8_restore_and_hydrate_byte_identical() -> None:
    # A backup may hold DEL and a name byte that is not UTF-8, which botocore
    # cannot send in a key. The adapter escapes both into its keys.
    # The byte takes three bytes there, so the longest name the member-name rule
    # admits, 255 such bytes, makes a 765-byte last key segment. SeaweedFS's
    # filer refuses one over 255 bytes unless its max_file_name_length is
    # raised, as the deployment raises it to 1024.
    storage = ObjectStorage(_factory())
    community, server = _scope()
    longest = "world/" + "\udcff" * 255
    assert member_name_refusal(longest, is_dir=False) is None
    members = {"x\x7fy": b"del", "world/a\udcffb.dat": b"ff", longest: b"long"}
    key = await _put_backup(storage, community, server, region_targz(members))

    await storage.restore_backup(community, server, key)

    hydrated = read_tar(await drain(storage.open_hydrate_source(community, server)))
    assert _name_bytes(hydrated) == _name_bytes(members)
    assert await storage.read_file(community, server, RelPath(longest)) == b"long"

    await storage.prune_to_final_snapshot(community, server)


async def test_a_backup_member_at_the_path_cap_restores() -> None:
    # The longest path the member-name rule admits is what a 1024-byte key
    # carries below a restore's 177-byte staging prefix: a backup
    # the upload gate accepts restores. Components of 200 bytes stay under the
    # rule's 255-byte component bound.
    storage = ObjectStorage(_factory())
    community, server = _scope()
    parts, left = [], MAX_PATH_BYTES
    while left > 201:
        parts.append("p" * 200)
        left -= 201
    longest = "/".join([*parts, "p" * left])
    assert len(longest) == MAX_PATH_BYTES
    assert member_name_refusal(longest, is_dir=False) is None
    members = {"server.properties": b"x=1\n", longest: b"long"}
    key = await _put_backup(storage, community, server, region_targz(members))

    await storage.restore_backup(community, server, key)

    hydrated = read_tar(await drain(storage.open_hydrate_source(community, server)))
    assert hydrated == members

    await storage.prune_to_final_snapshot(community, server)


async def _within(seconds: int, holds: Callable[[], Awaitable[bool]]) -> bool:
    for _ in range(seconds):
        if await holds():
            return True
        await asyncio.sleep(1)
    return False


@pytest.mark.timeout(240)
async def test_a_file_at_a_removed_folders_path_is_kept() -> None:
    # SeaweedFS removes an emptied folder in the background, and can take a file stored
    # at its path since for that folder (``_forget_removed_folder``). It looks every
    # 30 s, at folders emptied longer ago than the store's cleanup delay, which this
    # test needs set to seconds (DEPLOYMENT.md, "Running the live SeaweedFS contract
    # tests").
    storage = ObjectStorage(_factory())
    community, server = _scope()

    async def write(path: str) -> None:
        await storage.write_file(community, server, RelPath(path), b"new")

    async def read(path: str) -> bytes:
        return await storage.read_file(community, server, RelPath(path))

    await write("source")
    await write("moved/x")
    for path in ("early/a", "late/sub/a", "renamed/sub/a", "to/x/sub/a"):
        await write(path)
    for folder in ("early", "late", "renamed", "to"):
        await storage.delete_dir(community, server, RelPath(folder))
    # While the store still holds the emptied folder.
    await write("early")

    async with _factory()() as client:
        root = await _live_root(storage, client, community, server)
        # Stored without the workaround, so that nothing queues ``raw`` before it is
        # emptied below.
        await client.put_object(root + "raw/a", b"new")

        async def the_folders_are_gone() -> bool:
            page = await client._client.list_objects_v2(  # type: ignore[attr-defined]
                Bucket=_BUCKET, Prefix=root, Delimiter="/"
            )
            listed = {p["Prefix"] for p in page.get("CommonPrefixes", [])}
            return not listed & {root + name + "/" for name in ("late", "to")}

        assert await _within(90, the_folders_are_gone), (
            "the store kept the emptied folders: is its cleanup delay set?"
        )
        # Between the store's two looks at each folder.
        await write("late")
        await storage.rename_file(
            community, server, RelPath("source"), RelPath("renamed")
        )
        await storage.rename_dir(community, server, RelPath("moved"), RelPath("to"))
        # The control: a file stored without the workaround where a folder was emptied
        # after those writes. Emptying a folder the store has not yet counted queues it
        # every time. The second look is not certain: it comes from a second delivery of
        # the store's own event, lost when it arrives before the folder is removed. The
        # store takes queued folders oldest first, so it removes this file no sooner
        # than its second look at ``late``, ``renamed`` and ``to``. The emptied folder
        # goes first: a file stored over it would be kept as the folder's marker.
        await storage.delete_dir(community, server, RelPath("raw"))
        await client.delete_object(root + "raw/")
        await client.put_object(root + "raw", b"new")

        async def the_unprotected_file_is_gone() -> bool:
            return await client.head_object(root + "raw") is None

        assert await _within(90, the_unprotected_file_is_gone), (
            "the store kept a file stored without the workaround: if this SeaweedFS "
            "no longer removes one, the workaround can go"
        )

    for path in ("early", "late", "renamed", "to/x"):
        assert await read(path) == b"new", path

    await storage.prune_to_final_snapshot(community, server)


async def _live_root(
    storage: ObjectStorage, client: S3Client, community: CommunityId, server: ServerId
) -> str:
    """The key prefix the server's files are stored under."""

    pointer = await _read(client, storage._pointer_key(community, server))
    return str(json.loads(pointer)["snapshot"])


def _name_bytes(files: dict[str, bytes]) -> dict[bytes, bytes]:
    return {
        name.encode("utf-8", "surrogateescape"): data for name, data in files.items()
    }


async def _put_backup(
    storage: ObjectStorage,
    community: CommunityId,
    server: ServerId,
    archive: bytes,
) -> BackupKey:
    async def _stream() -> AsyncIterator[bytes]:
        yield archive

    return await storage.put_backup(community, server, _stream())


async def _read(client: object, key: str) -> bytes:
    body = await client.get_object(key)  # type: ignore[attr-defined]
    return b"".join([chunk async for chunk in body])
