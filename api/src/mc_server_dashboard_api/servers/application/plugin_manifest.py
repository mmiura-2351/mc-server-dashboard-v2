"""Parse a jar's embedded manifest into structured metadata.

A plugin/mod ``.jar`` is a zip that carries a loader-specific descriptor at a
known path. This module reads that descriptor and returns a uniform
:class:`ParsedManifest`, for local uploads and catalog installs alike. It is pure
parsing: no storage, no DB, no network.

The caller tells the parser which loader family to look for, which it knows from
the server's ``ServerType``. Manifest files per family:

============  ==============================  ==========================
Family        File                            Format
============  ==============================  ==========================
fabric        ``fabric.mod.json``             JSON (root)
fabric        ``quilt.mod.json``              JSON (``quilt_loader.*``)
forge         ``META-INF/mods.toml``          TOML
forge         ``META-INF/neoforge.mods.toml`` TOML
neoforge      ``META-INF/mods.toml``          TOML
neoforge      ``META-INF/neoforge.mods.toml`` TOML
paper         ``paper-plugin.yml`` / ``plugin.yml``  YAML subset
============  ==============================  ==========================

(A ``fabric`` server runs Fabric or Quilt mods; a ``forge`` server runs Forge or
NeoForge mods, so each family tries both of its descriptors. A ``neoforge``
server reads ``mods.toml`` too, which NeoForge's mods for Minecraft 1.20.2 to
1.20.4 ship.)

The ids a jar provides beyond its own are read from three places: the mods nested
in a Fabric jar, which its ``fabric.mod.json`` lists under ``jars`` and each of
which carries a ``fabric.mod.json`` of its own, at every level; a ``plugin.yml``'s
``provides``; and the ``[[mods]]`` entries of a Forge or NeoForge descriptor after
the first. A Forge or NeoForge jar's nested jars are not read.

Robustness contract:

* Bytes that do not open as a zip, do not read back as one (a damaged,
  encrypted or truncated member, a corrupt directory entry), carry too many
  entries, compress a manifest in a method a JVM does not read (``_JAR_METHODS``)
  or decompress past the size cap raise :class:`InvalidModJarError`.
* A readable zip with no recognized manifest -- or a garbled/identity-less one --
  returns :meth:`ParsedManifest.empty` rather than raising. The install still
  succeeds (the loader is known from the server type); the jar simply carries no
  dependency metadata.
* A TOML manifest that would cost too much to parse is not parsed, and counts as a
  garbled one (:func:`_is_costly_toml`).
* A manifest whose own id is longer than ``_MAX_MOD_ID_CHARS`` is identity-less,
  with a warning that gives the id's length and first characters. The id is never
  cut, since a cut id could name another mod.
* A nested jar that does not read back, or that a cap on nested jars skips
  (``_MAX_NESTED_DEPTH`` and the limits beside it), costs the jar only the mods
  in it: it never raises.
* ``provided_versions`` takes at most ``_MAX_PROVIDED_VERSIONS_BYTES``. The ids
  past it have an unknown version, and stay in ``provides``.
* ``dependencies`` keeps its first ``_MAX_DEPENDENCY_ENTRIES`` entries, in the
  order its parser reads them. The rest are left out, with a warning.
* ``provides``, a dependency's id and range, and ``mc_versions`` are held to the
  caps beside ``_MAX_PROVIDES_BYTES``, with a warning that gives counts, never a
  value (:func:`stored_manifest`).
"""

from __future__ import annotations

import io
import json
import logging
import re
import tomllib
import zipfile
import zlib
from dataclasses import asdict, dataclass, field, replace
from typing import BinaryIO

from mc_server_dashboard_api.servers.application.catalog_deps import (
    MAX_VERSION_CHARS,
    add_copy,
)
from mc_server_dashboard_api.servers.application.manifest_parser_digest import (
    MANIFEST_PARSER,
)
from mc_server_dashboard_api.servers.application.storable import storable
from mc_server_dashboard_api.servers.application.version_range import MAX_RANGE_CHARS
from mc_server_dashboard_api.servers.application.zip_entries import (
    file_faults_kept_apart,
    has_more_entries_than,
)
from mc_server_dashboard_api.servers.domain.errors import InvalidModJarError
from mc_server_dashboard_api.servers.domain.plugin import PluginSide

_LOG = logging.getLogger(__name__)

_MAX_MANIFEST_BYTES = 2 * 1024 * 1024  # 2 MiB (manifests are typically a few KB)
_MAX_ENTRY_COUNT = 50_000
_CHUNK_SIZE = 64 * 1024  # 64 KiB

# The bounds on a TOML manifest, which ``tomllib`` turns into about 200 times its size
# in memory, more for dotted keys (``_is_costly_toml``). At both bounds a parse
# measured 0.3 s and 51 MiB at most.
_MAX_TOML_CHARS = 256 * 1024
_MAX_TOML_KEY_COST = 1024 * 1024

# The compression methods an entry is read in. A JVM's ``java.util.zip`` reads
# only these, so a jar whose descriptor is compressed in another does not load.
# ``zipfile`` inflates a bzip2 or LZMA entry with no limit on one read, which
# can pass the size cap many times over before it is checked, so an entry in
# another method is refused before it is opened.
_JAR_METHODS = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})

# Limits on the jars nested in a Fabric jar, which are read into memory to be
# opened. The most measured is 122 nested jars, 29.3 MB in all, in one real jar and
# four levels in another. The count and the bytes are one budget for the whole tree,
# and all its nested manifests together take at most ``_MAX_MANIFEST_BYTES``, so a
# jar records no more nested ids than one manifest may hold. A nested jar past any
# of them is skipped, and so is one that does not read back: it costs the jar only
# that nested mod, never the install or the jar's own metadata.
_MAX_NESTED_DEPTH = 8
_MAX_NESTED_JARS = 512
_MAX_NESTED_JAR_BYTES = 16 * 1024 * 1024
_MAX_NESTED_TOTAL_BYTES = 64 * 1024 * 1024

# The most ``provided_versions`` may take, measured as ``json.dumps`` writes it. It
# lists a version for each id a jar provides, so within the caps above a small
# crafted jar could list tens of MB. ``json.dumps`` escapes every character past
# ASCII, so the bytes the stored JSON takes in UTF-8 are no more. The most
# measured on real jars is 2.6 KB; 64 KiB leaves 128 bytes for each of
# ``_MAX_NESTED_JARS`` nested mods. The ids past it are left out whole
# (``_within_budget``).
_MAX_PROVIDED_VERSIONS_BYTES = 64 * 1024

# The most dependency entries a jar keeps, of every kind together: required,
# optional, ``breaks`` and incompatible. Validation compares each with every
# version present of the id it names, so they bound what one jar costs it. The
# most measured on real jars is 40. The entries past it, in the order the parser
# reads them, are left out (``capped_dependencies``).
_MAX_DEPENDENCY_ENTRIES = 128

# The most characters a jar's own mod id may hold. Fabric requires its ``id`` to
# match ``^[a-z][a-z0-9-_]{1,63}$`` and Forge its ``modId``
# ``^[a-z][a-z0-9_]{1,63}$``, at most 64 characters, so twice that costs no jar
# either loader accepts. Every plugin list answer carries the id, the
# compatibility checklist repeats it once per finding, and an export holds it
# (``kept_mod_identifier``).
_MAX_MOD_ID_CHARS = 128

