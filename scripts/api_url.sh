#!/usr/bin/env bash
#
# api_url.sh: print the URL at which this host reaches the API that `docker
# compose`, run from the current directory, publishes -- for example
# http://127.0.0.1:8000. scripts/update.sh, scripts/deploy.sh and `make status`
# poll its /api/healthz.
#
# The address is read back from the running api container (`docker compose
# port`), not from .env. The API may be published on one host address rather
# than loopback (DEPLOYMENT.md Section 8, issue #4794), and Compose resolves the
# variables in ways a grep of .env does not: a shell export wins over .env, the
# last of duplicate lines wins, and quotes and inline comments are stripped
# (issue #4933). A publish on every address is reached on loopback.
#
# Exits non-zero when the api container publishes no port, as when it is not
# running.
set -euo pipefail

# The container side of compose.yaml's api mapping. Compose resolves it from a
# stub, as in scripts/compose_project.sh, so the variable reads as Compose reads
# it, and the render needs no daemon.
target="$({ sed -n '/^name:/p' compose.yaml; echo 'services: {}'; } |
	docker compose -f - config --environment |
	sed -n 's/^MCD_API_SERVER__HTTP_PORT=//p')"

# `<ip>:<port>`; an IPv6 address comes unbracketed, as in `:::8000`.
published="$(sg docker -c "docker compose port api ${target:-8000}")"
host="${published%:*}"
case "$host" in
	0.0.0.0) host=127.0.0.1 ;;
	::) host='[::1]' ;;
	*:*) host="[${host}]" ;;
esac
echo "http://${host}:${published##*:}"
