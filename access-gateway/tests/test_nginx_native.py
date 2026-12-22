"""Real private-socket nginx tests AFTER cloudflared authentication.

No Python gateway, registry, SQLite, JWT verifier or identity-header gate is
started here. Socket callers are trusted; these tests cannot prove JWT rejection.
"""

import base64
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "nginx/gallery-native-access.example.conf"
HOST = "gallery.example.test"
SOCKET = "/run/gallery-ingress/nginx.sock"
BACKEND = "127.0.0.1:8094"


class NativeFixtureApp(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def body(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            parts = []
            while True:
                size = int(self.rfile.readline().split(b";", 1)[0], 16)
                if size == 0:
                    while True:
                        trailer = self.rfile.readline()
                        if trailer == b"\r\n":
                            break
                        if not trailer:
                            raise ValueError("incomplete fixture chunk framing")
                    return b"".join(parts)
                parts.append(self.rfile.read(size))
                if self.rfile.read(2) != b"\r\n":
                    raise ValueError("bad fixture chunk framing")
        return self.rfile.read(int(self.headers.get("Content-Length", "0")))

    def handle_app(self):
        record = {
            "method": self.command, "target": self.path,
            "headers": {name.lower(): value for name, value in self.headers.items()},
            "body": base64.b64encode(self.body()).decode("ascii"),
        }
        self.server.requests.append(record)
        if self.headers.get("Upgrade", "").lower() == "websocket":
            self.send_response(101)
            self.send_header("Connection", "Upgrade")
            self.send_header("Upgrade", "websocket")
            # RFC 6455's public example key/accept pair, not authentication.
            self.send_header("Sec-WebSocket-Accept", "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")
            self.send_header("Sec-WebSocket-Protocol", "gallery.v1")
            self.end_headers()
            self.wfile.flush()
            self.close_connection = True
            frame = self.rfile.read(8)
            if frame == b"\x81\x82abcd\x09\x0b":  # masked text "hi"
                self.wfile.write(b"\x81\x02hi")
                self.wfile.flush()
            return
        status = int(self.path.split("/", 2)[2].split("?", 1)[0]) if self.path.startswith("/status/") else 200
        body = json.dumps(record).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        # Deliberately hostile cache/cookie headers must not escape nginx.
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("Cache-Control", "s-maxage=86400")
        self.send_header("Expires", "Wed, 01 Jan 2031 00:00:00 GMT")
        self.send_header("X-Accel-Expires", "86400")
        self.send_header("CDN-Cache-Control", "public, max-age=86400")
        self.send_header("Cloudflare-CDN-Cache-Control", "public, max-age=86400")
        self.send_header("Surrogate-Control", "max-age=86400")
        self.send_header("Age", "100")
        self.send_header("Set-Cookie", "CF_Authorization=synthetic-not-a-token; Secure; HttpOnly")
        self.send_header("Set-Cookie", "app-cookie=synthetic; Secure")
        if self.path == "/internal-redirect":
            self.send_header("X-Accel-Redirect", "/public-fallback")
        if status == 302:
            self.send_header("Location", f"https://{HOST}/albums")
        self.end_headers()
        if self.command != "HEAD" and status != 304:
            self.wfile.write(body)

    do_GET = handle_app
    do_HEAD = handle_app
    do_POST = handle_app
    do_PUT = handle_app
    do_PATCH = handle_app
    do_DELETE = handle_app
    do_OPTIONS = handle_app


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__(HOST, timeout=5)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class NativeNginxConfigTests(unittest.TestCase):
    def test_example_has_one_unix_listener_fixed_backend_and_no_gateway_or_fallback(self):
        source = "\n".join(line.split("#", 1)[0] for line in EXAMPLE.read_text().splitlines())
        self.assertEqual(re.findall(r"\blisten\s+([^;]+);", source), [f"unix:{SOCKET} default_server"])
        self.assertEqual(re.findall(r"\bserver_name\s+([^;]+);", source), [HOST])
        self.assertEqual(re.findall(r"\bproxy_pass\s+([^;]+);", source), ["http://gallery_native_app"])
        self.assertIn(f"server {BACKEND};", source)
        self.assertIn("proxy_pass_request_headers off;", source)
        for directive in ("include", "auth_request", "error_page", "rewrite", "root", "alias", "try_files"):
            self.assertNotRegex(source, rf"\b{directive}\s")
        for sensitive in ("$http_cookie", "$http_authorization", "$http_cf_access", "$http_x_forwarded"):
            self.assertNotIn(sensitive, source)


class NativeNginxTests(unittest.TestCase):
    def setUp(self):
        nginx = os.environ.get("NGINX_BIN") or shutil.which("nginx")
        if not nginx:
            self.skipTest("nginx unavailable: real native-origin integration checks require NGINX_BIN")
        self.nginx = str(Path(nginx).resolve())
        # Leave room for macOS's longer default temp path and 104-byte sun_path.
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="ng-")))
        self.socket_path = self.directory / "s"
        self.fixture = ThreadingHTTPServer(("127.0.0.1", 0), NativeFixtureApp)
        self.fixture.requests = []
        self.backend_stopped = False
        self.fixture_thread = threading.Thread(target=self.fixture.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.fixture_thread.start()
        self.addCleanup(self.stop_backend)
        example = EXAMPLE.read_text(encoding="utf-8")
        self.assertEqual(example.count(SOCKET), 1)
        self.assertEqual(example.count(BACKEND), 1)
        example = example.replace(SOCKET, str(self.socket_path)).replace(BACKEND, f"127.0.0.1:{self.fixture.server_port}")
        (self.directory / "native.conf").write_text(example, encoding="utf-8")
        (self.directory / "logs").mkdir()
        (self.directory / "nginx.conf").write_text(
            "error_log stderr; pid nginx.pid; events {} http { access_log off; "
            "client_body_temp_path body; proxy_temp_path proxy; fastcgi_temp_path fastcgi; "
            "uwsgi_temp_path uwsgi; scgi_temp_path scgi; include native.conf; }", encoding="utf-8",
        )
        arguments = [self.nginx, "-p", str(self.directory), "-c", "nginx.conf"]
        checked = subprocess.run([*arguments, "-t"], capture_output=True, text=True, timeout=5)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.log = self.directory / "nginx.log"
        with self.log.open("wb") as log:
            self.process = subprocess.Popen(
                [*arguments, "-g", "daemon off;"], stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
        self.addCleanup(self.stop_nginx)
        for _ in range(100):
            if self.process.poll() is not None:
                break
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
                    peer.connect(str(self.socket_path))
                return
            except OSError:
                time.sleep(0.05)
        self.fail(self.log.read_text(encoding="utf-8"))

    def stop_nginx(self):
        # Own process group: also stop workers if shutdown ever needs escalation.
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        if self.process.poll() is None:
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=5)
        self.assertIsNotNone(self.process.returncode)

    def stop_backend(self):
        if not self.backend_stopped:
            self.fixture.shutdown()
            self.fixture.server_close()
            self.fixture_thread.join(timeout=5)
            self.backend_stopped = True
            self.assertFalse(self.fixture_thread.is_alive())

    def send(self, path="/", *, host=HOST, method="GET", headers=None, body=None, encode_chunked=False):
        connection = UnixHTTPConnection(self.socket_path)
        try:
            connection.request(method, path, headers={"Host": host, **(headers or {})},
                               body=body, encode_chunked=encode_chunked)
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def raw(self, request):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(5)
            peer.connect(str(self.socket_path))
            peer.sendall(request)
            with http.client.HTTPResponse(peer) as response:
                response.begin()
                return response.status, response.headers, response.read()

    def assert_private(self, headers):
        self.assertEqual(headers.get_all("Cache-Control"), ["private, no-store"])
        for name in ("Expires", "X-Accel-Expires", "CDN-Cache-Control", "Cloudflare-CDN-Cache-Control",
                     "Surrogate-Control", "Age", "Set-Cookie", "X-Accel-Redirect"):
            self.assertIsNone(headers.get(name), name)

    def test_unknown_and_missing_hosts_are_denied_without_upstream_contact(self):
        for host in ("unknown.example.test", "sub.gallery.example.test", "gallery.example.test.evil.test",
                     "GALLERY.EXAMPLE.TEST", "gallery.example.test:443", "gallery.example.test.", "127.0.0.1"):
            with self.subTest(host=host):
                status, headers, _ = self.send(host=host, headers={
                    "Cf-Access-Jwt-Assertion": "synthetic-not-a-token", "X-Forwarded-Host": HOST,
                })
                self.assertEqual(status, 421)
                self.assert_private(headers)
        for request, expected in (
            (b"GET / HTTP/1.0\r\n\r\n", 421),
            (b"GET / HTTP/1.1\r\nConnection: close\r\n\r\n", 400),
            (b"GET / HTTP/1.1\r\nHost:\r\nConnection: close\r\n\r\n", 400),
            (f"GET http://unknown.example.test/ HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\n\r\n".encode(), 421),
        ):
            with self.subTest(request=request):
                status, headers, _ = self.raw(request)
                self.assertEqual(status, expected)
                self.assert_private(headers)
        self.assertEqual(self.fixture.requests, [])

    def test_private_socket_is_post_auth_not_an_identity_header_gate(self):
        # Both requests succeed because the test already has trusted socket access.
        # Neither the absence nor presence of this header tests JWT verification.
        for supplied in ({}, {"Cf-Access-Jwt-Assertion": "synthetic-not-a-token"}):
            status, headers, body = self.send(headers=supplied)
            self.assertEqual(status, 200)
            self.assert_private(headers)
            self.assertNotIn("cf-access-jwt-assertion", json.loads(body)["headers"])

    def test_allowlist_strips_cookies_identity_auth_and_untrusted_forwarding(self):
        status, response_headers, body = self.send("/api/echo", method="POST", body=b'{"album":7}', headers={
            "Content-Type": "application/json", "Content-Encoding": "identity", "Accept": "application/json",
            "Accept-Language": "en", "User-Agent": "offline-native-test", "Origin": f"https://{HOST}",
            "Referer": f"https://{HOST}/albums", "Cookie": "CF_Authorization=synthetic; app-cookie=synthetic",
            "Authorization": "Bearer synthetic-not-a-token", "Proxy-Authorization": "synthetic",
            "Cf-Access-Jwt-Assertion": "synthetic-not-a-token", "Cf-Access-Authenticated-User-Email": "owner@example.test",
            "Cf-Access-Client-Id": "synthetic", "Cf-Access-Client-Secret": "synthetic", "Cf-Access-Unknown-Identity": "synthetic",
            "Cf-Connecting-IP": "198.51.100.1", "True-Client-IP": "198.51.100.2", "Remote-User": "synthetic",
            "X-Forwarded-For": "198.51.100.3", "X-Forwarded-Host": "evil.example.test", "X-Forwarded-Proto": "http",
            "X-Forwarded-Port": "80", "X-Real-IP": "198.51.100.4", "Forwarded": "for=198.51.100.5;proto=http",
            "X-Access-Host": "evil.example.test", "X-Access-Client-IP": "198.51.100.6", "X-Unlisted": "synthetic",
            "Connection": "keep-alive, X-Unlisted", "Upgrade": "h2c",
        })
        self.assertEqual(status, 200)
        self.assert_private(response_headers)
        forwarded = json.loads(body)["headers"]
        self.assertEqual(forwarded, {
            "host": HOST, "connection": "close", "content-length": "11", "content-type": "application/json",
            "content-encoding": "identity", "accept": "application/json", "accept-encoding": "identity",
            "accept-language": "en", "user-agent": "offline-native-test", "origin": f"https://{HOST}",
            "referer": f"https://{HOST}/albums", "x-forwarded-host": HOST, "x-forwarded-proto": "https",
            "x-forwarded-port": "443",
        })

    def test_assets_and_api_preserve_method_raw_path_query_and_body(self):
        requests = (
            ("GET", "/assets/gallery.js?v=7&name=a%20b", None),
            ("HEAD", "/assets/gallery.css?v=7", None),
            ("POST", "/api/albums?title=a%2Fb&tag=x&tag=y", bytes(range(256)) * 256),
            ("PUT", "/api/albums/7?replace=true", b"replacement"),
            ("PATCH", "/api/albums/7", b'{"name":"new"}'),
            ("DELETE", "/api/albums/7?force=false", None),
            ("OPTIONS", "/api/albums", None),
        )
        for method, target, payload in requests:
            with self.subTest(method=method, target=target):
                status, headers, body = self.send(target, method=method, body=payload,
                                                  headers={"Content-Type": "application/octet-stream"})
                self.assertEqual(status, 200)
                self.assert_private(headers)
                record = self.fixture.requests[-1]
                self.assertEqual((record["method"], record["target"]), (method, target))
                self.assertEqual(base64.b64decode(record["body"]), payload or b"")
                if method == "HEAD":
                    self.assertEqual(body, b"")
                else:
                    self.assertEqual(json.loads(body), record)

    def test_chunked_request_body_and_asset_negotiation_headers_are_preserved(self):
        status, headers, body = self.send("/api/upload?part=1", method="POST", body=iter([b"abc", b"\x00def"]),
                                          encode_chunked=True, headers={"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 200)
        self.assert_private(headers)
        self.assertEqual(base64.b64decode(json.loads(body)["body"]), b"abc\x00def")
        supplied = {"Range": "bytes=0-9", "If-Range": '"synthetic"', "If-None-Match": '"old"',
                    "If-Match": '"new"', "If-Modified-Since": "Wed, 01 Jan 2025 00:00:00 GMT",
                    "If-Unmodified-Since": "Wed, 01 Jan 2031 00:00:00 GMT", "Accept-Encoding": "gzip"}
        _, _, body = self.send("/assets/photo.jpg", headers=supplied)
        record = json.loads(body)["headers"]
        for name, value in supplied.items():
            self.assertEqual(record[name.lower()], value)

    def test_upstream_status_and_private_cache_policy_survive_success_and_errors(self):
        for expected in (200, 201, 302, 304, 400, 401, 403, 404, 429, 500, 503):
            with self.subTest(status=expected):
                status, headers, _ = self.send(f"/status/{expected}")
                self.assertEqual(status, expected)
                self.assert_private(headers)
                if expected == 302:
                    self.assertEqual(headers["Location"], f"https://{HOST}/albums")

    def test_no_response_caching_or_accel_internal_redirect(self):
        for _ in range(2):
            self.assertEqual(self.send("/assets/cache-test.js")[0], 200)
        self.assertEqual(len(self.fixture.requests), 2)
        status, headers, body = self.send("/internal-redirect")
        self.assertEqual(status, 200)
        self.assert_private(headers)
        self.assertEqual(json.loads(body)["target"], "/internal-redirect")
        self.assertEqual([request["target"] for request in self.fixture.requests],
                         ["/assets/cache-test.js", "/assets/cache-test.js", "/internal-redirect"])

    def test_websocket_negotiation_and_bidirectional_frames(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(5)
            peer.connect(str(self.socket_path))
            peer.sendall((f"GET /ws?album=7 HTTP/1.1\r\nHost: {HOST}\r\n"
                          "Connection: Upgrade, X-Unlisted\r\nUpgrade: websocket\r\n"
                          "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
                          "Sec-WebSocket-Protocol: gallery.v1\r\nSec-WebSocket-Extensions: permessage-deflate\r\n"
                          f"Origin: https://{HOST}\r\nCookie: CF_Authorization=synthetic\r\nX-Unlisted: synthetic\r\n\r\n").encode())
            with http.client.HTTPResponse(peer) as response:
                response.begin()
                self.assertEqual(response.status, 101)
                self.assertEqual(response.headers["Upgrade"].lower(), "websocket")
                self.assertEqual(response.headers["Sec-WebSocket-Accept"], "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")
                self.assertEqual(response.headers["Sec-WebSocket-Protocol"], "gallery.v1")
                self.assert_private(response.headers)
                peer.sendall(b"\x81\x82abcd\x09\x0b")
                frame = b""
                while len(frame) < 4:
                    part = peer.recv(4 - len(frame))
                    self.assertTrue(part)
                    frame += part
                self.assertEqual(frame, b"\x81\x02hi")
        record = self.fixture.requests[-1]
        self.assertEqual(record["target"], "/ws?album=7")
        forwarded = record["headers"]
        for name, value in {"connection": "upgrade", "upgrade": "websocket", "sec-websocket-version": "13",
                            "sec-websocket-key": "dGhlIHNhbXBsZSBub25jZQ==", "sec-websocket-protocol": "gallery.v1",
                            "sec-websocket-extensions": "permessage-deflate", "origin": f"https://{HOST}"}.items():
            self.assertEqual(forwarded[name], value)
        self.assertNotIn("cookie", forwarded)
        self.assertNotIn("x-unlisted", forwarded)

    def test_unavailable_private_backend_returns_private_error_without_fallback(self):
        self.stop_backend()
        status, headers, body = self.send("/api/albums", method="POST", body=b"album=7")
        self.assertEqual(status, 502)
        self.assert_private(headers)
        self.assertNotIn("Location", headers)
        self.assertNotIn(b"Sign in", body)
        self.assertEqual(self.fixture.requests, [])
