"""Parse a jar's embedded manifest into structured metadata (issue #1307).

A plugin/mod ``.jar`` is a zip that carries a loader-specific descriptor at a
known path. This module reads that descriptor and returns a uniform
:class:`ParsedManifest` -- the single dependency-metadata source for both local
uploads and Modrinth installs. It is pure parsing: no storage, no DB, no network.

Unlike the global-library variant this was ported from (#1271), the per-server
model already knows the loader family at ingest (from the server's
``ServerType``), so the caller tells the parser which family to look for and the
result needs no ``loader_type`` field. Manifest files per family:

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

The ids a jar provides beyond its own (issue #4745) are read from three places:
the mods nested in a Fabric jar, which its ``fabric.mod.json`` lists under
``jars`` and each of which carries a ``fabric.mod.json`` of its own, at every
level; a ``plugin.yml``'s ``provides``; and the ``[[mods]]`` entries of a Forge
or NeoForge descriptor after the first (issue #4889). A Forge or NeoForge jar's
nested jars are not read.

Robustness contract:

* Bytes that do not open as a zip, do not read back as one (a damaged,
  encrypted or truncated member, a corrupt directory entry), carry too many
  entries, compress a manifest in a method a JVM does not read (``_JAR_METHODS``)
  or decompress past the size cap raise :class:`InvalidModJarError`.
* A readable zip with no recognized manifest -- or a garbled/identity-less one --
  returns :meth:`ParsedManifest.empty` rather than raising. The install still
  succeeds (the loader is known from the server type); the jar simply carries no
  dependency metadata.
* A manifest whose own id is longer than ``_MAX_MOD_ID_CHARS`` is identity-less,
  with a warning that gives the id's length and first characters (issue #5010).
  The id is never cut, since a cut id could name another mod.
* A nested jar that does not read back, or that a cap on nested jars skips
  (``_MAX_NESTED_DEPTH`` and the limits beside it), costs the jar only the mods
  in it: it never raises.
* ``provided_versions`` takes at most ``_MAX_PROVIDED_VERSIONS_BYTES`` (issue
  #4901). The ids past it have an unknown version, and stay in ``provides``.
* ``dependencies`` keeps its first ``_MAX_DEPENDENCY_ENTRIES`` entries, in the
  order its parser reads them (issue #4994). The rest are left out, with a
  warning.
* ``provides``, a dependency's id and range, and ``mc_versions`` are held to the
  caps beside ``_MAX_PROVIDES_BYTES`` (issue #5020), with a warning that gives
  counts, never a value (:func:`stored_manifest`).
"""

from __future__ import annotations

import io
import json
import logging
import tomllib
import zipfile
import zlib
from dataclasses import dataclass, field, replace
from typing import BinaryIO

from mc_server_dashboard_api.servers.application.catalog_deps import (
    MAX_VERSION_CHARS,
    add_copy,
)
from mc_server_dashboard_api.servers.application.version_range import MAX_RANGE_CHARS
from mc_server_dashboard_api.servers.application.zip_entries import (
    file_faults_kept_apart,
    has_more_entries_than,
)
from mc_server_dashboard_api.servers.domain.errors import InvalidModJarError
from mc_server_dashboard_api.servers.domain.plugin import PluginSide

_LOG = logging.getLogger(__name__)

# Safety limits (resource_pack_zip.py precedent, plugin upload hardening).
_MAX_MANIFEST_BYTES = 2 * 1024 * 1024  # 2 MiB (manifests are typically a few KB)
_MAX_ENTRY_COUNT = 50_000
_CHUNK_SIZE = 64 * 1024  # 64 KiB

# The compression methods an entry is read in. A JVM's ``java.util.zip`` reads
# only these, so a jar whose descriptor is compressed in another does not load.
# ``zipfile`` inflates a bzip2 or LZMA entry with no limit on one read, which
# can pass the size cap many times over before it is checked (issue #4893), so
# an entry in another method is refused before it is opened.
_JAR_METHODS = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})

