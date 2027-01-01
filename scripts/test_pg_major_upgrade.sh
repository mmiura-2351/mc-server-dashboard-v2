#!/usr/bin/env bash
#
# test_pg_major_upgrade.sh: unit tests for scripts/pg_major_upgrade.sh, the
# deliberately-invoked Postgres major upgrade.
#
# Same shape as test_deploy_preflight.sh: `sg` and `docker` are stubbed on PATH,
# so these tests never reach a real Docker daemon and never touch the live
# db-data volume. The stub answers `compose config/stop/down/up/exec`,
# `volume ls/rm` and `run --rm` from MOCK_* environment variables and records
# every invocation in MOCK_LOG, which is what the ordering assertions
# below read.
#
# What this suite exists to pin -- the migration is destructive and irreversible,
# so the interesting cases are all about what must NOT have happened yet:
#   * a failed or truncated dump aborts with the volume still there;
#   * the archive exists before the original volume is released;
#   * the dump is taken by the major that wrote the cluster, never a newer one.
#
# Exit code: 0 = all pass, non-zero = at least one failure.
set -uo pipefail

# Drop GIT_* leaks from any enclosing hook / test runner (pre-push runs this via
# `make check`), so the temp repos below are truly isolated.
unset "${!GIT_@}"

SCRIPTS_DIR="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$SCRIPTS_DIR/pg_major_upgrade.sh"
if [ ! -x "$SCRIPT" ]; then
	echo "FAIL: script not found or not executable: $SCRIPT" >&2
	exit 1
fi

pass=0
fail=0

ok()        { echo "  PASS: $1"; pass=$((pass + 1)); }
fail_test() { echo "  FAIL: $1"; fail=$((fail + 1)); }

write_compose() {
	printf 'services:\n  db:\n    image: %s\n    volumes:\n      - db-data:/var/lib/postgresql\nvolumes:\n  db-data:\n' \
		"$2" > "$1/compose.yaml"
}

