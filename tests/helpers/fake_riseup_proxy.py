#!/usr/bin/env python3
"""Userspace OpenVPN-to-SOCKS5 helper stand-in for the offline tests.

The proxy-mode controller owns a foreground helper and waits for its SOCKS5
listener. This fake records the exact contract (`--config`, `--listen`,
`--dns`), the generated profile, and the scrubbed environment; it binds the
listener without creating a TUN device or contacting a provider.
"""
import json
import os
import signal
import socket
import sys
import time

from sandbox_scope import fixture_path

LOG = fixture_path("FAKE_RISEUP_PROXY_LOG", optional=True)
FAIL = os.environ.get("FAKE_RISEUP_PROXY_FAIL", "")
DELAY = float(os.environ.get("FAKE_RISEUP_PROXY_DELAY", "0") or 0)


def record(entry: dict) -> None:
    if not LOG:
        return
    with open(LOG, "a") as fh:
        fh.write(json.dumps(entry) + "\n")


def main() -> int:
    argv = sys.argv[1:]
    if "--version" in argv:
        print("2.7.2-fake")
        return 0
    if "--check" in argv:
        print("ok: fake userspace Riseup proxy")
        return 0
    config_path = ""
    listen = ""
    dns = ""
    for i, arg in enumerate(argv):
        if arg == "--config" and i + 1 < len(argv):
            config_path = argv[i + 1]
        elif arg == "--listen" and i + 1 < len(argv):
            listen = argv[i + 1]
        elif arg == "--dns" and i + 1 < len(argv):
            dns = argv[i + 1]
    body = ""
    if config_path:
        try:
            with open(config_path) as fh:
                body = fh.read()
        except OSError as exc:
            record({"event": "config-unreadable", "error": str(exc)})
            return 2
    host, _, port = listen.rpartition(":")
    record({"event": "start", "argv": argv, "config": config_path,
            "config_body": body, "listen": listen, "dns": dns,
            "proxy_env": {k: os.environ.get(k) for k in
                          ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                           "http_proxy", "https_proxy", "all_proxy")
                          if os.environ.get(k)},
            "pid": os.getpid()})
    if FAIL:
        print(f"userspace proxy refused: {FAIL}", flush=True)
        return 4
    if DELAY:
        time.sleep(DELAY)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind((host or "127.0.0.1", int(port or 0)))
        srv.listen(16)
    except OSError as exc:
        print(f"userspace proxy bind failed: {exc}", flush=True)
        return 3
    record({"event": "listening", "listen": listen, "pid": os.getpid()})

    stopping = {"stop": False}

    def _stop(_signum, _frame):
        stopping["stop"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    srv.settimeout(0.2)
    while not stopping["stop"]:
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        else:
            conn.close()
    record({"event": "stop", "pid": os.getpid()})
    srv.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
