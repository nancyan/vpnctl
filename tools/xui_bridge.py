"""Optional localhost-only adapter to an existing 3x-ui admin panel.

No public panel calls, password logging, Xray config writes or automatic
publication. Optional SSH forwarding uses existing operator SSH keys.
"""
import argparse
import getpass
import http.cookiejar
import json
import os
import socket
import subprocess
from pathlib import Path
import re
import secrets
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import (
    build_opener, HTTPCookieProcessor, HTTPRedirectHandler, ProxyHandler, Request
)

from tools.subscriptions import _read_private, _safe_path, _private_directory, strict_json


class XUIError(ValueError):
    pass


class XUIHttpError(XUIError):
    def __init__(self, status):
        self.status = status
        super().__init__("3x-ui returned HTTP " + str(status))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise XUIError("3x-ui returned invalid settings") from exc
    if not isinstance(value, dict):
        raise XUIError("3x-ui returned unsupported settings")
    return value


def validate_config(data):
    if not isinstance(data, dict) or set(data) - {
        "url", "inbound_id", "api_token", "username", "password", "ssh_target"
    }:
        raise XUIError("Unsupported 3x-ui connection settings")
    origin = data.get("url")
    if not isinstance(origin, str):
        raise XUIError("3x-ui URL must use a local SSH tunnel")
    parsed = urlsplit(origin)
    if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1"
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or parsed.port is None
            or not 1024 <= parsed.port <= 65535
            or not re.fullmatch(r"(?:/[A-Za-z0-9_-]+)*/?", parsed.path)):
        raise XUIError("Only http://127.0.0.1:<forwarded-port>[/base-path] is permitted")
    inbound_id = data.get("inbound_id")
    if type(inbound_id) is not int or inbound_id <= 0:
        raise XUIError("Provide the numeric ID of the existing VLESS inbound")
    target = data.get("ssh_target")
    if target is not None and (not isinstance(target, str)
            or not re.fullmatch(r"(?:[A-Za-z0-9_.-]+@)?[A-Za-z0-9_.-]{1,253}", target)
            or target.startswith("-")):
        raise XUIError("Invalid SSH target alias")
    credential_fields = set(data) - {"ssh_target"}
    token = data.get("api_token")
    user, password = data.get("username"), data.get("password")
    if token is not None:
        if (credential_fields != {"url", "inbound_id", "api_token"}
                or not isinstance(token, str) or not 16 <= len(token) <= 4096
                or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in token)):
            raise XUIError("Invalid API token settings")
    elif (credential_fields != {"url", "inbound_id", "username", "password"}
          or not isinstance(user, str) or not 1 <= len(user) <= 128
          or not isinstance(password, str) or not 1 <= len(password) <= 4096):
        raise XUIError("Invalid login settings")
    return data


def load_xui_config(path):
    return validate_config(strict_json(_read_private(_safe_path(path))))


