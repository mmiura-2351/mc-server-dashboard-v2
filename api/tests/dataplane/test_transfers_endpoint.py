"""Endpoint tests for the worker-authenticated data plane (issue #106).

Exercised in-process via TestClient against a real :class:`FsStorage` over a
tmpdir (the storage seam is the genuine adapter, so the round-trip proves the
archive conventions match end to end). Covers: auth rejection, hydrate
round-trip, the 204 unpublished posture, snapshot atomic publish, partial /
length-mismatch uploads never published, and the Content-Length gate.
"""

from __future__ import annotations

import asyncio
import bz2
import errno
import gzip
import io
import logging
import lzma
import os
import random
import shutil
import tarfile
import tempfile
import threading
import uuid
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import Message

from mc_server_dashboard_api import dependencies
from mc_server_dashboard_api.dependencies import (
    WorkerAssignment,
    get_assigned_worker_lookup,
    get_resolved_jar_lookup,
    get_storage,
    get_transfer_semaphore,
    get_worker_credential,
    get_working_set_condition_writer,
)
from mc_server_dashboard_api.http_body_limit import ANONYMOUS_MAX_REQUEST_BODY_BYTES
from mc_server_dashboard_api.member_name import MAX_COMPONENT_BYTES, MAX_PATH_BYTES
from mc_server_dashboard_api.servers.domain.value_objects import (
    MissingRegionDirectory,
    WorkingSetCondition,
    WorkingSetConditionReason,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage, _FsSnapshotHandle
from mc_server_dashboard_api.storage.adapters.object_store import (
    _POINTER,
    ObjectStorage,
    _delete_prefix,
    _ObjectSnapshotHandle,
)
from mc_server_dashboard_api.storage.domain.errors import (
    NotFoundError,
    SnapshotHandleError,
    StorageUnavailableError,
)
from mc_server_dashboard_api.storage.domain.port import (
    API_EDIT_PUBLISHER,
    RESTORE_PUBLISHER,
    SnapshotHandle,
    Storage,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    BackupKey,
    CommunityId,
    RelPath,
    ServerId,
)
from tests.servers import archive_cap_shapes
from tests.storage.fake_s3 import FakeS3Client, FakeS3Store, fake_s3_factory
from tests.storage.faulty_s3 import Faults, faulty_s3_factory
from tests.storage.helpers import (
    BAD_SPARSE_FIELDS,
    END_CHECK_FILES,
    GNU_SPARSE_FORMATS,
    GO_PACK_FILES,
    HEADER_LIMITS,
    INVALID_SPARSE_LAYOUTS,
    SPARSE_EXTENSION_CUTS,
    SPARSE_FILES,
    TARS_NOT_ENDING_AT_THEIR_MARKER,
    TARS_WHOSE_MEMBER_DATA_RUNS_PAST_IT,
    WITHIN_THE_STORAGE_HEADER_LIMITS_FILES,
    gnu_tar,
    gnu_tar_sparse_archive_cut_in_its_extension_block,
    go_archive_tar,
    needs_gnu_tar,
    needs_go,
    over_a_header_limit_tar,
    tar_cut_in_a_sparse_extension_block,
    tar_with_a_bad_sparse_field,
    tar_with_an_invalid_sparse_layout,
    tar_with_gnu_tar_sparse_members,
    tar_with_link_member,
    within_the_storage_header_limits_tar,
)

_CREDENTIAL = "test-worker-credential"
# The Worker a hydrate test assigns the server to and names in its GET.
_WORKER = "3f0e9c4a-6b1d-4c7e-9a2f-8d5b1e0c7a64"

_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


def _tar_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for rel, content in files.items():
            info = tarfile.TarInfo(name=rel)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _read_tar(blob: bytes) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:*") as tar:
        for member in tar.getmembers():
            if member.isfile():
                handle = tar.extractfile(member)
                assert handle is not None
                out[member.name] = handle.read()
    return out


def _setup(
    tmp_path: Path,
    *,
    resolved_jar: str | None = None,
    assigned_worker_id: str | None = None,
    awaiting_hydrate: bool = False,
    transfer_semaphore: asyncio.Semaphore | None = None,
) -> tuple[TestClient, FsStorage]:
    # Reuse the per-worker shared app; clear overrides on entry so a helper called
    # twice in one test starts clean (the shared_app wrapper clears between tests).
    app = _shared_app
    app.dependency_overrides.clear()
    storage = FsStorage(tmp_path)
    app.dependency_overrides[get_storage] = lambda: storage

    async def _lookup(_c: uuid.UUID, _s: uuid.UUID) -> str | None:
        return resolved_jar

    app.dependency_overrides[get_resolved_jar_lookup] = lambda: _lookup

    async def _assigned(_c: uuid.UUID, _s: uuid.UUID) -> WorkerAssignment | None:
        if assigned_worker_id is None:
            return None
        return WorkerAssignment(
            worker_id=assigned_worker_id, awaiting_hydrate=awaiting_hydrate
        )

    app.dependency_overrides[get_assigned_worker_lookup] = lambda: _assigned
    # The Worker credential the data plane authenticates against is injected via
    # Depends(get_worker_credential) (issue #1753), so the shared app — built with
    # no credential configured — receives the test credential through the override
    # rather than through the environment before build.
    app.dependency_overrides[get_worker_credential] = lambda: _CREDENTIAL
    sem = transfer_semaphore if transfer_semaphore is not None else asyncio.Semaphore(1)
    app.dependency_overrides[get_transfer_semaphore] = lambda: sem
    client = TestClient(app)
    return client, storage


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {_CREDENTIAL}"}


_ConditionWrite = tuple[uuid.UUID, uuid.UUID, WorkingSetCondition | None]


def _record_conditions() -> list[_ConditionWrite]:
    """Record each working-set condition the snapshot publish writes (#900)."""

    written: list[_ConditionWrite] = []

    async def _write(
        community: uuid.UUID, server: uuid.UUID, condition: WorkingSetCondition | None
    ) -> None:
        written.append((community, server, condition))

    _shared_app.dependency_overrides[get_working_set_condition_writer] = lambda: _write
    return written


def _hydrating() -> dict[str, str]:
    """The headers of a hydrate from ``_WORKER``, the server's assigned Worker."""

    return {**_auth(), "X-Worker-Id": _WORKER}


def _url(community: uuid.UUID, server: uuid.UUID, suffix: str) -> str:
    return f"/api/data-plane/communities/{community}/servers/{server}/{suffix}"


def _scope() -> tuple[uuid.UUID, uuid.UUID]:
    return uuid.uuid4(), uuid.uuid4()


async def _publish(
    storage: FsStorage,
    c: uuid.UUID,
    s: uuid.UUID,
    files: dict[str, bytes],
    *,
    publisher: str | None = None,
) -> None:
    handle = await storage.begin_snapshot(CommunityId(c), ServerId(s))

    async def _stream() -> object:
        yield _tar_bytes(files)

    await storage.write_snapshot(handle, _stream())  # type: ignore[arg-type]
    await storage.commit_snapshot(handle, publisher=publisher)


def test_hydrate_rejects_missing_credential(tmp_path: Path) -> None:
    client, _ = _setup(tmp_path)
    community, server = _scope()
    with client:
        resp = client.get(_url(community, server, "working-set"))
    assert resp.status_code == 401


def test_hydrate_rejects_wrong_credential(tmp_path: Path) -> None:
    client, _ = _setup(tmp_path)
    community, server = _scope()
    with client:
        resp = client.get(
            _url(community, server, "working-set"),
            headers={"Authorization": "Bearer wrong"},
        )
    assert resp.status_code == 401


def test_snapshot_rejects_missing_credential(tmp_path: Path) -> None:
    client, _ = _setup(tmp_path)
    community, server = _scope()
    with client:
        resp = client.post(_url(community, server, "snapshot"), content=b"x")
    assert resp.status_code == 401


@pytest.mark.parametrize(
    ("method", "suffix"), [("GET", "working-set"), ("POST", "snapshot")]
)
def test_non_ascii_credential_is_rejected_as_401(
    tmp_path: Path, method: str, suffix: str
) -> None:
    # Issue #3690: the header arrives as raw bytes the server decodes latin-1, so
    # a non-ASCII byte makes a non-ASCII str, which a str compare_digest refuses
    # with TypeError (a 500). It is a wrong credential like any other: 401.
    client, _ = _setup(tmp_path)
    community, server = _scope()
    with client:
        resp = client.request(
            method,
            _url(community, server, suffix),
            headers={b"Authorization": f"Bearer {_CREDENTIAL}é".encode()},
            content=b"x" if method == "POST" else None,
        )
    assert resp.status_code == 401
    assert resp.json()["reason"] == "worker_credential_rejected"
    assert resp.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize(
    ("method", "suffix"), [("GET", "working-set"), ("POST", "snapshot")]
)
def test_unencodable_configured_credential_is_rejected_as_401(
    tmp_path: Path, method: str, suffix: str
) -> None:
    # Issue #3690: a configured credential with no UTF-8 encoding (a lone
    # surrogate, as an undecodable environment byte becomes) matches nothing, so
    # the request fails closed with the uniform 401 rather than a 500.
    client, _ = _setup(tmp_path)
    _shared_app.dependency_overrides[get_worker_credential] = lambda: (
        f"{_CREDENTIAL}\udce9"
    )
    community, server = _scope()
    with client:
        resp = client.request(
            method,
            _url(community, server, suffix),
            headers=_auth(),
            content=b"x" if method == "POST" else None,
        )
    assert resp.status_code == 401
    assert resp.json()["reason"] == "worker_credential_rejected"
    assert resp.headers["WWW-Authenticate"] == "Bearer"


def test_hydrate_round_trips_the_published_working_set(tmp_path: Path) -> None:
    import asyncio

    client, storage = _setup(tmp_path, assigned_worker_id=_WORKER)
    community, server = _scope()
    files = {"server.properties": b"motd=hi", "world/level.dat": b"\x00\x01"}
    asyncio.run(_publish(storage, community, server, files))
    with client:
        resp = client.get(_url(community, server, "working-set"), headers=_hydrating())
    assert resp.status_code == 200
    assert _read_tar(resp.content) == files


@pytest.mark.parametrize(
    ("assigned", "worker_header", "status_code", "reason"),
    [
        (_WORKER, None, 422, "validation_error"),
        (_WORKER, "not-a-uuid", 422, "validation_error"),
        (_WORKER, "9b2d7e1f-0c4a-4f6b-8e3d-2a1c5f7b9d06", 409, "worker_not_assigned"),
        (None, _WORKER, 409, "worker_not_assigned"),
        (_WORKER, _WORKER, 200, None),
    ],
    ids=["no-header", "not-a-uuid", "another-worker", "unassigned", "assigned"],
)
def test_hydrate_is_served_only_to_the_assigned_worker(
    tmp_path: Path,
    assigned: str | None,
    worker_header: str | None,
    status_code: int,
    reason: str | None,
) -> None:
    # Issue #4005 item 2: the hydrate is bound to the Worker the server is
    # assigned to. A GET that names no Worker, names one in no UUID form, names
    # another Worker, or reaches a server with no assignment is refused.
    client, storage = _setup(tmp_path, assigned_worker_id=assigned)
    community, server = _scope()
    files = {"server.properties": b"motd=hi", "world/level.dat": b"\x00\x01"}
    asyncio.run(_publish(storage, community, server, files))
    headers = _auth()
    if worker_header is not None:
        headers["X-Worker-Id"] = worker_header
    with client:
        resp = client.get(_url(community, server, "working-set"), headers=headers)
    assert resp.status_code == status_code
    if reason is None:
        assert _read_tar(resp.content) == files
    else:
        assert resp.json()["reason"] == reason


def test_hydrate_unpublished_server_is_204(tmp_path: Path) -> None:
    client, _ = _setup(tmp_path, assigned_worker_id=_WORKER)
    community, server = _scope()
    with client:
        resp = client.get(_url(community, server, "working-set"), headers=_hydrating())
    assert resp.status_code == 204


async def _store_jar(storage: FsStorage, data: bytes) -> str:
    async def _stream() -> object:
        yield data

    key = await storage.put_jar(_stream())  # type: ignore[arg-type]
    return key.sha256


def test_hydrate_injects_resolved_jar_into_working_set(tmp_path: Path) -> None:
    import asyncio

    jar_bytes = b"PK\x03\x04 resolved server jar"
    sha256 = asyncio.run(_store_jar(FsStorage(tmp_path), jar_bytes))

    client, storage = _setup(tmp_path, assigned_worker_id=_WORKER, resolved_jar=sha256)
    community, server = _scope()
    files = {"server.properties": b"motd=hi", "world/level.dat": b"\x00\x01"}
    asyncio.run(_publish(storage, community, server, files))
    with client:
        resp = client.get(_url(community, server, "working-set"), headers=_hydrating())
    assert resp.status_code == 200
    members = _read_tar(resp.content)
    # The working set members AND the injected server.jar are present.
    assert members == {**files, "server.jar": jar_bytes}


def test_hydrate_with_jar_but_no_snapshot_sends_jar_only_tar(tmp_path: Path) -> None:
    import asyncio

    jar_bytes = b"PK\x03\x04 jar only"
    sha256 = asyncio.run(_store_jar(FsStorage(tmp_path), jar_bytes))

    client, _ = _setup(tmp_path, assigned_worker_id=_WORKER, resolved_jar=sha256)
    community, server = _scope()
    with client:
        resp = client.get(_url(community, server, "working-set"), headers=_hydrating())
    assert resp.status_code == 200
    assert _read_tar(resp.content) == {"server.jar": jar_bytes}


def test_hydrate_resolved_jar_absent_from_pool_sends_working_set_alone(
    tmp_path: Path,
) -> None:
    import asyncio

    # A recorded key whose JAR is not actually in the pool: the endpoint falls back
    # to sending the working set alone (the prior posture), not an error.
    missing = "0" * 64
    client, storage = _setup(tmp_path, assigned_worker_id=_WORKER, resolved_jar=missing)
    community, server = _scope()
    files = {"server.properties": b"motd=hi"}
    asyncio.run(_publish(storage, community, server, files))
    with client:
        resp = client.get(_url(community, server, "working-set"), headers=_hydrating())
    assert resp.status_code == 200
    assert _read_tar(resp.content) == files


# --- Cache-Control on the data-plane transfers (issue #2593) ----------------
# The hydrate bodies are mutable per-server working sets whose generation
# advances; the cross-host topology (#2591) admits an operator-configured or
# non-conforming intermediary that RFC 9111 Section 3.5 does not bind, so the
# responses declare ``no-store`` to keep a cache from serving a stale generation
# (a world rollback). Both header dicts are covered: the streaming branch (a
# published server) and the generation-0 branch (an unpublished 204).
def test_hydrate_published_declares_no_store(tmp_path: Path) -> None:
    client, storage = _setup(tmp_path, assigned_worker_id=_WORKER)
    community, server = _scope()
    files = {"server.properties": b"motd=hi"}
    asyncio.run(_publish(storage, community, server, files))
    with client:
        resp = client.get(_url(community, server, "working-set"), headers=_hydrating())
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"


def test_hydrate_unpublished_declares_no_store(tmp_path: Path) -> None:
    client, _ = _setup(tmp_path, assigned_worker_id=_WORKER)
    community, server = _scope()
    with client:
        resp = client.get(_url(community, server, "working-set"), headers=_hydrating())
    assert resp.status_code == 204
    assert resp.headers["cache-control"] == "no-store"


def test_snapshot_publishes_atomically(tmp_path: Path) -> None:
    import asyncio

    client, storage = _setup(tmp_path)
    community, server = _scope()
    body = _tar_bytes({"world/level.dat": b"new-world"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"), content=body, headers=_auth()
        )
    assert resp.status_code == 204

    # The published working set is exactly what was uploaded.
    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    published = asyncio.run(_read())
    assert _read_tar(published) == {"world/level.dat": b"new-world"}


def test_snapshot_past_the_anonymous_body_limit_is_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    # The Worker credential keeps the route's own limit (issue #3561): the body
    # limit reads the configured credential, which the shared app has none of.
    monkeypatch.setattr(dependencies, "get_worker_credential", lambda _r: _CREDENTIAL)
    client, storage = _setup(tmp_path)
    community, server = _scope()
    level = os.urandom(4 * ANONYMOUS_MAX_REQUEST_BODY_BYTES)
    body = _tar_bytes({"world/level.dat": level})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"), content=body, headers=_auth()
        )
    assert resp.status_code == 204

    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    assert _read_tar(asyncio.run(_read())) == {"world/level.dat": level}


# 13 real fsyncs on the fs backend. Under heavy IO load a 12-fsync test hit
# the suite-wide 120 s cap: at least 10 s per fsync on average (issue #3651).
# Budget: 10 s per fsync plus 30 s of other work.
@pytest.mark.timeout(13 * 10 + 30)
def test_snapshot_matching_base_generation_publishes(tmp_path: Path) -> None:
    # Issue #847 publish-time generation guard: a Worker that declares the store's
    # CURRENT generation as its base is publishing on top of the latest state, so
    # the publish is allowed.
    import asyncio

    client, storage = _setup(tmp_path)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"keep.txt": b"gen1"}))
    current = asyncio.run(
        storage.current_generation(CommunityId(community), ServerId(server))
    )

    body = _tar_bytes({"world/level.dat": b"gen2"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers={**_auth(), "X-Working-Set-Base-Generation": str(current)},
        )
    assert resp.status_code == 204

    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    assert _read_tar(asyncio.run(_read())) == {"world/level.dat": b"gen2"}


# 13 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(13 * 10 + 30)
def test_snapshot_base_above_current_cannot_move_the_store_generation(
    tmp_path: Path,
) -> None:
    # Issue #3336: the base a Worker declares is read from a marker the server's
    # own code can rewrite, so it can be any number. It is only ever compared
    # (base < current, the #847 guard): a forged base far above current is not
    # refused, and the generation the publish mints is still current + 1 — the
    # store's counter is derived server-side and never takes the declared value.
    import asyncio

    client, storage = _setup(tmp_path)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"keep.txt": b"gen1"}))
    scope = (CommunityId(community), ServerId(server))
    current = asyncio.run(storage.current_generation(*scope))

    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=_tar_bytes({"world/level.dat": b"gen2"}),
            headers={**_auth(), "X-Working-Set-Base-Generation": str(2**64 - 1)},
        )

    assert resp.status_code == 204
    assert resp.headers["X-Working-Set-Generation"] == str(current + 1)
    assert asyncio.run(storage.current_generation(*scope)) == current + 1


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
def test_snapshot_stale_base_from_different_publisher_is_refused(
    tmp_path: Path,
) -> None:
    # Issue #847 publish-time generation guard (bug 3): an A->B->A stale-scratch
    # publish. Worker B published the current generation; Worker A then returns with
    # a leftover scratch hydrated from the OLDER generation and tries to publish. The
    # store's current was published by a DIFFERENT worker (B), so A's stale publish is
    # refused (409 stale_generation) BEFORE staging — the prior authoritative copy is
    # untouched.
    import asyncio

    worker_a = str(uuid.uuid4())
    worker_b = str(uuid.uuid4())

    client, storage = _setup(tmp_path)
    community, server = _scope()
    # A published gen1, then B published gen2 (the current authoritative copy).
    asyncio.run(_publish(storage, community, server, {"k": b"g1"}, publisher=worker_a))
    asyncio.run(_publish(storage, community, server, {"k": b"g2"}, publisher=worker_b))
    current = asyncio.run(
        storage.current_generation(CommunityId(community), ServerId(server))
    )

    body = _tar_bytes({"world/level.dat": b"stale"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            # A declares the OLDER base it still holds and its own id.
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": str(current - 1),
                "X-Worker-Id": worker_a,
            },
        )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "stale_generation"

    # B's authoritative copy survives the refused publish.
    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    assert _read_tar(asyncio.run(_read())) == {"k": b"g2"}


