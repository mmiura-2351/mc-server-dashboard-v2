#!/usr/bin/env bash
#
# deploy_preflight.sh: guard the live deployment against building the wrong ref.
#
# The primary checkout is the deploy build source -- `docker compose` builds it
# from compose.yaml + .env at the repo root (docs/dev/DEPLOYMENT.md Sections 4
# and 9) -- so a rebuild from a checkout left off `main` would silently ship a
# stray branch or detached HEAD. Run this before any `docker compose up -d
# --build`; it refuses (exit 1) when the checkout is not on `main` or on the
# detached HEAD a hotfix deploy leaves (below), when the working tree is dirty,
# when the db-data volume holds a PostgreSQL cluster older than the major the
# incoming revision deploys, or when the filesystem holding the seaweedfs-data
# volume has less free space than the minimum the incoming revision gives
# SeaweedFS. Once that store is known to be in use, a free space it cannot read is
# refused too.
#
#   scripts/deploy_preflight.sh               # the incoming revision is origin/main
#   scripts/deploy_preflight.sh <ref> <sha>   # the incoming revision is <sha>
#
# scripts/update.sh and scripts/deploy.sh pass the REF they deploy and the commit
# scripts/deploy_ref.sh resolved it to. Run on its own, it resolves `main` the
# same way.
set -euo pipefail

# Resolved with builtins only (no `dirname`): this runs before the PATH is known
# to be usable, and a stripped PATH must still reach the library, not vanish.
script_dir="${BASH_SOURCE[0]%/*}"
[ "$script_dir" = "${BASH_SOURCE[0]}" ] && script_dir="."
script_dir="$(cd "$script_dir" && pwd)"

repo_root="$(git rev-parse --show-toplevel 2>/dev/null)" || {
	echo "deploy preflight: not a git checkout (run from the repo root)." >&2
	exit 1
}
cd "$repo_root"

# shellcheck source=scripts/pg_cluster_lib.sh
. "$script_dir/pg_cluster_lib.sh"
# shellcheck source=scripts/deploy_ref.sh
. "$script_dir/deploy_ref.sh"

fail=0

# The incoming revision, not HEAD: this runs BEFORE the checkout moves, so the
# tree still holds the revision already deployed and comparing against it would
# never refuse anything. scripts/pg_major_upgrade.sh resolves HEAD
# instead, because it runs AFTER the checkout moved -- see the header of
# scripts/pg_cluster_lib.sh. Resolved once, so the checks below read the same
# revision.
incoming_ref="${1:-main}"
incoming_revision="${2:-}"
incoming_reason=""
if [ -z "$incoming_revision" ]; then
	if deploy_ref_resolve "$incoming_ref"; then
		incoming_revision="$deploy_ref_sha"
	else
		incoming_reason="$deploy_ref_reason"
	fi
fi

# A hotfix tag, which origin/main does not contain, is deployed on a detached
# HEAD (scripts/deploy_ref.sh). The checkout that deploy leaves is accepted: a
# detached HEAD at the commit the stamp names, or, when the deploy failed before
# it stamped, at the incoming revision off origin/main, which a re-run of it
# checks out again.
branch="$(git symbolic-ref --quiet --short HEAD 2>/dev/null || echo "")"
head="$(git rev-parse --verify --quiet HEAD 2>/dev/null || echo "")"
stamp=""
if [ -f .last-deploy-sha ]; then
	read -r stamp < .last-deploy-sha || true
fi
where="'main'"
if [ -z "$branch" ] && [ -n "$head" ] &&
	{ [ "$head" = "$stamp" ] ||
		{ [ "$head" = "$incoming_revision" ] &&
			! git merge-base --is-ancestor "$head" refs/remotes/origin/main 2>/dev/null; }; }; then
	where="detached HEAD at ${head:0:7}"
elif [ "$branch" != "main" ]; then
	ref="${branch:-detached HEAD ($(git rev-parse --short HEAD 2>/dev/null || echo unknown))}"
	echo "deploy preflight: checkout is on '${ref}', not 'main'." >&2
	echo "  The deploy source must be 'main'. Restore it: git checkout main" >&2
	fail=1
fi

if [ -n "$(git status --porcelain)" ]; then
	echo "deploy preflight: working tree is dirty." >&2
	echo "  Commit, stash, or discard local changes before deploying:" >&2
	git status --short >&2
	fail=1
fi

