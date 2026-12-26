"""Shared reads over a plugin's stored Modrinth catalog dependencies.

A Modrinth-sourced plugin stores its version's **required** and **incompatible**
catalog dependencies at ingest, keyed by ``project_id`` (a different namespace
from the manifest's mod ids), as ``[{"project_id": str,
"required"|"incompatible": bool, "slug": str | None, "title": str | None}]``.

What the installed set provides is answered once, by :func:`provided_set`, in
both namespaces: the manifest ids with their versions, and the catalog project
ids, each also as the subset an enabled plugin provides. The validator, the
resolver and the Dependencies expander all read it. The validator and the resolver
judge a ``server`` or ``both`` plugin's requirements against the plugins
:func:`server_side` keeps, since a ``client`` plugin's jar is not on the server, and a
``client`` or ``both`` plugin's against those :func:`player_side` keeps, since the
client modpack leaves a ``server`` plugin out.

A required catalog dep is satisfied when some installed plugin has a matching
``source_project_id``, or when the dep project's id, or its slug as any
installed plugin stored it (:func:`catalog_dep_slugs`), equals a manifest id
some installed plugin provides: a jar uploaded by hand records no project id, and
a mod id often equals its project's slug. An incompatible catalog dep is a
conflict iff some installed or imported plugin that loads where its own plugin does
(:func:`loaded_together`) has that ``source_project_id``.
Only a Modrinth-sourced plugin's catalog deps are evaluated.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, replace

from mc_server_dashboard_api.servers.application.version_range import (
    MAX_RANGE_CHARS,
    version_satisfies,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    PluginId,
    PluginSide,
    PluginSource,
    ServerPlugin,
)

_LOG = logging.getLogger(__name__)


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
    ``project_id``.
    """

    return _catalog_deps(plugin, flag="incompatible")


# Bounds on the versions compared for one id. A version longer than
# ``MAX_VERSION_CHARS`` is unknown: a compare splits it, so its length bounds a
# compare's cost, and real versions run to about 30 characters. An id with more
# than ``MAX_VERSIONS_PER_ID`` distinct versions is unknown too: each range on the
# id is checked against each of them, so the count bounds the checks per range.
# It counts every copy on the server; the most measured on real jars is 4, for a
# library that many mods nest.
MAX_VERSION_CHARS = 128
MAX_VERSIONS_PER_ID = 8


# The dependency ranges and Minecraft versions of one server are compared up to this
# many characters in all, each text on one id counted once. A compare takes up to a
# microsecond a character for each of the id's versions, so comparing them all once
# takes about half a second. The rest of a check is not bounded by this: it also grows
# with the ids that the plugins provide. Two large real packs take about 4,000.
MAX_SERVER_RANGE_CHARS = 64 * 1024


def bounded_ranges(plugins: list[ServerPlugin]) -> list[ServerPlugin]:
    """``plugins`` without the ranges past :data:`MAX_SERVER_RANGE_CHARS` in all.

    A text past it is treated as an ingest treats one that is too long: a requirement
    keeps its id with the range ``""``, which any version meets, a ``breaks`` is left
    out, and so are the Minecraft versions of that plugin.
    """

    seen: set[tuple[object, str]] = set()
    chars = 0

    def fits(target: object, text: object) -> bool:
        nonlocal chars
        if not isinstance(text, str) or (target, text) in seen:
            return True
        if chars + len(text) > MAX_SERVER_RANGE_CHARS:
            return False
        seen.add((target, text))
        chars += len(text)
        return True

    bounded: list[ServerPlugin] = []
    changed = 0
    for plugin in plugins:
        dependencies: list[dict[str, object]] = []
        cut = False
        for dep in plugin.dependencies:
            target = dep.get("mod_identifier")
            if isinstance(target, str) and not fits(target, dep.get("version_range")):
                cut = True
                if dep.get("conflict"):
                    continue
                dep = {**dep, "version_range": ""}
            dependencies.append(dep)
        mc_versions = plugin.mc_versions
        if not all([fits(None, entry) for entry in mc_versions]):
            cut = True
            mc_versions = []
        if cut:
            changed += 1
            plugin = replace(plugin, dependencies=dependencies, mc_versions=mc_versions)
        bounded.append(plugin)
    if changed:
        _LOG.warning(
            "server %s: the version ranges of its plugins take more than %d "
            "characters; those of %d plugins are not all compared",
            plugins[0].server_id.value,
            MAX_SERVER_RANGE_CHARS,
            changed,
        )
    return bounded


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


