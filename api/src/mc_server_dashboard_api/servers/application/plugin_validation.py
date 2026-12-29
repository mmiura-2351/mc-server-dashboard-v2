"""Validate a server's installed plugin set.

A pure function over (server loader and MC version, the server's installed
plugins) that lists the problems the operator should fix. It never changes the
set.

Five finding kinds:

* ``missing_deps`` -- a required dependency of an installed plugin whose target
  ``mod_identifier`` no plugin in the set provides. A dependency's id is present
  when it is some plugin's ``mod_identifier`` *or* in that plugin's ``provides``
  list. An enabled plugin's dependency that only disabled plugins provide is
  listed too, with ``disabled`` set: a disabled jar is ``<name>.jar.disabled``,
  which the loader does not load. A disabled plugin's own requirements are judged
  against every plugin, enabled or not. A dependency has to be met wherever its
  plugin loads: on the server, where a ``client`` plugin's jar is not, and on players'
  machines, where a ``server`` plugin's is not. A ``both`` plugin loads in both. Where
  a jar's own ``environment`` excludes it, the plugin does not load, whatever its side.
* ``missing_catalog_deps`` -- a required **Modrinth catalog** dependency of a
  Modrinth-sourced plugin whose project is not present anywhere in the set.
  Catalog deps live in a different namespace from manifest deps: they are keyed
  by ``project_id`` and satisfied when some installed plugin has a matching
  ``source_project_id``, or when the project id, or a slug any plugin stored for
  the project, is a manifest id the set provides, as a jar uploaded by hand does.
  Some mods (e.g. Roughly Enough Items) declare deps only in their Modrinth
  metadata, so the manifest-driven ``missing_deps`` cannot find these. As for
  ``missing_deps``, only an enabled plugin meets an enabled plugin's catalog
  dependency, one only disabled plugins meet is listed with ``disabled`` set, and
  it has to be met wherever its plugin loads.
* ``version_unsatisfied`` -- the dependency's target id **is** present, but no
  version a copy of it declares (``provided_versions``) satisfies the required
  ``version_range``. A disabled plugin's copy does not count for an enabled one's
  dependency. A loader loads one copy of an id, so it is listed too, with
  ``exclusive_ranges`` set, when each requirement is met by some copy but no one copy
  meets those of all the plugins loaded in one place (:func:`loaded_together`). The
  range is evaluated by
  :func:`version_range.version_satisfies` in the server's loader dialect; an
  empty/unparseable range is treated as "any" and never flagged, and neither is
  a present id whose version is unknown, or a range too long to evaluate
  (``MAX_RANGE_CHARS``).
* ``conflicts`` -- a dependency entry marked as a break/conflict whose target id
  is present where the plugin loads, the server or a player's machine
  (:func:`loaded_together`), with no copy that meets the requirements on it and is
  outside the breaks (:func:`met_breaks`), unless the loader can leave it out. The
  manifest parser stores a declared ``breaks``/incompatible relation as a
  dependency dict with a ``conflict`` flag. A Modrinth catalog ``incompatible``
  edge, keyed by ``project_id``, is also flagged when a plugin loaded there has
  that ``source_project_id``.
* ``mc_mismatch`` -- an installed plugin none of whose declared ``mc_versions``
  cover the server's ``mc_version``. Each entry is evaluated in the loader's
  range dialect (a Forge Maven interval, a Fabric predicate, or a plain version),
  so a single interval like ``[1.20.4,1.21)`` is matched correctly. A plugin that
  declares no versions is unconstrained and never flagged.

Pure: no I/O. The use case calls it and attaches the result.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TypeVar

from mc_server_dashboard_api.servers.application.catalog_deps import (
    ProvidedSet,
    bounded_ranges,
    catalog_dep_slugs,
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
from mc_server_dashboard_api.servers.application.version_range import version_satisfies
from mc_server_dashboard_api.servers.domain.plugin import ServerPlugin

# The version-range dialect of each server loader (see :mod:`version_range`). A
# server runs a single loader family, so the dialect is the same for every plugin
# on it.
_MAVEN_SERVER_TYPES = frozenset({"forge", "neoforge"})
_PAPER_SERVER_TYPES = frozenset({"paper"})


def _loader_dialect(server_type: str) -> str:
    """The :mod:`version_range` dialect key for a server's loader family."""

    if server_type in _MAVEN_SERVER_TYPES:
        return "forge"
    if server_type in _PAPER_SERVER_TYPES:
        return "paper"
    return "fabric"


