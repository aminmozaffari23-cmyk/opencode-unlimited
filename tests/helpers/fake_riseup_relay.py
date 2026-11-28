#!/usr/bin/env python3
"""SOCKS5 relay stand-in for the offline Riseup tests.

The controller checks two things about the relay it spawns: the process owns
the listening port, and it was started with the Riseup interface and tun IP.
This stand-in binds the requested address and records those arguments. It does
not forward traffic; the real relay is exercised by its own unit test.
"""
import json
import os
import signal
import socket
import sys
import time

from sandbox_scope import fixture_path

LOG = fixture_path("FAKE_RISEUP_RELAY_LOG", optional=True)
FAIL = os.environ.get("FAKE_RISEUP_RELAY_FAIL", "")
DELAY = float(os.environ.get("FAKE_RISEUP_RELAY_DELAY", "0") or 0)


def record(entry: dict) -> None:
    if not LOG:
        return
    with open(LOG, "a") as fh:
        fh.write(json.dumps(entry) + "\n")


def main() -> int:
    argv = sys.argv[1:]
    listen = ""
    iface = ""
    tun_ip = ""
    dns = ""
    for i, arg in enumerate(argv):
        if arg == "--listen" and i + 1 < len(argv):
            listen = argv[i + 1]
        elif arg == "--iface" and i + 1 < len(argv):
            iface = argv[i + 1]
        elif arg == "--tun-ip" and i + 1 < len(argv):
            tun_ip = argv[i + 1]
        elif arg == "--dns" and i + 1 < len(argv):
            dns = argv[i + 1]
    host, _, port = listen.rpartition(":")
    record({"event": "start", "argv": argv, "listen": listen, "iface": iface,
            "tun_ip": tun_ip, "dns": dns, "pid": os.getpid()})
    if FAIL:
        print(f"relay refused: {FAIL}", flush=True)
        return 4
    if DELAY:
        time.sleep(DELAY)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind((host or "127.0.0.1", int(port or 0)))
        srv.listen(16)
    except OSError as exc:
        print(f"relay bind failed: {exc}", flush=True)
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
