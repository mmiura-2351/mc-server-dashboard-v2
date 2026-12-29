"""Count a zip's entries before ``zipfile`` builds them.

Opening an archive with :class:`zipfile.ZipFile` builds a ``ZipInfo`` for every
record in its central directory, seconds of work for a crafted archive of hundreds
of MiB. An entry cap checked on ``infolist()`` fires only after all of that, so
the jar and resource-pack readers check theirs with :func:`has_more_entries_than`
before they open the archive. So do the server import, whose archive may hold
8 GiB, the creation from a modpack and the files upload's extract, with
:func:`has_a_costly_directory`, which first holds the directory's size, as the end
record gives it, to what its members may take.

``ZipFile`` takes the directory's size and location from the end-of-central-
directory record and parses every record in those bytes. It never reads the
entry count the record declares, so a crafted archive can declare one entry and
hold millions. So the declared count is checked first, and then the records are
walked as ``ZipFile`` walks them, reading only each one's three lengths, and the
walk stops one record past the cap.

:func:`file_faults_kept_apart` keeps a fault reading the file an archive is in,
or writing the file its members are decompressed into, apart from the archive's
own faults.

:func:`open_member` opens a member so that a read inflates no more than it asks
for, whatever the member's compression method.
"""

from __future__ import annotations

import bz2
import contextlib
import io
import lzma
import os
import struct
import zipfile
import zlib
from collections.abc import Iterator
from typing import IO, BinaryIO, cast

# A central-directory record: its signature, and the lengths of the name, the
# extra field and the comment that follow its 46 fixed bytes.
_RECORD = struct.Struct("<4s24xHHH")
_RECORD_BYTES = 46
_RECORD_SIGNATURE = b"PK\x01\x02"

# The fields of the end record zipfile's own reader returns (its
# ``_ECD_ENTRIES_TOTAL``, ``_ECD_SIZE`` and ``_ECD_LOCATION``).
_ENTRIES_TOTAL = 4
_DIRECTORY_SIZE = 5
_RECORD_LOCATION = 9

# The methods ``zipfile`` inflates with no limit on a read: it hands their
# decompressors each block of compressed bytes it reads, and keeps all they
# inflate to. A deflate read it limits to the size asked for.
# :func:`open_member` inflates these itself.
_UNLIMITED_METHODS = frozenset({zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA})

# A local file header: the lengths of the name and the extra field that follow
# its 30 fixed bytes. The member's compressed data follows them.
_LOCAL_HEADER = struct.Struct("<26xHH")

# What one member adds to the archive the export writes, at most, beyond its own bytes:
# its name twice, in its local header and in its directory record, each at most 847
# bytes (the member-name rule), the fixed fields and zip64 extras of both, its data
# descriptor, and the 5 bytes of the deflate block its last bytes start: 1,847 bytes.
# The end records add 98 bytes once, which the rest of the 2 KiB covers.
MEMBER_ZIP_BYTES = 2 * 1024

# How many compressed bytes an inflating read takes from the archive at a time.
_COMPRESSED_CHUNK = 64 * 1024

# How zip frames LZMA data (PKWARE's APPNOTE, the LZMA method): a 2-byte version
# and the 2-byte length of the properties that follow it. LZMA1's properties
# are 5 bytes: one that packs lc, lp and pb, then the dictionary size.
_LZMA_HEADER = struct.Struct("<2xH")
_LZMA_PROPERTIES = 5


class _FileReadFault(Exception):
    """A read or a write of a file failed with ``error``.

    Not an ``OSError``, nor any type ``zipfile`` or a reader catches.
    """

    def __init__(self, error: OSError) -> None:
        super().__init__(error)
        self.error = error


class _FaultsKeptApart:
    """``source`` as ``zipfile`` reads it, its read and write faults raising
    :class:`_FileReadFault`."""

    def __init__(self, source: IO[bytes]) -> None:
        self._source = source

    def read(self, size: int = -1) -> bytes:
        try:
            position = self._source.tell()
            end = self._source.seek(0, os.SEEK_END)
            self._source.seek(position)
            if position > end:
                return b""
            return self._source.read(size)
        except OSError as exc:
            raise _FileReadFault(exc) from exc

    def write(self, data: bytes) -> int:
        try:
            return self._source.write(data)
        except OSError as exc:
            raise _FileReadFault(exc) from exc

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._source.seek(offset, whence)

    def tell(self) -> int:
        return self._source.tell()

    def seekable(self) -> bool:
        return True


