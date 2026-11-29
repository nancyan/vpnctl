"""Regression tests for dispatch boundaries and subscription deployment opt-in."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import vpnctl

ROOT = Path(__file__).resolve().parents[1]


class SubscriptionCliTests(unittest.TestCase):
    def cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "vpnctl.py"), *args],
                              capture_output=True, text=True, cwd=ROOT, timeout=10)

    def test_root_help_lists_subscription_commands(self):
        result = self.cli("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("subscriptions", result.stdout)
        self.assertIn("publish-subscriptions", result.stdout)

    def test_inventory_value_cannot_trigger_an_offline_command(self):
        result = self.cli("--inventory", "keys", "hosts")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Inventory not found", result.stderr)
        self.assertNotIn("client_uuid", result.stdout)

    def test_host_value_cannot_trigger_an_offline_command(self):
        result = self.cli("status", "--host", "keys", "--apply")
        self.assertEqual(result.returncode, 2)
        self.assertIn("read-only", result.stderr)
        self.assertNotIn("client_uuid", result.stdout)

    def test_subscriptions_help_uses_requested_language(self):
        russian = self.cli("--lang", "ru", "subscriptions", "--help")
        english = self.cli("--lang=en", "subscriptions", "--help")
        self.assertEqual(russian.returncode, 0, russian.stderr)
        self.assertEqual(english.returncode, 0, english.stderr)
        self.assertIn("Локальное управление подписками", russian.stdout)
        self.assertIn("Manage private subscriptions offline", english.stdout)
        self.assertIn("--base-url", self.cli("--lang", "en", "subscriptions", "url", "--help").stdout)

    def test_missing_registry_cannot_render_empty_revocation_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            result = self.cli("--lang", "en", "subscriptions", "--store", str(path / "missing.json"),
                              "render", "--endpoints", str(path / "endpoints.json"),
                              "--output", str(path / "out"))
            self.assertEqual(result.returncode, 2)
            self.assertIn("Registry does not exist", result.stderr)
            self.assertFalse((path / "out").exists())

    def test_publisher_requires_host_bundle_and_apply(self):
        cases = (
            ("--host", "ru_in"),
            ("--host", "ru_in", "--apply"),
            ("--all", "--apply"),
            ("--host", "all", "--apply"),
            ("--host", "ru_in:*", "--apply"),
            ("--host", "ru_in", "--check"),
        )
        for arguments in cases:
            with self.subTest(arguments=arguments):
                result = self.cli("publish-subscriptions", *arguments)
                self.assertEqual(result.returncode, 2)

    def test_publisher_passes_exact_bundle_to_playbook_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            bundle.mkdir(mode=0o700)
            (bundle / "manifest.json").write_text('{"version":1,"format":"vless-base64","files":{}}')
            arguments = ["vpnctl.py", "publish-subscriptions", "--host", "ru_in",
                         "--bundle", str(bundle), "--apply", "--yes"]
            with patch.object(sys, "argv", arguments), patch("vpnctl.shutil.which", return_value="ansible-playbook"), \
                    patch("vpnctl.subprocess.run") as run, redirect_stdout(StringIO()):
                run.return_value.returncode = 0
                self.assertEqual(vpnctl.main(), 0)
            command = run.call_args.args[0]
            self.assertIn(str(ROOT / "playbooks" / "publish-subscriptions.yml"), command)
            self.assertEqual(command[command.index("--limit") + 1], "ru_in")
            import json
            self.assertEqual(json.loads(command[command.index("--extra-vars") + 1]),
                             {"vpnctl_bundle": str(bundle.resolve())})

    def test_publisher_rejects_symlinks_before_connecting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real"
            bundle = real / "bundle"
            bundle.mkdir(parents=True, mode=0o700)
            (bundle / "manifest.json").write_text('{"version":1,"format":"vless-base64","files":{}}')
            alias = root / "alias"
            alias.symlink_to(real, target_is_directory=True)
            direct = root / "bundle-link"
            direct.symlink_to(bundle, target_is_directory=True)
            for unsafe in (alias / "bundle", direct, real / ".." / "real" / "bundle"):
                arguments = ["vpnctl.py", "publish-subscriptions", "--host", "ru_in",
                             "--bundle", str(unsafe), "--apply", "--yes"]
                from contextlib import redirect_stderr
                with self.subTest(path=unsafe), patch.object(sys, "argv", arguments), \
                        patch("vpnctl.subprocess.run") as run, redirect_stderr(StringIO()):
                    self.assertEqual(vpnctl.main(), 2)
                    run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
