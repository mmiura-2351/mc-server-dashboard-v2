#!/usr/bin/env bash
#
# compose_project.sh: print the compose project that `docker compose`, run from
# the current directory, resolves: COMPOSE_PROJECT_NAME from the environment or
# .env, else the `name:` key in compose.yaml.
#
# compose.yaml names the images it builds `<project>-api:dev`,
# `<project>-worker:dev` and `<project>-relay:dev` (issue #3297), and
# `docker compose up` runs whatever those names hold. scripts/deploy.sh,
# scripts/update.sh and `make build` build them with plain `docker build`, so
# they tag them from this. `config` only renders: it starts nothing and needs no
# daemon.
#
# Compose renders a stub that holds only compose.yaml's `name:` line, not
# compose.yaml itself: that render also checks the required variables, so
# `make build` in a checkout without .env failed (issue #4649). The stub
# resolves the name with the same precedence.
set -euo pipefail

project="$({ sed -n '/^name:/p' compose.yaml; echo 'services: {}'; } |
	docker compose -f - config --environment |
	sed -n 's/^COMPOSE_PROJECT_NAME=//p')"
# compose.yaml's own fallback, for a Compose that does not set the variable
# from the `name:` key.
echo "${project:-mcsd}"