# Fixture: a clean temp repo on 'main' with an 'origin', plus stub `sg` and
# `docker` in a sibling bin/ (outside the repo, or the stubs would make the
# working tree dirty). Prints the base dir.
#
#   make_fixture [old image] [new image]
#
# Two commits: the first pins the OLD image (the revision the running stack was
# built from), the second pins the NEW one, and the checkout is left on the
# second. That is the state the operator is in when they run this script: the
# checkout has already moved. Passing the same image twice leaves a single
# commit, which is what a checkout that has NOT moved looks like: the new
# revision is not in its history yet.
make_fixture() {
	local old_image="${1:-postgres:17}" new_image="${2:-postgres:18}" base dir bin
	base="$(mktemp -d)"
	dir="$base/repo"
	bin="$base/bin"
	mkdir -p "$dir" "$bin" "$base/out"
	git -C "$dir" init -b main -q
	git -C "$dir" config user.email "test@example.com"
	git -C "$dir" config user.name "Test"
	write_compose "$dir" "$old_image"
	# Mirrors the real repo: the incomplete-upgrade sentinel is gitignored, so
	# writing it must not make the tree dirty for the next run's precondition.
	printf '.pg-upgrade-incomplete\n' > "$dir/.gitignore"
	git -C "$dir" add compose.yaml .gitignore
	git -C "$dir" commit -q -m "init"
	if [ "$new_image" != "$old_image" ]; then
		write_compose "$dir" "$new_image"
		git -C "$dir" commit -q -am "bump the db image"
	fi

	git init -q --bare "$base/origin.git"
	git -C "$dir" remote add origin "$base/origin.git"
	git -C "$dir" push -q origin main

	# `sg <group> -c <command>` -- run the command string, ignoring the group.
	# `exec` so stdin, stdout and the exit status all pass straight through: the
	# script pipes a dump out of one invocation and back into another.
	cat > "$bin/sg" << 'SGEOF'
#!/bin/sh
exec sh -c "$3"
SGEOF

	cat > "$bin/docker" << 'DOCKEREOF'
#!/bin/sh
log() { [ -n "${MOCK_LOG:-}" ] && echo "$*" >> "$MOCK_LOG"; return 0; }
# MOCK_LOG's records join argv with spaces, which cannot tell a value a shell
# split on the way here from one that arrived whole. MOCK_ARGV_LOG records one
# ARGUMENT per line, which can (#2308).
[ -n "${MOCK_ARGV_LOG:-}" ] && printf '%s\n' "$@" >> "$MOCK_ARGV_LOG"

case "$1 $2" in
	"compose config" | "compose -f")
		if [ "$2" = "-f" ]; then
			yaml="$(cat)"
		else
			yaml="$(cat compose.yaml)"
		fi
		image="$(printf '%s\n' "$yaml" | sed -n 's/^[[:space:]]*image:[[:space:]]*//p' | head -1)"
		log "compose config $image"
		printf '{"services": {"db": {"image": "%s", "environment": {"POSTGRES_USER": "%s", "POSTGRES_DB": "%s"}}}, "volumes": {"db-data": {"name": "%s"}}}\n' \
			"$image" "${MOCK_PG_USER-mcsd}" "${MOCK_PG_DB-mcsd}" "${MOCK_VOLUME_NAME-testproj_db-data}"
		;;
	"volume ls")
		# Listing rather than inspecting is what makes "no such volume"
		# distinguishable from "the daemon did not answer" (#2301).
		[ "${MOCK_VOLUME_LS_FAILS:-0}" = "1" ] && exit 1
		echo "${MOCK_VOLUME_NAME-testproj_db-data}-old"
		[ "${MOCK_VOLUME_EXISTS:-1}" = "1" ] && echo "${MOCK_VOLUME_NAME-testproj_db-data}"
		exit 0
		;;
	"volume rm")
		# Both guarantees this script makes are about what exists at the instant
		# the original volume is released, so both are sampled here rather than
		# after the fact: a surviving copy of the data (the archive), and a record
		# that this deployment currently has no working database (the sentinel).
		# Ordering IS the mechanism for each -- written afterwards, either one
		# leaves a window in which it is not true.
		archive_present=no
		ls "${MCSD_PG_UPGRADE_DIR:-/nonexistent}"/*.tar.gz > /dev/null 2>&1 && archive_present=yes
		# cwd is the repo root (the script cd's there and never leaves), the same
		# assumption the `compose config` branch above makes.
		sentinel_present=no
		[ -f .pg-upgrade-incomplete ] && sentinel_present=yes
		log "volume rm $3 archive_present=$archive_present sentinel_present=$sentinel_present"
		;;
	"run --rm")
		case "$*" in
			*probedata*)
				# The probe command itself failing (a daemon hiccup, an
				# unreadable PG_VERSION) -- distinct from it succeeding and
				# finding nothing, which is MOCK_PG_VERSION=.
				[ "${MOCK_PROBE_FAILS:-0}" = "1" ] && exit 1
				printf '%s\n' "${MOCK_PG_VERSION-17}"
				;;
			*/out/*)
				log "archive $*"
				# The archive name is the LAST argument: the script hands it to
				# the container's `sh -c` as a positional parameter instead of
				# interpolating it into the script text (#2308), so reading it
				# back has to be argument-wise too -- a whitespace-delimited read
				# of "$*" would cut a name with a space in it in half.
				for arg in "$@"; do name="$arg"; done
				# The container's tar writes the archive under the image's umask
				# (0022), not the script's.
				umask 022
				stage="$(mktemp -d)"
				echo "17" > "$stage/PG_VERSION"
				case "${MOCK_TAR_MODE:-ok}" in
					fail)
						exit 1
						;;
					corrupt)
						# tar exits 0 and a file appears, but the bytes are not a
						# readable archive -- what a truncated write looks like.
						printf 'not a tarball' > "${MCSD_PG_UPGRADE_DIR}/${name}"
						;;
					empty)
						# A perfectly readable archive of the wrong thing.
						rm -f "$stage/PG_VERSION"
						echo "x" > "$stage/unrelated"
						tar czf "${MCSD_PG_UPGRADE_DIR}/${name}" -C "$stage" . || exit 1
						;;
					*)
						# A real archive: the script verifies it by listing it back.
						tar czf "${MCSD_PG_UPGRADE_DIR}/${name}" -C "$stage" . || exit 1
						;;
				esac
				rm -rf "$stage"
				;;
			*)
				echo "stub docker: unexpected run: $*" >&2
				exit 2
				;;
		esac
		;;
	"compose stop" | "compose down" | "compose up")
		log "$*"
		# A seam for the one thing a stub cannot express as a return value: the
		# world changing underneath the run. MOCK_ON_STOP fires at the writers
		# stop -- after the facts have been resolved, before the checkout is
		# advanced -- which is the window a push to origin/main lands in.
		[ "$2" = "stop" ] && [ -n "${MOCK_ON_STOP:-}" ] && sh "$MOCK_ON_STOP"
		;;
	"compose exec")
		case "$*" in
			*pg_isready*)
				# The official image's entrypoint runs a temporary bootstrap
				# server on the UNIX SOCKET (listen_addresses='') before the real
				# one, so `up --wait`'s healthcheck can pass while TCP is still
				# closed. MOCK_TCP_READY_AFTER models that window: the first N
				# TCP probes are refused, as they are against the real image.
				n=$(cat "${MCSD_PG_UPGRADE_DIR}/.tcp-probes" 2>/dev/null || echo 0)
				n=$((n + 1))
				echo "$n" > "${MCSD_PG_UPGRADE_DIR}/.tcp-probes"
				if [ "$n" -le "${MOCK_TCP_READY_AFTER:-0}" ]; then
					log "tcp-probe-refused $*"
					exit 1
				fi
				log "tcp-ready $*"
				;;
			*"pg_dumpall --version"*)
				log "version-probe $*"
				printf 'pg_dumpall (PostgreSQL) %s.6\n' "${MOCK_RUNNING_MAJOR:-17}"
				;;
			*pg_dumpall*)
				log "dump $*"
				case "${MOCK_DUMP_MODE:-ok}" in
					fail)
						# Deliberately a COMPLETE-looking dump, marker and all,
						# from a command that exits non-zero: only checking
						# pg_dumpall's own status can catch this one.
						printf -- '--\n-- PostgreSQL database cluster dump\n--\nCREATE ROLE mcsd;\n'
						printf -- '--\n-- PostgreSQL database cluster dump complete\n--\n\n'
						echo "pg_dumpall: error: query failed" >&2
						exit 1
						;;
					truncated)
						# Non-empty, plausible, and silently missing its tail --
						# exactly the shape a broken pipe or a full disk leaves.
						printf -- '--\n-- PostgreSQL database cluster dump\n--\nCREATE ROLE mcsd;\nCOPY public.servers (id) FROM std\n'
						;;
					*)
						# Shaped like a real pg_dumpall (verified against
						# postgres:17): the bootstrap role's CREATE is a bare
						# line of its own followed by the ALTER that carries its
						# attributes, and the app database is recreated with the
						# old cluster's encoding and locale.
						# MOCK_DUMP_USER and MOCK_DUMP_DB are the two names as the
						# dump writes them, double quotes included.
						user="${MOCK_DUMP_USER-mcsd}"
						db="${MOCK_DUMP_DB-mcsd}"
						createdb="CREATE DATABASE $db WITH TEMPLATE = template0 ENCODING = 'UTF8' LOCALE = 'en_US.utf8';"
						printf -- '--\n-- PostgreSQL database cluster dump\n--\n'
						printf 'CREATE ROLE %s;\n' "$user"
						[ "${MOCK_DUMP_MODE:-ok}" = "double_role" ] && printf 'CREATE ROLE %s;\n' "$user"
						printf "ALTER ROLE %s WITH SUPERUSER LOGIN PASSWORD 'SCRAM-SHA-256\$4096:x';\n" "$user"
						printf 'CREATE ROLE reporter;\n'
						[ "${MOCK_DUMP_MODE:-ok}" != "no_createdb" ] && printf '%s\n' "$createdb"
						[ "${MOCK_DUMP_MODE:-ok}" = "double_createdb" ] && printf '%s\n' "$createdb"
						printf 'COPY public.servers (id, name) FROM stdin;\n1\\talpha\n\\.\n'
						printf -- '--\n-- PostgreSQL database cluster dump complete\n--\n\n'
						;;
				esac
				;;
			*-tAc*)
				log "table-count $*"
				printf '%s\n' "${MOCK_TABLE_COUNT:-42}"
				;;
			*"DROP DATABASE"*)
				log "dropdb $*"
				[ "${MOCK_DROPDB_FAILS:-0}" = "1" ] && exit 1
				;;
			*psql*)
				# Keep the restore's stdin so a test can assert what the script
				# actually fed psql (and so the writer never sees SIGPIPE).
				cat > "${MCSD_PG_UPGRADE_DIR}/restore-stdin.sql"
				log "restore $*"
				[ "${MOCK_RESTORE_FAILS:-0}" = "1" ] && exit 1
				;;
			*)
				echo "stub docker: unexpected exec: $*" >&2
				exit 2
				;;
		esac
		;;
	*)
		echo "stub docker: unexpected invocation: $*" >&2
		exit 2
		;;
esac
exit 0
DOCKEREOF

	chmod +x "$bin/sg" "$bin/docker"
	echo "$base"
}

# Run the upgrade inside a fixture; captures stdout+stderr in `output`, the
# status in `exit_code`, and the stub's invocation trace in `log`.
run_upgrade() {
	local base="$1"
	shift
	exit_code=0
	output="$(
		cd "$base/repo" || exit 99
		env PATH="$base/bin:$PATH" \
			MCSD_PG_UPGRADE_DIR="$base/out" \
			MOCK_LOG="$base/docker.log" \
			"$@" bash "$SCRIPT" 2>&1
	)" || exit_code=$?
	log="$(cat "$base/docker.log" 2>/dev/null || true)"
}

# The section-2b refusals (a previous run did not finish) must print the SAME
# executable recovery sequence die_recoverable prints, reconstructed from the
# sentinel. That operator is the one coming back after a crash or a reboot, quite
# possibly without the original run's output still on screen, so the paths alone
# are not enough.
assert_recovery_commands() {
	local label="$1" base="$2" needle recorded_rev after
	for needle in \
		"docker compose down" \
		"docker volume create testproj_db-data" \
		"tar xzf /src/pg17-testproj_db-data.tar.gz" \
		"MCSD_ALLOW_PRIMARY_BRANCH=1 git checkout" \
		"docker compose up -d --wait db" \
		"rm $base/repo/.pg-upgrade-incomplete"; do
		case "$output" in
			*"$needle"*) ok "$label: recovery commands include '$needle'" ;;
			*) fail_test "$label: recovery commands lack '$needle' -- $output" ;;
		esac
	done

	# Reconstructed from the UNFINISHED run's record, never from this run's
	# state: the volume now holds the target major, or nothing, or something this
	# run could not read. A recovery that named this run's numbers would put back
	# the wrong thing, or nothing at all.
	case "$output" in
		*"PostgreSQL 17 data back"*)
			ok "$label: recovery targets the unfinished run's old major" ;;
		*)
			fail_test "$label: recovery does not name PostgreSQL 17 as the data to put back -- $output" ;;
	esac
	recorded_rev="$(sed -n 's/^old_revision	//p' "$base/repo/.pg-upgrade-incomplete")"
	case "$output" in
		*"git checkout ${recorded_rev}"*)
			ok "$label: recovery checks out the revision the sentinel recorded" ;;
		*)
			fail_test "$label: recovery does not check out the recorded revision '${recorded_rev}' -- $output" ;;
	esac

	# "Recover from that run's archive (below)" has to point AT something: the
	# archive path itself was printed above, in the sentinel dump.
	after="${output#*Recover from that run}"
	case "$after" in
		*"docker volume create"*)
			ok "$label: the '(below)' pointer is followed by the commands" ;;
		*)
			fail_test "$label: nothing follows the '(below)' pointer -- $output" ;;
	esac
}

# Nothing irreversible has happened: the stack was not taken down, the volume
# was not removed, and no archive was written.
assert_nothing_destructive() {
	local label="$1" base="$2"
	case "$log" in
		*"compose down"*) fail_test "$label: took the stack down -- $log" ;;
		*"volume rm"*)    fail_test "$label: removed the db-data volume -- $log" ;;
		*)                ok "$label: the original volume is untouched" ;;
	esac
}

echo "=== pg_major_upgrade tests ==="

# 1. Nothing pending: the volume already holds the target major.
# Re-running after a successful upgrade must detect there is nothing to do
# rather than start over.
{
	base="$(make_fixture postgres:18 postgres:18)"
	run_upgrade "$base" MOCK_PG_VERSION=18
	if [ "$exit_code" -eq 0 ]; then
		ok "no upgrade pending: exits 0"
	else
		fail_test "no upgrade pending: expected exit 0, got $exit_code -- $output"
	fi
	case "$output" in
		*"nothing to do"*) ok "no upgrade pending: says so" ;;
		*) fail_test "no upgrade pending: no explanation -- $output" ;;
	esac
	assert_nothing_destructive "no upgrade pending" "$base"
	rm -rf "$base"
}

# 1b. Run BEFORE the checkout moves -- nothing to do, and say why.
# A checkout that has not moved still pins the old image, so it matches the
# volume and this exits "nothing to do" -- which is true of THIS checkout and the
# exact opposite of what the operator wanted to hear. It has to name the step
# that takes the new revision, or they read it as "no upgrade is pending" and
# deploy into the entrypoint abort.
{
	base="$(make_fixture postgres:17 postgres:17)"
	run_upgrade "$base" MOCK_PG_VERSION=17
	if [ "$exit_code" -eq 0 ]; then
		ok "not pulled yet: exits 0"
	else
		fail_test "not pulled yet: expected exit 0, got $exit_code -- $output"
	fi
	case "$output" in
		*"scripts/deploy_ref.sh"*)
			ok "not pulled yet: points at the checkout move that would make an upgrade pending" ;;
		*)
			fail_test "not pulled yet: 'nothing to do' with no mention of pulling -- $output" ;;
	esac
	assert_nothing_destructive "not pulled yet" "$base"
	rm -rf "$base"
}

# 2. No db-data volume at all -- nothing to migrate.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_VOLUME_EXISTS=0
	if [ "$exit_code" -eq 0 ]; then
		ok "no db-data volume: exits 0"
	else
		fail_test "no db-data volume: expected exit 0, got $exit_code -- $output"
	fi
	assert_nothing_destructive "no db-data volume" "$base"
	rm -rf "$base"
}

# 3. The volume exists but holds no cluster -- nothing to migrate.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=
	if [ "$exit_code" -eq 0 ]; then
		ok "volume without a cluster: exits 0"
	else
		fail_test "volume without a cluster: expected exit 0, got $exit_code -- $output"
	fi
	assert_nothing_destructive "volume without a cluster" "$base"
	rm -rf "$base"
}

# 4. The cluster is NEWER than the target -- not a case this handles.
{
	base="$(make_fixture postgres:18 postgres:17)"
	run_upgrade "$base" MOCK_PG_VERSION=18 MOCK_RUNNING_MAJOR=18
	if [ "$exit_code" -ne 0 ]; then
		ok "cluster newer than the target: refused"
	else
		fail_test "cluster newer than the target: expected refusal, got exit 0 -- $output"
	fi
	assert_nothing_destructive "cluster newer than the target" "$base"
	rm -rf "$base"
}

# 5. The running db is ALREADY the new major -- refuse before dumping.
# The ordering constraint the whole script hangs on: postgres:18 ships no
# PostgreSQL 17 binary, so a dump taken after the image swap is not a dump of
# this cluster. Refuse rather than produce one.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_RUNNING_MAJOR=18
	if [ "$exit_code" -ne 0 ]; then
		ok "running db is the new major: refused"
	else
		fail_test "running db is the new major: expected refusal, got exit 0 -- $output"
	fi
	case "$log" in
		*"dump "*) fail_test "running db is the new major: dumped anyway -- $log" ;;
		*) ok "running db is the new major: no dump was taken" ;;
	esac
	assert_nothing_destructive "running db is the new major" "$base"
	rm -rf "$base"
}

# 6. pg_dumpall exits non-zero -- abort with the volume intact.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_DUMP_MODE=fail
	if [ "$exit_code" -ne 0 ]; then
		ok "pg_dumpall fails: refused"
	else
		fail_test "pg_dumpall fails: expected refusal, got exit 0 -- $output"
	fi
	assert_nothing_destructive "pg_dumpall fails" "$base"
	rm -rf "$base"
}

# 7. A truncated dump -- non-empty, plausible, no completion marker.
# pg_dumpall exits 0 into a file that stops mid-COPY. Checking that a file
# appeared is not verification.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_DUMP_MODE=truncated
	if [ "$exit_code" -ne 0 ]; then
		ok "truncated dump: refused"
	else
		fail_test "truncated dump: expected refusal, got exit 0 -- $output"
	fi
	assert_nothing_destructive "truncated dump" "$base"
	rm -rf "$base"
}

# 8. The archive is no good -- abort before the volume is released.
# Three shapes, because "an archive file exists" is as weak a claim as "a dump
# file exists": tar can fail outright, exit 0 over unreadable bytes, or produce
# a perfectly readable archive of the wrong thing.
for tar_mode in fail corrupt empty; do
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 "MOCK_TAR_MODE=$tar_mode"
	if [ "$exit_code" -ne 0 ]; then
		ok "archive ($tar_mode): refused"
	else
		fail_test "archive ($tar_mode): expected refusal, got exit 0 -- $output"
	fi
	case "$log" in
		*"volume rm"*) fail_test "archive ($tar_mode): removed the volume anyway -- $log" ;;
		*) ok "archive ($tar_mode): the original volume is untouched" ;;
	esac
	rm -rf "$base"
done

# 9. The happy path, end to end.
{
	base="$(make_fixture)"
	head_before="$(git -C "$base/repo" rev-parse HEAD)"
	# As on a real run, the artifact directory does not exist yet, and the umask
	# is the stock 022 that leaves new files readable by every local account.
	rmdir "$base/out"
	saved_umask="$(umask)"
	umask 022
	run_upgrade "$base" MOCK_PG_VERSION=17
	umask "$saved_umask"
	if [ "$exit_code" -eq 0 ]; then
		ok "happy path: exits 0"
	else
		fail_test "happy path: expected exit 0, got $exit_code -- $output"
	fi
	case "$output" in
		*"Bring the rest of the stack up:  make update REF=<REF>"*)
			ok "happy path: the checklist's make update carries no override" ;;
		*) fail_test "happy path: the checklist's make update is not the plain command -- $output" ;;
	esac

	# The invariant: a readable copy of the data that is not the file just
	# written exists at every instant. The archive is what holds it once the
	# volume goes.
	case "$log" in
		*"volume rm testproj_db-data archive_present=yes"*)
			ok "happy path: the archive exists before the volume is released" ;;
		*)
			fail_test "happy path: no archive when the volume was released -- $log" ;;
	esac

	# The sentinel has to be down BEFORE the volume goes, not after: written
	# afterwards there is a window in which the deployment has no working
	# database and nothing records it -- exactly the state it exists to make
	# detectable, and a window a crash or Ctrl-C would land in.
	case "$log" in
		*"volume rm testproj_db-data archive_present=yes sentinel_present=yes"*)
			ok "happy path: the sentinel is written before the volume is released" ;;
		*)
			fail_test "happy path: no sentinel when the volume was released -- $log" ;;
	esac

	# Order: dump -> down -> archive -> volume rm -> up --wait db -> drop the
	# freshly initdb'd database -> restore.
	order="$(printf '%s\n' "$log" | sed -n \
		-e 's/^dump .*/dump/p' \
		-e 's/^compose down.*/down/p' \
		-e 's/^archive .*/archive/p' \
		-e 's/^volume rm .*/rm/p' \
		-e 's/^compose up.*/up/p' \
		-e 's/^dropdb .*/dropdb/p' \
		-e 's/^restore .*/restore/p' | tr '\n' ' ')"
	case "$order" in
		"dump down archive rm up dropdb restore "*)
			ok "happy path: dump, archive, release, restore -- in that order" ;;
		*)
			fail_test "happy path: wrong order -- '$order' from $log" ;;
	esac

	# Without -T Compose allocates a TTY and mangles the redirected SQL.
	case "$log" in
		*"exec -T db pg_dumpall -U"*) ok "happy path: the dump uses -T" ;;
		*) fail_test "happy path: the dump has no -T -- $log" ;;
	esac
	case "$log" in
		*"restore compose exec -T db psql"*) ok "happy path: the restore uses -T" ;;
		*) fail_test "happy path: the restore has no -T -- $log" ;;
	esac

	# --wait, so the restore cannot race initdb on the fresh volume.
	case "$log" in
		*"compose up -d --wait db"*) ok "happy path: waits for the new db to be healthy" ;;
		*) fail_test "happy path: did not wait for the new db -- $log" ;;
	esac

	# The restore runs against the NEW major because the operator moved the
	# checkout before invoking this -- the script does not move it itself, and must
	# not: a run that did would be validating one revision and deploying another,
	# and the revision it came from would be gone from HEAD by the time the
	# recovery block needs it.
	if grep -q 'postgres:18' "$base/repo/compose.yaml"; then
		ok "happy path: the restore ran against the checkout's own revision"
	else
		fail_test "happy path: the checkout no longer pins the image the run validated"
	fi
	if [ "$(git -C "$base/repo" rev-parse HEAD)" = "$head_before" ]; then
		ok "happy path: the checkout is left exactly where the operator put it"
	else
		fail_test "happy path: the run moved HEAD from $head_before to $(git -C "$base/repo" rev-parse HEAD)"
	fi

	# Both artifacts survive the run, and the operator is told where they are
	# and that removing them is their call.
	if ls "$base"/out/*.sql > /dev/null 2>&1; then
		ok "happy path: the dump is kept"
	else
		fail_test "happy path: no dump left behind"
	fi
	if ls "$base"/out/*.tar.gz > /dev/null 2>&1; then
		ok "happy path: the volume archive is kept"
	else
		fail_test "happy path: no volume archive left behind"
	fi
	case "$output" in
		*"$base/out"*) ok "happy path: the report names the artifact directory" ;;
		*) fail_test "happy path: the report hides the artifacts -- $output" ;;
	esac
	# The dump and the archive hold password hashes and session data. The
	# directory's mode is what keeps the archive from other accounts, since the
	# container writes it 0644.
	artifact_modes="$(stat -c '%a %n' "$base/out" "$base/out/pg17-dumpall.sql" 2>&1)"
	if [ "$artifact_modes" = "700 $base/out
600 $base/out/pg17-dumpall.sql" ]; then
		ok "happy path: the artifact directory is 0700 and the dump 0600"
	else
		fail_test "happy path: other accounts can read the artifacts -- $artifact_modes"
	fi

	# psql exits 0 after a statement that errored unless this is set, so without
	# it a failed COPY leaves a half-restored database reported as a success.
	case "$log" in
		*"restore compose exec -T db psql -v ON_ERROR_STOP=1"*)
			ok "happy path: the restore runs with ON_ERROR_STOP=1" ;;
		*)
			fail_test "happy path: the restore tolerates statement errors -- $log" ;;
	esac

	# The two collisions with what the new container's initdb already did are
	# removed rather than tolerated -- that is what lets ON_ERROR_STOP stay on.
	# Here-strings, not pipes: each of these matches a line with more of the dump
	# behind it, so a quiet grep reading from a pipe could leave `printf` to die of
	# SIGPIPE and `pipefail` to report the match as a miss
	# (scripts/test_shell_pipefail.sh).
	fed="$(cat "$base/out/restore-stdin.sql" 2>/dev/null || true)"
	if grep -qxF 'CREATE ROLE mcsd;' <<< "$fed"; then
		fail_test "happy path: the bootstrap role's CREATE was fed to psql -- it errors"
	else
		ok "happy path: the bootstrap role's CREATE is filtered out"
	fi
	# ...and only that one line: the ALTER carries the attributes and password.
	if grep -q '^ALTER ROLE mcsd WITH' <<< "$fed"; then
		ok "happy path: the bootstrap role's ALTER still runs"
	else
		fail_test "happy path: the role's attributes were filtered away too -- $fed"
	fi
	if grep -q '^CREATE ROLE reporter;' <<< "$fed"; then
		ok "happy path: other roles are untouched"
	else
		fail_test "happy path: a non-bootstrap role was filtered out -- $fed"
	fi
	if grep -q '^CREATE DATABASE mcsd WITH' <<< "$fed"; then
		ok "happy path: the dump's own CREATE DATABASE runs (original encoding/locale)"
	else
		fail_test "happy path: CREATE DATABASE was filtered out -- $fed"
	fi
	rm -rf "$base"
}

# 9b. The restore itself fails -- non-zero exit, and say it is partial.
# psql erroring out mid-restore is the case ON_ERROR_STOP=1 exists to produce;
# reporting success here is the worst outcome this script can have.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_RESTORE_FAILS=1
	if [ "$exit_code" -ne 0 ]; then
		ok "restore fails: exits non-zero"
	else
		fail_test "restore fails: expected a non-zero exit, got 0 -- $output"
	fi
	case "$output" in
		*PARTIALLY*) ok "restore fails: warns the database is partially restored" ;;
		*) fail_test "restore fails: no partial-restore warning -- $output" ;;
	esac
	# The two copies of the data must still be named as recoverable.
	case "$output" in
		*.tar.gz*) ok "restore fails: points at the surviving archive" ;;
		*) fail_test "restore fails: does not point at the archive -- $output" ;;
	esac
	rm -rf "$base"
}

# 9c. Dropping the freshly initdb'd database fails -- abort.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_DROPDB_FAILS=1
	if [ "$exit_code" -ne 0 ]; then
		ok "drop of the fresh database fails: exits non-zero"
	else
		fail_test "drop of the fresh database fails: expected a non-zero exit, got 0 -- $output"
	fi
	case "$log" in
		*"restore "*) fail_test "drop failed but the restore ran anyway -- $log" ;;
		*) ok "drop of the fresh database fails: no restore was attempted" ;;
	esac
	rm -rf "$base"
}

# 9d. A dump whose bootstrap role this script cannot pin down -- refuse.
# The filter is exact and counted. A dump that does not have exactly one
# `CREATE ROLE <user>;` line is one this script has misread, and guessing would
# either feed psql a statement that errors under ON_ERROR_STOP or silently drop
# more than intended.
for dump_mode in double_role; do
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 "MOCK_DUMP_MODE=$dump_mode"
	if [ "$exit_code" -ne 0 ]; then
		ok "dump with an unreadable bootstrap role ($dump_mode): refused"
	else
		fail_test "dump with an unreadable bootstrap role ($dump_mode): expected refusal, got 0 -- $output"
	fi
	case "$log" in
		*"restore "*) fail_test "$dump_mode: restored anyway -- $log" ;;
		*) ok "$dump_mode: no restore was attempted" ;;
	esac
	rm -rf "$base"
done

# 9e. A dump with no CREATE DATABASE for POSTGRES_DB -- do not drop it.
# The drop exists solely to make room for the dump's own CREATE DATABASE. With
# no such statement there is nothing to make room for, and dropping would throw
# away the only database there is.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_DUMP_MODE=no_createdb
	if [ "$exit_code" -eq 0 ]; then
		ok "dump without CREATE DATABASE: still completes"
	else
		fail_test "dump without CREATE DATABASE: expected exit 0, got $exit_code -- $output"
	fi
	case "$log" in
		*dropdb*) fail_test "dump without CREATE DATABASE: dropped it anyway -- $log" ;;
		*) ok "dump without CREATE DATABASE: the database is left alone" ;;
	esac
	rm -rf "$base"
}

# 9f. Names that PostgreSQL writes in double quotes.
# pg_dumpall quotes a name with a character other than a lowercase letter, a
# digit or `_` in it. The bootstrap role's CREATE must still be found and
# filtered out, the database counted, and the DROP must name it in quotes.
while IFS='|' read -r user dump_user db dump_db; do
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 "MOCK_PG_USER=$user" "MOCK_DUMP_USER=$dump_user" \
		"MOCK_PG_DB=$db" "MOCK_DUMP_DB=$dump_db" MOCK_ARGV_LOG="$base/argv.log"
	fed="$(cat "$base/out/restore-stdin.sql" 2> /dev/null || true)"
	if [ "$exit_code" -eq 0 ] &&
		grep -qxF -- "DROP DATABASE IF EXISTS \"$db\"" "$base/argv.log" &&
		! grep -qxF -- "CREATE ROLE $dump_user;" <<< "$fed" &&
		grep -qF -- "CREATE DATABASE $dump_db WITH" <<< "$fed"; then
		ok "quoted names: user '$user' and database '$db' upgrade"
	else
		fail_test "quoted names: user '$user' and database '$db', exit $exit_code -- $output -- $log"
	fi
	rm -rf "$base"
done << 'NAMES'
mcsd|mcsd|my-db|"my-db"
us@er|"us@er"|mcsd|mcsd
Admin|"Admin"|My Db|"My Db"
NAMES

# 10. A dirty working tree -- refuse (HEAD is not what it would deploy).
{
	base="$(make_fixture)"
	echo "stray" > "$base/repo/stray.txt"
	run_upgrade "$base" MOCK_PG_VERSION=17
	if [ "$exit_code" -ne 0 ]; then
		ok "dirty working tree: refused"
	else
		fail_test "dirty working tree: expected refusal, got exit 0 -- $output"
	fi
	assert_nothing_destructive "dirty working tree" "$base"
	rm -rf "$base"
}

# 10b. The restore waits for the REAL server, not the bootstrap one.
# `up --wait` blocks on a healthcheck that the image's temporary bootstrap
# server answers over the unix socket; that server is then shut down. Anything
# the script sends in between dies with "the database system is shutting down".
# The TCP probe is the discriminator -- the bootstrap server has
# listen_addresses='' and can never answer it.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_TCP_READY_AFTER=3
	if [ "$exit_code" -eq 0 ]; then
		ok "bootstrap window: completes once the real server is up"
	else
		fail_test "bootstrap window: expected exit 0, got $exit_code -- $output"
	fi
	refused="$(printf '%s\n' "$log" | grep -c '^tcp-probe-refused' || true)"
	if [ "$refused" -eq 3 ]; then
		ok "bootstrap window: kept probing while TCP was refused ($refused times)"
	else
		fail_test "bootstrap window: expected 3 refused probes, saw $refused -- $log"
	fi
	# The one that matters: nothing was sent to the database during the window.
	order="$(printf '%s\n' "$log" | sed -n \
		-e 's/^compose up.*/up/p' \
		-e 's/^tcp-probe-refused.*/refused/p' \
		-e 's/^tcp-ready.*/ready/p' \
		-e 's/^dropdb .*/dropdb/p' \
		-e 's/^restore .*/restore/p' | tr '\n' ' ')"
	case "$order" in
		"up refused refused refused ready dropdb restore "*)
			ok "bootstrap window: no statement is sent before TCP is ready" ;;
		*)
			fail_test "bootstrap window: wrong order -- '$order'" ;;
	esac
	rm -rf "$base"
}