# 19 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(19 * 10 + 30)
def test_snapshot_stale_base_from_same_publisher_self_heals(tmp_path: Path) -> None:
    # Issue #847 publish-time generation guard (bug 3): a LOST publish response. The
    # worker published gen N+1 (store advanced) but the HTTP response was lost, so its
    # local marker stayed at base N. Its next publish declares base N < current N+1 —
    # but it is the SAME worker that produced current, so refusing would wedge it
    # forever. The guard allows a stale publish from the publisher of current, so the
    # lost-response case self-heals (the publish lands and advances the store again).
    import asyncio

    worker = str(uuid.uuid4())

    client, storage = _setup(tmp_path)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"k": b"g1"}, publisher=worker))
    asyncio.run(_publish(storage, community, server, {"k": b"g2"}, publisher=worker))
    current = asyncio.run(
        storage.current_generation(CommunityId(community), ServerId(server))
    )

    body = _tar_bytes({"world/level.dat": b"republished"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            # Same worker re-publishing with its stale base after a lost response.
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": str(current - 1),
                "X-Worker-Id": worker,
            },
        )
    assert resp.status_code == 204

    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    assert _read_tar(asyncio.run(_read())) == {"world/level.dat": b"republished"}


# 20 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(20 * 10 + 30)
def test_snapshot_in_flight_stale_publish_refused_after_restore(
    tmp_path: Path,
) -> None:
    # Issue #873 restore-clobber window: a worker published the current generation,
    # then an API restore replaced ``current/`` (bumping the generation and stamping
    # the RESTORE_PUBLISHER sentinel). A final snapshot from that worker is still in
    # flight, declaring its OLD base generation. Because the restore bumped the
    # generation AND recorded a DIFFERENT publisher (the sentinel), the publish guard
    # refuses (409 stale_generation) — the just-restored data is NOT clobbered.
    import asyncio

    worker = str(uuid.uuid4())

    client, storage = _setup(tmp_path)
    community, server = _scope()
    c, s = CommunityId(community), ServerId(server)

    # The worker published gen1, captured as a backup we will restore later.
    asyncio.run(_publish(storage, community, server, {"k": b"g1"}, publisher=worker))
    key: BackupKey = asyncio.run(storage.create_backup_from_current(c, s))
    # The worker advanced to gen2 (its scratch is now at gen2).
    asyncio.run(_publish(storage, community, server, {"k": b"g2"}, publisher=worker))
    base = asyncio.run(storage.current_generation(c, s))

    # An API restore of the gen1 backup replaces current/ and bumps the generation.
    asyncio.run(storage.restore_backup(c, s, key))

    # The worker's in-flight final snapshot declares its base (gen2) and own id.
    body = _tar_bytes({"k": b"in-flight"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": str(base),
                "X-Worker-Id": worker,
            },
        )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "stale_generation"

    # The restored data survives the refused publish (not clobbered).
    async def _read() -> bytes:
        return b"".join([chunk async for chunk in storage.open_hydrate_source(c, s)])

    assert _read_tar(asyncio.run(_read())) == {"k": b"g1"}


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
def test_snapshot_in_flight_stale_publish_refused_after_edit(tmp_path: Path) -> None:
    # Issue #889 edit-clobber window (the issue's direction 2): a worker published the
    # current generation, then an authoritative API file edit mutated ``current/`` in
    # place. The SAME worker's final snapshot is still in flight, declaring its OLD base
    # generation — and crucially the worker WAS the last publisher, so before the fix
    # the guard (base == current, same publisher) would PASS and clobber the edit. The
    # edit now bumps the generation AND stamps the API_EDIT_PUBLISHER sentinel, so the
    # in-flight snapshot sees base < current published by a DIFFERENT publisher and the
    # guard refuses it (409 stale_generation) — the edit survives.
    import asyncio

    worker = str(uuid.uuid4())

    client, storage = _setup(tmp_path)
    community, server = _scope()
    c, s = CommunityId(community), ServerId(server)

    # The worker published, and is the recorded publisher; its scratch is at this gen.
    asyncio.run(_publish(storage, community, server, {"k": b"snap"}, publisher=worker))
    base = asyncio.run(storage.current_generation(c, s))

    # An authoritative API edit mutates current/ in place and bumps the generation.
    asyncio.run(storage.write_file(c, s, RelPath("k"), b"edited"))

    # The worker's in-flight final snapshot declares its base (pre-edit gen) and own id.
    body = _tar_bytes({"k": b"in-flight"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": str(base),
                "X-Worker-Id": worker,
            },
        )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "stale_generation"

    # The edited data survives the refused publish (not clobbered).
    async def _read() -> bytes:
        return b"".join([chunk async for chunk in storage.open_hydrate_source(c, s)])

    assert _read_tar(asyncio.run(_read())) == {"k": b"edited"}


# 14 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(14 * 10 + 30)
def test_snapshot_refused_when_edit_lands_during_upload_window(
    tmp_path: Path,
) -> None:
    # Issue #899: the pre-stream guard PASSES (the worker declares the store's current
    # base), but an at-rest edit lands DURING the upload window — after the guard read
    # current and before commit. The commit-time expected-base re-check catches the
    # advance and refuses (409 stale_generation, the same contract as the pre-stream
    # refusal); the staging is discarded and the just-edited current survives.
    import asyncio

    worker = str(uuid.uuid4())

    client, storage = _setup(tmp_path)
    community, server = _scope()
    c, s = CommunityId(community), ServerId(server)

    asyncio.run(_publish(storage, community, server, {"k": b"snap"}, publisher=worker))
    base = asyncio.run(storage.current_generation(c, s))

    # Simulate the at-rest edit landing in the upload window by hooking the guard's
    # settled_generation read: the FIRST call (the guard) returns the base, then
    # mutates current/ in place so the store advances past it before the commit's
    # re-check. The commit re-reads the now-advanced generation and refuses.
    real_settled_generation = storage.settled_generation
    edited = False

    async def _hooked_settled_generation(
        community_id: CommunityId, server_id: ServerId
    ) -> int:
        nonlocal edited
        value = await real_settled_generation(community_id, server_id)
        if not edited:
            edited = True
            await storage.write_file(c, s, RelPath("k"), b"edited-mid-upload")
        return value

    storage.settled_generation = _hooked_settled_generation  # type: ignore[method-assign]

    body = _tar_bytes({"k": b"in-flight"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers={
                **_auth(),
                # The worker declares the CURRENT base — the pre-stream guard passes.
                "X-Working-Set-Base-Generation": str(base),
                "X-Worker-Id": worker,
            },
        )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "stale_generation"

    storage.settled_generation = real_settled_generation  # type: ignore[method-assign]

    # The edit that landed in the window survives; the stale worker upload is discarded.
    async def _read() -> bytes:
        return b"".join([chunk async for chunk in storage.open_hydrate_source(c, s)])

    assert _read_tar(asyncio.run(_read())) == {"k": b"edited-mid-upload"}


# 14 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(14 * 10 + 30)
def test_snapshot_refused_when_edit_lands_during_upload_window_without_base_header(
    tmp_path: Path,
) -> None:
    # Issue #920 finding 2: a publish that declares NO base generation (older worker /
    # never hydrated) must STILL get the commit-time re-check — the expected base is
    # derived server-side from the guard's reading regardless of the header, so the
    # upload-window clobber is closed on this route too. Previously the no-base path
    # passed expected_base=None and skipped the re-check, leaving the window open.
    import asyncio

    client, storage = _setup(tmp_path)
    community, server = _scope()
    c, s = CommunityId(community), ServerId(server)

    asyncio.run(_publish(storage, community, server, {"k": b"snap"}))
    base = asyncio.run(storage.current_generation(c, s))

    # Same upload-window hook as the declared-base test: the guard's settled_generation
    # read returns the base, then mutates current/ in place so the store advances before
    # the commit's re-check.
    real_settled_generation = storage.settled_generation
    edited = False

    async def _hooked_settled_generation(
        community_id: CommunityId, server_id: ServerId
    ) -> int:
        nonlocal edited
        value = await real_settled_generation(community_id, server_id)
        if not edited:
            edited = True
            await storage.write_file(c, s, RelPath("k"), b"edited-mid-upload")
        return value

    storage.settled_generation = _hooked_settled_generation  # type: ignore[method-assign]

    body = _tar_bytes({"k": b"in-flight"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            # No X-Working-Set-Base-Generation header: the no-base-claim route.
            content=body,
            headers=_auth(),
        )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "stale_generation"
    # The 409 carries the guard-time current (= expected_base) as base_generation.
    assert resp.json()["base_generation"] == base

    storage.settled_generation = real_settled_generation  # type: ignore[method-assign]

    # The edit that landed in the window survives; the stale worker upload is discarded.
    async def _read() -> bytes:
        return b"".join([chunk async for chunk in storage.open_hydrate_source(c, s)])

    assert _read_tar(asyncio.run(_read())) == {"k": b"edited-mid-upload"}


# 14 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(14 * 10 + 30)
def test_snapshot_refused_when_delete_prunes_store_during_upload_window(
    tmp_path: Path,
) -> None:
    # Issue #921: a concurrent delete prunes the store DURING the upload window. The
    # pre-stream guard passes (the worker declares the store's current base), then a
    # delete advances the generation and discards the working set before the
    # commit's re-check (#3434). The re-check finds the generation moved and no live
    # snapshot, so the commit raises PrunedStoreError — a distinct 409
    # ``deleted_during_upload``
    # that names the concurrent delete, NOT the misleading ``stale_generation``
    # ("generation advanced") the generic advance path uses.
    import asyncio

    worker = str(uuid.uuid4())

    client, storage = _setup(tmp_path)
    community, server = _scope()
    c, s = CommunityId(community), ServerId(server)

    asyncio.run(_publish(storage, community, server, {"k": b"snap"}, publisher=worker))
    base = asyncio.run(storage.current_generation(c, s))

    # Simulate the concurrent delete landing in the upload window by hooking the
    # guard's settled_generation read: the FIRST call (the guard) returns the base,
    # then prunes the store (as DeleteServer's retention prune does) before the
    # commit's re-check.
    real_settled_generation = storage.settled_generation
    pruned = False

    async def _hooked_settled_generation(
        community_id: CommunityId, server_id: ServerId
    ) -> int:
        nonlocal pruned
        value = await real_settled_generation(community_id, server_id)
        if not pruned:
            pruned = True
            await storage.prune_to_final_snapshot(c, s)
        return value

    storage.settled_generation = _hooked_settled_generation  # type: ignore[method-assign]

    body = _tar_bytes({"k": b"in-flight"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers={
                **_auth(),
                # The worker declares the CURRENT base — the pre-stream guard passes.
                "X-Working-Set-Base-Generation": str(base),
                "X-Worker-Id": worker,
            },
        )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "deleted_during_upload"

    storage.settled_generation = real_settled_generation  # type: ignore[method-assign]


def _fs_storage(tmp_path: Path) -> Storage:
    return FsStorage(tmp_path)


def _object_storage(tmp_path: Path) -> Storage:
    del tmp_path
    return ObjectStorage(fake_s3_factory(FakeS3Store()))


@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
def test_first_upload_refused_when_delete_prunes_never_published_store(
    tmp_path: Path, make_storage: Callable[[Path], Storage]
) -> None:
    # Issue #3439: the never-published twin of the test above. The first upload's
    # guard reads generation 0, then a delete prunes the store before the commit. The
    # prune must fence that commit exactly as it does for a published store, or the
    # first publish lands on a server being deleted.
    worker = str(uuid.uuid4())
    client, _ = _setup(tmp_path)
    storage = make_storage(tmp_path)
    _shared_app.dependency_overrides[get_storage] = lambda: storage
    community, server = _scope()
    c, s = CommunityId(community), ServerId(server)

    real_settled_generation = storage.settled_generation
    pruned = False

    async def _hooked_settled_generation(
        community_id: CommunityId, server_id: ServerId
    ) -> int:
        nonlocal pruned
        value = await real_settled_generation(community_id, server_id)
        if not pruned:
            pruned = True
            await storage.prune_to_final_snapshot(c, s)
        return value

    storage.settled_generation = _hooked_settled_generation  # type: ignore[method-assign]

    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=_tar_bytes({"k": b"first"}),
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": "0",
                "X-Worker-Id": worker,
            },
        )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "deleted_during_upload"
    assert resp.json()["base_generation"] == 0


def _post_snapshot_with_hook(
    tmp_path: Path,
    storage: Storage,
    *,
    published: bool,
    after_write: Callable[
        [Storage, SnapshotHandle, CommunityId, ServerId], Awaitable[None]
    ],
) -> tuple[int, dict[str, object]]:
    """POST a snapshot, running ``after_write`` once the body is staged.

    The hook lands after the guard and the staging stream and before the commit,
    inside the upload window.
    """

    worker = str(uuid.uuid4())
    client, _ = _setup(tmp_path)
    _shared_app.dependency_overrides[get_storage] = lambda: storage
    community, server = _scope()
    c, s = CommunityId(community), ServerId(server)

    async def _publish_first() -> None:
        handle = await storage.begin_snapshot(c, s)

        async def _stream() -> AsyncIterator[bytes]:
            yield _tar_bytes({"k": b"snap"})

        await storage.write_snapshot(handle, _stream())
        await storage.commit_snapshot(handle, publisher=worker)

    if published:
        asyncio.run(_publish_first())
    base = asyncio.run(storage.current_generation(c, s))

    real_write_snapshot = storage.write_snapshot

    async def _hooked_write_snapshot(
        handle: SnapshotHandle,
        stream: AsyncIterator[bytes],
        *,
        expected_base: int | None = None,
    ) -> None:
        await real_write_snapshot(handle, stream, expected_base=expected_base)
        await after_write(storage, handle, c, s)

    storage.write_snapshot = _hooked_write_snapshot  # type: ignore[method-assign]

    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=_tar_bytes({"k": b"in-flight"}),
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": str(base),
                "X-Worker-Id": worker,
            },
        )
    return resp.status_code, resp.json()


async def _prune(
    storage: Storage, handle: SnapshotHandle, c: CommunityId, s: ServerId
) -> None:
    del handle
    await storage.prune_to_final_snapshot(c, s)


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
@pytest.mark.parametrize("published", [True, False], ids=["published", "unpublished"])
@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
def test_upload_refused_when_delete_prunes_its_staging(
    tmp_path: Path, make_storage: Callable[[Path], Storage], published: bool
) -> None:
    # Issue #3477: a delete's prune that lands after the body is staged removes the
    # staging area (incoming/) along with the working set. The commit then finds no
    # staging to publish. That is the concurrent delete, not an empty upload, so it
    # must answer the same 409 ``deleted_during_upload`` as the commit re-check.
    storage = make_storage(tmp_path)

    status_code, body = _post_snapshot_with_hook(
        tmp_path, storage, published=published, after_write=_prune
    )

    assert status_code == 409
    assert body["reason"] == "deleted_during_upload"
    assert body["base_generation"] == (1 if published else 0)
    # The commit consumed the handle without an endpoint abort: no lease may leak.
    assert storage._active_staging == set()  # type: ignore[attr-defined]


async def _drop_fs_staging(
    storage: Storage, handle: SnapshotHandle, c: CommunityId, s: ServerId
) -> None:
    transfer_id = cast(_FsSnapshotHandle, handle).transfer_id
    shutil.rmtree(cast(FsStorage, storage)._staging_dir(c, s, transfer_id))


async def _drop_object_staging(
    storage: Storage, handle: SnapshotHandle, c: CommunityId, s: ServerId
) -> None:
    object_storage = cast(ObjectStorage, storage)
    transfer_id = cast(_ObjectSnapshotHandle, handle).transfer_id
    incoming = object_storage._incoming_prefix(c, s, transfer_id)
    async with object_storage._client_factory() as client:
        await _delete_prefix(client, incoming)


