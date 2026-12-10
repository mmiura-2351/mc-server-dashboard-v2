"""Shared reads over a plugin's stored Modrinth catalog dependencies (#1321).

A Modrinth-sourced plugin captures its selected version's **required** and
**incompatible** catalog dependencies at ingest, keyed by ``project_id`` (a
different namespace from the manifest ``mod_identifier`` deps). The persisted
shape is ``[{"project_id": str, "required"|"incompatible": bool, "slug": str |
None, "title": str | None}]``. Both phase-B validation and phase-C resolution
read these the same way, so the parsing lives here once.

What the installed set provides is answered once, by :func:`provided_set`, in
both namespaces: the manifest ids with their versions, and the catalog project
ids. The validator, the resolver and the Dependencies expander all read it.

A required catalog dep is satisfied when some installed plugin has a matching
``source_project_id``, or when the dep project's slug equals a manifest id some
installed plugin provides (issue #4742): a jar uploaded by hand records no
project id, and a mod id often equals its project's slug. An incompatible
catalog dep is a conflict iff some installed/imported plugin has that
``source_project_id`` (issue #1318). Only a Modrinth-sourced plugin's catalog
deps are evaluated; a local upload has none.
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.servers.application.version_range import (
    newest_version,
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


@dataclass(frozen=True)
class ProvidedSet:
    """What a server's installed plugins provide, in both dependency namespaces."""

    versions: dict[str, str | None]
    """Every manifest id a plugin provides, mapped to the version it is provided at.

    A plugin provides its own ``mod_identifier`` and each id in its ``provides``
    list, each at the version the jar declares for it, its ``provided_versions``
    entry (issue #4743), and ``None`` when that version is unknown. An id more
    than one plugin provides, as a library nested in several jars is, maps to
    the newest of their versions (:func:`newest_version`, issue #4745). A plugin
    with no parsed ``mod_identifier`` (no recognized manifest) provides nothing."""
    project_ids: frozenset[str]
    """Every catalog ``source_project_id`` in the installed set."""

    def satisfies(self, mod_id: str, version_range: str, loader: str) -> bool:
        """Whether the set provides ``mod_id`` at a version in ``version_range``.

        ``loader`` is the range dialect (:func:`version_satisfies`). An unknown
        version satisfies any range (issue #4743): it cannot be evaluated, and
        "I can't evaluate this" errs toward not-a-finding.
        """

        if mod_id not in self.versions:
            return False
        version = self.versions[mod_id]
        return version is None or version_satisfies(version, version_range, loader)

    def has_project(self, project_id: str, slug: str | None) -> bool:
        """Whether a catalog dependency on ``project_id`` (``slug``) is present.

        Present by its project id, or when its ``slug`` is a manifest id the set
        provides (issue #4742). A project whose slug differs from its mod id is
        found by its project id only.
        """

        return project_id in self.project_ids or (
            slug is not None and slug in self.versions
        )


def provided_set(plugins: list[ServerPlugin]) -> ProvidedSet:
    """The ids and project ids ``plugins`` provide (see :class:`ProvidedSet`)."""

    versions: dict[str, str | None] = {}
    for plugin in plugins:
        if not plugin.mod_identifier:
            continue
        for pid in (plugin.mod_identifier, *plugin.provides):
            version = plugin.provided_versions.get(pid)
            versions[pid] = (
                newest_version(versions[pid], version) if pid in versions else version
            )
    return ProvidedSet(
        versions=versions,
        project_ids=frozenset(
            p.source_project_id for p in plugins if p.source_project_id is not None
        ),
    )
