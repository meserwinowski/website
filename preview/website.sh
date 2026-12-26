#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

# Use the guest engine and a fixed project, independent of any development .env.
unset DOCKER_CONTEXT
export DOCKER_HOST=unix:///var/run/docker.sock COMPOSE_DISABLE_ENV_FILE=1
compose=(docker compose --project-name flow-website-preview --file preview/compose.yaml)

case "${1:-}" in
  up)
    node preview/build.mjs
    curl --noproxy '*' --fail --silent --show-error --max-time 5 -o /dev/null http://127.0.0.1:18180/
    echo 'Website built with repository content: http://127.0.0.1:18180/'
    ;;
  reopen)
    if ! ports=$(docker ps --filter label=com.docker.compose.project=flow-website-preview \
        --filter label=com.docker.compose.service=site --filter status=running \
        --filter health=healthy --format '{{.Ports}}') ||
       [[ "$ports" != '127.0.0.1:18180->8080/tcp' ]]; then
      echo 'No healthy website preview on the expected port. Run /preview to build one.' >&2
      exit 1
    fi
    ;;
  down)
    "${compose[@]}" down --rmi local
    curl --noproxy '*' --fail --silent --max-time 3 -X POST http://127.0.0.1:18181/close || :
    exit 0
    ;;
  *) echo 'Expected up, reopen or down' >&2; exit 2 ;;
esac

# The worker probes the site through the current editor relay before returning a link.
if ! link=$(curl -q --noproxy '*' -fs --max-time 10 -X POST http://127.0.0.1:18181/open) ||
   [[ "$link" != 'https://website.preview.mattserwinowski.com/' ]]; then
  echo 'Private relay unavailable. Check the website preview adapter on the worker.' >&2
  exit 1
fi
printf 'Private preview: %s\n' "$link"
