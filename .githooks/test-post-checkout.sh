#!/usr/bin/env bash
#
# test-post-checkout.sh: self-contained unit tests for .githooks/post-checkout,
# and for .githooks/pre-rebase, which it relies on and which refuses a rebase
# that names another branch.
#
# Creates an isolated temporary git repo to simulate the primary checkout and
# exercises the linked-worktree exemption, clean-tree auto-restore, dirty-tree
# refusal, MCSD_ALLOW_PRIMARY_BRANCH override, in-operation guard
# (rebase/bisect), and staged-only / dirty-detached-HEAD edge cases.
#
# Exit code: 0 = all pass, non-zero = at least one failure.
set -euo pipefail

# When invoked from inside a git hook (pre-push runs `make check` -> `make
# test` -> this script), git exports GIT_DIR (and friends) pointing at the
# REAL repository. Those leak into every git command below and redirect the
# test init/commit/checkout calls onto the real repo instead of temp repos.
# Drop all GIT_* variables so the temp repos are truly isolated.
unset "${!GIT_@}"

HOOK="$(cd "$(dirname "$0")" && pwd)/post-checkout"
if [ ! -x "$HOOK" ]; then
	echo "FAIL: hook not found or not executable: $HOOK" >&2
	exit 1
fi

pass=0
fail=0

ok()  { echo "  PASS: $1"; pass=$((pass + 1)); }
fail_test() { echo "  FAIL: $1"; fail=$((fail + 1)); }

# Helper: create a throwaway git repo with a 'main' branch and one commit.
# Prints the repo path.
make_repo() {
	local dir
	dir="$(mktemp -d)"
	git -C "$dir" init -b main -q
	git -C "$dir" config user.email "test@example.com"
	git -C "$dir" config user.name "Test"
	touch "$dir/file.txt"
	git -C "$dir" add file.txt
	git -C "$dir" commit -q -m "init"
	echo "$dir"
}

# Run the hook inside a repo; returns the exit code.
# Usage: run_hook <repo> <prev_sha> <new_sha> <flag> [env_overrides...]
run_hook() {
	local repo="$1" prev="$2" new="$3" flag="$4"
	shift 4
	# Execute with the repo as GIT_DIR context so git commands inside the hook
	# operate on the test repo, not the real one.
	(
		cd "$repo"
		# shellcheck disable=SC2294
		env "$@" bash "$HOOK" "$prev" "$new" "$flag" 2>/dev/null
	)
}

run_hook_stderr() {
	local repo="$1" prev="$2" new="$3" flag="$4"
	shift 4
	(
		cd "$repo"
		env "$@" bash "$HOOK" "$prev" "$new" "$flag" 2>&1 >/dev/null
	)
}

echo "=== post-checkout tests ==="

# File checkout ($3 == 0) is always a no-op.
{
	repo="$(make_repo)"
	run_hook "$repo" "abc" "def" "0"
	ok "file checkout (flag=0) exits silently"
	rm -rf "$repo"
}

# A linked worktree is exempt at any path, and the primary checkout beside it is
# not. git fires the hook itself here, through core.hooksPath: `git worktree add`
# exits with the hook's status.
for path in .claude/worktrees/agent-xyz elsewhere/wt; do
	base="$(mktemp -d)"
	repo="$base/repo"
	mv "$(make_repo)" "$repo"
	git -C "$repo" config core.hooksPath "$(dirname "$HOOK")"
	exit_code=0
	out="$(git -C "$repo" worktree add -q "$base/$path" -b some-branch 2>&1)" || exit_code=$?
	if [ "$exit_code" -eq 0 ] && [ -z "$out" ]; then
		ok "linked worktree at $path is exempt (silent)"
	else
		fail_test "linked worktree at $path: exit=$exit_code output: $out"
	fi
	git -C "$repo" checkout -q -b stray 2>/dev/null || true
	current="$(git -C "$repo" symbolic-ref --short HEAD 2>/dev/null)"
	if [ "$current" = "main" ]; then
		ok "primary checkout beside $path: restored to main"
	else
		fail_test "primary checkout beside $path: expected main, got $current"
	fi
	rm -rf "$base"
done

