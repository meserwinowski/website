#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

# Use the guest engine and a fixed project, independent of any development .env.
unset DOCKER_CONTEXT
export DOCKER_HOST=unix:///var/run/docker.sock COMPOSE_DISABLE_ENV_FILE=1
compose=(docker compose --project-name flow-website-preview --file preview/compose.yaml)
candidate=
writing=

case "${1:-}" in
  up)
    # A manual reopen or a dirty build must never qualify a commit for publication.
    git update-ref -d refs/website/preview
    git update-ref -d refs/website/content-preview
    branch=$(git branch --show-current)
    changes=$(git status --porcelain --untracked-files=all)
    if [[ "$branch" == feat/* && -z "$changes" ]]; then
      candidate=$(git rev-parse HEAD)
    elif [[ "$branch" == main && -z "$changes" ]]; then
      writing=$(git rev-parse HEAD)
    fi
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
    git update-ref -d refs/website/preview
    git update-ref -d refs/website/content-preview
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
if [[ -n "$writing" && "$(git branch --show-current)" == main && "$(git rev-parse HEAD)" == "$writing" ]]; then
  changes=$(git status --porcelain --untracked-files=all)
  if [[ -z "$changes" ]]; then
    receipt=$(curl -q --noproxy '*' -fsS --max-time 5 --max-filesize 512 http://127.0.0.1:18180/_flow-review.txt)
    if [[ "$receipt" == 'Website content review: '* ]]; then
      read -r _ _ _ code base head changed deleted withdrawn build <<< "$receipt"
      git update-ref refs/website/content-preview "$writing"
      printf 'meserwinowski/website-content preview:%s -> main:%s | website:%s | %s changed, %s deleted, %s withdrawn\n' \
        "${head:0:12}" "${base:0:12}" "${code:0:12}" "$changed" "$deleted" "$withdrawn"
    fi
    printf '%s\n' "$receipt"
  fi
elif [[ -n "$candidate" ]]; then
  changes=$(git status --porcelain --untracked-files=all)
  if [[ -z "$changes" && "$(git rev-parse HEAD)" == "$candidate" &&
        "$(git branch --show-current)" == "$branch" ]]; then
    printf 'Previewed commit: %s\n' "$candidate"
    parents=$(git show -s --format=%P "$candidate")
    if [[ "$parents" =~ ^[0-9a-f]{40}$ ]]; then
      git update-ref refs/website/preview "$candidate"
      printf 'Website review: %s %s %s\n' "$parents" "$candidate" "$(git show -s --format=%s "$candidate")"
    fi
  fi
fi
printf 'Private preview: %s\n' "$link"