# The postgres image moved PGDATA to /var/lib/postgresql/<major>/docker at major
# 18 (docker-library/postgres#1259): a :18 container aborts during entrypoint
# init when the mounted volume still holds an older cluster. The data is left
# intact, but `migrate` and `api` gate on `db` being healthy, so the whole stack
# stays down until an operator migrates it. Refuse the deploy instead.
#
# The facts come from scripts/pg_cluster_lib.sh, shared with the migration this
# refusal points at (scripts/pg_major_upgrade.sh) so the guard and the fix agree
# on what "an upgrade is pending" means. Anything the library cannot determine is
# a SKIP here, never a refusal: a false positive blocks a legitimate deploy of
# the live host. Every skip says so out loud and marks the final line, because a
# guard that quietly disappears is worse than no guard -- the operator has to be
# able to tell "checked, ok" from "could not check".
#
# Returns 1 to refuse the deploy, 0 otherwise.
pg_skipped=""

pg_skip() {
	pg_skipped=1
	echo "deploy preflight: SKIPPED the Postgres version check -- $1" >&2
}

check_postgres_major() {
	local probe_status

	if [ -z "$incoming_revision" ]; then
		pg_skip "$incoming_reason"
		return 0
	fi
	if ! pg_resolve_compose_facts "$incoming_revision"; then
		pg_skip "$pg_reason"
		return 0
	fi

	probe_status=0
	pg_probe_cluster_major "$pg_volume_name" "$pg_db_image" || probe_status=$?
	case "$probe_status" in
		# No volume yet = fresh deployment, nothing to be incompatible with. That
		# is a completed check, not a skip, so it stays silent.
		2) return 0 ;;
		1)
			pg_skip "$pg_reason"
			return 0
			;;
	esac

	# The volume exists but holds no cluster -- nothing to compare against.
	if [ -z "$pg_cluster_major" ]; then
		return 0
	fi

	if [ "$pg_cluster_major" -lt "$pg_target_major" ]; then
		echo "deploy preflight: volume '${pg_volume_name}' holds PostgreSQL ${pg_cluster_major} data, but ${incoming_ref}'s compose.yaml deploys ${pg_db_image}." >&2
		echo "  PostgreSQL ${pg_target_major} cannot read a PostgreSQL ${pg_cluster_major} cluster: the db container aborts during" >&2
		echo "  entrypoint init (your data is left untouched) and migrate/api stay down behind its healthcheck." >&2
		echo "  Migrate the data BEFORE deploying -- the dump must be taken while PostgreSQL ${pg_cluster_major} is still" >&2
		echo "  running, which it is until a 'docker compose up' recreates the container:" >&2
		echo "    scripts/deploy_ref.sh ${incoming_ref}   # swaps no containers; the running db keeps serving ${pg_cluster_major}" >&2
		echo "    scripts/pg_major_upgrade.sh      # dumps, verifies, archives the old volume, restores into ${pg_target_major}" >&2
		echo "  Then deploy. See docs/dev/DEPLOYMENT.md Section 9 (Upgrade)." >&2
		return 1
	fi
	return 0
}

store_skipped=""

store_skip() {
	store_skipped=1
	echo "deploy preflight: SKIPPED the object store free-space check -- $1" >&2
}

# The store check's refusal for an input it could not read.
store_unchecked() {
	echo "deploy preflight: could not check the object store's free space -- $1" >&2
	echo "  To deploy without this check, set MCSD_ALLOW_LOW_STORE_SPACE=1 (docs/dev/DEPLOYMENT.md Section 9)." >&2
}

