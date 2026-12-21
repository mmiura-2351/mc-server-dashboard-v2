"""The server type and version of an archive from elsewhere (issue #4988).

An import of an archive with no ``export_metadata.json`` takes its server type
and version from the request, and detects each one the request leaves out:

- :func:`detected_server_type`, the type, from the names of the members below
  R only;
- :func:`detected_mc_version`, the version, from ``Data.Version.Name`` in the
  world's ``level.dat`` (Minecraft Wiki, "Java Edition level format"), read
  from the members the import has spilled (:class:`~.files.ArchiveSpill`).

Both run on the archive-validation pool. What neither can tell is ``None``,
"not detected", which the import answers as the field it lacks.

``level.dat`` is the archive's, so its reader is held to bounds of its own
(:func:`level_dat_version`): it reads that one member, at most
:data:`MAX_LEVEL_DAT_BYTES` of it and as many inflated, in chunks; it walks the
NBT tags without building them, keeping only the one string it wants, and
passes at most :data:`MAX_NBT_TAGS` of them; and it follows at most
:data:`MAX_NBT_DEPTH` levels of nesting, the format's own maximum (Minecraft
Wiki, "NBT format"). Bytes it cannot read as such a file,
a Bedrock ``level.dat`` among them (little-endian and not gzipped), are "not
detected", never an error.
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Collection, Sequence
from pathlib import PurePosixPath
from typing import BinaryIO

from mc_server_dashboard_api.servers.application.files import (
    ArchiveSpill,
    SpilledMember,
)
from mc_server_dashboard_api.servers.domain.server_properties import _reading
from mc_server_dashboard_api.servers.domain.value_objects import ServerType

# What marks a server folder as a type, by a member's path below R: the first
# rule a member matches decides, and a rule of ``None`` leaves the type
# undetected. A folder that matches none is vanilla.
#
# - NeoForge, whose type is left to the request, and Quilt, which the platform
#   does not run: NeoForge's own libraries, ``neoforge`` (the Worker's launch glob,
#   ``worker/.../execution/launch.go``), the ``forge`` of NeoForge 1.20.1 and
#   ``fancymodloader`` (their installers' ``install_profile.json``), and
#   Quilt's launch jar and loader library (``InstallServer``,
#   QuiltMC/quilt-installer). Without the rule a folder of either with no mods
#   would read as vanilla. Not the whole of ``libraries/net/neoforged/``:
#   Paper 1.20.6 to 1.21.11 unpack their plugin remapper's libraries there
#   (``META-INF/libraries.list`` of the server jar).
# - Forge: its libraries, or a legacy launch jar at the root (the Worker's
#   globs, ``launch.go``).
# - Fabric: the properties file Fabric Loader's launcher writes when it is the
#   jar started (``FabricServerLauncher``, FabricMC/fabric-loader), or the
#   loader library both of Fabric's installers download (``ServerInstaller``,
#   FabricMC/fabric-installer). The server launcher Fabric offers now writes
#   no properties file.
# - Paper: ``bukkit.yml`` (PaperMC's configuration reference). Spigot and
#   Purpur write it too, and read as Paper, the type that runs their plugins.
# - Any jar in ``mods/`` or ``plugins/``, at any depth: a folder that loads
#   mods or plugins, of a type the rules above did not find.
_NEOFORGE_LIBRARIES = (
    "libraries/net/neoforged/neoforge/",
    "libraries/net/neoforged/forge/",
    "libraries/net/neoforged/fancymodloader/",
)
_QUILT_LIBRARIES = "libraries/org/quiltmc/quilt-loader/"
_QUILT_LAUNCH_JAR = "quilt-server-launch.jar"
_FORGE_LIBRARIES = "libraries/net/minecraftforge/forge/"
_FABRIC_PROPERTIES = "fabric-server-launcher.properties"
_FABRIC_LIBRARIES = "libraries/net/fabricmc/fabric-loader/"
_BUKKIT_YML = "bukkit.yml"
_CONTENT_DIRS = ("mods/", "plugins/")
_JAR_SUFFIXES = (".jar", ".jar.disabled")

_PROPERTIES = "server.properties"
_DEFAULT_LEVEL_NAME = "world"
_LEVEL_DAT = "level.dat"


def _is_neoforge_or_quilt(path: str) -> bool:
    return path.startswith((*_NEOFORGE_LIBRARIES, _QUILT_LIBRARIES)) or (
        path == _QUILT_LAUNCH_JAR
    )


def _is_forge(path: str) -> bool:
    # ``forge-*.jar`` at the root, as Go's ``filepath.Glob`` matches it.
    return path.startswith(_FORGE_LIBRARIES) or (
        "/" not in path
        and path.startswith("forge-")
        and path.endswith(".jar")
        and len(path) >= len("forge-.jar")
    )


def _is_fabric(path: str) -> bool:
    return path == _FABRIC_PROPERTIES or path.startswith(_FABRIC_LIBRARIES)


def _is_bukkit(path: str) -> bool:
    return path == _BUKKIT_YML


def _is_content_jar(path: str) -> bool:
    return path.startswith(_CONTENT_DIRS) and path.lower().endswith(_JAR_SUFFIXES)


_TYPE_RULES = (
    (_is_neoforge_or_quilt, None),
    (_is_forge, ServerType.FORGE),
    (_is_fabric, ServerType.FABRIC),
    (_is_bukkit, ServerType.PAPER),
    (_is_content_jar, None),
)


def detected_server_type(paths: Collection[str]) -> ServerType | None:
    """The type of the server folder whose files lie at ``paths``, ``None``
    when it is not detected.

    ``paths`` are the paths below R of an archive's files. Only a server
    folder, one with ``server.properties``, has a type to detect: a world does
    not say what ran it. The rules (:data:`_TYPE_RULES`) are tried in order,
    and the first any path matches decides.
    """

    if _PROPERTIES not in paths:
        return None
    for matches, server_type in _TYPE_RULES:
        if any(matches(path) for path in paths):
            return server_type
    return ServerType.VANILLA


def detected_mc_version(
    spill: ArchiveSpill, writes: Sequence[tuple[str, SpilledMember]]
) -> str | None:
    """The version the world of ``writes`` was last saved by, ``None`` when it
    is not detected.

    ``writes`` are the members an import writes, each with its path, the last
    of a path the one written (:func:`~.export_import._spill_writes`). The
    world is the folder the written ``server.properties`` names in
    ``level-name``, ``world`` without one or without the key, as a world's
    members are written under ``world/``. Its ``level.dat`` is read by
    :func:`level_dat_version`. ``level-name`` is only looked up among the
    paths written, never opened as a path. The dry run has held
    ``server.properties`` to 4 MiB, and the file is read as a server of 1.20
    or later reads it: as UTF-8 when it is UTF-8, and as latin-1 otherwise.
    """

    written = dict(writes)
    level_name = _DEFAULT_LEVEL_NAME
    properties = written.get(_PROPERTIES)
    if properties is not None:
        values = _reading(spill.read(properties), utf8=True).get("level-name")
        if values:
            level_name = values[-1]
    level_dat = written.get(str(PurePosixPath(level_name, _LEVEL_DAT)))
    if level_dat is None:
        return None
    return level_dat_version(spill.open(level_dat))


# The most bytes the reader takes from ``level.dat``, and the most it inflates
# them to. A level.dat is a few KiB: the one a world saved in single player,
# its player's inventory included, inflates to tens of KiB.
MAX_LEVEL_DAT_BYTES = 16 * 1024 * 1024
# The deepest the NBT nests, the root compound at level 1 (Minecraft Wiki,
# "NBT format": the game refuses a file nested deeper than 512).
MAX_NBT_DEPTH = 512
# The most payloads the walk passes. A byte of the file can hold one, and each
# costs the pool's thread about half a microsecond: 16 MiB of empty compounds,
# 16 KiB gzipped, held it for 6.8 s, and no file measured holds it for more
# than 0.61 s at this cap. A vanilla server's level.dat holds a few hundred,
# and a Forge server's some thousands.
MAX_NBT_TAGS = 1_000_000
# What the reader reads and inflates at a time.
_CHUNK_BYTES = 64 * 1024
# gzip only (``wbits`` 16 + 15): a level.dat is a gzip stream.
_GZIP_WBITS = 16 + zlib.MAX_WBITS

# The NBT tag ids (Minecraft Wiki, "NBT format").
_END = 0
_BYTE = 1
_SHORT = 2
_INT = 3
_LONG = 4
_FLOAT = 5
_DOUBLE = 6
_BYTE_ARRAY = 7
_STRING = 8
_LIST = 9
_COMPOUND = 10
_INT_ARRAY = 11
_LONG_ARRAY = 12
# The bytes of a payload of fixed size, and of an item of an array.
_FIXED_BYTES = {_BYTE: 1, _SHORT: 2, _INT: 4, _LONG: 8, _FLOAT: 4, _DOUBLE: 8}
_ARRAY_ITEM_BYTES = {_BYTE_ARRAY: 1, _INT_ARRAY: 4, _LONG_ARRAY: 8}

# Where the version is: the root compound's ``Data`` compound, its ``Version``
# compound, and that one's ``Name`` string.
_VERSION_PATH = ((b"Data", _COMPOUND), (b"Version", _COMPOUND), (b"Name", _STRING))

# A frame of the walk's stack: a compound's, or a list's of this item tag.
_IN_COMPOUND = -1

_U16 = struct.Struct(">H")
_I32 = struct.Struct(">i")


class _NotDetected(Exception):
    """The bytes are not a level.dat the reader reads within its bounds."""


class _Gunzipped:
    """The inflated bytes of a gzip stream, read in order a chunk at a time.

    At most :data:`MAX_LEVEL_DAT_BYTES` are read and as many inflated, and the
    bytes taken are dropped, so what it holds is a chunk and the bytes of one
    request. A stream that is cut short, that ends before the bytes asked
    for, or that passes a bound is :class:`_NotDetected`; one that is no gzip
    is ``zlib.error``.
    """

    def __init__(self, raw: BinaryIO) -> None:
        self._raw = raw
        self._inflate = zlib.decompressobj(_GZIP_WBITS)
        self._read = 0
        self._inflated = 0
        self._buffer = b""
        self._at = 0

    def _more(self) -> None:
        """Add the next inflated chunk to what is left of the buffer."""

        while True:
            if self._inflate.eof:
                raise _NotDetected
            data = self._inflate.unconsumed_tail
            if not data:
                data = self._raw.read(
                    min(_CHUNK_BYTES, MAX_LEVEL_DAT_BYTES + 1 - self._read)
                )
                self._read += len(data)
                if self._read > MAX_LEVEL_DAT_BYTES:
                    raise _NotDetected
            # With no input left, this takes what zlib still holds.
            piece = self._inflate.decompress(
                data, min(_CHUNK_BYTES, MAX_LEVEL_DAT_BYTES + 1 - self._inflated)
            )
            if piece:
                self._inflated += len(piece)
                if self._inflated > MAX_LEVEL_DAT_BYTES:
                    raise _NotDetected
                self._buffer = self._buffer[self._at :] + piece
                self._at = 0
                return
            if not data:
                raise _NotDetected

    def take(self, size: int) -> bytes:
        """The next ``size`` bytes, ``size`` at most a string's 65,535."""

        while len(self._buffer) - self._at < size:
            self._more()
        start = self._at
        self._at += size
        return self._buffer[start : self._at]

    def skip(self, size: int) -> None:
        """Pass the next ``size`` bytes, inflated a chunk at a time."""

        if size > MAX_LEVEL_DAT_BYTES:
            raise _NotDetected
        while size > len(self._buffer) - self._at:
            size -= len(self._buffer) - self._at
            self._buffer, self._at = b"", 0
            self._more()
        self._at += size

    def byte(self) -> int:
        if self._at >= len(self._buffer):
            self._more()
        self._at += 1
        return self._buffer[self._at - 1]

    def u16(self) -> int:
        value: int = _U16.unpack(self.take(2))[0]
        return value

    def length(self) -> int:
        """A length: a signed 32-bit integer, refused when negative."""

        value: int = _I32.unpack(self.take(4))[0]
        if value < 0:
            raise _NotDetected
        return value