# Primary checkout on main -- no action.
{
	repo="$(make_repo)"
	# HEAD is already on main; hook should be silent.
	out="$(run_hook_stderr "$repo" "abc" "def" "1")"
	if [ -z "$out" ]; then
		ok "primary checkout on main exits silently"
	else
		fail_test "primary on main produced output: $out"
	fi
	rm -rf "$repo"
}

# Clean-tree auto-restore.
{
	repo="$(make_repo)"
	main_sha="$(git -C "$repo" rev-parse HEAD)"
	git -C "$repo" checkout -q -b feature-x
	feature_sha="$(git -C "$repo" rev-parse HEAD)"
	# Now HEAD is on feature-x; simulate the hook firing.
	(
		cd "$repo"
		bash "$HOOK" "$main_sha" "$feature_sha" "1" 2>/dev/null
	)
	restored="$(git -C "$repo" symbolic-ref --short HEAD 2>/dev/null)"
	if [ "$restored" = "main" ]; then
		ok "clean tree: auto-restored to main"
	else
		fail_test "clean tree: expected HEAD=main, got HEAD=$restored"
	fi
	rm -rf "$repo"
}

# Clean-tree auto-restore prints AUTO-RESTORE message.
{
	repo="$(make_repo)"
	main_sha="$(git -C "$repo" rev-parse HEAD)"
	git -C "$repo" checkout -q -b feature-y
	feature_sha="$(git -C "$repo" rev-parse HEAD)"
	out="$(
		cd "$repo"
		bash "$HOOK" "$main_sha" "$feature_sha" "1" 2>&1 >/dev/null
	)"
	# A here-string rather than a pipe, here and at the two banner assertions
	# below: `grep -q` exits at its first match, so an `echo` feeding it can still
	# be mid-write and take SIGPIPE, and `pipefail` (set above) turns that 141 into
	# the pipeline's status -- the assertion then reports the banner missing
	# BECAUSE it was found.
	if grep -q "AUTO-RESTORE" <<< "$out"; then
		ok "clean tree: auto-restore message printed"
	else
		fail_test "clean tree: missing AUTO-RESTORE in output: $out"
	fi
	rm -rf "$repo"
}

# Dirty working tree (unstaged): auto-restore refused, exits non-zero.
{
	repo="$(make_repo)"
	main_sha="$(git -C "$repo" rev-parse HEAD)"
	git -C "$repo" checkout -q -b feature-dirty
	feature_sha="$(git -C "$repo" rev-parse HEAD)"
	# Make the working tree dirty (unstaged change).
	echo "dirty" >> "$repo/file.txt"
	exit_code=0
	(
		cd "$repo"
		bash "$HOOK" "$main_sha" "$feature_sha" "1" 2>/dev/null
	) || exit_code=$?
	if [ "$exit_code" -ne 0 ]; then
		ok "dirty tree: hook exits non-zero (refused)"
	else
		fail_test "dirty tree: expected non-zero exit, got 0"
	fi
	# Verify HEAD was NOT restored (still on feature-dirty).
	current="$(git -C "$repo" symbolic-ref --short HEAD 2>/dev/null)"
	if [ "$current" = "feature-dirty" ]; then
		ok "dirty tree: HEAD not changed"
	else
		fail_test "dirty tree: HEAD changed unexpectedly to $current"
	fi
	rm -rf "$repo"
}

# Dirty tree: ERROR message printed.
{
	repo="$(make_repo)"
	main_sha="$(git -C "$repo" rev-parse HEAD)"
	git -C "$repo" checkout -q -b feature-dirty2
	feature_sha="$(git -C "$repo" rev-parse HEAD)"
	echo "dirty" >> "$repo/file.txt"
	out="$(
		cd "$repo"
		bash "$HOOK" "$main_sha" "$feature_sha" "1" 2>&1 >/dev/null || true
	)"
	if grep -q "ERROR" <<< "$out"; then
		ok "dirty tree: ERROR message printed"
	else
		fail_test "dirty tree: missing ERROR in output: $out"
	fi
	rm -rf "$repo"
}

