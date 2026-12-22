#!/usr/bin/env bash
#
# update.sh: selective rebuild with change detection.
#
# Moves the checkout to REF (scripts/deploy_ref.sh: `main` by default, or a
# release tag), detects which components changed since the last deploy (via
# .last-deploy-sha), and rebuilds only what changed in the correct order:
# api -> relay -> worker (worker last because its restart bounces MC servers).
# A release tag rebuilds every component, unless the stack already runs it.
#
# Three separate records, because change detection and the operator need
# different facts:
#
#   .last-deploy-sha     the revision the running stack was BUILT AND STARTED
#                        from. Written as soon as `docker compose up -d`
#                        succeeds: the containers are running that revision
#                        whether or not it goes on to answer /api/healthz, and
#                        that is the base change detection must diff against.
#                        Absent means "unknown" and forces a full rebuild.
#   .last-deploy-health  whether that revision then passed the post-deploy
#                        healthcheck -- `ok` or `failed`. Absent also reads as
#                        "not verified", so an interrupted run is never
#                        mistaken for a confirmed one.
#   .last-deploy-version the release tag every image of that stack was built
#                        from (VERSION=<tag>). A release deploy writes it with
#                        the stamp; a deploy of main removes it, because its
#                        builds take `git describe` and may cover only some
#                        components. Absent, or naming another tag, means a
#                        release deploy rebuilds every component.
#
# Usage:
#   make update              # selective rebuild of main
#   make update FORCE=1      # rebuild all components unconditionally
#   make update REF=v0.1.0   # deploy a release tag
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel 2>/dev/null)" || {
	echo "update: not a git checkout." >&2
	exit 1
}
cd "$repo_root"

STAMP_FILE=".last-deploy-sha"
HEALTH_FILE=".last-deploy-health"
VERSION_FILE=".last-deploy-version"

ref="${REF:-main}"

# The command the messages below tell the operator to re-run: the same REF,
# because a bare `make update` deploys main.
rerun="make update"
if [ "$ref" != "main" ]; then
	rerun="make update REF=${ref}"
fi

# shellcheck source=scripts/deploy_ref.sh
. scripts/deploy_ref.sh

# Steps 1 and 2 run from the checkout as it stands. Step 2 ends by handing off
# to the update.sh it checked out, on every run: bash reads a script from the
# file it opened as it goes, so a run that went on would finish with the steps
# of the revision it moved away from. The hand-off sets MCSD_DEPLOY_CHECKED_OUT
# to <commit>:<pid>, the commit it moved to and its own PID, which exec keeps.
# The run it starts finds its own PID there and the commit at HEAD, and starts
# at step 3, with REF, FORCE and the rest of the environment as they were.
#
# A value with another PID, such as an export or a make variable, is ignored
# with a warning, and every check runs. Its own PID with another commit at HEAD
# stops the run instead, since running step 2 again would hand off again.
checked_out=""
if [ -n "${MCSD_DEPLOY_CHECKED_OUT:-}" ]; then
	if [ "${MCSD_DEPLOY_CHECKED_OUT##*:}" != "$$" ]; then
		echo "update: WARNING -- ignoring MCSD_DEPLOY_CHECKED_OUT=${MCSD_DEPLOY_CHECKED_OUT}, which only this script's hand-off sets." >&2
	elif [ "${MCSD_DEPLOY_CHECKED_OUT%:*}" = "$(git rev-parse HEAD 2> /dev/null)" ]; then
		checked_out=1
	else
		echo "update: ERROR -- handed off at ${MCSD_DEPLOY_CHECKED_OUT%:*}, but the checkout is no longer there." >&2
		exit 1
	fi
fi

if [ -z "$checked_out" ]; then
	# ── 1. Resolve the ref, then preflight ───────────────────────────────────
	# The rollback guard and the preflight check the commit the ref resolves
	# to, and step 2 moves the checkout to that same commit.
	echo "update: fetching and resolving ${ref}..."
	if ! deploy_ref_resolve "$ref"; then
		echo "update: ${deploy_ref_reason}" >&2
		exit 1
	fi
	target_sha="$deploy_ref_sha"

	if ! deploy_ref_check_rollback "$ref" "$target_sha" "$STAMP_FILE"; then
		echo "update: ${deploy_ref_reason}" >&2
		if [ "${MCSD_ALLOW_ROLLBACK:-}" != "1" ]; then
			echo "  To deploy it anyway, set MCSD_ALLOW_ROLLBACK=1." >&2
			exit 1
		fi
		echo "update: MCSD_ALLOW_ROLLBACK=1 is set -- deploying it anyway." >&2
	fi

	scripts/deploy_preflight.sh "$ref" "$target_sha"

	# ── 2. Move the checkout to the ref, and hand off ────────────────────────
	echo "update: checking out ${ref} (${target_sha:0:7})..."
	if ! deploy_ref_checkout "$target_sha"; then
		echo "update: ${deploy_ref_reason}" >&2
		exit 1
	fi
	MCSD_DEPLOY_CHECKED_OUT="${target_sha}:$$" exec "$repo_root/scripts/update.sh" "$@"
fi

