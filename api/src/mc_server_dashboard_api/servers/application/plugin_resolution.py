"""Auto-resolve a server's missing required dependencies.

The set the deps are resolved against is the server's own installed plugin set:
a required dependency is either satisfied by an installed plugin, or it must be
imported from Modrinth.

The result is a **plan** -- a classification of every required dependency in the
transitive closure -- that the edge can either show
(``POST .../plugins/resolve``, read-only) or apply
(``POST .../plugins/resolve/apply``, which installs the ``needs_import`` picks
via :class:`InstallFromCatalog`).

Classification of each required dependency:

* ``already_satisfied`` -- the installed set already provides the id at a version
  in range, or at a version the jar did not record. A catalog dependency, keyed by
  project id, is satisfied by an installed plugin with that ``source_project_id``,
  or by one whose manifest id is the project's slug, as a jar uploaded by hand has.
* ``needs_enable`` -- an enabled plugin, or an import, requires the dep, and
  only disabled plugins provide it, or have a copy in the range. A disabled jar is
  ``<name>.jar.disabled``, which the loader does not load. The entry names those plugins
  (``disabled_providers``); the user enables one, or one for each place when they load
  in different ones, and apply never imports the dep.
  A disabled plugin's own requirements are judged against every plugin, enabled or
  not, as the validator judges them.
  A dep has to be met wherever its requirer loads, as in the validator: a ``client``
  plugin's jar is not on the server, and a ``server`` plugin's not on players'
  machines. A ``both`` requirer loads in both.
* ``needs_server_side`` -- a plugin on the server, or an import, requires the dep,
  and a ``client`` plugin is a copy of the mod to import, which apply would refuse
  beside it, or provides the dep when there is nothing to import. The entry names
  those plugins (``client_providers``); the user sets the side of one to ``both``.
* ``needs_client_side`` -- the same for a requirer that players load, and a ``server``
  plugin (``server_providers``).
* ``needs_other_version`` -- Modrinth has a version in range, but the mod is
  installed only at others, and apply would refuse the import beside them, or the
  loader would, beside a jar that holds the mod's id (``aliases``). The entry
  names the copies (``out_of_range_providers``); the user updates or replaces one.
* ``needs_import`` -- the id is missing from (or unsatisfiable by) the installed
  set, and Modrinth has a version compatible with the server's loader, MC
  version, and the required range (``will_import``), which apply installs.
* ``unresolvable`` -- the id is missing and Modrinth has nothing compatible, or the
  project it has is installed and its jar does not provide the id, or each range has
  a version, or a ``client`` plugin in it, but no one copy is in all of them
  (``exclusive_ranges``): a loader loads one copy of a mod. When nothing at all is in
  some of the ranges, they are an entry of their own, beside the one for the rest if
  the rest needs a fix.
* ``depth_exceeded`` -- the dep sits at :data:`MAX_RESOLUTION_DEPTH` in the
  transitive walk and nothing installed satisfies it. It is reported rather than walked.

Transitive closure (:func:`resolve_closure`):

* The walk is breadth-first from the installed set. A resolved ``needs_import``
  dep's own required deps -- the catalog dependency edges of the selected version
  -- are walked at the next depth.
* Each dep is classified at most once, so a cycle terminates. Each entry carries
  its ``depth`` and ``required_by`` so the transitive chain is visible.
* Conflict detection spans the whole closure: a resolved dep whose mod would
  break -- or be broken by -- a plugin present or being added is marked
  ``blocked``, and so is the subtree that exists *only* because a blocked mod
  required it. Apply never installs a blocked entry.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Callable, Generator, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cmp_to_key
from typing import Literal

from mc_server_dashboard_api.servers.application.catalog import (
    _CATALOG_CONCURRENCY,
    InstallFromCatalog,
    side_from_modrinth,
)
from mc_server_dashboard_api.servers.application.catalog_deps import (
    MAX_VERSION_CHARS,
    ProvidedSet,
    add_copy,
    bounded_ranges,
    catalog_dep_slugs,
    has_catalog_project,
    incompatible_catalog_deps,
    loaded_together,
    loads_for_players,
    loads_on_server,
    player_side,
    provided_set,
    provided_together,
    provides_dependency,
    required_catalog_deps,
    server_side,
)
from mc_server_dashboard_api.servers.application.plugin_java import (
    PluginJavaIncompatibleError,
)
from mc_server_dashboard_api.servers.application.plugin_validation import (
    PluginValidation,
    _loader_dialect,
    met_breaks,
    run_plugin_check,
    validate_plugin_set,
)
from mc_server_dashboard_api.servers.application.unfinished import (
    FinishOwedSteps,
    finish_first,
)
from mc_server_dashboard_api.servers.application.version_range import (
    compare_versions,
    version_satisfies,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogProject,
    CatalogProvider,
    CatalogVersion,
)
from mc_server_dashboard_api.servers.domain.errors import (
    CatalogChecksumMismatchError,
    CatalogProjectNotFoundError,
    CatalogUpstreamFailedError,
    FileTooLargeError,
    InvalidFilePathError,
    PluginAlreadyExistsError,
    PluginJarNameTakenError,
    ServerNotFoundError,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    PluginSide,
    ServerPlugin,
    modrinth_loader_for_server_type,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
    ServerType,
)

_LOGGER = logging.getLogger(__name__)

ResolutionStatus = Literal[
    "already_satisfied",
    "needs_enable",
    "needs_server_side",
    "needs_client_side",
    "needs_other_version",
    "needs_import",
    "unresolvable",
    "depth_exceeded",
]

#: Which namespace a dependency is in: a mod id a jar's manifest declares, or a
#: Modrinth project id a catalog dependency records (``docs/app/DATABASE.md``
#: Section 7).
DependencyKind = Literal["manifest", "catalog"]

#: How deep the transitive dependency walk goes before it stops expanding the
#: frontier. A dep at this depth that nothing installed satisfies is reported
#: ``depth_exceeded`` rather than looked up.
MAX_RESOLUTION_DEPTH = 10

# Modrinth's per-catalog-version dependency classifications: required (resolved)
# and incompatible (blocks resolution).
_REQUIRED_DEP_TYPE = "required"
_INCOMPATIBLE_DEP_TYPE = "incompatible"

# Catalog errors a per-dep Modrinth lookup may raise; swallowed for isolation so
# one bad dependency never aborts the whole plan.
_CATALOG_ERRORS = (CatalogUpstreamFailedError, CatalogProjectNotFoundError)


@dataclass(frozen=True)
class WillImport:
    """The concrete Modrinth project@version a ``needs_import`` dep resolves to.

    ``project_id`` / ``version_id`` drive the install on apply; ``slug`` /
    ``version_number`` are for the human-readable preview.
    """

    project_id: str
    version_id: str
    slug: str
    version_number: str
    side: PluginSide = "both"
    """The side that Modrinth gives the project."""
    on_server: bool = False
    """Whether a plugin on the server, or an import that goes there, requires it.
    Apply then installs it as ``both`` if ``side`` is ``client``."""
    on_player: bool = False
    """The same for players' machines, and a ``side`` of ``server``."""


@dataclass(frozen=True)
class ResolutionEntry:
    """One required dependency and how it can be resolved."""

    dep_identifier: str
    """The required dependency's target ``mod_identifier`` (or Modrinth id)."""
    required_range: str
    """The required ``version_range`` (empty == any).

    When the installed plugins leave several ranges unmet, all of them, joined with
    ``&``."""
    status: ResolutionStatus
    """How the dependency classifies against the installed set and Modrinth."""
    kind: DependencyKind
    """Whether ``dep_identifier`` is a manifest mod id or a catalog project id.

    A manifest and a catalog dependency with one id are two entries. So is one with
    a requirer's range that no version meets, reported ``unresolvable``, beside what
    the other requirers get."""
    will_import: WillImport | None = None
    """The Modrinth project@version a ``needs_import`` dep resolves to.

    Set for a ``needs_import`` entry when Modrinth has a compatible version;
    ``None`` otherwise. On apply this version is installed onto the server."""
    depth: int = 0
    """How far from the installed set this dep sits in the transitive walk.

    ``0`` is a direct required dep of an installed plugin; ``1`` is a dep of a
    plugin resolved at depth 0; and so on. The walk stops at
    :data:`MAX_RESOLUTION_DEPTH`."""
    required_by: str | None = None
    """The id whose resolution surfaced this dep, or ``None`` for a depth-0 dep."""
    requirers: frozenset[str | None] = frozenset({None})
    """The slugs of the planned imports that require this dep, with ``None`` when an
    installed plugin does. Apply installs it only once one of them is there."""
    blocked: bool = False
    """Whether apply skips this entry: it is ``conflicting``, or it is in the
    plan only because blocked imports require it. The user must resolve the
    conflict by hand."""
    conflicting: bool = False
    """Whether this entry is blocked by its own conflict.

    A ``needs_import`` entry conflicts when the mod it would add breaks -- or is
    broken by -- a plugin already present or being added elsewhere in the
    closure. One that names installed plugins to change does when each of them would
    leave a ``breaks`` met. An entry blocked only because blocked imports require it is
    not conflicting."""
    disabled_providers: tuple[str, ...] = ()
    """For a ``needs_enable`` dep, the display names of the disabled plugins that
    provide it: enabling one meets the dep, or one for each place that lacks it."""
    client_providers: tuple[str, ...] = ()
    """For a ``needs_server_side`` dep, the display names of the ``client`` plugins
    that hold it: a side of ``both`` puts the jar on the server."""
    server_providers: tuple[str, ...] = ()
    """For a ``needs_client_side`` dep, the display names of the ``server`` plugins
    that hold it: a side of ``both`` puts the jar in the client modpack."""
    out_of_range_providers: tuple[str, ...] = ()
    """For a ``needs_other_version`` dep, the display names of the installed copies
    whose version is not in ``required_range``."""
    exclusive_ranges: bool = False
    """Whether an ``unresolvable`` dep is one because no one copy, installed or on
    Modrinth, is in every range the requirers need."""


