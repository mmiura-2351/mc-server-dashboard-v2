# Release Policy

Versioning and release conventions for Minecraft Server Dashboard v2. This
document fixes the *policy*: repository-wide SemVer versioning, tag names and
the version source of truth (Section 4.1), release-notes generation (Section
3), and the tag-driven release and hotfix workflows (Sections 4.3 and 5). It
also records the open artifact-publishing and automated-version-bumping
decisions (Section 6). A release does not build or publish component artifacts;
components are built from the checked-out revision by the deployment procedure
([`DEPLOYMENT.md`](DEPLOYMENT.md); Section 4.2 item 3 below).

> **One version for the whole monorepo.** `api/`, `worker/`, `relay/`, `webui/`,
> and `proto/` ship together and are kept in lock-step (see
> [`CONTRIBUTING.md`](CONTRIBUTING.md) and
> [`../REQUIREMENTS.md`](../REQUIREMENTS.md)). They therefore share **one
> repository-wide SemVer version**, not per-component versions.

## 1. Versioning (SemVer)

Versions follow [Semantic Versioning 2.0.0](https://semver.org/spec/v2.0.0.html)
as `MAJOR.MINOR.PATCH`:

| Part | Meaning |
|---|---|
| MAJOR | Backwards-incompatible change (HTTP API, the `proto/` contract, or operator-visible behavior) |
| MINOR | Backwards-compatible new functionality |
| PATCH | Backwards-compatible bug fix |

Because the API↔Worker contract lives in `proto/`, a **breaking `proto/`
change is a backwards-incompatible change** and is versioned accordingly.

### 1.1 During `0.x.y`

While the public surface is unstable (`0.x.y`):

- **Backwards-incompatible change** → bump MINOR (`0.1.0` → `0.2.0`).
- **New functionality or compatible bug fix** → bump PATCH (`0.1.0` → `0.1.1`).

Reaching `1.0.0` is decided separately, when the API and `proto/` contract are
judged stable enough for production use.

### 1.2 Scope vs versions

Versions are the SemVer tags of Section 2 and number *releases*. Scope is
defined by [`../REQUIREMENTS.md`](../REQUIREMENTS.md) Section 2 and is
independent of release numbers: a scope item may span several releases. Do not
encode scope names into a version string; use SemVer numbers for releases.

## 2. Tag naming

- Releases: `vX.Y.Z` (the leading `v` is required).
- Pre-releases: `vX.Y.Z-rc.N` (e.g. `v0.2.0-rc.1`). Other suffixes are not used
  by default.
- Any non-release tag (local verification, etc.) must **not** carry the `v`
  prefix.

## 3. Release notes (generated)

v2 does **not** keep a hand-maintained `CHANGELOG.md`. Release notes are
generated from the pull requests merged into a release, using their titles and
labels. This avoids the toil and the merge conflicts of a shared `[Unreleased]`
section, and it stays accurate because it derives from the merge history.

It works because of two conventions the project follows:

- PRs are **squash-merged**, so each release's history is one commit per PR with
  the PR title as the subject.
- PR titles are short and imperative, and each PR carries a category label.

At release time, the notes for `vX.Y.Z` are produced from the PRs merged since
the previous final release, and the notes for `vX.Y.Z-rc.N` from the PRs merged
since the highest lower tag, an rc or a final release. They are grouped by label
(Upgrade Notes first, then Breaking Changes / Features / Bug Fixes /
Documentation, with anything else under Other Changes) and with noise (the
`dependencies` and `chore` labels) excluded. The grouping and exclusion rules
live in [`.github/release.yml`](../../.github/release.yml); the labels driving
them are defined in [`CONTRIBUTING.md`](CONTRIBUTING.md) Section 5. Upgrade
Notes lists the PRs labelled `upgrade-note`: their deploy needs an operator
step, which each one's `## Upgrade note` section gives. GitHub lists a PR only
under the first group it matches, so such a PR appears there and not under the
group its category label sets: a `breaking` PR with an upgrade note is not
listed under Breaking Changes.

While no final release exists, the first release and every rc before it, the
generated notes would run from the first commit: over 300 KB, too long for a
release body. The body of such a release is the annotated tag's message
instead, written when the tag is cut (Section 4.3).

A curated `CHANGELOG.md` may be introduced if external consumers appear or at
`1.0.0`. Until then, the generated notes on each GitHub Release are the
changelog.

## 4. Release flow

### 4.1 Version source of truth: the git tag

**The git tag is the single authority for the version.** No version file tracks
the release and none is bumped per release — the `vX.Y.Z` tag on a commit *is*
the release version. The only checked-in `version` fields, `api/pyproject.toml`
and `webui/package.json`, are held at a frozen `0.0.0`: their manifests carry a
`version` field by convention (PEP 621 requires it; npm's manifest expects it),
but neither is a release version — neither is read at runtime and both are
intentionally never bumped. This is the simplest correct choice:
one repository-wide SemVer (per the monorepo note above), releases cut by tag
push (Section 4.3), and nothing that can drift out of step.

Both `worker/cmd/worker/main.go` and `relay/cmd/relay/main.go` declare
`var version = "0.0.0-dev"`, overridden at build time via
`go build -ldflags "-X main.version=<tag>"`. `api/Dockerfile` puts the
version in the `MCSD_VERSION` environment variable instead, which the API
reports at `GET /api/version`. All three Dockerfiles accept a
`VERSION` build arg (defaulting to `0.0.0-dev`), and `make build`,
`scripts/update.sh`, and `scripts/deploy.sh` pass
`git describe --tags --always --long` as that arg: `v0.1.0-3-g1a2b3c4` three
commits past `v0.1.0`, and `v0.1.0-0-g1a2b3c4` on the tagged commit itself. A
deploy of a release (`REF=vX.Y.Z`) passes the tag itself, because `git
describe` names the newest tag on the commit, which can be another one. So
only a release deploy stamps a bare tag, and it rebuilds every component.
`make update` of `main` rebuilds only what changed, so a bare tag there would
make one image read as a release its neighbours were not built from. A plain
`go build` without `-ldflags`, an API run from source, or a compose build
without the arg keeps the `0.0.0-dev` fallback, which is correct for local
development.

`make update` and `make deploy` fetch the tags from origin before they build
(`scripts/deploy_ref.sh`), so a build of `main` names the nearest tag in
`main`'s history rather than a bare SHA. A hotfix tag is not on that history,
so a build of `main` never names it. `make update REF=vX.Y.Z` deploys that release
instead of `main` and rebuilds every component from it, unless the stack
already runs that release ([`DEPLOYMENT.md`](DEPLOYMENT.md) Section 9).

**Alternatives considered and rejected:**

- *A top-level `VERSION` file as the authority.* Adds a bump-and-commit step
  before every tag and a second place that can disagree with the tag. It buys
  nothing while there are no build artifacts that must read a version offline.
- *Per-module versions.* Rejected by policy: the components ship in lock-step
  and share one repository-wide version (see the monorepo note above).

### 4.2 Release flow (policy)

1. Develop and merge PRs normally; each PR has a clear imperative title and a
   category label, and a release-affecting change signals the intended bump
   (MAJOR / MINOR / PATCH).
2. Cut a release by tagging `vX.Y.Z` on a green `main` commit and pushing the
   tag; the release workflow publishes the GitHub Release with the notes
   Section 3 describes.
3. A release does not build or publish the components (`api/`, `worker/`,
   `relay/`, `webui/`): the workflow in Section 4.3 only publishes the GitHub
   Release, and no registry-publish target exists. The runtime components have
   Dockerfiles and a single-host compose stack
   ([`DEPLOYMENT.md`](DEPLOYMENT.md)), and the deployment procedure builds them
   from the checked-out revision, stamping the version Section 4.1 names
   (the release tag, for a release deploy) — deploying the tagged commit is
   what makes a release's artifacts come from one source revision.

### 4.3 Cutting a release (operator steps)

The release is published by
[`.github/workflows/release.yml`](../../.github/workflows/release.yml), which
runs on push of any `v*` tag. To cut a release:

1. Pick the commit to release — normally the latest `main` — and confirm its CI
   is green.
2. Pick the version. In `0.x` the labels of the PRs merged since the previous
   final release decide it: any `breaking` PR bumps MINOR, and anything else
   bumps PATCH (Section 1.1). The lead proposes the version and the owner
   confirms it. This prints the proposal for the latest `main`:

   ```sh
   git fetch origin
   scripts/release_tag.sh next-version vX.Y.Z      # the previous final release
   ```

3. Tag it (annotated) and push the tag:

   ```sh
   git fetch origin
   git tag -a vX.Y.Z -m "vX.Y.Z" origin/main      # or a specific <sha>
   git push origin vX.Y.Z
   ```

   While no final release exists, the tag's message is the release body
   (Section 3). Write the notes in a file, and tag with this command in place
   of the `git tag` line above:

   ```sh
   git tag -a --cleanup=verbatim vX.Y.Z -F <file> origin/main
   ```

   `--cleanup=verbatim` keeps the file as written. Without it, git drops every
   line that starts with `#` as a comment, and with them every Markdown
   heading in the notes.

   The pre-push hook does not run `make check` for a push that updates only
   tags, such as this one or the deletion in step 4: the gate tests the
   checkout's tree, not the tagged commit, and step 1's green CI is the check
   for that commit.

4. The workflow then, for that tag, runs `scripts/release_tag.sh check`, which:
   - **validates** the tag is well-formed SemVer (`vX.Y.Z` or `vX.Y.Z-rc.N`,
     no leading zeros) and **fails** the release if it is not;
   - **checks monotonicity** — the tag must sort strictly above the highest
     existing release tag (the first-ever release is allowed);
   - **picks where the notes start**: the previous final release for a final
     tag, the highest lower tag for an rc, and none when no final release lies
     below the tag.

   It then **creates the GitHub Release**, marking any `-rc.N` tag as a GitHub
   pre-release. With a start, the notes are generated from it
   (`gh release create --generate-notes --notes-start-tag`, so they use
   [`.github/release.yml`](../../.github/release.yml)). With none, the body is
   the annotated tag's message (`--notes-from-tag`).

   No manual step in the GitHub UI is needed. If validation fails, delete the
   bad tag (`git push origin :refs/tags/vX.Y.Z`) and push a corrected one.

## 5. Hotfix

For a critical bug in a released version, a hotfix branched from the release tag
is acceptable instead of the normal flow from the main branch: branch from
`vX.Y.Z`, commit the fix, release as `vX.Y.(Z+1)`, and merge the fix back into
the main line.

`make update REF=vX.Y.(Z+1)` deploys the hotfix tag, which `main`'s history
does not contain, on a detached HEAD ([`DEPLOYMENT.md`](DEPLOYMENT.md)
Section 9, "Deploying a release"). On a host that follows `main`, the hotfix
undoes every change `main` made since `vX.Y.Z`. The deploy refuses it there as a
rollback only when one of those changes is a migration
([`DEPLOYMENT.md`](DEPLOYMENT.md) Section 9, "Rolling back a release").

## 6. Open decisions

- **Artifact build/publish** (Section 4.2 item 3): not provided; whether a
  release should build and publish component images to a registry is
  undecided.
- **Automated version bumping / PR-driven release cutting:** not adopted —
  manual tag push (Section 4.3) is the flow.

Decided: the **version source of truth** is the git tag (Section 4.1), and the
**release automation** is the tag-driven workflow (Section 4.3) plus the
release-notes config (Section 3).
