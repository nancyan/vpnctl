#!/usr/bin/env python3
"""Validate and atomically publish an entire subscription bundle.

Standalone stdlib helper copied to the subscription host by Ansible. It never
reads the user registry, modifies Xray, or logs tokens, payloads or input paths.
Only the `current` symlink is served by the dedicated HTTPS vhost.
"""
import argparse
import base64
import binascii
from contextlib import contextmanager
import fcntl
import grp
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import sys
from urllib.parse import parse_qs, unquote, urlsplit
import uuid

TOKEN = re.compile(r"[A-Za-z0-9_-]{43}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
RELEASE = re.compile(r"[0-9a-f]{32}\Z")
HOST = re.compile(r"(?=.{1,253}\Z)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+\Z")
MARKER = b"vpnctl-subscriptions-v1\n"
MAX_MANIFEST = 2 * 1024 * 1024
MAX_PAYLOAD = 1024 * 1024
MAX_TOTAL = 64 * 1024 * 1024
MAX_FILES = 10000


class PublishError(ValueError):
    """A secret-free error safe for ordinary operator output."""


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PublishError("Duplicate JSON field")
        result[key] = value
    return result


def _plain_path(path):
    """Do not resolve away evidence of symlinks in path components."""
    raw = Path(path).expanduser()
    if ".." in raw.parts:
        raise PublishError("Parent traversal is not permitted")
    path = Path(os.path.abspath(raw))
    for part in (*reversed(path.parents), path):
        if part.is_symlink():
            raise PublishError("Symlink path components are not permitted")
    return path


def _read_regular(path, maximum, private=True, group=None):
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        mask = 0o077 if private else 0o037
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or info.st_mode & mask
                or (group is not None and info.st_gid != group)
                or info.st_size > maximum):
            raise PublishError("Unsafe bundle file or file size")
        content = stream.read(maximum + 1)
        if len(content) > maximum:
            raise PublishError("Bundle file exceeds size limit")
        return content


def _hostname(value):
    if not isinstance(value, str) or not HOST.fullmatch(value):
        return False
    try:
        ipaddress.ip_address(value)
    except ValueError:
        # inet_aton also accepts short or octal forms that ip_address rejects.
        return value.rsplit(".", 1)[-1][0].isalpha()
    return False


def _valid_padding(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,7}(?:-[0-9]{1,7})?", value):
        return False
    parts = [int(part) for part in value.split("-")]
    return all(part <= 1000000 for part in parts) and parts[0] <= parts[-1]


