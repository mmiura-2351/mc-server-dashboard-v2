#!/usr/bin/env bash
#
# test_deploy_stamp.sh: unit tests for the deploy stamp written by
# scripts/update.sh and scripts/deploy.sh.
#
# The stamp answers "which revision was the running stack built and started
# from" -- that is what update.sh's change detection diffs against. The
# healthcheck verdict is a different fact and lives in its own file. These tests
# pin both, plus the partial-failure cases where no revision honestly describes
# the stack.
#
# `sg`, `docker`, `curl`, `sleep` and `date` are stubbed on PATH, so nothing here
# reaches a real Docker daemon, the live stack, or the repo root's real stamp:
# every case runs against a throwaway git repo under a temp dir.
#
# Exit code: 0 = all pass, non-zero = at least one failure.
set -uo pipefail

# Drop GIT_* leaks from any enclosing hook / test runner (pre-push runs this
# via `make check`), so the temp repos below are truly isolated. The deploy
# scripts' hand-off variable goes too: a shell that has it set must not decide
# what the cases below run.
unset "${!GIT_@}" MCSD_DEPLOY_CHECKED_OUT

SCRIPTS_DIR="$(cd "$(dirname "$0")" && pwd)"
MAKEFILE="$(cd "$SCRIPTS_DIR/.." && pwd)/Makefile"
UPDATE_SCRIPT="$SCRIPTS_DIR/update.sh"
DEPLOY_SCRIPT="$SCRIPTS_DIR/deploy.sh"
for s in "$UPDATE_SCRIPT" "$DEPLOY_SCRIPT"; do
	if [ ! -f "$s" ]; then
		echo "FAIL: script not found: $s" >&2
		exit 1
	fi
done

STAMP=".last-deploy-sha"
HEALTH=".last-deploy-health"

pass=0
fail=0

ok()        { echo "  PASS: $1"; pass=$((pass + 1)); }
fail_test() { echo "  FAIL: $1"; fail=$((fail + 1)); }

# Fixture: a temp repo on 'main' with an 'origin' to fetch from, a stub
# deploy_preflight.sh (the real one guards the live host and is tested
# separately), and stub `sg` / `docker` / `curl` / `sleep` / `date` in a sibling bin/.
#
# The stubs are driven by MOCK_* environment variables:
#   MOCK_BUILD_STATUS  exit status of `docker build`      (default 0)
#   MOCK_BUILD_FAIL    a glob: a `docker build` whose arguments match it fails
#   MOCK_IMAGES        a directory that holds one file per image tag, naming
#                      the image: `docker build -t` writes MOCK_RUN there,
#                      `docker tag` copies, `docker image rm` deletes, and
#                      `docker compose up` logs what each :dev tag names
#   MOCK_UP_STATUS     exit status of `docker compose up` (default 0)
#   MOCK_HEALTH_STATUS exit status of the healthcheck curl (default 0)
#   MOCK_API_PUBLISHED what `docker compose port api 8000` prints: where the
#                      API is published (default 127.0.0.1:8000)
#   MOCK_HEALTH_OK     the `ok` its body reports (default true)
#   MOCK_HEALTH_STALL  set: the API accepts the healthcheck and never answers
#   MOCK_HEALTHZ_URL   a glob: curl answers only a URL that matches it, and
#                      fails as on a closed port otherwise (default: any URL)
#   MOCK_PREFLIGHT_ARGS a file the stub preflight writes its arguments to
# and every docker invocation is appended to $MOCK_LOG. update.sh and deploy.sh
# are committed too: a run carries on from the copy its checkout holds. The real
# scripts/compose_project.sh, copied in, reads the image tags from the project
# `docker compose -f - config` resolves for the file on stdin: the stub answers
# with that file's `name:`. A render of compose.yaml itself checks its required
# variables, so the stub fails it when there is no .env, as Compose does.
#
# Prints the base dir.
make_fixture() {
	local base dir bin
	base="$(mktemp -d)"
	dir="$base/repo"
	bin="$base/bin"
	mkdir -p "$dir/scripts" "$dir/api" "$dir/relay" "$dir/worker" "$bin"
	git -C "$dir" init -b main -q
	git -C "$dir" config user.email "test@example.com"
	git -C "$dir" config user.name "Test"
	printf '#!/bin/sh\necho "$*" > "${MOCK_PREFLIGHT_ARGS:-/dev/null}"\n' > "$dir/scripts/deploy_preflight.sh"
	chmod +x "$dir/scripts/deploy_preflight.sh"
	cp "$SCRIPTS_DIR/compose_project.sh" "$SCRIPTS_DIR/api_url.sh" "$SCRIPTS_DIR/deploy_ref.sh" \
		"$SCRIPTS_DIR/deploy_status.sh" "$UPDATE_SCRIPT" "$DEPLOY_SCRIPT" "$dir/scripts/"
	printf 'name: mcsd\nservices: {}\n' > "$dir/compose.yaml"
	printf 'API_HTTP_PORT=8000\n' > "$dir/.env"
	echo v1 > "$dir/api/main.py"
	echo v1 > "$dir/relay/main.go"
	echo v1 > "$dir/worker/main.go"
	git -C "$dir" add -A
	git -C "$dir" commit -q -m "init"

	git init -q --bare -b main "$base/origin.git"
	git -C "$dir" remote add origin "$base/origin.git"
	git -C "$dir" push -q origin main

	# `sg <group> -c <command>` -- run the command string, ignoring the group.
	cat > "$bin/sg" << 'SGEOF'
#!/bin/sh
exec sh -c "$3"
SGEOF

	cat > "$bin/docker" << 'DOCKEREOF'
#!/bin/sh
echo "docker $*" >> "$MOCK_LOG"
case "$1 $2" in
	build*)
		status="${MOCK_BUILD_STATUS:-0}"
		case "$*" in ${MOCK_BUILD_FAIL:-""}) status=1 ;; esac
		if [ "$status" -eq 0 ] && [ -n "${MOCK_IMAGES:-}" ]; then
			while [ "$1" != -t ]; do shift; done
			echo "$MOCK_RUN" > "$MOCK_IMAGES/$2"
		fi
		exit "$status" ;;
	"tag "*)
		[ -z "${MOCK_IMAGES:-}" ] || exec cp "$MOCK_IMAGES/$2" "$MOCK_IMAGES/$3"
		exit 0 ;;
	"image rm")
		shift 2
		for ref; do
			[ -z "${MOCK_IMAGES:-}" ] || rm "$MOCK_IMAGES/$ref" || exit 1
		done
		exit 0 ;;
	"compose up")
		if [ "${MOCK_UP_STATUS:-0}" -eq 0 ] && [ -n "${MOCK_IMAGES:-}" ]; then
			echo "started api=$(cat "$MOCK_IMAGES/mcsd-api:dev") relay=$(cat "$MOCK_IMAGES/mcsd-relay:dev") worker=$(cat "$MOCK_IMAGES/mcsd-worker:dev")" >> "$MOCK_LOG"
		fi
		exit "${MOCK_UP_STATUS:-0}" ;;
	"compose -f")     sed -n 's/^name: */COMPOSE_PROJECT_NAME=/p'; exit 0 ;;
	"compose config")
		if [ ! -f .env ]; then
			echo "required variable POSTGRES_PASSWORD is missing a value" >&2
			exit 1
		fi
		echo "COMPOSE_PROJECT_NAME=mcsd"; exit 0 ;;
	"compose port")
		[ "$3 $4" = "api 8000" ] || exit 1
		echo "${MOCK_API_PUBLISHED:-127.0.0.1:8000}"; exit 0 ;;
	compose*)         exit "${MOCK_UP_STATUS:-0}" ;;
