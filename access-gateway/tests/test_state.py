import hashlib
import sqlite3
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from access_gateway.state import (
    SCHEMA_VERSION, StateError, backup_state, block_member, create_invite, initialize_state,
    mark_policy_synced, policy_email_sets, policy_sync_intent, prepare_policy_sync, record_enrollment_pending,
    revoke_invite, revoke_sessions, session_version, take_join_attempt, verify_invite,
)


class StateTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "state.sqlite3"

    def test_initialization_is_private_and_preserves_session_versions(self):
        initialize_state(self.path)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO app_sessions VALUES ('family-game', 9)")
        initialize_state(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT session_version FROM app_sessions").fetchall(), [(9,)])

    def test_refuses_to_initialize_in_a_nonprivate_directory(self):
        self.path.parent.chmod(0o755)
        with self.assertRaisesRegex(StateError, "private directory"):
            initialize_state(self.path)
        self.assertFalse(self.path.exists())

    def test_refuses_symlinks_and_insecure_existing_files(self):
        initialize_state(self.path)
        link = self.path.with_name("link.sqlite3")
        link.symlink_to(self.path)
        with self.assertRaisesRegex(StateError, "private regular file"):
            initialize_state(link)
        self.path.chmod(0o644)
        with self.assertRaisesRegex(StateError, "private regular file"):
            initialize_state(self.path)

    def test_leaves_unknown_schemas_untouched(self):
        self.path.touch(mode=0o600)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE unrelated (value TEXT)")
            db.execute("INSERT INTO unrelated VALUES ('keep')")
        with self.assertRaisesRegex(StateError, "unrecognized state schema"):
            initialize_state(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT value FROM unrelated").fetchall(), [("keep",)])

    def test_migration_preserves_existing_session_revocations(self):
        self.path.touch(mode=0o600)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE app_sessions (app_id TEXT PRIMARY KEY, session_version INTEGER NOT NULL)")
            db.execute("INSERT INTO app_sessions VALUES ('family-game', 9)")
            db.execute("PRAGMA user_version = 1")
        initialize_state(self.path)
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute("SELECT session_version FROM app_sessions").fetchall(), [(9,)])

    def test_concurrent_revocations_increment_without_losing_updates(self):
        initialize_state(self.path)
        with ThreadPoolExecutor(max_workers=4) as workers:
            versions = list(workers.map(lambda _: revoke_sessions(self.path, "family-game"), range(12)))
        self.assertEqual(sorted(versions), list(range(2, 14)))
        self.assertEqual(session_version(self.path, "family-game"), 13)
        self.assertEqual(session_version(self.path, "other-game"), 1)

    def test_online_backup_includes_committed_wal_state_not_uncommitted_writes(self):
        initialize_state(self.path)
        output = self.path.with_name("backup.sqlite3")
        with closing(sqlite3.connect(self.path)) as live:
            live.execute("PRAGMA journal_mode = WAL")
            live.execute("INSERT INTO app_sessions VALUES ('family-game', 7)")
            live.execute("INSERT INTO login_attempts VALUES ('family-game', '192.0.2.1', 42, 3)")
            live.commit()
            live.execute("UPDATE app_sessions SET session_version = 8")
            backup_state(self.path, output)
            self.assertEqual(session_version(output, "family-game"), 7)
            with closing(sqlite3.connect(output)) as backup:
                self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                self.assertEqual(backup.execute("PRAGMA user_version").fetchone(), (SCHEMA_VERSION,))
                self.assertEqual(backup.execute("SELECT attempts FROM login_attempts").fetchall(), [(3,)])
            live.commit()
        self.assertEqual(session_version(self.path, "family-game"), 8)
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)

    def test_backup_refuses_existing_destinations_including_dangling_symlinks(self):
        initialize_state(self.path)
        output = self.path.with_name("backup.sqlite3")
        output.write_text("keep", encoding="ascii")
        with self.assertRaises(FileExistsError):
            backup_state(self.path, output)
        self.assertEqual(output.read_text(), "keep")
        output.unlink()
        output.symlink_to(self.path.with_name("missing.sqlite3"))
        with self.assertRaises(FileExistsError):
            backup_state(self.path, output)
        self.assertTrue(output.is_symlink())
        self.assertFalse(output.exists())

    def test_v2_migration_preserves_sessions_and_login_attempts_and_creates_strict_tables(self):
        self.path.touch(mode=0o600)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE app_sessions (app_id TEXT PRIMARY KEY NOT NULL, session_version INTEGER NOT NULL) STRICT")
            db.execute("INSERT INTO app_sessions VALUES ('game', 7)")
            db.execute(
                "CREATE TABLE login_attempts (app_id TEXT, client_ip TEXT, window INTEGER, attempts INTEGER, "
                "PRIMARY KEY (app_id, client_ip)) STRICT"
            )
            db.execute("CREATE INDEX login_attempts_window ON login_attempts (window)")
            db.execute("INSERT INTO login_attempts VALUES ('game', '192.0.2.1', 42, 3)")
            db.execute("PRAGMA user_version = 2")
        initialize_state(self.path)
        initialize_state(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (SCHEMA_VERSION,))
            self.assertEqual(db.execute("SELECT * FROM app_sessions").fetchall(), [("game", 7)])
            self.assertEqual(db.execute("SELECT * FROM login_attempts").fetchall(), [("game", "192.0.2.1", 42, 3)])
            strict = {row[1]: row[5] for row in db.execute("PRAGMA table_list")}
            for table in ("invites", "enrollments", "join_attempts", "policy_sync_intents"):
                self.assertEqual(strict[table], 1)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO enrollments VALUES ('game', 'x@example.test', 'invalid', NULL, 1, 1)")

    def test_failed_migration_rolls_back_all_schema_changes(self):
        self.path.touch(mode=0o600)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE app_sessions (app_id TEXT, session_version INTEGER)")
            db.execute("INSERT INTO app_sessions VALUES ('game', 7)")
            db.execute("CREATE TABLE enrollments (unrecognized TEXT)")
            db.execute("PRAGMA user_version = 1")
        with self.assertRaises(sqlite3.Error):
            initialize_state(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT * FROM app_sessions").fetchall(), [("game", 7)])
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'invites'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'login_attempts'").fetchone())

    def test_reinitialization_preserves_all_state_including_write_intent(self):
        initialize_state(self.path)
        create_invite(self.path, "game", expires_at=200, now=100)
        record_enrollment_pending(self.path, "game", "member@example.test", "i", now=100)
        take_join_attempt(self.path, "game", "192.0.2.1", 120)
        prepare_policy_sync(
            self.path, "game", "provider-target", {"include": []},
            {"include": [{"email": {"email": "member@example.test"}}]}, now=120,
        )
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO app_sessions VALUES ('game', 7)")
            db.execute("INSERT INTO login_attempts VALUES ('game', '192.0.2.1', 42, 3)")
            tables = ("app_sessions", "login_attempts", "invites", "enrollments", "join_attempts", "policy_sync_intents")
            original = {table: db.execute(f"SELECT * FROM {table}").fetchall() for table in tables}
        initialize_state(self.path)
        initialize_state(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (3,))
            for table, rows in original.items():
                self.assertEqual(db.execute(f"SELECT * FROM {table}").fetchall(), rows)
            self.assertEqual(db.execute("SELECT strict FROM pragma_table_list WHERE name = 'policy_sync_intents'").fetchone(), (1,))

    def test_intent_acknowledgement_is_atomic_identity_checked_and_backed_up(self):
        initialize_state(self.path)
        record_enrollment_pending(self.path, "game", "a@example.test", "i", now=1)
        desired = {"include": [{"email": {"email": "a@example.test"}}]}
        sync_id = prepare_policy_sync(self.path, "game", "provider-target", {"include": []}, desired, now=2)
        self.assertEqual(policy_sync_intent(self.path, "game"), {
            "sync_id": sync_id, "target_key": "provider-target", "expected_policy": {"include": []}, "desired_policy": desired,
        })
        with self.assertRaises(sqlite3.IntegrityError):
            prepare_policy_sync(self.path, "game", "other", {}, {}, now=3)
        with self.assertRaises(StateError):
            mark_policy_synced(self.path, "game", {"a@example.test"}, now=3, sync_id="wrong")
        self.assertEqual(policy_email_sets(self.path, "game"), (set(), {"a@example.test"}))
        output = self.path.with_name("backup.sqlite3")
        backup_state(self.path, output)
        self.assertEqual(policy_sync_intent(output, "game"), policy_sync_intent(self.path, "game"))
        mark_policy_synced(self.path, "game", {"a@example.test"}, now=4, sync_id=sync_id)
        self.assertIsNone(policy_sync_intent(self.path, "game"))
        self.assertIsNotNone(policy_sync_intent(output, "game"))
        self.assertEqual(policy_email_sets(self.path, "game"), ({"a@example.test"}, {"a@example.test"}))

    def test_invites_are_hashed_reusable_scoped_expiring_and_revocable(self):
        initialize_state(self.path)
        invite, code = create_invite(self.path, "game", expires_at=200, now=100)
        self.assertRegex(code, r"^[A-Za-z0-9_-]{32}$")
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT * FROM invites").fetchone()
        self.assertEqual(row, (invite, "game", hashlib.sha256(code.encode("utf-8")).hexdigest(), 200, 100, None))
        for _ in range(2):
            self.assertEqual(verify_invite(self.path, "game", code, now=199), invite)
        for app, value, now in (("other", code, 100), ("game", code + "x", 100), ("game", code, 200)):
            self.assertIsNone(verify_invite(self.path, app, value, now=now))
        revoke_invite(self.path, "other", invite, now=110)
        self.assertEqual(verify_invite(self.path, "game", code, now=111), invite)
        record_enrollment_pending(self.path, "game", "member@example.test", invite, now=111)
        mark_policy_synced(self.path, "game", {"member@example.test"}, now=112)
        revoke_invite(self.path, "game", invite, now=120)
        self.assertIsNone(verify_invite(self.path, "game", code, now=121))
        self.assertEqual(policy_email_sets(self.path, "game"), ({"member@example.test"}, {"member@example.test"}))

    def test_pending_enrollment_is_normalized_idempotent_and_only_synced_rows_transition(self):
        initialize_state(self.path)
        self.assertEqual(record_enrollment_pending(self.path, "game", "A@EXAMPLE.TEST", "i", now=1), "pending")
        self.assertEqual(record_enrollment_pending(self.path, "game", "a@example.test", "i", now=2), "pending")
        record_enrollment_pending(self.path, "game", "b@example.test", "i", now=2)
        self.assertEqual(policy_email_sets(self.path, "game"), (set(), {"a@example.test", "b@example.test"}))
        mark_policy_synced(self.path, "game", {"a@example.test"}, now=3)
        self.assertEqual(record_enrollment_pending(self.path, "game", "A@example.test", "other", now=4), "applied")
        self.assertEqual(policy_email_sets(self.path, "game"), ({"a@example.test"}, {"a@example.test", "b@example.test"}))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT created_at, updated_at, invite_id FROM enrollments WHERE email LIKE 'a%'").fetchone(), (1, 3, "i"))

    def test_blocking_existing_pending_and_future_members_is_sticky_and_app_scoped(self):
        initialize_state(self.path)
        record_enrollment_pending(self.path, "game", "applied@example.test", "i", now=1)
        mark_policy_synced(self.path, "game", {"applied@example.test"}, now=2)
        record_enrollment_pending(self.path, "game", "pending@example.test", "i", now=2)
        for email in ("applied@example.test", "pending@example.test", "future@example.test"):
            block_member(self.path, "game", email.upper(), now=3)
            block_member(self.path, "game", email, now=4)
            self.assertEqual(record_enrollment_pending(self.path, "game", email, "new", now=5), "blocked")
            self.assertEqual(record_enrollment_pending(self.path, "other", email, "i", now=5), "pending")
        self.assertEqual(policy_email_sets(self.path, "game"), ({"applied@example.test"}, set()))
        mark_policy_synced(self.path, "game", {"applied@example.test"}, now=6)
        self.assertEqual(policy_email_sets(self.path, "game"), ({"applied@example.test"}, set()))
        mark_policy_synced(self.path, "game", set(), now=7)
        self.assertEqual(policy_email_sets(self.path, "game"), (set(), set()))
        self.assertEqual(record_enrollment_pending(self.path, "game", "applied@example.test", "new", now=8), "blocked")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT DISTINCT status FROM enrollments WHERE app_id = 'game'").fetchall(), [("revoked",)])

    def test_join_limits_are_per_app_and_global_per_ip_and_reset_each_minute(self):
        initialize_state(self.path)
        for _ in range(5):
            self.assertTrue(take_join_attempt(self.path, "a", "192.0.2.1", 120))
        self.assertFalse(take_join_attempt(self.path, "a", "192.0.2.1", 120))
        for _ in range(4):
            self.assertTrue(take_join_attempt(self.path, "b", "192.0.2.1", 120))
        self.assertFalse(take_join_attempt(self.path, "c", "192.0.2.1", 120))
        self.assertTrue(take_join_attempt(self.path, "a", "192.0.2.2", 120))
        self.assertTrue(take_join_attempt(self.path, "a", "192.0.2.1", 180))

    def test_join_limits_are_atomic_under_concurrent_attempts(self):
        initialize_state(self.path)
        with ThreadPoolExecutor(max_workers=8) as workers:
            allowed = list(workers.map(lambda _: take_join_attempt(self.path, "a", "192.0.2.1", 120), range(20)))
        self.assertEqual(sum(allowed), 5)

    def test_backup_requires_private_destination_parent(self):
        initialize_state(self.path)
        directory = self.path.parent / "backup"
        directory.mkdir(mode=0o755)
        output = directory / "state.sqlite3"
        with self.assertRaises(StateError):
            backup_state(self.path, output)
        self.assertFalse(output.exists())
        directory.chmod(0o700)
        link = self.path.parent / "backup-link"
        link.symlink_to(directory, target_is_directory=True)
        with self.assertRaises(StateError):
            backup_state(self.path, link / "state.sqlite3")
        self.assertFalse(output.exists())
        with patch("access_gateway.state.os.geteuid", return_value=directory.stat().st_uid + 1):
            with self.assertRaises(StateError):
                backup_state(self.path, output)

    def test_failed_backup_removes_partial_output(self):
        initialize_state(self.path)
        output = self.path.with_name("backup.sqlite3")
        source = sqlite3.connect(self.path)
        with patch("access_gateway.state.sqlite3.connect", side_effect=[source, sqlite3.OperationalError("failure")]):
            with self.assertRaises(sqlite3.OperationalError):
                backup_state(self.path, output)
        self.assertFalse(output.exists())
        backup_state(self.path, output)
        self.assertEqual(session_version(output, "family-game"), 1)

    def test_state_operations_do_not_create_missing_source(self):
        output = self.path.with_name("backup.sqlite3")
        with self.assertRaises(FileNotFoundError):
            backup_state(self.path, output)
        with self.assertRaises(FileNotFoundError):
            revoke_sessions(self.path, "family-game")
        self.assertFalse(self.path.exists())
        self.assertFalse(output.exists())

    def test_state_operations_reject_unsafe_or_uninitialized_sources(self):
        initialize_state(self.path)
        output = self.path.with_name("backup.sqlite3")
        link = self.path.with_name("link.sqlite3")
        link.symlink_to(self.path)
        for operation in (lambda path: backup_state(path, output), lambda path: revoke_sessions(path, "family-game")):
            with self.assertRaises(StateError):
                operation(link)
            self.path.chmod(0o644)
            with self.assertRaises(StateError):
                operation(self.path)
            self.path.chmod(0o600)
            hardlink = self.path.with_name("hardlink.sqlite3")
            hardlink.hardlink_to(self.path)
            with self.assertRaises(StateError):
                operation(self.path)
            hardlink.unlink()
            self.path.parent.chmod(0o755)
            with self.assertRaises(StateError):
                operation(self.path)
            self.path.parent.chmod(0o700)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA user_version = 99")
        for operation in (lambda: backup_state(self.path, output), lambda: revoke_sessions(self.path, "family-game")):
            with self.assertRaises(StateError):
                operation()
        self.assertFalse(output.exists())
