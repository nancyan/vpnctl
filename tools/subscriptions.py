"""Private subscription registry and atomic, offline VLESS subscription renderer.

UUIDs authorize VPN access; opaque tokens authorize subscription downloads. Changing
one never silently changes the other. This module does not contact VPN servers.
"""
import argparse
import base64
from contextlib import contextmanager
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
import tempfile
from urllib.parse import quote, urlencode, urlsplit
import uuid

try:
    import fcntl
except ImportError:  # The supported controller is Linux, including Ubuntu in WSL.
    fcntl = None

TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
KEY_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
SHORT_RE = re.compile(r"^(?:[A-Fa-f0-9]{2}){1,8}$")
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
HOST_RE = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
MODES = ("auto", "packet-up", "stream-up", "stream-one")
NODE_FIELDS = {"id", "role", "country", "publish", "address", "port", "public_key",
               "short_id", "sni", "path", "fingerprint", "mode", "spx", "host",
               "x_padding_bytes", "extra", "backup"}


class SubscriptionError(ValueError):
    """A safe diagnostic: messages must never contain credentials or input paths."""

    def __init__(self, message, ru=None):
        super().__init__(message)
        self.ru = ru or "Некорректные данные или небезопасные права доступа. Проверьте формат и права файлов."


def _error(en, ru):
    raise SubscriptionError(en, ru)