def _name(plugin: ServerPlugin) -> str:
    """How a finding names ``plugin``: its mod id, as the checklist names the rest.

    A plugin whose jar gave no mod id (every mod on a Forge server at 1.12.2 or
    older) is named by its display name, as the Plugins table shows it, or by its
    file name if that is empty.
    """

    return plugin.mod_identifier or plugin.display_name or plugin.filename


@dataclass(frozen=True)
class MissingDependency:
    """A required dependency of ``mod_id`` that nothing in the set provides.

    ``disabled`` is set when ``mod_id`` is enabled and only disabled plugins
    provide the dependency: it is installed, but not loaded.
    """

    mod_id: str
    depends_on: str
    version_range: str
    disabled: bool = False


@dataclass(frozen=True)
class MissingCatalogDependency:
    """A required Modrinth catalog dep of ``mod_id`` no installed project covers.

    Keyed by ``project_id`` (the Modrinth namespace, distinct from the manifest
    ``mod_identifier`` deps). ``slug`` / ``title`` are the dep project's
    human-readable label, captured at ingest so display needs no extra round-trip
    (either may be ``None`` if the catalog did not return it at install time).
    ``disabled`` is set as on :class:`MissingDependency`.
    ``mod_id`` names the requirer as :func:`_name` does.
    """

    mod_id: str
    project_id: str
    slug: str | None
    title: str | None
    disabled: bool = False


@dataclass(frozen=True)
class VersionUnsatisfied:
    """A required dependency that is present but at a version outside its range.

    ``present_version`` lists the version of each copy present, comma-separated.
    ``exclusive_ranges`` is set when a copy is in the range, but not in those of the
    other plugins that require the dependency too.
    """

    mod_id: str
    depends_on: str
    version_range: str
    present_version: str
    exclusive_ranges: bool = False


@dataclass(frozen=True)
class Conflict:
    """An installed plugin that declares a break/conflict on another present one.

    Both ends are named as :func:`_name` does.
    """

    mod_id: str
    conflicts_with: str


@dataclass(frozen=True)
class McMismatch:
    """An installed plugin that does not list the server's MC version."""

    mod_id: str
    mod_mc_versions: list[str]
    server_mc_version: str


@dataclass(frozen=True)
class PluginValidation:
    """The full checklist for a server's plugin set; all-empty == fully valid."""

    missing_deps: list[MissingDependency] = field(default_factory=list)
    missing_catalog_deps: list[MissingCatalogDependency] = field(default_factory=list)
    version_unsatisfied: list[VersionUnsatisfied] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    mc_mismatch: list[McMismatch] = field(default_factory=list)


# The checks of a crafted plugin set can take many seconds each. On asyncio's shared
# default executor, a few of them would take every worker from the storage calls and all
# else that runs there. One thread: the checks are pure Python, so a second one would
# finish no more of them, and would slow the event loop.
_PLUGIN_CHECK_EXECUTOR = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="plugin-check"
)

_T = TypeVar("_T")


async def run_plugin_check(
    func: Callable[..., _T], /, *args: object, **kwargs: object
) -> _T:
    """Run a check of a plugin set, or a step of Resolve, on a pool of its own.

    A cancelled call stops waiting at once. One already running runs on to its end.
    """

    return await asyncio.get_running_loop().run_in_executor(
        _PLUGIN_CHECK_EXECUTOR, functools.partial(func, *args, **kwargs)
    )


