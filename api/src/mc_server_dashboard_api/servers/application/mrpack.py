"""The Modrinth modpack format, ``.mrpack``, as a creation reads it (issue #4987)
and the client modpack writes it (issue #4990).

A ``.mrpack`` is a ZIP with ``modrinth.index.json`` at its root. The index
names the game version and the loader in ``dependencies``, and lists the files
to download in ``files``. Beside it, ``overrides/`` is copied onto the instance,
and then ``server-overrides/`` over it, on a server only. ``client-overrides/``
is a client's. Format: https://support.modrinth.com/en/articles/8802351

This module reads the index and checks its shape, and writes the index of a
client's pack. It is pure but for the read of the archive, which runs on the
archive-validation pool.
"""

from __future__ import annotations

import json
import re
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import BinaryIO
from urllib.parse import urlsplit

from mc_server_dashboard_api.servers.application.client_modpack_zip import ClientJar
from mc_server_dashboard_api.servers.application.files import _ZIP_READ_ERRORS
from mc_server_dashboard_api.servers.application.zip_entries import (
    file_faults_kept_apart,
    open_member,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import CatalogFile
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    InvalidFilePathError,
    InvalidModpackIndexError,
    ModpackHostNotAllowedError,
    ModpackTooLargeError,
    UnreadableArchiveError,
    UnsupportedModpackLoaderError,
)
from mc_server_dashboard_api.servers.domain.value_objects import ServerType

INDEX_FILENAME = "modrinth.index.json"

# The archive folders a server takes files from, in the order they apply: a
# later one's file replaces an earlier one's at the same path.
OVERRIDE_FOLDERS = ("overrides", "server-overrides")

# The index is read in chunks, and refused once past this: the import reads its
# descriptor so. The largest index of the 14 packs measured took 0.3 MiB.
MAX_INDEX_BYTES = 2 * 1024 * 1024
_INDEX_CHUNK_BYTES = 16 * 1024

# The most files an index may list. The 14 packs measured list at most 546.
MAX_INDEX_FILES = 2000

# The dependency ids of a loader a pack can make a server of, with its type.
# Quilt has no server type, a NeoForge pack is not taken, and no other id is
# known to be safe to leave out, so a pack with any other id is refused.
LOADER_SERVER_TYPES = {
    "fabric-loader": ServerType.FABRIC,
    "forge": ServerType.FORGE,
}

# The host a file may be downloaded from (decision D5 of issue #4987): every
# file of the 14 packs measured was on it.
ALLOWED_DOWNLOAD_HOST = "cdn.modrinth.com"

# The longest download URL taken. A CDN URL is under 1,000 characters even for
# a file name of 255 bytes, each percent-encoded. The HTTP client refuses a URL
# over 65,536, and the download sends the URL with the CDN's address in it.
MAX_DOWNLOAD_URL_CHARS = 8192

_SHA512 = re.compile(r"[0-9a-fA-F]{128}")
_SHA1 = re.compile(r"[0-9a-fA-F]{40}")
_DRIVE = re.compile(r"[A-Za-z]:")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class MrpackFile:
    """One entry of the index's ``files``.

    ``path`` is normalized. ``sha512`` is lowercase hex, as Modrinth's lookup
    and :func:`hashlib.sha512` give it. ``client`` and ``server`` are the
    entry's ``env`` values, ``None`` for one it does not give or that is no
    string.
    """

    path: str
    sha512: str
    urls: tuple[str, ...]
    size: int
    client: str | None
    server: str | None


@dataclass(frozen=True)
class MrpackIndex:
    """A checked index: the pack, the server it needs, and its files.

    ``loader`` is the pack's dependency id for its loader and
    ``loader_version`` the build it names, which the server does not run
    (decision D3 of issue #4987).
    """

    name: str
    version_id: str
    minecraft: str
    server_type: ServerType
    loader: str
    loader_version: str
    files: list[MrpackFile]


def read_index(content: BinaryIO, *, max_bytes: int = MAX_INDEX_BYTES) -> bytes:
    """The bytes of the index at the archive's root, read in bounded chunks.

    No index is :class:`InvalidModpackIndexError`, one past ``max_bytes``
    :class:`ModpackTooLargeError`, and a body the zip reader fails on
    :class:`UnreadableArchiveError`.
    """

    with file_faults_kept_apart(content) as archive:
        try:
            with zipfile.ZipFile(archive) as zf:
                try:
                    info = zf.getinfo(INDEX_FILENAME)
                except KeyError as exc:
                    raise InvalidModpackIndexError("no index") from exc
                raw = bytearray()
                with open_member(zf, archive, info) as reader:
                    while chunk := reader.read(_INDEX_CHUNK_BYTES):
                        raw += chunk
                        if len(raw) > max_bytes:
                            raise ModpackTooLargeError("index too large")
        except _ZIP_READ_ERRORS as exc:
            raise UnreadableArchiveError("modpack archive") from exc
    return bytes(raw)


