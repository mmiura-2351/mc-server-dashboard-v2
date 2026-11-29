"""An upload streamed through the app from disk, and the memory it held (#3365).

An upload route must not hold its payload in memory: it reads the part where
the request spooled it. To show that, the request has to reach the app the way
a server delivers one, a chunk at a time, and the test must not hold the payload
either. :func:`multipart_from` frames a file on disk as a multipart body read
lazily, and :func:`traced_peak` runs the request under ``tracemalloc``, which
counts every Python allocation of every thread from its start.

The use case reads the spool on other threads, so a large part stalls no other
request: :class:`ThreadRecordingSpool` stands in for it and records where each
read ran. The spool is a file of the API's own, and :class:`FaultingSpool` fails
one of its reads as a disk would.
"""

from __future__ import annotations

import errno
import io
import threading
import tracemalloc
import uuid
from collections.abc import Awaitable, Iterator
from pathlib import Path
from typing import TypeVar

_CHUNK = 64 * 1024

_T = TypeVar("_T")


def multipart_from(
    payload: Path, *, filename: str, fields: dict[str, str] | None = None
) -> tuple[dict[str, str], Iterator[bytes]]:
    """``payload`` as the ``file`` part of a multipart body, after ``fields``.

    Returns the request's headers, its ``Content-Length`` included, and its
    body, read from disk 64 KiB at a time as it is sent.
    """

    boundary = uuid.uuid4().hex
    head = (
        b"".join(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode()
            for name, value in (fields or {}).items()
        )
        + (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
    )
    tail = f"\r\n--{boundary}--\r\n".encode()

    def chunks() -> Iterator[bytes]:
        yield head
        with payload.open("rb") as source:
            while chunk := source.read(_CHUNK):
                yield chunk
        yield tail

    headers = {
        "content-type": f"multipart/form-data; boundary={boundary}",
        "content-length": str(len(head) + payload.stat().st_size + len(tail)),
    }
    return headers, chunks()


class ThreadRecordingSpool(io.BytesIO):
    """An upload's spool, recording the thread of each read that returns bytes."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.readers: list[int] = []

    def read(self, size: int | None = -1, /) -> bytes:
        out = super().read(size)
        if out:
            self.readers.append(threading.get_ident())
        return out


class FaultingSpool(io.BytesIO):
    """An upload's spool whose ``fault_on``-th read fails with ``EIO``, once.

    ``reads`` counts the reads made, so a clean run tells how many there are.
    """

    def __init__(self, data: bytes, *, fault_on: int = 0) -> None:
        super().__init__(data)
        self.reads = 0
        self._fault_on = fault_on

    def read(self, size: int | None = -1, /) -> bytes:
        self.reads += 1
        if self.reads == self._fault_on:
            raise OSError(errno.EIO, "Input/output error")
        return super().read(size)


async def traced_peak(request: Awaitable[_T]) -> tuple[_T, int]:
    """Await ``request`` and return its result and the most memory it held."""

    tracemalloc.start()
    try:
        result = await request
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return result, peak
