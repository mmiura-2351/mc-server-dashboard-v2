"""Backend-agnostic Storage Port contract, parametrized over fs + object (#105).

These assertions depend only on the Port surface and its observable guarantees
(STORAGE.md Sections 3, 4) — never on a backend's internal layout — so they run
unchanged against both adapters via the ``harness`` fixture (conftest). Backend
mechanics (fs symlinks / crash phases; object pointer flip / prefix sweep) are
covered in the per-adapter files.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import functools
import gzip
import hashlib
import io
import os
import tarfile
import tempfile
import threading
import tracemalloc
import uuid
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest

from mc_server_dashboard_api.member_name import MAX_DIRECTORY_DEPTH
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.errors import (
    ArchiveTooLargeError,
    ArchiveUnreadableError,
    IncompleteTransferError,
    IntegrityCheckError,
    MissingRegionsError,
    NotFoundError,
    PathOccupiedError,
    PathTraversalError,
    SnapshotHandleError,
    StaleGenerationError,
)
from mc_server_dashboard_api.storage.domain.port import (
    API_EDIT_PUBLISHER,
    RESTORE_PUBLISHER,
    Storage,
    SubtreeExtent,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    BackupKey,
    CommunityId,
    FileVersion,
    JarKey,
    RelPath,
    ServerId,
    VersionOrigin,
)
from mc_server_dashboard_api.storage.integrity.region import ReasonCode
from tests import gzip_shapes
from tests.servers import archive_cap_shapes
from tests.storage.conftest import StorageHarness, build_harness
from tests.storage.helpers import (
    BAD_SPARSE_FIELDS,
    DAMAGED_GZIP_STREAMS,
    END_CHECK_FILES,
    END_CHECK_TAR,
    GNU_SPARSE_FORMATS,
    GZIP_MEMBER_SPLITS,
    HEADER_LIMITS,
    INVALID_SPARSE_LAYOUTS,
    SPARSE_EXTENSION_CUTS,
    SPARSE_FILES,
    TARS_NOT_ENDING_AT_THEIR_MARKER,
    TARS_WHOSE_MEMBER_DATA_RUNS_PAST_IT,
    WITHIN_THE_STORAGE_HEADER_LIMITS_FILES,
    bomb_targz,
    corrupt_region_bytes,
    drain,
    gnu_tar,
    gnu_tar_sparse_archive_cut_in_its_extension_block,
    healthy_region_bytes,
    ingest_member_name_rule_lifted,
    malicious_tar_with_escape,
    mode_invariant_corrupt_region_bytes,
    needs_gnu_tar,
    needs_pigz,
    new_scope,
    over_a_header_limit_tar,
    pigz,
    read_tar,
    region_targz,
    reserved_member_over,
    reserved_member_with_unreadable_data,
    sparse_holes_over,
    stream_of,
    tar_bytes,
    tar_cut_in_a_sparse_extension_block,
    tar_stream,
    tar_with_a_bad_sparse_field,
    tar_with_an_invalid_sparse_layout,
    tar_with_gnu_tar_sparse_members,
    two_gzip_members,
    unaligned_live_region_bytes,
    wait_until_contended,
    watch_lock_contention,
    within_the_storage_header_limits_tar,
)

# --- working-set hydrate / snapshot (Section 3.1) --------------------------


async def test_commit_then_hydrate_round_trips(harness: StorageHarness) -> None:
    community, server = new_scope()
    files = {"server.properties": b"a=b", "world/level.dat": b"world-bytes"}
    await harness.publish(community, server, files)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == files


async def test_hydrate_before_any_publish_is_not_found(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    with pytest.raises(NotFoundError):
        await drain(harness.storage.open_hydrate_source(community, server))


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
async def test_second_publish_supersedes(harness: StorageHarness) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"v1"})
    await harness.publish(community, server, {"f": b"v2"})

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"v2"}


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
async def test_commit_bumps_generation_and_round_trips(
    harness: StorageHarness,
) -> None:
    # Each commit_snapshot bumps the per-server working-set generation, returns the
    # new value, and current_generation reads it back (issue #763). A never-published
    # server is generation 0, matching the Worker's "nothing held" default.
    community, server = new_scope()
    assert await harness.storage.current_generation(community, server) == 0

    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, tar_stream({"f": b"v1"}))
    first = await harness.storage.commit_snapshot(handle)
    assert first == 1
    assert await harness.storage.current_generation(community, server) == 1

    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, tar_stream({"f": b"v2"}))
    second = await harness.storage.commit_snapshot(handle)
    assert second == 2
    assert await harness.storage.current_generation(community, server) == 2


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
async def test_settled_generation_waits_for_a_publish_past_its_fence(
    harness: StorageHarness,
) -> None:
    # Issue #3552: a commit whose publisher fence has passed has not bumped yet.
    # The settled read waits for it instead of answering the old generation. The
    # commit holds at its fence until the read is waiting for the publish lock.
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"v1"})
    contended = watch_lock_contention(harness.storage, community, server)
    passed, release = asyncio.Event(), asyncio.Event()

    async def _held_fence() -> bool:
        passed.set()
        await release.wait()
        return True

    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, tar_stream({"f": b"v2"}))
    commit = asyncio.create_task(
        harness.storage.commit_snapshot(handle, publisher_fence=_held_fence)
    )
    try:
        # A bound, not a delay: the commit fsyncs its staged tree before the
        # fence, and fsyncs can stall on a loaded host (issue #3624).
        await asyncio.wait_for(passed.wait(), 120)
        settled = asyncio.create_task(
            harness.storage.settled_generation(community, server)
        )
        await wait_until_contended(settled, contended)
    finally:
        release.set()

    # A bound, not a delay: the publish's fsyncs can stall on a loaded host.
    assert await asyncio.wait_for(commit, 120) == 2
    assert await asyncio.wait_for(settled, 10) == 2


# 18 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(18 * 10 + 30)
async def test_commit_records_publisher_and_reads_it_back(
    harness: StorageHarness,
) -> None:
    # commit_snapshot records the publishing Worker id alongside the generation and
    # current_publisher reads it back (issue #847 bug 3). A never-published server has
    # no publisher; a publish with no declared id leaves it None (a permissive guard).
    community, server = new_scope()
    assert await harness.storage.current_publisher(community, server) is None

    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, tar_stream({"f": b"v1"}))
    await harness.storage.commit_snapshot(handle, publisher="worker-a")
    assert await harness.storage.current_publisher(community, server) == "worker-a"

    # A later publish overwrites the recorded publisher with the new producer.
    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, tar_stream({"f": b"v2"}))
    await harness.storage.commit_snapshot(handle, publisher="worker-b")
    assert await harness.storage.current_publisher(community, server) == "worker-b"

    # A publish declaring no id clears the marker back to None.
    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, tar_stream({"f": b"v3"}))
    await harness.storage.commit_snapshot(handle)
    assert await harness.storage.current_publisher(community, server) is None


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
async def test_generation_is_per_server(harness: StorageHarness) -> None:
    # The generation counter is scoped per server, not global (issue #763).
    community, server_a = new_scope()
    _, server_b = new_scope()

    handle = await harness.storage.begin_snapshot(community, server_a)
    await harness.storage.write_snapshot(handle, tar_stream({"f": b"a"}))
    assert await harness.storage.commit_snapshot(handle) == 1

    handle = await harness.storage.begin_snapshot(community, server_b)
    await harness.storage.write_snapshot(handle, tar_stream({"f": b"b"}))
    assert await harness.storage.commit_snapshot(handle) == 1
    assert await harness.storage.current_generation(community, server_a) == 1


async def test_refused_commit_does_not_bump_generation(
    harness: StorageHarness,
) -> None:
    # An integrity-refused publish does NOT bump the generation (issue #763): the
    # generation tracks only successfully published working sets.
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"good"})
    assert await harness.storage.current_generation(community, server) == 1

    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(
        handle, tar_stream({"r.mca": corrupt_region_bytes()})
    )
    with pytest.raises(IntegrityCheckError):
        await harness.storage.commit_snapshot(handle)
    assert await harness.storage.current_generation(community, server) == 1


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
async def test_commit_with_matching_expected_base_publishes(
    harness: StorageHarness,
) -> None:
    # Issue #899 commit-time stale guard: when the store has NOT advanced during the
    # upload window (current still equals the base the pre-stream guard validated),
    # the commit publishes normally and bumps the generation.
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"v1"})
    base = await harness.storage.current_generation(community, server)

    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, tar_stream({"f": b"v2"}))
    generation = await harness.storage.commit_snapshot(handle, expected_base=base)
    assert generation == base + 1
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"v2"}


# 20 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(20 * 10 + 30)
async def test_commit_refused_when_edit_advanced_during_upload(
    harness: StorageHarness,
) -> None:
    # Issue #899: an at-rest edit lands AFTER the pre-stream guard passed (here,
    # after begin/write_snapshot but before commit — the upload window). The commit's
    # expected-base re-check sees current advanced past the base and refuses with
    # StaleGenerationError; the staging is discarded (the handle is consumed, no
    # leak), the generation does NOT bump again, and the just-edited current survives.
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"v1"})
    base = await harness.storage.current_generation(community, server)

    # The worker's upload is staged at the base the guard validated...
    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, tar_stream({"f": b"worker"}))
    # ...then an at-rest edit advances the store during the upload window.
    await harness.storage.write_file(community, server, RelPath("f"), b"edited-at-rest")
    advanced = await harness.storage.current_generation(community, server)
    assert advanced == base + 1

    with pytest.raises(StaleGenerationError) as exc:
        await harness.storage.commit_snapshot(handle, expected_base=base)
    assert exc.value.expected_base == base
    assert exc.value.current == advanced

    # No further bump, and the edit's content — not the stale worker upload — is live.
    assert await harness.storage.current_generation(community, server) == advanced
    assert (
        await harness.storage.read_file(community, server, RelPath("f"))
        == b"edited-at-rest"
    )

    # The consumed handle cannot be reused, and a fresh transfer publishes cleanly,
    # proving the refusal left no leaked staging that blocks future commits.
    with pytest.raises(SnapshotHandleError):
        await harness.storage.commit_snapshot(handle, expected_base=advanced)
    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, tar_stream({"f": b"rebased"}))
    assert (
        await harness.storage.commit_snapshot(handle, expected_base=advanced)
        == advanced + 1
    )


# 18 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(18 * 10 + 30)
async def test_commit_without_expected_base_skips_recheck(
    harness: StorageHarness,
) -> None:
    # Issue #899: a publish that declares no base (older Worker / never hydrated)
    # passes expected_base=None, which skips the commit-time re-check entirely —
    # backward-compatible with the pre-stream guard's permissive posture. Even if the
    # store advanced, the commit publishes (last flip wins, the prior behaviour).
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"v1"})

    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, tar_stream({"f": b"worker"}))
    await harness.storage.write_file(community, server, RelPath("f"), b"edit")

    generation = await harness.storage.commit_snapshot(handle)
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"worker"}
    assert await harness.storage.current_generation(community, server) == generation


# 20 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(20 * 10 + 30)
async def test_edit_racing_a_commit_through_the_lock_lands_on_the_postflip_world(
    harness: StorageHarness,
) -> None:
    # Issue #920 bug 1: an in-place edit racing a snapshot commit must not capture its
    # read-set (the live pointer / resolved snapshot dir) BEFORE the per-server lock
    # and then write that stale read back inside it. This drives a GENUINE two-task
    # race: a commit is paused INSIDE its critical section (lock held, pointer flipped
    # but not yet returned to the publish path), an edit is dispatched while it is
    # paused, then the commit is released. On the buggy code the edit had already read
    # the pre-flip world and, after the commit flips + GCs the old prefix/tree, wrote
    # its stale read back -- total world loss on the object adapter, silent edit loss
    # on fs. With the read moved under the lock, the edit re-reads the POST-flip world
    # and both files survive. This test fails on the PR's pre-fix head.
    community, server = new_scope()
    await harness.publish(community, server, {"a": b"A", "b": b"B"})

    entered = asyncio.Event()
    release = asyncio.Event()
    storage = harness.storage

    # Pause the commit INSIDE the per-server lock but BEFORE the pointer flip, so a
    # racing edit that captured its read-set outside the lock observes the PRE-flip
    # world (the bug-1 trigger). The pause point is the flip itself: ``_flip_pointer``
    # on the fixed object code, else ``_publish`` (the pre-fix object path and the fs
    # path both flip inside ``_publish``). Both run under the lock with the flip not
    # yet done.
    if isinstance(storage, ObjectStorage):
        flip_name = "_flip_pointer" if hasattr(storage, "_flip_pointer") else "_publish"
        real_flip = getattr(storage, flip_name)

        async def paused_flip(*args: object, **kwargs: object) -> object:
            entered.set()
            await release.wait()
            return await real_flip(*args, **kwargs)

        setattr(storage, flip_name, paused_flip)
    else:
        assert isinstance(storage, FsStorage)
        loop = asyncio.get_running_loop()
        real_publish = storage._publish
        # ``_publish`` runs on a worker thread holding the threading.Lock and flips the
        # symlink. Block that thread on a plain Event BEFORE the flip while signalling
        # the event loop that the critical section is entered, so the edit thread (also
        # lock-gated, having resolved ``current`` outside the lock on the buggy code)
        # can race it.
        thread_release = threading.Event()

        def paused_publish(
            community_id: CommunityId,
            server_id: ServerId,
            staging: Path,
            *,
            on_attempt: Callable[[str], None] | None = None,
            on_flip: Callable[[], None] | None = None,
        ) -> Path | None:
            loop.call_soon_threadsafe(entered.set)
            thread_release.wait()
            return real_publish(
                community_id,
                server_id,
                staging,
                on_attempt=on_attempt,
                on_flip=on_flip,
            )

        storage._publish = paused_publish  # type: ignore[method-assign]

        async def _open_release_gate() -> None:
            await release.wait()
            thread_release.set()

        asyncio.ensure_future(_open_release_gate())

    # The worker commit publishes a fresh world; it pauses inside its critical section.
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream({"a": b"A2", "b": b"B2"}))
    commit_task = asyncio.ensure_future(storage.commit_snapshot(handle))
    await entered.wait()

    # Dispatch the racing edit and give it several event-loop ticks to reach as far as
    # it can (its lock acquire on the fixed code; its pre-lock read on the buggy code).
    edit_task = asyncio.ensure_future(
        storage.write_file(community, server, RelPath("a"), b"EDIT")
    )
    for _ in range(20):
        await asyncio.sleep(0)

    release.set()
    await asyncio.gather(commit_task, edit_task)

    # The hydrated world must be COMPLETE: both members present, the edit applied to
    # the committed (post-flip) world rather than clobbering it.
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"a": b"EDIT", "b": b"B2"}
    # Generation bumps are sequential: publish(1) -> commit(2) -> edit(3).
    assert await harness.storage.current_generation(community, server) == 3


async def test_hydrate_streams_incrementally_not_buffered(
    harness: StorageHarness,
) -> None:
    """A multi-MiB working set surfaces as multiple bounded yields, never one
    whole-archive buffer (the bounded-memory contract, Sections 3.1/7.3)."""

    community, server = new_scope()
    payload = b"x" * (3 * 1024 * 1024 + 17)  # larger than the fs/object egress chunk
    # A non-region name: the streaming behaviour under test is file-type-agnostic,
    # and a ``.mca`` here would trip the fs publish integrity gate (#739) on these
    # garbage bytes.
    big = {"world/region.dat": payload}
    # Stage with coarse chunks so the multi-MiB spool write does not dominate.
    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, tar_stream(big, chunk=1024 * 1024))
    await harness.storage.commit_snapshot(handle)

    stream = harness.storage.open_hydrate_source(community, server)
    chunks = [chunk async for chunk in stream]
    assert len(chunks) > 1  # incremental, not one buffered blob
    assert read_tar(b"".join(chunks)) == big


async def test_hydrate_source_generation_none_before_iteration(
    harness: StorageHarness,
) -> None:
    """HydrateSource.generation is None until the first chunk is pulled (#1954)."""
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"DATA"})

    source = harness.storage.open_hydrate_source(community, server)
    assert source.generation is None
    await source.__anext__()
    assert source.generation is not None
    await drain(source)


async def test_hydrate_source_generation_equals_current_after_iteration(
    harness: StorageHarness,
) -> None:
    """After first chunk, generation matches current_generation (#1954)."""
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"ONE"})
    expected = await harness.storage.current_generation(community, server)

    source = harness.storage.open_hydrate_source(community, server)
    await source.__anext__()
    assert source.generation == expected
    await drain(source)


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
async def test_hydrate_source_generation_tracks_bumps(
    harness: StorageHarness,
) -> None:
    """A second publish bumps the generation; a fresh hydrate reports it (#1954)."""
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"ONE"})
    gen1 = await harness.storage.current_generation(community, server)

    await harness.publish(community, server, {"f": b"TWO"})
    gen2 = await harness.storage.current_generation(community, server)
    assert gen2 > gen1

    source = harness.storage.open_hydrate_source(community, server)
    await source.__anext__()
    assert source.generation == gen2
    await drain(source)


async def test_hydrate_exclude_omits_named_top_level_member(
    harness: StorageHarness,
) -> None:
    """open_hydrate_source(exclude=...) filters the named members (#1942).

    The resolved-JAR injection (transfers.py) prepends ``server.jar`` to the
    hydrate stream; excluding the embedded copy from the working set prevents
    the stale jar from overwriting the injected one (last-wins in unpack).
    """
    community, server = new_scope()
    await harness.publish(
        community,
        server,
        {
            "server.jar": b"old",
            "server.properties": b"props",
            "world/level.dat": b"dat",
        },
    )

    # With exclude: the named member is omitted, others present.
    blob = await drain(
        harness.storage.open_hydrate_source(
            community, server, exclude=frozenset({"server.jar"})
        )
    )
    members = read_tar(blob)
    assert "server.jar" not in members
    assert members["server.properties"] == b"props"
    assert members["world/level.dat"] == b"dat"

    # Without exclude (default): all members present (fallback preserved).
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    members = read_tar(blob)
    assert members["server.jar"] == b"old"
    assert members["server.properties"] == b"props"
    assert members["world/level.dat"] == b"dat"


async def test_abort_discards_staging_and_leaves_current_untouched(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"live"})

    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, tar_stream({"f": b"discard-me"}))
    await harness.storage.abort_snapshot(handle)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"live"}


async def test_abort_is_idempotent(harness: StorageHarness) -> None:
    community, server = new_scope()
    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.abort_snapshot(handle)
    await harness.storage.abort_snapshot(handle)  # no raise


