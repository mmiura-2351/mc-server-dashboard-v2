"""The ``RealTimeEvents`` Port: relay Worker events to subscribed clients.

ARCHITECTURE.md Section 5.1 places ``RealTimeEvents`` on the API side: the
control-plane gRPC servicer publishes the status / log / metrics events a Worker
reports (FR-MON-1..3), and a WebSocket subscription drains them to a client. The
bus also carries API-originated operator notifications
(:data:`EventStream.NOTIFICATION`) and server-set changes
(:data:`EventStream.SERVERS`) — the pub/sub is stream-agnostic, so a
producer on either side publishes through the same Port. The interface lives in
the fleet domain (the worker-facing context that owns the session stream),
mirroring :class:`ServerStateSink`; the in-process pub/sub adapter fulfils it at
the edge.

Delivery is best-effort (FR-MON-4): a subscriber that cannot keep up loses its
oldest buffered events and is told so by a :data:`EventStream.GAP` marker, but
the publisher (the gRPC session) never blocks on a slow subscriber. The event
types here are the domain's own framework-free shapes, not the generated wire
types — the fleet domain never imports the ``mcsd`` stubs.
"""

from __future__ import annotations

import abc
import contextlib
import datetime as dt
import enum
from collections.abc import AsyncIterator, Collection
from dataclasses import dataclass, field


class EventStream(enum.Enum):
    """The kind of a real-time event (FR-MON-1..3), plus the gap marker.

    ``STATUS`` / ``LOG`` / ``METRICS`` are the three Worker-reported streams a
    client may subscribe to. ``NOTIFICATION`` is likewise subscribable but
    API-originated: an operator-facing notice about a server (e.g. a scheduled
    action failed), published by API-side producers rather than relayed from a
    Worker; :func:`notification_event` builds its canonical payload. ``SERVERS``
    is API-originated too: a change of a community's server set (issue #3308),
    which :func:`server_set_event` builds and only the community stream carries.
    ``GAP`` is an adapter-synthesised marker telling a subscriber that buffered
    events were dropped because it fell behind (best-effort delivery,
    FR-MON-4); it is never a subscribable stream.
    """

    STATUS = "status"
    LOG = "log"
    METRICS = "metrics"
    NOTIFICATION = "notification"
    SERVERS = "servers"
    GAP = "gap"


class ServerSetChange(enum.Enum):
    """How a ``SERVERS`` event changed its community's server set (issue #3308)."""

    CREATED = "created"
    DELETED = "deleted"


@dataclass(frozen=True)
class RealTimeEvent:
    """One real-time event for a server: its ``stream`` and JSON-able ``payload``.

    The payload mirrors the corresponding wire event's fields (e.g. a status
    change carries ``state``/``detail``; a log line carries ``line``/``stream``);
    the adapter maps the proto to this shape at the transport edge. A STATUS
    event the API publishes for a change of a server's intent carries
    ``desired_state`` (issue #3428), one for a change of its assignment
    ``assigned_worker_id`` (issue #3818), one for a change of the refusal of
    its stop's final snapshot ``final_snapshot_refusal`` (issue #4054), which a
    release also clears, one for a final snapshot that failed or no longer counts
    as failed ``final_snapshot_failure`` with ``final_snapshot_failed_worker_id``
    (issue #3977), one for a snapshot publish the data plane refused for its
    working set, or the publish that ends that, ``working_set_condition``
    (issue #900), one for a write of its backup retention policy
    ``backup_retention`` (issue #4169), one for the end of its creation
    ``creation_incomplete: false`` (issue #4068), and one for the mark of a
    working set a Worker holds torn, or its clear,
    ``working_set_torn_worker_id`` (issue #3204); each event carries only the
    fields its write changed. A
    ``GAP`` event carries an empty payload.

    ``emitted_at`` is the Worker's authoritative clock reading for the event
    (``WorkerMessage.emitted_at``), so a queued subscriber sees the true event
    time rather than the relay's send time. It is ``None`` when the Worker left
    the proto field unset/zero; the transport then falls back to receive time.

    ``server_id`` is the id of the server the event is about. It is ``None`` on a
    per-server subscription (where the id is the topic key the subscriber already
    knows) and is set by the relay on the firehose (``subscribe_all``), where one
    subscriber sees events from many servers and must tell them apart.

    ``community_id`` is the id of that server's community, set by a publisher
    that knows it and ``None`` otherwise. The community stream routes an event
    that carries it by it rather than by looking the server up, which a
    ``SERVERS`` event needs: the server it deletes has no row to look up.
    """

    stream: EventStream
    payload: dict[str, object] = field(default_factory=dict)
    emitted_at: dt.datetime | None = None
    server_id: str | None = None
    community_id: str | None = None