# 10c. An aborted run is not mistaken for a finished one on re-run.
# The dangerous chain: the restore aborts, the operator re-runs, and the volume
# now holds the TARGET major -- indistinguishable from a completed upgrade
# unless the script left something behind saying otherwise.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_RESTORE_FAILS=1
	if [ "$exit_code" -ne 0 ]; then
		ok "aborted run: first run exits non-zero"
	else
		fail_test "aborted run: first run unexpectedly succeeded -- $output"
	fi
	if [ -f "$base/repo/.pg-upgrade-incomplete" ]; then
		ok "aborted run: leaves the incomplete-upgrade sentinel"
	else
		fail_test "aborted run: no sentinel left behind"
	fi
	# Not just "left behind afterwards" -- already there when the volume went,
	# which is the only ordering that leaves no unrecorded window.
	case "$log" in
		*"volume rm testproj_db-data"*"sentinel_present=yes"*)
			ok "aborted run: the sentinel predates the volume removal" ;;
		*)
			fail_test "aborted run: the sentinel was written after the volume went -- $log" ;;
	esac

	# Re-run: the volume now holds 18, exactly as a completed upgrade would.
	run_upgrade "$base" MOCK_PG_VERSION=18
	if [ "$exit_code" -ne 0 ]; then
		ok "aborted run: the re-run refuses instead of reporting success"
	else
		fail_test "aborted run: the re-run reported success -- $output"
	fi
	case "$output" in
		*"PARTIALLY RESTORED"*) ok "aborted run: the re-run says the cluster is partial" ;;
		*) fail_test "aborted run: the re-run does not warn -- $output" ;;
	esac
	case "$output" in
		*"nothing to do"*) fail_test "aborted run: the re-run still says 'nothing to do' -- $output" ;;
		*) ok "aborted run: the re-run does not say 'nothing to do'" ;;
	esac
	# It must name the unfinished run's artifacts, or the operator cannot recover.
	case "$output" in
		*.tar.gz*) ok "aborted run: the re-run names the archive to recover from" ;;
		*) fail_test "aborted run: the re-run hides the archive -- $output" ;;
	esac
	assert_recovery_commands "aborted run" "$base"
	rm -rf "$base"
}