esac
exit 0
DOCKEREOF

	# The URL is the last argument. Exit 7 is curl's "failed to connect", and 28
	# its timeout; an unbounded wait on a stalled API is counted as 1000 s.
	cat > "$bin/curl" << 'CURLEOF'
#!/bin/sh
wait=1000
prev=""
for url; do
	[ "$prev" = "--max-time" ] && wait="$url"
	prev="$url"
done
if [ -n "${MOCK_HEALTH_STALL:-}" ]; then
	sleep "$wait"
	exit 28
fi
case "$url" in
	${MOCK_HEALTHZ_URL:-*})
		echo "{\"ok\":${MOCK_HEALTH_OK:-true},\"database_reachable\":${MOCK_HEALTH_OK:-true}}"
		exit "${MOCK_HEALTH_STATUS:-0}" ;;
esac
exit 7
CURLEOF
	# The healthcheck polls for 60 s; a failing case would otherwise cost a real
	# minute per test. So `sleep` moves a clock file that `date +%s` reads.
	echo 0 > "$base/clock"
	printf '#!/bin/sh\necho $(($(cat "%s") + $1)) > "%s"\n' "$base/clock" "$base/clock" > "$bin/sleep"
	printf '#!/bin/sh\n[ "$*" = "+%%s" ] || exit 99\ncat "%s"\n' "$base/clock" > "$bin/date"

	chmod +x "$bin/sg" "$bin/docker" "$bin/curl" "$bin/sleep" "$bin/date"
	echo "$base"
}

# Push a new commit to origin's main, which the scripts deploy without a REF.
#   advance <base> <path> <content>
advance() {
	local base="$1" path="$2" content="$3" work="$base/work"
	rm -rf "$work"
	git clone -q -b main "$base/origin.git" "$work"
	git -C "$work" config user.email "test@example.com"
	git -C "$work" config user.name "Test"
	mkdir -p "$(dirname "$work/$path")"
	echo "$content" > "$work/$path"
	git -C "$work" add -A
	git -C "$work" commit -q -m "change $path"
	git -C "$work" push -q origin main
}

# Tag the commit the last `advance` pushed, annotated as RELEASING.md Section
# 4.3 cuts a release, and push only the tag. The repo under test has to fetch it.
#   tag_release <base> <tag>
tag_release() {
	local base="$1" tag="$2"
	git -C "$base/work" tag -a "$tag" -m "$tag"
	git -C "$base/work" push -q origin "$tag"
}

# Record a previously deployed-and-verified revision, the way a successful run
# leaves the repo.
seed_stamp() {
	local base="$1" sha="$2"
	echo "$sha" > "$base/repo/$STAMP"
	echo "ok" > "$base/repo/$HEALTH"
}

# Run one of the deploy scripts in a fixture. Captures stdout+stderr in
# `output`, the status in `exit_code`, and this run's docker calls in
# `docker_log` (the log is truncated first, so each call sees only its own).
#   run_script <base> <script> [VAR=value ...]
run_script() {
	local base="$1" script="$2"
	shift 2
	: > "$base/docker.log"
	exit_code=0
	output="$(
		cd "$base/repo" || exit 99
		env PATH="$base/bin:$PATH" MOCK_LOG="$base/docker.log" "$@" bash "$script" 2>&1
	)" || exit_code=$?
	docker_log="$(cat "$base/docker.log")"
}

run_update() {
	local base="$1"
	shift
	run_script "$base" "$UPDATE_SCRIPT" "$@"
}

# Run `make status` in a fixture, outside the enclosing gate's make so it is not
# that make's sub-make. Captures stdout+stderr in `output`.
#   run_status <base>
run_status() {
	local base="$1"
	output="$(
		cd "$base/repo" || exit 99
		env -u MAKEFLAGS -u MAKELEVEL PATH="$base/bin:$PATH" MOCK_LOG="$base/docker.log" \
			make -f "$MAKEFILE" status 2>&1
	)"
}

head_sha()  { git -C "$1/repo" rev-parse HEAD; }
stamp_of()  { cat "$1/repo/$STAMP" 2>/dev/null; }
health_of() { cat "$1/repo/$HEALTH" 2>/dev/null; }

assert_stamp() {
	local base="$1" want="$2" label="$3" got
	got="$(stamp_of "$base")"
	if [ "$got" = "$want" ]; then
		ok "$label"
	else
		fail_test "$label: stamp is '${got:-<absent>}', expected '${want}'"
	fi
}

assert_output_contains() {
	local label="$1" needle="$2"
	case "$output" in
		*"$needle"*) ok "$label" ;;
		*) fail_test "$label: output lacks '$needle' -- $output" ;;
	esac
}

assert_output_lacks() {
	local label="$1" needle="$2"
	case "$output" in
		*"$needle"*) fail_test "$label: output contains '$needle' -- $output" ;;
		*) ok "$label" ;;
	esac
}

assert_built() {
	local label="$1" component="$2"
	case "$docker_log" in
		*"mcsd-${component}:dev"*) ok "$label" ;;
		*) fail_test "$label: ${component} was not built -- $docker_log" ;;
	esac
}

assert_not_built() {
	local label="$1" component="$2"
	case "$docker_log" in
		*"mcsd-${component}:dev"*) fail_test "$label: ${component} was built -- $docker_log" ;;
		*) ok "$label" ;;
	esac
}

echo "=== deploy stamp semantics (update.sh / deploy.sh) ==="

# 1. A failed healthcheck still stamps the revision that was STARTED.
# The containers were recreated from the new images before /api/healthz was
# ever polled, so the running stack IS the new revision whether or not it
# answers. Leaving the pre-deploy sha behind would make change detection diff
# from a revision that stopped running.
{
	base="$(make_fixture)"
	seed_stamp "$base" "$(head_sha "$base")"
	advance "$base" api/main.py v2
	run_update "$base" MOCK_HEALTH_STATUS=7

	if [ "$exit_code" -ne 0 ]; then
		ok "failed healthcheck: update still exits non-zero"
	else
		fail_test "failed healthcheck: expected a non-zero exit, got 0 -- $output"
	fi
	assert_stamp "$base" "$(head_sha "$base")" "failed healthcheck: stamp names the started revision"
	if [ "$(health_of "$base")" = "failed" ]; then
		ok "failed healthcheck: the verdict is recorded separately as 'failed'"
	else
		fail_test "failed healthcheck: health record is '$(health_of "$base")', expected 'failed'"
	fi
	rm -rf "$base"
}

