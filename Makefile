# Root-level unified entry commands for the Python (api/) + Go (worker/)
# monorepo. Each target fans out to the per-module commands documented in
# api/README.md and worker/README.md.
#
# Usage:
#   make help           # list all targets with descriptions
#
# Development:
#   make format         # auto-format both modules
#   make lint           # lint + typecheck both modules (no writes)
#   make test           # run both test suites
#   make check          # full gate: lint + test (what CI and pre-push run)
#   make bench           # run benchmarks across all layers
#   make hooks-install  # install the git hooks (one-time)
#
# Operations:
#   make up             # start the compose stack
#   make down           # stop the compose stack
#   make restart        # restart the compose stack
#   make status         # show the deployed version, service health and container state
#   make logs           # tail live logs (all services)
#   make ps             # list containers
#   make build          # build images without deploying
#   make clean          # stop and remove containers + networks (keeps volumes)
#   make deploy         # first-time deploy with interactive .env setup
#   make update         # selective rebuild with change detection

.PHONY: all check lint format test docs-check migrations-check test-client-check \
	image-pins-check workflow-paths-check \
	api-env-check api-benchmark-collection-check api-lint api-format api-test \
	worker-lint worker-format worker-test worker-test-race worker-e2e-compile \
	relay-lint relay-format relay-test relay-test-race relay-e2e relay-e2e-compile \
	bedrock-e2e \
	webui-lint webui-format webui-test webui-build webui-e2e \
	bench bench-api bench-worker bench-webui \
	openapi-gen openapi-check \
	proto-lint proto-gen proto-check proto-breaking \
	bootstrap hooks-install hooks-check hooks-test scripts-test scripts-test-cheap \
	update deploy \
	up down restart status logs ps build clean help

# golangci-lint is not part of the Go distribution; it is installed into a
# module-local, gitignored ./.bin by `make bootstrap` (see worker/README.md).
GOLANGCI_VERSION := v2.14.0
GOLANGCI := worker/.bin/golangci-lint

# Version stamp for the installed binary (#2903). $(GOLANGCI) is a fixed path,
# so as a bare file target it only ever answered "does it exist?": a bump of
# GOLANGCI_VERSION never reinstalled, and every checkout that already had the
# binary kept linting with the old one -- silently, while CI (which keys its
# lint cache on the resolved version) used the new one. The stamp carries the
# version in its *name*, so a bump renames the prerequisite out of existence and
# the install rule below runs. It lives inside the gitignored worker/.bin, so it
# is swept with the binary it describes.
GOLANGCI_STAMP := worker/.bin/.golangci-lint-$(GOLANGCI_VERSION).stamp

# Per-worktree golangci-lint analysis cache. The default shared cache
# (~/.cache/golangci-lint) outlives the agent worktrees under .claude/worktrees/
# and retains findings keyed to since-deleted sibling paths, failing a later
# pre-push in an unrelated worktree with phantom issues (#375). Scoping the cache
# to this worktree's git dir -- unique per worktree, never tracked, swept with
# the worktree -- removes the cross-worktree contamination structurally. CI
# runners are fresh, so this is a no-op there.
GOLANGCI_LINT_CACHE := $(shell git rev-parse --absolute-git-dir)/golangci-lint-cache

# Bound golangci-lint's footprint so it degrades instead of being OS-killed under
# memory/CPU pressure (#1373: SIGKILL mid-PR when two full `make check` runs
# overlapped, after `0 issues.` had already printed). GOMEMLIMIT is a soft cap
# that makes the Go GC reclaim aggressively before the heap balloons toward the
# OOM threshold; --concurrency bounds the parallel package analyses that multiply
# peak memory. A loaded box trades speed for survival; CI runners are fresh and
# unloaded, so the bound is effectively free there.
GOLANGCI_LINT_MEMLIMIT := 2GiB
GOLANGCI_LINT_CONCURRENCY := 2

# Make a contended lint run queue instead of failing (#2031). golangci-lint
# takes an exclusive flock before every run; the lock lives at
# $TMPDIR/golangci-lint.lock -- host-global, NOT inside GOLANGCI_LINT_CACHE. So
# the per-worktree cache above does not decouple it: two agents linting in
# sibling worktrees contend even with disjoint caches. By default the loser
# waits only 5s and then exits non-zero with "parallel golangci-lint is
# running", which check_parallel.sh reports as a failed chain -- a push rejected
# because of who else was linting, not because of the diff (8 sightings, none
# reproducible, none correlated with the change under test).
# --allow-serial-runners keeps the mutual exclusion but makes the wait
# unbounded, so contenders queue and then run. Uncontended runs (CI, a single
# developer) take the lock immediately and are unaffected.
GOLANGCI_LINT_LOCK_WAIT := --allow-serial-runners