# Limits on the jars nested in a Fabric jar (issue #4745), which are read into
# memory to be opened. Measured on real jars (2026-12): Fabric API nests 50 jars
# of 2.6 MB in all; Create nests 122 of 29.3 MB in all, three levels deep, and
# Polymer nests four levels deep; the largest nested jar seen, 4.1 MB, is in
# Create. The count and the bytes are one budget for the whole tree, and all
# its nested manifests together take at most ``_MAX_MANIFEST_BYTES``, so a jar
# records no more nested ids than one manifest may hold, and no version is
# compared while they are collected (``_with_nested``). A nested jar past
# any of them is skipped, and so is one that does not read back: it costs the
# jar only that nested mod, never the install or the jar's own metadata.
_MAX_NESTED_DEPTH = 8
_MAX_NESTED_JARS = 512
_MAX_NESTED_JAR_BYTES = 16 * 1024 * 1024
_MAX_NESTED_TOTAL_BYTES = 64 * 1024 * 1024

# The most ``provided_versions`` may take, measured as ``json.dumps`` writes it
# (issue #4901). It lists a version for each id a jar provides, so within the
# caps above a crafted 0.4 MB jar listed 27 MB. ``json.dumps`` escapes every
# character past ASCII, so the bytes the stored JSON takes in UTF-8 are no more.
# The most measured on real jars (2026-12) is 2.6 KB, for Fabric API's 52 ids;
# Create's 42 ids at 68 versions take 2.2 KB. 64 KiB leaves 128 bytes for each of
# ``_MAX_NESTED_JARS`` nested mods: an id and one version of 118 characters
# together. The ids past it are left out whole (``_within_budget``).
_MAX_PROVIDED_VERSIONS_BYTES = 64 * 1024

# The most dependency entries a jar keeps, of every kind together: required,
# optional, ``breaks`` and incompatible (issue #4994). Validation compares each
# with every version present of the id it names, so they bound what one jar
# costs it. A crafted 6 KB Quilt jar declared 3,189 entries, which took 25.8 s to
# validate with that id at 8 versions of 127 characters; 128 take about 1 s. The
# most measured on real jars (2026-12) is Create's 40. The entries past it, in
# the order the parser reads them, are left out (``capped_dependencies``).
_MAX_DEPENDENCY_ENTRIES = 128

# The most characters a jar's own mod id may hold (issue #5010). Fabric requires
# its ``id`` to match ``^[a-z][a-z0-9-_]{1,63}$`` and Forge its ``modId``
# ``^[a-z][a-z0-9_]{1,63}$``, at most 64 characters, so twice that costs no jar
# either loader accepts. Only ``_MAX_MANIFEST_BYTES`` bounded it before: a crafted
# 2.3 KB jar stored an id of 2,096,491 characters, which every plugin list answer
# carried and the compatibility checklist repeated once per finding (67 MB for
# 32), and its server's export no longer imported (``kept_mod_identifier``).
_MAX_MOD_ID_CHARS = 128

# The caps on the other strings a manifest stores (issue #5020), which only
# ``_MAX_MANIFEST_BYTES`` bounded before: a crafted jar of 0.5 to 57 KB stored
# 2 MiB of any one of them, and its server's export no longer imported. An id
# in ``provides`` and a dependency's id hold at most ``_MAX_MOD_ID_CHARS``, a
# dependency's range and each ``mc_versions`` entry at most ``MAX_RANGE_CHARS``,
# past which a compare already read one as any version (issue #4902). On the 388
# most-downloaded server-side jars on Modrinth (2026-12) the most measured are a
# ``provides`` id of 52 characters and 1,482 bytes of ``provides`` (Distant
# Horizons' 56 ids), a dependency id of 30 characters and a range of 94
# (FancyMenu), and 124 bytes of ``mc_versions`` (Packet Fixer's 13 entries) with
# none longer than 18. Each budget is measured as ``json.dumps`` writes it, as
# ``_MAX_PROVIDED_VERSIONS_BYTES`` is (``stored_manifest``).
_MAX_PROVIDES_BYTES = 64 * 1024
_MAX_MC_VERSIONS_BYTES = 4 * 1024