# The caps on the other strings a manifest stores. An id in ``provides`` and a
# dependency's id hold at most ``_MAX_MOD_ID_CHARS``, a dependency's range and each
# ``mc_versions`` entry at most ``MAX_RANGE_CHARS``, past which a compare reads one
# as any version. The real jars measured stay below half of each. Each budget is
# measured as ``json.dumps`` writes it, as ``_MAX_PROVIDED_VERSIONS_BYTES`` is
# (``stored_manifest``).
_MAX_PROVIDES_BYTES = 64 * 1024
_MAX_MC_VERSIONS_BYTES = 4 * 1024

# What ``zipfile`` raises when a jar's own bytes do not read back, though it still
# opens as a zip: ``BadZipFile``, ``zlib.error`` for damaged member data,
# ``OSError`` for a seek before the start of the jar's file, ``EOFError`` for
# member data that runs past the end, ``RuntimeError`` for an encrypted member
# (and, as its ``NotImplementedError`` subclass, an unsupported version),
# ``ValueError`` for a corrupt offset or a name flagged UTF-8 that is not
# (``UnicodeDecodeError``), and ``OverflowError`` for a zip64 offset of 2**63 or
# more. The read's own refusals are ``InvalidModJarError`` s, never one of these.
# An uploaded jar is read from the request's spool, and a fault reading that file
# is kept apart from these (``file_faults_kept_apart``): it fails the install,
# rather than install the jar as one with no manifest.
_ZIP_READ_ERRORS: tuple[type[Exception], ...] = (
    zipfile.BadZipFile,
    zlib.error,
    OSError,
    EOFError,
    RuntimeError,
    ValueError,
    OverflowError,
)

# Manifest paths (case-sensitive, matched against the zip entry name).
_FABRIC_MANIFEST = "fabric.mod.json"
_QUILT_MANIFEST = "quilt.mod.json"
_FORGE_MANIFEST = "META-INF/mods.toml"
_NEOFORGE_MANIFEST = "META-INF/neoforge.mods.toml"
_PAPER_MANIFEST = "paper-plugin.yml"
_BUKKIT_MANIFEST = "plugin.yml"
# The jar's own manifest, read on a Forge or NeoForge server for the version a
# Forge or NeoForge descriptor leaves to the jar (``_FORGE_JAR_VERSION``).
_JAR_MANIFEST = "META-INF/MANIFEST.MF"

# Which manifest files each server type's parser reads, in priority order.
_FAMILY_MANIFESTS: dict[str, tuple[str, ...]] = {
    "fabric": (_FABRIC_MANIFEST, _QUILT_MANIFEST),
    "forge": (_NEOFORGE_MANIFEST, _FORGE_MANIFEST),
    "neoforge": (_NEOFORGE_MANIFEST, _FORGE_MANIFEST),
    "paper": (_PAPER_MANIFEST, _BUKKIT_MANIFEST),
}

# Fabric/Quilt ids that are loader/runtime constraints, not real mod deps. Fabric
# Loader carries MixinExtras. ``fabric`` is not one of them: it is an id that Fabric
# API provides.
_FABRIC_RUNTIME_IDS = frozenset({"minecraft", "java", "fabricloader", "mixinextras"})
# Forge/NeoForge dependency ids that are loader/runtime constraints.
_FORGE_RUNTIME_IDS = frozenset({"minecraft", "forge", "neoforge"})

# Forge/NeoForge dependency ``type`` values that mark an incompatibility.
_FORGE_CONFLICT_TYPES = frozenset({"incompatible", "discouraged"})

# The ``version`` a Forge/NeoForge descriptor gives when the build leaves it to the
# jar: FML reads it from the ``Implementation-Version`` of the jar's
# ``MANIFEST.MF``.
_FORGE_JAR_VERSION = "${file.jarVersion}"


@dataclass(frozen=True)
class ParsedManifest:
    """Dependency metadata extracted from a jar manifest.

    ``dependencies`` use the persisted shape ``[{"mod_identifier": str,
    "version_range": str, "required": bool, "conflict": bool}]``. ``conflict``
    flags an entry as an incompatibility (Fabric/Quilt ``breaks``,
    Forge/NeoForge ``incompatible``/``discouraged``) rather than a dependency; it
    defaults ``False`` for ordinary deps. ``mod_identifier`` is ``""`` when no
    usable manifest was found.

    ``side`` is where the content is needed -- detected from the
    Fabric ``environment`` field; Forge/NeoForge and Paper side hints are
    unreliable, so they default to ``both`` (present everywhere).

    ``provides`` are the ids the jar provides beyond its own: the aliases its
    descriptor declares (Fabric/Quilt and ``plugin.yml`` ``provides``), then the
    id and the aliases of each mod nested in a Fabric jar, or the id of each
    Forge/NeoForge ``[[mods]]`` entry after the first, whose
    ``[[dependencies.<id>]]`` join the first's in ``dependencies``.

    ``aliases`` maps a mod in a Fabric or Quilt jar, the jar's own or a nested one, to
    the ids that its descriptor declares, if it declares any. ``None`` is not known:
    another loader's jar, or one whose copies of one mod declare different ids.

    ``mod_sides`` maps each mod in a Fabric jar, its own and the nested ones, to its
    side (:func:`_fabric_side`). It is empty when all are for both, and ``None``, not
    known, for another loader's jar.

    ``provided_versions`` maps the jar's own id and each id in ``provides`` to the
    versions declared for it: Fabric ``version``, Quilt ``quilt_loader.version``,
    the Forge/NeoForge ``[[mods]]`` entry's ``version``, whose
    ``${file.jarVersion}`` is read from the jar's ``Implementation-Version``. A
    nested mod's ids take the version that mod declares, and an id that the jar and
    its nested mods provide more than once lists each copy's version once. An id
    that is not in it has an unknown version: a copy declared none, or left it to a
    manifest attribute the jar does not carry, or declared one past the bounds
    :func:`add_copy` keeps. A Paper plugin's dependencies carry no range, so its
    version is not read.

    ``parser`` is the ``MANIFEST_PARSER`` that read a jar at ingest, and ``None`` for
    any other, such as an export's.
    """

    mod_identifier: str
    provides: list[str] = field(default_factory=list)
    aliases: dict[str, list[str]] | None = None
    mod_sides: dict[str, PluginSide] | None = None
    provided_versions: dict[str, list[str]] = field(default_factory=dict)
    mc_versions: list[str] = field(default_factory=list)
    dependencies: list[dict[str, object]] = field(default_factory=list)
    side: PluginSide = "both"
    parser: str | None = None

    @classmethod
    def empty(cls) -> ParsedManifest:
        """The result for a readable jar with no usable manifest."""

        return cls(mod_identifier="")


