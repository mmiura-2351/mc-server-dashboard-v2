#!/usr/bin/env bash
#
# deploy.sh: first-time deployment with interactive .env setup.
#
# If .env does not exist, walks the user through each required variable,
# auto-generating secrets and prompting for host-specific values. Then builds
# all components and deploys via docker compose.
#
# If .env already exists, skips setup and does a full rebuild + deploy
# (equivalent to `make update FORCE=1`).
#
# It writes the same three records as scripts/update.sh, with the same meaning
# -- .last-deploy-sha is what the stack was built and started from,
# .last-deploy-health is whether that revision passed the healthcheck, and
# .last-deploy-version is the release tag every image was built from, removed
# by a deploy of main. update.sh reads them, so the two writers must agree on
# what they mean.
#
# Usage:
#   make deploy              # deploy main
#   make deploy REF=v0.1.0   # deploy a release tag (scripts/deploy_ref.sh)
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel 2>/dev/null)" || {
	echo "deploy: not a git checkout." >&2
	exit 1
}
cd "$repo_root"

STAMP_FILE=".last-deploy-sha"
HEALTH_FILE=".last-deploy-health"
VERSION_FILE=".last-deploy-version"

ref="${REF:-main}"

# The command the messages below tell the operator to run next: the same REF,
# because a bare `make update` deploys main.
rerun="make update"
if [ "$ref" != "main" ]; then
	rerun="make update REF=${ref}"
fi

# shellcheck source=scripts/deploy_ref.sh
. scripts/deploy_ref.sh

# Steps 1 to 2b run from the checkout as it stands. Step 2b ends by handing off
# to the deploy.sh it checked out, on every run: bash reads a script from the
# file it opened as it goes, so a run that went on would finish with the steps
# of the revision it moved away from. The hand-off sets MCSD_DEPLOY_CHECKED_OUT
# to <commit>:<pid>, the commit it moved to and its own PID, which exec keeps.
# The run it starts finds its own PID there and the commit at HEAD, and starts
# at step 3, with REF and the rest of the environment as they were.
#
# A value with another PID, such as an export or a make variable, is ignored
# with a warning, and every check runs. Its own PID with another commit at HEAD
# stops the run instead, since running step 2b again would hand off again.
checked_out=""
if [ -n "${MCSD_DEPLOY_CHECKED_OUT:-}" ]; then
	if [ "${MCSD_DEPLOY_CHECKED_OUT##*:}" != "$$" ]; then
		echo "deploy: WARNING -- ignoring MCSD_DEPLOY_CHECKED_OUT=${MCSD_DEPLOY_CHECKED_OUT}, which only this script's hand-off sets." >&2
	elif [ "${MCSD_DEPLOY_CHECKED_OUT%:*}" = "$(git rev-parse HEAD 2> /dev/null)" ]; then
		checked_out=1
	else
		echo "deploy: ERROR -- handed off at ${MCSD_DEPLOY_CHECKED_OUT%:*}, but the checkout is no longer there." >&2
		exit 1
	fi
fi

