---
name: deploy-website
description: Use when the user wants to deploy, ship, publish, or push the personal website live. Prefer GitHub Actions; reserve the direct NAS pipeline for an explicitly requested local fallback.
---

# Deploy Website

## Default: GitHub Actions

Use the private **Deploy Website** workflow for production. A public `main` push requests it after Linux and Windows fixture checks pass. Qualifying private `website-content` pushes use the same publisher. Feature branches and PR checks do not publish. Keep authored exports in the private repo and confirm the requested revision before pushing or dispatching anything.

For a retry or replay of committed inputs, use the private workflow described in `README.md`. Verify the private run and deployment result; a green public build confirms only the handoff. Hosted publication updates `dist/` and leaves nginx configuration and access staging alone. Never automatically fall back to publishing local changes if CI fails.

## Emergency local fallback

Use the steps below only for an explicitly requested direct publish, such as a GitHub outage or nginx configuration change. Confirm the hosted publisher is idle and confirm the `rsync --delete` destination before running the local pipeline. Read `NAS_USER`, `NAS_HOST`, `DEPLOY_TARGET` and `NGINX_DIR` from the git-ignored `deploy.env`. Run from the repo root.

### Pre-flight

1. Confirm the working tree is in a known state: `git status -s`. If there are unexpected uncommitted source changes, surface them and ask whether to proceed.
2. Verify the NAS is reachable before doing any work:
   ```bash
   # Check the existing site owner's SSH access and writable destination.
   . ./deploy.env
   ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10 \
     -o RemoteCommand=none -o RequestTTY=no "$NAS_USER@$NAS_HOST" \
     "rsync --version >/dev/null && test -x /volume1/docker_commands/nas-docker.sh &&
      test -d '$DEPLOY_TARGET' && test -w '$DEPLOY_TARGET' &&
      test -O '$DEPLOY_TARGET' && test -G '$DEPLOY_TARGET'"
   ```
   If this fails, stop and report the failure. The configured SSH user and primary group must match the site directory.

### Pipeline

3. **Deploy** after reviewing the target and confirming any uncertain `--delete` scope:
   ```bash
   npm run deploy
   ```
   Both local scripts preflight noninteractive access, export vault content to the private
   checkout, assemble ignored production inputs, refuse demo inputs, and run `npm test`
   (build + Vitest), upload to a private temporary directory as `NAS_USER`, then use
   `rsync --delete --no-owner --no-group` as that account on the NAS to mirror `dist/`
   to `DEPLOY_TARGET`. Staging is cleaned up after success or failure.
   Build/test failures stop before publishing. Do not use root rsync server mode:
   DSM rejects it because the root account is disabled.
   Do not separately sync/build/test first unless diagnosing a failure.
   Report which `projects/` and `pages/` files were pulled. The vault is configured via
   `VAULT_SUBPATH` in `deploy.env`.
   - The `--delete` flag removes remote files not present locally. This is expected, but if anything in the pre-flight looked off, confirm with the user before this step.

### Post-deploy

4. Verify the live site responds (ask the user for the URL if unknown), e.g. `curl -sS -L --fail --max-time 20 -o /dev/null -w '%{http_code}\n' https://<site>`. Inspect any nginx warnings: config/reload remains best-effort even when the site files published successfully.
5. Report that local publication bypasses the hosted release records. Reconcile the intended code and content revisions before resuming hosted releases.

## Notes

- Local deployment uses the existing owner account. Only dispatcher calls to validate and reload nginx use `sudo -n`. Never install keys or change sudoers. Retain strict SSH host-key verification.
- This repo ships only `dist/` + `nginx/default.conf`; both scripts validate/reload nginx through the installed `/volume1/docker_commands/nas-docker.sh` over SSH, never the syncing local `nasctl` launcher. Config transfer uses `--inplace` to preserve the bind-mounted file's inode.
- The `webserver` container is DSM-owned. Image upgrades, recreation and mount changes must go through Synology Container Manager; do not run Docker/Compose recreation here.
- Tailwind is wired through `@tailwindcss/vite` (v4). Do not add `@astrojs/tailwind`.
