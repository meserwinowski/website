# Access gateway

This component validates the registry for opt-in, whole-host access and
provides shared-password sign-in, sign-out and private session verification.
It also enrolls invited emails in dedicated Cloudflare Access reusable policies.
It includes opt-in nginx configuration examples, but does not apply them.
Astro and its publisher do not use it.

## Local checks

Requires Python 3.11+ with SQLite 3.37+. Run the tests in an isolated Python
environment with the dependencies in `requirements.txt`:

```sh
cd access-gateway
python3 -m access_gateway validate-registry registry.example.json
python3 -m unittest discover -s tests -v
```

For the nginx integration test, put an `auth_request`-enabled nginx on `PATH`
or pass its absolute path as `NGINX_BIN`. The test uses loopback only and shuts
down its own nginx and gateway processes.

Optional real-browser invite tests need an installed Chromium (`CHROMIUM_BIN`)
and `openssl`, not a Python browser driver or npm packages. They use local HTTPS
fixtures for the join/app/PIN hosts and reproduce the old CSP failure as a
negative control. They are explicitly skipped when Chromium is unavailable.

`registry.example.json` contains synthetic values only. Keep the real registry,
secret material and state outside the public checkout, build output and private
content export. Each app has an exact lowercase DNS hostname and optional
explicit aliases, all unique even across disabled apps. Apps default to disabled.
For shared-password apps, set `"session_days": 2` (or any whole number from
1 to 7) in the app entry, next to `enabled`. The default and hard maximum are
seven days. Verification and page visits never extend the original expiry.
Cloudflare session settings are unchanged. Setting `enabled` does not publish
or protect a hostname; origin enforcement must be in place before activation.

`upstream_ref` and the `*_ref` fields are lowercase identifiers, not URLs,
paths, hashes, keys, or credentials. Each shared-password app needs its own
session key reference. Each Cloudflare app needs its own Access application and
enrollment policy; the validator checks for reuse but does not contact Cloudflare.

## Shared-password nginx wiring

Use `nginx/protected-host.example.conf` as a starting point for private operator
configuration. Include `password-http.conf` once per nginx `http` context and
`password-server.conf` in each explicitly selected server block. Use one exact
`server_name` per block (including for aliases), a default server that rejects
unknown hosts on this listener, and one named `$access_app_backend` per block.
The gateway upstream must be named `access_gateway`. Keep these required includes
and private upstream definitions outside the website publisher's config.

The sample uses a loopback listener behind a trusted HTTPS ingress. Only that
ingress should be able to reach the listener in production; preserve the
validated hostname and bypass CDN caching for the protected host. Keep both
upstream ports private. Configure nginx's real-IP handling only for known ingress
peers if needed, so `$remote_addr` is the verified client address.

Run the gateway with a production WSGI server such as Waitress, with the
explicit private address the nginx upstream uses. With dependencies installed,
run from the `access-gateway` directory:

```sh
ACCESS_REGISTRY=/path/to/private/registry.json \
ACCESS_SECRETS_DIR=/path/to/private/secrets \
ACCESS_STATE_DB=/path/to/private/state.sqlite3 \
ACCESS_TRUSTED_PROXIES=127.0.0.1 \
waitress-serve --listen=127.0.0.1:8081 --call access_gateway.wsgi:from_env
```

`ACCESS_TRUSTED_PROXIES` is a space-separated list of exact nginx peer IPs.
The gateway trusts the socket peer, not `X-Forwarded-For`. Do not publish the
gateway port or enable WSGI proxy-header overrides that replace that peer.

- Reserve `/login` for the gateway on each protected HTTPS host.
  Protect every other app route with an internal `GET /_access/verify`
  subrequest carrying the browser cookie but no body. Do not expose verification
  directly or cache its response. A `204` allows; a `401` means no valid session.
  The example redirects document GETs to login with a safely encoded return
  path, except `/api` and `/api/` routes. Other unauthenticated requests get
  `401`. Clients without browser fetch metadata can visit `/login`
  directly. Unexpected gateway failures deny access with an error.