def parse_manifest(jar: bytes | BinaryIO, *, server_type: str) -> ParsedManifest:
    """Parse a jar's manifest into :class:`ParsedManifest` for ``server_type``.

    ``jar`` is the jar's bytes, or a binary file holding it, such as an upload's
    spool, which is read where it lies and never whole.
    ``server_type`` selects which loader descriptors to read (``fabric`` ->
    fabric/quilt, ``forge`` and ``neoforge`` -> forge/neoforge, ``paper`` ->
    paper/bukkit). Raises :class:`InvalidModJarError` if the jar is not a
    readable, bounded zip, and the ``OSError`` itself when reading the file
    fails. Returns :meth:`ParsedManifest.empty` if no usable manifest is found.
    """

    manifests = _FAMILY_MANIFESTS.get(server_type)
    if manifests is None:
        return ParsedManifest.empty()

    names: dict[str, str] = {}
    jar_manifest: str | None = None
    nested: list[ParsedManifest] = []
    source = io.BytesIO(jar) if isinstance(jar, bytes) else jar
    with file_faults_kept_apart(source) as archive:
        if not zipfile.is_zipfile(archive):
            raise InvalidModJarError("not a valid jar (zip)")
        # Before the jar is opened, which builds an entry per directory record.
        if has_more_entries_than(archive, _MAX_ENTRY_COUNT):
            raise InvalidModJarError("too many entries")
        try:
            with zipfile.ZipFile(archive) as zf:
                infos = zf.infolist()
                wanted = set(manifests)
                for info in infos:
                    if info.is_dir():
                        continue
                    if info.filename in wanted:
                        names[info.filename] = _read_entry_chunked(zf, info.filename)
                    elif (
                        server_type in ("forge", "neoforge")
                        and info.filename == _JAR_MANIFEST
                    ):
                        jar_manifest = _read_jar_manifest(zf)
                fabric = names.get(_FABRIC_MANIFEST)
                if server_type == "fabric" and fabric is not None:
                    budget = _NestedBudget(
                        jars=_MAX_NESTED_JARS,
                        jar_bytes=_MAX_NESTED_TOTAL_BYTES,
                        manifest_bytes=_MAX_MANIFEST_BYTES,
                    )
                    nested = _nested_mods(zf, fabric, budget, depth=1)
        except _ZIP_READ_ERRORS as exc:
            raise InvalidModJarError("corrupt jar (zip)") from exc

    for manifest_name in manifests:
        raw = names.get(manifest_name)
        if raw is None:
            continue
        result = _PARSERS[manifest_name](raw)
        # An id past its cap leaves the manifest with no identity.
        if result is not None and kept_mod_identifier(result.mod_identifier):
            if server_type in ("forge", "neoforge"):
                result = _with_jar_version(result, jar_manifest)
            elif manifest_name == _FABRIC_MANIFEST:
                result = _with_nested(result, nested)
            return stored_manifest(result)
    return ParsedManifest.empty()


def parse_manifest_at_ingest(jar: bytes | BinaryIO, *, loader: str) -> ParsedManifest:
    """Parse a jar at install time; an unreadable jar gives the empty result.

    So does one whose manifest holds a value that PostgreSQL cannot store
    (:func:`~.storable.storable`): writing it would fail the install, the restore or
    the pass that reads the jar.

    ``loader`` is the Modrinth family string for the server's type
    (``fabric``/``forge``/``neoforge``/``paper``). The loader is known from the server
    type regardless of the manifest, so a jar that is not a readable zip (an
    :class:`InvalidModJarError`) must not block the install: it carries no parsed
    dependency metadata. An ``OSError`` reading the file is raised, as
    :func:`parse_manifest` raises it.
    """

    try:
        manifest = parse_manifest(jar, server_type=loader)
    except InvalidModJarError:
        manifest = ParsedManifest.empty()
    if not storable(asdict(manifest)):
        _LOG.warning(
            "a jar's manifest holds a NUL or a lone surrogate, which cannot be stored; "
            "it is taken for a jar without a manifest"
        )
        manifest = ParsedManifest.empty()
    return replace(manifest, parser=MANIFEST_PARSER)


def _read_entry_chunked(zf: zipfile.ZipFile, name: str) -> str:
    """Read a zip entry in chunks, enforcing the decompressed-size cap.

    Raises :class:`InvalidModJarError` as soon as ``_MAX_MANIFEST_BYTES`` is
    exceeded -- before the full entry is materialised -- so a malicious jar with
    an extreme compression ratio cannot exhaust memory.
    """
    return _read_bounded(zf, name, _MAX_MANIFEST_BYTES).decode(
        "utf-8", errors="replace"
    )


def _read_bounded(
    zf: zipfile.ZipFile, name: str | zipfile.ZipInfo, limit: int
) -> bytes:
    """A zip entry's bytes, read in chunks.

    Raises :class:`InvalidModJarError` for an entry compressed in a method a JVM
    does not read, before it is opened, and as soon as its bytes pass ``limit``.
    """
    # The entry ``zf.open`` reads: for a name, the last entry that carries it.
    info = name if isinstance(name, zipfile.ZipInfo) else zf.getinfo(name)
    if info.compress_type not in _JAR_METHODS:
        raise InvalidModJarError("unsupported compression method")
    chunks: list[bytes] = []
    total = 0
    with zf.open(info) as f:
        while True:
            chunk = f.read(_CHUNK_SIZE)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise InvalidModJarError("decompressed size exceeds limit")
            chunks.append(chunk)
    return b"".join(chunks)


def _read_jar_manifest(zf: zipfile.ZipFile) -> str | None:
    """The jar's ``MANIFEST.MF``, or ``None`` when it does not read back.

    It is read only for a version (:func:`_with_jar_version`), so a manifest past
    the size cap or with damaged bytes leaves that version unknown and costs the
    jar none of its descriptor's metadata.
    """

    try:
        return _read_entry_chunked(zf, _JAR_MANIFEST)
    except InvalidModJarError:
        return None
    except _ZIP_READ_ERRORS:
        return None


def _with_jar_version(
    manifest: ParsedManifest, jar_manifest: str | None
) -> ParsedManifest:
    """``manifest`` with each ``${file.jarVersion}`` version read from the jar.

    FML gives each mod of the jar that declares it the ``Implementation-Version``
    of the jar's ``MANIFEST.MF`` (``jar_manifest``). Without one the version is
    unknown and left out, rather than kept as the placeholder, which no range
    accepts.
    """

    jar_version = _implementation_version(jar_manifest)
    versions: dict[str, list[str]] = {}
    for pid, known in manifest.provided_versions.items():
        if known == [_FORGE_JAR_VERSION]:
            versions.update(_versions(jar_version, pid, []))
        else:
            versions[pid] = known
    return replace(manifest, provided_versions=versions)


def _implementation_version(jar_manifest: str | None) -> str | None:
    """The ``Implementation-Version`` main attribute of a jar's ``MANIFEST.MF``.

    The main attributes end at the first blank line. A line that starts with a
    space continues the one before it, and an attribute's name is matched in any
    case, as the JAR format has it.
    """

    if jar_manifest is None:
        return None
    # Each line's pieces are joined once: adding them one by one copies the line again
    # for each.
    lines: list[list[str]] = []
    for line in jar_manifest.splitlines():
        if not line:
            break
        if line.startswith(" ") and lines:
            lines[-1].append(line[1:])
        else:
            lines.append([line])
    for pieces in lines:
        name, sep, value = "".join(pieces).partition(":")
        if sep and name.strip().lower() == "implementation-version":
            return value.strip() or None
    return None


# A Fabric jar lists the jars nested in it under ``jars`` in its
# ``fabric.mod.json`` (Jar-in-Jar), and Fabric Loader loads each one's mod beside
# the jar's own. Fabric API ships its modules so.


@dataclass
class _NestedBudget:
    """What the jars nested in one jar may still take, at every level together."""

    jars: int
    jar_bytes: int
    manifest_bytes: int


