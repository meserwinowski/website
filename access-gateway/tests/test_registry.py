import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from access_gateway.registry import RegistryError, load_registry


EXAMPLE = Path(__file__).resolve().parents[1] / "registry.example.json"


class RegistryTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "registry.json"
        self.data = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        self.game, self.gallery = self.data["apps"]

    def load(self):
        self.path.write_text(json.dumps(self.data), encoding="utf-8")
        return load_registry(self.path)

    def test_only_enabled_exact_hosts_and_aliases_resolve(self):
        self.game["enabled"] = True
        registry = self.load()
        game = registry.enabled_host("game.example.test")
        self.assertIsNotNone(game)
        self.assertIs(registry.enabled_host("games.example.test"), game)
        self.assertIs(registry.enabled_app("family-game"), game)
        self.assertIsNone(registry.enabled_app("family-gallery"))
        for hostname in ("gallery.example.test", "other.game.example.test", "example.test", "GAME.example.test"):
            with self.subTest(hostname=hostname):
                self.assertIsNone(registry.enabled_host(hostname))

    def test_rejects_wildcards_paths_urls_and_ip_addresses(self):
        for hostname in (
            "*.example.test",
            "game.example.test/dad/",
            "https://game.example.test",
            "game.example.test:443",
            "127.0.0.1",
            "0x7f.0x0.0x0.0x1",
        ):
            with self.subTest(hostname=hostname):
                self.game["hostname"] = hostname
                with self.assertRaisesRegex(RegistryError, "exact lowercase DNS hostname"):
                    self.load()

    def test_disabled_app_still_reserves_its_identifiers(self):
        self.gallery["hostname"] = "games.example.test"
        with self.assertRaisesRegex(RegistryError, "duplicate hostname or alias"):
            self.load()
        self.gallery["hostname"] = "gallery.example.test"
        self.gallery["app_id"] = self.game["app_id"]
        with self.assertRaisesRegex(RegistryError, "duplicate app ID"):
            self.load()

    def test_cloudflare_apps_cannot_share_policy_or_application(self):
        other = deepcopy(self.gallery)
        other.update(app_id="other-gallery", hostname="other.example.test")
        self.data["apps"].append(other)
        for field in ("policy_id", "application_id"):
            with self.subTest(field=field):
                other["auth"] = {**self.gallery["auth"], field: "another-resource-id"}
                with self.assertRaisesRegex(RegistryError, "Access applications and policies cannot be shared"):
                    self.load()

    def test_password_apps_cannot_share_session_keys(self):
        other = deepcopy(self.game)
        other.update(app_id="other-game", hostname="other.example.test", aliases=[])
        self.data["apps"].append(other)
        with self.assertRaisesRegex(RegistryError, "session key references cannot be shared"):
            self.load()

    def test_rejects_incompatible_mode_fields_without_echoing_input(self):
        self.game["auth"]["api_token"] = "synthetic-token-not-for-output"
        with self.assertRaisesRegex(RegistryError, "unexpected fields") as result:
            self.load()
        self.assertNotIn("synthetic-token", str(result.exception))

    def test_rejects_duplicate_json_fields(self):
        self.path.write_text('{"version": 1, "version": 2, "apps": []}', encoding="utf-8")
        with self.assertRaisesRegex(RegistryError, "duplicate field"):
            load_registry(self.path)

    def test_rejects_values_that_would_loosen_the_activation_or_session_policy(self):
        for field, value, message in (
            ("enabled", "false", "expected a boolean"),
            ("session_days", 0, "from 1 to 7"),
            ("session_days", 8, "from 1 to 7"),
            ("session_days", 1.5, "from 1 to 7"),
            ("session_days", True, "from 1 to 7"),
        ):
            with self.subTest(field=field):
                self.game[field] = value
                with self.assertRaisesRegex(RegistryError, message):
                    self.load()
                del self.game[field]

    def test_shorter_sessions_apply_only_to_shared_password_mode(self):
        self.game["session_days"] = 2
        self.assertEqual(self.load().apps["family-game"].session_days, 2)
        self.gallery["session_days"] = 2
        with self.assertRaisesRegex(RegistryError, "Cloudflare sessions are fixed at 7 days"):
            self.load()

    def test_routes_use_segment_boundaries_and_disabled_children_do_not_fall_back(self):
        self.data = json.loads(EXAMPLE.with_name("routes.example.json").read_text())
        root, child = self.data["apps"][:2]
        root["enabled"] = True
        self.assertIsNone(self.load().enabled_route(root["hostname"], "/admin/file"))
        child.update(enabled=True, path="/admin/")
        registry = self.load()
        for path in ("/admin", "/admin/", "/admin/index.html?tab=1", "/admin/api/save"):
            self.assertEqual(registry.enabled_route(root["hostname"], path).app_id, "game-admin")
        for path in ("/", "/administrator", "/play?next=/admin"):
            self.assertEqual(registry.enabled_route(root["hostname"], path).app_id, "family-game")
        for path in ("", "/admin/../", "/admin%2Ffile", "//admin", "/admin\\file"):
            self.assertIsNone(registry.enabled_route(root["hostname"], path))

    def test_children_must_cover_parent_aliases_in_either_order(self):
        self.data = json.loads(EXAMPLE.with_name("routes.example.json").read_text())
        self.data["apps"][0]["aliases"] = ["other.example.test"]
        for _ in range(2):
            with self.assertRaisesRegex(RegistryError, "same hostnames"):
                self.load()
            self.data["apps"].reverse()

    def test_rejects_ambiguous_and_incomplete_policies(self):
        for fields in (
            {"path": "/"}, {"path": "/login"}, {"path": "/admin/../"}, {"path": "/login-assets"},
            {"access": {"internet": "both", "tailscale": "password"}},
            {"access": {"internet": "password", "tailscale": "none"}},
            {"access": {"internet": "password", "tailscale": "blocked", "cloudflare_profile": "family"}},
        ):
            with self.subTest(fields=fields), self.assertRaises(RegistryError):
                self.data = json.loads(EXAMPLE.with_name("routes.example.json").read_text())
                self.data["apps"][1].update(fields)
                self.load()
