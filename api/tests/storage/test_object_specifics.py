"""Object-adapter mechanics: pointer flip, staged uploads, prefix sweep.

The backend-agnostic Port contract is covered in ``test_port_contract.py`` against
both adapters. This file pins the object-specific realizations of STORAGE.md
Section 4.2/4.3/7.3 against the in-memory S3 stub (NO real cloud): the single
pointer object naming the live snapshot prefix, the atomic pointer flip across
each crash point, staged uploads landing under an ``incoming/`` prefix, and the
orphan-prefix sweep (lease-aware, keyed off the live pointer).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import gzip
import hashlib
import io
import json
import logging
import tarfile
import threading
import tracemalloc
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

import mc_server_dashboard_api.storage.adapters.object_store as object_store_mod
from mc_server_dashboard_api.storage.adapters.failure_seam import (
    CrashAt,
    InjectedCrash,
    PublishPhase,
)
from mc_server_dashboard_api.storage.adapters.fs import KEPT_BACKUP_RECORD
from mc_server_dashboard_api.storage.adapters.object_store import (
    _DIR_MARKER,
    _GENERATION,
    _POINTER,
    ObjectStorage,
    S3Client,
    S3Object,
    _spool_object,
    _spool_stream,
)
from mc_server_dashboard_api.storage.domain.errors import (
    ArchiveTooLargeError,
    ArchiveUnreadableError,
    FileTooLargeToReadError,
    IntegrityCheckError,
    MissingRegionsError,
    ObjectStoreUnavailableError,
    PathTraversalError,
    PrunedStoreError,
    RestorePartiallyPublishedError,
    RestorePublicationUnknownError,
    StaleGenerationError,
)
from mc_server_dashboard_api.storage.domain.port import (
    RESTORE_PUBLISHER,
    DirEntry,
    StoredServer,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    BackupKey,
    CommunityId,
    RelPath,
    ServerId,
)
from tests.storage.fake_s3 import (
    FakeS3Client,
    FakeS3Store,
    close_tracking_factory,
    fake_s3_factory,
)
from tests.storage.faulty_s3 import Faults, faulty_s3_factory
from tests.storage.helpers import (
    bomb_targz,
    drain,
    healthy_region_bytes,
    mode_invariant_corrupt_region_bytes,
    new_scope,
    read_tar,
    region_targz,
    stream_of,
    tar_bytes,
    tar_stream,
)


def _store_and_storage() -> tuple[FakeS3Store, ObjectStorage]:
    store = FakeS3Store()
    return store, ObjectStorage(close_tracking_factory(fake_s3_factory(store)))


def _server_prefix(community: CommunityId, server: ServerId) -> str:
    return f"communities/{community.value}/servers/{server.value}/"


async def _publish(
    storage: ObjectStorage,
    community: CommunityId,
    server: ServerId,
    files: dict[str, bytes],
    *,
    publisher: str | None = None,
) -> None:
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream(files))
    await storage.commit_snapshot(handle, publisher=publisher)


async def test_commit_does_not_use_the_client_after_its_context_closes() -> None:
    # A client call after the client's context exited would leak the real aioboto3
    # client's aiohttp ClientSession + connector. Refuse any client call made after
    # the client context closed; a publish must complete without one.
    store = FakeS3Store()
    storage = ObjectStorage(close_tracking_factory(fake_s3_factory(store)))
    community, server = new_scope()

    await _publish(
        storage, community, server, {"world/region/r.0.0.mca": healthy_region_bytes()}
    )

    assert await storage.current_generation(community, server) == 1


async def test_generation_and_publisher_share_one_atomic_marker_object() -> None:
    # The generation and the publishing Worker id live in ONE marker
    # object, not two. A crash between two separate PUTs could attribute the PREVIOUS
    # publisher to the NEW generation and invert the publish-time guard; one object
    # written by a single atomic PUT keeps the pair all-or-nothing.
    store, storage = _store_and_storage()
    community, server = new_scope()

    await _publish(storage, community, server, {"f": b"v1"}, publisher="w-a")

    generation_key = _server_prefix(community, server) + _GENERATION
    # Exactly one marker object, named ``generation`` — no separate ``publisher``.
    assert generation_key in store.objects
    assert (_server_prefix(community, server) + "publisher") not in store.objects
    # The single marker holds BOTH the generation (line 1) and the publisher (line 2),
    # and line 4 the snapshot the commit flipped the pointer to.
    live = json.loads(store.objects[_server_prefix(community, server) + _POINTER])
    assert store.objects[generation_key].decode().splitlines() == [
        "1",
        "w-a",
        "",
        live["snapshot"],
    ]
    assert await storage.current_generation(community, server) == 1
    assert await storage.current_publisher(community, server) == "w-a"

    # A publish with no declared id writes the generation alone (no publisher line).
    await _publish(storage, community, server, {"f": b"v2"})
    assert store.objects[generation_key].decode().splitlines() == ["2"]
    assert await storage.current_publisher(community, server) is None


async def test_pointer_object_names_the_live_snapshot_prefix() -> None:
    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"v1"})

    pointer_key = _server_prefix(community, server) + _POINTER
    assert pointer_key in store.objects
    snap_prefix = json.loads(store.objects[pointer_key])["snapshot"]
    assert snap_prefix.startswith(_server_prefix(community, server) + "snapshots/")
    # The pointed-at prefix actually holds the data object (read-after-write).
    assert any(k.startswith(snap_prefix) for k in store.objects)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"not json", id="not-json"),
        # ``json.loads`` raises RecursionError here.
        pytest.param(b"[" * 200000 + b"]" * 200000, id="nested-past-the-parser"),
        pytest.param(b"[]", id="not-an-object"),
        pytest.param(b'{"snapshot": null}', id="snapshot-not-a-string"),
    ],
)
async def test_a_pointer_that_does_not_parse_raises_value_error(body: bytes) -> None:
    store, storage = _store_and_storage()
    community, server = new_scope()
    store.objects[_server_prefix(community, server) + _POINTER] = body

    with pytest.raises(ValueError):
        await storage.list_dir(community, server, RelPath("."))


async def test_a_kept_backup_record_nested_past_the_parser_reads_as_none() -> None:
    # ``json.loads`` raises RecursionError here. Both backends read
    # the record with the same parser.
    store, storage = _store_and_storage()
    community, server = new_scope()
    record = _server_prefix(community, server) + KEPT_BACKUP_RECORD
    store.objects[record] = b"[" * 200000 + b"]" * 200000

    assert await storage.list_stored_servers() == [
        StoredServer(community, server, kept=None)
    ]


async def test_staged_uploads_land_under_incoming_prefix() -> None:
    store, storage = _store_and_storage()
    community, server = new_scope()
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream({"world/a": b"x"}))

    incoming = _server_prefix(community, server) + "incoming/"
    staged = [k for k in store.objects if k.startswith(incoming)]
    assert staged, "snapshot bytes must stage under incoming/ before publish"
    assert staged[0].endswith("world/a")


async def test_multipart_upload_consumes_parts_chunk_wise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A multipart upload streams part-by-part, never one whole-body read.

    Shrink the part size so a modest payload spans several parts, then assert the
    fake recorded more than one part: a client-side regression that buffered the
    stream whole (collapsing to a single part) would fail here (Section 7.3).
    """

    from mc_server_dashboard_api.storage.adapters import object_store

    monkeypatch.setattr(object_store, "_PART", 4096)
    store, storage = _store_and_storage()
    data = b"j" * (4096 * 3 + 17)  # spans multiple shrunk parts

    key = await storage.put_jar(stream_of(data, chunk=512))

    jar_key = f"jars/{key.sha256}.jar"
    assert store.objects[jar_key] == data
    assert store.multipart_parts[jar_key] > 1


@pytest.mark.parametrize(
    ("size", "multipart_uploads"),
    [(0, 0), (100, 0), (4096, 0), (4097, 1)],
)
async def test_a_file_of_one_part_is_written_in_one_put(
    monkeypatch: pytest.MonkeyPatch, size: int, multipart_uploads: int
) -> None:
    """A file written whole within its first part goes out in one PUT, as its
    bytes would: an extract writes each of its members from a file,
    and a multipart upload costs three requests where a PUT costs one."""

    monkeypatch.setattr(object_store_mod, "_PART", 4096)
    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"F"})
    data = b"m" * size

    await storage.write_file(community, server, RelPath("m.bin"), io.BytesIO(data))

    [key] = [key for key in store.objects if key.endswith("/m.bin")]
    assert store.objects[key] == data
    assert store.upload_calls.get(key, 0) == multipart_uploads


async def test_a_capped_read_counts_the_body_its_head_understated() -> None:
    """A body past ``max_bytes`` is refused though its HEAD sized it within the
    cap: a write can replace the object between the read's HEAD
    and its GET, so the cap holds on the bytes that arrive."""

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"F"})
    await storage.write_file(community, server, RelPath("m.bin"), io.BytesIO(b"m" * 10))
    [key] = [key for key in store.objects if key.endswith("/m.bin")]
    store.declared_sizes[key] = 6

    with pytest.raises(FileTooLargeToReadError):
        await storage.read_file(community, server, RelPath("m.bin"), max_bytes=6)


