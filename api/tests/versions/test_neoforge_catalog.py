"""NeoForge catalog adapter against a recorded maven.neoforged.net excerpt.

Offline, deterministic (TESTING.md Section 4): the fake serves recorded
documents keyed by URL. The excerpt keeps the metadata's own order, which is not
sorted, and holds every version form the adapter reads or skips.
"""

from __future__ import annotations

import pytest

from mc_server_dashboard_api.versions.adapters.neoforge import (
    _METADATA_URL,
    NeoForgeCatalog,
    _installer_url,
)
from mc_server_dashboard_api.versions.domain.errors import UnknownVersionError
from mc_server_dashboard_api.versions.domain.value_objects import (
    HashAlgorithm,
    ServerType,
)
from tests.versions.fakes import FakeDocumentFetcher

# ``20.2.94-beta`` is made up: no line publishes a beta after its first release
# yet, and without one a newest build could pass for the newest release.
_METADATA_XML = """<?xml version="1.0" encoding="UTF-8"?>
<metadata>
  <groupId>net.neoforged</groupId>
  <artifactId>neoforge</artifactId>
  <versioning>
    <latest>26.4.0.31-beta</latest>
    <release>26.4.0.31-beta</release>
    <versions>
      <version>20.2.3-beta</version>
      <version>20.2.93</version>
      <version>20.3.8-beta</version>
      <version>21.0.167</version>
      <version>0.25w14craftmine.5-beta</version>
      <version>26.1.0.0-alpha.1+snapshot-1</version>
      <version>26.1.2.130</version>
      <version>26.4.0.31-beta</version>
      <version>20.2.94-beta</version>
    </versions>
    <lastUpdated>20261214000000</lastUpdated>
  </versioning>
</metadata>
"""

_SHA256 = {"20.2.93": "a" * 64, "26.4.0.31-beta": "b" * 64}


def _catalog(*, not_found_urls: set[str] | None = None) -> NeoForgeCatalog:
    texts = {_METADATA_URL: _METADATA_XML}
    for build, digest in _SHA256.items():
        texts[f"{_installer_url(build)}.sha256"] = f"{digest}\n"
    fetcher = FakeDocumentFetcher(
        texts=texts, payloads={}, not_found_urls=not_found_urls
    )
    return NeoForgeCatalog(fetcher=fetcher)


@pytest.mark.asyncio
async def test_lists_the_minecraft_versions_of_its_builds_newest_first() -> None:
    versions = await _catalog().list_versions(ServerType.NEOFORGE)

    assert [v.version for v in versions] == [
        "26.4",
        "26.1.2",
        "1.21",
        "1.20.3",
        "1.20.2",
    ]
    assert all(v.server_type is ServerType.NEOFORGE for v in versions)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mc", "build"),
    [
        pytest.param("1.20.2", "20.2.93", id="newest-release"),
        pytest.param("26.4", "26.4.0.31-beta", id="newest-beta-without-a-release"),
    ],
)
async def test_resolves_the_installer_of_the_chosen_build_with_its_sha256(
    mc: str, build: str
) -> None:
    source = await _catalog().resolve(ServerType.NEOFORGE, mc)

    assert source.url == (
        "https://maven.neoforged.net/releases/net/neoforged/neoforge/"
        f"{build}/neoforge-{build}-installer.jar"
    )
    assert source.expected_hash == _SHA256[build]
    assert source.hash_algorithm is HashAlgorithm.SHA256
    assert source.version == mc
    assert source.loader_version == build


@pytest.mark.asyncio
async def test_resolve_without_a_sha256_sidecar_is_an_unknown_version() -> None:
    catalog = _catalog(not_found_urls={f"{_installer_url('26.1.2.130')}.sha256"})

    with pytest.raises(UnknownVersionError):
        await catalog.resolve(ServerType.NEOFORGE, "26.1.2")