# 2. Re-running after a failed healthcheck re-verifies, never "nothing to do".
# Moving the stamp forward must not turn the retry into a no-op: HEAD now
# equals the stamp, but the stack was never confirmed healthy. Nothing changed
# in the tree, so nothing may be rebuilt -- least of all the worker, whose
# restart bounces running MC servers (DEPLOYMENT.md Section 9).
{
	base="$(make_fixture)"
	seed_stamp "$base" "$(head_sha "$base")"
	advance "$base" api/main.py v2
	run_update "$base" MOCK_HEALTH_STATUS=7

	run_update "$base" MOCK_HEALTH_STATUS=0
	if [ "$exit_code" -eq 0 ]; then
		ok "retry after a failed healthcheck: succeeds once the API answers"
	else
		fail_test "retry after a failed healthcheck: expected exit 0, got $exit_code -- $output"
	fi
	assert_output_lacks "retry after a failed healthcheck: does not report nothing to do" "nothing to do"
	assert_not_built "retry after a failed healthcheck: api is not rebuilt" "api"
	assert_not_built "retry after a failed healthcheck: worker is not rebuilt" "worker"
	case "$docker_log" in
		*"compose up -d"*) ok "retry after a failed healthcheck: the stack is re-started and re-checked" ;;
		*) fail_test "retry after a failed healthcheck: no compose up -- $docker_log" ;;
	esac
	if [ "$(health_of "$base")" = "ok" ]; then
		ok "retry after a failed healthcheck: the verdict flips to 'ok'"
	else
		fail_test "retry after a failed healthcheck: health record is '$(health_of "$base")', expected 'ok'"
	fi
	rm -rf "$base"
}

# 3. The happy path stamps and records the pass.
{
	base="$(make_fixture)"
	seed_stamp "$base" "$(head_sha "$base")"
	advance "$base" api/main.py v2
	run_update "$base"

	if [ "$exit_code" -eq 0 ]; then
		ok "successful deploy: exit 0"
	else
		fail_test "successful deploy: expected exit 0, got $exit_code -- $output"
	fi
	assert_stamp "$base" "$(head_sha "$base")" "successful deploy: stamp names the deployed revision"
	if [ "$(health_of "$base")" = "ok" ]; then
		ok "successful deploy: the verdict is recorded as 'ok'"
	else
		fail_test "successful deploy: health record is '$(health_of "$base")', expected 'ok'"
	fi
	rm -rf "$base"
}

# 4. A verified deploy at the same HEAD stays a no-op.
{
	base="$(make_fixture)"
	seed_stamp "$base" "$(head_sha "$base")"
	run_update "$base"

	if [ "$exit_code" -eq 0 ]; then
		ok "verified stamp at HEAD: exit 0"
	else
		fail_test "verified stamp at HEAD: expected exit 0, got $exit_code -- $output"
	fi
	assert_output_contains "verified stamp at HEAD: reports nothing to do" "nothing to do"
	if [ -z "$docker_log" ]; then
		ok "verified stamp at HEAD: touches no containers"
	else
		fail_test "verified stamp at HEAD: ran docker -- $docker_log"
	fi
	rm -rf "$base"
}

# 5. A failed `compose up` leaves no stamp at all.
# Compose recreates services one at a time, so a failure part-way can leave
# some on the newly built images and some on the old ones. Neither revision
# describes that stack, so the honest record is none -- which forces the next
# run down the rebuild-everything path rather than diffing from a fiction.
{
	base="$(make_fixture)"
	seed_stamp "$base" "$(head_sha "$base")"
	advance "$base" api/main.py v2
	run_update "$base" MOCK_UP_STATUS=1

	if [ "$exit_code" -ne 0 ]; then
		ok "failed compose up: update exits non-zero"
	else
		fail_test "failed compose up: expected a non-zero exit, got 0 -- $output"
	fi
	if [ ! -f "$base/repo/$STAMP" ]; then
		ok "failed compose up: the stamp is cleared, not left claiming a revision"
	else
		fail_test "failed compose up: stamp survived as '$(stamp_of "$base")'"
	fi
	if [ ! -f "$base/repo/$HEALTH" ]; then
		ok "failed compose up: the stale health verdict is cleared too"
	else
		fail_test "failed compose up: health record survived as '$(health_of "$base")'"
	fi
	assert_output_contains "failed compose up: says what it cleared" "$STAMP"
	run_status "$base"
	assert_output_contains "failed compose up: make status says the deployed revision is unknown" \
		"Deployed: unknown (no usable $STAMP)"

	# ... and the next run rebuilds everything off that cleared stamp.
	run_update "$base"
	assert_built "after a failed compose up: api is rebuilt" "api"
	assert_built "after a failed compose up: relay is rebuilt" "relay"
	assert_built "after a failed compose up: worker is rebuilt" "worker"
	rm -rf "$base"
}

# 6. A build failure leaves the previous stamp untouched.
# `compose up` never ran, so the containers are still the ones the old stamp
# names. That record is accurate and must not be disturbed.
{
	base="$(make_fixture)"
	seed_stamp "$base" "$(head_sha "$base")"
	seed="$(head_sha "$base")"
	advance "$base" api/main.py v2
	run_update "$base" MOCK_BUILD_STATUS=1

	if [ "$exit_code" -ne 0 ]; then
		ok "failed build: update exits non-zero"
	else
		fail_test "failed build: expected a non-zero exit, got 0 -- $output"
	fi
	assert_stamp "$base" "$seed" "failed build: the still-running revision stays stamped"
	# The update moved the checkout before the build failed: HEAD is the new
	# commit, and the stack still runs the stamped one.
	run_status "$base"
	assert_output_contains "failed build: make status names the stamped revision, not HEAD" \
		"Deployed: main at ${seed:0:7} (${seed:0:7}), post-deploy healthcheck ok"
	rm -rf "$base"
}

# 7. An absent stamp is loud, and rebuilds everything.
# A deployment brought up with the documented plain `docker compose up -d
# --build` (DEPLOYMENT.md Section 4) has no stamp. There is no base to diff
# from, so the only honest answer is "rebuild all" -- said out loud, because it
# bounces running MC servers.
{
	base="$(make_fixture)"
	advance "$base" api/main.py v2
	run_update "$base"

	if [ "$exit_code" -eq 0 ]; then
		ok "absent stamp: deploy proceeds"
	else
		fail_test "absent stamp: expected exit 0, got $exit_code -- $output"
	fi
	assert_output_contains "absent stamp: the reason is stated" "unknown"
	assert_output_contains "absent stamp: names the stamp file" "$STAMP"
	assert_built "absent stamp: api is rebuilt" "api"
	assert_built "absent stamp: relay is rebuilt" "relay"
	assert_built "absent stamp: worker is rebuilt" "worker"
	rm -rf "$base"
}

# 8. An empty stamp file is "unknown", not a diff against an empty string.
# `git diff --name-only "" HEAD` aborts the run with a raw git error part-way
# through a deploy. An unusable stamp is the same fact as a missing one.
{
	base="$(make_fixture)"
	: > "$base/repo/$STAMP"
	advance "$base" api/main.py v2
	run_update "$base"

	if [ "$exit_code" -eq 0 ]; then
		ok "empty stamp: deploy proceeds"
	else
		fail_test "empty stamp: expected exit 0, got $exit_code -- $output"
	fi
	assert_output_lacks "empty stamp: no raw git error" "ambiguous argument"
	assert_built "empty stamp: api is rebuilt" "api"
	assert_built "empty stamp: worker is rebuilt" "worker"
	rm -rf "$base"
}