async def test_commit_empty_transfer_is_refused(harness: StorageHarness) -> None:
    """An empty staging area is not a publishable transfer (STORAGE.md Section 4.1).

    A ``begin -> commit`` with no staged bytes must be refused by both backends:
    a worker packing an empty working set is a bug signal, never a valid snapshot.
    """

    community, server = new_scope()
    handle = await harness.storage.begin_snapshot(community, server)
    with pytest.raises(IncompleteTransferError):
        await harness.storage.commit_snapshot(handle)


async def test_commit_after_commit_rejects_reused_handle(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, tar_stream({"f": b"v1"}))
    await harness.storage.commit_snapshot(handle)
    with pytest.raises((SnapshotHandleError, IncompleteTransferError)):
        await harness.storage.commit_snapshot(handle)


async def test_write_snapshot_sandboxes_malicious_members(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    handle = await harness.storage.begin_snapshot(community, server)

    async def _stream() -> AsyncIterator[bytes]:
        async for chunk in stream_of(malicious_tar_with_escape()):
            yield chunk

    with pytest.raises(Exception):
        await harness.storage.write_snapshot(handle, _stream())


@pytest.mark.parametrize(
    "name",
    ["world//level.dat", "world/./level.dat", "././level.dat", "world//plugins/"],
)
async def test_write_snapshot_refuses_a_non_canonical_member_name(
    harness: StorageHarness, name: str
) -> None:
    """A member name with an empty or interior ``.`` segment is refused at ingest
    on both backends (issue #3574), so the store never holds a key the listing cannot
    name; the published snapshot is left as it was."""

    community, server = new_scope()
    live = {"server.properties": b"k=v"}
    await harness.publish(community, server, live)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name)
        if name.endswith("/"):
            info.type = tarfile.DIRTYPE
        else:
            info.size = 3
        tar.addfile(info, io.BytesIO(b"odd"))
    handle = await harness.storage.begin_snapshot(community, server)

    # Each backend refuses with the type its ingest already raises for an unsafe
    # member: the object walk's PathTraversalError, the fs filter's FilterError.
    with pytest.raises((PathTraversalError, tarfile.FilterError)):
        await harness.storage.write_snapshot(handle, stream_of(buf.getvalue()))
    await harness.storage.abort_snapshot(handle)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == live


# --- content-integrity gate on the authoritative-create paths (#703/#750) ---


async def test_commit_refuses_corrupt_region_and_preserves_prior(
    harness: StorageHarness,
) -> None:
    """A commit whose staged working set carries a structurally corrupt ``.mca``
    is refused on BOTH backends (#750): the gate raises ``IntegrityCheckError`` and
    the prior published snapshot is left untouched (last-known-good, #703)."""

    community, server = new_scope()
    prior = {"world/region/r.0.0.mca": healthy_region_bytes()}
    await harness.publish(community, server, prior)

    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(
        handle, tar_stream({"world/region/r.0.0.mca": corrupt_region_bytes()})
    )
    with pytest.raises(IntegrityCheckError) as excinfo:
        await harness.storage.commit_snapshot(handle)

    # The report names the corrupt file and its reason so a caller can surface why.
    report = excinfo.value.report
    assert len(report.corrupt) == 1
    assert report.corrupt[0].reason is ReasonCode.NOT_4096_ALIGNED

    # The corrupt transfer never published: the prior healthy region is still live.
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == prior


async def test_commit_publishes_a_structurally_healthy_region(
    harness: StorageHarness,
) -> None:
    """A structurally sound ``.mca`` passes the gate and publishes unchanged."""

    community, server = new_scope()
    files = {"world/region/r.0.0.mca": healthy_region_bytes()}
    await harness.publish(community, server, files)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == files


# 13 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(13 * 10 + 30)
async def test_commit_refuses_partial_region_loss_and_keeps_prior(
    harness: StorageHarness,
) -> None:
    """The missing-region gate (issue #854): a publish that DROPS some-but-not-all of
    a live dimension's region files is refused.

    Every other gate validates only files that exist, so a vanished region is
    structurally valid absence. A staged set that lost a region a dimension still
    populates is the corruption signature: refuse with :class:`MissingRegionsError`
    (carrying the report), publish nothing, and do not bump the generation.
    """

    community, server = new_scope()
    prior = {
        "world/region/r.0.0.mca": healthy_region_bytes(),
        "world/region/r.0.1.mca": healthy_region_bytes(),
    }
    await harness.publish(community, server, prior)
    generation = await harness.storage.current_generation(community, server)

    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(
        handle, tar_stream({"world/region/r.0.0.mca": healthy_region_bytes()})
    )
    with pytest.raises(MissingRegionsError) as excinfo:
        await harness.storage.commit_snapshot(handle)

    report = excinfo.value.report
    assert len(report.partial_loss) == 1
    assert report.partial_loss[0].directory == Path("world/region")
    assert report.partial_loss[0].lost == ("r.0.1.mca",)

    # The refused transfer never published and never bumped the generation.
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == prior
    assert await harness.storage.current_generation(community, server) == generation


# 20 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(20 * 10 + 30)
async def test_commit_allows_full_dimension_delete(harness: StorageHarness) -> None:
    """A publish that removes a WHOLE dimension's regions (legitimate delete) is
    allowed — only a partial loss is the corruption signature (issue #854)."""

    community, server = new_scope()
    await harness.publish(
        community,
        server,
        {
            "world/region/r.0.0.mca": healthy_region_bytes(),
            "world/DIM-1/region/r.0.0.mca": healthy_region_bytes(),
            "world/DIM-1/region/r.0.1.mca": healthy_region_bytes(),
        },
    )

    # The Nether (DIM-1) is deleted entirely; the overworld is unchanged.
    after = {"world/region/r.0.0.mca": healthy_region_bytes()}
    await harness.publish(community, server, after)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == after


# 55 real fsyncs on the fs backend. Under heavy IO load a 12-fsync test hit
# the suite-wide 120 s cap: at least 10 s per fsync on average (issue #3651).
# Budget: 10 s per fsync plus 30 s of other work.
@pytest.mark.timeout(55 * 10 + 30)
async def test_restore_of_a_backup_with_fewer_regions_bypasses_the_missing_region_gate(
    harness: StorageHarness,
) -> None:
    """A restore is an operator-chosen rollback, so it is not refused for holding
    fewer regions than ``current/`` (issue #3446).

    The missing-region gate (issue #854) catches a snapshot that silently lost
    regions; an older backup legitimately lacks the regions generated after it was
    taken. The restore publishes exactly the backup's set, with none of the newer
    regions left behind, and later snapshots are still gated against that set.
    """

    community, server = new_scope()
    backup = {
        "world/region/r.0.0.mca": healthy_region_bytes(),
        "world/region/r.0.1.mca": healthy_region_bytes(),
        "world/poi/r.0.0.mca": healthy_region_bytes(),
    }
    await harness.publish(community, server, backup)
    key = await harness.storage.create_backup_from_current(community, server)
    # The world grows after the backup: each dimension gains regions while keeping
    # some, so going back to the backup is the shape the gate refuses on a snapshot.
    await harness.publish(
        community,
        server,
        {
            **backup,
            "world/region/r.1.0.mca": healthy_region_bytes(),
            "world/poi/r.0.1.mca": healthy_region_bytes(),
            "world/poi/r.1.0.mca": healthy_region_bytes(),
        },
    )

    await harness.storage.restore_backup(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == backup

    # The gate still guards snapshots, now against the restored set: the loss
    # report names only the region this snapshot dropped, none the restore removed.
    dropped = dict(backup)
    del dropped["world/region/r.0.1.mca"]
    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, tar_stream(dropped))
    with pytest.raises(MissingRegionsError) as excinfo:
        await harness.storage.commit_snapshot(handle)
    assert [(f.directory, f.lost) for f in excinfo.value.report.partial_loss] == [
        (Path("world/region"), ("r.0.1.mca",))
    ]

    # A snapshot identical to the restored backup publishes cleanly.
    await harness.publish(community, server, backup)
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == backup


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
async def test_running_source_publish_then_backup_create_succeeds(
    harness: StorageHarness,
) -> None:
    """After a commit lands an unpadded set in the store, the at-rest backup-create
    gate must NOT refuse it (issue #923/#927).

    A 26.x server's working set legitimately carries an unpadded tail. Its content was
    gated at publish time, so creating a backup of it must succeed — pre-fix the strict
    create gate raised ``IntegrityCheckError(not_4096_aligned)``, making backups of
    running servers fail deterministically.
    """

    community, server = new_scope()
    await harness.publish(
        community,
        server,
        {"world/region/r.0.0.mca": unaligned_live_region_bytes()},
    )

    key = await harness.storage.create_backup_from_current(community, server)
    assert key in await harness.storage.list_backups(community, server)


async def test_sweep_does_not_quarantine_a_live_format_snapshot(
    harness: StorageHarness,
) -> None:
    """The integrity-sweep snapshot fsck must report a live-format (unpadded) store
    as healthy, not quarantine it (issue #923/#927).

    Pre-fix ``check_current_health`` applied the strict rule to ``current/``, so a
    perfectly healthy unpadded snapshot produced a false ``SNAPSHOT_QUARANTINE``.
    """

    community, server = new_scope()
    await harness.publish(
        community,
        server,
        {"world/region/r.0.0.mca": unaligned_live_region_bytes()},
    )

    report = await harness.storage.check_current_health(community, server)
    # ``None`` is the object backend's "not examined" (#2377): it walks no published
    # snapshot at rest, so it has no at-rest verdict to get wrong. On fs the walk does
    # run, and it must report the unpadded set healthy.
    assert report is None or report.healthy is True


async def test_snapshot_fsck_is_examined_only_where_the_backend_examines_it(
    harness: StorageHarness, backend: str
) -> None:
    """``check_current_health`` says whether the snapshot was examined at all (#2377).

    The fs adapter walks ``current/`` and returns a report. The object adapter stores
    the snapshot per-object with no local working set to walk and examines nothing, so
    it returns ``None`` — "not examined" — instead of the unconditional healthy report
    the sweep used to count as scanned (the #926 limitation).
    """

    community, server = new_scope()
    await harness.publish(
        community,
        server,
        {"world/region/r.0.0.mca": healthy_region_bytes()},
    )

    report = await harness.storage.check_current_health(community, server)

    if backend == "object":
        assert report is None
    else:
        assert report is not None
        assert report.scanned == 1


# 26 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(26 * 10 + 30)
async def test_restore_of_a_live_format_archive_succeeds(
    harness: StorageHarness,
) -> None:
    """A backup created from a live-format ``current/`` is itself unpadded, so the
    restore-direction gate must tolerate it and republish it (issue #923/#927)."""

    community, server = new_scope()
    original = {"world/region/r.0.0.mca": unaligned_live_region_bytes()}
    await harness.publish(community, server, original)
    key = await harness.storage.create_backup_from_current(community, server)

    # Advance current to a different (aligned) set, then restore the live-format
    # backup over it: the restore gate must accept the unpadded archive.
    await harness.publish(
        community, server, {"world/region/r.0.0.mca": healthy_region_bytes()}
    )
    await harness.storage.restore_backup(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == original


# --- JAR store / reuse (Section 3.2) ---------------------------------------


async def test_put_jar_returns_sha256_content_key(harness: StorageHarness) -> None:
    data = b"jar-bytes-here"
    key = await harness.storage.put_jar(stream_of(data))
    assert key == JarKey(hashlib.sha256(data).hexdigest())


async def test_put_jar_is_idempotent_and_dedupes(harness: StorageHarness) -> None:
    data = b"the-same-jar"
    k1 = await harness.storage.put_jar(stream_of(data))
    k2 = await harness.storage.put_jar(stream_of(data))
    assert k1 == k2


async def test_jar_round_trip(harness: StorageHarness) -> None:
    data = b"x" * (64 * 1024 + 17)
    key = await harness.storage.put_jar(stream_of(data, chunk=4096))
    assert await harness.storage.has_jar(key) is True
    assert await drain(harness.storage.open_jar(key)) == data


async def test_has_jar_false_when_absent(harness: StorageHarness) -> None:
    assert await harness.storage.has_jar(JarKey("a" * 64)) is False


async def test_open_missing_jar_is_not_found(harness: StorageHarness) -> None:
    with pytest.raises(NotFoundError):
        await drain(harness.storage.open_jar(JarKey("b" * 64)))


async def test_jar_deleted_after_open_is_not_found(harness: StorageHarness) -> None:
    """A delete landing after ``open_jar`` surfaces as NotFoundError (#2341).

    The JAR egress sibling of ``open_backup``: the stream is opened while the
    JAR is pooled and read after the GC reclaimed it, and the miss must be the
    Port's own error rather than the backend's native one.
    """

    key = await harness.storage.put_jar(stream_of(b"jar-bytes"))

    stream = harness.storage.open_jar(key)
    await harness.storage.delete_jar(key)

    with pytest.raises(NotFoundError):
        await drain(stream)


async def test_jar_pool_stats_empty(harness: StorageHarness) -> None:
    stats = await harness.storage.jar_pool_stats()
    assert stats.count == 0
    assert stats.total_bytes == 0


async def test_jar_pool_stats_counts_and_sums(harness: StorageHarness) -> None:
    a = b"jar-a"
    b = b"jar-bb"
    await harness.storage.put_jar(stream_of(a))
    await harness.storage.put_jar(stream_of(b))
    # Dedup: storing identical bytes again must not double-count (Section 3.2).
    await harness.storage.put_jar(stream_of(a))

    stats = await harness.storage.jar_pool_stats()
    assert stats.count == 2
    assert stats.total_bytes == len(a) + len(b)


async def test_list_jars_returns_keys_sizes_and_mtime(
    harness: StorageHarness,
) -> None:
    a = b"jar-a"
    b = b"jar-bb"
    ka = await harness.storage.put_jar(stream_of(a))
    kb = await harness.storage.put_jar(stream_of(b))

    entries = await harness.storage.list_jars()
    by_key = {e.key: e for e in entries}
    assert set(by_key) == {ka, kb}
    assert by_key[ka].size_bytes == len(a)
    assert by_key[kb].size_bytes == len(b)
    # Each entry carries a timezone-aware modification time (the GC safety window
    # reads it, #293).
    for entry in entries:
        assert entry.modified_at.tzinfo is not None


async def test_list_jars_empty_pool(harness: StorageHarness) -> None:
    assert await harness.storage.list_jars() == []


async def test_delete_jar_removes_it(harness: StorageHarness) -> None:
    key = await harness.storage.put_jar(stream_of(b"to-be-deleted"))
    assert await harness.storage.has_jar(key) is True
    await harness.storage.delete_jar(key)
    assert await harness.storage.has_jar(key) is False


async def test_delete_jar_is_idempotent(harness: StorageHarness) -> None:
    # Deleting an absent jar is a no-op (mirrors delete_backup, #293).
    await harness.storage.delete_jar(JarKey("c" * 64))


# --- backup archive create / list / restore / delete (Section 3.3) ---------


# 24 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(24 * 10 + 30)
async def test_backup_create_list_restore_round_trip(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    original = {"server.properties": b"k=v", "world/level.dat": b"world"}
    await harness.publish(community, server, original)

    key = await harness.storage.create_backup_from_current(community, server)
    assert key in await harness.storage.list_backups(community, server)

    await harness.publish(community, server, {"server.properties": b"changed"})
    await harness.storage.restore_backup(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == original


# 20 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(20 * 10 + 30)
async def test_restore_bumps_generation_and_records_sentinel_publisher(
    harness: StorageHarness,
) -> None:
    # A restore is an authoritative publish that replaces ``current/``, so it MUST
    # advance the working-set generation (issue #873) just like a snapshot commit —
    # otherwise a same-worker scratch with held == store would skip the post-restore
    # hydrate (#767) and boot the PRE-restore world. The publisher is stamped with the
    # RESTORE_PUBLISHER sentinel so the publish-time guard refuses an in-flight stale
    # snapshot from a real Worker (different publisher), closing the clobber window.
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"v1"})  # generation 1
    key = await harness.storage.create_backup_from_current(community, server)

    await harness.publish(community, server, {"f": b"v2"})  # generation 2
    assert await harness.storage.current_generation(community, server) == 2

    await harness.storage.restore_backup(community, server, key)
    assert await harness.storage.current_generation(community, server) == 3
    assert (
        await harness.storage.current_publisher(community, server) == RESTORE_PUBLISHER
    )


class _Refused(Exception):
    """What a test fence raises to refuse (issue #3927)."""


async def _lock_is_held(
    harness: StorageHarness, community: CommunityId, server: ServerId
) -> bool:
    """Whether the per-server lock is held: a read that takes it cannot finish."""

    try:
        await asyncio.wait_for(
            harness.storage.settled_generation(community, server), timeout=0.5
        )
    except TimeoutError:
        return True
    return False


class _Fence:
    """A caller's exclusion fence that records where it ran, then may refuse."""

    def __init__(
        self,
        harness: StorageHarness,
        community: CommunityId,
        server: ServerId,
        *,
        refuse: bool,
    ) -> None:
        self._harness = harness
        self._scope = (community, server)
        self._refuse = refuse
        self.under_lock: list[bool] = []

    async def __call__(self) -> None:
        self.under_lock.append(await _lock_is_held(self._harness, *self._scope))
        if self._refuse:
            raise _Refused


# 20 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(20 * 10 + 30)
async def test_restore_awaits_its_fence_once_under_the_server_lock(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"v1"})
    key = await harness.storage.create_backup_from_current(community, server)
    await harness.publish(community, server, {"f": b"v2"})
    fence = _Fence(harness, community, server, refuse=False)

    await harness.storage.restore_backup(community, server, key, fence=fence)

    assert fence.under_lock == [True]
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"v1"}


# 20 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(20 * 10 + 30)
async def test_restore_whose_fence_refuses_bumps_and_publishes_nothing(
    harness: StorageHarness,
) -> None:
    # The fence is the caller's last check that it still holds its exclusion
    # (issue #3927): a refusal leaves the store as the restore found it.
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"v1"})
    key = await harness.storage.create_backup_from_current(community, server)
    await harness.publish(community, server, {"f": b"v2"})
    fence = _Fence(harness, community, server, refuse=True)

    with pytest.raises(_Refused):
        await harness.storage.restore_backup(community, server, key, fence=fence)

    assert await harness.storage.current_generation(community, server) == 2
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"v2"}


async def test_prune_awaits_its_fence_once_under_the_server_lock(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"world/level.dat": b"w"})
    fence = _Fence(harness, community, server, refuse=False)

    await harness.storage.prune_to_final_snapshot(community, server, fence=fence)

    assert fence.under_lock == [True]
    with pytest.raises(NotFoundError):
        await drain(harness.storage.open_hydrate_source(community, server))