class XUIBridge:
    def __init__(self, config):
        self.config = validate_config(config)
        self.origin = self.config["url"].rstrip("/")
        self.inbound_id = self.config["inbound_id"]
        self.opener = build_opener(
            ProxyHandler({}), HTTPCookieProcessor(http.cookiejar.CookieJar()),
            _NoRedirect()
        )
        self.csrf = None
        self.logged_in = False
        self.api_mode = None

    def ensure_ssh_tunnel(self):
        """Try to start a loopback SSH forward, only when operator opted in.

        Uses existing SSH keys/known_hosts; BatchMode forbids any password prompt.
        Never touches server files, Xray or firewall configuration.
        """
        target = self.config.get("ssh_target")
        if not target:
            return False
        port = urlsplit(self.origin).port
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            pass
        args = [
            "ssh", "-fN", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ConnectTimeout=7",
            "-L", "127.0.0.1:" + str(port) + ":127.0.0.1:5117",
            target,
        ]
        try:
            result = subprocess.run(
                args, timeout=12, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, check=False
            )
            return result.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _request_json(self, method, path, body=None, form=False, auth=True):
        if (not re.fullmatch(r"/[A-Za-z0-9_./-]+", path)
                or any(part in (".", "..") for part in path.split("/"))):
            raise XUIError("Unsafe 3x-ui API path")
        headers = {"Accept": "application/json"}
        if auth and self.config.get("api_token"):
            headers["Authorization"] = "Bearer " + self.config["api_token"]
        elif auth and self.csrf and method != "GET":
            headers["X-CSRF-Token"] = self.csrf
        data = None
        if body is not None:
            if form:
                data = urlencode(body).encode("utf-8")
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            else:
                data = json.dumps(body, separators=(",", ":")).encode("utf-8")
                headers["Content-Type"] = "application/json"
        request = Request(self.origin + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=12) as response:
                if response.status != 200:
                    raise XUIError("Unexpected 3x-ui HTTP response")
                raw = response.read(6 * 1024 * 1024 + 1)
                if len(raw) > 6 * 1024 * 1024:
                    raise XUIError("3x-ui response exceeded the size limit")
        except HTTPError as exc:
            raise XUIHttpError(exc.code) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise XUIError("3x-ui is unreachable; check the SSH tunnel") from exc
        try:
            reply = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise XUIError("3x-ui did not return JSON") from exc
        if not isinstance(reply, dict):
            raise XUIError("Unexpected 3x-ui API response")
        return reply

    def _login(self):
        if self.logged_in or self.config.get("api_token"):
            return
        response = self._request_json("POST", "/login", {
            "username": self.config["username"],
            "password": self.config["password"],
        }, form=True, auth=False)
        if response.get("success") is not True:
            raise XUIError("3x-ui login was rejected")
        self.logged_in = True
        # New panels require CSRF on unsafe session requests. Older ones may
        # not expose this endpoint. Never silently bypass an advertised token.
        try:
            token_reply = self._request_json("GET", "/csrf-token", auth=False)
        except XUIError:
            token_reply = {}
        obj = token_reply.get("obj")
        token = obj if isinstance(obj, str) else (
            (obj.get("token") or obj.get("csrfToken") or obj.get("csrf_token"))
            if isinstance(obj, dict) else None
        )
        if isinstance(token, str) and token:
            self.csrf = token

    def _api(self, method, path, body=None):
        self._login()
        reply = self._request_json(method, "/panel/api/inbounds" + path, body)
        if reply.get("success") is not True:
            raise XUIError("3x-ui rejected the operation; inspect the inbound in its panel")
        return reply.get("obj")

    def _client_api(self, method, path, body=None):
        self._login()
        reply = self._request_json(method, "/panel/api/clients" + path, body)
        if reply.get("success") is not True:
            raise XUIError("3x-ui rejected a client operation; inspect the 3x-ui panel")
        return reply.get("obj")

    def _client_mode(self):
        """Choose between new /clients and legacy /inbounds client API by GET."""
        if self.api_mode is not None:
            return self.api_mode
        self._login()
        try:
            response = self._request_json("GET", "/panel/api/clients/list")
        except XUIHttpError as exc:
            if exc.status != 404:
                raise
            self.api_mode = "legacy"
        else:
            if response.get("success") is not True:
                raise XUIError("3x-ui client API version could not be verified")
            self.api_mode = "modern"
        return self.api_mode

    def inbound(self):
        item = self._api("GET", "/get/" + str(self.inbound_id))
        if not isinstance(item, dict) or item.get("id") != self.inbound_id:
            raise XUIError("Configured 3x-ui inbound was not found")
        if item.get("protocol") != "vless" or item.get("port") != 443:
            raise XUIError("Configured inbound is not the expected VLESS port 443")
        transport = _object(item.get("streamSettings"))
        if (transport.get("security") != "reality"
                or transport.get("network") not in ("xhttp", "splithttp")):
            raise XUIError("Configured inbound must use VLESS REALITY + XHTTP")
        settings = _object(item.get("settings"))
        clients = settings.get("clients")
        if not isinstance(clients, list):
            raise XUIError("3x-ui inbound has no supported client list")
        return clients

    @staticmethod
    def email(name):
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}", name):
            raise XUIError("3x-ui-managed name must contain 1-40 ASCII characters")
        return "vpnctl_" + name

    def health(self):
        self.inbound()
        self._client_mode()
        return True

    def create(self, name, user_uuid):
        email = self.email(name)
        clients = self.inbound()
        if any(c.get("email") == email or c.get("id") == user_uuid
               for c in clients if isinstance(c, dict)):
            raise XUIError("This email or UUID already exists in 3x-ui; no changes made")
        client = {
            "id": user_uuid, "flow": "", "email": email,
            "limitIp": 0, "totalGB": 0, "expiryTime": 0,
            "enable": True, "tgId": "", "subId": secrets.token_hex(10)
        }
        if self._client_mode() == "modern":
            modern_client = dict(client)
            modern_client["tgId"] = 0
            self._client_api("POST", "/add", {
                "client": modern_client, "inboundIds": [self.inbound_id]
            })
        else:
            self._api("POST", "/addClient", {
                "id": self.inbound_id,
                "settings": json.dumps({"clients": [client]}, separators=(",", ":"))
            })
        # A successful write must be confirmed before the local registry is saved.
        after = self.inbound()
        if not any(c.get("email") == email and c.get("id") == user_uuid
                   and c.get("enable") is True for c in after if isinstance(c, dict)):
            raise XUIError("3x-ui result is uncertain; inspect the inbound before retrying")
        return True

    def set_enabled(self, name, user_uuid, enabled):
        email = self.email(name)
        matches = [
            c for c in self.inbound()
            if isinstance(c, dict) and c.get("email") == email
            and c.get("id") == user_uuid
        ]
        if len(matches) != 1:
            raise XUIError("The user is not managed by this 3x-ui connection")
        record = matches[0]
        if record.get("enable") is enabled:
            return False
        changed = dict(record)
        changed["enable"] = enabled
        if self._client_mode() == "modern":
            # The current client API supports patch-like updates, preserving
            # credentials, quota, subscription IDs and unrelated clients.
            self._client_api("POST", "/update/" + email, {"enable": enabled})
        else:
            self._api("POST", "/updateClient/" + user_uuid, {
                "id": self.inbound_id,
                "settings": json.dumps({"clients": [changed]}, separators=(",", ":"))
            })
        after = self.inbound()
        if not any(c.get("email") == email and c.get("id") == user_uuid
                   and c.get("enable") is enabled for c in after if isinstance(c, dict)):
            raise XUIError("3x-ui state is uncertain; inspect its panel before retrying")
        return True