- The snippets set trusted gateway headers and disable shared caching on the
  protected host. They send no browser cookies to the app backend by default.
  If an app needs its own cookies, explicitly allowlist those names in its
  private config; never forward the gateway session or CSRF cookie or log it.
- A login accepts at most five attempts per app and client in a fixed minute.
  Sessions are scoped to an exact hostname, so aliases sign in separately.
  To sign out, submit a same-origin HTML form to `/login` with `method="post"`
  and `intent=sign-out`. The gateway requires the exact HTTPS `Origin`, clears
  the browser cookie and redirects to sign-in. It does not revoke a copied
  session. Use `Referrer-Policy: strict-origin` on the form's page so browsers
  retain the HTTPS origin on the POST. `/logout` is not a gateway route.

Build the standalone branded sign-in page from the repository root with
`npm run build:login` (using the existing npm dependencies). It writes only
`login/index.html` and `login-assets/*` to `access-gateway/login-ui/dist/`, reusing
the site's header, footer and stylesheet and bundling Inter and JetBrains Mono
with their OFL licenses locally. CSS, scripts, fonts and the favicon are external
same-origin assets, not inline or third-party requests. The public Astro build
does not include this output. `npm run build:staging` still builds the separate
signed-in fixture and the same login page to `access-gateway/staging/dist/`.

To opt in, mount the build output read-only and set `ACCESS_LOGIN_PAGE` to its
`login/index.html`. Restart/reload gateway workers after changing the template.
The gateway inserts the real password form and the exact validated primary or
alias hostname server-side. Custom templates must have exactly one
`<template id="access-password-form"></template>`; optional
`<template id="access-hostname"></template>` slots are all replaced with escaped
hostname text. Templates without hostname slots remain supported.

In each opted-in protected nginx server block, set `$access_login_assets_root`
to the mounted **dist directory** (not its `login-assets` child) and include
`nginx/login-assets.conf`, as shown commented in `protected-host.example.conf`.
Only `/login-assets/` is anonymous, with GET/HEAD only, no directory listing,
`no-cache`, `nosniff`, and `strict-origin` headers. Never add an anonymous location
for `/login/` or serve the raw `login/index.html`: `/login` itself must proxy to
the gateway. Keep only presentation assets in `login-assets`, without symlinks
or application files, and keep registry, secrets and state outside the build.

Before rollout, run `nginx -t` against the exact host configuration and verify
denials and redirects over staging HTTPS. Do not activate DNS or live routing
until an authenticated request works and the backend is unreachable directly.
Roll back to an earlier protected config or disable the host, never to an
unguarded app route.

Store referenced secrets as private, owner-owned `0600` files, one per reference.
Use the owner CLI below to generate the scrypt password hash and distinct session
signing key. Keep passwords out of shell arguments, logs and registry files.

## Shared-password owner CLI

Run these commands from `access-gateway/` as the owner of the private secret and
state files. `APP_ID` must exist in the specified registry and use
`shared-password` authentication; disabled apps can be provisioned before rollout.
The commands do not change the registry or enable apps.

```sh
python3 -m access_gateway set-password \
  --registry /path/to/private/registry.json \
  --secrets-dir /path/to/private/secrets family-game

python3 -m access_gateway rotate-key \
  --registry /path/to/private/registry.json \
  --secrets-dir /path/to/private/secrets family-game

python3 -m access_gateway revoke-sessions \
  --registry /path/to/private/registry.json \
  --state /path/to/private/state.sqlite3 family-game
```

- `set-password` prompts twice with input hidden. For automation, add
  `--password-stdin` and supply one line through a private pipe or redirected
  input, never a password argument or a shell command containing the password.
  Only the first line is read; its terminating newline is removed, but spaces
  are preserved. Empty passwords and passwords over 1024 UTF-8 bytes are rejected.
  The command stores a Werkzeug `scrypt:32768:8:1` hash, never plaintext.
- `rotate-key` generates a fresh `secrets.token_urlsafe(32)` signing key, checking
  against existing keys for all shared-password apps, including disabled apps.
  Provision each app's key before starting the gateway.
