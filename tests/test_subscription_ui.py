"""Offline regression tests for local subscription dashboard."""
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

from tools.subscription_ui import Dashboard, page, make_handler
from tools.subscriptions import add_user, atomic_private_json


NODE = {
    "id": "RU-Primary", "role": "entry", "country": "RU", "publish": True,
    "address": "ru-in.example.com", "port": 443, "public_key": "A"*43,
    "short_id": "abcd", "sni": "edge.example.com", "path": "/connect-v1",
}


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.private = self.root / "private"
        self.private.mkdir(mode=0o700)
        self.store = self.private / "users.json"
        self.endpoints = self.private / "endpoints.json"
        self.endpoints.write_text(json.dumps({"nodes": [NODE]}))
        self.endpoints.chmod(0o600)
        self.output = self.private / "bundles"
        self.app = Dashboard(self.store, self.endpoints, self.output,
                             "https://sub.example.com")
        atomic_private_json(self.store, {"version": 1, "users": {}})

    def test_add_user_and_existing_uuid(self):
        uuid = "12345678-1234-4234-8234-123456789abc"
        message = self.app.mutate("add", {"name": ["alice"], "uuid": [uuid]})
        self.assertIn("Реестр", message)
        self.assertEqual(self.app.users()["alice"]["uuid"], uuid)
        self.assertNotIn(uuid, page(self.app))
        self.assertNotIn(self.app.users()["alice"]["token"], page(self.app))

    def test_add_form_does_not_override_name_with_empty_hidden_field(self):
        html = page(self.app)
        self.assertIn('name="name" maxlength="64"', html)
        self.assertNotIn('name="name" value=""', html)

    def test_render_and_show_url_are_explicit(self):
        self.app.mutate("add", {"name": ["alice"]})
        label = self.app.mutate("render", {})
        self.assertIn("Plain VLESS", label)
        bundles = list(self.output.iterdir())
        self.assertEqual(len(bundles), 1)
        from tools.subscription_publish import read_bundle
        manifest, contents = read_bundle(bundles[0])
        self.assertEqual(manifest["format"], "vless-plain")
        self.assertEqual(len(contents), 1)
        token = self.app.users()["alice"]["token"]
        self.assertTrue(contents[token].startswith(b"vless://"))
        self.assertNotIn(token, page(self.app))
        self.app.mutate("url", {"name": ["alice"]})
        self.assertIn("https://sub.example.com/s/", page(self.app))

    def test_styles_have_matching_csp_nonce(self):
        import re
        from tools.subscription_ui import content_security_policy
        markup = page(self.app)
        match = re.search(r'<style nonce="([^"]+)">', markup)
        self.assertIsNotNone(match)
        nonce = match.group(1)
        self.assertIn("style-src 'nonce-" + nonce + "'", markup)
        self.assertIn("style-src 'nonce-" + nonce + "'", content_security_policy(nonce))
        self.assertIn(".topbar", markup)
        self.assertIn("Управление подписками", markup)

    def test_rotation_requires_manual_input_in_form(self):
        self.app.mutate("add", {"name": ["alice"]})
        markup = page(self.app)
        self.assertIn('name="confirm" placeholder="ROTATE"', markup)
        self.assertNotIn('type="hidden" name="confirm" value="ROTATE"', markup)
        self.assertIn('>⋯ Ещё</summary>', markup)

    def test_xui_provision_success_preserves_existing_user(self):
        from unittest.mock import Mock
        existing = "12345678-1234-4234-8234-123456789abc"
        self.app.mutate("add", {"name": ["NatalyaRUFIN"], "uuid": [existing]})
        before = dict(self.app.users()["NatalyaRUFIN"])
        self.app.xui = Mock()
        result = self.app.mutate("add", {"name": ["vova"], "uuid": [""]})
        users = self.app.users()
        self.assertIn("3x-ui", result)
        self.assertEqual(users["NatalyaRUFIN"], before)
        self.assertIn("vova", users)
        self.app.xui.create.assert_called_once_with("vova", users["vova"]["uuid"])

    def test_xui_failure_keeps_local_registry_unchanged(self):
        from unittest.mock import Mock
        from tools.xui_bridge import XUIError
        self.app.xui = Mock()
        self.app.xui.create.side_effect = XUIError("No tunnel")
        with self.assertRaises(XUIError):
            self.app.mutate("add", {"name": ["vova"], "uuid": [""]})
        self.assertEqual(self.app.users(), {})

    def test_xui_remote_disable_requires_explicit_confirmation(self):
        from unittest.mock import Mock
        uid = "12345678-1234-4234-8234-123456789abc"
        self.app.mutate("add", {"name": ["vova"], "uuid": [uid]})
        self.app.xui = Mock()
        with self.assertRaises(ValueError):
            self.app.mutate("xui_toggle", {
                "name": ["vova"], "desired": ["disable"], "confirm": ["wrong"]
            })
        self.app.xui.set_enabled.assert_not_called()
        self.app.mutate("xui_toggle", {
            "name": ["vova"], "desired": ["disable"], "confirm": ["BLOCK"]
        })
        self.app.xui.set_enabled.assert_called_once_with("vova", uid, False)
        self.assertFalse(self.app.users()["vova"]["enabled"])

    def test_disabling_user_removes_from_next_bundle_only(self):
        self.app.mutate("add", {"name": ["alice"]})
        self.app.mutate("disable", {"name": ["alice"]})
        with self.assertRaises(ValueError):
            self.app.generate()
        self.assertFalse(self.app.users()["alice"]["enabled"])

    def test_publish_requires_configuration_and_confirmation(self):
        self.app.mutate("add", {"name": ["alice"]})
        self.app.mutate("render", {})
        bundle = next(self.output.iterdir()).name
        with self.assertRaises(ValueError):
            self.app.mutate("publish", {"bundle": [bundle], "confirm": ["PUBLISH"]})
        enabled = Dashboard(self.store, self.endpoints, self.output,
                            "https://sub.example.com", self.root / "inventory.yml", "test_vps")
        with self.assertRaises(ValueError):
            enabled.mutate("publish", {"bundle": [bundle], "confirm": ["no"]})
        with patch("tools.subscription_ui.subprocess.run") as runner:
            runner.return_value.returncode = 0
            message = enabled.mutate("publish", {"bundle": [bundle], "confirm": ["PUBLISH"]})
            self.assertIn("Ansible", message)
            argv = runner.call_args.args[0]
            self.assertIn("test_vps", argv)
            self.assertIn("--apply", argv)
            self.assertNotIn("shell", runner.call_args.kwargs)

    def test_url_is_escaped_in_html_and_unknown_operation_rejected(self):
        self.app.mutate("add", {"name": ["alice"]})
        with self.assertRaises(ValueError):
            self.app.mutate("unexpected", {})
        with self.assertRaises(ValueError):
            self.app.bundle_path("../../etc")
        with self.assertRaises(ValueError):
            self.app.mutate("rotate", {"name": ["alice"]})
        before = self.app.users()["alice"]["token"]
        self.app.mutate("rotate", {"name": ["alice"], "confirm": ["ROTATE"]})
        self.assertNotEqual(before, self.app.users()["alice"]["token"])


if __name__ == "__main__":
    unittest.main()
