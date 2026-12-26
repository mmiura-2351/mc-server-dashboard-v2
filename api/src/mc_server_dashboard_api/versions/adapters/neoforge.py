"""NeoForge catalog adapter: the NeoForge Maven (FR-VER-1/2).

``maven.neoforged.net/.../neoforge/maven-metadata.xml`` lists every published
NeoForge build, not sorted. A build's version names the Minecraft version it
runs, in one of two forms, ``n`` being the build:

- ``a.b.n`` (``21.1.268``) runs ``1.a.b``, or ``1.a`` when ``b`` is 0;
- ``y.d.h.n`` (``26.1.2.130``) runs ``y.d.h``, or ``y.d`` when ``h`` is 0.

Either may end in ``-beta``, which NeoForge gives a build it calls unstable.
Any other form, such as a snapshot build (``26.1.0.0-alpha.1+snapshot-1``) or an
April Fools one (``0.25w14craftmine.5-beta``), is skipped rather than guessed.
NeoForge for Minecraft 1.20.1 is another artifact, ``net.neoforged:forge``, and
is not read.

``resolve`` takes the newest release build of the Minecraft version, or its
newest ``-beta`` when it has no release. The :class:`JarSource` points at that
build's installer JAR, which the Worker runs with ``--installServer`` before the
first launch (``LAUNCH_MODE_NEOFORGE_ARGSFILE``). NeoForge publishes the
installer's SHA-256 beside it, in a ``.sha256`` whose body is the bare hex
digest, so the download is verified against it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from xml.etree import ElementTree

from mc_server_dashboard_api.versions.domain.catalog import VersionCatalog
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
    JarSource,
    ServerType,
    VersionRef,
)

_MAVEN = "https://maven.neoforged.net/releases/net/neoforged/neoforge"
_METADATA_URL = f"{_MAVEN}/maven-metadata.xml"
_BUILD_VERSION = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:\.([0-9]+))?(-beta)?")


@dataclass(frozen=True)
class _Build:
    """One build of the metadata: its version as listed, and what it runs."""

    version: str
    mc: tuple[int, ...]
    number: int
    beta: bool


def _installer_url(version: str) -> str:
    return f"{_MAVEN}/{version}/neoforge-{version}-installer.jar"


@dataclass(frozen=True)
class NeoForgeCatalog(VersionCatalog):
    """Resolve NeoForge installer JARs from the NeoForge Maven."""

    fetcher: JsonFetcher

    async def list_versions(self, server_type: ServerType) -> list[VersionRef]:
        _require_neoforge(server_type)
        try:
            metadata = await self.fetcher.get_text_cached(
                _METADATA_URL, validate=_listed_builds
            )
        except FetchNotFoundError as exc:
            # The listing itself is missing: the source is unusable.
            raise CatalogUnavailableError(str(exc)) from exc
        mcs = sorted({build.mc for build in _listed_builds(metadata)}, reverse=True)
        return [
            VersionRef(server_type=ServerType.NEOFORGE, version=_dotted(mc))
            for mc in mcs
        ]

    async def resolve(self, server_type: ServerType, version: str) -> JarSource:
        _require_neoforge(server_type)
        try:
            metadata = await self.fetcher.get_text(
                _METADATA_URL, validate=_listed_builds
            )
        except FetchNotFoundError as exc:
            # The listing itself is missing: the source is unusable.
            raise CatalogUnavailableError(str(exc)) from exc
        builds = [b for b in _listed_builds(metadata) if _dotted(b.mc) == version]
        if not builds:
            raise UnknownVersionError(f"neoforge {version}")
        build = max(builds, key=lambda b: (not b.beta, b.number))
        url = _installer_url(build.version)
        try:
            sha256 = (await self.fetcher.get_text(f"{url}.sha256")).strip()
        except FetchNotFoundError as exc:
            # Only a 404 says the build has no installer; any other failure
            # propagates as unavailable.
            raise UnknownVersionError(f"neoforge {version}") from exc
        return JarSource(
            server_type=ServerType.NEOFORGE,
            version=version,
            url=url,
            expected_hash=sha256,
            hash_algorithm=HashAlgorithm.SHA256,
            loader_version=build.version,
        )


def _require_neoforge(server_type: ServerType) -> None:
    if server_type is not ServerType.NEOFORGE:
        raise UnknownVersionError(f"neoforge catalog cannot serve {server_type.value}")


def _listed_builds(metadata: str) -> list[_Build]:
    """The builds of the metadata in a form this adapter reads, never none.

    No source ever lists nothing: metadata with no such build, empty or with
    every entry skipped, is refused, so it keeps the cache.
    """

    builds = [b for v in _versions(metadata) if (b := _build(v)) is not None]
    if not builds:
        raise UnknownVersionError("neoforge metadata lists no version")
    return builds


def _build(version: str) -> _Build | None:
    match = _BUILD_VERSION.fullmatch(version)
    if match is None:
        return None
    first, second, third, fourth, beta = match.groups()
    mc: tuple[int, ...]
    if fourth is None:
        mc = (1, int(first), int(second))
        number = int(third)
    else:
        mc = (int(first), int(second), int(third))
        number = int(fourth)
    if mc[-1] == 0:
        mc = mc[:-1]
    return _Build(version=version, mc=mc, number=number, beta=beta is not None)


def _dotted(mc: tuple[int, ...]) -> str:
    return ".".join(str(part) for part in mc)


def _versions(metadata: str) -> list[str]:
    try:
        root = ElementTree.fromstring(metadata)
    except ElementTree.ParseError as exc:
        raise UnknownVersionError("malformed neoforge metadata") from exc
    return [
        e.text.strip()
        for e in root.findall("./versioning/versions/version")
        if e.text and e.text.strip()
    ]
