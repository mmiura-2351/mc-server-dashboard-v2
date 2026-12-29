"""In-process pub/sub adapter for the :class:`RealTimeEvents` Port (FR-MON-1..4).

A single-process fan-out: :meth:`InProcessRealTimeEvents.publish` copies an event
into every current subscriber's bounded buffer; :meth:`subscribe` returns an
async iterator that drains one subscriber's buffer in order. Topics are keyed by
server id and exist only while a server has at least one subscriber.

Best-effort delivery (FR-MON-4): ``publish`` is synchronous and never blocks, so
a slow subscriber cannot back-pressure the caller (the gRPC session path). When a
subscriber's buffer is full the oldest event is dropped and a single
:data:`EventStream.GAP` marker is queued ahead of the retained window so the
subscriber learns it fell behind. The marker is coalesced: while a gap is already
pending, further drops do not queue more markers.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections import deque
from collections.abc import AsyncIterator, Callable, Collection

from mc_server_dashboard_api.fleet.domain.real_time_events import (
    EventStream,
    EventSubscription,
    RealTimeEvent,
    RealTimeEvents,
)

# Default per-subscriber buffer depth. Bounds memory per slow WebSocket client;
# overflow drops oldest with a gap marker rather than growing without limit.
_DEFAULT_MAX_QUEUE = 256

_GAP_EVENT = RealTimeEvent(stream=EventStream.GAP)


class _Subscription(EventSubscription):
    """One subscriber's bounded buffer; an async iterator over its events.

    Registered (with a per-server topic or the firehose set) by the owning
    :class:`InProcessRealTimeEvents` and deregistered by :meth:`aclose` via the
    ``deregister`` callback — deterministically, not via
    generator finalisation, so a never-iterated subscription that is closed still
    releases its slot (no leak).
    """

    def __init__(
        self,
        deregister: Callable[["_Subscription"], None],
        streams: frozenset[EventStream],
        max_queue: int,
    ) -> None:
        self._deregister = deregister
        self._streams = streams
        self._buffer: deque[RealTimeEvent] = deque(maxlen=max_queue)
        self._gap_pending = False
        # The streams that lost events to overflow since the last take_dropped.
        self._dropped: set[EventStream] = set()
        self._closed = False
        # Set whenever there is something to consume (an event or a pending gap)
        # or the subscription is closed; the consumer awaits it.
        self._ready = asyncio.Event()

    def offer(self, event: RealTimeEvent) -> None:
        """Buffer ``event`` if its stream is selected; drop-oldest on overflow."""

        if event.stream not in self._streams:
            return
        if len(self._buffer) == self._buffer.maxlen:
            # Buffer full: the leftmost (oldest) event is evicted by the bounded
            # deque on append. Signal the loss once with a coalesced gap marker.
            self._gap_pending = True
            self._dropped.add(self._buffer[0].stream)
        self._buffer.append(event)
        self._ready.set()

    def discard_buffered(self, streams: frozenset[EventStream]) -> None:
        kept = [event for event in self._buffer if event.stream not in streams]
        self._buffer.clear()
        self._buffer.extend(kept)
        if not self._buffer and not self._gap_pending:
            self._ready.clear()

    def take_dropped(self) -> frozenset[EventStream]:
        dropped = frozenset(self._dropped)
        self._dropped.clear()
        return dropped

    def __aiter__(self) -> "_Subscription":
        return self

    async def __anext__(self) -> RealTimeEvent:
        while True:
            if self._gap_pending:
                self._gap_pending = False
                return _GAP_EVENT
            if self._buffer:
                event = self._buffer.popleft()
                if not self._buffer and not self._gap_pending:
                    self._ready.clear()
                return event
            if self._closed:
                raise StopAsyncIteration
            self._ready.clear()
            await self._ready.wait()

    async def aclose(self) -> None:
        self._closed = True
        self._ready.set()
        self._deregister(self)


class _Turn:
    """One server's publish turn, and how many committers hold or await it."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


