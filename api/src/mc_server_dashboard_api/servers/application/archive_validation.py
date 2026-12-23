"""The pool the upload doors validate archives on, and its admission.

Four doors take an archive of up to several GiB and decompress it to judge it
before anything is stored, written or created: the backup upload
(:class:`~.backups.UploadBackup`), the files upload with ``extract``
(:class:`~.files.UploadFile`), the server import
(:class:`~.export_import.ImportServer`) and the creation from a modpack
(``modpack.py``). That work is CPU-bound and can take minutes for a crafted
archive near the body cap. On asyncio's shared default executor, a few such
uploads would take every worker and starve everything else that runs there, every
fs Storage call and the storage sweep among them.

So the doors validate on :data:`ARCHIVE_VALIDATION_WORKERS` threads of their own.
They admit at most :data:`ADMITTED_ARCHIVE_UPLOADS` archives at a time between
them through one :class:`ArchiveUploadAdmission`: as many as the pool validates at
once, and as many again waiting for it. Some of them decompress an archive's
members into a temporary file, so that also bounds how many of those files there
are at once.

Every read of a plugin jar's manifest runs on this pool too, because it parses the
jar's whole zip directory, and so does the resource-pack upload's validation. The
plugin upload and the resource-pack upload admit at most
:data:`ADMITTED_PLUGIN_AND_PACK_UPLOADS` uploads at a time between them, through
an :class:`ArchiveUploadAdmission` of their own. The catalog's jar reads and the
backup restore's take no slot, and nothing bounds how many of those queue for a
thread, so an admitted upload can wait behind them.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import TypeVar

from mc_server_dashboard_api.servers.domain.errors import UploadBusyError

ARCHIVE_VALIDATION_WORKERS = 2

ADMITTED_ARCHIVE_UPLOADS = 2 * ARCHIVE_VALIDATION_WORKERS

ADMITTED_PLUGIN_AND_PACK_UPLOADS = 2 * ARCHIVE_VALIDATION_WORKERS

_ARCHIVE_VALIDATION_EXECUTOR = ThreadPoolExecutor(
    max_workers=ARCHIVE_VALIDATION_WORKERS, thread_name_prefix="archive-validation"
)

_T = TypeVar("_T")


async def run_archive_validation(
    func: Callable[..., _T], /, *args: object, **kwargs: object
) -> _T:
    """Run a blocking archive read on the archive-validation pool.

    A cancelled call stops waiting at once. A call still queued then never runs;
    one already running cannot be stopped, and runs on to its own end.
    """

    return await asyncio.get_running_loop().run_in_executor(
        _ARCHIVE_VALIDATION_EXECUTOR, functools.partial(func, *args, **kwargs)
    )


class ArchiveUploadAdmission:
    """The uploads a set of doors have admitted, at most ``limit`` at once.

    An upload past the limit is refused at once with :class:`UploadBusyError`
    rather than queued. The process has two: one for the four archive doors
    (``dependencies.get_archive_upload_admission``) and one for the plugin and
    resource-pack uploads
    (``dependencies.get_plugin_and_pack_upload_admission``).
    """

    def __init__(self, limit: int = ADMITTED_ARCHIVE_UPLOADS) -> None:
        self._free = limit

    @contextmanager
    def slot(self) -> Iterator[None]:
        """Hold one slot for the block, or raise :class:`UploadBusyError`.

        The slot frees when the block ends, however it ends. A request cancelled
        while its validation runs therefore frees its slot while that thread
        runs on; the pool still bounds those threads.
        """

        if self._free == 0:
            raise UploadBusyError()
        self._free -= 1
        try:
            yield
        finally:
            self._free += 1
