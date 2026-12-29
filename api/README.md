# api/

Authoritative API service for mc-server-dashboard v2 (Python), built on FastAPI
+ async SQLAlchemy + Alembic
([`docs/app/ARCHITECTURE.md`](../docs/app/ARCHITECTURE.md) Section 7.4). Each
bounded context follows the Hexagonal `domain / application / adapters / api`
quadrant layout (Section 2).

## Prerequisites

- [uv](https://docs.astral.sh/uv/) — manages the Python toolchain and
  dependencies. Use the exact version required by `tool.uv.required-version`
  in `pyproject.toml` (see [development prerequisites](../docs/dev/DEVELOPMENT.md)).
  The Python version is pinned in `.python-version`.

## Setup

```sh
uv sync
```

Installs the pinned Python and the dev toolchain into `.venv/`, resolving from
the committed `uv.lock`.

## Commands

Run from this directory (`api/`):

| Task | Command |
|---|---|
| Lint | `uv run ruff check .` |
| Format check | `uv run ruff format --check .` |
| Format (apply) | `uv run ruff format .` |
| Type check | `uv run mypy .` |
| Test | `uv run pytest` |
| Import contracts | `uv run lint-imports` |

### Test tmp dir

The test session sets `TMPDIR`, and with it pytest's basetemp, to `/dev/shm`
when that is a writable tmpfs with at least 1 GiB free (issue #3722). The
fs-backed storage tests fsync for real, and on a disk under load one fsync can
block for minutes; on a tmpfs it does not wait on the disk. Without such a
`/dev/shm`, for example in a container with the 64 MiB default, the default tmp
dir is kept. `MCSD_TEST_TMPDIR=<dir>` overrides both, e.g. `MCSD_TEST_TMPDIR=/tmp`
to run on disk. The pytest header prints the root in use (`tmp root: ...`).

pytest keeps its last three basetemps, as it does on disk. A full run peaks at
about 50 MiB and leaves about that much behind, so up to about 150 MiB of RAM
stays in `/dev/shm` until later runs replace it.

## Configuration

Configuration is read at startup with `defaults < TOML file < MCD_API_ env`
precedence (CONFIGURATION.md Sections 1–3). Secrets are env-only and masked in
logs. See [`../docs/app/CONFIGURATION.md`](../docs/app/CONFIGURATION.md)
Section 5 for the full key reference. A TOML config file is optional; point at
it with `MCD_API_CONFIG_FILE`.

## Run the dev server

The API needs a PostgreSQL database
([`tests/integration/README.md`](tests/integration/README.md) shows how to
start a scratch one in Docker), migrated to head, and a token signing key:

```sh
export MCD_API_DATABASE__URL="postgresql+asyncpg://mcsd:mcsd@localhost:5432/mcsd"
export MCD_API_AUTH__TOKEN__SIGNING_KEY=dev-signing-key-0123456789abcdef0123
export MCD_API_CONTROL__ENABLED=false
uv run alembic upgrade head
uv run uvicorn mc_server_dashboard_api.app:create_app --factory --reload \
  --no-proxy-headers
```

The signing key must be at least 32 bytes (CONFIGURATION.md Section 5.3).
`MCD_API_CONTROL__ENABLED=false` leaves out the control-plane gRPC listener,
which otherwise needs a Worker credential and a TLS posture. To run a Worker
against this API ([`../worker/README.md`](../worker/README.md), Running against
a local API), replace that line with:

```sh
export MCD_API_CONTROL__WORKER_CREDENTIAL=dev-secret
export MCD_API_CONTROL__TLS__INSECURE=true
```

The control plane then listens in plaintext on port 50051, and the API logs a
`WARN` at startup (CONFIGURATION.md Section 5.1).

`--no-proxy-headers` leaves the client address to `auth.proxy.*`, as the
image's entry point does (`serve.py`, SECURITY.md Section 4). Without it uvicorn
takes the address from `X-Forwarded-For` on a request from loopback.

Then `curl http://127.0.0.1:8000/api/healthz` — it returns `{"ok": true,
"database_reachable": true}`. The database must be reachable at startup:
without it the startup fails ("Application startup failed. Exiting.") and
nothing listens. If the database goes away after startup, the API serves on and
`/api/healthz` answers `{"ok": false, "database_reachable": false}` with HTTP
200.

## Migrations (Alembic)

The Alembic chain starts from an empty baseline revision and builds the full
schema from there (schema reference: DATABASE.md). The DB URL is read from the
same configuration the app uses, at the same precedence — the optional TOML file
named by `MCD_API_CONFIG_FILE`, overridden by `MCD_API_DATABASE__URL` — not from
`alembic.ini`.

```sh
uv run alembic upgrade head        # apply migrations
uv run alembic revision -m "..."   # author a new migration
```

## Layout

```
api/
├── src/mc_server_dashboard_api/   # package source (src-layout)
│   ├── app.py dependencies.py …   # edge: app factory, DI wiring, config, logging
│   ├── core/                      # bounded context: health + infra
│   │   ├── domain/ application/   # pure core + use cases (Ports only)
│   │   └── adapters/ api/         # DB adapter + HTTP router
│   ├── identity/ community/ servers/ fleet/ versions/ audit/   # bounded contexts, same quadrants
│   ├── storage/                   # bounded context: domain/ adapters/ and integrity/ (archive/region probes)
│   └── dataplane/api/             # the API-terminated HTTP data plane (transfers); api quadrant only
├── src/mcsd/                      # generated control-plane stubs (do not edit)
├── migrations/                    # Alembic env + versions
└── tests/                         # pytest tests (unit) + tests/integration
```

The `src/mcsd/` tree is the generated gRPC control-plane contract (package
`mcsd.controlplane.v1`). It is checked in; regenerate with `make proto-gen` from
the repo root (see [`../proto/README.md`](../proto/README.md)). It is excluded
from the ruff/mypy gates as machine-generated code.

Import-direction contracts (import-linter, configured in `pyproject.toml`)
check part of the dependency rules in ARCHITECTURE.md Section 2.2. Each context
with a `domain` and an `application` has a layered contract
(`domain ← application ← api`), a contract that keeps its own `adapters` out of
its `domain` and `application`, and one that keeps that `domain` and
`application` from importing another context (the `servers` one leaves out
`audit`). One more contract keeps every context's `domain` and `application`
from importing a root-level module other than the shared helpers that
Section 2.2 names. The contracts let `api` and `adapters` import another
context, and let `api` import `adapters`. How `storage` and `dataplane` differ,
and what no contract checks, are in
[`../docs/dev/DEVELOPMENT.md`](../docs/dev/DEVELOPMENT.md) Section 5.
