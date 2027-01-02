# Deployment

How to run mc-server-dashboard v2 on a single host with Docker Compose. This is
the minimum container-first deployment: one `db`, one `api`, one
`worker`, and the Minecraft server containers the worker creates at runtime. It
covers the in-compose single-host topology; multi-host workers are out of scope
here. TLS for the browser UI plane is covered in
[Section 8](#8-tls-guidance) (HTTPS is required for the default cookie
configuration); the cross-host gRPC control-plane TLS requirement is also
there.

## 1. Architecture in one paragraph

`db` is PostgreSQL, the API's authoritative metadata store. `api` is the FastAPI
app plus the gRPC control-plane server. `worker` is the execution agent: it dials
the API's control plane, and in this deployment it runs the **container driver
only** — it creates each Minecraft server as a sibling container via the host
Docker daemon, mounting the server's working directory and publishing its game
port. The worker attaches every MC container to **`mcsd-servers`**, a second
pinned network kept separate from the control-plane network `mcsd`, and reaches
each server's RCON by container name over it, so **RCON never leaves the docker
network** (RCON is not published to the host; see Section 7). The `migrate`
service is a one-shot that applies the database schema before `api` starts.

**Two networks split by trust, and one for the tunnel.** `mcsd` carries the
control and data planes — `api`, `db`, `seaweedfs`, the two one-shots, `relay`
and the worker. `mcsd-servers` carries the Minecraft server containers, which run
operator- and community-supplied JARs, plugins and mods. The `worker` is the only
service on both, because it has to be: it dials `api:50051` and `api:8000` on one
side and resolves container names for its RCON and relay game dials on the other.
`mcsd-tunnel` carries `cloudflared` and the `api`, and nothing else: `cloudflared`
sits there at a fixed address, the one peer the API trusts for a forwarded client
address (Section 8, "Cloudflare Tunnel").

Over the docker networks, a Minecraft container reaches none of the API, database
or object-store ports (enumerated by probe from a booted server —
[`../app/SECURITY.md`](../app/SECURITY.md) Section 6). Two things that split does
**not** cover, both of which an operator controls: a port **published to the
host** on a non-loopback interface stays reachable from `mcsd-servers` through
the bridge gateway, so `API_HTTP_BIND_IP=0.0.0.0` re-opens `api:8000` to every
Minecraft container (Section 8); and a server that is **already running** when
the server network changes keeps the network it was started on until it is
restarted (Section 9). A Minecraft
container also keeps outbound internet — Mojang online-mode authentication and
plugin/mod downloads need it — and can still reach the *other* Minecraft
containers. `SECURITY.md` Section 6 states the full residual, including what
`mcsd` still carries unauthenticated.

### CPU priority for game-server containers