- Both secret commands require an existing, current-user-owned `0700` secrets
  directory that is not a symlink. They refuse linked or unsafe existing target
  files and atomically replace the referenced secret using a synced `0600`
  temporary file. Neither passwords, hashes nor signing keys are printed.
  **Restart/reload all running gateway workers after `set-password` or
  `rotate-key`**: workers hold these secrets in memory. A password change alone
  does not revoke already-issued sessions. Key rotation invalidates old signed
  sessions once workers reload the key.
- `revoke-sessions` increments the app's session version transactionally. The
  first revocation sets it to **2**, invalidating sessions issued with the
  implicit initial version of 1. It prints the new version and takes effect
  **immediately, without a gateway restart**, on the next verification. Other
  apps' sessions are unaffected, and users can sign in again.

## Local state

Run `python3 -m access_gateway init-state /path/to/private/state.sqlite3` only
with an existing owner-only directory (mode `0700`). This explicitly
initializes or migrates schema v4 for shared-session revocation, invitations,
enrollments, rate limits and durable policy write intent. **Stop v3 workers,
run this migration, then start upgraded workers.** Re-running it preserves existing
state. It refuses to open databases with an unknown schema or unsafe file
permissions. The gateway does not recreate missing state at runtime. If it is lost or restored from
an older snapshot, rotate the shared-session signing keys before resuming
traffic so previously revoked sessions cannot become valid again.

Back up initialized state while the gateway is live using SQLite's online backup
API (rather than copying the database file, which may omit active WAL data):

```sh
python3 -m access_gateway backup-state \
  --state /path/to/private/state.sqlite3 \
  --output /path/to/private/backups/state-2026-12-18.sqlite3
```

The source must pass the same private directory, private file and schema-version
checks used at runtime. The output's parent must already exist, be owned by the
current user, have mode `0700`, and not be a symlink. The command creates a new
`0600` backup exclusively; it refuses any existing output, including dangling
symlinks, and never overwrites a previous backup. No restart is required to back
up state. Backups contain session, invitation, enrollment, policy-write-journal
and rate-limit state, not the registry or secret files; retain those separately
in private storage.
When restoring state, follow the signing-key rotation requirement above.

## Cloudflare invite enrollment

Run the separate public join app on its own HTTPS hostname, **not** on a
Cloudflare-protected app host. The private WSGI listener still accepts only
trusted ingress socket peers. Configure that ingress to replace `X-Access-Host`
with the exact join hostname and `X-Access-Client-IP` with the verified client IP;
strip incoming copies and do not trust browser-supplied forwarding headers.
Expose only `/join`, disable caching, and never log form bodies or invite codes.

```sh
ACCESS_REGISTRY=/path/to/private/registry.json \
ACCESS_SECRETS_DIR=/path/to/private/secrets \
ACCESS_STATE_DB=/path/to/private/state.sqlite3 \
ACCESS_TRUSTED_PROXIES=127.0.0.1 \
ACCESS_JOIN_HOST=join.example.test \
waitress-serve --listen=127.0.0.1:8082 --call access_gateway.wsgi:invite_from_env
```

Provision each enabled `cloudflare-invite` app with its own Access application
and **GA reusable** allow policy, attached only to that application. The client
uses `/accounts/{account_id}/access/apps/{application_id}` and
`/accounts/{account_id}/access/policies/{policy_id}` (GET/PUT), **not** the legacy
application-scoped policy endpoints. Cloudflare requires at least one Include
rule. Provision an initially empty enrollment policy with this exact deny-all
shape (plus its name, `decision: "allow"` and session settings):

```json
{
  "include": [{"email": {"email": "access-gateway-empty@enrollment.invalid"}}],
  "exclude": [{"email": {"email": "access-gateway-empty@enrollment.invalid"}}],
  "require": []
}
```

The sentinel is both included **and excluded**, so even an IdP asserting that
identity cannot grant access. It cannot be enrolled through `/join`. The first
real member replaces this shape with email-only Includes and empty Exclude/Require;
removing the last member restores it. No PUT sends an empty Include list. This
exact shape is the only permitted nonempty Exclude exception; unrelated rules
still fail closed. Configure Cloudflare's session duration separately (seven
days). Store the per-app, minimally scoped Access policy read/write API token
at `ACCESS_SECRETS_DIR / api_token_ref` as a current-user-owned `0600` regular
file without symlinks or hardlinks. Tokens are read at
sync time, not stored in SQLite. No new Python dependencies are required.

