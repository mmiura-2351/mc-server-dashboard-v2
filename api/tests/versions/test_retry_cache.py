"""Retry + cache behaviour of :class:`RetryCachingFetcher` (FR-VER-2)."""

from __future__ import annotations

import asyncio
import logging

import pytest

from mc_server_dashboard_api.versions.adapters.retry_cache import RetryCachingFetcher
from mc_server_dashboard_api.versions.domain.errors import (
    CatalogUnavailableError,
    UnknownVersionError,
)
from mc_server_dashboard_api.versions.domain.fetcher import FetchNotFoundError
from tests.versions.fakes import (
    FakeJsonFetcher,
    FlakyJsonFetcher,
    GatedDocumentFetcher,
)

_URL = "https://example.test/manifest.json"
_PAYLOAD = {"ok": True}

# A cached read with no usable entry behaves as the plain read (issue #4097).
_both_reads = pytest.mark.parametrize("read", ["get_json", "get_json_cached"])


async def _no_sleep(_: float) -> None:
    return None


async def _background_tasks_done() -> None:
    await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))


@_both_reads
@pytest.mark.asyncio
async def test_retries_then_succeeds(read: str) -> None:
    inner = FlakyJsonFetcher({_URL: _PAYLOAD}, fail_times=2)
    fetcher = RetryCachingFetcher(inner=inner, attempts=3, sleep=_no_sleep)
    assert await getattr(fetcher, read)(_URL) == _PAYLOAD
    assert inner.calls == 3


@_both_reads
@pytest.mark.asyncio
async def test_exhausted_retries_with_no_cache_raise(read: str) -> None:
    inner = FakeJsonFetcher({_URL: _PAYLOAD}, fail=True)
    fetcher = RetryCachingFetcher(inner=inner, attempts=2, sleep=_no_sleep)
    # The bare FetchError is translated to the typed domain error at this choke
    # point so consumers never see a bare Exception leak out as a 500.
    with pytest.raises(CatalogUnavailableError):
        await getattr(fetcher, read)(_URL)


@pytest.mark.asyncio
async def test_serves_last_good_cache_when_source_down() -> None:
    inner = FakeJsonFetcher({_URL: _PAYLOAD})
    fetcher = RetryCachingFetcher(inner=inner, attempts=2, sleep=_no_sleep)
    # Prime the cache with a good fetch.
    assert await fetcher.get_json(_URL) == _PAYLOAD
    # Source goes down: the last-good payload still serves.
    inner.fail = True
    assert await fetcher.get_json(_URL) == _PAYLOAD


@_both_reads
@pytest.mark.asyncio
async def test_invalidate_forces_a_live_fetch(read: str) -> None:
    # Invalidating drops the last-good payload, and a refresh it overtook does not
    # bring it back, so a subsequent source-down read fails instead of serving
    # stale.
    inner = GatedDocumentFetcher(texts={}, payloads={_URL: _PAYLOAD})
    fetcher = RetryCachingFetcher(inner=inner, attempts=1, sleep=_no_sleep)
    assert await fetcher.get_json(_URL) == _PAYLOAD  # primes the cache
    inner.gate.clear()
    assert await fetcher.get_json_cached(_URL) == _PAYLOAD
    await asyncio.sleep(0)
    assert len(inner.started) == 2  # the refresh is running
    cleared = fetcher.invalidate(lambda url: True)
    assert cleared == 1
    inner.gate.set()
    await _background_tasks_done()
    inner.fail = True
    with pytest.raises(CatalogUnavailableError):
        await getattr(fetcher, read)(_URL)


@pytest.mark.asyncio
async def test_invalidate_predicate_clears_only_matching() -> None:
    other = "https://other.test/manifest.json"
    inner = FakeJsonFetcher({_URL: _PAYLOAD, other: {"other": True}})
    fetcher = RetryCachingFetcher(inner=inner, attempts=1, sleep=_no_sleep)
    await fetcher.get_json(_URL)
    await fetcher.get_json(other)
    cleared = fetcher.invalidate(lambda url: url == _URL)
    assert cleared == 1
    # Source down: _URL has no fallback (invalidated) and fails; ``other`` still
    # serves its last-good payload.
    inner.fail = True
    with pytest.raises(CatalogUnavailableError):
        await fetcher.get_json(_URL)
    assert await fetcher.get_json(other) == {"other": True}


@_both_reads
@pytest.mark.asyncio
async def test_expired_cache_does_not_serve(read: str) -> None:
    clock = [0.0]
    inner = FakeJsonFetcher({_URL: _PAYLOAD})
    fetcher = RetryCachingFetcher(
        inner=inner,
        attempts=1,
        cache_ttl=10.0,
        sleep=_no_sleep,
        monotonic=lambda: clock[0],
    )
    assert await fetcher.get_json(_URL) == _PAYLOAD
    inner.fail = True
    clock[0] = 100.0  # past the TTL
    with pytest.raises(CatalogUnavailableError):
        await getattr(fetcher, read)(_URL)


@_both_reads
@pytest.mark.asyncio
async def test_not_found_is_not_retried(read: str) -> None:
    """A 404 is definitive — retrying won't help (#1539)."""

    inner = FakeJsonFetcher({}, not_found_urls={_URL})
    fetcher = RetryCachingFetcher(inner=inner, attempts=3, sleep=_no_sleep)
    with pytest.raises(FetchNotFoundError):
        await getattr(fetcher, read)(_URL)
    # Only one attempt: the 404 was not retried.
    assert len(inner.calls) == 1


@pytest.mark.asyncio
async def test_cached_read_refreshes_one_at_a_time_and_survives_a_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    payloads: dict[str, object] = {_URL: "old"}
    inner = GatedDocumentFetcher(texts={}, payloads=payloads)
    fetcher = RetryCachingFetcher(inner=inner, attempts=1, sleep=_no_sleep)
    await fetcher.get_json(_URL)  # primes the cache
    payloads[_URL] = "new"
    inner.gate.clear()
    for _ in range(3):
        assert await fetcher.get_json_cached(_URL) == "old"
        await asyncio.sleep(0)
    assert len(inner.started) == 2  # the prime and one refresh
    inner.gate.set()
    await _background_tasks_done()

    inner.fail = True
    with caplog.at_level(logging.WARNING):
        assert await fetcher.get_json_cached(_URL) == "new"
        await _background_tasks_done()
    assert f"background refresh of {_URL} failed" in caplog.text
    assert await fetcher.get_json_cached(_URL) == "new"
    await _background_tasks_done()


def _reject_bad(payload: object) -> object:
    if payload == "bad":
        raise UnknownVersionError("malformed")
    return payload


@_both_reads
@pytest.mark.asyncio
async def test_a_payload_validate_rejects_is_not_cached(read: str) -> None:
    """A 200 the reader cannot parse never replaces a good entry (issue #4315)."""

    payloads: dict[str, object] = {_URL: "good"}
    inner = FakeJsonFetcher(payloads)
    fetcher = RetryCachingFetcher(inner=inner, attempts=1, sleep=_no_sleep)
    assert await fetcher.get_json(_URL, _reject_bad) == "good"  # primes the cache
    payloads[_URL] = "bad"
    if read == "get_json":
        with pytest.raises(UnknownVersionError):
            await fetcher.get_json(_URL, _reject_bad)
    else:
        # Served from the cache; the refresh it starts gets the bad payload.
        assert await fetcher.get_json_cached(_URL, _reject_bad) == "good"
        await _background_tasks_done()
    inner.fail = True  # from here on only the cache answers
    assert await fetcher.get_json(_URL) == "good"