def parse_index(raw: bytes, *, max_files: int = MAX_INDEX_FILES) -> MrpackIndex:
    """The index ``raw``, checked.

    A shape the format does not allow is :class:`InvalidModpackIndexError`, a
    file path that leaves the instance :class:`InvalidFilePathError`, more
    files than ``max_files`` :class:`ModpackTooLargeError`, and a pack that is
    not for exactly one of Fabric and Forge, the only loaders a modpack
    installs for, :class:`UnsupportedModpackLoaderError`.
    """

    # ``RecursionError`` is JSON nested deeper than the parser goes.
    try:
        index = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise InvalidModpackIndexError("index is not JSON") from exc
    if not isinstance(index, dict):
        raise InvalidModpackIndexError("index is not an object")
    version = index.get("formatVersion")
    if type(version) is not int or version != 1:
        raise InvalidModpackIndexError("formatVersion is not 1")
    if index.get("game") != "minecraft":
        raise InvalidModpackIndexError("game is not minecraft")
    name = _text(index.get("name"), "name")
    version_id = _text(index.get("versionId"), "versionId")
    dependencies = index.get("dependencies")
    if not isinstance(dependencies, dict):
        raise InvalidModpackIndexError("dependencies is not an object")
    versions = {
        _text(key, "dependency id"): _text(value, "dependency version")
        for key, value in dependencies.items()
    }
    if "minecraft" not in versions:
        raise InvalidModpackIndexError("no minecraft dependency")
    loaders = sorted(key for key in versions if key != "minecraft")
    if len(loaders) != 1 or loaders[0] not in LOADER_SERVER_TYPES:
        raise UnsupportedModpackLoaderError(loaders)
    entries = index.get("files")
    if not isinstance(entries, list):
        raise InvalidModpackIndexError("files is not a list")
    if len(entries) > max_files:
        raise ModpackTooLargeError(f"{len(entries)} files")
    files = [_file(entry) for entry in entries]
    if len({file.path for file in files}) != len(files):
        raise InvalidModpackIndexError("two files share a path")
    return MrpackIndex(
        name=name,
        version_id=version_id,
        minecraft=versions["minecraft"],
        server_type=LOADER_SERVER_TYPES[loaders[0]],
        loader=loaders[0],
        loader_version=versions[loaders[0]],
        files=files,
    )


def instance_path(path: str) -> str:
    """``path``, normalized, or :class:`InvalidFilePathError` if it leaves the
    instance.

    The format's rule for a file's path: relative, with ``/`` separators only,
    so no ``\\``, no leading ``/``, no ``..`` part and no drive name. Applied to
    each path of ``files`` and to each override once its folder is taken off.
    """

    parts = path.split("/")
    if (
        not path
        or "\\" in path
        or path.startswith("/")
        or ".." in parts
        or _DRIVE.match(parts[0])
    ):
        raise InvalidFilePathError(path)
    return str(PurePosixPath(path))


def override_path(member: str) -> tuple[int, str] | None:
    """Where an archive member lands, or ``None`` when a server takes none.

    The landing path is ``member`` without its override folder, checked by
    :func:`instance_path`, beside the folder's place in
    :data:`OVERRIDE_FOLDERS`.
    """

    folder, _, rest = member.partition("/")
    if folder not in OVERRIDE_FOLDERS or not rest:
        return None
    return OVERRIDE_FOLDERS.index(folder), instance_path(rest)


def download_url(urls: tuple[str, ...]) -> str:
    """The first of a file's ``urls`` that :func:`is_download_url` takes.

    A file with none is :class:`ModpackHostNotAllowedError`, naming the host
    of its first URL.
    """

    for url in urls:
        if is_download_url(url):
            return url
    try:
        host = urlsplit(urls[0]).hostname or ""
    except ValueError:
        host = ""
    raise ModpackHostNotAllowedError(host)


def is_download_url(url: str) -> bool:
    """Whether ``url`` is HTTPS on the allowed host.

    A URL over :data:`MAX_DOWNLOAD_URL_CHARS`, one with a control character, or
    one whose host or port does not parse, is not: the download could not send
    it. A pack this module writes lists a file only at such a URL, so the
    creation can read it back (issue #4990).
    """

    if len(url) > MAX_DOWNLOAD_URL_CHARS or _CONTROL.search(url):
        return False
    try:
        parts = urlsplit(url)
        # Parsed only when read: a port that does not parse is refused here
        # rather than by the download.
        parts.port  # noqa: B018
    except ValueError:
        return False
    return parts.scheme == "https" and parts.hostname == ALLOWED_DOWNLOAD_HOST


