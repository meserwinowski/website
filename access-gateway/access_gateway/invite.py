"""Public invite redemption, isolated from the shared-password gateway."""

import sqlite3
from hmac import compare_digest
from pathlib import Path
from secrets import token_urlsafe
from time import time
from typing import Iterable

from flask import Flask, abort, g, make_response, render_template, request

from .cloudflare import (
    API_BASE_URL, EMPTY_POLICY_EMAIL, CloudflareError, normalize_email, sync_policy, validate_api_base_url,
)
from .password import _CSRF_TOKEN, _ip
from .registry import CloudflareInvite, _hostname, load_registry
from .state import StateError, record_enrollment_pending, take_join_attempt, verify_invite


_CSRF_COOKIE = "__Host-website-access-join-csrf"
_DENIED = "Enrollment not permitted."


def create_invite_app(
    registry_path: Path, secrets_dir: Path, state_path: Path, trusted_proxies: Iterable[str],
    *, join_host: str, api_base_url: str = API_BASE_URL, timeout: float = 10.0,
) -> Flask:
    peers = frozenset(_ip(value) for value in trusted_proxies)
    if not peers or None in peers:
        raise ValueError("configure at least one valid trusted ingress IP")
    _hostname(join_host, "join_host")
    base = validate_api_base_url(api_base_url)
    registry = load_registry(registry_path)
    gateway = Flask(__name__, static_folder=None)
    gateway.config.update(MAX_CONTENT_LENGTH=16 * 1024, MAX_FORM_MEMORY_SIZE=16 * 1024)

    @gateway.before_request
    def select_host():
        if _ip(request.remote_addr) not in peers:
            abort(403)
        if request.headers.get("X-Access-Host") != join_host:
            abort(404)

    @gateway.after_request
    def restrict_response(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        if nonce := g.get("style_nonce"):
            response.headers["Content-Security-Policy"] += f"; style-src 'nonce-{nonce}'"
        response.headers["Referrer-Policy"] = "strict-origin"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @gateway.errorhandler(CloudflareError)
    @gateway.errorhandler(StateError)
    @gateway.errorhandler(sqlite3.Error)
    @gateway.errorhandler(OSError)
    def unavailable(_error):
        return "Access service unavailable.", 503

    @gateway.route("/join", methods=["GET", "POST"])
    def join():
        if request.method != "POST":
            csrf = request.cookies.get(_CSRF_COOKIE, "")
            new_token = not _CSRF_TOKEN.fullmatch(csrf)
            if new_token:
                csrf = token_urlsafe(32)
            g.style_nonce = token_urlsafe(24)
            response = make_response(render_template("join.html", csrf=csrf, style_nonce=g.style_nonce))
            if new_token:
                response.set_cookie(
                    _CSRF_COOKIE, csrf, max_age=3600, secure=True, httponly=True, samesite="Strict", path="/",
                )
            return response

        if request.mimetype != "application/x-www-form-urlencoded":
            abort(415)
        origin = request.headers.get("Origin")
        if origin is not None and origin != f"https://{join_host}":
            abort(403)
        cookie, csrf = request.cookies.get(_CSRF_COOKIE, ""), request.form.get("csrf", "")
        if not (_CSRF_TOKEN.fullmatch(cookie) and _CSRF_TOKEN.fullmatch(csrf) and compare_digest(cookie, csrf)):
            abort(403)
        client = _ip(request.headers.get("X-Access-Client-IP"))
        if client is None:
            abort(403)
        app_id = request.form.get("app_id", "")
        now = int(time())
        if not take_join_attempt(state_path, app_id, str(client), now):
            abort(429)
        app = registry.enabled_app(app_id)
        email = normalize_email(request.form.get("email", ""))
        if app is None or not isinstance(app.auth, CloudflareInvite) or email is None or email == EMPTY_POLICY_EMAIL:
            return _DENIED, 403
        invite_id = verify_invite(state_path, app_id, request.form.get("invite_code", ""), now=now)
        if invite_id is None:
            return _DENIED, 403
        status = record_enrollment_pending(state_path, app_id, email, invite_id, now=now)
        if status == "blocked":
            return _DENIED, 403
        if status != "applied":
            sync_policy(app, secrets_dir, state_path, api_base_url=base, timeout=timeout)
        # Chromium applies the submitting page's form-action to the entire HTTP
        # redirect chain, including Cloudflare's external sign-in hostname. A
        # fresh document navigation avoids that restriction without widening CSP.
        g.style_nonce = token_urlsafe(24)
        return render_template("joined.html", destination=f"https://{app.hostname}/", style_nonce=g.style_nonce)

    return gateway
