# Bedrock Relay Tunnel

> Status: **Implemented** · Audience: contributors to `relay/`, `worker/`, `proto/`
>
> This document is the reference for the **relay-side Bedrock (RakNet/UDP)
> tunnel**: the QUIC listener that authenticates a Worker's outbound dial-out,
> the public per-server UDP ingress, the flow table, and the datagram framing
> that carries RakNet traffic between a Bedrock client and a Worker's Geyser
> instance. It is a companion to [`RELAY.md`](RELAY.md) (the Java ingress
> design) and to [`CONTROL_PLANE.md`](CONTROL_PLANE.md) (`OpenBedrockTunnel` /
> `CloseBedrockTunnel`). The buf module under
> [`../../proto/`](../../proto/) (`mcsd.bedrocktunnel.v1`) is the binding
> contract and this document explains it; where they disagree, the `.proto`
> file wins.
>
> The Worker-side QUIC client (`worker/internal/adapters/bedrocktunnel/`)
> implements this document's wire contract as the client. For the feature-level
> overview see [`BEDROCK.md`](BEDROCK.md); for deployment (compose UDP
> exposure, firewall guidance, the manual-verification checklist) see
> `../dev/DEPLOYMENT.md` "Bedrock (Geyser)". The protocol-level end-to-end
> suite is `scripts/run_bedrock_e2e.sh` (`.github/workflows/bedrock-e2e.yml`).

## Table of Contents