@contextlib.contextmanager
def file_faults_kept_apart(archive: IO[bytes]) -> Iterator[BinaryIO]:
    """``archive`` to read with ``zipfile``, a fault reading its file kept apart.

    ``zipfile`` raises an ``OSError`` for an archive's own bytes, a damaged
    bzip2 member or a seek before the start, and :func:`zipfile.is_zipfile`
    answers "no archive" for any ``OSError``. So a reader that takes those for a
    bad archive would take a fault reading the file for one too: an upload's
    spool, the API's own temporary file, is read where it lies.
    Inside the block such a fault is a type nothing there catches, and it leaves
    the block as the ``OSError`` it was, the answer a fault reading the spool
    gets everywhere else. So is a fault writing ``archive``, when it is the file
    an extract decompresses its members into. A seek is left as it is: it does no
    I/O, and fails only for an offset the archive gave. A read past the end of the
    file reads nothing, as on any file, and never reaches the OS: on tmpfs one
    from near 2**63 fails with ``EINVAL`` for its offset, as if the file were at
    fault.
    """

    try:
        yield cast(BinaryIO, _FaultsKeptApart(archive))
    except _FileReadFault as fault:
        raise fault.error from None


def directory_bytes(archive: BinaryIO) -> int:
    """The size of ``archive``'s central directory, as its end record says.

    ``archive`` is an archive :func:`zipfile.is_zipfile` accepts. ``ZipFile``
    reads that many bytes whole when it opens the archive, before it parses a
    record of them, and so does :func:`has_more_entries_than`. Only the end
    record is read here, with zipfile's own reader, so a zip64 record overrides
    the classic one.
    """

    size: int = zipfile._EndRecData(archive)[_DIRECTORY_SIZE]  # type: ignore[attr-defined]
    return size


def has_more_entries_than(archive: BinaryIO, cap: int) -> bool:
    """Whether ``ZipFile`` would build more than ``cap`` entries for ``archive``.

    ``archive`` is an archive :func:`zipfile.is_zipfile` accepts. Its end record
    is read with zipfile's own reader, so the directory walked is the one
    ``ZipFile`` parses: a zip64 record overrides the classic one, and data
    prepended to the archive shifts it. That reader is private and untyped;
    ``pyproject.toml`` pins Python 3.13. A directory that is malformed where the
    walk stops is refused by ``ZipFile`` at the same record. The directory is
    read whole, as ``ZipFile`` then reads it.
    """

    end = zipfile._EndRecData(archive)  # type: ignore[attr-defined]
    if end[_ENTRIES_TOTAL] > cap:
        return True
    size: int = end[_DIRECTORY_SIZE]
    start = end[_RECORD_LOCATION] - size
    if start < 0:
        return False
    archive.seek(start)
    directory = archive.read(size)
    walked = 0
    entries = 0
    while walked < size:
        if walked + _RECORD_BYTES > len(directory):
            return False
        signature, name, extra, comment = _RECORD.unpack_from(directory, walked)
        if signature != _RECORD_SIGNATURE:
            return False
        entries += 1
        if entries > cap:
            return True
        walked += _RECORD_BYTES + name + extra + comment
    return False


def has_a_costly_directory(archive: BinaryIO, max_entries: int) -> bool:
    """Whether ``archive``'s directory is larger than ``max_entries`` members'.

    Opening a zip reads its central directory whole and builds an entry for each record
    in it, before any cap on the members can be checked: a crafted directory of
    2,000,000 records in 90 MiB measured 7.3 s and 692 MiB, and the cost grows with its
    size. So a reader asks this before it opens an archive that may be large: a
    directory is costly when it takes more than :data:`MEMBER_ZIP_BYTES` for each member
    the cap admits, or holds more records than the cap. ``archive`` is an archive
    :func:`zipfile.is_zipfile` accepts.
    """

    return directory_bytes(
        archive
    ) > max_entries * MEMBER_ZIP_BYTES or has_more_entries_than(archive, max_entries)


