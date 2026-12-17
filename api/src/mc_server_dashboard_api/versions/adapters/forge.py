"""Forge catalog adapter: the Forge Maven + promotions feed (FR-VER-1/2, #307).

Resolution walks two upstream documents through the injected document fetcher (so
the retry + cache wrapper and the offline-fixture tests compose over it). The
shapes were verified empirically with curl (issue #307):

1. ``maven.minecraftforge.net/.../forge/maven-metadata.xml`` lists every
   published ``<mcversion>-<forgeversion>`` pair under ``<versioning><versions>``
   (not globally sorted). ``list_versions`` projects these to the *distinct* MC
   versions, newest-first (consistent with the sibling catalogs), from 1.5.2 on,
   the first with an installer, and without ``1.7.10_pre4``, which has no
   promoted build (issue #4747).
2. ``files.minecraftforge.net/.../forge/promotions_slim.json`` marks the
   ``<mc>-recommended`` / ``<mc>-latest`` build per MC version; the value is the
   *forge-version* segment only (e.g. ``"58.1.0"``). ``resolve`` picks the
   recommended build, falling back to the latest when an MC line has no
   recommended promotion, and takes the build's full version as the metadata
   spells it: ``<mc>-<value>``, or with a suffix for a few old builds
   (``1.7.10-10.13.4.1614-1.7.10``, ``1.7.2-10.12.2.1161-mc172``,
   ``1.10-12.18.0.2000-1.10.0``; issue #4870).

The resolved :class:`JarSource` points at the **installer** JAR
(``.../forge/<v>/forge-<v>-installer.jar``); the worker runs the supervised
``--installServer`` step on first start (the ``LAUNCH_MODE_FORGE_ARGSFILE`` path,
issue #305/#306). Forge publishes a sibling ``.sha1`` for the installer (body: a
bare lowercase-hex SHA-1), so the download is verified through the existing
hash-verification seam (SHA-1, like vanilla).
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote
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

_MAVEN = "https://maven.minecraftforge.net/net/minecraftforge/forge"
_METADATA_URL = f"{_MAVEN}/maven-metadata.xml"
_PROMOTIONS_URL = (
    "https://files.minecraftforge.net/net/minecraftforge/forge/promotions_slim.json"
)
# Forge publishes no installer before MC 1.5.2 and promotes no build of
# ``1.7.10_pre4``, so no start can provision those versions (issue #4747).
_FIRST_INSTALLER_MC = (1, 5, 2)
_UNPROMOTED_MC = frozenset({"1.7.10_pre4"})


def _installer_url(full_version: str) -> str:
    v = quote(full_version, safe="")
    return f"{_MAVEN}/{v}/forge-{v}-installer.jar"


def _installer_sha1_url(full_version: str) -> str:
    return f"{_installer_url(full_version)}.sha1"


@dataclass(frozen=True)
class ForgeCatalog(VersionCatalog):
    """Resolve Forge installer JARs from the Forge Maven + promotions feed."""

    fetcher: JsonFetcher

    async def list_versions(self, server_type: ServerType) -> list[VersionRef]:
        _require_forge(server_type)
        try:
            metadata = await self.fetcher.get_text_cached(
                _METADATA_URL, validate=_listed_mc_versions
            )
        except FetchNotFoundError as exc:
            # The listing itself is missing: the source is unusable (#4316).
            raise CatalogUnavailableError(str(exc)) from exc
        return [
            VersionRef(server_type=ServerType.FORGE, version=mc)
            for mc in _listed_mc_versions(metadata)
        ]

    async def resolve(self, server_type: ServerType, version: str) -> JarSource:
        _require_forge(server_type)
        try:
            metadata = await self.fetcher.get_text(
                _METADATA_URL, validate=_listed_mc_versions
            )
            if version not in set(_distinct_mc_versions(metadata)):
                raise UnknownVersionError(f"forge {version}")
            promotions = await self.fetcher.get_json(_PROMOTIONS_URL, validate=_promos)
        except FetchNotFoundError as exc:
            # A listing itself is missing: the source is unusable (#4378).
            raise CatalogUnavailableError(str(exc)) from exc
        forge_version = _promoted_build(promotions, version)
        if forge_version is None:
            raise UnknownVersionError(f"forge {version} has no promoted build")
        full_version = _published_name(metadata, version, forge_version)
        try:
            sha1 = (
                await self.fetcher.get_text(_installer_sha1_url(full_version))
            ).strip()
        except FetchNotFoundError as exc:
            # Only a 404 says the build has no installer (issue #1941); any other
            # failure propagates as unavailable (issue #2147).
            raise UnknownVersionError(f"forge {version}") from exc
        return JarSource(
            server_type=ServerType.FORGE,
            version=version,
            url=_installer_url(full_version),
            expected_hash=sha1,
            hash_algorithm=HashAlgorithm.SHA1,
            loader_version=forge_version,
        )


def _require_forge(server_type: ServerType) -> None:
    if server_type is not ServerType.FORGE:
        raise UnknownVersionError(f"forge catalog cannot serve {server_type.value}")


def _distinct_mc_versions(metadata: str) -> list[str]:
    """MC versions present in the metadata, distinct and newest-first.

    The metadata lists ``<mcversion>-<forgeversion>`` entries in publish order
    (not globally sorted), so the projected MC versions are sorted newest-first to
    match the sibling catalogs' ordering.
    """

    mcs: list[str] = []
    seen: set[str] = set()
    for full in _versions(metadata):
        mc, _, forge = full.partition("-")
        if not forge:  # malformed entry without a forge segment; skip it.
            continue
        if mc not in seen:
            seen.add(mc)
            mcs.append(mc)
    return sorted(mcs, key=_mc_sort_key, reverse=True)


def _listed_mc_versions(metadata: str) -> list[str]:
    """The MC versions the listing offers, newest-first, which are never none.

    From 1.5.2 on, the first with an installer, and without ``1.7.10_pre4``,
    which has no promoted build (issue #4747). No source ever lists nothing:
    metadata with no such version, empty or with every entry filtered out, is
    refused, so it keeps the cache (#4392, #4887).
    """

    mcs = [
        mc
        for mc in _distinct_mc_versions(metadata)
        if _mc_sort_key(mc) >= _FIRST_INSTALLER_MC and mc not in _UNPROMOTED_MC
    ]
    if not mcs:
        raise UnknownVersionError("forge metadata lists no version")
    return mcs


def _versions(metadata: str) -> list[str]:
    try:
        root = ElementTree.fromstring(metadata)
    except ElementTree.ParseError as exc:
        raise UnknownVersionError("malformed forge metadata") from exc
    return [
        e.text.strip()
        for e in root.findall("./versioning/versions/version")
        if e.text and e.text.strip()
    ]


def _mc_sort_key(mc: str) -> tuple[int, ...]:
    """Sort key for an MC version string by numeric dot-segments.

    A non-numeric segment sorts as 0 so a malformed entry never crashes the sort.
    """

    parts: list[int] = []
    for segment in mc.split("."):
        parts.append(int(segment) if segment.isdigit() else 0)
    return tuple(parts)


def _promoted_build(promotions: object, mc: str) -> str | None:
    """The recommended (else latest) forge-version segment for ``mc``, or None."""

    promos = _promos(promotions)
    recommended = promos.get(f"{mc}-recommended")
    if isinstance(recommended, str):
        return recommended
    latest = promos.get(f"{mc}-latest")
    if isinstance(latest, str):
        return latest
    return None


def _published_name(metadata: str, mc: str, build: str) -> str:
    """The full version of ``mc``'s promoted ``build`` as the metadata spells it.

    Most builds are listed as ``<mc>-<build>``; a few old ones carry a suffix that
    only the metadata knows (issue #4870). A build the metadata does not list, such
    as a cached copy older than the promotion, keeps the plain name.
    """

    plain = f"{mc}-{build}"
    names = _versions(metadata)
    if plain in names:
        return plain
    return next((n for n in names if n.startswith(f"{plain}-")), plain)


def _promos(promotions: object) -> dict[str, object]:
    """The promotions feed's ``promos`` map, which is never empty.

    No source ever promotes nothing: refuse it, so it keeps the cache (#4392). A
    map with no promotion for the asked MC version is valid: that version has no
    promoted build.
    """

    if not isinstance(promotions, dict):
        raise UnknownVersionError("malformed forge promotions")
    promos = promotions.get("promos")
    if not isinstance(promos, dict):
        raise UnknownVersionError("malformed forge promotions")
    if not promos:
        raise UnknownVersionError("empty forge promotions")
    return promos
