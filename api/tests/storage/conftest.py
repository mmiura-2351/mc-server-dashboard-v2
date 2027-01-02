"""Shared fixtures for the Storage Port contract tests (STORAGE.md Section 7.4).

All three adapter families implement the SAME Port and provide the SAME observable
guarantees (Sections 3, 4); only the realization differs. The backend-agnostic
contract is therefore exercised once, parametrized over BOTH the fs and object
adapters, via the :class:`StorageHarness` the ``harness`` fixture yields.
Backend-specific mechanics (fs symlink layout / fs crash phases; object pointer
flip / prefix sweep) live in their own files against the concrete adapter.

The harness abstracts the two places the adapters legitimately differ at the call
site: constructing the adapter (a tmp dir vs. an in-memory S3 store) and invoking
the adapter-local sweep (sync on fs, async on object). Everything else is the
identical Port surface.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from mc_server_dashboard_api.storage.adapters.fs import (
    _DEFAULT_MAX_RESTORE_BYTES,
    FsStorage,
)
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.port import Storage
from mc_server_dashboard_api.storage.domain.value_objects import (
    VERSION_ORIGIN_SUFFIX,
    CommunityId,
    RelPath,
    ServerId,
)
from tests.storage.fake_s3 import FakeS3Store, close_tracking_factory, fake_s3_factory
from tests.storage.helpers import tar_stream

# The backends the Port contract is parametrized over. ``remote-fs`` reuses
# the fs adapter (Section 7.2) so it is covered by the fs parametrization.
BACKENDS = ["fs", "object"]


@dataclass
class StorageHarness:
    """One adapter under test plus the backend-aware call-site helpers.

    ``_objects`` is the object backend's bucket, ``None`` on fs.
    """

    storage: Storage
    _sweep: Callable[[], Awaitable[None]]
    _objects: dict[str, bytes] | None = None

    def version_sidecars(
        self, community: CommunityId, server: ServerId, rel_path: RelPath
    ) -> dict[str, bytes]:
        """The origin sidecars stored in a file's version ring, by version id."""

        if isinstance(self.storage, FsStorage):
            ring = self.storage._versions_dir(community, server, rel_path)
            return {
                path.name.removesuffix(VERSION_ORIGIN_SUFFIX): path.read_bytes()
                for path in ring.glob("*" + VERSION_ORIGIN_SUFFIX)
            }
        assert isinstance(self.storage, ObjectStorage) and self._objects is not None
        prefix = self.storage._versions_prefix(community, server, rel_path)
        return {
            key[len(prefix) :].removesuffix(VERSION_ORIGIN_SUFFIX): body
            for key, body in self._objects.items()
            if key.startswith(prefix)
            and key.endswith(VERSION_ORIGIN_SUFFIX)
            and "/" not in key[len(prefix) :]
        }

    def put_version_sidecar(
        self,
        community: CommunityId,
        server: ServerId,
        rel_path: RelPath,
        version_id: str,
        body: bytes | None,
    ) -> None:
        """Store ``body`` as a version's origin sidecar, or remove it (``None``)."""

        name = version_id + VERSION_ORIGIN_SUFFIX
        if isinstance(self.storage, FsStorage):
            path = self.storage._versions_dir(community, server, rel_path) / name
            if body is None:
                path.unlink()
            else:
                path.write_bytes(body)
            return
        assert isinstance(self.storage, ObjectStorage) and self._objects is not None
        key = self.storage._versions_prefix(community, server, rel_path) + name
        if body is None:
            del self._objects[key]
        else:
            self._objects[key] = body

    async def publish(
        self,
        community: CommunityId,
        server: ServerId,
        files: dict[str, bytes],
    ) -> None:
        """Stage ``files`` as a snapshot and publish it (the common arrange step).

        The publish gate uses the single region rule set, so a legitimate
        unpadded working set lands in the store. The tar goes in coarse chunks,
        each one an executor job; a test of chunked streaming stages its own.
        """

        handle = await self.storage.begin_snapshot(community, server)
        await self.storage.write_snapshot(handle, tar_stream(files, chunk=64 * 1024))
        await self.storage.commit_snapshot(handle)

    async def sweep(self) -> None:
        await self._sweep()


def build_harness(
    backend: str,
    tmp_path: Path,
    *,
    version_retention: int = 10,
    max_restore_bytes: int | None = None,
) -> StorageHarness:
    """Construct a :class:`StorageHarness` for one backend (fs / object).

    ``max_restore_bytes`` injects a tiny decompressed-size cap so a restore
    gzip-bomb test trips the bound with a small fixture; ``None`` keeps the
    adapter default.
    """

    cap = _DEFAULT_MAX_RESTORE_BYTES if max_restore_bytes is None else max_restore_bytes
    if backend == "fs":
        storage: Storage = FsStorage(
            tmp_path,
            version_retention=version_retention,
            max_restore_bytes=cap,
        )

        async def _sweep() -> None:
            assert isinstance(storage, FsStorage)
            storage.sweep()

        return StorageHarness(storage=storage, _sweep=_sweep)

    bucket = FakeS3Store()
    obj = ObjectStorage(
        close_tracking_factory(fake_s3_factory(bucket)),
        version_retention=version_retention,
        max_restore_bytes=cap,
    )
    return StorageHarness(storage=obj, _sweep=obj.sweep, _objects=bucket.objects)


@pytest.fixture(params=BACKENDS)
def backend(request: pytest.FixtureRequest) -> str:
    """The backend id under test (parametrized over fs + object)."""

    param: str = request.param
    return param


@pytest.fixture
def harness(backend: str, tmp_path: Path) -> StorageHarness:
    """A :class:`StorageHarness` per backend, default version retention."""

    return build_harness(backend, tmp_path)
