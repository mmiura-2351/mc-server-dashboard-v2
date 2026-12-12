"""Shared reads over a plugin's stored Modrinth catalog dependencies (#1321).

A Modrinth-sourced plugin captures its selected version's **required** and
**incompatible** catalog dependencies at ingest, keyed by ``project_id`` (a
different namespace from the manifest ``mod_identifier`` deps). The persisted
shape is ``[{"project_id": str, "required"|"incompatible": bool, "slug": str |
None, "title": str | None}]``. Both phase-B validation and phase-C resolution
read these the same way, so the parsing lives here once.

What the installed set provides is answered once, by :func:`provided_set`, in
both namespaces: the manifest ids with their versions, and the catalog project
ids, each also as the subset an enabled plugin provides (issue #4744). The
validator, the resolver and the Dependencies expander all read it.

A required catalog dep is satisfied when some installed plugin has a matching
``source_project_id``, or when the dep project's id, or its slug as any
installed plugin stored it (:func:`catalog_dep_slugs`), equals a manifest id
some installed plugin provides (issues #4742, #4915): a jar uploaded by hand
records no project id, and a mod id often equals its project's slug. An incompatible
catalog dep is a conflict iff some installed/imported plugin has that
``source_project_id`` (issue #1318). Only a Modrinth-sourced plugin's catalog
deps are evaluated; a local upload has none.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from mc_server_dashboard_api.servers.application.version_range import (
    MAX_RANGE_CHARS,
    version_satisfies,
)
from mc_server_dashboard_api.servers.domain.plugin import PluginSource, ServerPlugin


@dataclass(frozen=True)
class CatalogDep:
    """One Modrinth catalog dependency edge, keyed by ``project_id``."""

    project_id: str
    slug: str | None
    title: str | None


def _catalog_deps(plugin: ServerPlugin, *, flag: str) -> list[CatalogDep]:
    """The plugin's catalog deps carrying ``flag`` (empty for a non-Modrinth one).

    Reads the persisted ``catalog_dependencies`` list, keeping only entries
    flagged ``flag`` (``"required"`` or ``"incompatible"``) with a non-empty
    ``project_id``. Tolerant of a malformed entry: a non-dict or one without a
    string ``project_id`` is skipped.
    """

    if plugin.source is not PluginSource.MODRINTH:
        return []
    deps: list[CatalogDep] = []
    for raw in plugin.catalog_dependencies:
        if not isinstance(raw, dict) or not raw.get(flag):
            continue
        project_id = raw.get("project_id")
        if not isinstance(project_id, str) or not project_id:
            continue
        slug = raw.get("slug")
        title = raw.get("title")
        deps.append(
            CatalogDep(
                project_id=project_id,
                slug=slug if isinstance(slug, str) else None,
                title=title if isinstance(title, str) else None,
            )
        )
    return deps


def required_catalog_deps(plugin: ServerPlugin) -> list[CatalogDep]:
    """The plugin's required catalog deps (empty for a non-Modrinth plugin)."""

    return _catalog_deps(plugin, flag="required")


def incompatible_catalog_deps(plugin: ServerPlugin) -> list[CatalogDep]:
    """The plugin's incompatible catalog deps (empty for a non-Modrinth plugin).

    Each edge declares that the plugin is incompatible with the project at
    ``project_id`` (issue #1318); resolution blocks importing/keeping both.
    """

    return _catalog_deps(plugin, flag="incompatible")


# Bounds on the versions compared for one id (issue #4745). A version longer than
# ``MAX_VERSION_CHARS`` is unknown: a compare splits it, so its length bounds a
# compare's cost, and real versions run to about 30 characters. An id with more
# than ``MAX_VERSIONS_PER_ID`` distinct versions is unknown too: each range on the
# id is checked against each of them, so the count bounds the checks per range.
# It counts every copy on the server. The most measured is 4, for ten real jars
# together (MixinExtras, which many mods nest); Create alone nests 3 versions of
# MixinExtras and of ``porting_lib_core``.
MAX_VERSION_CHARS = 128
MAX_VERSIONS_PER_ID = 8