# ── 1. Interactive .env setup ────────────────────────────────────────────────
if [ -z "$checked_out" ] && [ ! -f .env ]; then
	echo "deploy: .env not found -- starting interactive setup."
	echo ""

	# --- Auto-generated secrets ---
	POSTGRES_PASSWORD="$(openssl rand -base64 32)"
	MCD_API_AUTH__TOKEN__SIGNING_KEY="$(openssl rand -base64 48)"
	MCD_API_CONTROL__WORKER_CREDENTIAL="$(openssl rand -base64 48)"
	MCD_API_STORAGE__OBJECT__ACCESS_KEY="$(openssl rand -hex 16)"
	MCD_API_STORAGE__OBJECT__SECRET_KEY="$(openssl rand -hex 32)"

	# --- Host-specific values (interactive) ---
	read -rp "MCSD_SCRATCH_DIR [/opt/mcsd/scratch]: " MCSD_SCRATCH_DIR
	MCSD_SCRATCH_DIR="${MCSD_SCRATCH_DIR:-/opt/mcsd/scratch}"

	read -rp "API_HTTP_PORT [8000]: " API_HTTP_PORT
	API_HTTP_PORT="${API_HTTP_PORT:-8000}"

	read -rp "API_HTTP_BIND_IP (127.0.0.1=loopback, 0.0.0.0=all) [127.0.0.1]: " API_HTTP_BIND_IP
	API_HTTP_BIND_IP="${API_HTTP_BIND_IP:-127.0.0.1}"

	read -rp "Storage backend (object/fs) [object]: " STORAGE_BACKEND
	STORAGE_BACKEND="${STORAGE_BACKEND:-object}"
	if [ "$STORAGE_BACKEND" != "object" ] && [ "$STORAGE_BACKEND" != "fs" ]; then
		echo "deploy: ERROR -- invalid storage backend '${STORAGE_BACKEND}'; must be 'object' or 'fs'." >&2
		exit 1
	fi

	COMPOSE_PROFILES=""
	MCD_API_STORAGE__BACKEND_LINE=""
	S3_ACCESS_KEY_LINE="MCD_API_STORAGE__OBJECT__ACCESS_KEY=${MCD_API_STORAGE__OBJECT__ACCESS_KEY}"
	S3_SECRET_KEY_LINE="MCD_API_STORAGE__OBJECT__SECRET_KEY=${MCD_API_STORAGE__OBJECT__SECRET_KEY}"

	if [ "$STORAGE_BACKEND" = "fs" ]; then
		COMPOSE_PROFILES=""
		MCD_API_STORAGE__BACKEND_LINE="MCD_API_STORAGE__BACKEND=fs"
		S3_ACCESS_KEY_LINE="MCD_API_STORAGE__OBJECT__ACCESS_KEY="
		S3_SECRET_KEY_LINE="MCD_API_STORAGE__OBJECT__SECRET_KEY="
	else
		COMPOSE_PROFILES="object"
	fi

	# --- Relay ---
	MCD_API_RELAY__ENABLED="false"
	MCD_API_RELAY__CREDENTIAL=""
	MCD_API_RELAY__BASE_DOMAIN=""
	MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT=""
	MCD_RELAY_TLS_DIR="/etc/mcsd/relay"
	MCD_WORKER_GAME_BIND_IP=""

	read -rp "Enable relay? (yes/no) [no]: " RELAY_ENABLED
	RELAY_ENABLED="${RELAY_ENABLED:-no}"

	if [ "$RELAY_ENABLED" = "yes" ]; then
		MCD_API_RELAY__ENABLED="true"
		MCD_API_RELAY__CREDENTIAL="$(openssl rand -base64 48)"
		MCD_WORKER_GAME_BIND_IP="127.0.0.1"

		if [ -n "$COMPOSE_PROFILES" ]; then
			COMPOSE_PROFILES="${COMPOSE_PROFILES},relay"
		else
			COMPOSE_PROFILES="relay"
		fi

		read -rp "MCD_API_RELAY__BASE_DOMAIN (e.g. mc.example.com): " MCD_API_RELAY__BASE_DOMAIN
		if [ -z "$MCD_API_RELAY__BASE_DOMAIN" ]; then
			echo "deploy: ERROR -- relay base domain is required when relay is enabled." >&2
			exit 1
		fi

		read -rp "MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT (e.g. relay:25665 for the in-compose worker): " MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT
		if [ -z "$MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT" ]; then
			echo "deploy: ERROR -- relay tunnel public endpoint is required when relay is enabled." >&2
			exit 1
		fi

		read -rp "MCD_RELAY_TLS_DIR [/etc/mcsd/relay]: " input_tls_dir
		MCD_RELAY_TLS_DIR="${input_tls_dir:-/etc/mcsd/relay}"
	fi

	# --- Cloudflare Tunnel ---
	CLOUDFLARE_TUNNEL_TOKEN=""

	read -rp "Enable Cloudflare Tunnel? (yes/no) [no]: " TUNNEL_ENABLED
	TUNNEL_ENABLED="${TUNNEL_ENABLED:-no}"

	if [ "$TUNNEL_ENABLED" = "yes" ]; then
		read -rsp "Cloudflare Tunnel token: " CLOUDFLARE_TUNNEL_TOKEN
		echo
		if [ -z "$CLOUDFLARE_TUNNEL_TOKEN" ]; then
			echo "deploy: ERROR -- tunnel token is required when tunnel is enabled." >&2
			exit 1
		fi

		if [ -n "$COMPOSE_PROFILES" ]; then
			COMPOSE_PROFILES="${COMPOSE_PROFILES},tunnel"
		else
			COMPOSE_PROFILES="tunnel"
		fi
	fi

	# --- Public base URL ---
	# Prompt after the tunnel section so we can tailor guidance.
	echo ""
	echo "MCD_API_SERVER__PUBLIC_BASE_URL is the externally reachable origin"
	echo "for this deployment. Player-facing links (e.g. resource-pack download"
	echo "URLs) are rendered from this value."
	if [ "$TUNNEL_ENABLED" = "yes" ]; then
		echo ""
		echo "  You enabled Cloudflare Tunnel -- set this to the tunnel's public"
		echo "  hostname (e.g. https://mc.example.com)."
	fi
	echo ""
	echo "Leave blank ONLY for LAN-only / dev setups (falls back to the"
	echo "compose-internal address, unreachable from the internet)."

	read -rp "MCD_API_SERVER__PUBLIC_BASE_URL (e.g. https://mc.example.com): " MCD_API_SERVER__PUBLIC_BASE_URL
	MCD_API_SERVER__PUBLIC_BASE_URL="${MCD_API_SERVER__PUBLIC_BASE_URL:-}"

	if [ -n "$MCD_API_SERVER__PUBLIC_BASE_URL" ]; then
		case "$MCD_API_SERVER__PUBLIC_BASE_URL" in
			https://*|http://*) ;;
			*) MCD_API_SERVER__PUBLIC_BASE_URL="https://$MCD_API_SERVER__PUBLIC_BASE_URL" ;;
		esac
		MCD_API_SERVER__PUBLIC_BASE_URL="${MCD_API_SERVER__PUBLIC_BASE_URL%/}"
	fi

	# --- Write .env ---
	install -m 600 /dev/null .env
	cat > .env << ENVEOF