# 9. A stamp naming a commit this checkout does not have is "unknown".
{
	base="$(make_fixture)"
	echo "0123456789012345678901234567890123456789" > "$base/repo/$STAMP"
	advance "$base" api/main.py v2
	run_update "$base"

	if [ "$exit_code" -eq 0 ]; then
		ok "unresolvable stamp: deploy proceeds"
	else
		fail_test "unresolvable stamp: expected exit 0, got $exit_code -- $output"
	fi
	assert_output_contains "unresolvable stamp: the reason is stated" "unknown"
	assert_built "unresolvable stamp: worker is rebuilt" "worker"
	rm -rf "$base"
}

# 10. Selective rebuild still selects.
{
	base="$(make_fixture)"
	seed_stamp "$base" "$(head_sha "$base")"
	advance "$base" relay/main.go v2
	run_update "$base"

	assert_built "selective rebuild: relay is rebuilt" "relay"
	assert_not_built "selective rebuild: api is not rebuilt" "api"
	assert_not_built "selective rebuild: worker is not rebuilt" "worker"
	rm -rf "$base"
}

# 11. A failed healthcheck does not hide a component that really changed.
# Stamped at c1, a deploy of c2 (api change) fails its healthcheck, then c3
# reverts api/ back to c1's content and c4 touches worker/. Diffing c1..c4 would
# show no api change, so the api would be skipped while the running api image is
# c2's. Stamping c2 at start time makes the diff
# c2..c4, which sees the revert.
{
	base="$(make_fixture)"
	seed_stamp "$base" "$(head_sha "$base")"
	advance "$base" api/main.py v2
	run_update "$base" MOCK_HEALTH_STATUS=7     # c2 starts, never goes healthy

	advance "$base" api/main.py v1              # c3 reverts api/ to c1's content
	advance "$base" worker/main.go v2           # c4 touches worker/
	run_update "$base"

	assert_built "reverted component: api is rebuilt off the running revision" "api"
	assert_built "reverted component: worker is rebuilt" "worker"
	rm -rf "$base"
}

# 12. deploy.sh writes the same stamp with the same meaning.
# It is the other writer of the file update.sh reads; a stamp that means
# "started" from one script and "verified" from the other would make update.sh
# diff from the wrong revision.
{
	base="$(make_fixture)"
	run_script "$base" "$DEPLOY_SCRIPT" MOCK_HEALTH_STATUS=7

	if [ "$exit_code" -ne 0 ]; then
		ok "deploy.sh failed healthcheck: exits non-zero"
	else
		fail_test "deploy.sh failed healthcheck: expected a non-zero exit, got 0 -- $output"
	fi
	assert_stamp "$base" "$(head_sha "$base")" "deploy.sh failed healthcheck: stamp names the started revision"
	if [ "$(health_of "$base")" = "failed" ]; then
		ok "deploy.sh failed healthcheck: the verdict is recorded as 'failed'"
	else
		fail_test "deploy.sh failed healthcheck: health record is '$(health_of "$base")', expected 'failed'"
	fi

	# And a subsequent `make update` at that HEAD re-verifies rather than
	# reporting the unhealthy stack as up to date.
	run_update "$base"
	assert_output_lacks "after deploy.sh: update does not report nothing to do" "nothing to do"
	rm -rf "$base"
}

echo
echo "=== compose project name (scripts/compose_project.sh) ==="

# 13. A checkout without .env resolves the default project.
# `make build` tags its images with this name, and a fresh clone has no .env. A
# render of compose.yaml fails there on its required variables, so the name
# must not come from that render.
{
	base="$(make_fixture)"
	rm "$base/repo/.env"
	run_script "$base" scripts/compose_project.sh
	if [ "$exit_code" -eq 0 ] && [ "$output" = "mcsd" ]; then
		ok "no .env: resolves the default project mcsd"
	else
		fail_test "no .env: expected 'mcsd' and exit 0, got exit $exit_code -- $output"
	fi
	rm -rf "$base"
}

echo
echo "=== healthcheck address (update.sh / deploy.sh / make status) ==="

# 14. The healthcheck polls the port Compose publishes, whatever .env says.
# Compose resolves API_HTTP_PORT itself: the last of duplicate lines wins, and
# quotes are stripped. A grep of .env would read `"9100"`, or both of two
# duplicate lines, and poll a port the API is not published on, and with no
# API_HTTP_PORT line at all its no-match status would end the script under `set
# -euo pipefail`. Only the port Compose reports answers.
for script in "$UPDATE_SCRIPT" "$DEPLOY_SCRIPT"; do
	name="$(basename "$script")"
	for form in absent quoted duplicated; do
		base="$(make_fixture)"
		port=9100
		case "$form" in
			absent)     printf 'POSTGRES_USER=mcsd\n' > "$base/repo/.env"; port=8000 ;;
			quoted)     printf 'API_HTTP_PORT="9100"\n' > "$base/repo/.env" ;;
			duplicated) printf 'API_HTTP_PORT=9000\nAPI_HTTP_PORT=9100\n' > "$base/repo/.env" ;;
		esac
		run_script "$base" "$script" MOCK_API_PUBLISHED="127.0.0.1:${port}" \
			MOCK_HEALTHZ_URL="http://*:${port}/api/healthz"

		if [ "$exit_code" -eq 0 ]; then
			ok "$name, API_HTTP_PORT $form in .env: passes on port $port, where Compose publishes"
		else
			fail_test "$name, API_HTTP_PORT $form in .env: expected exit 0, got $exit_code -- $output"
		fi
		rm -rf "$base"
	done
done

# 15. A publish on one host address is polled on that address.
# A Worker on another host needs the API on an address it can reach, and
# DEPLOYMENT.md Section 8 binds it to one (API_HTTP_BIND_IP=10.0.0.5). Nothing
# answers on loopback then, so a healthcheck of localhost would fail every update
# and deploy of a healthy stack, and `make status` would read FAIL.
for script in "$UPDATE_SCRIPT" "$DEPLOY_SCRIPT"; do
	name="$(basename "$script")"
	base="$(make_fixture)"
	printf 'API_HTTP_PORT=8000\nAPI_HTTP_BIND_IP=10.0.0.5\n' > "$base/repo/.env"
	run_script "$base" "$script" MOCK_API_PUBLISHED=10.0.0.5:8000 \
		MOCK_HEALTHZ_URL=http://10.0.0.5:8000/api/healthz

	if [ "$exit_code" -eq 0 ] && [ "$(health_of "$base")" = "ok" ]; then
		ok "$name, API bound to 10.0.0.5: the healthcheck passes there"
	else
		fail_test "$name, API bound to 10.0.0.5: expected exit 0 and 'ok', got $exit_code and '$(health_of "$base")' -- $output"
	fi
	rm -rf "$base"
