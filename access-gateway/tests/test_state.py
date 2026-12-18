import sqlite3
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from access_gateway.state import StateError, backup_state, initialize_state, revoke_sessions, session_version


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
                self.assertEqual(backup.execute("PRAGMA user_version").fetchone(), (2,))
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
