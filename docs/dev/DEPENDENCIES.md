# Dependency Policy

How v2 takes on and updates third-party dependencies. This document fixes the
*policy* and names the concrete mechanisms that enforce it: lockfile commands
(Section 2), cooldown enforcement (Section 3), and the automated updater
(Section 6).

> **Three language ecosystems, plus images and actions.** `api/` is Python;
> `worker/` and `relay/` are Go; `webui/` is Node. Container base images
> (`docker`), the compose service images (`docker-compose`) and the CI actions
> (`github-actions`) are dependencies too, tracked by the same updater
> (Section 6). The policy below applies to all of them; where a rule is
> expressed per-tool, each ecosystem's section states its own form.

## 1. Pinning style

- **Direct runtime dependencies** are constrained so compatible updates flow in
  but a **major (breaking) bump is always explicit and PR-reviewed**.
  - Python (`api/`): a version range that admits minor/patch and caps the next
    major (for a `0.x` library, cap the next minor, since `0.x` may break on a
    minor bump).
  - Go (`worker/`, `relay/`): a major version is part of the module import
    path, so a major bump is inherently a separate, explicit change;
    minor/patch updates are selected by the module graph.
  - Node (`webui/`): caret ranges (`^x.y.z`), which admit minor/patch and cap
    the next major (for a `0.x` library, the next minor). The dev dependencies
    take them too, except `@playwright/test`, which is pinned exactly.
- **Dev / tooling dependencies** (linters, test runners, type checkers, build
  helpers) are kept current with lower-bound-style ranges that still **cap the
  next major** (e.g. `mypy-protobuf<6`, `pytest-asyncio<2`, `pytest-timeout<3`):
  staying current is cheap, but a major bump is reviewed explicitly like any
  other. A range may carry a tighter **temporary cap** when the 7-day cooldown
  (Section 3) excludes the newest release; that cap is lifted once the release
  ages out of the cooldown window.
- **Transitive dependencies** are not declared by hand; they are pinned in the
  lockfile, which is the single source of truth.

## 2. Lockfiles

- Each ecosystem commits its lockfile (`api/`: `uv.lock`; `worker/` and
  `relay/`: `go.sum` with `go.mod`; `webui/`: `package-lock.json`). Lockfiles
  are the reproducibility boundary and must be committed. (`go.sum` is
  generated, and from then on committed, only once the module has external
  dependencies; a dependency-free module has only `go.mod`.)
- Reproducible installs resolve from the lockfile; routine updates regenerate it
  through the ecosystem's own command: the policy-aware Python lock refresh
  (Section 6), `go get` /
  `go mod tidy` (worker, relay), `npm install` / `npm update` (webui).

## 3. Supply-chain cooldown

To mitigate maintainer-account takeover, typosquatting, and compromised
releases — which can take several days to detect and retract — **do not adopt
any release published within the last 7 days**. Holding a 7-day window absorbs
most public-incident timelines.

- The cooldown applies to **every** ecosystem.
- It is enforced at the automated-update layer: `.github/dependabot.yml` sets
  `cooldown: {default-days: 7}` on every ecosystem, so Dependabot never opens a
  version-update PR for a release younger than 7 days. Python's weekly lock
  refresh and ordinary Dependabot helper resolutions also apply uv's
  `--exclude-newer` with an exact UTC timestamp seven days before the run. This
  covers newly selected direct and transitive packages. An already-locked fresh
  version is retained exactly, so a routine update cannot roll back a reviewed
  security fix or use that exception to introduce a different young version.
  Security helper resolutions omit this cutoff. No permanent cutoff is placed
  in `pyproject.toml`, so security resolutions remain exempt.