done
{
	base="$(make_fixture)"
	printf 'API_HTTP_PORT=8000\nAPI_HTTP_BIND_IP=10.0.0.5\n' > "$base/repo/.env"
	# Without the enclosing gate's make flags, so this make is not its sub-make.
	output="$(
		cd "$base/repo" || exit 99
		env -u MAKEFLAGS -u MAKELEVEL PATH="$base/bin:$PATH" MOCK_LOG="$base/docker.log" \
			MOCK_API_PUBLISHED=10.0.0.5:8000 MOCK_HEALTHZ_URL=http://10.0.0.5:8000/api/healthz \
			make -f "$MAKEFILE" status 2>&1
	)"
	assert_output_contains "make status, API bound to 10.0.0.5: reads OK" "API healthcheck: OK"
	rm -rf "$base"
}

# 15b. An API that answers 200 with `ok: false` has lost its database.
for script in "$UPDATE_SCRIPT" "$DEPLOY_SCRIPT"; do
	name="$(basename "$script")"
	base="$(make_fixture)"
	run_script "$base" "$script" MOCK_HEALTH_OK=false

	if [ "$exit_code" -ne 0 ] && [ "$(health_of "$base")" = "failed" ] &&
		[[ "$output" == *'failed after 60s at http://127.0.0.1:8000: {"ok":false'* ]]; then
		ok "$name, API answers ok: false: the healthcheck fails and shows the answer"
	else
		fail_test "$name, API answers ok: false: expected a failure and 'failed', got $exit_code and '$(health_of "$base")' -- $output"
	fi
	rm -rf "$base"
done

# 15c. A stalled database holds each answer back; the wait still ends near 60 s.
for script in "$UPDATE_SCRIPT" "$DEPLOY_SCRIPT"; do
	name="$(basename "$script")"
	base="$(make_fixture)"
	run_script "$base" "$script" MOCK_HEALTH_STALL=1

	if [ "$exit_code" -ne 0 ] && [ "$(cat "$base/clock")" -le 65 ] &&
		[[ "$output" == *"failed after 60s at http://127.0.0.1:8000: no answer"* ]]; then
		ok "$name, API never answers: the healthcheck ends within 65 s"
	else
		fail_test "$name, API never answers: expected a failure within 65 s, got $exit_code after $(cat "$base/clock") s -- $output"
	fi
	rm -rf "$base"
done
{
	base="$(make_fixture)"
	MOCK_HEALTH_OK=false run_status "$base"
	assert_output_contains "make status, API answers ok: false: reads FAIL" "API healthcheck: FAIL"
	rm -rf "$base"
}

echo
echo "=== deploying a named ref (REF=, scripts/deploy_ref.sh) ==="

# 16. make update REF=<tag> deploys the tag's commit, on branch main.
# The tag is behind origin/main's tip, so following main would deploy the wrong
# commit. The checkout stays on branch `main`, which the post-checkout hook and
# the preflight's branch check rely on. The tag reaches this repo only through
# the update's own fetch, and `git describe` names it only if that fetch brought
# it, so the builds get the release's version rather than a bare SHA.
{
	base="$(make_fixture)"
	seed_stamp "$base" "$(head_sha "$base")"
	advance "$base" api/main.py v2
	tag_release "$base" v0.1.0
	tag_sha="$(git -C "$base/work" rev-parse HEAD)"
	advance "$base" relay/main.go v2
	: > "$base/docker.log"
	exit_code=0
	output="$(
		cd "$base/repo" || exit 99
		env -u MAKEFLAGS -u MAKELEVEL PATH="$base/bin:$PATH" MOCK_LOG="$base/docker.log" \
			MOCK_PREFLIGHT_ARGS="$base/preflight.args" make -f "$MAKEFILE" update REF=v0.1.0 2>&1
	)" || exit_code=$?
	docker_log="$(cat "$base/docker.log")"

	if [ "$exit_code" -eq 0 ]; then
		ok "make update REF=v0.1.0: exit 0"
	else
		fail_test "make update REF=v0.1.0: expected exit 0, got $exit_code -- $output"
	fi
	assert_stamp "$base" "$tag_sha" "make update REF=v0.1.0: stamps the tag's commit"
	if [ "$(git -C "$base/repo" symbolic-ref --quiet --short HEAD)" = "main" ] &&
		[ "$(head_sha "$base")" = "$tag_sha" ]; then
		ok "make update REF=v0.1.0: the checkout is on branch main, at the tag's commit"
	else
		fail_test "make update REF=v0.1.0: checkout is '$(git -C "$base/repo" symbolic-ref --quiet --short HEAD || echo detached)' at $(head_sha "$base"), expected main at $tag_sha"
	fi
	for component in relay worker; do
		case "$docker_log" in
			*"--build-arg VERSION=v0.1.0 -t mcsd-${component}:dev"*)
				ok "make update REF=v0.1.0: ${component} is built with VERSION=v0.1.0" ;;
			*)
				fail_test "make update REF=v0.1.0: ${component} is not built with VERSION=v0.1.0 -- $docker_log" ;;
		esac
	done
	if [ "$(cat "$base/preflight.args" 2> /dev/null)" = "v0.1.0 $tag_sha" ]; then
		ok "make update REF=v0.1.0: the preflight checks the tag's commit"
	else
		fail_test "make update REF=v0.1.0: the preflight got '$(cat "$base/preflight.args" 2> /dev/null)', expected 'v0.1.0 $tag_sha'"
	fi
	rm -rf "$base"
}

# 17. A release tag rebuilds every component, whatever changed.
# Only api/ changed since the stamp, which alone rebuilds the api. A release
# deploys whole, so every component is rebuilt from it.
{
	base="$(make_fixture)"
	seed_stamp "$base" "$(head_sha "$base")"
	advance "$base" api/main.py v2
	tag_release "$base" v0.1.0
	run_update "$base" REF=v0.1.0

	assert_built "tag target, only api/ changed: api is rebuilt" "api"
	assert_built "tag target, only api/ changed: relay is rebuilt" "relay"
	assert_built "tag target, only api/ changed: worker is rebuilt" "worker"
	rm -rf "$base"
}

# 18. A REF that is not main or a release tag on origin is refused.
# Refused before any build, with the checkout and the stamp left as they were:
# a tag of the release form that origin does not have, and a name that is not
# of that form.
for script in "$UPDATE_SCRIPT" "$DEPLOY_SCRIPT"; do
	name="$(basename "$script")"
	for ref in v9.9.9 v1.2; do
		base="$(make_fixture)"
		seed="$(head_sha "$base")"
		seed_stamp "$base" "$seed"
		advance "$base" api/main.py v2
		run_script "$base" "$script" REF="$ref"

		if [ "$exit_code" -ne 0 ] && [ -z "$docker_log" ]; then
			ok "$name REF=$ref: refused before any docker command"
		else
			fail_test "$name REF=$ref: expected a refusal and no docker command, got exit $exit_code -- $docker_log -- $output"
		fi
		assert_output_contains "$name REF=$ref: the refusal names the ref" "'$ref'"
		if [ "$(head_sha "$base")" = "$seed" ] && [ "$(stamp_of "$base")" = "$seed" ]; then
			ok "$name REF=$ref: the checkout and the stamp are unchanged"
		else
			fail_test "$name REF=$ref: HEAD is $(head_sha "$base") and the stamp '$(stamp_of "$base")', expected both $seed"
		fi
		rm -rf "$base"
	done