def _one_is_in(
    versions: tuple[str, ...] | None, ranges: tuple[str, ...], loader: str
) -> bool:
    """Whether one of ``versions`` is in all of ``ranges``; an unknown one is."""

    return versions is None or any(
        all(version_satisfies(version, text, loader) for text in ranges)
        for version in versions
    )


@dataclass(frozen=True)
class ProvidedSet:
    """What a server's installed plugins provide, in both dependency namespaces."""

    versions: dict[str, tuple[str, ...] | None]
    """Every manifest id a plugin provides, mapped to the versions it is provided at.

    A plugin provides its own ``mod_identifier`` and each id in its ``provides``
    list, at the versions its ``provided_versions`` entry lists.
    An id several copies provide, a library nested in several jars say, keeps
    every copy's version. One that a mod of an enabled plugin holds has the versions of
    that mod alone (:func:`_held_ids`). It maps to ``None`` when its version is unknown
    (:func:`add_copy`). A plugin with no parsed ``mod_identifier`` (no recognized
    manifest) provides nothing."""
    project_ids: frozenset[str]
    """Every catalog ``source_project_id`` in the installed set."""
    enabled_versions: dict[str, tuple[str, ...] | None]
    """The same for the enabled plugins alone.

    A disabled plugin's jar is ``<name>.jar.disabled``, which the loader does not
    load, so an id only disabled plugins provide is installed but not loaded."""
    enabled_project_ids: frozenset[str]
    """The ids in ``project_ids`` that an enabled plugin has."""
    held_by: dict[str, frozenset[PluginId]]
    """The enabled plugins that hold each held id (:func:`_held_ids`)."""
    disabled_by_id: dict[str, dict[str, tuple[str, ...] | None]]
    """For each id in ``versions`` a disabled plugin provides, the display names
    of the disabled plugins that provide it, the ones to enable, each with the
    versions it provides, as ``versions`` has them."""
    disabled_by_project: dict[str, tuple[str, ...]]
    """The same, for each id in ``project_ids`` a disabled plugin has."""

    def satisfies(
        self,
        mod_id: str,
        ranges: Iterable[str],
        loader: str,
        *,
        enabled: bool = False,
    ) -> bool:
        """Whether one copy of ``mod_id`` the set provides is in all of ``ranges``.

        With ``enabled``, only an enabled plugin's copy counts.

        ``loader`` is the range dialect (:func:`version_satisfies`). Fabric Loader
        loads one copy of an id, any one that all the requirements on it accept. An
        unknown version satisfies any range: what cannot be evaluated is not a finding.
        """

        provided = self.enabled_versions if enabled else self.versions
        if mod_id not in provided:
            return False
        return _one_is_in(provided[mod_id], tuple(ranges), loader)

    def disabled_in(
        self, mod_id: str, ranges: Iterable[str], loader: str
    ) -> tuple[str, ...]:
        """The display names of the disabled plugins with a copy of ``mod_id`` in all
        of ``ranges``."""

        required = tuple(ranges)
        return tuple(
            name
            for name, versions in self.disabled_by_id.get(mod_id, {}).items()
            if _one_is_in(versions, required, loader)
        )

    def met_breaks(
        self,
        mod_id: str,
        break_ranges: Iterable[str],
        ranges: Iterable[str],
        loader: str,
    ) -> list[str]:
        """Those of the ``breaks`` on ``mod_id``, over ``break_ranges``, that conflict.

        Fabric Loader loads one copy of ``mod_id``: one in all of ``ranges``, which the
        requirements on it accept, and in no ``breaks``. A ``breaks`` conflicts when all
        the copies that the requirements accept are in its range. When each is in one,
        but no ``breaks`` has them all, those that have any conflict. Where no copy is
        in all of ``ranges``, every copy counts.

        An unknown version cannot be placed inside a range, nor any version inside a
        range longer than ``MAX_RANGE_CHARS``, which :func:`version_satisfies` reads as
        any. So then only a break on every version (an empty or ``*`` range) is a
        conflict.
        """

        if mod_id not in self.versions:
            return []
        on_all = [text for text in break_ranges if text.strip() in ("", "*")]
        versions = self.versions[mod_id]
        if versions is None:
            return on_all
        required = tuple(ranges)
        usable = {
            version
            for version in versions
            if all(version_satisfies(version, text, loader) for text in required)
        } or set(versions)
        inside = {
            text: {v for v in usable if version_satisfies(v, text, loader)}
            for text in break_ranges
            if len(text) <= MAX_RANGE_CHARS or text in on_all
        }
        met = [text for text, copies in inside.items() if copies == usable]
        if not met and set().union(*inside.values()) == usable:
            return [text for text, copies in inside.items() if copies]
        return met

    def has_project(
        self, project_id: str, slug: str | None, *, enabled: bool = False
    ) -> bool:
        """Whether a catalog dependency on ``project_id`` (``slug``) is present.

        Present by its project id, or when its ``slug`` is a manifest id the set
        provides. A project whose slug differs from its mod id is
        found by its project id only. With ``enabled``, only an enabled plugin
        counts.
        """

        if enabled:
            return project_id in self.enabled_project_ids or (
                slug is not None and slug in self.enabled_versions
            )
        return project_id in self.project_ids or (
            slug is not None and slug in self.versions
        )

    def disabled_providers(
        self, key: str, slugs: Iterable[str] = ()
    ) -> tuple[str, ...]:
        """The display names of the disabled plugins that provide ``key``.

        ``key`` is a catalog project id, found also as a manifest id and by any
        of its ``slugs``, as :func:`provides_dependency` finds it.
        """

        names = [
            *self.disabled_by_id.get(key, ()),
            *self.disabled_by_project.get(key, ()),
            *(name for slug in slugs for name in self.disabled_by_id.get(slug, ())),
        ]
        return tuple(dict.fromkeys(names))