@pytest.mark.parametrize("phase", [PublishPhase.AFTER_STAGE, PublishPhase.AFTER_MOVE])
async def test_crash_before_pointer_flip_keeps_old_prefix_live(
    phase: PublishPhase,
) -> None:
    store = FakeS3Store()
    seeded = ObjectStorage(close_tracking_factory(fake_s3_factory(store)))
    community, server = new_scope()
    await _publish(seeded, community, server, {"f": b"OLD"})

    crashed = ObjectStorage(
        close_tracking_factory(fake_s3_factory(store)),
        failure_seam=CrashAt(phase),
    )
    handle = await crashed.begin_snapshot(community, server)
    await crashed.write_snapshot(handle, tar_stream({"f": b"NEW"}))
    with pytest.raises(InjectedCrash):
        await crashed.commit_snapshot(handle)

    # Invariant: the pointer still resolves to the OLD complete snapshot.
    reader = ObjectStorage(close_tracking_factory(fake_s3_factory(store)))
    blob = await drain(reader.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"OLD"}


async def test_crash_after_pointer_flip_keeps_new_prefix_live() -> None:
    store = FakeS3Store()
    seeded = ObjectStorage(close_tracking_factory(fake_s3_factory(store)))
    community, server = new_scope()
    await _publish(seeded, community, server, {"f": b"OLD"})

    crashed = ObjectStorage(
        close_tracking_factory(fake_s3_factory(store)),
        failure_seam=CrashAt(PublishPhase.AFTER_FLIP),
    )
    handle = await crashed.begin_snapshot(community, server)
    await crashed.write_snapshot(handle, tar_stream({"f": b"NEW"}))
    with pytest.raises(InjectedCrash):
        await crashed.commit_snapshot(handle)

    # The pointer PUT already happened, so the flip is the atomic point: NEW is live.
    reader = ObjectStorage(close_tracking_factory(fake_s3_factory(store)))
    blob = await drain(reader.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"NEW"}


@pytest.mark.parametrize(
    "phase",
    [PublishPhase.AFTER_STAGE, PublishPhase.AFTER_MOVE, PublishPhase.AFTER_FLIP],
)
async def test_sweep_reclaims_orphan_prefixes_idempotently(
    phase: PublishPhase,
) -> None:
    store = FakeS3Store()
    seeded = ObjectStorage(close_tracking_factory(fake_s3_factory(store)))
    community, server = new_scope()
    await _publish(seeded, community, server, {"f": b"OLD"})

    crashed = ObjectStorage(
        close_tracking_factory(fake_s3_factory(store)),
        failure_seam=CrashAt(phase),
    )
    handle = await crashed.begin_snapshot(community, server)
    await crashed.write_snapshot(handle, tar_stream({"f": b"NEW"}))
    with pytest.raises(InjectedCrash):
        await crashed.commit_snapshot(handle)

    recovered = ObjectStorage(close_tracking_factory(fake_s3_factory(store)))
    pointer_key = _server_prefix(community, server) + _POINTER
    generation_key = _server_prefix(community, server) + _GENERATION
    live_prefix = json.loads(store.objects[pointer_key])["snapshot"]

    await recovered.sweep()

    # No object survives outside the live snapshot prefix + the pointer + the
    # generation marker; incoming/ staging and any superseded snapshot
    # prefix are GC'd, but the server-prefix markers are kept.
    server_objs = [
        k for k in store.objects if k.startswith(_server_prefix(community, server))
    ]
    for key in server_objs:
        assert key in (pointer_key, generation_key) or key.startswith(live_prefix), key
    assert not any(
        k.startswith(_server_prefix(community, server) + "incoming/")
        for k in store.objects
    )

    # Idempotent + still readable after a second sweep.
    await recovered.sweep()
    blob = await drain(recovered.open_hydrate_source(community, server))
    assert read_tar(blob) in [{"f": b"OLD"}, {"f": b"NEW"}]


async def test_second_publish_gcs_superseded_prefix() -> None:
    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"v1"})
    pointer_key = _server_prefix(community, server) + _POINTER
    first_prefix = json.loads(store.objects[pointer_key])["snapshot"]

    await _publish(storage, community, server, {"f": b"v2"})
    second_prefix = json.loads(store.objects[pointer_key])["snapshot"]

    assert second_prefix != first_prefix
    # The superseded prefix's objects are GC'd right after the flip (Section 4.3).
    assert not any(k.startswith(first_prefix) for k in store.objects)


async def test_sweep_skips_leased_superseded_prefix_then_reclaims() -> None:
    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"OLD"})
    pointer_key = _server_prefix(community, server) + _POINTER
    old_prefix = json.loads(store.objects[pointer_key])["snapshot"]

    # Open + begin iterating the hydrate stream -> leases the OLD prefix.
    stream = storage.open_hydrate_source(community, server)
    first = await stream.__anext__()

    # A concurrent publish flips the pointer; the leased OLD prefix is NOT GC'd.
    await _publish(storage, community, server, {"f": b"NEW"})
    assert any(k.startswith(old_prefix) for k in store.objects)

    rest = await drain(stream)
    assert read_tar(first + rest) == {"f": b"OLD"}

    # Lease released; the next sweep reclaims the superseded prefix.
    await storage.sweep()
    assert not any(k.startswith(old_prefix) for k in store.objects)


async def test_sweep_reread_skips_prefix_made_live_after_pointer_read() -> None:
    """A publish whose new-prefix objects were already listed but whose pointer
    flip lands after the sweep read the pointer must not delete the now-live
    prefix.

    The sweep lists once, then reads the pointer once per candidate snapshot
    prefix, immediately before deleting it: if the pointer now names the
    candidate, the prefix is live and is skipped.
    """

    import json as _json

    from tests.storage.fake_s3 import FakeS3Client

    store = FakeS3Store()
    community, server = new_scope()
    seeded = ObjectStorage(close_tracking_factory(fake_s3_factory(store)))
    await _publish(seeded, community, server, {"f": b"OLD"})

    pointer_key = _server_prefix(community, server) + _POINTER
    old_prefix = _json.loads(store.objects[pointer_key])["snapshot"]

    # Simulate a concurrent publisher that has already copied its objects under a
    # fresh prefix (so they are in the sweep's listing) but has not yet flipped the
    # pointer. The name sorts after the live OLD prefix, so the sweep re-reads the
    # pointer for OLD first; the flip lands then, and the guard's re-read for this
    # NEW candidate sees it live and keeps it.
    new_prefix = _server_prefix(community, server) + "snapshots/zzz-concurrent-new/"
    store.objects[new_prefix + "f"] = b"NEW"

    # The flip lands during the sweep's very first pointer re-read: the first read
    # returns the pre-flip value (OLD live), and the publisher flips the pointer to
    # NEW immediately after. This models the flip landing after the listing but
    # before the guard re-reads for the NEW candidate.
    reads = {"n": 0}

    class _FlipAfterFirstReadClient(FakeS3Client):
        async def get_object(
            self, key: str, byte_range: tuple[int, int] | None = None
        ) -> AsyncGenerator[bytes, None]:
            result = await super().get_object(key, byte_range)
            if key == pointer_key:
                reads["n"] += 1
                if reads["n"] == 1:
                    store.objects[pointer_key] = _json.dumps(
                        {"snapshot": new_prefix}
                    ).encode()
            return result

    @asynccontextmanager
    async def _factory() -> AsyncIterator[S3Client]:
        yield _FlipAfterFirstReadClient(store)

    storage = ObjectStorage(_factory)
    await storage.sweep()

    assert reads["n"] >= 2, "the guard must re-read the pointer per candidate prefix"
    # The just-made-live prefix survived the race; the pointer now resolves to it.
    assert store.objects.get(new_prefix + "f") == b"NEW"
    assert _json.loads(store.objects[pointer_key])["snapshot"] == new_prefix
    blob = await drain(storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"NEW"}

    # The now-superseded OLD prefix (kept this pass because it read live before the
    # flip) is reclaimed by a later sweep with no concurrent publisher.
    await ObjectStorage(close_tracking_factory(fake_s3_factory(store))).sweep()
    assert not any(k.startswith(old_prefix) for k in store.objects)


async def test_sweep_reclaims_released_staging_after_abort() -> None:
    """Once a transfer is aborted the staging lease is released; a sweep that finds
    any residual incoming/ objects (here re-seeded) reclaims them — the lease only
    protects in-flight, not released, staging."""

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"LIVE"})

    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream({"f": b"INFLIGHT"}))
    incoming = _server_prefix(community, server) + "incoming/"

    await storage.abort_snapshot(handle)
    # Re-seed a leftover under the (now released) incoming prefix to prove the sweep
    # reclaims it now that the lease is gone.
    store.objects[incoming + "leftover/f"] = b"x"

    await storage.sweep()
    assert not any(k.startswith(incoming) for k in store.objects)


async def test_sweep_reclaims_crash_leftover_staging_with_no_handle() -> None:
    """Crash leftovers have no in-process handle by definition, so a fresh adapter's
    sweep reclaims them — the lease lives only in the process that began the
    transfer."""

    store = FakeS3Store()
    seeded = ObjectStorage(close_tracking_factory(fake_s3_factory(store)))
    community, server = new_scope()
    await _publish(seeded, community, server, {"f": b"LIVE"})

    # Simulate a crash mid-stage: staged objects with no live handle (a fresh
    # adapter has an empty active-staging set).
    incoming = _server_prefix(community, server) + "incoming/orphan-transfer/"
    store.objects[incoming + "f"] = b"PARTIAL"

    recovered = ObjectStorage(close_tracking_factory(fake_s3_factory(store)))
    await recovered.sweep()
    assert not any(
        k.startswith(_server_prefix(community, server) + "incoming/")
        for k in store.objects
    )