def _nested_mods(
    zf: zipfile.ZipFile, manifest: str, budget: _NestedBudget, *, depth: int
) -> list[ParsedManifest]:
    """The mods nested in the jar ``zf``, at every level, in the order it lists them.

    ``manifest`` is the jar's ``fabric.mod.json``. ``depth`` is the level of the
    jars it lists: 1 for those in the jar a server holds.
    """

    if depth > _MAX_NESTED_DEPTH:
        return []
    mods: list[ParsedManifest] = []
    for path in _fabric_jar_paths(manifest):
        if budget.jars == 0:
            break
        budget.jars -= 1
        mods.extend(_nested_mod(zf, path, budget, depth=depth))
    return mods


def _nested_mod(
    zf: zipfile.ZipFile, path: str, budget: _NestedBudget, *, depth: int
) -> list[ParsedManifest]:
    """The mod of the jar nested at ``path`` in ``zf``, then the mods nested in it.

    Empty when that jar is not in ``zf``, would pass the budget, does not read
    back, or carries no usable ``fabric.mod.json``. Its bytes, and its
    manifest's, are charged to the budget at the size their entries declare
    before they are read, and a read stops at that size.
    """

    info = _entry(zf, path)
    if info is None or info.file_size > min(_MAX_NESTED_JAR_BYTES, budget.jar_bytes):
        return []
    budget.jar_bytes -= info.file_size
    try:
        archive = io.BytesIO(_read_bounded(zf, info, info.file_size))
        # Before the nested jar is opened, as the jar itself is.
        if not zipfile.is_zipfile(archive) or has_more_entries_than(
            archive, _MAX_ENTRY_COUNT
        ):
            return []
        with zipfile.ZipFile(archive) as inner:
            manifest_info = _entry(inner, _FABRIC_MANIFEST)
            if manifest_info is None or manifest_info.file_size > budget.manifest_bytes:
                return []
            budget.manifest_bytes -= manifest_info.file_size
            data = _read_bounded(inner, manifest_info, manifest_info.file_size)
            manifest = data.decode("utf-8", errors="replace")
            mod = _parse_fabric(manifest)
            if mod is None:
                return []
            nested = _nested_mods(inner, manifest, budget, depth=depth + 1)
            if mod.side != "both":
                # Where the loader skips the mod, it does not read what the mod nests.
                nested = [replace(other, side=mod.side) for other in nested]
            return [mod, *nested]
    except InvalidModJarError:
        return []
    except _ZIP_READ_ERRORS:
        return []


def _entry(zf: zipfile.ZipFile, name: str) -> zipfile.ZipInfo | None:
    """The entry ``name`` of ``zf``, or ``None`` when it has none."""

    try:
        return zf.getinfo(name)
    except KeyError:
        return None


def _fabric_jar_paths(manifest: str) -> list[str]:
    """The paths of the jars a ``fabric.mod.json`` lists under ``jars``."""

    try:
        data = json.loads(manifest)
    except _UNPARSABLE:
        return []
    jars = data.get("jars") if isinstance(data, dict) else None
    if not isinstance(jars, list):
        return []
    return [
        entry["file"]
        for entry in jars
        if isinstance(entry, dict) and isinstance(entry.get("file"), str)
    ]


def _with_nested(
    manifest: ParsedManifest, nested: list[ParsedManifest]
) -> ParsedManifest:
    """``manifest`` with the ids its nested mods provide added to ``provides``.

    A nested mod provides its own id and its ``provides``, each at the version
    that mod declares, never at the jar's. The jar and each nested mod are a
    copy of the ids they provide, and every copy's version is kept
    (:func:`add_copy`): Fabric Loader loads one copy of an id, any one all the
    requirements on it accept. No version is compared here.
    """

    provides = list(manifest.provides)
    listed = {manifest.mod_identifier, *provides}
    versions: dict[str, dict[str, None] | None] = {}
    declared: dict[str, set[frozenset[str]]] = {}
    for mod in (manifest, *nested):
        declared.setdefault(mod.mod_identifier, set()).add(frozenset(mod.provides))
        for pid in (mod.mod_identifier, *mod.provides):
            if pid not in listed:
                listed.add(pid)
                provides.append(pid)
            add_copy(versions, pid, mod.provided_versions.get(pid))
    sides: dict[str, set[PluginSide]] = {}
    for mod in nested:
        sides.setdefault(mod.mod_identifier, set()).add(mod.side)
    sides[manifest.mod_identifier] = {manifest.side}
    # A mod with copies for different sides counts on both.
    mod_sides: dict[str, PluginSide] = {
        pid: "both" if more else side for pid, (side, *more) in sides.items()
    }
    aliases = {pid: sorted(*ids) for pid, ids in declared.items() if len(ids) == 1}
    return replace(
        manifest,
        provides=provides,
        aliases={pid: ids for pid, ids in aliases.items() if ids}
        if len(aliases) == len(declared)
        else None,
        mod_sides=mod_sides if set(mod_sides.values()) != {"both"} else {},
        provided_versions={
            pid: list(known) for pid, known in versions.items() if known is not None
        },
    )


# Each returns None when its manifest is garbled or lacks an identity, so the
# caller can fall through to the next descriptor for the family.

# What ``json.loads`` / ``tomllib.loads`` raise for a garbled manifest:
# ``ValueError`` covers a decode error and an integer past the digit limit;
# ``RecursionError`` covers deep nesting.
_UNPARSABLE = (ValueError, RecursionError)


def _parse_fabric(raw: str) -> ParsedManifest | None:
    try:
        data = json.loads(raw)
    except _UNPARSABLE:
        return None
    if not isinstance(data, dict):
        return None
    mod_id = data.get("id")
    if not isinstance(mod_id, str) or not mod_id:
        return None

    depends = _as_dict(data.get("depends"))
    recommends = _as_dict(data.get("recommends"))
    breaks = _as_dict(data.get("breaks"))

    dependencies: list[dict[str, object]] = []
    for dep_id, rng in depends.items():
        if dep_id in _FABRIC_RUNTIME_IDS:
            continue
        dependencies.append(_dep(dep_id, _fabric_range(rng), required=True))
    for dep_id, rng in recommends.items():
        if dep_id in _FABRIC_RUNTIME_IDS:
            continue
        dependencies.append(_dep(dep_id, _fabric_range(rng), required=False))
    for dep_id, rng in breaks.items():
        if dep_id in _FABRIC_RUNTIME_IDS:
            continue
        dependencies.append(
            _dep(dep_id, _fabric_range(rng), required=False, conflict=True)
        )

    provides = _str_list(data.get("provides"))
    return ParsedManifest(
        mod_identifier=mod_id,
        provides=provides,
        aliases={mod_id: provides} if provides else {},
        provided_versions=_versions(data.get("version"), mod_id, provides),
        mc_versions=_fabric_mc_versions(depends.get("minecraft")),
        dependencies=dependencies,
        side=_fabric_side(data.get("environment")),
    )