# 10d. A completed run clears the sentinel.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17
	if [ ! -f "$base/repo/.pg-upgrade-incomplete" ]; then
		ok "completed run: the sentinel is cleared"
	else
		fail_test "completed run: the sentinel was left behind"
	fi
	run_upgrade "$base" MOCK_PG_VERSION=18
	if [ "$exit_code" -eq 0 ]; then
		ok "completed run: the re-run is a no-op"
	else
		fail_test "completed run: the re-run failed -- $output"
	fi
	case "$output" in
		*"nothing to do"*) ok "completed run: the re-run says nothing to do" ;;
		*) fail_test "completed run: no 'nothing to do' -- $output" ;;
	esac
	rm -rf "$base"
}

# 10e. Failure after the volume is released prints the way back.
# An operator whose run failed never reaches the success report, so the failure
# has to print the recovery how-to itself.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_RESTORE_FAILS=1
	for needle in "docker volume create" "tar xzf" "MCSD_ALLOW_PRIMARY_BRANCH=1 git checkout" "docker compose up -d --wait db" ".pg-upgrade-incomplete"; do
		case "$output" in
			*"$needle"*) ok "failure path: recovery text includes '$needle'" ;;
			*) fail_test "failure path: recovery text lacks '$needle' -- $output" ;;
		esac
	done

	# The needles above pin the TEXT. What the operator actually hits is the repo's
	# post-checkout hook, which auto-restores the primary checkout to main
	# (docs/dev/AGENTS.md Section 1) -- so a plain `git checkout <sha>` there is
	# silently undone and the `up -d --wait db` on the next line would start the
	# NEW major on the OLD data, which is the abort this whole script exists to
	# avoid. The fixtures carry no core.hooksPath, so point this one at the real
	# hook and run the printed command through it.
	git -C "$base/repo" config core.hooksPath "$SCRIPTS_DIR/../.githooks"
	recovery_checkout="$(printf '%s\n' "$output" | grep 'git checkout ' | grep -v 'git checkout main' | head -n 1)"
	recovery_checkout="${recovery_checkout#pg upgrade:}"
	recovery_checkout="${recovery_checkout%%#*}"
	# Trailing spaces before the comment marker, so a suffix strip on the last
	# space yields "" -- and `git checkout ""` fails, leaving HEAD on main and
	# the negative control below passing for the wrong reason.
	recovery_sha="$(printf '%s\n' "$recovery_checkout" | sed -n 's/.*git checkout \([0-9a-f]\{7,\}\).*/\1/p')"

	# Negative control, so the assertions below cannot pass vacuously: if the hook
	# is not firing in this fixture at all, every checkout survives and the real
	# defect goes unnoticed.
	(cd "$base/repo" && git checkout "$recovery_sha") > /dev/null 2>&1
	if git -C "$base/repo" symbolic-ref --quiet HEAD > /dev/null; then
		ok "failure path: the hook is live in this fixture (a plain checkout is auto-restored)"
	else
		fail_test "failure path: the post-checkout hook did not fire -- the hook assertions would pass vacuously"
	fi

	# Same shell runs the command and reports the variable, so a leaked override
	# (`export`, or a form the hook needs kept set) is visible rather than hidden
	# by a subshell that was going to discard it anyway.
	leaked="$(cd "$base/repo" && eval "$recovery_checkout" > /dev/null 2>&1; printf '%s' "${MCSD_ALLOW_PRIMARY_BRANCH-unset}")"
	if git -C "$base/repo" symbolic-ref --quiet HEAD > /dev/null; then
		fail_test "failure path: the hook undid the printed recovery checkout -- back on $(git -C "$base/repo" symbolic-ref --short HEAD)"
	else
		ok "failure path: the printed recovery checkout survives the post-checkout hook"
	fi
	case "$(cat "$base/repo/compose.yaml")" in
		*postgres:17*) ok "failure path: the recovered checkout holds the old major's compose.yaml" ;;
		*) fail_test "failure path: the recovered checkout does not pin postgres:17 -- $(cat "$base/repo/compose.yaml")" ;;
	esac
	if [ "$leaked" = "unset" ]; then
		ok "failure path: the override does not persist in the operator's shell"
	else
		fail_test "failure path: MCSD_ALLOW_PRIMARY_BRANCH is left set to '$leaked' after the recovery checkout"
	fi
	rm -rf "$base"
}

