import os
import re
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from unittest.mock import patch

from access_gateway.cloudflare import EMPTY_POLICY_EMAIL, CloudflareError, PolicyDriftError, normalize_email
from access_gateway.invite import create_invite_app
from access_gateway.state import (
    StateError, block_member, create_invite, mark_policy_synced, policy_email_sets,
    record_enrollment_pending, revoke_invite,
)
from access_gateway.wsgi import invite_from_env

from _fake_cloudflare import DRIFT_CASES, NOW, TOKEN, CloudflareFixture


JOIN_HOST = "join.example.test"
CSRF_COOKIE = "__Host-website-access-join-csrf"


class InviteTests(CloudflareFixture):
    def setUp(self):
        super().setUp()
        self.clock = self.enterContext(patch("access_gateway.invite.time", return_value=NOW))
        self.gateway = self.make_gateway()
        self.client = self.gateway.test_client()

    def make_gateway(self):
        app = create_invite_app(
            self.registry_path, self.secrets_dir, self.state_path, ["192.0.2.10"],
            join_host=JOIN_HOST, api_base_url=self.fake.base_url, timeout=2,
        )
        app.testing = True
        return app

    def send(self, path="/join", *, method="GET", data=None, headers=None, peer="192.0.2.10", client=None):
        return (client or self.client).open(
            path, method=method, data=data, base_url=f"https://{JOIN_HOST}",
            headers={"X-Access-Host": JOIN_HOST, "X-Access-Client-IP": "198.51.100.10", **(headers or {})},
            environ_overrides={"REMOTE_ADDR": peer},
        )

    def csrf(self, *, client=None):
        response = self.send(client=client)
        self.assertEqual(response.status_code, 200)
        return re.search(r'name="csrf" value="([^"]+)"', response.get_data(as_text=True))[1]

    def redeem(self, *, email="member@example.test", app_id="family-gallery", code=None, headers=None, client=None, **fields):
        return self.send(
            method="POST", client=client, headers={"Origin": f"https://{JOIN_HOST}", **(headers or {})},
            data={"app_id": app_id, "email": email, "invite_code": self.code if code is None else code,
                  "csrf": self.csrf(client=client), **fields},
        )

    def assert_unavailable(self, response):
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_data(as_text=True), "Access service unavailable.")
        for value in (TOKEN, self.code, self.app.auth.account_id, "provider error details", "manual@example.test"):
            self.assertNotIn(value, response.get_data(as_text=True))

    def assert_joined(self, response):
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('<meta http-equiv="refresh" content="0;url=https://gallery.example.test/">', html)
        self.assertIn('href="https://gallery.example.test/"', html)
        self.assertNotIn("Location", response.headers)
        self.assertNotIn("<form", html)
        self.assertNotIn(self.code, html)
        self.assertNotIn("member@example.test", html)
        self.assertIn("form-action 'self'", response.headers["Content-Security-Policy"])

    def test_join_page_security_headers_fields_and_no_query_string_prefill(self):
        nonces = set()
        for _ in range(2):
            response = self.send("/join?email=private%40example.test&invite_code=secret-query-code&app_id=query-app")
            self.assertEqual(response.status_code, 200)
            html = response.get_data(as_text=True)
            for name in ("app_id", "email", "invite_code", "csrf"):
                self.assertIn(f'name="{name}"', html)
            for secret in ("private@example.test", "secret-query-code", "query-app"):
                self.assertNotIn(secret, html)
            nonce = re.search(r'<style nonce="([^"]+)">', html)[1]
            nonces.add(nonce)
            csp = response.headers["Content-Security-Policy"]
            for directive in ("default-src 'none'", "form-action 'self'", "base-uri 'none'", "frame-ancestors 'none'", f"style-src 'nonce-{nonce}'"):
                self.assertIn(directive, csp)
            self.assertNotIn("'unsafe-inline'", csp)
            self.assertIn("prefers-color-scheme: light", html)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["Referrer-Policy"], "strict-origin")
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(len(nonces), 2)
        cookie = self.client.get_cookie(CSRF_COOKIE, domain=JOIN_HOST)
        self.assertTrue(cookie.secure)
        self.assertTrue(cookie.http_only)
        self.assertEqual(cookie.same_site, "Strict")
        self.assertEqual(cookie.path, "/")
        self.assertTrue(cookie.origin_only)
        fresh = self.send(client=self.gateway.test_client())
        self.assertNotIn("Domain=", fresh.headers["Set-Cookie"])

    def test_full_redemption_uses_fresh_document_navigation_to_exact_host(self):
        response = self.redeem(email="Member@EXAMPLE.TEST", next="https://evil.example/", redirect="//evil.example/")
        self.assert_joined(response)
        self.assertNotIn("evil.example", response.get_data(as_text=True))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertEqual(self.fake.emails, {"member@example.test"})
        self.assertEqual(policy_email_sets(self.state_path, self.app.app_id), (self.fake.emails, self.fake.emails))
        requests = deepcopy(self.fake.requests)
        self.assert_joined(self.redeem())
        self.assertEqual(self.fake.requests, requests)
        self.assertEqual(len(self.fake.puts), 1)

    def test_trusted_socket_peer_and_exact_join_host_are_required(self):
        self.assertEqual(self.send(peer="198.51.100.1", headers={"X-Forwarded-For": "192.0.2.10"}).status_code, 403)
        self.assertEqual(self.send(peer="::ffff:192.0.2.10").status_code, 200)
        for host in ("", "JOIN.example.test", "join.example.test:443", "gallery.example.test", "join.example.test."):
            with self.subTest(host=host):
                response = self.send(headers={"X-Access-Host": host, "X-Forwarded-Host": JOIN_HOST})
                self.assertEqual(response.status_code, 404)
        for route in ("/login", "/_access/verify", "/join/", "/"):
            self.assertEqual(self.send(route).status_code, 404)
        self.assertEqual(self.fake.requests, [])

    def test_post_requires_csrf_cookie_form_match_and_exact_origin_when_present(self):
        csrf = self.csrf()
        good = {"app_id": self.app.app_id, "email": "member@example.test", "invite_code": self.code, "csrf": csrf}
        for origin in ("null", "http://join.example.test", "https://evil.example.test", "https://join.example.test:443"):
            with self.subTest(origin=origin):
                self.assertEqual(self.send(method="POST", data=good, headers={"Origin": origin}).status_code, 403)
        for token in ("", "invalid", "a" * 43):
            self.assertEqual(self.send(method="POST", data={**good, "csrf": token}).status_code, 403)
        fresh = self.gateway.test_client()
        self.assertEqual(self.send(method="POST", data=good, client=fresh).status_code, 403)
        self.assertEqual(self.fake.requests, [])
        # A non-browser POST without Origin still requires the valid double-submit token.
        self.assert_joined(self.send(method="POST", data=good))

    def test_post_rejects_wrong_content_type_and_oversized_body(self):
        response = self.send(method="POST", data='{"app_id":"family-gallery"}', headers={"Content-Type": "application/json"})
        self.assertEqual(response.status_code, 415)
        self.assertEqual(self.redeem(invite_code="x" * (16 * 1024)).status_code, 413)
        self.assertEqual(self.fake.requests, [])

    def test_every_invalid_enrollment_has_identical_generic_403_response(self):
        _expired_id, expired = create_invite(self.state_path, self.app.app_id, expires_at=NOW, now=NOW - 60)
        revoked_id, revoked = create_invite(self.state_path, self.app.app_id, expires_at=NOW + 60, now=NOW)
        revoke_invite(self.state_path, self.app.app_id, revoked_id, now=NOW)
        _cross_id, cross = create_invite(self.state_path, "another-gallery", expires_at=NOW + 60, now=NOW)
        block_member(self.state_path, self.app.app_id, "blocked@example.test", now=NOW)
        self.pending("blocked-pending@example.test")
        mark_policy_synced(self.state_path, self.app.app_id, {"blocked-pending@example.test"}, now=NOW)
        block_member(self.state_path, self.app.app_id, "blocked-pending@example.test", now=NOW)
        cases = [
            {"app_id": "unknown-app"}, {"app_id": "disabled-gallery"}, {"app_id": "family-game"},
            {"code": "not-a-real-code"}, {"code": expired}, {"code": revoked}, {"code": cross},
            {"email": "bad-email"}, {"email": "blocked@example.test"}, {"email": "blocked-pending@example.test"},
            {"email": EMPTY_POLICY_EMAIL},
        ]
        expected = None
        for index, fields in enumerate(cases):
            with self.subTest(fields=fields):
                response = self.redeem(**fields, headers={"X-Access-Client-IP": f"198.51.100.{index + 1}"})
                self.assertEqual(response.status_code, 403)
                fingerprint = response.status, response.data, list(response.headers)
                if expected is None:
                    expected = fingerprint
                self.assertEqual(fingerprint, expected)
        self.assertEqual(self.fake.requests, [])

    def test_invalid_ascii_email_forms_fail_generically(self):
        cases = (
            "", "x@@example.test", "a b@example.test", "a\t@example.test", "a\r\n@example.test", "a\x00@example.test",
            ".a@example.test", "a.@example.test", "a..b@example.test", '"a"@example.test', "Name <a@example.test>",
            "a@-example.test", "a@example-.test", "a@example..test", "a@localhost", "a@[127.0.0.1]", "a@example_test",
            "\N{SNOWMAN}@example.test", "a@\N{SNOWMAN}.test", "a" * 65 + "@example.test",
            "a@" + "b" * 64 + ".test", "a" * 64 + "@" + ("b" * 63 + ".") * 3 + "test",
        )
        for index, email in enumerate(cases):
            with self.subTest(email=email):
                response = self.redeem(email=email, headers={"X-Access-Client-IP": f"198.51.100.{index + 1}"})
                self.assertEqual((response.status_code, response.data), (403, b"Enrollment not permitted."))
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(normalize_email("Valid.Name+tag@EXAMPLE.TEST"), "valid.name+tag@example.test")

    def test_post_does_not_redeem_query_string_codes_or_email(self):
        response = self.send(
            f"/join?app_id={self.app.app_id}&email=member%40example.test&invite_code={self.code}", method="POST",
            data={"csrf": self.csrf(), "app_id": self.app.app_id},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data, b"Enrollment not permitted.")
        self.assertEqual(self.fake.requests, [])

    def test_api_outage_leaves_pending_and_retry_reconciles_all_durable_enrollments(self):
        self.fake.fail_methods = {"PUT"}
        self.assert_unavailable(self.redeem(email="first@example.test"))
        self.assertEqual(policy_email_sets(self.state_path, self.app.app_id), (set(), {"first@example.test"}))
        self.fake.fail_methods.clear()
        # A new worker and another redemption reconcile the earlier failed request too.
        self.client = self.make_gateway().test_client()
        self.assert_joined(self.redeem(email="second@example.test"))
        self.assertEqual(self.fake.emails, {"first@example.test", "second@example.test"})
        calls = len(self.fake.requests)
        self.assert_joined(self.redeem(email="first@example.test"))
        self.assertEqual(len(self.fake.requests), calls)

    def test_api_get_outage_retries_the_same_enrollment_without_duplicate_rules(self):
        self.fake.fail_methods = {"GET"}
        self.assert_unavailable(self.redeem())
        self.assertEqual(self.fake.puts, [])
        self.assertEqual(policy_email_sets(self.state_path, self.app.app_id), (set(), {"member@example.test"}))
        self.fake.fail_methods.clear()
        self.assert_joined(self.redeem())
        self.assert_joined(self.redeem())
        self.assertEqual(len(self.fake.puts), 1)
        self.assertEqual(self.fake.policy["include"], [{"email": {"email": "member@example.test"}}])

    def test_unacknowledged_remote_commit_recovers_and_does_not_block_other_enrollments(self):
        with patch("access_gateway.cloudflare.mark_policy_synced", side_effect=sqlite3.OperationalError("unavailable")):
            self.assert_unavailable(self.redeem())
        self.assertEqual(self.fake.emails, {"member@example.test"})
        self.assertEqual(policy_email_sets(self.state_path, self.app.app_id), (set(), {"member@example.test"}))
        self.client = self.make_gateway().test_client()
        self.assert_joined(self.redeem(email="second@example.test"))
        self.assertEqual(len(self.fake.puts), 2)
        self.assertEqual(self.fake.emails, {"member@example.test", "second@example.test"})
        self.assert_joined(self.redeem())
        self.assertEqual(len(self.fake.puts), 2)

    def test_every_single_writer_drift_case_returns_503_with_zero_puts(self):
        original = deepcopy(self.fake.policy)
        cases = list(DRIFT_CASES.items()) + [("unattached", {})]
        for index, (name, changes) in enumerate(cases):
            with self.subTest(name=name):
                self.fake.policy = {**original, **deepcopy(changes)}
                if name == "unattached":
                    self.fake.application["policies"] = [{"id": "unrelated-policy"}]
                response = self.redeem(headers={"X-Access-Client-IP": f"198.51.100.{index + 1}"})
                self.assert_unavailable(response)
                self.assertEqual(self.fake.puts, [])
                self.assertEqual(policy_email_sets(self.state_path, self.app.app_id), (set(), {"member@example.test"}))

    def test_token_file_validation_fails_closed_with_pending_preserved(self):
        self.token_path.chmod(0o644)
        self.assert_unavailable(self.redeem())
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(policy_email_sets(self.state_path, self.app.app_id), (set(), {"member@example.test"}))
        self.token_path.chmod(0o600)
        self.assert_joined(self.redeem())

    def test_missing_attachment_and_unchanged_put_cannot_report_success(self):
        del self.fake.application["policies"]
        self.assert_unavailable(self.redeem())
        self.assertEqual(self.fake.puts, [])
        self.fake.application["policies"] = [self.app.auth.policy_id]
        self.fake.ignore_put = True
        self.assert_unavailable(self.redeem())
        self.assertEqual(policy_email_sets(self.state_path, self.app.app_id), (set(), {"member@example.test"}))
        self.fake.ignore_put = False
        self.assert_joined(self.redeem())

    def test_state_and_cloudflare_failures_are_generic_and_do_not_erase_pending(self):
        for error in (CloudflareError, PolicyDriftError, StateError, sqlite3.OperationalError):
            with self.subTest(error=error):
                with patch("access_gateway.invite.sync_policy", side_effect=error(f"{TOKEN}: private details")):
                    self.assert_unavailable(self.redeem())
                self.assertEqual(policy_email_sets(self.state_path, self.app.app_id), (set(), {"member@example.test"}))
        self.state_path.unlink()
        self.assert_unavailable(self.redeem())
        self.assertFalse(self.state_path.exists())

    def test_join_attempt_limits_apply_before_app_lookup_and_reset(self):
        for _ in range(5):
            self.assertEqual(self.redeem(code="invalid").status_code, 403)
        self.assertEqual(self.redeem().status_code, 429)
        # The exhausted app's sixth attempt also counts toward the global ten-per-IP cap.
        for index in range(4):
            self.assertEqual(self.redeem(app_id=f"unknown-{index}").status_code, 403)
        self.assertEqual(self.redeem(app_id="another-unknown").status_code, 429)
        self.clock.return_value += 60
        self.assert_joined(self.redeem())

    def test_missing_or_untrusted_client_ip_is_not_replaced_by_forwarded_for(self):
        for client_ip in ("", "bad-ip", "198.51.100.1, 198.51.100.2"):
            response = self.redeem(headers={"X-Access-Client-IP": client_ip, "X-Forwarded-For": "198.51.100.5"})
            self.assertEqual(response.status_code, 403)
        self.assertEqual(self.fake.requests, [])

    def test_concurrent_redemptions_preserve_both_emails(self):
        snapshot, release, second_pending = threading.Event(), threading.Event(), threading.Event()

        def hold_snapshot():
            snapshot.set()
            if not release.wait(5):
                raise RuntimeError("test did not release API snapshot")

        def observed_pending(path, app_id, email, invite_id, *, now):
            result = record_enrollment_pending(path, app_id, email, invite_id, now=now)
            if email == "second@example.test":
                second_pending.set()
            return result

        def redeem_separately(email):
            return self.redeem(email=email, client=self.gateway.test_client())

        self.fake.after_put_hook = hold_snapshot
        with patch("access_gateway.invite.record_enrollment_pending", side_effect=observed_pending):
            with ThreadPoolExecutor(max_workers=2) as workers:
                first = workers.submit(redeem_separately, "first@example.test")
                try:
                    self.assertTrue(snapshot.wait(5))
                    second = workers.submit(redeem_separately, "second@example.test")
                    self.assertTrue(second_pending.wait(5))
                finally:
                    release.set()
                self.assert_joined(first.result(timeout=5))
                self.assert_joined(second.result(timeout=5))
        self.assertEqual(self.fake.emails, {"first@example.test", "second@example.test"})
        self.assertEqual(len(self.fake.puts), 2)
        with closing(sqlite3.connect(self.state_path)) as db:
            self.assertEqual(db.execute("SELECT status FROM enrollments").fetchall(), [("applied",), ("applied",)])

    def test_wsgi_factory_reads_separate_join_host_and_optional_api_base(self):
        env = {
            "ACCESS_REGISTRY": str(self.registry_path), "ACCESS_SECRETS_DIR": str(self.secrets_dir),
            "ACCESS_STATE_DB": str(self.state_path), "ACCESS_TRUSTED_PROXIES": "192.0.2.10",
            "ACCESS_JOIN_HOST": JOIN_HOST, "ACCESS_CLOUDFLARE_API_BASE": self.fake.base_url,
        }
        with patch.dict(os.environ, env):
            self.gateway = invite_from_env()
            self.client = self.gateway.test_client()
            self.assert_joined(self.redeem())
