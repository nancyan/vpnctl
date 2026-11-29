import base64
from contextlib import redirect_stderr, redirect_stdout
import grp
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.subscription_publish import PublishError, main, publish, read_bundle

ROOT = Path(__file__).resolve().parents[1]
UID = "12345678-1234-4234-8234-123456789abc"
TOKEN_A = "A" * 43
TOKEN_B = "B" * 43


def payload(address="ru-in.example.com"):
    line = (f"vless://{UID}@{address}:443?encryption=none&security=reality&type=xhttp"
            "&sni=edge.example.com&fp=firefox&pbk=" + "C" * 43
            + "&sid=abcd&path=%2Fconnect-v1&mode=auto#RU-Primary\n")
    return base64.b64encode(line.encode()) + b"\n"


def bundle(path, entries):
    path.mkdir(mode=0o700)
    manifest = {"version": 1, "format": "vless-base64", "files": {}}
    for token, value in entries.items():
        target = path / token
        target.write_bytes(value)
        target.chmod(0o600)
        manifest["files"][token] = hashlib.sha256(value).hexdigest()
    target = path / "manifest.json"
    target.write_text(json.dumps(manifest))
    target.chmod(0o600)
    return path


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.group = grp.getgrgid(os.getgid()).gr_name
        self.dest = self.root / "published"

    def test_generated_extended_reality_xhttp_bundle_is_accepted(self):
        from tools.subscriptions import add_user, render_subscriptions
        node = {
            "id": "RU-Primary", "role": "entry", "country": "RU",
            "publish": True, "address": "ru-in.example.com", "port": 443,
            "public_key": "C" * 43, "short_id": "42",
            "sni": "api.github.com", "path": "/users",
            "fingerprint": "firefox", "mode": "auto",
            "spx": "/spider-path", "host": "",
            "x_padding_bytes": "100-1000",
            "extra": {"mode": "auto", "scMaxEachPostBytes": "1000000",
                      "xPaddingBytes": "100-1000"},
        }
        store = add_user({"version": 1, "users": {}}, "alice", UID)
        src = self.root / "extended"
        self.assertEqual(render_subscriptions(store, {"nodes": [node]}, src), 1)
        manifest, contents = read_bundle(src)
        self.assertEqual(len(contents), 1)
        self.assertEqual(len(manifest["files"]), 1)
        self.assertTrue(publish(src, self.dest, self.group)["changed"])

    def test_plain_bundle_is_accepted_and_published_without_reencoding(self):
        plain = base64.b64decode(payload())
        src = bundle(self.root / "plain", {TOKEN_A: plain})
        manifest_path = src / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["format"] = "vless-plain"
        manifest_path.write_text(json.dumps(manifest))
        found, contents = read_bundle(src)
        self.assertEqual(found["format"], "vless-plain")
        self.assertEqual(contents[TOKEN_A], plain)
        self.assertTrue(publish(src, self.dest, self.group)["changed"])
        self.assertEqual((self.dest / "current" / TOKEN_A).read_bytes(), plain)

    def test_plain_bundle_still_rejects_invalid_nodes_and_format_confusion(self):
        valid_plain = base64.b64decode(payload())
        cases = [
            ("bad-address", valid_plain.replace(b"ru-in.example.com", b"192.0.2.1"), "vless-plain"),
            ("not-vless", b"https://example.com/\\n", "vless-plain"),
            ("base64-as-plain", payload(), "vless-plain"),
            ("plain-as-base64", valid_plain, "vless-base64"),
            ("missing-newline", valid_plain.rstrip(b"\\n"), "vless-plain"),
            ("unknown-format", valid_plain, "vless-json"),
        ]
        for name, content, format_name in cases:
            with self.subTest(name=name):
                src = bundle(self.root / name, {TOKEN_A: content})
                manifest_path = src / "manifest.json"
                manifest = json.loads(manifest_path.read_text())
                manifest["format"] = format_name
                manifest_path.write_text(json.dumps(manifest))
                with self.assertRaises(PublishError):
                    read_bundle(src)

    def test_rejects_extended_field_mismatch_and_unknown_params(self):
        from urllib.parse import urlencode
        base = {
            "encryption": "none", "security": "reality", "type": "xhttp",
            "sni": "api.github.com", "fp": "firefox", "pbk": "C" * 43,
            "sid": "42", "path": "/users", "mode": "auto",
            "spx": "/spider-path", "host": "", "x_padding_bytes": "100-1000",
            "extra": json.dumps({"mode": "auto", "scMaxEachPostBytes": "1000000",
                                 "xPaddingBytes": "100-1000"}),
        }
        cases = [
            {"unknown": "foo"},
            {"spx": "bad-path"},
            {"x_padding_bytes": "1000-1"},
            {"extra": '{"mode":"packet-up"}'},
            {"extra": '{"xPaddingBytes":"99-100"}'},
            {"extra": '{"mode":"auto","mode":"auto"}'},
        ]
        for i, mutation in enumerate(cases):
            with self.subTest(i=i):
                params = dict(base)
                params.update(mutation)
                line = f"vless://{UID}@ru-in.example.com:443?" + urlencode(params) + "#RU-Primary\n"
                src = bundle(self.root / f"invalid-{i}", {TOKEN_A: base64.b64encode(line.encode()) + b"\n"})
                with self.assertRaises(PublishError):
                    read_bundle(src)

    def test_validated_publication_is_private_and_idempotent(self):
        src = bundle(self.root / "one", {TOKEN_A: payload()})
        first = publish(src, self.dest, self.group)
        previous = os.readlink(self.dest / "current")
        self.assertEqual(first, {"changed": True, "count": 1, "cleanup_pending": False, "durability_confirmed": True})
        active = self.dest / "current" / TOKEN_A
        self.assertEqual(active.read_bytes(), payload())
        self.assertEqual(active.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o750)
        second = publish(src, self.dest, self.group)
        self.assertFalse(second["changed"])
        self.assertEqual(os.readlink(self.dest / "current"), previous)

    def test_replacement_removes_rotated_and_disabled_tokens(self):
        one = bundle(self.root / "one", {TOKEN_A: payload(), TOKEN_B: payload()})
        publish(one, self.dest, self.group)
        new_token = "D" * 43
        two = bundle(self.root / "two", {new_token: payload("ru-backup.example.com")})
        publish(two, self.dest, self.group)
        self.assertFalse((self.dest / "current" / TOKEN_A).exists())
        self.assertFalse((self.dest / "current" / TOKEN_B).exists())
        self.assertEqual((self.dest / "current" / new_token).read_bytes(), payload("ru-backup.example.com"))
        self.assertEqual(len(list((self.dest / "releases").iterdir())), 1)
        empty = bundle(self.root / "empty", {})
        publish(empty, self.dest, self.group)
        self.assertFalse((self.dest / "current" / new_token).exists())

    def test_failed_validation_keeps_previous_publication(self):
        original = bundle(self.root / "one", {TOKEN_A: payload()})
        publish(original, self.dest, self.group)
        current = os.readlink(self.dest / "current")
        bad = bundle(self.root / "bad", {TOKEN_B: payload()})
        (bad / TOKEN_B).write_bytes(b"corrupted")
        with self.assertRaises(PublishError):
            publish(bad, self.dest, self.group)
        self.assertEqual(os.readlink(self.dest / "current"), current)
        self.assertEqual((self.dest / "current" / TOKEN_A).read_bytes(), payload())

    def test_failed_commit_preserves_old_set_and_cleans_candidate(self):
        first = bundle(self.root / "one", {TOKEN_A: payload()})
        publish(first, self.dest, self.group)
        current = os.readlink(self.dest / "current")
        second = bundle(self.root / "two", {TOKEN_B: payload()})
        with patch("tools.subscription_publish.os.replace", side_effect=OSError("simulated full disk")):
            with self.assertRaises(OSError):
                publish(second, self.dest, self.group)
        self.assertEqual(os.readlink(self.dest / "current"), current)
        self.assertEqual(len(list((self.dest / "releases").iterdir())), 1)
        self.assertFalse(list(self.dest.glob(".current-*")))

    def test_restrictive_umask_does_not_break_new_publication(self):
        src = bundle(self.root / "one", {TOKEN_A: payload()})
        previous = os.umask(0o077)
        try:
            self.assertTrue(publish(src, self.dest, self.group)["changed"])
        finally:
            os.umask(previous)
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o750)

    def test_post_commit_sync_error_reports_active_new_set_without_rollback(self):
        src = bundle(self.root / "one", {TOKEN_A: payload()})
        from tools.subscription_publish import _sync_directory

        def fail_after_commit(path):
            if path == self.dest:
                raise OSError("simulated directory sync failure")
            return _sync_directory(path)

        with patch("tools.subscription_publish._sync_directory", side_effect=fail_after_commit):
            result = publish(src, self.dest, self.group)
        self.assertTrue(result["changed"])
        self.assertFalse(result["durability_confirmed"])
        self.assertEqual((self.dest / "current" / TOKEN_A).read_bytes(), payload())

    def test_deferred_cleanup_is_retried_for_an_identical_bundle(self):
        first = bundle(self.root / "one", {TOKEN_A: payload()})
        publish(first, self.dest, self.group)
        second = bundle(self.root / "two", {TOKEN_B: payload()})
        with patch("tools.subscription_publish.shutil.rmtree", side_effect=OSError("temporary cleanup failure")):
            result = publish(second, self.dest, self.group)
        self.assertTrue(result["cleanup_pending"])
        self.assertFalse((self.dest / "current" / TOKEN_A).exists())
        self.assertEqual(len(list((self.dest / "releases").iterdir())), 2)
        result = publish(second, self.dest, self.group)
        self.assertFalse(result["changed"])
        self.assertFalse(result["cleanup_pending"])
        self.assertEqual(len(list((self.dest / "releases").iterdir())), 1)

    def test_rejects_extra_files_symlinks_hardlinks_and_permissions(self):
        for kind in ("extra", "symlink", "hardlink", "public_file", "public_dir", "ancestor_link"):
            with self.subTest(kind=kind):
                src = bundle(self.root / kind, {TOKEN_A: payload()})
                if kind == "extra":
                    (src / "users.json").write_text("private registry")
                elif kind in ("symlink", "hardlink"):
                    original = src / TOKEN_A
                    backup = self.root / (kind + "-payload")
                    original.rename(backup)
                    if kind == "symlink":
                        original.symlink_to(backup)
                    else:
                        os.link(backup, original)
                elif kind == "public_file":
                    (src / TOKEN_A).chmod(0o644)
                elif kind == "public_dir":
                    src.chmod(0o755)
                else:
                    link = self.root / "alias"
                    link.symlink_to(self.root, target_is_directory=True)
                    src = link / kind
                with self.assertRaises((PublishError, OSError)):
                    read_bundle(src)

    def test_refuses_unmanaged_or_unsafe_current_destination(self):
        src = bundle(self.root / "one", {TOKEN_A: payload()})
        self.dest.mkdir(mode=0o750)
        # The publisher requires the directory to belong to its reader group.
        # Set that precondition so this test exercises unmanaged files/current.
        os.chown(self.dest, -1, os.getgid())
        # mkdir mode is masked by the controller umask (often 077).
        self.dest.chmod(0o750)
        (self.dest / "unrelated").write_text("keep me")
        with self.assertRaises(PublishError):
            publish(src, self.dest, self.group)
        self.assertEqual((self.dest / "unrelated").read_text(), "keep me")
        (self.dest / "unrelated").unlink()
        publish(src, self.dest, self.group)
        (self.dest / "current").unlink()
        (self.dest / "current").symlink_to(self.root / "one")
        with self.assertRaises(PublishError):
            publish(src, self.dest, self.group)

    def test_bad_manifest_types_traversal_and_unknown_fields_rejected(self):
        for index, update in enumerate((
            {"version": True}, {"files": []}, {"files": {"../escape": "0" * 64}},
            {"files": {TOKEN_A: 5}}, {"private_key": "do not serve"},
        )):
            with self.subTest(update=update):
                src = bundle(self.root / str(index), {TOKEN_A: payload()})
                path = src / "manifest.json"
                data = json.loads(path.read_text())
                data.update(update)
                path.write_text(json.dumps(data))
                with self.assertRaises(PublishError):
                    read_bundle(src)
        src = bundle(self.root / "duplicate", {})
        (src / "manifest.json").write_text('{"version":1,"version":1,"format":"vless-base64","files":{}}')
        with self.assertRaises(PublishError):
            read_bundle(src)

    def test_non_subscription_content_rejected_even_with_valid_checksum(self):
        cases = (b"not base64", base64.b64encode(b"private data"), payload("192.0.2.10"),
                 payload("127.1"), payload("0177.0.0.1"), payload("0xc0.0x00.0x02.0x01"))
        for index, value in enumerate(cases):
            with self.subTest(index=index):
                src = bundle(self.root / str(index), {TOKEN_A: value})
                with self.assertRaises(PublishError):
                    read_bundle(src)

    def test_cli_does_not_disclose_tokens_uuid_or_secret_filenames(self):
        src = bundle(self.root / "one", {TOKEN_A: payload()})
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(["--validate-only", "--source", str(src)]), 0)
            (src / TOKEN_A).unlink()
            self.assertEqual(main(["--validate-only", "--source", str(src)]), 2)
            self.assertEqual(main(["--validate-only", "--source", str(src / TOKEN_A)]), 2)
        for secret in (TOKEN_A, UID, str(src)):
            self.assertNotIn(secret, out.getvalue() + err.getvalue())

    def test_concurrent_publishers_leave_one_complete_set(self):
        one = bundle(self.root / "one", {TOKEN_A: payload(), TOKEN_B: payload()})
        two = bundle(self.root / "two", {"D" * 43: payload("ru-backup.example.com")})
        # Establish the managed root, then race complete updates.
        publish(one, self.dest, self.group)
        processes = []
        for source in (one, two):
            command = [sys.executable, str(ROOT / "tools/subscription_publish.py"),
                       "--source", str(source), "--destination", str(self.dest), "--group", self.group]
            processes.append(subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        for process in processes:
            out, err = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, err)
            self.assertNotIn(TOKEN_A, out + err)
        names = {p.name for p in (self.dest / "current").iterdir()} - {".manifest.json"}
        self.assertIn(names, ({TOKEN_A, TOKEN_B}, {"D" * 43}))


if __name__ == "__main__":
    unittest.main()