# MCSD_ALLOW_PRIMARY_BRANCH=1: skip restore, stay on branch.
{
	repo="$(make_repo)"
	main_sha="$(git -C "$repo" rev-parse HEAD)"
	git -C "$repo" checkout -q -b feature-override
	feature_sha="$(git -C "$repo" rev-parse HEAD)"
	(
		cd "$repo"
		MCSD_ALLOW_PRIMARY_BRANCH=1 bash "$HOOK" "$main_sha" "$feature_sha" "1" 2>/dev/null
	)
	current="$(git -C "$repo" symbolic-ref --short HEAD 2>/dev/null)"
	if [ "$current" = "feature-override" ]; then
		ok "MCSD_ALLOW_PRIMARY_BRANCH=1: branch left in place"
	else
		fail_test "MCSD_ALLOW_PRIMARY_BRANCH=1: expected feature-override, got $current"
	fi
	rm -rf "$repo"
}

# MCSD_ALLOW_PRIMARY_BRANCH=1: NOTICE message printed.
{
	repo="$(make_repo)"
	main_sha="$(git -C "$repo" rev-parse HEAD)"
	git -C "$repo" checkout -q -b feature-override2
	feature_sha="$(git -C "$repo" rev-parse HEAD)"
	out="$(
		cd "$repo"
		MCSD_ALLOW_PRIMARY_BRANCH=1 bash "$HOOK" "$main_sha" "$feature_sha" "1" 2>&1 >/dev/null
	)"
	if grep -q "NOTICE" <<< "$out"; then
		ok "MCSD_ALLOW_PRIMARY_BRANCH=1: NOTICE message printed"
	else
		fail_test "MCSD_ALLOW_PRIMARY_BRANCH=1: missing NOTICE in output: $out"
	fi
	rm -rf "$repo"
}

# Detached HEAD: auto-restored to main.
{
	repo="$(make_repo)"
	main_sha="$(git -C "$repo" rev-parse HEAD)"
	# Detach HEAD.
	git -C "$repo" checkout -q --detach HEAD
	detached_sha="$(git -C "$repo" rev-parse HEAD)"
	(
		cd "$repo"
		bash "$HOOK" "$main_sha" "$detached_sha" "1" 2>/dev/null
	)
	current="$(git -C "$repo" symbolic-ref --short HEAD 2>/dev/null || echo "detached")"
	if [ "$current" = "main" ]; then
		ok "detached HEAD: auto-restored to main"
	else
		fail_test "detached HEAD: expected main, got $current"
	fi
	rm -rf "$repo"
}

# In-operation guard: rebase-merge dir present → hook skips.
{
	repo="$(make_repo)"
	main_sha="$(git -C "$repo" rev-parse HEAD)"
	git -C "$repo" checkout -q -b feature-rebase
	feature_sha="$(git -C "$repo" rev-parse HEAD)"
	# Simulate a rebase in progress by creating the rebase-merge marker dir.
	mkdir -p "$repo/.git/rebase-merge"
	touch "$repo/.git/rebase-merge/head-name"
	out="$(run_hook_stderr "$repo" "$main_sha" "$feature_sha" "1")"
	hook_exit=0
	(
		cd "$repo"
		bash "$HOOK" "$main_sha" "$feature_sha" "1" 2>/dev/null
	) || hook_exit=$?
	current="$(git -C "$repo" symbolic-ref --short HEAD 2>/dev/null)"
	if [ "$hook_exit" -eq 0 ] && [ "$current" = "feature-rebase" ]; then
		ok "rebase-merge in progress: hook skips (branch unchanged)"
	else
		fail_test "rebase-merge guard: expected skip, got exit=$hook_exit branch=$current"
	fi
	rm -rf "$repo"
}

# Helper: a repo with one commit on `up` and another on `main`, both on top of
# `init`, where git fires the checked-in hooks itself. Prints the repo path.
make_rebase_repo() {
	local dir
	dir="$(make_repo)"
	git -C "$dir" checkout -q -b up
	touch "$dir/up.txt"
	git -C "$dir" add up.txt
	git -C "$dir" commit -q -m "up"
	git -C "$dir" checkout -q main
	touch "$dir/local.txt"
	git -C "$dir" add local.txt
	git -C "$dir" commit -q -m "local"
	git -C "$dir" config core.hooksPath "$(dirname "$HOOK")"
	echo "$dir"
}

