import getpass
import os
import re
import secrets
import stat
import sys
import warnings
from contextlib import contextmanager
from pathlib import Path

from .registry import RegistryError, SharedPassword, load_registry


SESSION_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{43,128}")


class OwnerError(ValueError):
    pass


def shared_password_app(registry_path: Path, app_id: str):
    registry = load_registry(registry_path)
    app = registry.apps.get(app_id)
    if app is None or not isinstance(app.auth, SharedPassword):
        raise RegistryError("APP_ID must identify a shared-password app in the registry")
    return registry, app


@contextmanager
def _secrets_directory(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise OwnerError("secrets directory must be mode 0700 and owned by the current user")
        yield fd
    finally:
        os.close(fd)


def _check_secret(info) -> None:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise OwnerError("secret must be an owner-only regular file without links")


def _check_target(directory: int, ref: str) -> None:
    try:
        info = os.stat(ref, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return
    _check_secret(info)


def _write_secret(directory: int, ref: str, value: str) -> None:
    _check_target(directory, ref)
    temporary = f".access-secret-{secrets.token_urlsafe(16)}"
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as file:
            os.fchmod(file.fileno(), 0o600)
            file.write(value + "\n")
            file.flush()
            os.fsync(file.fileno())
        _check_target(directory, ref)
        os.replace(temporary, ref, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def _password(password_stdin: bool) -> str:
    if password_stdin:
        password = sys.stdin.readline(1026).removesuffix("\n")
    else:
        # Refuse getpass's echoing fallback when no terminal is available.
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                password = getpass.getpass("Password: ")
                confirmation = getpass.getpass("Confirm password: ")
            except getpass.GetPassWarning:
                raise OwnerError("a terminal is required; use --password-stdin for a single input line") from None
        if password != confirmation:
            raise OwnerError("password confirmation does not match")
    if not password or len(password.encode("utf-8")) > 1024:
        raise OwnerError("password must contain 1 to 1024 UTF-8 bytes")
    return password


def set_password(registry_path: Path, secrets_dir: Path, app_id: str, *, password_stdin: bool = False) -> None:
    from werkzeug.security import generate_password_hash

    _, app = shared_password_app(registry_path, app_id)
    with _secrets_directory(secrets_dir) as directory:
        _check_target(directory, app.auth.password_hash_ref)
        password = _password(password_stdin)
        password_hash = generate_password_hash(password, method="scrypt:32768:8:1")
        _write_secret(directory, app.auth.password_hash_ref, password_hash)


def rotate_key(registry_path: Path, secrets_dir: Path, app_id: str) -> None:
    registry, app = shared_password_app(registry_path, app_id)
    with _secrets_directory(secrets_dir) as directory:
        _check_target(directory, app.auth.session_key_ref)
        used_keys = set()
        for other in registry.apps.values():
            if not isinstance(other.auth, SharedPassword):
                continue
            try:
                fd = os.open(
                    other.auth.session_key_ref, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory,
                )
            except FileNotFoundError:
                continue
            with os.fdopen(fd, "rb") as file:
                _check_secret(os.fstat(file.fileno()))
                try:
                    key = file.read(257).decode("ascii").removesuffix("\n")
                except UnicodeError:
                    raise OwnerError("invalid existing signing key format") from None
                if not SESSION_KEY_PATTERN.fullmatch(key):
                    raise OwnerError("invalid existing signing key format")
                used_keys.add(key)
        key = secrets.token_urlsafe(32)
        while key in used_keys:
            key = secrets.token_urlsafe(32)
        _write_secret(directory, app.auth.session_key_ref, key)
