import getpass
import io
import json
import os
import stat
import tempfile
import unittest
import warnings
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from werkzeug.security import check_password_hash

from access_gateway.__main__ import main
from access_gateway.password import _PASSWORD_HASH, _SESSION_KEY
from access_gateway.state import initialize_state, session_version


class OwnerCLITests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.secrets = self.directory / "secrets"
        self.secrets.mkdir(mode=0o700)
        self.registry = self.directory / "registry.json"
        example = Path(__file__).resolve().parents[1] / "registry.example.json"
        self.config = json.loads(example.read_text(encoding="utf-8"))
        self.game = self.config["apps"][0]
        self.registry.write_text(json.dumps(self.config), encoding="utf-8")
        self.state = self.directory / "state.sqlite3"
        initialize_state(self.state)

    def cli(self, *args, stdin="", status=0):
        output, error = io.StringIO(), io.StringIO()
        with (
            patch("sys.argv", ["access_gateway", *map(str, args)]),
            patch("sys.stdin", io.StringIO(stdin)),
            redirect_stdout(output), redirect_stderr(error),
        ):
            if status:
                with self.assertRaises(SystemExit) as raised:
                    main()
                self.assertEqual(raised.exception.code, status)
            else:
                main()
        return output.getvalue() + error.getvalue()

    def secret_command(self, command, *args, app_id="family-game", **kwargs):
        return self.cli(
            command, "--registry", self.registry, "--secrets-dir", self.secrets, *args, app_id, **kwargs,
        )

    def secret_path(self, ref="password_hash_ref"):
        return self.secrets / self.game["auth"][ref]

    def write_secret(self, path, value):
        path.touch(mode=0o600)
        path.write_text(value, encoding="ascii")

    def test_password_stdin_preserves_spaces_reads_one_line_and_prints_no_secret(self):
        password = "  synthetic passphrase  "
        output = self.secret_command("set-password", "--password-stdin", stdin=password + "\nignored\n")
        hashed = self.secret_path().read_text(encoding="ascii").rstrip("\n")
        self.assertRegex(hashed, _PASSWORD_HASH)
        self.assertTrue(check_password_hash(hashed, password))
        self.assertEqual(stat.S_IMODE(self.secret_path().stat().st_mode), 0o600)
        self.assertNotIn(password, output)
        self.assertNotIn(hashed, output)
        self.assertIn("Restart/reload", output)
        self.assertEqual(list(self.secrets.iterdir()), [self.secret_path()])

    def test_interactive_password_requires_matching_hidden_confirmation(self):
        with patch("access_gateway.owner.getpass.getpass", side_effect=["first", "different"]) as prompt:
            output = self.secret_command("set-password", status=1)
        self.assertEqual(prompt.call_count, 2)
        self.assertIn("confirmation does not match", output)
        self.assertFalse(self.secret_path().exists())
        with patch("access_gateway.owner.getpass.getpass", side_effect=["matching", "matching"]) as prompt:
            self.secret_command("set-password")
        self.assertEqual(prompt.call_count, 2)
        self.assertTrue(check_password_hash(self.secret_path().read_text().strip(), "matching"))

    def test_interactive_password_refuses_echoing_fallback(self):
        def fallback(_prompt):
            warnings.warn("Cannot control echo on the terminal.", getpass.GetPassWarning)

        with patch("access_gateway.owner.getpass.getpass", side_effect=fallback):
            self.assertIn("terminal is required", self.secret_command("set-password", status=1))
        self.assertFalse(self.secret_path().exists())

    def test_password_limits_are_utf8_bytes_and_empty_input_is_rejected(self):
        for password in ("", "x" * 1025, "é" * 513):
            with self.subTest(length=len(password)):
                output = self.secret_command("set-password", "--password-stdin", stdin=password + "\n", status=1)
                self.assertIn("1 to 1024 UTF-8 bytes", output)
                self.assertFalse(self.secret_path().exists())
        self.secret_command("set-password", "--password-stdin", stdin="é" * 512 + "\n")
        self.assertTrue(check_password_hash(self.secret_path().read_text().strip(), "é" * 512))

    def test_password_argument_is_not_supported(self):
        self.secret_command("set-password", "--password", "not-accepted", status=2)
        self.assertFalse(self.secret_path().exists())

    def test_unknown_and_cloudflare_apps_cannot_be_modified(self):
        cloudflare = self.config["apps"][1]["app_id"]
        for app_id in ("unknown-app", cloudflare):
            for command in ("set-password", "rotate-key", "revoke-sessions"):
                with self.subTest(app_id=app_id, command=command), patch("access_gateway.owner.getpass.getpass") as prompt:
                    if command == "revoke-sessions":
                        output = self.cli(
                            command, "--registry", self.registry, "--state", self.state, app_id, status=1,
                        )
                    else:
                        output = self.secret_command(command, app_id=app_id, status=1)
                    self.assertIn("shared-password app", output)
                    prompt.assert_not_called()
                    self.assertEqual(session_version(self.state, app_id), 1)
        self.assertEqual(list(self.secrets.iterdir()), [])

    def test_secret_commands_reject_unsafe_directories(self):
        original = self.secrets
        link = self.directory / "secrets-link"
        link.symlink_to(original, target_is_directory=True)
        for command in ("set-password", "rotate-key"):
            for mode in (0o755, 0o770, 0o500):
                with self.subTest(command=command, mode=mode):
                    original.chmod(mode)
                    self.secret_command(command, status=1)
            original.chmod(0o700)
            self.secrets = link
            self.secret_command(command, status=1)
            self.secrets = self.directory / "missing"
            self.secret_command(command, status=1)
            self.secrets = original
            with patch("access_gateway.owner.os.geteuid", return_value=os.geteuid() + 1):
                self.secret_command(command, status=1)
        self.assertEqual(list(original.iterdir()), [])

    def test_secret_commands_reject_symlinks_hardlinks_and_unsafe_files(self):
        for command, ref in (("set-password", "password_hash_ref"), ("rotate-key", "session_key_ref")):
            target = self.secret_path(ref)
            outside = self.directory / "untouched"
            self.write_secret(outside, "keep")
            for kind in ("symlink", "dangling", "hardlink", "public", "directory"):
                with self.subTest(command=command, kind=kind):
                    if kind in {"symlink", "dangling"}:
                        target.symlink_to(outside if kind == "symlink" else self.directory / "absent")
                    elif kind == "hardlink":
                        os.link(outside, target)
                    elif kind == "directory":
                        target.mkdir(mode=0o700)
                    else:
                        target.touch(mode=0o644)
                    self.secret_command(command, status=1)
                    self.assertEqual(outside.read_text(), "keep")
                    if kind == "directory":
                        target.rmdir()
                    else:
                        target.unlink()

    def test_atomic_replacement_is_private_synced_and_cleans_up_on_failure(self):
        target = self.secret_path()
        self.write_secret(target, "old hash")
        original_replace = os.replace
        original_fsync = os.fsync
        events = []

        def synced(fd):
            events.append("sync")
            return original_fsync(fd)

        def replaced(source, destination, **kwargs):
            self.assertEqual(events, ["sync"])
            self.assertEqual(target.read_text(), "old hash")
            self.assertEqual(stat.S_IMODE((self.secrets / source).stat().st_mode), 0o600)
            events.append("replace")
            return original_replace(source, destination, **kwargs)

        with patch("access_gateway.owner.os.replace", side_effect=replaced), patch(
            "access_gateway.owner.os.fsync", side_effect=synced,
        ):
            self.secret_command("set-password", "--password-stdin", stdin="new password\n")
        self.assertEqual(events, ["sync", "replace", "sync"])
        saved = target.read_bytes()
        with patch("access_gateway.owner.os.replace", side_effect=OSError("sensitive failure")):
            output = self.secret_command("set-password", "--password-stdin", stdin="another password\n", status=1)
        self.assertNotIn("sensitive failure", output)
        self.assertEqual(target.read_bytes(), saved)
        self.assertEqual(list(self.secrets.iterdir()), [target])

    def test_rotate_key_is_fresh_and_distinct_from_disabled_apps(self):
        other = deepcopy(self.game)
        other.update(app_id="other-game", hostname="other.example.test", aliases=[])
        other["auth"]["session_key_ref"] = "other-key"
        self.config["apps"].append(other)
        self.registry.write_text(json.dumps(self.config), encoding="utf-8")
        target = self.secret_path("session_key_ref")
        self.write_secret(target, "a" * 43)
        self.write_secret(self.secrets / "other-key", "b" * 43)
        with patch("access_gateway.owner.secrets.token_urlsafe", side_effect=["a" * 43, "b" * 43, "c" * 43, "temp"]) as generate:
            output = self.secret_command("rotate-key")
        self.assertEqual(generate.call_args_list[0].args, (32,))
        self.assertEqual(target.read_text().strip(), "c" * 43)
        self.assertRegex(target.read_text().strip(), _SESSION_KEY)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertNotIn("c" * 43, output)
        self.assertIn("Restart/reload", output)
        self.secret_command("rotate-key")
        self.assertNotEqual(target.read_text().strip(), "c" * 43)

    def test_rotate_key_can_provision_a_missing_key(self):
        self.secret_command("rotate-key")
        self.assertRegex(self.secret_path("session_key_ref").read_text().strip(), _SESSION_KEY)

    def test_rotate_key_refuses_unsafe_other_app_keys_without_changing_target(self):
        other = deepcopy(self.game)
        other.update(app_id="other-game", hostname="other.example.test", aliases=[])
        other["auth"]["session_key_ref"] = "other-key"
        self.config["apps"].append(other)
        self.registry.write_text(json.dumps(self.config), encoding="utf-8")
        target = self.secret_path("session_key_ref")
        self.write_secret(target, "a" * 43)
        peer = self.secrets / "other-key"
        peer.symlink_to(target)
        self.secret_command("rotate-key", status=1)
        self.assertEqual(target.read_text(), "a" * 43)
        peer.unlink()
        os.link(target, peer)
        self.secret_command("rotate-key", status=1)
        self.assertEqual(target.read_text(), "a" * 43)

    def test_revocation_reports_first_and_subsequent_versions(self):
        for version in (2, 3):
            output = self.cli(
                "revoke-sessions", "--registry", self.registry, "--state", self.state, "family-game",
            )
            self.assertIn(f"Session version: {version}", output)
            self.assertIn("immediately", output)
            self.assertIn("no gateway restart", output)
            self.assertEqual(session_version(self.state, "family-game"), version)

    def test_backup_command(self):
        output = self.directory / "backup.sqlite3"
        self.assertIn("backup complete", self.cli("backup-state", "--state", self.state, "--output", output))
        self.assertEqual(session_version(output, "family-game"), 1)
        self.cli("backup-state", "--state", self.state, "--output", output, status=1)
