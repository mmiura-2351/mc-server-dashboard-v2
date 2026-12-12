"""Validate and normalize a Minecraft resource pack zip (issue #1192).

Minecraft requires ``pack.mcmeta`` at the zip root. Common user-created zips
wrap everything under a subdirectory. This module detects the structure and
normalizes it so the pack works when served to clients.

The pack is read from a file, the upload's spool, and a pack nested in it or
repacked is written to a temporary file, each a chunk at a time, so no entry is
ever held whole (issue #3365).
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import time
import zipfile
from typing import IO, BinaryIO

from mc_server_dashboard_api.servers.application.files import _ZIP_READ_ERRORS
from mc_server_dashboard_api.servers.application.zip_entries import (
    file_faults_kept_apart,
    has_more_entries_than,
)
from mc_server_dashboard_api.servers.domain.errors import InvalidResourcePackError

# Safety limits.
_MAX_DECOMPRESSED_BYTES = 512 * 1024 * 1024  # 512 MiB
_MAX_ENTRY_COUNT = 10_000
_MAX_ZIP_IN_ZIP_DEPTH = 3
_CHUNK_SIZE = 64 * 1024  # 64 KiB

# The most ``pack.mcmeta`` may hold, read whole to be parsed. It is a small JSON
# descriptor, a few hundred bytes to a few KB even with overlays and filters,
# so this leaves ample room; past it the pack is refused, where a 200 KB pack
# whose descriptor inflated to 200 MiB was read whole (issue #4993).
_MAX_PACK_MCMETA_BYTES = 1024 * 1024  # 1 MiB

# The compression methods a member is read in. The game reads a pack with
# ``java.util.zip``, which reads only these, so a pack with a member in another
# never loaded. ``zipfile`` inflates a bzip2 or LZMA member with no limit on one
# read, which can pass the size cap many times over before it is checked (issue
# #4993), so a member in another method is refused before it is opened.
_PACK_METHODS = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})


def _read_entry_chunked(
    zf: zipfile.ZipFile,
    name: str,
    cumulative: int,
    out: IO[bytes] | None = None,
    *,
    limit: int | None = None,
) -> int:
    """Read a zip entry in chunks, enforcing the cumulative size cap.

    Each chunk is written to ``out`` when one is given, and dropped otherwise.
    Returns the new cumulative. Raises :class:`InvalidResourcePackError` for an
    entry compressed in a method the game does not read, before it is opened, and
    as soon as the cumulative passes ``limit``, ``_MAX_DECOMPRESSED_BYTES`` when
    none is given.
    """
    cap = _MAX_DECOMPRESSED_BYTES if limit is None else limit
    # The entry ``zf.open`` reads: for a name, the last entry that carries it.
    info = zf.getinfo(name)
    if info.compress_type not in _PACK_METHODS:
        raise InvalidResourcePackError("unsupported compression method")
    with zf.open(info) as f:
        while True:
            chunk = f.read(_CHUNK_SIZE)
            if not chunk:
                break
            cumulative += len(chunk)
            if cumulative > cap:
                raise InvalidResourcePackError("decompressed size exceeds limit")
            if out is not None:
                out.write(chunk)
    return cumulative


def validate_and_normalize(content: BinaryIO, *, _depth: int = 0) -> BinaryIO:
    """Validate and normalize a resource pack zip.

    Returns the pack with ``pack.mcmeta`` at the root: ``content`` itself when
    its ``pack.mcmeta`` is there already, and otherwise a new temporary file,
    which the caller closes. Raises :class:`InvalidResourcePackError` on
    validation failure, and the ``OSError`` itself when reading a file fails: a
    fault reading the spool is no sign the pack is not a zip (issue #3365).
    """
    if _depth > _MAX_ZIP_IN_ZIP_DEPTH:
        raise InvalidResourcePackError("zip-in-zip depth limit exceeded")

    with file_faults_kept_apart(content) as archive:
        return _validate_and_normalize(content, archive, _depth)


def _validate_and_normalize(
    content: BinaryIO, archive: BinaryIO, depth: int
) -> BinaryIO:
    """:func:`validate_and_normalize`, reading ``content`` as ``archive``."""

    # Step 1: Ensure it's a valid zip.
    if not zipfile.is_zipfile(archive):
        raise InvalidResourcePackError("not a valid zip")

    # Safety: entry count, before the zip is opened, which builds an entry per
    # directory record (issue #3936).
    if has_more_entries_than(archive, _MAX_ENTRY_COUNT):
        raise InvalidResourcePackError("too many entries")

    # Every member is read back here, so a pack the zip reader cannot read is
    # refused here (issue #4289). A fault reading the spool is none of these errors
    # (``file_faults_kept_apart``). The steps below stay outside: they read again
    # only what was read here, and an ``OSError`` there is a fault of a temporary
    # file of the API's own.
    try:
        zf = zipfile.ZipFile(archive)
        infos = zf.infolist()

        # Safety: path traversal and decompressed size.
        # Count actual decompressed bytes via chunked reads so a single
        # entry with an extreme compression ratio cannot allocate beyond
        # the cap before the check fires (#1252).
        total_size = 0
        for info in infos:
            name = info.filename
            if name.startswith("/") or ".." in name.split("/"):
                raise InvalidResourcePackError(f"path traversal: {name!r}")
            if not info.is_dir():
                total_size = _read_entry_chunked(zf, name, total_size)
    except _ZIP_READ_ERRORS as exc:
        raise InvalidResourcePackError("corrupt zip") from exc

    with zf:
        # Step 2: Check for zip-in-zip (single entry that is a .zip file).
        non_dir = [i for i in infos if not i.is_dir()]
        if len(non_dir) == 1 and non_dir[0].filename.lower().endswith(".zip"):
            return _validate_nested(zf, non_dir[0].filename, depth + 1)

        # Step 3: Find pack.mcmeta entries.
        mcmeta_paths = [
            i.filename
            for i in infos
            if os.path.basename(i.filename) == "pack.mcmeta" and not i.is_dir()
        ]
        if not mcmeta_paths:
            raise InvalidResourcePackError("pack.mcmeta not found")

        # Step 4: Pick the shallowest pack.mcmeta.
        mcmeta_paths.sort(key=lambda p: p.count("/"))
        shallowest_depth = mcmeta_paths[0].count("/")
        tied = [p for p in mcmeta_paths if p.count("/") == shallowest_depth]
        if len(tied) > 1:
            raise InvalidResourcePackError(
                "ambiguous: multiple pack.mcmeta at the same depth"
            )
        target = tied[0]

        # Step 5: Validate pack.mcmeta content, read to a cap of its own.
        mcmeta = io.BytesIO()
        _read_entry_chunked(zf, target, 0, mcmeta, limit=_MAX_PACK_MCMETA_BYTES)
        _validate_pack_mcmeta(mcmeta.getvalue())

        # Step 6: Determine prefix to strip.
        prefix = os.path.dirname(target)
        if not prefix:
            # Already at root — return as-is.
            return content

        # Step 7: Repack with prefix stripped.
        return _repack_stripping_prefix(zf, prefix)


def _validate_pack_mcmeta(raw: bytes) -> None:
    """Validate that raw bytes are a valid pack.mcmeta."""
    # ``ValueError`` covers a decode error, bytes that are not text, and an
    # integer past the digit limit; ``RecursionError`` covers deep nesting
    # (issue #4336).
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise InvalidResourcePackError("invalid pack.mcmeta: not valid JSON")

    if not isinstance(data, dict):
        raise InvalidResourcePackError("invalid pack.mcmeta: not a JSON object")

    pack = data.get("pack")
    if not isinstance(pack, dict):
        raise InvalidResourcePackError("invalid pack.mcmeta: missing 'pack' key")

    # Since Java Edition 1.21.9 (25w31a) a pack declares the required fields
    # ``min_format`` and ``max_format``, and ``pack_format`` is optional unless
    # the pack also supports resource pack formats below 65 (minecraft.wiki
    # "Pack.mcmeta"). A pack is accepted with an integer ``pack_format``, or with
    # both of the others; the game decides compatibility (issue #4736).
    if not _is_integer(pack.get("pack_format")) and not (
        _is_format(pack.get("min_format")) and _is_format(pack.get("max_format"))
    ):
        raise InvalidResourcePackError(
            "invalid pack.mcmeta: needs an integer pack_format, or both min_format"
            " and max_format, each an integer, [major] or [major, minor]"
        )

    # The game builds no pack from a ``pack`` object without ``description``
    # (issue #4835).
    if "description" not in pack:
        raise InvalidResourcePackError("invalid pack.mcmeta: missing 'description'")


def _is_integer(value: object) -> bool:
    """Whether ``value`` is a JSON integer (``bool`` is an ``int`` in Python)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_format(value: object) -> bool:
    """Whether ``value`` is a format version: an integer, ``[major]`` or
    ``[major, minor]``.
    """
    if isinstance(value, list):
        return len(value) in (1, 2) and all(_is_integer(v) for v in value)
    return _is_integer(value)


def _validate_nested(zf: zipfile.ZipFile, name: str, depth: int) -> BinaryIO:
    """Validate and normalize the pack the entry ``name`` holds.

    The entry is copied to a temporary file, which is returned if it is the pack
    as served, and closed otherwise.
    """
    inner = tempfile.TemporaryFile()
    try:
        _read_entry_chunked(zf, name, 0, inner)
        pack = validate_and_normalize(inner, _depth=depth)
    except BaseException:
        inner.close()
        raise
    if pack is not inner:
        inner.close()
    return pack


def _repack_stripping_prefix(zf: zipfile.ZipFile, prefix: str) -> BinaryIO:
    """Create a new zip with ``prefix + '/'`` stripped from all entry paths.

    Entries whose path does not start with the prefix are dropped (they belong
    to a sibling directory, not to the resource pack). The zip is written to a
    temporary file, which is returned. A file entry is written as
    :meth:`zipfile.ZipFile.writestr` would write it, a chunk at a time.
    """
    prefix_slash = prefix + "/"
    packed = tempfile.TemporaryFile()
    try:
        cumulative = 0
        with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as out:
            for info in zf.infolist():
                if not info.filename.startswith(prefix_slash):
                    continue
                new_name = info.filename[len(prefix_slash) :]
                if not new_name:
                    continue  # skip the directory entry for the prefix itself
                # The name is written as UTF-8, and a zip header holds its length
                # in 16 bits. A cp437 name read under that bound can grow past it
                # in UTF-8 (issue #4341).
                if len(new_name.encode("utf-8")) > 0xFFFF:
                    raise InvalidResourcePackError("member name too long")
                if info.is_dir():
                    out.writestr(new_name, b"")
                    continue
                entry = zipfile.ZipInfo(new_name, time.localtime(time.time())[:6])
                entry.compress_type = zipfile.ZIP_DEFLATED
                entry.external_attr = 0o600 << 16
                with out.open(entry, "w") as dest:
                    cumulative = _read_entry_chunked(
                        zf, info.filename, cumulative, dest
                    )
    except BaseException:
        packed.close()
        raise
    return packed