@dataclass(frozen=True)
class ResolutionPlan:
    """A server's dependency-resolution plan plus its validation findings."""

    entries: list[ResolutionEntry] = field(default_factory=list)
    validation: PluginValidation = field(default_factory=PluginValidation)


@dataclass(frozen=True)
class _RequiredDep:
    """A direct required dependency, keyed for dedup across the installed set."""

    identifier: str
    version_range: str
    project_id: str | None
    """A Modrinth project id captured on the dep edge, if any (direct lookup)."""


def _required_deps(plugins: list[ServerPlugin]) -> list[_RequiredDep]:
    """The distinct direct required deps of the installed set, in first-seen order.

    Two plugins declaring the same ``(id, range)`` collapse to one entry. A
    ``conflict`` edge is not a requirement and is skipped here (it is handled by
    conflict detection).
    """

    seen: set[tuple[str, str]] = set()
    deps: list[_RequiredDep] = []
    for plugin in plugins:
        if not plugin.mod_identifier:
            continue
        for dep in plugin.dependencies:
            if not dep.get("required") or dep.get("conflict"):
                continue
            target = dep.get("mod_identifier")
            if not isinstance(target, str):
                continue
            raw_range = dep.get("version_range")
            version_range = raw_range if isinstance(raw_range, str) else ""
            key = (target, version_range)
            if key in seen:
                continue
            seen.add(key)
            deps.append(_RequiredDep(target, version_range, _dep_project_id(dep)))
    return deps


def _dep_project_id(dep: dict[str, object]) -> str | None:
    """A Modrinth ``project_id`` captured on a manifest/catalog dep edge, if any."""

    project_id = dep.get("project_id")
    return project_id if isinstance(project_id, str) and project_id else None


def resolve_dependencies(
    *,
    server_type: str,
    mc_version: str,
    plugins: list[ServerPlugin],
) -> ResolutionPlan:
    """Classify each direct required dep of the installed set (pure, no I/O).

    A dep is either ``already_satisfied`` by the installed set or ``needs_import``
    (the catalog enrichment then resolves a concrete ``will_import`` or downgrades
    it to ``unresolvable``). The plan also carries the set's current
    :func:`validate_plugin_set` findings.
    """

    loader = _loader_dialect(server_type)
    provided = provided_set(plugins)
    entries: list[ResolutionEntry] = []
    for dep in _required_deps(plugins):
        if provided.satisfies(dep.identifier, [dep.version_range], loader):
            entries.append(
                ResolutionEntry(
                    dep.identifier,
                    dep.version_range,
                    "already_satisfied",
                    kind="manifest",
                )
            )
            continue
        entries.append(
            ResolutionEntry(
                dep.identifier, dep.version_range, "needs_import", kind="manifest"
            )
        )

    validation = validate_plugin_set(
        server_type=server_type, mc_version=mc_version, plugins=plugins
    )
    return ResolutionPlan(entries=entries, validation=validation)


#: The publish time of a catalog version whose ``date_published`` is not an ISO 8601
#: time with a UTC offset: earlier than that of any version that has one.
_UNDATED = datetime.min.replace(tzinfo=UTC)


def _published_at(version: CatalogVersion) -> datetime:
    """When the catalog published ``version``, or :data:`_UNDATED`."""

    try:
        published = datetime.fromisoformat(version.date_published)
    except ValueError:
        return _UNDATED
    return published if published.tzinfo is not None else _UNDATED


def _select_import_version(
    versions: list[CatalogVersion],
    *,
    ranges: Iterable[str],
    range_loader: str,
) -> CatalogVersion | None:
    """The catalog version with the highest label that meets every one of ``ranges``.

    ``versions`` are already filtered by the server's loader and MC version (the
    catalog ``list_versions`` facets), so only the required ranges are
    re-checked here, in the depending plugin's loader dialect. The highest
    ``version_number`` by :func:`compare_versions` wins. Among labels that compare
    equal, such as builds that differ only in ``+build`` metadata, the latest
    ``date_published`` wins, and a version without one ranks below every version
    with one. The ``version_id`` breaks a tie that remains, for determinism.
    ``None`` when no version qualifies.

    A range is checked against the catalog's ``version_number`` label, not the
    version the jar declares, which an installed plugin is compared by: a
    candidate's jar is not downloaded until it is installed. A label such as
    ``v5.4.113-fabric`` can therefore miss a range its jar meets.
    """

    candidates = [
        version
        for version in versions
        if version.files
        and all(
            version_satisfies(version.version_number, version_range, range_loader)
            for version_range in ranges
        )
    ]
    if not candidates:
        return None
    version_key = cmp_to_key(compare_versions)
    return max(
        candidates,
        key=lambda v: (version_key(v.version_number), _published_at(v), v.version_id),
    )


#: The Modrinth slug of a mod id that names another project than its own slug would.
_SLUG_OF_MOD_ID = {"fabric": "fabric-api"}


async def _locate_project(
    catalog: CatalogProvider,
    *,
    dep_identifier: str,
    project_id: str | None,
    loader: str,
    mc_version: str,
) -> CatalogProject | None:
    """Locate the Modrinth project for a dep, by captured id else by search.

    With a captured ``project_id`` the project is fetched directly. Otherwise a
    search by ``dep_identifier`` accepts only a hit whose ``slug`` equals the dep
    id, apart from case: a Bukkit plugin's name is often capitalised. A Modrinth
    slug frequently differs from a manifest id, so a loose top-hit fallback could
    import an unrelated project. An id in :data:`_SLUG_OF_MOD_ID` is searched by the
    slug given there. ``None`` when no hit's slug matches (the dep stays
    ``unresolvable``).
    """

    if project_id is not None:
        return await catalog.get_project(project_id)

    slug = _SLUG_OF_MOD_ID.get(dep_identifier, dep_identifier)
    result = await catalog.search(query=slug, loader=loader, game_versions=[mc_version])
    chosen = next(
        (hit for hit in result.hits if hit.slug.lower() == slug.lower()), None
    )
    if chosen is None:
        return None
    return await catalog.get_project(chosen.project_id)


@dataclass(frozen=True)
class _Found:
    """A Modrinth project and its versions for the server's loader and MC version."""

    project: CatalogProject
    versions: list[CatalogVersion]

    def pick(self, ranges: Iterable[str], range_loader: str) -> WillImport | None:
        """The version :func:`_select_import_version` picks for ``ranges``, if any."""

        version = _select_import_version(
            self.versions, ranges=ranges, range_loader=range_loader
        )
        if version is None:
            return None
        return WillImport(
            project_id=self.project.project_id,
            version_id=version.version_id,
            slug=self.project.slug,
            version_number=version.version_number,
            side="server"
            if range_loader == "paper"
            else side_from_modrinth(self.project.client_side, self.project.server_side),
        )


async def _find_project(
    catalog: CatalogProvider,
    *,
    dep_identifier: str,
    project_id: str | None,
    loader: str,
    mc_version: str,
) -> _Found | None:
    """The Modrinth project for a dep, ``None`` when it has no version for the server.

    Located by captured id else by slug. Isolates a per-dep Modrinth failure,
    also ``None``, so it never aborts the whole plan.
    """

    try:
        project = await _locate_project(
            catalog,
            dep_identifier=dep_identifier,
            project_id=project_id,
            loader=loader,
            mc_version=mc_version,
        )
        if project is None:
            return None
        versions = await catalog.list_versions(
            project.project_id, loader=loader, game_versions=[mc_version]
        )
    except _CATALOG_ERRORS:
        return None
    versions = [version for version in versions if version.files]
    return _Found(project, versions) if versions else None


async def _find_projects(
    deps: Iterable[_FrontierDep],
    versions: dict[str, list[CatalogVersion]],
    *,
    catalog: CatalogProvider,
    loader: str,
    mc_version: str,
) -> dict[tuple[DependencyKind, str], _Found]:
    """What :func:`_find_project` finds for each of ``deps``, by the dep's key.

    At most :data:`_CATALOG_CONCURRENCY` requests run at once. ``versions`` holds what
    this plan has fetched, by project, so that no project's are fetched again.
    """

    sem = asyncio.Semaphore(_CATALOG_CONCURRENCY)

    async def locate(dep: _FrontierDep) -> tuple[_FrontierDep, CatalogProject | None]:
        async with sem:
            try:
                project = await _locate_project(
                    catalog,
                    dep_identifier=dep.identifier,
                    project_id=dep.project_id,
                    loader=loader,
                    mc_version=mc_version,
                )
            except _CATALOG_ERRORS:
                project = None
        return dep, project

    async def fetch(project_id: str) -> None:
        async with sem:
            try:
                listed = await catalog.list_versions(
                    project_id, loader=loader, game_versions=[mc_version]
                )
            except _CATALOG_ERRORS:
                return
        versions[project_id] = [version for version in listed if version.files]

    located = await asyncio.gather(*(locate(dep) for dep in deps))
    project_ids = dict.fromkeys(p.project_id for _, p in located if p is not None)
    await asyncio.gather(*(fetch(pid) for pid in project_ids if pid not in versions))
    return {
        dep.key: _Found(project, versions[project.project_id])
        for dep, project in located
        if project is not None and versions.get(project.project_id)
    }


