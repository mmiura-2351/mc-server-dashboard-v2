#!/usr/bin/env bash
#
# deploy_status.sh: print the revision the running stack was deployed from, for
# `make status`.
#
#   Deployed: v0.1.0 (592494b), post-deploy healthcheck ok
#   Deployed: main at v0.1.0-3-g1a2b3c4 (1a2b3c4), post-deploy healthcheck ok
#   Deployed: unknown (no usable .last-deploy-sha)
#
# It reads the three records scripts/update.sh and scripts/deploy.sh write
# (docs/dev/DEPLOYMENT.md Section 9, "The three deploy records"), never HEAD:
# the checkout moves before the build, and a failed build leaves the stack on
# the stamped revision.
#
# A release deploy records its tag, which names the release even where `git
# describe` names another tag on the same commit. A deploy of main records none,
# and is shown as `main at` the stamped commit's `git describe`, so a stack
# built from main on a tagged commit does not read as that release.
#
# The healthcheck verdict is the one the deploy recorded, not a live check.
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel 2>/dev/null)" || {
	echo "deploy status: not a git checkout." >&2
	exit 1
}
cd "$repo_root"

STAMP_FILE=".last-deploy-sha"
HEALTH_FILE=".last-deploy-health"
VERSION_FILE=".last-deploy-version"

# An absent, empty or unresolvable stamp is "unknown", as in scripts/update.sh.
stamp=""
if [ -f "$STAMP_FILE" ]; then
	stamp="$(tr -d '[:space:]' < "$STAMP_FILE")"
fi
if [ -z "$stamp" ] || ! sha="$(git rev-parse --verify --quiet "${stamp}^{commit}")"; then
	echo "Deployed: unknown (no usable ${STAMP_FILE})"
	exit 0
fi

version=""
if [ -f "$VERSION_FILE" ]; then
	version="$(tr -d '[:space:]' < "$VERSION_FILE")"
fi
if [ -z "$version" ]; then
	version="main at $(git describe --tags --always "$sha")"
fi

health=""
if [ -f "$HEALTH_FILE" ]; then
	health="$(tr -d '[:space:]' < "$HEALTH_FILE")"
fi

echo "Deployed: ${version} (${sha:0:7}), post-deploy healthcheck ${health:-not recorded}"