async def test_make_dir_writes_marker_and_dir_is_visible() -> None:
    """make_dir writes a zero-byte marker so the empty directory is visible.

    The marker object anchors the directory prefix so ``list_dir`` discovers it,
    but ``_entries_at_level`` filters the marker out so it never appears as a file.
    """

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"server.properties": b"x"})

    await storage.make_dir(community, server, RelPath("plugins"))

    # The marker object exists in the store under the directory prefix.
    assert any(key.endswith("/plugins/" + _DIR_MARKER) for key in store.objects)

    # The directory is now visible in the root listing.
    root_entries = await storage.list_dir(community, server, RelPath(""))
    dir_names = {e.name for e in root_entries if e.is_dir}
    assert "plugins" in dir_names

    # Listing the directory itself returns empty (marker is filtered out).
    entries = await storage.list_dir(community, server, RelPath("plugins"))
    assert entries == []


async def test_make_dir_root_path_is_noop_guard() -> None:
    """make_dir with an empty-parts RelPath (root) is a no-op.

    Defence-in-depth: the use-case layer already rejects the root path, but if
    something bypasses it the adapter must not write the poisoned ``//.dir`` key.
    """
    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"server.properties": b"x"})

    keys_before = set(store.objects)
    await storage.make_dir(community, server, RelPath("."))
    assert set(store.objects) == keys_before  # no new objects written


async def test_subkey_traversal_is_confined_to_server_prefix() -> None:
    # RelPath refuses ``..`` at construction, so no adapter key is ever derived
    # from one (Section 6).
    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"x"})
    with pytest.raises(PathTraversalError):
        RelPath("../escape")


async def test_create_backup_refuses_corrupt_live_snapshot() -> None:
    """The backup-create gate refuses a known-corrupt live snapshot and
    writes no archive object.

    The corrupt-create path is not reachable through the Port (the commit gate
    rejects publishing a corrupt working set), so the corruption is planted by
    PUTting a corrupt ``.mca`` directly under the live snapshot prefix — the object
    analogue of writing into the fs adapter's ``current/``.
    """

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"world/region/r.0.0.mca": b"\0" * 8192})
    pointer_key = _server_prefix(community, server) + _POINTER
    snap_prefix = json.loads(store.objects[pointer_key])["snapshot"]
    # A location entry past EOF: a tear every gate flags, unlike a merely
    # unaligned size.
    store.objects[snap_prefix + "world/region/r.0.0.mca"] = (
        mode_invariant_corrupt_region_bytes()
    )

    backups_prefix = _server_prefix(community, server) + "backups/"
    with pytest.raises(IntegrityCheckError):
        await storage.create_backup_from_current(community, server)
    # Fail-closed: no ``.tar.gz`` backup object was uploaded.
    assert not any(k.startswith(backups_prefix) for k in store.objects)


async def test_open_backup_streams_without_a_head_precheck() -> None:
    """The download stream locates the archive with its GET alone — no redundant
    ``head_object`` round-trip.

    ``get_object`` already turns a missing object into ``NotFoundError`` on the
    stream's first iteration (the ``open_backup`` contract), so a head would
    answer nothing the get does not. A hit still
    streams the exact bytes, and the miss is covered by the Port contract's
    ``test_open_unknown_backup_is_not_found`` on this backend.
    """

    store = FakeS3Store()
    head_keys: list[str] = []

    class _HeadCountingClient(FakeS3Client):
        async def head_object(self, key: str) -> int | None:
            head_keys.append(key)
            return await super().head_object(key)

    @asynccontextmanager
    async def _factory() -> AsyncIterator[S3Client]:
        yield _HeadCountingClient(store)

    storage = ObjectStorage(_factory)
    community, server = new_scope()
    await _publish(
        storage, community, server, {"world/region/r.0.0.mca": healthy_region_bytes()}
    )
    key = await storage.create_backup_from_current(community, server)

    # Ignore the heads publish/create issued; only the download path is under test.
    head_keys.clear()
    archive = await drain(storage.open_backup(community, server, key))

    assert archive, "the archive bytes streamed out"
    assert head_keys == [], "open_backup issued no head_object round-trip"


async def test_missing_region_refusal_keeps_pointer_and_cleans_staging() -> None:
    """Object realization of the missing-region refusal: the pointer
    object is not flipped and the incoming/ staging objects are cleaned. The
    refusal, its report, and the unchanged hydrate are the shared contract
    (``test_port_contract.py``).
    """

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(
        storage,
        community,
        server,
        {
            "world/region/r.0.0.mca": healthy_region_bytes(),
            "world/region/r.0.1.mca": healthy_region_bytes(),
        },
    )
    pointer_key = _server_prefix(community, server) + _POINTER
    before = json.loads(store.objects[pointer_key])["snapshot"]

    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(
        handle, tar_stream({"world/region/r.0.0.mca": healthy_region_bytes()})
    )
    with pytest.raises(MissingRegionsError):
        await storage.commit_snapshot(handle)

    # Pointer unchanged; no leftover incoming/ staging objects.
    assert json.loads(store.objects[pointer_key])["snapshot"] == before
    incoming = _server_prefix(community, server) + "incoming/"
    assert not any(k.startswith(incoming) for k in store.objects)


async def test_prune_uploads_final_targz_and_drops_working_set_objects() -> None:
    # Object realization of the DeleteServer reclaim: the live snapshot is
    # packed into a single final.tar.gz object at the server prefix, and the
    # snapshots/, incoming/, versions/ objects plus the pointer are deleted. The
    # generation marker is advanced, not deleted, and its publisher claim is
    # dropped once the pointer is gone. backups/ is left untouched.
    store, storage = _store_and_storage()
    community, server = new_scope()
    files = {"server.properties": b"motd=hi", "world/level.dat": b"w"}
    await _publish(storage, community, server, files, publisher="worker-a")
    backup_key = await storage.create_backup_from_current(community, server)
    before = await storage.current_generation(community, server)

    await storage.prune_to_final_snapshot(community, server)

    prefix = _server_prefix(community, server)
    final_key = prefix + "final.tar.gz"
    assert final_key in store.objects
    assert read_tar(store.objects[final_key]) == files
    # Working-set objects and the pointer are gone; the backup object survives.
    assert not any(k.startswith(prefix + "snapshots/") for k in store.objects)
    assert not any(k.startswith(prefix + "incoming/") for k in store.objects)
    assert (prefix + _POINTER) not in store.objects
    assert await storage.current_generation(community, server) > before
    assert await storage.current_publisher(community, server) is None
    assert (prefix + f"backups/{backup_key.value}.tar.gz") in store.objects


async def test_prune_without_publish_uploads_no_final_object() -> None:
    store, storage = _store_and_storage()
    community, server = new_scope()
    await storage.prune_to_final_snapshot(community, server)  # no raise
    prefix = _server_prefix(community, server)
    assert (prefix + "final.tar.gz") not in store.objects


async def test_prune_retry_after_crash_keeps_final_and_finishes_gc() -> None:
    # Crash-retry: the prune invalidates the pointer once
    # final.tar.gz is durable, so a crash AFTER the pointer delete but before the
    # prefix GC leaves: final present + pointer gone + a leftover snapshots/ object.
    # The retried DeleteServer must finish the GC WITHOUT re-packing, so it never
    # overwrites the good final.tar.gz with an empty/partial pack.
    store, storage = _store_and_storage()
    community, server = new_scope()
    files = {"server.properties": b"motd=hi", "world/level.dat": b"w"}
    await _publish(storage, community, server, files)

    # First attempt completes the durable part (final written, pointer dropped).
    await storage.prune_to_final_snapshot(community, server)
    prefix = _server_prefix(community, server)
    final_key = prefix + "final.tar.gz"
    good_final = store.objects[final_key]
    assert read_tar(good_final) == files
    assert (prefix + _POINTER) not in store.objects

    # Simulate a crash that left the prefix GC unfinished: a stray snapshots/ object
    # survives. The pointer stays absent (it is invalidated before any GC).
    store.objects[prefix + "snapshots/dead/world/level.dat"] = b"stale"

    # The retry takes the no-pointer branch: GC completes, final is byte-for-byte
    # untouched (no empty re-pack), and no new pointer/snapshot object is left.
    await storage.prune_to_final_snapshot(community, server)
    assert store.objects[final_key] == good_final
    assert read_tar(store.objects[final_key]) == files
    assert not any(k.startswith(prefix + "snapshots/") for k in store.objects)
    assert (prefix + _POINTER) not in store.objects


async def test_prune_pointer_invalidated_before_prefix_gc() -> None:
    # The ordering that makes the retry above safe: while the pointer is present the
    # source is still complete (re-packing it would be correct); the pointer is only
    # dropped AFTER final.tar.gz is durable and BEFORE the snapshots/ prefix is GC'd.
    # This checks the end state of a clean run only; it cannot observe the order.
    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"v1"})
    prefix = _server_prefix(community, server)

    await storage.prune_to_final_snapshot(community, server)

    # After a clean run: final durable, pointer gone, source prefix reclaimed.
    assert (prefix + "final.tar.gz") in store.objects
    assert (prefix + _POINTER) not in store.objects
    assert not any(k.startswith(prefix + "snapshots/") for k in store.objects)


async def test_sweep_aborts_old_orphan_multipart_upload() -> None:
    # Orphan multipart parts: a hard crash mid-put_backup leaves an
    # in-progress multipart upload whose parts never complete and never list as
    # objects, so the prefix sweep cannot see them. The sweep aborts one initiated
    # more than the age threshold ago via ListMultipartUploads + AbortMultipartUpload.
    store, storage = _store_and_storage()
    community, server = new_scope()
    backups = _server_prefix(community, server) + "backups/orphan.tar.gz"
    store.multipart_uploads["upload-old"] = (
        backups,
        dt.datetime.now(dt.UTC) - dt.timedelta(hours=2),
    )

    await storage.sweep()

    assert "upload-old" not in store.multipart_uploads, (
        "an orphan multipart upload older than the threshold must be aborted"
    )


