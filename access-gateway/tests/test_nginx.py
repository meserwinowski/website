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
        self.server.requests.append(("GET", self.path))
        self.server.last_headers = self.headers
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
        self.server.requests.append(("POST", self.path))
        self.respond(self.rfile.read(int(self.headers["Content-Length"])))

    def respond(self, body):
        self.send_response(200)
        self.send_header("Cache-Control", "public, max-age=3600")
        self.send_header("Set-Cookie", "fixture=unexpected")
        self.end_headers()
        self.wfile.write(body)


def _available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class NginxFixture(unittest.TestCase):
    routed = False

    def setUp(self):
        nginx = os.environ.get("NGINX_BIN") or shutil.which("nginx")
        if not nginx:
            self.skipTest("set NGINX_BIN to an nginx build with auth_request")
        nginx = str(Path(nginx).resolve())
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture_app = ThreadingHTTPServer(("127.0.0.1", 0), FixtureApp)
        fixture_app.requests = []
        self.fixture_app = fixture_app
        self.addCleanup(fixture_app.server_close)
        thread = threading.Thread(target=fixture_app.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(fixture_app.shutdown)

        self.port = _available_port()
        gateway_port = _available_port()
        while gateway_port == self.port:
            gateway_port = _available_port()
        gateway_env = self.gateway_environment()
        gateway_socket = self.directory / "gateway.sock"
        listen = f"--listen=127.0.0.1:{gateway_port}"
        if self.routed:
            listen = f"--unix-socket={gateway_socket}"
            gateway_env["ACCESS_TRUSTED_PROXIES"] = "unix"
        self.login_root = self.directory / "login-ui"
        (self.login_root / "login").mkdir(parents=True)
        (self.login_root / "login-assets").mkdir()
        self.template = (
            '<!doctype html><title>Sign in</title>'
            '<link rel="stylesheet" href="/login-assets/login.css">'
            '<p><template id="access-hostname"></template></p><h1>Sign in</h1>'
            '<template id="access-password-form"></template>'
        )
        login_page = self.login_root / "login/index.html"
        login_page.write_text(self.template, encoding="utf-8")
        (self.login_root / "login-assets/login.css").write_text("/* synthetic login asset */", encoding="utf-8")
        gateway_env["ACCESS_LOGIN_PAGE"] = str(login_page)
        self.gateway = self.start(
            "gateway",
            [
                sys.executable, "-c", "from waitress.runner import run; run()",
                listen, "--call", "access_gateway.wsgi:from_env",
            ],
            env=gateway_env,
        )
        self.wait_for(self.gateway, gateway_socket if self.routed else gateway_port, "gateway")

        example = (ROOT / "nginx/protected-host.example.conf").read_text(encoding="utf-8")
        upstream = f"unix:{gateway_socket}" if self.routed else f"127.0.0.1:{gateway_port}"
        site = example.replace(":8080", f":{self.port}").replace("127.0.0.1:8081", upstream)
        if not self.routed:
            # Existing whole-host installations have neither listener override.
            site = site.replace("set $access_channel tailscale;", "").replace("set $access_client_ip $remote_addr;", "")
        site = site.replace(":8082", f":{fixture_app.server_port}")
        site = site.replace(
            "# set $access_login_assets_root /path/to/private/login-ui/dist;",
            f"set $access_login_assets_root {self.login_root};",
        ).replace(
            "# include access-gateway/nginx/login-assets.conf;",
            "include access-gateway/nginx/login-assets.conf;",
        )
        site += site[site.rindex("\nserver {"):].replace(HOST, ALIAS)
        self.tunnel = self.directory / "tunnel.sock"
        self.members = self.directory / "members.sock"
        site += (ROOT / "nginx/cloudflare-password.example.conf").read_text().replace(
            "/run/family-ingress/nginx.sock", str(self.tunnel)
        ).replace("/run/members-ingress/nginx.sock", str(self.members))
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
        if self.routed:
            app["access"] = {"tailscale": "password", "internet": "both", "cloudflare_profile": "family"}
            for child in json.loads((ROOT / "routes.example.json").read_text())["apps"][1:]:
                child.update(enabled=True, aliases=app["aliases"])
                registry["apps"].append(child)
        registry_path.write_text(json.dumps(registry), encoding="utf-8")
        for entry in registry["apps"]:
            if not entry.get("enabled"):
                continue
            password = PASSWORD if entry is app else entry["path"][1:] + " pass"
            for ref, content in (
                (entry["auth"]["password_hash_ref"], generate_password_hash(password, method="scrypt:32768:8:1")),
                (entry["auth"]["session_key_ref"], token_urlsafe(32)),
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

    def wait_for(self, process, address, name):
        for _ in range(100):
            if process.poll() is not None:
                break
            try:
                if isinstance(address, Path):
                    with socket.socket(socket.AF_UNIX) as sock:
                        sock.connect(str(address))
                        return
                with socket.create_connection(("127.0.0.1", address), timeout=0.1):
                    return
            except OSError:
                time.sleep(0.05)
        self.fail((self.directory / f"{name}.log").read_text(encoding="utf-8"))

    def send(self, path, *, host=HOST, method="GET", headers=None, body=None, tunnel=False):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        if tunnel:
            connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connection.sock.settimeout(5)
            connection.sock.connect(str(self.members if tunnel == "members" else self.tunnel))
        try:
            connection.request(method, path, body=body, headers={"Host": host, **(headers or {})})
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()


class RoutedNginxTests(NginxFixture):
    routed = True

    def test_listener_and_path_must_agree_and_private_headers_stop_at_nginx(self):
        headers = {
            "X-Access-Channel": "cloudflare:members", "X-Access-URI": "/members",
            "X-Access-Host": ALIAS, "Authorization": "synthetic", "Cookie": "fixture=value",
            "Cf-Access-Jwt-Assertion": "synthetic", "Cf-Access-Authenticated-User-Email": "fixture@example.test",
        }
        path = "/members/report?tab=/admin&search=two%20words"
        self.assertEqual(self.send(path, headers=headers)[0], 401)
        self.assertEqual(self.send(path, tunnel=True, headers=headers)[0], 403)
        for denied in ("/", "/memberships", "/members%2Freport", "/members/../admin", "/members//file"):
            with self.subTest(denied=denied):
                self.assertEqual(self.send(denied, tunnel="members", headers=headers)[0], 403)
        self.assertEqual(self.send("/members/login", tunnel="members")[0], 404)
        self.assertEqual(self.send("/admin/api/data", headers=NAVIGATION)[0], 401)
        self.assertEqual(self.fixture_app.requests, [])
        status, response, body = self.send(path, tunnel="members", headers=headers)
        self.assertEqual((status, body), (200, (path + "||").encode()))
        self.assertNotIn("Set-Cookie", response)
        for name in headers:
            self.assertNotIn(name, self.fixture_app.last_headers)

    def test_tunnel_still_requires_password_and_respects_private_subtree(self):
        # The socket is downstream of cloudflared's audience check.
        headers = {**NAVIGATION, "CF-Connecting-IP": "192.0.2.20", "X-Access-Channel": "tailscale"}
        status, response, _ = self.send("/play", tunnel=True, headers=headers)
        self.assertEqual(status, 303)
        self.assertEqual(urlsplit(response["Location"]).path, "/login")
        self.assertEqual(self.send("/admin", tunnel=True, headers=headers)[0], 403)
        self.assertEqual(self.send("/admin/login", tunnel=True, headers=headers)[0], 403)
        self.assertEqual(self.send("/", tunnel=True, host=ALIAS)[0], 421)
        self.assertEqual(self.fixture_app.requests, [])
        status, response, form = self.send("/login", tunnel=True, headers=headers)
        self.assertEqual(status, 200)
        csrf = re.search(rb'name="csrf" value="([^"]+)"', form)[1].decode()
        status, response, _ = self.send(
            "/login", tunnel=True, method="POST",
            headers={**headers, "Content-Type": "application/x-www-form-urlencoded",
                     "Origin": f"https://{HOST}", "Cookie": response["Set-Cookie"].split(";")[0]},
            body=urlencode({"password": PASSWORD, "csrf": csrf, "next": "/play"}),
        )
        self.assertEqual(status, 303)
        cookie = {"Cookie": response["Set-Cookie"].split(";")[0]}
        self.assertEqual(self.send("/play", tunnel=True, headers={**headers, **cookie})[0], 200)
        self.assertEqual(self.send("/play", headers=cookie)[0], 200)
        self.assertEqual(self.send("/admin/api", headers=cookie)[0], 401)
        status, response, _ = self.send("/admin/", headers={**NAVIGATION, **cookie})
        self.assertEqual((status, urlsplit(response["Location"]).path), (303, "/admin/login"))
        self.assertIn(b'action="/admin/login"', self.send("/admin/login")[2])

    def test_child_login_uses_its_own_password_and_session(self):
        _, response, form = self.send("/admin/login?next=/admin/file")
        headers = {"Cookie": response["Set-Cookie"].split(";")[0], "Origin": f"https://{HOST}",
                   "Content-Type": "application/x-www-form-urlencoded"}
        csrf = re.search(rb'name="csrf" value="([^"]+)"', form)[1].decode()
        def submit(password):
            return self.send("/admin/login", method="POST", headers=headers,
                             body=urlencode({"csrf": csrf, "password": password, "next": "/admin/file"}))
        self.assertEqual(submit(PASSWORD)[0], 401)
        status, response, _ = submit("admin pass")
        self.assertEqual((status, response["Location"]), (303, f"https://{HOST}/admin/file"))
        cookie = {"Cookie": response["Set-Cookie"].split(";")[0]}
        self.assertTrue(cookie["Cookie"].startswith("__Host-website-access.game-admin="))
        self.assertIn("Path=/;", response["Set-Cookie"])
        self.assertIn("Secure", response["Set-Cookie"])
        self.assertEqual(self.send("/admin/file", headers=cookie)[0], 200)
        self.assertEqual(self.send("/", headers=cookie)[0], 401)
        self.assertEqual(self.send("/admin/file", tunnel=True, headers=cookie)[0], 403)


class NginxTests(NginxFixture):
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
        self.check_authenticated_forwarding()

    def test_branded_login_injects_each_server_name_and_supports_sign_in_and_sign_out(self):
        for host in (HOST, ALIAS):
            with self.subTest(host=host):
                status, headers, form = self.send("/login", host=host, headers={"X-Access-Host": "forged.example.test"})
                self.assertEqual(status, 200)
                self.assertIn(f"<p>{host}</p>".encode(), form)
                self.assertIn(b"<title>Sign in</title>", form)
                self.assertNotIn(b'<template id="access-hostname">', form)
                self.assertNotIn(b'<template id="access-password-form">', form)
                for directive in (
                    "default-src 'none'", "style-src 'self'", "script-src 'self'",
                    "font-src 'self'", "img-src 'self'", "form-action 'self'",
                ):
                    self.assertIn(directive, headers["Content-Security-Policy"])
                self.assertNotIn("'unsafe-inline'", headers["Content-Security-Policy"])
                self.assertEqual(headers["Referrer-Policy"], "strict-origin")
                csrf = re.search(rb'name="csrf" value="([^"]+)"', form)[1].decode()
                csrf_cookie = headers["Set-Cookie"].split(";", 1)[0]
                status, headers, _ = self.send(
                    "/login", host=host, method="POST",
                    headers={
                        "Cookie": csrf_cookie, "Content-Type": "application/x-www-form-urlencoded",
                        "Origin": f"https://{host}",
                    },
                    body=urlencode({"csrf": csrf, "password": PASSWORD, "next": "/play"}),
                )
                self.assertEqual(status, 303)
                self.assertEqual(headers["Location"], f"https://{host}/play")
                cookie = headers["Set-Cookie"].split(";", 1)[0]
                self.assertEqual(self.send("/play", host=host, headers={"Cookie": cookie})[0], 200)
                status, headers, _ = self.send(
                    "/login", host=host, method="POST",
                    headers={
                        "Cookie": cookie, "Content-Type": "application/x-www-form-urlencoded",
                        "Origin": f"https://{host}",
                    }, body=urlencode({"intent": "sign-out"}),
                )
                self.assertEqual(status, 303)
                self.assertEqual(headers["Location"], f"https://{host}/login")
                expired = SimpleCookie(headers["Set-Cookie"])["__Host-website-access"]
                self.assertEqual((expired.value, expired["max-age"]), ("", "0"))
                self.assertEqual(self.send("/play", host=host, headers={"Cookie": f"{expired.key}={expired.value}"})[0], 401)

    def test_login_assets_are_anonymous_read_only_and_never_hit_app_backend(self):
        for host in (HOST, ALIAS):
            with self.subTest(host=host):
                status, headers, body = self.send("/login-assets/login.css", host=host)
                self.assertEqual((status, body), (200, b"/* synthetic login asset */"))
                self.assertEqual(headers["Content-Type"], "text/css")
                self.assertEqual(headers.get_all("Cache-Control"), ["no-cache"])
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(headers["Referrer-Policy"], "strict-origin")
                status, headers, body = self.send("/login-assets/login.css", host=host, method="HEAD")
                self.assertEqual((status, body), (200, b""))
                status, headers, _ = self.send("/login-assets/login.css", host=host, method="POST", body="ignored")
                self.assertEqual(status, 403)
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(self.send("/login-assets/missing.css", host=host)[0], 404)
                self.assertEqual(self.send("/login-assets/", host=host)[0], 404)
        self.assertEqual(self.fixture_app.requests, [])
        self.stop(self.gateway)
        self.assertEqual(self.send("/login-assets/login.css")[0], 200)
        self.assertEqual(self.fixture_app.requests, [])

    def test_raw_login_template_is_not_exposed_by_static_location_or_traversal(self):
        for host in (HOST, ALIAS):
            for path in (
                "/login/index.html", "/login-assets/../login/index.html",
                "/login-assets/%2e%2e/login/index.html",
            ):
                with self.subTest(host=host, path=path):
                    status, _, body = self.send(path, host=host)
                    self.assertEqual(status, 401)
                    self.assertNotIn(b'<template id="access-password-form">', body)
                    self.assertNotIn(b'<template id="access-hostname">', body)
        self.assertEqual(self.fixture_app.requests, [])

    def check_authenticated_forwarding(self):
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
