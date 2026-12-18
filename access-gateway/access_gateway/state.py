import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path


class StateError(ValueError):
    pass


SCHEMA_VERSION = 2
LOGIN_WINDOW = 60
LOGIN_LIMIT = 5


def _check_private_directory(path: Path) -> None:
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) != 0o700:
        raise StateError("state database needs a private directory owned by the current user")


def _check_private_file(path: Path) -> None:
    existing = path.lstat()
    if (
        not stat.S_ISREG(existing.st_mode)
        or existing.st_uid != os.geteuid()
        or stat.S_IMODE(existing.st_mode) != 0o600
        or existing.st_nlink != 1
    ):
        raise StateError("state database must be a private regular file owned by the current user")


def _schema_version(db: sqlite3.Connection) -> int:
    return db.execute("PRAGMA user_version").fetchone()[0]


@contextmanager
def _open_state(path: Path, *, writable: bool = False):
    _check_private_directory(path)
    _check_private_file(path)
    mode = "rw" if writable else "ro"
    with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode={mode}", uri=True)) as db:
        if _schema_version(db) != SCHEMA_VERSION:
            raise StateError("state database needs initialization or migration")
        yield db


def initialize_state(path: Path) -> None:
    _check_private_directory(path)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        _check_private_file(path)
    else:
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)

    with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        version = _schema_version(db)
        if version == 0:
            if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                raise StateError("unrecognized state schema; refusing to reinitialize")
            db.execute(
                """
                CREATE TABLE app_sessions (
                    app_id TEXT PRIMARY KEY NOT NULL,
                    session_version INTEGER NOT NULL DEFAULT 1 CHECK (session_version > 0)
                ) STRICT
                """
            )
        elif version not in {1, SCHEMA_VERSION}:
            raise StateError("unrecognized state schema; refusing to reinitialize")
        db.execute("SELECT app_id, session_version FROM app_sessions LIMIT 0")
        if version < 2:
            db.execute(
                """
                CREATE TABLE login_attempts (
                    app_id TEXT NOT NULL,
                    client_ip TEXT NOT NULL,
                    window INTEGER NOT NULL,
                    attempts INTEGER NOT NULL,
                    PRIMARY KEY (app_id, client_ip)
                ) STRICT
                """
            )
            db.execute("CREATE INDEX login_attempts_window ON login_attempts (window)")
            db.execute("PRAGMA user_version = 2")
        db.execute("SELECT app_id, client_ip, window, attempts FROM login_attempts LIMIT 0")


def session_version(path: Path, app_id: str) -> int:
    with _open_state(path) as db:
        row = db.execute("SELECT session_version FROM app_sessions WHERE app_id = ?", (app_id,)).fetchone()
        return row[0] if row else 1


def revoke_sessions(path: Path, app_id: str) -> int:
    with _open_state(path, writable=True) as db, db:
        db.execute("BEGIN IMMEDIATE")
        return db.execute(
            """
            INSERT INTO app_sessions (app_id, session_version) VALUES (?, 2)
            ON CONFLICT (app_id) DO UPDATE SET session_version = session_version + 1
            RETURNING session_version
            """,
            (app_id,),
        ).fetchone()[0]


def backup_state(path: Path, output: Path) -> None:
    with _open_state(path) as source:
        _check_private_directory(output)
        fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with closing(sqlite3.connect(f"{output.absolute().as_uri()}?mode=rw", uri=True)) as destination:
                source.backup(destination)
            os.fsync(fd)
        except BaseException:
            output.unlink()
            raise
        finally:
            os.close(fd)


def take_login_attempt(path: Path, app_id: str, client_ip: str, now: int) -> bool:
    window = now // LOGIN_WINDOW
    with _open_state(path, writable=True) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM login_attempts WHERE window < ?", (window,))
        return bool(
            db.execute(
                """
                INSERT INTO login_attempts (app_id, client_ip, window, attempts)
                VALUES (?, ?, ?, 1)
                ON CONFLICT (app_id, client_ip)
                DO UPDATE SET attempts = attempts + 1
                WHERE attempts < ?
                """,
                (app_id, client_ip, window, LOGIN_LIMIT),
            ).rowcount
        )
