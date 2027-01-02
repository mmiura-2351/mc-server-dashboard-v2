# Configuration

> Status: **Implemented** · Audience: contributors and operators of `api/`,
> `worker/`, and `relay/`
>
> This document defines the **runtime configuration surface** of v2 and the
> **config-driven adapter selection** mechanism. It refines, but does not
> contradict, [`../REQUIREMENTS.md`](../REQUIREMENTS.md) and
> [`ARCHITECTURE.md`](ARCHITECTURE.md); where they disagree, the requirements
> win and this document is wrong.
>
> Scope is the *configuration contract* — which keys exist, what they select,
> and their defaults — not how configuration is loaded; the loaders fail fast
> on a bad config (Section 2).

## Table of Contents

1. [Principles](#1-principles)
2. [Sources and precedence](#2-sources-and-precedence)
3. [Secrets](#3-secrets)
4. [Config-driven adapter selection](#4-config-driven-adapter-selection)
5. [API configuration](#5-api-configuration)
6. [Worker configuration](#6-worker-configuration)
7. [Authentication hardening](#7-authentication-hardening)
8. [Snapshot cadence](#8-snapshot-cadence)
9. [Related documents](#9-related-documents)

Relay configuration has no section of its own: the relay binary's keys are
tabled in [`RELAY.md`](RELAY.md) Section 13, beside the design they configure.
Section 5.13 below covers the API-side `relay.*` keys that gate the feature.

---

## 1. Principles

- **Wiring at the edge.** Configuration is read **only** at the edge / wiring
  layer (ARCHITECTURE.md Section 2.1) — the process `main`, DI setup, and the
  routers/handlers. It selects and constructs adapters, then injects Ports into
  use cases. Domain and application layers never read configuration; they
  receive already-wired Ports (ARCHITECTURE.md Section 2.2).
- **Config-driven adapter selection.** Every swappable technology sits behind a
  Port (REQUIREMENTS.md NFR-PORT-1); which adapter fulfils a Port is a
  configuration choice, not a code change (REQUIREMENTS.md FR-DATA-2). See
  Section 4.
- **Secrets via configuration/environment.** No secret is ever hard-coded
  (REQUIREMENTS.md NFR-SEC-3). See Section 3.
- **Proportionate surface.** Target scale is small (REQUIREMENTS.md
  NFR-SCALE-1); the configuration surface is the minimum needed to select
  adapters and tune the documented behaviours, not an exhaustive knob for every
  internal constant.
- **Three runtime processes.** `api/` (Python), `worker/` (Go), and `relay/`
  (Go) are configured independently; each has its own configuration. `webui/`
  (TypeScript) is a build-time component with no runtime configuration of its
  own. `proto/` is a build artifact and has no runtime configuration.

---

## 2. Sources and precedence

The three services (`api/`, `worker/`, and `relay/`) read configuration from
two sources, with environment variables overriding the file:

```
   defaults (in code)  <  config file  <  environment variables
   (lowest precedence)                    (highest precedence)
```

- **Defaults** are the values in this document; a key omitted everywhere takes
  its default. A key with no default (marked *required*) must be supplied.
- **Config file** — a single **TOML** file per service (for example, the relay
  binary's `relay.toml`). Holds the non-secret bulk of configuration and is the
  recommended place for adapter-selection and tuning keys. Its **path comes from
  an environment variable**, and a service whose variable is unset reads no file
  at all — there is no searched default location. The variable is
  `MCD_API_CONFIG_FILE` for `api/`, `MCD_WORKER_CONFIG` for `worker/`, and
  `MCD_RELAY_CONFIG` for `relay/`; each names the file itself, not a directory.
- **Environment variables** — highest precedence; override any file value. The
  intended channel for **secrets** (Section 3) and for per-deployment overrides
  (container/orchestrator injection). Names are the UPPERCASE keys in the tables
  below.

**The bundled Compose deployment sets none of those three variables and mounts
no config file**, so on it the chain is defaults then environment. That makes
`compose.yaml` part of the configuration surface rather than a transparent
transport: a setting reaches a service only if that service's `environment:`
block forwards it, so a documented key with no entry there is inert no matter
what `.env` says (issues #2585, #2794). The file layer is for runs that supply a
file themselves (bare metal, systemd, a hand-written `docker run`) — under
Compose it also needs the file bind-mounted into the container and the variable
pointed at the *in-container* path.

**Which API keys `compose.yaml` forwards** (issue #2955). It forwards a key when
an operator has a reason to set it for their deployment and `.env` alone is
enough to set it: the deployment's own values and switches, and the policies a
community picks. It forwards none of these:

- a key that needs another change to `compose.yaml` as well: `server.grpc_port`
  (the Worker and the relay dial `api:50051`), `control.tls.cert_file` and
  `key_file` (a mounted file), the relay's `*_port` keys and
  `ports.bedrock_range_*` (the relay's published ports are literals), and
  `schedule.shutdown_drain_seconds` (a stop grace,
  [`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 9);
- a key with nothing to choose on this deployment: `control.enabled` (the
  bundled Worker needs the control plane), `control.tls.client_ca_file`
  (reserved) and `auth.token.algorithm` (one accepted value);
- `auth.password.hash`: the API checks every stored password with the one
  hasher it selects, so it is not a knob for a running deployment;
- a detail of an internal mechanism, whose default is sized for the target
  scale: the control-plane, database and object-store timeouts, retries and
  pools, the background loops' cadences and graces, the token, grant and
  cookie lifetimes and the refresh-reuse grace, the refresh cookie's name, the
  password length cap, and the brute-force and per-IP registration controls,
  their on/off switches included. The reconciler's keys are the exception: they
  are forwarded so that an operator can speed up self-heal after an API restart
  (issue #985).

The forwarded keys are `server.host`, `server.http_port`,
`server.public_base_url`, `server.data_plane_base_url`,
`control.worker_credential`, `control.tls.insecure`, `database.url`,
`database.user`, `database.password`, `database.name`,
`storage.backend`, `storage.version_retention`, `storage.fs.root`,
`storage.object.endpoint`, `storage.object.bucket`,
`storage.object.access_key`, `storage.object.secret_key`,
`storage.object.seaweedfs_volume_url`, `auth.token.signing_key`,
`auth.token.refresh_cookie_secure`,
`auth.token.download_cookie_secure`, `auth.password.policy`,
`auth.registration.open`, `auth.proxy.trust_forwarded_headers`,
`auth.proxy.trusted_proxies`, `relay.enabled`, `relay.credential`,
`relay.base_domain`, `relay.bedrock_enabled`, `relay.session_retention_days`,
`ports.range_start`, `ports.range_end`, `webui.dist_dir`, and every key of
`snapshot.*`, `reconciler.*`, `memory_limit.*`, `log.*`, `metrics.*` and
`docs.*`. Nine of them are pinned, so their `MCD_API_*` name in `.env` changes
nothing: `database.url`, `database.user`, `database.password` and `database.name`
(the last three from the `POSTGRES_*` values),
`webui.dist_dir`, `storage.fs.root`, `storage.object.endpoint`,
`storage.object.seaweedfs_volume_url` and `control.tls.insecure`.
`api/tests/test_compose_api_env_allow_list.py` holds both lists and fails when
`compose.yaml` disagrees with them, or when a new setting is on neither.

Most entries are `${VAR:-default}`. The ten at the end of the api block are
bare names, which copy no default: the two `*_cookie_secure` keys,
`auth.password.policy`, `auth.registration.open`, `snapshot.*`,
`memory_limit.*`, `storage.version_retention` and
`relay.session_retention_days`. When `.env` does not set one of them, the API's
own default applies, but one set blank in `.env` (`NAME=`) reaches the API as
an empty string, and the API refuses to start. `auth.proxy.*` have Compose
defaults of their own, which trust the bundled tunnel (Section 7.3); a blank
value falls back to them. A list-valued API setting takes
a JSON array in the environment, `.env` included:
`MCD_API_AUTH__PROXY__TRUSTED_PROXIES=["10.61.47.2"]`. A bare
`10.61.47.2` stops the API's startup with an error that names neither the
variable nor the key. `auth.proxy.trusted_proxies` is the API's only
list-valued setting. To set a
key that is not forwarded, put it in a `compose.override.yaml` beside
`compose.yaml`, which `docker compose` merges and `.gitignore` lists:

```yaml
services:
  api:
    environment:
      MCD_API_DATABASE__POOL_SIZE: "8"
```

A startup configuration error (a required key missing, an unknown adapter name,
a malformed value) is **fatal**: the service fails fast at boot rather than
starting in a half-configured state. The API also rejects an unknown key, in the
config file and in an environment variable that names a section of the tables
below: `MCD_API_SERVER__TYPO` stops it with `server.typo: Extra inputs are not
permitted`. Any other `MCD_API_*` variable, such as `MCD_API_TYPO` or
`MCD_API_NOSUCH__KEY`, is ignored, because the environment is shared and may
legitimately carry unrelated prefixed names. The Worker and the relay read only
the variable named for each of their keys and ignore every other name, with no
warning: `MCD_WORKER_DRIVER__CONTAINER__GAME_BIND_IP`, spelt the API's way, leaves
`driver.container.game_bind_ip` at its default.

The API's outbound catalog fetches — the Minecraft version manifests and server
JARs (Mojang, PaperMC, Fabric, Forge, NeoForge) and the plugin catalogs (Modrinth,
GeyserMC) — and its player lookup (Mojang's profile lookup, which the player
groups' add-player form calls, issue #4984) **ignore the standard HTTP client
environment variables**:
`HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` / `NO_PROXY` (either case) and
`SSL_CERT_FILE` / `SSL_CERT_DIR`. They always connect directly and verify TLS
against the system CA store. An outbound proxy is not supported: ignoring the
variables keeps every fetch on the direct path that the SSRF guard pins to the
checked IP address and its tests verify (`ssrf_guard.py`, issues #1598, #1989).
The path through a proxy is untested, and httpcore2 2.13.1 changed how
`sni_hostname` is handled over an HTTP proxy (issue #3329). A host that reaches
the internet only through an egress proxy cannot install versions or catalog
plugins, and its operators type a player's UUID instead of looking it up. The
store capacity probe's GET to `storage.object.seaweedfs_volume_url` ignores
them too. The object store client
(`storage.object.endpoint`) is not covered by this rule.

Each of these fetches ends at a fixed total deadline, however slowly the source
keeps sending (issue #5939): 30 s for a document or a lookup, and 10 minutes for
a file, which is a server JAR, a catalog plugin, a modpack or one file of a
modpack. No setting changes them. A source that sends nothing is given up on
sooner, after 10 to 15 s for a document or a lookup, 60 s for a server JAR and
120 s for any other file. A fetch that passes its deadline fails as any other
failed fetch does. Up to three tries are made for a version document, so a start
can wait up to about 90 s for each one its server type reads, and then 10 minutes
for the JAR. It holds neither the server's lifecycle lock nor a database
transaction meanwhile. A scheduled start holds the scheduler's tick for as long
(Section 5.14).

The tables below give the **logical key name**. The environment-variable form
is the key prefixed per service (`MCD_API_` for `api/`, `MCD_WORKER_` for
`worker/`, `MCD_RELAY_` for `relay/`) to avoid collisions; the file form nests
the same key under its group. Under the prefix the API spells a nested key
with a double underscore (`auth.password.policy` →
`MCD_API_AUTH__PASSWORD__POLICY`), the Worker and the relay with a single one
(`api.grpc_endpoint` → `MCD_RELAY_API_GRPC_ENDPOINT`). The relay binary's keys
are not tabled below — they are in [`RELAY.md`](RELAY.md) Section 13.

---

## 3. Secrets

Secrets are read from configuration/environment and **never** hard-coded or
committed (REQUIREMENTS.md NFR-SEC-3). Every key that carries a credential, key,
or token is marked **secret** in the tables below.

- Secrets are supplied via **environment variables** (Section 2) or a
  file-system path to the secret material (e.g. a TLS key file), never inline in
  a committed config file.
- Secret values are **masked** wherever configuration is logged or echoed, in
  line with the structured-logging masking rule (REQUIREMENTS.md NFR-OBS-1).
- A missing **required** secret is a fatal startup error (Section 2); the
  service does not fall back to an insecure default. A **blank** value (an empty
  or whitespace-only string — the natural result of a blank `${VAR}` compose
  interpolation) is treated as missing, so it fails fast the same way rather than
  booting with an empty key/credential.

The secret-bearing settings are:

- **API:** `control.worker_credential`, `control.tls.key_file`, `database.url`,
  `database.password`,
  `storage.object.access_key`, `storage.object.secret_key`,
  `auth.token.signing_key`, and `relay.credential`.
- **Worker:** `api.credential` and `api.tls.client_key_file`.
- **Relay:** `api.credential` and `tunnel.tls.key_file` (see
  [`RELAY.md`](RELAY.md) Section 13).

The API's `control.worker_credential` and the Worker's `api.credential` are the
two ends of one shared secret; the API's `relay.credential` and the relay's
`api.credential` are another shared pair.

---

## 4. Config-driven adapter selection

Selection follows one pattern: a **selector key** names the adapter for a Port,
and **adapter-specific keys** configure the chosen adapter. The wiring layer
reads the selector, constructs that adapter, and binds it to the Port
(ARCHITECTURE.md Section 2.1). An unknown adapter name is a fatal startup error
(Section 2). Keys for non-selected adapters are not used, but the API still
validates them: with `storage.backend = fs`, `storage.object.retry_max_attempts = 0`
stops it at startup.

| Port (ref.) | Selector key | Adapter choices | Side |
|---|---|---|---|
| `Storage` (FR-DATA-2) | `storage.backend` | `fs` / `remote-fs` / `object` | api |
| `PasswordHasher` (FR-AUTH-3) | `auth.password.hash` | `argon2` / `bcrypt` | api |
| `ExecutionDriver` (FR-EXE-2) | `worker.drivers` | `container` (only shipped driver) | worker |

Notes:

- The `ExecutionDriver` Port is **pluggable** by design (FR-EXE-2): the seam
  admits other backends (e.g. a Kubernetes driver). One driver ships:
  `container`.
- The Worker's `ExecutionDriver` selection is a **set**, not one value: a Worker
  advertises *which* drivers it offers (Section 6), and the API's greedy
  placement filters Workers by the driver a server needs (REQUIREMENTS.md
  FR-WRK-3).
- The `Storage` adapter contract and the per-backend keys' full semantics are
  owned by STORAGE.md; this document fixes only the **selector** and the
  shape of the adapter-specific groups (Section 5.2).
- Other Ports in ARCHITECTURE.md Section 5 have a **single adapter** and so
  need no selector key (e.g. `TokenService`, `PermissionChecker`,
  `WorkerRegistry`, `Clock`); they are added here only when a second adapter
  exists. `TokenService` is a single "JWT-or-equivalent" adapter
  (ARCHITECTURE.md Section 5.1, FR-AUTH-2); its `auth.token.algorithm` is an
  adapter parameter (Section 5.3), not an adapter selector.

---

## 5. API configuration

Grouped by concern. **Secret** marks credentials/keys (Section 3); *required*
marks keys with no default.

### 5.1 Server and transport

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `server.host` | `0.0.0.0` | | Bind address for both listeners the API process hosts: the HTTP API (REST + data-plane endpoint) and the control-plane gRPC server. IPv4 or IPv6 literal. See the bind note below for the compose/container topology. |
| `server.http_port` | `8000` | | Port for the HTTP API. Must be 0..65535; `0` binds an OS-assigned ephemeral port. See the bind note below for the compose/container topology. |
| `server.grpc_port` | `50051` | | Port the control-plane gRPC server listens on for Worker-initiated streams (REQUIREMENTS.md Section 5.1). Must be 0..65535; `0` binds an OS-assigned ephemeral port. |
| `server.public_base_url` | *required for hydrate/snapshot* | | Externally reachable base URL of the API's data-plane HTTP endpoint, handed to Workers for hydrate/snapshot transfer (REQUIREMENTS.md Section 5.2, STORAGE.md Section 8). Optional in code so a process that never dispatches a transfer need not set it; a lifecycle command that needs it fails fast when it is unset. Must be an origin, `http(s)://host[:port]`; a trailing slash is dropped. It is also the base of each resource pack's download URL, the one Minecraft clients fetch the pack from: the URL a server's Resource pack card shows, the one an assign writes into the server's `server.properties` (`resource-pack`), and the one each start and restart of a server with an assigned port writes there again. So after a change, a server sends its players the new URL from its next start or restart; a server with no assigned port keeps the URL its pack was assigned under. Unset, that URL is a relative path. |
| `server.data_plane_base_url` | `server.public_base_url` | | Base URL handed to Workers for hydrate/snapshot transfers instead of `server.public_base_url`. Defaults to `server.public_base_url`, so a split deployment with no edge proxy needs no separate setting. Set this on a deployment whose public URL routes through a body-size-capped edge (e.g. Cloudflare Tunnel, ~100 MB, see `DEPLOYMENT.md` Section 8) to an internal address instead, so a co-located Worker's working-set upload bypasses the edge rather than hairpinning through it and 413ing. A **cross-host** Worker must always set it explicitly — neither the compose-internal pin nor the public URL is right there (`DEPLOYMENT.md` Section 8). Because that omission otherwise only surfaces at transfer time, the API logs a startup `WARN` when this is unset while `server.public_base_url` is set; setting it explicitly — including to the same value as `server.public_base_url` — records the intent and silences the warning. Must be an origin, like `server.public_base_url`. |
| `control.enabled` | `true` | | Whether the API hosts the control-plane gRPC server in this process (REQUIREMENTS.md Section 5.1). When `true`, `control.worker_credential` is required (fail-fast). |
| `control.worker_credential` | *required when enabled* | secret | Shared credential a Worker must present (`authorization: Bearer <credential>` metadata) to authenticate its stream (REQUIREMENTS.md NFR-SEC-1); the API-side counterpart of the Worker's `api.credential` (Section 6.1). Printable ASCII characters only: gRPC metadata carries no other. |
| `control.tls.cert_file` | *required²* | | Path to the control-channel TLS server certificate the gRPC listener presents (REQUIREMENTS.md NFR-SEC-1). |
| `control.tls.key_file` | *required²* | secret | Path to the control-channel TLS private key. |
| `control.tls.insecure` | `false` | | When `true`, bind the control-plane gRPC listener in plaintext (no TLS); the API logs a `WARN` at startup. Use it for local development, behind a TLS-terminating proxy, or on a private network whose only members are first-party services, with the gRPC port unpublished. The last is the shipped compose stack's posture on `mcsd`, and it never covers a Worker on another host (CONTROL_PLANE.md Section 2, DEPLOYMENT.md Section 8, SECURITY.md Section 6). Required to opt out of TLS when no cert/key pair is set. |
| `control.tls.client_ca_file` | — | | **Reserved; not implemented.** Client-certificate (mTLS) verification of the Worker. Reserved, unused — the shared `control.worker_credential` authenticates the Worker (NFR-SEC-1) and the control channel is server-side TLS only. Documented so the config shape admits mTLS without renaming. |
| `control.heartbeat_timeout_seconds` | `30` | | Liveness window: a Worker missing heartbeats past this is marked disconnected (REQUIREMENTS.md FR-WRK-2). It is also how long after a Worker's session ended the reconciler waits before it marks that Worker's servers `unknown` itself, when the session's teardown did not (Section 5.6, "A Worker that never reconnects"). Must be positive. |
| `control.command_timeout_seconds` | `30` | | Deadline for a dispatched `ApiCommand` to be answered by a `CommandResult`; an unanswered command is treated as a failure (CONTROL_PLANE.md Section 4.2). It governs every dispatched command except those with their own budget: a start's hydrate (`hydrate_timeout_seconds`), every snapshot (`snapshot_timeout_seconds`), a stop (`stop_timeout_seconds`), and a restart (`stop_timeout_seconds + command_timeout_seconds`). Must be greater than `1`, the command expiry margin: a command is sent only while more than 1 s of its budget is left ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5, "Expiry"), so a smaller budget never dispatches, and the API refuses it at load. See the reconciler grace floor below.³ |
| `control.hydrate_timeout_seconds` | `600` | | Separate, longer deadline for the **hydrate** phase of a start: pulling a large world's working set routinely outlasts `command_timeout_seconds`, so the hydrate trigger gets its own budget instead of forcing the global command timeout up (which would loosen every command it governs and widen the duplicate-start window). Only the start's hydrate dispatch uses it. A start first waits for that Worker's snapshot uploads of the server still in flight, and the wait spends this same budget: the hydrate is dispatched with what the wait left ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5). Must be greater than `1`, the command expiry margin: a command is sent only while more than 1 s of its budget is left ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5, "Expiry"), so a smaller budget never dispatches, and the API refuses it at load. See the reconciler grace floor below.³ |
| `control.snapshot_timeout_seconds` | `600` | | Separate, longer deadline for the **final snapshot** a graceful stop captures. The stop holds the server's assignment until this snapshot settles (closing the stop→re-place generation race), so the dispatch must span a full working-set upload (minutes for a large world); under `command_timeout_seconds` it would time out with the upload still in flight, and the hold would last until the late answer arrives. Every snapshot dispatch uses it — the periodic cadence snapshot and an on-demand backup as well as the stop's final snapshot. A running server's snapshot spends part of it on the quiesce: the RCON calls and a wait for the save to settle, capped at 180 s (a save still writing then refuses the snapshot `quiesce_unavailable`). Those come out of the same budget as the fsck, pack and upload, so a slow phase only shortens the ones after it, and a save that uses the whole cap leaves at most 420 s of the default for the rest. The 180 s is the owner's decision on #3503; no running server's save has been measured against it on the slow-disk host of #3436. A stop's final snapshot spends part of it the same way before the fsck, pack and upload: it first ends the containers the server's failed starts left running, up to about 90 s for each one the Worker recorded, and a server can have more than one ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5.2). Must be greater than `1`, the command expiry margin: a command is sent only while more than 1 s of its budget is left ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5, "Expiry"), so a smaller budget never dispatches, and the API refuses it at load. A stop's final snapshot that **fails** first waits, out of what its dispatch left of this budget, for the data plane to commit the server's uploads from that Worker, so the stop takes no longer than the budget; one still in flight after that holds the assignment like a timeout (issue #4004, [`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5.1). A snapshot **timeout** holds the assignment (not just a cancel), recovered by the stale-stop arm, so it co-bounds the reconciler grace floor below via `grace_seconds > snapshot_timeout_seconds` — at stock values dominated by the duplicate-start term, but binding when raised above `hydrate_timeout_seconds + command_timeout_seconds`.³ |
| `control.stop_timeout_seconds` | `600` | | Separate, longer deadline for the **stop** command's worker round-trip. A graceful stop first flushes the world in the container (RCON `save-all`, up to 90 s) and, if that succeeds, kills the container at once. If it fails, the worker's stop escalation follows (RCON `stop` → SIGTERM → SIGKILL, each wait lasting while the server's shutdown save keeps writing, up to a 360 s cap — Section 6.3), worst case 550 s including the save-on restore that follows a failed stop, which on a slow/CPU-starved host or a large world routinely outlasts `command_timeout_seconds`; keep this key above that 550 s worst case, or a stop the worker completes can still answer **503**; under it the dispatch times out and the API returns **503** for a stop the worker actually completes, wedging the row at `(stopped, stopped, assigned)` until the reconciler's stale-stop arm clears it and silently losing the stop-leg final snapshot. A **restart** runs this same graceful stop leg and then relaunches the server inside one dispatch, so it is governed by `stop_timeout_seconds + command_timeout_seconds` (the stop leg plus the start command's budget; derived, not a separate setting). Under `command_timeout_seconds` alone a restart of a responsive server, whose pre-stop flush settles for up to 85 s, timed out mid-stop and answered **503** for a restart the worker went on to complete. The restart budget is not a term of the grace floor below: the reconciler never replays a restart, and a start it re-dispatches while one is in flight cannot run during it. On the restart's own session it queues behind the restart in the server's command lane and expires there ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5, "Expiry"). On a new session after a reconnect, it is refused `BUSY` by the reservation held across the restart. Must be greater than `1`, the command expiry margin: a command is sent only while more than 1 s of its budget is left ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5, "Expiry"), so a smaller budget never dispatches, and the API refuses it at load. Kept below `reconciler.grace_seconds` so the reconciler never replays a stop still legitimately in flight — it is the THIRD term of the grace floor below.³ |

**The bind is one mechanism, and it is these two keys.** The container image's
entry command passes no `--host` / `--port` of its own: it runs the API's entry
point, which reads `server.host` and `server.http_port` from the same loader
that builds the app, so both keys take effect on the deployment this document
is written for.

Under the bundled compose deployment these are the **container** side, and
`compose.yaml` forwards both from `.env`:

- `MCD_API_SERVER__HOST` / `MCD_API_SERVER__HTTP_PORT` are what the process
  binds *inside* the container. Everything container-side follows
  `MCD_API_SERVER__HTTP_PORT` — the publish target, the compose healthcheck, and
  the internal `http://api:…` base URLs handed to Workers — so moving it moves
  them together. The one thing it does not move is the `http://api:8000` target
  configured in the Cloudflare Zero Trust dashboard (DEPLOYMENT.md Section 8);
  change that by hand if you change the port.
- `API_HTTP_BIND_IP` / `API_HTTP_PORT` are the **host** side: which host
  interface and host port the container port is published on
  (`DEPLOYMENT.md` Section 3). They are compose `ports:` interpolation and reach
  the API process not at all.
- Keep `server.host` at `0.0.0.0` under compose. The bind happens inside the
  container's own network namespace, so loopback there makes the published port
  unreachable from the host — while the healthcheck, which probes
  container-localhost, still reports the service healthy. Outside compose (bare
  metal, systemd, a direct `docker run` with `--network host`) `server.host` is
  the real network boundary; scope it there.

² `control.tls.cert_file` and `control.tls.key_file` are required **together,
unless** `control.tls.insecure=true`; a blank value counts as unset for both
(the secret-blank rule of Section 3). With neither the cert/key pair nor
`insecure=true` set — or with only one of cert/key set — `create_app` fails fast
at startup; with `control.tls.insecure=true` the listener binds plaintext
and logs a `WARN`. Production must set the cert/key pair, terminate TLS at a
reverse proxy and run the listener `insecure=true` behind it, or keep the
plaintext listener on a private network whose only members are first-party
services, as the shipped compose stack does (CONTROL_PLANE.md Section 2). This
mirrors the Worker's `api.tls.*` required-unless-insecure rule (Section 6.1):
the Worker verifies this certificate against its `api.tls.ca_file`.

³ **Reconciler grace floor (duplicate-start + stop-hold safety).** Keep
`reconciler.grace_seconds > max(control.hydrate_timeout_seconds + control.command_timeout_seconds, control.snapshot_timeout_seconds, control.stop_timeout_seconds)`.
The reconciler must wait out the longest a started server's FIRST dispatch
round-trip can still be in flight before it re-dispatches; a start's dispatch is
hydrate-then-start, so that round-trip is bounded by the hydrate budget plus the
start command deadline. A start's wait for its Worker's snapshot uploads before
the hydrate spends the hydrate budget too, so it adds no term. Below the floor, a slow start crashed/timed-out mid-flight
can still be converging on its assigned Worker when the reconciler's orphan path
re-places it elsewhere and starts a **second** live instance. `create_app` logs a
`WARN` (not a hard failure) when the floor is violated. The stock default
(`grace_seconds=660`) already exceeds the stock floor (`max(600 + 30, 600, 600) = 630`),
so no warning fires out of the box; lower `grace_seconds` (or raise the timeouts)
only when adjusting the reconciler for non-default budgets.

The stop-side `control.snapshot_timeout_seconds` is the SECOND term of
the floor. That budget bounds the stop's held final snapshot, recovered by the
reconciler's stale-stop arm; the arm carries its own safety constraint
`grace_seconds > control.snapshot_timeout_seconds` (so the arm never clears a
still-healthy snapshot hold mid-upload — which would reopen the stop→re-place race
the hold exists to close, because a final-snapshot **timeout** also leans on the
arm rather than releasing the assignment). At stock values the duplicate-start
bound (630) dominates the snapshot bound (600), but an operator who raises
`snapshot_timeout_seconds` above `hydrate_timeout_seconds + command_timeout_seconds`
makes the snapshot bound binding — hence the `max(...)`, which enforces both.

The stop command's own `control.stop_timeout_seconds` is the THIRD
term. It bounds the FIRST dispatch of a stale stop the reconciler replays
(`redispatch_stop` on an `observed=running` row): the row stays diverged while that
dispatch is in flight, so grace must exceed it or the reconciler re-selects and
re-dispatches the same stop before the first settles. At stock values it sits under
the duplicate-start bound (630), but an operator who raises it must keep grace above
it.

> **Local/dev configs.** A process with `control.enabled=true` fails fast at
> startup unless it supplies a cert/key pair or sets
> `control.tls.insecure=true`; add `control.tls.insecure=true` to local/dev
> configs.

### 5.2 Persistence and Storage adapter

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `database.url` | *required* | secret | Connection string for the persistence adapter (may embed credentials). Model owned by DATABASE.md. |
| `database.user` | — | | Database user, as typed: the API percent-encodes it into the URL. Used only when the URL names no user. Compose passes `POSTGRES_USER` here. |
| `database.password` | — | secret | Password of the database user, as typed: the API percent-encodes it into the URL. Used only when the URL has no password of its own; one written in the URL must be percent-encoded. The user must then be named in the URL, before its host, or in `database.user`, or the API refuses to start. Compose passes `POSTGRES_PASSWORD` here. |
| `database.name` | — | | Database name, as typed: the API percent-encodes it into the URL. Used only when the URL names no database. Compose passes `POSTGRES_DB` here. |
| `database.pool_size` | `5` | | Number of permanent connections SQLAlchemy keeps open. Must be positive. Mirrors SQLAlchemy's own default, so an untuned deployment behaves as SQLAlchemy does out of the box. |
| `database.max_overflow` | `10` | | Maximum extra connections SQLAlchemy opens above `pool_size` under burst load, returned to the pool when idle. Must be non-negative; `0` disables overflow. Mirrors SQLAlchemy's own default. |
| `database.pool_timeout_seconds` | `10` | | Seconds a request may wait for a pool connection while all `pool_size + max_overflow` of them are in use, before it fails. Protects against an exhausted pool, its connections hung on a stalled database or busy with other work: the wait fails as an outage, which answers `503 database_unavailable` and holds a Worker's report (CONTROL_PLANE.md Section 4.2), instead of waiting out SQLAlchemy's hidden 30 s default. The wait adds to the two bounds below. Worst case, a checkout waits this long for a connection, then up to `connect_timeout_seconds` to open a new one, or up to `statement_timeout_seconds` for the ping that checks a pooled one, twice that on a connection gone silent. A lifecycle-gated operation checks out one connection for its lock and one for each transaction of its unit of work (below), so it can wait more than twice. With the defaults, a request on a pool that stays exhausted answers `503` after 10 s. A server create or import that meets an exhausted pool at the write that ends the creation waits about four times that, about 40 s, while it holds the new server's lifecycle lock: that write is tried up to three times in all after a transient failure such as this wait running out (DATABASE.md Section 7), and the row is then read once more to see whether the server still exists (issue #4416). The request then answers `503 seed_failed`, the server left unable to start. A start of that server is refused meanwhile. The short default has a cost: a burst that keeps every connection busy for longer than this is refused `503` rather than waited out. If requests answer `503` under load, raise the pool (`pool_size` / `max_overflow`, sized as below) first and this timeout second. Must be positive. Applies to the API's engines and to the operator commands. Migrations open a single connection, so they never wait. |
| `database.connect_timeout_seconds` | `5` | | Seconds a new database connection may take, TCP connect and authentication included, before it fails. Protects against a database host that stops answering rather than refusing: the connect fails as an outage, which answers `503 database_unavailable` and holds a Worker's report (CONTROL_PLANE.md Section 4.2), instead of waiting out the driver's hidden 60 s default. Must be positive. Applies to the API's engines and to the operator commands, not to migrations. |
| `database.statement_timeout_seconds` | `60` | | Seconds each exchange with the database on an open connection may take, a statement or its commit, before it fails. Protects against a database that hangs on an open connection, slow, frozen or gone silent: without it a statement never fails. One that runs out of it fails as an outage, which answers `503 database_unavailable` and holds a Worker's report. A Worker report's hold starts sooner, once its first attempt has run 3 s, so the session lives meanwhile (CONTROL_PLANE.md Section 4.2). A Worker's registration cuts its database work sooner too, at 10 s, so the Worker has its answer before its own 30 s wait for the ack runs out, and so does the teardown write of a registration the API refuses (CONTROL_PLANE.md Sections 4.1 and 4.4). Enforced by the driver, not as the server's `statement_timeout`, so it also fails a connection on which the server can no longer answer; on timeout the driver cancels the statement on the server. A connection gone silent fails at up to twice this value: the driver waits once more for the server to confirm the cancel before it gives up on the connection. No statement the API runs is expected to come near it: every one is a short read or write, and the long work (archive scans, transfers) runs between statements. Must be positive. Applies to the API's engines and to the operator commands. Migrations (`alembic upgrade`) are held to neither bound, since a migration may rewrite a whole table. |
| `storage.backend` | `fs` | | Selector for the `Storage` Port (Section 4): `fs` / `remote-fs` / `object`. |
| `storage.fs.root` | `./data` | | Root directory for the `fs` and `remote-fs` backends. For `fs` this is a local path; for `remote-fs` point it at the POSIX mount path (the `fs` adapter is reused over the mount — STORAGE.md Section 7.2). |
| `storage.version_retention` | `10` | | Maximum per-file prior versions retained for rollback; the oldest beyond this count are pruned (STORAGE.md Section 5). Must be non-negative; `0` retains no prior versions. |
| `storage.object.endpoint` | — | | Object-store endpoint when `storage.backend = object`. |
| `storage.object.bucket` | — | | Object-store bucket/container. |
| `storage.object.access_key` | — | secret | Object-store access key. |
| `storage.object.secret_key` | — | secret | Object-store secret key. |
| `storage.object.connect_timeout_seconds` | `10` | | Per-operation TCP connect timeout for the object-store client (STORAGE.md Section 7.3). Explicit so a stalled connect fails fast rather than inheriting botocore's hidden 60s default. Must be positive. |
| `storage.object.read_timeout_seconds` | `60` | | Per-operation single-socket-read timeout for the object-store client. Bounds one streamed chunk, not a whole transfer, so a multi-GB hydrate/snapshot/backup is unaffected while a genuinely stalled read still fails within a known ceiling. One upload request, a PutObject or an UploadPart (a part of 8 MiB, or slightly more), is bounded as a whole instead: each attempt, body and answer included, must end within `connect_timeout_seconds` plus this value, so a store that goes silent before or during the body fails as an outage (STORAGE.md Section 7.3). At the defaults that is 70 s an attempt, which an 8 MiB request meets at about 120 KiB/s to the store or faster. Must be positive. |
| `storage.object.retry_max_attempts` | `5` | | Total attempts (initial + retries) the object-store client makes per operation under botocore's `standard` retry mode (capped exponential backoff), set explicitly rather than inheriting botocore's default retry mode. Must be at least 1 (`1` disables retries). |
| `storage.object.seaweedfs_volume_url` | — | | Base URL of the SeaweedFS volume server's HTTP port. The API reads its `GET /status` at startup and then once a minute for the free space of the store's filesystem, which the admin Overview shows (STORAGE.md Section 7.5). Read only when `storage.backend = object`. Unset or blank, the object store's capacity is not measured, as a generic S3 store cannot be. The bundled `compose.yaml` pins it to `http://seaweedfs:8080`. |

Only the keys for the selected `storage.backend` are used; the rest are still
validated, and a bad value stops the API at startup (Section 4). The authoritative per-backend key list and the atomic-snapshot
publish behaviour (REQUIREMENTS.md FR-DATA-6) live in STORAGE.md.

**Connection-pool sizing and the lifecycle lock.** Every at-rest-gated
operation (restore, delete, the file mutations, update, create-backup, and
upload-backup), every server create and import, and every
`StartServer` flip holds a *per-server* advisory lock on a **dedicated** pool
connection for the operation's duration — a long gated op (a minutes-long
restore/delete pack) thus pins one connection on top of the connection its own
unit-of-work uses. The lock's acquire is *bounded*: a waiter that cannot take the
lock within a few seconds gives up with a `409 server_busy` rather than block (and
pin a slot) indefinitely, so contention cannot deadlock the pool — but both the
*holder* and each *bounded waiter* each pin one dedicated connection for their
duration. Size the pool with that headroom in mind:

- Each **held** LifecycleLock pins **one** connection for the duration of the
  gated operation (the lock acquire + the op itself).
- Each **bounded waiter** (~5 s timeout) pins **one** connection while it waits.
- Normal request traffic uses additional connections concurrently.

Because a gated operation's lock and its unit-of-work each need a connection,
`pool_size + max_overflow` must be at least `2`; a smaller pool would deadlock
every gated operation until `database.pool_timeout_seconds`, so loading rejects it.

The operator-run integrity sweep (`integrity_sweep_cli`) takes the same per-server
lock around each backup check, but on its own one-connection engine rather than
from this pool, so it works at any accepted pool size and opens one database
connection beyond it.

The API holds one more connection beyond the pool for its whole life: the API
process lock's, which keeps it the only API process on its database
([`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 4).

A reasonable sizing formula: `pool_size + max_overflow ≥ (expected concurrent gated ops) + (expected peak waiters) + (normal concurrent request traffic)`. The shipped defaults (`pool_size=5`, `max_overflow=10`) give a ceiling of 15, adequate for a deployment with a handful of simultaneous gated operations. Raise `pool_size` (permanent connections) first; `max_overflow` adds burst headroom at the cost of connection churn.

### 5.3 Authentication: tokens and password hashing

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `auth.token.algorithm` | `HS256` | | Signing algorithm of the `TokenService` JWT adapter (REQUIREMENTS.md FR-AUTH-2). Only `HS256` (case-sensitive) is accepted; any other value fails fast at load. Asymmetric algorithms (`RS256`, `ES256`, …) are rejected because PyJWT needs the `cryptography` package to sign with them, which the API does not ship. A parameter of the adapter, not an adapter selector (Section 4). |
| `auth.token.signing_key` | *required* | secret | Signing key/secret for access & refresh tokens (REQUIREMENTS.md FR-AUTH-2). The key is shared-secret entropy and **must be at least 32 bytes** (the 256-bit digest length); a shorter key fails fast at load. |
| `auth.token.access_ttl_seconds` | `900` | | Short-lived access-token lifetime. Must be positive and **strictly less than** `refresh_ttl_seconds` (an access token may not outlive the refresh token); a non-conforming pair fails fast at load. |
| `auth.token.refresh_ttl_seconds` | `1209600` | | Long-lived refresh-token lifetime (14 days). Must be positive. Also the `Max-Age` of the refresh cookie below. |
| `auth.token.refresh_reuse_grace_seconds` | `60` | | Grace window after a refresh token is rotated within which re-presenting the **predecessor** is treated as a legitimate concurrent refresh (two SPA tabs, or a retry of a refresh whose response was lost) rather than theft: a fresh pair is issued and the token family is kept. Outside the window the reuse still revokes the whole family (DENIED audit event). Must be positive. Larger values tolerate more clock skew / slower retries at the cost of a longer replay window for a leaked predecessor secret. |
| `auth.token.refresh_cookie_name` | `mcd_refresh` | | Name of the `HttpOnly` refresh-token cookie: `/api/auth/login` always sets it (the sole refresh-token transport from login), `/api/auth/session` reads it without re-setting it, and both `/api/auth/refresh` (rotates) and `/api/auth/logout` (clears) emit `Set-Cookie` only when the request carried it (AUTH_API.md Section 3). Must be non-empty. |
| `auth.token.refresh_cookie_secure` | `true` | | Sets the `Secure` flag on the refresh cookie (HTTPS-only). Turn it **off** only for plain-HTTP localhost development so the browser will store the cookie. |
| `auth.token.download_grant_ttl_seconds` | `30` | | Lifetime of a **download grant** — the short-lived token in the self-authenticating download URL a browser streams a multi-GB body from: a backup archive, a server export ZIP, or a file / directory ZIP (AUTH_API.md Section 3). One knob covers all three. Must be positive. Grants are TTL-only (not single-use), so this window is the whole exposure of one that leaks into a reverse-proxy access log; it only has to cover the round trip from minting the URL to the browser starting the download. |
| `auth.token.download_cookie_ttl_seconds` | `900` | | Lifetime of the **download cookie** a redeemed grant is exchanged for (AUTH_API.md Section 3) — the credential a browser's retry of an interrupted transfer authenticates with, once the short-lived grant in the retried URL has expired. Also its `Max-Age`. One knob covers all three downloads. Must be positive. Unlike a grant this never reaches an access log, a browser history or a `Referer` (`HttpOnly`, and no URL carries it), so it can be longer; a transfer that runs past this window still cannot resume. The default matches `access_ttl_seconds` deliberately: logout cannot clear per-resource path-scoped cookies, so this is the window in which a leftover cookie on a shared browser re-reads its one resource, and at the default that is not longer than an access token the same user already holds. Raise it for genuinely slow links, knowingly widening exactly that window. |
| `auth.token.download_cookie_secure` | `true` | | Sets the `Secure` flag on the download cookie (HTTPS-only). Turn it **off** only for plain-HTTP localhost development — otherwise the browser stores nothing and every resume silently reverts to the 401 the cookie exists to prevent. |
| `auth.password.hash` | `argon2` | | `PasswordHasher` selector (Section 4): `argon2` / `bcrypt`. |

Password **policy** (strength, brute-force, proxy trust) is configured
separately in Section 7.

### 5.4 Snapshot cadence

The API drives snapshot scheduling (REQUIREMENTS.md FR-DATA-7); see Section 8
for the full cadence model. The scheduler wakes every
`snapshot.min_interval_seconds` to dispatch the snapshots that are due. Its first
wake comes after a random delay, uniform between 0 and
min(`snapshot.min_interval_seconds`, 600) seconds from startup. Within one wake it
dispatches each Worker's due snapshots one at a time, and different Workers'
snapshots side by side, so a snapshot on one Worker does not wait for another
Worker's.

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `snapshot.default_interval_seconds` | `3600` | | Global default periodic snapshot interval applied to every running server. Must be positive and at most 31,536,000 (one year), the per-server override's maximum; a larger value fails fast at load. |
| `snapshot.min_interval_seconds` | `300` | | Lower bound a per-server override may not go below (guards against snapshot thrash). Must be positive and **not exceed** `default_interval_seconds`; a floor above the default fails fast at load. A per-server override also has a fixed maximum of 31,536,000 seconds (one year); a larger one is refused (`422`). |

### 5.5 Backup cadence

Scheduled backups (REQUIREMENTS.md FR-BAK-3) are not a standalone loop: a backup
is a `backup` schedule on the general scheduler (Section 5.14 and
DATABASE.md Section 8), so `schedule.tick_seconds` is the only cadence knob.
This section has no keys.

Nor is backup cadence a per-server config key: `backup_interval_hours` is not a
config key, and a server create/update carrying it is rejected with 422
`retired_config_key` (Section 8).

### 5.6 Divergence reconciler

The API runs a background reconciler that re-dispatches durable-but-unsent
lifecycle intent so a desired/observed divergence converges (REQUIREMENTS.md
FR-SRV-3/4). Two windows the in-line lifecycle path leaves open are closed here:
a start/stop committed just before a crash (never dispatched) and a
compensation-failure orphan (`desired=running` with no assigned Worker). The loop
is gated on the control plane like the snapshot scheduler — with no Worker
channel there is nothing to re-dispatch.

The same loop restarts a server whose process went down on its own while
`desired=running`. That covers an observed `crashed` (a crash, or a container
killed from outside, which the Worker cannot tell apart) and an observed `stopped`
or `unknown` on a Worker that came back without it. At boot a restarted Worker
stops and removes the containers it left behind. Its first status resync after it
registers reports `stopped` for each server whose containers it removed cleanly and
that it does not hold again ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 4.1).
A server it neither holds nor swept, such as one whose container it failed to
remove, gets no report and keeps the state the API recorded when the Worker's
session ended, `unknown` unless it had crashed. The restart is re-dispatched to
the same Worker once the grace below lapses, measured from the last Worker report,
and repeated crashes back off (`backoff_*`). Which grace applies depends on
whether the Worker still holds a working set at least as fresh as the store:

- **It does.** The restart reuses the scratch without a hydrate after the short
  `held_start_grace_seconds` (90 s at stock values). A crash takes this path
  when the restart comes before the server's next periodic snapshot, which at
  the stock 3600 s interval is the usual order. The snapshot that follows then
  finds a running server and keeps the scratch. A Worker that comes back
  advertising its scratch at the store generation takes this path too.
- **It does not.** The restart hydrates and waits the full `grace_seconds`
  (660 s at stock values). A crash takes this path when the periodic snapshot
  comes first. The snapshot captures the crash-time world, the store generation
  moves past the held one, and the Worker drops its scratch. A Worker that comes
  back advertising nothing for the server or an older generation takes this
  path too.

A scratch the Worker judged torn is advertised at the generation it records, so
its restart takes either path, and the Worker refuses it `WORKING_SET_TORN`. The
reconciler retries it under its backoff, and each retry is refused until an
operator has recovered the world ([`STORAGE.md`](STORAGE.md) Section 4.7, issue
#3204).

Until the restart, a `start` answers `409 invalid_transition`, because the intent
already is running. To bring the server back sooner, stop it and start it again.

One crash is not restarted: a Forge or NeoForge install that ran out of memory
or cannot run
on the Java the Minecraft version selects (crash reasons
`forge_install_out_of_memory` and `forge_install_java_incompatible`,
[`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 6). The Worker reports these
without retrying, because the next install fails the same way, so a restart
would only run it again. The server stays crashed, and its crash banner says it
will not be restarted automatically: stop it, fix the cause (raise its memory
limit, or fix the Java image mapping) and start it again. The skip holds only
while the crash is newer than the server row's `updated_at`. A narrow write
leaves that as it is: an observed-state write, a backup-retention change, a pin
change or a working-set condition. An intent commit or an edit of the row bumps
it. The writes are:

- an operator start. After the stop and start, the old reason stays recorded
  until the Worker reports the new launch, and a start whose answer was lost
  there is still re-sent.
- a server edit (PATCH, including a rename).
- a Geyser install or removal, or a backup restore, that moves the server's
  Bedrock port.
- the Bedrock gate-flip sweep.
- a restart the Worker refuses.

Any of these after the crash re-arms one restart. That restart fails the same
way and is reported again, so each such write costs one more failing attempt,
never a loop. The server read reports the rule as `crash_not_restarted`, which
the crash banner follows. Every other crash, `forge_install_failed` included,
is restarted with its backoff.

A Worker disconnect keeps the crash, and so does a graceful API restart, which
ends every Worker session and runs each session's disconnect teardown. The
teardown records `unknown` for the Worker's other servers but leaves a crashed
one `crashed`, with its reason and detail, as the API's start-up reset of
observed states does. The Worker has already forgotten the crashed instance and
reports nothing for it when it reconnects (issue #3885). So a crash that is not
restarted stays held across either, and any other crash is restarted once the
Worker is back, its grace still measured from the crash. Under a stopped intent
(a drained Worker's crashed server, or a stop whose dispatch failed before the
process died) the teardown moves only the crash's `observed_at` to the
disconnect, so its release waits a full `grace_seconds` from the disconnect, as
for the Worker's other servers: a Worker back within it still gets the final
snapshot taken. After an API restart, graceful or a crash, the wait runs from
no earlier than the new process's start (the `reconciler.grace_seconds` row
below).

The stop side needs no such detour. A server whose intent is already stopped but
which is still assigned to a Worker — a drained Worker's server still running, or
a stop left half-done (`stopping`, `unknown`, or `stopped`/`crashed` still
assigned) — accepts an operator `stop`: it runs that server's reconciler action
at once instead of after the grace window, re-sending the stop (honouring
`?force=true`) or taking the final snapshot and releasing the Worker. A server
sent a start that no stop has run behind is sent the stop instead of being
released: the start may still be launching, unreported
([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5). If a Worker the stop found
connected drops before that final snapshot is taken or that stop is sent, or
before the final snapshot after the stop it was sent is taken, the server stays
assigned and the call answers `503 worker_unavailable` (`not_connected`). The
reconciler's own action keeps it the same way, counts a failed attempt and waits
the full grace from the drop (issues #3963, #3981). A Worker that a reconnect
brought back before the API read it disconnected has no drop to wait from, so
the server is converged again once `reconciler.refused_stop_grace_seconds` has
passed (issue #4007): a server that reads `crashed` gets the final snapshot,
and any other, which the reconnect's registration marked `unknown` (issue
#4463), is sent the stop, whose `SERVER_NOT_FOUND` answer takes the snapshot.
A Worker already gone when the
stop reads the server is released at once, unless the data plane is still
committing an upload of the server from that Worker: the stop then answers
`409 transition_conflict` and releases nothing until it has settled
([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5.1, issue #4483). Nor is it
released right after an API start while the Worker has not registered with the
new process: it may only not have re-registered yet, and may come back with the
instance alive. Until `grace_seconds` has passed since the process's
control-plane listener started, the stop answers `503 worker_not_yet_reconnected`
with `Retry-After` set to the seconds left, and releases nothing (issue #3966).
A Worker that registers within that window gets the stop and the final
snapshot. The window is measured on the wall clock, so a forward step of the
API host's clock by one grace or more after the listener starts ends it at
once. A server
with no Worker assigned, or one still running on a Worker that is disconnected
(the reconnect owns it), has nothing to converge, and its `stop` answers
`409 invalid_transition`. Skipping the wait means two stop flows for one server
could otherwise overlap — the original stop's final snapshot, another operator
stop, the reconciler, the late result of an abandoned snapshot — and one flow's
snapshot outcome must never release the Worker while another flow's upload is
still running. So a server's stop convergence counts as in flight while a stop
flow is running for it, while a release one started is still landing (even after
its caller was cancelled), or while a final snapshot of it still awaits its
result (even one whose caller gave up). A `stop` that finds it in flight answers
`409 transition_conflict` without doing anything, and the reconciler skips the
server for that tick. A late snapshot result releases only if nothing else is in
flight; otherwise whatever is still in flight, or a later tick, converges the
server. A final snapshot stops counting once its result arrives, or once the
Worker's session ends or is replaced by a reconnect, so a result lost with a
session still leaves the reconciler free to converge. The Worker answers the
snapshot by its `transfer_deadline` whatever its work is blocked on, the packing
included (CONTROL_PLANE.md Section 5.2), so a Worker that stays connected keeps
the server in flight for at most that long. The tracking is in-process,
which suffices because the API is a single instance (REQUIREMENTS.md
NFR-SCALE-1).

A plain stop of a running server also keeps it assigned when its final snapshot
fails because the Worker's session ended, before or while the snapshot ran, or
because a fast reconnect retired it (issue #3981). The Worker may still
hold the world's latest changes, and a release would leave them in its scratch
while a start placed the server from the older stored snapshot. The stop itself
is done, so it answers as it does when the snapshot times out: with the server
`stopped` and still assigned. Until the server is released, a `start` answers
`409`. After a drop, the grace runs from the disconnect: the reconciler takes
the snapshot on the Worker's new session once `grace_seconds` has passed since
the drop, or releases the server then, without it, if the Worker stays away. A
reconnect that retires the snapshot before the API reads the Worker
disconnected leaves the Worker back at once, and the reconciler converges the
server again once `refused_stop_grace_seconds` has passed since that reconnect's
registration (issue #4007). The registration marked the server `unknown`
(issue #4463), so the retry sends the stop again and takes the snapshot on the
Worker's `SERVER_NOT_FOUND` answer. A server that reads `crashed` keeps that
state, restamped, and gets the snapshot again. A second `stop` does the same at
once from a connected Worker, and releases a still-away Worker's server at once
without the snapshot, once no upload of the server from that Worker is still
being committed; until then it answers `409 transition_conflict` (issue #4483). The hold has no bound (issue #3701), so once three final snapshots
in a row of one hold meet a session end, the API records that on the server
it still holds (`final_snapshot_failure` set to `session_ended`, with the
Worker; issue #4007), and the server's page shows a notice that names the
Worker to check. A holder of `server:stop` can then release the server
without the snapshot, as for a refused one below. Any other outcome of a
final snapshot in between starts the count again. So does an edit of the
server that the hold allows, a `PATCH` of its slug or of safe config keys
only, since the count belongs to the server's `updated_at`, which the edit
writes. And so does an API restart, since the count is kept in memory.
Every release of the server ends that record: a release that records a
failure replaces it, and any other release clears it. A snapshot
the API could not send, or one the Worker failed, still releases the server,
once the data plane has no upload of it from that Worker in flight (until then
it stays held as after a timeout; [`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section
5.1, issue #4004), unless the Worker refused it as below. That release records the failure and the
Worker on the server, and so does the release of a server whose Worker stayed
away (`final_snapshot_failure`, [`DATABASE.md`](DATABASE.md) Section 7; issue
#3977), unless the API knows that Worker holds nothing the store lacks, as after
a crashed server's periodic snapshot published (issue #4312). The server's page
then shows a notice until a snapshot of the server publishes or the server next
runs.

A stop also keeps the server assigned when the Worker refuses its final snapshot
`BUSY` or `UNAVAILABLE`, answered in time or late (issue #3697,
[`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5). The Worker packed nothing and
still holds the world's latest changes, which a release would lose to a start on
another Worker or to an at-rest write. The stop answers with the server
`stopped`, still assigned, and the refusal in `final_snapshot_refusal`. The
reconciler retries the snapshot once `refused_stop_grace_seconds`, not
`grace_seconds`, has passed since the server's last report or intent commit: the
refusal only selects the shorter grace. After that, a snapshot refused `BUSY` is
taken again on the next tick and not counted toward the backoff, since the id
frees once the other command or orphan settles, and one refused `UNAVAILABLE`
counts, since each attempt may spend a graceful stop on a leftover the Worker
cannot end.
Nothing bounds the retries. A second `stop` retries at once, and answers
`409 final_snapshot_refused` if the Worker refuses again. A server held because
the Worker refused the stop itself `UNAVAILABLE`, since it could not end a
container of the server it does not track (issue #4596), and that reads neither
`stopped` nor `crashed` is sent the stop again instead, not the snapshot, by the
reconciler and by a second `stop` alike, and that `stop` answers
`503 worker_unavailable` if the Worker refuses again. Until the server is
released, a `start` answers `409`, and a delete or a write to the server's files
`409 server_assigned`. A holder of `server:stop` can instead release the server
without the snapshot ([`WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 2.3). The
hold outlasts an API restart, after which the first retry waits the full
`grace_seconds`. A retry that times out or meets a session end keeps the
server and the recorded refusal alike (issue #4111): only a release clears
`final_snapshot_refusal`, and a later refusal rewrites it. If the Worker
disconnects, the server waits a full `grace_seconds` from the drop like any held
server: a Worker back within it gets the snapshot retried, and past it the
server is released without the snapshot. A `stop` of the held server while its
Worker is not connected releases nothing and changes nothing (issue #4111): it
answers `503 worker_unavailable` with `worker_state: "not_connected"` and a
`detail` naming the three ways out, the Worker's return, that full grace, and
the release without the snapshot.

**A Worker that never reconnects.** When a Worker disconnects, the API marks its
servers `observed=unknown`, except a crashed one, which stays `crashed`, and keeps
their assignment
(`WorkerSessionServicer._teardown` in `fleet/adapters/grpc_server.py`, through
`mark_worker_servers_unknown`). If that write fails, or is skipped after a
refused registration, the Worker's next registration makes it before its ack
(issue #3745), and while the Worker stays away the reconciler makes it once
the Worker's session has been over for `control.heartbeat_timeout_seconds`
(`RunReconcilerTick._mark_gone_workers_unknown`, issue #4130). Both stamp it
with the session's end. A Worker that registers again before the API read its
session end supersedes that session, whose teardown then writes nothing, so
the registration makes the write, stamped with its own instant (issue #4463).
The
reconciler skips a `desired=running` server
whose assigned Worker is not connected (`RunReconcilerTick._action_for`), so the
server waits for that Worker to reconnect. After an API restart the server waits
the same way, since the Worker has not registered with the new process. Nothing
moves such a server to another Worker on its own; whether the API should is an
open decision (issue #3809). If the Worker does not come back, move each server
by hand.

Do so only once the lost Worker's instances are known to be down: its host is
stopped, or the Worker process and its containers are gone. The release in step
1 stops nothing on that Worker. If it is merely unreachable and its instance is
still alive, step 2 starts a second live instance of the same world elsewhere.
Nothing fences the old one; the API only drops the old Worker's status reports
for the server once that Worker no longer owns it (issue #3809). If that Worker
reports the instance while the server is still stopped, the API stops it there
(issue #3740, [`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 6), but not once
step 2 has started it again.

1. **Stop it.** The stop answers `503 worker_unavailable` with
   `worker_state: "not_connected"` ([`AUTH_API.md`](AUTH_API.md) Section 2),
   because there is no Worker to send it to, but the stop intent stands:
   `StopServer` commits `desired=stopped` before it dispatches and reverts
   nothing on a failed dispatch. The server is then released from the Worker
   with no final snapshot, by the reconciler once `grace_seconds` lapses (after
   an API restart, from no earlier than the new process's start; see the
   `reconciler.grace_seconds` row below), or at
   once by a second `stop` (for a stopped intent whose Worker is disconnected,
   `stopped_intent_action` selects `clear_stale_assignment`), which answers
   `409 transition_conflict` instead while an upload of the server from that
   Worker is still committing (issue #4483). After an API restart, that
   second `stop` answers `503 worker_not_yet_reconnected` instead and releases
   nothing until `grace_seconds` has passed since the new process's
   control-plane listener started (issue #3966, above). A server held by
   a refused final snapshot (`final_snapshot_refusal` set, above) is the
   exception: a second `stop` answers `503` and keeps it, and the release
   without the snapshot frees it at once instead (issue #4111).
2. **Start it.** The start places the server on another Worker (placement
   offers only online ones, `InMemoryWorkerRegistry.candidates_for_placement`)
   and starts it from the last published snapshot, hydrating it unless that
   Worker already holds that generation. Progress since that snapshot was only
   on the lost Worker, so it is gone. With no other Worker online the start
   answers `503 no_eligible_worker`. A server pinned to the lost Worker
   (issue #4096, [`AUTH_API.md`](AUTH_API.md) Section 2) is placed nowhere
   else: its start answers `409 pinned_worker_unavailable` with
   `worker_state: "not_connected"` until a platform admin changes the pin
   with `PUT …/servers/{sid}/worker`, which step 1's release allows. A pinned
   server the reconciler places on its own, a start intent with no Worker
   assigned, fails the same way: each attempt is logged at WARNING and backs
   off, and the server is never placed on another Worker.

A drain of the lost Worker does the first step for all of its servers at once,
without the `503`, but only until the API restarts: the drain endpoints answer
`404` for a Worker that has not registered with the running API
(`SetWorkerDrain.__call__` looks it up in the in-memory registry). The drain is
recorded, so if that Worker does come back it registers `draining` and takes no
placement until the drain is cleared. A drain stops the servers pinned to the
drained Worker as well, and their start answers `409
pinned_worker_unavailable` with `worker_state: "draining"` while that Worker
is connected and drained, or `"not_connected"` once it is gone, until the
drain is cleared or a platform admin changes the pin.

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `reconciler.interval_seconds` | `60` | | Loop resolution: how often the reconciler scans for diverged servers. Must be positive. |
| `reconciler.grace_seconds` | `660` | | How long a divergence must persist (measured from the later of the last intent commit and the last Worker report, `_since` in `servers/application/reconciler.py`; for a server whose assigned Worker is not connected, from no earlier than the start of the API process's control-plane listener, so after an API start each Worker has a full grace to re-register before its servers are released, issue #3916, and from no earlier than the instant the Worker first read disconnected, its session's end or its heartbeats' lapse, which the server's own stamps lag until the disconnect's write lands, issue #3963) before it is acted on, so the normal in-flight lifecycle path has time to converge first. Must be positive and `> max(control.hydrate_timeout_seconds + control.command_timeout_seconds, control.snapshot_timeout_seconds, control.stop_timeout_seconds)` (the start round-trip budget, the held stop-snapshot budget, and the stop dispatch budget); below the floor the reconciler can re-dispatch a first start before it settles (risking a duplicate live instance), clear a still-healthy final-snapshot hold mid-upload (reopening the stop→re-place race), or replay a stale stop before its first round-trip settles — a `WARN` fires on boot. The stock default (660) satisfies the stock floor (`max(600 + 30, 600, 600) = 630`). It also bounds how long a scheduled backup waits on a server a stop still holds (Section 5.14), and how long after the listener starts an operator `stop` refuses to release a server whose Worker has not registered with the process yet (`503 worker_not_yet_reconnected`, issue #3966). |
| `reconciler.held_start_grace_seconds` | `90` | | The SHORTER grace applied only to a `redispatch_start` whose assigned Worker is connected AND already holds a fresh-enough working set, so the start skips hydrate and is command-only. The long hydrate-based `grace_seconds` is pure dead waiting there, and the cross-worker duplicate-live-instance race cannot occur on a re-dispatch to the same already-connected Worker (its double-start guard rejects a second live start). All other paths keep the full `grace_seconds`. Must be positive and `> control.command_timeout_seconds` (the start command round-trip budget — the hydrate budget in the `grace_seconds` floor does not apply to a command-only start); below the floor the reconciler can re-dispatch a held start before its command round-trip settles and race the in-flight start — a `WARN` fires on boot. The stock default (90) satisfies the stock floor (30). One divergence waits longer than either start grace: a `redispatch_start` at a row observed `stopping` waits at least the restart budget (`control.stop_timeout_seconds + control.command_timeout_seconds`, 630 at stock values) from that report. `desired=running` with `observed=stopping` is a restart's stop leg (or the Worker's own retry of one that failed), which runs up to ~550 s (Section 6.3) and during which a start cannot succeed: on the restart's own session it queues behind the restart in the Worker's per-server command lane until the dispatch times out after `control.command_timeout_seconds` (a failure that counts toward the backoff). The Worker then answers it `EXPIRED` instead of running it once the restart finishes ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5, "Expiry"). On a new session after a reconnect, or against a failed-stop orphan, it is refused `BUSY`. Past the budget the start is re-dispatched as usual. The lapse is permission to retry, not proof that the Worker finished — its stop is detached from the API's dispatch and runs on its own deadlines — and the retry stays safe because of that same lane serialisation plus the Worker's reservation and failed-stop-orphan guards. Derived, not a separate key. |
| `reconciler.refused_stop_grace_seconds` | `30` | | The SHORTER grace applied to a `redispatch_stop` whose last stop dispatch the Worker **refused**. The only term of the `grace_seconds` floor that governs this path is `> control.stop_timeout_seconds` (never replay a stop whose first dispatch may still be running), and a returned refusal *is* that round trip ending — so the protection is satisfied by the answer rather than by waiting, and it has **no floor of its own**. Without it a server the operator asked to stop keeps running, and accepting players, for ~11-12 min after a refusal the API already knows about. `BUSY` does not count as a refusal (it is the Worker reporting that something else *is* in flight for the id), and the refusal must still be the most recent thing known about the row (a newer intent commit or Worker report supersedes it). The refusal counts from the instant the API read the Worker's answer, as a report counts from the instant the API read it ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 4.2), so a report read after the answer supersedes it even when the API wrote that report before the stop's caller resumed (issue #4117). One report does not supersede it: a later `running` report after an `EXPIRED` refusal. The Worker answers `EXPIRED` in time only once the server's command lane frees, usually as the command ahead of the stop reports, so that report arrives with the refusal, and `EXPIRED` proves the stop was never applied. The grace is still measured from that report. An `EXPIRED` answer that arrives after the stop dispatch timed out is recorded too, when it answers the server's latest stop dispatch, but it counts only while the server is observed `running`; in any other state that stop waits the full `grace_seconds` (issue #3736). A late answer to an older stop, after another stop or a final snapshot of the server was dispatched, is dropped ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5, "Expiry"). The refusal record is dropped before the next stop or final snapshot is dispatched, and it is not persisted — a stop divergence with no recorded refusal, including every one that survives an API restart, keeps the full `grace_seconds`. The same grace applies to a stop that **finished but could not be recorded**: the Worker confirmed the stop, reported late that an abandoned final snapshot settled, or reported the server stopped or crashed and the release of its stale assignment ran, but the API's write after it failed (for example during a database outage). Without it the server stays assigned, and every `start` answers `409`, until the full `grace_seconds` lapses. The reconciler then runs the action the row owes (re-send the stop, or take the final snapshot and release the Worker) after this grace. This is safe because the failure is recorded only while nothing is in flight for the server: the stop has been answered or the process reported gone, and no final snapshot can still be uploading, which also meets the `> control.snapshot_timeout_seconds` term. The record is dropped before the next stop or final snapshot is dispatched, a newer intent commit or Worker report supersedes it, as does a later disconnect of the server's Worker (whose release then waits the full `grace_seconds` from the drop, issue #3963; the record carries the instant the API read the Worker's answer the failed write follows, issue #4117, or the instant that write began when it follows none, so a disconnect after that instant is later, issue #3981), and it is not persisted. A Worker report the API loses because its session ended while the report was held through a database outage, or was queued behind a held one ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 4.2), is a separate case and still waits the full `grace_seconds`. The same grace also applies to a stop's final snapshot the Worker refused `BUSY` or `UNAVAILABLE`, which keeps the server assigned (Section 5.6, issue #3697). The refusal is recorded once the Worker has answered, so nothing of that snapshot is in flight, and again on every refused retry, so each retry waits this grace rather than the full one; the retry only takes the snapshot again, and the server is released only once one settles. It is superseded and lost on an API restart like the record above. The same grace also applies to a stop's final snapshot that a reconnect retired, with the Worker back on a new session before the API read it disconnected, which also keeps the server assigned (Section 5.6, issue #4007). The Worker sends nothing more of that snapshot, though the data plane may still commit a body of it that it holds. The reconnect's registration marked the server `unknown` (issue #4463), unless it reads `crashed`, so the retry sends the stop again, which is safe as the Worker answered the stop or reported the process gone, and takes the snapshot on its `SERVER_NOT_FOUND` answer; a `crashed` server gets the snapshot again. A snapshot that fails waits for that upload ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5.1). A final snapshot lost to a drop the API saw still waits the full `grace_seconds` from the drop. Must be positive. |
| `reconciler.backoff_base_seconds` | `30` | | Base of the per-server exponential backoff after a failed re-dispatch; the wait doubles per consecutive failure. The count is forgotten once the reconciler has read the server converged (`running` on its assigned Worker, or stopped, released and at rest) on every tick for at least the wait it last applied, however it got there, so a later divergence starts from the base again; a server that crashes again sooner keeps escalating. A start the Worker refuses `BUSY` is not a failure for this purpose — the id is only not free yet, and the same start is accepted once the Worker settles — so it neither counts toward nor clears the backoff and is retried on the next tick. That refusal is what a start meets after a reconnect (a reservation held by a command from the previous session) or over a failed-stop orphan; a start that queues behind an in-flight command on the same session times out instead, which is an ordinary failure and does back off. A start or hydrate the Worker answers `EXPIRED` in time is treated like `BUSY`. That answer means the command waited past its expiry and was not applied ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5, "Expiry"). A start or hydrate the Worker answers `UNAVAILABLE` is not: its Docker daemon did not answer, or a container a failed start left behind could not be ended, and no other command holds the id, so it counts like any other failure. The same split holds for a stop's final snapshot the Worker refuses (issue #3697): `BUSY` is not counted and is retried on the next tick, and `UNAVAILABLE` counts. A start that finds, just before it is sent, that a stop intent has committed, that the server was placed on another Worker, or that a stop, a drain or a failed start's revert has withdrawn the start's intent since the start began, is not sent and is not counted either: the newer transition owns the server ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 5). Nor is a placement, or a re-sent start, that finds no start intent because a stop withdrew it after the tick listed the server. Must be positive. |
| `reconciler.backoff_max_seconds` | `3600` | | Cap on the per-server backoff wait. Also doubles as the slack past `next_eligible_at` that keeps crash-loop damping alive across a slow (modded) boot's `starting` window. That expiry does not apply while the server reads converged; there only the settled wait described under `backoff_base_seconds` forgives the count. A deleted server's count is dropped at once. Must be positive, `>=` `backoff_base_seconds`, and `>= 600` (a smaller slack lets a still-diverged server expire and reset its failure count, re-arming the boot-crash loop). |

### 5.7 JAR-pool garbage collection

The API runs a background reference-counted GC that reclaims pooled server JARs
no live server row references (STORAGE.md Section 3.2). It is gated on the control
plane like the snapshot/reconciler loops, and a platform admin can also
trigger a sweep on demand (`POST /versions/jar-pool/gc`).

Each sweep logs every JAR it reclaims at INFO and ends with one summary line, at
DEBUG when it had nothing to do. A JAR whose delete fails is logged at WARNING and
skipped, and the sweep goes on; five failed deletes in a row end it, with the
summary at WARNING, and a store that gives no answer at all ends it at once. The
plugin-cache and resource-pack GCs do the same (STORAGE.md Section 3.2, "Record
and failures").

The first sweep runs soon after startup, after a random delay, uniform between 0
and min(`jar_gc.interval_seconds`, 600) seconds. Later sweeps follow the interval.
An API that restarts more often than the interval (on every deploy, say) still
reclaims, and API processes that restart together do not all sweep at once. The
plugin-cache and resource-pack GCs, the snapshot scheduler and both prunes follow
the same rule over their own intervals. Two loops differ: the storage sweep loop
waits one full interval (Section 5.15), and the divergence reconciler runs its
first pass at once (Section 5.6).

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `jar_gc.interval_seconds` | `86400` | | Loop resolution: how often the GC wakes to sweep the JAR pool. The pool grows slowly (one entry per distinct resolved JAR), so a daily default is ample. Must be positive. |

### 5.8 Game ports

The API tracks each server's Minecraft game port (DATABASE.md Section 7,
`server.game_port`) and assigns one at create from this range — the lowest free
in-range port, unique deployment-wide — so two servers never collide on a port.
An operator may instead supply an explicit `game_port` in the
create request; it is rejected with 422 when out of range and 409 when already
taken. A delete frees the server's port for reuse. The allocator skips port
25575, the RCON port in every server's `server.properties`, and a create or
update request that asks for it explicitly is refused with 409 like a taken
port.

The API also tracks each server's public Bedrock **UDP** port
(`server.bedrock_port`), allocated from a dedicated window — an
independent namespace from the TCP game-port range (TCP and UDP ports do not
collide) — when the server loads a Geyser plugin and the Bedrock deployment gate
is on (`relay.enabled` + `relay.bedrock_enabled`, Section 5.13).
The default window starts at Bedrock's conventional port 19132 so the first
allocation lands there. Geyser uninstall, a backup restore that leaves no
Geyser, and server delete free the port.

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `ports.range_start` | `25565` | | Lowest assignable game port (inclusive). Must be `1..65535`. |
| `ports.range_end` | `25664` | | Highest assignable game port (inclusive). Must be `1..65535` and `>=` `range_start`. |
| `ports.bedrock_range_start` | `19132` | | Lowest assignable Bedrock UDP port (inclusive). Must be `1..65535`. |
| `ports.bedrock_range_end` | `19231` | | Highest assignable Bedrock UDP port (inclusive). Must be `1..65535` and `>=` `bedrock_range_start`. |

### 5.9 Server memory limits

Operator-configurable memory-limit default and ceiling for per-server
allocations. Both default to unset (the built-in defaults apply). Surfaced to
clients via `GET /api/meta` so the create wizard can pre-fill and cap the value.

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `memory_limit.default_mb` | *unset* | | Application-wide default memory allocation (MiB) for new servers when the create request omits `memory_limit_mb`. `None` (unset) leaves the server's limit unset, so it runs under `max_mb` when that is set and with no limit otherwise. Must be at least 512 MiB; must not exceed `max_mb` when both are set; must not exceed the built-in ceiling (1 TiB) when `max_mb` is unset. |
| `memory_limit.max_mb` | *unset* | | Operator-configurable ceiling that overrides the built-in 1 TiB maximum. A server with no `memory_limit_mb` of its own runs under it, and placement counts it at it (issue #4772). A stored `memory_limit_mb` above it, saved before it was lowered, runs and counts at it too: the stored value is kept, and the API logs a WARNING naming the server, the stored value and the ceiling at each such start (issue #5042). That is read at each start, not stored on the server, so a change of `max_mb` reaches every server at its next start. A server running when `max_mb` changes keeps the limit it started with until it is stopped and started: a Restart replays that start and does not apply the new ceiling. Meanwhile, after an API restart, placement counts that server as if it had started under the new ceiling. `None` (unset) keeps the built-in ceiling, and a server with no `memory_limit_mb` runs with no limit. Must be at least 512 MiB. |

### 5.10 Observability

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `log.level` | `info` | | Log verbosity: `debug`, `info`, `warning` or `error`. Any other value, `warn` included, stops the API at startup. |
| `log.format` | `json` | | Structured-log format; `json` keeps logs machine-parseable (REQUIREMENTS.md NFR-OBS-1). `text` prints `LEVEL logger message` followed by the same structured fields and correlation ID as `key=value`. |

Both formats also carry uvicorn's own server and access lines and Python's
warnings (logger `py.warnings`), which therefore go to stderr with every other
line. An access line carries its request's correlation ID, like every line the
API writes while it handles the request: the client's `X-Correlation-ID`, or
else one the API makes up and returns in that response header. `log.level` does
not filter uvicorn's lines: uvicorn keeps its own loggers
at `INFO`. It does filter the warnings, which are `WARNING` records, so
`log.level=error` drops them. Under uvicorn's `--reload` or `--workers`
supervisor (`api/README.md`) the parent process never builds the app, so its own
lines keep uvicorn's format; the image's entry point uses neither. A warning
raised before the app is built keeps Python's plain format, such as the one
uvicorn raises for `--ws websockets`. The operator commands
(`integrity_sweep_cli`, `store_claim_cli`) log through the same handler, at the
same `log.level` and `log.format`.

Neither format writes a control character raw, so text a client controls (a
crafted URL path, a header, a filename) cannot put a terminal escape sequence or
a fake record into the log. `json` escapes them as JSON does, and writes every
other non-ASCII character as `\uXXXX` too. `text` writes every C0 control (CR,
LF and TAB included), DEL and C1 control on a record's line, fields included, as
a visible escape (`\x1b`, `\n`, `\x85`), so each record starts exactly one
line. It does the same (`\u2028`, `\u202e`) for the line and paragraph
separators U+2028 and U+2029, which some readers break a line on, and for the
bidi controls U+061C, U+200E, U+200F, U+202A to U+202E and U+2066 to U+2069,
which reorder the rest of a line. Other text, such as a no-break space, U+3000
or a zero-width joiner, is written as is. A backslash is not escaped, so `\x1b`
in a line can also be those four characters as sent. A traceback keeps its line
breaks and escapes every other character above. One residual remains in `text`:
a line break inside an exception's own message (or note) still starts a new line
in its traceback, because nothing tells it apart from the traceback's own
breaks. Use `json`, the default, where one record must be one line. The Worker
and the relay make the same guarantee for their own logs (Section 6.4).

The Prometheus exposition is served on a **separate HTTP listener**, never on
`server.http_port`: the bundled `cloudflared` service forwards the
whole public hostname to `api:8000` and path-scopes nothing, so a route on the
API's HTTP port is a route on the internet. Off by default, like the relay's
metrics endpoint ([`RELAY.md`](RELAY.md) Section 13) — a deployment that does
not scrape binds no second port at all. When enabled, the listener serves
`GET /metrics` and nothing else, and writes no access line for a scrape.

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `metrics.enabled` | `false` | | Whether to bind the Prometheus exposition listener. `false` binds nothing and the exposition is unavailable in this process. |
| `metrics.host` | `0.0.0.0` | | Bind address for the exposition listener. IPv4 or IPv6 literal, same forms as `server.host` (a `:` selects `AF_INET6`). See the bind-address note below before changing it — and before assuming the default is safe on your topology. |
| `metrics.port` | `9090` | | Port for the exposition listener. Must be 0..65535; `0` binds an OS-assigned ephemeral port. Matches the relay's `metrics.listen` port so one scrape config can address both — see the collision note below. |

**The bind address is not the control.** `metrics.host` defaults to `0.0.0.0`
rather than the relay's `127.0.0.1` because the API's canonical deployment is a
container: loopback there means "reachable only from inside the API container",
so no sibling service on `mcsd` — the control-plane network, which is where a
scraper runs — could ever scrape it. What keeps the endpoint private is that `compose.yaml`
never publishes the port and that the tunnel's public hostname is mapped to
`api:8000`. This mirrors `server.host`, which binds `0.0.0.0` in the container
for the same reason. The relay differs because it *is* an edge process with
published host ports, so loopback genuinely is its boundary.

**Which topology carries the operator obligation.** Only one of them:

- **Under compose, enabling the listener exposes nothing extra.** The port is
  absent from the `api` service's `ports:` list, so the bind is confined to the
  container's network namespace. `API_HTTP_BIND_IP` does not change that — it
  interpolates only into that `ports:` list, and there is no metrics entry, so
  `API_HTTP_BIND_IP=0.0.0.0` adds no second reachable port. Keep `metrics.host`
  at `0.0.0.0` here; narrowing it only breaks scraping.
- **Outside compose** (bare metal, systemd, any direct run — where
  `API_HTTP_BIND_IP` has no meaning at all), `0.0.0.0` genuinely is a **second
  network-reachable port** the moment `metrics.enabled=true`, and a reverse
  proxy in front of the HTTP port does not cover it. Set `metrics.host` to
  `127.0.0.1` (same-host scraper) or to a private interface, or firewall the
  port (SECURITY.md Section 5).

**Port collision with the relay on a single native host.** The API binds
`0.0.0.0:9090` and the relay binds `127.0.0.1:9090` by default, so co-locating
them *natively* is a real collision. Under compose they are separate containers
(`api:9090`, `relay:9090`) and never collide, which is why the shared default is
worth keeping. When they do collide, whichever binds second logs `metrics
listener bind failed; continuing without the metrics endpoint` and serves no
exposition — the process itself keeps running (the bind is deliberately
non-fatal). Move one of the two in that topology.

The OpenAPI schema and the docs pages are served on `server.http_port`, so the
tunnel publishes them whenever they are mounted. They are **off by default**
(issue #2568): the schema is the complete route inventory. That helps in
development, and in production it mostly helps an outside caller decide where to
probe (SECURITY.md Section 5). `compose.yaml` forwards `MCD_API_DOCS__ENABLED`.

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `docs.enabled` | `false` | | Whether to mount `/api/openapi.json`, `/api/docs`, `/api/redoc` and their `/api/docs-assets/*` static assets. `false` mounts none of them, and those paths return the ordinary `/api` 404. `make openapi-gen` reads the schema in-process and does not need this. |

### 5.11 Web UI serving

The API can serve the built browser UI (`webui/dist`) from its own origin with an
SPA fallback — no reverse proxy, no CORS, no separate service (WEBUI_SPEC 7.7).
The compose `api` image builds the SPA and sets this to
`/app/webui/dist`; in development the key is left unset (Vite serves the UI and
proxies the API).

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `webui.dist_dir` | *unset* | | Directory of the built SPA to serve at `/`. When set, the API mounts it after every router (so API routes and WS endpoints take precedence) and falls back to `index.html` for unmatched paths so deep links/reloads resolve. Must be an existing directory containing `index.html`; otherwise startup fails fast. When unset, nothing is mounted. |

### 5.12 Plugin-cache garbage collection

The API runs a background GC that reclaims cached plugin/mod blobs no
`server_plugin` row references. It starts whenever the plugin cache store
exists (object backend only), whether or not the control plane is enabled:
plugin installs work without the control plane, so the GC must too.

Its first sweep follows the JAR-pool GC rule (Section 5.7): a random delay,
uniform between 0 and min(`plugin_cache_gc.interval_seconds`, 600) seconds after
startup. Later sweeps follow the interval.

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `plugin_cache_gc.interval_seconds` | `86400` | | Loop resolution: how often the GC wakes to sweep the plugin cache. The cache grows slowly (one entry per distinct plugin blob), so a daily default is ample. Must be positive. |

### 5.13 Game-ingress relay

The game-ingress relay ([`RELAY.md`](RELAY.md)) lets players join at
`<slug>.<base_domain>` with no port. It is **config-selectable and default off**
([`RELAY.md`](RELAY.md) Section 9): with `relay.enabled=false` (the default) single-host
operators use the direct path with no additional setup. When enabled, the API
serves `RelayService` on the gRPC listener (`server.grpc_port`) alongside
`WorkerService`, exposes `join_hostname` on server responses, and runs the
session prune loop. `relay.credential` and `relay.base_domain` are both
required when enabled, enforced fail-fast at the edge (a blank value is treated as
missing, per the secret-blank rule above).

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `relay.enabled` | `false` | | Master switch: serve `RelayService`, expose `join_hostname`, and run the prune loop ([`RELAY.md`](RELAY.md) Section 9). |
| `relay.credential` | *required when enabled* | secret | Shared credential the relay must present (`authorization: Bearer <credential>` metadata) to authenticate its gRPC calls (REQUIREMENTS.md NFR-SEC-1). A **separate** credential from `control.worker_credential` so relay and Worker credentials rotate independently ([`RELAY.md`](RELAY.md) Section 6). Printable ASCII characters only, like `control.worker_credential`. |
| `relay.base_domain` | *required when enabled* | | Routing domain (e.g. `mc.example.com`); used to build `join_hostname` (`<slug>.<base_domain>`) and returned to the relay on `Register` ([`RELAY.md`](RELAY.md) Sections 3, 6). Must be a hostname alone, with no scheme, port or wildcard; a leading or trailing dot is dropped. |
| `relay.game_port` | `25565` | | The relay container's published game-listener host port ([`RELAY.md`](RELAY.md) Section 13): the port players join on (fixed at 25565 to keep joins port-less). When the relay is enabled the allocator excludes any of these relay ports that fall inside the assignable game-port range so a server is never assigned a port the relay already holds on the host. Must be 1..65535. |
| `relay.tunnel_port` | `25665` | | The relay container's published tunnel-listener host port ([`RELAY.md`](RELAY.md) Section 13): the Worker dial-back tunnel endpoint. When the relay is enabled the allocator excludes it like `relay.game_port`. Must be 1..65535. |
| `relay.bedrock_enabled` | `false` | | Bedrock ingress capability. With `relay.enabled`, a server is Bedrock-joinable while it loads a Geyser: a copy that is enabled and whose side is not `client` (issue #5867). Such a copy -- via an install, a catalog install, an enable, a side change, a ZIP import, a modpack or a backup restore -- allocates the server's `bedrock_port` from the dedicated UDP window (Section 5.8), and so does the API's start for a server without one. Server responses surface `bedrock_address` / `bedrock_port`, and a start opens the tunnel, only while the server is joinable: with every copy disabled or client-only the port stays allocated, but the fields go null and no tunnel opens. `GET /api/meta` reports the combined gate as `bedrock_enabled`. Off: nothing is allocated, the fields stay null, and no tunnel opens for a port allocated earlier. |
| `relay.bedrock_tunnel_port` | `25675` | | The relay container's published Bedrock tunnel (QUIC) **UDP** listener host port. When the Bedrock gate is on, the allocator excludes it from the assignable Bedrock window like `relay.game_port` / `relay.tunnel_port`. Must be 1..65535. |
| `relay.session_retention_days` | `90` | | `game_session` prune window in days ([`RELAY.md`](RELAY.md) Section 8). The prune runs hourly, the first time after a random delay of up to 600 seconds from startup, and only while `relay.enabled` is on: with the relay off, no row is pruned. Must be positive. |

### 5.14 General scheduler

The API runs the general-scheduler runner, which polls
the `schedule` table for due per-server actions (console command / start / stop /
restart / backup) and dispatches them through the existing lifecycle, command,
and backup use cases. Like the snapshot loop it is gated on the control plane
(`control.enabled`) — a scheduled action needs a Worker channel. This only tunes
the poll cadence; the schedules themselves are per-server rows.

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `schedule.tick_seconds` | `20` | | Loop resolution of the scheduler runner: how often it wakes to poll `next_run_at` over enabled schedules. Fine because a schedule can fire as often as every minute (the domain interval floor). Must be positive and at most 300, the runner's fixed late-run grace. A non-backup occurrence more than 300 s late is skipped, as a `skipped` run with the detail `occurrence too stale`, only on the first tick after a start of the API, or when it came due before the previous tick began. One that waited for a free slot of the cap on long runs is not stale, however long it waited. One that came due while an earlier run of its own server was in flight is judged as if it came due when that run ended, so the wait for that run never makes it stale, but a delay after the run, such as a database outage, can. The cap of 300 keeps the first tick, one `tick_seconds` after the start, from skipping an occurrence that came due while the API was already up. Player warnings on stop/restart schedules key off this cadence too, in a pass of their own beside the tick, so a long scheduled action on any server (a backup, or a stop's final snapshot) does not delay them. Their send grace is derived as max(60 s, `tick_seconds`), so a warning fires at worst one tick late, always strictly before the action, unless a warning pass itself runs long on a Worker slow to answer, or the server is mid-transition at the warn instant (a restart in flight): that warning goes out once the server runs again within the grace. A warning offset smaller than the tick may be skipped entirely — logged, never silent. |
| `schedule.shutdown_drain_seconds` | `0` | | How long an API shutdown waits for the scheduled runs in flight, a backup for one, before it cancels them (issue #4109; see below). The default, `0`, cancels at once; must not be negative. A non-zero drain needs the api service to have a `stop_grace_period` in `compose.yaml` above the drain, the 5 s a cancelled backup may spend deleting its archive, and the teardown; the bundled `compose.yaml` deliberately sets none, so Docker kills the API 10 s after the stop (see "The shutdown budget" below, and [`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 9). A kill mid-drain runs no cleanup. A test fails if the default and the 5 s ever reach the api's grace. |

**Schedules of one server due in the same tick** (issue #4806). A server's
due schedules run one after the other. A `command` or `backup` runs before a
`start`, `stop` or `restart` of the same server that the same tick found due,
even when that one came due first; otherwise they run in due order, then by
schedule id. So a backup and a restart both set for 04:00 take the backup
first, then restart. The order covers one tick only. A start, stop or restart
returns with the server starting or stopped, so a backup that comes due at a
later tick, while the server is still starting from a restart, is recorded as
a `skipped` run with the detail `server transitional`, and is not notified.

**A long run holds only its own server** (issue #5947). The runner polls every
`schedule.tick_seconds` whether or not earlier runs have ended. A server's due
schedules run one after the other; while they run, that server's later
schedules wait, and run when they end. The occurrences of a frequent schedule
that pass meanwhile run once, late, with one run row. Other servers' schedules
start at their own time. At most 4 starts, stops, restarts and backups, a
backup's retry included, are in flight at once across all servers, and a fifth
waits for one to end. A `command` does not count. A backup's retention prune is
part of its run: a prune that stalls, as on a slow object store, holds back its
own server's schedules and takes one of the 4 places, and holds back no other
server's (issue #5963).

**A backup of a server that has not changed** (issue #4083). The store
generation moves when a publish (a snapshot or a restore) or an at-rest
write (a file edit, an upload, a plugin change) changes the store, and also
when one fails after its generation bump ([`STORAGE.md`](STORAGE.md) Section
4.4), which can cost one extra archive. A due
`backup` occurrence on a server at rest whose store is still at the generation
of the server's newest scheduled backup, whichever schedule took it, writes no
archive, since it would hold the same bytes. A scheduled backup a check has since
found `unreadable` or `quarantined` does not count, so the newest one that is
neither is compared, and with none the occurrence writes an archive. A skip is
recorded as a `skipped` run with the detail `unchanged`, and the schedule
advances; no retention prune follows. Only scheduled backups count: a manual
backup always writes an archive, and does not stand in for a scheduled one. A
running server is never skipped this way, because its world changes before a
snapshot moves the generation. Rows from before this rule carry no generation,
so the first scheduled run after the upgrade writes one archive. Deleting the
newest scheduled backup makes the next run write one again.

**A backup while the store is low** (issue #4151). A due `backup` occurrence
that would write an archive writes none while the store's capacity level is
`low`, below 10% free ([`STORAGE.md`](STORAGE.md) Section 7.5). The check comes
after the one above, so a server at rest that has not changed is still recorded
`unchanged`; a running server's snapshot is taken first, as for every scheduled
backup. The skip is recorded as a `skipped` run with the detail `storage low`,
and the schedule advances; no retention prune follows. The one-shot retry of a
failed backup is skipped the same way. At the level `unknown`, with no probe
or no recent reading, the backup runs. Manual and uploaded backups always run.
The 10% is a constant. Unlike every other skip, this one is notified: the first
`storage low` skip of a schedule sends a `schedule_skipped` notice
([`../ui/WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 2.6), and later ones stay
silent until the schedule records any other outcome. That state is kept in
memory, so an API restart may send the notice once more.

**A backup on a server a stop still holds.** A stop keeps its Worker assigned
until the final snapshot settles, and an archive taken before then would lack
that snapshot (REQUIREMENTS.md Section 6.9). A due `backup` occurrence on such a
server is deferred: no run row, `next_run_at` stays, and each tick tries it
again. One INFO line marks the start of the deferral. An edit that changes
neither the cadence, the timezone nor `enabled`, such as a rename, keeps
`next_run_at`, so it does not drop an occurrence that is due or deferred.

The deferral is bounded by `reconciler.grace_seconds` (Section 5.6), because the
row can stay held for as long as the Worker refuses the snapshot. The grace
outlasts the stop's own final snapshot: `create_app` logs a boot `WARN` when it
does not exceed `control.snapshot_timeout_seconds` (Section 5.1, note ³), though
nothing enforces it. It does not outlast every snapshot. Once the grace lapses,
the reconciler's recovery for a held row takes a final snapshot of its own and
only then clears the assignment, from 660-720 s after the stop at the defaults
and up to `control.snapshot_timeout_seconds` later. So a backup that comes due
just as a stop's snapshot wedges is skipped once, at about 680 s, where a longer
wait would have produced a late backup. That costs one visible `skipped` run and
no data; tying the bound to the snapshot timeout as well would add more than it
buys.

The bound is timed from the first deferral, not from the due instant, so a
backup that is already late still gets the whole window. Once a deferral passes
it, the occurrence is recorded as a `skipped` run with the detail
`server_assigned`, one WARNING line is logged, and the schedule advances to its
next occurrence, which gets a window of its own. A pending backup retry is
deferred and bounded the same way, but its skipped run leaves `next_run_at`
alone. An occurrence skipped this way takes a pending retry with it only when
that retry is already due, since it would meet the same hold. A retry not yet
due stays armed and runs at its own time. When the skip could not be recorded,
the next tick gives the retry back unless the skip's row exists. The window is
kept in memory, so an API restart starts it over.

**An action on a server that has not run since an API restart** (issue #5810).
A start of the API marks every assigned running server `unknown` until its Worker
reports it, which can take longer than the runner's first tick does. A Worker that
restarted too then reports the server `stopped`, and the reconciler starts it again
after its grace (Section 5.6). So a due `backup`, `command`, `stop` or `restart` of
a server that is meant to run, and that has not been observed `running` since the
API started, is deferred like a held backup, under the same bound: no run row, and
`next_run_at` stays. It runs once the server is `running`. Past the bound it is
recorded as a `skipped` run with the detail `server transitional` for a backup and
`server not running` for the others. An action other than a backup ends sooner, as a
stale one: 300 s after its due instant. The bound covers the reconciler's short
grace, `held_start_grace_seconds`, and the boot. A server that waits the full
`grace_seconds`, since its Worker no longer holds a fresh enough working set, starts
too late for it. Three servers are not waited for: one that ran since the API
started and then failed, one its Worker reports `unknown`, as after a failed stop,
and one whose crash the reconciler does not restart.

**An API shutdown during a scheduled run** (issue #4109). The shutdown first
stops the runner taking ticks, then waits up to `schedule.shutdown_drain_seconds`
for the runs in flight, while the database, the storage and the Worker sessions
are still up. By default the drain is 0, so the runs in flight are cancelled at
once. Every run a tick has started goes on, a server's later schedules, a due
backup retry and a run waiting for a slot included; no further tick is taken.
One INFO line marks the start of the drain and one its end. A run that finishes
in time is recorded as usual: a backup leaves its archive, its row and its run.
The runs still going when the drain runs out are cancelled, with one WARNING
line. A cancelled run is not recorded, so the occurrence is due again on the
next boot: a backup runs once more, and any other action only within the 300 s
late-run grace. A backup the drain cancels leaves no row unless its row's
COMMIT was already sent:

- Before the COMMIT is sent, the backup deletes the archive it wrote, in a
  delete shielded from any later cancellation and bounded at 5 s. A delete that
  fails or runs out is logged, and leaves an archive with no row for the
  row-less archive reclaim (Section 5.15). So does a backup that had already
  failed for another reason and was deleting its archive when the cancel came:
  that delete is not shielded, so the cancel stops it.
- During the archive write, there is nothing to delete yet. The object store
  aborts its upload. On the fs backend the write's thread runs on to its end,
  and, if the thread ends within the 300 s executor join, its archive is then
  deleted: the process waits up to those 300 s for that thread before it
  exits. A kill before that leaves a `.backup.*.tmp` spool, which the storage
  sweep removes, or, once the thread has renamed the archive into place, an
  archive with no row for the row-less archive reclaim.
- Once the COMMIT is sent, the archive is kept, since the COMMIT may have
  applied.

**The shutdown budget** (issue #4185). The api service deliberately has no
`stop_grace_period` in `compose.yaml` (issue #2934, kept by Decide #4185), so
Docker kills the API 10 s after its `SIGTERM`, and a kill runs no cleanup. With
the defaults, the shutdown fits in those 10 s. Its steps run in this order:

| Step | Bound |
|---|---|
| uvicorn stops accepting connections, asks the open ones to close, and waits for the HTTP requests still open | about 0.2 s, plus any request still open, which it sets no limit for |
| The schedule drain | `schedule.shutdown_drain_seconds`, `0` by default |
| A backup the drain cancels deletes its archive | 5 s |
| The metrics listener stops, when `metrics.enabled` | 5 s |
| The other background tasks are cancelled, the retention prunes that policy writes started among them, and the gRPC server stops with every RPC aborted | milliseconds |
| The Worker sessions' teardowns finish ([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 4.4) | 1 s, then 2 s for the ones cancelled at 1 s to settle |
| The engines are disposed | milliseconds |
| The API process lock is released, last ([`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 4) | milliseconds |

With the defaults the bounded waits add up to 8 s: the 5 s, then the
teardowns' 1 s and 2 s. That leaves 2 s for uvicorn's own steps and a margin. A
test in the api suite runs the teardowns' wait at these bounds and fails if,
after the default drain and the 5 s, it leaves less than 1 s of the api's
grace. The budget does not cover an HTTP request still open
after the stop, the metrics listener, a database that stops answering (a
cancelled backup or retention prune then also waits up to 5 s for its
lifecycle lock's release, and 2 s more to close that connection, and the API
process lock's release waits the same), or the fs archive write's thread above.
A kill during that last release is harmless: the process's end closes the
lock's connection, and PostgreSQL frees the lock once it sees that.

A `PUT …/backups/retention` answers once the policy is committed, and the
prune it starts runs on in the background (issue #4168). The shutdown cancels
such a prune rather than wait for it: the backups it has yet to delete are left
for the next prune, after the next successful scheduled backup or policy write.

To let a scheduled run finish instead, set `schedule.shutdown_drain_seconds`
and give the api service a `stop_grace_period` above the drain plus 5 s plus the
teardown, as [`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 9 describes.

### 5.15 Crash-recovery storage sweep

The API runs the backend-agnostic crash-recovery sweep — GC of orphan
staging/snapshot prefixes plus orphan in-progress multipart aborts
(STORAGE.md Section 4.3) — on an interval, not just once at startup. Started
**unconditionally** for both storage backends (not gated on the control plane),
mirroring the one-shot startup sweep. A pass that overlaps a live publish keeps
the snapshot that publish is still filling (STORAGE.md Section 4.3). The
resource-pack GC (STORAGE.md Section 4.3) runs on the same cadence, on the object
backend only.

After the startup sweep, and after each pass of the sweep loop, the API runs the
**row-less backup archive reclaim** (STORAGE.md Section 4.3), on both backends.
It deletes each live server's backup archives that no backup row names, once
`storage_sweep.rowless_archive_grace_seconds` has passed since the first pass
that saw them with no row (issue #4171). Such an archive is what a crash, or a
failed cleanup, leaves between a backup's archive write and its row. It is also
what a false NotFound of the dangling-row repair leaves, and what a database
restored to an earlier point has no row for. The time each was first seen is
kept in the database (DATABASE.md Section 8), so a restart does not reset it,
and an archive as old as its backup still gets the whole grace once it loses
its row. A pass that finds a row naming the archive again drops that time, so
the grace starts over if it loses the row again. Each deletion runs under the
server's lifecycle lock, after the rows are read again, and a busy server is
skipped until the next pass. The grace must be longer than any backup, created
or uploaded, takes to write: it is what spares the archive of a backup that
lost its lifecycle lock mid-write and has not recorded its row yet. A reclaim
that fails at startup is logged and the API still starts. Under a deleted
server, the reclaim deletes each archive except the one `DeleteServer` kept,
which its `kept-backup.json` record names (STORAGE.md Section 2.1), once it is
older than the same grace by the store's last-modified time. Such an archive is
one a backup that lost its lifecycle lock wrote after the delete, so it never
had a row to lose. Its age is the API's clock minus the store's time, so the
grace must also exceed how far the API's clock runs ahead of the store's. A
server deleted before the record existed is skipped, with an INFO line on each
pass.

The sweep loop's first pass comes one full interval after startup, because the
one-shot startup sweep and reclaim have just run. The resource-pack GC's first
pass follows the JAR-pool GC rule (Section 5.7): a random delay, uniform between
0 and min(`storage_sweep.interval_seconds`, 600) seconds after startup. Later
passes of both follow the interval.

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `storage_sweep.interval_seconds` | `86400` | | Loop resolution: how often the sweep wakes to reclaim orphan staging/snapshot prefixes, abort orphan in-progress multipart uploads and reclaim row-less backup archives, and how often the resource-pack GC wakes to reclaim stored packs no row names. A daily default matches the sibling GC loops and bounds accumulation without a restart. Must be positive. |
| `storage_sweep.rowless_archive_grace_seconds` | `604800` | | How long the row-less archive reclaim keeps a live server's backup archive that no row names, from the first pass that saw it with no row (7 days by default). The time is kept in the database, so a restart does not reset it; a row naming the archive again does. Under a deleted server, how old every archive but the one its delete kept must be, by the store's last-modified time. Must be longer than any backup takes to write, plus how far the API's clock runs ahead of the store's. Must be positive. |

---

## 6. Worker configuration

The Worker is stateless and replaceable (REQUIREMENTS.md FR-WRK-4); its
configuration tells it **where the API is**, **how to authenticate**, **what it
can run**, and **where its scratch space is**.

### 6.1 API connection and authentication

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `api.grpc_endpoint` | *required* | | Address of the API control-plane gRPC server the Worker dials to open its persistent stream (REQUIREMENTS.md Section 5.1). Must be `host:port`, with no scheme and a port from 1 to 65535. |
| `api.credential` | *required* | secret | The Worker's credential for authenticating to the API (REQUIREMENTS.md NFR-SEC-1, FR-WRK-1). Printable ASCII characters only, like `control.worker_credential` (Section 5.1). |
| `api.tls.ca_file` | *required¹* | | Path to the CA bundle used to verify the API's control-channel TLS (REQUIREMENTS.md NFR-SEC-1). |
| `api.tls.insecure` | `false` | | When `true`, dial the control channel in plaintext (no TLS); the Worker logs a `WARN` at startup. Use it for local development, or on a private network whose only members are first-party services. The latter is the shipped compose stack's posture, where the Worker dials `api:50051` on `mcsd`. Never for a Worker on another host (CONTROL_PLANE.md Section 2, DEPLOYMENT.md Section 8, SECURITY.md Section 6). Required to opt out of TLS when `api.tls.ca_file` is unset. |
| `api.tls.client_cert_file` | — | | Path to the client certificate the Worker offers when it dials the API over TLS, on the control channel and for data-plane transfers. The API does not verify client certificates (server-side TLS only; `api.credential` authenticates the Worker), so the pair matters only to a TLS-terminating proxy in front of it that asks for one. Read at startup when `api.tls.ca_file` is set: the Worker refuses to start on a pair it cannot read. Must be set together with `api.tls.client_key_file` (or neither); a half-configured pair fails config validation, naming the missing half. |
| `api.tls.client_key_file` | — | secret | Path to the private key of that certificate (see `api.tls.client_cert_file`). |
| `worker.id` | *(auto)* | | Stable identifier the Worker registers under. **Must be a UUID**: the API persists a server's assigned worker as a UUID column, so registration rejects a non-UUID id with `INVALID_ARGUMENT` (and the Worker fails config load if an explicit `worker.id` is not a UUID). The API accepts any spelling Python's `uuid.UUID` parses (uppercase, no hyphens, braces, a `urn:uuid:` prefix) and canonicalises it to the lowercase-hyphenated form at registration, so the Worker still matches its stored assignments and drain (issue #3542); the shipped Worker itself accepts an explicit `worker.id` only in the 36-character hyphenated form (either case). When unset, the Worker generates a UUIDv4 on first boot, persists it at `<worker.scratch_dir>/worker-id` (mode `0600`), and reuses it on later restarts so identity stays stable. A Worker that loses its persisted id (a wiped scratch dir) registers as a brand-new Worker. Rows still assigned to the old id stay assigned to a Worker that never reconnects: the disconnect marks them `unknown` (a crashed one stays `crashed`), and nothing re-places them. Move each as Section 5.6 ("A Worker that never reconnects") says: the first stop answers `503` and releases nothing; a second stop, or the reconciler once `reconciler.grace_seconds` lapses, releases it, and a start then places it on another Worker, except a server pinned to the old id, whose start is refused until a platform admin changes its pin. |

¹ `api.tls.ca_file` is required **unless** `api.tls.insecure=true`; a blank value
counts as unset (the secret-blank rule of Section 3, which the Worker applies to
every required key and to the `api.tls.client_*` pair as well). With neither
set, configuration validation fails fast at startup; with `api.tls.insecure=true`
the Worker dials plaintext. Production must set `api.tls.ca_file`, except on the
shipped compose stack's private first-party network (the `api.tls.insecure` row).

### 6.2 Advertised capabilities

The Worker advertises its capabilities at registration (REQUIREMENTS.md
FR-WRK-1); these feed the API's greedy placement filter (FR-WRK-3).

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `worker.drivers` | *(required)* | | `ExecutionDriver` set this Worker offers (Section 4). `container` is the only shipped driver and it requires `driver.container.images`, so there is no zero-config default: the set must be supplied and must be non-empty. Advertised as a capability. |
| `worker.max_servers` | `0` | | Cap on the servers placement puts on this Worker: once its assigned servers meant to run, plus its placements in flight, reach the cap, placement leaves it out. `0` means no cap. |

The concrete capability message on the wire is defined in `proto/`; this
section fixes only what the operator configures.

### 6.3 Execution and scratch

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `worker.scratch_dir` | *required* | | Local scratch directory where the Worker hydrates a server's working set and runs it (REQUIREMENTS.md FR-DATA-4); the `WorkingDir` Port's root (ARCHITECTURE.md Section 5.2). Each scratch directory belongs to exactly one Worker process: sharing one between Workers is unsupported, and nothing enforces it. It also holds `.generation-key` (mode `0600`), the key the Worker signs each working set's generation marker with, created on first boot. Losing it costs every held server one hydrate; a key that cannot be used, or cannot be created, is logged at `ERROR` with its remedy and never replaced, and no marker is believed (every held server is advertised at generation 0) until the cause is fixed and the Worker restarted ([`STORAGE.md`](STORAGE.md) Section 8). |
| `driver.container.docker_host` | *(daemon default)* | | Docker daemon endpoint when the `container` driver is enabled. Only a `unix://` socket is supported; empty uses the daemon's default socket. |
| `driver.container.images` | *(empty)* | | Map of Java **major version** to the base container image providing that JRE; the `container` driver picks the image matching a server's Minecraft version by the version→major bracket table below (REQUIREMENTS.md FR-EXE-5, ARCHITECTURE.md Section 7.3). **Required** when `worker.drivers` advertises `container`. See below. |
| `driver.container.game_bind_ip` | `127.0.0.1` | | Host interface the `container` driver publishes each server's **game** port on. The default is loopback-only; set `0.0.0.0` to accept players from outside the host (the firewall then governs exposure). The bundled `compose.yaml` sets it from `MCD_WORKER_GAME_BIND_IP` in `.env`, `0.0.0.0` when unset. Must be a valid IP address. RCON always stays on loopback regardless of this value. |
| `driver.container.network` | *(empty)* | | User-defined Docker network the `container` driver attaches each MC container to. Empty (default): containers run on the default bridge, and RCON and Geyser's UDP port (`19132/udp` in the container) are published to the host loopback, each on a port the Docker daemon assigns per server; the Worker dials RCON, and its Bedrock tunnel sends Bedrock players' datagrams, to those ports ([`BEDROCK_TUNNEL.md`](BEDROCK_TUNNEL.md) Section 2). When set — the containerized-worker topology — the driver attaches MC containers to this network, **drops** both host publications, and dials RCON and Geyser at the container's name over the network (the network's container-name DNS resolves it). The game-port publication is unchanged either way. **Must be a *user-defined* network** (`docker network create …`): the default `bridge` has no container-name DNS, so the RCON dial would silently fail. The value is not validated against the daemon at config load. |
| `driver.container.user` | `25565:25565` under a root Worker; the Worker's own `uid:gid` otherwise | | Numeric `uid:gid` the `container` driver runs every MC container as — the launch container and the Forge install container — and hands the server's working set to before each container create (a recursive `chown` of whatever that user does not already own), so the server can write its world, logs and config (SECURITY.md Section 6, "Container hardening"). Uid `0` and names are rejected. A Worker running as **root** (the shipped compose topology) can read, snapshot and delete what any uid wrote, so any unprivileged `uid:gid` works; the default is a fixed id with no account behind it. A Worker running **unprivileged** can only run servers as itself: leave the key unset — setting it to anything but the Worker's own `uid:gid` is a startup error. The same user must not be shared with a service whose data the servers should not own (the `api` and `relay` images run as `10001`). |
| `driver.container.log_max_size` | `50m` | | Size at which each MC container's `json-file` log rotates. The `container` driver sets the log driver, this size and `driver.container.log_max_file` on every container it creates, the launch container and the Forge install container alike, so they take precedence over the Docker daemon's `log-driver` and `log-opts` ([`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 4, "Container log rotation"). A positive integer plus `k`, `m` or `g`, in either case, of at least `1m`; Docker reads the units as decimal, so `1000k` is the same 1,000,000 bytes. Anything else, `-1` (unlimited) included, is a startup error, and so is a size of 2^63 bytes or more, which Docker refuses. The Worker reads each server's console, and the startup-complete line that marks the server ready, through this log. Below `1m` that read can lose console lines as the log rotates, and so that line too: it did at `10k` and `1k` on Docker 29.5.3, hence the floor (issue #4201). A changed value reaches a server when it next starts, which creates its container anew. `compose.yaml` forwards `MCD_WORKER_DRIVER_CONTAINER_LOG_MAX_SIZE` from `.env`. |
| `driver.container.log_max_file` | `5` | | Most `json-file` log files the `container` driver keeps per MC container, the live one included, so a container holds at most `log_max_size` times `log_max_file` of log: 250 MB at the defaults. An integer of at least `2`; anything else, `1` included, is a startup error. The console and the startup-complete line are read through this log too, and with a single file that read can lose lines, as it did on Docker 29.5.3; hence the floor (`log_max_size`, issue #4201). `compose.yaml` forwards `MCD_WORKER_DRIVER_CONTAINER_LOG_MAX_FILE` from `.env`. |

The `container` driver picks a base image per server: `driver.container.images`
maps a Java major version to a base image that provides that JRE (the server JAR
is bind-mounted from the scratch dir and run with the image's `java`). The Worker
maps a server's Minecraft version to a required Java major
(`javaruntime.MajorsFor`, ARCHITECTURE.md Section 7.3) and selects the image for
it; a version with no configured image fails the launch. The API holds the same
table, pinned with the Worker's to `proto/contract/java_runtime.json`, and refuses
a Paper plugin jar that needs a newer Java than every major of the server's
bracket; it reads the table, not this setting. The brackets:

| Minecraft version | Java major |
|---|---|
| ≤ 1.7.9 | 7 |
| ≤ 1.16.5 | 8 (11 as fallback) |
| ≤ 1.17.1 | 16 |
| ≤ 1.20.4 | 17 |
| ≤ 1.21.11 | 21 |
| newer | 25 |

```toml
[driver.container]
docker_host = "unix:///var/run/docker.sock"

[driver.container.images]
17 = "eclipse-temurin:17-jre"
21 = "eclipse-temurin:21-jre"
```

The environment-variable form is a comma-separated `major=image` list:
`MCD_WORKER_DRIVER_CONTAINER_IMAGES="17=eclipse-temurin:17-jre,21=eclipse-temurin:21-jre"`,
with `MCD_WORKER_DRIVER_CONTAINER_DOCKER_HOST` for the daemon endpoint.

The `container` driver names each container deterministically (`mcsd-<server_id>`)
and labels it with this Worker's id (`mcsd.worker.id`), the server id
(`mcsd.server.id`) and the server's Minecraft version (`mcsd.mc.version`, which
the sweep below reads to decode the container's `server.properties` the way that
version's server does). A launch container also carries the RCON port it was
created with (`mcsd.rcon.port`): the sweep's best-effort RCON `save-on` to a
running container dials that port, not the `rcon.port` the server's own code may
since have written to its `server.properties`, and is skipped for a container
without the label (issue #4513). At startup it sweeps and force-removes every container
carrying its own worker-id label before launching any server, then removes a
container after the server exits, and a Forge install container once the install
is over. Each removal waits at most 10 s for the daemon; a container it leaves
behind that is not running is removed when the server next creates a container
under the same name, or by the next boot's sweep. Before it creates a container,
the driver waits at most 10 s for any earlier container of the server to stop
running, and it refuses the start if the daemon does not list them within that
time. Each create call then waits at most 10 s for the daemon. That includes the
create retried after a lazy pull of a missing base image; the pull keeps its own
10 min budget. A container the daemon creates after a create call gave up is
removed the same way as one a removal left behind. Each start call waits at most
10 s for the daemon too. A start that fails is followed by a force-remove of its
container. A start the daemon did not answer, one that timed out included, may
have started the container anyway. If the removal after such a start fails as
well, or is reported already in progress, which the daemon may still fail, the
driver keeps the container's id, and the server's next start deals with it
before creating anything. That start inspects the container. If it is running,
which may be a live server with unsaved world progress, the start stops it the
way the sweep stops a running container (below), for at most 70 s, and then
force-removes it. That stop logs the sweep's `WARN` lines, `sweep:` prefix
included. A container the daemon no longer knows is forgotten. If the inspect,
the stop or the removal fails, the driver keeps the id and refuses the start. A
stop whose SIGTERM request failed but whose kill went through has ended the
container, so the removal follows. A stop cut short sends no kill: the container
keeps running until a later start tries again. A removal the daemon reports
already in progress does not refuse the start, which still waits for the
container to stop running as above, and the id is kept until a later start finds
the container gone. A Worker restart forgets the id; the boot's sweep removes
the container instead. A Forge start passes both checks before it reads the
working set to decide whether Forge is installed, so it never reads what a
container of the server is still writing. Forge counts as installed only while
the record of a completed install is present: `.mcsd_forge_installed` at the
working-set root, which the driver writes once an installer exited 0 and left an
args file or a legacy `forge-*.jar`. It holds the SHA-256 of that installer, and
counts only while it names the installer at the start's JAR relpath, or no
installer is there. It is an ordinary file of the working set, so snapshots and
hydrates carry it. A server without it, or whose installer is another one (a
Forge update), runs the installer on its next start and never launches what its
working set holds; so does one installed by a Worker from before the record
named the installer. A Forge install, the first
attempt or a retry, passes both checks before it removes that record and the
stale install artifacts an earlier install left, and removes nothing when it is
refused ([`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) Section 6, "Forge servers
install on first start"). A NeoForge start, the `neoforge-argsfile` launch mode,
does all of this the same way and keeps the same record: what its install leaves
to launch is the args file under `libraries/net/neoforged/neoforge/<version>/`,
never a legacy jar, and the stale artifact a reinstall removes is the args file
of the NeoForge build it replaces. The commands that touch the working set of
a server with no running instance take the same care. Such a server is busy while the driver
keeps an id for it whose container the daemon still knows or cannot inspect
within 10 s, lists a running container of it, or cannot list its containers
within 10 s. A hydrate first deals with the kept ids the way the next
start would, so a container's shutdown save lands before the pull replaces the
working set, and it is refused if the server still is. A stop's final
snapshot of a stopped server deals with them the same way before it packs, and a
periodic or on-demand one is refused while the server is busy and stops nothing
(issue #4053). These refusals, and a start the
driver refuses for a kept id or a running container, or whose create or start
call the daemon did not answer in time, answer `UNAVAILABLE`
([`CONTROL_PLANE.md`](CONTROL_PLANE.md) Section 7). Unlike `BUSY`, the
reconciler counts a start, hydrate or final snapshot it sent and that answered
so toward its backoff (`reconciler.backoff_base_seconds`), so a leftover it
cannot end is not sent a hydrate or a final snapshot, and with it another
graceful stop, every tick. A refused stop's final snapshot keeps the server
assigned for those retries (Section 5.6). A refused periodic snapshot does not
reach that backoff: it is retried on the server's next interval. The reclaim of a deleted
server's scratch, when the API reports the delete or at registration, deals with the
kept ids like the hydrate, and keeps the scratch while the server is busy. A
registration lists every scratch dir the Worker has, with a working set or not,
so the next one offers it again. A failed start that a reconnect had reported as
`starting` is then reported `crashed` rather than `stopped` while the server is
busy. A Forge or NeoForge
installer's output is followed into
`logs/forge-install.log` for as long as the install runs. Once the installer
exits, the driver waits at most 5 s for the rest of that output, so a stalled log
stream cannot hold back the install's outcome or a stop. The sweep recovers from
a crash that left a server's container behind, but because it removes *running*
containers too, after stopping each gracefully (below), a Worker restart while
servers are up stops those servers. This is the deliberate stateless-worker
posture (the Worker adopts no prior state; the API observes the resulting state
via the Worker's reconnect/status).

The sweep stops a running container the way a graceful stop whose flush failed
ends one (next section). It runs no flush and sends no RCON `stop`: it sends
SIGTERM and waits while the server's shutdown save keeps
writing the world. It sends SIGKILL only after the same 30 s idle window or the
same 360 s cap. The world it watches is the working set bind-mounted at the
container's `/data`, read from the container's mounts. The sweep stops all
running containers at once, so a boot waits at most one cap (plus 10 s of
deadline grace, a 30 s kill call and the remove), not one cap per container.
Each kill logs one `WARN` line,
`sweep: the orphan did not exit after SIGTERM; killing it`, with the same
fields as a stop's escalation. If the Worker is told to shut down during the
sweep, it sends no kill: it logs a `WARN` that it is abandoning the stop, and
the container keeps running until the next boot's sweep. A container with no working-set mount at `/data`
has no world to watch. It gets the old fixed 30 s `docker stop` instead, which
can cut a slow save short, and the sweep logs a `WARN` saying so.

#### Stopping a server: a progress-aware grace

A graceful stop first flushes the world over RCON (`save-off`, `save-all`, then
a wait for the region files to settle; up to 90 s). The wait may use whatever
the RCON commands leave of the 90 s, less 5 s, so it gives up before the flush
does: up to 85 s. A scan of the region files that takes longer than about 3 s
can end the wait up to that scan's length past the 90 s; the stop then still
goes on as below. A scan that fails, other than on an entry that changed under
it, ends the wait at once, since no later scan can settle either: for example a
working set nested deeper than 128 directories (issue #3977). A flush whose wait
ends settled logs `stop flush: working set settled` at `INFO`, with how long
the `save-off` and `save-all` commands took as `save_off_ms` and `save_all_ms`,
each being any wait for another RCON command to the same server to finish (the
Worker sends one at a time per server) plus the command's own round trip; one
that does not logs `stop flush: working set did not settle; stopping anyway` at
`WARN`, with the reason as `error`. If that flush succeeds the container is
killed outright, since the world is already on disk. Otherwise the
Worker asks the server to stop — RCON `stop`, or SIGTERM straight away when RCON
cannot be opened — and Minecraft runs its own shutdown save. Each wait after
`stop` and after SIGTERM lasts **as long as the world's region files keep being
written**, and escalates to the next step (SIGTERM, then SIGKILL) only when:

- the region files have gone **30 s** without a write (the idle window), or
- **360 s** have passed since the stop began escalating (the cap).

The Worker checks for writes every 5 s by comparing the count, total size and
modification times of the working set's `.mca` files. It reads metadata
only, never file contents. A scan that has not answered within one check
counts as a write, so the cap bounds it. A scan that fails, or is incomplete
because an entry changed under it, counts as none, and the next complete scan is
compared with the last one, so the idle window still runs: one that fails every
time, as on a working set nested deeper than 128 directories, would otherwise
hold every stop to the cap (issue #3977). A SIGTERM request that fails is treated as possibly delivered,
so the wait after it follows the same rule. None of these values is
configurable. A hung server writes
nothing, so it is still killed after about 30 s per step, as with the old fixed
grace. A forced stop does not watch the world: it escalates after the idle
window.

**Why stops can take minutes.** Minecraft's `sync-chunk-writes=true` (the
vanilla default) opens region files with `O_DSYNC`. Every chunk the shutdown
save writes then waits for the disk. On a host whose synchronous 4 KiB writes
took ~124 ms, a small vanilla 1.20.1 world (12 MB) needed 85–143 s to save,
both freshly generated and reloaded. The old 30 s grace SIGKILLed it mid-save
(issue #3436). Vanilla 1.20.1 logs nothing during this save, because its log4j
shutdown hook stops the logger first. A silent console therefore does not mean
the server is not saving.

**New servers start with it off.** A server created on this platform gets
`sync-chunk-writes=false` in its initial `server.properties` (issue #3443). A
modpack's own `server.properties` gets it too, unless the pack sets the key
(issue #5857). The key is not platform-managed: a user can set it back to `true`, and no platform
write changes it after that. Removing a `sync-chunk-writes` override from the
server's config deletes the line, so the server falls back to vanilla's `true`,
not the seeded `false`. Existing and imported vanilla, Fabric, Forge and
NeoForge servers keep the value their file has, so on a slow-sync host they stay slow to
stop until someone edits the key. Paper ignores the key unless the JVM is
started with `-DPaper.enable-sync-chunk-writes=true`, which the Worker does not
pass.

**A kill can leave a partial save.** When the idle window or the cap ends a
save, some chunks are written and others are not. The Worker logs one `WARN`
line per escalation, `graceful stop escalating: the server did not exit`, with
the reason (`idle` or `cap`), the time since the stop was requested and the time
of the last write it saw. A stop that outlasts the idle window and still ends
with the server exiting by itself is logged at `INFO` with its duration.

The driver's worst case for one stop is 90 s (flush, its settle included) +
360 s (cap) + 10 s (deadline grace for the RCON and SIGTERM calls) + 30 s (kill
call) + 30 s (kill confirm) = **520 s**. A stop that fails then has the Worker
restore auto-save over RCON (up to 30 s), so the full round trip of a
`StopServer` is at most **550 s**. Every budget that waits on it still covers
that at its default:

| Budget | Default | Covers |
|---|---|---|
| API `control.stop_timeout_seconds` (Section 5.1) | 600 s | the 550 s stop round trip, with 50 s to spare |
| API restart budget (`stop_timeout_seconds + command_timeout_seconds`) | 630 s | the same stop leg, then the relaunch |
| API `reconciler.grace_seconds` (Section 5.6) | 660 s | above its 630 s floor, so a stop still in flight is never replayed |
| Worker `stop_grace_period` (`compose.yaml`) | 600 s | `Manager.Close`'s 550 s worst case: every stop executing when the shutdown begins, then the same restore |

A test (`TestComposeWorkerStopGraceCoversClose`, `worker/cmd/worker`) fails if
the compose value ever falls below the Worker's computed bound.

**When the Worker shuts down mid-stop.** The final SIGKILL is the Worker's to
send. The Worker's shutdown waits for every stop executing when it begins,
whoever dispatched it: a `StopServer`, a `RestartServer`'s stop leg, or the
Worker's own retry stop (issue #3168). A stop still queued is discarded. The
wait alone does not secure the kill: the Worker is SIGKILLed at its
`stop_grace_period`, and a stop can begin after the shutdown has. So at
shutdown, before anything else, the Worker hands every stop still in flight to
the Docker daemon. It sends `docker stop` with the grace
that stop had left: up to the flush budget plus the cap while the flush is
running, and the cap's remainder once the escalation has started. Docker
finishes a stop even after the client that sent it has gone (verified on Docker
29.5.3). So whatever happens to the Worker afterwards, the daemon SIGKILLs a
server that has not exited when that grace runs out. A stop that starts after
the hand-off is handed off as it starts, with the request sent in the
background so the stop is not delayed.

**Each kill has one owner.** Once a stop is handed off, the daemon owns its
kill. The Worker sends no RCON `stop`, no SIGTERM and no SIGKILL for that stop
again, and only waits for the container to exit, at most until the daemon's
kill is due plus 10 s. Before each SIGKILL of its own (after the idle window,
at the cap, or right after a successful flush), the Worker commits to it under
the stop's lock. A hand-off that comes after that commit asks the daemon to
kill too, and never to SIGTERM. So a shutdown save started by any SIGTERM is
cut short only by the idle window, the cap, or the daemon's own grace after a
hand-off. In particular, a world the flush has just written is never SIGTERMed
by the hand-off.

The cost of this rule is accepted: after a hand-off, a hung server is killed
when the daemon's grace runs out, not after a 30 s idle window. That only
happens while the Worker is shutting down, and it is still within the cap.

Each hand-off logs one `WARN` line,
`worker shutting down mid-stop: the docker daemon now owns the kill`, with the
grace it was given.

**A hand-off cannot be undone.** A hand-off request that fails, times out, or
whose delivery is uncertain still leaves the stop with the daemon: a request
that did land may already have started a shutdown save, which the Worker must
not then kill. So the Worker re-sends `docker stop` every second in the
background, each time with the grace left until the same due time, until one
request is confirmed written to the daemon or the due time passes. A repeated
`docker stop` on a container that is already stopping is harmless; the daemon
still owns the kill. The retries add nothing to the stop or to the Worker's
shutdown. Because the shutdown waits for a stop that was executing, the Worker
stays up, and its retries go on, until that stop ends.

Some cases are not covered. If no request ever reaches the daemon (it stays
unreachable for the whole window while the Worker shuts down), the stop fails
10 s after its due time and the Worker sends no kill. The next Worker boot's
sweep then owns the container. The sweep is also the backstop when the Worker
exits before a retry lands, and when a Worker is SIGKILLed or crashes, since
neither runs a shutdown. A server that keeps running past the hand-off is not
lost: its stop's result just never reaches the API, which converges the
server's row through the reconciler once the Worker reconnects.

#### Per-server memory limit: per-driver guarantee

A server's `memory_limit_mb` (the operator-set per-server limit,
[`DATABASE.md`](DATABASE.md) Section 7) is carried end-to-end to the Worker, which
derives the JVM heap from it: `-Xms = -Xmx = limit − max(limit/5, 256 MiB)`,
reserving headroom for JVM off-heap/native overhead so the heap stays under the
limit. **An unset limit is `memory_limit.max_mb` when the operator sets one
(Section 5.9); with no `max_mb`, it leaves the heap at the JVM default and the
container unlimited.**

On Forge and NeoForge the server's `user_jvm_args.txt` comes before the derived
heap flags on the command line, and the JVM takes the last of a repeated flag.
So when a limit applies, the derived heap replaces any heap size the file sets
(`-Xms`, `-Xmx` or their `-XX:` forms, such as `-XX:MaxHeapSize`). With no
limit and no `max_mb`, the file's heap size applies. The file's other flags,
such as a choice of garbage collector, apply as the file sets them.

The limit is also a **hard ceiling** the process cannot exceed:

| Driver | Memory guarantee | Mechanism |
|---|---|---|
| `container` | **Hard ceiling — enforced.** The process cannot exceed the limit; the kernel OOM-kills it if it tries. | Docker `Memory` and `MemorySwap` both set to the limit, so the container gets no swap, plus the derived `-Xmx`. |

Without `MemorySwap`, Docker would allow the container as much swap again as its
limit, and on a host with swap a server over its limit would run on from swap
instead of being killed (issue #4819). This was verified on Docker 29.5.3 with
cgroup v2. cgroup version 1, and a daemon whose kernel cannot limit swap, were
not exercised.

Files in the container's `/tmp`, a tmpfs, are memory and count against the
limit too ([`SECURITY.md`](SECURITY.md) Section 6, "Container hardening").
Its 256 MiB size is a filesystem ceiling, not reserved memory: `/tmp` shares
the `max(limit/5, 256 MiB)` headroom with all other non-heap use, so on a small
server the container can be OOM-killed before `/tmp` fills and returns `ENOSPC`.

#### Per-server CPU allocation: per-driver guarantee

A server's `cpu_millis` (the operator-set per-server CPU allocation,
[`DATABASE.md`](DATABASE.md) Section 7) is carried end-to-end to the Worker as a
**soft relative share** — not a hard cap (owner decision). Unlike memory there is
no derived launch flag: CPU is enforced (if at all) by the driver, not the JVM
command line. **An unset allocation leaves the server at the driver's default
share.** What each driver does with it differs:

| Driver | CPU guarantee | Mechanism |
|---|---|---|
| `container` | **Soft relative share — enforced under contention only.** The allocation sets the server's CPU weight proportional to other containers; when the host is otherwise idle the server may burst above it. There is **no hard cap**. | Docker `CPUShares`, proportional to the allocation. |

These guarantees cover memory and CPU; disk quotas are deferred, not implemented
(REQUIREMENTS.md Section 2.3).

There is no disk I/O limit either, by decision (issue #3369). A relative I/O
weight (`io.weight`) takes effect only where the host's block devices run the
BFQ scheduler or otherwise support the cgroup v2 io controller's weights, which
cannot be assumed. Throttling (`BlkioDeviceReadBps` and the like) needs a
per-device `major:minor` and rate that only the operator could configure.

### 6.4 Observability

| Key | Default | Secret | Meaning |
|---|---|---|---|
| `log.level` | `info` | | Log verbosity: `debug`, `info`, `warn` or `error`. Any other value, `warning` included, stops the Worker at startup. |
| `log.format` | `json` | | Structured-log format (REQUIREMENTS.md NFR-OBS-1). |
| `worker.metrics_interval_seconds` | `15` | | Cadence at which the Worker samples each running server and emits a `Metrics` event (REQUIREMENTS.md FR-MON-3). `0` keeps the built-in default. |

Neither format writes a control character raw: the guarantee the API makes
(Section 5.10), over the same characters. Go's `slog` already escapes the C0
controls, and `text` quotes and escapes any value holding one of the others,
except DEL. What `slog` leaves raw is written as `\uXXXX`, which a JSON reader
decodes back to the same text: DEL in either format, and the C1 controls and the
bidi controls U+061C, U+200E, U+200F, U+202A to U+202E and U+2066 to U+2069 in
`json`. The relay's log does the same ([`RELAY.md`](RELAY.md) Section 13).

Every log line the Worker writes goes through that handler, so each follows
`log.format` and the escaping above:

- its own records;
- the lines of Go's standard `log` package, as `WARN` records: each one in the
  Worker's dependencies reports something abnormal, so only `log.level=error`
  drops them;
- grpc-go's lines. They keep grpc's own default: only errors are written, unless
  `GRPC_GO_LOG_SEVERITY_LEVEL` is `warning` or `info`; any other value writes
  none. `GRPC_GO_LOG_VERBOSITY_LEVEL` sets grpc's verbosity as before, and
  `log.level` then filters what is left. `GRPC_GO_LOG_FORMATTER` has no effect;
- the error the Worker exits on, as an `ERROR` record `worker failed`. When the
  configuration itself fails to load, no `log.format` is known yet, so that
  record is `text`.

The Worker captures each running server's console output and streams it to the
API as `LogLine` events (FR-MON-2), and samples basic per-server runtime metrics
(CPU and memory; CPU in thousandths of a core) on the
`worker.metrics_interval_seconds` cadence (FR-MON-3). The container driver reads
metrics from the Docker Engine stats endpoint. The memory figure is the one
`docker stats` shows: the memory the server's container holds, not counting its
inactive file cache. The driver subtracts `total_inactive_file` (cgroup
version 1) or else `inactive_file` from the stats' `usage`, each only when the
value is below `usage`, and otherwise reports `usage`. Measured in test
containers on cgroup v2 with Docker Engine 29.5.3: writing a 200 MiB file, then
re-reading and rewriting it, raised `usage` by 206.0 MiB and the figure by
5.9 MiB; files in `/tmp` (which count against the limit, above) were counted,
and so was a ZGC heap, which is shared memory, on Temurin 11. When a
metric source is
unavailable (an unreachable daemon, an exited process) the Worker emits an
*up-only*
sample — the server id with zero stats — so the API still learns the server is
running.

Log streaming is **transient relay-only** (REQUIREMENTS.md Section 6.13):
the Worker streams lines as they are produced and does not persist them. To keep
log volume from backing up the control-plane stream, each server's capture uses a
bounded per-server buffer; under sustained backpressure the Worker drops the
oldest buffered line and emits a single marker line reporting how many lines were
dropped (consistent with the best-effort status-event posture, FR-MON-4). Lines
longer than 8 KiB are truncated with a marker.

---

## 7. Authentication hardening

These knobs implement REQUIREMENTS.md FR-AUTH-4 on the **API** side. The
bindings are the FR-AUTH-4 bullets (password strength, brute-force protection,
reverse-proxy trust). [SECURITY.md](SECURITY.md) specifies the semantics of
each knob; this section carries the keys and their defaults.

### 7.1 Password policy

Password strength is selected by a named preset rather than per-rule toggles.
The preset fixes which strength rules fire and their thresholds;
the rejection reason codes are identical across presets (SECURITY.md Section 1),
so a Web UI built against them keeps working when the operator changes the
preset.

| Key | Default | Meaning |
|---|---|---|
| `auth.password.policy` | `middle` | Strength preset: `low` / `middle` / `high`. Any other value fails fast at load. See the preset table in [SECURITY.md](SECURITY.md) Section 1 for the rules each fires. Env: `MCD_API_AUTH__PASSWORD__POLICY`. |
| `auth.password.max_length` | `128` | Maximum length (bcrypt 72-byte cap plus a DoS guard); independent of the preset. Must be positive and **not below** the selected preset's minimum length; a max below the preset minimum fails fast at load. |

Preset thresholds (full table in [SECURITY.md](SECURITY.md) Section 1):

| Preset | Min length | Complexity-or-length | Common-list | User-info | Simple-pattern |
|---|---|---|---|---|---|
| `low` | 8 | off | on | on | off |
| `middle` *(default)* | 10 | 2 of 4 (or 16+ chars) | on | on | on |
| `high` | 12 | 3 of 4 (or 16+ chars) | on | on | on |

The default is `middle`. Because the policy only validates *newly set*
passwords, changing the preset leaves existing hashes unaffected; operators who
want the stricter posture set `auth.password.policy=high`.

The `auth.password` group accepts only `policy` and `max_length` (this
section) and `hash` (Section 5.3). Any other key — a per-rule toggle such as
`auth.password.min_length` or `auth.password.require_complexity`, or its
`MCD_API_AUTH__PASSWORD__*` env form — fails fast with a startup validation
error; the preset is the only strength selector.

### 7.2 Brute-force protection

Per-username and per-IP failure thresholds over sliding windows, lockout with
exponential back-off, and an artificial failure delay against timing-based
enumeration (REQUIREMENTS.md FR-AUTH-4).

| Key | Default | Meaning |
|---|---|---|
| `auth.brute_force.enabled` | `true` | Master switch for brute-force protection. |
| `auth.brute_force.username_threshold` | `5` | Failures per username before lockout. Must be at least 1. |
| `auth.brute_force.username_window_seconds` | `900` | Sliding window for the per-username count. Must be positive. |
| `auth.brute_force.ip_threshold` | `20` | Failures per source IP before throttling. Must be at least 1. |
| `auth.brute_force.ip_window_seconds` | `300` | Sliding window for the per-IP count. Must be positive. |
| `auth.brute_force.lockout_base_seconds` | `900` | Initial lockout duration; doubles on repeat (exponential back-off). Must be positive and **not exceed** `lockout_max_seconds`; a base above the cap fails fast at load. |
| `auth.brute_force.lockout_max_seconds` | `86400` | Cap on the backed-off lockout duration. Must be positive. |
| `auth.brute_force.delay_ms` | `200` | Artificial delay added on a failed attempt to deny timing enumeration. Must be non-negative; `0` explicitly disables the delay (forgoing the timing-uniformity guarantee). |
| `auth.brute_force.prune_interval_seconds` | `3600` | How often the background loop prunes `login_attempt` rows older than the longest window, independent of logins (SECURITY.md Section 3). The first prune runs after a random delay, uniform between 0 and min(this interval, 600) seconds from startup. Must be positive. |

### 7.3 Reverse-proxy trust

Forwarded client IPs are honored **only** from explicitly trusted proxy peers
(REQUIREMENTS.md FR-AUTH-4); the per-IP brute-force counter depends on a
trustworthy client IP. The forwarded scheme follows the same trust: from a
trusted peer, `X-Forwarded-Proto` sets the request scheme, which the API's own
redirects carry (SECURITY.md Section 4, issue #4909).

| Key | Default | Meaning |
|---|---|---|
| `auth.proxy.trust_forwarded_headers` | `false` | Whether to read the forwarded headers (`X-Forwarded-For`, `X-Forwarded-Proto`) at all. |
| `auth.proxy.trusted_proxies` | *(empty)* | List of proxy peer IPs/CIDRs; the forwarded headers are honored only when the immediate peer is on this list. An entry that is neither, such as the hostname `cloudflared`, stops the API at startup with an error that names the key. In the environment it is a JSON array, `MCD_API_AUTH__PROXY__TRUSTED_PROXIES=["10.61.47.2"]` (Section 2). |

**Under the bundled Compose deployment both keys have other defaults** (issue
#4533). `compose.yaml` sets `trust_forwarded_headers` to `true` and
`trusted_proxies` to `cloudflared`'s fixed address on its own network,
`["10.61.47.2"]`, so behind the Cloudflare Tunnel the per-IP counters count
each client rather than the tunnel, with nothing to set (SECURITY.md Section 4,
DEPLOYMENT.md Section 8). A value in `.env` replaces that default, the list
whole, so a list for another proxy must name the tunnel address too while the
tunnel runs. Trust one address, never a Docker bridge subnet: a bridge's
gateway is the peer of every connection through a published port, from the host
or from another container, so a list that covers a bridge honours the header
from all of them.

The address follows `MCSD_TUNNEL_SUBNET_PREFIX`, a host-side Compose variable
that reaches the API only through this default: the first three octets of the
tunnel network, `10.61.47` unless `.env` sets it, with `cloudflared` at `.2`.
Set it when `10.61.47.0/29` overlaps a network or a route on the host, and for a
second stack on the same host (DEPLOYMENT.md Section 8).

### 7.4 Open-registration abuse controls

`POST /users` is unauthenticated open registration (REQUIREMENTS.md FR-AUTH-1).
These knobs cover the abuse surface FR-AUTH-4's authentication hardening does
not: a master switch to close self-registration on an admin-provisioned
deployment, and a per-IP cap that reuses the FR-AUTH-4 per-IP sliding-window
counter and the Section 7.3 trusted-proxy client-IP resolution (no parallel
mechanism). The defaults below are set consistent with the per-IP **login**
throttle (Section 7.2): registration is a rarer, more deliberate action than a
login, so the threshold is lower and the window wider.

| Key | Default | Meaning |
|---|---|---|
| `auth.registration.open` | `true` | Master switch for self-registration. `false` returns `403` from the unauthenticated `POST /users`; a platform admin can still provision accounts via `POST /admin/users`, which is exempt from this switch and the per-IP cap below. **First-user bootstrap exception:** on a fresh database with no users yet, the *first* `POST /users` registration is allowed regardless of this flag and is auto-granted platform admin — the only way to create the bootstrap admin without a config flip. The flag is enforced normally for every registration once any user exists. |
| `auth.registration.ip_limit_enabled` | `true` | Whether the per-IP registration cap is enforced. |
| `auth.registration.ip_threshold` | `5` | Registration attempts per source IP within the window before further attempts get `429`. An attempt counts once its body passes the request schema (every field present and within its length cap), even when the password policy, a name or email rule, or a taken name or email then refuses it. A body the schema refuses (`422` before the count) and a `429` do not count. Must be at least 1. |
| `auth.registration.ip_window_seconds` | `3600` | Sliding window for the per-IP registration count. Must be positive. |

The cap counts by source IP, so legitimate registrants sharing one egress IP (a
NAT or corporate gateway) draw from the same window: once `ip_threshold` attempts
from that IP are counted within the window, the next is `429`'d even when each is
genuine. Only attempts that pass the gate count toward the window; a throttled
(`429`) attempt is **not** recorded, so a stream of rejected retries does not
re-arm the window. The block lifts once the oldest counted attempt in the window
ages out of it — `ip_window_seconds` after that attempt, not after the last `429`.
Raise `ip_threshold` or widen who is trusted (Section 7.3) where a deployment
expects shared egress.

---

## 8. Snapshot cadence

Snapshot cadence is **periodic-with-per-server-override plus event-driven**
(REQUIREMENTS.md FR-DATA-7; REQUIREMENTS.md Section 9, decision 4).
Configuration covers the two periodic dimensions; event-driven snapshots are
behavioural, not configured.

- **Global default interval** — `snapshot.default_interval_seconds` (Section
  5.4) applies to every running server.
- **Per-server override** — each server may carry its own interval, stored on
  the `Server` entity (REQUIREMENTS.md Appendix B) and edited through the
  server-configuration API, **not** through this static configuration file. A
  create or edit with an override below `snapshot.min_interval_seconds` or
  above 31,536,000 seconds (one year) is refused (`422`). A stored override
  that is out of range, such as one saved before the operator raised the floor,
  is clamped into it and not rewritten. The scheduler logs the clamp as a
  `WARNING`.
- **Event-driven snapshots** — taken on graceful stop and on-demand backup
  (REQUIREMENTS.md FR-DATA-7 and REQUIREMENTS.md Section 6.11) regardless of the
  interval; they have no configuration key.

The effective periodic interval for a running server is its per-server override
if set, otherwise the global default. The interval bounds the RPO: a crash may
lose up to one interval of changes (REQUIREMENTS.md FR-DATA-5).

A server that crashed under `desired=running` is not skipped. If its next
periodic snapshot comes before the reconciler restarts it (Section 5.6), that
snapshot captures the crash-time world, and the Worker then drops its scratch.
After that capture, or after a `working_set_absent` refusal (how the Worker
answers a trigger for a scratch it already dropped), no trigger is dispatched for
the server until the Worker reports it again (for example, the reconciler's
restart).

Scheduled backups do not follow this config-key pattern: a backup is a `backup`
schedule on the general scheduler (DATABASE.md Section 8), polled at
`schedule.tick_seconds` (Section 5.14) like every other schedule.
`backup_interval_hours` is not a config key; a server create/update carrying it
is rejected with 422 `retired_config_key`.

---

## 9. Related documents

| Doc | Covers |
|---|---|
| [`../REQUIREMENTS.md`](../REQUIREMENTS.md) | What v2 must do; the source of truth for scope. |
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | Hexagonal layering, module boundaries, the Ports catalog these keys select adapters for, and wiring at the edge. |
| [`AUTH_API.md`](AUTH_API.md) | Authentication endpoint token and cookie transports configured by `auth.token.*`. |
| [`DATABASE.md`](DATABASE.md) | Persistence model behind `database.url`. |
| [`STORAGE.md`](STORAGE.md) | `Storage` adapter contracts and the per-backend keys behind `storage.backend`. |
| [`CONTROL_PLANE.md`](CONTROL_PLANE.md) | The control-plane messages, including Worker capability advertisement. |
| [`RELAY.md`](RELAY.md) | Game-ingress relay design and the relay binary's configuration keys. |
| [`BEDROCK_TUNNEL.md`](BEDROCK_TUNNEL.md) | Bedrock relay tunnel design and configuration. |
| [`SECURITY.md`](SECURITY.md) | Password policy, brute-force protection, trusted proxies, and network exposure posture. |
| [`../ui/WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) | Web UI serving and same-origin routing behind `webui.dist_dir`. |
| [`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) | Compose topology and operator-facing deployment wiring for these settings. |
| [`../dev/CONTRIBUTING.md`](../dev/CONTRIBUTING.md) | The change workflow for editing these docs. |