@pytest.mark.parametrize("published", [True, False], ids=["published", "unpublished"])
@pytest.mark.parametrize(
    ("make_storage", "drop_staging"),
    [(_fs_storage, _drop_fs_staging), (_object_storage, _drop_object_staging)],
    ids=["fs", "object"],
)
def test_upload_with_missing_staging_and_no_prune_stays_empty_snapshot(
    tmp_path: Path,
    make_storage: Callable[[Path], Storage],
    drop_staging: Callable[
        [Storage, SnapshotHandle, CommunityId, ServerId], Awaitable[None]
    ],
    published: bool,
) -> None:
    # Control for the test above (issue #3477): staging that is gone at commit while
    # the store was NOT pruned is still the empty/incomplete transfer, ``400``.
    storage = make_storage(tmp_path)

    status_code, body = _post_snapshot_with_hook(
        tmp_path, storage, published=published, after_write=drop_staging
    )

    assert status_code == 400
    assert body["reason"] == "empty_snapshot"


# Issue #3481: a delete's prune that lands inside one of the upload's own lock-free
# I/O steps, rather than between the stream and the commit as in #3477. Each race
# hook runs its vanish once, the first time the hooked step touches the upload's
# staging, and then lets the real step run against what is left.

# A file and an (empty, healthy) region, so every per-file step has staging to touch.
_RACE_FILES = {"k": b"in-flight", "region/r.0.0.mca": bytes(8192)}

_Race = Callable[[CommunityId, ServerId], None]


def _post_racing_snapshot(
    tmp_path: Path,
    storage: Storage,
    *,
    published: bool,
    race: _Race,
    files: dict[str, bytes] = _RACE_FILES,
) -> tuple[int, dict[str, object]]:
    """POST a snapshot once ``race`` has hooked the step its vanish lands in."""

    worker = str(uuid.uuid4())
    client, _ = _setup(tmp_path)
    _shared_app.dependency_overrides[get_storage] = lambda: storage
    community, server = _scope()
    c, s = CommunityId(community), ServerId(server)

    async def _publish_first() -> None:
        handle = await storage.begin_snapshot(c, s)

        async def _stream() -> AsyncIterator[bytes]:
            yield _tar_bytes({"k": b"snap"})

        await storage.write_snapshot(handle, _stream())
        await storage.commit_snapshot(handle, publisher=worker)

    if published:
        asyncio.run(_publish_first())
    base = asyncio.run(storage.current_generation(c, s))
    race(c, s)

    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=_tar_bytes(files),
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": str(base),
                "X-Worker-Id": worker,
            },
        )
    return resp.status_code, resp.json()


def _unhandled_error(caplog: pytest.LogCaptureFixture) -> type[BaseException]:
    """The type of the one exception the edge logged as unhandled (the 500)."""

    [error] = [r.exc_info[1] for r in caplog.records if r.exc_info]
    assert error is not None
    return type(error)


_FsVanish = Callable[[FsStorage, CommunityId, ServerId], None]


def _fs_prune(storage: FsStorage, c: CommunityId, s: ServerId) -> None:
    # The hooked steps run on a worker thread, as the real prune does.
    with storage._server_lock(c, s):
        storage._prune_to_final_snapshot_inner(c, s)


def _fs_drop_incoming(storage: FsStorage, c: CommunityId, s: ServerId) -> None:
    shutil.rmtree(storage._server_root(c, s) / "incoming")


def _fs_step_target(step: str) -> tuple[object, str]:
    import mc_server_dashboard_api.storage.adapters.fs as fs_mod
    import mc_server_dashboard_api.storage.integrity.region as region_mod

    return {
        # write_snapshot creates its spool inside the staging it just checked.
        "spool_create": (tempfile, "mkstemp"),
        # write_snapshot reopens its spool by path to extract it.
        "spool_reopen": (fs_mod, "_extract_tar_into"),
        # The commit's lock-free steps after its is_dir() check.
        "dir_has_entries": (fs_mod, "_dir_has_entries"),
        "check_working_set": (region_mod, "check_region_file"),
        "fsync_tree": (fs_mod, "_fsync_dir"),
    }[step]


def _fs_race(
    monkeypatch: pytest.MonkeyPatch, storage: FsStorage, step: str, vanish: _FsVanish
) -> _Race:
    def _install(c: CommunityId, s: ServerId) -> None:
        if step == "staging_check":
            # Between begin_snapshot and write_snapshot's staging check.
            real_begin = storage.begin_snapshot

            async def _begin(cc: CommunityId, ss: ServerId) -> SnapshotHandle:
                handle = await real_begin(cc, ss)
                await asyncio.to_thread(vanish, storage, c, s)
                return handle

            monkeypatch.setattr(storage, "begin_snapshot", _begin)
            return
        target, name = _fs_step_target(step)
        real = getattr(target, name)
        fired = False

        def _hooked(*args: object, **kwargs: object) -> object:
            nonlocal fired
            path = Path(str(args[0] if args else kwargs["dir"]))
            if not fired and "incoming" in path.parts:
                fired = True
                vanish(storage, c, s)
            return real(*args, **kwargs)

        monkeypatch.setattr(target, name, _hooked)

    return _install


# Each step with the error its missing staging raises when no prune ran.
_FS_STEP_ERRORS: dict[str, type[BaseException]] = {
    "staging_check": SnapshotHandleError,
    "spool_create": FileNotFoundError,
    "spool_reopen": FileNotFoundError,
    "dir_has_entries": FileNotFoundError,
    "check_working_set": FileNotFoundError,
    "fsync_tree": FileNotFoundError,
}
_FS_STEPS = list(_FS_STEP_ERRORS)


# 13 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(13 * 10 + 30)
@pytest.mark.parametrize("published", [True, False], ids=["published", "unpublished"])
@pytest.mark.parametrize("step", _FS_STEPS)
def test_upload_refused_when_delete_prunes_fs_staging_mid_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, published: bool
) -> None:
    # Issue #3481: the prune removes incoming/<id>/ (spool included) while the upload
    # is still using it. That is the concurrent delete, so it answers the same 409
    # ``deleted_during_upload`` as the commit re-check, not a 500.
    storage = FsStorage(tmp_path)

    status_code, body = _post_racing_snapshot(
        tmp_path,
        storage,
        published=published,
        race=_fs_race(monkeypatch, storage, step, _fs_prune),
    )

    assert status_code == 409
    assert body["reason"] == "deleted_during_upload"
    assert body["base_generation"] == (1 if published else 0)
    assert storage._active_staging == set()


@pytest.mark.parametrize("step", _FS_STEPS)
def test_upload_with_fs_staging_gone_mid_step_and_no_prune_keeps_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    step: str,
) -> None:
    # Control for the test above (issue #3481): staging that vanishes while the
    # store was NOT pruned is still an unexpected missing file, a 500.
    storage = FsStorage(tmp_path)

    status_code, body = _post_racing_snapshot(
        tmp_path,
        storage,
        published=True,
        race=_fs_race(monkeypatch, storage, step, _fs_drop_incoming),
    )

    assert status_code == 500
    assert body["reason"] == "internal_error"
    assert _unhandled_error(caplog) is _FS_STEP_ERRORS[step]


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
@pytest.mark.parametrize("published", [True, False], ids=["published", "unpublished"])
def test_upload_refused_when_delete_prune_empties_staging_before_rmdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, published: bool
) -> None:
    # Issue #3481: the real prune is paused just before it removes the emptied
    # staging directory, so the commit's empty check sees an existing, empty
    # staging rather than a missing one. That is still the concurrent delete, not
    # an empty upload: 409, not 400 ``empty_snapshot``.
    import mc_server_dashboard_api.storage.adapters.fs as fs_mod

    storage = FsStorage(tmp_path)

    def _install(c: CommunityId, s: ServerId) -> None:
        real_dir_has_entries = fs_mod._dir_has_entries
        real_rmdir = os.rmdir
        paused, resume = threading.Event(), threading.Event()
        staging_name: str | None = None
        prune: threading.Thread | None = None

        def _rmdir(path: str, *, dir_fd: int | None = None) -> None:
            # Only the prune's own rmdir of this upload's staging is held.
            if threading.current_thread() is prune and Path(path).name == staging_name:
                paused.set()
                # No timeout (issue #3606): the ``finally`` in _dir_has_entries
                # resumes it on every path once the prune has started.
                resume.wait()
            real_rmdir(path, dir_fd=dir_fd)

        def _dir_has_entries(path: Path) -> bool:
            nonlocal staging_name, prune
            if staging_name is not None or "incoming" not in path.parts:
                return real_dir_has_entries(path)
            staging_name = path.name
            prune = threading.Thread(target=_fs_prune, args=(storage, c, s))
            prune.start()
            try:
                # Generous: the published prune packs and fsyncs final.tar.gz first.
                assert paused.wait(120)
                return real_dir_has_entries(path)
            finally:
                resume.set()
                prune.join(120)

        monkeypatch.setattr(os, "rmdir", _rmdir)
        monkeypatch.setattr(fs_mod, "_dir_has_entries", _dir_has_entries)

    status_code, body = _post_racing_snapshot(
        tmp_path, storage, published=published, race=_install
    )

    assert status_code == 409
    assert body["reason"] == "deleted_during_upload"
    assert body["base_generation"] == (1 if published else 0)
    assert storage._active_staging == set()


@pytest.mark.parametrize("published", [True, False], ids=["published", "unpublished"])
def test_genuinely_empty_upload_stays_empty_snapshot(
    tmp_path: Path, published: bool
) -> None:
    # Control for the test above (issue #3481): an empty upload with no prune is
    # still refused as ``400 empty_snapshot``.
    storage = FsStorage(tmp_path)

    status_code, body = _post_racing_snapshot(
        tmp_path, storage, published=published, race=lambda c, s: None, files={}
    )

    assert status_code == 400
    assert body["reason"] == "empty_snapshot"


_ObjectVanish = Callable[[ObjectStorage, CommunityId, ServerId], Awaitable[None]]


async def _object_prune(storage: ObjectStorage, c: CommunityId, s: ServerId) -> None:
    await storage.prune_to_final_snapshot(c, s)


async def _object_drop_incoming(
    storage: ObjectStorage, c: CommunityId, s: ServerId
) -> None:
    async with storage._client_factory() as client:
        await _delete_prefix(client, storage._server_prefix(c, s) + "incoming/")


def _object_race(
    monkeypatch: pytest.MonkeyPatch,
    storage: ObjectStorage,
    method: str,
    vanish: _ObjectVanish,
) -> _Race:
    def _install(c: CommunityId, s: ServerId) -> None:
        real = getattr(FakeS3Client, method)
        fired = False

        async def _hooked(self: FakeS3Client, key: str, *args: object) -> object:
            nonlocal fired
            if not fired and "/incoming/" in key:
                fired = True
                await vanish(storage, c, s)
            return await real(self, key, *args)

        monkeypatch.setattr(FakeS3Client, method, _hooked)

    return _install


# The commit's lock-free reads of the staged objects: the region gate reads each
# staged region body, and _copy_into_snapshot copies every staged object.
_OBJECT_STEPS = ["get_object", "copy_object"]


@pytest.mark.parametrize("published", [True, False], ids=["published", "unpublished"])
@pytest.mark.parametrize("method", _OBJECT_STEPS)
def test_upload_refused_when_delete_prunes_staged_objects_mid_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str, published: bool
) -> None:
    # Issue #3481: the object twin of the fs test above. The prune deletes the
    # staged objects while the commit reads or copies them outside the lock.
    storage = ObjectStorage(fake_s3_factory(FakeS3Store()))

    status_code, body = _post_racing_snapshot(
        tmp_path,
        storage,
        published=published,
        race=_object_race(monkeypatch, storage, method, _object_prune),
    )

    assert status_code == 409
    assert body["reason"] == "deleted_during_upload"
    assert body["base_generation"] == (1 if published else 0)
    assert storage._active_staging == set()


@pytest.mark.parametrize("method", _OBJECT_STEPS)
def test_upload_with_staged_objects_gone_and_no_prune_keeps_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    method: str,
) -> None:
    # Control for the test above (issue #3481): staged objects that vanish while
    # the store was NOT pruned are still an unexpected missing object, a 500.
    storage = ObjectStorage(fake_s3_factory(FakeS3Store()))

    status_code, body = _post_racing_snapshot(
        tmp_path,
        storage,
        published=True,
        race=_object_race(monkeypatch, storage, method, _object_drop_incoming),
    )

    assert status_code == 500
    assert body["reason"] == "internal_error"
    assert _unhandled_error(caplog) is NotFoundError


class _PointerRemovalFailed(Exception):
    """The injected failure of a prune's live-pointer removal."""


def _fs_storage_failing_pointer_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Storage:
    import mc_server_dashboard_api.storage.adapters.fs as fs_mod

    real_rmtree = fs_mod._rmtree

    def _rmtree(path: Path) -> None:
        if path.name == "current":
            raise _PointerRemovalFailed
        real_rmtree(path)

    monkeypatch.setattr(fs_mod, "_rmtree", _rmtree)
    return FsStorage(tmp_path)


def _object_storage_failing_pointer_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Storage:
    del tmp_path
    real_delete_object = FakeS3Client.delete_object

    async def _delete_object(self: FakeS3Client, key: str) -> None:
        if key.endswith(_POINTER):
            raise _PointerRemovalFailed
        await real_delete_object(self, key)

    monkeypatch.setattr(FakeS3Client, "delete_object", _delete_object)
    return ObjectStorage(fake_s3_factory(FakeS3Store()))


# 16 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(16 * 10 + 30)
@pytest.mark.parametrize(
    "make_storage",
    [_fs_storage_failing_pointer_removal, _object_storage_failing_pointer_removal],
    ids=["fs", "object"],
)
def test_stale_publisher_refused_after_prune_failed_to_remove_pointer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_storage: Callable[[Path, pytest.MonkeyPatch], Storage],
) -> None:
    # A delete's prune that advanced the generation but then failed to remove the
    # live pointer (a failed unlink/DeleteObject, or a crash between the two) leaves
    # the row and B's live working set in place. An unassigned A still holding its
    # older scratch must keep getting the different-publisher refusal, or its upload
    # passes the commit re-check against the advanced generation and overwrites B's
    # working set (PR #3435 review).
    import asyncio

    worker_a, worker_b = str(uuid.uuid4()), str(uuid.uuid4())
    client, _ = _setup(tmp_path, assigned_worker_id=None)
    storage = make_storage(tmp_path, monkeypatch)
    _shared_app.dependency_overrides[get_storage] = lambda: storage
    community, server = _scope()
    c, s = CommunityId(community), ServerId(server)

    async def _publish_as(publisher: str, content: bytes) -> int:
        handle = await storage.begin_snapshot(c, s)

        async def _stream() -> AsyncIterator[bytes]:
            yield _tar_bytes({"k": content})

        await storage.write_snapshot(handle, _stream())
        return await storage.commit_snapshot(handle, publisher=publisher)

    held_by_a = asyncio.run(_publish_as(worker_a, b"from-a"))
    asyncio.run(_publish_as(worker_b, b"from-b"))
    with pytest.raises(_PointerRemovalFailed):
        asyncio.run(storage.prune_to_final_snapshot(c, s))

    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=_tar_bytes({"k": b"stale-from-a"}),
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": str(held_by_a),
                "X-Worker-Id": worker_a,
            },
        )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "stale_generation"


def test_snapshot_length_mismatch_is_not_published(tmp_path: Path) -> None:
    import asyncio

    client, storage = _setup(tmp_path)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"keep.txt": b"prior"}))

    body = _tar_bytes({"world/level.dat": b"partial"})
    # Claim a longer Content-Length than the body actually carries: the streamed
    # byte count will not match, so the snapshot must be refused and the prior
    # authoritative copy preserved (FR-DATA-6).
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers={**_auth(), "Content-Length": str(len(body) + 10)},
        )
    # A truncated body against an over-long Content-Length surfaces as the client
    # request being rejected; either the length-mismatch 400 or the transport
    # aborting the over-claimed read. In both cases the prior snapshot survives.
    assert resp.status_code in (400, 500)

    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    published = asyncio.run(_read())
    assert _read_tar(published) == {"keep.txt": b"prior"}


def test_snapshot_under_declared_length_aborts_mid_stream(tmp_path: Path) -> None:
    import asyncio

    client, storage = _setup(tmp_path)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"keep.txt": b"prior"}))

    body = _tar_bytes({"world/level.dat": b"more-than-declared"})
    # Declare fewer bytes than the body carries: the counter must trip as soon as
    # the streamed count passes the declared length, aborting before the over-long
    # body is spooled in full, and the prior authoritative copy must survive.
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers={**_auth(), "Content-Length": str(len(body) - 10)},
        )
    assert resp.status_code == 400

    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    published = asyncio.run(_read())
    assert _read_tar(published) == {"keep.txt": b"prior"}


def test_snapshot_over_cap_body_aborts_mid_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from mc_server_dashboard_api.dataplane.api import transfers

    # Shrink the cap so a small body can exercise the mid-stream cap abort: the
    # declared length is under the cap (passes the header gate) but the streamed
    # bytes run past it, so the counter must trip to a 413 and preserve the prior
    # snapshot.
    monkeypatch.setattr(transfers, "_MAX_SNAPSHOT_BYTES", 8)

    client, storage = _setup(tmp_path)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"keep.txt": b"prior"}))

    body = b"x" * 64
    # Declare exactly the cap (passes the `> cap` header gate) while the body runs
    # well past it, so the abort can only come from the mid-stream cap check.
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers={**_auth(), "Content-Length": "8"},
        )
    assert resp.status_code == 413

    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    published = asyncio.run(_read())
    assert _read_tar(published) == {"keep.txt": b"prior"}


def test_snapshot_empty_upload_is_rejected_and_not_published(tmp_path: Path) -> None:
    import asyncio

    client, storage = _setup(tmp_path)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"keep.txt": b"prior"}))

    # An empty tar (just the end-of-archive marker, no members) carries a matching
    # Content-Length, so it clears the length gate but stages zero files: a worker
    # packing an empty working set is a bug signal, not a publishable snapshot
    # (STORAGE.md Section 4.1). It must be refused loudly and leave the prior
    # authoritative copy intact.
    body = _tar_bytes({})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"), content=body, headers=_auth()
        )
    assert resp.status_code == 400
    assert resp.json()["reason"] == "empty_snapshot"

    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    published = asyncio.run(_read())
    assert _read_tar(published) == {"keep.txt": b"prior"}