def level_dat_version(raw: BinaryIO) -> str | None:
    """``Data.Version.Name`` of the ``level.dat`` read from ``raw``, ``None``
    when it is not detected.

    A world saved before Minecraft 1.9 has no ``Version``, and bytes that are
    no gzipped big-endian NBT within the bounds of :class:`_Gunzipped` and
    :class:`_Walk` are no level.dat this reads. The name is the one the file
    holds: a snapshot's, or one no catalog lists, too. A fault reading ``raw``
    is raised as it was.
    """

    try:
        return _Walk(_Gunzipped(raw)).version_name()
    except (_NotDetected, zlib.error, UnicodeDecodeError):
        return None


class _Walk:
    """A walk of the NBT of ``data`` to ``Data.Version.Name``.

    It builds no tag and keeps no value but the name: each other payload is
    passed as it is read. It follows the compounds and lists it passes on a
    stack, not by recursion. It refuses (:class:`_NotDetected`) a payload that
    would nest past :data:`MAX_NBT_DEPTH`, an unknown tag, a negative length,
    a list of items with no payload (``TAG_End``) that claims any, and more
    payloads than :data:`MAX_NBT_TAGS`. A length is passed at once: a list of
    fixed-size items is skipped in one, and a list of other items may claim no
    more items than the reader inflates bytes, as each takes one at least.
    """

    def __init__(self, data: _Gunzipped) -> None:
        self._data = data
        self._tags_left = MAX_NBT_TAGS

    def version_name(self) -> str | None:
        data = self._data
        if data.byte() != _COMPOUND:
            return None
        data.skip(data.u16())
        for depth, (name, tag) in enumerate(_VERSION_PATH, start=1):
            if not self._find(name, tag, depth):
                return None
        return data.take(data.u16()).decode("utf-8")

    def _find(self, name: bytes, wanted: int, depth: int) -> bool:
        """Read the entries of the compound at ``depth`` up to the one named
        ``name`` of tag ``wanted``, passing every other, and stop at its
        payload; ``False`` when the compound ends first."""

        data = self._data
        while True:
            tag = data.byte()
            if tag == _END:
                return False
            size = data.u16()
            if tag == wanted and size == len(name):
                if data.take(size) == name:
                    return True
            else:
                data.skip(size)
            self._skip(tag, depth + 1)

    def _skip(self, tag: int, depth: int) -> None:
        """Pass one payload of ``tag`` at nesting ``depth``."""

        data = self._data
        stack: list[list[int]] = []
        while True:
            self._tags_left -= 1
            if self._tags_left < 0:
                raise _NotDetected
            fixed = _FIXED_BYTES.get(tag)
            if fixed is not None:
                data.skip(fixed)
            elif tag == _STRING:
                data.skip(data.u16())
            elif tag in _ARRAY_ITEM_BYTES:
                data.skip(data.length() * _ARRAY_ITEM_BYTES[tag])
            elif tag == _LIST or tag == _COMPOUND:
                if depth + len(stack) > MAX_NBT_DEPTH:
                    raise _NotDetected
                if tag == _COMPOUND:
                    stack.append([_IN_COMPOUND, 0])
                else:
                    item = data.byte()
                    count = data.length()
                    item_bytes = _FIXED_BYTES.get(item)
                    if item_bytes is not None:
                        data.skip(count * item_bytes)
                    elif count > 0:
                        if item == _END or count > MAX_LEVEL_DAT_BYTES:
                            raise _NotDetected
                        stack.append([item, count])
            else:
                raise _NotDetected
            # The next payload to pass, or the end of the outermost one.
            while True:
                if not stack:
                    return
                frame = stack[-1]
                if frame[0] == _IN_COMPOUND:
                    tag = data.byte()
                    if tag == _END:
                        stack.pop()
                        continue
                    data.skip(data.u16())
                    break
                if frame[1] == 0:
                    stack.pop()
                    continue
                frame[1] -= 1
                tag = frame[0]
                break
