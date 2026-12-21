#!/usr/bin/env bash
#
# test-pre-push.sh: self-contained unit tests for .githooks/pre-push.
#
# Pushes from a temporary repo to a temporary bare remote through the real
# hook, so git itself writes the hook's stdin. A stub `make` first on PATH
# records each call instead of running the gate.
#
# Exit code: 0 = all pass, non-zero = at least one failure.
set -euo pipefail

# pre-push runs `make check` -> `make test` -> this script, and git exports
# GIT_DIR (and friends) for the real repository into the hook. Drop them so
# the git commands below act on the temporary repos only.
unset "${!GIT_@}"

HOOKS="$(cd "$(dirname "$0")" && pwd)"
if [ ! -x "$HOOKS/pre-push" ]; then
	echo "FAIL: hook not found or not executable: $HOOKS/pre-push" >&2
	exit 1
fi

pass=0
fail=0

ok()        { echo "  PASS: $1"; pass=$((pass + 1)); }
fail_test() { echo "  FAIL: $1"; fail=$((fail + 1)); }

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

mkdir "$tmp/bin"
cat > "$tmp/bin/make" <<EOF
#!/bin/sh
echo "\$*" >> "$tmp/make.log"
EOF
chmod +x "$tmp/bin/make"

git init -q --bare "$tmp/remote.git"
git init -q -b main "$tmp/repo"
git -C "$tmp/repo" config user.email "test@example.com"
git -C "$tmp/repo" config user.name "Test"
git -C "$tmp/repo" config core.hooksPath "$HOOKS"
git -C "$tmp/repo" commit -q --allow-empty -m "init"

# Usage: push <refspec>...; sets exit_code and make_calls.
push() {
	rm -f "$tmp/make.log"
	exit_code=0
	PATH="$tmp/bin:$PATH" git -C "$tmp/repo" push -q "$tmp/remote.git" "$@" \
		> /dev/null 2>&1 || exit_code=$?
	make_calls="$(cat "$tmp/make.log" 2> /dev/null || true)"
}

# ---------------------------------------------------------------------------
echo "=== pre-push tests ==="

# --- 1. A push of only tags skips the gate; one with a branch runs it ---
{
	git -C "$tmp/repo" tag -a v0.1.0 -m "v0.1.0"
	push v0.1.0
	if [ "$exit_code" -eq 0 ] && [ -z "$make_calls" ]; then
		ok "push of only a tag: exits 0 without running make"
	else
		fail_test "push of only a tag: expected exit 0 and no make, got exit=$exit_code make=[$make_calls]"
	fi

	git -C "$tmp/repo" commit -q --allow-empty -m "second"
	git -C "$tmp/repo" tag -a v0.2.0 -m "v0.2.0"
	push main v0.2.0
	if [ "$exit_code" -eq 0 ] && [ "$make_calls" = "check" ]; then
		ok "push of a branch and a tag: runs make check"
	else
		fail_test "push of a branch and a tag: expected make check, got exit=$exit_code make=[$make_calls]"
	fi
}

# ---------------------------------------------------------------------------
echo
echo "Results: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