_SetOutage = Callable[[bool], None]


def _fs_storage_with_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Storage, _SetOutage]:
    # A device fault while the commit makes the staged tree durable, the fault the
    # issue measured (issue #4443). The abort's removal still succeeds.
    import mc_server_dashboard_api.storage.adapters.fs as fs_mod

    down = False
    real_fsync_dir = fs_mod._fsync_dir

    def _fsync_dir(path: Path) -> None:
        if down:
            raise OSError(errno.EIO, "injected EIO", str(path))
        real_fsync_dir(path)

    def _set(value: bool) -> None:
        nonlocal down
        down = value

    monkeypatch.setattr(fs_mod, "_fsync_dir", _fsync_dir)
    return FsStorage(tmp_path), _set


def _object_storage_with_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Storage, _SetOutage]:
    # A store that stops answering every call, the abort's delete included.
    del tmp_path, monkeypatch
    faults = Faults()

    def _set(value: bool) -> None:
        if value:
            faults.always()
        else:
            faults.clear()

    return ObjectStorage(faulty_s3_factory(FakeS3Store(), faults)), _set


@pytest.mark.parametrize(
    "make_storage",
    [_fs_storage_with_outage, _object_storage_with_outage],
    ids=["fs", "object"],
)
def test_snapshot_storage_fault_in_the_commit_is_503_storage_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    make_storage: Callable[[Path, pytest.MonkeyPatch], tuple[Storage, _SetOutage]],
) -> None:
    # A store outage that begins as the commit starts (issue #4443) is the
    # transient 503 the restore route gives the same fault, not an unhandled 500,
    # even when the outage fails the abort too.
    client, _ = _setup(tmp_path)
    storage, set_outage = make_storage(tmp_path, monkeypatch)
    _shared_app.dependency_overrides[get_storage] = lambda: storage
    community, server = _scope()
    c, s = CommunityId(community), ServerId(server)

    async def _publish_prior() -> None:
        handle = await storage.begin_snapshot(c, s)

        async def _stream() -> AsyncIterator[bytes]:
            yield _tar_bytes({"keep.txt": b"prior"})

        await storage.write_snapshot(handle, _stream())
        await storage.commit_snapshot(handle)

    asyncio.run(_publish_prior())
    real_commit = storage.commit_snapshot

    async def _commit(*args: Any, **kwargs: Any) -> int:
        set_outage(True)
        return await real_commit(*args, **kwargs)

    monkeypatch.setattr(storage, "commit_snapshot", _commit)

    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=_tar_bytes({"world/level.dat": b"new-world"}),
            headers=_auth(),
        )
    set_outage(False)

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert not [r for r in caplog.records if r.exc_info]

    async def _read() -> bytes:
        return b"".join([chunk async for chunk in storage.open_hydrate_source(c, s)])

    assert _read_tar(asyncio.run(_read())) == {"keep.txt": b"prior"}


@pytest.mark.parametrize(
    "call", ["settled_generation", "current_publisher", "begin_snapshot"]
)
def test_snapshot_storage_fault_before_the_upload_is_503_storage_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    call: str,
) -> None:
    # The route's store calls before the upload answer an outage as the commit
    # does (issue #4443). A base behind ``current`` makes the guard read the
    # current publisher.
    client, storage = _setup(tmp_path)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"keep.txt": b"prior"}))

    async def _down(*args: Any, **kwargs: Any) -> Any:
        raise StorageUnavailableError("injected outage")

    monkeypatch.setattr(storage, call, _down)

    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=_tar_bytes({"world/level.dat": b"new-world"}),
            headers={**_auth(), "X-Working-Set-Base-Generation": "0"},
        )

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert not [r for r in caplog.records if r.exc_info]


def test_snapshot_corrupt_region_is_refused_with_machine_readable_reason(
    tmp_path: Path,
) -> None:
    import asyncio

    client, storage = _setup(tmp_path)
    written = _record_conditions()
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"keep.txt": b"prior"}))

    # A byte-complete upload (clears the length gate) whose ``.mca`` is structurally
    # corrupt — a location entry past EOF, modelling a crash-during-save tear (#703).
    # The content-integrity gate (#739) must refuse the publish with a non-2xx and a
    # machine-readable reason, and leave the prior snapshot. (A merely non-4096-aligned
    # size is the normal unpadded tail under the single rule set, no longer corruption
    # — issue #927 — so the fixture must be a real tear.)
    body = _tar_bytes({"world/region/r.0.0.mca": _corrupt_mca()})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"), content=body, headers=_auth()
        )
    assert resp.status_code == 422
    payload = resp.json()
    assert payload["reason"] == "working_set_corrupt"
    assert payload["corrupt_count"] == 1
    # The refusal is recorded on the server, as the Worker's own check's is
    # (issue #900).
    assert written == [
        (
            community,
            server,
            WorkingSetCondition(reason=WorkingSetConditionReason.CORRUPT),
        )
    ]

    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    published = asyncio.run(_read())
    assert _read_tar(published) == {"keep.txt": b"prior"}


def _unaligned_live_mca(tail: int = 459) -> bytes:
    """A region with the legitimate UNPADDED tail of a 26.x world (#923/#927): an
    8 KiB header plus one chunk in sector 2 ending ``tail`` bytes in, so the size is
    not a 4096 multiple but the trailing chunk fits byte-precisely. The single rule
    set accepts it at every gate."""
    offset = 2
    size = offset * 4096 + tail
    image = bytearray(size)
    image[0:4] = offset.to_bytes(3, "big") + bytes([1])
    length = size - offset * 4096 - 4
    start = offset * 4096
    image[start : start + 4] = length.to_bytes(4, "big")
    image[start + 4] = 2  # zlib.
    return bytes(image)


def _corrupt_mca() -> bytes:
    """A genuinely torn region: a 3-sector aligned file whose location entry points
    past EOF (sector_out_of_bounds). The single rule set refuses it at every gate
    (issue #927)."""
    image = bytearray(3 * 4096)
    image[0:4] = (4).to_bytes(3, "big") + bytes([1])  # offset 4, count 1: past EOF.
    return bytes(image)


def test_snapshot_publishes_unaligned_working_set_without_source_header(
    tmp_path: Path,
) -> None:
    # The #927 acceptance case: a working set whose region has the legitimate unpadded
    # tail of a 26.x world must PUBLISH with NO X-Snapshot-Source header at all (the
    # mode header is removed end-to-end). This is exactly the stop-leg checkpoint the
    # old strict rule refused after a sweep-stop timeout / SIGKILL / crash.
    client, storage = _setup(tmp_path)
    community, server = _scope()
    body = _tar_bytes({"world/region/r.0.0.mca": _unaligned_live_mca()})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers=_auth(),
        )
    assert resp.status_code == 204

    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    published = asyncio.run(_read())
    assert "world/region/r.0.0.mca" in _read_tar(published)


def test_snapshot_refuses_genuinely_corrupt_working_set(tmp_path: Path) -> None:
    # A genuinely torn region (location entry past EOF) is still refused by the
    # content-integrity gate (issue #927: the single rule set's byte-precise check
    # catches realistic tears), and current/ keeps the prior good snapshot.
    client, storage = _setup(tmp_path)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"keep.txt": b"prior"}))

    body = _tar_bytes({"world/region/r.0.0.mca": _corrupt_mca()})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"), content=body, headers=_auth()
        )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "working_set_corrupt"

    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    published = asyncio.run(_read())
    assert _read_tar(published) == {"keep.txt": b"prior"}


# 13 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(13 * 10 + 30)
def test_snapshot_partial_region_loss_is_refused_with_machine_readable_reason(
    tmp_path: Path,
) -> None:
    import asyncio

    client, storage = _setup(tmp_path)
    written = _record_conditions()
    community, server = _scope()
    healthy_mca = bytes(2 * 4096)  # a structurally valid empty region.
    asyncio.run(
        _publish(
            storage,
            community,
            server,
            {
                "world/region/r.0.0.mca": healthy_mca,
                "world/region/r.0.1.mca": healthy_mca,
            },
        )
    )

    # A byte-complete, structurally-clean upload that DROPS a region file from a
    # dimension that still exists (issue #854): the missing-region gate must refuse
    # the publish with 422 ``working_set_incomplete`` and leave the prior snapshot.
    body = _tar_bytes({"world/region/r.0.0.mca": healthy_mca})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"), content=body, headers=_auth()
        )
    assert resp.status_code == 422
    payload = resp.json()
    assert payload["reason"] == "working_set_incomplete"
    assert payload["affected_count"] == 1
    # The recovery (STORAGE.md) needs the LOST NAMES: a bounded per-directory list
    # of the missing region files must be surfaced so the operator can delete them
    # from ``current/`` and re-publish. Here the loss is small, so nothing truncated.
    assert payload["directories"] == [
        {"directory": "world/region", "missing": ["r.0.1.mca"]}
    ]
    assert payload["truncated"] is False
    # The refusal is recorded on the server with the same names (issue #900),
    # for its page to show.
    assert written == [
        (
            community,
            server,
            WorkingSetCondition(
                reason=WorkingSetConditionReason.INCOMPLETE,
                affected_count=1,
                directories=(
                    MissingRegionDirectory(
                        directory="world/region", missing=("r.0.1.mca",)
                    ),
                ),
                truncated=False,
            ),
        )
    ]

    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    published = asyncio.run(_read())
    assert _read_tar(published) == {
        "world/region/r.0.0.mca": healthy_mca,
        "world/region/r.0.1.mca": healthy_mca,
    }


# 13 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(13 * 10 + 30)
def test_a_refusal_naming_a_name_that_is_not_utf8_names_it_escaped(
    tmp_path: Path,
) -> None:
    # A name is bytes, and JSON text and the database's json must be UTF-8: the
    # refusal names it escaped, as the Files tab lists it (issues #4586, #900).
    # It used to answer 500, and the server's page showed nothing.
    client, storage = _setup(tmp_path)
    written = _record_conditions()
    community, server = _scope()
    healthy_mca = bytes(2 * 4096)  # a structurally valid empty region.
    asyncio.run(
        _publish(
            storage,
            community,
            server,
            {
                "w\udcffrld/region/r.0.0.mca": healthy_mca,
                "w\udcffrld/region/r.\udcfe.1.mca": healthy_mca,
            },
        )
    )

    body = _tar_bytes({"w\udcffrld/region/r.0.0.mca": healthy_mca})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"), content=body, headers=_auth()
        )

    assert resp.status_code == 422
    assert resp.json()["directories"] == [
        {"directory": "w\x7fffrld/region", "missing": ["r.\x7ffe.1.mca"]}
    ]
    assert written == [
        (
            community,
            server,
            WorkingSetCondition(
                reason=WorkingSetConditionReason.INCOMPLETE,
                affected_count=1,
                directories=(
                    MissingRegionDirectory(
                        directory="w\x7fffrld/region", missing=("r.\x7ffe.1.mca",)
                    ),
                ),
                truncated=False,
            ),
        )
    ]


def test_a_committed_snapshot_publish_clears_the_working_set_condition(
    tmp_path: Path,
) -> None:
    # Issue #900: a refused publish records the condition, and the next publish
    # that commits clears it.
    client, _ = _setup(tmp_path)
    written = _record_conditions()
    community, server = _scope()
    healthy_mca = bytes(2 * 4096)  # a structurally valid empty region.
    full = {
        "world/region/r.0.0.mca": healthy_mca,
        "world/region/r.0.1.mca": healthy_mca,
    }
    with client:
        first = client.post(
            _url(community, server, "snapshot"),
            content=_tar_bytes(full),
            headers=_auth(),
        )
        refused = client.post(
            _url(community, server, "snapshot"),
            content=_tar_bytes({"world/region/r.0.0.mca": healthy_mca}),
            headers=_auth(),
        )
        committed = client.post(
            _url(community, server, "snapshot"),
            content=_tar_bytes(full),
            headers=_auth(),
        )
    assert [first.status_code, refused.status_code, committed.status_code] == [
        204,
        422,
        204,
    ]
    assert [(c, s, condition is None) for c, s, condition in written] == [
        (community, server, True),
        (community, server, False),
        (community, server, True),
    ]


@pytest.mark.parametrize("refused", [False, True], ids=["committed", "refused"])
def test_a_failed_working_set_condition_write_leaves_the_publish_answer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, refused: bool
) -> None:
    # Issue #900: the write is the server page's, not the publish's. A committed
    # publish answered 500 would have the Worker report a failure for a world
    # the store holds.
    client, _ = _setup(tmp_path)
    community, server = _scope()
    healthy_mca = bytes(2 * 4096)  # a structurally valid empty region.
    full = {
        "world/region/r.0.0.mca": healthy_mca,
        "world/region/r.0.1.mca": healthy_mca,
    }
    with client:
        assert (
            client.post(
                _url(community, server, "snapshot"),
                content=_tar_bytes(full),
                headers=_auth(),
            ).status_code
            == 204
        )

        async def _fail(*_args: object) -> None:
            raise ConnectionError("database unreachable")

        _shared_app.dependency_overrides[get_working_set_condition_writer] = lambda: (
            _fail
        )
        with caplog.at_level(logging.WARNING):
            resp = client.post(
                _url(community, server, "snapshot"),
                content=_tar_bytes(
                    {"world/region/r.0.0.mca": healthy_mca} if refused else full
                ),
                headers=_auth(),
            )
    if refused:
        assert resp.status_code == 422
        assert resp.json()["reason"] == "working_set_incomplete"
    else:
        assert resp.status_code == 204
        assert resp.headers["X-Working-Set-Generation"] == "2"
    assert "working-set condition" in caplog.text


# 22 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(22 * 10 + 30)
@pytest.mark.parametrize(
    ("first", "second"),
    [("refused", "committed"), ("committed", "refused")],
    ids=["refused-then-committed", "committed-then-refused"],
)
def test_overlapping_publishes_leave_the_condition_of_the_later_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    # Issue #4639: two publishes of one server overlap. The one that is first
    # under the storage lock is held in its own step after that lock, where
    # production spends the time: a refused one removes its staging, a committed
    # one the snapshot it superseded. The other runs to its answer meanwhile.
    # The row ends with the condition of the later one.
    import mc_server_dashboard_api.storage.adapters.fs as fs_mod

    # Production admits four transfers at once; one would queue the second
    # publish behind the first.
    client, storage = _setup(tmp_path, transfer_semaphore=asyncio.Semaphore(4))
    written = _record_conditions()
    community, server = _scope()
    healthy_mca = bytes(2 * 4096)  # a structurally valid empty region.
    full = {
        "world/region/r.0.0.mca": healthy_mca,
        "world/region/r.0.1.mca": healthy_mca,
    }
    bodies = {
        "refused": _tar_bytes({"world/region/r.0.0.mca": healthy_mca}),
        "committed": _tar_bytes(full),
    }
    asyncio.run(_publish(storage, community, server, full))

    reached, release = threading.Event(), threading.Event()

    def _held_once(step: Callable[..., Awaitable[None]]) -> Callable[..., Any]:
        async def _step(*args: Any, **kwargs: Any) -> None:
            if not reached.is_set():
                reached.set()
                # No timeout: the ``finally`` below releases it on every path.
                await asyncio.to_thread(release.wait)
            await step(*args, **kwargs)

        return _step

    if first == "refused":
        monkeypatch.setattr(
            storage, "_discard_staging", _held_once(storage._discard_staging)
        )
    else:
        monkeypatch.setattr(
            fs_mod, "_reclaim_superseded", _held_once(fs_mod._reclaim_superseded)
        )

    answers: dict[str, int] = {}

    def _post(which: str) -> None:
        answers[which] = client.post(
            _url(community, server, "snapshot"),
            content=bodies[which],
            headers=_auth(),
        ).status_code

    with client:
        early = threading.Thread(target=_post, args=(first,))
        early.start()
        try:
            # The first publish was decided under the storage lock and released
            # it, and has not written its condition yet.
            assert reached.wait(120)
            _post(second)
        finally:
            release.set()
            early.join(120)

    assert answers == {"refused": 422, "committed": 204}
    later = written[-1][2]
    if second == "committed":
        assert later is None
    else:
        assert later is not None
        assert later.reason is WorkingSetConditionReason.INCOMPLETE


# 36 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(36 * 10 + 30)
def test_snapshot_partial_region_loss_report_dir_list_over_cap_is_truncated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from mc_server_dashboard_api.dataplane.api import transfers

    # Shrink both report caps so the fixture's file count (every staged file is
    # fsync'd) does not scale with the production values; the builder reads them
    # at call time. Distinct values keep a dir/name cap mix-up visible.
    monkeypatch.setattr(transfers, "_MISSING_REGION_DIR_CAP", 3)
    monkeypatch.setattr(transfers, "_MISSING_REGION_NAME_CAP", 2)

    client, storage = _setup(tmp_path)
    community, server = _scope()
    healthy_mca = bytes(2 * 4096)  # a structurally valid empty region.

    # Overflow the DIR cap ALONE: one partial-loss directory past it, while every
    # directory loses a single name (under the name cap), so only the dir cap can
    # set the truncation flag. Two region files per dir (keep one, drop one) is the
    # smallest partial loss; the publish fsyncs every staged file.
    dir_count = transfers._MISSING_REGION_DIR_CAP + 1
    prior: dict[str, bytes] = {}
    for d in range(dir_count):
        for n in range(2):
            prior[f"world/dim{d:03d}/region/r.{n}.0.mca"] = healthy_mca
    asyncio.run(_publish(storage, community, server, prior))

    kept = {f"world/dim{d:03d}/region/r.0.0.mca": healthy_mca for d in range(dir_count)}
    body = _tar_bytes(kept)
    with client:
        resp = client.post(
            _url(community, server, "snapshot"), content=body, headers=_auth()
        )
    assert resp.status_code == 422
    payload = resp.json()
    assert payload["reason"] == "working_set_incomplete"
    assert payload["affected_count"] == dir_count
    # Exactly the first dir-cap directories in the report's (directory-sorted) order.
    assert payload["directories"] == [
        {"directory": f"world/dim{d:03d}/region", "missing": ["r.1.0.mca"]}
        for d in range(transfers._MISSING_REGION_DIR_CAP)
    ]
    assert payload["truncated"] is True