# Environment for the single-host compose deployment.
# Generated by scripts/deploy.sh. .env is gitignored -- it holds secrets
# and host-specific values. Never commit it.

# --- PostgreSQL ------------------------------------------------------------
POSTGRES_USER=mcsd
POSTGRES_DB=mcsd
POSTGRES_PASSWORD=${POSTGRES_PASSWORD}

# --- API secrets -----------------------------------------------------------
MCD_API_AUTH__TOKEN__SIGNING_KEY=${MCD_API_AUTH__TOKEN__SIGNING_KEY}
MCD_API_CONTROL__WORKER_CREDENTIAL=${MCD_API_CONTROL__WORKER_CREDENTIAL}

# --- Public base URL (issue #1554) -----------------------------------------
# The externally reachable origin for this deployment. Player-facing links
# (e.g. resource-pack download URLs) are rendered from this value. Empty
# falls back to compose's internal default (http://api:8000), which is
# unreachable from the internet.
MCD_API_SERVER__PUBLIC_BASE_URL=${MCD_API_SERVER__PUBLIC_BASE_URL}

# --- Storage backend -------------------------------------------------------
COMPOSE_PROFILES=${COMPOSE_PROFILES}
${S3_ACCESS_KEY_LINE}
${S3_SECRET_KEY_LINE}
${MCD_API_STORAGE__BACKEND_LINE:+${MCD_API_STORAGE__BACKEND_LINE}}

# --- Worker / container driver ---------------------------------------------
MCSD_SCRATCH_DIR=${MCSD_SCRATCH_DIR}
${MCD_WORKER_GAME_BIND_IP:+MCD_WORKER_GAME_BIND_IP=${MCD_WORKER_GAME_BIND_IP}}

# --- Relay -----------------------------------------------------------------
MCD_API_RELAY__CREDENTIAL=${MCD_API_RELAY__CREDENTIAL}
MCD_API_RELAY__ENABLED=${MCD_API_RELAY__ENABLED}
MCD_API_RELAY__BASE_DOMAIN=${MCD_API_RELAY__BASE_DOMAIN}
MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT=${MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT}
MCD_RELAY_TLS_DIR=${MCD_RELAY_TLS_DIR}

# --- Cloudflare Tunnel -----------------------------------------------------
CLOUDFLARE_TUNNEL_TOKEN=${CLOUDFLARE_TUNNEL_TOKEN}

# --- Published host ports --------------------------------------------------
API_HTTP_PORT=${API_HTTP_PORT}
API_HTTP_BIND_IP=${API_HTTP_BIND_IP}
ENVEOF

	echo ""
	echo "deploy: .env written."
elif [ -z "$checked_out" ]; then
	echo "deploy: .env exists -- skipping interactive setup."
fi

if [ -z "$checked_out" ]; then
	# ── 2. Resolve the ref, then preflight ───────────────────────────────────
	# The rollback guard and the preflight check the commit the ref resolves
	# to, and step 2b moves the checkout to that same commit.
	echo "deploy: fetching and resolving ${ref}..."
	if ! deploy_ref_resolve "$ref"; then
		echo "deploy: ${deploy_ref_reason}" >&2
		exit 1
	fi
	target_sha="$deploy_ref_sha"

	if ! deploy_ref_check_rollback "$ref" "$target_sha" "$STAMP_FILE"; then
		echo "deploy: ${deploy_ref_reason}" >&2
		if [ "${MCSD_ALLOW_ROLLBACK:-}" != "1" ]; then
			echo "  To deploy it anyway, set MCSD_ALLOW_ROLLBACK=1." >&2
			exit 1
		fi
		echo "deploy: MCSD_ALLOW_ROLLBACK=1 is set -- deploying it anyway." >&2
	fi

	scripts/deploy_preflight.sh "$ref" "$target_sha"

	# ── 2b. Move the checkout to the ref, and hand off ───────────────────────
	echo "deploy: checking out ${ref} (${target_sha:0:7})..."
	if ! deploy_ref_checkout "$target_sha"; then
		echo "deploy: ${deploy_ref_reason}" >&2
		exit 1
	fi
	MCSD_DEPLOY_CHECKED_OUT="${target_sha}:$$" exec "$repo_root/scripts/deploy.sh" "$@"
