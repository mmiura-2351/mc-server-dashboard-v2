#!/usr/bin/env bash
#
# test_release_tag.sh: self-test of scripts/release_tag.sh.
#
# Offline: the existing tags come from fixture files, never from git or GitHub.
#
# Exit code: 0 = all pass, non-zero = at least one failure.
set -uo pipefail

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

echo
echo "=== $pass passed, $fail failed ==="
[[ $fail -eq 0 ]]
