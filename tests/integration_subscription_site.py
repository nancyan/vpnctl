#!/usr/bin/env python3
"""Privileged integration gate for an ephemeral GitHub Actions Ubuntu runner.

Never invoked by unittest discovery. This intentionally changes system NGINX and
CA trust, and therefore refuses ordinary/local execution. Uses synthetic data.
"""
import argparse
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "sub.test.example.com"
CLOCK_DOMAIN = "clock.test.example.com"
CLOCK_BODY = b"vpnctl-ci-clock-preserved\n"
TOKEN_A, TOKEN_B = "A" * 43, "B" * 43
VHOST = Path("/etc/nginx/sites-enabled/zz-vpnctl-subscriptions.conf")
CLOCK_VHOST = Path("/etc/nginx/sites-enabled/vpnctl-ci-clock.conf")
HELPER = Path("/usr/local/libexec/vpnctl-subscription-publish.py")
PUBLISHED = Path("/var/lib/vpnctl/subscriptions")
TRUST = Path("/usr/local/share/ca-certificates/vpnctl-ci.crt")


class TestFailure(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise TestFailure(message)


def run(command, *, expected_success=True):
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=240)
    if expected_success and result.returncode:
        tasks = [line.strip() for line in result.stdout.splitlines() if line.startswith("TASK [")]
        # Task names aid debugging without dumping payloads or private filenames.
        tail = "; ".join(tasks[-3:])
        raise TestFailure(f"Command {Path(command[0]).name} failed (exit {result.returncode}). {tail}")
    return result


def snapshot(path):
    if path.is_symlink():
        return ("symlink", os.readlink(path), hashlib.sha256(path.read_bytes()).hexdigest())
    if path.exists():
        return ("file", hashlib.sha256(path.read_bytes()).hexdigest())
    return ("absent",)


def private_file(path, value):
    with path.open("xb") as stream:
        path.chmod(0o600)
        stream.write(value)


def make_bundle(path, token=None, address="ru-primary.example.com"):
    path.mkdir(mode=0o700)
    manifest = {"version": 1, "format": "vless-base64", "files": {}}
    body = None
    if token:
        link = ("vless://12345678-1234-4234-8234-123456789abc@" + address + ":443"
                "?encryption=none&security=reality&type=xhttp&sni=edge.example.com"
                "&fp=firefox&pbk=" + "C" * 43 + "&sid=abcd&path=%2Fconnect-v1&mode=auto#RU-Test\n")
        body = base64.b64encode(link.encode()) + b"\n"
        private_file(path / token, body)
        manifest["files"][token] = hashlib.sha256(body).hexdigest()
    private_file(path / "manifest.json", json.dumps(manifest).encode())
    return body


def https(path, *, sni=DOMAIN, host=DOMAIN):
    context = ssl.create_default_context()
    if sni is None:
        context.check_hostname = False  # Still verify the test CA chain.
    with socket.create_connection(("127.0.0.1", 9443), timeout=5) as raw:
        with context.wrap_socket(raw, server_hostname=sni) as connection:
            request = f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n"
            connection.sendall(request.encode("ascii"))
            response = http.client.HTTPResponse(connection)
            response.begin()
            return response.status, dict(response.getheaders()), response.read()


def assert_clock():
    status, _, body = https("/", sni=None, host="unknown.test.example.com")
    require(status == 200 and body == CLOCK_BODY, "The existing default HTTPS clock was changed")


def wait_clock_listener():
    # NGINX reload signals the master; the new worker may bind slightly later.
    for attempt in range(20):
        try:
            assert_clock()
            return
        except (OSError, http.client.HTTPException):
            if attempt == 19:
                raise
            time.sleep(0.1)