def server_side(plugins: list[ServerPlugin]) -> list[ServerPlugin]:
    """The plugins whose side is not ``client``: those with a file on the server.

    Each as it meets a dependency there (:func:`_as_matched`).
    """

    return _as_matched([p for p in plugins if p.side != "client"], "client")


def player_side(plugins: list[ServerPlugin]) -> list[ServerPlugin]:
    """The plugins whose side is not ``server``: those the client modpack carries.

    Each as it meets a dependency there (:func:`_as_matched`).
    """

    return _as_matched([p for p in plugins if p.side != "server"], "server")


def loads_on_server(plugin: ServerPlugin) -> bool:
    """Whether the loader loads the plugin on the server, once it is enabled.

    It skips a jar whose own ``environment`` (``mod_sides``) is another one.
    """

    return "client" not in (plugin.side, _jar_side(plugin))


def loads_for_players(plugin: ServerPlugin) -> bool:
    """The same as :func:`loads_on_server`, for a player's machine."""

    return "server" not in (plugin.side, _jar_side(plugin))


def _jar_side(plugin: ServerPlugin) -> PluginSide:
    return (plugin.mod_sides or {}).get(plugin.mod_identifier or "", "both")


def _as_read(plugin: ServerPlugin, skipped_side: PluginSide) -> ServerPlugin:
    """``plugin`` without the mods in its jar that are for ``skipped_side`` only.

    Where the loader skips those, it reads neither what they declare nor the jars nested
    in them. An id that another mod in the jar declares stays, at that mod's versions,
    and one that another mod has as its own stays at every version.
    When it is not known what the mods declare, every id of the nested ones stays.
    """

    sides = plugin.mod_sides or {}
    skipped = {pid for pid, side in sides.items() if side == skipped_side}
    if plugin.mod_identifier in skipped:
        return replace(plugin, provides=[], aliases={})
    aliases = plugin.aliases
    if not skipped or aliases is None:
        return plugin
    known = plugin.provided_versions
    versions = dict(known)
    gone: set[str] = set()
    for pid in skipped.union(*(aliases.get(mod_id, ()) for mod_id in skipped)):
        if pid in sides and pid not in skipped:
            continue
        others = [m for m, ids in aliases.items() if pid in ids and m not in skipped]
        left = {version for mod_id in others for version in known.get(mod_id, ())}
        versions[pid] = [version for version in known.get(pid, ()) if version in left]
        if not others:
            gone.add(pid)
    return replace(
        plugin,
        provides=[pid for pid in plugin.provides if pid not in gone],
        aliases={pid: ids for pid, ids in aliases.items() if pid not in skipped},
        provided_versions=versions,
    )


def _as_matched(
    plugins: list[ServerPlugin], skipped_side: PluginSide
) -> list[ServerPlugin]:
    """``plugins`` in one place, where the loader skips the mods for ``skipped_side``.

    A dependency still matches a skipped mod by its own id and version, unless a mod
    that the loader reads has that id. A jar whose ``mod_sides`` are not known may be
    skipped itself, so none of its ids is sure to be there. One whose ``aliases`` are
    not known may have its other ids from a skipped mod only, so just its own id is.
    """

    read = [_as_read(plugin, skipped_side) for plugin in plugins]
    ids = {
        pid
        for plugin in read
        if plugin.enabled
        and plugin.mod_sides is not None
        and _jar_side(plugin) != skipped_side
        for pid in (
            plugin.mod_identifier,
            *(plugin.provides if plugin.aliases is not None else ()),
        )
    }
    matched: list[ServerPlugin] = []
    for plugin, there in zip(plugins, read, strict=True):
        if _jar_side(plugin) == skipped_side:
            if plugin.mod_identifier in ids:
                there = replace(there, mod_identifier=None)
        elif there is not plugin:
            alone = [
                pid
                for pid, side in (plugin.mod_sides or {}).items()
                if side == skipped_side and pid not in ids
            ]
            there = replace(
                there,
                provides=[*there.provides, *alone],
                provided_versions={
                    **there.provided_versions,
                    **{pid: plugin.provided_versions.get(pid, []) for pid in alone},
                },
            )
        matched.append(there)
    return matched