fi

# ── 3. Build all components (api -> relay -> worker) ─────────────────────────
# A release's version is its tag, and main's is never a bare tag; see
# scripts/update.sh.
if [ "$ref" = "main" ]; then
	build_version="$(git describe --tags --always --long 2>/dev/null || echo 0.0.0-dev)"
else
	build_version="$ref"
fi
# The tags are the names compose.yaml gives these images, which carry the
# project name (issue #3297).
project="$(scripts/compose_project.sh)"

# Built under this run's own tags, and moved to :dev only once all three builds
# have succeeded, so a build that fails leaves every :dev tag where it was. The
# run's own tags are removed when it exits, except the tag of a build still
# running when a signal reaches this script alone; see scripts/update.sh.
run_tag="dev-$$"
built=()
remove_run_tags() {
	if [ "${#built[@]}" -gt 0 ]; then
		sg docker -c "docker image rm ${built[*]}" > /dev/null || true
	fi
}
trap remove_run_tags EXIT

echo "deploy: building api..."
sg docker -c "DOCKER_BUILDKIT=1 docker build --network=host --build-arg VERSION=${build_version} -t ${project}-api:${run_tag} -f api/Dockerfile ."
built+=("${project}-api:${run_tag}")

echo "deploy: building relay..."
sg docker -c "DOCKER_BUILDKIT=1 docker build --network=host --build-arg VERSION=${build_version} -t ${project}-relay:${run_tag} ./relay"
built+=("${project}-relay:${run_tag}")

echo "deploy: building worker..."
sg docker -c "DOCKER_BUILDKIT=1 docker build --network=host --build-arg VERSION=${build_version} -t ${project}-worker:${run_tag} ./worker"
built+=("${project}-worker:${run_tag}")

for image in "${built[@]}"; do
	sg docker -c "docker tag ${image} ${image%:*}:dev"
done

# ── 4. Deploy ─────────────────────────────────────────────────────────────────
echo "deploy: starting services..."
head_sha="$(git rev-parse HEAD)"
if ! sg docker -c "docker compose up -d"; then
	# Part-way through a recreate, no single revision describes the stack; see
	# the same guard in scripts/update.sh.
	rm -f "$STAMP_FILE" "$HEALTH_FILE" "$VERSION_FILE"
	echo "deploy: ERROR -- 'docker compose up -d' failed; the running stack may now be a mix" >&2
	echo "  of revisions. Cleared ${STAMP_FILE}, so the next '${rerun}' rebuilds every" >&2
	echo "  component rather than trusting a base that no longer describes what is running." >&2
	exit 1
fi

# ── 5. Stamp the started revision ────────────────────────────────────────────
# Before the healthcheck: the containers are running $head_sha either way, and
# that is the fact update.sh's change detection needs (#2311). The version
# record goes with it, a release's tag or none; see scripts/update.sh.
echo "$head_sha" > "$STAMP_FILE"
if [ "$ref" = "main" ]; then
	rm -f "$VERSION_FILE"
else
	echo "$build_version" > "$VERSION_FILE"
fi
rm -f "$HEALTH_FILE"

# ── 6. Healthcheck ────────────────────────────────────────────────────────────
# Where Compose publishes the API, asked on every attempt; see scripts/update.sh.
echo "deploy: waiting for API healthcheck..."
ok=0
for i in $(seq 1 30); do
	if api_url="$(scripts/api_url.sh 2> /dev/null)" &&
		curl -sf "${api_url}/api/healthz" > /dev/null 2>&1; then
		ok=1
		break
	fi
	sleep 2
done

if [ "$ok" -ne 1 ]; then
	echo "failed" > "$HEALTH_FILE"
	echo "deploy: ERROR -- API healthcheck failed after 60s${api_url:+ at ${api_url}}." >&2
	echo "  The stack is running ${head_sha:0:7}; that is stamped in ${STAMP_FILE} and the" >&2
	echo "  failure in ${HEALTH_FILE}. Investigate (docker compose logs api), then re-run" >&2
	echo "  '${rerun}' -- it will re-start and re-check without rebuilding anything." >&2
	exit 1
fi
echo "ok" > "$HEALTH_FILE"
echo "deploy: API healthcheck passed at ${api_url}."
echo "deploy: deployed ${head_sha:0:7} successfully."