- It is also enforced at **merge time** as a backstop to the opening-side
  `cooldown` setting. The `supply-chain-cooldown` workflow
  (`.github/workflows/supply-chain-cooldown.yml`, driving
  `scripts/supply_chain_cooldown.py`) reads the names of each Dependabot PR's
  bumped packages from its commit trailer, and the versions the PR adopts for
  them from the changed manifests at its immutable merge-base and head
  revisions. For npm
  `package-lock.json` and Python `uv.lock` changes, it also compares the resolved
  package sets at those revisions and checks every newly adopted external
  version, including transitive packages absent from the trailer. Root and local
  packages are excluded; unchanged or removed versions add no checks. Duplicate
  registry packages are checked once, including canonically equivalent Python
  names. Newly adopted sources must be identifiable as public npm or PyPI
  releases; npm tarball URLs must match the declared package name and version
  before a release can be checked or deduplicated. Unsupported or missing
  sources fail closed. Other ecosystems check only the packages the trailer names.
  It then looks up each release's publish date
  in the upstream registry (PyPI, npm, `proxy.golang.org`, GitHub Releases for actions and
  `ghcr.io` images, Docker Hub for Docker Hub images), and posts a
  `supply-chain-cooldown` commit status: `failure` (plus a `supply-chain-cooldown`
  label) while any release is younger than 7 days, `success` once it ages out.
  Missing manifest evidence and unsupported formats fail closed;
  unrecognized Dependabot ecosystem branches also fail closed. Native `uv`
  branches use the same Python manifest, `uv.lock`, and PyPI checks as `pip`.
  Security updates retain the exemption in Section 4 regardless of ecosystem.
  The versions in the trailer do not decide, because Dependabot can move a branch
  to a newer release and leave the older version in its commit message. The gate
  reads head manifests through the GitHub API as data, without checking out or
  executing head code. For pip requirement-only updates, which do not move
  `uv.lock`, it checks a raised floor, and the trailer's version when a widened
  upper bound newly admits it. An action is pinned to a SHA, which names no
  release, so the trailer's version must resolve to that SHA; a trailer that
  names another version fails closed.
  The trailer names a container image without its registry host, so the gate
  recovers the host from the changed head manifest's `FROM` / `image:` reference.
  A daily schedule re-runs it so releases unblock after aging out with no new commit.
  `supply-chain-cooldown` is a required status check on `main` alongside `check`,
  which is what makes it enforceable rather than advisory.
- Because it is required, the workflow runs for **every** PR, not only
  Dependabot's: a required commit status is satisfied only by being posted, and a
  skipped job posts nothing, so a PR whose status never arrives can never merge.
  A non-Dependabot PR adopts no Dependabot-managed pin, so it gets an immediate
  `success` pass-through ("Not a Dependabot PR").
- **Security updates bypass the cooldown** (see Section 4); a known-exploited
  vulnerability outweighs the supply-chain risk window. The merge-time gate
  detects them from the advisory reference (GHSA id) Dependabot emits and lets
  them pass immediately; this relies on Dependabot alerts being enabled, without
  which Dependabot opens no security-update PRs.

When a cooldown bypass is required outside a security update, document the reason
(advisory link / rationale) in the PR.

**Docker Hub images use the tag's latest push date** (owner decision in #2902).
The merge-time gate reads `tag_last_pushed`, falling back to `last_updated`,
rather than the upstream software's release date. A same-version image rebuild
restarts the 7-day window: changed image artifacts, including base layers,
should have time for problems to surface even when the software version stays
the same. Repeated pushes can therefore delay adoption indefinitely, and a PR
that passed yesterday can fail a later cooldown check. This unpredictable wait
is an accepted cost of the policy.

The cooldown does not make a tag immutable. A subsequent build or pull can
resolve the same tag to different bytes without a PR, so passing the gate does
not guarantee that those later bytes were reviewed or aged for 7 days. Retaining
this policy accepts that limitation; it does not provide the reproducibility or
security coverage of digest pinning. The existing CI digest pins in Section 6
remain separate from these mutable deployment and base-image tags.

## 4. Security updates