# protoc code-generation plugins. Pinned + documented (proto/README.md,
# docs/dev/DEPENDENCIES.md). The Go plugins install into the same gitignored
# worker/.bin; the Python generators come from the api/ dev group (uv).
PROTOC_GEN_GO_VERSION := v1.36.11
PROTOC_GEN_GO_GRPC_VERSION := v1.6.2
PROTOC_GEN_GO := worker/.bin/protoc-gen-go
PROTOC_GEN_GO_GRPC := worker/.bin/protoc-gen-go-grpc

# Version stamps for the installed plugins (#2927), the same mechanism as
# $(GOLANGCI_STAMP) above: both plugin paths are fixed, so as bare file targets
# they only ever answered "does it exist?" and a bump of either pin reinstalled
# nothing on a checkout that already had the plugin. Here the staleness is not
# silent -- the generated stubs carry the plugin version in their header, so it
# surfaces as a proto-check drift failure -- but it surfaces as "the committed
# stubs are stale", which points away from the plugin that is actually out of
# date.
PROTOC_GEN_GO_STAMP := worker/.bin/.protoc-gen-go-$(PROTOC_GEN_GO_VERSION).stamp
PROTOC_GEN_GO_GRPC_STAMP := worker/.bin/.protoc-gen-go-grpc-$(PROTOC_GEN_GO_GRPC_VERSION).stamp

# A bare `make` shows the target listing rather than running the heavy `check`
# gate. `all: check` stays the first target so `make all` / CI keep working.
.DEFAULT_GOAL := help

all: check

# Full verification gate. Matches the pre-push hook and CI.
# Parallelized via scripts/check_parallel.sh: the independent lint, test and
# guard chains run concurrently in Phase 1 (the script header lists them; a copy
# kept here drifted, #3101), then the drift checks (proto-check, openapi-check)
# that run generators follow in Phase 2 after all readers have finished. See the
# script header for the phasing rationale and bounded-parallelism notes.
#
# The script also serialises gates host-wide (a flock on /tmp/mcsd-check.lock,
# issue #2513): concurrent runs in sibling worktrees each fanned out over all
# the cores and killed the fs-heavy api tests at the per-test timeout. A
# contended run now waits, naming the holder, instead of failing.
#
# `$(CURDIR)` is passed for identification only: it puts this worktree's path in
# the orchestrator's own command line, so `pgrep -f <worktree>` finds a running
# gate -- notably one orphaned by a killed `git push` (#2605,
# docs/dev/AGENTS.md Section 3). Pinned by test_check_parallel_identity.sh.
check:
	scripts/check_parallel.sh "$(CURDIR)"

lint: api-lint worker-lint relay-lint webui-lint proto-lint

format: api-format worker-format relay-format webui-format

test: api-test worker-test worker-e2e-compile relay-test relay-e2e-compile webui-test hooks-test scripts-test

# docs/ convention gate (docs/README.md Conventions): relative links resolve,
# no section-mark glyph, no 'v1' versioning term. Pure stdlib python3, no deps.
docs-check:
	python3 scripts/check_docs.py --self-test
	python3 scripts/check_docs.py

# Alembic numbering gate (issue #284): exactly one head, unique revision ids,
# unique NNNN_ filename prefixes. Pure file parsing -- no DB, no alembic import,
# no api/ venv -- so it costs ~0.1s and belongs in the pre-push gate rather than
# only in CI (#2511). The renumber it demands is a rebase, the most expensive
# fix to learn about from a CI runner after the push.
#
# Same shape as docs-check: the self-test first, then the real run it guards.
migrations-check:
	python3 scripts/check_migrations.py --self-test
	python3 scripts/check_migrations.py

# Anti-reproliferation guard for the finalize-immediately client bug (#1980):
# fail if `next(_client(...))` reappears anywhere under api/tests. Pure file
# grep -- no api/ venv -- so it costs ~0.01s and belongs in the pre-push gate.
# Same shape as docs-check/migrations-check: self-test then the real run it
# guards.
test-client-check:
	python3 scripts/check_test_client_pattern.py --self-test
	python3 scripts/check_test_client_pattern.py

# CI image pins follow compose.yaml (#2905): the PostgreSQL and SeaweedFS digests
# the workflows (and run_webui_e2e.sh) pin by hand must carry a comment naming
# the tag compose.yaml deploys. No Dependabot ecosystem sees those pins, so this
# is what fails a compose bump that forgot to re-pin them. Pure file parsing, no
# network: it compares the comment, never resolves the digest.
# Same shape as docs-check/migrations-check: self-test then the real run it
# guards.
image-pins-check:
	python3 scripts/check_image_pins.py --self-test
	python3 scripts/check_image_pins.py

