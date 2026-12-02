"""Count a zip's entries before ``zipfile`` builds them (issue #3936).

Opening an archive with :class:`zipfile.ZipFile` builds a ``ZipInfo`` for every
record in its central directory, about 2.7 µs each, roughly 15 s for a crafted
512 MiB archive. An entry cap checked on ``infolist()`` fires
only after all of that, so the jar and resource-pack readers check theirs with
:func:`has_more_entries_than` before they open the archive.

``ZipFile`` takes the directory's size and location from the end-of-central-
directory record and parses every record in those bytes. It never reads the
entry count the record declares, so a crafted archive can declare one entry and
hold millions. So the declared count is checked first, and then the records are
walked as ``ZipFile`` walks them, reading only each one's three lengths, about
an eighth of the cost, and the walk stops one record past the cap.

:func:`file_faults_kept_apart` keeps a fault reading the file an archive is in,
or writing the file its members are decompressed into, apart from the archive's
own faults (issue #3365).
"""

from __future__ import annotations

import contextlib
import errno
import os
import struct
import zipfile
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


class _FileReadFault(Exception):
    """A read or a write of a file failed with ``error``.

    Not an ``OSError``, nor any type ``zipfile`` or a reader catches.
    """

    def __init__(self, error: OSError) -> None:
        super().__init__(error)
        self.error = error


class _FaultsKeptApart:
    """``source`` as ``zipfile`` reads it, its read and write faults raising
    :class:`_FileReadFault`, and a seek past its end refused."""

    def __init__(self, source: IO[bytes]) -> None:
        self._source = source

    def read(self, size: int = -1) -> bytes:
        try:
            return self._source.read(size)
        except OSError as exc:
            raise _FileReadFault(exc) from exc

    def write(self, data: bytes) -> int:
        try:
            return self._source.write(data)
        except OSError as exc:
            raise _FileReadFault(exc) from exc

    def seek(self, offset: int, whence: int = 0) -> int:
        position = self._source.seek(offset, whence)
        if position > self._source.seek(0, os.SEEK_END):
            raise OSError(errno.EINVAL, "seek past the end of the file")
        return self._source.seek(position)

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
    spool, the API's own temporary file, is read where it lies (issue #3365).
    Inside the block such a fault is a type nothing there catches, and it leaves
    the block as the ``OSError`` it was, the answer a fault reading the spool
    gets everywhere else. So is a fault writing ``archive``, when it is the file
    an extract decompresses its members into. A seek does no I/O, and fails only
    for an offset the archive gave, so its ``OSError`` is left as it is. A seek
    past the end of the file fails too: nothing lies there to read, and on tmpfs
    a read from near 2**63 fails with ``EINVAL`` for its offset, as if the file
    were at fault (issue #4342).
    """

    try:
        yield cast(BinaryIO, _FaultsKeptApart(archive))
    except _FileReadFault as fault:
        raise fault.error from None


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