async def test_sweep_aborts_old_orphan_multipart_upload_under_jars_prefix() -> None:
    # put_jar uploads under jars/ via multipart, so a hard crash mid-jar-ingest
    # leaks parts there too. _sweep_multipart enumerates every KeyNamespace, so an
    # orphan under jars/ older than the threshold is aborted — not only the
    # communities/ ones.
    store, storage = _store_and_storage()
    store.multipart_uploads["jar-upload-old"] = (
        "jars/abc123.jar",
        dt.datetime.now(dt.UTC) - dt.timedelta(hours=2),
    )

    await storage.sweep()

    assert "jar-upload-old" not in store.multipart_uploads, (
        "an orphan multipart upload under jars/ older than the threshold must be "
        "aborted"
    )


@pytest.mark.parametrize(
    "key",
    [
        "resource-packs/00000000-0000-0000-0000-000000000001/pack.zip",
        "plugin-cache/" + "a" * 64,
    ],
)
async def test_sweep_aborts_old_orphan_multipart_upload_under_every_namespace(
    key: str,
) -> None:
    # The resource-pack and plugin-cache stores upload via multipart into the same
    # bucket, so an upload whose abort failed leaks parts under
    # their namespaces too. The sweep walks every namespace the API writes to, not
    # only the two ObjectStorage itself keys under.
    store, storage = _store_and_storage()
    store.multipart_uploads["upload-old"] = (
        key,
        dt.datetime.now(dt.UTC) - dt.timedelta(hours=2),
    )

    await storage.sweep()

    assert "upload-old" not in store.multipart_uploads, (
        f"an orphan multipart upload at {key} older than the threshold must be aborted"
    )


async def test_sweep_spares_young_multipart_upload() -> None:
    # Age threshold: an upload initiated within the threshold may be a
    # live put_backup/snapshot member upload in progress, so the sweep must NOT abort
    # it — mirroring the fs spool-sweep age guard.
    store, storage = _store_and_storage()
    community, server = new_scope()
    backups = _server_prefix(community, server) + "backups/inflight.tar.gz"
    store.multipart_uploads["upload-young"] = (
        backups,
        dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1),
    )

    await storage.sweep()

    assert "upload-young" in store.multipart_uploads, (
        "a live multipart upload within the age threshold must survive the sweep"
    )


async def test_sweep_degrades_to_warn_when_list_multipart_unsupported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Graceful degradation: a backend without ListMultipartUploads
    # must not fail the whole sweep. The
    # multipart branch catches the unsupported-operation error, logs a WARN advising
    # the AbortIncompleteMultipartUpload bucket lifecycle rule, and the prefix sweep
    # still completes.
    import logging

    store = FakeS3Store()
    seeded = ObjectStorage(close_tracking_factory(fake_s3_factory(store)))
    community, server = new_scope()
    await _publish(seeded, community, server, {"f": b"LIVE"})

    # Seed a crash-leftover orphan staging object the prefix sweep should still GC,
    # to prove the unsupported multipart path does not abort the rest of the sweep.
    incoming = _server_prefix(community, server) + "incoming/orphan/f"
    store.objects[incoming] = b"PARTIAL"
    store.list_multipart_uploads_unsupported = True

    storage = ObjectStorage(close_tracking_factory(fake_s3_factory(store)))
    with caplog.at_level(logging.WARNING):
        await storage.sweep()

    assert any(
        "AbortIncompleteMultipartUpload" in rec.message for rec in caplog.records
    ), "an unsupported ListMultipartUploads must log a lifecycle-rule WARN"
    # The rest of the sweep still ran: the orphan staging object was reclaimed.
    assert incoming not in store.objects


async def test_fake_abort_multipart_upload_is_idempotent() -> None:
    # Idempotent abort: ``S3Client`` documents abort as a no-op for an
    # already-aborted/completed upload id. The fake honours it (pop(..., None)) so a
    # complete-vs-abort race in a sweep does not crash. Aborting an unknown id is a
    # no-op; aborting twice is too.
    store = FakeS3Store()
    store.multipart_uploads["upload-1"] = (
        "jars/x.jar",
        dt.datetime.now(dt.UTC),
    )
    async with fake_s3_factory(store)() as client:
        await client.abort_multipart_upload("jars/missing.jar", "no-such-id")
        await client.abort_multipart_upload("jars/x.jar", "upload-1")
        await client.abort_multipart_upload("jars/x.jar", "upload-1")
    assert "upload-1" not in store.multipart_uploads


async def test_fake_list_objects_reports_a_store_time_no_clock_can_age() -> None:
    """An object seeded without an mtime lists as stored beyond any clock.

    Seeding ``objects`` directly — every crash-leftover test's idiom — leaves no
    ``mtimes`` entry, and the GCs that read this listing (the JAR pool's and the
    plugin cache's among them) spare an entry inside their safety window. The
    store time is a fixed sentinel past any clock a test would use, so "an
    unstamped object is spared" does not depend on the host clock. It is stable
    across calls, so it is not the moment ``list_objects`` ran.
    """
    store = FakeS3Store()
    store.objects["jars/seeded.jar"] = b"jar-bytes"

    async with fake_s3_factory(store)() as client:
        (first,) = await client.list_objects("jars/")
        (second,) = await client.list_objects("jars/")

    assert first.last_modified == second.last_modified
    assert first.last_modified > dt.datetime(3000, 1, 1, tzinfo=dt.UTC)


async def test_check_reachable_raises_on_unreachable_backend() -> None:
    """Boot-time reachability probe: an unreachable object store
    must surface a RuntimeError naming the endpoint and bucket, so a
    misconfigured deployment fails fast instead of degrading silently."""

    class _UnreachableClient:
        async def ping(self) -> None:
            raise ConnectionError("Connection refused")

    @asynccontextmanager
    async def _unreachable_factory() -> AsyncIterator[S3Client]:
        yield _UnreachableClient()  # type: ignore[misc]

    storage = ObjectStorage(_unreachable_factory)
    with pytest.raises(RuntimeError, match="Object storage unreachable") as exc_info:
        await storage.check_reachable(
            endpoint="http://bad-host:9333", bucket="test-bucket"
        )
    msg = str(exc_info.value)
    assert "http://bad-host:9333" in msg
    assert "test-bucket" in msg
    assert "Connection refused" in msg


async def test_check_reachable_succeeds_for_healthy_backend() -> None:
    """A reachable object store does not raise."""

    store, storage = _store_and_storage()
    await storage.check_reachable(endpoint="http://localhost:8333", bucket="mcsdata")


async def test_hydrate_reader_rereads_when_gc_lands_in_lease_gap() -> None:
    """A concurrent publish flips+GCs in the window between resolving the live
    snapshot prefix and leasing it. The reader must re-verify and
    converge on the NEW snapshot rather than reading from a GC'd prefix."""

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"OLD"})

    call_count = {"n": 0}
    original = ObjectStorage._live_snapshot_prefix

    async def _racing_live_snapshot_prefix(
        self: ObjectStorage, client: S3Client, cid: CommunityId, sid: ServerId
    ) -> str:
        result = await original(self, client, cid, sid)
        call_count["n"] += 1
        if call_count["n"] == 1:
            # Between the first resolve and the lease, a concurrent publish
            # flips the pointer and GCs the old snapshot prefix.
            await _publish(storage, community, server, {"f": b"NEW"})
        return result

    storage._live_snapshot_prefix = _racing_live_snapshot_prefix.__get__(  # type: ignore[method-assign]
        storage, ObjectStorage
    )

    blob = await drain(storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"NEW"}


async def test_hydrate_skips_poisoned_root_dir_marker() -> None:
    """A pre-existing ``//.dir`` key (from a prior root make_dir) is excluded from
    the hydrate tar so already-poisoned snapshots self-heal.

    The poisoned key produces a ``/.dir`` tar member (absolute path) that the
    Worker's hydrate unpack (``safeRel``) rejects, blocking the server start
    permanently. The
    hydrate stream must silently skip it.
    """

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"server.properties": b"x"})

    # Plant the poisoned key directly into the store.
    prefix = _server_prefix(community, server)
    pointer_raw = store.objects[prefix + _POINTER]
    snapshot_prefix = json.loads(pointer_raw)["snapshot"]
    poisoned_key = snapshot_prefix + "/" + _DIR_MARKER  # produces ``//.dir``
    store.objects[poisoned_key] = b""

    # The hydrate must NOT include the poisoned member.
    blob = await drain(storage.open_hydrate_source(community, server))
    members = read_tar(blob)
    assert "/.dir" not in members
    # The legitimate file must still be present.
    assert "server.properties" in members


async def _publish_with_poisoned_root_dir_marker(
    store: FakeS3Store, storage: ObjectStorage
) -> tuple[CommunityId, ServerId]:
    """Publish a snapshot, then plant the poisoned root ``//.dir`` key in it."""

    community, server = new_scope()
    await _publish(
        storage, community, server, {"server.properties": b"x", "world/level": b"y"}
    )
    pointer_raw = store.objects[_server_prefix(community, server) + _POINTER]
    snapshot_prefix = json.loads(pointer_raw)["snapshot"]
    store.objects[snapshot_prefix + "/" + _DIR_MARKER] = b""
    return community, server


