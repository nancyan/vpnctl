"""Offline, private v2RayTun-compatible subscription registry and renderer.

No network access. No modification of 3x-ui or production hosts.
"""
import argparse
import base64
import json
import ipaddress
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
from urllib.parse import quote, urlencode
import uuid

TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
KEY_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
SHORT_RE = re.compile(r"^(?:[A-Fa-f0-9]{2}){1,8}$")
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
HOST_RE = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


class SubscriptionError(ValueError):
    pass


def validate_store(data):
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("users"), dict):
        raise SubscriptionError("Invalid registry: expected version=1 and users object")
    tokens = set()
    for name, item in data["users"].items():
        if not LABEL_RE.fullmatch(name) or not isinstance(item, dict):
            raise SubscriptionError("Invalid user record")
        try:
            uuid.UUID(item["uuid"])
        except (ValueError, KeyError, TypeError) as exc:
            raise SubscriptionError("Invalid UUID for user " + name) from exc
        if type(item.get("enabled")) is not bool or not TOKEN_RE.fullmatch(str(item.get("token", ""))):
            raise SubscriptionError("Invalid state or token for user " + name)
        if item["token"] in tokens:
            raise SubscriptionError("Duplicate subscription token")
        tokens.add(item["token"])
    return data


def load_store(path):
    path = Path(path)
    if path.is_symlink():
        raise SubscriptionError("Registry must not be a symlink")
    if not path.exists():
        return {"version": 1, "users": {}}
    if not path.is_file():
        raise SubscriptionError("Registry must be a regular file")
    return validate_store(json.loads(path.read_text(encoding="utf-8")))


