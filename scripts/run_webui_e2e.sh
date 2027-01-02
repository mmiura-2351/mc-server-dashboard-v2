#!/usr/bin/env bash
# Orchestrate the webui Playwright E2E run locally.
#
# Brings up the real stack the suite needs and runs Playwright against it:
#   1. a Postgres (a throwaway Docker container, unless MCD_E2E_REUSE_DB points
#      at an already-running database via MCD_E2E_DATABASE_URL),
#   2. the API (alembic upgrade head, on a reused database the store claim, then
#      uvicorn) with the control plane off
#      (no worker in CI — servers park unassigned/stopped, which the suite
#      asserts),
#   3. the bootstrap platform admin (register the first user over HTTP; the API
#      auto-grants platform admin to the first user — no DB step),
#   4. `playwright test`, which itself starts the Vite dev server.
#
# Everything it starts, it stops on exit. CI runs this same script as its one
# source of orchestration truth, pointing it at the workflow's Postgres service
# via MCD_E2E_REUSE_DB=1 (.github/workflows/webui-e2e.yml).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

# Per-worktree resource defaults. A shared host runs several worktrees at once
# (concurrent agents), and this script owns three host-global resources that
# would otherwise collide across them: the API port, the throwaway Postgres
# container's name, and its published port. Derive each default from this
# worktree's absolute path (sha256 -> an in-band port / a short, unique name
# suffix) so two concurrent worktrees rarely share one, mirroring the
# per-worktree UI port in webui/playwright.config.ts. The bands
# are disjoint from each other, from the UI's 20000-29999, and from the Linux
# ephemeral range (32768+): the API sits in 15000-19999 (the "18000" API region
# reserved for manual runs), Postgres in 10000-14999. The MCD_E2E_* overrides
# below still win explicitly. (sha256sum is coreutils; this script already
# targets Linux + Docker.)
wt_hash="$(printf '%s' "$REPO_ROOT" | sha256sum | cut -d' ' -f1)"
API_PORT="${MCD_E2E_API_PORT:-$((15000 + 16#${wt_hash:0:8} % 5000))}"
API_URL="http://127.0.0.1:${API_PORT}"

# Fail fast if the API port is already taken (another process, or the rare
# second worktree that hashes to the same port): otherwise our uvicorn fails to
# bind while the readiness probe later latches onto whatever FOREIGN API is
# already listening there and reports a false ready. Set MCD_E2E_API_PORT to
# override the derived default.
if (exec 3<>"/dev/tcp/127.0.0.1/${API_PORT}") 2>/dev/null; then
  echo "API port $API_PORT is already in use; set MCD_E2E_API_PORT to a free port" >&2
  exit 1
fi

PG_CONTAINER="mcsd-webui-e2e-pg-${wt_hash:0:8}"
PG_PORT="${MCD_E2E_PG_PORT:-$((10000 + 16#${wt_hash:8:8} % 5000))}"
UVICORN_LOG="/tmp/webui-e2e-uvicorn-${wt_hash:0:8}.log"
# postgres:18.6 (Debian), the api.yml-vetted digest (docs/dev/DEPENDENCIES.md).
PG_IMAGE="postgres@sha256:4ef4dbc939d61acea57712655ddb4b4ab27419c913f94cca0cd57cb3ea3c2280"

started_pg=
uvicorn_pid=
FS_ROOT="$(mktemp -d)"

cleanup() {
  # uv run spawns uvicorn as a child, so kill the whole process group (we start
  # it with setsid below) rather than just the wrapper PID, which would leak the
  # uvicorn child and leave the API bound to the port across runs.
  if [ -n "$uvicorn_pid" ]; then
    kill -- "-$uvicorn_pid" 2>/dev/null || kill "$uvicorn_pid" 2>/dev/null || true
  fi
  # The postgres image declares a VOLUME, so the container holds an anonymous
  # volume with the whole cluster; -v removes it with the container.
  if [ -n "$started_pg" ]; then
    docker rm -fv "$PG_CONTAINER" >/dev/null 2>&1 || true
  fi
  rm -rf "$FS_ROOT"
}
trap cleanup EXIT

if [ "${MCD_E2E_REUSE_DB:-}" = "1" ]; then
  DB_URL="${MCD_E2E_DATABASE_URL:?MCD_E2E_DATABASE_URL required when MCD_E2E_REUSE_DB=1}"
