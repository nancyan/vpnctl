"""Loopback-only subscription dashboard backed by vpnctl's validated operations.

Run on the operator's WSL workstation. Never expose this HTTP server publicly.
"""
import argparse
from contextlib import redirect_stderr, redirect_stdout
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit
import webbrowser

from tools.subscriptions import (
    SubscriptionError, add_user, atomic_private_json, load_store,
    registry_transaction, render_subscriptions, strict_json, _read_private,
    subscription_url,
)
from tools.subscription_publish import read_bundle, PublishError

ROOT = Path(__file__).resolve().parents[1]
BUNDLE_RE = re.compile(r"ui-[a-f0-9]{24}\Z")
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
MAX_POST = 8192
CSS = """
:root{font-family:Inter,system-ui,-apple-system,Segoe UI,sans-serif;color:#17202e;background:#f4f6fa}
*{box-sizing:border-box}body{margin:0}main{max-width:1030px;margin:42px auto;padding:0 22px}
header{display:flex;justify-content:space-between;align-items:center;gap:16px;margin-bottom:24px}
h1{font-size:29px;letter-spacing:-.8px;margin:0 0 6px}h2{font-size:17px;margin:0 0 16px}
.muted{color:#64748b;font-size:13px}.subtitle{margin:0}
.pill{background:#e7f7ee;color:#177348;padding:8px 12px;border-radius:99px;font-size:12px}
.grid{display:grid;grid-template-columns:1.1fr .9fr;gap:18px}
.card{background:white;border:1px solid #e1e5ec;border-radius:17px;padding:24px;margin-bottom:18px;box-shadow:0 5px 24px #142e5010}
label{font-size:13px;font-weight:600;display:block;margin:13px 0 5px}
input,select{width:100%;font:inherit;padding:11px 12px;border:1px solid #cbd5e1;border-radius:10px;background:white}
button{font:inherit;border:0;border-radius:10px;padding:11px 15px;background:#192c44;color:white;cursor:pointer}
button.secondary{background:#eef2f8;color:#22334c}button.danger{background:#fff0ef;color:#a42323}
.actions{display:flex;gap:7px;flex-wrap:wrap;margin:10px 0}
.user{border-top:1px solid #edf0f4;padding-top:14px;margin-top:14px}
.userhead{display:flex;justify-content:space-between;align-items:center}
.chip{font-size:11px;border-radius:50px;padding:5px 9px;background:#e7f7ee;color:#1b6e4c}
.chip.off{background:#f1f2f4;color:#657080}
.inline{display:inline}.inline button{font-size:12px;padding:8px 10px}
.note{background:#f4f7fc;border-radius:10px;padding:12px;font-size:13px;color:#40516b;line-height:1.5}
.message{padding:14px;border-radius:10px;background:#e8f6ee;color:#16693e;margin-bottom:18px}
.message.error{background:#fff0ef;color:#a42323}
.secret{overflow-wrap:anywhere;background:#f8fafc;padding:13px;border:1px dashed #cbd5e1;border-radius:10px;font-size:12px}
kbd{background:#eceff4;border-radius:4px;padding:2px 5px}
@media(max-width:760px){.grid{display:block}main{margin:20px auto}.card{padding:18px}}
"""


def esc(value):
    return html.escape(str(value), quote=True)


def private_bundles(directory):
    if not directory.exists():
        return []
    return sorted((p.name for p in directory.iterdir()
                   if p.is_dir() and not p.is_symlink() and BUNDLE_RE.fullmatch(p.name)),
                  reverse=True)[:12]


