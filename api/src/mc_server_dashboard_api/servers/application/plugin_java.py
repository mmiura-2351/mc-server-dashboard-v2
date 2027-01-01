"""Refuse a Paper plugin's jar that needs a newer Java than its server may run on.

Paper starts a plugin by the classes its descriptor names: ``main`` in a
``plugin.yml``; ``main``, ``bootstrapper`` and ``loader`` in a ``paper-plugin.yml``,
which Paper reads only from a 1.19.3 build on, and then in place of a
``plugin.yml`` beside it. A class file records the Java it was compiled for,
class-file major N being Java N - 44, and a JVM older than that refuses to load it.
So an install refuses a jar when the descriptor Paper reads for the server's
Minecraft version names a class compiled for a newer Java than every Java the
platform may run that version on (:func:`java_majors_for`).

A jar that does not read as a zip, lacks the descriptor Paper reads, names no class
in it, or whose named classes are all missing or do not read as class files gives
no verdict, and the install goes on, as the manifest parser lets such a jar through
(``parse_manifest_at_ingest``).

The error is defined here rather than in ``errors.py``, and the manifest parser does
not import this module: a change to any module it imports changes
``MANIFEST_PARSER``, which reads every stored plugin row again
(``manifest_parser_digest.py``), and this verdict is not stored.
"""

from __future__ import annotations

import io
import zipfile
from typing import BinaryIO

from mc_server_dashboard_api.servers.application.plugin_manifest import (
    _BUKKIT_MANIFEST,
    _JAR_METHODS,
    _MAX_ENTRY_COUNT,
    _PAPER_MANIFEST,
    _ZIP_READ_ERRORS,
    _entry,
    _parse_plugin_yaml,
    _read_entry_chunked,
)
from mc_server_dashboard_api.servers.application.zip_entries import (
    file_faults_kept_apart,
    has_more_entries_than,
)
from mc_server_dashboard_api.servers.domain.errors import (
    InvalidModJarError,
    ServerError,
)
from mc_server_dashboard_api.servers.domain.java_runtime import (
    java_majors_for,
    parse_minecraft_version,
)
from mc_server_dashboard_api.servers.domain.value_objects import ServerType

# Each descriptor Paper reads, with its keys that name a class it loads to start
# the plugin.
_CLASS_KEYS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (_PAPER_MANIFEST, ("main", "bootstrapper", "loader")),
    (_BUKKIT_MANIFEST, ("main",)),
)

# Paper reads a paper-plugin.yml from the build that added Paper plugins
# (PaperMC/Paper#8108), 1.19.3 build 405: its paper-api is the first to carry
# io.papermc.paper.plugin.bootstrap. The last 1.19.2 build and 1.19.3 build 404
# carry none of it, and every 1.19.4 build comes after, so on 1.19.3 a server may
# read either descriptor.
_NEWEST_WITHOUT_PAPER_PLUGINS = (1, 19, 2)
_OLDEST_WITH_PAPER_PLUGINS = (1, 19, 4)

_CLASS_MAGIC = b"\xca\xfe\xba\xbe"
# A class file's major version less this is the Java it was compiled for.
_JAVA_FROM_MAJOR = 44


class PluginJavaIncompatibleError(ServerError):
    """A Paper plugin's jar needs a newer Java than the server may run on.

    A class the descriptor Paper reads names is compiled for :attr:`required_java`,
    newer than :attr:`server_java`, the newest Java the platform may run the
    server's Minecraft version on. The edge maps this to 422
    ``plugin_java_incompatible`` with both numbers.
    """

    def __init__(self, *, required_java: int, server_java: int) -> None:
        super().__init__(f"needs Java {required_java}, server runs Java {server_java}")
        self.required_java = required_java
        self.server_java = server_java


def refuse_newer_java(
    jar: bytes | BinaryIO, *, server_type: ServerType, mc_version: str
) -> None:
    """Raise :class:`PluginJavaIncompatibleError` for a jar the server cannot load.

    Only a Paper server is checked. ``jar`` is the jar's bytes, or a binary file
    holding it, such as an upload's spool; a fault reading that file is raised as
    the ``OSError`` it is. A Minecraft version that does not parse gives no verdict:
    no runtime is selected for it either.
    """

    if server_type is not ServerType.PAPER:
        return
    try:
        version = parse_minecraft_version(mc_version)
        server_java = max(java_majors_for(mc_version))
    except ValueError:
        return
    required = _required_java(descriptor_javas(jar), version)
    if required is not None and required > server_java:
        raise PluginJavaIncompatibleError(
            required_java=required, server_java=server_java
        )


def _required_java(
    javas: dict[str, int | None], version: tuple[int, int, int]
) -> int | None:
    """The Java the descriptor Paper reads on ``version`` needs, from ``javas``.

    On 1.19.3, whose builds differ in what they read, the least of the two readings:
    the jar is refused only when neither loads. ``None`` when a descriptor the
    server may read gives no verdict.
    """

    paper_first = _PAPER_MANIFEST if _PAPER_MANIFEST in javas else _BUKKIT_MANIFEST
    if version <= _NEWEST_WITHOUT_PAPER_PLUGINS:
        read = [_BUKKIT_MANIFEST]
    elif version < _OLDEST_WITH_PAPER_PLUGINS:
        read = [_BUKKIT_MANIFEST, paper_first]
    else:
        read = [paper_first]
    readings = [javas.get(descriptor) for descriptor in read]
    if any(java is None for java in readings):
        return None
    return min(java for java in readings if java is not None)


def descriptor_javas(jar: bytes | BinaryIO) -> dict[str, int | None]:
    """Each Paper descriptor the jar has, with the newest Java its classes need.

    A descriptor maps to the newest Java a class it names is compiled for, or to
    ``None`` when none of them reads as a class file. A jar that does not read as a
    zip has none.
    """

    source = io.BytesIO(jar) if isinstance(jar, bytes) else jar
    with file_faults_kept_apart(source) as archive:
        if not zipfile.is_zipfile(archive):
            return {}
        if has_more_entries_than(archive, _MAX_ENTRY_COUNT):
            return {}
        try:
            with zipfile.ZipFile(archive) as zf:
                return _descriptor_javas(zf)
        except InvalidModJarError:
            return {}
        except _ZIP_READ_ERRORS:
            return {}


def _descriptor_javas(zf: zipfile.ZipFile) -> dict[str, int | None]:
    javas: dict[str, int | None] = {}
    for descriptor, keys in _CLASS_KEYS:
        if _entry(zf, descriptor) is None:
            continue
        data = _parse_plugin_yaml(_read_entry_chunked(zf, descriptor), levels=0)
        named = [_class_java(zf, data.get(key)) for key in keys]
        javas[descriptor] = max(
            (java for java in named if java is not None), default=None
        )
    return javas


def _class_java(zf: zipfile.ZipFile, class_name: object) -> int | None:
    """The Java the class ``class_name`` is compiled for, or ``None``."""

    if not isinstance(class_name, str) or not class_name:
        return None
    info = _entry(zf, class_name.replace(".", "/") + ".class")
    if info is None or info.compress_type not in _JAR_METHODS:
        return None
    with zf.open(info) as f:
        header = f.read(8)
    if len(header) < 8 or header[:4] != _CLASS_MAGIC:
        return None
    return int.from_bytes(header[6:8], "big") - _JAVA_FROM_MAJOR