Initialize/migrate state before starting workers. Owner-side Python helpers
(run from `access-gateway/`) issue reusable, app-scoped invitations:

```python
from pathlib import Path
from time import time
from access_gateway.state import create_invite, revoke_invite, block_member

state = Path("/path/to/private/state.sqlite3")
now = int(time())
invite_id, code = create_invite(state, "family-gallery", expires_at=now + 86400, now=now)
# Deliver code privately, out of band. Only its SHA-256 digest is stored.
# revoke_invite(state, "family-gallery", invite_id, now=int(time()))
# block_member(state, "family-gallery", "member@example.test", now=int(time()))
```

Visitors manually enter the app ID, email and code at `https://join.example.test/join`.
Query-string emails/codes are ignored. Successful enrollment returns a `200`
completion document with a zero-delay meta refresh and fallback link, both only
to the app's primary `https://hostname/`. This starts a new GET navigation, not a
form HTTP redirect: Chromium otherwise applies `form-action 'self'` to the
entire redirect chain and blocks Cloudflare's external sign-in/PIN screen.
The CSP remains restricted, without wildcard form destinations or scripts.
Cloudflare still authenticates the email. Already-applied redemptions do not
call Cloudflare again. The form uses strict-origin/CSRF checks, nonce-restricted
styles, no-store responses, and fixed
minute limits of five attempts per app/IP and ten per IP across all app IDs.
All invalid enrollment cases receive the same generic `403`.

Invitation expiry/revocation prevents future redemptions but does not remove
existing members. `block_member` permanently prevents reusable-invite re-enrollment;
for an applied member it queues removal. Apply queued changes with
`access_gateway.cloudflare.sync_policy(app, secrets_dir, state)` (where `app`
comes from `load_registry(registry_path).apps[app_id]`), or on the next new/pending
enrollment sync. Blocking alone does not call Cloudflare or revoke its existing
sessions; manage active Cloudflare sessions separately when immediate revocation
is needed.

All workers/writers must share the same private state directory and database.
Per-app thread locks and persistent `flock` files serialize policy GET/PUT and
member blocking; do not delete lock files while workers run. Unexpected remote
emails, non-email rules, unmanaged exclusions/requirements, shared policies or
an unattached policy fail closed with generic `503`, without overwriting remote policy data.
Do not manually edit a managed policy or run a second independent policy writer.

Application GET must explicitly confirm attachment (an absent `policies` field
is not proof), and the reusable policy must identify the requested resource with
`app_count == 1`. After PUT, both its response and a fresh policy GET must match
the intended rules and safe metadata; application attachment is checked again.
Only then are enrollments acknowledged in SQLite.

Every PUT first commits a write-intent journal containing the exact resource
target and before/after policy snapshots, without the API token. If the response
or local acknowledgement is interrupted, the next sync verifies the attachment
and reads the remote policy. An exact journaled **after** snapshot acknowledges
the accepted write without repeating it; an exact **before** snapshot retires the
unapplied attempt and recomputes changes from current enrollments. Acknowledging
members and retiring intent are one SQLite transaction. New pending members and
intervening blocks are retained, and stale grants are never blindly replayed.

Any other remote state, changed target or unjournaled mismatch still fails closed
as drift, even if a manually added email happens to be pending locally. Pre-v4
interrupted writes had no journal and still require private investigation;
never bypass drift checks or reset the database to clear an error.
Restoring an older backup also requires reviewing Cloudflare policy drift.

`ACCESS_CLOUDFLARE_API_BASE` optionally overrides the default
`https://api.cloudflare.com/client/v4` for tests; HTTPS is mandatory except for
exact `127.0.0.1`/`localhost` HTTP endpoints. Tests use a real loopback
`ThreadingHTTPServer`; they do not contact Cloudflare.