class InProcessRealTimeEvents(RealTimeEvents):
    """Single-process per-server pub/sub fan-out (no external transport)."""

    def __init__(self, *, max_queue: int = _DEFAULT_MAX_QUEUE) -> None:
        self._max_queue = max_queue
        self._topics: dict[str, set[_Subscription]] = {}
        # Firehose subscribers see every server's events (the community stream);
        # they are not keyed by server, so they live in one flat set.
        self._firehose: set[_Subscription] = set()
        # The publish turns some committer holds or awaits, by server id. One
        # lock per server, never shared by two: a committer that
        # waits for a server's turn holds that server's row lock, so the
        # holder has already committed and only awaits the acknowledgement. A
        # lock shared with another server could be held by a committer whose
        # commit still waits for a row lock the waiter holds.
        self._turns: dict[str, _Turn] = {}
        # The servers that have run: at most one entry per server this process has
        # seen. None is dropped for a deleted server.
        self._ran: set[str] = set()

    def has_run(self, server_id: str) -> bool:
        """Whether a change of the server's state to ``running`` was published.

        Every committed one is, so after the startup reset, which leaves no assigned
        server ``running``, this says whether the server has been observed running since
        the API started.
        """

        return server_id in self._ran

    @contextlib.asynccontextmanager
    async def publish_turn(self, server_ids: Collection[str]) -> AsyncIterator[None]:
        # Each server once (asyncio.Lock is not re-entrant), in one order.
        ids = sorted(set(server_ids))
        turns = [self._turns.setdefault(server_id, _Turn()) for server_id in ids]
        for turn in turns:
            turn.users += 1
        held: list[_Turn] = []
        try:
            for turn in turns:
                await turn.lock.acquire()
                held.append(turn)
            yield
        finally:
            # Also on a cancellation while waiting: the turns taken so far are
            # released and every entry is forgotten once nobody uses it.
            for turn in held:
                turn.lock.release()
            for server_id, turn in zip(ids, turns, strict=True):
                turn.users -= 1
                if not turn.users:
                    del self._turns[server_id]

    def publish(self, *, server_id: str, event: RealTimeEvent) -> None:
        if event.stream is EventStream.STATUS and event.payload.get("state") == (
            "running"
        ):
            self._ran.add(server_id)
        for sub in self._topics.get(server_id, ()):
            sub.offer(event)
        if self._firehose:
            # Tag the event with its server so a firehose consumer can tell the
            # servers apart; the per-server path leaves server_id None (it is the
            # topic key). Skip the copy entirely when no firehose is attached.
            tagged = dataclasses.replace(event, server_id=server_id)
            for sub in self._firehose:
                sub.offer(tagged)

    def subscribe(
        self, *, server_id: str, streams: frozenset[EventStream]
    ) -> EventSubscription:
        topic = self._topics.setdefault(server_id, set())

        def _deregister(sub: _Subscription) -> None:
            self._remove(server_id, sub)

        sub = _Subscription(_deregister, streams, self._max_queue)
        topic.add(sub)
        return sub

    def subscribe_all(self, *, streams: frozenset[EventStream]) -> EventSubscription:
        sub = _Subscription(self._firehose.discard, streams, self._max_queue)
        self._firehose.add(sub)
        return sub

    def subscriber_count(self, server_id: str) -> int:
        """Return how many live subscribers ``server_id`` has (test/observability)."""

        return len(self._topics.get(server_id, ()))

    def firehose_subscriber_count(self) -> int:
        """Return how many live firehose subscribers exist (test/observability)."""

        return len(self._firehose)

    def _remove(self, server_id: str, sub: _Subscription) -> None:
        topic = self._topics.get(server_id)
        if topic is None:
            return
        topic.discard(sub)
        if not topic:
            del self._topics[server_id]
