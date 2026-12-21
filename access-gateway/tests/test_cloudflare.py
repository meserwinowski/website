import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from unittest.mock import patch

from access_gateway.cloudflare import CloudflareError, PolicyDriftError, _read_token, sync_policy, validate_api_base_url
from access_gateway.state import StateError, block_member, policy_email_sets, policy_lock

from _fake_cloudflare import APP_PATH, DRIFT_CASES, NOW, POLICY_PATH, TOKEN, CloudflareFixture


class CloudflareTests(CloudflareFixture):
    def test_ga_endpoints_safe_metadata_and_sorted_email_rules(self):
        self.pending("Zed@EXAMPLE.TEST")
        self.pending("amy@example.test")
        original = deepcopy(self.fake.policy)
        self.sync()
        self.assertEqual([(method, path) for method, path, _ in self.fake.requests], [
            ("GET", APP_PATH), ("GET", POLICY_PATH), ("PUT", POLICY_PATH),
        ])
        payload = deepcopy(self.fake.puts[0])
        self.assertEqual(payload.pop("include"), [
            {"email": {"email": "amy@example.test"}}, {"email": {"email": "zed@example.test"}},
        ])
        safe = {
            "name", "decision", "session_duration", "approval_required", "isolation_required",
            "purpose_justification_required", "purpose_justification_prompt", "mfa_config", "exclude", "require",
        }
        self.assertEqual(payload, {key: original[key] for key in safe})
        emails = {"amy@example.test", "zed@example.test"}
        self.assertEqual(policy_email_sets(self.state_path, self.app.app_id), (emails, emails))
        self.sync()
        self.assertEqual(len(self.fake.puts), 1)

    def test_policy_drift_always_refuses_to_put(self):
        original = deepcopy(self.fake.policy)
        self.pending()
        for name, changes in DRIFT_CASES.items():
            with self.subTest(name=name):
                self.fake.policy = {**original, **deepcopy(changes)}
                with self.assertRaises(PolicyDriftError) as caught:
                    self.sync()
                for private in (TOKEN, self.app.auth.account_id, "manual@example.test"):
                    self.assertNotIn(private, str(caught.exception))
                self.assertEqual(self.fake.puts, [])
                self.assertEqual(policy_email_sets(self.state_path, self.app.app_id), (set(), {"member@example.test"}))

    def test_attachment_check_fails_closed_but_accepts_ga_id_lists_or_absent_field(self):
        self.pending()
        for policies in ([], [{"id": "unrelated-policy"}], None, "example-gallery-policy"):
            with self.subTest(policies=policies):
                self.fake.application["policies"] = policies
                with self.assertRaises(PolicyDriftError):
                    self.sync()
                self.assertEqual(self.fake.puts, [])
        self.fake.application["policies"] = [self.app.auth.policy_id]
        self.sync()
        self.pending("second@example.test")
        del self.fake.application["policies"]
        self.sync()
        self.assertEqual(len(self.fake.puts), 2)

    def test_read_only_server_fields_are_not_written_and_remote_emails_are_normalized(self):
        self.pending()
        self.sync()
        self.fake.policy["include"] = [{"email": {"email": "MEMBER@EXAMPLE.TEST"}}]
        self.pending("second@example.test")
        self.sync()
        self.assertEqual(self.fake.emails, {"member@example.test", "second@example.test"})
        self.assertNotIn("app_count", self.fake.puts[-1])
        self.assertNotIn("id", self.fake.puts[-1])

    def test_revoked_pending_removal_retries_after_outage(self):
        self.pending()
        self.sync()
        block_member(self.state_path, self.app.app_id, "member@example.test", now=NOW)
        self.fake.fail_methods = {"PUT"}
        with self.assertRaises(CloudflareError):
            self.sync()
        self.assertEqual(policy_email_sets(self.state_path, self.app.app_id), ({"member@example.test"}, set()))
        self.fake.fail_methods.clear()
        self.sync()
        self.assertEqual(self.fake.emails, set())
        with closing(sqlite3.connect(self.state_path)) as db:
            self.assertEqual(db.execute("SELECT status FROM enrollments").fetchall(), [("revoked",)])
        self.assertEqual(self.pending(), "blocked")

    def test_both_get_and_put_errors_leave_pending_and_never_expose_remote_details(self):
        self.pending()
        for method in ("GET", "PUT"):
            with self.subTest(method=method):
                self.fake.fail_methods = {method}
                with self.assertRaises(CloudflareError) as caught:
                    self.sync()
                self.assertEqual(str(caught.exception), "Cloudflare request failed")
                self.assertEqual(policy_email_sets(self.state_path, self.app.app_id), (set(), {"member@example.test"}))
        self.fake.fail_methods.clear()
        self.sync()
        self.assertEqual(self.fake.emails, {"member@example.test"})

    def test_malformed_api_envelopes_fail_closed(self):
        self.pending()
        for body in ({"success": False, "result": {}}, {"success": True, "result": []}, []):
            with self.subTest(body=body):
                self.fake.reply_override = body
                with self.assertRaises(CloudflareError):
                    self.sync()
                self.assertEqual(self.fake.puts, [])

    def test_api_redirects_are_not_followed_with_credentials(self):
        self.pending()
        self.fake.redirect_to = f"{self.fake.base_url}/redirect-target"
        with self.assertRaises(CloudflareError):
            self.sync()
        self.assertEqual([(method, path) for method, path, _ in self.fake.requests], [("GET", APP_PATH)])
        self.assertEqual(self.fake.puts, [])

    def test_api_base_requires_https_except_exact_loopback_hosts(self):
        for value in (
            "http://api.cloudflare.com/client/v4", "http://127.0.0.2", "http://localhost.evil.test", "file:///secret",
            "https://user:password@example.test", "https://example.test?query", "https://example.test/#fragment",
            "https://example.test:invalid", "https://example.test/\n",
        ):
            with self.subTest(value=value), self.assertRaises(CloudflareError):
                validate_api_base_url(value)
        for value in ("https://api.cloudflare.com/client/v4", self.fake.base_url, "http://localhost:1234/client/v4/"):
            self.assertEqual(validate_api_base_url(value), value.rstrip("/"))
        self.pending()
        with self.assertRaises(CloudflareError):
            sync_policy(self.app, self.secrets_dir, self.state_path, api_base_url="http://external.example.test")
        self.assertEqual(self.fake.requests, [])

    def test_token_files_require_exact_mode_and_owner_and_no_links(self):
        self.pending()
        self.token_path.chmod(0o644)
        with self.assertRaises(CloudflareError):
            self.sync()
        self.token_path.chmod(0o600)
        hardlink = self.directory / "hardlink"
        hardlink.hardlink_to(self.token_path)
        with self.assertRaises(CloudflareError):
            self.sync()
        hardlink.unlink()
        target = self.directory / "real-token"
        self.token_path.rename(target)
        self.token_path.symlink_to(target)
        with self.assertRaises(CloudflareError):
            self.sync()
        self.token_path.unlink()
        target.rename(self.token_path)
        with patch("access_gateway.cloudflare.os.geteuid", return_value=os.geteuid() + 1):
            with self.assertRaises(CloudflareError):
                _read_token(self.secrets_dir, self.app.auth.api_token_ref)
        self.token_path.unlink()
        os.mkfifo(self.token_path, 0o600)
        with self.assertRaises(CloudflareError):
            self.sync()
        self.token_path.unlink()
        with self.assertRaises(CloudflareError):
            self.sync()
        self.assertEqual(self.fake.requests, [])

    def test_invalid_token_contents_are_never_sent_or_echoed(self):
        self.pending()
        for content in ("", "x" * 4097, "secret\r\nInjected: header", "non-ascii-\N{SNOWMAN}", "space secret"):
            with self.subTest(content_length=len(content)):
                self.token_path.write_text(content, encoding="utf-8")
                with self.assertRaises(CloudflareError) as caught:
                    self.sync()
                self.assertEqual(str(caught.exception), "cannot safely read Cloudflare credential")
                self.assertEqual(self.fake.requests, [])

    def test_sync_serializes_threads_around_read_modify_write(self):
        self.pending("first@example.test")
        got_snapshot, release = threading.Event(), threading.Event()

        def hold_first_snapshot():
            got_snapshot.set()
            if not release.wait(5):
                raise RuntimeError("test did not release first snapshot")

        self.fake.get_policy_hook = hold_first_snapshot
        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(self.sync)
            try:
                self.assertTrue(got_snapshot.wait(5))
                self.pending("second@example.test")
                second = workers.submit(self.sync)
            finally:
                release.set()
            first.result(timeout=5)
            second.result(timeout=5)
        self.assertEqual(self.fake.emails, {"first@example.test", "second@example.test"})
        self.assertEqual(len(self.fake.puts), 2)
        self.assertEqual(policy_email_sets(self.state_path, self.app.app_id), (self.fake.emails, self.fake.emails))

    def test_file_lock_blocks_sync_while_another_process_holds_it(self):
        self.pending()
        # Create the lock using the production convention, then acquire it in an independent process.
        with policy_lock(self.state_path, self.app.app_id):
            pass
        lock_path = next(self.directory.glob(".cloudflare-*.lock"))
        code = "import fcntl,sys; f=open(sys.argv[1],'rb'); fcntl.flock(f,fcntl.LOCK_EX); print('locked',flush=True); input()"
        process = subprocess.Popen(
            [sys.executable, "-c", code, str(lock_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(process.stdout.readline().strip(), "locked")
            reached_api = threading.Event()
            from access_gateway.cloudflare import _request

            def observed_request(*args, **kwargs):
                reached_api.set()
                return _request(*args, **kwargs)

            with patch("access_gateway.cloudflare._request", side_effect=observed_request):
                with ThreadPoolExecutor(max_workers=1) as workers:
                    future = workers.submit(self.sync)
                    try:
                        self.assertFalse(reached_api.wait(0.1))
                    finally:
                        process.communicate("release\n", timeout=5)
                    future.result(timeout=5)
            self.assertTrue(reached_api.is_set())
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()

    def test_unsafe_lock_files_are_rejected_without_requesting_the_api(self):
        self.pending()
        with policy_lock(self.state_path, self.app.app_id):
            pass
        lock_path = next(self.directory.glob(".cloudflare-*.lock"))
        lock_path.chmod(0o644)
        with self.assertRaises(StateError):
            self.sync()
        lock_path.chmod(0o600)
        target = lock_path.with_name("lock-target")
        lock_path.rename(target)
        lock_path.symlink_to(target)
        with self.assertRaises(StateError):
            self.sync()
        self.assertEqual(self.fake.requests, [])

    def test_blocking_during_sync_tracks_the_member_as_revoked_pending(self):
        self.pending()
        snapshot, release, blocker_started = threading.Event(), threading.Event(), threading.Event()

        def hold_snapshot():
            snapshot.set()
            if not release.wait(5):
                raise RuntimeError("test did not release API snapshot")

        def block():
            blocker_started.set()
            block_member(self.state_path, self.app.app_id, "member@example.test", now=NOW)

        self.fake.get_policy_hook = hold_snapshot
        with ThreadPoolExecutor(max_workers=2) as workers:
            syncing = workers.submit(self.sync)
            try:
                self.assertTrue(snapshot.wait(5))
                blocking = workers.submit(block)
                self.assertTrue(blocker_started.wait(5))
            finally:
                release.set()
            syncing.result(timeout=5)
            blocking.result(timeout=5)
        self.assertEqual(policy_email_sets(self.state_path, self.app.app_id), ({"member@example.test"}, set()))
        self.sync()
        self.assertEqual(self.fake.emails, set())
        self.assertEqual(self.pending(), "blocked")

    def test_client_state_and_nonpassword_cli_subcommands_work_without_site_packages(self):
        result = subprocess.run(
            [sys.executable, "-S", "-c", "import access_gateway.cloudflare, access_gateway.state"],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.directory / "stdlib.sqlite3"
        commands = (
            ["validate-registry", str(self.registry_path)], ["init-state", str(state)],
            ["revoke-sessions", "--registry", str(self.registry_path), "--state", str(state), "family-game"],
            ["backup-state", "--state", str(state), "--output", str(self.directory / "stdlib-backup.sqlite3")],
        )
        for command in commands:
            with self.subTest(command=command[0]):
                result = subprocess.run(
                    [sys.executable, "-S", "-m", "access_gateway", *command], capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