def setup(argv=None):
    parser = argparse.ArgumentParser(description="Configure an existing 3x-ui via an SSH tunnel")
    parser.add_argument("--output", default="private/xui-local.json")
    args = parser.parse_args(argv)
    target = _safe_path(args.output)
    if target.exists():
        print("3x-ui settings already exist. Refusing to overwrite them.")
        return 2
    print("First start an SSH tunnel: ssh -N -L 127.0.0.1:15117:127.0.0.1:5117 <RU-IN SSH alias>")
    port = input("Local forwarded port [15117]: ").strip() or "15117"
    base_path = input("3x-ui web base path, if configured (example /my-panel/) []: ").strip()
    inbound_text = input("Existing VLESS REALITY XHTTP inbound numeric ID: ").strip()
    mode = input("Authentication: API token (1) or panel login (2) [1]: ").strip() or "1"
    ssh_target = input("SSH alias for automatic tunnel on next launches (optional): ").strip()
    try:
        config = {"url": "http://127.0.0.1:" + port + base_path, "inbound_id": int(inbound_text)}
        if ssh_target:
            config["ssh_target"] = ssh_target
        if mode == "1":
            config["api_token"] = getpass.getpass("3x-ui API token (hidden): ")
        elif mode == "2":
            config["username"] = input("3x-ui username: ")
            config["password"] = getpass.getpass("3x-ui password (hidden): ")
        else:
            raise XUIError("Unsupported authentication mode")
        bridge = XUIBridge(config)
        bridge.ensure_ssh_tunnel()
        bridge.health()
        _private_directory(target.parent, create=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(config, stream)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        print("3x-ui connection verified. Private configuration saved.")
        return 0
    except (XUIError, OSError, ValueError):
        print("Setup failed. Check the SSH tunnel, inbound ID and credentials. No remote changes made.")
        return 2


if __name__ == "__main__":
    sys.exit(setup())