def strict_json(text):
    """Reject ambiguous registries/manifests with repeated JSON keys."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                _error("Duplicate JSON key", "В JSON повторяется ключ.")
            result[key] = value
        return result
    try:
        return json.loads(text, object_pairs_hook=unique)
    except json.JSONDecodeError as exc:
        raise SubscriptionError("Invalid JSON", "Некорректный JSON.") from exc


def _normal_uuid(value):
    if not isinstance(value, str):
        _error("Invalid UUID", "Некорректный UUID.")
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise SubscriptionError("Invalid UUID", "Некорректный UUID.") from exc


def validate_store(data):
    if (not isinstance(data, dict) or set(data) != {"version", "users"}
            or type(data.get("version")) is not int or data["version"] != 1
            or not isinstance(data.get("users"), dict)):
        _error("Invalid registry: expected version=1 and users object",
               "Некорректный реестр: нужны version=1 и объект users.")
    tokens, uuids = set(), set()
    for name, item in data["users"].items():
        if (not isinstance(name, str) or not LABEL_RE.fullmatch(name)
                or not isinstance(item, dict) or set(item) != {"uuid", "token", "enabled"}):
            _error("Invalid user record or unsupported fields", "Некорректная запись пользователя или лишние поля.")
        uid = _normal_uuid(item["uuid"])
        token = item["token"]
        if (type(item["enabled"]) is not bool or not isinstance(token, str)
                or not TOKEN_RE.fullmatch(token)):
            _error("Invalid user state or token", "Некорректное состояние пользователя или токен.")
        if token in tokens or uid in uuids:
            _error("Duplicate subscription token or UUID", "Повторяется токен подписки или UUID.")
        tokens.add(token)
        uuids.add(uid)
    return data


def _safe_path(path):
    path = Path(path).expanduser()
    if ".." in path.parts:
        _error("Parent traversal is forbidden", "Путь не должен содержать '..'.")
    path = path.absolute()
    cursor = Path(path.anchor)
    for part in path.parts[1:]:
        cursor /= part
        if cursor.is_symlink():
            _error("Symlinks are forbidden in private paths", "Символические ссылки в приватных путях запрещены.")
    return path


def _private_directory(path, create=False):
    path = _safe_path(path)
    if create:
        # mkdir(parents=True) would give intermediate directories the default mode.
        missing = []
        cursor = path
        while not cursor.exists():
            missing.append(cursor)
            cursor = cursor.parent
        for directory in reversed(missing):
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError:
                pass
    info = path.stat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077
            or info.st_uid != os.getuid()):
        _error("Private directory must be owned by the current user with mode 0700",
               "Приватная папка должна принадлежать текущему пользователю и иметь права 0700.")
    return path


def _private_file_info(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
            or info.st_uid != os.getuid() or info.st_nlink != 1):
        _error("Private file must be regular, owned by the current user, mode 0600, and have one link",
               "Приватный файл должен принадлежать текущему пользователю, иметь права 0600 и одну ссылку.")


def _read_private(path):
    path = _safe_path(path)
    _private_directory(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    try:
        _private_file_info(os.fstat(fd))
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = None
            return stream.read()
    finally:
        if fd is not None:
            os.close(fd)


def load_store(path, missing_ok=False):
    path = _safe_path(path)
    if not path.exists():
        if missing_ok:
            return {"version": 1, "users": {}}
        _error("Registry does not exist; create it with add first", "Реестр не найден. Сначала создайте его командой add.")
    return validate_store(strict_json(_read_private(path)))


def _fsync_directory(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_private_json(path, data):
    validate_store(data)
    contents = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    path = _safe_path(path)
    _private_directory(path.parent, create=True)
    if path.exists():
        _private_file_info(path.stat())
    fd, temporary = tempfile.mkstemp(prefix=".vpnctl-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def registry_transaction(path):
    """Serialize the full read/modify/replace cycle, not just the final write."""
    if fcntl is None:
        _error("Registry changes require Linux or WSL", "Для изменения реестра используйте Linux или WSL.")
    path = _safe_path(path)
    _private_directory(path.parent, create=True)
    lock = _safe_path(path.with_name("." + path.name + ".lock"))
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        _private_file_info(os.fstat(fd))
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield load_store(path, missing_ok=True)
    finally:
        os.close(fd)


def _new_token(data):
    used = {item["token"] for item in data["users"].values()}
    while True:
        token = secrets.token_urlsafe(32)
        if token not in used:
            return token


def add_user(data, name, user_uuid=None):
    validate_store(data)
    if not isinstance(name, str) or not LABEL_RE.fullmatch(name):
        _error("User ID must be 1-64 ASCII letters, digits, dot, dash or underscore",
               "ID пользователя: 1–64 латинских буквы, цифры, точки, дефисы или подчёркивания.")
    if name in data["users"]:
        _error("User already exists", "Пользователь уже существует.")
    uid = _normal_uuid(user_uuid) if user_uuid is not None else str(uuid.uuid4())
    if any(_normal_uuid(rec["uuid"]) == uid for rec in data["users"].values()):
        _error("UUID already assigned to another user", "Этот UUID уже назначен другому пользователю.")
    data["users"][name] = {"uuid": uid, "token": _new_token(data), "enabled": True}
    return data


def _dns_hostname(value):
    if not isinstance(value, str) or not HOST_RE.fullmatch(value):
        return False
    try:
        ipaddress.ip_address(value)
    except ValueError:
        # A DNS TLD starts with a letter (including xn-- IDN labels). Requiring
        # this also excludes short, octal and 0x-prefixed inet_aton IP forms.
        return value.rsplit(".", 1)[-1][0].isalpha()
    return False


def validate_endpoints(data):
    if (not isinstance(data, dict) or set(data) != {"nodes"}
            or not isinstance(data.get("nodes"), list) or not data["nodes"]):
        _error("Expected a nonempty nodes array and no other fields", "Нужен непустой массив nodes без дополнительных полей.")
    used = set()
    for node in data["nodes"]:
        if not isinstance(node, dict) or set(node) - NODE_FIELDS:
            _error("Invalid endpoint or unsupported fields; never include private keys",
                   "Некорректный узел или лишние поля. Не добавляйте приватные ключи.")
        # Preserve existing RU entry configuration unchanged. Independent foreign
        # entry nodes require an explicit backup opt-in, never relay/exit nodes.
        if node.get("role") != "entry" or node.get("publish") is not True:
            _error("Only explicitly published entry nodes can appear in subscriptions",
                   "В подписке разрешены только явно опубликованные входящие узлы.")
        country = node.get("country")
        backup = node.get("backup", False)
        if (not isinstance(country, str) or not re.fullmatch(r"[A-Z]{2}", country)
                or type(backup) is not bool or (country != "RU" and backup is not True)):
            _error("Foreign entry nodes require explicit backup=true and ISO country code",
                   "Для зарубежного входного узла обязательны backup=true и код страны из двух букв.")
        name = node.get("id")
        if not isinstance(name, str) or not LABEL_RE.fullmatch(name) or name in used:
            _error("Duplicate or invalid node ID", "Некорректный или повторяющийся ID узла.")
        used.add(name)
        if not _dns_hostname(node.get("address")):
            _error("Client endpoint address must be a DNS hostname, not an IP",
                   "Адрес входящего узла должен быть DNS-именем, а не IP.")
        if type(node.get("port")) is not int or not 1 <= node["port"] <= 65535:
            _error("Invalid endpoint port", "Некорректный порт узла.")
        key = node.get("public_key")
        if not isinstance(key, str) or not KEY_RE.fullmatch(key):
            _error("Invalid Reality public key", "Некорректный публичный ключ Reality.")
        sid = node.get("short_id")
        if not isinstance(sid, str) or not SHORT_RE.fullmatch(sid):
            _error("Invalid short ID", "Некорректный short ID.")
        if not _dns_hostname(node.get("sni")):
            _error("Reality SNI must be a DNS hostname", "SNI Reality должен быть DNS-именем.")
        path = node.get("path")
        if (not isinstance(path, str) or not path.startswith("/") or len(path) > 2048
                or any(c.isspace() or ord(c) <= 32 or ord(c) == 127 or c in "?#\\" for c in path)):
            _error("Invalid XHTTP path", "Некорректный путь XHTTP.")
        if node.get("fingerprint", "firefox") not in ("chrome", "firefox"):
            _error("Unsupported fingerprint", "Поддерживаются fingerprint firefox и chrome.")
        if node.get("mode", "auto") not in MODES:
            _error("Unsupported XHTTP mode", "Неподдерживаемый режим XHTTP.")
        spx = node.get("spx")
        if spx is not None and (not isinstance(spx, str) or not spx.startswith("/")
                or len(spx) > 2048 or any(ord(c) <= 32 or ord(c) == 127 or c in "?#\\\\" for c in spx)):
            _error("Invalid Reality spiderX path", "Некорректный путь Reality spiderX (spx).")
        host = node.get("host")
        if host is not None and (not isinstance(host, str) or len(host) > 253
                or (host != "" and not _dns_hostname(host))):
            _error("Invalid XHTTP host", "Некорректный host XHTTP.")
        padding = node.get("x_padding_bytes")
        if padding is not None and (not isinstance(padding, str)
                or not re.fullmatch(r"[0-9]{1,7}(?:-[0-9]{1,7})?", padding)
                or any(int(part) > 1000000 for part in padding.split("-"))
                or ("-" in padding and int(padding.split("-")[0]) > int(padding.split("-")[1]))):
            _error("Invalid XHTTP padding range", "Некорректный диапазон XHTTP padding.")
        extra = node.get("extra")
        if extra is not None:
            if (not isinstance(extra, dict) or not extra
                    or set(extra) - {"mode", "scMaxEachPostBytes", "xPaddingBytes"}
                    or any(not isinstance(v, str) for v in extra.values())):
                _error("Invalid XHTTP extra options", "Некорректные дополнительные параметры XHTTP.")
            if "mode" in extra and extra["mode"] != node.get("mode", "auto"):
                _error("Conflicting XHTTP modes", "Конфликт режимов XHTTP в mode и extra.")
            if "scMaxEachPostBytes" in extra and (not re.fullmatch(r"[0-9]{1,9}", extra["scMaxEachPostBytes"])
                    or not 1 <= int(extra["scMaxEachPostBytes"]) <= 100000000):
                _error("Invalid XHTTP max POST bytes", "Некорректный размер POST для XHTTP.")
            if "xPaddingBytes" in extra and (not re.fullmatch(r"[0-9]{1,7}(?:-[0-9]{1,7})?", extra["xPaddingBytes"])
                    or any(int(part) > 1000000 for part in extra["xPaddingBytes"].split("-"))
                    or ("-" in extra["xPaddingBytes"] and int(extra["xPaddingBytes"].split("-")[0]) > int(extra["xPaddingBytes"].split("-")[1]))):
                _error("Invalid XHTTP extra padding", "Некорректный padding в extra.")
            if "xPaddingBytes" in extra and padding is not None and extra["xPaddingBytes"] != padding:
                _error("Conflicting XHTTP padding values", "Конфликт значений XHTTP padding.")
    return data["nodes"]


def _vless_link(user, node):
    params = {
        "encryption": "none", "security": "reality", "type": "xhttp",
        "sni": node["sni"], "fp": node.get("fingerprint", "firefox"),
        "pbk": node["public_key"], "sid": node["short_id"],
        "path": node["path"], "mode": node.get("mode", "auto"),
    }
    for optional in ("spx", "host", "x_padding_bytes"):
        if optional in node:
            params[optional] = node[optional]
    if "extra" in node:
        params["extra"] = json.dumps(node["extra"], separators=(",", ":"), ensure_ascii=True)
    return ("vless://" + _normal_uuid(user["uuid"]) + "@" + node["address"] + ":" + str(node["port"])
            + "?" + urlencode(params) + "#" + quote(node["id"], safe=""))


def vless_link(user, node):
    validate_endpoints({"nodes": [node]})
    if not isinstance(user, dict) or "uuid" not in user:
        _error("Invalid user record", "Некорректная запись пользователя.")
    return _vless_link(user, node)


def _write_new_private(path, payload):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def render_subscriptions(store, endpoints, output, subscription_format="vless-base64"):
    """Create a complete immutable private bundle, or leave the output unchanged."""
    if subscription_format not in ("vless-base64", "vless-plain"):
        _error("Unsupported subscription format", "Неподдерживаемый формат подписки.")
    validate_store(store)
    nodes = validate_endpoints(endpoints)
    bodies = {}
    for name, user in sorted(store["users"].items()):
        if user["enabled"]:
            lines = [_vless_link(user, node) for node in nodes]
            plain = ("\n".join(lines) + "\n").encode("utf-8")
            bodies[user["token"]] = (base64.b64encode(plain) + b"\n"
                                     if subscription_format == "vless-base64" else plain)
    manifest = {"version": 1, "format": subscription_format,
                "files": {token: hashlib.sha256(body).hexdigest() for token, body in sorted(bodies.items())}}
    manifest_body = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    output = _safe_path(output)
    if output.exists():
        if not output.is_dir() or any(output.iterdir()):
            _error("Output directory must not exist or must be empty", "Выходная папка должна отсутствовать или быть пустой.")
        _private_directory(output)
    _private_directory(output.parent, create=True)
    staging = Path(tempfile.mkdtemp(prefix=".vpnctl-render-", dir=output.parent))
    try:
        for token, body in bodies.items():
            _write_new_private(staging / token, body)
        _write_new_private(staging / "manifest.json", manifest_body)
        _fsync_directory(staging)
        os.replace(staging, output)
        _fsync_directory(output.parent)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return len(bodies)


def subscription_url(store, name, base_url):
    validate_store(store)
    if not isinstance(name, str) or name not in store["users"]:
        _error("Unknown user", "Пользователь не найден.")
    if not store["users"][name]["enabled"]:
        _error("Subscription is disabled", "Подписка отключена.")
    if (not isinstance(base_url, str)
            or any(ord(c) <= 32 or ord(c) == 127 or c in "?#" for c in base_url)):
        _error("Base URL must be an HTTPS DNS origin", "Нужен HTTPS-адрес домена без пути, логина или параметров.")
    try:
        parsed = urlsplit(base_url)
        host = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise SubscriptionError("Invalid HTTPS origin", "Некорректный HTTPS-адрес домена.") from exc
    if (parsed.scheme != "https" or not _dns_hostname(host) or parsed.username is not None
            or parsed.password is not None or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or (port is not None and not 1 <= port <= 65535)
            or not re.fullmatch(re.escape(host or "") + r"(?::[0-9]+)?", parsed.netloc, re.IGNORECASE)):
        _error("Base URL must be an HTTPS DNS origin without userinfo, path, query or fragment",
               "Нужен HTTPS-адрес домена без пути, логина, параметров и фрагмента.")
    origin = "https://" + host + ((":" + str(port)) if port is not None else "")
    return origin + "/s/" + store["users"][name]["token"]


TEXT = {
    "en": {
        "description": "Manage private subscriptions offline; publish separately with publish-subscriptions",
        "store": "Private user registry JSON (0600 inside a 0700 directory)",
        "add": "Add a user locally; does not provision a VPN account",
        "uuid": "Preserve the UUID of an existing VPN user for migration",
        "disable": "Disable subscription downloads after the next publication",
        "enable": "Enable subscription downloads after the next publication",
        "rotate": "Replace the subscription token; publish to revoke the old URL",
        "list": "List users without UUIDs or tokens", "render": "Build a private immutable subscription bundle",
        "url": "Explicitly reveal a user's secret HTTPS subscription URL",
        "endpoints": "Private JSON with explicitly published RU entry nodes",
        "output": "New private output directory", "url_output": "Save the secret URL in a new private file instead of printing it",
        "base_url": "HTTPS DNS origin, e.g. https://sub.example.com (no path)",
        "added": "Added user; credentials stored privately. Provision the UUID on each entry before publication.",
        "updated": "Registry updated. Render and publish a new bundle to apply this change.",
        "rendered": "Rendered {count} subscriptions. Publish the complete bundle to every subscription mirror.",
        "url_saved": "Subscription URL saved privately.", "enabled": "enabled", "disabled": "disabled",
        "error": "ERROR", "io_error": "Cannot read or write private files. Check ownership, permissions and available space.",
    },
    "ru": {
        "description": "Локальное управление подписками; публикация выполняется командой publish-subscriptions",
        "store": "Приватный JSON-реестр: файл 0600 в папке 0700",
        "add": "Добавить пользователя в реестр; VPN-учётная запись на сервере не создаётся",
        "uuid": "Сохранить UUID существующего VPN-пользователя при переносе",
        "disable": "Закрыть загрузку подписки после следующей публикации",
        "enable": "Разрешить загрузку подписки после следующей публикации",
        "rotate": "Заменить токен; для отзыва старой ссылки требуется публикация",
        "list": "Список пользователей без UUID и токенов", "render": "Собрать приватный пакет подписок",
        "url": "Явно показать секретную HTTPS-ссылку подписки пользователя",
        "endpoints": "Приватный JSON с явно опубликованными входящими узлами RU",
        "output": "Новая приватная выходная папка", "url_output": "Сохранить секретную ссылку в новый приватный файл вместо вывода",
        "base_url": "HTTPS-адрес домена, например https://sub.example.com (без пути)",
        "added": "Пользователь добавлен; реквизиты сохранены приватно. Перед публикацией добавьте UUID на каждый входящий узел.",
        "updated": "Реестр обновлён. Соберите и опубликуйте новый пакет, чтобы применить изменение.",
        "rendered": "Создано подписок: {count}. Опубликуйте весь пакет на каждом зеркале подписок.",
        "url_saved": "Ссылка подписки сохранена приватно.", "enabled": "включён", "disabled": "отключён",
        "error": "ОШИБКА", "io_error": "Не удалось прочитать или записать приватные файлы. Проверьте владельца, права и свободное место.",
    },
}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    language_parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    language_parser.add_argument("--lang", choices=("ru", "en"), default=os.environ.get("VPNCTL_LANG", "ru"))
    language, _ = language_parser.parse_known_args(argv)
    t = TEXT[language.lang]
    parser = argparse.ArgumentParser(description=t["description"], allow_abbrev=False)
    parser.add_argument("--lang", choices=("ru", "en"), default=language.lang, help="Язык / Language")
    parser.add_argument("--store", required=True, help=t["store"])
    commands = parser.add_subparsers(dest="action", required=True)
    add = commands.add_parser("add", help=t["add"])
    add.add_argument("name")
    add.add_argument("--uuid", help=t["uuid"])
    for action in ("disable", "enable", "rotate"):
        sub = commands.add_parser(action, help=t[action])
        sub.add_argument("name")
    commands.add_parser("list", help=t["list"])
    render = commands.add_parser("render", help=t["render"])
    render.add_argument("--endpoints", required=True, help=t["endpoints"])
    render.add_argument("--output", required=True, help=t["output"])
    render.add_argument("--format", choices=("vless-base64", "vless-plain"),
                        default="vless-base64", help="Subscription wire format / Формат подписки")
    url = commands.add_parser("url", help=t["url"])
    url.add_argument("name")
    url.add_argument("--base-url", required=True, help=t["base_url"])
    url.add_argument("--output", help=t["url_output"])
    # Language can be supplied either by the root CLI or before this command.
    clean_argv = []
    index = 0
    while index < len(argv):
        if argv[index] == "--lang":
            index += 2
        elif argv[index].startswith("--lang="):
            index += 1
        else:
            clean_argv.append(argv[index])
            index += 1
    args = parser.parse_args(clean_argv)

    try:
        if args.action in ("add", "disable", "enable", "rotate"):
            with registry_transaction(args.store) as store:
                if args.action == "add":
                    add_user(store, args.name, args.uuid)
                else:
                    if args.name not in store["users"]:
                        _error("Unknown user", "Пользователь не найден.")
                    user = store["users"][args.name]
                    if args.action == "rotate":
                        user["token"] = _new_token(store)
                    else:
                        user["enabled"] = args.action == "enable"
                atomic_private_json(args.store, store)
            print(t["added"] if args.action == "add" else t["updated"])
        else:
            store = load_store(args.store)
            if args.action == "list":
                for name, user in sorted(store["users"].items()):
                    print(name, t["enabled"] if user["enabled"] else t["disabled"])
            elif args.action == "render":
                endpoints = strict_json(_read_private(args.endpoints))
                count = render_subscriptions(store, endpoints, args.output, args.format)
                print(t["rendered"].format(count=count))
            elif args.action == "url":
                secret_url = subscription_url(store, args.name, args.base_url)
                if args.output:
                    output = _safe_path(args.output)
                    _private_directory(output.parent, create=True)
                    _write_new_private(output, (secret_url + "\n").encode("utf-8"))
                    print(t["url_saved"])
                else:
                    print(secret_url)
        return 0
    except SubscriptionError as exc:
        print(t["error"] + ":", exc.ru if language.lang == "ru" else str(exc), file=sys.stderr)
        return 2
    except (OSError, UnicodeError):
        # OSError often embeds token filenames; never print the exception itself.
        print(t["error"] + ":", t["io_error"], file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
