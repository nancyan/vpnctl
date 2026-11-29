import base64
import json
from pathlib import Path
import tempfile
import unittest
import uuid

from tools.subscriptions import (
    SubscriptionError, add_user, atomic_private_json, load_store,
    render_subscriptions, validate_endpoints, vless_link, main,
)

NODE = {
    "id": "RU-Primary",
    "role": "entry",
    "country": "RU",
    "publish": True,
    "address": "ru-in.example.com",
    "port": 443,
    "public_key": "A" * 43,
    "short_id": "a1b2c3d4",
    "sni": "edge.example.com",
    "path": "/connect-v1",
    "fingerprint": "firefox",
}


class SubscriptionsTests(unittest.TestCase):
    def test_add_unique_tokens_and_uuid_migration(self):
        data = {"version": 1, "users": {}}
        add_user(data, "alice")
        previous = str(uuid.uuid4())
        add_user(data, "bob", previous)
        self.assertEqual(data["users"]["bob"]["uuid"], previous)
        self.assertNotEqual(data["users"]["alice"]["token"], data["users"]["bob"]["token"])
        with self.assertRaises(SubscriptionError):
            add_user(data, "duplicate", previous)
        with self.assertRaises(SubscriptionError):
            add_user(data, "alice")

    def test_unsafe_endpoint_roles_rejected(self):
        for role in ("relay", "exit"):
            with self.subTest(role=role):
                with self.assertRaises(SubscriptionError):
                    validate_endpoints({"nodes": [{**NODE, "role": role}]})
        with self.assertRaises(SubscriptionError):
            validate_endpoints({"nodes": [{**NODE, "publish": False}]})

    def test_rejects_non_russian_endpoint(self):
        with self.assertRaises(SubscriptionError):
            validate_endpoints({"nodes": [{**NODE, "country": "NO"}]})

    def test_disallows_ip_endpoint(self):
        with self.assertRaises(SubscriptionError):
            validate_endpoints({"nodes": [{**NODE, "address": "132.243.230.238"}]})

    def test_vless_link_contains_only_public_settings(self):
        user = {"uuid": str(uuid.uuid4()), "enabled": True, "token": "K" * 43}
        link = vless_link(user, NODE)
        self.assertTrue(link.startswith("vless://" + user["uuid"] + "@ru-in.example.com:443?"))
        self.assertIn("fp=firefox", link)
        self.assertIn("type=xhttp", link)
        self.assertIn("pbk=" + "A" * 43, link)
        self.assertNotIn("private", link)

    def test_offline_render_is_base64_subscription_and_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = {"version": 1, "users": {}}
            add_user(store, "alice")
            add_user(store, "bob")
            store["users"]["bob"]["enabled"] = False
            output = root / "subscriptions"
            count = render_subscriptions(store, {"nodes": [NODE]}, output)
            self.assertEqual(count, 1)
            filenames = [p for p in output.iterdir()]
            self.assertEqual(len(filenames), 1)
            self.assertEqual(filenames[0].name, store["users"]["alice"]["token"])
            self.assertEqual(filenames[0].stat().st_mode & 0o777, 0o600)
            self.assertEqual(output.stat().st_mode & 0o777, 0o700)
            decoded = base64.b64decode(filenames[0].read_bytes()).decode()
            self.assertIn("@ru-in.example.com:443", decoded)
            self.assertNotIn("NO-OUT", decoded)
            with self.assertRaises(SubscriptionError):
                render_subscriptions(store, {"nodes": [NODE]}, output)

    def test_registry_writes_private_and_no_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "private"
            folder.mkdir(mode=0o700)
            target = folder / "users.json"
            data = {"version": 1, "users": {}}
            add_user(data, "alice")
            atomic_private_json(target, data)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(load_store(target), data)
            link = folder / "link.json"
            link.symlink_to(target)
            with self.assertRaises(SubscriptionError):
                load_store(link)

    def test_cli_does_not_print_token_or_uuid(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "private"
            folder.mkdir(mode=0o700)
            path = folder / "users.json"
            from contextlib import redirect_stdout
            from io import StringIO
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["--store", str(path), "add", "alice"]), 0)
                self.assertEqual(main(["--store", str(path), "list"]), 0)
            store = load_store(path)
            self.assertNotIn(store["users"]["alice"]["token"], output.getvalue())
            self.assertNotIn(store["users"]["alice"]["uuid"], output.getvalue())


if __name__ == "__main__":
    unittest.main()
