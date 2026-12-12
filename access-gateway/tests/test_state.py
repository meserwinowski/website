import sqlite3
import stat
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from access_gateway.state import StateError, initialize_state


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
