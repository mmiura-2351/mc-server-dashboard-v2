"""Reading an upload where the request spooled it (issue #3365).

An upload route hands its use case the multipart part as the request spooled it:
a binary file, which the request owns. The use case reads it from its start a
chunk at a time, each read off the event loop, so what an upload holds in memory
does not grow with its size.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
from collections.abc import AsyncIterator
from typing import BinaryIO

_CHUNK = 1024 * 1024


def size_of(upload: BinaryIO) -> int:
    """The upload's length in bytes."""

    return upload.seek(0, io.SEEK_END)


async def read_off_loop(upload: BinaryIO) -> AsyncIterator[bytes]:
    """``upload`` from its start, a chunk at a time, each read off the loop."""

    upload.seek(0)
    while chunk := await asyncio.to_thread(upload.read, _CHUNK):
        yield chunk


async def hexdigest_off_loop(upload: BinaryIO, algorithm: str) -> str:
    """The ``hashlib`` ``algorithm`` digest of all of ``upload``, off the loop."""

    def digest() -> str:
        hasher = hashlib.new(algorithm)
        upload.seek(0)
        while chunk := upload.read(_CHUNK):
            hasher.update(chunk)
        return hasher.hexdigest()

    return await asyncio.to_thread(digest)
