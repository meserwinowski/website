import fcntl
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import stat
import threading
from contextlib import closing, contextmanager
from pathlib import Path


class StateError(ValueError):
    pass


SCHEMA_VERSION = 4
LOGIN_WINDOW = 60
LOGIN_LIMIT = 5
JOIN_WINDOW = 60
JOIN_APP_LIMIT = 5
JOIN_IP_LIMIT = 10
_POLICY_LOCKS = {}
_POLICY_LOCKS_GUARD = threading.Lock()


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


@contextmanager
def policy_lock(state_path: Path, app_id: str):
    """All policy writers and member blockers share this private lock convention."""
    _check_private_directory(state_path)
    digest = hashlib.sha256(app_id.encode("utf-8")).hexdigest()
    lock_path = state_path.parent / f".cloudflare-{digest}.lock"
    key = str(lock_path.absolute())
    with _POLICY_LOCKS_GUARD:
        lock = _POLICY_LOCKS.setdefault(key, threading.Lock())
    with lock:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                if (
                    not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                ):
                    raise StateError("unsafe Cloudflare policy lock")
                fcntl.flock(file, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(file, fcntl.LOCK_UN)
        except OSError:
            raise StateError("cannot lock Cloudflare policy") from None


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
        elif version not in {1, 2, 3, SCHEMA_VERSION}:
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
        db.execute("SELECT app_id, client_ip, window, attempts FROM login_attempts LIMIT 0")
        if version < 3:
            db.execute(
                """
                CREATE TABLE invites (
                    invite_id TEXT PRIMARY KEY NOT NULL,
                    app_id TEXT NOT NULL,
                    code_hash TEXT NOT NULL UNIQUE,
                    expires_at INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    revoked_at INTEGER
                ) STRICT
                """
            )
            db.execute(
                """
                CREATE TABLE enrollments (
                    app_id TEXT NOT NULL,
                    email TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'applied', 'revoked_pending', 'revoked')),
                    invite_id TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (app_id, email)
                ) STRICT
                """
            )
            db.execute(
                """
                CREATE TABLE join_attempts (
                    scope_key TEXT NOT NULL,
                    client_ip TEXT NOT NULL,
                    window INTEGER NOT NULL,
                    attempts INTEGER NOT NULL,
                    PRIMARY KEY (scope_key, client_ip)
                ) STRICT
                """
            )
            db.execute("CREATE INDEX join_attempts_window ON join_attempts (window)")
        db.execute("SELECT invite_id, app_id, code_hash, expires_at, created_at, revoked_at FROM invites LIMIT 0")
        db.execute("SELECT app_id, email, status, invite_id, created_at, updated_at FROM enrollments LIMIT 0")
        db.execute("SELECT scope_key, client_ip, window, attempts FROM join_attempts LIMIT 0")
        if version < 4:
            db.execute(
                """
                CREATE TABLE policy_sync_intents (
                    app_id TEXT PRIMARY KEY NOT NULL,
                    sync_id TEXT NOT NULL UNIQUE,
                    target_key TEXT NOT NULL,
                    expected_policy TEXT NOT NULL,
                    desired_policy TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                ) STRICT
                """
            )
        db.execute(
            "SELECT app_id, sync_id, target_key, expected_policy, desired_policy, created_at FROM policy_sync_intents LIMIT 0"
        )
        db.execute("PRAGMA user_version = 4")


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


def create_invite(path: Path, app_id: str, *, expires_at: int, now: int) -> tuple[str, str]:
    invite_id, code = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
    with _open_state(path, writable=True) as db, db:
        db.execute(
            "INSERT INTO invites (invite_id, app_id, code_hash, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
            (invite_id, app_id, digest, expires_at, now),
        )
    return invite_id, code


def revoke_invite(path: Path, app_id: str, invite_id: str, *, now: int) -> None:
    with _open_state(path, writable=True) as db, db:
        db.execute(
            "UPDATE invites SET revoked_at = COALESCE(revoked_at, ?) WHERE app_id = ? AND invite_id = ?",
            (now, app_id, invite_id),
        )


def verify_invite(path: Path, app_id: str, code: str, *, now: int) -> str | None:
    digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
    with _open_state(path) as db:
        row = db.execute(
            """
            SELECT invite_id, code_hash FROM invites
            WHERE app_id = ? AND code_hash = ? AND expires_at > ? AND revoked_at IS NULL
            """,
            (app_id, digest, now),
        ).fetchone()
    matches = hmac.compare_digest(digest, row[1] if row else "0" * 64)
    return row[0] if row and matches else None


def record_enrollment_pending(path: Path, app_id: str, email: str, invite_id: str, *, now: int) -> str:
    with _open_state(path, writable=True) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT status FROM enrollments WHERE app_id = ? AND email = ?", (app_id, email.lower()),
        ).fetchone()
        if row and row[0] in {"revoked", "revoked_pending"}:
            return "blocked"
        if row and row[0] == "applied":
            return "applied"
        db.execute(
            """
            INSERT INTO enrollments (app_id, email, status, invite_id, created_at, updated_at)
            VALUES (?, ?, 'pending', ?, ?, ?)
            ON CONFLICT (app_id, email) DO UPDATE SET invite_id = excluded.invite_id, updated_at = excluded.updated_at
            """,
            (app_id, email.lower(), invite_id, now, now),
        )
        return "pending"