# Each path-filtered workflow runs on every file its tests read (#3929, #4795):
# a test that reads a file outside its module fails this until the api, webui
# or worker workflow's paths list that file. Pure stdlib python3 and git, no
# venv. Same shape as docs-check/migrations-check: self-test then the real run
# it guards.
workflow-paths-check:
	python3 scripts/check_workflow_paths.py --self-test
	python3 scripts/check_workflow_paths.py

# ---------------------------------------------------------------------------
# api/ (Python via uv)
# ---------------------------------------------------------------------------

# Preflight for every api/ gate: fail loud when the active Python environment
# resolves mc_server_dashboard_api from a DIFFERENT checkout than this one. Agent
# worktrees under .claude/worktrees/ inherit VIRTUAL_ENV pointing at the primary
# checkout's api/.venv, so depending on the uv version `uv run mypy/pytest` can
# silently check the primary checkout's sources (on main) instead of the branch
# -- a false pass that costs a CI round (#566). The check runs through the SAME
# `cd api && uv run` path as the real gate so it observes exactly what the gate
# would, and fails (not warns) with the `uv sync` fix, since a wrong-source gate
# invalidates everything after it. On a fresh checkout (CI, the primary checkout)
# there is no shadowing, so it is a silent no-op. Prerequisite of the api-*
# targets so a directly-invoked `make api-test` is guarded too.
#
# Same shape as docs-check/migrations-check/test-client-check: the self-test
# first (pure stdlib, plain python3 -- no venv), then the real run it guards.
# Keep the normal collection selector in one place: both `api-test` and its
# collection guard expand this variable. `bench-api` deliberately uses an
# explicit benchmark path instead.
API_TEST_SELECTOR := --ignore=tests/benchmarks
API_TEST_EXTRA_ARGS ?=

api-env-check:
	python3 scripts/check_api_env.py --self-test
	cd api && uv lock --check
	cd api && uv run python ../scripts/check_api_env.py

api-benchmark-collection-check: api-env-check
	python3 scripts/check_api_benchmark_collection.py $(API_TEST_SELECTOR)

api-lint: api-env-check
	cd api && uv run ruff check .
	cd api && uv run ruff format --check .
	cd api && uv run mypy .
	cd api && uv run lint-imports

api-format: api-env-check
	cd api && uv run ruff format .
	cd api && uv run ruff check --fix .

# Parallelize the suite with pytest-xdist, mirroring CI (.github/workflows/
# api.yml). `-n auto` fans out across the host's cores; `--dist worksteal`
# rebalances the queue so a slow file can't strand an idle worker (#1729). The
# scratch-DB fixtures are worker-safe (per-worker `<dbname>_<uuid>`, #1146).
# Coverage stays CI-only (#325) -- not added here.
#
# Under the gate, which exports MCSD_CHECK_LOGDIR, the run also records each
# test's worker, outcome and duration in run order to api-run-order.tsv there
# (api/tests/run_order_log.py, #3750): the console shows only dots, so this is
# what says which tests ran before a flaky one on the same worker.
api-test: api-benchmark-collection-check
	cd api && uv run pytest -n auto --dist worksteal $(API_TEST_SELECTOR) $(if $(MCSD_CHECK_LOGDIR),--run-order-log="$(MCSD_CHECK_LOGDIR)/api-run-order.tsv") $(API_TEST_EXTRA_ARGS)

# ---------------------------------------------------------------------------
# worker/ (Go)
# ---------------------------------------------------------------------------

worker-lint: $(GOLANGCI)
	@out="$$(cd worker && gofmt -l .)"; \
	if [ -n "$$out" ]; then \
		echo "gofmt: the following files are not formatted:"; \
		echo "$$out"; \
		echo "run 'make worker-format' to fix"; \
		exit 1; \
	fi
	cd worker && go vet ./...
	cd worker && GOMEMLIMIT="$(GOLANGCI_LINT_MEMLIMIT)" GOLANGCI_LINT_CACHE="$(GOLANGCI_LINT_CACHE)" ./.bin/golangci-lint run --concurrency=$(GOLANGCI_LINT_CONCURRENCY) $(GOLANGCI_LINT_LOCK_WAIT)

worker-format:
	cd worker && gofmt -w .

worker-test:
	cd worker && go test ./...

# Worker test suite under the race detector. This is the gate CI runs (see
# .github/workflows/worker.yml); the worker is concurrency-heavy and races have
# been chased by hand before (#308). Kept separate from `worker-test` /
# `make check` so the pre-push hook stays fast; run it locally before touching
# the supervision/pump/session/driver code.
worker-test-race:
	cd worker && go test -race ./...

# Compile-only check of the `-tags e2e` worker sources (worker/test/e2e/,
# //go:build e2e). The e2e suite itself needs the live stack (real API +
# Docker) and runs only in the dedicated CI jobs (.github/workflows/e2e.yml),
# so `make check` must NOT run it. But those files build with `-tags e2e`,
# which `worker-test` (no tag) never compiles -- a worker signature change that
# strands an e2e consumer passes the local gate and only fails later in CI
# (#768, most recently #767). `go vet` type-checks the tagged test files
# without running them: no API, no containers, no env, fast. Wired into `test`
# so the pre-push hook catches the dangling consumer the way CI does.
worker-e2e-compile:
	cd worker && go vet -tags e2e ./test/e2e/...

