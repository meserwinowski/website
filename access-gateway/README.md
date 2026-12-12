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

The staging-only Astro fixture and sign-in page reuse the site's header, footer and stylesheet.
It bundles Inter and JetBrains Mono locally so staging makes no font requests
to third parties.
From the repository root with the usual site inputs assembled, build it with
`npm run build:staging`. It writes only to `access-gateway/staging/dist/`;
the public Astro build never includes it. To opt in to the branded sign-in page,
set `ACCESS_LOGIN_PAGE` to the built `login/index.html` on a trusted read-only
mount. The gateway inserts the password form server-side and never serves the
unrendered template. Permit anonymous access only to the fixture's presentation
assets under `/login-assets/`; don't put application files in that directory.

Before rollout, run `nginx -t` against the exact host configuration and verify
denials and redirects over staging HTTPS. Do not activate DNS or live routing
until an authenticated request works and the backend is unreachable directly.
Roll back to an earlier protected config or disable the host, never to an
unguarded app route.

Store referenced secrets as private, owner-owned `0600` files, one per reference.
Generate the password hash with Werkzeug's `generate_password_hash` using
`method="scrypt:32768:8:1"` and the default salt length, and generate each app's
distinct signing key with `secrets.token_urlsafe(32)`. Keep passwords out of shell
arguments, logs and registry files.

## Local state

Run `python3 -m access_gateway init-state /path/to/private/state.sqlite3` only
with an existing owner-only directory (mode `0700`). This explicitly
initializes or migrates the database for shared-session revocation and login
rate limits. Re-running it preserves existing state. It refuses to open
databases with an unknown schema or unsafe file permissions. The gateway does
not recreate missing state at runtime. If the database is lost or restored from
an older snapshot, rotate the shared-session signing keys before resuming
traffic so previously revoked sessions cannot become valid again.