async def resolve_imports_from_catalog(
    plan: ResolutionPlan,
    *,
    catalog: CatalogProvider,
    server_type: str,
    mc_version: str,
    plugins: list[ServerPlugin],
) -> ResolutionPlan:
    """Enrich a plan's ``needs_import`` entries with a Modrinth ``will_import``.

    Read-only: for every ``needs_import`` or ``unresolvable`` entry it locates the
    Modrinth project and selects a compatible version. A resolved entry stays
    ``needs_import`` with ``will_import`` set; one Modrinth cannot satisfy becomes
    ``unresolvable``. Never imports -- that is :class:`ApplyPluginResolution`.
    """

    loader = modrinth_loader_for_server_type(ServerType(server_type))
    range_loader = _loader_dialect(server_type)
    dep_projects = _dep_project_ids(plugins)
    enriched: list[ResolutionEntry] = []
    for entry in plan.entries:
        if entry.status not in ("needs_import", "unresolvable"):
            enriched.append(entry)
            continue
        found = await _find_project(
            catalog,
            dep_identifier=entry.dep_identifier,
            project_id=dep_projects.get(entry.dep_identifier),
            loader=loader,
            mc_version=mc_version,
        )
        will_import = (
            found.pick([entry.required_range], range_loader) if found else None
        )
        status: ResolutionStatus = "needs_import" if will_import else "unresolvable"
        enriched.append(
            ResolutionEntry(
                entry.dep_identifier,
                entry.required_range,
                status,
                kind=entry.kind,
                will_import=will_import,
            )
        )
    return ResolutionPlan(entries=enriched, validation=plan.validation)


def _dep_project_ids(plugins: list[ServerPlugin]) -> dict[str, str]:
    """Map each required dep id to a captured Modrinth ``project_id``, if any."""

    projects: dict[str, str] = {}
    for plugin in plugins:
        for dep in plugin.dependencies:
            target = dep.get("mod_identifier")
            project_id = _dep_project_id(dep)
            if isinstance(target, str) and project_id and target not in projects:
                projects[target] = project_id
    return projects


@dataclass(frozen=True)
class _FrontierDep:
    """One dependency edge queued for resolution at a given depth."""

    identifier: str
    version_range: str
    project_id: str | None
    """A Modrinth project id captured on the edge, if any (direct lookup)."""
    depth: int
    required_by: str | None
    """The id whose resolution surfaced this edge (``None`` at depth 0)."""
    slugs: tuple[str, ...] = ()
    """Every slug the installed plugins' catalog deps store for the project."""
    on_player: bool = True
    """For an import's edge, whether that import goes to players' machines."""

    @property
    def is_catalog_edge(self) -> bool:
        """Whether the edge is a catalog dependency, keyed by its project id."""

        return self.identifier == self.project_id

    @property
    def kind(self) -> DependencyKind:
        """The namespace the edge's id is in."""

        return "catalog" if self.is_catalog_edge else "manifest"

    @property
    def key(self) -> tuple[DependencyKind, str]:
        """What the walk classifies the edge by: its kind and its id."""

        return (self.kind, self.identifier)

    def entry(
        self,
        status: ResolutionStatus,
        *,
        will_import: WillImport | None = None,
        disabled_providers: tuple[str, ...] = (),
        client_providers: tuple[str, ...] = (),
        server_providers: tuple[str, ...] = (),
        out_of_range_providers: tuple[str, ...] = (),
    ) -> ResolutionEntry:
        """The plan entry that classifies the edge as ``status``."""

        return ResolutionEntry(
            self.identifier,
            self.version_range,
            status,
            kind=self.kind,
            will_import=will_import,
            depth=self.depth,
            required_by=self.required_by,
            disabled_providers=disabled_providers,
            client_providers=client_providers,
            server_providers=server_providers,
            out_of_range_providers=out_of_range_providers,
        )


def _frontier_from_plugin(
    plugin: ServerPlugin, depth: int, required_by: str | None
) -> list[_FrontierDep]:
    """The required (non-conflict) dep edges of ``plugin`` as frontier entries."""

    if not plugin.mod_identifier:
        return []
    frontier: list[_FrontierDep] = []
    for dep in plugin.dependencies:
        if not dep.get("required") or dep.get("conflict"):
            continue
        target = dep.get("mod_identifier")
        if not isinstance(target, str):
            continue
        raw_range = dep.get("version_range")
        version_range = raw_range if isinstance(raw_range, str) else ""
        frontier.append(
            _FrontierDep(
                identifier=target,
                version_range=version_range,
                project_id=_dep_project_id(dep),
                depth=depth,
                required_by=required_by,
            )
        )
    return frontier


def _catalog_frontier(
    plugins: list[ServerPlugin],
    installed: _Installed,
    manifest_frontier: list[_FrontierDep],
) -> list[_FrontierDep]:
    """Depth-0 frontier entries for installed Modrinth plugins' catalog deps.

    Each required catalog dep is keyed by ``project_id``, the same key the
    transitive walk (:func:`_frontier_from_will_import`) uses, so it is resolved by
    a direct project lookup and deduped against a transitive dep on the same
    project.

    A dep whose project is already installed (by ``source_project_id``, or by a
    manifest id equal to its stored slug) or already queued by a manifest dep that
    captured the same ``project_id`` is skipped, so a project needed via both a
    manifest dep and a catalog dep is planned once. For an enabled plugin's dep,
    only an enabled plugin counts as installed: one only disabled plugins have is
    queued, and the walk classifies it ``needs_enable`` by the slugs it carries. It
    has to be installed wherever the dep's plugin loads. A project is matched by every
    slug any plugin stored for it, so which plugin comes first changes nothing.
    """

    slugs = catalog_dep_slugs(plugins)
    manifest_project_ids = {f.project_id for f in manifest_frontier if f.project_id}
    seen: set[str] = set()
    frontier: list[_FrontierDep] = []
    for plugin in plugins:
        for dep in required_catalog_deps(plugin):
            project_slugs = slugs.get(dep.project_id, ())
            if (
                all(
                    has_catalog_project(
                        provided, dep.project_id, project_slugs, enabled=plugin.enabled
                    )
                    for provided in installed.to(_need_of(plugin))
                )
                or dep.project_id in manifest_project_ids
                or dep.project_id in seen
            ):
                continue
            seen.add(dep.project_id)
            frontier.append(
                _FrontierDep(
                    identifier=dep.project_id,
                    version_range="",
                    project_id=dep.project_id,
                    depth=0,
                    required_by=None,
                    slugs=project_slugs,
                )
            )
    return frontier


@dataclass(frozen=True)
class _Installed:
    """What a set of plugins provides, in all and in each place."""

    everywhere: ProvidedSet
    on_server: ProvidedSet
    on_player: ProvidedSet

    @classmethod
    def of(cls, plugins: list[ServerPlugin]) -> _Installed:
        return cls(
            provided_set(plugins),
            provided_set(server_side(plugins)),
            provided_set(player_side(plugins)),
        )

    def to(self, need: _Need) -> list[ProvidedSet]:
        """What can meet ``need`` in each place that its requirer loads."""

        places = [self.on_server] if need.on_server else []
        return places + ([self.on_player] if need.on_player else [])


@dataclass(frozen=True)
class _Need:
    """What a requirer accepts as meeting a dep."""

    enabled: bool
    """Whether only an enabled provider counts: the requirer is enabled."""
    on_server: bool
    """Whether the requirer loads on the server (:func:`loads_on_server`)."""
    on_player: bool
    """Whether it loads on a player's machine (:func:`loads_for_players`)."""
    version_range: str = ""


def _need_of(plugin: ServerPlugin, version_range: str = "") -> _Need:
    """What ``plugin`` needs of a dep it requires in ``version_range``."""

    return _Need(
        plugin.enabled,
        on_server=loads_on_server(plugin),
        on_player=loads_for_players(plugin),
        version_range=version_range,
    )


def _needs(
    plugins: list[ServerPlugin],
) -> dict[tuple[DependencyKind, str], list[_Need]]:
    """The needs of the installed requirers of each dep, the enabled ones first.

    Manifest deps by mod id, catalog deps by project id, each with its kind:
    the keys the walk classifies them by.
    """

    needs: dict[tuple[DependencyKind, str], list[_Need]] = {}
    for plugin in sorted(plugins, key=lambda p: not p.enabled):
        for edge in _frontier_from_plugin(plugin, depth=0, required_by=None):
            needs.setdefault(edge.key, []).append(_need_of(plugin, edge.version_range))
        for dep in required_catalog_deps(plugin):
            needs.setdefault(("catalog", dep.project_id), []).append(_need_of(plugin))
    return needs


