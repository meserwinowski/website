import html
import os
import re
import sqlite3
import stat
from hashlib import sha256
from hmac import compare_digest
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from secrets import token_urlsafe
from time import time
from typing import Iterable
from urllib.parse import unquote, urlencode

from flask import Flask, abort, g, make_response, redirect, render_template, request
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.security import check_password_hash

from .owner import SESSION_KEY_PATTERN as _SESSION_KEY
from .registry import MAX_SESSION_DAYS, SharedPassword, load_registry
from .state import StateError, session_version, take_login_attempt


_SESSION_COOKIE = "__Host-website-access"
_CSRF_COOKIE = "__Host-website-access-csrf"
_CSRF_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_PASSWORD_HASH = re.compile(r"scrypt:32768:8:1\$[A-Za-z0-9]{16}\$[0-9a-f]{128}")
_DAY = 86400
_ACCESS_PREFIX = "/_access"
_FORM_SLOT = '<template id="access-password-form"></template>'
_HOST_SLOT = '<template id="access-hostname"></template>'


def _read_secret(directory: Path, ref: str) -> str:
    try:
        fd = os.open(directory / ref, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
            ):
                raise ValueError("gateway secret files must be owner-only regular files")
            return file.read(257).decode("ascii").removesuffix("\n")
    except (OSError, UnicodeError) as error:
        raise ValueError("cannot read gateway secret") from error


def _ip(value: str | None):
    try:
        parsed = ip_address(value)
    except ValueError:
        return None
    if isinstance(parsed, IPv6Address):
        if parsed.scope_id:
            return None
        return parsed.ipv4_mapped or parsed
    return parsed


def _next_path(value: str) -> str:
    decoded = unquote(value)
    if (
        not value.startswith("/")
        or decoded.startswith("//")
        or "\\" in decoded
        or any(ord(char) < 32 or ord(char) == 127 for char in decoded)
    ):
        return "/"
    return value


def _cookie(response, name: str, value: str, max_age: int, same_site: str):
    response.set_cookie(name, value, max_age=max_age, secure=True, httponly=True, samesite=same_site, path="/")


def _form(next_path: str, *, invalid: bool = False, page: str | None = None):
    csrf = request.cookies.get(_CSRF_COOKIE, "")
    new_token = not _CSRF_TOKEN.fullmatch(csrf)
    if new_token:
        csrf = token_urlsafe(32)
    fields = dict(csrf=csrf, next_path=next_path, invalid=invalid, login_path=g.get("login_path", "/login"))
    if page is None:
        g.style_nonce = token_urlsafe(24)
        rendered = render_template("password.html", **fields, hostname=g.access_host, style_nonce=g.style_nonce)
    else:
        g.branded_login = True
        rendered = page.replace(_HOST_SLOT, html.escape(g.access_host, quote=True))
        rendered = rendered.replace(_FORM_SLOT, render_template("password-form.html", **fields), 1)
    response = make_response(rendered, 401 if invalid else 200)
    if new_token:
        _cookie(response, _CSRF_COOKIE, csrf, 3600, "Strict")
    return response


def _check_csrf() -> None:
    origin = request.headers.get("Origin")
    if origin is not None and origin != f"https://{g.access_host}":
        abort(403)
    cookie = request.cookies.get(_CSRF_COOKIE, "")
    token = request.form.get("csrf", "")
    if not (_CSRF_TOKEN.fullmatch(cookie) and _CSRF_TOKEN.fullmatch(token) and compare_digest(cookie, token)):
        abort(403)