async def test_prune_whose_fence_refuses_removes_and_advances_nothing(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"world/level.dat": b"w"})
    fence = _Fence(harness, community, server, refuse=True)

    with pytest.raises(_Refused):
        await harness.storage.prune_to_final_snapshot(community, server, fence=fence)

    assert await harness.storage.current_generation(community, server) == 1
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"world/level.dat": b"w"}


async def test_prune_of_an_unpublished_store_whose_fence_refuses_advances_nothing(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    fence = _Fence(harness, community, server, refuse=True)

    with pytest.raises(_Refused):
        await harness.storage.prune_to_final_snapshot(community, server, fence=fence)

    assert fence.under_lock == [True]
    assert await harness.storage.current_generation(community, server) == 0


async def _edit_write_file(
    harness: StorageHarness, community: CommunityId, server: ServerId
) -> int:
    await harness.storage.write_file(community, server, RelPath("a.txt"), b"edited")
    return 1


async def _edit_delete_file(
    harness: StorageHarness, community: CommunityId, server: ServerId
) -> int:
    await harness.storage.delete_file(community, server, RelPath("a.txt"))
    return 1


async def _edit_delete_dir(
    harness: StorageHarness, community: CommunityId, server: ServerId
) -> int:
    await harness.storage.delete_dir(community, server, RelPath("d"))
    return 1


async def _edit_rename_file(
    harness: StorageHarness, community: CommunityId, server: ServerId
) -> int:
    await harness.storage.rename_file(
        community, server, RelPath("a.txt"), RelPath("a_renamed.txt")
    )
    return 1


async def _edit_rename_dir(
    harness: StorageHarness, community: CommunityId, server: ServerId
) -> int:
    await harness.storage.rename_dir(
        community, server, RelPath("d"), RelPath("d_renamed")
    )
    return 1


async def _edit_make_dir(
    harness: StorageHarness, community: CommunityId, server: ServerId
) -> int:
    await harness.storage.make_dir(community, server, RelPath("plugins"))
    return 1


async def _edit_rollback_file(
    harness: StorageHarness, community: CommunityId, server: ServerId
) -> int:
    # An edit then a roll back to the captured version: BOTH are authoritative writes
    # (rollback writes the old bytes), so the generation advances twice.
    await harness.storage.write_file(community, server, RelPath("a.txt"), b"v2")
    versions = await harness.storage.list_file_versions(
        community, server, RelPath("a.txt")
    )
    await harness.storage.rollback_file(
        community, server, RelPath("a.txt"), versions[0].version_id
    )
    return 2


# 20 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(20 * 10 + 30)
@pytest.mark.parametrize(
    "edit",
    [
        _edit_write_file,
        _edit_delete_file,
        _edit_delete_dir,
        _edit_rename_file,
        _edit_rename_dir,
        _edit_make_dir,
        _edit_rollback_file,
    ],
    ids=[
        "write_file",
        "delete_file",
        "delete_dir",
        "rename_file",
        "rename_dir",
        "make_dir",
        "rollback_file",
    ],
)
async def test_authoritative_edit_bumps_generation_with_api_sentinel(
    harness: StorageHarness,
    edit: Callable[[StorageHarness, CommunityId, ServerId], Awaitable[int]],
) -> None:
    # Every authoritative ``current/`` mutation replaces the published world, so it
    # MUST advance the generation and stamp the API_EDIT_PUBLISHER sentinel (issue
    # #889) — otherwise a same-worker scratch with held == store skips the post-edit
    # hydrate (#767) and boots the PRE-edit world, and that scratch's in-flight stale
    # snapshot (same publisher, base == current) clobbers the edit.
    community, server = new_scope()
    await harness.publish(
        community, server, {"a.txt": b"v1", "d/inner": b"x"}
    )  # generation 1
    assert await harness.storage.current_generation(community, server) == 1

    bumps = await edit(harness, community, server)

    assert await harness.storage.current_generation(community, server) == 1 + bumps
    assert (
        await harness.storage.current_publisher(community, server) == API_EDIT_PUBLISHER
    )


async def test_write_file_on_never_published_server_bumps_past_zero(
    harness: StorageHarness,
) -> None:
    # The first write to a never-snapshotted server publishes an initial working set
    # (issue #205). That is an authoritative edit too, so it bumps past generation 0
    # and stamps the API_EDIT_PUBLISHER sentinel (issue #889).
    community, server = new_scope()
    assert await harness.storage.current_generation(community, server) == 0

    await harness.storage.write_file(community, server, RelPath("a.txt"), b"first")

    assert await harness.storage.current_generation(community, server) == 1
    assert (
        await harness.storage.current_publisher(community, server) == API_EDIT_PUBLISHER
    )


async def test_backup_from_current_without_publish_is_not_found(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    with pytest.raises(NotFoundError):
        await harness.storage.create_backup_from_current(community, server)


async def test_restore_unknown_backup_is_not_found(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"x"})
    with pytest.raises(NotFoundError):
        await harness.storage.restore_backup(community, server, BackupKey("nope"))


async def test_restore_rejects_decompression_bomb(backend: str, tmp_path: Path) -> None:
    """A backup whose members inflate past the restore cap is refused, not extracted.

    The compressed archive is bounded on the way in, but a gzip member can expand
    ~1000x; the restore extraction bounds the cumulative DECOMPRESSED bytes so a
    bomb cannot fill the disk (#287). Built with a tiny cap so the fixture stays
    small.
    """

    harness = build_harness(backend, tmp_path, max_restore_bytes=1024)
    community, server = new_scope()
    bomb = bomb_targz()
    key = await harness.storage.put_backup(community, server, stream_of(bomb))
    with pytest.raises(ArchiveTooLargeError):
        await harness.storage.restore_backup(community, server, key)


async def test_check_backup_health_rejects_decompression_bomb(
    backend: str, tmp_path: Path
) -> None:
    """The sweep's probe refuses a bomb the way restore does, on BOTH backends
    (issue #3237): an archive no restore can extract is never reported sound."""

    harness = build_harness(backend, tmp_path, max_restore_bytes=1024)
    community, server = new_scope()
    key = await harness.storage.put_backup(community, server, stream_of(bomb_targz()))

    with pytest.raises(ArchiveTooLargeError):
        await harness.storage.check_backup_health(community, server, key)


async def test_a_left_out_reserved_member_counts_toward_the_restore_cap(
    backend: str, tmp_path: Path
) -> None:
    """Restore and the health probe read a reserved root member's data before
    they leave it out (issue #3798), so its bytes count toward the decompressed
    size cap like any member's, on BOTH backends."""

    harness = build_harness(backend, tmp_path, max_restore_bytes=64 * 1024)
    community, server = new_scope()
    archive = gzip.compress(reserved_member_over(1 << 20))
    key = await harness.storage.put_backup(community, server, stream_of(archive))

    with pytest.raises(ArchiveTooLargeError):
        await harness.storage.restore_backup(community, server, key)
    with pytest.raises(ArchiveTooLargeError):
        await harness.storage.check_backup_health(community, server, key)


async def test_zeros_past_the_marker_count_toward_the_restore_cap(
    backend: str, tmp_path: Path
) -> None:
    """Restore and the health probe read on past the end-of-archive marker to the
    gzip end (issue #3798), so the zeros there are decompressed bytes like any
    member's and count toward the cap, on BOTH backends."""

    harness = build_harness(backend, tmp_path, max_restore_bytes=64 * 1024)
    community, server = new_scope()
    archive = gzip.compress(tar_bytes({"server.properties": b"k=v"}) + bytes(1 << 20))
    key = await harness.storage.put_backup(community, server, stream_of(archive))

    with pytest.raises(ArchiveTooLargeError):
        await harness.storage.restore_backup(community, server, key)
    with pytest.raises(ArchiveTooLargeError):
        await harness.storage.check_backup_health(community, server, key)


@pytest.mark.parametrize("build", archive_cap_shapes.OVER_CAP)
async def test_what_the_walk_decompresses_outside_member_data_counts_toward_the_cap(
    backend: str, tmp_path: Path, build: Callable[[], bytes]
) -> None:
    """Restore and the health probe count every byte they decompress toward the
    cap, as the upload gate does (issue #3859), on BOTH backends: a sparse
    member's stored data its map takes none of, PAX data and a GNU long name.
    Each archive decompresses past the cap while its members hold one byte at
    most, so a backup the gate refuses is not one restore takes."""

    harness = build_harness(backend, tmp_path, max_restore_bytes=archive_cap_shapes.CAP)
    community, server = new_scope()
    key = await harness.storage.put_backup(
        community, server, stream_of(build(), chunk=8192)
    )

    with pytest.raises(ArchiveTooLargeError):
        await harness.storage.restore_backup(community, server, key)
    with pytest.raises(ArchiveTooLargeError):
        await harness.storage.check_backup_health(community, server, key)


@pytest.mark.parametrize(
    "name", ["world/sparse.dat", ".mcsd_generation-cache"], ids=["kept", "left-out"]
)
async def test_a_sparse_members_holes_count_toward_the_restore_cap(
    backend: str, tmp_path: Path, name: str
) -> None:
    """What a member holds counts toward the cap on its own, as restore writes it
    (issue #3859), on BOTH backends: a sparse member's holes are written but not
    decompressed, so only that count sees them. A reserved root member restore
    leaves out is read and counted the same way (issue #3798)."""

    harness = build_harness(backend, tmp_path, max_restore_bytes=64 * 1024)
    community, server = new_scope()
    archive = gzip.compress(sparse_holes_over(1 << 20, name=name))
    key = await harness.storage.put_backup(community, server, stream_of(archive))

    with pytest.raises(ArchiveTooLargeError):
        await harness.storage.restore_backup(community, server, key)
    with pytest.raises(ArchiveTooLargeError):
        await harness.storage.check_backup_health(community, server, key)


async def test_a_working_set_whose_archive_is_past_the_cap_is_not_backed_up(
    backend: str, tmp_path: Path
) -> None:
    """The backup writers stay under the cap restore holds a backup to (issue
    #3859), on BOTH backends: a working set whose tar would be longer is
    ``ArchiveTooLargeError`` at create, and no backup is written."""

    harness = build_harness(backend, tmp_path, max_restore_bytes=16 * 1024)
    community, server = new_scope()
    await harness.publish(community, server, {"world/level.dat": bytes(32 * 1024)})

    with pytest.raises(ArchiveTooLargeError):
        await harness.storage.create_backup_from_current(community, server)
    assert await harness.storage.list_backups(community, server) == []


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
async def test_restore_corrupt_backup_without_force_is_refused(
    harness: StorageHarness,
) -> None:
    """Restoring a backup carrying a corrupt ``.mca`` without ``force`` is refused on
    BOTH backends (#750/#743): the gate raises ``IntegrityCheckError`` and the live
    snapshot is left untouched, so a known-corrupt backup never re-poisons it. The
    restore gate runs in live mode (issue #923), so the fixture is a tear the live
    rule still catches (a location entry past EOF), not a mere unaligned size."""

    community, server = new_scope()
    await harness.publish(
        community, server, {"world/region/r.0.0.mca": healthy_region_bytes()}
    )
    corrupt = region_targz(
        {"world/region/r.0.0.mca": mode_invariant_corrupt_region_bytes()}
    )
    key = await harness.storage.put_backup(community, server, stream_of(corrupt))

    with pytest.raises(IntegrityCheckError) as excinfo:
        await harness.storage.restore_backup(community, server, key)
    assert len(excinfo.value.report.corrupt) == 1
    assert excinfo.value.report.corrupt[0].reason is ReasonCode.SECTOR_OUT_OF_BOUNDS

    # The refused restore never published: the prior healthy region is still live.
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"world/region/r.0.0.mca": healthy_region_bytes()}


# 18 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(18 * 10 + 30)
async def test_restore_corrupt_backup_with_force_publishes_and_reports(
    harness: StorageHarness,
) -> None:
    """``force=True`` is the operator override: a corrupt backup IS published and the
    returned report flags the corruption so the caller can quarantine + audit it
    (#703 — a deliberate corrupt restore beats no restore)."""

    community, server = new_scope()
    await harness.publish(
        community, server, {"world/region/r.0.0.mca": healthy_region_bytes()}
    )
    # The restore gate runs in live mode (issue #923), so use a tear the live rule
    # still catches (a location entry past EOF), not a mere unaligned size.
    corrupt_region = mode_invariant_corrupt_region_bytes()
    corrupt = region_targz({"world/region/r.0.0.mca": corrupt_region})
    key = await harness.storage.put_backup(community, server, stream_of(corrupt))

    report = await harness.storage.restore_backup(community, server, key, force=True)
    assert not report.healthy
    assert len(report.corrupt) == 1

    # The forced restore published the (corrupt) backup over the live snapshot.
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"world/region/r.0.0.mca": corrupt_region}


# 26 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(26 * 10 + 30)
async def test_restore_healthy_backup_reports_healthy(
    harness: StorageHarness,
) -> None:
    """A restore of a structurally sound backup reports healthy on both backends."""

    community, server = new_scope()
    original = {"world/region/r.0.0.mca": healthy_region_bytes()}
    await harness.publish(community, server, original)
    key = await harness.storage.create_backup_from_current(community, server)

    await harness.publish(
        community, server, {"world/region/r.0.0.mca": healthy_region_bytes()}
    )
    report = await harness.storage.restore_backup(community, server, key)
    assert report.healthy

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == original


