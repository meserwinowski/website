# Access gateway

This component validates the registry for opt-in, whole-host access and
provides shared-password sign-in, sign-out and private session verification.
It includes opt-in nginx configuration examples, but does not apply them or
enroll Cloudflare users. Astro and its publisher do not use it.

## Local checks

Requires Python 3.11+ with SQLite 3.37+. Run the tests in an isolated Python
environment with the dependencies in `requirements.txt`:

```sh
cd access-gateway
python3 -m access_gateway validate-registry registry.example.json
uv run --no-project --with-requirements requirements.txt python -m unittest discover -s tests
```

For the nginx integration test, put an `auth_request`-enabled nginx on `PATH`
or pass its absolute path as `NGINX_BIN`. The test uses loopback only and shuts
down its own nginx and gateway processes.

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
initializes or migrates the database for shared-session revocation and login
rate limits. Re-running it preserves existing state. It refuses to open
databases with an unknown schema or unsafe file permissions. The gateway does
not recreate missing state at runtime. If the database is lost or restored from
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
up state. Backups contain revocation and rate-limit state, not the registry or
secret files; retain those separately in private storage. When restoring state,
follow the signing-key rotation requirement above.