async def _assert_restorable(
    storage: ObjectStorage, community: CommunityId, server: ServerId, key: BackupKey
) -> None:
    """The backup passes the health probe and restores the snapshot's real files."""

    report = await storage.check_backup_health(community, server, key)
    assert report.healthy
    await storage.restore_backup(community, server, key)
    members = read_tar(await drain(storage.open_hydrate_source(community, server)))
    assert members == {"server.properties": b"x", "world/level": b"y"}


async def test_backup_of_a_snapshot_with_a_poisoned_root_dir_marker_restores() -> None:
    """Backup creation scrubs the poisoned root ``//.dir`` key as hydrate does.

    Copied verbatim, the key would become the absolute member ``/.dir``, which the
    member rule refuses, so the backup could never be restored.
    """

    store, storage = _store_and_storage()
    community, server = await _publish_with_poisoned_root_dir_marker(store, storage)

    key = await storage.create_backup_from_current(community, server)

    await _assert_restorable(storage, community, server, key)


async def test_final_archive_of_a_poisoned_snapshot_restores() -> None:
    """The prune's ``final.tar.gz`` scrubs the poisoned root key too: it is the
    recommended recovery source, so it must pass the member rule once uploaded."""

    store, storage = _store_and_storage()
    community, server = await _publish_with_poisoned_root_dir_marker(store, storage)

    await storage.prune_to_final_snapshot(community, server)
    final = store.objects[_server_prefix(community, server) + "final.tar.gz"]
    target_community, target_server = new_scope()
    await _publish(storage, target_community, target_server, {"f": b"z"})
    key = await storage.put_backup(target_community, target_server, stream_of(final))

    await _assert_restorable(storage, target_community, target_server, key)


async def test_listing_hides_a_poisoned_root_dir_marker() -> None:
    """The poisoned root ``//.dir`` key lists as no entry, not a nameless dir.

    The nameless directory is what the directory-download walk descended into:
    its child path is the root again, so the walk never ended.
    """

    store, storage = _store_and_storage()
    community, server = await _publish_with_poisoned_root_dir_marker(store, storage)
    expected = ["server.properties", "world"]

    entries = await storage.list_dir(community, server, RelPath("."))
    async with storage.open_working_set_view(community, server) as view:
        view_entries = await view.list_dir(RelPath("."))

    assert [e.name for e in entries] == expected
    assert [e.name for e in view_entries] == expected


def _plant_in_live_snapshot(
    store: FakeS3Store, community: CommunityId, server: ServerId, suffix: str
) -> str:
    """Store ``suffix`` under the live snapshot prefix directly; return the key."""

    pointer_raw = store.objects[_server_prefix(community, server) + _POINTER]
    key: str = json.loads(pointer_raw)["snapshot"] + suffix
    store.objects[key] = b"legacy"
    return key


async def test_a_search_view_opens_one_client_and_lists_once() -> None:
    # A client for each call made a content search of a few thousand files take over a
    # minute.
    store = FakeS3Store()
    opened, listed = 0, 0

    class _Client(FakeS3Client):
        async def list_objects(self, prefix: str) -> list[S3Object]:
            nonlocal listed
            listed += 1
            return await super().list_objects(prefix)

    @asynccontextmanager
    async def factory() -> AsyncIterator[S3Client]:
        nonlocal opened
        opened += 1
        yield _Client(store)

    storage = ObjectStorage(client_factory=factory)
    community, server = new_scope()
    names = [f"config/d{i}/f.json" for i in range(20)]
    await _publish(storage, community, server, dict.fromkeys(names, b"x"))
    opened = listed = 0

    async with storage.open_search_view(community, server) as view:
        for entry in await view.list_dir(RelPath("config")):
            path = f"config/{entry.name}"
            (file,) = await view.list_dir(RelPath(path))
            assert await view.read_file(RelPath(f"{path}/{file.name}")) == b"x"

    assert (opened, listed) == (1, 1)
    assert storage._leases == {}


async def test_a_search_view_lets_others_run(monkeypatch: pytest.MonkeyPatch) -> None:
    # A folder tree of 100,000 files held the event loop for over a second.
    _, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"world/level": b"y"})
    threads: list[threading.Thread] = []
    build = object_store_mod._entries_by_dir

    def recording(*args: Any) -> Any:
        threads.append(threading.current_thread())
        return build(*args)

    monkeypatch.setattr(object_store_mod, "_entries_by_dir", recording)

    async with storage.open_search_view(community, server) as view:
        other = asyncio.create_task(asyncio.sleep(0))
        await view.list_dir(RelPath("world"))
        await view.list_dir(RelPath("world"))
        assert other.done()

    assert len(threads) == 1
    assert threads[0] is not threading.main_thread()


async def test_listing_skips_a_legacy_empty_segment_key_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A legacy stored key with an internal empty segment (``world//extra.dat``)
    is not listed as a nameless directory: the listing skips it, so a walk ends,
    and a WARNING names the whole key."""

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(
        storage, community, server, {"server.properties": b"x", "world/level": b"y"}
    )
    key = _plant_in_live_snapshot(store, community, server, "world//extra.dat")

    with caplog.at_level(logging.WARNING):
        entries = await storage.list_dir(community, server, RelPath("world"))
        async with storage.open_working_set_view(community, server) as view:
            view_entries = await view.list_dir(RelPath("world"))

    assert [e.name for e in entries] == ["level"]
    assert [e.name for e in view_entries] == ["level"]
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warned) == 2
    assert all(key in r.getMessage() for r in warned)


async def test_backup_leaves_out_a_legacy_empty_segment_key_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The backup writer leaves the same legacy key out, with a WARNING naming it,
    rather than write a member the member rule refuses."""

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(
        storage, community, server, {"server.properties": b"x", "world/level": b"y"}
    )
    key = _plant_in_live_snapshot(store, community, server, "world//extra.dat")

    with caplog.at_level(logging.WARNING):
        backup = await storage.create_backup_from_current(community, server)

    assert any(
        r.levelno == logging.WARNING and key in r.getMessage() for r in caplog.records
    )
    report = await storage.check_backup_health(community, server, backup)
    assert report.healthy
    await storage.restore_backup(community, server, backup)
    members = read_tar(await drain(storage.open_hydrate_source(community, server)))
    assert members == {"server.properties": b"x", "world/level": b"y"}


async def test_file_stream_rereads_when_gc_lands_in_lease_gap() -> None:
    """Same as hydrate but for open_file_stream: a concurrent
    publish in the resolve-lease gap must not yield a stale/deleted file."""

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"OLD"})

    call_count = {"n": 0}
    original = ObjectStorage._live_snapshot_prefix

    async def _racing_live_snapshot_prefix(
        self: ObjectStorage, client: S3Client, cid: CommunityId, sid: ServerId
    ) -> str:
        result = await original(self, client, cid, sid)
        call_count["n"] += 1
        if call_count["n"] == 1:
            await _publish(storage, community, server, {"f": b"NEW"})
        return result

    storage._live_snapshot_prefix = _racing_live_snapshot_prefix.__get__(  # type: ignore[method-assign]
        storage, ObjectStorage
    )

    blob = await drain(storage.open_file_stream(community, server, RelPath("f")))
    assert blob == b"NEW"


class _MidStreamError(Exception):
    """Raised mid-iteration to simulate a client disconnect / S3 error."""


async def _failing_stream(
    payload: bytes, *, fail_after: int
) -> AsyncGenerator[bytes, None]:
    """Yield ``fail_after`` bytes of ``payload``, then raise."""
    yielded = 0
    for i in range(0, len(payload), 7):
        chunk = payload[i : i + 7]
        if yielded + len(chunk) >= fail_after:
            raise _MidStreamError("simulated mid-write failure")
        yield chunk
        yielded += len(chunk)


@pytest.mark.anyio
async def test_spool_stream_unlinks_on_stream_error() -> None:
    """_spool_stream must not leak the temp file when the source stream raises."""

    import glob
    import tempfile

    # Snapshot temp files before the spool attempt.
    tmp_dir = tempfile.gettempdir()
    before = set(glob.glob(f"{tmp_dir}/.leak-test.*"))

    with pytest.raises(_MidStreamError):
        await _spool_stream(
            _failing_stream(b"x" * 100, fail_after=30),
            ".leak-test.",
            ".tmp",
        )

    # No new files with the spool prefix should remain.
    after = set(glob.glob(f"{tmp_dir}/.leak-test.*"))
    leaked = after - before
    assert not leaked, f"spool file leaked: {leaked}"


@pytest.mark.anyio
async def test_spool_object_unlinks_on_stream_error() -> None:
    """_spool_object must not leak the temp file when the S3 body stream raises."""

    import glob
    import tempfile

    store = FakeS3Store()
    # Seed an object whose body stream will fail mid-read.
    store.objects["test/key"] = b"x" * 100

    # Patch the fake client's get_object to yield a failing stream.
    factory = fake_s3_factory(store)

    class _FailingClient:
        def __init__(self, inner: S3Client) -> None:
            self._inner = inner

        async def get_object(
            self, key: str, byte_range: tuple[int, int] | None = None
        ) -> AsyncGenerator[bytes, None]:
            return _failing_stream(store.objects[key], fail_after=30)

        def __getattr__(self, name: str):  # type: ignore[no-untyped-def]
            return getattr(self._inner, name)

    tmp_dir = tempfile.gettempdir()
    before = set(glob.glob(f"{tmp_dir}/.leak-obj.*"))

    async with factory() as real_client:
        failing_client = _FailingClient(real_client)
        with pytest.raises(_MidStreamError):
            await _spool_object(failing_client, "test/key", ".leak-obj.", ".tmp")

    after = set(glob.glob(f"{tmp_dir}/.leak-obj.*"))
    leaked = after - before
    assert not leaked, f"spool file leaked: {leaked}"