def _validate_payload(content, subscription_format="vless-base64"):
    try:
        if subscription_format == "vless-base64":
            # Renderer writes a single base64 line and an optional final LF.
            body = content[:-1] if content.endswith(b"\n") else content
            decoded = base64.b64decode(body, validate=True).decode("utf-8")
        elif subscription_format == "vless-plain":
            decoded = content.decode("utf-8")
            if not decoded.endswith("\n") or "\r" in decoded:
                raise ValueError
        else:
            raise ValueError
        lines = decoded.splitlines()
        if not lines or len(lines) > 100:
            raise ValueError
        user_uuid = None
        required = {"encryption", "security", "type", "sni", "fp", "pbk", "sid", "path", "mode"}
        for line in lines:
            parsed = urlsplit(line)
            identifier = str(uuid.UUID(parsed.username or ""))
            params = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
            if (parsed.scheme != "vless" or parsed.password is not None
                    or not _hostname(parsed.hostname) or not 1 <= (parsed.port or 0) <= 65535
                    or parsed.path or not required.issubset(params)
                    or set(params) - required - {"spx", "host", "x_padding_bytes", "extra"}
                    or any(len(values) != 1 for values in params.values())):
                raise ValueError
            values = {key: value[0] for key, value in params.items()}
            if (values["encryption"] != "none" or values["security"] != "reality"
                    or values["type"] != "xhttp" or not _hostname(values["sni"])
                    or values["fp"] not in ("firefox", "chrome")
                    or not TOKEN.fullmatch(values["pbk"])
                    or not re.fullmatch(r"(?:[0-9a-fA-F]{2}){1,8}", values["sid"])
                    or values["mode"] not in ("auto", "packet-up", "stream-up", "stream-one")
                    or not values["path"].startswith("/")
                    or any(c.isspace() or ord(c) < 32 or c in "?#" for c in values["path"])
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", unquote(parsed.fragment))):
                raise ValueError
            if "spx" in values and (not values["spx"].startswith("/")
                    or len(values["spx"]) > 2048
                    or any(ord(c) <= 32 or ord(c) == 127 or c in "?#\\\\" for c in values["spx"])):
                raise ValueError
            if "host" in values and values["host"] != "" and not _hostname(values["host"]):
                raise ValueError
            if "x_padding_bytes" in values and not _valid_padding(values["x_padding_bytes"]):
                raise ValueError
            if "extra" in values:
                extra = json.loads(values["extra"], object_pairs_hook=_unique_object)
                if (not isinstance(extra, dict) or not extra
                        or set(extra) - {"mode", "scMaxEachPostBytes", "xPaddingBytes"}
                        or any(not isinstance(v, str) for v in extra.values())):
                    raise ValueError
                if "mode" in extra and extra["mode"] != values["mode"]:
                    raise ValueError
                if "scMaxEachPostBytes" in extra and (
                        not re.fullmatch(r"[0-9]{1,9}", extra["scMaxEachPostBytes"])
                        or not 1 <= int(extra["scMaxEachPostBytes"]) <= 100000000):
                    raise ValueError
                if "xPaddingBytes" in extra and (
                        not _valid_padding(extra["xPaddingBytes"])
                        or ("x_padding_bytes" in values
                            and extra["xPaddingBytes"] != values["x_padding_bytes"])):
                    raise ValueError
            if user_uuid is not None and identifier != user_uuid:
                raise ValueError
            user_uuid = identifier
    except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
        raise PublishError("Invalid VLESS subscription payload") from exc


def read_bundle(source):
    """Read a private, flat, fully checksummed bundle before any host changes."""
    source = _plain_path(source)
    info = source.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PublishError("Bundle directory must be private and owned by the operator")
    raw = _read_regular(source / "manifest.json", MAX_MANIFEST)
    try:
        manifest = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, UnicodeError) as exc:
        raise PublishError("Invalid bundle manifest") from exc
    if (not isinstance(manifest, dict) or set(manifest) != {"version", "format", "files"}
            or type(manifest["version"]) is not int or manifest["version"] != 1
            or manifest["format"] not in ("vless-base64", "vless-plain") or not isinstance(manifest["files"], dict)
            or len(manifest["files"]) > MAX_FILES):
        raise PublishError("Unsupported bundle manifest")
    for token, digest in manifest["files"].items():
        if not isinstance(token, str) or not TOKEN.fullmatch(token) or not isinstance(digest, str) or not SHA256.fullmatch(digest):
            raise PublishError("Invalid manifest entry")
    if {p.name for p in source.iterdir()} != {"manifest.json", *manifest["files"]}:
        raise PublishError("Bundle contains missing or unexpected files")
    contents = {}
    total = 0
    for token, digest in sorted(manifest["files"].items()):
        content = _read_regular(source / token, MAX_PAYLOAD)
        total += len(content)
        if total > MAX_TOTAL:
            raise PublishError("Bundle exceeds total size limit")
        if hashlib.sha256(content).hexdigest() != digest:
            raise PublishError("Bundle checksum mismatch")
        _validate_payload(content, manifest["format"])
        contents[token] = content
    return manifest, contents


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path, content, gid, mode):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        os.fchown(stream.fileno(), -1, gid)
        os.fchmod(stream.fileno(), mode)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def _managed_directory(path, gid):
    if not path.exists():
        try:
            path.mkdir(mode=0o700)
            os.chown(path, -1, gid)
            path.chmod(0o750)
        except FileExistsError:
            pass
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_gid != gid or stat.S_IMODE(info.st_mode) != 0o750):
        raise PublishError("Unsafe publication directory ownership or permissions")