def block_member(path: Path, app_id: str, email: str, *, now: int) -> None:
    # Do not mistake an in-flight pending -> applied PUT for a member who was never applied.
    with policy_lock(path, app_id), _open_state(path, writable=True) as db, db:
        db.execute("BEGIN IMMEDIATE")
        email = email.lower()
        intent = _policy_sync_intent(db, app_id)
        # A previous PUT may have succeeded without a local acknowledgement. Treat
        # its intended members as possibly applied until recovery proves otherwise.
        uncertain = False
        if intent:
            rules = intent["desired_policy"].get("include")
            if not isinstance(rules, list):
                raise StateError("invalid policy sync intent")
            uncertain = {"email": {"email": email}} in rules
        db.execute(
            """
            INSERT INTO enrollments (app_id, email, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (app_id, email) DO UPDATE SET
                status = CASE WHEN status IN ('applied', 'revoked_pending') OR ? THEN 'revoked_pending' ELSE 'revoked' END,
                updated_at = excluded.updated_at
            """,
            (app_id, email, "revoked_pending" if uncertain else "revoked", now, now, uncertain),
        )


def policy_email_sets(path: Path, app_id: str) -> tuple[set[str], set[str]]:
    with _open_state(path) as db:
        rows = db.execute("SELECT email, status FROM enrollments WHERE app_id = ?", (app_id,)).fetchall()
    expected = {email for email, status in rows if status in {"applied", "revoked_pending"}}
    desired = {email for email, status in rows if status in {"pending", "applied"}}
    return expected, desired


def _policy_sync_intent(db, app_id: str):
    row = db.execute(
        "SELECT sync_id, target_key, expected_policy, desired_policy FROM policy_sync_intents WHERE app_id = ?",
        (app_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        expected, desired = json.loads(row[2]), json.loads(row[3])
        if not isinstance(expected, dict) or not isinstance(desired, dict):
            raise ValueError
    except (ValueError, RecursionError):
        raise StateError("invalid policy sync intent") from None
    return dict(sync_id=row[0], target_key=row[1], expected_policy=expected, desired_policy=desired)


def policy_sync_intent(path: Path, app_id: str):
    with _open_state(path) as db:
        return _policy_sync_intent(db, app_id)


def prepare_policy_sync(path: Path, app_id: str, target_key: str, expected_policy, desired_policy, *, now: int) -> str:
    """Commit write intent BEFORE contacting the remote writer; never replace unresolved intent."""
    sync_id = secrets.token_urlsafe(24)
    with _open_state(path, writable=True) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """
            INSERT INTO policy_sync_intents
                (app_id, sync_id, target_key, expected_policy, desired_policy, created_at) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (app_id, sync_id, target_key, json.dumps(expected_policy, sort_keys=True),
             json.dumps(desired_policy, sort_keys=True), now),
        )
    return sync_id


def mark_policy_synced(path: Path, app_id: str, synced_emails, *, now: int, sync_id: str | None = None) -> None:
    synced = set(synced_emails)
    with _open_state(path, writable=True) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if sync_id is not None and not db.execute(
            "SELECT 1 FROM policy_sync_intents WHERE app_id = ? AND sync_id = ?", (app_id, sync_id),
        ).fetchone():
            raise StateError("policy sync intent changed")
        rows = db.execute(
            "SELECT email, status FROM enrollments WHERE app_id = ? AND status IN ('pending', 'revoked_pending')",
            (app_id,),
        ).fetchall()
        for email, status in rows:
            if status == "pending" and email in synced:
                new_status = "applied"
            elif status == "revoked_pending" and email not in synced:
                new_status = "revoked"
            else:
                continue
            db.execute(
                "UPDATE enrollments SET status = ?, updated_at = ? WHERE app_id = ? AND email = ?",
                (new_status, now, app_id, email),
            )
        if sync_id is not None:
            db.execute("DELETE FROM policy_sync_intents WHERE app_id = ? AND sync_id = ?", (app_id, sync_id))


def take_join_attempt(path: Path, app_id: str, client_ip: str, now: int) -> bool:
    window = now // JOIN_WINDOW
    with _open_state(path, writable=True) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM join_attempts WHERE window < ?", (window,))
        allowed = True
        for scope, limit in (("global", JOIN_IP_LIMIT), (f"app:{app_id}", JOIN_APP_LIMIT)):
            # Count both scopes even when one is exhausted; changing app IDs cannot bypass the IP cap.
            changed = db.execute(
                """
                INSERT INTO join_attempts (scope_key, client_ip, window, attempts) VALUES (?, ?, ?, 1)
                ON CONFLICT (scope_key, client_ip) DO UPDATE SET
                    window = excluded.window,
                    attempts = CASE WHEN window = excluded.window THEN attempts + 1 ELSE 1 END
                WHERE window != excluded.window OR attempts < ?
                """,
                (scope, client_ip, window, limit),
            ).rowcount
            allowed = bool(changed) and allowed
        return allowed
