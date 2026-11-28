"""The fs adapter's wait for a fence on the event loop is bounded (issue #3948).

The fs per-server lock is a thread lock, so a commit, a restore or a prune runs
its caller's fence on the event loop while the worker thread that holds the lock
waits for the answer. A fence that never answers, or a loop that has stopped,
must not keep that thread, and the server's lock with it, forever.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest

from mc_server_dashboard_api.storage.adapters import fs
from tests.storage.helpers import new_scope


async def test_a_fence_that_never_answers_fails_the_prune_and_frees_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fs, "_FENCE_TIMEOUT_SECONDS", 0.2)
    storage = fs.FsStorage(tmp_path)
    community, server = new_scope()
    cancelled = asyncio.Event()

    async def _never_answers() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    prune = asyncio.ensure_future(
        storage.prune_to_final_snapshot(community, server, fence=_never_answers)
    )
    # A bound, not a delay: it only keeps a run on a broken build finite.
    done, _ = await asyncio.wait({prune}, timeout=30)

    assert prune in done, "the prune still waits for its fence"
    with pytest.raises(TimeoutError):
        prune.result()
    # The fence does not run on after the thread gave up on it.
    await asyncio.wait_for(cancelled.wait(), 10)
    # The server's lock is free again, and the refusal advanced nothing.
    settled = await asyncio.wait_for(storage.settled_generation(community, server), 30)
    assert settled == 0


def test_a_fence_whose_loop_stops_fails_at_once() -> None:
    # A loop stopped for good (a shutdown) never runs the fence to its answer.
    # The thread raises well within the fence timeout rather than waiting it out.
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    entered = threading.Event()
    outcome: list[BaseException] = []

    async def _held_fence() -> None:
        entered.set()
        await asyncio.Event().wait()

    def _wait_for_the_fence() -> None:
        try:
            fs._fence_from_thread(_held_fence, loop)
        except BaseException as exc:
            outcome.append(exc)

    waiter = threading.Thread(target=_wait_for_the_fence, daemon=True)
    waiter.start()
    try:
        assert entered.wait(10)
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(10)
        assert not loop_thread.is_alive()

        waiter.join(5)

        assert not waiter.is_alive(), "the thread still waits on the stopped loop"
        [error] = outcome
        assert isinstance(error, RuntimeError)
    finally:
        if not loop_thread.is_alive():
            # End the fence before the loop closes.
            tasks = asyncio.all_tasks(loop)
            for task in tasks:
                task.cancel()
            loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
            loop.close()
