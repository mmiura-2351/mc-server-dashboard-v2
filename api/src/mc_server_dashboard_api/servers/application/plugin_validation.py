"""Validate a server's installed plugin set (issue #1307, epic #650 phase B).

A pure function over (server loader + MC version, the server's installed
plugins) that surfaces a checklist of problems the operator should fix by hand.
**Display only** -- it never mutates the set; auto-resolution is item 6 (#1309).

Five finding kinds:

* ``missing_deps`` -- a required dependency of an installed plugin whose target
  ``mod_identifier`` is not present anywhere in the set. A dependency's id is
  present when it appears as some plugin's ``mod_identifier`` *or* in that
  plugin's ``provides`` list. This catches the canonical "Fabric API entirely
  absent" failure. An enabled plugin's dependency that only disabled plugins
  provide is listed too, with ``disabled`` set: a disabled jar is
  ``<name>.jar.disabled``, which the loader does not load (issue #4744). A
  disabled plugin's own requirements are judged against every plugin, enabled
  or not.
* ``missing_catalog_deps`` -- a required **Modrinth catalog** dependency of a
  Modrinth-sourced plugin (issue #1321) whose project is not present anywhere in
  the set. Catalog deps live in a different namespace from manifest deps: they
  are keyed by ``project_id`` and satisfied when some installed plugin has a
  matching ``source_project_id``, or when the project id, or a slug any plugin
  stored for the project, is a manifest id the set provides, as a jar uploaded
  by hand does (issues #4742, #4915). Many mods (e.g.
  Roughly Enough Items) declare deps only in their Modrinth metadata, not the
  jar manifest, so this surfaces what the manifest-driven ``missing_deps``
  cannot. Captured at ingest. As for ``missing_deps``, only an enabled plugin
  meets an enabled plugin's catalog dependency, and one only disabled plugins
  meet is listed with ``disabled`` set (issue #4744).
* ``version_unsatisfied`` -- the dependency's target id **is** present, but no
  version a copy of it declares (``provided_versions``, issues #4743, #4745)
  satisfies the required ``version_range``. The range is evaluated by
  :func:`version_range.version_satisfies` in the server's loader dialect; an
  empty/unparseable range is treated as "any" and never flagged, and neither is
  a present id whose version is unknown, or a range too long to evaluate
  (``MAX_RANGE_CHARS``, issue #4902).
* ``conflicts`` -- a dependency entry explicitly marked as a break/conflict whose
  target id is present in the set. The manifest parser emits these entries: a
  declared ``breaks``/incompatible relation is stored as a dependency dict
  carrying a ``conflict`` flag. A Modrinth catalog ``incompatible`` edge (issue
  #1318), keyed by ``project_id``, is also flagged when an installed plugin has
  that ``source_project_id``.
* ``mc_mismatch`` -- an installed plugin none of whose declared ``mc_versions``
  cover the server's ``mc_version``. Each entry is evaluated in the loader's
  range dialect (a Forge Maven interval, a Fabric predicate, or a plain version),
  so a single interval like ``[1.20.4,1.21)`` is matched correctly. A plugin that
  declares no versions is unconstrained and never flagged.

Per-server adaptation: there is no per-plugin loader-mismatch finding. In the
per-server model every plugin is installed for exactly this server, so they all
share the server's loader family -- a loader mismatch is structurally impossible.

Pure: no I/O, no DB, standard library only. The use case calls it and attaches
the result; the edge serialises it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from mc_server_dashboard_api.servers.application.catalog_deps import (
    ProvidedSet,
    catalog_dep_slugs,
    incompatible_catalog_deps,
    provided_set,
    provides_dependency,
    required_catalog_deps,
)
from mc_server_dashboard_api.servers.application.version_range import version_satisfies
from mc_server_dashboard_api.servers.domain.plugin import ServerPlugin

# The version-range dialect used for each server loader (see :mod:`version_range`).
# Forge/NeoForge ranges are Maven intervals; Paper MC compat is a Bukkit
# ``api-version`` floor; everything else uses semver predicates. A server runs a
# single loader family, so the dialect is the same for every plugin on it.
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
    file name if that is empty (issue #4995).
    """

    return plugin.mod_identifier or plugin.display_name or plugin.filename


@dataclass(frozen=True)
class MissingDependency:
    """A required dependency of ``mod_id`` that nothing in the set provides.

    ``disabled`` is set when ``mod_id`` is enabled and only disabled plugins
    provide the dependency (issue #4744): it is installed, but not loaded.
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
    ``disabled`` is set as on :class:`MissingDependency` (issue #4744).
    ``mod_id`` names the requirer as :func:`_name` does (issue #4995).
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
    """

    mod_id: str
    depends_on: str
    version_range: str
    present_version: str


@dataclass(frozen=True)
class Conflict:
    """An installed plugin that declares a break/conflict on another present one.

    Both ends are named as :func:`_name` does (issue #4995).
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


def validate_plugin_set(
    *, server_type: str, mc_version: str, plugins: list[ServerPlugin]
) -> PluginValidation:
    """Run the phase-B validation pass over a server's installed plugin set."""

    loader = _loader_dialect(server_type)
    provided = provided_set(plugins)
    missing_deps, version_unsatisfied = _required_dep_findings(
        plugins, provided, loader
    )
    return PluginValidation(
        missing_deps=missing_deps,
        missing_catalog_deps=_missing_catalog_deps(plugins, provided),
        version_unsatisfied=version_unsatisfied,
        conflicts=_conflicts(plugins, provided, loader),
        mc_mismatch=_mc_mismatch(plugins, mc_version, loader),
    )


