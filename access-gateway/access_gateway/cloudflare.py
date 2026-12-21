"""Single-writer synchronization of dedicated GA Access reusable policies (stdlib only)."""

import http.client
import json
import os
import re
import stat
from pathlib import Path
from time import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .registry import App, CloudflareInvite
from .state import mark_policy_synced, policy_email_sets, policy_lock


API_BASE_URL = "https://api.cloudflare.com/client/v4"
_LOCAL = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_METADATA = (
    "name", "decision", "session_duration", "approval_required", "isolation_required",
    "purpose_justification_required", "purpose_justification_prompt", "mfa_config",
)


class CloudflareError(ValueError):
    pass


class PolicyDriftError(CloudflareError):
    pass


def normalize_email(value: str) -> str | None:
    """Accept ASCII dot-atom mailboxes on DNS domains, never display names or quoted forms."""
    if not value.isascii() or len(value) > 254 or value.count("@") != 1:
        return None
    local, domain = value.lower().split("@")
    labels = domain.split(".")
    if (
        not 1 <= len(local) <= 64
        or not _LOCAL.fullmatch(local)
        or len(labels) < 2
        or not all(_LABEL.fullmatch(label) for label in labels)
        or not labels[-1][0].isalpha()
    ):
        return None
    return f"{local}@{domain}"


def _read_token(directory: Path, ref: str) -> str:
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
                raise CloudflareError("cannot safely read Cloudflare credential")
            raw = file.read(4097)
        token = raw.decode("ascii").removesuffix("\n")
        if len(raw) > 4096 or not token or any(ord(char) < 33 or ord(char) > 126 for char in token):
            raise CloudflareError("cannot safely read Cloudflare credential")
        return token
    except (OSError, UnicodeError):
        raise CloudflareError("cannot safely read Cloudflare credential") from None


def validate_api_base_url(value: str) -> str:
    try:
        parts = urlsplit(value)
        valid = (
            parts.hostname
            and (parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in {"127.0.0.1", "localhost"}))
            and parts.username is None and parts.password is None
            and not parts.query and not parts.fragment
            and not any(ord(char) < 33 or ord(char) > 126 for char in value)
        )
        parts.port  # Validate the optional port too.
    except ValueError:
        valid = False
    if not valid:
        raise CloudflareError("invalid Cloudflare API base URL")
    return value.rstrip("/")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward an Authorization header to a redirect target.
        return None


def _request(url: str, token: str, *, timeout: float, payload=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = Request(
        url, data=data, method="GET" if data is None else "PUT",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise CloudflareError("Cloudflare request failed")
        body = json.loads(raw)
        if not isinstance(body, dict) or body.get("success") is not True or not isinstance(body.get("result"), dict):
            raise CloudflareError("Cloudflare request failed")
        return body["result"]
    except HTTPError as error:
        error.close()
        raise CloudflareError("Cloudflare request failed") from None
    except (OSError, URLError, http.client.HTTPException, ValueError, RecursionError):
        # Remote bodies, URLs, credentials and provider exception messages are never exposed.
        raise CloudflareError("Cloudflare request failed") from None


def _remote_emails(policy) -> set[str]:
    if (
        policy.get("decision") != "allow"
        or type(policy.get("app_count")) is not int
        or not 0 <= policy["app_count"] <= 1
        or policy.get("exclude", []) != [] or policy.get("require", []) != []
        or not isinstance(policy.get("include"), list)
    ):
        raise PolicyDriftError("Cloudflare policy does not match managed policy invariants")
    emails = set()
    for rule in policy["include"]:
        if (
            not isinstance(rule, dict) or rule.keys() != {"email"}
            or not isinstance(rule["email"], dict) or rule["email"].keys() != {"email"}
            or not isinstance(rule["email"]["email"], str)
        ):
            raise PolicyDriftError("Cloudflare policy contains unmanaged rules")
        email = normalize_email(rule["email"]["email"])
        if email is None:
            raise PolicyDriftError("Cloudflare policy contains unmanaged rules")
        emails.add(email)
    return emails


def sync_policy(
    app: App, secrets_dir: Path, state_path: Path, *, api_base_url: str = API_BASE_URL, timeout: float = 10.0,
) -> None:
    if not isinstance(app.auth, CloudflareInvite):
        raise CloudflareError("app does not use Cloudflare enrollment")
    base = validate_api_base_url(api_base_url)
    with policy_lock(state_path, app.app_id):
        token = _read_token(secrets_dir, app.auth.api_token_ref)
        expected, desired = policy_email_sets(state_path, app.app_id)
        account = f"{base}/accounts/{app.auth.account_id}/access"
        remote_app = _request(f"{account}/apps/{app.auth.application_id}", token, timeout=timeout)
        if "policies" in remote_app:
            policies = remote_app["policies"]
            if not isinstance(policies, list) or not any(
                policy == app.auth.policy_id or (isinstance(policy, dict) and policy.get("id") == app.auth.policy_id)
                for policy in policies
            ):
                raise PolicyDriftError("Cloudflare policy is not attached to its application")
        url = f"{account}/policies/{app.auth.policy_id}"
        policy = _request(url, token, timeout=timeout)
        if _remote_emails(policy) != expected:
            raise PolicyDriftError("Cloudflare policy differs from local enrollment state")
        if desired != expected:
            payload = {key: policy[key] for key in _METADATA if key in policy}
            payload.update(include=[{"email": {"email": email}} for email in sorted(desired)], exclude=[], require=[])
            _request(url, token, timeout=timeout, payload=payload)
        mark_policy_synced(state_path, app.app_id, desired, now=int(time()))
