"""The upload doors under load: the admission (issue #3843).

Three upload doors take archives of up to 512 MiB: a backup upload, a files
upload with ``extract``, and a server import (issue #3912). They validate on one
small pool of their own, so they admit only a few archive uploads at a time
between them and refuse the rest at once. Every upload reads the part where it
was spooled, each read off the event loop (issue #3365); each use case's tests
pin that.
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from fastapi import FastAPI, Request

from mc_server_dashboard_api.dependencies import get_archive_upload_admission
from mc_server_dashboard_api.servers.application.archive_validation import (
    _ARCHIVE_VALIDATION_EXECUTOR,
    ARCHIVE_VALIDATION_WORKERS,
    ArchiveUploadAdmission,
)
from mc_server_dashboard_api.servers.domain.errors import UploadBusyError

# --- the pool ----------------------------------------------------------------


def test_the_pool_validates_on_two_threads() -> None:
    # The admission is sized on the pool, at twice the uploads it validates at
    # once (issue #3917). A pool of another size, the constant's or the
    # executor's own, would leave that sizing wrong.
    assert ARCHIVE_VALIDATION_WORKERS == 2
    assert _ARCHIVE_VALIDATION_EXECUTOR._max_workers == ARCHIVE_VALIDATION_WORKERS


# --- the admission -----------------------------------------------------------


def _assert_free(admission: ArchiveUploadAdmission) -> None:
    with admission.slot():
        pass


def test_the_doors_admit_two_validating_and_two_waiting_then_refuse() -> None:
    admission = ArchiveUploadAdmission()

    with contextlib.ExitStack() as held:
        for _ in range(4):
            held.enter_context(admission.slot())
        with pytest.raises(UploadBusyError), admission.slot():
            pass

    _assert_free(admission)


def test_a_slot_frees_when_its_upload_ends() -> None:
    admission = ArchiveUploadAdmission(limit=1)

    with admission.slot():
        pass

    _assert_free(admission)


def test_a_slot_frees_when_its_upload_fails() -> None:
    admission = ArchiveUploadAdmission(limit=1)

    with pytest.raises(ValueError), admission.slot():
        raise ValueError("invalid archive")

    _assert_free(admission)


async def test_a_slot_frees_when_its_upload_is_cancelled() -> None:
    admission = ArchiveUploadAdmission(limit=1)
    holding = asyncio.Event()

    async def upload() -> None:
        with admission.slot():
            holding.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(upload())
    await holding.wait()
    with pytest.raises(UploadBusyError), admission.slot():
        pass
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    _assert_free(admission)


def test_every_archive_door_counts_against_one_admission() -> None:
    # The backup upload, the files extract and the server import validate on
    # the same pool, so the limit counts their uploads together.
    app = FastAPI()

    def request() -> Request:
        return Request({"type": "http", "app": app})

    assert get_archive_upload_admission(request()) is get_archive_upload_admission(
        request()
    )
