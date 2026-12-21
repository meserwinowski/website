"""Optional real-Chromium CSP regression; no browser driver or Python dependencies.

Run with CHROMIUM_BIN=/path/to/chromium. All HTTPS hosts resolve to one local
fixture; the synthetic Cloudflare PIN page is not a real provider login.
"""

import json
import os
import shutil
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from flask import redirect

from access_gateway.invite import create_invite_app

from _fake_cloudflare import NOW, CloudflareFixture


class InviteBrowserTests(CloudflareFixture):
    def setUp(self):
        self.chromium = os.environ.get("CHROMIUM_BIN") or shutil.which("chromium") or shutil.which("google-chrome")
        self.openssl = shutil.which("openssl")
        if not self.chromium or not self.openssl:
            self.skipTest("set CHROMIUM_BIN to run the real HTTPS browser/CSP regression (also needs openssl)")
        super().setUp()
        self.enterContext(patch("access_gateway.invite.time", return_value=NOW))
        self.gateway = create_invite_app(
            self.registry_path, self.secrets_dir, self.state_path, ["127.0.0.1"],
            join_host="join.example.test", api_base_url=self.fake.base_url,
        )
        self.gateway.testing = True

    def browse(self, *, legacy_redirect=False):
        if legacy_redirect:
            @self.gateway.after_request
            def recreate_bug(response):
                if b'http-equiv="refresh"' in response.data:
                    return redirect("https://gallery.example.test/", 303)
                return response

        certificate, key = self.directory / "certificate.pem", self.directory / "key.pem"
        generated = subprocess.run(
            [self.openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-keyout", str(key), "-out", str(certificate), "-subj", "/CN=join.example.test"],
            capture_output=True, timeout=15,
        )
        self.assertEqual(generated.returncode, 0, generated.stderr.decode())
        fixture = self
        pin_visited = threading.Event()
        app_visited = threading.Event()

        class Ingress(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                self.handle_request()

            def do_POST(self):
                self.handle_request()

            def handle_request(self):
                host = self.headers.get("Host", "").split(":")[0]
                if host == "gallery.example.test":
                    app_visited.set()
                    self.send_response(302)
                    self.send_header("Location", "https://pin.example.test/access/login")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if host == "pin.example.test":
                    pin_visited.set()
                    self.respond(200, [("Content-Type", "text/html")], b'<h1 id="cloudflare-pin">Enter your PIN</h1>')
                    return
                if host != "join.example.test":
                    self.respond(404, [], b"")
                    return
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                headers = dict(self.headers)
                # This fixture is the trusted ingress, not a proxy-header override.
                headers.update({"X-Access-Host": host, "X-Access-Client-IP": "198.51.100.10"})
                response = fixture.gateway.test_client(use_cookies=False).open(
                    "/join" if self.path == "/start" else self.path, method=self.command,
                    base_url=f"https://{host}", headers=headers, data=body,
                    environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
                )
                raw, outgoing = response.data, list(response.headers)
                if self.path == "/start":
                    # Autofill/submit a real native HTML form. The only test-only
                    # CSP addition permits this script; form-action stays 'self'.
                    values = {"app_id": fixture.app.app_id, "email": "browser@example.test", "invite_code": fixture.code}
                    script = (
                        '<script nonce="browser-test">const values=' + json.dumps(values) + ";"
                        "const form=document.querySelector('form');"
                        "for(const [key,value] of Object.entries(values)){form.elements.namedItem(key).value=value;}"
                        "form.submit();</script>"
                    )
                    raw = raw.replace(b"</body>", script.encode() + b"</body>")
                    outgoing = [
                        (name, value + "; script-src 'nonce-browser-test'"
                         if name.lower() == "content-security-policy" else value)
                        for name, value in outgoing
                    ]
                self.respond(response.status_code, outgoing, raw)

            def respond(self, status, headers, body):
                self.send_response(status)
                for name, value in headers:
                    if name.lower() not in {"content-length", "connection"}:
                        self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Ingress)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            result = subprocess.run(
                [self.chromium, "--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
                 "--disable-background-networking", "--disable-component-update", "--disable-sync", "--no-first-run",
                 "--ignore-certificate-errors", "--proxy-server=direct://", "--proxy-bypass-list=*",
                 f"--host-resolver-rules=MAP * 127.0.0.1:{server.server_port}",
                 f"--user-data-dir={self.directory / 'browser-profile'}", "--dump-dom",
                 "--virtual-time-budget=5000", "--timeout=15000", "https://join.example.test/start"],
                capture_output=True, text=True, timeout=25,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(self.fake.puts), 1, result.stdout + result.stderr)
            return pin_visited.is_set(), app_visited.is_set(), result.stdout
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_native_form_reaches_cross_origin_pin_page(self):
        pin, app, html = self.browse()
        self.assertTrue(app)
        self.assertTrue(pin)
        self.assertIn('id="cloudflare-pin"', html)

    def test_fixture_reproduces_legacy_form_redirect_csp_failure(self):
        pin, _app, _html = self.browse(legacy_redirect=True)
        self.assertFalse(pin)
