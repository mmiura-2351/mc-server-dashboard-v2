"""Forge catalog adapter against recorded files/maven.minecraftforge.net fixtures.

Offline, deterministic (TESTING.md Section 4, the issue's NO-live-network rule):
the fakes serve recorded fixtures keyed by URL. The pinned upstream shapes
(verified empirically with curl, issue #307):

- ``maven.minecraftforge.net/.../forge/maven-metadata.xml`` lists every
  ``<mcversion>-<forgeversion>`` pair under ``<versioning><versions>``.
- ``files.minecraftforge.net/.../forge/promotions_slim.json`` marks the
  ``<mc>-recommended`` / ``<mc>-latest`` build per MC version; the value is the
  *forge-version* segment only (e.g. ``"58.1.0"``), so the full version is
  ``<mc>-<value>``.
- the installer JAR is ``.../forge/<v>/forge-<v>-installer.jar`` with a sibling
  ``.sha1`` whose body is the bare lowercase-hex SHA-1.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from mc_server_dashboard_api.versions.adapters.forge import (
    _METADATA_URL,
    _PROMOTIONS_URL,
    ForgeCatalog,
    _installer_sha1_url,
    _installer_url,
)
from mc_server_dashboard_api.versions.domain.errors import (
    CatalogUnavailableError,
    UnknownVersionError,
)
from mc_server_dashboard_api.versions.domain.fetcher import (
    FetchNotFoundError,
    JsonFetcher,
)
from mc_server_dashboard_api.versions.domain.value_objects import (
    HashAlgorithm,
    ServerType,
)
from tests.versions.fakes import FakeDocumentFetcher

# maven-metadata.xml lists versions oldest-first within each MC line, interleaved
# across MC versions (the real document is not globally sorted). Each entry is
# ``<mcversion>-<forgeversion>``.
_METADATA_XML = """<?xml version="1.0" encoding="UTF-8"?>
<metadata>
  <groupId>net.minecraftforge</groupId>
  <artifactId>forge</artifactId>
  <versioning>
    <latest>1.21.8-58.1.18</latest>
    <release>1.21.8-58.1.18</release>
    <versions>
      <version>1.20.1-47.4.0</version>
      <version>1.20.1-47.4.10</version>
      <version>1.21.1-52.1.0</version>
      <version>1.21.8-58.1.0</version>
      <version>1.21.8-58.1.18</version>
    </versions>
    <lastUpdated>20260527161535</lastUpdated>
  </versioning>
