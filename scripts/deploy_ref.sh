#!/usr/bin/env bash
#
# deploy_ref.sh: resolve the ref a deploy builds, and move the checkout to it.
#
# REF is `main` or a release tag, vX.Y.Z or vX.Y.Z-rc.N (docs/dev/RELEASING.md
# Section 2). Anything else is refused before anything is fetched or built.
#
#   scripts/deploy_ref.sh [REF]     # REF defaults to main
#
# Run on its own, it fetches origin's main and tags, resolves REF to a commit
# and moves the checkout there. It swaps no containers: it is the first step of
# a PostgreSQL major upgrade (docs/dev/DEPLOYMENT.md Section 9).
#
# scripts/update.sh and scripts/deploy.sh source it instead and run the deploy
# preflight between its two steps. The ref is resolved once, to a SHA, so the
# preflight checks the commit the checkout then moves to, even when a push lands
# on origin in between.
#
# The checkout stays on branch `main` whatever REF names: `git checkout -B main
# <sha>` moves the branch to the commit. The post-checkout hook and the
# preflight's branch check therefore hold as written (docs/dev/AGENTS.md
# Section 1). That needs a commit on origin/main's history, so a release tag
# origin/main does not contain is refused.
#
# The functions use bash builtins and git only: the preflight sources this file,
# and runs on hosts where python3 or timeout may be missing.

# The release tag forms .github/workflows/release.yml accepts.
deploy_ref_tag_re='^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-rc\.(0|[1-9][0-9]*))?$'

# Resolve REF to the commit a deploy of it builds, fetching origin's main and
# tags first. Sets `deploy_ref_sha` on success; returns 1 with
# `deploy_ref_reason` set otherwise. Moves nothing: the fetch updates
# refs/remotes/origin/main and refs/tags only.
deploy_ref_resolve() {
	local ref="$1" fetch_status=0 fetch_deadline=120 timed_out=""
	deploy_ref_sha=""
	deploy_ref_reason=""

	if [ "$ref" != "main" ] && ! [[ "$ref" =~ $deploy_ref_tag_re ]]; then
		deploy_ref_reason="REF '${ref}' is neither 'main' nor a release tag (vX.Y.Z or vX.Y.Z-rc.N)."
		return 1
	fi

	# The fetch is the only network dependency, and it has no deadline of its
	# own. A hard-down network fails fast; a black-holed route or a stalled
	# proxy does not, and the caller would block with it indefinitely. 120s is
	# far longer than an incremental fetch of this repo takes on the deploy host,
	# so a slow but working link is never cut short.
	#
	# `timeout` is coreutils and present on the deploy host, but its ABSENCE must
	# degrade to an unbounded fetch, not to a failure on every run.
	#
	# --force lets a tag re-pointed on origin replace the local one. Without it
	# git refuses to clobber the tag and the fetch fails, which would refuse
	# every deploy, `main` included, until someone deleted the tag by hand.
	if command -v timeout > /dev/null 2>&1; then
		timeout "$fetch_deadline" git fetch --quiet --tags --force origin main > /dev/null 2>&1 || fetch_status=$?
		# Only meaningful when `timeout` actually ran it: 124 is its "the command
		# was still going" status, not one git assigns.
		if [ "$fetch_status" -eq 124 ]; then
			timed_out=1
		fi
	else
		git fetch --quiet --tags --force origin main > /dev/null 2>&1 || fetch_status=$?
	fi
	if [ -n "$timed_out" ]; then
		deploy_ref_reason="fetching origin/main and the release tags did not finish within ${fetch_deadline}s."
		return 1
	fi
	if [ "$fetch_status" -ne 0 ]; then
		deploy_ref_reason="could not fetch origin/main and the release tags."
		return 1
	fi

	if [ "$ref" = "main" ]; then
		if ! deploy_ref_sha="$(git rev-parse --verify --quiet "refs/remotes/origin/main^{commit}" 2>/dev/null)"; then
			deploy_ref_sha=""
			deploy_ref_reason="could not resolve origin/main to a commit after fetching it."
			return 1
		fi
		return 0
	fi

	# A tag in refs/tags need not be on origin: one cut here and not pushed, or
	# one deleted on origin after an earlier fetch brought it. FETCH_HEAD lists
	# every tag this fetch got from origin, one line each: "<object> TAB
	# not-for-merge TAB tag '<name>' of <url>". The ref resolves from there.
	local line tag_object=""
	while IFS= read -r line; do
		case "$line" in
			*$'\t'"tag '${ref}' of "*)
				tag_object="${line%%$'\t'*}"
				;;
		esac
	done < "$(git rev-parse --git-path FETCH_HEAD)"

	# The commit, not the tag object: an annotated tag names a tag object.
	if [ -z "$tag_object" ] ||
		! deploy_ref_sha="$(git rev-parse --verify --quiet "${tag_object}^{commit}" 2>/dev/null)"; then
		deploy_ref_sha=""
		deploy_ref_reason="origin has no release tag '${ref}'."
		return 1
	fi
	if ! git merge-base --is-ancestor "$deploy_ref_sha" "refs/remotes/origin/main" 2>/dev/null; then
		deploy_ref_reason="release tag '${ref}' (${deploy_ref_sha:0:7}) is not on origin/main's history, so 'main' cannot be moved to it."
		deploy_ref_sha=""
		return 1
	fi
	return 0
}

# Move the checkout to <sha>, on branch `main`. Returns 1 with
# `deploy_ref_reason` set when it cannot.
deploy_ref_checkout() {
	local sha="$1" ahead
	deploy_ref_reason=""

	# Moving `main` drops whatever it holds beyond <sha>. A commit origin/main
	# lacks would then be reachable from the reflog only, so refuse instead.
	if ahead="$(git rev-list --max-count=1 "refs/remotes/origin/main..refs/heads/main" 2>/dev/null)" &&
		[ -n "$ahead" ]; then
		deploy_ref_reason="local 'main' has commits origin/main lacks (${ahead:0:7} among them), and moving it to ${sha:0:7} would drop them. Push them, or keep them on another branch and reset 'main' to origin/main."
		return 1
	fi
	if ! git checkout --quiet -B main "$sha"; then
		deploy_ref_reason="could not check out ${sha:0:7} as 'main'."
		return 1
	fi
	return 0
}

# Run on its own (not sourced): resolve, then move.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
	set -euo pipefail

	repo_root="$(git rev-parse --show-toplevel 2>/dev/null)" || {
		echo "deploy ref: not a git checkout." >&2
		exit 1
	}
	cd "$repo_root"

	ref="${1:-main}"
	if ! deploy_ref_resolve "$ref" || ! deploy_ref_checkout "$deploy_ref_sha"; then
		echo "deploy ref: ${deploy_ref_reason}" >&2
		exit 1
	fi
	echo "deploy ref: the checkout is on 'main' at ${ref} (${deploy_ref_sha})."
fi