def create_app(
    registry_path: Path, secrets_dir: Path, state_path: Path, trusted_proxies: Iterable[str],
    *, login_page_path: Path | None = None,
) -> Flask:
    """Create the password gateway; route to it only from a private ingress."""
    proxies = tuple(trusted_proxies)
    # Waitress sets REMOTE_ADDR to the literal "localhost" on Unix sockets.
    unix_only = proxies == ("unix",)
    peers = frozenset(_ip(value) for value in proxies)
    if not unix_only and (not peers or None in peers):
        raise ValueError("configure at least one valid trusted ingress IP")
    registry = load_registry(registry_path)
    credentials = {}
    used_keys = set()
    for app in registry.apps.values():
        if not app.enabled or not isinstance(app.auth, SharedPassword):
            continue
        if app.access and app.access.tailscale == "blocked" and app.access.internet not in ("password", "both"):
            continue
        password_hash = _read_secret(secrets_dir, app.auth.password_hash_ref)
        key = _read_secret(secrets_dir, app.auth.session_key_ref)
        if not _PASSWORD_HASH.fullmatch(password_hash) or not _SESSION_KEY.fullmatch(key):
            raise ValueError("invalid password hash or signing key format")
        if key in used_keys:
            raise ValueError("signing keys cannot be shared across apps")
        used_keys.add(key)
        credentials[app.app_id] = (password_hash, key)
        session_version(state_path, app.app_id)

    login_page = login_page_path.read_text(encoding="utf-8") if login_page_path is not None else None
    if login_page is not None and login_page.count(_FORM_SLOT) != 1:
        raise ValueError("the login page must contain exactly one password form slot")
    gateway = Flask(__name__, static_folder=None)
    gateway.config.update(MAX_CONTENT_LENGTH=16 * 1024, MAX_FORM_MEMORY_SIZE=16 * 1024)

    @gateway.before_request
    def select_app():
        if unix_only:
            if request.remote_addr != "localhost":
                abort(403)
        elif _ip(request.remote_addr) not in peers:
            abort(403)
        hostname = request.headers.get("X-Access-Host", "")
        uri = request.headers.get("X-Access-URI", "")
        channel = request.headers.get("X-Access-Channel", "")
        app = registry.enabled_route(hostname, uri)
        if app is None:
            abort(403 if request.endpoint == "verify" and channel else 404)
        if app.access:
            check = app.access.check(channel)
            if check == "blocked":
                abort(403)
            if check == "cloudflare":
                if request.endpoint != "verify":
                    abort(404)
                return "", 204
        elif channel not in ("", "tailscale"):
            abort(403)
        if app.app_id not in credentials:
            abort(404)
        if request.endpoint == "login" and request.path != app.login_path:
            abort(404)
        g.access_app = app
        g.access_host = hostname
        g.login_path = app.login_path
        g.session_cookie = _SESSION_COOKIE if app.path == "/" else f"{_SESSION_COOKIE}.{app.app_id}"
        g.password_hash, key = credentials[app.app_id]
        scope = "" if app.path == "/" else f":{app.path}"
        g.signer = URLSafeTimedSerializer(
            key, salt=f"website-access-session:{app.app_id}:{hostname}{scope}", signer_kwargs={"digest_method": sha256}
        )

    @gateway.after_request
    def restrict_response(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        if style_nonce := g.get("style_nonce"):
            response.headers["Content-Security-Policy"] += f"; style-src 'nonce-{style_nonce}'"
        elif g.get("branded_login"):
            response.headers["Content-Security-Policy"] += "; style-src 'self'; script-src 'self'; font-src 'self'; img-src 'self'"
        # no-referrer makes browsers send Origin: null on HTML form POSTs.
        response.headers["Referrer-Policy"] = "strict-origin"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @gateway.errorhandler(StateError)
    @gateway.errorhandler(sqlite3.Error)
    @gateway.errorhandler(OSError)
    def state_unavailable(_error):
        return "Access service unavailable.", 503

    def destination(value: str) -> str:
        path = _next_path(value)
        if registry.enabled_route(g.access_host, path) is not g.access_app:
            return g.access_app.path
        return path

    @gateway.get(f"{_ACCESS_PREFIX}/sign-in-redirect")
    def sign_in_redirect():
        return_uri = destination(request.headers.get("X-Access-Return-URI", "/"))
        query = urlencode({"next": return_uri})
        return redirect(f"https://{g.access_host}{g.login_path}?{query}", 303)

    @gateway.route("/<path:prefix>/login", methods=["GET", "POST"])
    @gateway.route("/login", methods=["GET", "POST"])
    def login(prefix=None):
        if request.method != "POST":
            return _form(destination(request.args.get("next", "/")), page=login_page)
        if request.mimetype != "application/x-www-form-urlencoded":
            abort(415)
        if request.form.get("intent") == "sign-out":
            # A static app cannot embed the login CSRF token. Require the exact HTTPS origin.
            if request.headers.get("Origin") != f"https://{g.access_host}":
                abort(403)
            response = redirect(f"https://{g.access_host}{g.login_path}", 303)
            response.delete_cookie(g.session_cookie, path="/", secure=True, httponly=True, samesite="Lax")
            return response
        _check_csrf()
        client = _ip(request.headers.get("X-Access-Client-IP"))
        if client is None:
            abort(403)
        app = g.access_app
        if not take_login_attempt(state_path, app.app_id, str(client), int(time())):
            abort(429)
        next_path = destination(request.form.get("next", "/"))
        password = request.form.get("password", "")
        if (
            not password
            or len(password.encode("utf-8")) > 1024
            or not check_password_hash(g.password_hash, password)
        ):
            return _form(next_path, invalid=True, page=login_page)
        version = session_version(state_path, app.app_id)
        token = g.signer.dumps([version, app.session_days])
        response = redirect(f"https://{g.access_host}{next_path}", 303)
        _cookie(response, g.session_cookie, token, app.session_days * _DAY, "Lax")
        return response

    @gateway.get(f"{_ACCESS_PREFIX}/verify")
    def verify():
        token = request.cookies.get(g.session_cookie)
        if not token:
            return "", 401
        try:
            claims, issued_at = g.signer.loads(token, return_timestamp=True)
        except BadData:
            return "", 401
        if not isinstance(claims, list) or len(claims) != 2 or any(type(value) is not int for value in claims):
            return "", 401
        version, issued_days = claims
        app = g.access_app
        age = time() - issued_at.timestamp()
        if not 0 <= age < min(issued_days, app.session_days, MAX_SESSION_DAYS) * _DAY:
            return "", 401
        return ("", 204) if version == session_version(state_path, app.app_id) else ("", 401)

    return gateway