def _has_dep(
    provided: ProvidedSet,
    dep: _FrontierDep,
    project: CatalogProject | None,
    *,
    enabled: bool,
) -> bool:
    """Whether ``provided`` holds ``dep``, in any version.

    A catalog edge is found as :func:`provides_dependency` finds it, and by
    ``project`` once the catalog lookup has fetched it. A manifest
    edge is found among the manifest ids alone, as the checklist finds it: a
    plugin's catalog project id is not a mod id it provides.
    """

    if not dep.is_catalog_edge:
        return dep.identifier in (
            provided.enabled_versions if enabled else provided.versions
        )
    return provides_dependency(
        provided, dep.identifier, dep.slugs, enabled=enabled
    ) or (
        project is not None
        and provided.has_project(project.project_id, project.slug, enabled=enabled)
    )


def _unmet_needs(
    dep: _FrontierDep,
    needs: list[_Need],
    installed: _Installed,
    range_loader: str,
    project: CatalogProject | None = None,
) -> list[_Need]:
    """The ``needs`` to act on: those :func:`_not_provided`.

    None when there is a copy for each and an enabled requirer has only disabled
    ones: one of those is enabled first.
    """

    def has(need: _Need, *, enabled: bool) -> bool:
        return all(
            _has_dep(provided, dep, project, enabled=enabled)
            for provided in installed.to(need)
        )

    if all(has(need, enabled=False) for need in needs) and not all(
        has(need, enabled=True) for need in needs if need.enabled
    ):
        return []
    return _not_provided(dep, needs, installed, range_loader, project)


def _not_provided(
    dep: _FrontierDep,
    needs: list[_Need],
    installed: _Installed,
    range_loader: str,
    project: CatalogProject | None = None,
) -> list[_Need]:
    """The ``needs`` that no installed plugin meets, not even once it is enabled.

    A need no copy is there for is one. Where there is a copy, only the range of an
    enabled requirer is read, if there is one: a plugin that is not loaded does not
    decide the version of one that is.

    A loader loads one copy of an id. So where no one copy meets all the enabled
    requirers that load in one place, the server or a player's machine, all of those
    are unmet, and what is added has to meet them all.
    """

    any_enabled = any(need.enabled for need in needs)

    def is_met(need: _Need) -> bool:
        places = installed.to(need)
        if not all(_has_dep(place, dep, project, enabled=False) for place in places):
            return False
        if dep.is_catalog_edge or (any_enabled and not need.enabled):
            return True
        return all(
            place.satisfies(dep.identifier, [need.version_range], range_loader)
            for place in places
        )

    unmet = [need for need in needs if not is_met(need)]
    if not dep.is_catalog_edge:
        enabled = [need for need in needs if need.enabled]
        for provided, together in (
            (installed.on_server, [need for need in enabled if need.on_server]),
            (installed.on_player, [need for need in enabled if need.on_player]),
        ):
            ranges = [need.version_range for need in together]
            if together and not provided.satisfies(
                dep.identifier, ranges, range_loader
            ):
                unmet += together
    not_met = set(unmet)
    return [need for need in needs if need in not_met]


def _ranges(needs: list[_Need]) -> list[str]:
    """The distinct ranges of the enabled ``needs``, or of all when none is enabled."""

    deciding = [need for need in needs if need.enabled] or needs
    return sorted({need.version_range for need in deciding} - {"", "*"})


def _joined(ranges: list[str]) -> str:
    """``ranges`` as one text: a version must be in each.

    Joined with ``&``, since a comma means "or" between Forge ranges.
    """

    if len(ranges) == 1:
        return ranges[0]
    return " & ".join(f"({text})" if "||" in text else text for text in ranges)


def _installed_entry(
    dep: _FrontierDep,
    needs: list[_Need],
    installed: _Installed,
    plugins: list[ServerPlugin],
    range_loader: str,
    project: CatalogProject | None = None,
) -> ResolutionEntry:
    """The entry for a dep with no :func:`_unmet_needs`.

    ``needs_enable`` when the enabled requirers are not met by an enabled copy.
    """

    # For each place that no enabled copy meets, the plugins to enable.
    in_range: list[tuple[str, ...]] = []
    out_of_range: list[str] = []
    for provided, together in (
        (installed.on_server, [need for need in needs if need.on_server]),
        (installed.on_player, [need for need in needs if need.on_player]),
    ):
        ranges = [need.version_range for need in together if need.enabled]
        if not ranges:
            continue
        if dep.is_catalog_edge:
            if _has_dep(provided, dep, project, enabled=True):
                continue
            names = provided.disabled_providers(dep.identifier, dep.slugs)
            if project is not None:
                names += provided.disabled_providers(
                    project.project_id, (project.slug,)
                )
        else:
            if provided.satisfies(dep.identifier, ranges, range_loader, enabled=True):
                continue
            names = provided.disabled_in(dep.identifier, ranges, range_loader)
            out_of_range += provided.disabled_by_id.get(dep.identifier, ())
        if names:
            in_range.append(names)
    # One that would leave a breaks met is named only when there is no other.
    if in_range:
        candidates = [name for names in in_range for name in names]
        fitting = _fitting(candidates, dep.identifier, plugins, None, range_loader)
        fit = [tuple(name for name in names if name in fitting) for names in in_range]
        in_range = [names for names in fit if names] or in_range
    # One that is in range in each of those places does for all of them.
    everywhere = [
        name
        for name in dict.fromkeys(name for names in in_range for name in names)
        if all(name in names for names in in_range)
    ]
    disabled_providers = tuple(
        dict.fromkeys(
            everywhere or [name for names in in_range for name in names] or out_of_range
        )
    )
    return dep.entry(
        "needs_enable" if disabled_providers else "already_satisfied",
        disabled_providers=disabled_providers,
    )


def _copies_of_project(
    plugins: list[ServerPlugin], dep: _FrontierDep, project: CatalogProject
) -> list[ServerPlugin]:
    """The installed copies of ``project``, which apply would refuse an import beside.

    One has its project, or a mod id of its own that is the dep's or the project's
    slug. One that only nests the dep is not in the way.
    """

    ids = {dep.identifier, *dep.slugs, project.slug}
    project_ids = {dep.project_id, project.project_id} - {None}
    return [
        plugin
        for plugin in plugins
        if plugin.source_project_id in project_ids or plugin.mod_identifier in ids
    ]


def _holders(
    plugins: list[ServerPlugin],
    dep: _FrontierDep,
    unmet: list[_Need],
    installed: _Installed,
    range_loader: str,
) -> list[ServerPlugin]:
    """The plugins that hold a manifest dep at versions ``unmet`` cannot use.

    The loader loads no separate copy of the dep beside one (``ProvidedSet.held_by``).
    """

    if dep.is_catalog_edge:
        return []
    holders = {
        plugin_id
        for provided, needs in (
            (installed.on_server, [need for need in unmet if need.on_server]),
            (installed.on_player, [need for need in unmet if need.on_player]),
        )
        if needs
        and not provided.satisfies(dep.identifier, _ranges(needs), range_loader)
        for plugin_id in provided.held_by.get(dep.identifier, ())
    }
    return [plugin for plugin in plugins if plugin.id in holders]


@dataclass(frozen=True)
class _Missing:
    """A dep that the installed plugins do not meet, before its version is picked."""

    dep: _FrontierDep
    needs: list[_Need]
    unmet: list[_Need]
    found: _Found | None
    copies: list[ServerPlugin]
    """The installed copies of the project found."""
    holders: list[ServerPlugin]
    """The plugins that keep a separate copy of the dep out (:func:`_holders`)."""
    ranges: list[str]
    """What a version must be in to stand in for ``copies``: the ranges that no
    other installed plugin meets."""
    left_out: list[str]
    """The ranges that cannot be met, which ``needs`` lacks. One of them does not
    hold back what the other requirers need."""


def _to_move(
    missing: _Missing,
    candidates: list[ServerPlugin],
    plugins: list[ServerPlugin],
    range_loader: str,
) -> list[ServerPlugin]:
    """The ``client`` and ``server`` plugins among ``candidates`` that meet every need
    of the dep once their side is ``both``, each by itself."""

    dep = missing.dep
    project = missing.found.project if missing.found else None

    def meets_all(plugin: ServerPlugin) -> bool:
        if plugin.side == "both" or not _has_dep(
            provided_set([plugin]), dep, project, enabled=False
        ):
            return False
        moved = [
            replace(plugin, side="both", enabled=True) if other is plugin else other
            for other in plugins
        ]
        return not _unmet_needs(
            dep, missing.needs, _Installed.of(moved), range_loader, project
        )

    return [plugin for plugin in candidates if meets_all(plugin)]


def _move_entry(dep: _FrontierDep, to_move: list[ServerPlugin]) -> ResolutionEntry:
    """The entry for a dep that one of ``to_move`` meets once its side is ``both``.

    The ``client`` ones are named if there are any: the server comes first.
    """

    if names := _names([plugin for plugin in to_move if plugin.side == "client"]):
        return dep.entry("needs_server_side", client_providers=names)
    return dep.entry("needs_client_side", server_providers=_names(to_move))