head_of() { git -C "$1" symbolic-ref --short HEAD 2>/dev/null || echo detached; }

# In-operation guard: real rebases with the apply backend, whose first checkout
# comes before rebase-apply/ exists.
for how in "--apply" "pull --rebase" "--autostash" "--onto, HEAD stays" "-f" "empty reflog"; do
	repo="$(make_rebase_repo)"
	want="local up init"
	cmd=(rebase --apply up)
	case "$how" in
		"pull --rebase") cmd=(-c rebase.backend=apply pull -q --rebase . up) ;;
		"--autostash")
			echo dirty >> "$repo/file.txt"
			cmd=(rebase --apply --autostash up)
			;;
		"--onto, HEAD stays")
			MCSD_ALLOW_PRIMARY_BRANCH=1 git -C "$repo" checkout -q --detach up 2>/dev/null
			cmd=(rebase --apply --onto up main~1 main)
			;;
		"-f")
			want="local init"
			cmd=(rebase --apply -f main~1)
			;;
		"empty reflog") git -C "$repo" reflog expire --expire=now --all ;;
	esac
	exit_code=0
	out="$(git -C "$repo" "${cmd[@]}" 2>&1)" || exit_code=$?
	history="$(git -C "$repo" log --format=%s main | paste -sd ' ')"
	if [ "$exit_code" -eq 0 ] && [ "$history" = "$want" ] && [ "$(head_of "$repo")" = "main" ] \
	   && ! grep -q "AUTO-RESTORE" <<< "$out" && [ ! -e "$repo/.git/mcsd-rebase-pid" ]; then
		ok "git rebase ($how) on main completes"
	else
		fail_test "git rebase ($how): exit=$exit_code main='$history' output: $out"
	fi
	rm -rf "$repo"
done

# A checkout after a rebase that left HEAD detached is not the rebase's own, also
# when it stays at HEAD and writes no reflog entry.
for how in "rebase -i, quit" "rebase -i onto the same commit, quit" "rebase --merge, fast-forward"; do
	repo="$(make_rebase_repo)"
	case "$how" in
		"rebase --merge, fast-forward")
			MCSD_ALLOW_PRIMARY_BRANCH=1 git -C "$repo" checkout -q --detach main~1 2>/dev/null
			git -C "$repo" rebase -q --merge up >/dev/null 2>&1
			;;
		*)
			if [ "$how" != "rebase -i, quit" ]; then
				git -C "$repo" branch -q -f up main
			fi
			GIT_SEQUENCE_EDITOR="sed -i -e 1ibreak" git -C "$repo" rebase -q -i up >/dev/null 2>&1
			git -C "$repo" rebase --quit
			;;
	esac
	before="$(head_of "$repo")"
	git -C "$repo" checkout -q >/dev/null 2>&1 || true
	if [ "$before" = "detached" ] && [ "$(head_of "$repo")" = "main" ]; then
		ok "$how, then a checkout that stays at HEAD: auto-restores main"
	else
		fail_test "$how, then a checkout that stays at HEAD: $before, then $(head_of "$repo")"
	fi
	rm -rf "$repo"
done

# A rebase that fails before its checkout leaves its record. It does not silence a
# later checkout, which removes it.
{
	repo="$(make_rebase_repo)"
	touch "$repo/up.txt"
	git -C "$repo" rebase --apply up >/dev/null 2>&1 || true
	left="$([ -e "$repo/.git/mcsd-rebase-pid" ] && echo yes || echo no)"
	git -C "$repo" checkout -q --detach >/dev/null 2>&1 || true
	if [ "$left" = "yes" ] && [ "$(head_of "$repo")" = "main" ] \
	   && [ ! -e "$repo/.git/mcsd-rebase-pid" ]; then
		ok "a record left by a failed rebase: a later checkout auto-restores main"
	else
		fail_test "a record left by a failed rebase: left=$left, then $(head_of "$repo")"
	fi
	rm -rf "$repo"
}

