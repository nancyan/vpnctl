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
:root{font-family:Inter,"Segoe UI",system-ui,-apple-system,sans-serif;color:#16253b;background:#f3f5f9;font-synthesis:none}
*{box-sizing:border-box}html{scroll-behavior:smooth}body{margin:0;min-height:100vh}
button,input,select{font:inherit}button{cursor:pointer;transition:background .16s,transform .16s,box-shadow .16s}button:hover{transform:translateY(-1px)}
button:focus-visible,input:focus-visible,select:focus-visible,a:focus-visible{outline:3px solid #98b9ff;outline-offset:2px}
.shell{display:grid;grid-template-columns:248px minmax(0,1fr);min-height:100vh}
.sidebar{background:#122139;color:#e5eaf5;display:flex;flex-direction:column;padding:30px 18px 20px;position:sticky;top:0;height:100vh}
.brand{display:flex;align-items:center;gap:12px;padding:0 10px 32px;border-bottom:1px solid #ffffff19}
.brand-symbol{width:38px;height:38px;border-radius:12px;background:linear-gradient(145deg,#6287ff,#8e69e9);display:grid;place-items:center;color:white;font-weight:800;font-size:23px;box-shadow:0 8px 24px #657cff40}
.brand-name{font-weight:800;letter-spacing:-.03em;font-size:21px;color:white}.brand-subtitle{font-size:11px;color:#91a2bd;margin-top:2px}
.nav-group{font-size:10px;font-weight:700;color:#7e92ad;letter-spacing:.14em;padding:30px 14px 12px;text-transform:uppercase}
.nav-item{display:flex;align-items:center;gap:12px;padding:13px 14px;margin-bottom:5px;color:#b9c7dd;text-decoration:none;border-radius:11px;font-size:13px;font-weight:600}
.nav-item:hover{background:#ffffff12;color:#fff}.nav-item.active{background:#566dff26;color:#fff;border:1px solid #7284ff48}
.nav-symbol{width:20px;text-align:center;font-size:17px;font-weight:400}.nav-count{margin-left:auto;background:#ffffff18;border-radius:7px;padding:3px 8px;font-size:11px}
.side-bottom{margin-top:auto;border-top:1px solid #ffffff1c;padding:21px 12px 0;display:grid;gap:12px}
.side-status{display:flex;gap:9px;align-items:center;font-size:12px;color:#c4d0e5}.status-dot{width:8px;height:8px;border-radius:50%;background:#42d8a7;box-shadow:0 0 0 4px #42d8a71c}
.side-note{font-size:11px;line-height:1.6;color:#788ba7}
.main-content{padding:38px clamp(24px,4vw,62px) 75px;min-width:0;max-width:1500px;width:100%;margin:auto}
.topbar{display:flex;justify-content:space-between;align-items:start;gap:16px;margin-bottom:30px}
.eyebrow{font-size:11px;letter-spacing:.14em;text-transform:uppercase;color:#7789a4;font-weight:800;margin-bottom:11px}
h1{font-size:clamp(27px,3vw,36px);font-weight:800;letter-spacing:-.045em;margin:0 0 8px}
h2{font-size:16px;letter-spacing:-.025em;margin:0}
h3{font-size:14px;margin:0}
.muted{color:#72819a;font-size:13px;line-height:1.6}.subtitle{margin:0}
.top-chip{display:flex;align-items:center;gap:9px;border:1px solid #dfe6ef;background:#fff;color:#445875;padding:11px 14px;border-radius:12px;font-size:12px;font-weight:700;white-space:nowrap;box-shadow:0 4px 16px #12213908}
.kpis{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;margin-bottom:28px}
.kpi{background:white;border:1px solid #e7ebf1;border-radius:17px;padding:20px 22px;box-shadow:0 7px 22px #1a345309}
.kpi-icon{width:36px;height:36px;border-radius:10px;display:grid;place-items:center;margin-bottom:16px;background:#eef0ff;color:#5869e9;font-size:19px}
.kpi:nth-child(2) .kpi-icon{background:#e8f9f1;color:#1aa77d}.kpi:nth-child(3) .kpi-icon{background:#fff4e8;color:#e29a39}
.kpi-num{font-size:31px;font-weight:800;letter-spacing:-.05em;line-height:1.15}.kpi-label{margin-top:7px;font-size:12px;color:#6b7b92;font-weight:600}
.card{background:#fff;border:1px solid #e7ebf1;border-radius:17px;box-shadow:0 6px 22px #172d4b08;overflow:hidden}
.card-header{padding:23px 25px 19px;display:flex;justify-content:space-between;align-items:center;gap:10px;border-bottom:1px solid #edf0f5}
.card-body{padding:23px 25px}.section-sub{color:#8190a4;font-size:12px;margin:6px 0 0}
.two-col{display:grid;grid-template-columns:minmax(0,1.5fr) minmax(300px,1fr);gap:20px;align-items:start}
.right-stack{display:grid;gap:20px}
.table-wrap{overflow-x:auto}table{width:100%;border-collapse:collapse;text-align:left}
th{font-size:11px;letter-spacing:.08em;color:#8491a5;text-transform:uppercase;font-weight:700;background:#fafbfe;padding:13px 23px}
td{padding:18px 23px;border-top:1px solid #f0f2f6;font-size:13px;vertical-align:middle}
td:last-child{text-align:right}
.user-name{font-weight:700;color:#23324a}.user-avatar{background:#eaf0ff;border-radius:11px;color:#5677d9;width:35px;height:35px;display:inline-grid;place-items:center;font-weight:800;vertical-align:middle;margin-right:10px}
.chip{font-size:11px;border-radius:50px;padding:6px 10px;background:#e8f8ef;color:#14895d;font-weight:700;white-space:nowrap}
.chip.off{background:#f1f3f7;color:#6b788d}
.actions{display:flex;gap:7px;flex-wrap:wrap;justify-content:flex-end}
.inline{display:inline-flex;margin:0}
button{border:1px solid transparent;border-radius:10px;background:#5268eb;color:white;padding:11px 16px;font-size:12px;font-weight:700}
button:hover{background:#4059dc;box-shadow:0 5px 15px #5268eb35}
button.secondary{border-color:#e3e9f1;background:#fff;color:#425470}
button.secondary:hover{background:#f3f6fb;box-shadow:none}
button.danger{border-color:#ffe3e2;background:#fff6f5;color:#b65057}
button.danger:hover{background:#ffe7e6;box-shadow:none}
button:disabled{opacity:.45;cursor:not-allowed;transform:none}
.table-button{padding:8px 10px;font-size:11px}
label{font-size:12px;font-weight:700;color:#46566c;display:block;margin:17px 0 7px}
input,select{width:100%;padding:12px 13px;border:1px solid #dfe5ee;border-radius:10px;background:#fff;color:#1b2b44;min-width:0;font-size:13px}
input::placeholder{color:#acb7c6}input:focus,select:focus{border-color:#8292f4;outline:none;box-shadow:0 0 0 3px #778bff1c}
.field-hint{font-size:11px;color:#8391a6;line-height:1.65;margin:10px 0 18px}
.note{background:#f5f7ff;border:1px solid #e9ecff;border-radius:12px;padding:15px;color:#516281;line-height:1.6;font-size:12px}
.note strong{color:#2c3e60}.workflow{display:flex;align-items:center;gap:8px;margin-bottom:17px;flex-wrap:wrap}
.step{padding:7px 10px;border:1px solid #e4eafa;border-radius:8px;color:#60718b;font-size:11px;font-weight:700;background:#f8faff}
.step-arrow{font-size:12px;color:#a9b4c7}.publish-hint{font-size:12px;color:#7a8ba1;margin-top:12px}
.section-anchor{scroll-margin-top:25px}.button-space{margin-top:18px}.section-gap{margin-top:20px}.message{padding:15px 18px;border-radius:12px;background:#e7f7ed;border:1px solid #c9ecda;color:#177746;margin-bottom:22px;font-size:13px}
.message.error{background:#fff0ef;border-color:#ffdbd8;color:#ae4141}
.secret{overflow-wrap:anywhere;background:#f6f8fc;padding:16px;border:1px dashed #ccd5e5;border-radius:10px;font-size:12px;line-height:1.7}
.security-footer{margin-top:22px;display:flex;gap:10px;align-items:flex-start;color:#8290a5;font-size:12px;line-height:1.6}
.empty{text-align:center;padding:46px 20px;color:#8b9ab0;font-size:13px}.empty-icon{font-size:30px;display:block;margin-bottom:12px}
@media(max-width:1180px){.two-col{grid-template-columns:1fr}.right-stack{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:950px){.shell{grid-template-columns:78px minmax(0,1fr)}.sidebar{padding:25px 11px}.brand{justify-content:center;padding:0 0 27px}.brand-copy,.nav-text,.nav-count,.nav-group,.side-note,.side-status span:not(.status-dot){display:none}.nav-item{justify-content:center;padding:13px}.side-bottom{padding:20px 0 0;justify-items:center}.main-content{padding:34px 24px}}
@media(max-width:720px){.shell{display:block}.sidebar{height:auto;position:static;padding:12px 18px;display:flex;flex-direction:row;align-items:center;gap:14px}.brand{padding:0;border:0}.sidebar nav{display:flex;gap:3px}.nav-item{margin:0;padding:10px}.side-bottom{display:none}.main-content{padding:25px 14px}.topbar{flex-wrap:wrap}.kpis{gap:8px}.kpi{padding:15px}.kpi-num{font-size:25px}.kpi-icon{margin-bottom:10px}.right-stack{grid-template-columns:1fr}.card-header{padding:18px}.card-body{padding:18px}th,td{padding:13px 12px}.actions{justify-content:flex-start}.top-chip{display:none}}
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

    rows = []
    for name, user in sorted(users.items()):
        enabled = user["enabled"]
        op = "disable" if enabled else "enable"
        initial = esc(name[:1].upper())
        rows.append(f"""
          <tr><td><span class="user-avatar">{initial}</span><span class="user-name">{esc(name)}</span></td>
          <td><span class="chip {' ' if enabled else 'off'}">{'Активен' if enabled else 'Отключён'}</span></td>
          <td><div class="actions">
             <form method="post" class="inline">{hidden("url", name)}<button class="secondary table-button" title="Показать секретную ссылку">Ссылка</button></form>
             <form method="post" class="inline">{hidden(op, name)}<button class="secondary table-button">{'Отключить' if enabled else 'Включить'}</button></form>
             <form method="post" class="inline">{hidden("rotate", name)}<input type="hidden" name="confirm" value="ROTATE"><button class="danger table-button" title="Сменить токен подписки">Сменить</button></form>
          </div></td></tr>""")

    notice = ""
    if dashboard.last_message:
        message, is_error = dashboard.last_message
        notice = f'<div role="status" class="message {"error" if is_error else ""}">{esc(message)}</div>'

    secret = ""
    if dashboard.last_secret:
        secret = f"""<section class="card section-anchor" id="secret-url">
          <div class="card-header"><div><h2>Ссылка подписки</h2><p class="section-sub">Показывается только по запросу</p></div><span class="chip">Приватно</span></div>
          <div class="card-body"><div class="secret">{esc(dashboard.last_secret)}</div>
            <p class="field-hint">Ссылка содержит секретный токен. Не публикуй её и не вставляй в открытые чаты.</p></div>
          </section>"""

    bundles = private_bundles(dashboard.output)
    options = "".join(f'<option value="{esc(bundle)}">{esc(bundle)}</option>' for bundle in bundles)
    if dashboard.inventory and dashboard.publish_host:
        publish_section = f"""
        <section class="card section-anchor" id="publish">
          <div class="card-header"><div><h2>Публикация на HTTPS</h2><p class="section-sub">Последний шаг · применяется к серверу</p></div><span class="step">03</span></div>
          <div class="card-body">
            <div class="note"><strong>Хост: {esc(dashboard.publish_host)}</strong><div>Публикация заменит текущий набор подписок. Конфигурация Xray не меняется.</div></div>
            <form method="post">{hidden("publish")}
              <label for="bundle">Пакет для публикации</label><select id="bundle" name="bundle" required>{options}</select>
              <label for="confirm">Подтверждение</label><input id="confirm" name="confirm" autocomplete="off" placeholder="Введи PUBLISH" required>
              <div class="button-space"><button {'disabled' if not bundles else ''}>Опубликовать через Ansible</button></div>
            </form>
            <p class="publish-hint">Сначала создай пакет. Затем подтверди публикацию вручную.</p>
          </div>
        </section>"""
    else:
        publish_section = """<section class="card section-anchor" id="publish">
          <div class="card-header"><h2>Публикация</h2></div>
          <div class="card-body"><p class="muted">Для публикации запусти панель с параметрами --inventory и --publish-host.</p></div></section>"""

    count = len(users)
    active = sum(user["enabled"] for user in users.values())
    table = (f'<div class="table-wrap"><table><thead><tr><th>Пользователь</th><th>Статус</th><th>Действия</th></tr></thead>'
             f'<tbody>{"".join(rows)}</tbody></table></div>'
             if rows else '<div class="empty"><span class="empty-icon">◇</span>Пока нет пользователей. Добавь первого справа.</div>')
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <meta name="referrer" content="no-referrer">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'nonce-style'; script-src 'none'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'">
    <title>vpnctl — Панель подписок</title><style nonce="nonce-style">{CSS}</style></head>
    <body><div class="shell">
      <aside class="sidebar" aria-label="Навигация"><div class="brand">
        <div class="brand-symbol">↗</div><div class="brand-copy"><div class="brand-name">vpnctl</div><div class="brand-subtitle">Control center</div></div></div>
        <nav><div class="nav-group">Рабочая область</div>
          <a class="nav-item active" href="#overview"><span class="nav-symbol">▦</span><span class="nav-text">Обзор</span></a>
          <a class="nav-item" href="#users"><span class="nav-symbol">♙</span><span class="nav-text">Пользователи</span><span class="nav-count">{count}</span></a>
          <a class="nav-item" href="#subscriptions"><span class="nav-symbol">◇</span><span class="nav-text">Подписки</span></a>
          <a class="nav-item" href="#publish"><span class="nav-symbol">⇧</span><span class="nav-text">Публикация</span></a>
        </nav><div class="side-bottom"><div class="side-status"><span class="status-dot"></span><span>Панель работает локально</span></div>
          <div class="side-note">Доступна только на этом компьютере. Без публичного порта и внешнего аккаунта.</div></div>
      </aside>
      <main class="main-content" id="overview">
        <div class="topbar"><div><div class="eyebrow">Управление инфраструктурой / Подписки</div>
          <h1>VPN подписки</h1><p class="subtitle muted">Пользователи, ссылки и публикация — в одном месте.</p></div>
          <div class="top-chip"><span class="status-dot"></span>Локальная панель</div></div>
        {notice}
        <div class="kpis">
          <div class="kpi"><div class="kpi-icon">♙</div><div class="kpi-num">{count}</div><div class="kpi-label">Всего пользователей</div></div>
          <div class="kpi"><div class="kpi-icon">✓</div><div class="kpi-num">{active}</div><div class="kpi-label">Активные подписки</div></div>
          <div class="kpi"><div class="kpi-icon">◇</div><div class="kpi-num">{len(bundles)}</div><div class="kpi-label">Локальные пакеты</div></div>
        </div>
        <div class="two-col">
          <div>
            <section class="card section-anchor" id="users">
              <div class="card-header"><div><h2>Пользователи</h2><p class="section-sub">Управление доступом к подпискам</p></div><span class="step">01</span></div>
              {table}
            </section>
            {secret}
            <section class="card section-anchor" id="subscriptions" class="section-gap">
              <div class="card-header"><div><h2>Сборка подписок</h2><p class="section-sub">Подготовка проверенного комплекта</p></div><span class="step">02</span></div>
              <div class="card-body">
                <div class="workflow"><span class="step">Plain VLESS</span><span class="step-arrow">→</span><span class="step">v2RayTun</span><span class="step-arrow">→</span><span class="step">HTTPS</span></div>
                <div class="note">Используются текущие параметры узлов и UUID из локального реестра. Пакет сохраняется приватно и проверяется перед публикацией.</div>
                <form method="post">{hidden("render")}<div class="button-space"><button>Создать и проверить пакет</button></div></form>
                <p class="field-hint">После изменения пользователей собери новый пакет.</p>
              </div>
            </section>
          </div>
          <div class="right-stack">
            <section class="card section-anchor" id="new-user">
              <div class="card-header"><div><h2>Новый пользователь</h2><p class="section-sub">Добавление в локальный реестр</p></div><span class="step">+</span></div>
              <div class="card-body">
                <form method="post">{hidden("add")}
                  <label for="name">Имя пользователя</label><input id="name" name="name" maxlength="64" placeholder="например, alice" required>
                  <label for="uuid">UUID клиента</label><input id="uuid" name="uuid" placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx" autocomplete="off">
                  <p class="field-hint">Для действующего подключения укажи его UUID. Новый UUID нужно отдельно добавить в Xray — эта панель не создаёт серверную учётную запись.</p>
                  <button>+ Добавить пользователя</button>
                </form>
              </div>
            </section>
            {publish_section}
          </div>
        </div>
        <div class="security-footer"><span>◈</span><span>Подписки и токены хранятся локально в private/. Ссылки появляются только после нажатия «Ссылка». Не открывай панель в интернет.</span></div>
      </main>
    </div></body></html>"""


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
