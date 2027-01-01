# Contributing Workflow

How a change moves from issue discovery and implementation planning through
branches, commits, pull requests, review, merge, and issue closure. Section 9
holds the rule for code comments and docstrings. Behavioral guidance for *how
to write the code*, and the project rules this workflow implements, are in
[`../../AGENTS.md`](../../AGENTS.md); documentation conventions are in
[`../README.md`](../README.md).

> The commands below are enforced by the git hooks (Section 4; the pre-push
> `make check`) and by the CI workflows (`.github/workflows/`).

> **LLM agents** — and anyone working on the shared deployment host — must
> also read [`AGENTS.md`](AGENTS.md) in this directory, the agent-facing
> operational manual (host ground rules, worktree mechanics, tooling quirks).
> Everything in this document applies there unchanged.

## 1. Issues

The tracker is a record. An issue becomes work only when the repository owner
approves it. The owner applies the `approved` label, or tells an agent which
issues to label. An agent never labels an issue the owner did not name.

- **A defect you find while doing other work** is not fixed in the current PR.
  The lead of the session files it, one issue per defect:
  1. Search the open issues for the same cause first
     (`gh issue list --state open --search "<symbol or error text>"`). If one
     exists, add your evidence there as a comment and file nothing.
  2. Give the `file:line`, the problem in one or two sentences, the command or
     input that shows it, and what a user or operator sees.
  3. Label it `bug`, the module label, and `low-priority`. Leave `low-priority`
     off only when a user or operator would hit the defect in normal use at
     the scale of [`../REQUIREMENTS.md`](../REQUIREMENTS.md) Section 1.1.

  A subagent does not file issues. It reports the defect to the lead.
- **A problem with the local machine or the host** is never an issue: an old
  or missing local tool, a full disk, agents that got in each other's way. A
  pull request cannot fix the machine, so an issue for it can never close. Ask
  one question: does following the docs, and nothing else, reproduce it?
  - Yes: the docs are wrong or incomplete. That is a defect in the docs, and
    it is filed like any other defect. Search the docs for the command or the
    requirement first, to be sure they say it.
  - No: report it to the owner in your final report, and file nothing.
- **An idea for new work** — a feature, a refactor, tooling, a process change,
  a decision the owner must make — is not filed by an agent. It goes in the
  final report as a proposal, and the owner files what they want done.
- A `low-priority` issue stays open until the owner approves or closes it.
  Nothing closes it automatically.

| Issue label | Meaning | Who applies it |
|---|---|---|
| `approved` | This is work to do | The owner, or an agent for the issues the owner named |
| `low-priority` | A recorded defect that nobody works on until it is approved | Whoever files it |

## 2. Plan before implementing

1. Create a branch (Section 3) and attach it to the issue.
2. Sketch the change (a task list or a short plan) before editing code.
3. If the issue is large, split it into sub-issues first; one branch per
   sub-issue.
4. The PR opened from the branch closes the issue with `Resolves #N`.

## 3. Branches

- `fix/issue-{N}-{slug}` for bugs, `chore/issue-{N}-{slug}` for
  release/CI/build maintenance with no user-facing effect (the `chore` label
  of Section 5), `test/issue-{N}-{slug}` for a change to tests only, and
  `feature/issue-{N}-{slug}` for everything else. One issue per branch.
- If no issue exists, omit the `issue-{N}-` segment: `fix/{slug}`,
  `chore/{slug}`, `test/{slug}` or `feature/{slug}`.
- `hotfix/vX.Y.Z` is not a work branch: it is the base that a hotfix's pull
  request merges into, in place of `main` ([`RELEASING.md`](RELEASING.md)
  Section 5). The work branch takes a name above.

Development is **worktree-based**: the root checkout stays on `main`, and each
branch lives in its own worktree
(`git worktree add <path> -b feature/issue-{N}-{slug}`). The checked-in
`post-checkout` hook enforces this by restoring the root checkout to `main`
whenever a checkout moves it off (Section 4); to intentionally inspect a
branch in the root checkout, see the override in [`AGENTS.md`](AGENTS.md).

A freshly created worktree has no installed dependencies; run `make bootstrap`
in it once (Section 4) before pushing, otherwise the pre-push `make check`
cannot run.

## 4. Commits

Install the git hooks once per clone:

```sh
make hooks-install
```

This points `core.hooksPath` at the checked-in `.githooks/`:

- **pre-commit** formats and lints the modules with staged changes.
- **pre-push** runs the full `make check` (lint + typecheck + test for all
  modules). CI runs most of it, but no CI job runs the three deploy helper
  suites in `make scripts-test` (`scripts/test_deploy_preflight.sh`,
  `test_pg_major_upgrade.sh` and `test_deploy_stamp.sh`); the `Makefile` says
  why. A push that updates only tags skips
  it: the gate tests the checkout's tree, not the tagged commit
  ([`RELEASING.md`](RELEASING.md) Section 4.3).
- **post-checkout** keeps the root checkout on `main` (the worktree model,
  Section 3). It stays silent in worktrees; overrides and edge cases are in
  [`AGENTS.md`](AGENTS.md).
