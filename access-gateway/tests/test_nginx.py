import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from secrets import token_urlsafe
from urllib.parse import parse_qs, urlencode, urlsplit

from werkzeug.security import generate_password_hash

from access_gateway.state import initialize_state


ROOT = Path(__file__).resolve().parents[1]
HOST = "game.example.test"
ALIAS = "games.example.test"
PASSWORD = "synthetic nginx fixture password"
NAVIGATION = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}


class FixtureApp(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.headers.get("Upgrade") == "websocket" and self.headers.get("Connection") == "upgrade":
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "upgrade")
            self.end_headers()
            return
        if self.path == "/app-generated-401":
            self.send_error(401)
            return
        if self.path == "/logout":
            self.send_error(404)
            return
        body = f"{self.path}|{self.headers.get('Cookie', '')}|{self.headers.get('X-Access-Host', '')}".encode()
        self.respond(body)

    def do_POST(self):
        self.respond(self.rfile.read(int(self.headers["Content-Length"])))

    def respond(self, body):
        self.send_response(200)
        self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        self.wfile.write(body)


def _available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class NginxTests(unittest.TestCase):
    def setUp(self):
        nginx = os.environ.get("NGINX_BIN") or shutil.which("nginx")
        if not nginx:
            self.skipTest("set NGINX_BIN to an nginx build with auth_request")
        nginx = str(Path(nginx).resolve())
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture_app = ThreadingHTTPServer(("127.0.0.1", 0), FixtureApp)
        self.addCleanup(fixture_app.server_close)
        thread = threading.Thread(target=fixture_app.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(fixture_app.shutdown)

        self.port = _available_port()
        gateway_port = _available_port()
        while gateway_port == self.port:
            gateway_port = _available_port()
        gateway_env = self.gateway_environment()
        self.gateway = self.start(
            "gateway",
            [
                sys.executable, "-c", "from waitress.runner import run; run()",
                f"--listen=127.0.0.1:{gateway_port}", "--call", "access_gateway.wsgi:from_env",
            ],
            env=gateway_env,
        )
        self.wait_for(self.gateway, gateway_port, "gateway")

        example = (ROOT / "nginx/protected-host.example.conf").read_text(encoding="utf-8")
        site = example.replace(":8080", f":{self.port}").replace(":8081", f":{gateway_port}")
        site = site.replace(":8082", f":{fixture_app.server_port}")
        site += site[site.rindex("\nserver {"):].replace(HOST, ALIAS)
        site += f"server {{ listen 127.0.0.1:{self.port}; server_name public.example.test; return 200 public; }}"
        shutil.copytree(ROOT / "nginx", self.directory / "access-gateway/nginx")
        (self.directory / "nginx.conf").write_text(
            "error_log stderr; pid nginx.pid; events {} http {"
            "access_log off; client_body_temp_path body; proxy_temp_path proxy; "
            "fastcgi_temp_path fastcgi; uwsgi_temp_path uwsgi; scgi_temp_path scgi; "
            + site + "}", encoding="utf-8"
        )
        arguments = [nginx, "-p", str(self.directory), "-c", "nginx.conf"]
        (self.directory / "logs").mkdir()
        checked = subprocess.run([*arguments, "-t"], capture_output=True, text=True, timeout=5)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        process = self.start("nginx", [*arguments, "-g", "daemon off;"])
        self.wait_for(process, self.port, "nginx")

    def gateway_environment(self):
        registry_path = self.directory / "registry.json"
        state = self.directory / "state.sqlite3"
        initialize_state(state)
        registry = json.loads((ROOT / "registry.example.json").read_text(encoding="utf-8"))
        app = registry["apps"][0]
        app["enabled"] = True
        app["session_days"] = 2
        registry_path.write_text(json.dumps(registry), encoding="utf-8")
        for ref, content in (
            (app["auth"]["password_hash_ref"], generate_password_hash(PASSWORD, method="scrypt:32768:8:1")),
            (app["auth"]["session_key_ref"], token_urlsafe(32)),
        ):
            secret = self.directory / ref
            secret.touch(mode=0o600)
            secret.write_text(content, encoding="ascii")
        return {
            **os.environ,
            "ACCESS_REGISTRY": str(registry_path),
            "ACCESS_SECRETS_DIR": str(self.directory),
            "ACCESS_STATE_DB": str(state),
            "ACCESS_TRUSTED_PROXIES": "127.0.0.1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def start(self, name, arguments, **options):
        log = self.directory / f"{name}.log"
        with log.open("wb") as stream:
            process = subprocess.Popen(arguments, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT, **options)
        self.addCleanup(self.stop, process)
        return process

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    def wait_for(self, process, port, name):
        for _ in range(100):
            if process.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    return
            except OSError:
                time.sleep(0.05)
        self.fail((self.directory / f"{name}.log").read_text(encoding="utf-8"))

    def send(self, path, *, host=HOST, method="GET", headers=None, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body=body, headers={"Host": host, **(headers or {})})
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def test_exact_host_ingress_login_and_fail_closed_forwarding(self):
        for path in ("/", "/assets/turkey.js", "/api", "/api/score"):
            with self.subTest(path=path):
                self.assertEqual(self.send(path)[0], 401)
        self.assertEqual(self.send("/api/score", headers=NAVIGATION)[0], 401)
        self.assertEqual(self.send("/_access/verify")[0], 404)
        self.assertEqual(self.send("/_access/sign-in-redirect")[0], 404)
        self.assertEqual(self.send("/_access/login")[0], 404)
        self.assertEqual(self.send("/_access/logout")[0], 404)
        self.assertEqual(self.send("/", host="unknown.example.test")[0], 421)
        self.assertEqual(self.send("/", host="public.example.test")[2], b"public")
        upgrade = {"Connection": "Upgrade", "Upgrade": "websocket"}
        self.assertEqual(self.send("/ws", headers=upgrade)[0], 401)

        path = "/play?level=2&name=an%20example"
        status, headers, _ = self.send(path, headers={**NAVIGATION, "X-Access-Host": ALIAS})
        self.assertEqual(status, 303)
        login = urlsplit(headers["Location"])
        self.assertEqual((login.scheme, login.netloc, login.path), ("https", HOST, "/login"))
        self.assertEqual(parse_qs(login.query), {"next": [path]})
        status, headers, form = self.send(f"{login.path}?{login.query}")
        self.assertEqual(status, 200)
        csrf = re.search(rb'name="csrf" value="([^"]+)"', form)[1].decode()
        csrf_cookie = headers["Set-Cookie"].split(";", 1)[0]
        status, headers, _ = self.send(
            "/login", method="POST",
            headers={
                "Cookie": csrf_cookie,
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": f"https://{HOST}",
            },
            body=urlencode({"csrf": csrf, "password": PASSWORD, "next": path}),
        )
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], f"https://{HOST}{path}")
        jar = SimpleCookie(headers["Set-Cookie"])
        cookie = jar["__Host-website-access"]
        self.assertEqual(cookie["max-age"], "172800")
        app_headers = {"Cookie": f"{csrf_cookie}; {cookie.key}={cookie.value}", "X-Access-Host": ALIAS}

        status, headers, body = self.send("/assets/turkey.js", headers=app_headers)
        self.assertEqual((status, body), (200, b"/assets/turkey.js||"))
        self.assertEqual(headers.get_all("Cache-Control"), ["private, no-store"])
        self.assertEqual(self.send("/api/score", method="POST", headers=app_headers, body="score=7")[2], b"score=7")
        self.assertEqual(self.send("/app-generated-401", headers={**app_headers, **NAVIGATION})[0], 401)
        self.assertEqual(self.send("/ws", headers={**app_headers, **upgrade})[0], 101)
        self.assertEqual(self.send("/assets/turkey.js", host=ALIAS, headers=app_headers)[0], 401)

        self.assertEqual(self.send("/logout")[0], 401)
        self.assertEqual(self.send("/logout", headers=app_headers)[0], 404)
        self.assertEqual(self.send(
            "/login", method="POST",
            headers={**app_headers, "Content-Type": "application/x-www-form-urlencoded", "Origin": f"https://{ALIAS}"},
            body=urlencode({"intent": "sign-out"}),
        )[0], 403)
        status, headers, _ = self.send(
            "/login", method="POST",
            headers={**app_headers, "Content-Type": "application/x-www-form-urlencoded", "Origin": f"https://{HOST}"},
            body=urlencode({"intent": "sign-out"}),
        )
        self.assertEqual((status, headers["Location"]), (303, f"https://{HOST}/login"))
        expired = SimpleCookie(headers["Set-Cookie"])[cookie.key]
        self.assertEqual((expired.value, expired["max-age"], expired["path"]), ("", "0", "/"))
        self.assertTrue(expired["secure"] and expired["httponly"])
        self.assertEqual(self.send("/assets/turkey.js", headers={"Cookie": f"{csrf_cookie}; {expired.key}="})[0], 401)

        self.stop(self.gateway)
        self.assertEqual(self.send("/", headers=app_headers)[0], 500)
        self.assertEqual(self.send("/", host="public.example.test")[2], b"public")