# 24 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(24 * 10 + 30)
def test_snapshot_partial_region_loss_report_name_list_over_cap_is_truncated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from mc_server_dashboard_api.dataplane.api import transfers

    # Shrink both report caps so the fixture's file count (every staged file is
    # fsync'd) does not scale with the production values; the builder reads them
    # at call time. Distinct values keep a dir/name cap mix-up visible.
    monkeypatch.setattr(transfers, "_MISSING_REGION_DIR_CAP", 3)
    monkeypatch.setattr(transfers, "_MISSING_REGION_NAME_CAP", 2)

    client, storage = _setup(tmp_path)
    community, server = _scope()
    healthy_mca = bytes(2 * 4096)

    # Overflow the NAME cap ALONE: dim000 loses one name past the cap, and the
    # report stays under the dir cap, so only the name cap can set the truncation
    # flag. dim001 is an in-cap partial loss that sorts AFTER the overflowing dir,
    # so the flag must survive a later directory that does not overflow.
    name_cap = transfers._MISSING_REGION_NAME_CAP
    prior: dict[str, bytes] = {}
    # dim000: one kept + name_cap + 1 dropped == one lost name past the cap.
    for n in range(name_cap + 2):
        prior[f"world/dim000/region/r.{n}.0.mca"] = healthy_mca
    for n in range(2):
        prior[f"world/dim001/region/r.{n}.0.mca"] = healthy_mca
    asyncio.run(_publish(storage, community, server, prior))

    kept = {
        "world/dim000/region/r.0.0.mca": healthy_mca,
        "world/dim001/region/r.0.0.mca": healthy_mca,
    }
    body = _tar_bytes(kept)
    with client:
        resp = client.post(
            _url(community, server, "snapshot"), content=body, headers=_auth()
        )
    assert resp.status_code == 422
    payload = resp.json()
    assert payload["reason"] == "working_set_incomplete"
    # dim000 surfaces exactly the first name_cap lost names (sorted), not fewer.
    assert payload["directories"] == [
        {
            "directory": "world/dim000/region",
            "missing": [f"r.{n}.0.mca" for n in range(1, name_cap + 1)],
        },
        {"directory": "world/dim001/region", "missing": ["r.1.0.mca"]},
    ]
    assert payload["truncated"] is True


# 29 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(29 * 10 + 30)
def test_snapshot_partial_region_loss_report_exactly_at_cap_not_truncated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from mc_server_dashboard_api.dataplane.api import transfers

    # Shrink both report caps so the fixture's file count (every staged file is
    # fsync'd) does not scale with the production values; the builder reads them
    # at call time. Distinct values keep a dir/name cap mix-up visible.
    monkeypatch.setattr(transfers, "_MISSING_REGION_DIR_CAP", 3)
    monkeypatch.setattr(transfers, "_MISSING_REGION_NAME_CAP", 2)

    client, storage = _setup(tmp_path)
    community, server = _scope()
    healthy_mca = bytes(2 * 4096)

    # Exactly the directory cap of partial-loss dirs so the dir cap does not fire
    # (strict > in the builder). Each dir needs only two region files (keep one,
    # drop one) to be a partial loss under the name cap — the publish fsyncs
    # every staged file, so no dir carries more region files than the boundary needs.
    dir_count = transfers._MISSING_REGION_DIR_CAP
    prior: dict[str, bytes] = {}
    for d in range(dir_count):
        for n in range(2):
            prior[f"world/dim{d:03d}/region/r.{n}.0.mca"] = healthy_mca
    asyncio.run(_publish(storage, community, server, prior))

    # Keep only the first region file of each dir: exactly cap dirs, each a partial
    # loss whose lost-name count stays under the name cap — at the dir cap, not over.
    kept = {f"world/dim{d:03d}/region/r.0.0.mca": healthy_mca for d in range(dir_count)}
    body = _tar_bytes(kept)
    with client:
        resp = client.post(
            _url(community, server, "snapshot"), content=body, headers=_auth()
        )
    assert resp.status_code == 422
    payload = resp.json()
    assert payload["reason"] == "working_set_incomplete"
    # Exactly at cap: all dirs are surfaced and truncated must be False.
    assert len(payload["directories"]) == dir_count
    assert payload["truncated"] is False


# 23 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(23 * 10 + 30)
def test_snapshot_partial_region_loss_report_name_list_exactly_at_cap_not_truncated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from mc_server_dashboard_api.dataplane.api import transfers

    # Shrink both report caps so the fixture's file count (every staged file is
    # fsync'd) does not scale with the production values; the builder reads them
    # at call time. Distinct values keep a dir/name cap mix-up visible.
    monkeypatch.setattr(transfers, "_MISSING_REGION_DIR_CAP", 3)
    monkeypatch.setattr(transfers, "_MISSING_REGION_NAME_CAP", 2)

    client, storage = _setup(tmp_path)
    community, server = _scope()
    healthy_mca = bytes(2 * 4096)

    # Sibling to the dir-cap boundary test above, for the per-directory NAME cap:
    # exactly _MISSING_REGION_NAME_CAP lost names in one directory must be reported
    # in full and NOT truncated (the builder slices on a strict > against the name
    # cap). dim000 sorts first and carries exactly the cap in lost names; a second
    # dir keeps the report multi-directory while staying under the dir cap, so
    # only the name boundary is under test. Minimal fsync footprint (issue #2228):
    # only dim000 stages more than two region files.
    name_cap = transfers._MISSING_REGION_NAME_CAP
    prior: dict[str, bytes] = {}
    # dim000: one kept + exactly name_cap dropped == name_cap lost names (at the cap).
    for n in range(name_cap + 1):
        prior[f"world/dim000/region/r.{n}.0.mca"] = healthy_mca
    # dim001: a second partial-loss dir (two files, drop one) so the report spans more
    # than one directory yet stays below the dir cap.
    for n in range(2):
        prior[f"world/dim001/region/r.{n}.0.mca"] = healthy_mca
    asyncio.run(_publish(storage, community, server, prior))

    # Keep only the first region file of each dir: dim000 loses exactly name_cap
    # names, dim001 loses one.
    kept = {
        "world/dim000/region/r.0.0.mca": healthy_mca,
        "world/dim001/region/r.0.0.mca": healthy_mca,
    }
    body = _tar_bytes(kept)
    with client:
        resp = client.post(
            _url(community, server, "snapshot"), content=body, headers=_auth()
        )
    assert resp.status_code == 422
    payload = resp.json()
    assert payload["reason"] == "working_set_incomplete"
    # Two partial-loss dirs, under the dir cap, so the dir cap does not fire.
    assert len(payload["directories"]) == 2
    dim000 = next(
        entry
        for entry in payload["directories"]
        if entry["directory"] == "world/dim000/region"
    )
    # Exactly at the name cap: all name_cap lost names are surfaced in full.
    assert len(dim000["missing"]) == name_cap
    # Exactly at cap -> not over -> the report is NOT flagged truncated. An off-by-one
    # at the name-cap slice (>= instead of >) would slice dim000's list at the cap and
    # set this flag; the exact-cap pin catches it.
    assert payload["truncated"] is False


def test_snapshot_requires_content_length(tmp_path: Path) -> None:
    client, _ = _setup(tmp_path)
    community, server = _scope()

    # A chunked (no Content-Length) upload is refused by the proven-complete gate.
    def _chunks() -> Iterator[bytes]:
        yield _tar_bytes({"x.txt": b"y"})

    with client:
        resp = client.post(
            _url(community, server, "snapshot"), content=_chunks(), headers=_auth()
        )
    assert resp.status_code == 411


# --- per-chunk idle timeout (issue #1699) ------------------------------------


def test_byte_counter_raises_on_chunk_idle_timeout() -> None:
    """A stalling source triggers _ChunkIdleTimeout after the per-chunk deadline."""
    from mc_server_dashboard_api.dataplane.api.transfers import (
        _ByteCounter,
        _ChunkIdleTimeout,
    )

    async def _stalling_source() -> object:
        yield b"first-chunk"
        # Hang forever on the second chunk — simulates a partitioned worker.
        await asyncio.sleep(3600)
        yield b"never-reached"  # pragma: no cover

    counter = _ByteCounter(
        _stalling_source(),  # type: ignore[arg-type]
        declared=1024,
        chunk_idle_timeout=0.05,
    )

    async def _consume() -> None:
        async for _ in counter.stream():
            pass

    with pytest.raises(_ChunkIdleTimeout):
        asyncio.run(_consume())


def test_byte_counter_normal_stream_unaffected_by_idle_timeout() -> None:
    """A stream that delivers chunks promptly is unaffected by the idle timeout."""
    from mc_server_dashboard_api.dataplane.api.transfers import _ByteCounter

    data = b"hello-world"

    async def _fast_source() -> object:
        yield data

    counter = _ByteCounter(
        _fast_source(),  # type: ignore[arg-type]
        declared=len(data),
        chunk_idle_timeout=5.0,
    )
    chunks: list[bytes] = []

    async def _consume() -> list[bytes]:
        async for chunk in counter.stream():
            chunks.append(chunk)
        return chunks

    asyncio.run(_consume())
    assert b"".join(chunks) == data
    assert counter.count == len(data)