# SeaweedFS keeps every volume read-only while the filesystem holding its data
# has less free space than -volume.minFreeSpace: snapshots, backups and uploads
# fail until space is freed. Refuse an update into that state.
#
# The rule is SeaweedFS 4.55's own: free space is Bavail over Blocks of that
# filesystem, and it is low when strictly less than the percentage
# (weed/stats/disk_supported.go, weed/util/minfreespace.go). `df -P` prints the
# same two figures as Available and 1024-blocks. It runs in a container on the
# volume, because the volume's mountpoint under /var/lib/docker is closed to the
# deploy user.
#
# What it reads before it knows whether the `object` profile is in use -- the
# incoming revision, python3, the compose render -- is a loud skip, as in the
# Postgres check: an fs host is never refused here, and python3 is not a
# requirement of an update. Once the store is known to be in use, anything this
# cannot determine REFUSES. MCSD_ALLOW_LOW_STORE_SPACE=1 is the explicit way past
# it.
#
# Returns 1 to refuse the deploy, 0 otherwise.
check_store_free_space() {
	local compose_json facts parse_status volumes df_out verdict
	local store_state="" store_image="" store_volume="" store_min=""

	if [ "${MCSD_ALLOW_LOW_STORE_SPACE:-}" = "1" ]; then
		store_skip "MCSD_ALLOW_LOW_STORE_SPACE=1 is set."
		return 0
	fi
	if [ -z "$incoming_revision" ]; then
		store_skip "$incoming_reason"
		return 0
	fi
	if ! command -v python3 > /dev/null 2>&1; then
		store_skip "python3 is not installed (needed to read the compose config)."
		return 0
	fi
	if ! compose_json="$(git show "${incoming_revision}:compose.yaml" 2>/dev/null \
		| pg_docker docker compose -f - config --format json 2>/dev/null)" \
		|| [ -z "$compose_json" ]; then
		store_skip "could not read the compose config of ${incoming_revision}."
		return 0
	fi

	# The rendered config holds only the services of the active profiles, so no
	# seaweedfs service means the `object` profile is not in use. The parser says
	# which on its first line, before it reads anything else. Until it has, the
	# profile is not known to be in use, so a python3 that cannot run or a render
	# it cannot read is a skip. After `present`, a parse that fails is a refusal,
	# never "not in use". Comment lines of the entrypoint script quote the flag
	# too, so they are dropped before the search, and the flag's position on the
	# line does not matter.
	parse_status=0
	facts="$(printf '%s' "$compose_json" | python3 -c '
import json, re, sys
cfg = json.load(sys.stdin)
store = cfg["services"].get("seaweedfs")
if store is None:
    print("absent")
    sys.exit(0)
print("present", flush=True)
words = []
for key in ("entrypoint", "command"):
    value = store.get(key) or []
    words += [value] if isinstance(value, str) else value
code = "\n".join(line for line in "\n".join(words).splitlines() if not line.lstrip().startswith("#"))
values = set(re.findall(r"-volume\.minFreeSpace=(\S+)", code))
if len(values) != 1:
    sys.exit(1)
value = values.pop()
if not 0 <= float(value) <= 100:
    sys.exit(1)
print(store["image"])
print(cfg["volumes"]["seaweedfs-data"]["name"])
print(value)
' 2>/dev/null)" || parse_status=$?
	{
		read -r store_state
		read -r store_image
		read -r store_volume
		read -r store_min
	} <<< "$facts" || true
	case "$store_state" in
		absent) return 0 ;;
		present) ;;
		*)
			store_skip "could not read the services from the compose config of ${incoming_revision}."
			return 0
			;;
	esac
	if [ "$parse_status" -ne 0 ]; then
		store_unchecked "could not read one -volume.minFreeSpace percentage, the seaweedfs image and the seaweedfs-data volume from the compose config of ${incoming_revision}."
		return 1
	fi

	# No volume yet = a fresh deployment, nothing to turn read-only. Listed, not
	# inspected, so a daemon that cannot answer is not read as an absent volume;
	# matched exactly, from a here-string rather than a pipe
	# (scripts/test_shell_pipefail.sh). `docker run -v` below would create a
	# missing volume, so this comes first.
	if ! volumes="$(pg_docker docker volume ls --quiet 2>/dev/null)"; then
		store_unchecked "could not ask Docker whether volume '${store_volume}' exists."
		return 1
	fi
	if ! grep -qxF -- "$store_volume" <<< "$volumes"; then
		return 0
	fi

	if ! df_out="$(pg_docker docker run --rm --entrypoint df \
		-v "${store_volume}:/probedata:ro" "$store_image" -P /probedata 2>/dev/null)"; then
		store_unchecked "could not run df on volume '${store_volume}'."
		return 1
	fi
	# The figure is cut, not rounded, to two decimals, as the manual check in
	# docs/dev/DEPLOYMENT.md Section 9 prints it; the verdict uses the full one.
	verdict="$(awk -v min="$store_min" '
		NR == 2 && $2 ~ /^[0-9]+$/ && $2 > 0 && $4 ~ /^[0-9]+$/ {
			free = $4 * 100 / $2
			printf "%s %.2f\n", (free < min ? "low" : "ok"), int(free * 100) / 100
		}' <<< "$df_out")"
	case "$verdict" in
		"ok "*) return 0 ;;
		"low "*)
			echo "deploy preflight: the filesystem holding volume '${store_volume}' is ${verdict#low }% free, below the ${store_min}% minimum ${incoming_ref}'s compose.yaml gives SeaweedFS (-volume.minFreeSpace)." >&2
			echo "  Below it SeaweedFS keeps every volume read-only: snapshots, backups and uploads fail until space is freed." >&2
			echo "  Free space first (docs/dev/DEPLOYMENT.md Section 5, \"Recovery\"), then deploy." >&2
			echo "  To deploy anyway, set MCSD_ALLOW_LOW_STORE_SPACE=1 (docs/dev/DEPLOYMENT.md Section 9)." >&2
			return 1
			;;
		*)
			store_unchecked "df gave no figures for volume '${store_volume}'."
			return 1
			;;
	esac
}

check_postgres_major || fail=1
check_store_free_space || fail=1

if [ "$fail" -ne 0 ]; then
	echo "deploy preflight: refusing to deploy." >&2
	exit 1
fi

echo "deploy preflight: on clean ${where} -- ok to build.${pg_skipped:+ (Postgres version check skipped -- see above.)}${store_skipped:+ (Object store free-space check skipped -- see above.)}"