def _missing_entry(
    missing: _Missing,
    will_import: WillImport | None,
    plugins: list[ServerPlugin],
    range_loader: str,
) -> ResolutionEntry:
    """The entry for a dep the installed plugins do not meet.

    ``will_import`` is the version picked for its project, in the ranges of every
    dep on that project.
    """

    dep, copies = missing.dep, missing.copies
    to_move = _to_move(
        missing, plugins if will_import is None else copies, plugins, range_loader
    )
    if (
        not to_move
        and will_import is not None
        and not (
            server_side(copies)
            if _unmet_on_server(missing, plugins, range_loader)
            else player_side(copies)
        )
    ):
        to_move = copies
    if to_move:
        return _move_entry(dep, to_move)
    if will_import is None:
        return dep.entry("unresolvable")
    in_the_way = [*copies, *(p for p in missing.holders if p not in copies)]
    if not in_the_way:
        return dep.entry("needs_import", will_import=will_import)
    # An import cannot stand beside a copy: the user puts it in the copy's place.
    # That helps only where the copy's jar provides the dep.
    outside = [
        plugin
        for plugin in in_the_way
        if dep.identifier in (plugin.mod_identifier, *plugin.provides)
        and not provided_set([plugin]).satisfies(
            dep.identifier, missing.ranges, range_loader
        )
    ]
    if not outside:
        # Nor can it replace one: what is left is to move another plugin.
        to_move = _to_move(missing, plugins, plugins, range_loader)
        if to_move:
            return _move_entry(dep, to_move)
        return dep.entry("unresolvable")
    entry = dep.entry("needs_other_version", out_of_range_providers=_names(outside))
    versions = [
        version.version_number
        for version in (missing.found.versions if missing.found else [])
        if _select_import_version(
            [version], ranges=missing.ranges, range_loader=range_loader
        )
    ]
    if all(
        _leaves_break(
            dep.identifier,
            plugins,
            copy,
            _at_version(copy, dep, version),
            range_loader,
        )
        for copy in outside
        for version in versions
    ):
        return replace(entry, blocked=True, conflicting=True)
    return entry


def _at_version(copy: ServerPlugin, dep: _FrontierDep, version: str) -> ServerPlugin:
    """``copy`` updated to ``version`` of its project, as far as the catalog tells."""

    return replace(
        copy,
        enabled=True,
        provides=[dep.identifier],
        provided_versions={
            mod_id: [version]
            for mod_id in (copy.mod_identifier, dep.identifier)
            if mod_id
        },
    )


def _leaves_break(
    dep_identifier: str,
    plugins: list[ServerPlugin],
    plugin: ServerPlugin,
    changed: ServerPlugin,
    range_loader: str,
) -> bool:
    """Whether a ``breaks`` on the dep conflicts once ``plugin`` is ``changed``, or
    one on another id that did not before."""

    def met(plugins: list[ServerPlugin]) -> set[tuple[int, tuple[str, str]]]:
        return {
            (place, edge)
            for place, (loaded, provided) in enumerate(
                zip(loaded_together(plugins), provided_together(plugins), strict=True)
            )
            for edge in met_breaks(loaded, provided, range_loader)
        }

    after = [changed if other is plugin else other for other in plugins]
    before = {
        (place, edge) for place, edge in met(plugins) if edge[0] != dep_identifier
    }
    return not met(after) <= before


def _fitting(
    names: Iterable[str],
    dep_identifier: str,
    plugins: list[ServerPlugin],
    side: PluginSide | None,
    range_loader: str,
) -> set[str]:
    """Those of ``names`` whose plugin leaves no ``breaks`` met once enabled, or, with
    ``side``, once moved from that side to ``both``.

    No other plugin is tried: each try reads the dependencies of the whole set.
    """

    wanted = set(names)
    return {
        plugin.display_name
        for plugin in plugins
        if plugin.display_name in wanted
        and (plugin.side == side if side else not plugin.enabled)
        and not _leaves_break(
            dep_identifier,
            plugins,
            plugin,
            replace(plugin, enabled=True, side="both" if side else plugin.side),
            range_loader,
        )
    }


def _without_breaking_fixes(
    entry: ResolutionEntry, plugins: list[ServerPlugin], range_loader: str
) -> ResolutionEntry:
    """``entry`` without the plugins that would conflict once enabled or moved.

    When each one would, they stay, and the entry is ``blocked`` as ``conflicting``.
    """

    side: PluginSide | None
    if entry.disabled_providers:
        names, side = entry.disabled_providers, None
    elif entry.client_providers:
        names, side = entry.client_providers, "client"
    else:
        names, side = entry.server_providers, "server"
    if not names:
        return entry
    fitting = _fitting(names, entry.dep_identifier, plugins, side, range_loader)
    left = tuple(name for name in names if name in fitting)
    if not left:
        return replace(entry, blocked=True, conflicting=True)
    return replace(
        entry,
        disabled_providers=left if side is None else (),
        client_providers=left if side == "client" else (),
        server_providers=left if side == "server" else (),
    )


def _unmet_on_server(
    missing: _Missing, plugins: list[ServerPlugin], range_loader: str
) -> bool:
    """Whether the dep is unmet on the server, and not only on players' machines."""

    needs = [replace(need, on_player=False) for need in missing.needs if need.on_server]
    project = missing.found.project if missing.found else None
    installed = _Installed.of(plugins)
    return bool(_not_provided(missing.dep, needs, installed, range_loader, project))


def _on_the_same_mod(
    item: _Missing, others: list[_Missing], plugins: list[ServerPlugin]
) -> _Missing | None:
    """The one of ``others`` that is on the mod of the catalog dep ``item``, if any.

    It is by its project, or by a mod id: a slug of the project, or the id of an
    installed copy of it.
    """

    project = item.found.project if item.found else None
    ids = {item.dep.identifier, *item.dep.slugs}
    if project is not None:
        ids.add(project.slug)
    ids |= {
        plugin.mod_identifier
        for plugin in plugins
        if plugin.source_project_id == item.dep.identifier and plugin.mod_identifier
    }
    for other in others:
        other_project = other.found.project if other.found else None
        if other.dep.identifier in ids or (
            project is not None
            and other_project is not None
            and project.project_id == other_project.project_id
        ):
            return other
    return None


def _names(plugins: list[ServerPlugin]) -> tuple[str, ...]:
    """The display names of ``plugins``, each once."""

    return tuple(dict.fromkeys(plugin.display_name for plugin in plugins))


def _conflict_edges(plugins: list[ServerPlugin]) -> list[tuple[str, str, str]]:
    """``(declaring_id, target_id, version_range)`` for every ``conflict`` dep edge."""

    edges: list[tuple[str, str, str]] = []
    for plugin in plugins:
        if not plugin.mod_identifier:
            continue
        for dep in plugin.dependencies:
            if not dep.get("conflict"):
                continue
            target = dep.get("mod_identifier")
            if isinstance(target, str):
                raw_range = dep.get("version_range")
                break_range = raw_range if isinstance(raw_range, str) else ""
                edges.append((plugin.mod_identifier, target, break_range))
    return edges


def _installed_incompatible_edges(
    plugins: list[ServerPlugin],
) -> list[tuple[str, str]]:
    """``(declaring_project_id, target_project_id)`` for installed incompatible edges.

    A Modrinth catalog ``incompatible`` edge is keyed by ``project_id``: the
    declaring plugin's own ``source_project_id`` is incompatible with the dep's.
    An import candidate's edges are collected during the closure walk.
    """

    edges: list[tuple[str, str]] = []
    for plugin in plugins:
        if plugin.source_project_id is None:
            continue
        for dep in incompatible_catalog_deps(plugin):
            edges.append((plugin.source_project_id, dep.project_id))
    return edges


async def resolve_closure(
    *,
    server_type: str,
    mc_version: str,
    plugins: list[ServerPlugin],
    catalog: CatalogProvider,
) -> ResolutionPlan:
    """Resolve the full transitive closure of a server's required deps.

    :func:`_walk_closure` plans it in a thread, so that a costly set does not hold the
    event loop. The catalog lookups it asks for run here.
    """

    versions: dict[str, list[CatalogVersion]] = {}
    walk = _walk_closure(
        server_type=server_type,
        mc_version=mc_version,
        plugins=plugins,
        versions=versions,
    )
    located: dict[tuple[DependencyKind, str], _Found] | None = None
    while True:
        step = await run_plugin_check(_next_step, walk, located)
        if isinstance(step, ResolutionPlan):
            return step
        located = await _find_projects(
            step,
            versions,
            catalog=catalog,
            loader=modrinth_loader_for_server_type(ServerType(server_type)),
            mc_version=mc_version,
        )


# Yields the deps to look up in the catalog, is sent what was found, returns the plan.
_ClosureWalk = Generator[
    list[_FrontierDep], dict[tuple[DependencyKind, str], _Found] | None, ResolutionPlan
]


def _next_step(
    walk: _ClosureWalk, located: dict[tuple[DependencyKind, str], _Found] | None
) -> list[_FrontierDep] | ResolutionPlan:
    """The next lookups that ``walk`` asks for, or its plan."""

    try:
        return walk.send(located)
    except StopIteration as done:
        plan: ResolutionPlan = done.value
        return plan