def _required_dep_findings(
    plugins: list[ServerPlugin], provided: ProvidedSet, loader: str
) -> tuple[list[MissingDependency], list[VersionUnsatisfied]]:
    """Split required-dependency problems into absent vs present-but-out-of-range."""

    missing: list[MissingDependency] = []
    unsatisfied: list[VersionUnsatisfied] = []
    for plugin in plugins:
        if not plugin.mod_identifier:
            continue
        for dep in plugin.dependencies:
            if not dep.get("required"):
                continue
            target = dep.get("mod_identifier")
            if not isinstance(target, str):
                continue
            raw_range = dep.get("version_range")
            version_range = raw_range if isinstance(raw_range, str) else ""
            # An enabled plugin's dependency that only disabled plugins provide
            # is missing: a disabled plugin's jar is not loaded (issue #4744).
            # Its range is not compared.
            only_disabled = plugin.enabled and target not in provided.enabled_ids
            if target not in provided.versions or only_disabled:
                missing.append(
                    MissingDependency(
                        mod_id=plugin.mod_identifier,
                        depends_on=target,
                        version_range=version_range,
                        disabled=target in provided.versions,
                    )
                )
                continue
            if provided.satisfies(target, version_range, loader):
                continue
            unsatisfied.append(
                VersionUnsatisfied(
                    mod_id=plugin.mod_identifier,
                    depends_on=target,
                    version_range=version_range,
                    # Every copy's version: none of them is in the range.
                    present_version=", ".join(provided.versions[target] or ()),
                )
            )
    return missing, unsatisfied


def _missing_catalog_deps(
    plugins: list[ServerPlugin], provided: ProvidedSet
) -> list[MissingCatalogDependency]:
    """Flag each required Modrinth catalog dep no installed project covers.

    Evaluated only for Modrinth-sourced plugins (a local upload has no catalog
    deps). A dep is satisfied when :func:`provides_dependency` finds its
    project, by its id as a project or as a mod id, or by any slug a plugin
    stored for it, as the resolver finds it (issue #4915), on an enabled plugin
    when the requirer is enabled (issue #4744); otherwise it is a
    missing-dependency finding carrying the dep project's slug/title for
    display.
    """

    slugs = catalog_dep_slugs(plugins)
    findings: list[MissingCatalogDependency] = []
    for plugin in plugins:
        for dep in required_catalog_deps(plugin):
            project_slugs = slugs.get(dep.project_id, ())
            if provides_dependency(
                provided, dep.project_id, project_slugs, enabled=plugin.enabled
            ):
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


def _conflicts(
    plugins: list[ServerPlugin], provided: ProvidedSet, loader: str
) -> list[Conflict]:
    """Flag manifest ``conflict`` edges and Modrinth catalog ``incompatible`` edges.

    A manifest ``breaks``/``conflicts`` edge is flagged when its target id is
    present (the ``mod_identifier`` namespace) **and** the version of every copy
    of it falls within the declared break ``version_range``
    (:meth:`ProvidedSet.breaks`, issue #4745) -- a ``breaks: {X: "<6.2"}`` does
    not fire when X is present above 6.2 (issue #1324). The range is evaluated by
    :func:`version_range.version_satisfies` in the server's loader dialect, the
    same way ``version_unsatisfied`` checks required ranges; an empty/unparseable
    range is "any version" and so always fires. When the present version is
    unknown (issue #4743), or the range is longer than ``MAX_RANGE_CHARS``
    (issue #4902), only an empty or ``*`` range fires. A Modrinth catalog
    ``incompatible`` edge (issue #1318) is keyed by ``project_id`` and flagged
    when an installed plugin has that ``source_project_id``, whether or not
    either end has a ``mod_identifier`` (issue #4995). Each end is named as
    :func:`_name` does.
    """

    by_project_id = {
        plugin.source_project_id: _name(plugin)
        for plugin in plugins
        if plugin.source_project_id is not None
    }
    findings: list[Conflict] = []
    for plugin in plugins:
        name = _name(plugin)
        for dep in plugin.dependencies:
            if not dep.get("conflict"):
                continue
            target = dep.get("mod_identifier")
            if not isinstance(target, str):
                continue
            raw_range = dep.get("version_range")
            break_range = raw_range if isinstance(raw_range, str) else ""
            if not provided.breaks(target, break_range, loader):
                continue
            findings.append(Conflict(mod_id=name, conflicts_with=target))
        for cdep in incompatible_catalog_deps(plugin):
            target_name = by_project_id.get(cdep.project_id)
            if target_name is None:
                continue
            findings.append(Conflict(mod_id=name, conflicts_with=target_name))
    return findings


def _mc_mismatch(
    plugins: list[ServerPlugin], mc_version: str, loader: str
) -> list[McMismatch]:
    """Flag plugins that do not cover the server's MC version.

    Each declared ``mc_versions`` entry is matched against the server version in
    the loader's range dialect, so a Forge interval (``[1.20.4,1.21)``), a Fabric
    exact/predicate (``1.20.4``, ``~1.20``), and a Bukkit ``api-version`` floor
    (``1.21`` covers any ``1.21.x`` or newer) all work; a plain version list still
    matches by membership. A plugin declaring no versions is unconstrained and
    never flagged.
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