# 11 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(11 * 10 + 30)
async def test_restore_drops_reserved_marker_members_of_a_legacy_archive(
    harness: StorageHarness, caplog: pytest.LogCaptureFixture
) -> None:
    """A backup stored before the generation-marker name was reserved (issue
    #3433) still restores, without its root ``.mcsd_generation*`` entries.

    Refusing it would leave a legacy backup unrestorable; the entries are the
    Worker's by name, which a hydrate never unpacks, so they are dropped before
    publication with one WARNING naming how many. A nested same-named entry is
    world data and survives."""

    import io
    import logging
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        reserved_dir = tarfile.TarInfo(".mcsd_generation")
        reserved_dir.type = tarfile.DIRTYPE
        tar.addfile(reserved_dir)
        for name, data in {
            ".mcsd_generation/stray.txt": b"operator",
            "./.mcsd_generation-cache": b"temp",
            "server.properties": b"k=v",
            "world/.mcsd_generation/kept.txt": b"world data",
        }.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    community, server = new_scope()
    key = await harness.storage.put_backup(community, server, stream_of(buf.getvalue()))

    with caplog.at_level(logging.WARNING):
        await harness.storage.restore_backup(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:*") as tar:
        roots = {m.name.removeprefix("./").split("/")[0] for m in tar.getmembers()}
    assert not any(root.startswith(".mcsd_generation") for root in roots)
    assert read_tar(blob) == {
        "server.properties": b"k=v",
        "world/.mcsd_generation/kept.txt": b"world data",
    }
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "3" in warnings[0].getMessage()


# Member spellings that land on, or pass through, the reserved root name only
# by an absolute, ``..`` or interior ``.`` path (issues #3433, #3574). Each is
# ``(name, is_dir)``.
_RESERVED_ALIASES = [
    ("/.mcsd_generation/stray.txt", False),
    ("world/./../.mcsd_generation-cache", False),
    ("././.mcsd_generation-cache", False),
    ("world/../.mcsd_generation/stray.txt", False),
    (".mcsd_generation/../server.properties", False),
    (".mcsd_generation-cache/../world/level.dat", False),
    (".mcsd_generation-x/../plugins/", True),
]


@pytest.mark.parametrize(("alias", "is_dir"), _RESERVED_ALIASES)
async def test_a_reserved_alias_member_is_refused_not_dropped(
    harness: StorageHarness, alias: str, is_dir: bool
) -> None:
    """The member rule runs before the reserved decision (issue #3550), so an
    aliased spelling — an interior ``.`` one too, since issue #3574 — makes the
    archive unrestorable on BOTH backends, for the restore and the health probe, instead
    of being dropped as reserved. None can leave a reserved root entry behind."""

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        world = tarfile.TarInfo("world")
        world.type = tarfile.DIRTYPE
        tar.addfile(world)
        member = tarfile.TarInfo(alias)
        if is_dir:
            member.type = tarfile.DIRTYPE
            tar.addfile(member)
        else:
            member.size = len(b"operator")
            tar.addfile(member, io.BytesIO(b"operator"))
        kept = tarfile.TarInfo("world/.mcsd_generation/kept.txt")
        kept.size = len(b"world data")
        tar.addfile(kept, io.BytesIO(b"world data"))
    community, server = new_scope()
    live = {"server.properties": b"k=v"}
    await harness.publish(community, server, live)
    key = await harness.storage.put_backup(community, server, stream_of(buf.getvalue()))

    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.restore_backup(community, server, key)
    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.check_backup_health(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == live


# A gzip member header (no flags, no mtime) for hand-framed damaged archives.
_GZIP_HEADER = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff"


def _unreadable_archive(shape: str) -> bytes:
    """A stored archive whose bytes no longer read back as a tar.gz (issue #3230).

    One shape per way the read reports it, so every exception the adapters
    translate is pinned by a real archive rather than by a raised stand-in. The
    adapters decompress with ``archive_member.GzipReader`` (issue #3835); its
    ``BadGzipFile``, more than 10,000 gzip members, is in the gzip layer's
    shapes below.
    """

    if shape == "not_gzip":
        # Not even a gzip stream (``zlib.error``).
        return b"not a gzip stream " * 16
    if shape == "bad_method":
        # A gzip magic naming a compression method that is not deflate
        # (``zlib.error``).
        return b"\x1f\x8b\x07\x00" + b"\x00" * 60
    # One member large enough that damage partway lands inside its body.
    tar = tar_bytes({"world/region/r.0.0.mca": bytes(range(256)) * 1000})
    if shape == "truncated":
        # The stream stops mid-deflate, short of its end-of-stream marker
        # (``EOFError``).
        archive = gzip.compress(tar)
        return archive[: len(archive) // 2]
    if shape == "rotted_body":
        # Sound deflate data up to a byte boundary, then a block of the reserved
        # type — a rotted byte partway through the member body (``zlib.error``).
        deflate = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
        body = deflate.compress(tar[:65536]) + deflate.flush(zlib.Z_SYNC_FLUSH)
        return _GZIP_HEADER + body + b"\xff" * 64
    if shape == "split_member":
        # A complete gzip member holding only the first part of the tar, followed
        # by bytes that are not another member (``zlib.error``).
        return gzip.compress(tar[:65536]) + b"not a gzip member" * 4
    assert shape == "split_at_a_tar_member"
    # The same, its first gzip member ending where the tar member's data does:
    # a reader that stopped at the gzip member's end found no damage
    # (issue #3236).
    return gzip.compress(tar[: -len(_TAR_END)]) + b"not a gzip member" * 4


# The two zero blocks of the end-of-archive marker and ``tarfile``'s padding to
# its 20-block record, after the one member of the shapes above.
_TAR_END = bytes(tarfile.RECORDSIZE - (512 + 256000) % tarfile.RECORDSIZE)

_UNREADABLE_SHAPES = [
    "not_gzip",
    "bad_method",
    "truncated",
    "rotted_body",
    "split_member",
    "split_at_a_tar_member",
]


@pytest.mark.parametrize("shape", _UNREADABLE_SHAPES)
async def test_check_backup_health_of_an_unreadable_archive_is_unreadable(
    harness: StorageHarness, shape: str
) -> None:
    """The sweep's probe reports an archive it cannot read back as
    ``ArchiveUnreadableError`` on BOTH backends (issue #3230) — the verdict the
    sweep records as ``UNREADABLE`` — never a raw ``EOFError`` / ``tarfile`` error
    that would abort the whole pass. Every shape is one restore refuses too, the
    split gzip members included: the object backend's probe took the bytes after
    a complete gzip member for padding and found such an archive healthy (issue
    #3236)."""

    community, server = new_scope()
    key = await harness.storage.put_backup(
        community, server, stream_of(_unreadable_archive(shape), chunk=8192)
    )

    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.check_backup_health(community, server, key)


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("shape", _UNREADABLE_SHAPES)
async def test_restore_of_an_unreadable_archive_is_refused_and_keeps_current(
    harness: StorageHarness, shape: str, force: bool
) -> None:
    """A restore that finds its archive unreadable refuses with
    ``ArchiveUnreadableError`` on BOTH backends (issue #3230), ``force`` or not —
    the override publishes a corrupt world, but these bytes hold no world to
    publish — and leaves the live snapshot untouched."""

    community, server = new_scope()
    live = {"world/region/r.0.0.mca": healthy_region_bytes()}
    await harness.publish(community, server, live)
    key = await harness.storage.put_backup(
        community, server, stream_of(_unreadable_archive(shape), chunk=8192)
    )

    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.restore_backup(community, server, key, force=force)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == live


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("force", [False, True])
async def test_archive_with_an_escaping_member_is_unreadable(
    harness: StorageHarness, force: bool
) -> None:
    """An archive holding a ``../`` member is ``ArchiveUnreadableError`` on BOTH
    backends (issue #3237), for the restore — ``force`` or not, the live snapshot
    untouched — and for the sweep's probe, so the two reach one verdict."""

    community, server = new_scope()
    live = {"world/region/r.0.0.mca": healthy_region_bytes()}
    await harness.publish(community, server, live)
    key = await harness.storage.put_backup(
        community, server, stream_of(gzip.compress(malicious_tar_with_escape()))
    )

    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.restore_backup(community, server, key, force=force)
    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.check_backup_health(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == live


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("field", list(BAD_SPARSE_FIELDS))
async def test_archive_with_a_non_numeric_sparse_field_is_unreadable(
    harness: StorageHarness, field: str
) -> None:
    """A member header whose GNU sparse field is not a number makes the archive
    ``ArchiveUnreadableError`` on BOTH backends (issue #3790), for the restore and
    the health probe, not the raw ``ValueError`` ``tarfile`` raises for it. The bad
    header follows a good member, so a reader that took it for the end of the
    archive would restore that member alone; the live snapshot stays untouched."""

    community, server = new_scope()
    live = {"world/region/r.0.0.mca": healthy_region_bytes()}
    await harness.publish(community, server, live)
    archive = tar_with_a_bad_sparse_field(field, after={"server.properties": b"k=v"})
    key = await harness.storage.put_backup(
        community, server, stream_of(gzip.compress(archive), chunk=8192)
    )

    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.restore_backup(community, server, key)
    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.check_backup_health(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == live


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("layout", list(INVALID_SPARSE_LAYOUTS))
async def test_archive_with_an_invalid_sparse_layout_is_unreadable(
    harness: StorageHarness, layout: str
) -> None:
    """A GNU sparse member whose map cannot describe a file — a negative size,
    offset or length, an entry past the real size, entries out of order — makes
    the archive ``ArchiveUnreadableError`` on BOTH backends (issue #3802), for the
    restore and the health probe, where both used to restore the member. The bad
    header follows a good member; the live snapshot stays untouched."""

    community, server = new_scope()
    live = {"world/region/r.0.0.mca": healthy_region_bytes()}
    await harness.publish(community, server, live)
    archive = tar_with_an_invalid_sparse_layout(
        layout, after={"server.properties": b"k=v"}
    )
    key = await harness.storage.put_backup(
        community, server, stream_of(gzip.compress(archive), chunk=8192)
    )

    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.restore_backup(community, server, key)
    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.check_backup_health(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == live


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize(
    "archive",
    [
        *(
            pytest.param(
                tar_cut_in_a_sparse_extension_block(
                    cut, after={"server.properties": b"k=v"}
                ),
                id=cut,
            )
            for cut in SPARSE_EXTENSION_CUTS
        ),
        pytest.param(
            gnu_tar_sparse_archive_cut_in_its_extension_block(), id="gnu-tar-archive"
        ),
    ],
)
async def test_archive_that_ends_in_a_sparse_extension_block_is_unreadable(
    harness: StorageHarness, archive: bytes
) -> None:
    """A tar that ends inside an old GNU sparse member's extension block is
    ``ArchiveUnreadableError`` on BOTH backends (issue #3802), for the restore and
    the health probe, not the raw ``IndexError`` ``tarfile`` raises for it; the
    live snapshot stays untouched."""

    community, server = new_scope()
    live = {"world/region/r.0.0.mca": healthy_region_bytes()}
    await harness.publish(community, server, live)
    key = await harness.storage.put_backup(
        community, server, stream_of(gzip.compress(archive), chunk=8192)
    )

    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.restore_backup(community, server, key)
    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.check_backup_health(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == live


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("sparse_format", GNU_SPARSE_FORMATS)
async def test_archive_with_gnu_tar_sparse_members_restores_them_expanded(
    harness: StorageHarness, sparse_format: str
) -> None:
    """The maps GNU tar itself writes stay healthy and restore on both backends
    (issue #3802): a zero-length entry at the real size, and the old header's
    ``(0, 0)`` padding slots."""

    community, server = new_scope()
    archive = tar_with_gnu_tar_sparse_members(sparse_format)
    key = await harness.storage.put_backup(
        community, server, stream_of(gzip.compress(archive), chunk=8192)
    )

    assert (await harness.storage.check_backup_health(community, server, key)).healthy
    await harness.storage.restore_backup(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == SPARSE_FILES


async def _restore_and_health_refuse(harness: StorageHarness, archive: bytes) -> None:
    """Store ``archive`` as a backup over a live world: restore and the health
    probe each raise ``ArchiveUnreadableError``, and the live world stays."""

    community, server = new_scope()
    live = {"world/region/r.0.0.mca": healthy_region_bytes()}
    await harness.publish(community, server, live)
    key = await harness.storage.put_backup(
        community, server, stream_of(archive, chunk=8192)
    )

    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.restore_backup(community, server, key)
    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.check_backup_health(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == live


async def _restore_and_health_accept(
    harness: StorageHarness, archive: bytes, files: dict[str, bytes]
) -> None:
    """Store ``archive`` as a backup: the health probe finds it healthy, and
    restore publishes exactly ``files``."""

    community, server = new_scope()
    key = await harness.storage.put_backup(
        community, server, stream_of(archive, chunk=8192)
    )

    assert (await harness.storage.check_backup_health(community, server, key)).healthy
    await harness.storage.restore_backup(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == files


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("shape", list(TARS_NOT_ENDING_AT_THEIR_MARKER))
async def test_backup_that_does_not_end_at_its_marker_is_unreadable(
    harness: StorageHarness, shape: str
) -> None:
    """A backup whose tar does not end at its end-of-archive marker, or holds
    more than zeros past it, is ``ArchiveUnreadableError`` on BOTH backends, for
    restore and the health probe (issue #3798). Both used to stop at the damage,
    take it for the end, and restore the members before it."""

    archive = gzip.compress(TARS_NOT_ENDING_AT_THEIR_MARKER[shape])

    await _restore_and_health_refuse(harness, archive)


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("shape", list(DAMAGED_GZIP_STREAMS))
async def test_backup_whose_gzip_stream_does_not_end_soundly_is_unreadable(
    harness: StorageHarness, shape: str
) -> None:
    """A backup whose gzip CRC32 or ISIZE does not match, whose trailer is cut,
    or which has bytes after the gzip stream that are not another member, is
    ``ArchiveUnreadableError`` on BOTH backends, for restore and the health
    probe (issue #3798). Restore stopped at the end-of-archive marker and never
    read the trailer, so a flipped stored byte restored as different data."""

    await _restore_and_health_refuse(harness, DAMAGED_GZIP_STREAMS[shape])


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("shape", list(TARS_WHOSE_MEMBER_DATA_RUNS_PAST_IT))
async def test_backup_whose_member_data_runs_past_it_is_unreadable(
    harness: StorageHarness, shape: str
) -> None:
    """A GNU sparse member that takes more data than it stores makes ``tarfile``
    seek back to the next header once its data is read. Restore and the health
    probe refuse that seek, so the backup is ``ArchiveUnreadableError`` on BOTH
    backends (issue #3798), where it restored the member padded with the next
    member's bytes."""

    archive = gzip.compress(TARS_WHOSE_MEMBER_DATA_RUNS_PAST_IT[shape])

    await _restore_and_health_refuse(harness, archive)


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
async def test_backup_whose_reserved_member_data_does_not_read_is_unreadable(
    harness: StorageHarness,
) -> None:
    """Restore and the health probe read a reserved root member's data before
    they leave it out (issue #3798): data that does not read makes the backup
    ``ArchiveUnreadableError`` on BOTH backends, as any member's does."""

    archive = gzip.compress(reserved_member_with_unreadable_data())

    await _restore_and_health_refuse(harness, archive)


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
@pytest.mark.parametrize("split", list(GZIP_MEMBER_SPLITS))
async def test_backup_of_two_gzip_members_restores_whole(
    harness: StorageHarness, split: str
) -> None:
    """A ``tar.gz`` of two gzip members, which gzip reads as one stream and the
    upload gate accepts, is healthy and restores whole on BOTH backends (issue
    #3798). The object backend read only the first member: split at a tar member
    it restored in part, and split inside one it refused."""

    await _restore_and_health_accept(harness, two_gzip_members(split), END_CHECK_FILES)


_GZIP_REFUSED = gzip_shapes.refused(END_CHECK_TAR)
_GZIP_ACCEPTED = gzip_shapes.accepted(END_CHECK_TAR)


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("shape", list(_GZIP_REFUSED))
async def test_backup_whose_gzip_stream_the_gzip_layer_refuses_is_unreadable(
    harness: StorageHarness, shape: str
) -> None:
    """Restore and the health probe give the gzip layer's one verdict on BOTH
    backends (issues #3835, #3847): more than 10,000 gzip members, a non-zero
    byte between or after them, and a member header whose CRC does not match or
    that sets a reserved flag bit are ``ArchiveUnreadableError``. The object
    backend's probe refused the two header shapes while restore took them."""

    await _restore_and_health_refuse(harness, _GZIP_REFUSED[shape])


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
@pytest.mark.parametrize("shape", list(_GZIP_ACCEPTED))
async def test_backup_whose_gzip_stream_the_gzip_layer_accepts_restores(
    harness: StorageHarness, shape: str
) -> None:
    """10,000 gzip members, zero padding between and after them, and a member
    header CRC that matches are healthy and restore whole on BOTH backends
    (issues #3835, #3847)."""

    await _restore_and_health_accept(harness, _GZIP_ACCEPTED[shape], END_CHECK_FILES)


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
@pytest.mark.parametrize(
    "produce",
    [
        pytest.param(
            lambda tmp: gnu_tar(tmp, "-z"), id="gnu-tar-z", marks=needs_gnu_tar
        ),
        pytest.param(
            lambda tmp: gnu_tar(tmp, "-z", "-b", "1"),
            id="gnu-tar-z-b1",
            marks=needs_gnu_tar,
        ),
        pytest.param(
            lambda tmp: gnu_tar(tmp, "-z", "--format=posix"),
            id="gnu-tar-z-posix",
            marks=needs_gnu_tar,
        ),
        pytest.param(
            lambda tmp: pigz(gnu_tar(tmp)),
            id="gnu-tar-pigz",
            marks=[needs_gnu_tar, needs_pigz],
        ),
        pytest.param(lambda _tmp: gzip.compress(END_CHECK_TAR), id="hand-written"),
        pytest.param(
            lambda _tmp: gzip.compress(tar_bytes(END_CHECK_FILES)), id="tarfile"
        ),
    ],
)
async def test_backup_from_each_producer_is_healthy_and_restores(
    harness: StorageHarness,
    produce: Callable[[Path], bytes],
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """The archives the producers write stay healthy and restorable on BOTH
    backends now that the walk must end at the end-of-archive marker and the
    gzip stream must end soundly (issue #3798): GNU tar with its record padding
    and its directory members, pigz, Python's ``tarfile`` and a tar with no
    record padding. The backup writers' own archives are the round trips
    above."""

    archive = produce(tmp_path_factory.mktemp("producer"))

    await _restore_and_health_accept(harness, archive, END_CHECK_FILES)


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("limit", HEADER_LIMITS)
async def test_backup_over_a_header_limit_is_unreadable(
    harness: StorageHarness, limit: str
) -> None:
    """Restore and the health probe hold a backup's walk to header limits (issue
    #3859), on BOTH backends: 2 MiB of extended headers before a member, a
    member of 33 PAX records, and more PAX values than 8 Mi characters plus
    16 Ki a member are each ``ArchiveUnreadableError``. Neither backup writer
    writes such a member, and the upload gate refuses each (issue #3810)."""

    await _restore_and_health_refuse(
        harness, gzip.compress(over_a_header_limit_tar(limit))
    )


# 20 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(20 * 10 + 30)
async def test_backup_within_the_storage_header_limits_is_healthy_and_restores(
    harness: StorageHarness,
) -> None:
    """The storage walks allow 16 Ki characters a member more than the upload
    gates' 8 Mi (issue #3859): restore and the health probe have no entry cap,
    and a backup the platform writes holds a member for every file of the
    working set. A backup past 8 Mi but within that is healthy and restores on
    BOTH backends."""

    await _restore_and_health_accept(
        harness,
        gzip.compress(within_the_storage_header_limits_tar()),
        WITHIN_THE_STORAGE_HEADER_LIMITS_FILES,
    )


def _files_levels_deep(levels: int) -> dict[str, bytes]:
    """One file ``levels`` path components deep, and no directory members."""

    return {"/".join(["d"] * (levels - 1) + ["f"]): b"deep"}


async def test_a_member_1100_levels_deep_is_published_and_packed_again(
    harness: StorageHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file 1,100 levels deep is published on BOTH backends (issue #3859), and
    the working set it leaves is hydrated, backed up and pruned: the server can
    start, be backed up and be deleted. The fs adapter creates a member's
    directories and packs a working set one level at a time; ``Path.mkdir`` and
    ``tarfile.add`` recursed once a level and raised ``RecursionError``. Its
    path is past the member-name rule's 847 bytes, so restore and the health
    probe refuse a backup of it (issue #4278), and it is published as a
    snapshot, with a member for each directory as a pack writes it. The
    snapshot ingest refuses a member the rule refuses (issues #4607, #3975), so
    the ingest's rule is lifted here: a store written before that refusal can
    hold such a tree."""

    # The fs publish syncs each of the 1,100 directories, which this does not
    # pin, and which would hold a gate under I/O load (issue #3651).
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    files = _files_levels_deep(1100)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for level in range(1, 1100):
            directory = tarfile.TarInfo("/".join(["d"] * level))
            directory.type = tarfile.DIRTYPE
            tar.addfile(directory)
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    community, server = new_scope()
    handle = await harness.storage.begin_snapshot(community, server)
    with ingest_member_name_rule_lifted():
        await harness.storage.write_snapshot(
            handle, stream_of(buf.getvalue(), chunk=1 << 20)
        )
    await harness.storage.commit_snapshot(handle)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == files
    backup = await harness.storage.create_backup_from_current(community, server)
    blob = await drain(harness.storage.open_backup(community, server, backup))
    assert read_tar(blob) == files
    await harness.storage.prune_to_final_snapshot(community, server)


async def test_a_backup_written_of_a_deep_working_set_restores(
    harness: StorageHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup the platform writes of a working set as deep as the member-name
    rule allows, a file below 128 directory levels, restores on BOTH backends
    (issue #3859), and the working set is hydrated again. Restore and the health
    probe refuse a deeper one (issue #3975)."""

    monkeypatch.setattr(os, "fsync", lambda fd: None)  # as above
    files = _files_levels_deep(MAX_DIRECTORY_DEPTH + 1)
    community, server = new_scope()
    key = await harness.storage.put_backup(
        community, server, stream_of(gzip.compress(tar_bytes(files)))
    )
    await harness.storage.restore_backup(community, server, key)
    backup = await harness.storage.create_backup_from_current(community, server)

    await harness.storage.restore_backup(community, server, backup)
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == files
    await harness.storage.prune_to_final_snapshot(community, server)


# Each a chain of 500 extended headers of one kind before a member.
_HEADER_CHAINS = archive_cap_shapes.EXTENDED_HEADER_CHAINS


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("build", _HEADER_CHAINS)
async def test_backup_with_a_chain_of_extended_headers_is_unreadable(
    harness: StorageHarness, build: Callable[[], bytes]
) -> None:
    """``tarfile`` reads extended headers recursively, so a chain of a few
    hundred before one member raises ``RecursionError``. Restore and the health
    probe report it as ``ArchiveUnreadableError`` on BOTH backends (issue
    #3859), not as a raw error."""

    await _restore_and_health_refuse(harness, build())


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
async def test_backup_whose_sparse_member_follows_global_records_is_unreadable(
    harness: StorageHarness,
) -> None:
    """Each member counts as holding the global PAX records (issue #3859), on
    BOTH backends: ``tarfile`` keeps them in ``TarFile.pax_headers`` but never
    copies them into an old-GNU sparse member's own, so 60,000 of them before
    one are past the 32 PAX records a member may hold."""

    await _restore_and_health_refuse(
        harness, archive_cap_shapes.global_records_before_a_sparse_member()
    )


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(
            functools.partial(archive_cap_shapes.pax_data, 32 * archive_cap_shapes.MIB),
            id="pax-data",
        ),
        pytest.param(
            functools.partial(
                archive_cap_shapes.gnu_longname_data, 32 * archive_cap_shapes.MIB
            ),
            id="gnu-longname",
        ),
    ],
)
async def test_a_headers_only_bomb_is_unreadable_in_bounded_memory(
    harness: StorageHarness, build: Callable[[], bytes]
) -> None:
    """32 MiB of extended-header data before one member, a 143 KiB body, is
    ``ArchiveUnreadableError`` at restore and at the health probe on BOTH
    backends (issue #3859), once the walk has read 1 MiB of headers between two
    members. ``tarfile`` holds extended-header data whole, at several times its
    size, so without that budget each read held over 100 MiB."""

    community, server = new_scope()
    key = await harness.storage.put_backup(
        community, server, stream_of(build(), chunk=8192)
    )

    for read in (harness.storage.restore_backup, harness.storage.check_backup_health):
        tracemalloc.start()
        try:
            with pytest.raises(ArchiveUnreadableError):
                await read(community, server, key)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < 16 * archive_cap_shapes.MIB


def _named_past_the_name_limit(files: dict[str, bytes], *, world: bool) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        if world:
            info = tarfile.TarInfo("world")
            info.type = tarfile.DIRTYPE
            tar.addfile(info)
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.mark.parametrize("world", [False, True], ids=["file", "after-its-directory"])
async def test_a_member_named_past_the_name_limit_is_unreadable_on_both_backends(
    backend: str, tmp_path: Path, world: bool
) -> None:
    """A name component of 300 bytes is past the member-name rule's 255, Linux's
    ``NAME_MAX``. Restore and the health check refuse the backup on both
    backends as ``ArchiveUnreadableError`` naming the cause, and the live world
    stays (issue #3975). The fs store cannot hold it, and refused it as a raw
    ``OSError`` (ENAMETOOLONG) before issue #3931. The object store holds it as a
    key, and restored it, but the Worker cannot snapshot it."""

    harness = build_harness(backend, tmp_path)
    files = {f"world/{'n' * 300}.dat": b"long"}
    archive = _named_past_the_name_limit(files, world=world)

    community, server = new_scope()
    live = {"world/region/r.0.0.mca": healthy_region_bytes()}
    await harness.publish(community, server, live)
    key = await harness.storage.put_backup(community, server, stream_of(archive))
    too_long = "has a name longer than 255 bytes"
    with pytest.raises(ArchiveUnreadableError, match=too_long):
        await harness.storage.restore_backup(community, server, key)
    with pytest.raises(ArchiveUnreadableError, match=too_long):
        await harness.storage.check_backup_health(community, server, key)
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == live


# What a storage walk of 2,000 members of 15 KiB headers may hold at its peak
# (issue #3931): a walk that kept them would hold 30 MiB of them. Whatever the
# member count, the object backend reads a file member 8 MiB at a time, and its
# health probe decompresses 8 MiB at a time, which peaks at 16 MiB.
_ONE_MEMBER_AT_A_TIME = 24 * archive_cap_shapes.MIB


def _traced_peak() -> int:
    _, peak = tracemalloc.get_traced_memory()
    return peak


async def test_restore_and_the_health_check_keep_no_member_they_walked_past(
    harness: StorageHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``tarfile`` keeps every member it reads, with its PAX records, unless it
    is opened not to (issue #3931): a walk's memory grew with the member count,
    whatever the header limits. 2,000 members holding 30 MiB of PAX comments are
    restored and checked on BOTH backends holding one member at a time."""

    # The fs publish syncs each of the 2,000 directories, which this does not
    # pin (issue #3651).
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    community, server = new_scope()
    key = await harness.storage.put_backup(
        community,
        server,
        stream_of(archive_cap_shapes.commented_directories(2000), chunk=64 * 1024),
    )

    for read in (harness.storage.restore_backup, harness.storage.check_backup_health):
        tracemalloc.start()
        try:
            await read(community, server, key)
            peak = _traced_peak()
        finally:
            tracemalloc.stop()
        assert peak < _ONE_MEMBER_AT_A_TIME


async def test_the_snapshot_ingest_keeps_no_member_it_walked_past(
    harness: StorageHarness,
) -> None:
    """The snapshot ingest holds one member at a time too (issue #3931), on BOTH
    backends: 2,000 members holding 30 MiB of PAX comments."""

    community, server = new_scope()
    body = gzip.decompress(archive_cap_shapes.commented_directories(2000))
    handle = await harness.storage.begin_snapshot(community, server)

    tracemalloc.start()
    try:
        await harness.storage.write_snapshot(handle, stream_of(body, chunk=64 * 1024))
        peak = _traced_peak()
    finally:
        tracemalloc.stop()
    await harness.storage.abort_snapshot(handle)

    assert peak < _ONE_MEMBER_AT_A_TIME


# One member per shape the single archive member rule decides (issue #3550): a
# backup restores only regular files and directories at relative, ``..``-free,
# canonical names (no empty or ``.`` segment once the one leading ``./`` tar root
# prefix is stripped, issue #3574), on both backends, for restore and the health
# probe alike.
_CLEAN_MEMBERS = {"server.properties": b"k=v", "world/level.dat": b"world"}
_ODD_MEMBERS: dict[str, tuple[str, bytes, str]] = {
    # shape: (member name, tar type, link target)
    "hard_link": ("world/linked.dat", tarfile.LNKTYPE, "world/level.dat"),
    "symlink": ("world/linked.dat", tarfile.SYMTYPE, "level.dat"),
    "fifo": ("world/pipe", tarfile.FIFOTYPE, ""),
    "absolute": ("/world/extra.dat", tarfile.REGTYPE, ""),
    "in_tree_dotdot": ("world/../extra.dat", tarfile.REGTYPE, ""),
    "in_tree_dotdot_dir": ("world/../plugins", tarfile.DIRTYPE, ""),
    "escaping_dotdot": ("../escape.txt", tarfile.REGTYPE, ""),
    "empty_segment": ("world//level.dat", tarfile.REGTYPE, ""),
    "empty_segment_dir": ("world//plugins", tarfile.DIRTYPE, ""),
    "dot_segment": ("world/./level.dat", tarfile.REGTYPE, ""),
    "dot_after_root_prefix": ("././extra.dat", tarfile.REGTYPE, ""),
    "empty_after_root_prefix": (".//extra.dat", tarfile.REGTYPE, ""),
    # One byte past the member-name rule's path cap (issue #4278): no object key
    # of 1024 bytes holds it below a restore's staging prefix.
    "path_past_the_cap": (
        "/".join(["p" * 200] * 4 + ["p" * 44]),
        tarfile.REGTYPE,
        "",
    ),
    # A file below 129 directory levels, past the rule's depth (issue #3975): no
    # hydrate takes it. The rule's component bound has its own test, above.
    "deeper_than_128_levels": ("/".join(["d"] * 129 + ["f"]), tarfile.REGTYPE, ""),
}


def _member_rule_targz(shape: str) -> bytes:
    """The clean world, plus the ``shape`` member unless the shape is ``clean``."""

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        # The trailing ``/`` a directory member carries as tar emits it (the
        # Worker's pack included) is canonical (issue #3574).
        world = tarfile.TarInfo("world/")
        world.type = tarfile.DIRTYPE
        tar.addfile(world)
        for name, data in _CLEAN_MEMBERS.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        if shape != "clean":
            name, kind, target = _ODD_MEMBERS[shape]
            info = tarfile.TarInfo(name)
            info.type = kind
            info.linkname = target
            body = b"odd" if kind == tarfile.REGTYPE else b""
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def _dot_rooted_tar(*, gz: bool) -> bytes:
    """The clean world as ``tar -C dir -cf - .`` writes it (issue #3574): a ``./``
    root directory entry, then every member under the ``./`` root prefix."""

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz" if gz else "w") as tar:
        for dir_name in ("./", "./world/"):
            info = tarfile.TarInfo(dir_name)
            info.type = tarfile.DIRTYPE
            tar.addfile(info)
        for name, data in _CLEAN_MEMBERS.items():
            info = tarfile.TarInfo("./" + name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
async def test_a_dot_rooted_backup_restores_on_both_backends(
    harness: StorageHarness,
) -> None:
    """An operator's ``tar -C dir .`` backup is healthy and restores its content
    on both backends (issue #3574): the one leading ``./`` is the tar root prefix,
    and the ``./`` root entry is the root directory itself."""

    community, server = new_scope()
    key = await harness.storage.put_backup(
        community, server, stream_of(_dot_rooted_tar(gz=True))
    )

    assert (await harness.storage.check_backup_health(community, server, key)).healthy
    await harness.storage.restore_backup(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == _CLEAN_MEMBERS


async def test_snapshot_ingest_takes_a_dot_rooted_tar_on_both_backends(
    harness: StorageHarness,
) -> None:
    """Snapshot ingest takes the same ``./``-rooted shape, storing each member at
    its name without the prefix (issue #3574)."""

    community, server = new_scope()
    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, stream_of(_dot_rooted_tar(gz=False)))
    await harness.storage.commit_snapshot(handle)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == _CLEAN_MEMBERS


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("shape", list(_ODD_MEMBERS))
async def test_archive_member_rule_refuses_the_same_members_on_both_backends(
    harness: StorageHarness, shape: str, force: bool
) -> None:
    """A link, special, absolute or ``..`` member, or one past the path cap (issue
    #4278), makes the archive ``ArchiveUnreadableError`` on BOTH backends (issue
    #3550), for the restore —
    ``force`` or not, the live snapshot untouched — and for the health probe."""

    community, server = new_scope()
    live = {"world/region/r.0.0.mca": healthy_region_bytes()}
    await harness.publish(community, server, live)
    key = await harness.storage.put_backup(
        community, server, stream_of(_member_rule_targz(shape))
    )

    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.restore_backup(community, server, key, force=force)
    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.check_backup_health(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == live


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
async def test_archive_member_rule_admits_the_clean_control_on_both_backends(
    harness: StorageHarness,
) -> None:
    """The control archive of plain files and a directory (issue #3550) is
    healthy and restores as-is on both backends."""

    community, server = new_scope()
    key = await harness.storage.put_backup(
        community, server, stream_of(_member_rule_targz("clean"))
    )

    assert (await harness.storage.check_backup_health(community, server, key)).healthy
    await harness.storage.restore_backup(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == _CLEAN_MEMBERS


# The largest server.properties the Worker reads at start (issue #5065).
_PROPERTIES_CAP = 4 * 1024 * 1024


def _properties_targz(size: int) -> bytes:
    """A backup of one root ``server.properties`` of ``size`` bytes."""

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("server.properties")
        info.size = size
        tar.addfile(info, io.BytesIO(b"#" * size))
    return buf.getvalue()


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
async def test_a_root_server_properties_past_4_mib_is_refused_on_both_backends(
    harness: StorageHarness,
) -> None:
    """A backup whose root ``server.properties`` is one byte past 4 MiB is
    ``ArchiveUnreadableError`` at restore and in the health probe, the live
    snapshot untouched; one of exactly 4 MiB restores (issue #5065)."""

    community, server = new_scope()
    live = {"world/region/r.0.0.mca": healthy_region_bytes()}
    await harness.publish(community, server, live)
    over = await harness.storage.put_backup(
        community, server, stream_of(_properties_targz(_PROPERTIES_CAP + 1))
    )
    at_cap = await harness.storage.put_backup(
        community, server, stream_of(_properties_targz(_PROPERTIES_CAP))
    )

    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.restore_backup(community, server, over)
    with pytest.raises(ArchiveUnreadableError):
        await harness.storage.check_backup_health(community, server, over)
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == live

    await harness.storage.restore_backup(community, server, at_cap)
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"server.properties": b"#" * _PROPERTIES_CAP}


def _nul_named_targz() -> bytes:
    """One file member whose name carries a NUL (issue #4387), in a PAX ``path``
    record. Only a PAX record can carry one, ``path`` or ``GNU.sparse.name``: a
    ustar name field ends at its first NUL."""

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("world/a")
        info.pax_headers = {"path": "world/a\x00b.dat"}
        info.size = len(b"nul")
        tar.addfile(info, io.BytesIO(b"nul"))
    return buf.getvalue()


async def test_archive_member_rule_refuses_a_nul_in_a_name_on_both_backends(
    harness: StorageHarness,
) -> None:
    """A member whose name carries a NUL makes the archive
    ``ArchiveUnreadableError`` naming the cause on BOTH backends, for the restore
    and the health probe, and the live world stays (issue #4387). No file system
    holds such a name: fs raised the OS call's raw ``ValueError``, and object
    restored it."""

    community, server = new_scope()
    live = {"world/region/r.0.0.mca": healthy_region_bytes()}
    await harness.publish(community, server, live)
    key = await harness.storage.put_backup(
        community, server, stream_of(_nul_named_targz())
    )

    with pytest.raises(ArchiveUnreadableError, match="has a NUL character"):
        await harness.storage.restore_backup(community, server, key)
    with pytest.raises(ArchiveUnreadableError, match="has a NUL character"):
        await harness.storage.check_backup_health(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == live


# An archive that names one path both as a file and as a directory, in each order
# (issue #3989). fs raised the later member's raw OSError, and object restored
# both keys or the later one.
_NAMED_BOTH_WAYS = {
    "file-then-below": (("a", tarfile.REGTYPE), ("a/b", tarfile.REGTYPE)),
    "file-then-directory": (("a", tarfile.REGTYPE), ("a", tarfile.DIRTYPE)),
    "below-then-file": (("a/b", tarfile.REGTYPE), ("a", tarfile.REGTYPE)),
    "directory-then-file": (("a", tarfile.DIRTYPE), ("a", tarfile.REGTYPE)),
}


def _named_both_ways_targz(order: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, kind in _NAMED_BOTH_WAYS[order]:
            info = tarfile.TarInfo(name)
            info.type = kind
            body = b"x" if kind == tarfile.REGTYPE else b""
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return buf.getvalue()


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("order", list(_NAMED_BOTH_WAYS))
async def test_restore_refuses_a_path_named_both_as_a_file_and_a_directory(
    harness: StorageHarness, order: str
) -> None:
    """Restore raises ``ArchiveUnreadableError`` naming the cause on BOTH
    backends, and the live world stays (issue #3989)."""

    community, server = new_scope()
    live = {"world/region/r.0.0.mca": healthy_region_bytes()}
    await harness.publish(community, server, live)
    key = await harness.storage.put_backup(
        community, server, stream_of(_named_both_ways_targz(order))
    )

    with pytest.raises(
        ArchiveUnreadableError, match="is named both as a file and as a directory"
    ):
        await harness.storage.restore_backup(community, server, key)

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == live


@pytest.mark.parametrize("order", list(_NAMED_BOTH_WAYS))
async def test_the_health_check_finds_a_path_named_both_as_a_file_and_a_directory(
    harness: StorageHarness, order: str
) -> None:
    """The health probe raises ``ArchiveUnreadableError`` naming the cause on
    BOTH backends, as restore does (issue #3989)."""

    community, server = new_scope()
    key = await harness.storage.put_backup(
        community, server, stream_of(_named_both_ways_targz(order))
    )

    with pytest.raises(
        ArchiveUnreadableError, match="is named both as a file and as a directory"
    ):
        await harness.storage.check_backup_health(community, server, key)


async def test_delete_backup_is_idempotent(harness: StorageHarness) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"x"})
    key = await harness.storage.create_backup_from_current(community, server)

    await harness.storage.delete_backup(community, server, key)
    assert key not in await harness.storage.list_backups(community, server)
    await harness.storage.delete_backup(community, server, key)  # no raise


async def test_list_backup_entries_gives_each_archive_its_store_time(
    harness: StorageHarness,
) -> None:
    """The row-less archive reclaim (issue #4106) ages each archive by the time
    the store gives it: the file's mtime on fs, ``LastModified`` on the object
    backend."""

    community, server = new_scope()
    assert await harness.storage.list_backup_entries(community, server) == []
    await harness.publish(community, server, {"f": b"x"})
    # A filesystem stamps with a coarser clock than ``now`` reads.
    before = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
    key = await harness.storage.create_backup_from_current(community, server)
    after = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=1)

    entries = await harness.storage.list_backup_entries(community, server)

    assert [entry.key for entry in entries] == [key]
    assert before <= entries[0].modified_at <= after


# --- prune to final snapshot (DeleteServer reclaim, issue #777) -------------


# 13 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(13 * 10 + 30)
async def test_prune_drops_working_set_but_keeps_backups(
    harness: StorageHarness,
) -> None:
    # After the prune the working set is gone (hydrate / create now 404), but the
    # existing backup archives are left untouched for the caller to prune.
    community, server = new_scope()
    await harness.publish(community, server, {"world/level.dat": b"w"})
    key = await harness.storage.create_backup_from_current(community, server)

    await harness.storage.prune_to_final_snapshot(community, server)

    with pytest.raises(NotFoundError):
        await drain(harness.storage.open_hydrate_source(community, server))
    with pytest.raises(NotFoundError):
        await harness.storage.create_backup_from_current(community, server)
    assert await harness.storage.list_backups(community, server) == [key]


async def test_prune_without_published_snapshot_advances_generation(
    harness: StorageHarness,
) -> None:
    # Issue #3439: a never-published store has nothing to pack, but the prune still
    # advances the generation so a first upload whose guard read 0 fails its commit
    # re-check. A retried delete advances it again: never lowered, never a raise.
    community, server = new_scope()
    await harness.storage.prune_to_final_snapshot(community, server)
    with pytest.raises(NotFoundError):
        await drain(harness.storage.open_hydrate_source(community, server))
    assert await harness.storage.current_generation(community, server) == 1
    assert await harness.storage.current_publisher(community, server) is None

    await harness.storage.prune_to_final_snapshot(community, server)
    assert await harness.storage.current_generation(community, server) == 2


# 22 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(22 * 10 + 30)
async def test_prune_after_restore_still_drops_working_set(
    harness: StorageHarness,
) -> None:
    # A restore now bumps the generation (issue #873). Prune keys off the ``current``
    # pointer (not the generation value) and unconditionally drops the marker, so a
    # restore-bumped generation must not break the prune-to-final reclaim (#825/#777):
    # the working set is still collapsed and the backup is retained.
    community, server = new_scope()
    await harness.publish(community, server, {"world/level.dat": b"w"})
    key = await harness.storage.create_backup_from_current(community, server)
    await harness.storage.restore_backup(community, server, key)

    await harness.storage.prune_to_final_snapshot(community, server)

    with pytest.raises(NotFoundError):
        await drain(harness.storage.open_hydrate_source(community, server))
    assert await harness.storage.list_backups(community, server) == [key]


# 11 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(11 * 10 + 30)
async def test_prune_packs_a_final_archive_past_the_cap(
    backend: str, tmp_path: Path
) -> None:
    """The final archive is not held to the backup cap (issue #3859), on BOTH
    backends: nothing restores or uploads ``final.tar.gz`` again, and refusing it
    would block the server's delete. A working set whose tar is past the cap is
    still packed, and the working set is dropped."""

    harness = build_harness(backend, tmp_path, max_restore_bytes=16 * 1024)
    community, server = new_scope()
    await harness.publish(community, server, {"world/level.dat": bytes(32 * 1024)})

    await harness.storage.prune_to_final_snapshot(community, server)

    with pytest.raises(NotFoundError):
        await drain(harness.storage.open_hydrate_source(community, server))


# --- backup transfer: open / put / size (Section 3.3, issue #281) -----------


# 20 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(20 * 10 + 30)
async def test_open_backup_streams_native_archive_round_trips_via_put(
    harness: StorageHarness,
) -> None:
    """Download (open) then re-upload (put) yields a restorable backup: the bytes
    stream out and back in verbatim, no recompression."""

    community, server = new_scope()
    original = {"server.properties": b"k=v", "world/level.dat": b"world"}
    await harness.publish(community, server, original)
    key = await harness.storage.create_backup_from_current(community, server)

    archive = await drain(harness.storage.open_backup(community, server, key))

    # Upload the same archive bytes to a DIFFERENT server, then restore it.
    other_community, other_server = new_scope()
    new_key = await harness.storage.put_backup(
        other_community, other_server, stream_of(archive)
    )
    assert new_key in await harness.storage.list_backups(other_community, other_server)
    await harness.storage.restore_backup(other_community, other_server, new_key)

    blob = await drain(
        harness.storage.open_hydrate_source(other_community, other_server)
    )
    assert read_tar(blob) == original


async def test_open_unknown_backup_is_not_found(harness: StorageHarness) -> None:
    community, server = new_scope()
    with pytest.raises(NotFoundError):
        await drain(harness.storage.open_backup(community, server, BackupKey("nope")))


async def test_backup_deleted_after_open_is_not_found(
    harness: StorageHarness,
) -> None:
    """A delete landing after ``open_backup`` surfaces as NotFoundError (#2341).

    The stream is opened while the archive exists and read after it is gone —
    the window an unlucky concurrent delete lands in. The Port's own miss error
    is what the adapter seam translates, so a backend-native miss
    (``FileNotFoundError``, a store 404) must never escape as itself.
    """

    community, server = new_scope()
    await harness.publish(community, server, {"f": b"x"})
    key = await harness.storage.create_backup_from_current(community, server)

    stream = harness.storage.open_backup(community, server, key)
    await harness.storage.delete_backup(community, server, key)

    with pytest.raises(NotFoundError):
        await drain(stream)


async def test_ranged_open_backup_matches_a_slice_of_the_full_stream(
    harness: StorageHarness,
) -> None:
    """A ranged read yields exactly the bytes slicing the full stream would.

    The download edge resumes an interrupted transfer with ``Range`` (issue
    #2372), which must be a real ranged read on the backend — not a prefix
    discarded off the full stream. Every boundary is pinned: the first byte, the
    last byte, a single-byte range, and a range ending exactly at EOF.
    """

    community, server = new_scope()
    await harness.publish(community, server, {"world/level.dat": b"w" * 4096})
    key = await harness.storage.create_backup_from_current(community, server)

    full = await drain(harness.storage.open_backup(community, server, key))
    last = len(full) - 1
    for start, end in [
        (0, 0),
        (0, last),
        (1, 1),
        (5, 19),
        (last, last),
        (last - 9, last),
        (len(full) // 2, last),
    ]:
        chunk = await drain(
            harness.storage.open_backup(community, server, key, byte_range=(start, end))
        )
        assert chunk == full[start : end + 1], f"range {start}-{end}"


async def test_ranged_open_of_an_unknown_backup_is_not_found(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    with pytest.raises(NotFoundError):
        await drain(
            harness.storage.open_backup(
                community, server, BackupKey("nope"), byte_range=(0, 0)
            )
        )


async def test_backup_size_reports_archive_byte_count(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"x"})
    key = await harness.storage.create_backup_from_current(community, server)

    archive = await drain(harness.storage.open_backup(community, server, key))
    assert await harness.storage.backup_size(community, server, key) == len(archive)


async def test_backup_size_unknown_is_not_found(harness: StorageHarness) -> None:
    community, server = new_scope()
    with pytest.raises(NotFoundError):
        await harness.storage.backup_size(community, server, BackupKey("nope"))


# --- file read / edit + version retention (Sections 3.4, 3.5, 5) -----------


async def test_read_file_returns_published_content(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"server.properties": b"motd=hello"})
    assert (
        await harness.storage.read_file(community, server, RelPath("server.properties"))
        == b"motd=hello"
    )


async def test_read_missing_file_is_not_found(harness: StorageHarness) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"x"})
    with pytest.raises(NotFoundError):
        await harness.storage.read_file(community, server, RelPath("missing.txt"))


async def test_open_file_stream_round_trips_content(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"server.properties": b"motd=hello"})
    blob = await drain(
        harness.storage.open_file_stream(
            community, server, RelPath("server.properties")
        )
    )
    assert blob == b"motd=hello"


async def test_open_file_stream_missing_is_not_found(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"x"})
    with pytest.raises(NotFoundError):
        await drain(
            harness.storage.open_file_stream(community, server, RelPath("missing.txt"))
        )


async def test_open_file_stream_on_a_directory_is_not_found(
    harness: StorageHarness,
) -> None:
    """A path that names no readable FILE is a miss, directories included."""

    community, server = new_scope()
    await harness.publish(community, server, {"world/level.dat": b"x"})
    with pytest.raises(NotFoundError):
        await drain(
            harness.storage.open_file_stream(community, server, RelPath("world"))
        )


async def test_open_file_stream_through_a_file_is_not_found(
    harness: StorageHarness,
) -> None:
    """A path whose parent is itself a file is a miss, not a backend-native error."""

    community, server = new_scope()
    await harness.publish(community, server, {"eula.txt": b"x"})
    with pytest.raises(NotFoundError):
        await drain(
            harness.storage.open_file_stream(
                community, server, RelPath("eula.txt/nope")
            )
        )


async def test_open_file_stream_before_any_publish_is_not_found(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    with pytest.raises(NotFoundError):
        await drain(
            harness.storage.open_file_stream(community, server, RelPath("eula.txt"))
        )


async def test_open_file_stream_is_chunked_for_a_multi_chunk_file(
    harness: StorageHarness,
) -> None:
    """A file larger than the egress chunk surfaces as multiple bounded yields,
    never one whole-file buffer (the bounded-memory contract, issue #265)."""

    community, server = new_scope()
    payload = b"y" * (3 * 1024 * 1024 + 17)  # larger than the fs/object egress chunk
    # A non-region name: the multi-chunk egress under test is file-type-agnostic,
    # and a ``.mca`` here would trip the fs publish integrity gate (#739).
    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(
        handle, tar_stream({"world/region.dat": payload}, chunk=1024 * 1024)
    )
    await harness.storage.commit_snapshot(handle)

    chunks = [
        chunk
        async for chunk in harness.storage.open_file_stream(
            community, server, RelPath("world/region.dat")
        )
    ]
    assert len(chunks) > 1  # incremental, not one buffered blob
    assert b"".join(chunks) == payload


async def test_list_dir_lists_entries(harness: StorageHarness) -> None:
    community, server = new_scope()
    await harness.publish(
        community, server, {"world/level.dat": b"abc", "server.properties": b"k=v"}
    )
    entries = await harness.storage.list_dir(community, server, RelPath("."))
    names = {(e.name, e.is_dir) for e in entries}
    assert ("world", True) in names
    assert ("server.properties", False) in names
    props = next(e for e in entries if e.name == "server.properties")
    assert props.size == 3


async def test_list_dir_on_a_file_path_is_not_found(harness: StorageHarness) -> None:
    """Listing a path that names a FILE is the Port's miss, on both backends.

    Pinned because the fs adapter reaches this answer through the failure of the
    listing itself rather than an ``is_dir`` pre-check (issue #2394), and that must
    not shift what a non-directory listing reports relative to the object backend.
    """

    community, server = new_scope()
    await harness.publish(community, server, {"server.properties": b"k=v"})

    with pytest.raises(NotFoundError):
        await harness.storage.list_dir(community, server, RelPath("server.properties"))


async def test_path_exists_answers_for_a_file_a_dir_and_a_free_name(
    harness: StorageHarness,
) -> None:
    """The occupied-name question, answered the same way by both backends (#2426).

    A rename's never-clobber pre-check asks it, so a free name and a taken one
    must be told apart identically whatever the store is; what makes a name taken
    beyond a plain file or directory (a symlink dirent) is per-backend and pinned
    with the fs specifics.
    """

    community, server = new_scope()
    await harness.publish(
        community, server, {"world/level.dat": b"abc", "server.properties": b"k=v"}
    )

    assert await harness.storage.path_exists(community, server, RelPath("."))
    assert await harness.storage.path_exists(
        community, server, RelPath("server.properties")
    )
    assert await harness.storage.path_exists(community, server, RelPath("world"))
    assert await harness.storage.path_exists(
        community, server, RelPath("world/level.dat")
    )
    assert not await harness.storage.path_exists(community, server, RelPath("free"))
    assert not await harness.storage.path_exists(
        community, server, RelPath("world/free")
    )
    assert not await harness.storage.path_exists(
        community, server, RelPath("server.properties/below")
    )


async def test_path_exists_is_false_rather_than_an_error_for_an_unnameable_path(
    harness: StorageHarness,
) -> None:
    """An over-long component cannot name anything, so it is free, not a failure.

    The same rule the read paths settled on (issue #2394): a client-supplied path
    the backend cannot even name must not reach the edge as a 500.
    """

    community, server = new_scope()
    await harness.publish(community, server, {"server.properties": b"k=v"})

    assert not await harness.storage.path_exists(community, server, RelPath("x" * 300))


async def test_path_exists_before_any_publish_is_false(
    harness: StorageHarness,
) -> None:
    """A server with no working set holds nothing, so no name is taken (#205)."""

    community, server = new_scope()

    assert not await harness.storage.path_exists(community, server, RelPath("anything"))


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
async def test_write_file_overwrites_and_retains_prior_version(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"cfg": b"v1"})

    await harness.storage.write_file(community, server, RelPath("cfg"), b"v2")
    assert await harness.storage.read_file(community, server, RelPath("cfg")) == b"v2"

    versions = await harness.storage.list_file_versions(
        community, server, RelPath("cfg")
    )
    assert len(versions) == 1
    assert (
        await harness.storage.read_file_version(
            community, server, RelPath("cfg"), versions[0].version_id
        )
        == b"v1"
    )


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
@pytest.mark.parametrize("published", [True, False], ids=["published", "unpublished"])
async def test_write_file_writes_a_file_read_to_its_end(
    harness: StorageHarness, published: bool
) -> None:
    """A binary file is written as its bytes are, read from where it stands to its
    end (issue #3365): an upload hands over the part its request spooled. It is
    past one 8 MiB part, so the object backend uploads it in parts. A write on a
    server never published publishes the first version, and retains none."""

    community, server = new_scope()
    if published:
        await harness.publish(community, server, {"mods/a.jar": b"v1"})
    data = os.urandom(9 * 1024 * 1024)
    with tempfile.TemporaryFile() as spool:
        spool.write(b"skipped" + data)
        spool.seek(len(b"skipped"))
        await harness.storage.write_file(
            community, server, RelPath("mods/a.jar"), spool
        )

    assert (
        await harness.storage.read_file(community, server, RelPath("mods/a.jar"))
        == data
    )
    versions = await harness.storage.list_file_versions(
        community, server, RelPath("mods/a.jar")
    )
    assert len(versions) == (1 if published else 0)


class _PausingSource(io.BytesIO):
    """A file whose second read signals ``paused``, then waits for ``resume``.

    Both backends read a binary file on a worker thread, a chunk at a time, so
    the write is held mid-copy whatever size each read asks for.
    """

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.paused = threading.Event()
        self.resume = threading.Event()
        self._reads = 0

    def read(self, size: int | None = -1, /) -> bytes:
        self._reads += 1
        if self._reads == 2:
            self.paused.set()
            self.resume.wait()
        return super().read(size)


# 11 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(11 * 10 + 30)
async def test_a_write_in_progress_lists_only_the_names_held_before(
    harness: StorageHarness,
) -> None:
    """While a write is still reading its source, the target's directory lists
    the names it held before (issue #3989), through the listing and through the
    view an export and a folder download walk. A sweep pass run then leaves the
    write alone."""

    community, server = new_scope()
    await harness.publish(community, server, {"world/keep.txt": b"keep"})
    data = os.urandom(128 * 1024)
    source = _PausingSource(data)
    write = asyncio.create_task(
        harness.storage.write_file(community, server, RelPath("world/big.bin"), source)
    )
    try:
        # The test's own timeout is the only deadline. A write that fails before
        # its second read ends the wait with its own error.
        while not await asyncio.to_thread(source.paused.wait, 1):
            if write.done():
                await write
        listed = await harness.storage.list_dir(community, server, RelPath("world"))
        async with harness.storage.open_working_set_view(community, server) as view:
            viewed = await view.list_dir(RelPath("world"))
        await harness.sweep()
    finally:
        source.resume.set()
    await write

    assert [entry.name for entry in listed] == ["keep.txt"]
    assert [entry.name for entry in viewed] == ["keep.txt"]
    after = await harness.storage.list_dir(community, server, RelPath("world"))
    assert sorted(entry.name for entry in after) == ["big.bin", "keep.txt"]
    assert (
        await harness.storage.read_file(community, server, RelPath("world/big.bin"))
        == data
    )


async def test_a_255_byte_name_is_written_on_both_backends(
    harness: StorageHarness,
) -> None:
    """A name of 255 bytes, ``NAME_MAX``, is written and rewritten (issue #3973).

    The fs write goes through a staged file. Named after the target, the temp
    sibling it replaced was 14 bytes longer than it, so fs refused any name over
    241 bytes.
    """

    community, server = new_scope()
    await harness.publish(community, server, {"f": b"DATA"})
    rel = RelPath("n" * 255)

    await harness.storage.write_file(community, server, rel, b"one")
    await harness.storage.write_file(community, server, rel, b"two")

    assert await harness.storage.read_file(community, server, rel) == b"two"


async def test_subtree_extent_measures_the_names_below_as_stored(
    harness: StorageHarness, backend: str
) -> None:
    """A directory's deepest level and longest path below it (issue #3973).

    Measured on the names as stored, in the bytes of their object keys (issue
    #3979): a name no ``RelPath`` can spell (a C0 or DEL character) counts like
    any other, and is not refused.
    """

    community, server = new_scope()
    await harness.publish(
        community,
        server,
        {
            "top/a/b/f.txt": b"1",
            "top/a\x01b/g": b"2",
            "top/a\x7fb/h": b"3",
            "top/\u3042\u3042\u3042\u3042/q": b"4",
            "top/i": b"5",
            "other/x/y/z/w": b"6",
        },
    )

    # An empty directory is measured as stored: on object, make-dir keeps it as
    # a marker key, a name a move carries (issue #3979), so ``a/b/emptydir/.dir``
    # is 17 bytes; fs holds the directory alone, ``a/b/emptydir``, 12 bytes.
    await harness.storage.make_dir(community, server, RelPath("top/a/b/emptydir"))
    marker = len("/.dir") if backend == "object" else 0

    extent = await harness.storage.subtree_extent(
        community, server, RelPath("top"), max_depth=129
    )

    # ``a/b/emptydir`` is level 3; four three-byte characters and ``/q`` are 14
    # bytes.
    longest = max(14, 12 + marker)
    assert extent == SubtreeExtent(depth=3, longest=longest)
    assert await harness.storage.subtree_extent(
        community, server, RelPath("."), max_depth=129
    ) == SubtreeExtent(depth=4, longest=len("top/") + longest)
    assert await harness.storage.subtree_extent(
        community, server, RelPath("top/a/b/emptydir"), max_depth=129
    ) == SubtreeExtent(depth=0, longest=len(".dir") if backend == "object" else 0)


async def test_subtree_extent_of_a_path_that_is_not_a_directory_is_a_miss(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"top/f": b"1"})

    with pytest.raises(NotFoundError):
        await harness.storage.subtree_extent(
            community, server, RelPath("top/f"), max_depth=129
        )
    with pytest.raises(NotFoundError):
        await harness.storage.subtree_extent(
            community, server, RelPath("gone"), max_depth=129
        )


async def test_write_file_before_any_publish_initializes_first_version(
    harness: StorageHarness,
) -> None:
    """An at-rest write on a never-snapshotted server publishes the first version.

    A server that crashed before its first snapshot has no published working set;
    a write must initialize the first published version containing just that file
    (issue #205), not raise. The written file is then readable and hydratable.
    """

    community, server = new_scope()
    await harness.storage.write_file(
        community, server, RelPath("eula.txt"), b"eula=true"
    )

    assert (
        await harness.storage.read_file(community, server, RelPath("eula.txt"))
        == b"eula=true"
    )
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"eula.txt": b"eula=true"}


async def test_write_file_before_any_publish_retains_no_version(
    harness: StorageHarness,
) -> None:
    """The initial write creates a fresh file, so it retains no prior version."""

    community, server = new_scope()
    await harness.storage.write_file(
        community, server, RelPath("eula.txt"), b"eula=true"
    )
    assert (
        await harness.storage.list_file_versions(community, server, RelPath("eula.txt"))
        == []
    )


async def test_list_dir_before_any_publish_is_empty(
    harness: StorageHarness,
) -> None:
    """An at-rest listing on a never-snapshotted server is empty, not an error.

    The unpublished working set is treated as empty (issue #205), mirroring the
    data plane's JAR-only hydrate posture.
    """

    community, server = new_scope()
    assert await harness.storage.list_dir(community, server, RelPath(".")) == []


async def test_read_file_before_any_publish_is_not_found(
    harness: StorageHarness,
) -> None:
    """Reading a file on a never-snapshotted server keeps the 404 mapping (#205)."""

    community, server = new_scope()
    with pytest.raises(NotFoundError):
        await harness.storage.read_file(community, server, RelPath("eula.txt"))


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
async def test_write_file_creates_new_file_without_version(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"existing": b"x"})

    await harness.storage.write_file(community, server, RelPath("new.txt"), b"fresh")
    assert (
        await harness.storage.read_file(community, server, RelPath("new.txt"))
        == b"fresh"
    )
    assert (
        await harness.storage.list_file_versions(community, server, RelPath("new.txt"))
        == []
    )


async def test_write_file_to_working_set_root_is_refused(
    harness: StorageHarness,
) -> None:
    """A write whose ``rel_path`` names the working-set root is refused (#542).

    ``RelPath(".")`` (the file route's default ``path``) names the working set
    root — a directory, not a file. The atomic rename would target the live
    snapshot directory itself; refuse it as a traversal/invalid path rather than
    raising an unhandled ``IsADirectoryError`` (the at-rest 500, issue #542).
    """

    community, server = new_scope()
    await harness.publish(community, server, {"server.properties": b"a=1"})

    with pytest.raises(PathTraversalError):
        await harness.storage.write_file(community, server, RelPath("."), b"x")
    # The published copy is untouched by the refused write.
    assert (
        await harness.storage.read_file(community, server, RelPath("server.properties"))
        == b"a=1"
    )


async def test_write_file_onto_existing_directory_is_refused(
    harness: StorageHarness,
) -> None:
    """A write whose ``rel_path`` names an existing directory is refused (#542).

    Overwriting a directory with file bytes is never a valid edit; refuse it as a
    traversal/invalid path rather than crashing the atomic rename.
    """

    community, server = new_scope()
    await harness.publish(community, server, {"config/server.properties": b"a=1"})

    with pytest.raises(PathTraversalError):
        await harness.storage.write_file(community, server, RelPath("config"), b"x")


# 48 real fsyncs on the fs backend. Under heavy IO load a 12-fsync test hit
# the suite-wide 120 s cap: at least 10 s per fsync on average (issue #3651).
# Budget: 10 s per fsync plus 30 s of other work.
@pytest.mark.timeout(48 * 10 + 30)
async def test_version_retention_is_count_bounded(backend: str, tmp_path: Path) -> None:
    harness = build_harness(backend, tmp_path, version_retention=3)
    community, server = new_scope()
    await harness.publish(community, server, {"cfg": b"v0"})
    for i in range(1, 8):
        await harness.storage.write_file(
            community, server, RelPath("cfg"), f"v{i}".encode()
        )

    versions = await harness.storage.list_file_versions(
        community, server, RelPath("cfg")
    )
    assert len(versions) == 3  # bounded; oldest pruned (Section 5)
    contents = [
        await harness.storage.read_file_version(
            community, server, RelPath("cfg"), v.version_id
        )
        for v in versions
    ]
    assert contents[0] == b"v6"  # newest-first
    assert b"v0" not in contents and b"v3" not in contents


# 18 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(18 * 10 + 30)
async def test_rollback_restores_and_is_reversible(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"cfg": b"first"})
    await harness.storage.write_file(community, server, RelPath("cfg"), b"second")

    versions = await harness.storage.list_file_versions(
        community, server, RelPath("cfg")
    )
    await harness.storage.rollback_file(
        community, server, RelPath("cfg"), versions[0].version_id
    )
    assert (
        await harness.storage.read_file(community, server, RelPath("cfg")) == b"first"
    )

    versions_after = await harness.storage.list_file_versions(
        community, server, RelPath("cfg")
    )
    latest = await harness.storage.read_file_version(
        community, server, RelPath("cfg"), versions_after[0].version_id
    )
    assert latest == b"second"


# --- a version's origin and size (issue #4989) -----------------------------

_CFG = RelPath("cfg")


async def _rollback_to_oldest(
    storage: Storage, community: CommunityId, server: ServerId, origin: VersionOrigin
) -> None:
    *_, oldest = await storage.list_file_versions(community, server, _CFG)
    await storage.rollback_file(
        community, server, _CFG, oldest.version_id, origin=origin
    )


async def _retain_then_record(
    storage: Storage, community: CommunityId, server: ServerId, origin: VersionOrigin
) -> None:
    # A running edit's capture, which records its origin once the edit lands.
    captured = await storage.retain_file_version(community, server, _CFG)
    assert captured is not None
    await storage.record_file_version_origin(community, server, _CFG, captured, origin)


# Each operation that captures a version, called with an origin on a ``cfg``
# whose current content differs from its newest version.
_CAPTURES: dict[
    str, Callable[[Storage, CommunityId, ServerId, VersionOrigin], Awaitable[None]]
] = {
    "write_file": lambda storage, community, server, origin: storage.write_file(
        community, server, _CFG, b"v3", origin=origin
    ),
    "delete_file": lambda storage, community, server, origin: storage.delete_file(
        community, server, _CFG, origin=origin
    ),
    "retain_file_version": _retain_then_record,
    "rollback_file": _rollback_to_oldest,
}


# 20 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(20 * 10 + 30)
@pytest.mark.parametrize("capture", sorted(_CAPTURES))
async def test_a_capture_given_an_origin_lists_it_on_its_version(
    harness: StorageHarness, capture: str
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"cfg": b"v1"})
    await harness.storage.write_file(community, server, _CFG, b"v2")
    origin = VersionOrigin(actor_id=uuid.uuid4(), operation="file:write")

    await _CAPTURES[capture](harness.storage, community, server, origin)

    newest, older = await harness.storage.list_file_versions(community, server, _CFG)
    assert newest.origin == origin
    assert older.origin is None


# 18 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(18 * 10 + 30)
async def test_a_listed_version_carries_the_size_of_its_content(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"cfg": b"a"})
    await harness.storage.write_file(community, server, _CFG, b"bbb")
    await harness.storage.write_file(community, server, _CFG, b"cc")

    versions = await harness.storage.list_file_versions(community, server, _CFG)

    held = [
        await harness.storage.read_file_version(community, server, _CFG, v.version_id)
        for v in versions
    ]
    assert held == [b"bbb", b"a"]
    assert [v.size for v in versions] == [len(content) for content in held]


# 14 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(14 * 10 + 30)
@pytest.mark.parametrize(
    ("origin", "sidecar"),
    [
        (None, None),
        (VersionOrigin(actor_id=uuid.uuid4(), operation="file:write"), None),
        (VersionOrigin(actor_id=uuid.uuid4(), operation="file:write"), b'{"actor'),
        (VersionOrigin(actor_id=uuid.uuid4(), operation="file:write"), b"[" * 200000),
    ],
    ids=[
        "captured-without-origin",
        "sidecar-missing",
        "sidecar-not-json",
        "sidecar-nested-too-deep",
    ],
)
async def test_a_version_without_a_readable_origin_lists_with_none(
    harness: StorageHarness, origin: VersionOrigin | None, sidecar: bytes | None
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"cfg": b"v1"})
    await harness.storage.write_file(community, server, _CFG, b"v2", origin=origin)
    [version] = await harness.storage.list_file_versions(community, server, _CFG)
    if origin is not None:
        harness.put_version_sidecar(
            community, server, _CFG, version.version_id.value, sidecar
        )

    assert await harness.storage.list_file_versions(community, server, _CFG) == [
        FileVersion(version_id=version.version_id, size=2, origin=None)
    ]


# 38 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(38 * 10 + 30)
async def test_a_pruned_version_leaves_no_origin_sidecar(
    backend: str, tmp_path: Path
) -> None:
    harness = build_harness(backend, tmp_path, version_retention=2)
    community, server = new_scope()
    await harness.publish(community, server, {"cfg": b"v0"})
    origin = VersionOrigin(actor_id=uuid.uuid4(), operation="file:write")
    for n in range(1, 5):
        await harness.storage.write_file(
            community, server, _CFG, f"v{n}".encode(), origin=origin
        )

    listed = await harness.storage.list_file_versions(community, server, _CFG)

    assert len(listed) == 2
    assert set(harness.version_sidecars(community, server, _CFG)) == {
        version.version_id.value for version in listed
    }


# 40 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(40 * 10 + 30)
async def test_a_file_named_like_a_sidecar_does_not_stop_the_prune(
    backend: str, tmp_path: Path
) -> None:
    # A file named ``<id>.meta`` beside ``cfg``'s old path is named as the
    # sidecar of ``cfg``'s version ``<id>`` would be. Pruning that version removes
    # the version and leaves the other file's ring.
    harness = build_harness(backend, tmp_path, version_retention=2)
    community, server = new_scope()
    await harness.publish(community, server, {"cfg": b"v0"})
    await harness.storage.write_file(community, server, _CFG, b"v1")
    [oldest] = await harness.storage.list_file_versions(community, server, _CFG)
    await harness.storage.delete_file(community, server, _CFG)
    namesake = RelPath(f"cfg/{oldest.version_id.value}.meta")
    await harness.storage.write_file(community, server, namesake, b"a")
    await harness.storage.write_file(community, server, namesake, b"b")
    await harness.storage.delete_dir(community, server, _CFG)
    await harness.storage.write_file(community, server, _CFG, b"v2")

    await harness.storage.write_file(community, server, _CFG, b"v3")

    listed = await harness.storage.list_file_versions(community, server, _CFG)
    assert len(listed) == 2
    assert oldest.version_id not in {version.version_id for version in listed}
    assert (
        len(await harness.storage.list_file_versions(community, server, namesake)) == 1
    )


# 42 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(42 * 10 + 30)
@pytest.mark.parametrize(
    "namesake", ["{}", "{}.meta", "{}/x"], ids=["version", "sidecar", "below-version"]
)
async def test_a_file_named_after_a_retained_version_keeps_its_own_ring(
    harness: StorageHarness, namesake: str
) -> None:
    # Issue #5084: after ``cfg`` is deleted, a file at ``cfg/<id>``, at
    # ``cfg/<id>.meta`` or below ``cfg/<id>``, where ``<id>`` is a version
    # ``cfg`` retains with its origin, is written, retained and deleted with a
    # history of its own, and ``cfg``'s history stays as it was.
    community, server = new_scope()
    origin = VersionOrigin(actor_id=uuid.uuid4(), operation="file:write")
    await harness.publish(community, server, {"cfg": b"v0"})
    await harness.storage.write_file(community, server, _CFG, b"v1", origin=origin)
    await harness.storage.delete_file(community, server, _CFG, origin=origin)
    history = await harness.storage.list_file_versions(community, server, _CFG)
    path = RelPath("cfg/" + namesake.format(history[-1].version_id.value))

    await harness.storage.write_file(community, server, path, b"a")
    await harness.storage.write_file(community, server, path, b"b", origin=origin)
    await harness.storage.retain_file_version(community, server, path)
    await harness.storage.delete_file(community, server, path, origin=origin)

    assert await harness.storage.list_file_versions(community, server, _CFG) == history
    listed = await harness.storage.list_file_versions(community, server, path)
    assert [
        (
            await harness.storage.read_file_version(
                community, server, path, version.version_id
            ),
            version.origin,
        )
        for version in listed
    ] == [(b"b", origin), (b"b", None), (b"a", origin)]


async def test_retain_file_version_dedups_repeated_identical_snapshots(
    backend: str, tmp_path: Path
) -> None:
    # The retain-only-if-changed primitive (#351): repeated retains of an UNCHANGED
    # current/ file retain exactly one version, so the bounded ring is not churned
    # with identical copies and distinct at-rest versions are not evicted.
    harness = build_harness(backend, tmp_path, version_retention=3)
    community, server = new_scope()
    await harness.publish(community, server, {"cfg": b"frozen"})

    for _ in range(10):
        await harness.storage.retain_file_version(community, server, RelPath("cfg"))

    versions = await harness.storage.list_file_versions(
        community, server, RelPath("cfg")
    )
    assert len(versions) == 1
    assert (
        await harness.storage.read_file_version(
            community, server, RelPath("cfg"), versions[0].version_id
        )
        == b"frozen"
    )
    # current/ is never mutated by a retain.
    assert (
        await harness.storage.read_file(community, server, RelPath("cfg")) == b"frozen"
    )


# 16 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(16 * 10 + 30)
async def test_retain_file_version_retains_again_when_content_changes(
    harness: StorageHarness,
) -> None:
    # The dedup is only against the NEWEST retained version: a genuinely changed
    # authoritative copy retains a fresh version (#351).
    community, server = new_scope()
    await harness.publish(community, server, {"cfg": b"a"})

    await harness.storage.retain_file_version(community, server, RelPath("cfg"))
    # Change current/ at rest, then retain again.
    await harness.storage.write_file(community, server, RelPath("cfg"), b"bb")
    await harness.storage.retain_file_version(community, server, RelPath("cfg"))

    versions = await harness.storage.list_file_versions(
        community, server, RelPath("cfg")
    )
    # newest-first: the second retain captured the now-current b"bb".
    assert (
        await harness.storage.read_file_version(
            community, server, RelPath("cfg"), versions[0].version_id
        )
        == b"bb"
    )


# 22 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(22 * 10 + 30)
async def test_retain_file_version_does_not_evict_distinct_at_rest_versions(
    backend: str, tmp_path: Path
) -> None:
    # The core #351 regression: many identical running-edit snapshots of the frozen
    # current/ retain AT MOST ONE version, so they do not churn the bounded ring and
    # evict genuinely distinct at-rest versions. Without the dedup, 20 snapshots
    # would push 20 identical copies and evict every distinct one.
    harness = build_harness(backend, tmp_path, version_retention=3)
    community, server = new_scope()
    # Publish, then snapshot once so the newest retained version equals current/.
    await harness.publish(community, server, {"cfg": b"frozen"})
    await harness.storage.retain_file_version(community, server, RelPath("cfg"))
    # Two distinct at-rest edits add two more versions; the ring now holds three
    # distinct versions (b"frozen", b"v1", b"v2"), and current/ is b"v2".
    await harness.storage.write_file(community, server, RelPath("cfg"), b"v1")
    await harness.storage.write_file(community, server, RelPath("cfg"), b"v2")
    before = await harness.storage.list_file_versions(community, server, RelPath("cfg"))
    assert len(before) == 3
    # The newest retained version (b"v1", retained before the b"v2" overwrite)
    # differs from current/ (b"v2"), so the first running snapshot legitimately
    # retains b"v2" once; arrange the equal case so all 20 snapshots dedup.
    await harness.storage.retain_file_version(community, server, RelPath("cfg"))
    baseline = await harness.storage.list_file_versions(
        community, server, RelPath("cfg")
    )

    # Twenty more identical running-edit snapshots of the still-frozen current/.
    for _ in range(20):
        await harness.storage.retain_file_version(community, server, RelPath("cfg"))

    after = await harness.storage.list_file_versions(community, server, RelPath("cfg"))
    # The ring is unchanged across the 20 repeats: every identical snapshot deduped.
    assert after == baseline
    contents = [
        await harness.storage.read_file_version(
            community, server, RelPath("cfg"), v.version_id
        )
        for v in after
    ]
    # current/ (b"v2") was retained once, leaving two distinct earlier versions; the
    # 20 repeats added nothing.
    assert contents == [b"v2", b"v1", b"frozen"]


async def test_retain_file_version_missing_file_is_noop(
    harness: StorageHarness,
) -> None:
    # A file with no authoritative copy yet (created while running) is a no-op: no
    # error, no version (#351).
    community, server = new_scope()
    await harness.publish(community, server, {"cfg": b"x"})

    await harness.storage.retain_file_version(community, server, RelPath("absent.txt"))
    assert (
        await harness.storage.list_file_versions(
            community, server, RelPath("absent.txt")
        )
        == []
    )


async def test_retain_file_version_before_any_publish_is_noop(
    harness: StorageHarness,
) -> None:
    # A never-snapshotted server has no authoritative copy at all: retaining is a
    # no-op rather than raising (#351).
    community, server = new_scope()

    await harness.storage.retain_file_version(community, server, RelPath("cfg"))
    assert (
        await harness.storage.list_file_versions(community, server, RelPath("cfg"))
        == []
    )


# --- version ring isolation (issue #1952) -----------------------------------


# 30 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(30 * 10 + 30)
async def test_file_history_isolated_from_same_named_directory_children(
    harness: StorageHarness,
) -> None:
    """list_file_versions for a parent does not pick up a child ring's versions.

    Scenario: file ``config`` has retained versions, is deleted, then a directory
    ``config/`` is created and ``config/paper.yml`` is edited.  The parent's
    history endpoint must only return its own ring members, not the child's.
    """

    community, server = new_scope()
    # Publish file ``config``, edit it so it gains a retained version, then delete.
    await harness.publish(community, server, {"config": b"v1"})
    await harness.storage.write_file(community, server, RelPath("config"), b"v2")
    await harness.storage.delete_file(community, server, RelPath("config"))

    # Create directory ``config/`` and write a file inside it twice (gains a version).
    await harness.storage.make_dir(community, server, RelPath("config"))
    await harness.storage.write_file(
        community, server, RelPath("config/paper.yml"), b"child-v1"
    )
    await harness.storage.write_file(
        community, server, RelPath("config/paper.yml"), b"child-v2"
    )

    # The parent's ring must only contain its own 2 versions (v1 retained by the
    # v2 write, v2 retained by the delete).
    parent_versions = await harness.storage.list_file_versions(
        community, server, RelPath("config")
    )
    assert len(parent_versions) == 2
    parent_contents = [
        await harness.storage.read_file_version(
            community, server, RelPath("config"), v.version_id
        )
        for v in parent_versions
    ]
    assert b"v2" in parent_contents
    assert b"v1" in parent_contents

    # The child's ring must only contain its own 1 version.
    child_versions = await harness.storage.list_file_versions(
        community, server, RelPath("config/paper.yml")
    )
    assert len(child_versions) == 1
    assert (
        await harness.storage.read_file_version(
            community, server, RelPath("config/paper.yml"), child_versions[0].version_id
        )
        == b"child-v1"
    )


# 49 real fsyncs on the fs backend. Under heavy IO load a 12-fsync test hit
# the suite-wide 120 s cap: at least 10 s per fsync on average (issue #3651).
# Budget: 10 s per fsync plus 30 s of other work.
@pytest.mark.timeout(49 * 10 + 30)
async def test_child_ring_does_not_count_against_parent_retention(
    backend: str, tmp_path: Path
) -> None:
    """A child ring's versions must not inflate the parent's count in pruning.

    With retention=3, writing the parent 5 times (4 versions retained from the
    4 edits, then pruned to 3) must leave exactly 3 newest parent versions
    regardless of how many child-ring objects exist under the same prefix.
    """

    harness = build_harness(backend, tmp_path, version_retention=3)
    community, server = new_scope()

    # Build a child ring first: publish config/paper.yml, edit it to gain versions.
    await harness.publish(community, server, {"config/paper.yml": b"child-v0"})
    await harness.storage.write_file(
        community, server, RelPath("config/paper.yml"), b"child-v1"
    )

    # Remove the child file and its parent directory from the live tree so
    # ``config`` can be written as a file (the versions persist). Only fs keeps
    # the emptied directory (STORAGE.md Section 3.4, issue #3096).
    await harness.storage.delete_file(community, server, RelPath("config/paper.yml"))
    if backend == "fs":
        await harness.storage.delete_dir(community, server, RelPath("config"))

    # Now create the parent file and write it multiple times.
    await harness.storage.write_file(community, server, RelPath("config"), b"p1")
    for i in range(2, 6):
        await harness.storage.write_file(
            community, server, RelPath("config"), f"p{i}".encode()
        )

    parent_versions = await harness.storage.list_file_versions(
        community, server, RelPath("config")
    )
    assert len(parent_versions) == 3
    parent_contents = [
        await harness.storage.read_file_version(
            community, server, RelPath("config"), v.version_id
        )
        for v in parent_versions
    ]
    # Newest-first: p4, p3, p2 (the edits that produced retained versions are
    # one behind the write that triggered the retain).
    assert parent_contents == [b"p4", b"p3", b"p2"]

    # Child ring must be intact (2 versions: one from the write + one from delete).
    child_versions = await harness.storage.list_file_versions(
        community, server, RelPath("config/paper.yml")
    )
    assert len(child_versions) == 2


# 27 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(27 * 10 + 30)
async def test_retain_dedup_ignores_child_ring_versions(
    backend: str, tmp_path: Path
) -> None:
    """_matches_newest_version must not match against a child ring's version.

    If a child ring has content X and the parent file is (re)created with the
    same content X, retain must still produce a version — the child's newest
    is irrelevant to the parent's dedup.
    """

    harness = build_harness(backend, tmp_path, version_retention=5)
    community, server = new_scope()

    # Create a child file with content "shared" so the child ring has it.
    await harness.publish(community, server, {"config/paper.yml": b"shared"})
    await harness.storage.write_file(
        community, server, RelPath("config/paper.yml"), b"other"
    )
    # Child ring now has one version with content b"shared".

    # Remove the child from the live tree so the parent can be written as a file.
    # Only fs keeps the emptied directory (STORAGE.md Section 3.4, issue #3096).
    await harness.storage.delete_file(community, server, RelPath("config/paper.yml"))
    if backend == "fs":
        await harness.storage.delete_dir(community, server, RelPath("config"))

    # Create parent file with the same content and retain.
    await harness.storage.write_file(community, server, RelPath("config"), b"shared")
    await harness.storage.retain_file_version(community, server, RelPath("config"))

    parent_versions = await harness.storage.list_file_versions(
        community, server, RelPath("config")
    )
    # The retain must produce a version (not falsely dedup against child).
    assert len(parent_versions) == 1
    assert (
        await harness.storage.read_file_version(
            community, server, RelPath("config"), parent_versions[0].version_id
        )
        == b"shared"
    )


# --- delete / mkdir (Section 3.4, issue #259) ------------------------------


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
async def test_delete_file_removes_and_retains_prior_content(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"cfg": b"keep-me", "other": b"x"})

    await harness.storage.delete_file(community, server, RelPath("cfg"))

    with pytest.raises(NotFoundError):
        await harness.storage.read_file(community, server, RelPath("cfg"))
    # The sibling is untouched.
    assert await harness.storage.read_file(community, server, RelPath("other")) == b"x"
    # The deleted content is retained, so a rollback can resurrect it.
    versions = await harness.storage.list_file_versions(
        community, server, RelPath("cfg")
    )
    assert len(versions) == 1
    assert (
        await harness.storage.read_file_version(
            community, server, RelPath("cfg"), versions[0].version_id
        )
        == b"keep-me"
    )


async def test_delete_missing_file_is_not_found(harness: StorageHarness) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"x"})
    with pytest.raises(NotFoundError):
        await harness.storage.delete_file(community, server, RelPath("missing"))


# 16 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(16 * 10 + 30)
async def test_a_directory_emptied_by_delete_file_remains_only_on_fs(
    harness: StorageHarness, backend: str
) -> None:
    """Whether a directory outlives its last file is the backend's answer (#3096).

    fs keeps the emptied directory. The object backend has no directories, only
    key prefixes (Section 7.3), so a directory that arrived in a snapshot is gone
    with its last file, and a caller reads its ``NotFoundError`` as "already
    gone" (STORAGE.md Section 3.4). Each backend's answer is pinned here.
    """

    community, server = new_scope()
    await harness.publish(
        community, server, {"config/paper.yml": b"x", "server.properties": b"keep"}
    )

    await harness.storage.delete_file(community, server, RelPath("config/paper.yml"))

    if backend == "fs":
        assert (
            await harness.storage.list_dir(community, server, RelPath("config")) == []
        )
        await harness.storage.delete_dir(community, server, RelPath("config"))
    else:
        with pytest.raises(NotFoundError):
            await harness.storage.list_dir(community, server, RelPath("config"))
        with pytest.raises(NotFoundError):
            await harness.storage.delete_dir(community, server, RelPath("config"))


# 13 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(13 * 10 + 30)
async def test_delete_dir_removes_subtree(harness: StorageHarness) -> None:
    community, server = new_scope()
    await harness.publish(
        community,
        server,
        {
            "world/level.dat": b"a",
            "world/region/r.dat": b"b",
            "server.properties": b"keep",
        },
    )

    await harness.storage.delete_dir(community, server, RelPath("world"))

    with pytest.raises(NotFoundError):
        await harness.storage.list_dir(community, server, RelPath("world"))
    with pytest.raises(NotFoundError):
        await harness.storage.read_file(
            community, server, RelPath("world/region/r.dat")
        )
    # A sibling outside the deleted subtree survives.
    assert (
        await harness.storage.read_file(community, server, RelPath("server.properties"))
        == b"keep"
    )


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
async def test_delete_dir_removes_a_make_dir_only_directory(
    harness: StorageHarness,
) -> None:
    """A directory that exists only through ``make_dir`` deletes like any other (#3092).

    ``test_delete_dir_removes_subtree`` deletes a directory that holds files. Here
    nothing sits under the name but what ``make_dir`` left: a real empty directory
    on fs, and on the object backend -- which has no directories -- only the
    ``.dir`` marker that anchors it (#1125). That is where the two backends could
    diverge, so the outcome is pinned on both: the name is free afterwards, a
    listing misses, and the sibling is untouched.
    """

    community, server = new_scope()
    await harness.publish(community, server, {"server.properties": b"keep"})
    await harness.storage.make_dir(community, server, RelPath("empty"))

    await harness.storage.delete_dir(community, server, RelPath("empty"))

    with pytest.raises(NotFoundError):
        await harness.storage.list_dir(community, server, RelPath("empty"))
    assert not await harness.storage.path_exists(community, server, RelPath("empty"))
    root = await harness.storage.list_dir(community, server, RelPath("."))
    assert {(e.name, e.is_dir) for e in root} == {("server.properties", False)}


async def test_delete_missing_dir_is_not_found(harness: StorageHarness) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"x"})
    with pytest.raises(NotFoundError):
        await harness.storage.delete_dir(community, server, RelPath("nope"))


async def test_make_dir_creates_an_observable_empty_directory(
    harness: StorageHarness,
) -> None:
    """A created directory is observable on both backends while still empty (#1125).

    Only the realization differs — fs materializes a real directory, object storage
    writes a zero-byte ``.dir`` marker to anchor the prefix and filters it back out
    of the listed level — so all three observations belong to the portable contract:
    the directory appears in its parent's listing, lists as ``[]`` rather than
    raising, and occupies its name.
    """

    community, server = new_scope()
    await harness.publish(community, server, {"server.properties": b"x"})

    await harness.storage.make_dir(community, server, RelPath("plugins"))

    root = await harness.storage.list_dir(community, server, RelPath("."))
    assert {(e.name, e.is_dir) for e in root} == {
        ("plugins", True),
        ("server.properties", False),
    }
    assert await harness.storage.list_dir(community, server, RelPath("plugins")) == []
    assert await harness.storage.path_exists(community, server, RelPath("plugins"))


# 13 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(13 * 10 + 30)
async def test_make_dir_then_write_file_under_it(harness: StorageHarness) -> None:
    """A file written under a created directory is listed there.

    The directory is already observable while empty (the test above); this pins the
    next step — the write lands under the directory that ``make_dir`` created rather
    than beside it.
    """

    community, server = new_scope()
    await harness.publish(community, server, {"server.properties": b"x"})

    await harness.storage.make_dir(community, server, RelPath("plugins"))
    await harness.storage.write_file(
        community, server, RelPath("plugins/p.jar"), b"jar"
    )

    entries = await harness.storage.list_dir(community, server, RelPath("plugins"))
    assert {e.name for e in entries} == {"p.jar"}


async def test_a_file_in_the_way_of_a_mutation_is_a_conflict(
    harness: StorageHarness,
) -> None:
    """A mutation that needs a file's name as a directory is a conflict (#4318).

    ``regular/child`` reaches its leaf through ``regular``, a plain file. fs cannot
    make that directory (ENOTDIR / EEXIST, issue #2433). The object backend has no
    directories and used to write the key below the file, so the name listed as a
    file and as a directory. Both refuse it and leave the store as it was.
    """

    community, server = new_scope()
    await harness.publish(community, server, {"regular": b"X", "g": b"G", "dd/i": b"I"})
    storage = harness.storage
    under_file = RelPath("regular/child")

    with pytest.raises(PathOccupiedError):
        await storage.write_file(community, server, under_file, b"NEW")
    with pytest.raises(PathOccupiedError):
        await storage.make_dir(community, server, under_file)
    with pytest.raises(PathOccupiedError):
        await storage.rename_file(community, server, RelPath("g"), under_file)
    with pytest.raises(PathOccupiedError):
        await storage.rename_dir(community, server, RelPath("dd"), under_file)

    assert await storage.read_file(community, server, RelPath("regular")) == b"X"
    assert await storage.read_file(community, server, RelPath("g")) == b"G"
    assert await storage.read_file(community, server, RelPath("dd/i")) == b"I"
    root = await storage.list_dir(community, server, RelPath("."))
    assert sorted((e.name, e.is_dir) for e in root) == [
        ("dd", True),
        ("g", False),
        ("regular", False),
    ]


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
async def test_make_dir_onto_a_file_is_a_conflict(harness: StorageHarness) -> None:
    """``make_dir`` onto a file's name is a conflict, and the file still saves.

    The object backend used to write the ``.dir`` marker below the file, so the
    name listed twice and every later save of the file was refused (#4324).
    """

    community, server = new_scope()
    await harness.publish(community, server, {"occupied": b"X"})

    with pytest.raises(PathOccupiedError):
        await harness.storage.make_dir(community, server, RelPath("occupied"))

    await harness.storage.write_file(community, server, RelPath("occupied"), b"Y")
    assert (
        await harness.storage.read_file(community, server, RelPath("occupied")) == b"Y"
    )
    root = await harness.storage.list_dir(community, server, RelPath("."))
    assert [(e.name, e.is_dir) for e in root] == [("occupied", False)]


# 11 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(11 * 10 + 30)
async def test_rename_file_moves_without_version_capture(
    harness: StorageHarness,
) -> None:
    """rename_file moves a file atomically, skipping version retention (#1164)."""
    community, server = new_scope()
    await harness.publish(
        community,
        server,
        {"mods/test.jar": b"jar-bytes", "server.properties": b"keep"},
    )

    await harness.storage.rename_file(
        community, server, RelPath("mods/test.jar"), RelPath("mods/test.jar.disabled")
    )

    # The file is at the new path.
    assert (
        await harness.storage.read_file(
            community, server, RelPath("mods/test.jar.disabled")
        )
        == b"jar-bytes"
    )
    # The old path is gone.
    with pytest.raises(NotFoundError):
        await harness.storage.read_file(community, server, RelPath("mods/test.jar"))
    # No version was captured (no retention bloat).
    versions = await harness.storage.list_file_versions(
        community, server, RelPath("mods/test.jar")
    )
    assert versions == []
    versions_new = await harness.storage.list_file_versions(
        community, server, RelPath("mods/test.jar.disabled")
    )
    assert versions_new == []
    # A sibling outside the rename survives.
    assert (
        await harness.storage.read_file(community, server, RelPath("server.properties"))
        == b"keep"
    )


async def test_rename_missing_file_is_not_found(harness: StorageHarness) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"x"})
    with pytest.raises(NotFoundError):
        await harness.storage.rename_file(
            community, server, RelPath("nope.txt"), RelPath("dest.txt")
        )