def validate_plugin_set(
    *, server_type: str, mc_version: str, plugins: list[ServerPlugin]
) -> PluginValidation:
    """The checklist for a server's installed plugin set."""

    plugins = bounded_ranges(plugins)
    loader = _loader_dialect(server_type)
    on_server = provided_set(server_side(plugins))
    on_player = provided_set(player_side(plugins))

    def provided_to(plugin: ServerPlugin) -> list[ProvidedSet]:
        places = [on_server] if loads_on_server(plugin) else []
        return places + ([on_player] if loads_for_players(plugin) else [])

    missing_deps, version_unsatisfied = _required_dep_findings(
        plugins, provided_to, loader
    )
    listed = {(f.mod_id, f.depends_on) for f in missing_deps}
    listed |= {(f.mod_id, f.depends_on) for f in version_unsatisfied}
    version_unsatisfied += [
        finding
        for finding in _exclusive_ranges(plugins, on_server, on_player, loader)
        if (finding.mod_id, finding.depends_on) not in listed
    ]
    return PluginValidation(
        missing_deps=missing_deps,
        missing_catalog_deps=_missing_catalog_deps(plugins, provided_to),
        version_unsatisfied=version_unsatisfied,
        conflicts=_conflicts(plugins, loader),
        mc_mismatch=_mc_mismatch(plugins, mc_version, loader),
    )


def _required_dep_findings(
    plugins: list[ServerPlugin],
    provided_to: Callable[[ServerPlugin], list[ProvidedSet]],
    loader: str,
) -> tuple[list[MissingDependency], list[VersionUnsatisfied]]:
    """Split required-dependency problems into absent vs present-but-out-of-range.

    ``provided_to`` gives, for each place a plugin loads, the set that can meet its
    requirements there. The first place where one is not met is the finding.
    """

    missing: list[MissingDependency] = []
    unsatisfied: list[VersionUnsatisfied] = []
    for plugin in plugins:
        if not plugin.mod_identifier:
            continue
        for target, version_range in _requirements(plugin):
            provided = next(
                (
                    place
                    for place in provided_to(plugin)
                    if not place.satisfies(
                        target, [version_range], loader, enabled=plugin.enabled
                    )
                ),
                None,
            )
            if provided is None:
                continue
            # An enabled plugin's dependency that only disabled plugins provide
            # is missing, and its range is not compared.
            present = provided.enabled_versions if plugin.enabled else provided.versions
            if target not in present:
                missing.append(
                    MissingDependency(
                        mod_id=plugin.mod_identifier,
                        depends_on=target,
                        version_range=version_range,
                        disabled=target in provided.versions,
                    )
                )
                continue
            unsatisfied.append(
                VersionUnsatisfied(
                    mod_id=plugin.mod_identifier,
                    depends_on=target,
                    version_range=version_range,
                    # The version of every copy that counts: none is in the range.
                    present_version=", ".join(present[target] or ()),
                )
            )
    return missing, unsatisfied


def _requirements(plugin: ServerPlugin) -> list[tuple[str, str]]:
    """The ``(mod id, version range)`` of each required manifest dependency."""

    requirements: list[tuple[str, str]] = []
    for dep in plugin.dependencies:
        target = dep.get("mod_identifier")
        if not dep.get("required") or not isinstance(target, str):
            continue
        raw_range = dep.get("version_range")
        requirements.append((target, raw_range if isinstance(raw_range, str) else ""))
    return requirements


def _exclusive_ranges(
    plugins: list[ServerPlugin],
    on_server: ProvidedSet,
    on_player: ProvidedSet,
    loader: str,
) -> list[VersionUnsatisfied]:
    """Flag the requirements that are met by different copies of one id only.

    Judged among the plugins that load on the server, and among those that load on a
    player's machine. A requirement that no copy meets has its own finding, and is not
    held against the others here.
    """

    findings: dict[VersionUnsatisfied, None] = {}
    for loaded, provided in zip(
        loaded_together(plugins), (on_server, on_player), strict=True
    ):
        # Per id, each requirer's range with the versions of the copies in it.
        requirers: dict[str, list[tuple[str, str, set[str]]]] = {}
        for plugin in loaded:
            if not plugin.mod_identifier:
                continue
            for target, version_range in _requirements(plugin):
                versions = provided.enabled_versions.get(target) or ()
                accepted = {
                    version
                    for version in versions
                    if version_satisfies(version, version_range, loader)
                }
                if len(versions) > 1 and accepted:
                    requirers.setdefault(target, []).append(
                        (plugin.mod_identifier, version_range, accepted)
                    )
        for target, needs in requirers.items():
            if set.intersection(*(accepted for _, _, accepted in needs)):
                continue
            versions = provided.enabled_versions[target] or ()
            for mod_id, version_range, accepted in needs:
                if len(accepted) < len(versions):
                    finding = VersionUnsatisfied(
                        mod_id=mod_id,
                        depends_on=target,
                        version_range=version_range,
                        present_version=", ".join(versions),
                        exclusive_ranges=True,
                    )
                    findings[finding] = None
    return list(findings)