def _parse_quilt(raw: str) -> ParsedManifest | None:
    try:
        data = json.loads(raw)
    except _UNPARSABLE:
        return None
    loader = data.get("quilt_loader") if isinstance(data, dict) else None
    if not isinstance(loader, dict):
        return None
    mod_id = loader.get("id")
    if not isinstance(mod_id, str) or not mod_id:
        return None

    mc_versions: list[str] = []
    dependencies: list[dict[str, object]] = []
    raw_depends = loader.get("depends")
    if isinstance(raw_depends, list):
        for entry in raw_depends:
            if not isinstance(entry, dict):
                continue
            dep_id = entry.get("id")
            if not isinstance(dep_id, str) or not dep_id:
                continue
            rng = _fabric_range(entry.get("versions"))
            if dep_id == "minecraft":
                mc_versions = _fabric_mc_versions(entry.get("versions"))
                continue
            if dep_id in _FABRIC_RUNTIME_IDS:
                continue
            dependencies.append(_dep(dep_id, rng, required=not entry.get("optional")))
    raw_breaks = loader.get("breaks")
    if isinstance(raw_breaks, list):
        for entry in raw_breaks:
            if not isinstance(entry, dict):
                continue
            dep_id = entry.get("id")
            if not isinstance(dep_id, str) or not dep_id:
                continue
            if dep_id in _FABRIC_RUNTIME_IDS:
                continue
            rng = _fabric_range(entry.get("versions"))
            dependencies.append(_dep(dep_id, rng, required=False, conflict=True))

    provides = _quilt_provides(loader.get("provides"))
    return ParsedManifest(
        mod_identifier=mod_id,
        provides=provides,
        aliases={mod_id: provides} if provides else {},
        provided_versions=_versions(loader.get("version"), mod_id, provides),
        mc_versions=mc_versions,
        dependencies=dependencies,
    )


def _is_costly_toml(raw: str) -> bool:
    """Whether ``raw`` is past the bounds a TOML manifest is parsed within.

    ``tomllib`` keeps a copy of every prefix of a dotted key, each below the whole
    header of its table, and walks that header for each key. So what it takes grows
    with the parts of all the keys times the parts of the longest one: one key of
    10,000 parts, in a jar of 179 bytes, measured 404 MiB. A key does not span lines,
    so the dots on a line bound the parts of its keys. Dots in strings and comments
    count too: a manifest of 1,000 lines may still hold 600 dots on one of them.
    """

    if len(raw) > _MAX_TOML_CHARS:
        return True
    dots = [line.count(".") for line in raw.split("\n")]
    return (len(dots) + sum(dots)) * max(dots) > _MAX_TOML_KEY_COST


def _parse_forge_like(raw: str) -> ParsedManifest | None:
    if _is_costly_toml(raw):
        return None
    try:
        data = tomllib.loads(raw)
    except _UNPARSABLE:
        return None
    mods = data.get("mods")
    if not isinstance(mods, list) or not mods or not isinstance(mods[0], dict):
        return None
    first = mods[0]
    mod_id = first.get("modId")
    if not isinstance(mod_id, str) or not mod_id:
        return None

    # The first [[mods]] entry is the jar's own mod; each further one is a mod
    # the jar provides beside it, at the version that entry declares.
    provides: list[str] = []
    listed = {mod_id}
    provided_versions = _versions(first.get("version"), mod_id, [])
    for further in mods[1:]:
        pid = further.get("modId") if isinstance(further, dict) else None
        if not isinstance(pid, str) or not pid or pid in listed:
            continue
        listed.add(pid)
        provides.append(pid)
        provided_versions.update(_versions(further.get("version"), pid, []))

    # Each mod's [[dependencies.<modId>]] tables, the first mod's first. The
    # Minecraft range is the first mod's, and a dependency declared alike more
    # than once is listed once.
    mc_versions: list[str] = []
    dependencies: list[dict[str, object]] = []
    seen: set[tuple[str, str, bool, bool]] = set()
    deps_section = data.get("dependencies")
    for owner in (mod_id, *provides):
        entries = deps_section.get(owner) if isinstance(deps_section, dict) else None
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            dep_id = entry.get("modId")
            if not isinstance(dep_id, str) or not dep_id:
                continue
            rng = _str_or_empty(entry.get("versionRange"))
            if dep_id == "minecraft":
                if owner == mod_id:
                    mc_versions = [rng] if rng else []
                continue
            if dep_id in _FORGE_RUNTIME_IDS:
                continue
            conflict = _forge_conflict(entry)
            required = not conflict and _forge_required(entry)
            if (dep_id, rng, required, conflict) in seen:
                continue
            seen.add((dep_id, rng, required, conflict))
            dependencies.append(_dep(dep_id, rng, required=required, conflict=conflict))

    return ParsedManifest(
        mod_identifier=mod_id,
        provides=provides,
        provided_versions=provided_versions,
        mc_versions=mc_versions,
        dependencies=dependencies,
    )


def _parse_paper(raw: str) -> ParsedManifest | None:
    """A ``paper-plugin.yml``, whose dependencies Paper reads from
    ``dependencies.server``, or from the legacy list under ``dependencies``:
    ``depend`` and ``softdepend`` are not read in it."""

    anchors: dict[str, dict[str, object]] = {}
    data = _parse_plugin_yaml(raw, levels=_PAPER_MAPPING_LEVELS, anchors=anchors)
    return _plugin_manifest(data, _paper_server_dependencies(data, anchors))


def _parse_bukkit(raw: str) -> ParsedManifest | None:
    """A ``plugin.yml``, whose dependencies are its ``depend`` and ``softdepend``."""

    data = _parse_plugin_yaml(raw, levels=0)
    dependencies: list[dict[str, object]] = []
    for dep_name in _str_list(data.get("depend")):
        dependencies.append(_dep(dep_name, "", required=True))
    for dep_name in _str_list(data.get("softdepend")):
        dependencies.append(_dep(dep_name, "", required=False))
    return _plugin_manifest(data, dependencies)


def _plugin_manifest(
    data: dict[str, object], dependencies: list[dict[str, object]]
) -> ParsedManifest | None:
    """The manifest of a Bukkit or Paper plugin descriptor read into ``data``."""

    name = data.get("name")
    if not isinstance(name, str) or not name:
        return None

    api_version = data.get("api-version")
    mc_versions = [api_version] if isinstance(api_version, str) and api_version else []

    return ParsedManifest(
        mod_identifier=name,
        provides=_str_list(data.get("provides")),
        mc_versions=mc_versions,
        dependencies=dependencies,
        side="server",
    )


# The boolean values Paper reads as false: Configurate's ``BooleanSerializer`` takes
# ``false``, ``f``, ``no``, ``n`` and ``0`` in any case, and SnakeYAML reads ``off`` as
# false before it. It takes an integer zero for false too, and SnakeYAML reads the
# YAML 1.1 forms of one, such as ``00``, ``0x0`` or ``0b0``, as zero (``_YAML_ZERO``).
_PAPER_FALSE = frozenset({"false", "f", "no", "n", "0", "off"})
_YAML_ZERO = re.compile(r"[-+]?(?:0b_*0[0_]*|0x_*0[0_]*|0(?:_*0[0_]*)?)")