def test_snapshot_chunk_idle_timeout_aborts_staging_and_returns_408(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The endpoint aborts the snapshot handle and returns 408 on chunk idle timeout."""
    from mc_server_dashboard_api.dataplane.api import transfers

    # Shrink the timeout so the test completes fast; the endpoint's body reader
    # will time out on the stalling source injected below.
    monkeypatch.setattr(transfers, "_CHUNK_IDLE_TIMEOUT", 0.05)

    client, storage = _setup(tmp_path)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"keep.txt": b"prior"}))

    # Replace the request body stream with one that stalls after the first chunk.
    # Since TestClient sends all content at once, we monkeypatch _ByteCounter to
    # inject a stalling source regardless of the real request body.
    real_init = transfers._ByteCounter.__init__

    def _stalling_init(
        self: transfers._ByteCounter,
        source: object,
        declared: int,
        **kwargs: object,
    ) -> None:
        async def _stalling() -> object:
            yield b"x" * 10
            await asyncio.sleep(3600)
            yield b"unreachable"  # pragma: no cover

        real_init(self, _stalling(), declared=declared, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(transfers._ByteCounter, "__init__", _stalling_init)

    body = _tar_bytes({"world/level.dat": b"new"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"), content=body, headers=_auth()
        )
    assert resp.status_code == 408
    assert resp.json()["reason"] == "chunk_idle_timeout"

    # The prior authoritative copy survives the aborted upload.
    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    published = asyncio.run(_read())
    assert _read_tar(published) == {"keep.txt": b"prior"}


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
def test_hydrate_resolved_jar_supersedes_stale_embedded_jar(tmp_path: Path) -> None:
    """The resolved JAR must overwrite the stale embedded server.jar in the snapshot.

    Regression test for issue #1942: when a working set embeds its own
    ``server.jar`` (from a prior snapshot), a version change must still take
    effect — the hydrate tar must contain exactly ONE ``server.jar`` with the
    resolved content, not the stale embedded one.
    """
    import asyncio

    jar_bytes = b"PK\x03\x04 resolved JAR B (version 1.22)"
    sha256 = asyncio.run(_store_jar(FsStorage(tmp_path), jar_bytes))

    client, storage = _setup(tmp_path, assigned_worker_id=_WORKER, resolved_jar=sha256)
    community, server = _scope()
    # The working set embeds a STALE server.jar (from a prior snapshot that
    # ran version 1.21). The hydrate must NOT serve it.
    files = {
        "server.jar": b"PK\x03\x04 stale JAR A (version 1.21)",
        "server.properties": b"motd=hi",
        "world/level.dat": b"\x00\x01",
    }
    asyncio.run(_publish(storage, community, server, files))
    with client:
        resp = client.get(_url(community, server, "working-set"), headers=_hydrating())
    assert resp.status_code == 200
    members = _read_tar(resp.content)
    # Exactly one server.jar in the output, carrying the RESOLVED content.
    assert members["server.jar"] == jar_bytes
    # Other working-set files still round-trip.
    assert members["server.properties"] == b"motd=hi"
    assert members["world/level.dat"] == b"\x00\x01"


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
def test_hydrate_generation_header_matches_leased_snapshot(tmp_path: Path) -> None:
    """Issue #1954: the generation header must match the served content.

    Previously, a standalone ``current_generation`` read BEFORE the hydrate stream
    leased the snapshot left a window where a concurrent bump mislabeled the served
    bytes. After the fix, generation is read atomically with the lease, so the header
    always matches the content's generation.
    """
    import asyncio

    client, storage = _setup(tmp_path, assigned_worker_id=_WORKER)
    community, server = _scope()
    c, s = CommunityId(community), ServerId(server)

    asyncio.run(_publish(storage, community, server, {"f": b"v1"}))
    gen1 = asyncio.run(storage.current_generation(c, s))

    with client:
        resp = client.get(_url(community, server, "working-set"), headers=_hydrating())
    assert resp.status_code == 200
    assert resp.headers["X-Working-Set-Generation"] == str(gen1)

    # Publish a second snapshot and verify the generation header advances.
    asyncio.run(_publish(storage, community, server, {"f": b"v2"}))
    gen2 = asyncio.run(storage.current_generation(c, s))
    assert gen2 > gen1

    with client:
        resp = client.get(_url(community, server, "working-set"), headers=_hydrating())
    assert resp.status_code == 200
    assert resp.headers["X-Working-Set-Generation"] == str(gen2)
    assert _read_tar(resp.content) == {"f": b"v2"}


def test_hydrate_generation_header_on_204_is_zero(tmp_path: Path) -> None:
    """On 204 (no published snapshot) the generation header is 0."""
    client, _ = _setup(tmp_path, assigned_worker_id=_WORKER)
    community, server = _scope()
    with client:
        resp = client.get(_url(community, server, "working-set"), headers=_hydrating())
    assert resp.status_code == 204
    assert resp.headers["X-Working-Set-Generation"] == "0"


# --- assignment-aware publisher guard (issue #1703) ----------------------------


# 19 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(19 * 10 + 30)
def test_snapshot_stale_base_from_assigned_worker_is_allowed(tmp_path: Path) -> None:
    # Issue #1703 unwedge: worker A published the current generation (a late final
    # snapshot after being re-placed). Worker B is now the assigned worker and tries
    # to publish with base < current (because A advanced the store after B hydrated).
    # The guard sees current_publisher=A != publisher=B, but B IS the assigned worker,
    # so the publish must be ALLOWED — refusing it would wedge B's entire session.
    import asyncio

    worker_a = str(uuid.uuid4())
    worker_b = str(uuid.uuid4())

    client, storage = _setup(tmp_path, assigned_worker_id=worker_b)
    community, server = _scope()
    # A published gen1, then A published gen2 (late final snapshot).
    asyncio.run(_publish(storage, community, server, {"k": b"g1"}, publisher=worker_a))
    asyncio.run(_publish(storage, community, server, {"k": b"g2"}, publisher=worker_a))
    current = asyncio.run(
        storage.current_generation(CommunityId(community), ServerId(server))
    )

    body = _tar_bytes({"world/level.dat": b"from-b"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": str(current - 1),
                "X-Worker-Id": worker_b,
            },
        )
    assert resp.status_code == 204

    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    assert _read_tar(asyncio.run(_read())) == {"world/level.dat": b"from-b"}


# 19 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(19 * 10 + 30)
@pytest.mark.parametrize(
    ("current_by", "declared", "worker_header"),
    [
        ("other", "stale", True),
        ("other", None, True),
        ("self", "stale", True),
        ("other", "current", True),
        ("other", "stale", False),
    ],
    ids=["stale-base", "no-base", "own-stale-base", "current-base", "no-worker-id"],
)
def test_no_publish_lands_from_an_assigned_worker_not_yet_hydrated(
    tmp_path: Path,
    current_by: str,
    declared: str | None,
    worker_header: bool,
) -> None:
    # Issue #3890: a start kept worker B after B refused its hydrate, so B may
    # hold a leftover scratch older than the store. Nothing it publishes before
    # its hydrate lands under this assignment is accepted, whatever the base
    # header says: a stale base (the #1703 exemption assumed an assigned worker
    # had hydrated), no base (a scratch whose generation marker reads 0, r2
    # finding 2), a stale base whose current B published itself (the lost-response
    # allowance), or the current one. A late final snapshot of B's previous
    # assignment that starts uploading now is refused the same way. A publish
    # that does not name its worker cannot be told from B's. The store stands.
    import asyncio

    worker_a = str(uuid.uuid4())
    worker_b = str(uuid.uuid4())

    client, storage = _setup(
        tmp_path, assigned_worker_id=worker_b, awaiting_hydrate=True
    )
    community, server = _scope()
    publisher = worker_b if current_by == "self" else worker_a
    asyncio.run(_publish(storage, community, server, {"k": b"g1"}, publisher=publisher))
    asyncio.run(_publish(storage, community, server, {"k": b"g2"}, publisher=publisher))
    current = asyncio.run(
        storage.current_generation(CommunityId(community), ServerId(server))
    )
    headers = {**_auth()}
    if declared is not None:
        base = current - 1 if declared == "stale" else current
        headers["X-Working-Set-Base-Generation"] = str(base)
    if worker_header:
        headers["X-Worker-Id"] = worker_b

    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=_tar_bytes({"world/level.dat": b"leftover-on-b"}),
            headers=headers,
        )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "publisher_awaiting_hydrate"

    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    assert _read_tar(asyncio.run(_read())) == {"k": b"g2"}


# 19 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(19 * 10 + 30)
@pytest.mark.parametrize("first", ["unassigned", "another-worker"])
def test_a_placement_between_the_publish_checks_keeps_a_stale_base_refused(
    tmp_path: Path, first: str
) -> None:
    # Issue #3890, r3 review: the pre-upload check reads the assignment once and
    # the stale-base check reads it again, after the store's generation and
    # publisher. A placement on worker B that commits between the two reads is
    # marked, so B's stale base must not get the #1703 exemption at the second
    # read either. Either read alone refuses this publish; the store stands.
    import asyncio

    worker_a = str(uuid.uuid4())
    worker_b = str(uuid.uuid4())
    worker_c = str(uuid.uuid4())

    client, storage = _setup(tmp_path)
    reads: list[None] = []

    async def _assigned(_c: uuid.UUID, _s: uuid.UUID) -> WorkerAssignment | None:
        reads.append(None)
        if len(reads) == 1:
            if first == "unassigned":
                return None
            return WorkerAssignment(worker_id=worker_c, awaiting_hydrate=False)
        return WorkerAssignment(worker_id=worker_b, awaiting_hydrate=True)

    _shared_app.dependency_overrides[get_assigned_worker_lookup] = lambda: _assigned
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"k": b"g1"}, publisher=worker_a))
    asyncio.run(_publish(storage, community, server, {"k": b"g2"}, publisher=worker_a))
    current = asyncio.run(
        storage.current_generation(CommunityId(community), ServerId(server))
    )

    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=_tar_bytes({"world/level.dat": b"leftover-on-b"}),
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": str(current - 1),
                "X-Worker-Id": worker_b,
            },
        )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "stale_generation"
    assert len(reads) == 2
    assert _read_tar(_published(storage, community, server)) == {"k": b"g2"}


# 19 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(19 * 10 + 30)
def test_snapshot_stale_base_from_a_worker_that_is_not_assigned_is_refused_early(
    tmp_path: Path,
) -> None:
    # The A->B->A guard against a worker that is not the assigned one (issue
    # #1703): worker C's stale base is refused before the upload, as
    # stale_generation, while B holds the assignment. The commit-time fence would
    # refuse it after the upload too, as publisher_not_assigned.
    import asyncio

    worker_a = str(uuid.uuid4())
    worker_b = str(uuid.uuid4())
    worker_c = str(uuid.uuid4())

    client, storage = _setup(tmp_path, assigned_worker_id=worker_b)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"k": b"g1"}, publisher=worker_a))
    asyncio.run(_publish(storage, community, server, {"k": b"g2"}, publisher=worker_a))
    current = asyncio.run(
        storage.current_generation(CommunityId(community), ServerId(server))
    )

    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=_tar_bytes({"world/level.dat": b"from-c"}),
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": str(current - 1),
                "X-Worker-Id": worker_c,
            },
        )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "stale_generation"


def test_snapshot_commit_fenced_when_assignment_moved_during_upload(
    tmp_path: Path,
) -> None:
    # Issue #1703 fence: worker A's upload starts with base==current (pre-stream guard
    # passes). During the upload the server is re-placed on B (assignment changed).
    # At commit time the fence re-reads the assignment: assigned=B != publisher=A, so
    # the staging is aborted and A's late commit never wedges B's session.
    import asyncio

    worker_a = str(uuid.uuid4())
    worker_b = str(uuid.uuid4())

    # The assignment lookup is hooked to return worker_b (simulating re-placement
    # during the upload window). The pre-stream guard passes because base==current.
    client, storage = _setup(tmp_path, assigned_worker_id=worker_b)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"k": b"g1"}, publisher=worker_a))
    current = asyncio.run(
        storage.current_generation(CommunityId(community), ServerId(server))
    )

    body = _tar_bytes({"world/level.dat": b"late-from-a"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": str(current),
                "X-Worker-Id": worker_a,
            },
        )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "publisher_not_assigned"

    # The prior authoritative copy survives.
    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    assert _read_tar(asyncio.run(_read())) == {"k": b"g1"}


# 13 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(13 * 10 + 30)
@pytest.mark.parametrize(
    "spell",
    [
        str.upper,
        lambda w: w.replace("-", ""),
        lambda w: f"urn:uuid:{w}",
        lambda w: f"{{{w}}}",
        lambda w: f"urn:uuid:{{{w}}}",
    ],
    ids=["upper", "hyphenless", "urn", "braced", "urn-braced"],
)
def test_snapshot_non_canonical_publisher_matches_the_assigned_worker(
    tmp_path: Path, spell: Callable[[str], str]
) -> None:
    # Issue #3542: a Worker may register under any spelling of its UUID, while the
    # assignment is read back canonically from the uuid column. The header is
    # parsed as registration parses the id, so the commit fence sees the same
    # Worker and the publisher is recorded canonically.
    import asyncio

    worker = str(uuid.uuid4())

    client, storage = _setup(tmp_path, assigned_worker_id=worker)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"k": b"g1"}, publisher=worker))
    current = asyncio.run(
        storage.current_generation(CommunityId(community), ServerId(server))
    )

    body = _tar_bytes({"world/level.dat": b"from-spelling"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": str(current),
                "X-Worker-Id": spell(worker),
            },
        )
    assert resp.status_code == 204
    assert (
        asyncio.run(storage.current_publisher(CommunityId(community), ServerId(server)))
        == worker
    )


@pytest.mark.parametrize("header", ["not-a-uuid", ""])
def test_snapshot_malformed_publisher_is_422_and_publishes_nothing(
    tmp_path: Path, header: str
) -> None:
    # A value registration would refuse names no Worker (issue #3542): the
    # publish is refused in the unified validation shape and the store is
    # untouched.
    import asyncio

    worker = str(uuid.uuid4())

    client, storage = _setup(tmp_path, assigned_worker_id=worker)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"k": b"g1"}, publisher=worker))
    current = asyncio.run(
        storage.current_generation(CommunityId(community), ServerId(server))
    )

    body = _tar_bytes({"world/level.dat": b"from-malformed"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": str(current),
                "X-Worker-Id": header,
            },
        )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "validation_error"
    assert resp.json()["errors"][0]["loc"] == ["header", "X-Worker-Id"]
    assert (
        asyncio.run(
            storage.current_generation(CommunityId(community), ServerId(server))
        )
        == current
    )


# 13 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(13 * 10 + 30)
def test_snapshot_late_publish_after_clear_with_no_replacement_still_lands(
    tmp_path: Path,
) -> None:
    # Regression guard: when no worker is currently assigned (the stale-stop arm
    # cleared the assignment, and no new placement happened yet), a publish from the
    # old worker must still land — the fence is permissive when assigned is None,
    # because refusing would discard the final snapshot the held-assignment window
    # was designed to protect. This case is the normal path for a stop whose final
    # snapshot completes within the grace window.
    import asyncio

    worker_a = str(uuid.uuid4())

    # assigned_worker_id=None simulates the cleared-no-replacement state.
    client, storage = _setup(tmp_path, assigned_worker_id=None)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"k": b"g1"}, publisher=worker_a))
    current = asyncio.run(
        storage.current_generation(CommunityId(community), ServerId(server))
    )

    body = _tar_bytes({"world/level.dat": b"final-from-a"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": str(current),
                "X-Worker-Id": worker_a,
            },
        )
    assert resp.status_code == 204

    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    assert _read_tar(asyncio.run(_read())) == {"world/level.dat": b"final-from-a"}


# --- the assignment fence under the publish lock (issue #3544) ----------------
# The commit's slow step before the publish lock (the fs staging fsync, the
# object copy) runs after the pre-commit fence passed. Each stall hook runs
# ``during_stall`` once, inside that step, standing in for the release of the
# publisher's hold and the re-placement that land while it stalls.

_Stall = Callable[[pytest.MonkeyPatch, Callable[[], None]], None]


def _stall_fs_fsync(
    monkeypatch: pytest.MonkeyPatch, during_stall: Callable[[], None]
) -> None:
    import mc_server_dashboard_api.storage.adapters.fs as fs_mod

    real_fsync_tree = fs_mod._fsync_tree

    def _fsync_tree(root: Path) -> None:
        during_stall()
        real_fsync_tree(root)

    monkeypatch.setattr(fs_mod, "_fsync_tree", _fsync_tree)


def _stall_object_copy(
    monkeypatch: pytest.MonkeyPatch, during_stall: Callable[[], None]
) -> None:
    real_copy_object = FakeS3Client.copy_object
    fired = False

    async def _copy_object(self: FakeS3Client, src_key: str, dst_key: str) -> None:
        nonlocal fired
        if not fired and "/incoming/" in src_key:
            fired = True
            during_stall()
        await real_copy_object(self, src_key, dst_key)

    monkeypatch.setattr(FakeS3Client, "copy_object", _copy_object)


async def _staging_left(storage: Storage, c: CommunityId, s: ServerId) -> list[str]:
    """Staged bytes, or snapshots no pointer names, left under the server."""

    if isinstance(storage, FsStorage):
        incoming = storage._server_root(c, s) / "incoming"
        return sorted(p.name for p in incoming.iterdir()) if incoming.is_dir() else []
    object_storage = cast(ObjectStorage, storage)
    server_prefix = object_storage._server_prefix(c, s)
    async with object_storage._client_factory() as client:
        live = await object_storage._read_pointer(client, server_prefix)
        objects = await client.list_objects(server_prefix)
    return [
        o.key
        for o in objects
        if "/incoming/" in o.key
        or ("/snapshots/" in o.key and (live is None or not o.key.startswith(live)))
    ]


def _post_snapshot_reassigned_mid_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    storage: Storage,
    stall: _Stall,
    *,
    publisher: str,
    assigned_after_stall: str,
) -> tuple[int, dict[str, object], CommunityId, ServerId]:
    """POST ``publisher``'s snapshot, reassigning the server while its commit stalls."""

    client, _ = _setup(tmp_path)
    _shared_app.dependency_overrides[get_storage] = lambda: storage
    assigned = publisher

    async def _assigned(_c: uuid.UUID, _s: uuid.UUID) -> WorkerAssignment | None:
        return WorkerAssignment(worker_id=assigned, awaiting_hydrate=False)

    _shared_app.dependency_overrides[get_assigned_worker_lookup] = lambda: _assigned
    community, server = _scope()
    c, s = CommunityId(community), ServerId(server)

    async def _publish_first() -> None:
        handle = await storage.begin_snapshot(c, s)

        async def _stream() -> AsyncIterator[bytes]:
            yield _tar_bytes({"k": b"snap"})

        await storage.write_snapshot(handle, _stream())
        await storage.commit_snapshot(handle, publisher=publisher)

    asyncio.run(_publish_first())

    def _reassign() -> None:
        nonlocal assigned
        assigned = assigned_after_stall

    stall(monkeypatch, _reassign)
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=_tar_bytes({"k": b"in-flight"}),
            headers={
                **_auth(),
                "X-Working-Set-Base-Generation": "1",
                "X-Worker-Id": publisher,
            },
        )
    return resp.status_code, resp.json() if resp.content else {}, c, s


async def _hydrate(storage: Storage, c: CommunityId, s: ServerId) -> dict[str, bytes]:
    return _read_tar(
        b"".join([chunk async for chunk in storage.open_hydrate_source(c, s)])
    )


@pytest.mark.parametrize(
    ("make_storage", "stall"),
    [(_fs_storage, _stall_fs_fsync), (_object_storage, _stall_object_copy)],
    ids=["fs", "object"],
)
def test_commit_refused_when_server_is_re_placed_while_it_stalls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_storage: Callable[[Path], Storage],
    stall: _Stall,
) -> None:
    # Issue #3544: A's upload passes the pre-commit fence, then its commit stalls
    # before the publish lock. Meanwhile A's hold is released and the server is
    # placed on B, which hydrates generation 1. The base re-check alone would
    # still pass (a hydrate does not move the generation), so the fence under the
    # lock must refuse A, or generation 2 would land under B's session.
    storage = make_storage(tmp_path)
    worker_a, worker_b = str(uuid.uuid4()), str(uuid.uuid4())

    status_code, body, c, s = _post_snapshot_reassigned_mid_commit(
        tmp_path,
        monkeypatch,
        storage,
        stall,
        publisher=worker_a,
        assigned_after_stall=worker_b,
    )

    assert status_code == 409
    assert body["reason"] == "publisher_not_assigned"
    assert asyncio.run(storage.current_generation(c, s)) == 1
    assert asyncio.run(storage.current_publisher(c, s)) == worker_a
    assert asyncio.run(_hydrate(storage, c, s)) == {"k": b"snap"}
    # The refused commit discarded its staging and released its lease.
    assert storage._active_staging == set()  # type: ignore[attr-defined]
    assert asyncio.run(_staging_left(storage, c, s)) == []


# 12 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(12 * 10 + 30)
@pytest.mark.parametrize(
    ("make_storage", "stall"),
    [(_fs_storage, _stall_fs_fsync), (_object_storage, _stall_object_copy)],
    ids=["fs", "object"],
)
def test_commit_publishes_when_assignment_holds_while_it_stalls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_storage: Callable[[Path], Storage],
    stall: _Stall,
) -> None:
    # Control for the test above (issue #3544): the same stall with A still the
    # assigned worker publishes generation 2.
    storage = make_storage(tmp_path)
    worker_a = str(uuid.uuid4())

    status_code, _, c, s = _post_snapshot_reassigned_mid_commit(
        tmp_path,
        monkeypatch,
        storage,
        stall,
        publisher=worker_a,
        assigned_after_stall=worker_a,
    )

    assert status_code == 204
    assert asyncio.run(storage.current_generation(c, s)) == 2
    assert asyncio.run(_hydrate(storage, c, s)) == {"k": b"in-flight"}
    assert storage._active_staging == set()  # type: ignore[attr-defined]
    assert asyncio.run(_staging_left(storage, c, s)) == []


# --- hydrate send deadline (issue #1822) --------------------------------------


def test_hydrate_send_stall_releases_reader_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled ASGI send triggers _ChunkSendTimeout and releases the lease."""
    from mc_server_dashboard_api.dataplane.api.transfers import (
        _ChunkSendTimeout,
        _DeadlineStreamingResponse,
    )

    client, storage = _setup(tmp_path)
    community, server = _scope()
    # Publish a working set large enough to produce at least one body chunk.
    files = {"world/level.dat": b"x" * 200_000}
    asyncio.run(_publish(storage, community, server, files))

    # Exercise the response's stream_response directly with a stalling send,
    # bypassing middleware (which proxies the send through internal queues).
    # This proves the mechanism: the send deadline fires, the body iterator is
    # closed, and the generator's finally releases the lease.
    async def _drive() -> None:
        hydrate_source = storage.open_hydrate_source(
            CommunityId(community), ServerId(server)
        )
        resp = _DeadlineStreamingResponse(
            hydrate_source,
            server_id=server,
            media_type="application/x-tar",
            send_timeout=0.05,
        )

        from collections.abc import MutableMapping

        async def stalling_send(message: MutableMapping[str, Any]) -> None:
            if message.get("type") == "http.response.body" and message.get("body"):
                await asyncio.sleep(3600)

        with pytest.raises(_ChunkSendTimeout):
            await asyncio.wait_for(resp.stream_response(stalling_send), timeout=5.0)

    asyncio.run(_drive())

    # The reader lease must have been released (the generator's finally ran).
    # FsStorage exposes _leases; an empty dict means all leases are released.
    assert storage._leases == {}


def _published(storage: FsStorage, community: uuid.UUID, server: uuid.UUID) -> bytes:
    async def _read() -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in storage.open_hydrate_source(
                    CommunityId(community), ServerId(server)
                )
            ]
        )

    return asyncio.run(_read())


def test_snapshot_that_is_not_a_tar_is_refused_and_not_published(
    tmp_path: Path,
) -> None:
    # A byte-complete body that does not frame as a tar used to escape as a raw
    # ``tarfile.ReadError`` and answer 500 (issue #3365). It is the client's
    # body that is wrong: 422 ``invalid_archive``, as for an uploaded backup.
    client, storage = _setup(tmp_path)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"keep.txt": b"prior"}))

    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=b"this is not a tar archive" * 100,
            headers=_auth(),
        )

    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_archive"
    assert _read_tar(_published(storage, community, server)) == {"keep.txt": b"prior"}
    assert list(tmp_path.rglob("incoming/*")) == []


@pytest.mark.parametrize(
    "link_type", [tarfile.LNKTYPE, tarfile.SYMTYPE], ids=["hard-link", "symlink"]
)
def test_snapshot_with_a_link_member_is_refused_and_not_published(
    tmp_path: Path, link_type: bytes
) -> None:
    # A link member that stays inside the working set is refused like any other
    # member the extraction does not accept (issue #3371): published, it would
    # come back in every hydrate, which the Worker refuses.
    client, storage = _setup(tmp_path)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"keep.txt": b"prior"}))

    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=tar_with_link_member(link_type),
            headers=_auth(),
        )

    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_archive"
    assert _read_tar(_published(storage, community, server)) == {"keep.txt": b"prior"}
    assert list(tmp_path.rglob("incoming/*")) == []


# A member long enough that its last bytes lie past what the reader decompresses
# to open the archive, yet compressing to a body under the anonymous body limit.
_LONG_MEMBER = bytes(range(256)) * 1024


def _tar_gz_cut_inside_its_member(tail: bytes = b"") -> bytes:
    """A tar.gz whose deflate stream stops in its member's last block, then ``tail``."""

    tar = _tar_bytes({"world/level.dat": _LONG_MEMBER})
    deflate = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    stream = deflate.compress(tar[: len(_LONG_MEMBER)])
    stream += deflate.flush(zlib.Z_SYNC_FLUSH)
    gzip_header = gzip.compress(b"", mtime=0)[:10]
    return gzip_header + stream + tail


# Without the end-of-archive marker, a reader looks for a next header at the end
# of the compressed stream, which is where the trailer is checked.
def _tar_without_end_marker() -> bytes:
    return _tar_bytes({"world/level.dat": _LONG_MEMBER})[: 512 + len(_LONG_MEMBER)]


def _tar_gz_with_a_wrong_crc(tar: bytes) -> bytes:
    body = bytearray(gzip.compress(tar, mtime=0))
    body[-8:-4] = bytes(b ^ 0xFF for b in body[-8:-4])  # the trailer's CRC-32
    return bytes(body)


def _tar_xz_with_a_damaged_footer() -> bytes:
    body = bytearray(lzma.compress(_tar_without_end_marker()))
    body[-1] ^= 0xFF  # the last byte of the stream footer's magic
    return bytes(body)