async def test_read_file_survives_concurrent_pointer_flip() -> None:
    """read_file must not yield stale/deleted content when a concurrent publish
    flips the pointer between resolve and get_object."""

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"OLD"})

    call_count = {"n": 0}
    original = ObjectStorage._live_snapshot_prefix

    async def _racing(
        self: ObjectStorage, client: S3Client, cid: CommunityId, sid: ServerId
    ) -> str:
        result = await original(self, client, cid, sid)
        call_count["n"] += 1
        if call_count["n"] == 1:
            # Concurrent publish: flips pointer and GCs old prefix.
            old_prefix = result
            await _publish(storage, community, server, {"f": b"NEW"})
            # Remove all keys from the old prefix to simulate GC.
            for k in list(store.objects):
                if k.startswith(old_prefix):
                    del store.objects[k]
                    store.mtimes.pop(k, None)
        return result

    storage._live_snapshot_prefix = _racing.__get__(storage, ObjectStorage)  # type: ignore[method-assign]

    content = await storage.read_file(community, server, RelPath("f"))
    assert content == b"NEW"


async def test_list_dir_survives_concurrent_pointer_flip() -> None:
    """list_dir must not raise NotFoundError when a concurrent publish flips
    the pointer between resolve and list_objects."""

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"sub/a": b"A", "sub/b": b"B"})

    call_count = {"n": 0}
    original_read_pointer = ObjectStorage._read_pointer

    async def _racing_read_pointer(
        self: ObjectStorage, client: S3Client, server_prefix: str
    ) -> str | None:
        result = await original_read_pointer(self, client, server_prefix)
        expected_prefix = _server_prefix(community, server)
        if server_prefix == expected_prefix and result is not None:
            call_count["n"] += 1
            if call_count["n"] == 1:
                old_prefix = result
                await _publish(
                    storage, community, server, {"sub/a": b"A2", "sub/b": b"B2"}
                )
                for k in list(store.objects):
                    if k.startswith(old_prefix):
                        del store.objects[k]
                        store.mtimes.pop(k, None)
        return result

    storage._read_pointer = _racing_read_pointer.__get__(storage, ObjectStorage)  # type: ignore[method-assign]

    entries = await storage.list_dir(community, server, RelPath("sub"))
    names = sorted(e.name for e in entries)
    assert names == ["a", "b"]


async def test_retain_file_version_survives_concurrent_pointer_flip() -> None:
    """The per-server lock in retain_file_version serializes against a
    concurrent publish whose post-flip GC would otherwise delete the resolved
    prefix between head_object and copy_object.

    Coordination: retain signals it has entered the critical section (past
    head_object), then waits for the concurrent publish to attempt completion.
    With the lock the publish is blocked and the wait times out — the prefix
    is still intact. Without the lock, the publish completes and GCs
    the old prefix, so copy_object would raise NotFoundError."""

    import asyncio

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"CONTENT"})

    retain_entered = asyncio.Event()
    publish_done = asyncio.Event()

    original_matches = ObjectStorage._matches_newest_version

    async def _wait_for_publish(
        self: ObjectStorage, client: S3Client, versions: str, source_key: str
    ) -> str | None:
        # Signal that retain is past head_object() and about to hash/copy.
        retain_entered.set()
        # Wait for the concurrent publish to complete. With the lock: publish
        # is blocked by the same lock, so this times out and the prefix is
        # intact. Without the lock: publish completes and GCs the
        # old prefix, so the copy in _capture_version would crash.
        try:
            await asyncio.wait_for(publish_done.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            pass
        return await original_matches(self, client, versions, source_key)

    storage._matches_newest_version = _wait_for_publish.__get__(  # type: ignore[method-assign]
        storage, ObjectStorage
    )

    async def _concurrent_publish() -> None:
        await retain_entered.wait()
        await _publish(storage, community, server, {"f": b"CONTENT2"})
        publish_done.set()

    # Both run concurrently. The lock serializes them: retain finishes first
    # (publish is blocked on the same lock), then publish proceeds.
    await asyncio.gather(
        storage.retain_file_version(community, server, RelPath("f")),
        _concurrent_publish(),
    )


async def test_backup_pack_survives_concurrent_publish_gc() -> None:
    """A concurrent publish during the backup pack must not destroy the source.

    Without a reader lease, the concurrent publish flips the pointer and GCs the
    old snapshot prefix (the backup source), yielding either NotFoundError or a
    silently incomplete archive recorded HEALTHY.

    With the lease, the publish's ``_gc_after_flip`` sees the prefix is leased
    and skips GC, so the backup reads the complete OLD content.
    """

    from unittest.mock import patch

    from mc_server_dashboard_api.storage.adapters import object_store as _os_mod

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"OLD"})

    # Record the OLD prefix for later assertions.
    server_prefix = _server_prefix(community, server)
    old_prefix = json.loads(store.objects[server_prefix + _POINTER])["snapshot"]

    # Monkeypatch the module-level _write_backup_targz to inject a concurrent
    # publish mid-pack (after the lease is acquired). The publish's GC respects
    # the lease and must NOT delete the old prefix.
    original_write = _os_mod._write_backup_targz

    async def _racing_write(
        client: S3Client,
        prefix: str,
        objs: list[S3Object],
        spool: "Path",
        max_bytes: int | None = None,
        max_entries: int | None = None,
    ) -> None:
        # A concurrent publish flips the pointer. Its GC checks _is_leased.
        await _publish(storage, community, server, {"f": b"NEW"})
        await original_write(client, prefix, objs, spool, max_bytes, max_entries)

    with patch.object(_os_mod, "_write_backup_targz", _racing_write):
        key = await storage.create_backup_from_current(community, server)

    # The OLD prefix must still exist (lease prevented GC).
    old_keys = [k for k in store.objects if k.startswith(old_prefix)]
    assert old_keys, "lease must prevent GC of old prefix"

    # The backup must contain the complete OLD content.
    backup_key = (
        f"communities/{community.value}/servers/{server.value}/"
        f"backups/{key.value}.tar.gz"
    )
    assert backup_key in store.objects
    blob = store.objects[backup_key]
    assert read_tar(blob) == {"f": b"OLD"}


async def test_a_post_flip_cleanup_outage_does_not_fail_the_publish() -> None:
    """The flip is the publish; reclaiming the leftovers is the sweep's."""

    store = FakeS3Store()
    faults = Faults()
    storage = ObjectStorage(faulty_s3_factory(store, faults))
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"OLD"})
    before = await storage.current_generation(community, server)

    faults.when = lambda op, key: op == "delete_object"
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream({"f": b"NEW"}))
    generation = await storage.commit_snapshot(handle)
    faults.clear()

    assert generation == before + 1
    assert read_tar(await drain(storage.open_hydrate_source(community, server))) == {
        "f": b"NEW"
    }
    await storage.sweep()
    prefix = _server_prefix(community, server)
    assert not [k for k in store.objects if k.startswith(prefix + "incoming/")]
    live = json.loads(store.objects[prefix + _POINTER])["snapshot"]
    assert all(
        k.startswith(live) for k in store.objects if k.startswith(prefix + "snapshots/")
    )


async def test_restore_opens_gzip_spool_exactly_once() -> None:
    """restore_backup must decompress the gzip spool in a single
    sequential pass, not re-open the archive per member (O(n^2)).

    Patch ``tarfile.TarFile``, which the walk opens the tar with,
    to count invocations on the spool path during restore. A
    single-pass walk opens the spool exactly once; a per-member one would open
    it 1 + N times (once for the member-list scan, once per member).
    """

    from unittest.mock import patch

    store, storage = _store_and_storage()
    community, server = new_scope()
    files = {"a": b"A", "b": b"B", "c": b"C"}
    await _publish(storage, community, server, files)
    key = await storage.create_backup_from_current(community, server)

    open_count = {"n": 0}
    original_tarfile = tarfile.TarFile

    def _counting_open(*args: Any, **kwargs: Any) -> tarfile.TarFile:
        open_count["n"] += 1
        return original_tarfile(*args, **kwargs)

    with patch("tarfile.TarFile", side_effect=_counting_open):
        await storage.restore_backup(community, server, key)

    assert open_count["n"] == 1, (
        f"expected exactly 1 TarFile opened (single pass), got {open_count['n']}"
    )

    # The restored content must still be correct.
    blob = await drain(storage.open_hydrate_source(community, server))
    assert read_tar(blob) == files


async def test_restore_single_pass_rejects_traversal_escape() -> None:
    """The single-pass restore path must still reject hostile ``../`` members
    as an unrestorable archive (ArchiveUnreadableError), leaving no
    leftover staging objects."""

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"seed"})

    # Build a hostile tar.gz backup with an escaping member.
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        content = b"pwned"
        info = tarfile.TarInfo(name="../escape.txt")
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    hostile_targz = buf.getvalue()

    backup_key = await storage.put_backup(community, server, stream_of(hostile_targz))

    with pytest.raises(ArchiveUnreadableError):
        await storage.restore_backup(community, server, backup_key)

    # No leftover staging objects.
    incoming = _server_prefix(community, server) + "incoming/"
    assert not any(k.startswith(incoming) for k in store.objects)