done

# 19. A release tag that exists only in this checkout is refused.
# The tag names a commit on origin/main, but origin has no such tag: one cut
# here and not pushed, or deleted on origin after a fetch brought it.
{
	base="$(make_fixture)"
	seed="$(head_sha "$base")"
	seed_stamp "$base" "$seed"
	advance "$base" api/main.py v2
	git -C "$base/repo" fetch -q origin main
	git -C "$base/repo" tag -a v0.9.0 -m v0.9.0 origin/main
	run_update "$base" REF=v0.9.0

	if [ "$exit_code" -ne 0 ] && [ -z "$docker_log" ]; then
		ok "local-only tag v0.9.0: refused before any docker command"
	else
		fail_test "local-only tag v0.9.0: expected a refusal and no docker command, got exit $exit_code -- $docker_log -- $output"
	fi
	assert_output_contains "local-only tag v0.9.0: the refusal says origin lacks it" "origin has no release tag 'v0.9.0'"
	if [ "$(head_sha "$base")" = "$seed" ] && [ "$(stamp_of "$base")" = "$seed" ]; then
		ok "local-only tag v0.9.0: the checkout and the stamp are unchanged"
	else
		fail_test "local-only tag v0.9.0: HEAD is $(head_sha "$base") and the stamp '$(stamp_of "$base")', expected both $seed"
	fi
	rm -rf "$base"
}

# 20. A release tag on the stamped commit still rebuilds every component.
# The stack runs the tag's commit already, deployed from main and verified, so
# its images carry a bare SHA as their version. Deploying the tag rebuilds all
# three, the relay and the worker with the tag as their version. Until then
# `make status` reads that stack as main's, not as the release.
{
	base="$(make_fixture)"
	seed="$(head_sha "$base")"
	seed_stamp "$base" "$seed"
	git -C "$base/repo" tag -a v0.1.0 -m v0.1.0
	git -C "$base/repo" push -q origin v0.1.0
	run_status "$base"
	assert_output_contains "tag on the stamped commit: make status reads the stack as main's" \
		"Deployed: main at v0.1.0 (${seed:0:7}), post-deploy healthcheck ok"
	run_update "$base" REF=v0.1.0

	if [ "$exit_code" -eq 0 ]; then
		ok "tag on the stamped commit: exit 0"
	else
		fail_test "tag on the stamped commit: expected exit 0, got $exit_code -- $output"
	fi
	assert_built "tag on the stamped commit: api is rebuilt" "api"
	for component in relay worker; do
		case "$docker_log" in
			*"--build-arg VERSION=v0.1.0 -t mcsd-${component}:dev"*)
				ok "tag on the stamped commit: ${component} is rebuilt with VERSION=v0.1.0" ;;
			*)
				fail_test "tag on the stamped commit: ${component} is not rebuilt with VERSION=v0.1.0 -- $docker_log" ;;
		esac
	done
	rm -rf "$base"
}

# 21. A repeat deploy of the same release builds nothing.
# The first run is case 20's, which records the tag beside the stamp. The second
# finds the tag's commit stamped and the tag recorded, so the stack runs that
# release already, as a repeat `make update` on main finds it.
{
	base="$(make_fixture)"
	seed_stamp "$base" "$(head_sha "$base")"
	git -C "$base/repo" tag -a v0.1.0 -m v0.1.0
	git -C "$base/repo" push -q origin v0.1.0
	run_update "$base" REF=v0.1.0
	first_exit="$exit_code"
	run_update "$base" REF=v0.1.0

	if [ "$first_exit" -eq 0 ] && [ "$exit_code" -eq 0 ]; then
		ok "repeat release deploy: both runs exit 0"
	else
		fail_test "repeat release deploy: exits $first_exit and $exit_code, expected 0 and 0 -- $output"
	fi
	case "$docker_log" in
		*"docker build"*) fail_test "repeat release deploy: the second run built -- $docker_log" ;;
		*) ok "repeat release deploy: the second run builds nothing" ;;
	esac
	assert_output_contains "repeat release deploy: the second run has nothing to do" "nothing to do"
	rm -rf "$base"
}

# 22. A release builds with its own tag as VERSION, not git describe's.
# Two tags on one commit: `git describe` names the newer, v0.1.0, but the deploy
# is of v0.1.0-rc.1. The tagger dates are pinned so the order is not a race.
# Both scripts pass the tag to every component's build, the api's included.
# `make status` names the release deployed too.
for script in "$UPDATE_SCRIPT" "$DEPLOY_SCRIPT"; do
	name="$(basename "$script")"
	base="$(make_fixture)"
	seed="$(head_sha "$base")"
	seed_stamp "$base" "$seed"
	GIT_COMMITTER_DATE="2026-12-01T00:00:00Z" git -C "$base/repo" tag -a v0.1.0-rc.1 -m v0.1.0-rc.1
	GIT_COMMITTER_DATE="2026-12-02T00:00:00Z" git -C "$base/repo" tag -a v0.1.0 -m v0.1.0
	git -C "$base/repo" push -q origin v0.1.0-rc.1 v0.1.0
	run_script "$base" "$script" REF=v0.1.0-rc.1

	for component in api relay worker; do
		case "$docker_log" in
			*"--build-arg VERSION=v0.1.0-rc.1 -t mcsd-${component}:dev"*)
				ok "$name, two tags on one commit: ${component} is built with VERSION=v0.1.0-rc.1" ;;
			*)
				fail_test "$name, two tags on one commit: ${component} is not built with VERSION=v0.1.0-rc.1 -- $docker_log" ;;
		esac
	done
	run_status "$base"
	assert_output_contains "$name, two tags on one commit: make status names v0.1.0-rc.1" \
		"Deployed: v0.1.0-rc.1 (${seed:0:7}), post-deploy healthcheck ok"
	rm -rf "$base"
done

# 23. A failed release healthcheck names the re-run that rebuilds nothing.
# A bare `make update` would deploy main instead. The re-run the message names
# finds the release stamped and recorded, so it re-starts and re-checks the
# stack without building. deploy.sh writes the same records as update.sh.
for script in "$UPDATE_SCRIPT" "$DEPLOY_SCRIPT"; do
	name="$(basename "$script")"
	base="$(make_fixture)"
	seed_stamp "$base" "$(head_sha "$base")"
	git -C "$base/repo" tag -a v0.1.0 -m v0.1.0
	git -C "$base/repo" push -q origin v0.1.0
	run_script "$base" "$script" REF=v0.1.0 MOCK_HEALTH_STATUS=7

	if [ "$exit_code" -ne 0 ]; then
		ok "$name REF=v0.1.0, healthcheck failing: exits non-zero"
	else
		fail_test "$name REF=v0.1.0, healthcheck failing: expected a non-zero exit -- $output"
	fi
	assert_output_contains "$name REF=v0.1.0, healthcheck failing: names the re-run" "'make update REF=v0.1.0'"

	run_update "$base" REF=v0.1.0
	if [ "$exit_code" -eq 0 ]; then
		ok "$name, then make update REF=v0.1.0: exit 0"
	else
		fail_test "$name, then make update REF=v0.1.0: expected exit 0, got $exit_code -- $output"
	fi
	case "$docker_log" in
		*"docker build"*) fail_test "$name, then make update REF=v0.1.0: it built -- $docker_log" ;;
		*) ok "$name, then make update REF=v0.1.0: builds nothing" ;;
	esac
	assert_output_contains "$name, then make update REF=v0.1.0: re-starts and re-checks" "restarting and re-verifying"
	rm -rf "$base"