def _tar_bz2_damaged_inside_its_member() -> bytes:
    """A tar.bz2 whose last bzip2 block is damaged.

    The incompressible tail spreads the archive over several 100 kB blocks, so a
    reader opens the archive from the first and meets the damage in the member.
    """

    member = _LONG_MEMBER + random.Random(3786).randbytes(20 * 1024)
    body = bytearray(bz2.compress(_tar_bytes({"world/level.dat": member}), 1))
    body[-30] ^= 0xFF  # in the last block, short of the end-of-stream marker
    return bytes(body)


_NEW_WORLD = _tar_bytes({"world/level.dat": b"new"})


def _post_snapshot_over_a_prior(
    tmp_path: Path, make_storage: Callable[[Path], Storage], body: bytes
) -> tuple[int, str | None, dict[str, bytes], list[str]]:
    """POST ``body`` as the snapshot of a server that has one published already.

    Returns the status, the problem reason, the working set hydrated afterwards
    and the staging left behind.
    """

    client, _ = _setup(tmp_path)
    storage = make_storage(tmp_path)
    _shared_app.dependency_overrides[get_storage] = lambda: storage
    community, server = _scope()
    c, s = CommunityId(community), ServerId(server)
    asyncio.run(_publish_to(storage, c, s, {"keep.txt": b"prior"}))

    with client:
        resp = client.post(
            _url(community, server, "snapshot"), content=body, headers=_auth()
        )

    reason = resp.json().get("reason") if resp.content else None
    return (
        resp.status_code,
        reason,
        asyncio.run(_hydrate(storage, c, s)),
        asyncio.run(_staging_left(storage, c, s)),
    )


_REFUSED: tuple[int, str, dict[str, bytes], list[str]] = (
    422,
    "invalid_archive",
    {"keep.txt": b"prior"},
    [],
)


@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
@pytest.mark.parametrize(
    "body",
    [
        pytest.param(gzip.compress(_NEW_WORLD), id="tar.gz"),
        pytest.param(bz2.compress(_NEW_WORLD), id="tar.bz2"),
        pytest.param(lzma.compress(_NEW_WORLD), id="tar.xz"),
        pytest.param(_tar_gz_with_a_wrong_crc(_NEW_WORLD), id="tar.gz-bad-crc"),
        pytest.param(
            _tar_gz_with_a_wrong_crc(_tar_without_end_marker()),
            id="tar.gz-bad-crc-no-end-marker",
        ),
        pytest.param(_tar_gz_cut_inside_its_member(), id="tar.gz-cut"),
        # After the cut, a deflate block of the reserved type 3.
        pytest.param(_tar_gz_cut_inside_its_member(b"\xff"), id="tar.gz-bad-deflate"),
        pytest.param(_tar_xz_with_a_damaged_footer(), id="tar.xz-bad-footer"),
        pytest.param(_tar_bz2_damaged_inside_its_member(), id="tar.bz2-damaged"),
        pytest.param(b"\x1f\x8b\x08", id="gzip-header-cut"),
    ],
)
def test_snapshot_that_is_compressed_is_refused_and_not_published(
    tmp_path: Path, make_storage: Callable[[Path], Storage], body: bytes
) -> None:
    # A snapshot body is a plain tar; the Worker never compresses it (issue
    # #3786). Both backends used to detect a compression and read through it, so
    # a decompressor's faults reached this edge: a damaged tar.bz2 answered 500 on
    # the object backend, a gzip header cut short answered 500 on fs, and a tar.gz
    # whose trailer is damaged was published. A compressed body, sound or not, is
    # now refused as the plain tar it is not.
    assert _post_snapshot_over_a_prior(tmp_path, make_storage, body) == _REFUSED


@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
@pytest.mark.parametrize("name", ["../x", "/x", "a//b", "a/./b"])
def test_snapshot_with_an_escaping_or_non_canonical_member_is_refused(
    tmp_path: Path, make_storage: Callable[[Path], Storage], name: str
) -> None:
    # Both backends refuse the member at ingest: fs from its extraction filter
    # (a ``TarError``), the object backend as the storage ``PathTraversalError``,
    # which used to answer 500 there (issue #3786).
    body = _tar_bytes({"world/level.dat": b"new", name: b"x"})

    assert _post_snapshot_over_a_prior(tmp_path, make_storage, body) == _REFUSED


@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
@pytest.mark.parametrize(
    "after", [{}, {"world/level.dat": b"new"}], ids=["first", "after-a-member"]
)
@pytest.mark.parametrize("field", list(BAD_SPARSE_FIELDS))
def test_snapshot_with_a_non_numeric_sparse_field_is_refused_and_not_published(
    tmp_path: Path,
    make_storage: Callable[[Path], Storage],
    after: dict[str, bytes],
    field: str,
) -> None:
    # ``tarfile`` converts a GNU sparse field with a bare ``int()``, so a
    # non-numeric one escaped both backends' readers as a ``ValueError`` and
    # answered 500 (issue #3790). A bad header after a good member must not be
    # taken for the end of the archive, which would publish that member alone.
    body = tar_with_a_bad_sparse_field(field, after=after)

    assert _post_snapshot_over_a_prior(tmp_path, make_storage, body) == _REFUSED