# 13 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(13 * 10 + 30)
async def test_rename_dir_moves_subtree(harness: StorageHarness) -> None:
    community, server = new_scope()
    await harness.publish(
        community,
        server,
        {
            "world/level.dat": b"a",
            "world/region/r.dat": b"b",
            "server.properties": b"keep",
        },
    )

    await harness.storage.rename_dir(
        community, server, RelPath("world"), RelPath("new_world")
    )

    # The new directory has the files.
    entries = await harness.storage.list_dir(community, server, RelPath("new_world"))
    names = {e.name for e in entries}
    assert "level.dat" in names
    assert (
        await harness.storage.read_file(
            community, server, RelPath("new_world/level.dat")
        )
        == b"a"
    )
    assert (
        await harness.storage.read_file(
            community, server, RelPath("new_world/region/r.dat")
        )
        == b"b"
    )
    # The old directory is gone.
    with pytest.raises(NotFoundError):
        await harness.storage.list_dir(community, server, RelPath("world"))
    # A sibling outside the renamed subtree survives.
    assert (
        await harness.storage.read_file(community, server, RelPath("server.properties"))
        == b"keep"
    )


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
async def test_rename_dir_moves_a_make_dir_only_directory(
    harness: StorageHarness,
) -> None:
    """A directory that exists only through ``make_dir`` renames like any other (#3092).

    The rename sibling of ``test_delete_dir_removes_a_make_dir_only_directory``:
    ``test_rename_dir_moves_subtree`` moves files, so nothing pinned a source whose
    only object-backend key is its ``.dir`` marker (#1125). Afterwards the
    destination lists empty -- still a directory, not a miss -- and the source's
    name is free. The destination is fresh: renaming onto one that already exists
    is a conflict (#3030).
    """

    community, server = new_scope()
    await harness.publish(community, server, {"server.properties": b"keep"})
    await harness.storage.make_dir(community, server, RelPath("empty"))

    await harness.storage.rename_dir(
        community, server, RelPath("empty"), RelPath("moved")
    )

    assert await harness.storage.list_dir(community, server, RelPath("moved")) == []
    with pytest.raises(NotFoundError):
        await harness.storage.list_dir(community, server, RelPath("empty"))
    assert not await harness.storage.path_exists(community, server, RelPath("empty"))
    root = await harness.storage.list_dir(community, server, RelPath("."))
    assert {(e.name, e.is_dir) for e in root} == {
        ("moved", True),
        ("server.properties", False),
    }