The worker gives the Minecraft container of a server with no CPU allocation an
elevated CPU weight (`CpuShares` 2048, double the Docker default of 1024), so
a game server wins CPU contention against batch workloads — CI
builds, test suites, image builds — sharing the same host. A server with an
allocation (`cpu_millis`, [`../app/CONFIGURATION.md`](../app/CONFIGURATION.md)
Section 6.3) gets `cpu_millis * 1024 / 1000` instead, rounded: 2000 gives 2048,
and anything below 1000 gives less than Docker's default. Without the elevated
weight, a server starves under heavy host load: the
MC server thread stalls for tens of seconds (the server logs "Running … ticks
behind") and players keepalive-drop. Shares are a **relative weight, not a
cap** (the Engine translates them to `cpu.weight` on cgroup v2): they only
arbitrate who wins when the CPU is saturated. They do **not** raise absolute
capacity, so running heavy builds on the game host still degrades a server's
throughput — the weight just keeps the game ahead of the batch work. Do not rely
on it as a substitute for keeping heavy build pipelines off the game host.

## 2. Prerequisites

- A Linux host with **Docker Engine 28.0+** and the **Compose plugin
  (`docker compose`) v2.34.0+**. **Check this before deploying — below the floor
  the stack comes up clean and the setting is silently dropped:**

  ```sh
  docker compose version --short && docker version --format '{{.Server.Version}}'
  ```

  The floor comes from one feature: `compose.yaml` sets `gw_priority` on the
  `worker` and `api` services' network attachments to pin which of each one's
  two networks provides the default route (Section 1). `GwPriority` arrived in
  Engine API `v1.48` (Engine 28.0), and Compose honours it from v2.34.0
  (docker/compose#12574). What an under-floor host does:

  | Compose | Engine | Result |
  |---|---|---|
  | < 2.33.0 | any | **Loud.** The compose-spec schema rejects the unknown key and `up -d` fails |
  | 2.33.0 - 2.33.1 | any | **Silent.** Validates, drops the key, leaves `GwPriority` at 0 |
  | 2.34.0+ | < 28.0 | **Silent.** The daemon ignores endpoint fields it does not know |
  | 2.34.0+ | 28.0+ | Pinned, as intended |

  Only the first band fails loudly, so **do not rely on a failed `up -d` to tell
  you**. In the two silent bands the worker's default route falls back to
  Docker's own endpoint ordering, which may happen to pick the right network —
  that is what makes it hard to notice. Confirm it took:

  ```sh
  docker inspect "$(docker compose ps -q worker)" \
    --format '{{range $n, $e := .NetworkSettings.Networks}}{{$n}} {{$e.GwPriority}}{{println}}{{end}}'
  # expect: mcsd 100   /   mcsd-servers 0
  ```
- The host user in the `docker` group (or run compose with sufficient
  privileges). The worker container needs access to the Docker socket.
- Outbound network access from the host: the API fetches Minecraft/Paper version
  manifests and JARs, and the worker pulls the per-Java base image on first use.
  The first start of a given Java tier therefore needs outbound network and may
  take minutes while the base image downloads (hundreds of MB); the image is
  cached on the host afterwards. On an offline host the start fails with an
  `image_missing` error. The API also calls Mojang's profile lookup
  (`api.minecraftservices.com`) when an operator looks a player up to add them
  to a group; without it the lookup fails and the UUID is typed by hand. The
  API's manifest/JAR/plugin-catalog fetches and the player lookup connect
  directly and ignore `HTTPS_PROXY` and the other proxy variables
  (`CONFIGURATION.md` Section 2), so an egress proxy is not a way to give them
  network access.

To warm the cache up front on a production host so the first start of each tier
is instant, pre-pull the base images (the set comes from the worker's
`driver.container.images` config; the defaults are below):

```sh
for img in eclipse-temurin:8-jre eclipse-temurin:11-jre eclipse-temurin:16-jdk \
           eclipse-temurin:17-jre eclipse-temurin:21-jre eclipse-temurin:25-jre \
           azul/zulu-openjdk:7; do
  docker pull "$img"
done
```

## 3. Configure `.env`

Copy the template, readable by its owner only because it will hold every
deployment secret, and fill every value:

```sh
install -m 600 .env.example .env
```

| Variable | What it is | How to get it |
|---|---|---|
| `POSTGRES_PASSWORD` | Database password | `openssl rand -base64 32` |
| `MCD_API_AUTH__TOKEN__SIGNING_KEY` | JWT signing key (HS256, >= 32 bytes) | `openssl rand -base64 48` |
| `MCD_API_CONTROL__WORKER_CREDENTIAL` | Shared secret authenticating the worker | `openssl rand -base64 48` |
| `COMPOSE_PROFILES` | Active compose profiles; ships as `object` to run the SeaweedFS service. Remove `object` from it to drop that service for the fs backend (Section 5) | leave as `object` (default) |
| `MCD_API_STORAGE__OBJECT__ACCESS_KEY` | S3 access key for the object backend (required when `COMPOSE_PROFILES=object`) | `openssl rand -hex 16` |
| `MCD_API_STORAGE__OBJECT__SECRET_KEY` | S3 secret key for the object backend (required when `COMPOSE_PROFILES=object`) | `openssl rand -hex 16` |
| `MCSD_SCRATCH_DIR` | Absolute host path for the worker scratch dir | choose a path, e.g. `/opt/mcsd/scratch` |
| `API_HTTP_PORT` | Published host port for the API HTTP surface | default `8000` |
| `API_HTTP_BIND_IP` | Host interface for the API port; `127.0.0.1` (default) binds loopback only, `0.0.0.0` binds all interfaces | default `127.0.0.1` |

Those two are the **host** side of the API's HTTP port — which host interface
and host port compose publishes it on. The **container** side is
`MCD_API_SERVER__HOST` / `MCD_API_SERVER__HTTP_PORT`, the settings the API
process actually binds (CONFIGURATION.md Section 5.1); `compose.yaml` forwards
both from `.env` and defaults them to `0.0.0.0` and `8000`, and derives the
publish target, the healthcheck and the internal `http://api:…` base URLs from
the port, so moving it moves them together. Leave both at their defaults unless
you have a reason: `MCD_API_SERVER__HOST=127.0.0.1` in particular makes the
published port unreachable from the host while the healthcheck still reports the
service healthy.

`POSTGRES_USER` and `POSTGRES_DB` default to `mcsd`; `MCD_API_CONTROL__WORKER_CREDENTIAL`
is reused by the worker as its `MCD_WORKER_API_CREDENTIAL` (wired in
`compose.yaml`), so both sides share the one secret. The two
`MCD_API_STORAGE__OBJECT__*` keys are the S3 credentials for the **default object
storage backend**; they are required only while `COMPOSE_PROFILES=object` (the
default) and unused after the fs opt-out — see
[Section 5](#5-storage-backend-object-on-seaweedfs-default).

`MCD_API_SERVER__PUBLIC_BASE_URL` is not in the table above — compose
defaults it to `http://api:8000`, which resolves only on the api's networks,
`mcsd` and `mcsd-tunnel` (not on `mcsd-servers`, where the Minecraft containers
run, and not off-host) — but it is mandatory to set in `.env` for any real deployment:
player-facing links (e.g. resource-pack download URLs) are rendered from this
value, so leaving the compose default renders those links unreachable to every
browser and game client. Set it to this deployment's externally reachable origin
(see [Cloudflare Tunnel](#cloudflare-tunnel-recommended) below for a worked
example).

The scratch directory must exist on the host before the first `up` so the bind
mount resolves; create it as the user the worker runs as:

```sh
mkdir -p /opt/mcsd/scratch    # must match MCSD_SCRATCH_DIR
```

### Why the scratch dir is bind-mounted at an identical path

The worker tells the Docker daemon to bind each server's working directory
(`<MCSD_SCRATCH_DIR>/<server-id>`) into the Minecraft container. The daemon
resolves bind sources against **host** paths, not the worker container's
filesystem. Mounting `${MCSD_SCRATCH_DIR}:${MCSD_SCRATCH_DIR}` makes the worker's
in-container path identical to the real host path, so the binds it requests are
valid. The worker's stable id is persisted at `<MCSD_SCRATCH_DIR>/worker-id` on
first boot; because the scratch dir is a host bind mount, that id survives worker
container recreation, so the worker re-registers under the same identity after a
restart or rebuild.

### What filesystem the scratch dir belongs on

After each periodic snapshot of a running server the worker makes the working set
durable with one `syncfs(2)` before it advances the set's generation marker, which
decides whether the server's next start may skip the hydrate
([`../app/STORAGE.md`](../app/STORAGE.md) Section 8). So:

- **Put `MCSD_SCRATCH_DIR` on a local filesystem.** A FUSE filesystem need not
  pass the sync on to its daemon, and a network filesystem (NFS, CIFS) is not
  made durable by this host's sync. On either, a power loss can leave the marker
  newer than the world on disk.
- **Run Linux 5.8 or later.** Only from 5.8 does `syncfs` report a writeback error;
  on an older kernel a failed write goes unreported and the marker advances over it.
- **Prefer a filesystem of its own.** `syncfs` waits for everything dirty on its
  filesystem, not only the working set. On a single-host deploy the scratch dir,
  Docker's volumes (the object store's and Postgres's) and the rest of the host
  usually share the root filesystem, so each snapshot's sync waits on their
  writeback as well. A dedicated partition or volume for the scratch dir keeps
  the wait to the servers' own data. The worker logs each sync's duration
  (`snapshot made the working set durable`, `sync_ms`) at `INFO`.

## 4. Bring the stack up

`docker compose` builds the images from this checkout (the repo root is the
deploy source), so the checkout must be on a clean `main` — a stray branch or
dirty tree silently ships the wrong ref ([`AGENTS.md`](AGENTS.md) Section 1).
The one exception is the detached HEAD a hotfix deploy leaves (Section 9,
"Deploying a release"). Run the preflight, which refuses (exit 1) any other
checkout and a dirty tree, then build:

```sh
./scripts/deploy_preflight.sh && docker compose up -d --build
```

**Automated path:** `make deploy` (`scripts/deploy.sh`) wraps the above with
interactive `.env` generation (first run), a move of the checkout to the latest
`main` (`make deploy REF=vX.Y.Z` deploys a release tag instead, Section 9),
image builds, a `.last-deploy-sha` stamp for selective rebuilds (with the
release tag in `.last-deploy-version` for a release), and a post-deploy
`/api/healthz` check whose verdict lands in `.last-deploy-health` (Section 9,
"The three deploy records"). Prefer it over the manual commands; use
`make update` for subsequent upgrades (Section 9).

**Version.** `make deploy`, `make update` and `make build` pass every image
the version it reports: the release tag for a release, `git describe --tags
--always --long` on `main`, which is never a bare tag
([`RELEASING.md`](RELEASING.md) Section 4.1). The API
reports its own at `GET /api/version`, to platform admins only. The plain
`docker compose up -d --build` above passes none, so its images report
`0.0.0-dev`.

This builds the `api` and `worker` images, starts `db`, runs `migrate` to apply
the schema, then starts `api` and `worker`. Check status and logs:

```sh
docker compose ps
docker compose logs -f api worker
```

The API HTTP surface is then on `http://127.0.0.1:${API_HTTP_PORT}` (default
8000) — the port binds to loopback by default (`API_HTTP_BIND_IP`, Section 3);
the entire HTTP API is namespaced under `/api`, so `GET
/api/healthz` returns the liveness + database-reachability probe.

### Compose healthcheck

The `api` service carries a compose `healthcheck` that hits `GET /api/healthz`
(the same endpoint the deploy/update scripts curl-loop). It uses the image's
Python interpreter (`urllib.request`), so no extra binary is needed. The
`worker`, `relay`, and `cloudflared` services depend on `api` with
`condition: service_healthy`, so they do not start until the API is actually
serving (not merely "started"). `db` and `seaweedfs` already have their own
healthchecks; `api` waits for both (`service_healthy` / `service_completed_successfully`
for `migrate`).

### One API process per database

The API runs as **one process per database and store**. Its guards against a
sweep deleting work in flight (the staging pin, the reader leases, the publish
registration) hold only inside one process ([`../app/STORAGE.md`](../app/STORAGE.md)
Section 4.3), so a second API process on the same database could delete the
first one's uploads mid-transfer. The API enforces the rule with a PostgreSQL
advisory lock in its database, the **API process lock**, which it takes at
startup before it touches the store and holds on one connection until it exits
(issue #3903). The lock is per database: two installations with their own
databases on one PostgreSQL server do not contend, and the store owner marker
ties each store to its database.

- **A second API refuses to start.** It waits up to 10 s for the lock, then logs
  one ERROR naming the database session that holds it and exits 3 without
  binding its port. Under compose, `restart: unless-stopped` starts it again,
  and it is refused again until the other process stops.
- **A stale session.** If no other API process runs, the ERROR names a session
  that outlived its process, for example over a network link that dropped. End
  it with the statement the ERROR gives, then start the API again:
  `docker compose exec db psql -U mcsd -d mcsd -c "SELECT pg_terminate_backend(<pid>)"`.
- **Restarts and deploys.** `docker compose up -d`, `docker compose restart api`,
  `make deploy` and `make update` stop the old API before they start the new
  one. The old one's shutdown releases the lock last; a kill after Docker's 10 s
  stop timeout ends its session, which frees the lock too. The new API waits for
  it up to 10 s, inside the healthcheck's 50 s. Nothing waits for the lock
  without a bound, so no order deadlocks. A new process started before the old
  one stops starts if the old one releases the lock within those 10 s, and
  exits 3 otherwise.
- **While serving**, the API checks the lock every 10 s. A lock lost with its
  session, as on a database restart, is taken again on a new session, with a
  WARNING, and the API serves on. If another database session holds it by
  then, the API logs an ERROR naming that session and stops at once with exit
  1, without its graceful shutdown. That session is another API process's, or
  the API's own former lock session that has not ended yet, as when only that
  one connection to a remote database stalls. The restart policy brings the
  API back, and the restart is refused while that session remains: until the
  other API process stops, or, if none runs, until you end the session as under
  "A stale session" above. From a loss until the next check, or for a whole
  database outage, a second process can start unnoticed.
- **The operator commands run alongside.** `integrity_sweep_cli`,
  `store_claim_cli` and the migrations take no lock.

Like the lifecycle lock, the API process lock needs a direct or session-pooled
connection to PostgreSQL, not a transaction-mode pooler
([`../app/DATABASE.md`](../app/DATABASE.md) Section 7).

### How the Web UI ships

The browser UI is served by the `api` container itself — there is **no separate
UI service and no reverse proxy** (WEBUI_SPEC 7.7). The `api` image
is multi-stage: a Node stage builds the React SPA (`webui/dist`, Node major pinned
by `webui/.nvmrc`, npm pinned by `webui/package.json` `engines`), and the runtime
stage copies that build in. `compose.yaml` points the API at it with
`MCD_API_WEBUI__DIST_DIR=/app/webui/dist`, so the SPA is served on the **same
origin** as the API at `http://127.0.0.1:${API_HTTP_PORT}/`.

The entire HTTP API is namespaced under `/api`, so `/api/*` is the
API (REST, WebSocket, the OpenAPI schema/docs, and the health/readiness probes)
and `/assets/*` is the built SPA chunks — both are excluded from the SPA
fallback. The Prometheus exposition is **not** on this port at all; it has its
own listener (Section 8). A `/api/*` miss is a wrong/removed route
and an unmatched `/assets/*` request returns 404 (a stale/renamed chunk, never
a client-side route); *every other unmatched path* falls back to
the SPA's `index.html` so
client-side routing works on deep links and reloads with no path ever colliding. Same-origin
serving is why the API ships **no CORS** and the refresh cookie is
`SameSite=Strict; Path=/api/auth` — do not add CORS or split the origin (WEBUI_SPEC
7.7). The build context for the `api` image is therefore the repo **root** (so the
build can reach `webui/`), not `api/` — see `compose.yaml` and `api/Dockerfile`.

When `MCD_API_WEBUI__DIST_DIR` is unset (the default outside compose), the API
mounts nothing and serves only the API surface — that is the development posture,
where Vite serves the UI and proxies the API (WEBUI_SPEC 7.7).

### Container log rotation

Docker's `json-file` log driver keeps everything a container writes to stdout
and stderr. Unless told otherwise it keeps it in one file per container that
never rotates, under `/var/lib/docker/containers/` on the host's root
filesystem, for as long as the container exists. The stack therefore bounds
every log it creates:

- **The compose services.** `compose.yaml` gives every service the same
  `logging:` setting, the `x-logging` anchor at the top of the file: the
  `json-file` driver, rotated at `max-size` 50m, keeping at most `max-file` 5
  files, the live one included. Each service holds at most 250 MB of log there.
  That holds for `seaweedfs` too: `compose.yaml` starts `weed` with
  `-logtostderr=true`, so it writes its log to stderr only and keeps no second
  copy as files in the container (issue #4206). The bound is part of
  `compose.yaml` itself, with no `.env` setting: the deploy preflight refuses a
  checkout with local edits, so changing it is a change to the repository.
- **The Minecraft server containers.** They are not compose services: the
  worker creates them, and sets the same kind of bound on each, the launch
  container and the Forge install container alike. `driver.container.log_max_size`
  and `driver.container.log_max_file` set it, `50m` and `5` by default
  ([`../app/CONFIGURATION.md`](../app/CONFIGURATION.md#63-execution-and-scratch)
  Section 6.3). Compose forwards `MCD_WORKER_DRIVER_CONTAINER_LOG_MAX_SIZE` and
  `MCD_WORKER_DRIVER_CONTAINER_LOG_MAX_FILE` from `.env`.

`docker compose logs` and `docker logs` read the rotated files too, so they show
what the bound retains, and nothing older.

**The daemon-level alternative.** The Docker daemon's own default, `log-driver`
and `log-opts` in `/etc/docker/daemon.json` (the option values must be strings),
bounds every container that sets no logging of its own:

```json
{
  "log-driver": "json-file",
  "log-opts": { "max-size": "50m", "max-file": "5" }
}
```

It takes effect when the daemon restarts, and only for containers created after
that. It does **not** change the bound of this stack's containers: a container's
own setting takes precedence over the daemon default, and every container here
sets one. It is the way to bound the other containers on the host, and a
backstop for any container created without a setting.

**Existing deployments.** A container's logging is fixed when it is created, so
a container from before this setting keeps its unbounded log until it is
recreated. Recreating it removes the old container, and its log with it.

- The compose services are recreated by the `docker compose up -d` of the
  update (Section 9, or `make update`): `compose.yaml` changed, so compose
  recreates every service. That includes the worker, and recreating the worker
  stops the Minecraft servers it runs, as any worker update does.
- A Minecraft server's container picks the bound up the next time the server
  starts, because every start creates a new container. A server stopped by the
  worker's recreation gets it at its next start.

## 5. Storage backend: `object` on SeaweedFS (default)

The shipped deployment stores all server working sets, snapshots, and backups in
the **`object` storage backend** (`storage.backend: object`, STORAGE.md
[Section 7.3](../app/STORAGE.md#73-object-object-storage)), realized over the
in-compose **SeaweedFS** S3 gateway. SeaweedFS is Apache-2.0 and
designed for many small files, which fits this workload — a Minecraft world is
thousands of small `region/`/`poi/`/`entities/` `.mca` objects, and each publish
server-side-copies them into a fresh snapshot prefix and flips one pointer object.

### Quick start (the default — nothing extra to do)

The `seaweedfs` service is gated behind the `object` compose profile, which
`.env.example` ships active via `COMPOSE_PROFILES=object`; with that default,
`docker compose up` provisions it alongside `db`/`api`/`worker`. You only need to
set the two S3 credential keys in `.env` (Section 3):

```sh
# in .env (COMPOSE_PROFILES=object is already the .env.example default)
MCD_API_STORAGE__OBJECT__ACCESS_KEY=<openssl rand -hex 16>
MCD_API_STORAGE__OBJECT__SECRET_KEY=<openssl rand -hex 16>
```

Blank keys fail loudly at boot: the seaweedfs entrypoint refuses a blank-key
identities file, and the api refuses to start the object backend with blank creds
(naming the missing variables). SeaweedFS writes its S3 identities file from these
at startup (so the secrets live only in `.env`, matching the database password),
and auto-creates the `mcsd` bucket on first write. The `api` service waits for the
`seaweedfs` healthcheck before it boots (a `required: false` dependency, so the api
still starts cleanly after the fs opt-out drops the service). No bucket
pre-creation or init job is required: on a fresh store the bucket does not yet
exist, every **read** against it returns `NoSuchBucket`, and the adapter treats
that as empty/not-found so the API's startup sweep boots cleanly — the first
publish then creates the bucket. A **non-SeaweedFS** S3 backend that
does not auto-create buckets must have the bucket **pre-provisioned** before the
API starts.

The data lives in the `seaweedfs-data` volume — include it in your backups
(Section 10).

The bundled store opts out of SeaweedFS's usage statistics: `compose.yaml`
starts `weed server` with `-master.telemetry=false` (issue #4208). The flag is
the master-prefixed one; 4.55's `weed server` refuses the `-telemetry=false`
that its boot log suggests.

### Supported SeaweedFS version

The supported SeaweedFS version is the one `compose.yaml` pins for the
`seaweedfs` service, and it is the only version the object store is tested on:
the api workflow's `live-s3` job runs the same image, and `make
image-pins-check` fails a compose bump that leaves that job behind. This
document does not restate the tag, so it cannot fall behind the pin. To read
it:

```sh
sed -n 's/^ *image: \(chrislusf\/seaweedfs:.*\)$/\1/p' compose.yaml
```

Older versions are not supported. SeaweedFS 4.33 has these known faults, most
of them found in the review of the store owner claim (issues #3886 and #3949):

- **A one-key listing misses keys behind deleted directories.** SeaweedFS keeps
  the directories of deleted keys, and 4.33 reads only `MaxKeys + 2` entries of
  a directory, so a `MaxKeys=1` listing behind three emptied directories
  returned no key although one followed.
- **Emptied directories hide a namespace's keys.** With 1,100 emptied
  directories directly under a namespace, both the claim's first-key probe and
  the paginated listing return nothing on 4.33 although the namespace holds a
  key; 4.53 finds it. The claim's sample (STORAGE.md Section 4.3) then reads
  that namespace as empty, and every GC pass that lists it sees none of its
  keys.
- **Listing order.** 4.33 lists keys in path-component order. 4.53 lists them
  by full key, the order S3 specifies.
- **No `Initiated` on multipart uploads.** 4.33 omits it from
  `ListMultipartUploads`; 4.54 returns it (Orphan multipart parts, below).

Each fault was checked only on the versions named.

**Moving the pin does not move a running store.** A container keeps the image
it was created from. An upgrade that does not recreate the `seaweedfs`
container, such as one that rebuilds and restarts only `api`, leaves the store
on its old version, and the API's first start after the upgrade runs the store
owner claim on that version. On 2026-11-21 the canonical host's store still ran
`chrislusf/seaweedfs:4.41` while `compose.yaml` pinned 4.53 (issue #3949), and
4.41 has not been checked for the faults above. Recreate the `seaweedfs`
container on the pinned image with or before the API upgrade.

### A backslash in an object key

`compose.yaml` starts SeaweedFS with `-s3.allowBackslashInKey`, and the
`live-s3` job runs its copy of the command line with it too (issues #4499,
#4500). Storage reads a `\` in a name as an ordinary character, and the fs
backend keeps it in the file name. The files API refuses to write such a
name, but a server import, a backup upload or restore, and a snapshot of what
a running server wrote can carry one. Without the flag, SeaweedFS rewrites `\` in a key
to `/`, so such a name was stored somewhere else:

- A server import whose archive held a `\server.properties` member wrote it
  over the root `server.properties`, the file the import gives the server's
  port and RCON keys. The server could then run with the archive's own port
  and RCON settings.
- A backup holding `world\..\x.dat` uploaded, and every restore of it then
  failed with `503 storage_unavailable`.

With the flag, such a name is a key of its own, and the object backend
behaves as fs does. An S3 store other than SeaweedFS must keep `\` in a key
the same way.

**The flag rewrites no stored key.** A key written under a `\` name before
the flag sits at the `/` path SeaweedFS made of it, and stays there. Listings,
hydrates and reads show it under that `/` name, and a read by its old `\`
name now answers not found. Data that the rewrite already changed is not
repaired: a server imported from such an archive before the flag keeps the
archive's port and RCON settings in its `server.properties` until its next
start, which writes its tracked port and RCON settings (Section 7).

### A long name in an object key

`compose.yaml` sets `WEED_FILER_OPTIONS_MAX_FILE_NAME_LENGTH=1024` on the
`seaweedfs` service, and the `live-s3` job sets it on its container too
(issue #3979). SeaweedFS's filer refuses a key whose last segment, the
object's own name, is longer than `max_file_name_length`, which is 255 bytes
when unset. The object store escapes each name byte that is not UTF-8 into 3
key bytes ([STORAGE.md Section 7.3](../app/STORAGE.md#73-object-object-storage)),
so a file name the member-name rule (STORAGE.md Section 6.2) admits can take
up to 765. At 255, a restore of a backup holding a name of more than 85 such
bytes failed with `503 storage_unavailable`. At 1,024 the store holds every
name the rule admits. An S3 store other than SeaweedFS must hold a 765-byte
key segment the same way.

**Moving an existing store to it needs no new store.** `make update` and
`make deploy` run `docker compose up -d`, which recreates the `seaweedfs`
container because its configuration changed, and the filer reads the value
when it starts. Measured on 4.55 (2026-12-08) with the `seaweedfs` service
of `compose.yaml` before and after the change, on one volume: the keys stored
before the recreate read back after it, and a last segment of 256 to 1,000
bytes then stores and reads back. The filer logs the value at start, so this
confirms it once the deploy is done:

```sh
docker compose logs seaweedfs | grep max_file_name_length
```

It prints a line ending in `max_file_name_length 1024`.

**Going back to 255 keeps the longer names readable.** Measured the same
way: a key stored at 1,024 with a last segment of up to 847 bytes still
lists, reads and deletes after the store returns to 255.

### Operational trade-off: cost/perf scales with operation count

The object backend's cost and latency are driven by **operation count**, not
storage size or egress: every snapshot **server-side-copies each world file**
(CopyObject) into a fresh prefix and uploads new members via multipart, so the
work per snapshot is `O(number of world files)`. A busy world with tens of
thousands of region files multiplies that by your **snapshot frequency**.

Guidance: keep the periodic snapshot interval coarse enough that a snapshot
completes well within the interval (the publish copy is the long pole). If you
push snapshot frequency up, watch the SeaweedFS volume server's CPU and the
publish duration in the API logs rather than the bucket size. The app implements
its own snapshot/version logic, so S3 versioning / object-lock / lifecycle are
**not** used — SeaweedFS's lack of them is a non-issue, except for the orphan
multipart sweep below.

### Orphan multipart parts

A hard crash mid-upload can leave in-progress multipart parts. The API's startup
sweep reclaims them via `ListMultipartUploads` + `AbortMultipartUpload`, aborting
only uploads older than a 1h age threshold so a live upload is never touched.

The per-upload `Initiated` timestamp is optional in the `ListMultipartUploads`
response. An older SeaweedFS omits it (Supported SeaweedFS version, above);
4.54 returns it, for an upload with no parts too (checked 2026-11-28 against a
throwaway container). Where it is missing, the sweep cannot read the age
directly. It instead
derives the effective age from the upload's parts via `ListParts` (SeaweedFS does
return a per-part `LastModified`), using the newest part's timestamp — so a
genuine crash-orphan with parts **is** reclaimed there too, not just on real
S3/MinIO. One residual gap on such a store: an upload that crashes after
`CreateMultipartUpload` but **before** its first part has no `Initiated` and no
part timestamp, so the sweep treats it as just-started and leaves it. Such an
entry holds no part bytes.
If you want to reclaim those on a schedule too, `weed shell s3.clean.uploads` is
the SeaweedFS-native operator-side cleanup (it removes incomplete uploads older
than its default 24h); it is optional and complementary to the API sweep.

### Bucket lifecycle rule (AbortIncompleteMultipartUpload)

The `mcsd` bucket also carries an `AbortIncompleteMultipartUpload` lifecycle rule.
**Under compose the rule is stored but never executed**, so the API sweep above is
what reclaims orphan uploads. SeaweedFS's `weed server` only stores lifecycle
rules; `weed worker` or the shell command `s3.lifecycle.run-shard` executes them
(read in the 4.57 source, and an upload aged 5 days stayed under the 2-day rule
until that command ran), and compose starts neither. The rule is
applied by a one-shot compose service, `seaweedfs-lifecycle`, that mirrors
`migrate`: gated behind the `object` profile, it waits for the SeaweedFS S3
gateway to be healthy and then runs `scripts/provision_object_lifecycle.py` (sync
boto3 from the reused `mcsd-api:dev` image — no extra dependency). The api service
blocks on it (`service_completed_successfully`) so the rule is in place before the
app takes traffic; in `fs` mode the service is out of the active profile set and
the dependency is ignored.

The script creates the bucket if absent, applies the rule with
`DaysAfterInitiation: 2` — safely above the sweep's 1h/24h age thresholds so the
lifecycle rule never races the app-level abort — then **self-verifies** with
`GetBucketLifecycleConfiguration` and exits non-zero if SeaweedFS did not honor
the rule, so the one-shot fails loudly rather than silently no-op'ing. Self-verify
proves the config was accepted and persisted, not that anything executes it.

### Opting back to the fs backend

To run the local-volume **`fs`** backend instead (STORAGE.md Section 2), first
stop SeaweedFS, while `COMPOSE_PROFILES` still selects `object` (the end of
this subsection says why):

```sh
docker compose stop seaweedfs
```

Then make both of these changes in `.env` — remove `object` from
`COMPOSE_PROFILES`, keeping any other profile it lists, and pin the backend:

```sh
# in .env: COMPOSE_PROFILES=object,tunnel becomes COMPOSE_PROFILES=tunnel,
# and COMPOSE_PROFILES=object becomes COMPOSE_PROFILES=
MCD_API_STORAGE__BACKEND=fs
```

Removing `object` drops the `seaweedfs` service entirely (it is gated behind
the `object` profile), so the stack neither runs nor waits on a
SeaweedFS instance it does not use; the api's dependency on it is `required: false`,
so the api starts cleanly. With the service gone, the S3 credential keys
(`MCD_API_STORAGE__OBJECT__*`) are **not required** and may stay blank. Remove
`object` alone: emptying `COMPOSE_PROFILES` would also drop any `relay` or
`tunnel` it listed, and later deploys would then no longer manage those
services.

The fs root (`MCD_API_STORAGE__FS__ROOT=/data/storage`) and its `api-storage`
volume stay wired in `compose.yaml`, so no other change is needed. Recreate the
stack to apply:

```sh
docker compose up -d
```

Once `object` is deselected, Compose leaves the `seaweedfs` container as it
is, `--remove-orphans` included: it does not count a service of an inactive
profile as an orphan (checked on Compose 5.1.4). Hence the stop first: a
container left running would keep running. Its `seaweedfs-data` volume is left
intact.

### Caveat: switching an existing deployment is a data cutover

Changing the backend on an **already-running** deployment (fs → object, or back)
does **not** migrate existing data. Each backend stores into its own place — the
`api-storage` volume for fs, the `seaweedfs-data` volume (S3 bucket) for object —
and there is no automatic copy between them. After a switch, the API sees an empty
store: existing servers have no published snapshot until they are re-hydrated or
re-created, and existing backups are not visible. Migration tooling between
backends is out of scope. Treat a backend switch on a deployment that holds real
data as a deliberate cutover, and back up both volumes first. The API does not
claim the new store either: its database has had a marked store, so a store
without a marker may be one that is away (STORAGE.md Section 4.3). Until you run
the claim command there and restart the API, every server delete answers 503
and the GCs and sweeps do not run:

```sh
docker compose exec api python -m mc_server_dashboard_api.store_claim_cli
docker compose restart api
```

### Running the live SeaweedFS contract tests

`api/tests/storage/test_object_live_seaweedfs.py` exercises the load-bearing
object-store assumptions (read-after-write on the pointer overwrite PUT,
server-side CopyObject, multipart + prefix list, and the startup sweep) against a
real endpoint. `api/tests/storage/test_s3_client_contract.py` runs the same
S3Client assertions against the fake and the live adapter.
`api/tests/servers/test_resource_pack_store_contract.py` runs its
`live-s3` parametrization against the same endpoint (the resource pack store's
`size()` == `open()` byte-count invariant). Live cases are skipped unless
`MCD_TEST_S3_ENDPOINT` is set, so `make check` and the main `check` CI job stay
green without an S3 instance. CI runs them in the api workflow's separate
`live-s3` job, which starts a SeaweedFS container and supplies the endpoint;
that job fails if any case skips. To run them locally against a
throwaway SeaweedFS, run this from the repository root — the first line reads
the image out of `compose.yaml`'s `seaweedfs` pin instead of restating it, so a
local run exercises the deployed version and there is no second copy of the tag
to keep in sync:

```sh
SWFS_IMAGE=$(sed -n 's/^ *image: \(chrislusf\/seaweedfs:.*\)$/\1/p' compose.yaml)

docker run -d --name swfs-test -p 8333:8333 \
  -e AK=testak -e SK=testsk -e WEED_FILER_OPTIONS_MAX_FILE_NAME_LENGTH=1024 \
  -e WEED_FILER_OPTIONS_S3_EMPTY_FOLDER_CLEANUP_DELAY=5s \
  --entrypoint sh "$SWFS_IMAGE" -c \
  'mkdir -p /etc/seaweedfs && printf "{\"identities\":[{\"name\":\"t\",\"credentials\":[{\"accessKey\":\"%s\",\"secretKey\":\"%s\"}],\"actions\":[\"Admin\",\"Read\",\"Write\",\"List\",\"Tagging\"]}]}" "$AK" "$SK" > /etc/seaweedfs/s3.json && exec weed server -dir=/data -s3 -s3.config=/etc/seaweedfs/s3.json -s3.allowBackslashInKey -volume.max=24'

if curl -fs -o /dev/null --max-time 5 --retry 60 --retry-delay 1 \
  --retry-max-time 60 --retry-all-errors http://localhost:8333/status; then
  cd api && MCD_TEST_S3_ENDPOINT=http://localhost:8333 \
    MCD_TEST_S3_ACCESS_KEY=testak MCD_TEST_S3_SECRET_KEY=testsk \
    uv run pytest tests/storage/test_object_live_seaweedfs.py \
      tests/storage/test_s3_client_contract.py \
      tests/servers/test_resource_pack_store_contract.py
else
  docker logs --tail 50 swfs-test
  echo "The S3 gateway did not come up within about 60 s: no test ran" >&2
fi

docker rm -fv swfs-test
```

The `curl` line waits for the S3 gateway, which answers `/status` a few seconds
after `docker run` returns.

`-s3.allowBackslashInKey` is the deployment's own flag
([A backslash in an object key](#a-backslash-in-an-object-key)); without it the
backslash cases fail. `WEED_FILER_OPTIONS_MAX_FILE_NAME_LENGTH=1024` is the
deployment's own setting too
([A long name in an object key](#a-long-name-in-an-object-key)); without it
the case with a 765-byte name fails.
`WEED_FILER_OPTIONS_S3_EMPTY_FOLDER_CLEANUP_DELAY=5s` is for the tests alone:
the deployment keeps the default of 2 minutes. The case of a file at a removed
folder's path ([STORAGE.md Section 7.3](../app/STORAGE.md#73-object-object-storage))
waits for the store's cleanup, about a minute with it, and fails without it.

One `swfs-test` serves as many pytest runs as you like — the suite drops the
bucket it creates, and `-volume.max=24` gives the store room for the buckets it
creates while it runs. Both halves are needed, and neither is optional.
SeaweedFS backs every S3 bucket with a *collection* and grows a batch of
up to seven volumes into it out of the `-volume.max` budget, which it does not
reclaim while the collection lives; three collections are in play here (the
`mcsd` bucket, the bucketless-store test's own bucket, and the filer's internal
metadata log, which gets a batch of 2 on 4.56), so the stock budget, 10 on
4.56, cannot hold them. Through 4.55 the stock budget was 8 and the metadata
log's batch 7: after a few runs the filer's metadata log claimed the last free
volume, and every run from then on failed with `No writable volumes and no free
volumes left`. At 24 repeated runs pass with the volume count flat. The
deployment has one bucket, but the metadata log is a second collection there
too, and through 4.55 the stock budget of 8 left the live store at 8/8 with no
slot to grow (issue #2786). `compose.yaml` therefore sets its own budget
([Disk headroom](#disk-headroom)).

### Vacuum tuning and manual recovery

SeaweedFS reclaims the space left behind by overwrites and deletes (every
snapshot's CopyObject churn and pointer overwrites generate this garbage) by
**vacuuming** — compacting a volume into a fresh copy that drops the dead data.
A built-in vacuum runs periodically and fires only once a volume's garbage ratio
crosses `-master.garbageThreshold`. `compose.yaml` sets this to **`0.1`** (10%),
below SeaweedFS's `0.3` (30%) default, so compaction kicks in earlier and
runs more often against smaller amounts of garbage.

The lower threshold exists because compaction is not free space, it *needs*
free space: it writes the compacted volume alongside the original before
swapping, so once headroom is gone the auto-vacuum cannot complete. The failure
the value guards against looks like this: garbage at ~63% of a volume — well
past the `0.3` default, so the threshold tripped long ago — on a host that has
climbed to 97% disk, with no room left to write the compacted copy. Triggering
compaction earlier (at 10%) keeps the garbage — and the peak disk needed to
compact it — small enough that headroom is always available.

If a deployment has run out of headroom and the auto-vacuum cannot keep up,
reclaim space **on demand** from the SeaweedFS shell:

```sh
docker compose exec seaweedfs weed shell
> lock
> volume.vacuum -garbageThreshold=0.1
> unlock
```

This forces a vacuum pass immediately instead of waiting for the next periodic
run. It is an **incident-recovery lever, not a second scheduled mechanism** — the
`-master.garbageThreshold=0.1` flag already handles the steady state; run
`volume.vacuum` only to recover a store that has fallen behind.

The shell refuses `volume.vacuum` until `lock` has run (`error: need to run
"lock" first to continue` on SeaweedFS 4.56, checked 2026-12-09 against a
throwaway container).

### Storage-capacity incident runbook (disk-full diagnosis and recovery)

When the SeaweedFS store fills the host disk, publishes and backups start
failing and the deployment can spiral. This is the diagnose-then-recover
procedure for that class of incident; the steady-state mechanisms that keep it
from happening are cross-linked at the end. The API warns platform admins
below 15% free on the store's filesystem, but nothing mails or pages an
operator: set up the host check in
[Disk-usage warnings and alerting](#disk-usage-warnings-and-alerting) below.

#### Diagnosis

**Confirm the signature.** A store with no room left surfaces as S3 write
failures in the api container log; the signature is `InternalError`
raised on the `UploadPart` operation (a multipart part that could not land):

```sh
docker compose logs api | grep InternalError
```

```text
object store unavailable (ClientError: An error occurred (InternalError) when calling the UploadPart operation (reached max retries: 4): We encountered an internal error, please try again.): failures of this class are not logged again for 30 s
```

The API logs each class of store failure at most once every 30 seconds, whatever
failed: a snapshot, a backup or a file write. A store that does not answer reads
`EndpointConnectionError` or `ReadTimeoutError` there instead.

**Measure the garbage.** From the SeaweedFS shell, `volume.list` reports
per-volume byte counts. Read each volume's `DeletedByteCount`
(deleted-but-not-yet-reclaimed bytes — the vacuum backlog) against its total
size: a large `DeletedByteCount` relative to the total means most of the space is
reclaimable garbage rather than live data.

```sh
docker compose exec seaweedfs weed shell
> volume.list
```

**Measure the live footprint.** `fs.du` reports the actual live size under the
bucket, which separates a genuine capacity problem (live data is large) from a
reclaimable-garbage problem (live data is small but the volumes are bloated):

```sh
docker compose exec seaweedfs weed shell
> fs.du /buckets/mcsd
```

#### Recovery

Work from the cheapest, most-reversible step to the most invasive, and re-check
`df -h` after each one.

1. **Free host build-cache first.** Docker's build cache can hold gigabytes
   unrelated to SeaweedFS; reclaiming it buys the headroom that vacuum compaction
   *needs* — compaction writes a fresh copy of a volume before swapping it in, so
   it cannot complete on an already-full disk:

   ```sh
   docker builder prune
   ```

2. **Force an immediate vacuum.** With headroom restored, compact the volumes on
   demand instead of waiting for the built-in periodic auto-vacuum:

   ```sh
   docker compose exec seaweedfs weed shell
   > lock
   > volume.vacuum -garbageThreshold=0.1
   > unlock
   ```

3. **Restart the `seaweedfs` service** to clear any wedged state and let it
   re-open the compacted volumes:

   ```sh
   docker compose restart seaweedfs
   ```

4. **Clean incomplete uploads.** Remove incomplete multipart uploads that the
   app-level abort did not catch — the SeaweedFS-native cleanup, complementary to
   the API sweep (`Orphan multipart parts` above):

   ```sh
   docker compose exec seaweedfs weed shell
   > s3.clean.uploads
   ```

#### Repair: dangling backup rows

A backup row whose archive the store does not hold is **dangling**: the Web UI
lists it, but it cannot be downloaded or restored. Since issue #4086 a create or
an upload records its row only once its archive is written, but a deployment
that ran an older release through a storage incident can still hold such rows,
and nothing removes them on its own. Once the store and the database are healthy
again (the Recovery steps above), find them with a dry run, then delete them:

```sh
# 1. List the dangling rows. Nothing is deleted.
docker compose exec api python -m mc_server_dashboard_api.integrity_sweep_cli \
  --delete-dangling
# 2. Delete the rows it listed.
docker compose exec api python -m mc_server_dashboard_api.integrity_sweep_cli \
  --delete-dangling --apply
```

Add `--server <server-uuid>` to either command to check one server only. The
pass sends one HEAD per backup row, under the server's lifecycle lock; it reads
no archive bytes and does not run the integrity sweep.

- **Only a "not found" answer marks a row dangling.** A row the store could not
  answer for (an outage, a timeout, a 5xx) is listed as skipped and is never
  deleted, and the command exits 1. Re-run it once the store is healthy.
- **A busy row is skipped.** When another lifecycle operation holds the server
  past the lock's wait budget, such as a backup delete in flight or a restore,
  the row is listed as skipped. Re-run to check it.
- **`--apply` deletes the row only.** It sends the store no archive delete. A
  row that is truly dangling has no archive to delete. If the store answered
  "not found" for an archive it still holds, the archive stays in the store
  with no row: no listing shows it. The row-less archive reclaim then deletes
  it once `storage_sweep.rowless_archive_grace_seconds` (7 days by default)
  has passed since the first API start or storage sweep pass after the
  `--apply`, the first to see it with no row (STORAGE.md Section 4.3). That
  holds however old the backup is, and across API restarts. One left under a
  server that has since been deleted is aged by its store time instead, and is
  reclaimed unless that server was deleted before `DeleteServer` recorded the
  archive it kept (STORAGE.md Section 2.1). Copying the archives of the rows
  the dry run lists out of the store is the only way to keep them. They are at
  `communities/<community-id>/servers/<server-id>/backups/<storage_ref>.tar.gz`,
  and the dry run names all three for each row. Copy them out before the
  `--apply`, or within the grace after it.
- **Each deleted row is audited** as `backup:delete_dangling`, with no actor.
- **`--apply` checks the store first.** It refuses with exit 2 unless the store
  owner marker names this database's installation (STORAGE.md Section 4.3). A
  store that is not this database's, such as a wrong bucket or fs root, holds
  none of its archives, so every row would look dangling. Once the database has
  had a marked store, an API started on such a store, or on an fs root whose
  mount is absent, does not write its marker there, so the check holds across API
  restarts. Do not run the claim command on such a store: it writes the marker
  the check looks for.
- **`--apply` checks the store again before each deletion.** If the store stops
  being this database's mid-pass, as when the fs root's mount drops or the
  bucket goes, the command stops with exit 2 and the same refusal. The rows it
  deleted before stay deleted; each is in the log and the audit trail. Fix the
  store, then re-run.
- **A marker that cannot be read stops `--apply`.** When the store fails on the
  marker read, before the pass or before a deletion, the command stops with
  exit 1 and one line naming the error, and deletes nothing more. Re-run it
  once the store is healthy. Not every such error is an outage: an fs root
  that is a file (`NotADirectoryError`), or a directory in place of the marker
  file `mcsd-owner.json` (`IsADirectoryError`), fails the same way on every
  run. Check the store path the error names before you re-run.

The other exit statuses are the command's usual ones: 3 when the database failed
or a lifecycle lock was lost. Rows already deleted stay deleted, so a re-run is
safe.

**What the marker check does not catch.** In four cases a HEAD can answer "not
found" for an archive that exists while the marker still names this database's
installation. `--apply` then deletes the row and keeps the archive:

- **A subtree below the fs root goes missing.** The marker sits at the root
  only. If `communities/`, or a directory below it, is a mount or a symlink of
  its own and it drops, the HEADs under it answer "not found" while the marker
  still reads.
- **The store flaps.** A store that is away for a row's HEAD and back for the
  marker read passes the check.
- **The store is not the API's, but carries its marker.** Examples are the old
  fs root after a move to the object backend, or a stale copy of the root. This
  needs a configuration other than the API's; `docker compose exec api` runs the
  command with the API's own.
- **The API claimed a stand-in for its store.** A database upgraded from a
  version that did not record a marked store has no record until its first API
  start that finds its own marker. If the store was away at that start, behind an
  absent mount or a wrong path or bucket, the API claimed the stand-in
  (STORAGE.md Section 4.3). The claim command run on a stand-in does the same.

The dry run is the safeguard against all four: review its list before you
apply, as below.

**Worked example: the #4086 rows.** While a store's disk was full (2026-10-14
to 10-15), one server's backup schedule kept recording rows it could not archive.
From 2026-10-15 12:19 to 14:09 UTC it wrote 21 `scheduled` rows, about every 5.5
minutes, each with an unknown size and no archive in the store. The dry run
lists those rows, newest first:

```text
servers scanned: <n>
dangling backup rows (the store reports no archive): 21
  backup <backup-id> of server <server-id>, created 2026-10-15T14:09:<ss>+00:00, source scheduled, community <community-id>, storage_ref <storage-ref>
  ...
  backup <backup-id> of server <server-id>, created 2026-10-15T12:19:36+00:00, source scheduled, community <community-id>, storage_ref <storage-ref>
skipped (the store could not say whether the archive exists; re-run once it is healthy): 0
skipped (server busy; re-run to check them): 0
dry run: nothing was deleted. Re-run with --apply to delete the dangling rows listed above.
```

Before you apply, check that every listed row falls in the incident window and
belongs to the server whose schedule failed. A row outside the window has lost
its archive some other way; find out why before you delete it. Then run the
`--apply` command. It prints the same list and ends with
`deleted: 21 (each audited as backup:delete_dangling)`. The rows drop out of the
server's backup list, and retention no longer counts them.

**A row the store cannot size stalls its server's retention.** Before it ranks,
the retention prune sends a HEAD for each `scheduled` row whose size is unknown.
If that HEAD keeps failing with anything other than "not found", such as an S3
`403 AccessDenied` or an fs `EACCES`, the server's prune fails on every run, and
its scheduled backups are no longer pruned. Each run logs this WARNING, which
names the backup whose HEAD failed:

```text
retention prune of server <server-id> stopped before selecting anything: NULL-size scheduled backup <backup-id> (storage_ref <storage-ref>) could not be sized (<error type>: <error>), and the ranking needs its size. The next run retries.
```

The prune stops at the first HEAD that fails, so other rows of the server may
fail too once that one is dealt with. `--delete-dangling` cannot clear such a
row: it lists the row as skipped and exits 1. To find every row the prune sends
a HEAD for, with the community id its archive's location needs (`mcsd` is the
`POSTGRES_USER` and `POSTGRES_DB` of `.env`):

```sh
docker compose exec db psql -U mcsd -d mcsd -c "SELECT b.id, b.storage_ref,
  b.created_at, s.community_id FROM backup b JOIN server s ON s.id = b.server_id
  WHERE b.server_id = '<server-id>' AND b.source = 'scheduled'
  AND b.size_bytes IS NULL"
```

A row's archive is
`communities/<community-id>/servers/<server-id>/backups/<storage_ref>.tar.gz`:
that key in the bucket, or that path under the fs root.

Then do one of the following:

- Fix the store's permission so the HEAD answers again. The next prune sizes
  the row and runs.
- If you have confirmed in the store itself that the row's archive is gone,
  delete the row by hand. This delete is not audited:

  ```sh
  docker compose exec db psql -U mcsd -d mcsd -c \
    "DELETE FROM backup WHERE id = '<backup-id>'"
  ```

#### Steady-state prevention

Three steady-state mechanisms keep the store from filling in normal operation; this
runbook is the fallback for when they have already fallen behind. Do not re-tune
them here — each has its own subsection:

- **Auto-vacuum threshold.** `compose.yaml` sets `-master.garbageThreshold=0.1`,
  so SeaweedFS's built-in periodic vacuum compacts a volume once its garbage
  ratio crosses 10% — early enough that the headroom to compact is still
  available. See [Vacuum tuning and manual recovery](#vacuum-tuning-and-manual-recovery)
  above.
- **Metadata-log purge.** The filer logs every metadata change under
  `/topics/.system/log`, in the collection `_meta`, and deletes none of it by
  itself. A publish adds about 1.1 KB for each file of the working set, whatever
  the file's size (measured on 4.57). So `compose.yaml` has SeaweedFS's master run
  `fs.log.purge -daysAgo 7` an hour after the store starts and every hour after
  that. It deletes the log's days that began more than 7 days ago, so 6 to 7 days
  of log are kept, and the automatic vacuum gives the space back. Without `-force`,
  it also keeps what the bucket's lifecycle rules need, the longest rule's days and
  one more. If you set `DAYS_AFTER_INITIATION` in
  `scripts/provision_object_lifecycle.py` to 6 or more, raise `-daysAgo` to at
  least 2 more than it: `api/tests/test_compose_seaweedfs_flags.py` checks that
  margin. The run takes the lock of `weed shell`, which
  only shell commands use: it waits while you hold it, and does not hold up the API.
- **App-side periodic sweep.** The API reclaims orphan staging/snapshot prefixes,
  aborts orphan in-progress multipart uploads and reclaims backup archives no
  row names, once past their grace, on a loop (daily by default,
  `storage_sweep.interval_seconds`). See CONFIGURATION.md
  [Section 5.15](../app/CONFIGURATION.md#515-crash-recovery-storage-sweep).

The bucket's `AbortIncompleteMultipartUpload` rule is not one of them: nothing
compose starts executes it
([Bucket lifecycle rule](#bucket-lifecycle-rule-abortincompletemultipartupload)
above).

#### Disk headroom

On a single host the object store, PostgreSQL, the worker scratch and Docker
usually share the root filesystem
([What filesystem the scratch dir belongs on](#what-filesystem-the-scratch-dir-belongs-on)).
The store is what grows, so `compose.yaml` runs `weed server` with
`-volume.minFreeSpace=5`: the store stops writing while 5% of the filesystem is
still free, instead of at SeaweedFS's 1% default.

**What the minimum does.** While less than 5% of the filesystem that holds the
`seaweedfs-data` volume is free, SeaweedFS makes every volume read-only:

- Writes fail, so snapshots, backups and uploads fail. S3 answers them with
  `500 InternalError` ("We encountered an internal error, please try again."),
  so a client, the API included, sees only a 500. The reason is only in the
  store's own log (next subsection).
- Reads and deletes still work. A delete writes its tombstone into the
  read-only volume.
- The automatic vacuum still compacts a volume that is read-only for this reason
  alone, so the space held by garbage still comes back.
- SeaweedFS checks free space when it starts and then once a minute, and the
  master learns the result at the next heartbeat, which runs every 5 seconds. So
  the store stops writing up to a minute after free space drops below 5%, and
  writes in between still succeed. Writes resume up to about 65 seconds after 6%
  or more is free again: a store that went low stays read-only until free space
  is 1% of the filesystem above the minimum, and then it takes up to a minute
  until the next check, plus a heartbeat. Nothing has to be restarted.

SeaweedFS measures free space as `df`'s `Avail` divided by its `Size`. That can
be lower than `100% - Use%`, because `Use%` leaves the blocks the filesystem
reserves for root (5% by default on ext4) out of its total.

**What it does not cover.** The minimum stops only the store's volume writes,
and only at its next check, up to a minute late. PostgreSQL, the worker scratch,
the API's temporary files and the container logs keep writing into the
remaining 5%, and so does SeaweedFS itself: delete tombstones into its volumes
and the filer's metadata store. While the store is low, the filer
retries its metadata-log write about every 0.75 s after a metadata change,
logging `metadata log write failed` each time, so its log grows several times
faster. The minimum keeps the store from taking the last of the disk; it does
not keep the disk from filling.

**Threshold order: your alert >= 15% > 10% > 5% > 0.** Your own alert
threshold must sit above the 5% minimum: an alert at 5% or below fires only
after the store has stopped writing. Between 5% and 0 the rest of the host
still has room; at 0 PostgreSQL cannot write its WAL and stops with a PANIC.
The API's thresholds are constants, both above the 5% minimum: it warns below
15% and skips scheduled backups below 10%
([Disk-usage warnings and alerting](#disk-usage-warnings-and-alerting)). The
host check in the next subsection uses 15% too, the API's warning threshold,
above the 10% where scheduled backups stop.

**Raising the minimum on a host already below it.** A new minimum applies when
`seaweedfs` next starts. If less than the new minimum is free by then, every
volume comes up read-only and stays so until space is freed. Check `df` first.
The update that brought 5% is such a raise, from 1% (Section 9). The value is
part of `compose.yaml`, with no `.env` setting, so on a full host the remedy is
to free space ([Recovery](#recovery) above).

**Compaction headroom.** Vacuum writes the compacted copy of a volume beside the
original before swapping it in
([Vacuum tuning and manual recovery](#vacuum-tuning-and-manual-recovery)). It
needs free space for about the volume's live data plus a sixteenth, but never
more than the volume's current file, which it needs whole when SeaweedFS does
not know how much of it is deleted. It counts all of `Avail`, the 5% included,
so the reserve doubles as compaction room, but only up to its size. The
automatic vacuum compacts one volume at a time, and a volume grows to about
30 GiB (`-master.volumeSizeLimitMB` defaults to 30720, counted in MiB), so a
full one can need about 30 GiB. On a filesystem smaller than about 600 GiB, 5%
is less than that: plan for the larger of 5% and 30 GiB free.

**Volume slots.** `compose.yaml` runs `weed server` with `-volume.max=70`, so
the store holds at most 70 volumes, each up to 30 GiB, garbage included until it
is vacuumed. SeaweedFS does not create volumes one at a time: a collection that
needs a volume gets a batch, and each collection has its own volumes. Three
collections take part:

- **The bucket, `mcsd`,** gets 7 volumes at its first write.
- **The filer's metadata log, `_meta`,** gets 2. The filer first writes the
  log a minute after it starts. SeaweedFS 4.56 keeps the log in this
  collection. It holds about a week of log ([Steady-state
  prevention](#steady-state-prevention) above): 5.5 GB for 30 servers of 1,000
  files each that publish every hour, so it stays within its 2 volumes.
- **The empty collection, `""`,** is where 4.55 kept the metadata log, in a
  batch of 7. 4.56 still asks for it when its `_meta` request fails, or is
  slow to answer, and `""` then takes its 7. A store where 4.55 left 7 volumes
  in `""` (as at `-volume.max=70`) keeps them: 4.56 left them as they were and
  wrote its log to `_meta`, so after the update that store holds 16 volumes,
  `mcsd` 7, `""` 7 and `_meta` 2.

So a store holds 9 volumes after its first writes, or 16 when `""` has its 7.
The number is chosen this way (issue #2786):

- **Through 4.55, the default of 8 starved one collection.** The bucket and
  the metadata log each asked for 7, so the first to ask took 7 and the other
  got what was left. The live store was measured at 8/8 under that default:
  `mcsd` held 7 volumes and the metadata log 1, with no slot left to grow, so
  the bucket's ceiling was about 210 GiB. Had the metadata log asked first,
  the bucket would have had one volume, about 30 GiB.
- **4.56's default is 10, which leaves one slot.** It holds the bucket's 7
  and `_meta`'s 2 in either order. When `""` asked as well, it got that last
  slot, and the store sat at 10/10.
- **16 slots hold all three collections.** The other 54 leave the bucket up
  to 61 volumes, 1830 GiB. A 2 TB disk is 1863 GiB, and the 5% minimum above
  stops writes once about 1770 GiB of it are used, so on such a disk the
  minimum stops the store before the slot count does. A host whose
  `seaweedfs-data` filesystem is larger raises the number in `compose.yaml`.
- **A slot costs nothing until a volume is grown into it**, and a new volume is
  a few bytes: the whole `/data` of a probe store below, 9 volumes and the
  filer's and master's own stores, was 228 KiB.
- **`0`, one slot per 30 GiB of free disk, is not used.** On a fresh store on a
  200 GiB filesystem it gave 6 slots. The first S3 write took all 6 for `mcsd`,
  and the metadata log got none, in `_meta` or in `""`: from its first flush
  on, every metadata-log write failed with `No writable volumes and no free
  volumes left`, about every 0.75 s.

Probe numbers, not the deployment's: 2026-12-08, `chrislusf/seaweedfs:4.56`,
the compose entrypoint and command line, on fresh stores outside compose (a
2 GiB tmpfs, and a Docker volume on ext4). After a first S3 PUT and the
filer's first metadata-log flush (60.0 s after the filer started), the
master's `/dir/status` showed `Max` 70 and `Free` 61, with 7 volumes for
`mcsd` and 2 for `_meta`. That held in both orders: the PUT before the flush,
and the flush before any PUT. One PUT-first run started while 12 other probe
stores were starting on the host, and its bucket's 7 volumes took 40 s to
create. There the master logged a request for `""` 10.0 s after the one for
`_meta`, and the run ended at `Free` 54, with 7 volumes for `""` that stayed
empty. A store that 4.55 had left at `mcsd` 7 and `""` 7 came up healthy on
4.56, read its objects back, took new writes, and ended at `Free` 54 as well:
`mcsd` 7, `""` 7, `_meta` 2. None of these runs logged `Not enough data
nodes`. With the flag unset, 4.56 showed `Max` 10 and ended at `Free` 1,
`mcsd` 7 and `_meta` 2, in both orders. The unset run started beside the 12
other stores ended at `Free` 0, with 1 volume for `""`, and logged `create 7
volume, created 1: Not enough data nodes found!`. On 4.55 the same unset run
ended at `Max` 8, `Free` 0, `mcsd` 7 and `""` 1 with that line. The numbers
read on the deployment after the update are recorded on issue #2786.

Read the budget from the master:

```sh
docker compose exec seaweedfs curl -s http://localhost:9333/dir/status
```

`Topology.Max` is the budget and `Topology.Free` the slots left; under
`Layouts`, each collection lists its writable volume ids. `volume.list` shows
the same counts; on the probe they read `volume:9/70 active:9 free:61`, and
`volume:16/70 active:16 free:54` on the probe store upgraded after 4.55 had
left 7 volumes in `""`.

The signal that the slots have run out is `Free` at 0 while writes fail with
`No writable volumes and no free volumes left for …` and no
`disk free … < required` line is logged (next subsection): no volume of the
collection takes writes, and no slot is left to grow one. Low disk fails writes
with the same message, and the `disk free` line is what tells the two apart; in
`volume.list` low disk shows as `active:0`, with every volume `ReadOnly:true`.
Raising `-volume.max` is a change to `compose.yaml`.

**The API's temporary files.** The API spools uploads, and on the object
backend whole archives, in its container's temporary directory. That directory
and the store's volume are both under Docker's data root (`/var/lib/docker` by
default), so on a single host they draw on the same free space. Concurrent spools
add up.

- An upload's multipart part is spooled there as it arrives, on either backend,
  and stays until the request ends: up to 8 GiB plus 9 MiB for a backup upload,
  8 GiB plus 29 MiB for a server import, 513 MiB for a files upload or a
  plugin, and 257 MiB for a resource pack. It is written for any caller with a valid access token, before
  the route checks the caller's permission (a 403 or 404 comes after the whole
  part) and before an archive, plugin or resource-pack upload takes its slot (a
  503 `upload_busy` too). The plugin and resource-pack uploads share four slots
  of their own, apart from the archive uploads' four (issue #3917).
  A resource pack the upload repacks, to move its `pack.mcmeta` to the root, is
  written there as well, and so is a pack nested in the uploaded zip: up to four
  such files at once for one upload, each of up to 512 MiB.
- A files upload's extract and a server import decompress the archive's members
  there, into one file that stays until the request ends: up to 512 MiB for an
  extract and 8 GiB for an import, the caps on what each may extract to. So an
  import at its caps holds about 16 GiB there, its upload and its members. They
  take an archive-upload slot first, so at most four archive uploads hold one
  at once.
- When this directory fills (`ENOSPC`, or `EDQUOT` for a quota) while an
  upload's part is spooled, on any upload route, while a server import or a
  files upload's extract decompresses its members, while a resource-pack upload
  writes a nested or repacked pack, or while a creation from a modpack downloads
  or unpacks the pack, the request answers 507 `insufficient_storage`, and the
  API logs a WARNING naming the errno and the directory (issues #5056, #5459,
  #5659). No server, server file or resource pack is created or changed. A jar
  that a modpack creation had already downloaded stays in the plugin cache until
  its garbage collection. Free space and send the request again.
- A creation from a modpack (Section 13) holds its `.mrpack` there, as an
  upload's part or, for a pack picked on Modrinth, as the API downloaded it:
  up to 512 MiB. Beside it, until the request ends, are the pack's members,
  unpacked, up to 1 GiB, and the files it downloads that are not jars. It
  takes an archive-upload slot before it downloads or unpacks anything, as the
  extract and the import do; an uploaded part is spooled before that, as above.
- A backup's `.tar.gz` is built there whole, uploaded, then deleted: a backup of
  N bytes needs about 2N free while it is made, and N afterwards. A server
  delete packs its `final.tar.gz` the same way.
- A snapshot publish holds the world's tar, uncompressed, while it uploads the
  files in it.
- A restore or a backup health check holds one archive while it runs.
- An API killed during one of the last three leaves its file behind. The next
  start of the API removes it (issue #5813).
- On the fs backend, the integrity sweep (`integrity_sweep_cli`, run in the
  `api` container) extracts the backup a health check reads there: one backup
  at a time for each run, up to the 8 GiB decompressed-size cap. The tree is
  removed when the check ends; a sweep killed during a check leaves it behind
  ([`../app/STORAGE.md`](../app/STORAGE.md) Section 7.3).

**Container logs.** Each compose service keeps at most 250 MB of `json-file`
log (`max-size` 50m, `max-file` 5), 2 GB for the eight services. That bound
holds for `seaweedfs` too: `weed` runs with `-logtostderr=true`, so it writes no
log files of its own in the container (issue #4206). Each Minecraft server
container keeps up to 250 MB at the worker's defaults
(`driver.container.log_max_size` 50m, `driver.container.log_max_file` 5). See
[Container log rotation](#container-log-rotation).

#### Disk-usage warnings and alerting

**What the API watches.** The API reads the free space of the store's
filesystem when it starts and then once a minute, measured as SeaweedFS
measures it ([`../app/STORAGE.md`](../app/STORAGE.md) Section 7.5, issue
#4151). On the `object` backend it reads the SeaweedFS volume server's
`GET /status` on port 8080, at the URL in `storage.object.seaweedfs_volume_url`,
which `compose.yaml` sets to `http://seaweedfs:8080`. On `fs` and `remote-fs` it
reads the filesystem of `storage.fs.root`. Below 15% free:

- The Storage tile on the admin Overview shows `low`, with the free space and
  the total.
- Every page of the WebUI's shell shows platform admins a banner with a link
  to the Overview. That is every page but sign-in, registration and the
  not-found page, which render without the shell
  ([`../ui/WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 6.12).
- The API log gets one WARNING, `store capacity low`, when the level enters
  it, and one INFO, `store capacity ok`, when it returns.

Below 10% free, the API also skips scheduled backups
([`../app/CONFIGURATION.md`](../app/CONFIGURATION.md) Section 5.14):

- A due scheduled backup that would write an archive writes none. Its run is
  recorded as `skipped`, with the detail `storage low`. A server at rest that
  has not changed is still recorded `unchanged`.
- Members with the community's dashboard open get a toast, "Scheduled backup
  skipped", on a schedule's first such skip. Later ones stay silent until the
  schedule records any other outcome.
- Manual and uploaded backups still run.
- The Storage tile shows `critical`, and the banner says that scheduled
  backups are skipped.
- The API log gets one WARNING, `store capacity low`, naming 10%, when free
  space drops below it.

A skipped run prunes nothing, so the skips free no space: free it as
[Recovery](#recovery) describes. Scheduled backups run again at the first
occurrence after a reading of 10% or more free.

A failed reading keeps the last good one for five minutes. When the last good
reading is older than that, or the first reading after a start fails, the tile
shows `unknown` and the log gets one WARNING, `store capacity unknown`, with
the last error.

**What it does not cover.** The API mails and pages no one, and it watches only
while it runs. It reads only the store's filesystem: PostgreSQL's volume and the
scratch directory are watched only when they share that filesystem. It reads
nothing on a generic S3 store. So set up a check on the host too.

This script checks the directory of each volume in `VOLUMES` and each path in
`EXTRA_DIRS`, measured as SeaweedFS measures it. It prints a line for each one
with less than `THRESHOLD` percent free and for each one it could not measure,
and exits 1 if it printed any. On a single host the volumes share one
filesystem, so a full disk prints one line per volume. It runs as root, because
the volume directories under `/var/lib/docker` are closed to other users.

- `VOLUMES` holds Docker volume names, `<project>_<volume>`. They are
  `mcsd_seaweedfs-data` and `mcsd_db-data` for the `mcsd` project that
  `compose.yaml` pins. A stack started with `-p <name>` or
  `COMPOSE_PROJECT_NAME=<name>` has `<name>_seaweedfs-data` and
  `<name>_db-data` instead; `docker volume ls` lists them.
- `EXTRA_DIRS` holds plain paths. Add `MCSD_SCRATCH_DIR` there when it is on a
  filesystem of its own, for example `EXTRA_DIRS="/opt/mcsd/scratch"`.

```sh
#!/bin/sh
# /usr/local/sbin/mcsd-disk-check
THRESHOLD=15
VOLUMES="mcsd_seaweedfs-data mcsd_db-data"
EXTRA_DIRS=""
dirs=$(docker volume inspect --format '{{ .Mountpoint }}' $VOLUMES) && [ -n "$dirs" ] || {
  echo "mcsd-disk-check: cannot find the directories of: $VOLUMES"
  exit 1
}
status=0
for dir in $dirs $EXTRA_DIRS; do
  df -P "$dir" | awk -v t="$THRESHOLD" -v d="$dir" '
    NR == 2 { free = $4 * 100 / $2
              if (free < t) { printf "%s: %.2f%% free, below %d%%\n", d, int(free * 100) / 100, t; low = 1 } }
    END { if (NR < 2) { printf "%s: df gave no figures\n", d; exit 1 }
          exit low }' || status=1
done
exit "$status"
```

A systemd timer runs it every ten minutes. A run that exits 1 shows in
`systemctl --failed`, and its output in `journalctl -u mcsd-disk-check`:

```ini
# /etc/systemd/system/mcsd-disk-check.service
[Unit]
Description=Free-space check for the mcsd stack

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/mcsd-disk-check
```

```ini
# /etc/systemd/system/mcsd-disk-check.timer
[Unit]
Description=Run mcsd-disk-check every ten minutes

[Timer]
OnCalendar=*:0/10

[Install]
WantedBy=timers.target
```

```sh
sudo chmod 755 /usr/local/sbin/mcsd-disk-check
sudo systemctl daemon-reload
sudo systemctl enable --now mcsd-disk-check.timer
```

For mail instead, run it from cron, which mails a job's output to `MAILTO` (this
needs a working local mail transfer agent). The script prints nothing while
every directory is measured and above the threshold:

```sh
# /etc/cron.d/mcsd-disk-check
MAILTO=ops@example.com
*/10 * * * * root /usr/local/sbin/mcsd-disk-check
```

The store's own log shows when it has stopped writing. While the store is low,
the filer retries its metadata-log write about every 0.75 s, and each retry
logs `No writable volumes` three times. The master's assign line for the
metadata log's collection names it as `for collection:_meta replication:…`.
The filer then asks for the empty collection instead, so a second assign line
and the filer's own `metadata log write failed` line both read
`for collection: replication:…`. A write to the bucket reads
`for collection:mcsd replication:…`. The second `grep` drops the three
metadata-log lines:

```sh
docker compose logs seaweedfs \
  | grep -i -E 'disk free .* (< required|needed to leave)|disk status:|no writable volumes' \
  | grep -v -e 'for collection:_meta replication:' \
      -e 'for collection: replication:' -e 'metadata log write failed'
```

- `dir /data disk free 3.21% < required 5.00%`: the volumes are read-only for
  low disk. Logged once a minute while it lasts.
- `dir /data disk free 5.50% >= required 5.00% but still below 6.00% needed to
  leave the low-disk state`: the volumes are still read-only for low disk, until
  6% is free (Disk headroom above). Logged once a minute while it lasts.
- `disk status:` followed by the filesystem's figures: more than 95% of it is
  used, the same point as the 5% minimum. Logged at every free-space check while
  it lasts.
- `No writable volumes and no free volumes left for …`: a write found no
  writable volume and no free slot to grow one. With a low-disk line it is low
  disk; without one, the volume slots are used up (Disk headroom above). Other
  writes failing at the same moment can log the shorter `No writable volumes`.
- `no writable volumes for …, volume growth in progress`: a write came while
  SeaweedFS was still creating volumes, with slots free. It is transient, and not
  a sign that the store is full.

`volume.list` from the SeaweedFS shell (as in Diagnosis above) shows the
per-volume garbage backlog.

## 6. First-run bootstrap (create the platform admin)

There is no seeded admin and **no manual database step**. The first user
registered over HTTP on a fresh database automatically becomes the platform
admin; just register it:

```sh
curl -X POST http://localhost:8000/api/users \
  -H 'Content-Type: application/json' \
  --data @- <<'EOF'
{"username": "admin", "email": "admin@example.com", "password": "<a-strong-password>"}
EOF
```

curl reads the body from its standard input (`--data @-`), so the password is
not on its command line, where the host's process list (`ps`) would show it to
other local users.

The response carries `"is_platform_admin": true` for this first account. The
auto-grant is race-safe (concurrent first registrations produce exactly one
admin) and recorded in the audit log (a `user:platform_admin_grant` entry). It
is keyed on *no users existing yet*, not *no admin existing*: once any user
exists, a later registration is never auto-promoted, so deleting or demoting
admins cannot silently re-open the bootstrap.

**Closed registration**: if you run with `auth.registration.open=false` (the
admin-provisioned posture, CONFIGURATION.md Section 7.4), the *first* registration
on an empty database is allowed even so — it is the only way to create the
bootstrap admin. The open flag is
enforced normally for every registration after the first user exists.

From here on, that admin manages all further accounts through the authenticated,
audited admin API (granting/revoking the admin flag, deactivating/reactivating,
deleting, and listing users; `PUT /api/admin/users/{id}/platform-admin`,
`POST /api/admin/users/{id}/deactivate` and friends) — for example,
promoting an additional admin:

```sh
curl -X PUT http://localhost:8000/api/admin/users/<user-id>/platform-admin \
  -H @- \
  -H 'Content-Type: application/json' \
  -d '{"grant": true}' <<'EOF'
Authorization: Bearer <admin-access-token>
EOF
```

`-H @-` reads the `Authorization` header from standard input (curl 7.55.0 or
later), so the token stays off the command line too.

### Accepting the Minecraft EULA on first run

Mojang's server refuses to start until you accept its EULA: a fresh server writes
`eula.txt` with `eula=false` and exits. The primary path is to accept the EULA at
creation — pass `accept_eula: true` on `POST /api/communities/{cid}/servers`, which
seeds `eula.txt` with `eula=true` into the server's initial working set.
Acceptance is recorded as part of the audited create.

A server created without `accept_eula` has no `eula.txt`, and the API refuses its
start with 409 `eula_not_accepted` before placing it on a Worker; the server stays
stopped. Accept the EULA with the start instead:
`POST /api/communities/{cid}/servers/{sid}/start?accept_eula=true` writes
`eula.txt` with `eula=true`, then starts the server. The Web UI's start button
does the same: when the start is refused this way, it opens an accept-and-start
dialog that sends this request.

### Forge servers install on first start

A Forge server type resolves to the Forge **installer** JAR (not a directly
launchable server JAR): the API ships it into the working set at `server.jar`, and
the worker runs the supervised `--installServer` step the first time the server
starts (the `forge-argsfile` launch mode). The installer produces the Forge
libraries tree and the generated args file; the worker then launches via that args
file. A Forge for Minecraft 1.16.5 or older produces a `forge-<version>.jar` in the
working-set root instead, and the worker launches that jar.

A NeoForge server installs the same way, under the `neoforge-argsfile` launch
mode, with the NeoForge installer from `maven.neoforged.net`. Its args file is
under `libraries/net/neoforged/neoforge/<version>/`, and it has no root-jar
launch: a NeoForge install that leaves no args file has failed. Before an
install the worker removes the args files earlier NeoForge builds left.
NeoForge publishes new builds far more often than Forge, hundreds on one
Minecraft version, and a start installs the newest one the catalog resolves,
so a NeoForge server installs again at many more of the starts that hydrate
its installer, each time downloading roughly 80 to 100 MB of libraries and
Minecraft's server jar. On a Minecraft version NeoForge has only `-beta`
builds for, a new build can also bring breaking changes. The install record,
the install log, the retries and the crash reasons below apply to a NeoForge
server too, and keep their `forge` names there. The root `forge-*.jar`, and
the upgrade of a server installed before the record named its installer,
apply to Forge only.

Once an install has completed — the installer exited 0 and left an args file or
such a jar — the worker records it in `.mcsd_forge_installed` at the working-set
root, with the SHA-256 of the installer that made it, and subsequent starts with
that installer at `server.jar` skip the install and launch what it left. A start
without that record runs the installer, whatever install outputs the working set
holds: an args file or jar left by an install that failed, that was stopped part
way, or that a snapshot captured while it ran says nothing about whether the
install finished (issue #3355). So does a start whose `server.jar` is another
installer than the one recorded (issue #4058): a Forge version update installs
the new version at the first start that hydrates its installer, which is when a
JAR change reaches the worker ([`../app/STORAGE.md`](../app/STORAGE.md), "JAR
posture"). A start with no `server.jar` launches the recorded install. Before
every install, the first attempt or a retry, the worker removes the record, and
refuses the install if it cannot, then removes the stale args files and root
`forge-*.jar` an earlier install left; the libraries of the earlier version stay
in `libraries/`. The record is an ordinary file of the working set: it travels
with the server's snapshots and hydrates, and deleting it through the file API
makes the next start install again.

A Forge server installed by a worker from before this record named the installer
has an empty record or none. Its first start after the upgrade runs the
installer once more, which needs the installer's download hosts to be reachable
and the installer at `server.jar` (every hydrate puts it back), and then records
the install; it never launches the tree it held without it. If that install
fails, the server goes `crashed` as below, and its next start installs again.

The first start therefore takes noticeably longer than a vanilla/Paper start while
the installer downloads Forge's libraries and Minecraft's server jar. The
installer's combined output is
written to `logs/forge-install.log` in the server's working set, readable through
the file API — check it if a Forge first start fails or stalls. The log holds
the latest start's install only: each start empties it as its install begins,
and it keeps every attempt of that install, retries included. It is at most
3 MiB, inside the file API's 4 MiB read cap: once an install prints more, the
log keeps the first 64 KiB of the install's output and its latest output — the
latest attempt whole when that fits, and always the end, where the installer
reports what failed — with a line
`[mcsd] omitted N bytes of install output here …` between them. The log is
best-effort: when the worker cannot write it safely it logs
`forge install log not written` at `WARN` with the reason and the install goes
on without it. Besides something planted at `logs/`, that happens when the
worker cannot give the log to the server's user (no `CAP_CHOWN`), when
`/proc/self/fd` is not accessible to it, or when it lacks both `CAP_FOWNER`
and `CAP_DAC_OVERRIDE` under `fs.protected_hardlinks=1`. On a scratch
filesystem without `O_TMPFILE` (NFS, some FUSE filesystems) a worker without
`CAP_CHOWN` leaves the worker-owned `logs/` or log it created in place — the
`WARN` says so — and the server's user cannot write there until an operator
re-owns or removes it ([`../app/SECURITY.md`](../app/SECURITY.md), "Container
hardening"). A write to the log that fails part way through (a full or failing
filesystem) logs `forge install log write failed` at `WARN` with the error, and
the install goes on: the log stops at the failure point for the rest of that
install, and the worker still reads the rest of the installer's output to
explain a failed install.

If the install fails, the server goes `crashed` with a reason. An installer that
exits non-zero is retried twice (the usual cause is a failed download) before the
crash is reported. Two failures are recognised and reported at once, without a
retry, because a retry cannot fix them:

- **Out of memory** — the install container was OOM-killed at the server's memory
  limit, or the installer's JVM ran out of the heap derived from it
  (`java.lang.OutOfMemoryError` in the install log). Stop the server, raise its
  memory limit, and start it again.
- **Java incompatible** — the installer died on
  `java.lang.UnsupportedClassVersionError`: the image configured for the Java
  major this Minecraft version selects
  (`driver.container.images`) provides an older Java than the
  installer needs. Fix the image mapping.

The API does not restart a server that crashed for either of these reasons on
its own, even while its desired state is `running`: it stays crashed until it is
stopped and started again ([`../app/CONFIGURATION.md`](../app/CONFIGURATION.md)
Section 5.6).

The server detail page shows these explanations in its crash banner and offers
**View install log** there, which shows the tail of `logs/forge-install.log`.
The file API serves a server's files only while it is running or at rest, so a
server that crashed while its desired state is still `running` has to be
stopped before the log can be read.

The Forge installer forks Java grandchild processes that can outlive their parent
and re-parent to the worker. In the `compose.yaml` deployment this is handled by
`init: true` on the worker service (Docker injects tini as PID 1). If you run the
worker outside Compose — as a bare-metal process or in a container launched by hand
— ensure it is started under an init process (e.g. `tini -- ./worker`) or pass
`--init` to `docker run`. Without an init, these grandchildren become zombies that
accumulate until the worker process exits.

## 7. How Minecraft server ports reach clients

The worker's container driver publishes each server's assigned game port
(`server.game_port`) from the MC container to the host. Every start carries that
port in the `server.properties` seed the API sends, and before the container is
created the worker writes the seed's `server-port` and RCON settings, with a
fresh RCON password, into the server's `server.properties` over whatever the file
said, keeping every other line (issue #4769). The seed of a server with a
resource pack also carries the pack's keys as its assignment sets them, the
`resource-pack` URL built on the current `server.public_base_url` (issue
#6177). The worker writes them the same way, and drops any resource-pack key
the seed has no line for, so a server with no pack starts with none (issues
#6314, #6349). So a `server-port` written into the
file by hand, by a plugin or by an installer never decides the published port:
the server is back on its assigned port at its next start. A restart writes the
same values again, with a fresh RCON password of its own. Players connect
to the host on the server's game port. Because these MC containers are created
at runtime — not declared in `compose.yaml` — the host firewall must allow
inbound traffic to whichever game ports your servers use.

A server whose working set has **no** `server.properties` at launch gets the
whole file a new server is created with. Anything else at the name — a link or
another entry that is not a regular file, one larger than 4 MiB, a permission
problem — fails the start with an error naming the file, and nothing is written.
The seed grows the file: the worker writes its lines both before and after
the file's other lines (issue #5050), so a file that already holds them grows
by one more copy, 109 bytes with a five-digit port, by the difference where
its RCON password is shorter than the seed's 43 characters, by one more copy of
the resource-pack lines of a server with a pack, and by up to 3 bytes that
close its last line. So the API refuses a write
that would leave the file over 4 MiB, as written or once that seed is written
over it, before it changes anything (issues #5115, #5125, #5127): a settings
`PATCH`, a resource-pack assign or unassign, and a save, upload, rename or
rollback in the Files tab that lands on the file answer `413 file_too_large`,
as do an import and a creation from a modpack before the server exists, and a
restore answers `409 backup_unreadable`. A file edited outside the API is not
measured so; if it is past 4 MiB at launch, or the start's seed takes it past,
the start fails as above.

**The exception: a server with no assigned port.** A row with `game_port = NULL`
(see below) has no seed, so its start writes nothing. The worker publishes the
`server-port` its `server.properties` names, or Minecraft's 25565 when the file
names none, and the file's RCON password stays in force, one edited at rest in
the file editor included. A file that exists but cannot be read fails such a
start too, instead of falling back: 25565 is the relay's port, so a silent
fallback turns the server into a host-port collision that never starts. Backfill
the row (below) to bring the server under the rule above.

A server is covered only once its worker runs this version. An older worker
writes the seed only when nothing is at `server.properties` and publishes the
ports the file names, so on it the file's port and RCON password stay in force,
an RCON password edited at rest included. A restart rotates the RCON password
only once the API runs this version too: an older API's restart carries no seed,
and the worker relaunches on the one its start carried.

**Distinct ports are assigned at create.** The API tracks each server's game
port (`server.game_port`, DATABASE.md Section 7) and, at create, assigns the
lowest free in-range port (configurable via `ports.range_start`/`ports.range_end`,
default `25565..25664`; CONFIGURATION.md Section 5.8), unique deployment-wide, and
seeds `server-port=<port>` into the new server's `server.properties`. So
operator-created servers need no manual `server-port` editing to avoid
host-port collisions. An operator may pass an explicit `game_port` at create
(rejected 422 out of range, 409 taken); a delete frees the port for reuse.

**Changing a server's port after create.** A stopped server can be re-ported via
`PATCH /api/communities/{id}/servers/{id}` with a `game_port` field. It
validates the new port like create (422 out of range, 409 taken), rewrites
`server-port` in the at-rest `server.properties`, and updates `server.game_port`
together, so under normal operation the DB and the real bind port stay in sync.
The server must be at rest (a running server is 409 `server_not_stopped`). This is
the preferred way to re-port — it keeps the tracked port and the file aligned,
unlike editing `server.properties` by hand.

**Import and restore re-apply the tracked port too.** A whole-server import and a
backup restore both republish a `server.properties` that came from somewhere else
— an export archive, or the working set as it was when the backup was taken — so
each re-applies the platform-managed keys (`server-port`, the RCON triple, the
resource-pack keys) from the DB afterwards. An archive carrying
`server-port=25565` therefore publishes the importing/restoring server's own
tracked port, not the archive's. A restore whose backup carries no
`server.properties` at all gets one holding just those keys, the same platform
keys a create seeds; if that rewrite fails, the restore answers 503
`seed_failed` (the world data is restored, the seed is not — retry the restore).
A restore then makes the row's overrides follow the restored file (issue #5855):
each takes the value the file holds, and one the file does not set is dropped,
so Settings shows what the server uses. A key that only the file has stays
there and is not made an override. The memory and CPU limits and the snapshot
interval stay as they are.
An API killed after the publish finishes this rewrite and the plugin list at its
next start, or when the server starts, whichever comes first (issue #5811): see
`restore_incomplete` in [`../app/DATABASE.md`](../app/DATABASE.md) Section 7.
Every start writes the tracked port and the RCON settings again, with a fresh
RCON password, so a password an archive or a backup carried stops working at the
server's first start.

**Residual drift modes.** Four remain, all recoverable:

- A `server.properties` edited outside the API — on the worker host, or inside the
  running container — is invisible to the platform until the next write path runs.
  The DB keeps the tracked port and the file keeps the edit; the next `PATCH`
  that carries `game_port` or `config` while the server is at rest and no
  Worker holds it, or a restore, overwrites it. An edit to `server-port` or to
  the RCON settings is also overwritten at the server's next start, except in
  the accepted residual of issue #5050, where the Java 7, 8 or 11 of a server up
  to Minecraft 1.13.2 can still read the file's own line
  ([`../app/CONTROL_PLANE.md`](../app/CONTROL_PLANE.md) Section 5,
  `StartServer`). Such an edit never decides the published port. A `PATCH`
  whose `config` changes the overrides or equals the stored config writes every
  stored override back over a different value the file holds for its key, so an edit
  made in the file editor, or by the console (`/whitelist on|off` writes
  `white-list`), to an overridden key is reverted. Any other `PATCH` leaves
  the file's values for them alone.

- The `PATCH`'s file write and DB commit are not atomic. The file is
  rewritten *after* the commit, so the drift is one-way: a failure in that
  rewrite (response 503 `seed_failed`) leaves the row on the new port or
  overrides while `server.properties` keeps the old ones. The port heals at the
  server's next start, which writes the row's port; the overrides stay until
  repaired as described below. A commit that fails never reaches the rewrite, so
  the file cannot run ahead of the row.
- A row with `game_port = NULL` tracks no port, so nothing is re-applied to its
  file (a restore leaves `server-port` as it found it, and a start writes
  nothing); backfill it as described below.
- A server restored on a version from before issue #5855 keeps the overrides it
  had before the restore, while the file holds the backup's values. Do not send
  the `PATCH` again for this one: it writes the old overrides over the restored
  file. Section 9's note on issue #5855 gives the fix.

Any other drift you find in the field is fixed by sending the `PATCH` again. To
a server at rest that no Worker holds, a `PATCH` rewrites `server.properties` to
what the row says for what it carries, wherever the file says otherwise,
whether or not the request changes the row (issue #2825): a `game_port` or a
`config` rewrites the tracked port, and a `config` that changes the overrides
or equals the stored config rewrites the overrides. So the request that
answered 503 `seed_failed` repairs what it left when it is sent again. It
leaves the overrides alone, though, when a save in between changed only other
`config` keys, such as the memory limit; send the stored config then. A
Settings save sends `config` only when it changed, so a save that changes only
the name leaves the file alone. While the server runs, or while a stop still holds its
Worker, a request carrying `game_port` is refused (409 `server_not_stopped` or
`server_assigned`), and one carrying only an unchanged `config` succeeds
without touching the file; send it again once the stop has released the
server. One thing a repeated
request cannot do: remove an override that the failed request removed. The row
no longer names that key, so its line stays in `server.properties`. Delete the
line in the file editor; an override's key is not platform-managed, so the
editor allows it. A restore also re-applies the tracked port, but it makes the
overrides follow the restored file instead of writing them. An import does not
repair this: it creates a new server rather than rewriting an existing one.

Every API path — create and import alike — assigns a port, so a row with
`game_port = NULL` arises only outside the API (a direct SQL write). For such a
**row without a tracked port**, nothing is auto-assigned. Prefer the update-port
API above to set its port (it backfills `game_port` and rewrites
`server.properties` together); the manual SQL backfill below is the fallback
when you have already set `server-port` directly in the file.

### A server on the RCON port

Every server's `server.properties` sets `rcon.port=25575`, the port RCON
listens on inside the server's container, so 25575 is never assigned as a game
port, and an explicit request for it is refused with 409. An earlier version
could assign it, which put a server's game listener and RCON on one port.

The upgrade's `migrate` step moves such a server (at most one: game ports are
unique) by the allocator's rule: to the lowest port of
`ports.range_start..ports.range_end` that no other server holds, other than
25575 and, when the relay is on, its host binds 25565 and 25665. This
`compose.yaml` gives `migrate` the same `MCD_API_PORTS__RANGE_START`,
`MCD_API_PORTS__RANGE_END` and `MCD_API_RELAY__ENABLED` as `api`, so it picks
the port the API would. It logs the server's name and id and both ports, which
`docker compose logs migrate` shows:

```
Moved server 'survival' (<id>) from game port 25575, the RCON port, to 25576; it listens there from its next start or restart
```

The server's game port in the API (`game_port`) is the new port too, and
without the relay its page in the Web UI shows it. The new port reaches
`server.properties` at the server's next start or restart, or earlier through
a write that re-applies the tracked port: a `PATCH` that carries `game_port`
or `config` while the server is at rest and no Worker holds it, or a restore
(above). A server that was running keeps listening on 25575 until it is
restarted. In relay mode players join by hostname and nothing changes for them.
Without the relay, players must connect to the new port, and the host firewall
must allow it.

If no port is free, the upgrade fails naming the server, `migrate` exits
non-zero, nothing changes and the new `api` does not start; free a port in the
range the error names and run the update again. A downgrade past this
migration leaves the server on its new port.

### Backfilling rows without a tracked `game_port`

A row with `game_port = NULL` is **invisible to port auto-assignment**: it is
excluded from the deployment-wide taken-port set, so the next auto-assigned
server can be handed the very host port that untracked server already binds (via
its `server.properties`) — a guaranteed host-port collision when both run. To make
the gap discoverable, the API logs a **startup WARN** listing the count and ids
of every `game_port = NULL` server. When you see it, backfill those rows so the
taken-set math becomes correct again.

The **preferred fix** is the update-port API (`PATCH .../servers/{id}` with
`game_port`), which sets `game_port` and rewrites `server-port` in one validated,
in-sync step. Use the manual SQL below only when you have already set the port
directly in `server.properties` and just need the DB row to match: read each
listed server's current bind port from `server.properties` (the
`server-port=<port>` line, via the files API) and write it into `game_port`:

```sql
UPDATE server SET game_port = <port-from-its-server.properties> WHERE id = '<id>';
```

The `game_port` column is `UNIQUE` deployment-wide, so a backfill that would
duplicate another server's port fails loudly — resolve the duplicate before
retrying. After backfilling, the WARN stops on the next restart.

The host interface the **game port** binds to is configurable via
`MCD_WORKER_GAME_BIND_IP` in `.env`, from which this `compose.yaml` sets the
Worker's `driver.container.game_bind_ip`. The in-code default is `127.0.0.1`
(loopback-only); this `compose.yaml` defaults it to `0.0.0.0` so a started server
accepts players out of the box, leaving the host firewall to govern which game
ports are actually exposed.

The **RCON port** is the worker's control channel and is never exposed off-host.
Inside each server's container it is 25575, which is never a game port (see
"A server on the RCON port" above). Its handling depends on `driver.container.network` (env
`MCD_WORKER_DRIVER_CONTAINER_NETWORK`):

- **Set** (this `compose.yaml`, rendering `mcsd-servers` — the value is
  `${COMPOSE_PROJECT_NAME:-mcsd}-servers`, the same expression as
  `networks.servers.name`, so a stack brought up under another project name
  keeps the two in step): the worker attaches each
  MC container to that user-defined network and dials RCON at the container's
  name over the network, as its Bedrock tunnel does Geyser's UDP port. There is
  **no host RCON or Geyser publication** — neither leaves the docker network. This is required for the containerized worker, whose
  own loopback is not the host loopback where a published RCON port would land.
  `mcsd-servers` is pinned as a second network, separate from the
  control-plane `mcsd`, and the `worker` service is attached to both so it shares
  container-name DNS with the MC containers it creates while also reaching
  `api:50051` / `api:8000`. The network **must be user-defined**
  (a `docker network create` network, as the pinned `mcsd-servers` is): the
  default `bridge` has no container-name DNS, so pointing this at `bridge` lets
  the attach succeed but the RCON dial silently fails.
- **Unset** (bare-metal worker): RCON and Geyser's UDP port are published to
  the host loopback (`127.0.0.1`), each on a port the Docker daemon assigns per
  server, and dialed there ([`../app/BEDROCK_TUNNEL.md`](../app/BEDROCK_TUNNEL.md)
  Section 2).

## 8. TLS guidance

### HTTPS requirement for the browser UI

The browser UI **must be reached over HTTPS** for the default configuration to
work. The refresh cookie is issued with `Secure; HttpOnly; SameSite=Strict;
Path=/api/auth`
(`auth.py`, `config.py` `refresh_cookie_secure=True`). Over plain HTTP the
browser refuses to store a `Secure` cookie, so the silent token refresh always
fails and the user is forced to re-login when the access token expires (~900 s /
15 minutes). This is not an idle timeout — there is no such feature; the user is
hard-logged-out because the refresh cookie was never stored.

#### Cloudflare Tunnel (recommended)

The `cloudflared` service in `compose.yaml` is the supported
HTTPS path. It is gated behind the `tunnel` compose profile (the relay uses a
separate `relay` profile).

How it works: the browser reaches the Cloudflare edge over HTTPS (the public
hostname is configured in the Cloudflare Zero Trust dashboard); `cloudflared`
runs on its own network, `mcsd-tunnel`, which it shares with the `api` alone,
and forwards traffic to `api:8000` over plain HTTP on that network. It reaches
no other service, so a public hostname must target the api. No inbound port, no
TLS certificate, and no reverse proxy are needed on the host. The default
loopback bind (`API_HTTP_BIND_IP=127.0.0.1`) is correct for this topology —
`cloudflared` reaches the API over `mcsd-tunnel`, not the host port, so the
API does not need to be published on all interfaces.

**Client addresses.** Every tunnelled request reaches the API from
`cloudflared`, so the API takes the client from `X-Forwarded-For`. `compose.yaml`
pins `cloudflared` at `10.61.47.2`, and by default the API trusts the header from
that address and from no other peer
([`../app/CONFIGURATION.md`](../app/CONFIGURATION.md) Section 7.3). The per-IP
login lockout and registration cap then count each client, not the tunnel, with
nothing to set. That the Cloudflare edge puts the connecting address at the
right of the header is inferred from cloudflared's source and Cloudflare's
header reference, not yet observed through a real tunnel; the check after an
update is in Section 9.

`mcsd-tunnel` is `10.61.47.0/29`. It exists even with the `tunnel` profile off,
because the api joins it either way, and a subnet is global to the Docker
daemon: when the range overlaps another network on the host, `docker compose up`
fails at network creation, before it touches a container. Set
`MCSD_TUNNEL_SUBNET_PREFIX` in `.env` to move it (`MCSD_TUNNEL_SUBNET_PREFIX=10.61.49`
gives `10.61.49.0/29`, with `cloudflared` at `10.61.49.2`); every address and the
trusted entry follow. A second stack on the same host must set its own.

To enable:

1. Add `tunnel` to `COMPOSE_PROFILES` in `.env`:

   ```sh
   # example: object backend + Cloudflare Tunnel
   COMPOSE_PROFILES=object,tunnel
   ```

2. Create a tunnel in the Cloudflare Zero Trust dashboard, add a public
   hostname pointing to `http://api:8000`, and copy the tunnel token.

   That target lives in the Cloudflare dashboard, not in this repository, so it
   is the one thing `MCD_API_SERVER__HTTP_PORT` (Section 3) does not move: if you
   change the container-side port, update the public hostname's target to match
   or the tunnel forwards to a closed port.

3. Set the token in `.env`:

   ```sh
   CLOUDFLARE_TUNNEL_TOKEN=<token from the dashboard>
   ```

   `compose.yaml` hands it to `cloudflared` in the `TUNNEL_TOKEN` environment
   variable, not on its command line, so the host's process list (`ps`) does
   not show it to other local users.

4. Apply the `.env` change:

   ```sh
   docker compose up -d
   ```

   This starts or recreates only the services whose configuration changed.
   Leave out `--build`: on a stack that `make deploy` or `make update` built,
   it would rebuild the images without their version, so they report
   `0.0.0-dev` (Section 4), and recreate the worker on its new image, which
   bounces every running server.

The browser now reaches the UI over HTTPS at the public hostname, the `Secure`
cookie is stored, and silent refresh works.

**Edge body-size caps and the data-plane URL:** if
`MCD_API_SERVER__PUBLIC_BASE_URL` is overridden to the tunnel's public
hostname (e.g. so a public-facing link is externally reachable), do not let
that also become the URL the Worker uses for hydrate/snapshot transfers.
Cloudflare Tunnel caps request bodies at ~100 MB and rejects larger ones; a
co-located Worker's working-set upload routinely exceeds that (a booted Paper
server alone is ~200+ MB), so every snapshot would 413 and world progression
would be silently lost on every stop. `compose.yaml` pins
`MCD_API_SERVER__DATA_PLANE_BASE_URL` to the internal compose-network address
(`http://api:8000`) independently of `PUBLIC_BASE_URL` for exactly this
reason; any other topology with a co-located Worker behind a body-size-capped
edge must set `server.data_plane_base_url` to an internal address the Worker
can reach directly (CONFIGURATION.md Section 5.1). The cap holds for the
browser's uploads too: a server import or a backup upload larger than it
cannot pass the edge, whatever the API accepts, and must reach the API by a
route the edge does not cap.

**The tunnel publishes every path on `api:8000`.** `cloudflared`
forwards the whole hostname to `api:8000` and path-scopes nothing, so the
loopback publish in `compose.yaml` constrains only *host* reachability — the
tunnel reaches the API over `mcsd-tunnel`, past that bind. Treat
anything you mount on the API's HTTP port as internet-facing. This is why the
Prometheus exposition is not on that port (see the metrics subsection at the end
of this section), and why the OpenAPI schema and docs routes are mounted only
when `MCD_API_DOCS__ENABLED=true` (off by default; CONFIGURATION.md Section
5.10). `/api/healthz` and `/api/readyz` are reachable from the internet
deliberately (SECURITY.md Section 5). To restrict a
path, use a Cloudflare Access policy on the public hostname; the repo ships no
such rule.

#### Reverse proxy + Let's Encrypt (alternative)

For deployments that do not use Cloudflare, a TLS-terminating reverse proxy
(Caddy, nginx, Traefik, etc.) in front of the API's HTTP port also serves the
UI over HTTPS, so the `Secure` cookie is stored. It does not count clients the
way the tunnel does (below). The proxy terminates TLS with a certificate from
Let's Encrypt (or another CA) and forwards to
`http://localhost:${API_HTTP_PORT}`. The default loopback bind
(`API_HTTP_BIND_IP=127.0.0.1`) works when the proxy runs on the same host; set
`API_HTTP_BIND_IP=0.0.0.0` in `.env` if the proxy is on a different host —
which also exposes `api:8000` to every Minecraft container on this host, so
firewall the port to the proxy's address
([`../app/SECURITY.md`](../app/SECURITY.md) Section 6).

**Client addresses: behind such a proxy every user counts as one client.** The
API trusts `X-Forwarded-For` from `cloudflared`'s address alone (the tunnel's
"Client addresses" above). A request through another proxy reaches the API from
the proxy, so the per-IP counters charge every user to the proxy's address
(issue #4533). With the default thresholds
([`../app/CONFIGURATION.md`](../app/CONFIGURATION.md) Sections 7.2 and 7.4),
once anyone fails 20 logins within 300 s, every login is refused with `401` and
`Retry-After: 300`, a correct password included, and the sixth registration
attempt within an hour, from anyone, gets `429`. The `login_attempt` query in
Section 9 ("Upgrading past issue #4533") shows the address the API counted.

The setting that trusts another proxy is `MCD_API_AUTH__PROXY__TRUSTED_PROXIES`
in `.env`, a JSON array of peer addresses (CONFIGURATION.md Section 7.3).
`MCD_API_AUTH__PROXY__TRUST_FORWARDED_HEADERS` is already `true` under Compose.
A value replaces the default list whole, so it must keep the tunnel's address
while the tunnel runs.

The risk is in the address trusted. A proxy on this host reaches the API
through the published port, so it arrives from a Docker bridge gateway. A
bridge's gateway is the peer of every connection through a published port, from
the host or from another container, so a list that covers it honours the header
from all of them (CONFIGURATION.md Section 7.3): any of them can then name the
client address the counters charge, to evade the per-IP throttle or to throttle
someone else's address. `compose.yaml` pins no address for that gateway either;
Docker chooses it. No configuration for a reverse proxy other than the tunnel
is supported as shipped: behind one, the per-IP counters count the proxy, as
above.

#### HTTP-only fallback (LAN / development)

For plain-HTTP deployments (local network, development) where HTTPS is not
available, set:

```sh
MCD_API_AUTH__TOKEN__REFRESH_COOKIE_SECURE=false
MCD_API_AUTH__TOKEN__DOWNLOAD_COOKIE_SECURE=false
API_HTTP_BIND_IP=0.0.0.0
```

`API_HTTP_BIND_IP=0.0.0.0` is required here because there is no tunnel or
same-host reverse proxy — clients on the LAN must reach the API directly. It
also puts `api:8000` back within reach of every Minecraft container on this
host, via the docker bridge gateway ([`../app/SECURITY.md`](../app/SECURITY.md)
Section 6) — so this topology suits a trusted LAN or a development box, not a
deployment whose community can upload plugins.

The two cookie settings drop the `Secure` attribute, so the browser stores each
cookie over HTTP:

- `MCD_API_AUTH__TOKEN__REFRESH_COOKIE_SECURE=false` is for the refresh cookie,
  so silent refresh works.
- `MCD_API_AUTH__TOKEN__DOWNLOAD_COOKIE_SECURE=false` is for the download
  cookie, so an interrupted download can resume after the grant in its URL has
  expired (30 s by default). Without it, that resumed request is refused with a
  401.

**Security caveat:** both cookies are then sent over plaintext, exposing the
refresh token and the download cookies to network observers. Use this only on
trusted networks.

### Prometheus metrics: a separate, unpublished listener

The exposition is served on its own HTTP listener and is **off by default**
(`metrics.enabled`, CONFIGURATION.md Section 5.10). Enabling it binds a second
port that serves `GET /metrics`; the API's HTTP port serves no exposition at
all. The content is aggregates only, but it is operational signal — server and
worker counts, per-route request volume including login success/failure rates,
control-plane liveness (SECURITY.md Section 5).

**Compose (whichever of the three options above you run).** Enable it in `.env`:

```sh
MCD_API_METRICS__ENABLED=true
```

The port is deliberately **not** in the `api` service's `ports:` list, so the
bind happens inside the container's own network namespace and the endpoint
exists only on the api's networks, `mcsd` and `mcsd-tunnel` — not on
`mcsd-servers`, where the Minecraft containers run. Scrape it from a service on `mcsd` (`http://api:9090/metrics`) —
a Prometheus service you add in a `compose.override.yaml`, for example, where a
service with no `networks:` key joins `mcsd`. Add it there rather than to
`compose.yaml`, for the reason the gRPC TLS steps below give. The repo ships no
scraper.

Leave `MCD_API_METRICS__HOST` at its `0.0.0.0` default here. Narrowing it to
loopback makes the endpoint unscrapeable by any sibling container and protects
nothing: inside the container namespace, the missing `ports:` entry is what
confines it. `API_HTTP_BIND_IP` does not apply either — it only interpolates
into that `ports:` list, and there is no metrics entry for it to interpolate
into, so raising it to `0.0.0.0` exposes no second port. The two things not to
do are add a `ports:` entry for it, and map a second Cloudflare public hostname
to it.

**Non-compose runs (bare metal, systemd).** Here `0.0.0.0` genuinely is a
**second network-reachable port**, and a reverse proxy in front of the API's
HTTP port does not cover it: different port, the proxy never sees it. Either
scope the bind or firewall the port:

```sh
# scraper on the same host
MCD_API_METRICS__HOST=127.0.0.1
# or a private interface the scraper can reach (IPv6 literals work too)
MCD_API_METRICS__HOST=10.0.0.5
MCD_API_METRICS__PORT=9090
```

**Port 9090 is also the relay's metrics default** (RELAY.md Section 13). Under
compose they are separate containers (`api:9090`, `relay:9090`) and do not
collide. On a single host running both **natively**, they do: whichever binds
second logs `metrics listener bind failed; continuing without the metrics
endpoint` and serves nothing, while the process itself keeps running. Move one
of them (`MCD_API_METRICS__PORT` / `MCD_RELAY_METRICS_LISTEN`) in that topology.

### gRPC control-plane TLS (cross-host worker)

The in-compose deployment runs the control plane in plaintext on the private
`mcsd` network: `api` sets `MCD_API_CONTROL__TLS__INSECURE=true` and `worker`
sets `MCD_WORKER_API_TLS_INSECURE=true`. This rests on two conditions, both of
which have to keep holding: the gRPC control listener is not published to the
host, and the traffic stays on `mcsd`, whose only members are first-party
services. The Minecraft containers — the one place third-party code runs — are
on `mcsd-servers` and cannot reach `mcsd` at all
([`../app/SECURITY.md`](../app/SECURITY.md) Section 6). Attaching anything that
runs untrusted code to `mcsd`, or moving the MC containers onto it,
invalidates the plaintext posture: the worker credential rides this channel in
the clear.

A **multi-host** worker (a worker on a different machine dialing this API over a
real network) must not use the insecure posture, and the gRPC control plane must
not be exposed off-host while it is plaintext. Reaching a cross-host worker
requires **both** of the following together — never publish the gRPC port
without first putting TLS on the listener:

1. Configure control-plane TLS on the listener **and on every client of it**.
   The API has one control listener, and with a certificate it serves only TLS,
   so the stack's own `worker` and `relay`, which dial it at `api:50051`, need
   the CA as much as the remote worker does. Without it they cannot connect: the
   local worker's servers read `unknown`, and players cannot join through the
   relay. The stack's settings are literals in `compose.yaml`, where `.env` does
   not reach them. Do not edit `compose.yaml`: the deploy preflight that
   `make update` runs refuses a checkout with local changes. Set these entries
   under each service's `environment` in a `compose.override.yaml` beside it
   instead, as for
   [the scheduled-run drain](#an-api-stop-during-a-scheduled-backup).
   `.gitignore` lists that file, so the preflight accepts it. A
   `docker compose up -d` from the repo root, the one `make update` runs
   included, merges it over `compose.yaml`, and an entry in it replaces the
   `compose.yaml` entry of the same name:
   - `api`: set `MCD_API_CONTROL__TLS__INSECURE` to `"false"`, and set
     `MCD_API_CONTROL__TLS__CERT_FILE` and `MCD_API_CONTROL__TLS__KEY_FILE`
     (both are required together).
   - `worker`: set `MCD_WORKER_API_TLS_INSECURE` to `"false"`, and set
     `MCD_WORKER_API_TLS_CA_FILE`, the CA bundle that verifies the API's
     certificate.
   - `relay`, if you run it: set `MCD_RELAY_API_TLS_INSECURE` to `"false"`,
     and set `MCD_RELAY_API_TLS_CA_FILE`, the same bundle.

   On the remote worker, set `MCD_WORKER_API_TLS_CA_FILE` to that bundle too, and
   drop `MCD_WORKER_API_TLS_INSECURE`. Each client checks the certificate against
   the host it dials, so the certificate's subject alternative names must hold
   both `api`, for the stack's own two, and the name or address in the remote
   worker's `MCD_WORKER_API_GRPC_ENDPOINT`.

   A worker verifies its data-plane transfers against its bundle too, in place
   of the system roots. So when `MCD_API_SERVER__DATA_PLANE_BASE_URL` is an
   `https://` URL, every worker's bundle must also hold the CA that issued that
   URL's certificate.
2. Only then publish or route the gRPC port to the remote worker by adding a
   `50051` entry to the `api` service's `ports` in the same
   `compose.override.yaml`, which Compose adds to the ports `compose.yaml`
   publishes (the single-host stack deliberately omits it). With TLS in place
   this exposes an authenticated, encrypted listener rather than the plaintext
   one.

Mount the certificate, key, and CA files into the respective containers with
`volumes:` entries in the same file, and point the variables at the
in-container paths. Mount them at a path of their own: an entry with the same
container path as one in `compose.yaml` replaces it, and the `relay` already
mounts `/etc/mcsd`. The `api` and the `relay` run as uid `10001`, which must be
able to read theirs. Apply the file with `docker compose up -d` from the repo
root: `make update` skips that step when it has nothing to rebuild and the last
deploy passed its healthcheck.

TLS is not the only thing a cross-host worker needs: it also has to be able to
reach the HTTP **data plane**, which is a separate port and a separate setting —
see the next subsection.

### The data-plane URL for a cross-host worker

A cross-host worker **must** be given an `MCD_API_SERVER__DATA_PLANE_BASE_URL`
that the worker itself can reach. On a deployment running the shipped
`compose.yaml` that means **overriding** the variable in `.env`, not merely
setting one: compose already sets it, to the compose-internal `http://api:8000`.
Both ways of getting this wrong — leaving the variable unset, and keeping
compose's default — break this topology silently.

The control plane above is only how the API tells a worker *to* transfer. The
transfer itself is plain HTTP on the API's HTTP port (`/api/data-plane/...`): the
worker pulls the working set and the resolved JAR on hydrate (`GET`) and pushes
it back on snapshot (`POST`). The API advertises where to do that in each
trigger, and the address it advertises is `server.data_plane_base_url` — falling
back to `server.public_base_url` when that is unset (CONFIGURATION.md Section
5.1). Neither of the two values that work on a single host works here:

- `compose.yaml` pins the variable to `http://api:8000`, which resolves only on
  the `mcsd` network. A worker on another machine cannot resolve it at all.
- The fallback hands the worker `PUBLIC_BASE_URL`. If that is a Cloudflare
  Tunnel hostname, every snapshot larger than the tunnel's ~100 MB body cap is
  rejected (a booted Paper server alone is ~200+ MB), so world
  progression is lost on every stop. Registration still succeeds and the control
  plane still looks healthy; the failure appears at the first snapshot of a
  non-trivial server, on the worker's host, with nothing pointing back at the
  unset variable.

Set it to an address the worker can reach that is **not** behind a body-size-capped
edge — the API host's LAN/VPN address, not the tunnel hostname:

```sh
# in .env on the API host. The port is API_HTTP_PORT's value, written out:
# Compose expands a ${VAR} in .env only from the shell environment and the
# lines above it, and .env.example sets API_HTTP_PORT further down.
MCD_API_SERVER__DATA_PLANE_BASE_URL=http://10.0.0.5:8000
# the HTTP port is published to loopback by default; a remote worker needs it on
# an interface it can reach (Section 3). This also makes api:8000 reachable from
# every Minecraft container on the API host -- firewall it to the worker's
# address (docs/app/SECURITY.md Section 6)
API_HTTP_BIND_IP=10.0.0.5
```

The API warns at startup when `server.data_plane_base_url` is unset while
`server.public_base_url` is set, naming the URL workers will be handed. If your
public URL genuinely is directly reachable by workers, set
`data_plane_base_url` to that same value to record the intent and silence the
warning. Deployments using the shipped `compose.yaml` never see it — compose
always sets the variable.

Which leaves the case this subsection opens with — compose's default kept, a
worker added on a second host — with **no boot-time signal at all**: the
variable is set, so the warning has nothing to fire on, and at startup the API
cannot know that a worker on another host is going to register. The first
signal is the first failed hydrate or snapshot, and it names
the URL the worker was handed, so the misconfiguration is read off that failure
rather than inferred. Both sides log it — the worker's `command failed` WARN on
the worker host (with the true `kind`, `HydrateTrigger` / `SnapshotTrigger`),
and the API's `command ... failed for server <id>` on the API host (where a
hydrate inside a start is labelled `StartServer`):

```text
instancemanager: hydrate: datatransfer: hydrate request: Get
"http://api:8000/api/data-plane/communities/.../working-set":
dial tcp: lookup api on 127.0.0.11:53: no such host
```

That message is a single line, wrapped above to fit. Reading `http://api:8000`
back out of a transfer failure means exactly this misconfiguration: the worker
was handed compose's internal default. Set `MCD_API_SERVER__DATA_PLANE_BASE_URL`
in `.env` on the **API** host — nothing changes on the worker.

**Protect this port like the control plane — the bearer token on it *is* the
control credential.** Data-plane requests carry the shared worker credential as
an `Authorization: Bearer` header, and the working set is the server's world
data; over a real network both are in the clear on plain HTTP. That bearer token
is `MCD_API_CONTROL__WORKER_CREDENTIAL` — the same secret the gRPC control plane
authenticates with — so leaking it off this port is not scoped to world data: it
compromises the control channel the TLS subsection above protects. The
control-plane TLS does not cover this port — different port, different protocol.
Put the data plane on a private network (VPN/WireGuard, or a private interface)
or terminate TLS in front of it and point
`MCD_API_SERVER__DATA_PLANE_BASE_URL` at the `https://` address, keeping in mind
that whatever terminates it must not impose a body-size cap. The worker follows
no redirect on the data plane, so that address must reach the API without one:
a redirect on the way, such as from `http://` to `https://`, fails every
transfer. It must also stream
request bodies to the API as they arrive, not buffer a whole upload before
forwarding it, and drop the request to the API when the worker's ends. nginx
buffers request bodies by default, so its `location` for the data plane needs
`proxy_request_buffering off;`. Before a start hydrates a worker, the API waits
for the snapshot uploads it has in flight from that worker, and an upload a
proxy still holds back is one it cannot see (CONTROL_PLANE.md Section 5). Note
also that the
`API_HTTP_BIND_IP` set above is not route-scoped: it publishes the **entire**
HTTP surface on that interface, not only the data-plane routes (one bind serves
the whole REST API, `compose.yaml`), so the non-loopback-bind caveats elsewhere
in this section apply here in full.

### The relay tunnel port for a cross-host worker

A cross-host worker on a **relay-enabled** deployment needs one more thing: the
relay's Worker dial-back port, `25665`, published on an address it can reach.
`compose.yaml` publishes it on `127.0.0.1` by default —
`${RELAY_CONTROL_BIND_IP:-127.0.0.1}:25665:25665` — because the in-compose
worker does not use the host port at all. It dials whatever
`MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT` advertises, and on a single host that is
`relay:25665`, the relay's address on the `mcsd` network. The loopback default
is what keeps the dial-back port out of reach of the Minecraft containers, which
otherwise reach every interface-published port through the bridge gateway
([`../app/SECURITY.md`](../app/SECURITY.md) Section 6).

For a worker on another host, set **both** — the bind and the advertised
endpoint — to the same reachable address on the relay host:

```sh
# in .env on the relay/API host
RELAY_CONTROL_BIND_IP=10.0.0.5
MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT=10.0.0.5:25665
```

Setting only the endpoint leaves the port on loopback and the remote worker's
dial is refused; setting only the bind leaves the worker still dialling
`relay:25665`, which does not resolve off the `mcsd` network. The tunnel
certificate's SAN must match the hostname part of the endpoint you advertise —
regenerate it when you change that value (see the relay TLS material
subsection in [Section 12](#12-relay-game-ingress)); for a raw-IP
endpoint the SAN has to be an IP SAN.

This is a real interface, not a private one: `25665` carries the TLS tunnel the
worker dials, so unlike the gRPC control plane above it is safe to expose on a
network the worker can reach. It is still an inbound listener on the relay host
— firewall it to the worker's address rather than to the whole network.

## 9. Upgrade

Back up first, with the backup block of Section 10, and note down the run
directory its `backup complete` line names. Keep that run for as long as you
might roll back: a rollback across a migration restores the database, the
store and the scratch dir from it ("Rolling back a release" below).
[`RELEASING.md`](RELEASING.md) Section 4.5 takes the same backup before a
release deploy.

Pull the new revision and rebuild; `migrate` re-runs `alembic upgrade head`
before the new `api` starts, so the schema is brought current automatically:

### Deploy-order rule: API before (or with) worker when new CommandErrorCodes are added

`compose.yaml` brings `api` up before `worker`, so the default `docker compose
up -d --build` already applies the correct order. However, if you update
containers individually, always update `api` first (or together with `worker`).
An API at the older revision receiving a `CommandErrorCode` it does not
recognise falls back to `INTERNAL` and its compensation logic may orphan a live
instance — for example, an API with no `BUSY` handling treats `BUSY` as
`INTERNAL` and unassigns the server, stranding the running instance. Updating
`api` first (or atomically via `docker compose up`) ensures the API's handler
for any new code is in place before the worker starts emitting it.

```sh
./scripts/deploy_preflight.sh && git pull --ff-only origin main && docker compose up -d --build
```

> **Upgrading a Worker past issue #3349: stop its servers first.** From that
> version on, the Worker believes a working set's generation marker only when
> it signed it, and every marker written before is a bare number. The first boot
> creates the signing key (`<worker.scratch_dir>/.generation-key`), reads every
> existing marker as generation 0 with one `WARN` per server, and each server's
> next start hydrates from the store.
>
> - **Running servers lose play.** The Worker restart stops every server it
>   runs, and none of them comes back on its own working set. Each is hydrated
>   from its last published snapshot and loses what it wrote since: up to one
>   snapshot interval (`snapshot.default_interval_seconds`, 3600 s by default).
>   The replaced working set is parked at `.displaced-<id>` only while that slot
>   is free, and the server's next successful snapshot reclaims it.
> - **Running servers are down for about 11 minutes.** None of them is held at
>   the store's generation any more, so each is re-dispatched only after
>   `reconciler.grace_seconds` (660 s by default), not after the 90 s
>   `reconciler.held_start_grace_seconds` a held server gets.
> - **To avoid both**, stop every server on the Worker before upgrading it: a
>   stop publishes the server's final snapshot, so nothing unpublished is held.
>   That holds only when the final snapshot publishes:
>   - One the Worker refuses `BUSY` or `UNAVAILABLE` keeps the server assigned
>     to the Worker, with `final_snapshot_refusal` set, so nothing hydrates over
>     its working set until the server is released. The upgrade's Worker
>     restart is a drop of that Worker. Back within `reconciler.grace_seconds`,
>     it gets the snapshot retried: it reads the set's marker as generation 0,
>     so the retry declares no base generation, and the publish-time generation
>     guard has none to compare. Past the grace, the server is released without
>     the snapshot, and its next start hydrates from the store, losing what the
>     snapshot owed. A `stop` of that server while the Worker is down releases
>     nothing: it answers `503 worker_unavailable` and the server stays held
>     (issue #4111). See
>     [`../app/CONFIGURATION.md`](../app/CONFIGURATION.md) Section 5.6.
>   - One that fails any other way, such as the region check's
>     `TRANSFER_FAILED`, releases the server and keeps the working set, and the
>     upgrade then hydrates over it. The server's page shows that failure
>     (`final_snapshot_failure`).
>
>   So before upgrading, check that no stopped server is still assigned to the
>   Worker, and that no `<id>` directory is left in `worker.scratch_dir`. Or
>   take an on-demand backup of each running server just before; for a running
>   server it publishes a quiesced snapshot first.
> - **A rollback costs the same again.** A Worker from before #3349 reads a
>   signed marker as no generation, so stop the servers before rolling back
>   too.
>
> See [`../app/STORAGE.md`](../app/STORAGE.md) Section 8 ("Upgrading") and
> Section 4.6.

> **The first update with the container log bound (issue #4150) recreates
> every service.** The bound is a `logging:` setting that `compose.yaml` adds to
> every service, so it changes each service's configuration. Besides the
> services the update rebuilds, its `docker compose up -d` also recreates `db`
> and, when their profiles are enabled, `seaweedfs` and `cloudflared`.
> See Section 4, "Container log rotation", under "Existing deployments".

> **Upgrading past issue #4005: upgrade the API and the Worker together.** From
> that version on, the API serves a hydrate only to the Worker the server is
> assigned to, which names itself in the `X-Worker-Id` header. A Worker from
> before it sends no such header, and the new API answers its hydrate `422`, so
> that Worker cannot start a server that needs a hydrate: the start fails with
> `TRANSFER_FAILED`. A start sent from the Web UI is then reverted and must be
> sent again; one the reconciler re-dispatches is retried on a later tick. An
> older API ignores the header, so a Worker may be upgraded before the API.
> `docker compose up -d --build` and `make update` rebuild both, the API first,
> so only a start that hydrates between the two restarts fails. See
> [`../app/STORAGE.md`](../app/STORAGE.md) Section 8.

> **Upgrading past issues #4499 and #4500: recreate the `seaweedfs`
> container.** From that version on, `compose.yaml` starts SeaweedFS with
> `-s3.allowBackslashInKey`, and a container keeps the command it was created
> with. `docker compose up -d --build` and `make update` recreate it, because
> its configuration changed; a `docker compose restart seaweedfs` does not. To
> confirm the running store has the flag, read the argv of its `weed`
> process, which must include `-s3.allowBackslashInKey`:
>
> ```sh
> docker compose exec seaweedfs sh -c 'tr "\0" " " < /proc/1/cmdline; echo'
> ```
>
> The flag rewrites no key stored before it, and repairs nothing the old
> rewrite changed. See Section 5, "A backslash in an object key".

> **Upgrading past issue #4533: a new network, checked before the update.**
> `compose.yaml` adds the network `mcsd-tunnel` (`10.61.47.0/29`), moves
> `cloudflared` onto it alone at `10.61.47.2`, attaches the `api` to it, and
> has the API trust `X-Forwarded-For` from that one address (Section 8,
> "Cloudflare Tunnel").
>
> - **What the update does, inferred from the Compose source and
>   `docker compose config --hash`, not run.** `docker compose up -d` creates
>   `mcsd-tunnel`. Of the services' configurations only `api`'s and
>   `cloudflared`'s change, and `mcsd` and `mcsd-servers` are unchanged, so no
>   other service is recreated for this change and no `down` is needed.
>   `make update` rebuilds `api`, `relay` and `worker` on any change to
>   `compose.yaml`, so it recreates the `worker`, and the `relay` when its
>   profile is on, as on every such update; the worker restart bounces running
>   servers. The tunnel reconnects.
> - **Before the update, check that the range is free.** The network is created
>   even without the `tunnel` profile. Nothing these print may contain
>   `10.61.47.0/29` or lie inside it:
>
>   ```sh
>   docker network inspect $(docker network ls -q) --format '{{.Name}} {{range .IPAM.Config}}{{.Subnet}} {{end}}'
>   ip -4 route
>   ```
>
>   On an overlap, `up -d` fails at network creation, before any container is
>   touched. Set `MCSD_TUNNEL_SUBNET_PREFIX` in `.env` and run it again. A
>   second stack on the same host must set its own.
> - **A `MCD_API_AUTH__PROXY__TRUSTED_PROXIES` line in `.env` replaces the
>   default.** One that lists the `mcsd` subnet no longer matches
>   `cloudflared`, and every client is one address again, with no error. Remove
>   the line, or add the tunnel address to it.
> - **`cloudflared` reaches only the api.** A public hostname in the Cloudflare
>   dashboard that targets another service stops working. The documented setup
>   has one target, `http://api:8000`.
> - **After the update, confirm the address and what the API counts.** That
>   the edge's header carries the client is inferred, not yet observed:
>
>   ```sh
>   docker inspect "$(docker compose ps -q cloudflared)" \
>     --format '{{range $n, $e := .NetworkSettings.Networks}}{{$n}} {{$e.IPAddress}}{{println}}{{end}}'
>   # expect: mcsd-tunnel 10.61.47.2
>   # then fail one login through the public hostname, and:
>   docker compose exec db psql -U mcsd -d mcsd \
>     -c 'select ip, created_at from login_attempt order by id desc limit 3'
>   # expect: your own public address, not 10.61.47.2
>   ```

> **Upgrading past issue #6314: type a resource-pack prompt typed as JSON
> before issue #5747 again, as plain text.** Before issue #5747 an assign
> wrote the prompt to `server.properties` as typed, and until issue #6314 a
> start kept that line. From that version every start or restart of a server
> with an assigned port writes the prompt from the assignment, as a JSON
> string, the form the server parses. A prompt typed as plain text, which
> players did not see, then shows as typed and needs no step. A prompt typed as
> JSON, such as `{"text":"Hello"}`, then shows players the JSON itself. Type it
> again as plain text: stop the server, open its Settings tab, and under
> **Resource pack** press **Change**, type the prompt as plain text, then press
> **Assign**. The dialog opens with the current pack and prompt.

> **Upgrading past issue #5855: a server restored before the update.** Before
> that version a restore brought back the backup's `server.properties` but left
> the overrides in the Settings tab as they were before the restore. The upgrade
> changes neither. The next save that changes an override writes all of them
> over the restored file, and an old `level-name` among them makes the server
> open another world. This goes for every restore on the older version, one that
> ended normally too.
>
> Before you change an override of such a server, compare the overrides in
> Settings with `server.properties` in the Files tab. If they differ, keep the
> restored values this way:
>
> 1. Stop the server.
> 2. If the file holds a broken JSON line (the next note), correct it in the
>    Files tab.
> 3. Take a backup, and restore that backup. Each override then takes the file's
>    value, and one that the file does not set is dropped.
>
> A correction in the Files tab alone lasts only until the next change to an
> override.

> **Upgrading past issue #5845: write a JSON override again.** Before that
> version a JSON object typed as an override in the Settings tab, such as
> `generator-settings`, was written to `server.properties` in a form that is not
> JSON: `{'features': True}` for `{"features": true}`. Vanilla does not start
> with such a `generator-settings` line. The upgrade does not rewrite the line,
> and neither does a start or a save that changes no override, although Settings
> now shows the value as valid JSON. If the server was restored before the
> update, follow the note above first. Otherwise, stop the server, then change
> any override in its Settings tab and save, which writes them all, or correct
> the line in the Files tab.
>
> A backup taken before the line was fixed, and an export made before then,
> still hold the old line:
>
> - **After restoring such a backup,** the old form is in the file and in
>   Settings, since the overrides follow the restored file. Changing another
>   override does not fix it. Stop the server, type the value as JSON in
>   Settings, and save; if Settings does not list the override, add it. Copy the
>   JSON from Settings before the restore, or make it from the old form: double
>   quotes for the single ones, `true` and `false` for `True` and `False`. A
>   correction in the Files tab alone lasts only until the next change to an
>   override.
> - **After importing such an export,** Settings shows valid JSON and only the
>   file holds the old line. Fix it as above, by changing any override and
>   saving or in the Files tab.

> **Upgrading past issues #5811, #5812 and #5834: a restore, import, modpack
> creation or plugin change that was cut off.** An API stopped in the middle of
> one, by the update's own restart too, can leave a server whose Plugins (Mods)
> tab and whose `mods/` (`plugins/` on Paper) folder disagree. This version
> finishes a restore or a plugin change, and marks an import or a modpack
> creation as incomplete, only when it began the work itself. Nothing marks a
> server that an earlier version left so.
>
> - **Before the update, let any running restore, import, modpack creation or
>   plugin change end.**
> - **After it, compare the two on a server that you suspect.** A client-only
>   mod is listed and has no file there, which is as it should be. If they
>   disagree otherwise, stop the server, take a backup, and restore that backup:
>   the list then matches the files. A plugin update that was cut off can leave
>   the old version beside the new one; uninstall it from the tab then.
> - **If the server also has a broken JSON override (the note above), correct
>   its line in the Files tab before that backup.** Do not save an override in
>   Settings first: after a restore on the older version, cut off or not, the
>   save writes the values from before the restore over the restored file (the
>   note on issue #5855 above).
> - **After a cut-off import or modpack creation, start again if you still have
>   the archive or the pack:** delete the server, and import or create it again.
>   The backup and restore cannot bring back its client-only mods, whose jars
>   are not in the folder.

> **Upgrading past issue #5896: check the addresses and credentials in `.env`
> before the update.** From that version the API, the Worker and the relay
> refuse to start on one that cannot work. Before, they started and a feature
> failed later. Three shapes that can work today are refused too: a base URL
> with a path, behind a proxy that strips it; a hostname with non-ASCII letters;
> and a gRPC endpoint with no port, which meant port 443, or with a gRPC scheme
> such as `dns:///`.
>
> | Setting in `.env` | Refused | Write it as |
> |---|---|---|
> | `MCD_API_SERVER__PUBLIC_BASE_URL`, `MCD_API_SERVER__DATA_PLANE_BASE_URL` | no `http://` or `https://`; a path, such as `https://example.com/mc`; a user name, a query or a port outside 1 to 65535 | `https://mc.example.com` or `http://10.0.0.5:8000`: the scheme, the host and, if needed, the port. Serve the API at the root of a hostname, not under a path |
> | `MCD_API_RELAY__BASE_DOMAIN` | a scheme, a port, or the `*.` of the DNS record | `mc.example.com` |
> | `MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT` | no port, no host, a scheme, or a port outside 1 to 65535 | `relay:25665` or `relay.example.com:25665` |
> | `MCD_API_CONTROL__WORKER_CREDENTIAL`, `MCD_API_RELAY__CREDENTIAL` | any character that is not printable ASCII | a new secret from `openssl rand -base64 48` |
>
> A Worker or a relay with an environment of its own, as on another host, has two
> more: `MCD_WORKER_API_GRPC_ENDPOINT` and `MCD_RELAY_API_GRPC_ENDPOINT` follow
> the rule of the tunnel endpoint (`api.example.com:50051`, or
> `api.example.com:443` for one that had no port), and its
> `API_CREDENTIAL` must be the API's value. In every hostname, write non-ASCII
> letters in the `xn--` form. A trailing slash on a base URL, and a dot before or
> after the base domain, need no edit: the API drops them.
>
> If a service does not start after the update, its log names the setting by its
> key and says what shape it takes, for example `invalid configuration:
> server.public_base_url: Value error, must be an origin, http(s)://host[:port]
> with no path`. The key `server.public_base_url` is
> `MCD_API_SERVER__PUBLIC_BASE_URL` in `.env`. Correct it there, and run the same
> `make update` again.

> **Upgrading past issue #5927 with the object backend: the store deletes its old
> metadata log.** An hour after the update restarts the store, it deletes every day
> of the log that began more than 7 days ago, for an old store months of it at
> once, and then does so every hour (Section 5, "Steady-state prevention"). The
> stack does not read those days. If a job of your own does, such as a `weed
> filer.sync` or `weed filer.backup` from this store that is more than 6 days
> behind, let it catch up before the update. To see how much log there is, before
> and after:
>
> ```sh
> echo 'fs.du /topics/.system/log' |
>   docker compose exec -T seaweedfs weed shell
> ```
>
> The disk space comes back when the automatic vacuum next runs, not at the
> deletion.

**Automated path:** `make update` (`scripts/update.sh`) resolves the ref to
deploy, refuses it when it would roll the stack back ("Rolling back a release"
below), runs the preflight against it, moves the checkout there, detects which
components changed since the last deploy (via `.last-deploy-sha`), rebuilds only
what changed (api before worker — worker restart bounces running MC servers),
starts the stack, stamps the started revision, and runs a post-deploy
`/api/healthz` check. Use `FORCE=1` to rebuild all components unconditionally.
Once the checkout has moved, the run carries on in the `scripts/update.sh` it
checked out, so a merge that changes a step after the checkout takes effect on
the first `make update` after it. The steps up to the checkout, the fetch, the
rollback guard and the preflight, have run from the revision it moved away
from, so a change to them takes effect on the next run. `make deploy` carries
on the same way in `scripts/deploy.sh`, whose `.env` setup also comes before
the checkout.

**Deploying a release:** `make update` follows `main`. `make update REF=vX.Y.Z`
(or `REF=vX.Y.Z-rc.N`, and `make deploy REF=...` alike) deploys that release
tag instead, with the tag itself as the version the builds stamp. `make update`
rebuilds every component from the tag unless the stack already runs that
release: its commit stamped and its tag in `.last-deploy-version` ("The three
deploy records" below). `make deploy` has no change detection: it always
rebuilds all three, so the worker restart bounces running MC servers on every
run. A stack built from `main` on the tag's commit is still rebuilt once by
`make update`, so the worker restart bounces running MC servers then. A repeat
`make update REF=<the same tag>` builds nothing, as a repeat on `main` does; after
a failed healthcheck it re-starts and re-checks the stack, and the failure
message names that command. `scripts/deploy_ref.sh`
fetches `main` and the tags from origin and resolves `REF` to one commit: the
rollback guard and the preflight check that commit, and `git checkout -B main
<commit>` moves the checkout to it, which stays on branch `main`. Before
anything is built it refuses a `REF` that is neither `main` nor a release tag on
origin, and a local `main` with commits origin/main lacks. A tag only the
checkout has, cut there and not pushed or deleted on origin since, counts as not
on origin.

A release tag that origin/main's history does not contain, a hotfix
([`RELEASING.md`](RELEASING.md) Section 5), is deployed on a detached HEAD at
the tag instead, and `main` stays where it was. The post-checkout hook's
override (`MCSD_ALLOW_PRIMARY_BRANCH=1`) is set for that one checkout, so the
hook prints its notice and leaves the checkout there. The next preflight accepts
a detached HEAD at the commit `.last-deploy-sha` names. After a hotfix deploy
that failed before it stamped, it also accepts one at the hotfix commit the next
deploy resolves `REF` to, so the re-run the failure message names goes ahead. It
refuses a detached HEAD anywhere else. From the stamped hotfix, a deploy of
`main`, or of a tag on its history, puts the checkout back on `main`. To give up
a hotfix deploy that failed before it stamped and deploy something else, run
`git checkout main` first.

Every `make update` and `make deploy`, with or without `REF`, starts with that
fetch. Where `timeout` (coreutils) is installed, it is cut off after 120 s, and
the deploy is refused then, so a stalled network or proxy cannot hang it;
without `timeout` it has no limit. It takes a tag re-pointed on origin over the
local one (`git fetch --tags --force`), so the bad tag that
[`RELEASING.md`](RELEASING.md) Section 4.3 deletes and pushes again does not
fail every later fetch.

### Rolling back a release

`make update` and `make deploy` refuse a target that would roll the stack back
from the deployed revision, the commit `.last-deploy-sha` names. They refuse it
after the fetch, before the preflight and any build:

- a target that revision descends from, such as `REF=v0.1.0` over a stack built
  from `v0.2.0`;
- a target that lacks a migration file of `api/migrations/versions/` that
  revision has, whatever lies between them, such as a hotfix of an earlier
  release over a stack built from a `main` that has added a migration since
  that release. The refusal lists the files.

A hotfix over a stack built from a `main` that has added no migration since the
release is not refused, and it undoes every change `main` made since.

`scripts/pg_major_upgrade.sh` runs the same guard against the revision it
upgrades for, before it stops a service or touches the volume, so it refuses
the same targets ("Caveat — PostgreSQL major upgrades" below).
`MCSD_ALLOW_ROLLBACK=1` lets it go ahead, and the `make update` after it needs
the override too.

Migrations are forward-only. `migrate` runs `alembic upgrade head`, which fails
in an image that lacks a revision the database has applied (`Can't locate
revision identified by ...`), so the API stays down. A rollback across a
migration therefore stops the API and the Worker, restores the database, the
store and the scratch dir, all from the backup run taken before the upgrade
(Section 10), and then deploys the older release past the guard instead of
starting them again:

```sh
MCSD_ALLOW_ROLLBACK=1 make update REF=<older tag>
```

With no migration between the two, the override alone deploys the older
release. With no usable stamp the guard has nothing to compare with, and lets
the deploy through.

### An API stop during a scheduled backup

A redeploy stops the `api` container, and a scheduled backup may be running in
it. Two settings decide what happens to it: `schedule.shutdown_drain_seconds`
(default `0`) and the `api` service's `stop_grace_period`. The bundled
`compose.yaml` sets no grace for the `api` service (issue #2934), so Docker
kills it 10 s after the stop. The stop goes through these steps, in this order
(issue #4109):

1. Docker sends `SIGTERM`. uvicorn stops accepting connections and waits for
   the HTTP requests still open to end. It has no limit of its own: `serve.py`
   sets no shutdown timeout. Meanwhile the API is up but unreachable (the Web UI,
   the health check, the data plane), and the scheduler still takes ticks.
2. The lifespan shutdown stops the scheduler taking ticks and waits up to
   `schedule.shutdown_drain_seconds` for the scheduled runs in flight, those
   waiting for a slot included. With the default of `0` it
   does not wait. A backup that ends in time is recorded as usual. One INFO line
   marks the start of the drain and one its end.
3. The runs still going when the drain runs out are cancelled, with one WARNING
   line. A backup cancelled before its row's COMMIT leaves no row, and spends up
   to 5 s deleting the archive it wrote; its occurrence runs again on the next
   boot. A backup that had already failed for another reason and was deleting
   its archive stops that delete, and leaves the archive to the row-less
   archive reclaim. The details are in
   [`../app/CONFIGURATION.md`](../app/CONFIGURATION.md) Section 5.14.
4. The rest of the teardown runs: the other background tasks, the gRPC server,
   the engine. It normally takes milliseconds; its bounds are below.

Docker kills the process when the grace runs out, and a kill runs no cleanup. A
backup killed mid-run leaves no row, since its archive is written before its
row, but it can leave an archive with no row, which the row-less archive
reclaim deletes after its grace ([`../app/STORAGE.md`](../app/STORAGE.md)
Section 4.3). With the defaults, the teardown fits in the 10 s, unless the HTTP
requests of step 1 use them up first: the cancel's 5 s cleanup and the wait for
the Worker sessions' teardowns, which normally takes milliseconds and is
bounded at 1 s plus 2 s (#3555, #4185), add up to 8 s
([`../app/CONFIGURATION.md`](../app/CONFIGURATION.md) Section 5.14, "The
shutdown budget"). A cancel that lands during a backup's archive write is
outside them: the store finishes or abandons that write itself (#4186). A test
in the api suite runs the sessions' wait at its bounds and fails if, after the
default drain and the 5 s cleanup, it leaves less than 1 s of the api's grace.

**To let a scheduled run finish on a stop**, set both on the `api` service, for
example in a `compose.override.yaml` beside `compose.yaml`, which `docker
compose` merges. `.gitignore` lists that file, so the clean-tree check of
`scripts/deploy_preflight.sh` (run by `make deploy` and `make update`) does not
refuse a checkout that has one:

```yaml
services:
  api:
    stop_grace_period: 360s
    environment:
      MCD_API_SCHEDULE__SHUTDOWN_DRAIN_SECONDS: "300"
```

The drain goes under `environment:` because `compose.yaml` forwards only the
`MCD_API_*` names it lists, and this is not one of them: set in `.env` alone, it
does not reach the container. The grace must exceed the drain, the 5 s cleanup
and the teardown, and leave room for the HTTP wait of step 1. It is a ceiling,
not a wait: a stop with nothing in flight still exits at once. The cost is that
step 1 can now hold the API up but unreachable for up to the grace, instead of
10 s. Decide #4185 kept the bundled default: no grace, and a drain of `0`.

A drain longer than the grace less 5 s is worse than none: Docker kills the API
mid-drain, and the cleanup of step 3 never runs.

A backup of a running server starts with a snapshot, which the Worker uploads to
the API's data-plane URL, served by the same HTTP listener. Step 1 closes that
listener, so a snapshot upload that has not begun by then cannot reach the API,
and that backup fails or is cancelled at the end of the drain. A backup of a
server at rest needs no upload, and only the database and the store.

### The three deploy records

`make deploy` and `make update` write three gitignored files in the repo root.
They record **different facts**, and conflating them makes change detection
diff from a revision that has stopped running:

| File | Means | Written |
|---|---|---|
| `.last-deploy-sha` | the revision the running stack was **built and started from** | as soon as `docker compose up -d` succeeds — *before* the healthcheck |
| `.last-deploy-health` | whether that revision then answered `/api/healthz` with `ok: true` (its database reachable too) — `ok` or `failed` | after the healthcheck resolves |
| `.last-deploy-version` | the release tag every image of that stack was built from, each with `VERSION=<tag>` | with the stamp, by a deploy with `REF=<tag>`; a deploy of `main` removes it |

The version record names a release only. A deploy of `main` removes it rather
than let a release deploy take that stack for the release: `make update` of
`main` rebuilds only what changed, so its images can come from several
commits, and `make deploy` of `main` builds all three with `git describe`, not
the tag.

`make status` prints what the records say, above its live `API healthcheck`
line:

```text
Deployed: v0.1.0 (592494b), post-deploy healthcheck ok
Deployed: main at v0.1.0-3-g1a2b3c4 (1a2b3c4), post-deploy healthcheck ok
Deployed: unknown (no usable .last-deploy-sha)
```

The first line is a release deploy, a hotfix's included: the tag
`.last-deploy-version` holds. The second is a deploy of `main`, which records
no tag: `main at` the stamped commit's `git describe --tags --always`. A stack
built from `main` on a tagged commit reads `main at v0.1.0`, and `make update
REF=v0.1.0` still rebuilds it. The verdict is the one the deploy recorded, `not
recorded` when `.last-deploy-health` is absent. The third is a stamp that is
absent, empty, or names a commit this checkout does not have. The line comes
from the stamp, never `HEAD`: the checkout moves before the build, and a build
that fails leaves the stack on the stamped revision.

The stamp is written before the healthcheck deliberately: once compose has
recreated the containers they are running the new revision whether or not the
API answers in time, and that is the base the next run has to compute "what
changed" from. A stamp written only on the verified path would lag the
containers, and the next `make update` would diff from the wrong base and
could skip rebuilding a component that had genuinely changed.

What the records drive on the next `make update`:

- **Stamp at `HEAD`, health `ok`** — nothing to do; exits without touching the
  stack.
- **Stamp at `HEAD`, health `failed` or absent** — the stack was started from
  `HEAD` but never confirmed healthy. Nothing is rebuilt (the tree has not
  moved, so no MC servers bounce); the stack is re-started and re-checked. Fix
  whatever the API was failing on, then re-run the command the failure message
  names: `make update`, or `make update REF=<tag>` after a release.
- **Stamp behind `HEAD`, on `main`** — normal selective rebuild of everything
  that changed between the two.
- **`REF=<tag>`, with the stamp not at the tag's commit or the version record
  not naming the tag** — the release is rebuilt whole: every component, the
  builds stamping the tag as their version. With the stamp at the tag's commit
  and the tag recorded, the two rows for a stamp at `HEAD` apply.
- **Stamp absent, empty, or naming a commit this checkout does not have** —
  the running revision is **unknown**. There is no base to diff from, so the
  run prints a warning to stderr and rebuilds **all** components. A deployment
  ever brought up with the plain `docker compose up -d --build` of Section 4
  has no stamp and lands here; so does one whose `docker compose up -d` failed
  part-way, because a stack that is half-recreated is not honestly described by
  either revision and all three records are cleared rather than left claiming
  one.

A failed build (before `docker compose up`) changes none of the records: no
container was replaced, so the existing stamp still describes what is running.
Nor does it change the images Compose starts: each component is built under a
tag of the run's own, and the `:dev` tags move to the new images only once
every build has succeeded, so the next run starts no image the failed one
built.

The stamp also decides two checks of `make update` and `make deploy` before
anything is built: the rollback guard compares the target with it ("Rolling
back a release" above), and the preflight accepts a detached HEAD at it, the
checkout a hotfix deploy leaves ("Deploying a release" above).

> **Caveat — the default storage backend is `object` (SeaweedFS); an fs
> deployment must pin it.** The `api` service resolves
> `MCD_API_STORAGE__BACKEND` to `object` **unless your `.env` pins it to
> `fs`**. An fs deployment whose `.env` does not carry that pin and simply
> `git pull`s and rebuilds starts the API against an **empty** SeaweedFS store —
> its servers, snapshots, and backups live in the `api-storage` (fs) volume and
> do **not** move across automatically (Section 5 "data cutover" caveat). To
> keep the fs data, pin the backend and drop the SeaweedFS service **before**
> rebuilding (Section 5 "Opting back to the fs backend"). Pin the backend:
>
> ```sh
> echo 'MCD_API_STORAGE__BACKEND=fs' >> .env
> ```
>
> and, if `.env` has a `COMPOSE_PROFILES` line that lists `object`, remove
> `object` from it and keep any other profile it lists.
>
> To deliberately adopt the object backend on an existing fs deployment, treat
> it as a cutover: back up both volumes first, then expect an empty store until
> servers are re-hydrated/re-created (Section 5).

> **Caveat — the `seaweedfs` service is profile-gated.** The service is
> behind the `object` compose profile, which `.env.example` activates with
> `COMPOSE_PROFILES=object`. An **object** deployment whose `.env` has no
> `COMPOSE_PROFILES` line (one not derived from `.env.example`) does **not**
> start `seaweedfs` on `docker compose up` (an unset `COMPOSE_PROFILES` selects
> no profiles); the api boots and serves but all storage operations (snapshot,
> backup, file reads/writes) error at runtime because the S3 client cannot reach
> the object store. Add the line once before rebuilding:
>
> ```sh
> echo 'COMPOSE_PROFILES=object' >> .env
> ```
>
> (fs deployments remove `object` from it instead — see the caveat box
> above.)

> **Caveat — the store owner marker.** The API records which database owns its
> store in `mcsd-owner.json`, at the bucket root or the fs root, and runs its
> GCs and storage sweeps only on a store whose marker names its database
> ([`../app/STORAGE.md`](../app/STORAGE.md) Section 4.3). At the first start
> after the upgrade that introduced it, the API writes the marker itself when
> the store is empty, or when the communities and resource packs it samples from
> the store are rows of its database. A store holding only JARs and plugin
> blobs is claimed if the database has a server or a resource pack. That covers
> an existing deployment. Any other store is left unclaimed: the API logs an
> ERROR that names the store and reclaims nothing. It serves as usual, except
> that every server delete, and the restore of a backup whose archive is
> missing, answer 503 `storage_unavailable`
> ([`../app/STORAGE.md`](../app/STORAGE.md) Section 7.3). A store
> that still holds a deleted community's objects is one case. If this database
> does own that store, claim it once and restart the API:
>
> ```sh
> docker compose exec api python -m mc_server_dashboard_api.store_claim_cli
> docker compose restart api
> ```
>
> The command exits 0 when it claimed the store, 1 when it refused because a
> marker already exists, and 2 when the database or the store failed. It
> deletes nothing, but once the store is claimed the GCs reclaim every object no
> row of this database names, so never run it against a store another
> deployment uses.

> **Caveat — the object store now stops at 5% free, not 1%.** The update that
> brings `-volume.minFreeSpace=5` (issue #4149) recreates `seaweedfs` with it.
> If less than 5% of the filesystem that holds the `seaweedfs-data` volume is
> free, every volume comes up read-only, and snapshots, backups and uploads fail
> until space is freed. Check before updating (the volume is
> `<name>_seaweedfs-data` for a stack under another project name):
>
> ```sh
> sudo df -P "$(docker volume inspect --format '{{ .Mountpoint }}' mcsd_seaweedfs-data)" \
>   | awk 'NR == 2 { free = $4 * 100 / $2
>                    printf "%.2f%% free: %s\n", int(free * 100) / 100, (free < 5 ? "BELOW 5%, free space first" : "ok") }
>          END { if (NR < 2) print "no figures: check the volume name" }'
> ```
>
> SeaweedFS treats anything strictly below 5% as low. The verdict compares the
> full figure the same way, and the figure is cut, not rounded, to two decimals:
> 4.97% prints `4.97% free: BELOW 5%, free space first`, and 4.999% prints
> `4.99% free: BELOW 5%, free space first`.
> For a verdict of BELOW, free space first (Section 5, "Recovery"). Once 6% is
> free (the minimum plus SeaweedFS's 1% margin), writes resume up to about 65
> seconds later (a minute until the next check, plus a heartbeat), with no
> restart. See Section 5, "Disk headroom".
>
> Once the checkout holds issue #4204, `scripts/deploy_preflight.sh` (run by
> `make deploy` and `make update`) makes the same check before each update,
> against the minimum in the `compose.yaml` of the commit the update deploys
> (`main`'s tip, or the release tag's commit with `REF=`).
>
> - It passes when the `object` profile is not in use, and when the volume does
>   not exist yet.
> - It is skipped, with a `SKIPPED` line and a mark on its last line, when it
>   cannot tell whether the profile is in use: `python3` is not installed or
>   cannot run, or the compose config cannot be rendered or its services cannot
>   be read. Run on its own, the preflight fetches and resolves the ref itself,
>   and also skips the check when it cannot. `make deploy` and `make update`
>   resolve the ref before the preflight runs, and refuse when they cannot.
> - With the profile in use, it refuses (exit 1) when the filesystem is below
>   the minimum. It also refuses when it cannot tell: the minimum, the volume
>   list or `df` cannot be read.
>
> The preflight runs from the checkout as it stands before the checkout moves,
> so the update that brings #4204 still needs the manual check above. To update
> without the check, set `MCSD_ALLOW_LOW_STORE_SPACE=1`:
>
> ```sh
> MCSD_ALLOW_LOW_STORE_SPACE=1 make update
> ```

> **Caveat — scheduled backups skip below 10% free.** From the update that
> brings issue #4151, a scheduled backup that would write an archive writes
> none while the store's filesystem is below 10% free (Section 5, "Disk-usage
> warnings and alerting"). On a host already below 10%, they skip from the
> first scheduler tick after the API's first successful reading. The API takes
> that reading when it starts, and the scheduler's first tick comes one
> `schedule.tick_seconds` after the start, 20 s at the default. While no
> reading has succeeded, scheduled backups run. A skip prunes nothing, so the
> skips free no space. On the `object` backend, check before updating (the
> volume is `<name>_seaweedfs-data` for a stack under another project name);
> on `fs` and `remote-fs`, run the same `df -P` on `storage.fs.root`:
>
> ```sh
> sudo df -P "$(docker volume inspect --format '{{ .Mountpoint }}' mcsd_seaweedfs-data)" \
>   | awk 'NR == 2 { free = $4 * 100 / $2
>                    printf "%.2f%% free: %s\n", int(free * 100) / 100, (free < 10 ? "BELOW 10%, scheduled backups will skip" : "ok") }
>          END { if (NR < 2) print "no figures: check the volume name" }'
> ```
>
> For a verdict of BELOW, free space first (Section 5, "Recovery").

> **Caveat — `weed` now runs as the `seaweed` user, not as root.** The update
> that brings issue #4206 recreates `seaweedfs`. Its entrypoint now starts
> `weed` as the image's unprivileged `seaweed` user (uid and gid 1000), as the
> image's own entrypoint does. Before the update `weed` ran as root, so the
> files in an existing `seaweedfs-data` volume belong to root. The entrypoint
> re-owns the whole volume to `seaweed` with `chown -R` at every start, before
> it gives up root, so nothing has to be done by hand: the first start after
> the update re-owns the old files, and later starts find nothing to change.
> The same update starts `weed` with `-logtostderr=true`, so its log is in
> `docker logs` only. The log files the old container kept in its `/tmp` go
> away with that container. After the update, check all three:
>
> ```sh
> docker compose exec seaweedfs grep '^Uid:' /proc/1/status   # Uid: 1000 1000 1000 1000
> docker compose exec seaweedfs find /tmp -name 'weed.*'       # prints nothing
> docker compose ps seaweedfs                                  # STATUS ends in (healthy)
> ```
>
> Going back to a revision from before the update needs nothing either. Its
> `weed` runs as root, which reads and writes the re-owned files, and the next
> start of a later revision re-owns whatever it created.

> **Caveat — Bedrock is opt-in on the relay.** The relay's
> Bedrock QUIC/UDP tunnel listener is gated on `bedrock.enabled` (`relay.toml`) /
> `MCD_RELAY_BEDROCK_ENABLED` (env), default **false** — `compose.yaml` feeds it
> from the same `MCD_API_RELAY__BEDROCK_ENABLED` flag the API reads (see
> `.env.example`), so operators toggle Bedrock in one place for both services. A
> Java-only / Bedrock-off relay binds neither the Bedrock tunnel port
> (`25675/udp`) nor the per-server `19132-19231/udp` window, so it cannot fail
> to start on a host-port conflict there. `compose.yaml` does, however,
> *publish* both Bedrock UDP port entries unconditionally (Compose has no clean
> per-port conditional syntax on a single service) — if a host already has
> something else bound to `25675/udp` or a port in `19132-19231/udp`, the relay
> container can fail Docker's own port allocation even with Bedrock disabled;
> free the conflicting port or move the relay to a host without one. See
> [`../app/RELAY.md`](../app/RELAY.md) Section 13 and
> [`../app/BEDROCK_TUNNEL.md`](../app/BEDROCK_TUNNEL.md) Section 9 for the
> `bedrock.enabled` key, and "Bedrock (Geyser)" below for turning Bedrock on.

> **Caveat — a change to the servers network restarts every running
> server.** `compose.yaml` declares a second pinned network, `mcsd-servers`,
> attaches `worker` to both it and `mcsd`, and points
> `MCD_WORKER_DRIVER_CONTAINER_NETWORK` at it, so an MC container is attached to
> `mcsd-servers` at the moment the worker starts it — and never re-attached
> afterwards.
>
> **A running server moves to the new network by being restarted.** `docker
> compose up -d` creates or renames networks and recreates `worker`. The new
> worker's boot sweep finds every container labelled with its worker id,
> whatever network the container is on. It stops each running one gracefully,
> force-removes it, and only then registers. The reconciler then starts each
> server again, and the worker creates its container on the configured network.
> So the change interrupts every running server, and each is segmented once it
> is back. Section 12, "Reconciler grace after a worker or API restart", says
> how long that takes.
>
> The exception is a container the sweep fails to stop and remove (the worker
> logs `container orphan sweep failed`). It keeps running on the network it was
> started on, with that network's full reach — a container started on `mcsd`
> (by an override that points the worker there) reaches everything on it;
> `grpcurl -plaintext seaweedfs:18333 list` answers from inside it — and the
> reconciler's start for its server is refused while it runs (Section 12).
>
> **React if your compose file is customised**: an override that redefines the
> `worker` service's `networks:` list, or a second stack that renames the pinned
> network (as `scripts/compose.relay-e2e.yaml` does), must name **both**
> networks — listing only `default` silently strands the worker without
> container-name DNS and every RCON dial fails. Anything you deliberately
> attached to `mcsd` to talk to a Minecraft container needs moving to
> `mcsd-servers`.

> **Caveat — the API port binds to loopback by default.** `compose.yaml`
> publishes the API HTTP port on `127.0.0.1` (loopback), not `0.0.0.0` (all
> interfaces), so that an operator running the Cloudflare Tunnel profile does
> not also have the plaintext API reachable on `http://<host-ip>:8000` — the
> tunnel section promises no inbound port. Only `cloudflared` (on `mcsd-tunnel`)
> and same-host processes reach the API by default. **If your deployment relies on
> the API being reachable from the network** (no tunnel, no same-host reverse
> proxy, or LAN/dev setups), add to `.env` before rebuilding:
>
> ```sh
> API_HTTP_BIND_IP=0.0.0.0
> ```

> **Caveat — the relay's Worker dial-back port binds to loopback by
> default.** `compose.yaml` publishes the relay's `25665` on
> `${RELAY_CONTROL_BIND_IP:-127.0.0.1}`, not on every interface. The three
> other relay publications — `25565`, `25675/udp` and `19132-19231/udp` — are
> on every interface. The loopback bind closes a path that network segmentation
> does not: a port published with no host IP is DNATed from every interface, so
> a plugin in a Minecraft container would reach the dial-back tunnel through the
> bridge gateway even though the MC containers are off `mcsd`
> ([`../app/SECURITY.md`](../app/SECURITY.md) Section 6).
>
> **A single-host deployment needs `MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT=relay:25665`
> in `.env`.** The in-compose worker dials whatever that variable advertises; on
> the internal `mcsd` network the relay answers as `relay:25665` and no host
> publication is involved. If yours advertises a **host** address instead, the
> worker's dial is refused (the port is on loopback) and the tunnel never comes
> up. Either switch the endpoint to `relay:25665` and regenerate the tunnel
> certificate with a matching SAN (`subjectAltName=DNS:relay`, see "TLS
> material" in [Section 12](#12-relay-game-ingress)), or keep the host address
> and add `RELAY_CONTROL_BIND_IP=<that address>` to `.env` before rebuilding.
>
> **A worker on another host** needs the port off loopback: set both
> `RELAY_CONTROL_BIND_IP` and `MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT` to an address
> that worker can reach ([Section 8](#8-tls-guidance)).

> **Caveat — Minecraft containers run unprivileged (issue #2600).** From this
> revision the worker creates every Minecraft server container as an
> unprivileged user (`driver.container.user`, `25565:25565` under the shipped
> root worker — CONFIGURATION.md Section 6.3) and without `CAP_NET_RAW`
> ([`../app/SECURITY.md`](../app/SECURITY.md) Section 6). **The compose
> deployment needs no action**: before each container create the worker hands
> the server's working set under `MCSD_SCRATCH_DIR` to that user, including the
> root-owned files a server wrote before the upgrade, so working sets there
> become owned by `25565:25565`. Servers running at the upgrade are stopped by
> the worker restart, as in any worker update, and start hardened. What can
> change for a server: a plugin or mod that needs root in the container or a raw
> socket no longer has either, and the JVM's `user.home` is `/tmp`, not `/root`.
> Since issue #3343 the containers also hold no capability at all and run under
> `no-new-privileges`: a plugin or mod that shells out to a setuid helper in the
> image (`su`, `mount`) no longer gains anything from it. That needs no action
> on a host without SELinux, or with it permissive. **On a host with SELinux
> enforcing**, the container policy must allow the domain transition under
> `no-new-privileges` (`nnp_transition`); current `container-selinux` grants
> it. If Minecraft containers fail to start there after the upgrade, update the
> host's container policy package — the hardening is not optional and has no
> switch. This was not exercised on an SELinux host.
>
> Since issue #3369 a container also has a read-only root filesystem and holds
> at most 4096 processes and threads. `/tmp` stays writable as a 256 MiB tmpfs,
> and what a server keeps there counts against its memory limit. A plugin or mod
> that writes outside the working set and `/tmp` fails with `EROFS`. This needs
> no action and has no switch.
>
> **A worker run as an unprivileged host process** (not the compose service)
> runs the containers as its own `uid:gid` and cannot take over files it does
> not own. Working sets left in its scratch dir by a container that ran as root
> fail the next start naming the first such file; give them back once, with
> the worker stopped: `sudo chown -R "$(id -u):$(id -g)" <worker.scratch_dir>`.

> **Caveat — Minecraft containers get no swap (issue #4819).** From this
> revision the worker sets Docker's `MemorySwap` equal to `Memory` on every
> container with a memory limit, so the limit is the hard ceiling it is
> documented as ([`../app/CONFIGURATION.md`](../app/CONFIGURATION.md) Section
> 6.3, "Per-server memory limit"). Before, Docker allowed such a container as
> much swap again as its limit. **On a host without swap nothing changes.** On
> a host with swap, a server that ran past its limit from swap is now
> OOM-killed instead: it crashes with `out_of_memory` and is restarted under
> the crash backoff, again and again, until its limit is raised. A Forge
> install that runs out of memory crashes with `forge_install_out_of_memory`
> and is not restarted. Servers running at the update are stopped by the
> worker restart, as in any worker update, and start without swap. Raise the
> memory limit of a server that reports either crash. This has no switch.

> **Caveat — PostgreSQL major upgrades; `db-data` mounts at
> `/var/lib/postgresql`.** `compose.yaml` runs PostgreSQL 18, whose image keeps
> `PGDATA` at `/var/lib/postgresql/<major>/docker` and declares its volume at
> that parent directory; the mount follows that layout. When a revision bumps
> the PostgreSQL major, an existing deployment's `db-data` volume holds data in
> the older major's format, which the new image cannot read: the container
> aborts during entrypoint init — loudly, and without touching your data — and
> because `migrate` and `api` both gate on `db` being healthy, the whole stack
> stays down until the data is restored into the new major.
> `scripts/deploy_preflight.sh` detects a pending major bump and refuses the
> deploy, so `make update` stops before it takes the stack down, and names the
> script below. The preflight runs from the already-checked-out revision (it
> validates before the checkout moves), so it enforces only the checks that
> revision carries. The procedure below is written for the `postgres:17` →
> `postgres:18` case; substitute the majors for any other bump.
>
> **Take the dump while the stack is still running `postgres:17` — before
> `docker compose up` swaps the image.** The `postgres:18` image ships no
> PostgreSQL 17 binary, so once the new container is in place there is no
> supported way to read the old volume. **Moving the checkout is not that
> moment**: it rewrites files on disk and nothing else, and the running `db`
> container keeps serving the image it was started from until a `docker compose
> up` recreates it. That is what makes the order below safe.
>
> **Primary path — `scripts/pg_major_upgrade.sh`.** Three commands, from the repo
> root, on a clean tree, with the old stack still up:
>
> ```sh
> ./scripts/deploy_ref.sh <REF>    # 1. how you obtain the script and the new image
> ./scripts/pg_major_upgrade.sh    # 2. exits 0 doing nothing unless an upgrade is pending
> make update REF=<REF>            # 3. only once step 2 exited 0
> ```
>
> `<REF>` is `main`, or the release tag you deploy. Step 1 comes first because
> it has to: the script validates the revision it runs from, so running it
> before step 1 leaves it validating the revision you are replacing — it
> reports `nothing to do` and tells you to take the new revision. It is
> safe in either order for the *data* — see the paragraph above. That sequence
> is the same on every upgrade, major or not: step 2 is a no-op when nothing is
> pending. Step 1 checks out a hotfix tag, which origin/main does not contain,
> on a detached HEAD ("Deploying a release" above). Step 2 accepts that
> checkout, as it accepts `main`, and refuses any other.
>
> **Already ran step 1, or brought the stack up?** Nothing is lost either
> way. Step 1 on its own leaves the running stack exactly as it was — pick the
> sequence up at step 2. If the stack was brought up on the new image without
> the preflight (a plain `docker compose up`, or an update that skipped it), the
> `db` container is now `postgres:18` aborting on a PostgreSQL 17 volume and
> **your data is untouched** — that abort happens before postgres starts. Run
> step 2 anyway: it refuses, because the running `db` is not the major that
> wrote the volume, and the refusal names the revision to put back. Then:
>
> ```sh
> MCSD_ALLOW_PRIMARY_BRANCH=1 git checkout <the revision it named>
> docker compose up -d --wait db   # PostgreSQL 17, on the volume it never touched
> git checkout main                # no override needed going back
> ./scripts/pg_major_upgrade.sh    # now it has a 17 to dump
> docker compose up -d --build
> ```
>
> `MCSD_ALLOW_PRIMARY_BRANCH=1` is not optional on the first line: this repo's
> post-checkout hook silently restores the primary checkout to `main`
> ([`AGENTS.md`](AGENTS.md) Section 1), which would put `postgres:18` straight
> back and start it on the 17 data. After a hotfix tag, go back with
> `MCSD_ALLOW_PRIMARY_BRANCH=1 git checkout <the tag>` instead of `git checkout
> main`: step 2 would then run against `main`, not the hotfix.
>
> It refuses unless an upgrade is actually pending (so re-running after a
> successful one is a no-op), refuses a revision that step 3's rollback guard
> would refuse, unless `MCSD_ALLOW_ROLLBACK=1` is set ("Rolling back a release"
> above), refuses unless the running `db` container is still
> the major that wrote the volume — which is also the check that catches a stack
> already restarted onto `postgres:18` — stops the writers, and takes the dump,
> then **verifies it**, on `pg_dumpall`'s own exit status *and* PostgreSQL's
> end-of-dump marker, before anything destructive happens. Everything it
> validates comes from `HEAD`, the revision of step 1, so no push landing on
> `main` mid-run can make it restore into an image it never checked. Step 3
> fetches again: with `REF=main` it deploys `main` as it is by then, and its
> preflight checks that revision's major again. It archives the old volume to a host-side tarball and lists
> that tarball back, and only then removes the volume; the PostgreSQL 18 `db`
> comes up with `--wait` and the dump is restored into it under
> `ON_ERROR_STOP=1`, so a statement that errors halfway aborts the run rather
> than reporting a half-restored database as a success. Any failure exits
> non-zero with the old volume still there.
>
> Nothing invokes this script for you, by design: `make update` and
> `scripts/deploy.sh` never trigger it. The API is down for the duration and the
> volume swap is irreversible, so it runs when *you* have chosen to.
>
> Artifacts (dump, volume archive, restore log) land in a timestamped directory
> next to the repo, or in `$MCSD_PG_UPGRADE_DIR` if you set one. The script sets
> that directory to mode `0700`, one you named included, because the artifacts
> hold password hashes and session data. **They are yours
> to delete** — the script never removes them, because until you have verified
> the new cluster they are the only copies of the PostgreSQL 17 data. If a run
> fails after the volume has been released, it prints the exact commands to put
> the old data back from the archive; follow them and the deployment returns to
> the cluster it started on, on a checkout that runs it.
>
> One line of that recovery block is worth knowing about in advance: it checks
> out **a different revision than step 1 checked out**, because bringing the
> old data back means bringing back a `compose.yaml` that pins the old major.
> Your checkout is on the new revision by then, and nothing on the host reliably
> records which revision the running stack was built from (`.last-deploy-sha` is
> written only by `make deploy` / `make update`, so a deployment ever brought up
> with the plain `docker compose up -d --build` of Section 4 has none, and
> nothing about the file distinguishes a stale value from a current one). So
> the script derives it from this repo's own
> history: the newest revision whose `compose.yaml` deploys the major the volume
> holds, **verified** by reading that revision's image the same way it read
> `HEAD`'s. If history contains no such revision, it says so up front, before
> anything destructive, and the recovery block tells you what to look for rather
> than naming a revision that would start the wrong major.
>
> While the old volume is gone and the new cluster is not yet restored, the
> script keeps `.pg-upgrade-incomplete` in the repo root (gitignored, like
> `.last-deploy-sha`). A re-run that finds it **refuses** rather than reporting
> "nothing to do": a partially restored PostgreSQL 18 cluster and a finished one
> are both just "the volume holds 18", and bringing the stack up on the first is
> the one outcome this whole procedure exists to prevent. That refusal prints the
> same recovery commands, reconstructed from what the unfinished run recorded in
> the file — you do not need the original run's output still on screen. The
> recovery instructions tell you when to delete it.
>
> Finish with step 3, then log in and check that servers,
> backups, and snapshots resolve.
>
> **Manual fallback.** The same sequence by hand, including the two checks the
> script exists to enforce:
>
> ```sh
> # 0. Take the new revision: <REF> as in the primary path, `main` or the
> #    release tag you deploy. This swaps no containers -- the running `db` keeps
> #    serving postgres:17 until step 3 recreates it -- and it is what puts the
> #    new compose.yaml on disk. Note the revision you are leaving; step 5 of the
> #    recovery in the script's output is the only thing that needs it, but if
> #    you are doing this by hand, `git rev-parse HEAD` BEFORE this line is the
> #    cheapest way to have it.
> ./scripts/deploy_ref.sh <REF>
>
> # 1. With the 17 stack still up. Stop the writers FIRST:
> #    `api` is the only DB client (`worker` and `relay` reach it over gRPC), so
> #    anything written after the dump would be lost on restore. The dump goes
> #    in the directory above the checkout, beside the archive of step 2:
> #    `make update` refuses a checkout with an untracked file in it. The dump
> #    and the archive hold password hashes and session data, so both are
> #    written by your shell under `umask 077`: readable by you only. `set -C`
> #    refuses to write over an existing file, whose mode `>` would keep, or
> #    which may not be yours: move a file left by an earlier attempt aside.
> #    Steps 1 and 2 are one chain, which stops at the first command that
> #    fails, before the volume is removed.
> docker compose stop api worker relay cloudflared &&
>   (set -C && umask 077 && docker compose exec -T db pg_dumpall -U mcsd > ../backup-pg17.sql) &&
>   tail -n 5 ../backup-pg17.sql | grep 'PostgreSQL database cluster dump complete' &&
>
> # 2. Archive the volume BEFORE releasing it, and list the archive back. Without
> #    this the dump is the only copy of the data the moment the volume goes.
>   docker compose down &&
>   (set -C && umask 077 && docker run --rm --entrypoint sh -v mcsd_db-data:/src:ro postgres:17 \
>     -c 'tar czf - -C /src .' > ../db-data-pg17.tar.gz) &&
>   tar tzf ../db-data-pg17.tar.gz | grep PG_VERSION &&   # prints it, or the archive is bad
>   docker volume rm mcsd_db-data
>
> # 3. Start the 18 db on a fresh volume (step 0 already put its compose.yaml
> #    in place).
> #    `--wait` is NOT enough on its own. It blocks on the compose healthcheck,
> #    which is `pg_isready` over the container's unix socket -- and the image's
> #    entrypoint runs a TEMPORARY server on that same socket to execute its init
> #    scripts before shutting it down and starting the real one. `--wait` can
> #    therefore return mid-bootstrap and the restore then dies with
> #    "FATAL: the database system is shutting down". The socket answers
> #    seconds before TCP opens. The temp server runs with
> #    `listen_addresses=''`, so waiting for TCP tells the two apart
> #    structurally -- it can never answer.
> docker compose up -d --wait db
> until docker compose exec -T db pg_isready -q -h 127.0.0.1 -U mcsd -d postgres
> do sleep 1; done
>
> # 4. Restore. `ON_ERROR_STOP=1` is what makes a failed statement visible:
> #    without it psql exits 0 after an error and a half-restored database is
> #    indistinguishable from a good one. That means the two statements the new
> #    container's initdb already ran from .env have to be REMOVED rather than
> #    tolerated -- drop the empty database it created (the dump recreates it
> #    with the original encoding and locale), and filter the single CREATE ROLE
> #    line for the role you connect as, which cannot be dropped. Its following
> #    `ALTER ROLE` carries the attributes and password, so nothing is lost.
> grep -c -x -F 'CREATE ROLE mcsd;' ../backup-pg17.sql    # must print exactly 1
> docker compose exec -T db psql -v ON_ERROR_STOP=1 -U mcsd -d postgres \
>   -c 'DROP DATABASE IF EXISTS mcsd'
> grep -v -x -F 'CREATE ROLE mcsd;' ../backup-pg17.sql \
>   | docker compose exec -T db psql -v ON_ERROR_STOP=1 -U mcsd -d postgres
>
> # 5. Only once that exited 0, bring the rest of the stack up:
> docker compose up -d --build
> ```
>
> All three checks are load-bearing. `pg_dumpall` failing partway — full disk,
> broken pipe, a non-zero exit — still leaves a non-empty, plausible-looking
> `backup-pg17.sql`, because the shell created the file before the command ran;
> the completion marker is the only evidence the dump finished. An archive that
> will not list back is not a copy you can restore from, so checking it is what
> makes the `docker volume rm` on the next line safe. And `ON_ERROR_STOP=1` is
> the difference between a failed `COPY` stopping the restore and a table that
> exists with rows missing from it.
>
> Do **not** substitute "read the restore log and ignore the errors you
> recognise" for that flag. The two expected errors sit in the same list as a
> real one and look no different — a run with a genuinely broken statement in it
> prints three `ERROR:` lines where a good run prints two, and nothing marks
> which is which.
>
> (The volume name is `<project>_db-data`, where `<project>` is `mcsd` unless
> the deployment runs under another project name (`-p`, `COMPOSE_PROJECT_NAME`
> — see the project-name caveat below), in which case every `docker compose`
> line here needs `-p <that name>` to address it. `docker volume ls` shows the
> exact names. Naming `relay`/`cloudflared` is harmless when
> those profiles are inactive. `-T` on the dump matters: without it Compose
> allocates a TTY and the redirected SQL is line-ending mangled. `mcsd` above,
> where it names a user or a database, is `POSTGRES_USER` / `POSTGRES_DB` from
> your `.env` — substitute yours in every such place.)
>
> For a large cluster, `pg_upgrade --link` converts in place much faster, but it
> needs both majors' binaries in one image and is not covered here.

> **Caveat — the compose project is pinned to `mcsd`, and changing the project
> name moves the named volumes.** `compose.yaml` carries a top-level
> `name: mcsd` and derives the network names from it
> (`${COMPOSE_PROJECT_NAME:-mcsd}`, `${COMPOSE_PROJECT_NAME:-mcsd}-servers` and
> `${COMPOSE_PROJECT_NAME:-mcsd}-tunnel`), so a second stack brought up with
> `-p <name>` gets its own fabric instead of joining this one. It still needs
> its own `MCSD_TUNNEL_SUBNET_PREFIX`, because a subnet is not scoped by name
> (Section 8, "Cloudflare Tunnel"). A deployment that takes the default renders
> `mcsd`, `mcsd-servers` and `mcsd-tunnel`, and the worker attaches MC
> containers to `mcsd-servers`.
>
> The images `compose.yaml` builds are named from the project the same way
> (issue #3297): `mcsd-api:dev`, `mcsd-worker:dev` and `mcsd-relay:dev` under
> the default, `<name>-api:dev` and so on under `-p <name>`, so a second stack's
> `--build` cannot retag the images this one runs. `make deploy`, `make update`
> and `make build` tag the names of the project `docker compose` resolves
> (`scripts/compose_project.sh`). A deployment under another project name used
> `mcsd-*:dev` before that change and uses `<name>-*:dev` after it.
>
> **Compose scopes volumes by project.** A stack brought up under a different
> project name — an explicit `-p <name>` or a `COMPOSE_PROJECT_NAME` in `.env`
> — holds its live data in `<name>_db-data`, `<name>_api-storage` and
> `<name>_seaweedfs-data`.
> Project `mcsd` does not see those volumes: a plain `docker compose up -d`
> creates **empty** `mcsd_*` volumes beside them and boots an empty database and
> object store, while the old containers are still running and holding the host
> ports. Nothing is deleted, and nothing warns you either.
>
> To move such a stack onto the pinned name, copy the data across once, with the
> stack down. Stop every Minecraft server from the dashboard first — their
> containers sit on the old stack's servers network and hold it open — then,
> from the repo root (the commands use `mc-server-dashboard-v2` as the example
> old name; substitute yours):
>
> ```sh
> docker compose -p mc-server-dashboard-v2 down          # the -p is required:
>                                                        # a bare `down`
>                                                        # resolves to `mcsd`
>                                                        # and stops nothing
> for v in db-data api-storage seaweedfs-data; do
>   docker volume create "mcsd_$v"
>   docker run --rm -v "mc-server-dashboard-v2_$v":/from -v "mcsd_$v":/to \
>     debian:bookworm-slim sh -c 'cp -a /from/. /to/'
> done
> docker compose up -d --build
> ```
>
> Verify before deleting anything: `GET /api/healthz`, the server list in the
> UI, and one server start (which proves the object store and the scratch dir
> came across). Only then `docker volume rm mc-server-dashboard-v2_db-data
> mc-server-dashboard-v2_api-storage mc-server-dashboard-v2_seaweedfs-data`.
> `MCSD_SCRATCH_DIR` is a host bind mount, not a named volume, so it is not
> affected.
>
> `scripts/deploy_preflight.sh` reads the db volume name out of the rendered
> compose config, so until the copy is done it looks for `mcsd_db-data`, finds
> nothing, and takes it for a fresh deployment without a word — its
> PostgreSQL-major guard is inert for that window, which is one more reason not
> to put the copy off.
>
> **A deployment already under project `mcsd`** (an `-p mcsd` invocation, or
> `COMPOSE_PROJECT_NAME=mcsd` in `.env`) has nothing to do: the pin only writes
> down what it is using.
>
> **The cheaper alternative, and what it costs.** `COMPOSE_PROJECT_NAME` in
> `.env` overrides the `name:` key, so pinning your existing project name there
> keeps the volumes exactly where they are and moves no data:
>
> ```sh
> echo 'COMPOSE_PROJECT_NAME=mc-server-dashboard-v2' >> .env
> ```
>
> The trade is the mirror image: the **networks** are then named after that
> project (`mc-server-dashboard-v2` / `mc-server-dashboard-v2-servers`), so if
> the stack's networks are named differently (the `mcsd` / `mcsd-servers`
> default), the next `up` recreates every service container, and the recreated
> worker restarts every running Minecraft server onto the new servers network,
> as the network caveat above describes.

The `api` image pre-creates the storage mount point owned by the app user, so a
fresh `api-storage` volume is writable. An `api-storage` volume owned by root
(its ownership is fixed when the volume is first populated) is not: the non-root
app (uid 10001) cannot write to it. Fix the ownership once, then bring the stack
up:

```sh
docker run --rm -v mcsd_api-storage:/fix \
  debian:bookworm-slim chown 10001:10001 /fix
```

(The volume name is `<project>_api-storage`, where `<project>` is the project
name `compose.yaml` pins — `mcsd` — unless you override it with
`COMPOSE_PROJECT_NAME` / `-p`. `docker volume ls` shows the exact names.)

## 10. Backups

Three pieces of persistent state hold the data, two Docker named volumes and
one host directory:

- `db-data` — the PostgreSQL data (all metadata).
- The storage volume holding server files, backups, and snapshots — which volume
  depends on the active backend (Section 5): `seaweedfs-data` for the default
  `object` backend, or `api-storage` for the `fs` backend
  (`MCD_API_STORAGE__FS__ROOT`).
- The worker scratch dir (`MCSD_SCRATCH_DIR`), a host bind mount. Only a few
  entries in it hold what the store does not (below).

The files that configure the deployment are in none of them, and the block
below does not copy them: `.env`, a `compose.override.yaml` beside
`compose.yaml`, and the certificate files, the relay's in `MCD_RELAY_TLS_DIR`
(Section 12) and, for a cross-host worker, the control plane's certificate,
key and CA bundle (Section 8). Keep a copy of them off the host too: without
one, every setting must be entered again.

Back up the database with a logical dump, archive the storage volume, and copy
the scratch entries below, with the `api` service stopped for all three, and
`seaweedfs` too for the object backend. The API is the only client of the
database and of the store, and with it stopped no server is started, hydrated or
snapshotted. SeaweedFS still rewrites its own files with no client: its metadata
in the minutes after a write, and a volume whenever its periodic vacuum
compacts one. A vacuum during the archive fails the `tar`, and the archive it
leaves restores with objects that no longer read. With both stopped, the dump,
the archive and the scratch copy are taken at one point in time. Restoring all
three from that run gives back the system as it stood then. Leave the scratch
dir out and a Worker that kept a later working set boots it over the restored
store ("Restoring the scratch dir" below). A dump and an archive taken while the
API runs do not pair up: a backup written between the two steps is restored with
its archive but no row, and the reclaim deletes that archive once it is older
than its grace (below).

Write the backup to a directory outside the checkout, on another disk or host.
The preflight that `make deploy` and `make update` run refuses a checkout with
an untracked file (Sections 4 and 9), so a backup left in the checkout blocks
the next update. A backup on the disk it protects is lost with that disk.
`BACKUP_DIR` below names that directory. Give it as an absolute path:
`docker run -v` reads a bare name as the name of a volume. Each run of the
block writes into a new directory of its own there, `RUN`, named for the UTC
time it started, and stops if that directory exists already. So a run that
stops part way leaves its files apart from every other run's, and the restores
below, which read one run's directory, never take its dump with another run's
archives. `RUN` is created mode `0700`, so no other local account can read the
dump, which holds password hashes and session data, or the scratch archive,
which holds `.generation-key`.
`STORE` names the storage volume: `mcsd_seaweedfs-data` for the
default object backend, or `mcsd_api-storage` for the `fs` backend. `SCRATCH`
is your `MCSD_SCRATCH_DIR`, and `KEEP` lists the scratch directories to keep
(below). Where this section's blocks name a database user or a database,
`mcsd` is the `POSTGRES_USER` and `POSTGRES_DB` of `.env`: substitute yours.
The steps are chained with `&&`, so the first one that fails stops the
rest, and the last line starts SeaweedFS and the API again either way. For the
`fs` backend, drop `seaweedfs` from the `docker compose stop` line and from the
last line. The backup is whole only when it ends with `backup complete`, which
names the run's directory:

```sh
BACKUP_DIR=/mnt/backup/mcsd # absolute path
STORE=mcsd_seaweedfs-data   # or mcsd_api-storage
SCRATCH=/opt/mcsd/scratch   # MCSD_SCRATCH_DIR
KEEP=""                     # directories to keep
RUN=$BACKUP_DIR/$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$BACKUP_DIR" && mkdir -m 0700 "$RUN" &&
  docker compose stop api seaweedfs &&
  docker compose exec -T db \
    pg_dump -U mcsd -d mcsd \
    > "$RUN/backup-db.sql" &&
  docker run --rm \
    -v "$STORE":/data -v "$RUN":/backup \
    debian:bookworm-slim \
    tar czf /backup/backup-storage.tar.gz \
    -C /data . &&
  docker run --rm \
    -v "$SCRATCH":/scratch:ro -v "$RUN":/backup \
    debian:bookworm-slim tar --numeric-owner \
    -czf /backup/backup-scratch.tar.gz \
    -C /scratch worker-id .generation-key \
    $KEEP &&
  echo "backup complete: $RUN"
docker compose start seaweedfs api
```

(The volume names are `<project>_seaweedfs-data` and `<project>_api-storage`,
where `<project>` is the project name `compose.yaml` pins — `mcsd` — unless you
override it; `docker volume ls` shows the exact names.)

Restore only a run that printed `backup complete`. A run that stopped part way
can hold some files whole and others missing or cut. Each restore below checks
only its own file, and stops before it changes anything only when that file is
missing or cut, so naming such a run can restore some pieces and not the rest.
Remove the directory of such a run, and the directory of each run you no longer
need: no run replaces an earlier one.

**The worker scratch dir.** The Worker rebuilds most of it from the store, but
these entries in its root hold what the store does not:

- `worker-id`, the Worker's identity. A Worker that loses it registers as a new
  Worker, and the servers assigned to the old id stay assigned until each is
  stopped and started ([`../app/CONFIGURATION.md`](../app/CONFIGURATION.md)
  Section 6.1, `worker.id`).
- `.generation-key`, which signs the generation marker in each working set. A
  marker that does not verify reads as generation 0, so a working set restored
  without its key is hydrated over at the server's next start. The hydrate parks
  the restored set at `.displaced-<id>` only while that slot is free, and the
  server's next successful snapshot removes it
  ([`../app/STORAGE.md`](../app/STORAGE.md) Sections 4.6 and 8).
- `<id>`, the working set of the server with that id. While the server runs, it
  holds what the server played since its last snapshot. A stop publishes a final
  snapshot and then removes the directory. When that snapshot does not publish,
  the directory stays and holds the only copy of that play: the server's page
  shows `final_snapshot_failure` (for example `transfer_failed`) or
  `final_snapshot_refusal`, or the set is torn (STORAGE.md Section 4.7). So the
  `<id>` directory of a server that is not running can hold play the store does
  not.
- `.displaced-<id>`, a working set a hydrate replaced. The Worker keeps it for
  recovery until the server's next successful snapshot on this Worker, and the
  store need not hold what it holds (STORAGE.md Section 4.6).

The block above copies `worker-id` and `.generation-key` every time. Set
`KEEP` to each `.displaced-<id>` tree and the `<id>` directory of each server
that is not running, separated by spaces, or leave it empty. The block
copies them while the API is stopped: then nothing starts, hydrates or
snapshots a server, so they stay as they are. Leave out the directory of a
running server, which is still being written. This lists the ids of the
running servers, a Forge install's container included:

```sh
docker ps --filter label=mcsd.server.id --format '{{.Label "mcsd.server.id"}}'
```

To have a running server's latest play in the backup, take an on-demand backup
of it before the block: for a running server it publishes a quiesced snapshot
first (STORAGE.md Section 3.3). In the compose deployment the two files are
root's, mode `0600`, and a working set belongs to the containers' user
(`25565:25565`), so the copy runs in a root container, and `--numeric-owner`
keeps those owners by number for the restore. To recover a world from a copied
directory without the Worker, repack it as a backup (STORAGE.md Section 4.6,
"Operator recovery procedure").

**Restoring the database.** Stop the API and the Worker before you replace the
database (`docker compose stop api worker`). Before either starts again, restore
the storage volume from the same backup run, or copy out what the store gained
since the dump, and restore the scratch dir from that run too, or move every
`<id>` out of it ("Restoring the scratch dir" below). Only then start both with
`docker compose start api worker`. The API's GCs
delete what no row of its database names, and a database restored to an earlier
point has no row for anything the store gained since, backup archives included.
The JAR-pool, plugin-cache and resource-pack GCs spare only the objects stored
less than 1 h before their pass. The rest go at each GC's first pass, at most 10
minutes after the first start (CONFIGURATION.md Section 5.7). A backup archive
of a live server is kept for `storage_sweep.rowless_archive_grace_seconds` (7
days by default) from the first start, whose reclaim is the first to see it with
no row (STORAGE.md Section 4.3, under "Cases the marker does not cover").
Copying such an object out is the only way to keep it.

The restore below first checks that the dump ran to its end. It then renames
the current database to `mcsd_pre_restore_<time>`, which refuses while anything
is still connected to it, prints that name, and loads the dump into a new, empty
`mcsd`. It wraps the dump in `BEGIN` and `COMMIT`, sends the `COMMIT` only once
the whole file was read, and stops at the first error, so the load commits only
once the whole dump has arrived: a failed load, or one whose input ends early,
for example when the session drops or the backup disk fails a read, leaves
`mcsd` empty. Last, it reads the restored `alembic_version`, and prints
`database restored` only once that row is there. The `mcsd` role and its
password belong to the cluster, which the restore leaves alone, and the dump
sets the owner and the grants of everything it creates. Restoring into a fresh
`db-data` volume instead would delete the current database before the load has
run. Set `RUN` to the directory of the backup run to restore, the one its
`backup complete` line names. Before you run the block, run
`date -u +%Y%m%d%H%M%S` and note down, outside the session, the time it prints:
after a drop, it tells this restore's `mcsd_pre_restore_<time>` from an older
one (below):

```sh
docker compose stop api worker
grep -q '^-- PostgreSQL database dump complete' \
  "$RUN/backup-db.sql" &&
  NOW=$(date -u +%Y%m%d%H%M%S) &&
  OLD_DB=mcsd_pre_restore_$NOW &&
  docker compose exec -T db psql -U mcsd \
    -d postgres -v ON_ERROR_STOP=1 \
    -c "ALTER DATABASE mcsd RENAME TO $OLD_DB" &&
  echo "the current database is now $OLD_DB" &&
  docker compose exec -T db psql -U mcsd \
    -d postgres -c 'CREATE DATABASE mcsd' &&
  { echo 'BEGIN;'; cat "$RUN/backup-db.sql" &&
      echo 'COMMIT;'; } |
    docker compose exec -T db psql -U mcsd \
      -d mcsd -v ON_ERROR_STOP=1 -q &&
  docker compose exec -T db psql -U mcsd \
    -d mcsd -tA -c \
    'SELECT version_num FROM alembic_version' |
    grep . &&
  echo "database restored"
```

When the block printed the name but not `database restored`, because `CREATE
DATABASE` or the load failed or was interrupted, put the old database back
before anything starts, with the `<time>` it printed. The first line stops
unless that database is there, so a mistyped name drops nothing. It does not
check that this run renamed it, and a `mcsd_pre_restore_<time>` left from an
earlier restore passes it too, so take `<time>` from this run's output. If that
is lost, `docker compose exec db psql -U mcsd -l` lists the renamed databases.
One there is from this run when its `<time>` is the same as or later than the
time you noted before the block. If there is none, the block stopped before
the rename and left `mcsd` as it was. If there is one, put it back with that
`<time>`:

```sh
docker compose exec -T db psql -U mcsd -d postgres -tA \
    -c 'SELECT datname FROM pg_database' |
  grep -x 'mcsd_pre_restore_<time>' &&
  docker compose exec -T db psql -U mcsd -d postgres \
    -v ON_ERROR_STOP=1 -c 'DROP DATABASE IF EXISTS mcsd' \
    -c 'ALTER DATABASE mcsd_pre_restore_<time>
        RENAME TO mcsd'
```

Otherwise drop `mcsd_pre_restore_<time>` once the restored system runs as it
should: `docker compose exec db dropdb -U mcsd mcsd_pre_restore_<time>`.

**Restoring the storage volume.** Restore it from the same backup run as the
database, with the API and the Worker stopped, before either starts again. A
`tar -x` over the volume would keep every object the store gained since the
backup, and SeaweedFS must not run while its files change. So the restore stops
SeaweedFS too, for the object backend, and goes on only once it has stopped. It
reads the archive through first and stops if it cannot. It keeps the current
contents until you remove them, so the volume's disk must hold both: it stops
too when the disk has less free space than the archive's files take unpacked,
counted with 4 KiB more for each entry. That count leaves out the blocks of
directories, so for a store of many small files it can fall short; the unpack
then fails, and the block stops as below. Then it moves everything in the volume
into `.pre-restore-<time>`, which neither SeaweedFS nor the API reads, prints
that name, and unpacks the archive as root with the owners it recorded. It
starts SeaweedFS again and prints `storage restored` only when the unpack
succeeded. Set `RUN` as for the database restore, and `STORE` as for the
backup. Before you run the block, run `date -u +%Y%m%dT%H%M%SZ` and note
down, outside the session, the time it prints: after a drop, it tells this
restore's `.pre-restore-<time>` from an older one (below). For the `fs` backend,
drop `seaweedfs` from the first line and leave out the line that starts it:

```sh
docker compose stop api worker seaweedfs &&
  docker run --rm --name mcsd-store-restore \
    -v "$STORE":/data -v "$RUN":/backup:ro \
    debian:bookworm-slim sh -ec '
      tar -tvzf /backup/backup-storage.tar.gz \
        > /tmp/list
      need=0
      while read -r _ _ size _; do
        need=$((need + size + 4096))
      done < /tmp/list
      free=$(df -B1 --output=avail /data |
        tail -n 1)
      [ "$need" -le "$free" ] || {
        echo "needs $need bytes, $free free" >&2
        exit 1
      }
      cd /data
      now=$(date -u +%Y%m%dT%H%M%SZ)
      aside=.pre-restore-$now
      mkdir "$aside"
      echo "moving the current contents to" \
        "$aside"
      find . -mindepth 1 -maxdepth 1 \
        -not -name "$aside" \
        -exec mv -t "$aside" {} +
      tar --numeric-owner -xzpf \
        /backup/backup-storage.tar.gz' &&
  docker compose start seaweedfs &&
  echo "storage restored"
```

The container keeps running when the session that started it drops, and goes
on unpacking. Both this block and the move-back below name their container
`mcsd-store-restore`, so neither starts while a container of that name exists,
and `--rm` removes it only a few seconds after it stops. After a dropped
session, wait until `docker ps -a --filter name=mcsd-store-restore` lists no
container. The container may have moved the contents aside although the screen
shows no `.pre-restore-<time>` name, so then list the volume:
`docker run --rm -v "$STORE":/data debian:bookworm-slim ls -A /data`. A
`.pre-restore-<time>` there is from this run when its `<time>` is the same as
or later than the time you noted before the block. Both are UTC, as is the
database's `mcsd_pre_restore_<time>`. If there is one, put the old contents
back with that `<time>` (below). If there is none, the block stopped before
the name.

When the block stops before it prints the `.pre-restore-<time>` name, it has
changed nothing in the volume, but it leaves the API, the Worker and, for the
object backend, SeaweedFS stopped. Free space and run it again, or start them
again as below. After a database restore that printed `database restored`, put
the old database back first (above), so that the backup's database does not
start over the current store. For the `fs` backend, leave out `seaweedfs`:

```sh
docker compose start seaweedfs api worker
```

When it printed the name but not `storage restored`, or
the restored store is not the one you want, put the old contents back before
anything starts. This removes everything else in the volume and
moves the contents of `.pre-restore-<time>` back. It stops unless that
directory is there, so a mistyped name removes nothing. After a database
restore that printed `database restored`, put the old database back too
(above), or run the storage restore again: the move-back alone leaves the
backup's database over the current store. For the `fs` backend, change its
first line and leave out its start line as above:

```sh
docker compose stop api worker seaweedfs &&
  docker run --rm --name mcsd-store-restore \
    -v "$STORE":/data \
    debian:bookworm-slim sh -ec '
      cd /data
      aside=.pre-restore-<time>
      test -d "$aside"
      find . -mindepth 1 -maxdepth 1 \
        -not -samefile "$aside" \
        -exec rm -rf {} +
      find "$aside" -mindepth 1 -maxdepth 1 \
        -exec mv -t . {} +
      rmdir "$aside"' &&
  docker compose start seaweedfs &&
  echo "old contents back"
```

Otherwise remove `.pre-restore-<time>` once the restored servers have started
as they should. The command stops with `No such file or directory`, and removes
nothing, when no `.pre-restore-<time>` is there:

```sh
docker run --rm -v "$STORE":/data debian:bookworm-slim rm -r "/data/.pre-restore-<time>"
```

**Restoring the scratch dir.** Restore it from the same backup run as the
database, with the API and the Worker stopped, before either starts again. A
working set left in the scratch dir from after the backup outranks the restored
store: its marker names a generation above the store's, and a start skips the
hydrate when the Worker holds a generation at least the store's
(`may_skip_hydrate` in the API), so the server boots that newer world and the
restore is undone for it. A `tar -x` over a directory that is still there mixes
the two worlds, and the Worker's region check need not find the mix torn. So the
restore reads the archive through first and stops if it cannot. It keeps the
current contents until you remove them, so the scratch dir's disk must hold
both: it stops too when the disk has less free space than the archive's files
take unpacked, counted with 4 KiB more for each entry. That count leaves out the
inodes the entries take and the blocks of large directories, so for a scratch
dir of many small files it can fall short; the unpack then fails, and the block
stops as below. Then it moves everything in the scratch root into
`.pre-restore-<time>`, which the Worker leaves alone, prints that name, and
unpacks the archive as root with the owners it recorded. It prints
`scratch restored` only when the unpack succeeded. Set `RUN` as for the
database restore, and `SCRATCH` as for the backup. Before you run the block,
run `date -u +%Y%m%dT%H%M%SZ` and note down, outside the session, the time it
prints: after a drop, it tells this restore's `.pre-restore-<time>` from an
older one (below):

```sh
docker compose stop api worker &&
  docker run --rm --name mcsd-scratch-restore \
    -v "$SCRATCH":/scratch -v "$RUN":/backup:ro \
    debian:bookworm-slim sh -ec '
      tar -tvzf /backup/backup-scratch.tar.gz \
        > /tmp/list
      need=0
      while read -r _ _ size _; do
        need=$((need + size + 4096))
      done < /tmp/list
      free=$(df -B1 --output=avail /scratch |
        tail -n 1)
      [ "$need" -le "$free" ] || {
        echo "needs $need bytes, $free free" >&2
        exit 1
      }
      cd /scratch
      now=$(date -u +%Y%m%dT%H%M%SZ)
      aside=.pre-restore-$now
      mkdir "$aside"
      echo "moving the current contents to" \
        "$aside"
      find . -mindepth 1 -maxdepth 1 \
        -not -name "$aside" \
        -not -name lost+found \
        -exec mv -t "$aside" {} +
      tar --numeric-owner -xzpf \
        /backup/backup-scratch.tar.gz' &&
  echo "scratch restored"
```

The container keeps running when the session that started it drops, and goes
on unpacking. Both this block and the move-back below name their container
`mcsd-scratch-restore`, so neither starts while a container of that name
exists, and `--rm` removes it only a few seconds after it stops. After a
dropped session, wait until `docker ps -a --filter name=mcsd-scratch-restore`
lists no container. The container may have moved the contents aside although
the screen shows no `.pre-restore-<time>` name, so then list the scratch root:
`docker run --rm -v "$SCRATCH":/scratch debian:bookworm-slim ls -A /scratch`.
A `.pre-restore-<time>` there is from this run when its `<time>` is the same as
or later than the time you noted before the block. Both are UTC, as is the
database's `mcsd_pre_restore_<time>`. If there is one, put the old contents
back with that `<time>` (below). If there is none, the block stopped before
the name.

When the block stops before it prints the `.pre-restore-<time>` name, it has
changed nothing in the scratch dir: free space and run it again, or put the
old database and store back (above). When it printed the name but not
`scratch restored`, or the restored scratch dir is not the one you want, put
the old contents back before anything starts. This removes everything else in
the scratch root but `lost+found`, and moves the contents of
`.pre-restore-<time>` back. It stops unless that directory is there, so a
mistyped name removes nothing. After a database or storage restore that printed
its success line, put those back too (above), or run the scratch restore again:
the move-back alone leaves working sets from after the backup over the restored
store, and they outrank it:

```sh
docker compose stop api worker &&
  docker run --rm --name mcsd-scratch-restore \
    -v "$SCRATCH":/scratch \
    debian:bookworm-slim sh -ec '
      cd /scratch
      aside=.pre-restore-<time>
      test -d "$aside"
      find . -mindepth 1 -maxdepth 1 \
        -not -samefile "$aside" \
        -not -name lost+found -exec rm -rf {} +
      find "$aside" -mindepth 1 -maxdepth 1 \
        -exec mv -t . {} +
      rmdir "$aside"' &&
  echo "old contents back"
```

Otherwise remove `.pre-restore-<time>` once the restored servers have started
as they should. As for the store, the command stops with `No such file or
directory` when no `.pre-restore-<time>` is there:

```sh
docker run --rm -v "$SCRATCH":/scratch debian:bookworm-slim rm -r "/scratch/.pre-restore-<time>"
```

A backup run taken before the backup block copied the scratch dir has no
`backup-scratch.tar.gz`, and the scratch restore stops at `Cannot open`. For
such a run, still move every `<id>` directory out of the scratch root before
the Worker starts, and keep `worker-id` and `.generation-key` where they are.
The working sets belong to the containers' user, so the move runs in a root
container. It moves each directory named as a server id into `.moved-<time>`,
which the Worker leaves alone, prints that name, and changes nothing else:

```sh
docker compose stop api worker &&
  docker run --rm -v "$SCRATCH":/scratch \
    debian:bookworm-slim sh -ec '
      cd /scratch
      now=$(date -u +%Y%m%dT%H%M%SZ)
      aside=.moved-$now
      mkdir "$aside"
      echo "moving the <id> directories to" \
        "$aside"
      x="[0-9a-f]"
      find . -mindepth 1 -maxdepth 1 \
        -regextype posix-extended -type d \
        -regex "\./$x{8}(-$x{4}){3}-$x{12}" \
        -exec mv -t "$aside" {} +' &&
  echo "working sets moved"
```

Remove `.moved-<time>` once the restored servers have started as they should:

```sh
docker run --rm -v "$SCRATCH":/scratch debian:bookworm-slim rm -r "/scratch/.moved-<time>"
```

## 11. Server export / import (ZIP)

A whole server moves in and out as a single ZIP archive:

- **Export** — `GET /api/communities/{community_id}/servers/{server_id}/export`
  streams a ZIP of the server's authoritative working set plus an
  `export_metadata.json` descriptor. Export is at-rest only: a running server is
  refused (409) because the authoritative copy is only well-defined when stopped.
  A server whose create or import did not finish is refused too (409
  `creation_incomplete`, DATABASE.md Section 7): its files are only what was
  written, and the archive would import as a whole server that can start. Such
  a server can only be deleted and created or imported again. Its files stay
  readable, so download them through the files API or back them up first.
  The steps a backup restore or plugin change interrupted on this version left
  are finished first (`restore_incomplete` and `previous`, DATABASE.md Section
  7), so the plugin rows match the files. A server that an earlier version left
  cut off is exported as it is (Section 9). When the steps cannot be finished,
  the export and its download grant answer 503 `seed_failed`, or 503
  `bedrock_port_range_exhausted` when a restored Geyser finds no free Bedrock
  port (issue #5846).
  A server whose `export_metadata.json` would still pass the 2 MiB the import
  reads once its plugin rows have given up what they may give up (both below)
  is refused as well (409 `export_metadata_too_large`, issue #5025), before
  any byte is sent, and so is its download grant. The import would refuse the
  archive, and the export never leaves a plugin row out to fit it. Removing
  some of the server's plugins or mods, or of its schedules when the export
  carries them (below), makes it exportable again. An export that carries
  more than the 1,000 schedules the import re-creates is refused the same
  way (409 `export_too_many_schedules`, issue #4988); deleting some of the
  server's schedules makes it exportable again. A server
  whose archive would pass the import's caps (below) is refused the same way:
  more than 9,999 files, the jars of its client-only mods (below) counted
  with the working set's, is 409 `export_too_many_files`, and files that with
  the `export_metadata.json` take more than 8 GiB are 409 `export_too_large`
  (issue #4988). The export and its download grant list the working set and,
  for such jars, the plugin cache to count them, at the sizes the listings
  give, and read no file. A backup
  download keeps a copy of a server of too many files whose files take at most
  8 GiB and number, with its folders, at most 1,000,000, a backup's own caps,
  and the Files tab's folder download of any server; neither is importable. A
  server refused for too many files may be past a backup's caps as well.
- **Import** — `POST /api/communities/{community_id}/servers/import` takes a multipart
  ZIP upload, creates a fresh server (auto-assigned game port; EULA is **not**
  implied — the imported working set carries its own `eula.txt` if any), and
  publishes the archive contents as the new server's initial working set. The new
  server's `name` comes from the request, not the archive. The archive is an
  export, or a server folder or world from elsewhere given its type and version
  ([An archive from elsewhere](#an-archive-from-elsewhere), issue #4988).

The import reads an archive whose members decompress to at most 8 GiB in all,
the size a backup is held to, in at most 10,000 members, directories and
`export_metadata.json` included. So a server of at most 9,999 files, its
client-only mods' jars counted with them, which take at most 8 GiB less its
`export_metadata.json` (at most 2 MiB), and whose
root `server.properties` stays at most 4 MiB once the import and the server's
first start write the platform keys to it, exports and imports again, and the
export refuses one of more files or bytes (above). It does not check
`server.properties`: a server whose file is larger exports, and the import
refuses that archive. The server itself can write one while it runs. A
backup restore refuses a backup whose own file is past 4 MiB
(`409 backup_unreadable`, issue #5065). Its `detail` says so when that restore
read the archive; a backup the integrity sweep marked `unreadable` first is
refused without one. The restore re-applies this server's port, RCON keys and
resource pack to the file, and the server's next start writes its port, RCON
and resource-pack lines before and after the file's other lines, with a fresh RCON
password (issues #4769, #5050). Either can take a file near
4 MiB past it, so the restore refuses such a backup too, before it publishes, with the same answer and a
`detail` saying so; that backup is not marked `unreadable` (issue #5115).
The upload
may be as large as the export of such a server in data deflate cannot shrink:
8 GiB, plus 8 MiB, plus 2 KiB for each member, 8,618,803,200 bytes. A larger
upload, an archive past either cap, one whose zip directory is larger than
10,000 members' (2 KiB each), and one whose root `server.properties` is over
4 MiB, the most the Worker reads, are refused (`413 file_too_large`) before
the server is created (issue #4988). So is one whose `server.properties` the
platform keys would take past 4 MiB, as the import and the server's first
start write them (issue #5115).
The files upload's extract keeps its 512 MiB. The export writes a file of 2 GiB or more, and one deflate could take
past 2 GiB, in zip64 form; before, the download broke off at such a file, and
so did a folder download.

An export carries the working set's files, the server's type and version, its
`config` settings and backup retention policy, its plugin rows (below), the
jars of its client-only mods, and its schedules when the exporter may read
them.

The new server's `config` is the source's (issue #4988): `memory_limit_mb`,
`cpu_millis`, `snapshot_interval_seconds` and the server.properties overrides,
whose values the archive's `server.properties` holds as well. The keys only a
start writes (`resolved_jar_sha256`, `resolved_jar_source`,
`delivered_jar_sha256`) are not carried. A value this deployment refuses, where
a create would answer 422, is dropped, and the import logs a `WARNING` naming
the key: a `memory_limit_mb` over `memory_limit.max_mb`, a
`snapshot_interval_seconds` under `snapshot.min_interval_seconds`, and any
`backup_interval_hours`, `memory_limit_mb`, `cpu_millis` or
`snapshot_interval_seconds` of a bad shape or out of range. A
`server.properties` key the platform manages (`server-port`, `enable-rcon`,
`rcon.port`, `rcon.password` and the four resource-pack keys) is dropped from
`config` the same way, with the same `WARNING`. A dropped
`memory_limit_mb`, or one the source never had, becomes the deployment default
(`memory_limit.default_mb`, CONFIGURATION.md Section 5.9; with no default it
stays unset, and the server runs under `memory_limit.max_mb` when that is set
and with no limit otherwise), and a dropped `cpu_millis` or
`snapshot_interval_seconds` is unset. A backup retention policy with a count
over 10,000, the most a policy write takes, is dropped the same way, and the
new server has none. An archive from before these keys gets the defaults.

The export carries the server's schedules only when the exporter holds
`schedule:read` on the server as well as the `file:read` the export needs
(issue #4988). A schedule holds console commands and warning text, which the
API otherwise shows only behind `schedule:read`, so the check is made for the
same user at the grant mint and again at the download. Without it the
descriptor has no `schedules`, and the new server gets none.

The new server gets a schedule for each of the export's (issue #4988), with
its name, action, cadence, timezone, command, warning steps and backup
`only_when_running`, and every one **disabled**, whether or not it was enabled
on the source: the copy starts, stops, backs up or sends nothing on the
source's timetable until someone enables a schedule. Each is held to the rules
a schedule create holds its request to, and an archive with one they refuse,
two of one name, or more than 1,000 is refused (`422
invalid_export_metadata`) before the server is created. The schedules are
added in the transaction that adds the server, so a failure leaves neither.
They have no author and no run history: the source's are not carried. The
import needs `server:create` only, not the schedule permissions a create of
each would: the schedules are the new server's own, and disabled.

A schedule saved before one of those rules existed still exports, and the
import then refuses the whole archive (`422 invalid_export_metadata`). Such a
schedule has a name over 100 characters, a warning at or past its interval, a
warning message over 1,442 bytes, a command over one console line of 1,446
bytes (issue #3363), a cron expression over 1,024 characters (issue #5095), or
a cron expression that never fires. No request can save one today. Editing the
schedule on the source server so that it meets the rule, or deleting it, and
exporting again fixes it.

A server made by import does not get these from the source server:

- the resource-pack assignment (import clears the resource-pack keys in
  `server.properties`);
- whether each schedule is enabled, its author and its run history (above);
- backups;
- the jar of a client-only mod, whose row the copy still has, when:
  - the source's plugin cache no longer holds it. The export logs a `WARNING`
    naming the row by its id;
  - the source's row names no cached jar and its working set holds none. The
    export logs nothing;
  - the archive was exported before exports carried these jars (#5750). The
    copy's row names no jar even where the importing deployment's plugin cache
    still holds it, since an import takes a row's hashes only from a jar in the
    archive (#5775). Export the source server again, or remove the mod from the
    copy and install it again;
  - the importing deployment has no plugin cache (the `fs` storage backend);
  - the importing deployment's plugin cache is down during the import. The
    import answers 201 and logs a `WARNING` naming the jar, and its row names
    no cached jar. No restore brings the jar back, since the working set never
    held it, and an export of the copy leaves it out in turn. Delete the copy
    and import the archive again, or remove the mod and install it again;
- empty directories: the archive holds files only;
- a file or directory whose own name carries a C0 control character or DEL, a
  directory with everything below it. The API's reads refuse such a path, so
  the export leaves it out and logs a `WARNING` naming it (issues #4814,
  #4991);
- a file or directory whose name is not UTF-8, a directory with everything
  below it. A ZIP names its members in UTF-8 only, so the export leaves it out
  and logs a `WARNING` naming it (issue #4586);
- a root `export_metadata.json` of the working set's own. The descriptor takes
  that name, so the export leaves the file out and logs a `WARNING` naming it
  (issue #4539). Rename it before the export to keep it;
- when the descriptor would pass the 2 MiB the import reads (below), metadata
  of the largest plugin rows, largest first and no more than it takes. First
  the versions of the ids a row provides: the copy reads them as unknown, so
  no range finding is made on them. Once every row has given those up, its
  dependencies and Minecraft versions, with the findings they made. Last, once
  every row has given those up too, its mod id and the ids it provides: in the
  copy, a catalog dependency the source met through one of them reads as
  missing, and what matches a row by its mod id, Geyser detection among it,
  no longer matches that row. The export logs a `WARNING` for each row and
  step, naming the row by its id (issue #5020). A descriptor still past 2 MiB
  once every row has given these up is refused (above).

### Export format (`format: 1`)

`export_metadata.json` lives at the root of the ZIP and carries the fields
below. An export extracted and zipped again inside one folder still imports as
an export: the import reads the server from that folder
([An archive from elsewhere](#an-archive-from-elsewhere)).


| field         | meaning                                              |
| ------------- | ---------------------------------------------------- |
| `format`      | the format version — `1`                             |
| `name`        | the source server's name (informational; import uses the request name) |
| `mc_edition`  | the Minecraft edition (`java`)                       |
| `mc_version`  | the Minecraft version                                |
| `server_type` | the server type (`vanilla` / `paper` / `fabric` / `forge` / `neoforge`) |
| `exported_at` | the export timestamp (ISO 8601, UTC)                 |
| `config`      | the server's `config`, less the keys only a start writes; optional, `{}` when absent |
| `backup_retention` | the server's backup retention policy (`{"keep_last": N}` or `{"daily": D, "weekly": W, "monthly": M}`), or `null`; optional |
| `schedules`   | the server's schedules, each with the fields of a schedule create's request (`name`, `action`, `cron`, `interval_seconds`, `timezone`, `command`, `warning_steps`, `only_when_running`) and `enabled`; written only for an exporter who holds `schedule:read`; optional, `[]` when absent. The import reads no other field, `enabled` included |
| `plugins`     | the server's plugin and mod rows (file path, name, source, version, checksums, enabled state, metadata); import creates a row for each |

A client-only mod's jar is no file of the working set: it is in the plugin
cache only. The archive carries it as `export_client_mods/<jar name>`, and the
import stores it in its deployment's plugin cache, not in the new working set.
A working-set file of such a name is left out, as an `export_metadata.json` is.
These members count toward the limits of 10,000 members and 8 GiB.

On import the `format` field must equal `1`, and `server_type` / `mc_version` are
re-validated against the version catalog (the same check `create` runs), so an
unsupported type is rejected. The `export_metadata.json` member
itself is never written into the new working set. The import reads at most
2 MiB of it, about 1,350 plugin rows of the mean size measured among the 388
most-downloaded server-side mods and plugins on Modrinth, or 165 of the
largest (issue #5020), and at most 4,000 plugin rows,
more than 2 MiB holds at the smallest row the export writes. It refuses a
larger one (`422 invalid_export_metadata`). It refuses the same way a
`config` that is not an object, is over 64 KiB as
[`../app/DATABASE.md`](../app/DATABASE.md) Section 7 measures it, nests more
than 8 levels, or
holds a `null`, a NaN or an infinity, a NUL or a lone surrogate, and a
`backup_retention` that is not `null` or one of the two policy shapes. A
`config` within those bounds takes at most about 0.72 MiB of the 2 MiB. It
refuses the same way more than 1,000 `schedules`, and a schedule a schedule
create would refuse (an unknown action, a cadence that is not one cron
expression or one interval of 60 seconds to 2,147,483,647, a cron expression
over 1,024 characters, refused before it is parsed, or one that does not
parse or never fires in its timezone, an unknown timezone, a
payload its action does not take, a name over 100 characters, a command over
one console line), or
that shares its name with another (issue #4988). 1,000 schedules took about
0.06 ms each of the import's event loop on PostgreSQL.

### An archive from elsewhere

The import also takes a ZIP of a server folder or of a world that this system
did not export (issue #4988). Such an archive has no `export_metadata.json`,
so what it is comes from two more multipart fields, `server_type` and
`mc_version`, or, for a field the request leaves out, from the archive itself
([What is detected](#what-is-detected)). Either passes the same checks a
create's does. The edition is Java's.

**Where the server is.** The import reads the server from R: the ZIP's single
top-level folder when the ZIP's root holds no file and exactly one folder
other than `__MACOSX`, and the ZIP's root otherwise. A folder entry counts, and
names are compared byte for byte. Every member below R is written at its path
relative to R, and every member outside R is left out. The descriptor is the
`export_metadata.json` at R. So a folder zipped with the Finder or Explorer,
which puts the folder at the top, imports as the same folder zipped from
inside, and so does an export zipped again that way.

**What it is.** With no descriptor at R:

| R holds | The import |
|---|---|
| `server.properties` | writes the server folder as it is |
| `level.dat`, and no `server.properties` | writes it under `world/`, the default `level-name` |
| neither | refuses it, `422 unrecognized_archive_layout` |

A root `__MACOSX/` is left out of either. An archive with a descriptor sent
with either field is `422 descriptor_present`: an export names its own type
and version. With no descriptor, a field the request leaves out and the
archive does not tell is `422 missing_server_type` or `422 missing_mc_version`.
Each is refused before the server is created, in this order: an archive that
does not read, the descriptor and the fields, the layout and the type, every
member, and last the version, which is read from the members once they are
judged.

**The guards.** Every check the import makes on a member is made on the path
it is written at, below R and under `world/` for a world: the root
`server.properties` path, the reserved `.mcsd_generation` names, the path and
member-name rules (`docs/app/STORAGE.md` Section 6), and no path both a file
and a folder. A link or special member, an absolute path and a `..` are
refused as before, wherever they are in the ZIP.

**What it keeps.** Every file below R is kept, `eula.txt`, `server.jar` and
`libraries/` included: the Worker replaces `server.jar` at every start and
installs Forge or NeoForge again when its installer differs. The `server.properties` gets
this server's port and RCON keys and loses the resource-pack keys, as an
export's does, and a world gets one holding the platform's keys only, as an
export with none does. The new server's `config` is that of an export from
before the `config` key: the deployment's default memory limit, if one is set,
and nothing else. It gets no schedules and no backup retention policy.

**Plugin rows.** Each `.jar` or `.jar.disabled` directly in the type's content
directory (`mods/` or `plugins/`) gets a row, as a backup restore gives a jar
with none (issue #1336): its manifest parsed, its enabled state from its name,
and its catalog origin found by its SHA-512 among the rows of the importing
community's servers, or `unknown` when none matches. A Geyser among them gets a Bedrock port; with
none free the import is `503 bedrock_port_range_exhausted`, and the server stays
`creation_incomplete`. A
jar whose manifest says it is for clients only stays in the working set, and
its row says `both`: the server the folder comes from had it there, and Fabric
does not start a server whose mod needs it without it. Each jar is read whole,
so one over 512 MiB, the plugin upload's cap, is refused
(`413 file_too_large`) before the server is created. A jar that cannot be read
once the files are written is `503 seed_failed`, and the server stays
`creation_incomplete`: it cannot start or be exported, so delete it and import
the archive again.

#### What is detected

A field the request leaves out is detected from the archive. A field the
request sends is used as it is, whatever the archive says.

**The type** is read from the names of the files below R, and only for a
server folder: a world does not say what ran it. The first row a name matches
decides:

| A file below R | The type |
|---|---|
| under `libraries/net/neoforged/neoforge/`, `libraries/net/neoforged/forge/` (NeoForge 1.20.1), `libraries/net/neoforged/fancymodloader/` or `libraries/org/quiltmc/quilt-loader/`, or `quilt-server-launch.jar` | not detected: NeoForge, whose type the request names, or Quilt, which the platform does not run |
| under `libraries/net/minecraftforge/forge/`, or a root `forge-*.jar` | `forge` |
| `fabric-server-launcher.properties`, or under `libraries/net/fabricmc/fabric-loader/` | `fabric` |
| `bukkit.yml` | `paper`; Spigot and Purpur write it too |
| a `.jar` or `.jar.disabled` anywhere in `mods/` or `plugins/` | not detected |
| none of these | `vanilla` |

**The version** is `Data.Version.Name` in the world's `level.dat`: the
`level.dat` of the folder that `level-name` in the archive's
`server.properties` names, `world` without one, and the world's own for a
world. A world saved before Minecraft 1.9 has none. The name then passes the
version check a given one does, so a snapshot's, or one the catalog does not
list for the type, is `422 unknown_version`: pick the type and a version
and import again.

`level.dat` is the uploader's, so its reader is bounded: it reads that one
file, at most 16 MiB of it, inflates at most 16 MiB, follows at most 512
levels of nesting and passes at most 1,000,000 tags, keeping no value but the
name. A file past a bound, one that is not gzip, is cut short, or holds an
unknown tag or a negative length, and a Bedrock `level.dat`, give no version.
Detection runs on the archive-validation pool. The `level.dat` files measured
at the reader's bounds held it for at most 0.61 s. Finding `level-name` first
parses `server.properties`, which the 4 MiB bound on that file holds: a
4 MiB line of non-ASCII text took about 2.5 s.

**Known limits.**

- It takes a Java server only. A Bedrock world holds a `level.dat` too, so with
  the fields given it imports as a world, which a Java server cannot load.
  Without them it is refused, as neither is detected.
- `server-ip` is not a platform-managed key, so the imported
  `server.properties` keeps the old host's value. An address the container
  does not hold can stop the server binding its port: clear the key in the
  Files tab before the first start.
- A member name that the ZIP does not flag as UTF-8 is read as CP437, so a
  tool that writes names in the system code page garbles every non-ASCII name.
  A world's own top-level folder is replaced by `world/`, so its name does not
  matter. In a server folder a non-ASCII name inside it is stored garbled: a
  `level-name` in Japanese no longer matches its folder, so the version is
  not detected from it and the server makes a new world, and a long name can
  pass 255 bytes garbled and be refused (`422 name_too_long`). This system's
  export flags its names.
- A ZIP written with `\` as its separator, as some Windows tools write one,
  holds names with `\` in them, which the platform stores as they are: `\`
  is an ordinary name character. Such an archive matches no layout, unless
  its root files do, and then imports flat.
- The source's Forge or Fabric loader build is not kept: the platform runs the
  build its catalog resolves for the Minecraft version.
- A server imports with any number of jars, but its export is refused once
  its `export_metadata.json` would pass 2 MiB even after its plugin rows give
  up what they may (409 `export_metadata_too_large`, above). Each row this
  import gives a jar holds the jar's SHA-512, and with the plugin cache its
  SHA-256, and took 706 to 818 bytes of the descriptor in the jars measured,
  so such a server stops exporting at 2,563 to 2,970 jars.

## 12. Relay (game ingress)

The relay lets players join at `<slug>.<base_domain>` (e.g.
`amber-falcon-42.mc.example.com`) with no port number and no client mods, and
it keeps the Worker's IP off the internet — including when the Worker runs
behind NAT. See `docs/app/RELAY.md` for the full design.

The relay is **opt-in**: the `relay` compose profile is inactive by default.
Enable it only when you have a public
IP for the relay host and a wildcard DNS record in place.

### DNS setup

Create one wildcard `A`/`AAAA` record pointing to the relay host's public IP:

```
*.<base_domain>    A    <relay public IP>
```

Example: `*.mc.example.com → 203.0.113.7`. Server create/rename/delete never
touches DNS; the hostname-to-server mapping lives entirely in the database.
The relay's game listener binds port **25565** — which makes player joins
port-less.

### TLS material (tunnel listener)

The relay's tunnel listener (port 25665) always requires TLS. A self-signed
certificate is fine: the relay advertises the CA PEM to Workers in-band via the
`Register` → `TunnelDial` flow, so Workers need no extra configuration.

Generate a self-signed cert once on the host and place both files in a
directory you own (set `MCD_RELAY_TLS_DIR` in `.env` to this path):

```sh
mkdir -p /etc/mcsd/relay
chmod 755 /etc/mcsd/relay    # must be traversable by the container user (uid 10001)
# Replace <tunnel-host> with the hostname part of MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT
# (`relay` for the in-compose worker; e.g. relay.example.com for one on another
# host). The SAN must match the host the Worker dials — Go ignores CN and
# requires a matching DNS or IP SAN.
# For a raw-IP endpoint use: -addext "subjectAltName=IP:<addr>"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 \
  -keyout /etc/mcsd/relay/tunnel-key.pem \
  -out    /etc/mcsd/relay/tunnel-cert.pem \
  -days 3650 -nodes \
  -subj "/CN=mcsd-relay-tunnel" \
  -addext "subjectAltName=DNS:<tunnel-host>"
# The relay container runs as non-root (uid 10001), so the key must be
# world-readable. The key is self-signed and scoped to intra-cluster tunnel
# traffic, so 644 is acceptable.
chmod 644 /etc/mcsd/relay/tunnel-key.pem /etc/mcsd/relay/tunnel-cert.pem
```

**Directory permissions matter.** The relay container runs as uid 10001 (`USER
app` in the Dockerfile). The host directory bind-mounted at `/etc/mcsd/` must
be **traversable** by that uid — `chmod 755` (or at least `a+rx`). A directory
with mode `0700` (common when created by `mktemp -d` or under a
security-hardened default umask) blocks the non-root container user from
reaching the files inside, even if the files themselves are `644`.

The cert and key are bind-mounted read-only into the relay container at
`/etc/mcsd/` by `compose.yaml`.

If you have a publicly-issued tunnel certificate (signed by a public CA), set
`MCD_RELAY_TUNNEL_TLS_ADVERTISED_CA_FILE=system` on the `relay` service, under
`environment:` in a `compose.override.yaml` as for
[the scheduled-run drain](#an-api-stop-during-a-scheduled-backup), so the relay
advertises an empty CA bundle and Workers fall back to their system roots.
`compose.yaml` mounts no `relay.toml` (where the key is
`tunnel.tls.advertised_ca_file`) and forwards only the `MCD_RELAY_*` names it
lists, so a line in `.env` alone does not reach the relay.

### Enabling the relay profile

1. Add `relay` to `COMPOSE_PROFILES` in `.env`:

   ```sh
   # to run both object backend and the relay:
   COMPOSE_PROFILES=object,relay
   ```

2. Fill the relay keys in `.env` (see `.env.example` for descriptions):

   | Variable | How to get it |
   |---|---|
   | `MCD_API_RELAY__CREDENTIAL` | `openssl rand -base64 48` |
   | `MCD_API_RELAY__ENABLED` | set to `true` |
   | `MCD_API_RELAY__BASE_DOMAIN` | e.g. `mc.example.com` |
   | `MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT` | `relay:25665` for the in-compose worker; `<reachable-host>:25665` for a worker on another host |
   | `RELAY_CONTROL_BIND_IP` | leave unset (loopback) for the in-compose worker; the same reachable address for a worker on another host |
   | `MCD_RELAY_TLS_DIR` | host path to `tunnel-cert.pem` / `tunnel-key.pem` |

   `RELAY_CONTROL_BIND_IP` and `MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT` go together.
   `25665` is the Worker dial-back, not
   a player port, so `compose.yaml` publishes it on `127.0.0.1` by default: the
   in-compose worker reaches the relay over the `mcsd` network as `relay:25665`
   and never touches the host port, and the loopback bind is what keeps the
   dial-back out of reach of the Minecraft containers
   ([`../app/SECURITY.md`](../app/SECURITY.md) Section 6). Only a worker on
   another host needs the port off loopback — see
   [Section 8](#the-relay-tunnel-port-for-a-cross-host-worker). The
   three player-facing / Bedrock publications (`25565`, `25675/udp`,
   `19132-19231/udp`) are on every interface either way.

3. Bring the stack up:

   ```sh
   docker compose up -d
   ```

   Leave out `--build`, as step 4 of
   [Cloudflare Tunnel](#cloudflare-tunnel-recommended) explains.

### Single-host port collision

The relay binds `0.0.0.0:25565` for the game listener, overlapping the API's
default game-port allocator range (`25565..25664`). This is handled
automatically: when `relay.enabled=true` — which the relay setup above requires —
the allocator excludes the relay's published host binds (`relay.game_port`,
`relay.tunnel_port`) from the assignable range, so the first server created on a
single host is assigned `25566`. Only binds inside the range are
excluded; by default that is just 25565, since the tunnel's 25665 sits above
`range_end`. The exclusion covers auto-assignment, explicit `game_port` requests
(rejected as taken), and the free-port listings alike.

`MCD_API_PORTS__RANGE_START` (e.g. `25566`) is available as a fallback knob for
shifting the range; the documented single-host relay setup does not need it.

**Residual case:** the exclusion applies at assignment time only. A server
created *before* the relay was enabled keeps its `game_port`, so one already
holding 25565 still collides when the relay comes up — reassign its `game_port`
before enabling the relay.

### Reconciler grace after a worker or API restart

What players see through the relay after a restart depends on which container
was recreated:

- **`api` only** (e.g. a UI-only redeploy). The worker keeps its Minecraft
  servers running, and Java players already in a game stay connected (Bedrock
  players below). While the API is down, a new join gets "Dashboard
  unavailable". The API marks the servers `observed=unknown` as it stops, or at
  the latest at its startup reset, and once the API is up the relay answers
  the stopped-server status ("offline") until two things have happened.
  The worker has reconnected, under a backoff that doubles from 1 s to at most
  30 s with jitter, and its first status resync has reported each server it
  runs `running` again
  ([`../app/CONTROL_PLANE.md`](../app/CONTROL_PLANE.md) Section 4.1). And the
  relay has registered with the new API process, which it does every 60 s, or
  as soon as its connection is back when a registration failed during the
  outage. The reconciler skips the server while its worker is not connected,
  and once the resync reports it `running` there is nothing to send it.
- **`worker`** (any update that recreates it). Its servers go down. Players in
  a game through the relay drop when the old worker stops. When its session
  ends, the API marks its servers `observed=unknown`, and from then until each
  restarted server reports `running` the relay answers the stopped-server
  status. The Minecraft containers outlive the old worker, but the new worker's
  boot sweep stops and removes them before it registers. Its first status
  resync then reports `stopped` for each server whose containers the sweep
  removed ([`../app/CONTROL_PLANE.md`](../app/CONTROL_PLANE.md) Section 4.1),
  and the reconciler waits for that divergence to outlast a **grace window**
  before it re-dispatches the start.

Bedrock players already in a game stay connected on an `api`-only recreate
too. The API keeps each Bedrock tunnel's token only in memory, so the new API
process knows none of them, but the relay checks a token only when a tunnel
connects, and the worker's tunnels stay connected. Once the relay has
registered with the new API process and the worker's resync has reported a
server `running`, in either order, the API sends the worker a new token for
that server's tunnel, which keeps its connection and uses the token the next
time it reconnects. A tunnel whose connection drops before the new token
arrives cannot reconnect until it does, and Bedrock players cannot join that
server until then, up to about 60 s after the API is back
([`../app/BEDROCK_TUNNEL.md`](../app/BEDROCK_TUNNEL.md) Section 3). If the
new API process cannot send all the tokens at the relay's first registration,
for instance when the database fails or is slow, it sends the rest at the
relay's next one: within about 30 s when that registration failed, and 60 s
later when it succeeded. While the database stays too slow to send them all
within the 5 s the API gives each registration, each one sends those that fit
and leaves the rest to the next.

The grace is per-action:

- **Fast held-restart path** — a same-worker restart where the worker is back
  online **and** still holds a fresh-enough working set (its persistent scratch is
  at least as new as the last published snapshot) skips the destructive hydrate, so
  the re-dispatched start is command-only. This is the usual path after a worker
  recreate, since the scratch directory (`MCSD_SCRATCH_DIR`) is a bind mount that
  outlives the container. The start goes out once the **short**
  `reconciler.held_start_grace_seconds` (default **90 s**) has passed since the
  resync's report, on the reconciler's next tick. A tick starts
  `reconciler.interval_seconds` (default 60 s) after the previous one ends, so
  the start goes out 90 s to a little over 150 s after that report. The server
  is back once it has booted.
- **Slow hydrate / cross-worker path** — a `place_and_start` (orphan, may land on a
  different worker, always hydrates) or a same-worker start whose worker does *not*
  hold a fresh working set (hydrate will run) waits the full
  `reconciler.grace_seconds` (default **660 s ≈ 11 min**). That long grace is
  dominated by the hydrate budget and keeps the reconciler from racing an in-flight
  first dispatch and spawning a duplicate live instance on another worker, so
  it is **not** safe to shorten on these paths.

A server whose Minecraft container still runs can read offline in other cases
too. Whenever the server's worker is not connected, the relay answers it
stopped whatever its state, and the reconciler restarts nothing until the worker
is back. And a server whose container the boot sweep could not stop and remove
gets no report in the resync, so it keeps the `unknown` the end of the worker's
session left. The reconciler's start, sent once the grace has passed, is refused
(`UNAVAILABLE`) for as long as that container runs
([`../app/CONTROL_PLANE.md`](../app/CONTROL_PLANE.md) Section 7).

The stop side waits too. A server whose stop intent stands but which is still
assigned to a worker that has not re-registered yet is released, without its final
snapshot, no sooner than a full `reconciler.grace_seconds` after the API start
(issue #3916). A worker back within that window still gets the final snapshot or
the stop first.

Both knobs have boot-time safety floors (a warning, not fatal): `grace_seconds`
must exceed `max(hydrate_timeout + command_timeout, snapshot_timeout, stop_timeout)`,
and `held_start_grace_seconds` must exceed `command_timeout_seconds` (it only covers
a command-only start). Lowering `grace_seconds` below its floor reopens the
duplicate-start / stale-snapshot / stale-stop-replay races; prefer the (already
short by default) held path over shrinking the full grace.

The reconciler knobs (`INTERVAL_SECONDS`, `GRACE_SECONDS`, `BACKOFF_BASE_SECONDS`,
`BACKOFF_MAX_SECONDS`) are forwarded via `compose.yaml`; see `.env.example` for
their defaults and `api/src/mc_server_dashboard_api/config.py` for constraints
(`backoff_max_seconds` must be ≥ 600 to keep crash-loop damping effective).
`held_start_grace_seconds` defaults to 90 in the application and is set via
`MCD_API_RECONCILER__HELD_START_GRACE_SECONDS` (forwarded through
`compose.yaml` like the other reconciler knobs).

### Direct path vs relay path

| | Direct path (default) | Relay path |
|---|---|---|
| `relay.enabled` (API) | `false` (default) | `true` |
| Player address | `<worker host>:<game_port>` | `<slug>.<base_domain>` |
| `driver.container.game_bind_ip` | `0.0.0.0` (compose default) | `127.0.0.1` — no inbound game port needed |
| `MCD_WORKER_GAME_BIND_IP` in `.env` | unset (defaults to `0.0.0.0`) | `127.0.0.1` |
| Host firewall (worker) | game-port range open | nothing inbound on the Worker |

When the relay is enabled, set `MCD_WORKER_GAME_BIND_IP=127.0.0.1` in `.env`
so game ports bind only on loopback — under compose the Worker dials each
server's container by name over the `mcsd-servers` network, not a published
port, and no inbound game-port range is needed on the worker host. The relay
takes all inbound player traffic on port 25565; on a single host
the allocator keeps new servers off that port automatically (see
[Single-host port collision](#single-host-port-collision)).

The two paths are not mutually exclusive at the protocol level (a server is
reachable both ways while switching between them); `relay.enabled` governs whether the
relay control surface is active.

### Firewall summary (relay host)

| Port | Protocol | Direction | Purpose |
|---|---|---|---|
| 25565 | TCP | inbound | player game connections |
| 25665 | TCP | host-local (loopback) by default | Worker dial-back (TLS tunnel). Published on `${RELAY_CONTROL_BIND_IP:-127.0.0.1}`, so the in-compose worker (which dials `relay:25665` over `mcsd`) needs nothing inbound here. Open it — and set both `RELAY_CONTROL_BIND_IP` and `MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT` — only for a worker on another host (Section 8) |
| 25675 | UDP | inbound | Worker's Bedrock QUIC tunnel dial-back (`bedrock.tunnel_listen`) — only when the Bedrock gate is on |
| 19132-19231 | UDP | inbound | Bedrock player connections (`ports.bedrock_range_start..end` default window) — only when the Bedrock gate is on |
| 50051 | TCP | internal (`mcsd` and `mcsd-tunnel` only — not `mcsd-servers`) | gRPC control plane (not published) |
| 9090 | TCP | internal (`mcsd` and `mcsd-tunnel` only — not `mcsd-servers`) | API Prometheus exposition (not published; off unless `MCD_API_METRICS__ENABLED=true` — see Section 8) |
| 9090 | TCP | relay-local (loopback) | Relay Prometheus exposition + `/healthz` (off unless `MCD_RELAY_METRICS_ENABLED=true` reaches the relay, which `compose.yaml` does not forward from `.env`; binds `127.0.0.1` by default, RELAY.md Section 13). Same port number as the API's, above: distinct containers under compose, but a collision if both run natively on this host |

### Bedrock (Geyser)

Bedrock-edition players can join through the same relay, over a separate QUIC
tunnel and per-server UDP ingress (see `docs/app/BEDROCK.md` for the feature
overview and `docs/app/BEDROCK_TUNNEL.md` for the wire-level design). It builds
on the relay setup above (same tunnel TLS material; DNS needs one extra
record — see below) and needs these additional steps:

1. Add an **apex** `A`/`AAAA` record for the *bare* base domain, pointing at
   the relay host's public IP — **DNS-only (not proxied)**:

   ```
   <base_domain>      A    <relay public IP>
   ```

   The relay's wildcard `*.<base_domain>` covers Java's `<slug>.<base_domain>`
   join hostnames, but Bedrock's join address is the bare `<base_domain>`
   (routed by UDP port, no slug), and a wildcard does not match the apex. An
   HTTP(S) proxy (e.g. Cloudflare orange-cloud) must NOT be enabled on either
   record — it won't pass Minecraft's TCP or Bedrock's UDP. Without the apex
   record, Bedrock clients must connect by raw IP; the hostname fails with
   Bedrock's "Server address is not correctly formatted" (its message for a
   hostname it can't resolve).
2. Set `MCD_API_RELAY__BEDROCK_ENABLED=true` in `.env` (see `.env.example`) —
   this single flag also gates the relay's own Bedrock listener (see the
   Bedrock caveat in [Section 9](#9-upgrade)).
3. Open the two additional firewall rows above on the relay host: the Bedrock
   QUIC tunnel port (25675/udp) and the client-facing UDP window
   (19132-19231/udp, `compose.yaml`'s relay service already publishes both).
4. Bring the stack up (`docker compose up -d`), same as
   [Enabling the relay profile](#enabling-the-relay-profile).

No other configuration is required: installing Geyser (plugin catalog, from
Modrinth) and Floodgate (plugin catalog, from GeyserMC's download API — no
Spigot build on Modrinth) on a Paper
server through the normal plugin flow is what allocates its `bedrock_port` and
opens the tunnel on start (`docs/app/BEDROCK.md` "Activation").

#### UDP receive buffer (`net.core.rmem_max`)

For a Bedrock-enabled relay expecting load, raise the host's maximum UDP socket
receive buffer. On each bound Bedrock UDP port the relay requests a 4 MiB
receive buffer (`SO_RCVBUF`) so it can keep draining inbound RakNet datagrams
across a transient stall in its outbound QUIC send path, instead of letting the
kernel drop a burst for every flow on that port. On a default
Linux host `net.core.rmem_max` is ~208 KiB, so the kernel silently clamps the
4 MiB request and the enlargement has little effect — the relay logs a
`UDP receive buffer clamped below requested size` warning when this happens
(quic-go logs the same for the Bedrock QUIC tunnel socket). Mirroring quic-go's
[UDP Buffer Sizes](https://github.com/quic-go/quic-go/wiki/UDP-Buffer-Sizes)
guidance, raise the ceiling `net.core.rmem_max` (and the per-socket default
`net.core.rmem_default`) on the relay host:

```sh
sysctl -w net.core.rmem_max=7500000
sysctl -w net.core.rmem_default=7500000
```

Persist it across reboots with a drop-in such as
`/etc/sysctl.d/99-mcsd-relay.conf`. This only matters for Bedrock-enabled
relays under load: the relay's reader/sender decoupling already keeps one
congested flow from stalling the others regardless of buffer size, so leaving
`rmem_max` at its default is safe — just less resilient to inbound datagram
bursts.

#### Manual verification (real Bedrock client)

The e2e suite (`make bedrock-e2e`, `.github/workflows/bedrock-e2e.yml`) covers
the tunnel's data path against a fake Geyser responder — CI does not boot real
Geyser (a Modrinth/GeyserMC download would make it flaky) or join a real
Bedrock client. Verify those manually against a live deployment:

1. Enable the Bedrock gate (above) and confirm `GET /api/meta` reports
   `bedrock_enabled: true`.
2. Create a Paper server, install Geyser and Floodgate from the plugin catalog
   (see `docs/app/BEDROCK.md`), and start the server.
3. Confirm the server response carries `bedrock_address` / `bedrock_port` (also
   shown as a badge in the Web UI, `docs/ui/WEBUI_SPEC.md`).
4. From a machine that can reach the relay host, smoke-test the RakNet
   listener is actually answering before trying a real client — an Unconnected
   Ping/Pong round trip, printed as hex (replace `<host>`/`<port>` with the
   reported `bedrock_address`/`bedrock_port`):

   ```sh
   printf '\x01\x00\x00\x00\x00\x00\x00\x00\x01\x00\xff\xff\x00\xfe\xfe\xfe\xfe\xfd\xfd\xfd\xfd\x12\x34\x56\x78\x00\x00\x00\x00\x00\x00\x00\x01' \
     | timeout 3 nc -u -w2 <host> <port> | xxd | head -3
   ```

   A reply starting with byte `1c` is an Unconnected Pong — Geyser is up and
   reachable through the relay.
5. Join from a real Bedrock client: add a server at `<host>:<port>` (the
   reported `bedrock_address`/`bedrock_port`; no SRV record, the port must be
   typed). Expect Floodgate auth (no Java account) and, on an older Java
   server version, degraded compatibility unless ViaVersion is installed (see
   `docs/app/BEDROCK.md` "Limitations").

## 13. Server from a Modrinth modpack (`.mrpack`)

`POST /api/communities/{community_id}/servers/modpack` takes a multipart upload
of a Modrinth modpack, a `.mrpack`, and creates a fresh server from it (issue
#4987). `POST /api/communities/{community_id}/servers/modpack/catalog` does the
same for a pack picked on Modrinth: it takes the project and the version, and
the API fetches that version's `.mrpack` itself. The two read routes beside it,
`GET /api/communities/{community_id}/modpacks/search` and
`…/modpacks/projects/{project_id_or_slug}`, list the modpacks for Fabric or
Forge and a pack's versions. Each needs `server:create`, as create and import
do. A creation's request gives the `name`, `accept_eula` and
`memory_limit_mb`; the game port and the slug are assigned as for an import.

What a creation installs:

- The server's type and version are the pack's. A pack for Fabric
  (`fabric-loader`) makes a `fabric` server, and one for Forge (`forge`) a
  `forge` server, at the pack's Minecraft version. A pack for any other loader,
  Quilt and NeoForge among them, for none, or for two is refused (`422
  unsupported_modpack_loader`).
- The loader build is the platform's. The server runs the build the platform
  resolves at each start, not the one the pack names; the answer shows the
  pack's (`modpack.loader_version`). A mod that needs a newer Forge build than
  the recommended one stops the server at its start, with the loader's own
  error in the server's log.
- A jar directly in `mods/` becomes a plugin row: `modrinth`, with its project
  and version, when Modrinth knows the jar's SHA-512, and `unknown` when it
  does not. A jar that the pack's `env` or its Modrinth project marks
  unsupported on a server is a row with side `client`: cached and listed in the
  Plugins tab, but not deployed. The side control deploys it if that was wrong.
  Any other file the pack lists is a plain file of the working set, except a
  client-only one, which is not downloaded.
- `overrides/` and then `server-overrides/` are copied over those files;
  `client-overrides/` is not used. The pack's `server.properties` has its
  `server-port`, `enable-rcon` and `rcon.port` replaced with the server's and
  its resource-pack keys cleared, as an import's does. An `rcon.password` it
  sets stays in the file until the server's first start writes a fresh one.
  Its `eula.txt` is not written: the EULA is accepted only through
  `accept_eula`.

**Downloads.** Each file is fetched from `cdn.modrinth.com` over HTTPS, one at
a time, and checked against the SHA-512 the pack gives. A jar the plugin cache
holds is taken from it instead, but only if Modrinth lists that SHA-512: any
other may be another community's own upload (#5780). A pack with a file on
any other host is refused before anything is downloaded (`422
modpack_host_not_allowed`). The files are looked up on Modrinth's API by their
SHA-512 in bulk, 100 a request: the largest pack measured, whose index and
override jars hold 615 files, takes 7 hash lookups. The projects of the files
found are then looked up in bulk too, 100 a request, and with them, for each
jar found that becomes a plugin row, the projects its version requires or marks
incompatible. A file found anywhere else, such as one under `config/` or a jar
below `mods/sub/`, adds no such project. A pack picked on Modrinth costs one
more API request, the list of its project's versions, and its `.mrpack` is
fetched from the CDN first, under the same rules as the pack's files and
checked against the SHA-512 Modrinth gives for it. The fetches go through the
Modrinth client the catalog install uses, so the proxy variables are ignored
for them too (CONFIGURATION.md Section 2).

**Limits.**

| What | Limit | Refusal |
| --- | --- | --- |
| The `.mrpack` | 512 MiB. An upload's body adds 1 MiB of multipart envelope; a pack picked on Modrinth stops downloading there | `413 file_too_large` |
| Archive members | 10,000 | `413 file_too_large` |
| The zip directory | 10,000 members' (2 KiB each), judged before the archive is opened, as for an import | `413 file_too_large` |
| The archive, unpacked | 1 GiB | `413 file_too_large` |
| A jar in `overrides/` or `server-overrides/` | 512 MiB, the plugin upload's | `413 file_too_large` |
| A root `server.properties` | 4 MiB, also with the server's port and RCON settings written to it and once its first start writes them (#5125) | `413 file_too_large` |
| `modrinth.index.json` | 2 MiB | `413 modpack_too_large` |
| Files the index lists | 2,000 | `413 modpack_too_large` |
| A download URL | 8,192 characters | `422 modpack_host_not_allowed` |
| One downloaded file | 512 MiB | `413 modpack_too_large` |
| All downloaded files | 2 GiB | `413 modpack_too_large` |
| Fetching the pack's files, and the publish, together | 45 minutes | `502 catalog_upstream_failed` before the server is created, `503 seed_failed` after |

The 45 minutes keep the creation inside the hour after which the plugin-cache
GC reclaims a jar no row names, as the rows are added last. They are checked
between files, and one file's download ends at 10 minutes (CONFIGURATION.md
Section 2), so a creation can end up to that much later. A creation counts
toward the four archive uploads the API admits at a time, for its whole run.

**Storage backend.** The jars go into the plugin cache, which only the `object`
backend has. On `fs` and `remote-fs` both creation routes answer `503
plugin_cache_store_unavailable`, as every plugin install does there.

**The edge.** The creation is one request, which answers once the server and
all its files exist; a large pack takes minutes. Cloudflare Tunnel answers 524
when the API has not answered within 125 seconds, and refuses a body over
about 100 MB (Section 8). A pack picked on Modrinth is not a request body, so
only the 125 seconds apply to it. The API does not stop when the browser's
connection is lost, so the creation still finishes, and the server appears in
the list when it does. A refusal or failure after that point is only in the
API's log.
