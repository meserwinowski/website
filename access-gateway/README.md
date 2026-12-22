# Access gateway

This component validates the registry for opt-in hosts and path prefixes and
provides shared-password sign-in, sign-out and private session verification.
It also includes separate opt-in cloudflared/nginx examples for native Cloudflare
Access, without a Python login or enrollment service. No example is applied
automatically. Astro and its publisher do not use this component.

## Local checks

Requires Python 3.11+ with SQLite 3.37+. Run the tests in an isolated Python
environment with the dependencies in `requirements.txt`:

```sh
cd access-gateway
python3 -S -B -m access_gateway validate-registry registry.example.json
python3 -S -B -m access_gateway validate-registry routes.example.json
python3 -B -m unittest discover -s tests -v
```

For full integration coverage, put an `auth_request`-enabled nginx and cloudflared
on `PATH` or set `NGINX_BIN` and `CLOUDFLARED_BIN` to the executables. The tests
use loopback and temporary Unix sockets, shut down their own processes and run
cloudflared's configuration checks offline.

`registry.example.json` contains synthetic values only. Keep the real registry,
secret material and state outside the public checkout, build output and private
content export. Each app has an exact lowercase DNS hostname and optional
explicit aliases. Each host/path pair is unique even across disabled apps.
Apps default to disabled.
For shared-password apps, set `"session_days": 2` (or any whole number from
1 to 7) in the app entry, next to `enabled`. The default and hard maximum are
seven days. Verification and page visits never extend the original expiry.
Cloudflare session settings are unchanged. Setting `enabled` does not publish
or protect a hostname; origin enforcement must be in place before activation.

`upstream_ref` and the `*_ref` fields are lowercase identifiers, not URLs,
paths, hashes, keys, or credentials. Each shared-password app needs its own
session key reference. Each parked `cloudflare-invite` registry entry reserves
its own Access application and enrollment policy; the validator checks for reuse
but does not contact Cloudflare.

The **disabled `cloudflare-invite` registry example is the parked invite-enrollment
design**, not the native mode below. Leave it disabled. Native cloudflared/nginx
does not read the registry or use its `api_token_ref`, application ID or policy ID.
Its app AUD is configured separately in cloudflared. Do not mix the two designs.

## Choosing access by network and path

`routes.example.json` pairs with `nginx/protected-host.example.conf`,
`nginx/cloudflare-password.example.conf` and `cloudflared/routes.example.yml`.
All entries start disabled. The following table shows the intended policy
after provisioning and enabling the examples:

| Host and path | Tailscale | Internet, including home Wi-Fi without Tailscale |
| --- | --- | --- |
| `game.example.test/` | Shared password | Cloudflare Access, then shared password (`both`) |
| `/admin` and descendants | Separate admin password | Blocked |
| `/members` and descendants | Separate members password | Cloudflare Access only, using the members audience |

The staging pilot uses the first row for the whole test host. The child paths
are examples only. The public portfolio uses none of these listeners.

1. **Select the network at ingress.** Restrict the private HTTPS proxy to
   Tailscale sources. Set `$access_channel tailscale` there. For split DNS,
   give only Tailscale DNS clients the private A record and return NODATA for
   AAAA, HTTPS and SVCB. On Pi-hole, scope both exact-host rules to a separate
   client group and keep its clients in Default for normal filtering. Remove
   global local records for this host. Ordinary LAN and public clients should
   resolve Cloudflare. DNS selects a destination; the proxy enforces access.
2. **Bind the public listener to the Access application.** Use an exact hostname,
   named-email Allow policy, one-time PIN and cache bypass. Cover the login,
   assets and all app requests. Configure cloudflared to require the matching
   team and single app AUD before using that profile's private socket. Assign
   `$access_channel cloudflare:<profile>` only on that socket. Keep the socket
   permissions described below. Only this listener uses `CF-Connecting-IP`.
   Never select a profile from browser headers.