else
  # Fail fast if the PG port is already taken, mirroring the API port check
  # above: a hash collision surfaces as a raw docker bind failure otherwise.
  if (exec 3<>"/dev/tcp/127.0.0.1/${PG_PORT}") 2>/dev/null; then
    echo "PG port $PG_PORT is already in use; set MCD_E2E_PG_PORT to a free port" >&2
    exit 1
  fi
  echo "==> starting Postgres ($PG_CONTAINER on :$PG_PORT)"
  docker rm -fv "$PG_CONTAINER" >/dev/null 2>&1 || true
  # Set before `docker run`: a container that fails to start, such as on a
  # taken port, is still created, and its volume with it.
  started_pg=1
  # The durability settings are off because this cluster is thrown away with
  # the run, and with them on every COMMIT waits for a WAL fsync that queues
  # behind the host's other writers. Never for data that matters.
  docker run -d --name "$PG_CONTAINER" \
    -e POSTGRES_USER=mcsd -e POSTGRES_PASSWORD=mcsd -e POSTGRES_DB=mcsd_e2e \
    -p "${PG_PORT}:5432" "$PG_IMAGE" \
    -c synchronous_commit=off -c fsync=off -c full_page_writes=off >/dev/null
  DB_URL="postgresql+asyncpg://mcsd:mcsd@127.0.0.1:${PG_PORT}/mcsd_e2e"
  echo "==> waiting for Postgres"
  # Probe the host-published port (not just pg_isready inside the container):
  # the published mapping can lag the in-container readiness, and a half-open
  # connection during startup shows up as a reset mid-SSL-negotiation.
  for _ in $(seq 1 60); do
    if docker exec "$PG_CONTAINER" pg_isready -U mcsd -h 127.0.0.1 >/dev/null 2>&1 \
      && (exec 3<>"/dev/tcp/127.0.0.1/${PG_PORT}") 2>/dev/null; then
      exec 3>&- 3<&- 2>/dev/null || true
      break
    fi
    sleep 1
  done
fi

export MCD_API_DATABASE__URL="$DB_URL"
export MCD_API_CONTROL__ENABLED="false"
export MCD_API_CONTROL__WORKER_CREDENTIAL="webui-e2e-worker-credential"
export MCD_API_AUTH__TOKEN__SIGNING_KEY="webui-e2e-signing-key-0123456789abcd"
export MCD_API_STORAGE__BACKEND="fs"
export MCD_API_STORAGE__FS__ROOT="$FS_ROOT"
export MCD_API_LOG__FORMAT="text"
# The suite registers several users from one host (the runner's IP), which the
# per-IP open-registration cap (default 5/hour) would throttle. Disable
# just that cap for the E2E API — the flows are deliberate, not a flood.
export MCD_API_AUTH__REGISTRATION__IP_LIMIT_ENABLED="false"

echo "==> migrating the database"
# Retry: a freshly-started Postgres briefly accepts connections on a temporary
# init server before its final restart, so the first migrate can hit a reset.
migrated=
for _ in $(seq 1 10); do
  if (cd api && uv run alembic upgrade head); then
    migrated=1
    break
  fi
  sleep 2
done
[ -n "$migrated" ] || { echo "migration failed" >&2; exit 1; }

# A reused database may have recorded a marked store in an earlier run, and then
# its API never claims this run's new, empty fs root by itself (STORAGE.md
# Section 4.3): every server delete would answer 503. The claim command claims
# it for this database.
if [ "${MCD_E2E_REUSE_DB:-}" = "1" ]; then
  echo "==> claiming the new store for the reused database"
  (cd api && uv run python -m mc_server_dashboard_api.store_claim_cli)
fi

echo "==> booting the API on $API_URL"
setsid bash -c "cd api && exec uv run uvicorn mc_server_dashboard_api.app:create_app \
  --factory --host 127.0.0.1 --port '$API_PORT' --no-proxy-headers" \
  >"$UVICORN_LOG" 2>&1 &
uvicorn_pid=$!

echo "==> waiting for the API to be ready"
ready=
for _ in $(seq 1 60); do
  # Fail fast if our uvicorn died (e.g. the port was already bound): otherwise
  # the probe below can latch onto a DIFFERENT API already listening on the port
  # and report a false ready.
  if ! kill -0 "$uvicorn_pid" 2>/dev/null; then
    echo "uvicorn exited before becoming ready (port $API_PORT already in use?); log:" >&2
    cat "$UVICORN_LOG" >&2
    exit 1
  fi
  # Captured, then matched. Piping into `grep -q` would let it exit at the match
  # with `curl` still writing, and pipefail would read the resulting SIGPIPE as
  # "not ready" (scripts/test_shell_pipefail.sh). The `|| health=""` keeps a
  # pre-ready `curl -fsS` failure non-fatal under `set -e`; an empty body matches
  # nothing.
  health="$(curl -fsS "$API_URL/api/healthz" 2>/dev/null)" || health=""
  if grep -q '"ok":true' <<< "$health"; then
    ready=1
    break
  fi
  sleep 1
done
if [ -z "$ready" ]; then
  echo "API did not become ready; uvicorn log:" >&2
  cat "$UVICORN_LOG" >&2
  exit 1
fi

echo "==> bootstrapping the platform admin"
export MCD_E2E_API_URL="$API_URL"
# The first user registered on the fresh DB is auto-granted platform admin by the
# API — no out-of-band DB step. seed-admin.mjs registers it and
# asserts the auto-grant fired (the fresh-deployment bootstrap e2e coverage).
node webui/e2e/seed-admin.mjs

echo "==> running Playwright"
(cd webui && npm run e2e -- "$@")
