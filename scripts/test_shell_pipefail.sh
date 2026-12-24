#!/usr/bin/env bash
#
# test_shell_pipefail.sh: repo-wide guard -- no branch is decided by a pipeline
# whose reader can leave early.
#
# A quiet grep stops reading at its first match and exits, so a producer that has
# not finished writing takes SIGPIPE -- and `set -o pipefail` promotes that 141 to
# the pipeline's status. The condition then reports the OPPOSITE of what the data
# says, silently: a db-data volume that DOES exist is read as absent and the
# upgrade exits "nothing to do"; a hook banner that IS present is reported missing
# and a green pre-push turns red.
#
# Why a source check. The defect cannot be pinned any other way: an assertion
# that fails once in a few thousand runs passes any test that runs it a handful
# of times. What IS deterministic is the shape -- feeding a quiet grep from a
# pipe leaves a writer that can be killed mid-write, and feeding it a file or a
# here-string leaves none. So the shape is what is asserted, and the fix for a
# hit is to remove the pipe, never to retry the assertion.
#
# Why the ban is by shape rather than by measured rate. How often a site loses
# the race depends on its producer, and the safe-looking ones are safe only by
# an implementation detail of whatever tool is on the other end today: a
# producer that writes in several chunks loses whenever bytes remain after the
# match (`printf`), while one that emits everything in a single write cannot lose
# at all (`tail -n 5` on a regular file). The second is a property of today's
# coreutils, not of the code, and an edit that splices in a filter reopens the
# window with nothing to say it did.
#
# Why every script is scanned rather than only the ones that set pipefail. A
# filter -- by the word "pipefail" appearing in the file, or by a `set` command
# plus the `source` lines that pick up libraries like pg_cluster_lib.sh, which
# sets no options of its own -- makes coverage depend on how something is spelled,
# and a reworded line drops a file silently. A script that does not set pipefail
# is not exposed, so a hit in one would be a false positive, but the shape is
# worth avoiding there anyway, since `set -o pipefail` is one edit away.
#
# There is deliberately no "is the scan wide enough" assertion. The scan covers
# shell scripts, YAML files and hooks. It does not cover a Dockerfile
# `SHELL ["/bin/bash", "-o", "pipefail", "-c"]` or a Makefile `.SHELLFLAGS`.
# Neither exists in this repo, so such a check could not fail today, and a check
# that cannot fail is worse than none.
#
# `| head -n 1` is the same early-exiting-reader family, and this guard does not
# ban it: the sites in this repo assign or print, and the one whose status is
# tested (scripts/pg_cluster_lib.sh) runs in a container's `sh` without pipefail.
#
# Exit code: 0 = all pass, non-zero = at least one failure.
set -uo pipefail

# `git ls-files` is the file selection: it is the one list that cannot drift out
# of sync with what is actually in the repo. Globbing directories instead needs
# an exclusion for every build and vendor tree (.git, node_modules, .venv, dist,
# .bin) plus .claude/worktrees/, which holds full checkouts of other branches --
# and it still goes blind to a tracked script that lands somewhere the globs
# never named. Drop GIT_* first: pre-push exports GIT_DIR pointing at the real
# repository, which would redirect the listing away from this worktree.
unset "${!GIT_@}"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"

pass=0
fail=0

ok()        { echo "  PASS: $1"; pass=$((pass + 1)); }
fail_test() { echo "  FAIL: $1"; fail=$((fail + 1)); }

echo "=== pipefail pipeline-shape tests ==="

# Two ways of writing the shape have to be caught or the guard is decoration:
#
#   * the pipe broken across lines, which is how the longer pipelines in
#     pg_major_upgrade.sh are written -- so it is the form a future edit is MOST
#     likely to use, and a single-line regex is blind to it;
#   * the quiet flag anywhere in the option list and in any spelling -- bundled
#     in either order, given separately, or long (--quiet / --silent). It is the
#     early exit that opens the window, not the position of the letter.
#
# Hence awk over a line regex: `cont` carries "the previous line ended in a
# pipe" so the two-line form is one state, and `quiet_grep` matches a grep whose
# options contain a quiet flag however it is spelled.
{
	offenders=""
	scanned=0
	quiet_grep='grep([[:space:]]+-[^[:space:]]+)*[[:space:]]+(-[[:alpha:]]*q[[:alpha:]]*|--quiet|--silent)'
	while IFS= read -r rel; do
		f="$ROOT/$rel"
		[ -f "$f" ] || continue
		# Shell scripts and workflows by extension. Anything else is sniffed
		# only when it has no extension at all, which is what the hooks are:
		# .githooks/pre-push and friends carry a shebang and no suffix.
		base="${rel##*/}"
		case "$base" in
			*.sh | *.bash | *.yml | *.yaml) ;;
			*.*) continue ;;
			*)
				# A redirect, not a pipe: reading a file leaves no writer to kill.
				shebang=""
				read -r shebang < "$f" 2> /dev/null || true
				case "$shebang" in
					'#!'*sh*) ;;
					*) continue ;;
				esac
				;;
		esac
		scanned=$((scanned + 1))
		while IFS= read -r line_no; do
			offenders="$offenders ${rel}:${line_no}"
		done < <(awk -v qg="$quiet_grep" '
			{
				if ($0 ~ "\\|[[:space:]]*" qg) print NR
				else if (cont && $0 ~ "^[[:space:]]*" qg) print NR
				cont = ($0 ~ /\|[[:space:]]*$/)
			}
		' "$f" || true)
	done < <(git -C "$ROOT" ls-files)
	if [ -z "$offenders" ]; then
		ok "no branch is decided by a quiet grep reading from a pipe ($scanned files)"
	else
		fail_test "a quiet grep is fed from a pipe -- SIGPIPE under pipefail (#2447) at:$offenders"
	fi
}

echo
echo "Results: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
