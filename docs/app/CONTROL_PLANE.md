# Control Plane

> Status: **Design** · Audience: contributors to `api/`, `worker/`, `proto/`
>
> This document is the reference for the API↔Worker **control-plane**
> contract: the gRPC bidirectional stream, its message envelopes and
> correlation IDs, its lifecycle, the command and event messages, and how each
> maps to [`../REQUIREMENTS.md`](../REQUIREMENTS.md). The binding contract is the
> buf module under [`../../proto/`](../../proto/)
> (`mcsd.controlplane.v1`); this document explains it. Where the two disagree,
> the `.proto` files and the requirements win and this document is wrong.

## Table of Contents

1. [Scope](#1-scope)
2. [Connection model](#2-connection-model)
3. [Message envelopes and correlation](#3-message-envelopes-and-correlation)
4. [Stream lifecycle](#4-stream-lifecycle)
5. [Commands (API to Worker)](#5-commands-api-to-worker)
6. [Events (Worker to API)](#6-events-worker-to-api)
7. [Error reporting](#7-error-reporting)
8. [Requirement mapping](#8-requirement-mapping)
9. [Related documents](#9-related-documents)

---

## 1. Scope

The control plane is the lightweight, always-on command/event channel between
the API and a Worker (REQUIREMENTS.md Section 5.2). It carries small,
latency-sensitive messages: lifecycle commands, RCON/console commands,
hydrate/snapshot **triggers**, file read/edit of a running server, and the
Worker's status / log / metrics / heartbeat events.

It does **not** carry bulk data. World/JAR/backup transfer (hydrate, snapshot)
rides the separate **data plane** — an API-terminated HTTP endpoint — so large
transfers never block control traffic (REQUIREMENTS.md Section 5.2,
ARCHITECTURE.md Section 4). The control plane only *triggers* a transfer and
hands the Worker the URL and a one-time token; the bytes move out of band.

---

## 2. Connection model

The Worker initiates and maintains a single persistent gRPC **bidirectional
stream** to the API (REQUIREMENTS.md Section 5.1). One stream multiplexes
everything for that Worker; the API never dials a Worker, so Workers need no
inbound exposure and can be added or removed dynamically (ARCHITECTURE.md
Section 7.2).

The service is one RPC:

```
service WorkerService {
  rpc Session(stream WorkerMessage) returns (stream ApiMessage);
}
```

- `WorkerMessage` — everything the Worker sends (registration, command
  results, events).
- `ApiMessage` — everything the API sends (registration acknowledgement,
  commands).

The same gRPC listener also serves `RelayService`
(`mcsd.relay.v1.RelayService`) when the relay is enabled
(CONFIGURATION.md Section 5, `relay.enabled`). RelayService has its own
credential (`relay.credential`) and its own `.proto` contract
(`proto/mcsd/relay/v1/relay.proto`); see RELAY.md Section 6 for details.

The channel is authenticated, and encrypted except in the private-network
posture below (REQUIREMENTS.md NFR-SEC-1). **Authentication** is the shared
Worker credential carried in call metadata
(`authorization: Bearer <credential>`); **encryption** is server-side TLS on the
gRPC listener. The TLS material and the Worker credential are configuration
(CONFIGURATION.md Sections 5.1 and 6.1). Transport security sits below this
contract and is not modelled in the `.proto`.

**mTLS is not implemented on the API's side.** The control channel uses
server-side TLS only: the API presents a certificate the Worker verifies, and the
shared credential authenticates the Worker. Client-certificate (mTLS) verification is
not implemented; the API's `control.tls.client_ca_file` is a reserved placeholder
that keeps the config shape forward-compatible. The Worker's side is live: when
`api.tls.ca_file` is set, it loads `api.tls.client_cert_file` /
`api.tls.client_key_file` at startup, if given, and presents the pair to whatever
asks for one, such as a TLS-terminating proxy (CONFIGURATION.md Sections 5.1, 6.1).

### Deployment posture

Two ways to satisfy the encryption requirement:

1. **Direct TLS (default).** Set `control.tls.cert_file` / `control.tls.key_file`
   on the API; the gRPC listener serves TLS directly. The Worker verifies it
   against `api.tls.ca_file`. The required-unless-insecure rule means the API
   fails fast at startup if neither a cert/key pair nor `control.tls.insecure=true`
   is set (CONFIGURATION.md Section 5.1).
2. **Reverse-proxy termination.** Terminate TLS at a reverse proxy / load
   balancer in front of the API and run the gRPC listener with
   `control.tls.insecure=true` on a trusted internal network. The proxy presents
   the certificate the Worker verifies; the API-to-proxy hop must stay on a
   private link. Use this when TLS material is managed centrally at the edge.

**Plaintext on a private first-party network.** The shipped compose stack uses
neither of these. It runs the control plane in plaintext on the private `mcsd`
network: the API sets `control.tls.insecure=true`, and the Worker and the relay
set `api.tls.insecure=true`. TLS on this plane is deferred by owner decision on
issue #2600 ([`SECURITY.md`](SECURITY.md) Section 6). The posture rests on two
conditions, both of which have to keep holding: the gRPC control listener is
not published to the host, and the traffic stays on `mcsd`, whose only members
are first-party services. The Minecraft containers, the one place third-party
code runs, are on `mcsd-servers` and cannot reach `mcsd`. Attaching anything
that runs untrusted code to `mcsd`, or moving the Minecraft containers onto it,
invalidates the posture: the Worker credential rides this channel in the clear
([`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 8).

A Worker on another host must not use this posture, and the gRPC port is never
published while the listener is plaintext. Such a Worker needs TLS first: on the
listener (way 1; DEPLOYMENT.md Section 8 gives the steps), or at a proxy it dials
instead of the gRPC port (way 2). Any other plaintext use is for local
development only. The API logs a `WARN` at startup whenever the listener binds
plaintext, this posture included.

---

## 3. Message envelopes and correlation

Both directions wrap their payload in a `oneof` envelope so the single stream
can multiplex many message types and grow new ones without a new RPC. Every
envelope carries a `correlation_id` and a timestamp.

`correlation_id` pairs a message with its answer:

- An `ApiCommand` carries its own `command_id`. The matching `CommandResult`
  sets the enclosing `WorkerMessage.correlation_id` to that same `command_id`,
  so the API pairs a result to its command.
- `RegisterAck` echoes the `Register` message's `correlation_id`.
- An unsolicited event has a fresh `correlation_id`, which the API neither reads
  nor logs.

Do not count on one id to be in both logs for a failed command. The API's lines
carry the `correlation_id` of the HTTP request behind it, if any, which is a
different id, and the Worker's carry the `command_id`. So follow the command
across the two by server id and time. The API's log holds a `command_id` in some
cases, such as a command or a result it drops, or the traceback of a stop that
timed out.

```
WorkerMessage{correlation_id, emitted_at, oneof: Register | CommandResult | Event}
ApiMessage   {correlation_id, sent_at,    oneof: RegisterAck | ApiCommand}
```

`ApiCommand` itself is a second `oneof` (one command per message) carrying
`command_id` and the target `server_id`; `Event` is a `oneof` of the four event
kinds. Adding a command or event type is an additive `oneof` field — a
backward-compatible change under the module's `FILE` breaking rule.

### 3.1 Message size limit

One encoded `WorkerMessage` or `ApiMessage` is at most **4,259,840 bytes**
(4 MiB + 64 KiB), inclusive. Both sides set that number as the gRPC maximum
send *and* receive message size — the API in its server options, the Worker in
its dial options — and both are pinned to
[`proto/contract/control_plane_limits.json`](../../proto/contract/control_plane_limits.json)
(`max_message_bytes`) by a test on each side. It is a constant, not a setting.

The limit is the file cap (`max_file_bytes` in the same file: 4,194,304 bytes,
the Worker's `MaxFileBytes` and the API's `MAX_EDIT_BYTES`) plus 64 KiB for the
envelope and the path. A `ReadFile` result and an `EditFile` command at exactly
the file cap therefore fit; one byte past the cap is refused by the cap itself
(413 `file_too_large`), not by the transport. gRPC's own defaults do not carry
this: they are 4 MiB to receive, which a 4 MiB file plus its envelope exceeds.

**An over-limit message ends the stream, so neither side ever sends one.** gRPC
has no per-message refusal: the side that sends or receives a message over its
limit ends the whole `Session` with `RESOURCE_EXHAUSTED`, and with it every
server's commands on that Worker (Section 4.4). Each side therefore measures
the encoded message before sending and substitutes something that fits, logging
a WARN that names the command kind and server id (never the payload):

| Message | Largest honest size | If it would exceed the limit |
|---|---|---|
| `CommandResult.file_content` (`ReadFile`) | file cap + ~70 B | The command fails `FILE_ACCESS_DENIED` / `PAYLOAD_TOO_LARGE` (413 `file_too_large`). |
| `EditFile` command | file cap + path (≤ 4,096 B on Linux) + ~150 B | Not sent; the dispatch returns `FILE_ACCESS_DENIED` / `PAYLOAD_TOO_LARGE` (413 `file_too_large`). `ReadFile` / `ListFiles` with an oversized path are refused the same way. |
| `CommandResult.file_listing` (`ListFiles`) | 4,096 entries × ≤ ~785 B (a 255-byte name escapes to at most 765) ≈ 3.1 MiB | The Worker halves the entries until the result fits and sets `truncated`. |
| `CommandResult.command_output` (`ServerCommand`) | 1 MiB (the Worker's RCON reassembly cap), at most 3 MiB once escaped (Section 5) | The command fails `INTERNAL`. |
| `ServerCommand` command (the console line) | 1,446 bytes (`max_console_line_bytes`, below) | Not sent; the dispatch returns `INTERNAL`. Every other command kind is refused the same way. |
| `CommandError.message` | a short sentence, plus the command's quoted path, up to 3× that once escaped (Section 5) | The failure keeps its code (and file-access reason); the text is replaced. |
| `Event{LogLine}` | 8 KiB + a truncation marker (capped at the source), about 24 KiB once escaped (Section 5) | The line is dropped. |
| `Event{StatusChange}.detail` | a Worker-authored sentence or a daemon error (≤ a few KiB) | The transition is sent without its detail. |
| `Register.held_servers`, `Register.unheld_scratch_server_ids`, `RegisterAck.unknown_held_server_ids` | 38–44 B per scratch directory on the Worker, at any generation below 2,097,152 | Not guarded — operator-scale, not tenant-sized: the lists reach the limit at about 97,000 to 112,000 scratch directories on one Worker. Past that, the over-limit `Register` ends the stream on every attempt, so that Worker cannot register: registration has no command to fail in its place (issue #3363). |
| `Event{Metrics}` | at most 100 player names of at most 128 bytes each (capped at the source), about 13 KiB | — |
| `StartServer`, `RestartServer` | the `server.properties` seed (Section 5) and any owed player-group files (`edits_before_launch`), which grow with the server's operator and whitelist groups: under 1 KiB with no player and no resource pack, about 45 KiB with 200 players in both files | Not sent; the dispatch returns `INTERNAL`. |
| `Heartbeat`, `StopServer`, triggers, tunnel commands | fixed, well under 1 KiB (a tunnel CA bundle is operator configuration) | — |

A command that arrives over the limit despite this — only a peer that does not
hold this contract can send one — is still refused by the receiver's gRPC limit
and ends the stream.

**The console line has its own, much smaller limit: 1,446 UTF-8 bytes**,
inclusive (`max_console_line_bytes` in the same contract file, pinned by a test
on each side). It is what the game server accepts: the Worker forwards a line as
one RCON command packet, and the server reads each packet with a single
1,460-byte read and drops the connection, without answering, when the packet
did not fit it — 14 bytes are the packet's framing (length, id, type, two NUL
terminators). The API refuses a longer line before dispatch — at the HTTP schema
for a line being written (422), and in `SendServerCommand` for one stored before
the bound existed (a schedule's command or warning, which then fails with the
reason `console_line_too_long`). The Worker refuses one that reaches it anyway
with `INTERNAL`, before it dials RCON, so the cost is that one command.

**That limit assumes the packet reaches the server in one TCP segment.**
Vanilla's RCON listener takes a packet only from a single read. Measured on
Minecraft 1.16.5 with a direct client (issue #3366), a packet written in two
parts more than ~1 ms apart was dropped 100 times in 100, even a 114-byte one,
and two back-to-back writes were dropped 23–37% of the time. The Worker
therefore writes every RCON packet — the auth, the command and its
end-of-response marker — with a single write (pinned by a test in
`worker/internal/adapters/rcon`). A full 1,460-byte packet fits one segment
when the path MSS is at least 1,460, as on Docker's default bridge (MTU 1500,
MSS 1460), so 1,446 is exact there. A path with a smaller MSS — an overlay
network, a VPN or tunnel MTU, a NIC without segmentation offloads — splits the
packet, and a command near the limit can be dropped: on an MTU-1400 Docker
network with offloads disabled, a 1,446-byte command was dropped 1 time in
200, while commands of 1,334–1,400 bytes went through 200 times in 200. The
limit stays at 1,446 because the default deployment carries it exactly; on
such a path, a command that is dropped fails with `COMMAND_DROPPED`
(Section 7) and the API answers `409 command_dropped`. Whether the command ran
is uncertain then (see Section 7), so the user checks the console output and
the server's state before retrying, and shortens the command if it did not run.
Other Minecraft versions were not measured for this.

The Worker's "command failed" WARN logs at most 1,024 bytes of the error
message, with a truncation marker; the `CommandError.message` sent to the API is
not cut. A failure that comes back after its session ended cannot be sent at
all, so the Worker logs it at INFO instead ("command result not delivered"),
with the same fields and cap (issue #3940). The API's "fire-and-forget command
failed" WARN caps the message it logs the same way, at 1,024 characters.

---

## 4. Stream lifecycle

### 4.1 Connect and register

```
   Worker                                   API
     │  open Session stream                  │
     │ ───────────────────────────────────▶ │
     │  WorkerMessage{Register: id, caps}    │   (FR-WRK-1)
     │ ───────────────────────────────────▶ │
     │                                       │  add to Worker registry
     │   ApiMessage{RegisterAck:             │
     │              heartbeat_interval}      │   (FR-WRK-2)
     │ ◀─────────────────────────────────── │
     │                                       │
```

`Register` MUST be the first message on a fresh stream, and the API bounds the
wait for it to a few seconds: a credentialed client that connects and sends
nothing is aborted with `DEADLINE_EXCEEDED`, so an idle connect cannot park a
servicer coroutine forever. It advertises the
Worker's id, version, and `WorkerCapabilities` (available drivers, capacity
hint, host resources) — the input to the API's greedy placement
(FR-WRK-1, FR-WRK-3). It also carries `held_servers`: each server whose working
set the Worker already holds in its persistent local scratch (the non-empty
per-server scratch dirs found at startup), tagged with the **generation** that
set is at — the authoritative store generation it was last hydrated from or
snapshotted to, persisted in the scratch. The Worker signs that record and
advertises a set whose record does not verify at generation 0
([`STORAGE.md`](STORAGE.md) Section 8). The API records this so it can skip the
destructive hydrate on a same-worker restart **only when the held generation is
fresh enough** — hydrating a live, newer set would unpack the last authoritative
snapshot over it and roll the world back, while a *stale* held set (e.g. an
A→B→A leftover scratch B has advanced past) must still hydrate (Section 5.1).
It also carries `unheld_scratch_server_ids`: each server whose scratch dir exists but
holds no working set. The dir is empty, or holds only the generation marker, which is
what a server that never published anything hydrates to; a start accepts such a dir,
so a start the daemon did not answer can also leave a container for it. The API only
checks these ids for a delete (below). It never records them as held: they hold no
world a start could skip its hydrate for.

`Register` only ever describes the Worker's scratch *at connect time*, so the API
also refreshes its record **within** the session: from a successful hydrate, at the
generation that transfer served, and from a snapshot publish on which
the Worker **declared** the generation it still holds (`CommandResult.held_generation`).
Without that refresh every server **placed since** the Worker last
registered would be absent from the advertisement and read back as "nothing held" for
the whole session — so the skip gate below, and the reconciler's short held-start
grace, would almost never apply. A re-registration replaces the whole record: the
Worker's own on-disk scan always wins over the API's within-session tracking. The API
never records a generation it cannot *prove* the Worker holds — see Section 5.1.

A snapshot advances that persisted generation **only while the working dir is still the
directory the snapshot pinned when it began**. A running-id snapshot holds
no per-server reservation, so a new stream can re-place the server onto
this Worker and hydrate it while an older, dropped stream's snapshot is still finishing
— and stamping the freshly published generation onto that replacement tree would leave
the marker *newer* than the world it names, which is precisely the case the skip gate
above cannot recover from: it would skip the hydrate that corrects the tree. The Worker
skips the stamp instead (a `WARN` naming the reason; the publish itself still succeeds),
so the set stays advertised at the hydrate's generation and the next start re-hydrates.

At boot, before the first registration, the
Worker structurally fsck's each held set's region files: a periodic running-id
snapshot syncs the tree after its upload and before its gen-N marker
([`STORAGE.md`](STORAGE.md) Section 8), but the server keeps writing after that
sync, and the Worker does not sync those writes, so a power loss can leave a
durable gen-N marker next to a world they tore. A held set whose region is torn
is advertised with **`torn`** set, at the generation its marker records, which
the marker keeps (issue #3204). The set may hold the only copy of the world (the
store's copy may be the setup-only seed, or older by every snapshot the tear
refused), so the Worker neither boots it nor lets a hydrate replace it. It makes
that verdict stick by writing a **verdict file** beside the marker
(`.mcsd_generation.torn`, atomically and fsynced), because what every `Register`
carries, the first included, is a fresh read of the scratch with no fsck: the boot
verdict reaches the API only through that file. It leaves only with the set's
directory: an operator's recovery moves it away, the server's delete reclaims it, and
a stopped server's snapshot that publishes, which only a set that checks sound
reaches, removes it ([`STORAGE.md`](STORAGE.md) Section 4.7). The boot `WARN` that reports the corrupt
region names the recorded generation and the first corrupt file. If the verdict
cannot be written, the `WARN` says so, and the hydrate and the launch still check
the set themselves (Section 5). The API does not record a set advertised `torn` as
held (Section 5.1). Before the ack, it marks the server held on that Worker
(`working_set_torn_worker_id`, [`DATABASE.md`](DATABASE.md) Section 7) where the server
is unassigned or assigned to that Worker and carries no mark yet, and a write that
fails refuses the registration. While the mark stands, the API sends the server no
start on any Worker, and only a platform administrator clears it
([`STORAGE.md`](STORAGE.md) Section 4.7). The set id stays among those the API checks,
so a deleted server's torn set is still reported back for reclaim. The fsck applies a
single byte-precise region rule: a *structurally sound* scratch left by a
crashed or non-gracefully-stopped 26.x server is **live-format** — its region
files carry the legitimate unpadded (non-4096-aligned) tail — so it PASSES and
the Worker advertises its **held generation**. The skip gate (Section 5.1) can then boot
that world directly, preserving the crashed server's progression, instead of a
forced hydrate that would roll it back by up to a snapshot interval. Only a
*genuinely* torn scratch (a chunk overrunning EOF, an entry past EOF, a severed
prefix) is reported torn. The fsck requires a quiesced working set
(regionfsck's safety contract), so the Worker's startup sequence runs the
container orphan sweep first to stop any live writers before scanning — and when
that sweep **fails**, which is deliberately non-fatal, the scan advertises every
held set at the generation its marker records, **runs no fsck at all** and writes
no verdict. An
unswept orphan keeps writing into its bind-mounted scratch and nothing re-adopts
it, so a fsck there would read a world mid-write and a verdict would block a live
server; the hydrate and the launch check the set at rest themselves, while the
*advertisement* is never withheld (reporting
nothing held would make the API hydrate every server on that Worker). A Worker
that reports nothing held, or one
that does not set the field, always hydrates. The
API answers `RegisterAck`: the `heartbeat_interval` it expects,
the `transfer_deadline` that bounds a hydrate download and a whole snapshot
command Worker-side (Section 5.2), and `unknown_held_server_ids` — the subset of
`held_servers` and `unheld_scratch_server_ids` whose server the API has since deleted.
For each listed id the Worker ends a container a failed start left behind, then
reclaims the `.hydrate-<id>-*` leftovers and then the scratch dir, but does **not**
reclaim `.displaced-<id>` trees (retained for operator recovery, STORAGE.md
Section 4.6). That reclaim is **best-effort**: the
Worker skips any id that is running, that has a failed-stop orphan pending, or that
another mutating lifecycle command holds in flight, and once shutdown is signalled it
stops after the id it is on, leaving the rest untouched. An id it does not reclaim
keeps its scratch dir, so the next registration lists it in `held_servers` or
`unheld_scratch_server_ids` again and the API re-derives `unknown_held_server_ids`
from that listing. A running id is sent a stop: the Worker re-reports its
instance after the ack, and the API answers with a `StopServer` (Section 6,
issue #4802). Once the instance has stopped, its scratch waits for the Worker's
next registration.
A Worker that stays connected does not wait for a registration: once a delete commits,
the API sends `ReclaimDeletedServer` to every connected Worker (Section 5), and one that
has a scratch dir for the id, or whose driver records a container a failed start of it
left behind, runs the same reclaim for it. The ack's list is the backstop, for a Worker
that was not connected then or that skipped the id. The API looks the listed servers up
only after it has opened the new session for commands, so a delete that commits while
the lookup runs reaches the Worker either way: in the ack if the lookup sees it, or as a
`ReclaimDeletedServer` queued behind the ack if it does not. The queued report waits
only `control.command_timeout_seconds` (CONFIGURATION.md Section 5.1): a lookup slower
than that leaves it to be dropped unsent, and the id then waits for the Worker's next
registration.
The two removals happen **in that order** for the same reason: the scratch dir is
what keeps the id listed (`held_servers` or `unheld_scratch_server_ids`), and both
scans skip `.hydrate-` names,
so removing the dir first would leave any leftover unreachable by every **per-id**
pass — no later one is ever offered the id again, and only a Worker boot, which sweeps
`.hydrate-*` trees wholesale (STORAGE.md Section 4.6), still reclaims it.
Sweeping first makes an interruption **anywhere** in the
per-id body recoverable — at any shutdown budget, and for a crash or a power loss
too. That is why this leg needs no budget of its own: the Worker's
`stop_grace_period` (`compose.yaml`, 600 s) is sized for `Manager.Close`'s
stop leg, not for this one. The list is
fail-safe: a DB error on the API side yields an empty list rather than misclassifying
a live server as deleted.
The post-final-snapshot scratch GC also sweeps the `.hydrate-` leftovers first, for the
same reason, but it must never leave a half-removed scratch dir listed. The API can send
the final snapshot again when it did not get the answer, and that snapshot would publish
whatever the removal left over the whole world in the store. So the GC first renames the
dir to `.sweeping-<id>-<nonce>` in the scratch root and fsyncs the root, and only then
deletes it. Interrupted before the rename, it leaves the whole dir listed, and a repeated
final snapshot publishes the same tree again. Interrupted after it, it leaves nothing
listed: a repeated final snapshot draws the `working_set_absent` refusal
(`SERVER_NOT_FOUND`, Section 7), and the next Worker boot whose container orphan sweep
succeeds deletes the tree (STORAGE.md Section 4.6). A power loss before the fsync
returns can undo the rename, but the GC has removed nothing from the dir by then.
A refusal never rides in the ack: `RegisterAck` carries no accept/reject flag —
the API aborts the `Session` stream with a gRPC status instead — `UNAUTHENTICATED`
for a missing or wrong credential, `FAILED_PRECONDITION` when the first message is
not `Register` (or the stream ends before one arrives), `INVALID_ARGUMENT` when the
worker id is not a UUID. The Worker treats those codes as **terminal** and stops
rather than reconnecting, since re-dialing with the same rejected input would
loop forever; the stalled-connect `DEADLINE_EXCEEDED` above is the exception,
staying transient so the backoff-reconnect path (Section 4.4) retries it. So the
operator-visible signal for a Worker that will not register is the terminal
status code.

Before it acks, the API rebuilds the Worker's assignments from the database.
The registration reset them, so until the rebuild lands the Worker is no
placement candidate: its load and committed memory would read zero, and a
placement could pass its server cap and the memory gate (issue #4799). A start
of a server pinned to it answers `409 pinned_worker_unavailable` meanwhile,
with `worker_state: "not_connected"`, or `"draining"` when it is drained.
When the Worker's previous session with this process has ended, the API then
repeats that session's teardown write, which marks the Worker's servers
`unknown` (Section 4.4), stamped with the session's end (issue #3745). That
write may have failed, and the re-report after the ack covers only the servers
the Worker still holds, so a server it forgot meanwhile would otherwise keep
its last report. Its stamp is earlier than every report of the new session, and
a server the teardown's write already marked is not selected again. A previous
session still open, such as one whose path died without the API reading its
end, ends at this registration's instant, which supersedes it. Its teardown
then writes nothing (Section 4.4), so this registration makes the write,
stamped with that instant (issue #4463). Each server assigned to the Worker,
except a crashed one, then reads `unknown` from that write until the re-report
reaches it, as after a drop the API saw. A
registration whose database cannot serve this work ends with `UNAVAILABLE`
instead (issue #4050). The Worker treats that code as transient and reconnects
under its backoff, which grows with each refusal. The rebuild or the repeated
write ends the registration when it fails, or when the two have not answered
within 10 s. That deadline is a third of
the 30 s the Worker waits for the ack
([`proto/contract/control_plane_limits.json`](../../proto/contract/control_plane_limits.json)).
The database's own statement bound (`database.statement_timeout_seconds`,
CONFIGURATION.md Section 5.2) is longer than that wait, so without the deadline
a stalled database would see each registration abandoned and the same stalled
work started again. Cancelling a statement on a stalled connection takes up to
2 s more, so the refusal leaves within 12 s. A cancelled write may still
commit, and its stamp keeps it behind every later report. By then the Worker is marked
offline, and no session for commands is open. The held-server lookup shares
the deadline: a lookup still running at it sends the ack with an empty
`unknown_held_server_ids`, as a failed one does.

Once the API has acknowledged a registration, the Worker re-reports what it holds: a
`StatusChange` for each live instance at its current state,
`SERVER_STATE_UNKNOWN` for each failed-stop orphan (Section 6), and, for a server
held only as the reservation of a command still in flight from the previous session,
the state of that command's current leg (#3302): `SERVER_STATE_STOPPING` for a stop
or a restart's stop leg, `SERVER_STATE_STARTING` for a start, or a restart's
relaunch, whose instance is not yet registered. Without that report the row kept the
`unknown` the disconnect wrote until the command's terminal report, and a restart's
stop leg read as `(running, unknown)`, which the reconciler redispatches a start for,
instead of `(running, stopping)`, which it stands back from for the restart budget
(CONFIGURATION.md Section 5.6). A reported command's own events settle the row as
it goes on: a stop's `STOPPED`, or a launch's `STARTING` and `RUNNING` once its instance
registers. A launch reported `SERVER_STATE_STARTING` that ends without an instance —
refused, failed, cancelled or past its deadline — is reported `SERVER_STATE_STOPPED`.
Nothing else would correct the row: a failed launch emits no status, its
`CommandResult` went to the session that dropped, and a restart's `STOPPED` from its
stop leg went out before the resync. The row would otherwise stay at
`(running, starting)`, which the reconciler never selects. At `stopped` it
redispatches the start under its usual rules. The report goes out before the
Worker releases the reservation, so a replacement command's events follow it. A
launch no resync reported gets no such report, as before: on an unbroken session the
API settles it from the `CommandResult`. A reservation that changes no lifecycle
state — a hydrate, a snapshot of a stopped server, the deleted-server scratch
reclaim — is not reported. So a hydrate still in flight from the previous
session leaves an assigned, `desired=running` server `unknown`. A row that read
`crashed` when the reconciler re-sent its start keeps `crashed` instead: the
disconnect leaves a crashed row as it is (Section 4.4), and a re-sent start
writes no observed state when its hydrate goes unanswered. The hydrate runs under its
session's context, which the Worker cancels when that session ends, before it
reconnects, so the hydrate holds the reservation only until its transfer
notices. If it still holds it once the grace and any backoff have passed, the
reconciler's re-sent start is refused `BUSY` on every tick until the hydrate
releases the reservation, since `BUSY` adds no backoff (CONFIGURATION.md
Section 5.6). This is an accepted residual (issue #3588): the reservation keeps
the start out, so it costs refused re-sends and a row that reads `unknown` or
`crashed` meanwhile, not a wrong state. Each
server is reported once: a live instance and a reservation never share an id, and a failed-stop orphan whose retry stop holds the reservation is
reported `SERVER_STATE_UNKNOWN`, since whether that process is gone is exactly what
the Worker cannot say. The first such resync
after a Worker **boot** also reports `STOPPED` for each server whose container the
startup orphan sweep removed — an exited container left by a stop the previous process
handed to the daemon at shutdown, or a server container still running after the
previous process was killed, which the sweep stopped. Nothing else tells the API about those servers, so without the
report their rows kept the state from before the restart (`unknown` under a stop,
`running` under a crash) until the reconciler's slow path. A server counts only when
**every** container listed under its id — a Forge server can leave its installer beside
its launch container — was stopped and removed without an error, so a sweep that
fails, which is non-fatal, reports only the servers it finished, never one whose
container may still be running. A swept server the Worker holds again by the time of
the resync gets no `STOPPED`: a live instance is reported at its current state and a
failed-stop orphan as `SERVER_STATE_UNKNOWN`, and a reservation for an in-flight
command at its leg or not at all, as above. The report is made once per boot: a
session that ends before its `RegisterAck` keeps it for the next session, and a plain
reconnect without a reboot sends none. It is an ordinary `StatusChange` from the
assigned Worker: under `desired=stopped` it moves the row to `stopped`, and the final
snapshot and release of the assignment stay with the stop convergence that settles any
`(stopped, stopped, assigned)` row; under `desired=running` it is a divergence like any
other unexpected stop, which the reconciler restarts after its grace (CONFIGURATION.md
Section 5.6).

No resync report is queued behind a newer event for the same server (#3587). The API
stamps each `StatusChange` as it reads it (Section 4.2), so a report queued after the
event that superseded it, such as a stop's `STOPPED` that landed between the Worker
reading the state and sending the report, is read after that event and stamped later,
and would set the row back to the older state until the reconciler's slow path. The
Worker reads each server's state and queues its report in one critical section. A
command, an instance's status forwarding or the orphan converger has to enter that
section to change the state or to queue an event for the server, so its events follow
the report. The one event that comes before the record changes is an instance's own
terminal state. A failed-stop orphan, a stop or a restart's stop leg whose instance
has already reported `STOPPED` or `CRASHED` while the Worker still holds the record is
therefore reported at that terminal state, not `SERVER_STATE_UNKNOWN` or
`SERVER_STATE_STOPPING`.

Any instance that has ended is reported with its own terminal event, never a bare
state (#3621). This covers a live instance whose `CRASHED` is not forwarded yet as
well as the cases above, and a crash keeps its `detail` and `crash_reason`. Otherwise
the reconnected API would get a crash it cannot explain. On a full stream the report
would also take the place of a classified crash still waiting to be sent for that
server, since a waiting event is replaced by the newer one.

The failed-stop orphan converger (Section 6) follows the same rule for its own reports
(#3596). Its liveness probe runs outside that section, and the orphan can exit on its
own while the probe is out. After a failed probe, the converger re-checks the record
in the section and drops its `SERVER_STATE_UNKNOWN` if the record is gone or now
names a different instance, or if the instance has already reached `STOPPED` or
`CRASHED`. When it retires a stranded record, it queues the instance's terminal, or a
`STOPPED` when it has none, in the same section, so a replacement command that claims
the freed id queues its events after it.

An instance's own status forwarding follows the same rule when its server changes
hands (#3597). The handoff is a crash, a stop that confirmed termination or the
retirement of a stranded orphan record. The stop can be a plain stop, a restart's stop leg, or a
retry stop of a failed-stop orphan, by the operator or the converger. After the
handoff come a restart's relaunch, reported `SERVER_STATE_STARTING` by a resync, or
a replacement command that claims the freed id. The forwarding of the old instance's
events runs apart from both, and two dead probes do not prove it has drained. So
without more, the old instance's late `STOPPED` could follow the new leg's or the
replacement's events and leave the row at `stopped` over a server that is starting
or running. The Worker therefore ends the old instance's forwarding in the same
critical section as the handoff, before the id can pass to anything else. A crash
releases the id in the section that queues the `CRASHED`. When the old instance's
`STOPPED` or `CRASHED` is not on the stream yet, the stop or the retirement queues it
there in its place. It is the instance's own terminal, which the driver records
before it reports the state, so a crash keeps its `detail` and `crash_reason`, the
OOM and Java guidance and the Forge install log a client shows. Only an instance
with no terminal yet is reported as a bare `STOPPED`. The retirement reports the
instance's terminal even when it is already on the stream (#3616): the same state,
`detail` and `crash_reason` again, so a crash the forwarding already delivered is not
overwritten by a bare `STOPPED`.
Whatever the old instance's forwarding still holds is then dropped, an intermediate
state such as `STOPPING` included. The old instance's terminal is reported ahead of
everything that follows the handoff, and the handoff never waits on the
forwarding.

### 4.2 Steady state

```
   Worker                                   API
     │  Event{Heartbeat}  (every interval)   │   (FR-WRK-2)
     │ ───────────────────────────────────▶ │
     │  Event{StatusChange | LogLine |       │   (FR-MON-1..3)
     │        Metrics}                       │
     │ ───────────────────────────────────▶ │
     │                                       │
     │   ApiCommand{command_id, server_id,   │   (FR-SRV-2/5,
     │              start | stop | ...}      │    Section 6.9)
     │ ◀─────────────────────────────────── │
     │  CommandResult{correlation_id =       │
     │      command_id, success | error}     │   (NFR-OBS-1)
     │ ───────────────────────────────────▶ │
```

Commands and events interleave freely on the one stream. The API may have
several commands in flight; `command_id` keeps each result matched to its
command.

A command does not always start as soon as the Worker receives it. The Worker
runs one server's commands one at a time, in the order they arrive on the
session, so a command waits behind an earlier one for the same server: a start
sent during a restart's stop leg waits for the whole restart. The one exception
is a `SnapshotTrigger`: the `ServerCommand`s and `TunnelDial`s queued directly
behind it run while it does, so a backup, which can take minutes, does not hold
up the console or a player's join (issue #3659). Any other command waits for the
snapshot to answer, and the commands queued behind that command wait with it,
so a start, stop or restart and a `ServerCommand` or `TunnelDial` keep their
order whichever is sent first. Long-running commands also share a small
Worker-wide concurrency cap, so a command can wait for a slot behind other
servers' work. `ServerCommand`, `TunnelDial`, `OpenBedrockTunnel`,
`CloseBedrockTunnel` and `ReclaimDeletedServer` skip the cap but still wait
their turn in their server's order, except as above. The API waits only a bounded
time for each result, so each command it waits for, except a stop's final
snapshot, carries an expiry, `expires_after`. A command still
waiting when its expiry runs out is answered `EXPIRED` and is never executed
(Section 5, "Expiry").

**Delivery.** The API handles the Worker's messages one at a time, in the order
they arrive, except heartbeats, which it records as it reads them (Section 4.3).
When handling a message fails because the database is unavailable, the API holds
the message and retries it in place, and the messages behind it wait (issue
#3614). The hold also starts when a first attempt is still running after 3 s,
and the API goes on awaiting that attempt (issue #4042): a database that hangs
rather than refuses fails a statement only at `database.statement_timeout_seconds`
(CONFIGURATION.md Section 5.2), or at up to twice that on a connection gone
silent, and by then a busy log stream behind the message would have filled the
queue and ended the session, since the Worker drops a stream whose send stalls
for 10 s. Cancelling the attempt instead could abandon a commit that still
lands, and its retry would then apply the message a second time.
If the attempt then succeeds, the hold ends; if it fails as an outage, the
retries follow. Only the first attempt has the 3 s deadline. The retries back
off from 0.5 s, doubling up to 10 s, with no time budget. A `StatusChange` is
stamped when the API reads it off the stream, before it waits for anything, and
each attempt of it carries that stamp, a held one's retries included (issue
#4118). Its write is dropped for a server whose state is stamped later, or at the
same instant; only a retry is applied at its own stamp, which its first attempt
may have written with the answer lost. A `CommandResult` is stamped the same way.
When the command's caller converges a server's observed state from the Worker's
answer (Section 6), the write carries that stamp, not the instant it is made
(issue #4117). So a report read after the answer outlasts the convergence, and
one read before it does not, whichever is written first. The reconciler's record
that the answer settled the command, a refused stop or a finished stop whose
write failed, carries it too, so a report read after the answer supersedes that
record (CONFIGURATION.md Section 5.6). The hold ends when the message is applied,
or when the session ends:

- When the Worker closes the stream, the held message gets one last attempt,
  and so does each message queued behind it. Any failure then drops the message.
- When a newer session replaces this one, the held message and everything still
  queued behind it are dropped unapplied. Nothing from the old session lands
  after the new session's reports, except a message already being applied when
  the newer session registers: at most one per superseded session (#4015).
  That message arrived before the newer session registered, so it is stamped
  earlier than that session's reports and its teardown's `unknown` (Section
  4.4). It overwrites neither, and that `unknown` marks it too if it lands
  first (issue #4118).
- When the heartbeats lapse or the transport drops, the held message and the
  queue behind it are lost.

If the database answered its liveness probe both just before a retry and just
after the retry failed as if the database were down, the error is the message's
own, and the message is dropped. A retry that ran out the connect or statement
bound is the exception, and the message stays held (issue #4042): a database
stalled on its disk answers the probe, which only reads, while its writes time
out. So is a retry that waited out `database.pool_timeout_seconds` for a
connection (issue #4051): other work holds the pool, since no message takes more
than one connection at a time. A failure of any other kind drops the message
too. When more than five drops follow one another, the API ends the session. A
held message's failures do not count toward them; a drop after the Worker closed
the stream does.

Log lines and metrics wait in the same queue, except while a message is held
(issue #4028). As the hold starts, the API drops the ones already queued, which
a busy log stream may have queued while the message's first attempt was still
failing. It drops the ones it reads during the hold as well, rather than
queueing them. As the hold ends, one WARNING gives how many of each it dropped,
if it dropped any. So a busy log stream cannot keep the queue full during a
hold. Only a line or sample the API had read but could not yet queue when the
hold started is still queued.
Dropping moves nothing, so the lines and samples relayed keep their order
against status frames, which the Web UI relies on: a status frame that puts a
server at rest clears its metrics. At most 1024 messages wait. Once that many
do, the API stops reading the stream, heartbeats included, until one leaves the
queue. During a hold only reports and command results can fill it, and none
leaves until the hold ends.
The bound counts messages, not bytes (issue #3363). A message can be as large
as the limit in Section 3.1, so 1024 of the largest command results, such as
`ReadFile` contents, hold about 4 GiB for one session. An honest Worker sends a
result that large only in answer to a command the API sent, so only a Worker
that holds the credential and floods the stream while the API's handling of
its messages is stalled can come near it. The API's queue of commands to each
Worker and the Worker's queue of commands for each server have no bound of
either kind; each holds only what the API itself sent.

The delivery guarantee: a report is applied at least once across transient
database errors within a session; a report held when the session ends is lost;
the Worker's sends are not acknowledged. The live frame an applied message
announces (Section 6) is published at least once too (issue #4062). An attempt
whose commit lands but whose answer is lost with the connection fails as an
outage. Its retry then finds the write already made: the row at the reported
state, or, for a late final-snapshot result (Section 5.1), already released, or
holding the refusal it records (Section 5; issue #4104). It still publishes the
frame the attempt would have, and logs the release. That includes the
final-snapshot failure (Section 5.1): a `running` report's frame carries it
cleared, and a release is followed by the failure the server holds, or its
absence (issue #4314). An
attempt can also fail as an outage after it has committed and published: a
`StatusChange` for a server with a Bedrock port then syncs the server's Bedrock
tunnel ([`BEDROCK_TUNNEL.md`](BEDROCK_TUNNEL.md) Section 3), and that sync
starts with a database read. Its retry finds the row at the reported state too,
and publishes the frame again. So a held retry can publish a frame twice, and
one that repeats the row's state publishes a frame a first attempt would not.

### 4.3 Heartbeat and liveness

The Worker emits `Event{Heartbeat}` every `heartbeat_interval` (returned in
`RegisterAck`). The API marks the Worker disconnected when heartbeats lapse past
its liveness window, `control.heartbeat_timeout_seconds` (CONFIGURATION.md
Section 5.1), which is set comfortably above the interval (FR-WRK-2).

**Enforcement.** Two complementary mechanisms detect a dead peer:

1. **Server-side gRPC keepalive.** The server sends HTTP/2 PINGs at
   `heartbeat_timeout` intervals; if the peer does not ACK within 20 s the
   transport closes, ending the `Session` and triggering the session teardown
   (`mark_disconnected` + `mark_worker_servers_unknown`).
2. **Per-session heartbeat watchdog.** A coroutine polls the registry's derived
   liveness every `heartbeat_interval` (timeout / 3). When `Worker.status`
   returns `OFFLINE` (heartbeats lapsed past the timeout), the watchdog returns,
   ending the `Session` generator's `asyncio.wait` and triggering the same
   teardown. The watchdog checks `is_current_session` before acting, so a stale
   watchdog on a session that a newer one has replaced exits without clobbering
   the reconnected worker.

A heartbeat counts only on the Worker's current session. A replaced session
still reads its stream until its watchdog's next poll, and the registry ignores
a heartbeat it reads then. So the heartbeat cannot bring back a Worker whose
newer session has ended, or move the instant it first read disconnected
(Section 4.4, issue #3983).

### 4.4 Disconnect and reconnect

A stream ends on a clean close, a transport error, or a missed-heartbeat
timeout. On disconnect the API marks the Worker's servers `unknown` and keeps
their assignment (FR-WRK-4). A crashed server keeps `crashed` and its stored
crash instead, since the Worker has already forgotten that instance (issue
#3885); under a stopped intent its `observed_at` moves to the disconnect, so
its release waits a full grace from it. An API start is the same case for every
Worker: none has registered with the new process when the reconciler's first
tick runs. So the reconciler releases a stopped-intent server whose Worker is not
connected only once a full grace has passed since the latest of the server's own
stamps, the start of this process's control-plane listener (issue #3916), and
the instant the Worker first read disconnected (issue #3963): the stream's end,
or the heartbeat lapse the registry reports before the teardown runs. The
server's stamps lag that instant until the teardown's write lands, and keep the
old one if the write fails, until the reconciler makes that write itself, stamped
with the session's end (Teardown, below).
A Worker that re-registers within the grace, after a
drop, a graceful restart or a crash, still gets the final snapshot or the stop,
and so does one that drops before the reconciler's release has taken the final
snapshot or sent the owed stop: the release is abandoned and waits that grace
from the drop. A stop's own final snapshot, from an operator or the reconciler,
is held the same way when it fails on a session end (issue #3981). So is a stop
whose final snapshot the Worker refused `BUSY` or `UNAVAILABLE` (Section 5):
once its Worker drops, it waits the same full grace from the drop, a Worker back
within it gets the snapshot retried, and past it the server is released without
the snapshot (issue #3697). A stop's final snapshot that a reconnect retires
while the Worker is back is held too, but there is no drop to wait from and
the Worker sends nothing more of it, so the reconciler retries once
`reconciler.refused_stop_grace_seconds` has passed (CONFIGURATION.md Section
5.6, issue #4007). The reconnect's registration marked the server `unknown`
first (Section 4.1), unless it reads `crashed`, so the retry sends the stop
again and takes the snapshot on the Worker's `SERVER_NOT_FOUND` answer; a
`crashed` server gets the snapshot again. The reconciler does not restart a
`desired=running` server until the Worker reconnects. If it does not come back, an
operator stop and then a start moves each server to another eligible Worker
after a hydrate from authoritative storage, a server pinned to the lost Worker
once a platform admin changes its pin (CONFIGURATION.md Section 5.6; an
automatic recovery is the open issue #3809). The Worker is responsible for
reconnecting:
it opens a fresh `Session` and re-`Register`s from scratch, re-advertising its
capabilities. The control plane keeps **no** cross-stream session state —
each connect is a clean registration, matching the stateless, replaceable nature
of Workers (REQUIREMENTS.md Section 5.1, FR-WRK-4). The API's record of desired
state is authoritative and drives any catch-up commands after a reconnect.
For the same reason, when a stream ends the Worker discards every command of
that session still waiting in a server's order, of every kind, including
`ServerCommand` and the tunnel commands that skip the cap. A command already
executing is not interrupted by the lane, but its handler sees the session's
context cancelled. A `RestartServer` whose stop has begun is the exception: its
stop already runs detached, and its relaunch runs to its end on the Worker's
lifetime, so only a Worker shutdown cancels it (issue #3304). Its
`CommandResult` is lost with the session, and the API learns the outcome from
the re-report in Section 4.1 and the reports that follow it. An
`OpenBedrockTunnel` or `CloseBedrockTunnel` that has not
yet reached the tunneler then does nothing, and a step bound to that context,
such as a `TunnelDial`'s dial, is cut short. A discarded command never runs after the
reconnect, so a stale `OpenBedrockTunnel` or `CloseBedrockTunnel` cannot undo
one the new session sent (issue #3658).
A Worker shutdown ends the session the same way, with one difference: the
Worker does not exit before a stop already executing, a `StopServer` or a
`RestartServer`'s stop leg, has ended (issue #3168). A stop still waiting in a
server's order is discarded like any other command.

The Worker cancels the old session's context before it dials the new one, but
it does not wait for that session's executing commands. The Bedrock tunnel
commands stay ordered across the reconnect all the same (issue #3729). An
`OpenBedrockTunnel` or `CloseBedrockTunnel` checks its context and calls the
tunneler in one section under the instance manager's lock, and the re-report
after the new registration (Section 4.1) takes that lock before the Worker
reads the new session's first command. So an old session's Open or Close that
passed its context check reaches the tunneler before any command of the new
session runs, and one that takes the lock after the re-report finds its
context cancelled and does nothing.

**Teardown.** When a `Session` ends, the API fails the Worker's in-flight
commands, marks the Worker offline, and marks its servers' observed state
`unknown`. A command failed this way may have reached the Worker and run, so
its caller can tell it from one dispatched to a Worker with no session, which
was never queued (issue #3781). Each step is guarded by the ending Session's
token: a stale teardown, for a Worker that has already re-registered on a newer
Session, leaves that Worker online and its servers' states untouched. The
registration that superseded the ending Session made the write instead, stamped
with its own instant (Section 4.1, issue #4463). The
Worker can also re-register after that check, while the `unknown` write waits
on a slow database, however the Session ended, a refused registration
included, and the new Session's reports can then commit first. So the write
is stamped as the check passes and leaves every server observed later than
that stamp. A report is stamped as it arrives (Section 4.2), so the ending
Session's own reports were all stamped earlier, and so was a report of an
older Session still being written, and the convergence of an answer either sent
(issue #4117). A newer Session's are stamped later, so the outcome no longer
depends on which write commits first (issues #4092, #4118). That order rests on
the wall clock: one that steps back between the ending Session's last report and
the teardown stamps the write earlier than that report, and the write then
leaves that server as the report left it. After a refused registration
(Section 4.1), whose Worker is alive and retries, the write is held to the
registration's 10 s deadline and abandoned past it with a warning, so a stalled
database does not hold a connection for each retry (issue #4091). If the write
fails or is abandoned, the Worker's next registration repeats it before its ack
(Section 4.1, issue #3745). If the Worker does not come back, the reconciler's
tick makes the same write once the session has been over for
`control.heartbeat_timeout_seconds` with no newer one (issue #4130). Both read
the session's end from this process's registry, so they assume a single API
process, as the teardown does, and stamp the write with that instant: the
servers end as the teardown's write would have
left them, a newer session's reports survive it, and each server it changes is
published as a status frame. A server whose stamp a step back of the clock left
later than the session's end is left by this write too, and each tick then
repeats the write, which changes nothing and writes no row (issue #4144). A
heartbeat lapse alone does not count as the end; the session lasts until the
watchdog ends it. The
teardown runs in a task the API owns, not in the RPC task. When a Worker's
transport dies, gRPC reports the end of the inbound stream and cancels the RPC
separately, and the cancel can arrive while the teardown is already writing. The
teardown finishes regardless. API shutdown waits, after the gRPC server stops,
for every `Session` to reach its teardown and for each teardown to finish,
within one 1-second budget. A teardown still running past the budget is logged
with its Worker id and cancelled. So is any teardown a `Session` hands off after
the budget. Shutdown waits up to 2 more seconds for them to settle before it
closes the database connections, and logs any Worker whose teardown is still
pending. The budget is this short so that the API's shutdown fits Docker's 10 s
stop default (issue #4185, [`CONFIGURATION.md`](CONFIGURATION.md) Section 5.14,
"The shutdown budget"); the write normally takes milliseconds.

---

## 5. Commands (API to Worker)

All commands are `ApiCommand` payloads with a `command_id` and `server_id`. Each
maps to a lifecycle operation, RCON forwarding, a data-plane trigger, or a
running-server file access.

The `server_id` is the canonical text form of the server's UUID (`str(uuid)`).
It is the only form the Worker accepts: it refuses a command naming any other id
with `FILE_ACCESS_DENIED` before any handler runs. The Worker names each server's
scratch directory after this id, and `held_servers` (Section 4.1) reports only
directories named this way.

| Command | Meaning | Result payload | Req. ref |
|---|---|---|---|
| `StartServer` | Launch the server (after a preceding hydrate). Carries the driver, JAR relpath, MC version (Worker picks the Java runtime), launch mode (`jar` is the default JAR launch; `forge-argsfile` launches Forge via its generated args file, running a supervised installer first when the working set holds no completed install of the installer at the JAR relpath, [`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 6; `neoforge-argsfile` does the same for NeoForge, through the args file under `libraries/net/neoforged/neoforge/`, and has no legacy-jar launch), optional `memory_limit_bytes` (per-server memory ceiling; 0/unset = driver default), and optional `cpu_millis` (soft CPU allocation in millicores; 0/unset = driver default). The "after a preceding hydrate" is enforced, not assumed: a launch whose working set is not held at the scratch root is refused `SERVER_NOT_FOUND` rather than launched into an empty directory (Section 7). The check is the presence of the generation marker `.mcsd_generation`, so a scratch emptied in place is refused as well as an absent one, and it guards `RestartServer`'s relaunch too — both launches go through the same code path. Past that guard the launch refuses a **torn** working set `WORKING_SET_TORN` (issue #3204), before it writes anything into the set or starts the process: at once when the set carries the verdict file `.mcsd_generation.torn` (Section 4.1); otherwise it first ends the containers the Worker's failed starts left running for the server, as a hydrate does, so that the set is at rest (one it cannot end refuses the launch `UNAVAILABLE`, and nothing is checked), then checks the set's region files, and a corrupt one writes the verdict and refuses. A check that fails to read the set lets the launch go on. The check reads each region file's location table and each present chunk's 5-byte prefix, so it costs every launch one read of those headers: on a worst-case world of 300 region files with all 1,024 chunks present, about 0.14 s with the files cached and 0.41 s with their pages evicted (`posix_fadvise` `DONTNEED`; inodes and directory entries stayed cached, so a read after a reboot costs more). Optional `edits_before_launch` are files the Worker writes into the working set past that guard and before the process starts, each as an `EditFile` is written: the player-group files a launch owes, over the working set it holds or the one a hydrate just gave it ([`DATABASE.md`](DATABASE.md), `server_group_sync_pending` and `server_group_sync_unpublished`). A write that fails fails the start with the `EditFile` refusal (`FILE_ACCESS_DENIED` with its file-access reason, or `INTERNAL`), and nothing is launched; a path outside the working set or content over the file cap is refused before anything is reserved. Optional `server_properties_seed` is the `server.properties` seed the API renders for each start: the server's assigned game port and the RCON settings, with a fresh RCON password (issue #4769), and for a server with a resource pack, first, the pack's lines as its assignment sets them: `resource-pack`, with the pack's URL built on the current `server.public_base_url` (issue #6177), `resource-pack-sha1`, `require-resource-pack`, and `resource-pack-prompt` when the assignment has a prompt (issue #6314). The Worker applies it before the launch, past the same guard and after the leftover containers are ended, so no process of the server is running, and writes it as an `EditFile` is written. With nothing at `server.properties` it writes the seed whole. Over a regular file it drops the file's `server-port`, `enable-rcon`, `rcon.port` and `rcon.password` lines and its lines of the four resource-pack keys ([`proto/contract/resource_pack_keys.json`](../../proto/contract/resource_pack_keys.json)), in whatever spelling the file used, keeps every other line, `sync-chunk-writes` included, and writes the seed's lines both before and after them, because the Java versions a server may run on do not all read a file's lines alike (issue #5050). So a server launches with the resource-pack keys its assignment says, and one with no pack with none, whatever the file held: a pack change whose write to the file failed or was cut off does not reach the launch (issues #6314, #6349). Where the file loads, every Java keeps a key's last occurrence, which is the seed's. Where a kept line makes `Properties.load` throw, a server from Minecraft 1.14 refuses to start, and one up to 1.13.2 starts with what it read before the throw, which holds the seed's first copy. On such a server, a kept line that Java 7, 8 or 11 reads as one of the seed's keys before the throw still overrides that copy. This case is an accepted residual (issue #5050). The API's files guard also reads a written file as a start leaves it, so a files-API write that would bring a file into that case is refused ([`../ui/WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md), `platform_managed_key`). So are a settings edit and a resource-pack change: each reads the file it would leave the same way, and is refused where Java 7, 8 or 11 would read a key it writes or clears otherwise than written, or another of these keys otherwise than before (issues #5120, #5128). A resource-pack change must also leave a file in which they read the pack keys as written. Those Javas complete an escape cut off at the end of a line from what their line buffer holds past it, which can be the seed's password line, so the password has no hexadecimal digit and no `u` or `U`: such an escape then always throws where it reaches the password, and what they read of the platform's keys is the same at every start. The seed's resource-pack lines come before its password line, so the password still fills the first bytes of the buffer. Past the password line's length the buffer can hold the pack's lines, whose hexadecimal digits, the SHA-1's among them, can complete such an escape. So the guards read the file as a start with the server's assigned pack leaves it, with the pack's lines rendered by the function that renders the seed's, on the current `server.public_base_url` (issue #6314). A resource-pack change reads the file before it with the pack assigned before it, or none, and the file it leaves with the pack it leaves assigned, or none. A file admitted before that setting changed was read with the old address. A file that comes in through an import, a creation from a modpack or a restore, and what the server's own code writes are not compared, so on Java 7, 8 or 11 such a file can still hold a line read as one of these keys or a resource-pack key until it is fixed in the Files tab. Anything else at the name, a link or special file included, refuses the start `SERVER_PROPERTIES_UNREADABLE` (Section 7) and is left as it is. The launch container is created with the seed's `server-port` and `rcon.port`, whatever the file names by then, a Forge installer's rewrite included. A seed write that fails fails the start as an edit's does. The file written is the file's other lines, the seed's four lines twice (109 bytes each time with a five-digit port), its resource-pack lines twice when it has them, and up to 3 bytes that end a last line without a newline or close one ending in a backslash. So with a five-digit port and no pack, a file whose other lines come within 218 bytes of the 4 MiB file cap fails the start, as an edit over the cap does, and one within 221 bytes may. The API's measure of a file against that cap takes the file's own last value of each resource-pack key for the seed's line of it: for a server with a pack whose file holds what its assignment says, the two differ only once `server.public_base_url` has changed since the file was written, and for a server with no pack whose file holds the empty resource-pack lines the server writes at its first start, the measure counts those lines twice where the start drops them. It is empty, and nothing is written, only for a server with no assigned port; the driver then reads both ports from the file, or takes Minecraft's defaults, 25565 and 25575, when there is none. The seed holds the RCON password and neither side logs it. A server is covered only once its Worker runs this version: an older Worker writes the seed only when nothing is at the name, and publishes the ports the file names. | none | FR-SRV-2, FR-EXE-5, ARCHITECTURE.md Section 7.3 |
| `StopServer` | Stop the server; graceful stop triggers an event-driven snapshot. `force` skips graceful. The API also re-sends it, unchanged, to converge a server whose stop intent already stands but which is still assigned to this Worker: the reconciler does so once its grace window lapses, and an operator stop of such a server does so at once, through the same per-server action (CONFIGURATION.md Section 5.6). It is not sent for a server no Worker holds yet (Notes below). | none | FR-SRV-2, FR-DATA-7 |
| `RestartServer` | Stop then start in place. The relaunch takes the same working-set guard as `StartServer`, so a restart over a scratch destroyed or emptied out of band is refused `SERVER_NOT_FOUND` once the stop has confirmed; the server is left down and the reconciler re-launches it with a hydrate (Section 7). It takes the same torn-set check too: a relaunch over a set the check finds torn is refused `WORKING_SET_TORN`, and the server is left down. Optional `edits_before_launch` are written as `StartServer`'s are, after the stop has confirmed and before the relaunch; one that fails leaves the server down in the same way, and one that could never be written is refused before the server is stopped. Optional `server_properties_seed` is the seed the API renders for each restart as for a start, with a fresh RCON password (issue #4769). The relaunch applies it on `StartServer`'s terms instead of the seed its start carried, and the Worker records it in that seed's place, so a later restart that carries none applies it. A restart without one relaunches on the recorded seed: the API sends none for a server with no assigned port, whose recorded seed is empty too, and an API older than this version sends none at all. A restart rotates the password only once both the API and its Worker run this version; an older Worker ignores the field. A session that ends once the stop has begun does not cut the restart short: the relaunch still runs (Section 4.4). | none | FR-SRV-2 |
| `ServerCommand` | Forward an RCON/console line. | `command_output` | FR-SRV-5 |
| `HydrateTrigger` | Pull the working set from the data plane before launch; carries the transfer URL + one-time token. The Worker names itself in the GET (`X-Worker-Id`), and the data plane serves the working set only to the Worker the server is assigned to (`409 worker_not_assigned` otherwise, issue #4005; [`STORAGE.md`](STORAGE.md) Section 8). A hydrate over a **torn** working set is refused `WORKING_SET_TORN` before any transfer (issue #3204), so the set is neither replaced nor parked aside: at once when it carries the verdict file (Section 4.1); otherwise, once the leftover containers are ended as for a hydrate's `UNAVAILABLE` refusal, the Worker checks a set it holds and refuses one it finds torn, writing the verdict. | none | FR-DATA-4 |
| `SnapshotTrigger` | Push the working set back to the data plane (a running server's copy is bracketed save-off → async save-all → settle-wait → copy → save-on so the world is fully on disk and a region file is not captured torn; after the upload the spool is removed and the tree synced before the generation marker is stamped, so the marker never names a tree a power loss could roll back (STORAGE.md Section 8) — NOT `save-all flush`, whose synchronous main-thread flush can trip the server watchdog and crash a live server; a running snapshot that cannot quiesce — RCON down, save-off/save-all failing, a settle scan that fails, which ends the wait at once rather than polling out the 180 s (other than one that met an entry changed under it, which is retried), or the save not settling within 180 s — is refused `quiesce_unavailable` rather than packing a live world, and the refusal's message names the cause, such as a working set nested deeper than 128 directories (#3977), which also carries `MEMBER_NAME_REFUSED` (Section 7, #3342); a stopped-id snapshot whose scratch holds no working set — already GC'd after a published final snapshot, emptied out of band, never hydrated, or holding only the generation marker — is refused `SERVER_NOT_FOUND` rather than packing an empty tar with the base-generation guard disabled). `final` is set only on a stop's final snapshot: a stopped-id snapshot that carries it first ends the containers the Worker's failed starts left running for the server, as a hydrate does, before the working-set check, the fsck and the pack, so what it packs includes their shutdown save; one without it, periodic or on-demand, ends nothing and is refused `UNAVAILABLE` while such a container may run (Section 7). A running-id snapshot ignores it (issue #4053). A stopped-id snapshot whose pre-pack check finds a torn region file also writes the verdict file (Section 4.1), so the server's next launch and hydrate on this Worker are refused; a running one writes none (issue #3204). | none | FR-DATA-4, FR-DATA-7, REQUIREMENTS.md Section 6.9 |
| `ReadFile` | Read a path from a running server's live working set. | `file_content` | REQUIREMENTS.md Section 6.9, ARCHITECTURE.md Section 7.2 |
| `EditFile` | Write a path in a running server's live working set. | none | REQUIREMENTS.md Section 6.9, ARCHITECTURE.md Section 7.2 |
| `ListFiles` | List a directory in a running server's live working set (read-only). | `file_listing` | REQUIREMENTS.md Section 6.9, ARCHITECTURE.md Section 7.2 |
| `TunnelDial` | Dial back the relay's tunnel listener for one player session and splice it to the running server's game port: by container name over `driver.container.network`, else on loopback (RELAY.md Section 4, step 5). Carries `endpoint`, single-use `token`, and optional `tls_ca_pem` (everything in-band — no Worker-side config). | none | RELAY.md Section 5 |
| `OpenBedrockTunnel` | Open a Bedrock relay tunnel for a Bedrock-joinable server ([`CONFIGURATION.md`](CONFIGURATION.md) Section 5.13) that reached running state. Carries `relay_endpoint`, `bedrock_port`, a `token` valid for the tunnel's whole lifetime or until the API process exits (relay-validated against the API at the dial's handshake, not matched locally), and optional `tls_ca_pem`. Dispatched once per running transition, not per player, and again for every running server when the relay's `Register` changes the stored registration (RELAY.md Section 6). The Worker dials the relay's Bedrock QUIC tunnel listener, handshakes, and forwards RakNet datagrams to the container's Geyser port, reconnecting with backoff while the tunnel drops. A repeated Open with the same spec is idempotent. One that changes only the token keeps a connected tunnel, whose next redial presents the new token, and dials at once for a tunnel that is not connected; any other change replaces the tunnel (BEDROCK_TUNNEL.md Section 3). | none | BEDROCK_TUNNEL.md |
| `CloseBedrockTunnel` | Close a server's Bedrock relay tunnel; dispatched when its observed state leaves running, whenever the server is released from its Worker (by a stop, a late final-snapshot result or the release without the snapshot), and, with the Bedrock gate off, in place of an open for a running server that still has a port. Each close first revokes the tunnel's token; when the server's Worker is not connected the command is not sent, and that revocation is all the close does. The Worker also closes the tunnel locally, without waiting for this command, when a stop (a StopServer, a restart's stop leg, or the failed-stop orphan converger's retry stop) confirms termination or fails, and when the instance crashes. | none | BEDROCK_TUNNEL.md |
| `ReclaimDeletedServer` | Report that the server has been deleted. Sent once the delete has committed, to every connected Worker, fire-and-forget: the server is unassigned by then, and any Worker may still hold its scratch. A Worker that has no scratch dir for the id, and whose driver records no container a failed start of it left behind, does nothing for it. Otherwise it runs the reclaim it runs for an id in `unknown_held_server_ids` (Section 4.1): it ends a container a failed start left behind, then removes the `.hydrate-<id>-*` leftovers and the scratch dir. The reclaim runs in the background, one at a time per Worker: a report that arrives while it runs is taken by its next pass. It is best-effort, so the result says only that the id was queued for it, and a Worker that is shutting down answers `INTERNAL` instead. An id the reclaim skips (running, reserved, a failed-stop orphan, a leftover it cannot end) keeps its scratch dir, so the next registration lists it again; a recorded container with no dir is left to the Worker's next boot sweep. Server ids are never reused, so the report cannot reach a later server. | none | Section 4.1 |

Notes:

- **Hydrate / snapshot are triggers only.** The command carries a transfer URL
  and a short-lived token addressing the API's HTTP data plane; the Worker moves
  the bytes there, off this stream (REQUIREMENTS.md Section 5.2). The data-plane
  endpoint spec is STORAGE.md Section 8; Section 5.1 cross-references it.
- **File access rides the control plane** for *running* servers only; a stopped
  server's files are served from authoritative Storage by the API directly
  (REQUIREMENTS.md Section 6.9). This covers `ReadFile`, `EditFile`, and `ListFiles` — a running
  server's browse view lists the live working set rather than the snapshot-stale
  authoritative copy. Path-traversal protection is enforced Worker-side
  (FR-FILE-4), realized by the Worker's `WorkingDir` Port (ARCHITECTURE.md
  Section 5.2). The control plane is for small interactive edits; bulk movement
  stays on the data plane (ARCHITECTURE.md Section 7.2).
- **`ListFiles` queues in its server's lane**, as every command that carries a
  server id does, `ReadFile` and `EditFile` included (Section 4.2). These three
  wait for every earlier command of that server, a snapshot included, and then
  for a slot of the Worker-wide concurrency cap. So a file listed or read
  during a backup queues behind the backup's snapshot. `ListFiles` has no
  5.1 trigger completion to await: it touches no data plane. The listing is
  non-recursive (immediate children) and read-only, sorted by name as the at-rest
  listing is, and bounded to a per-listing cap (the Worker clips a pathological
  directory to its first entries by name and sets `file_listing.truncated`). Each `FileEntry` carries `name` / `kind` / `size`,
  and the API answers the at-rest listing in the same shape, so the running and
  at-rest sources unify into one response. The Worker lists every entry; the API
  leaves out the platform's own marker files (issue #5253): a root entry whose
  name starts with `.mcsd_generation`, the Worker's markers, which a snapshot
  leaves out, and a `.dir` file at any level, the object store's folder marker,
  which a hydrate carries to the Worker and the store's listing hides
  (STORAGE.md Section 3.4). `kind` (`FileEntryKind`) is what the directory
  entry itself is, judged without following a link: `FILE`,
  `DIRECTORY`, `SYMLINK`, or `OTHER` (a FIFO, socket or device). Only a `FILE`
  can be read or edited and only a `DIRECTORY` listed; the Worker refuses a
  symlink at any path component and a non-regular file, so the browse view
  shows the other two kinds without offering to open them (issue #3359). The
  API reads an `UNSPECIFIED` or unknown value as `OTHER`. A symlink's `size` is
  its own (the length of its target string). The at-rest listing reports only
  `FILE` and `DIRECTORY`. A `name` is bytes, and a proto string must be UTF-8,
  so the Worker escapes it in the notation of an object key (STORAGE.md
  Section 7.3): each byte outside a valid UTF-8 sequence is DEL and its two hex
  digits, and a DEL is DEL `7f`. The API turns it back into the name, and its
  listing shows every name, at rest or running, in that notation (issue
  #4586). History and rollback stay
  authoritative-only (versions exist only on the authoritative copy), so there is
  no live-version control-plane command.
- **Error messages, console output and log lines are escaped the same way.** A
  `CommandError.message` can quote a file name or a daemon's text, and a
  `command_output` and a `LogLine.line` are the game server's text, so any of
  them can hold bytes that are not UTF-8. The Worker escapes each in the
  notation above, so that such a message never ends the stream (issue #4604).
  The API only shows and logs these texts, so it does not turn them back. A
  `StatusChange.detail` has each run of invalid bytes replaced with U+FFFD
  instead.
- **Delete and config edit are not control-plane commands.** Server delete and
  config editing (FR-SRV-2) are API/Storage-side operations: deleting a running
  server is stop-then-delete, and config edits on a running server go through the
  `ReadFile` / `EditFile` file-access commands above (ARCHITECTURE.md
  Section 7.2). A delete only *reports* itself on the stream once it has
  committed: `ReclaimDeletedServer` lets each connected Worker reclaim what it
  still holds for the server, and changes nothing API-side.
- **A stop intent committed during a start wins.** A stop takes no lock
  against a start, so one can commit while the start's `HydrateTrigger` runs.
  The Worker answers that stop `SERVER_NOT_FOUND`, because nothing runs yet,
  and the stop releases the server. So the API re-reads the server just before
  it sends `StartServer`. If the server is now `desired=stopped`, or assigned
  to another Worker, the API does not send the start and answers it
  `409 transition_conflict`. The start compensates nothing, because the stop
  owns the release. The reconciler skips such a start without counting it
  toward its backoff (CONFIGURATION.md Section 5.6).
  The re-read misses two cases: a stop that commits after it, and a stop
  followed by a new start that puts the server back on the same Worker. A
  per-server count catches both (issue #3739). A stop or a drain adds one to
  the server's count when its `desired=stopped` commit returns, and also when
  the commit raises, because it may have landed anyway. The start reads the
  count before its intent exists: before its own commit, or, for a re-sent
  start, before the read that finds the intent. It compares the count again
  just before it queues `StartServer`, with nothing in between that waits. If
  the count moved, the start is not sent. Otherwise any later stop is queued
  behind the start, and the Worker's per-server lane runs it as a real stop.
  A commit that truly failed still adds one, so an in-flight start of the
  still-running intent is refused and waits for the reconciler's re-send.
  Not held back: a stop intent that sends no stop and lands after the start
  compares, such as a stop commit that lands but raises, or any drain, and a
  re-sent start that read the count after a stop intent's commit raised but
  read the server before that commit was readable. Nothing then stops the
  start until the reconciler acts on the Worker's report. Until that report the
  server still shows its last at-rest `observed`, so the convergence a stop of
  it owes (the `StopServer` row above) does not trust that value (issue #3766).
  The API notes each start as it queues it, and each stop the Worker ran (OK or
  `SERVER_NOT_FOUND`), which stopped every start queued ahead of it. While a
  start has no such stop behind it, the convergence sends a stop rather than
  taking the final snapshot and releasing the server; a stop the Worker refused
  does not count. Otherwise it releases only while the server's `observed_at`
  is still the one it read, so a report that lands meanwhile keeps the server
  assigned for the reconciler. Either way it first adds one to the count, so a
  start that compares after it is not sent, and a start of a newer intent never
  reads the count a failed start of the old one read. The record of starts
  lives in the API process, so it is empty after an API restart: a start the
  previous process queued is not in it, and the convergence releases the
  server, with only the `observed_at` check to cover that start, and only if
  that start's first report lands before the release. A restart's relaunch is
  not noted either: in one process, the entry the server's own start left
  still covers it, but after an API restart the record does not, while the
  Worker reports `stopped` between a restart's two legs. Both are accepted
  residuals (issue #3854). The count also tells a
  failed start's revert whether the intent is still its own (issue #3741).
  The revert undoes the intent only if the count is still the one the start
  read and the server is still `desired=running` on the start's Worker.
  Otherwise a newer stop or start owns the server, and the revert leaves it,
  and its placement count, alone. The revert makes that check and its write
  under a per-server lock in the API process, which every start also holds
  from reading the count to
  committing its intent. It is not the lifecycle lock: backup uploads and
  deletes, prunes and the integrity sweep hold that lock across Storage I/O,
  and a revert waiting behind them would give up. A revert adds to the count,
  also when its commit raises, so a re-sent start of the same intent that is
  not yet queued is not sent. It sends no stop, so a re-sent start already
  queued when the revert lands still runs, under the server the revert left
  `desired=stopped` with no Worker. This too is an accepted residual (issue
  #3854): the record of starts cannot tell that re-send from the failed
  start's own send, and keeping the Worker assigned after every failed start
  instead would answer the user's next start `409`.
  Every write of the intent (a start, a stop, a drain, a restart, a revert)
  checks, as it writes, that the server's `desired_state` and assigned Worker
  are still the ones it read (issue #3792). If either moved, it changes
  nothing: a start answers `409 transition_conflict` and releases its
  placement reservation, a stop or a restart answers `409 transition_conflict`
  and sends nothing, a drain leaves the server out, and a revert leaves the
  server alone. None of them then adds to the count or changes a Worker's
  placement count; the write that moved the server owns both. So a stop or a
  drain that read the server before a failed placement released its Worker
  neither puts that Worker back nor drops its placement count a second time,
  and a restart does not put it back either. Only a start writes the
  server's config, to record the JAR it resolved; the other writes leave it,
  so a config edit made while the server runs is kept.
  The count lives in the API process. This holds because the API runs as a
  single instance (REQUIREMENTS.md NFR-SCALE-1).
- **A stop withdraws a start intent no Worker holds yet.** A server that is
  `desired=running` with no Worker assigned is rare. No current path creates
  one: a start writes its intent and its Worker together, and a failed start
  reverts both. Such a server comes from an earlier release, or would come
  from the automatic re-placement that issue #3809 weighs. While it lasts, the
  reconciler keeps retrying its placement: no Worker can take it, or a
  placement fails before it sends `StartServer` and gives its Worker back (a
  hydrate refusal that does not rule out an instance keeps it, below). A
  stop of such a server sends no command, because there is no Worker to tell
  (issue #3815). It commits `desired=stopped`, checking as it writes that the
  server is still unassigned, adds one to the count as any stop does, and
  answers as any stop does. It leaves `observed` as it was: no Worker owns the
  server, so none has reported on it since it lost its Worker. A placement
  races the stop on the same row. If the placement's write lands between the
  stop's read and its write, the stop answers `409 transition_conflict`; a
  stop that reads the server after that write finds it assigned and stops it
  as usual. If the stop lands first, the placement's write finds the server no
  longer `desired=running` and unassigned: it releases its placement
  reservation and sends nothing. A placement that reads the server only after
  the stop finds no intent to place. The reconciler counts neither toward its
  backoff (CONFIGURATION.md Section 5.6). A user start needs the server
  `desired=stopped`, so it can place the server only once the stop has landed.
- **A final snapshot refused `BUSY` or `UNAVAILABLE` keeps the server on that
  Worker.** The Worker gives both answers before it packs anything, and neither
  says the working set is gone (Section 7): `BUSY` says another command or a
  failed-stop orphan holds the id, and `UNAVAILABLE` that a container of the
  server it does not track may be writing the working set. A release would let
  a start place the server on another Worker, or an at-rest write advance the
  store, and lose what the snapshot still owes (issue #3697, the owner decision
  on #3701). So the stop keeps the assignment, records the refusal on the
  server (`final_snapshot_refusal`, DATABASE.md Section 7) and logs a warning,
  not an error. The stop that set the intent still answers, with the server
  stopped and assigned, and with the refusal set unless its write fails
  (below). A late result of an abandoned final snapshot that is such a refusal
  holds the server the same way.
  The reconciler retries the snapshot once `refused_stop_grace_seconds` has
  passed since the server's last report or intent commit (the refusal only
  selects that shorter grace), then retries a `BUSY` one every tick and backs an
  `UNAVAILABLE` one off (CONFIGURATION.md Section 5.6). Nothing bounds the
  retries. A stop of the held server retries at once and answers
  `409 final_snapshot_refused` when the Worker refuses again. A server held
  because the Worker refused the stop itself `UNAVAILABLE` (Section 7, issue
  #4596) that reads neither `stopped` nor `crashed` is sent the stop again
  instead, not the snapshot, by the reconciler and by a stop alike, and a stop
  the Worker refuses again answers `503 worker_unavailable`. A write of the
  refusal that fails changes none of these answers: it is logged, the server
  stays assigned and so held, and the next refused retry records the refusal
  (issue #4103), or, for a server awaiting its hydrate, the next stop sent to
  it (the `awaiting_hydrate` note below, issue #4643). Until then the server
  keeps the refusal it held before, unless the write landed. If the failed
  write was the server's first refusal, it held none, so the release without
  the snapshot refuses it unless the server records `session_ended` (issue
  #4007) or awaits its hydrate and the API still
  remembers the failed write (the `awaiting_hydrate` note below, issue #4635),
  and a stop while its Worker is not connected releases it at once, once no
  upload of it from that Worker is in flight (Section 5.1). A write whose
  COMMIT lands
  with its answer lost has recorded the refusal but published no
  `{final_snapshot_refusal}` frame. So the API remembers a write whose COMMIT
  failed, and the next refused retry, answered in time or late, writes the
  refusal again and publishes its frame (issue #4152). A release forgets it,
  and so does an API restart, after which a reload shows the hold. A retry
  that publishes releases the server and clears the refusal. One that times
  out or meets a session end keeps the server and the refusal (issue #4111):
  the snapshot the server is held for is still owed, so only a release clears
  the refusal, and a later refusal rewrites it. Every other answer to a final
  snapshot releases the server as before, a failure once the data plane commits
  no upload of it (Section 5.1). While the server is held, a start is
  `409 transition_conflict`, and a delete and every at-rest write are
  `409 server_assigned` (WEBUI_SPEC.md Section 2.3), so the store generation
  does not move. The hold is the server's row, so it outlasts an API restart;
  only the short grace is lost, and the first retry after the restart waits
  the full grace. A Worker that disconnects and stays away a full grace from
  the drop loses the hold, and the server is released without the snapshot
  (Section 4.4). A stop of the held server while its Worker is not connected
  releases nothing and changes nothing: it answers `503 worker_unavailable`
  (`worker_state: "not_connected"`), with a `detail` naming what does release
  the server (issue #4111). That is the Worker's return, once the retry there
  completes the stop, the full grace above, or the release without the
  snapshot (next note). The retry takes no snapshot of a server still
  `awaiting_hydrate` (below).
- **Releasing a held server without its final snapshot sends no command but
  the tunnel close.** A
  stop holds its Worker until the final snapshot settles. When the Worker
  refuses that snapshot `BUSY` or `UNAVAILABLE`, the server records the refusal
  (`final_snapshot_refusal`, DATABASE.md Section 7) and stays held. A holder of
  `server:stop` can release it without the snapshot
  (`POST …/release-without-snapshot`, WEBUI_SPEC.md Section 2.3; issue #4055),
  and so a server whose final snapshot keeps meeting the end of its Worker's
  session (`final_snapshot_failure` set to `session_ended`, issue #4007).
  The release runs under the per-server exclusion every stop convergence holds.
  While a stop of the server, the reconciler's convergence of it, a late
  result's release, a final snapshot whose result has not arrived, or an
  upload of the server from its Worker that the data plane still receives or
  commits (Section 5.1, issue #4478) is in flight, it answers
  `409 transition_conflict` and writes nothing: an upload that may still
  publish is never released under (issue #847). It releases
  only a server still `desired=stopped`, at rest, assigned and holding a
  refusal or `session_ended`, or awaiting its hydrate with a refusal whose
  write failed that the API still remembers (the `awaiting_hydrate` note
  below, issue #4635), and answers any other `409 invalid_transition`.
  A server held for another reason, with neither recorded (a snapshot not
  answered yet, a failed one whose upload the data plane still commits, a
  session end not yet recorded, a disconnected Worker's grace), may still get
  its snapshot. A refusal held through its Worker's
  disconnect reads `unknown` and stays releasable, as does one whose retry was
  left unanswered, which keeps the refusal (issue #4111). The
  write is the stale-assignment release, guarded on the Worker and on the
  `observed_at` it read, so a report that lands meanwhile keeps the server
  held (`409 transition_conflict`). It clears the assignment, the refusal,
  `session_ended` and `awaiting_hydrate`, publishes the release frame, and
  leaves `observed` as it was. Like every release, it closes the server's
  Bedrock tunnel if it has one: its tunnel token stops validating, and the
  Worker is sent `CloseBedrockTunnel` (the table above). It closes it when its
  COMMIT raises too, since a COMMIT whose answer was lost has landed and a
  retry would find the server released. A close that cannot read whether the
  server loads a Geyser goes ahead (issue #6444). The Worker is sent
  nothing else: it keeps the scratch, and a container a failed start left
  running may run there until the Worker next starts the server, reclaims it
  or boots.
- **A hydrate refused `INVALID_STATE` keeps the server on that Worker.** A
  Worker answers a `HydrateTrigger` `INVALID_STATE` only when it already runs an
  instance of the server (Section 7). Placement cannot know that: it ranks
  Workers by load, except that a user's or a schedule's start first takes the
  Worker `final_snapshot_failure` names when a start there would skip the
  hydrate and that Worker can take the server (REQUIREMENTS.md FR-WRK-3), and
  it does not see an instance the server's record does not name. So the API
  does not give that Worker back, although it sent no `StartServer`; giving
  it back would let the next placement start the same world on a second host
  (issue #3865). The server stays `desired=running` on
  that Worker, the API records `observed=running`, and the Worker's reports
  about it are accepted again, so a stop of it stops that instance. A user start
  answers `409 invalid_transition`, as a start of a running server does: it
  launched nothing, and the instance may run an older working set than the
  store's. The reconciler's placement of a server with no Worker counts it as
  done, not as a failure. A hydrate refused `BUSY`, `UNAVAILABLE` or `EXPIRED`
  keeps the Worker too (the next note); any other refusal gives it back. If
  placement picks a Worker that does not run the server, no hydrate is refused
  and nothing reveals the instance (issue #3740).
  From then on the instance's working set is the server's: its snapshots,
  including the final one of a stop, publish it over the store. An at-rest
  file edit or a backup restore made while the instance ran under a record
  that did not name its Worker is therefore overwritten. The decision is
  tracked in issue #3889 (option A applied).
  The API records the adoption as a `server:adopt_instance` audit row, outcome
  `success`, targeting the server (issues #4004 and #4728). The write of
  `observed=running` that clears the server's `awaiting_hydrate` (the note
  after next) records it: the Worker is not known to hold the store's working
  set, and from then on the instance's snapshots publish its own. That write
  is the start's or placement's own when its hydrate is refused so. It is
  also a start the reconciler re-sends to a Worker it kept after another
  refusal (the next note), when that Worker then refuses the hydrate
  `INVALID_STATE`, and the `running` report that Worker sends. Its actor is
  the user whose start it was, and none for a scheduled start, the
  reconciler or a report. A user's start records it beside its own
  `server:start` `denied` row; when the Worker's report lands first, the
  report records it, with no actor. The row says only that the server kept an
  instance. The API does not know whether a restore or edit was made before
  it, so an operator who made one checks the server's files.
  A start's own instance records no row: the start clears the mark before it
  sends `StartServer`, so a start whose answer was lost converges without
  one. The server does not record who set the mark a write clears, though. A
  re-sent start that hydrates the Worker marks the server again (the note
  after next), and a `running` write that clears that mark records a row,
  even for an instance the server already ran. This was seen for the instance
  of a start whose answer was lost, in two ways: the re-sent start's hydrate
  got no answer, which kept the mark for the next `running` write to clear,
  or the instance's `running` report landed while that hydrate was in
  flight.
  For a stopped server, the API sends such an instance a stop when its Worker
  next reports it (Section 6), which narrows the window in which a start finds
  one.
  The player files that operator and whitelist groups manage are the
  exception: since the server does not record who set the mark (above), the
  instance may be one that no launch of the store's working set started, whose
  working set may not hold the group lists as they are now. The write of
  `observed=running` that adopts it owes every group-managed file again: the
  start's, placement's or re-sent start's in that write's transaction, and the
  report's in the transaction right after it. The next start after a stop
  regenerates them over what the instance published. When the instance is the
  server's own, marked again as above, that drops what the game changed in
  those files. A file no group manages
  is left as the instance has it. So is one whose last group was detached or
  deleted, once the mark that change left is cleared: by its own write at
  rest, by a Files write of the file, or by the launch of another instance.
- **A hydrate refusal that does not rule out an instance keeps the server on
  that Worker too.** The Worker rules out an instance of the server only once
  its reservation check (`reserve()`) and its check for a container it does not
  track have both passed (issue #3890). A `HydrateTrigger` refused before that
  leaves an instance there possible, which placement cannot see either:
  - `BUSY`: another command holds the server's reservation (a start or a stop
    may be in flight), or a failed-stop orphan may still be alive.
  - `UNAVAILABLE`: a container of the server the Worker does not track may be
    running against the working set; it could not be ended, or the daemon
    could not say.
  - `EXPIRED`: the session answered before the Worker looked at the server.
    The hydrate waited past its budget, behind the concurrency cap or behind
    another command for the server.

  So the server stays `desired=running` on that Worker and no `StartServer` is
  sent. A user start answers the refusal as it always has
  (`409 worker_busy`, `503 worker_unavailable`, `409 command_expired`), and so
  does the reconciler's placement, which counts it toward the backoff only for
  `UNAVAILABLE` (CONFIGURATION.md Section 5.6). The API records
  `observed=unknown`, guarded on that Worker and stamped with the instant the
  start placed the server there, so a report the Worker sent while the hydrate
  waited stands. The value the server carried was not reported by this Worker,
  which reports nothing on a server no record names. With `unknown`, the
  reconciler re-sends the start to that Worker once its grace lapses, even
  where the server read a stale `running`. A stop whose dispatch fails is sent
  again rather than released under the instance on the strength of a stale
  `stopped`. The keep owes no player file again (issue #6439). The marks the
  start read stand, since no launch cleared them. While the server awaits its
  hydrate, nothing publishes from that Worker but an upload that passed the
  data plane's check before the mark was set (the next two notes). An upload
  that the keep's wait for the Worker's uploads ran out on can be one. If the
  re-sent start's hydrate or the Worker's `running` report then finds the
  server running there, that write adopts the instance and owes every
  group-managed file (the previous note). A re-sent start skips the hydrate
  instead when the API records that Worker holding the store's generation or
  a newer one, or the base of its own publish of the store's. That can follow
  a keep by the reconciler's placement, which hydrates whatever the Worker
  holds. The skip clears the mark before the start is sent, so if the Worker
  refuses that start because the server runs there, the write of `running`
  adopts nothing and owes nothing: the instance runs on that working set,
  and the marks the start read still stand. Once the
  reservation, orphan, leftover or queue clears, the re-sent start hydrates
  and launches there, with the player files the store holds: as the last
  snapshot published them, operators added with `/op` and players added with
  `/whitelist add` in the game included, with the owed group changes written
  over them. If the Worker's session ends instead, the server waits for it as
  any of its servers does, until an operator stop releases it (Section 4.4).
  Every other answer to a hydrate gives the Worker back. `TRANSFER_FAILED`
  comes after both checks passed, with the reservation held through the
  transfer. The one site that answers it before them needs a Worker with no
  data-plane client, which a deployed Worker always has. `WORKING_SET_TORN`
  comes after the reservation check passed, and with a verdict already
  recorded before the check for a container the Worker does not track. The
  API also marks the server torn on that Worker (`working_set_torn_worker_id`,
  Section 7), best effort: a write that fails is only logged, and the Worker's
  next such refusal, or its next registration, marks it again. While the mark stands, no start of the server is sent to any
  Worker, so the next placement cannot start the world on a second host; only
  a platform administrator clears it. A user start goes back to `stopped`.
  `FILE_ACCESS_DENIED`
  (a server id that is not a canonical UUID), and the session's `INTERNAL`
  (an unsupported kind, an oversized result) and `SERVER_NOT_FOUND` (an empty
  server id), cannot answer a hydrate the API sends. A hydrate that gets no
  answer, because it timed out or the Worker's session ended while it waited,
  keeps the Worker as a refused one does (issue #3923): the lost answer may
  have been any of these, or `INVALID_STATE`. A hydrate that was never sent
  (the Worker was not connected, or the API lacks its data-plane settings)
  gives the Worker back. A user start whose `StartServer` is answered `BUSY`,
  `UNAVAILABLE` or `EXPIRED` keeps the Worker too, as the reconciler's
  placement does: the start may have left a container the driver could not
  end, or waited behind another command for the server (issue #3923). That
  covers a start that replays a launch refused for a missing working set
  (Section 7), which sends its hydrate after a start.
- **Nothing publishes a snapshot from a Worker that is not known to hold the
  store's working set.** A Worker kept by the previous note has not hydrated the
  server, and
  its scratch may be a leftover older than the store: a previous run's that no
  final snapshot published, since overtaken by a run on another Worker, a backup
  restore or an at-rest file edit. Publishing it would replace the store's
  newer working set. So the write that places a server on a Worker for a start
  marks it `awaiting_hydrate` (DATABASE.md Section 7). A start re-sent to the
  Worker the server is assigned to marks it too when it is about to hydrate that
  Worker, before it waits for the Worker's uploads (next note): the Worker does
  not hold the store's working set either (issue #4024). It marks the server
  only while the start's intent is still the server's, so it never marks again a
  newer placement on the same Worker whose hydrate has landed. When its hydrate
  cannot have replaced the Worker's working set, the re-sent start puts the mark
  back as it found it: the Worker refused the hydrate before the pull (`BUSY`,
  `UNAVAILABLE`, `EXPIRED` or `WORKING_SET_TORN`, or `INVALID_STATE`, which
  clears the mark anyway, below), its transfer failed before the swap, as the
  Worker says in `swap_began` (Section 7), or the hydrate was never sent: the wait ran out, the
  start's intent was withdrawn, the Worker had no session to send it on, or the
  API has no data-plane URL or Worker credential to send it with. A transfer
  that failed after its swap began may have left the Worker's working dir
  changed or absent. So the mark stays until a hydrate lands after such a
  failure, after one whose answer does not say (Section 7), and after a
  hydrate that timed out or lost its session while it awaited its answer. A
  user start does not read `swap_began`: its mark is always its own
  placement's, on a Worker that has not hydrated the server under it, so
  clearing it would let a final snapshot publish a stale or absent scratch.
  The re-sent start puts the mark back only while it is still its own: while
  the row is as the start marked it, or while the one stop or drain that
  withdrew the start holds it, as its flip left it. For that
  stop the put-back is best effort: the stop reads the mark for its final
  snapshot as soon as the Worker answers it, and if that comes before the
  start's wait ends, the stop takes no final snapshot. Any other write to the
  row between the mark and the put-back keeps the mark, and so does an error the
  start does not handle, a cancellation, or an API restart before the hydrate:
  each errs on the safe side, and the mark waits for the next hydrate that
  lands. While the mark is set:
  - the periodic snapshot skips the server but keeps it due, so the first tick
    after the mark clears takes it;
  - a final snapshot is not taken, whether a stop, a replayed stop or the
    release of a stale assignment asks for it, and the stop releases the
    server: the store's working set stands, as it did when such a start gave
    the Worker back, and the next start's hydrate replaces the scratch. A
    server that records a refusal, as a stop the Worker refused `UNAVAILABLE`
    leaves it (Section 7), is not released that way while its Worker is
    connected: no final snapshot asks the Worker to end the container it
    could not end, so the release of a stale assignment sends the stop again,
    even to a server that reads `stopped` or `crashed`, and releases it only
    once the Worker confirms that stop (issue #4621). When the write of that
    refusal fails (issue #4103), the API remembers the failed write until a
    later write of the refusal lands or the server is released. While the
    Worker is connected the server is held the same way, and the release
    without the snapshot frees it the same way (issue #4635). The next stop
    sent to the server, by a stop or by the reconciler, writes that refusal
    before it is sent, whatever the Worker answers (issue #4643). Once that
    write lands, the server records the refusal and is held as any server
    that records one: an API restart keeps the hold, and a stop while its
    Worker is not connected releases nothing (issue #4111). Until then, an
    API restart forgets the failed write. Without a restart, a stop while the
    Worker is not connected releases such a server that reads `stopped` or
    `crashed` with nothing sent. After a restart, once the Worker has
    registered with the new process, a stop or the reconciler releases it
    with nothing sent; before that, within a grace of the listener's start,
    the stop answers `503 worker_not_yet_reconnected` and releases nothing
    (issues #4627, #3966; CONFIGURATION.md Section 5.6);
  - the data plane refuses every publish from that Worker, although it is the
    assigned one, whatever base the publish declares, or none (STORAGE.md
    Section 8). That includes a late final snapshot of the Worker's previous
    assignment that starts uploading after the new placement: its scratch stays
    on the Worker, and the store wins again.

  The mark clears once the Worker holds the store's working set: its hydrate
  succeeded, or the generation it holds lets the start skip the hydrate
  (Section 5.1: at least the store's, or the base of its own publish of the
  store's). If the Worker then refuses a start that skipped its
  hydrate because the working set is not on its disk (Section 7), the mark is
  set again for the hydrate that start replays. Only the start whose placement
  it is clears the mark: if a stop released the server during a start's
  hydrate and a newer start placed it on the same Worker, the older start
  leaves the newer placement's mark. A `running` report from the Worker clears
  it too, as does an `INVALID_STATE` hydrate: from then on the instance's
  working set is the server's (the note before last). A release clears it with
  the assignment. The mark is stored with the server, so it also covers a start
  whose API process stopped between the commit and the hydrate, and a start
  cancelled while a hydrate it sent was refused.
- **A start hydrates a Worker only after that Worker's uploads of the server
  have landed.** A Worker's snapshot command can end before the API's commit
  of its upload does: the Worker's transfer deadline (Section 5.2) or a Worker
  restart ends the command while the API holds the whole body and goes on
  committing it. The Worker's marker still reads the generation before, so the
  next start hydrates it. Served before that commit, the hydrate would run the
  Worker on the older generation, and the commit would then publish a world
  that run does not contain (issue #3950). So before a start sends a hydrate,
  it waits for every snapshot upload of the server from that Worker that the
  data plane still has in flight, being received or committed. The hydrate
  then serves what they publish.
  - The data plane counts a publish that names its Worker (`X-Worker-Id`) from
    the moment its request arrives, before it waits for a transfer slot or
    reads anything it decides on, until it has committed or been refused
    (STORAGE.md Section 8). Each API process counts its own uploads, as it
    holds its own storage locks.
  - Only that Worker's uploads are waited for. While this Worker is assigned,
    the commit-time assignment fence refuses another Worker's; if the start
    then gives the server back, such an upload lands as it would have anyway.
  - A start that skips the hydrate does not wait: its Worker runs on the
    working set it holds. That is the tree such an upload packed, or a newer
    one, unless the Worker's host lost power since the pack: the Worker makes
    the packed tree durable only once the upload's answer reaches it
    (Section 5.1), so the working set can then be older.
  - An upload from the Worker that arrives only after the wait has passed is
    refused: every start that hydrates has marked the server
    `awaiting_hydrate` (previous note) before it waits.
  - The wait comes after the start's placement commit and holds nothing: no
    lifecycle lock, database session or storage lock. In practice it lasts as
    long as a commit: an upload whose Worker went away mid-body aborts at the
    API's next read of it, or after 120 s without a byte if the connection
    stays open, while one whose whole body arrived commits whatever became of
    the request. An upload stays counted for as long as its handler runs, and
    nothing bounds a commit as a whole, so a commit that never returns (a
    storage hang) holds back every start that hydrates that Worker until the
    API restarts. Each start attempt is still bounded by the deadline below.
  - The wait and the hydrate share one deadline:
    `control.hydrate_timeout_seconds` from the moment the wait begins,
    measured on the monotonic clock. The hydrate is dispatched with what the
    wait left of it, and one that then runs out of time fails as any hydrate
    timeout does. A start's hydrate phase therefore takes no longer than it
    did, and the reconciler grace floor (CONFIGURATION.md Section 5.1, note 3)
    holds unchanged.
  - When the wait ends or runs out, the start re-reads the row and compares
    the stop-intent count, as it does just before it sends `StartServer` (see
    "A stop intent committed during a start wins", above). If a stop committed
    during the wait, or the row now names another Worker, the start answers
    `409 transition_conflict` and sends nothing, so no hydrate goes to a
    Worker that may no longer hold the server.
  - A wait that leaves the hydrate no more than the command expiry margin
    (Expiry, below) sends the Worker nothing, since a command handed that
    little is dropped unsent. The server stays `desired=running` on that
    Worker with `observed=unknown`, as after a refused hydrate (the note
    before last), and the reconciler re-sends the start there without placing
    the server again. A user start answers `409 upload_in_flight`; the
    reconciler counts it toward the backoff.
  - Not covered: a publish that names no Worker, which cannot be told apart
    from any Worker's; and a proxy in front of the data plane that buffers a
    whole request before forwarding it, or keeps forwarding it after the
    Worker has gone. Such a body can reach the API after the Worker's command
    ended and after a start's wait passed, so request bodies must stream to
    the API ([`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md), "The data-plane
    URL for a cross-host worker").
- **Expiry.** `ApiCommand.expires_after` is how long the Worker may hold a
  command before it starts executing it. It is measured from when the Worker
  received the command, so the two hosts' clocks never meet. The API stamps it
  as it sends the command: what is left of that dispatch's timeout, minus a
  1-second margin, so that an `EXPIRED` answer can still arrive while the API
  waits. A command with no more than the margin left is not sent at all: it is
  dropped like any other stale command, and the dispatch times out. The Worker
  checks the expiry just before the command would start: after earlier commands
  for the same server have finished and, for a command bounded by the cap, after
  it holds a slot. If the expiry has run out, the Worker answers `EXPIRED`
  (Section 7) and the command is never executed. Unset or zero means no expiry.
  The API sends every fire-and-forget command without one, since nothing waits
  for its result: `TunnelDial`, `OpenBedrockTunnel`, `CloseBedrockTunnel` and
  `ReclaimDeletedServer`.
  It also sends a stop's **final snapshot** without one. That snapshot is the
  stop's last capture of the world, and nothing retries it once it settles
  (only a refusal that keeps the Worker, above, is retried), so an expired one
  would lose everything since the last periodic snapshot. It therefore runs
  however long it waits for a slot of the cap. The held assignment keeps the
  server from being placed elsewhere in the meantime, and its late result
  releases the hold, unless it is such a refusal or a failure whose upload the
  data plane still commits (Section 5.1). Periodic and
  on-demand
  snapshots carry an expiry like any other command.
  Without the expiry, a command the API had already given up on ran once its
  turn came, against an intent that may have moved on: a console line ran after
  its request had failed (and twice if the user retried), a file edit landed
  silently after a failure was reported, and a restart repeated a restart that
  had already finished (issue #3305).

  Two cases fall outside the expiry on purpose:

  - A command that has **started** is never interrupted when its expiry passes.
    The per-kind budgets are sized for the work, and the API already treats a
    timeout as "may have been applied": a start or stop keeps its intent and
    assignment for the reconciler, a late final-snapshot result can release its held
    assignment (Section 5.1), and a scheduled command, stop or restart, or
    a scheduled start whose intent still stands, records its run as `unknown`
    rather than `failure` (DATABASE.md Section 8).
  - A **result that arrives late** never resolves a later dispatch. Every
    dispatch has its own `command_id`, and a result whose dispatch the API no
    longer waits for is dropped (Section 3). Three late results are acted on: a
    final snapshot's, an `EXPIRED` answer to a server's latest stop (below), and
    the success of a periodic or on-demand snapshot that declares a held
    generation, which the API records (Section 5.1).

  The expiry also assumes the command reaches the Worker promptly. It runs
  from the Worker's receipt, not from when the API sent the command, and the
  margin is the only allowance for the time in between. A command delayed in
  transit by more than the margin (a stalled stream, a congested link)
  therefore expires on the Worker later than the API's deadline, by the excess.
  A command received after its caller has already timed out can still run if
  it starts at once. The expiry bounds the wait in the server's lane and for a
  cap slot. It does not guarantee that a command the API abandoned never runs,
  and cancelling a dispatch before its deadline does not withdraw a command
  already sent. Comparing the two hosts' clocks would close the transit gap
  only by trusting clock agreement, which the protocol avoids.

  Since `EXPIRED` means the command was not applied, it is a refusal. A user
  start whose `StartServer` or `HydrateTrigger` is answered `EXPIRED` keeps its
  Worker, since the answer does not rule out an instance there (above). An
  expired stop leaves the stop intent standing, and the reconciler replays it
  after the short refused-stop grace. An `EXPIRED` answer in time comes once the
  server's lane frees, usually as the command ahead of the stop reports, so a
  report that the server is still `running` does not cost the stop its short
  grace (CONFIGURATION.md Section 5.6). An `EXPIRED` answer that arrives after the
  stop's dispatch timed out counts too, but only for the server's latest stop
  dispatch, and only while the server is observed `running` (issue #3736).
  Once another stop or a final snapshot of the server is dispatched, the older
  stop's late answer is dropped: it no longer says that nothing is in flight.
  After a late answer, a server observed in any other state keeps the
  reconciler's full grace. Any
  other late `EXPIRED` answer is dropped like any late result. The commonest
  case is a start sent during a long restart. Its dispatch times out first, and
  the Worker answers `EXPIRED` only once the restart has finished. The late
  answer is dropped, so the start is not run against the restarted server. The
  reconciler's next redispatch recovers the start. An expired start or hydrate
  that a reconciler dispatch is still waiting for does not count toward that
  server's backoff, just as with `BUSY` (CONFIGURATION.md Section 5.6).
- **`TunnelDial` is a quick command and bypasses the slow-lane concurrency cap**
  (like `ServerCommand`) so a player join never queues behind another server's
  hydrate. Like `ServerCommand`, it does not wait for its own server's snapshot
  either, but it does wait for the server's other commands (Section 4.2). Its
  `CommandResult` reports only that the dial-back + token handshake succeeded and
  the splice is established; the long-lived splice then runs on the Worker's own
  goroutines, off the command lane, and is torn down on Worker shutdown. A
  not-running server returns `server_not_found`; a dial/handshake failure returns
  `internal`. The dial-back is outbound (NAT-safe) and stateless — no reconnect;
  the relay/client recovers by rejoining (RELAY.md Section 5).

### 5.1 Trigger completion semantics

A `HydrateTrigger` / `SnapshotTrigger` `CommandResult` reports the outcome of the
**whole data-plane transfer**, not just the dispatch of the trigger. The Worker
runs the transfer off the session's receive loop and emits the result only after
the bytes have moved (STORAGE.md Section 8):

- **Hydrate** — `success` means the working set is fully unpacked into the
  server's working dir. A `204` "no published working set" still counts as
  success: the Worker unpacks nothing, leaves the rest of its working dir as it
  is and records generation 0 in its marker there, creating the dir when absent.
- **Snapshot** — `success` means the archive was uploaded **and** atomically
  published by the API. The Worker's upload returns only on the data plane's
  `204`, which the API sends after its proven-complete gate commits the staged
  transfer (STORAGE.md Section 8); a partial upload is aborted and surfaces as a
  failed result, never a success.

A failed snapshot result does not prove the converse: it confirms only that the
Worker reported a failure. The Worker reports upload success only after its HTTP
client receives the API's successful response, so the API may already have committed
the publish when that response is lost. Publication is therefore unconfirmed when a
final-snapshot failure, in time or late, releases its held assignment. That release
records the failure's code and the Worker on the server (`final_snapshot_failure`,
DATABASE.md Section 7; issue #3977), so whoever opens the server later sees it; the
Worker's message is in the API log only. A later cross-worker
re-placement may lose progression since the last periodic snapshot (#845/#847), while
a same-worker start can reuse the retained scratch (#767). A user's or a schedule's
start places the server back on the Worker that record names when a start there would
skip the hydrate and that Worker can take the server (REQUIREMENTS.md FR-WRK-3, issue
#6268). The reconciler's placement of an unassigned server does not: it always
hydrates. A late `BUSY` or
`UNAVAILABLE` is not such a failure: the Worker packed nothing, and the server
stays held for the retry (Section 5, issue #3697).

A failure releases the held assignment only once the data plane has no upload
of the server from that Worker in flight, being received or committed (issue
#4004). A failed result does not say the upload has ended: the Worker's transfer
deadline (Section 5.2) or a cut connection can end the command while the API
holds the whole body and goes on committing it. Released then, the server would
be open to an at-rest edit, a restore or a start on another Worker, and the
commit would lose to it, with everything since the last periodic snapshot. So a
failure answered in time first waits for those uploads, out of what the
dispatch left of `snapshot_timeout_seconds` (CONFIGURATION.md Section 5.1), and
the stop takes no longer than that budget. An upload still in flight after the
wait keeps the server held as a snapshot timeout does. So does one a late
failure finds: the late result arrives on the Worker's stream, which it must
not hold up, so it does not wait. Such a hold records nothing on the server
and counts as no session end. While it lasts, a start answers
`409 transition_conflict`, an at-rest write `409 server_assigned`, the
release without the snapshot of a server that also records a refusal or
`session_ended` `409 transition_conflict` (issue #4478), and the
reconciler's stale-stop arm takes the snapshot again once its grace lapses,
about 11 minutes at stock values. The data plane counts only an upload that
names its Worker, as for a start's wait (Section 5).

A release while the Worker is not connected takes no final snapshot: the
reconciler's once a full grace has passed since the drop (Section 4.4), or an
operator's stop at once (after an API start, only once the Worker has
registered with the new process or a grace has passed since its listener
started, issue #3966; CONFIGURATION.md Section 5.6). It follows the same rule
(issue #4483). The data plane
goes on committing an upload whose body it holds after the Worker's session has
ended, so while one of the server from that Worker is in flight, the release
writes nothing and the server stays assigned. The stop answers
`409 transition_conflict`, as when another stop of the server is in flight, and
the reconciler skips the server for that tick without counting a failure. The
next stop, or the next tick, releases the server once the upload has settled.

Before attempting recovery, an operator can inspect authoritative Storage's current
snapshot to establish what progression it contains. The combined generation/publisher
marker can corroborate a publish when its prior value is known, but it is not a receipt
for this command: it carries no command id, and an earlier periodic snapshot from the
same Worker can have the same publisher. No operator-facing API exposes a per-command
publication receipt, so the failed result and marker alone cannot distinguish a
failed publish from a lost publish response.

API-side orchestrations rely on this ordering. Hydrate-then-start (the API issues
`HydrateTrigger`, awaits its result, then `StartServer`) relies on the working
set being present before launch; the running-backup chain
(`SnapshotTrigger` — worker-side quiesce — → archive) relies on the snapshot being published
before it archives from authoritative Storage. A worker change that emitted the
trigger result before the transfer completed would silently break both flows —
the API would proceed against an unhydrated or unpublished working set with no
error.

The API hydrates **only when the Worker does not already hold a fresh-enough
working set**, not on every start. A same-worker
restart (the reconciler's same-worker re-dispatch, where the assigned Worker is
unchanged) starts on the Worker's **existing** working set when it is current: the
persistent scratch is the live, newer copy (snapshots are pushed *from* it), so a
hydrate there would clobber it with the last snapshot and roll the world back. The
API skips the hydrate when, and only when, the assigned Worker is known to hold that
server's working set at a **generation at least the authoritative store generation**,
or, recorded by the API in the Worker's current registration, at the generation the
store's stamp records as the base of **that Worker's own publish** of the store's
generation (issue #4005) — so a fresh/wiped/GC'd scratch (reported as not held, or a
Worker that does not report it) AND a *stale* held set (a generation older than the
store, other than that base) both still hydrate, rather than booting an empty world or
starting on stale leftover scratch.

The second case is a lost publish response. The Worker's marker advances only when
the data plane's answer reaches it, so after a lost answer it still reads the base the
publish declared, while its scratch is the tree it packed, or newer. A commit whose
bump landed and whose flip failed (issue #4495) takes this case too: no success
answer reached the Worker, so it still reads that base, while the store's marker
names it at the new generation and `current` still holds the world from before the
commit, which its scratch descends from. The store
records that base with the generation and the publisher in its marker (STORAGE.md
Section 2), and only a snapshot commit writes one: a restore, an at-rest edit or a
prune stamps no base, so a start after one hydrates. Without this case such a start
hydrated, and the hydrate parked the scratch aside, where its progress since the
publish survived only while the recovery slot was free (STORAGE.md Section 4.6).

The second case trusts that the Worker's scratch is the tree it packed, and only the
Worker's current registration shows that. The held generation must be one the API
recorded itself in that registration, from a hydrate or a declaration (below), so
neither the Worker nor its host has restarted since it packed the tree. The packed
tree is not durable yet: the Worker syncs it, and stamps its marker, only after a
publish whose answer reached it (#3999). So a host power loss between the store's
commit and that sync can leave the scratch older than what the store holds, and the
Worker then registers again advertising the marker it carries. A generation a
registration advertised therefore never takes the second case. Any re-registration (a
Worker restart, a stream reconnect, an API restart) forfeits the skip, and the start
hydrates as it did before this case existed. The stamp cannot tell a scratch that a
hydrate of the same generation replaced between the pack and the commit (an upload
still in transit past the start's wait, Section 5); the publish-time guard accepts that
residual already (STORAGE.md Section 8). A server whose store was last published
before this case existed records no base, so it takes the case from its next publish.

That knowledge comes from `Register.held_servers` (Section 4.1), except a set
advertised `torn`, which holds the server instead (issue #3204), plus the two
within-session events the API can *prove* advance the Worker's scratch:

- A **successful hydrate**, recorded at the generation the Worker **declares** it
  served in `CommandResult.held_generation`, stamped from its own marker
  write at hydrate completion — the same on-disk fact the snapshot case below states.
  For a Worker that does not declare the field the API falls back to the store generation
  it read immediately *before* the transfer: the data plane serves the
  generation current at pull time, which the monotonic counter puts at or after that
  read, so that pre-read can only understate what the Worker ends up holding. The
  declaration, taken at completion, cannot understate that way, so preferring it when
  present and the pre-read otherwise records the greater of the two.
- A **snapshot publish the Worker declared it retained**, recorded at
  the generation the Worker states in `CommandResult.held_generation`. The answer
  of a periodic or on-demand snapshot counts even when it comes after the API
  stopped waiting for it (issue #6389). The API records it as it reads it, but only
  while the session that carried the snapshot is still the Worker's current
  registration, and only above the generation already recorded. So a late answer
  never lowers the record, and never writes into a newer registration, which the
  Worker's own scan seeded. A start that decided to hydrate before the late
  answer arrived still hydrates.

The asymmetry is the point: overstating what a Worker holds would make a start skip
a hydrate it needs and boot a stale or absent world, while understating it makes a
start hydrate when it need not. That hydrate is not free. It replaces the Worker's
scratch with the store's copy, and keeps the old scratch at most as a recovery tree
that a later successful snapshot there removes (STORAGE.md Section 4.6). When the
scratch is ahead of the store, as after a crash or a stop whose final snapshot
failed, the start therefore loses the play since the store's copy. The snapshot
case is the one where only the Worker can supply the proof, so the API does not
infer it. Whether the Worker still holds what it published depends on which branch
it took — a running-id snapshot keeps the scratch, a stopped-id one GCs it and then
holds nothing at all — and that choice is made Worker-side from its own instance map. A server observed
**crashed** under `desired=running` reaches the stopped-id branch with no race
involved, since the crash drops the instance from that map. So the Worker states the
outcome rather than the API guessing it, and states it from the *same fact that
decides the deletion*: the field is set from the result of writing the Worker's own
generation marker — the on-disk value `Register.held_servers` re-advertises — and the
deleting branch never reaches that write. A running-id snapshot whose marker stamp is
refused because the working dir was replaced mid-flight likewise
declares nothing, so the wire signal cannot claim a generation the marker does not
carry. A successful snapshot whose declaration is absent makes the API forget
the record (issue #4005), on time, and late for a stop's final snapshot: that
publish declared the record as its base, so the second case above would take it for
the lineage of a scratch that is gone. A start in that session hydrates; a scratch that survives (its marker
stamp failed, #2284, #3999) is advertised again at the Worker's next registration,
at the marker it carries, which the second case never takes. A failed snapshot leaves
the record as it is: the Worker still holds what it packed. Before
#4005 the record outlived the scratch until the next registration replaced the map
(#3350). A late success that finds the server already released forgets nothing,
since the server may have been placed on that Worker again in between (#4081).
A record that outlives its scratch anyway, or a forged registration value
([`SECURITY.md`](SECURITY.md) Section 6), costs a refusal: the launch guard
(Section 7) refuses the hydrate-less start over the missing scratch and the API
replays it with a hydrate. The store generation is a per-server counter the
authoritative Storage bumps on each `commit_snapshot` and stamps onto each hydrate
/ snapshot transfer, so the Worker's reported generation and the store's share one
number space. A start, an operator's or a schedule's, places the server and then
applies the skip condition above to the Worker it placed it on (#1007), as the
same-worker re-dispatch does. A server that moved A→B→A therefore hydrates on its
return to A when B published a snapshot, which leaves A's leftover scratch behind
the store, and boots A's leftover while nothing has moved the store past it, as
when B ran the server and never published (its final snapshot failed, or B went
away and the server was released without one).
Only the reconciler's placement of an unassigned server (`place_and_start`) always
hydrates, whatever the placed Worker holds.

### 5.2 Worker-side transfer deadline

The Worker bounds each hydrate download, and each snapshot command as a whole,
with a context deadline carried in `RegisterAck.transfer_deadline`
(Section 4.1). Without it a transfer would have no deadline at all — the
HTTP client carries no timeout and the trigger's context none either — so a
stalled upload could outlive the API's `snapshot_timeout_seconds` indefinitely,
the case the API-side snapshot-timeout hold (CONFIGURATION.md Section 5.1,
`control.snapshot_timeout_seconds`) recovers from. The bound closes it on the
Worker's side: the command answers by the deadline. It does not rule out a late
publish. An upload that was blocked when the command answered can still complete
afterwards, and that case is supported (below).

For a `SnapshotTrigger` the deadline runs from the start of the command and
covers every phase: for a stopped server, the leftover check and, on a stop's
final snapshot, ending the containers failed starts left behind (Section 5);
the quiesce of a running server; the pre-pack region fsck; the pack, the upload
and the post-upload tail. The command always answers by the
deadline, whatever its work is blocked on. The work runs on its own goroutine and
the command waits for it or for the deadline, whichever comes first, so a system
call stuck on the working set's storage cannot hold the answer. That covers an
open, read or unlink in the pack or fsck, the settle scan, the working-set and
generation-marker reads, and the upload's open. Such a call cannot be
interrupted, so the work is **abandoned** rather than waited for. The pack and
the fsck also check the deadline as they walk the working set, so work that is
merely slow stops at its next file instead of running on.

The leftover check runs in the command itself, before that work starts, and is
not abandoned: each daemon call it makes is bounded and ends at the deadline.
The driver bounds ending each recorded container at about 90 s: an inspect and
a removal of 10 s each, and a graceful stop of 70 s. That sum comes from the
driver's constants and has not been measured. The bound is for each recorded
container, and a server can have more than one. The check that follows, which
inspects each container still recorded (10 s each) and then waits out the
quiescence window, is not part of that sum. A check that the deadline or the
session's end cuts short answers `UNAVAILABLE`, as any check that cannot rule
such a container out does (Section 7), and nothing is packed. What the check
spends is gone from the budget the pack and the upload share.

A session that ends first, with a stream drop or a Worker shutdown, ends the
command the same way, and its work stops just as it does at the deadline. That
is a cancellation, not a failed snapshot (issue #3340): the session sends nothing
once it has ended, and the API has already failed the command with the rest of
that session's in-flight commands (Section 4.4). The Worker reports it as
cancelled, not as abandoned at its deadline.

On a deadline that passes once the work has started, the command answers
`TRANSFER_FAILED`, with one exception. The
work marks the attempt committed as soon as its upload has returned a publish,
and the command marks it abandoned at the deadline; whichever comes first wins.
If the commit won, the answer is a success that declares no `held_generation`.
The API then records nothing in its held inventory and treats the result like
any other successful snapshot, and the publish it reports did happen. The
inventory then names a generation below the store's or none, so a start on that
Worker hydrates unless the second case of Section 5.1 applies. After a crash, or
a stop whose final snapshot failed, that hydrate loses the play since this
publish. A success therefore means the commit mark won, not merely
that the store published. A publish can also land without the mark: an upload
the API has already accepted while the work is still blocked, for instance a
stopped server's combined pack and upload stuck in its spool cleanup. The command
then answers `TRANSFER_FAILED` for a snapshot that did publish. That late
publish is supported. The Worker stamps no marker and declares nothing for it,
so the held inventory can only understate, and the publish-time generation guard
(issue #847) judges it like any other publish.

A running server's snapshot also owes the save-on restore. The restore runs on
its own 30 s budget, detached from the deadline, so that auto-save comes back
even after the deadline fired. The Worker keeps that 30 s back from the other
phases, which end 30 s before the deadline, so the command answers within
`transfer_deadline`, restore included.

The command restores save-on itself, within that 30 s, whenever a save-on is
still owed when it answers. One is owed once save-off has been written to the
wire, until the work's own restore confirms a save-on. A save-off whose reply
was lost may have been applied (the same rule a failed stop follows, issue
#3485), and the work's own restore skips a save-off it saw fail. So the command
restores both when the work is abandoned and when the work answered first after
losing that reply. Both restores reconnect with the RCON address and password
the quiesce resolved. Neither reads `server.properties` again, because that file
sits on the storage that may be stuck.

The abandoned work may send its own save-on later. That is harmless to the
server's own state, since save-on is idempotent, and it is kept clear of a second
snapshot (below). It is **not** kept clear of a `StopServer` or `RestartServer`,
which proceed over the stuck work: a late save-on can re-enable auto-save in the
middle of that stop's pre-stop flush, undoing its save-off, so the flush may not
settle. That is an accepted residual. The flush is best-effort (CONFIGURATION.md
Section 6.3), and the stop proceeds without it.

The attempt keeps the server's claim until both its work has exited, which for
abandoned work means its blocked call has returned, and the command's own save-on
restore has finished. The restore may run past the command's answer, if its
dial is slow, and it holds the claim until it is done:

- **Stopped server (the final snapshot).** The work keeps the id's reservation.
  A `StartServer`, `HydrateTrigger` or `SnapshotTrigger` for the id answers
  `BUSY` until then (Section 7, `command_in_flight`), so nothing replaces the
  scratch it may still read.
- **Running server.** The work takes no reservation (Section 7.1, issue #829
  item 4), so a `StopServer` or `RestartServer` still proceeds over a stuck
  snapshot. Only a second `SnapshotTrigger` for the id answers `BUSY` until the
  claim is released (`running_snapshot_in_flight` in the contract table): a
  second save-off would interleave with the first attempt's late save-on.

Once the command has answered a failure, the abandoned work deletes nothing and
writes no marker. It skips the generation-marker stamp, the displaced-tree
sweep and the scratch GC, even if its upload later publishes. A failed final
snapshot therefore keeps its scratch, as any failed snapshot does. The work
removes only its own spool. The spool's name is unique and stays taken until
that removal, so the removal cannot touch another attempt's file.

The residual is what the blocked call itself holds. Until it returns, the
abandoned work keeps its file descriptors, its spool's disk space, and the
claim above. Worker shutdown (`Close`) does not wait for abandoned work.

It does settle a running snapshot's save-off (issue #3176). The save-on that
closes the bracket runs on the snapshot's session lane, which shutdown does not
wait for, so the process would exit with auto-save still off. `Close` first
cancels each running snapshot whose save-off may have gone out, and only then
sends save-on itself. It reconnects with the address and password the quiesce
resolved, and the whole step gets 5 s. The cancel comes first because it makes
the save-on harmless: the pack checks the cancelled context before each write,
so its spool cannot be finished, and the upload does not start. A read stuck in
a system call is not interrupted, but nothing it reads can reach the store. The
save-on also waits for the quiesce's save-off to return, so the save-off cannot
overtake it. A save-off that has not returned within the 5 s gets no save-on,
and a save-on that does not land is logged at ERROR. The snapshot in flight is
lost, as it was before. The cancelled pack removes its spool, or the next boot
does if the process exits while the pack is still blocked. A quiesce that
reaches its save-off after `Close` has started sends none, and the snapshot is
refused as not quiesced. The backstop stays the next Worker boot, which sends
save-on to every server container it finds still running before it stops it.

The API derives the deadline as `max(hydrate_timeout_seconds, snapshot_timeout_seconds)
+ margin`, with a margin of 60 s, so it is always **>=** the API budget, and a
running snapshot's phases, which end 30 s early, still get at least
`snapshot_timeout_seconds`. The API-side dispatch timeout
therefore fires first on a genuinely slow-but-healthy transfer; the Worker bound
is the cleanup backstop, not the primary deadline, and never kills a transfer the
API still considers in flight. A non-positive or unset value leaves the transfer
and the snapshot command unbounded.

---

## 6. Events (Worker to API)

All events are `Event` payloads, scoped by `server_id` (empty for Worker-wide
events such as a heartbeat).

| Event | Meaning | Req. ref |
|---|---|---|
| `StatusChange` | Observed server-state transition; the Worker reports observed state, the API holds desired state. Carries a free-text `detail` and, for a crash the Worker can explain, a typed `crash_reason` (below). | FR-SRV-4, FR-MON-1 |
| `LogLine` | One line of server console output (stdout/stderr). | FR-MON-2 |
| `Metrics` | Basic runtime metrics (CPU, memory, player count, and the connected players' names; best-effort). Both come from the server's `list` reply, or, where a plugin on a Paper server replaced that command with a reply the Worker reads no count in (EssentialsX), from `minecraft:list`, the vanilla command. `player_names` is set, empty when nobody is online, only when the names split on `, ` into exactly `player_count` names of 1 to 128 bytes of UTF-8 without a control character; it then holds the first 100. Otherwise it is unset and the count is sent alone. | FR-MON-3 |
| `Heartbeat` | Periodic liveness signal. | FR-WRK-2 |

`CrashReason` classifies a `CRASHED` transition, so a client can show a specific
message and offer the matching diagnostics without parsing `detail`. It is
`UNSPECIFIED` for every other state and for a crash the Worker does not classify.
The `FORGE_INSTALL_*` values are crashes of the supervised Forge or NeoForge
install (the `forge-argsfile` and `neoforge-argsfile` launch modes), whose output
is in `logs/forge-install.log` for both, and whose `detail` names the loader; the
others are crashes of the server process itself:

| `CrashReason` | When the Worker reports it | Retried by the Worker |
|---|---|---|
| `FORGE_INSTALL_FAILED` | The installer kept exiting non-zero, or the install left nothing launchable (no args file, no legacy jar). | Yes — a non-zero exit is retried twice before the crash is reported, since it may be a transient download failure. |
| `FORGE_INSTALL_OUT_OF_MEMORY` | The daemon recorded an OOM kill of the install container (`State.OOMKilled`; exit 137 alone is not enough), or the installer's output carries `java.lang.OutOfMemoryError`. | No — the same memory limit fails the next attempt the same way. |
| `FORGE_INSTALL_JAVA_INCOMPATIBLE` | The installer's output carries `java.lang.UnsupportedClassVersionError`: the Java runtime selected for the Minecraft version (FR-EXE-5) is older than the installer needs. | No — the same runtime refuses the same classes. |
| `JAVA_INCOMPATIBLE` | The server's container exited before the server printed its startup-complete line, and its output carries the JVM's own report that the runtime is too old (below). | — (a crash of the server process is never retried by the Worker) |
| `OUT_OF_MEMORY` | The daemon recorded an OOM kill of the server's container (`State.OOMKilled`; exit 137 alone is not enough), at any point in its run. | — |

The two specific install reasons are reported only for a **failed** install, and
only on those signals: a failure the Worker cannot attribute stays
`FORGE_INSTALL_FAILED`. A crash of the server process is classified only on the
signals above and otherwise stays unclassified, whatever its exit code (Paper
exits 0 on a Java it cannot run on). `JAVA_INCOMPATIBLE` takes the report only in
one of the forms a JVM or launcher gives up with, as real vanilla, Paper and Forge
servers printed them on too old a Java:

- `Error: LinkageError occurred while loading main class …` followed by
  `java.lang.UnsupportedClassVersionError` (the Java 9+ launcher);
- `Exception in thread "…"` with `java.lang.UnsupportedClassVersionError` on that
  line or on a `Caused by:` line of its trace (an uncaught exception);
- `Error occurred during initialization of boot layer` followed by
  `java.lang.module.InvalidModuleDescriptorException: Unsupported major.minor
  version …` (the module system, Forge 1.17+ on Java 11);
- Paper's launcher refusing the runtime:
  `Minecraft … requires running the server with Java N or above`.

The same error logged under a server's logger line, as Paper does for a plugin
built for a newer Java, is not taken: the server goes on to start. A server that
printed its startup-complete line ran on its Java, so a later crash is never
`JAVA_INCOMPATIBLE`. The `detail` names the Minecraft version, the image and,
when the report gives the refused class's file version, the Java it needs
(`class file version N` is Java N−44); the number Paper's launcher names is not
used, as it can be lower than what the server needs.

The API relays the reason and `detail` to subscribers on the live event, and
stores a crash's pair with the server's observed state until the server next
reports another state ([`DATABASE.md`](DATABASE.md) Section 7), so the server read and the status snapshot carry them too. Its
reconciler does not restart an install crash the Worker does not retry
(`FORGE_INSTALL_OUT_OF_MEMORY`, `FORGE_INSTALL_JAVA_INCOMPATIBLE`): the next
attempt would fail the same way, so the server stays crashed until an operator
stops it and starts it again. An unclassified crash, `FORGE_INSTALL_FAILED`,
`JAVA_INCOMPATIBLE` and `OUT_OF_MEMORY` are restarted as before
([`CONFIGURATION.md`](CONFIGURATION.md) Section 5.6).

`ServerState` enumerates the observed states. REQUIREMENTS.md FR-SRV-4 names
running / stopped / starting / crashed; the contract adds the transient
`STOPPING` state a stop passes through, so a client sees an accurate live state
during a transition, and `RESTARTING`, which no Worker emits today (a restart
reports the states of its stop and its relaunch). The `ServerState` enum
is the full set of values a Worker can report; the API caches the last-reported
value in `observed_state` ([`DATABASE.md`](DATABASE.md)), whose value set this
enum mirrors exactly.

`SERVER_STATE_UNKNOWN` is part of that set. [`DATABASE.md`](DATABASE.md)
Section 7 lists every producer of the `unknown` it is stored as, the API's own
startup among them. Two concern this contract, and the wire value exists for
the second:

- the **API** infers it for every server assigned to a Worker whose session drops,
  or is superseded by the Worker's next registration while still open, except a
  crashed one and one the Worker's next session has reported since
  (Sections 4.1 and 4.4) — that path writes the column directly, not over this
  contract;
- a **Worker** asserts it when it cannot currently confirm an instance's fate —
  it neither observed a clean exit nor can it see the process (a failed-stop
  orphan under an unreachable daemon). Reporting `STOPPED` or `RUNNING` there
  would be a guess the API would cache as fact.

The inferred `unknown` lasts until the Worker reports again: after a reconnect it
re-reports every server it holds, and after a restart it reports `STOPPED` for each
server whose container its boot sweep removed (Section 4.1). A server the Worker
neither holds nor swept gets no report and stays `unknown` for the reconciler,
even when the write at the drop failed, or when the API never read the drop
before the Worker registered again: the registration makes the write before its
ack, stamped with the session's end, or with its own instant for a session it
supersedes (Section 4.1).
After a reconnect, a `StatusChange` whose send failed as the previous session
ended goes out first, before the re-report and anything newer for its server, so
even a crash of an instance the Worker has since forgotten reaches the API, with
its `detail` and reason (issue #3746).

The ingest maps every value in this enum onto the persisted state; only
`SERVER_STATE_UNSPECIFIED` (the proto zero value) is dropped.

Every change of `observed_state` is relayed to subscribed clients as a live
`status` frame, published after the write that made it commits
([`WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 2.6, which also states the
one ordering case this does not yet cover). That covers an applied
`StatusChange`, whose frame carries its `detail`, crash reason and event time,
and equally the writes the API makes without one, whose frames carry an empty
`detail` and reason:

- `unknown` for each server of a Worker whose session drops, except a crashed
  one, which keeps its state and publishes nothing, and one the Worker's next
  session has reported since (Section 4.4), and for each assigned server still
  in a non-terminal state at API startup;
- the state a lifecycle operation converges from a command's outcome —
  `running` when a start or its hydrate is refused `INVALID_STATE` (the
  instance is already live, so no `StatusChange` will follow), `unknown` when
  a start or a placement keeps the Worker that refused its hydrate `BUSY`,
  `UNAVAILABLE` or `EXPIRED`, or did not answer it (Section 5), `stopped` when a stop is confirmed
  or answered `SERVER_NOT_FOUND`, and `unknown` when a stop left at `stopping`
  under a disconnected Worker is released. The `running` and `stopped` writes
  are stamped with the instant the API read the Worker's answer (Section 4.2);
  the `unknown` for a kept Worker with the instant of its placement, so a report
  sent during the hydrate is kept.

A write that leaves the state as it was — the bulk `unknown` over a row already
`unknown`, a confirmed stop the Worker's own `stopped` report preceded —
publishes nothing, unless it is a `StatusChange` carrying a `detail` or crash
reason, or the held retry of a `StatusChange` (Section 4.2). The bulk `unknown`
does not write such a row at all once the row holds its stamp, so the
reconciler's repeat of it for a Worker that stays away (Section 4.4) changes
nothing, and logs a mark only when it changed a server's state (issue #4144).
A report the API drops — it comes from a Worker that no longer owns the server,
or it is no fresher than the state already recorded, counted from the instant
it arrived (Section 4.2) — is not relayed.

A report dropped because its Worker does not own the server can still say that
the Worker runs an instance of it: `STARTING`, `RUNNING` or `STOPPING`. When the
server's desired state is `stopped`, the API then sends that Worker a
`StopServer` for it, with the stop's own budget (issue #3740). The server is left
as it is: the API assigns it no Worker and takes no final snapshot. While that
stop is in flight, a further report from the Worker sends no other. A report
for a server the API has deleted is dropped too, and when it says the Worker
runs an instance, the API sends that Worker the same stop: a deleted server is
stopped for good (issue #4802).

Real-time delivery is best-effort end to end: if the control plane is down the
API's REST endpoints still function and clients simply miss live updates
(FR-MON-4). That degradation is API-side behaviour, not part of this contract.

---

## 7. Error reporting

A `CommandResult` with `success=false` carries a `CommandError`: a
`CommandErrorCode` for programmatic handling and a human-readable `message` for
logs and operators (REQUIREMENTS.md NFR-OBS-1). The codes cover the failure
classes a Worker can hit:

| Code | When |
|---|---|
| `SERVER_NOT_FOUND` | The target server is unknown to this Worker (no live instance: stop/restart/command on a not-running server, a missing file target, or a stopped-id snapshot whose scratch holds no working set — already GC'd after a published final snapshot, emptied out of band, or never hydrated; that predicate is the working set's CONTENT, so a directory holding only the generation marker is refused too, there being nothing to capture). On a LAUNCH it is the same statement about the working set rather than about an instance: the API issues a `HydrateTrigger` before every start that needs one, so a working set the Worker cannot show at launch means the API skipped the hydrate — its held-working-set inventory said this Worker holds a generation at least as fresh as the store — over a set the Worker does not actually hold. Launching would boot the server into an empty directory and the next snapshot would publish that, so the launch is refused instead. The predicate is the presence of the generation marker `.mcsd_generation` (exactly that name, as a regular file; the `.mcsd_generation-*` temps of an interrupted write do not count, and neither does a link or anything else planted at the name, which the Worker reads as generation 0 — [`SECURITY.md`](SECURITY.md) Section 6), not the existence of the directory: the marker is the Worker's held-claim token, so a scratch emptied in place has lost the claim the skipped hydrate relied on and is refused like an absent one. A directory holding ONLY the marker passes — that is what a 204 "nothing published yet" hydrate leaves where no directory was before it (one that was keeps the files it held), and booting a fresh world out of it is the contract. The guard covers both launches: on a `StartServer` the API answers it by re-launching WITH a full hydrate, and on a `RestartServer` it is reached on the relaunch, after the restart's own stop confirmed, so the server is left down and the reconciler's re-dispatched start takes that same replay — the recovery is stop → hydrate → start. All these cases carry one shared phrase in the message, which is how the API tells them from any other `SERVER_NOT_FOUND`; the phrase and the Worker's exact text are declared in the contract table's `messages` (Section 7.1), not restated here. Where a command's precondition is "this server is running", the code means the Worker holds neither an instance nor a **failed-stop orphan** for the id: the orphan answers `INVALID_STATE` or `BUSY` instead, per the split below. |
| `INVALID_STATE` | The command is invalid for the current **settled** state: start or hydrate a running server, or a restart, console command, relay tunnel dial or Bedrock tunnel open over a server with a failed-stop orphan pending termination. The orphan is a process this Worker could not confirm dead, so it may still be alive holding its port and writing its world; reporting it as not-running would tell the operator a live server is down. Those four verbs are refused for **what the state is** and are never carried out later, so naming the state is the honest answer — unlike start / hydrate / stopped-id snapshot over the same orphan, which will succeed once it converges and therefore answer `BUSY`. Two commands are deliberately exempt from the orphan refusal entirely: `StopServer` *takes* the orphan and re-attempts the driver Stop (the path that resolves it on demand), and `CloseBedrockTunnel` takes no running check at all, so a tunnel that outlived its server can still be torn down. |
| `BUSY` | The command was refused without being applied because the server's id is not free yet, and the refusal is **not** a statement about a settled state: either another mutating lifecycle command is already in flight (the reservation race) or the Worker holds a failed-stop orphan it is still converging. In both cases the outcome is not yet known and **this same command will be accepted once the Worker settles**, so the API keeps the assignment/intent and retries on a later tick rather than converging an observed state. For the same reason the reconciler does not count a `BUSY`-refused start or final snapshot toward that server's backoff, and it does not re-dispatch a start at all while the row still reports a restart's stop leg (`desired=running`, `observed=stopping`) inside the restart budget (CONFIGURATION.md Section 5.6). Note where `BUSY` is actually met: a command arriving on the **same session** as an in-flight command for that server is not refused but queued behind it (the Worker runs one server's commands serially per session; only a `ServerCommand` or `TunnelDial`, neither of which is refused `BUSY`, runs beside a snapshot, Section 4.2), so the reservation refusal is seen on a new session after a reconnect, and the orphan refusal on any session. The exception is a snapshot abandoned at its deadline (Section 5.2): it answers but keeps its claim until its blocked work exits, so that claim's refusal is met on the same session too. For a stopped id the claim is the reservation; for a running id it is the running-snapshot mark, which only a second `SnapshotTrigger` consults. Answering `INVALID_STATE` for the orphan would wedge the reconciler: the API reads `INVALID_STATE` on a start as "already running", so a refusal over an orphan whose process is already **dead** would manufacture a permanent false `observed=running` — a converged row is settled, so the reconciler would never re-select it and no `StatusChange` would ever come. The Worker converges the orphan itself — it probes the instance's real liveness on a backoff, retries the stop while it is alive, retires the record and reports the instance's terminal state (`stopped` when it has none) once it is confirmed gone, and reports `SERVER_STATE_UNKNOWN` while the backend cannot answer — which is what makes the `BUSY` promise true. The record also clears on its own if the process exits, via the instance's status pump. |
| `DRIVER_UNAVAILABLE` | The requested execution driver is not offered by this Worker. |
| `FILE_ACCESS_DENIED` | A file path was rejected: a file command's, or that of one of a `StartServer`'s or `RestartServer`'s `edits_before_launch` (Section 5). A refining `file_access_reason` (Section 7.2) splits the distinct conditions so the API maps each to an honest HTTP reason instead of one blanket `invalid_path`. |
| `TRANSFER_FAILED` | A hydrate/snapshot data-plane transfer failed. On a `HydrateTrigger` the Worker sets `CommandError.swap_began` (issue #4041): `true` once the Worker's swap began, with the first rename that moves the working dir aside or the new tree in, after which the working dir may be changed or absent; `false` when the pull or the unpack failed before that rename, and the working dir is as it was. The field is optional and can arrive absent: an older Worker never sets it, and a failure too large for the message size limit (Section 3.1) is replaced by a stand-in that carries neither its payload nor this field. The API reads an absent field as `true`. No other code or kind carries it. A transfer failure the Worker can name also carries `CommandError.transfer_failure_reason` (issue #3976). It names two. `MEMBER_NAME_REFUSED`: a `HydrateTrigger` whose stored working set holds a directory deeper than 128 levels or a path longer than 847 bytes, which the Worker's snapshot walk would refuse to pack ([`member_name_limits.json`](../../proto/contract/member_name_limits.json)). Such a tree would start and then never snapshot, so the Worker refuses it before its swap (`swap_began` is `false`), and the API answers the start `409 member_name_refused`. A `SnapshotTrigger` carries it too (issue #3342) when the Worker refused the working set for such a member: a running server's settle scan refuses a directory deeper than 128 levels, and the pack refuses that depth, a path longer than 847 bytes or a name longer than 255 bytes, on a running server and a stopped id alike. Nothing was uploaded. A backup of the running server answers `409 member_name_refused`. `WORKING_SET_CORRUPT` (issue #900): a `SnapshotTrigger` whose pre-pack region check found corrupt region files, at rest or still after a running server's retries, so nothing was uploaded ([`STORAGE.md`](STORAGE.md) Section 8). The API records it on the server (`working_set_condition`, [`DATABASE.md`](DATABASE.md) Section 7) for a periodic snapshot and for a stop's final snapshot answered in time; a backup answers `409 command_failed` as before. A stop's final snapshot refused this way, answered in time or late, also marks the server torn on that Worker in the release it leads to (`working_set_torn_worker_id`, as for `WORKING_SET_TORN` below), so no start of the server is sent until a platform administrator clears the mark. Every other failure leaves it `UNSPECIFIED`. The value is additive: an older Worker never sends it, and an older API reads it as `UNSPECIFIED`, so the Worker's refusal records the condition only once both run this version. |
| `PORT_CONFLICT` | A `StartServer`, or a `RestartServer`'s relaunch, could not publish a host port already in use (the container driver classifies it from the Docker daemon's error message). |
| `IMAGE_MISSING` | A `StartServer`, or a `RestartServer`'s relaunch, could not find or pull the server's container image (the container driver classifies it from the Docker daemon's error message). |
| `COMMAND_DROPPED` | A `ServerCommand` was written to RCON and the game server closed the connection (EOF or reset) before a single response byte arrived. Vanilla does that, without running the command, to a packet that did not arrive in one read, which is what a command near the length limit meets on a path that splits it (Section 3.1). A server that ran the command and then crashed before answering looks the same on the wire, so **whether the command ran is uncertain**: the user checks the console output and the server's state before retrying. A reply cut short — some response bytes arrived, then the connection ended — is not this code but `INTERNAL`, since the server was answering. It is kept apart from `INTERNAL` — RCON could not be opened or authenticated, the round trip timed out, or the reply was cut short — so the user can tell a dropped command from a server that cannot be reached. The API answers it `409 command_dropped`. |
| `SERVER_PROPERTIES_UNREADABLE` | The server's `server.properties` cannot be read as it is: it is not a regular file (a symbolic link, a FIFO, socket, device or directory — something the server's own code can put at the name) or it is larger than the Worker's 4 MiB read cap ([`SECURITY.md`](SECURITY.md) Section 6). Every command that needs the file answers it: a `StartServer` and a `RestartServer`'s relaunch (the Worker reads the file to apply the launch's seed, or, for a launch without one, the driver reads it for the ports it publishes; nothing is written and no container is created), a `ServerCommand` (RCON's password is in it, so nothing is dialled) and a running `SnapshotTrigger` (it cannot quiesce the world over RCON, so it is refused rather than packed live). A `TunnelDial` never reads the file: it dials the game port the server's container was published with (issue #4513). The message names the refusal and the file's path on the Worker but never its content; the API keeps it log-only and answers `409 server_properties_unreadable`. A graceful `StopServer` is **not** refused: its pre-stop save-off/save-all flush cannot open RCON, so the Worker logs one `WARN` saying the final save-all was skipped and the driver falls back to its stop signal: SIGTERM, then SIGKILL once the world has gone the 30 s idle window unwritten or the stop's 360 s cap has passed ([`CONFIGURATION.md`](CONFIGURATION.md) Section 6.3). **No save is guaranteed then**: the server's own shutdown save normally completes inside that wait, but a server killed after the idle window or at the cap is left with a partial save (issue #3436). The stop answers success and the skipped flush is not reported to the API. |
| `EXPIRED` | The command's `expires_after` ran out before it started (Section 5, "Expiry"), so the Worker **did not apply it**. It was still waiting behind an earlier command for the same server or for a slot of the concurrency cap, and the API had stopped waiting for it or was within about a second of doing so. The session layer answers it before the command reaches the instancemanager, so it is the same for every kind the API stamps an expiry on. Unlike `BUSY`, nothing is wrong with the server's state; the command only waited too long. Most `EXPIRED` answers arrive after the dispatch timed out and are dropped, except one to a server's latest stop, which counts as that stop's refusal (Section 5). One that arrives in time is a refusal: a user start keeps the Worker, whether the start or its hydrate expired (Section 5), and an expired stop keeps its intent. An expired start or hydrate sent by the reconciler does not count toward its backoff. The API answers it `409 command_expired`, so a client can say the command was not run and can be retried; the file routes keep their catch-all `409 command_failed`. |
| `UNAVAILABLE` | The Worker could not apply the command because its execution backend did not cooperate, and **no other command holds the id**. A `StartServer`, or a `RestartServer`'s relaunch, answers it when the Docker daemon did not answer a container create or start within its bound, did not list the server's containers within the quiescence window, or when the driver could not remove a container a failed start of the server left behind, or found one of the server's containers still running. The launch asks before its region check, as the hydrate does (issue #3204). A `HydrateTrigger`, a stopped-id `SnapshotTrigger` and a `StopServer` that finds no tracked instance answer it when the driver cannot rule out such a container running against the working set. The hydrate, a stop's final snapshot (`final`, Section 5) and that stop first try to end the ones it recorded; a periodic or on-demand snapshot ends nothing. So a stop answered `SERVER_NOT_FOUND` says no container of the server may run there, and the API releases the server only on that answer (issue #3923); a stop answered `UNAVAILABLE` keeps the server assigned, and the reconciler sends the stop again while the server reads neither `stopped` nor `crashed`. The server records the refusal its final snapshot would draw (`final_snapshot_refusal` `unavailable`, Section 5), so a holder of `server:stop` may release it without the snapshot: a server that reads `unknown` is sent the stop again, never the snapshot (issue #4596). The command did not complete successfully: a start the bound cut short may still have run its container, which the driver then removes or records as a leftover for the server's next start, but no instance is tracked. It is distinct from `DRIVER_UNAVAILABLE`, which says the driver is not offered at all, and from `BUSY`: `BUSY` clears once the command holding the id settles, while this needs the daemon or the leftover to recover, which nothing promises. So the reconciler counts an `UNAVAILABLE` start, hydrate or final snapshot toward its backoff, and does not re-send it every tick. A user start keeps that Worker, whether the start or its hydrate was refused: a container may still be running (Section 5). A stop's final snapshot refused this way keeps the Worker too, and the stop answers as that note in Section 5 says, not `503`. The API answers it `503 worker_unavailable`, the reason a Worker that did not answer at all gets: a transient condition the client retries. Unlike that case, a lifecycle route adds no `worker_state` member to it ([`AUTH_API.md`](AUTH_API.md) Section 2), since the Worker is connected and answered. |
| `WORKING_SET_TORN` | A `StartServer`, a `RestartServer`'s relaunch or a `HydrateTrigger` was refused because the server's working set on this Worker is **torn** (issue #3204): a region check of the set at rest found a corrupt region file, now or earlier (the verdict file records an earlier one, Section 4.1). The set may hold the only copy of the world, so the Worker neither boots it nor replaces it, and writes nothing to it but the verdict. No retry on this Worker succeeds until an operator has recovered the world ([`STORAGE.md`](STORAGE.md) Section 4.7). The API answers a start or a restart `409 working_set_torn`, and a user start is compensated back to stopped. The API also marks the server held on this Worker (`working_set_torn_worker_id`, [`DATABASE.md`](DATABASE.md) Section 7): it then sends no start of the server to any Worker, the reconciler's included, until a platform administrator clears the mark. An older API reads the code as `INTERNAL`, so the API and the Worker deploy together. |
| `INTERNAL` | An unclassified failure applying the command. |

A registration refusal is reported differently, since it predates any command:
there is no `CommandResult` to carry it, and no refusal ack either. The API
aborts the `Session` stream with a terminal gRPC status — `UNAUTHENTICATED`,
`FAILED_PRECONDITION`, or `INVALID_ARGUMENT` — which the Worker classifies as
terminal instead of reconnecting (Section 4.1).

### 7.1 Command-error contract (binding)

Which code the Worker emits for a given command kind and instance precondition
is pinned, as data, by
[`proto/contract/command_error_contract.json`](../../proto/contract/command_error_contract.json)
— the single source of truth shared across both languages. The table above
classifies the codes; the JSON binds the exact `(kind, precondition) -> code`
rows.

The table is **exhaustive over Worker emissions**, not over API match sites:
it declares every kind `Manager.Handle` dispatches and every
precondition the rows key on, and carries one row for each cell of that matrix.
One precondition is met before `Manager.Handle`: `command_expired`. A command
whose `expires_after` ran out is answered `EXPIRED` by the session layer
(`worker/internal/domain/session/session.go`), whatever the server's state.
A cell whose precondition determines no emission for that kind carries the code
`unaffected` plus a `why` saying how we know, so an absent row always means
*forgotten* — never *not applicable*. Every row with a real error code also
states how the API treats it: the sites that match it, the catch-all
`command_failed`, or `fire_and_forget` for a kind whose result the API never
awaits.

A refusal the API tells apart by its **message text** rather than by its code
alone carries that text in the table too, in a `messages` section: the emitting
Worker function, the phrase the API matches, and the Worker literal verbatim,
referenced from the `message` key of every row whose cell emits it. The
working-set-absent refusal of the `SERVER_NOT_FOUND` row above is the only
such match today, and until it was declared here the API's phrase and the
fixtures feeding it were hand copies of a Go literal nothing checked — a
Worker-side reword dropped the match with both suites green.

Table-driven tests hold both sides to it:

- the Worker test
  (`worker/internal/application/instancemanager/contract_test.go`) drives the
  instancemanager into each precondition and asserts the emitted code equals the
  table, so a code change without a table update fails the Worker suite. The
  `command_expired` rows are driven through a real session lane instead, by
  `worker/internal/domain/session/contract_test.go`;
- the same file checks the table against the *matrix* and against `Handle`'s
  switch, so a precondition or a command kind with no row fails there too — the
  gap that would otherwise let a Worker emission stay unrecorded while both suites
  are green;
- the API test (`api/tests/servers/test_command_error_contract.py`) derives its
  expectations from the rows' API column: the sites the table declares must be
  exactly the matches an `ast` scan finds under
  `api/src/mc_server_dashboard_api/servers/application/` and the HTTP edge
  `servers/api/`. A match is a `CommandStatus` reference or a read of a reason
  constant such as `WORKER_BUSY_REASON`, which is how the reconciler matches a
  busy start and the backup and lifecycle routes a `worker_unavailable` refusal.
  So an API match on a code the Worker never produces has no row to live on,
  and a site added or removed in source fails the API suite. The scan sees a
  reason only as a read of its constant by plain name: a literal, an attribute
  access or an aliased import goes unseen, so a match site must read the
  constant;
- for the declared messages, the Worker test also asserts the driven emission is
  the text the row's `message` names (and that no declared message goes
  undriven), while the API test pins the discriminator constant to the declared
  `phrase` and the fixtures feeding it read the declared text. A reworded
  refusal is therefore red on the Worker side until the table follows, and red
  on the API side until the discriminator does.

Add a new convergence match or change a Worker emission only together with the
table; the asymmetry is intentional — drift on either side fails that side's CI.

### 7.2 File-access reason

`FILE_ACCESS_DENIED` is an umbrella for several conditions, only one of which is a
path-syntax problem. The Worker carries which one in `CommandError.file_access_reason`
(a `FileAccessReason` enum) so the API surfaces an honest HTTP reason instead of
collapsing every file denial into a misleading `invalid_path`. The field is
additive: `UNSPECIFIED` is the proto3 default, so a Worker that never sets
it — and a genuine path denial — both map to `invalid_path`.

| `file_access_reason` | Worker condition (read / edit / list) | API result |
|---|---|---|
| `UNSPECIFIED` | A traversal-unsafe path (absolute, `..`), an unrefined resolution denial, an edit whose path is deeper than 128 directories or longer than 847 bytes, which the next snapshot could not pack (the files API refuses such a path before it dispatches), or a read whose path is neither a regular file nor a directory (a FIFO, socket or device, which is refused unread). | 422 `invalid_path` |
| `IS_A_DIRECTORY` | A read or edit whose path is a directory. | 422 `is_a_directory` |
| `NOT_A_DIRECTORY` | A list whose path is a regular file. | 422 `not_a_directory` |
| `SYMLINK_REFUSED` | A refused final/intermediate-component symlink (the FR-FILE-4 escape-vector defence). | 422 `symlink_refused` |
| `PAYLOAD_TOO_LARGE` | A read result or an edit payload past the control-plane file cap. | 413 `file_too_large` |

The reason refines only `FILE_ACCESS_DENIED`; it is `UNSPECIFIED` for every other
code. The HTTP mapping lives at the file routes
(`api/src/mc_server_dashboard_api/servers/api/files.py`). A `StartServer` or a
`RestartServer`'s relaunch whose `edits_before_launch` write is refused
`IS_A_DIRECTORY` (Section 5) answers `409 launch_file_is_a_directory` instead
(issue #3299): a directory is at the name of a player-group file, and the user
deletes it while the server is stopped. Every other refusal of a launch's edit
answers `409 command_failed`. A start that meets that directory in the stored
files, as it regenerates the file before the launch, answers the same 409
(issue #4608; [`DATABASE.md`](DATABASE.md) Section 7, "Player groups").

---

## 8. Requirement mapping

| Requirement | Where in the contract |
|---|---|
| REQUIREMENTS.md Section 5.1 (one Worker-initiated bidi stream) | `WorkerService.Session`; `Register` is the first Worker message (Section 2, Section 4.1) |
| FR-WRK-1 (register + advertise capabilities) | `Register`, `WorkerCapabilities`, `HostResources` (Section 4.1) |
| FR-WRK-2 (liveness via heartbeat) | `Event{Heartbeat}`, `RegisterAck.heartbeat_interval` (Section 4.3) |
| FR-WRK-3 (greedy placement input) | `WorkerCapabilities.drivers` / `max_servers` / `resources` |
| FR-WRK-4 (replaceable Worker; reconnect) | Stateless reconnect + re-register (Section 4.4) |
| FR-SRV-2 (start/stop/restart) | `StartServer`, `StopServer`, `RestartServer` (Section 5) |
| FR-SRV-4 (observed runtime state) | `StatusChange`, `ServerState` (Section 6) |
| FR-SRV-5 (RCON/server command forwarding) | `ServerCommand` → `command_output` (Section 5) |
| FR-DATA-4 / FR-DATA-7 (hydrate/snapshot triggers) | `HydrateTrigger`, `SnapshotTrigger` (triggers only; Section 5) |
| REQUIREMENTS.md Section 6.9 / ARCHITECTURE.md Section 7.2 (running-server file access) | `ReadFile`, `EditFile`, `ListFiles` (Section 5) |
| FR-MON-1..3 (status/log/metrics) | `StatusChange`, `LogLine`, `Metrics` (Section 6) |
| FR-EXE-5 (Worker picks Java runtime) | `StartServer.minecraft_version`; no Java field from the API (Section 5) |
| NFR-OBS-1 (correlation IDs, error reporting) | `command_id`, `CommandError` (Section 3, Section 7); each side logs its own id |

---

## 9. Related documents

| Doc | Covers |
|---|---|
| [`../REQUIREMENTS.md`](../REQUIREMENTS.md) | What v2 must do; the source of truth for scope. |
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | The two planes (Section 4), the `ControlPlane`/`APIClient` Ports (Section 5), and file-access-on-control-plane (Section 7.2). |
| [`CONFIGURATION.md`](CONFIGURATION.md) | Control-channel ports, TLS material, and the heartbeat-timeout key (CONFIGURATION.md Sections 5.1 and 6.1). |
| [`../../proto/README.md`](../../proto/README.md) | The buf module: install, lint, and conventions. The binding `.proto` contract lives there. |
