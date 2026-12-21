"""Loopback GA reusable-policy API shared by the client and WSGI tests."""

import json
import socket
import tempfile
import threading
import unittest
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from access_gateway.cloudflare import EMPTY_POLICY_EMAIL, sync_policy
from access_gateway.registry import load_registry
from access_gateway.state import create_invite, initialize_state, record_enrollment_pending


TOKEN = "synthetic-cloudflare-token-not-for-production"
ACCOUNT_PATH = "/client/v4/accounts/example-account/access"
APP_PATH = f"{ACCOUNT_PATH}/apps/example-gallery-application"
POLICY_PATH = f"{ACCOUNT_PATH}/policies/example-gallery-policy"
NOW = 1_800_000_000
DRIFT_CASES = {
    "unexpected email": {"include": [{"email": {"email": "manual@example.test"}}]},
    "everyone": {"include": [{"everyone": {}}]},
    "email domain": {"include": [{"email_domain": {"domain": "example.test"}}]},
    "group": {"include": [{"group": {"id": "external-group"}}]},
    "ip": {"include": [{"ip": {"ip": "192.0.2.1/32"}}]},
    "extra rule key": {"include": [{"email": {"email": "x@example.test"}, "everyone": {}}]},
    "extra email key": {"include": [{"email": {"email": "x@example.test", "extra": True}}]},
    "exclude": {"exclude": [{"everyone": {}}]},
    "require": {"require": [{"everyone": {}}]},
    "shared policy": {"app_count": 2},
    "wrong decision": {"decision": "bypass"},
    "malformed count": {"app_count": True},
    "malformed include": {"include": None},
    "malformed email": {"include": [{"email": {"email": "bad\n@example.test"}}]},
    "unexcluded sentinel": {"include": [{"email": {"email": EMPTY_POLICY_EMAIL}}], "exclude": []},
    "unattached count": {"app_count": 0},
    "wrong policy id": {"id": "another-policy"},
}
for _changes in DRIFT_CASES.values():
    if "include" in _changes:
        _changes.setdefault("exclude", [])


class FakeCloudflare:
    def __init__(self):
        self.application = {"id": "example-gallery-application", "policies": [{"id": "example-gallery-policy"}]}
        self.policy = {
            "id": "example-gallery-policy", "name": "Managed enrollment", "decision": "allow", "app_count": 1,
            "include": [{"email": {"email": EMPTY_POLICY_EMAIL}}],
            "exclude": [{"email": {"email": EMPTY_POLICY_EMAIL}}],
            "require": [], "session_duration": "168h", "approval_required": False,
            "isolation_required": False, "purpose_justification_required": False,
            "purpose_justification_prompt": "Private app", "mfa_config": {"enable": False},
            "created_at": "server-owned", "updated_at": "server-owned",
        }
        self.requests = []
        self.fail_methods = set()
        self.get_policy_hook = None
        self.reply_override = None
        self.redirect_to = None
        self.ignore_put = False
        self.put_reply_override = None
        self.drop_put_response = False
        self.after_put_hook = None
        self.guard = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                self.handle_request()

            def do_PUT(self):
                self.handle_request()

            def handle_request(self):
                payload = None
                if self.command == "PUT":
                    payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with fake.guard:
                    fake.requests.append((self.command, self.path, deepcopy(payload)))
                    if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                        status, result = 401, {}
                    elif self.command in fake.fail_methods:
                        status, result = 503, {"sensitive": "provider error details"}
                    elif self.path == APP_PATH and self.command == "GET":
                        status, result = 200, deepcopy(fake.application)
                    elif self.path == POLICY_PATH:
                        if self.command == "PUT" and not payload.get("include"):
                            status, result = 400, {"error": "at least one Include rule is required"}
                        elif self.command == "PUT":
                            if not fake.ignore_put:
                                fake.policy.update(deepcopy(payload))
                            status, result = 200, deepcopy(fake.policy)
                        else:
                            status, result = 200, deepcopy(fake.policy)
                    else:
                        status, result = 404, {}
                if fake.redirect_to is not None:
                    self.send_response(302)
                    self.send_header("Location", fake.redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == POLICY_PATH and self.command == "GET" and fake.get_policy_hook:
                    fake.get_policy_hook()
                if self.command == "PUT" and status == 200:
                    if fake.after_put_hook:
                        fake.after_put_hook()
                    if fake.put_reply_override is not None:
                        result = deepcopy(fake.put_reply_override)
                    if fake.drop_put_response:
                        self.close_connection = True
                        self.connection.shutdown(socket.SHUT_RDWR)
                        self.connection.close()
                        return
                body = {"success": status == 200, "result": result}
                if fake.reply_override is not None:
                    body = fake.reply_override
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/client/v4"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    @property
    def puts(self):
        return [payload for method, _path, payload in self.requests if method == "PUT"]

    @property
    def emails(self):
        return {rule["email"]["email"] for rule in self.policy["include"]}


class CloudflareFixture(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry_path = self.directory / "registry.json"
        self.state_path = self.directory / "state.sqlite3"
        self.secrets_dir = self.directory
        initialize_state(self.state_path)
        example = Path(__file__).resolve().parents[1] / "registry.example.json"
        self.config = json.loads(example.read_text(encoding="utf-8"))
        for app in self.config["apps"]:
            app["enabled"] = True
        disabled = deepcopy(self.config["apps"][1])
        disabled.update(app_id="disabled-gallery", hostname="disabled.example.test", enabled=False)
        disabled["auth"].update(application_id="disabled-application", policy_id="disabled-policy")
        self.config["apps"].append(disabled)
        self.registry_path.write_text(json.dumps(self.config), encoding="utf-8")
        self.app = load_registry(self.registry_path).apps["family-gallery"]
        self.token_path = self.directory / self.app.auth.api_token_ref
        self.token_path.touch(mode=0o600)
        self.token_path.write_text(TOKEN + "\n", encoding="ascii")
        self.invite_id, self.code = create_invite(self.state_path, self.app.app_id, expires_at=NOW + 3600, now=NOW)
        self.fake = self.enterContext(FakeCloudflare())
        self.enterContext(patch("access_gateway.cloudflare.time", return_value=NOW))

    def pending(self, email="member@example.test"):
        return record_enrollment_pending(self.state_path, self.app.app_id, email, self.invite_id, now=NOW)

    def sync(self):
        return sync_policy(self.app, self.secrets_dir, self.state_path, api_base_url=self.fake.base_url, timeout=2)