def _paper_server_dependencies(
    data: dict[str, object], anchors: dict[str, dict[str, object]]
) -> list[dict[str, object]]:
    """The server dependencies of a ``paper-plugin.yml``, in order.

    Paper's default plugin loading checks only an entry's ``required`` for a missing
    dependency. Under ``dependencies.server`` it is true when not given
    (``DependencyConfiguration``). A ``dependencies`` that is a list is the legacy
    form, which Paper migrates (``LegacyPaperMeta``): each entry names its plugin in
    ``name``, is optional when not given ``required``, and is a bootstrap dependency
    when given ``bootstrap: true``. An entry that is not a mapping is not read.
    Bootstrap dependencies are not read: Paper checks them only for a plugin with a
    ``bootstrapper``, and only the plugins that have one meet them.
    """

    dependencies = data.get("dependencies")
    if isinstance(dependencies, list):
        return [
            _dep(name, "", required=_paper_bool(_merged(entry, "required", anchors)))
            for entry in dependencies
            if isinstance(entry, dict)
            and isinstance(name := entry.get("name"), str)
            and name
            and not _paper_bool(entry.get("bootstrap"))
        ]
    server = dependencies.get("server") if isinstance(dependencies, dict) else None
    if not isinstance(server, dict):
        return []
    return [
        _dep(
            dep_name,
            "",
            required=_paper_bool(_merged(entry, "required", anchors), default=True),
        )
        for dep_name, entry in server.items()
        if isinstance(entry, dict)
    ]


def _merged(
    entry: dict[str, object], key: str, anchors: dict[str, dict[str, object]]
) -> object:
    """``entry``'s ``key``, or else that of the mapping merged into it with ``<<``: one
    written there, or the one an alias (``*name``) names. Paper 26.3 reads merge keys
    (Configurate 4.2.0). A merge into the merged mapping is not followed."""

    if key in entry:
        return entry[key]
    merged = entry.get("<<")
    if isinstance(merged, str) and merged.startswith("*"):
        merged = anchors.get(merged[1:])
    return merged.get(key) if isinstance(merged, dict) else None


def _paper_bool(value: object, *, default: bool = False) -> bool:
    """A boolean as Paper reads it: ``default`` when not given."""

    if value is None:
        return default
    return not (
        isinstance(value, str)
        and (value.lower() in _PAPER_FALSE or _YAML_ZERO.fullmatch(value))
    )


_PARSERS = {
    _FABRIC_MANIFEST: _parse_fabric,
    _QUILT_MANIFEST: _parse_quilt,
    _FORGE_MANIFEST: _parse_forge_like,
    _NEOFORGE_MANIFEST: _parse_forge_like,
    _PAPER_MANIFEST: _parse_paper,
    _BUKKIT_MANIFEST: _parse_bukkit,
}


# Only a few fields of a Bukkit/Paper plugin descriptor are needed: scalars, lists and,
# in a paper-plugin.yml, the mappings under ``dependencies``. So a small parser takes
# the place of a YAML dependency.

# How many levels of mappings below the top level a paper-plugin.yml is read to: its
# ``dependencies``, the ``server`` in it, each entry there and a mapping merged into
# one. No field read lies deeper, and the bound keeps a deeply nested descriptor from
# recursing past Python's limit. A plugin.yml is read flat.
_PAPER_MAPPING_LEVELS = 4


def _parse_plugin_yaml(
    raw: str, *, levels: int, anchors: dict[str, dict[str, object]] | None = None
) -> dict[str, object]:
    """Extract the values of a ``plugin.yml`` or ``paper-plugin.yml``.

    Handles ``key: value`` scalars, ``key: [a, b]`` inline lists, ``key:``
    followed by ``  - item`` block lists, and ``key:`` followed by a block mapping
    on the deeper lines below it, ``levels`` deep -- the shapes Bukkit/Paper
    descriptors use for the fields we read. Unquoted trailing ``# ...`` comments
    are stripped from scalar and list values. Within ``levels``, a value may also be
    a flow mapping such as ``{a: b}``, read one level deep, or be written on the
    deeper lines below its key, and a block list's item may be a mapping too.
    Given ``anchors``, as a paper-plugin.yml is, a quoted key is read without its
    quotes, the anchor (``&name``) and tag (``!tag``) before a value are dropped,
    and each mapping with an anchor is kept in ``anchors`` under its name. Any other
    value is kept as its text, and other YAML features are ignored.
    """

    return _yaml_mapping(raw.splitlines(), indent=0, levels=levels, anchors=anchors)


def _yaml_mapping(
    lines: list[str],
    *,
    indent: int,
    levels: int,
    anchors: dict[str, dict[str, object]] | None,
) -> dict[str, object]:
    """The block mapping whose keys are the lines of ``lines`` at ``indent``.

    A deeper line belongs to the value of the key above it. The mappings nested in
    this one are read ``levels`` deep.
    """

    result: dict[str, object] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Only this mapping's own keys.
        if _yaml_indent(line) != indent:
            continue
        if ":" not in line:
            continue
        key, _, rest = stripped.partition(":")
        key = key.strip()
        rest = _strip_inline_comment(rest.strip())
        anchor = ""
        if anchors is not None:
            key = _unquote(key)
            anchor, rest = _yaml_properties(rest)
        value: object
        if rest:
            value = _yaml_value(rest, levels)
        else:
            # Block list: subsequent indented "- item" lines.
            items: list[object] = []
            while i < len(lines):
                nxt = lines[i]
                nxt_stripped = nxt.strip()
                if nxt_stripped.startswith("- "):
                    i += 1
                    item = nxt_stripped[2:].strip()
                    if not (levels and _opens_mapping(item)):
                        item = _strip_inline_comment(item)
                        items.append(
                            _yaml_value(item, levels) if levels else _unquote(item)
                        )
                        continue
                    # A block mapping: the item's own line and the deeper ones below.
                    start = i
                    i = _block_end(lines, i, _yaml_indent(nxt))
                    column = len(nxt) - len(nxt.lstrip()[1:].lstrip())
                    items.append(
                        _yaml_mapping(
                            [" " * column + item, *lines[start:i]],
                            indent=column,
                            levels=levels - 1,
                            anchors=anchors,
                        )
                    )
                elif nxt_stripped == "" or nxt_stripped.startswith("#"):
                    i += 1
                elif nxt[:1].isspace():
                    # An indented non-list line: not a list we understand; stop.
                    break
                else:
                    break
            if items:
                value = items
            elif levels and i < len(lines) and _yaml_indent(lines[i]) > indent:
                # The deeper lines below the key: a block mapping, or else a value
                # written on them.
                start = i
                i = _block_end(lines, i, indent)
                if _opens_mapping(lines[start].strip()):
                    value = _yaml_mapping(
                        lines[start:i],
                        indent=_yaml_indent(lines[start]),
                        levels=levels - 1,
                        anchors=anchors,
                    )
                else:
                    text = " ".join(
                        _strip_inline_comment(below.strip())
                        for below in lines[start:i]
                        if below.strip() and not below.strip().startswith("#")
                    )
                    value = _yaml_value(_yaml_properties(text)[1], levels)
            else:
                continue
        if anchor and anchors is not None and isinstance(value, dict):
            anchors[anchor] = value
        result[key] = value
    return result


def _block_end(lines: list[str], i: int, indent: int) -> int:
    """The index of the first line from ``i`` on that is not deeper than ``indent``,
    blank and comment lines aside."""

    while i < len(lines) and (
        _yaml_indent(lines[i]) > indent
        or not lines[i].strip()
        or lines[i].strip().startswith("#")
    ):
        i += 1
    return i


def _opens_mapping(text: str) -> bool:
    """Whether a line's text, past its indent, is a block mapping's ``key: value``
    or ``key:``. A trailing comment plays no part."""

    text = _strip_inline_comment(text)
    return not text.startswith(("{", "[")) and (": " in text or text.endswith(":"))


