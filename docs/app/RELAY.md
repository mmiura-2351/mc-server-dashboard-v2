# Game Ingress Relay

> Status: **Implemented** · Audience:
> contributors to `api/`, `worker/`, `relay/`, `proto/`, `webui/`
>
> This document is the design of the game-ingress path:
> players join a server at `<slug>.<base_domain>` with no port number, the
> Worker's IP is never exposed, and a Worker behind NAT (no public IP, no
> inbound ports) can serve players. It specifies the **relay** component,
> the dial-back **tunnel contract**, hostname routing, and session recording.
> The buf module under
> [`../../proto/`](../../proto/) is the binding contract and this document
> explains it; where they disagree, the `.proto` files win.

## Table of Contents

1. [Scope](#1-scope)
2. [Topology and components](#2-topology-and-components)
3. [Hostnames: slugs and DNS](#3-hostnames-slugs-and-dns)
4. [Join sequence](#4-join-sequence)
5. [Tunnel contract](#5-tunnel-contract)
6. [Relay-to-API contract](#6-relay-to-api-contract)
7. [Minecraft protocol handling at the relay](#7-minecraft-protocol-handling-at-the-relay)
8. [Session records and moderation](#8-session-records-and-moderation)
9. [Coexistence with the direct path](#9-coexistence-with-the-direct-path)
10. [Failure modes and blast radius](#10-failure-modes-and-blast-radius)
11. [Security posture](#11-security-posture)
12. [Operational requirements](#12-operational-requirements)
13. [Configuration](#13-configuration)
14. [Database schema](#14-database-schema)
15. [HTTP API and Web UI surface](#15-http-api-and-web-ui-surface)
16. [Decision log](#16-decision-log)
17. [Out of scope / future work](#17-out-of-scope--future-work)

---

## 1. Scope

On the direct path (Section 9) players connect to the host running the Worker on
`server.game_port` (DEPLOYMENT.md), which requires the Worker host to have a
reachable address and an open inbound port. In the target topology — each user
runs a Worker on their own PC — that exposes the operator's home IP and forces
port-forwarding.

The relay is the ingress path with these properties:

- A player joins using **only a hostname** (`<slug>.<base_domain>`), no port.
- The **Worker's IP is never visible** to players; players only ever talk to
  the relay.
- A Worker **behind NAT** — no public IP, no inbound ports — can host playable
  servers. The Worker keeps its outbound-only posture (CONTROL_PLANE.md
  Section 2).
- A **vanilla Java client** connects as-is: no client mods, no SRV records, no
  manual configuration.
- `online-mode` authentication keeps working: the relay is a byte-level
  pass-through, and Minecraft's encryption and Mojang session auth remain
  end-to-end between client and server.
- Moderation does not degrade: the relay records player IP / claimed identity
  per session (Section 8), replacing the IP visibility the Minecraft server
  process loses.

The architecture is forced by the constraints: a vanilla client can only open
a plain TCP connection, so NAT traversal without client-side software is not
possible. The only shape that satisfies these properties is a **public relay** plus a
**Worker-initiated outbound tunnel**. The hostname-routing trick is that the
Minecraft handshake packet carries the hostname the player typed, so the relay
can route by hostname after reading one plaintext packet (the Minecraft
analogue of SNI; the same principle as Infrared / mc-router).

General-purpose OSS tunnels (frp, rathole, …) are rejected as the transport:
they cannot route raw TCP by Minecraft hostname, so each server would need its
own public port — which contradicts the port-less goal — and they would add a
second credential/config surface. The relay is purpose-built and small.

---

## 2. Topology and components

```
                     *.mc.example.com  (wildcard DNS → relay IP)
                              │
                              ▼
                   ┌─────────────────────┐
 player ──TCP────► │  relay  (Go)        │ ◄──TLS tunnel conns── worker (NAT'd)
 :25565            │  - game listener    │       (outbound dial-back,
                   │  - tunnel listener  │        one per player session)
                   └──────────┬──────────┘
                              │ gRPC (TLS + relay credential)
                              ▼
                   ┌─────────────────────┐
                   │  api                │ ──control-plane stream──► worker
                   │  - RelayService     │      (TunnelDial command)
                   │  - session records  │
                   └─────────────────────┘
```

| Component | Role |
|---|---|
| **`relay/`** (top-level Go module, sibling of `worker/`) | Public data path. Accepts player TCP on the game listener, parses the handshake, resolves the hostname via the API, accepts the Worker's dial-back on the tunnel listener, and splices the two connections. Reports sessions to the API. Holds no persistent state. |
| **`api/`** | Control plane and source of truth. Serves the `RelayService` gRPC service (on the same gRPC listener as `WorkerService`), dispatches the `TunnelDial` command on the Worker stream, and owns the `slug` column, the `game_session` table, and a retention prune loop. |
| **`worker/`** | One relay-specific command handler: `TunnelDial` — dial the relay's tunnel endpoint, present a token, splice to the local game port. With Bedrock on, two more handlers, `OpenBedrockTunnel` and `CloseBedrockTunnel`, and one QUIC connection to the relay per running Bedrock server ([`BEDROCK_TUNNEL.md`](BEDROCK_TUNNEL.md)). No relay-specific config, stateless. |

The relay is a **separate Go service** (Section 16): all game
traffic is a data path, so it must not share a process with the API — an API
restart must not drop players, and Go matches the Worker toolchain and suits
a TCP splice engine. In the single-host compose deployment it runs as the
`relay` service next to `api`; in the target topology it runs wherever a
public IP lives (naturally the API host, which is already public because
Workers dial into it).

The relay is **stateless** in the REQUIREMENTS.md Section 3 sense: its only state
is in-flight TCP sessions and a short-lived status cache. Restarting it drops
active player connections (players reconnect). A restart while the API is
unreachable, or a crash, also loses the session events not yet reported: a
session whose start was among them gets no `game_session` row.

---

## 3. Hostnames: slugs and DNS

### DNS layout

One wildcard record, created once at deployment setup:

```
*.<relay.base_domain>    A/AAAA    <relay public IP>
```

e.g. `*.mc.example.com → 203.0.113.7`. Server create/delete/rename never
touches DNS; the hostname → server mapping lives entirely in the database.
The relay's game listener binds the Minecraft default port **25565**, which is
what makes the join port-less — no SRV records needed.

### The `slug` column

`server.slug` — `TEXT NOT NULL UNIQUE` (deployment-wide, unlike `name` which
is unique per community, because the hostname namespace is global).

- **Charset**: a valid lowercase DNS label — `^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$`
  (1–63 chars, no leading/trailing hyphen).
- **Auto-generated on create** by default: a 6-character random
  lowercase-alphanumeric string (`[a-z0-9]{6}`, e.g. `k7m2p9`) via
  `secrets.choice`. Retry on the (unlikely) uniqueness
  collision. Generation does not derive from `server.name` — names are
  free-form display text (often non-ASCII) and do not slugify reliably.
- **Optional explicit slug at create**: `CreateServerRequest`
  accepts an optional `slug` field. When supplied, it is validated (422
  invalid/reserved) and checked for global uniqueness (409 taken); when
  omitted or blank, a slug is auto-generated as above.
- **Renameable** by anyone holding `server:update`, via the server update
  endpoint. Validation: charset, global uniqueness (friendly 409), and a
  reserved-word list (`www`, `api`, `mail`, `relay`, `admin`, `ns1`, `ns2`,
  `mc`, …) to keep operational hostnames usable under the same domain.
- **Released on delete or rename and immediately reusable** (Section 16 —
  no cooldown). Accepted risk: a stale hostname (old invite link) can resolve
  to a different owner's new server if the slug is re-claimed. Revisit if it
  bites; a cooldown table is a small additive change.
- **Every row has one**: the column is `NOT NULL`, and the schema migration
  that introduces it generates a unique slug for every server row that
  predates it.

### Matching at the relay

The relay normalizes the handshake's `server_address`: lowercase, strip a
trailing dot, strip Forge's `\0FML…\0` suffix markers. If the result ends with
`.<base_domain>`, the remaining label is the slug; anything else (raw IP,
unknown domain, multi-label prefix) is treated as unknown — and unknown
hostnames are **dropped silently** (no protocol response), so internet
scanners learn nothing.

---

## 4. Join sequence

The login path (`next_state = 2`), end to end:

```
player        relay              api                worker            mc server
  │ TCP :25565 │                  │                   │                  │
  ├───────────►│ ① handshake +    │                   │                  │
  │            │   Login Start    │                   │                  │
  │            │   (parse, buffer)│                   │                  │
  │            ├─ ② ResolveJoin ─►│                   │                  │
  │            │   (slug, ip,     │ ③ validate,       │                  │
  │            │    intent=LOGIN) │   mint token,     │                  │
  │            │                  ├─ TunnelDial ─────►│                  │
  │            │◄─ {TUNNEL,token}─┤   {token,endpoint,│                  │
  │            │                  │    tls}           │                  │
  │            │◄────── ④ TLS dial-back + token ──────┤                  │
  │            │   (tunnel listener)                  ├── ⑤ TCP dial ───►│
  │            │                  │                   │   game port      │
  │            ├─ ⑥ replay buffered bytes ───────────►├─────────────────►│
  │◄═══════════╪═ ⑦ byte splice ═════════════════════╪═════════════════►│
  │            ├─ ⑧ SessionStart ►│                   │                  │
  │            │   … play …       │                   │                  │
  │            ├─ ⑨ SessionEnd ──►│                   │                  │
```

1. The player's client connects (wildcard DNS lands on the relay). The relay
   reads the handshake packet and, for logins, the Login Start packet —
   both are always plaintext and uncompressed (Section 7) — and buffers the
   raw bytes. Read caps: 5 s, and 1 KiB per packet.
2. The relay calls `ResolveJoin(slug, player_ip, intent)` on the API.
3. The API validates: slug exists → server `observed_state = running` →
   assigned Worker online. On success it mints a **single-use token**
   (128-bit random, 10 s TTL), dispatches a `TunnelDial` command to that
   Worker over the control-plane stream, and returns
   `{decision: TUNNEL, token}` to the relay. On a stopped server it returns
   `{decision: STOPPED}` (relay answers in-protocol, Section 7); on no such
   slug, `{decision: NOT_FOUND}` (relay drops silently).
4. The Worker dials the relay's **tunnel listener** (TLS, outbound — NAT-safe)
   and presents the token (Section 5). The relay matches it to the waiting
   player connection. If no dial-back arrives within 10 s, the relay
   disconnects the player with an in-protocol reason.
5. The Worker connects its other end to the server's game port, the one its
   container was published with at launch. It never reads the port from
   `server.properties` at the dial: the server's own code can rewrite that
   file while it runs (issue #4513). With `driver.container.network` set, as
   under compose, it dials the container by name over that network
   (`<container>:<port>`, issue #979). Without one, it dials that port on
   loopback (`127.0.0.1:<port>`; when `driver.container.game_bind_ip` is
   `0.0.0.0` the loopback dial still works, and a specific bind IP is dialed
   itself).
6. The relay replays the buffered handshake + Login Start bytes into the
   tunnel, so the Minecraft server sees a pristine client byte stream.
7. From here both directions are spliced verbatim. Minecraft's own encryption
   handshake and Mojang session auth run end-to-end through the splice —
   `online-mode` is untouched, and the relay could not read game traffic if it
   wanted to.
8. / 9. The relay batches `SessionStart` / `SessionEnd` reports to the API
   (Section 8).

Join latency cost: one relay→API round trip plus one Worker→relay TLS dial —
small messages, tens of milliseconds; imperceptible next to a Minecraft login.

The status-ping path (`next_state = 1`) follows the same resolve flow but is
relay-mediated and cached rather than blind-spliced — see Section 7.

---

## 5. Tunnel contract

**Model: one dial-back connection per player session** (frp-style), not a
multiplexed shared tunnel.

Rationale: a single multiplexed tunnel (yamux or hand-rolled framing) needs
userspace flow control and suffers TCP head-of-line blocking between players
on the same Worker. Per-session connections let the kernel's TCP stack do
flow control and congestion handling per player, isolate failures, and reduce
the relay and Worker to dumb `io.Copy` splices. The cost — one extra TLS
handshake per join, and one outbound NAT entry per active player — is
negligible at this system's scale (NFR-SCALE-1). For Java there is **no
persistent Worker↔relay connection**; the only always-on channel is the
Worker↔API gRPC stream. Bedrock adds one persistent QUIC connection per running
Bedrock server ([`BEDROCK_TUNNEL.md`](BEDROCK_TUNNEL.md)).

**`TunnelDial`** — an `ApiCommand` payload on the control-plane
stream (CONTROL_PLANE.md Section 5):

| Field | Meaning |
|---|---|
| `server_id` | Which local server the session is for. The Worker resolves it to the running instance's game port, the one its container was published with at launch, reached as Section 4 step 5 says (issue #4513); if the server is not running locally, it returns a `CommandResult` error. |
| `endpoint` | The relay tunnel endpoint to dial, `host:port` (from the relay's registration, Section 6). |
| `token` | The single-use session token to present. |
| `tls_ca_pem` | Optional PEM bundle to verify the relay's tunnel certificate against; empty means system roots (public CA). Delivered in-band so the **Worker needs zero relay configuration** — it already trusts the API over the authenticated control channel. |

`TunnelDial` is a quick command: it **bypasses the Worker's slow-lane
concurrency cap** exactly like `ServerCommand` — a join must not
queue behind a hydrate.

**Dial-back handshake** (Worker → relay tunnel listener, after TLS):

```
"MCSD-TUNNEL/1\n" + token + "\n"
```

The relay matches the token against its table of waiting player connections
(consuming it — tokens are single-use), responds with `"OK\n"`, and starts the
splice. Unknown, expired, or replayed tokens: the relay closes the connection
without a response. Tunnel connections that send nothing within 5 s are
dropped. The relay writes the `"OK\n"`, then the replayed client bytes, each
under a 5 s write deadline, which drops a connection whose write blocks that
long. A Worker that merely does not read is not dropped by them: on a fresh
connection, writes this small complete into the socket's buffers at once.

Idle policy: the splice enforces progress deadlines per direction — a 5-minute
idle read timeout and a 1-minute write-stall timeout. If no bytes arrive
within the idle window (peer is TCP-alive but silent) or a write blocks beyond
the stall window (peer's receive buffer full, peer not reading), the splice
closes both connections and releases all associated resources. Minecraft's
keep-alives (every 20 s) naturally refresh both deadlines under normal
operation.

---

## 6. Relay-to-API contract

A gRPC service in its own buf package (`mcsd.relay.v1`), served on the
API's **gRPC listener** (`server.grpc_port`) alongside
`WorkerService`. Same transport posture as the Worker (CONTROL_PLANE.md
Section 2): server-side TLS, shared-secret auth in call metadata — but a
**separate credential** (`relay.credential` on the API side), so relay and
Worker credentials rotate independently.

Unary RPCs (no persistent stream — the relay has no command inbox; everything
is relay-initiated):

```
service RelayService {
  rpc Register(RegisterRequest) returns (RegisterResponse);
  rpc ResolveJoin(ResolveJoinRequest) returns (ResolveJoinResponse);
  rpc ReportSessions(ReportSessionsRequest) returns (ReportSessionsResponse);
  rpc ValidateBedrockTunnel(ValidateBedrockTunnelRequest)
      returns (ValidateBedrockTunnelResponse);
}
```

- **`Register`** — called at relay startup, then again 60 s after each
  successful call. After a failed call the relay tries again after a random
  wait under a cap that doubles from 1 s to 30 s, or as soon as its connection
  to the API is back, whichever comes first. A connection that drops and
  recovers between two successful calls triggers no `Register`. Carries the
  relay's advertised tunnel endpoint (`tunnel.public_endpoint`), its tunnel
  CA PEM (if self-signed), and the set of session IDs still active on the
  relay. The API stores the endpoint/CA, in process memory only, for use in
  `TunnelDial` commands and **closes any `game_session` rows that are open
  but absent from the active set** — this is how sessions orphaned by a relay
  crash get an `ended_at`.
  A restarted API process has no endpoint to send, so it answers `STOPPED` to
  a join for a running server until the relay registers again (Section 10).
  One relay per deployment; a second `Register` from a different
  relay instance simply replaces the stored endpoint (last-writer-wins).
  A `Register` that changes the stored registration (the API process's first,
  or a new endpoint or CA) also makes the API send `OpenBedrockTunnel` for
  every server observed running with a Bedrock port and a Geyser it loads,
  those sent an open before the change included, so a tunnel whose open a
  restarted API could not send without an endpoint gets one (BEDROCK_TUNNEL.md
  Section 3). With the Bedrock gate off, it sends each of them
  `CloseBedrockTunnel` instead. A failure there
  does not fail the `Register`. Later `Register` calls send the opens still
  missing since that change until all are sent, so a `Register` that fails or
  runs past its deadline, or an open that fails, delays them only to the
  relay's next `Register`. The API gives the
  opens 5 s from the start of the `Register`, half the relay's 10 s deadline,
  and then stops them and answers: a database too slow to send them all must
  not fail every `Register` and leave a relay that has just started without
  its `base_domain`. The next `Register` goes on with the opens that one did
  not send.
- **`ResolveJoin`** — the per-connection routing decision described in
  Section 4. Request: `{slug, player_ip, intent: STATUS|LOGIN}`. Response:
  `{decision: TUNNEL|STOPPED|NOT_FOUND, token, server_id}` (`server_id` set
  on `TUNNEL`, carried into `SessionStart`) plus, for
  `STOPPED`, the display name and the server's `motd` override (empty when it
  has none) for the synthesized response (Section 7). The API
  dispatches `TunnelDial` as a side effect of a `TUNNEL` decision; it does
  not wait for the Worker's `CommandResult` (the Worker's "result" is the
  dial-back arriving at the relay; the `CommandResult` is still reported and
  logged for diagnostics).
- **`ReportSessions`** — batched session lifecycle events, flushed every ~5 s
  or 100 events: `SessionStart {session_id, server_id, slug, player_ip,
  username, player_uuid?, started_at}` and `SessionEnd {session_id,
  ended_at}`. Idempotent upserts keyed on the relay-minted `session_id`
  (UUID), so retries after transient API errors are safe.
- **`ValidateBedrockTunnel`** — called when the relay accepts a Worker's QUIC
  dial-out for a Bedrock tunnel (BEDROCK_TUNNEL.md). The relay has no prior
  waiter to match against (unlike the per-player join token from
  `ResolveJoin`), so it asks the API to confirm the credential. This keeps
  the relay free of a persistent server list; its own state stays limited to
  in-flight tunnel connections. The relay asks once per dial, at the
  handshake, and never again for a bound tunnel (BEDROCK_TUNNEL.md Section 3).

---

## 7. Minecraft protocol handling at the relay

The relay implements a deliberately tiny slice of the Java protocol — only
packets that are **always plaintext and uncompressed** (everything before
compression/encryption is negotiated):

| Packet | Direction | Use |
|---|---|---|
| Handshake (`0x00`): protocol version, server address, port, next state | read | routing (the hostname) and protocol-version awareness |
| Login Start (`0x00`, login state): name, UUID (version-dependent) | read + forward | session identity capture (Section 8) |
| Status Request / Response (`0x00`, status state), Ping/Pong (`0x01`) | speak | server-list pings |
| Login Disconnect (`0x00`, login state): JSON text reason | write | friendly errors |

Parsing is hardened: ≤1 KiB per packet before a routing decision, 5 s read
deadline, VarInt bounds checks; anything malformed is dropped without a
response.

**Status pings are relay-mediated, not blind-spliced.** Clients ping every
server in their saved list on every multiplayer-screen refresh; tunneling
each ping would hammer Workers with dial-backs. Instead the relay keeps a
per-slug **status cache** (default 5 s TTL):

- Cache hit → answer the Status Response and Pong locally; no API or Worker
  involvement.
- Cache miss → the per-IP join-rate cap is checked first (same budget as
  login attempts — Section 11); over the cap the connection is silently
  dropped. Under the cap, server running → resolve, tunnel, perform the
  status exchange itself (forward the buffered handshake + Status Request,
  read the Status Response), cache the JSON, answer, close. Players see the
  server's real MOTD, player count, and favicon, at most 5 s stale.
  Concurrent misses for the same slug are **coalesced**: the first performs
  the exchange and the rest wait for its result (success or failure fallback
  alike), so a burst of pings costs one ResolveJoin and one dial-back.

**Stopped servers answer in-protocol** (Section 16):

- Status ping → synthesized response: `version.protocol = -1` (renders as an
  incompatible server with the MOTD visible — the standard
  offline-placeholder trick), `version.name = "offline"` (the client shows it
  in red where the player count would be), players 0/0. The MOTD is the
  server's own `motd` override, which `ResolveJoin` carries (Section 6), so a
  stopped server keeps its formatted MOTD in the server list. A server with
  no `motd` override, or an empty one, gets `"<name> — stopped. Start it
  from the dashboard."` instead. The override is what the dashboard stores,
  while a running server shows what its `server.properties` holds, so a
  `motd` changed only in the Files tab shows while the server runs and not
  while it is stopped.
- Join attempt → Login Disconnect with the reason `"<name> — stopped. Start
  it from the dashboard."`, whatever the server's MOTD.

The synthesized MOTD is sent as a JSON text component: an empty root whose
`extra` array holds one child per run of equally styled text, for example
`§aSakura SMP §7- survival` as
`{"text":"","extra":[{"text":"Sakura SMP ","color":"green"},{"text":"- survival","color":"gray"}]}`.
The legacy `§` codes are read as the Java Edition client reads a server's
MOTD in its server list, with the one exception named below:

- `§0`–`§9` and `§a`–`§f` set one of the 16 colours (`black` … `white`) and
  clear the formats; `§k`, `§l`, `§m`, `§n`, `§o` add `obfuscated`, `bold`,
  `strikethrough`, `underlined`, `italic`. A code is case-insensitive.
- Any other code is dropped with its `§`, and so is a trailing `§`. So a hex
  colour (`§x§r§r§g§g§b§b`) is not read as one: `§x` is dropped and its
  digits act as colour codes.
- A line break stays in the text, and the style carries over it, so a
  two-line MOTD keeps its second line.
- `§r` resets the colour and the formats to the style its line began with:
  none on the first line, and on a later line the style carried over the
  line break before it. So `§6§lMy Server\n§rWelcome` keeps line 2 gold and
  bold, as the client draws it.
- The exception: the client also restarts that style where it wraps a long
  line by itself, and a `§r` after that point resets to it. The relay does
  not follow this, because the wrap point depends on the client's font; there
  `§r` resets to the style of the line as written.
- Only the properties a run has are written, and a MOTD with no text left
  gets no `extra` at all: the text-component codec refuses an empty one.

The rules are pinned by a case table,
`relay/internal/mc/testdata/legacy_text_cases.json`. The web UI reads a MOTD
by the same rules, against the same table
([`../ui/WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 6.9).

**Unknown slugs get nothing** — silent drop, no information for scanners.

Login Start parsing is **protocol-version-tolerant**: the name is always the
first field (≤16 chars); the UUID field exists only on newer protocols
(required since 1.20.2, optional in the 1.19.x range, absent before). The
relay parses by the handshake's protocol version, best-effort: `username`
recorded always, `player_uuid` when present. Unparseable login packets are
still spliced (routing already succeeded); the session is recorded with a
null username.

---

## 8. Session records and moderation

Behind the relay, the Minecraft server process sees every connection as
coming from the tunnel's local address, so **server-side IP bans stop
working**. UUID/name bans are unaffected (`online-mode` stays on). Moderation
must not degrade (Section 1), so the relay is the IP-visibility
point (Section 16: record at the relay and surface in the dashboard; no
PROXY-protocol passthrough — it is Paper-only and would not cover vanilla).

The **`game_session`** table (Section 14) is populated via
`ReportSessions`. One row per accepted **login** session (status pings are
not recorded). `username` / `player_uuid` are the values *claimed* in Login
Start — pre-authentication. With `online-mode` on, an impostor fails Mojang
auth seconds later, so a session of meaningful duration implies a verified
identity; the docs and UI nonetheless label the column "claimed identity".

**Bedrock flows** are reported through the same `ReportSessions`
path and `session.Reporter`, but the unit is a UDP flow, not an authenticated
login: the relay never parses RakNet, so a flow becomes a session only once it
crosses a threshold of *connected* client→worker datagrams (RakNet FLAG_VALID,
first byte ≥ 0x80 — `flowPromoteThreshold`, `docs/app/BEDROCK_TUNNEL.md`
Section 7). Offline packets (unconnected ping/pong, the connection handshake)
never count, so a client re-pinging a pinned server — and server-scan churn —
stay out of the history. Two caveats are inherent to a thin UDP
forwarder and accepted: `player_uuid` / `username` are null (Floodgate identity
is Geyser-side, invisible to the relay) while `player_ip` is the client's true
UDP source; and `started_at` is the promotion time (~≤1 s after connect) while
`ended_at` lags the true disconnect by 60 to 75 s: a flow is evicted once it has
carried no datagram for `flowIdleTimeout` (60 s), checked every 15 s, and a reply
from Geyser to the gone client keeps it alive longer. Java and Bedrock sessions are labelled honestly:
`SessionStart.source` (a `SessionSource` enum — `JAVA` / `BEDROCK`) is set by
the relay and persisted in the `game_session.source` column.

**Access control** (Section 16): the permission **`session:read`**,
granted to the seeded Owner role by default (DATABASE.md role seeding). The
sessions endpoint (Section 15) requires it; members with only `server:read`
do not see session data at all. Player IPs are PII — this keeps them
role-restricted.

**Retention**: `relay.session_retention_days` (API config, default **90**).
A prune loop in the API (the standard background-loop pattern, e.g.
`reconciler_loop`) deletes rows older than the window. It runs only while
`relay.enabled` is on. Rows also cascade away
when their server is deleted.

---

## 9. Coexistence with the direct path

The relay is **config-selectable, default off** (`relay.enabled`, API side): a
domain + public relay is a real prerequisite, so a single-host operator runs the
direct path with no relay setup at all (Section 16: the direct path is kept as a
fallback).

| | Direct path | Relay path |
|---|---|---|
| `relay.enabled` | `false` (default) | `true` |
| Player address | `<worker host>:<game_port>` | `<slug>.<base_domain>` |
| `driver.container.game_bind_ip` | `0.0.0.0` (compose default) | `127.0.0.1` (`MCD_WORKER_GAME_BIND_IP` in `.env` under compose) — no inbound game port at all |
| Host firewall | game-port range open | nothing inbound on the Worker |

The two paths are not mutually exclusive at the protocol level (a server can
be reachable both ways while a deployment switches from one to the other);
`relay.enabled` governs whether the relay control surface (RelayService, slug
display in the UI) is active. `game_port` allocation (`ports.py`) is the same in
both modes — the relay path dials that port too, by container name over
`driver.container.network` or on loopback without one (Section 4, step 5).

**Single-host caveat:** the relay's `0.0.0.0:25565` bind overlaps the default
game-port range (`25565..25664`). This is handled automatically: when
`relay.enabled=true` the allocator excludes any relay host binds that fall inside
the range, so the first server is assigned `25566`. Only binds
inside the range are excluded; by default that is just 25565, since the tunnel's
25665 sits above `range_end`. `ports.range_start` is a fallback knob for
shifting the range but is not needed for the documented relay setup. A server
created *before* the relay is enabled keeps its `game_port` and can still collide —
see `docs/dev/DEPLOYMENT.md`
[Single-host port collision](../dev/DEPLOYMENT.md#single-host-port-collision).

---

## 10. Failure modes and blast radius

| Failure | Effect | Recovery |
|---|---|---|
| **Relay restart/crash** | All active player sessions drop (every session's splice lives in the relay). Worst blast radius in the design — accepted for one relay; multiple relays are not provided (Section 17). | Players reconnect; tunnels re-establish per session. An orderly stop reports each dropped session's `End` before exiting (Section 17); after a crash, orphaned open `game_session` rows are closed at the next `Register`. |
| **API down** | Existing sessions unaffected (splices are relay↔worker, no API in the data path). Bedrock sessions too: a connected Bedrock tunnel outlives the API restart that revokes its token, and the new API process sends the Worker a new one; a Bedrock tunnel whose connection drops before then cannot reconnect until it arrives (BEDROCK_TUNNEL.md Section 3). New joins fail: relay disconnects with an in-protocol "try again shortly" reason. Status answered from cache while it lasts; cache-miss pings get the stopped-style response with a "dashboard unavailable" MOTD. A relay that has not registered since it started, such as one started during the outage, has no base domain yet, so it closes every login and ping with no answer. | Joins resolve again once the relay's connection to the API is back. The relay's retry after a failed `Register` has that connection try the API at once, so it is back by the relay's next `Register` at the latest: at most 30 s after the API answers when a `Register` failed during the outage, and at most 60 s, the re-register interval, when none did. Both bounds hold only if the API's name kept resolving: while it does not, gRPC's name resolver keeps a backoff of its own, which the relay does not cut short. A restarted API process, though, holds no relay registration (Section 6) and answers `STOPPED` for every running server until the relay registers again: up to about 60 s after the API is back, or as soon as the relay's connection is back when a `Register` failed during the outage. Each server's Worker must also have reconnected and reported it `running`; `docs/dev/DEPLOYMENT.md` [Reconciler grace after a worker or API restart](../dev/DEPLOYMENT.md#reconciler-grace-after-a-worker-or-api-restart) says what Java and Bedrock players see until then. |
| **Worker process dies mid-session** | Its tunnel connections die with it, so its players drop — even though the MC containers keep running (tunnel sockets are owned by the Worker process). Same blast-radius class as a Worker restart. | The restarted Worker's orphan sweep stops and removes those containers before it registers, and players rejoin once the reconciler has started each server again (`docs/dev/DEPLOYMENT.md` [Reconciler grace after a worker or API restart](../dev/DEPLOYMENT.md#reconciler-grace-after-a-worker-or-api-restart)). |
| **Worker never dials back** (crashed between command and dial, token expired) | Relay times out at 10 s, player gets Login Disconnect "could not reach the server". The Worker's `CommandResult` error (if any) is logged API-side. | Player retries. |
| **Slug renamed mid-session** | No effect; the hostname is only consulted at join time. | — |
| **Stale hostname after delete + slug re-claimed** | Players using an old link land on the new claimant's server (immediate-reuse decision, Section 3). | Operator-level concern; revisit with a cooldown if it bites. |

---

## 11. Security posture

- **Game listener** is internet-exposed and unauthenticated by nature (the
  Java protocol has nothing before Login). Mitigations: silent-drop for
  unknown hostnames and malformed traffic, parse byte/time caps, per-IP
  concurrent-connection cap (default 32) and per-IP join-rate cap (default
  10/s, gates both login attempts and status-cache-miss resolves) — both
  config. This is hygiene, not DDoS protection; volumetric defense is out of
  scope (Section 17).
- **Tunnel listener** is TLS; a connection must present a valid single-use
  128-bit token within 5 s or it is dropped without a response. Tokens are
  minted by the API, bound to one resolve, and expire in 10 s, so the
  listener offers no unauthenticated surface beyond a TLS handshake. It also
  carries a per-IP concurrent-connection cap (default 64, config) bounding how
  many pre-auth handshake windows one source IP can hold; over the cap is a
  silent close.
- **Bedrock tunnel listener** is QUIC with TLS; a dial must present its
  server's tunnel token in the hello, which the relay confirms with the API
  (`ValidateBedrockTunnel`). The API mints the token and keeps it in memory
  only, never in the database, the logs or the backups. It is valid until the
  server stops or is deleted, its Bedrock port changes, or the API process
  exits, so an API restart revokes every token. The relay checks it only at
  the hello: a revoked token refuses the next dial but ends no bound tunnel,
  and the Worker closes a stopped server's tunnel itself (BEDROCK_TUNNEL.md
  Section 3).
- **Relay↔API** matches the Worker posture: server-side TLS on the gRPC
  listener + a dedicated shared secret (`relay.credential`), constant-time
  compared (NFR-SEC-1). mTLS is reserved, not implemented, on this channel as
  on the Worker channel (CONTROL_PLANE.md Section 2).
- **Game payload privacy**: after Login Start, Minecraft's protocol
  encryption is end-to-end client↔server; the relay relays ciphertext and
  never holds key material.
- **PII**: player IPs exist in exactly two places — relay memory (in-flight)
  and the `game_session` table (retention-pruned, permission-gated). The
  relay logs IPs at debug level only.

---

## 12. Operational requirements

**`prevent-proxy-connections=false`** (the default) must remain set in each
backend server's `server.properties` when running behind the relay.

The relay proxies player connections, so the Minecraft server sees the
tunnel's local address, the **Worker's** side of its connection to the game
port (Section 8), as every player's source address, not the player's real IP.
When `prevent-proxy-connections=true`, the server sends that source IP to
Mojang's `hasJoined` session endpoint for verification; Mojang compares it
against the IP the client authenticated from. Because these two
IPs differ (tunnel vs. player), **online-mode authentication fails** and
players are kicked.

The default value is `false`, so most vanilla servers work out-of-the-box.
Operators only hit this issue if they have explicitly enabled the property.

---

## 13. Configuration

Follows CONFIGURATION.md conventions: TOML + env override
(`MCD_RELAY_*` for the relay binary), secrets via env, fail-fast on invalid
config, wiring at the edge.

**API — `[relay]` section:**

| Key | Default | Meaning |
|---|---|---|
| `relay.enabled` | `false` | Master switch: serve RelayService, expose `join_hostname`, run the prune loop. |
| `relay.credential` | — (required when enabled; secret) | Shared secret the relay presents. |
| `relay.base_domain` | — (required when enabled) | e.g. `mc.example.com`; builds `join_hostname` and validates registration. |
| `relay.game_port` | `25565` | Relay container's published game-listener host port. The allocator excludes it from the assignable game-port range when the relay is enabled. |
| `relay.tunnel_port` | `25665` | Relay container's published tunnel-listener host port. Excluded from the assignable range like `game_port`. |
| `relay.bedrock_enabled` | `false` | Bedrock ingress gate. When on (with `relay.enabled`), a server that loads a Geyser gets a Bedrock port, its responses surface `bedrock_address`/`bedrock_port`, and a start opens its tunnel (CONFIGURATION.md Section 5.13). |
| `relay.bedrock_tunnel_port` | `25675` | Relay container's published Bedrock tunnel (QUIC) UDP listener host port. Excluded from the assignable Bedrock window when the Bedrock gate is on. |
| `relay.session_retention_days` | `90` | `game_session` prune window. |

**Relay binary — `relay.toml`:**

| Key | Default | Meaning |
|---|---|---|
| `api.grpc_endpoint` / `api.credential` / `api.tls.{ca_file,insecure}` | — | Same shape as the Worker's API connection config. |
| `game.listen` | `:25565` | Public player listener. |
| `game.status_cache_seconds` | `5` | Status-ping cache TTL. |
| `game.status_cache_max_entries` | `1024` | Maximum entries in the per-slug status-ping cache; oldest entry is evicted when the limit is exceeded. Must be positive. |
| `game.max_conns_per_ip` / `game.joins_per_ip_per_second` | `32` / `10` | Hygiene caps (Section 11). The join-rate cap gates both login attempts and status-cache-miss resolves. |
| `tunnel.listen` | `:25665` | Worker dial-back listener (TLS). |
| `tunnel.max_conns_per_ip` | `64` | Per-IP concurrent-connection cap on the tunnel listener (Section 11). |
| `tunnel.public_endpoint` | — (required) | `host:port` advertised to Workers via `Register` → `TunnelDial`. No scheme, and a port from 1 to 65535. |
| `tunnel.tls.cert_file` / `tunnel.tls.key_file` | — (required) | Tunnel listener TLS material. Self-signed is fine: the matching CA PEM travels `Register` → API → `TunnelDial` → Worker verification. |
| `tunnel.tls.advertised_ca_file` | — (derive from `cert_file`) | CA bundle advertised to Workers for verifying the tunnel cert. Unset → derive from `cert_file` (self-signed). `system` → advertise empty (Workers use system roots; for a publicly-issued cert). A path → advertise that PEM. |
| `bedrock.enabled` | `false` | Master switch for the Bedrock QUIC/UDP tunnel listener. Off by default so a Java-only relay neither binds nor requires the Bedrock UDP ports below. Wired from the same operator setting as the API's `relay.bedrock_enabled`, via `MCD_RELAY_BEDROCK_ENABLED` (compose sets it from `MCD_API_RELAY__BEDROCK_ENABLED`). |
| `bedrock.tunnel_listen` | `:25675` | Bedrock QUIC tunnel listener (RFC 9221 DATAGRAM) — see [`BEDROCK_TUNNEL.md`](BEDROCK_TUNNEL.md). Reuses `tunnel.tls.{cert_file,key_file}` with a distinct ALPN; no separate cert/key config. Bound only when `bedrock.enabled` is true. |
| `bedrock.tunnel_max_conns_per_ip` | `64` | Per-IP concurrent cap on unauthenticated handshake windows on the Bedrock QUIC listener, mirroring `tunnel.max_conns_per_ip` (Section 11) — see `BEDROCK_TUNNEL.md` Section 8. |
| `bedrock.max_flows_per_ip` / `bedrock.new_flows_per_ip_per_second` | `32` / `10` | Hygiene caps on a bound Bedrock `bedrock_port`, same posture as `game.max_conns_per_ip` / `game.joins_per_ip_per_second` — see `BEDROCK_TUNNEL.md` Section 8. |
| `metrics.enabled` | `false` | Master switch for the Prometheus `/metrics` + `/healthz` HTTP endpoint (Section 13). Off by default: the relay is an edge process, so observability is opt-in. Via `MCD_RELAY_METRICS_ENABLED`. A metrics-bind failure is non-fatal (logged, relay keeps serving) — unlike the game/tunnel binds. |
| `metrics.listen` | `127.0.0.1:9090` | Metrics/health listener address. Loopback by default so the endpoint is never exposed on the public interface without an explicit choice. Via `MCD_RELAY_METRICS_LISTEN`. |
| `log.level` / `log.format` | as Worker | Standard logging keys. `log.level` takes `debug`, `info`, `warn` or `error`, as on the Worker; any other value stops the relay at startup. As on the Worker, every log line the relay writes goes through the handler and no control character is written raw ([`CONFIGURATION.md`](CONFIGURATION.md) Section 6.4): its own records, the standard `log` package's (as `WARN` records), grpc-go's (errors only unless `GRPC_GO_LOG_SEVERITY_LEVEL` asks for more), the metrics server's own errors as `ERROR` records, and the error it exits on (`relay failed`). |

A `0` in any of the per-IP caps above (`game.max_conns_per_ip`,
`game.joins_per_ip_per_second`, `tunnel.max_conns_per_ip` and the three
`bedrock.*_per_ip*` keys) turns that cap off.

A blank (empty or whitespace-only) value of a required key or of
`api.tls.ca_file` counts as unset, per the secret-blank rule of
[`CONFIGURATION.md`](CONFIGURATION.md) Section 3.

**Worker: no relay configuration.** Everything a `TunnelDial` needs arrives in
the command.

**Compose**: the `relay` service (image `mcsd-relay:dev`) joins the
`mcsd` network and publishes `25565/tcp`, `25675/udp` and `19132-19231/udp` on
every interface and `25665/tcp` on `${RELAY_CONTROL_BIND_IP:-127.0.0.1}`
([`SECURITY.md`](SECURITY.md) Section 6); like the object-store profile,
it is gated behind the `relay` compose profile so default bring-up does not start
it (DEPLOYMENT.md Section 12).

---

## 14. Database schema

The relay's persistent state lives in the API database (DATABASE.md is the
authoritative persistence reference):

- **`server.slug`** — `TEXT NOT NULL`, `UNIQUE` deployment-wide. (Distinct from
  the per-community `UNIQUE(community_id, name)` on display names.)
- **`game_session`** — one row per accepted login session, and per Bedrock
  flow the relay promotes to a session (Section 8):

| Column | Type | Notes |
|---|---|---|
| `id` | UUID PK | Relay-minted session id (idempotency key). |
| `server_id` | UUID FK → `server.id` `ON DELETE CASCADE`, NULL | Indexed with `started_at` for the newest-first listing; sessions die with the server. |
| `hostname` | TEXT NULL | The slug actually used at join (slugs are renameable; this is the hostname as typed at join time, unaffected by a later rename). An empty string, not NULL, on a Bedrock row: the relay sees no hostname there. The Sessions view shows a blank cell for it, where it shows `—` for NULL. |
| `player_ip` | INET NULL | The player's source address as seen by the relay. |
| `username` | TEXT NULL | Claimed in Login Start (Section 8). |
| `player_uuid` | UUID NULL | Claimed; present on protocols that send it. |
| `started_at` | timestamptz NULL | |
| `ended_at` | timestamptz NULL | NULL = still open (or relay crashed; healed on `Register`). |
| `source` | TEXT NULL | Relay ingress path (`java` / `bedrock`); NULL when `SessionStart.source` is `UNSPECIFIED` (a relay that does not set the field). |

`server_id` / `hostname` / `player_ip` / `started_at` are nullable only so that
a `SessionEnd` arriving before its `SessionStart` (an out-of-order batch retry,
Section 6) can create a placeholder row carrying `id` + `ended_at`; the start
fills the rest in. A row whose start the API dropped, such as one for a server
deleted before the start arrived, keeps them NULL until the retention prune
deletes it by its `ended_at`. An end that arrives after a server's deletion has
removed its session's row leaves such a row too.

- **Permission seeding**: `session:read` is in the permission catalog
  (REQUIREMENTS.md Appendix A), so the preset Owner role of a new community
  carries it (DATABASE.md role model). The Alembic migration that creates
  `game_session` also appends it, idempotently, to every preset Owner role that
  lacks it (`is_preset = true AND name = 'Owner'`).

---

## 15. HTTP API and Web UI surface

**API surface:**

- `ServerResponse` carries `slug` and `join_hostname` (`<slug>.<base_domain>`
  when `relay.enabled`, else `null` — the UI's display switch).
- Server create (`POST`) accepts an optional `slug`: omitted or
  blank auto-generates a 6-char random slug; supplied, it is validated (422
  invalid/reserved) and checked for global uniqueness (409 taken).
- Server update (`PATCH`) accepts `slug` (permission `server:update`;
  422 invalid / 409 taken).
- `GET /api/communities/{cid}/servers/{sid}/sessions` — paginated, newest
  first, requires **`session:read`**. Returns hostname, IP, claimed
  username/UUID, start/end.

**Web UI:**

- Server detail header: shows `join_hostname` with a copy button when present;
  falls back to the `:game_port` display otherwise.
- Settings tab: slug rename field with inline validation.
- Players tab: a "Sessions" view (the moderation surface), rendered only for
  holders of `session:read`.

---

## 16. Decision log

Decisions and the alternatives considered:

| Decision | Choice | Rejected alternative |
|---|---|---|
| DNS | Single wildcard record; hostname mapping in DB | Per-server DNS records via provider API (propagation waits, more failure modes) |
| Player-IP moderation | Record at relay, surface in dashboard | PROXY protocol passthrough (Paper-only, misses vanilla) |
| Slug origin | Auto-generated (6-char random `[a-z0-9]{6}`), owner-renameable; optional user-supplied slug at create | ID-derived fixed |
| Direct path | Kept, config-selectable; relay default-off | Tunnel-only (forces domain ownership on single-host operators) |
| Relay placement | Separate Go service | In-API asyncio (couples data path to control plane, API restart drops players); separate Python service |
| Stopped-server UX | In-protocol status MOTD + disconnect reason | Silent drop (indistinguishable from a typo) |
| Slug reuse | Immediate on release — accepted stale-link risk | 30-day cooldown; permanent reservation |
| IP visibility | A dedicated `session:read` permission, Owner-seeded | Bundled into `server:read` |

Further design choices, each with its rationale in the section named:
per-session dial-back over a multiplexed tunnel (Section 5); API-mediated
join signaling over a persistent relay↔worker channel (keeps the Worker's
single control connection and zero Worker-side config; cost: API must be up
for *new* joins); relay-mediated status pings with a 5 s cache (Section 7).

## 17. Out of scope / future work

- **Multiple relays / geo placement** — removes the single-relay blast
  radius and shortens player RTTs. The contract already isolates the relay
  (register + resolve + report), so adding instances is additive.
- **Volumetric DDoS protection** — upstream/provider concern.
- **Bandwidth quotas / accounting per server** — the relay is the natural
  metering point; not designed here.
- **PROXY protocol to Paper-family servers** — would restore native IP bans
  on servers that support it; revisit on demand.
- **Bedrock** (UDP/RakNet) over this document's TCP tunnel contract — not
  provided. Bedrock ingress rides a separate QUIC/DATAGRAM tunnel and public
  UDP ingress — see [`BEDROCK_TUNNEL.md`](BEDROCK_TUNNEL.md).
- **SRV-based custom domains** (player-owned domains pointing at the relay)
  — not provided; routing already keys on the full hostname, so it is additive.
- **Tracing (OpenTelemetry)** — not provided; the relay's observability is
  metrics only. The relay exposes a Prometheus `/metrics`
  endpoint plus a `/healthz` liveness probe (opt-in via `metrics.enabled`,
  default off and loopback-bound; Section 13). It carries the process/Go
  collectors (`go_goroutines`, `process_start_time_seconds`),
  `relay_build_info{version}`, and the **Java-path** series: per-IP cap
  rejections (`relay_ipcaps_rejections_total{listener,kind}`), game drops by
  reason (`relay_game_drops_total{reason}`), accepted/active sessions
  (`relay_game_sessions_accepted_total`, `relay_game_active_sessions`), tunnel
  dial-back results (`relay_tunnel_dialbacks_total{result}`), and session-report
  flush failures (`relay_session_report_flush_failures_total`). The
  **Bedrock-path** series land on the same endpoint: active
  tunnels/flows gauges (`relay_bedrock_active_tunnels`,
  `relay_bedrock_active_flows`), flow lifecycle counters
  (`relay_bedrock_flows_created_total`, `relay_bedrock_flows_evicted_total`),
  datagram throughput and drops
  (`relay_bedrock_udp_datagrams_total{direction}`,
  `relay_bedrock_datagrams_dropped_total{direction,reason}`), tunnel
  open/reject outcomes (`relay_bedrock_tunnels_opened_total`,
  `relay_bedrock_tunnels_rejected_total{reason}`), UDP bind failures
  (`relay_bedrock_bind_failures_total`), and the shared per-IP cap rejections
  reused with `listener="bedrock"`. All labels are bounded enums — no
  per-client-IP/source-address label.
- **Graceful drain on shutdown** — restart drops in-flight *player* sessions
  rather than draining them: connections are not held open, migrated, or given
  a window to finish. The drop is deliberate and immediate: on SIGTERM the
  relay stops accepting and closes both ends of every established splice (the
  splice is cancelled through its context), so each session's handler returns
  through its normal path and records its real `End` at the moment of the
  drop. A handler that has not spliced yet is not cut off; it finishes its
  bounded handshake I/O, and a login it was still resolving is answered with a
  Login Disconnect. What the process waits for is the **session-record**
  drain — `gameLn.Drain` (at most 20 s, sized to the slowest unspliced
  handler's teardown; an ordinary stop takes well under a second) for the
  handlers to finish, then the reporter's final flush (at most 10 s) — so
  those `End`s reach the API instead of the rows being healed approximately
  by `close_absent` (Sections 6 and 10), which remains the backstop for a
  hard kill. `compose.yaml` budgets that wait with `stop_grace_period: 35s`
  on the `relay` service (issues #2934, #3169).