# A rebase in a linked worktree, at any path, completes and records nothing.
for path in .claude/worktrees/agent-xyz elsewhere/wt; do
	repo="$(make_rebase_repo)"
	git -C "$repo" worktree add -q -b topic "$repo/$path" main 2>/dev/null
	exit_code=0
	out="$(git -C "$repo/$path" rebase --apply up 2>&1)" || exit_code=$?
	history="$(git -C "$repo" log --format=%s topic | paste -sd ' ')"
	if [ "$exit_code" -eq 0 ] && [ "$history" = "local up init" ] \
	   && [ "$(head_of "$repo/$path")" = "topic" ] && [ "$(head_of "$repo")" = "main" ] \
	   && [ -z "$(find "$repo/.git" -name mcsd-rebase-pid)" ]; then
		ok "git rebase --apply in a linked worktree at $path completes"
	else
		fail_test "git rebase --apply at $path: exit=$exit_code topic='$history' output: $out"
	fi
	rm -rf "$repo"
done

# A rebase that names another branch would leave the primary checkout on it, so
# pre-rebase refuses it, unless the override is set or git holds an autostash.
for backend in --merge --apply; do
	for how in refused override autostash; do
		repo="$(make_rebase_repo)"
		git -C "$repo" branch topic main
		before="$(git -C "$repo" rev-parse topic)"
		allow=0
		opts=()
		dirty=""
		case "$how" in
			override) allow=1 ;;
			autostash)
				opts=(--autostash)
				echo "uncommitted" >> "$repo/file.txt"
				dirty=" M file.txt"
				;;
		esac
		exit_code=0
		out="$(MCSD_ALLOW_PRIMARY_BRANCH=$allow git -C "$repo" rebase "$backend" "${opts[@]}" up topic 2>&1)" || exit_code=$?
		after="$(git -C "$repo" rev-parse topic)"
		state="$(head_of "$repo"):$(git -C "$repo" status --porcelain)"
		if [ "$how" = "refused" ]; then
			if [ "$exit_code" -ne 0 ] && [ "$after" = "$before" ] && [ "$state" = "main:" ] \
			   && [ -z "$(find "$repo/.git" -maxdepth 1 -name 'rebase-*')" ] \
			   && grep -q "REFUSED" <<< "$out"; then
				ok "git rebase $backend up topic: refused, still on main"
			else
				fail_test "git rebase $backend up topic: exit=$exit_code state='$state' output: $out"
			fi
		elif [ "$exit_code" -eq 0 ] && [ "$after" != "$before" ] && [ "$state" = "topic:$dirty" ] \
		     && grep -q "NOTICE.*'topic'" <<< "$out" && grep -q "git checkout main" <<< "$out"; then
			ok "git rebase $backend up topic ($how): notice, and the rebase runs"
		else
			fail_test "git rebase $backend up topic ($how): exit=$exit_code state='$state' output: $out"
		fi
		rm -rf "$repo"
	done
done

# git takes only the short name for the branch: this would detach HEAD.
{
	repo="$(make_rebase_repo)"
	exit_code=0
	out="$(git -C "$repo" rebase up refs/heads/main 2>&1)" || exit_code=$?
	if [ "$exit_code" -ne 0 ] && [ "$(head_of "$repo")" = "main" ] && grep -q "REFUSED" <<< "$out"; then
		ok "git rebase up refs/heads/main: refused, still on main"
	else
		fail_test "git rebase up refs/heads/main: exit=$exit_code head=$(head_of "$repo") output: $out"
	fi
	rm -rf "$repo"
}

# A branch that is already up to date: git runs no pre-rebase, and its autostash
# goes back on main.
for how in "--merge topic" "--apply topic" "--apply refs/heads/topic"; do
	read -r backend name <<< "$how"
	repo="$(make_rebase_repo)"
	git -C "$repo" branch topic main
	echo "uncommitted" >> "$repo/file.txt"
	exit_code=0
	out="$(git -C "$repo" rebase "$backend" --autostash main~1 "$name" 2>&1)" || exit_code=$?
	state="$(head_of "$repo"):$(git -C "$repo" status --porcelain)"
	if [ "$exit_code" -eq 0 ] && [ "$state" = "main: M file.txt" ] \
	   && [ -z "$(find "$repo/.git" -maxdepth 1 -name 'rebase-*')" ] && grep -q "AUTO-RESTORE" <<< "$out"; then
		ok "git rebase $backend --autostash of an up-to-date $name: auto-restored to main"
	else
		fail_test "git rebase $backend --autostash of an up-to-date $name: exit=$exit_code state='$state' output: $out"
	fi
	rm -rf "$repo"