- **pre-rebase** refuses a rebase in the root checkout that names a branch other
  than `main`, and tells post-checkout that any other rebase there is starting,
  so that it leaves the rebase alone. The override and the exception are in
  [`AGENTS.md`](AGENTS.md).

A fresh worktree also needs its dependencies installed once — each worktree
keeps its own `webui/node_modules` and `api/.venv`, so a newly created one
starts empty:

```sh
make bootstrap
```

Without it the **pre-push** `make check` fails before it can run. The target
runs `npm ci` (webui) and `uv sync` (api).

- Don't bypass failing pre-commit / pre-push hooks; fix the cause. A failed
  **pre-commit** means the commit did not happen; a failed **pre-push** means
  the push did not happen but the commit stands. Either way, fix the cause in a
  **new** commit rather than `--amend` — the branch is squashed at merge
  (Section 7), so the extra commit costs nothing.
- Commit messages are English, with a short imperative subject.

## 5. Pull requests

- **Title**: short imperative ("Fix Y", not "Fixed Y" or "Y fix"), with no
  trailing period and no conventional-commit prefix such as `fix:` or
  `feat(api):`.
- **Body**: include `Resolves #N` (or `Fixes` / `Refs`) on its own line when a
  related issue exists; omit it when there is none. Then, in at most 40 lines,
  counted from the first `##` heading to the end of the body:
  - `## Why` — the goal, in a sentence or two.
  - `## What changed`.
  - `## Done when` — the checks that define done, each one able to pass or
    fail. Take them from the issue. If the issue has none, write them before
    you write code.
  - `## Verification` — for each check, the command you ran and its result.
  - `## Upgrade note` — only on a PR labelled `upgrade-note` (below): the step
    an operator takes to deploy it.

  Longer evidence goes in a PR comment.
- Each PR carries **exactly one** category label — these drive the generated
  release notes (see [`RELEASING.md`](RELEASING.md)). Pick the single best fit:

  | Label | When to use | Release-notes group |
  |---|---|---|
  | `breaking` | Backwards-incompatible change (HTTP API, `proto/` contract, or operator-visible behavior) | Breaking Changes |
  | `feature-request` | New capability beyond the current scope | Features |
  | `enhancement` | Improvement to existing functionality | Features |
  | `bug` | Bug fix | Bug Fixes |
  | `documentation` | Docs-only change | Documentation |
  | `dependencies` | Dependency updates | *excluded* |
  | `chore` | Release/CI/build maintenance with no user-facing effect | *excluded* |
- A PR that fixes a vulnerability or applies a security update also carries
  `security`. Its author applies it, or, on a Dependabot security-update PR,
  whoever triages it. It is not a category: the PR still carries one label
  from the table above, which sets its release-notes group
  ([`DEPENDENCIES.md`](DEPENDENCIES.md) Section 4).
- A PR whose deploy needs an operator step, such as a command to run, a
  setting to change or a check before the update, also carries `upgrade-note`,
  beside its one category label, and its body has a `## Upgrade note` section
  that gives the step. Each requires the other: no label without the section,
  and no section without the label. The release notes list these PRs first,
  in an Upgrade Notes group, in place of the group their category label sets:
  GitHub lists a PR only under the first group it matches, so a `breaking` PR
  with an upgrade note is not listed under Breaking Changes. A PR labelled
  `dependencies` or `chore` is left out of the notes whatever else it carries,
  so a PR that needs an operator step takes another category label.
- In this monorepo, a PR that changes the `proto/` contract updates `api/` and
  `worker/` together; never merge a contract change that leaves one side
  uncompiled or unimplemented.
- An intentional contract break carries the `breaking` label, which both drives
  the release-notes group and skips the buf-breaking CI gate (see
  [`../../proto/README.md`](../../proto/README.md)); the version bump follows
  [`RELEASING.md`](RELEASING.md) Section 1.
- A PR that adds an Alembic migration renumbers it to `main`'s current head at
  the final rebase before merge: parallel PRs each chain off the same head, so
  whichever merges second collides until renumbered. Expect this whenever more
  than one open PR touches `api/migrations/`. The migration guard fails on
  duplicate heads or numbers locally (`make check`) and in CI; CI checks the
  merge ref, so it sees the collision the moment `main` moves, but only
  re-runs on the next push. The rebase-time renumber is the discipline that
  prevents the collision.
- PR descriptions and issues are written in English.
- The `pr-policy` workflow (`.github/workflows/pr-policy.yml`, with the rules
  in `scripts/check_pr_policy.py`) checks the rules a machine can decide. It
  runs whenever a pull request is opened, edited, pushed to, reopened or
  relabelled:

  | Rule | On a bot's pull request |
  |---|---|
  | Exactly one category label. `security`, `upgrade-note` and other labels do not count | checked |
  | The `upgrade-note` label if and only if a `## Upgrade note` section | checked |
  | A title with no trailing period and no conventional-commit prefix | not checked |
  | The `## Why`, `## What changed`, `## Done when` and `## Verification` sections, and the 40-line limit | not checked |
  | No comment or docstring on an added line cites this repository (Section 9). In shell, YAML, TOML, a Dockerfile or the Makefile, a `#` after whitespace counts as a comment even inside a heredoc, a YAML literal or folded block or a TOML multi-line string | checked |

  A bot's pull request is one GitHub marks as opened by a bot, such as
  Dependabot's and the lock refresh's. The bot generates its title and body:
  Dependabot's titles carry the `chore(deps):` prefix
  ([`DEPENDENCIES.md`](DEPENDENCIES.md) Section 6). The other rules of this
  section are for the author and the reviewer.