def _missing_catalog_deps(
    plugins: list[ServerPlugin],
    provided_to: Callable[[ServerPlugin], list[ProvidedSet]],
) -> list[MissingCatalogDependency]:
    """Flag each required Modrinth catalog dep no installed project covers.

    A dep is satisfied when :func:`provides_dependency` finds its project, on an
    enabled plugin when the requirer is enabled. The finding carries the dep
    project's slug and title for display.
    """

    slugs = catalog_dep_slugs(plugins)
    findings: list[MissingCatalogDependency] = []
    for plugin in plugins:
        for dep in required_catalog_deps(plugin):
            project_slugs = slugs.get(dep.project_id, ())
            provided = next(
                (
                    place
                    for place in provided_to(plugin)
                    if not provides_dependency(
                        place, dep.project_id, project_slugs, enabled=plugin.enabled
                    )
                ),
                None,
            )
            if provided is None:
                continue
            findings.append(
                MissingCatalogDependency(
                    mod_id=_name(plugin),
                    project_id=dep.project_id,
                    slug=dep.slug,
                    title=dep.title,
                    disabled=provides_dependency(
                        provided, dep.project_id, project_slugs, enabled=False
                    ),
                )
            )
    return findings


def _names_that_load(
    loaded: list[ServerPlugin], ranges: dict[str, list[str]], loader: str
) -> set[str]:
    """Every name of the mods that the requirements, ``ranges`` by id, load.

    A mod goes by its own id and those that it declares (``aliases``), so a requirement
    on one name loads the others: those that each copy it accepts has.
    """

    providers: dict[str, list[ServerPlugin]] = {}
    for plugin in loaded:
        for mod_id in ranges.keys() & {plugin.mod_identifier, *plugin.provides}:
            providers.setdefault(mod_id, []).append(plugin)
    found: set[str] = set()
    for required, plugins in providers.items():
        texts = ranges[required]
        copies: list[set[str]] = []
        for plugin in plugins:
            aliases = plugin.aliases or {}
            known = plugin.provided_versions
            mods = {
                mod_id: set(known.get(mod_id, ()))
                for mod_id, ids in aliases.items()
                if required in ids
            }
            # The versions of ``required`` that no such mod explains are those of a
            # separate copy in the jar.
            own = set(known.get(required, ())).difference(*mods.values())
            if own or required in aliases or not mods:
                mods[required] = own or set(known.get(required, ()))
            copies += [
                {mod_id, *aliases.get(mod_id, ())}
                for mod_id, versions in mods.items()
                if not versions
                or any(
                    all(version_satisfies(version, text, loader) for text in texts)
                    for version in versions
                )
            ]
        if copies:
            found |= set.intersection(*copies)
    return found