def _walk_closure(
    *,
    server_type: str,
    mc_version: str,
    plugins: list[ServerPlugin],
    versions: dict[str, list[CatalogVersion]],
) -> _ClosureWalk:
    """The steps of :func:`resolve_closure`.

    Walks deps-of-deps breadth-first from the installed set: at each level every
    unvisited required dep is classified, and a missing one is enriched with a
    Modrinth ``will_import``, whose own required deps are queued at the next depth.
    A project is imported at one version, in the ranges of all its requirers, unless
    the installed plugins meet all of those that load in one place. A range that no
    version is in is left out of that, and gets an ``unresolvable`` entry beside the
    dep's other one. A dep is classified at most once, and the walk stops expanding at
    :data:`MAX_RESOLUTION_DEPTH`. After the walk,
    :func:`_block_and_prune` runs conflict detection over the closure. ``versions`` has,
    per project, the versions that the catalog listed for this plan.
    """

    plugins = bounded_ranges(plugins)
    range_loader = _loader_dialect(server_type)

    entries: list[ResolutionEntry] = []
    # A dep is keyed by its kind and id, so a manifest dep and a catalog dep with
    # one id are classified apart. The installed set (its ids and project ids)
    # is the only already-satisfied source: an import resolved this
    # run is not re-required by a deeper dep without going through ``visited``.
    visited: set[tuple[DependencyKind, str]] = set()
    # Every requirer (by added-id, or ``None`` for an installed root) that pulled
    # in each dep; drives orphan-of-blocked pruning.
    requirers: dict[tuple[DependencyKind, str], set[str | None]] = {}
    # ``(import_project_id, target_project_id)`` incompatible edges declared by the
    # imports walked this run, threaded into conflict detection.
    import_incompatible_edges: list[tuple[str, str]] = []
    # A catalog dep is already satisfied when an installed ``source_project_id``
    # matches, or when the project's slug, known once the lookup below has fetched
    # the project, is a manifest id the set provides.
    installed = _Installed.of(plugins)
    # Collected per dep before the walk, since the walk classifies a dep once,
    # whichever requirer it meets first.
    needs = _needs(plugins)
    # Per project, the ranges its version must be in. Only manifest deps have one,
    # and those are all at depth 0, so a later level adds none.
    project_ranges: dict[str, set[str]] = {}

    # The manifest deps whose requirers no one copy meets.
    exclusive: list[_Missing] = []

    frontier: list[_FrontierDep] = []
    for plugin in plugins:
        frontier.extend(_frontier_from_plugin(plugin, depth=0, required_by=None))
    frontier.extend(_catalog_frontier(plugins, installed, frontier))

    while frontier:
        next_frontier: list[_FrontierDep] = []
        level: list[ResolutionEntry | _Missing] = []
        # An import is enabled once installed, and is planned for the server. Its deps
        # are catalog ones, which carry no range.
        import_needs = {
            (dep.key, _Need(True, on_server=True, on_player=dep.on_player))
            for dep in frontier
            if dep.depth > 0
        }
        new: list[tuple[_FrontierDep, list[_Need], list[_Need]]] = []
        for dep in frontier:
            requirers.setdefault(dep.key, set()).add(dep.required_by)
            if dep.key in visited:
                continue
            visited.add(dep.key)
            dep_needs = list(needs.get(dep.key, ()))
            dep_needs += [need for key, need in import_needs if key == dep.key]
            unmet = _unmet_needs(dep, dep_needs, installed, range_loader)
            new.append((dep, dep_needs, unmet))
        located = (
            yield [
                dep
                for dep, _, unmet in new
                if unmet and dep.depth < MAX_RESOLUTION_DEPTH
            ]
        ) or {}
        for dep, dep_needs, unmet in new:
            if not unmet:
                level.append(
                    _installed_entry(dep, dep_needs, installed, plugins, range_loader)
                )
                continue
            if dep.depth >= MAX_RESOLUTION_DEPTH:
                dep = replace(dep, version_range=_joined(_ranges(unmet)))
                level.append(dep.entry("depth_exceeded"))
                continue

            found = located.get(dep.key)
            copies: list[ServerPlugin] = []
            if found is not None:
                unmet = _unmet_needs(
                    dep, dep_needs, installed, range_loader, found.project
                )
                if not unmet:
                    level.append(
                        _installed_entry(
                            dep,
                            dep_needs,
                            installed,
                            plugins,
                            range_loader,
                            found.project,
                        )
                    )
                    continue
                copies = _copies_of_project(plugins, dep, found.project)
            # A range that nothing can meet does not hold back what the rest needs.
            left_out: list[str] = []
            to_move: list[ServerPlugin] = []
            while not_offered := [
                text
                for text in _ranges(unmet)
                if found is None or found.pick([text], range_loader) is None
            ]:
                impossible = [
                    text
                    for text in not_offered
                    if not installed.everywhere.satisfies(
                        dep.identifier, [text], range_loader
                    )
                ]
                if not impossible:
                    # A plugin of one side is in each: does moving one meet the rest?
                    rest = _Missing(dep, dep_needs, unmet, found, copies, [], [], [])
                    to_move = _to_move(rest, plugins, plugins, range_loader)
                    break
                left_out = sorted({*left_out, *impossible})
                none_meets = set(impossible)
                dropped = {need for need in unmet if need.version_range in none_meets}
                dep_needs = [need for need in dep_needs if need not in dropped]
                unmet = _unmet_needs(dep, dep_needs, installed, range_loader)
            if to_move or not unmet:
                if to_move:
                    moved = replace(dep, version_range=_joined(_ranges(unmet)))
                    level.append(_move_entry(moved, to_move))
                else:
                    entry = _installed_entry(
                        dep, dep_needs, installed, plugins, range_loader
                    )
                    if entry.status == "needs_enable":
                        level.append(entry)
                if left_out:
                    dep = replace(dep, version_range=_joined(left_out))
                    level.append(dep.entry("unresolvable"))
                continue
            others = [plugin for plugin in plugins if plugin not in copies]
            ranges = _ranges(
                _not_provided(dep, dep_needs, _Installed.of(others), range_loader)
                if copies
                else unmet
            )
            holders = _holders(plugins, dep, unmet, installed, range_loader)
            if found is not None and holders:
                # A new version of a holder meets every requirer that loads beside it.
                held_on_server, held_on_player = loaded_together(holders)
                beside = [
                    need
                    for need in dep_needs
                    if (need.on_server and held_on_server)
                    or (need.on_player and held_on_player)
                ]
                ranges = sorted({*ranges, *_ranges(beside)})
            if found is not None:
                project_ranges.setdefault(found.project.project_id, set()).update(
                    ranges
                )
            dep = replace(dep, version_range=_joined(ranges))
            level.append(
                _Missing(
                    dep,
                    dep_needs,
                    unmet,
                    found,
                    copies,
                    holders,
                    ranges,
                    left_out,
                )
            )

        for item in level:
            if isinstance(item, ResolutionEntry):
                entries.append(item)
                continue
            found = item.found
            will_import = (
                found.pick(project_ranges[found.project.project_id], range_loader)
                if found
                else None
            )
            entry = _missing_entry(item, will_import, plugins, range_loader)
            if entry.status == "unresolvable" and len(item.ranges) > 1:
                entry = replace(
                    entry,
                    exclusive_ranges=found is None
                    or found.pick(item.ranges, range_loader) is None,
                )
                if entry.exclusive_ranges:
                    exclusive.append(item)
            if item.dep.is_catalog_edge and (
                same_mod := _on_the_same_mod(item, exclusive, plugins)
            ):
                # No copy of the mod lets the server start, so none is offered.
                dep = replace(item.dep, version_range=_joined(same_mod.ranges))
                entry = replace(dep.entry("unresolvable"), exclusive_ranges=True)
            if item.left_out and entry.status == "unresolvable":
                text = _joined(sorted({*item.ranges, *item.left_out}))
                entries.append(replace(entry, required_range=text))
            else:
                entries.append(entry)
                if item.left_out:
                    dep = replace(item.dep, version_range=_joined(item.left_out))
                    entries.append(dep.entry("unresolvable"))
            if entry.will_import is not None:
                child_frontier, child_incompatible = _frontier_from_will_import(
                    entry.will_import,
                    versions[entry.will_import.project_id],
                    depth=entry.depth + 1,
                    on_player=entry.will_import.side != "server"
                    or any(need.on_player for need in item.needs),
                )
                next_frontier.extend(child_frontier)
                import_incompatible_edges.extend(child_incompatible)
        frontier = next_frontier

    entries = _block_and_prune(
        [_without_breaking_fixes(entry, plugins, range_loader) for entry in entries],
        plugins=plugins,
        range_loader=range_loader,
        mc_version=mc_version,
        needs=needs,
        requirers=requirers,
        import_incompatible_edges=import_incompatible_edges,
    )
    entries = [
        replace(
            entry,
            requirers=frozenset(requirers[(entry.kind, entry.dep_identifier)]),
        )
        for entry in entries
    ]
    validation = validate_plugin_set(
        server_type=server_type, mc_version=mc_version, plugins=plugins
    )
    return ResolutionPlan(entries=entries, validation=validation)


def _frontier_from_will_import(
    will: WillImport,
    versions: list[CatalogVersion],
    *,
    depth: int,
    on_player: bool,
) -> tuple[list[_FrontierDep], list[tuple[str, str]]]:
    """A ``will_import`` version's required deps (as frontier) and incompatible edges.

    ``versions`` are the project's, the selected one among them. Each required edge
    carries the depended-on ``project_id``, which the next level resolves by a direct
    lookup. Each ``incompatible`` edge is
    returned as an ``(import_project_id, target_project_id)`` pair for conflict
    detection.
    """

    version = next(v for v in versions if v.version_id == will.version_id)
    frontier: list[_FrontierDep] = []
    incompatible: list[tuple[str, str]] = []
    for cdep in version.dependencies:
        if cdep.dependency_type == _REQUIRED_DEP_TYPE:
            frontier.append(
                _FrontierDep(
                    identifier=cdep.project_id,
                    version_range="",
                    project_id=cdep.project_id,
                    depth=depth,
                    required_by=will.slug,
                    on_player=on_player,
                )
            )
        elif cdep.dependency_type == _INCOMPATIBLE_DEP_TYPE and cdep.project_id:
            incompatible.append((will.project_id, cdep.project_id))
    return frontier, incompatible


