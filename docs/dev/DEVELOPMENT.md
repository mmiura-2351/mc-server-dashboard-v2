# Development Workflow

Day-to-day developer workflow for this monorepo: prerequisites, first-time
setup, the common commands, where code lives, the import-direction rules, and
the proto regeneration loop.

This document covers the *mechanics* of working in the tree. The change process
(issues, branches, commits, pull requests, review, merge) is in
[`CONTRIBUTING.md`](CONTRIBUTING.md); the test-driven discipline is in
[`TESTING.md`](TESTING.md); behavioral guidance for writing code is in
[`../../AGENTS.md`](../../AGENTS.md).

The repo is three services, a web UI, and a shared contract: `api/` (Python),
`worker/` and `relay/` (Go), `webui/` (React/TypeScript), and `proto/` (the
buf control-plane module). A root `Makefile` provides unified commands that
fan out to the per-module tooling.

## 1. Prerequisites

Install these once on your machine. Toolchain versions are pinned per module
(see [`DEPENDENCIES.md`](DEPENDENCIES.md)).

| Tool | For | Install |
|---|---|---|
| [uv](https://docs.astral.sh/uv/) 0.14.0 | `api/` Python toolchain + dependencies (Python is pinned in `api/.python-version`) | per the uv docs; select the exact version |
| [Go](https://go.dev/dl/) ≥ 1.27.5 | `worker/` and `relay/` (minimum in each `go.mod`) | per the Go docs |
| [Node.js](https://nodejs.org/) `^24.15` or ≥ 26 (not 25) + npm 11.13.0 exactly | `webui/` build, lint, and test (npm pinned in `engines.npm` in `webui/package.json`; the Node floor comes from dependencies, below) | per the Node.js docs, then `npm install -g npm@<engines.npm>` unless the bundled npm is that version |
| [buf](https://buf.build) 1.70.0 | `proto/` lint + code generation | see [`../../proto/README.md`](../../proto/README.md) |
| GNU Make | the root unified commands | usually preinstalled; otherwise your OS package manager |

`webui/.nvmrc` pins only the Node major line (`24`), but the effective minimum
is raised by transitive dependencies (e.g. `jsdom`'s `^24.15.0` floor on the
v24 line) and enforced by `engine-strict=true` in `webui/.npmrc`. A stale 24.x
below 24.15 therefore fails `make bootstrap` hard at `npm ci` rather than
warning. So does any 25.x: the same ranges (`jsdom`'s is
`^22.22.2 || ^24.15.0 || >=26.0.0`) leave out the 25 line.

The same `engine-strict=true` holds npm to exactly the `engines.npm` version
in `webui/package.json`: `npm ci` refuses any other npm with `EBADENGINE`. The
npm bundled with Node is often a different version, so after installing Node
run `npm install -g npm@<engines.npm>`, as `webui/README.md`, CI and the image
do.

`golangci-lint` and the protoc plugins are **not** installed by hand — `make
bootstrap` fetches the pinned `golangci-lint`, and `make proto-gen` the pinned
protoc plugins, into the gitignored `worker/.bin/`.

`api/pyproject.toml` enforces the exact uv version above through
`tool.uv.required-version`; a different executable fails before changing the
lockfile. Docker and every `setup-uv` step use the same version. When Dependabot
bumps the Docker pin, update these pins and this prerequisite together;
`scripts/check_uv_pins.py` rejects drift in the local gate and unfiltered CI.
`uv lock --check` also runs in API lint and CI to validate the committed lock
with that version without re-resolving upgrades.

## 2. First-time setup

From the repo root:

```sh
npm install -g "npm@$(node -p "require('./webui/package.json').engines.npm")"  # the pinned npm (Section 1)
make bootstrap      # uv sync for api/, install pinned golangci-lint into worker/.bin, npm ci for webui/
make hooks-install  # point git at the checked-in hooks (.githooks/)
```

`make bootstrap` installs the `api/` toolchain from `api/uv.lock` and the Go
linter; uv also provisions the toolchain lazily on the first `uv run`, but
bootstrapping up front fails fast if the environment is wrong. The target also
runs `npm ci` in `webui/`, which fails unless npm is exactly the `engines.npm`
version (Section 1); the first line above installs that version.

`make hooks-install` sets `core.hooksPath` to `.githooks/`. The hooks then run
automatically:

- **pre-commit** — formats and lints the modules with staged changes. If
  auto-formatting modified a staged file, the commit aborts so you can review
  and re-stage.
- **pre-push** — runs the full `make check` gate. CI runs most of it, but not
  the three deploy helper suites in `make scripts-test`
  ([`CONTRIBUTING.md`](CONTRIBUTING.md) Section 4). A push that updates only
  tags skips it ([`RELEASING.md`](RELEASING.md)
  Section 4.3).

Do not bypass a failing hook with `--no-verify`; fix the cause and commit again
([`CONTRIBUTING.md`](CONTRIBUTING.md) Section 4).

## 3. Common commands

Run from the repo root. Each target fans out to all modules; the 90% path is
covered here.

| Task | Command | Does |
|---|---|---|
| Format all modules | `make format` | ruff format + `ruff check --fix` (api), `gofmt -w` (worker, relay), biome (webui) |
| Lint + typecheck | `make lint` | ruff, mypy, import-linter (api); gofmt-check, `go vet`, golangci-lint (worker, relay); `buf lint` (proto); biome + tsc (webui) |
| Test | `make test` | `pytest` (api), `go test ./...` + `worker-e2e-compile` (worker), `go test ./...` + `relay-e2e-compile` (relay), vitest (webui), `hooks-test` (the git hooks), `scripts-test` (`scripts/`) |
| Full gate | `make check` | every `lint` and `test` target, `webui-build`, the repo guards and the stub drift checks — the header of [`scripts/check_parallel.sh`](../../scripts/check_parallel.sh) lists each step; what pre-push runs, and CI most of it, not the deploy helper suites of `scripts-test` |
| Regenerate proto stubs | `make proto-gen` | regenerate the Go + Python control-plane stubs (Section 6) |
| Check proto stubs are current | `make proto-check` | regenerate and fail if the committed stubs drift |
| Regenerate webui OpenAPI client | `make openapi-gen` | regenerate `webui/openapi.json` + `webui/src/api/schema.ts` from the api routes |
| Check webui OpenAPI client is current | `make openapi-check` | regenerate and fail if the committed client artifacts drift |
| Install pinned local tooling | `make bootstrap` | golangci-lint into `worker/.bin`, `uv sync` for api, `npm ci` for webui |
| Install git hooks | `make hooks-install` | one-time, sets `core.hooksPath` |

With the hooks installed (Section 2) there is no need to run the full
`make check` by hand before pushing — pre-push runs it. Iterate with the
targeted subset instead ([`AGENTS.md`](AGENTS.md) Section 5).

`make check` writes one log per chain (`api.log`, `webui.log`, ...) to
`check-logs/` in the checkout's git dir (`git rev-parse --absolute-git-dir`),
so each worktree has its own. A new run moves the previous run's logs to
`check-logs.prev/` first, so re-running a red gate keeps the failing run's
logs; only that one previous run is kept. The api tests also write
`api-run-order.tsv` there: one tab-separated line per test, written as it
finishes — `worker` (`gw0`, ...), `outcome`, `duration` (seconds, setup, call
and teardown together) and the node id. The outcome is `passed`, `failed` or
`skipped` as the test's call reported it (so an xfailed test is `skipped` and
an xpassed one `passed`), `error` for a failed setup or teardown, or `crashed`
when the worker died mid-test. A crashed line counts only the phases that
finished, and its worker is `?` when the crash came during setup. A worker's
lines are in the order it ran its tests, which the dots-only console output
does not show. After a flaky failure, filter the file by the failing test's
worker to see what ran before it. A test that hangs until pytest-timeout's
120 s limit still gets a line (`failed`, or `error` when it hung in a fixture),
and the timeout's traceback dump is in `api.log`. Only a run killed from
outside leaves the tests still running without a line; the last line of each
worker then shows where it stopped. `argon2-canary.log` there is the argon2
canary's, which runs beside the api chain ([`AGENTS.md`](AGENTS.md) Section 3).

### Per-module commands

When you are working inside one module, its README has the full command list
(format/lint/test/build, run from that module's directory):

- `api/` — [`../../api/README.md`](../../api/README.md)
- `worker/` — [`../../worker/README.md`](../../worker/README.md)
- `relay/` — [`../../relay/README.md`](../../relay/README.md)
- `webui/` — [`../../webui/README.md`](../../webui/README.md)
- `proto/` — [`../../proto/README.md`](../../proto/README.md)

## 4. Where things live

The module boundaries and the Hexagonal layout are specified in
[`../app/ARCHITECTURE.md`](../app/ARCHITECTURE.md) Section 3 (module
boundaries) and Section 2 (the layering). A pointer map:

| Path | What | Reference |
|---|---|---|
| `proto/` | The buf control-plane contract (the bidi-stream service, command/event messages). No logic. | [`ARCHITECTURE.md`](../app/ARCHITECTURE.md) Section 3.1 |
| `api/src/mc_server_dashboard_api/` | The authoritative Python service. | [`ARCHITECTURE.md`](../app/ARCHITECTURE.md) Section 3.1 |
| `api/src/mcsd/` | Generated control-plane stubs (do not edit). | Section 6 below |
| `api/tests/` | pytest tests. | [`TESTING.md`](TESTING.md) |
| `worker/cmd/worker/` | Worker edge / wiring: the process entry point. | [`ARCHITECTURE.md`](../app/ARCHITECTURE.md) Section 2.1 |
| `worker/internal/domain/` | Pure core: entities, value objects, Ports. | quadrant: `domain` |
| `worker/internal/application/` | Use cases, depending on no layer but `domain`, and on the shared helpers `internal/nofollow` and `internal/javaproperties`. | quadrant: `application` |
| `worker/internal/adapters/` | Concrete Port implementations (drivers, clients). | quadrant: `adapters` |
| `worker/internal/controlplane/` | Generated control-plane stubs (do not edit). | Section 6 below |
| `relay/` | The Go game-ingress relay (hostname routing, Worker dial-back tunnel). | [`RELAY.md`](../app/RELAY.md) |
| `webui/` | The React SPA. | [`../../webui/README.md`](../../webui/README.md) |

The Hexagonal quadrants (`domain`, `application`, `adapters`, edge) and the Port
catalog are in [`ARCHITECTURE.md`](../app/ARCHITECTURE.md) Sections 2 and 5. On
the `api/` side the bounded contexts under `api/src/mc_server_dashboard_api/`
keep their own `domain/ application/ adapters/ api/` quadrants.

## 5. Import-direction rules

Dependencies always point inward to `domain`:

```
edge  →  application  →  domain  ←  adapters
```

`domain` depends on no other layer; `application` depends on no layer but
`domain`; `adapters` depend on `domain` (for the Port interfaces they
implement) and on external libraries; the edge wires concrete adapters to Ports
in one place. Each service also has shared helpers outside the layers. In
`worker/` they are `internal/nofollow` and `internal/javaproperties`, which
`application` and `adapters` import and `domain` does not. In `api/` they are
the root-level modules `archive_member`, `gc_pass`, `member_name`,
`name_characters` and `rfc3339`, which `domain` and `application` import. The
full rationale is in [`../app/ARCHITECTURE.md`](../app/ARCHITECTURE.md)
Section 2.2.

On the `api/` (Python) side,
[import-linter](https://import-linter.readthedocs.io/) checks part of these
rules. It is configured in `api/pyproject.toml`. Run it via the root gate or
directly:

```sh
make lint                  # runs import-linter as part of api-lint
cd api && uv run lint-imports   # just the import contracts
```

Each bounded context with a `domain` and an `application` carries its own
contracts — a layered contract (`domain ← application ← api`) plus
forbidden-import contracts that keep `adapters` out of `domain` /
`application` and keep that `domain` and `application` from importing another
context; a new context adds its own. The `api` and `adapters` packages may
import another context. The servers contract leaves out `audit`, so the
servers `application` imports the audit `domain`. `storage` has no `application` and no layered
contract: its contracts keep its `adapters` and the other contexts out of its
`domain` and `integrity`, and no contract covers imports between those two.
`dataplane` has only an `api` package and no contract. One more contract keeps
every context's `domain` and `application`, and storage's `integrity`, from
importing a root-level module other than the five shared helpers. No contract
limits `domain` to the standard library: only named packages are banned, such
as `grpc` and `mcsd` in fleet and `httpx2` in servers and versions.

On the Go side (`worker/` and `relay/`) the same direction is enforced by
golangci-lint's `depguard` linter, configured per module in
`worker/.golangci.yml` and `relay/.golangci.yml` and run by `make worker-lint` /
`make relay-lint` (both part of `make lint`). One rule per layer covers that
layer's non-test files. In `worker/`, the `domain` rule allows only the standard
library and other `domain` packages, so `domain` cannot import a shared helper.
The `application` rule denies `internal/adapters` and the generated stubs in
`internal/controlplane`, and nothing else: no rule limits `application` to
`domain` and the shared helpers. The `adapters` rule denies
`internal/application`. The edge, `cmd/`, has no rule of its own. One more rule
denies `internal/testsupport` to every non-test file outside it. An existing
violation that is not yet behind a Port is a narrowly scoped exception rule
naming the exact files, with a comment saying what has to move for it to go.

## 6. Proto regeneration

The generated stubs are **checked in** under each consumer so `api/`,
`worker/` and `relay/` build without a proto toolchain present:

- Go: `worker/internal/controlplane/`, and `relay/internal/genproto/` for the
  relay's two packages (`mcsd.relay.v1`, `mcsd.bedrocktunnel.v1`)
- Python: `api/src/mcsd/`

Never edit the generated stubs by hand. When you change `proto/`, regenerate
from the repo root:

```sh
make proto-gen
```

This drives buf (Go) plus `grpc_tools.protoc` (Python) with pinned generators;
the mechanics and version pins are in [`../../proto/README.md`](../../proto/README.md).

Freshness is enforced by a drift gate: `make proto-check` (run by `make check`
and the proto CI workflow) regenerates and fails if the committed stubs differ.
If it fails, run `make proto-gen` and commit the result.

A `proto/` contract change is one atomic change set that updates `proto/`,
`api/`, and `worker/` together — never merge a contract change that leaves one
side uncompiled or unimplemented
([`CONTRIBUTING.md`](CONTRIBUTING.md) Section 5).
