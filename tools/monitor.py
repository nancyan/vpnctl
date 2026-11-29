"""Read-only, single-shot network health probes for explicitly configured endpoints.

No SSH, remote commands, restart, configuration writes or credential handling.
This does NOT prove that an end-to-end VPN tunnel works.
"""
import argparse
from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
import re
import socket
import ssl
import sys
import time

NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}\Z")
HOST = re.compile(r"(?=.{1,253}\Z)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\\Z")
KINDS = ("tcp", "tls", "https")
MAX_TARGETS = 50


class MonitorError(ValueError):
    pass


def load_config(path):
    # Configuration should contain only public connection endpoints, never tokens.
    source = Path(path)
    if source.is_symlink() or not source.is_file() or source.stat().st_size > 65536:
        raise MonitorError("Configuration must be a regular file below 64 KiB")
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise MonitorError("Invalid monitoring JSON configuration") from exc
    if not isinstance(data, dict) or set(data) != {"version", "targets"} or type(data["version"]) is not int or data["version"] != 1:
        raise MonitorError("Expected version=1 and targets")
    targets = data["targets"]
    if not isinstance(targets, list) or not 1 <= len(targets) <= MAX_TARGETS:
        raise MonitorError("Expected 1-50 monitoring targets")
    names = set()
    for item in targets:
        if not isinstance(item, dict) or set(item) - {"name", "host", "port", "kind", "path", "expected_status", "timeout"}:
            raise MonitorError("Unexpected target fields")
        name, host, port, kind = (item.get(k) for k in ("name", "host", "port", "kind"))
        if (not isinstance(name, str) or not NAME.fullmatch(name) or name in names
                or not isinstance(host, str) or not HOST.fullmatch(host)
                or type(port) is not int or not 1 <= port <= 65535
                or kind not in KINDS):
            raise MonitorError("Invalid target name, host, port or probe type")
        names.add(name)
        timeout = item.get("timeout", 3)
        if type(timeout) not in (int, float) or not 0.2 <= timeout <= 10:
            raise MonitorError("Probe timeout must be 0.2-10 seconds")
        if kind == "https":
            if item.get("path", "/healthz") != "/healthz":
                raise MonitorError("HTTPS probes must use /healthz without credentials")
            status = item.get("expected_status", 204)
            if type(status) is not int or not 100 <= status <= 599:
                raise MonitorError("Invalid expected HTTPS status")
        elif "path" in item or "expected_status" in item:
            raise MonitorError("Path and HTTP status only apply to HTTPS probes")
    return targets


def probe(target):
    start = time.monotonic()
    host, port, kind = target["host"], target["port"], target["kind"]
    timeout = target.get("timeout", 3)
    try:
        if kind == "tcp":
            with socket.create_connection((host, port), timeout=timeout):
                pass
        elif kind == "tls":
            context = ssl.create_default_context()
            with socket.create_connection((host, port), timeout=timeout) as raw:
                with context.wrap_socket(raw, server_hostname=host):
                    pass
        else:
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())
            try:
                conn.request("GET", "/healthz", headers={"Cache-Control": "no-store"})
                response = conn.getresponse()
                if response.status != target.get("expected_status", 204):
                    return _result(target, "failed", "unexpected_http_status", start)
            finally:
                conn.close()
        return _result(target, "healthy", "ok", start)
    except ssl.SSLError:
        return _result(target, "failed", "tls_error", start)
    except socket.gaierror:
        return _result(target, "unreachable", "dns_error", start)
    except (socket.timeout, TimeoutError):
        return _result(target, "unreachable", "timeout", start)
    except (ConnectionError, OSError, http.client.HTTPException):
        return _result(target, "unreachable", "connection_error", start)


def _result(target, state, reason, start):
    return {"name": target["name"], "kind": target["kind"], "state": state,
            "reason": reason, "latency_ms": round((time.monotonic() - start) * 1000, 1)}


def run(targets):
    samples = [probe(target) for target in targets]
    state = "healthy" if all(sample["state"] == "healthy" for sample in samples) else "degraded"
    return {"timestamp": datetime.now(timezone.utc).isoformat(),
            "state": state, "results": samples,
            "note": "Point-in-time network checks; not proof of VPN routing or user connectivity."}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only VPN endpoint checks / Мониторинг VPN")
    parser.add_argument("--config", required=True, help="JSON with public endpoints only")
    parser.add_argument("--json", action="store_true", help="Machine-readable output")
    parser.add_argument("--lang", choices=("ru", "en"), default="ru")
    args = parser.parse_args(argv)
    try:
        report = run(load_config(args.config))
    except (MonitorError, OSError) as exc:
        # Never echo paths or endpoint contents, including from OSError.
        print("Monitoring configuration could not be loaded / Ошибка конфигурации мониторинга",
              file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("VPN endpoint health (read-only) / Состояние узлов VPN")
        for result in report["results"]:
            print(f'{result["name"]}: {result["state"]} ({result["reason"]}, {result["latency_ms"]} ms)')
        print("Overall / Итог:", report["state"])
        print(report["note"])
    return 0 if report["state"] == "healthy" else 1


if __name__ == "__main__":
    sys.exit(main())
