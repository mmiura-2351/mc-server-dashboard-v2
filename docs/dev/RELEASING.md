# Release Policy

Versioning and release conventions for Minecraft Server Dashboard v2. This
document fixes the *policy*: repository-wide SemVer versioning, tag names and
the version source of truth (Section 4.1), release-notes generation (Section
3), the tag-driven release flow and its runbooks for cutting, checking,
deploying and rolling back a release (Section 4), hotfixes (Section 5), and how
the project runs once releases exist (Section 6). A release does not build or
publish component artifacts; components are built from the checked-out
revision by the deployment procedure ([`DEPLOYMENT.md`](DEPLOYMENT.md); Section
4.2 item 3 below).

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
   category label, and the labels decide the next version (Section 6.3).
2. Cut a release candidate `vX.Y.Z-rc.N` on a green `main` commit, check it on
   dev, and then tag `vX.Y.Z` on the same commit (Section 4.3). For each tag
   pushed, the release workflow publishes a GitHub Release with the notes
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
runs on push of any `v*` tag. Every release is cut first as a release
candidate, `vX.Y.Z-rc.N`, which dev checks before the final tag goes on the
same commit. To cut a release:

1. Pick the commit to release — normally the latest `main` — and confirm its CI
   is green. Every line this prints must read `success`. It lists the commit's
   push runs: `sanity`, which every push to `main` runs, the workflows that the
   paths it changed trigger, and a `release` run for each tag already on it.
   Without `--event push` the list also holds Dependabot's and scheduled runs,
   and `gh run list` returns 20 runs unless `--limit` says otherwise:

   ```sh
   git fetch origin
   S="$(git rev-parse origin/main)"      # or "$(git rev-parse <sha>)"
   gh run list --commit "$S" --event push --limit 100 \
     --json name,conclusion,status \
     --jq '.[] | "\((.conclusion | select(. != "")) // .status) \(.name)"'
   ```

   Dev must not already run a later commit: step 5 deploys the rc there, and
   the deploy refuses a target older than what runs as a rollback
   ([`DEPLOYMENT.md`](DEPLOYMENT.md) Section 9, "Rolling back a release").
2. Pick the version. In `0.x` the labels of the PRs merged since the previous
   final release decide it: any `breaking` PR bumps MINOR, and anything else
   bumps PATCH (Section 1.1). The lead proposes the version and the owner
   confirms it. This prints the proposal for the latest `main`:

   ```sh
   git fetch origin
   scripts/release_tag.sh next-version vX.Y.Z      # the previous final release
   ```

   With no final release yet there is nothing to count from: the first
   release is `v0.1.0`, by the owner's decision.

3. Tag the release candidate (annotated), from `-rc.1`, and push the tag:

   ```sh
   git tag -a vX.Y.Z-rc.N -m "vX.Y.Z-rc.N" "$S"
   git push origin vX.Y.Z-rc.N
   ```

   While no final release exists, the tag's message is the release body
   (Section 3). Write the notes in a file, and tag with this command in place
   of the `git tag` line above:

   ```sh
   git tag -a --cleanup=verbatim vX.Y.Z-rc.N -F <file> "$S"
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
   - **checks the commit** — a final tag must be on the commit of its version's
     highest rc, when it has one. A hotfix has none (Section 5);
   - **picks where the notes start**: the previous final release for a final
     tag, the highest lower tag for an rc, and none when no final release lies
     below the tag.

   It then **creates the GitHub Release**, marking any `-rc.N` tag as a GitHub
   pre-release. With a start, the notes are generated from it
   (`gh release create --generate-notes --notes-start-tag`, so they use
   [`.github/release.yml`](../../.github/release.yml)). With none, the body is
   the annotated tag's message (`--notes-from-tag`).

   No manual step in the GitHub UI is needed. If validation fails, delete the
   bad tag on the remote and locally (`git push origin :refs/tags/vX.Y.Z`, then
   `git tag -d vX.Y.Z`) and push a corrected one.

5. Check the rc on dev (Section 4.4). A failure is fixed on `main`, and the
   fix is cut as the next rc, `-rc.(N+1)`, from step 1.
6. Tag the final release on the commit the rc passed, and push it. Step 4 runs
   again and publishes it as a full release:

   ```sh
   git fetch --tags origin
   git tag -a vX.Y.Z -m "vX.Y.Z" "vX.Y.Z-rc.N^{commit}"
   git push origin vX.Y.Z
   ```

   While no final release exists, write its notes in a file and tag it with
   `--cleanup=verbatim -F <file>`, as in step 3. Production then upgrades to it
   (Section 4.5).

### 4.4 Checking a release candidate

Dev follows `main` and hosts each rc. Production deploys a release cut from
`main` only once its rc has passed this check on dev (Section 6.2). A hotfix
has no rc (Section 5).

1. Upgrade dev to the rc as Section 4.5 does, with `REF=vX.Y.Z-rc.N`.
2. Check what runs:
   - `make status` prints `Deployed: vX.Y.Z-rc.N (<sha>), post-deploy
     healthcheck ok` ([`DEPLOYMENT.md`](DEPLOYMENT.md) Section 9, "The three
     deploy records").
   - Admin, Workers reads "API version: vX.Y.Z-rc.N", every Worker's version
     is the same tag, and no Worker is marked "not the API's release"
     ([`../ui/WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 6.12).