def met_breaks(
    loaded: list[ServerPlugin],
    provided: ProvidedSet,
    loader: str,
    imported: frozenset[str] = frozenset(),
) -> set[tuple[str, str]]:
    """The ``(mod id, break range)`` of each ``breaks`` among ``loaded`` that conflicts.

    ``loaded`` load in one place, where ``provided`` is there
    (:meth:`ProvidedSet.met_breaks`), with the mod ids ``imported``. A mod that is only
    nested in jars, and that no plugin requires by any of its names, causes no conflict:
    Fabric Loader leaves it out when a ``breaks`` names it.
    """

    ranges: dict[str, list[str]] = {}
    break_ranges: dict[str, dict[str, None]] = {}
    for plugin in loaded:
        if plugin.mod_identifier:
            for target, version_range in _requirements(plugin):
                ranges.setdefault(target, []).append(version_range)
        for dep in plugin.dependencies:
            broken = dep.get("mod_identifier")
            if dep.get("conflict") and isinstance(broken, str):
                raw_range = dep.get("version_range")
                break_range = raw_range if isinstance(raw_range, str) else ""
                break_ranges.setdefault(broken, {})[break_range] = None
    if not break_ranges:
        return set()
    must_load = {plugin.mod_identifier for plugin in loaded}.union(
        ranges,
        _names_that_load(loaded, ranges, loader),
        imported,
        provided.held_by,
        *(
            plugin.provides
            for plugin in loaded
            if plugin.aliases is None and plugin.mod_sides is None
        ),
    )
    return {
        (target, break_range)
        for target, texts in break_ranges.items()
        if target in must_load
        for break_range in provided.met_breaks(
            target, texts, ranges.get(target, ()), loader
        )
    }


def _conflicts(plugins: list[ServerPlugin], loader: str) -> list[Conflict]:
    """Flag manifest ``conflict`` edges and Modrinth catalog ``incompatible`` edges.

    Each edge is judged among the plugins that load on the server, and among those
    that load on a player's machine (:func:`loaded_together`). A plugin that loads in
    neither place causes no conflict and hides none.

    A manifest edge is flagged when its target id is present **and** the version of
    every copy of it that the loader could load falls within the declared break
    ``version_range`` (:func:`met_breaks`): ``breaks: {X: "<6.2"}`` does not fire when
    X is present above 6.2. An empty/unparseable range is "any version" and so always
    fires. When the present version is unknown, or the range is longer than
    ``MAX_RANGE_CHARS``, only an empty or ``*`` range fires. A Modrinth catalog
    ``incompatible`` edge is flagged when a present plugin has its project as
    ``source_project_id``, whether or not either end has a ``mod_identifier``.
    Each end is named as :func:`_name` does.
    """

    places = [
        (
            {plugin.id for plugin in loaded},
            met_breaks(loaded, provided, loader),
            {
                plugin.source_project_id: _name(plugin)
                for plugin in loaded
                if plugin.source_project_id is not None
            },
        )
        for loaded, provided in zip(
            loaded_together(plugins), provided_together(plugins), strict=True
        )
    ]
    findings: list[Conflict] = []
    for plugin in plugins:
        name = _name(plugin)
        here = [place for place in places if plugin.id in place[0]]
        for dep in plugin.dependencies:
            if not dep.get("conflict"):
                continue
            target = dep.get("mod_identifier")
            if not isinstance(target, str):
                continue
            raw_range = dep.get("version_range")
            break_range = raw_range if isinstance(raw_range, str) else ""
            if not any((target, break_range) in met for _, met, _ in here):
                continue
            findings.append(Conflict(mod_id=name, conflicts_with=target))
        for cdep in incompatible_catalog_deps(plugin):
            for _, _, by_project_id in here:
                target_name = by_project_id.get(cdep.project_id)
                if target_name is not None:
                    findings.append(Conflict(mod_id=name, conflicts_with=target_name))
                    break
    return findings


def _mc_mismatch(
    plugins: list[ServerPlugin], mc_version: str, loader: str
) -> list[McMismatch]:
    """Flag plugins that do not cover the server's MC version.

    Each declared ``mc_versions`` entry is matched against the server version in
    the loader's range dialect (:func:`version_satisfies`). A plugin declaring no
    versions is unconstrained and never flagged.
    """

    return [
        McMismatch(
            mod_id=plugin.mod_identifier,
            mod_mc_versions=plugin.mc_versions,
            server_mc_version=mc_version,
        )
        for plugin in plugins
        if plugin.mod_identifier
        and plugin.mc_versions
        and not any(
            version_satisfies(mc_version, entry, loader) for entry in plugin.mc_versions
        )
    ]