# ---------------------------------------------------------------------------
# relay/ (Go) -- the game ingress relay (docs/app/RELAY.md). Same Go toolchain
# and lint posture as worker/; it reuses the pinned golangci-lint installed into
# worker/.bin (one binary for both modules).
# ---------------------------------------------------------------------------

relay-lint: $(GOLANGCI)
	@out="$$(cd relay && gofmt -l .)"; \
	if [ -n "$$out" ]; then \
		echo "gofmt: the following files are not formatted:"; \
		echo "$$out"; \
		echo "run 'make relay-format' to fix"; \
		exit 1; \
	fi
	cd relay && go vet ./...
	cd relay && GOMEMLIMIT="$(GOLANGCI_LINT_MEMLIMIT)" GOLANGCI_LINT_CACHE="$(GOLANGCI_LINT_CACHE)" ../worker/.bin/golangci-lint run --concurrency=$(GOLANGCI_LINT_CONCURRENCY) $(GOLANGCI_LINT_LOCK_WAIT)

relay-format:
	cd relay && gofmt -w .

relay-test:
	cd relay && go test ./...

# Compile-only check of the `-tags e2e` relay sources (relay/test/e2e/,
# //go:build e2e). The relay protocol-level e2e suite (issue #962) needs the live
# compose stack with the `relay` profile, so `make check` must NOT run it — but
# the file builds with `-tags e2e` and is excluded from the plain pass, so a
# compile break in it would otherwise slip past the local gate and only fail in
# CI. Mirrors worker-e2e-compile.
relay-e2e-compile:
	cd relay && go vet -tags e2e ./test/e2e/...

# The relay protocol-level e2e suite against the real compose stack with the
# `relay` profile (issue #962). Deliberately NOT part of `make check` — it builds
# images, boots Postgres + the API + the worker + the relay (Docker), and drives a
# protocol-level client. The orchestration script brings the stack up and tears it
# down. See scripts/run_relay_e2e.sh and docs/dev/DEPLOYMENT.md "Relay".
relay-e2e:
	scripts/run_relay_e2e.sh

# The Bedrock relay tunnel protocol-level e2e suite (epic #1540, issue #1547):
# relay/internal/bedrock.Listener <-> worker/internal/adapters/bedrocktunnel.Manager
# <-> a real Docker container running a fake-Geyser RakNet responder.
# Deliberately NOT part of `make check` — see scripts/run_bedrock_e2e.sh and
# docs/app/BEDROCK.md. Needs neither Postgres nor the API, only Go and Docker.
bedrock-e2e:
	scripts/run_bedrock_e2e.sh

# Relay test suite under the race detector (the relay is concurrency-heavy:
# splice goroutines, the token rendezvous, the batched reporter). Mirrors
# worker-test-race; kept out of the fast pre-push gate, run by CI.
relay-test-race:
	cd relay && go test -race ./...

# ---------------------------------------------------------------------------
# webui/ (Node via npm)
#
# The webui `check` npm script chains lint + typecheck + test + build, and
# `build` re-runs `tsc -b` after the standalone typecheck. The granular npm
# scripts below avoid that double type-check: `webui-lint` covers Biome lint +
# format-check (biome check) and the standalone typecheck; `webui-build` runs
# the production build (which type-checks once via `tsc -b`) so type/build
# breakage is caught by the gate.
# ---------------------------------------------------------------------------

webui-lint:
	cd webui && npm run lint
	cd webui && npm run typecheck

webui-format:
	cd webui && npm run format

webui-test:
	cd webui && npm run test

webui-build:
	cd webui && npm run build

# Playwright E2E over the critical flows against a real API + Postgres (issue
# #491). Deliberately NOT part of `make check` — it is the slow path: it boots
# Postgres (Docker), the API, a seeded admin, and a browser. The orchestration
# script brings the stack up and tears it down; extra args pass through to
# `playwright test` (e.g. `make webui-e2e ARGS=auth.spec.ts`). Browsers must be
# installed once: `cd webui && npx playwright install chromium`.
webui-e2e:
	scripts/run_webui_e2e.sh $(ARGS)

# ---------------------------------------------------------------------------
# Benchmarks (issue #1122)
#
# Per-layer benchmark suites and an umbrella target. Results print to the
# terminal in each tool's native format. CI integration and regression
# comparison are follow-ups.
# ---------------------------------------------------------------------------

bench: bench-api bench-worker bench-webui

bench-api: api-env-check
	cd api && uv run pytest tests/benchmarks/ --benchmark-enable -v