def _yaml_properties(value: str) -> tuple[str, str]:
    """The name of the anchor (``&name``) that ``value`` may start with, and
    ``value`` without it and without a tag (``!tag``)."""

    anchor = ""
    for _ in range(2):  # at most one anchor and one tag, in either order
        if not value.startswith(("&", "!")):
            break
        prop, _, value = value.partition(" ")
        value = value.lstrip()
        if prop.startswith("&"):
            anchor = prop[1:]
    return anchor, value


def _yaml_value(text: str, levels: int) -> object:
    """A value written in one piece: an inline list, a flow mapping when ``levels``
    is above 0, or else a scalar."""

    if text.startswith("[") and text.endswith("]"):
        return _parse_inline_list(text)
    if levels and text.startswith("{") and text.endswith("}"):
        return _parse_flow_mapping(text)
    return _unquote(text)


def _parse_flow_mapping(text: str) -> dict[str, object]:
    """``{a: b, c: d}``. Each value is read as a scalar, without its anchor or tag."""

    result: dict[str, object] = {}
    for pair in text[1:-1].split(","):
        key, sep, value = pair.partition(":")
        if sep:
            result[_unquote(key.strip())] = _unquote(_yaml_properties(value.strip())[1])
    return result


def _yaml_indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _parse_inline_list(rest: str) -> list[str]:
    inner = rest[1:-1].strip()
    if not inner:
        return []
    return [_unquote(part.strip()) for part in inner.split(",") if part.strip()]


def _strip_inline_comment(value: str) -> str:
    """Drop an unquoted trailing ``# ...`` comment from a scalar/inline-list value.

    Per YAML a ``#`` only begins a comment when it is at the start or preceded by
    whitespace, and only outside a quoted scalar. So ``Foo # note`` -> ``Foo`` and
    ``[Vault] # note`` -> ``[Vault]``, while ``Foo#Bar`` (no leading space) and a
    ``#`` inside ``'...'``/``"..."`` are preserved. Returns the value with the
    comment and any whitespace before it removed.
    """

    quote = ""
    prev_space = True  # start-of-value counts as preceded by whitespace
    for i, ch in enumerate(value):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and prev_space:
            return value[:i].rstrip()
        prev_space = ch.isspace()
    return value


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def _dep(
    mod_identifier: str,
    version_range: str,
    *,
    required: bool,
    conflict: bool = False,
) -> dict[str, object]:
    return {
        "mod_identifier": mod_identifier,
        "version_range": version_range,
        "required": required,
        "conflict": conflict,
    }


def _versions(
    version: object, mod_id: str, provides: list[str]
) -> dict[str, list[str]]:
    """``mod_id`` and each id in ``provides`` at the jar's declared ``version``.

    Empty when the jar declares no version as a non-empty string, or one longer
    than ``MAX_VERSION_CHARS``, which is unknown (:func:`add_copy`).
    """
    if not isinstance(version, str) or not version or len(version) > MAX_VERSION_CHARS:
        return {}
    return {pid: [version] for pid in [mod_id, *provides]}


def stored_manifest(manifest: ParsedManifest) -> ParsedManifest:
    """``manifest`` as a plugin row stores it.

    An ingest's :func:`parse_manifest` ends with it, and an import stores each
    exported entry through it, so both keep the same: nothing but
    :meth:`ParsedManifest.empty` for an own id past ``_MAX_MOD_ID_CHARS``, and
    otherwise ``provides``, ``dependencies`` and ``mc_versions`` within their caps
    (:func:`_kept_provides`, :func:`_kept_dependencies`,
    :func:`capped_dependencies`, :func:`_kept_mc_versions`), and
    ``provided_versions`` within its budget (:func:`_within_budget`). Neither it nor
    ``aliases`` has an id left out of ``provides``.
    """

    if kept_mod_identifier(manifest.mod_identifier) is None:
        return ParsedManifest.empty()
    jar = _jar_name(manifest.mod_identifier)
    provides = _kept_provides(manifest.provides, jar=jar)
    left_out = set(manifest.provides).difference(provides, [manifest.mod_identifier])
    dependencies = capped_dependencies(
        _kept_dependencies(manifest.dependencies, jar=jar),
        mod_identifier=manifest.mod_identifier,
    )
    return _within_budget(
        replace(
            manifest,
            provides=provides,
            aliases=_kept_aliases(manifest.aliases, left_out),
            mod_sides=None
            if manifest.mod_sides is None
            else {
                pid: side
                for pid, side in manifest.mod_sides.items()
                if pid in (manifest.mod_identifier, *provides)
            },
            provided_versions={
                pid: versions
                for pid, versions in manifest.provided_versions.items()
                if pid not in left_out
            },
            dependencies=dependencies,
            mc_versions=_kept_mc_versions(manifest.mc_versions, jar=jar),
        )
    )


def _kept_aliases(
    aliases: dict[str, list[str]] | None, left_out: set[str]
) -> dict[str, list[str]] | None:
    """``aliases`` without the ids ``left_out``, or ``None``, not known, when it takes
    more than ``_MAX_PROVIDES_BYTES``."""

    if aliases is None or len(json.dumps(aliases)) > _MAX_PROVIDES_BYTES:
        return None
    return {
        mod_id: [pid for pid in ids if pid not in left_out]
        for mod_id, ids in aliases.items()
    }


def _jar_name(mod_identifier: str | None) -> str:
    """The jar a warning names, by its mod id when it has one."""

    return f"jar {mod_identifier!r}" if mod_identifier else "a jar without a mod id"


def _kept_provides(provides: list[str], *, jar: str) -> list[str]:
    """``provides`` within ``_MAX_MOD_ID_CHARS`` an id and ``_MAX_PROVIDES_BYTES``.

    An id past ``_MAX_MOD_ID_CHARS`` is left out whole, since a cut id could name
    another mod. The others are kept in order while the list takes at most
    ``_MAX_PROVIDES_BYTES``; the first past it and every id after it are left
    out. A warning says how many of each.
    """

    within = [pid for pid in provides if len(pid) <= _MAX_MOD_ID_CHARS]
    if len(within) < len(provides):
        _LOG.warning(
            "%s provides %d ids longer than %d characters; they are not stored",
            jar,
            len(provides) - len(within),
            _MAX_MOD_ID_CHARS,
        )
    size = 0
    for kept, pid in enumerate(within):
        # An id dumped alone in a list, brackets included, is as long as it is
        # in the whole list with the ", " after it.
        size += len(json.dumps([pid]))
        if size > _MAX_PROVIDES_BYTES:
            _LOG.warning(
                "%s provides %d ids past the first %d bytes; they are not stored",
                jar,
                len(within) - kept,
                _MAX_PROVIDES_BYTES,
            )
            return within[:kept]
    return within


def _kept_dependencies(
    dependencies: list[dict[str, object]], *, jar: str
) -> list[dict[str, object]]:
    """``dependencies`` without an id past ``_MAX_MOD_ID_CHARS`` or a long range.

    An entry whose id is past the cap is left out, since a cut id could name
    another mod. A range past ``MAX_RANGE_CHARS`` is never compared, so a
    ``breaks`` with it is left out, and any other entry keeps its id with the range
    ``""``, which any version meets as it met that one. An imported entry may hold
    other values than strings, which are kept as they are. A warning says how many
    of each.
    """

    kept: list[dict[str, object]] = []
    long_ids = long_ranges = 0
    for dep in dependencies:
        target = dep.get("mod_identifier")
        version_range = dep.get("version_range")
        if isinstance(target, str) and len(target) > _MAX_MOD_ID_CHARS:
            long_ids += 1
            continue
        if isinstance(version_range, str) and len(version_range) > MAX_RANGE_CHARS:
            long_ranges += 1
            if dep.get("conflict"):
                continue
            dep = {**dep, "version_range": ""}
        kept.append(dep)
    if long_ids:
        _LOG.warning(
            "%s lists %d dependencies whose id is longer than %d characters; "
            "they are not stored",
            jar,
            long_ids,
            _MAX_MOD_ID_CHARS,
        )
    if long_ranges:
        _LOG.warning(
            "%s lists %d dependency ranges longer than %d characters; they are not "
            "stored",
            jar,
            long_ranges,
            MAX_RANGE_CHARS,
        )
    return kept


