"""Domain port and value objects for external plugin/mod catalog integration.

A :class:`CatalogProvider` abstracts any external catalog API (Modrinth, future
CurseForge, etc.) behind a stable domain seam. The value objects are frozen
dataclasses that carry catalog metadata without framework or transport types.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import BinaryIO

# The longest project id or slug a catalog request carries, the catalog and
# modpack routes' (issue #5089) and an import's (issue #5108). Modrinth's ids
# are 8 characters and its slugs at most 64.
MAX_PROJECT_ID_CHARS = 64


@dataclass(frozen=True)
class CatalogSearchResult:
    """One hit from a catalog search."""

    project_id: str
    slug: str
    title: str
    description: str
    author: str
    icon_url: str | None
    downloads: int
    categories: list[str]
    latest_game_versions: list[str]


@dataclass(frozen=True)
class CatalogProject:
    """Full project detail from the catalog.

    ``client_side`` / ``server_side`` are the catalog's per-environment support
    declarations (Modrinth: ``required`` / ``optional`` / ``unsupported`` /
    ``unknown``), the most accurate source for a content's side (issue #1308).
    They default to ``"unknown"`` for catalogs that do not declare them.
    """

    project_id: str
    slug: str
    title: str
    description: str
    body: str
    author: str | None
    icon_url: str | None
    downloads: int
    categories: list[str]
    game_versions: list[str]
    loaders: list[str]
    client_side: str = "unknown"
    server_side: str = "unknown"
    # Which catalog served this project (issue #1905). ``"modrinth"`` for the
    # default catalog, ``"geyser"`` for GeyserMC's download API; maps to the
    # persisted :class:`PluginSource` at install so provenance is not lost.
    source: str = "modrinth"


@dataclass(frozen=True)
class CatalogFile:
    """A downloadable file within a catalog version.

    ``sha512`` is the integrity hash Modrinth publishes; ``sha256`` is the hash
    GeyserMC's download API publishes per build (issue #1905). A catalog file
    carries whichever of the two its source serves -- exactly one is populated
    -- and the install path verifies the downloaded bytes against the one
    present. A Modrinth file also carries ``sha1``, which a ``.mrpack`` index
    lists beside the SHA-512 (issue #4990).
    """

    url: str
    filename: str
    size: int
    sha512: str
    primary: bool
    sha256: str = ""
    sha1: str = ""


@dataclass(frozen=True)
class CatalogDependency:
    """A dependency declaration within a catalog version."""

    version_id: str | None
    project_id: str
    dependency_type: str  # "required" | "optional" | "incompatible" | "embedded"


@dataclass(frozen=True)
class CatalogVersion:
    """One version (release) of a catalog project."""

    version_id: str
    version_number: str
    name: str
    game_versions: list[str]
    loaders: list[str]
    files: list[CatalogFile]
    date_published: str
    dependencies: list[CatalogDependency] = field(default_factory=list)


@dataclass(frozen=True)
class CatalogFileMatch:
    """A file the catalog knows by its hash, with its version and project.

    ``file`` is the version's file with that hash, which need not be the
    version's primary file.
    """

    project_id: str
    version: CatalogVersion
    file: CatalogFile


@dataclass(frozen=True)
class CatalogSearchResponse:
    """Paginated search results from the catalog."""

    hits: list[CatalogSearchResult]
    total_hits: int
    offset: int
    limit: int


class CatalogProvider(abc.ABC):
    """Port: search, browse, and download from an external mod/plugin catalog."""

    @abc.abstractmethod
    async def search(
        self,
        *,
        query: str,
        loader: str,
        game_versions: list[str],
        limit: int = 20,
        offset: int = 0,
    ) -> CatalogSearchResponse: ...

    @abc.abstractmethod
    async def search_modpacks(
        self,
        *,
        query: str,
        loaders: list[str],
        limit: int = 20,
        offset: int = 0,
    ) -> CatalogSearchResponse:
        """Modpack projects with a version for any of ``loaders``."""

    @abc.abstractmethod
    async def get_project(self, project_id_or_slug: str) -> CatalogProject: ...

    @abc.abstractmethod
    async def versions_by_sha512(
        self, sha512s: list[str]
    ) -> dict[str, CatalogFileMatch]:
        """The file with each SHA-512, keyed by that SHA-512. A hash the
        catalog does not know is left out."""

    @abc.abstractmethod
    async def get_projects(self, project_ids: list[str]) -> dict[str, CatalogProject]:
        """Each project, keyed by its id. An id the catalog does not know is
        left out. ``author`` is ``None``: resolving it costs a call a project."""

    @abc.abstractmethod
    async def list_versions(
        self,
        project_id_or_slug: str,
        *,
        loader: str | None = None,
        game_versions: list[str] | None = None,
    ) -> list[CatalogVersion]: ...

    @abc.abstractmethod
    async def latest_versions_by_sha512(
        self, sha512s: list[str], *, loader: str, game_versions: list[str]
    ) -> dict[str, CatalogVersion]:
        """The newest version for loader and game_versions of each file's project,
        keyed by the file's SHA-512. A file the catalog does not know, or whose
        project has no such version, is left out."""

    @abc.abstractmethod
    async def download_file(self, url: str) -> bytes: ...

    @abc.abstractmethod
    async def download_file_to(
        self, url: str, out: BinaryIO, *, max_bytes: int
    ) -> None:
        """Write the file at ``url`` to ``out``, with the checks
        :meth:`download_file` makes. A file of more than ``max_bytes`` is
        :class:`FileTooLargeError`, raised as the bytes received pass it."""