@dataclass(frozen=True)
class _Needed:
    """The slugs of the imports that are needed in each place."""

    on_server: set[str]
    on_player: set[str]


def _needed(
    entries: list[ResolutionEntry],
    needs: dict[tuple[DependencyKind, str], list[_Need]],
    requirers: dict[tuple[DependencyKind, str], set[str | None]],
    blocked: set[int],
) -> _Needed:
    """Where each import is needed.

    An import goes where Modrinth says, and where it is needed besides, and so decides
    where the imports it requires are needed. A ``blocked`` one goes nowhere.
    """

    imports = [
        (idx, will, (entry.kind, entry.dep_identifier))
        for idx, entry in enumerate(entries)
        if (will := entry.will_import) is not None
    ]

    def in_place(needed: set[str], other_side: PluginSide) -> set[str]:
        placed: set[str] = set()
        while (
            there := {
                will.slug
                for idx, will, _ in imports
                if idx not in blocked
                and (will.side != other_side or will.slug in needed)
            }
            - placed
        ):
            placed |= there
            needed |= {will.slug for _, will, key in imports if requirers[key] & there}
        return needed

    direct = [
        (will.slug, need) for _, will, key in imports for need in needs.get(key, ())
    ]
    return _Needed(
        in_place({slug for slug, need in direct if need.on_server}, "client"),
        in_place({slug for slug, need in direct if need.on_player}, "server"),
    )


def _block_and_prune(
    entries: list[ResolutionEntry],
    *,
    plugins: list[ServerPlugin],
    range_loader: str,
    mc_version: str,
    needs: dict[tuple[DependencyKind, str], list[_Need]],
    requirers: dict[tuple[DependencyKind, str], set[str | None]],
    import_incompatible_edges: list[tuple[str, str]],
) -> list[ResolutionEntry]:
    """Block conflicting imports and prune the orphans they leave behind.

    Two reasons an import entry must not be auto-added:

    * **Conflict** -- the mod it would add either declares a manifest ``conflict``
      edge against an id present/added, or is itself the target of such an edge
      from another present/added plugin, judged by the edge's version range as the
      validator judges it (:func:`met_breaks`), or whatever the range when
      an import's version cannot be read from its catalog label
      (:func:`_label_version`); or it sits on a Modrinth catalog
      ``incompatible`` edge (keyed by ``project_id``) whose other endpoint is
      present/being-imported. Both ends must load in one place, the server or a
      player's machine, as for the validator (:func:`loaded_together`).
    * **Orphan-of-blocked** -- it exists in the closure *only* because a blocked
      mod required it: none of its requirers is an installed root or a surviving
      (non-blocked) import. This applies to every entry, one that imports nothing
      included.

    Blocking one mod and pruning its subtree changes which ids are present, and where
    the other imports go, which can change conflict detection for other mods, so this
    iterates to a fixpoint. Returns the entries with ``blocked`` set on every
    conflicting/orphaned one, ``conflicting`` on every conflicting one, and
    ``on_server`` and ``on_player`` on each import that is needed there.
    """

    on_server, on_player = loaded_together(plugins)
    installed_projects = provided_set(on_server + on_player).project_ids
    from_server, from_player = provided_together(plugins)
    with_installed = [
        edge
        for edge in import_incompatible_edges
        if not installed_projects.isdisjoint(edge)
    ]

    def clashing(
        blocked: set[int], needed: _Needed, import_edges: list[tuple[str, str]]
    ) -> set[int]:
        """The imports that conflict where they go."""

        off_server, off_player = set(blocked), set(blocked)
        for idx, entry in enumerate(entries):
            if (will := entry.will_import) is None:
                continue
            if will.side == "client" and will.slug not in needed.on_server:
                off_server.add(idx)
            if will.side == "server" and will.slug not in needed.on_player:
                off_player.add(idx)
        return {
            idx
            for loaded, provided, absent in (
                (on_server, from_server, off_server),
                (on_player, from_player, off_player),
            )
            for idx in _clashing_imports(
                entries,
                loaded=loaded,
                provided=provided,
                absent=absent,
                range_loader=range_loader,
                mc_version=mc_version,
                import_incompatible_edges=import_edges,
            )
        }

    def only_for_others(idx: int, blocked: set[int], clashes: set[int]) -> bool:
        """Whether the import is not in the plan once the other ``clashes`` are gone."""

        added_id = _entry_added_id(entries[idx])
        same = {i for i, e in enumerate(entries) if _entry_added_id(e) == added_id}
        return same <= _with_orphans(entries, blocked | (clashes - same), requirers)

    blocked = _with_orphans(entries, set(), requirers)
    conflicting: set[int] = set()
    while True:
        needed = _needed(entries, needs, requirers, blocked)
        clashes = clashing(blocked, needed, import_incompatible_edges)
        if not clashes:
            break
        # One may be in a place only for others that are blocked with it. It is judged
        # again without them.
        gone = _with_orphans(entries, blocked | clashes, requirers)
        without = _needed(entries, needs, requirers, gone)
        # What an installed plugin rules out goes first: it is blocked whatever else
        # is, so it blocks no other import.
        found = (
            clashing(blocked, without, with_installed)
            or {
                idx
                for idx in clashing(blocked, needed, with_installed)
                if only_for_others(idx, blocked, clashes)
            }
            or clashes & clashing(blocked, without, import_incompatible_edges)
            or clashes
        )
        conflicting |= found
        blocked = _with_orphans(entries, blocked | found, requirers)

    entries = [
        replace(
            entry,
            will_import=replace(
                will,
                on_server=will.slug in needed.on_server,
                on_player=will.slug in needed.on_player,
            ),
        )
        if (will := entry.will_import) is not None
        else entry
        for entry in entries
    ]
    return _mark_blocked(entries, blocked, conflicting)


def _with_orphans(
    entries: list[ResolutionEntry],
    blocked: set[int],
    requirers: dict[tuple[DependencyKind, str], set[str | None]],
) -> set[int]:
    """``blocked`` with every entry that only blocked imports require.

    What is left is reached from an installed plugin through imports that are left: two
    imports that need each other do not keep each other in the plan.
    """

    left: set[int] = set()
    present: set[str | None] = {None}
    while more := {
        idx
        for idx, entry in enumerate(entries)
        if idx not in blocked | left
        and requirers[(entry.kind, entry.dep_identifier)] & present
    }:
        left |= more
        present |= {_entry_added_id(entries[idx]) for idx in more}
    return set(range(len(entries))) - left


def _clashing_imports(
    entries: list[ResolutionEntry],
    *,
    loaded: list[ServerPlugin],
    provided: ProvidedSet,
    absent: set[int],
    range_loader: str,
    mc_version: str,
    import_incompatible_edges: list[tuple[str, str]],
) -> set[int]:
    """The imports that conflict in a place that has the installed plugins ``loaded``.

    ``provided`` is what they provide there (:func:`provided_together`).
    ``absent`` are the entries whose import is blocked or does not go there.
    """

    present, unread_ids = _present_set(entries, provided, absent, mc_version)
    imported = frozenset(
        mod_id
        for idx, entry in enumerate(entries)
        if idx not in absent and (added_id := _entry_added_id(entry)) is not None
        for mod_id in (added_id, entry.dep_identifier)
    )
    met = met_breaks(loaded, present, range_loader, imported)
    conflict_ids = {
        mod_id
        for decl, target, break_range in _conflict_edges(loaded)
        if target in unread_ids or (target, break_range) in met
        for mod_id in (decl, target)
    }
    conflict_project_ids = _incompatible_project_ids(
        _installed_incompatible_edges(loaded) + import_incompatible_edges,
        _present_project_ids(entries, set(provided.project_ids), absent),
    )
    return {
        idx
        for idx, entry in enumerate(entries)
        if idx not in absent
        and (
            _entry_added_id(entry) in conflict_ids
            or _entry_added_project_id(entry) in conflict_project_ids
        )
    }


def _present_project_ids(
    entries: list[ResolutionEntry],
    installed_project_ids_present: set[str],
    absent: set[int],
) -> set[str]:
    """Every Modrinth ``project_id`` present if the plan applies, minus ``absent``."""

    present: set[str] = set(installed_project_ids_present)
    for idx, entry in enumerate(entries):
        if idx in absent:
            continue
        project_id = _entry_added_project_id(entry)
        if project_id is not None:
            present.add(project_id)
    return present


def _incompatible_project_ids(
    edges: list[tuple[str, str]], present_project_ids: set[str]
) -> set[str]:
    """Project ids on an incompatible edge whose other endpoint is also present.

    A catalog ``incompatible`` edge ``(a, b)`` is a live conflict only when both
    ``a`` and ``b`` are present (installed or being imported); then both endpoints
    are flagged so a present import on either side is blocked.
    """

    conflicting: set[str] = set()
    for decl, target in edges:
        if decl in present_project_ids and target in present_project_ids:
            conflicting.add(decl)
            conflicting.add(target)
    return conflicting