Dependabot alerts and Dependabot security updates are **enabled** for this
repository (owner decision in #2989, applied on 2026-10-21). These are repository
settings, separate from `.github/dependabot.yml`.

Alerts identify dependencies affected by known advisories. Security updates can
open advisory-driven PRs when Dependabot can resolve a fix, including lockfile
updates for supported transitive dependencies. They do not wait for the weekly
version-update schedule in Section 6. An alert without an automated fix still
requires manual triage and remediation.

| Trigger | Response |
|---|---|
| Security advisory affecting a dependency | Open a patch PR within **1 week**. |
| Automated security-update PR | Triage within **1 business day**. |
| High-severity (RCE, auth bypass, etc.) | Patch out-of-band, outside the normal cadence. |

Security work carries the `security` label, beside its one category label
([`CONTRIBUTING.md`](CONTRIBUTING.md) Section 5), so
`gh pr list --state all --label security` finds it. The pull request's author
applies it. Dependabot applies only `dependencies` (Section 6), so on a
Dependabot security-update PR whoever triages it applies `security`. As above,
security work is exempt from the cooldown. Security-update PRs still require
review and all required checks before merging; enabling automatic PR creation
does not authorize automatic merges.

The Worker and relay require **Go 1.27.5 or newer** for the standard-library
fixes of six advisories published on 2026-12-08:
[GO-2026-7052](https://pkg.go.dev/vuln/GO-2026-7052) (excessive CPU in
`ReverseProxy` forwarding many trailers),
[GO-2026-7051](https://pkg.go.dev/vuln/GO-2026-7051) (excessive CPU in IDNA
processing in `net/http`),
[GO-2026-7049](https://pkg.go.dev/vuln/GO-2026-7049) (HTTPS proxy HTTP/2
connection pooled under the target authority),
[GO-2026-7039](https://pkg.go.dev/vuln/GO-2026-7039) (small field names pin
large `Content-Disposition` headers in `mime/multipart`),
[GO-2026-7038](https://pkg.go.dev/vuln/GO-2026-7038) (excessive memory from
unused JSON errors in `encoding/json`) and
[GO-2026-7037](https://pkg.go.dev/vuln/GO-2026-7037) (excessive allocations in
media type parsing). Both `go.mod` files set that
minimum, which also selects CI's compiler through `setup-go`'s
`go-version-file`; both Docker builders use `golang:1.27.5`. A `toolchain`
preference alone would allow an older compiler when `GOTOOLCHAIN=local` is set.
Go 1.27.5 was [released on 2026-12-08](https://go.dev/doc/devel/release#go1.27.5).
The [Docker Hub tag](https://hub.docker.com/v2/repositories/library/golang/tags/1.27.5)
was last pushed on 2026-12-11 at 10:23:42 UTC (checked 2026-12-18), more than
7 days before that check; as a security fix it would be exempt under this
section in any case. Future Docker updates still use the latest-push policy in
Section 3.

## 5. Exact pinning (exception)

Pin an exact version only when one of these holds, and add a comment above the
pin explaining why and linking the upstream advisory or issue:

- A security requirement mandates an exact version.
- A known incompatibility prevents any other version.
- The upstream has a record of breaking on patch bumps.

## 6. Automated updates

Dependabot version updates run weekly (Monday) for every ecosystem in the
repository. The configuration lives in `.github/dependabot.yml` and covers:

| Ecosystem | Directory | What it covers |
|---|---|---|
| `pip` | `/api` | Python runtime + dev dependencies |
| `gomod` | `/worker` | Go worker module |
| `gomod` | `/relay` | Go relay module |
| `npm` | `/webui` | React frontend |
| `github-actions` | `/` | Actions used in CI workflows |
| `docker` | `/api` | Base images |
| `docker` | `/worker` | Base images |
| `docker` | `/relay` | Base images |
| `docker-compose` | `/` | Service images in `compose.yaml` |

Version-update grouping and PR rules:

- **Production deps** are grouped into one PR per ecosystem (minor + patch).
- **Dev deps** are grouped into one PR per ecosystem (minor + patch).
- **Major version bumps** are excluded from groups and opened as standalone PRs
  so each major update is reviewed individually per Section 1, citing the
  upstream migration notes.
- Open PRs are capped at 5 per ecosystem.

**Held updates on the `/api` entries.** Three `ignore` rules hold back updates
the API does not take:

- `pip` ignores `protobuf` semver-major version updates (#1147). The protobuf
  runtime is bounded to the major its generator emits code for: `grpcio-tools`
  1.86 emits protobuf-7 code and requires `protobuf<8`. A protobuf major
  therefore moves only together with `grpcio-tools`, as both did in #4219.
- `docker` ignores `python` versions `>=3.14` (#1147), since `requires-python`
  in `api/pyproject.toml` is `>=3.13,<3.14`. The rule lists versions, not
  update types, because Dependabot counts a `3.13` to `3.14` image tag as a
  minor update.
- `docker` ignores `node` versions `~> 25.0` (#2701), in the Bundler syntax a
  docker `versions` entry takes (#3475). The WebUI build stage stays on the
  Node LTS line (`node:24-slim`): 25 is the non-LTS "Current" line, and the
  next LTS, 26, still gets a PR.

Dependabot applies an `update-types` ignore to version updates only, so a
security advisory can still open a `protobuf` major PR.

All Dependabot PRs carry the `dependencies` label and use the
`chore(deps):` commit-message prefix.

The 7-day supply-chain cooldown (Section 3) is enforced automatically: every
ecosystem entry sets `cooldown: {default-days: 7}`, so Dependabot does not open
a version-update PR for any release younger than 7 days. Cooldown applies to
version updates only; security updates bypass it per Section 3.

**Python manifest and lock updates:** the `/api` `pip` entry uses
`versioning-strategy: increase`, so version updates raise the lower bound when
necessary instead of only widening an upper cap. The `dependabot-uv-lock`
workflow (`.github/workflows/dependabot-uv-lock.yml`) then regenerates the lock
with exact uv 0.14.0 through `scripts/refresh_python_lock.py`. Ordinary updates
apply the resolver cutoff in Section 3; advisory-driven security updates reuse
the merge gate's security classification and bypass it. The helper runs updater
code from the PR's trusted base revision against the PR manifests, and pushes
only the generated lock back to the Dependabot branch.

A separate `python-lock-refresh` workflow runs Mondays at 04:00 UTC and supports
manual dispatch. It runs the same script with `--upgrade`, advancing compatible
resolved direct and transitive versions even when no manifest floor changes.
It creates or updates one `chore/refresh-python-lock` branch and one
`dependencies` PR; when main already contains the result, it closes the obsolete
PR. It does not merge PRs. The script normalizes uv's generated cutoff metadata
through a second uv resolution with every selected registry version fixed, so
ordinary `uv sync --locked` and `uv lock --check` work without transient flags.
Run `python3 scripts/refresh_python_lock.py --upgrade` from the root to reproduce
a routine refresh locally with the pinned uv on PATH. A fresh version already
present in the lock is retained exactly until it ages out; newly introduced
versions must satisfy the cutoff. If the constraints cannot be satisfied, the
job fails instead of publishing a partial update.

Both workflows push using a GitHub App token (via
`actions/create-github-app-token`) so resulting commits and PRs trigger CI. The
App needs Contents and Pull requests write access; configure repository secrets
`CLIENT_ID` and `APP_PRIVATE_KEY`. Because Dependabot-triggered workflows cannot
access regular repository secrets, add these two secrets to **Dependabot
secrets** as well (Settings > Secrets and variables > Dependabot).

Native Dependabot uv version and security updates exist. The 2026-10-21
investigation found that the public updater uses uv 0.12.18/0.12.19 and fails
the project's then-required exact uv 0.13.0 (owner-authorized fallback in #2807).
Hosted updater selection was not observed.
Retain pip plus the exact-version helper until a native update with the required
version and compatible lock output has been demonstrated. Recognizing native
`uv` branches in the merge gate does not change this migration prerequisite.
The resolver cutoff here complements the npm and Python merge-time resolved
package checks in Section 3.

**Pins no ecosystem watches:** the `docker` ecosystems read the `Dockerfile`s
in `/api`, `/worker` and `/relay`, and `docker-compose` reads the `image:`
lines of `compose.yaml`, so an image named anywhere else is
invisible to Dependabot and is bumped by hand:

- **PostgreSQL** — `services.postgres.image` in `.github/workflows/api.yml`,
  `e2e.yml` and `webui-e2e.yml`, plus `PG_IMAGE` in
  `scripts/run_webui_e2e.sh`. Follows the `db` image in `compose.yaml`. The
  scratch-Postgres `docker run` example in `api/tests/integration/README.md`
  carries the same `postgres:<minor>` tag as `compose.yaml` and is bumped in
  the same PR — a developer-facing example, not a CI pin: no gate reads it, so
  it drifts unnoticed (#2906).
- **SeaweedFS** — the `docker run` line in `api.yml`'s `live-s3` job. Follows
  the `seaweedfs` image in `compose.yaml`.
- **Java runtimes** — the per-Java-major images of the Minecraft server
  containers, in the worker's `MCD_WORKER_DRIVER_CONTAINER_IMAGES` in
  `compose.yaml`: an environment variable, not an `image:` line. They name
  floating tags (`eclipse-temurin:<major>-jre`, `eclipse-temurin:16-jdk`,
  `azul/zulu-openjdk:7`) and no digest, so the guard below has nothing to
  check in them.

**A guard enforces the follow-compose rule** (#2905). The re-pin stays manual,
but a PR that moves either `compose.yaml` image without it no longer passes:
`make image-pins-check` (`scripts/check_image_pins.py`) runs in `make check`
and in the unfiltered `sanity` workflow's required `check` job, so it reaches
the Dependabot PR, which runs no pre-push hook. It fails when the
`<image>:<tag>` comment above any of the CI digests listed above names a
different tag than `compose.yaml` deploys, or when one image's digests differ
from each other, and names every stale file and line. It is offline, so it
reads the comment and never resolves the digest: a comment updated without its
digest passes it, which is why the procedures below re-pin both in one change.
A new CI pin site joins the guard's `SITES` table together with the list above.

**The e2e stub images are bumped by hand too.** `worker/test/e2e/stub/Dockerfile`
pins an Alpine digest, and `worker/test/e2e/stub-geyser/Dockerfile` pins
`golang:1.27.0` and the same Alpine digest. Their directories sit below
`/worker`, and no `docker` entry names them. They follow no `compose.yaml`
image, so the guard does not read them either.

**Two sources resolve the digest; the tags API is a cross-check.**
`docker buildx imagetools inspect <image>:<tag>` and a registry manifest `HEAD`
are interchangeable — both return the tag's top-level digest and its media
type — so which one a procedure below names is not load-bearing. Docker Hub's
tags API is not a third option: its `digest` is that same value when it carries
one, but on some tags it is `null` and only the per-platform digests under
`images` are exposed (`chrislusf/seaweedfs:3.00`). Use it as the SeaweedFS
procedure below does — to confirm a digest, not to obtain one — and for
`tag_last_pushed`, which is present either way and is the field the cooldown
check reads.

**PostgreSQL: CI runs the minor the deployment runs** (#2755). `compose.yaml`
pins an explicit minor rather than the floating `postgres:18`, so a new minor
arrives as a Dependabot `docker-compose` PR instead of silently on the next
`docker compose pull`. That PR is where the four CI references above are
re-pinned, by hand, to the same minor's Debian digest — CI and the deployment
move together, in one reviewed change. Read the digest for the new minor from
the registry (`docker buildx imagetools inspect postgres:<minor>`) and the date
from Docker Hub's `tag_last_pushed` for that tag — the field
`scripts/supply_chain_cooldown.py` reads, not the
`org.opencontainers.image.created` annotation `imagetools` prints, which is the
upstream build time and predates the push. Keep the
`# postgres:<minor> (Debian; pushed <date>, outside the cooldown)` comment
truthful: the 7-day cooldown (Section 3) applies to these hand-maintained pins
exactly as it does to the automated ones.

**SeaweedFS: the CI pin is the tag's image-index digest** (#2904). A new version
arrives as a Dependabot `docker-compose` PR against `compose.yaml`, and the
`live-s3` `docker run` is re-pinned by hand in that same PR. Resolve the new tag
to its **top-level image-index digest**, never a per-platform one — the amd64
entry pulls and passes CI on the runner while silently pinning that single
architecture. A `HEAD` of
`https://registry-1.docker.io/v2/chrislusf/seaweedfs/manifests/<tag>`, sent with
an anonymous pull token as `Authorization: Bearer` (the `token` field of
`https://auth.docker.io/token?service=registry.docker.io&scope=repository:chrislusf/seaweedfs:pull`),
returns it as `docker-content-digest`, and the accompanying `content-type`
(`application/vnd.oci.image.index.v1+json`) is the proof of kind. Cross-check
against Docker Hub's tags API
(`https://hub.docker.com/v2/repositories/chrislusf/seaweedfs/tags/<tag>`), whose
`digest` is that same index digest while the per-platform digests it lists under
`images` all differ from it; resolving the *outgoing* tag the same way must
return the pin being replaced, byte for byte — that is what proves the method
yields the same kind of digest. Take the cooldown date from that response's
`tag_last_pushed` — the same field as above — and check it against the 7-day
window (Section 3). Re-pin the digest and the
`# chrislusf/seaweedfs:<tag> (pushed <date>, outside the cooldown)` comment
above the `docker run` in one change: the version and date in that comment are
what a later reader checks the pin against.

## 7. Public API only

First-party code does not depend on the internal API of an external library
(#3560). Internal means any of:

- an underscore-prefixed module, function, class or attribute;
- an object the library neither exports nor documents;
- an undocumented ASGI scope key or attribute that a library happens to set.

Such a dependency can break on a release that keeps the public API unchanged,
so every upgrade becomes a code change. When a need cannot be met with public
API, do not add the dependency and do not carve out an exception for it: raise
it for an owner decision.

Owner-accepted reliances:

- `RequestBodyLimitRoute` (`api/src/mc_server_dashboard_api/http_body_limit.py`,
  #3562) overrides `APIRoute.__init__(path, endpoint, **kwargs)`, relying on the
  constructor shape Starlette documents for `Route(path, endpoint)`. A change
  fails at import. Accepted on 2026-11-16.
- The shape of `TarInfo.sparse` (#3829). `HeaderCheckedTarInfo`
  (`api/src/mc_server_dashboard_api/archive_member.py`, #3802) reads it as
  `None` or a list of `(offset, numbytes)` pairs, as CPython sets it. The
  library reference documents the attribute by name only, typeshed declares it
  `bytes | None`, and no documented API holds the map of every GNU sparse
  format. A changed shape raises an error the header read does not convert, a
  500 rather than a silent accept, and fails the GNU tar sparse controls in
  `tests/storage` and `tests/dataplane`. Accepted on 2026-12-04.
  The same reading counts the map's entries (#3869): `HeaderCheckedTarInfo`
  holds a member's map to 10,000 entries, and `EndCheckedReader.members` the
  maps of a walk's members to 1,000,000 in all, each by `len(member.sparse)`.
  The archives just past each bound in `tests/storage`, `tests/dataplane` and
  `tests/servers` fail if a changed shape counts otherwise.
- SQLAlchemy's private class attribute `_sqla_logger_namespace` (#5141), which
  names a class's logger. `_DriverTimeoutPool`
  (`api/src/mc_server_dashboard_api/core/adapters/database.py`) sets it, so the
  pool subclass logs as `sqlalchemy.pool.impl.AsyncAdaptedQueuePool`, the pool
  it extends. No documented setting does this: SQLAlchemy names the logger
  after the module-qualified class, and `pool_logging_name` only adds a suffix.
  If SQLAlchemy stops reading the attribute, the pool's INFO lines appear in
  the API's logs under
  `mc_server_dashboard_api.core.adapters.database._DriverTimeoutPool`, and
  `test_the_pool_logs_under_sqlalchemys_namespace` in
  `tests/core/test_create_engine_pool.py` fails. Accepted on 2026-12-19.
- The `name` key of a reflected check, foreign key, primary key or unique
  constraint (#5141). `_required_name`
  (`api/tests/integration/test_migration_metadata_sync.py`) reads it.
  SQLAlchemy declares the key on the undocumented `ReflectedConstraint` base,
  and the docs for its subtypes do not list it. The only documented route
  rebuilds the test on reflected `Table` objects. The reliance is in a test
  only: a removed key fails `test_migrated_schema_matches_orm_metadata` with a
  `KeyError`. Accepted on 2026-12-19.
- `driver_exception` raising `ValueError` when no driver error is behind
  SQLAlchemy's error (#5141). `_driver_sqlstate`
  (`api/src/mc_server_dashboard_api/core/adapters/database.py`) catches it and
  reads no SQLSTATE. The docs do not say this; the source does (`DBAPIError`
  and `EmulatedDBAPIException` in `sqlalchemy/exc.py`, 2.1.10), and no
  documented attribute tells the case apart. Production reaches it: after DDL
  from another process, the asyncpg dialect raises
  `InvalidCachedStatementError` with no driver error behind it, and that error
  stays not transient. If SQLAlchemy raised another exception instead, it
  would escape `_driver_sqlstate` while the error is classified, and
  `test_an_error_with_no_sqlstate_is_not_transient` in
  `tests/core/test_transient_database_error.py` fails. Accepted on 2026-12-19.
- asyncpg's `sqlstate` attribute on its errors (#5141). `_driver_sqlstate`
  (`api/src/mc_server_dashboard_api/core/adapters/database.py`) reads it from
  the error `driver_exception` returns. asyncpg's API reference lists no
  exception classes, so no documented attribute carries the SQLSTATE. The read
  is `getattr(..., "sqlstate", None)`, so a rename fails silently: a request
  that meets an outage the server reports, such as a shutdown or a full
  connection table, answers 500 rather than `503 database_unavailable` unless
  SQLAlchemy invalidated the connection, and a protocol violation (`08P01`) on
  an invalidated connection counts as an outage. The SQLSTATE cases in
  `tests/core/test_transient_database_error.py`,
  `tests/integration/test_transient_database_error.py` and
  `tests/integration/test_database_bounds.py` fail. Accepted on 2026-12-19.
- asyncpg's `constraint_name` attribute on its errors (#5150). `_constraint_name`
  in `api/src/mc_server_dashboard_api/identity/adapters/integrity.py`,
  `community/adapters/integrity.py` and `servers/adapters/integrity.py` reads it
  from the error `driver_exception` returns, to map a violated unique or
  foreign-key constraint to its domain error. asyncpg's documentation lists no
  exception attributes, and SQLAlchemy documents no constraint name on its
  errors, so no documented attribute carries it. The read is
  `getattr(..., "constraint_name", None)`, so a rename fails silently: a
  duplicate, or a write that races a delete past the use case's pre-check,
  answers 500 rather than its 409 or 404. The DB-backed tests
  `test_update_profile_to_taken_username_surfaces_translated_error`,
  `test_duplicate_community_name_raises`,
  `test_write_after_the_community_was_deleted_reports_not_found[add-member]`,
  `test_duplicate_name_in_community_conflicts`,
  `test_attach_after_a_concurrent_group_delete_reports_not_found` and
  `test_assignment_insert_for_a_deleted_pack_reports_not_found` in
  `tests/integration/` fail. Accepted on 2026-12-21.
