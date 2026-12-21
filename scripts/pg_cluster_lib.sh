#!/usr/bin/env bash
#
# pg_cluster_lib.sh: the PostgreSQL major-version facts the deploy scripts share.
# Not executable -- `source` it (issue #2304).
#
# Two scripts need exactly the same three facts about a deployment's Postgres
# state, and they must derive them identically or the guard and the fix would
# disagree about what "an upgrade is pending" means:
#
#   scripts/deploy_preflight.sh  refuses a deploy whose db-data volume predates
#                                the major the incoming revision runs (#2133).
#   scripts/pg_major_upgrade.sh  performs the dump/restore that clears it.
#
# Which revision those facts come from is the CALLER's, because the two callers
# stand at opposite sides of the checkout move and neither can use the other's
# answer (#2309):
#
#   the preflight runs BEFORE the move -- it guards `scripts/deploy_ref.sh &&
#     docker compose up` (scripts/update.sh, scripts/deploy.sh), so the tree
#     still holds the OLD revision and reading it would compare the volume
#     against the major already deployed (#2303). It reads the commit
#     scripts/deploy_ref.sh resolved the deploy's REF to.
#   the upgrade script runs AFTER the move -- scripts/deploy_ref.sh is how the
#     operator obtains it at all, so by the time it runs, the tree IS the
#     incoming revision. It resolves HEAD, which is both what the next `docker
#     compose up` will deploy and what the restore lands in, with no second
#     network round trip and no window for a mid-run push to move the target.
#
# That asymmetry is deliberate; `pg_resolve_compose_facts` therefore takes the
# revision rather than choosing one.
#
# Failure policy is the CALLER's, never this file's: every function reports a
# failure as a non-zero return plus a human-readable sentence in `pg_reason`,
# and says nothing itself. The preflight turns that into a loud skip (it must
# never block a legitimate deploy on something it could not determine); the
# upgrade script turns it into a refusal (it must never start a destructive
# migration on a guess).

# Run a docker command under `sg docker`, to match scripts/update.sh -- a
# session without active docker-group membership would otherwise fail. stdin and
# stdout pass through, so callers can pipe into and redirect out of it:
#
#   pg_docker docker compose exec -T db psql -U "$pg_db_user" -c "$sql"
#
# Takes the argument VECTOR, never a command string (issue #2308). `sg` has only
# a `-c <string>` interface, so ONE shell re-parse between here and the daemon is
# unavoidable; this function is the only place that builds that string, and it
# quotes every argument on the way in. Values that reach it from the operator's
# .env -- volume names, image refs, POSTGRES_USER, POSTGRES_DB -- are therefore
# words no matter what they contain, rather than text the shell splits again on
# spaces and reads for metacharacters.
#
# Single quotes with the embedded ones escaped, because every Bourne shell parses
# that form back to the bytes it started as. Which shell that is, is not the
# caller's to choose: sg(1) says "The command will be executed with the /bin/sh
# shell", and /bin/sh is dash on the deploy host as it is in the test stubs. So a
# bash-only form is not an option even though this file runs under bash --
# `printf %q` emits `$'...'` for a tab, which dash does not parse.
#
# The one shell left INSIDE the boundary is the `sh -c` of the two commands that
# run inside a container (the PG_VERSION probe below and the archive step in
# scripts/pg_major_upgrade.sh). Neither interpolates anything into its script
# text: values reach those as positional parameters, for the same reason.
pg_docker() {
	local quoted="" arg sq="'" esc="'\\''"
	for arg in "$@"; do
		quoted+="'${arg//$sq/$esc}' "
	done
	sg docker -c "$quoted"
}

# Print the db facts of <revision>'s compose.yaml, one per line: major, image,
# volume name, POSTGRES_USER, POSTGRES_DB. Returns 1, silently, when that
# revision has no readable compose config -- callers phrase their own message,
# and the history walk in scripts/pg_major_upgrade.sh treats it as "not this
# candidate" rather than as an error.
#
# `-f -` hands compose the revision's compose.yaml on stdin while the project
# directory stays the repo root, so interpolation still reads the host's .env and
# the volume name still resolves under the real project name. Image and volume
# name therefore both come from the same revision; resolving one from each side
# would be worse than resolving both from either.
pg_compose_db_facts() {
	local revision="$1" compose_json
	compose_json="$(git show "${revision}:compose.yaml" 2>/dev/null | pg_docker docker compose -f - config --format json 2>/dev/null || true)"
	[ -n "$compose_json" ] || return 1

	# The tag is what follows the LAST colon of the final path segment, with any
	# @sha256 digest removed first: a registry host carries a :port that a
	# leftmost search would mistake for a major, and 5000 < 18 would refuse every
	# deploy. A leading integer in the tag is the major (18, 18.4, 17.6-alpine);
	# `latest` and a bare digest pin have none and must be reported, not guessed.
	printf '%s' "$compose_json" | python3 -c '
import json, re, sys
cfg = json.load(sys.stdin)
db = cfg["services"]["db"]
image = db["image"]
ref = image.rsplit("/", 1)[-1].split("@", 1)[0]
tag = ref.rsplit(":", 1)[1] if ":" in ref else ""
major = re.match(r"\d+", tag)
env = db.get("environment") or {}
print(major.group(0) if major else "")
print(image)
print(cfg["volumes"]["db-data"]["name"])
print(env.get("POSTGRES_USER") or "")
print(env.get("POSTGRES_DB") or "")
' 2>/dev/null || true
}