3. Use it: sign in, list the servers, start one and join it, stop it, take a
   backup and download it, and connect through the relay when its profile is
   on.
4. Leave it running for as long as the owner sets before step 6 of Section
   4.3.

### 4.5 Upgrading a host to a release

These steps upgrade dev to an rc and production to a final release. A release
deploy rebuilds every component, so the Worker's restart stops every running
Minecraft server ([`DEPLOYMENT.md`](DEPLOYMENT.md) Section 9, "Deploying a
release"). Run it when the servers may be down.

1. Read the upgrade notes. `make status` names the release the host runs on
   its `Deployed:` line. Read the Upgrade Notes of every release after it, up
   to the target, oldest first: a host may skip releases, but not their notes
   (Section 6.4). `gh release view <tag>` prints a release's notes, and each PR
   listed under Upgrade Notes gives its step in its `## Upgrade note` section.
   A host that runs a build of `main`, as every host does before the first
   release, follows instead the notes of [`DEPLOYMENT.md`](DEPLOYMENT.md)
   Section 9 that are newer than that build, the commit `.last-deploy-sha`
   names.
2. Back up with the commands of [`DEPLOYMENT.md`](DEPLOYMENT.md) Section 10,
   and note down the run directory its `backup complete` line names. Keep that
   run until the release has passed step 4. A rollback across a migration
   restores it (Section 4.6).
3. Deploy the tag, from the repo root:

   ```sh
   ./scripts/deploy_ref.sh vX.Y.Z    # moves the checkout to the tag, swaps no container
   ./scripts/pg_major_upgrade.sh     # does nothing unless the PostgreSQL major changes
   make update REF=vX.Y.Z
   ```

   These are the three commands of [`DEPLOYMENT.md`](DEPLOYMENT.md) Section 9's
   PostgreSQL major caveat, which explains each. Today `make update` without
   `REF` deploys `main`, so a production deploy always names the release. The
   owner has decided that a bare `make update` is to deploy the highest final
   release tag instead (Section 6.2), and naming `REF` stays correct then.

   A checkout from before `REF` existed has no `scripts/deploy_ref.sh`, and its
   `make update` ignores `REF` and deploys `main`. Move such a checkout once by
   hand, in place of the first command:

   ```sh
   git fetch --tags origin main && git merge --ff-only vX.Y.Z
   ```

4. Check it and use it as Section 4.4 steps 2 and 3 do, with the release's tag.
5. If it fails and the fix cannot wait, roll back (Section 4.6).

### 4.6 Rolling back a release

Fix forward first: a fix on `main` that ships in the next release, or a hotfix
(Section 5). Roll back only when the host cannot wait for one.

[`DEPLOYMENT.md`](DEPLOYMENT.md) Section 9, "Rolling back a release", gives the
steps. With no migration between the two releases,
`MCSD_ALLOW_ROLLBACK=1 make update REF=<the release before>` is the whole
rollback. Across a migration, the API and the Worker are stopped and the backup
of Section 4.5 step 2 is restored ([`DEPLOYMENT.md`](DEPLOYMENT.md) Section 10)
before that deploy. The restore loses everything since the backup, play
included. Older code need not read what a newer release wrote (Section 6.4),
so read the notes of the release rolled back before either.

- `REF` names only `main` or a release tag, so the first release has no
  release before it to roll back to. The way back from it is a fix forward.
- A rollback across a PostgreSQL major upgrade is not covered by these steps:
  the older release's `db` cannot open the newer major's volume. The release
  that changes the major gives its way back in its upgrade note.

## 5. Hotfix

A fix goes forward from `main`: an urgent fix lands on `main` and ships in the
next release, cut as Section 4.3 cuts any release. A hotfix branch is the
exception, for when `main` holds unreleased changes that must not ship yet.

- Only the latest release gets a hotfix, and only until an rc of a later
  version exists. Step 4 of Section 4.3 then refuses the hotfix's tag:
  `v0.1.1` is below the highest tag once `v0.2.0-rc.1` exists, and is not on its
  rc's commit once `v0.1.1-rc.1` exists.
- A hotfix carries no migration. A fix that needs one ships from `main`.
- The same fix reaches `main` by a normal PR.

To release one:

1. Create `hotfix/vX.Y.Z` on origin at the release's commit. It is a branch
   push, so the pre-push gate runs:

   ```sh
   git fetch --tags origin
   git push origin "vX.Y.Z^{commit}:refs/heads/hotfix/vX.Y.Z"
   ```

2. Make the fix on a work branch started from `origin/hotfix/vX.Y.Z`
   ([`CONTRIBUTING.md`](CONTRIBUTING.md) Section 3), and open its PR with
   `--base hotfix/vX.Y.Z`. The CI workflows run on a PR into any branch,
   `pr-policy` included. A push to the hotfix branch runs none, and branch
   protection covers `main` only, so review holds the rules above.
3. Once it is merged, tag the branch as the next PATCH and push the tag. Its
   notes start at `vX.Y.Z` (Section 4.3 step 4):

   ```sh
   git fetch origin
   git tag -a vX.Y.(Z+1) -m "vX.Y.(Z+1)" origin/hotfix/vX.Y.Z
   git push origin vX.Y.(Z+1)
   ```

4. Bring the fix to `main`: a PR from a branch started from `origin/main`,
   with the hotfix's squash commit cherry-picked onto it.
5. Upgrade production to it as Section 4.5 does, with the tag
   `vX.Y.(Z+1)`. Its first command checks the hotfix out on a detached HEAD,
   which `scripts/pg_major_upgrade.sh` accepts as it accepts `main`.

A hotfix has no rc. Dev follows `main`, and a hotfix is not deployed there.
`make update REF=vX.Y.(Z+1)` deploys the hotfix tag, which `main`'s history
does not contain, on a detached HEAD ([`DEPLOYMENT.md`](DEPLOYMENT.md)
Section 9, "Deploying a release"). On a host that follows `main`, the hotfix
undoes every change `main` made since `vX.Y.Z`. The deploy refuses it there as a
rollback only when one of those changes is a migration
([`DEPLOYMENT.md`](DEPLOYMENT.md) Section 9, "Rolling back a release").

## 6. After the first release

The owner set this policy on 2026-12-21, for the releases from `v0.1.0` on.

### 6.1 Branches

- `main` is the only long-lived branch. There are no release branches: a
  release is a tag on `main`'s history, and a hotfix release is a tag on its
  `hotfix/vX.Y.Z` branch.
- A `hotfix/vX.Y.Z` branch exists only for a hotfix (Section 5).

### 6.2 What each host runs

- Production runs final releases only.
- Dev follows `main` and hosts each rc (Section 4.4).
- The default ref is decided but not yet built: a bare `make update` or
  `make deploy` is to target the highest final release tag, and dev then
  passes `REF=main`. Today a bare one still deploys `main`, so a production
  deploy always passes `REF=vX.Y.Z` (Section 4.5).

### 6.3 Versions and when to release

- The labels of the PRs merged since the previous final release give the next
  version: in `0.x`, any `breaking` PR bumps MINOR, and anything else bumps
  PATCH. `scripts/release_tag.sh next-version` computes it, the lead proposes
  it, and the owner confirms it (Section 4.3 step 2).
- A release is cut on the owner's order.
- `v0.1.0` waits for a natural stopping point that the owner picks, "with
  the items on hold today taken into account" (the owner's words of
  2026-12-21). It does not ship as soon as the #4713 PRs land.
