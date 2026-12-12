"""WebSocket relay of a server's real-time events (Section 6.13, FR-MON-1..4).

``GET /communities/{community_id}/servers/{server_id}/events?streams=...`` upgrades
to a WebSocket that streams the server's status / log / metrics / notification
events as typed JSON frames. Authorization is the same two-layer gate as the REST
server routes (``server:read``, per-resource), enforced *before* the upgrade is
accepted so the Layer-1 no-existence-signal posture holds during the handshake
(Section 6.4): a non-member, an unknown server, and a server in another community
are all rejected with the same close code, indistinguishable from one another.

Close codes (application range, RFC 6455 4000-4999) mirror the REST status the
same condition would produce:

- ``4400`` — a malformed request: ``?streams=`` is present but names an unknown
  stream (the REST 422-equivalent). An *omitted/blank* ``streams`` still means
  "all subscribable streams"; only a present-but-invalid token is rejected, so a
  typo fails loudly instead of silently subscribing to everything;
- ``4401`` — unauthenticated (missing / invalid / expired token, or — mid-stream —
  an account deactivated or deleted since the handshake);
- ``4403`` — authenticated member without ``server:read`` on the resource;
- ``4404`` — not a member, or the server does not exist in this community;
- ``4419`` — the access token the socket was opened with has expired (mid-stream
  only; see below);
- ``1013`` — the standard Try Again Later: a database read failed on a
  transient database error, or got no answer in time (#3313, #3426). At the
  handshake the socket is refused with it before accept, and so it is once the
  handshake's one deadline,
  :data:`~mc_server_dashboard_api.dependencies.WS_HANDSHAKE_DEADLINE_SECONDS`,
  has passed — shared by the authentication and the gate, and re-checked at
  accept (#3440). Mid-stream a re-check, a status snapshot or a
  community-stream membership lookup that fails, or gets no answer within
  :data:`~mc_server_dashboard_api.dependencies.WS_DATABASE_TIMEOUT_SECONDS`,
  closes with it. Either is logged as one WARNING line; any other error still
  propagates.

The socket lives no longer than the access token it was opened with (#1862):
that token is its only credential, so at the instant it would stop
verifying the socket closes with ``4419`` — distinct from the handshake's
``4401`` so a client knows to refresh its session before reconnecting rather
than retrying with the token it has. A browser never sees the handshake's
``4401``: a close before accept reaches it as a failed handshake, not as a
close code. Nothing is delivered after the expiry, however busy the stream.

Authentication and authorization are re-checked mid-stream, every
:data:`_REAUTHZ_INTERVAL_SECONDS` of wall-clock time and regardless of stream
traffic (#3227). The re-check first re-runs the handshake's authentication —
the check REST applies to every request — so an account deactivated or deleted
after accept is closed ``4401`` within one interval, as its next REST call
would be rejected 401. It then re-runs the two-layer gate for the user as just
re-read, so a member removed or a grant revoked stops receiving within the same
interval, closed with the code the accept-time gate would have used. The
re-check is a user load plus two indexed queries.

Delivery is best-effort and decoupled from REST (FR-MON-4): if no event ever
arrives, the socket simply stays quiet; a slow client that overflows its buffer
gets a ``gap`` frame and keeps the newest events. Nothing else depends on a
subscriber, so a closed socket never affects the control plane or REST.

Missed events are never replayed, so every status subscription opens with a
``snapshot`` frame of the persisted observed and desired states (#3428) and
assigned Worker (#3818) of its scope, and gets a
fresh one right after every ``gap`` frame whose overflow dropped status events
(#1795), or on the community stream server-set events (#3308): a
(re)connecting or overflowed client converges from the stream alone, whatever
its own resync discipline. The snapshot is read after the
subscription is registered, so no transition falls between the two
(:func:`_relay`).

The endpoints are send-only, but the socket is still read: a companion reader
task drains (and discards) anything the client sends, because uvicorn surfaces
a client disconnect only through ``receive()`` or a failing send — without the
reader, a client gone from a quiet topic would park its handler forever and
leak the subscription and its re-authz queries (#1695).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import functools
import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, WebSocket
from starlette.websockets import WebSocketDisconnect

from mc_server_dashboard_api.community.domain.permission_checker import (
    MembershipVisibility,
    PermissionChecker,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    CommunityId,
    Permission,
    ResourceRef,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    UserId as CommunityUserId,
)
from mc_server_dashboard_api.dependencies import (
    ServerCommunityLookup,
    WsDatabaseUnavailableError,
    WsHandshakeDeadline,
    WsReauthentication,
    get_current_user_ws,
    get_enabled_backup_schedules,
    get_list_servers,
    get_membership_visibility,
    get_permission_checker,
    get_read_server,
    get_real_time_events,
    get_server_community_lookup,
    get_ws_handshake_deadline,
    get_ws_reauthentication,
    log_handshake_deadline_passed,
    ws_accept_subprotocol,
    ws_database_read,
)
from mc_server_dashboard_api.fleet.domain.real_time_events import (
    EventStream,
    EventSubscription,
    RealTimeEvent,
    RealTimeEvents,
)
from mc_server_dashboard_api.http_body_limit import RequestBodyLimitRoute
from mc_server_dashboard_api.http_datetime import serialize_utc
from mc_server_dashboard_api.identity.application.authenticate_request import (
    Authentication,
)
from mc_server_dashboard_api.servers.application.manage_server import (
    EnabledBackupSchedules,
    ListServers,
    ReadServer,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import ServerNotFoundError
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId as ServersCommunityId,
)
from mc_server_dashboard_api.servers.domain.value_objects import ServerId

router = APIRouter(route_class=RequestBodyLimitRoute)

_SERVER_RESOURCE_TYPE = "server"
_SERVER_READ = Permission("server:read")

_CLOSE_BAD_REQUEST = 4400
_CLOSE_UNAUTHENTICATED = 4401
_CLOSE_FORBIDDEN = 4403
_CLOSE_NOT_FOUND = 4404
# HTTP 419 "Authentication Timeout": a previously valid credential has lapsed.
_CLOSE_TOKEN_EXPIRED = 4419
# RFC 6455 "Try Again Later": the database could not answer the check (#3313).
_CLOSE_TRY_AGAIN_LATER = 1013

# How often authentication and the two-layer authorization gate are re-run
# (wall-clock deadline). A constant, not a config knob: the check is a user load
# and two indexed queries, and a minute is a tight-enough bound on how long a
# deactivated account or a removed member can keep receiving without adding
# query load.
_REAUTHZ_INTERVAL_SECONDS = 60.0

# The ``stream`` of the status snapshot frame (#1795). Synthesised by this
# endpoint from persisted state, never published on the bus, so it is not an
# :class:`EventStream`.
_SNAPSHOT_STREAM = "snapshot"

# The streams a snapshot carries, so a gap that dropped one of them is followed
# by a fresh snapshot (:func:`_relay`): the states, and on the community stream
# the server set (#3308).
_SNAPSHOT_CARRIES = frozenset({EventStream.STATUS, EventStream.SERVERS})

# The buffered events a snapshot supersedes, discarded right before it is read
# (:func:`_relay`): those of the streams it carries, and the metrics samples
# published before the read (#4808).
_SNAPSHOT_SUPERSEDES = _SNAPSHOT_CARRIES | {EventStream.METRICS}

# The streams a client may subscribe to (the gap marker is always delivered and
# is never selectable).
_SUBSCRIBABLE: dict[str, EventStream] = {
    EventStream.STATUS.value: EventStream.STATUS,
    EventStream.LOG.value: EventStream.LOG,
    EventStream.METRICS.value: EventStream.METRICS,
    EventStream.NOTIFICATION.value: EventStream.NOTIFICATION,
}


class _UnknownStreamError(ValueError):
    """Raised when ``?streams=`` is present but names an unknown stream."""


def _parse_streams(raw: str | None) -> frozenset[EventStream]:
    """Map a comma-separated ``streams`` query to the subscribable set.

    Omitted/blank means all subscribable streams. A present token that names no
    known stream raises :class:`_UnknownStreamError` so a typo is rejected rather
    than silently widening the subscription to everything.
    """

    if not raw:
        return frozenset(_SUBSCRIBABLE.values())
    selected = set()
    for token in (t.strip() for t in raw.split(",")):
        if not token:
            continue
        if token not in _SUBSCRIBABLE:
            raise _UnknownStreamError(token)
        selected.add(_SUBSCRIBABLE[token])
    return frozenset(selected) or frozenset(_SUBSCRIBABLE.values())


@router.websocket("/communities/{community_id}/servers/{server_id}/events")
async def server_events(
    websocket: WebSocket,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    authentication: Annotated[Authentication | None, Depends(get_current_user_ws)],
    handshake: Annotated[WsHandshakeDeadline, Depends(get_ws_handshake_deadline)],
    reauthenticate: Annotated[WsReauthentication, Depends(get_ws_reauthentication)],
    visibility: Annotated[MembershipVisibility, Depends(get_membership_visibility)],
    checker: Annotated[PermissionChecker, Depends(get_permission_checker)],
    read_server: Annotated[ReadServer, Depends(get_read_server)],
    backup_schedules: Annotated[
        EnabledBackupSchedules, Depends(get_enabled_backup_schedules)
    ],
    bus: Annotated[RealTimeEvents, Depends(get_real_time_events)],
) -> None:
    if authentication is None:
        await websocket.close(code=_CLOSE_UNAUTHENTICATED)
        return

    # The two-layer gate, applied before accept; re-applied mid-stream by the
    # relay loop every re-authz interval, after re-authenticating.
    authorize = functools.partial(
        _authorize,
        community=CommunityId(community_id),
        community_id=community_id,
        server_id=server_id,
        visibility=visibility,
        checker=checker,
        read_server=read_server,
    )
    denied = await _unless_unavailable(
        functools.partial(authorize, auth_user=_auth_user(authentication)),
        outcome="handshake refused",
        deadline=handshake,
    )
    if denied is not None:
        await websocket.close(code=denied)
        return

    # A malformed ?streams= is rejected before accept (the REST 422-equivalent),
    # matching the accept-time rejection style. Omitted/blank still means "all".
    try:
        streams = _parse_streams(websocket.query_params.get("streams"))
    except _UnknownStreamError:
        await websocket.close(code=_CLOSE_BAD_REQUEST)
        return

    if not await _accept(websocket, handshake):
        return
    # The bus is keyed by the worker-reported server id string (the UUID's text
    # form, as it arrives on the control-plane stream).
    subscription = bus.subscribe(server_id=str(server_id), streams=streams)

    async def _encode(event: RealTimeEvent) -> str:
        return _encoded(event, _FRAME_SLOT, _frame)

    # Only a STATUS subscriber gets the status snapshot: a log-only client never
    # asked for status and receives none.
    snapshot = (
        functools.partial(
            _server_snapshot,
            read_server=read_server,
            backup_schedules=backup_schedules,
            community_id=community_id,
            server_id=server_id,
        )
        if EventStream.STATUS in streams
        else None
    )
    try:
        await _relay(
            websocket,
            subscription,
            reauthorize=functools.partial(
                _reauthorize, reauthenticate=reauthenticate, authorize=authorize
            ),
            encode=_encode,
            snapshot=snapshot,
            expires_at=authentication.expires_at,
        )
    finally:
        await subscription.aclose()


@router.websocket("/communities/{community_id}/events")
async def community_events(
    websocket: WebSocket,
    community_id: uuid.UUID,
    authentication: Annotated[Authentication | None, Depends(get_current_user_ws)],
    handshake: Annotated[WsHandshakeDeadline, Depends(get_ws_handshake_deadline)],
    reauthenticate: Annotated[WsReauthentication, Depends(get_ws_reauthentication)],
    visibility: Annotated[MembershipVisibility, Depends(get_membership_visibility)],
    checker: Annotated[PermissionChecker, Depends(get_permission_checker)],
    lookup: Annotated[ServerCommunityLookup, Depends(get_server_community_lookup)],
    list_servers: Annotated[ListServers, Depends(get_list_servers)],
    backup_schedules: Annotated[
        EnabledBackupSchedules, Depends(get_enabled_backup_schedules)
    ],
    bus: Annotated[RealTimeEvents, Depends(get_real_time_events)],
) -> None:
    """Stream operator events for every server of one community (#288, #1836).

    The community-level analogue of :func:`server_events`: the two-layer gate is
    applied before accept (and re-applied mid-stream), but at community scope —
    ``server:read`` with no specific resource, the honest gate for a stream that
    carries the lifecycle of all the community's servers. Only the STATUS,
    NOTIFICATION and SERVERS streams are forwarded (lifecycle transitions,
    operator notices and the servers created and deleted, #3308); log/metrics
    are per-server detail.

    Fan-out is a firehose subscription over the relay filtered by community
    membership of each event's server. An event that carries its community is
    routed by it; for any other the server->community mapping is resolved
    lazily and cached for the life of the connection, so a hot server is one
    bounded lookup; servers created after connect are picked up because the
    firehose carries every server's events.

    Worker online/offline/draining transitions are *not* included: worker state
    changes never flow through this relay today (the registry mutates in place and
    publishes nothing), so there is no honest event source to fan out — only
    the per-server STATUS and NOTIFICATION fan-out ships here.
    """

    if authentication is None:
        await websocket.close(code=_CLOSE_UNAUTHENTICATED)
        return

    authorize = functools.partial(
        _authorize_community,
        community=CommunityId(community_id),
        visibility=visibility,
        checker=checker,
    )
    denied = await _unless_unavailable(
        functools.partial(authorize, auth_user=_auth_user(authentication)),
        outcome="handshake refused",
        deadline=handshake,
    )
    if denied is not None:
        await websocket.close(code=denied)
        return

    if not await _accept(websocket, handshake):
        return
    subscription = bus.subscribe_all(
        streams=frozenset(
            {EventStream.STATUS, EventStream.NOTIFICATION, EventStream.SERVERS}
        )
    )
    # Per-connection server->community cache: each server id is looked up at most
    # once, bounding queries while the firehose may carry many servers' events.
    membership: dict[str, bool] = {}

    async def _encode(event: RealTimeEvent) -> str | None:
        # The GAP marker has no server; it is forwarded as-is so the client
        # still learns it fell behind (best-effort delivery, FR-MON-4).
        if event.stream is not EventStream.GAP and not await _in_community(
            event=event,
            community_id=community_id,
            lookup=lookup,
            membership=membership,
        ):
            return None
        return _encoded(event, _COMMUNITY_FRAME_SLOT, _community_frame)

    try:
        await _relay(
            websocket,
            subscription,
            reauthorize=functools.partial(
                _reauthorize, reauthenticate=reauthenticate, authorize=authorize
            ),
            encode=_encode,
            snapshot=functools.partial(
                _community_snapshot,
                list_servers=list_servers,
                backup_schedules=backup_schedules,
                community_id=community_id,
            ),
            expires_at=authentication.expires_at,
        )
    finally:
        await subscription.aclose()


async def _accept(websocket: WebSocket, handshake: WsHandshakeDeadline) -> bool:
    """Accept the socket, or refuse it ``1013`` if its handshake ran out of time.

    The deadline is re-checked here, right before accept, because a phase can
    answer just as it passes (#3440): by then the server may have dropped the
    connection, and accepting it would be accepting a dead handshake.
    """

    if handshake.expired():
        log_handshake_deadline_passed("handshake refused")
        await websocket.close(code=_CLOSE_TRY_AGAIN_LATER)
        return False
    await websocket.accept(subprotocol=ws_accept_subprotocol(websocket))
    return True


async def _client_gone(websocket: WebSocket) -> None:
    """Return when the client disconnects.

    The endpoints are send-only, so anything the client does send is read and
    discarded; draining is what lets the server observe the eventual
    ``websocket.disconnect`` message (#1695).
    """

    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return


async def _relay(
    websocket: WebSocket,
    subscription: EventSubscription,
    *,
    reauthorize: Callable[[], Awaitable[int | None]],
    encode: Callable[[RealTimeEvent], Awaitable[str | None]],
    snapshot: Callable[[], Awaitable[str | None]] | None,
    expires_at: dt.datetime,
) -> None:
    """Deliver events until the client goes away, authz is revoked, or ``expires_at``.

    When ``snapshot`` is given, its frame is sent first, and again right after
    a delivered GAP marker when ``take_dropped`` reports drops of the streams
    it carries (status, and the community stream's server set, #3308)
    recorded since the previous accounting check (#1795): the stream replays
    nothing, so the snapshot is what lets a (re)connecting or overflowed client
    converge without a REST round-trip. A gap that dropped only other streams
    cost the client no status, so it reads nothing — a slow client on a chatty
    log stream does not turn every gap into a DB read. A pending GAP may also
    concern losses the preceding snapshot already covers (a status event
    evicted while the previous GAP was being delivered is accounted to that
    GAP's snapshot), so it reads no further snapshot. Its ordering argument:

    - The caller has already registered ``subscription``, so every status event
      published from then on reaches the buffer.
    - Right before the snapshot is read, the buffered status events are
      discarded. Each was published before the read, and every observed-state
      write is committed before it is published (#3212), so the read sees it
      or a newer state. Delivering it after the snapshot could only roll the
      client back. The same holds for a buffered server-set event: its
      creation or deletion committed before the read, which lists the server
      set as it left it. The buffered metrics samples are discarded with them
      (#4808): every sample published before the read, which may include one
      published after the status write the read sees. The snapshot carries
      no metrics, and a client clears its samples on a snapshot that puts the
      server at rest, so a sample from before the stop, delivered after it,
      would show the server's last running numbers. A server still running
      loses only the samples until its next one.
    - A status event published after the discard is delivered after the
      snapshot, in order. One that raced the read may repeat what the snapshot
      showed, which is harmless: status frames are idempotent sets. It may also
      be older than the snapshot — published during the read, then overtaken
      by a write the read saw. Every observed-state change publishes (#3212),
      and two writes of one server publish in commit order, whichever
      connection's commit returns first (#3307), so the newer write's own
      event follows and the client ends on the newer state.

    No event is held outside the buffer while a snapshot is read: the next one
    is requested only after the previous delivery (and its post-gap snapshot)
    completed. ``snapshot`` returning ``None`` means the subscribed server no
    longer exists: the socket closes ``4404``, as the next re-authz would. A
    client gone during the read (its disconnect consumed by the reader task)
    ends the relay without a send: the server rejects any send after it.

    ``encode`` returns an event's frame text, or ``None`` for an event this
    subscriber must not receive (the community stream's membership lookup,
    which may await). The same rule applies to it: a client gone while it was
    awaited is sent nothing (#3225).

    Every database read of the relay — the snapshot, the membership lookup and
    the re-check — is bounded by :func:`ws_database_read`: one that fails on a
    transient database error or gets no answer in time closes the socket
    ``1013`` (#3313, #3426).

    Each turn of the loop races four outcomes: the next buffered event (encoded
    and sent), the wall-clock re-authz deadline expiring (``reauthorize``
    re-authenticates and re-runs the accept-time gate; a denial closes the
    socket with its code), the
    access token reaching ``expires_at`` (the socket closes ``4419`` before any
    further delivery, #1862), and the client disconnecting. Both deadlines are
    absolute wall-clock time so a busy stream cannot postpone either. The expiry
    is enforced across the whole relay, not only the wait: a snapshot read, a
    delivery or a re-authz still in flight at that instant is cancelled, so a
    slow lookup can neither hold the socket open past expiry nor send on the
    lapsed credential. Disconnect
    is observed by a companion reader task (:func:`_client_gone`) because a
    client gone from a quiet topic never wakes the delivery wait (#1695). The
    pending-event task is kept across re-checks, so no event is dropped; every
    exit path — disconnect, subscription end, revocation, expiry, an exception,
    cancellation on server shutdown — discards both helper tasks. The caller
    owns ``subscription.aclose()``.
    """

    loop = asyncio.get_running_loop()
    # The token's expiry on the loop clock: the wall-clock time it has left now.
    expiry = (
        loop.time() + (expires_at - dt.datetime.now(dt.timezone.utc)).total_seconds()
    )

    next_event: asyncio.Future[RealTimeEvent] | None = None

    async def _send_snapshot() -> int | None:
        """Send a fresh snapshot frame; return a close code to end the relay.

        Sends nothing once the client is gone (the caller sees ``disconnected``
        and stops); returns ``4404`` if the subscribed server no longer exists.
        """

        if snapshot is None:
            return None
        subscription.discard_buffered(_SNAPSHOT_SUPERSEDES)
        text = await ws_database_read(snapshot, outcome="closed at snapshot")
        if disconnected.done():
            # The client left during the read: nothing may be sent any more.
            return None
        if text is None:
            return _CLOSE_NOT_FOUND
        await websocket.send_text(text)
        return None

    async def _send_event(event: RealTimeEvent) -> None:
        """Send ``event``'s frame, unless filtered out or the client is gone."""

        text = await encode(event)
        if text is None or disconnected.done():
            # Not this subscriber's event, or the client left during the
            # encoding's lookup: nothing may be sent any more.
            return
        await websocket.send_text(text)

    async def _run() -> int | None:
        """Relay until the relay must end; return the close code, if any.

        Every terminal close is returned rather than performed, so the caller
        closes exactly once, outside the expiry scope (see below).
        """

        nonlocal next_event
        deadline = loop.time() + _REAUTHZ_INTERVAL_SECONDS
        code = await _send_snapshot()
        if code is not None or disconnected.done():
            return code
        next_event = asyncio.ensure_future(subscription.__anext__())
        while True:
            done, _pending = await asyncio.wait(
                {next_event, disconnected},
                timeout=max(0.0, deadline - loop.time()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if disconnected in done:
                return None
            # An event that completed alongside the expiry, before the lapse
            # could cancel the wait, is not delivered either.
            if loop.time() >= expiry:
                return _CLOSE_TOKEN_EXPIRED
            if next_event in done:
                try:
                    event = next_event.result()
                except StopAsyncIteration:
                    return None
                await _send_event(event)
                if (
                    event.stream is EventStream.GAP
                    and _SNAPSHOT_CARRIES & subscription.take_dropped()
                ):
                    code = await _send_snapshot()
                    if code is not None or disconnected.done():
                        return code
                next_event = asyncio.ensure_future(subscription.__anext__())
            # Check the wall-clock deadline unconditionally: a busy stream must
            # not prevent re-authorization from running.
            if loop.time() >= deadline:
                denied = await ws_database_read(
                    reauthorize, outcome="closed at re-authorization"
                )
                if denied is not None:
                    return denied
                deadline = loop.time() + _REAUTHZ_INTERVAL_SECONDS

    # The token's expiry bounds every await of the relay — snapshot reads,
    # deliveries (the community membership lookup) and re-authz alike — so
    # work still in flight at expiry is cancelled and never sends (#1862).
    lapse = asyncio.timeout_at(expiry)
    disconnected = asyncio.create_task(_client_gone(websocket))
    try:
        try:
            async with lapse:
                close_code = await _run()
        except TimeoutError:
            if not lapse.expired():
                raise
            close_code = _CLOSE_TOKEN_EXPIRED
        except WsDatabaseUnavailableError:
            close_code = _CLOSE_TRY_AGAIN_LATER
        # The one close, outside the lapse: a close once started is never
        # cancelled by the expiry nor followed by a second one (Starlette
        # rejects any send after a close). A client already gone (its
        # disconnect consumed by the reader task, possibly during cancelled
        # work) gets no close: the server rejects any send after it.
        if close_code is not None and not disconnected.done():
            await websocket.close(code=close_code)
    except WebSocketDisconnect:
        # Client went away mid-send; the caller cleans up the subscription.
        pass
    finally:
        # Cancel without awaiting: the loop collects a cancelled task on its
        # next tick, while a suspension point here would let a concurrent
        # cancellation (server shutdown, or the TestClient's scope teardown)
        # resurface through the bare-cancelled helpers stripped of its original
        # cause — an anyio cancel scope would then refuse to absorb it.
        _discard(disconnected)
        if next_event is not None:
            _discard(next_event)


def _discard(task: asyncio.Future[Any]) -> None:
    """Abandon a helper ``task``: cancel it, or consume an already-final outcome.

    Retrieving the result/exception of a task that finished just as the loop
    exited (e.g. a ``StopAsyncIteration`` completing alongside the disconnect)
    keeps the event loop from logging it as never retrieved.
    """

    if task.done():
        if not task.cancelled():
            task.exception()
    else:
        task.cancel()


async def _in_community(
    *,
    event: RealTimeEvent,
    community_id: uuid.UUID,
    lookup: ServerCommunityLookup,
    membership: dict[str, bool],
) -> bool:
    """Return whether ``event``'s server belongs to ``community_id`` (cached).

    An event that carries its community is routed by it, with no lookup: the
    deletion of a server has no row left to look up (#3308).
    """

    if event.community_id is not None:
        return event.community_id == str(community_id)
    server_id = event.server_id
    if server_id is None:
        return False
    cached = membership.get(server_id)
    if cached is None:
        owner = await ws_database_read(
            functools.partial(lookup, server_id=server_id),
            outcome="closed at membership lookup",
        )
        cached = owner == community_id
        membership[server_id] = cached
    return cached


def _auth_user(authentication: Authentication) -> AuthUser:
    """The authorization subject for an authenticated user."""

    user = authentication.user
    return AuthUser(
        user_id=CommunityUserId(user.id.value),
        is_platform_admin=user.is_platform_admin,
    )


async def _unless_unavailable(
    check: Callable[[], Awaitable[int | None]],
    *,
    outcome: str,
    deadline: WsHandshakeDeadline,
) -> int | None:
    """Run the handshake's access ``check``; return its close code, or ``1013``.

    A database that cannot answer — a transient failure, or no answer before
    the handshake's ``deadline`` — says nothing about the user's access, so it
    is no denial code (#3313, #3426, #3440; :func:`ws_database_read` logs it).
    Any other error propagates. ``outcome`` names what the ``1013`` does.
    """

    try:
        return await ws_database_read(check, outcome=outcome, deadline=deadline)
    except WsDatabaseUnavailableError:
        return _CLOSE_TRY_AGAIN_LATER


async def _reauthorize(
    *,
    reauthenticate: WsReauthentication,
    authorize: Callable[..., Awaitable[int | None]],
) -> int | None:
    """The mid-stream re-check: re-authenticate, then re-run the gate (#3227).

    Authentication is re-run exactly as REST runs it per request, so whatever
    makes the next REST call a 401 — today a deactivated or deleted account —
    closes the socket ``4401``. The gate then runs for the user as re-read,
    as it does on REST, not as the handshake saw them.
    """

    authentication = await reauthenticate()
    if authentication is None:
        return _CLOSE_UNAUTHENTICATED
    return await authorize(auth_user=_auth_user(authentication))


async def _authorize_community(
    *,
    auth_user: AuthUser,
    community: CommunityId,
    visibility: MembershipVisibility,
    checker: PermissionChecker,
) -> int | None:
    """Run the two-layer gate at community scope; return a close code or ``None``.

    Layer-1 non-membership collapses to ``4404`` (no existence signal); a member
    lacking community-level ``server:read`` is ``4403``. There is no per-resource
    server here, so the permission is checked against the community alone.
    """

    if not await visibility.is_member(
        user_id=auth_user.user_id, community_id=community
    ):
        return _CLOSE_NOT_FOUND
    resource = ResourceRef(community_id=community)
    if not await checker.can(user=auth_user, operation=_SERVER_READ, resource=resource):
        return _CLOSE_FORBIDDEN
    return None


def _community_frame(event: RealTimeEvent) -> dict[str, object]:
    """Render a community-stream frame: the per-server frame plus ``server_id``.

    ``server_id`` lets the operator route the event to the right server; it is
    ``None`` on the GAP marker (which is server-agnostic).
    """

    frame = _frame(event)
    frame["server_id"] = event.server_id
    return frame


async def _authorize(
    *,
    auth_user: AuthUser,
    community: CommunityId,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    visibility: MembershipVisibility,
    checker: PermissionChecker,
    read_server: ReadServer,
) -> int | None:
    """Run the two-layer gate; return a close code on denial, else ``None``.

    Layer-1 membership and the cross-community existence check both collapse to
    ``4404`` (no existence signal, Section 6.4); a member lacking ``server:read``
    is ``4403``. Used both before accept and on the mid-stream re-check.
    """

    # Layer-1: a non-member gets no existence signal (same posture as REST 404).
    if not await visibility.is_member(
        user_id=auth_user.user_id, community_id=community
    ):
        return _CLOSE_NOT_FOUND

    # Layer-2: per-resource server:read (a grant on this server opens it).
    resource = ResourceRef(
        community_id=community,
        resource_type=_SERVER_RESOURCE_TYPE,
        resource_id=server_id,
    )
    if not await checker.can(user=auth_user, operation=_SERVER_READ, resource=resource):
        return _CLOSE_FORBIDDEN

    # A server outside this community is reported as not-found, indistinguishable
    # from a wholly unknown one (no cross-community existence signal).
    try:
        await read_server(
            community_id=ServersCommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError:
        return _CLOSE_NOT_FOUND
    return None


def _frame(event: RealTimeEvent) -> dict[str, object]:
    """Render an event as the wire frame ``{stream, ts, payload}`` (Section 6.13).

    ``ts`` carries the Worker's authoritative ``emitted_at`` when the event has
    one, so a queued subscriber sees true event time; it falls back to the
    relay's send time when the Worker left ``emitted_at`` unset/zero (and for the
    adapter-synthesised gap marker, which has none). Frames are encoded once per
    event and shared (:func:`_encoded`), so the fallback is the first delivery's
    send time, identical for every subscriber.
    """

    ts = event.emitted_at or dt.datetime.now(dt.timezone.utc)
    return {
        "stream": event.stream.value,
        "ts": serialize_utc(ts),
        "payload": event.payload,
    }


async def _server_snapshot(
    *,
    read_server: ReadServer,
    backup_schedules: EnabledBackupSchedules,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
) -> str | None:
    """Encode the per-server status snapshot frame, or ``None`` if the server is gone.

    ``{stream: "snapshot", ts, payload: {state, desired_state,
    assigned_worker_id, crash_reason, crash_detail, crash_not_restarted,
    final_snapshot_refusal, final_snapshot_failure,
    final_snapshot_failed_worker_id, working_set_condition, backup_retention,
    creation_incomplete, working_set_torn_worker_id,
    has_enabled_backup_schedule}}`` — the persisted
    observed and desired states, the assigned Worker (or ``null``), the last
    crash (``null`` unless crashed, and whether the reconciler leaves it
    alone), the final-snapshot refusal (or ``null``), the failed final snapshot
    and its Worker (or ``null``), the working-set condition (or ``null``), the
    backup retention policy (or ``null``), whether the creation has yet to
    finish and the Worker that holds the working set torn (or ``null``), as the
    REST server read reports them, read from the one row (#3428, #3818, #3281,
    #4054, #3977, #900, #4169, #4068, #3204), and whether
    the server has an enabled backup schedule, read from its schedules after
    the row (#4167). The live ``detail`` of a state other than ``crashed`` is
    not persisted, so it has no counterpart here.
    """

    try:
        server = await read_server(
            community_id=ServersCommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError:
        return None
    return _snapshot_text(
        _snapshot_states(
            server,
            has_enabled_backup_schedule=await backup_schedules.for_server(
                ServerId(server_id)
            ),
        )
    )


async def _community_snapshot(
    *,
    list_servers: ListServers,
    backup_schedules: EnabledBackupSchedules,
    community_id: uuid.UUID,
) -> str:
    """Encode the community status snapshot frame: every server's states and Worker.

    ``{stream: "snapshot", ts, payload: {servers: [{server_id, state,
    desired_state, assigned_worker_id, crash_reason, crash_detail,
    crash_not_restarted, final_snapshot_refusal, final_snapshot_failure,
    final_snapshot_failed_worker_id, working_set_condition, backup_retention,
    creation_incomplete, working_set_torn_worker_id,
    has_enabled_backup_schedule}]}, server_id: null}`` —
    each server's observed and desired states, assigned Worker, last crash,
    final-snapshot refusal, failed final snapshot and its Worker, working-set
    condition, backup retention policy, whether its creation has yet to finish
    and the Worker that holds its working set torn, read by the one list query
    (#3428, #3818, #3281, #4054, #3977, #900, #4169, #4068, #3204), and whether
    it has an enabled backup
    schedule, read by one more (#4167) — the community frame shape,
    server-agnostic like the GAP marker. The
    list is the community's whole server set, exactly what the stream's
    community-level ``server:read`` gate already lets the subscriber see (the
    REST servers list under the same gate), so a client can also reconcile
    servers created or deleted while it was away.
    """

    servers = await list_servers(community_id=ServersCommunityId(community_id))
    backup_ids = await backup_schedules.for_servers([server.id for server in servers])
    payload: dict[str, object] = {
        "servers": [
            {
                "server_id": str(server.id.value),
                **_snapshot_states(
                    server, has_enabled_backup_schedule=server.id in backup_ids
                ),
            }
            for server in servers
        ]
    }
    return _snapshot_text(payload, server_agnostic=True)


def _snapshot_states(
    server: Server, *, has_enabled_backup_schedule: bool
) -> dict[str, object]:
    """One server's snapshot fields: states, Worker, crash, refusal, failed final
    snapshot, working-set condition, retention, whether its creation has yet to
    finish, the Worker that holds its working set torn, and whether it has an
    enabled backup schedule."""

    return {
        "state": server.observed_state.value,
        "desired_state": server.desired_state.value,
        "assigned_worker_id": (
            None
            if server.assigned_worker_id is None
            else str(server.assigned_worker_id.value)
        ),
        "crash_reason": (
            None if server.crash_reason is None else server.crash_reason.value
        ),
        "crash_detail": server.crash_detail,
        "crash_not_restarted": server.crash_not_restarted(),
        "final_snapshot_refusal": (
            None
            if server.final_snapshot_refusal is None
            else server.final_snapshot_refusal.value
        ),
        "final_snapshot_failure": (
            None
            if server.final_snapshot_failure is None
            else server.final_snapshot_failure.reason
        ),
        "final_snapshot_failed_worker_id": (
            None
            if server.final_snapshot_failure is None
            else str(server.final_snapshot_failure.worker_id.value)
        ),
        "working_set_condition": (
            None
            if server.working_set_condition is None
            else server.working_set_condition.to_json()
        ),
        "backup_retention": server.backup_retention,
        "creation_incomplete": server.creation_incomplete,
        "working_set_torn_worker_id": (
            None
            if server.working_set_torn_worker_id is None
            else str(server.working_set_torn_worker_id.value)
        ),
        "has_enabled_backup_schedule": has_enabled_backup_schedule,
    }


def _snapshot_text(payload: dict[str, object], *, server_agnostic: bool = False) -> str:
    """Encode a snapshot frame; ``ts`` is the time the snapshot was read.

    ``server_agnostic`` appends the community shape's ``server_id: null``.
    Encoded per send (a snapshot is per-subscriber, never shared), with the same
    ``json.dumps`` arguments as :func:`_encoded`.
    """

    frame: dict[str, object] = {
        "stream": _SNAPSHOT_STREAM,
        "ts": serialize_utc(dt.datetime.now(dt.timezone.utc)),
        "payload": payload,
    }
    if server_agnostic:
        frame["server_id"] = None
    return json.dumps(frame, separators=(",", ":"), ensure_ascii=False)


# Cache slots for the encoded wire text, stashed on the event instance itself —
# one per frame shape, because the community frame carries an extra
# ``server_id`` and must never share an encoding with the per-server shape.
_FRAME_SLOT = "_wire_frame_text"
_COMMUNITY_FRAME_SLOT = "_wire_community_frame_text"


def _encoded(
    event: RealTimeEvent,
    slot: str,
    build: Callable[[RealTimeEvent], dict[str, object]],
) -> str:
    """Return ``event``'s frame text, encoded once and shared by all subscribers.

    The bus hands every subscriber of a topic the *same* event object (frozen,
    built fresh per publish, never mutated afterwards), so the first delivery
    encodes the frame and stashes the text in ``slot`` on the instance; the
    remaining deliveries reuse it — O(events) serializations instead of
    O(events x subscribers) (#1701). The stash goes through ``__dict__``
    because the dataclass is frozen; it is invisible to equality/repr and is
    not carried over by ``dataclasses.replace``.

    The GAP marker is exempt: the adapter reuses one module-level instance
    across subscriptions and time, and its frame's ``ts`` is the send time,
    which must stay fresh per occurrence (a cached gap would carry the first
    gap's timestamp forever). A gap is per-subscriber anyway, so no sharing is
    lost.

    ``json.dumps`` arguments mirror Starlette's ``send_json`` so the wire bytes
    are unchanged; ``send_text`` delivers the shared text.
    """

    if event.stream is EventStream.GAP:
        return json.dumps(build(event), separators=(",", ":"), ensure_ascii=False)
    text = event.__dict__.get(slot)
    if text is None:
        text = json.dumps(build(event), separators=(",", ":"), ensure_ascii=False)
        event.__dict__[slot] = text
    return text