def notification_event(
    *,
    kind: str,
    action: str,
    outcome: str | None = None,
    detail: str = "",
    emitted_at: dt.datetime | None = None,
) -> RealTimeEvent:
    """Build a NOTIFICATION event with the canonical ``{kind, action, detail}`` payload.

    ``kind`` is a stable machine-readable discriminator a client routes on
    (e.g. ``schedule_failed``). The payload carries fields, not text, and a UI
    words the notice from them in its own language (issue #3909): ``action``
    is the scheduled action it is about, and ``outcome``, which only a notice
    that has one carries, how that action ended. ``detail`` is the API's own
    sanitized text, which a UI shows as it is. The server the notice is about is
    publish-time context (:meth:`RealTimeEvents.publish`'s ``server_id``) and
    the event time rides ``emitted_at`` — both reach the wire frame through the
    existing transport (``server_id`` on the community frame, ``ts`` on every
    frame), so neither is duplicated in the payload. Delivery is live-only and
    best-effort like every stream; the audit log is the durable record.
    """

    payload: dict[str, object] = {"kind": kind, "action": action, "detail": detail}
    if outcome is not None:
        payload["outcome"] = outcome
    return RealTimeEvent(
        stream=EventStream.NOTIFICATION,
        payload=payload,
        emitted_at=emitted_at,
    )


def server_set_event(*, change: ServerSetChange, community_id: str) -> RealTimeEvent:
    """Build a SERVERS event with the canonical ``{change}`` payload (issue #3308).

    The server it is about is publish-time context, as for a notification, and
    reaches the community frame as its ``server_id``. ``community_id`` is the
    server's community, which routes the event on the community stream.
    """

    return RealTimeEvent(
        stream=EventStream.SERVERS,
        payload={"change": change.value},
        community_id=community_id,
    )


class EventSubscription(AsyncIterator[RealTimeEvent], abc.ABC):
    """An async iterator over one subscriber's events, closeable for cleanup.

    Iterating drains the subscriber's buffer in order; :meth:`aclose` releases
    the subscription (its topic slot and buffer) so a disconnect leaves no leak.
    """

    @abc.abstractmethod
    def discard_buffered(self, streams: frozenset[EventStream]) -> None:
        """Drop the buffered, not yet consumed events of ``streams``.

        Events of other streams keep their order, and a pending GAP marker is
        kept. Used when a status snapshot supersedes the buffered status events
        (#1795): they were published, hence committed, before the snapshot was
        read, so delivering them after it could only roll the client back.
        """

    @abc.abstractmethod
    def take_dropped(self) -> frozenset[EventStream]:
        """Return the streams that lost events to overflow since the last call.

        Resets the record. Called right after a GAP marker is consumed, it names
        what that gap (and any drop since) cost — only a gap that dropped status
        events needs a fresh status snapshot (#1795). A
        :meth:`discard_buffered` discard is not a drop.
        """

    @abc.abstractmethod
    async def aclose(self) -> None:
        """Release this subscription; subsequent iteration raises StopAsyncIteration."""


class RealTimeEvents(abc.ABC):
    """Port: publish server events and subscribe to a server's selected streams."""

    @abc.abstractmethod
    def publish(self, *, server_id: str, event: RealTimeEvent) -> None:
        """Fan ``event`` out to every current subscriber of ``server_id``.

        Non-blocking: a subscriber whose buffer is full loses its oldest event
        and will receive a :data:`EventStream.GAP` marker, so a slow subscriber
        can never back-pressure the caller (the gRPC session path). A server with
        no subscribers drops the event.
        """

    @abc.abstractmethod
    def publish_turn(
        self, server_ids: Collection[str]
    ) -> contextlib.AbstractAsyncContextManager[None]:
        """Hold the publish turn of each of ``server_ids`` for the block (#3307).

        A committer of state writes holds the turns of the servers it wrote
        from just before its commit until it has published their events, so
        two committers of one server publish in the order they took its turn.
        Each server's turn is granted in the order it was asked for, and the
        turns of several servers are always taken in one order, so two
        committers of overlapping servers cannot deadlock on each other's turns.
        """

    @abc.abstractmethod
    def subscribe(
        self, *, server_id: str, streams: frozenset[EventStream]
    ) -> EventSubscription:
        """Return an :class:`EventSubscription` of ``server_id`` events in ``streams``.

        Each subscriber gets its own bounded buffer; iterating drains it in
        order. Events of a stream not in ``streams`` are not delivered (the GAP
        marker is always delivered). The subscription is cleaned up when it is
        closed (client disconnect / GC), leaving no leaked buffer.
        """

    @abc.abstractmethod
    def subscribe_all(self, *, streams: frozenset[EventStream]) -> EventSubscription:
        """Return a firehose :class:`EventSubscription` of *all* servers' events.

        Like :meth:`subscribe` but not keyed to one server: every published event
        whose stream is in ``streams`` is delivered, each tagged with its
        :attr:`RealTimeEvent.server_id` so a many-server consumer (the
        community-scoped stream) can route or filter by server. Same bounded
        buffer, drop-oldest + GAP, and deterministic cleanup on close.
        """
