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
from tools.xui_bridge import XUIBridge, XUIError, load_xui_config

ROOT = Path(__file__).resolve().parents[1]
BUNDLE_RE = re.compile(r"ui-[a-f0-9]{24}\Z")
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
MAX_POST = 8192
CSS = """
:root {
  color-scheme: light;
  --bg: #f5f6f9; --surface: #ffffff; --ink: #152033; --muted: #66758a;
  --line: #e7eaf0; --accent: #4f55dd; --accent-dark: #3e45c5;
  --sidebar: #131926; --success: #087d5a;
  font-family: Inter, "Segoe UI", -apple-system, BlinkMacSystemFont, system-ui, sans-serif;
  background: var(--bg); color: var(--ink); font-synthesis: none;
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;min-height:100vh;background:var(--bg);-webkit-font-smoothing:antialiased}
button,input,select,textarea{font:inherit}
button{cursor:pointer;transition:background .18s,box-shadow .18s,transform .18s}
button:hover:not(:disabled){transform:translateY(-1px)}
:focus-visible{outline:3px solid #a9b2ff;outline-offset:3px}
a{color:inherit}
.shell{display:grid;grid-template-columns:244px minmax(0,1fr);min-height:100vh}
.sidebar{position:sticky;top:0;height:100vh;padding:30px 18px 24px;background:var(--sidebar);color:#d9ddea;display:flex;flex-direction:column}
.brand{display:flex;gap:12px;align-items:center;padding:4px 12px 34px;border-bottom:1px solid #ffffff12}
.brand-symbol{width:41px;height:41px;display:grid;place-items:center;background:#7776ff;border:1px solid #a2a4ff61;border-radius:13px;color:#fff;font-weight:900;font-size:23px;box-shadow:0 6px 22px #5050ff30}
.brand-name{font-size:20px;color:#fff;letter-spacing:-.04em;font-weight:800}
.brand-subtitle{font-size:11px;letter-spacing:.02em;color:#8592ae;margin-top:1px}
.nav-group{font-weight:700;font-size:10px;letter-spacing:.15em;color:#707f99;text-transform:uppercase;padding:34px 14px 13px}
.nav-item{display:flex;align-items:center;gap:13px;padding:12px 13px;text-decoration:none;border-radius:11px;color:#9eaac0;font-size:13px;font-weight:600;margin-bottom:5px;transition:background .2s,color .2s}
.nav-item:hover{background:#222b3e;color:#fff}
.nav-item.active{background:#34385f;color:#fff;box-shadow:inset 3px 0 0 #9293ff}
.nav-symbol{width:18px;flex:0 0 18px;font-size:18px;text-align:center;font-weight:400}
.nav-count{margin-left:auto;font-size:11px;font-variant-numeric:tabular-nums;padding:3px 8px;border-radius:6px;background:#ffffff1c;color:#e0e4ff}
.side-bottom{margin-top:auto;padding:21px 12px 0;border-top:1px solid #ffffff17}
.side-status{display:flex;align-items:center;gap:9px;font-size:12px;font-weight:650;color:#cdd5e5}
.status-dot{display:inline-block;flex-shrink:0;width:8px;height:8px;border-radius:100%;background:#38cba0;box-shadow:0 0 0 4px #38cba023}
.side-note{font-size:11px;line-height:1.65;margin-top:10px;color:#7e8ba4}
.main-content{max-width:1520px;padding:34px clamp(24px,3.6vw,62px) 68px;margin:0 auto;width:100%;min-width:0}
.topbar{position:relative;overflow:hidden;display:flex;justify-content:space-between;gap:24px;align-items:flex-start;padding:36px 39px 34px;border-radius:22px;background:radial-gradient(circle at 80% -40%,#6f68b75e 0%,transparent 43%),linear-gradient(115deg,#1b2337,#293155);color:#fff;margin-bottom:25px;box-shadow:0 12px 32px #1b23421b}
.topbar:after{content:"";position:absolute;width:240px;height:240px;border-radius:50%;right:-80px;bottom:-165px;border:1px solid #ffffff24;box-shadow:0 0 0 55px #ffffff07,0 0 0 115px #ffffff04;pointer-events:none}
.topbar>div{position:relative;z-index:1}
.eyebrow{display:flex;align-items:center;gap:9px;font-size:10px;letter-spacing:.16em;color:#b8befb;text-transform:uppercase;font-weight:800;margin-bottom:14px}
.eyebrow-pip{display:inline-block;width:7px;height:7px;border-radius:50%;background:#a6adff}
h1{font-size:clamp(29px,2.7vw,40px);line-height:1.12;letter-spacing:-.044em;margin:0 0 11px;font-weight:780}
h2{font-size:17px;line-height:1.3;letter-spacing:-.025em;margin:0;font-weight:760}
h3{font-size:14px;margin:0}
.muted{color:var(--muted);font-size:13px;line-height:1.6}
.subtitle{color:#c4ccdf;max-width:530px;margin:0;font-size:14px;line-height:1.6}
.top-chip{display:inline-flex;align-items:center;gap:10px;padding:10px 14px;white-space:nowrap;border:1px solid #ffffff35;background:#ffffff13;border-radius:999px;color:#ecf0ff;font-size:12px;font-weight:650;backdrop-filter:blur(10px)}
.hero-footer{display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin-top:24px}
.hero-tag{display:inline-flex;align-items:center;gap:8px;border-radius:8px;padding:9px 12px;border:1px solid #ffffff24;background:#ffffff12;color:#dce0fe;font-size:12px;max-width:100%;overflow-wrap:anywhere}
.hero-link{display:inline-flex;align-items:center;gap:8px;background:#aab0ff;color:#1b2450;border-radius:9px;text-decoration:none;font-size:12px;font-weight:800;padding:10px 14px}
.hero-link:hover{background:#c1c4ff}
.kpis{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;margin-bottom:25px}
.kpi{position:relative;overflow:hidden;background:var(--surface);border:1px solid var(--line);border-radius:15px;padding:21px 23px;box-shadow:0 3px 12px #23304d05}
.kpi-head{display:flex;justify-content:space-between;align-items:center;gap:8px}
.kpi-icon{display:grid;place-items:center;flex-shrink:0;width:32px;height:32px;font-size:18px;background:#f0f1ff;border-radius:10px;color:#6264da}
.kpi:nth-child(2) .kpi-icon{color:#198666;background:#eaf8f1}
.kpi:nth-child(3) .kpi-icon{color:#bc7e3c;background:#fff5e9}
.kpi-num{font-variant-numeric:tabular-nums;font-size:34px;letter-spacing:-.06em;font-weight:780;line-height:1.1;margin-top:11px}
.kpi-label{font-size:12px;font-weight:720;color:#54647d}
.kpi-hint{margin-top:6px;color:#97a3b4;font-size:11px;line-height:1.4}
.two-col{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(330px,1fr);gap:20px;align-items:start}
.primary-stack{display:grid;gap:20px;min-width:0}
.right-stack{display:grid;gap:20px;min-width:0}
.card{background:var(--surface);border:1px solid var(--line);border-radius:16px;box-shadow:0 4px 19px #18263b08;overflow:hidden}
.card-header{padding:23px 25px 20px;display:flex;justify-content:space-between;align-items:center;gap:14px;border-bottom:1px solid #edf0f4}
.card-body{padding:23px 25px}
.section-sub{color:#8895a7;font-size:12px;margin:5px 0 0;line-height:1.4}
.header-label{display:inline-flex;padding:6px 9px;border-radius:7px;background:#f1f2f9;color:#737b94;font-size:11px;font-weight:800;letter-spacing:.05em}
.table-wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;text-align:left}
th{padding:14px 24px;background:#fafbfe;color:#8996a7;font-weight:750;font-size:10px;text-transform:uppercase;letter-spacing:.1em}
td{padding:17px 24px;border-top:1px solid #f0f2f5;vertical-align:middle;font-size:13px}
td:last-child{text-align:right}
tbody tr:hover{background:#fcfcff}
.user-name{font-size:13px;font-weight:780;color:#243049;white-space:nowrap}
.user-avatar{display:inline-grid;place-items:center;width:35px;height:35px;border-radius:11px;margin-right:10px;background:linear-gradient(145deg,#e7e9ff,#f2f1ff);color:#5657bd;font-weight:780;font-size:14px;vertical-align:middle}
.user-cell{display:flex;align-items:center}
.chip{display:inline-flex;align-items:center;gap:7px;padding:6px 10px;font-size:11px;font-weight:700;white-space:nowrap;color:#067a58;background:#e9f8f0;border:1px solid #d6f1e4;border-radius:100px}
.chip:before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}
.chip.off{color:#7e8798;background:#f2f4f7;border-color:#e7e9ee}
.chip.privacy:before{display:none}
.actions{display:flex;justify-content:flex-end;gap:6px;align-items:center;flex-wrap:wrap}
.inline{display:inline-flex;margin:0}
button{padding:11px 16px;font-size:12px;font-weight:750;border-radius:9px;border:1px solid transparent;background:var(--accent);color:#fff}
button:hover:not(:disabled){background:var(--accent-dark);box-shadow:0 6px 16px #4f55dd24}
button.secondary{background:#fff;color:#45516a;border-color:#e2e7ef}
button.secondary:hover:not(:disabled){background:#f6f7fc;box-shadow:none}
button.danger{background:#fff7f6;color:#b5504d;border-color:#f4d8d6}
button.danger:hover:not(:disabled){background:#fee9e6;box-shadow:none}
button:disabled{opacity:.48;cursor:not-allowed;transform:none}
.table-button{padding:8px 10px;font-size:11px}
.row-more{position:relative}
.row-more summary{list-style:none;cursor:pointer;font-size:11px;font-weight:700;border:1px solid #e7eaf0;background:#fff;color:#6a7890;border-radius:9px;padding:9px 10px;white-space:nowrap}
.row-more summary::-webkit-details-marker{display:none}
.row-more[open] summary{background:#f5f6fb;border-color:#d5dbeb}
.row-more-panel{position:absolute;right:0;top:calc(100% + 8px);z-index:5;padding:15px;width:240px;border-radius:13px;background:white;border:1px solid #e3e7f0;box-shadow:0 14px 36px #1b2a4840;text-align:left}
.row-more-panel p{font-size:11px;color:#6e7890;line-height:1.45;margin:0 0 10px}
.row-more-panel label{font-size:11px;margin:0 0 6px}
.row-more-panel input{padding:9px;margin-bottom:10px}
label{display:block;color:#4c5b72;font-size:12px;font-weight:750;margin:16px 0 8px}
input,select,textarea{display:block;width:100%;padding:12px 13px;border:1px solid #dae1eb;border-radius:9px;background:#fff;color:#1c2b42;font-size:13px;min-width:0}
input::placeholder{color:#aab4c2}
input:focus,select:focus,textarea:focus{outline:none;border-color:#8c91ef;box-shadow:0 0 0 3px #7c83ed23}
.field-hint{font-size:11px;color:#8895a8;line-height:1.6;margin:11px 0 17px}
.note{padding:14px 16px;background:#f5f6fe;border:1px solid #e8eafe;border-radius:11px;font-size:12px;line-height:1.65;color:#65718a}
.note strong{color:#273653}
.note.warn{background:#fffaf1;border-color:#f9e9c9;color:#8b6a3e}
.note.warn strong{color:#775426}
.workflow{display:flex;align-items:center;gap:7px;flex-wrap:wrap;margin-bottom:17px}
.step{display:inline-flex;align-items:center;gap:6px;border:1px solid #e8eaf7;background:#f7f7fd;border-radius:7px;padding:7px 10px;font-size:11px;font-weight:750;color:#626c8a}
.step-arrow{color:#a9b2c1;font-size:14px}
.publish-hint{font-size:11px;color:#9aa5b6;line-height:1.6;margin:12px 0 0}
.section-anchor{scroll-margin-top:25px}
.button-space{margin-top:18px}
.section-gap{margin-top:20px}
.message{display:flex;gap:10px;align-items:flex-start;background:#eef8f2;border:1px solid #cfe9db;color:#146744;padding:14px 18px;border-radius:11px;margin-bottom:20px;font-size:13px;line-height:1.6}
.message.error{background:#fff3f1;border-color:#f1d9d6;color:#a73c41}
.secret{display:block;background:#f6f8fc;border:1px dashed #cbd3e6;border-radius:10px;padding:16px;color:#243048;overflow-wrap:anywhere;user-select:all;font-size:12px;font-family:ui-monospace,SFMono-Regular,Consolas,monospace;line-height:1.65}
.security-footer{display:flex;align-items:flex-start;gap:10px;margin-top:24px;padding:0 2px;color:#96a2b1;font-size:12px;line-height:1.65}
.empty{display:flex;flex-direction:column;align-items:center;justify-content:center;padding:44px 20px;text-align:center;color:#8593a5;font-size:13px}
.empty-icon{font-size:28px;display:block;color:#6268d5;margin-bottom:10px}
.empty strong{display:block;font-size:14px;color:#33435b;margin-bottom:4px}
.explainer{margin-top:15px;display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
.explainer-item{border:1px solid #e9ebf3;border-radius:10px;padding:13px;background:#fbfcff}
.explainer-number{display:grid;place-items:center;width:24px;height:24px;background:#ebeefe;color:#535acb;border-radius:7px;font-size:11px;font-weight:800;margin-bottom:9px}
.explainer-title{font-size:12px;font-weight:780;color:#24334d}
.explainer-body{font-size:11px;color:#8a96aa;line-height:1.5;margin-top:4px}
@media(max-width:1220px){.two-col{grid-template-columns:1fr}.right-stack{grid-template-columns:repeat(2,minmax(0,1fr))}.primary-stack{min-width:0}}
@media(max-width:1030px){.shell{grid-template-columns:79px minmax(0,1fr)}.sidebar{padding:25px 11px}.brand{justify-content:center;padding:0 0 26px}.brand-copy,.nav-text,.nav-count,.nav-group,.side-note,.side-status span:not(.status-dot){display:none}.nav-item{justify-content:center;padding:12px 10px}.side-bottom{padding:21px 0 0;display:flex;justify-content:center}.main-content{padding:28px 23px}}
@media(max-width:720px){.shell{display:block}.sidebar{position:static;height:auto;padding:13px 15px;display:flex;flex-direction:row;align-items:center;gap:14px}.brand{padding:0;border:0}.brand-symbol{width:35px;height:35px;font-size:20px}.sidebar nav{display:flex;gap:3px}.nav-item{margin:0;padding:9px}.side-bottom{display:none}.main-content{padding:16px 13px 40px}.topbar{padding:25px 22px;border-radius:16px;flex-wrap:wrap;gap:14px}.top-chip{display:none}.kpis{gap:9px}.kpi{padding:14px}.kpi-num{font-size:27px}.kpi-hint{display:none}.kpi-icon{width:28px;height:28px}.kpi-label{font-size:11px}.right-stack{grid-template-columns:1fr}.card-header{padding:18px}.card-body{padding:18px}th,td{padding:12px 13px}.actions{justify-content:flex-start}.explainer{grid-template-columns:1fr}.hero-footer{margin-top:18px}.row-more-panel{position:static;max-width:100%;width:240px;box-shadow:none}}
@media(max-width:430px){.kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.kpi:last-child{grid-column:span 2}.user-cell{display:block}.user-avatar{margin-bottom:7px}.topbar h1{font-size:28px}.hero-tag{font-size:11px}}
@media(prefers-reduced-motion:reduce){*{scroll-behavior:auto!important;transition:none!important}}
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
    def __init__(self, store, endpoints, output, base_url, inventory=None, publish_host=None,
                 xui_config=None):
        self.store = Path(store)
        self.endpoints = Path(endpoints)
        self.output = Path(output)
        self.base_url = base_url
        self.inventory = Path(inventory) if inventory else None
        self.publish_host = publish_host
        self.xui = XUIBridge(load_xui_config(xui_config)) if xui_config else None
        if self.xui is not None:
            self.xui.ensure_ssh_tunnel()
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
        if action == "xui_check":
            if self.xui is None:
                raise ValueError("3x-ui integration is not configured")
            self.xui.health()
            return "Соединение с VLESS REALITY + XHTTP inbound 3x-ui проверено."
        if action == "xui_toggle":
            if self.xui is None:
                raise ValueError("3x-ui integration is not configured")
            desired = data.get("desired", [""])[0]
            if desired not in ("enable", "disable"):
                raise ValueError("Invalid 3x-ui operation")
            if data.get("confirm", [""])[0] != ("ENABLE" if desired == "enable" else "BLOCK"):
                raise ValueError("Explicit confirmation required for VPN access change")
            with registry_transaction(self.store) as store:
                user = store["users"].get(name)
                if user is None:
                    raise ValueError("Unknown user")
                # Never modify a 3x-ui client merely by matching UUID. The
                # remote email must also match our explicit vpnctl_ prefix.
                self.xui.set_enabled(name, user["uuid"], desired == "enable")
                user["enabled"] = desired == "enable"
                atomic_private_json(self.store, store)
            self.last_secret = None
            return ("Доступ в 3x-ui обновлён. Собери и опубликуй новый пакет, "
                    "чтобы обновить также HTTPS-подписку.")

        if action in ("add", "disable", "enable", "rotate"):
            if action == "rotate" and data.get("confirm") != ["ROTATE"]:
                raise ValueError("Rotation requires confirmation")
            if not NAME_RE.fullmatch(name):
                raise ValueError("Invalid user name")
            with registry_transaction(self.store) as store:
                if action == "add":
                    uid = data.get("uuid", [""])[0].strip()
                    add_user(store, name, uid or None)
                    # Blank UUID + configured integration explicitly means
                    # provision an actual 3x-ui client before saving registry.
                    # Existing UUIDs are imported locally, never re-created.
                    if self.xui is not None and not uid:
                        self.xui.create(name, store["users"][name]["uuid"])
                else:
                    if name not in store["users"]:
                        raise ValueError("Unknown user")
                    if action == "rotate":
                        store["users"][name]["token"] = secrets.token_urlsafe(32)
                    else:
                        store["users"][name]["enabled"] = action == "enable"
                atomic_private_json(self.store, store)
            self.last_secret = None
            if action == "add" and self.xui is not None and not data.get("uuid", [""])[0].strip():
                return ("Клиент создан и проверен в 3x-ui, запись сохранена локально. "
                        "Теперь собери и опубликуй пакет, затем открой персональную ссылку.")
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
            manifest, contents = read_bundle(folder)
            store = load_store(self.store)
            # Block stale or incomplete selected bundles: publishing replaces all
            # subscriptions on this host, including existing users.
            expected = {
                user["token"]: user["uuid"]
                for user in store["users"].values() if user["enabled"]
            }
            if set(contents) != set(expected):
                raise ValueError("Selected bundle omits or includes unexpected users; rebuild it")
            for token, payload in contents.items():
                lines = payload.decode("utf-8").splitlines()
                if (manifest["format"] != "vless-plain" or not lines
                        or any(not line.startswith("vless://")
                               or urlsplit(line).username != expected[token]
                               for line in lines)):
                    raise ValueError("Selected bundle does not match the current users")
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


def content_security_policy(nonce):
    """Use a per-response style nonce so the local interface actually renders."""
    return ("default-src 'none'; style-src 'nonce-" + nonce + "'; script-src 'none'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")


def page(dashboard, nonce=None):
    nonce = nonce or secrets.token_urlsafe(24)
    csp = content_security_policy(nonce)
    users = dashboard.users()
    csrf = esc(dashboard.csrf)

    def hidden(action, name=""):
        return (f'<input type="hidden" name="csrf" value="{csrf}">'
                f'<input type="hidden" name="action" value="{esc(action)}">'
                + (f'<input type="hidden" name="name" value="{esc(name)}">' if name else ""))

    rows = []
    remote_actions = dashboard.xui is not None
    for name, user in sorted(users.items()):
        enabled = user["enabled"]
        op = "disable" if enabled else "enable"
        initial = esc(name[:1].upper())
        remote_controls = ""
        if remote_actions:
            remote_controls = f'''<p style="margin-top:14px">Изменяет реальный VPN-доступ в 3x-ui. Действие допустимо только для клиента с совпадающими UUID и именем vpnctl_...</p>
                 <form method="post">{hidden("xui_toggle", name)}
                   <input type="hidden" name="desired" value="{'disable' if enabled else 'enable'}">
                   <label for="remote-{esc(name)}">Введи {'BLOCK' if enabled else 'ENABLE'}</label>
                   <input id="remote-{esc(name)}" name="confirm" placeholder="{'BLOCK' if enabled else 'ENABLE'}" autocomplete="off" required>
                   <button class="{'danger' if enabled else 'secondary'} table-button">{'Отключить в 3x-ui' if enabled else 'Включить в 3x-ui'}</button>
                 </form>'''
        rows.append(f"""
          <tr><td><span class="user-cell"><span class="user-avatar">{initial}</span><span class="user-name">{esc(name)}</span></span></td>
          <td><span class="chip {' ' if enabled else 'off'}">{'Активен' if enabled else 'Отключён'}</span></td>
          <td><div class="actions">
             <form method="post" class="inline">{hidden("url", name)}<button class="secondary table-button" title="Показать приватную HTTPS-ссылку">↗ Ссылка</button></form>
             <details class="row-more"><summary aria-label="Дополнительные действия">⋯ Ещё</summary>
               <div class="row-more-panel">
                 <p>Локальная выдача и VPN-доступ в 3x-ui — разные действия. Изменение локальной выдачи применяется после публикации пакета.</p>
                 <form method="post">{hidden(op, name)}<button class="secondary table-button">{'Убрать из выдачи' if enabled else 'Вернуть в выдачу'}</button></form>
                 {remote_controls}
                 <p style="margin-top:14px">Смена токена сделает прежнюю ссылку недоступной после публикации.</p>
                 <form method="post">{hidden("rotate", name)}
                   <label for="rotate-{esc(name)}">Для смены введи ROTATE</label>
                   <input id="rotate-{esc(name)}" name="confirm" placeholder="ROTATE" autocomplete="off" required>
                   <button class="danger table-button">Сменить токен</button>
                 </form>
               </div>
             </details>
          </div></td></tr>""")

    notice = ""
    if dashboard.last_message:
        message, is_error = dashboard.last_message
        notice = f'<div role="status" class="message {"error" if is_error else ""}">{esc(message)}</div>'

    secret = ""
    if dashboard.last_secret:
        secret = f"""<section class="card section-anchor" id="secret-url">
          <div class="card-header"><div><h2>Ссылка подписки</h2><p class="section-sub">Показывается только по запросу</p></div><span class="chip privacy">Приватно</span></div>
          <div class="card-body"><div class="secret">{esc(dashboard.last_secret)}</div>
            <p class="field-hint">Ссылка содержит секретный токен. Не публикуй её и не вставляй в открытые чаты.</p></div>
          </section>"""

    bundles = private_bundles(dashboard.output)
    options = "".join(f'<option value="{esc(bundle)}">{esc(bundle)}</option>' for bundle in bundles)
    if dashboard.inventory and dashboard.publish_host:
        publish_section = f"""
        <section class="card section-anchor" id="publish">
          <div class="card-header"><div><h2>Публикация на HTTPS</h2><p class="section-sub">Последний шаг · применяется к серверу</p></div><span class="header-label">ШАГ 03</span></div>
          <div class="card-body">
            <div class="note warn"><strong>Целевой сервер: {esc(dashboard.publish_host)}</strong><div>Публикация полностью заменит набор подписок на сервере. Убедись, что в новом пакете есть все действующие пользователи. Xray не изменяется.</div></div>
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

    remote_status = ""
    if dashboard.xui is not None:
        remote_status = (f"""<div class="note" style="margin-bottom:18px">
            <strong>3x-ui подключается через локальный SSH-туннель.</strong>
            <form method="post" style="margin-top:10px">{hidden("xui_check")}
              <button type="submit" class="secondary">Проверить соединение с 3x-ui</button>
            </form>
            <p class="field-hint">При создании без UUID панель добавит отдельного клиента в выбранный VLESS inbound.
            Для существующего UUID запись будет добавлена только в локальный реестр.</p>
          </div>""")
    count = len(users)
    active = sum(user["enabled"] for user in users.values())
    table = (f'<div class="table-wrap"><table><thead><tr><th>Пользователь</th><th>Статус</th><th>Действия</th></tr></thead>'
             f'<tbody>{"".join(rows)}</tbody></table></div>'
             if rows else '<div class="empty"><span class="empty-icon">◇</span><strong>Пользователей пока нет</strong>Создай первого пользователя в форме справа.</div>')
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <meta name="referrer" content="no-referrer">
    <meta http-equiv="Content-Security-Policy" content="{csp}">
    <title>vpnctl — Панель подписок</title><style nonce="{nonce}">{CSS}</style></head>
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
        <div class="topbar"><div><div class="eyebrow"><span class="eyebrow-pip"></span>VPNCTL / CONTROL CENTER</div>
          <h1>Управление подписками</h1><p class="subtitle">Одна панель для пользователей, персональных ссылок и безопасной публикации VPN-профилей.</p>
          <div class="hero-footer">
            <span class="hero-tag">◈ HTTPS · {esc(dashboard.base_url)}</span>
            <a class="hero-link" href="#new-user">＋ Новый пользователь</a>
          </div>
        </div><div class="top-chip"><span class="status-dot"></span>Работает локально</div></div>
        {notice}
        <div class="kpis">
          <div class="kpi"><div class="kpi-head"><span class="kpi-label">Пользователи</span><div class="kpi-icon">♙</div></div><div class="kpi-num">{count}</div><div class="kpi-hint">Всего в локальном реестре</div></div>
          <div class="kpi"><div class="kpi-head"><span class="kpi-label">Активные записи</span><div class="kpi-icon">✓</div></div><div class="kpi-num">{active}</div><div class="kpi-hint">Будут включены в новый пакет</div></div>
          <div class="kpi"><div class="kpi-head"><span class="kpi-label">Локальные пакеты</span><div class="kpi-icon">◇</div></div><div class="kpi-num">{len(bundles)}</div><div class="kpi-hint">Подготовлены на этом компьютере</div></div>
        </div>
        <div class="two-col">
          <div class="primary-stack">
            <section class="card section-anchor" id="users">
              <div class="card-header"><div><h2>Пользователи</h2><p class="section-sub">Персональные ссылки и управление доступом</p></div><span class="header-label">ШАГ 01</span></div>
              {table}
            </section>
            {secret}
            <section class="card section-anchor" id="subscriptions">
              <div class="card-header"><div><h2>Подготовка подписок</h2><p class="section-sub">Собери один пакет со всеми активными пользователями</p></div><span class="header-label">ШАГ 02</span></div>
              <div class="card-body">
                <div class="workflow"><span class="step">01 · Пользователи</span><span class="step-arrow">→</span><span class="step">02 · Сборка</span><span class="step-arrow">→</span><span class="step">03 · Публикация</span></div>
                <div class="note">Создастся новый локальный пакет со всеми активными пользователями и текущими параметрами узлов. Ничего не изменится на VPS, пока ты не подтвердишь публикацию.</div>
                <form method="post">{hidden("render")}<div class="button-space"><button>Создать и проверить пакет</button></div></form>
                <p class="field-hint">Создавай новый пакет после каждого изменения списка пользователей.</p>
              </div>
            </section>
          </div>
          <div class="right-stack">
            <section class="card section-anchor" id="new-user">
              <div class="card-header"><div><h2>Добавить пользователя</h2><p class="section-sub">Новая персональная подписка</p></div><span class="header-label">НОВЫЙ</span></div>
              <div class="card-body">
                {remote_status}
                <form method="post">{hidden("add")}
                  <label for="name">Имя пользователя</label><input id="name" name="name" maxlength="64" placeholder="например, alice" required>
                  <label for="uuid">UUID клиента</label><input id="uuid" name="uuid" placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx" autocomplete="off">
                  <p class="field-hint">{'Оставь UUID пустым: будет автоматически создан отдельный клиент в 3x-ui. Укажи UUID только для импорта существующего пользователя без изменения 3x-ui.' if remote_actions else 'Для действующего подключения укажи его UUID. Без интеграции 3x-ui новый UUID нужно отдельно добавить на VPN-сервер.'}</p>
                  <button>＋ Создать пользователя</button>
                </form>
              </div>
            </section>
            {publish_section}
          </div>
        </div>
        <div class="security-footer"><span>◈</span><span>Локальная административная панель. Токены и UUID хранятся в private/. Показать ссылку можно только по запросу. Не публикуй этот интерфейс в интернет.</span></div>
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
            nonce = secrets.token_urlsafe(24)
            data = page(dashboard, nonce).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", content_security_policy(nonce))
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
            except XUIError:
                # Remote calls can fail after a successful write, so do not
                # automatically retry or roll back unrelated live clients.
                dashboard.last_message = (
                    "3x-ui не подтвердил операцию. Проверь SSH-туннель и фактическое состояние клиента в 3x-ui перед повтором.", True)
            except (ValueError, SubscriptionError, PublishError, OSError, subprocess.TimeoutExpired):
                # Don't echo exception details: file/validation failures can contain credentials.
                dashboard.last_message = ("Операция не выполнена. Проверь корректность данных, пакет и настройку панели.", True)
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
    parser.add_argument("--xui-config", default=None,
                        help="Private config for localhost-only 3x-ui SSH tunnel")
    parser.add_argument("--port", type=int, default=18766)
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error("Invalid port")
    if bool(args.inventory) != bool(args.publish_host):
        parser.error("--inventory and --publish-host must be provided together")
    try:
        dashboard = Dashboard(args.store, args.endpoints, args.output,
                              args.base_url, args.inventory, args.publish_host,
                              args.xui_config)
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