done

echo
echo "=== a hotfix tag, and a rollback ==="

# Cut a hotfix: a commit on <from-tag>, tagged <tag>. Only the tag is pushed,
# so origin/main's history does not contain it.
#   hotfix_release <base> <from-tag> <path> <content> <tag>
hotfix_release() {
	local base="$1" from="$2" path="$3" content="$4" tag="$5" work="$base/hotfix"
	rm -rf "$work"
	git clone -q "$base/origin.git" "$work"
	git -C "$work" config user.email "test@example.com"
	git -C "$work" config user.name "Test"
	git -C "$work" checkout -q --detach "$from"
	echo "$content" > "$work/$path"
	git -C "$work" add -A
	git -C "$work" commit -q -m "hotfix $path"
	git -C "$work" tag -a "$tag" -m "$tag"
	git -C "$work" push -q origin "$tag"
}

# 24. A release tag origin/main does not contain deploys on a detached HEAD.
# A hotfix of v0.1.0, cut after main moved on: `main` cannot move to it. The
# repository's post-checkout hook is installed, which puts a checkout that
# leaves `main` back on it unless the deploy overrides it for that checkout.
{
	base="$(make_fixture)"
	mkdir -p "$base/hooks"
	cp "$SCRIPTS_DIR/../.githooks/post-checkout" "$base/hooks/"
	git -C "$base/repo" config core.hooksPath "$base/hooks"
	advance "$base" relay/main.go v2
	tag_release "$base" v0.1.0
	seed_stamp "$base" "$(git -C "$base/work" rev-parse HEAD)"
	advance "$base" api/main.py v3
	hotfix_release "$base" v0.1.0 worker/main.go fix v0.1.1
	hotfix_sha="$(git -C "$base/hotfix" rev-parse HEAD)"
	run_update "$base" REF=v0.1.1

	if [ "$exit_code" -eq 0 ]; then
		ok "hotfix tag v0.1.1: exit 0"
	else
		fail_test "hotfix tag v0.1.1: expected exit 0, got $exit_code -- $output"
	fi
	if ! git -C "$base/repo" symbolic-ref --quiet HEAD > /dev/null &&
		[ "$(head_sha "$base")" = "$hotfix_sha" ]; then
		ok "hotfix tag v0.1.1: the checkout is on a detached HEAD at the tag's commit"
	else
		fail_test "hotfix tag v0.1.1: checkout is '$(git -C "$base/repo" symbolic-ref --quiet --short HEAD || echo detached)' at $(head_sha "$base"), expected detached at $hotfix_sha"
	fi
	assert_stamp "$base" "$hotfix_sha" "hotfix tag v0.1.1: stamps the tag's commit"
	for component in relay worker; do
		case "$docker_log" in
			*"--build-arg VERSION=v0.1.1 -t mcsd-${component}:dev"*)
				ok "hotfix tag v0.1.1: ${component} is built with VERSION=v0.1.1" ;;
			*)
				fail_test "hotfix tag v0.1.1: ${component} is not built with VERSION=v0.1.1 -- $docker_log" ;;
		esac
	done
	run_status "$base"
	assert_output_contains "hotfix tag v0.1.1: make status names v0.1.1" \
		"Deployed: v0.1.1 (${hotfix_sha:0:7}), post-deploy healthcheck ok"
	rm -rf "$base"
}

# 25. A rollback is refused, unless MCSD_ALLOW_ROLLBACK=1.
# v0.1.0 adds a migration, v0.1.1 changes the relay only, v0.2.0 adds a second
# migration, and the hotfix v0.1.2 of v0.1.1 lacks it. Refused before any build,
# the checkout and the stamp left as they were: v0.1.0 over v0.1.1, an ancestor
# with the same migrations, and v0.1.2 over v0.2.0, not an ancestor but without
# 0002_b.py. The override deploys v0.1.2.
for script in "$UPDATE_SCRIPT" "$DEPLOY_SCRIPT"; do
	name="$(basename "$script")"
	base="$(make_fixture)"
	advance "$base" api/migrations/versions/0001_a.py a
	tag_release "$base" v0.1.0
	advance "$base" relay/main.go v2
	tag_release "$base" v0.1.1
	advance "$base" api/migrations/versions/0002_b.py b
	tag_release "$base" v0.2.0
	hotfix_release "$base" v0.1.1 worker/main.go fix v0.1.2
	hotfix_sha="$(git -C "$base/hotfix" rev-parse HEAD)"
	seed="$(head_sha "$base")"

	for rollback in "v0.1.0 v0.1.1" "v0.1.2 v0.2.0"; do
		ref="${rollback% *}"
		over="${rollback#* }"
		stamp="$(git -C "$base/work" rev-parse "${over}^{commit}")"
		seed_stamp "$base" "$stamp"
		run_script "$base" "$script" REF="$ref"

		if [ "$exit_code" -ne 0 ] && [ -z "$docker_log" ]; then
			ok "$name REF=$ref over $over: refused before any docker command"
		else
			fail_test "$name REF=$ref over $over: expected a refusal and no docker command, got exit $exit_code -- $docker_log -- $output"
		fi
		assert_output_contains "$name REF=$ref over $over: the refusal names the runbook" "DEPLOYMENT.md Section 9, \"Rolling back a release\""
		assert_output_contains "$name REF=$ref over $over: the refusal names the override" "MCSD_ALLOW_ROLLBACK=1"
		if [ "$(head_sha "$base")" = "$seed" ] && [ "$(stamp_of "$base")" = "$stamp" ]; then
			ok "$name REF=$ref over $over: the checkout and the stamp are unchanged"
		else
			fail_test "$name REF=$ref over $over: HEAD is $(head_sha "$base") and the stamp '$(stamp_of "$base")', expected $seed and $stamp"
		fi
	done
	assert_output_contains "$name REF=v0.1.2 over v0.2.0: the refusal names the missing migration" "api/migrations/versions/0002_b.py"

	run_script "$base" "$script" REF=v0.1.2 MCSD_ALLOW_ROLLBACK=1
	if [ "$exit_code" -eq 0 ] && [ "$(stamp_of "$base")" = "$hotfix_sha" ]; then
		ok "$name REF=v0.1.2 over v0.2.0, MCSD_ALLOW_ROLLBACK=1: deploys it"
	else
		fail_test "$name REF=v0.1.2 over v0.2.0, MCSD_ALLOW_ROLLBACK=1: expected exit 0 and the stamp at $hotfix_sha, got $exit_code and '$(stamp_of "$base")' -- $output"
	fi
	rm -rf "$base"
done

echo
echo "=== the version a build of main stamps ==="

