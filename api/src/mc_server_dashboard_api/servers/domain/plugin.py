"""Entity and value objects for server plugin/mod content management.

A :class:`ServerPlugin` is the metadata of a plugin or mod jar installed in a
server's content directory (``mods/`` for Fabric/Forge/NeoForge, ``plugins/`` for
Paper).
The jar bytes live behind the :class:`FileStore` seam; this entity only indexes
them. The shape mirrors the ``server_plugin`` table (DATABASE.md Section 7).

Plugins live inside the servers context: they share the ``Server`` aggregate,
the ``(community_id, server_id)`` scope, the at-rest state policy, and the
FileStore seam, so a separate context would only re-import all of that across
a boundary.
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field, fields, replace
from pathlib import PurePosixPath
from typing import Any, Literal, cast

from mc_server_dashboard_api.servers.domain.errors import (
    UnsupportedPluginServerTypeError,
)
from mc_server_dashboard_api.servers.domain.upload_filename import (
    MAX_FILENAME_BYTES,
    is_refused_filename_character,
    is_valid_upload_filename,
)
from mc_server_dashboard_api.servers.domain.value_objects import ServerId, ServerType


def sanitize_plugin_filename(filename: str) -> str:
    """Reduce ``filename`` to a safe basename, stripping path components.

    Prevents zip-slip: a filename like ``a\\..\\..\\evil.jar``
    is reduced to ``evil.jar``. Each character the basename still carries that no
    uploaded file's name may carry (a control character, a line or paragraph
    separator, a lone surrogate or a noncharacter) is then replaced with ``_``:
    a catalog's file name never went through the upload
    rule. Raises :class:`ValueError` for filenames that are empty or ``..`` after
    sanitization.
    """

    base = PurePosixPath(filename.replace("\\", "/")).name
    safe = "".join("_" if is_refused_filename_character(c) else c for c in base)
    if not safe or safe == "..":
        raise ValueError(f"unsafe plugin filename: {filename!r}")
    return safe


# The longest name a plugin's jar may carry, in UTF-8 bytes.
# Disabling the plugin renames its file ``<name>.disabled`` (:func:`working_set_path`),
# and that name must still fit the filesystem's ``NAME_MAX`` of 255 bytes.
MAX_PLUGIN_FILENAME_BYTES = MAX_FILENAME_BYTES - len(".disabled")


def is_valid_plugin_filename(filename: str) -> bool:
    """Whether ``filename`` can name a plugin's jar.

    The upload rule (:func:`.upload_filename.is_valid_upload_filename`), with room
    left for the ``.disabled`` suffix: at most :data:`MAX_PLUGIN_FILENAME_BYTES`.
    """

    return (
        is_valid_upload_filename(filename)
        and len(filename.encode("utf-8")) <= MAX_PLUGIN_FILENAME_BYTES
    )


# Where a mod/plugin is needed: ``server`` only, ``client`` only, or ``both``.
# ``both`` is the safe default -- a ``both`` jar is present
# everywhere -- so it is used whenever the side cannot be detected.
PluginSide = Literal["server", "client", "both"]


@dataclass(frozen=True)
class PluginId:
    """The identity of a :class:`ServerPlugin` (a UUID primary key)."""

    value: uuid.UUID

    @classmethod
    def new(cls) -> PluginId:
        """Generate a fresh, random plugin id."""

        return cls(uuid.uuid4())


class LoaderType(enum.Enum):
    """The loader family the content targets (mod loader vs plugin API)."""

    MOD = "mod"
    PLUGIN = "plugin"


class PluginSource(enum.Enum):
    """How the plugin was obtained."""

    LOCAL = "local"
    MODRINTH = "modrinth"
    # GeyserMC's own download API: the only publisher of the
    # Floodgate-Spigot build, which Modrinth does not carry for Paper.
    GEYSER = "geyser"
    # Provenance lost and unrecoverable: a jar re-ingested at
    # backup restore whose catalog origin no checksum match could recover. Kept
    # distinct from LOCAL so the system marks the loss honestly instead of
    # asserting a manual upload; like LOCAL it is not catalog-update-checkable.
    UNKNOWN = "unknown"


# Sources whose "latest" is resolvable through the catalog seam, so an installed
# plugin from one supports an in-place update check: the routing
# catalog re-resolves its project's latest version at check time. A LOCAL upload
# has no upstream, so it is never update-checkable.
CATALOG_SOURCES = frozenset({PluginSource.MODRINTH, PluginSource.GEYSER})


@dataclass
class ServerPlugin:
    """Row of the ``server_plugin`` table (DATABASE.md Section 7).

    ``rel_path`` is the relative path within the working set (e.g.
    ``mods/fabric-api.jar``). ``source_project_id`` / ``source_version_id``
    carry the catalog provenance when present; ``checksum_sha512`` is the SHA-512 of the
    jar bytes at install time. ``sha256`` is the content address of the jar in the
    content-addressed cache: identical content shares one cached blob keyed by this
    hash. ``enabled`` tracks the ``.disabled``-suffix rename convention: a disabled
    plugin's ``rel_path`` ends with ``.disabled``.

    ``mod_identifier`` / ``provides`` / ``dependencies`` / ``mc_versions`` carry
    the jar manifest metadata parsed at ingest: the uniform
    dependency source for both local uploads and Modrinth installs.
    ``mod_identifier`` is the manifest's declared id (``None`` when the jar
    carried no recognized manifest); ``provides`` are the other ids the jar
    satisfies: its aliases, the mods nested in a Fabric jar, and a
    ``plugin.yml``'s ``provides``, or a Forge/NeoForge
    descriptor's ``[[mods]]`` entries after the first, whose
    dependencies are stored with the first's; ``dependencies`` use the shape
    ``[{"mod_identifier", "version_range", "required", "conflict"}]``;
    ``mc_versions`` are the declared compatible Minecraft versions. The plugin-set
    validator reads these to surface missing required deps, conflicts, and MC-version
    mismatch.

    ``aliases`` maps a mod in a Fabric or Quilt jar, the jar's own or a nested one, to
    the ids in ``provides`` that its descriptor declares; a mod that declares none is
    left out. The loader loads no separate copy of an id that a loaded mod declares.
    ``None`` is not known: another loader's jar, or a row written before the field.

    ``provided_versions`` maps ``mod_identifier`` and each id in
    ``provides`` to the versions declared for it, parsed at ingest: the jar's,
    and that of each nested mod that also provides it, each listed once.
    A dependency's version range is compared with them.
    ``version_number`` is the catalog's label for the version and is not
    compared: it can differ from the jar's own (``v5.4.113-fabric`` for
    ``5.4.113``), and a local upload has none. An id with no entry has an
    unknown version (a copy declared none, or the row was written before the
    field), and an unknown version is never a finding.

    ``side`` is where the content is needed -- ``server``,
    ``client``, or ``both`` -- auto-detected at ingest and manually overridable.
    It governs working-set presence: only a jar with side in {``server``,
    ``both``} deploys to the running server (see :func:`working_set_present`); a
    ``client``-only jar is tracked and cached but never placed in the working set.

    ``mod_sides`` maps each mod in a Fabric jar, its own and the nested ones, to the
    side that its ``environment`` names, and is empty when all are for both. ``side``
    can differ from the jar's: Modrinth or a user sets it. The loader skips a mod
    outside its environment, with what it nests. ``None`` is not known: another loader's
    jar, or a row written before the field.

    ``catalog_dependencies`` are the **required** and **incompatible** Modrinth
    catalog dependencies of a Modrinth-sourced plugin, captured at ingest from the
    selected version's ``dependencies``. Keyed by ``project_id`` (a different
    namespace from the manifest ``mod_identifier`` deps), they use the shape
    ``[{"project_id", "required", "slug", "title"}]``, with ``"incompatible"`` in
    place of ``"required"`` for an incompatible one -- the ``slug`` / ``title``
    carried so a human label needs no extra Modrinth round-trip. Many mods (e.g.
    Roughly Enough Items) declare deps only in Modrinth metadata, not the jar
    manifest, so validation/resolution also evaluate these (by ``project_id``)
    for Modrinth plugins. A local upload leaves this empty.

    ``manifest_parser`` names the parser that read the manifest fields from the jar
    (``manifest_parser_digest.py``). ``None`` is not known: a row written before the
    field, or fields an export carried.

    ``previous`` is set while a committed change still owes its step on the jar's file:
    what :func:`before_change` gives of the row as it was. ``None`` owes nothing.
    """

    id: PluginId
    server_id: ServerId
    rel_path: str
    filename: str
    display_name: str
    description: str | None
    loader_type: LoaderType
    source: PluginSource
    source_project_id: str | None
    source_version_id: str | None
    version_number: str | None
    checksum_sha512: str | None
    sha256: str | None
    size_bytes: int | None
    enabled: bool
    installed_by: uuid.UUID | None
    created_at: dt.datetime
    updated_at: dt.datetime
    mod_identifier: str | None = None
    provides: list[str] = field(default_factory=list)
    aliases: dict[str, list[str]] | None = None
    provided_versions: dict[str, list[str]] = field(default_factory=dict)
    dependencies: list[dict[str, object]] = field(default_factory=list)
    mc_versions: list[str] = field(default_factory=list)
    side: PluginSide = "both"
    mod_sides: dict[str, PluginSide] | None = None
    catalog_dependencies: list[dict[str, object]] = field(default_factory=list)
    manifest_parser: str | None = None
    previous: dict[str, object] | None = None


def before_change(plugin: ServerPlugin, old: ServerPlugin | None) -> dict[str, object]:
    """The ``previous`` of ``plugin``, whose row was ``old``, ``None`` for an install.

    JSON: ``{"row": ...}`` with ``null``, or the old values of the fields that differ.
    """

    if old is None:
        return {"row": None}
    row = {
        name: getattr(old, name)
        for name in (f.name for f in fields(ServerPlugin) if f.name != "previous")
        if getattr(old, name) != getattr(plugin, name)
    }
    if "updated_at" in row:
        row["updated_at"] = old.updated_at.isoformat()
    return {"row": row}


def row_before_change(plugin: ServerPlugin) -> ServerPlugin | None:
    """The row as it was before the change ``plugin`` still owes, ``None`` for an
    install. The inverse of :func:`before_change`."""

    if plugin.previous is None:
        raise ValueError("the plugin owes no change")
    row = cast("dict[str, Any] | None", plugin.previous["row"])
    if row is None:
        return None
    if "updated_at" in row:
        row = {**row, "updated_at": dt.datetime.fromisoformat(row["updated_at"])}
    return replace(plugin, **row, previous=None)


# Geyser detection: installing Geyser as a normal plugin IS the
# Bedrock enablement switch, so ingest recognizes it by the identity the jar
# declares. The manifest id parsed at ingest is the primary signal, compared
# case-insensitively. ``_GEYSER_MOD_IDENTIFIERS`` holds the GeyserMC build's
# manifest id on each loader this deployment installs -- ``geyser-spigot`` (Paper
# ``plugin.yml`` ``name``), ``geyser-fabric`` (Fabric ``fabric.mod.json`` ``id``),
# and ``geyser_neoforge`` (NeoForge ``neoforge.mods.toml`` ``modId``, which the
# ``forge`` server type's parser reads too). GeyserMC ships no MinecraftForge build, so
# there is no ``geyser_forge`` id.
_GEYSER_MOD_IDENTIFIERS = frozenset(
    {"geyser-spigot", "geyser-fabric", "geyser_neoforge"}
)
# Secondary signal for catalog installs whose jar carried no readable manifest:
# the Modrinth Geyser project (https://modrinth.com/plugin/geyser). A catalog
# install stores the project's immutable id; an older row can hold the slug, so both are
# listed. This signal does not depend on the loader, as the tunnel and port machinery
# does not (BEDROCK.md Section 1).
_GEYSER_MODRINTH_PROJECT_IDS = frozenset({"wKkoqHrH", "geyser"})


def is_geyser_plugin(plugin: ServerPlugin) -> bool:
    """Whether ``plugin`` is the Geyser Bedrock translator.

    Geyser presence drives the server's ``bedrock_port`` lifecycle: a copy the server
    loads (:func:`has_enabled_geyser`) allocates it, and it is released once no copy
    is left, on an uninstall or a backup restore.
    Floodgate is the expected companion but is NOT the detection key: Geyser owns the
    UDP listener.

    Detection is loader-agnostic (see the module constants above) and trusts the
    jar's declared identity; a locally-uploaded jar can therefore self-allocate a
    Bedrock port -- accepted, see BEDROCK.md Section 4 "Detection trusts
    jar-declared identity".
    """

    identifier = (plugin.mod_identifier or "").lower()
    if identifier in _GEYSER_MOD_IDENTIFIERS:
        return True
    return plugin.source_project_id in _GEYSER_MODRINTH_PROJECT_IDS


def has_enabled_geyser(plugins: Iterable[ServerPlugin]) -> bool:
    """Whether ``plugins`` contains at least one Geyser copy the server loads: an
    enabled one whose side is not ``client`` (:func:`working_set_present`).

    With the deployment's Bedrock gate on, this decides whether a server is
    Bedrock-joinable, for the port allocation, the ``ServerResponse``
    ``bedrock_address``/``bedrock_port`` and the tunnel open
    (``BedrockTunnelSyncer``) alike. Any other copy does not listen on its RakNet
    port.
    """

    return any(
        is_geyser_plugin(p) and working_set_present(enabled=p.enabled, side=p.side)
        for p in plugins
    )


def working_set_present(*, enabled: bool, side: PluginSide) -> bool:
    """Whether a plugin's jar belongs in the running server's working set.

    The observable deployment contract: the working set holds
    exactly the **enabled** jars whose side is server-relevant (``server`` or
    ``both``). A ``client``-only jar is tracked and cached but never deployed; a
    disabled jar is not running either (its working-set file is removed / suffixed
    ``.disabled``).
    """

    return enabled and side != "client"


# What a disable appends to a jar's name (:func:`working_set_path`).
_DISABLED_SUFFIX = ".disabled"


def working_set_path(*, clean_path: str, enabled: bool, side: PluginSide) -> str | None:
    """The working-set path a plugin's jar should occupy.

    The desired on-disk state derived from ``(enabled, side)``, given the
    suffix-free ``clean_path`` (e.g. ``mods/<name>.jar``):

    * ``side == "client"`` -> no working-set file (ever); ``None``.
    * server/both + enabled  -> the clean path.
    * server/both + disabled -> the ``.disabled`` path.

    Use cases reconcile the on-disk file to this single source of truth so the
    recorded ``rel_path`` and the actual file never drift (the ``.disabled``
    state-machine invariant).
    """

    if not working_set_present(enabled=True, side=side):
        return None
    return clean_path if enabled else f"{clean_path}{_DISABLED_SUFFIX}"


def strip_disabled_suffix(path: str) -> str:
    """``path`` less a trailing ``.disabled``, in any case.

    A restore and the Files guard take a disabled jar's suffix in any case, so
    every reader of the suffix strips it so; :func:`working_set_path` writes it in
    lowercase.
    """

    if path[-len(_DISABLED_SUFFIX) :].lower() == _DISABLED_SUFFIX:
        return path[: -len(_DISABLED_SUFFIX)]
    return path


def current_working_set_path(plugin: ServerPlugin) -> str | None:
    """The working-set path a plugin's jar occupies now.

    :func:`working_set_path` of the row's recorded state, except that a row whose
    ``rel_path`` carries the ``.disabled`` suffix names its file as it is: a
    restore keeps the suffix in the case it found it.
    """

    clean_path = strip_disabled_suffix(plugin.rel_path)
    path = working_set_path(
        clean_path=clean_path, enabled=plugin.enabled, side=plugin.side
    )
    if path is not None and clean_path != plugin.rel_path:
        return plugin.rel_path
    return path


def content_dir_for_server_type(server_type: ServerType) -> str:
    """Return the content directory name for ``server_type``.

    Fabric, Forge and NeoForge use ``mods/``; Paper uses ``plugins/``. Vanilla
    does not support managed content and raises
    :class:`UnsupportedPluginServerTypeError`.
    """

    if server_type in (ServerType.FABRIC, ServerType.FORGE, ServerType.NEOFORGE):
        return "mods"
    if server_type is ServerType.PAPER:
        return "plugins"
    raise UnsupportedPluginServerTypeError(server_type.value)


def loader_type_for_server_type(server_type: ServerType) -> LoaderType:
    """Return the :class:`LoaderType` for ``server_type``.

    Same mapping as :func:`content_dir_for_server_type`: Fabric/Forge/NeoForge
    are mods, Paper is plugins. Vanilla raises.
    """

    if server_type in (ServerType.FABRIC, ServerType.FORGE, ServerType.NEOFORGE):
        return LoaderType.MOD
    if server_type is ServerType.PAPER:
        return LoaderType.PLUGIN
    raise UnsupportedPluginServerTypeError(server_type.value)


_MODRINTH_LOADER_MAP: dict[ServerType, str] = {
    ServerType.FABRIC: "fabric",
    ServerType.FORGE: "forge",
    ServerType.NEOFORGE: "neoforge",
    ServerType.PAPER: "paper",
}


def modrinth_loader_for_server_type(server_type: ServerType) -> str:
    """Return the Modrinth ``loader`` facet string for ``server_type``.

    Fabric -> ``"fabric"``, Forge -> ``"forge"``, NeoForge -> ``"neoforge"``,
    Paper -> ``"paper"``. Vanilla raises :class:`UnsupportedPluginServerTypeError`.
    """

    loader = _MODRINTH_LOADER_MAP.get(server_type)
    if loader is None:
        raise UnsupportedPluginServerTypeError(server_type.value)
    return loader
