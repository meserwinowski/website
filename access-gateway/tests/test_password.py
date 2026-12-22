import io
import json
import re
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from copy import deepcopy
from pathlib import Path
from secrets import token_urlsafe
from unittest.mock import patch

from flask import g
from werkzeug.security import generate_password_hash

from access_gateway.__main__ import main
from access_gateway.password import _FORM_SLOT, _HOST_SLOT, _form, create_app
from access_gateway.registry import MAX_SESSION_DAYS
from access_gateway.state import LOGIN_LIMIT, initialize_state


GAME = "game.example.test"
ALIAS = "games.example.test"
OTHER = "other.example.test"
PASSWORD = "synthetic example passphrase"
SESSION_COOKIE = "__Host-website-access"
LOGIN = "/login"
VERIFY = "/_access/verify"
NOW = 1_800_000_000
DAY = 86400


class SharedPasswordTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password_hash = generate_password_hash(PASSWORD, method="scrypt:32768:8:1")

    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = directory / "registry.json"
        self.state = directory / "state.sqlite3"
        initialize_state(self.state)
        example = Path(__file__).resolve().parents[1] / "registry.example.json"
        self.config = json.loads(example.read_text(encoding="utf-8"))
        self.game = self.config["apps"][0]
        self.game["enabled"] = True
        other = deepcopy(self.game)
        other.update(app_id="other-game", hostname=OTHER, aliases=[])
        other["auth"]["session_key_ref"] = "other-game-session-key"
        self.config["apps"].append(other)
        for ref, content in (
            (self.game["auth"]["password_hash_ref"], self.password_hash),
            (self.game["auth"]["session_key_ref"], token_urlsafe(32)),
            (other["auth"]["session_key_ref"], token_urlsafe(32)),
        ):
            secret = directory / ref
            secret.touch(mode=0o600)
            secret.write_text(content, encoding="ascii")

        self.clock = self.enterContext(patch("access_gateway.password.time", return_value=NOW))
        self.signer_clock = self.enterContext(
            patch("itsdangerous.timed.TimestampSigner.get_timestamp", side_effect=lambda: int(self.clock.return_value))
        )
        self.client = self.make_client()

    def make_client(self, *, login_page_path=None):
        self.registry.write_text(json.dumps(self.config), encoding="utf-8")
        app = create_app(
            self.registry, self.registry.parent, self.state, ["192.0.2.10"], login_page_path=login_page_path,
        )
        app.testing = True
        return app.test_client()

    def send(self, path, *, host=GAME, method="GET", data=None, headers=None, peer="192.0.2.10"):
        return self.client.open(
            path,
            method=method,
            data=data,
            base_url=f"https://{host}",
            headers={"X-Access-Host": host, "X-Access-Client-IP": "198.51.100.10", **(headers or {})},
            environ_overrides={"REMOTE_ADDR": peer},
        )

    def csrf(self, path=LOGIN, *, host=GAME):
        form = self.send(path, host=host)
        self.assertEqual(form.status_code, 200)
        return re.search(r'name="csrf" value="([^"]+)"', form.get_data(as_text=True))[1]

    def login(self, *, host=GAME, next_path="/"):
        return self.send(
            LOGIN, host=host, method="POST",
            headers={"Origin": f"https://{host}"},
            data={"password": PASSWORD, "csrf": self.csrf(host=host), "next": next_path},
        )

    def copy_session_to(self, host, token):
        self.client.set_cookie(SESSION_COOKIE, token, domain=host)

    def test_login_respects_default_cap_and_preserves_local_destination(self):
        self.assertEqual(self.send(VERIFY).status_code, 401)
        response = self.login(next_path="/play?level=2")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.location, f"https://{GAME}/play?level=2")
        cookie = response.headers["Set-Cookie"]
        for attribute in ("Secure", "HttpOnly", "SameSite=Lax", "Path=/", "Max-Age=604800"):
            self.assertIn(attribute, cookie)
        self.assertNotIn("Domain=", cookie)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(self.send(VERIFY).status_code, 204)
        self.clock.return_value = NOW + MAX_SESSION_DAYS * DAY
        self.assertEqual(self.send(VERIFY).status_code, 401)

    def test_only_the_configured_listener_can_satisfy_each_policy(self):
        def verify(channel, uri="/"):
            return self.send(VERIFY, headers={"X-Access-Channel": channel, "X-Access-URI": uri}).status_code

        self.game["access"] = {"tailscale": "blocked", "internet": "cloudflare", "cloudflare_profile": "family"}
        self.client = self.make_client()
        self.assertEqual(verify("cloudflare:family"), 204)
        for channel in ("cloudflare:other", "internet", "tailscale", ""):
            self.assertEqual(verify(channel), 403)
        self.assertEqual(verify("cloudflare:family", "/a/../b"), 403)
        self.assertEqual(verify("cloudflare:family", ""), 403)
        self.game["access"] = {"tailscale": "password", "internet": "password"}
        self.client = self.make_client()
        self.assertEqual(verify("internet"), 401)
        self.assertEqual(verify("tailscale"), 401)
        self.assertEqual(verify("cloudflare:family"), 403)

    def test_shorter_session_stays_short_after_settings_increase(self):
        self.game["session_days"] = 2
        self.client = self.make_client()
        self.assertIn("Max-Age=172800", self.login().headers["Set-Cookie"])
        token = self.client.get_cookie(SESSION_COOKIE, domain=GAME).value
        self.game["session_days"] = 7
        self.client = self.make_client()
        self.copy_session_to(GAME, token)
        self.clock.return_value = NOW + 2 * DAY - 1
        self.assertEqual(self.send(VERIFY).status_code, 204)
        self.clock.return_value += 1
        self.assertEqual(self.send(VERIFY).status_code, 401)

    def test_session_is_bound_to_the_host_and_revocation_version(self):
        self.login()
        token = self.client.get_cookie(SESSION_COOKIE, domain=GAME).value
        for host in (ALIAS, OTHER):
            with self.subTest(host=host):
                self.copy_session_to(host, token)
                self.assertEqual(self.send(VERIFY, host=host).status_code, 401)
        self.assertEqual(self.login(host=OTHER).status_code, 303)
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("INSERT INTO app_sessions VALUES ('family-game', 2)")
        self.assertEqual(self.send(VERIFY).status_code, 401)
        self.assertEqual(self.send(VERIFY, host=OTHER).status_code, 204)

    def test_cli_revocation_invalidates_version_one_cookie_without_gateway_restart(self):
        self.assertEqual(self.login().status_code, 303)
        self.assertEqual(self.login(host=OTHER).status_code, 303)
        with closing(sqlite3.connect(self.state)) as db:
            self.assertEqual(db.execute("SELECT * FROM app_sessions").fetchall(), [])
        self.assertEqual(self.send(VERIFY).status_code, 204)
        with patch("sys.argv", [
            "access_gateway", "revoke-sessions", "--registry", str(self.registry),
            "--state", str(self.state), "family-game",
        ]), redirect_stdout(io.StringIO()):
            main()
        self.assertEqual(self.send(VERIFY).status_code, 401)
        self.assertEqual(self.send(VERIFY, host=OTHER).status_code, 204)
        self.assertEqual(self.login().status_code, 303)
        self.assertEqual(self.send(VERIFY).status_code, 204)

    def test_untrusted_or_unregistered_hosts_fail_closed_and_db_loss_does_not_create_state(self):
        self.login()
        self.assertEqual(self.send(VERIFY, peer="198.51.100.20").status_code, 403)
        self.assertEqual(self.send(VERIFY, headers={"X-Access-Host": ""}).status_code, 404)
        self.assertEqual(self.send(VERIFY, host="gallery.example.test").status_code, 404)
        self.state.unlink()
        self.assertEqual(self.send(VERIFY).status_code, 503)
        self.assertFalse(self.state.exists())

    def test_csrf_required_for_login(self):
        response = self.send(LOGIN, method="POST", data={"csrf": "invalid"})
        self.assertEqual(response.status_code, 403)
        csrf = self.csrf()
        for origin in (f"https://{OTHER}", "null"):
            with self.subTest(origin=origin):
                response = self.send(
                    LOGIN, method="POST", headers={"Origin": origin},
                    data={"password": PASSWORD, "csrf": csrf},
                )
                self.assertEqual(response.status_code, 403)

    def test_sign_out_requires_same_origin_post_and_expires_browser_cookie(self):
        self.assertEqual(self.login().status_code, 303)
        self.assertEqual(self.send("/logout").status_code, 404)
        self.assertNotIn("Set-Cookie", self.send("/login?intent=sign-out").headers)
        self.assertEqual(self.send(VERIFY).status_code, 204)
        for origin in (None, "null", f"https://{ALIAS}", f"http://{GAME}"):
            with self.subTest(origin=origin):
                denied = self.send(
                    LOGIN, method="POST", data={"intent": "sign-out"},
                    headers={} if origin is None else {"Origin": origin},
                )
                self.assertEqual(denied.status_code, 403)
                self.assertNotIn("Set-Cookie", denied.headers)
        signed_out = self.send(
            LOGIN, method="POST", data={"intent": "sign-out"}, headers={"Origin": f"https://{GAME}"},
        )
        self.assertEqual(signed_out.status_code, 303)
        self.assertEqual(signed_out.location, f"https://{GAME}/login")
        self.assertIsNone(self.client.get_cookie(SESSION_COOKIE, domain=GAME))
        self.assertEqual(self.send(VERIFY).status_code, 401)

    def test_browser_forms_keep_the_https_post_origin_without_sharing_the_path(self):
        self.assertEqual(self.send(LOGIN).headers["Referrer-Policy"], "strict-origin")

    def test_browser_form_styles_are_allowed_without_relaxing_the_gateway_policy(self):
        nonces = set()
        for _ in range(2):
            page = self.send(LOGIN)
            csp = page.headers["Content-Security-Policy"]
            html = page.get_data(as_text=True)
            nonce = re.search(r'<style nonce="([^"]+)">', html)[1]
            self.assertIn(f"style-src 'nonce-{nonce}'", csp.split("; "))
            self.assertIn("default-src 'none'", csp)
            self.assertNotIn("'unsafe-inline'", csp)
            self.assertIn("prefers-color-scheme: light", html)
            nonces.add(nonce)
        self.assertEqual(len(nonces), 2)
        self.assertNotIn("style-src", self.send(VERIFY).headers["Content-Security-Policy"])

    def test_branded_login_uses_real_form_and_limits_its_asset_policy_to_the_page(self):
        page = self.registry.parent / "login.html"
        page.write_text("<header>Staging</header><template id=\"access-password-form\"></template>", encoding="utf-8")
        self.client = self.make_client(login_page_path=page)
        response = self.send('/login?next=/%22%3E%3Cscript%3E')
        html = response.get_data(as_text=True)
        self.assertIn("<header>Staging</header>", html)
        self.assertIn('action="/login" method="post"', html)
        self.assertIn('value="/&#34;&gt;&lt;script&gt;"', html)
        csp = response.headers["Content-Security-Policy"]
        for directive in ("style-src 'self'", "script-src 'self'", "font-src 'self'", "form-action 'self'"):
            self.assertIn(directive, csp)
        self.assertNotIn("'unsafe-inline'", csp)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        rejected = self.send(LOGIN, method="POST", data={"password": "wrong"})
        self.assertEqual(rejected.status_code, 403)
        invalid = self.send(LOGIN, method="POST", data={"csrf": self.csrf(), "password": "wrong"})
        self.assertEqual(invalid.status_code, 401)
        self.assertIn('aria-describedby="password-error"', invalid.get_data(as_text=True))
        signed_in = self.login(next_path="/play")
        self.assertEqual(signed_in.location, f"https://{GAME}/play")
        self.assertNotIn("script-src", signed_in.headers["Content-Security-Policy"])
        self.assertEqual(self.send(VERIFY).status_code, 204)

    def test_branded_login_replaces_all_hostname_slots_with_exact_primary_or_alias(self):
        page = self.registry.parent / "login.html"
        page.write_text(f"<p>{_HOST_SLOT}</p><h1>Sign in</h1>{_FORM_SLOT}<footer>{_HOST_SLOT}</footer>")
        self.client = self.make_client(login_page_path=page)
        for host in (GAME, ALIAS):
            with self.subTest(host=host):
                response = self.send(LOGIN, host=host)
                self.assertEqual(response.status_code, 200)
                rendered = response.get_data(as_text=True)
                self.assertIn(f"<p>{host}</p>", rendered)
                self.assertIn(f"<footer>{host}</footer>", rendered)
                self.assertNotIn(_HOST_SLOT, rendered)
                self.assertNotIn(_FORM_SLOT, rendered)
                invalid = self.send(LOGIN, host=host, method="POST", data={
                    "csrf": self.csrf(host=host), "password": "wrong",
                })
                self.assertEqual(invalid.status_code, 401)
                self.assertIn(f"<p>{host}</p>", invalid.get_data(as_text=True))

    def test_custom_branded_template_without_hostname_slot_remains_supported(self):
        page = self.registry.parent / "login.html"
        page.write_text(f"<h1>Custom sign in</h1>{_FORM_SLOT}")
        self.client = self.make_client(login_page_path=page)
        response = self.send(LOGIN)
        self.assertEqual(response.status_code, 200)
        rendered = response.get_data(as_text=True)
        self.assertIn("<h1>Custom sign in</h1>", rendered)
        self.assertIn('action="/login" method="post"', rendered)
        self.assertNotIn(_FORM_SLOT, rendered)

    def test_hostname_slot_escapes_html_even_if_rendered_outside_registry_validation(self):
        # Real hosts are validated DNS names; exercise escaping independently.
        app = create_app(self.registry, self.registry.parent, self.state, ["192.0.2.10"])
        with app.test_request_context(LOGIN):
            g.access_host = '<script>alert("x")</script>&\''
            response = _form("/", page=f"<p>{_HOST_SLOT}</p>{_FORM_SLOT}{_HOST_SLOT}")
        rendered = response.get_data(as_text=True)
        escaped = '&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;&amp;&#x27;'
        self.assertIn(f"<p>{escaped}</p>", rendered)
        self.assertEqual(rendered.count(escaped), 2)
        self.assertNotIn("<script>", rendered)
        self.assertNotIn(_HOST_SLOT, rendered)

    def test_custom_branded_template_still_requires_exactly_one_form_slot(self):
        page = self.registry.parent / "login.html"
        for slots in (0, 2):
            with self.subTest(slots=slots):
                page.write_text(_HOST_SLOT + _FORM_SLOT * slots)
                with self.assertRaisesRegex(ValueError, "exactly one password form slot"):
                    self.make_client(login_page_path=page)

    def test_unsafe_return_paths_are_discarded(self):
        for path in ("//other.example.test/", "/%5cother.example.test/"):
            with self.subTest(path=path):
                self.assertEqual(self.login(next_path=path).location, f"https://{GAME}/")

    def test_tampered_session_and_oversized_login_are_rejected(self):
        body = {"csrf": self.csrf(), "password": "x" * (16 * 1024)}
        self.assertEqual(self.send(LOGIN, method="POST", data=body).status_code, 413)
        self.login()
        token = self.client.get_cookie(SESSION_COOKIE, domain=GAME).value
        self.copy_session_to(GAME, ("B" if token[0] == "A" else "A") + token[1:])
        self.assertEqual(self.send(VERIFY).status_code, 401)

    def test_attempts_are_rate_limited_per_app_and_client(self):
        data = {"csrf": self.csrf(), "password": ""}
        for _ in range(LOGIN_LIMIT):
            self.assertEqual(self.send(LOGIN, method="POST", data=data).status_code, 401)
        self.assertEqual(self.login().status_code, 429)
        self.assertEqual(self.login(host=OTHER).status_code, 303)
        response = self.send(
            LOGIN, method="POST", data={**data, "password": PASSWORD},
            headers={"X-Access-Client-IP": "198.51.100.11"},
        )
        self.assertEqual(response.status_code, 303)
        self.clock.return_value += 60
        self.assertEqual(self.login().status_code, 303)