# 26. A build of main on a tagged commit does not stamp the bare tag.
# Only a release deploy rebuilds every component, so only it stamps the bare
# tag. A deploy of main rebuilds what changed: here the api alone, on a commit
# tagged v0.1.0-rc.1, beside images of another release. With the bare tag those
# would read as two releases on one healthy stack. deploy.sh and `make build`
# stamp main the same way.
{
	base="$(make_fixture)"
	seed_stamp "$base" "$(head_sha "$base")"
	advance "$base" api/main.py v2
	tag_release "$base" v0.1.0-rc.1
	want="v0.1.0-rc.1-0-g$(git -C "$base/work" rev-parse --short HEAD)"

	for run in "update.sh:api" "deploy.sh:api relay worker" "make build:api relay worker"; do
		name="${run%%:*}"
		case "$name" in
			update.sh) run_update "$base" ;;
			deploy.sh) run_script "$base" "$DEPLOY_SCRIPT" ;;
			*)
				: > "$base/docker.log"
				(
					cd "$base/repo" || exit 99
					env -u MAKEFLAGS -u MAKELEVEL PATH="$base/bin:$PATH" MOCK_LOG="$base/docker.log" \
						make -f "$MAKEFILE" build > /dev/null 2>&1
				)
				docker_log="$(cat "$base/docker.log")"
				;;
		esac
		for component in ${run#*:}; do
			case "$docker_log" in
				*"--build-arg VERSION=${want} -t mcsd-${component}:dev"*)
					ok "$name on a tagged commit of main: ${component} is built with VERSION=${want}" ;;
				*)
					fail_test "$name on a tagged commit of main: ${component} is not built with VERSION=${want} -- $docker_log" ;;
			esac
		done
	done
	rm -rf "$base"
}

echo
echo "=== the first run after a merge that changes the script ==="

# 27. The steps after the checkout are the merged script's.
# A merge changes how the script builds, as one adding a build argument does.
# bash goes on reading the file it opened before the checkout replaced it, so
# without a hand-off the first run builds the old way, stamps the commit, and
# the next run finds nothing to do. The merge here touches api/ too, so
# update.sh rebuilds the api.
for script in "$UPDATE_SCRIPT" "$DEPLOY_SCRIPT"; do
	name="$(basename "$script")"
	base="$(make_fixture)"
	seed_stamp "$base" "$(head_sha "$base")"
	advance "$base" api/main.py v2
	advance "$base" "scripts/$name" \
		"$(sed 's/--build-arg VERSION=/--build-arg MERGED=1 --build-arg VERSION=/' "$base/repo/scripts/$name")"
	run_script "$base" "$script"

	case "$docker_log" in
		*"--build-arg MERGED=1 --build-arg VERSION="*"-t mcsd-api:dev"*)
			ok "$name, first run after a merge that changes its build: builds the merged way" ;;
		*)
			fail_test "$name, first run after a merge that changes its build: built the old way (exit $exit_code) -- $docker_log -- $output" ;;
	esac
	rm -rf "$base"
done

# 28. A hand-off value from anyone else skips nothing.
# The hand-off binds MCSD_DEPLOY_CHECKED_OUT to the commit it checked out and to
# its own process. A value set from outside, as an export or a make variable
# would, is ignored: junk, or HEAD's commit with another process's PID. The
# rollback guard still refuses v0.1.0 under a stamp with a migration it lacks,
# and a deploy of main still runs the preflight on origin/main's tip.
for script in "$UPDATE_SCRIPT" "$DEPLOY_SCRIPT"; do
	name="$(basename "$script")"
	for form in junk "another process"; do
		base="$(make_fixture)"
		advance "$base" api/migrations/versions/0001_a.py a
		tag_release "$base" v0.1.0
		advance "$base" api/migrations/versions/0002_b.py b
		tip="$(git -C "$base/work" rev-parse HEAD)"
		seed_stamp "$base" "$tip"
		value=junk
		if [ "$form" != junk ]; then
			value="$(head_sha "$base"):$$"
		fi

		run_script "$base" "$script" REF=v0.1.0 MCSD_DEPLOY_CHECKED_OUT="$value"
		if [ "$exit_code" -ne 0 ] && [ -z "$docker_log" ]; then
			ok "$name, MCSD_DEPLOY_CHECKED_OUT from $form: the rollback guard still refuses"
		else
			fail_test "$name, MCSD_DEPLOY_CHECKED_OUT from $form: expected a refusal and no docker command, got exit $exit_code -- $docker_log -- $output"
		fi

		run_script "$base" "$script" MCSD_DEPLOY_CHECKED_OUT="$value" \
			MOCK_PREFLIGHT_ARGS="$base/preflight.args"
		if [ "$(cat "$base/preflight.args" 2> /dev/null)" = "main $tip" ]; then
			ok "$name, MCSD_DEPLOY_CHECKED_OUT from $form: the preflight still runs"
		else
			fail_test "$name, MCSD_DEPLOY_CHECKED_OUT from $form: the preflight got '$(cat "$base/preflight.args" 2> /dev/null)', expected 'main $tip' -- $output"
		fi
		rm -rf "$base"
	done
done

echo
echo "=== a build that fails part-way ==="

# 29. The next deploy starts no image the failed build built.
# A release deploy builds every component, one after another, and here the
# worker's build fails after the api's and the relay's have succeeded. The run
# stops before `docker compose up -d`. The next update of main rebuilds the
# relay alone, and its `up -d` starts what the :dev tags name: an api built from
# the failed release would run beside a worker of another revision. Each image
# in the stub is named after the run that built it.
for script in "$UPDATE_SCRIPT" "$DEPLOY_SCRIPT"; do
	name="$(basename "$script")"
	base="$(make_fixture)"
	mkdir "$base/images"
	run_script "$base" "$DEPLOY_SCRIPT" MOCK_IMAGES="$base/images" MOCK_RUN=first
	advance "$base" docs/notes.md v2
	tag_release "$base" v0.2.0
	run_script "$base" "$script" REF=v0.2.0 MOCK_IMAGES="$base/images" MOCK_RUN=failed \
		MOCK_BUILD_FAIL='*./worker'
	failed_exit="$exit_code"
	advance "$base" relay/main.go v2
	run_update "$base" MOCK_IMAGES="$base/images" MOCK_RUN=next

	if [ "$failed_exit" -ne 0 ]; then
		ok "$name REF=v0.2.0, worker build failing: exits non-zero"
	else
		fail_test "$name REF=v0.2.0, worker build failing: expected a non-zero exit"
	fi
	case "$docker_log" in
		*"started api=first relay=next worker=first"*)
			ok "$name REF=v0.2.0 failed, then make update: starts the relay it rebuilt and no image of the failed run" ;;
		*)
			fail_test "$name REF=v0.2.0 failed, then make update: expected api=first relay=next worker=first -- $docker_log -- $output" ;;
	esac
	tags="$(ls "$base/images")"
	if [ "$tags" = "$(printf 'mcsd-api:dev\nmcsd-relay:dev\nmcsd-worker:dev')" ]; then
		ok "$name REF=v0.2.0 failed, then make update: leaves no tag but the three :dev"
	else
		fail_test "$name REF=v0.2.0 failed, then make update: expected only the three :dev tags, got ${tags//$'\n'/ }"
	fi
	rm -rf "$base"
done

echo
echo "Results: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