</metadata>
"""

# promotions_slim.json: keys ``<mc>-latest`` / ``<mc>-recommended``; the value is
# the forge-version segment only.
_PROMOTIONS = {
    "homepage": "https://files.minecraftforge.net/net/minecraftforge/forge/",
    "promos": {
        "1.20.1-latest": "47.4.10",
        "1.20.1-recommended": "47.4.0",
        "1.21.1-latest": "52.1.0",
        # 1.21.1 has no recommended build (latest-only line).
        "1.21.8-latest": "58.1.18",
        "1.21.8-recommended": "58.1.0",
    },
}

_RECOMMENDED_SHA1 = "a" * 40  # forge-1.21.8-58.1.0-installer.jar.sha1


def _catalog(fail: bool = False) -> tuple[ForgeCatalog, FakeDocumentFetcher]:
    sha1_url = _installer_sha1_url("1.21.8-58.1.0")
    fetcher = FakeDocumentFetcher(
        texts={_METADATA_URL: _METADATA_XML, sha1_url: f"{_RECOMMENDED_SHA1}\n"},
        payloads={_PROMOTIONS_URL: _PROMOTIONS},
        fail=fail,
    )
    return ForgeCatalog(fetcher=fetcher), fetcher


@pytest.mark.asyncio
async def test_lists_distinct_mc_versions_newest_first() -> None:
    catalog, _ = _catalog()
    versions = await catalog.list_versions(ServerType.FORGE)
    assert [v.version for v in versions] == ["1.21.8", "1.21.1", "1.20.1"]
    assert all(v.server_type is ServerType.FORGE for v in versions)


@pytest.mark.asyncio
async def test_resolves_recommended_build_with_sha1() -> None:
    catalog, _ = _catalog()
    source = await catalog.resolve(ServerType.FORGE, "1.21.8")
    # Recommended (58.1.0) wins over latest (58.1.18).
    assert source.url == _installer_url("1.21.8-58.1.0")
    assert source.expected_hash == _RECOMMENDED_SHA1
    assert source.hash_algorithm is HashAlgorithm.SHA1
    assert source.version == "1.21.8"


@pytest.mark.asyncio
async def test_resolve_falls_back_to_latest_when_no_recommended() -> None:
    catalog, fetcher = _catalog()
    # 1.21.1 is latest-only; the installer sha1 fixture must exist for its latest.
    fetcher.texts[_installer_sha1_url("1.21.1-52.1.0")] = "b" * 40
    source = await catalog.resolve(ServerType.FORGE, "1.21.1")
    assert source.url == _installer_url("1.21.1-52.1.0")
    assert source.expected_hash == "b" * 40


@pytest.mark.asyncio
async def test_resolve_unknown_mc_version_raises() -> None:
    catalog, _ = _catalog()
    with pytest.raises(UnknownVersionError):
        await catalog.resolve(ServerType.FORGE, "9.9.9")


class _RetryCacheStyleFetcher(JsonFetcher):
    """Simulate the RetryCachingFetcher.

    A 404 surfaces as :class:`FetchNotFoundError` (the wrapper re-raises it
    without retrying); any other missing URL means the retry budget was spent
    and surfaces as :class:`CatalogUnavailableError`.
    """

    def __init__(
        self,
        *,
        texts: dict[str, str],
        payloads: dict[str, object],
        not_found_urls: set[str] | None = None,
    ) -> None:
        self._texts = texts
        self._payloads = payloads
        self._not_found_urls = not_found_urls or set()
        self.calls: list[str] = []

    async def get_json(
        self, url: str, validate: Callable[[object], object] | None = None
    ) -> object:
        self.calls.append(url)
        if url not in self._payloads:
            raise CatalogUnavailableError(url)
        return self._payloads[url]

    async def get_text(
        self, url: str, validate: Callable[[str], object] | None = None
    ) -> str:
        self.calls.append(url)
        if url in self._not_found_urls:
            raise FetchNotFoundError(f"404 for {url}")
        if url not in self._texts:
            raise CatalogUnavailableError(url)
        return self._texts[url]


def _legacy_fixtures() -> tuple[str, dict[str, object], str, str, str]:
    """Shared fixtures for the legacy-suffix tests."""
    metadata_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <metadata><versioning><versions>
      <version>1.7.10-10.13.4.1614</version>
    </versions></versioning></metadata>"""
    promotions: dict[str, object] = {
        "promos": {"1.7.10-recommended": "10.13.4.1614"},
    }
    standard = "1.7.10-10.13.4.1614"
    suffixed = "1.7.10-10.13.4.1614-1.7.10"
    legacy_sha1 = "c" * 40
    return metadata_xml, promotions, standard, suffixed, legacy_sha1


@pytest.mark.asyncio
async def test_resolve_falls_back_to_legacy_suffixed_version() -> None:
    """A 404 on the standard .sha1 falls back to legacy {mc}-{forge}-{mc} naming."""
    metadata_xml, promotions, standard, suffixed, legacy_sha1 = _legacy_fixtures()
    fetcher = FakeDocumentFetcher(
        texts={
            _METADATA_URL: metadata_xml,
            _installer_sha1_url(suffixed): legacy_sha1,
        },
        payloads={_PROMOTIONS_URL: promotions},
        not_found_urls={_installer_sha1_url(standard)},
    )
    catalog = ForgeCatalog(fetcher=fetcher)
    source = await catalog.resolve(ServerType.FORGE, "1.7.10")
    assert source.url == _installer_url(suffixed)
    assert source.expected_hash == legacy_sha1
    assert source.hash_algorithm is HashAlgorithm.SHA1
    assert source.version == "1.7.10"