#: A catalog label that is a version: a dotted number, with or without ``+build``.
_VERSION_LABEL = re.compile(r"([0-9]+(?:\.[0-9]+)+)(?:\+.*)?")


def _label_version(label: str, mc_version: str) -> str | None:
    """The version a catalog ``version_number`` states, or ``None`` if unsure.

    The jar's own version is not known before apply downloads it. A label may put a
    Minecraft version or a loader name around it (``1.20.4-0.5.0``,
    ``3.0.0-fabric``), and a pre-release is written as such a suffix is, so only a
    plain number is read, and not one of the server's own Minecraft minor.
    """

    match = _VERSION_LABEL.fullmatch(label)
    if match is None or len(label) > MAX_VERSION_CHARS:
        return None
    version = match[1]
    if version.split(".")[:2] == mc_version.split(".")[:2]:
        return None
    return version


def _present_set(
    entries: list[ResolutionEntry],
    provided: ProvidedSet,
    absent: set[int],
    mc_version: str,
) -> tuple[ProvidedSet, set[str]]:
    """``provided`` with a copy of each import that is not ``absent``.

    Also returns the ids of the imports whose version is not known
    (:func:`_label_version`).
    """

    versions = {
        mod_id: None if known is None else dict.fromkeys(known)
        for mod_id, known in provided.versions.items()
    }
    unread_ids: set[str] = set()
    for idx, entry in enumerate(entries):
        if idx in absent:
            continue
        if entry.status == "needs_import" and entry.will_import is not None:
            version = _label_version(entry.will_import.version_number, mc_version)
            for mod_id in {entry.will_import.slug, entry.dep_identifier}:
                if version is None:
                    unread_ids.add(mod_id)
                else:
                    add_copy(versions, mod_id, [version])
    present = replace(
        provided,
        versions={
            mod_id: None if known is None else tuple(known)
            for mod_id, known in versions.items()
        },
    )
    return present, unread_ids


def _entry_added_id(entry: ResolutionEntry) -> str | None:
    """The id a resolved entry would add, or ``None`` if it adds nothing."""

    if entry.status == "needs_import" and entry.will_import is not None:
        return entry.will_import.slug
    return None


def _entry_added_project_id(entry: ResolutionEntry) -> str | None:
    """The Modrinth ``project_id`` a resolved import would add, else ``None``."""

    if entry.status == "needs_import" and entry.will_import is not None:
        return entry.will_import.project_id
    return None


def _mark_blocked(
    entries: list[ResolutionEntry], blocked: set[int], conflicting: set[int]
) -> list[ResolutionEntry]:
    """A copy of ``entries`` with ``blocked`` set on every index in ``blocked``,
    and ``conflicting`` on every index in ``conflicting``."""

    return [
        _replace_entry_blocked(entry, conflicting=idx in conflicting)
        if idx in blocked
        else entry
        for idx, entry in enumerate(entries)
    ]


def _replace_entry_blocked(
    entry: ResolutionEntry, *, conflicting: bool
) -> ResolutionEntry:
    """A copy of ``entry`` with ``blocked`` set (frozen dataclasses are immutable)."""

    return ResolutionEntry(
        entry.dep_identifier,
        entry.required_range,
        entry.status,
        kind=entry.kind,
        will_import=entry.will_import,
        depth=entry.depth,
        required_by=entry.required_by,
        blocked=True,
        conflicting=conflicting,
        disabled_providers=entry.disabled_providers,
        client_providers=entry.client_providers,
        server_providers=entry.server_providers,
        out_of_range_providers=entry.out_of_range_providers,
        exclusive_ranges=entry.exclusive_ranges,
    )


async def _load_resolution_inputs(
    uow: UnitOfWork, community_id: CommunityId, server_id: ServerId
) -> tuple[str, str, list[ServerPlugin]]:
    """Load (server_type, mc_version, installed plugins) for resolution."""

    async with uow:
        server = await uow.servers.get_by_id(server_id)
        if server is None or server.community_id != community_id:
            raise ServerNotFoundError(str(server_id.value))
        plugins = await uow.plugins.list_for_server(server_id)
    return server.server_type.value, server.mc_version, plugins


@dataclass(frozen=True)
class ResolvePluginDependencies:
    """Plan a server's dependency resolution against its set + Modrinth.

    Plans the full transitive closure (:func:`resolve_closure`). Read-only: it only
    queries the catalog and installs nothing.
    """

    uow: UnitOfWork
    catalog: CatalogProvider

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> ResolutionPlan:
        server_type, mc_version, plugins = await _load_resolution_inputs(
            self.uow, community_id, server_id
        )
        return await resolve_closure(
            server_type=server_type,
            mc_version=mc_version,
            plugins=plugins,
            catalog=self.catalog,
        )


@dataclass(frozen=True)
class ApplyPluginResolution:
    """Install a server's resolvable deps from Modrinth, then re-plan.

    Plans against the current set and Modrinth, then installs each non-blocked
    ``needs_import`` ``will_import`` version onto the server via
    :class:`InstallFromCatalog`. Idempotent: with nothing newly resolvable the
    picks come back ``already_satisfied`` and nothing is installed.

    A dep whose jar declares, as its own id, a mod id an installed plugin
    already has is not installed beside it: the install is refused and the dep
    listed in ``failed``. The plan matches a jar uploaded by hand only by its
    project's slug, so where the slug differs from the mod id the plan still says
    ``needs_import`` and this refusal is what keeps one copy.

    A dep of a plugin on the server is installed there even if Modrinth marks its
    project as unsupported on servers, and even if the jar itself says that it is
    for clients only.

    A per-dep Modrinth lookup/install failure is isolated: that dep's id is added
    to the returned ``failed`` list and the remaining deps still apply. The
    lifecycle/at-rest gate is not swallowed: a server that is not at rest aborts
    the whole apply. A ``blocked`` entry is reported but never installed. Nor is a
    dep that only a failed import requires, and it is not listed in ``failed``.

    Each install commits on its own, and ``on_installed`` is called after it, so a
    caller whose apply stops part-way knows that something was installed.
    """

    uow: UnitOfWork
    catalog: CatalogProvider
    install_from_catalog: InstallFromCatalog
    finish: FinishOwedSteps | None = None

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        applied_by: uuid.UUID,
        on_installed: Callable[[ServerPlugin], None] = lambda _plugin: None,
    ) -> tuple[ResolutionPlan, list[ServerPlugin], list[str]]:
        # Before the plan: the steps a restore left can change the rows it reads.
        await finish_first(
            self.uow,
            self.finish,
            community_id=community_id,
            server_id=server_id,
        )
        server_type, mc_version, plugins = await _load_resolution_inputs(
            self.uow, community_id, server_id
        )
        plan = await resolve_closure(
            server_type=server_type,
            mc_version=mc_version,
            plugins=plugins,
            catalog=self.catalog,
        )

        installed: list[ServerPlugin] = []
        failed: list[str] = []
        seen_versions: set[str] = set()
        present: set[str | None] = {None}
        waiting = [e for e in plan.entries if e.will_import and not e.blocked]
        while entry := next((e for e in waiting if e.requirers & present), None):
            waiting.remove(entry)
            wi = entry.will_import
            if wi is None or wi.version_id in seen_versions:
                continue
            seen_versions.add(wi.version_id)
            # Per-dep isolation covers install failures (catalog unreachable,
            # bad/oversized/tampered jar, an id already installed at this path,
            # a jar whose mod id an installed plugin has, something that is not
            # the dep's jar at its name, a jar that needs a newer Java than the
            # server runs).
            # The lifecycle gate errors (``ServerFilesUnsettledError`` /
            # ``ServerAssignedError`` / ``ServerBusyError``) from the install are
            # NOT swallowed -- they must abort the whole apply with a 409.
            # Nor is any other ``FileAlreadyExistsError``: the content directory
            # is a regular file, in the way of every jar written there. Nor is a
            # store outage, which every dep would meet too: each dep before it is
            # installed whole or taken back, so a repeat re-plans.
            try:
                plugin = await self.install_from_catalog(
                    community_id=community_id,
                    server_id=server_id,
                    project_id=wi.project_id,
                    version_id=wi.version_id,
                    installed_by=applied_by,
                    refuse_installed_mod_id=True,
                    on_server=wi.on_server,
                    on_player=wi.on_player,
                )
            except (
                CatalogUpstreamFailedError,
                CatalogProjectNotFoundError,
                CatalogChecksumMismatchError,
                InvalidFilePathError,
                FileTooLargeError,
                PluginAlreadyExistsError,
                PluginJarNameTakenError,
                PluginJavaIncompatibleError,
            ) as exc:
                failed.append(entry.dep_identifier)
                _LOGGER.warning(
                    "modrinth install failed for dep %s (%s@%s): %s",
                    entry.dep_identifier,
                    wi.project_id,
                    wi.version_id,
                    exc,
                )
                continue
            installed.append(plugin)
            on_installed(plugin)
            present.add(wi.slug)

        new_plan = await ResolvePluginDependencies(self.uow, self.catalog)(
            community_id=community_id, server_id=server_id
        )
        return new_plan, installed, failed