def loaded_together(
    plugins: list[ServerPlugin],
) -> tuple[list[ServerPlugin], list[ServerPlugin]]:
    """The plugins that load on the server, and those that load on a player's machine.

    Two plugins conflict only where both load. A disabled plugin loads on neither, a
    ``client`` plugin not on the server, and a ``server`` plugin on no player's machine.
    Nor does a mod load where its own ``environment`` excludes it (:func:`_as_read`).
    """

    enabled = [plugin for plugin in plugins if plugin.enabled]
    return (
        [_as_read(p, "client") for p in enabled if loads_on_server(p)],
        [_as_read(p, "server") for p in enabled if loads_for_players(p)],
    )


def provided_together(plugins: list[ServerPlugin]) -> tuple[ProvidedSet, ProvidedSet]:
    """What the plugins of each place in :func:`loaded_together` provide there.

    The loader may skip a jar whose ``mod_sides`` are not known. So for an id that only
    such jars have, every copy counts, the skipped ones too.
    """

    def there(files: list[ServerPlugin], loaded: list[ServerPlugin]) -> ProvidedSet:
        provided = provided_set(loaded)
        unsure: set[str] = set()
        sure: set[str] = set()
        for plugin in loaded:
            own = plugin.mod_identifier or ""
            if plugin.mod_sides is None:
                unsure.update((own, *plugin.provides))
            else:
                sure.update((own, *(plugin.aliases or {}).get(own, ())))
        if unsure <= sure or not any(plugin.mod_sides for plugin in files):
            return provided
        every = provided_set([replace(plugin, aliases=None) for plugin in files])
        copies = {pid: every.versions[pid] for pid in unsure - sure if pid}
        return replace(provided, versions={**provided.versions, **copies})

    enabled = [plugin for plugin in plugins if plugin.enabled]
    on_server, on_player = loaded_together(plugins)
    return (
        there([plugin for plugin in enabled if plugin.side != "client"], on_server),
        there([plugin for plugin in enabled if plugin.side != "server"], on_player),
    )


def _held_ids(
    enabled: list[ServerPlugin],
) -> dict[str, list[tuple[ServerPlugin, str]]]:
    """The mod ids of which the loader loads no separate copy, among ``enabled``.

    Fabric Loader loads one copy of each top-level mod, the jar itself or one nested in
    another jar, and beside it no other copy of an id that it declares (``aliases``). So
    an id is held when every copy of a top-level mod declares it, and it is there at the
    versions of those copies: each plugin that has one, with the id of the mod. When it
    is not known what one of them declares, or another mod could stand in for the
    top-level one, nothing is held.
    """

    owners = {plugin.mod_identifier for plugin in enabled if plugin.aliases} - {None}
    copies: dict[str, list[ServerPlugin]] = {}
    for plugin in enabled:
        for pid in {plugin.mod_identifier, *plugin.provides} & owners:
            if pid is not None:
                copies.setdefault(pid, []).append(plugin)
    held: dict[str, list[tuple[ServerPlugin, str]]] = {}
    for mod_id, plugins in copies.items():
        for pid in set.intersection(*(_declared(p, mod_id) for p in plugins)):
            held.setdefault(pid, []).extend((plugin, mod_id) for plugin in plugins)
    return held


def _declared(plugin: ServerPlugin, mod_id: str) -> set[str]:
    """The ids that the plugin's copy of ``mod_id`` declares for certain.

    None when they are not known, or when another mod in the jar declares ``mod_id``.
    """

    aliases = plugin.aliases or {}
    if any(mod_id in ids for other, ids in aliases.items() if other != mod_id):
        return set()
    return set(aliases.get(mod_id, ()))


