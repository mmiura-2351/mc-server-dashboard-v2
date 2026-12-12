"""Vanilla catalog adapter: the Mojang version manifest (FR-VER-1/2).

Resolution is two hops, both through the injected :class:`JsonFetcher` (so the
retry + cache wrapper and the offline-fixture tests compose over it):

1. ``version_manifest_v2.json`` lists every version id and a per-version URL.
2. the per-version JSON carries ``downloads.server`` — the ``server.jar`` URL and
   its SHA-1.

Only ``release`` versions are listed (snapshots are not offered at M1), from 1.2.5
on: the releases before it have no ``downloads.server`` in their JSON (issue
#4747). A version whose JSON has no ``downloads.server`` is treated as
unresolvable.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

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

_MANIFEST_URL = "https://launchermeta.mojang.com/mc/game/version_manifest_v2.json"
# The releases whose version document has no ``downloads.server``: Mojang publishes
# no server JAR before 1.2.5, so no start can provision them (issue #4747).
_NO_SERVER_DOWNLOAD = frozenset({"1.0", "1.1", "1.2.1", "1.2.2", "1.2.3", "1.2.4"})


@dataclass(frozen=True)
class VanillaCatalog(VersionCatalog):
    """Resolve vanilla server JARs from the Mojang version manifest."""

    fetcher: JsonFetcher

    async def list_versions(self, server_type: ServerType) -> list[VersionRef]:
        _require_vanilla(server_type)
        try:
            manifest = await self.fetcher.get_json_cached(
                _MANIFEST_URL, validate=_release_ids
            )
        except FetchNotFoundError as exc:
            # The listing itself is missing: the source is unusable (#4316).
            raise CatalogUnavailableError(str(exc)) from exc
        return [
            VersionRef(server_type=ServerType.VANILLA, version=version_id)
            for version_id in _release_ids(manifest)
        ]

    async def resolve(self, server_type: ServerType, version: str) -> JarSource:
        _require_vanilla(server_type)
        try:
            manifest = await self.fetcher.get_json(_MANIFEST_URL, validate=_release_ids)
        except FetchNotFoundError as exc:
            # The listing itself is missing: the source is unusable (#4378).
            raise CatalogUnavailableError(str(exc)) from exc
        entry = next(
            (e for e in _versions(manifest) if str(e.get("id")) == version), None
        )
        if entry is None or "url" not in entry:
            raise UnknownVersionError(f"vanilla {version}")
        try:
            detail = await self.fetcher.get_json(str(entry["url"]))
        except FetchNotFoundError as exc:
            # The version's own document is missing: this version is unknown.
            raise UnknownVersionError(f"vanilla {version}") from exc
        server = _server_download(detail)
        if server is None:
            raise UnknownVersionError(f"vanilla {version} has no server download")
        return JarSource(
            server_type=ServerType.VANILLA,
            version=version,
            url=server["url"],
            expected_hash=server["sha1"],
            hash_algorithm=HashAlgorithm.SHA1,
        )


def _require_vanilla(server_type: ServerType) -> None:
    if server_type is not ServerType.VANILLA:
        raise UnknownVersionError(f"vanilla catalog cannot serve {server_type.value}")


def _versions(manifest: object) -> list[dict[str, Any]]:
    if not isinstance(manifest, dict):
        raise UnknownVersionError("malformed vanilla manifest")
    versions = manifest.get("versions", [])
    if not isinstance(versions, list):
        raise UnknownVersionError("malformed vanilla manifest")
    return [v for v in versions if isinstance(v, dict)]


def _release_ids(manifest: object) -> list[str]:
    """The ids of the releases the manifest lists, which are never none.

    No source ever lists nothing: a manifest with no listed release, empty or
    with every entry filtered out, is refused, so it keeps the cache (#4392,
    #4864).
    """

    ids = [
        entry["id"]
        for entry in _versions(manifest)
        if entry.get("type") == "release"
        and isinstance(entry.get("id"), str)
        and entry["id"]
        and entry["id"] not in _NO_SERVER_DOWNLOAD
    ]
    if not ids:
        raise UnknownVersionError("vanilla manifest lists no release")
    return ids


def _server_download(detail: object) -> dict[str, Any] | None:
    if not isinstance(detail, dict):
        return None
    downloads = detail.get("downloads")
    if not isinstance(downloads, dict):
        return None
    server = downloads.get("server")
    if not isinstance(server, dict):
        return None
    # A url or hash that is not a non-empty string is a malformed answer, as in
    # the listings (#4863, #4992).
    url, sha1 = server.get("url"), server.get("sha1")
    if not (isinstance(url, str) and url and isinstance(sha1, str) and sha1):
        return None
    return server