async def test_restore_single_pass_counts_cumulative_bytes() -> None:
    """The single-pass restore path must still enforce the decompressed-bytes
    budget across members, raising ArchiveTooLargeError."""

    store = FakeS3Store()
    storage = ObjectStorage(
        close_tracking_factory(fake_s3_factory(store)),
        max_restore_bytes=1024,
    )
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"seed"})

    bomb = bomb_targz()
    backup_key = await storage.put_backup(community, server, stream_of(bomb))

    with pytest.raises(ArchiveTooLargeError):
        await storage.restore_backup(community, server, backup_key)


async def test_a_store_fault_while_packing_a_backup_stays_the_store_fault() -> None:
    """A store fault while the backup writer packs is reported as
    that fault, which is retried, not as ``ArchiveTooLargeError``, which is not:
    after a failure the end-of-archive marker is left out of the spool, so it
    cannot take a tar already near the cap past it."""

    faults = Faults()
    storage = ObjectStorage(
        faulty_s3_factory(FakeS3Store(), faults), max_restore_bytes=16 * 1024
    )
    community, server = new_scope()
    # 15.5 KiB of tar before the second member: the marker and the record's
    # padding would take it past 16 KiB.
    await _publish(storage, community, server, {"a": bytes(15 * 1024), "b": b"b"})

    faults.when = lambda op, key: op == "get_object" and key.endswith("/b")
    with pytest.raises(ObjectStoreUnavailableError):
        await storage.create_backup_from_current(community, server)


async def test_commit_refuses_when_generation_marker_removed() -> None:
    """With the generation marker gone, _read_generation returns 0. A late commit
    whose expected_base was the earlier generation (>0) must fail with
    StaleGenerationError, not silently resurrect the snapshot tree: the re-check
    refuses ``current != expected_base``, not only a higher current."""

    store, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"v1"})
    base = await storage.current_generation(community, server)
    assert base >= 1

    # Stage a new snapshot at the pre-removal base...
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream({"f": b"late-upload"}))

    # ...then remove the generation marker.
    generation_key = _server_prefix(community, server) + _GENERATION
    assert generation_key in store.objects
    del store.objects[generation_key]

    with pytest.raises(StaleGenerationError):
        await storage.commit_snapshot(handle, expected_base=base)