def _once_enabled(
    plugins: list[ServerPlugin], pid: str, holders: list[tuple[ServerPlugin, str]]
) -> list[tuple[ServerPlugin, list[tuple[ServerPlugin, str]]]]:
    """The disabled plugins that change which copies of the held id ``pid`` can load.

    Only a plugin that has another copy of a mod that holds the id does. It comes with
    the copies that count once it is enabled, each a plugin and the id whose version it
    has: that mod's in the plugin itself, when it declares the id too. Otherwise the id
    is then not held, and every plugin's copy of it counts.
    """

    mod_ids = {mod_id for _, mod_id in holders}
    every = [(p, pid) for p in plugins if pid in (p.mod_identifier, *p.provides)]
    found: list[tuple[ServerPlugin, list[tuple[ServerPlugin, str]]]] = []
    for plugin in plugins:
        brought = mod_ids.intersection((plugin.mod_identifier, *plugin.provides))
        if plugin.enabled or not brought:
            continue
        kept = all(pid in _declared(plugin, mod_id) for mod_id in brought)
        own = [(plugin, mod_id) for mod_id in sorted(brought)]
        found.append((plugin, own if kept else every))
    return found


def provided_set(plugins: list[ServerPlugin]) -> ProvidedSet:
    """The ids and project ids ``plugins`` provide (see :class:`ProvidedSet`)."""

    held = _held_ids([plugin for plugin in plugins if plugin.enabled])
    versions: dict[str, dict[str, None] | None] = {}
    enabled_versions: dict[str, dict[str, None] | None] = {}
    disabled_by_id: dict[str, dict[str, dict[str, None] | None]] = {}
    disabled_by_project: dict[str, dict[str, None]] = {}
    for plugin in plugins:
        if not plugin.enabled and plugin.source_project_id is not None:
            disabled_by_project.setdefault(plugin.source_project_id, {})[
                plugin.display_name
            ] = None
        if not plugin.mod_identifier:
            continue
        for pid in (plugin.mod_identifier, *plugin.provides):
            if pid in held:
                continue
            copy = plugin.provided_versions.get(pid)
            add_copy(versions, pid, copy)
            if plugin.enabled:
                add_copy(enabled_versions, pid, copy)
            else:
                by_name = disabled_by_id.setdefault(pid, {})
                add_copy(by_name, plugin.display_name, copy)
    for pid, holders in held.items():
        for plugin, mod_id in holders:
            copy = plugin.provided_versions.get(mod_id)
            add_copy(versions, pid, copy)
            add_copy(enabled_versions, pid, copy)
        for plugin, copies in _once_enabled(plugins, pid, holders):
            for other, mod_id in copies:
                copy = other.provided_versions.get(mod_id)
                add_copy(versions, pid, copy)
                # Enabling the plugin alone does not load another disabled one.
                if other.enabled or other is plugin:
                    by_name = disabled_by_id.setdefault(pid, {})
                    add_copy(by_name, plugin.display_name, copy)
    return ProvidedSet(
        versions=_as_tuples(versions),
        project_ids=frozenset(
            p.source_project_id for p in plugins if p.source_project_id is not None
        ),
        enabled_versions=_as_tuples(enabled_versions),
        enabled_project_ids=frozenset(
            p.source_project_id
            for p in plugins
            if p.source_project_id is not None and p.enabled
        ),
        held_by={
            pid: frozenset(
                plugin.id
                for plugin, mod_id in holders
                if plugin.mod_identifier == mod_id
            )
            for pid, holders in held.items()
        },
        disabled_by_id={
            key: _as_tuples(by_name) for key, by_name in disabled_by_id.items()
        },
        disabled_by_project={
            key: tuple(names) for key, names in disabled_by_project.items()
        },
    )


def _as_tuples(
    versions: dict[str, dict[str, None] | None],
) -> dict[str, tuple[str, ...] | None]:
    """What :func:`add_copy` collected, with each id's versions as a tuple."""

    return {
        key: None if known is None else tuple(known) for key, known in versions.items()
    }


def catalog_dep_slugs(plugins: list[ServerPlugin]) -> dict[str, tuple[str, ...]]:
    """Every slug the plugins' required catalog deps store, per project id.

    A dep's slug is captured at ingest, and is ``None`` when the lookup failed
    then, so one plugin may store a project's slug where another stored none.
    The validator and the resolver match a project by all of them
    (:func:`has_catalog_project`), so they agree whichever plugin stored it.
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
    provides: a jar uploaded by hand may declare a project's id as its mod id.
    A manifest dependency is looked up among the manifest ids alone, not here.
    With ``enabled``, only an enabled plugin counts.
    """

    ids = provided.enabled_versions if enabled else provided.versions
    return key in ids or has_catalog_project(provided, key, slugs, enabled=enabled)
