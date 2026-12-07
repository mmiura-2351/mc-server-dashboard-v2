"""Test doubles for the versions context (offline, deterministic).

No live network ever (TESTING.md Section 4, the issue's NO-live-network rule): the
fake :class:`JsonFetcher` serves recorded fixture payloads keyed by URL, and the
fake :class:`JarFetcher` / :class:`JarPool` hold bytes in memory.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Callable

from mc_server_dashboard_api.versions.domain.fetcher import (
    FetchError,
    FetchNotFoundError,
    JsonFetcher,
)
from mc_server_dashboard_api.versions.domain.jar_fetcher import JarFetcher
from mc_server_dashboard_api.versions.domain.jar_pool import (
    JarPool,
    PoolEntry,
    PoolStats,
)


class FakeJsonFetcher(JsonFetcher):
    """Serve recorded JSON by URL; count calls; optionally fail every call."""

    def __init__(
        self,
        payloads: dict[str, object],
        *,
        fail: bool = False,
        not_found_urls: set[str] | None = None,
    ) -> None:
        self._payloads = payloads
        self.fail = fail
        self._not_found_urls = not_found_urls or set()
        self.calls: list[str] = []

    async def get_json(
        self, url: str, validate: Callable[[object], object] | None = None
    ) -> object:
        self.calls.append(url)
        if self.fail:
            raise FetchError(f"forced failure for {url}")
        if url in self._not_found_urls:
            raise FetchNotFoundError(f"404 for {url}")
        if url not in self._payloads:
            raise FetchError(f"no fixture for {url}")
        return self._payloads[url]

    async def get_text(
        self, url: str, validate: Callable[[str], object] | None = None
    ) -> str:
        if url in self._not_found_urls:
            raise FetchNotFoundError(f"404 for {url}")
        raise FetchError(f"no text fixture for {url}")


class FlakyJsonFetcher(JsonFetcher):
    """Fail the first ``fail_times`` calls, then serve the payload (retry tests)."""

    def __init__(self, payloads: dict[str, object], *, fail_times: int) -> None:
        self._payloads = payloads
        self._remaining_failures = fail_times
        self.calls = 0

    async def get_json(
        self, url: str, validate: Callable[[object], object] | None = None
    ) -> object:
        self.calls += 1
        if self._remaining_failures > 0:
            self._remaining_failures -= 1
            raise FetchError(f"transient failure for {url}")
        return self._payloads[url]

    async def get_text(
        self, url: str, validate: Callable[[str], object] | None = None
    ) -> str:
        raise FetchError(f"no text fixture for {url}")


class FakeDocumentFetcher(JsonFetcher):
    """Serve recorded text and JSON documents by URL (the Forge catalog needs both)."""

    def __init__(
        self,
        *,
        texts: dict[str, str],
        payloads: dict[str, object],
        fail: bool = False,
        not_found_urls: set[str] | None = None,
    ) -> None:
        self.texts = texts
        self._payloads = payloads
        self.fail = fail
        self._not_found_urls = not_found_urls or set()
        self.calls: list[str] = []

    async def get_json(
        self, url: str, validate: Callable[[object], object] | None = None
    ) -> object:
        self.calls.append(url)
        if self.fail:
            raise FetchError(f"forced failure for {url}")
        if url in self._not_found_urls:
            raise FetchNotFoundError(f"404 for {url}")
        if url not in self._payloads:
            raise FetchError(f"no fixture for {url}")
        return self._payloads[url]

    async def get_text(
        self, url: str, validate: Callable[[str], object] | None = None
    ) -> str:
        self.calls.append(url)
        if self.fail:
            raise FetchError(f"forced failure for {url}")
        if url in self._not_found_urls:
            raise FetchNotFoundError(f"404 for {url}")
        if url not in self.texts:
            raise FetchError(f"no text fixture for {url}")
        return self.texts[url]


class GatedDocumentFetcher(FakeDocumentFetcher):
    """Hold every call while ``gate`` is clear: a source that does not answer."""

    def __init__(self, *, texts: dict[str, str], payloads: dict[str, object]) -> None:
        super().__init__(texts=texts, payloads=payloads)
        self.gate = asyncio.Event()
        self.gate.set()
        # Each call as it starts; ``calls`` gets it only once the gate opens.
        self.started: list[str] = []

    async def get_json(
        self, url: str, validate: Callable[[object], object] | None = None
    ) -> object:
        self.started.append(url)
        await self.gate.wait()
        return await super().get_json(url)

    async def get_text(
        self, url: str, validate: Callable[[str], object] | None = None
    ) -> str:
        self.started.append(url)
        await self.gate.wait()
        return await super().get_text(url)


class FakeJarFetcher(JarFetcher):
    """Return recorded JAR bytes by URL."""

    def __init__(self, blobs: dict[str, bytes]) -> None:
        self._blobs = blobs
        self.calls: list[str] = []

    async def fetch(self, url: str) -> bytes:
        self.calls.append(url)
        return self._blobs[url]


# Store time reported for a JAR seeded straight into ``stored`` without a stamp.
# Fixed and far future so the GC's safety window spares it under *any* clock: a
# test that seeds a JAR and forgets the stamp then reddens on the delete it was
# not asserting, instead of passing by accident. Reading the host clock here made
# that fail-loud property depend on the host clock running later than the test's
# fixed ``now`` minus the window — an unstated environmental assumption (#2529).
# Spelled identically in ``tests/storage/fake_s3.py`` and
# ``tests/servers/fakes.py`` (issue #2576).
_UNSTAMPED_STORE_TIME = dt.datetime(9999, 1, 1, tzinfo=dt.UTC)


class FakeJarPool(JarPool):
    """In-memory content-addressed JAR pool."""

    def __init__(self, *, clock: Callable[[], dt.datetime] | None = None) -> None:
        self.stored: dict[str, bytes] = {}
        self.put_calls = 0
        # Each ``delete`` call, including the ones for keys already gone.
        self.deleted: list[str] = []
        # Store time per content key, as ``list_entries`` reports it. ``put``
        # stamps it, like both storage backends do when they store the JAR; the
        # GC tests set it to age a JAR past the safety window. A JAR seeded
        # straight into ``stored`` has none — see :data:`_UNSTAMPED_STORE_TIME`.
        self.modified_at: dict[str, dt.datetime] = {}
        self._clock = clock or (lambda: dt.datetime.now(dt.UTC))

    async def has(self, sha256: str) -> bool:
        return sha256 in self.stored

    async def put(self, data: bytes) -> str:
        import hashlib

        self.put_calls += 1
        key = hashlib.sha256(data).hexdigest()
        self.stored[key] = data
        # Both backends give a freshly pooled JAR a store time. What a *re*-put
        # does to it is backend-specific — the fs adapter always ``os.replace``s
        # the staged file (``st_mtime`` refreshes) while the object adapter
        # head-checks the content key and skips the upload (``last_modified``
        # stays) — and neither Port docstring picks a side, so the fake keeps the
        # first stamp rather than claim one backend's behaviour (issue #2529).
        # The shared Port contract controls the clock; ordinary use-case tests
        # retain the UTC host-clock default, while
        # ``tests/versions/test_ensure_jar.py``'s ``_PastClock`` stops ageing the
        # JAR the test just put if this line ever stamps the far-future sentinel.
        self.modified_at.setdefault(key, self._clock())
        return key

    async def stats(self) -> PoolStats:
        return PoolStats(
            count=len(self.stored),
            total_bytes=sum(len(b) for b in self.stored.values()),
        )

    async def list_entries(self) -> list[PoolEntry]:
        return [
            PoolEntry(
                sha256=key,
                size_bytes=len(data),
                modified_at=self.modified_at.get(key, _UNSTAMPED_STORE_TIME),
            )
            for key, data in self.stored.items()
        ]

    async def delete(self, sha256: str) -> None:
        self.deleted.append(sha256)
        self.stored.pop(sha256, None)
        self.modified_at.pop(sha256, None)