def _file(entry: object) -> MrpackFile:
    if not isinstance(entry, dict):
        raise InvalidModpackIndexError("file entry is not an object")
    path = instance_path(_text(entry.get("path"), "file path"))
    hashes = entry.get("hashes")
    sha512 = hashes.get("sha512") if isinstance(hashes, dict) else None
    if not isinstance(sha512, str) or not _SHA512.fullmatch(sha512):
        raise InvalidModpackIndexError(f"no SHA-512 for {path!r}")
    urls = entry.get("downloads")
    if not isinstance(urls, list) or not urls:
        raise InvalidModpackIndexError(f"no download URL for {path!r}")
    size = entry.get("fileSize")
    if type(size) is not int or size < 0:
        raise InvalidModpackIndexError(f"no size for {path!r}")
    env = entry.get("env")
    client = env.get("client") if isinstance(env, dict) else None
    server = env.get("server") if isinstance(env, dict) else None
    return MrpackFile(
        path=path,
        sha512=sha512.lower(),
        urls=tuple(_text(url, "download URL") for url in urls),
        size=size,
        client=client if isinstance(client, str) else None,
        server=server if isinstance(server, str) else None,
    )


def _text(value: object, what: str) -> str:
    """``value`` if it is a string UTF-8 can encode, which the answer echoes."""

    if not isinstance(value, str):
        raise InvalidModpackIndexError(f"{what} is not a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvalidModpackIndexError(f"{what} is not text") from exc
    return value


# --- Writing a client's pack (issue #4990) ---------------------------------

MEDIA_TYPE = "application/x-modrinth-modpack+zip"

# The dependency id of each server type's loader: the map the reader takes a
# server type from, read the other way.
LOADER_IDS = {
    server_type: loader for loader, server_type in LOADER_SERVER_TYPES.items()
}

# What a pack gives a client mod of each side: its ``env``, and the folder its
# jar goes under when the pack embeds the bytes. A launcher copies
# ``overrides/`` onto every instance, and ``client-overrides/`` onto a client's
# only.
_CLIENT_SIDES: dict[str, tuple[dict[str, str], str]] = {
    "both": ({"client": "required", "server": "required"}, "overrides"),
    "client": ({"client": "required", "server": "unsupported"}, "client-overrides"),
}


@dataclass(frozen=True)
class ClientPack:
    """A client's pack: its index, and the jars it embeds, each an archive
    member beside the content address of its bytes."""

    index: bytes
    embedded: list[tuple[str, str]]


def write_client_pack(
    server: Server,
    *,
    version_id: str,
    loader_version: str,
    jars: list[ClientJar],
    hosted: dict[str, CatalogFile],
) -> ClientPack:
    """The pack of a server's client ``jars``, for its loader at ``loader_version``.

    ``hosted`` is Modrinth's file of each SHA-512 it knows. A jar whose row's
    SHA-512 is there, as a file the index can list (:func:`_listable`), is
    listed in the index's ``files``: the launcher downloads it and checks both
    hashes. Any other jar is embedded, under the folder its side gives it, at
    the path it takes in the instance. Either way the path is the jar's, so a
    listed and an embedded jar never land on one path.
    """

    files: list[dict[str, object]] = []
    embedded: list[tuple[str, str]] = []
    for jar in jars:
        env, folder = _CLIENT_SIDES[jar.plugin.side]
        sha512 = jar.plugin.checksum_sha512
        file = hosted.get(sha512) if sha512 is not None else None
        if file is not None and _listable(file):
            files.append(
                {
                    "path": jar.path,
                    "hashes": {"sha1": file.sha1, "sha512": file.sha512},
                    "env": env,
                    "downloads": [file.url],
                    "fileSize": file.size,
                }
            )
        else:
            embedded.append((f"{folder}/{jar.path}", jar.sha256))
    index = {
        "formatVersion": 1,
        "game": "minecraft",
        "versionId": version_id,
        "name": server.name.value,
        "files": files,
        "dependencies": {
            "minecraft": server.mc_version,
            LOADER_IDS[server.server_type]: loader_version,
        },
    }
    return ClientPack(index=json.dumps(index).encode(), embedded=embedded)


def _listable(file: CatalogFile) -> bool:
    """Whether the index can list ``file``: at a URL :func:`is_download_url`
    takes, with a size above 0 and both hashes, which a launcher checks.

    The catalog's answer is not checked for these fields, so an answer that
    lacks one embeds the jar rather than writing an entry no reader takes.
    """

    return (
        is_download_url(file.url)
        and type(file.size) is int
        and file.size > 0
        and isinstance(file.sha1, str)
        and _SHA1.fullmatch(file.sha1) is not None
        and _SHA512.fullmatch(file.sha512) is not None
    )