- What `1.0.0` requires is not decided (Section 1.1).

### 6.4 Compatibility and support

- Only the latest release is supported. It alone gets a hotfix (Section 5).
- The components deploy together and run the same release. Mixed versions are
  not supported. A Worker of another release still registers, and Admin,
  Workers marks it ([`../ui/WEBUI_SPEC.md`](../ui/WEBUI_SPEC.md) Section 6.12).
- Migrations are forward-only, and each release upgrades the database of any
  earlier release.
- Releases may be skipped on upgrade. The operator then follows the upgrade
  notes of every release skipped, oldest first. A release that must not be
  skipped says so in its notes.
- New code reads data written by older releases.
- A new setting has a default. A removed or renamed setting is `breaking` and
  carries an upgrade note.
- A deploy step an operator must take is an upgrade note: the `upgrade-note`
  label and a `## Upgrade note` section ([`CONTRIBUTING.md`](CONTRIBUTING.md)
  Section 5).

### 6.5 Pull requests

Pull requests are managed by CI wherever a machine can decide the rule:

- The `pr-policy` workflow checks each PR's labels, title, body and added
  comments ([`CONTRIBUTING.md`](CONTRIBUTING.md) Section 5). Making it a
  required check is a branch-protection setting, which the owner makes.
- The labels group the release notes (Section 3) and give the next version
  (Section 6.3).
- The release workflow checks each tag and publishes its release (Section 4.3
  step 4).

### 6.6 Decided and open

- **Artifacts:** the hosts build the images from the checked-out release
  (Section 4.2 item 3). No registry is used. Publishing images per release is
  worth reopening when a Worker runs on a host of its own, or when production
  must not build.
- **Version bumps:** computed from the labels and confirmed by the owner
  (Section 6.3). The tag is pushed by hand (Section 4.3).
- **Version source:** the git tag (Section 4.1).
- **Default ref:** the highest final release tag, not yet built (Section
  6.2).
- **Release automation:** the tag-driven workflow (Section 4.3) and the
  release-notes config (Section 3).
- **Open:** the criteria for `1.0.0`.