def add_copy(
    versions: dict[str, dict[str, None] | None], mod_id: str, copy: list[str] | None
) -> None:
    """Add a copy of ``mod_id`` provided at the versions ``copy`` lists.

    ``versions`` maps each id to its distinct versions, or to ``None`` once one
    copy's version is unknown: ``copy`` is ``None`` or empty, or a version in it
    is longer than ``MAX_VERSION_CHARS``. An id past ``MAX_VERSIONS_PER_ID``
    versions is unknown as well. Nothing is compared, so the cost is one hash per
    version.
    """

    if mod_id in versions and versions[mod_id] is None:
        return
    if not copy or any(len(version) > MAX_VERSION_CHARS for version in copy):
        versions[mod_id] = None
        return
    known = versions.get(mod_id) or {}
    known.update(dict.fromkeys(copy))
    versions[mod_id] = known if len(known) <= MAX_VERSIONS_PER_ID else None


@dataclass(frozen=True)
class ProvidedSet:
    """What a server's installed plugins provide, in both dependency namespaces."""

    versions: dict[str, tuple[str, ...] | None]
    """Every manifest id a plugin provides, mapped to the versions it is provided at.

    A plugin provides its own ``mod_identifier`` and each id in its ``provides``
    list, at the versions its ``provided_versions`` entry lists (issue #4743).
    An id several copies provide, a library nested in several jars say, keeps
    every copy's version (issue #4745). It maps to ``None`` when its version is
    unknown (:func:`add_copy`). A plugin with no parsed ``mod_identifier`` (no
    recognized manifest) provides nothing."""
    project_ids: frozenset[str]
    """Every catalog ``source_project_id`` in the installed set."""
    enabled_ids: frozenset[str]
    """The ids in ``versions`` that an enabled plugin provides (issue #4744).

    A disabled plugin's jar is ``<name>.jar.disabled``, which the loader does not
    load, so an id only disabled plugins provide is installed but not loaded."""
    enabled_project_ids: frozenset[str]
    """The ids in ``project_ids`` that an enabled plugin has (issue #4744)."""
    disabled_by_id: dict[str, tuple[str, ...]]
    """For each id in ``versions`` a disabled plugin provides, the display names
    of the disabled plugins that provide it: the ones to enable (issue #4744)."""
    disabled_by_project: dict[str, tuple[str, ...]]
    """The same, for each id in ``project_ids`` a disabled plugin has."""

    def satisfies(self, mod_id: str, version_range: str, loader: str) -> bool:
        """Whether some copy of ``mod_id`` the set provides is in ``version_range``.

        ``loader`` is the range dialect (:func:`version_satisfies`). Fabric Loader
        loads one copy of an id, any one the requirements on it accept (issue
        #4745). An unknown version satisfies any range (issue #4743): it cannot be
        evaluated, and "I can't evaluate this" errs toward not-a-finding.
        """

        if mod_id not in self.versions:
            return False
        versions = self.versions[mod_id]
        return versions is None or any(
            version_satisfies(version, version_range, loader) for version in versions
        )

    def breaks(self, mod_id: str, break_range: str, loader: str) -> bool:
        """Whether a ``breaks`` on ``mod_id`` over ``break_range`` is a conflict.

        It is when every copy of ``mod_id`` the set provides is in the range:
        Fabric Loader refuses only the copies a ``breaks`` names, and loads
        another if there is one (issue #4745). An unknown version cannot be placed
        inside a range, nor any version inside a range longer than
        ``MAX_RANGE_CHARS``, which :func:`version_satisfies` reads as any (issue
        #4902). So then only a break on every version (an empty or ``*`` range)
        is a conflict (issue #4743).
        """

        if mod_id not in self.versions:
            return False
        versions = self.versions[mod_id]
        if versions is None or len(break_range) > MAX_RANGE_CHARS:
            return break_range.strip() in ("", "*")
        return all(
            version_satisfies(version, break_range, loader) for version in versions
        )

    def has_project(
        self, project_id: str, slug: str | None, *, enabled: bool = False
    ) -> bool:
        """Whether a catalog dependency on ``project_id`` (``slug``) is present.

        Present by its project id, or when its ``slug`` is a manifest id the set
        provides (issue #4742). A project whose slug differs from its mod id is
        found by its project id only. With ``enabled``, only an enabled plugin
        counts (issue #4744).
        """

        if enabled:
            return project_id in self.enabled_project_ids or (
                slug is not None and slug in self.enabled_ids
            )
        return project_id in self.project_ids or (
            slug is not None and slug in self.versions
        )

    def disabled_providers(
        self, key: str, slugs: Iterable[str] = ()
    ) -> tuple[str, ...]:
        """The display names of the disabled plugins that provide ``key``.

        ``key`` is a catalog project id, found also as a manifest id and by any
        of its ``slugs``, as :func:`provides_dependency` finds it (issue #4744).
        """

        names = [
            *self.disabled_by_id.get(key, ()),
            *self.disabled_by_project.get(key, ()),
            *(name for slug in slugs for name in self.disabled_by_id.get(slug, ())),
        ]
        return tuple(dict.fromkeys(names))


