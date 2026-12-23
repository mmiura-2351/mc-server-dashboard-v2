"""The order of the working-set condition writes of a server's publishes.

A snapshot publish writes the server's working-set condition once
``commit_snapshot`` has returned or raised. That is after the per-server storage
lock, and after the adapter has removed the refused staging or the snapshot the
commit superseded, which can take as long as a world. So two publishes of one
server that overlap can reach their writes in the reverse of their order under
the lock, and the row would keep the earlier one's condition. The write cannot
move under the lock: it runs on the shared pool, whose connections a lifecycle
operation can hold while it waits on that lock (``get_assigned_worker_lookup``).

So each write carries the store generation its publish was judged at, the writes
of one server run one at a time, and a write older than one already made is not
made. The order is that of the keys ``(generation, refused)``:

- A commit carries the generation it made, a refusal the base its publish was
  judged against. The missing-regions refusal is judged under the lock, after
  that base was re-checked. So a commit of generation G is later than every
  refusal judged below G and earlier than every refusal judged at G, as under
  the lock.
- Two refusals at one generation tie, and the later write is made.
- The corrupt refusal is judged before the lock, and nothing orders it against a
  commit. It is placed by its base too, so a commit that moved the store past
  that base supersedes it, even when the check finished after that commit. Had
  that body been clean, it would have been refused as stale and recorded nothing.

The key is taken before the write is made, so a write that fails still outranks
the older ones, and the row keeps what it held.

Like the per-server storage lock whose order it keeps, this is per process, and
so are the publishes it orders (STORAGE.md Section 4.3). No entry outlives the
publishes of its server, so only publishes that overlap are ordered.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field


@dataclass
class ConditionWrites:
    """The condition writes of one server's publishes in flight."""

    publishes: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    latest: tuple[int, bool] | None = None

    async def write(
        self, generation: int, *, refused: bool, write: Callable[[], Awaitable[None]]
    ) -> None:
        """Make ``write`` unless a later write of the server was made already.

        ``generation`` is the store generation the publish was judged at, and
        ``refused`` says whether it was refused.
        """

        key = (generation, refused)
        async with self.lock:
            if self.latest is not None and key < self.latest:
                return
            self.latest = key
            await write()


class ConditionWriteOrder:
    """The condition writes of the publishes in flight, by server."""

    def __init__(self) -> None:
        self._servers: dict[uuid.UUID, ConditionWrites] = {}

    @contextlib.asynccontextmanager
    async def publishing(self, server_id: uuid.UUID) -> AsyncIterator[ConditionWrites]:
        """Count a publish of ``server_id`` as in flight for the whole block."""

        writes = self._servers.setdefault(server_id, ConditionWrites())
        writes.publishes += 1
        try:
            yield writes
        finally:
            writes.publishes -= 1
            if not writes.publishes:
                del self._servers[server_id]
