# Architecture

> Status: **Design** · Audience: contributors across the monorepo
>
> This document defines the v2 architecture: the Hexagonal (Ports & Adapters)
> layering, the monorepo module boundaries, the catalog of domain Ports, the
> design decisions for the architecture-level items
> [`REQUIREMENTS.md`](../REQUIREMENTS.md) Section 9.1 delegates here, and the API
> framework stack. It refines, but does not contradict, the requirements; where
> the two disagree, the requirements win and this document is wrong.

## Table of Contents

1. [Goals & posture](#1-goals--posture)
2. [Hexagonal layering](#2-hexagonal-layering)
3. [Monorepo module boundaries](#3-monorepo-module-boundaries)
4. [Two planes between API and Worker](#4-two-planes-between-api-and-worker)
5. [Domain Ports catalog](#5-domain-ports-catalog)
6. [Naming conventions](#6-naming-conventions)
7. [Architecture decisions](#7-architecture-decisions)
8. [Related documents](#8-related-documents)

---

## 1. Goals & posture

The system is three cooperating services in one repository:

- **`api/`** (Python) — the authoritative service. Owns identity, Communities,
  authorization, the server lifecycle records, the pluggable `Storage`, the
  Worker registry, and both ends of the API↔Worker channel.
- **`worker/`** (Go) — a stateless, replaceable agent that actually runs
  Minecraft via a pluggable `ExecutionDriver`. Holds no authoritative data.
- **`relay/`** (Go) — the optional game-ingress relay: players join through
  it, and it reaches a Worker over a tunnel the Worker dials
  ([`RELAY.md`](RELAY.md)). Holds no persistent state.
- **`proto/`** (buf) — the shared protobuf/gRPC contract for the control plane,
  consumed by both sides.

Target scale is small (REQUIREMENTS.md NFR-SCALE-1): a few dozen Communities,
tens of concurrent servers, a single API instance. The architecture is biased
toward **simplicity first**, while keeping each external technology behind a
**Port** so the implementation can be replaced without touching business
logic (NFR-PORT-1). Small scale is allowed to show up in the *implementation* of
a Port, never in the *shape* of the Port (REQUIREMENTS.md Section 1.1).

---

## 2. Hexagonal layering

Both services follow Hexagonal (Ports & Adapters): a pure domain core, use cases
that depend only on domain Ports, adapters that implement those Ports, and
wiring assembled at the edge. The layering rules below apply independently
inside each of `api/` and `worker/`.

### 2.1 Layers

```
  ┌──────────────────────────────────────────────────────────────┐
  │  edge / wiring                                                 │
  │  HTTP routers (api) · gRPC handlers · process main · DI setup  │
  │  the ONLY place adapters are bound to Ports                    │
  └───────────────┬──────────────────────────────┬────────────────┘
                  │ depends on                    │ binds
                  ▼                               ▼
  ┌───────────────────────────────┐   ┌────────────────────────────┐
  │  application (use cases)       │   │  adapters                  │
  │  one verb per use case;        │   │  concrete tech behind a    │
  │  receives Ports as args        │   │  Port (DB, gRPC, FS, …)    │
  └───────────────┬───────────────┘   └──────────────┬─────────────┘
                  │ depends on                        │ implements
                  ▼                                   ▼
  ┌──────────────────────────────────────────────────────────────┐
  │  domain (pure core)                                            │
  │  entities · value objects · domain errors · Port interfaces    │
  │  no framework, no I/O, no external library                     │
  └──────────────────────────────────────────────────────────────┘
```

| Layer | May contain / depend on | Must not |
|---|---|---|
| `domain` | entities, value objects, domain errors, Port interfaces, pure functions; the standard library, and in `api/` also the shared helpers (Section 2.2) | import any framework, driver, HTTP/gRPC client, or other layer |
| `application` | use cases that depend on no layer but `domain` (Ports + types), and on the shared helpers (Section 2.2): in `worker/`, `internal/nofollow` and `internal/javaproperties` | import `adapters`, the edge, or any framework |
| `adapters` | concrete implementations of `domain` Ports; any framework/library | be imported by `domain` or `application` |
| edge (`api` routers, gRPC handlers, `main`) | `application`, and `adapters` **in the wiring** (below) | put business logic in routers/handlers |

The wiring is `cmd/worker/main.go` in `worker/`. In `api/` it is `app.py` and
`dependencies.py`, and the admin commands `integrity_sweep_cli.py` and
`store_claim_cli.py`, which wire their own adapters. Five other `api/` edge
modules import an adapter module for a helper, not to bind a Port: the routers
`servers/api/files.py` and `dataplane/api/transfers.py` (Storage's
`escape_key_name`) and `core/api/metrics.py` (the Prometheus registry's
`render` and `refresh_scrape_gauges`), and `middleware.py` (`resolve_scheme`)
and `http_problem.py` (`is_transient_database_error`). No import contract keeps
`adapters` out of the edge ([`../dev/DEVELOPMENT.md`](../dev/DEVELOPMENT.md)
Section 5).

### 2.2 Dependency direction

```
   edge  →  application  →  domain  ←  adapters
```

The arrow always points inward to `domain`. `domain` depends on no other layer;
`application` depends on no layer but `domain`; `adapters` depend
on `domain` (for the Port interfaces they implement) and on external libraries;
the edge depends on `application` and binds concrete adapters to Ports in one
place. Dependency inversion is the mechanism: a use case receives the Ports it
needs as constructor/struct arguments and never instantiates a concrete adapter
itself.

Each service also has shared helpers: packages outside the layers that some
layers import.

- In `worker/`: `internal/nofollow` and `internal/javaproperties`.
  `application` and `adapters` import them; `domain` does not.
- In `api/`: the root-level modules `archive_member`, `gc_pass`, `member_name`,
  `name_characters` and `rfc3339` of `mc_server_dashboard_api`. `domain` and
  `application` import them. The storage context's `domain` also imports
  `storage/integrity/`, a package of that context outside the quadrants.

Import-direction contracts in CI check part of these rules (import-linter on
the Python side, golangci-lint's `depguard` on the Go side). What each checks,
and how to run it locally, is in
[`../dev/DEVELOPMENT.md`](../dev/DEVELOPMENT.md) Section 5.

### 2.3 Why this applies to both services

`api/` is the obvious Hexagonal target (persistence, auth, transport are all
swappable technologies). `worker/` benefits equally: its domain core is "the
desired/observed lifecycle of a local server instance", its key Port is
`ExecutionDriver`, whose only shipped adapter is the container driver.
Keeping the Worker Hexagonal means a Kubernetes driver
(REQUIREMENTS.md FR-EXE-4) could drop in without touching Worker business logic,
and lets the Worker's lifecycle logic be unit-tested with a fake driver
(NFR-TEST-1).

### 2.4 How `relay/` applies it

`relay/` follows the same direction with a flatter core. `cmd/relay` is the edge
and the only place adapters are bound. `internal/adapters/` holds the adapters
(`apiclient`, the `RelayService` gRPC client; `config`). Every other package
under `internal/` is core: it declares the interfaces it needs and never imports
an adapter.

`internal/domain/` is the pure part of that core, standard library only, like
the Worker's `internal/domain/`. Its one package, `ingress`, owns the values the
core and `apiclient` exchange: the join `Intent`, the API's `ResolveResult` and
its `Decision`, and the `SessionStart` / `SessionEnd` events with their `Source`.
`apiclient` maps them to and from the generated `relay.v1` messages. An adapter
may import `domain` and the generated stubs, but no other core package.
`relay/.golangci.yml` enforces this with depguard.

---

## 3. Monorepo module boundaries

```
repo/
├── proto/        # buf: protobuf + gRPC control-plane contract (shared)
├── api/          # Python: authoritative service (Hexagonal, per-domain)
├── worker/       # Go: stateless execution agent (Hexagonal)
├── relay/        # Go: game-ingress relay (RELAY.md)
└── webui/        # TypeScript: browser UI (build-time component)
```

### 3.1 What lives where

| Module | Language / tool | Owns |
|---|---|---|
| `proto/` | buf (protobuf) | the typed control-plane contract: the bidi-stream service, command and event messages, capability advertisement. No logic. |
| `api/` | Python | identity & auth, Communities/membership, authorization, server lifecycle records, the `Storage` Port + adapters, Worker registry & placement, both planes' API-side ends, audit, version/JAR resolution. The authoritative state. Also serves `RelayService` on the same gRPC listener (RELAY.md Section 6). |
| `worker/` | Go | the gRPC stream client to the API, the `ExecutionDriver` Port + container adapter, local scratch working-dir management, Java-runtime selection, hydrate/snapshot transfer client, RCON, log/metric/heartbeat emission. No authoritative state. |
| `relay/` | Go | the game-ingress relay: public Minecraft listener, Worker dial-back tunnel, Bedrock (QUIC) tunnel, session tracking. Connects to the API via `RelayService` gRPC (RELAY.md). |
| `webui/` | TypeScript (React) | browser UI. Build-time component served as static assets by `api/`; no independent runtime process. |

### 3.2 Dependency direction between modules

```
   api/ ──generates server-side stubs──▶ proto/ ◀──generates client stubs── worker/
                                           ▲
                                           └──generates client stubs── relay/
        (shared contract; no direct code dependency between api/, worker/ and relay/)
```

- `api/`, `worker/` and `relay/` **all depend on `proto/`** for generated types
  and service stubs. `proto/` depends on none of them.
- `api/` and `worker/` have **no direct code dependency on each other**. Every
  interaction crosses the wire and is described entirely by `proto/` (control
  plane) or the API-terminated HTTP data-plane endpoint (Section 4).
- Because the contract is shared, a control-plane change is a single change set
  that updates `proto/`, `api/`, and `worker/` together; never merge a contract
  change that leaves one side uncompiled or unimplemented
  ([`../dev/CONTRIBUTING.md`](../dev/CONTRIBUTING.md) Section 5).

### 3.3 Authority direction at runtime

The API is authoritative; the Worker is subordinate. The API holds **desired
state** and issues commands; the Worker reports **observed state** and never
makes authoritative decisions (REQUIREMENTS.md FR-SRV-3, FR-SRV-4). A Worker can
be replaced at any time with no data loss beyond the snapshot RPO
(REQUIREMENTS.md FR-WRK-4, NFR-AVAIL-1).

---

## 4. Two planes between API and Worker

Both planes are **API-terminated** (REQUIREMENTS.md Section 5.2).

- **Control plane** — a Worker-initiated, persistent **gRPC bidirectional
  stream** (REQUIREMENTS.md Section 5.1). One stream multiplexes API→Worker
  commands (start/stop/restart, RCON, hydrate/snapshot triggers, file-access
  requests — see Section 7.2) and Worker→API events (status, log lines, metrics,
  heartbeat). The typed contract lives in `proto/`; concrete messages are
  defined in CONTROL_PLANE.md, not here.
- **Data plane** — bulk hydrate/snapshot transfer over an **API-terminated HTTP
  endpoint**, kept off the control stream so large transfers never block command
  traffic. The Worker is storage-backend-agnostic and talks only to the API; the
  API is the sole component that touches the pluggable `Storage`
  (REQUIREMENTS.md FR-DATA-3). Snapshot atomicity (FR-DATA-6) is specified in
  STORAGE.md Section 4, not here.

The control plane is a Port on the API side (`ControlPlane`, Section 5) and a
client on the Worker side; this keeps the API's business logic independent of
gRPC.

---

## 5. Domain Ports catalog

Every external technology sits behind a Port (NFR-PORT-1). The table lists the
Ports implied by REQUIREMENTS.md, the side that **defines and depends on** each
Port, and the adapter(s). "Side" is where the Port's *interface* lives; an
adapter on the other side of the wire may fulfil it (e.g. the API's
`ControlPlane` reaches Worker behaviour by sending commands over the stream).

### 5.1 API-side Ports

| Port | Purpose (req. ref) | Adapter(s) |
|---|---|---|
| `Storage` | Authoritative world/JAR/backup store; hydrate/snapshot source of truth (FR-DATA-1, FR-DATA-2) | fs / remote-fs / object, config-selected. Contract in STORAGE.md Section 3 |
| `PermissionChecker` | `can(user, operation, resource)` decision (FR-AUTHZ-1, NFR-SEC-2) | role + resource-grant evaluator |
| `TokenService` | Issue/verify short-lived access & long-lived refresh tokens (FR-AUTH-2), plus resource-scoped download grants for URLs a browser must authenticate without a header and the longer-lived download cookies a redemption exchanges them for (AUTH_API.md Section 3) | JWT-or-equivalent adapter |
| `PasswordHasher` | Hash/verify passwords with per-user salt (FR-AUTH-3) | bcrypt/argon2 adapter |
| `LoginAttemptStore` | Brute-force/lockout runtime state: record attempts, count per-username/per-IP failures over sliding windows, hold the per-account lockout + back-off (FR-AUTH-4). Decision in SECURITY.md Section 3 | DB-backed adapter (`login_attempt` + `account_lockout` tables) |
| `LoginFailureDelay` | Artificial per-failure delay so the failure-timing signal is flat (FR-AUTH-4, SECURITY.md Section 2 step 5) | fixed-delay adapter over `Sleeper` |
| `Sleeper` | Non-blocking awaitable pause the failure delay is built on (FR-AUTH-4) | `asyncio.sleep` adapter |
| `ControlPlane` | Send commands to a Worker, receive its events; track liveness (FR-SRV-5, FR-WRK-2, REQUIREMENTS.md Section 6.13) | gRPC bidi-stream server (`proto/`) |
| `WorkerRegistry` | Connected Workers, capabilities, liveness, placement input (FR-WRK-1, FR-WRK-2, FR-WRK-3) | in-memory registry fed by the stream |
| `WorkerDrainStore` | Durable drain intent: which Worker ids are drained, seeded into `WorkerRegistry` at startup so drain survives an API restart (FR-WRK-5) | DB-backed adapter (`worker_drain` table) |
| `AssignedServerStopper` | Mark every server a drained Worker holds `desired=stopped`; the reconciler then drives the stops (FR-WRK-5) | servers-backed adapter over the servers stop use case |
| `ServerStateSink` | Write control-plane observations (status reports, Worker disconnect/re-register) back into server state (FR-SRV-4, FR-WRK-4) | servers-backed adapter |
| `LateSnapshotResultSink` | Release a stop's held assignment when a timed-out final snapshot's result arrives late, or keep it held when that result is a `BUSY` / `UNAVAILABLE` refusal (FR-DATA-4) | servers-backed adapter |
| `LateStopResultSink` | Record an `EXPIRED` answer that arrives after a server's latest stop dispatch timed out as that stop's refusal, so the reconciler replays it on the short grace (FR-SRV-2) | servers-backed adapter over the stop-refusal journal |
| `ServerRouteResolver` | Resolve a relay join's slug to the server's routing facts (RELAY.md Sections 4 and 6) | servers-backed adapter |
| `SessionSink` | Persist relay-reported game sessions (RELAY.md Sections 6 and 8) | servers-backed adapter (`game_session` table) |
| `VersionCatalog` / JAR source | List MC versions/types, resolve & fetch the JAR (FR-VER-1, FR-VER-2) | external-manifest client with retry + cache fallback |
| `PlayerDirectory` | Find the Java Edition account that has a username, for a player group's add-player form (REQUIREMENTS.md Section 2.1, issue #4984) | Mojang profile-lookup client, no cache |
| `RealTimeEvents` | Relay status/log/metric events to subscribed clients (FR-MON-1, FR-MON-2, FR-MON-4) | WebSocket publisher |
| `AuditWriter` | Fire-after-commit, must-not-raise audit recording (FR-AUD-1, FR-AUD-2) | DB-backed writer |
| repositories (`<Entity>Repository`) + `UnitOfWork` | Persist core entities (REQUIREMENTS.md Appendix B) transactionally | DB adapter. Model in DATABASE.md |
| `Clock` | Time, for tokens/schedules/snapshots | system-clock adapter |

`Storage`, `RealTimeEvents`, the JAR source, persistence, and `ControlPlane`
have their own design docs (Section 8); only their *interface placement* is fixed
here.

### 5.2 Worker-side Ports

| Port | Purpose (req. ref) | Adapter(s) |
|---|---|---|
| `ExecutionDriver` | Realize logical start/stop/restart for a backend (FR-EXE-1, FR-EXE-2, FR-EXE-4) | container (Docker) driver |
| Java-major selection (FR-EXE-5) | Pick the Java major a server's MC version needs | container `ImageSelector` resolves the major to a `driver.container.images` base image (version-to-Java table in Section 7.3) |
| `WorkingDir` | Manage the local scratch working set per server; path-traversal-safe file access (FR-DATA-4, FR-FILE-4) | local-filesystem adapter |
| `DataTransfer` | Pull (hydrate) / push (snapshot) the working set via the API HTTP data-plane (FR-DATA-3, FR-DATA-4) | HTTP client to the API |
| Region check (`regioncheck.Checker`) | Structurally validate a working set's `.mca` region files before a snapshot packs it and before the boot scan advertises a held generation (FR-DATA-4) | `regionfsck` adapter |
| `ServerControl` (RCON) | `save-all`, commands, graceful stop on the running process (FR-SRV-5, REQUIREMENTS.md Section 6.9) | RCON client |
| `APIClient` (control-plane) | Maintain the bidi stream; emit events; accept commands | gRPC stream client (`proto/`) |

A graceful stop through `ExecutionDriver` first flushes the world through
`ServerControl` (`save-off`, `save-all`, then a wait for the region files to
settle). If the flush succeeds, the Worker kills the container at once, since the
world is already on disk. Otherwise it sends the in-band `stop` and falls back
to SIGTERM, then SIGKILL. Each of these steps waits while the server's world
files keep being written, and escalates after an idle window or
at a hard cap (issue #3436). Since the Worker, not Docker, now sends the final
SIGKILL, a Worker that shuts down mid-stop first hands each stop in flight back
to the Docker daemon as `docker stop` with the grace it had left (the driver's
`StopHandOff`), so the kill still lands after the Worker exits. Each kill has
one owner: once a stop is handed off, the Worker never signals it again and only
waits for the exit, and a hand-off that comes after the Worker has committed to
its own kill matches it with a daemon kill rather than a SIGTERM. A `StopServer`
round trip is at most 550 s, inside the API's 600 s stop budget and the Worker's
600 s shutdown grace in `compose.yaml` (values, the derivation and the test that
pins them in [`CONFIGURATION.md`](CONFIGURATION.md) Section 6.3).

A start the Docker daemon did not answer may leave its container running where
no instance tracks it. Before the Worker touches the working set of a server it
tracks no instance of (a hydrate, a stopped server's snapshot, the reclaim of a
deleted server's scratch), it asks the driver's `LeftoverGuard` whether such a
container may be running (issue #3672). While one may, the hydrate and the
snapshot are refused as unavailable (`UNAVAILABLE`, issue #3678; the
reconciler backs off a start, hydrate or final snapshot it sent that answered so) and the
reclaim keeps the scratch. The hydrate, a stop's final snapshot and the
reclaim first have the driver end the containers it recorded, as the server's
next start would; a periodic or on-demand snapshot ends nothing (issue #4053).

The Worker side deliberately has **no `Storage` Port**: it never sees the
authoritative backend (FR-DATA-3). It reaches authoritative data only through
`DataTransfer` to the API.

---

## 6. Naming conventions

The conventions of REQUIREMENTS.md Section 8, made concrete. On the Python
(`api/`) side these are binding; the Go (`worker/`) side adopts the spirit
(idiomatic Go names) but keeps the same Port/adapter/permission concepts.

| Item | Convention | Example |
|---|---|---|
| Port (interface) | `<Noun>`, no `I`/`Abstract` prefix | `Storage`, `PermissionChecker`, `Clock` |
| Adapter | `<Tech><Port>` | `ObjectStorage`, `JwtTokenService`, `DockerExecutionDriver` |
| Use case | present-tense verb, no suffix | `CreateServer`, `RestoreBackup` |
| Permission code | `<resource>:<action>` | `server:start`, `backup:restore` |
| Request schema (api) | `<UseCase>Request` | `CreateServerRequest` |
| Response schema (api) | `<Entity>Response` | `ServerResponse` |

The per-domain directory layout inside `api/` (a `domain/ application/ adapters/
api/` quadrant per bounded context) is detailed in
[`../dev/DEVELOPMENT.md`](../dev/DEVELOPMENT.md) Section 4. The wiring is in the
modules Section 2.1 names.

---

## 7. Architecture decisions

Sections 7.1–7.3 settle the architecture-level items REQUIREMENTS.md Section
9.1 delegates to this document. Section 7.4 records the API framework stack,
an edge/adapter choice that the requirements do not delegate. Each records the
decision, the alternatives considered, and the rationale; none changes the
requirements.

### 7.1 Execution backend is fixed for a server's lifetime (FR-EXE-3)

**Decision.** Container is the only backend (FR-EXE-2) and it is **fixed for a
server's lifetime** (FR-EXE-3). The backend is not a per-server attribute: it is
not a create parameter (FR-SRV-1) and is not recorded on the `Server` entity
(REQUIREMENTS.md Appendix B). The API supplies the container driver as a
constant when it places and commands a server. Changing backend means deleting
and recreating the server (its world data can be carried over via backup/restore
through `Storage`).

**Alternatives considered.**
1. *Mutable backend via a config edit* — allow switching on a stopped server.
2. *Mutable via internal relocation* — snapshot under the old backend, hydrate
   under the new one, reusing the FR-WRK-6 relocation machinery.

**Rationale.** With a single backend, a per-server backend field would record a
value that never varies, while a mutable one would add a state-transition class
and the edge cases of a server caught mid-switch — for a use case (alternative
1/2) that is rare at this scale and achievable via recreate. The required
`ExecutionDriver` filters placement candidates by Worker capability (FR-WRK-3),
but the API asks for the constant `container` rather than reading a per-server
value. The cost is that this is a structural limit, not a policy: a second
backend would require introducing the field — a schema change, plus its create
and placement paths — before the mutability question (REQUIREMENTS.md Section
9.1) arises. The `ExecutionDriver` abstraction itself stays pluggable
Worker-side (FR-EXE-1, FR-EXE-4), so that cost falls on the API's data model
alone.

### 7.2 Worker-side file access rides the control plane (REQUIREMENTS.md Section 6.9)

**Decision.** Read-through reads and live edits of a **running** server's files
(REQUIREMENTS.md Section 6.9) are performed by the API issuing **file-access
commands over the existing gRPC control plane** to the owning Worker, which acts
on its live local working set and returns the result. There is **no separate
inbound file service on the Worker**. The concrete request/response message
shapes are defined in CONTROL_PLANE.md Section 5 (`proto/`); only the
architectural shape is fixed here.

**Alternatives considered.**
1. *Direct API→Worker file HTTP/RPC endpoint* — a second inbound surface on the
   Worker.
2. *Route file reads through the data plane* (treat each read as a mini-hydrate).

**Rationale.** Workers are Worker-initiated with **no inbound exposure**
(REQUIREMENTS.md Section 5.1); alternative 1 would break that and re-introduce
the inbound-port problem the connection model exists to avoid. The control plane
multiplexes per-server commands to the owning Worker and carries small,
latency-sensitive messages — exactly the profile of a file read/edit. The data
plane (alternative 2) is for bulk working-set transfer and is the wrong
granularity for editing a single `server.properties`. Bounds: file access is
interactive and small; bulk movement stays on the data plane. Path-traversal
protection is enforced on the Worker side as well as in the `Storage` adapter
(FR-FILE-4), realized by the Worker's `WorkingDir` Port (Section 5.2).

### 7.3 JAR source on the API, Java runtime on the Worker (REQUIREMENTS.md Section 6.12, FR-EXE-5)

**Decision.** Ownership splits along the API/Worker authority line:

- **Version listing and JAR retrieval are API-side.** The API owns the
  `VersionCatalog`/JAR-source Port: it lists supported versions/types, resolves
  the downloadable JAR via external manifests (with retry + cache fallback), and
  persists the JAR through `Storage` for reuse across servers (FR-VER-1,
  FR-VER-2, FR-VER-3). A listing answers from the cache while it is fresh and
  refreshes it in the background; resolving a JAR asks the source first. The JAR
  reaches a Worker as part of the normal hydrate
  (data plane) — the Worker never fetches JARs from the internet. The jars it
  runs can: a Paper jar downloads Minecraft's server jar, a Fabric launcher
  downloads that jar and Fabric Loader's libraries, and a Forge or NeoForge
  installer, which the Worker runs in an installer container at each start
  that finds no completed install by that installer recorded, or one that
  left nothing to launch, downloads the loader's libraries and Minecraft's
  server jar
  ([`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 6, "Forge servers
  install on first start").
- **Java runtime selection is Worker-side.** The Worker (its `ExecutionDriver`)
  chooses the correct Java major for the server's MC version at launch (FR-EXE-5):
  the container driver's `ImageSelector` resolves the major to a configured base
  image (`driver.container.images`). The API does not know which image or
  `java` a server runs. It holds the same version-to-Java table, pinned with the
  Worker's to `proto/contract/java_runtime.json`, and refuses a Paper plugin jar
  when the descriptor Paper reads for the server's version names a class compiled
  for a newer Java than every major the table lists for that version
  ([`../ui/WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 2.7).

**Alternatives considered.**
1. *Worker fetches JARs directly* — Worker talks to external sources.
2. *API dictates the Java runtime* — the API computes and sends a Java version.

**Rationale.** Alternative 1 contradicts the storage-agnostic, no-inbound,
replaceable Worker (FR-DATA-3) and would duplicate retry/cache logic per Worker;
centralizing JAR retrieval on the API gives one cache for the server JAR. It is
not the only egress for Minecraft's server jar: a Paper, Fabric, Forge or
NeoForge server downloads that jar itself (above).
Alternative 2 leaks a host detail (which Java versions are installed *on a
specific Worker*) into the authoritative service; the installed runtimes are a
property of the Worker host, so the choice belongs where that knowledge lives —
the Worker — consistent with REQUIREMENTS.md FR-EXE-5 ("this selection is the
driver's/Worker's concern, not the API's"). The Worker's version-to-Java mapping
(`javaruntime.MajorsFor`, pinned to `proto/contract/java_runtime.json`):

| Minecraft version | Java major |
|---|---|
| ≤ 1.7.9 | 7 |
| ≤ 1.16.5 | 8 (11 as fallback) |
| ≤ 1.17.1 | 16 |
| ≤ 1.20.4 | 17 |
| ≤ 1.21.11 | 21 |
| newer | 25 |

### 7.4 API framework stack: FastAPI + async SQLAlchemy + Alembic

**Decision.** The `api/` service is built on **FastAPI** (ASGI, served by
Uvicorn) with **async SQLAlchemy 2.x** over **asyncpg** as the persistence
adapter behind the `<Entity>Repository` / `UnitOfWork` Ports (Section 5.1), and
**Alembic** for schema migrations. Configuration is loaded with
**pydantic-settings** at the edge (CONFIGURATION.md Section 1).

**Alternatives considered.**
1. *Litestar / Starlette-only / Flask* instead of FastAPI.
2. *A non-SQLAlchemy data layer* (raw asyncpg, an async ORM such as Tortoise, or
   SQLModel) instead of async SQLAlchemy + Alembic.

**Rationale.** FastAPI gives request/response validation and OpenAPI for free,
and its dependency injection is a natural fit for binding Ports at the edge
(Section 2.1) — keeping routers thin. The alternatives in (1) are viable but
offer no advantage that justifies diverging from a stack the team knows;
simplicity-first favors the known quantity. For (2), async SQLAlchemy is the
mature async ORM with a first-class migration tool (Alembic) and the
session/transaction primitives the `UnitOfWork` Port needs; raw asyncpg would
re-implement that machinery, and the smaller async ORMs trade ecosystem
maturity for little gain.
asyncpg is the high-performance PostgreSQL driver SQLAlchemy's async engine
targets (DATABASE.md Section 1). All four sit *behind* Ports or at the edge, so
this is an adapter/edge choice that does not reach `domain` or `application`
(Section 2.2) and remains replaceable (NFR-PORT-1).

---

## 8. Related documents

This document links these and does not duplicate their content.

| Doc | Covers |
|---|---|
| [`../REQUIREMENTS.md`](../REQUIREMENTS.md) | What v2 must do; the source of truth for scope |
| [`DATABASE.md`](DATABASE.md) | Persistence model for the core entities |
| [`CONFIGURATION.md`](CONFIGURATION.md) | Runtime configuration & adapter selection |
| [`STORAGE.md`](STORAGE.md) | `Storage` adapter contracts & atomic snapshot publish |
| [`CONTROL_PLANE.md`](CONTROL_PLANE.md) | Concrete control-plane messages |
| [`RELAY.md`](RELAY.md) | Game-ingress relay design, tunnel protocol, session tracking |
| [`BEDROCK.md`](BEDROCK.md) | Bedrock Edition ingress via Geyser + relay |
| [`BEDROCK_TUNNEL.md`](BEDROCK_TUNNEL.md) | Bedrock (QUIC) tunnel protocol between relay and Worker |
