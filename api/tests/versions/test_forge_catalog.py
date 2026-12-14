"""Forge catalog adapter against recorded files/maven.minecraftforge.net fixtures.

Offline, deterministic (TESTING.md Section 4, the issue's NO-live-network rule):
the fakes serve recorded fixtures keyed by URL. The pinned upstream shapes
(verified empirically with curl, issue #307):

- ``maven.minecraftforge.net/.../forge/maven-metadata.xml`` lists every
  ``<mcversion>-<forgeversion>`` pair under ``<versioning><versions>``.
- ``files.minecraftforge.net/.../forge/promotions_slim.json`` marks the
  ``<mc>-recommended`` / ``<mc>-latest`` build per MC version; the value is the
  *forge-version* segment only (e.g. ``"58.1.0"``). The metadata spells the
  build's full version ``<mc>-<value>``, or with a suffix for a few old builds.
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
async def test_lists_no_mc_version_without_an_installer_or_a_promoted_build() -> None:
    """Forge publishes no installer before 1.5.2 and promotes no 1.7.10_pre4 build
    (issue #4747)."""
    metadata = _metadata(
        "1.1-1.3.4.29",
        "1.4.7-6.6.2.534",
        "1.5.1-7.7.2.682",
        "1.5.2-7.8.1.738",
        "1.7.2-10.12.2.1161-mc172",
        "1.7.10_pre4-10.12.2.1139-prerelease",
        "1.7.10-10.13.4.1614-1.7.10",
    )
    catalog = ForgeCatalog(
        fetcher=FakeDocumentFetcher(texts={_METADATA_URL: metadata}, payloads={})
    )
    versions = await catalog.list_versions(ServerType.FORGE)
    assert [v.version for v in versions] == ["1.7.10", "1.7.2", "1.5.2"]


@pytest.mark.asyncio
async def test_resolves_recommended_build_with_sha1() -> None:
    catalog, _ = _catalog()
    source = await catalog.resolve(ServerType.FORGE, "1.21.8")
    # Recommended (58.1.0) wins over latest (58.1.18).
    assert source.url == _installer_url("1.21.8-58.1.0")
    assert source.expected_hash == _RECOMMENDED_SHA1
    assert source.hash_algorithm is HashAlgorithm.SHA1
    assert source.version == "1.21.8"
    assert source.loader_version == "58.1.0"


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


def _metadata(*versions: str) -> str:
    entries = "".join(f"<version>{v}</version>" for v in versions)
    return (
        f"<metadata><versioning><versions>{entries}</versions></versioning></metadata>"
    )


# Recorded from maven-metadata.xml and promotions_slim.json (2026-12-09): the
# promoted build, then its neighbours as the metadata lists them.
@pytest.mark.parametrize(
    ("mc", "build", "listed"),
    [
        (
            "1.7.10",
            "10.13.4.1614",
            ("1.7.10-10.13.4.1614-1.7.10", "1.7.10-10.13.4.1566-1.7.10"),
        ),
        (
            "1.7.2",
            "10.12.2.1161",
            (
                "1.7.2-10.12.2.1161-mc172",
                "1.7.2-10.12.2.1155-mc172",
                "1.7.2-10.12.2.1147",
            ),
        ),
        (
            "1.10",
            "12.18.0.2000",
            ("1.10-12.18.0.2000-1.10.0", "1.10-12.18.0.1999-1.10.0"),
        ),
    ],
)
@pytest.mark.asyncio
async def test_resolve_names_the_installer_as_the_metadata_spells_the_build(
    mc: str, build: str, listed: tuple[str, ...]
) -> None:
    """A few old builds carry a suffix only the metadata knows (issue #4870)."""
    published = listed[0]
    unlisted = {f"{mc}-{build}", f"{mc}-{build}-{mc}"} - {published}
    fetcher = FakeDocumentFetcher(
        texts={
            _METADATA_URL: _metadata(*listed),
            _installer_sha1_url(published): "c" * 40,
        },
        payloads={_PROMOTIONS_URL: {"promos": {f"{mc}-latest": build}}},
        not_found_urls={_installer_sha1_url(name) for name in unlisted},
    )
    catalog = ForgeCatalog(fetcher=fetcher)
    source = await catalog.resolve(ServerType.FORGE, mc)
    assert source.url == _installer_url(published)
    assert source.expected_hash == "c" * 40
    assert source.version == mc
    assert source.loader_version == build


@pytest.mark.asyncio
async def test_resolve_transient_outage_on_sha1_stays_unavailable() -> None:
    """A transient outage must not be misread as "version does not exist" (#2147).

    Only a 404 on the installer's .sha1 means the build has no installer.
    """
    suffixed = "1.7.10-10.13.4.1614-1.7.10"
    fetcher = _RetryCacheStyleFetcher(
        texts={_METADATA_URL: _metadata(suffixed)},
        payloads={_PROMOTIONS_URL: {"promos": {"1.7.10-recommended": "10.13.4.1614"}}},
    )
    catalog = ForgeCatalog(fetcher=fetcher)
    with pytest.raises(CatalogUnavailableError):
        await catalog.resolve(ServerType.FORGE, "1.7.10")
    assert fetcher.calls[-1] == _installer_sha1_url(suffixed)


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
async def test_resolve_raises_unknown_when_the_sha1_404s() -> None:
    """Pre-1.5.2 versions publish no installer .sha1 (issue #1941)."""
    metadata_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <metadata><versioning><versions>
      <version>1.4.7-6.6.2.534</version>
    </versions></versioning></metadata>"""
    promotions: dict[str, object] = {
        "promos": {"1.4.7-recommended": "6.6.2.534"},
    }
    fetcher = FakeDocumentFetcher(
        texts={_METADATA_URL: metadata_xml},
        payloads={_PROMOTIONS_URL: promotions},
        not_found_urls={_installer_sha1_url("1.4.7-6.6.2.534")},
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