3. **Match the routing layers.** Put more specific tunnel rules before the host
   default. A distinct Access application needs a matching path in the dashboard,
   its own AUD, socket and nginx server block. An app's `cloudflare_profile` is a
   local label for that binding. The registry does not configure Cloudflare.
   A missing or mismatched channel denies access. `internet: password` requires
   a separate trusted listener set to `internet`; neither example exposes one.
   `tailscale` accepts `password` or `blocked`.
4. **Provision each password separately.** Use one app ID, password hash and
   signing key per route. Reload the gateway after registry changes. The longest
   complete segment prefix wins; a disabled child denies access. Routes on one
   host must share their upstream and full set of aliases. Use literal,
   case-sensitive ASCII paths with letters, digits, `_`, `-` and non-leading
   dots. Encoded or ambiguous paths are rejected; query strings do not select
   the route. Reserve `login`, `_access`, `login-assets` and `cdn-cgi`.

Sign in or out at the route's own endpoint, e.g. `/admin/login`. Host-only
cookies use `Path=/` as required by `__Host-`; child routes use separate cookie
names and signing scopes. A valid password session can follow the browser
between networks. Cloudflare still requires its own session on the public
listener. Local sign-out clears only that route's password session.

To check the split, use a fresh browser session on each network. Navigate
directly to the original hostname after switching, rather than refreshing a
Cloudflare login URL. Check the browser's DNS provider and cached connections
if it still uses the previous route. Direct LAN access to the private listener
must stay denied. Use the shared-password staging build on both listeners for
`both`; the Cloudflare-only staging build below has no local sign-out form.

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

For network-isolated Waitress, use `ACCESS_TRUSTED_PROXIES=unix` alone,
`--unix-socket=/run/password-auth/gateway.sock --unix-socket-perms=660`
instead of `--listen`, and `server unix:/run/password-auth/gateway.sock;`
in the `access_gateway` upstream. Waitress identifies Unix peers as `localhost`.
Restrict the parent to the gateway owner and a dedicated nginx group (`0710`).
Mount it read-only in the two nginx containers and keep it separate from
cloudflared's socket. The connector must never mount the gateway socket.

- Reserve `/login` and each route's `<prefix>/login` for the gateway.
  Protect every other app route with an internal `GET /_access/verify`
  subrequest carrying the browser cookie but no body. Do not expose verification
  directly or cache its response. A `204` allows; a `401` means no valid session.
  The example redirects document GETs to login with a safely encoded return
  path, except for paths with an `api` segment. Other unauthenticated requests get
  `401`. Clients without browser fetch metadata can visit `/login`
  directly. Unexpected gateway failures deny access with an error.
- The snippets set trusted gateway headers and disable shared caching on the
  protected host. The app receives an allowlist of request headers that excludes
  cookies, authorization and Access identity headers. nginx also drops the app's
  `Set-Cookie` responses. Apps needing their own cookies require explicit rules
  in both directions. Keep gateway and Cloudflare credentials out of the app and logs.
- A login accepts at most five attempts per app and client in a fixed minute.
  Sessions are scoped to an exact hostname, so aliases sign in separately.
  To sign out, submit a same-origin HTML form to the route's login URL with `method="post"`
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

## Native Cloudflare Access: synthetic gallery (Slice 4)