def execute_playbook(inventory, bundle, *, extra=None, succeeds=True):
    variables = {"vpnctl_bundle": str(bundle)}
    variables.update(extra or {})
    command = [sys.executable, "-m", "ansible.cli.playbook", "-i", str(inventory),
               str(ROOT / "playbooks/publish-subscriptions.yml"), "--limit", "ci_publisher",
               "--extra-vars", json.dumps(variables)]
    result = run(command, expected_success=succeeds)
    if not succeeds:
        require(result.returncode != 0, "Invalid TLS configuration unexpectedly succeeded")
        require("Restore the previous subscription vhost" in result.stdout,
                "The failed publication did not execute the configuration rollback")


def certificate(temp):
    ca, ca_key = temp / "ca.crt", temp / "ca.key"
    cert, key, csr = temp / "server.crt", temp / "server.key", temp / "server.csr"
    run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-subj", "/CN=vpnctl-CI-Test-CA", "-keyout", str(ca_key), "-out", str(ca),
         "-addext", "basicConstraints=critical,CA:TRUE",
         "-addext", "keyUsage=critical,keyCertSign,cRLSign"])
    run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + DOMAIN,
         "-keyout", str(key), "-out", str(csr)])
    extensions = temp / "server.ext"
    private_file(extensions, ("subjectAltName=DNS:" + DOMAIN + ",DNS:" + CLOCK_DOMAIN + "\n"
                 "basicConstraints=critical,CA:FALSE\n"
                 "keyUsage=critical,digitalSignature,keyEncipherment\n"
                 "extendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n").encode())
    run(["openssl", "x509", "-req", "-in", str(csr), "-CA", str(ca), "-CAkey", str(ca_key),
         "-CAcreateserial", "-days", "2", "-extfile", str(extensions), "-out", str(cert)])
    shutil.copyfile(ca, TRUST)
    TRUST.chmod(0o644)
    run(["update-ca-certificates"])
    return cert, key