def open_member(
    zf: zipfile.ZipFile, archive: BinaryIO, info: zipfile.ZipInfo
) -> IO[bytes]:
    """``info``'s bytes, each read inflating no more than it asks for.

    ``archive`` is the file ``zf`` reads. A member in any method but bzip2 and
    LZMA is ``zf.open(info)``. A bzip2 or LZMA member is opened with
    ``zf.open`` too, which checks its local header, its name, its place and its
    encryption and inflates nothing, and is then read from ``archive`` and
    inflated as ``zipfile`` would: to no more than ``info.file_size`` bytes,
    ending at the stream's end or at the end of its compressed bytes, a CRC-32
    that does not match being :class:`zipfile.BadZipFile`. Damaged data raises
    what ``zipfile`` raises for it: ``OSError`` for bzip2, ``lzma.LZMAError``
    for LZMA, and ``EOFError`` for data that runs past the end of ``archive``.
    """

    if info.compress_type not in _UNLIMITED_METHODS:
        return zf.open(info)
    with zf.open(info):
        pass
    return cast(IO[bytes], _InflatingMember(archive, info))


class _InflatingMember(io.BufferedIOBase):
    """A bzip2 or LZMA member of ``archive``, inflated (:func:`open_member`)."""

    def __init__(self, archive: BinaryIO, info: zipfile.ZipInfo) -> None:
        super().__init__()
        self._archive = archive
        # ``zf.open`` has read the whole header, so it is there to read.
        archive.seek(info.header_offset)
        name, extra = _LOCAL_HEADER.unpack(archive.read(_LOCAL_HEADER.size))
        self._position = info.header_offset + _LOCAL_HEADER.size + name + extra
        self._compressed_left = info.compress_size
        self._left = info.file_size
        self._name = info.filename
        self._method = info.compress_type
        self._expected_crc = info.CRC
        self._crc = 0
        self._ended = False
        self._decompressor: bz2.BZ2Decompressor | lzma.LZMADecompressor | None = None

    def readable(self) -> bool:
        return True

    def read(self, size: int | None = -1, /) -> bytes:
        if self._ended or size == 0:
            return b""
        wanted = self._left if size is None or size < 0 else min(size, self._left)
        data = self._inflate(wanted) if wanted else b""
        self._left -= len(data)
        self._crc = zlib.crc32(data, self._crc)
        if not data or not self._left:
            self._ended = True
            if self._crc != self._expected_crc:
                raise zipfile.BadZipFile(f"Bad CRC-32 for file {self._name!r}")
        return data

    def _inflate(self, wanted: int) -> bytes:
        """Up to ``wanted`` bytes, or ``b""`` once the stream has ended."""

        # Made for the first byte wanted, so a member of no bytes reads as none
        # with no LZMA framing read, as ``zipfile`` reads one.
        if self._decompressor is None:
            self._decompressor = (
                bz2.BZ2Decompressor()
                if self._method == zipfile.ZIP_BZIP2
                else self._lzma_decompressor()
            )
        decompressor = self._decompressor
        while not decompressor.eof:
            compressed = (
                self._compressed(_COMPRESSED_CHUNK) if decompressor.needs_input else b""
            )
            data = decompressor.decompress(compressed, wanted)
            if data:
                return data
            # Every compressed byte is in, and no more comes out.
            if decompressor.needs_input and not self._compressed_left:
                break
        return b""

    def _compressed(self, size: int) -> bytes:
        """Up to ``size`` of the member's compressed bytes not read yet."""

        size = min(size, self._compressed_left)
        if not size:
            return b""
        self._archive.seek(self._position)
        data = self._archive.read(size)
        if not data:
            raise EOFError(f"the data of {self._name!r} runs past the archive's end")
        self._position += len(data)
        self._compressed_left -= len(data)
        return data

    def _lzma_decompressor(self) -> lzma.LZMADecompressor:
        """A decompressor for the LZMA data past zip's framing, which it reads.

        liblzma refuses properties it does not take, as ``lzma.LZMAError``.
        """

        header = self._compressed(_LZMA_HEADER.size)
        if len(header) < _LZMA_HEADER.size:
            raise lzma.LZMAError("the LZMA header is cut short")
        (length,) = _LZMA_HEADER.unpack(header)
        properties = self._compressed(length)
        if length != _LZMA_PROPERTIES or len(properties) < length:
            raise lzma.LZMAError("unsupported LZMA properties")
        lp_pb, lc = divmod(properties[0], 9)
        pb, lp = divmod(lp_pb, 5)
        return lzma.LZMADecompressor(
            lzma.FORMAT_RAW,
            filters=[
                {
                    "id": lzma.FILTER_LZMA1,
                    "lc": lc,
                    "lp": lp,
                    "pb": pb,
                    "dict_size": int.from_bytes(properties[1:], "little"),
                }
            ],
        )