class Dashboard:
    def __init__(self, store, endpoints, output, base_url, inventory=None, publish_host=None):
        self.store = Path(store)
        self.endpoints = Path(endpoints)
        self.output = Path(output)
        self.base_url = base_url
        self.inventory = Path(inventory) if inventory else None
        self.publish_host = publish_host
        self.csrf = secrets.token_urlsafe(32)
        self.last_message = None
        self.last_secret = None
        # Verify origin syntax with existing subscription URL validation only
        # when a user exists; the dashboard does not save the base URL.
        if not base_url.startswith("https://") or "/s/" in base_url:
            raise ValueError("The subscription origin must be HTTPS")

    def users(self):
        return load_store(self.store, missing_ok=True)["users"]

    def generate(self):
        # Exclusive, unguessable directory name; render refuses nonempty output.
        name = "ui-" + secrets.token_hex(12)
        folder = self.output / name
        store = load_store(self.store)
        if not any(user["enabled"] for user in store["users"].values()):
            raise SubscriptionError("No enabled users")
        endpoints = strict_json(_read_private(self.endpoints))
        render_subscriptions(store, endpoints, folder, "vless-plain")
        read_bundle(folder)
        return name

    def bundle_path(self, name):
        if not BUNDLE_RE.fullmatch(name or ""):
            raise ValueError("Invalid bundle ID")
        path = self.output / name
        if path.is_symlink() or not path.is_dir():
            raise ValueError("Bundle not found")
        return path

    def mutate(self, action, data):
        name = data.get("name", [""])[0]
        if action in ("add", "disable", "enable", "rotate"):
            if action == "rotate" and data.get("confirm") != ["ROTATE"]:
                raise ValueError("Rotation requires confirmation")
            if not NAME_RE.fullmatch(name):
                raise ValueError("Invalid user name")
            with registry_transaction(self.store) as store:
                if action == "add":
                    uid = data.get("uuid", [""])[0].strip()
                    add_user(store, name, uid or None)
                else:
                    if name not in store["users"]:
                        raise ValueError("Unknown user")
                    if action == "rotate":
                        store["users"][name]["token"] = secrets.token_urlsafe(32)
                    else:
                        store["users"][name]["enabled"] = action == "enable"
                atomic_private_json(self.store, store)
            self.last_secret = None
            return "Реестр обновлён. Для применения изменений собери и опубликуй новый пакет."
        if action == "url":
            url = subscription_url(load_store(self.store), name, self.base_url)
            self.last_secret = url
            return "Секретная HTTPS-ссылка показана ниже. Не публикуй её."
        if action == "render":
            folder = self.generate()
            self.last_secret = None
            return "Создан и проверен пакет Plain VLESS: " + folder
        if action == "publish":
            if not self.inventory or not self.publish_host:
                raise ValueError("Publication is not configured for this dashboard")
            if data.get("confirm", [""])[0] != "PUBLISH":
                raise ValueError("Type PUBLISH to authorize publication")
            folder = self.bundle_path(data.get("bundle", [""])[0])
            read_bundle(folder)
            # argv list, no shell. Only configured host/inventory, validated local bundle.
            command = [sys.executable, str(ROOT / "vpnctl.py"),
                       "--inventory", str(self.inventory),
                       "publish-subscriptions", "--host", self.publish_host,
                       "--bundle", str(folder), "--apply", "--yes"]
            result = subprocess.run(command, cwd=ROOT, capture_output=True,
                                    text=True, timeout=180)
            self.last_secret = None
            if result.returncode:
                raise ValueError("Ansible publication failed. View terminal/Ansible diagnostics; no secrets are shown here.")
            return "Ansible завершился успешно. Обнови HTTPS-подписку в v2RayTun."
        raise ValueError("Unsupported operation")


