import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.monitor import MonitorError, load_config, run, main


class MonitorTests(unittest.TestCase):
    def config(self, targets):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "monitor.json"
        path.write_text(json.dumps({"version": 1, "targets": targets}))
        return path

    def test_valid_targets_and_single_shot_results(self):
        targets = [
            {"name": "ru-in", "kind": "tcp", "host": "ru.example.com", "port": 443},
            {"name": "subscription", "kind": "https", "host": "sub.example.com",
             "port": 9443, "path": "/healthz", "expected_status": 204},
        ]
        self.assertEqual(load_config(self.config(targets)), targets)
        with patch("tools.monitor.probe", side_effect=[
            {"name": "ru-in", "kind": "tcp", "state": "healthy", "reason": "ok", "latency_ms": 10},
            {"name": "subscription", "kind": "https", "state": "unreachable", "reason": "timeout", "latency_ms": 50},
        ]):
            report = run(targets)
        self.assertEqual(report["state"], "degraded")
        self.assertEqual(len(report["results"]), 2)
        self.assertIn("timestamp", report)

    def test_never_accepts_subscription_paths_or_credentials(self):
        bad_targets = [
            {"name": "sub", "host": "sub.example.com", "port": 443, "kind": "https", "path": "/s/secret"},
            {"name": "bad", "host": "sub.example.com", "port": 443, "kind": "tcp", "token": "secret"},
            {"name": "bad", "host": "user:pass@example.com", "port": 443, "kind": "tls"},
            {"name": "bad", "host": "sub.example.com", "port": True, "kind": "tcp"},
            {"name": "bad", "host": "sub.example.com", "port": 443, "kind": "https", "timeout": 0},
        ]
        for target in bad_targets:
            with self.subTest(target=target["name"]), self.assertRaises(MonitorError):
                load_config(self.config([target]))

    def test_duplicate_names_rejected(self):
        target = {"name": "same", "host": "example.com", "port": 443, "kind": "tcp"}
        with self.assertRaises(MonitorError):
            load_config(self.config([target, target]))

    def test_probe_failure_does_not_trigger_mutation(self):
        from tools.monitor import probe
        target = {"name": "unreachable", "host": "invalid.example", "port": 443, "kind": "tcp"}
        with patch("tools.monitor.socket.create_connection", side_effect=TimeoutError):
            report = probe(target)
        self.assertEqual(report["state"], "unreachable")
        self.assertEqual(report["reason"], "timeout")

    def test_cli_reports_failed_health_with_exit_one(self):
        target = {"name": "ru", "host": "ru.example.com", "port": 443, "kind": "tcp"}
        path = self.config([target])
        with patch("tools.monitor.probe", return_value={
            "name": "ru", "kind": "tcp", "state": "unreachable", "reason": "timeout", "latency_ms": 1
        }), patch("builtins.print"):
            self.assertEqual(main(["--config", str(path), "--json"]), 1)


if __name__ == "__main__":
    unittest.main()