bench-worker:
	cd worker && go test -bench=. -benchmem -run='^$$' ./...

bench-webui:
	cd webui && npm run bench

# ---------------------------------------------------------------------------
# webui OpenAPI client artifacts (webui/openapi.json + webui/src/api/schema.ts)
#
# Both are generated from the api/ route table but committed by hand. The
# `openapi` npm script chains the two generators: `openapi:export` dumps
# `app.openapi()` to webui/openapi.json (deterministic — sorted keys, stable
# formatting; see api/src/.../export_openapi.py and its determinism test), then
# `openapi:generate` runs api/src/.../emit_schema_ts.py over that JSON to
# webui/src/api/schema.ts. Mirrors the proto-gen / proto-check pair.
# ---------------------------------------------------------------------------

openapi-gen:
	cd webui && npm run openapi

# Drift gate: regenerate the client artifacts and fail if they differ from the
# committed copies (CI + `make check`). Catches an api route change that landed
# without regenerating the webui contract.
openapi-check: openapi-gen
	@if ! git diff --exit-code -- webui/openapi.json webui/src/api/schema.ts; then \
		echo "webui OpenAPI artifacts are stale; run 'make openapi-gen' and commit the result."; \
		exit 1; \
	fi

# Install the pinned golangci-lint into worker/.bin if it is missing or holds a
# version other than the current pin (the stamp above).
$(GOLANGCI): $(GOLANGCI_STAMP)
	cd worker && GOBIN="$$(pwd)/.bin" go install \
		github.com/golangci/golangci-lint/v2/cmd/golangci-lint@$(GOLANGCI_VERSION)
	@# Guarantee the binary ends up no older than the stamp that triggered this
	@# rule, whatever `go install` decides to do with the mtime of a file it
	@# rewrites with identical content. Without that guarantee the target would
	@# still look out of date and reinstall on every run.
	@touch $@

# The stamp is an empty marker; the version lives in its name. Older stamps are
# removed so a bump leaves exactly one.
$(GOLANGCI_STAMP):
	@mkdir -p $(dir $@)
	@rm -f $(dir $@).golangci-lint-*.stamp
	@touch $@

# Bootstrap local tooling. uv installs the Python toolchain on first `uv run`,
# but syncing up front gives a clear, fast failure if the environment is wrong.
bootstrap: $(GOLANGCI)
	cd api && uv sync
	cd webui && npm ci

# ---------------------------------------------------------------------------
# Git hooks
# ---------------------------------------------------------------------------

# Point git at the checked-in hooks. One command, no external dependency.
# The .git/hooks/* symlinks are a backup safety net (see hooks-check) for the
# primary checkout. Only create them when .git is a real directory; in a
# worktree .git is a gitdir-pointer file, the `ln` would fail, and
# core.hooksPath alone already keeps the hooks active.
hooks-install:
	git config core.hooksPath .githooks
	@if [ -d .git ]; then \
		for h in post-checkout pre-commit pre-push; do \
			ln -sf "../../.githooks/$$h" ".git/hooks/$$h"; \
		done; \
	fi
	@echo "git hooks installed (core.hooksPath -> .githooks)"