async def test_rename_missing_dir_is_not_found(harness: StorageHarness) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"x"})
    with pytest.raises(NotFoundError):
        await harness.storage.rename_dir(
            community, server, RelPath("nope"), RelPath("dest")
        )


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("occupant", ["file", "empty_dir", "dir_with_a_file"])
async def test_rename_dir_onto_an_existing_destination_is_a_conflict(
    harness: StorageHarness, occupant: str
) -> None:
    """``rename_dir`` refuses a destination that exists, whatever stands there (#3030).

    fs replaced an empty directory and let a raw ENOTEMPTY escape for one holding
    a file; the object backend merged the source into either. Both now raise
    ``PathOccupiedError`` and leave the source and the destination as they were.
    """

    community, server = new_scope()
    storage = harness.storage
    files = {"src/a": b"A"}
    if occupant == "file":
        files["dst"] = b"D"
    elif occupant == "dir_with_a_file":
        files["dst/b"] = b"B"
    await harness.publish(community, server, files)
    if occupant == "empty_dir":
        await storage.make_dir(community, server, RelPath("dst"))

    async def view() -> tuple[object, ...]:
        root = await storage.list_dir(community, server, RelPath("."))
        dst = RelPath("dst")
        return (
            sorted((e.name, e.is_dir) for e in root),
            [e.name for e in await storage.list_dir(community, server, RelPath("src"))],
            await storage.read_file(community, server, RelPath("src/a")),
            await storage.read_file(community, server, dst)
            if occupant == "file"
            else [e.name for e in await storage.list_dir(community, server, dst)],
        )

    before = await view()

    with pytest.raises(PathOccupiedError):
        await storage.rename_dir(community, server, RelPath("src"), RelPath("dst"))

    assert await view() == before