**Standalone Access-only example.** This synthetic configuration serves one
whole-host app, `gallery.example.test`. For the staged combination of Cloudflare
Access and a local password, use [network and path routing](#choosing-access-by-network-and-path).

```text
Browser -> Cloudflare Access (named email Allow policy, one-time PIN, sessions)
        -> cloudflared (native Access JWT validation: correct team + app AUD)
        -> /run/gallery-ingress/nginx.sock (restricted Unix socket)
        -> private nginx -> 127.0.0.1:8094 (synthetic private app)
```

The owner maintains named emails in the **Cloudflare dashboard**. This mode needs
no Python gateway process or registry, local password, `/login` or `/join` service,
SQLite database, policy-write API token, custom JWT verifier or second login.
App routes with those names, if any, are ordinary protected backend routes; the
native example adds no local login endpoints. Shared-password wiring above is
unchanged and is not included in this standalone native instance.

For a matching signed-in staging page, run `npm run build:staging:cloudflare`
from the repository root. Serve only `access-gateway/staging/cloudflare/dist/`
from the private backend. The page shares the password fixture's Astro layout
but omits the password login and sign-out form. Keep `/login-assets/` behind
Access along with `/`; do not include the password site's anonymous asset rule.

### Operator plan (only enact in a separately approved pilot)

Keep the checked-in examples synthetic. In private pilot copies, replace
`gallery.example.test` with the **same real pilot hostname everywhere**: the
Cloudflare Access application's exact hostname, the Tunnel ingress `hostname`,
nginx's `server_name`, both `$http_host`/`$host` checks, and the fixed upstream
`Host` and `X-Forwarded-Host` headers. Update any pilot validation URLs to match.
Do not publish while any of those values still disagree; the examples below
continue to use `gallery.example.test` intentionally.

1. **Before publishing any route**, create a self-hosted public Access application
   for exactly `gallery.example.test`, covering **every path**, including assets,
   APIs and WebSocket handshakes. Add an explicit **Allow** policy naming the
   approved individual email addresses. Enable **one-time PIN** as a login method.
   Do not add Everyone, broad email-domain rules or bypass policies. Review other
   Access applications/policies for overlapping host/path exceptions.
2. Set the **application session duration to seven days (`168h`)**. Review global
   SSO, identity-provider and policy session settings/overrides rather than
   assuming the application setting alone controls every session lifetime.
3. Use a **locally managed** named tunnel. Copy
   `cloudflared/gallery.example.yml` into private operator configuration and
   replace its synthetic tunnel UUID, external credentials-file path, team name
   and single app audience tag with pilot values. Configure **Protect with Access**
   using per-rule `originRequest.access.required: true`, the correct `teamName`
   and `audTag: [the_app_AUD]`. The AUD comes from that Access application, not a
   policy ID, tunnel UUID or the parked registry entry. Never disable this check
   just because the edge Access policy exists. There is one exact-host ingress
   to `unix:/run/gallery-ingress/nginx.sock`, no path filter, and a final
   `http_status:404` catch-all. Do not add another route to the socket/backend.
4. Include `nginx/gallery-native-access.example.conf` **inside `http { ... }` in
   a dedicated private nginx configuration/instance**, not the public-site or
   shared-password instance. It has only the Unix listener and a fixed loopback
   backend. Unknown or absent hosts are denied before upstream contact; the
   accepted HTTP Host spelling is exactly lowercase `gallery.example.test`
   (without a port or trailing dot). No gateway, `auth_request`, static root,
   fallback location or public-site includes are used. Upstream failures remain
   private errors, not a fallback to unguarded content.
5. **Bypass shared caches** for the whole host at Cloudflare and any other proxy.
   nginx disables its cache/store and internal `X-Accel-Redirect` handling. It
   replaces upstream cache directives with one `Cache-Control: private, no-store`,
   including errors and redirects. Do not make an anonymous asset exception.
6. Keep the tunnel credentials file owner-only (`0600`), readable only by the
   connector account, **outside Git, build output and app/public mounts**. The
   example contains a path only, never credentials. Keep private operational
   config and logs private; do not enable logging of cookies, tokens or identity
   headers. No policy-write credential is used by this architecture.

### The socket and backend are part of the security boundary

cloudflared validates Access **before proxying**. nginx does not treat the presence
of `Cf-Access-Jwt-Assertion`, an email header or any other header as proof of
authorization. A process that can connect directly to the socket can bypass
cloudflared; protecting only the edge or only inspecting a header is insufficient.

Use dedicated nginx and cloudflared service accounts and a dedicated
`gallery-ingress` group containing **only those two accounts** (trusted root/admin
access remains privileged). For example, make `/run/gallery-ingress` owned by the
dedicated nginx account and that group, mode **`0710`**: nginx can create the
socket; cloudflared can traverse the directory but cannot replace its contents;
other accounts cannot traverse it. Set/verify the socket owner/group and mode
**`0660`** in controlled startup, and check them after recreation/reload. nginx
may initially create a `0666` socket, so the restricted parent is mandatory;
do not rely on umask alone. Do not share these accounts/groups or mount the socket
directory into untrusted apps, DSM services or other containers.

The backend must be unreachable by public/LAN clients, alternate DSM reverse
proxies, published container ports or public static/content routes. The example's
`127.0.0.1:8094` is illustrative: loopback alone does not isolate it from other
local processes. Where local workloads are untrusted, use dedicated network
isolation/firewalling so only this private nginx can reach the app. No alternative
hostname, tunnel rule, DSM route or direct-origin listener may expose it without
equivalent protection.

The request-header **allowlist** deliberately drops all cookies (including
`CF_Authorization`), Authorization, Access JWTs, identity headers, client IP and
incoming forwarding headers. Only fixed Host/HTTPS forwarding values are supplied;
no end-user identity/IP is asserted from a Unix peer. Normal content, conditional
asset requests and WebSocket negotiation headers are retained. All upstream
`Set-Cookie` headers are dropped too. Apps needing their own cookies/custom API
headers require a separate allowlist review; never forward Access credentials.

### Offline validation

Run from `access-gateway/`, with existing Python test dependencies and nginx
installed (or set `NGINX_BIN` to an existing executable):

```sh
python3 -S -B -m access_gateway validate-registry registry.example.json
python3 -B -m unittest discover -s tests -v
# Native-only tests also work with Python's stdlib alone:
python3 -S -B -m unittest discover -s tests -p 'test_*native.py' -v
```

The native tests check the actual JSON-compatible YAML configuration without a
YAML dependency. They run real **`nginx -t`**, then an isolated nginx with only
temporary Unix-socket and loopback fixtures, and clean up their processes/files.
They do not start a Python gateway or use a registry, SQLite or secrets. They
exercise host rejection without upstream contact, header/cookie stripping,
cache headers on success/error, methods/paths/query/body, assets/APIs, WebSocket
handshakes/frames, and unavailable upstreams.

If cloudflared is already installed (or `CLOUDFLARED_BIN` names an existing
executable), the suite also runs these **local config/matcher commands**, never
`tunnel run`, API operations or DNS changes:

```sh
cloudflared tunnel --config cloudflared/gallery.example.yml ingress validate
cloudflared tunnel --config cloudflared/gallery.example.yml ingress rule https://gallery.example.test/api/albums
cloudflared tunnel --config cloudflared/gallery.example.yml ingress rule https://unknown.example.test/
```

Those URLs are synthetic rule-matcher input, not network requests. Missing
cloudflared tooling is reported as an explicit skip; structural checks still run.
**Direct-socket tests exercise nginx AFTER authentication.** Even a successful
socket request without a JWT, or with a dummy header, does not establish JWT
validation or rejection. No fake header-based token verifier is used.

### Pilot-only checks and rollback

A separately approved pilot must verify real allowed/unlisted email PIN flows,
seven-day application sessions and SSO overrides, and connector rejection of
**missing, invalid, expired and wrong-audience** tokens **before nginx/backend
contact**. Test real static/API/WebSocket traffic, edge cache bypass, socket
permissions under untrusted accounts, and direct-origin isolation across LAN/WAN,
DSM, aliases, container ports and alternate routes. Verify policy removal and
active-session revocation behavior, including propagation and existing WebSocket
connections; offline tests make no session-revocation guarantee.

Roll back only to a **known protected** tunnel/nginx configuration or unpublish
the app. Never disable Protect with Access, expose the backend/socket, or fall
back to an unguarded DSM/public route as a recovery measure.

Official references (provided for operator review; not fetched by these tests):

- [cloudflared origin Access parameters / Protect with Access](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/origin-parameters/#access)
- [Tunnel routing protocols, including Unix sockets and WebSockets](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/routing-to-tunnel/protocols/)
- [Self-hosted public Access applications](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/)