# ── 3. Determine what changed ────────────────────────────────────────────────
build_api=0
build_relay=0
build_worker=0

head_sha="$(git rev-parse HEAD)"

# The version every component's build stamps. A release's is its tag: `git
# describe` names the newest tag on the commit, which can be another one. Only a
# release stamps a bare tag, because only a release rebuilds every component.
# main's is `--long`, <tag>-0-g<sha> on a tagged commit, so an image this
# selective rebuild makes never reads as a release beside older ones.
if [ "$ref" = "main" ]; then
	build_version="$(git describe --tags --always --long 2>/dev/null || echo 0.0.0-dev)"
else
	build_version="$ref"
fi

# What is running, and was it ever confirmed healthy? An unreadable stamp is the
# same fact as a missing one -- "unknown" -- and has to be named as such here
# rather than reaching `git diff` as an empty or bogus revision (#2311).
last_sha=""
if [ -f "$STAMP_FILE" ]; then
	last_sha="$(tr -d '[:space:]' < "$STAMP_FILE")"
	if [ -n "$last_sha" ] && ! git cat-file -e "${last_sha}^{commit}" 2>/dev/null; then
		echo "update: WARNING -- ${STAMP_FILE} names '${last_sha}', which is not a commit in this checkout." >&2
		last_sha=""
	fi
fi

last_health=""
if [ -f "$HEALTH_FILE" ]; then
	last_health="$(tr -d '[:space:]' < "$HEALTH_FILE")"
fi

last_version=""
if [ -f "$VERSION_FILE" ]; then
	last_version="$(tr -d '[:space:]' < "$VERSION_FILE")"
fi

if [ "${FORCE:-}" = "1" ]; then
	echo "update: FORCE=1 -- rebuilding all components."
	build_api=1
	build_relay=1
	build_worker=1
elif [ -z "$last_sha" ]; then
	# No usable stamp: a first run, a deployment brought up with the plain
	# `docker compose up -d --build` of DEPLOYMENT.md Section 4, or a run that
	# could not confirm what it started. There is no base to diff from, so the
	# only honest answer is "rebuild everything" -- said out loud, because it
	# bounces every running MC server.
	echo "update: WARNING -- no usable ${STAMP_FILE}: the revision the running stack was" >&2
	echo "  built from is unknown, so there is no base to detect changes against." >&2
	echo "  Rebuilding ALL components." >&2
	build_api=1
	build_relay=1
	build_worker=1
elif [ "$ref" != "main" ] &&
	{ [ "$last_sha" != "$head_sha" ] || [ "$last_version" != "$build_version" ]; }; then
	# A release deploys whole: every component is rebuilt from it, whatever
	# changed since the stamp, so no image is left from another revision or
	# with another version. That holds on the stamped commit too, when the
	# stack there was built from main. Only a stack this release built, its
	# commit stamped and its tag recorded, goes on to the branch below.
	echo "update: ${ref} is a release -- rebuilding ALL components."
	build_api=1
	build_relay=1
	build_worker=1
elif [ "$last_sha" = "$head_sha" ]; then
	if [ "$last_health" = "ok" ]; then
		echo "update: already at $head_sha -- nothing to do."
		exit 0
	fi
	# The stack was started from HEAD but never answered /api/healthz. Nothing
	# in the tree changed, so nothing may be rebuilt; re-start and re-check it.
	echo "update: already at ${head_sha:0:7}, but its post-deploy healthcheck never passed."
	echo "update: nothing to rebuild -- restarting and re-verifying the running stack."
