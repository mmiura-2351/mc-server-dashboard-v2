#!/usr/bin/env bash
#
# test_release_tag.sh: self-test of scripts/release_tag.sh.
#
# Offline: the existing tags and the labels come from fixture files, and the
# commits from a temp repository, never from GitHub.
#
# Exit code: 0 = all pass, non-zero = at least one failure.
set -uo pipefail

# Under pre-push, git exports GIT_DIR pointing at the real repository, which
# would send the temp repository's commits and tag there.
unset "${!GIT_@}"

script="$(cd "$(dirname "$0")" && pwd)/release_tag.sh"

pass=0
fail=0

ok()        { echo "  PASS: $1"; pass=$((pass + 1)); }
fail_test() { echo "  FAIL: $1"; fail=$((fail + 1)); }

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# expect_check <want> <tag> [<existing tag>...]: `check <tag>` against those
# tags exits 0 and prints <want>.
expect_check() {
  local want="$1" tag="$2" got
  shift 2
  printf '%s\n' "$@" > "$tmp/tags"
  if got="$(bash "$script" check "$tag" "$tmp/tags" 2> "$tmp/err")" && [[ "$got" == "$want" ]]; then
    ok "check $tag with {$*}"
  else
    fail_test "check $tag with {$*}: want '${want//$'\n'/ | }', got '${got//$'\n'/ | }' ($(cat "$tmp/err"))"
  fi
}

echo "=== release_tag.sh tests ==="

echo "--- check: where the release notes start ---"
# A final tag: the previous final release, past the rcs above it.
expect_check $'prerelease=false\nnotes_start=v0.10.0' \
  v0.11.0 v0.9.0 v0.10.0-rc.1 v0.10.0 v0.11.0-rc.1 v0.11.0-rc.2
# An rc: the highest lower tag, an rc or a final release.
expect_check $'prerelease=true\nnotes_start=v0.11.0-rc.1' \
  v0.11.0-rc.2 v0.9.0 v0.10.0 v0.11.0-rc.1
expect_check $'prerelease=true\nnotes_start=v0.10.0' \
  v0.11.0-rc.1 v0.9.0 v0.10.0-rc.1 v0.10.0
# No final release below the tag: the body is the tag's own message, for an rc
# after an rc too.
expect_check $'prerelease=true\nnotes_start=' v0.1.0-rc.1
expect_check $'prerelease=true\nnotes_start=' v0.1.0-rc.2 v0.1.0-rc.1
expect_check $'prerelease=false\nnotes_start=' v0.1.0 v0.1.0-rc.1 v0.1.0-rc.2

# expect_next <want> <previous release> [<one PR's labels>...]: `next-version`
# with those PRs merged since the previous release prints <want>.
expect_next() {
  local want="$1" previous="$2" got
  shift 2
  printf '%s\n' "$@" > "$tmp/labels"
  if got="$(bash "$script" next-version "$previous" "$tmp/labels" 2> "$tmp/err")" && [[ "$got" == "$want" ]]; then
    ok "next-version $previous with {$(paste -sd, "$tmp/labels")} -> $want"
  else
    fail_test "next-version $previous with {$(paste -sd, "$tmp/labels")}: want '$want', got '$got' ($(cat "$tmp/err"))"
  fi
}

echo "--- next-version: the version the labels propose ---"
# Any `breaking` PR bumps MINOR in 0.x, and PATCH starts again at 0.
expect_next v0.2.0 v0.1.0 "bug" "breaking upgrade-note" "chore"
expect_next v0.3.0 v0.2.5 "breaking"
# Anything else bumps PATCH, an upgrade note included.
expect_next v0.1.4 v0.1.3 "bug" "enhancement upgrade-note" "feature-request" "documentation dependencies security"

echo "--- next-version: a merged commit with no PR number ---"
# Its labels cannot be read, so it could hide a `breaking` PR: no version is
# proposed, and the commit is named. The refusal comes before any `gh api` call.
repo="$tmp/repo"
gitc() { git -C "$repo" -c user.name=test -c user.email=test@example.com -c commit.gpgsign=false -c tag.gpgsign=false "$@"; }
git init -q -b main "$repo"
gitc commit -q --allow-empty -m "Release base (#1)"
gitc tag v0.1.0
gitc commit -q --allow-empty -m "Change merged with a custom subject"
nonum="$(gitc rev-parse --short HEAD)"
gitc update-ref refs/remotes/origin/main HEAD
got="$(cd "$repo" && bash "$script" next-version v0.1.0 2> "$tmp/err")"
status=$?
if (( status != 0 )) && [[ -z "$got" ]] && grep -qF "$nonum" "$tmp/err"; then
  ok "next-version refuses $nonum, which names no PR"
else
  fail_test "next-version over $nonum, which names no PR: want a refusal naming it, got exit $status, '$got' ($(cat "$tmp/err"))"
fi

echo
echo "=== $pass passed, $fail failed ==="
[[ $fail -eq 0 ]]