# 10f. An ambiguous CREATE DATABASE is refused, like the role check.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_DUMP_MODE=double_createdb
	if [ "$exit_code" -ne 0 ]; then
		ok "two CREATE DATABASE statements: refused"
	else
		fail_test "two CREATE DATABASE statements: expected refusal, got 0 -- $output"
	fi
	case "$log" in
		*"restore "*) fail_test "two CREATE DATABASE statements: restored anyway -- $log" ;;
		*) ok "two CREATE DATABASE statements: no restore was attempted" ;;
	esac
	rm -rf "$base"
}

# 11. Nothing in the repo runs this script for you.
# A destructive, irreversible migration must not be a side effect of a routine
# deploy command. Mentioning it in a refusal message is fine; being executed by
# update.sh / deploy.sh / the Makefile is not.
{
	callers=""
	for f in "$SCRIPTS_DIR/update.sh" "$SCRIPTS_DIR/deploy.sh" "$SCRIPTS_DIR/../Makefile"; do
		# `make scripts-test` legitimately names THIS file; that is not a caller.
		# The second grep is not quiet, so it reads its input to the end and the
		# first one cannot be killed mid-write (scripts/test_shell_pipefail.sh).
		if [ -n "$(grep 'pg_major_upgrade' "$f" 2>/dev/null | grep -v 'test_pg_major_upgrade')" ]; then
			callers="$callers $f"
		fi
	done
	if [ -z "$callers" ]; then
		ok "no deploy path invokes the upgrade script"
	else
		fail_test "the upgrade script is invoked from:$callers"
	fi
}

# 10g. Killed between the volume removal and its replacement.
# The destructive phase releases the old volume and then asks compose to
# recreate it. A crash in between -- `kill -9`, a reboot, nothing a trap could
# ever catch -- leaves the sentinel on disk and NO volume at all. That is the
# exact state the script's FIRST "nothing to do" exit is written for, and there
# it is the most dangerous thing it could say: the data this deployment was
# running on is at that moment only in the dump and archive the sentinel names.
{
	base="$(make_fixture)"
	# An aborted run is how the fixture gets a genuine, correctly populated
	# sentinel; the volume state below is then set to what the crash leaves.
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_RESTORE_FAILS=1
	if [ -f "$base/repo/.pg-upgrade-incomplete" ]; then
		ok "crash before the replacement: the sentinel is on disk"
	else
		fail_test "crash before the replacement: no sentinel to test with -- $output"
	fi

	run_upgrade "$base" MOCK_VOLUME_EXISTS=0
	if [ "$exit_code" -ne 0 ]; then
		ok "crash before the replacement: the re-run refuses"
	else
		fail_test "crash before the replacement: expected a refusal, got exit 0 -- $output"
	fi
	case "$output" in
		*"nothing to do"*) fail_test "crash before the replacement: the re-run says 'nothing to do' -- $output" ;;
		*) ok "crash before the replacement: the re-run does not say 'nothing to do'" ;;
	esac
	case "$output" in
		*.tar.gz*) ok "crash before the replacement: the re-run names the archive to recover from" ;;
		*) fail_test "crash before the replacement: the re-run hides the archive -- $output" ;;
	esac
	# Nothing was restored into anything here -- there is no volume. Borrowing
	# the partially-restored wording would send the operator looking for a
	# half-written cluster that does not exist.
	case "$output" in
		*"PARTIALLY RESTORED"*) fail_test "crash before the replacement: calls a missing volume partially restored -- $output" ;;
		*) ok "crash before the replacement: does not claim a partial restore" ;;
	esac
	assert_recovery_commands "crash before the replacement" "$base"
	rm -rf "$base"
}