def atomic_private_json(path, data):
    path = Path(path)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise SubscriptionError("Unsafe registry target")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Require a private parent; avoid leaking UUIDs and token filenames.
    if path.parent.stat().st_mode & 0o077:
        raise SubscriptionError("Registry directory must have mode 0700")
    fd, temp = tempfile.mkstemp(prefix=".vpnctl-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def add_user(data, name, user_uuid=None):
    validate_store(data)
    if not LABEL_RE.fullmatch(name):
        raise SubscriptionError("User ID must be 1-64 ASCII letters, digits, dot, dash or underscore")
    if name in data["users"]:
        raise SubscriptionError("User already exists")
    try:
        uid = str(uuid.UUID(user_uuid)) if user_uuid else str(uuid.uuid4())
    except ValueError as exc:
        raise SubscriptionError("Invalid UUID") from exc
    if any(rec["uuid"] == uid for rec in data["users"].values()):
        raise SubscriptionError("UUID already assigned to another user")
    data["users"][name] = {"uuid": uid, "token": secrets.token_urlsafe(32), "enabled": True}
    return data


def validate_endpoints(data):
    if not isinstance(data, dict) or not isinstance(data.get("nodes"), list) or not data["nodes"]:
        raise SubscriptionError("Expected nonempty nodes array")
    used = set()
    for node in data["nodes"]:
        if not isinstance(node, dict) or node.get("role") != "entry" or node.get("publish") is not True or node.get("country") != "RU":
            raise SubscriptionError("Only explicitly published RU entry nodes can appear in subscriptions")
        if node.get("id") in used or not LABEL_RE.fullmatch(str(node.get("id", ""))):
            raise SubscriptionError("Duplicate or invalid node id")
        used.add(node["id"])
        host = node.get("address", "")
        if not isinstance(host, str) or not HOST_RE.fullmatch(host):
            raise SubscriptionError("Client endpoint address must be a DNS hostname")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise SubscriptionError("Raw IP addresses are forbidden in subscription endpoints")
        if type(node.get("port")) is not int or not 1 <= node["port"] <= 65535:
            raise SubscriptionError("Invalid endpoint port")
        if not KEY_RE.fullmatch(str(node.get("public_key", ""))):
            raise SubscriptionError("Invalid Reality public key")
        if not SHORT_RE.fullmatch(str(node.get("short_id", ""))):
            raise SubscriptionError("Invalid short ID")
        sni = node.get("sni")
        if not isinstance(sni, str) or not HOST_RE.fullmatch(sni):
            raise SubscriptionError("Invalid Reality SNI")
        path = node.get("path")
        if not isinstance(path, str) or not path.startswith("/") or any(c in path for c in ("?", "#", "\r", "\n", " ")):
            raise SubscriptionError("Invalid XHTTP path")
        if node.get("fingerprint", "chrome") not in ("chrome", "firefox"):
            raise SubscriptionError("Unsupported fingerprint")
    return data["nodes"]


def vless_link(user, node):
    params = {
        "encryption": "none",
        "security": "reality",
        "type": "xhttp",
        "sni": node["sni"],
        "fp": node.get("fingerprint", "chrome"),
        "pbk": node["public_key"],
        "sid": node["short_id"],
        "path": node["path"],
        "mode": node.get("mode", "auto"),
    }
    if params["mode"] not in ("auto", "packet-up", "stream-up", "stream-one"):
        raise SubscriptionError("Unsupported XHTTP mode")
    return ("vless://" + user["uuid"] + "@" + node["address"] + ":" + str(node["port"])
            + "?" + urlencode(params) + "#" + quote(node["id"], safe=""))


def render_subscriptions(store, endpoints, output):
    validate_store(store)
    nodes = validate_endpoints(endpoints)
    output = Path(output)
    if output.is_symlink() or (output.exists() and (not output.is_dir() or any(output.iterdir()))):
        raise SubscriptionError("Output directory must not exist or must be empty")
    if output.exists():
        if output.stat().st_mode & 0o077:
            raise SubscriptionError("Existing output directory must have mode 0700")
    else:
        output.mkdir(parents=True, mode=0o700)
    output.chmod(0o700)
    count = 0
    for name, user in sorted(store["users"].items()):
        if not user["enabled"]:
            continue
        lines = [vless_link(user, n) for n in nodes]
        body = base64.b64encode(("\n".join(lines) + "\n").encode("utf-8")) + b"\n"
        target = output / user["token"]
        # No directory traversal: tokens are restricted to URL-safe 43 characters.
        with target.open("xb") as stream:
            os.chmod(target, 0o600)
            stream.write(body)
        count += 1
    return count


def main(argv=None):
    parser = argparse.ArgumentParser(description="Offline subscription management; no server changes")
    parser.add_argument("--store", required=True, help="Private user registry JSON (mode 0600)")
    commands = parser.add_subparsers(dest="action", required=True)
    add = commands.add_parser("add")
    add.add_argument("name")
    add.add_argument("--uuid", help="Existing user UUID for migration from 3x-ui")
    for action in ("disable", "enable", "rotate"):
        sub = commands.add_parser(action)
        sub.add_argument("name")
    commands.add_parser("list")
    render = commands.add_parser("render")
    render.add_argument("--endpoints", required=True)
    render.add_argument("--output", required=True)
    args = parser.parse_args(argv)

    try:
        store = load_store(args.store)
        if args.action == "add":
            add_user(store, args.name, args.uuid)
            atomic_private_json(args.store, store)
            print("Added user:", args.name, "(credentials stored privately)")
        elif args.action in ("disable", "enable", "rotate"):
            if args.name not in store["users"]:
                raise SubscriptionError("Unknown user")
            user = store["users"][args.name]
            if args.action == "rotate":
                other_tokens = {u["token"] for n, u in store["users"].items() if n != args.name}
                while True:
                    new_token = secrets.token_urlsafe(32)
                    if new_token not in other_tokens:
                        break
                user["token"] = new_token
            else:
                user["enabled"] = (args.action == "enable")
            atomic_private_json(args.store, store)
            print(args.action.capitalize(), ":", args.name)
        elif args.action == "list":
            for name, user in sorted(store["users"].items()):
                print(name, "enabled" if user["enabled"] else "disabled")
        elif args.action == "render":
            endpoint_path = Path(args.endpoints)
            if endpoint_path.is_symlink():
                raise SubscriptionError("Endpoints must not be a symlink")
            endpoints = json.loads(endpoint_path.read_text(encoding="utf-8"))
            count = render_subscriptions(store, endpoints, args.output)
            print("Rendered", count, "private subscriptions to", args.output)
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print("ERROR:", exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