else
	echo "update: detecting changes ${last_sha:0:7}..${head_sha:0:7}..."
	changed_files="$(git diff --name-only "$last_sha" "$head_sha")"

	while IFS= read -r file; do
		case "$file" in
			api/* | webui/*)
				build_api=1
				;;
			relay/*)
				build_relay=1
				;;
			worker/*)
				build_worker=1
				;;
			proto/contract/*)
				build_api=1
				build_worker=1
				;;
			proto/mcsd/relay/*)
				build_api=1
				build_worker=1
				build_relay=1
				;;
			proto/mcsd/controlplane/*)
				build_api=1
				build_worker=1
				;;
			compose.yaml | .env.example)
				build_api=1
				build_relay=1
				build_worker=1
				;;
		esac
	done <<< "$changed_files"

	if [ "$build_api" -eq 0 ] && [ "$build_relay" -eq 0 ] && [ "$build_worker" -eq 0 ]; then
		# Nothing to rebuild: the running images already match HEAD, so HEAD is
		# what the stack was built from. Exiting here is only honest if that
		# stack was confirmed healthy; otherwise fall through and re-verify it
		# rather than report success over an API that never answered.
		if [ "$last_health" = "ok" ]; then
			echo "update: no component changes detected -- stamping and exiting."
			echo "$head_sha" > "$STAMP_FILE"
			rm -f "$VERSION_FILE"
			exit 0
		fi
		echo "update: no component changes detected, but ${last_sha:0:7}'s healthcheck never passed --"
		echo "update: restarting and re-verifying the running stack."
	fi
fi

if [ "$build_api" -eq 1 ] || [ "$build_relay" -eq 1 ] || [ "$build_worker" -eq 1 ]; then
	echo "update: components to rebuild: \
$([ "$build_api" -eq 1 ] && echo -n "api " || true)\
$([ "$build_relay" -eq 1 ] && echo -n "relay " || true)\
$([ "$build_worker" -eq 1 ] && echo -n "worker " || true)"
fi

# ── 4. Build changed components (api -> relay -> worker) ─────────────────────
if [ "$build_worker" -eq 1 ]; then
	echo ""
	echo "WARNING: worker will be rebuilt -- running MC servers will bounce."
	echo ""
fi

# The tags are the names compose.yaml gives these images, which carry the
# project name (issue #3297).
project="$(scripts/compose_project.sh)"

# Each image is built under a tag of this run's own, and the :dev tags that
# compose.yaml runs move to the new images only once every build has succeeded.
# A build that fails leaves every :dev tag where it was, so no later
# `docker compose up -d` starts an image of this run beside images of another
# revision. The run's own tags are removed when it exits, normally, on an error,
# or on Ctrl-C or a hang-up to its process group; after the move, that only
# untags. A signal to this script alone runs that removal while a build may
# still be going: that build then tags its <component>:dev-<pid> afterwards, and
# the tag stays until `docker image rm` removes it.
run_tag="dev-$$"
built=()
remove_run_tags() {
	if [ "${#built[@]}" -gt 0 ]; then
		sg docker -c "docker image rm ${built[*]}" > /dev/null || true
	fi
}
trap remove_run_tags EXIT

if [ "$build_api" -eq 1 ]; then
	echo "update: building api..."
	sg docker -c "DOCKER_BUILDKIT=1 docker build --network=host --build-arg VERSION=${build_version} -t ${project}-api:${run_tag} -f api/Dockerfile ."
	built+=("${project}-api:${run_tag}")
fi

if [ "$build_relay" -eq 1 ]; then
	echo "update: building relay..."
	sg docker -c "DOCKER_BUILDKIT=1 docker build --network=host --build-arg VERSION=${build_version} -t ${project}-relay:${run_tag} ./relay"
	built+=("${project}-relay:${run_tag}")
fi

if [ "$build_worker" -eq 1 ]; then
	echo "update: building worker..."
	sg docker -c "DOCKER_BUILDKIT=1 docker build --network=host --build-arg VERSION=${build_version} -t ${project}-worker:${run_tag} ./worker"
	built+=("${project}-worker:${run_tag}")
fi

for image in "${built[@]}"; do
	sg docker -c "docker tag ${image} ${image%:*}:dev"
done

# ── 5. Deploy ─────────────────────────────────────────────────────────────────
echo "update: starting services..."
if ! sg docker -c "docker compose up -d"; then
	# Compose recreates services one at a time, so a failure part-way can leave
	# some on the newly built images and some on the old ones. No single
	# revision describes that stack, so the honest record is none: clearing the
	# stamp sends the next run down the rebuild-everything path instead of
	# letting it diff from a revision that is only half-running.
	rm -f "$STAMP_FILE" "$HEALTH_FILE" "$VERSION_FILE"
	echo "update: ERROR -- 'docker compose up -d' failed; the running stack may now be a mix" >&2
	echo "  of revisions. Cleared ${STAMP_FILE}, so the next '${rerun}' rebuilds every" >&2
	echo "  component rather than trusting a base that no longer describes what is running." >&2
	exit 1
fi

# ── 6. Stamp the started revision ────────────────────────────────────────────
# Before the healthcheck, deliberately: the containers are running $head_sha
# either way, and that -- not "the last revision we managed to verify" -- is
# what change detection needs. The healthcheck verdict is recorded separately
# in step 7; clearing it here means "started, not yet verified", so a run
# interrupted mid-healthcheck cannot leave the previous `ok` standing (#2311).
# The version record goes with the stamp, and holds a release's tag only. A
# deploy of main rebuilds only what changed, so its images can come from
# several commits, and it removes the record.
echo "$head_sha" > "$STAMP_FILE"
if [ "$ref" = "main" ]; then
	rm -f "$VERSION_FILE"
else
	echo "$build_version" > "$VERSION_FILE"
fi
rm -f "$HEALTH_FILE"

# ── 7. Healthcheck ────────────────────────────────────────────────────────────
# Polled where Compose publishes the API (scripts/api_url.sh), asked on every
# attempt: an api container that is restarting publishes no port until it is up.
echo "update: waiting for API healthcheck..."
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
	echo "update: ERROR -- API healthcheck failed after 60s${api_url:+ at ${api_url}}." >&2
	echo "  The stack is running ${head_sha:0:7}; that is stamped in ${STAMP_FILE} and the" >&2
	echo "  failure in ${HEALTH_FILE}. Investigate (docker compose logs api), then re-run" >&2
	echo "  '${rerun}' -- it will re-start and re-check without rebuilding anything." >&2
	exit 1
fi
echo "ok" > "$HEALTH_FILE"
echo "update: API healthcheck passed at ${api_url}."
echo "update: deployed ${head_sha:0:7} successfully."