1. [Scope](#1-scope)
2. [Topology](#2-topology)
3. [Lifecycle](#3-lifecycle)
4. [Handshake: TunnelHello / TunnelHelloAck](#4-handshake-tunnelhello--tunnelhelloack)
5. [Datagram framing](#5-datagram-framing)
6. [Datagram MTU](#6-datagram-mtu)
7. [Flow table](#7-flow-table)
8. [Abuse protection](#8-abuse-protection)
9. [Configuration](#9-configuration)
10. [Config-drift decision](#10-config-drift-decision)
11. [Out of scope / future work](#11-out-of-scope--future-work)

---

## 1. Scope

The relay carries Java traffic over TCP (`RELAY.md`). Bedrock (RakNet) is UDP,
runs its own reliability/congestion control, and must not be tunneled over TCP
-- a TCP carrier would stack a second retransmit/backoff loop under RakNet's
own. Bedrock therefore rides a second, independent data path in the relay
binary:

- A **QUIC listener** (RFC 9221 DATAGRAM) that a Worker dials outbound to open
  a per-server Bedrock tunnel, authenticating with a credential the API minted.
- A **per-server public UDP port** (`server.bedrock_port`), bound only while
  that server's tunnel is live, that Bedrock clients connect to.
- A **flow table** mapping Bedrock client source addresses to compact flow ids,
  so one QUIC connection can multiplex many clients.

The relay stays a **thin forwarder**: it never parses RakNet, never sees a
Minecraft protocol byte, and moves opaque datagrams in both directions. Its
only new state is the live tunnel itself (the bound UDP socket, the QUIC
connection, and that connection's flow table) -- there is no separate,
persistent server table; the authenticated QUIC dial-out from the Worker **is**
the registration.

## 2. Topology

```
Bedrock client
   |  RakNet/UDP -> <base_domain>:<bedrock_port>
   v
RELAY (public):
   - bedrock tunnel QUIC listener (bedrock.tunnel_listen, e.g. :25675/udp)
     -- accepts the Worker's outbound dial, runs the TunnelHello handshake
   - per-server UDP ingress (server.bedrock_port, bound on acceptance)
     -- per-client flow table, ipcaps hygiene
   |  QUIC connection (Worker-initiated, outbound, RFC 9221 DATAGRAM frames)
   v
WORKER (NAT-hidden):
   QUIC client -> UDP to the container's Geyser port (below)
   v
MC container: Geyser (+ Floodgate), RakNet :19132 -> local Java server
```

How the Worker reaches the container's Geyser port depends on the Worker's
`driver.container.network` ([`CONFIGURATION.md`](CONFIGURATION.md) Section
6.3):

- **Set** (the compose stack): the Worker sends to `<container name>:19132`
  over that network. The port is not published on the host.
- **Unset** (a Worker outside compose): the container driver publishes the
  container's `19132/udp` on the host loopback (`127.0.0.1`), at a port the
  Docker daemon assigns per container. It reads that port back after the start,
  and the Worker sends there. Every launch container publishes it, whether the
  server loads Geyser or not: the start command does not say, and the Worker
  learns that a server takes Bedrock players only when the API opens its
  tunnel.

The Worker always sends to container port `19132/udp`. Nothing in the system
configures the port Geyser listens on, so a Geyser that listens on another port
is not reached in either topology.

The relay's role mirrors the Java tunnel listener
(`relay/internal/tunnel/listener.go`) but over QUIC instead of TLS/TCP, and
with the roles of "connection" and "port" inverted: the Java tunnel is
per-*player-session* (one dial-back per join); the Bedrock tunnel is
per-*server* (one QUIC connection carries every Bedrock client currently
talking to that server, multiplexed by flow id).

## 3. Lifecycle

1. A Bedrock-joinable server (CONFIGURATION.md Section 5.13) reaches `running`.
   The API mints a credential and dispatches `OpenBedrockTunnel { server_id,
   relay_endpoint, bedrock_port, token, tls_ca_pem }` to the Worker over the
   control-plane stream (`CONTROL_PLANE.md`). With the Bedrock gate off, a
   server that still has a port gets a `CloseBedrockTunnel` instead, which ends
   a tunnel that was opened before the gate was turned off.
2. The Worker dials the relay's Bedrock tunnel QUIC listener at
   `relay_endpoint`, verifying the relay's certificate against `tls_ca_pem`
   (empty means system roots), and negotiates ALPN `mcsd-bedrock/1` (Section
   4).
3. On the first bidirectional QUIC stream, the Worker sends `TunnelHello
   {server_id, bedrock_port, token}`. The relay calls
   `mcsd.relay.v1.RelayService.ValidateBedrockTunnel(server_id, bedrock_port,
   token)` on the API (the relay has no local waiter to match against, unlike
   the per-player Java token -- RELAY.md Section 6 explains why) and answers with
   `TunnelHelloAck {accepted, reject_reason}`.
4. **Accepted**: the relay binds `net.ListenPacket("udp", ":<bedrock_port>")`
   and maps it to this QUIC connection -- the bind IS the registration. From
   here, datagrams pump both directions (Section 5) until the connection
   closes.
5. **Rejected** (bad credential, validation RPC failure, or the declared port
   could not be bound for a reason other than a same-server stale connection,
   which is displaced instead -- Section 3.1): the relay closes the QUIC
   connection. No UDP port is bound.
6. On server stop (`CloseBedrockTunnel` invalidates the credential API-side)
   or a QUIC disconnect, the relay unbinds the UDP port. The token is **not**
   single-use (unlike the Java per-player token): the Worker may redial with
   the same credential after a transient QUIC drop, and `ValidateBedrockTunnel`
   accepts a repeated presentation for as long as the tunnel is open
   API-side.

The relay checks the token only at the hello (step 3). This is a contract: a
bound tunnel stays bound until its connection closes or a takeover displaces
it (Section 3.1), whatever happens to its token afterwards. Revoking a token
therefore refuses the next dial but ends no connection. What ends a stopped
server's tunnel is the Worker closing it: on `CloseBedrockTunnel`, and on its
own as soon as it confirms the server's stop or sees it crash.

**API restart.** The API keeps the tokens in process memory only, never in
the database, the logs or the backups, so an API restart revokes them all. A
connected tunnel stays up, by the contract above, and the new API process
sends the Worker a new token. Which event sends it depends on the order of
the two that follow the restart:

- **The relay registers first.** The Worker's status resync then reports the
  server `running`, and the API answers it with an `OpenBedrockTunnel` that
  carries a new token.
- **The resync comes first.** The API cannot open a tunnel then, as it has no
  relay endpoint yet. Each time the relay's `Register` changes the stored
  registration, the API sends the open of every server observed running with
  a Bedrock port and a Geyser it loads, those sent an open before the change
  included (RELAY.md Section 6). With the Bedrock gate off, it sends each of
  them a `CloseBedrockTunnel` instead.

An `OpenBedrockTunnel` that differs from the Worker's tunnel only in its token
replaces the token. A connected tunnel keeps its connection and its flows, so
Bedrock players stay in the game, and its next redial presents the new token.
A tunnel that is redialing, or whose dials are refused, dials again at once
with the new token. Any other change (endpoint, port or CA) replaces the
tunnel. A tunnel whose connection drops between the API's exit and the new
token's arrival is refused until the token arrives: that is the later of the
relay's next `Register` (every 60 s) and the Worker's control-plane reconnect
(a backoff of up to 30 s). If that `Register` does not send every open,
because it fails, runs past the relay's deadline, meets a database error or
runs out of the 5 s the API gives the opens (RELAY.md Section 6), the relay's
next `Register` sends the ones still missing: its retry, after a backoff of
up to 30 s, when the call failed, and its periodic call, 60 s later, when it
succeeded. While the database stays too slow to send them all within the
5 s, each `Register` sends the missing ones that fit and leaves the rest to
the next.

Two obligations on the Worker's side of the connection (binding for the
Worker implementation):

- **Keepalives.** The relay applies an explicit 15 s QUIC idle timeout to
  every tunnel connection (`maxIdleTimeout`,
  `relay/internal/bedrock/listener.go`; the effective timeout is the minimum
  of both peers' values). A tunnel with zero connected Bedrock players -- the
  common case -- carries no datagrams, so the Worker MUST enable QUIC
  keepalives with a period well under that timeout (e.g. quic-go
  `KeepAlivePeriod` of 5 s, a third of it). This is also what holds the
  Worker's NAT mapping open. Without
  keepalives, every idle tunnel collapses at the idle timeout and the Worker
  redials in a loop forever.
- **Graceful close.** On its own shutdown and on `CloseBedrockTunnel`, the
  Worker MUST close the QUIC connection (CONNECTION_CLOSE, e.g. quic-go
  `CloseWithError`) rather than just dropping it. A redial takes the port over
  from a stale connection regardless (Section 3.1), so reconnection does not
  depend on it -- but an unclosed connection holds its UDP port and goroutines
  until either that redial displaces it or the relay notices the connection is
  gone (for a silent drop, the idle timeout), so closing promptly is the
  contract.

### 3.1 Redial and takeover

A redial while the relay has not yet noticed the *old* QUIC connection is dead
**displaces** it: a hello that passes `ValidateBedrockTunnel` for a port
already bound to another connection closes the old connection and adopts the
new one, instead of being rejected (takeover semantics). With a
gracefully-closing Worker (Section 3) no stale connection is present at all --
the CONNECTION_CLOSE frees the port before or with the redial. Takeover is what
removes the outage for ungraceful ends (Worker crash, network partition),
where the old connection would otherwise linger until the relay's explicit
15 s idle timeout (`maxIdleTimeout`, `relay/internal/bedrock/listener.go`);
that idle timeout remains the backstop for a stale connection whose server is
*not* being redialed.

Takeover needs only the live port-to-Tunnel index (`Listener.tunnels`,
`relay/internal/bedrock/listener.go`), never a server table -- it holds only
ports with a currently bound tunnel and is cleared when a tunnel's `run`
returns. It is not a new auth surface: the displacing hello passes the same
`ValidateBedrockTunnel` check as any bind, so a token holder that could claim
the port after the idle timeout claims it immediately instead, and nothing
weaker can. The displace-then-bind-then-register sequence runs under one mutex
(`Listener.mu`), so concurrent redials for the same port cannot both adopt it;
the displaced tunnel's teardown is idempotent (`Tunnel.close`, `sync.Once`) and
its stale run's `unregister` is a compare-and-delete, so it never removes the
new occupant.

## 4. Handshake: TunnelHello / TunnelHelloAck

Defined in [`../../proto/`](../../proto/) as `mcsd.bedrocktunnel.v1`
(`bedrock_tunnel.proto`) -- Go only, generated for both `worker/` and
`relay/`, since this is a Worker<->relay wire contract the API never sees;
see `proto/README.md`.

- **ALPN**: `mcsd-bedrock/1` -- distinguishes the Bedrock tunnel listener from
  any other QUIC/TLS service that might share the relay's certificate. The
  relay negotiates it via `tls.Config.NextProtos`.
- **TLS material**: the Bedrock tunnel listener reuses the **same** certificate
  as the Java tunnel listener (`tunnel.tls.cert_file` / `tunnel.tls.key_file`,
  RELAY.md Section 13) -- only the ALPN differs on the wire. This is why
  `OpenBedrockTunnel.tls_ca_pem` carries the same CA the Worker already trusts
  for `TunnelDial` (RELAY.md Section 5): one certificate, one CA, two ALPNs.
- **Stream wire format**: on the first bidirectional QUIC stream after
  connecting, each message (in either direction) is framed as a 4-byte
  big-endian length prefix followed by that many bytes of protobuf-marshaled
  message data. `TunnelHello` travels Worker -> relay; `TunnelHelloAck`
  travels relay -> Worker; this is the only exchange on the stream, and both
  sides close their side of the stream immediately after (see the proto file's
  package doc comment for the full framing note). Before authentication the
  relay drops a connection whose frame declares more than 256 bytes, and gives
  the Worker 5 s to send its `TunnelHello`
  (`relay/internal/bedrock/handshake.go`).
- **Rejection**: the relay writes a rejecting ack and then closes the QUIC
  connection. Implementation note: closing the connection immediately after
  writing races the ack's delivery (an in-flight CONNECTION_CLOSE can outrun
  unacknowledged stream data), so the relay waits for the Worker to close its
  side of the stream -- or a bounded deadline, if it does not -- before closing
  the connection (`relay/internal/bedrock/listener.go`,
  `awaitStreamPeerClose`).

## 5. Datagram framing

Once `TunnelHelloAck.accepted` is `true`, every QUIC DATAGRAM frame (RFC 9221)
on the connection, in either direction, is:

```
+------------------+---------------------------+
| flow id (4 bytes,|  RakNet payload (opaque)   |
| big-endian)       |                            |
+------------------+---------------------------+
```

- The **relay assigns flow ids**, one per distinct Bedrock client source
  address (`ip:port`) seen on the bound `bedrock_port` (Section 7).
- The **Worker only ever echoes back** the flow id it received on an inbound
  datagram when it sends the corresponding reply; it never mints one.
- A flow id the relay does not recognize (e.g. the flow was evicted for
  inactivity between the datagram going out and the reply coming back) is
  dropped, not an error.
- Flow ids are **connection-scoped**: every new QUIC connection starts a
  fresh flow table and ids restart from zero, so the Worker MUST discard any
  flow-id state it holds when it redials -- an id carried across a reconnect
  would misroute.
- Neither the relay nor this framing has any awareness of RakNet's own packet
  structure -- the payload is carried byte-for-byte.

## 6. Datagram MTU

`maxDatagramPayload = 1200` bytes (`relay/internal/bedrock/listener.go`) is
the RakNet-payload budget the relay is willing to forward in one QUIC
DATAGRAM. A client UDP datagram larger than this is silently dropped (not
forwarded) rather than fragmented -- RFC 9221 DATAGRAM frames cannot be
fragmented at all, so "conservative" is the only lever available.

**Rationale:**

- RakNet performs its own MTU discovery against whatever it believes the
  server is (the relay, from the client's perspective): it pads early
  handshake packets ("Open Connection Request 1") to a few candidate sizes,
  commonly around 1492, 1200, and 576 bytes, and falls back to the next
  smaller candidate whenever a probe gets no reply.
- The relay does not participate in RakNet, so it cannot rewrite what MTU
  RakNet settles on -- but it *can* simply decline to forward anything larger
  than its own budget. A 1492-byte probe silently fails to reach the Worker
  (dropped at the relay), RakNet retries with the next candidate, and once a
  probe fits within `maxDatagramPayload` it round-trips and RakNet locks that
  size in for the rest of the session. 1200 is one of RakNet's own common
  candidates, so this converges cleanly rather than forcing an arbitrary,
  off-menu size.
- 1200 bytes (plus the 4-byte flow id, 1204 total) fits within `quic-go`'s
  pre-path-MTU-discovery per-datagram limit (1243 bytes measured on an IPv4
  loopback connection: its 1280-byte initial packet size less the 37 bytes
  it reserves for the packet header and tag), so `SendDatagram` does not
  return `DatagramTooLargeError` even before Path MTU Discovery (RFC 8899,
  enabled by default) has run its course on a fresh connection. That holds
  only while the local link carries a 1280-byte UDP payload. When it does
  not, as on a link MTU of 1280, the first write at that size fails, `quic-go`
  falls back to 1200-byte packets, and the limit before Path MTU Discovery is
  1163 bytes, so a 1204-byte datagram does not fit. A datagram that does not
  fit is refused at the sender and RakNet's
  probe-based discovery simply steps down to the next candidate, so the
  budget degrades gracefully rather than breaking. It is also under the
  ~1400-1480 byte usable MTU commonly left by VPNs, PPPoE, and mobile
  carriers on the relay<->Worker leg -- the leg most likely to be
  constrained, since a home-NAT Worker is the target deployment.
- Once RakNet has settled on an MTU at or under this budget, it caps its own
  packet sizes to that value for the rest of the session (fragmenting larger
  reliable messages itself), so the cap is enforced once at connection time in
  practice, not per-packet in steady state -- the drop path in
  `pumpUDPToQueue` is a safety net, not the common case.

The gate is enforced on the client-to-Worker direction only (`pumpUDPToQueue`
drops an oversized client datagram); the Worker-to-client direction is not
size-checked at the relay -- an oversized Worker frame is refused at the
Worker's own QUIC datagram-size limit when sending, and post-convergence the
server side does not produce datagrams above the session's negotiated RakNet
MTU anyway. The flow table's idle window (`flowIdleTimeout`, Section 7) is an
unrelated constant. Update this section if the value changes.

## 7. Flow table

`relay/internal/bedrock.FlowTable` (`relay/internal/bedrock/flowtable.go`) is a
NAT-style address<->flow-id map, one instance per bound `bedrock_port`
(i.e. per live tunnel, not shared across servers):

- `Lookup` / `Create` split the read and allocate paths so the caller can apply
  admission checks (Section 8) before committing to a new flow.
- `AddrByID` resolves a flow id back to the client address for the
  relay-to-client direction, and -- like `Lookup` -- refreshes the entry's idle
  deadline, since a reply is as much "activity" as a fresh client datagram.
- Idle entries (default 60 s, `flowIdleTimeout`) are evicted by a periodic
  sweep (`flowSweepInterval`, 15 s) tied to the tunnel's own lifetime; eviction
  also releases the entry's `ipcaps` slot (Section 8).
- Session reporting hangs off this same flow lifecycle: `Lookup` /
  `Create` count each *connected* client->worker datagram (RakNet FLAG_VALID,
  first byte >= 0x80; offline ping/handshake packets refresh the flow but do not
  count), and once a flow crosses `flowPromoteThreshold` (a fixed const) it is
  reported to the API as a live session; idle eviction and tunnel teardown End
  it. See RELAY.md Section 8 for the full semantics and the accepted caveats.

There is deliberately no cross-tunnel flow table: a `Tunnel` (one per bound
`bedrock_port`) owns its own `FlowTable` and its own `ipcaps.IPCaps` instance,
so state for one server's Bedrock ingress cannot leak into another's and both
are freed together when the tunnel unbinds.

## 8. Abuse protection

A public UDP port with no per-packet authentication invites RakNet
unconnected-ping amplification/spam: an attacker who spoofs a victim's source
IP can make the relay reflect Geyser's larger unconnected-pong replies toward
that victim. Two kinds of lever apply -- per-IP caps bound flow *churn* (how
fast new flows appear), and a per-flow cap bounds *sustained* reflection on an
already-established flow.

The relay reuses `relay/internal/ipcaps` -- the same per-IP hygiene package the
Java game and tunnel listeners already use -- applied per bound `bedrock_port`:

- **New-flow rate cap** (`AllowJoin`): bounds how many *new* distinct clients
  (by source address) one source IP may start per second -- i.e. flow *churn*.
  Checked once, when a UDP datagram arrives from an address with no existing
  flow. It does **not** bound traffic on an already-established flow: a single
  continuously-refreshed flow (e.g. one spoofed victim endpoint) passes this
  check once and is never re-checked by it.
- **Concurrent-flow cap** (`Acquire` / `Release`): bounds how many flows one
  source IP may hold at once on a bound port. `Acquire` is called alongside the
  rate check when a flow is created; `Release` is called when the flow table's
  sweep evicts an idle flow.

Both caps are per source **IP** (not `ip:port`), matching how `ipcaps` already
treats the Java listeners, and both are configurable (Section 9).

Because those caps bound only churn, a single established flow would otherwise
reflect Geyser's amplifying unconnected-pong replies at line rate. A third
lever, in the flow table itself, closes this:

- **Per-flow unconnected-ping rate cap** (`FlowTable.AllowPing`,
  `flowPingsPerSecond`, a fixed const at 5/s -- not configurable): on the
  ingress/forward direction the relay forwards at most `flowPingsPerSecond`
  RakNet unconnected-pings (first byte `0x01`) per flow per second, counting
  each attempt. This bounds reflection/amplification exposure even for a single
  continuously-refreshed flow. Capping the forwarded ping transitively bounds
  Geyser's pong (Geyser emits an unconnected-pong only in response to a ping)
  and also saves relay-to-worker QUIC bandwidth and worker CPU. It is a *rate*
  limit, not a refusal -- legitimate clients send a few unconnected-pings for
  the server-list MOTD -- and it targets `0x01` only, so connected gameplay
  traffic (first byte `0x80`+, ACK/NAK `0xc0`/`0xa0`) is never throttled. Only
  the first byte is inspected; the relay never tracks RakNet connection state.

The cap targets `0x01` because unconnected-ping is the only *amplifying* offline
packet -- it is what elicits Geyser's larger unconnected-pong. The remaining
offline-handshake packets are forwarded per-flow-uncapped by design: `0x05`
(ID_OPEN_CONNECTION_REQUEST_1) is MTU-padded and therefore de-amplifying, and
`0x07` (ID_OPEN_CONNECTION_REQUEST_2) is cookie-gated with a small reply, so
neither is a reflection vector. On an already-established flow they also mint no
session and allocate no new relay- or worker-side flow state -- the worker
reuses the existing flow socket. Their aggregate is instead bounded per tunnel
by the single UDP reader feeding the bounded send-channel with per-datagram drop
(the decoupled pump) plus the per-IP new-flow caps above -- the same
bound that governs the `0x80`+ connected/gameplay traffic the relay must forward
uncapped. An attacker could flood that traffic instead for identical cost, so a
`0x05`/`0x07`-specific cap would not lower the worst case.

All of this is hygiene, not volumetric DDoS protection, matching the posture
RELAY.md already documents for the Java listeners (Section 11 there).

The **QUIC tunnel listener itself** carries a separate per-IP cap on
concurrent unauthenticated handshake windows
(`bedrock.tunnel_max_conns_per_ip`, default 64) -- the same posture as
the TCP tunnel listener's `tunnel.max_conns_per_ip`. Each pre-auth connection
holds relay resources through up to five phases, each bounded by
`handshakeDeadline` (5 s, `relay/internal/bedrock/handshake.go`): accepting the
handshake stream, reading the `TunnelHello`, the `ValidateBedrockTunnel` RPC,
writing the ack, and, on a rejection, waiting for the Worker to close its side
of the stream (Section 4). That is up to about 25 s, and a parseable
`TunnelHello` drives a `ValidateBedrockTunnel` RPC to the API, so the cap
bounds how many of these windows one source IP can hold at once, and with them
how many of these RPCs it can have in flight.
The slot covers only the pre-auth window: it is released once the handshake
resolves either way, so long-lived accepted tunnels do not count against it.
The cap does not bound the QUIC/TLS handshake work a source IP costs the relay.
quic-go's `Accept` returns a connection only once its QUIC/TLS handshake has
completed, and the relay takes the slot after that, so a connection over the
cap goes through the full handshake and is only then closed. Here the QUIC
listener differs from the TCP tunnel listener, which takes the slot before it
runs the TLS handshake and closes an over-cap connection without one.

## 9. Configuration

Relay binary (`relay.toml`, `MCD_RELAY_` env prefix -- see
[`CONFIGURATION.md`](CONFIGURATION.md) Section 1-2 for the general precedence
rules and RELAY.md Section 13 for the sibling Java-path keys):

| Key | Default | Meaning |
|---|---|---|
| `bedrock.enabled` | `false` | Master switch for this listener. Off by default so a Java-only relay neither binds nor requires the Bedrock UDP ports (this listener and the per-tunnel `bedrock_port` window) -- a host-port conflict on either must not take Java joins down. Wired from the same operator setting as the API's `relay.bedrock_enabled`, via `MCD_RELAY_BEDROCK_ENABLED` (compose sets it from `MCD_API_RELAY__BEDROCK_ENABLED`; `docs/dev/DEPLOYMENT.md` covers the compose port-publishing caveat). |
| `bedrock.tunnel_listen` | `:25675` | The public QUIC/UDP address Workers dial to open a Bedrock tunnel. Reuses `tunnel.tls.{cert_file,key_file}` (Section 4); no separate cert/key configuration. Bound only when `bedrock.enabled` is true. |
| `bedrock.tunnel_max_conns_per_ip` | `64` | Per-IP concurrent cap on unauthenticated handshake windows on the QUIC listener (Section 8), mirroring `tunnel.max_conns_per_ip` on the TCP tunnel listener. |
| `bedrock.max_flows_per_ip` | `32` | Per-IP concurrent-flow cap on a bound `bedrock_port` (Section 8). |
| `bedrock.new_flows_per_ip_per_second` | `10` | Per-IP new-flow rate cap on a bound `bedrock_port` (Section 8). |

`bedrock.tunnel_listen`'s default (`:25675`) intentionally matches the
API-side `relay.bedrock_tunnel_port` default (`25675`, `CONFIGURATION.md`
Section 5.13) -- see Section 10. The QUIC idle
timeout (15 s, Section 3) is a code constant (`maxIdleTimeout`), not a config
key.

## 10. Config-drift decision

The API derives `OpenBedrockTunnel.relay_endpoint` from the registered relay's
host (learned via `Register`, same as the Java tunnel endpoint) plus the
**API-side** `relay.bedrock_tunnel_port` setting -- it does not learn the
Bedrock port from the relay itself. This mirrors `relay.game_port` /
`relay.tunnel_port`: both sides are operator-configured and must agree, and
that agreement is not self-healing.

The alternative is self-advertisement: the relay reports its own Bedrock
endpoint over `Register` (mirroring how it already advertises the Java
`tunnel_endpoint`) and the API reads that registered value instead of its own
setting. The spot that would change is the `relay_endpoint` derivation in
`servers/adapters/bedrock_tunnel_sync.py` (`BedrockTunnelSyncer._open`).

**Decision: keep the config-based derivation; do not add self-advertisement.**
Reasons:

- Self-advertisement requires a breaking-additive change to
  `mcsd.relay.v1.RegisterRequest`/`RegisterResponse` (a new field) plus
  Python-side changes in `api/src/mc_server_dashboard_api/fleet/adapters/`
  (`RelayRegistration`) and `servers/adapters/bedrock_tunnel_sync.py` --
  cross-context, cross-language work for a risk the deployment already carries
  elsewhere.
- That risk is bounded and precedented: it is the exact same class of risk the
  deployment accepts for `relay.game_port` / `relay.tunnel_port` (both
  operator-configured, not self-healing), with the same mitigation -- matching
  defaults out of the box (`bedrock.tunnel_listen` here defaults to `:25675`,
  the same value as the API's `relay.bedrock_tunnel_port` default) and
  `docs/app/CONFIGURATION.md` documenting the pairing.

Should the drift bite in practice, switching is a small, additive change,
confined to the two places it touches: the `BedrockTunnelSyncer._open`
derivation above and this section.

## 11. Out of scope / future work

- **Real-client-IP passthrough** -- not provided. Geyser and the server see
  the Worker's forwarder IP, so per-client IP moderation on the server side
  does not work for Bedrock players (`BEDROCK.md` Section 4). The relay's own
  ingress caps (Section 8) do see the true client address.
- **Volumetric DDoS protection** -- not provided; the ingress caps are hygiene
  only, matching the Java listeners' posture (RELAY.md Section 11).
- **Tracing (OpenTelemetry)** -- not provided; the Bedrock path's
  observability is metrics only. Its series ride the same opt-in `/metrics`
  endpoint as the Java path (`metrics.enabled`, RELAY.md Section 13) and are
  enumerated in RELAY.md Section 17: active tunnels/flows gauges, flow lifecycle counters, datagram
  throughput and drops by reason, tunnel open/reject outcomes, UDP bind
  failures, and the shared per-IP cap rejections
  (`relay_ipcaps_rejections_total{listener="bedrock",kind}`): the new-flow
  rate cap as `kind="rate"`, and, under one `kind="conn"`, the concurrent-flow
  cap and the QUIC listener's handshake cap (Section 8). The active-flows gauge decrements on both idle eviction and tunnel
  teardown, so an abandoned flow table does not leak it. Every label is a
  bounded enum -- no per-client-IP/source-address label.
