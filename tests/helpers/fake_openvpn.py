#!/usr/bin/env python3
"""openvpn stand-in for the offline Riseup tests.

The controller only needs three observable facts from the real binary:
  * it stays alive while the tunnel is supposed to be up,
  * its command line names the config file (so pid ownership can be verified),
  * it receives no inherited HTTP(S)_PROXY variables (OpenVPN must dial the
    gateway directly, not through OUC's own bridge).

Nothing here creates a TUN device or opens a network socket. Every launch is
logged with the arguments, config body and proxy environment a test needs.
"""
import json
import os
import signal
import sys
import time

from sandbox_scope import fixture_path

LOG = fixture_path("FAKE_OPENVPN_LOG", optional=True)
FAIL = os.environ.get("FAKE_OPENVPN_FAIL", "")
CONFIG_FAIL = os.environ.get("FAKE_OPENVPN_CONFIG_FAIL", "")


def record(entry: dict) -> None:
    if not LOG:
        return
    with open(LOG, "a") as fh:
        fh.write(json.dumps(entry) + "\n")


def main() -> int:
    argv = sys.argv[1:]
    config_path = ""
    for i, arg in enumerate(argv):
        if arg == "--config" and i + 1 < len(argv):
            config_path = argv[i + 1]
    body = ""
    if config_path:
        try:
            with open(config_path) as fh:
                body = fh.read()
        except OSError as exc:
            record({"event": "config-unreadable", "error": str(exc)})
            return 2
    remote = ""
    for line in body.splitlines():
        if line.startswith("remote "):
            remote = line.split(None, 2)[1] if len(line.split()) > 1 else ""
            break
    record({"event": "start", "argv": argv, "config": config_path,
            "config_body": body, "remote": remote,
            "proxy_env": {k: os.environ.get(k) for k in
                          ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                           "http_proxy", "https_proxy", "all_proxy")
                          if os.environ.get(k)},
            "pid": os.getpid()})
    if CONFIG_FAIL:
        print(f"Options error: {CONFIG_FAIL}", flush=True)
        return 1
    if FAIL:
        print(f"TLS Error: {FAIL}", flush=True)
        return 4

    stopping = {"stop": False}

    def _stop(_signum, _frame):
        stopping["stop"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    while not stopping["stop"]:
        time.sleep(0.1)
    record({"event": "stop", "pid": os.getpid()})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