# 10h. Killed after the replacement, before initdb wrote PG_VERSION.
# The other half of the same window. Compose has recreated the volume but the
# new cluster's initdb has not written PG_VERSION yet, so the probe reports a
# volume that exists and holds nothing -- the script's SECOND "nothing to do"
# exit.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_RESTORE_FAILS=1
	if [ -f "$base/repo/.pg-upgrade-incomplete" ]; then
		ok "crash before initdb: the sentinel is on disk"
	else
		fail_test "crash before initdb: no sentinel to test with -- $output"
	fi

	run_upgrade "$base" MOCK_PG_VERSION=
	if [ "$exit_code" -ne 0 ]; then
		ok "crash before initdb: the re-run refuses"
	else
		fail_test "crash before initdb: expected a refusal, got exit 0 -- $output"
	fi
	case "$output" in
		*"nothing to do"*) fail_test "crash before initdb: the re-run says 'nothing to do' -- $output" ;;
		*) ok "crash before initdb: the re-run does not say 'nothing to do'" ;;
	esac
	case "$output" in
		*.tar.gz*) ok "crash before initdb: the re-run names the archive to recover from" ;;
		*) fail_test "crash before initdb: the re-run hides the archive -- $output" ;;
	esac
	case "$output" in
		*"PARTIALLY RESTORED"*) fail_test "crash before initdb: calls an empty volume partially restored -- $output" ;;
		*) ok "crash before initdb: does not claim a partial restore" ;;
	esac
	assert_recovery_commands "crash before initdb" "$base"
	rm -rf "$base"
}

# 10i. A stale marker does not block a legitimate upgrade.
# The sentinel check above refuses anything that is not an unambiguous pending
# upgrade. This is the line it must not cross: a volume still holding the OLD
# major cannot be the wreckage of a run that got past `docker volume rm`, so that
# upgrade proceeds whatever the marker says -- and completing it is what clears
# the marker. Otherwise one stale file would refuse every future upgrade with no
# way out but `rm`.
{
	base="$(make_fixture)"
	printf 'started\t2019-01-01T00:00:00Z\ncluster_major\t9\ntarget_major\t10\nvolume\tsome_other_deployments_volume\ndump\t/nonexistent/old-dumpall.sql\narchive\t/nonexistent/old-volume.tar.gz\nold_revision\t0000000000000000000000000000000000000000\n' \
		> "$base/repo/.pg-upgrade-incomplete"
	run_upgrade "$base" MOCK_PG_VERSION=17
	if [ "$exit_code" -eq 0 ]; then
		ok "stale marker: a genuine pending upgrade still proceeds"
	else
		fail_test "stale marker: the upgrade was blocked -- $output"
	fi
	case "$log" in
		*"restore "*) ok "stale marker: the upgrade really ran (the dump was restored)" ;;
		*) fail_test "stale marker: no restore happened -- $log" ;;
	esac
	if [ ! -f "$base/repo/.pg-upgrade-incomplete" ]; then
		ok "stale marker: the completed run clears it"
	else
		fail_test "stale marker: left behind after a successful run"
	fi
	rm -rf "$base"
}

# 10j. The probe fails outright while a run is unfinished.
# The third state reachable during the destructive phase, and the one where the
# script knows least: the probe command itself failed, so this run cannot say
# what the volume holds -- or whether the previous run ever got a cluster back
# into it. A non-zero exit is not enough on its own. What the operator needs at
# that moment is where their data went, so the probe's own reason and the
# recovery pointer both have to be printed, not one or the other.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_RESTORE_FAILS=1
	if [ -f "$base/repo/.pg-upgrade-incomplete" ]; then
		ok "unreadable volume: the sentinel is on disk"
	else
		fail_test "unreadable volume: no sentinel to test with -- $output"
	fi

	run_upgrade "$base" MOCK_PROBE_FAILS=1
	if [ "$exit_code" -ne 0 ]; then
		ok "unreadable volume: the re-run refuses"
	else
		fail_test "unreadable volume: expected a refusal, got exit 0 -- $output"
	fi
	# Why the probe failed may well be the thing the operator has to fix, so the
	# recovery text is added to it rather than substituted for it.
	case "$output" in
		*"could not read PG_VERSION"*) ok "unreadable volume: still reports why the probe failed" ;;
		*) fail_test "unreadable volume: the probe's own reason was dropped -- $output" ;;
	esac
	case "$output" in
		*.tar.gz*) ok "unreadable volume: names the archive to recover from" ;;
		*) fail_test "unreadable volume: hides the archive -- $output" ;;
	esac
	case "$output" in
		*.pg-upgrade-incomplete*) ok "unreadable volume: names the sentinel to delete once recovered" ;;
		*) fail_test "unreadable volume: no recovery instructions -- $output" ;;
	esac
	assert_recovery_commands "unreadable volume" "$base"
	rm -rf "$base"
}

# 10k. ...and with no unfinished run, it stays a plain probe failure.
# The sentinel check must not turn every unreadable volume into a recovery
# lecture about a run that never happened.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PROBE_FAILS=1
	if [ "$exit_code" -ne 0 ]; then
		ok "unreadable volume, no sentinel: refused"
	else
		fail_test "unreadable volume, no sentinel: expected a refusal, got exit 0 -- $output"
	fi
	case "$output" in
		*"did not finish"*) fail_test "unreadable volume, no sentinel: invented an unfinished run -- $output" ;;
		*) ok "unreadable volume, no sentinel: no unfinished-run claim" ;;
	esac
	assert_nothing_destructive "unreadable volume, no sentinel" "$base"
	rm -rf "$base"
}

# 12. The daemon cannot say whether the volume exists -- refuse.
# On the preflight this is a loud skip, because that guard must never block a
# legitimate deploy; here the policy is the opposite and
# has to be, because the alternative reading of the same unanswered question is
# "no volume -- nothing to do", which is the sentence that sends an operator away
# from a deployment whose data may be sitting only in a previous run's artifacts.
{
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_VOLUME_LS_FAILS=1
	if [ "$exit_code" -ne 0 ]; then
		ok "docker cannot answer about the volume: refused"
	else
		fail_test "docker cannot answer about the volume: expected a refusal, got exit 0 -- $output"
	fi
	case "$output" in
		*"nothing to do"*)
			fail_test "docker cannot answer about the volume: read it as an absent volume -- $output" ;;
		*)
			ok "docker cannot answer about the volume: does not say 'nothing to do'" ;;
	esac
	case "$output" in
		*testproj_db-data*)
			ok "docker cannot answer about the volume: the message names the volume" ;;
		*)
			fail_test "docker cannot answer about the volume: the message does not name the volume -- $output" ;;
	esac
	assert_nothing_destructive "docker cannot answer about the volume" "$base"
	rm -rf "$base"
}

# 13. A push to origin during the run cannot move this run's target.
# The run reads HEAD, never the remote, and never moves the checkout, so a merge
# landing on main during the run cannot make it validate one revision and restore
# into another.
{
	base="$(make_fixture postgres:17 postgres:18)"
	pulled_rev="$(git -C "$base/repo" rev-parse HEAD)"

	# Lands while the writers are being stopped, after the run has resolved its
	# target. A clone, so the run's own working tree is untouched: a dirty tree
	# would be refused by a precondition and the test would pass vacuously.
	cat > "$base/advance-origin.sh" << ADVANCEEOF
set -e
tmp="\$(mktemp -d)"
git clone -q --branch main "$base/origin.git" "\$tmp/c"
git -C "\$tmp/c" config user.email "test@example.com"
git -C "\$tmp/c" config user.name "Test"
printf 'services:\n  db:\n    image: postgres:19\n    volumes:\n      - db-data:/var/lib/postgresql\nvolumes:\n  db-data:\n' > "\$tmp/c/compose.yaml"
git -C "\$tmp/c" commit -q -am "someone else's merge lands mid-run"
git -C "\$tmp/c" push -q origin main
rm -rf "\$tmp"
ADVANCEEOF

	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_ON_STOP="$base/advance-origin.sh"

	# Negative control first: without a real advance every assertion below passes
	# for the wrong reason.
	if [ "$(git -C "$base/origin.git" rev-parse main)" != "$pulled_rev" ]; then
		ok "mid-run push: origin/main really did advance during the run"
	else
		fail_test "mid-run push: origin/main never moved -- the assertions below prove nothing"
	fi

	if [ "$exit_code" -eq 0 ]; then
		ok "mid-run push: the run still completes"
	else
		fail_test "mid-run push: expected exit 0, got $exit_code -- $output"
	fi
	if [ "$(git -C "$base/repo" rev-parse HEAD)" = "$pulled_rev" ]; then
		ok "mid-run push: the checkout stays on the revision the operator pulled"
	else
		fail_test "mid-run push: the checkout followed origin/main -- $(git -C "$base/repo" rev-parse HEAD) != $pulled_rev"
	fi
	# The one that bites: the restore ran against whatever image the checkout
	# holds by then.
	case "$(cat "$base/repo/compose.yaml")" in
		*postgres:18*) ok "mid-run push: the restore ran against the validated db image" ;;
		*) fail_test "mid-run push: the checkout pins an image this run never validated -- $(cat "$base/repo/compose.yaml")" ;;
	esac
	rm -rf "$base"
}

