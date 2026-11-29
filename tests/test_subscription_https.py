"""Real NGINX/TLS integration on loopback only, with synthetic credentials."""
import base64
import grp
import http.client
import importlib.util
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import unittest

from tools.subscription_publish import publish
from test_subscription_publish import TOKEN_A, TOKEN_B, bundle, payload

ROOT = Path(__file__).resolve().parents[1]
NGINX = os.environ.get("VPNCTL_NGINX_BINARY") or shutil.which("nginx") or shutil.which("nginx", path="/usr/sbin:/usr/local/sbin")
AVAILABLE = bool(NGINX and shutil.which("openssl") and importlib.util.find_spec("jinja2"))
if os.environ.get("VPNCTL_REQUIRE_NGINX_TESTS") == "1" and not AVAILABLE:
    raise RuntimeError("NGINX, OpenSSL and Jinja2 are required for subscription HTTPS integration tests")


@unittest.skipUnless(AVAILABLE, "Install NGINX, OpenSSL and Jinja2 to run local HTTPS integration")
class SubscriptionHttpsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from jinja2 import Environment, StrictUndefined
        cls.temporary = tempfile.TemporaryDirectory(prefix="vpnctl-https-")
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.root = Path(cls.temporary.name)
        cls.dest = cls.root / "published"
        cls.group = grp.getgrgid(os.getgid()).gr_name
        cls.cert, cls.key = cls.root / "cert.pem", cls.root / "key.pem"
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=sub.example.com", "-addext", "subjectAltName=DNS:sub.example.com,DNS:edge.example.com",
            "-keyout", str(cls.key), "-out", str(cls.cert),
        ], check=True, capture_output=True)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = sock.getsockname()[1]
        context = {
            "vpnctl_subscription_listen": f"127.0.0.1:{cls.port}",
            "vpnctl_subscription_domain": "sub.example.com",
            "vpnctl_subscription_certificate": str(cls.cert),
            "vpnctl_subscription_certificate_key": str(cls.key),
            "vpnctl_subscription_title": "Частный VPN",
            "vpnctl_subscription_update_hours": 1,
        }
        env = Environment(undefined=StrictUndefined)
        env.filters["b64encode"] = lambda value: base64.b64encode(value.encode()).decode()
        template = (ROOT / "roles/subscription_site/templates/subscriptions.conf.j2").read_text()
        vhost = env.from_string(template).render(**context)
        vhost = vhost.replace("/var/lib/vpnctl/subscriptions", str(cls.dest))
        (cls.root / "subscription.conf").write_text(vhost)
        (cls.root / "logs").mkdir()
        # An existing clock/default vhost must retain its fallback behavior.
        config = f'''worker_processes 1;
pid {cls.root}/nginx.pid;
error_log {cls.root}/error.log info;
events {{ worker_connections 64; }}
http {{
    access_log {cls.root}/access.log;
    client_body_temp_path {cls.root}/body;
    proxy_temp_path {cls.root}/proxy;
    fastcgi_temp_path {cls.root}/fastcgi;
    uwsgi_temp_path {cls.root}/uwsgi;
    scgi_temp_path {cls.root}/scgi;
    server {{
        listen 127.0.0.1:{cls.port} ssl;
        server_name edge.example.com;
        ssl_certificate {cls.cert};
        ssl_certificate_key {cls.key};
        location / {{ return 200 "clock website"; }}
    }}
    include {cls.root}/subscription.conf;
}}
'''
        conf = cls.root / "nginx.conf"
        conf.write_text(config)
        command = [NGINX, "-p", str(cls.root) + "/", "-c", str(conf)]
        subprocess.run(command + ["-t"], check=True, capture_output=True)
        cls.process = subprocess.Popen(command + ["-g", "daemon off; master_process off;"],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        cls.addClassCleanup(cls.stop_nginx)
        cls.ssl_context = ssl.create_default_context(cafile=str(cls.cert))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if cls.process.poll() is not None:
                raise RuntimeError("NGINX failed to start: " + cls.process.stderr.read().decode())
            try:
                if cls.request("GET", "/healthz")[0] == 204:
                    break
            except OSError:
                time.sleep(0.03)
        else:
            raise RuntimeError("NGINX did not become ready")

    @classmethod
    def stop_nginx(cls):
        if cls.process.poll() is None:
            cls.process.terminate()
            try:
                cls.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cls.process.kill()
                cls.process.wait(timeout=5)
        cls.process.stderr.close()

    @classmethod
    def request(cls, method, path, headers=None, domain="sub.example.com"):
        # Connect to loopback, preserving actual TLS hostname verification + SNI.
        raw = socket.create_connection(("127.0.0.1", cls.port), timeout=3)
        tls = cls.ssl_context.wrap_socket(raw, server_hostname=domain)
        connection = http.client.HTTPSConnection(domain, cls.port, timeout=3, context=cls.ssl_context)
        connection.sock = tls
        try:
            connection.request(method, path, headers={"Host": domain, **(headers or {})})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_https_publication_refresh_rotation_and_disable(self):
        first = bundle(self.root / "first", {TOKEN_A: payload()})
        publish(first, self.dest, self.group)
        status, headers, body = self.request("GET", "/s/" + TOKEN_A)
        self.assertEqual(status, 200)
        self.assertEqual(body, payload())
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["profile-update-interval"], "1")
        self.assertEqual(base64.b64decode(headers["profile-title"].removeprefix("base64:")).decode(), "Частный VPN")
        self.assertNotIn("ETag", headers)
        self.assertEqual(self.request("HEAD", "/s/" + TOKEN_A)[2], b"")
        self.assertEqual(self.request("POST", "/s/" + TOKEN_A)[0], 405)
        self.assertEqual(self.request("GET", "/s/" + TOKEN_A, {"If-Modified-Since": "Wed, 21 Oct 2099 07:28:00 GMT"})[0], 200)
        # Updating entry DNS preserves the same token URL and needs no reload.
        refreshed = bundle(self.root / "refreshed", {TOKEN_A: payload("ru-new.example.com")})
        publish(refreshed, self.dest, self.group)
        self.assertEqual(self.request("GET", "/s/" + TOKEN_A)[2], payload("ru-new.example.com"))
        rotated = bundle(self.root / "rotated", {TOKEN_B: payload()})
        publish(rotated, self.dest, self.group)
        self.assertEqual(self.request("GET", "/s/" + TOKEN_A)[0], 404)
        self.assertEqual(self.request("GET", "/s/" + TOKEN_B)[0], 200)
        empty = bundle(self.root / "disabled", {})
        publish(empty, self.dest, self.group)
        self.assertEqual(self.request("GET", "/s/" + TOKEN_B)[0], 404)
        self.assertEqual(self.request("GET", "/healthz")[0], 204)

    def test_directory_traversal_listing_and_unrelated_site(self):
        for path in ("/", "/s/", "/manifest.json", "/current/", "/releases/", "/s/../manifest.json",
                     "/s/%2e%2e/manifest.json", "/s/" + "Z" * 43):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0], 404)
        self.assertEqual(self.request("GET", "/", domain="edge.example.com")[2], b"clock website")

    def test_secret_request_paths_do_not_reach_logs(self):
        self.request("GET", "/s/" + TOKEN_A)
        self.request("GET", "/s/" + TOKEN_B)
        self.request("POST", "/s/" + TOKEN_A)
        for path in (self.root / "access.log", self.root / "error.log"):
            text = path.read_text() if path.exists() else ""
            self.assertNotIn(TOKEN_A, text)
            self.assertNotIn(TOKEN_B, text)


if __name__ == "__main__":
    unittest.main()
