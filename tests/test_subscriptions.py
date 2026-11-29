import base64
from copy import deepcopy
from contextlib import redirect_stdout, redirect_stderr
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from tools.subscriptions import (
    SubscriptionError, add_user, atomic_private_json, load_store,
    render_subscriptions, validate_endpoints, vless_link, main,
    validate_store, subscription_url,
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

    def test_foreign_backup_requires_explicit_opt_in(self):
        backup = {**NODE, "id": "DE-Backup", "country": "DE",
                  "address": "de-backup.example.com", "backup": True}
        self.assertEqual(len(validate_endpoints({"nodes": [NODE, backup]})), 2)
        for bad in (
            {**backup, "backup": False},
            {key: value for key, value in backup.items() if key != "backup"},
            {**backup, "backup": "true"},
            {**backup, "role": "exit"},
            {**backup, "publish": False},
            {**backup, "country": "invalid"},
        ):
            with self.subTest(bad=bad.get("country")), self.assertRaises(SubscriptionError):
                validate_endpoints({"nodes": [NODE, bad]})

    def test_two_routes_keep_same_subscription_url_and_original_primary(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = add_user({"version": 1, "users": {}}, "alice")
            backup = {**NODE, "id": "DE-Backup", "country": "DE", "backup": True,
                      "address": "de-backup.example.com"}
            output = Path(tmp) / "two-nodes"
            self.assertEqual(render_subscriptions(
                store, {"nodes": [NODE, backup]}, output, "vless-plain"), 1)
            token = store["users"]["alice"]["token"]
            lines = (output / token).read_text().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn("@ru-in.example.com:443?", lines[0])
            self.assertIn("#RU-Primary", lines[0])
            self.assertIn("@de-backup.example.com:443?", lines[1])
            self.assertIn("#DE-Backup", lines[1])
            self.assertEqual(subscription_url(store, "alice", "https://sub.example.com"),
                             "https://sub.example.com/s/" + token)

    def test_disallows_ip_endpoint(self):
        with self.assertRaises(SubscriptionError):
            validate_endpoints({"nodes": [{**NODE, "address": "192.0.2.1"}]})

    def test_vless_link_contains_only_public_settings(self):
        user = {"uuid": str(uuid.uuid4()), "enabled": True, "token": "K" * 43}
        link = vless_link(user, NODE)
        self.assertTrue(link.startswith("vless://" + user["uuid"] + "@ru-in.example.com:443?"))
        self.assertIn("fp=firefox", link)
        self.assertIn("type=xhttp", link)
        self.assertIn("pbk=" + "A" * 43, link)
        self.assertNotIn("private", link)

    def test_preserves_real_world_xhttp_and_reality_options(self):
        from urllib.parse import parse_qs, urlsplit
        user = {"uuid": str(uuid.uuid4())}
        node = {**NODE, "sni": "api.github.com", "path": "/users",
                "short_id": "42", "mode": "auto", "spx": "/sample-spider-path",
                "host": "", "x_padding_bytes": "100-1000",
                "extra": {"mode": "auto", "scMaxEachPostBytes": "1000000",
                          "xPaddingBytes": "100-1000"}}
        link = vless_link(user, node)
        self.assertIn("fp=firefox", link)
        params = parse_qs(urlsplit(link).query, keep_blank_values=True)
        self.assertEqual(params["spx"], ["/sample-spider-path"])
        self.assertEqual(params["host"], [""])
        self.assertEqual(params["x_padding_bytes"], ["100-1000"])
        self.assertEqual(params["path"], ["/users"])
        self.assertEqual(params["sid"], ["42"])
        self.assertEqual(params["sni"], ["api.github.com"])
        self.assertEqual(params["extra"], [json.dumps(node["extra"], separators=(",", ":"))])
        self.assertEqual(json.loads(params["extra"][0]), node["extra"])

    def test_rejects_unsafe_or_conflicting_extended_options(self):
        bad = [
            ("spx", "not-absolute"), ("spx", "/bad\\nvalue"),
            ("host", "192.0.2.1"), ("host", "example.com\\n"),
            ("x_padding_bytes", "1000-100"), ("x_padding_bytes", "1;evil"),
            ("extra", {"mode": "packet-up"}), ("extra", {"unknown": "x"}),
            ("extra", {"scMaxEachPostBytes": "-1"}),
            ("extra", {"scMaxEachPostBytes": "1000000000"}),
            ("extra", {"xPaddingBytes": "1000-10"}),
            ("extra", {"xPaddingBytes": "100-1000", "token": "private"}),
        ]
        for key, value in bad:
            with self.subTest(key=key, value=value), self.assertRaises(SubscriptionError):
                validate_endpoints({"nodes": [{**NODE, key: value}]})
        with self.assertRaises(SubscriptionError):
            validate_endpoints({"nodes": [{**NODE, "x_padding_bytes": "10-20",
                                            "extra": {"xPaddingBytes": "20-30"}}]})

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
            filenames = [p for p in output.iterdir() if p.name != "manifest.json"]
            self.assertEqual(len(filenames), 1)
            self.assertEqual(filenames[0].name, store["users"]["alice"]["token"])
            self.assertEqual(filenames[0].stat().st_mode & 0o777, 0o600)
            self.assertEqual(output.stat().st_mode & 0o777, 0o700)
            manifest = json.loads((output / "manifest.json").read_text())
            self.assertEqual(manifest, {"version": 1, "format": "vless-base64", "files": {
                filenames[0].name: hashlib.sha256(filenames[0].read_bytes()).hexdigest()}})
            self.assertEqual((output / "manifest.json").stat().st_mode & 0o777, 0o600)
            decoded = base64.b64decode(filenames[0].read_bytes()).decode()
            self.assertIn("@ru-in.example.com:443", decoded)
            self.assertNotIn("NO-OUT", decoded)
            with self.assertRaises(SubscriptionError):
                render_subscriptions(store, {"nodes": [NODE]}, output)

    def test_plain_vless_render_is_opt_in_and_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = add_user({"version": 1, "users": {}}, "alice")
            output = root / "plain"
            self.assertEqual(render_subscriptions(store, {"nodes": [NODE]}, output,
                                                  "vless-plain"), 1)
            token = store["users"]["alice"]["token"]
            content = (output / token).read_bytes()
            self.assertTrue(content.startswith(b"vless://"))
            self.assertTrue(content.endswith(b"\n"))
            self.assertEqual(content.count(b"vless://"), 1)
            self.assertEqual((output / token).stat().st_mode & 0o777, 0o600)
            manifest = json.loads((output / "manifest.json").read_text())
            self.assertEqual(manifest["format"], "vless-plain")
            self.assertEqual(manifest["files"][token], hashlib.sha256(content).hexdigest())

    def test_unknown_subscription_format_rejected_without_creating_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = add_user({"version": 1, "users": {}}, "alice")
            output = Path(tmp) / "invalid"
            with self.assertRaises(SubscriptionError):
                render_subscriptions(store, {"nodes": [NODE]}, output, "not-a-format")
            self.assertFalse(output.exists())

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

    def test_default_firefox_and_invalid_transport_rejected_before_render(self):
        user = {"uuid": str(uuid.uuid4())}
        node = {key: value for key, value in NODE.items() if key != "fingerprint"}
        self.assertIn("fp=firefox", vless_link(user, node))
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "bundle"
            store = add_user({"version": 1, "users": {}}, "alice")
            with self.assertRaises(SubscriptionError):
                render_subscriptions(store, {"nodes": [NODE, {**NODE, "id": "RU2", "mode": "invalid"}]}, output)
            self.assertFalse(output.exists())

    def test_malformed_endpoint_types_and_private_fields_are_rejected(self):
        for key, value in (("id", []), ("public_key", {}), ("short_id", 1),
                           ("path", None), ("port", True), ("fingerprint", {}),
                           ("mode", []), ("private_key", "secret"),
                           ("sni", "192.0.2.1"), ("sni", "127.1"),
                           ("address", "0177.0.0.1"), ("address", "0xc0.0x00.0x02.0x01"),
                           ("path", "/unsafe\tpath"),
                           ("path", "/unsafe\u2028path")):
            with self.subTest(key=key, value=value), self.assertRaises(SubscriptionError):
                validate_endpoints({"nodes": [{**NODE, key: value}]})

    def test_malformed_registry_and_normalized_duplicate_uuid_rejected(self):
        store = add_user({"version": 1, "users": {}}, "alice")
        for bad in ({"version": True, "users": {}}, {"version": 1, "users": []},
                    {"version": 1, "users": {3: store["users"]["alice"]}}):
            with self.subTest(bad=bad), self.assertRaises(SubscriptionError):
                validate_store(bad)
        for key, value in (("uuid", 1), ("token", []), ("enabled", 1), ("unexpected", "secret")):
            bad = deepcopy(store)
            bad["users"]["alice"][key] = value
            with self.subTest(key=key), self.assertRaises(SubscriptionError):
                validate_store(bad)
        duplicate = deepcopy(store)
        duplicate["users"]["bob"] = {**duplicate["users"]["alice"], "token": "B" * 43,
                                     "uuid": store["users"]["alice"]["uuid"].upper()}
        with self.assertRaises(SubscriptionError):
            validate_store(duplicate)

    def test_duplicate_json_keys_and_insecure_private_files_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "users.json"
            store.write_text('{"version":1,"version":1,"users":{}}')
            store.chmod(0o600)
            with self.assertRaises(SubscriptionError):
                load_store(store)
            store.write_text('{"version":1,"users":{}}')
            store.chmod(0o644)
            with self.assertRaises(SubscriptionError):
                load_store(store)
            store.chmod(0o600)
            alias = root / "alias"
            alias.symlink_to(root, target_is_directory=True)
            with self.assertRaises(SubscriptionError):
                load_store(alias / "users.json")
            os.link(store, root / "hardlink.json")
            with self.assertRaises(SubscriptionError):
                load_store(store)

    def test_all_disabled_is_a_valid_empty_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = add_user({"version": 1, "users": {}}, "alice")
            store["users"]["alice"]["enabled"] = False
            output = Path(tmp) / "bundle"
            self.assertEqual(render_subscriptions(store, {"nodes": [NODE]}, output), 0)
            self.assertEqual(json.loads((output / "manifest.json").read_text())["files"], {})
            self.assertEqual({p.name for p in output.iterdir()}, {"manifest.json"})

    def test_failed_render_leaves_no_partial_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "bundle"
            store = add_user({"version": 1, "users": {}}, "alice")
            with patch("tools.subscriptions._write_new_private", side_effect=OSError("secret-path")):
                with self.assertRaises(OSError):
                    render_subscriptions(store, {"nodes": [NODE]}, output)
            self.assertEqual(list(root.iterdir()), [])

    def test_url_origin_validation_and_explicit_secret_output(self):
        store = add_user({"version": 1, "users": {}}, "alice")
        token = store["users"]["alice"]["token"]
        self.assertEqual(subscription_url(store, "alice", "https://SUB.example.com/"),
                         "https://sub.example.com/s/" + token)
        self.assertEqual(subscription_url(store, "alice", "https://sub.example.com:8443"),
                         "https://sub.example.com:8443/s/" + token)
        for url in ("http://sub.example.com", "https://192.0.2.1", "https://127.1",
                    "https://alice:password@sub.example.com", "https://sub.example.com/s/",
                    "https://sub.example.com?", "https://sub.example.com/#",
                    "https://sub.example.com/?token=secret", "https://sub.example.com:0",
                    "https://sub.example.com:65536", "https://sub.example.com:",
                    "https://sub.example.com\n", "https://sub.example.com/#secret"):
            with self.subTest(url=url), self.assertRaises(SubscriptionError):
                subscription_url(store, "alice", url)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "users.json"
            atomic_private_json(path, store)
            out = StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(["--store", str(path), "url", "alice", "--base-url", "https://sub.example.com"]), 0)
            self.assertEqual(out.getvalue().strip(), "https://sub.example.com/s/" + token)
            out = StringIO()
            target = Path(tmp) / "alice.txt"
            with redirect_stdout(out):
                self.assertEqual(main(["--store", str(path), "url", "alice", "--base-url", "https://sub.example.com", "--output", str(target)]), 0)
            self.assertNotIn(token, out.getvalue())
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(target.read_text().strip(), "https://sub.example.com/s/" + token)

    def test_rotation_changes_only_token_and_disabled_urls_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "users.json"
            old = add_user({"version": 1, "users": {}}, "alice")
            atomic_private_json(path, old)
            out = StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(["--store", str(path), "rotate", "alice"]), 0)
                rotated = load_store(path)
                self.assertEqual(main(["--store", str(path), "disable", "alice"]), 0)
            self.assertEqual(old["users"]["alice"]["uuid"], rotated["users"]["alice"]["uuid"])
            self.assertNotEqual(old["users"]["alice"]["token"], rotated["users"]["alice"]["token"])
            self.assertNotIn(rotated["users"]["alice"]["token"], out.getvalue())
            with self.assertRaises(SubscriptionError):
                subscription_url(load_store(path), "alice", "https://sub.example.com")

    def test_filesystem_errors_do_not_disclose_private_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "users.json"
            store = add_user({"version": 1, "users": {}}, "alice")
            atomic_private_json(path, store)
            err = StringIO()
            with patch("tools.subscriptions._read_private", side_effect=OSError("failure " + store["users"]["alice"]["token"])), redirect_stderr(err):
                self.assertEqual(main(["--lang", "en", "--store", str(path), "list"]), 2)
            self.assertNotIn(store["users"]["alice"]["token"], err.getvalue())
            self.assertNotIn(str(path), err.getvalue())

    def test_concurrent_cli_adds_preserve_every_user(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "users.json"
            processes = [subprocess.Popen([sys.executable, str(root / "vpnctl.py"), "subscriptions",
                         "--store", str(path), "add", "user" + str(number)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for number in range(6)]
            for process in processes:
                stdout, stderr = process.communicate(timeout=15)
                self.assertEqual(process.returncode, 0, stderr)
            self.assertEqual(set(load_store(path)["users"]), {"user" + str(n) for n in range(6)})


if __name__ == "__main__":
    unittest.main()