def _kept_mc_versions(mc_versions: list[str], *, jar: str) -> list[str]:
    """``mc_versions``, or none past ``MAX_RANGE_CHARS`` or ``_MAX_MC_VERSIONS_BYTES``.

    A list with an entry longer than ``MAX_RANGE_CHARS``, or that takes more
    than ``_MAX_MC_VERSIONS_BYTES``, is left out whole, with a warning. A jar
    that declares no Minecraft version covers any server version, as an entry
    past ``MAX_RANGE_CHARS`` does.
    """

    if all(len(entry) <= MAX_RANGE_CHARS for entry in mc_versions) and (
        len(json.dumps(mc_versions)) <= _MAX_MC_VERSIONS_BYTES
    ):
        return mc_versions
    _LOG.warning(
        "%s declares %d Minecraft versions past %d characters an entry or %d bytes "
        "in all; they are not stored",
        jar,
        len(mc_versions),
        MAX_RANGE_CHARS,
        _MAX_MC_VERSIONS_BYTES,
    )
    return []


def kept_mod_identifier(mod_identifier: str | None) -> str | None:
    """``mod_identifier``, or ``None`` when it is longer than ``_MAX_MOD_ID_CHARS``.

    An id past the cap is dropped whole, with a warning that gives
    its length and its first 16 characters.
    """

    if mod_identifier is None or len(mod_identifier) <= _MAX_MOD_ID_CHARS:
        return mod_identifier
    _LOG.warning(
        "a jar's mod id of %d characters, starting %r, is longer than %d; "
        "it is not stored",
        len(mod_identifier),
        mod_identifier[:16],
        _MAX_MOD_ID_CHARS,
    )
    return None


def capped_dependencies(
    dependencies: list[dict[str, object]], *, mod_identifier: str | None
) -> list[dict[str, object]]:
    """The first ``_MAX_DEPENDENCY_ENTRIES`` of a jar's ``dependencies``.

    The entries past them are left out, with a warning that names the jar by
    ``mod_identifier`` and says how many.
    """

    dropped = len(dependencies) - _MAX_DEPENDENCY_ENTRIES
    if dropped <= 0:
        return dependencies
    _LOG.warning(
        "%s lists %d dependency entries past the first %d; they are not stored",
        _jar_name(mod_identifier),
        dropped,
        _MAX_DEPENDENCY_ENTRIES,
    )
    return dependencies[:_MAX_DEPENDENCY_ENTRIES]


def _within_budget(manifest: ParsedManifest) -> ParsedManifest:
    """``manifest`` with ``provided_versions`` cut to its budget.

    Its ids are kept in order, the jar's own first, while their entries together
    take at most ``_MAX_PROVIDED_VERSIONS_BYTES``. The first id past it and every
    id after it are left out whole, so their version is unknown, which is never a
    finding. They stay in ``provides``, so each is still provided. An id's list
    is never cut short: a range or a ``breaks`` matched against only some of its
    copies could be a false finding.
    """

    kept: dict[str, list[str]] = {}
    size = 0
    for pid, versions in manifest.provided_versions.items():
        # An entry dumped alone, braces included, is as long as it is in the
        # whole object with the ", " after it.
        size += len(json.dumps({pid: versions}))
        if size > _MAX_PROVIDED_VERSIONS_BYTES:
            return replace(manifest, provided_versions=kept)
        kept[pid] = versions
    return manifest


def _fabric_side(environment: object) -> PluginSide:
    """Map a Fabric ``environment`` value to a :data:`PluginSide`.

    ``client``/``server`` map to the corresponding side; ``*``, a missing field,
    or anything unrecognized falls back to ``both`` (the safe default -- a
    ``both`` jar is present everywhere).
    """
    if environment == "client":
        return "client"
    if environment == "server":
        return "server"
    return "both"


def _fabric_range(rng: object) -> str:
    """A Fabric/Quilt version range is a string or a list of strings (OR)."""
    if isinstance(rng, str):
        return rng
    if isinstance(rng, list):
        return " || ".join(str(r) for r in rng if isinstance(r, str))
    return ""


def _fabric_mc_versions(rng: object) -> list[str]:
    """Normalize a Fabric/Quilt ``minecraft`` constraint to a list of strings."""
    if isinstance(rng, str):
        return [rng] if rng else []
    if isinstance(rng, list):
        return [r for r in rng if isinstance(r, str) and r]
    return []


def _quilt_provides(provides: object) -> list[str]:
    """Quilt ``provides`` entries are strings or ``{"id": ...}`` objects."""
    if not isinstance(provides, list):
        return []
    out: list[str] = []
    for entry in provides:
        if isinstance(entry, str):
            out.append(entry)
        elif isinstance(entry, dict) and isinstance(entry.get("id"), str):
            out.append(entry["id"])
    return out


def _forge_client_only(entry: dict[str, object]) -> bool:
    """Whether a Forge/NeoForge dependency entry applies on the client alone."""
    return _str_or_empty(entry.get("side")).upper() == "CLIENT"


def _forge_type(entry: dict[str, object]) -> str:
    """A NeoForge dependency's ``type`` in lower case: the loader ignores its case."""
    return _str_or_empty(entry.get("type")).lower()


def _forge_required(entry: dict[str, object]) -> bool:
    """Whether a Forge/NeoForge dependency is required on the server.

    One whose ``side`` is ``CLIENT`` is not: ``side`` is where the dependency must be
    present, ``BOTH`` when it is not given.

    Forge uses ``mandatory = true``; NeoForge replaced it with
    ``type = "required"``. A dependency with neither is treated as required
    (the conservative default -- flag a possibly-missing dep rather than hide it).
    """
    if _forge_client_only(entry):
        return False
    if "mandatory" in entry:
        return bool(entry.get("mandatory"))
    if "type" in entry:
        return _forge_type(entry) != "optional"
    return True


def _forge_conflict(entry: dict[str, object]) -> bool:
    """Whether a Forge/NeoForge dependency is an incompatibility on the server.

    One whose ``side`` is ``CLIENT`` is not: the loader checks it on a client only.
    """
    return not _forge_client_only(entry) and _forge_type(entry) in _FORGE_CONFLICT_TYPES


def _str_list(value: object) -> list[str]:
    """Coerce a value to a list of non-empty strings (drops non-string items)."""
    if isinstance(value, list):
        return [v for v in value if isinstance(v, str) and v]
    return []


def _str_or_empty(value: object) -> str:
    return value if isinstance(value, str) else ""


def _as_dict(value: object) -> dict[str, object]:
    """Return ``value`` as a string-keyed dict, or ``{}`` if it is not one."""
    if isinstance(value, dict):
        return {k: v for k, v in value.items() if isinstance(k, str)}
    return {}