async def test_sweep_never_reclaims_live_snapshot(harness: StorageHarness) -> None:
    community, server = new_scope()
    await harness.publish(community, server, {"f": b"LIVE"})

    await harness.sweep()

    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"LIVE"}


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
async def test_active_staging_survives_concurrent_sweep(
    harness: StorageHarness,
) -> None:
    """An in-flight transfer's staging must survive a sweep that runs mid-transfer.

    Both adapters pin the staging area with an in-process active-staging lease for
    the life of the handle (begin -> commit/abort), so a sweep scheduled while the
    transfer is mid-flight skips it (issues #160/#183) and the commit still publishes
    the staged bytes.
    """

    community, server = new_scope()
    await harness.publish(community, server, {"f": b"LIVE"})

    # Begin + stage an in-flight transfer, but do NOT commit/abort yet.
    handle = await harness.storage.begin_snapshot(community, server)
    await harness.storage.write_snapshot(handle, tar_stream({"f": b"INFLIGHT"}))

    await harness.sweep()

    await harness.storage.commit_snapshot(handle)
    blob = await drain(harness.storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"INFLIGHT"}


async def test_subtree_extent_before_any_publish_is_of_an_empty_root(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()

    assert await harness.storage.subtree_extent(
        community, server, RelPath("."), max_depth=129
    ) == SubtreeExtent(depth=0, longest=0)
    with pytest.raises(NotFoundError):
        await harness.storage.subtree_extent(
            community, server, RelPath("top"), max_depth=129
        )


async def test_subtree_extent_measures_no_deeper_than_it_is_asked(
    harness: StorageHarness,
) -> None:
    """A subtree that reaches ``max_depth`` answers it, unmeasured past it (#3973)."""

    community, server = new_scope()
    await harness.publish(
        community, server, {"top/a/b/c/d/long-file-name": b"1", "top/x/y": b"2"}
    )
    await harness.storage.make_dir(community, server, RelPath("top/a/b/c/e/f"))

    async def extent(max_depth: int) -> SubtreeExtent:
        return await harness.storage.subtree_extent(
            community, server, RelPath("top"), max_depth=max_depth
        )

    assert await extent(129) == SubtreeExtent(depth=5, longest=22)
    # ``a/b/c`` is level 3: counted, not walked into.
    assert await extent(3) == SubtreeExtent(depth=3, longest=len("a/b/c"))
    assert await extent(1) == SubtreeExtent(depth=1, longest=len("a"))