@contextmanager
def _locked(root):
    fd = os.open(root / ".publish.lock", os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise PublishError("Unsafe publication lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _current_release(root, gid):
    current = root / "current"
    if not current.is_symlink():
        if current.exists():
            raise PublishError("Publication current pointer must be a managed symlink")
        return None
    value = os.readlink(current)
    pieces = value.split("/")
    if len(pieces) != 2 or pieces[0] != "releases" or not RELEASE.fullmatch(pieces[1]):
        raise PublishError("Unexpected publication pointer target")
    release = root / value
    if not release.exists():
        raise PublishError("Broken publication pointer")
    _managed_directory(release, gid)
    return release


def _cleanup_releases(releases, active, gid):
    """Never turn an already committed publication into a reported failure."""
    pending = False
    try:
        for old in releases.iterdir():
            if old == active or not RELEASE.fullmatch(old.name):
                continue
            try:
                _managed_directory(old, gid)
                _read_regular(old / ".manifest.json", MAX_MANIFEST, group=gid)
                shutil.rmtree(old)
            except (OSError, PublishError):
                pending = True
    except OSError:
        pending = True
    return pending


def publish(source, destination, group):
    manifest, contents = read_bundle(source)
    try:
        gid = grp.getgrnam(group).gr_gid
    except KeyError as exc:
        raise PublishError("Publication reader group does not exist") from exc
    root = _plain_path(destination)
    source = _plain_path(source)
    if root == Path("/") or root == source or root in source.parents or source in root.parents:
        raise PublishError("Publication and input directories must be separate")
    missing = []
    parent = root.parent
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    for parent in reversed(missing):
        _managed_directory(parent, gid)
    # The privileged Ansible path serves files to an unprivileged www-data
    # worker. An already existing root-only parent must not cause a silent 403.
    if os.geteuid() == 0:
        for parent in root.parents:
            info = parent.stat()
            if not (info.st_mode & 0o001 or (info.st_gid == gid and info.st_mode & 0o010)):
                raise PublishError("Publication parent directory is not traversable by the NGINX reader group")
    _managed_directory(root, gid)
    with _locked(root):
        marker = root / ".vpnctl-subscriptions"
        if not marker.exists() and not marker.is_symlink():
            if {p.name for p in root.iterdir()} != {".publish.lock"}:
                raise PublishError("Refusing unmanaged nonempty publication directory")
            _write(marker, MARKER, gid, 0o600)
        if _read_regular(marker, len(MARKER), group=gid) != MARKER:
            raise PublishError("Invalid publication ownership marker")
        releases = root / "releases"
        _managed_directory(releases, gid)
        previous = _current_release(root, gid)
        encoded_manifest = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
        if previous is not None:
            expected = {".manifest.json", *contents}
            if {p.name for p in previous.iterdir()} == expected:
                identical = _read_regular(previous / ".manifest.json", MAX_MANIFEST, group=gid) == encoded_manifest
                for token, content in contents.items():
                    identical = identical and _read_regular(previous / token, MAX_PAYLOAD, private=False, group=gid) == content
                if identical:
                    return {"changed": False, "count": len(contents),
                            "cleanup_pending": _cleanup_releases(releases, previous, gid),
                            "durability_confirmed": True}
        release = releases / secrets.token_hex(16)
        release.mkdir(mode=0o700)
        os.chown(release, -1, gid)
        pending = root / (".current-" + secrets.token_hex(16))
        activated = False
        durability_confirmed = True
        try:
            for token, content in contents.items():
                _write(release / token, content, gid, 0o640)
            _write(release / ".manifest.json", encoded_manifest, gid, 0o600)
            release.chmod(0o750)
            _sync_directory(release)
            _sync_directory(releases)
            pending.symlink_to("releases/" + release.name)
            os.replace(pending, root / "current")
            activated = True
            try:
                _sync_directory(root)
            except OSError:
                # Visibility has already switched. Returning a pre-commit style
                # failure could make the caller restore the wrong HTTPS vhost.
                durability_confirmed = False
        finally:
            if pending.is_symlink():
                pending.unlink()
            if not activated:
                shutil.rmtree(release)
        # Retired files are never reachable through HTTP. Cleanup is best effort;
        # an I/O problem here must not roll back a successful token revocation.
        cleanup_pending = _cleanup_releases(releases, release, gid)
        return {"changed": True, "count": len(contents), "cleanup_pending": cleanup_pending,
                "durability_confirmed": durability_confirmed}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Validate or atomically publish a private subscription bundle")
    parser.add_argument("--source", required=True)
    parser.add_argument("--destination", default="/var/lib/vpnctl/subscriptions")
    parser.add_argument("--group", default="www-data")
    parser.add_argument("--validate-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.validate_only:
            _, contents = read_bundle(args.source)
            result = {"valid": True, "count": len(contents)}
        else:
            result = publish(args.source, args.destination, args.group)
        print(json.dumps(result, sort_keys=True))
        return 0
    except PublishError as exc:
        print("ERROR: " + str(exc), file=sys.stderr)
    except (OSError, ValueError):
        # File errors can include token filenames. Never interpolate exceptions.
        print("ERROR: Cannot read or publish the bundle; check ownership, permissions and available disk space", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