def page(dashboard):
    users = dashboard.users()
    csrf = esc(dashboard.csrf)
    def hidden(action, name=""):
        return (f'<input type="hidden" name="csrf" value="{csrf}">'
                f'<input type="hidden" name="action" value="{esc(action)}">'
                + (f'<input type="hidden" name="name" value="{esc(name)}">' if name else ""))
    user_cards = []
    for name, user in sorted(users.items()):
        enabled = user["enabled"]
        op = "disable" if enabled else "enable"
        user_cards.append(f"""
        <div class="user"><div class="userhead"><strong>{esc(name)}</strong>
        <span class="chip {' ' if enabled else 'off'}">{'Активен' if enabled else 'Отключён'}</span></div>
        <div class="actions">
          <form method="post" class="inline">{hidden("url", name)}<button class="secondary">Показать ссылку</button></form>
          <form method="post" class="inline">{hidden(op, name)}<button class="secondary">{'Отключить' if enabled else 'Включить'}</button></form>
          <form method="post" class="inline">
            {hidden("rotate", name)}<input type="hidden" name="confirm" value="ROTATE"><button class="danger">Сменить ссылку</button></form>
        </div></div>""")
    notice = ""
    if dashboard.last_message:
        msg, is_error = dashboard.last_message
        notice = f'<div class="message {"error" if is_error else ""}">{esc(msg)}</div>'
    secret = ""
    if dashboard.last_secret:
        secret = f'<div class="card"><h2>Секретная ссылка</h2><div class="secret" id="secret">{esc(dashboard.last_secret)}</div><p class="muted">Скопируй вручную. Ссылка предоставляет доступ к подписке.</p></div>'
    bundles = private_bundles(dashboard.output)
    options = "".join(f'<option value="{esc(b)}">{esc(b)}</option>' for b in bundles)
    publish_section = ""
    if dashboard.inventory and dashboard.publish_host:
        publish_section = f"""
        <div class="card"><h2>3. Опубликовать на HTTPS</h2>
        <div class="note">Сервер: <b>{esc(dashboard.publish_host)}</b>. Публикация заменит текущий набор подписок на сервере. Она не добавляет пользователей в Xray.</div>
        <form method="post">{hidden("publish")}
        <label>Проверенный пакет</label><select name="bundle" required>{options}</select>
        <label>Подтверждение: введи PUBLISH</label><input name="confirm" autocomplete="off" required>
        <div class="actions"><button {'disabled' if not bundles else ''}>Опубликовать через Ansible</button></div>
        </form></div>"""
    else:
        publish_section = '<div class="card"><h2>3. Публикация</h2><p class="muted">Запусти панель с --inventory и --publish-host, чтобы разрешить публикацию через Ansible.</p></div>'
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <meta name="referrer" content="no-referrer">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'nonce-style'; script-src 'none'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'">
    <title>vpnctl — Подписки</title><style nonce="nonce-style">{CSS}</style></head>
    <body><main><header><div><h1>VPN подписки</h1><p class="subtitle muted">vpnctl · локальная панель управления</p></div><span class="pill">Только этот компьютер</span></header>
    {notice}
    <div class="grid"><section>
      <div class="card"><h2>1. Пользователи <span class="muted">({len(users)})</span></h2>
      <p class="muted">Создание записи не создаёт VPN-доступ в Xray. Для существующего подключения используй его UUID.</p>
      {''.join(user_cards) or '<p class="muted">Пользователей пока нет.</p>'}
      <hr style="border:0;border-top:1px solid #edf0f4;margin:20px 0">
      <form method="post">{hidden("add")}
      <label>Имя пользователя (латиница)</label><input name="name" maxlength="64" placeholder="alice" required>
      <label>UUID уже существующего клиента (рекомендуется)</label>
      <input name="uuid" placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx">
      <p class="muted">Оставь пустым только если создаёшь нового клиента: его UUID придётся отдельно добавить на входной VPN-сервер.</p>
      <button>Добавить пользователя</button></form></div>
      {secret}
    </section><section>
      <div class="card"><h2>2. Собрать подписки</h2>
      <div class="note">Формат: <strong>Plain VLESS</strong> — уже проверен с v2RayTun Windows. Сохраняются UUID и действующие параметры узла из локального файла.</div>
      <form method="post">{hidden("render")}<div class="actions"><button>Создать и проверить пакет</button></div></form>
      <p class="muted">После изменения пользователей нужно снова собрать пакет, а затем опубликовать его.</p></div>
      {publish_section}
      <div class="card"><h2>О безопасности</h2><p class="muted">Панель слушает только 127.0.0.1 в WSL. Токены хранятся в private/; URL показаны только по запросу. Не открывай этот порт через прокси или наружу.</p></div>
    </section></div></main></body></html>"""


def make_handler(dashboard):
    class Handler(BaseHTTPRequestHandler):
        server_version = "vpnctl-local"
        sys_version = ""

        def log_message(self, *args):
            # Do not log URLs, requests or credentials.
            pass

        def guard(self):
            # Host checks limit DNS rebinding to this loopback-only service.
            host = self.headers.get("Host", "")
            valid_host = host in (f"127.0.0.1:{self.server.server_port}",
                                  f"localhost:{self.server.server_port}")
            return valid_host and self.client_address[0] == "127.0.0.1"

        def reply(self, status=200):
            data = page(dashboard).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'nonce-style'; script-src 'none'; "
                             "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if not self.guard() or self.path != "/":
                self.send_error(404)
                return
            self.reply()

        def do_POST(self):
            if not self.guard() or self.path != "/":
                self.send_error(404)
                return
            origin = self.headers.get("Origin")
            if origin not in (None, f"http://127.0.0.1:{self.server.server_port}",
                              f"http://localhost:{self.server.server_port}"):
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.send_error(400)
                return
            if not 1 <= size <= MAX_POST:
                self.send_error(413)
                return
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/x-www-form-urlencoded":
                self.send_error(415)
                return
            try:
                data = parse_qs(self.rfile.read(size).decode("utf-8"), keep_blank_values=True,
                                max_num_fields=12, strict_parsing=True)
                if data.get("csrf") != [dashboard.csrf]:
                    self.send_error(403)
                    return
                action = data.get("action", [""])[0]
                message = dashboard.mutate(action, data)
                dashboard.last_message = (message, False)
            except (ValueError, SubscriptionError, PublishError, OSError, subprocess.TimeoutExpired) as exc:
                # Don't echo exception details: file/validation failures can contain credentials.
                dashboard.last_message = ("Операция не выполнена. Проверь корректность данных и настройку панели.", True)
            self.reply()
    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(description="Local subscription UI / Локальная панель подписок")
    parser.add_argument("--store", default=str(ROOT / "private/users.json"))
    parser.add_argument("--endpoints", default=str(ROOT / "private/subscription-endpoints.json"))
    parser.add_argument("--output", default=str(ROOT / "private/subscriptions-ui"))
    parser.add_argument("--base-url", default="https://sub-test.aksellpllus.com")
    parser.add_argument("--inventory", default=None)
    parser.add_argument("--publish-host", default=None)
    parser.add_argument("--port", type=int, default=18766)
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error("Invalid port")
    if bool(args.inventory) != bool(args.publish_host):
        parser.error("--inventory and --publish-host must be provided together")
    try:
        dashboard = Dashboard(args.store, args.endpoints, args.output,
                              args.base_url, args.inventory, args.publish_host)
        # Existing token registry must already exist; do not create an empty
        # registry that could accidentally revoke published subscriptions.
        load_store(dashboard.store)
    except (OSError, ValueError):
        parser.error("Private subscription registry is missing or invalid")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(dashboard))
    server.daemon_threads = True
    address = f"http://127.0.0.1:{args.port}/"
    print(f"vpnctl subscription dashboard: {address}", flush=True)
    try:
        webbrowser.open(address)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