def provided_set(plugins: list[ServerPlugin]) -> ProvidedSet:
    """The ids and project ids ``plugins`` provide (see :class:`ProvidedSet`)."""

    versions: dict[str, dict[str, None] | None] = {}
    enabled_ids: set[str] = set()
    disabled_by_id: dict[str, dict[str, None]] = {}
    disabled_by_project: dict[str, dict[str, None]] = {}
    for plugin in plugins:
        if not plugin.enabled and plugin.source_project_id is not None:
            disabled_by_project.setdefault(plugin.source_project_id, {})[
                plugin.display_name
            ] = None
        if not plugin.mod_identifier:
            continue
        for pid in (plugin.mod_identifier, *plugin.provides):
            add_copy(versions, pid, plugin.provided_versions.get(pid))
            if plugin.enabled:
                enabled_ids.add(pid)
            else:
                disabled_by_id.setdefault(pid, {})[plugin.display_name] = None
    return ProvidedSet(
        versions={
            pid: None if known is None else tuple(known)
            for pid, known in versions.items()
        },
        project_ids=frozenset(
            p.source_project_id for p in plugins if p.source_project_id is not None
        ),
        enabled_ids=frozenset(enabled_ids),
        enabled_project_ids=frozenset(
            p.source_project_id
            for p in plugins
            if p.source_project_id is not None and p.enabled
        ),
        disabled_by_id={key: tuple(names) for key, names in disabled_by_id.items()},
        disabled_by_project={
            key: tuple(names) for key, names in disabled_by_project.items()
        },
    )


def catalog_dep_slugs(plugins: list[ServerPlugin]) -> dict[str, tuple[str, ...]]:
    """Every slug the plugins' required catalog deps store, per project id.

    A dep's slug is captured at ingest, and is ``None`` when the lookup failed
    then, so one plugin may store a project's slug where another stored none.
    The validator and the resolver match a project by all of them
    (:func:`has_catalog_project`), so they agree whichever plugin stored it
    (issue #4915).
    """

    slugs: dict[str, set[str]] = {}
    for plugin in plugins:
        for dep in required_catalog_deps(plugin):
            if dep.slug is not None:
                slugs.setdefault(dep.project_id, set()).add(dep.slug)
    return {project_id: tuple(sorted(found)) for project_id, found in slugs.items()}


def has_catalog_project(
    provided: ProvidedSet, project_id: str, slugs: tuple[str, ...], *, enabled: bool
) -> bool:
    """:meth:`ProvidedSet.has_project`, by the project id or by any of ``slugs``."""

    return any(
        provided.has_project(project_id, slug, enabled=enabled)
        for slug in (None, *slugs)
    )


def provides_dependency(
    provided: ProvidedSet, key: str, slugs: tuple[str, ...], *, enabled: bool
) -> bool:
    """Whether the set provides the dependency keyed by ``key``.

    ``key`` is a catalog project id, found also by any of its ``slugs``
    (:func:`has_catalog_project`). It is present also as a manifest id the set
    provides: a jar uploaded by hand may declare a project's id as its mod id
    (issue #4915). A manifest dependency is looked up among the manifest ids
    alone (issue #5014). With ``enabled``, only an enabled plugin counts.
    """

    ids = provided.enabled_ids if enabled else provided.versions
    return key in ids or has_catalog_project(provided, key, slugs, enabled=enabled)