# 13b. The sentinel records both ends of the migration.
# A half-migrated cluster belongs to one specific pair of revisions: the one
# whose major wrote the data, and the one it was being taken to. `HEAD` names
# neither of them a week later, so both are written down.
{
	base="$(make_fixture postgres:17 postgres:18)"
	pulled_rev="$(git -C "$base/repo" rev-parse HEAD)"
	old_rev="$(git -C "$base/repo" rev-parse HEAD~1)"

	# The restore fails, so the sentinel survives to be read.
	saved_umask="$(umask)"
	umask 022
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_RESTORE_FAILS=1
	umask "$saved_umask"

	# It holds paths only, and a re-run from another account reads it to print
	# the way back, so it keeps the operator's umask.
	sentinel_mode="$(stat -c %a "$base/repo/.pg-upgrade-incomplete" 2>&1)"
	if [ "$sentinel_mode" = "644" ]; then
		ok "sentinel: written under the operator's umask"
	else
		fail_test "sentinel: mode '$sentinel_mode' under umask 022, not 644"
	fi

	recorded_target_major="$(sed -n 's/^target_major\t//p' "$base/repo/.pg-upgrade-incomplete")"
	if [ "$recorded_target_major" = "18" ]; then
		ok "sentinel: the target major is the one that was deployed"
	else
		fail_test "sentinel: records target major '$recorded_target_major', not 18"
	fi
	recorded_target_rev="$(sed -n 's/^target_revision\t//p' "$base/repo/.pg-upgrade-incomplete")"
	if [ "$recorded_target_rev" = "$pulled_rev" ]; then
		ok "sentinel: names the revision the run restored into"
	else
		fail_test "sentinel: records target revision '$recorded_target_rev', not $pulled_rev"
	fi
	recorded_old_rev="$(sed -n 's/^old_revision\t//p' "$base/repo/.pg-upgrade-incomplete")"
	if [ "$recorded_old_rev" = "$old_rev" ]; then
		ok "sentinel: names the revision that deploys the major the data came from"
	else
		fail_test "sentinel: records old revision '$recorded_old_rev', not $old_rev"
	fi
	rm -rf "$base"
}

# 13c. The recovery revision is not the one the checkout is at.
# `git rev-parse HEAD` names the revision that deploys the NEW major, so a
# recovery block built from it would tell the operator to restore the old data and
# then start PostgreSQL 18 on it -- the entrypoint abort this whole script exists
# to avoid. So the claim tested here is not "a revision is printed" but "the
# revision printed is not HEAD, and its compose.yaml really does deploy the old
# major".
{
	base="$(make_fixture postgres:17 postgres:18)"
	pulled_rev="$(git -C "$base/repo" rev-parse HEAD)"
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_RESTORE_FAILS=1

	recovery_rev="$(printf '%s\n' "$output" |
		sed -n 's/.*git checkout \([0-9a-f]\{7,\}\).*/\1/p' | head -n 1)"
	if [ -n "$recovery_rev" ] && git -C "$base/repo" rev-parse --verify --quiet "${recovery_rev}^{commit}" > /dev/null; then
		ok "recovery revision: the block names a commit that exists"
	else
		fail_test "recovery revision: '$recovery_rev' is not a commit in this repo -- $output"
	fi
	if [ "$recovery_rev" != "$pulled_rev" ]; then
		ok "recovery revision: it is not the revision that was just pulled"
	else
		fail_test "recovery revision: names HEAD ($pulled_rev), which deploys the NEW major"
	fi
	case "$(git -C "$base/repo" show "${recovery_rev}:compose.yaml" 2>/dev/null)" in
		*postgres:17*) ok "recovery revision: its compose.yaml deploys the old major" ;;
		*) fail_test "recovery revision: ${recovery_rev} does not pin postgres:17 -- $(git -C "$base/repo" show "${recovery_rev}:compose.yaml" 2>&1)" ;;
	esac
	rm -rf "$base"
}

# 13d. No revision in history deploys the old major -- say so.
# The honest end of the same question. A shallow clone, or a volume older than
# anything in this history, leaves nothing to name -- and a plausible-looking SHA
# would be worse than a gap, because the next line of the recovery block starts a
# database from whatever it names. The operator hears about it BEFORE the
# destructive phase, while "stop and go find it" is still free.
{
	base="$(make_fixture postgres:18 postgres:18)"
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_RUNNING_MAJOR=17 MOCK_RESTORE_FAILS=1

	case "$output" in
		*"NOT FOUND"*) ok "no old revision: says it could not find one" ;;
		*) fail_test "no old revision: never says it could not find one -- $output" ;;
	esac
	# Ordering is the point: after the dump starts, the operator is committed.
	before_dump="${output%%dumping the PostgreSQL*}"
	case "$before_dump" in
		*"NOT FOUND"*) ok "no old revision: said before the dump, not in the wreckage" ;;
		*) fail_test "no old revision: only mentioned after the run was underway -- $output" ;;
	esac
	case "$output" in
		*"NO REVISION FOUND"*) ok "no old revision: the recovery block flags the gap" ;;
		*) fail_test "no old revision: the recovery block does not flag the gap -- $output" ;;
	esac
	case "$output" in
		*"git show <rev>:compose.yaml"*) ok "no old revision: tells the operator what to look for" ;;
		*) fail_test "no old revision: no way to find the revision themselves -- $output" ;;
	esac
	# The failure mode being avoided: a real SHA on that line, which the operator
	# would paste, ending up on a checkout that deploys the NEW major.
	recovery_line="$(printf '%s\n' "$output" | grep 'MCSD_ALLOW_PRIMARY_BRANCH=1 git checkout' | head -n 1)"
	case "$recovery_line" in
		*"<that revision>"*) ok "no old revision: no SHA is offered in its place" ;;
		*) fail_test "no old revision: the block still names a revision -- $recovery_line" ;;
	esac
	rm -rf "$base"
}

# 13e. The old major is many compose.yaml commits back.
# The recovery revision is the newest one on the old major, however many commits
# have touched compose.yaml since.
{
	base="$(make_fixture postgres:17 postgres:17.6)"
	old_rev="$(git -C "$base/repo" rev-parse HEAD)"
	for minor in $(seq 30); do
		write_compose "$base/repo" "postgres:18.$minor"
		git -C "$base/repo" commit -q -am "move to PostgreSQL 18.$minor"
	done
	git -C "$base/repo" push -q origin main
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_RESTORE_FAILS=1

	recovery_rev="$(printf '%s\n' "$output" |
		sed -n 's/.*git checkout \([0-9a-f]\{7,\}\).*/\1/p' | head -n 1)"
	if [ "$recovery_rev" = "$old_rev" ]; then
		ok "distant old revision: the recovery block names the newest revision on the old major"
	else
		fail_test "distant old revision: the block names '$recovery_rev', not $old_rev -- $output"
	fi
	rm -rf "$base"
}

# 15. A volume name the shell would rewrite crosses both boundaries.
# `sg` has only a `-c <string>` interface, so every docker command this script
# runs is a string exactly once and is re-parsed by a shell on the way to the
# daemon; the archive step adds a second shell, the container's own `sh -c`. A
# volume name is what crosses both, and a space, an apostrophe or a `$` in it
# comes from a typo in the operator's .env, not from an attack. Interpolated
# into either string this one splits into three words and leaves an unbalanced
# quote behind -- inside the destructive phase, where the failure the operator
# would see is a syntax error in a command they never typed.
#
# The `$` is what makes this pin the QUOTING and not just the splitting: a
# wrapper that put DOUBLE quotes around each argument would keep the name in one
# word and pass every assertion below, while still handing the shell a value to
# expand.
#
# The whole run is exercised rather than one call, because "every docker
# invocation goes through the wrapper" is the property, and a call site left
# behind would fail here and nowhere else.
{
	odd_volume="odd 'na\$me"
	base="$(make_fixture)"
	run_upgrade "$base" MOCK_PG_VERSION=17 MOCK_VOLUME_NAME="$odd_volume" \
		MOCK_ARGV_LOG="$base/argv.log"
	if [ "$exit_code" -eq 0 ]; then
		ok "quoted volume name: the upgrade completes"
	else
		fail_test "quoted volume name: expected exit 0, got $exit_code -- $output"
	fi
	# Three sites, one per shape the name is used in: a mount argument, an
	# argument of its own, and a value the container's shell receives as a
	# positional parameter. Whole-line matches, so a name that was split or
	# re-quoted anywhere on the way cannot satisfy them.
	if grep -qxF -- "${odd_volume}:/src:ro" "$base/argv.log" 2> /dev/null; then
		ok "quoted volume name: the archive mounts it as a single argument"
	else
		fail_test "quoted volume name: the archive's -v argument was mangled -- $(cat "$base/argv.log" 2> /dev/null)"
	fi
	if grep -qxF -- "$odd_volume" "$base/argv.log" 2> /dev/null; then
		ok "quoted volume name: 'docker volume rm' receives it as a single argument"
	else
		fail_test "quoted volume name: the volume rm argument was mangled -- $(cat "$base/argv.log" 2> /dev/null)"
	fi
	if grep -qxF -- "pg17-${odd_volume}.tar.gz" "$base/argv.log" 2> /dev/null; then
		ok "quoted volume name: the archive name reaches the container's shell whole"
	else
		fail_test "quoted volume name: the archive name was mangled -- $(cat "$base/argv.log" 2> /dev/null)"
	fi
	if [ -f "$base/out/pg17-${odd_volume}.tar.gz" ]; then
		ok "quoted volume name: the archive is written under the name the script reports"
	else
		fail_test "quoted volume name: no archive at '$base/out/pg17-${odd_volume}.tar.gz' -- $(ls "$base/out")"
	fi
	rm -rf "$base"
}