done

# The refusal is for the primary checkout only.
{
	repo="$(make_rebase_repo)"
	git -C "$repo" branch topic main
	git -C "$repo" worktree add -q -b other "$repo/elsewhere/wt" main 2>/dev/null
	exit_code=0
	out="$(git -C "$repo/elsewhere/wt" rebase up topic 2>&1)" || exit_code=$?
	if [ "$exit_code" -eq 0 ] && [ "$(head_of "$repo/elsewhere/wt")" = "topic" ]; then
		ok "git rebase up topic in a linked worktree completes"
	else
		fail_test "git rebase up topic in a linked worktree: exit=$exit_code output: $out"
	fi
	rm -rf "$repo"
}

# In-operation guard: BISECT_LOG present → hook skips.
{
	repo="$(make_repo)"
	main_sha="$(git -C "$repo" rev-parse HEAD)"
	git -C "$repo" checkout -q -b feature-bisect
	feature_sha="$(git -C "$repo" rev-parse HEAD)"
	# Simulate a bisect session by creating the BISECT_LOG marker file.
	touch "$repo/.git/BISECT_LOG"
	hook_exit=0
	(
		cd "$repo"
		bash "$HOOK" "$main_sha" "$feature_sha" "1" 2>/dev/null
	) || hook_exit=$?
	current="$(git -C "$repo" symbolic-ref --short HEAD 2>/dev/null)"
	if [ "$hook_exit" -eq 0 ] && [ "$current" = "feature-bisect" ]; then
		ok "bisect in progress: hook skips (branch unchanged)"
	else
		fail_test "bisect guard: expected skip, got exit=$hook_exit branch=$current"
	fi
	rm -rf "$repo"
}

# Staged-only dirty tree: auto-restore refused.
{
	repo="$(make_repo)"
	main_sha="$(git -C "$repo" rev-parse HEAD)"
	git -C "$repo" checkout -q -b feature-staged
	feature_sha="$(git -C "$repo" rev-parse HEAD)"
	# Stage a change without committing (staged-only dirty).
	echo "staged change" >> "$repo/file.txt"
	git -C "$repo" add file.txt
	exit_code=0
	(
		cd "$repo"
		bash "$HOOK" "$main_sha" "$feature_sha" "1" 2>/dev/null
	) || exit_code=$?
	if [ "$exit_code" -ne 0 ]; then
		ok "staged-only dirty tree: hook exits non-zero (refused)"
	else
		fail_test "staged-only dirty tree: expected non-zero exit, got 0"
	fi
	current="$(git -C "$repo" symbolic-ref --short HEAD 2>/dev/null)"
	if [ "$current" = "feature-staged" ]; then
		ok "staged-only dirty tree: HEAD not changed"
	else
		fail_test "staged-only dirty tree: HEAD changed unexpectedly to $current"
	fi
	rm -rf "$repo"
}

# Dirty detached HEAD: auto-restore refused.
{
	repo="$(make_repo)"
	main_sha="$(git -C "$repo" rev-parse HEAD)"
	# Detach HEAD.
	git -C "$repo" checkout -q --detach HEAD
	detached_sha="$(git -C "$repo" rev-parse HEAD)"
	# Make the working tree dirty (unstaged change).
	echo "dirty" >> "$repo/file.txt"
	exit_code=0
	(
		cd "$repo"
		bash "$HOOK" "$main_sha" "$detached_sha" "1" 2>/dev/null
	) || exit_code=$?
	if [ "$exit_code" -ne 0 ]; then
		ok "dirty detached HEAD: hook exits non-zero (refused)"
	else
		fail_test "dirty detached HEAD: expected non-zero exit, got 0"
	fi
	current="$(git -C "$repo" symbolic-ref --short HEAD 2>/dev/null || echo "detached")"
	if [ "$current" = "detached" ]; then
		ok "dirty detached HEAD: stays detached (not restored)"
	else
		fail_test "dirty detached HEAD: HEAD changed unexpectedly to $current"
	fi
	rm -rf "$repo"
}

echo
echo "Results: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