@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
@pytest.mark.parametrize(
    "after", [{}, {"world/level.dat": b"new"}], ids=["first", "after-a-member"]
)
@pytest.mark.parametrize("layout", list(INVALID_SPARSE_LAYOUTS))
def test_snapshot_with_an_invalid_sparse_layout_is_refused_and_not_published(
    tmp_path: Path,
    make_storage: Callable[[Path], Storage],
    after: dict[str, bytes],
    layout: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ``tarfile`` takes a GNU sparse map's numbers as they are, so a negative
    # offset or size, an entry past the real size, or entries out of order
    # reached the ingest: fs answered 500 (its extraction seeks to a negative
    # offset) or 422, and the object backend published the member (issue #3802).
    # So did a map of more regions than a member may have (issue #3869), whose
    # body is past the anonymous limit: the Worker credential keeps the route's
    # own, as above.
    monkeypatch.setattr(dependencies, "get_worker_credential", lambda _r: _CREDENTIAL)
    body = tar_with_an_invalid_sparse_layout(layout, after=after)

    assert _post_snapshot_over_a_prior(tmp_path, make_storage, body) == _REFUSED


@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
@pytest.mark.parametrize(
    "body",
    [
        *(
            pytest.param(
                tar_cut_in_a_sparse_extension_block(cut, after=after), id=f"{cut}-{at}"
            )
            for cut in SPARSE_EXTENSION_CUTS
            for at, after in [
                ("first", {}),
                ("after-a-member", {"world/level.dat": b"new"}),
            ]
        ),
        pytest.param(
            gnu_tar_sparse_archive_cut_in_its_extension_block(), id="gnu-tar-archive"
        ),
    ],
)
def test_snapshot_that_ends_in_a_sparse_extension_block_is_refused(
    tmp_path: Path, make_storage: Callable[[Path], Storage], body: bytes
) -> None:
    # ``tarfile`` indexes the short extension block of an old GNU sparse header
    # and raises ``IndexError``, which answered 500 on both backends (issue
    # #3802).
    assert _post_snapshot_over_a_prior(tmp_path, make_storage, body) == _REFUSED


@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
@pytest.mark.parametrize("sparse_format", GNU_SPARSE_FORMATS)
def test_snapshot_with_gnu_tar_sparse_members_is_published_expanded(
    tmp_path: Path, make_storage: Callable[[Path], Storage], sparse_format: str
) -> None:
    # The maps GNU tar itself writes stay accepted (issue #3802): a zero-length
    # entry at the real size, and the old header's ``(0, 0)`` padding slots.
    body = tar_with_gnu_tar_sparse_members(sparse_format)

    status, _, hydrated, staging = _post_snapshot_over_a_prior(
        tmp_path, make_storage, body
    )

    assert (status, hydrated, staging) == (204, SPARSE_FILES, [])


@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
@pytest.mark.parametrize("shape", list(TARS_NOT_ENDING_AT_THEIR_MARKER))
def test_snapshot_that_does_not_end_at_its_marker_is_refused(
    tmp_path: Path, make_storage: Callable[[Path], Storage], shape: str
) -> None:
    # ``tarfile`` takes a header it cannot read, past the first, or a body that
    # stops where a header should start, for the end of the archive. Both
    # backends published the members before it with 204 (issue #3798). Bytes
    # other than zeros past the marker are refused too.
    body = TARS_NOT_ENDING_AT_THEIR_MARKER[shape]

    assert _post_snapshot_over_a_prior(tmp_path, make_storage, body) == _REFUSED


@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
@pytest.mark.parametrize("shape", list(TARS_WHOSE_MEMBER_DATA_RUNS_PAST_IT))
def test_snapshot_whose_member_data_runs_past_it_is_refused(
    tmp_path: Path, make_storage: Callable[[Path], Storage], shape: str
) -> None:
    # A GNU sparse member that takes more data than it stores reads on into the
    # next member, and ``tarfile`` then seeks back to that member's header. The
    # ingest refuses the seek on both backends (issue #3798); fs refused it in
    # ``r|`` only by accident, and the object backend published the member
    # padded with the next member's bytes.
    body = TARS_WHOSE_MEMBER_DATA_RUNS_PAST_IT[shape]

    assert _post_snapshot_over_a_prior(tmp_path, make_storage, body) == _REFUSED


@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
@pytest.mark.parametrize(
    ("produce", "files"),
    [
        pytest.param(go_archive_tar, GO_PACK_FILES, id="go", marks=needs_go),
        pytest.param(gnu_tar, END_CHECK_FILES, id="gnu-tar", marks=needs_gnu_tar),
        pytest.param(
            lambda tmp: gnu_tar(tmp, "-b", "1"),
            END_CHECK_FILES,
            id="gnu-tar-b1",
            marks=needs_gnu_tar,
        ),
        pytest.param(
            lambda tmp: gnu_tar(tmp, "--format=posix"),
            END_CHECK_FILES,
            id="gnu-tar-posix",
            marks=needs_gnu_tar,
        ),
        pytest.param(
            lambda _tmp: _tar_bytes(END_CHECK_FILES), END_CHECK_FILES, id="tarfile"
        ),
    ],
)
def test_snapshot_from_each_producer_is_published(
    tmp_path_factory: pytest.TempPathFactory,
    make_storage: Callable[[Path], Storage],
    produce: Callable[[Path], bytes],
    files: dict[str, bytes],
) -> None:
    # The Worker's Go ``archive/tar`` (no record padding), GNU tar (record
    # padding, directory members) and Python's ``tarfile`` stay accepted now that
    # the ingest must end at the end-of-archive marker (issue #3798).
    body = produce(tmp_path_factory.mktemp("producer"))

    status, _, hydrated, staging = _post_snapshot_over_a_prior(
        tmp_path_factory.mktemp("store"), make_storage, body
    )

    assert (status, hydrated, staging) == (204, files, [])


@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
@pytest.mark.parametrize("limit", HEADER_LIMITS)
def test_snapshot_over_a_header_limit_is_refused_and_not_published(
    tmp_path: Path,
    make_storage: Callable[[Path], Storage],
    limit: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The ingest reads a snapshot through restore's reader stack, held to the
    # storage walks' header limits (issue #3931): 2 MiB of extended headers
    # before a member, a member of 33 PAX records, and more PAX values than
    # 8 Mi characters plus 16 Ki a member are each a body that does not read.
    # The Worker writes none of them: its largest member header is a PAX
    # ``path`` and ``size`` record, 5,632 bytes holding 8,209 characters. The
    # Worker credential keeps the route's own body limit, as above.
    monkeypatch.setattr(dependencies, "get_worker_credential", lambda _r: _CREDENTIAL)
    body = over_a_header_limit_tar(limit)

    assert _post_snapshot_over_a_prior(tmp_path, make_storage, body) == _REFUSED


@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
def test_snapshot_within_the_storage_header_limits_is_published(
    tmp_path: Path,
    make_storage: Callable[[Path], Storage],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The ingest has no entry cap, so it takes the 16 Ki characters a member
    # the storage walks allow on top of the upload doors' 8 Mi (issue #3931).
    monkeypatch.setattr(dependencies, "get_worker_credential", lambda _r: _CREDENTIAL)
    status, _, hydrated, staging = _post_snapshot_over_a_prior(
        tmp_path, make_storage, within_the_storage_header_limits_tar()
    )

    assert (status, hydrated, staging) == (
        204,
        WITHIN_THE_STORAGE_HEADER_LIMITS_FILES,
        [],
    )


@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
@pytest.mark.parametrize("build", archive_cap_shapes.EXTENDED_HEADER_CHAINS)
def test_snapshot_with_a_chain_of_extended_headers_is_refused_and_not_published(
    tmp_path: Path,
    make_storage: Callable[[Path], Storage],
    build: Callable[[], bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ``tarfile`` reads extended headers recursively, so a chain of a few
    # hundred before one member raised a raw ``RecursionError`` and answered 500
    # (issue #3931). It is a body that does not read.
    monkeypatch.setattr(dependencies, "get_worker_credential", lambda _r: _CREDENTIAL)
    body = gzip.decompress(build())

    assert _post_snapshot_over_a_prior(tmp_path, make_storage, body) == _REFUSED


def _path_of_length(length: int) -> str:
    """A relative path ``length`` bytes long, of components of at most 201."""

    path = ("n" * 200 + "/") * (length // 201)
    path += "n" * (length - len(path))
    return path[:-1] + "n" if path.endswith("/") else path


def test_snapshot_whose_member_path_the_fs_staging_cannot_hold_is_refused(
    tmp_path: Path,
) -> None:
    # The fs ingest extracts a member by its path joined to the staging
    # directory, so a path a sender may send can join to past Linux's PATH_MAX
    # there. That raised a raw ``OSError``
    # (ENAMETOOLONG) and answered 500 (issue #3931); it is a refusal naming the
    # member. Here the joined path is 4096 bytes, one past what a path may be.
    # The member-name rule refuses a path past 847 bytes first (issue #3975), so
    # the member is within it and the storage root is past 3,070 bytes.
    root = tmp_path / "/".join(["r" * 250] * 13)
    root.mkdir(parents=True)
    staging = FsStorage(root)._staging_dir(
        CommunityId(uuid.uuid4()), ServerId(uuid.uuid4()), uuid.uuid4().hex
    )
    member = _path_of_length(4096 - len(f"{staging}/"))
    assert len(member) <= MAX_PATH_BYTES
    body = _tar_bytes({member: b"long"})

    assert _post_snapshot_over_a_prior(root, _fs_storage, body) == _REFUSED


# A member the member-name rule refuses, as the Worker refuses to pack one
# (issues #4607, #3975).
_PAST_THE_MEMBER_NAME_RULE = {
    # A file 1,100 levels deep sent with no directory members: the fs extraction
    # created its parents with the recursive ``os.makedirs`` and raised a raw
    # ``RecursionError``, a 500, and the object backend published it (issue
    # #4607).
    "too-deep": "/".join(["d"] * 1099 + ["f"]),
    # Both backends published these (issue #3975), but for a component on fs,
    # which cannot hold it.
    "path-too-long": _path_of_length(MAX_PATH_BYTES + 1),
    "name-too-long": "n" * (MAX_COMPONENT_BYTES + 1),
}


@pytest.mark.parametrize("member", list(_PAST_THE_MEMBER_NAME_RULE))
@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
def test_snapshot_whose_member_the_member_name_rule_refuses_is_refused(
    tmp_path: Path, make_storage: Callable[[Path], Storage], member: str
) -> None:
    body = _tar_bytes({_PAST_THE_MEMBER_NAME_RULE[member]: b"past"})

    assert _post_snapshot_over_a_prior(tmp_path, make_storage, body) == _REFUSED


@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
@pytest.mark.parametrize(
    "members",
    [
        pytest.param(
            (("a", tarfile.REGTYPE), ("a/b", tarfile.REGTYPE)), id="file-then-below"
        ),
        pytest.param(
            (("a", tarfile.REGTYPE), ("a", tarfile.DIRTYPE)), id="file-then-directory"
        ),
        pytest.param(
            (("a/b", tarfile.REGTYPE), ("a", tarfile.REGTYPE)), id="below-then-file"
        ),
        pytest.param(
            (("a", tarfile.DIRTYPE), ("a", tarfile.REGTYPE)), id="directory-then-file"
        ),
    ],
)
def test_snapshot_that_names_a_path_both_as_a_file_and_a_directory_is_refused(
    tmp_path: Path,
    make_storage: Callable[[Path], Storage],
    members: tuple[tuple[str, bytes], ...],
) -> None:
    # No working set holds a file and a directory at one path. The fs extraction
    # of the later member raised a raw ``OSError``, a 500, and the object backend
    # published what it staged (issue #4615).
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, kind in members:
            info = tarfile.TarInfo(name)
            info.type = kind
            data = b"x" if kind == tarfile.REGTYPE else b""
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

    assert (
        _post_snapshot_over_a_prior(tmp_path, make_storage, buf.getvalue()) == _REFUSED
    )


def test_snapshot_disconnect_mid_upload_is_a_warning_and_leaves_no_staging(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The Worker going away mid-upload is an operational event, not a fault in
    # the API: it used to escape the route as ``ClientDisconnect`` and be logged
    # as an ERROR with a traceback (issue #3365).
    _, storage = _setup(tmp_path)
    community, server = _scope()
    asyncio.run(_publish(storage, community, server, {"keep.txt": b"prior"}))
    body = _tar_bytes({"world/level.dat": b"new"})
    path = _url(community, server, "snapshot")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"authorization", f"Bearer {_CREDENTIAL}".encode()),
            (b"content-length", str(len(body)).encode()),
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }
    messages: Iterator[Message] = iter(
        [{"type": "http.request", "body": body[:512], "more_body": True}]
    )
    statuses: list[int] = []

    async def receive() -> Message:
        return next(messages, {"type": "http.disconnect"})

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    with caplog.at_level(logging.WARNING):
        asyncio.run(_shared_app(scope, receive, send))

    # Answered (to nobody) as the truncated transfer it is, not left to crash.
    assert statuses == [400]
    records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [(r.levelno, r.exc_info) for r in records] == [(logging.WARNING, None)]
    assert "disconnected" in records[0].getMessage()
    assert _read_tar(_published(storage, community, server)) == {"keep.txt": b"prior"}
    assert list(tmp_path.rglob("incoming/*")) == []


def test_hydrate_send_no_false_positive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A normal fast send delivers the full body without triggering a timeout."""
    from mc_server_dashboard_api.dataplane.api import transfers

    # Even with a short timeout, a fast send must not fire.
    monkeypatch.setattr(transfers, "_CHUNK_SEND_TIMEOUT", 5.0)

    client, storage = _setup(tmp_path, assigned_worker_id=_WORKER)
    community, server = _scope()
    files = {"world/level.dat": b"y" * 100_000}
    asyncio.run(_publish(storage, community, server, files))
    with client:
        resp = client.get(_url(community, server, "working-set"), headers=_hydrating())
    assert resp.status_code == 200
    assert _read_tar(resp.content) == files


def test_close_propagation_replay(tmp_path: Path) -> None:
    """Closing _replay propagates to the inner iterator (lease release)."""

    closed = False

    async def _source() -> object:
        nonlocal closed
        try:
            yield b"first-chunk"
            yield b"second-chunk"
        finally:
            closed = True

    from mc_server_dashboard_api.dataplane.api.transfers import _prime

    async def _drive() -> None:
        nonlocal closed
        primed = await _prime(_source())  # type: ignore[arg-type]
        # Pull one chunk then close early.
        chunk = await primed.__anext__()
        assert chunk == b"first-chunk"
        aclose = getattr(primed, "aclose", None)
        assert aclose is not None
        await aclose()
        assert closed

    asyncio.run(_drive())


def test_close_propagation_with_jar_member(tmp_path: Path) -> None:
    """Closing _with_jar_member propagates to the inner working_set iterator."""

    closed = False

    async def _source() -> object:
        nonlocal closed
        try:
            yield b"ws-chunk-1"
            yield b"ws-chunk-2"
        finally:
            closed = True

    from mc_server_dashboard_api.dataplane.api.transfers import _with_jar_member

    async def _drive() -> None:
        nonlocal closed
        gen = _with_jar_member(_source(), b"jar-member-bytes")  # type: ignore[arg-type]
        # Pull the jar member and one ws chunk, then close early.
        chunk1 = await gen.__anext__()
        assert chunk1 == b"jar-member-bytes"
        chunk2 = await gen.__anext__()
        assert chunk2 == b"ws-chunk-1"
        aclose = getattr(gen, "aclose", None)
        assert aclose is not None
        await aclose()
        assert closed

    asyncio.run(_drive())


# --- transfer semaphore admission control (issue #1696) ----------------------


class _RecordingSemaphore:
    """A semaphore wrapper that records acquire/release calls.

    Quacks like :class:`asyncio.Semaphore` for the subset the endpoint uses
    (``acquire``, ``release``, ``locked``, async-context-manager) so it can be
    injected via ``dependency_overrides``. Tracks call counts so tests can
    verify the endpoint actually acquires and releases the semaphore.
    """

    def __init__(self, value: int = 1) -> None:
        self._sem = asyncio.Semaphore(value)
        self.acquired = 0
        self.released = 0

    async def acquire(self) -> bool:
        result = await self._sem.acquire()
        self.acquired += 1
        return result

    def release(self) -> None:
        self._sem.release()
        self.released += 1

    def locked(self) -> bool:
        return self._sem.locked()

    async def __aenter__(self) -> "_RecordingSemaphore":
        await self.acquire()
        return self

    async def __aexit__(self, *args: object) -> None:
        self.release()


def test_semaphore_acquired_and_released_after_hydrate(tmp_path: Path) -> None:
    """The hydrate endpoint acquires then releases the semaphore."""
    sem = _RecordingSemaphore(1)
    client, storage = _setup(
        tmp_path,
        assigned_worker_id=_WORKER,
        transfer_semaphore=sem,  # type: ignore[arg-type]
    )
    community, server = _scope()
    files = {"server.properties": b"motd=hi"}
    asyncio.run(_publish(storage, community, server, files))
    with client:
        resp = client.get(_url(community, server, "working-set"), headers=_hydrating())
    assert resp.status_code == 200
    assert sem.acquired >= 1, "semaphore was never acquired"
    assert sem.acquired == sem.released


def test_semaphore_acquired_and_released_after_hydrate_204(tmp_path: Path) -> None:
    """The 204 (no-snapshot) path acquires then releases the semaphore."""
    sem = _RecordingSemaphore(1)
    client, _ = _setup(tmp_path, assigned_worker_id=_WORKER, transfer_semaphore=sem)  # type: ignore[arg-type]
    community, server = _scope()
    with client:
        resp = client.get(_url(community, server, "working-set"), headers=_hydrating())
    assert resp.status_code == 204
    assert sem.acquired >= 1, "semaphore was never acquired"
    assert sem.acquired == sem.released


def test_semaphore_acquired_and_released_after_snapshot_success(
    tmp_path: Path,
) -> None:
    """The snapshot endpoint acquires then releases the semaphore."""
    sem = _RecordingSemaphore(1)
    client, _ = _setup(tmp_path, transfer_semaphore=sem)  # type: ignore[arg-type]
    community, server = _scope()
    body = _tar_bytes({"server.properties": b"motd=hi"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers={**_auth(), "Content-Length": str(len(body))},
        )
    assert resp.status_code == 204
    assert sem.acquired >= 1, "semaphore was never acquired"
    assert sem.acquired == sem.released


def test_semaphore_acquired_and_released_after_snapshot_length_mismatch(
    tmp_path: Path,
) -> None:
    """The semaphore is acquired and released even on a failed snapshot."""
    sem = _RecordingSemaphore(1)
    client, _ = _setup(tmp_path, transfer_semaphore=sem)  # type: ignore[arg-type]
    community, server = _scope()
    body = _tar_bytes({"server.properties": b"motd=hi"})
    with client:
        resp = client.post(
            _url(community, server, "snapshot"),
            content=body,
            headers={**_auth(), "Content-Length": str(len(body) + 100)},
        )
    assert resp.status_code == 400
    assert sem.acquired >= 1, "semaphore was never acquired"
    assert sem.acquired == sem.released


def test_releasing_propagates_aclose_to_inner_iterator() -> None:
    """Closing _releasing propagates aclose to the inner iterator (#1696 bug 2)."""
    from mc_server_dashboard_api.dataplane.api.transfers import _releasing

    closed = False

    async def _source() -> AsyncIterator[bytes]:
        nonlocal closed
        try:
            yield b"chunk-1"
            yield b"chunk-2"
        finally:
            closed = True

    async def _drive() -> None:
        nonlocal closed
        sem = asyncio.Semaphore(1)
        gen = _releasing(sem, _source())
        # Pull one chunk then close early (simulates _DeadlineStreamingResponse
        # aborting on a send stall — issue #1822).
        chunk = await gen.__anext__()
        assert chunk == b"chunk-1"
        aclose_fn = getattr(gen, "aclose", None)
        assert aclose_fn is not None
        await aclose_fn()
        # The inner iterator's finally must have run (deterministic release,
        # not GC-dependent).
        assert closed
        # The semaphore must be released.
        assert not sem.locked()

    asyncio.run(_drive())


# --- the guard observes the store atomically (issue #3564) -------------------

# How long a test waits on a mutation it paused. Generous, because a restore's
# staging fsync runs before its bump; every wait asserts, so a slow host fails
# the test instead of letting it pass without the schedule it names.
_MUTATION_WAIT_SECONDS = 120

# How long a paused mutation stays paused once the guard has started: long
# enough for an unlocked guard read to return and the guard to move on.
_GUARD_HEADSTART_SECONDS = 0.5

_OTHER_WORKER = "other-worker"

_Mutation = Callable[
    [Storage, CommunityId, ServerId, BackupKey], Coroutine[Any, Any, object]
]


async def _publish_to(
    storage: Storage,
    c: CommunityId,
    s: ServerId,
    files: dict[str, bytes],
    *,
    publisher: str | None = None,
) -> int:
    handle = await storage.begin_snapshot(c, s)

    async def _stream() -> AsyncIterator[bytes]:
        yield _tar_bytes(files)

    await storage.write_snapshot(handle, _stream())
    return await storage.commit_snapshot(handle, publisher=publisher)


async def _restore(
    storage: Storage, c: CommunityId, s: ServerId, key: BackupKey
) -> object:
    return await storage.restore_backup(c, s, key)


async def _commit(
    storage: Storage, c: CommunityId, s: ServerId, key: BackupKey
) -> object:
    del key
    return await _publish_to(
        storage, c, s, {"k": b"committed"}, publisher=_OTHER_WORKER
    )


async def _edit(
    storage: Storage, c: CommunityId, s: ServerId, key: BackupKey
) -> object:
    del key
    await storage.write_file(c, s, RelPath("k"), b"edited")
    return None


# Each mutation of the published working set: how to run it, the publisher its
# generation marker records, whether its world changes before ("after") or
# after ("before") that marker write, and the world it leaves.
_MUTATIONS: dict[str, tuple[_Mutation, str, str, dict[str, bytes]]] = {
    "restore": (_restore, RESTORE_PUBLISHER, "after", {"k": b"backed-up"}),
    "commit": (_commit, _OTHER_WORKER, "after", {"k": b"committed"}),
    "edit": (_edit, API_EDIT_PUBLISHER, "before", {"k": b"edited"}),
}


def _pause_mutation_at_its_marker(
    storage: Storage, target: str, when: str
) -> tuple[threading.Event, threading.Event]:
    """Hold the mutation recording ``target`` at its generation marker write.

    ``when`` is ``"before"`` or ``"after"`` that write, so the pause splits the
    mutation: a restore or a commit after its bump and before its flip, an edit
    after its file write and before its bump.
    The mutation holds the server lock while paused. Returns ``(paused,
    release)``.
    """

    paused, release = threading.Event(), threading.Event()
    if isinstance(storage, FsStorage):
        real_write_marker = storage._write_marker

        def _hold() -> None:
            paused.set()
            assert release.wait(_MUTATION_WAIT_SECONDS)

        def _write_marker(
            server_root: Path,
            generation: int,
            publisher: str | None,
            base: int | None = None,
        ) -> None:
            if publisher == target and when == "before":
                _hold()
            real_write_marker(server_root, generation, publisher, base)
            if publisher == target and when == "after":
                _hold()

        storage._write_marker = _write_marker  # type: ignore[method-assign]
        return paused, release
    assert isinstance(storage, ObjectStorage)
    real_bump_generation = storage._bump_generation

    async def _hold_on_the_loop() -> None:
        paused.set()
        assert await asyncio.to_thread(release.wait, _MUTATION_WAIT_SECONDS)

    async def _bump_generation(
        client: Any, server_prefix: str, publisher: str | None, base: int | None = None
    ) -> int:
        if publisher == target and when == "before":
            await _hold_on_the_loop()
        generation = await real_bump_generation(client, server_prefix, publisher, base)
        if publisher == target and when == "after":
            await _hold_on_the_loop()
        return generation

    storage._bump_generation = _bump_generation  # type: ignore[method-assign]
    return paused, release


_Hook = Callable[[], Awaitable[None]]


def _post_stale_snapshot(
    tmp_path: Path,
    storage: Storage,
    community: uuid.UUID,
    server: uuid.UUID,
    *,
    before: _Hook,
    after: _Hook,
    began: list[bool] | None = None,
) -> tuple[int, dict[str, bytes], list[int | None]]:
    """POST a stale snapshot, with ``before`` and ``after`` around its guard read.

    The POST carries a Worker id and no base header, so the guard's reading of
    the store is its only base. ``before`` runs as the guard's first store read
    starts and ``after`` once it has returned, whichever read that is.
    ``began`` gets an entry once the guard has finished observing (the route
    calls ``begin_snapshot``). Returns the status, the world live afterwards,
    and the base the upload was staged against.
    """

    client, _ = _setup(tmp_path)
    _shared_app.dependency_overrides[get_storage] = lambda: storage
    observed: list[int | None] = []
    began = began if began is not None else []
    first: list[bool] = []
    hooked: dict[str, Callable[..., Awaitable[object]]] = {}

    def _guard_read(name: str) -> Callable[..., Awaitable[object]]:
        real = getattr(storage, name)

        async def _read(*args: object) -> object:
            if first:
                return await real(*args)
            first.append(True)
            await before()
            value = await real(*args)
            await after()
            return value

        return _read

    for name in ("live_snapshot", "current_generation", "settled_generation"):
        if hasattr(storage, name):
            hooked[name] = getattr(storage, name)
            setattr(storage, name, _guard_read(name))
    real_begin_snapshot = storage.begin_snapshot
    real_write_snapshot = storage.write_snapshot

    async def _begin_snapshot(
        community_id: CommunityId, server_id: ServerId
    ) -> SnapshotHandle:
        began.append(True)
        return await real_begin_snapshot(community_id, server_id)

    async def _write_snapshot(
        handle: SnapshotHandle,
        stream: AsyncIterator[bytes],
        *,
        expected_base: int | None = None,
    ) -> None:
        observed.append(expected_base)
        await real_write_snapshot(handle, stream, expected_base=expected_base)

    storage.begin_snapshot = _begin_snapshot  # type: ignore[method-assign]
    storage.write_snapshot = _write_snapshot  # type: ignore[method-assign]
    try:
        with client:
            resp = client.post(
                _url(community, server, "snapshot"),
                content=_tar_bytes({"k": b"in-flight"}),
                headers={**_auth(), "X-Worker-Id": str(uuid.uuid4())},
            )
    finally:
        for name, real in hooked.items():
            setattr(storage, name, real)
        storage.begin_snapshot = real_begin_snapshot  # type: ignore[method-assign]
        storage.write_snapshot = real_write_snapshot  # type: ignore[method-assign]

    c, s = CommunityId(community), ServerId(server)

    async def _live() -> bytes:
        return b"".join([chunk async for chunk in storage.open_hydrate_source(c, s)])

    return resp.status_code, _read_tar(asyncio.run(_live())), observed


async def _arrange_a_backup(storage: Storage, c: CommunityId, s: ServerId) -> BackupKey:
    """A backed-up world, then a newer one: the restore's and the upload's base."""

    await _publish_to(storage, c, s, {"k": b"backed-up"})
    key = await storage.create_backup_from_current(c, s)
    await _publish_to(storage, c, s, {"k": b"pre-mutation"})
    return key


async def _no_hook() -> None:
    pass


# 22 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(22 * 10 + 30)
@pytest.mark.parametrize("mutation", list(_MUTATIONS))
@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
def test_a_mutation_completing_after_the_guard_observes_refuses_the_upload(
    tmp_path: Path, make_storage: Callable[[Path], Storage], mutation: str
) -> None:
    # Issue #3564: a restore, a commit or an at-rest edit completes right after
    # the guard's first store read, while the stale upload is on its way. It
    # advances the generation the guard observed, so the commit is refused and
    # the mutation's world stays live. (Read as two unlocked reads, snapshot
    # first, an edit between them was seen whole and overwritten.)
    storage = make_storage(tmp_path)
    community, server = _scope()
    c, s = CommunityId(community), ServerId(server)
    key = asyncio.run(_arrange_a_backup(storage, c, s))
    run, _, _, world = _MUTATIONS[mutation]

    async def _the_mutation() -> None:
        await run(storage, c, s, key)

    status_code, live, _ = _post_stale_snapshot(
        tmp_path, storage, community, server, before=_no_hook, after=_the_mutation
    )

    assert status_code == 409
    assert live == world


# 26 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(26 * 10 + 30)
@pytest.mark.parametrize("mutation", list(_MUTATIONS))
@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
def test_a_guard_starting_during_a_mutation_observes_it_whole(
    tmp_path: Path, make_storage: Callable[[Path], Storage], mutation: str
) -> None:
    # Issue #3564: the mutation is paused half done while holding the server
    # lock (a restore or a commit bumped but not flipped, an edit written but
    # not bumped) when the guard starts. The guard's read
    # waits for the lock, so it never moves on while the mutation is paused,
    # and it observes the mutation's final generation, never a half of it.
    # The upload is then ordered after the mutation, exactly as one sent once
    # the mutation had finished; only a mutation completing AFTER the
    # observation refuses it (the test above).
    storage = make_storage(tmp_path)
    community, server = _scope()
    c, s = CommunityId(community), ServerId(server)
    key = asyncio.run(_arrange_a_backup(storage, c, s))
    final_generation = asyncio.run(storage.current_generation(c, s)) + 1
    run, publisher, when, _ = _MUTATIONS[mutation]
    paused, release = _pause_mutation_at_its_marker(storage, publisher, when)
    moved_on_while_paused: list[bool] = []
    began: list[bool] = []
    tasks: list[asyncio.Task[object]] = []

    async def _release_after_a_headstart(begun: int) -> object:
        # ``began`` already counts a commit's own ``begin_snapshot``; only one
        # past ``begun`` is the guard moving on.
        await asyncio.sleep(_GUARD_HEADSTART_SECONDS)
        moved_on_while_paused.append(len(began) > begun)
        release.set()
        return None

    async def _pause_the_mutation() -> None:
        tasks.append(asyncio.create_task(run(storage, c, s, key)))
        assert await asyncio.to_thread(paused.wait, _MUTATION_WAIT_SECONDS)
        tasks.append(asyncio.create_task(_release_after_a_headstart(len(began))))

    try:
        status_code, live, observed = _post_stale_snapshot(
            tmp_path,
            storage,
            community,
            server,
            before=_pause_the_mutation,
            after=_no_hook,
            began=began,
        )
    finally:
        release.set()

    assert moved_on_while_paused == [False]
    # The last staging is the upload's (a commit stages its own one first).
    assert observed[-1] == final_generation
    assert status_code == 204
    assert live == {"k": b"in-flight"}