def integration():
    # Refuse pre-existing managed state before ANY system mutation, including CA trust.
    owned = (VHOST, CLOCK_VHOST, HELPER, PUBLISHED, TRUST)
    require(not any(path.exists() or path.is_symlink() for path in owned),
            "CI-only paths already exist; refusing to overwrite or clean them")
    preserved = {path: snapshot(path) for path in (
        Path("/etc/nginx/nginx.conf"), Path("/etc/nginx/sites-available/default"),
        Path("/etc/nginx/sites-enabled/default"))}
    parent_existed = PUBLISHED.parent.exists()
    helper_parent_existed = HELPER.parent.exists()
    require(shutil.which("nginx") is not None, "Install NGINX before running this CI gate")
    initial_service = run(["systemctl", "is-active", "nginx"], expected_success=False).returncode == 0
    old_umask = os.umask(0o077)
    try:
        with tempfile.TemporaryDirectory(prefix="vpnctl-ci-") as directory:
            temp = Path(directory)
            cert, key = certificate(temp)
            CLOCK_VHOST.write_text(
                "server {\n    listen 127.0.0.1:9443 ssl;\n    server_name " + CLOCK_DOMAIN + ";\n"
                "    ssl_certificate " + str(cert) + ";\n    ssl_certificate_key " + str(key) + ";\n"
                "    location / { default_type text/plain; return 200 'vpnctl-ci-clock-preserved\\n'; }\n}\n")
            CLOCK_VHOST.chmod(0o644)
            run(["nginx", "-t"])
            run(["systemctl", "reload" if initial_service else "start", "nginx"])
            wait_clock_listener()
            inventory = temp / "inventory.json"
            private_file(inventory, json.dumps({"all": {"hosts": {"ci_publisher": {
                "ansible_connection": "local", "ansible_python_interpreter": "/usr/bin/python3",
                "vpnctl_subscription_host": True, "vpnctl_subscription_domain": DOMAIN,
                "vpnctl_subscription_listen": "127.0.0.1:9443",
                "vpnctl_subscription_certificate": str(cert), "vpnctl_subscription_certificate_key": str(key),
                "vpnctl_subscription_title": "vpnctl CI", "vpnctl_subscription_update_hours": 1,
            }}}}).encode())
            one, two, empty = temp / "one", temp / "two", temp / "empty"
            body_a = make_bundle(one, TOKEN_A)
            body_b = make_bundle(two, TOKEN_B, "ru-backup.example.com")
            make_bundle(empty)

            print("Checking first publication through the actual Ansible role", flush=True)
            execute_playbook(inventory, one)
            status, headers, body = https("/s/" + TOKEN_A)
            require(status == 200 and body == body_a, "First published subscription did not match its bundle")
            require(headers.get("Cache-Control") == "no-store", "Subscription response permits caching")
            assert_clock()
            current = os.readlink(PUBLISHED / "current")

            print("Checking identical publication is idempotent", flush=True)
            execute_playbook(inventory, one)
            require(os.readlink(PUBLISHED / "current") == current, "Identical publication replaced the active set")

            print("Checking token rotation and stale-token HTTP rejection", flush=True)
            execute_playbook(inventory, two)
            require(https("/s/" + TOKEN_A)[0] == 404, "Rotated token remains available")
            status, _, body = https("/s/" + TOKEN_B)
            require(status == 200 and body == body_b, "Replacement subscription is unavailable")
            previous_config, current = VHOST.read_bytes(), os.readlink(PUBLISHED / "current")

            print("Checking invalid TLS configuration restores the previous vhost", flush=True)
            wrong_key = temp / "wrong.key"
            run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(wrong_key)])
            execute_playbook(inventory, one, extra={"vpnctl_subscription_certificate_key": str(wrong_key)}, succeeds=False)
            require(VHOST.read_bytes() == previous_config, "Failed publication did not restore the exact vhost")
            require(os.readlink(PUBLISHED / "current") == current, "Failed publication changed the current bundle")
            require(https("/s/" + TOKEN_B)[0] == 200 and https("/s/" + TOKEN_A)[0] == 404,
                    "Failed publication changed live token access")
            assert_clock()

            print("Checking an empty publication revokes all subscription URLs", flush=True)
            execute_playbook(inventory, empty)
            require(https("/s/" + TOKEN_B)[0] == 404, "Disabled token remains available")
            assert_clock()
            require(all(snapshot(path) == before for path, before in preserved.items()),
                    "An unrelated NGINX configuration was modified")
    finally:
        # Every path below was confirmed absent above; never remove pre-existing data.
        for path in (VHOST, CLOCK_VHOST, HELPER, TRUST):
            path.unlink(missing_ok=True)
        if PUBLISHED.exists():
            shutil.rmtree(PUBLISHED)
        for parent, existed in ((PUBLISHED.parent, parent_existed), (HELPER.parent, helper_parent_existed)):
            if not existed and parent.exists():
                try:
                    parent.rmdir()
                except OSError:
                    # Never remove unrelated files if another process created one.
                    pass
        try:
            run(["update-ca-certificates"])
            run(["nginx", "-t"])
            run(["systemctl", "reload" if initial_service else "stop", "nginx"])
        finally:
            os.umask(old_umask)
    print("PASS: real Ansible HTTPS publication, rotation, revocation, rollback and default-site preservation", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-system-test", action="store_true")
    args = parser.parse_args()
    if not args.allow_system_test or os.environ.get("GITHUB_ACTIONS") != "true" or os.geteuid() != 0:
        print("REFUSED: requires an ephemeral GitHub Actions runner, root, and --allow-system-test", file=sys.stderr)
        return 2
    try:
        integration()
        return 0
    except (OSError, http.client.HTTPException, subprocess.TimeoutExpired, TestFailure) as exc:
        # Credentials here are synthetic, but keep logs restricted to phase/task names.
        message = str(exc) if isinstance(exc, TestFailure) else "System operation failed; inspect the last reported CI phase"
        print("FAIL: " + message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