# What ``zipfile`` raises when a jar's own bytes do not read back (issue #3779),
# each reproduced with a jar that still opens as a zip: ``BadZipFile``,
# ``zlib.error`` for damaged member data, ``OSError`` for a seek before the start
# of the jar's file, ``EOFError`` for member data that runs past the end,
# ``RuntimeError`` for an encrypted member (and, as its ``NotImplementedError``
# subclass, an unsupported version), ``ValueError`` for a corrupt offset or a name
# flagged UTF-8 that is not (``UnicodeDecodeError``), and ``OverflowError`` for a
# zip64 offset of 2**63 or more. The read's own refusals are
# ``InvalidModJarError`` s, never one of these. An uploaded jar is read from the
# request's spool (issue #3365), and a fault reading that file is kept apart from
# these (``file_faults_kept_apart``): it fails the install, where taken for an
# unreadable jar it installed one with no manifest, a client-only mod on the
# server among them.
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

# Fabric/Quilt ids that are loader/runtime constraints, not real mod deps.
_FABRIC_RUNTIME_IDS = frozenset({"minecraft", "java", "fabricloader", "fabric"})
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

    ``side`` (issue #1308) is where the content is needed -- detected from the
    Fabric ``environment`` field; Forge/NeoForge and Paper side hints are
    unreliable, so they default to ``both`` (present everywhere).

    ``provides`` are the ids the jar provides beyond its own: the aliases its
    descriptor declares (Fabric/Quilt and ``plugin.yml`` ``provides``), then the
    id and the aliases of each mod nested in a Fabric jar (issue #4745), or the
    id of each Forge/NeoForge ``[[mods]]`` entry after the first (issue #4889),
    whose ``[[dependencies.<id>]]`` join the first's in ``dependencies``.

    ``provided_versions`` (issue #4743) maps the jar's own id and each id in
    ``provides`` to the versions declared for it: Fabric ``version``, Quilt
    ``quilt_loader.version``, the Forge/NeoForge ``[[mods]]`` entry's
    ``version``, whose ``${file.jarVersion}`` is read from the jar's
    ``Implementation-Version``. A nested mod's ids take the version that mod
    declares, and an id that the jar and its nested mods provide more than once
    lists each copy's version once (issue #4745). An id that is not in it has an
    unknown version: a copy declared none, or left it to a manifest attribute the
    jar does not carry, or declared one past the bounds :func:`add_copy` keeps. A
    Paper plugin's dependencies carry no range, so its version is not read.
    """

    mod_identifier: str
    provides: list[str] = field(default_factory=list)
    provided_versions: dict[str, list[str]] = field(default_factory=dict)
    mc_versions: list[str] = field(default_factory=list)
    dependencies: list[dict[str, object]] = field(default_factory=list)
    side: PluginSide = "both"

    @classmethod
    def empty(cls) -> ParsedManifest:
        """The result for a readable jar with no usable manifest."""

        return cls(mod_identifier="")


def parse_manifest(jar: bytes | BinaryIO, *, server_type: str) -> ParsedManifest:
    """Parse a jar's manifest into :class:`ParsedManifest` for ``server_type``.

    ``jar`` is the jar's bytes, or a binary file holding it, such as an upload's
    spool (issue #3365), which is read where it lies and never whole.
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
        # An id past its cap leaves the manifest with no identity (issue #5010).
        if result is not None and kept_mod_identifier(result.mod_identifier):
            if server_type in ("forge", "neoforge"):
                result = _with_jar_version(result, jar_manifest)
            elif manifest_name == _FABRIC_MANIFEST:
                result = _with_nested(result, nested)
            return stored_manifest(result)
    return ParsedManifest.empty()


def parse_manifest_at_ingest(jar: bytes | BinaryIO, *, loader: str) -> ParsedManifest:
    """Parse a jar at install time, never raising (issue #1307).

    ``loader`` is the Modrinth family string for the server's type
    (``fabric``/``forge``/``neoforge``/``paper``). The install path has already
    validated the ``.jar`` and bounded the upload size, and the loader is known
    from the server type regardless of the manifest -- so a jar that is not a
    readable zip (an :class:`InvalidModJarError`) must not block the install.
    Such a jar simply carries no parsed dependency metadata (empty result).
    """

    try:
        return parse_manifest(jar, server_type=loader)
    except InvalidModJarError:
        return ParsedManifest.empty()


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
    lines: list[str] = []
    for line in jar_manifest.splitlines():
        if not line:
            break
        if line.startswith(" ") and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    for line in lines:
        name, sep, value = line.partition(":")
        if sep and name.strip().lower() == "implementation-version":
            return value.strip() or None
    return None


# --- nested jars -------------------------------------------------------------
# A Fabric jar lists the jars nested in it under ``jars`` in its
# ``fabric.mod.json`` (Jar-in-Jar), and Fabric Loader loads each one's mod beside
# the jar's own (issue #4745). Fabric API ships its modules so.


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
            return [mod, *_nested_mods(inner, manifest, budget, depth=depth + 1)]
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
    (:func:`add_copy`): Fabric Loader loads one copy of an id, any one the
    requirements on it accept. No version is compared here.
    """

    provides = list(manifest.provides)
    listed = {manifest.mod_identifier, *provides}
    versions: dict[str, dict[str, None] | None] = {}
    for mod in (manifest, *nested):
        for pid in (mod.mod_identifier, *mod.provides):
            if pid not in listed:
                listed.add(pid)
                provides.append(pid)
            add_copy(versions, pid, mod.provided_versions.get(pid))
    return replace(
        manifest,
        provides=provides,
        provided_versions={
            pid: list(known) for pid, known in versions.items() if known is not None
        },
    )


# --- per-manifest parsers --------------------------------------------------
# Each returns None when its manifest is garbled or lacks an identity, so the
# caller can fall through to the next descriptor for the family.

# What ``json.loads`` / ``tomllib.loads`` raise for a garbled manifest:
# ``ValueError`` covers a decode error and an integer past the digit limit;
# ``RecursionError`` covers deep nesting (issue #4502).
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
        provided_versions=_versions(loader.get("version"), mod_id, provides),
        mc_versions=mc_versions,
        dependencies=dependencies,
    )


def _parse_forge_like(raw: str) -> ParsedManifest | None:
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
    # the jar provides beside it, at the version that entry declares (#4889).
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
    data = _parse_plugin_yaml(raw)
    name = data.get("name")
    if not isinstance(name, str) or not name:
        return None

    dependencies: list[dict[str, object]] = []
    for dep_name in _str_list(data.get("depend")):
        dependencies.append(_dep(dep_name, "", required=True))
    for dep_name in _str_list(data.get("softdepend")):
        dependencies.append(_dep(dep_name, "", required=False))

    api_version = data.get("api-version")
    mc_versions = [api_version] if isinstance(api_version, str) and api_version else []

    return ParsedManifest(
        mod_identifier=name,
        provides=_str_list(data.get("provides")),
        mc_versions=mc_versions,
        dependencies=dependencies,
        side="server",
    )


_PARSERS = {
    _FABRIC_MANIFEST: _parse_fabric,
    _QUILT_MANIFEST: _parse_quilt,
    _FORGE_MANIFEST: _parse_forge_like,
    _NEOFORGE_MANIFEST: _parse_forge_like,
    _PAPER_MANIFEST: _parse_paper,
    _BUKKIT_MANIFEST: _parse_paper,
}


# --- minimal plugin.yml parsing --------------------------------------------
# A Bukkit/Paper plugin.yml is flat YAML; we extract only the handful of keys we
# need (name, version, api-version, depend, softdepend). A targeted parser avoids
# adding a YAML dependency for these few scalar/list fields.


def _parse_plugin_yaml(raw: str) -> dict[str, object]:
    """Extract top-level scalar and list values from a flat ``plugin.yml``.

    Handles ``key: value`` scalars, ``key: [a, b]`` inline lists, and
    ``key:`` followed by ``  - item`` block lists -- the shapes Bukkit/Paper
    descriptors use for the fields we read. Unquoted trailing ``# ...`` comments
    are stripped from scalar and list values. Nested mappings and other YAML
    features are ignored.
    """

    result: dict[str, object] = {}
    lines = raw.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Only top-level keys (no leading indentation).
        if line[:1].isspace():
            continue
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        key = key.strip()
        rest = _strip_inline_comment(rest.strip())
        if rest:
            if rest.startswith("[") and rest.endswith("]"):
                result[key] = _parse_inline_list(rest)
            else:
                result[key] = _unquote(rest)
            continue
        # Block list: subsequent indented "- item" lines.
        items: list[str] = []
        while i < len(lines):
            nxt = lines[i]
            nxt_stripped = nxt.strip()
            if nxt_stripped.startswith("- "):
                items.append(_unquote(_strip_inline_comment(nxt_stripped[2:].strip())))
                i += 1
            elif nxt_stripped == "" or nxt_stripped.startswith("#"):
                i += 1
            elif nxt[:1].isspace():
                # An indented non-list line: not a list we understand; stop.
                break
            else:
                break
        if items:
            result[key] = items
    return result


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


# --- small helpers ---------------------------------------------------------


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
    exported entry through it (issue #5020), so both keep the same: nothing but
    :meth:`ParsedManifest.empty` for an own id past ``_MAX_MOD_ID_CHARS`` (issue
    #5010), and otherwise ``provides``, ``dependencies`` and ``mc_versions``
    within their caps (:func:`_kept_provides`, :func:`_kept_dependencies`,
    :func:`capped_dependencies`, :func:`_kept_mc_versions`), and
    ``provided_versions`` within its budget (:func:`_within_budget`), with no
    entry for an id left out of ``provides``.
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
            provided_versions={
                pid: versions
                for pid, versions in manifest.provided_versions.items()
                if pid not in left_out
            },
            dependencies=dependencies,
            mc_versions=_kept_mc_versions(manifest.mc_versions, jar=jar),
        )
    )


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
    another mod. A range past ``MAX_RANGE_CHARS`` is never compared (issue
    #4902), so a ``breaks`` with it is left out, and any other entry keeps its
    id with the range ``""``, which any version meets as it met that one. An
    imported entry may hold other values than strings, which are kept as they
    are. A warning says how many of each.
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
    past ``MAX_RANGE_CHARS`` already did (issue #4902).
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

    An id past the cap is dropped whole (issue #5010), with a warning that gives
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
    """The first ``_MAX_DEPENDENCY_ENTRIES`` of a jar's ``dependencies`` (#4994).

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
    """``manifest`` with ``provided_versions`` cut to its budget (issue #4901).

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
    """Map a Fabric ``environment`` value to a :data:`PluginSide` (issue #1308).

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


def _forge_required(entry: dict[str, object]) -> bool:
    """Whether a Forge/NeoForge dependency is required.

    Forge uses ``mandatory = true``; NeoForge replaced it with
    ``type = "required"``. A dependency with neither is treated as required
    (the conservative default -- flag a possibly-missing dep rather than hide it).
    """
    if "mandatory" in entry:
        return bool(entry.get("mandatory"))
    if "type" in entry:
        return entry.get("type") != "optional"
    return True


def _forge_conflict(entry: dict[str, object]) -> bool:
    """Whether a Forge/NeoForge dependency entry declares an incompatibility."""
    return entry.get("type") in _FORGE_CONFLICT_TYPES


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
