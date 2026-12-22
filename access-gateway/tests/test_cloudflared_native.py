"""Offline routing/configuration checks; not a substitute for JWT rejection tests."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "cloudflared/gallery.example.yml"
HOST = "gallery.example.test"
SERVICE = "unix:/run/gallery-ingress/nginx.sock"
ACCESS = {
    "required": True,
    "teamName": "synthetic-website-team",
    "audTag": ["0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"],
}
ALLOWED_URLS = (
    f"https://{HOST}/", f"https://{HOST}/assets/gallery.js?v=1",
    f"https://{HOST}/api/albums?sort=new", f"https://{HOST}/ws",
)
DENIED_URLS = (
    "https://unknown.example.test/", "https://example.test/", "https://sub.gallery.example.test/",
    "https://gallery.example.test.evil.test/", "https://127.0.0.1/", "https://other.example.test/api/albums",
)


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate configuration key")
        result[key] = value
    return result


class NativeTunnelConfigTests(unittest.TestCase):
    def setUp(self):
        # The checked-in YAML is deliberately JSON-compatible: no YAML dependency.
        self.config = json.loads(CONFIG.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)

    def test_only_one_exact_whole_host_route_and_a_denying_catch_all(self):
        self.assertEqual(set(self.config), {"tunnel", "credentials-file", "ingress"})
        self.assertEqual(self.config["ingress"], [
            {"hostname": HOST, "service": SERVICE, "originRequest": {"access": ACCESS}},
            {"service": "http_status:404"},
        ])
        self.assertRegex(self.config["tunnel"], r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
        self.assertEqual(self.config["credentials-file"], "/etc/cloudflared/private/gallery-tunnel-credentials.json")

    def test_every_private_socket_route_requires_this_app_access_settings(self):
        private_routes = [rule for rule in self.config["ingress"] if rule["service"].startswith("unix:")]
        self.assertEqual(len(private_routes), 1)
        for rule in private_routes:
            self.assertEqual(rule["service"], SERVICE)
            self.assertEqual(set(rule), {"hostname", "service", "originRequest"})
            self.assertEqual(rule["hostname"], HOST)
            self.assertNotIn("path", rule)
            self.assertEqual(rule["originRequest"], {"access": ACCESS})
            self.assertIs(rule["originRequest"]["access"]["required"], True)
            self.assertEqual(len(rule["originRequest"]["access"]["audTag"]), 1)

    def test_structural_routing_partition_has_no_other_host_or_path_exception(self):
        # Prove the partition of this constrained configuration, not token validity.
        # The optional CLI checks below exercise cloudflared's actual rule matcher.
        routes = self.config["ingress"]
        self.assertEqual(len(routes), 2)
        self.assertEqual(routes[-1], {"service": "http_status:404"})
        for url in (*ALLOWED_URLS, *DENIED_URLS):
            with self.subTest(url=url):
                host = urlsplit(url).hostname
                matching = [rule for rule in routes[:-1] if rule.get("hostname") == host]
                self.assertTrue(all("path" not in rule for rule in routes))
                if url in ALLOWED_URLS:
                    self.assertEqual(matching, [routes[0]])
                    self.assertEqual(matching[0]["originRequest"]["access"], ACCESS)
                else:
                    self.assertEqual(matching, [])
                    self.assertEqual(routes[-1]["service"], "http_status:404")


class NativeTunnelCLITests(unittest.TestCase):
    def setUp(self):
        executable = os.environ.get("CLOUDFLARED_BIN") or shutil.which("cloudflared")
        if not executable:
            self.skipTest("cloudflared unavailable: ingress validate/rule not run; no live tunnel is started")
        self.executable = str(Path(executable).resolve())
        self.home = self.enterContext(tempfile.TemporaryDirectory(prefix="native-cloudflared-"))

    def cli(self, *args, config=CONFIG):
        # Do not inherit credentials, a user's tunnel config or provider env vars.
        result = subprocess.run(
            [self.executable, "tunnel", "--config", str(config), "ingress", *args],
            cwd=ROOT, env={"PATH": os.environ.get("PATH", ""), "HOME": self.home, "NO_COLOR": "1"},
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def test_installed_cloudflared_validates_actual_example_offline(self):
        self.cli("validate")

    def test_routed_example_selects_the_expected_socket_and_audience(self):
        config = CONFIG.with_name("routes.example.yml")
        self.cli("validate", config=config)
        rules = json.loads(config.read_text(), object_pairs_hook=unique_fields)["ingress"]
        apps = json.loads((ROOT / "routes.example.json").read_text())["apps"]
        for suffix, index, audience in (
            ("/admin", 1, None), ("/admin/login", 1, None),
            ("/members", 2, "a"), ("/members/doc?q=/admin", 2, "a"),
            ("/memberships", 0, "b"), ("/login", 0, "b"), ("/", 0, "b"),
        ):
            with self.subTest(suffix=suffix):
                app = apps[index]
                output = self.cli("rule", f"https://{app['hostname']}{suffix}", config=config)
                rule = rules[int(re.search(r"Matched rule #(\d+)", output, re.IGNORECASE)[1])]
                self.assertEqual(rule["hostname"], app["hostname"])
                if audience is None:
                    self.assertEqual(rule["service"], "http_status:403")
                else:
                    profile = app["access"]["cloudflare_profile"]
                    self.assertEqual(rule["service"], f"unix:/run/{profile}-ingress/nginx.sock")
                    self.assertEqual(rule["originRequest"], {"access": {**ACCESS, "audTag": [audience * 64]}})
        self.assertEqual(rules[-1], {"service": "http_status:404"})

    def test_installed_cloudflared_matches_synthetic_urls_offline(self):
        for url in (*ALLOWED_URLS, *DENIED_URLS):
            with self.subTest(url=url):
                output = self.cli("rule", url)
                match = re.search(r"Matched rule #(\d+)", output, re.IGNORECASE)
                self.assertIsNotNone(match, output)
                self.assertEqual(int(match[1]), 0 if url in ALLOWED_URLS else 1, output)
                self.assertIn(SERVICE if url in ALLOWED_URLS else "http_status:404", output)