async def test_commit_pruned_store_error_identifies_concurrent_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A post-prune commit refusal must be identifiable as a concurrent
    delete, not a generic "generation advanced". A concurrent prune advances the
    generation and deletes the pointer — the unambiguous prune signature. The
    commit raises PrunedStoreError, a StaleGenerationError subclass, so the edge can
    map it to a distinct code while any existing ``except StaleGenerationError``
    still catches it."""

    _, storage = _store_and_storage()
    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"v1"})
    base = await storage.current_generation(community, server)
    assert base >= 1

    # Stage a new snapshot at the pre-prune base...
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream({"f": b"late-upload"}))

    # ...and land a real prune between the commit's pre-lock copy and its locked
    # re-check, as a concurrent delete can.
    real_copy = storage._copy_into_snapshot

    async def _copy_then_prune(*args: Any, **kwargs: Any) -> None:
        await real_copy(*args, **kwargs)
        await storage.prune_to_final_snapshot(community, server)

    monkeypatch.setattr(storage, "_copy_into_snapshot", _copy_then_prune)

    with pytest.raises(PrunedStoreError):
        await storage.commit_snapshot(handle, expected_base=base)


async def _commit_racing_prune(
    monkeypatch: pytest.MonkeyPatch,
    store: FakeS3Store,
    storage: ObjectStorage,
    *,
    fail_cleanup: bool = False,
) -> tuple[CommunityId, ServerId, list[str]]:
    """Drive an interleaving of a commit's copy with a delete's prune.

    The prune deletes ``snapshots/`` while the commit's first staged object is still
    being copied; that copy then lands, the prune deletes ``incoming/``, and the
    commit's next copy finds its source gone. Returns the scope and the keys the
    commit wrote under ``snapshots/``. ``fail_cleanup`` makes deleting those keys
    fail, as a broken store would.
    """

    community, server = new_scope()
    await _publish(storage, community, server, {"f": b"v1"})
    base = await storage.current_generation(community, server)
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream({"a": b"A", "b": b"B"}))

    incoming = _server_prefix(community, server) + "incoming/"
    prune_reached_incoming = asyncio.Event()
    copy_landed = asyncio.Event()
    incoming_deleted = asyncio.Event()
    copied: list[str] = []

    real_delete_prefix = object_store_mod._delete_prefix

    async def _delete_prefix(client: S3Client, prefix: str) -> None:
        if prefix == incoming:
            prune_reached_incoming.set()
            await copy_landed.wait()
            await real_delete_prefix(client, prefix)
            incoming_deleted.set()
            return
        await real_delete_prefix(client, prefix)

    real_copy = FakeS3Client.copy_object

    async def _copy_object(self: FakeS3Client, src_key: str, dst_key: str) -> None:
        if not copied:
            await prune_reached_incoming.wait()
            await real_copy(self, src_key, dst_key)
            copied.append(dst_key)
            copy_landed.set()
            await incoming_deleted.wait()
            return
        await real_copy(self, src_key, dst_key)
        copied.append(dst_key)

    real_delete_object = FakeS3Client.delete_object

    async def _delete_object(self: FakeS3Client, key: str) -> None:
        if fail_cleanup and key in copied:
            raise ObjectStoreUnavailableError(f"object store delete failed: {key}")
        await real_delete_object(self, key)

    monkeypatch.setattr(object_store_mod, "_delete_prefix", _delete_prefix)
    monkeypatch.setattr(FakeS3Client, "copy_object", _copy_object)
    monkeypatch.setattr(FakeS3Client, "delete_object", _delete_object)

    commit = asyncio.create_task(storage.commit_snapshot(handle, expected_base=base))
    await storage.prune_to_final_snapshot(community, server)
    with pytest.raises(PrunedStoreError):
        await commit
    assert storage._active_staging == set()
    monkeypatch.undo()
    return community, server, copied


def _snapshot_keys(
    store: FakeS3Store, community: CommunityId, server: ServerId
) -> list[str]:
    snapshots = _server_prefix(community, server) + "snapshots/"
    return [k for k in store.objects if k.startswith(snapshots)]


async def test_copy_failing_after_prune_removes_the_objects_it_copied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The object the in-flight copy wrote after the prune deleted
    # snapshots/ is removed with the failed copy, not stranded for a pruned server.
    # The commit still answers the prune (409 deleted_during_upload) and releases
    # its staging lease.
    store, storage = _store_and_storage()

    community, server, copied = await _commit_racing_prune(monkeypatch, store, storage)

    assert len(copied) == 1
    assert _snapshot_keys(store, community, server) == []


async def test_copy_cleanup_failure_keeps_the_original_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A cleanup that fails is logged and left to the sweep; it never
    # replaces the error the copy raised (asserted by the helper).
    store, storage = _store_and_storage()

    with caplog.at_level(logging.WARNING, logger=object_store_mod.__name__):
        community, server, copied = await _commit_racing_prune(
            monkeypatch, store, storage, fail_cleanup=True
        )

    assert _snapshot_keys(store, community, server) == copied
    [record] = [r for r in caplog.records if r.name == object_store_mod.__name__]
    assert record.exc_info
    assert isinstance(record.exc_info[1], ObjectStoreUnavailableError)


async def test_sweep_reclaims_a_copy_leftover_of_a_pruned_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Backstop: a copy whose cleanup failed leaves its objects under
    # snapshots/ of a server the prune left with no pointer. Nothing names that
    # prefix, so the sweep reclaims it.
    store, storage = _store_and_storage()
    community, server, copied = await _commit_racing_prune(
        monkeypatch, store, storage, fail_cleanup=True
    )
    assert _snapshot_keys(store, community, server) == copied
    assert _server_prefix(community, server) + _POINTER not in store.objects

    await storage.sweep()

    assert _snapshot_keys(store, community, server) == []
    assert _server_prefix(community, server) + "final.tar.gz" in store.objects


async def _faulty_store_with_a_corrupt_backup() -> tuple[
    ObjectStorage, Faults, CommunityId, ServerId, Any, bytes
]:
    """A healthy world worker-a published at generation 1, and a corrupt backup."""

    faults = Faults()
    storage = ObjectStorage(faulty_s3_factory(FakeS3Store(), faults))
    community, server = new_scope()
    await _publish(
        storage,
        community,
        server,
        {"world/region/r.0.0.mca": healthy_region_bytes()},
        publisher="worker-a",
    )
    corrupt = mode_invariant_corrupt_region_bytes()
    key = await storage.put_backup(
        community,
        server,
        stream_of(region_targz({"world/region/r.0.0.mca": corrupt})),
    )
    return storage, faults, community, server, key, corrupt


async def _hydrate(
    storage: ObjectStorage, community: CommunityId, server: ServerId
) -> tuple[dict[str, bytes], int | None]:
    source = storage.open_hydrate_source(community, server)
    files = read_tar(await drain(source))
    return files, source.generation


async def _commit(
    storage: ObjectStorage,
    community: CommunityId,
    server: ServerId,
    level: bytes,
    *,
    expected_base: int,
) -> int:
    """worker-a publishes a healthy world tagged by ``level.dat``."""

    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(
        handle,
        tar_stream(
            {"world/region/r.0.0.mca": healthy_region_bytes(), "level.dat": level}
        ),
    )
    return await storage.commit_snapshot(
        handle, publisher="worker-a", expected_base=expected_base
    )


async def test_a_restore_whose_generation_write_fails_publishes_nothing() -> None:
    # The restore writes the generation before it flips the pointer. A store
    # outage on that write leaves the pointer where it was, so the corrupt
    # backup is not live and the generation still names the prior world.
    (
        storage,
        faults,
        community,
        server,
        key,
        _,
    ) = await _faulty_store_with_a_corrupt_backup()
    marker = _server_prefix(community, server) + _GENERATION
    faults.when = lambda op, k: op == "put_object" and k == marker

    with pytest.raises(ObjectStoreUnavailableError):
        await storage.restore_backup(community, server, key, force=True)
    faults.clear()

    assert await _hydrate(storage, community, server) == (
        {"world/region/r.0.0.mca": healthy_region_bytes()},
        1,
    )
    assert await storage.current_publisher(community, server) == "worker-a"


async def test_a_restore_pointer_write_that_fails_leaves_the_prior_world_ahead() -> (
    None
):
    # The generation already advanced when the flip fails. The prior world is
    # still live under the new generation: every holder of generation 1 hydrates
    # it rather than skipping, and worker-a's in-flight publish from generation 1
    # is refused.
    (
        storage,
        faults,
        community,
        server,
        key,
        _,
    ) = await _faulty_store_with_a_corrupt_backup()
    pointer = _server_prefix(community, server) + _POINTER
    faults.when = lambda op, k: op == "put_object" and k == pointer

    with pytest.raises(ObjectStoreUnavailableError):
        await storage.restore_backup(community, server, key, force=True)
    faults.clear()

    assert await _hydrate(storage, community, server) == (
        {"world/region/r.0.0.mca": healthy_region_bytes()},
        2,
    )
    assert await storage.current_publisher(community, server) == RESTORE_PUBLISHER
    with pytest.raises(StaleGenerationError):
        await _commit(storage, community, server, b"stale", expected_base=1)


async def test_a_restore_pointer_write_whose_response_is_lost_reports_the_publish() -> (
    None
):
    # The store applied the pointer write and the response was lost: the corrupt
    # backup is live. The restore reports it published, with the report a
    # successful restore returns, and the generation already names the restored
    # world. A hydrate serves it at that generation, worker-a's in-flight publish
    # from the pre-restore world is refused, and a publish based on the restored
    # world advances past it.
    (
        storage,
        faults,
        community,
        server,
        key,
        corrupt,
    ) = await _faulty_store_with_a_corrupt_backup()
    pointer = _server_prefix(community, server) + _POINTER
    faults.lose_response = lambda op, k: op == "put_object" and k == pointer

    with pytest.raises(RestorePartiallyPublishedError) as caught:
        await storage.restore_backup(community, server, key, force=True)
    faults.clear()

    assert isinstance(caught.value.cause, ObjectStoreUnavailableError)
    assert len(caught.value.report.corrupt) == 1
    assert await _hydrate(storage, community, server) == (
        {"world/region/r.0.0.mca": corrupt},
        2,
    )
    assert await storage.current_publisher(community, server) == RESTORE_PUBLISHER
    with pytest.raises(StaleGenerationError):
        await _commit(storage, community, server, b"stale", expected_base=1)
    assert await _commit(storage, community, server, b"next", expected_base=2) == 3
    files, generation = await _hydrate(storage, community, server)
    assert (files["level.dat"], generation) == (b"next", 3)


async def test_a_failed_cleanup_after_a_lost_pointer_response_keeps_the_publish() -> (
    None
):
    # The pointer write landed and its response was lost, then removing the
    # staged objects fails too. The cleanup is best-effort: it never replaces the
    # confirmed publication, and the staging is left for the sweep.
    (
        storage,
        faults,
        community,
        server,
        key,
        corrupt,
    ) = await _faulty_store_with_a_corrupt_backup()
    pointer = _server_prefix(community, server) + _POINTER
    faults.lose_response = lambda op, k: op == "put_object" and k == pointer
    faults.when = lambda op, k: op == "delete_object" and "/incoming/" in k

    with pytest.raises(RestorePartiallyPublishedError) as caught:
        await storage.restore_backup(community, server, key, force=True)
    faults.clear()

    assert len(caught.value.report.corrupt) == 1
    assert await _hydrate(storage, community, server) == (
        {"world/region/r.0.0.mca": corrupt},
        2,
    )


async def test_an_unconfirmable_pointer_write_reports_an_unknown_publication() -> None:
    # The pointer write landed and its response was lost, and every read that
    # could confirm it fails as well. Whether the backup is live is unknown, so
    # the restore says so with the report instead of claiming it published
    # nothing.
    (
        storage,
        faults,
        community,
        server,
        key,
        corrupt,
    ) = await _faulty_store_with_a_corrupt_backup()
    pointer = _server_prefix(community, server) + _POINTER
    written: list[bool] = []

    def _lose_the_pointer_response(op: str, k: str) -> bool:
        if op == "put_object" and k == pointer:
            written.append(True)
            return True
        return False

    faults.lose_response = _lose_the_pointer_response
    faults.when = lambda op, k: bool(written) and k == pointer

    with pytest.raises(RestorePublicationUnknownError) as caught:
        await storage.restore_backup(community, server, key, force=True)
    faults.clear()

    assert isinstance(caught.value.cause, ObjectStoreUnavailableError)
    assert len(caught.value.report.corrupt) == 1
    assert await _hydrate(storage, community, server) == (
        {"world/region/r.0.0.mca": corrupt},
        2,
    )


@pytest.mark.parametrize("walk", ["snapshot-ingest", "backup-health"])
async def test_a_member_walk_allocates_what_a_small_member_holds(walk: str) -> None:
    # A member's data is read a part at a time, at most what is left of it:
    # ``tarfile``'s member reader allocates the size it is asked for before it
    # reads, so asking for a whole part would cost each 1-byte member 8 MiB.
    _store, storage = _store_and_storage()
    community, server = new_scope()
    files = {f"world/f{i}.txt": b"x" for i in range(8)}
    handle = await storage.begin_snapshot(community, server)
    key = await storage.put_backup(
        community, server, stream_of(gzip.compress(tar_bytes(files)))
    )

    tracemalloc.start()
    try:
        if walk == "snapshot-ingest":
            await storage.write_snapshot(handle, tar_stream(files))
        else:
            await storage.check_backup_health(community, server, key)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    # The health walk's gzip reader reads its source 1 MiB at a time.
    assert peak < object_store_mod._PART // 2


async def test_the_backup_writer_holds_a_chunk_of_a_member_not_the_member(
    tmp_path: Path,
) -> None:
    # The writer streams each object's body into its member, so a backup's peak
    # does not grow with the largest file.
    mib = 1024 * 1024
    count = 64
    obj = S3Object(
        key="snap/world/big.dat",
        size=count * mib,
        last_modified=dt.datetime.now(dt.UTC),
    )

    def _chunks() -> Iterator[bytes]:
        # A different byte per chunk, so the round trip checks their order; runs
        # of one byte keep the gzip pass fast.
        for i in range(count):
            yield bytes([i]) * mib

    class _ChunkedClient:
        async def get_object(self, _key: str) -> AsyncIterator[bytes]:
            async def _body() -> AsyncIterator[bytes]:
                for chunk in _chunks():
                    yield chunk

            return _body()

    spool = tmp_path / "backup.tar.gz"
    tracemalloc.start()
    try:
        await object_store_mod._write_backup_targz(
            _ChunkedClient(),  # type: ignore[arg-type]
            "snap/",
            [obj],
            spool,
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    # A few 1 MiB chunks and gzip's buffers, a quarter of the 64 MiB member at
    # most: holding the member whole costs all of it.
    assert peak < obj.size // 4
    expected = hashlib.sha256()
    for chunk in _chunks():
        expected.update(chunk)
    with tarfile.open(spool, "r:gz") as tar:
        member = tar.getmember("world/big.dat")
        assert member.size == obj.size
        data = tar.extractfile(member)
        assert data is not None
        written = hashlib.sha256()
        while part := data.read(mib):
            written.update(part)
    assert written.hexdigest() == expected.hexdigest()


async def test_a_new_file_cut_off_before_its_put_leaves_no_folder() -> None:
    # The store stops answering once the empty folder is put at the new file's path,
    # so the folder stays (``_forget_removed_folder``).
    backing, faults = FakeS3Store(), Faults()
    storage = ObjectStorage(faulty_s3_factory(backing, faults))
    community, server = new_scope()
    await storage.write_file(community, server, RelPath("dir/keep"), b"k")

    async def cut_off_write() -> None:
        put = False

        def after_the_folder(op: str, key: str) -> bool:
            nonlocal put
            cut_off = put
            put = put or (op == "put_object" and key.endswith("/"))
            return cut_off

        faults.when = after_the_folder
        with pytest.raises(ObjectStoreUnavailableError):
            await storage.write_file(community, server, RelPath("dir/new"), b"n")
        faults.clear()
        assert [key for key in backing.objects if key.endswith("/dir/new/")]

    await cut_off_write()

    keep = DirEntry(name="keep", is_dir=False, size=1)
    assert await storage.list_dir(community, server, RelPath("dir")) == [keep]
    assert not await storage.path_exists(community, server, RelPath("dir/new"))
    source = storage.open_hydrate_source(community, server)
    assert read_tar(await drain(source)) == {"dir/keep": b"k"}

    await storage.rename_dir(community, server, RelPath("dir"), RelPath("moved"))
    await cut_off_write()
    await storage.write_file(community, server, RelPath("dir/new"), b"n")

    assert not [key for key in backing.objects if key.endswith("/")]
    source = storage.open_hydrate_source(community, server)
    assert read_tar(await drain(source)) == {"moved/keep": b"k", "dir/new": b"n"}