@pytest.mark.asyncio
async def test_resolve_legacy_suffix_with_retry_cache_404() -> None:
    """Same fallback through the production retry-cache wrapper's 404 surface."""
    metadata_xml, promotions, standard, suffixed, legacy_sha1 = _legacy_fixtures()
    fetcher = _RetryCacheStyleFetcher(
        texts={
            _METADATA_URL: metadata_xml,
            _installer_sha1_url(suffixed): legacy_sha1,
        },
        payloads={_PROMOTIONS_URL: promotions},
        not_found_urls={_installer_sha1_url(standard)},
    )
    catalog = ForgeCatalog(fetcher=fetcher)
    source = await catalog.resolve(ServerType.FORGE, "1.7.10")
    assert source.url == _installer_url(suffixed)
    assert source.expected_hash == legacy_sha1
    assert source.hash_algorithm is HashAlgorithm.SHA1
    assert source.version == "1.7.10"


@pytest.mark.asyncio
async def test_resolve_transient_outage_on_standard_sha1_stays_unavailable() -> None:
    """A transient outage must not be misread as "version does not exist" (#2147).

    The legacy fallback is for definitive 404s only: a modern version has no
    legacy-suffixed name, so falling back on a transient failure would 404 there
    and report UnknownVersionError (422) for a version that exists.
    """
    metadata_xml, promotions, standard, _suffixed, _sha1 = _legacy_fixtures()
    fetcher = _RetryCacheStyleFetcher(
        texts={_METADATA_URL: metadata_xml},
        payloads={_PROMOTIONS_URL: promotions},
    )
    catalog = ForgeCatalog(fetcher=fetcher)
    with pytest.raises(CatalogUnavailableError):
        await catalog.resolve(ServerType.FORGE, "1.7.10")
    assert fetcher.calls[-1] == _installer_sha1_url(standard)


def test_installer_url_encodes_special_characters() -> None:
    """Defense-in-depth: special chars in full_version are percent-encoded."""
    url = _installer_url("1.21.8-58.1.0")
    assert "/1.21.8-58.1.0/" in url  # normal version passes through unchanged

    url = _installer_url("1.21/../etc")
    assert "1.21%2F..%2Fetc" in url
    assert "1.21/../etc" not in url


def test_installer_sha1_url_encodes_special_characters() -> None:
    url = _installer_sha1_url("1.21/../etc")
    assert "1.21%2F..%2Fetc" in url
    assert "1.21/../etc" not in url


@pytest.mark.asyncio
async def test_resolve_raises_unknown_when_both_sha1_fetches_404() -> None:
    """Pre-1.5.2 versions: neither standard nor legacy .sha1 exists (issue #1941)."""
    metadata_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <metadata><versioning><versions>
      <version>1.4.7-6.6.2.534</version>
    </versions></versioning></metadata>"""
    promotions: dict[str, object] = {
        "promos": {"1.4.7-recommended": "6.6.2.534"},
    }
    standard = "1.4.7-6.6.2.534"
    legacy = "1.4.7-6.6.2.534-1.4.7"
    fetcher = FakeDocumentFetcher(
        texts={_METADATA_URL: metadata_xml},
        payloads={_PROMOTIONS_URL: promotions},
        not_found_urls={_installer_sha1_url(standard), _installer_sha1_url(legacy)},
    )
    catalog = ForgeCatalog(fetcher=fetcher)
    with pytest.raises(UnknownVersionError) as excinfo:
        await catalog.resolve(ServerType.FORGE, "1.4.7")
    assert isinstance(excinfo.value.__cause__, FetchNotFoundError)


@pytest.mark.asyncio
async def test_non_forge_request_rejected() -> None:
    catalog, _ = _catalog()
    with pytest.raises(UnknownVersionError):
        await catalog.list_versions(ServerType.VANILLA)