## 6. Review

Inspect a PR thoroughly:

- **Description & metadata** —
  `gh pr view <N> --json title,body,state,labels,headRefName`.
- **The changes** — `gh pr diff <N>` (add `--name-only` for just the file list).
- **Inline review comments** —
  `gh api repos/{owner}/{repo}/pulls/<N>/comments`. For the PR conversation
  thread, `gh api repos/{owner}/{repo}/issues/<N>/comments`.
- **Run it locally** — `gh pr checkout <N>`.

Review against the PR's `Done when` list, and try to break the change. A
finding needs evidence: the command or test you ran and its output, or the
exact input and the wrong result. Each finding links a `file:line` and has one
class:

| Class | What it is | What happens |
|---|---|---|
| `blocking` | A `Done when` check fails. Or the PR introduces a defect that a user or operator would hit in normal use. Or the PR breaks a repository contract (Section 5) or the gate. | Fixed in this PR. |
| `defect` | Any other defect you demonstrated: one that needs unlikely conditions, one with a minor effect, or one that was there before the PR. | Does not block. Filed as an issue (Section 1). |
| `note` | Everything else: style, wording, naming, a test that could pin more, a risk you did not demonstrate, hardening for a failure nobody has observed. | Stays in the review. Never an issue. |

"No findings" is a valid review.

A later round checks that each `blocking` finding is fixed and reviews what the
fix changed. It does not search the rest of the PR again. If the fix adds new
behavior, review that part as new code. A `blocking` defect you notice anywhere
still blocks.

Submit reviews with `gh pr review`. Approve when no `blocking` finding remains.
There is no limit on rounds.

## 7. Merge

Squash-merge by default:

```
gh pr merge <N> --squash --delete-branch
```

The squash commit subject is the PR title; the body is one or two short
paragraphs. Avoid rebase- or merge-commit modes unless explicitly asked.

## 8. Closing issues

An issue is closed only after the PR that addresses it is merged. The closing
comment includes a one-line summary and the PR/commit reference.

The exception is an issue the owner decides not to work on: a duplicate, one
that `main` already fixes, or one that is not planned. The owner closes it, or
names it for an agent to close, and the closing comment gives the reason.

## 9. Code comments and docstrings

This section covers comments and docstrings in code, tests, scripts and
configuration. It does not cover Markdown documents, or generated files and
lockfiles, which are regenerated, not edited. A comment or docstring states
only what the code does now, and why where the code cannot show it. It cites
no issue or pull request of this repository: history lives in git and the
issue tracker. A change that makes a comment false fixes it in the same
change. Other existing comments are cleaned up by a change made for that,
never in passing ([`../../AGENTS.md`](../../AGENTS.md) Section 5.2).

- **Remove** narration that restates the code; decorative headers and banners;
  stale rollout, milestone and "previously / now" descriptions; and the history
  of this repository's issues and pull requests, their numbers included.
- **Keep, short:** API contracts, permission boundaries, races and their
  guards, limits, protocol and safety constraints, accessibility behavior, and
  workarounds with their trigger, an upstream issue or advisory included.
- **Fix** a claim the code no longer bears out. Check every rewritten sentence
  against the code. A change made to clean up comments lists each correction
  in its pull request body or, when the list would take the body past the
  limit of Section 5, in a comment on the pull request that the body links to.
- **Never change**, under this rule, tool directives (`noqa`, `type: ignore`,
  `pragma`, `//go:`, `nolint`, `biome-ignore`, `@ts-expect-error`,
  `@vitest-environment`, `/// <reference`, `shellcheck`, `# syntax=`,
  shebangs), the version comment after a pinned action SHA, or the text that a
  check or a documented policy requires in a comment, such as the
  `<image>:<tag>` and pushed date above a CI image digest
  (`scripts/check_image_pins.py`, [`DEPENDENCIES.md`](DEPENDENCIES.md)
  Section 6). They change only with the code or the pin they belong to. The
  rest of such a comment follows this rule.

The `pr-policy` workflow (Section 5) fails a pull request when a comment or
docstring on a line it adds cites a `#N` or links to an issue or pull request
of this repository. An edited line counts as added, but a number that a
comment on a line the same diff removes already cites passes, in any file. So
re-wording or moving a comment that cites an issue does not force its cleanup
in passing ([`../../AGENTS.md`](../../AGENTS.md) Section 5.2); the comment
cleanup in #5151 removes those citations. A bare `#N` reads as this
repository's, so an upstream issue is cited as `owner/repo#N` or by its URL.