# Preflight for `make check`: assert core.hooksPath and git identity on the
# PRIMARY checkout; skip silently on CI runners and on agent worktrees (which
# live under .claude/worktrees/ and are expected to leave main). The parallel-
# worktree tooling has been seen resetting hooksPath to the absolute .git/hooks
# path (#551/#867), silently disabling the pre-commit / pre-push / post-checkout
# gates. This FAILs (not warns) on the primary checkout so the breakage is
# visible before it causes further damage. Run `make hooks-install` to restore.
#
# Also asserts user.name/user.email are not the test identity (Test /
# test@example.com) — a GIT_DIR-leak incident once wrote those into the shared
# .git/config and caused commits to carry the wrong author (#867).
hooks-check:
	@if [ "$$CI" = "true" ]; then exit 0; fi; \
	_toplevel="$$(git rev-parse --show-toplevel 2>/dev/null)"; \
	case "$$_toplevel" in */.claude/worktrees/*) exit 0 ;; esac; \
	_fail=0; \
	if [ "$$(git config core.hooksPath)" != ".githooks" ]; then \
		_gitdir="$$(git rev-parse --git-dir 2>/dev/null)"; \
		if [ -x "$$_gitdir/hooks/post-checkout" ] && \
		   [ -x "$$_gitdir/hooks/pre-commit" ] && \
		   [ -x "$$_gitdir/hooks/pre-push" ]; then \
			echo "WARN: core.hooksPath is not '.githooks' but symlinks exist in .git/hooks/ -- hooks will fire."; \
			echo "  Run 'make hooks-install' to also fix the config value."; \
		else \
			echo "============================================================"; \
			echo "FAIL: git core.hooksPath is not '.githooks'"; \
			echo "  current: $$(git config core.hooksPath || echo '<unset>')"; \
			echo "  The pre-commit / pre-push / post-checkout hooks are DISABLED"; \
			echo "  for every checkout sharing this .git/config (see #551/#867)."; \
			echo "  Restore them with: make hooks-install"; \
			echo "============================================================"; \
			_fail=1; \
		fi; \
	fi; \
	_name="$$(git config user.name 2>/dev/null || true)"; \
	_email="$$(git config user.email 2>/dev/null || true)"; \
	if [ "$$_name" = "Test" ] || [ "$$_email" = "test@example.com" ]; then \
		echo "============================================================"; \
		echo "FAIL: git identity is the test identity (Test/test@example.com)."; \
		echo "  user.name=$$_name  user.email=$$_email"; \
		echo "  A GIT_DIR-leak incident wrote this into .git/config (#867)."; \
		echo "  Fix: git config user.name 'Your Name'"; \
		echo "       git config user.email 'your@email.com'"; \
		echo "============================================================"; \
		_fail=1; \
	fi; \
	exit $$_fail

# Unit-test the checked-in git hooks. Pure bash + a temp git repo; no external
# test runner required. Included in `make test`.
hooks-test:
	bash .githooks/test-post-checkout.sh
	bash .githooks/test-hooks-check.sh
	bash .githooks/test-pre-push.sh

# Unit-test everything under scripts/: the cheap suites below, then the deploy
# shell helpers. Same shape as hooks-test throughout -- stdlib python3 and pure
# bash, temp dirs, and stubbed `sg`/`docker`/HTTP transports: offline, and never
# touches a real daemon or volume.
#
# A self-test belongs here when the script has no local real run to sit next
# to, so that a regression in it fails the pre-push `make check` instead of a CI
# runner after the push (#2508). supply_chain_cooldown.py is such a script: its
# real run is the Dependabot flow, not a gate. check_compose_topology.py is
# another: its real run shells out to `docker compose config`, and this gate
# does not assume the docker CLI, so that run is a sanity.yml step (#2619).
# The other six self-tests live next to the real run they guard --
# check_docs.py's in docs-check,
# check_migrations.py's in migrations-check (#2511),
# check_test_client_pattern.py's in test-client-check (#2698),
# check_api_env.py's in api-env-check (#2880),
# check_image_pins.py's in image-pins-check (#2905), and
# check_workflow_paths.py's in workflow-paths-check (#4795).
#
# The recipe lines here are the deploy helper suites and only those: they cost
# more than twice the whole cheap set, and .github/workflows/sanity.yml is the
# one gate that deliberately does not want them (see its header). Everything
# else under scripts/ goes in scripts-test-cheap below.
scripts-test: scripts-test-cheap
	bash scripts/test_deploy_preflight.sh
	bash scripts/test_pg_major_upgrade.sh
	bash scripts/test_deploy_stamp.sh

# The scripts/ suites the always-on CI gate can afford: no network, no
# dependency install, and a few seconds in all -- most of it the lock suite's,
# whose cost is deliberate waits, bounded by its own polling ceilings.
#
# sanity.yml runs this target rather than copying the list out, which is the
# whole point of the split: the workflow used to enumerate its scripts/ steps by
# hand under a comment asking authors to keep two lists in step, and five suites
# reached main with no CI run of their own anyway (#2946). Membership is now a
# single choice made here -- cheap suite or deploy suite -- and CI follows from
# it. Adding a suite to the deploy lines above is the deliberate way to keep it
# out of that gate; there is no third place to put one.
scripts-test-cheap:
	python3 scripts/check_uv_pins.py --self-test
	python3 scripts/check_uv_pins.py
	python3 scripts/supply_chain_cooldown.py --self-test
	python3 scripts/check_compose_topology.py --self-test
	python3 scripts/agent_guard.py --self-test
	python3 scripts/check_pr_policy.py --self-test
	bash scripts/test_shell_pipefail.sh
	bash scripts/test_check_parallel_identity.sh
	bash scripts/test_check_parallel_lock.sh
	bash scripts/test_check_parallel_logs.sh
	bash scripts/test_golangci_pin.sh
	bash scripts/test_protoc_plugin_pins.sh
	bash scripts/test_release_tag.sh

# ---------------------------------------------------------------------------
# proto/ (buf) -- the shared control-plane contract.
#
# Stubs are checked in (see proto/README.md). `proto-gen` regenerates them
# deterministically; `proto-check` (run by `check` and CI) fails if the working
# tree's stubs drift from a fresh generation.
# ---------------------------------------------------------------------------

proto-lint:
	cd proto && buf lint

# Breaking-change gate: compare the working tree's proto/ against the contract
# on origin/main and fail on any backwards-incompatible change (those drive a
# MAJOR bump per docs/dev/RELEASING.md). Needs origin/main fetched locally; not
# part of `make check` (keeps `check` fast + local-state-independent). The proto
# CI workflow is the enforced gate; this target is for local pre-flight.
proto-breaking:
	cd proto && buf breaking . --against '../.git#branch=origin/main,subdir=proto'

# Regenerate both languages' stubs from proto/. Go via buf (pinned local
# plugins); Python via grpcio-tools + mypy-protobuf (pinned in api/ dev group).
proto-gen: $(PROTOC_GEN_GO) $(PROTOC_GEN_GO_GRPC)
	cd proto && buf generate
	# The relay is a sibling Go module and cannot import the worker module's
	# internal/ stubs, so generate it its own copy of the mcsd.relay.v1 and
	# mcsd.bedrocktunnel.v1 packages (buf.gen.relay.yaml, scoped to those two
	# proto files -- the relay is also the only consumer of the Worker<->relay
	# Bedrock tunnel handshake on this side, issue #1545). See proto/README.md.
	cd proto && buf generate --template buf.gen.relay.yaml \
		--path mcsd/relay/v1/relay.proto \
		--path mcsd/bedrocktunnel/v1/bedrock_tunnel.proto
	cd api && uv run python -m grpc_tools.protoc \
		-I ../proto \
		--python_out=src \
		--grpc_python_out=src \
		--mypy_out=src \
		--mypy_grpc_out=src \
		../proto/mcsd/controlplane/v1/control_plane.proto \
		../proto/mcsd/relay/v1/relay.proto

# Drift gate: regenerate and fail if anything changed -- modified tracked stubs
# or new untracked ones (CI + `make check`).
proto-check: proto-gen
	@dirty="$$(git status --porcelain -- worker/internal/controlplane relay/internal/genproto api/src/mcsd)"; \
	if [ -n "$$dirty" ]; then \
		echo "proto stubs are stale; run 'make proto-gen' and commit:"; \
		echo "$$dirty"; \
		git --no-pager diff -- worker/internal/controlplane relay/internal/genproto api/src/mcsd; \
		exit 1; \
	fi

# Install the pinned Go protoc plugins into worker/.bin if missing or holding a
# version other than the current pin (the stamps above). The trailing touch on
# each keeps the rule idempotent: `go install` may leave the mtime alone when it
# rewrites a byte-identical binary, which would leave the plugin older than the
# stamp that triggered the rule and reinstall it on every run.
$(PROTOC_GEN_GO): $(PROTOC_GEN_GO_STAMP)
	cd worker && GOBIN="$$(pwd)/.bin" go install \
		google.golang.org/protobuf/cmd/protoc-gen-go@$(PROTOC_GEN_GO_VERSION)
	@touch $@

$(PROTOC_GEN_GO_GRPC): $(PROTOC_GEN_GO_GRPC_STAMP)
	cd worker && GOBIN="$$(pwd)/.bin" go install \
		google.golang.org/grpc/cmd/protoc-gen-go-grpc@$(PROTOC_GEN_GO_GRPC_VERSION)
	@touch $@

# Empty markers; the version lives in the name. Each glob is anchored on the
# version's leading `v` -- which every Go module version carries, so every value
# these pins can take -- because `protoc-gen-go` is a prefix of
# `protoc-gen-go-grpc`: the bare `<tool>-*` form used for golangci-lint would
# here sweep away the sibling plugin's stamp as well, so every bump of
# protoc-gen-go would drag a reinstall of protoc-gen-go-grpc along with it.
$(PROTOC_GEN_GO_STAMP):
	@mkdir -p $(dir $@)
	@rm -f $(dir $@).protoc-gen-go-v*.stamp
	@touch $@

$(PROTOC_GEN_GO_GRPC_STAMP):
	@mkdir -p $(dir $@)
	@rm -f $(dir $@).protoc-gen-go-grpc-v*.stamp
	@touch $@

# ---------------------------------------------------------------------------
# Deployment
# ---------------------------------------------------------------------------

# Selective rebuild with change detection. Rebuilds only the components that
# changed since the last deploy (tracked via .last-deploy-sha). Use FORCE=1 to
# rebuild all unconditionally, and REF=<release tag> to deploy a release instead
# of main. See scripts/update.sh for details.
update:
	FORCE=$(FORCE) REF=$(REF) scripts/update.sh

# First-time deployment with interactive .env setup. If .env already exists,
# skips setup and does a full rebuild + deploy. REF=<release tag> deploys a
# release instead of main. See scripts/deploy.sh.
deploy:
	REF=$(REF) scripts/deploy.sh

# ---------------------------------------------------------------------------
# Operations — start/stop/restart/observe the compose stack.
#
# These wrap `docker compose` through `sg docker -c` so the invoking user
# does not need to be in the docker group directly (the single-host deploy
# setup uses a secondary group via sg). SERVICE= narrows to one service
# where it makes sense (logs, restart).
# ---------------------------------------------------------------------------

# Start the compose stack (idempotent — already-running services are untouched).
up:
	sg docker -c "docker compose up -d"

# Stop and remove all compose services (containers + default network).
# Volumes are preserved; use `make clean` to also remove containers/networks.
down:
	sg docker -c "docker compose down"

# Restart one or all services. `make restart` restarts everything;
# `make restart SERVICE=worker` restarts only the worker.
restart:
	sg docker -c "docker compose restart $(SERVICE)"

# Show the deployed version, service health, state, and uptime at a glance.
# The version is what the deploy records say (scripts/deploy_status.sh).
status:
	@sg docker -c "docker compose ps --format 'table {{.Name}}\t{{.Status}}\t{{.Ports}}'"
	@echo ""
	@scripts/deploy_status.sh
	@if api_url="$$(scripts/api_url.sh 2>/dev/null)" && \
		curl -sf "$${api_url}/api/healthz" > /dev/null 2>&1; then \
		echo "API healthcheck: OK"; \
	else \
		echo "API healthcheck: FAIL"; \
	fi

# Tail live logs. `make logs` tails all; `make logs SERVICE=worker` tails one.
# Ctrl-C to stop.
logs:
	sg docker -c "docker compose logs -f --tail=100 $(SERVICE)"

# List containers (including stopped ones).
ps:
	sg docker -c "docker compose ps -a"

# Build images without starting services. Useful for pre-building before a
# deploy window. Builds all three components with host networking (the
# BuildKit DNS workaround documented in the deploy memory). The VERSION build
# arg injects `git describe` into the Go binaries via -ldflags, and into the api
# image as the version GET /api/version reports. It is `--long`, as for a deploy
# of main: only a release deploy stamps a bare tag (scripts/update.sh).
BUILD_VERSION := $(shell git describe --tags --always --long 2>/dev/null || echo 0.0.0-dev)

# The tags are the names compose.yaml gives these images, which carry the
# project name (issue #3297).
build:
	project="$$(scripts/compose_project.sh)" && \
	sg docker -c "DOCKER_BUILDKIT=1 docker build --network=host --build-arg VERSION=$(BUILD_VERSION) -t $$project-api:dev -f api/Dockerfile ." && \
	sg docker -c "DOCKER_BUILDKIT=1 docker build --network=host --build-arg VERSION=$(BUILD_VERSION) -t $$project-relay:dev ./relay" && \
	sg docker -c "DOCKER_BUILDKIT=1 docker build --network=host --build-arg VERSION=$(BUILD_VERSION) -t $$project-worker:dev ./worker"

# Stop and remove containers + networks. Volumes (db-data, api-storage,
# seaweedfs-data) are NOT removed — use `docker compose down -v` manually
# for a full wipe.
clean:
	sg docker -c "docker compose down --remove-orphans"

# ---------------------------------------------------------------------------
# Help
# ---------------------------------------------------------------------------

help:
	@echo "Usage: make <target>"
	@echo ""
	@echo "Development:"
	@echo "  check          Full gate: lint + test + build (CI / pre-push)"
	@echo "  lint           Lint + typecheck all modules"
	@echo "  format         Auto-format all modules"
	@echo "  test           Run all test suites"
	@echo "  bench          Run benchmarks across all layers"
	@echo "  bench-api      Python benchmarks only"
	@echo "  bench-worker   Go benchmarks only"
	@echo "  bench-webui    React benchmarks only"
	@echo "  bootstrap      Install local tooling (uv sync, npm ci, golangci-lint)"
	@echo "  hooks-install  Install git hooks (one-time)"
	@echo ""
	@echo "Operations:"
	@echo "  up             Start the compose stack"
	@echo "  down           Stop and remove compose services"
	@echo "  restart        Restart services (SERVICE=<name> for one)"
	@echo "  status         Show the deployed version, service health and state"
	@echo "  logs           Tail live logs (SERVICE=<name> for one)"
	@echo "  ps             List containers"
	@echo "  build          Build all images without deploying"
	@echo "  clean          Stop + remove containers and networks (keeps volumes)"
	@echo ""
	@echo "Deployment:"
	@echo "  deploy         First-time deploy with interactive .env setup (REF=<tag> for a release)"
	@echo "  update         Selective rebuild with change detection (FORCE=1 for all, REF=<tag> for a release)"
	@echo ""
	@echo "Code generation:"
	@echo "  proto-gen      Regenerate protobuf stubs"
	@echo "  openapi-gen    Regenerate OpenAPI client artifacts"
	@echo ""
	@echo "Per-module (api-*, worker-*, relay-*, webui-*):"
	@echo "  <mod>-lint     Lint one module"
	@echo "  <mod>-format   Format one module"
	@echo "  <mod>-test     Test one module"
