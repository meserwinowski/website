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
    # The worker issues the link only after probing the site through its relay.
    if link=$(curl -q --noproxy '*' -fs --max-time 10 -X POST http://127.0.0.1:18181/open) &&
       [[ "$link" == 'https://website.preview.mattserwinowski.com/' ]]; then
      printf 'Private preview: %s\n' "$link"
    else
      echo 'Private relay unavailable. Check the website preview adapter on the worker.' >&2
      exit 1
    fi
    ;;
  down)
    "${compose[@]}" down --rmi local
    curl --noproxy '*' --fail --silent --max-time 3 -X POST http://127.0.0.1:18181/close || :
    ;;
  *) echo 'Expected up or down' >&2; exit 2 ;;
esac
