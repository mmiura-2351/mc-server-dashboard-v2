"""Modrinth API v2 adapter for :class:`CatalogProvider`.

Uses httpx2 with a per-request client (the same pattern as
:class:`HttpxJsonFetcher` in the versions adapters). Modrinth ToS requires a
descriptive User-Agent.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any, BinaryIO
from urllib.parse import quote

import httpx2

from mc_server_dashboard_api import upstream_json
from mc_server_dashboard_api.servers.adapters.catalog_ssrf import (
    next_logical_url,
    pin_download_url,
)
from mc_server_dashboard_api.servers.adapters.catalog_user_agent import USER_AGENT
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogDependency,
    CatalogFile,
    CatalogFileMatch,
    CatalogProject,
    CatalogProvider,
    CatalogSearchResponse,
    CatalogSearchResult,
    CatalogVersion,
)
from mc_server_dashboard_api.servers.domain.errors import (
    CatalogProjectNotFoundError,
    CatalogUpstreamFailedError,
    FileTooLargeError,
    wrap_shape_errors,
)

_BASE_URL = "https://api.modrinth.com/v2"
_METADATA_TIMEOUT = httpx2.Timeout(15.0)
_DOWNLOAD_TIMEOUT = httpx2.Timeout(120.0)
# A whole request, redirects included. The timeouts above start again with each byte, so
# they never end one that the source keeps answering slowly.
_METADATA_DEADLINE_SECONDS = 30.0
_DOWNLOAD_DEADLINE_SECONDS = 600.0
_MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024  # 512 MiB
_MAX_JSON_BYTES = 10 * 1024 * 1024  # 10 MiB
_MAX_REDIRECTS = 5
# Files per ``POST /version_files/update``. The answer carries each version's changelog,
# so this keeps it well under _MAX_JSON_BYTES.
_UPDATE_BATCH = 100

_ALLOWED_DOWNLOAD_HOSTS = frozenset(
    {
        "cdn.modrinth.com",
        "github.com",
        "objects.githubusercontent.com",
    }
)

# Hashes or project ids sent in one bulk lookup. A project in an answer measured 14-22
# KB and a version 1-12 KB, so this keeps an answer far below _MAX_JSON_BYTES.
_LOOKUP_BATCH = 100

# Resolved team-owner usernames, keyed by opaque Modrinth team ID. Team membership
# rarely changes, so a project's author is resolved once and reused across requests
# (each request builds a fresh adapter instance).
_TEAM_OWNER_CACHE: dict[str, str] = {}


class ModrinthCatalog(CatalogProvider):
    """Modrinth API v2 implementation of :class:`CatalogProvider`."""

    def __init__(self, *, base_url: str = _BASE_URL) -> None:
        self._base_url = base_url

    def _headers(self) -> dict[str, str]:
        return {"User-Agent": USER_AGENT}

    async def search(
        self,
        *,
        query: str,
        loader: str,
        game_versions: list[str],
        limit: int = 20,
        offset: int = 0,
    ) -> CatalogSearchResponse:
        # Build Modrinth facets: outer list = AND, inner list = OR.
        facets: list[list[str]] = [[f"categories:{loader}"]]
        if game_versions:
            facets.append([f"versions:{v}" for v in game_versions])
        return await self._search(
            query=query, facets=facets, limit=limit, offset=offset
        )

    async def search_modpacks(
        self,
        *,
        query: str,
        loaders: list[str],
        limit: int = 20,
        offset: int = 0,
    ) -> CatalogSearchResponse:
        # Outer list = AND, inner list = OR: a modpack for any of the loaders.
        facets = [
            ["project_type:modpack"],
            [f"categories:{loader}" for loader in loaders],
        ]
        return await self._search(
            query=query, facets=facets, limit=limit, offset=offset
        )

    async def _search(
        self, *, query: str, facets: list[list[str]], limit: int, offset: int
    ) -> CatalogSearchResponse:
        params: dict[str, str | int] = {
            "query": query,
            "facets": json.dumps(facets),
            "limit": limit,
            "offset": offset,
        }
        # A query that matches nothing answers 200 with no hits, so a 404 means
        # the endpoint itself failed.
        try:
            data = await self._get_json("/search", params=params)
        except CatalogProjectNotFoundError as exc:
            raise CatalogUpstreamFailedError(str(exc)) from exc
        return self._parse_search(data, limit=limit, offset=offset)

    async def get_project(self, project_id_or_slug: str) -> CatalogProject:
        data = await self._get_json(f"/project/{quote(project_id_or_slug, safe='')}")
        with wrap_shape_errors("modrinth"):
            author = await self._resolve_author(data.get("team"))
            return self._parse_project(data, author=author)

    async def versions_by_sha512(
        self, sha512s: list[str]
    ) -> dict[str, CatalogFileMatch]:
        found: dict[str, CatalogFileMatch] = {}
        for start in range(0, len(sha512s), _LOOKUP_BATCH):
            body = {
                "hashes": sha512s[start : start + _LOOKUP_BATCH],
                "algorithm": "sha512",
            }
            # The answer leaves out a hash Modrinth does not know, so a 404 means
            # the endpoint itself failed.
            try:
                data = await self._send("POST", "/version_files", body=body)
            except CatalogProjectNotFoundError as exc:
                raise CatalogUpstreamFailedError(str(exc)) from exc
            with wrap_shape_errors("modrinth"):
                for sha512, v in data.items():
                    version = self._parse_version(v)
                    found[sha512] = CatalogFileMatch(
                        project_id=v["project_id"],
                        version=version,
                        file=[f for f in version.files if f.sha512 == sha512][0],
                    )
        return found

    async def get_projects(self, project_ids: list[str]) -> dict[str, CatalogProject]:
        found: dict[str, CatalogProject] = {}
        for start in range(0, len(project_ids), _LOOKUP_BATCH):
            ids = json.dumps(project_ids[start : start + _LOOKUP_BATCH])
            # The answer leaves out an id Modrinth does not know, so a 404 means
            # the endpoint itself failed.
            try:
                data = await self._get_json("/projects", params={"ids": ids})
            except CatalogProjectNotFoundError as exc:
                raise CatalogUpstreamFailedError(str(exc)) from exc
            with wrap_shape_errors("modrinth"):
                for p in data:
                    project = self._parse_project(p, author=None)
                    found[project.project_id] = project
        return found

    async def list_versions(
        self,
        project_id_or_slug: str,
        *,
        loader: str | None = None,
        game_versions: list[str] | None = None,
    ) -> list[CatalogVersion]:
        params: dict[str, str | int] = {}
        if loader is not None:
            params["loaders"] = json.dumps([loader])
        if game_versions:
            params["game_versions"] = json.dumps(game_versions)
        data = await self._get_json(
            f"/project/{quote(project_id_or_slug, safe='')}/version", params=params
        )
        with wrap_shape_errors("modrinth"):
            return [self._parse_version(v) for v in data]

    async def latest_versions_by_sha512(
        self, sha512s: list[str], *, loader: str, game_versions: list[str]
    ) -> dict[str, CatalogVersion]:
        # One request answers up to _UPDATE_BATCH files, and costs one unit of
        # Modrinth's per-IP rate limit however many it carries.
        found: dict[str, CatalogVersion] = {}
        for start in range(0, len(sha512s), _UPDATE_BATCH):
            body = {
                "hashes": sha512s[start : start + _UPDATE_BATCH],
                "algorithm": "sha512",
                "loaders": [loader],
                "game_versions": game_versions,
            }
            try:
                data = await self._send("POST", "/version_files/update", body=body)
            except CatalogProjectNotFoundError as exc:
                # A batch with no known hash answers 200 {}, so a 404 means the
                # endpoint itself failed.
                raise CatalogUpstreamFailedError(str(exc)) from exc
            with wrap_shape_errors("modrinth"):
                found.update(
                    {sha512: self._parse_version(v) for sha512, v in data.items()}
                )
        return found

    async def download_file(self, url: str) -> bytes:
        chunks: list[bytes] = []

        async def keep(chunk: bytes) -> None:
            chunks.append(chunk)

        await self._download(url, keep, max_bytes=_MAX_DOWNLOAD_BYTES)
        return b"".join(chunks)

    async def download_file_to(
        self, url: str, out: BinaryIO, *, max_bytes: int
    ) -> None:
        async def write(chunk: bytes) -> None:
            await asyncio.to_thread(out.write, chunk)

        await self._download(url, write, max_bytes=max_bytes)

    async def _download(
        self,
        url: str,
        sink: Callable[[bytes], Awaitable[None]],
        *,
        max_bytes: int,
    ) -> None:
        """Hand the body at ``url`` to ``sink`` a chunk at a time.

        Each hop must be HTTPS on an allowed host and is pinned to a checked
        address; the bytes received past ``max_bytes`` are
        :class:`FileTooLargeError` before ``sink`` sees them.
        """

        logical_url = url
        pinned = await pin_download_url(logical_url, _ALLOWED_DOWNLOAD_HOSTS)
        try:
            async with (
                asyncio.timeout(_DOWNLOAD_DEADLINE_SECONDS),
                httpx2.AsyncClient(
                    timeout=_DOWNLOAD_TIMEOUT,
                    headers=self._headers(),
                    trust_env=False,
                ) as client,
            ):
                for _ in range(_MAX_REDIRECTS):
                    async with client.stream(
                        "GET",
                        pinned.url,
                        headers=pinned.headers,
                        extensions=pinned.extensions,
                        follow_redirects=False,
                    ) as response:
                        if response.is_redirect:
                            location = response.headers.get("location", "")
                            logical_url = next_logical_url(location, logical_url)
                            pinned = await pin_download_url(
                                logical_url,
                                _ALLOWED_DOWNLOAD_HOSTS,
                                redirect=True,
                            )
                            continue
                        response.raise_for_status()
                        total = 0
                        async for chunk in response.aiter_bytes():
                            total += len(chunk)
                            if total > max_bytes:
                                raise FileTooLargeError(
                                    f"download exceeds {max_bytes} bytes"
                                )
                            await sink(chunk)
                        return
                raise CatalogUpstreamFailedError("too many redirects")
        except (FileTooLargeError, CatalogUpstreamFailedError):
            raise
        except httpx2.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise CatalogProjectNotFoundError(url) from exc
            raise CatalogUpstreamFailedError(str(exc)) from exc
        except httpx2.TransportError as exc:
            raise CatalogUpstreamFailedError(str(exc)) from exc
        except TimeoutError as exc:
            raise CatalogUpstreamFailedError(
                f"download not finished within {_DOWNLOAD_DEADLINE_SECONDS:g} s"
            ) from exc

    async def _resolve_author(self, team_id: str | None) -> str | None:
        """Resolve a project's author to its team owner's username.

        A Modrinth project object carries only an opaque ``team`` ID, while
        search results expose the owner's username. Look it up via the team
        members endpoint and cache the result so repeated views do not incur
        an extra API call. Author is cosmetic metadata, so any lookup failure
        falls back to ``None`` rather than failing the whole request.
        """
        if not team_id:
            return None
        cached = _TEAM_OWNER_CACHE.get(team_id)
        if cached is not None:
            return cached
        try:
            members = await self._get_json(f"/team/{quote(team_id, safe='')}/members")
        except (CatalogProjectNotFoundError, CatalogUpstreamFailedError):
            return None
        owner = self._owner_username(members)
        if owner is not None:
            _TEAM_OWNER_CACHE[team_id] = owner
        return owner

    @staticmethod
    def _owner_username(members: Any) -> str | None:
        """Return the username of the member with the ``Owner`` role, if any."""
        if not isinstance(members, list):
            return None
        for member in members:
            if not isinstance(member, dict) or member.get("role") != "Owner":
                continue
            user = member.get("user")
            if isinstance(user, dict):
                username = user.get("username")
                if isinstance(username, str) and username:
                    return username
        return None

    async def _get_json(
        self, path: str, *, params: dict[str, str | int] | None = None
    ) -> Any:
        return await self._send("GET", path, params=params)

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str | int] | None = None,
        body: Any = None,
    ) -> Any:
        try:
            async with (
                asyncio.timeout(_METADATA_DEADLINE_SECONDS),
                httpx2.AsyncClient(
                    base_url=self._base_url,
                    timeout=_METADATA_TIMEOUT,
                    headers=self._headers(),
                    trust_env=False,
                ) as client,
            ):
                async with client.stream(
                    method, path, params=params, json=body
                ) as response:
                    if response.status_code == 404:
                        raise CatalogProjectNotFoundError(path)
                    response.raise_for_status()
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > _MAX_JSON_BYTES:
                            raise CatalogUpstreamFailedError(
                                f"response too large: {total} bytes"
                            )
                        chunks.append(chunk)
                    return upstream_json.loads(b"".join(chunks))
        except (CatalogProjectNotFoundError, CatalogUpstreamFailedError):
            raise
        except httpx2.HTTPStatusError as exc:
            raise CatalogUpstreamFailedError(str(exc)) from exc
        except (httpx2.TransportError, ValueError) as exc:
            raise CatalogUpstreamFailedError(str(exc)) from exc
        except TimeoutError as exc:
            raise CatalogUpstreamFailedError(
                f"request not finished within {_METADATA_DEADLINE_SECONDS:g} s"
            ) from exc

    @staticmethod
    def _parse_search(data: Any, *, limit: int, offset: int) -> CatalogSearchResponse:
        with wrap_shape_errors("modrinth"):
            hits = [
                CatalogSearchResult(
                    project_id=h["project_id"],
                    slug=h.get("slug", ""),
                    title=h.get("title", ""),
                    description=h.get("description", ""),
                    author=h.get("author", ""),
                    icon_url=h.get("icon_url"),
                    downloads=h.get("downloads", 0),
                    categories=h.get("categories", []),
                    latest_game_versions=h.get("versions", []),
                )
                for h in data.get("hits", [])
            ]
            return CatalogSearchResponse(
                hits=hits,
                total_hits=data.get("total_hits", 0),
                offset=data.get("offset", offset),
                limit=data.get("limit", limit),
            )

    @staticmethod
    def _parse_project(data: dict, *, author: str | None) -> CatalogProject:  # type: ignore[type-arg]
        return CatalogProject(
            project_id=data["id"],
            slug=data.get("slug", ""),
            title=data.get("title", ""),
            description=data.get("description", ""),
            body=data.get("body", ""),
            author=author,
            icon_url=data.get("icon_url"),
            downloads=data.get("downloads", 0),
            categories=data.get("categories", []),
            game_versions=data.get("game_versions", []),
            loaders=data.get("loaders", []),
            client_side=data.get("client_side", "unknown"),
            server_side=data.get("server_side", "unknown"),
        )

    @staticmethod
    def _parse_version(v: dict) -> CatalogVersion:  # type: ignore[type-arg]
        # A version file's url and filename are used as text: the url is fetched, the
        # filename matched. One of another type, or with a lone surrogate, is a
        # malformed answer, and so is a size that is not a non-negative integer.
        files = [
            CatalogFile(
                url=_file_text(f.get("url", "")),
                filename=_file_text(f.get("filename", "")),
                size=_file_size(f.get("size", 0)),
                sha512=f.get("hashes", {}).get("sha512", ""),
                primary=f.get("primary", False),
                sha1=f.get("hashes", {}).get("sha1", ""),
            )
            for f in v.get("files", [])
        ]
        # A dependency with no project, such as a modpack's external file named only by
        # ``file_name``, has nothing to install, check or show, so it is left out.
        dependencies = [
            CatalogDependency(
                version_id=d.get("version_id"),
                project_id=d["project_id"],
                dependency_type=d.get("dependency_type", "required"),
            )
            for d in v.get("dependencies", [])
            if d.get("project_id")
        ]
        return CatalogVersion(
            version_id=v["id"],
            version_number=v.get("version_number", ""),
            name=v.get("name", ""),
            game_versions=v.get("game_versions", []),
            loaders=v.get("loaders", []),
            files=files,
            date_published=v.get("date_published", ""),
            dependencies=dependencies,
        )


def _file_text(value: Any) -> str:
    """``value`` if it is a string that encodes as UTF-8, else a
    :class:`TypeError`, which :func:`wrap_shape_errors` reports as an upstream
    failure."""

    if not isinstance(value, str):
        raise TypeError(f"a version file field is {type(value).__name__}")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise TypeError("a version file field holds a lone surrogate") from exc
    return value


def _file_size(value: Any) -> int:
    """``value`` if it is a non-negative integer, else a :class:`TypeError`,
    which :func:`wrap_shape_errors` reports as an upstream failure. A
    ``bool`` is an ``int`` to Python, not to JSON, so it is refused too."""

    if type(value) is not int or value < 0:
        raise TypeError("a version file size is not a non-negative integer")
    return value