# Resolve the db facts of <revision>'s compose.yaml.
#
# On success (return 0) sets, interpolated against the host's own .env:
#   pg_target_major  the Postgres major that revision deploys
#   pg_db_image      the db service's image ref
#   pg_volume_name   the project-qualified name of the db-data volume
#   pg_db_user       POSTGRES_USER  (empty if .env does not set it)
#   pg_db_name       POSTGRES_DB    (empty if .env does not set it)
#
# Returns 1 with `pg_reason` set when any of the first three cannot be resolved.
# The two credentials are best-effort: only the upgrade script needs them, and
# an unset POSTGRES_USER must not cost the preflight its version check.
pg_resolve_compose_facts() {
	local revision="$1" facts
	# Explicit, because callers run under `set -u` and a short read below (an
	# empty or truncated parse) would otherwise leave the later fields unset.
	pg_reason=""
	pg_target_major=""
	pg_db_image=""
	pg_volume_name=""
	pg_db_user=""
	pg_db_name=""

	# The compose config is JSON; python3 is the only parser this repo already
	# depends on (scripts/check_docs.py et al.), but the deploy host does not
	# otherwise need it, so its absence is a real possibility and must be loud.
	if ! command -v python3 > /dev/null 2>&1; then
		pg_reason="python3 is not installed (needed to read the compose config)."
		return 1
	fi

	if ! facts="$(pg_compose_db_facts "$revision")"; then
		pg_reason="could not read the compose config of ${revision}."
		return 1
	fi
	# One field per line, so an empty major (first field) is not swallowed.
	{
		read -r pg_target_major
		read -r pg_db_image
		read -r pg_volume_name
		read -r pg_db_user
		read -r pg_db_name
	} <<< "$facts" || true

	if [ -z "$pg_db_image" ] || [ -z "$pg_volume_name" ]; then
		pg_reason="could not resolve the db image and the db-data volume name from the compose config."
		return 1
	fi
	if [ -z "$pg_target_major" ]; then
		pg_reason="no major version to read from the db image '${pg_db_image}'."
		return 1
	fi
	return 0
}

# Read the Postgres major of the cluster in a volume.
#
#   pg_probe_cluster_major <volume-name> <probe-image>
#
# Returns 2 when the volume does not exist (a fresh deployment -- a completed
# answer, not a failure), 1 with `pg_reason` set when the volume's existence or
# the cluster's version cannot be determined, and 0 otherwise with the major in
# `pg_cluster_major`.
# An EMPTY `pg_cluster_major` on return 0 means the volume exists but holds no
# cluster.
pg_probe_cluster_major() {
	local volume="$1" image="$2" found_major volumes
	pg_reason=""
	pg_cluster_major=""

	# `docker volume inspect` exits non-zero for "no such volume" AND for "the
	# daemon did not answer", and the two must not share an outcome (#2301): a
	# fresh host's absent volume is a completed answer, while an unanswerable
	# question is a failure the caller has to hear about -- a guard that quietly
	# disappears is worse than no guard. Listing instead splits them on the call's
	# own exit status, so the split does not depend on an error string that varies
	# by daemon version: success means the daemon answered, and membership in that
	# answer is then the fact. The match is exact, or a `<volume>-old` left on the
	# host would invent a cluster to compare against.
	if ! volumes="$(pg_docker docker volume ls --quiet 2>/dev/null)"; then
		pg_reason="could not ask Docker whether volume '${volume}' exists."
		return 1
	fi
	# A here-string rather than a pipe, so the membership test has no writer to
	# kill: a quiet grep stops at its first match, and on a host whose volume
	# list does not end there `printf` takes SIGPIPE and `pipefail` turns the
	# hit into a 141 -- read below as "no such volume", which is the one answer
	# #2301 exists to keep distinct (#2447). The match stays exact.
	if ! grep -qxF -- "$volume" <<< "$volumes"; then
		return 2
	fi

	# Postgres <= 17 keeps PG_VERSION at the volume root, >= 18 keeps it at
	# <major>/docker/PG_VERSION; probe both and take the oldest cluster found.
	# Read-only, so this is safe against a running db -- it is a second bind
	# mount of the same directory and Postgres holds no lock against a read.
	# Runs the db image itself with the entrypoint replaced rather than pulling a
	# helper image: no second image to version-pin and vet (DEPENDENCIES.md), and
	# `sh` replaces the very docker-entrypoint.sh whose abort this is about.
	if ! found_major="$(pg_docker docker run --rm --entrypoint sh \
		-v "${volume}:/probedata:ro" "$image" \
		-c 'cat /probedata/PG_VERSION /probedata/*/docker/PG_VERSION 2>/dev/null | sort -n | head -1' \
		2>/dev/null)"; then
		pg_reason="could not read PG_VERSION from volume '${volume}'."
		return 1
	fi

	case "$found_major" in
		# Unreadable PG_VERSION. Must not be compared: an integer test against a
		# non-number is fatal under `set -e` and would wrongly block a deploy.
		'') ;;
		*[!0-9]*)
			pg_reason="unreadable PG_VERSION in volume '${volume}'."
			return 1
			;;
	esac

	pg_cluster_major="$found_major"
	return 0
}