# 16. A hotfix tag that moves the major upgrades by the printed commands.
# v0.2.0 moves main to PostgreSQL 18, and its hotfix v0.2.1 is a tag origin/main
# does not contain. The host still runs 17. Deploying v0.2.1 is refused by the
# preflight, which prints the commands to run first. Run as printed, they leave
# the checkout on a detached HEAD at the hotfix and upgrade the volume for it,
# and the preflight then lets the hotfix deploy through. A detached HEAD at a
# commit no release tag names is still refused.
{
	base="$(make_fixture postgres:17 postgres:17)"
	repo="$base/repo"
	work="$base/work"
	git clone -q -b main "$base/origin.git" "$work"
	git -C "$work" config user.email "test@example.com"
	git -C "$work" config user.name "Test"
	write_compose "$work" postgres:18
	git -C "$work" commit -q -am "move to PostgreSQL 18"
	git -C "$work" tag -a v0.2.0 -m v0.2.0
	echo "later" > "$work/later.txt"
	git -C "$work" add later.txt
	git -C "$work" commit -q -m "main moves on"
	git -C "$work" push -q origin main v0.2.0
	git -C "$work" checkout -q --detach v0.2.0
	echo "fix" > "$work/fix.txt"
	git -C "$work" add fix.txt
	git -C "$work" commit -q -m "hotfix"
	git -C "$work" tag -a v0.2.1 -m v0.2.1
	git -C "$work" push -q origin v0.2.1
	hotfix_sha="$(git -C "$work" rev-parse HEAD)"

	refusal="$(cd "$repo" && env PATH="$base/bin:$PATH" MOCK_PG_VERSION=17 \
		bash "$SCRIPTS_DIR/deploy_preflight.sh" v0.2.1 2>&1)"
	printed="$(printf '%s\n' "$refusal" | sed -n 's/^[[:space:]]*\(scripts\/[^#]*\).*/\1/p')"
	case "$printed" in
		"scripts/deploy_ref.sh v0.2.1"*$'\n'"scripts/pg_major_upgrade.sh"*)
			ok "hotfix: the preflight prints the checkout move, then the upgrade" ;;
		*) fail_test "hotfix: the preflight does not print the two commands -- $refusal" ;;
	esac

	output=""
	exit_code=0
	while read -r -a words; do
		[ "${#words[@]}" -gt 0 ] || continue
		output+="$(cd "$repo" && env PATH="$base/bin:$PATH" MCSD_PG_UPGRADE_DIR="$base/out" \
			MOCK_LOG="$base/docker.log" MOCK_PG_VERSION=17 \
			bash "$SCRIPTS_DIR/${words[0]#scripts/}" "${words[@]:1}" 2>&1)"$'\n' || exit_code=$?
	done <<< "$printed"
	log="$(cat "$base/docker.log" 2>/dev/null || true)"
	if [ "$exit_code" -eq 0 ]; then
		ok "hotfix: every printed command exits 0"
	else
		fail_test "hotfix: a printed command exited $exit_code -- $output"
	fi
	case "$log" in
		*"restore compose exec"*) ok "hotfix: the dump is restored into the new major" ;;
		*) fail_test "hotfix: nothing was restored -- $log" ;;
	esac
	if ! git -C "$repo" symbolic-ref --quiet HEAD > /dev/null &&
		[ "$(git -C "$repo" rev-parse HEAD)" = "$hotfix_sha" ] &&
		grep -q 'postgres:18' "$repo/compose.yaml"; then
		ok "hotfix: the checkout stays on a detached HEAD at the hotfix, which pins postgres:18"
	else
		fail_test "hotfix: the checkout is at $(git -C "$repo" rev-parse HEAD), not detached at $hotfix_sha"
	fi
	if (cd "$repo" && env PATH="$base/bin:$PATH" MOCK_PG_VERSION=18 \
		bash "$SCRIPTS_DIR/deploy_preflight.sh" v0.2.1 "$hotfix_sha" > /dev/null 2>&1); then
		ok "hotfix: the preflight then lets the hotfix deploy through"
	else
		fail_test "hotfix: the preflight still refuses the hotfix after the upgrade"
	fi

	git -C "$repo" commit -q --allow-empty -m "stray"
	rm -f "$base/docker.log"
	run_upgrade "$base" MOCK_PG_VERSION=17
	if [ "$exit_code" -ne 0 ]; then
		ok "detached HEAD no release tag names: refused"
	else
		fail_test "detached HEAD no release tag names: expected a refusal, got exit 0 -- $output"
	fi
	assert_nothing_destructive "detached HEAD no release tag names" "$base"
	case "$output" in
		*"git checkout main"*) fail_test "detached HEAD no release tag names: the refusal sends the operator to main -- $output" ;;
		*"scripts/deploy_ref.sh <REF>"*) ok "detached HEAD no release tag names: the refusal names scripts/deploy_ref.sh" ;;
		*) fail_test "detached HEAD no release tag names: the refusal names no way on -- $output" ;;
	esac
	rm -rf "$base"
}

# 17. A target the deploy's rollback guard refuses is refused first.
# The stack was built from v0.1.1, a hotfix of the PostgreSQL 17 line that adds
# a migration. main moves to PostgreSQL 18 without it, so `make update` refuses
# main as a rollback. The upgrade for main refuses it too, with the guard's
# reason and override, before it stops a service or touches the volume. With
# the override it upgrades.
{
	base="$(make_fixture)"
	repo="$base/repo"
	work="$base/work"
	git clone -q -b main "$base/origin.git" "$work"
	git -C "$work" config user.email "test@example.com"
	git -C "$work" config user.name "Test"
	git -C "$work" checkout -q --detach HEAD~1
	mkdir -p "$work/api/migrations/versions"
	echo "hotfix" > "$work/api/migrations/versions/0002_hotfix.py"
	git -C "$work" add api
	git -C "$work" commit -q -m "hotfix with a migration"
	git -C "$work" tag -a v0.1.1 -m v0.1.1
	git -C "$work" push -q origin v0.1.1
	git -C "$repo" fetch -q origin tag v0.1.1
	git -C "$work" rev-parse HEAD > "$repo/.last-deploy-sha"
	echo ".last-deploy-sha" >> "$repo/.git/info/exclude"

	run_upgrade "$base" MOCK_PG_VERSION=17
	if [ "$exit_code" -ne 0 ]; then
		ok "rollback target: refused"
	else
		fail_test "rollback target: expected a refusal, got exit 0 -- $output"
	fi
	case "$output" in
		*"api/migrations/versions/0002_hotfix.py"*"MCSD_ALLOW_ROLLBACK=1"*)
			ok "rollback target: the refusal names the missing migration and the override" ;;
		*) fail_test "rollback target: the refusal lacks the migration or the override -- $output" ;;
	esac
	case "$log" in
		*"compose stop"* | *"dump "* | *"volume rm"*)
			fail_test "rollback target: stopped a service, dumped, or removed the volume -- $log" ;;
		*) ok "rollback target: nothing was stopped, dumped or removed" ;;
	esac

	rm -f "$base/docker.log"
	run_upgrade "$base" MOCK_PG_VERSION=17 MCSD_ALLOW_ROLLBACK=1
	case "$exit_code $log" in
		"0 "*"restore compose exec"*) ok "rollback target, MCSD_ALLOW_ROLLBACK=1: upgrades" ;;
		*) fail_test "rollback target, MCSD_ALLOW_ROLLBACK=1: expected exit 0 and a restore, got $exit_code -- $output" ;;
	esac
	# The deploy that follows refuses the same target, so the checklist's
	# command has to carry the override too.
	case "$output" in
		*"Bring the rest of the stack up:  MCSD_ALLOW_ROLLBACK=1 make update REF=<REF>"*)
			ok "rollback target, MCSD_ALLOW_ROLLBACK=1: the checklist's make update carries the override" ;;
		*) fail_test "rollback target, MCSD_ALLOW_ROLLBACK=1: the checklist's make update lacks the override -- $output" ;;
	esac
	rm -rf "$base"
}


echo
echo "Results: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
