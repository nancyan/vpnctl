"""Offline contract tests for optional 3x-ui bridge (never contacts real servers)."""
import unittest
from unittest.mock import Mock

from tools.xui_bridge import XUIBridge, XUIError, validate_config


TOKEN = "a" * 48


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.client = XUIBridge({
            "url": "http://127.0.0.1:15117", "inbound_id": 3, "api_token": TOKEN
        })
        self.client.api_mode = "legacy"
        self.remote = {
            "id": 3, "protocol": "vless", "port": 443,
            "streamSettings": '{"security":"reality","network":"xhttp"}',
            "settings": {"clients": []},
        }
        self.calls = []

        def fake_api(method, endpoint, data=None):
            self.calls.append((method, endpoint))
            if endpoint == "/get/3":
                return self.remote
            if endpoint == "/addClient":
                user = __import__("json").loads(data["settings"])["clients"][0]
                self.remote["settings"]["clients"].append(dict(user))
                return True
            if endpoint.startswith("/updateClient/"):
                user = __import__("json").loads(data["settings"])["clients"][0]
                records = self.remote["settings"]["clients"]
                for index, old in enumerate(records):
                    if old["id"] == user["id"]:
                        records[index] = dict(user)
                        return True
                raise AssertionError("Missing user")
            raise AssertionError("Unexpected API route: " + endpoint)

        self.client._api = fake_api

    def test_unsafe_origins_rejected(self):
        for origin in (
            "http://132.243.230.238:5117",
            "https://sub.aksellpllus.com",
            "http://localhost:15117",
            "http://127.0.0.1:15117/?token=x",
            "http://evil@127.0.0.1:15117",
            "http://127.0.0.1:15117/../../",
        ):
            with self.subTest(origin=origin):
                with self.assertRaises(XUIError):
                    validate_config({"url": origin, "inbound_id": 3, "api_token": TOKEN})

    def test_ssh_target_cannot_inject_options_or_shell(self):
        for target in ("-oProxyCommand=bad", "root@host;echo", "root@host name"):
            with self.subTest(target=target):
                with self.assertRaises(XUIError):
                    validate_config({
                        "url": "http://127.0.0.1:15117",
                        "inbound_id": 3, "api_token": TOKEN, "ssh_target": target,
                    })

    def test_optional_ssh_forward_is_loopback_only(self):
        from unittest.mock import patch
        config = {
            "url": "http://127.0.0.1:15117",
            "inbound_id": 3, "api_token": TOKEN,
            "ssh_target": "ru-admin-alias",
        }
        bridge = XUIBridge(config)
        with patch("tools.xui_bridge.socket.create_connection", side_effect=OSError):
            with patch("tools.xui_bridge.subprocess.run") as runner:
                runner.return_value.returncode = 0
                self.assertTrue(bridge.ensure_ssh_tunnel())
                argv = runner.call_args.args[0]
                self.assertEqual(argv[0], "ssh")
                self.assertIn("127.0.0.1:15117:127.0.0.1:5117", argv)
                self.assertEqual(argv[-1], "ru-admin-alias")
                self.assertIn("BatchMode=yes", argv)

    def test_create_toggle_preserves_uuid_and_profile_details(self):
        uid = "12345678-1234-4234-8234-123456789abc"
        self.assertTrue(self.client.create("vova", uid))
        remote = self.remote["settings"]["clients"][0]
        self.assertEqual(remote["email"], "vpnctl_vova")
        self.assertEqual(remote["id"], uid)
        self.assertEqual(remote["flow"], "")
        self.assertEqual(remote["totalGB"], 0)
        self.assertTrue(remote["enable"])
        self.assertTrue(self.client.set_enabled("vova", uid, False))
        self.assertFalse(remote is self.remote["settings"]["clients"][0])
        self.assertFalse(self.remote["settings"]["clients"][0]["enable"])
        self.assertFalse(self.client.set_enabled("vova", uid, False))
        self.assertTrue(self.client.set_enabled("vova", uid, True))
        self.assertTrue(self.remote["settings"]["clients"][0]["enable"])

    def test_modern_clients_api_add_and_enable(self):
        import json
        uid = "d3c89c60-4c4f-44ff-bab2-6372a87f173f"
        self.client.api_mode = "modern"
        calls = []

        def modern_api(method, path, data):
            calls.append((method, path))
            if path == "/add":
                self.assertEqual(data["inboundIds"], [3])
                client = data["client"]
                self.assertEqual(client["id"], uid)
                self.assertEqual(client["tgId"], 0)
                self.remote["settings"]["clients"].append(dict(client))
                return True
            if path == "/update/vpnctl_vova":
                self.assertEqual(data, {"enable": False})
                self.remote["settings"]["clients"][0]["enable"] = False
                return True
            raise AssertionError(path)

        self.client._client_api = modern_api
        self.client.create("vova", uid)
        self.client.set_enabled("vova", uid, False)
        self.assertEqual(calls, [
            ("POST", "/add"), ("POST", "/update/vpnctl_vova")
        ])
        self.assertFalse(self.remote["settings"]["clients"][0]["enable"])

    def test_api_version_detected_by_read_only_request(self):
        from tools.xui_bridge import XUIHttpError
        self.client.api_mode = None
        self.client._request_json = Mock(return_value={"success": True, "obj": []})
        self.assertEqual(self.client._client_mode(), "modern")
        self.client._request_json.assert_called_once_with(
            "GET", "/panel/api/clients/list"
        )
        self.client.api_mode = None
        self.client._request_json.side_effect = XUIHttpError(404)
        self.assertEqual(self.client._client_mode(), "legacy")
        self.client.api_mode = None
        self.client._request_json.side_effect = XUIHttpError(401)
        with self.assertRaises(XUIHttpError):
            self.client._client_mode()

    def test_duplicate_email_rejected_without_post(self):
        uid = "12345678-1234-4234-8234-123456789abc"
        self.client.create("vova", uid)
        before = len(self.calls)
        with self.assertRaises(XUIError):
            self.client.create("vova", "d3c89c60-4c4f-44ff-bab2-6372a87f173f")
        self.assertEqual(len(self.calls), before + 1)  # read only, no addClient

    def test_will_not_modify_unmanaged_or_different_uuid(self):
        self.remote["settings"]["clients"] = [
            {"email": "NatalyaRUFIN", "id": "12345678-1234-4234-8234-123456789abc", "enable": True},
        ]
        with self.assertRaises(XUIError):
            self.client.set_enabled("NatalyaRUFIN", "12345678-1234-4234-8234-123456789abc", False)
        self.assertTrue(self.remote["settings"]["clients"][0]["enable"])
        self.assertNotIn(("POST", "/updateClient/12345678-1234-4234-8234-123456789abc"), self.calls)

    def test_wrong_inbound_never_mutates(self):
        self.remote["streamSettings"] = '{"security":"tls","network":"tcp"}'
        with self.assertRaises(XUIError):
            self.client.create("vova", "12345678-1234-4234-8234-123456789abc")
        self.assertEqual([item[0] for item in self.calls], ["GET"])


if __name__ == "__main__":
    unittest.main()
